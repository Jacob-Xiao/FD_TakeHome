# Live crawl evidence

This directory contains the current, reviewable crawl evidence. Old v1.5
experiments, failed/duplicate LLM attempts, the old launcher and tool-local
state were removed from git during the v1.10 cleanup; they may remain locally
but are ignored.

| Evidence | Run ID | Status | Products | Variants | Notes |
| --- | --- | --- | ---: | ---: | --- |
| `run5_full_enrichment_llm/` | `20261128T060120Z-8794f3` | partial (`pagination_disallowed`) | 89 | 553 | Official endpoints; enrichment + LLM on; compliant coverage 1.0 |
| `p5_rules/` | `20261128T044033Z-6cc3a5` | partial (`pagination_disallowed`) | 89 | 553 | Rules-only P5 baseline; `unit_pack` 71/89 |
| `p5_llm_on/` | `20261128T050225Z-564945` | partial (`pagination_disallowed`) | 89 | 553 | P5 gateway LLM run; `unit_pack` 74/89, +3 products / +21 variants |
| `../data/output/` (log `20261128T193826Z-dc0c57/`) | `20261128T193826Z-dc0c57` | partial (`reverse_scan_undetermined`) | 148 | 810 | Fresh v1.12 `products.xml` reverse scan; 3,980 attempted / 3,979 judged / 1 undetermined; Gloves 92 + Sutures 56; 0 pagination |

`p5_comparison.json` is the machine-readable rules-vs-LLM comparison
(0 overwrites, 0 mis-fills, 0 cross-SKU; SQLite/CSV match; both 108 site
`request_attempts`).

Per run directory:
- `output/` — `products.csv`, `variants.csv`, `product_categories.csv`,
  `run_report.json`, `site_plan.json`, `manifest_<run_id>_<ckpt>.json`
- `logs/crawl.log` — captured stdout/stderr (auxiliary, non-authoritative)
- `safco.db` — that run's SQLite database

For run5, the authoritative app log and manifest are kept under
`runs/20261128T060120Z-8794f3/`; `run5_full_enrichment_llm/logs/crawl.log`
contains only the launcher echo/exit code. The run5 report shows OpenAI
returned HTTP 429 (`insufficient_quota`) and policy fell back to DeepSeek,
which completed the 3 packaging adoptions (+3 product fields, +21 variant
fields). The 64KB app log is the authoritative record.

The current `data/output/` is the fresh v1.12 reverse-scan run
(`20261128T193826Z-dc0c57`). Its JSONL app log is **local-only**
(`runs/20261128T193826Z-dc0c57/logs/crawl.log`, ignored by git); the tracked
evidence of record is `data/output/run_report.json` plus the per-item manifest.
The earlier compliant first-page baseline (`20261128T040307Z-284238`, 89/553) is
preserved in git history, and `run5_full_enrichment_llm/` mirrors an equivalent
89/553 run. The P5 and v1.10 evidence above is separate and linked from the main
README/ADR.
The superseded reverse-scan run `20261128T120928Z-a03b77` is historical
evidence only (2026-11-29 前); its report/CSV copy was replaced by the current
`dc0c57` run. The pre-v1.12 `47d3c9` baseline remains immutable in
`data/output/archive/`.
