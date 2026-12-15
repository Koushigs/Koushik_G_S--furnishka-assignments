# CRM Lifecycle ETL Assignment

End-to-end Python + SQLite ETL pipeline that ingests raw CRM extracts, cleans and quarantines messy data, deduplicates leads while remapping child records, computes recency-decayed lead scores, routes every clean lead to exactly one lifecycle stage and team, and produces an idempotent SQLite warehouse plus per-team work queues.

---

## Quickstart (3 Commands)

```bash
pip install -r requirements.txt
python -m src.main --today 2026-11-16
pytest -v
```

> **Note:** `--today` is mandatory (`YYYY-MM-DD`); the pipeline never reads the system clock so every run is deterministic and reproducible.

---

## Project Layout

```text
crm-lifecycle-etl-assignment/
├── config/
│   └── rules.json              # Versioned scoring weights, decay, thresholds & normalization maps
├── data/
│   └── raw/                    # 5 source CRM CSV extracts
├── docs/
│   ├── lifecycle_design.md     # Part A: stages, entry rules, team ownership, precedence & assumptions
│   ├── decisions.md            # Decision log + Part D operations & rule-versioning runbook
│   └── walkthrough.md          # Plain-English code walkthrough & interview Q&A
├── sql/
│   └── analytics.sql           # Part C: 5 SQL queries with actual results from warehouse.db
├── src/
│   ├── rules_config.py         # Typed JSON config loader
│   ├── extract.py              # Text-mode CSV extraction & input row logging
│   ├── clean.py                # Field validation/normalization + rejects quarantine
│   ├── dedupe.py               # Email deduplication, backfill & child FK remapping
│   ├── score.py                # Weighted, recency-decayed, capped lead scoring
│   ├── route.py                # Pure route(context, today, config) lifecycle classifier
│   ├── load.py                 # Idempotent SQLite load, team queue CSVs & rejects CSV
│   └── main.py                 # CLI entrypoint (--today) & count reconciliation checks
├── tests/
│   ├── test_clean.py           # Field cleaning, mixed dates, amounts, orphans & future dates
│   ├── test_dedupe_score.py    # Survivor selection, backfill, FK remap, decay & score cap
│   └── test_route_and_load.py  # Routing precedence, Enterprise split, idempotency & empty queues
├── output/
│   ├── warehouse.db            # SQLite database (clean tables, scores, routing, snapshots, run log)
│   ├── queues/                 # 9 team CSV queues sorted by priority then lead score
│   └── rejects/rejects.csv     # All 27 quarantined records with source, id, reason & raw JSON
├── REPORT.md                   # Complete end-to-end summary report
└── requirements.txt
```

---

## Outputs Produced

- **`output/warehouse.db`:** 11 SQLite tables (`leads`, `activities`, `opportunities`, `orders`, `tickets`, `lead_scores`, `lead_routing`, `dedupe_map`, `rejects`, `pipeline_run_log`, `daily_stage_snapshots`).
- **`output/queues/*.csv`:** One file for every allowed team (`service.csv`, `renewals.csv`, `win_back.csv`, `customer_success_onboarding.csv`, `account_management.csv`, `enterprise_sales.csv`, `inside_sales.csv`, `marketing_nurture.csv`, `reactivation.csv`), always created even if empty, sorted by priority (`High` -> `Medium` -> `Low`), then `lead_score` descending.
- **`output/rejects/rejects.csv`:** Every unusable or referentially broken record with `source_file`, `record_id`, `lead_id`, `reason`, and `raw_values`.

---

## Running SQL Analytics

```bash
python -c "import sqlite3, pathlib, sqlparse; sql=pathlib.Path('sql/analytics.sql').read_text(); conn=sqlite3.connect('output/warehouse.db'); [print(cur.fetchall()) for s in sqlparse.split(sql) if s.strip() for cur in [conn.execute(s)]]"
```
(Or open `output/warehouse.db` with `sqlite3` / DB Browser for SQLite and run `sql/analytics.sql`.)
