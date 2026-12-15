-- CRM Lifecycle ETL - Part C Analytics
-- Warehouse: output/warehouse.db (logical run_date = '2026-11-16', rule_version = 'v1.0.0')

-- ============================================================================
-- Query 1: Leads per lifecycle stage
-- Metric definition: Count and percentage share of clean, deduplicated leads
-- currently routed to each lifecycle stage (total = 240).
-- ============================================================================
SELECT
    stage,
    COUNT(*) AS lead_count,
    ROUND(100.0 * COUNT(*) / SUM(COUNT(*)) OVER (), 1) AS pct_of_leads
FROM lead_routing
GROUP BY stage
ORDER BY lead_count DESC, stage ASC;

/*
ACTUAL RESULTS (2026-11-16):
stage                      | lead_count | pct_of_leads
---------------------------+------------+-------------
Subscriber                 | 70         | 29.2
Lost / Lapsed              | 33         | 13.8
MQL                        | 31         | 12.9
SQL                        | 26         | 10.8
Opportunity                | 23         | 9.6
Active Customer            | 16         | 6.7
New Customer / Onboarding  | 15         | 6.3
Dormant                    | 10         | 4.2
Renewal Window             | 9          | 3.8
Service / At-Risk          | 7          | 2.9
(Total = 240)
*/


-- ============================================================================
-- Query 2: Workload per team and priority
-- Metric definition: Count of routed clean leads per owning team and priority
-- bucket (High, Medium, Low), ordered by team total workload then priority rank.
-- ============================================================================
SELECT
    team,
    priority,
    COUNT(*) AS lead_count
FROM lead_routing
GROUP BY team, priority, priority_rank
ORDER BY
    SUM(COUNT(*)) OVER (PARTITION BY team) DESC,
    team ASC,
    priority_rank ASC;

/*
ACTUAL RESULTS (2026-11-16):
team                          | priority | lead_count
------------------------------+----------+-----------
Marketing Nurture             | Medium   | 31
Marketing Nurture             | Low      | 70
Inside Sales                  | High     | 13
Inside Sales                  | Medium   | 21
Reactivation                  | Low      | 28
Account Management            | Medium   | 10
Account Management            | Low      | 6
Customer Success (Onboarding) | High     | 7
Customer Success (Onboarding) | Medium   | 8
Enterprise Sales              | High     | 12
Enterprise Sales              | Medium   | 3
Win-back                      | Medium   | 4
Win-back                      | Low      | 11
Renewals                      | High     | 5
Renewals                      | Medium   | 4
Service                       | High     | 7
(Total = 240 across all 9 teams)
*/


-- ============================================================================
-- Query 3: Customer lifetime value inside the renewal window
-- Metric definition:
--   Primary (routed Renewal Window): sum of historical order amounts (total_ltv)
--   for customers routed to stage = 'Renewal Window' (0..60 days to contract end,
--   no blocking High/Escalated ticket).
--   Also shows total contract-eligible LTV (including 3 customers whose renewal
--   is currently held by Service / At-Risk due to an open High-severity ticket).
-- ============================================================================
SELECT
    COUNT(*) AS renewal_routed_customers,
    ROUND(SUM(total_ltv), 2) AS renewal_routed_ltv,
    (
        SELECT COUNT(*)
        FROM lead_routing
        WHERE has_order = 1
          AND julianday(latest_contract_end_date) - julianday(run_date) BETWEEN 0 AND 60
    ) AS all_expiring_60d_customers,
    (
        SELECT ROUND(SUM(total_ltv), 2)
        FROM lead_routing
        WHERE has_order = 1
          AND julianday(latest_contract_end_date) - julianday(run_date) BETWEEN 0 AND 60
    ) AS all_expiring_60d_ltv
FROM lead_routing
WHERE stage = 'Renewal Window';

/*
ACTUAL RESULTS (2026-11-16):
renewal_routed_customers | renewal_routed_ltv | all_expiring_60d_customers | all_expiring_60d_ltv
-------------------------+--------------------+----------------------------+---------------------
9                        | 298000.0           | 12                         | 423000.0
(Note: $298,000.00 is directly actionable by Renewals; $125,000.00 across L0123, L0139, L0175 is
currently held in Service / At-Risk until open High/Escalated tickets are resolved.)
*/


