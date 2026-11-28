from __future__ import annotations

import csv
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

from safco_agent.config import LlmProviderSettings, LlmSettings
from safco_agent.export import export_run
from safco_agent.llm import PackLlmClient, build_pack_candidates
from safco_agent.models import CategoryRef, ProductData, VariantData
from safco_agent.storage import Storage
from safco_agent.util import Clock

from tests.conftest import make_config

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_LLM_LIVE") != "1",
    reason="set RUN_LLM_LIVE=1 with real provider credentials to run live LLM checks",
)

REPO = Path(__file__).resolve().parent.parent
ANNOTATIONS = REPO / "tests/fixtures/pack_annotations.json"


def _baseline_dir() -> Path:
    preferred = REPO / "runs/p5_rules/output"
    return preferred if (preferred / "products.csv").exists() else REPO / "data/output"


def _live_config(tmp_path, monkeypatch):
    gateway = os.environ.get("P5_LLM_GATEWAY") == "1"
    if gateway:
        key = os.environ.get("AX_TRUST_API_KEY")
        if not key:
            pytest.skip("AX_TRUST_API_KEY is not set")
        providers = [
            LlmProviderSettings(
                name="openai",
                base_url="https://defai-01.ax-trust.com/v1",
                model=os.environ.get("P5_OPENAI_MODEL", "openai/gpt-oss-120b"),
                api_key_env="AX_TRUST_API_KEY",
                max_tokens_param="max_tokens",
                extra_body={"thinking": {"type": "disabled"}},
            ),
            LlmProviderSettings(
                name="deepseek",
                base_url="https://defai-01.ax-trust.com/v1",
                model=os.environ.get("P5_DEEPSEEK_MODEL", "deepseek-flash"),
                api_key_env="AX_TRUST_API_KEY",
                max_tokens_param="max_tokens",
                extra_body={"thinking": {"type": "disabled"}},
            ),
        ]
        allow_custom = True
        max_output = int(os.environ.get("P5_MAX_OUTPUT_TOKENS", "800"))
    else:
        if not (os.environ.get("OPENAI_API_KEY") or os.environ.get("DEEPSEEK_API_KEY")):
            pytest.skip("OPENAI_API_KEY and DEEPSEEK_API_KEY are not set")
        providers = [
            LlmProviderSettings(
                name="openai",
                base_url="https://api.openai.com/v1",
                model=os.environ.get("P5_OPENAI_MODEL", "gpt-4.1-mini"),
                api_key_env="OPENAI_API_KEY",
                max_tokens_param="max_completion_tokens",
            ),
            LlmProviderSettings(
                name="deepseek",
                base_url="https://api.deepseek.com",
                model=os.environ.get("P5_DEEPSEEK_MODEL", "deepseek-flash"),
                api_key_env="DEEPSEEK_API_KEY",
                max_tokens_param="max_tokens",
                extra_body={"thinking": {"type": "disabled"}},
            ),
        ]
        allow_custom = False
        max_output = int(os.environ.get("P5_MAX_OUTPUT_TOKENS", "200"))
    config = make_config(tmp_path)
    config.llm = LlmSettings(
        enabled=True,
        providers=providers,
        max_calls_per_run=20,
        max_total_seconds=60,
        timeout_seconds=30,
        max_output_tokens=max_output,
        max_prompt_chars=2500,
        max_candidates=8,
        max_degradation_level=0,
        allow_custom_base_url=allow_custom,
    )
    return config


def _products() -> tuple[dict[str, dict], dict[str, list[dict]]]:
    root = _baseline_dir()
    products = {
        row["canonical_url"]: row
        for row in csv.DictReader((root / "products.csv").open(encoding="utf-8"))
    }
    variants: dict[str, list[dict]] = {}
    for row in csv.DictReader((root / "variants.csv").open(encoding="utf-8")):
        variants.setdefault(row["product_id"], []).append(row)
    return products, variants


def test_live_pack_fallback_writes_sqlite_and_csv(tmp_path, monkeypatch):
    annotations = json.loads(ANNOTATIONS.read_text(encoding="utf-8"))
    products, variants = _products()
    config = _live_config(tmp_path, monkeypatch)
    clock = Clock()
    storage = Storage(config.db_file())
    storage.create_run("p5-live", config.snapshot(), clock.now(), clock.now(), 3600, "test")
    client = PackLlmClient(config, clock, storage, "p5-live")
    category = CategoryRef(
        category_id="gloves",
        url="https://www.safcodental.com/catalog/gloves",
        name="Dental Exam Gloves",
    )
    storage.upsert_category(category, clock.now())
    committed = 0
    try:
        for case in annotations["cases"]:
            if case["kind"] != "positive":
                continue
            row = products[case["url"]]
            variant_rows = variants.get(row["product_id"], [])
            product = ProductData(
                product_id=row["product_id"],
                canonical_url=row["canonical_url"],
                source_url=row["source_url"],
                name=row["name"],
                description=row["description"] or None,
                variants=[
                    VariantData(
                        variant_sku=variant["variant_sku"],
                        name=variant["variant_name"] or None,
                        pack_size=None,
                    )
                    for variant in variant_rows
                ],
                scraped_at=datetime.now(timezone.utc),
            )
            candidates, _ = build_pack_candidates(product)
            assert candidates, f"expected candidates for {case['url']}"
            result = client.fill(product, item={"item_id": f"live-{row['product_id']}", "url": row["canonical_url"]})
            assert result.status == "adopted", (case["url"], result)
            assert product.pack_size == case["expected_product"]
            for variant in product.variants:
                assert variant.pack_size == case["expected_variants"][variant.variant_sku]
            storage.commit_product(
                "p5-live",
                f"live-{row['product_id']}",
                product,
                category,
                None,
                None,
            )
            committed += 1
    finally:
        client.close()

    assert committed >= 1
    report = {
        "run_id": "p5-live",
        "status": "completed",
        "categories": [],
        "totals": {"products": committed, "variants": sum(len(v) for v in variants.values())},
        "fields": [],
        "llm": storage.llm_stats("p5-live"),
    }
    paths = export_run(storage, "p5-live", config, report)
    with open(paths["products_csv"], encoding="utf-8", newline="") as handle:
        exported_products = list(csv.DictReader(handle))
    with open(paths["variants_csv"], encoding="utf-8", newline="") as handle:
        exported_variants = list(csv.DictReader(handle))
    for case in annotations["cases"]:
        if case["kind"] != "positive":
            continue
        row = next(item for item in exported_products if item["canonical_url"] == case["url"])
        assert row["pack_size"] == case["expected_product"]
        variant_rows = [item for item in exported_variants if item["product_id"] == row["product_id"]]
        assert variant_rows
        assert {item["pack_size"] for item in variant_rows} == {"50 pairs/box"}
    for case in annotations["cases"]:
        if case["kind"] in {"negative", "control"}:
            row = products[case["url"]]
            product = ProductData(
                product_id=row["product_id"],
                canonical_url=row["canonical_url"],
                source_url=row["source_url"],
                name=row["name"],
                description=row["description"] or None,
                pack_size=row.get("pack_size") or None,
                variants=[
                    VariantData(
                        variant_sku=variant["variant_sku"],
                        name=variant["variant_name"] or None,
                        pack_size=variant.get("pack_size") or None,
                    )
                    for variant in variants.get(row["product_id"], [])
                ],
                scraped_at=datetime.now(timezone.utc),
            )
            assert build_pack_candidates(product)[0] == [], case["url"]
    storage.close()
