"""Retry policy (FR-15 / ADR-0010).

Exactly one place decides whether an HTTP outcome is retryable, deferred,
gone, blocked, or failed. Values come from PRD FR-15 / NFR-02.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime

from .config import HttpSettings

RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504}
NEUTRAL_STATUS = {400, 401, 404, 410}
NON_RETRYABLE_STATUS = {400, 401, 403, 404, 410, 501, 505}
CHALLENGE_MARKERS = (
    "just a moment",
    "cf-challenge",
    "attention required! | cloudflare",
    "cdn-cgi/challenge-platform",
    "px-captcha",
    "incapsula incident",
    "request unsuccessful. incapsula",
    "_incapsula_resource",
    "access denied",
    "captcha",
)
CHALLENGE_ROUTES = ("/cdn-cgi/", "/challenge", "/captcha", "/incapsula")


@dataclass
class Decision:
    kind: str  # success | retry | defer | gone | blocked | failed
    reason: str


def looks_like_challenge(status: int, body: str | None, final_url: str | None, headers: dict | None) -> bool:
    if status not in (403, 429):
        return False
    path = (final_url or "").lower()
    if any(route in path for route in CHALLENGE_ROUTES):
        return True
    lowered = (body or "")[:20000].lower()
    return any(marker in lowered for marker in CHALLENGE_MARKERS)


def parse_retry_after(value: str | None, now: datetime, cap_seconds: float) -> datetime | None:
    if not value:
        return None
    value = value.strip()
    target = None
    if value.isdigit():
        target = now + timedelta(seconds=int(value))
    else:
        try:
            parsed = parsedate_to_datetime(value)
            if parsed.tzinfo is None:
                from datetime import timezone

                parsed = parsed.replace(tzinfo=timezone.utc)
            target = parsed
        except (TypeError, ValueError):
            return None
    if target is None:
        return None
    ceiling = now + timedelta(seconds=cap_seconds)
    return min(target, ceiling)


def classify(
    status: int,
    headers: dict | None,
    body: str | None,
    final_url: str | None,
    now: datetime,
    settings: HttpSettings,
) -> Decision:
    if 200 <= status < 300:
        return Decision("success", "http_2xx")
    if status == 403 or looks_like_challenge(status, body, final_url, headers):
        return Decision("blocked", "http_403" if status == 403 else "challenge")
    if status in (404, 410):
        return Decision("gone", f"http_{status}")
    if status == 429:
        retry_after = (headers or {}).get("retry-after")
        if retry_after:
            return Decision("defer", "http_429_retry_after")
        return Decision("retry", "http_429_no_retry_after")
    if status in RETRYABLE_STATUS:
        return Decision("retry", f"http_{status}")
    if status in NEUTRAL_STATUS:
        # 400/401 do not open or reset breaker counters.
        return Decision("failed", f"http_{status}_neutral")
    if status in NON_RETRYABLE_STATUS:
        return Decision("failed", f"http_{status}")
    if 300 <= status < 400:
        return Decision("failed", f"http_{status}_unfollowed_redirect")
    # Remaining 4xx are non-retryable failures; other 5xx are retryable above.
    return Decision("failed", f"http_{status}")


def is_neutral(reason: str | None) -> bool:
    return bool(reason and reason.startswith(("http_400", "http_401", "http_404", "http_410", "gone")))


def backoff_delay(attempt: int, settings: HttpSettings, rng) -> float:
    """delay = min(8s, base * 2^(attempt-1) * U[0.75, 1.25])."""
    base = settings.backoff_base_seconds * (2 ** (attempt - 1))
    jitter = 1.0 + rng.uniform(-settings.jitter_ratio, settings.jitter_ratio)
    return min(settings.backoff_cap_seconds, base * jitter)
