"""v1.12 work packages (PRD §8 / plan §8.3 / ADR-0025).

WP-01: field value/state consistency (``unit_pack`` aggregation write-back),
report vs CSV agreement, variant-level field coverage and a full-field audit.
"""

from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path

from safco_agent.export import write_manifest_index
from safco_agent.extract import FIELD_CONTRACT, extract_product
from safco_agent.models import FetchResult
from safco_agent.navigator import Discovery
from safco_agent.orchestrator import Orchestrator
from safco_agent.storage import Storage
from safco_agent.util import FakeClock, scrub_url
from safco_agent.validator import validate_product

from tests.conftest import FakeNavigator, StubFetcher, card, category_refs, make_config

GLOVES_URL = "https://www.safcodental.com/product/v112-aggregated-pack"
SUTURES_URL = "https://www.safcodental.com/product/v112-no-pack"


def offer(price: str = "10.00") -> dict:
    return {
        "@type": "Offer",
        "price": price,
        "priceCurrency": "USD",
        "availability": "https://schema.org/InStock",
    }


def product_page(payload: dict) -> str:
    return (
        "<html><head>"
        f'<script type="application/ld+json">{json.dumps(payload)}</script>'
        "</head><body></body></html>"
    )


def success(html: str, url: str) -> FetchResult:
    return FetchResult(ok=True, outcome="success", url=url, status_code=200, text=html, final_url=url)


def aggregated_pack_page() -> str:
    """Group name carries no pack; every variant carries the same pack text."""
    return product_page(
        {
            "@context": "https://schema.org",
            "@type": "ProductGroup",
            "productGroupID": "GRP-AGG",
            "name": "Safety Scalpels",
            "category": "Dental Supplies > Dental Exam Gloves",
            "brand": {"@type": "Brand", "name": "DemoBrand"},
            "hasVariant": [
                {"@type": "Product", "sku": "AGG-1", "name": "Safety Scalpels 10/pack", "offers": offer()},
                {"@type": "Product", "sku": "AGG-2", "name": "Safety Scalpels 10/pack", "offers": offer()},
            ],
        }
    )


def no_pack_page() -> str:
    return product_page(
        {
            "@context": "https://schema.org",
            "@type": "Product",
            "name": "OraSoothe Oral Coating Rinse 3.4 oz",
            "sku": "5106359",
            "category": "Dental Supplies > Sutures & surgical products",
            "brand": {"@type": "Brand", "name": "DemoBrand"},
            "offers": offer(),
        }
    )


# ------------------------------------------------------- WP-01: field states
def test_group_pack_state_is_observed_after_variant_aggregation():
    raw = extract_product(aggregated_pack_page(), GLOVES_URL)
    # Precondition: extraction's group-level pass sees no pack, so the state
    # starts as missing; only the validator's variant aggregation can fill it.
    assert raw.pack_size is None
    assert raw.fields["unit_pack"].status.value == "missing"

    product = validate_product(raw, category_refs()[0])
    assert product.pack_size == "10/pack"
    state = product.fields["unit_pack"]
    assert state.status.value == "observed"
    assert state.source == "jsonld_variants"

    # An empty final value must stay missing (FR-29: no fabricated observations).
    plain = validate_product(
        extract_product(no_pack_page(), SUTURES_URL), category_refs()[1]
    )
    assert plain.pack_size is None
    assert plain.fields["unit_pack"].status.value == "missing"


def run_two_product_crawl(tmp_path):
    config = make_config(tmp_path)
    clock = FakeClock()
    cards = {
        "gloves": [card(GLOVES_URL, "Safety Scalpels")],
        "sutures-surgical-products": [card(SUTURES_URL, "OraSoothe Rinse")],
    }
    responses = {
        GLOVES_URL: success(aggregated_pack_page(), GLOVES_URL),
        SUTURES_URL: success(no_pack_page(), SUTURES_URL),
    }
    orchestrator = Orchestrator(
        config,
        clock=clock,
        navigator=FakeNavigator(cards),
        fetcher=StubFetcher(responses, clock),
    )
    result = orchestrator.crawl()
    orchestrator.storage.close()
    return config, result


