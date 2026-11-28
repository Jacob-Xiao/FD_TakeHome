"""Page classifier and field extractor (ADR-0002, ADR-0004, ADR-0012).

JSON-LD is the primary source; the same response's HTML is the secondary
source. Fields that are only available after rendering are handled by the
bounded browser enrichment in ``navigator``.
"""

from __future__ import annotations

import html as html_lib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from lxml import html as lxml_html

from .models import (
    AlternativeEntry,
    CardObservation,
    FieldObservation,
    FieldStatus,
    PageType,
    RawProduct,
    SpecEntry,
    VariantData,
)
from .retry import looks_like_challenge
from .util import (
    canonicalize_product_url,
    normalize_space,
    parse_pack_size,
)

# External field-state contract (PRD FR-26 / AC-16): exactly these twelve
# keys appear in ``field_states_json``. Internal extraction still uses the
# ``name`` key; ``validate_product`` maps it to ``product_name``.
FIELD_CONTRACT = [
    "product_name",
    "brand",
    "sku",
    "category_hierarchy",
    "product_url",
    "price",
    "unit_pack",
    "availability",
    "description",
    "specifications",
    "images",
    "alternatives",
]


def _observed(status: FieldStatus, source: str | None, note: str | None = None) -> FieldObservation:
    return FieldObservation(
        status=status,
        source=source,
        observed_at=datetime.now(timezone.utc),
        note=note,
    )


def _first(value):
    if isinstance(value, list):
        return value[0] if value else None
    return value


def _text(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, dict):
        value = value.get("name") or value.get("@id")
    return normalize_space(str(value))


def display_text(value) -> str | None:
    """Decode structured display text once, then normalize whitespace.

    JSON-LD strings can carry raw entities (``&quot;``, ``&reg;``, ``&trade;``,
    ``&nbsp;``). This helper is applied only to human-readable display fields
    (product/brand/variant names and descriptions), never to URLs, SKUs or
    other identity keys. HTML DOM text is already decoded by the parser and
    must not be passed through ``html.unescape`` again.
    """
    if value is None:
        return None
    if isinstance(value, dict):
        # Display text never falls back to ``@id``: an @id is a URL/identifier,
        # not a human-readable label. A name-less dict yields no text.
        value = value.get("name")
        if value is None:
            return None
    return normalize_space(html_lib.unescape(str(value)))


def _anchor_title(anchor) -> str | None:
    """Recommendation link title: visible text, then ``img alt``, then ``aria-label``.

    Titles are capped at 120 characters to match the browser enrichment path.
    """
    text = normalize_space(anchor.xpath("string(.)"))
    if text:
        return text[:120]
    alt = normalize_space(anchor.xpath("string(.//img/@alt)"))
    if alt:
        return alt[:120]
    aria = normalize_space(anchor.get("aria-label"))
    return aria[:120] if aria else None


def _flatten_jsonld(value) -> list[dict]:
    result: list[dict] = []
    if isinstance(value, list):
        for item in value:
            result.extend(_flatten_jsonld(item))
    elif isinstance(value, dict):
        result.append(value)
        if "@graph" in value:
            result.extend(_flatten_jsonld(value["@graph"]))
    return result


def parse_jsonld(page: str) -> list[dict]:
    result: list[dict] = []
    try:
        tree = lxml_html.fromstring(page)
    except Exception:
        return result
    for node in tree.xpath('//script[contains(@type,"ld+json")]'):
        raw = node.text or node.text_content() or ""
        raw = raw.strip()
        if not raw:
            continue
        try:
            result.extend(_flatten_jsonld(json.loads(raw)))
        except json.JSONDecodeError:
            continue
    return result


def find_product_jsonld(graphs: list[dict]) -> dict | None:
    groups = [g for g in graphs if str(g.get("@type")) == "ProductGroup"]
    if groups:
        return groups[0]
    products = [g for g in graphs if str(g.get("@type")) == "Product"]
    with_offers = [p for p in products if p.get("offers")]
    if with_offers:
        return with_offers[0]
    return products[0] if products else None


@dataclass
class ListingPayload:
    cards: list[CardObservation] = field(default_factory=list)
    subcategories: list[dict] = field(default_factory=list)
    itemlist_count: int | None = None
    dom_anchors: int = 0
    dom_promo: int = 0
    category_path: str | None = None


