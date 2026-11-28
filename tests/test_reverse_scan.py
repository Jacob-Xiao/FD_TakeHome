"""Reverse-scan full-category coverage (products.xml + PDP category attribution).

Offline: the navigator returns a fixed products.xml URL set and the fetcher
serves synthetic PDPs. No network is used. Asserts that products are attributed
to the configured target categories by their own PDP category path, that
non-members (including 'Surgical & Extraction Instruments') are excluded, and
that the run completes with the sitemap_scan source.
"""

from __future__ import annotations

import json

from safco_agent.models import FetchResult
from safco_agent.navigator import Discovery
from safco_agent.orchestrator import Orchestrator
from safco_agent.util import FakeClock

from tests.conftest import FakeNavigator, StubFetcher, category_refs, make_config

GLOVES = "https://www.safcodental.com/product/demo-nitrile-gloves"
GLOVE_HOLDER = "https://www.safcodental.com/product/demo-glove-holder"
SUTURES = "https://www.safcodental.com/product/demo-perma-sutures"
SURGICAL_INSTRUMENT = "https://www.safcodental.com/product/demo-suture-scissors"
UNRELATED = "https://www.safcodental.com/product/demo-lidocaine"


def pdp(category: str, name: str, sku: str, price: str = "9.99") -> str:
    payload = {
        "@context": "https://schema.org",
        "@type": "Product",
        "name": name,
        "sku": sku,
        "category": category,
        "brand": {"@type": "Brand", "name": "DemoBrand"},
        "offers": {
            "@type": "Offer",
            "price": price,
            "priceCurrency": "USD",
            "availability": "https://schema.org/InStock",
        },
    }
    return (
        "<html><head>"
        f'<script type="application/ld+json">{json.dumps(payload)}</script>'
        "</head><body></body></html>"
    )


def success(html: str, url: str) -> FetchResult:
    return FetchResult(ok=True, outcome="success", url=url, status_code=200, text=html, final_url=url)


class ReverseNavigator(FakeNavigator):
    """discover() carries the products.xml URLs used by the reverse scan."""

    def __init__(self, product_urls):
        super().__init__(cards_by_category={})
        self.product_urls = list(product_urls)

    def discover(self) -> Discovery:
        return Discovery(
            sitemap_index=[
                "https://www.safcodental.com/catalog.xml",
                "https://www.safcodental.com/products.xml",
            ],
            category_urls=[c.url for c in self.categories],
            product_urls=list(self.product_urls),
            product_url_count=len(self.product_urls),
            targets=[c.model_copy(deep=True) for c in self.categories],
        )


def responses():
    return {
        GLOVES: success(
            pdp("Dental Supplies > Dental Exam Gloves > Nitrile gloves", "Demo Nitrile Gloves", "G-1", "12.50"), GLOVES
        ),
        # a glove-category product whose name is not a glove: still a member
        GLOVE_HOLDER: success(
            pdp("Dental Supplies > Dental Exam Gloves > Glove Holder", "Wire Glove Box Holder", "G-2", "5.00"), GLOVE_HOLDER
        ),
        SUTURES: success(
            pdp("Dental Supplies > Sutures & surgical products > Sutures", "Perma Sharp sutures", "S-1", "20.00"), SUTURES
        ),
        # a 'suture' keyword product NOT in the target category: must be excluded
        SURGICAL_INSTRUMENT: success(
            pdp(
                "Dental Supplies > Dental Instruments > Surgical & Extraction Instruments",
                "SofTouch Suture Scissors",
                "I-1",
                "30.00",
            ),
            SURGICAL_INSTRUMENT,
        ),
        UNRELATED: success(
            pdp("Dental Supplies > Anesthetics > Injectable Anesthetics", "Safco lidocaine", "L-1", "8.00"), UNRELATED
        ),
    }


