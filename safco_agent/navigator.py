"""Navigator agent (ADR-0003, ADR-0004, ADR-0009).

Discovery reads the public sitemap. Listing enumeration uses one serial
Playwright browser and the site's own Next control; every request passes a
robots check in a Playwright route handler, so a disallowed URL can never be
sent. If the browser path is unavailable, the same Algolia query the page's
JavaScript issues is used directly (the public search key is embedded in the
page; the API host publishes no robots restrictions).

PDP enrichment is bounded and only runs for a configured sample per category.
"""

from __future__ import annotations

import json
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import urlsplit

from lxml import html as lxml_html

from .config import CrawlConfig
from .extract import parse_jsonld
from .fetch import FetchClient
from .models import (
    CardObservation,
    CategoryEnumeration,
    CategoryRef,
    PageObservation,
)
from .storage import Storage
from .util import (
    Clock,
    canonicalize_product_url,
    normalize_space,
    parse_price_text,
    scrub_url,
)

CATEGORY_SITEMAP_HINT = "catalog.xml"
PRODUCTS_SITEMAP_HINT = "products.xml"
ALGOLIA_QUERY_RE = re.compile(r"(\d+)\s*of\s*(\d+)", re.I)


def _xml_locs(text: str) -> list[str]:
    try:
        root = ET.fromstring(text.encode("utf-8"))
    except ET.ParseError:
        return []
    return [node.text.strip() for node in root.iter() if node.tag.endswith("loc") and node.text]


def extract_algolia_config(page: str) -> dict | None:
    app = re.search(r'"applicationId"\s*:\s*"([^"]+)"', page)
    index = re.search(r'"indexName"\s*:\s*"([^"]+)"', page)
    key = re.search(r'"apiKey"\s*:\s*"([^"]+)"', page)
    if not (app and index and key):
        return None
    return {
        "application_id": app.group(1),
        "index": index.group(1) + "_products",
        "api_key": key.group(1),
        "host": f"{app.group(1).lower()}-dsn.algolia.net",
    }


def category_facet_path(page: str, fallback_name: str) -> str:
    graphs = parse_jsonld(page)
    for graph in graphs:
        if str(graph.get("@type")) != "BreadcrumbList":
            continue
        names = []
        for element in graph.get("itemListElement") or []:
            if isinstance(element, dict):
                name = element.get("name")
                if name:
                    names.append(str(name).strip())
        if names and names[0].lower().startswith("dental supplies"):
            return " /// ".join(names)
    return f"Dental Supplies /// {fallback_name}"


@dataclass
class Discovery:
    sitemap_index: list[str] = field(default_factory=list)
    category_urls: list[str] = field(default_factory=list)
    product_url_count: int = 0
    targets: list[CategoryRef] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)

    def report(self) -> dict:
        return {
            "sitemap_index": self.sitemap_index,
            "categories_discovered": len(self.category_urls),
            "products_in_sitemap": self.product_url_count,
            "targets": [
                {"category_id": c.category_id, "url": c.url, "name": c.name, "path": c.path}
                for c in self.targets
            ],
            "failures": self.failures,
        }


