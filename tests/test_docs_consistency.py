"""Documentation consistency gate (FR-30 / FR-34 / AC-20 / AC-24).

The gate compares the docs against the actual release evidence instead of
hard-coding a count: the only skipped test in the default offline run is the
live-LLM test, so ``passed + skipped`` must equal pytest's collected total and
``skipped`` must equal the collected live-LLM tests.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from safco_agent.export import indexable_files
from safco_agent.orchestrator import Orchestrator

ROOT = Path(__file__).resolve().parents[1]
DOCS = ("README.md", "PRD.md", "ADR.md", "plan.md", "runs/README.md")
CURRENT_RUN_ID = "20261128T193826Z-dc0c57"
STALE_RUN_IDS = ("20261128T120928Z-a03b77", "20261128T104458Z-a53fc6")
HISTORICAL_MARKERS = ("历史", "historical", "legacy", "2026-11-29 前", "before 2026-11-29")
REPRODUCE_COMMAND = "crawl --config config/crawl.yaml --reverse-scan --budget 10800"


def read_doc(name: str, root: Path = ROOT) -> str:
    return (root / name).read_text(encoding="utf-8")


def stale_run_id_violations(root: Path = ROOT) -> list[str]:
    """Lines that reference a superseded run without saying it is historical."""
    violations: list[str] = []
    for name in DOCS:
        path = root / name
        if not path.exists():
            continue
        for lineno, line in enumerate(read_doc(name, root).splitlines(), start=1):
            if any(stale in line for stale in STALE_RUN_IDS) and not any(
                marker in line for marker in HISTORICAL_MARKERS
            ):
                violations.append(f"{name}:{lineno}: {line.strip()[:120]}")
    return violations


def collect_counts() -> tuple[int, int]:
    """Return (collected total, collected live-LLM tests) from pytest itself."""
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-o", "addopts=", "--collect-only", "-q"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        pytest.fail(f"pytest --collect-only failed:\n{proc.stdout}\n{proc.stderr}")
    match = re.search(r"(\d+) tests? collected", proc.stdout)
    if not match:
        pytest.fail(f"could not parse collected count from:\n{proc.stdout[-2000:]}")
    live = sum(1 for line in proc.stdout.splitlines() if "test_llm_live.py::" in line)
    return int(match.group(1)), live


def documented_counts() -> tuple[int, int]:
    match = re.search(
        r"(\d+) passed, (\d+) skipped", read_doc("README.md")
    )
    if not match:
        pytest.fail("README.md has no '<N> passed, <M> skipped' evidence line")
    return int(match.group(1)), int(match.group(2))


@pytest.mark.skipif(
    bool(os.getenv("RUN_LLM_LIVE")), reason="counts are defined for the default offline run"
)
def test_docs_reference_current_run_and_actual_test_count():
    readme_head = "\n".join(read_doc("README.md").splitlines()[:40])
    assert CURRENT_RUN_ID in readme_head, "README head must name the current data/output run"
    assert CURRENT_RUN_ID in read_doc("runs/README.md"), "runs/README.md must name the current run"
    assert REPRODUCE_COMMAND in read_doc("README.md"), (
        "README must give the exact reproduce command for the baseline run"
    )
    assert stale_run_id_violations() == []

    collected, live = collect_counts()
    passed, skipped = documented_counts()
    assert skipped == live, f"docs claim {skipped} skipped; {live} live-LLM tests are collected"
    assert passed + skipped == collected, (
        f"docs claim {passed} passed + {skipped} skipped, but pytest collects {collected} tests"
    )


def absolute_path_violations(report: dict) -> list[str]:
    """Windows drive/UNC paths in a report. Pre-v1.12 baseline is immutable."""
    if not report.get("report_version"):
        return [] if report.get("run_id") == CURRENT_RUN_ID else ["report has no report_version"]
    blob = json.dumps(report, ensure_ascii=False)
    return ["absolute path in report"] if re.search(r"[A-Za-z]:\\\\", blob) else []


def manifest_index_violations(output_dir: Path) -> list[str]:
    index_path = output_dir / "manifest_index.json"
    if not index_path.exists():
        return ["missing manifest_index.json"]
    index = json.loads(index_path.read_text(encoding="utf-8"))
    violations: list[str] = []
    if index.get("run_id") != CURRENT_RUN_ID:
        violations.append(f"index run_id is {index.get('run_id')!r}, expected {CURRENT_RUN_ID!r}")
    entries = {entry["path"]: entry for entry in index.get("files") or []}
    # Share the exporter's traversal so the index and the gate cannot drift.
    for path in indexable_files(output_dir):
        relative = path.relative_to(output_dir).as_posix()
        entry = entries.get(relative)
        if entry is None:
            violations.append(f"unindexed artifact: {relative}")
            continue
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if entry.get("sha256") != digest:
            violations.append(f"sha256 mismatch: {relative}")
        if b"\r\n" in raw:
            violations.append(f"CRLF line endings: {relative}")
    for relative in entries:
        if not (output_dir / relative).exists():
            violations.append(f"indexed file missing: {relative}")
    return violations


def manifest_tracking_violations(output_dir: Path) -> list[str]:
    """Every indexed artifact must be tracked, or a fresh clone cannot verify it."""
    index_path = output_dir / "manifest_index.json"
    if not index_path.exists() or not (ROOT / ".git").exists():
        return []
    index = json.loads(index_path.read_text(encoding="utf-8"))
    prefix = output_dir.relative_to(ROOT).as_posix()
    indexed = {
        f"{prefix}/{entry['path']}" for entry in index.get("files") or [] if entry.get("path")
    }
    try:
        completed = subprocess.run(
            ["git", "ls-files", "--", prefix],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return ["git ls-files failed while checking manifest coverage"]
    tracked = {line.strip() for line in completed.stdout.splitlines() if line.strip()}
    return sorted(indexed - tracked)


def report_schema_violations(output_dir: Path) -> list[str]:
    """The committed report must be the current exporter's v1.12 shape.

    A run executed before v1.12 can only be shipped after its persisted report
    and category links are re-derived with the current exporter; otherwise the
    README schema and the sample disagree (the failure mode this gate prevents).
    """
    report = json.loads((output_dir / "run_report.json").read_text(encoding="utf-8"))
    violations: list[str] = []
    if report.get("report_version") != 2:
        violations.append(f"report_version is {report.get('report_version')!r}, expected 2")
    coverage = report.get("coverage") or {}
    if coverage.get("coverage_basis") != "members_found_over_sitemap_urls":
        violations.append(f"coverage_basis is {coverage.get('coverage_basis')!r}")
    if coverage.get("members_found") != 148:
        violations.append(f"coverage.members_found is {coverage.get('members_found')!r}")
    if coverage.get("scan_yield") != round(148 / 3980, 4):
        violations.append(f"coverage.scan_yield is {coverage.get('scan_yield')!r}")
    expected_members = {"gloves": 92, "sutures-surgical-products": 56}
    rows = {row.get("category_id"): row for row in coverage.get("categories") or []}
    for category_id, members in expected_members.items():
        row = rows.get(category_id) or {}
        if row.get("members_found") != members:
            violations.append(f"{category_id}.members_found is {row.get('members_found')!r}")
        if row.get("compliant_coverage") is not None:
            violations.append(f"{category_id}.compliant_coverage is not null")
    expected_null = {category_id: None for category_id in expected_members}
    if (report.get("compliance") or {}).get("compliant_coverage") != expected_null:
        violations.append("compliance.compliant_coverage is not the reverse-scan null map")
    if not report.get("variant_fields"):
        violations.append("variant_fields is missing")
    totals = report.get("totals") or {}
    if totals.get("products") != 148:
        violations.append(f"totals.products is {totals.get('products')!r}")
    if totals.get("variants") != 810:
        violations.append(f"totals.variants is {totals.get('variants')!r}")
    if (coverage.get("totals") or {}).get("members_found") != 148:
        violations.append("coverage.totals.members_found is not 148")
    recommendations = report.get("recommendations") or {}
    expected_recommendations = {
        "products_total": 148,
        "product_attempt_coverage": 0.027,
        "relations_missing_title": 15,
    }
    for key, value in expected_recommendations.items():
        if recommendations.get(key) != value:
            violations.append(f"recommendations.{key} is {recommendations.get(key)!r}")
    if recommendations.get("field_states") != {
        "found": 4,
        "not_present": 0,
        "failed": 0,
        "not_attempted": 144,
    }:
        violations.append("recommendations.field_states is not the committed count map")
    for category_id in expected_members:
        row = rows.get(category_id) or {}
        if row.get("published_total") is not None:
            violations.append(f"{category_id}.published_total is not null")
        if row.get("gap_reason") != "sitemap_scan_published_total_unknown":
            violations.append(f"{category_id}.gap_reason is {row.get('gap_reason')!r}")
    data_quality = report.get("data_quality") or {}
    if data_quality.get("category_path_unresolved") != 0:
        violations.append(
            f"data_quality.category_path_unresolved is {data_quality.get('category_path_unresolved')!r}"
        )
    return violations


def category_csv_violations(output_dir: Path) -> list[str]:
    path = output_dir / "product_categories.csv"
    if not path.exists():
        return ["missing product_categories.csv"]
    with open(path, encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    violations: list[str] = []
    if not rows:
        return ["product_categories.csv has no data rows"]
    expected_columns = {
        "product_id",
        "category_id",
        "category_name",
        "category_url",
        "category_path",
        "page",
        "position",
        "source",
    }
    missing = expected_columns - set(rows[0].keys())
    if missing:
        violations.append(f"product_categories.csv missing columns: {sorted(missing)}")
    if any(not row.get("category_path") for row in rows):
        violations.append("product_categories.csv has empty category_path values")
    if {row.get("source") for row in rows} != {"sitemap_scan"}:
        violations.append("product_categories.csv source is not uniformly sitemap_scan")
    counts: dict[str, int] = {}
    products_path = output_dir / "products.csv"
    with open(products_path, encoding="utf-8", newline="") as handle:
        products = {row["product_id"]: row for row in csv.DictReader(handle)}
    for row in rows:
        counts[row["category_id"]] = counts.get(row["category_id"], 0) + 1
        product = products.get(row["product_id"])
        if product is None:
            violations.append(f"category row references unknown product {row['product_id']!r}")
            continue
        target = SimpleNamespace(name=row["category_name"])
        expected_path = Orchestrator._target_path(
            Orchestrator, product["category_path"], target
        )
        if row["category_path"] != expected_path:
            violations.append(
                f"category_path mismatch for {row['product_id']!r}: "
                f"{row['category_path']!r} != {expected_path!r}"
            )
    if counts != {"gloves": 92, "sutures-surgical-products": 56}:
        violations.append(f"product_categories.csv category counts are {counts!r}")
    return violations


def docs_reverse_scan_violations() -> list[str]:
    readme = read_doc("README.md")
    marker = "Full-category reverse-scan run"
    violations: list[str] = []
    if marker not in readme:
        violations.append("README.md lost the reverse-scan headline")
    else:
        block = readme[readme.index(marker) : readme.index(marker) + 1600]
        if "compliant_coverage = null" not in block and "compliant_coverage=null" not in block:
            violations.append("README reverse-scan block must state compliant_coverage = null")
        if "scan_yield" not in block:
            violations.append("README reverse-scan block must state scan_yield")
        for stale in (
            "remaining 85",
            "the exact published totals",
            "compliant_coverage = 1.0",
        ):
            if stale in block:
                violations.append(f"README reverse-scan block contains stale phrase {stale!r}")
        if "fresh v1.12 run" not in block or "not a re-export" not in block:
            violations.append("README reverse-scan block must identify the fresh v1.12 run")
    if "remaining 144" not in readme:
        violations.append("README limitations must state the remaining 144 products")
    if "local-only" not in read_doc("runs/README.md"):
        violations.append("runs/README.md must mark the baseline JSONL log as local-only")
    return violations


def test_published_evidence_is_indexed_and_matches_current_exporter():
    # These values are intentionally frozen to the committed run dc0c57 evidence;
    # update them together with data/output and manifest_index.json.
    assert manifest_index_violations(ROOT / "data/output") == []
    assert manifest_tracking_violations(ROOT / "data/output") == []
    report = json.loads((ROOT / "data/output" / "run_report.json").read_text(encoding="utf-8"))
    assert absolute_path_violations(report) == []
    assert report_schema_violations(ROOT / "data/output") == []
    assert category_csv_violations(ROOT / "data/output") == []
    assert docs_reverse_scan_violations() == []


def test_docs_consistency_gate_fails_on_stale_run_id(tmp_path):
    stale = "current data/output run 20261128T120928Z-a03b77\n"
    (tmp_path / "README.md").write_text(stale, encoding="utf-8")
    violations = stale_run_id_violations(tmp_path)
    assert violations and violations[0].startswith("README.md:1:")

    (tmp_path / "README.md").write_text(
        "历史运行（2026-11-29 前）20261128T120928Z-a03b77\n", encoding="utf-8"
    )
    assert stale_run_id_violations(tmp_path) == []

    assert absolute_path_violations(
        {"run_id": "x", "report_version": 2, "logging": {"file": r"C:\Users\a\log"}}
    ) == ["absolute path in report"]
