from __future__ import annotations

from datetime import timedelta

from safco_agent.circuit import CircuitRegistry
from safco_agent.config import CircuitSettings, DegradationSettings, HttpSettings
from safco_agent.degradation import DegradationReducer
from safco_agent.models import ScopeState
from safco_agent.retry import backoff_delay, classify, parse_retry_after
from safco_agent.util import FakeClock, RobotsRules

ROBOTS = """
User-agent: *
Disallow: /checkout/
Disallow: /*?page=
Disallow: /*?p=
Disallow: /*SID=
Disallow: /catalogsearch/
Allow: /catalog/gloves?page=1

User-agent: BadBot
Disallow: /
"""


def test_robots_blocks_page_query_and_allows_plain_pages() -> None:
    rules = RobotsRules.parse(ROBOTS, "SafcoAgent/0.1")
    assert rules.check("https://www.safcodental.com/catalog/gloves").allowed
    assert not rules.check("https://www.safcodental.com/catalog/gloves?page=2").allowed
    assert not rules.check("https://www.safcodental.com/catalog/gloves?p=2").allowed
    assert rules.check("https://www.safcodental.com/catalog/gloves?page=1").allowed  # longest match wins
    assert rules.check("https://www.safcodental.com/catalog/gloves?product_list_limit=all").allowed
    assert not rules.check("https://www.safcodental.com/checkout/cart/").allowed
    assert not rules.check("https://www.safcodental.com/catalog/gloves?SID=abc").allowed


def test_robots_specific_user_agent_group() -> None:
    bad = RobotsRules.parse(ROBOTS, "BadBot/1.0")
    assert not bad.check("https://www.safcodental.com/catalog/gloves").allowed
    star = RobotsRules.parse(ROBOTS, "OtherBot/1.0")
    assert star.check("https://www.safcodental.com/product/x").allowed


def test_retry_classification_matrix() -> None:
    settings = HttpSettings()
    now = FakeClock().now()
    assert classify(200, {}, "", None, now, settings).kind == "success"
    assert classify(408, {}, "", None, now, settings).kind == "retry"
    assert classify(425, {}, "", None, now, settings).kind == "retry"
    assert classify(500, {}, "", None, now, settings).kind == "retry"
    assert classify(503, {}, "", None, now, settings).kind == "retry"
    assert classify(429, {}, "", None, now, settings).kind == "retry"
    assert classify(429, {"retry-after": "30"}, "", None, now, settings).kind == "defer"
    assert classify(403, {}, "", None, now, settings).kind == "blocked"
    assert classify(404, {}, "", None, now, settings).kind == "gone"
    assert classify(410, {}, "", None, now, settings).kind == "gone"
    assert classify(401, {}, "", None, now, settings).kind == "failed"
    assert classify(501, {}, "", None, now, settings).kind == "failed"
    assert classify(403, {}, "Just a moment...", None, now, settings).kind == "blocked"


def test_retry_after_is_capped() -> None:
    now = FakeClock().now()
    target = parse_retry_after("3600", now, 60)
    assert (target - now).total_seconds() == 60


def test_backoff_bounds_and_growth() -> None:
    import random

    settings = HttpSettings()
    rng = random.Random(1)
    delay1 = backoff_delay(1, settings, rng)
    delay2 = backoff_delay(2, settings, rng)
    assert 0.75 <= delay1 <= 1.25
    assert 1.5 <= delay2 <= 2.5
    rng = random.Random(2)
    assert all(backoff_delay(9, settings, rng) <= 8.0 for _ in range(20))


def registry(clock: FakeClock) -> CircuitRegistry:
    return CircuitRegistry(CircuitSettings(), clock)


def test_category_threshold_boundary() -> None:
    clock = FakeClock()
    breaker = registry(clock)
    for index in range(4):
        breaker.record_failure("safcodental.com", "gloves", breaker.epoch_for("safcodental.com", "gloves"))
    assert breaker.category_record("gloves").state == ScopeState.CLOSED.value
    breaker.record_failure("safcodental.com", "gloves", breaker.epoch_for("safcodental.com", "gloves"))
    assert breaker.category_record("gloves").state == ScopeState.OPEN.value
    assert breaker.category_record("gloves").failures == 5