def parse_listing_payload(page: str, base_url: str) -> ListingPayload:
    """Parse the authoritative JSON-LD ``#itemlist`` plus a DOM cross-check.

    Server JSON-LD is the product set (12 items, no clearance promo). DOM
    anchors are only a rendering cross-check; anchors outside the JSON-LD set
    are counted as promo/invalid evidence and are never ingested.
    """
    payload = ListingPayload()
    graphs = parse_jsonld(page)
    itemlists = [g for g in graphs if str(g.get("@type")) == "ItemList"]
    main = next((g for g in itemlists if "#itemlist" in str(g.get("@id", ""))), None)
    sub = next((g for g in itemlists if "subcategory" in str(g.get("@id", ""))), None)
    if main:
        payload.itemlist_count = main.get("numberOfItems")
        position = 0
        for element in main.get("itemListElement") or []:
            if not isinstance(element, dict):
                continue
            item = element.get("item") if isinstance(element.get("item"), dict) else {}
            url = element.get("url") or item.get("url")
            canonical = canonicalize_product_url(str(url or ""), base=base_url)
            offers = item.get("offers") if isinstance(item.get("offers"), dict) else {}
            image = item.get("image")
            if isinstance(image, list):
                image = image[0] if image else None
            brand = item.get("brand")
            if isinstance(brand, dict):
                brand = brand.get("name")
            price = offers.get("price")
            position += 1
            payload.cards.append(
                CardObservation(
                    url=str(url) if url else None,
                    canonical_url=canonical,
                    name=display_text(item.get("name")),
                    brand=display_text(brand),
                    price_text=f"${price}" if price is not None else None,
                    image_url=normalize_space(image),
                    position=position,
                    is_promo=False,
                    reason=None if canonical else "invalid_product_link",
                )
            )
    if sub:
        for element in sub.get("itemListElement") or []:
            item = element.get("item") if isinstance(element, dict) else None
            if isinstance(item, dict) and item.get("url"):
                payload.subcategories.append(
                    {"name": display_text(item.get("name")), "url": item.get("url")}
                )
    try:
        tree = lxml_html.fromstring(page)
        scopes = tree.xpath(
            '//*[@id="instant-search-results-container"] | //*[@id="category-product-aggregated"]'
        )
        anchors = []
        seen_hrefs: set[str] = set()
        for scope in scopes:
            for anchor in scope.xpath('.//a[contains(@href,"/product/")]'):
                href = anchor.get("href") or ""
                if href and href not in seen_hrefs:
                    seen_hrefs.add(href)
                    anchors.append(anchor)
        payload.dom_anchors = len(anchors)
        known = {card.canonical_url for card in payload.cards if card.canonical_url}
        promo = 0
        for anchor in anchors:
            canonical = canonicalize_product_url(anchor.get("href") or "", base=base_url)
            if canonical and canonical not in known:
                promo += 1
        payload.dom_promo = promo
    except Exception:
        pass
    for graph in graphs:
        if str(graph.get("@type")) == "BreadcrumbList":
            names = [
                str(element.get("name"))
                for element in graph.get("itemListElement") or []
                if isinstance(element, dict) and element.get("name")
            ]
            if names:
                payload.category_path = " > ".join(names)
                break
    return payload


def classify(status: int, page: str, final_url: str | None = None) -> PageType:
    if status in (403, 429) or looks_like_challenge(status, page, final_url, None):
        return PageType.CHALLENGE if looks_like_challenge(status, page, final_url, None) else PageType.BLOCKED
    if status >= 400:
        return PageType.UNKNOWN
    graphs = parse_jsonld(page)
    product = find_product_jsonld(graphs)
    lowered = page.lower()
    if product and (product.get("name") or product.get("hasVariant")):
        return PageType.DETAIL
    if "instant-search-results-container" in lowered or "ais-hits-item" in lowered:
        return PageType.LISTING
    item_lists = [g for g in graphs if str(g.get("@type")) == "ItemList"]
    if item_lists:
        listing_urls = [str(g.get("@id", "")) for g in item_lists]
        if any("/catalog/" in value for value in listing_urls):
            return PageType.LISTING
        return PageType.LISTING
    if (final_url or "").startswith("https://www.safcodental.com/product/"):
        return PageType.DETAIL
    if "product-info-main" in lowered:
        return PageType.DETAIL
    return PageType.UNKNOWN


def _availability(value: str | None) -> str:
    if not value:
        return "unknown"
    lowered = value.lower()
    if "outofstock" in lowered or "out of stock" in lowered or "sold out" in lowered:
        return "out_of_stock"
    if "instock" in lowered or "in stock" in lowered or "available" in lowered:
        return "in_stock"
    return "unknown"


