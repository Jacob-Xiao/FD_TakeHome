"""Log schema constants (PRD FR-22 / AC-12 / ADR-0019).

The authoritative logs live in SQLite (``request_attempts`` and
``run_events``); the auxiliary JSONL file and console are not authoritative.
"""

from __future__ import annotations

PHASES = frozenset({"discovery", "listing", "detail", "enrichment", "export"})
OUTCOMES = frozenset(
    {
        "success",
        "retry",
        "backoff",
        "deferred",
        "robots_denied",
        "circuit_open",
        "blocked",
        "gone",
        "failed",
        "skipped",
    }
)
EVENT_KINDS = frozenset({"phase", "circuit", "degradation", "backfill", "llm"})
LEVELS = ("debug", "info", "warn", "error")

_LEVEL_BY_OUTCOME = {
    "success": "info",
    "skipped": "info",
    "retry": "warn",
    "backoff": "warn",
    "deferred": "warn",
    "circuit_open": "warn",
    "failed": "error",
    "blocked": "error",
    "gone": "error",
    "robots_denied": "error",
}


def level_for_outcome(outcome: str) -> str:
    return _LEVEL_BY_OUTCOME.get(outcome, "info")


def normalize_event_kind(kind: str) -> str:
    """Map legacy/internal event kinds onto the FR-22 enum."""
    aliases = {
        "request": "phase",
        "enrichment": "phase",
        "export": "phase",
        "start": "phase",
        "end": "phase",
    }
    normalized = aliases.get(kind, kind)
    return normalized if normalized in EVENT_KINDS else "phase"


def validate_phase(phase: str) -> str:
    if phase not in PHASES:
        raise ValueError(f"invalid log phase: {phase!r}")
    return phase


def validate_outcome(outcome: str) -> str:
    if outcome not in OUTCOMES:
        raise ValueError(f"invalid log outcome: {outcome!r}")
    return outcome


def normalize_level(level: str) -> str:
    value = level.lower()
    if value == "warning":
        value = "warn"
    return value if value in LEVELS else "info"