def read_products_csv(config):
    path = config.output_path() / "products.csv"
    with open(path, encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def test_report_unit_pack_observed_equals_csv_non_empty(tmp_path):
    config, result = run_two_product_crawl(tmp_path)
    report = result["report"]
    rows = read_products_csv(config)

    non_empty = [row for row in rows if row["pack_size"]]
    assert len(non_empty) == 1
    # No row may carry a value while its state says missing (I-02 / AC-19).
    contradictions = [
        row
        for row in rows
        if row["pack_size"]
        and json.loads(row["field_states_json"])["unit_pack"]["status"] != "observed"
    ]
    assert contradictions == []

    unit_pack = next(field for field in report["fields"] if field["field"] == "unit_pack")
    assert unit_pack["applicable"] == len(rows)
    assert unit_pack["observed"] == len(non_empty)
    assert unit_pack["missing"] == len(rows) - len(non_empty)


def test_variant_field_coverage_matches_csv(tmp_path):
    config, result = run_two_product_crawl(tmp_path)
    coverage = {row["field"]: row for row in result["report"]["variant_fields"]}
    with open(config.output_path() / "variants.csv", encoding="utf-8", newline="") as handle:
        variants = list(csv.DictReader(handle))

    assert set(coverage) == {"price", "currency", "availability", "pack_size", "image_url"}
    for row in coverage.values():
        assert row["applicable"] == len(variants)
    assert coverage["pack_size"]["observed"] == sum(1 for row in variants if row["pack_size"])
    assert coverage["price"]["observed"] == sum(1 for row in variants if row["price"])
    assert coverage["image_url"]["observed"] == sum(1 for row in variants if row["image_url"])


def test_all_product_field_states_match_values(tmp_path):
    """Audit every external field; only unit_pack was non-compliant before v1.12."""
    config, result = run_two_product_crawl(tmp_path)
    report = result["report"]
    # Re-read the exported CSV: the reviewer-facing artifact must agree with
    # the report's per-field states.
    rows = read_products_csv(config)
    assert rows, "pipeline produced no products"
    for row in rows:
        states = json.loads(row["field_states_json"])
        assert sorted(states) == sorted(FIELD_CONTRACT)
        observed = lambda name: states[name]["status"] in ("observed", "inherited")  # noqa: E731
        assert observed("product_name") and row["name"]
        assert observed("product_url") and row["canonical_url"]
        assert observed("brand") == bool(row["brand"])
        assert observed("sku") == bool(row["group_sku"])
        assert observed("category_hierarchy") == bool(row["category_path"])
        assert observed("price") == bool(row["price_min"])
        assert observed("description") == bool(row["description"])
        assert observed("unit_pack") == bool(row["pack_size"])
        assert observed("images") == bool(json.loads(row["images_json"]))
        assert observed("specifications") == bool(json.loads(row["specs_json"]))
        assert observed("alternatives") == bool(json.loads(row["alternatives_json"]))
    assert report["totals"]["products"] == len(rows)


# --------------------------------------------- WP-03: output/report hygiene
def test_report_has_no_absolute_local_path(tmp_path):
    config, result = run_two_product_crawl(tmp_path)
    report = result["report"]
    log_file = report["logging"]["file"]
    assert log_file is None or not Path(log_file).is_absolute(), log_file
    logging_blob = json.dumps(report["logging"], ensure_ascii=False)
    assert "\\" not in logging_blob
    assert str(config.project_root) not in logging_blob


def test_output_manifest_inventory_is_single_run_or_indexed(tmp_path):
    output_dir = tmp_path / "output"
    output_dir.mkdir(parents=True, exist_ok=True)
    stale = output_dir / "manifest_20200101T000000Z-aaaaaa_20200101T000000-bbbbbb.json"
    stale.write_text('{"run_id": "20200101T000000Z-aaaaaa", "items": []}', encoding="utf-8")

    config, result = run_two_product_crawl(tmp_path)
    index = json.loads((output_dir / "manifest_index.json").read_text(encoding="utf-8"))

    assert index["run_id"] == result["run_id"]
    entries = {entry["path"]: entry for entry in index["files"]}
    assert f"archive/{stale.name}" in entries
    assert entries[f"archive/{stale.name}"]["run_id"] == "20200101T000000Z-aaaaaa"
    assert entries[f"archive/{stale.name}"]["type"] == "manifest"
    assert not stale.exists()

    # Only the current run's manifest stays at the top level (index excluded).
    current_manifests = [
        path
        for path in output_dir.glob("manifest_*.json")
        if path.name != "manifest_index.json"
    ]
    assert current_manifests
    assert all(result["run_id"] in path.name for path in current_manifests)
    assert entries[current_manifests[0].name]["type"] == "manifest"
    assert entries[current_manifests[0].name]["item_count"] == 2

    assert entries["run_report.json"]["type"] == "report"
    assert entries["products.csv"]["type"] == "csv"
    assert entries["products.csv"]["item_count"] == 2

    on_disk = {
        path.relative_to(output_dir).as_posix()
        for path in output_dir.rglob("*")
        if path.is_file()
        and path.name != "manifest_index.json"
        and "__pycache__" not in path.parts
    }
    assert on_disk == set(entries)
    for entry in index["files"]:
        payload = (output_dir / entry["path"]).read_bytes()
        assert hashlib.sha256(payload).hexdigest() == entry["sha256"]
        assert entry["bytes"] == len(payload)


def test_manifest_index_requires_explicit_generation_for_existing_artifacts(tmp_path):
    """Re-indexing an existing directory is deterministic and does not invent files."""
    output_dir = tmp_path / "output"
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "run_report.json").write_text('{"totals": {"products": 3}}', encoding="utf-8")
    index_path = write_manifest_index(output_dir, "20261128T000000Z-abc123")
    index = json.loads(index_path.read_text(encoding="utf-8"))
    assert index["run_id"] == "20261128T000000Z-abc123"
    assert [entry["path"] for entry in index["files"]] == ["run_report.json"]
    assert index["files"][0]["item_count"] == 3


