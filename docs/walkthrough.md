# Pipeline Walkthrough & Interview Prep

## 1. Plain-English Flow of the Pipeline

Run via `python -m src.main --today 2026-11-16`:

1. **Load Config (`src/rules_config.py` -> `config/rules.json`):** Loads `rule_version` (`v1.0.0`), activity weights, decay buckets, lifecycle thresholds, allowed teams, and normalization lookup tables into frozen dataclasses.
2. **Extract (`src/extract.py`):** Reads all 5 CSVs (`leads.csv`, `activities.csv`, `opportunities.csv`, `orders.csv`, `tickets.csv`) with `dtype=str, keep_default_na=False` so pandas never corrupts leading zeros, `'12345'` phones, or mixed date strings, and logs exact input row counts.
3. **Clean & Quarantine (`src/clean.py`):**
   - Validates and normalizes `leads` (`email` stripped/lowercased & regex-checked; `phone` normalized to `+<digits>` with `<7`-digit placeholders like `'12345'` set to `NULL`; mixed dates converted to `YYYY-MM-DD`; countries and statuses canonicalized). Rejects missing/invalid emails (`9` rows) into `rejects`.
   - Validates `activities`, `opportunities`, `orders`, and `tickets`: normalizes mixed dates and `$X,XXX` currency strings, rejects future `activity_date > today` (`4` rows), rejects orphan `lead_id`s (`6` activities, `2` orders, `1` ticket) and activities pointing to rejected leads (`5` rows), and deduplicates exact duplicate `activity_id`s (`6` rows).
4. **Deduplicate & Remap (`src/dedupe.py`):** Groups clean leads by normalized `email`, picks the earliest `created_date` as survivor (`L0xxx` over `L900x`), backfills blank `phone`/`owner`/etc. from duplicates if needed, records every merge in `dedupe_map`, and remaps `lead_id` on all 4 child tables (`20` activities remapped from `L9000`–`L9009` to `L0027`..`L0211`).
5. **Reconcile Counts (`src/main.py`):** Asserts `input_rows == clean_rows + merged_rows + rejected_rows` for every single file before scoring or loading.
6. **Score (`src/score.py`):** Computes weighted activity score with step recency decay (`<=30d: 1.0`, `31–90d: 0.75`, `91–180d: 0.50`, `>180d: 0.25`) capped at `100.0`, plus `days_since_last_touch`.
7. **Route (`src/route.py`):** Builds per-lead context and calls the pure function `route(context, today, config)` using strict 11-step top-to-bottom precedence so every surviving lead gets exactly one `(stage, team, priority, reason)`.
8. **Load (`src/load.py`):** Writes 11 tables idempotently into `output/warehouse.db` inside a single SQLite transaction (including `pipeline_run_log` and `daily_stage_snapshots`), exports `output/rejects/rejects.csv`, and writes all 9 team CSVs in `output/queues/` sorted by `priority_rank ASC, lead_score DESC, lead_id ASC`.

---

## 2. The 10 Most Important Decisions

1. **Reject on bad/missing email, NOT on `'12345'` phone:** Preserves paying customers and open deals whose phone is missing/placeholder (`66` rows `'12345'`, `82` blank) while quarantining unidentifiable leads (`9` rows).
2. **Quarantine orphans (`L7771`–`L7776`), rejected-parent activities (`L8000`–`L8004`), and future activities (`> 2026-11-16`):** Zero silent drops while protecting scoring from future timestamps and broken foreign keys.
3. **Oldest `created_date` wins deduplication (`L0xxx` over `L900x`):** Keeps historical orders/tickets/opps intact on the primary ID and absorbs the `20` new activities from `L900x`.
4. **Intent-weighted + recency-decayed scoring capped at 100:** Separates `New` (`0–7.0`), `MQL` (`26.8–51.2`), and `SQL` (`62.2–100.0`) into clean non-overlapping bands around thresholds `25` and `60`.
5. **High-severity/Escalated open tickets override EVERYTHING (`Service / At-Risk -> Service`):** Protects `L0123`, `L0139`, `L0175` (in Renewal Window) and `L0118` (6-day Onboarding) from tone-deaf sales/renewal calls during an active incident.
6. **Medium/Low pending tickets do NOT block Renewals or Onboarding:** `L0138` (8 days to contract end, `Pending Medium`) stays in `Renewals` instead of missing its renewal deadline.
7. **Enterprise Sales cutoff (`company_size >= 500` OR `open_opp_amount >= $50,000`):** Captures both large companies (`650+` employees) and high-ACV deals (`$65k–$90k`) at smaller companies.
8. **Renewal Window = `0–60` days (`<= 30d` High priority):** Matches natural contract-end clusters in the dataset (`7` in `0–30d`, `5` in `31–60d`, `0` in `61–90d`, next at `94d`).
9. **Separate `Win-back` (expired paying customers) from `Reactivation` (Dormant >90d & Lost/Disqualified prospects):** Aligns team playbooks to commercial churn recovery vs. cold lead re-engagement.
10. **Externalized, versioned `config/rules.json` + `daily_stage_snapshots`:** Lets thresholds change (`sql_threshold: 60 -> 70`) without rewriting historical routing rows.