def test_host_threshold_boundary() -> None:
    clock = FakeClock()
    breaker = registry(clock)
    for index in range(9):
        breaker.record_failure("safcodental.com", f"cat{index}", breaker.epoch_for("safcodental.com", f"cat{index}"))
    assert breaker.host_record("safcodental.com").state == ScopeState.CLOSED.value
    breaker.record_failure("safcodental.com", "cat9", breaker.epoch_for("safcodental.com", "cat9"))
    assert breaker.host_record("safcodental.com").state == ScopeState.OPEN.value


def test_open_blocks_sends_and_half_open_probe_is_single() -> None:
    clock = FakeClock()
    breaker = registry(clock)
    for _ in range(5):
        breaker.record_failure("safcodental.com", "gloves", breaker.epoch_for("safcodental.com", "gloves"))
    assert breaker.preflight("safcodental.com", "gloves").allow is False
    clock.advance(301)
    breaker.tick(clock.now())
    normal = breaker.preflight("safcodental.com", "gloves")
    assert normal.allow is False and normal.reason == "category_half_open_probe_pending"
    epoch, reason = breaker.acquire_probe("category", "gloves", "safcodental.com", "gloves")
    assert epoch is not None and reason == "probe_granted"
    second_epoch, second_reason = breaker.acquire_probe("category", "gloves", "safcodental.com", "gloves")
    assert second_epoch is None and second_reason == "probe_in_flight"
    closed = breaker.record_probe("category", "gloves", "safcodental.com", "gloves", epoch, True)
    assert breaker.category_record("gloves").state == ScopeState.CLOSED.value
    assert breaker.category_record("gloves").failures == 0
    assert closed == []


def test_probe_failure_doubles_cooldown_and_caps() -> None:
    clock = FakeClock()
    breaker = registry(clock)
    for _ in range(5):
        breaker.record_failure("safcodental.com", "gloves", breaker.epoch_for("safcodental.com", "gloves"))
    first_open_until = breaker.category_record("gloves").open_until
    assert (first_open_until - clock.now()).total_seconds() == 300
    for expected_multiplier, expected in ((2, 600), (4, 1200), (8, 1800), (16, 1800)):
        clock.advance(breaker.category_record("gloves").open_until and 2000)
        breaker.tick(clock.now())
        epoch, _ = breaker.acquire_probe("category", "gloves", "safcodental.com", "gloves")
        assert epoch is not None
        breaker.record_probe("category", "gloves", "safcodental.com", "gloves", epoch, False)
        record = breaker.category_record("gloves")
        assert record.cooldown_multiplier == expected_multiplier
        remaining = (record.open_until - clock.now()).total_seconds()
        assert abs(remaining - expected) < 2


def test_403_opens_both_scopes_and_host_probe_closes_categories() -> None:
    clock = FakeClock()
    breaker = registry(clock)
    breaker.record_block("safcodental.com", "gloves")
    assert breaker.host_record("safcodental.com").state == ScopeState.OPEN.value
    assert breaker.category_record("gloves").state == ScopeState.OPEN.value
    assert breaker.category_record("gloves").opened_by_host is True
    clock.advance(601)
    breaker.tick(clock.now())
    epoch, reason = breaker.acquire_probe("host", "safcodental.com", "safcodental.com", "gloves")
    assert epoch is not None, reason
    closed = breaker.record_probe("host", "safcodental.com", "safcodental.com", "gloves", epoch, True)
    assert "gloves" in closed
    assert breaker.host_record("safcodental.com").state == ScopeState.CLOSED.value
    assert breaker.category_record("gloves").state == ScopeState.CLOSED.value


def test_category_probe_does_not_close_host() -> None:
    clock = FakeClock()
    breaker = registry(clock)
    for _ in range(5):
        breaker.record_failure("safcodental.com", "gloves", breaker.epoch_for("safcodental.com", "gloves"))
    clock.advance(301)
    breaker.tick(clock.now())
    epoch, _ = breaker.acquire_probe("category", "gloves", "safcodental.com", "gloves")
    breaker.record_probe("category", "gloves", "safcodental.com", "gloves", epoch, True)
    assert breaker.category_record("gloves").state == ScopeState.CLOSED.value
    # host never opened in this scenario
    assert breaker.host_record("safcodental.com").state == ScopeState.CLOSED.value


