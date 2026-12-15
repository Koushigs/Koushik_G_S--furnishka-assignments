# Decision Log & Operations Runbook

All decisions below were made after profiling the 5 raw CSV extracts in `data/raw/` against `today = 2026-11-16`.

---

## Part 1: Engineering & Business Decisions

### 1. Lead Rejection Criteria vs. Field-Level Normalization
- **Decision:** Reject leads only when the primary identity (`email`) is missing or syntactically invalid (`9` rows: `L8000`–`L8004` blank email, `L8500`–`L8503` malformed email). Normalize placeholder phone `'12345'` (`66` rows) to `NULL` without rejecting the lead.
- **Options considered:**
  1. Reject leads missing *either* email or valid phone (`148` leads would be dropped!).
  2. Reject only missing/invalid email; normalize invalid phones (`12345`) to `NULL` and keep the lead.
- **Why this one:** `DATA_DICTIONARY.md` defines `email` as the person identifier for matching and explicitly states `phone` may be incomplete. Rejecting on `'12345'` or blank phone would drop over half of paying customers and active opportunities (`66` leads have `'12345'`, `82` are blank).
- **Risk / question for the business:** Are Inside Sales reps blocked when calling SQLs with `phone IS NULL`, and should we add a phone-enrichment flag/step before outbound dialer sync?

### 2. Child Record Quarantine (Orphans, Rejected Parents, Future Activities)
- **Decision:** Quarantine to `output/rejects/rejects.csv`:
  - `6` orphan activities (`L7771`–`L7776`), `2` orphan orders (`O00067`–`O00068`), and `1` orphan ticket (`T00082`).
  - `5` activities (`A00943`–`A00947`) attached to rejected leads (`L8000`–`L8004`).
  - `4` future-dated activities (`A00954`–`A00957`, dates `2026-11-26` to `2026-12-23` > `2026-11-16`).
  - Keep future `opportunities.close_date` (`23` rows) because they are *expected* close dates on open deals, and future `orders.contract_end_date` (`46` rows) because subscriptions end in the future.
- **Options considered:**
  1. Drop orphans silently via inner joins or clamp future activity dates to `today`.
  2. Quarantine all referentially broken and future-dated activity rows with explicit reasons.
- **Why this one:** Assignment constraint requires zero silent drops; future `activity_date` likely reflects CRM timezone/import bugs or scheduled tasks mistakenly logged as completed touchpoints and would distort recency scoring if kept.
- **Risk / question for the business:** Do `L7771`–`L7773` represent real customers whose `leads.csv` rows failed to export (`$18,000` in orders `O00067`–`O00068` and an open High ticket `T00082`)? Ops should investigate `L777x` in the upstream CRM immediately.

### 3. Lead & Activity Deduplication Strategy
- **Decision:** Deduplicate leads by normalized email (`email.strip().lower()`), selecting the **earliest `created_date`** (tie-break: lowest `lead_id`) as the survivor, and **backfilling** blank non-key attributes (`phone`, `owner`, `company_size`, `industry`, `country`) from duplicate rows if the survivor is blank. Deduplicate exact duplicate `activity_id` rows (`6` rows in `activities.csv`) keeping one row. Remap all child `lead_id`s (`20` activities on `L9000`–`L9009`) to the surviving `lead_id` via `dedupe_map`.
- **Options considered:**
  1. Keep the *newest* `created_date` (`L9000`–`L9009`) as survivor and remap all `L0xxx` orders/tickets/opps to `L900x`.
  2. Keep the *oldest* `created_date` (`L0xxx`) as survivor, backfill missing fields, and remap `L900x` child activities to `L0xxx`.
- **Why this one:** Profiling showed `L9000`–`L9009` are recent duplicate captures (`2026-11-12` to `2026-11-15`) with padded/uppercase emails, blank phones, and no orders/opps/tickets, whereas `L0xxx` records hold all historical orders, opportunities, tickets, and phone numbers. Keeping the earliest record preserves primary CRM identity and enriches it with the 20 new activities.
- **Risk / question for the business:** If a newer duplicate carries an updated `owner` or `lead_status` (in this dataset all 10 pairs agreed on `lead_status`, `owner`, and `company_size`), should newer values overwrite older non-blank values?

