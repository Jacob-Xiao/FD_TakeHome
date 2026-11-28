from __future__ import annotations

from datetime import timedelta

import httpx
import pytest

from safco_agent.circuit import CircuitRegistry
from safco_agent.config import HttpSettings
from safco_agent.fetch import MAX_REDIRECTS, FetchClient, RobotsCacheEntry, RobotsGate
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
    calls = {"n": 0, "urls": []}

    def wrapped(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        calls["urls"].append(str(request.url))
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


# ---------------------------------------------------------------------------
# ADR-0009 v1.10: redirect destinations are checked hop by hop *before* send.
# The MockTransport handler is the receiving endpoint: a URL it records is a
# request that was actually sent.
# ---------------------------------------------------------------------------

def test_redirect_to_pagination_never_reaches_receiver(tmp_path):
    def handler(request):
        if request.url.path == "/catalog/gloves" and not request.url.query:
            return httpx.Response(302, headers={"Location": "/catalog/gloves?page=2"})
        return httpx.Response(200, text="forbidden target reached")

    config, clock, storage, circuit, robots, fetcher, calls = build(tmp_path, handler)
    result = fetcher.fetch("listing", "https://www.safcodental.com/catalog/gloves", "gloves")
    assert result.outcome == "robots_denied"
    assert result.reason == "pagination_disallowed"
    assert calls["urls"] == ["https://www.safcodental.com/catalog/gloves"]
    assert not any("page=2" in url for url in calls["urls"])
    hop = storage.conn.execute(
        "SELECT outcome, reason, url_scrubbed FROM request_attempts WHERE url_scrubbed LIKE '%page=2%'"
    ).fetchone()
    assert hop is not None
    assert hop["outcome"] == "robots_denied"
    assert hop["reason"] == "pagination_disallowed"
    # Evidence can tell blocked from sent: no success row for the target.
    assert storage.conn.execute(
        "SELECT COUNT(*) n FROM request_attempts WHERE url_scrubbed LIKE '%page=2%' AND outcome='success'"
    ).fetchone()["n"] == 0
    fetcher.close()
    storage.close()


def test_relative_redirect_chain_is_followed_hop_by_hop(tmp_path):
    def handler(request):
        if request.url.path == "/catalog/gloves":
            return httpx.Response(302, headers={"Location": "gloves-landing"})
        if request.url.path == "/catalog/gloves-landing":
            return httpx.Response(302, headers={"Location": "/catalog/final"})
        if request.url.path == "/catalog/final":
            return httpx.Response(200, text="landed")
        return httpx.Response(404, text="unexpected")

    config, clock, storage, circuit, robots, fetcher, calls = build(tmp_path, handler)
    result = fetcher.fetch("listing", "https://www.safcodental.com/catalog/gloves", "gloves")
    assert result.ok is True
    assert result.final_url == "https://www.safcodental.com/catalog/final"
    assert calls["urls"] == [
        "https://www.safcodental.com/catalog/gloves",
        "https://www.safcodental.com/catalog/gloves-landing",
        "https://www.safcodental.com/catalog/final",
    ]
    # Every followed hop was checked against the site rules.
    allowed_urls = [check["url"] for check in robots.checks if check["allowed"]]
    assert "https://www.safcodental.com/catalog/gloves-landing" in allowed_urls
    assert "https://www.safcodental.com/catalog/final" in allowed_urls
    fetcher.close()
    storage.close()


def test_cross_host_redirect_uses_destination_robots(tmp_path):
    def handler(request):
        if request.url.host == "cdn.example.com":
            return httpx.Response(200, text="cdn content")
        if request.url.path == "/product/blocked":
            return httpx.Response(302, headers={"Location": "https://cdn.example.com/blocked"})
        return httpx.Response(302, headers={"Location": "https://cdn.example.com/assets/ok"})

    config, clock, storage, circuit, robots, fetcher, calls = build(tmp_path, handler)
    robots.cache["cdn.example.com"] = RobotsCacheEntry(
        RobotsRules.parse("User-agent: *\nDisallow: /blocked\n"), 200, "parsed", iso(clock.now())
    )
    blocked = fetcher.fetch("detail", "https://www.safcodental.com/product/blocked", "gloves")
    assert blocked.outcome == "robots_denied"
    assert blocked.reason == "robots_deny"
    assert not any("cdn.example.com" in url for url in calls["urls"])
    denied = [c for c in robots.report()["denied_examples"] if "cdn.example.com" in c["url"]]
    assert denied and denied[0]["reason"] == "robots_deny"

    allowed = fetcher.fetch("detail", "https://www.safcodental.com/product/allowed", "gloves")
    assert allowed.ok is True
    assert allowed.final_url == "https://cdn.example.com/assets/ok"
    assert calls["urls"][-1] == "https://cdn.example.com/assets/ok"
    fetcher.close()
    storage.close()


def test_redirect_missing_location_terminates_without_retry(tmp_path):
    def handler(request):
        return httpx.Response(302)

    config, clock, storage, circuit, robots, fetcher, calls = build(tmp_path, handler)
    result = fetcher.fetch("detail", "https://www.safcodental.com/product/x", "gloves")
    assert result.outcome == "failed"
    assert result.reason == "redirect_missing_location"
    assert calls["n"] == 1
    fetcher.close()
    storage.close()


def test_redirect_loop_terminates(tmp_path):
    def handler(request):
        if request.url.path == "/product/a":
            return httpx.Response(302, headers={"Location": "/product/b"})
        return httpx.Response(302, headers={"Location": "/product/a"})

    config, clock, storage, circuit, robots, fetcher, calls = build(tmp_path, handler)
    result = fetcher.fetch("detail", "https://www.safcodental.com/product/a", "gloves")
    assert result.outcome == "failed"
    assert result.reason == "redirect_loop"
    assert calls["urls"] == [
        "https://www.safcodental.com/product/a",
        "https://www.safcodental.com/product/b",
    ]
    fetcher.close()
    storage.close()


def test_redirect_chain_is_bounded(tmp_path):
    def handler(request):
        step = int(request.url.path.rsplit("r", 1)[-1])
        return httpx.Response(302, headers={"Location": f"/r{step + 1}"})

    config, clock, storage, circuit, robots, fetcher, calls = build(tmp_path, handler)
    result = fetcher.fetch("detail", "https://www.safcodental.com/r0", "gloves")
    assert result.outcome == "failed"
    assert result.reason == "redirect_limit"
    assert len(calls["urls"]) == MAX_REDIRECTS + 1
    fetcher.close()
    storage.close()


def test_redirect_to_non_http_location_terminates(tmp_path):
    def handler(request):
        if request.url.path == "/product/a":
            return httpx.Response(302, headers={"Location": "ftp://example.com/file"})
        if request.url.path == "/product/b":
            return httpx.Response(302, headers={"Location": "http://[invalid"})
        return httpx.Response(302, headers={"Location": "http://host:abc/x"})

    config, clock, storage, circuit, robots, fetcher, calls = build(tmp_path, handler)
    scheme = fetcher.fetch("detail", "https://www.safcodental.com/product/a", "gloves")
    assert scheme.outcome == "failed"
    assert scheme.reason == "redirect_invalid_location"
    invalid = fetcher.fetch("detail", "https://www.safcodental.com/product/b", "gloves")
    assert invalid.outcome == "failed"
    assert invalid.reason == "redirect_invalid_location"
    bad_port = fetcher.fetch("detail", "https://www.safcodental.com/product/c", "gloves")
    assert bad_port.outcome == "failed"
    assert bad_port.reason == "redirect_invalid_location"
    assert len(calls["urls"]) == 3
    fetcher.close()
    storage.close()


def test_redirect_block_at_middle_hop_sends_nothing_further(tmp_path):
    def handler(request):
        if request.url.path == "/catalog/gloves":
            return httpx.Response(302, headers={"Location": "/catalog/gloves-landing"})
        if request.url.path == "/catalog/gloves-landing":
            return httpx.Response(302, headers={"Location": "/catalog/gloves?page=2"})
        return httpx.Response(200, text="forbidden target reached")

    config, clock, storage, circuit, robots, fetcher, calls = build(tmp_path, handler)
    result = fetcher.fetch("listing", "https://www.safcodental.com/catalog/gloves", "gloves")
    assert result.outcome == "robots_denied"
    assert result.reason == "pagination_disallowed"
    assert calls["urls"] == [
        "https://www.safcodental.com/catalog/gloves",
        "https://www.safcodental.com/catalog/gloves-landing",
    ]
    hop = storage.conn.execute(
        "SELECT outcome, reason, url_scrubbed FROM request_attempts WHERE url_scrubbed LIKE '%page=2%'"
    ).fetchone()
    assert hop is not None and hop["outcome"] == "robots_denied"
    fetcher.close()
    storage.close()


def test_cross_origin_redirect_drops_credentials_and_body_headers(tmp_path):
    seen: list[dict] = []

    def handler(request):
        seen.append(
            {
                "url": str(request.url),
                "method": request.method,
                "authorization": request.headers.get("authorization"),
                "cookie": request.headers.get("cookie"),
                "content_length": request.headers.get("content-length"),
                "transfer_encoding": request.headers.get("transfer-encoding"),
                "body": request.content,
            }
        )
        if request.url.host == "www.safcodental.com":
            return httpx.Response(307, headers={"Location": "https://cdn.example.com/next"})
        if request.url.path == "/next":
            return httpx.Response(302, headers={"Location": "/final"})
        return httpx.Response(200, text="ok")

    config, clock, storage, circuit, robots, fetcher, calls = build(tmp_path, handler)
    robots.cache["cdn.example.com"] = RobotsCacheEntry(
        RobotsRules([]), 200, "absent_allow_all", iso(clock.now())
    )
    result = fetcher.fetch(
        "detail",
        "https://www.safcodental.com/product/post-target",
        "gloves",
        headers={
            "Authorization": "Bearer secret",
            "Cookie": "session=secret",
            "Content-Type": "application/json",
        },
        method="POST",
        json_body={"q": "value"},
    )
    assert result.ok is True
    assert [entry["method"] for entry in seen] == ["POST", "POST", "GET"]
    # 307 preserves method and body but a cross-origin hop must not replay credentials.
    assert seen[1]["body"] == b'{"q":"value"}'
    assert seen[1]["authorization"] is None
    assert seen[1]["cookie"] is None
    # 302 rewrites POST to GET and drops body framing headers.
    assert seen[2]["body"] == b""
    assert seen[2]["content_length"] is None
    assert seen[2]["transfer_encoding"] is None
    fetcher.close()
    storage.close()