def _price(value) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _html_specs(tree) -> tuple[list[SpecEntry], bool]:
    """Return (specs, container_seen)."""
    specs: list[SpecEntry] = []
    container_seen = False
    for dl in tree.xpath('//dl[@id="product-details"]'):
        container_seen = True
        for row in dl.xpath(".//div[contains(@class,'table-row')]"):
            label = row.xpath("string(.//dt)").strip()
            value = row.xpath("string(.//dd)").strip()
            if label and value and value not in ("{{", "}"):
                specs.append(SpecEntry(label=label.rstrip(":").strip(), value=normalize_space(value) or value, source="html"))
    # Only accept key/value tables. Generic feature/bullet tables (td/td) are
    # not specifications and must not be turned into invented label/value pairs.
    for table in tree.xpath("//table"):
        marker = f"{table.get('id') or ''} {table.get('class') or ''}".lower()
        spec_table = any(word in marker for word in ("spec", "attribute", "additional"))
        for tr in table.xpath(".//tr"):
            ths = [normalize_space(el.text_content()) for el in tr.xpath("./th")]
            tds = [normalize_space(el.text_content()) for el in tr.xpath("./td")]
            ths = [c for c in ths if c]
            tds = [c for c in tds if c]
            if len(ths) == 1 and tds:
                specs.append(SpecEntry(label=ths[0].rstrip(":"), value=tds[0], source="html"))
                container_seen = True
            elif spec_table and len(tds) >= 2:
                specs.append(SpecEntry(label=tds[0].rstrip(":"), value=tds[1], source="html"))
                container_seen = True
    # JSON-LD additionalProperty (if present) is authoritative when HTML is empty.
    return specs, container_seen


def _jsonld_specs(product: dict) -> list[SpecEntry]:
    specs = []
    raw = product.get("additionalProperty") or []
    if isinstance(raw, dict):
        raw = [raw]
    for item in raw:
        if isinstance(item, dict) and item.get("name") and item.get("value") is not None:
            specs.append(
                SpecEntry(label=str(item["name"]), value=str(item["value"]), unit=_text(item.get("unitText")), source="jsonld")
            )
    return specs


def _breadcrumb_path(graphs: list[dict]) -> str | None:
    for graph in graphs:
        if str(graph.get("@type")) != "BreadcrumbList":
            continue
        names = []
        for element in graph.get("itemListElement") or []:
            if isinstance(element, dict):
                name = _text(element.get("name")) or _text(element.get("item"))
                if name:
                    names.append(name)
        if names:
            return " > ".join(names)
    return None


def _variant_from_json(item: dict) -> VariantData | None:
    sku = item.get("sku")
    if isinstance(sku, list):
        sku = sku[0] if sku else None
    sku = _text(sku)
    offers = item.get("offers")
    if isinstance(offers, list):
        offers = offers[0] if offers else {}
    offers = offers or {}
    name = display_text(item.get("name"))
    image = item.get("image")
    if isinstance(image, list):
        image = image[0] if image else None
    return VariantData(
        variant_sku=sku or "",
        name=name,
        price=_price(offers.get("price")),
        currency=_text(offers.get("priceCurrency")),
        availability=_availability(offers.get("availability")),
        pack_size=parse_pack_size(name),
        image_url=_text(image),
        source="jsonld",
    )


