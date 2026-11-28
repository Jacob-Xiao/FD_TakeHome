"""CSV / JSON export (FR-11, ADR-0006).

Exports are generated from the per-run snapshot so later runs cannot rewrite a
finished run's sample. Text cells are prefixed when they could be interpreted as
spreadsheet formulas; the database keeps the unprefixed value.
"""

from __future__ import annotations

import csv
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from .config import CrawlConfig
from .storage import Storage
from .util import iso

OUTPUT_INDEX_NAME = "manifest_index.json"
ARCHIVE_DIR_NAME = "archive"
# Artifacts every run export writes for the run named in the index. Anything
# else (legacy logs, discovery-only plans) keeps an unknown run attribution.
CURRENT_RUN_ARTIFACTS = {
    "products.csv",
    "variants.csv",
    "product_categories.csv",
    "run_report.json",
    "site_plan.json",
}


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _manifest_run_id(name: str) -> str | None:
    """``manifest_<run_id>_<checkpoint>.json`` -> ``run_id``."""
    if not (name.startswith("manifest_") and name.endswith(".json")):
        return None
    parts = name[len("manifest_") : -len(".json")].split("_")
    return parts[0] if len(parts) >= 2 and parts[0] else None


def _artifact_type(name: str) -> str:
    if name == "run_report.json":
        return "report"
    if name.startswith("site_plan"):
        return "site_plan"
    if name.endswith(".csv"):
        return "csv"
    if _manifest_run_id(name):
        return "manifest"
    if name.endswith(".log"):
        return "log"
    return "other"


def _item_count(path: Path, artifact_type: str) -> int | None:
    try:
        if artifact_type == "manifest":
            return len(json.loads(path.read_text(encoding="utf-8")).get("items") or [])
        if artifact_type == "report":
            totals = json.loads(path.read_text(encoding="utf-8")).get("totals") or {}
            return totals.get("products")
        if artifact_type == "csv":
            with open(path, encoding="utf-8", newline="") as handle:
                return max(0, sum(1 for _ in handle) - 1)
    except (OSError, ValueError):
        return None
    return None


def indexable_files(output_dir: Path):
    """Artifacts covered by the index (shared with the docs consistency gate)."""
    output_dir = Path(output_dir)
    for path in sorted(output_dir.rglob("*")):
        if not path.is_file() or path.name == OUTPUT_INDEX_NAME:
            continue
        if "__pycache__" in path.parts or path.name.endswith(".tmp"):
            continue
        yield path


def current_manifest_present(output_dir: Path, run_id: str) -> bool:
    return any(
        _manifest_run_id(path.name) == run_id for path in output_dir.glob("manifest_*.json")
    )


def archive_stale_manifests(output_dir: Path, run_id: str) -> list[Path]:
    """Move manifests from superseded runs into ``output/archive/`` (ADR-0025 §5)."""
    output_dir = Path(output_dir)
    moved: list[Path] = []
    for path in sorted(output_dir.glob("manifest_*.json")):
        stale_run = _manifest_run_id(path.name)
        if stale_run in (None, run_id):
            continue
        archive = output_dir / ARCHIVE_DIR_NAME
        archive.mkdir(parents=True, exist_ok=True)
        target = archive / path.name
        if target.exists():
            target.unlink()
        path.replace(target)
        moved.append(target)
    return moved


def write_manifest_index(output_dir: Path, run_id: str, now: datetime | None = None) -> Path:
    """Index every artifact in ``output_dir`` with run id, hash and item count."""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    generated_at = iso(now or datetime.now(timezone.utc))
    # Only a run that owns a manifest in this directory may relocate stale ones:
    # re-exporting an older run must never move another run's artifacts.
    if current_manifest_present(output_dir, run_id):
        archive_stale_manifests(output_dir, run_id)
    files: list[dict] = []
    for path in indexable_files(output_dir):
        relative = path.relative_to(output_dir).as_posix()
        file_run_id = _manifest_run_id(path.name)
        if file_run_id is None and relative in CURRENT_RUN_ARTIFACTS:
            file_run_id = run_id
        artifact_type = _artifact_type(path.name)
        stat = path.stat()
        files.append(
            {
                "path": relative,
                "run_id": file_run_id,
                "type": artifact_type,
                "sha256": _sha256(path),
                "bytes": stat.st_size,
                "item_count": _item_count(path, artifact_type),
                "generated_at": iso(datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)),
            }
        )
    index = {
        "index_version": 1,
        "run_id": run_id,
        "generated_at": generated_at,
        "files": files,
    }
    target = output_dir / OUTPUT_INDEX_NAME
    target.write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
    return target


