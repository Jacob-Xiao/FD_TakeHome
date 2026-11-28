"""Navigator agent (ADR-0003, ADR-0004, ADR-0009).

Discovery reads the public sitemap. Listing enumeration loads the query-free
first page of the target parent category and of each subcategory; Next and all
other pagination URLs are refused before send (ADR-0003). Playwright requests
pass a robots check in a route handler; the server fallback applies the same
checks in ``FetchClient``.

PDP enrichment is bounded by configuration: ``sample`` (default) attempts a
small per-category sample, ``full`` attempts every compliant unique PDP.
"""

from __future__ import annotations

import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .config import CrawlConfig
from .extract import ListingPayload, parse_listing_payload
from .fetch import FetchClient
from .models import (
    CardObservation,
    CategoryEnumeration,
    CategoryRef,
    PageObservation,
)
from .storage import Storage
from .util import Clock, is_pagination_url, scrub_url

CATEGORY_SITEMAP_HINT = "catalog.xml"
PRODUCTS_SITEMAP_HINT = "products.xml"
ALGOLIA_QUERY_RE = re.compile(r"(\d+)\s*of\s*(\d+)", re.I)


def _xml_locs(text: str) -> list[str]:
    try:
        root = ET.fromstring(text.encode("utf-8"))
    except ET.ParseError:
        return []
    return [node.text.strip() for node in root.iter() if node.tag.endswith("loc") and node.text]


