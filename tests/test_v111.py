"""v1.11 review follow-ups (PRD §7 / plan §7).

Covers display-text entity decoding, the 12-field external contract,
recommendation-title fallbacks, ``--max-pages`` slot semantics, full
enrichment, and the report's coverage/inventory/shared-SKU sections.
"""

from __future__ import annotations

import json

from safco_agent.extract import extract_product
from safco_agent.models import FetchResult
from safco_agent.navigator import Navigator
from safco_agent.orchestrator import Orchestrator
from safco_agent.util import FakeClock
from safco_agent.validator import validate_product

from tests.conftest import (
    FakeNavigator,
    StubFetcher,
    card,
    category_refs,
    make_config,
    read_fixture,
)

GLOVES_PARENT = "https://www.safcodental.com/catalog/gloves"
NITRILE = "https://www.safcodental.com/catalog/gloves/nitrile-gloves"
LATEX = "https://www.safcodental.com/catalog/gloves/latex-gloves"


def product_page(payload: dict, body: str = "") -> str:
    return (
        "<html><head>"
        f'<script type="application/ld+json">{json.dumps(payload)}</script>'
        f"</head><body>{body}</body></html>"
    )


def offer(price: str = "10.00", availability: str | None = "https://schema.org/InStock") -> dict:
    value = {"@type": "Offer", "price": price, "priceCurrency": "USD"}
    if availability:
        value["availability"] = availability
    return value


def simple_pdp(name: str, sku: str) -> str:
    return product_page(
        {
            "@context": "https://schema.org",
            "@type": "Product",
            "name": name,
            "sku": sku,
            "category": "Dental Supplies > Dental Exam Gloves",
            "brand": {"@type": "Brand", "name": "DemoBrand"},
            "offers": offer("10.00"),
        }
    )


def success(html: str, url: str) -> FetchResult:
    return FetchResult(ok=True, outcome="success", url=url, status_code=200, text=html, final_url=url)


# --------------------------------------------------------------- display text
ENTITY_PDP = """<html><head><script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "ProductGroup",
  "productGroupID": "EG-1",
  "name": "Demo &quot;Pro&quot; Gloves&reg; &amp; Liners",
  "brand": {"@type": "Brand", "name": "Demo &amp; Co"},
  "category": "Dental Supplies > Dental Exam Gloves",
  "description": "Soft&nbsp;nitrile &amp; latex; literal &amp;amp; stays.",
  "hasVariant": [
    {"@type": "Product", "sku": "EG-1-M", "name": "Size &quot;M&quot; &trade;",
     "offers": {"@type": "Offer", "price": "12.50", "priceCurrency": "USD",
                "availability": "https://schema.org/InStock"}}
  ]
}
</script></head><body></body></html>"""


def test_structured_display_text_entities_decoded_once():
    url = "https://www.safcodental.com/product/entity-demo"
    raw = extract_product(ENTITY_PDP, url)
    assert raw.name == 'Demo "Pro" Gloves® & Liners'
    assert raw.brand == "Demo & Co"
    assert raw.description == "Soft nitrile & latex; literal &amp; stays."
    assert raw.variants[0].name == 'Size "M" ™'
    # identity keys and raw URLs are untouched by display decoding
    assert raw.canonical_url == url
    assert raw.variants[0].variant_sku == "EG-1-M"


def test_field_states_have_exactly_the_twelve_external_keys():
    url = "https://www.safcodental.com/product/demo-nitrile-gloves"
    raw = extract_product(read_fixture("pdp_grouped.html"), url)
    product = validate_product(raw, category_refs()[0])
    assert sorted(product.fields) == sorted(
        [
            "product_name",
            "brand",
            "sku",
            "category_hierarchy",
            "product_url",
            "price",
            "unit_pack",
            "availability",
            "description",
            "specifications",
            "images",
            "alternatives",
        ]
    )
    assert "name" not in product.fields


# ------------------------------------------------------------ title fallback
TITLE_BODY = """
<div id="relatedProducts">
  <a href="/product/visible"><span>Visible title</span></a>
  <a href="/product/alt-only"><img alt="Alt title" src="https://www.safcodental.com/media/x.jpg"></a>
  <a href="/product/aria-only" aria-label="Aria title"><span>   </span></a>
</div>
"""