def extract_product(page: str, url: str, *, now: datetime | None = None) -> RawProduct:
    now = now or datetime.now(timezone.utc)
    tree = lxml_html.fromstring(page)
    graphs = parse_jsonld(page)
    product = find_product_jsonld(graphs) or {}

    canonical = None
    for node in tree.xpath('//link[@rel="canonical"]/@href'):
        canonical = canonicalize_product_url(node)
        if canonical:
            break
    canonical = canonical or canonicalize_product_url(url)
    source_url = url

    name = display_text(product.get("name"))
    if not name:
        h1 = normalize_space(tree.xpath("string(//h1)"))
        name = h1

    brand = display_text(product.get("brand"))
    group_sku = _text(product.get("productGroupID") or product.get("sku"))
    category = _text(product.get("category")) or _breadcrumb_path(graphs)

    description = display_text(product.get("description"))
    description_source = "jsonld" if description else None
    if not description:
        for xpath in (
            'string(//*[@itemprop="description"])',
            'string(//*[contains(@class,"product-description")])',
            'string(//meta[@name="description"]/@content)',
        ):
            candidate = normalize_space(tree.xpath(xpath))
            if candidate:
                description = candidate
                description_source = "html"
                break

    images: list[str] = []
    raw_images = product.get("image")
    if isinstance(raw_images, dict):
        raw_images = [raw_images]
    if isinstance(raw_images, list):
        for image in raw_images:
            value = _text(image)
            if value:
                images.append(value)
    for node in tree.xpath('//meta[@property="og:image"]/@content'):
        value = _text(node)
        if value and value not in images:
            images.append(value)
    seen_images = []
    for image in images:
        if image and image not in seen_images:
            seen_images.append(image)
    images = seen_images

    variants: list[VariantData] = []
    raw_variants = product.get("hasVariant") or []
    if isinstance(raw_variants, dict):
        raw_variants = [raw_variants]
    for item in raw_variants:
        if isinstance(item, dict):
            variant = _variant_from_json(item)
            if variant and variant.variant_sku:
                variants.append(variant)

    offers = product.get("offers")
    if isinstance(offers, list):
        offers = offers[0] if offers else {}
    offers = offers or {}
    group_price = _price(offers.get("price"))
    currency = _text(offers.get("priceCurrency"))
    availability = _availability(offers.get("availability"))

    if not variants and (group_sku or offers):
        sku = group_sku or _text(offers.get("sku"))
        if sku:
            variants.append(
                VariantData(
                    variant_sku=sku,
                    name=display_text(offers.get("name")) or name,
                    price=group_price,
                    currency=currency,
                    availability=availability,
                    pack_size=parse_pack_size(name, description),
                    image_url=images[0] if images else None,
                    source="jsonld_product",
                )
            )

    variant_prices = [v.price for v in variants if v.price is not None]
    price_min = min(variant_prices) if variant_prices else group_price
    price_max = max(variant_prices) if variant_prices else group_price
    price_source = "jsonld_variants" if variant_prices else ("jsonld_offer" if group_price is not None else None)

    if not currency:
        for variant in variants:
            if variant.currency:
                currency = variant.currency
                break
    # The ProductGroup node usually has no group offer; derive a group-level
    # availability only when the variant set is unambiguous.
    if availability == "unknown" and variants:
        known = {v.availability for v in variants if v.availability != "unknown"}
        if known == {"in_stock"}:
            availability = "in_stock"
        elif known == {"out_of_stock"}:
            availability = "out_of_stock"
    if price_min is None:
        meta_price = tree.xpath('string(//meta[@property="product:price:amount"]/@content)')
        price_min = price_max = _price(meta_price)
        if price_min is not None:
            price_source = "html_meta"

    # Group-level pack evidence comes only from group text; per-variant pack
    # values stay on their variant and are aggregated later only if identical
    # (FR-08: never borrow one variant's count for the whole group).
    pack_size = parse_pack_size(name, description)

    specs = _jsonld_specs(product)
    html_specs, spec_container_seen = _html_specs(tree)
    if html_specs:
        specs.extend(html_specs)

    alternatives: list[AlternativeEntry] = []
    recommendation_containers = tree.xpath(
        '//*[@id="relatedProducts" or @id="trendItems" or @id="frequentlyBoughtTogether"]'
    )
    for container in recommendation_containers:
        for anchor in container.xpath(".//a[contains(@href,'/product/')]"):
            link = canonicalize_product_url(anchor.get("href") or "", base=url)
            if link:
                alternatives.append(
                    AlternativeEntry(
                        url=link,
                        title=_anchor_title(anchor),
                        relation="related",
                        source="html",
                    )
                )
    # de-duplicate
    seen_links = set()
    unique_alternatives = []
    for entry in alternatives:
        if entry.url not in seen_links:
            seen_links.add(entry.url)
            unique_alternatives.append(entry)
    alternatives = unique_alternatives
    if alternatives:
        recommendation_status = "found"
    elif recommendation_containers:
        # Containers are filled by client-side recommendation widgets. Until a
        # bounded browser attempt runs, the honest status is not_attempted;
        # only the enrichment pass may downgrade it to failed/not_present.
        recommendation_status = "not_attempted"
    else:
        recommendation_status = "not_present"

    fields: dict[str, FieldObservation] = {}
    fields["name"] = _observed(FieldStatus.OBSERVED, "jsonld" if product.get("name") else "html")
    fields["brand"] = _observed(FieldStatus.OBSERVED if brand else FieldStatus.MISSING, "jsonld")
    fields["sku"] = _observed(FieldStatus.OBSERVED if group_sku else FieldStatus.MISSING, "jsonld")
    fields["category_hierarchy"] = _observed(
        FieldStatus.OBSERVED if category else FieldStatus.MISSING, "jsonld"
    )
    fields["product_url"] = _observed(FieldStatus.OBSERVED if canonical else FieldStatus.FAILED, "html")
    fields["price"] = _observed(
        FieldStatus.OBSERVED if price_min is not None else FieldStatus.MISSING, price_source
    )
    fields["unit_pack"] = _observed(
        FieldStatus.OBSERVED if pack_size else FieldStatus.MISSING, "name_text"
    )
    variant_availability = any(v.availability != "unknown" for v in variants)
    fields["availability"] = _observed(
        FieldStatus.OBSERVED
        if availability != "unknown" or variant_availability
        else FieldStatus.MISSING,
        "jsonld_variants" if variant_availability else "jsonld",
        None if availability != "unknown" else "variant_level_only",
    )
    fields["description"] = _observed(
        FieldStatus.OBSERVED if description else FieldStatus.MISSING, description_source
    )
    if specs:
        fields["specifications"] = _observed(FieldStatus.OBSERVED, specs[0].source)
    elif spec_container_seen:
        fields["specifications"] = _observed(FieldStatus.NOT_PRESENT, "html", "container_present_but_empty")
    else:
        fields["specifications"] = _observed(FieldStatus.NOT_PRESENT, "html", "no_spec_container")
    fields["images"] = _observed(FieldStatus.OBSERVED if images else FieldStatus.MISSING, "jsonld")
    fields["alternatives"] = _observed(
        FieldStatus.OBSERVED
        if alternatives
        else (
            FieldStatus.NOT_ATTEMPTED
            if recommendation_containers
            else FieldStatus.NOT_PRESENT
        ),
        "html",
        None
        if alternatives
        else (
            "dynamic_container_requires_enrichment"
            if recommendation_containers
            else "no_recommendation_container"
        ),
    )

    sources = {}
    for field_name, observation in fields.items():
        if observation.source:
            sources[field_name] = observation.source

    return RawProduct(
        source_url=source_url,
        canonical_url=canonical,
        name=name,
        brand=brand,
        group_sku=group_sku,
        category_path=category,
        description=description,
        price=group_price,
        price_min=price_min,
        price_max=price_max,
        currency=currency or "USD",
        price_source=price_source,
        pack_size=pack_size,
        availability=availability,
        images=images,
        specs=specs,
        alternatives=alternatives,
        variants=variants,
        fields=fields,
        recommendation_status=recommendation_status,
        sources=sources,
    )


