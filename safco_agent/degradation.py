"""Run-level degradation ladder D0-D3 (FR-21 / ADR-0018).

A single reducer computes the highest qualifying level after every event.
Budget-driven levels are sticky for the run; failure-driven D2 can recover
after three consecutive evaluations that no longer qualify (hysteresis).
Host `open` is a pause state, not a degradation trigger.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .config import DegradationSettings
from .models import DegradationLevel
from .util import Clock


@dataclass
class DegradationEvent:
    level: int
    previous: int
    trigger: str
    changed_at: str
    skipped_levels: list[int]
    metrics: dict


class DegradationReducer:
    def __init__(
        self,
        settings: DegradationSettings,
        clock: Clock,
        initial_plan_count: int = 0,
        level: int = 0,
        sticky_floor: int = 0,
        failure_streak: int = 0,
        events: list[dict] | None = None,
    ) -> None:
        self.settings = settings
        self.clock = clock
        self.initial_plan_count = max(0, initial_plan_count)
        self.level = level
        self.sticky_floor = sticky_floor
        self.failure_streak = failure_streak
        self.events: list[DegradationEvent] = []
        for event in events or []:
            self.events.append(DegradationEvent(**event))

    def set_initial_plan(self, count: int) -> None:
        if count > 0:
            self.initial_plan_count = count

    def _metrics(
        self,
        now_monotonic: float,
        deadline_monotonic: float,
        budget_seconds: float,
        terminated_count: int,
        detail_terminated: int,
        detail_failures: int,
        executable_remaining: bool,
        detail_scope_open: bool,
    ) -> dict:
        remaining_budget = max(0.0, deadline_monotonic - now_monotonic) / budget_seconds if budget_seconds > 0 else 0.0
        completion = (
            terminated_count / self.initial_plan_count if self.initial_plan_count > 0 else 1.0
        )
        failure_rate = detail_failures / detail_terminated if detail_terminated > 0 else 0.0
        return {
            "remaining_budget_ratio": round(remaining_budget, 4),
            "completion_ratio": round(completion, 4),
            "detail_terminated": detail_terminated,
            "detail_failures": detail_failures,
            "detail_failure_rate": round(failure_rate, 4),
            "executable_remaining": executable_remaining,
            "detail_scope_open": detail_scope_open,
        }

    def evaluate(
        self,
        now_monotonic: float,
        deadline_monotonic: float,
        budget_seconds: float,
        terminated_count: int,
        detail_terminated: int = 0,
        detail_failures: int = 0,
        executable_remaining: bool = True,
        detail_scope_open: bool = False,
        now_wall: datetime | None = None,
    ) -> int:
        now_wall = now_wall or self.clock.now()
        metrics = self._metrics(
            now_monotonic,
            deadline_monotonic,
            budget_seconds,
            terminated_count,
            detail_terminated,
            detail_failures,
            executable_remaining,
            detail_scope_open,
        )
        budget = metrics["remaining_budget_ratio"]
        completion = metrics["completion_ratio"]
        failure_rate = metrics["detail_failure_rate"]

        target = int(DegradationLevel.D0)
        trigger = "normal"

        if not executable_remaining:
            target = int(DegradationLevel.D3)
            trigger = "no_executable_work"
            self.sticky_floor = max(self.sticky_floor, 3)
        elif budget < self.settings.d3_remaining_budget_ratio:
            target = int(DegradationLevel.D3)
            trigger = "budget_below_d3_threshold"
            self.sticky_floor = max(self.sticky_floor, 3)
        elif detail_scope_open:
            target = int(DegradationLevel.D2)
            trigger = "detail_scope_open"
        elif (
            detail_terminated >= self.settings.d2_min_detail_requests
            and failure_rate >= self.settings.d2_failure_rate
        ):
            target = int(DegradationLevel.D2)
            trigger = "detail_failure_rate"
        elif budget < self.settings.d1_remaining_budget_ratio and completion < self.settings.d1_completion_ratio:
            target = int(DegradationLevel.D1)
            trigger = "budget_and_completion"
            self.sticky_floor = max(self.sticky_floor, 1)

        computed = max(target, self.sticky_floor)

        if computed > self.level:
            previous = self.level
            skipped = list(range(previous + 1, computed))
            self.level = computed
            self.failure_streak = 0
            event = DegradationEvent(
                level=computed,
                previous=previous,
                trigger=trigger,
                changed_at=now_wall.isoformat(),
                skipped_levels=skipped,
                metrics=metrics,
            )
            self.events.append(event)
        elif computed < self.level:
            if self.level == int(DegradationLevel.D2) and self.sticky_floor < int(DegradationLevel.D2):
                self.failure_streak += 1
                if self.failure_streak >= self.settings.hysteresis_evaluations:
                    previous = self.level
                    self.level = max(computed, self.sticky_floor)
                    self.failure_streak = 0
                    self.events.append(
                        DegradationEvent(
                            level=self.level,
                            previous=previous,
                            trigger="hysteresis_recovery",
                            changed_at=now_wall.isoformat(),
                            skipped_levels=[],
                            metrics=metrics,
                        )
                    )
            # Budget-driven levels never recover within the run.
        else:
            self.failure_streak = 0
        return self.level

    def state(self) -> dict:
        return {
            "level": self.level,
            "sticky_floor": self.sticky_floor,
            "failure_streak": self.failure_streak,
            "initial_plan_count": self.initial_plan_count,
            "events": [event.__dict__ for event in self.events],
        }

    def report(self) -> dict:
        return {
            "degradation_level": self.level,
            "sticky_floor": self.sticky_floor,
            "events": [event.__dict__ for event in self.events],
            "skipped_levels": [
                level for event in self.events for level in event.skipped_levels
            ],
        }

    def allow_enrichment(self) -> bool:
        return self.level < int(DegradationLevel.D1)

    def allow_backfill(self) -> bool:
        return self.level < int(DegradationLevel.D2)
