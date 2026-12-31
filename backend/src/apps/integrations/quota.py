"""A shared wait for an AI connection that ran out of quota or is briefly unavailable.

When a provider answers "too many requests" (or is down for a moment), every caller of the same
connection — provider, address and model — should wait instead of hammering it or giving up.
The wait lives in the cache: losing it only costs one more rejected call, which closes the gate
again. Order and deadlines live in PostgreSQL with the work that waits.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta

from django.core.cache import cache
from django.utils import timezone

from apps.integrations.contracts import (
    AmbiguousProviderError,
    ProviderError,
    RateLimitError,
    RetryableProviderError,
)

GATE_KEY_PREFIX = "ai-quota-gate"
MIN_WAIT_SECONDS = 5
MAX_WAIT_SECONDS = 60 * 60
BACKOFF_BASE_SECONDS = 60
BACKOFF_MAX_SECONDS = 15 * 60
# Long enough to outlive the longest wait, short enough to forget an old failure streak.
GATE_TTL_SECONDS = 2 * 60 * 60


def connection_key(provider: str, base_url: str, model: str) -> str:
    """One gate per connection. Groq, for example, counts each model's quota apart."""

    raw = "\x1f".join((provider.strip(), base_url.strip().rstrip("/"), model.strip()))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def is_quota_wait(error: BaseException) -> bool:
    """Errors worth waiting for: rate limits, outages and timeouts. A rejected or invalid
    request, a bad key or a malformed answer does not get better by waiting."""

    return isinstance(error, RetryableProviderError) and not isinstance(
        error, AmbiguousProviderError
    )


def _cache_key(key: str) -> str:
    return f"{GATE_KEY_PREFIX}:{key}"


def quota_blocked_until(key: str, *, now: datetime | None = None) -> datetime | None:
    """When the connection may be called again, or None when it may be called now."""

    state = cache.get(_cache_key(key))
    if not isinstance(state, dict):
        return None
    until = state.get("until")
    if not isinstance(until, str):
        return None
    try:
        moment = datetime.fromisoformat(until)
    except ValueError:
        return None
    return moment if moment > (now or timezone.now()) else None


def note_quota_wait(key: str, error: ProviderError, *, now: datetime | None = None) -> datetime:
    """Close the gate for as long as the provider asked, or back off when it did not say."""

    moment = now or timezone.now()
    state = cache.get(_cache_key(key))
    failures = int(state.get("failures", 0)) + 1 if isinstance(state, dict) else 1
    retry_after = error.retry_after if isinstance(error, RateLimitError) else None
    if retry_after is not None and retry_after > 0:
        seconds = float(retry_after)
    else:
        seconds = float(min(BACKOFF_MAX_SECONDS, BACKOFF_BASE_SECONDS * 2 ** (failures - 1)))
    seconds = max(MIN_WAIT_SECONDS, min(MAX_WAIT_SECONDS, seconds))
    until = moment + timedelta(seconds=seconds)
    cache.set(
        _cache_key(key),
        {"until": until.isoformat(), "failures": failures},
        timeout=GATE_TTL_SECONDS,
    )
    return until


def note_quota_ok(key: str) -> None:
    cache.delete(_cache_key(key))
