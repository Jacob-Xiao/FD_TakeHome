# Safco Dental Catalog Agent — Take-Home Prototype

An agent-based catalog extraction prototype for [Safco Dental Supply](https://www.safcodental.com).
It discovers categories from the public sitemap, traverses two target categories
(Dental Exam Gloves and Sutures & Surgical Products), extracts product and variant
data from product detail pages, normalizes it into SQLite, and exports reviewable
CSV samples plus a run report.

The prototype prioritizes: a **runnable slice**, **verifiable coverage**, **honest
failure states**, and a **production path** (retry → circuit breaker → run-level
degradation → checkpoint/resume). No LLM is required for the default flow.

> Verified live run: `run_id = 20261128T010507Z-9d3955` — **148 products, 810 variants,
> both categories complete** (Gloves 92 items / 8 pages; Sutures 56 / 5 pages).
> See `data/output/run_report.json` for the machine-readable record.

---

## 1. Architecture overview

```
                 ┌────────────────────────────────────────────────────────────┐
                 │                     Orchestrator                           │
                 │  run_id · config snapshot · deadline · reducer · checkpoint │
                 └───────┬───────────────┬───────────────────┬────────────────┘
                         │               │                   │
             ┌───────────▼──────┐  ┌─────▼─────────┐  ┌──────▼────────────┐
             │   Navigator      │  │  Classifier   │  │  Retry / Recovery  │
             │ sitemap discovery│  │ listing/detail│  │ retry, 429 defer,  │
             │ Playwright PLP   │  │ blocked/chall.│  │ circuit, D0–D3,    │
             │ Next pagination  │  └─────┬─────────┘  │ backfill, resume   │
             └───────────┬──────┘        │            └──────┬─────────────┘
                         │ ProductRef    │                   │
                 ┌───────▼───────────────▼───────────────────▼──────────────┐
                 │                     Extractor                            │
                 │  JSON-LD ProductGroup/Product → HTML fallback → browser   │
                 │  enrichment (bounds: sample per category)                │
                 └───────────────────────────┬──────────────────────────────┘
                                             │ RawProduct
                                  ┌──────────▼──────────┐
                                  │      Validator      │
                                  │ canonical/dedupe    │
                                  │ Decimal price, SKU  │
                                  └──────────┬──────────┘
                                             │ Product + Variant
                     ┌───────────────────────▼───────────────────────────┐
                     │                   SQLite Storage                   │
                     │ business rows + run snapshots + progress/checkpoint │
                     └───────────────┬───────────────────┬───────────────┘
                                     │                   │
                          ┌──────────▼────────┐  ┌───────▼──────────────┐
                          │  CSV / JSON export │  │ manifest + run report │
                          └───────────────────┘  └───────────────────────┘
```

### Site evidence that shaped the design (P0, 2026‑11‑28)

| Observation | Consequence |
| --- | --- |
| Magento 2 / Hyvä storefront; category PLPs are rendered by Algolia InstantSearch (`#instant-search-results-container`, `ais-Hits-item`, 12 results/page). | Listing needs a browser; cards must be distinguished from promo/empty tiles. |
| Server HTML contains a JSON‑LD `ItemList`, but only ~15 items — not the full category. | JSON‑LD on the PLP is used as a cross-check, not as the enumeration source. |
| `robots.txt` has `Disallow: /*?page=` and `Disallow: /*?p=`. A standards-compliant matcher blocks `?page=2`. | On the **site host**, the crawler never requests a `?page=` URL. It clicks the site's own **Next** control (which only issues an XHR) and blocks any disallowed request at both the HTTP and browser-route layers. The API fallback paginates Algolia's separate host (robots.txt 404 ⇒ unrestricted) with the page's embedded public search key. |
| Clicking Next changes the URL via `history.pushState` and issues `POST /1/indexes/*/queries` to `*.algolia.net`; the Algolia data host returns **404 for `/robots.txt`** (no restrictions). | UI pagination is the primary path, with a guarded browser route. The public Algolia query API (key embedded in the page) is a deterministic fallback when Chromium is unavailable. |
| PDPs expose `ProductGroup` + `hasVariant` + per-variant `offers.price/priceCurrency/availability` + `brand` + category path + `BreadcrumbList`. | Extraction is JSON‑LD first; HTML is the secondary source. |
| PDP specs area (`#product-details`) is a client-side placeholder; recommendation widgets (`relatedProducts`, `trendItems`, `frequentlyBoughtTogether`) are injected by JS. | Specs/recommendations are sampled with a bounded browser enrichment; unsampled items are recorded as `not_attempted`, never fabricated. |
| Published totals are visible in the UI: “Items 1–12 of 92” / “of 56”; Algolia reports `nbHits` and `nbPages`. | Coverage is reconciled against published totals, page ranges, and last-page evidence. |

---

## 2. Why this approach

- **Browser only where the browser is required.** Listing is dynamic and needs
  pagination through the site's own control; detail pages are complete in the
  server response, so 148 PDPs were fetched with `httpx` at 1 request/second.
- **One policy layer.** Every HTTP path (discovery, listing API, PDP) goes through
  `FetchClient`: robots check → rate limit → retry → circuit preflight. Browser
  navigations and sub-requests go through a Playwright route handler using the same
  robots rules. A robots-disallowed URL can neither be fetched nor navigated to.
- **No silent guesses.** Every item ends in `ok / gone / blocked / deferred /
  circuit_open / failed`. Every field carries a status (`observed`, `missing`,
  `not_present`, `failed`, `not_attempted`) and a source. Missing data stays missing.
- **Exports are reproducible.** Business rows are written with UPSERT semantics,
  while each run writes its own `run_products` snapshot. A second run that changes
  a price cannot rewrite the first run's sample.
- **SQLite is the checkpoint.** Business data, relations, item terminal state, and
  circuit/epoch/backfill state are committed together. `resume` replays the listing
  pages (to recover the plan), skips already-terminal detail items, and continues
  with the persisted cooldowns and degradation level.

---

## 3. Agent responsibilities

| Agent | Input → Output | Key behavior |
| --- | --- | --- |
| **Orchestrator** | `CrawlConfig` → `RunReport` | Owns `run_id`, config snapshot, monotonic deadline, unique degradation reducer; schedules discovery, enumeration, detail, backfill, checkpoint, export. |
| **Navigator** | public sitemap / PLP → `Category`, `ProductRef` | Sitemap discovery; Playwright pagination with Next-click progress verification; records page ranges, published totals, Algolia page state, robots decisions; bounded browser enrichment. |
| **Classifier** | HTTP status + main structure → `PageType` | Challenge/blocked first, then detail (ProductGroup/Product) vs listing (results container / ItemList) vs unknown. Nested product data inside a listing never flips the page type. |
| **Extractor** | PDP HTML → `RawProduct` | JSON‑LD `ProductGroup`/`Product`, `hasVariant`, offers, images, breadcrumbs; HTML tables/`dl` fallback; variant pack-size and availability normalization; alternative/recommendation status. |
| **Validator** | `RawProduct` → `Product`, `Variant` | Canonical URL + tracking-param removal; product identity; SKU dedupe; price aggregation (Decimal → integer minor units); 12-field status matrix; listing-only fallback for `D2`. |
| **Retry / Recovery** | error/interrupt → retry, circuit, degradation, backfill, resume | Exact retry set, 429 `Retry-After` deferral, two-scope counting circuit breaker with half-open probe, D0–D3 reduction, cross-run `pending_backfill`. |
| **Storage** | records → SQLite | Atomic product+variant+relation+item commit; per-run export snapshots; single-transaction checkpoint + `manifest` file. |

---

## 4. Setup and execution

### Requirements

- Python **3.11+**
- Chromium for the listing/enrichment browser path (`playwright install chromium`)
- Network access to `www.safcodental.com` and `*.algolia.net`

### Install

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
source .venv/bin/activate
python -m pip install -e ".[dev]"
python -m playwright install chromium
```

### Run

```bash
# Offline unit/end-to-end fixtures (no network, no browser)
python -m pytest -q

# Full two-category crawl (defaults: both target categories, 1 req/s per host)
python -m safco_agent crawl --config config/crawl.yaml

# Resume an interrupted run (same run_id and config snapshot)
python -m safco_agent resume --run-id RUN_ID --config config/crawl.yaml

# Re-export an existing run without crawling
python -m safco_agent export --run-id RUN_ID --config config/crawl.yaml

# Discovery-only full-site task plan (173 categories / 3,980 product URLs)
python -m safco_agent plan --config config/crawl.yaml
```

`crawl` prints the new `run_id`, category statuses, counts, and output paths.

### Useful overrides

```bash
python -m safco_agent crawl --config config/crawl.yaml \
  --max-pages 2 --max-items 20 --budget 600 --strategy api --no-enrichment
```

- `--strategy auto|playwright|api` — `auto` uses Playwright and falls back to the
  public Algolia query API. `api` avoids Chromium entirely.
- `--no-enrichment` — skip the sampled specs/recommendation browser pass.
- `--db` / `--output` — relocate the database/sample directories.

### Configuration (`config/crawl.yaml`)

Targets, budget, timeouts, retry parameters, circuit thresholds/cooldowns,
degradation thresholds, enrichment sample size, database and export paths, and
robots/UA settings are all centralized. The effective config is stored with the
`run_id`, so `resume` uses the original snapshot even if the file changed.

---

## 5. Sample output schema

All files are written to `data/output/` for the **same run**:

| File | Contents |
| --- | --- |
| `products.csv` | One row per canonical product. 21 columns. |
| `variants.csv` | One row per `(product_id, variant_sku)`. |
| `product_categories.csv` | `product_id` ↔ target category, with PLP page/position. |
| `run_report.json` | Coverage, field quality, HTTP/retry, circuit, degradation, robots, backfill, full-site plan, limitations. |
| `site_plan.json` | Full-site task counts, timing/cost estimate, assumptions. |
| `site_plan_discovery.json` | Discovery-only plan produced by `safco-agent plan` (all 173 category URLs + estimates). |
| `manifest_<run_id>_<checkpoint>.json` | Per-item terminal state, reasons, attempts, `target_ref`, scrubbed URL. A unique file is written per checkpoint; the latest path/hash is recorded in SQLite. |

### `products.csv`

`product_id, canonical_url, source_url, name, brand, group_sku, category_path,
description, price_min, price_max, currency, price_source, pack_size, availability,
specs_json, images_json, alternatives_json, recommendation_status,
field_states_json, sources_json, scraped_at`

- `product_id` = stable SHA‑1 prefix of `canonical_url`.
- `category_path` = PDP category/breadcrumb (site hierarchy); the **PLP**
  attribution lives in `product_categories.csv` (ADR‑0013).
- `price_min` / `price_max` = decimal fixed-point strings (e.g. `15.99`), with
  `currency` and `price_source` (`jsonld_variants`, `jsonld_offer`, `listing`).
- `specs_json` = `[{label,value,unit,source}]`; confirmed-empty sets are `[]`.
- `field_states_json` = per-field `{status, source, observed_at, note}` for the 12
  requested fields. Statuses: `observed`, `missing`, `not_present`, `failed`,
  `not_attempted`.
- `scraped_at` = UTC ISO‑8601.

### `variants.csv`

`product_id, variant_sku, variant_name, price, currency, availability, pack_size,
image_url, attributes_json, source`

- Variant rows require a verifiable SKU. Simple products use `Product.sku`.
- `availability` is `in_stock`, `out_of_stock`, or `unknown`.
- `pack_size` preserves observable text such as `300/box`.

### `product_categories.csv`

`product_id, category_id, category_name, category_url, category_path, page, position`

### Reading conventions

- Join key: `product_id` across all three CSVs.
- `NULL`/missing scalar → empty CSV cell; confirmed-empty collection → `[]`.
- CSV text cells beginning with `=`, `+`, `-`, `@`, tab, or CR are prefixed with
  `'` to prevent spreadsheet formula execution; SQLite keeps the raw value.
- `run_report.json` is the authority for completion, reasons, denominators, and
  provenance. Category `complete` means: last page confirmed, all valid refs
  stored or verified-merged, no unexplained coverage gap.

### Trace example (verified run)

`Safco Nitrilex Surpass Gloves` → PLP Gloves page 1, position 1 →
`product/safco-nitrilex-surpass-trade` → `product_id 563e7ab1288f5a0a` →
5 variants (`1027990…1028001`, prices 15.99, pack 300/box and 250/box) →
`product_categories.csv` (Gloves, page 1, position 1) → SQLite `products`/`variants`.

---

## 6. Failure handling

Numeric thresholds live in **`PRD.md` FR‑15/FR‑20/FR‑21 and NFR‑02**; the code
reads them from `config/crawl.yaml` and stores the effective values with the run.

### 6.1 Retry (one logical request)

| Class | Treatment |
| --- | --- |
| 408, 425, 429 **without** `Retry-After`, 500/502/503/504, transient network/TLS handshake failures | Retry, max 3 attempts; `delay = min(8s, 1s × 2^(attempt−1) × U[0.75,1.25])`. |
| 429 **with** `Retry-After` | `deferred`, `retry_at = min(now + value, 60s cap, run_deadline)`; **no retry**, does not count as a circuit failure. |
| 400/401/404/410, robots denial | Terminal; `gone`/neutral; neither increments nor resets counters. |
| 403 / challenge page | `blocked`; **immediately opens both category and host** scopes. |
| Certificate verification failure | Non-retryable failure. |

Each attempt is stored in `request_attempts` with phase, scrubbed URL, status,
reason, and terminal outcome.

### 6.2 Circuit breaker (host + category)

- Counting unit = terminal outcome of one logical request. Success resets;
  `gone`/400/401/404/410/robots denied/deferred are neutral.
- Category opens after 5 consecutive failures; host after 10; 403/challenge opens
  both immediately.
- Cooldowns: category 5 min, host 10 min; each re-open doubles the multiplier,
  capped at **16×** and **30 minutes** (whichever binds first).
- Host gate wins: while the host is open no category is sent or probed.
- Half-open: exactly **one** probe (lease persisted in the checkpoint), **no retry**.
  Success = a completed round trip with status ∉ {403, 429, 5xx} and no challenge
  (404 counts as recovered). Success closes the scope and resets counters; host
  success also closes categories that were opened by the host. Failure re-opens and
  doubles the cooldown without touching normal consecutive-failure counters.
- A monotonic `epoch` is persisted; late results from an older generation are ignored.

### 6.3 Run-level degradation

A single reducer computes the highest qualifying level after every event:

| Level | Trigger | Effect |
| --- | --- | --- |
| D0 | default | Full extraction + sampled enrichment. |
| D1 | remaining budget < 50% **and** completion < 40% | Stop enrichment/recommendations (`not_attempted`/`degraded`). |
| D2 | detail failure rate ≥ 50% with ≥ 10 terminated detail requests, or detail-scope open | Continue with listing-only fields, marked `source=listing`. |
| D3 | all remaining work unexecutable, or budget < 20% | Close admission, bounded wait, atomic checkpoint, export what exists. |

Budget-driven levels are sticky for the run; failure-driven D2 can recover after
three consecutive evaluations that no longer qualify. The D2 denominator is the
set of terminated detail requests excluding 400/401/404/410 and robots denials
(`ok` + non-neutral failures + non-robots blocks). D3's "no executable work"
applies when queued work exists but every pending item's host or category scope is
open; an empty queue is completion, not degradation. Every change records
`degradation_level`, trigger, timestamp, and `skipped_levels`. Host `open` is a
pause state, not a downgrade.

### 6.4 Backfill and resume

- When a scope closes, items in that scope with `circuit_open`/`deferred` are
  re-queued (max 50 per round; max 2 backfills per item per run; over-limit →
  `failed`).
- Unresolved `deferred`/`circuit_open`/pending items are persisted in
  `pending_backfill` across runs (deduped by `item_id`, attempts inherited). A
  row is consumed only after its persisted `retry_at` (UTC wall-clock) is eligible,
  so a server-requested Retry-After is honoured across runs.
- `resume` reuses the run and config snapshot, replays listing pages, skips
  terminal detail items, continues cooldowns from the persisted UTC wall-clock, and
  re-evaluates the degradation level from current budget/completion.

### 6.5 robots and request control

- robots.txt is fetched at startup per host; 2xx → parse; 404/410 → allow all;
  anything else → **fail closed** for the affected host.
- The matcher implements RFC 9309 wildcard/`$` semantics (Python's stdlib parser
  does not support mid-pattern `*`, which would incorrectly allow `?page=` here).
- HTTP: every URL is checked before sending.
- Browser: a Playwright route handler checks every request and aborts disallowed
  ones; the report includes allowed/denied counts and examples.
- On the site host, the crawler never requests `?page=`; the Algolia fallback uses that API's own `page` parameter on a different host (robots.txt 404). Next-click progress is verified via the
  visible range text and the Algolia `page/nbPages` response, and recorded in
  `request_attempts` (`phase=listing`).
- Rate limit: 1 active request/second/host, single serial browser. Browser
  subresources are robots-checked and recorded in the robots evidence; the HTTP
  totals in the report cover policy-layer requests, while active listing actions
  are logged separately (15 in the verified run).

---

## 7. Scaling to full-site crawling in production

### Measured basis (this run)

| Metric | Value |
| --- | --- |
| Categories discovered | **173** |
| Product URLs in sitemap | **3,980** |
| Target category items | 148 (92 + 56) |
| Detail requests | 148 (all 200) |
| Measured detail latency | **0.995 s/request** |
| Sampled browser enrichment | **9.69 s/product** |
| Listing overview | 8 + 5 pages, last-page evidence reached |

### Estimate (same discovery/scheduling path)

| Segment | Requests | Hours |
| --- | ---: | ---: |
| Listing (≈12 cards/page + category page loads) | 505 | 0.14 |
| HTTP detail (1 req/s + measured latency) | 3,980 | 1.11 |
| Browser enrichment (default sample: 2/category) | 346 | ≈0.93 |
| **Expected total (sampled enrichment)** | — | **≈2.18 h** (range 1.52–2.83 h) |
| Browser enrichment (exhaustive, upper bound) | 3,980 | ≈10.72 |
| **Upper-bound total (exhaustive enrichment)** | — | **≈11.96 h** (range 8.37–15.55 h) |

Assumptions: 1 req/s per host, listing page size 12, detail latency scaled from
this run, enrichment optional, cost **$0.10/hour** container (sampled run ≈$0.22;
exhaustive-enrichment upper bound ≈$1.20, range $0.84–1.56). The `site_plan.json` records all assumptions; timings should be
re-measured per environment.

### Production evolution

1. **Deployment**: container image with Chromium + the CLI, invoked as a scheduled
   job; mount SQLite on persistent storage (or move to Postgres).
2. **Queue**: emit discovered `(category, ProductRef)` tasks to a durable queue;
   workers keep per-host rate limits and the same FetchClient policy.
3. **Incremental refresh**: compare `sitemap.lastmod` / product `scraped_at`; refresh
   changed URLs, keep per-run snapshots for audits.
4. **Shared state**: move circuit/epoch/backfill state to Redis/Postgres for
   multi-worker coordination (the prototype is explicitly single-process).
5. **Isolation**: split discovery, detail, and enrichment workers; run enrichment
   only for changed/high-value SKUs.
6. **Observability**: structured logs keyed by `run_id`, category, phase, URL,
   duration, outcome; ship the JSON report to a warehouse for drift dashboards.

---

## 8. Data quality monitoring

Each `run_report.json` reports, with explicit denominators:

- **Coverage**: published total, pages visited/range, raw cards, valid cards, promo
  cards, invalid links, unique refs, duplicate refs, details ok/failed/merged, last
  page evidence, and `complete`/`partial` reasons (`circuit_open`, `degraded`,
  `blocked`, `deferred`, `pending_backfill`, `page_missing`, `failed`).
- **Field quality**: per requested field — observed, missing, `not_present`, failed,
  `not_attempted` — from the per-run snapshots.
- **Recommendations**: attempted/found/not_present/failed/not_attempted.
- **HTTP**: attempts, actual retries/backoffs, outcomes, status codes, phases.
- **Resilience**: circuit opens, open seconds, half-open probes, degradation level
  transitions and `skipped_levels`, backfill requeued/pending.
- **Robots**: checks, allowed/denied, per-host rule status and denied examples.
- **Freshness**: `scraped_at` per product; later runs update only their own
  snapshot.
- **Drift**: compare the current report with the previous comparable successful run
  (published totals, unique refs, field coverage); keep examples + URLs for
  anomalies. Historical counts (92/56/148) are treated only as drift hints.

### Verified field coverage (this run)

| Field | Observed | Missing | Not present | Failed | Not attempted |
| --- | ---: | ---: | ---: | ---: | ---: |
| product_name | 148 | 0 | 0 | 0 | 0 |
| brand | 148 | 0 | 0 | 0 | 0 |
| sku | 148 | 0 | 0 | 0 | 0 |
| category_hierarchy | 148 | 0 | 0 | 0 | 0 |
| product_url | 148 | 0 | 0 | 0 | 0 |
| price | 148 | 0 | 0 | 0 | 0 |
| unit_pack | 118 | 30 | 0 | 0 | 0 |
| availability | 148 | 0 | 0 | 0 | 0 |
| description | 148 | 0 | 0 | 0 | 0 |
| specifications | 0 | 0 | 148 | 0 | 0 |
| images | 148 | 0 | 0 | 0 | 0 |
| alternatives | 0 | 0 | 0 | 4 | 144 |

Specs are absent in the server-rendered PDPs (confirmed empty `#product-details`).
HTML specs are accepted only from genuine key/value tables (`th`/`td` or a
spec/attribute-marked table); generic feature/bullet tables are never converted
into invented label/value pairs. Recommendations are client-side widgets — only
the configured sample is attempted, and empty-after-bounded-wait is recorded as
`failed`, never fabricated.

Request evidence for the verified run: 166 attempts (148 detail + 15 listing
page/API actions + 3 discovery), 0 retries, 0 circuit opens, 0 degradations,
all HTTP responses 200.

---

## 9. Limitations

- **Single-process, single-scheduler** prototype; cross-process concurrency and
  distributed consistency are out of scope (PRD NFR‑11).
- **Browser enrichment is sampled** (2 per category by default) to keep the run
  bounded; unsampled recommendations/specs are `not_attempted`.
- **Site layout is a moving target**: JSON‑LD is the primary contract; selector
  changes affect only the secondary HTML fallback.
- **Third-party analytics sub-requests** (New Relic, HubSpot, Adobe, etc.) are
  blocked by the browser route because their own robots rules deny/no rules are
  unavailable. This does not affect product data and does not mark categories
  partial; it is visible in the robots/request evidence.
- **robots fail-closed**: if a host's robots.txt is unreachable, that host's paths
  are stopped and recorded rather than guessed.
- **LLM is off by default** (FR‑16). A single optional page-classification fallback
  could be added with fixed inputs/mocked responses; navigation and request
  authorization remain deterministic.
- **Prices/stock are observations**, not contractual values; run snapshots preserve
  what was seen at `scraped_at`.
- **Manifest crash window**: the manifest file is written and fsynced inside the
  checkpoint transaction, but a hard crash between the rename and the SQLite commit
  can leave an orphan file. The database manifest index (path + sha256) is
  authoritative; every new checkpoint writes a uniquely named generation, so an
  earlier valid manifest is never overwritten.
- **Sampled enrichment result**: in the verified run all 4 sampled enrichment
  attempts ended `failed` (recommendation containers remained empty after the
  bounded wait), and no server-rendered specs existed. These are honest terminal
  states, not fabricated values; a production run may extend the wait or use the
  site's recommend API.

---

## 10. Repository layout and verification

```
safco_agent/
  orchestrator.py  cli.py  navigator.py  extract.py  validator.py
  fetch.py         retry.py circuit.py    degradation.py
  storage.py       export.py models.py    config.py  util.py
config/crawl.yaml
tests/               # 44 offline tests + fixtures (no network/browser required)
data/output/         # sample CSVs, run report, site plan, manifest
```

Offline verification (this repository):

```text
$ python -m pytest -q
44 passed
```

The fixtures cover pagination/progress, promo cards, canonical/dedupe, retry
boundaries, circuit thresholds/open-zero-send/half-open single probe, D1–D3
reductions and hysteresis, atomic product commit, atomic checkpoint/manifest,
run-snapshot stability, resume equivalence, CSV formula escaping, and a
two-category end-to-end run.

Live verification: the run cited at the top completed with both categories
`complete`, published totals exactly matched (92 + 56 = 148), all 148 items `ok`,
no blocked/deferred/failed items, and zero circuit opens or degradations.