# ---------------------------------------------------------------------------
# Listing-card parsing shared by the Playwright DOM capture and offline fixtures.
# ---------------------------------------------------------------------------

def parse_listing_cards(page: str, base_url: str) -> tuple[list[CardObservation], bool]:
    """Parse product cards from a rendered/HTML listing page.

    Returns (cards, results_container_seen). Promo cards are cards inside the
    results container that do not expose a valid /product/ link.
    """
    tree = lxml_html.fromstring(page)
    containers = tree.xpath('//*[@id="instant-search-results-container"]')
    container_seen = bool(containers)
    nodes = tree.xpath('//*[@id="instant-search-results-container"]//li[contains(@class,"ais-Hits-item")]')
    if not nodes:
        nodes = tree.xpath('//li[contains(@class,"ais-Hits-item")]')
    cards: list[CardObservation] = []
    for position, node in enumerate(nodes, start=1):
        anchor = node.xpath(".//a[contains(@href,'/product/')]")
        href = anchor[0].get("href") if anchor else None
        canonical = canonicalize_product_url(href or "", base=base_url)
        name = normalize_space(node.xpath('string(.//*[@itemprop="name"])')) or normalize_space(
            node.xpath('string(.//h3)')
        )
        brand = normalize_space(node.xpath('string(.//*[contains(@class,"manufacturer-name")])'))
        price_text = normalize_space(
            node.xpath('string(.//*[contains(@class,"price")][not(.//*[contains(@class,"price")])])')
        )
        image = node.xpath(".//img/@src")
        card = CardObservation(
            url=href,
            canonical_url=canonical,
            name=name,
            brand=brand,
            price_text=price_text,
            image_url=image[0] if image else None,
            position=position,
            is_promo=canonical is None,
            reason=None if canonical else ("missing_product_link" if not href else "invalid_product_link"),
        )
        cards.append(card)
    return cards, container_seen
