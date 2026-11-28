from __future__ import annotations

import csv
import json
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from safco_agent.export import export_run
from safco_agent.extract import classify, extract_product, parse_listing_cards
from safco_agent.models import (
    CategoryRef,
    FetchResult,
    ItemStatus,
    PageType,
    ProductRef,
)
from safco_agent.orchestrator import Orchestrator
from safco_agent.storage import Storage
from safco_agent.util import FakeClock, canonicalize_product_url
from safco_agent.validator import product_from_listing, validate_product

from tests.conftest import FakeNavigator, StubFetcher, card, make_config, read_fixture

T0 = datetime(2026, 11, 28, tzinfo=timezone.utc)


def gloves_url() -> str:
    return "https://www.safcodental.com/product/demo-nitrile-gloves"


def simple_url() -> str:
    return "https://www.safcodental.com/product/demo-simple"


def success(html: str, url: str) -> FetchResult:
    return FetchResult(ok=True, outcome="success", url=url, status_code=200, text=html, final_url=url)


# --------------------------------------------------------------------- extract
def test_extract_grouped_product():
    raw = extract_product(read_fixture("pdp_grouped.html"), gloves_url())
    assert raw.name == "Demo Nitrile Gloves"
    assert raw.brand == "DemoBrand"
    assert raw.group_sku == "DG-100"
    assert raw.category_path == "Dental Supplies > Dental Exam Gloves > Nitrile gloves"
    assert len(raw.variants) == 3
    assert [v.variant_sku for v in raw.variants] == ["DG-100-S", "DG-100-M", "DG-100-L"]
    assert raw.price_min == Decimal('12.50')
    assert raw.price_max == Decimal('14.50')
    assert raw.currency == "USD"
    assert raw.pack_size == "300/box"
    assert raw.variants[1].availability == "out_of_stock"
    assert raw.fields["specifications"].status.value == "not_present"


def test_extract_simple_product_and_table_specs():
    raw = extract_product(read_fixture("pdp_simple.html"), simple_url())
    assert raw.name == "Demo Simple Product"
    assert len(raw.variants) == 1
    assert raw.variants[0].variant_sku == "DS-1"
    assert raw.variants[0].price == Decimal('9.99')
    labels = {spec.label for spec in raw.specs}
    assert {"Material", "Size"} <= labels
    assert raw.fields["specifications"].status.value == "observed"


def test_classify_detail_listing_and_challenge():
    assert classify(200, read_fixture("pdp_grouped.html"), gloves_url()) == PageType.DETAIL
    assert classify(200, read_fixture("listing.html"), "https://www.safcodental.com/catalog/gloves") == PageType.LISTING
    assert classify(403, read_fixture("challenge.html"), "https://www.safcodental.com/catalog/gloves") == PageType.CHALLENGE


def test_listing_cards_promo_duplicate_and_tracking_params():
    cards, seen = parse_listing_cards(read_fixture("listing.html"), "https://www.safcodental.com/catalog/gloves")
    assert seen is True
    assert len(cards) == 4
    assert cards[0].canonical_url == gloves_url()
    assert cards[1].canonical_url == simple_url()  # utm_source stripped
    assert cards[2].is_promo is True
    assert cards[3].canonical_url == gloves_url()  # duplicate is counted, deduped by caller


def test_canonical_url_rules():
    assert canonicalize_product_url("https://www.safcodental.com/product/x?utm_source=a&gclid=b") == "https://www.safcodental.com/product/x"
    assert canonicalize_product_url("https://www.safcodental.com/catalog/gloves") is None
    assert canonicalize_product_url("/product/x", base="https://www.safcodental.com/catalog/gloves") == "https://www.safcodental.com/product/x"


def test_listing_fallback_product():
    category = CategoryRef(category_id="gloves", url="https://www.safcodental.com/catalog/gloves", name="Dental Exam Gloves")
    ref = ProductRef(
        item_id="x",
        category_id="gloves",
        url=gloves_url(),
        canonical_url=gloves_url(),
        page=1,
        position=1,
        hints={"name": "Demo from listing", "brand": "DemoBrand", "price_text": "$10.00"},
    )
    product = product_from_listing(ref, category)
    assert product.name == "Demo from listing"
    assert product.sources["degraded"] == "listing_only"
    assert product.fields["description"].status.value == "not_attempted"


# --------------------------------------------------------------------- storage
def seed(storage: Storage, config, run_id: str = "run-1") -> None:
    clock = FakeClock()
    storage.create_run(run_id, config.snapshot(), clock.now(), clock.now(), 3600, "fixture")
    category = CategoryRef(
        category_id="gloves", url="https://www.safcodental.com/catalog/gloves", name="Dental Exam Gloves"
    )
    storage.upsert_category(category, clock.now())
    storage.start_run_category(run_id, category, "fixture")
    storage.add_item(
        run_id,
        {
            "item_id": "item-1",
            "category_id": "gloves",
            "target_ref": "u_x",
            "url": gloves_url(),
            "page": 1,
            "position": 1,
        },
        clock.now(),
    )


