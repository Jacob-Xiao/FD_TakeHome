"""AC-05 / ADR-0009 v1.10: browser paths must check redirect hops before send.

Playwright route handlers do not see server-side redirect hops (verified
against a controlled receiver), so the navigator resolves the chain through the
HTTP policy client first and only navigates to a verified destination.

Every test uses a real local HTTP server as the receiving endpoint: a path the
server records was actually requested. The forbidden target must stay at 0.
"""
from __future__ import annotations

import json
import threading
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from safco_agent.circuit import CircuitRegistry
from safco_agent.fetch import FetchClient, RobotsCacheEntry, RobotsGate
from safco_agent.models import CategoryRef
from safco_agent.navigator import Navigator
from safco_agent.storage import Storage
from safco_agent.util import FakeClock, RobotsRules, iso

from tests.conftest import make_config

ROBOTS = """
User-agent: *
Disallow: /*?page=
Disallow: /private/
"""


def listing_html(base: str) -> bytes:
    payload = {
        "@context": "https://schema.org",
        "@type": "ItemList",
        "@id": f"{base}/#itemlist",
        "numberOfItems": 1,
        "itemListElement": [
            {"@type": "ListItem", "position": 1, "url": f"{base}/product/demo"}
        ],
    }
    return (
        "<html><body><div class=\"ais-Stats\">1-1 of 1</div>"
        f"<script type=\"application/ld+json\">{json.dumps(payload)}</script>"
        "</body></html>"
    ).encode()


class ControlledSite:
    """Local HTTP receiver; records every path it actually serves."""

    def __init__(self, routes: dict[str, tuple[int, dict[str, str], bytes]]):
        self.routes = routes
        self.received: list[str] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # keep test output clean
                pass

            def do_GET(self):
                outer.received.append(self.path)
                status, headers, body = outer.routes.get(
                    self.path, (404, {"Content-Type": "text/html"}, b"not found")
                )
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def count(self, path: str) -> int:
        return sum(1 for received in self.received if received == path)

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def build(tmp_path, site: ControlledSite):
    config = make_config(tmp_path)
    config.strategy = "playwright"
    clock = FakeClock()
    storage = Storage(config.db_file())
    storage.create_run(
        "run-browser", config.snapshot(), clock.now(), clock.now() + timedelta(hours=1), 3600, "test"
    )
    circuit = CircuitRegistry(config.circuit, clock)
    robots = RobotsGate(clock, config.run.user_agent, enabled=True)
    robots.cache[f"127.0.0.1:{site.port}"] = RobotsCacheEntry(
        RobotsRules.parse(ROBOTS), 200, "parsed", iso(clock.now())
    )
    fetcher = FetchClient(
        config, clock, storage, "run-browser", robots, circuit, clock.now() + timedelta(hours=1)
    )
    navigator = Navigator(config, clock, fetcher, storage, "run-browser")
    category = CategoryRef(category_id="gloves", url=f"{site.base()}/catalog/gloves", name="Gloves")
    return config, clock, storage, robots, fetcher, navigator, category


@pytest.fixture
def browser_context():
    from playwright.sync_api import sync_playwright

    playwright = sync_playwright().start()
    try:
        browser = playwright.chromium.launch(headless=True)
    except Exception as exc:  # chromium missing: documented setup step
        playwright.stop()
        pytest.skip(f"chromium unavailable: {exc}")
    context = browser.new_context()
    yield context
    context.close()
    browser.close()
    playwright.stop()


def test_browser_redirect_to_pagination_never_reaches_receiver(tmp_path, browser_context):
    site = ControlledSite(
        {
            "/catalog/gloves": (302, {"Location": "/catalog/gloves?page=2"}, b""),
            "/catalog/gloves?page=2": (
                200,
                {"Content-Type": "text/html"},
                b"<html><body><div class=\"ais-Stats\">1-1 of 1</div></body></html>",
            ),
        }
    )
    try:
        config, clock, storage, robots, fetcher, navigator, category = build(tmp_path, site)
        result = navigator._enumerate_one(browser_context, category)
        # The forbidden target received nothing; the browser never navigated.
        assert site.count("/catalog/gloves?page=2") == 0
        assert site.count("/catalog/gloves") == 1  # only the HTTP policy preflight
        assert any("parent_page_missing" in failure for failure in result.failures)
        row = storage.conn.execute(
            "SELECT outcome, reason FROM request_attempts WHERE url_scrubbed LIKE '%page=2%'"
        ).fetchone()
        assert row is not None
        assert row["outcome"] == "robots_denied"
        assert row["reason"] == "pagination_disallowed"
    finally:
        site.stop()


def test_browser_allowed_redirect_loads_verified_final_url(tmp_path, browser_context):
    site = ControlledSite({})
    final = f"{site.base()}/catalog/final"
    site.routes.update(
        {
            "/catalog/gloves": (302, {"Location": "/catalog/gloves-landing"}, b""),
            "/catalog/gloves-landing": (302, {"Location": "/catalog/final"}, b""),
            "/catalog/final": (200, {"Content-Type": "text/html"}, listing_html(site.base())),
        }
    )
    try:
        config, clock, storage, robots, fetcher, navigator, category = build(tmp_path, site)
        result = navigator._enumerate_one(browser_context, category)
        # The preflight resolved all hops; the browser only loaded the verified end.
        assert site.count("/catalog/gloves") == 1
        assert site.count("/catalog/gloves-landing") == 1
        assert site.count("/catalog/final") == 2  # preflight + browser
        assert len(result.pages) == 1
        assert result.pages[0].request_urls == [final]
        assert result.failures == []
    finally:
        site.stop()


def test_enrichment_redirect_to_forbidden_target_never_reaches_receiver(tmp_path):
    site = ControlledSite(
        {
            "/product/demo": (302, {"Location": "/private/promo"}, b""),
            "/private/promo": (
                200,
                {"Content-Type": "text/html"},
                b"<html><body><div id=\"relatedProducts\"></div></body></html>",
            ),
        }
    )
    try:
        config, clock, storage, robots, fetcher, navigator, category = build(tmp_path, site)
        config.enrichment = config.enrichment.model_copy(
            update={"enabled": True, "sample_per_category": 1, "page_wait_ms": 0, "scroll_steps": 0}
        )
        url = f"{site.base()}/product/demo"
        observations = navigator.enrich([(url, "gloves")])
        assert site.count("/private/promo") == 0
        assert site.count("/product/demo") == 1  # only the HTTP policy preflight
        assert observations[url]["recommendation_status"] == "failed"
        assert observations[url]["reason"].startswith("preflight:")
    finally:
        site.stop()


def test_same_host_unverified_landing_is_rejected():
    """A same-host but different path is not the preflight-verified destination."""
    from types import SimpleNamespace

    navigator = object.__new__(Navigator)
    navigator.fetch = SimpleNamespace(policy_reason=lambda url: None)
    assert navigator._landing_violation(
        "http://example.test/other", "http://example.test/verified"
    ) == "unverified_destination"
    assert navigator._landing_violation(
        "http://example.test/verified/", "http://example.test/verified"
    ) is None
    assert navigator._landing_violation(
        "http://other.test/verified", "http://example.test/verified"
    ) == "cross_host_redirect"
