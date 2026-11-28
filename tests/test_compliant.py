from __future__ import annotations

import httpx

from safco_agent.circuit import CircuitRegistry
from safco_agent.extract import parse_listing_payload
from safco_agent.fetch import FetchClient, RobotsGate
from safco_agent.models import FetchResult
from safco_agent.navigator import Navigator
from safco_agent.orchestrator import Orchestrator
from safco_agent.storage import Storage
from safco_agent.util import FakeClock, is_pagination_url

from tests.conftest import FakeNavigator, StubFetcher, card, category_refs, make_config, read_fixture

GLOVES = "https://www.safcodental.com/catalog/gloves"


def test_listing_payload_uses_jsonld_and_counts_promo():
    payload = parse_listing_payload(read_fixture("plp_server.html"), GLOVES)
    assert [card.name for card in payload.cards] == ["Demo A", "Demo B", "Demo C"]
    assert payload.itemlist_count == 3
    assert [sub["name"] for sub in payload.subcategories] == ["Nitrile gloves", "Latex gloves"]
    assert payload.dom_anchors == 4  # 3 products + clearance promo
    assert payload.dom_promo == 1
    assert payload.cards[0].canonical_url == "https://www.safcodental.com/product/demo-a"
    assert "Dental Exam Gloves" in (payload.category_path or "")
    assert all("clearance" not in (card.canonical_url or "") for card in payload.cards)


def test_pagination_urls_are_recognized():
    assert is_pagination_url("https://www.safcodental.com/catalog/gloves?page=2")
    assert is_pagination_url("https://www.safcodental.com/catalog/gloves?p=2")
    assert is_pagination_url("https://www.safcodental.com/catalog/gloves?product_list_limit=all")
    assert not is_pagination_url("https://www.safcodental.com/catalog/gloves")
    assert not is_pagination_url("https://www.safcodental.com/catalog/gloves/nitrile-gloves")


def build_fetcher(tmp_path, fixture: str, calls: list[str]):
    config = make_config(tmp_path)
    config.strategy = "server"
    clock = FakeClock()
    storage = Storage(config.db_file())
    storage.create_run("run-compliant", config.snapshot(), clock.now(), clock.now(), 3600, "test")
    circuit = CircuitRegistry(config.circuit, clock)
    robots = RobotsGate(clock, config.run.user_agent, enabled=False)

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, text=fixture)

    fetcher = FetchClient(
        config, clock, storage, "run-compliant", robots, circuit, clock.now(),
        transport=httpx.MockTransport(handler),
    )
    return config, clock, storage, circuit, robots, fetcher


def test_fetch_blocks_pagination_before_transport(tmp_path):
    calls: list[str] = []
    config, clock, storage, circuit, robots, fetcher = build_fetcher(
        tmp_path, read_fixture("plp_server.html"), calls
    )
    result = fetcher.fetch("listing", f"{GLOVES}?page=2", "gloves")
    assert result.outcome == "robots_denied"
    assert result.reason == "pagination_disallowed"
    assert calls == []
    row = storage.conn.execute(
        "SELECT outcome, reason, url_scrubbed FROM request_attempts WHERE run_id='run-compliant'"
    ).fetchone()
    assert row["outcome"] == "robots_denied"
    assert row["reason"] == "pagination_disallowed"
    assert "?page=2" in row["url_scrubbed"]
    fetcher.close()
    storage.close()


def test_server_enumeration_only_fetches_first_pages(tmp_path):
    calls: list[str] = []
    config, clock, storage, circuit, robots, fetcher = build_fetcher(
        tmp_path, read_fixture("plp_server.html"), calls
    )
    navigator = Navigator(config, clock, fetcher, storage, "run-compliant")
    category = category_refs()[0]
    result = navigator.enumerate([category])[category.category_id]
    assert result.strategy == "server"
    assert len(result.pages) == 3  # parent + 2 subcategories
    assert [page.label for page in result.pages] == ["parent", "Nitrile gloves", "Latex gloves"]
    assert result.compliant_total == 3
    assert result.pagination_disallowed is True
    assert result.last_page_evidence == "pagination_disallowed"
    assert len(calls) == 3
    assert all("?" not in url for url in calls)
    fetcher.close()
    storage.close()


def test_paginated_category_is_partial_with_compliant_coverage(tmp_path):
    class PaginatedNavigator(FakeNavigator):
        def enumerate(self, targets):
            result = super().enumerate(targets)
            for enumeration in result.values():
                enumeration.published_total = 10
                enumeration.compliant_total = 1
                enumeration.pagination_disallowed = True
                enumeration.pagination_reasons = ["parent"]
                enumeration.last_page_evidence = "pagination_disallowed"
                enumeration.pages[0].pagination_disallowed = True
                enumeration.pages[0].total_text = 10
            return result

    config = make_config(tmp_path)
    clock = FakeClock()
    gloves = "https://www.safcodental.com/product/demo-nitrile-gloves"
    simple = "https://www.safcodental.com/product/demo-simple"
    cards = {
        "gloves": [card(gloves, "Demo Nitrile Gloves")],
        "sutures-surgical-products": [card(simple, "Demo Simple Product")],
    }
    responses = {
        gloves: FetchResult(
            ok=True, outcome="success", url=gloves, status_code=200,
            text=read_fixture("pdp_grouped.html"), final_url=gloves,
        ),
        simple: FetchResult(
            ok=True, outcome="success", url=simple, status_code=200,
            text=read_fixture("pdp_simple.html"), final_url=simple,
        ),
    }
    orchestrator = Orchestrator(
        config, clock=clock, navigator=PaginatedNavigator(cards), fetcher=StubFetcher(responses, clock)
    )
    result = orchestrator.crawl()
    assert result["status"] == "partial"
    report = result["report"]
    for category in report["categories"]:
        assert category["status"] == "partial"
        assert "pagination_disallowed" in category["reasons"]
        assert category["compliant_total"] == 1
        assert category["compliant_coverage"] == 1.0
        assert category["total_published"] == 10
        assert category["pagination_disallowed"] is True
    assert report["compliance"]["pagination_requests"] == 0
    assert report["compliance"]["pagination_policy"] == "first_pages_only_no_next"
    assert report["specifications_null_rate"] == 0.5
    orchestrator.storage.close()