# --------------------------------------- WP-04: reverse-scan coverage basis
REV_GLOVES = "https://www.safcodental.com/product/v112-rev-gloves"
REV_SUTURES = "https://www.safcodental.com/product/v112-rev-sutures"
REV_NON_MEMBER = "https://www.safcodental.com/product/v112-rev-non-member"


def reverse_pdp(category: str, name: str, sku: str) -> str:
    return product_page(
        {
            "@context": "https://schema.org",
            "@type": "Product",
            "name": name,
            "sku": sku,
            "category": category,
            "brand": {"@type": "Brand", "name": "DemoBrand"},
            "offers": offer(),
        }
    )


class ReverseNavigator(FakeNavigator):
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


class RecordingFetcher(StubFetcher):
    """StubFetcher that also records request_attempts, like the real client."""

    def fetch(self, phase, url, category_id, item_id=None, **kwargs):
        result = super().fetch(phase, url, category_id, item_id, **kwargs)
        if self.storage is not None and self.run_id:
            self.storage.record_attempt(
                self.run_id,
                phase,
                scrub_url(url),
                1,
                result.outcome,
                status_code=result.status_code,
                item_id=item_id,
                category_id=category_id,
                duration_ms=result.duration_ms or 0,
            )
        return result


def run_reverse_scan(tmp_path):
    config = make_config(tmp_path)
    config.reverse_scan = config.reverse_scan.model_copy(update={"enabled": True})
    clock = FakeClock()
    urls = [REV_GLOVES, REV_SUTURES, REV_NON_MEMBER]
    fetcher = RecordingFetcher(
        {
            REV_GLOVES: success(
                reverse_pdp(
                    "Dental Supplies > Dental Exam Gloves > Nitrile gloves",
                    "V112 Reverse Gloves",
                    "RG-1",
                ),
                REV_GLOVES,
            ),
            REV_SUTURES: success(
                reverse_pdp(
                    "Dental Supplies > Sutures & surgical products > Sutures",
                    "V112 Reverse Sutures",
                    "RS-1",
                ),
                REV_SUTURES,
            ),
            REV_NON_MEMBER: success(
                reverse_pdp(
                    "Dental Supplies > Anesthetics > Injectable Anesthetics",
                    "V112 Non Member",
                    "NM-1",
                ),
                REV_NON_MEMBER,
            ),
        },
        clock,
    )
    orchestrator = Orchestrator(
        config, clock=clock, navigator=ReverseNavigator(urls), fetcher=fetcher
    )
    result = orchestrator.crawl()
    orchestrator.storage.close()
    return config, result, fetcher