class Navigator:
    def __init__(
        self,
        config: CrawlConfig,
        clock: Clock,
        fetch_client: FetchClient,
        storage: Storage,
        run_id: str,
    ) -> None:
        self.config = config
        self.clock = clock
        self.fetch = fetch_client
        self.storage = storage
        self.run_id = run_id

    # ------------------------------------------------------------- discovery
    def discover(self) -> Discovery:
        result = Discovery()
        index = self.fetch.fetch(
            "discovery", "https://www.safcodental.com/sitemap.xml", "discovery"
        )
        if not index.ok or not index.text:
            result.failures.append(f"sitemap_index:{index.outcome}:{index.reason}")
            return result
        result.sitemap_index = _xml_locs(index.text)
        category_url = next((u for u in result.sitemap_index if u.endswith(CATEGORY_SITEMAP_HINT)), None)
        products_url = next((u for u in result.sitemap_index if u.endswith(PRODUCTS_SITEMAP_HINT)), None)
        if category_url:
            response = self.fetch.fetch("discovery", category_url, "discovery")
            if response.ok and response.text:
                result.category_urls = _xml_locs(response.text)
            else:
                result.failures.append(f"catalog_sitemap:{response.outcome}:{response.reason}")
        if products_url:
            response = self.fetch.fetch("discovery", products_url, "discovery")
            if response.ok and response.text:
                result.product_url_count = len(_xml_locs(response.text))
            else:
                result.failures.append(f"products_sitemap:{response.outcome}:{response.reason}")

        by_url = {url.rstrip("/"): url for url in result.category_urls}
        for target in self.config.categories:
            wanted = target.url.rstrip("/")
            matched = by_url.get(wanted)
            category_id = wanted.rsplit("/", 1)[-1]
            if not matched:
                result.failures.append(f"target_not_in_sitemap:{target.url}")
            path = None
            for known in result.category_urls:
                if known.rstrip("/") == wanted:
                    path = None
                    break
            result.targets.append(
                CategoryRef(
                    category_id=category_id,
                    url=target.url,
                    name=target.name,
                    path=path,
                    level=2,
                    parent_url="https://www.safcodental.com/catalog",
                    discovered_from="sitemap" if matched else "config_fallback",
                )
            )
        return result

    # ------------------------------------------------------------ enumeration
    def enumerate(self, categories: list[CategoryRef]) -> dict[str, CategoryEnumeration]:
        results: dict[str, CategoryEnumeration] = {}
        if self.config.strategy in ("auto", "playwright"):
            try:
                results = self._enumerate_playwright(categories)
            except Exception as exc:
                self.storage.add_event(
                    self.run_id,
                    "phase",
                    status="playwright_unavailable",
                    reason=f"{type(exc).__name__}: {exc}",
                    now=self.clock.now(),
                )
                results = {}
        if self.config.strategy == "api":
            results = {}
        for category in categories:
            if category.category_id in results and results[category.category_id].pages:
                continue
            if self.config.strategy == "playwright":
                results[category.category_id] = CategoryEnumeration(
                    category=category,
                    strategy="playwright",
                    failures=["playwright_failed"],
                )
                continue
            results[category.category_id] = self._enumerate_api(category)
        return results

    # -- Playwright -------------------------------------------------------
    def _enumerate_playwright(self, categories: list[CategoryRef]) -> dict[str, CategoryEnumeration]:
        from playwright.sync_api import sync_playwright

        results: dict[str, CategoryEnumeration] = {}
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            context = browser.new_context(
                user_agent=self.config.run.user_agent,
                viewport={"width": 1440, "height": 900},
            )
            for category in categories:
                try:
                    results[category.category_id] = self._enumerate_one(context, category)
                except Exception as exc:
                    results[category.category_id] = CategoryEnumeration(
                        category=category,
                        strategy="playwright",
                        failures=[f"playwright_error:{type(exc).__name__}:{exc}"],
                    )
            context.close()
            browser.close()
        return results

    def _enumerate_one(self, context, category: CategoryRef) -> CategoryEnumeration:
        from playwright.sync_api import TimeoutError as PlaywrightTimeout

        result = CategoryEnumeration(category=category, strategy="playwright")
        checks = self.robots_check(category.url)
        if not checks.allowed:
            result.failures.append(f"robots_denied:{checks.reason}")
            return result
        page = context.new_page()
        captures: list[dict] = []
        denied: list[dict] = []
        allowed_count = 0

        def route_handler(route, request):
            nonlocal allowed_count
            url = request.url
            if url.startswith(("data:", "blob:", "about:")):
                route.continue_()
                return
            check = self.fetch.robots.check(url)
            if check.allowed:
                allowed_count += 1
                route.continue_()
            else:
                denied.append({"url": scrub_url(url), "reason": check.reason})
                route.abort()

        def on_response(response):
            if "/1/indexes/" not in response.url:
                return
            try:
                payload = response.json()
            except Exception:
                return
            entries = []
            if isinstance(payload, dict) and "results" in payload:
                # The first query in the batch is the category listing; later
                # entries are recommendation/analytics queries over the whole
                # catalog and must not drive pagination state.
                entries = (payload.get("results") or [])[:1]
            elif isinstance(payload, dict):
                entries = [payload]
            for entry in entries:
                index = str(entry.get("index") or "")
                if not index.endswith("_products") or "ordered" in index:
                    continue
                captures.append(
                    {
                        "url": scrub_url(response.url),
                        "status": response.status,
                        "page": entry.get("page"),
                        "nb_pages": entry.get("nbPages"),
                        "nb_hits": entry.get("nbHits"),
                        "hits": len(entry.get("hits") or []),
                    }
                )

        page.route("**/*", route_handler)
        page.on("response", on_response)
        self.acquire(category.url)
        try:
            page.goto(category.url, wait_until="domcontentloaded", timeout=int(self.config.run.browser_timeout_seconds * 1000))
            try:
                page.wait_for_selector(
                    "#instant-search-results-container li.ais-Hits-item", timeout=60000
                )
            except PlaywrightTimeout:
                page.wait_for_selector("li[class*='ais-Hits-item']", timeout=30000)
            page.wait_for_timeout(1800)
        except Exception as exc:
            result.failures.append(f"page_load:{type(exc).__name__}:{exc}")
            page.close()
            return result

        # Subcategory clues and path from server-rendered JSON-LD.
        try:
            content = page.content()
            self._record_subcategories(category, content)
        except Exception:
            content = ""

        self.storage.record_attempt(
            self.run_id,
            "listing",
            scrub_url(category.url),
            1,
            "success",
            status_code=200,
            category_id=category.category_id,
            now=self.clock.now(),
        )
        max_pages = min(self.config.run.max_pages_per_category, 50)
        current = 0
        pages_collected = 0
        latest = None
        logged_pages: set[int] = set()
        while pages_collected < max_pages:
            latest = next((c for c in reversed(captures) if c.get("page") is not None), None)
            if latest:
                current = int(latest["page"])
            range_text, total = self._stats(page)
            cards = self._cards_from_page(page, category.url)
            observation = PageObservation(
                page=current + 1,
                range_text=range_text,
                total_text=total,
                cards=cards,
                algolia_page=latest.get("page") if latest else None,
                algolia_pages=latest.get("nb_pages") if latest else None,
                algolia_hits=latest.get("nb_hits") if latest else None,
                request_urls=[c["url"] for c in captures[-3:]] + [scrub_url(page.url)],
                request_checks=[
                    {"allowed_requests": allowed_count, "denied": list(denied)}
                ],
            )
            result.pages.append(observation)
            if current not in logged_pages:
                logged_pages.add(current)
                self.storage.record_attempt(
                    self.run_id,
                    "listing",
                    latest["url"] if latest else scrub_url(page.url),
                    1,
                    "success" if latest else "failed",
                    status_code=(latest or {}).get("status"),
                    category_id=category.category_id,
                    now=self.clock.now(),
                )
            if total and (result.published_total is None or total > result.published_total):
                result.published_total = total
            nb_pages = latest.get("nb_pages") if latest else None
            if nb_pages:
                result.algolia_pages = nb_pages
            pages_collected += 1

            if nb_pages is not None and current >= nb_pages - 1:
                result.last_page_evidence = f"algolia_page_{current + 1}_of_{nb_pages}"
                break
            next_link = page.locator("[class*='ais-Pagination-item--nextPage'] a")
            if next_link.count() == 0:
                result.last_page_evidence = "next_control_absent"
                break
            if pages_collected >= max_pages:
                result.failures.append("max_pages_reached")
                break
            before_page = current
            before_range = range_text
            self.acquire(category.url)
            try:
                next_link.first.click()
            except Exception as exc:
                result.failures.append(f"next_click_failed:{type(exc).__name__}")
                break
            progressed = False
            for _ in range(30):
                page.wait_for_timeout(500)
                newest = next((c for c in reversed(captures) if c.get("page") is not None), None)
                now_page = int(newest["page"]) if newest else before_page
                now_range, _ = self._stats(page)
                if now_page > before_page or (now_range and now_range != before_range):
                    progressed = True
                    break
            if not progressed:
                result.failures.append("pagination_no_progress")
                result.last_page_evidence = "pagination_stalled"
                break

        page.close()
        if denied:
            self.storage.add_event(
                self.run_id,
                "request",
                status="robots_denied",
                reason="browser_route_blocked",
                category_id=category.category_id,
                payload={"denied": denied[:10]},
                now=self.clock.now(),
            )
        return result

    def _record_subcategories(self, category: CategoryRef, content: str) -> None:
        if not content:
            return
        graphs = parse_jsonld(content)
        for graph in graphs:
            if str(graph.get("@type")) != "ItemList":
                continue
            if "subcategory" not in str(graph.get("@id", "")):
                continue
            entries = []
            for element in graph.get("itemListElement") or []:
                item = element.get("item") if isinstance(element, dict) else None
                if isinstance(item, dict):
                    entries.append(
                        {
                            "name": item.get("name"),
                            "url": item.get("url"),
                        }
                    )
            if entries:
                category.subcategories = entries
        for graph in graphs:
            if str(graph.get("@type")) == "BreadcrumbList":
                names = [
                    str(e.get("name"))
                    for e in graph.get("itemListElement") or []
                    if isinstance(e, dict) and e.get("name")
                ]
                if names:
                    category.path = " > ".join(names)

    @staticmethod
    def _stats(page) -> tuple[str | None, int | None]:
        try:
            texts = page.locator("[class*='ais-Stats']").all_inner_texts()
        except Exception:
            texts = []
        text = next((t.strip() for t in texts if t.strip()), None)
        total = None
        if text:
            match = ALGOLIA_QUERY_RE.search(text)
            if match:
                total = int(match.group(2))
        return text, total

    @staticmethod
    def _cards_from_page(page, base_url: str) -> list[CardObservation]:
        raw = page.evaluate(
            """() => Array.from(document.querySelectorAll("#instant-search-results-container li.ais-Hits-item"))
              .map((li, index) => {
                const a = li.querySelector("a[href*='/product/']");
                const name = li.querySelector("[itemprop='name']");
                const brand = li.querySelector(".manufacturer-name");
                const img = li.querySelector("img");
                const priceNode = li.querySelector("[class*='price']");
                return {
                  index: index,
                  url: a ? a.getAttribute("href") : null,
                  name: name ? name.textContent.trim() : null,
                  brand: brand ? brand.textContent.trim() : null,
                  image: img ? img.getAttribute("src") : null,
                  price: priceNode ? priceNode.textContent.replace(/\\s+/g, " ").trim().slice(0, 80) : null,
                  text: li.innerText ? li.innerText.slice(0, 200) : ""
                };
              })"""
        )
        cards: list[CardObservation] = []
        for entry in raw:
            canonical = canonicalize_product_url(entry.get("url") or "", base=base_url)
            cards.append(
                CardObservation(
                    url=entry.get("url"),
                    canonical_url=canonical,
                    name=normalize_space(entry.get("name")),
                    brand=normalize_space(entry.get("brand")),
                    price_text=normalize_space(entry.get("price")),
                    image_url=entry.get("image"),
                    position=(entry.get("index") or 0) + 1,
                    is_promo=canonical is None,
                    reason=None if canonical else "missing_or_invalid_product_link",
                )
            )
        return cards

    # -- API fallback -----------------------------------------------------
    def _enumerate_api(self, category: CategoryRef) -> CategoryEnumeration:
        result = CategoryEnumeration(category=category, strategy="algolia_api")
        response = self.fetch.fetch("listing", category.url, category.category_id)
        if not response.ok or not response.text:
            result.failures.append(f"listing_fetch:{response.outcome}:{response.reason}")
            return result
        page_html = response.text
        self._record_subcategories(category, page_html)
        config = extract_algolia_config(page_html)
        if not config:
            result.failures.append("algolia_config_missing")
            return result
        facet_path = category_facet_path(page_html, category.name)
        endpoint = f"https://{config['host']}/1/indexes/{config['index']}/query"
        headers = {
            "X-Algolia-Application-Id": config["application_id"],
            "X-Algolia-API-Key": config["api_key"],
            "Content-Type": "application/json",
        }
        page_number = 0
        while page_number < self.config.run.max_pages_per_category:
            body = {
                "query": "",
                "hitsPerPage": 100,
                "page": page_number,
                "facetFilters": [[f"categories.level1:{facet_path}"]],
            }
            query = self.fetch.request_json(
                "listing", endpoint, category.category_id, headers=headers, json_body=body
            )
            if not query.ok or not query.text:
                if page_number == 0:
                    result.failures.append(f"algolia_query:{query.outcome}:{query.reason}")
                    return result
                result.failures.append(f"algolia_page_{page_number}:{query.outcome}")
                break
            try:
                payload = json.loads(query.text)
            except json.JSONDecodeError:
                result.failures.append(f"algolia_bad_json:{page_number}")
                break
            hits = payload.get("hits") or []
            cards: list[CardObservation] = []
            for index, hit in enumerate(hits, start=1):
                canonical = canonicalize_product_url(hit.get("url") or hit.get("family_url") or "", base=category.url)
                price_text = None
                price = hit.get("price")
                if isinstance(price, dict):
                    for value in price.values():
                        if isinstance(value, dict):
                            price_text = value.get("default_formated") or value.get("default")
                            break
                cards.append(
                    CardObservation(
                        url=hit.get("url") or hit.get("family_url"),
                        canonical_url=canonical,
                        name=normalize_space(hit.get("family_title") or hit.get("name")),
                        brand=normalize_space(hit.get("manufacturer_name")),
                        price_text=str(price_text) if price_text is not None else None,
                        image_url=hit.get("thumbnail_url") or hit.get("image_url"),
                        position=index,
                        is_promo=canonical is None,
                        reason=None if canonical else "missing_or_invalid_product_link",
                    )
                )
            result.published_total = payload.get("nbHits")
            result.algolia_pages = payload.get("nbPages")
            result.pages.append(
                PageObservation(
                    page=page_number + 1,
                    range_text=f"Items {page_number * 100 + 1}-{page_number * 100 + len(hits)} of {payload.get('nbHits')}",
                    total_text=payload.get("nbHits"),
                    cards=cards,
                    algolia_page=page_number,
                    algolia_pages=payload.get("nbPages"),
                    algolia_hits=payload.get("nbHits"),
                    request_urls=[scrub_url(endpoint)],
                    request_checks=[],
                )
            )
            if page_number + 1 >= (payload.get("nbPages") or 1):
                result.last_page_evidence = f"algolia_page_{page_number + 1}_of_{payload.get('nbPages')}"
                break
            page_number += 1
            self.acquire(endpoint)
        return result

    # ------------------------------------------------------------ enrichment
    def enrich(self, entries: list[tuple[str, str]]) -> dict[str, dict]:
        """Browser enrichment for a bounded sample. Returns url -> observation."""
        if not self.config.enrichment.enabled or not entries:
            return {}
        from playwright.sync_api import sync_playwright

        observations: dict[str, dict] = {}
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            context = browser.new_context(
                user_agent=self.config.run.user_agent,
                viewport={"width": 1440, "height": 900},
            )
            route_denied: list[dict] = []

            for url, category_id in entries:
                page = context.new_page()

                def route_handler(route, request):
                    if request.url.startswith(("data:", "blob:", "about:")):
                        route.continue_()
                        return
                    check = self.fetch.robots.check(request.url)
                    if check.allowed:
                        route.continue_()
                    else:
                        route_denied.append({"url": scrub_url(request.url), "reason": check.reason})
                        route.abort()

                page.route("**/*", route_handler)
                self.acquire(url)
                started = time.monotonic()
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=int(self.config.run.browser_timeout_seconds * 1000))
                    page.wait_for_timeout(self.config.enrichment.page_wait_ms)
                    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                    page.wait_for_timeout(self.config.enrichment.scroll_wait_ms)
                    data = page.evaluate(
                        """() => {
                          const specs = [];
                          document.querySelectorAll("#product-details .table-row, #product-details dl .table-row").forEach(row => {
                            const label = row.querySelector("dt");
                            const value = row.querySelector("dd");
                            if (label && value && label.innerText.trim() && value.innerText.trim()) {
                              specs.push({label: label.innerText.trim(), value: value.innerText.trim()});
                            }
                          });
                          const ids = ["relatedProducts", "trendItems", "frequentlyBoughtTogether"];
                          const alternatives = [];
                          const containers = {};
                          ids.forEach(id => {
                            const el = document.getElementById(id);
                            containers[id] = !!el;
                            if (el) {
                              el.querySelectorAll("a[href*='/product/']").forEach(a => {
                                alternatives.push({url: a.href, title: (a.innerText || "").trim().slice(0, 120)});
                              });
                            }
                          });
                          return {
                            specs,
                            alternatives,
                            containers,
                            title: document.title,
                            challenge: /just a moment|attention required|access denied|captcha/i.test((document.body.innerText || "").slice(0, 4000))
                          };
                        }"""
                    )
                    duration = int((time.monotonic() - started) * 1000)
                    if data.get("challenge"):
                        status = "failed"
                        reason = "challenge_page"
                    elif data["alternatives"]:
                        status = "found"
                        reason = None
                    elif any(data["containers"].values()):
                        status = "failed"
                        reason = "container_present_after_bounded_wait"
                    else:
                        status = "not_present"
                        reason = "no_recommendation_container"
                    observations[url] = {
                        "specs": data.get("specs") or [],
                        "alternatives": data.get("alternatives") or [],
                        "recommendation_status": status,
                        "reason": reason,
                        "duration_ms": duration,
                        "category_id": category_id,
                    }
                    self.storage.add_event(
                        self.run_id,
                        "enrichment",
                        status=status,
                        reason=reason,
                        category_id=category_id,
                        url_scrubbed=scrub_url(url),
                        payload={"duration_ms": duration, "specs": len(data.get("specs") or []), "alternatives": len(data.get("alternatives") or [])},
                        now=self.clock.now(),
                    )
                except Exception as exc:
                    observations[url] = {
                        "specs": [],
                        "alternatives": [],
                        "recommendation_status": "failed",
                        "reason": f"{type(exc).__name__}",
                        "duration_ms": int((time.monotonic() - started) * 1000),
                        "category_id": category_id,
                    }
                finally:
                    page.close()
            context.close()
            browser.close()
        if route_denied:
            self.storage.add_event(
                self.run_id,
                "request",
                status="robots_denied",
                reason="enrichment_route_blocked",
                payload={"denied": route_denied[:10]},
                now=self.clock.now(),
            )
        return observations

    # --------------------------------------------------------------- helpers
    def acquire(self, url: str) -> None:
        self.fetch.limiter.acquire(FetchClient.host_of(url))

    def robots_check(self, url: str):
        return self.fetch.robots.check(url)
