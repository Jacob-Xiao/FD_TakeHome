"""CSV / JSON export (FR-11, ADR-0006).

Exports are generated from the per-run snapshot so later runs cannot rewrite a
finished run's sample. Text cells are prefixed when they could be interpreted as
spreadsheet formulas; the database keeps the unprefixed value.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

from .config import CrawlConfig
from .storage import Storage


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
            "category_path", "page", "position",
        ],
        category_rows,
    )
    paths["run_report_json"].write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    paths["site_plan_json"].write_text(
        json.dumps(report.get("full_site_plan", {}), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return paths