### 4. Lead Scoring Weights, Recency Decay, and Cap
- **Decision:** Weighted sum over clean deduplicated activities on or before `today`:
  - Weights: `web_visit=2`, `email_open=3`, `form_submit=10`, `call=15`, `meeting=25`, `demo_request=30`
  - Recency decay multiplier by age `(today - activity_date).days`: `0–30d: 1.0`, `31–90d: 0.75`, `91–180d: 0.50`, `>180d: 0.25`
  - Capped at `100.0` (rounded to 1 decimal place).
- **Options considered:**
  1. Unweighted activity count or flat sum without recency decay.
  2. Intent-tiered weights with step recency decay and a 100-point cap.
- **Why this one:** High-intent actions (`demo_request`, `meeting`, `call`) signal buying readiness far more than passive `web_visit`/`email_open`. Decay prevents year-old bursts from keeping stale leads in SQL forever. On the actual dataset, this creates clean natural separation: `New` (low) scores `0–7.0`, `Working`+engaged `New` (`MQL`) score `26.8–51.2`, and `Qualified` (`SQL`) score `62.2–100.0`.
- **Risk / question for the business:** Should multi-touch `web_visit` / `email_open` counts also have per-type frequency caps (e.g., max 10 `web_visit`s counted) so heavy bot/clicker traffic cannot inflate an MQL into an SQL?

### 5. MQL (`25`) and SQL (`60`) Thresholds
- **Decision:** `MQL >= 25`, `SQL >= 60` (or `lead_status == 'Qualified'` if non-customer without an open opp).
- **Options considered:**
  1. `SQL >= 50` (would pull top `Working` lead `L0048` at `51.2` into Sales without any meeting/demo).
  2. `SQL >= 60` and `MQL >= 25`.
- **Why this one:** In the real data, there is a clean gap between `51.2` (max `Working`) and `62.2` (min `Qualified`), and between `7.0` (max low-intent `New`) and `26.8` (min `Working`). Thresholds `25` and `60` sit squarely inside those natural gaps.
- **Risk / question for the business:** Does Sales agree that `Working` leads with score ~50 stay in Marketing Nurture until they reach 60 or request a demo/meeting?

### 6. Enterprise Segmentation (`company_size >= 500` OR `open_opp_amount >= $50,000`)
- **Decision:** Route `Opportunity` and `SQL` leads to `Enterprise Sales` when `company_size >= 500` OR (for Opportunity) `max_open_opp_amount >= 50000`; otherwise `Inside Sales`.
- **Options considered:**
  1. `company_size >= 1000` only (misses 650-employee accounts and $65k–$90k deals at smaller companies).
  2. `company_size >= 500` OR `open_opp_amount >= 50000`.
- **Why this one:** Distinct `company_size` values in the data jump from `400` to `650, 1200, 3000`, and opportunity amounts jump from `$48,000` to `$60,000+`. Combining employee count and deal size ensures large ACV deals (`L0018` $65k, `L0040` $65k, `L0104` $90k, `L0197` $90k) get Enterprise AE coverage even when `company_size` is <500.
- **Risk / question for the business:** Should blank `company_size` (`18` leads) default to `Inside Sales` (current choice) or go to a data-enrichment queue first?

### 7. Ticket Severity Handling in `Service / At-Risk` vs. `Renewal Window` / `Onboarding`
- **Decision:** Only non-closed tickets with `severity == 'High'` OR `status == 'Escalated'` trigger `Service / At-Risk` (`Service` team). Open/Pending `Medium`/`Low` tickets do *not* pull a customer out of `Renewal Window` (`L0138`) or `Onboarding` (`L0092`).
- **Options considered:**
  1. Any non-closed ticket (including `Pending Low` / `Pending Medium`) blocks Renewals and Onboarding.
  2. Only `High`-severity or `Escalated` non-closed tickets trigger `Service / At-Risk` override.