def test_recommendation_titles_fall_back_to_img_alt_and_aria_label():
    page = product_page(
        {
            "@context": "https://schema.org",
            "@type": "Product",
            "name": "Title Demo",
            "sku": "T-1",
            "offers": offer(),
        },
        TITLE_BODY,
    )
    raw = extract_product(page, "https://www.safcodental.com/product/title-demo")
    titles = {entry.url.rsplit("/", 1)[-1]: entry.title for entry in raw.alternatives}
    assert titles["visible"] == "Visible title"
    assert titles["alt-only"] == "Alt title"
    assert titles["aria-only"] == "Aria title"


# ----------------------------------------------------------------- max pages
class ServerListingFetcher:
    def __init__(self, pages: dict[str, str]) -> None:
        self.pages = pages
        self.calls: list[str] = []

    def fetch(self, phase, url, category_id, item_id=None, **_kwargs) -> FetchResult:
        self.calls.append(url)
        body = self.pages.get(url)
        if body is None:
            return FetchResult(ok=False, outcome="gone", url=url, status_code=404, reason="not_found")
        return FetchResult(ok=True, outcome="success", url=url, status_code=200, text=body, final_url=url)


def run_server_enumeration(tmp_path, max_pages: int):
    config = make_config(tmp_path)
    config.strategy = "server"
    config.run = config.run.model_copy(update={"max_pages_per_category": max_pages})
    body = read_fixture("plp_server.html")
    fetcher = ServerListingFetcher({GLOVES_PARENT: body, NITRILE: body, LATEX: body})
    navigator = Navigator(config, FakeClock(), fetcher, None, "run-max-pages")
    category = category_refs()[0].model_copy(deep=True)
    return fetcher.calls, navigator.enumerate([category])["gloves"]


def test_max_pages_one_visits_only_the_parent_first_page(tmp_path):
    calls, enumeration = run_server_enumeration(tmp_path, 1)
    assert calls == [GLOVES_PARENT]
    assert [page.page for page in enumeration.pages] == [1]
    assert "max_pages_reached" in enumeration.failures


def test_max_pages_two_adds_one_subcategory_slot(tmp_path):
    calls, enumeration = run_server_enumeration(tmp_path, 2)
    assert calls == [GLOVES_PARENT, NITRILE]
    assert [page.page for page in enumeration.pages] == [1, 2]
    assert "max_pages_reached" in enumeration.failures


def test_max_pages_default_covers_all_subcategory_first_pages(tmp_path):
    calls, enumeration = run_server_enumeration(tmp_path, 10)
    assert calls == [GLOVES_PARENT, NITRILE, LATEX]
    assert [page.page for page in enumeration.pages] == [1, 2, 3]
    assert "max_pages_reached" not in enumeration.failures


# ------------------------------------------------------------ full enrichment
FULL_A = "https://www.safcodental.com/product/full-a"
FULL_B = "https://www.safcodental.com/product/full-b"
FULL_C = "https://www.safcodental.com/product/full-c"


class CapturingEnrichNavigator(FakeNavigator):
    def __init__(self, cards_by_category):
        super().__init__(cards_by_category)
        self.enrich_entries: list[tuple[str, str]] = []

    def enrich(self, entries):
        self.enrich_entries = list(entries)
        return {
            url: {
                "specs": [],
                "alternatives": [
                    {"url": f"{url}-related", "title": f"Related {url.rsplit('/', 1)[-1]}"}
                ],
                "recommendation_status": "found",
                "reason": None,
                "duration_ms": 5,
                "category_id": category_id,
            }
            for url, category_id in entries
        }


def full_enrichment_cards():
    return {
        "gloves": [card(FULL_A, "A"), card(FULL_B, "B")],
        "sutures-surgical-products": [card(FULL_C, "C"), card(FULL_A, "A duplicate")],
    }


def full_enrichment_responses():
    return {
        FULL_A: success(simple_pdp("Full A", "FA-1"), FULL_A),
        FULL_B: success(simple_pdp("Full B", "FB-1"), FULL_B),
        FULL_C: success(simple_pdp("Full C", "FC-1"), FULL_C),
    }


def run_enrichment(tmp_path, mode: str):
    config = make_config(tmp_path)
    config.enrichment = config.enrichment.model_copy(
        update={"enabled": True, "mode": mode, "sample_per_category": 1}
    )
    clock = FakeClock()
    navigator = CapturingEnrichNavigator(full_enrichment_cards())
    orchestrator = Orchestrator(
        config,
        clock=clock,
        navigator=navigator,
        fetcher=StubFetcher(full_enrichment_responses(), clock),
    )
    result = orchestrator.crawl()
    return navigator, result


