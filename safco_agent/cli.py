"""CLI: crawl / resume / export / plan (FR-18)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .config import CrawlConfig, load_config
from .export import export_run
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
    return config


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="safco-agent", description="Safco catalog agent prototype")
    sub = parser.add_subparsers(dest="command", required=True)

    crawl = sub.add_parser("crawl", help="run discovery, listing and detail extraction")
    crawl.add_argument("--config", default="config/crawl.yaml")
    crawl.add_argument("--max-pages", type=int)
    crawl.add_argument("--max-items", type=int)
    crawl.add_argument("--budget", type=float)
    crawl.add_argument("--strategy", choices=["auto", "playwright", "api"])
    crawl.add_argument("--no-enrichment", action="store_true")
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

    return parser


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
        storage = Storage(config.db_file())
        row = storage.get_run(args.run_id)
        if not row:
            print(f"run not found: {args.run_id}", file=sys.stderr)
            return 2
        run_config = _config_from_run(row, config.project_root)
        report_path = run_config.output_path() / "run_report.json"
        if report_path.exists():
            report = json.loads(report_path.read_text(encoding="utf-8"))
        else:
            report = {
                "run_id": args.run_id,
                "status": row["status"],
                "categories": storage.list_run_categories(args.run_id),
            }
        paths = export_run(storage, args.run_id, run_config, report)
        _print({key: str(value) for key, value in paths.items()})
        storage.close()
        return 0

    if args.command == "plan":
        orchestrator = Orchestrator(config)
        result = orchestrator.plan_only()
        _print({"run_id": result["run_id"], "site_plan": result["site_plan"], "plan": result["plan"]})
        return 0

    parser.error("unknown command")
    return 2