@dataclass
class Discovery:
    sitemap_index: list[str] = field(default_factory=list)
    category_urls: list[str] = field(default_factory=list)
    product_urls: list[str] = field(default_factory=list)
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
        self.deadline_mono: float | None = None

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
                product_locs = _xml_locs(response.text)
                result.product_urls = product_locs
                result.product_url_count = len(product_locs)
            else:
                result.failures.append(f"products_sitemap:{response.outcome}:{response.reason}")

        by_url = {url.rstrip("/"): url for url in result.category_urls}
        for target in self.config.categories:
            wanted = target.url.rstrip("/")
            matched = by_url.get(wanted)
            category_id = wanted.rsplit("/", 1)[-1]
            if not matched:
                result.failures.append(f"target_not_in_sitemap:{target.url}")
            # The sitemap exposes URLs only, not hierarchy. Do not invent a
            # path here: listing-mode rows keep it empty and the report counts
            # them as category_path_unresolved (FR-32). A reverse scan replaces
            # it with the PDP-observed path.
            path = None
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
            results[category.category_id] = self._enumerate_server(category)
        return results

    # -- browser: first page of parent + each subcategory, never Next ------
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
        if is_pagination_url(category.url):
            result.failures.append("pagination_disallowed")
            return result
        checks = self.robots_check(category.url)
        if not checks.allowed:
            result.failures.append(f"robots_denied:{checks.reason}")
            return result
        page = context.new_page()
        denied: list[dict] = []
        pagination_denied: list[str] = []

        def route_handler(route, request):
            request_url = request.url
            if request_url.startswith(("data:", "blob:", "about:")):
                route.continue_()
                return
            if is_pagination_url(request_url):
                pagination_denied.append(scrub_url(request_url))
                denied.append({"url": scrub_url(request_url), "reason": "pagination_disallowed"})
                route.abort()
                return
            check = self.fetch.robots.check(request_url)
            if check.allowed:
                route.continue_()
            else:
                denied.append({"url": scrub_url(request_url), "reason": check.reason})
                route.abort()

        page.route("**/*", route_handler)
        observations: list[PageObservation] = []
        parent_cards: list[CardObservation] = []
        published_total: int | None = None
        pagination_reasons: list[str] = []

        def load_listing(url: str, label: str, page_number: int) -> tuple[PageObservation | None, "ListingPayload"]:
            nonlocal published_total
            if is_pagination_url(url):
                result.failures.append(f"pagination_disallowed:{url}")
                return None, ListingPayload()
            started = time.monotonic()
            # ADR-0009 v1.10: Playwright route handlers do not see server-side
            # redirect hops (verified against a controlled receiver), so the
            # chain is resolved through the HTTP policy client first and the
            # browser only loads the verified destination.
            preflight = self.fetch.fetch("listing", url, category.category_id)
            if not preflight.ok:
                result.failures.append(
                    f"page_preflight:{label}:{preflight.outcome}:{preflight.reason}"
                )
                return None, ListingPayload()
            target_url = preflight.final_url or url
            self.acquire(target_url)
            try:
                page.goto(target_url, wait_until="domcontentloaded", timeout=int(self.config.run.browser_timeout_seconds * 1000))
                try:
                    page.wait_for_selector("[class*='ais-Stats']", timeout=15000)
                except PlaywrightTimeout:
                    pass
                page.wait_for_timeout(1500)
                violation = self._landing_violation(page.url, target_url)
                if violation:
                    self.storage.record_attempt(
                        self.run_id, "listing", scrub_url(target_url), 1, "failed",
                        reason=f"redirect_unverified:{violation}",
                        duration_ms=int((time.monotonic() - started) * 1000),
                        category_id=category.category_id, now=self.clock.now(),
                    )
                    result.failures.append(f"redirect_unverified:{label}:{violation}")
                    return None, ListingPayload()
                content = page.content()
            except Exception as exc:
                result.failures.append(f"page_load:{label}:{type(exc).__name__}:{exc}")
                self.storage.record_attempt(
                    self.run_id, "listing", scrub_url(target_url), 1, "failed",
                    reason=f"{type(exc).__name__}", duration_ms=int((time.monotonic() - started) * 1000),
                    category_id=category.category_id, now=self.clock.now(),
                )
                return None, ListingPayload()
            payload = parse_listing_payload(content, target_url)
            range_text, total = self._stats(page)
            if total is None:
                total = payload.itemlist_count
            disallowed = bool(total and total > len(payload.cards))
            if page_number == 1:
                published_total = total
            if disallowed:
                pagination_reasons.append(label)
            observation = PageObservation(
                page=page_number,
                url=url,
                label=label,
                range_text=range_text,
                total_text=total,
                cards=payload.cards,
                dom_anchors=payload.dom_anchors,
                dom_promo=payload.dom_promo,
                pagination_disallowed=disallowed,
                request_urls=[scrub_url(page.url)],
                request_checks=[{"denied": list(denied)}],
            )
            self.storage.record_attempt(
                self.run_id, "listing", scrub_url(url), 1,
                "success" if payload.cards else "failed",
                reason=None if payload.cards else "no_itemlist",
                duration_ms=int((time.monotonic() - started) * 1000),
                category_id=category.category_id, now=self.clock.now(),
            )
            return observation, payload

        parent_obs, parent_payload = load_listing(category.url, "parent", 1)
        if parent_obs is not None:
            observations.append(parent_obs)
            parent_cards = parent_payload.cards
            category.subcategories = parent_payload.subcategories
            if parent_payload.category_path:
                category.path = parent_payload.category_path
        else:
            page.close()
            result.failures.append("parent_page_missing")
            return result

        slots, truncated = self._subcategory_slots(parent_payload.subcategories)
        for index, subcategory in slots:
            sub_obs, _ = load_listing(
                subcategory["url"], subcategory.get("name") or f"subcategory-{index}", index
            )
            if sub_obs is not None:
                observations.append(sub_obs)
        if truncated:
            result.failures.append("max_pages_reached")

        page.close()
        if pagination_denied:
            self.storage.add_event(
                self.run_id,
                "phase",
                status="pagination_disallowed",
                reason="next_navigation_blocked",
                category_id=category.category_id,
                payload={"denied": pagination_denied[:10]},
                now=self.clock.now(),
            )
        seen: set[str] = set()
        for observation in observations:
            for card in observation.cards:
                if card.canonical_url:
                    seen.add(card.canonical_url)
        result.pages = observations
        result.compliant_total = len(seen)
        result.published_total = published_total
        result.pagination_disallowed = bool(pagination_reasons)
        result.pagination_reasons = pagination_reasons
        result.last_page_evidence = (
            "pagination_disallowed" if pagination_reasons else "compliant_first_pages"
        )
        if not parent_cards:
            result.failures.append("parent_itemlist_empty")
        return result

    # -- server HTML fallback: JSON-LD only, no browser -------------------
    def _enumerate_server(self, category: CategoryRef) -> CategoryEnumeration:
        result = CategoryEnumeration(category=category, strategy="server")
        observations: list[PageObservation] = []
        pagination_reasons: list[str] = []

        def fetch_listing(url: str, label: str, page_number: int):
            if is_pagination_url(url):
                result.failures.append(f"pagination_disallowed:{url}")
                return None, ListingPayload()
            response = self.fetch.fetch("listing", url, category.category_id)
            if not response.ok or not response.text:
                result.failures.append(f"listing_fetch:{label}:{response.outcome}:{response.reason}")
                return None, ListingPayload()
            payload = parse_listing_payload(response.text, url)
            disallowed = payload.itemlist_count == 12 or bool(payload.subcategories)
            if disallowed:
                pagination_reasons.append(label)
            observation = PageObservation(
                page=page_number,
                url=url,
                label=label,
                total_text=None,
                cards=payload.cards,
                dom_anchors=None,
                dom_promo=0,
                pagination_disallowed=disallowed,
                request_urls=[scrub_url(url)],
            )
            return observation, payload

        parent_obs, parent_payload = fetch_listing(category.url, "parent", 1)
        if parent_obs is None:
            return result
        observations.append(parent_obs)
        category.subcategories = parent_payload.subcategories
        if parent_payload.category_path:
            category.path = parent_payload.category_path
        slots, truncated = self._subcategory_slots(parent_payload.subcategories)
        for index, subcategory in slots:
            sub_obs, _ = fetch_listing(
                subcategory["url"], subcategory.get("name") or f"subcategory-{index}", index
            )
            if sub_obs is not None:
                observations.append(sub_obs)
        if truncated:
            result.failures.append("max_pages_reached")
        seen: set[str] = set()
        for observation in observations:
            for card in observation.cards:
                if card.canonical_url:
                    seen.add(card.canonical_url)
        result.pages = observations
        result.compliant_total = len(seen)
        result.published_total = None
        result.pagination_disallowed = bool(pagination_reasons)
        result.pagination_reasons = pagination_reasons or ["pagination_total_unknown"]
        result.last_page_evidence = "pagination_disallowed"
        if not parent_payload.cards:
            result.failures.append("parent_itemlist_empty")
        return result

    def _subcategory_slots(self, subcategories: list[dict]) -> tuple[list[tuple[int, dict]], bool]:
        """First-page slots allowed by ``max_pages_per_category``.

        The parent category occupies slot 1; subcategories start at slot 2.
        The value is a per-target-category cap on visited first pages, so
        ``1`` visits only the parent and ``2`` adds the first subcategory.
        """
        limit = max(1, int(self.config.run.max_pages_per_category or 1))
        usable = [subcategory for subcategory in subcategories if subcategory.get("url")]
        selected = usable[: max(0, limit - 1)]
        return list(enumerate(selected, start=2)), len(usable) > len(selected)

    @staticmethod
    def _stats(page) -> tuple[str | None, int | None]:
        try:
            texts = page.locator("[class*='ais-Stats']").all_inner_texts()
        except Exception:
            texts = []
        text = next((value.strip() for value in texts if value.strip()), None)
        total = None
        if text:
            match = ALGOLIA_QUERY_RE.search(text)
            if match:
                total = int(match.group(2))
        return text, total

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
                if self.deadline_mono is not None and self.clock.monotonic() >= self.deadline_mono:
                    observations[url] = {
                        "specs": [],
                        "alternatives": [],
                        "recommendation_status": "not_attempted",
                        "reason": "budget",
                        "duration_ms": 0,
                        "category_id": category_id,
                    }
                    continue
                # ADR-0009 v1.10: resolve the redirect chain through the HTTP
                # policy client before the browser loads anything; route
                # handlers cannot see server-side redirect hops.
                preflight = self.fetch.fetch("enrichment", url, category_id)
                if not preflight.ok:
                    observations[url] = {
                        "specs": [],
                        "alternatives": [],
                        "recommendation_status": "failed",
                        "reason": f"preflight:{preflight.outcome}:{preflight.reason}",
                        "duration_ms": 0,
                        "category_id": category_id,
                    }
                    self.storage.record_attempt(
                        self.run_id, "enrichment", scrub_url(url), 1, "failed",
                        reason=f"preflight:{preflight.reason}", duration_ms=0,
                        category_id=category_id, now=self.clock.now(),
                    )
                    continue
                target_url = preflight.final_url or url
                page = context.new_page()

                def route_handler(route, request):
                    if request.url.startswith(("data:", "blob:", "about:")):
                        route.continue_()
                        return
                    if is_pagination_url(request.url):
                        route_denied.append({"url": scrub_url(request.url), "reason": "pagination_disallowed"})
                        route.abort()
                        return
                    check = self.fetch.robots.check(request.url)
                    if check.allowed:
                        route.continue_()
                    else:
                        route_denied.append({"url": scrub_url(request.url), "reason": check.reason})
                        route.abort()

                page.route("**/*", route_handler)
                self.acquire(target_url)
                started = time.monotonic()
                try:
                    page.goto(target_url, wait_until="domcontentloaded", timeout=int(self.config.run.browser_timeout_seconds * 1000))
                    violation = self._landing_violation(page.url, target_url)
                    if violation:
                        observations[url] = {
                            "specs": [],
                            "alternatives": [],
                            "recommendation_status": "failed",
                            "reason": f"redirect_unverified:{violation}",
                            "duration_ms": int((time.monotonic() - started) * 1000),
                            "category_id": category_id,
                        }
                        self.storage.record_attempt(
                            self.run_id, "enrichment", scrub_url(target_url), 1, "failed",
                            reason=f"redirect_unverified:{violation}",
                            duration_ms=observations[url]["duration_ms"],
                            category_id=category_id, now=self.clock.now(),
                        )
                        continue
                    page.wait_for_timeout(self.config.enrichment.page_wait_ms)
                    for _ in range(max(0, self.config.enrichment.scroll_steps)):
                        page.evaluate(
                            f"window.scrollBy(0, {int(self.config.enrichment.scroll_step_px)})"
                        )
                        page.wait_for_timeout(self.config.enrichment.scroll_wait_ms)
                    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                    page.wait_for_timeout(500)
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
                                const img = a.querySelector("img");
                                const title = ((a.innerText || "").trim()
                                  || ((img && img.alt) || "").trim()
                                  || (a.getAttribute("aria-label") || "").trim()).slice(0, 120);
                                alternatives.push({url: a.href, title});
                              });
                            }
                          });
                          document.querySelectorAll("[id*='recommend'] a[href*='/product/']").forEach(a => {
                            const img = a.querySelector("img");
                            const title = ((a.innerText || "").trim()
                              || ((img && img.alt) || "").trim()
                              || (a.getAttribute("aria-label") || "").trim()).slice(0, 120);
                            alternatives.push({url: a.href, title});
                            containers["recommend_blocks"] = true;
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
                    attempt_outcome = (
                        "success" if status in ("found", "not_present")
                        else ("blocked" if reason == "challenge_page" else "failed")
                    )
                    self.storage.record_attempt(
                        self.run_id, "enrichment", scrub_url(url), 1, attempt_outcome,
                        reason=reason, duration_ms=duration, category_id=category_id,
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
                    self.storage.record_attempt(
                        self.run_id, "enrichment", scrub_url(url), 1, "failed",
                        reason=f"{type(exc).__name__}",
                        duration_ms=observations[url]["duration_ms"],
                        category_id=category_id, now=self.clock.now(),
                    )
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

    def _landing_violation(self, landed: str, expected: str) -> str | None:
        """Fail closed when the browser landed on an unverified destination."""
        if self._url_key(landed) == self._url_key(expected):
            return None
        if FetchClient.host_of(landed) != FetchClient.host_of(expected):
            return "cross_host_redirect"
        return "unverified_destination"

    @staticmethod
    def _url_key(url: str) -> tuple[str, str, int | None, str, str]:
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        port = parts.port
        if port is None:
            port = 443 if scheme == "https" else 80 if scheme == "http" else None
        path = parts.path or "/"
        if path != "/":
            path = path.rstrip("/")
        return scheme, (parts.hostname or "").lower(), port, path, parts.query
