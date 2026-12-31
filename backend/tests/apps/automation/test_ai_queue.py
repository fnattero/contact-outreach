"""Replies wait in line for the AI provider's quota instead of going straight to a person."""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from tests.apps.automation.test_execution import ReplyScenario, _scenario

from apps.audit.models import BackgroundJob
from apps.automation.ai_queue import (
    DRAIN_LOCK_KEY,
    WAITING_RESULT,
    AwaitingAIQuota,
    drain_ai_queue,
    drain_reply_queue,
)
from apps.automation.models import HumanTask, ReplyDecision
from apps.automation.services import process_inbound_decision
from apps.campaigns.models import Campaign, OutboundMessage
from apps.configuration.models import PromptConfiguration
from apps.contacts.models import Contact, Conversation, EmailAddress, Organization
from apps.integrations.contracts import (
    AmbiguousProviderError,
    AuthenticationError,
    RateLimitError,
    ReplyDecisionRequest,
    ReplyDecisionResult,
    RetryableProviderError,
    ValidationProviderError,
)
from apps.integrations.llm import MockLLMProvider
from apps.integrations.quota import (
    MAX_WAIT_SECONDS,
    MIN_WAIT_SECONDS,
    connection_key,
    is_quota_wait,
    note_quota_ok,
    note_quota_wait,
    quota_blocked_until,
)
from apps.mailbox.models import InboundMessage
from apps.mailbox.tasks import process_inbound_reply_task
from apps.prospects.email_validation import MockMXResolver

FAKE_GATE = connection_key("fake", "", "fake-deterministic")


class QuotaProvider:
    """Says "too many requests" a set number of times, then answers like the mock provider."""

    def __init__(self, refusals: int = 1, *, error: Exception | None = None) -> None:
        self.refusals = refusals
        self.error = error or RateLimitError("límite", retry_after=30)
        self.calls = 0
        self.answered: list[str] = []
        self.inner = MockLLMProvider()

    def decide_reply(self, request: ReplyDecisionRequest) -> ReplyDecisionResult:
        self.calls += 1
        if self.calls <= self.refusals:
            raise self.error
        self.answered.append(request.idempotency_key)
        return self.inner.decide_reply(request)


@pytest.fixture
def s(owner: Any, private_catalog_dir: Any) -> ReplyScenario:
    scenario = _scenario(owner, private_catalog_dir=private_catalog_dir)
    scenario.decision.delete()
    return scenario


def _use(monkeypatch: pytest.MonkeyPatch, provider: object) -> None:
    monkeypatch.setattr("apps.automation.services.get_llm_provider", lambda *a, **k: provider)
    monkeypatch.setattr("apps.automation.services.DNSMXResolver", MockMXResolver)


def _decide(inbound: InboundMessage, provider: object) -> ReplyDecision | None:
    return process_inbound_decision(inbound.pk, provider=provider, resolver=MockMXResolver())  # type: ignore[arg-type]


def _another_inbound(
    s: ReplyScenario,
    *,
    key: str,
    received_at: datetime,
    same_contact: bool = False,
) -> InboundMessage:
    workspace = s.contact.workspace
    if same_contact:
        contact, conversation = s.contact, s.conversation
    else:
        organization = Organization.objects.create(workspace=workspace, name=f"Cliente {key}")
        email = EmailAddress.objects.create(
            workspace=workspace,
            organization=organization,
            original_email=f"{key}@example.com",
            normalized_email=f"{key}@example.com",
            validity=EmailAddress.Validity.VALID,
            is_preferred=True,
        )
        contact = Contact.objects.create(
            workspace=workspace,
            organization=organization,
            preferred_email=email,
            created_reason=Contact.CreatedReason.HUMAN_REPLY,
            last_interaction_at=received_at,
        )
        conversation = Conversation.objects.create(
            workspace=workspace,
            contact=contact,
            connection=s.inbound.connection,
            gmail_thread_id=f"thread-{key}",
            subject="Propuesta comercial",
            last_message_at=received_at,
        )
    return InboundMessage.objects.create(
        connection=s.inbound.connection,
        organization=contact.organization,
        contact=contact,
        conversation=conversation,
        related_outbound=s.inbound.related_outbound,
        gmail_message_id=f"gmail-{key}",
        gmail_thread_id=conversation.gmail_thread_id,
        message_id=f"<{key}@example.com>",
        sender=f"Cliente <{key}@example.com>",
        recipients=[s.inbound.connection.email],
        subject="Propuesta comercial",
        external_at=received_at,
        received_at=received_at,
        body_text="¿Cuántos años de experiencia tienen?",
        classification=InboundMessage.Classification.INTERESTED,
        classification_confidence=Decimal("0.990"),
        is_human=True,
    )


# --- The shared wait ---------------------------------------------------------------------------