---

## 3. The 5 Most Important Data Problems Found

1. **Duplicate Leads with Padded/Uppercase Emails (`10` pairs, `L9000`–`L9009`):** Created `2026-11-12..15` with trailing spaces/mixed case and `20` activities; fixed by `email.strip().lower()`, oldest-survivor merge, backfill, and child FK remapping.
2. **Missing & Malformed Emails (`9` leads, `L8000`–`L8004`, `L8500`–`L8503`):** Blank emails and invalid syntax (`john.doe@@mail.com`, `no-at-sign.com`, `a@b`, `x y@z.com`); fixed by quarantining to `rejects.csv` plus cascading their `5` activities.
3. **Orphan Child Foreign Keys (`9` records on `L7771`–`L7776`):** `6` activities, `2` orders (`$18,000`), and `1` open High ticket (`T00082`) referencing non-existent leads; quarantined to `rejects.csv` with `orphan_lead_id` so Ops can recover missing parent records upstream.
4. **Future-Dated Activities & Duplicate `activity_id`s (`4` + `6` rows):** `4` demo requests dated `2026-11-26` to `2026-12-23` (> `today`) rejected; `6` exact duplicate `activity_id` rows (`A00317`, `A00586`, `A00646`, `A00725`, `A00791`, `A00816`) deduplicated.
5. **Mixed Formats & Placeholder Phones (`66` `'12345'` phones, mixed dates, `$X,XXX` amounts, `country`/`status` casing):** Normalized deterministically in `clean.py` (dates to ISO, currency to float, countries to canonical names, `'12345'` to `NULL`).

---

## 4. Top 10 Interview Questions & Short Answers

1. **Why did you put `Service / At-Risk` ahead of `Renewal Window`?**
   Because pitching a renewal to a customer with an unresolved High-severity or Escalated ticket (`L0123`, `L0139`, `L0175`) destroys trust and risks churn; `Service` fixes the blocker first, while `L0138`'s routine `Pending Medium` ticket stays with `Renewals` so an 8-day deadline isn't missed.
2. **Why keep `L0xxx` instead of `L900x` during deduplication?**
   `L0xxx` records hold all historical orders, opportunities, tickets, and phone numbers, while `L900x` are recent duplicate captures (`2026-11-12..15`) with 2 new activities each; keeping earliest `created_date`, backfilling blanks, and remapping child `lead_id`s preserves full history.
3. **Why not drop leads with phone `'12345'`?**
   66 leads have `'12345'` and 82 are blank, including paying customers and active opps. Since `email` is the primary person key, nulling `'12345'` to `NULL` preserves revenue and pipeline records while flagging missing contact numbers for enrichment.
4. **How did you handle future dates across tables?**
   Contextually per column semantics: future `activities.activity_date` (`4` rows > `2026-11-16`) is rejected as invalid historical telemetry, whereas future `opportunities.close_date` (`23` expected close dates) and `orders.contract_end_date` (`46` active subscriptions) are valid and retained.
5. **How do you guarantee idempotency when re-running?**
   `--today` replaces `date.today()`, deterministic sorting (`created_date, lead_id`) ensures reproducible survivor selection, and `load.py` uses atomic SQLite transactions (`DELETE` + `INSERT` inside `with conn:`) keyed on `run_date` for logs/snapshots and deterministic CSV overwrites.
6. **How did you pick your scoring weights and `MQL=25` / `SQL=60` thresholds?**
   Weights reflect buyer intent (`web_visit=2`, `email_open=3`, `form_submit=10`, `call=15`, `meeting=25`, `demo_request=30`) with 4-tier recency decay capped at `100`. Profiling showed natural gaps between low-activity `New` (`0–7.0`), `Working` (`26.8–51.2`), and `Qualified` (`62.2–100.0`).
7. **Why are there two different teams for `Lost / Lapsed` (`Win-back` vs `Reactivation`)?**
   A lapsed paying customer (`has_order=1`, expired contract) needs commercial win-back offers (`Win-back`), whereas a non-customer `Lost`/`Disqualified` or `Dormant` (>90d idle) prospect needs marketing re-engagement (`Reactivation`).
8. **Why does Query 3 show both `$298,000` and `$423,000`?**
   `$298,000` is the LTV of the 9 customers currently routed to `Renewals` (`Renewal Window`), while `$423,000` includes the `$125,000` from `L0123`, `L0139`, and `L0175` whose contracts also expire within 60 days but are held in `Service` due to open High-severity tickets.
9. **What happens if `sql_threshold` changes from `60` to `70` next month?**
   We update `config/rules.json`, bump `rule_version` (`v1.0.0` -> `v1.1.0`), and keep `daily_stage_snapshots` keyed by `(run_date, lead_id)` with `rule_version` recorded on every row—preserving historical reporting without rewriting past dates.
10. **What data anomaly would you escalate to CRM Ops on day one?**
    The `L7771`–`L7773` orphan records: `O00067` and `O00068` represent `$18,000` in real orders and `T00082` is an open High-severity ticket (`2026-11-12`), all missing from `leads.csv`—indicating a broken upstream CRM export filter or deleted parent records.
