"""Lifecycle classification and deterministic team routing."""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any

import pandas as pd

from src.rules_config import RulesConfig

logger = logging.getLogger(__name__)


def _to_date(value: date | str | None) -> date | None:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    if isinstance(value, date):
        return value
    return datetime.strptime(str(value), "%Y-%m-%d").date()


def route(context: dict[str, Any], today: date, config: RulesConfig) -> tuple[str, str, str, str]:
    """Pure routing function: return (stage, team, priority, reason) for one lead context.

    Strict top-to-bottom precedence (first match wins):
      1. Service / At-Risk          -> Service
      2. Renewal Window             -> Renewals
      3. Lost / Lapsed (Customer)   -> Win-back
      4. New Customer / Onboarding  -> Customer Success (Onboarding)
      5. Active Customer            -> Account Management
      6. Opportunity                -> Enterprise Sales / Inside Sales
      7. Lost / Lapsed (Prospect)   -> Reactivation
      8. SQL                        -> Enterprise Sales / Inside Sales
      9. Dormant                    -> Reactivation
     10. MQL                        -> Marketing Nurture
     11. Subscriber                 -> Marketing Nurture
    """
    t = config.thresholds
    company_size = context.get("company_size")
    if company_size is not None and pd.isna(company_size):
        company_size = None
    else:
        company_size = int(company_size) if company_size is not None else None

    score = float(context.get("decayed_score", 0.0))
    days_idle = int(context.get("days_since_last_touch", 0))
    lead_status = str(context.get("lead_status", "New"))

    has_order = bool(context.get("has_order", False))
    total_ltv = float(context.get("total_ltv", 0.0))
    latest_order_date = _to_date(context.get("latest_order_date"))
    latest_contract_end = _to_date(context.get("latest_contract_end_date"))

    open_high_tickets = context.get("open_high_tickets") or []
    open_other_tickets = context.get("open_other_tickets") or []
    open_opps = context.get("open_opportunities") or []

    days_to_end = (latest_contract_end - today).days if latest_contract_end else None
    order_age = (today - latest_order_date).days if latest_order_date else None

    # 1. Service / At-Risk
    if open_high_tickets:
        ticket_desc = ", ".join(
            f"{tk['ticket_id']} ({tk['status']}/{tk['severity']})" for tk in open_high_tickets
        )
        override_note = ""
        if has_order and days_to_end is not None:
            if 0 <= days_to_end <= t.renewal_window_days:
                override_note = f"; overrides Renewal Window ({days_to_end}d remaining)"
            elif days_to_end < 0:
                override_note = f"; overrides Win-back (expired {-days_to_end}d ago)"
            elif order_age is not None and order_age <= t.onboarding_days:
                override_note = f"; overrides Onboarding ({order_age}d since order)"
        stage, team, priority = "Service / At-Risk", "Service", "High"
        reason = f"Open high-severity/escalated ticket(s) {ticket_desc}{override_note}."

    # 2. Renewal Window
    elif has_order and days_to_end is not None and 0 <= days_to_end <= t.renewal_window_days:
        stage, team = "Renewal Window", "Renewals"
        priority = "High" if days_to_end <= t.renewal_urgent_days else "Medium"
        reason = (
            f"Customer contract ends on {latest_contract_end} ({days_to_end}d from {today}; "
            f"within {t.renewal_window_days}d window, LTV ${total_ltv:,.0f})."
        )

    # 3. Lost / Lapsed (Customer)
    elif has_order and days_to_end is not None and days_to_end < 0:
        stage, team = "Lost / Lapsed", "Win-back"
        priority = "Medium" if total_ltv >= t.high_ltv_threshold else "Low"
        reason = (
            f"Customer contract expired on {latest_contract_end} ({-days_to_end}d ago, "
            f"LTV ${total_ltv:,.0f}); route to Win-back."
        )

    # 4. New Customer / Onboarding
    elif has_order and order_age is not None and order_age <= t.onboarding_days:
        stage, team = "New Customer / Onboarding", "Customer Success (Onboarding)"
        priority = "High" if total_ltv >= t.high_ltv_threshold else "Medium"
        reason = (
            f"New customer ordered {latest_order_date} ({order_age}d ago <= {t.onboarding_days}d "
            f"onboarding window, LTV ${total_ltv:,.0f})."
        )

    # 5. Active Customer
    elif has_order:
        stage, team = "Active Customer", "Account Management"
        priority = "Medium" if (total_ltv >= t.high_ltv_threshold or open_other_tickets) else "Low"
        ticket_note = f"; {len(open_other_tickets)} open Med/Low ticket(s)" if open_other_tickets else ""
        reason = (
            f"Active mid-term customer (order age {order_age}d, contract ends {latest_contract_end}, "
            f"LTV ${total_ltv:,.0f}{ticket_note})."
        )

    # 6. Opportunity (non-customer with open deal)
    elif open_opps:
        max_amt = max(float(op["amount"]) for op in open_opps)
        stages_list = ", ".join(f"{op['opp_id']} ({op['stage']} ${float(op['amount']):,.0f})" for op in open_opps)
        is_enterprise = (company_size is not None and company_size >= t.enterprise_company_size) or (
            max_amt >= t.enterprise_opp_amount
        )
        team = "Enterprise Sales" if is_enterprise else "Inside Sales"
        is_high = any(op["stage"] == "Negotiation" for op in open_opps) or max_amt >= t.enterprise_opp_amount
        priority = "High" if is_high else "Medium"
        stage = "Opportunity"
        seg_reason = (
            f"company_size={company_size}, max_opp=${max_amt:,.0f}"
        )
        reason = f"Open opportunity {stages_list}; routed to {team} ({seg_reason})."

    # 7. Lost / Lapsed (Prospect)
    elif lead_status in ("Lost", "Disqualified"):
        stage, team, priority = "Lost / Lapsed", "Reactivation", "Low"
        reason = f"Non-customer with sales disposition '{lead_status}' and no open opportunity."

    # 8. SQL
    elif score >= t.sql_score or lead_status == "Qualified":
        is_enterprise = company_size is not None and company_size >= t.enterprise_company_size
        team = "Enterprise Sales" if is_enterprise else "Inside Sales"
        priority = "High" if (score >= t.sql_high_priority_score or is_enterprise) else "Medium"
        stage = "SQL"
        reason = (
            f"Sales-qualified prospect (score={score:.1f}, status={lead_status}, "
            f"company_size={company_size}); routed to {team}."
        )

    # 9. Dormant
    elif days_idle > t.dormant_days:
        stage, team, priority = "Dormant", "Reactivation", "Low"
        reason = f"Prospect inactive for {days_idle}d (> {t.dormant_days}d threshold, score={score:.1f})."

    # 10. MQL
    elif score >= t.mql_score:
        stage, team, priority = "MQL", "Marketing Nurture", "Medium"
        reason = (
            f"Marketing-qualified engagement (score={score:.1f} >= {t.mql_score:.0f}, "
            f"last touch {days_idle}d ago; CRM status='{lead_status}')."
        )

    # 11. Subscriber
    else:
        stage, team, priority = "Subscriber", "Marketing Nurture", "Low"
        reason = f"Early-stage prospect (score={score:.1f} < {t.mql_score:.0f}, last touch {days_idle}d ago)."

    if team not in config.allowed_teams:
        raise ValueError(f"Routed team '{team}' is not in allowed_teams")
    return stage, team, priority, reason