def test_stale_epoch_results_are_ignored() -> None:
    clock = FakeClock()
    breaker = registry(clock)
    stale_epoch = breaker.epoch_for("safcodental.com", "gloves")
    for _ in range(5):
        breaker.record_failure("safcodental.com", "gloves", stale_epoch)
    open_record = breaker.category_record("gloves")
    assert open_record.state == ScopeState.OPEN.value
    breaker.record_success("safcodental.com", "gloves", stale_epoch)
    assert breaker.category_record("gloves").failures == 5  # stale success cannot reset


def degradation(clock: FakeClock, plan: int = 20) -> DegradationReducer:
    return DegradationReducer(DegradationSettings(), clock, initial_plan_count=plan)


def test_d1_requires_budget_and_completion() -> None:
    clock = FakeClock()
    reducer = degradation(clock)
    # budget 40% but completion 60% -> no D1
    assert reducer.evaluate(600, 1000, 1000, 12) == 0
    # completion 20% and budget 40% -> D1
    assert reducer.evaluate(600, 1000, 1000, 4) == 1
    # budget recovers but budget-tier degradation is sticky
    assert reducer.evaluate(0, 1000, 1000, 20) == 1


def test_d2_sample_boundary_and_denominator() -> None:
    clock = FakeClock()
    reducer = degradation(clock)
    assert reducer.evaluate(0, 1000, 1000, 5, detail_terminated=9, detail_failures=5) == 0
    assert reducer.evaluate(0, 1000, 1000, 5, detail_terminated=10, detail_failures=5) == 2


def test_d2_skip_levels_and_hysteresis_recovery() -> None:
    clock = FakeClock()
    reducer = degradation(clock)
    level = reducer.evaluate(0, 1000, 1000, 2, detail_terminated=10, detail_failures=6)
    assert level == 2
    assert reducer.report()["skipped_levels"] == [1]
    # failure condition disappears: recovery needs 3 consecutive evaluations
    assert reducer.evaluate(0, 1000, 1000, 20, detail_terminated=20, detail_failures=1) == 2
    assert reducer.evaluate(0, 1000, 1000, 20, detail_terminated=20, detail_failures=1) == 2
    assert reducer.evaluate(0, 1000, 1000, 20, detail_terminated=20, detail_failures=1) == 0


def test_d3_budget_is_sticky_across_resume() -> None:
    clock = FakeClock()
    reducer = degradation(clock)
    assert reducer.evaluate(900, 1000, 1000, 2) == 3
    # resume re-evaluates with plenty of budget, but the budget floor remains
    resumed = DegradationReducer(
        DegradationSettings(), clock, initial_plan_count=20, level=reducer.level,
        sticky_floor=reducer.sticky_floor, failure_streak=reducer.failure_streak,
    )
    assert resumed.evaluate(0, 1000, 1000, 20) == 3


def test_no_executable_work_triggers_d3() -> None:
    clock = FakeClock()
    reducer = degradation(clock)
    assert reducer.evaluate(0, 1000, 1000, 10, executable_remaining=False) == 3


def test_neutral_outcomes_do_not_reset_the_failure_streak() -> None:
    clock = FakeClock()
    breaker = registry(clock)
    for _ in range(3):
        breaker.record_failure("safcodental.com", "gloves", breaker.epoch_for("safcodental.com", "gloves"))
    breaker.record_neutral("safcodental.com", "gloves", breaker.epoch_for("safcodental.com", "gloves"))
    assert breaker.category_record("gloves").failures == 3
    for _ in range(2):
        breaker.record_failure("safcodental.com", "gloves", breaker.epoch_for("safcodental.com", "gloves"))
    assert breaker.category_record("gloves").state == ScopeState.OPEN.value
    assert breaker.category_record("gloves").failures == 5


def test_expired_probe_lease_allows_a_new_probe() -> None:
    clock = FakeClock()
    breaker = registry(clock)
    for _ in range(5):
        breaker.record_failure("safcodental.com", "gloves", breaker.epoch_for("safcodental.com", "gloves"))
    clock.advance(301)
    breaker.tick(clock.now())
    epoch, _ = breaker.acquire_probe("category", "gloves", "safcodental.com", "gloves")
    assert epoch is not None
    blocked_epoch, _ = breaker.acquire_probe("category", "gloves", "safcodental.com", "gloves")
    assert blocked_epoch is None
    clock.advance(61)  # persisted lease TTL expires
    recovered_epoch, _ = breaker.acquire_probe("category", "gloves", "safcodental.com", "gloves")
    assert recovered_epoch is not None