-- ============================================================================
-- Query 4: Lead source with the best share of SQL-or-better leads
-- Metric definition:
--   SQL-or-better = clean leads currently at SQL, Opportunity, or Customer
--   stages (has_order = 1 OR stage IN ('SQL', 'Opportunity')).
--   Excludes Subscriber, MQL, Dormant, and non-customer Lost / Lapsed leads.
--   Includes denominator (total_leads) and small-sample flag (< 30 leads).
-- ============================================================================
SELECT
    l.source,
    SUM(CASE WHEN r.has_order = 1 OR r.stage IN ('SQL', 'Opportunity') THEN 1 ELSE 0 END) AS sql_or_better_leads,
    COUNT(*) AS total_leads,
    ROUND(
        100.0 * SUM(CASE WHEN r.has_order = 1 OR r.stage IN ('SQL', 'Opportunity') THEN 1 ELSE 0 END) / COUNT(*),
        1
    ) AS sql_or_better_pct,
    CASE WHEN COUNT(*) < 30 THEN 'SMALL_SAMPLE (<30)' ELSE 'OK (>=30)' END AS sample_flag
FROM leads l
JOIN lead_routing r ON l.lead_id = r.lead_id
GROUP BY l.source
ORDER BY sql_or_better_pct DESC, total_leads DESC;

/*
ACTUAL RESULTS (2026-11-16):
source      | sql_or_better_leads | total_leads | sql_or_better_pct | sample_flag
------------+---------------------+-------------+-------------------+------------
Paid Search | 19                  | 34          | 55.9              | OK (>=30)
Trade Show  | 16                  | 30          | 53.3              | OK (>=30)
Referral    | 17                  | 34          | 50.0              | OK (>=30)
Website     | 19                  | 40          | 47.5              | OK (>=30)
Webinar     | 15                  | 34          | 44.1              | OK (>=30)
Outbound    | 12                  | 32          | 37.5              | OK (>=30)
Partner     | 13                  | 36          | 36.1              | OK (>=30)
(Best share: Paid Search at 55.9% = 19/34; all 7 sources have n = 30..40, so differences
of a few leads represent ~3 percentage points.)
*/


-- ============================================================================
-- Query 5: Customers with a high-severity open ticket, ranked by value
-- Metric definition:
--   Clean customers (has_order = 1) with at least one non-closed ticket
--   (status != 'Closed') of severity = 'High', ranked by total_ltv DESC.
-- ============================================================================
SELECT
    l.lead_id,
    l.company,
    l.country,
    r.stage AS routed_stage,
    r.team AS routed_team,
    r.total_ltv,
    r.latest_contract_end_date,
    COUNT(t.ticket_id) AS open_high_ticket_count,
    GROUP_CONCAT(t.ticket_id || ' (' || t.status || ', ' || t.opened_date || ')', '; ') AS open_high_tickets
FROM leads l
JOIN lead_routing r ON l.lead_id = r.lead_id
JOIN tickets t ON l.lead_id = t.lead_id
WHERE r.has_order = 1
  AND t.status != 'Closed'
  AND t.severity = 'High'
GROUP BY
    l.lead_id, l.company, l.country, r.stage, r.team, r.total_ltv, r.latest_contract_end_date
ORDER BY r.total_ltv DESC, l.lead_id ASC;

/*
ACTUAL RESULTS (2026-11-16):
lead_id | company              | country        | routed_stage      | routed_team | total_ltv | latest_contract_end_date | open_high_ticket_count | open_high_tickets
--------+----------------------+----------------+-------------------+-------------+-----------+--------------------------+------------------------+----------------------------------
L0118   | Pioneer Finance 91   | United States  | Service / At-Risk | Service     | 120000.0  | 2027-11-10               | 1                      | T00042 (Open, 2026-11-11)
L0139   | Apex Foods 36        | United States  | Service / At-Risk | Service     | 60000.0   | 2026-12-15               | 1                      | T00053 (Escalated, 2026-11-11)
L0175   | Summit Labs 79       | United Kingdom | Service / At-Risk | Service     | 60000.0   | 2026-11-28               | 1                      | T00065 (Open, 2026-11-06)
L0228   | Apex Health 48       | UAE            | Service / At-Risk | Service     | 24000.0   | 2026-08-03               | 1                      | T00079 (Escalated, 2026-11-11)
L0133   | Cedar Studio 72      | United States  | Service / At-Risk | Service     | 12000.0   | 2026-09-07               | 1                      | T00049 (Escalated, 2026-11-09)
L0037   | Pioneer Logistics 58 | United Kingdom | Service / At-Risk | Service     | 5000.0    | 2026-02-21               | 1                      | T00017 (Open, 2026-11-09)
L0123   | North Finance 65     | United Kingdom | Service / At-Risk | Service     | 5000.0    | 2026-12-21               | 1                      | T00044 (Open, 2026-11-14)
(Total at-risk LTV = $286,000.00 across 7 customers)
*/