def test_full_enrichment_attempts_every_unique_pdp(tmp_path):
    navigator, result = run_enrichment(tmp_path, "full")
    assert sorted(url for url, _ in navigator.enrich_entries) == sorted([FULL_A, FULL_B, FULL_C])
    recommendations = result["report"]["recommendations"]
    assert recommendations["mode"] == "full"
    assert recommendations["products_attempted"] == 3
    assert recommendations["products_not_attempted"] == 0
    assert recommendations["relations"] == 3
    assert recommendations["relations_with_title"] == 3
    assert recommendations["title_coverage"] == 1.0


def test_sample_enrichment_stays_bounded(tmp_path):
    navigator, result = run_enrichment(tmp_path, "sample")
    assert len(navigator.enrich_entries) == 2
    assert result["report"]["recommendations"]["mode"] == "sample"


# ------------------------------------------------- inventory and shared SKUs
ALPHA = "https://www.safcodental.com/product/alpha-gloves"
BETA = "https://www.safcodental.com/product/beta-gloves"


def alpha_page() -> str:
    return product_page(
        {
            "@context": "https://schema.org",
            "@type": "ProductGroup",
            "productGroupID": "GRP-A",
            "name": "Alpha Gloves",
            "category": "Dental Supplies > Dental Exam Gloves",
            "brand": {"@type": "Brand", "name": "DemoBrand"},
            "hasVariant": [
                {
                    "@type": "Product",
                    "sku": "SHARED-1",
                    "name": "Alpha Shared",
                    "offers": offer("10.00", "https://schema.org/InStock"),
                },
                {
                    "@type": "Product",
                    "sku": "A-2",
                    "name": "Alpha Second",
                    "offers": offer("12.00", "https://schema.org/OutOfStock"),
                },
            ],
        }
    )


def beta_page() -> str:
    return product_page(
        {
            "@context": "https://schema.org",
            "@type": "Product",
            "name": "Beta Gloves",
            "sku": "SHARED-1",
            "category": "Dental Supplies > Dental Exam Gloves",
            "brand": {"@type": "Brand", "name": "DemoBrand"},
            "offers": offer("10.00", None),
        }
    )


def test_report_exposes_inventory_layers_and_shared_sku_hint(tmp_path):
    config = make_config(tmp_path)
    clock = FakeClock()
    cards = {
        "gloves": [card(ALPHA, "Alpha Gloves"), card(BETA, "Beta Gloves")],
        "sutures-surgical-products": [],
    }
    responses = {ALPHA: success(alpha_page(), ALPHA), BETA: success(beta_page(), BETA)}
    orchestrator = Orchestrator(
        config, clock=clock, navigator=FakeNavigator(cards), fetcher=StubFetcher(responses, clock)
    )
    report = orchestrator.crawl()["report"]

    inventory = report["inventory"]
    assert inventory["products"]["unknown"] == 2
    assert inventory["variants"]["in_stock"] == 1
    assert inventory["variants"]["out_of_stock"] == 1
    assert inventory["variants"]["unknown"] == 1

    shared = {entry["variant_sku"]: entry for entry in report["data_quality"]["shared_skus"]}
    assert "SHARED-1" in shared
    entry = shared["SHARED-1"]
    assert {product["url"] for product in entry["products"]} == {ALPHA, BETA}
    assert entry["same_price"] is True
    assert entry["same_pack_size"] is True
    assert entry["same_availability"] is False


# ------------------------------------------------------------- coverage block
class PublishedNavigator(FakeNavigator):
    def enumerate(self, targets):
        result = super().enumerate(targets)
        for category in targets:
            if category.category_id == "gloves":
                page = result[category.category_id].pages[0]
                page.total_text = 92
                page.range_text = "Items 1-2 of 92"
                page.pagination_disallowed = True
        return result


def test_report_coverage_explains_published_gap(tmp_path):
    config = make_config(tmp_path)
    clock = FakeClock()
    cards = {
        "gloves": [card(FULL_A, "A"), card(FULL_B, "B")],
        "sutures-surgical-products": [],
    }
    orchestrator = Orchestrator(
        config,
        clock=clock,
        navigator=PublishedNavigator(cards),
        fetcher=StubFetcher(full_enrichment_responses(), clock),
    )
    report = orchestrator.crawl()["report"]
    coverage = {row["category_id"]: row for row in report["coverage"]["categories"]}
    gloves = coverage["gloves"]
    assert gloves["stored_products"] == 2
    assert gloves["compliant_total"] == 2
    assert gloves["published_total"] == 92
    assert gloves["published_gap"] == 90
    assert gloves["reachable_share"] == round(2 / 92, 4)
    assert gloves["gap_reason"] == "pagination_disallowed"

