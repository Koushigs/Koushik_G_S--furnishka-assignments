# CRM Lifecycle Design

## 1. Guiding Principle

Our routing design follows one core principle: **fix problems before selling, and protect existing revenue before chasing new leads.** Every clean, deduplicated lead is evaluated against a strict top-to-bottom precedence order and assigned to **exactly one lifecycle stage** and **exactly one owning team** (first match wins), with a priority and human-readable reason.

---

## 2. Lifecycle Stages, Entry Conditions & Team Ownership

All entry conditions use only columns present in `docs/DATA_DICTIONARY.md` evaluated relative to `--today` (`2026-11-16`):

| Precedence | Stage | Entry Condition (using available CRM fields) | Owning Team | Why This Team Owns It |
|---|---|---|---|---|
| **1** | **Service / At-Risk** | Any non-closed ticket (`ticket.status` in `Open`, `Pending`, `Escalated`) where `ticket.severity = High` OR `ticket.status = Escalated` | **Service** | Unresolved critical or escalated issues must be fixed before any renewal, upsell, win-back, or sales outreach. |
| **2** | **Renewal Window** | Customer (`>= 1` order) with `0 <= (latest_contract_end_date - today) <= 60` days | **Renewals** | Contracts expiring within 60 days require proactive commercial renewal execution to protect ARR. |
| **3** | **Lost / Lapsed (Customer)** | Customer (`>= 1` order) with `latest_contract_end_date < today` (`days_to_end < 0`) | **Win-back** | Churned customers already proved product fit and require dedicated commercial win-back offers, separate from cold leads. |
| **4** | **New Customer / Onboarding** | Customer (`>= 1` order) with `0 <= (today - latest_order_date) <= 30` days (and contract not in renewal/expired) | **Customer Success (Onboarding)** | First 30 days post-purchase determine implementation success, adoption, and early retention. |
| **5** | **Active Customer** | Remaining customers (`>= 1` order, `latest_order_date < today - 30d`, `latest_contract_end_date > today + 60d`) | **Account Management** | Steady-state paying accounts need QBRs, relationship management, and expansion discovery. |
| **6** | **Opportunity** | Non-customer with >= 1 open opportunity (`opp.stage` in `Qualification`, `Proposal`, `Negotiation`) | **Enterprise Sales** (if `company_size >= 500` or `max_open_opp_amount >= $50,000`) else **Inside Sales** | Active pipeline deals belong to Account Executives segmented by deal/company size to maximize close rate. |
| **7** | **Lost / Lapsed (Prospect)** | Non-customer, no open opportunity, and `lead_status` in `Lost`, `Disqualified` | **Reactivation** | Explicitly closed-lost or disqualified prospects should not stay in active sales queues; periodic low-touch reactivation tests if timing changed. |
| **8** | **SQL** | Non-customer, no open opportunity, not Lost/Disqualified, and (`lead_score >= 60` OR `lead_status = Qualified`) | **Enterprise Sales** (if `company_size >= 500`) else **Inside Sales** | High-intent leads that crossed the sales-qualification bar need immediate outbound follow-up to open an opportunity. |
| **9** | **Dormant** | Non-customer, no open opportunity, not Lost/Disqualified, `lead_score < 60`, and `days_since_last_touch > 90` (where last touch = max `activity_date`, or `created_date` if no activities) | **Reactivation** | Leads silent for over a quarter (observed gap in data: 85d vs 136d+) need re-engagement campaigns rather than regular nurture. |
| **10** | **MQL** | Non-customer, active within 90 days, `25 <= lead_score < 60` | **Marketing Nurture** | Engaged leads (e.g., `Working` or active `New` leads with repeated touchpoints) need targeted mid-funnel nurture to convert into SQLs. |
| **11** | **Subscriber** | Remaining clean non-customer leads (`lead_score < 25` and `days_since_last_touch <= 90`) | **Marketing Nurture** | Early/low-signal contacts belong in automated educational nurture until they build intent. |

> **All 9 allowed teams are represented:** `Service`, `Renewals`, `Win-back`, `Customer Success (Onboarding)`, `Account Management`, `Enterprise Sales`, `Inside Sales`, `Marketing Nurture`, and `Reactivation`. Every team receives a dedicated queue CSV (created even if empty).

---

## 3. Precedence Justification (First Match Wins)

