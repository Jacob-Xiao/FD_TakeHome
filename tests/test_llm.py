from __future__ import annotations

import csv
import json
from datetime import datetime, timezone
from pathlib import Path

import httpx

from safco_agent.config import LlmProviderSettings, LlmSettings
from safco_agent.export import export_run
from safco_agent.llm import (
    LlmVerdict,
    PackLlmClient,
    _apply_selections,
    build_pack_candidates,
    llm_check,
)
from safco_agent.models import FetchResult, ProductData, VariantData
from safco_agent.orchestrator import Orchestrator
from safco_agent.storage import Storage
from safco_agent.util import FakeClock, parse_pack_size

from tests.conftest import FakeNavigator, StubFetcher, card, make_config, read_fixture

GLOVES = "https://www.safcodental.com/catalog/gloves"
SUTURES = "https://www.safcodental.com/catalog/sutures-surgical-products"
GLOVE_PRODUCT = "https://www.safcodental.com/product/demo-surgical-gloves"
SIMPLE_PRODUCT = "https://www.safcodental.com/product/demo-simple"


def provider(name: str, model: str, env: str, param: str = "max_tokens") -> LlmProviderSettings:
    base = "https://api.openai.com/v1" if name == "openai" else "https://api.deepseek.com"
    return LlmProviderSettings(
        name=name,
        base_url=base,
        model=model,
        api_key_env=env,
        max_tokens_param=param,
    )


def llm_settings(*providers: LlmProviderSettings, **overrides) -> LlmSettings:
    values = {
        "enabled": True,
        "providers": list(providers),
        "max_calls_per_run": 20,
        "max_total_seconds": 60,
        "timeout_seconds": 2,
        "max_output_tokens": 200,
        "max_prompt_chars": 2500,
        "max_candidates": 8,
        "max_degradation_level": 0,
        "allow_custom_base_url": False,
    }
    values.update(overrides)
    return LlmSettings(**values)


def product(description: str = "Sterile. 50 pairs (100 gloves) per box. 4 boxes in a case.") -> ProductData:
    return ProductData(
        product_id="p1",
        canonical_url=GLOVE_PRODUCT,
        source_url=GLOVE_PRODUCT,
        name="Demo Surgical Gloves",
        description=description,
        variants=[
            VariantData(variant_sku="S1", name="Demo Surgical Gloves small 50 pairs/box"),
            VariantData(variant_sku="S2", name="Demo Surgical Gloves medium 50 pairs/box"),
        ],
        scraped_at=datetime(2026, 11, 28, tzinfo=timezone.utc),
    )


def make_storage(tmp_path, config) -> tuple[Storage, FakeClock]:
    clock = FakeClock()
    storage = Storage(config.db_file())
    storage.create_run("run-llm", config.snapshot(), clock.now(), clock.now(), 3600, "test")
    return storage, clock