def test_each_model_has_its_own_wait() -> None:
    assert connection_key("openai-compatible", "https://api.groq.com/openai/v1", "a") != (
        connection_key("openai-compatible", "https://api.groq.com/openai/v1", "b")
    )
    assert connection_key("x", "https://h/v1/", "m") == connection_key("x", "https://h/v1", "m")


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (RateLimitError("límite"), True),
        (RetryableProviderError("caído"), True),
        (AmbiguousProviderError("¿se mandó?"), False),
        (AuthenticationError("clave"), False),
        (ValidationProviderError("demasiado grande"), False),
    ],
)
def test_only_quota_and_outages_are_worth_waiting_for(error: Exception, expected: bool) -> None:
    assert is_quota_wait(error) is expected


def test_the_wait_follows_what_the_provider_asked_within_bounds() -> None:
    now = timezone.now()

    assert note_quota_wait("k", RateLimitError("x", retry_after=12), now=now) == now + timedelta(
        seconds=12
    )
    assert note_quota_wait("k", RateLimitError("x", retry_after=0.2), now=now) == now + timedelta(
        seconds=MIN_WAIT_SECONDS
    )
    assert note_quota_wait(
        "k", RateLimitError("x", retry_after=86_400), now=now
    ) == now + timedelta(seconds=MAX_WAIT_SECONDS)
    assert quota_blocked_until("k", now=now) is not None
    assert quota_blocked_until("k", now=now + timedelta(seconds=MAX_WAIT_SECONDS + 1)) is None

    note_quota_ok("k")
    assert quota_blocked_until("k", now=now) is None


def test_without_a_retry_after_the_wait_backs_off() -> None:
    now = timezone.now()
    first = note_quota_wait("k", RetryableProviderError("caído"), now=now)
    second = note_quota_wait("k", RetryableProviderError("caído"), now=now)

    assert first == now + timedelta(seconds=60)
    assert second == now + timedelta(seconds=120)


# --- Replies -------------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    "error", [RateLimitError("límite", retry_after=30), RetryableProviderError("caído")]
)
def test_a_reply_without_quota_waits_in_line_instead_of_going_to_a_person(
    s: ReplyScenario, error: Exception
) -> None:
    provider = QuotaProvider(error=error)

    with pytest.raises(AwaitingAIQuota) as waiting:
        _decide(s.inbound, provider)

    assert waiting.value.retry_at > timezone.now()
    assert not ReplyDecision.objects.filter(inbound=s.inbound).exists()
    assert not HumanTask.objects.exists()
    s.inbound.refresh_from_db()
    assert s.inbound.ai_waiting_since is not None
    assert quota_blocked_until(FAKE_GATE) is not None


