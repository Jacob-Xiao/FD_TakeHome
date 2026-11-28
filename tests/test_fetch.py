from __future__ import annotations

from datetime import timedelta

import httpx
import pytest

from safco_agent.circuit import CircuitRegistry
from safco_agent.config import HttpSettings
from safco_agent.fetch import FetchClient, RobotsCacheEntry, RobotsGate
from safco_agent.storage import Storage
from safco_agent.util import FakeClock, RobotsRules, iso

from tests.conftest import make_config

ROBOTS = """
User-agent: *
Disallow: /checkout/
Disallow: /*?page=
Disallow: /*SID=
"""


def build(tmp_path, handler):
    config = make_config(tmp_path)
    config.http = config.http.model_copy(update={"max_attempts": 3})
    clock = FakeClock()
    storage = Storage(config.db_file())
    storage.create_run(
        "run-1", config.snapshot(), clock.now(), clock.now() + timedelta(hours=1), 3600, "test"
    )
    circuit = CircuitRegistry(config.circuit, clock)
    robots = RobotsGate(clock, "SafcoAgent/0.1", enabled=True)
    robots.cache["www.safcodental.com"] = RobotsCacheEntry(
        RobotsRules.parse(ROBOTS), 200, "parsed", iso(clock.now())
    )
    calls = {"n": 0}

    def wrapped(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return handler(request)

    fetcher = FetchClient(
        config,
        clock,
        storage,
        "run-1",
        robots,
        circuit,
        clock.now() + timedelta(hours=1),
        transport=httpx.MockTransport(wrapped),
    )
    return config, clock, storage, circuit, robots, fetcher, calls


def test_robots_disallowed_url_never_reaches_transport(tmp_path):
    config, clock, storage, circuit, robots, fetcher, calls = build(
        tmp_path, lambda request: httpx.Response(200, text="should not happen")
    )
    result = fetcher.fetch("detail", "https://www.safcodental.com/catalog/gloves?page=2", "gloves")
    assert result.outcome == "robots_denied"
    assert calls["n"] == 0
    assert storage.conn.execute("SELECT COUNT(*) n FROM request_attempts WHERE outcome='robots_denied'").fetchone()["n"] == 1
    fetcher.close()
    storage.close()


def test_429_retry_after_is_deferred_without_retry(tmp_path):
    def handler(request):
        return httpx.Response(429, headers={"Retry-After": "30"}, text="slow down")

    config, clock, storage, circuit, robots, fetcher, calls = build(tmp_path, handler)
    result = fetcher.fetch("detail", "https://www.safcodental.com/product/x", "gloves")
    assert result.outcome == "deferred"
    assert calls["n"] == 1
    assert result.retry_at is not None
    assert abs((result.retry_at - clock.now()).total_seconds() - 30) < 2
    assert circuit.category_record("gloves").failures == 0
    fetcher.close()
    storage.close()


def test_429_without_retry_after_retries_and_counts_one_terminal(tmp_path):
    def handler(request):
        return httpx.Response(429, text="slow down")

    config, clock, storage, circuit, robots, fetcher, calls = build(tmp_path, handler)
    result = fetcher.fetch("detail", "https://www.safcodental.com/product/x", "gloves")
    assert result.outcome == "failed"
    assert calls["n"] == 3
    assert circuit.category_record("gloves").failures == 1
    fetcher.close()
    storage.close()


def test_403_opens_host_and_category_immediately(tmp_path):
    def handler(request):
        return httpx.Response(403, text="Just a moment...")

    config, clock, storage, circuit, robots, fetcher, calls = build(tmp_path, handler)
    result = fetcher.fetch("detail", "https://www.safcodental.com/product/x", "gloves")
    assert result.outcome == "blocked"
    assert calls["n"] == 1
    assert circuit.host_record("www.safcodental.com").state == "open"
    assert circuit.category_record("gloves").state == "open"
    fetcher.close()
    storage.close()


def test_five_hundred_retries_exhaust_then_open_category(tmp_path):
    def handler(request):
        return httpx.Response(503, text="unavailable")

    config, clock, storage, circuit, robots, fetcher, calls = build(tmp_path, handler)
    for index in range(4):
        result = fetcher.fetch("detail", f"https://www.safcodental.com/product/x{index}", "gloves")
        assert result.outcome == "failed"
    assert circuit.category_record("gloves").failures == 4
    fetcher.fetch("detail", "https://www.safcodental.com/product/x9", "gloves")
    assert circuit.category_record("gloves").state == "open"
    fetcher.close()
    storage.close()


def test_half_open_probe_is_single_attempt_and_404_recovers(tmp_path):
    def handler(request):
        request.state = "probe"
        return httpx.Response(404, text="gone")

    config, clock, storage, circuit, robots, fetcher, calls = build(tmp_path, handler)
    for _ in range(5):
        circuit.record_failure("www.safcodental.com", "gloves", circuit.epoch_for("www.safcodental.com", "gloves"))
    assert circuit.category_record("gloves").state == "open"
    clock.advance(301)
    circuit.tick(clock.now())
    result = fetcher.fetch("detail", "https://www.safcodental.com/product/x", "gloves")
    assert result.outcome == "gone"
    assert calls["n"] == 1
    assert circuit.category_record("gloves").state == "closed"
    assert circuit.category_record("gloves").failures == 0
    fetcher.close()
    storage.close()


def test_host_open_pause_sends_zero_until_deadline(tmp_path):
    def handler(request):
        return httpx.Response(200, text="ok")

    config, clock, storage, circuit, robots, fetcher, calls = build(tmp_path, handler)
    # Force host open with a cooldown beyond the run deadline.
    circuit.record_block("www.safcodental.com", "gloves", clock.now())
    fetcher.deadline_wall = clock.now() + timedelta(minutes=1)
    result = fetcher.fetch("detail", "https://www.safcodental.com/product/x", "gloves")
    assert result.outcome == "circuit_open"
    assert calls["n"] == 0
    fetcher.close()
    storage.close()
