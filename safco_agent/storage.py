"""SQLite persistence: business data, run snapshots, progress, checkpoints.

Air-gapped design goals from PRD FR-10/FR-11/FR-13 and ADR-0010:
- business rows, relations, and item terminal state commit together;
- exports are served from a per-run snapshot so later runs cannot rewrite them;
- checkpoint state (breaker / epoch / manifest index / backfill queue) commits
  in a single transaction; the manifest file is written temp+fsync+rename.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from .logschema import normalize_event_kind, validate_outcome, validate_phase
from .models import (
    CategoryRef,
    CategoryStatus,
    ItemStatus,
    ProductData,
)
from .util import compact_json, iso

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    config_json TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deadline_wall TEXT NOT NULL,
    budget_seconds REAL NOT NULL,
    degradation_level INTEGER NOT NULL DEFAULT 0,
    degradation_json TEXT NOT NULL DEFAULT '{}',
    strategy TEXT
);
CREATE TABLE IF NOT EXISTS categories (
    category_id TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    name TEXT NOT NULL,
    path TEXT,
    level INTEGER,
    parent_url TEXT,
    discovered_from TEXT,
    discovered_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS products (
    product_id TEXT PRIMARY KEY,
    canonical_url TEXT NOT NULL UNIQUE,
    source_url TEXT,
    name TEXT NOT NULL,
    brand TEXT,
    group_sku TEXT,
    category_path TEXT,
    description TEXT,
    price_min_minor INTEGER,
    price_max_minor INTEGER,
    currency TEXT,
    price_source TEXT,
    pack_size TEXT,
    availability TEXT,
    images_json TEXT NOT NULL DEFAULT '[]',
    specs_json TEXT NOT NULL DEFAULT '[]',
    alternatives_json TEXT NOT NULL DEFAULT '[]',
    recommendation_status TEXT,
    field_states_json TEXT NOT NULL DEFAULT '{}',
    first_seen_run TEXT,
    last_seen_run TEXT,
    scraped_at TEXT
);
CREATE TABLE IF NOT EXISTS variants (
    variant_id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id TEXT NOT NULL REFERENCES products(product_id) ON DELETE CASCADE,
    variant_sku TEXT NOT NULL,
    variant_name TEXT,
    price_minor INTEGER,
    currency TEXT,
    availability TEXT,
    pack_size TEXT,
    image_url TEXT,
    attributes_json TEXT NOT NULL DEFAULT '{}',
    source TEXT,
    UNIQUE(product_id, variant_sku)
);
CREATE TABLE IF NOT EXISTS product_categories (
    product_id TEXT NOT NULL REFERENCES products(product_id) ON DELETE CASCADE,
    category_id TEXT NOT NULL REFERENCES categories(category_id),
    source_run_id TEXT NOT NULL,
    page INTEGER,
    position INTEGER,
    PRIMARY KEY (product_id, category_id)
);
CREATE TABLE IF NOT EXISTS run_categories (
    run_id TEXT NOT NULL,
    category_id TEXT NOT NULL,
    url TEXT NOT NULL,
    name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    reasons_json TEXT NOT NULL DEFAULT '[]',
    pages_visited INTEGER NOT NULL DEFAULT 0,
    page_range TEXT,
    published_total INTEGER,
    cards_raw INTEGER NOT NULL DEFAULT 0,
    cards_promo INTEGER NOT NULL DEFAULT 0,
    cards_invalid INTEGER NOT NULL DEFAULT 0,
    cards_valid INTEGER NOT NULL DEFAULT 0,
    refs_unique INTEGER NOT NULL DEFAULT 0,
    duplicate_refs INTEGER NOT NULL DEFAULT 0,
    compliant_total INTEGER,
    compliant_coverage REAL,
    pagination_disallowed INTEGER NOT NULL DEFAULT 0,
    listing_pages INTEGER NOT NULL DEFAULT 0,
    subcategory_pages INTEGER NOT NULL DEFAULT 0,
    details_ok INTEGER NOT NULL DEFAULT 0,
    details_failed INTEGER NOT NULL DEFAULT 0,
    merged INTEGER NOT NULL DEFAULT 0,
    strategy TEXT,
    last_page_evidence TEXT,
    PRIMARY KEY (run_id, category_id)
);
CREATE TABLE IF NOT EXISTS run_pages (
    run_id TEXT NOT NULL,
    category_id TEXT NOT NULL,
    page INTEGER NOT NULL,
    data_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (run_id, category_id, page)
);
CREATE TABLE IF NOT EXISTS run_items (
    run_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    category_id TEXT NOT NULL,
    product_id TEXT,
    target_ref TEXT NOT NULL,
    url TEXT NOT NULL,
    page INTEGER,
    position INTEGER,
    status TEXT NOT NULL DEFAULT 'pending',
    reasons_json TEXT NOT NULL DEFAULT '[]',
    attempts INTEGER NOT NULL DEFAULT 0,
    backfill_count INTEGER NOT NULL DEFAULT 0,
    retry_at TEXT,
    source TEXT NOT NULL DEFAULT 'listing',
    name_hint TEXT,
    sku_hint TEXT,
    price_hint TEXT,
    image_hint TEXT,
    brand_hint TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (run_id, item_id)
);
CREATE TABLE IF NOT EXISTS run_products (
    run_id TEXT NOT NULL,
    product_id TEXT NOT NULL,
    data_json TEXT NOT NULL,
    variants_json TEXT NOT NULL,
    categories_json TEXT NOT NULL,
    scraped_at TEXT NOT NULL,
    PRIMARY KEY (run_id, product_id)
);
CREATE TABLE IF NOT EXISTS request_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    item_id TEXT,
    category_id TEXT,
    phase TEXT NOT NULL,
    url_scrubbed TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    status_code INTEGER,
    outcome TEXT NOT NULL,
    reason TEXT,
    delay_ms INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS circuit_state (
    run_id TEXT NOT NULL,
    scope TEXT NOT NULL,
    key TEXT NOT NULL,
    state TEXT NOT NULL,
    failures INTEGER NOT NULL DEFAULT 0,
    opens INTEGER NOT NULL DEFAULT 0,
    cooldown_multiplier INTEGER NOT NULL DEFAULT 1,
    open_until TEXT,
    epoch INTEGER NOT NULL DEFAULT 0,
    probe_epoch INTEGER,
    probe_lease_until TEXT,
    opened_by_host INTEGER NOT NULL DEFAULT 0,
    opened_at TEXT,
    open_total_seconds REAL NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (run_id, scope, key)
);
CREATE TABLE IF NOT EXISTS pending_backfill (
    item_id TEXT PRIMARY KEY,
    target_ref TEXT NOT NULL,
    url TEXT NOT NULL,
    category_id TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    backfill_count INTEGER NOT NULL DEFAULT 0,
    retry_at TEXT,
    reason TEXT,
    first_seen_run TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS run_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    category_id TEXT,
    scope TEXT,
    url_scrubbed TEXT,
    status TEXT,
    reason TEXT,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS run_manifests (
    run_id TEXT PRIMARY KEY,
    path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    item_count INTEGER NOT NULL,
    generated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS checkpoint_meta (
    run_id TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (run_id, key)
);
-- Per-run report snapshot (ADR-0010 / AC-04): re-export must never read the
-- shared output directory's current run_report.json, which another run may
-- have overwritten.
CREATE TABLE IF NOT EXISTS run_reports (
    run_id TEXT PRIMARY KEY,
    report_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_run_items_status ON run_items(run_id, status);
CREATE INDEX IF NOT EXISTS idx_attempts_run ON request_attempts(run_id, phase);
"""