def _safe_cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, dict)):
        value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    text = str(value)
    if text.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + text
    return text


def _write_csv(path: Path, header: list[str], rows: list[list]) -> None:
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(header)
        for row in rows:
            writer.writerow([_safe_cell(cell) for cell in row])


def export_run(storage: Storage, run_id: str, config: CrawlConfig, report: dict) -> dict[str, Path]:
    output_dir = config.output_path()
    output_dir.mkdir(parents=True, exist_ok=True)
    snapshots = storage.export_snapshot(run_id)

    product_rows = []
    variant_rows = []
    category_rows = []
    for snapshot in snapshots:
        data = snapshot["data"]
        product_rows.append(
            [
                data.get("product_id"),
                data.get("canonical_url"),
                data.get("source_url"),
                data.get("name"),
                data.get("brand"),
                data.get("group_sku"),
                data.get("category_path"),
                data.get("description"),
                data.get("price_min"),
                data.get("price_max"),
                data.get("currency"),
                data.get("price_source"),
                data.get("pack_size"),
                data.get("availability"),
                data.get("specs") or [],
                data.get("images") or [],
                data.get("alternatives") or [],
                data.get("recommendation_status"),
                data.get("fields") or {},
                data.get("sources") or {},
                data.get("scraped_at"),
            ]
        )
        for variant in snapshot["variants"]:
            variant_rows.append(
                [
                    data.get("product_id"),
                    variant.get("variant_sku"),
                    variant.get("name"),
                    variant.get("price"),
                    variant.get("currency"),
                    variant.get("availability"),
                    variant.get("pack_size"),
                    variant.get("image_url"),
                    variant.get("attributes") or {},
                    variant.get("source"),
                ]
            )
        for category in snapshot["categories"]:
            category_rows.append(
                [
                    data.get("product_id"),
                    category.get("category_id"),
                    category.get("name"),
                    category.get("url"),
                    category.get("path"),
                    category.get("page"),
                    category.get("position"),
                    category.get("source") or "listing",
                ]
            )

    paths = {
        "products_csv": output_dir / "products.csv",
        "variants_csv": output_dir / "variants.csv",
        "product_categories_csv": output_dir / "product_categories.csv",
        "run_report_json": output_dir / "run_report.json",
        "site_plan_json": output_dir / "site_plan.json",
    }
    _write_csv(
        paths["products_csv"],
        [
            "product_id", "canonical_url", "source_url", "name", "brand", "group_sku",
            "category_path", "description", "price_min", "price_max", "currency",
            "price_source", "pack_size", "availability", "specs_json", "images_json",
            "alternatives_json", "recommendation_status", "field_states_json",
            "sources_json", "scraped_at",
        ],
        product_rows,
    )
    _write_csv(
        paths["variants_csv"],
        [
            "product_id", "variant_sku", "variant_name", "price", "currency",
            "availability", "pack_size", "image_url", "attributes_json", "source",
        ],
        variant_rows,
    )
    _write_csv(
        paths["product_categories_csv"],
        [
            "product_id", "category_id", "category_name", "category_url",
            "category_path", "page", "position", "source",
        ],
        category_rows,
    )
    paths["run_report_json"].write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n"
    )
    paths["site_plan_json"].write_text(
        json.dumps(report.get("full_site_plan", {}), ensure_ascii=False, indent=2),
        encoding="utf-8",
        newline="\n",
    )
    paths["manifest_index_json"] = write_manifest_index(output_dir, run_id)
    return paths