def build_product(name: str = "Demo Nitrile Gloves"):
    raw = extract_product(read_fixture("pdp_grouped.html"), gloves_url())
    raw.name = name
    category = CategoryRef(
        category_id="gloves", url="https://www.safcodental.com/catalog/gloves", name="Dental Exam Gloves"
    )
    return validate_product(raw, category), category


def test_rerun_is_idempotent_and_run_snapshots_are_stable(tmp_path):
    config = make_config(tmp_path)
    storage = Storage(config.db_file())
    seed(storage, config, "run-1")
    product1, category = build_product("Original Name")
    storage.commit_product("run-1", "item-1", product1, category, 1, 1)
    seed(storage, config, "run-2")
    product2, _ = build_product("Changed Name")
    storage.commit_product("run-2", "item-1", product2, category, 1, 1)
    assert storage.conn.execute("SELECT COUNT(*) n FROM products").fetchone()["n"] == 1
    assert storage.conn.execute("SELECT COUNT(*) n FROM variants").fetchone()["n"] == 3
    first = storage.export_snapshot("run-1")[0]["data"]["name"]
    second = storage.export_snapshot("run-2")[0]["data"]["name"]
    assert first == "Original Name"
    assert second == "Changed Name"
    storage.close()


def test_product_commit_is_atomic_on_failure(tmp_path):
    config = make_config(tmp_path)
    storage = Storage(config.db_file())
    seed(storage, config, "run-1")
    storage.conn.execute(
        """CREATE TRIGGER fail_snapshot BEFORE INSERT ON run_products
           BEGIN SELECT RAISE(ABORT, 'boom'); END;"""
    )
    product, category = build_product()
    with pytest.raises(Exception):
        storage.commit_product("run-1", "item-1", product, category, 1, 1)
    assert storage.conn.execute("SELECT COUNT(*) n FROM products").fetchone()["n"] == 0
    assert storage.conn.execute("SELECT COUNT(*) n FROM variants").fetchone()["n"] == 0
    assert storage.get_items("run-1")[0]["status"] == ItemStatus.PENDING.value
    storage.close()


def test_checkpoint_writes_manifest_atomically_and_rolls_back(tmp_path):
    config = make_config(tmp_path)
    storage = Storage(config.db_file())
    seed(storage, config, "run-1")
    manifest = config.output_path() / "manifest_run-1.json"
    entries = [
        {
            "item_id": "item-1",
            "target_ref": "u_x",
            "url": gloves_url(),
            "status": "pending",
            "reasons": [],
            "attempts": 0,
            "retry_at": None,
            "source": "listing",
            "degradation_level": 0,
        }
    ]
    storage.checkpoint(
        "run-1",
        circuit_rows=[],
        meta={"epoch": 0},
        pending_rows=[],
        manifest_entries=entries,
        manifest_path=manifest,
        run_status="partial",
        degradation={"degradation_level": 0},
        now=FakeClock().now(),
    )
    assert manifest.exists()
    assert json.loads(manifest.read_text(encoding="utf-8"))["items"][0]["item_id"] == "item-1"
    # rollback path: manifest index insert aborts and compensating cleanup removes the file
    manifest2 = config.output_path() / "manifest_run-1_b.json"
    storage.conn.execute(
        """CREATE TRIGGER fail_manifest BEFORE INSERT ON run_manifests
           BEGIN SELECT RAISE(ABORT, 'boom'); END;"""
    )
    with pytest.raises(Exception):
        storage.checkpoint(
            "run-1",
            circuit_rows=[],
            meta={"epoch": 1},
            pending_rows=[],
            manifest_entries=entries,
            manifest_path=manifest2,
            run_status="partial",
            degradation={"degradation_level": 0},
            now=FakeClock().now(),
        )
    assert not manifest2.exists()
    storage.close()


# ----------------------------------------------------------------------- e2e
def make_cards():
    return {
        "gloves": [card(gloves_url(), "Demo Nitrile Gloves", price="$12.50")],
        "sutures-surgical-products": [card(simple_url(), "Demo Simple Product", price="$9.99")],
    }


def make_responses():
    return {
        gloves_url(): success(read_fixture("pdp_grouped.html"), gloves_url()),
        simple_url(): success(read_fixture("pdp_simple.html"), simple_url()),
    }


