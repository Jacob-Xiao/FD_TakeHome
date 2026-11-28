"""CLI: crawl / resume / export / plan (FR-18)."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from .config import CrawlConfig, load_config
from .export import export_run
from .llm import llm_check
from .logschema import OUTCOMES, PHASES
from .orchestrator import Orchestrator
from .storage import Storage


def _config_from_run(row: dict, project_root: str) -> CrawlConfig:
    snapshot = json.loads(row["config_json"])
    snapshot["project_root"] = project_root
    return CrawlConfig.model_validate(snapshot)


def _print(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _apply_overrides(config: CrawlConfig, args) -> CrawlConfig:
    run_update = {}
    if getattr(args, "max_pages", None) is not None:
        run_update["max_pages_per_category"] = args.max_pages
    if getattr(args, "max_items", None) is not None:
        run_update["max_items_per_category"] = args.max_items
    if getattr(args, "budget", None) is not None:
        run_update["run_budget_seconds"] = args.budget
    if getattr(args, "db", None):
        run_update["db_path"] = args.db
    if getattr(args, "output", None):
        run_update["output_dir"] = args.output
    if run_update:
        config.run = config.run.model_copy(update=run_update)
    if getattr(args, "strategy", None):
        config.strategy = args.strategy
    if getattr(args, "no_enrichment", False):
        config.enrichment = config.enrichment.model_copy(update={"enabled": False})
    if getattr(args, "enrich_all", False):
        config.enrichment = config.enrichment.model_copy(update={"mode": "full"})
    if getattr(args, "reverse_scan", False):
        config.reverse_scan = config.reverse_scan.model_copy(update={"enabled": True})
    if getattr(args, "llm", False):
        config.llm = config.llm.model_copy(update={"enabled": True})
    return config


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="safco-agent", description="Safco catalog agent prototype")
    sub = parser.add_subparsers(dest="command", required=True)

    crawl = sub.add_parser("crawl", help="run discovery, listing and detail extraction")
    crawl.add_argument("--config", default="config/crawl.yaml")
    crawl.add_argument(
        "--max-pages",
        type=int,
        help="max first-page listing slots per target category (parent counts as 1; default: config)",
    )
    crawl.add_argument("--max-items", type=int)
    crawl.add_argument("--budget", type=float)
    crawl.add_argument("--strategy", choices=["auto", "playwright", "server"])
    crawl.add_argument("--no-enrichment", action="store_true")
    crawl.add_argument(
        "--enrich-all",
        action="store_true",
        help="attempt browser enrichment for every compliant unique PDP (formal delivery run)",
    )
    crawl.add_argument(
        "--reverse-scan",
        action="store_true",
        help="attribute products to categories via products.xml + PDP category reverse scan (full category coverage, no pagination)",
    )
    crawl.add_argument("--llm", action="store_true", help="enable the optional LLM packaging fallback")
    crawl.add_argument("--db")
    crawl.add_argument("--output")

    resume = sub.add_parser("resume", help="continue an interrupted run")
    resume.add_argument("--run-id", required=True)
    resume.add_argument("--config", default="config/crawl.yaml")
    resume.add_argument("--no-enrichment", action="store_true")

    export = sub.add_parser("export", help="re-export a finished run")
    export.add_argument("--run-id", required=True)
    export.add_argument("--config", default="config/crawl.yaml")

    plan = sub.add_parser("plan", help="discover the full site and write a task plan")
    plan.add_argument("--config", default="config/crawl.yaml")

    logs = sub.add_parser("logs", help="query authoritative request_attempts as JSONL")
    logs.add_argument("--run-id", required=True)
    logs.add_argument("--config", default="config/crawl.yaml")
    logs.add_argument("--db")
    logs.add_argument("--phase", choices=sorted(PHASES))
    logs.add_argument("--outcome", choices=sorted(OUTCOMES))
    logs.add_argument("--limit", type=int, default=1000, help="0 means no limit")

    report = sub.add_parser("report", help="read-only run summary from SQLite")
    report.add_argument("--run-id", required=True)
    report.add_argument("--config", default="config/crawl.yaml")
    report.add_argument("--db")

    llm_check_parser = sub.add_parser(
        "llm-check", help="check an LLM provider with a minimal packaging prompt"
    )
    llm_check_parser.add_argument("--config", default="config/crawl.yaml")
    llm_check_parser.add_argument("--fixture", default=None)

    return parser


def _open_readonly(path: Path) -> sqlite3.Connection:
    uri = f"file:{path.as_posix()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def _table_columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}


def _run_exists(connection: sqlite3.Connection, run_id: str) -> bool:
    return connection.execute("SELECT 1 FROM runs WHERE run_id=?", (run_id,)).fetchone() is not None


def _run_logs(args, config: CrawlConfig) -> int:
    db_path = Path(args.db) if args.db else config.db_file()
    if not db_path.exists():
        print(f"database not found: {db_path}", file=sys.stderr)
        return 2
    connection = _open_readonly(db_path)
    try:
        if not _run_exists(connection, args.run_id):
            print(f"run not found: {args.run_id}", file=sys.stderr)
            return 2
        columns = _table_columns(connection, "request_attempts")
        duration = "duration_ms" if "duration_ms" in columns else "NULL AS duration_ms"
        query = (
            "SELECT id, run_id, item_id, category_id, phase, url_scrubbed, attempt, "
            f"status_code, outcome, reason, delay_ms, {duration}, created_at "
            "FROM request_attempts WHERE run_id=?"
        )
        params: list = [args.run_id]
        if args.phase:
            query += " AND phase=?"
            params.append(args.phase)
        if args.outcome:
            query += " AND outcome=?"
            params.append(args.outcome)
        query += " ORDER BY id"
        if args.limit and args.limit > 0:
            query += " LIMIT ?"
            params.append(args.limit)
        for row in connection.execute(query, tuple(params)):
            print(json.dumps(dict(row), ensure_ascii=False, separators=(",", ":")))
        return 0
    finally:
        connection.close()


def _run_report(args, config: CrawlConfig) -> int:
    db_path = Path(args.db) if args.db else config.db_file()
    if not db_path.exists():
        print(f"database not found: {db_path}", file=sys.stderr)
        return 2
    connection = _open_readonly(db_path)
    try:
        row = connection.execute("SELECT * FROM runs WHERE run_id=?", (args.run_id,)).fetchone()
        if not row:
            print(f"run not found: {args.run_id}", file=sys.stderr)
            return 2
        categories = []
        for item in connection.execute(
            "SELECT category_id, name, status, reasons_json, pages_visited, published_total, "
            "cards_raw, cards_valid, cards_promo, duplicate_refs, details_ok, details_failed "
            "FROM run_categories WHERE run_id=? ORDER BY name",
            (args.run_id,),
        ).fetchall():
            entry = dict(item)
            entry["reasons"] = json.loads(entry.pop("reasons_json") or "[]")
            categories.append(entry)
        item_counts = {
            item["status"]: item["n"]
            for item in connection.execute(
                "SELECT status, COUNT(*) n FROM run_items WHERE run_id=? GROUP BY status",
                (args.run_id,),
            ).fetchall()
        }
        columns = _table_columns(connection, "request_attempts")
        duration = "duration_ms" if "duration_ms" in columns else "NULL"
        attempt_rows = connection.execute(
            "SELECT phase, outcome, COUNT(*) n, "
            f"MIN({duration}) min_ms, MAX({duration}) max_ms "
            "FROM request_attempts WHERE run_id=? GROUP BY phase, outcome",
            (args.run_id,),
        ).fetchall()
        by_phase: dict[str, int] = {}
        by_outcome: dict[str, int] = {}
        for attempt in attempt_rows:
            by_phase[attempt["phase"]] = by_phase.get(attempt["phase"], 0) + attempt["n"]
            by_outcome[attempt["outcome"]] = by_outcome.get(attempt["outcome"], 0) + attempt["n"]
        total_rows = sum(by_outcome.values())
        events = {
            item["kind"]: item["n"]
            for item in connection.execute(
                "SELECT kind, COUNT(*) n FROM run_events WHERE run_id=? GROUP BY kind",
                (args.run_id,),
            ).fetchall()
        }
        manifest = connection.execute(
            "SELECT path, sha256, item_count, generated_at FROM run_manifests WHERE run_id=?",
            (args.run_id,),
        ).fetchone()
        truncated_row = connection.execute(
            "SELECT value FROM checkpoint_meta WHERE run_id=? AND key=?",
            (args.run_id, "attempts_truncated"),
        ).fetchone()
        truncated = bool(truncated_row and truncated_row["value"] not in ("false", "0", "null"))
        summary = {
            "run_id": row["run_id"],
            "status": row["status"],
            "strategy": row["strategy"],
            "started_at": row["started_at"],
            "updated_at": row["updated_at"],
            "degradation_level": row["degradation_level"],
            "categories": categories,
            "totals": {"items_by_status": item_counts, "items": sum(item_counts.values())},
            "http": {
                "source": "request_attempts",
                "rows": total_rows,
                "attempts": sum(count for outcome, count in by_outcome.items() if outcome != "backoff"),
                "retries": by_outcome.get("retry", 0),
                "outcomes": by_outcome,
                "phases": by_phase,
            },
            "logging": {
                "request_attempts": total_rows,
                "run_events": sum(events.values()),
                "by_kind": events,
                "truncated": truncated,
                "authority": "sqlite:request_attempts+run_events",
            },
            "manifest": dict(manifest) if manifest else None,
        }
        _print(summary)
        return 0
    finally:
        connection.close()


def _run_export(args, config: CrawlConfig) -> int:
    """Re-export a run from its own persisted snapshot (FR-11 / AC-04).

    The shared ``output/run_report.json`` belongs to whichever run wrote it
    last and must never be adopted for a different ``run_id``. New runs persist
    their report in ``run_reports``; legacy runs may reuse the shared file only
    when its embedded ``run_id`` matches, otherwise a recoverable-facts report
    is exported with the missing snapshot called out explicitly.
    """
    storage = Storage(config.db_file())
    try:
        row = storage.get_run(args.run_id)
        if not row:
            print(f"run not found: {args.run_id}", file=sys.stderr)
            return 2
        run_config = _config_from_run(row, config.project_root)
        report = storage.get_report(args.run_id)
        if report is None:
            # No persisted snapshot: the shared file is recoverable evidence at
            # best, even when its run_id matches, so the missing snapshot is
            # always marked explicitly (AC-04).
            report_path = run_config.output_path() / "run_report.json"
            candidate = None
            if report_path.exists():
                try:
                    candidate = json.loads(report_path.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    candidate = None
            if isinstance(candidate, dict) and candidate.get("run_id") == args.run_id:
                report = dict(candidate)
            else:
                report = {
                    "run_id": args.run_id,
                    "status": row["status"],
                    "categories": storage.list_run_categories(args.run_id),
                }
            report["missing"] = sorted(
                set(report.get("missing") or []) | {"run_report_snapshot"}
            )
        report = dict(report)
        report["run_id"] = args.run_id
        paths = export_run(storage, args.run_id, run_config, report)
        _print({key: str(value) for key, value in paths.items()})
        return 0
    finally:
        storage.close()


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    config_path = Path(args.config)
    if not config_path.exists():
        parser.error(f"config not found: {config_path}")
    config = load_config(config_path)

    if args.command == "crawl":
        config = _apply_overrides(config, args)
        orchestrator = Orchestrator(config)
        result = orchestrator.crawl()
        report = result["report"]
        _print(
            {
                "run_id": result["run_id"],
                "status": result["status"],
                "products": report["totals"]["products"],
                "variants": report["totals"]["variants"],
                "categories": [
                    {"name": c["name"], "status": c["status"], "reasons": c["reasons"]}
                    for c in report["categories"]
                ],
                "outputs": report.get("outputs", {}),
            }
        )
        return 0

    if args.command == "resume":
        config = _apply_overrides(config, args)
        orchestrator = Orchestrator(config)
        result = orchestrator.resume(args.run_id)
        report = result["report"]
        _print(
            {
                "run_id": result["run_id"],
                "status": result["status"],
                "products": report["totals"]["products"],
                "variants": report["totals"]["variants"],
                "categories": [
                    {"name": c["name"], "status": c["status"], "reasons": c["reasons"]}
                    for c in report["categories"]
                ],
                "outputs": report.get("outputs", {}),
            }
        )
        return 0

    if args.command == "export":
        return _run_export(args, config)

    if args.command == "plan":
        orchestrator = Orchestrator(config)
        result = orchestrator.plan_only()
        _print({"run_id": result["run_id"], "site_plan": result["site_plan"], "plan": result["plan"]})
        return 0

    if args.command == "logs":
        return _run_logs(args, config)

    if args.command == "report":
        return _run_report(args, config)

    if args.command == "llm-check":
        code, response = llm_check(config, args.fixture)
        _print(response)
        return code

    parser.error("unknown command")
    return 2