1. **Service / At-Risk -> Service:** Never pitch or renew a customer while a High-severity or Escalated ticket is unresolved.
2. **Renewal Window -> Renewals:** Existing recurring revenue expiring within 60 days is higher priority than routine onboarding or expansion.
3. **Lost / Lapsed (Customer) -> Win-back:** Expired paying customers require dedicated churn recovery before standard account management.
4. **New Customer / Onboarding -> Customer Success (Onboarding):** Newly closed orders need immediate implementation focus to avoid early churn.
5. **Active Customer -> Account Management:** Healthy mid-term customers stay with AM for ongoing relationship and expansion.
6. **Opportunity -> Enterprise / Inside Sales:** Active open deals already in sales motion beat pre-opportunity leads.
7. **Lost / Lapsed (Prospect) -> Reactivation:** Explicit sales dispositions (`Lost`/`Disqualified`) prevent recycled cold leads from cluttering active SDR queues.
8. **SQL -> Enterprise / Inside Sales:** Sales-ready leads (`score >= 60` or `Qualified`) are routed to sales immediately to create opportunities.
9. **Dormant -> Reactivation:** Prospects inactive > 90 days leave standard nurture to protect deliverability and focus reactivation.
10. **MQL -> Marketing Nurture:** Warm, recently active prospects (`score 25–59`) receive conversion-focused nurture.
11. **Subscriber -> Marketing Nurture:** Default early-stage landing zone for low-intent recent contacts.

---

## 4. Handling Multi-Stage Conflicts

Real CRM leads frequently satisfy multiple stage criteria simultaneously. Strict top-to-bottom evaluation resolves every conflict deterministically and records the winning condition in `routing_reason`:

- **At-Risk + Renewal Window (`L0123`, `L0139`, `L0175`):** All three have contracts expiring within 12–35 days *and* an `Open`/`Escalated` `High`-severity ticket. Precedence routes them to **Service** (`Service / At-Risk`) first so support resolves the blocker before Renewals requests signature.
- **At-Risk + Onboarding (`L0118`):** Purchased 6 days ago ($120,000) and has an `Open High` ticket (`T00042`). Routed to **Service** immediately rather than standard Onboarding.
- **At-Risk + Expired (`L0037`, `L0133`, `L0228`):** Expired contracts with open/escalated `High` tickets go to **Service** first to close open issues before **Win-back** approaches them.
- **Medium/Low Open Tickets + Renewal/Onboarding (`L0138`, `L0092`):** Non-high `Pending`/`Open` tickets do *not* block Renewals (8 days left on `L0138`) or Onboarding (`L0092`), avoiding unnecessary renewal delays over routine inquiries.
- **Lead Status vs. Behavioral Score (`L0192`, `L0023`, `L0096`, etc.):** 9 leads still labeled `New` in CRM have decayed scores of 32.2–47.0 (`>= 25`). Behavioral scoring promotes them to **MQL** instead of trusting stale manual `lead_status`.

---

## 5. Assumed Business Rules & Questions for the Business

1. **Renewal Window = 60 days (`0 <= days_to_end <= 60`):** Data shows 7 contracts expiring in 0–30d, 5 in 31–60d, 0 in 61–90d, and the next at 94d. *Question:* Does Renewals start outreach at 60 days or 90 days before contract end, and should different contract sizes have different lead times?
2. **Enterprise Segment = `company_size >= 500` OR `open_opp_amount >= $50,000`:** Company sizes in data jump from 400 to 650/1200/3000, and opp amounts cluster at <=$48k vs >=$60k. *Question:* What is Furnishka's exact employee-count and ACV cutoff between Inside Sales and Enterprise Sales, and how should blank `company_size` (`18` leads) be routed?
3. **Behavioral Override of `lead_status`:** We let activity score >= 25 promote `New` leads to `MQL`, while explicit `Lost`/`Disqualified` stays in `Lost / Lapsed -> Reactivation` unless an open opportunity exists. *Question:* Should a `Disqualified` lead who later submits a `demo_request` automatically re-enter SQL, or require manual sales review?
4. **Onboarding Duration = 30 days:** 16 customers purchased within 22 days, 1 at 70 days (`L0041`), and the rest >= 97 days. *Question:* Is onboarding considered complete at 30 days, 60 days, or upon a product milestone not yet in the CRM export?
5. **Dormancy Cutoff = 90 days without activity:** Data shows a clean gap between active `New` leads (<= 85 days idle) and stale `New` leads (136–363 days idle). *Question:* After 90 days of inactivity, should `Marketing Nurture` pause standard emails and hand off to `Reactivation`?
