"""Orchestrator: wires agents, owns run state and recovery (ADR-0001, ADR-0010)."""

from __future__ import annotations

import json
import math
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from .circuit import CircuitRegistry
from .config import CrawlConfig, load_config
from .degradation import DegradationReducer
from .export import export_run
from .extract import classify, extract_product
from .fetch import FetchClient, RobotsGate
from .models import (
    AlternativeEntry,
    CategoryRef,
    CategoryStatus,
    DegradationLevel,
    FieldObservation,
    FieldStatus,
    ItemStatus,
    PageType,
    ProductRef,
    SpecEntry,
)
from .logschema import OUTCOMES
from .llm import PackLlmClient
from .navigator import Discovery, Navigator
from .runlog import RunLogger
from .storage import Storage
from .util import (
    Clock,
    canonicalize_product_url,
    item_id_for,
    iso,
    parse_iso,
    product_id_for,
    scrub_url,
    target_ref_for,
    utcnow,
)
from .validator import ValidationError, product_from_listing, validate_product

FIELD_NAMES = [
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


@dataclass
class Orchestrator:
    config: CrawlConfig
    clock: Clock = field(default_factory=Clock)
    transport: httpx.BaseTransport | None = None
    navigator: Any | None = None
    fetcher: Any | None = None
    llm: Any | None = None
    stop_after_items: int | None = None
    storage: Storage | None = None

    def __post_init__(self) -> None:
        self.storage = self.storage or Storage(
            self.config.db_file(),
            max_attempt_rows_per_run=self.config.logging.max_attempt_rows_per_run,
        )
        self.robots: RobotsGate | None = None
        self.fetcher_client: Any | None = self.fetcher
        self.navigator_client: Any | None = self.navigator
        self.llm_client: Any | None = self.llm
        self.circuit: CircuitRegistry | None = None
        self.reducer: DegradationReducer | None = None
        self.run_id: str = ""
        self.deadline_wall: datetime = utcnow()
        self.deadline_mono: float = 0.0
        self.enrichment: dict[str, dict] = {}
        self.backfill_queue: dict[str, dict] = {}
        self.started_mono: float = 0.0
        self.detail_started_mono: float | None = None
        self.detail_elapsed: float = 0.0
        self.enrichment_elapsed: float = 0.0
        self.discovery_result: Discovery | None = None
        self.strategies: dict[str, str] = {}
        self.scopes_closed: list[tuple[str, str]] = []
        self.backfill_requeued: int = 0
        self.run_logger: RunLogger | None = None
        self._last_logged_level: int = 0

    # ------------------------------------------------------------------ API
    def crawl(self) -> dict:
        now = self.clock.now()
        self.run_id = self._new_run_id(now)
        budget = self.config.run.run_budget_seconds
        self.deadline_wall = now + timedelta(seconds=budget)
        self.deadline_mono = self.clock.monotonic() + budget
        self.started_mono = self.clock.monotonic()
        self.storage.create_run(
            self.run_id,
            self.config.snapshot(),
            now,
            self.deadline_wall,
            budget,
            self.config.strategy,
        )
        return self._execute(resume=False)

    def resume(self, run_id: str) -> dict:
        row = self.storage.get_run(run_id)
        if not row:
            raise SystemExit(f"run not found: {run_id}")
        snapshot = json.loads(row["config_json"])
        snapshot["project_root"] = self.config.project_root
        self.config = CrawlConfig.model_validate(snapshot)
        self.run_id = run_id
        self.deadline_wall = datetime.fromisoformat(row["deadline_wall"])
        remaining = max(0.0, (self.deadline_wall - self.clock.now()).total_seconds())
        self.deadline_mono = self.clock.monotonic() + remaining
        self.started_mono = self.clock.monotonic() - remaining
        return self._execute(resume=True)

    def plan_only(self) -> dict:
        """Discovery-only full-site plan (FR-19 / AC-09), no product crawl."""
        now = self.clock.now()
        self.run_id = self._new_run_id(now)
        budget = self.config.run.run_budget_seconds
        self.deadline_wall = now + timedelta(seconds=budget)
        self.deadline_mono = self.clock.monotonic() + budget
        self.started_mono = self.clock.monotonic()
        self.storage.create_run(
            self.run_id, self.config.snapshot(), now, self.deadline_wall, budget, "plan"
        )
        self._setup(resume=False)
        try:
            discovery = self._discover()
            plan = self._site_plan(discovery, {}, {"attempts": 0})
            plan["discovered_category_urls"] = discovery.category_urls
            output = self.config.output_path()
            output.mkdir(parents=True, exist_ok=True)
            path = output / "site_plan_discovery.json"
            path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
            self.storage.update_run(self.run_id, status="planned")
            return {"run_id": self.run_id, "site_plan": str(path), "plan": plan}
        finally:
            if self.fetcher_client is not None and hasattr(self.fetcher_client, "close"):
                self.fetcher_client.close()
            if self.robots is not None:
                self.robots.close()
            if self.llm_client is not None and hasattr(self.llm_client, "close"):
                self.llm_client.close()
            if self.run_logger is not None:
                self.run_logger.close()

    # ------------------------------------------------------------- internals
    @staticmethod
    def _new_run_id(now: datetime) -> str:
        return f"{now.strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(3)}"

    def _setup(self, resume: bool) -> None:
        self.run_logger = RunLogger(self.config, self.run_id, self.clock)
        self.robots = RobotsGate(
            self.clock,
            self.config.run.user_agent,
            enabled=self.config.respect_robots,
        )
        self.circuit = CircuitRegistry(self.config.circuit, self.clock)
        if resume:
            self.circuit.load_rows(self.storage.load_circuit_states(self.run_id))
            self.circuit.tick(self.clock.now())
        if self.fetcher_client is None:
            self.fetcher_client = FetchClient(
                self.config,
                self.clock,
                self.storage,
                self.run_id,
                self.robots,
                self.circuit,
                self.deadline_wall,
                transport=self.transport,
                run_logger=self.run_logger,
            )
        else:
            # injected fetcher (offline tests or custom transport)
            injected_circuit = getattr(self.fetcher_client, "circuit", None)
            if injected_circuit is not None:
                self.circuit = injected_circuit
            else:
                setattr(self.fetcher_client, "circuit", self.circuit)
            if getattr(self.fetcher_client, "storage", None) is None:
                setattr(self.fetcher_client, "storage", self.storage)
            if getattr(self.fetcher_client, "run_id", None) in (None, ""):
                setattr(self.fetcher_client, "run_id", self.run_id)
            if hasattr(self.fetcher_client, "run_logger"):
                setattr(self.fetcher_client, "run_logger", self.run_logger)
        if self.navigator_client is None:
            self.navigator_client = Navigator(
                self.config, self.clock, self.fetcher_client, self.storage, self.run_id
            )

        meta = {
            row["key"]: json.loads(row["value"])
            for row in self.storage.conn.execute(
                "SELECT key, value FROM checkpoint_meta WHERE run_id=?", (self.run_id,)
            ).fetchall()
        }
        state = meta.get("degradation") or {}
        self.reducer = DegradationReducer(
            self.config.degradation,
            self.clock,
            initial_plan_count=state.get("initial_plan_count") or meta.get("initial_plan") or 0,
            level=state.get("level", 0),
            sticky_floor=state.get("sticky_floor", 0),
            failure_streak=state.get("failure_streak", 0),
            events=state.get("events") or [],
        )
        self._last_logged_level = self.reducer.level
        if not resume:
            for row in self.storage.pending_backfill_rows():
                self.backfill_queue[row["item_id"]] = row
        else:
            self.backfill_queue = {
                row["item_id"]: row for row in self.storage.pending_backfill_rows()
            }
        if self.llm_client is None and self.config.llm.enabled:
            self.llm_client = PackLlmClient(
                self.config, self.clock, self.storage, self.run_id
            )
        if self.llm_client is not None:
            if getattr(self.llm_client, "storage", None) is None:
                setattr(self.llm_client, "storage", self.storage)
            if not getattr(self.llm_client, "run_id", ""):
                setattr(self.llm_client, "run_id", self.run_id)
            setattr(self.llm_client, "deadline_mono", self.deadline_mono)

    def _execute(self, resume: bool) -> dict:
        self._setup(resume)
        if self.run_logger:
            self.run_logger.event(
                "run_start",
                level="info",
                phase="discovery",
                status="resumed" if resume else "running",
                payload={"strategy": self.config.strategy, "budget_seconds": self.config.run.run_budget_seconds},
            )
        try:
            discovery = self._discover()
            self.discovery_result = discovery
            targets = discovery.targets or [
                CategoryRef(
                    category_id=c.url.rstrip("/").rsplit("/", 1)[-1],
                    url=c.url,
                    name=c.name,
                    discovered_from="config_fallback",
                )
                for c in self.config.categories
            ]
            for category in targets:
                self.storage.upsert_category(category, self.clock.now())
                self.storage.start_run_category(self.run_id, category, self.config.strategy)

            enumerations = self.navigator_client.enumerate(targets)
            refs = self._ingest_enumerations(targets, enumerations)
            if not resume:
                self._consume_pending_backfill(targets)
            categories_by_id = {c.category_id: c for c in targets}
            self._enrich_sample(refs, categories_by_id)

            all_items = self.storage.get_items(self.run_id)
            self.reducer.set_initial_plan(len(all_items))
            self._detail_pass(categories_by_id)
            self._backfill_pass(categories_by_id)
            self._finalize_categories(targets, enumerations)
            status = self._run_status(targets)
            report = self._build_report(targets, enumerations, discovery, status)
            outputs = self._finalize(report, status)
            if self.run_logger:
                self.run_logger.event(
                    "run_end",
                    level="info",
                    phase="export",
                    status=status,
                    payload={
                        "products": report["totals"]["products"],
                        "variants": report["totals"]["variants"],
                        "degradation_level": report["degradation"].get("degradation_level", 0),
                    },
                )
            return {"run_id": self.run_id, "status": status, "report": report, "outputs": outputs}
        except Exception as exc:
            if self.run_logger:
                self.run_logger.event(
                    "run_error", level="error", phase="detail", status="exception",
                    reason=f"{type(exc).__name__}: {exc}",
                )
            raise
        finally:
            if self.fetcher_client is not None and hasattr(self.fetcher_client, "close"):
                self.fetcher_client.close()
            if self.robots is not None:
                self.robots.close()
            if self.llm_client is not None and hasattr(self.llm_client, "close"):
                self.llm_client.close()

    # ------------------------------------------------------------- discovery
    def _discover(self) -> Discovery:
        if self.navigator_client is None:
            raise RuntimeError("navigator not configured")
        try:
            discovery = self.navigator_client.discover()
        except Exception as exc:
            discovery = Discovery(failures=[f"discovery_error:{type(exc).__name__}:{exc}"])
        self.storage.add_event(
            self.run_id,
            "phase",
            status="discovery",
            payload=discovery.report(),
            now=self.clock.now(),
        )
        if self.run_logger:
            self.run_logger.event(
                "discovery_complete", phase="discovery", status="ok" if not discovery.failures else "partial",
                payload={
                    "categories": len(discovery.category_urls),
                    "products_in_sitemap": discovery.product_url_count,
                    "failures": discovery.failures[:5],
                },
            )
        return discovery

    def _ingest_enumerations(self, targets: list[CategoryRef], enumerations: dict) -> list[ProductRef]:
        refs: list[ProductRef] = []
        for category in targets:
            enumeration = enumerations.get(category.category_id)
            if enumeration is None:
                continue
            self.strategies[category.category_id] = enumeration.strategy
            if category.subcategories:
                self.storage.upsert_category(category, self.clock.now())
            seen: set[str] = set()
            max_items = self.config.run.max_items_per_category
            for page in enumeration.pages:
                self.storage.commit_page(
                    self.run_id,
                    category.category_id,
                    page.page,
                    page.model_dump(mode="json"),
                    self.clock.now(),
                )
                page_refs: list[dict] = []
                for card in page.cards:
                    if not card.canonical_url:
                        continue
                    if card.canonical_url in seen:
                        continue
                    if max_items and len(seen) >= max_items:
                        self.storage.add_event(
                            self.run_id,
                            "phase",
                            status="max_items_reached",
                            category_id=category.category_id,
                            payload={"max_items": max_items},
                            now=self.clock.now(),
                        )
                        break
                    seen.add(card.canonical_url)
                    ref = ProductRef(
                        item_id=item_id_for(category.category_id, card.canonical_url),
                        category_id=category.category_id,
                        url=card.url or card.canonical_url,
                        canonical_url=card.canonical_url,
                        page=page.page,
                        position=card.position,
                        source="listing",
                        hints={
                            "name": card.name,
                            "brand": card.brand,
                            "price_text": card.price_text,
                            "image_url": card.image_url,
                        },
                    )
                    refs.append(ref)
                    page_refs.append(
                        {
                            "item_id": ref.item_id,
                            "category_id": ref.category_id,
                            "target_ref": target_ref_for(ref.canonical_url),
                            "url": ref.canonical_url,
                            "page": ref.page,
                            "position": ref.position,
                            "source": "listing",
                            "name": card.name,
                            "price": card.price_text,
                            "image": card.image_url,
                            "brand": card.brand,
                        }
                    )
                self.storage.add_items(self.run_id, page_refs, self.clock.now())
            if self.run_logger:
                self.run_logger.event(
                    "listing_complete",
                    phase="listing",
                    category_id=category.category_id,
                    status="partial" if enumeration.failures else "ok",
                    payload={
                        "strategy": enumeration.strategy,
                        "pages": len(enumeration.pages),
                        "published_total": enumeration.published_total,
                        "compliant_total": enumeration.compliant_total,
                        "pagination_disallowed": enumeration.pagination_disallowed,
                        "pagination_reasons": enumeration.pagination_reasons,
                        "refs": len([r for r in refs if r.category_id == category.category_id]),
                        "failures": enumeration.failures[:5],
                    },
                )
            if enumeration.failures:
                self.storage.add_event(
                    self.run_id,
                    "phase",
                    status="enumeration_partial",
                    category_id=category.category_id,
                    payload={"failures": enumeration.failures, "pages": len(enumeration.pages)},
                    now=self.clock.now(),
                )
        return refs

    def _consume_pending_backfill(self, targets: list[CategoryRef]) -> None:
        by_id = {c.category_id: c for c in targets}
        consumed: list[str] = []
        rows = []
        now = self.clock.now()
        for item_id, row in list(self.backfill_queue.items()):
            category = by_id.get(row["category_id"])
            if not category:
                continue
            retry_at = parse_iso(row.get("retry_at"))
            if retry_at is not None and retry_at > now:
                # Honour a server-requested Retry-After across runs; the row
                # stays in the cross-run queue until it is eligible.
                continue
            rows.append(
                {
                    "item_id": item_id,
                    "category_id": row["category_id"],
                    "target_ref": row["target_ref"],
                    "url": row["url"],
                    "page": None,
                    "position": None,
                    "source": "pending_backfill",
                }
            )
            consumed.append(item_id)
        if rows:
            self.storage.add_items(self.run_id, rows, self.clock.now())
            for row in rows:
                self.storage.conn.execute(
                    "UPDATE run_items SET attempts=?, backfill_count=? WHERE run_id=? AND item_id=?",
                    (
                        self.backfill_queue[row["item_id"]].get("attempts", 0),
                        self.backfill_queue[row["item_id"]].get("backfill_count", 0),
                        self.run_id,
                        row["item_id"],
                    ),
                )
            self.storage.delete_pending_backfill(consumed)
            for item_id in consumed:
                self.backfill_queue.pop(item_id, None)

    # ------------------------------------------------------------- enrichment
    def _enrich_sample(self, refs: list[ProductRef], categories: dict[str, CategoryRef]) -> None:
        if not self.config.enrichment.enabled or self.reducer is None or not self.reducer.allow_enrichment():
            return
        entries: list[tuple[str, str]] = []
        per_category = self.config.enrichment.sample_per_category
        counts: dict[str, int] = {}
        for ref in refs:
            if counts.get(ref.category_id, 0) >= per_category:
                continue
            counts[ref.category_id] = counts.get(ref.category_id, 0) + 1
            entries.append((ref.canonical_url, ref.category_id))
        if not entries or self.navigator_client is None:
            return
        started = time.monotonic()
        try:
            self.enrichment = self.navigator_client.enrich(entries) or {}
        except Exception as exc:
            self.enrichment = {}
            self.storage.add_event(
                self.run_id,
                "enrichment",
                status="failed",
                reason=f"{type(exc).__name__}:{exc}",
                now=self.clock.now(),
            )
        self.enrichment_elapsed = time.monotonic() - started
        if self.run_logger:
            self.run_logger.event(
                "enrichment_complete",
                phase="enrichment",
                status="ok" if self.enrichment else "empty",
                payload={
                    "attempted": len(entries),
                    "completed": len(self.enrichment),
                    "failed": sum(
                        1 for obs in self.enrichment.values()
                        if obs.get("recommendation_status") == "failed"
                    ),
                    "duration_ms": int(self.enrichment_elapsed * 1000),
                },
            )
        for url, observation in self.enrichment.items():
            self.storage.add_event(
                self.run_id,
                "enrichment",
                status=observation.get("recommendation_status", "unknown"),
                category_id=observation.get("category_id"),
                url_scrubbed=scrub_url(url),
                payload={"duration_ms": observation.get("duration_ms")},
                now=self.clock.now(),
            )

    def _apply_enrichment(self, raw, url: str):
        observation = self.enrichment.get(url)
        if not observation:
            return raw
        specs = observation.get("specs") or []
        for spec in specs:
            label = (spec.get("label") or "").strip()
            value = (spec.get("value") or "").strip()
            if label and value:
                raw.specs.append(SpecEntry(label=label, value=value, source="browser"))
        if specs:
            raw.fields["specifications"] = FieldObservation(
                status=FieldStatus.OBSERVED, source="browser", observed_at=self.clock.now()
            )
        alternatives = observation.get("alternatives") or []
        if alternatives:
            for entry in alternatives:
                canonical = canonicalize_product_url(entry.get("url") or "")
                if canonical:
                    raw.alternatives.append(
                        AlternativeEntry(
                            url=canonical,
                            title=entry.get("title"),
                            relation="recommended",
                            source="browser",
                        )
                    )
            raw.recommendation_status = "found"
            raw.fields["alternatives"] = FieldObservation(
                status=FieldStatus.OBSERVED, source="browser", observed_at=self.clock.now()
            )
        else:
            status = observation.get("recommendation_status", "failed")
            raw.recommendation_status = status
            raw.fields["alternatives"] = FieldObservation(
                status=FieldStatus.FAILED if status == "failed" else FieldStatus.NOT_PRESENT,
                source="browser",
                observed_at=self.clock.now(),
                note=observation.get("reason"),
            )
        return raw

    # ---------------------------------------------------------------- detail
    def _ordered_pending(self) -> list[dict]:
        items = self.storage.get_items(self.run_id, [ItemStatus.PENDING])
        priority = {"backfill": 0, "pending_backfill": 0, "listing": 1}
        items.sort(key=lambda item: (priority.get(item.get("source") or "listing", 1), item["category_id"], item.get("page") or 0, item.get("position") or 0))
        return items

    def _detail_pass(self, categories: dict[str, CategoryRef]) -> None:
        processed = 0
        while True:
            if self._deadline_exhausted():
                break
            pending = self._ordered_pending()
            if not pending:
                break
            item = pending[0]
            category = categories.get(item["category_id"])
            if category is None:
                self.storage.update_item(self.run_id, item["item_id"], ItemStatus.FAILED, ["unknown_category"])
                continue
            level = self._evaluate()
            if level >= int(DegradationLevel.D3):
                self.storage.add_event(
                    self.run_id, "degradation", status="admission_closed", reason="D3", now=self.clock.now()
                )
                break
            if level >= int(DegradationLevel.D2):
                self._commit_listing(item, category, ["degraded", "source=listing"])
            else:
                self._process_detail(item, category)
            processed += 1
            self._evaluate()
            if self.stop_after_items is not None and processed >= self.stop_after_items:
                self.storage.add_event(
                    self.run_id, "phase", status="stopped_for_test", now=self.clock.now()
                )
                break
        if self.detail_started_mono is not None:
            self.detail_elapsed = time.monotonic() - self.detail_started_mono

    def _log_detail_terminal(
        self, item: dict, category: CategoryRef, result, status: str, reason: str | None = None
    ) -> None:
        if not self.run_logger:
            return
        outcome = {"ok": "success"}.get(status, status)
        if outcome not in OUTCOMES:
            outcome = result.outcome
        if outcome not in OUTCOMES:
            outcome = "failed"
        self.run_logger.event(
            "detail_terminal",
            outcome=outcome,
            phase="detail",
            category_id=category.category_id,
            item_id=item["item_id"],
            url=item["url"],
            duration_ms=result.duration_ms,
            status=status,
            reason=reason or result.reason,
            payload={"status_code": result.status_code, "attempts": self._attempt_count(item["item_id"])},
        )

    def _process_detail(self, item: dict, category: CategoryRef) -> None:
        if self.detail_started_mono is None:
            self.detail_started_mono = time.monotonic()
        result = self.fetcher_client.fetch("detail", item["url"], category.category_id, item["item_id"])
        attempts = self._attempt_count(item["item_id"])
        if result.outcome == "success":
            page_type = classify(result.status_code or 200, result.text or "", result.final_url)
            if page_type in (PageType.CHALLENGE, PageType.BLOCKED):
                from urllib.parse import urlsplit

                host = (urlsplit(item["url"]).hostname or "").lower()
                self.circuit.record_block(host, category.category_id, self.clock.now(), reason="challenge")
                self.storage.add_event(
                    self.run_id, "circuit", status="blocked", reason="challenge",
                    scope="host+category", category_id=category.category_id,
                    url_scrubbed=scrub_url(item["url"]), now=self.clock.now(),
                )
                self.storage.update_item(
                    self.run_id, item["item_id"], ItemStatus.BLOCKED,
                    ["blocked", "challenge"], attempts=attempts, now=self.clock.now(),
                )
                self._log_detail_terminal(item, category, result, "blocked", "challenge")
                return
            if page_type != PageType.DETAIL:
                self.storage.update_item(
                    self.run_id, item["item_id"], ItemStatus.FAILED,
                    [f"unexpected_page_type:{page_type.value}"], attempts=attempts, now=self.clock.now(),
                )
                self._log_detail_terminal(item, category, result, "failed", f"unexpected_page_type:{page_type.value}")
                return
            try:
                raw = extract_product(result.text or "", item["url"])
                raw = self._apply_enrichment(raw, item["url"])
                product = validate_product(raw, category, now=self.clock.now())
            except ValidationError as exc:
                self.storage.update_item(
                    self.run_id, item["item_id"], ItemStatus.FAILED,
                    [f"validation:{exc}"], attempts=attempts, now=self.clock.now(),
                )
                self._log_detail_terminal(item, category, result, "failed", f"validation:{exc}")
                return
            if self.llm_client is not None:
                try:
                    self.llm_client.fill(
                        product,
                        item=item,
                        category=category,
                        degradation_level=int(self.reducer.level) if self.reducer else 0,
                    )
                except Exception as exc:
                    # The optional model must never break the deterministic crawl.
                    self.storage.add_event(
                        self.run_id,
                        "llm",
                        status="failed",
                        reason=f"{type(exc).__name__}:{str(exc)[:160]}",
                        category_id=category.category_id,
                        url_scrubbed=scrub_url(item["url"]),
                        payload={"item_id": item["item_id"]},
                        now=self.clock.now(),
                    )
            existing = self.storage.conn.execute(
                "SELECT product_id FROM run_products WHERE run_id=? AND product_id=?",
                (self.run_id, product.product_id),
            ).fetchone()
            reasons = ["merged_canonical"] if existing else []
            self.storage.commit_product(
                self.run_id, item["item_id"], product, category,
                item.get("page"), item.get("position"), extra_reasons=reasons,
            )
            self.storage.update_item(
                self.run_id, item["item_id"], ItemStatus.OK, reasons,
                product_id=product.product_id, attempts=attempts, now=self.clock.now(),
            )
            self._log_detail_terminal(item, category, result, "ok")
            return
        if result.outcome == "deferred":
            self.storage.update_item(
                self.run_id, item["item_id"], ItemStatus.DEFERRED,
                ["http_429_retry_after"], attempts=attempts, retry_at=result.retry_at, now=self.clock.now(),
            )
            self._log_detail_terminal(item, category, result, "deferred")
            return
        if result.outcome == "blocked":
            self.storage.update_item(
                self.run_id, item["item_id"], ItemStatus.BLOCKED,
                ["blocked"], attempts=attempts, now=self.clock.now(),
            )
            self._log_detail_terminal(item, category, result, "blocked")
            return
        if result.outcome == "gone":
            self.storage.update_item(
                self.run_id, item["item_id"], ItemStatus.GONE, ["gone"], attempts=attempts, now=self.clock.now()
            )
            self._log_detail_terminal(item, category, result, "gone")
            return
        if result.outcome == "circuit_open":
            self.storage.update_item(
                self.run_id, item["item_id"], ItemStatus.CIRCUIT_OPEN,
                ["circuit_open", result.reason or "circuit"], attempts=attempts, now=self.clock.now(),
            )
            self._log_detail_terminal(item, category, result, "circuit_open")
            return
        if result.outcome == "robots_denied":
            self.storage.update_item(
                self.run_id, item["item_id"], ItemStatus.BLOCKED,
                ["blocked", "robots_denied"], attempts=attempts, now=self.clock.now(),
            )
            self._log_detail_terminal(item, category, result, "blocked", "robots_denied")
            return
        self.storage.update_item(
            self.run_id, item["item_id"], ItemStatus.FAILED,
            [result.reason or "detail_failed"], attempts=attempts, now=self.clock.now(),
        )
        self._log_detail_terminal(item, category, result, "failed")
        if self._evaluate() >= int(DegradationLevel.D2):
            self._commit_listing(item, category, ["degraded", "source=listing"])

    def _commit_listing(self, item: dict, category: CategoryRef, reasons: list[str]) -> None:
        ref = ProductRef(
            item_id=item["item_id"],
            category_id=category.category_id,
            url=item["url"],
            canonical_url=item["url"],
            page=item.get("page") or 0,
            position=item.get("position") or 0,
            hints={
                "name": item.get("name_hint"),
                "brand": item.get("brand_hint"),
                "sku": item.get("sku_hint"),
                "price_text": item.get("price_hint"),
                "image_url": item.get("image_hint"),
            },
        )
        try:
            product = product_from_listing(ref, category, now=self.clock.now())
        except ValidationError as exc:
            self.storage.update_item(
                self.run_id, item["item_id"], ItemStatus.FAILED, [f"validation:{exc}"], now=self.clock.now()
            )
            return
        existing = self.storage.conn.execute(
            "SELECT product_id FROM run_products WHERE run_id=? AND product_id=?",
            (self.run_id, product.product_id),
        ).fetchone()
        extra = list(reasons) + (["merged_canonical"] if existing else [])
        self.storage.commit_product(
            self.run_id, item["item_id"], product, category, item.get("page"), item.get("position"), extra_reasons=extra
        )
        self.storage.update_item(
            self.run_id, item["item_id"], ItemStatus.OK, extra, product_id=product.product_id, now=self.clock.now()
        )

    def _attempt_count(self, item_id: str) -> int:
        row = self.storage.conn.execute(
            "SELECT COUNT(*) AS n FROM request_attempts WHERE run_id=? AND item_id=? AND outcome<>'backoff'",
            (self.run_id, item_id),
        ).fetchone()
        return int(row["n"])

    # -------------------------------------------------------------- backfill
    def _backfill_pass(self, categories: dict[str, CategoryRef]) -> None:
        if self.reducer is None or not self.reducer.allow_backfill():
            return
        closed_categories: set[str] = set()
        host_closed = False
        for event in self.circuit.events:
            if event.kind != "close":
                continue
            if event.scope == "category":
                closed_categories.add(event.key)
            elif event.scope == "host":
                host_closed = True
        if not closed_categories and not host_closed:
            return
        candidates = self.storage.get_items(
            self.run_id, [ItemStatus.CIRCUIT_OPEN, ItemStatus.DEFERRED]
        )
        max_round = self.config.degradation.backfill_max_per_round
        requeued = 0
        for item in candidates:
            if requeued >= max_round:
                break
            if not host_closed and item["category_id"] not in closed_categories:
                continue
            if item["backfill_count"] >= self.config.degradation.backfill_max_per_item:
                self.storage.update_item(
                    self.run_id, item["item_id"], ItemStatus.FAILED,
                    ["backfill_exhausted"], backfill_count=item["backfill_count"], now=self.clock.now(),
                )
                continue
            self.storage.requeue_item(self.run_id, item["item_id"], self.clock.now(), "backfill")
            requeued += 1
        self.backfill_requeued = requeued
        if self.run_logger and requeued:
            self.run_logger.event(
                "backfill_requeued", level="warn", phase="detail", status="requeued",
                payload={"count": requeued, "closed_categories": sorted(closed_categories)},
            )
        if requeued:
            self.storage.add_event(
                self.run_id, "backfill", status="requeued", payload={"count": requeued}, now=self.clock.now()
            )
            self._detail_pass(categories)

    # --------------------------------------------------------------- finalize
    def _evaluate(self) -> int:
        if self.reducer is None:
            return 0
        progress = self.storage.detail_progress(self.run_id)
        pending = self.storage.get_items(self.run_id, [ItemStatus.PENDING])
        # Empty queue means the run is complete, not that work became
        # unexecutable. D3's "no executable work" only applies while work
        # remains queued (e.g. every remaining category is circuit-open).
        executable = True
        if pending:
            # Runnable = neither the host nor this category is open. Half-open
            # is runnable because it admits the single probe.
            executable = False
            for item in pending:
                host = ""
                if hasattr(self.fetcher_client, "host_of"):
                    host = self.fetcher_client.host_of(item["url"])
                else:
                    from urllib.parse import urlsplit

                    host = (urlsplit(item["url"]).hostname or "").lower()
                host_open = self.circuit.host_record(host).state == "open" if self.circuit else False
                category_open = (
                    self.circuit.category_record(item["category_id"]).state == "open"
                    if self.circuit
                    else False
                )
                if not host_open and not category_open:
                    executable = True
                    break
        level = self.reducer.evaluate(
            now_monotonic=self.clock.monotonic(),
            deadline_monotonic=self.deadline_mono,
            budget_seconds=self.config.run.run_budget_seconds,
            terminated_count=sum(
                progress["counts"].get(status, 0)
                for status in ("ok", "gone", "failed", "blocked")
            ),
            detail_terminated=progress["terminated"],
            detail_failures=progress["failures"],
            executable_remaining=executable,
            now_wall=self.clock.now(),
        )
        if level != self._last_logged_level:
            last_event = self.reducer.events[-1] if self.reducer.events else None
            self.storage.add_event(
                self.run_id,
                "degradation",
                status=f"D{level}",
                reason=last_event.trigger if last_event else "evaluation",
                payload={
                    "previous": self._last_logged_level,
                    "skipped_levels": last_event.skipped_levels if last_event else [],
                },
                now=self.clock.now(),
            )
        if self.run_logger and level != self._last_logged_level:
            self.run_logger.event(
                "degradation_change",
                level="warn" if level else "info",
                phase="detail",
                status=f"D{level}",
                reason=(self.reducer.events[-1].trigger if self.reducer.events else None),
                payload={"previous": self._last_logged_level},
            )
            self._last_logged_level = level
        return level

    def _deadline_exhausted(self) -> bool:
        return self.clock.monotonic() >= self.deadline_mono

    def _finalize_categories(self, targets: list[CategoryRef], enumerations: dict) -> None:
        for category in targets:
            rows = [
                item
                for item in self.storage.get_items(self.run_id)
                if item["category_id"] == category.category_id
            ]
            statuses = [row["status"] for row in rows]
            enumeration = enumerations.get(category.category_id)
            run_category = self.storage.get_run_category(self.run_id, category.category_id) or {}
            reasons: set[str] = set()
            if any(status == ItemStatus.CIRCUIT_OPEN.value for status in statuses):
                reasons.add("circuit_open")
            if any(status == ItemStatus.DEFERRED.value for status in statuses):
                reasons.add("deferred")
            if any(status == ItemStatus.BLOCKED.value for status in statuses):
                reasons.add("blocked")
            if any(status in (ItemStatus.FAILED.value, ItemStatus.GONE.value) for status in statuses):
                reasons.add("failed")
            if any(status == ItemStatus.PENDING.value for status in statuses):
                reasons.add("pending_backfill")
            if self.reducer and self.reducer.level > 0:
                reasons.add("degraded")
            if run_category.get("pagination_disallowed"):
                reasons.add("pagination_disallowed")
            failures = enumeration.failures if enumeration else []
            if any(
                failure.startswith(
                    ("page_load", "listing_fetch", "parent_page_missing", "parent_itemlist_empty")
                )
                for failure in failures
            ):
                reasons.add("page_missing")
            if not rows:
                reasons.add("page_missing")
            complete = (
                not reasons
                and all(status == ItemStatus.OK.value for status in statuses)
                and len(rows) > 0
            )
            status = CategoryStatus.COMPLETE if complete else CategoryStatus.PARTIAL
            evidence = None
            if enumeration:
                evidence = enumeration.last_page_evidence or (
                    "pagination_disallowed"
                    if run_category.get("pagination_disallowed")
                    else "compliant_first_pages"
                )
            self.storage.set_category_outcome(
                self.run_id,
                category.category_id,
                status,
                sorted(reasons),
                evidence,
            )

    def _run_status(self, targets: list[CategoryRef]) -> str:
        rows = self.storage.list_run_categories(self.run_id)
        if rows and all(row["status"] == CategoryStatus.COMPLETE.value for row in rows):
            return "completed"
        return "partial"

    # ---------------------------------------------------------------- report
    def _build_report(
        self,
        targets: list[CategoryRef],
        enumerations: dict,
        discovery: Discovery,
        status: str,
    ) -> dict:
        finished = self.clock.now()
        started = datetime.fromisoformat(self.storage.get_run(self.run_id)["started_at"])
        categories = self.storage.list_run_categories(self.run_id)
        total_items = self.storage.count_items(self.run_id)
        snapshots = self.storage.export_snapshot(self.run_id)
        variant_count = sum(len(snapshot["variants"]) for snapshot in snapshots)
        category_links = sum(len(snapshot["categories"]) for snapshot in snapshots)
        field_coverage = self.storage.field_coverage(self.run_id)
        recommendations = self.storage.recommendation_coverage(self.run_id)
        http = self.storage.aggregate_counts(self.run_id)
        circuit = self.circuit.summary() if self.circuit else {}
        degradation = self.reducer.report() if self.reducer else {}
        websites = self.robots.report() if self.robots else {}

        fields = []
        for name in FIELD_NAMES:
            counts = field_coverage["fields"].get(name, {})
            fields.append(
                {
                    "field": name,
                    "applicable": field_coverage["products"],
                    "observed": counts.get("observed", 0) + counts.get("inherited", 0),
                    "missing": counts.get("missing", 0),
                    "not_present": counts.get("not_present", 0),
                    "failed": counts.get("failed", 0),
                    "not_attempted": counts.get("not_attempted", 0),
                }
            )

        pending_items = [
            item
            for item in self.storage.get_items(self.run_id)
            if item["status"] in (ItemStatus.DEFERRED.value, ItemStatus.CIRCUIT_OPEN.value, ItemStatus.PENDING.value)
        ]
        reason_counts: dict[str, int] = {}
        for row in categories:
            for reason in json.loads(row["reasons_json"] or "[]"):
                reason_counts[reason] = reason_counts.get(reason, 0) + 1

        plan = self._site_plan(discovery, total_items, http)
        spec = next((field for field in fields if field["field"] == "specifications"), None)
        specifications_null_rate = None
        if spec and spec["applicable"]:
            specifications_null_rate = round(
                (spec["applicable"] - spec["observed"]) / spec["applicable"], 4
            )
        pagination_rows = self.storage.conn.execute(
            "SELECT COUNT(*) n FROM request_attempts WHERE run_id=? AND "
            "(url_scrubbed LIKE '%?page=%' OR url_scrubbed LIKE '%?p=%' "
            "OR url_scrubbed LIKE '%product_list_limit=%')",
            (self.run_id,),
        ).fetchone()["n"]
        compliant = {
            row["category_id"]: row["compliant_coverage"]
            for row in categories
            if row["compliant_coverage"] is not None
        }
        report = {
            "run_id": self.run_id,
            "status": status,
            "started_at": iso(started),
            "finished_at": iso(finished),
            "duration_seconds": round(max(0.0, self.clock.monotonic() - self.started_mono), 3),
            "strategy": self.strategies,
            "discovery": discovery.report(),
            "categories": [
                {
                    "category_id": row["category_id"],
                    "name": row["name"],
                    "url": row["url"],
                    "status": row["status"],
                    "reasons": json.loads(row["reasons_json"] or "[]"),
                    "pages_visited": row["pages_visited"],
                    "page_range": row["page_range"],
                    "published_total": row["published_total"],
                    "cards_raw": row["cards_raw"],
                    "cards_valid": row["cards_valid"],
                    "cards_promo": row["cards_promo"],
                    "cards_invalid": row["cards_invalid"],
                    "refs_unique": row["refs_unique"],
                    "duplicate_refs": row["duplicate_refs"],
                    "compliant_total": row["compliant_total"],
                    "compliant_coverage": row["compliant_coverage"],
                    "total_published": row["published_total"],
                    "pagination_disallowed": bool(row["pagination_disallowed"]),
                    "listing_pages": row["listing_pages"],
                    "subcategory_pages": row["subcategory_pages"],
                    "details_ok": row["details_ok"],
                    "details_failed": row["details_failed"],
                    "merged": row["merged"],
                    "last_page_evidence": row["last_page_evidence"],
                    "algolia_pages": (enumerations.get(row["category_id"]).algolia_pages if enumerations.get(row["category_id"]) else None),
                }
                for row in categories
            ],
            "totals": {
                "products": len(snapshots),
                "variants": variant_count,
                "category_links": category_links,
                "items": sum(total_items.values()),
                "items_by_status": total_items,
                "deferred": total_items.get(ItemStatus.DEFERRED.value, 0),
                "circuit_open": total_items.get(ItemStatus.CIRCUIT_OPEN.value, 0),
                "blocked": total_items.get(ItemStatus.BLOCKED.value, 0),
                "gone": total_items.get(ItemStatus.GONE.value, 0),
                "failed": total_items.get(ItemStatus.FAILED.value, 0),
            },
            "fields": fields,
            "specifications_null_rate": specifications_null_rate,
            "compliance": {
                "pagination_requests": int(pagination_rows),
                "pagination_disallowed_categories": [
                    row["category_id"] for row in categories if row["pagination_disallowed"]
                ],
                "compliant_coverage": compliant,
                "pagination_policy": "first_pages_only_no_next",
            },
            "recommendations": {
                "attempted": sum(value for key, value in recommendations.items() if key != "not_attempted"),
                **{key: recommendations.get(key, 0) for key in ("found", "not_present", "failed", "not_attempted")},
            },
            "http": http,
            "circuit": circuit,
            "degradation": degradation,
            "robots": websites,
            "reasons": reason_counts,
            "backfill": {
                "requeued": self.backfill_requeued,
                "pending": len(pending_items),
                "retained_from_previous_runs": len(self.backfill_queue),
            },
            "full_site_plan": plan,
            "logging": self._logging_report(),
            "llm": self._llm_report(),
            "limitations": self._limitations(discovery, status),
        }
        enrichment_duration = report["logging"].get("phase_duration_ms", {}).get("enrichment")
        report["recommendations"]["duration_ms"] = enrichment_duration
        return report

    def _logging_report(self) -> dict:
        stats = self.storage.logging_stats(self.run_id)
        stats.update(
            {
                "level": self.config.logging.level,
                "file": str(self.run_logger.path) if self.run_logger and self.run_logger.path else None,
                "file_enabled": bool(self.run_logger and self.run_logger.file_enabled),
                "console": self.config.logging.console,
                "retention_days": self.config.logging.retention_days,
                "max_attempt_rows_per_run": self.config.logging.max_attempt_rows_per_run,
                "auxiliary_text_log": "non_authoritative",
                "authority": "sqlite:request_attempts+run_events",
            }
        )
        return stats

    def _llm_report(self) -> dict:
        stats = self.storage.llm_stats(self.run_id)
        stats.update(
            {
                "enabled": bool(self.config.llm.enabled),
                "providers": [provider.name for provider in self.config.llm.providers if provider.enabled],
                "configured": [
                    {
                        "name": provider.name,
                        "model": provider.model,
                        "base_url": provider.base_url,
                        "api_key_env": provider.api_key_env,
                    }
                    for provider in self.config.llm.providers
                    if provider.enabled
                ],
                "max_calls_per_run": self.config.llm.max_calls_per_run,
                "max_total_seconds": self.config.llm.max_total_seconds,
                "timeout_seconds": self.config.llm.timeout_seconds,
                "max_output_tokens": self.config.llm.max_output_tokens,
                "max_prompt_chars": self.config.llm.max_prompt_chars,
                "max_candidates": self.config.llm.max_candidates,
                "max_degradation_level": self.config.llm.max_degradation_level,
                "authority": "sqlite:run_events(kind=llm)",
                "request_attempts_affected": False,
            }
        )
        return stats

    def _site_plan(self, discovery: Discovery, total_items: dict, http: dict) -> dict:
        categories = max(0, len(discovery.category_urls))
        product_urls = discovery.product_url_count
        rate = max(0.1, self.config.http.rate_limit_per_host_per_second)
        detail_attempts = (http.get("phases") or {}).get("detail", 0)
        measured_detail = (
            self.detail_elapsed / detail_attempts if detail_attempts else None
        )
        measured_enrich = (
            self.enrichment_elapsed / len(self.enrichment) if self.enrichment else None
        )
        # Pagination is disabled (P0): one first-page load per discovered
        # category, plus its subcategory pages (already counted in the sitemap).
        listing_pages = categories
        listing_seconds = listing_pages / rate
        detail_per_request = max(measured_detail or 1.2, 1.0 / rate)
        detail_seconds = product_urls * detail_per_request
        enrich_per_request = max(measured_enrich or 8.0, 1.0 / rate)
        enrich_seconds = product_urls * enrich_per_request
        total_seconds = listing_seconds + detail_seconds + enrich_seconds
        hours = total_seconds / 3600.0
        sampled_enrich_requests = categories * self.config.enrichment.sample_per_category
        sampled_enrich_seconds = sampled_enrich_requests * enrich_per_request
        sampled_total_seconds = listing_seconds + detail_seconds + sampled_enrich_seconds
        sampled_hours = sampled_total_seconds / 3600.0
        return {
            "basis": {
                "categories_discovered": categories,
                "products_in_sitemap": product_urls,
                "rate_limit_per_host_per_second": rate,
                "listing_policy": "first_pages_only_no_pagination",
                "measured_detail_seconds": round(measured_detail, 3) if measured_detail else None,
                "measured_enrichment_seconds": round(measured_enrich, 3) if measured_enrich else None,
                "sampled_enrichment_per_category": self.config.enrichment.sample_per_category,
                "assumed_cost_usd_per_hour": 0.10,
            },
            "estimate": {
                "listing_requests": listing_pages,
                "detail_requests": product_urls,
                "browser_enrichment_requests_all_products": product_urls,
                "sampled_enrichment_requests": sampled_enrich_requests,
                "listing_hours": round(listing_seconds / 3600.0, 2),
                "detail_hours": round(detail_seconds / 3600.0, 2),
                "enrichment_hours_all_products": round(enrich_seconds / 3600.0, 2),
                "total_hours_exhaustive_enrichment": round(hours, 2),
                "total_hours_exhaustive_range": [round(hours * 0.7, 2), round(hours * 1.3, 2)],
                "assumed_cost_usd_exhaustive": round(hours * 0.10, 2),
                "sampled_enrichment_hours": round(sampled_enrich_seconds / 3600.0, 2),
                "total_hours_sampled_enrichment": round(sampled_hours, 2),
                "total_hours_sampled_range": [round(sampled_hours * 0.7, 2), round(sampled_hours * 1.3, 2)],
                "assumed_cost_usd_sampled": round(sampled_hours * 0.10, 2),
            },
            "notes": [
                "Detail and enrichment timings are scaled from this run's measured sample.",
                "The exhaustive total assumes enrichment for every product and is an upper bound.",
                "The sampled total uses the default enrichment sample (2 per category) and is the expected default run.",
                "Sitemap count is a scale reference; active SKU count may differ.",
            ],
        }

    def _limitations(self, discovery: Discovery, status: str) -> list[str]:
        limitations = [
            "Single-process, single-scheduler prototype; no cross-process concurrency (NFR-11).",
            "Public-site layout can change; JSON-LD is the primary contract and HTML is secondary.",
            "Browser enrichment is sampled per category by design, not run for every product.",
            "robots.txt is re-read per run; an unreachable rules file fails closed for the affected host.",
            "Pagination is permanently disabled (P0: Next navigates to ?page=N, which robots denies); "
            "coverage is limited to the compliant first pages of the parent and subcategories.",
        ]
        if status != "completed":
            limitations.append("One or more categories are partial; see category reasons.")
        if discovery.failures:
            limitations.append("Discovery reported failures; full-site plan uses available sitemap counts.")
        if self.config.strategy == "api":
            limitations.append("Listing used the public Algolia query API fallback rather than the browser UI.")
        return limitations

    # -------------------------------------------------------------- finalize
    def _finalize(self, report: dict, status: str) -> dict:
        pending_rows = []
        items = self.storage.get_items(self.run_id)
        existing_queue = dict(self.backfill_queue)
        for item in items:
            if item["status"] not in (
                ItemStatus.DEFERRED.value,
                ItemStatus.CIRCUIT_OPEN.value,
                ItemStatus.PENDING.value,
            ):
                existing_queue.pop(item["item_id"], None)
                continue
            existing = existing_queue.get(item["item_id"], {})
            pending_rows.append(
                {
                    "item_id": item["item_id"],
                    "target_ref": item["target_ref"],
                    "url": item["url"],
                    "category_id": item["category_id"],
                    "attempts": item["attempts"],
                    "backfill_count": item["backfill_count"],
                    "retry_at": item["retry_at"],
                    "reason": ",".join(json.loads(item["reasons_json"] or "[]")),
                    "first_seen_run": existing.get("first_seen_run", self.run_id),
                }
            )
            existing_queue[item["item_id"]] = pending_rows[-1]
        for item_id, row in list(existing_queue.items()):
            if item_id not in {entry["item_id"] for entry in pending_rows}:
                pending_rows.append(row)
        report["backfill"]["pending"] = len(pending_rows)
        report["backfill"]["retained_from_previous_runs"] = sum(
            1 for row in pending_rows if row.get("first_seen_run") != self.run_id
        )

        manifest_entries = [
            {
                "item_id": item["item_id"],
                "target_ref": item["target_ref"],
                "url": scrub_url(item["url"]),
                "status": item["status"],
                "reasons": sorted(json.loads(item["reasons_json"] or "[]")),
                "attempts": item["attempts"],
                "retry_at": item["retry_at"],
                "source": item["source"],
                "degradation_level": self.reducer.level if self.reducer else 0,
            }
            for item in items
        ]
        checkpoint_token = f"{self.clock.now().strftime('%Y%m%dT%H%M%S')}-{secrets.token_hex(3)}"
        manifest_path = self.config.output_path() / f"manifest_{self.run_id}_{checkpoint_token}.json"
        meta = {
            "epoch": max((record.epoch for record in self.circuit._scopes.values()), default=0),
            "degradation": self.reducer.state() if self.reducer else {},
            "initial_plan": self.reducer.initial_plan_count if self.reducer else 0,
            "strategy": self.config.strategy,
        }
        self.storage.checkpoint(
            self.run_id,
            circuit_rows=self.circuit.rows() if self.circuit else [],
            meta=meta,
            pending_rows=pending_rows,
            manifest_entries=manifest_entries,
            manifest_path=manifest_path,
            run_status=status,
            degradation=report.get("degradation", {}),
            now=self.clock.now(),
        )
        outputs = export_run(self.storage, self.run_id, self.config, report)
        report["outputs"] = {key: str(value) for key, value in outputs.items()}
        if self.run_logger:
            self.run_logger.event(
                "export_complete",
                phase="export",
                status=status,
                payload={"outputs": {key: str(value) for key, value in outputs.items()}},
            )
        return outputs
