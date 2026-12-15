# CRM Lifecycle ETL — Final Report

## 1. Summary

Built an end-to-end, idempotent Python + SQLite ETL pipeline in `crm-lifecycle-etl-assignment/` that transforms five raw CRM CSV extracts (`leads`, `activities`, `opportunities`, `orders`, `tickets`) relative to `--today 2026-11-16` into a reconciled SQLite warehouse (`output/warehouse.db`), a complete quarantine log (`output/rejects/rejects.csv`), and nine priority-sorted team work queues (`output/queues/*.csv`). All thresholds, scoring weights, and normalization mappings are externalized in a versioned configuration file (`config/rules.json`). Running the pipeline reconciles 100% of input records (`input = clean + merged + rejected`) across all five files, routes all 240 surviving leads to exactly one lifecycle stage and one owning team, answers all five analytics queries in `sql/analytics.sql`, and passes all 16 automated `pytest` tests.

---

## 2. Data Problems Found

| Problem | File | Count | Example | How It Was Fixed | Why |
|---|---|---|---|---|---|
| Missing email | `leads.csv` | 5 | `L8000` (`Anon Visitor0`, blank email/company/country) | Quarantined to `rejects.csv` (`missing_email`) | Cannot identify person or deduplicate without email |
| Malformed email | `leads.csv` | 4 | `L8500` (`john.doe@@mail.com`), `L8502` (`a@b`), `L8503` (`x y@z.com`) | Quarantined to `rejects.csv` (`invalid_email`) | Unusable for CRM matching or outreach |
| Duplicate leads (padded/uppercase email) | `leads.csv` | 10 | `L9001` (`"  HANA.PATEL@BRIGHT-WORKS-57.EXAMPLE.COM "`) matches `L0134` | Normalized email (`strip().lower()`), kept earliest `created_date` (`L0xxx`), backfilled blanks, mapped `old_id -> surviving_id` | Preserves historical orders/tickets on `L0xxx` while absorbing 20 new activities |
| Placeholder / blank phones | `leads.csv` | 66 placeholder + 82 blank | `phone = "12345"` on `L0006`, `L0007`, etc. | Normalized `"12345"` (`<7` digits) to `NULL`; formatted valid phones to `+1...` / `+91...` | `phone` is optional in data dictionary; rejecting on `"12345"` would drop paying customers |
| Mixed country & status casing | `leads.csv` | 150+ | `US`/`USA`/`United States`, `IN`/`india`/`India`, `NEW`/`new`/`New` | Canonicalized via `config/rules.json` lookups | Prevents split group-bys in SQL and routing bugs |
| Mixed date formats | All 5 files | 100+ | `27/10/2026`, `15-Mar-2025`, `2026-10-30` | Parsed multiple formats to ISO `YYYY-MM-DD` | Ensures reliable date math and chronological sorting |
| Currency strings | `opportunities.csv`, `orders.csv` | 20+ | `"$60,000"`, `"$24,000"` | Stripped `$` and `,`, parsed to `float` | Enables accurate LTV sums and Enterprise `$50k` checks |
| Duplicate `activity_id` | `activities.csv` | 6 | `A00317`, `A00586`, `A00646`, `A00725`, `A00791`, `A00816` | Deduplicated exact duplicate IDs and logged in `dedupe_map` | Prevents double-counting activities in lead score |
| Future-dated activities | `activities.csv` | 4 | `A00954` (`2026-12-23` > `2026-11-16`) | Quarantined to `rejects.csv` (`future_activity_date`) | Future touchpoints distort recency scoring (unlike future opp `close_date` / `contract_end_date`, which are valid) |
| Orphan child records | `activities.csv`, `orders.csv`, `tickets.csv` | 9 (6 + 2 + 1) | `O00067` (`L7771`), `O00068` (`L7772`), `T00082` (`L7773`), `A00948`–`A00953` | Quarantined to `rejects.csv` (`orphan_lead_id`) | Prevents silent drops and flags missing parent leads (`$18k` orders + High ticket) to Ops |
| Activities on rejected leads | `activities.csv` | 5 | `A00943`–`A00947` on `L8000`–`L8004` | Quarantined to `rejects.csv` (`rejected_parent_lead`) | Maintains strict referential integrity in warehouse |

---

## 3. Approach, Step by Step

