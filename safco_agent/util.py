"""Shared utilities: clocks, URL hygiene, robots matching, parsing helpers."""

from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Iterable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "utm_id", "gclid", "fbclid", "msclkid", "mc_cid", "mc_eid", "_gl",
    "cmpid", "ref", "referrer", "source", "srsltid", "yclid", "igshid",
}
SENSITIVE_PARAMS = {
    "sid", "session", "sessionid", "token", "auth", "apikey", "api_key",
    "key", "password", "passwd", "email", "e", "uenc", "form_key",
}
PRODUCT_PATH_RE = re.compile(r"^/product/[a-z0-9][a-z0-9\-]*$", re.I)
PAGINATION_PARAMS = {"page", "p", "product_list_limit"}

PACK_UNIT_ALIASES = {"pkg": "pack", "pk": "pack", "cs": "case", "bx": "box"}
PACK_UNITS = "box|case|pack|bag|bottle|vial|kit|pair|roll|jar|tube|sleeve|pkg|pk|cs|bx"
PACK_RE = re.compile(
    rf"(?P<count>\d{{1,6}}(?:,\d{{3}})*(?:\.\d+)?)\s*(?:/|per\s+)\s*(?P<unit>{PACK_UNITS})\b",
    re.I,
)
PACK_ALT_RE = re.compile(
    rf"(?P<count>\d{{1,6}}(?:,\d{{3}})*)\s+(?:gloves?|pairs?|pieces?|units?)\s+per\s+(?P<unit>{PACK_UNITS})\b",
    re.I,
)
PACK_OF_RE = re.compile(
    rf"(?P<unit>{PACK_UNITS})\s+of\s+(?P<count>\d{{1,6}}(?:,\d{{3}})*)\b",
    re.I,
)
# "50 pairs/box" keeps the "pairs" measure (FR-08 / AC-03); plain counts such
# as "300 gloves per box" stay as "300/box" through PACK_ALT_RE.
PACK_PAIRS_RE = re.compile(
    rf"(?<![\d.])(?P<count>\d{{1,6}}(?:,\d{{3}})*)\s+(?P<measure>pairs?)\s*(?:/|per\s+)\s*(?P<unit>{PACK_UNITS})\b",
    re.I,
)
# "5-pack" / "25-pack": the OraSoothe rule gap (AC-03). The leading lookbehind
# prevents matching a suffix of a longer number or a fractional literal.
PACK_HYPHEN_RE = re.compile(
    rf"(?<![\d.])(?P<count>\d{{1,6}}(?:,\d{{3}})*)\s*-\s*(?P<unit>{PACK_UNITS})\b",
    re.I,
)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


class Clock:
    """Injectable clock. Persisted times are UTC wall-clock; budgets use monotonic."""

    def monotonic(self) -> float:
        return time.monotonic()

    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            time.sleep(seconds)


class FakeClock(Clock):
    def __init__(self, start: datetime | None = None, mono: float = 1000.0) -> None:
        self._now = start or datetime(2026, 1, 1, tzinfo=timezone.utc)
        self._mono = mono
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self._mono

    def now(self) -> datetime:
        return self._now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.advance(seconds)

    def advance(self, seconds: float) -> None:
        self._mono += seconds
        self._now += timedelta(seconds=seconds)