def test_match_targets_is_segment_and_case_insensitive(tmp_path):
    config = make_config(tmp_path)
    orch = Orchestrator(config, clock=FakeClock())
    try:
        targets = category_refs()
        assert [
            t.category_id
            for t in orch._match_targets("Dental Supplies > Dental Exam Gloves > Nitrile gloves", targets)
        ] == ["gloves"]
        assert [
            t.category_id
            for t in orch._match_targets("Dental Supplies > Sutures & surgical products > Sutures", targets)
        ] == ["sutures-surgical-products"]
        # keyword 'suture' but wrong category: no match
        assert (
            orch._match_targets("Dental Supplies > Dental Instruments > Surgical & Extraction Instruments", targets)
            == []
        )
        assert orch._match_targets("Dental Supplies > Anesthetics > Injectable Anesthetics", targets) == []
        assert orch._match_targets(None, targets) == []
    finally:
        orch.storage.close()


def test_reverse_scan_covers_full_category_and_excludes_non_members(tmp_path):
    config = make_config(tmp_path)
    config.reverse_scan = config.reverse_scan.model_copy(update={"enabled": True})
    clock = FakeClock()
    urls = [GLOVES, GLOVE_HOLDER, SUTURES, SURGICAL_INSTRUMENT, UNRELATED]
    orchestrator = Orchestrator(
        config,
        clock=clock,
        navigator=ReverseNavigator(urls),
        fetcher=StubFetcher(responses(), clock),
    )
    result = orchestrator.crawl()
    report = result["report"]

    assert result["status"] == "completed"
    # 2 gloves-category members + 1 sutures member = 3 products
    assert report["totals"]["products"] == 3
    by_name = {c["name"]: c for c in report["categories"]}
    assert by_name["Dental Exam Gloves"]["status"] == "complete"
    assert by_name["Sutures & Surgical Products"]["status"] == "complete"
    assert by_name["Dental Exam Gloves"]["compliant_total"] == 2
    assert by_name["Sutures & Surgical Products"]["compliant_total"] == 1
    assert report["compliance"]["pagination_policy"] == "sitemap_pdp_reverse_scan"
    assert all(c["last_page_evidence"] == "sitemap_scan" for c in report["categories"])

    storage = orchestrator.storage
    try:
        items = storage.get_items(result["run_id"])
        assert {item["source"] for item in items} == {"sitemap_scan"}
        links = storage.conn.execute(
            "SELECT product_id, category_id FROM product_categories ORDER BY category_id"
        ).fetchall()
        cats = sorted(row["category_id"] for row in links)
        assert cats == ["gloves", "gloves", "sutures-surgical-products"]
        canonical = {row["canonical_url"] for row in storage.conn.execute("SELECT canonical_url FROM products")}
        assert SURGICAL_INSTRUMENT not in canonical
        assert UNRELATED not in canonical
    finally:
        storage.close()


def test_reverse_scan_disabled_uses_navigator_enumerate(tmp_path):
    config = make_config(tmp_path)  # reverse_scan.enabled defaults False
    clock = FakeClock()
    nav = FakeNavigator({"gloves": [], "sutures-surgical-products": []})
    orchestrator = Orchestrator(config, clock=clock, navigator=nav, fetcher=StubFetcher({}, clock))
    orchestrator.crawl()
    assert nav.enumerated == 1
    orchestrator.storage.close()


def test_reverse_scan_reconciles_every_sitemap_url(tmp_path):
    config = make_config(tmp_path)
    config.reverse_scan = config.reverse_scan.model_copy(update={"enabled": True})
    clock = FakeClock()
    urls = [GLOVES, GLOVE_HOLDER, SUTURES, SURGICAL_INSTRUMENT, UNRELATED]
    orchestrator = Orchestrator(
        config,
        clock=clock,
        navigator=ReverseNavigator(urls),
        fetcher=StubFetcher(responses(), clock),
    )
    result = orchestrator.crawl()
    stats = result["report"]["reverse_scan"]
    assert stats["sitemap_urls"] == 5
    assert stats["attempted"] == 5
    assert stats["judged"] == 5
    assert stats["undetermined"] == 0
    assert stats["non_members"] == 2
    assert stats["members"] == 3
    assert stats["category_links"] == 3
    assert stats["unscanned"] == 0
    assert stats["sitemap_urls"] == stats["attempted"] + stats["unscanned"]
    assert stats["attempted"] == stats["judged"] + stats["undetermined"]
    assert stats["judged"] == stats["members"] + stats["non_members"]
    orchestrator.storage.close()