1. **Extract (`src/extract.py`)**
   - *What it does:* Loads all 5 CSVs with `dtype=str, keep_default_na=False` and logs row counts.
   - *Alternatives:* Default `pd.read_csv()` type inference vs. explicit text-mode read.
   - *Why this won:* Prevents pandas from turning `"12345"` or blank strings into `NaN`/floats before validation.

2. **Clean (`src/clean.py`)**
   - *What it does:* Validates and normalizes emails, phones, dates, amounts, countries, statuses, stages, and severities; checks referential integrity against valid leads; quarantines every unusable row with JSON `raw_values` and `reason`.
   - *Alternatives:* Dropping bad rows inline vs. central quarantine list.
   - *Why this won:* Guarantees zero silent drops and enables full 5-table count reconciliation.

3. **Dedupe (`src/dedupe.py`)**
   - *What it does:* Groups clean leads by `email`, elects the earliest `created_date` (tie-break `lead_id`) as survivor, backfills blank attributes from merged rows, persists `dedupe_map`, and remaps `lead_id` on all 4 child tables.
   - *Alternatives:* Keep newest `created_date` vs. keep earliest `created_date`.
   - *Why this won:* Profiling showed `L9000`–`L9009` are recent duplicate captures (`2026-11-12..15`) lacking phone/orders/tickets, while `L0xxx` carry the historical orders and tickets.

4. **Score (`src/score.py`)**
   - *What it does:* Computes intent-weighted score (`web_visit=2`, `email_open=3`, `form_submit=10`, `call=15`, `meeting=25`, `demo_request=30`) with step recency decay (`<=30d: 1.0`, `31–90d: 0.75`, `91–180d: 0.50`, `>180d: 0.25`) capped at `100.0`.
   - *Alternatives:* Raw activity count vs. un-decayed sum vs. decayed weighted sum.
   - *Why this won:* Separates `New` (`0–7.0`), `MQL` (`26.8–51.2`), and `SQL` (`62.2–100.0`) cleanly around `MQL=25` and `SQL=60`.

5. **Route (`src/route.py`)**
   - *What it does:* Pure function `route(context, today, config) -> (stage, team, priority, reason)` evaluates 11 ordered rules (first match wins), producing one stage, one allowed team, priority, and plain-English explanation per lead.
   - *Alternatives:* Rule matrix in SQL vs. pure Python function driven by `config/rules.json`.
   - *Why this won:* Pure Python function is trivial to unit-test with synthetic contexts and cleanly separates policy thresholds (`rules.json`) from execution.

6. **Load (`src/load.py`)**
   - *What it does:* Writes 11 SQLite tables atomically (`with conn:`), creates `output/rejects/rejects.csv`, and creates one CSV per allowed team in `output/queues/` (all 9 teams, even if empty) sorted by `priority_rank ASC, lead_score DESC, lead_id ASC`.
   - *Alternatives:* Append-only CSVs/tables vs. idempotent full-table replace + date-keyed `pipeline_run_log` and `daily_stage_snapshots`.
   - *Why this won:* Re-running `--today 2026-11-16` never creates duplicates while still preserving historical daily snapshots across dates.

---

## 4. Lifecycle Design

See `docs/lifecycle_design.md` for full details.

| Precedence | Stage | Entry Condition | Owning Team | Why |
|---|---|---|---|---|
| 1 | `Service / At-Risk` | Non-closed ticket with `severity = High` or `status = Escalated` | `Service` | Fix critical incidents before pitching or renewing |
| 2 | `Renewal Window` | Customer (`has_order`) with `0 <= days_to_contract_end <= 60` | `Renewals` | Protect expiring recurring revenue |
| 3 | `Lost / Lapsed` (Customer) | Customer with `contract_end_date < today` | `Win-back` | Churned customers need dedicated win-back offers |
| 4 | `New Customer / Onboarding` | Customer with `0 <= order_age <= 30` days | `Customer Success (Onboarding)` | First 30 days drive adoption and retention |
| 5 | `Active Customer` | Remaining customers (`contract_end > +60d`, `order_age > 30d`) | `Account Management` | Mid-term QBRs and expansion |
| 6 | `Opportunity` | Non-customer with open opp (`Qualification`, `Proposal`, `Negotiation`) | `Enterprise Sales` (`size >= 500` or `opp >= $50k`) else `Inside Sales` | Active pipeline deals belong to AEs by segment |
| 7 | `Lost / Lapsed` (Prospect) | Non-customer, no open opp, `lead_status` in `Lost`, `Disqualified` | `Reactivation` | Keep closed/disqualified prospects out of active SDR queues |
| 8 | `SQL` | Non-customer, `score >= 60` or `lead_status = Qualified` | `Enterprise Sales` (`size >= 500`) else `Inside Sales` | Sales-ready leads need immediate follow-up |
| 9 | `Dormant` | Non-customer, `days_since_last_touch > 90` | `Reactivation` | Inactive >1 quarter; pause regular nurture |
| 10 | `MQL` | Non-customer, active `<= 90d`, `25 <= score < 60` | `Marketing Nurture` | Warm leads nurtured toward demo/SQL |
| 11 | `Subscriber` | Remaining clean non-customers (`score < 25`, active `<= 90d`) | `Marketing Nurture` | Early-stage automated education |

