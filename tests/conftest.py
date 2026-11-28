from __future__ import annotations

import json
from pathlib import Path

import pytest

from safco_agent.circuit import CircuitRegistry
from safco_agent.config import CrawlConfig
from safco_agent.models import (
    CardObservation,
    CategoryEnumeration,
    CategoryRef,
    FetchResult,
    PageObservation,
)
from safco_agent.navigator import Discovery
from safco_agent.util import FakeClock

FIXTURES = Path(__file__).parent / "fixtures"


def read_fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def make_config(tmp_path: Path) -> CrawlConfig:
    return CrawlConfig.model_validate(
        {
            "project_root": str(tmp_path),
            "run": {
                "output_dir": str(tmp_path / "output"),
                "db_path": str(tmp_path / "safco.db"),
                "run_budget_seconds": 3600,
                "max_pages_per_category": 10,
                "max_items_per_category": 50,
                "request_timeout_seconds": 5,
                "browser_timeout_seconds": 10,
                "seed": 7,
            },
            "http": {
                "rate_limit_per_host_per_second": 1000,
                "max_attempts": 3,
                "backoff_base_seconds": 0.01,
                "backoff_cap_seconds": 0.02,
                "jitter_ratio": 0.0,
                "retry_after_cap_seconds": 60,
            },
            "circuit": {
                "category_failure_threshold": 5,
                "host_failure_threshold": 10,
                "category_cooldown_seconds": 300,
                "host_cooldown_seconds": 600,
                "cooldown_cap_seconds": 1800,
                "multiplier_cap": 16,
                "probe_lease_seconds": 60,
            },
            "degradation": {
                "d1_remaining_budget_ratio": 0.5,
                "d1_completion_ratio": 0.4,
                "d2_failure_rate": 0.5,
                "d2_min_detail_requests": 10,
                "d3_remaining_budget_ratio": 0.2,
                "hysteresis_evaluations": 3,
                "backfill_max_per_round": 50,
                "backfill_max_per_item": 2,
            },
            "enrichment": {"enabled": False, "sample_per_category": 0},
            "strategy": "auto",
            "respect_robots": False,
            "categories": [
                {"name": "Dental Exam Gloves", "url": "https://www.safcodental.com/catalog/gloves"},
                {
                    "name": "Sutures & Surgical Products",
                    "url": "https://www.safcodental.com/catalog/sutures-surgical-products",
                },
            ],
        }
    )


def category_refs() -> list[CategoryRef]:
    return [
        CategoryRef(
            category_id="gloves",
            url="https://www.safcodental.com/catalog/gloves",
            name="Dental Exam Gloves",
            path="Dental Supplies > Dental Exam Gloves",
        ),
        CategoryRef(
            category_id="sutures-surgical-products",
            url="https://www.safcodental.com/catalog/sutures-surgical-products",
            name="Sutures & Surgical Products",
            path="Dental Supplies > Sutures & surgical products",
        ),
    ]


class FakeNavigator:
    def __init__(self, cards_by_category: dict[str, list[CardObservation]]) -> None:
        self.categories = category_refs()
        self.cards_by_category = cards_by_category
        self.enumerated = 0

    def discover(self) -> Discovery:
        return Discovery(
            sitemap_index=["https://www.safcodental.com/catalog.xml", "https://www.safcodental.com/products.xml"],
            category_urls=[c.url for c in self.categories] + ["https://www.safcodental.com/catalog/other"],
            product_url_count=3980,
            targets=[c.model_copy(deep=True) for c in self.categories],
        )

    def enumerate(self, targets):
        self.enumerated += 1
        result = {}
        for category in targets:
            cards = self.cards_by_category.get(category.category_id, [])
            page = PageObservation(
                page=1,
                range_text=f"Items 1-{len(cards)} of {len(cards)}",
                total_text=len(cards),
                cards=[card.model_copy(deep=True) for card in cards],
                algolia_page=0,
                algolia_pages=1,
                algolia_hits=len(cards),
            )
            result[category.category_id] = CategoryEnumeration(
                category=category.model_copy(deep=True),
                strategy="fixture",
                pages=[page],
                published_total=len(cards),
                algolia_pages=1,
                last_page_evidence="fixture_last_page",
            )
        return result

    def enrich(self, entries):
        return {}


class StubFetcher:
    """Deterministic fetcher for pipeline tests; the policy layer is tested separately."""

    def __init__(self, responses: dict[str, FetchResult | object], clock: FakeClock) -> None:
        self.responses = responses
        self.clock = clock
        self.calls: list[dict] = []
        self.circuit: CircuitRegistry | None = None
        self.storage = None
        self.run_id: str | None = None

    def fetch(self, phase: str, url: str, category_id: str, item_id=None, **kwargs) -> FetchResult:
        self.calls.append({"phase": phase, "url": url, "category_id": category_id, "item_id": item_id})
        value = self.responses.get(url)
        if value is None:
            return FetchResult(ok=False, outcome="failed", url=url, reason="no_fixture")
        if callable(value):
            return value(phase, url, category_id, item_id)
        return value

    def close(self) -> None:
        return None


def card(url: str, name: str, brand: str = "DemoBrand", price: str = "$10.00", image: str | None = None) -> CardObservation:
    return CardObservation(
        url=url,
        canonical_url=url.split("?")[0],
        name=name,
        brand=brand,
        price_text=price,
        image_url=image or "https://www.safcodental.com/media/catalog/product/demo.jpg",
        position=1,
        is_promo=False,
    )


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()