def _json_load(value: str | None, default):
    if not value:
        return default
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return default


class Storage:
    def __init__(self, path: str | Path, max_attempt_rows_per_run: int = 200000) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), isolation_level=None, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.executescript(SCHEMA)
        self.max_attempt_rows_per_run = max(0, int(max_attempt_rows_per_run))
        self._attempt_seen: dict[str, int] = {}
        self._attempt_truncated: set[str] = set()
        columns = {row[1] for row in self.conn.execute("PRAGMA table_info(request_attempts)")}
        if "duration_ms" not in columns:
            self.conn.execute("ALTER TABLE request_attempts ADD COLUMN duration_ms INTEGER NOT NULL DEFAULT 0")
        category_columns = {row[1] for row in self.conn.execute("PRAGMA table_info(run_categories)")}
        for name, ddl in (
            ("compliant_total", "INTEGER"),
            ("compliant_coverage", "REAL"),
            ("pagination_disallowed", "INTEGER NOT NULL DEFAULT 0"),
            ("listing_pages", "INTEGER NOT NULL DEFAULT 0"),
            ("subcategory_pages", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if name not in category_columns:
                self.conn.execute(f"ALTER TABLE run_categories ADD COLUMN {name} {ddl}")

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def transaction(self):
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")

    # ------------------------------------------------------------------ runs
    def create_run(
        self,
        run_id: str,
        config: dict,
        started_at: datetime,
        deadline_wall: datetime,
        budget_seconds: float,
        strategy: str,
    ) -> None:
        now = iso(started_at)
        self.conn.execute(
            """INSERT INTO runs (run_id, config_json, status, started_at, updated_at,
                                 deadline_wall, budget_seconds, strategy)
               VALUES (?, ?, 'running', ?, ?, ?, ?, ?)""",
            (run_id, compact_json(config), now, now, iso(deadline_wall), budget_seconds, strategy),
        )

    def get_run(self, run_id: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        return dict(row) if row else None

    def save_report(self, run_id: str, report: dict, now: datetime) -> None:
        self.conn.execute(
            """INSERT INTO run_reports (run_id, report_json, updated_at)
               VALUES (?, ?, ?)
               ON CONFLICT(run_id) DO UPDATE SET
                 report_json=excluded.report_json, updated_at=excluded.updated_at""",
            (run_id, compact_json(report), iso(now)),
        )

    def get_report(self, run_id: str) -> dict | None:
        row = self.conn.execute(
            "SELECT report_json FROM run_reports WHERE run_id=?", (run_id,)
        ).fetchone()
        if not row:
            return None
        value = _json_load(row["report_json"], None)
        # Only a JSON object is a report; a corrupt scalar/list is treated as absent.
        return value if isinstance(value, dict) else None

    def find_latest_run(self) -> dict | None:
        row = self.conn.execute("SELECT * FROM runs ORDER BY started_at DESC LIMIT 1").fetchone()
        return dict(row) if row else None

    def update_run(self, run_id: str, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = iso(datetime.now().astimezone())
        columns = ", ".join(f"{key}=?" for key in fields)
        self.conn.execute(
            f"UPDATE runs SET {columns} WHERE run_id=?", (*fields.values(), run_id)
        )

    # ------------------------------------------------------------ categories
    def upsert_category(self, category: CategoryRef, now: datetime) -> None:
        self.conn.execute(
            """INSERT INTO categories (category_id, url, name, path, level, parent_url,
                                       discovered_from, discovered_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(category_id) DO UPDATE SET
                 url=excluded.url, name=excluded.name, path=excluded.path,
                 level=excluded.level, parent_url=excluded.parent_url,
                 discovered_from=excluded.discovered_from""",
            (
                category.category_id,
                category.url,
                category.name,
                category.path,
                category.level,
                category.parent_url,
                category.discovered_from,
                iso(now),
            ),
        )

    def start_run_category(self, run_id: str, category: CategoryRef, strategy: str) -> None:
        self.conn.execute(
            """INSERT INTO run_categories (run_id, category_id, url, name, strategy)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(run_id, category_id) DO UPDATE SET strategy=excluded.strategy""",
            (run_id, category.category_id, category.url, category.name, strategy),
        )

    def commit_page(self, run_id: str, category_id: str, page: int, observation: dict, now: datetime) -> None:
        with self.transaction() as conn:
            conn.execute(
                """INSERT INTO run_pages (run_id, category_id, page, data_json, updated_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(run_id, category_id, page) DO UPDATE SET
                     data_json=excluded.data_json, updated_at=excluded.updated_at""",
                (run_id, category_id, page, compact_json(observation), iso(now)),
            )
            rows = conn.execute(
                "SELECT data_json FROM run_pages WHERE run_id=? AND category_id=?",
                (run_id, category_id),
            ).fetchall()
            observations = [_json_load(row["data_json"], {}) for row in rows]
            self._recompute_category(conn, run_id, category_id, observations)

    def _recompute_category(self, conn, run_id: str, category_id: str, observations: list[dict]) -> None:
        cards_raw = promo = invalid = valid = 0
        urls: set[str] = set()
        published = None
        pagination_disallowed = 0
        subcategory_pages = 0
        pages = sorted({o.get("page") for o in observations if o.get("page") is not None})
        for obs in observations:
            dom_anchors = obs.get("dom_anchors")
            cards = obs.get("cards") or []
            cards_raw += int(dom_anchors) if dom_anchors is not None and int(dom_anchors) > 0 else len(cards)
            promo += int(obs.get("dom_promo") or 0)
            for card in cards:
                if card.get("is_promo"):
                    promo += 1
                elif card.get("canonical_url"):
                    valid += 1
                    urls.add(card["canonical_url"])
                else:
                    invalid += 1
            if obs.get("pagination_disallowed"):
                pagination_disallowed = 1
            if obs.get("label") not in (None, "parent"):
                subcategory_pages += 1
            if obs.get("label") == "parent" and obs.get("total_text"):
                published = obs["total_text"]
            elif obs.get("total_text"):
                published = max(published or 0, obs["total_text"])
        dup = valid - len(urls)
        page_range = f"1-{max(pages)}" if pages else None
        conn.execute(
            """UPDATE run_categories SET pages_visited=?, page_range=?, published_total=?,
                   cards_raw=?, cards_promo=?, cards_invalid=?, cards_valid=?,
                   refs_unique=?, duplicate_refs=?, compliant_total=?,
                   pagination_disallowed=?, listing_pages=?, subcategory_pages=?
               WHERE run_id=? AND category_id=?""",
            (
                len(pages),
                page_range,
                published,
                cards_raw,
                promo,
                invalid,
                valid,
                len(urls),
                dup,
                len(urls),
                pagination_disallowed,
                len(pages),
                subcategory_pages,
                run_id,
                category_id,
            ),
        )
        self._refresh_category_details(conn, run_id, category_id)

    def _refresh_category_details(self, conn, run_id: str, category_id: str) -> None:
        rows = conn.execute(
            "SELECT status, reasons_json FROM run_items WHERE run_id=? AND category_id=?",
            (run_id, category_id),
        ).fetchall()
        ok = failed = merged = 0
        for row in rows:
            if row["status"] == ItemStatus.OK.value:
                ok += 1
                if "merged_canonical" in (row["reasons_json"] or ""):
                    merged += 1
            elif row["status"] in (ItemStatus.FAILED.value, ItemStatus.BLOCKED.value):
                failed += 1
        row = conn.execute(
            "SELECT compliant_total FROM run_categories WHERE run_id=? AND category_id=?",
            (run_id, category_id),
        ).fetchone()
        compliant_total = row["compliant_total"] if row else None
        coverage = (ok / compliant_total) if compliant_total else None
        conn.execute(
            "UPDATE run_categories SET details_ok=?, details_failed=?, merged=?, compliant_coverage=? "
            "WHERE run_id=? AND category_id=?",
            (ok, failed, merged, coverage, run_id, category_id),
        )

    def set_category_outcome(
        self,
        run_id: str,
        category_id: str,
        status: CategoryStatus,
        reasons: list[str],
        last_page_evidence: str | None = None,
    ) -> None:
        self.conn.execute(
            "UPDATE run_categories SET status=?, reasons_json=?, last_page_evidence=? WHERE run_id=? AND category_id=?",
            (status.value, compact_json(sorted(set(reasons))), last_page_evidence, run_id, category_id),
        )

    def get_run_category(self, run_id: str, category_id: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM run_categories WHERE run_id=? AND category_id=?", (run_id, category_id)
        ).fetchone()
        return dict(row) if row else None

    def list_run_categories(self, run_id: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM run_categories WHERE run_id=? ORDER BY name", (run_id,)
        ).fetchall()
        return [dict(row) for row in rows]

    # ----------------------------------------------------------------- items
    def add_item(self, run_id: str, ref: dict, now: datetime) -> None:
        self.conn.execute(
            """INSERT INTO run_items (run_id, item_id, category_id, target_ref, url,
                   page, position, status, source, name_hint, sku_hint, price_hint,
                   image_hint, brand_hint, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(run_id, item_id) DO UPDATE SET
                 page=excluded.page, position=excluded.position,
                 source=CASE WHEN excluded.source='pending_backfill'
                             THEN excluded.source ELSE run_items.source END,
                 name_hint=COALESCE(excluded.name_hint, run_items.name_hint),
                 sku_hint=COALESCE(excluded.sku_hint, run_items.sku_hint),
                 price_hint=COALESCE(excluded.price_hint, run_items.price_hint),
                 image_hint=COALESCE(excluded.image_hint, run_items.image_hint),
                 brand_hint=COALESCE(excluded.brand_hint, run_items.brand_hint)""",
            (
                run_id,
                ref["item_id"],
                ref["category_id"],
                ref["target_ref"],
                ref["url"],
                ref.get("page"),
                ref.get("position"),
                ref.get("source", "listing"),
                ref.get("name"),
                ref.get("sku"),
                ref.get("price"),
                ref.get("image"),
                ref.get("brand"),
                iso(now),
            ),
        )

    def add_items(self, run_id: str, refs: Iterable[dict], now: datetime) -> None:
        with self.transaction() as conn:
            for ref in refs:
                self.conn.execute(
                    """INSERT INTO run_items (run_id, item_id, category_id, target_ref, url,
                           page, position, status, source, name_hint, sku_hint, price_hint,
                           image_hint, brand_hint, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(run_id, item_id) DO UPDATE SET
                         page=excluded.page, position=excluded.position,
                         name_hint=COALESCE(excluded.name_hint, run_items.name_hint),
                         sku_hint=COALESCE(excluded.sku_hint, run_items.sku_hint),
                         price_hint=COALESCE(excluded.price_hint, run_items.price_hint),
                         image_hint=COALESCE(excluded.image_hint, run_items.image_hint),
                         brand_hint=COALESCE(excluded.brand_hint, run_items.brand_hint)""",
                    (
                        run_id,
                        ref["item_id"],
                        ref["category_id"],
                        ref["target_ref"],
                        ref["url"],
                        ref.get("page"),
                        ref.get("position"),
                        ref.get("source", "listing"),
                        ref.get("name"),
                        ref.get("sku"),
                        ref.get("price"),
                        ref.get("image"),
                        ref.get("brand"),
                        iso(now),
                    ),
                )
            for category_id in {r["category_id"] for r in refs}:
                self._refresh_category_details(conn, run_id, category_id)

    def update_item(
        self,
        run_id: str,
        item_id: str,
        status: ItemStatus,
        reasons: list[str] | None = None,
        product_id: str | None = None,
        attempts: int | None = None,
        retry_at: datetime | None = None,
        now: datetime | None = None,
        backfill_count: int | None = None,
    ) -> None:
        fields = ["status=?", "reasons_json=?", "updated_at=?"]
        values: list[Any] = [status.value, compact_json(sorted(set(reasons or []))), iso(now or datetime.now().astimezone())]
        if product_id is not None:
            fields.append("product_id=?")
            values.append(product_id)
        if attempts is not None:
            fields.append("attempts=?")
            values.append(attempts)
        if retry_at is not None:
            fields.append("retry_at=?")
            values.append(iso(retry_at))
        if backfill_count is not None:
            fields.append("backfill_count=?")
            values.append(backfill_count)
        values.extend([run_id, item_id])
        self.conn.execute(
            f"UPDATE run_items SET {', '.join(fields)} WHERE run_id=? AND item_id=?", tuple(values)
        )

    def requeue_item(self, run_id: str, item_id: str, now: datetime, reason: str = "backfill") -> None:
        self.conn.execute(
            """UPDATE run_items SET status='pending', backfill_count=backfill_count+1,
                   reasons_json=?, source='backfill', updated_at=?
               WHERE run_id=? AND item_id=?""",
            (compact_json([reason]), iso(now), run_id, item_id),
        )

    def get_items(self, run_id: str, statuses: list[ItemStatus] | None = None) -> list[dict]:
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            rows = self.conn.execute(
                f"SELECT * FROM run_items WHERE run_id=? AND status IN ({placeholders}) ORDER BY rowid",
                (run_id, *[s.value for s in statuses]),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM run_items WHERE run_id=? ORDER BY rowid", (run_id,)
            ).fetchall()
        return [dict(row) for row in rows]

    def count_items(self, run_id: str) -> dict[str, int]:
        rows = self.conn.execute(
            "SELECT status, COUNT(*) AS n FROM run_items WHERE run_id=? GROUP BY status", (run_id,)
        ).fetchall()
        return {row["status"]: row["n"] for row in rows}

    def detail_progress(self, run_id: str) -> dict[str, int]:
        """D2 denominator/numerator (PRD FR-21).

        The denominator excludes 400/401/404/410, robots denials, deferred and
        circuit-open items. Gone items never enter it; 400/401 are stored as
        failed with an explicit neutral reason; robots denials are stored as
        blocked with a robots reason.
        """
        rows = self.conn.execute(
            "SELECT status, reasons_json FROM run_items WHERE run_id=?", (run_id,)
        ).fetchall()
        counts: dict[str, int] = {}
        terminated = 0
        failures = 0
        for row in rows:
            status = row["status"]
            counts[status] = counts.get(status, 0) + 1
            reasons = _json_load(row["reasons_json"], [])
            if status == ItemStatus.OK.value:
                terminated += 1
            elif status == ItemStatus.FAILED.value:
                if any(str(reason) in ("http_400_neutral", "http_401_neutral") for reason in reasons):
                    continue
                terminated += 1
                failures += 1
            elif status == ItemStatus.BLOCKED.value:
                if any("robots_denied" in str(reason) for reason in reasons):
                    continue
                terminated += 1
                failures += 1
        return {"terminated": terminated, "failures": failures, "counts": counts}

    # --------------------------------------------------------------- details
    def commit_product(
        self,
        run_id: str,
        item_id: str,
        product: ProductData,
        category: CategoryRef,
        page: int | None,
        position: int | None,
        replace_variants: bool = True,
        extra_reasons: list[str] | None = None,
        category_source: str | None = None,
    ) -> None:
        now_iso = iso(product.scraped_at)
        data = self._product_snapshot(product)
        variant_rows = [v.model_dump(mode="json") for v in product.variants]
        category_entry = {
            "category_id": category.category_id,
            "name": category.name,
            "url": category.url,
            "path": category.path,
            "source": category_source or "listing",
            "page": page,
            "position": position,
        }
        with self.transaction() as conn:
            existing = conn.execute(
                "SELECT categories_json, data_json, variants_json FROM run_products WHERE run_id=? AND product_id=?",
                (run_id, product.product_id),
            ).fetchone()
            categories = [category_entry]
            if existing:
                prior = _json_load(existing["categories_json"], [])
                by_id = {c["category_id"]: c for c in prior}
                by_id[category.category_id] = category_entry
                categories = list(by_id.values())

            conn.execute(
                """INSERT INTO products (product_id, canonical_url, source_url, name, brand,
                       group_sku, category_path, description, price_min_minor, price_max_minor,
                       currency, price_source, pack_size, availability, images_json, specs_json,
                       alternatives_json, recommendation_status, field_states_json,
                       first_seen_run, last_seen_run, scraped_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(product_id) DO UPDATE SET
                     source_url=excluded.source_url, name=excluded.name, brand=excluded.brand,
                     group_sku=excluded.group_sku, category_path=excluded.category_path,
                     description=excluded.description, price_min_minor=excluded.price_min_minor,
                     price_max_minor=excluded.price_max_minor, currency=excluded.currency,
                     price_source=excluded.price_source, pack_size=excluded.pack_size,
                     availability=excluded.availability, images_json=excluded.images_json,
                     specs_json=excluded.specs_json, alternatives_json=excluded.alternatives_json,
                     recommendation_status=excluded.recommendation_status,
                     field_states_json=excluded.field_states_json,
                     last_seen_run=excluded.last_seen_run, scraped_at=excluded.scraped_at""",
                (
                    product.product_id,
                    product.canonical_url,
                    product.source_url,
                    product.name,
                    product.brand,
                    product.group_sku,
                    product.category_path,
                    product.description,
                    _minor(product.price_min),
                    _minor(product.price_max),
                    product.currency,
                    product.price_source,
                    product.pack_size,
                    product.availability,
                    compact_json(product.images),
                    compact_json([s.model_dump(exclude_none=True) for s in product.specs]),
                    compact_json([a.model_dump() for a in product.alternatives]),
                    product.recommendation_status,
                    compact_json({k: v.model_dump(mode="json") for k, v in product.fields.items()}),
                    run_id,
                    run_id,
                    now_iso,
                ),
            )

            if replace_variants:
                skus = [v.variant_sku for v in product.variants]
                if skus:
                    placeholders = ",".join("?" for _ in skus)
                    conn.execute(
                        f"DELETE FROM variants WHERE product_id=? AND variant_sku NOT IN ({placeholders})",
                        (product.product_id, *skus),
                    )
                else:
                    conn.execute("DELETE FROM variants WHERE product_id=?", (product.product_id,))

            for variant in product.variants:
                conn.execute(
                    """INSERT INTO variants (product_id, variant_sku, variant_name, price_minor,
                           currency, availability, pack_size, image_url, attributes_json, source)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(product_id, variant_sku) DO UPDATE SET
                         variant_name=excluded.variant_name, price_minor=excluded.price_minor,
                         currency=excluded.currency, availability=excluded.availability,
                         pack_size=excluded.pack_size, image_url=excluded.image_url,
                         attributes_json=excluded.attributes_json, source=excluded.source""",
                    (
                        product.product_id,
                        variant.variant_sku,
                        variant.name,
                        _minor(variant.price),
                        variant.currency,
                        variant.availability,
                        variant.pack_size,
                        variant.image_url,
                        compact_json(variant.attributes),
                        variant.source,
                    ),
                )

            conn.execute(
                """INSERT INTO product_categories (product_id, category_id, source_run_id, page, position)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(product_id, category_id) DO UPDATE SET
                     source_run_id=excluded.source_run_id, page=excluded.page,
                     position=excluded.position""",
                (product.product_id, category.category_id, run_id, page, position),
            )

            conn.execute(
                """INSERT INTO run_products (run_id, product_id, data_json, variants_json,
                       categories_json, scraped_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(run_id, product_id) DO UPDATE SET
                     data_json=excluded.data_json, variants_json=excluded.variants_json,
                     categories_json=excluded.categories_json, scraped_at=excluded.scraped_at""",
                (
                    run_id,
                    product.product_id,
                    compact_json(data),
                    compact_json(variant_rows),
                    compact_json(categories),
                    now_iso,
                ),
            )
            reasons = list(extra_reasons or [])
            conn.execute(
                """UPDATE run_items SET status='ok', product_id=?, reasons_json=?,
                       updated_at=? WHERE run_id=? AND item_id=?""",
                (
                    product.product_id,
                    compact_json(sorted(set(reasons))),
                    now_iso,
                    run_id,
                    item_id,
                ),
            )
            self._refresh_category_details(conn, run_id, category.category_id)

    @staticmethod
    def _product_snapshot(product: ProductData) -> dict:
        return {
            "product_id": product.product_id,
            "canonical_url": product.canonical_url,
            "source_url": product.source_url,
            "name": product.name,
            "brand": product.brand,
            "group_sku": product.group_sku,
            "category_path": product.category_path,
            "description": product.description,
            "price_min": str(product.price_min) if product.price_min is not None else None,
            "price_max": str(product.price_max) if product.price_max is not None else None,
            "currency": product.currency,
            "price_source": product.price_source,
            "pack_size": product.pack_size,
            "availability": product.availability,
            "images": product.images,
            "specs": [s.model_dump(exclude_none=True) for s in product.specs],
            "alternatives": [a.model_dump() for a in product.alternatives],
            "recommendation_status": product.recommendation_status,
            "fields": {k: v.model_dump(mode="json") for k, v in product.fields.items()},
            "sources": product.sources,
            "scraped_at": product.scraped_at.isoformat(),
        }

    # -------------------------------------------------------------- attempts
    def record_attempt(
        self,
        run_id: str,
        phase: str,
        url_scrubbed: str,
        attempt: int,
        outcome: str,
        status_code: int | None = None,
        reason: str | None = None,
        delay_ms: int = 0,
        item_id: str | None = None,
        category_id: str | None = None,
        now: datetime | None = None,
        duration_ms: int = 0,
    ) -> bool:
        """Insert one L1 row. Returns False when the per-run cap samples it out."""
        validate_phase(phase)
        validate_outcome(outcome)
        seen = self._attempt_seen.get(run_id)
        if seen is None:
            seen = self.conn.execute(
                "SELECT COUNT(*) n FROM request_attempts WHERE run_id=?", (run_id,)
            ).fetchone()["n"]
        keep = True
        if self.max_attempt_rows_per_run and seen >= self.max_attempt_rows_per_run:
            self._attempt_truncated.add(run_id)
            # Deterministic cap: retain the first N attempts and mark the run
            # as truncated so the report does not imply full fidelity.
            keep = False
        self._attempt_seen[run_id] = seen + 1
        if not keep:
            return False
        self.conn.execute(
            """INSERT INTO request_attempts (run_id, item_id, category_id, phase, url_scrubbed,
                   attempt, status_code, outcome, reason, delay_ms, duration_ms, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                run_id,
                item_id,
                category_id,
                phase,
                url_scrubbed,
                attempt,
                status_code,
                outcome,
                str(reason)[:200] if reason else reason,
                delay_ms,
                int(duration_ms),
                iso(now or datetime.now().astimezone()),
            ),
        )
        return True

    def attempts_truncated(self, run_id: str) -> bool:
        if run_id in self._attempt_truncated:
            return True
        row = self.conn.execute(
            "SELECT value FROM checkpoint_meta WHERE run_id=? AND key='attempts_truncated'",
            (run_id,),
        ).fetchone()
        if not row:
            return False
        return _json_load(row["value"], False) is True

    def add_event(
        self,
        run_id: str,
        kind: str,
        status: str | None = None,
        reason: str | None = None,
        category_id: str | None = None,
        scope: str | None = None,
        url_scrubbed: str | None = None,
        payload: dict | None = None,
        now: datetime | None = None,
    ) -> None:
        kind = normalize_event_kind(kind)
        payload_json = compact_json(payload or {})
        if len(payload_json.encode("utf-8")) > 4096:
            payload_json = compact_json({"truncated": True, "keys": sorted((payload or {}).keys())})
        self.conn.execute(
            """INSERT INTO run_events (run_id, kind, category_id, scope, url_scrubbed,
                   status, reason, payload_json, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                run_id,
                kind,
                category_id,
                scope,
                url_scrubbed,
                status,
                str(reason)[:200] if reason else reason,
                payload_json,
                iso(now or datetime.now().astimezone()),
            ),
        )

    # -------------------------------------------------------------- circuits
    def save_circuit_states(self, run_id: str, rows: list[dict], now: datetime) -> None:
        with self.transaction() as conn:
            self._write_circuit(conn, run_id, rows, now)

    def _write_circuit(self, conn, run_id: str, rows: list[dict], now: datetime) -> None:
        conn.execute("DELETE FROM circuit_state WHERE run_id=?", (run_id,))
        for row in rows:
            conn.execute(
                """INSERT INTO circuit_state (run_id, scope, key, state, failures, opens,
                       cooldown_multiplier, open_until, epoch, probe_epoch, probe_lease_until,
                       opened_by_host, opened_at, open_total_seconds, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    run_id,
                    row["scope"],
                    row["key"],
                    row["state"],
                    row["failures"],
                    row["opens"],
                    row["cooldown_multiplier"],
                    row["open_until"],
                    row["epoch"],
                    row["probe_epoch"],
                    row["probe_lease_until"],
                    row["opened_by_host"],
                    row["opened_at"],
                    row["open_total_seconds"],
                    iso(now),
                ),
            )

    def load_circuit_states(self, run_id: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM circuit_state WHERE run_id=?", (run_id,)
        ).fetchall()
        return [dict(row) for row in rows]

    # -------------------------------------------------------------- backfill
    def pending_backfill_rows(self) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM pending_backfill ORDER BY updated_at").fetchall()
        return [dict(row) for row in rows]

    def delete_pending_backfill(self, item_ids: Iterable[str]) -> None:
        ids = list(item_ids)
        if not ids:
            return
        self.conn.executemany("DELETE FROM pending_backfill WHERE item_id=?", [(i,) for i in ids])

    def replace_pending_backfill(self, rows: list[dict], now: datetime) -> None:
        with self.transaction() as conn:
            conn.execute("DELETE FROM pending_backfill")
            for row in rows:
                conn.execute(
                    """INSERT INTO pending_backfill (item_id, target_ref, url, category_id,
                           attempts, backfill_count, retry_at, reason, first_seen_run, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        row["item_id"],
                        row["target_ref"],
                        row["url"],
                        row["category_id"],
                        row.get("attempts", 0),
                        row.get("backfill_count", 0),
                        row.get("retry_at"),
                        row.get("reason"),
                        row.get("first_seen_run", ""),
                        iso(now),
                    ),
                )

    # ------------------------------------------------------------ checkpoint
    def checkpoint(
        self,
        run_id: str,
        *,
        circuit_rows: list[dict],
        meta: dict[str, Any],
        pending_rows: list[dict],
        manifest_entries: list[dict],
        manifest_path: Path,
        run_status: str,
        degradation: dict,
        now: datetime,
    ) -> str:
        meta = dict(meta)
        meta.setdefault("attempts_truncated", self.attempts_truncated(run_id))
        meta.setdefault("max_attempt_rows_per_run", self.max_attempt_rows_per_run)
        manifest_bytes = json.dumps(
            {"run_id": run_id, "generated_at": iso(now), "items": manifest_entries},
            ensure_ascii=False,
            indent=1,
        ).encode("utf-8")
        digest = hashlib.sha256(manifest_bytes).hexdigest()
        manifest_path = Path(manifest_path)
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = manifest_path.with_name(manifest_path.name + ".tmp")
        written: list[Path] = []
        try:
            with self.transaction() as conn:
                self._write_circuit(conn, run_id, circuit_rows, now)
                for key, value in meta.items():
                    conn.execute(
                        """INSERT INTO checkpoint_meta (run_id, key, value, updated_at)
                           VALUES (?, ?, ?, ?)
                           ON CONFLICT(run_id, key) DO UPDATE SET value=excluded.value,
                             updated_at=excluded.updated_at""",
                        (run_id, key, compact_json(value), iso(now)),
                    )
                conn.execute("DELETE FROM pending_backfill")
                for row in pending_rows:
                    conn.execute(
                        """INSERT INTO pending_backfill (item_id, target_ref, url, category_id,
                               attempts, backfill_count, retry_at, reason, first_seen_run, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            row["item_id"],
                            row["target_ref"],
                            row["url"],
                            row["category_id"],
                            row.get("attempts", 0),
                            row.get("backfill_count", 0),
                            row.get("retry_at"),
                            row.get("reason"),
                            row.get("first_seen_run", run_id),
                            iso(now),
                        ),
                    )
                conn.execute(
                    """INSERT INTO run_manifests (run_id, path, sha256, item_count, generated_at)
                       VALUES (?, ?, ?, ?, ?)
                       ON CONFLICT(run_id) DO UPDATE SET path=excluded.path,
                         sha256=excluded.sha256, item_count=excluded.item_count,
                         generated_at=excluded.generated_at""",
                    (run_id, str(manifest_path), digest, len(manifest_entries), iso(now)),
                )
                conn.execute(
                    "UPDATE runs SET status=?, degradation_level=?, degradation_json=?, updated_at=? WHERE run_id=?",
                    (run_status, degradation.get("degradation_level", 0), compact_json(degradation), iso(now), run_id),
                )
                written.append(temp_path)
                with open(temp_path, "wb") as handle:
                    handle.write(manifest_bytes)
                    handle.flush()
                    os.fsync(handle.fileno())
                written.append(manifest_path)
                os.replace(temp_path, manifest_path)
                try:
                    dir_fd = os.open(str(manifest_path.parent), os.O_RDONLY)
                    try:
                        os.fsync(dir_fd)
                    finally:
                        os.close(dir_fd)
                except OSError:
                    pass  # not supported on this platform (e.g. Windows)
        except Exception:
            for path in written:
                try:
                    if path.exists():
                        path.unlink()
                except OSError:
                    pass
            raise
        return digest

    # ---------------------------------------------------------------- report
    def export_snapshot(self, run_id: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM run_products WHERE run_id=? ORDER BY product_id", (run_id,)
        ).fetchall()
        result = []
        for row in rows:
            result.append(
                {
                    "data": _json_load(row["data_json"], {}),
                    "variants": _json_load(row["variants_json"], []),
                    "categories": _json_load(row["categories_json"], []),
                }
            )
        return result

    def aggregate_counts(self, run_id: str) -> dict:
        outcomes = {
            row["outcome"]: row["n"]
            for row in self.conn.execute(
                "SELECT outcome, COUNT(*) n FROM request_attempts WHERE run_id=? GROUP BY outcome",
                (run_id,),
            ).fetchall()
        }
        statuses = {
            str(row["status_code"]): row["n"]
            for row in self.conn.execute(
                "SELECT status_code, COUNT(*) n FROM request_attempts WHERE run_id=? AND status_code IS NOT NULL GROUP BY status_code",
                (run_id,),
            ).fetchall()
        }
        retries = self.conn.execute(
            "SELECT COUNT(*) n FROM request_attempts WHERE run_id=? AND outcome='retry'",
            (run_id,),
        ).fetchone()["n"]
        attempts = self.conn.execute(
            "SELECT COUNT(*) n FROM request_attempts WHERE run_id=? AND outcome<>'backoff'",
            (run_id,),
        ).fetchone()["n"]
        phases = {
            row["phase"]: row["n"]
            for row in self.conn.execute(
                "SELECT phase, COUNT(*) n FROM request_attempts WHERE run_id=? GROUP BY phase",
                (run_id,),
            ).fetchall()
        }
        phases_non_backoff = {
            row["phase"]: row["n"]
            for row in self.conn.execute(
                "SELECT phase, COUNT(*) n FROM request_attempts WHERE run_id=? "
                "AND outcome<>'backoff' GROUP BY phase",
                (run_id,),
            ).fetchall()
        }
        total_rows = self.conn.execute(
            "SELECT COUNT(*) n FROM request_attempts WHERE run_id=?", (run_id,)
        ).fetchone()["n"]
        scan_attempts = self.conn.execute(
            "SELECT COUNT(*) n FROM request_attempts WHERE run_id=? "
            "AND category_id='reverse_scan' AND outcome<>'backoff'",
            (run_id,),
        ).fetchone()["n"]
        return {
            "source": "request_attempts",
            "rows": total_rows,
            "attempts": attempts,
            "retries": retries,
            "scan_attempts": scan_attempts,
            "outcomes": outcomes,
            "http_status": statuses,
            "phases": phases,
            "phases_non_backoff": phases_non_backoff,
        }

    def logging_stats(self, run_id: str) -> dict:
        rows = self.conn.execute(
            "SELECT phase, outcome, duration_ms, delay_ms FROM request_attempts WHERE run_id=?",
            (run_id,),
        ).fetchall()
        by_phase: dict[str, int] = {}
        by_outcome: dict[str, int] = {}
        durations: list[int] = []
        phase_durations: dict[str, list[int]] = {}
        for row in rows:
            by_phase[row["phase"]] = by_phase.get(row["phase"], 0) + 1
            by_outcome[row["outcome"]] = by_outcome.get(row["outcome"], 0) + 1
            values = row["duration_ms"]
            if values is not None:
                durations.append(int(values))
                phase_durations.setdefault(row["phase"], []).append(int(values))
        durations.sort()

        def percentile(values: list[int], q: float) -> int | None:
            if not values:
                return None
            index = min(len(values) - 1, max(0, int(round((len(values) - 1) * q))))
            return values[index]

        event_rows = self.conn.execute(
            "SELECT kind, COUNT(*) n FROM run_events WHERE run_id=? GROUP BY kind", (run_id,)
        ).fetchall()
        by_kind = {row["kind"]: row["n"] for row in event_rows}
        return {
            "request_attempts": len(rows),
            "attempts_non_backoff": sum(
                count for outcome, count in by_outcome.items() if outcome != "backoff"
            ),
            "by_phase": by_phase,
            "by_outcome": by_outcome,
            "duration_ms": {
                "count": len(durations),
                "min": durations[0] if durations else None,
                "max": durations[-1] if durations else None,
                "avg": round(sum(durations) / len(durations), 1) if durations else None,
                "p95": percentile(durations, 0.95),
            },
            "phase_duration_ms": {
                phase: {
                    "count": len(values),
                    "min": min(values),
                    "max": max(values),
                    "avg": round(sum(values) / len(values), 1),
                }
                for phase, values in phase_durations.items()
            },
            "run_events": sum(by_kind.values()),
            "by_kind": by_kind,
            "truncated": self.attempts_truncated(run_id),
        }

    def llm_usage(self, run_id: str) -> dict:
        """Resume-safe LLM attempt/wait usage derived from authoritative events."""
        rows = self.conn.execute(
            "SELECT status, payload_json FROM run_events WHERE run_id=? AND kind='llm'",
            (run_id,),
        ).fetchall()
        attempts = 0
        duration_ms = 0
        for row in rows:
            payload = _json_load(row["payload_json"], {})
            if payload.get("provider") and payload.get("duration_ms") is not None:
                attempts += 1
                duration_ms += int(payload["duration_ms"])
        return {"attempts": attempts, "duration_seconds": duration_ms / 1000.0}

    def llm_stats(self, run_id: str) -> dict:
        rows = self.conn.execute(
            "SELECT status, payload_json, created_at FROM run_events WHERE run_id=? AND kind='llm' ORDER BY id",
            (run_id,),
        ).fetchall()
        terminal = {
            "adopted",
            "abstained",
            "rejected",
            "failed",
            "skipped_no_key",
            "skipped_no_evidence",
            "skipped_budget",
            "skipped_degraded",
        }
        by_status: dict[str, int] = {}
        by_provider: dict[str, dict] = {}
        rejected: dict[str, int] = {}
        durations: list[int] = []
        tokens = {"prompt": 0, "completion": 0, "total": 0}
        evidence_hashes: list[str] = []
        models: set[str] = set()
        tasks = 0
        adopted_product_fields = 0
        adopted_variant_fields = 0
        for row in rows:
            status = row["status"] or "unknown"
            payload = _json_load(row["payload_json"], {})
            by_status[status] = by_status.get(status, 0) + 1
            if status in terminal:
                tasks += 1
            provider = payload.get("provider")
            if provider:
                entry = by_provider.setdefault(
                    provider,
                    {"events": 0, "models": [], "duration_ms": 0, "tokens": {"prompt": 0, "completion": 0, "total": 0}},
                )
                entry["events"] += 1
                model = payload.get("model")
                if model and model not in entry["models"]:
                    entry["models"].append(model)
                    models.add(model)
                if payload.get("duration_ms") is not None:
                    entry["duration_ms"] += int(payload["duration_ms"])
                usage = payload.get("tokens") or {}
                if isinstance(usage, dict):
                    for source, target in (
                        ("prompt_tokens", "prompt"),
                        ("completion_tokens", "completion"),
                        ("total_tokens", "total"),
                    ):
                        if isinstance(usage.get(source), (int, float)):
                            entry["tokens"][target] += int(usage[source])
            if payload.get("duration_ms") is not None:
                durations.append(int(payload["duration_ms"]))
            if status == "adopted":
                if payload.get("adopted_product"):
                    adopted_product_fields += 1
                adopted_variant_fields += len(payload.get("adopted_variants") or [])
            for reason in payload.get("rejected") or []:
                key = str(reason).split(":", 1)[0][:80]
                rejected[key] = rejected.get(key, 0) + 1
            usage = payload.get("tokens") or {}
            if isinstance(usage, dict):
                for source, target in (
                    ("prompt_tokens", "prompt"),
                    ("completion_tokens", "completion"),
                    ("total_tokens", "total"),
                ):
                    if isinstance(usage.get(source), (int, float)):
                        tokens[target] += int(usage[source])
            evidence = payload.get("evidence_sha256")
            if evidence and evidence not in evidence_hashes and len(evidence_hashes) < 20:
                evidence_hashes.append(evidence)
        durations.sort()
        return {
            "tasks": tasks,
            "events": len(rows),
            "by_status": by_status,
            "by_provider": by_provider,
            "models": sorted(models),
            "adopted": {
                "product_fields": adopted_product_fields,
                "variant_fields": adopted_variant_fields,
            },
            "rejected": rejected,
            "attempts": sum(entry["events"] for entry in by_provider.values()),
            "duration_ms": {
                "count": len(durations),
                "min": durations[0] if durations else None,
                "max": durations[-1] if durations else None,
                "avg": round(sum(durations) / len(durations), 1) if durations else None,
            },
            "tokens": tokens,
            "evidence_sha256": evidence_hashes,
        }

    def field_coverage(self, run_id: str) -> dict:
        rows = self.conn.execute(
            "SELECT data_json FROM run_products WHERE run_id=?", (run_id,)
        ).fetchall()
        counters: dict[str, dict[str, int]] = {}
        for row in rows:
            data = _json_load(row["data_json"], {})
            for field, observation in (data.get("fields") or {}).items():
                status = observation.get("status", "unknown") if isinstance(observation, dict) else str(observation)
                counters.setdefault(field, {}).setdefault(status, 0)
                counters[field][status] += 1
        return {"products": len(rows), "fields": counters}

    def recommendation_coverage(self, run_id: str) -> dict:
        rows = self.conn.execute(
            "SELECT data_json FROM run_products WHERE run_id=?", (run_id,)
        ).fetchall()
        counts: dict[str, int] = {}
        for row in rows:
            data = _json_load(row["data_json"], {})
            status = data.get("recommendation_status", "not_attempted")
            counts[status] = counts.get(status, 0) + 1
        return counts


def _minor(value) -> int | None:
    if value is None:
        return None
    from decimal import Decimal

    return int((Decimal(str(value)) * 100).quantize(Decimal("1"), rounding="ROUND_HALF_UP"))


def database_digest(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()