def response(content: str | dict, *, status: int = 200, model: str = "mock-model", usage=None) -> httpx.Response:
    if not isinstance(content, str):
        content = json.dumps(content)
    return httpx.Response(
        status,
        json={
            "choices": [{"message": {"content": content}}],
            "model": model,
            "usage": usage or {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        },
    )


def test_pure_rule_aliases_and_case_of_are_not_llm_cases():
    assert parse_pack_size("10/pkg") == "10/pack"
    assert parse_pack_size("1/pk") == "1/pack"
    assert parse_pack_size("50/cs") == "50/case"
    assert parse_pack_size("case of 24") == "24/case"
    assert parse_pack_size("sleeve of 16") == "16/sleeve"
    assert parse_pack_size("50 pairs/box") == "50 pairs/box"
    assert parse_pack_size("5-pack") == "5/pack"
    assert parse_pack_size("25-pack") == "25/pack"


def test_candidates_keep_item_before_slash_and_skip_outer_case():
    candidates, truncated = build_pack_candidates(product())
    assert truncated is False
    assert [candidate.value for candidate in candidates] == ["50 pairs/box", "50 pairs/box"]
    assert candidates[0].scope == "product"
    assert candidates[1].scope == "variant"
    assert candidates[1].variant_skus == ["S1", "S2"]
    assert all("4/case" not in candidate.value for candidate in candidates)


def test_apply_selection_writes_product_and_variants():
    item = product()
    candidates, _ = build_pack_candidates(item)
    applied = _apply_selections(
        item, candidates, LlmVerdict(selections=["c1", "c2"]), datetime.now(timezone.utc)
    )
    assert applied["status"] == "adopted"
    assert item.pack_size == "50 pairs/box"
    assert [variant.pack_size for variant in item.variants] == ["50 pairs/box", "50 pairs/box"]
    assert item.fields["unit_pack"].source == "llm_grounded"
    assert item.variants[0].attributes["pack_size_source"] == "llm_grounded"


def test_unknown_candidate_is_rejected_atomically():
    item = product()
    candidates, _ = build_pack_candidates(item)
    applied = _apply_selections(
        item, candidates, LlmVerdict(selections=["c99"]), datetime.now(timezone.utc)
    )
    assert applied["status"] == "rejected"
    assert item.pack_size is None
    assert all(variant.pack_size is None for variant in item.variants)


def test_cross_sku_candidate_is_rejected():
    item = product()
    candidates, _ = build_pack_candidates(item)
    candidates[1].variant_skus = ["OTHER"]
    applied = _apply_selections(
        item, candidates, LlmVerdict(selections=["c2"]), datetime.now(timezone.utc)
    )
    assert applied["status"] == "rejected"
    assert "unknown_variant:OTHER" in applied["rejected"]
    assert all(variant.pack_size is None for variant in item.variants)


def test_group_value_conflicting_with_existing_variant_is_rejected():
    item = product()
    item.variants[0].pack_size = "300/box"
    candidates, _ = build_pack_candidates(item)
    applied = _apply_selections(
        item, candidates, LlmVerdict(selections=["c1"]), datetime.now(timezone.utc)
    )
    assert applied["status"] == "rejected"
    assert "product_value_conflicts_with_variant" in applied["rejected"]
    assert item.pack_size is None


def test_openai_request_contract_and_write(tmp_path, monkeypatch):
    config = make_config(tmp_path)
    config.llm = llm_settings(provider("openai", "gpt-test", "OPENAI_API_KEY", "max_completion_tokens"))
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-secret")
    storage, clock = make_storage(tmp_path, config)
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return response({"selections": ["c1", "c2"]})

    client = PackLlmClient(config, clock, storage, "run-llm", transport=httpx.MockTransport(handler))
    try:
        result = client.fill(product(), item={"item_id": "i1", "url": GLOVE_PRODUCT})
    finally:
        client.close()
    assert result.status == "adopted"
    assert result.provider == "openai"
    assert captured[0]["max_completion_tokens"] == 200
    assert "max_tokens" not in captured[0]
    assert captured[0]["response_format"] == {"type": "json_object"}
    assert "sk-test-secret" not in json.dumps(captured[0])
    events = storage.conn.execute(
        "SELECT status, payload_json FROM run_events WHERE run_id='run-llm' AND kind='llm'"
    ).fetchall()
    assert [row["status"] for row in events] == ["adopted"]
    assert "sk-test-secret" not in json.dumps([dict(row) for row in events])
    assert storage.conn.execute("SELECT COUNT(*) FROM request_attempts").fetchone()[0] == 0
    storage.close()


def test_extra_verdict_field_is_invalid(tmp_path, monkeypatch):
    config = make_config(tmp_path)
    config.llm = llm_settings(provider("openai", "gpt-test", "OPENAI_API_KEY"))
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    storage, clock = make_storage(tmp_path, config)

    def handler(request: httpx.Request) -> httpx.Response:
        return response({"selections": ["c1"], "reason": "extra"})

    client = PackLlmClient(config, clock, storage, "run-llm", transport=httpx.MockTransport(handler))
    try:
        result = client.fill(product())
    finally:
        client.close()
    assert result.status == "failed"
    statuses = [
        row["status"]
        for row in storage.conn.execute(
            "SELECT status FROM run_events WHERE run_id='run-llm' AND kind='llm'"
        )
    ]
    assert "invalid_response" in statuses
    storage.close()


def test_openai_failure_falls_back_to_deepseek(tmp_path, monkeypatch):
    config = make_config(tmp_path)
    config.llm = llm_settings(
        provider("openai", "gpt-test", "OPENAI_API_KEY", "max_completion_tokens"),
        provider("deepseek", "deepseek-test", "DEEPSEEK_API_KEY"),
    )
    monkeypatch.setenv("OPENAI_API_KEY", "key1")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "key2")
    storage, clock = make_storage(tmp_path, config)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "api.openai.com" in str(request.url):
            calls.append("openai")
            return httpx.Response(500, json={"error": "boom"})
        calls.append("deepseek")
        return response({"selections": ["c1", "c2"]}, model="deepseek-test")

    client = PackLlmClient(config, clock, storage, "run-llm", transport=httpx.MockTransport(handler))
    try:
        result = client.fill(product())
    finally:
        client.close()
    assert calls == ["openai", "deepseek"]
    assert result.status == "adopted"
    assert result.provider == "deepseek"
    assert result.attempts == 2
    storage.close()


