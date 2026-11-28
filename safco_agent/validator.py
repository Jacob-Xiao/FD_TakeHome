"""Validation, normalization, dedupe (ADR-0007, ADR-0013)."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from urllib.parse import urljoin

from .extract import FIELD_CONTRACT
from .models import (
    AlternativeEntry,
    CategoryRef,
    FieldObservation,
    FieldStatus,
    ProductData,
    ProductRef,
    RawProduct,
    SpecEntry,
    VariantData,
)
from .util import (
    canonicalize_product_url,
    normalize_space,
    parse_pack_size,
    parse_price_text,
    product_id_for,
    to_minor,
)


class ValidationError(Exception):
    pass


def _observation(status: FieldStatus, source: str | None = None, note: str | None = None) -> FieldObservation:
    return FieldObservation(
        status=status,
        source=source,
        observed_at=datetime.now(timezone.utc),
        note=note,
    )


def _absolute(url: str | None, base: str) -> str | None:
    if not url:
        return None
    value = urljoin(base, url)
    if value.startswith("https://www.safcodental.com/media/"):
        return value
    if value.startswith("https://www.safcodental.com/"):
        return value
    return value if value.startswith("https://") else None


def validate_product(raw: RawProduct, category: CategoryRef, now: datetime | None = None) -> ProductData:
    now = now or datetime.now(timezone.utc)
    canonical = canonicalize_product_url(raw.canonical_url or raw.source_url)
    if not canonical:
        raise ValidationError("invalid_product_url")
    name = normalize_space(raw.name)
    if not name:
        raise ValidationError("missing_product_name")

    variants: list[VariantData] = []
    seen_skus: set[str] = set()
    duplicate_skus = 0
    for variant in raw.variants:
        sku = normalize_space(str(variant.variant_sku or ""))
        if not sku:
            continue
        if sku in seen_skus:
            duplicate_skus += 1
            continue
        seen_skus.add(sku)
        variants.append(
            VariantData(
                variant_sku=sku,
                name=normalize_space(variant.name),
                price=variant.price,
                currency=variant.currency or raw.currency or "USD",
                availability=variant.availability or "unknown",
                pack_size=variant.pack_size or parse_pack_size(variant.name),
                image_url=_absolute(variant.image_url, raw.source_url),
                attributes=dict(variant.attributes or {}),
                source=variant.source,
            )
        )

    prices = [v.price for v in variants if v.price is not None]
    price_min = min(prices) if prices else raw.price_min if raw.price_min is not None else raw.price
    price_max = max(prices) if prices else raw.price_max if raw.price_max is not None else raw.price
    if price_min is not None and price_max is not None and price_min > price_max:
        price_min, price_max = price_max, price_min
    currency = raw.currency or next((v.currency for v in variants if v.currency), None)
    if price_min is None:
        currency = None

    images = []
    for image in raw.images:
        value = _absolute(image, raw.source_url)
        if value and value not in images:
            images.append(value)

    specs: list[SpecEntry] = []
    seen_labels: set[str] = set()
    for spec in raw.specs:
        label = normalize_space(spec.label)
        value = normalize_space(spec.value)
        if not label or not value:
            continue
        key = label.lower()
        if key in seen_labels:
            continue
        seen_labels.add(key)
        specs.append(SpecEntry(label=label, value=value, unit=spec.unit, source=spec.source))

    alternatives: list[AlternativeEntry] = []
    seen_urls: set[str] = set()
    for entry in raw.alternatives:
        canonical_alt = canonicalize_product_url(entry.url, base=raw.source_url)
        if not canonical_alt or canonical_alt == canonical or canonical_alt in seen_urls:
            continue
        seen_urls.add(canonical_alt)
        alternatives.append(
            AlternativeEntry(
                url=canonical_alt,
                title=normalize_space(entry.title),
                relation=entry.relation,
                source=entry.source,
            )
        )

    group_sku = normalize_space(str(raw.group_sku or "")) or (variants[0].variant_sku if variants else None)
    variant_pack_values = [v.pack_size for v in variants]
    known_packs = {value for value in variant_pack_values if value}
    pack_source = "name_text"
    if raw.pack_size:
        pack_size = raw.pack_size
    elif variants and all(variant_pack_values) and len(known_packs) == 1:
        # Group aggregation requires every variant pack to be known and equal
        # (FR-08); a single known variant must never stand in for the group,
        # and differing packs must never be collapsed into one value.
        pack_size = next(iter(known_packs))
        pack_source = "jsonld_variants"
    else:
        pack_size = parse_pack_size(name, raw.description)

    fields = dict(raw.fields)
    fields["product_name"] = _observation(FieldStatus.OBSERVED, raw.sources.get("name") or "jsonld")
    fields.pop("name", None)
    fields["brand"] = fields.get("brand") or _observation(
        FieldStatus.OBSERVED if raw.brand else FieldStatus.MISSING, raw.sources.get("brand")
    )
    fields["sku"] = fields.get("sku") or _observation(
        FieldStatus.OBSERVED if group_sku else FieldStatus.MISSING, raw.sources.get("sku")
    )
    fields["category_hierarchy"] = fields.get("category_hierarchy") or _observation(
        FieldStatus.OBSERVED if raw.category_path else FieldStatus.MISSING, raw.sources.get("category")
    )
    fields["product_url"] = _observation(FieldStatus.OBSERVED, "html")
    fields["price"] = fields.get("price") or _observation(
        FieldStatus.OBSERVED if price_min is not None else FieldStatus.MISSING, raw.price_source
    )
    # The state must describe the *validated* value (FR-29): a group pack that
    # only the variant aggregation could establish is an observation, not a
    # missing field. An existing observed state (e.g. the group name itself)
    # keeps its original source and timestamp.
    current_pack = fields.get("unit_pack")
    if pack_size:
        if current_pack is None or current_pack.status not in (
            FieldStatus.OBSERVED,
            FieldStatus.INHERITED,
        ):
            fields["unit_pack"] = _observation(FieldStatus.OBSERVED, pack_source)
    elif current_pack is None or current_pack.status in (
        FieldStatus.OBSERVED,
        FieldStatus.INHERITED,
    ):
        fields["unit_pack"] = _observation(
            FieldStatus.MISSING, current_pack.source if current_pack else "name_text"
        )
    variant_availability = any(v.availability != "unknown" for v in variants)
    fields["availability"] = fields.get("availability") or _observation(
        FieldStatus.OBSERVED
        if raw.availability != "unknown" or variant_availability
        else FieldStatus.MISSING,
        "jsonld_variants" if variant_availability else "jsonld",
    )
    fields["description"] = fields.get("description") or _observation(
        FieldStatus.OBSERVED if raw.description else FieldStatus.MISSING, raw.sources.get("description")
    )
    fields["specifications"] = fields.get("specifications") or _observation(
        FieldStatus.OBSERVED if specs else FieldStatus.NOT_PRESENT, raw.sources.get("specifications")
    )
    fields["images"] = fields.get("images") or _observation(
        FieldStatus.OBSERVED if images else FieldStatus.MISSING, raw.sources.get("images")
    )
    fields["alternatives"] = fields.get("alternatives") or _observation(
        FieldStatus.OBSERVED if alternatives else FieldStatus.NOT_PRESENT, "html"
    )
    for field in FIELD_CONTRACT:
        if field not in fields:
            fields[field] = _observation(FieldStatus.NOT_ATTEMPTED, None, "not_produced")
    # The exported field-state map is exactly the external contract: no
    # internal-only keys (e.g. ``name``) and no engine-only extras.
    fields = {field: fields[field] for field in FIELD_CONTRACT}

    sources = {"product_url": "html"}
    for field, observation in fields.items():
        if observation.source:
            sources[field] = observation.source
    sources.update({k: v for k, v in (raw.sources or {}).items() if v})
    if duplicate_skus:
        sources["duplicate_variant_skus"] = str(duplicate_skus)

    return ProductData(
        product_id=product_id_for(canonical),
        canonical_url=canonical,
        source_url=raw.source_url,
        name=name,
        brand=normalize_space(raw.brand),
        group_sku=group_sku,
        category_path=normalize_space(raw.category_path),
        description=raw.description,
        price_min=price_min,
        price_max=price_max,
        currency=currency,
        price_source=raw.price_source,
        pack_size=pack_size,
        availability=raw.availability or "unknown",
        images=images,
        specs=specs,
        alternatives=alternatives,
        recommendation_status=raw.recommendation_status,
        variants=variants,
        fields=fields,
        sources=sources,
        scraped_at=now,
    )


def product_from_listing(ref: ProductRef, category: CategoryRef, now: datetime | None = None) -> ProductData:
    """D2 fallback: build a minimal product from verified listing evidence."""
    now = now or datetime.now(timezone.utc)
    canonical = canonicalize_product_url(ref.canonical_url or ref.url)
    if not canonical:
        raise ValidationError("invalid_product_url")
    name = normalize_space(ref.hints.name)
    if not name:
        raise ValidationError("missing_product_name_from_listing")
    price, currency = parse_price_text(ref.hints.price_text)
    images = [ref.hints.image_url] if ref.hints.image_url else []
    variants: list[VariantData] = []
    if ref.hints.sku:
        variants.append(
            VariantData(
                variant_sku=ref.hints.sku,
                name=name,
                price=price,
                currency=currency or "USD",
                availability="unknown",
                source="listing",
            )
        )
    notes = "listing_only_evidence"
    fields = {
        "product_name": _observation(FieldStatus.OBSERVED, "listing"),
        "brand": _observation(FieldStatus.OBSERVED if ref.hints.brand else FieldStatus.NOT_ATTEMPTED, "listing"),
        "sku": _observation(FieldStatus.OBSERVED if ref.hints.sku else FieldStatus.NOT_ATTEMPTED, "listing"),
        "category_hierarchy": _observation(FieldStatus.OBSERVED, "listing"),
        "product_url": _observation(FieldStatus.OBSERVED, "listing"),
        "price": _observation(FieldStatus.OBSERVED if price is not None else FieldStatus.NOT_ATTEMPTED, "listing"),
        "unit_pack": _observation(FieldStatus.NOT_ATTEMPTED, None, notes),
        "availability": _observation(FieldStatus.NOT_ATTEMPTED, None, notes),
        "description": _observation(FieldStatus.NOT_ATTEMPTED, None, notes),
        "specifications": _observation(FieldStatus.NOT_ATTEMPTED, None, notes),
        "images": _observation(FieldStatus.OBSERVED if images else FieldStatus.NOT_ATTEMPTED, "listing"),
        "alternatives": _observation(FieldStatus.NOT_ATTEMPTED, None, notes),
    }
    return ProductData(
        product_id=product_id_for(canonical),
        canonical_url=canonical,
        source_url=ref.url,
        name=name,
        brand=normalize_space(ref.hints.brand),
        group_sku=ref.hints.sku,
        category_path=category.path,
        description=None,
        price_min=price,
        price_max=price,
        currency=currency if price is not None else None,
        price_source="listing" if price is not None else None,
        pack_size=None,
        availability="unknown",
        images=images,
        specs=[],
        alternatives=[],
        recommendation_status="not_attempted",
        variants=variants,
        fields=fields,
        sources={"degraded": "listing_only"},
        scraped_at=now,
    )


def minor(amount: Decimal | None) -> int | None:
    return to_minor(amount)
