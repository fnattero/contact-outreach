from __future__ import annotations

from typing import Any

from celery import shared_task

from apps.audit.models import BackgroundJob
from apps.audit.services import finish_job, start_job
from apps.automation.ai_queue import WAITING_RESULT, AwaitingAIQuota
from apps.campaigns.delivery import (
    complete_drained_campaigns,
    deliver_message,
    pending_message_ids,
    reconcile_message,
    recoverable_message_ids,
)
from apps.integrations.contracts import RetryableProviderError
from apps.mailbox.manual import (
    deliver_manual_reply,
    pending_manual_reply_ids,
    reconcile_manual_reply,
    recoverable_manual_reply_ids,
)
from apps.mailbox.models import GmailConnection
from apps.mailbox.sync import process_inbound_reply, sync_gmail_connection


@shared_task(name="mailbox.deliver_message")  # type: ignore[untyped-decorator]
def deliver_message_task(message_id: str) -> str:
    return deliver_message(message_id)


@shared_task(name="mailbox.deliver_outbound_messages")  # type: ignore[untyped-decorator]
def deliver_outbound_messages() -> int:
    message_ids = pending_message_ids()
    for message_id in message_ids:
        deliver_message_task.delay(str(message_id))
    complete_drained_campaigns()
    return len(message_ids)


@shared_task(name="mailbox.reconcile_message")  # type: ignore[untyped-decorator]
def reconcile_message_task(message_id: str) -> str:
    return reconcile_message(message_id)


@shared_task(name="mailbox.recover_ambiguous_sends")  # type: ignore[untyped-decorator]
def recover_ambiguous_sends() -> int:
    message_ids = recoverable_message_ids()
    for message_id in message_ids:
        reconcile_message_task.delay(str(message_id))
    return len(message_ids)


@shared_task(  # type: ignore[untyped-decorator]
    bind=True,
    name="mailbox.sync_gmail_connection",
    autoretry_for=(RetryableProviderError,),
    retry_backoff=True,
    max_retries=3,
)
def sync_gmail_connection_task(task: Any, connection_id: str) -> int:
    job = start_job(
        idempotency_key=f"gmail-sync:{connection_id}",
        task_name="mailbox.sync_gmail_connection",
        entity_type="GmailConnection",
        entity_id=connection_id,
        queue="mailbox",
    )
    try:
        imported = sync_gmail_connection(connection_id)
    except RetryableProviderError as exc:
        retries_exhausted = task.request.retries >= task.max_retries
        finish_job(
            job,
            state=(
                BackgroundJob.State.FAILED if retries_exhausted else BackgroundJob.State.RETRY_WAIT
            ),
            error=exc,
        )
        raise
    except Exception as exc:
        finish_job(job, state=BackgroundJob.State.FAILED, error=exc)
        raise
    finish_job(job)
    return imported


@shared_task(name="mailbox.sync_gmail_replies")  # type: ignore[untyped-decorator]
def sync_gmail_replies() -> int:
    connection_ids = GmailConnection.objects.filter(
        status=GmailConnection.Status.CONNECTED
    ).values_list("pk", flat=True)
    count = 0
    for connection_id in connection_ids:
        sync_gmail_connection_task.delay(str(connection_id))
        count += 1
    return count


@shared_task(name="mailbox.process_inbound_reply")  # type: ignore[untyped-decorator]
def process_inbound_reply_task(inbound_id: str) -> str:
    job = start_job(
        idempotency_key=f"inbound-processing:{inbound_id}",
        task_name="mailbox.process_inbound_reply",
        entity_type="InboundMessage",
        entity_id=inbound_id,
        queue="mailbox",
    )
    try:
        classification = process_inbound_reply(inbound_id)
    except AwaitingAIQuota as wait:
        # Not a failure: the reply waits in line and the AI queue drain gives it its turn.
        finish_job(
            job,
            state=BackgroundJob.State.RETRY_WAIT,
            error="La IA no tiene cupo ahora; la respuesta espera su turno.",
            next_retry_at=wait.retry_at,
        )
        return WAITING_RESULT
    except Exception as exc:
        finish_job(job, state=BackgroundJob.State.FAILED, error=exc)
        raise
    finish_job(job)
    return classification


@shared_task(name="mailbox.deliver_manual_reply")  # type: ignore[untyped-decorator]
def deliver_manual_reply_task(message_id: str) -> str:
    return deliver_manual_reply(message_id)


@shared_task(name="mailbox.reconcile_manual_reply")  # type: ignore[untyped-decorator]
def reconcile_manual_reply_task(message_id: str) -> str:
    return reconcile_manual_reply(message_id)


@shared_task(name="mailbox.dispatch_manual_replies")  # type: ignore[untyped-decorator]
def dispatch_manual_replies() -> int:
    pending = pending_manual_reply_ids()
    recoverable = recoverable_manual_reply_ids()
    for message_id in pending:
        deliver_manual_reply_task.delay(str(message_id))
    for message_id in recoverable:
        reconcile_manual_reply_task.delay(str(message_id))
    return len(pending) + len(recoverable)