**Multi-stage conflicts:** Resolved deterministically by strict top-to-bottom precedence—for example, `L0123`, `L0139`, and `L0175` (Renewal Window + High open ticket) and `L0118` (6-day Onboarding + High open ticket) route to `Service`, while `L0138` (8-day Renewal + Pending Medium ticket) stays with `Renewals`.

---

## 5. Decision Log

Key decisions (full write-ups in `docs/decisions.md`):
1. **Reject email failures only; null `'12345'` phones** (options: drop on bad phone vs. null placeholder) -> keeps valid customers/opps; *ask business:* flag missing phones for enrichment?
2. **Quarantine orphans (`L777x`), rejected-parent children (`L800x`), and future activities (`> today`)** (options: clamp/drop silently vs. quarantine) -> zero silent drops; *ask Ops:* investigate missing `L7771`–`L7773` leads (`$18k` orders + High ticket).
3. **Earliest `created_date` survives deduplication + backfill** (options: newest vs. oldest) -> preserves orders/tickets on `L0xxx`; *ask business:* should newer duplicates overwrite non-blank `owner`?
4. **Intent-weighted + step-decayed scoring (`25` MQL, `60` SQL, cap `100`)** -> fits natural score gaps; *ask business:* add per-activity-type frequency caps?
5. **Enterprise cutoff `company_size >= 500` OR `opp_amount >= $50,000`** -> matches data gaps (`400 -> 650`, `$48k -> $60k`); *ask business:* route blank `company_size` to enrichment first?
6. **Only `High`/`Escalated` open tickets override Renewals/Onboarding** -> protects 8-day renewal `L0138`; *ask business:* escalate stale `Medium` tickets >14d?

---

## 6. Count Reconciliation

### Source File Reconciliation (`input = clean + merged + rejected`)

| File | Input Rows | Clean Rows | Merged Duplicates | Rejected Rows | Check (`clean + merged + rejected`) |
|---|---:|---:|---:|---:|---|
| `leads.csv` | 259 | 240 | 10 | 9 | `240 + 10 + 9 = 259` (Exact) |
| `activities.csv` | 963 | 942 | 6 | 15 | `942 + 6 + 15 = 963` (Exact) |
| `opportunities.csv` | 99 | 99 | 0 | 0 | `99 + 0 + 0 = 99` (Exact) |
| `orders.csv` | 68 | 66 | 0 | 2 | `66 + 0 + 2 = 68` (Exact) |
| `tickets.csv` | 82 | 81 | 0 | 1 | `81 + 0 + 1 = 82` (Exact) |

### Per-Team Queue Sizes (`output/queues/*.csv`)

| Team | Queue File | High | Medium | Low | Total |
|---|---|---:|---:|---:|---:|
| `Marketing Nurture` | `marketing_nurture.csv` | 0 | 31 | 70 | 101 |
| `Inside Sales` | `inside_sales.csv` | 13 | 21 | 0 | 34 |
| `Reactivation` | `reactivation.csv` | 0 | 0 | 28 | 28 |
| `Account Management` | `account_management.csv` | 0 | 10 | 6 | 16 |
| `Customer Success (Onboarding)` | `customer_success_onboarding.csv` | 7 | 8 | 0 | 15 |
| `Enterprise Sales` | `enterprise_sales.csv` | 12 | 3 | 0 | 15 |
| `Win-back` | `win_back.csv` | 0 | 4 | 11 | 15 |
| `Renewals` | `renewals.csv` | 5 | 4 | 0 | 9 |
| `Service` | `service.csv` | 7 | 0 | 0 | 7 |
| **Total** | **9 files** | **44** | **81** | **115** | **240** |

