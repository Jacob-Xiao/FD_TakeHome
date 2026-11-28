"""Typed contracts between agents (Pydantic v2)."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import IntEnum, StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class PageType(StrEnum):
    LISTING = "listing"
    DETAIL = "detail"
    BLOCKED = "blocked"
    CHALLENGE = "challenge"
    UNKNOWN = "unknown"


class ItemStatus(StrEnum):
    PENDING = "pending"
    OK = "ok"
    GONE = "gone"
    BLOCKED = "blocked"
    DEFERRED = "deferred"
    CIRCUIT_OPEN = "circuit_open"
    FAILED = "failed"


class CategoryStatus(StrEnum):
    PENDING = "pending"
    COMPLETE = "complete"
    PARTIAL = "partial"


class ScopeState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half-open"


class FieldStatus(StrEnum):
    OBSERVED = "observed"
    MISSING = "missing"
    NOT_PRESENT = "not_present"
    FAILED = "failed"
    NOT_ATTEMPTED = "not_attempted"
    INHERITED = "inherited"


class DegradationLevel(IntEnum):
    D0 = 0
    D1 = 1
    D2 = 2
    D3 = 3


class CategoryRef(BaseModel):
    model_config = ConfigDict(extra="ignore")

    category_id: str
    url: str
    name: str
    path: str | None = None
    level: int | None = None
    parent_url: str | None = None
    discovered_from: str = "sitemap"
    subcategories: list[dict[str, Any]] = Field(default_factory=list)
    published_total: int | None = None


class ProductHint(BaseModel):
    name: str | None = None
    brand: str | None = None
    sku: str | None = None
    price_text: str | None = None
    image_url: str | None = None


class ProductRef(BaseModel):
    item_id: str
    category_id: str
    url: str
    canonical_url: str
    page: int
    position: int
    source: str = "listing"
    hints: ProductHint = Field(default_factory=ProductHint)


class CardObservation(BaseModel):
    url: str | None = None
    canonical_url: str | None = None
    name: str | None = None
    brand: str | None = None
    price_text: str | None = None
    image_url: str | None = None
    position: int = 0
    is_promo: bool = False
    reason: str | None = None


class PageObservation(BaseModel):
    page: int
    url: str | None = None
    label: str | None = None
    range_text: str | None = None
    total_text: int | None = None
    cards: list[CardObservation] = Field(default_factory=list)
    algolia_page: int | None = None
    algolia_pages: int | None = None
    algolia_hits: int | None = None
    request_urls: list[str] = Field(default_factory=list)
    request_checks: list[dict[str, Any]] = Field(default_factory=list)
    dom_anchors: int | None = None
    dom_promo: int | None = None
    pagination_disallowed: bool = False
    next_requested: bool = False


class CategoryEnumeration(BaseModel):
    category: CategoryRef
    strategy: str
    pages: list[PageObservation] = Field(default_factory=list)
    published_total: int | None = None
    compliant_total: int | None = None
    pagination_disallowed: bool = False
    pagination_reasons: list[str] = Field(default_factory=list)
    algolia_pages: int | None = None
    last_page_evidence: str | None = None
    failures: list[str] = Field(default_factory=list)


class VariantData(BaseModel):
    variant_sku: str
    name: str | None = None
    price: Decimal | None = None
    currency: str | None = None
    availability: str = "unknown"
    pack_size: str | None = None
    image_url: str | None = None
    attributes: dict[str, str] = Field(default_factory=dict)
    source: str = "jsonld"


class FieldObservation(BaseModel):
    status: FieldStatus
    source: str | None = None
    observed_at: datetime | None = None
    note: str | None = None


class SpecEntry(BaseModel):
    label: str
    value: str
    unit: str | None = None
    source: str = "html"


class AlternativeEntry(BaseModel):
    url: str
    title: str | None = None
    relation: str = "related"
    source: str = "jsonld"


class RawProduct(BaseModel):
    source_url: str
    canonical_url: str | None = None
    name: str | None = None
    brand: str | None = None
    group_sku: str | None = None
    category_path: str | None = None
    description: str | None = None
    price: Decimal | None = None
    price_min: Decimal | None = None
    price_max: Decimal | None = None
    currency: str | None = None
    price_source: str | None = None
    pack_size: str | None = None
    availability: str = "unknown"
    images: list[str] = Field(default_factory=list)
    specs: list[SpecEntry] = Field(default_factory=list)
    alternatives: list[AlternativeEntry] = Field(default_factory=list)
    variants: list[VariantData] = Field(default_factory=list)
    fields: dict[str, FieldObservation] = Field(default_factory=dict)
    recommendation_status: str = "not_attempted"
    sources: dict[str, str] = Field(default_factory=dict)
    page_type: PageType = PageType.DETAIL


class ProductData(BaseModel):
    product_id: str
    canonical_url: str
    source_url: str
    name: str
    brand: str | None = None
    group_sku: str | None = None
    category_path: str | None = None
    description: str | None = None
    price_min: Decimal | None = None
    price_max: Decimal | None = None
    currency: str | None = None
    price_source: str | None = None
    pack_size: str | None = None
    availability: str = "unknown"
    images: list[str] = Field(default_factory=list)
    specs: list[SpecEntry] = Field(default_factory=list)
    alternatives: list[AlternativeEntry] = Field(default_factory=list)
    recommendation_status: str = FieldStatus.NOT_ATTEMPTED.value
    variants: list[VariantData] = Field(default_factory=list)
    fields: dict[str, FieldObservation] = Field(default_factory=dict)
    sources: dict[str, str] = Field(default_factory=dict)
    scraped_at: datetime


class AttemptRecord(BaseModel):
    phase: str
    url_scrubbed: str
    attempt: int
    status_code: int | None = None
    outcome: str
    reason: str | None = None
    delay_ms: int = 0
    created_at: datetime | None = None


class FetchResult(BaseModel):
    ok: bool
    outcome: str  # success|gone|blocked|deferred|failed|circuit_open|robots_denied
    url: str
    final_url: str | None = None
    status_code: int | None = None
    text: str | None = None
    retry_at: datetime | None = None
    reason: str | None = None
    page_type: PageType = PageType.UNKNOWN
    duration_ms: int | None = None
    attempts: list[AttemptRecord] = Field(default_factory=list)


class ProbeRequest(BaseModel):
    scope: str
    key: str
    url: str
    epoch: int


class ValidationError_(Exception):
    pass