@pytest.mark.django_db
def test_the_task_records_a_wait_and_not_a_failure(
    s: ReplyScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(monkeypatch, QuotaProvider())

    assert process_inbound_reply_task(str(s.inbound.pk)) == WAITING_RESULT

    job = BackgroundJob.objects.get(idempotency_key=f"inbound-processing:{s.inbound.pk}")
    assert job.state == BackgroundJob.State.RETRY_WAIT
    assert job.next_retry_at is not None


@pytest.mark.django_db
def test_the_drain_answers_waiting_replies_oldest_first_once_quota_returns(
    s: ReplyScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = QuotaProvider(refusals=1)
    _use(monkeypatch, provider)
    later = _another_inbound(s, key="segundo", received_at=s.inbound.received_at + timedelta(1))

    assert process_inbound_reply_task(str(s.inbound.pk)) == WAITING_RESULT
    # The later reply gets in line behind the first one, without calling the provider.
    assert process_inbound_reply_task(str(later.pk)) == WAITING_RESULT
    assert provider.calls == 1

    note_quota_ok(FAKE_GATE)
    settled = drain_reply_queue(stop_at=time.monotonic() + 60)

    assert settled == 2
    assert provider.answered == ["reply-decision:gmail-inbound", "reply-decision:gmail-segundo"]
    assert ReplyDecision.objects.filter(inbound__in=(s.inbound, later)).count() == 2
    assert not InboundMessage.objects.filter(ai_waiting_since__isnull=False).exists()
    assert not HumanTask.objects.exists()


@pytest.mark.django_db
def test_a_reply_behind_another_waits_even_when_the_provider_is_free(s: ReplyScenario) -> None:
    provider = QuotaProvider(refusals=1)
    with pytest.raises(AwaitingAIQuota):
        _decide(s.inbound, provider)
    note_quota_ok(FAKE_GATE)
    later = _another_inbound(s, key="segundo", received_at=s.inbound.received_at + timedelta(1))

    with pytest.raises(AwaitingAIQuota):
        _decide(later, provider)

    assert provider.calls == 1


@pytest.mark.django_db
def test_a_reply_that_waited_past_the_limit_goes_to_a_person(s: ReplyScenario) -> None:
    provider = QuotaProvider(refusals=5)
    with pytest.raises(AwaitingAIQuota):
        _decide(s.inbound, provider)
    InboundMessage.objects.filter(pk=s.inbound.pk).update(
        received_at=timezone.now() - timedelta(hours=7)
    )

    decision = _decide(s.inbound, provider)

    assert decision is not None
    assert (decision.state, decision.human_reason) == (
        ReplyDecision.State.FAILED,
        "AI_UNAVAILABLE",
    )
    assert provider.calls == 1
    task = HumanTask.objects.get(inbound=s.inbound)
    assert (task.status, task.reason) == (HumanTask.Status.OPEN, "AI_UNAVAILABLE")
    assert "6 horas" in task.friendly_summary
    s.inbound.refresh_from_db()
    assert s.inbound.ai_waiting_since is None


@pytest.mark.django_db
def test_the_operator_sets_how_long_a_reply_may_wait(s: ReplyScenario) -> None:
    PromptConfiguration.objects.create(
        workspace=s.contact.workspace, owner=s.owner, reply_wait_hours=12
    )
    provider = QuotaProvider(refusals=5)
    with pytest.raises(AwaitingAIQuota):
        _decide(s.inbound, provider)
    InboundMessage.objects.filter(pk=s.inbound.pk).update(
        received_at=timezone.now() - timedelta(hours=7)
    )

    with pytest.raises(AwaitingAIQuota):
        _decide(s.inbound, provider)


@pytest.mark.django_db
def test_when_the_contact_writes_again_the_waiting_reply_goes_to_a_person(
    s: ReplyScenario,
) -> None:
    provider = QuotaProvider(refusals=5)
    with pytest.raises(AwaitingAIQuota):
        _decide(s.inbound, provider)
    again = _another_inbound(
        s, key="otra-vez", received_at=s.inbound.received_at + timedelta(1), same_contact=True
    )

    with pytest.raises(AwaitingAIQuota):
        _decide(again, provider)

    task = HumanTask.objects.get(inbound=s.inbound)
    assert task.reason == "WROTE_AGAIN_WHILE_WAITING"
    s.inbound.refresh_from_db()
    assert s.inbound.ai_waiting_since is None
    assert provider.calls == 1


@pytest.mark.django_db
def test_answering_by_hand_takes_the_reply_out_of_the_line(
    s: ReplyScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = QuotaProvider(refusals=1)
    _use(monkeypatch, provider)
    assert process_inbound_reply_task(str(s.inbound.pk)) == WAITING_RESULT
    OutboundMessage.objects.create(
        kind=OutboundMessage.Kind.MANUAL_REPLY,
        organization=s.contact.organization,
        contact=s.contact,
        conversation=s.conversation,
        parent_inbound=s.inbound,
        email_address=s.contact.preferred_email,
        recipient="cliente@example.com",
        recipient_normalized="cliente@example.com",
        subject="Re: Propuesta comercial",
        body_text="Te contesto yo.",
        state=OutboundMessage.State.SENT,
        delivery_mode=Campaign.DeliveryMode.LIVE,
        idempotency_key="manual:queue-test",
        sent_at=timezone.now(),
    )

    drain_reply_queue(stop_at=time.monotonic() + 60)

    s.inbound.refresh_from_db()
    assert s.inbound.ai_waiting_since is None
    assert not ReplyDecision.objects.filter(inbound=s.inbound).exists()
    assert provider.calls == 1


@pytest.mark.django_db
def test_a_rejected_request_still_goes_to_a_person_at_once(s: ReplyScenario) -> None:
    provider = QuotaProvider(error=ValidationProviderError("demasiado grande"))

    decision = _decide(s.inbound, provider)

    assert decision is not None
    assert decision.human_reason == "PROVIDER_OR_SCHEMA_FAILURE"
    assert HumanTask.objects.get(inbound=s.inbound).reason == "PROVIDER_OR_SCHEMA_FAILURE"
    s.inbound.refresh_from_db()
    assert s.inbound.ai_waiting_since is None
    assert quota_blocked_until(FAKE_GATE) is None


@pytest.mark.django_db
def test_only_one_drain_runs_at_a_time() -> None:
    cache.add(DRAIN_LOCK_KEY, "another-drain", timeout=60)

    assert drain_ai_queue() == {"replies": 0, "screening": 0}


@pytest.mark.django_db
def test_correos_shows_when_a_waiting_reply_goes_to_a_person(s: ReplyScenario) -> None:
    with pytest.raises(AwaitingAIQuota):
        _decide(s.inbound, QuotaProvider())
    client = Client()
    client.force_login(s.owner)  # type: ignore[arg-type]

    listed = client.get(reverse("api-inbound-messages")).json()["data"]
    thread = client.get(
        reverse("api-inbound-message-thread", kwargs={"inbound_id": s.inbound.pk})
    ).json()["data"]

    expected = (s.inbound.received_at + timedelta(hours=6)).isoformat()
    assert [item["ai_wait_deadline"] for item in listed] == [expected]
    assert thread["inbound"]["ai_wait_deadline"] == expected

    note_quota_ok(FAKE_GATE)
    drain_reply_queue(stop_at=time.monotonic() + 60)
    assert client.get(reverse("api-inbound-messages")).json()["data"][0]["ai_wait_deadline"] is None