---

## 7. Analytics Results (`sql/analytics.sql`)

1. **Leads per lifecycle stage:** `Subscriber` 70 (29.2%), `Lost / Lapsed` 33 (13.8%), `MQL` 31 (12.9%), `SQL` 26 (10.8%), `Opportunity` 23 (9.6%), `Active Customer` 16 (6.7%), `New Customer / Onboarding` 15 (6.3%), `Dormant` 10 (4.2%), `Renewal Window` 9 (3.8%), `Service / At-Risk` 7 (2.9%). *Interpretation:* Healthy funnel shape with 101 marketing leads (`Subscriber`+`MQL`), 49 active sales leads (`SQL`+`Opportunity`), and 62 customers segmented across 5 post-sale stages.
2. **Workload per team and priority:** Highest volume is `Marketing Nurture` (101: 31 Medium, 70 Low) followed by `Inside Sales` (34: 13 High, 21 Medium) and `Reactivation` (28 Low), while high-urgency customer teams (`Service` 7, `Renewals` 9, `Onboarding` 15, `Enterprise Sales` 15) stay focused and actionable. *Interpretation:* Explicit `priority_rank` sorting surfaces urgent work at the top of every queue.
3. **Customer LTV in renewal window:** **$298,000.00** across 9 customers routed to `Renewals`, plus **$125,000.00** across 3 customers (`L0123`, `L0139`, `L0175`) whose contracts expire within 60 days but are currently held in `Service / At-Risk` (**$423,000.00** total expiring in 60 days). *Interpretation:* Resolving those 3 open High tickets unlocks 29.6% of expiring 60-day ARR before renewal outreach.
4. **Best lead source (SQL-or-better share):** `Paid Search` leads at **55.9%** (`19/34`), followed by `Trade Show` **53.3%** (`16/30`), `Referral` **50.0%** (`17/34`), `Website` **47.5%** (`19/40`), `Webinar` **44.1%** (`15/34`), `Outbound` **37.5%** (`12/32`), and `Partner` **36.1%** (`13/36`); all sources have `n = 30..40` (`OK (>=30)`). *Interpretation:* `Paid Search` and `Trade Show` deliver the highest qualified conversion share, though small sample sizes (`30–40`) mean ~3 percentage points per lead.
5. **Customers with a high-severity open ticket, ranked by value:** 7 customers totaling **$286,000.00** LTV—`L0118` Pioneer Finance 91 (`$120,000`, `T00042` Open), `L0139` Apex Foods 36 (`$60,000`, `T00053` Escalated), `L0175` Summit Labs 79 (`$60,000`, `T00065` Open), `L0228` Apex Health 48 (`$24,000`, `T00079` Escalated), `L0133` Cedar Studio 72 (`$12,000`, `T00049` Escalated), `L0037` Pioneer Logistics 58 (`$5,000`, `T00017` Open), and `L0123` North Finance 65 (`$5,000`, `T00044` Open). *Interpretation:* The top 3 accounts represent 83.9% (`$240,000`) of at-risk customer value and all 7 are routed to `Service` at `High` priority.

---

## 8. Testing and Verification

- **Automated tests (`pytest -v`):** **16 passed in 1.55s** across `tests/test_clean.py` (6 tests: email, phone, mixed dates, amounts, countries, future/orphan quarantine), `tests/test_dedupe_score.py` (2 tests: survivor selection + backfill + 4-table FK remapping, scoring decay + 100 cap), and `tests/test_route_and_load.py` (8 tests: all precedence rules, Enterprise split, Win-back, Onboarding/MQL/Dormant, full pipeline idempotency, and empty-team queue CSV creation).
- **Idempotency proof (two consecutive runs with `--today 2026-11-16`):**
  - Run 1: exit code `0`, `leads=240`, `activities=942`, `opportunities=99`, `orders=66`, `tickets=81`, `rejects=27`, `dedupe_map=16`, `pipeline_run_log=5`, `daily_stage_snapshots=240`.
  - Run 2: exit code `0`, identical counts on every table (`leads=240`, `activities=942`, `opportunities=99`, `orders=66`, `tickets=81`, `rejects=27`, `dedupe_map=16`, `pipeline_run_log=5`, `daily_stage_snapshots=240`) and identical 9 queue CSV counts.