def route_all_leads(
    tables: dict[str, pd.DataFrame],
    scores_df: pd.DataFrame,
    today: date,
    config: RulesConfig,
) -> pd.DataFrame:
    """Evaluate routing rules for every surviving clean lead."""
    leads_df = tables["leads"]
    opps_df = tables["opportunities"]
    orders_df = tables["orders"]
    tickets_df = tables["tickets"]

    score_map = {row["lead_id"]: row for row in scores_df.to_dict(orient="records")}

    opps_by_lead: dict[str, list[dict[str, Any]]] = {}
    if not opps_df.empty:
        for row in opps_df.to_dict(orient="records"):
            opps_by_lead.setdefault(row["lead_id"], []).append(row)

    orders_by_lead: dict[str, list[dict[str, Any]]] = {}
    if not orders_df.empty:
        for row in orders_df.to_dict(orient="records"):
            orders_by_lead.setdefault(row["lead_id"], []).append(row)

    tickets_by_lead: dict[str, list[dict[str, Any]]] = {}
    if not tickets_df.empty:
        for row in tickets_df.to_dict(orient="records"):
            tickets_by_lead.setdefault(row["lead_id"], []).append(row)

    open_opp_stages = set(config.normalization["open_opp_stages"])
    routing_rows: list[dict[str, Any]] = []

    for lead in leads_df.to_dict(orient="records"):
        lid = lead["lead_id"]
        sc = score_map.get(lid, {"decayed_score": 0.0, "days_since_last_touch": 0})
        lead_orders = orders_by_lead.get(lid, [])
        lead_opps = opps_by_lead.get(lid, [])
        lead_tickets = tickets_by_lead.get(lid, [])

        has_order = len(lead_orders) > 0
        total_ltv = round(sum(float(o["amount"]) for o in lead_orders), 2)
        latest_order_date = max((o["order_date"] for o in lead_orders), default=None)
        latest_contract_end = max((o["contract_end_date"] for o in lead_orders), default=None)

        open_opps = [op for op in lead_opps if op["stage"] in open_opp_stages]
        open_opp_amount = round(sum(float(op["amount"]) for op in open_opps), 2)

        open_high_tickets = [
            tk for tk in lead_tickets
            if tk["status"] != "Closed" and (tk["severity"] == "High" or tk["status"] == "Escalated")
        ]
        open_other_tickets = [
            tk for tk in lead_tickets
            if tk["status"] != "Closed" and tk not in open_high_tickets
        ]

        context = {
            "lead_id": lid,
            "lead_status": lead["lead_status"],
            "company_size": lead["company_size"],
            "decayed_score": sc["decayed_score"],
            "days_since_last_touch": sc["days_since_last_touch"],
            "has_order": has_order,
            "total_ltv": total_ltv,
            "latest_order_date": latest_order_date,
            "latest_contract_end_date": latest_contract_end,
            "open_opportunities": open_opps,
            "open_high_tickets": open_high_tickets,
            "open_other_tickets": open_other_tickets,
        }

        stage, team, priority, reason = route(context, today, config)
        routing_rows.append(
            {
                "lead_id": lid,
                "stage": stage,
                "team": team,
                "priority": priority,
                "priority_rank": config.priority_ranks[priority],
                "lead_score": float(sc["decayed_score"]),
                "has_order": int(has_order),
                "total_ltv": total_ltv,
                "open_opp_amount": open_opp_amount,
                "latest_order_date": latest_order_date,
                "latest_contract_end_date": latest_contract_end,
                "routing_reason": reason,
                "rule_version": config.rule_version,
                "run_date": today.strftime("%Y-%m-%d"),
            }
        )

    routing_df = pd.DataFrame(routing_rows)
    if not routing_df.empty:
        stage_summary = routing_df["stage"].value_counts().to_dict()
        team_summary = routing_df["team"].value_counts().to_dict()
        logger.info("ROUTE total=%d stages=%s", len(routing_df), stage_summary)
        logger.info("ROUTE teams=%s", team_summary)
    return routing_df
