"""AC-04 / plan §6: re-export must use each run's own report snapshot.

Two runs share one output directory (B overwrites the shared
``run_report.json``). Re-exporting A must restore A's report, CSVs and site
plan, and must never adopt B's shared file for A.
"""

from __future__ import annotations

import csv
import json
from types import SimpleNamespace

from safco_agent.cli import _run_export
from safco_agent.models import FetchResult
from safco_agent.orchestrator import Orchestrator
from safco_agent.storage import Storage
from safco_agent.util import FakeClock

from tests.conftest import FakeNavigator, StubFetcher, card, make_config, read_fixture

SIMPLE = "https://www.safcodental.com/product/demo-simple"
GROUPED = "https://www.safcodental.com/product/demo-nitrile-gloves"


def success(url: str, fixture: str) -> FetchResult:
    return FetchResult(
        ok=True,
        outcome="success",
        url=url,
        status_code=200,
        text=read_fixture(fixture),
        final_url=url,
    )


def crawl(config, cards, responses) -> dict:
    clock = FakeClock()
    orchestrator = Orchestrator(
        config,
        clock=clock,
        navigator=FakeNavigator(cards),
        fetcher=StubFetcher(responses, clock),
    )
    result = orchestrator.crawl()
    orchestrator.storage.close()
    return result


def test_export_selects_the_runs_own_report_and_restores_the_shared_file(tmp_path):
    config = make_config(tmp_path)
    run_a = crawl(
        config,
        {"gloves": [card(SIMPLE, "Demo Simple Product")], "sutures-surgical-products": []},
        {SIMPLE: success(SIMPLE, "pdp_simple.html")},
    )
    run_b = crawl(
        config,
        {
            "gloves": [card(SIMPLE, "Demo Simple Product"), card(GROUPED, "Demo Nitrile Gloves")],
            "sutures-surgical-products": [],
        },
        {
            SIMPLE: success(SIMPLE, "pdp_simple.html"),
            GROUPED: success(GROUPED, "pdp_grouped.html"),
        },
    )
    assert run_a["run_id"] != run_b["run_id"]
    shared = config.output_path() / "run_report.json"
    assert json.loads(shared.read_text(encoding="utf-8"))["run_id"] == run_b["run_id"]

    # Re-export A: every artifact must belong to A again.
    assert _run_export(SimpleNamespace(run_id=run_a["run_id"]), config) == 0
    report = json.loads(shared.read_text(encoding="utf-8"))
    assert report["run_id"] == run_a["run_id"]
    assert report["totals"]["products"] == 1
    with open(config.output_path() / "products.csv", encoding="utf-8", newline="") as handle:
        assert len(list(csv.DictReader(handle))) == 1
    plan = json.loads((config.output_path() / "site_plan.json").read_text(encoding="utf-8"))
    assert plan["basis"]["measured_from_run_id"] == run_a["run_id"]

    # Re-export B still selects B's snapshot.
    assert _run_export(SimpleNamespace(run_id=run_b["run_id"]), config) == 0
    report = json.loads(shared.read_text(encoding="utf-8"))
    assert report["run_id"] == run_b["run_id"]
    assert report["totals"]["products"] == 2

    # Legacy run without a stored snapshot: the shared file currently belongs
    # to B, so it must not be adopted for A; only recoverable facts are written.
    storage = Storage(config.db_file())
    storage.conn.execute("DELETE FROM run_reports WHERE run_id=?", (run_a["run_id"],))
    storage.conn.commit()
    storage.close()
    assert _run_export(SimpleNamespace(run_id=run_a["run_id"]), config) == 0
    report = json.loads(shared.read_text(encoding="utf-8"))
    assert report["run_id"] == run_a["run_id"]
    assert report["missing"] == ["run_report_snapshot"]
    assert report["categories"]
    with open(config.output_path() / "products.csv", encoding="utf-8", newline="") as handle:
        assert len(list(csv.DictReader(handle))) == 1

    # A shared file whose run_id now matches is still not a persisted snapshot:
    # the explicit missing marker remains.
    assert _run_export(SimpleNamespace(run_id=run_a["run_id"]), config) == 0
    report = json.loads(shared.read_text(encoding="utf-8"))
    assert report["run_id"] == run_a["run_id"]
    assert report["missing"] == ["run_report_snapshot"]


def test_export_ignores_a_corrupt_shared_report_for_a_legacy_run(tmp_path):
    config = make_config(tmp_path)
    run = crawl(
        config,
        {"gloves": [card(SIMPLE, "Demo Simple Product")], "sutures-surgical-products": []},
        {SIMPLE: success(SIMPLE, "pdp_simple.html")},
    )
    storage = Storage(config.db_file())
    storage.conn.execute("DELETE FROM run_reports WHERE run_id=?", (run["run_id"],))
    storage.conn.commit()
    storage.close()
    (config.output_path() / "run_report.json").write_text("{not-json", encoding="utf-8")

    assert _run_export(SimpleNamespace(run_id=run["run_id"]), config) == 0
    report = json.loads((config.output_path() / "run_report.json").read_text(encoding="utf-8"))
    assert report["run_id"] == run["run_id"]
    assert report["missing"] == ["run_report_snapshot"]


def test_get_report_rejects_a_non_object_snapshot(tmp_path):
    config = make_config(tmp_path)
    storage = Storage(config.db_file())
    try:
        storage.conn.execute(
            "INSERT INTO run_reports (run_id, report_json, updated_at) VALUES (?, ?, ?)",
            ("legacy", "[1, 2]", "2026-11-28T00:00:00+00:00"),
        )
        storage.conn.commit()
        assert storage.get_report("legacy") is None
    finally:
        storage.close()