def test_reverse_scan_coverage_basis_is_not_self_referential(tmp_path):
    _config, result, _fetcher = run_reverse_scan(tmp_path)
    report = result["report"]
    coverage = report["coverage"]

    assert coverage["coverage_basis"] == "members_found_over_sitemap_urls"
    assert coverage["members_found"] == 2
    assert coverage["compliant_reachable"] is None
    assert coverage["published_total"] is None
    assert coverage["scan_yield"] == round(2 / 3, 4)
    assert coverage["totals"]["compliant_reachable"] is None
    assert coverage["totals"]["published_total"] is None
    assert coverage["totals"]["members_found"] == 2

    rows = {row["category_id"]: row for row in coverage["categories"]}
    gloves = rows["gloves"]
    assert gloves["members_found"] == 1
    assert gloves["compliant_reachable"] is None
    assert gloves["compliant_coverage"] is None
    assert gloves["scan_yield"] == round(1 / 3, 4)
    assert gloves["published_total"] is None
    # Legacy alias stays populated but is never a coverage denominator.
    assert gloves["compliant_total"] == 1
    assert report["compliance"]["compliant_coverage"] == {
        "gloves": None,
        "sutures-surgical-products": None,
    }


def test_reverse_scan_listing_counters_are_labelled(tmp_path):
    _config, result, _fetcher = run_reverse_scan(tmp_path)
    report = result["report"]
    for entry in report["categories"]:
        assert entry["listing_evidence"] == {"source": "sitemap_scan", "synthetic": True}
    reverse = report["reverse_scan"]
    assert reverse["members_by_category"] == {
        "gloves": 1,
        "sutures-surgical-products": 1,
    }
    assert reverse["member_details_reused"] == 2


def test_site_plan_uses_scan_and_detail_counts(tmp_path):
    _config, result, fetcher = run_reverse_scan(tmp_path)
    report = result["report"]
    plan = report["full_site_plan"]
    actual = plan["actual"]

    assert actual["scan_attempts"] == 3
    assert actual["member_detail_attempts"] == 0
    assert actual["total_attempts"] == report["http"]["attempts"]
    assert (
        actual["discovery_attempts"]
        + actual["scan_attempts"]
        + actual["member_detail_attempts"]
        + actual["listing_attempts"]
        + actual["enrichment_attempts"]
        == actual["total_attempts"]
    )
    estimate = plan["estimate"]
    assert estimate["listing_requests"] == 0
    assert estimate["scan_requests"] == 3
    assert estimate["detail_requests"] == 0
    assert estimate["member_detail_requests"] == 0

    # Each member PDP is fetched exactly once (scan); no duplicate detail request.
    for url in (REV_GLOVES, REV_SUTURES):
        assert [call["url"] for call in fetcher.calls].count(url) == 1


# ------------------------------------ WP-05: category attribution export
def read_category_rows(config):
    with open(
        config.output_path() / "product_categories.csv", encoding="utf-8", newline=""
    ) as handle:
        return list(csv.DictReader(handle))


def test_product_categories_csv_has_source_and_category_path(tmp_path):
    reverse_config, _result, _fetcher = run_reverse_scan(tmp_path / "reverse")
    rows = read_category_rows(reverse_config)
    assert rows
    assert {row["source"] for row in rows} == {"sitemap_scan"}
    assert all(row["category_path"] for row in rows)
    paths = {row["category_id"]: row["category_path"] for row in rows}
    assert paths["gloves"] == "Dental Supplies > Dental Exam Gloves"
    assert paths["sutures-surgical-products"] == "Dental Supplies > Sutures & surgical products"

    listing_config, _listing_result = run_two_product_crawl(tmp_path / "listing")
    listing_rows = read_category_rows(listing_config)
    assert {row["source"] for row in listing_rows} == {"listing"}
    assert all(row["category_path"] for row in listing_rows)


def test_reverse_scan_rows_are_not_plp_evidence(tmp_path):
    config, result, _fetcher = run_reverse_scan(tmp_path)
    rows = read_category_rows(config)
    # Reverse-scan page/position are synthetic, so they stay empty in the CSV.
    assert all(row["page"] == "" and row["position"] == "" for row in rows)
    for entry in result["report"]["categories"]:
        assert entry["listing_evidence"] == {"source": "sitemap_scan", "synthetic": True}
    assert result["report"]["data_quality"]["category_path_unresolved"] == 0


