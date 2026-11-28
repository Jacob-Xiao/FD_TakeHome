"""Configuration (FR-01, ADR-0016): one YAML snapshot controls the run."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field


class RunSettings(BaseModel):
    output_dir: str = "data/output"
    db_path: str = "data/safco.db"
    run_budget_seconds: float = 5400.0
    max_pages_per_category: int = 20
    max_items_per_category: int = 250
    request_timeout_seconds: float = 30.0
    browser_timeout_seconds: float = 90.0
    user_agent: str = "SafcoCatalogAgent/0.1 (+take-home prototype; polite crawler)"
    seed: int = 20261128


class HttpSettings(BaseModel):
    rate_limit_per_host_per_second: float = 1.0
    max_attempts: int = 3
    backoff_base_seconds: float = 1.0
    backoff_cap_seconds: float = 8.0
    jitter_ratio: float = 0.25
    retry_after_cap_seconds: float = 60.0


class CircuitSettings(BaseModel):
    category_failure_threshold: int = 5
    host_failure_threshold: int = 10
    category_cooldown_seconds: float = 300.0
    host_cooldown_seconds: float = 600.0
    cooldown_cap_seconds: float = 1800.0
    multiplier_cap: int = 16
    probe_lease_seconds: float = 60.0


class DegradationSettings(BaseModel):
    d1_remaining_budget_ratio: float = 0.5
    d1_completion_ratio: float = 0.4
    d2_failure_rate: float = 0.5
    d2_min_detail_requests: int = 10
    d3_remaining_budget_ratio: float = 0.2
    hysteresis_evaluations: int = 3
    backfill_max_per_round: int = 50
    backfill_max_per_item: int = 2


class EnrichmentSettings(BaseModel):
    enabled: bool = True
    recommendations: bool = True
    # sample: bounded per-category sample (fast/full-site runs).
    # full: attempt every compliant unique PDP (formal two-category delivery).
    mode: Literal["sample", "full"] = "sample"
    sample_per_category: int = 2
    page_wait_ms: int = 2000
    scroll_steps: int = 6
    scroll_step_px: int = 1200
    scroll_wait_ms: int = 700


class ReverseScanSettings(BaseModel):
    """Compliant full-category coverage via the products sitemap (ADR-0003).

    When enabled, instead of enumerating the (pagination-disabled) category
    listing pages, the run fetches every product URL from ``products.xml`` once
    through the normal policy layer, reads each PDP's own category/breadcrumb,
    and attributes the product to the configured target categories whose name
    matches a category path segment. This reaches every product that belongs to
    the category without ever requesting a robots-disallowed pagination URL.
    """

    enabled: bool = False
    sitemap_hint: str = "products.xml"


class CategoryConfig(BaseModel):
    name: str
    url: str


class LlmProviderSettings(BaseModel):
    name: str
    base_url: str
    model: str
    api_key_env: str
    max_tokens_param: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"
    enabled: bool = True
    extra_body: dict = Field(default_factory=dict)


def _default_llm_providers() -> list[LlmProviderSettings]:
    return [
        LlmProviderSettings(
            name="openai",
            base_url="https://api.openai.com/v1",
            model="gpt-4.1-mini",
            api_key_env="OPENAI_API_KEY",
            max_tokens_param="max_completion_tokens",
        ),
        LlmProviderSettings(
            name="deepseek",
            base_url="https://api.deepseek.com",
            model="deepseek-flash",
            api_key_env="DEEPSEEK_API_KEY",
            max_tokens_param="max_tokens",
            extra_body={"thinking": {"type": "disabled"}},
        ),
    ]


class LlmSettings(BaseModel):
    enabled: bool = False
    providers: list[LlmProviderSettings] = Field(default_factory=_default_llm_providers)
    max_calls_per_run: int = 20
    max_total_seconds: float = 60.0
    timeout_seconds: float = 10.0
    max_output_tokens: int = 200
    max_prompt_chars: int = 2500
    max_candidates: int = 8
    max_degradation_level: int = 0
    allow_custom_base_url: bool = False


class LoggingSettings(BaseModel):
    enabled: bool = True
    level: Literal["debug", "info", "warn", "warning", "error"] = "info"
    file_enabled: bool = True
    dir: str = "runs"
    console: bool = False
    max_bytes: int = 10 * 1024 * 1024
    backup_count: int = 5
    retention_days: int = 30
    max_attempt_rows_per_run: int = 200000


class CrawlConfig(BaseModel):
    run: RunSettings = Field(default_factory=RunSettings)
    http: HttpSettings = Field(default_factory=HttpSettings)
    circuit: CircuitSettings = Field(default_factory=CircuitSettings)
    degradation: DegradationSettings = Field(default_factory=DegradationSettings)
    enrichment: EnrichmentSettings = Field(default_factory=EnrichmentSettings)
    reverse_scan: ReverseScanSettings = Field(default_factory=ReverseScanSettings)
    llm: LlmSettings = Field(default_factory=LlmSettings)
    logging: LoggingSettings = Field(default_factory=LoggingSettings)
    categories: list[CategoryConfig]
    strategy: Literal["auto", "playwright", "server"] = "auto"
    respect_robots: bool = True
    project_root: str = "."

    def db_file(self) -> Path:
        return self._resolve(self.run.db_path)

    def output_path(self) -> Path:
        return self._resolve(self.run.output_dir)

    def log_file(self, run_id: str) -> Path:
        return self._resolve(self.logging.dir) / run_id / "logs" / "crawl.log"

    def _resolve(self, value: str) -> Path:
        path = Path(value)
        if path.is_absolute():
            return path
        return (Path(self.project_root) / path).resolve()

    def snapshot(self) -> dict:
        data = self.model_dump(mode="json")
        data.pop("project_root", None)
        return data


def load_config(path: str | Path) -> CrawlConfig:
    path = Path(path)
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    root = path.resolve().parent.parent if path.parent.name == "config" else path.resolve().parent
    raw.setdefault("project_root", str(root))
    return CrawlConfig.model_validate(raw)


DEFAULT_CONFIG = {
    "categories": [
        {"name": "Dental Exam Gloves", "url": "https://www.safcodental.com/catalog/gloves"},
        {
            "name": "Sutures & Surgical Products",
            "url": "https://www.safcodental.com/catalog/sutures-surgical-products",
        },
    ]
}