def test_auth_error_disables_provider_and_falls_back(tmp_path, monkeypatch):
    config = make_config(tmp_path)
    config.llm = llm_settings(
        provider("openai", "gpt-test", "OPENAI_API_KEY", "max_completion_tokens"),
        provider("deepseek", "deepseek-test", "DEEPSEEK_API_KEY"),
    )
    monkeypatch.setenv("OPENAI_API_KEY", "key1")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "key2")
    storage, clock = make_storage(tmp_path, config)

    def handler(request: httpx.Request) -> httpx.Response:
        if "api.openai.com" in str(request.url):
            return httpx.Response(401, json={"error": "auth"})
        return response({"selections": ["c1", "c2"]})

    client = PackLlmClient(config, clock, storage, "run-llm", transport=httpx.MockTransport(handler))
    try:
        result = client.fill(product())
    finally:
        client.close()
    assert result.status == "adopted"
    assert result.provider == "deepseek"
    assert "openai" in client.disabled
    statuses = [
        row["status"]
        for row in storage.conn.execute(
            "SELECT status FROM run_events WHERE run_id='run-llm' AND kind='llm'"
        )
    ]
    assert "provider_disabled" in statuses
    storage.close()


def test_rate_limit_switches_provider_without_sleep(tmp_path, monkeypatch):
    config = make_config(tmp_path)
    config.llm = llm_settings(
        provider("openai", "gpt-test", "OPENAI_API_KEY", "max_completion_tokens"),
        provider("deepseek", "deepseek-test", "DEEPSEEK_API_KEY"),
    )
    monkeypatch.setenv("OPENAI_API_KEY", "key1")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "key2")
    storage, clock = make_storage(tmp_path, config)

    def handler(request: httpx.Request) -> httpx.Response:
        if "api.openai.com" in str(request.url):
            return httpx.Response(429, headers={"Retry-After": "30"}, json={"error": "rate"})
        return response({"selections": ["c1", "c2"]})

    client = PackLlmClient(config, clock, storage, "run-llm", transport=httpx.MockTransport(handler))
    try:
        result = client.fill(product())
    finally:
        client.close()
    assert result.status == "adopted"
    assert result.provider == "deepseek"
    assert "openai" in client.cooldowns
    storage.close()


def test_no_key_skips_without_http(tmp_path, monkeypatch):
    config = make_config(tmp_path)
    config.llm = llm_settings(provider("openai", "gpt-test", "OPENAI_API_KEY"))
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    storage, clock = make_storage(tmp_path, config)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return response({"selections": ["c1"]})

    client = PackLlmClient(config, clock, storage, "run-llm", transport=httpx.MockTransport(handler))
    try:
        result = client.fill(product())
    finally:
        client.close()
    assert result.status == "skipped_no_key"
    assert calls == []
    statuses = [
        row["status"]
        for row in storage.conn.execute(
            "SELECT status FROM run_events WHERE run_id='run-llm' AND kind='llm'"
        )
    ]
    assert statuses == ["skipped_no_key"]
    storage.close()


def test_budget_and_degradation_skip(tmp_path, monkeypatch):
    config = make_config(tmp_path)
    config.llm = llm_settings(
        provider("openai", "gpt-test", "OPENAI_API_KEY"), max_calls_per_run=1
    )
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    storage, clock = make_storage(tmp_path, config)

    def handler(request: httpx.Request) -> httpx.Response:
        return response({"selections": ["c1", "c2"]})

    client = PackLlmClient(config, clock, storage, "run-llm", transport=httpx.MockTransport(handler))
    try:
        first = client.fill(product())
        second = client.fill(product())
        degraded = client.fill(product(), degradation_level=1)
    finally:
        client.close()
    assert first.status == "adopted"
    assert second.status == "skipped_budget"
    assert degraded.status == "skipped_degraded"
    storage.close()


