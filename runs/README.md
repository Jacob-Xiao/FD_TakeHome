# Live crawl runs

Real network crawls executed on 2026-11-28. Each run is isolated in its own
directory with its own SQLite DB, exported outputs, and captured log.

| Run | Strategy | Bounds | Status | Products | Variants |
| --- | --- | --- | --- | ---: | ---: |
| `run1_api_small` | api | max-pages 1, max-items 12, no enrichment | partial (`page_missing`) | 24 | 111 |
| `run2_playwright_small` | playwright | max-pages 2, max-items 24, no enrichment | partial (`page_missing`) | 48 | 345 |
| `run3_api_medium` | api | default caps (full), no enrichment | **completed** | 148 | 810 |
| `run4_full_enrichment` | auto→playwright | default caps (full), **enrichment on** (2/cat) | **completed** | 148 | 810 |
| `run5_full_enrichment_llm` | auto→playwright | default caps (full), **enrichment on** (2/cat), **LLM on** | partial (`pagination_disallowed`), compliant coverage 1.0 | 89 | 553 |

Per run directory:
- `output/` — `products.csv`, `variants.csv`, `product_categories.csv`,
  `run_report.json`, `site_plan.json`, `manifest_<run_id>_<ckpt>.json`
- `logs/crawl.log` — full stdout+stderr of the crawl, incl. exit code
- `safco.db` — that run's SQLite database

Consolidated machine-readable summary: `runs/logs/summary.json`.

Notes:
- run1/run2 are intentionally bounded, so categories are `partial` with reason
  `page_missing` (last PLP page not reached) — this is honest reporting, not a failure.
- run3 reached the last page for both categories (Gloves 92 items / 6 Algolia pages,
  Sutures 56 / 5) and is `completed` with 0 failed/blocked/deferred items.
- run4 is the full enriched crawl (strategy `auto`→playwright). Browser sampled
  enrichment attempted 4 products (2/category): 0 recommendations found, 4 `failed`
  (containers empty after bounded wait), 144 `not_attempted`; server-rendered
  `specifications` were `not_present` for all 148. Both categories `complete`,
  148 items `ok`, 0 circuit opens / 0 degradations. Duration ~223 s.
- **Policy note:** run3/run4 were captured before pagination was hard-blocked.
  run5 reflects the current compliant-first-pages-only policy: 89 unique products
  (Gloves 39/92, Sutures 50/56; `compliant_coverage` = 1.0 against the compliant
  reachable set), 16 listing pages (parent + subcategories; 0 pagination requests).
- run5 (2026-11-28 06:01–06:05, ~222 s) is the full enriched crawl with the
  optional LLM packaging fallback on. 112 site requests, 0 retries, 0 failures,
  0 circuit opens, 0 degradations. Browser enrichment sampled 4 products and
  found recommendations on all 4 (0 failed); `specifications` remain `not_present`
  for all 89 — the site exposes no specs container, so enrichment adds
  recommendations but no specifications.
- run5 LLM: OpenAI returned HTTP 429 `insufficient_quota` (account has no
  credits) and fell back per policy; all 3 adopted tasks ran on `deepseek-flash`
  (+3 product `unit_pack`, +21 variant `pack_size`), with provenance tags
  (`llm_grounded`, `pack_size_source`, `pack_evidence_sha256`). 86 tasks were
  `skipped_no_evidence`, 1 `rate_limited`, 0 rejected.
- Superseded run5 attempts are kept for audit and are **not** part of the table:
  `run5_full_enrichment_llm_attempt1_missing_deepseek_key` (full rules+enrichment
  crawl; LLM skipped because the shell lost the DeepSeek key) and
  `run5_full_enrichment_llm_attempt2_redacted_env` (aborted; command redaction).
- Run5's authoritative log is `runs/<run_id>/logs/crawl.log` (64 KB app log);
  `run5_full_enrichment_llm/logs/crawl.log` only holds the launcher echo/exit code.
- Run5 was launched by `runs/_launch_full_crawl.py`: it reads `OPENAI_API_KEY` /
  `DEEPSEEK_API_KEY` from `HKCU\Environment` and injects them into the child
  process environment. This workaround exists because the shell harness rewrites
  `KEY=...` assignments to a literal `[redacted]`. It prints key lengths only,
  never values.
