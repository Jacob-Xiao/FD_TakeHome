# Safco Dental Catalog Agent — Take-Home Prototype

An agent-based catalog extraction prototype for [Safco Dental Supply](https://www.safcodental.com).
It discovers categories from the public sitemap, traverses two target categories
(Dental Exam Gloves and Sutures & Surgical Products), extracts product and variant
data from product detail pages, normalizes it into SQLite, and exports reviewable
CSV samples plus a run report.

The prototype prioritizes: a **runnable slice**, **verifiable coverage**, **honest
failure states**, and a **production path** (retry → circuit breaker → run-level
degradation → checkpoint/resume). No LLM is required for the default flow.

> Verified live run: `run_id = 20261128T040307Z-284238` — **89 products, 553 variants**.
> Both categories are `partial` with `pagination_disallowed`: only compliant first
> pages are reachable, so Gloves covers **39/92** and Sutures **50/56** of the
> published catalog; the remaining **53** and **6** products are the
> `pagination_disallowed` gap. `compliant_coverage = 1.0` is measured against the
> compliant-reachable set (39/39 and 50/50), not the published totals.
> `crawl --reverse-scan` is the opt-in complete-category path
> (`products.xml` + PDP category attribution). Its counters are reported separately;
> complete catalog coverage still requires a finished scan whose members reconcile
> with the published totals, so no complete-coverage claim is made here.
> The compliant baseline report is preserved in git history (`20261128T040307Z-284238`);
> `run5_full_enrichment_llm/` mirrors an equivalent 89/553 run.
>
> Full-category reverse-scan run (current `data/output/`): `run_id = 20261128T193826Z-dc0c57` — scanned all
> **3,980** `products.xml` URLs, judged **3,979** (1 undetermined: `/product/plaque-zapper`
> 301-redirect-loops), **3,831** non-members, and attributed **148** members
> (**Gloves 92, Sutures 56** — matching the totals observed on the PLP pages
> during P0) with **810** variants, `compliant_coverage = null`,
> `scan_yield = 148/3980 = 0.0372`, and `pagination_requests = 0`. Because a
> reverse scan has no independent published denominator, the report keeps
> `published_total = null` and reports member counts plus scan yield instead of a
> self-referential coverage ratio. This is a fresh v1.12 run (started
> 2026-11-28T19:38Z, finished 20:45Z), not a re-export of an older snapshot; the
> pre-v1.12 baseline `47d3c9` remains immutable in the run archive.
> No additional target member was found among the 3,979 classifiable entries, and
> the observed counts are consistent with the PLP totals; completeness is
> therefore corroborated but conditional on `products.xml` being exhaustive. The
> run status is `partial` because one non-target URL could not be attributed and
> is reported honestly as `reverse_scan_undetermined` (the reason is attached to
> both categories since the unknown could belong to either).
>
> Reproduce this baseline from a clean checkout:
> `python -m safco_agent crawl --config config/crawl.yaml --reverse-scan --budget 10800`
> (`config/crawl.yaml` keeps the fast defaults - `reverse_scan.enabled=false`,
> 5,400 s budget - so the full run is opt-in, never the default).

---

## 1. Architecture overview

```
                 ┌──────────────────────────────────────────────────────────────┐
                 │                     Orchestrator                             │
                 │  run_id · config snapshot · deadline · reducer · checkpoint  │
                 └───────┬───────────────┬───────────────────┬──────────────────┘
                         │               │                   │
             ┌───────────▼──────┐  ┌─────▼─────────┐  ┌──────▼─────────────┐
             │   Navigator      │  │  Classifier   │  │  Retry / Recovery  │
             │ sitemap discovery│  │ listing/detail│  │ retry, 429 defer,  │
             │ Playwright PLP   │  │ blocked/chall.│  │ circuit, D0–D3,    │
             │ first pages only │  └─────┬─────────┘  │ backfill, resume   │
             └───────────┬──────┘        │            └──────┬─────────────┘
                         │ ProductRef    │                   │
                 ┌───────▼───────────────▼───────────────────▼──────────────┐
                 │                     Extractor                            │
                 │  JSON-LD ProductGroup/Product → HTML fallback → browser  │
                 │  enrichment (bounds: sample per category)                │
                 └───────────────────────────┬──────────────────────────────┘
                                             │ RawProduct
                                  ┌──────────▼──────────┐
                                  │      Validator      │
                                  │ canonical/dedupe    │
                                  │ Decimal price, SKU  │
                                  └──────────┬──────────┘
                                             │ Product + Variant
                     ┌───────────────────────▼─────────────────────────────┐
                     │                   SQLite Storage                    │
                     │ business rows + run snapshots + progress/checkpoint │
                     └───────────────┬───────────────────┬─────────────────┘
                                     │                   │
                          ┌──────────▼─────────┐  ┌───────▼───────────────┐
                          │  CSV / JSON export │  │ manifest + run report │
                          └────────────────────┘  └───────────────────────┘
```

### Site evidence that shaped the design (P0, 2026‑11‑28)

| Observation | Consequence |
| --- | --- |
| Magento 2 / Hyvä storefront; category PLPs are client-rendered by Algolia InstantSearch; server HTML has **0** `/product/` anchors but a JSON-LD `#itemlist` with exactly 12 products. | Enumerate from the **authoritative server JSON-LD**, not from the DOM. |
| Browser grid shows **13** `/product/` anchors = 12 products + `/product/clearance-item`; the DOM promo container sits outside `#instant-search-results-container`. | Count the render cross-check from the results + promo containers; never ingest the promo card. |
| `robots.txt` has `Disallow: /*?page=` and `/*?p=`. P0 proved Next is `<a href="?page=2">` and performs a **full navigation** to that disallowed URL. `/catalog/.../page/2` and `/p/2` are 404; `?p=2` / `?product_list_limit=all` return an unreliable 15-item set. | **Pagination is permanently disabled.** The crawler only loads query-free parent/subcategory first pages and hard-blocks pagination URLs before any send. |
| Published totals: `1-12 of 92` (Gloves) and `1-12 of 56` (Sutures); Gloves subcategories total 94 (2 cross-subcategory duplicates), Sutures 56. | Report `total_published`, the compliant reachable set, and `compliant_coverage`; both targets remain `partial` with `pagination_disallowed`. |
| PDPs expose `ProductGroup` + `hasVariant` + per-variant offers/brand/category + `BreadcrumbList`; no specs table exists. | JSON-LD-first extraction; specs are opportunistic and `specifications_null_rate` is reported. |
| Recommendation widgets are JS-rendered; P0 measured **≈7–8 s/PDP** with six scroll steps and found 13 links. | Sample/Top-N enrichment only; unenriched products are `not_attempted`, never fabricated. |

---

## 2. Why this approach

- **Browser only where the browser is required.** Listing loads only the parent
  and subcategory **first pages** (Next is robots-disallowed); detail pages are
  complete in the server response, so 89 PDPs were fetched with `httpx` at
  1 request/second.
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
| **Navigator** | public sitemap / PLP → `Category`, `ProductRef` | Sitemap discovery; **query-free parent + subcategory first pages only** (Next permanently disabled); authoritative JSON-LD `#itemlist` with DOM promo cross-check; server-HTML fallback (`strategy=server`); bounded enrichment. |
| **Classifier** | HTTP status + main structure → `PageType` | Challenge/blocked first, then detail (ProductGroup/Product) vs listing (results container / ItemList) vs unknown. Nested product data inside a listing never flips the page type. |
| **Extractor** | PDP HTML → `RawProduct` | JSON‑LD `ProductGroup`/`Product`, `hasVariant`, offers, images, breadcrumbs; HTML tables/`dl` fallback; variant pack-size and availability normalization; alternative/recommendation status. |
| **Validator** | `RawProduct` → `Product`, `Variant` | Canonical URL + tracking-param removal; product identity; SKU dedupe; price aggregation (Decimal → integer minor units); 12-field status matrix; listing-only fallback for `D2`. |
| **LLM fallback (optional)** | validated `Product` + local packaging evidence → empty `pack_size` fields | Off by default; selects only among local candidate IDs, then local validation constructs the value; never changes navigation, robots, prices, SKUs, or retry decisions; writes `run_events kind='llm'`. |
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

# Read-only authoritative logs (JSONL) and a DB summary
python -m safco_agent logs --run-id RUN_ID --db data/safco.db --phase detail
python -m safco_agent report --run-id RUN_ID --db data/safco.db

# Discovery-only full-site task plan (173 categories / 3,980 product URLs)
python -m safco_agent plan --config config/crawl.yaml
```

`crawl` prints the new `run_id`, category statuses, counts, and output paths.

### Useful overrides

```bash
python -m safco_agent crawl --config config/crawl.yaml \
  --max-pages 2 --max-items 20 --budget 600 --strategy server --no-enrichment
```

- `--strategy auto|playwright|server` — `auto` uses Playwright first and falls
  back to server HTML + JSON-LD. `server` avoids Chromium entirely. The
  pagination-based `api` strategy has no call surface and is not supported.
- `--max-pages N` — cap the **first-page listing slots per target category**
  (the parent counts as slot 1; subcategories use slots 2, 3, …). `1` visits only
  the parent page; `2` adds the first subcategory. When the cap truncates the
  enumeration the category is `partial` with reason `max_pages_reached`.
- `--reverse-scan` — **opt-in complete-category path**. Instead of the compliant
  first-page listing enumeration, the run fetches every product URL listed in
  `products.xml` exactly once through the normal policy client (robots, rate
  limit, retry, circuit), reads each PDP's own JSON-LD `category`, and
  attributes the product to a target category when that category names a segment
  of the product's category path (case-insensitive). Non-member products are
  fetched but not stored; cross-category members keep one attribution per
  category. Stored items carry `source=sitemap_scan`. `run_report.reverse_scan`
  reconciles `sitemap_urls`, `attempted`, `judged`, `undetermined`,
  `non_members`, `members`, `category_links` and `unscanned`; an early stop or
  unresolved attribution marks the category `partial`. Invariants:
  `sitemap_urls = attempted + unscanned`, `attempted = judged + undetermined`,
  and `judged = members + non_members`. `category_links` is an informational
  attribution count and can exceed `members` when one product belongs to both
  target categories. The default (without the flag) remains the compliant
  first-page enumeration.
- `--enrich-all` — attempt browser enrichment for **every compliant unique PDP**
  (`enrichment.mode=full`). The two-category formal delivery run uses this; the
  default sample mode stays bounded. Per-product statuses are `found`,
  `not_present`, `failed` or `not_attempted`, and the report separates product
  attempt coverage from relation-level title coverage.
- `--no-enrichment` — skip the sampled specs/recommendation browser pass.
- `--db` / `--output` — relocate the database/sample directories.

### Run in a container (optional)

The repository ships a `Dockerfile` (ADR-0026) so the crawl can run without a
local Python/Chromium install. The image runs as the non-root user `10001` and
writes only to the mounted `data/` and `runs/` volumes.

Verified on Docker 29.4.3: the build succeeds, `--help` exits 0, `id -u` is
`10001`, Playwright reports `1.65.2`, and the non-root user can write to the
mounted volume while application files stay read-only. The image is ~2 GB
because Chromium is bundled.

```bash
docker build -t safco-agent:0.1.0 .

docker run --rm \
  -v "$PWD/data:/app/data" \
  -v "$PWD/runs:/app/runs" \
  safco-agent:0.1.0

# Resume an interrupted run in the same image
docker run --rm -v "$PWD/data:/app/data" -v "$PWD/runs:/app/runs" \
  safco-agent:0.1.0 resume --run-id RUN_ID --config config/crawl.yaml

# Opt-in complete-category path
docker run --rm -v "$PWD/data:/app/data" -v "$PWD/runs:/app/runs" \
  safco-agent:0.1.0 crawl --config config/crawl.yaml --reverse-scan --budget 10800

# Optional LLM fallback: the key is injected at run time, never baked in
docker run --rm -e OPENAI_API_KEY="$OPENAI_API_KEY" \
  -v "$PWD/data:/app/data" -v "$PWD/runs:/app/runs" \
  safco-agent:0.1.0 crawl --config config/crawl.yaml --llm
```

On Linux, make the mounted directories writable by `uid 10001` (for example
`sudo chown -R 10001 data runs`), or pass `--user "$(id -u):$(id -g)"` with a
writable `HOME`.

### Configuration (`config/crawl.yaml`)

Targets, budget, timeouts, retry parameters, circuit thresholds/cooldowns,
degradation thresholds, enrichment sample size, database and export paths, and
robots/UA settings are all centralized. The effective config is stored with the
`run_id`, so `resume` uses the original snapshot even if the file changed.

### Optional LLM packaging fallback (FR‑23 / AC‑13)

Disabled by default (`llm.enabled: false`); the default crawl remains key-free,
deterministic, and reproducible. When enabled with `crawl --llm` or
`llm.enabled: true`, a PDP that is already classified as `DETAIL` and validated
may ask a model to select packaging evidence **only for empty `pack_size`
fields**. The request contains a bounded, sanitized set of product name,
description, and variant names (≤ 2,500 chars, ≤ 8 candidates); it never includes
headers, cookies, query strings, full HTML, or keys.

- **Providers** (default config): OpenAI primary `gpt-4.1-mini`
  (`OPENAI_API_KEY`, official `api.openai.com/v1`) and DeepSeek fallback
  `deepseek-flash` (`DEEPSEEK_API_KEY`, official `api.deepseek.com`), both with
  JSON mode and `thinking` disabled for DeepSeek. Model names, endpoints, and
  environment-variable names are configurable. DeepSeek's current official docs
  list `deepseek-flash` as the model name; verify the model is enabled for your
  account and run `llm-check` before a full run.
- **Local validation**: the model returns only `{"selections":["c1"]}` (or an
  empty list to abstain). Unknown IDs, extra fields, cross-SKU selections,
  conflicting product/variant values, outer-case quantities, dimensions,
  concentrations, capacities, and any overwrite are rejected atomically. Accepted
  values are constructed locally from the cited evidence.
- **Traceability**: product fields use source `llm_grounded` (or
  `llm_grounded_variant` when only variant rows can be filled); variant
  `attributes_json` carries `pack_size_source` and `pack_evidence_sha256`;
  `run_events kind='llm'` records provider/model/status/candidate count/evidence
  hash/latency/tokens without prompts, responses, headers, cookies, or keys.
- **Budget and failure handling**: ≤ 20 HTTP attempts per run, ≤ 60 s cumulative
  provider wait, ≤ 10 s per call, ≤ 200 output tokens (default), only at D0;
  missing keys → `skipped_no_key`; 401/403/400 disables that provider for the run;
  429 honors `Retry-After` and switches; network/5xx/invalid responses switch once;
  both providers failing keeps the deterministic empty value and the crawl
  continues. LLM calls never write `request_attempts` or affect site HTTP/circuit
  counts.

```powershell
$env:OPENAI_API_KEY = "..."; $env:DEEPSEEK_API_KEY = "..."
python -m safco_agent llm-check --config config/crawl.yaml
python -m safco_agent crawl --config config/crawl.yaml --llm
$env:RUN_LLM_LIVE = "1"; python -m pytest tests/test_llm_live.py -q
```

**Live P5 comparison** (same two categories, same request bounds, same validation
and export path): rules-only run `20261128T044033Z-6cc3a5` observed `unit_pack`
for 71/89 products; LLM-enabled run `20261128T050225Z-564945` observed 74/89,
with **+3 product fields and +21 variant fields**, **0 overwrites, 0 mis-fills,
0 cross-SKU leaks**, SQLite and CSV matching row-for-row, and 108 site
`request_attempts` in both runs. The live comparison used the operator's AX Trust
gateway (`openai/gpt-oss-120b`, `deepseek-flash`, `thinking.type=disabled`,
800 output tokens) because official provider keys were absent; this is an explicit
operator override (`allow_custom_base_url: true`), not the default official
configuration. In the final rerun the OpenAI attempt was disabled on HTTP 400 and
all three adopted tasks were completed by `deepseek-flash`. Evidence:
`runs/p5_comparison.json`; annotations: `tests/fixtures/pack_annotations.json`.
The current `data/output/` is the no-key reverse-scan run
(`20261128T193826Z-dc0c57`); the P5 runs are under `runs/p5_rules/` and
`runs/p5_llm_on/`, and the compliant baseline report is preserved in git history.

---

## 5. Sample output schema

All files are written to `data/output/` for the **same run**. The committed
directory is the reverse-scan run `20261128T193826Z-dc0c57`
(148 products / 810 variants):

| File | Contents |
| --- | --- |
| `products.csv` | One row per canonical product. 21 columns. |
| `variants.csv` | One row per `(product_id, variant_sku)`. |
| `product_categories.csv` | `product_id` ↔ target category, with `category_path` and `source` (`listing` / `sitemap_scan`); PLP page/position only for listing rows. |
| `run_report.json` | Report schema version (`report_version`), coverage (`coverage_basis`, `members_found`, `compliant_reachable`, `published_total`, `scan_yield`, `compliant_coverage`, `pagination_disallowed`), field quality (`specifications_null_rate`, product `fields` + `variant_fields`), HTTP/retry, circuit, degradation, robots, backfill, compliance, full-site plan (estimate + actual), logging, limitations. |
| `site_plan.json` | Full-site task counts, timing/cost estimate, assumptions. |
| `site_plan_discovery.json` | Discovery-only plan produced by `safco-agent plan` (all 173 category URLs + estimates). |
| `manifest_<run_id>_<checkpoint>.json` | Per-item terminal state, reasons, attempts, `target_ref`, scrubbed URL. A unique file is written per checkpoint; the latest path/hash is recorded in SQLite. |

CSV and JSON are the supported output formats; XLSX is not implemented. The PDF
allows any of CSV/JSON/Excel, so the committed sample satisfies the format
requirement with CSV + JSON.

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
- `field_states_json` = per-field `{status, source, observed_at, note}` and
  contains **exactly** the 12 requested keys — `product_name` (not `name`),
  `brand`, `sku`, `category_hierarchy`, `product_url`, `price`, `unit_pack`,
  `availability`, `description`, `specifications`, `images`, `alternatives`.
  Statuses: `observed`, `missing`, `not_present`, `failed`, `not_attempted`.
- Display text from JSON-LD/structured sources is HTML-entity decoded once
  (`&quot;`, `&reg;`, `&trade;`, `&nbsp;`) before whitespace normalization;
  URLs, SKUs and other identity keys are never decoded or rewritten.
- `scraped_at` = UTC ISO‑8601.

### `variants.csv`

`product_id, variant_sku, variant_name, price, currency, availability, pack_size,
image_url, attributes_json, source`

- Variant rows require a verifiable SKU. Simple products use `Product.sku`.
- `availability` is `in_stock`, `out_of_stock`, or `unknown`.
- `pack_size` preserves observable text such as `300/box`.

### `product_categories.csv`

`product_id, category_id, category_name, category_url, category_path, page, position, source`

`source` is `listing` for first-page enumeration rows and `sitemap_scan` for
reverse-scan attributions. `category_path` is the target category path (for
reverse rows, the PDP-observed path through the target name); report
`data_quality.category_path_unresolved` counts any link without one.

`page` and `position` are **enumeration slot** coordinates, not PLP pagination:
the parent category first page is slot `1`, subcategory first pages are slots
`2, 3, …`; `position` is the card order inside that slot. Deduplication can
remove a slot from the exported rows (for example, a Gloves subcategory whose
products were all already seen is absent even though it was visited), so gaps in
`page` are expected. Reverse-scan attributions carry `source=sitemap_scan` and do
not constitute PLP page evidence.

### Reading conventions

- Join key: `product_id` across all three CSVs.
- `NULL`/missing scalar → empty CSV cell; confirmed-empty collection → `[]`.
- CSV text cells beginning with `=`, `+`, `-`, `@`, tab, or CR are prefixed with
  `'` to prevent spreadsheet formula execution; SQLite keeps the raw value.
- `run_report.json` is the authority for completion, reasons, denominators, and
  provenance. Category `complete` means: the **compliant reachable set** (parent +
  subcategory first pages) is fully stored or verified-merged and no unexplained
  gap remains. A category constrained by pagination is necessarily `partial` with
  `pagination_disallowed`; the report still gives `compliant_coverage` and
  `total_published`.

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
- HTTP: every URL is checked before sending; content redirects are followed hop
  by hop, so each destination passes the pagination ban, its own host's robots
  rules and the per-host rate limit **before** it is sent. Missing or illegal
  `Location`, loops, and chains longer than 20 hops terminate the request
  without retrying.
- Browser: a Playwright route handler checks every request and aborts disallowed
  ones; the report includes allowed/denied counts and examples.
- Server-side redirect hops are **not** visible to Playwright route handlers
  (verified against a controlled receiver). The navigator resolves the chain
  through the HTTP policy client first, loads only the verified destination in
  the browser, and discards a page whose landing URL is not the verified one.
  Controlled HTTP and browser tests assert the forbidden target receives **0**
  requests.
- **Pagination is permanently disabled.** The navigator never clicks Next;
  `is_pagination_url` hard-blocks `?page=`, `?p=`, and `?product_list_limit=`
  before any HTTP send and inside the browser route handler. The verified run
  records `compliance.pagination_requests = 0`. A blocked redirect hop is
  recorded as `robots_denied`; a pagination URL never appears with a `success`
  outcome, so attempted-vs-sent stays auditable.
- Listing only loads query-free parent/subcategory first pages. The report records
  `compliant_total`, `compliant_coverage`, `total_published`, and the
  `pagination_disallowed` reason per category.
- Rate limit: 1 active request/second/host, single serial browser. Browser
  subresources are robots-checked and recorded in the robots evidence; HTTP totals
  cover policy-layer requests (16 listing actions in the verified run). Browser
  listing and enrichment pages also issue one policy preflight GET per page;
  both the preflight and the browser action appear in `request_attempts`.

---

## 7. Scaling to full-site crawling in production

### Measured basis (compliant baseline `20261128T040307Z-284238`)

| Metric | Value |
| --- | --- |
| Categories discovered | **173** |
| Product URLs in sitemap | **3,980** |
| Target category items | 89 compliant (39 + 50) |
| Published totals | 92 (Gloves) / 56 (Sutures) |
| Detail requests | 89 (all 200) |
| Measured detail latency | **0.991 s/request** |
| Sampled browser enrichment | **8.08 s/product** phase elapsed (per-request avg 7.60 s; 4 found, 13 links each) |
| Listing overview | 7 + 9 first pages (parent + subcategories), no Next |

### Measured basis (reverse-scan run `20261128T193826Z-dc0c57`)

| Metric | Value |
| --- | --- |
| Sitemap PDP attempts | **3,980** (`attempted`; `judged` 3,979, `undetermined` 1) |
| Member products / category links | **148 / 148** (Gloves 92, Sutures 56) |
| Variants | **810** |
| Detail phase actions | 3,980 scan PDPs (148 member details reused; 0 additional detail actions) |
| Measured detail latency | **1.011 s/request** |
| Run duration | **4,028 s (≈67.1 min)** |
| Browser enrichment (sample mode) | 4 products; 52 relations, 37 with titles (`title_coverage = 0.7115`) |
| Pagination requests | **0** |

The current reverse-scan `site_plan.json` reports ≈2.02 h with sampled
enrichment and ≈11.54 h exhaustive under its own assumptions; the default-path
estimate below is from the base sample and is not mixed with the reverse-scan
figures.

### Estimate (same discovery/scheduling path)

| Segment | Requests | Hours |
| --- | ---: | ---: |
| Listing (one first page per discovered category) | 173 | 0.05 |
| HTTP detail (1 req/s + measured latency) | 3,980 | 1.11 |
| Browser enrichment (default sample: 2/category) | 346 | ≈0.78 |
| **Expected total (sampled enrichment)** | — | **≈1.93 h** (range 1.35–2.51 h) |
| Browser enrichment (exhaustive, upper bound) | 3,980 | ≈8.93 |
| **Upper-bound total (exhaustive enrichment)** | — | **≈10.09 h** (range 7.06–13.11 h) |

Assumptions: 1 req/s per host, **no pagination** (one first page per discovered
category), detail latency scaled from this run, enrichment optional, cost
**$0.10/hour** container (sampled ≈$0.19; exhaustive-enrichment upper bound
≈$1.01). The `site_plan.json` records all assumptions; timings should be
re-measured per environment.

**Provenance:** `1.93 h` / `10.09 h` belong to the **base sample run**
`20261128T040307Z-284238` (89 products; its report is preserved in git history,
and the current `data/output/` is the reverse-scan run). The `run5`
full-enrichment run (`runs/run5_full_enrichment_llm/output/run_report.json`)
measured ≈`2.46 h` / `11.28 h` under its own assumptions. Each figure belongs to
the artifact named beside it; do not mix the two bases.

### Production evolution

1. **Deployment**: the shipped `Dockerfile` (ADR-0026) builds a Chromium + CLI
   image; build it with `docker build -t safco-agent:0.1.0 .` and run it as a
   scheduled batch job (commands in §4 "Run in a container"). Mount `data/`
   (SQLite + exports) and `runs/` on persistent storage, or move SQLite to
   Postgres for multi-worker reads.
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
  page evidence, `compliant_total`/`compliant_coverage`, `total_published`, and
  `complete`/`partial` reasons (`pagination_disallowed`, `circuit_open`,
  `degraded`, `blocked`, `deferred`, `pending_backfill`, `page_missing`,
  `failed`). Reverse-scan runs report `coverage_basis=members_found_over_sitemap_urls`,
  `members_found`, `scan_yield`, and `compliant_coverage=null` (no independent
  published denominator); listing runs keep `coverage_basis=stored_over_compliant_reachable`.
- **Field quality**: per requested field — observed, missing, `not_present`, failed,
  `not_attempted` — from the per-run snapshots; `variant_fields` adds
  price/currency/availability/pack_size/image_url coverage with the same
  denominators as `variants.csv`. A non-empty value always carries `observed`
  (or `inherited`) and an empty value `missing`/`not_present`; the report and CSV
  are computed from the same run snapshot.
- **Recommendations**: attempted/found/not_present/failed/not_attempted,
  `products_attempted`/`products_total` (`product_attempt_coverage`),
  `relations`, `relations_with_title`/`relations_missing_title`,
  `title_coverage`, and the four-state `field_states` map.
- **LLM**: enabled/providers/models, tasks, attempts, adopted product/variant
  fields, rejected reasons, skipped reasons, duration, tokens, and evidence
  hashes (no prompts, responses, headers, cookies, or keys).
- **HTTP**: attempts, actual retries/backoffs, outcomes, status codes, phases.
- **Resilience**: circuit opens, open seconds, half-open probes, degradation level
  transitions and `skipped_levels`, backfill requeued/pending.
- **Robots**: checks, allowed/denied, per-host rule status and denied examples.
- **Freshness**: `scraped_at` per product; later runs update only their own
  snapshot.
- **Drift**: compare the current report with the previous comparable successful run
  (published totals, unique refs, field coverage); keep examples + URLs for
  anomalies. Historical published totals (92/56) are treated only as drift hints;
  compliant reachable totals are 39/50.

### Verified field coverage (this run)

| Field | Observed | Missing | Not present | Failed | Not attempted |
| --- | ---: | ---: | ---: | ---: | ---: |
| product_name | 89 | 0 | 0 | 0 | 0 |
| brand | 89 | 0 | 0 | 0 | 0 |
| sku | 89 | 0 | 0 | 0 | 0 |
| category_hierarchy | 89 | 0 | 0 | 0 | 0 |
| product_url | 89 | 0 | 0 | 0 | 0 |
| price | 89 | 0 | 0 | 0 | 0 |
| unit_pack | 63 | 26 | 0 | 0 | 0 |
| availability | 89 | 0 | 0 | 0 | 0 |
| description | 89 | 0 | 0 | 0 | 0 |
| specifications | 0 | 0 | 89 | 0 | 0 |
| images | 89 | 0 | 0 | 0 | 0 |
| alternatives | 4 | 0 | 0 | 0 | 85 |

**Observation, not a code default:** in the delivered reverse-scan run all 148
products and 810 variants are `in_stock` because that is what the PDP JSON-LD
`offers.availability` said on the crawl date. The exporter does not coerce
availability; `out_of_stock` and `unknown` are covered by fixtures and would be
preserved verbatim. The optional LLM packaging fallback remains disabled by
default (`llm.enabled=false`); P5 evidence lives under `runs/p5_*` and is never
mixed into the current run report.

`specifications_null_rate = 1.0` (P0 confirmed there is no server-rendered spec
block); recommendations are sampled 2/category and all 4 samples returned
`found` with 13 links each (≈7.6 s average).

### Logging and observability (FR-22 / AC-12)

Logging has four layers with explicit authority:

| Layer | Store | Contents | Authority |
| --- | --- | --- | --- |
| L1 request attempts | `request_attempts` table | one row per HTTP attempt: `run_id`, `item_id`, `category_id`, `phase`, `url_scrubbed`, `attempt`, `status_code`, `outcome`, `reason`, `delay_ms`, `duration_ms`, `created_at` | **authoritative** |
| L2 run events | `run_events` table | state transitions: `kind` (`phase`/`circuit`/`degradation`/`backfill`/`llm`), `category_id`, `scope`, `url_scrubbed`, `status`, `reason`, bounded `payload_json` | **authoritative** |
| L3 report | `run_report.json` | coverage, field quality, HTTP, circuit, degradation, robots, reasons, backfill, site plan, logging, limitations | **authoritative deliverable** |
| L4 console/text | stdout JSON summary; optional `runs/<run_id>/logs/crawl.log` | human/collection channel | **auxiliary, non-authoritative** |

- `duration_ms` is the cumulative time of one **logical request** (including its
  retries and backoff); `delay_ms` records only the explicit backoff wait. They
  are never mixed.
- Fixed enums: `phase ∈ {discovery, listing, detail, enrichment, export}`;
  `outcome ∈ {success, retry, backoff, deferred, robots_denied, circuit_open,
  blocked, gone, failed, skipped}`.
- Level mapping: `error` for `failed`/`blocked`/`gone`/`robots_denied` and run
  aborts; `warn` for `retry`/`backoff`/`deferred`/`circuit_open` and degradation
  changes; `info` for success terminal events and phase boundaries; per-attempt
  details are `debug` (off by default). Default level is `info`.
- All layers use `scrub_url` (scheme+host+path; sensitive query values become
  `***`). Headers, cookies, bodies, and whole pages are never logged; reasons are
  capped at 200 characters and payloads at 4 KB.
- The text log is optional JSONL with size rotation (10 MB × 5). It is a
  **console-capture tee**: it may be empty or missing and must not be treated as
  authoritative. The authoritative records are the SQLite tables (configure the
  DB with `--db`, e.g. `runs/<name>/safco.db`).
- Read-only queries:

```bash
# JSONL, optionally filtered; limit 0 means all rows
python -m safco_agent logs --run-id RUN_ID --db data/safco.db   --phase detail --outcome failed --limit 50

# one JSON summary from SQLite (no crawl, no mutation)
python -m safco_agent report --run-id RUN_ID --db data/safco.db
```

- Retention/shape controls in `config/crawl.yaml`:
  `logging.retention_days` (30), `logging.max_attempt_rows_per_run` (200000).
  Above the attempt cap the run retains the first N rows and sets the `truncated`
  flag in `run_report.json → logging`; counts are then explicitly capped. The
  report's HTTP/error counts are derived from `request_attempts` and can be
  recomputed with SQL for AC-12. `retention_days` is recorded in the report and
  config; pruning is a deployment job (the prototype does not delete runs).
- The baseline sample run's auxiliary JSONL is kept at
  `data/output/logs/20261128T040307Z-284238/logs/crawl.log`; the current
  reverse-scan run's log is `runs/20261128T193826Z-dc0c57/logs/crawl.log`
  (local-only). The database tables remain authoritative.

Specs are absent in the server-rendered PDPs (confirmed empty `#product-details`).
HTML specs are accepted only from genuine key/value tables (`th`/`td` or a
spec/attribute-marked table); generic feature/bullet tables are never converted
into invented label/value pairs. Recommendations are client-side widgets — only
the configured sample is attempted, and empty-after-bounded-wait is recorded as
`failed`, never fabricated.

Request evidence for the verified run: 112 attempts (89 detail + 16 listing +
3 discovery + 4 enrichment), 0 retries, 0 circuit opens, 0 degradations, all
HTTP responses 200, and `pagination_requests = 0`.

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
- **LLM packaging fallback is optional and off by default** (FR‑23 / AC‑13):
  it fills only empty `pack_size` fields from local evidence, with atomic local
  validation and `run_events kind='llm'`; the default key-free path is unchanged.
  The live P5 evidence used the AX Trust gateway (operator override); official
  OpenAI/DeepSeek endpoints remain the default configuration.
- **Prices/stock are observations**, not contractual values; run snapshots preserve
  what was seen at `scraped_at`.
- **Manifest crash window**: the manifest file is written and fsynced inside the
  checkpoint transaction, but a hard crash between the rename and the SQLite commit
  can leave an orphan file. The database manifest index (path + sha256) is
  authoritative; every new checkpoint writes a uniquely named generation, so an
  earlier valid manifest is never overwritten.
- **Pagination boundary**: P0 proved Next is a navigation to `?page=N`, which
  robots denies, and no compliant alternative exists. In listing mode both target
  categories are therefore `partial` with `pagination_disallowed`; coverage is
  limited to 39/92 (Gloves) and 50/56 (Sutures), a published-catalog gap of 53
  and 6. The committed reverse-scan sample instead reports
  `reverse_scan_undetermined` and makes **zero** pagination requests; its
  pagination handling is only test-covered as a hard block, not exercised as a
  crawl. The `products.xml` + PDP reverse-scan path (≈70 min, 3,980 requests at
  1 req/s) is implemented via `crawl --reverse-scan`; it requests no pagination
  URL and its reconciliation counters are reported, but complete-coverage status
  additionally requires a finished scan whose members and non-members reconcile
  with the published totals.
- **Sampled enrichment result**: all 4 sampled enrichment attempts returned
  `found` (13 links each; 8 browser actions, 4.2 s average) out of 148 products;
  the remaining 144 are `not_attempted`.
  No server-rendered specifications exist (`specifications_null_rate = 1.0`);
  these are honest terminal states, not fabricated values. The formal delivery
  run uses `--enrich-all`, and the report's `recommendations` block separates
  `products_attempted` from `relations_with_title` / `title_coverage`.

---

## 10. Repository layout and verification

```
safco_agent/
  orchestrator.py  cli.py  navigator.py  extract.py  validator.py
  fetch.py         retry.py circuit.py    degradation.py
  storage.py       export.py models.py    config.py  util.py
config/crawl.yaml
Dockerfile  .dockerignore   # container deployment artifact (FR-35 / ADR-0026)
tests/               # 139 offline tests + 1 live-LLM skip, fixtures (no network/browser required)
data/output/         # sample CSVs, run report, site plan, manifest
```

Offline verification (v1.12 working tree; rerun after any edit - the counts
below are asserted against pytest by `tests/test_docs_consistency.py`):

```text
$ python -m pytest
139 passed, 1 skipped
$ python -m ruff check safco_agent tests --select E4,E7,E9,F
All checks passed!
```

The single skip is `tests/test_llm_live.py` (set `RUN_LLM_LIVE=1` with real
provider credentials). Ruff baseline: `ruff 0.17.5`, rules `E4,E7,E9,F`, config
in `pyproject.toml`; the historical 153-warning review count is not the current
baseline.

The fixtures cover compliant first-page enumeration (no pagination), JSON-LD
`#itemlist` vs DOM promo cross-check, pagination URL blocking, canonical/dedupe, retry
boundaries, circuit thresholds/open-zero-send/half-open single probe, D1–D3
reductions and hysteresis, atomic product commit, atomic checkpoint/manifest,
run-snapshot stability, resume equivalence, CSV formula escaping, and a
two-category end-to-end run.

Live verification: two runs are cited at the top.
- Compliant first-page baseline `20261128T040307Z-284238`: 89 products / 553
  variants, Gloves 39/92 and Sutures 50/56 (`compliant_coverage = 1.0` over the
  reachable set), all 89 items `ok`, 0 blocked/deferred/failed, 0 circuit opens,
  0 degradations, 4 sampled recommendations (`not_attempted` for the rest).
- Reverse-scan run `20261128T193826Z-dc0c57` (current `data/output/`):
  148 products / 810 variants; 3,980 sitemap URLs attempted, 3,979 judged,
  1 undetermined (`/product/plaque-zapper` redirect loop), 3,831 non-members,
  148 members (Gloves 92, Sutures 56) and 148 category links;
  `compliant_coverage = null`, `scan_yield = 0.0372`; both categories remain
  `partial` with `reverse_scan_undetermined`, and `pagination_requests = 0`.
  Run duration 4,028 s; inventory is 148/810 `in_stock`; the shared SKU
  `4180087` is reported as a hint without merging; `field_states_json` has
  exactly 12 keys and no display-entity residue.

**Deferred verification (2026-11-28, updated 2026-11-29):** the committed
reverse-scan run (`dc0c57`) used the default **sample** enrichment mode
(4 products attempted, 52 relations, 37 titles), so it does not substantiate
AC-15/AC-23 full-mode coverage. The v1.12 code reports
`products_total`/`product_attempt_coverage`, `relations_missing_title` and the
four-state `field_states` map, and the offline full-mode fixture proves every
unique PDP is attempted once. A v1.12 `--enrich-all` run on a **new** `run_id`
and the real `RUN_LLM_LIVE=1` AC-13 comparison remain **deferred**; passing unit
tests are not claimed as their evidence.

**Current v1.12 evidence:** `dc0c57` is a fresh crawl produced by the v1.12
exporter (started 2026-11-28T19:38Z, finished 20:45Z), not a re-export of the
pre-v1.12 `47d3c9` baseline. `47d3c9` remains immutable in the run archive
(`data/output/archive/`). The JSONL app log for `dc0c57` is local-only; tracked
evidence is the report, CSVs, and manifest.