def test_both_providers_fail_keeps_empty_and_continues(tmp_path, monkeypatch):
    config = make_config(tmp_path)
    config.llm = llm_settings(
        provider("openai", "gpt-test", "OPENAI_API_KEY", "max_completion_tokens"),
        provider("deepseek", "deepseek-test", "DEEPSEEK_API_KEY"),
    )
    monkeypatch.setenv("OPENAI_API_KEY", "key1")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "key2")
    storage, clock = make_storage(tmp_path, config)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "down"})

    target = product()
    client = PackLlmClient(config, clock, storage, "run-llm", transport=httpx.MockTransport(handler))
    try:
        result = client.fill(target)
    finally:
        client.close()
    assert result.status == "failed"
    assert target.pack_size is None
    assert all(variant.pack_size is None for variant in target.variants)
    statuses = [
        row["status"]
        for row in storage.conn.execute(
            "SELECT status FROM run_events WHERE run_id='run-llm' AND kind='llm'"
        )
    ]
    assert statuses.count("provider_error") == 2
    assert "failed" in statuses
    storage.close()


def test_orchestrator_commits_llm_values_to_sqlite_and_csv(tmp_path, monkeypatch):
    config = make_config(tmp_path)
    config.llm = llm_settings(provider("openai", "gpt-test", "OPENAI_API_KEY", "max_completion_tokens"))
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    clock = FakeClock()
    cards = {
        "gloves": [card(GLOVE_PRODUCT, "Demo Surgical Gloves")],
        "sutures-surgical-products": [card(SIMPLE_PRODUCT, "Demo Simple Product")],
    }
    responses = {
        GLOVE_PRODUCT: FetchResult(
            ok=True,
            outcome="success",
            url=GLOVE_PRODUCT,
            status_code=200,
            text=read_fixture("pdp_llm_pack.html"),
            final_url=GLOVE_PRODUCT,
        ),
        SIMPLE_PRODUCT: FetchResult(
            ok=True,
            outcome="success",
            url=SIMPLE_PRODUCT,
            status_code=200,
            text=read_fixture("pdp_simple.html"),
            final_url=SIMPLE_PRODUCT,
        ),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return response({"selections": ["c1", "c2"]})

    llm = PackLlmClient(config, clock, None, "", transport=httpx.MockTransport(handler))
    orchestrator = Orchestrator(
        config,
        clock=clock,
        navigator=FakeNavigator(cards),
        fetcher=StubFetcher(responses, clock),
        llm=llm,
    )
    result = orchestrator.crawl()
    run_id = result["run_id"]
    report = result["report"]
    assert report["llm"]["enabled"] is True
    assert report["llm"]["adopted"]["product_fields"] >= 1
    assert report["llm"]["adopted"]["variant_fields"] >= 2
    snapshots = orchestrator.storage.export_snapshot(run_id)
    glove = next(snapshot for snapshot in snapshots if snapshot["data"]["canonical_url"] == GLOVE_PRODUCT)
    assert glove["data"]["pack_size"] == "50 pairs/box"
    assert {variant["pack_size"] for variant in glove["variants"]} == {"50 pairs/box"}
    assert glove["data"]["fields"]["unit_pack"]["source"] == "llm_grounded"

    paths = export_run(orchestrator.storage, run_id, config, report)
    with open(paths["products_csv"], encoding="utf-8", newline="") as handle:
        products = list(csv.DictReader(handle))
    with open(paths["variants_csv"], encoding="utf-8", newline="") as handle:
        variants = list(csv.DictReader(handle))
    product_row = next(row for row in products if row["canonical_url"] == GLOVE_PRODUCT)
    variant_rows = [row for row in variants if row["product_id"] == product_row["product_id"]]
    assert product_row["pack_size"] == "50 pairs/box"
    assert {row["pack_size"] for row in variant_rows} == {"50 pairs/box"}
    assert all("llm_grounded" in row["attributes_json"] for row in variant_rows)
    orchestrator.storage.close()


def test_llm_check_fixture_without_pack_uses_demo_candidate(tmp_path, monkeypatch):
    config = make_config(tmp_path)
    config.llm = llm_settings(provider("openai", "gpt-test", "OPENAI_API_KEY"))
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return response({"selections": ["c1"]})

    fixture = str(Path(__file__).parent / "fixtures/pdp_simple.html")
    code, payload = llm_check(
        config, fixture_path=fixture, transport=httpx.MockTransport(handler)
    )
    assert code == 0
    assert payload["status"] == "adopted"
    assert calls


def test_llm_check_without_key_returns_2(tmp_path, monkeypatch):
    config = make_config(tmp_path)
    config.llm = llm_settings(provider("openai", "gpt-test", "OPENAI_API_KEY"))
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    code, payload = llm_check(config)
    assert code == 2
    assert payload["status"] == "skipped_no_key"


def test_local_invalid_verdict_falls_back_to_next_provider(tmp_path, monkeypatch):
    config = make_config(tmp_path)
    config.llm = llm_settings(
        provider("openai", "gpt-test", "OPENAI_API_KEY", "max_completion_tokens"),
        provider("deepseek", "deepseek-test", "DEEPSEEK_API_KEY"),
    )
    monkeypatch.setenv("OPENAI_API_KEY", "key1")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "key2")
    storage, clock = make_storage(tmp_path, config)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "api.openai.com" in str(request.url):
            calls.append("openai")
            return response({"selections": ["c99"]})
        calls.append("deepseek")
        return response({"selections": ["c1", "c2"]})

    client = PackLlmClient(config, clock, storage, "run-llm", transport=httpx.MockTransport(handler))
    target = product()
    try:
        result = client.fill(target)
    finally:
        client.close()
    assert calls == ["openai", "deepseek"]
    assert result.status == "adopted"
    assert result.provider == "deepseek"
    assert target.pack_size == "50 pairs/box"
    assert all(variant.pack_size == "50 pairs/box" for variant in target.variants)
    statuses = [
        row["status"]
        for row in storage.conn.execute(
            "SELECT status FROM run_events WHERE run_id='run-llm' AND kind='llm'"
        )
    ]
    assert "rejected" in statuses
    assert "adopted" in statuses
    storage.close()