- **Why this one:** `L0138` has a contract expiring in `8` days (`Pending Medium` ticket) and `L0092` is 20 days into onboarding (`Pending Low` ticket). Blocking a 8-day renewal for a routine `Medium` inquiry risks unintentional churn, while `High`/`Escalated` tickets (`L0123`, `L0139`, `L0175`) clearly require Service intervention first.
- **Risk / question for the business:** Should `Pending Medium` tickets open for >14 days also escalate to `Service / At-Risk`?

### 8. Country & Status Normalization
- **Decision:** Map `US`, `USA`, `United States` -> `United States`; `UK`, `United Kingdom` -> `United Kingdom`; `IN`, `india`, `India` -> `India`; `Germany` -> `Germany`; `UAE` -> `UAE`. Normalize `lead_status`, `opp.stage`, `ticket.status`, `ticket.severity` via case-insensitive canonical lookup.
- **Options considered:**
  1. ISO-2 codes (`US`, `GB`, `IN`, `DE`, `AE`) vs full canonical English names.
  2. Full canonical English names (`United States`, `United Kingdom`, `India`, `Germany`, `UAE`).
- **Why this one:** Matches the majority of existing raw values (`United States`, `United Kingdom`, `India`, `Germany`, `UAE`) and makes SQL/queue outputs immediately readable for Sales and CS teams.
- **Risk / question for the business:** Should `UAE` be expanded to `United Arab Emirates` for downstream billing/tax systems?

---

## Part 2: Operations & Production Readiness (Part D)

### 1. Nightly Scheduling
- Schedule via **Airflow / Prefect / cron** at `02:00 UTC` after daily CRM extract landing (passing logical run date `python -m src.main --today {{ ds }}`).
- Never rely on `date.today()` inside the pipeline; `--today` makes every run deterministic, backfillable, and testable.
- Write outputs to a staging SQLite transaction / temp directory and atomically commit/promote queue CSVs only after validation checks pass.

### 2. Bad-Run Detection & Alerting
Before promoting nightly queues to CRM/Slack, run automated data-quality circuit breakers against `pipeline_run_log`:
1. **Row-count delta check:** Compare input and clean counts per table against the trailing 7-day rolling median; fail/alert if `leads` drops by >10% or spikes >25% unexpectedly.
2. **Reject-rate threshold:** Alert Warning if `leads` reject rate > 5%, **Halt & Page** if > 15% (indicates broken upstream CSV delimiter, schema drift, or blank email column).
3. **Stage drift check:** Compare today's stage distribution (`%` per stage) against yesterday's snapshot; alert if any stage shifts by >10 percentage points in a single day without a `rule_version` change.
4. **Freshness check:** Verify `max(created_date)` or `max(activity_date)` is within 48 hours of `--today`; warn if upstream CRM export is stale.
5. **Reconciliation assertion:** Hard-fail if `input_rows != clean_rows + merged_duplicates + rejected_rows` for any of the 5 files, or if any clean lead lacks `(stage, team, priority, reason)`.

### 3. Handling Rule Changes Without Rewriting History
For example, changing `"sql_threshold": 60 -> 70`:
1. **Externalized, versioned rules (`config/rules.json`):** Every config file carries `"rule_version": "v1.0.0"` and `"effective_date": "2026-11-16"`. Rule changes are PR-reviewed in Git and bump `rule_version` (e.g., `v1.1.0`).
2. **Audit column on routing output:** Every row in `lead_routing` stores `rule_version` and `run_date` (`today`).
3. **Append-only `daily_stage_snapshots` table:** Keyed on `(run_date, lead_id)`. Yesterday's `2026-11-15` snapshot stays immutable with `rule_version = 'v1.0.0'` and `sql_threshold = 60`, while `2026-11-16+` snapshots reflect `v1.1.0` (`sql_threshold = 70`). Analysts can track genuine customer movement vs. policy shifts (`WHERE rule_version = ...`) without rewriting historical tables.
