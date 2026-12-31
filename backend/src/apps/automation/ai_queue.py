"""The line of AI work that waits for the provider's quota, processed oldest first.

When the provider runs out of quota (or is briefly down), a reply analysis or a business review
does not fail: it waits in line. Every minute one drain walks the line in arrival order, one call
at a time, and stops calling as soon as the provider asks to wait again. Replies go first, then
the audience filter. Work that waited longer than the operator's limit stops waiting: a reply
goes to a person and a business enters the campaign without being reviewed.
"""

from __future__ import annotations

import time
import uuid
from datetime import datetime
from typing import Any

from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone

DRAIN_LOCK_KEY = "ai-queue-drain"
# Checked between turns; one turn can still take a provider timeout, so the task's own time
# limit (see `apps.automation.tasks`) leaves room for it.
DRAIN_BUDGET_SECONDS = 30.0
DRAIN_SOFT_TIME_LIMIT_SECONDS = 75
DRAIN_TIME_LIMIT_SECONDS = 90
# Outlives a drain that is still running, so two drains never call the provider together.
DRAIN_LOCK_SECONDS = 120
MAX_ITEMS_PER_DRAIN = 200
WAITING_RESULT = "WAITING_FOR_AI"


class AwaitingAIQuota(Exception):
    """The work waits in line for the AI provider and is retried later, in order."""

    def __init__(self, retry_at: datetime) -> None:
        super().__init__("La IA no tiene cupo ahora; el análisis espera su turno.")
        self.retry_at = retry_at


def start_waiting(inbound_id: uuid.UUID | str, *, now: datetime | None = None) -> None:
    from apps.mailbox.models import InboundMessage

    InboundMessage.objects.filter(pk=inbound_id, ai_waiting_since__isnull=True).update(
        ai_waiting_since=now or timezone.now()
    )


def stop_waiting(inbound_id: uuid.UUID | str) -> None:
    from apps.mailbox.models import InboundMessage

    InboundMessage.objects.filter(pk=inbound_id, ai_waiting_since__isnull=False).update(
        ai_waiting_since=None
    )


def older_reply_waiting(inbound: Any) -> bool:
    """Whether a reply that arrived earlier is still waiting: then this one waits behind it."""

    from apps.mailbox.models import InboundMessage

    earlier = Q(received_at__lt=inbound.received_at) | Q(
        received_at=inbound.received_at, created_at__lt=inbound.created_at
    )
    return (
        InboundMessage.objects.filter(
            earlier,
            connection__workspace_id=inbound.connection.workspace_id,
            ai_waiting_since__isnull=False,
        )
        .exclude(pk=inbound.pk)
        .exists()
    )


def any_reply_waiting() -> bool:
    from apps.mailbox.models import InboundMessage

    return InboundMessage.objects.filter(ai_waiting_since__isnull=False).exists()


def drain_reply_queue(*, stop_at: float) -> int:
    """Give every waiting reply its turn, oldest first. Returns how many left the line."""

    from apps.mailbox.models import InboundMessage
    from apps.mailbox.tasks import process_inbound_reply_task

    waiting = list(
        InboundMessage.objects.filter(ai_waiting_since__isnull=False)
        .order_by("received_at", "created_at")
        .values_list("pk", flat=True)[:MAX_ITEMS_PER_DRAIN]
    )
    settled = 0
    for inbound_id in waiting:
        if time.monotonic() >= stop_at:
            break
        # The turn itself decides: it calls the provider only when the line ahead is empty and
        # the provider is not asking to wait, and it hands the reply to a person once it waited
        # past the limit. A reply behind a waiting one only waits again, without a call.
        if process_inbound_reply_task(str(inbound_id)) != WAITING_RESULT:
            settled += 1
    return settled


def drain_ai_queue(*, budget_seconds: float = DRAIN_BUDGET_SECONDS) -> dict[str, int]:
    """One drain at a time: replies first, then the businesses the audience filter reviews."""

    from apps.prospects.tasks import drain_screening_queue

    token = uuid.uuid4().hex
    if not cache.add(DRAIN_LOCK_KEY, token, timeout=DRAIN_LOCK_SECONDS):
        return {"replies": 0, "screening": 0}
    try:
        stop_at = time.monotonic() + budget_seconds
        replies = drain_reply_queue(stop_at=stop_at)
        screening = drain_screening_queue(stop_at=stop_at)
        return {"replies": replies, "screening": screening}
    finally:
        if cache.get(DRAIN_LOCK_KEY) == token:
            cache.delete(DRAIN_LOCK_KEY)