def test_deepseek_request_contract(tmp_path, monkeypatch):
    config = make_config(tmp_path)
    deepseek = provider("deepseek", "deepseek-test", "DEEPSEEK_API_KEY").model_copy(
        update={"extra_body": {"thinking": {"type": "disabled"}}}
    )
    config.llm = llm_settings(deepseek)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "key")
    storage, clock = make_storage(tmp_path, config)
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return response({"selections": ["c1", "c2"]})

    client = PackLlmClient(config, clock, storage, "run-llm", transport=httpx.MockTransport(handler))
    try:
        result = client.fill(product())
    finally:
        client.close()
    assert result.status == "adopted"
    assert captured[0]["max_tokens"] == 200
    assert "max_completion_tokens" not in captured[0]
    assert captured[0]["thinking"] == {"type": "disabled"}
    assert captured[0]["response_format"] == {"type": "json_object"}
    storage.close()


def test_other_4xx_falls_back_to_next_provider(tmp_path, monkeypatch):
    config = make_config(tmp_path)
    config.llm = llm_settings(
        provider("openai", "gpt-test", "OPENAI_API_KEY", "max_completion_tokens"),
        provider("deepseek", "deepseek-test", "DEEPSEEK_API_KEY"),
    )
    monkeypatch.setenv("OPENAI_API_KEY", "key1")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "key2")
    storage, clock = make_storage(tmp_path, config)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "api.openai.com" in str(request.url):
            calls.append("openai")
            return httpx.Response(404, json={"error": "model_not_found"})
        calls.append("deepseek")
        return response({"selections": ["c1", "c2"]})

    client = PackLlmClient(config, clock, storage, "run-llm", transport=httpx.MockTransport(handler))
    try:
        result = client.fill(product())
    finally:
        client.close()
    assert calls == ["openai", "deepseek"]
    assert result.status == "adopted"
    assert result.provider == "deepseek"
    storage.close()