# ---------------------------------------------------------- packaging rules
def test_pack_rules_parse_n_pack_and_pairs_without_group_borrowing(tmp_path):
    from safco_agent.util import parse_pack_size

    assert parse_pack_size("OraSoothe Sockit gel 5-pack") == "5/pack"
    assert parse_pack_size("OraSoothe Sockit gel 25-pack") == "25/pack"
    assert parse_pack_size("50 pairs/box") == "50 pairs/box"
    assert parse_pack_size("50 pairs per box") == "50 pairs/box"
    assert parse_pack_size("300 gloves per box") == "300/box"
    assert parse_pack_size("3.4 oz") is None
    assert parse_pack_size("1234567-pack") is None
    assert parse_pack_size("1.5-pack") is None

    page = product_page(
        {
            "@type": "ProductGroup",
            "productGroupID": "OR-1",
            "name": "OraSoothe Sockit gel",
            "category": "Dental Supplies > Sutures & surgical products",
            "hasVariant": [
                {
                    "@type": "Product",
                    "sku": "5690102",
                    "name": "OraSoothe Sockit gel 5-pack",
                    "offers": offer(),
                },
                {
                    "@type": "Product",
                    "sku": "5690106",
                    "name": "OraSoothe Sockit gel 25-pack",
                    "offers": offer(),
                },
            ],
        }
    )
    raw = extract_product(page, "https://www.safcodental.com/product/orasoothe-sockit")
    product = validate_product(raw, category_refs()[1])
    assert {v.variant_sku: v.pack_size for v in product.variants} == {
        "5690102": "5/pack",
        "5690106": "25/pack",
    }
    # differing variant packs are never borrowed as the group value
    assert product.pack_size is None

    rinse = product_page(
        {
            "@type": "Product",
            "name": "OraSoothe Oral Coating Rinse 3.4 oz",
            "sku": "5106359",
            "offers": offer(),
        }
    )
    rinse_product = validate_product(
        extract_product(rinse, "https://www.safcodental.com/product/orasoothe-rinse"),
        category_refs()[1],
    )
    assert rinse_product.pack_size is None


def _variant_page(variants, name="OraSoothe Sockit gel"):
    return product_page(
        {
            "@type": "ProductGroup",
            "productGroupID": "GRP-PACK",
            "name": name,
            "hasVariant": variants,
        }
    )


def test_group_pack_requires_every_variant_known_and_equal():
    partial = _variant_page(
        [
            {"@type": "Product", "sku": "P-1", "name": "Sockit gel 5-pack", "offers": offer()},
            {"@type": "Product", "sku": "P-2", "name": "Sockit gel 5-pack", "offers": offer()},
            {"@type": "Product", "sku": "P-3", "name": "Sockit gel", "offers": offer()},
        ]
    )
    product = validate_product(
        extract_product(partial, "https://www.safcodental.com/product/pack-partial"),
        category_refs()[1],
    )
    assert product.pack_size is None
    assert {v.variant_sku: v.pack_size for v in product.variants} == {
        "P-1": "5/pack",
        "P-2": "5/pack",
        "P-3": None,
    }

    identical = _variant_page(
        [
            {"@type": "Product", "sku": "P-4", "name": "Sockit gel 25-pack", "offers": offer()},
            {"@type": "Product", "sku": "P-5", "name": "Sockit gel 25-pack", "offers": offer()},
        ]
    )
    grouped = validate_product(
        extract_product(identical, "https://www.safcodental.com/product/pack-identical"),
        category_refs()[1],
    )
    assert grouped.pack_size == "25/pack"


def test_display_text_never_uses_dict_identifiers_or_string_none():
    for brand in ({"@type": "Brand"}, {"@id": "https://example.com/brand/1"}):
        page = product_page(
            {
                "@type": "Product",
                "name": "Plain Product",
                "sku": "PL-1",
                "brand": brand,
                "offers": offer(),
            }
        )
        raw = extract_product(page, "https://www.safcodental.com/product/plain")
        assert raw.brand is None
        assert raw.name == "Plain Product"


def test_recommendation_title_is_capped_like_the_browser_path():
    long_title = "T" * 200
    body = (
        '<div id="relatedProducts">'
        f'<a href="/product/long-title"><span>{long_title}</span></a>'
        "</div>"
    )
    page = product_page(
        {"@type": "Product", "name": "Title Cap", "sku": "TC-1", "offers": offer()},
        body,
    )
    raw = extract_product(page, "https://www.safcodental.com/product/title-cap")
    assert raw.alternatives[0].title == "T" * 120