def test_end_to_end_two_categories(tmp_path):
    config = make_config(tmp_path)
    clock = FakeClock()
    orchestrator = Orchestrator(
        config,
        clock=clock,
        navigator=FakeNavigator(make_cards()),
        fetcher=StubFetcher(make_responses(), clock),
    )
    result = orchestrator.crawl()
    report = result["report"]
    assert result["status"] == "completed"
    assert report["totals"]["products"] == 2
    assert report["totals"]["variants"] == 4
    assert len(report["categories"]) == 2
    assert all(c["status"] == "complete" for c in report["categories"])
    assert len(report["fields"]) == 12
    outputs = Path(report["outputs"]["products_csv"])
    assert outputs.exists()
    rows = list(csv.DictReader(open(outputs, encoding="utf-8")))
    assert len(rows) == 2
    variants = Path(report["outputs"]["variants_csv"])
    assert len(list(csv.DictReader(open(variants, encoding="utf-8")))) == 4
    manifests = list(config.output_path().glob(f"manifest_{result['run_id']}_*.json"))
    assert len(manifests) == 1
    storage = orchestrator.storage
    assert storage.get_run(result["run_id"])["status"] == "completed"
    storage.close()


def test_second_run_has_no_duplicate_business_rows(tmp_path):
    config = make_config(tmp_path)
    clock = FakeClock()
    run_ids = []
    for _ in range(2):
        orchestrator = Orchestrator(
            config, clock=clock, navigator=FakeNavigator(make_cards()), fetcher=StubFetcher(make_responses(), clock)
        )
        result = orchestrator.crawl()
        run_ids.append(result["run_id"])
        orchestrator.storage.close()
    storage = Storage(config.db_file())
    assert storage.conn.execute("SELECT COUNT(*) n FROM products").fetchone()["n"] == 2
    assert storage.conn.execute("SELECT COUNT(*) n FROM variants").fetchone()["n"] == 4
    assert storage.conn.execute("SELECT COUNT(*) n FROM product_categories").fetchone()["n"] == 2
    assert len(run_ids) == 2 and run_ids[0] != run_ids[1]
    storage.close()


def business_signature(db_path: Path):
    storage = Storage(db_path)
    products = storage.conn.execute(
        "SELECT product_id, canonical_url, name, price_min_minor, availability FROM products ORDER BY product_id"
    ).fetchall()
    variants = storage.conn.execute(
        "SELECT product_id, variant_sku, price_minor, availability FROM variants ORDER BY product_id, variant_sku"
    ).fetchall()
    links = storage.conn.execute(
        "SELECT product_id, category_id FROM product_categories ORDER BY product_id, category_id"
    ).fetchall()
    result = ([tuple(row) for row in products], [tuple(row) for row in variants], [tuple(row) for row in links])
    storage.close()
    return result


def test_resume_matches_clean_run(tmp_path):
    clean_config = make_config(tmp_path / "clean")
    clean = Orchestrator(
        clean_config, clock=FakeClock(), navigator=FakeNavigator(make_cards()), fetcher=StubFetcher(make_responses(), FakeClock())
    )
    clean.crawl()
    clean.storage.close()

    resume_root = tmp_path / "resume"
    resume_config = make_config(resume_root)
    interrupted = Orchestrator(
        resume_config,
        clock=FakeClock(),
        navigator=FakeNavigator(make_cards()),
        fetcher=StubFetcher(make_responses(), FakeClock()),
        stop_after_items=1,
    )
    first = interrupted.crawl()
    assert first["status"] == "partial"
    interrupted.storage.close()

    resumed = Orchestrator(
        resume_config, clock=FakeClock(), navigator=FakeNavigator(make_cards()), fetcher=StubFetcher(make_responses(), FakeClock())
    )
    second = resumed.resume(first["run_id"])
    assert second["status"] == "completed"
    resumed.storage.close()

    assert business_signature(clean_config.db_file()) == business_signature(resume_config.db_file())


def test_export_escapes_formula_cells(tmp_path):
    config = make_config(tmp_path)
    storage = Storage(config.db_file())
    seed(storage, config, "run-1")
    product, category = build_product("=SUM(A1:A2)")
    product.description = "@cmd"
    storage.commit_product("run-1", "item-1", product, category, 1, 1)
    report = {
        "run_id": "run-1",
        "status": "completed",
        "categories": [],
        "full_site_plan": {},
    }
    paths = export_run(storage, "run-1", config, report)
    # JSON exports must use LF on every platform so manifest hashes stay stable.
    for key in ("run_report_json", "site_plan_json"):
        assert b"\r\n" not in paths[key].read_bytes()
    rows = list(csv.DictReader(open(paths["products_csv"], encoding="utf-8")))
    assert rows[0]["name"].startswith("'=")
    assert rows[0]["description"].startswith("'@")
    assert rows[0]["images_json"].startswith("[")
    storage.close()