# ------------------------------------------ WP-06: full-enrichment evidence
class FullEnrichNavigator(FakeNavigator):
    def __init__(self, cards_by_category):
        super().__init__(cards_by_category)
        self.entries: list[tuple[str, str]] = []

    def enrich(self, entries):
        self.entries = list(entries)
        return {
            url: {
                "specs": [],
                "alternatives": [{"url": f"{url}-related", "title": "Related item"}],
                "recommendation_status": "found",
                "reason": None,
                "duration_ms": 1,
                "category_id": category_id,
            }
            for url, category_id in entries
        }


def test_full_enrichment_report_exposes_attempt_and_title_coverage(tmp_path):
    config = make_config(tmp_path)
    config.enrichment = config.enrichment.model_copy(
        update={"enabled": True, "mode": "full", "sample_per_category": 0}
    )
    clock = FakeClock()
    navigator = FullEnrichNavigator(
        {
            "gloves": [card(GLOVES_URL, "Safety Scalpels")],
            "sutures-surgical-products": [card(SUTURES_URL, "OraSoothe Rinse")],
        }
    )
    orchestrator = Orchestrator(
        config,
        clock=clock,
        navigator=navigator,
        fetcher=StubFetcher(
            {
                GLOVES_URL: success(aggregated_pack_page(), GLOVES_URL),
                SUTURES_URL: success(no_pack_page(), SUTURES_URL),
            },
            clock,
        ),
    )
    report = orchestrator.crawl()["report"]
    orchestrator.storage.close()
    recommendations = report["recommendations"]

    assert sorted(url for url, _ in navigator.entries) == sorted([GLOVES_URL, SUTURES_URL])
    assert recommendations["mode"] == "full"
    assert recommendations["products_total"] == 2
    assert recommendations["products_attempted"] == 2
    assert recommendations["product_attempt_coverage"] == 1.0
    assert recommendations["field_states"] == {
        "found": 2,
        "not_present": 0,
        "failed": 0,
        "not_attempted": 0,
    }
    assert recommendations["relations"] == 2
    assert recommendations["relations_with_title"] == 2
    assert recommendations["relations_missing_title"] == 0
    assert recommendations["title_coverage"] == 1.0


def test_reexport_does_not_move_other_runs_manifests(tmp_path):
    """A re-export of an older run must not relocate another run's artifacts."""
    output_dir = tmp_path / "output"
    output_dir.mkdir(parents=True, exist_ok=True)
    foreign = output_dir / "manifest_20260101T000000Z-ffff01_20260101T000000-aaaaaa.json"
    foreign.write_text('{"items": [1, 2]}', encoding="utf-8")
    (output_dir / "run_report.json").write_text('{"totals": {"products": 1}}', encoding="utf-8")

    write_manifest_index(output_dir, "20261128T000000Z-newrun")

    assert foreign.exists()
    index = json.loads((output_dir / "manifest_index.json").read_text(encoding="utf-8"))
    entry = next(item for item in index["files"] if item["path"] == foreign.name)
    assert entry["run_id"] == "20260101T000000Z-ffff01"
    assert entry["item_count"] == 2


def test_aggregate_counts_separate_backoff_from_request_phases(tmp_path):
    config = make_config(tmp_path)
    storage = Storage(config.db_file())
    clock = FakeClock()
    storage.create_run("run-backoff", config.snapshot(), clock.now(), clock.now(), 60, "test")
    storage.record_attempt(
        "run-backoff", "detail", "https://www.safcodental.com/product/x", 1, "backoff",
        category_id="gloves", duration_ms=0,
    )
    storage.record_attempt(
        "run-backoff", "detail", "https://www.safcodental.com/product/x", 2, "success",
        status_code=200, category_id="gloves", duration_ms=5,
    )
    counts = storage.aggregate_counts("run-backoff")
    storage.close()

    assert counts["attempts"] == 1
    assert counts["phases"]["detail"] == 2
    assert counts["phases_non_backoff"]["detail"] == 1
    assert sum(counts["phases_non_backoff"].values()) == counts["attempts"]