def scrub_url(url: str) -> str:
    """Remove credentials and redact sensitive query values before logging."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<invalid-url>"
    query = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if key.lower() in SENSITIVE_PARAMS:
            query.append((key, "***"))
        else:
            query.append((key, value))
    netloc = parts.netloc
    if "@" in netloc:
        netloc = "***@" + netloc.split("@", 1)[1]
    return urlunsplit((parts.scheme, netloc, parts.path, urlencode(query, safe="*"), ""))


def is_pagination_url(url: str) -> bool:
    """P0: Next navigates to ?page=N (robots-disallowed); ?p/?product_list_limit
    are also not valid/compliant full-list entries. Never send these."""
    try:
        query = parse_qsl(urlsplit(url).query, keep_blank_values=True)
    except ValueError:
        return False
    return any(key.lower() in PAGINATION_PARAMS for key, _ in query)


def canonicalize_product_url(url: str, base: str | None = None) -> str | None:
    """Return a normalized absolute product URL, or None if it is not a product path."""
    from urllib.parse import urljoin

    if base:
        url = urljoin(base, url)
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https"):
        return None
    if not parts.netloc:
        return None
    path = re.sub(r"/+", "/", parts.path).rstrip("/") or "/"
    if not PRODUCT_PATH_RE.match(path):
        return None
    kept = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k.lower() not in TRACKING_PARAMS and k.lower() not in SENSITIVE_PARAMS
    ]
    return urlunsplit(("https", parts.netloc.lower(), path, urlencode(kept), ""))


def product_id_for(canonical_url: str) -> str:
    return hashlib.sha1(canonical_url.encode("utf-8")).hexdigest()[:16]


def item_id_for(category_id: str, canonical_url: str) -> str:
    raw = f"{category_id}|{canonical_url}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def target_ref_for(url: str) -> str:
    """Opaque, deterministic, secret-free handle for the manifest."""
    raw = url.encode("utf-8")
    import base64

    return "u_" + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def url_from_target_ref(ref: str) -> str:
    import base64

    if not ref.startswith("u_"):
        raise ValueError("not a target_ref")
    data = ref[2:]
    data += "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data.encode("ascii")).decode("utf-8")


def parse_price_text(text: str | None) -> tuple[Decimal | None, str | None]:
    """Extract the first decimal amount from display text; returns (amount, currency)."""
    if not text:
        return None, None
    currency = None
    if "$" in text or "USD" in text.upper():
        currency = "USD"
    match = re.search(r"(?<![\d.])(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)", text)
    if not match:
        return None, currency
    try:
        return Decimal(match.group(1).replace(",", "")), currency
    except InvalidOperation:
        return None, currency


def parse_pack_size(*texts: str | None) -> str | None:
    for text in texts:
        if not text:
            continue
        pairs = PACK_PAIRS_RE.search(text)
        if pairs:
            count = pairs.group("count").replace(",", "")
            unit = PACK_UNIT_ALIASES.get(pairs.group("unit").lower(), pairs.group("unit").lower())
            return f"{count} {pairs.group('measure').lower()}/{unit}"
        for pattern in (PACK_RE, PACK_ALT_RE, PACK_OF_RE, PACK_HYPHEN_RE):
            match = pattern.search(text)
            if match:
                count = match.group("count").replace(",", "")
                unit = match.group("unit").lower()
                unit = PACK_UNIT_ALIASES.get(unit, unit)
                return f"{count}/{unit}"
    return None


def to_minor(amount: Decimal | None) -> int | None:
    if amount is None:
        return None
    return int((amount * 100).quantize(Decimal("1"), rounding="ROUND_HALF_UP"))


def fmt_amount(minor: int | None) -> str | None:
    if minor is None:
        return None
    return f"{Decimal(minor) / 100:.2f}"


def normalize_space(text: str | None) -> str | None:
    if text is None:
        return None
    text = re.sub(r"[\u00a0\t\r]+", " ", text)
    text = re.sub(r" +", " ", text).strip()
    return text or None


def compact_json(value) -> str:
    import json

    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


# ---------------------------------------------------------------------------
# robots.txt (RFC 9309: wildcard `*`, end anchor `$`, longest match wins,
# allow wins ties). Python's stdlib robotparser does not support mid-pattern
# wildcards, which matters for this site (`Disallow: /*?page=`).
# ---------------------------------------------------------------------------

@dataclass
class RobotsCheck:
    allowed: bool
    reason: str


class RobotsRules:
    def __init__(self, rules: Iterable[tuple[bool, str]] | None = None) -> None:
        self.rules = list(rules or [])

    @classmethod
    def parse(cls, text: str, user_agent: str = "*") -> "RobotsRules":
        groups: list[tuple[list[str], list[tuple[bool, str]]]] = []
        current_agents: list[str] = []
        current_rules: list[tuple[bool, str]] = []
        in_rules = False

        def flush() -> None:
            nonlocal current_agents, current_rules, in_rules
            if current_agents:
                groups.append((current_agents, current_rules))
            current_agents, current_rules, in_rules = [], [], False

        for raw in text.splitlines():
            line = raw.split("#", 1)[0].strip()
            if not line or ":" not in line:
                continue
            key, value = line.split(":", 1)
            key = key.strip().lower()
            value = value.strip()
            if key == "user-agent":
                if in_rules:
                    flush()
                current_agents.append(value)
            elif key in ("allow", "disallow"):
                in_rules = True
                current_rules.append((key == "allow", value))
            elif key == "sitemap":
                continue
        flush()

        token = user_agent.lower()
        best: list[tuple[bool, str]] = []
        best_len = -1
        star: list[tuple[bool, str]] = []
        for agents, rules in groups:
            lower = [a.lower() for a in agents]
            if "*" in lower:
                if not star:
                    star = rules
            for agent in lower:
                if agent != "*" and agent and agent in token and len(agent) > best_len:
                    best = rules
                    best_len = len(agent)
        chosen = best if best_len >= 0 else star
        return cls(chosen)

    @staticmethod
    def _matches(path: str, pattern: str) -> bool:
        if pattern == "":
            return False
        anchored = pattern.endswith("$")
        body = pattern[:-1] if anchored else pattern
        regex = "^" + re.escape(body).replace(r"\*", ".*")
        if anchored:
            regex += "$"
        try:
            return re.match(regex, path) is not None
        except re.error:
            return False

    def check(self, url: str) -> RobotsCheck:
        parts = urlsplit(url)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        best_len = -1
        allowed = True
        for is_allow, pattern in self.rules:
            if self._matches(path, pattern):
                # Longest matching pattern wins; allow wins ties.
                length = len(pattern)
                if length > best_len or (length == best_len and is_allow):
                    best_len = length
                    allowed = is_allow
        return RobotsCheck(allowed, "robots_allow" if allowed else "robots_deny")