- **Self-check bug caught & fixed:** During SQL execution testing, a quick semicolon split failed on Query 5 because `GROUP_CONCAT(..., '; ')` contains a semicolon inside a string literal; switched verification runner to `sqlparse.split()` and verified all 5 queries against `output/warehouse.db`.

---

## 9. Operations

- **Nightly scheduling:** Trigger `python -m src.main --today {{ ds }}` at `02:00 UTC` via Airflow/Prefect/cron; write to staging and atomically promote queues only after all assertions pass.
- **Bad-run detection:** Alert and halt promotion if (a) input row counts deviate >10% drop / >25% spike vs. 7-day median, (b) `leads` reject rate exceeds 5% (warn) or 15% (halt), (c) stage distribution shifts >10 percentage points without a `rule_version` bump, (d) max source dates lag >48h behind `--today`, or (e) `input != clean + merged + rejected`.
- **Rule changes without rewriting history:** Bump `rule_version` and `effective_date` in `config/rules.json`, persist `rule_version` on every `lead_routing` row, and store immutable `(run_date, lead_id)` rows in `daily_stage_snapshots`.

---

## 10. Limitations and What I Would Do With More Time

- **Incremental / CDC loading:** Currently `load.py` uses atomic full-table refresh for clean entities (ideal for 259-lead scale) while keying `pipeline_run_log` and `daily_stage_snapshots` by `run_date`; at 1M+ leads I would add `updated_at` watermarks and incremental merges.
- **Frequency caps & negative scoring:** Add per-activity-type daily caps in `score.py` to guard against email-scanner bots, plus negative points for unsubscribes/bounces if available.
- **Fuzzy / domain+name deduplication:** Currently deduplicates strictly on normalized `email`; would add secondary review candidates on `(first_name, last_name, company)` for contacts who switch email aliases.
- **Missing `leads` recovery for `L7771`–`L7773`:** Currently quarantined cleanly as orphans; would wire an automated Slack alert to CRM Ops when an orphan `order` or `High` ticket arrives.

---

## 11. How to Run

```bash
cd crm-lifecycle-etl-assignment
pip install -r requirements.txt
python -m src.main --today 2026-11-16
pytest -v
```

---

## 12. Interview Cheat Sheet (10 Likely Questions)

1. **Why `Service` before `Renewals`?** Fix active `High`/`Escalated` incidents (`L0123`, `L0139`, `L0175`) before asking for renewal signatures; routine `Medium`/`Low` pending tickets (`L0138`) do not block Renewals.
2. **Why keep `L0xxx` over `L900x` in dedupe?** `L0xxx` has earlier `created_date` plus all orders, opps, and tickets; `L900x` are recent captures with blank phones and 2 new activities each.
3. **Why not reject `'12345'` phones?** 66 leads (including paying customers) have `'12345'`; `email` is the primary person key, so nulling `'12345'` to `NULL` avoids losing revenue records.
4. **Why reject future `activities` but keep future `close_date` and `contract_end_date`?** Activities are past events (`> today` is invalid telemetry); opp `close_date` and `contract_end_date` are expected/future dates by design.
5. **How is idempotency guaranteed?** Mandatory `--today` flag, deterministic dedupe sort `(created_date, lead_id)`, and transactional SQLite `DELETE + INSERT` keyed by `run_date`.
6. **How were `MQL=25` and `SQL=60` chosen?** Data profiling revealed clean natural gaps (`0–7.0` low `New`, `26.8–51.2` `Working`, `62.2–100.0` `Qualified`).
7. **Difference between `Win-back` and `Reactivation`?** `Win-back` targets churned paying customers (expired contracts); `Reactivation` targets dormant (>90d idle) and closed-lost/disqualified prospects.
8. **Why does Query 3 mention both `$298k` and `$423k`?** `$298k` is directly in `Renewals` (9 accounts); `$423k` includes the `$125k` across 3 expiring accounts currently held in `Service / At-Risk`.
9. **How do you handle a threshold change (`60 -> 70`) without losing history?** Versioned `config/rules.json` (`rule_version`) + `daily_stage_snapshots` keyed by `(run_date, lead_id)`.
10. **First thing to tell CRM Ops after running this?** Investigate `L7771`–`L7773`—real orders (`$18k`) and an open High ticket exist without parent records in `leads.csv`.
