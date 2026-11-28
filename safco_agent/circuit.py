"""Counting circuit breaker with half-open probes (FR-20 / ADR-0017).

Scopes: host and category. Host gate wins. Counting unit is the terminal
outcome of one logical request (after all retries). Neutral outcomes
(gone / 400 / 401 / 404 / 410 / robots denial / deferred) neither increment
nor reset counters. A probe is single-flight, carries a monotonic epoch, and
never retries.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .config import CircuitSettings
from .models import ScopeState
from .util import Clock


@dataclass
class ScopeRecord:
    scope: str
    key: str
    state: str = ScopeState.CLOSED.value
    failures: int = 0
    opens: int = 0
    cooldown_multiplier: int = 1
    open_until: datetime | None = None
    epoch: int = 0
    probe_epoch: int | None = None
    probe_lease_until: datetime | None = None
    opened_by_host: bool = False
    opened_at: datetime | None = None
    open_total_seconds: float = 0.0

    def to_row(self) -> dict:
        return {
            "scope": self.scope,
            "key": self.key,
            "state": self.state,
            "failures": self.failures,
            "opens": self.opens,
            "cooldown_multiplier": self.cooldown_multiplier,
            "open_until": self.open_until.isoformat() if self.open_until else None,
            "epoch": self.epoch,
            "probe_epoch": self.probe_epoch,
            "probe_lease_until": self.probe_lease_until.isoformat() if self.probe_lease_until else None,
            "opened_by_host": int(self.opened_by_host),
            "opened_at": self.opened_at.isoformat() if self.opened_at else None,
            "open_total_seconds": self.open_total_seconds,
        }

    @classmethod
    def from_row(cls, row: dict) -> "ScopeRecord":
        def dt(value):
            return datetime.fromisoformat(value) if value else None

        return cls(
            scope=row["scope"],
            key=row["key"],
            state=row["state"],
            failures=row["failures"],
            opens=row["opens"],
            cooldown_multiplier=row["cooldown_multiplier"],
            open_until=dt(row.get("open_until")),
            epoch=row["epoch"],
            probe_epoch=row.get("probe_epoch"),
            probe_lease_until=dt(row.get("probe_lease_until")),
            opened_by_host=bool(row.get("opened_by_host", 0)),
            opened_at=dt(row.get("opened_at")),
            open_total_seconds=row.get("open_total_seconds", 0.0),
        )


@dataclass
class Gate:
    allow: bool
    pause: bool = False
    reason: str = ""


@dataclass
class CircuitEvent:
    kind: str
    scope: str
    key: str
    reason: str
    at: datetime
    state: str
    detail: dict = field(default_factory=dict)


class CircuitRegistry:
    def __init__(self, settings: CircuitSettings, clock: Clock) -> None:
        self.settings = settings
        self.clock = clock
        self._scopes: dict[tuple[str, str], ScopeRecord] = {}
        self.events: list[CircuitEvent] = []
        self.probe_results: list[dict] = []

    # -- state access -----------------------------------------------------
    def _get(self, scope: str, key: str) -> ScopeRecord:
        record = self._scopes.get((scope, key))
        if record is None:
            record = ScopeRecord(scope=scope, key=key)
            self._scopes[(scope, key)] = record
        return record

    def host_record(self, host: str) -> ScopeRecord:
        return self._get("host", host)

    def category_record(self, category_id: str) -> ScopeRecord:
        return self._get("category", category_id)

    def epoch_for(self, host: str, category_id: str) -> int:
        return max(self.host_record(host).epoch, self.category_record(category_id).epoch)

    # -- transitions ------------------------------------------------------
    def tick(self, now: datetime | None = None) -> list[CircuitEvent]:
        now = now or self.clock.now()
        events = []
        for record in self._scopes.values():
            if record.state == ScopeState.OPEN.value and record.open_until and record.open_until <= now:
                if record.opened_at:
                    record.open_total_seconds += max(0.0, (now - record.opened_at).total_seconds())
                record.state = ScopeState.HALF_OPEN.value
                record.opened_at = None
                record.probe_epoch = None
                record.probe_lease_until = None
                event = CircuitEvent("half_open", record.scope, record.key, "cooldown_elapsed", now, record.state)
                events.append(event)
                self.events.append(event)
        return events

    def _cooldown_base(self, scope: str) -> float:
        return (
            self.settings.category_cooldown_seconds
            if scope == "category"
            else self.settings.host_cooldown_seconds
        )

    def _open(self, record: ScopeRecord, now: datetime, reason: str, by_host: bool = False) -> None:
        if record.state in (ScopeState.OPEN.value, ScopeState.HALF_OPEN.value):
            record.cooldown_multiplier = min(
                record.cooldown_multiplier * 2, self.settings.multiplier_cap
            )
        else:
            record.cooldown_multiplier = 1
        duration = min(
            self._cooldown_base(record.scope) * record.cooldown_multiplier,
            self.settings.cooldown_cap_seconds,
        )
        record.state = ScopeState.OPEN.value
        record.opens += 1
        record.open_until = now + timedelta(seconds=duration)
        record.opened_at = now
        record.epoch += 1
        record.probe_epoch = None
        record.probe_lease_until = None
        record.opened_by_host = by_host
        event = CircuitEvent(
            "open",
            record.scope,
            record.key,
            reason,
            now,
            record.state,
            {
                "cooldown_seconds": duration,
                "cooldown_multiplier": record.cooldown_multiplier,
                "open_until": record.open_until.isoformat(),
                "epoch": record.epoch,
            },
        )
        self.events.append(event)

    def _close(self, record: ScopeRecord, now: datetime, reason: str) -> None:
        if record.state == ScopeState.OPEN.value and record.opened_at:
            record.open_total_seconds += max(0.0, (now - record.opened_at).total_seconds())
        record.state = ScopeState.CLOSED.value
        record.failures = 0
        record.cooldown_multiplier = 1
        record.open_until = None
        record.opened_at = None
        record.probe_epoch = None
        record.probe_lease_until = None
        record.opened_by_host = False
        self.events.append(CircuitEvent("close", record.scope, record.key, reason, now, record.state))

    # -- gates ------------------------------------------------------------
    def preflight(self, host: str, category_id: str, now: datetime | None = None) -> Gate:
        now = now or self.clock.now()
        self.tick(now)
        host_rec = self.host_record(host)
        if host_rec.state == ScopeState.OPEN.value:
            return Gate(False, True, "host_open")
        if host_rec.state == ScopeState.HALF_OPEN.value:
            return Gate(False, True, "host_half_open_probe_pending")
        cat_rec = self.category_record(category_id)
        if cat_rec.state == ScopeState.OPEN.value:
            return Gate(False, False, "category_open")
        if cat_rec.state == ScopeState.HALF_OPEN.value:
            return Gate(False, False, "category_half_open_probe_pending")
        return Gate(True)

    def acquire_probe(
        self, scope: str, key: str, host: str, category_id: str, now: datetime | None = None
    ) -> tuple[int | None, str]:
        """Reserve the single half-open probe. Returns (epoch, reason)."""
        now = now or self.clock.now()
        self.tick(now)
        host_rec = self.host_record(host)
        if scope == "category":
            if host_rec.state == ScopeState.OPEN.value:
                return None, "host_open"
            if host_rec.state == ScopeState.HALF_OPEN.value:
                return None, "host_half_open_probe_pending"
        record = self._get(scope, key)
        if record.state != ScopeState.HALF_OPEN.value:
            return None, f"scope_{record.state}"
        if record.probe_epoch is not None and record.probe_lease_until and record.probe_lease_until > now:
            return None, "probe_in_flight"
        record.probe_epoch = record.epoch
        record.probe_lease_until = now + timedelta(seconds=self.settings.probe_lease_seconds)
        return record.epoch, "probe_granted"

    # -- outcomes ---------------------------------------------------------
    def record_success(
        self, host: str, category_id: str, epoch: int, now: datetime | None = None
    ) -> None:
        now = now or self.clock.now()
        host_rec = self.host_record(host)
        cat_rec = self.category_record(category_id)
        if host_rec.epoch == epoch:
            host_rec.failures = 0
        if cat_rec.epoch == epoch:
            cat_rec.failures = 0

    def record_failure(
        self, host: str, category_id: str, epoch: int, now: datetime | None = None, reason: str = "failure"
    ) -> list[CircuitEvent]:
        now = now or self.clock.now()
        before = len(self.events)
        host_rec = self.host_record(host)
        cat_rec = self.category_record(category_id)
        if cat_rec.epoch == epoch:
            cat_rec.failures += 1
            if cat_rec.failures >= self.settings.category_failure_threshold and cat_rec.state == ScopeState.CLOSED.value:
                self._open(cat_rec, now, f"category_failure_threshold:{reason}")
        if host_rec.epoch == epoch:
            host_rec.failures += 1
            if host_rec.failures >= self.settings.host_failure_threshold and host_rec.state == ScopeState.CLOSED.value:
                self._open(host_rec, now, f"host_failure_threshold:{reason}")
        return self.events[before:]

    def record_neutral(self, host: str, category_id: str, epoch: int) -> None:
        """gone/400/401/404/410/robots: neither increment nor reset."""
        return None

    def record_block(self, host: str, category_id: str, now: datetime | None = None, reason: str = "blocked") -> list[CircuitEvent]:
        """403 or challenge page opens BOTH scopes immediately (AC-10)."""
        now = now or self.clock.now()
        before = len(self.events)
        host_rec = self.host_record(host)
        cat_rec = self.category_record(category_id)
        self._open(cat_rec, now, f"blocked:{reason}", by_host=True)
        self._open(host_rec, now, f"blocked:{reason}")
        return self.events[before:]

    def record_probe(
        self,
        scope: str,
        key: str,
        host: str,
        category_id: str,
        epoch: int,
        success: bool,
        now: datetime | None = None,
        detail: dict | None = None,
    ) -> list[str]:
        """Apply a probe outcome. Returns category ids closed as a side effect."""
        now = now or self.clock.now()
        record = self._get(scope, key)
        if record.state != ScopeState.HALF_OPEN.value or record.epoch != epoch:
            return []
        if record.probe_epoch != epoch:
            return []
        closed: list[str] = []
        self.probe_results.append(
            {"scope": scope, "key": key, "epoch": epoch, "success": success, "at": now.isoformat(), "detail": detail or {}}
        )
        if success:
            self._close(record, now, "probe_success")
            if scope == "host":
                for other in self._scopes.values():
                    if (
                        other.scope == "category"
                        and other.state in (ScopeState.OPEN.value, ScopeState.HALF_OPEN.value)
                        and other.opened_by_host
                    ):
                        self._close(other, now, "host_probe_success")
                        closed.append(other.key)
        else:
            self._open(record, now, "probe_failed")
        return closed

    # -- persistence ------------------------------------------------------
    def rows(self) -> list[dict]:
        return [record.to_row() for record in self._scopes.values()]

    def load_rows(self, rows: list[dict]) -> None:
        self._scopes = {}
        for row in rows:
            record = ScopeRecord.from_row(row)
            self._scopes[(record.scope, record.key)] = record

    def summary(self) -> dict:
        scopes = []
        for record in self._scopes.values():
            scopes.append(
                {
                    "scope": record.scope,
                    "key": record.key,
                    "state": record.state,
                    "opens": record.opens,
                    "failures": record.failures,
                    "cooldown_multiplier": record.cooldown_multiplier,
                    "open_until": record.open_until.isoformat() if record.open_until else None,
                    "open_total_seconds": round(record.open_total_seconds, 3),
                    "epoch": record.epoch,
                }
            )
        return {
            "scopes": scopes,
            "events": [
                {
                    "kind": e.kind,
                    "scope": e.scope,
                    "key": e.key,
                    "reason": e.reason,
                    "at": e.at.isoformat(),
                    "state": e.state,
                    "detail": e.detail,
                }
                for e in self.events
            ],
            "probes": self.probe_results,
            "open_count": sum(r.opens for r in self._scopes.values()),
            "open_seconds_total": round(sum(r.open_total_seconds for r in self._scopes.values()), 3),
        }

    def open_scope_keys(self) -> list[tuple[str, str]]:
        return [
            (r.scope, r.key)
            for r in self._scopes.values()
            if r.state == ScopeState.OPEN.value
        ]