def test_reverse_scan_budget_stop_is_partial_with_unscanned(tmp_path):
    config = make_config(tmp_path)
    config.reverse_scan = config.reverse_scan.model_copy(update={"enabled": True})
    config.run = config.run.model_copy(update={"run_budget_seconds": 0.0})
    clock = FakeClock()
    urls = [GLOVES, GLOVE_HOLDER, SUTURES, SURGICAL_INSTRUMENT, UNRELATED]
    orchestrator = Orchestrator(
        config,
        clock=clock,
        navigator=ReverseNavigator(urls),
        fetcher=StubFetcher(responses(), clock),
    )
    result = orchestrator.crawl()
    report = result["report"]
    assert result["status"] == "partial"
    assert report["reverse_scan"]["attempted"] == 0
    assert report["reverse_scan"]["unscanned"] == 5
    assert all("reverse_scan_incomplete" in c["reasons"] for c in report["categories"])
    orchestrator.storage.close()


def test_reverse_scan_keeps_cross_category_links(tmp_path):
    cross = "https://www.safcodental.com/product/demo-cross-category"
    config = make_config(tmp_path)
    config.reverse_scan = config.reverse_scan.model_copy(update={"enabled": True})
    clock = FakeClock()
    orchestrator = Orchestrator(
        config,
        clock=clock,
        navigator=ReverseNavigator([cross]),
        fetcher=StubFetcher(
            {
                cross: success(
                    pdp(
                        "Dental Supplies > Dental Exam Gloves > Sutures & surgical products > Nitrile gloves",
                        "Cross-category item",
                        "X-1",
                    ),
                    cross,
                )
            },
            clock,
        ),
    )
    result = orchestrator.crawl()
    storage = orchestrator.storage
    try:
        rows = storage.conn.execute(
            "SELECT category_id FROM product_categories WHERE product_id="
            "(SELECT product_id FROM products WHERE canonical_url=?) ORDER BY category_id",
            (cross,),
        ).fetchall()
        assert [row["category_id"] for row in rows] == ["gloves", "sutures-surgical-products"]
        stats = result["report"]["reverse_scan"]
        assert stats["members"] == 1
        assert stats["category_links"] == 2
    finally:
        storage.close()


def test_reverse_scan_extract_failures_stay_undetermined(monkeypatch, tmp_path):
    import safco_agent.orchestrator as orchestrator_module

    def boom(*args, **kwargs):
        raise ValueError("boom")

    monkeypatch.setattr(orchestrator_module, "extract_product", boom)
    config = make_config(tmp_path)
    config.reverse_scan = config.reverse_scan.model_copy(update={"enabled": True})
    clock = FakeClock()
    orchestrator = Orchestrator(
        config,
        clock=clock,
        navigator=ReverseNavigator([GLOVES, SUTURES]),
        fetcher=StubFetcher(responses(), clock),
    )
    result = orchestrator.crawl()
    stats = result["report"]["reverse_scan"]
    assert stats["attempted"] == 2
    assert stats["judged"] == 0
    assert stats["undetermined"] == 2
    assert stats["attempted"] == stats["judged"] + stats["undetermined"]
    assert stats["sitemap_urls"] == stats["attempted"] + stats["unscanned"]
    assert all("reverse_scan_undetermined" in c["reasons"] for c in result["report"]["categories"])
    orchestrator.storage.close()
