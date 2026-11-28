"""Documentation consistency gate (FR-30 / FR-34 / AC-20 / AC-24).

The gate compares the docs against the actual release evidence instead of
hard-coding a count: the only skipped test in the default offline run is the
live-LLM test, so ``passed + skipped`` must equal pytest's collected total and
``skipped`` must equal the collected live-LLM tests.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from safco_agent.export import indexable_files

ROOT = Path(__file__).resolve().parents[1]
DOCS = ("README.md", "PRD.md", "ADR.md", "plan.md", "runs/README.md")
CURRENT_RUN_ID = "20261128T154736Z-47d3c9"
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
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if entry.get("sha256") != digest:
            violations.append(f"sha256 mismatch: {relative}")
    for relative in entries:
        if not (output_dir / relative).exists():
            violations.append(f"indexed file missing: {relative}")
    return violations


def test_output_artifacts_are_indexed_and_report_has_no_absolute_path():
    assert manifest_index_violations(ROOT / "data/output") == []
    report = json.loads((ROOT / "data/output" / "run_report.json").read_text(encoding="utf-8"))
    assert absolute_path_violations(report) == []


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
