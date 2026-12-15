"""Clean stage: validate, normalize, and quarantine unusable CRM records."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

import pandas as pd

from src.rules_config import RulesConfig

logger = logging.getLogger(__name__)

EMAIL_REGEX = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
DATE_FORMATS = ("%Y-%m-%d", "%d/%m/%Y", "%d-%b-%Y", "%m/%d/%Y")


@dataclass
class CleanResult:
    """Outputs and reconciliation counts from the clean stage."""

    tables: dict[str, pd.DataFrame]
    rejects: pd.DataFrame
    activity_merges: pd.DataFrame
    reconciliation: dict[str, dict[str, int]]


def normalize_email(raw: str) -> tuple[str | None, str | None]:
    """Validate and normalize an email address; return (normalized, reject_reason)."""
    cleaned = (raw or "").strip().lower()
    if not cleaned:
        return None, "missing_email"
    if ".." in cleaned or not EMAIL_REGEX.match(cleaned):
        return None, "invalid_email"
    return cleaned, None


def normalize_phone(raw: str) -> str | None:
    """Normalize phone to E.164-like digits; return None for blank/placeholder (<7 digits)."""
    text = (raw or "").strip()
    if not text:
        return None
    digits = re.sub(r"\D", "", text)
    if len(digits) < 7:
        return None
    if text.startswith("+"):
        return f"+{digits}"
    if len(digits) == 10:
        return f"+1{digits}"
    return f"+{digits}"


def parse_iso_date(raw: str) -> str | None:
    """Parse supported mixed date strings into ISO YYYY-MM-DD."""
    text = (raw or "").strip()
    if not text:
        return None
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def parse_amount(raw: str) -> float | None:
    """Parse currency string (e.g. '$60,000') into non-negative float."""
    text = (raw or "").strip()
    if not text:
        return None
    cleaned = text.replace("$", "").replace(",", "").strip()
    try:
        value = float(cleaned)
    except ValueError:
        return None
    if value < 0:
        return None
    return round(value, 2)


def normalize_country(raw: str, country_map: dict[str, str]) -> str | None:
    """Normalize country name/code using configured lookup."""
    text = (raw or "").strip()
    if not text:
        return None
    return country_map.get(text.lower(), text.title())


def normalize_lookup(raw: str, mapping: dict[str, str]) -> str | None:
    """Normalize controlled vocabulary values case-insensitively."""
    text = (raw or "").strip()
    if not text:
        return None
    return mapping.get(text.lower())


def parse_positive_int(raw: str) -> tuple[int | None, bool]:
    """Parse optional positive integer; returns (value, is_valid)."""
    text = (raw or "").strip()
    if not text:
        return None, True
    try:
        value = int(text)
    except ValueError:
        return None, False
    if value <= 0:
        return None, False
    return value, True


def _make_reject(source_file: str, record_id: str, lead_id: str, reason: str, raw_row: dict[str, Any]) -> dict[str, str]:
    return {
        "source_file": source_file,
        "record_id": str(record_id),
        "lead_id": str(lead_id),
        "reason": reason,
        "raw_values": json.dumps(raw_row, ensure_ascii=False),
    }


def _clean_leads(
    df: pd.DataFrame,
    config: RulesConfig,
    rejects: list[dict[str, str]],
) -> tuple[pd.DataFrame, set[str], set[str]]:
    norm_cfg = config.normalization
    clean_rows: list[dict[str, Any]] = []
    raw_lead_ids: set[str] = set()
    rejected_lead_ids: set[str] = set()
    nulled_phones = 0

    for row in df.to_dict(orient="records"):
        lead_id = row["lead_id"].strip()
        raw_lead_ids.add(lead_id)

        email, email_err = normalize_email(row.get("email", ""))
        if email_err:
            rejected_lead_ids.add(lead_id)
            rejects.append(_make_reject("leads.csv", lead_id, lead_id, email_err, row))
            continue

        created_iso = parse_iso_date(row.get("created_date", ""))
        if not created_iso:
            rejected_lead_ids.add(lead_id)
            rejects.append(_make_reject("leads.csv", lead_id, lead_id, "invalid_created_date", row))
            continue

        lead_status = normalize_lookup(row.get("lead_status", ""), norm_cfg["lead_statuses"])
        if not lead_status:
            rejected_lead_ids.add(lead_id)
            rejects.append(_make_reject("leads.csv", lead_id, lead_id, "invalid_lead_status", row))
            continue

        company_size, csize_ok = parse_positive_int(row.get("company_size", ""))
        if not csize_ok:
            rejected_lead_ids.add(lead_id)
            rejects.append(_make_reject("leads.csv", lead_id, lead_id, "invalid_company_size", row))
            continue

        raw_phone = row.get("phone", "").strip()
        clean_phone = normalize_phone(raw_phone)
        if raw_phone and clean_phone is None:
            nulled_phones += 1

        clean_rows.append(
            {
                "lead_id": lead_id,
                "first_name": row.get("first_name", "").strip().title(),
                "last_name": row.get("last_name", "").strip().title(),
                "email": email,
                "phone": clean_phone,
                "company": row.get("company", "").strip() or None,
                "company_size": company_size,
                "industry": row.get("industry", "").strip() or None,
                "country": normalize_country(row.get("country", ""), norm_cfg["countries"]),
                "source": row.get("source", "").strip() or None,
                "lead_status": lead_status,
                "created_date": created_iso,
                "owner": row.get("owner", "").strip() or None,
            }
        )

    logger.info(
        "CLEAN leads          input=%d clean=%d rejected=%d nulled_placeholder_phones=%d",
        len(df),
        len(clean_rows),
        len(rejected_lead_ids),
        nulled_phones,
    )
    return pd.DataFrame(clean_rows), raw_lead_ids, rejected_lead_ids


def _check_parent_lead(lead_id: str, raw_lead_ids: set[str], rejected_lead_ids: set[str]) -> str | None:
    if lead_id not in raw_lead_ids:
        return "orphan_lead_id"
    if lead_id in rejected_lead_ids:
        return "rejected_parent_lead"
    return None


def _clean_activities(
    df: pd.DataFrame,
    today_iso: str,
    config: RulesConfig,
    raw_lead_ids: set[str],
    rejected_lead_ids: set[str],
    rejects: list[dict[str, str]],
) -> tuple[pd.DataFrame, pd.DataFrame, int]:
    valid_types = set(config.scoring.weights.keys())
    clean_rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    merged_rows: list[dict[str, str]] = []
    rejected_count = 0

    for row in df.to_dict(orient="records"):
        act_id = row["activity_id"].strip()
        lead_id = row["lead_id"].strip()

        act_type = row.get("activity_type", "").strip().lower()
        if act_type not in valid_types:
            rejected_count += 1
            rejects.append(_make_reject("activities.csv", act_id, lead_id, "invalid_activity_type", row))
            continue

        act_date = parse_iso_date(row.get("activity_date", ""))
        if not act_date:
            rejected_count += 1
            rejects.append(_make_reject("activities.csv", act_id, lead_id, "invalid_activity_date", row))
            continue

        if act_date > today_iso:
            rejected_count += 1
            rejects.append(_make_reject("activities.csv", act_id, lead_id, "future_activity_date", row))
            continue

        parent_err = _check_parent_lead(lead_id, raw_lead_ids, rejected_lead_ids)
        if parent_err:
            rejected_count += 1
            rejects.append(_make_reject("activities.csv", act_id, lead_id, parent_err, row))
            continue

        if act_id in seen_ids:
            merged_rows.append(
                {
                    "entity_type": "activity",
                    "old_id": act_id,
                    "surviving_id": act_id,
                    "match_key": "activity_id",
                    "match_value": act_id,
                    "reason": "duplicate_activity_id",
                }
            )
            continue

        seen_ids.add(act_id)
        clean_rows.append(
            {
                "activity_id": act_id,
                "lead_id": lead_id,
                "activity_type": act_type,
                "activity_date": act_date,
            }
        )

    logger.info(
        "CLEAN activities     input=%d clean=%d merged=%d rejected=%d",
        len(df),
        len(clean_rows),
        len(merged_rows),
        rejected_count,
    )
    cols = ["entity_type", "old_id", "surviving_id", "match_key", "match_value", "reason"]
    return pd.DataFrame(clean_rows), pd.DataFrame(merged_rows, columns=cols), rejected_count


def _clean_opportunities(
    df: pd.DataFrame,
    config: RulesConfig,
    raw_lead_ids: set[str],
    rejected_lead_ids: set[str],
    rejects: list[dict[str, str]],
) -> tuple[pd.DataFrame, int]:
    stage_map = config.normalization["opp_stages"]
    clean_rows: list[dict[str, Any]] = []
    rejected_count = 0

    for row in df.to_dict(orient="records"):
        opp_id = row["opp_id"].strip()
        lead_id = row["lead_id"].strip()

        stage = normalize_lookup(row.get("stage", ""), stage_map)
        if not stage:
            rejected_count += 1
            rejects.append(_make_reject("opportunities.csv", opp_id, lead_id, "invalid_opp_stage", row))
            continue

        amount = parse_amount(row.get("amount", ""))
        if amount is None:
            rejected_count += 1
            rejects.append(_make_reject("opportunities.csv", opp_id, lead_id, "invalid_amount", row))
            continue

        close_date = parse_iso_date(row.get("close_date", ""))
        if not close_date:
            rejected_count += 1
            rejects.append(_make_reject("opportunities.csv", opp_id, lead_id, "invalid_close_date", row))
            continue

        parent_err = _check_parent_lead(lead_id, raw_lead_ids, rejected_lead_ids)
        if parent_err:
            rejected_count += 1
            rejects.append(_make_reject("opportunities.csv", opp_id, lead_id, parent_err, row))
            continue

        clean_rows.append(
            {
                "opp_id": opp_id,
                "lead_id": lead_id,
                "stage": stage,
                "amount": amount,
                "close_date": close_date,
            }
        )

    logger.info("CLEAN opportunities  input=%d clean=%d rejected=%d", len(df), len(clean_rows), rejected_count)
    return pd.DataFrame(clean_rows), rejected_count


def _clean_orders(
    df: pd.DataFrame,
    raw_lead_ids: set[str],
    rejected_lead_ids: set[str],
    rejects: list[dict[str, str]],
) -> tuple[pd.DataFrame, int]:
    clean_rows: list[dict[str, Any]] = []
    rejected_count = 0

    for row in df.to_dict(orient="records"):
        order_id = row["order_id"].strip()
        lead_id = row["lead_id"].strip()

        order_date = parse_iso_date(row.get("order_date", ""))
        if not order_date:
            rejected_count += 1
            rejects.append(_make_reject("orders.csv", order_id, lead_id, "invalid_order_date", row))
            continue

        contract_end = parse_iso_date(row.get("contract_end_date", ""))
        if not contract_end:
            rejected_count += 1
            rejects.append(_make_reject("orders.csv", order_id, lead_id, "invalid_contract_end_date", row))
            continue

        amount = parse_amount(row.get("amount", ""))
        if amount is None:
            rejected_count += 1
            rejects.append(_make_reject("orders.csv", order_id, lead_id, "invalid_amount", row))
            continue

        parent_err = _check_parent_lead(lead_id, raw_lead_ids, rejected_lead_ids)
        if parent_err:
            rejected_count += 1
            rejects.append(_make_reject("orders.csv", order_id, lead_id, parent_err, row))
            continue

        clean_rows.append(
            {
                "order_id": order_id,
                "lead_id": lead_id,
                "order_date": order_date,
                "amount": amount,
                "contract_end_date": contract_end,
            }
        )

    logger.info("CLEAN orders         input=%d clean=%d rejected=%d", len(df), len(clean_rows), rejected_count)
    return pd.DataFrame(clean_rows), rejected_count


def _clean_tickets(
    df: pd.DataFrame,
    config: RulesConfig,
    raw_lead_ids: set[str],
    rejected_lead_ids: set[str],
    rejects: list[dict[str, str]],
) -> tuple[pd.DataFrame, int]:
    norm_cfg = config.normalization
    clean_rows: list[dict[str, Any]] = []
    rejected_count = 0

    for row in df.to_dict(orient="records"):
        ticket_id = row["ticket_id"].strip()
        lead_id = row["lead_id"].strip()

        opened_date = parse_iso_date(row.get("opened_date", ""))
        if not opened_date:
            rejected_count += 1
            rejects.append(_make_reject("tickets.csv", ticket_id, lead_id, "invalid_opened_date", row))
            continue

        status = normalize_lookup(row.get("status", ""), norm_cfg["ticket_statuses"])
        if not status:
            rejected_count += 1
            rejects.append(_make_reject("tickets.csv", ticket_id, lead_id, "invalid_ticket_status", row))
            continue

        severity = normalize_lookup(row.get("severity", ""), norm_cfg["ticket_severities"])
        if not severity:
            rejected_count += 1
            rejects.append(_make_reject("tickets.csv", ticket_id, lead_id, "invalid_ticket_severity", row))
            continue

        parent_err = _check_parent_lead(lead_id, raw_lead_ids, rejected_lead_ids)
        if parent_err:
            rejected_count += 1
            rejects.append(_make_reject("tickets.csv", ticket_id, lead_id, parent_err, row))
            continue

        clean_rows.append(
            {
                "ticket_id": ticket_id,
                "lead_id": lead_id,
                "opened_date": opened_date,
                "status": status,
                "severity": severity,
            }
        )

    logger.info("CLEAN tickets        input=%d clean=%d rejected=%d", len(df), len(clean_rows), rejected_count)
    return pd.DataFrame(clean_rows), rejected_count


def clean_all_tables(raw_tables: dict[str, pd.DataFrame], today: date, config: RulesConfig) -> CleanResult:
    """Validate and normalize all five CRM tables, quarantining every unusable record."""
    today_iso = today.strftime("%Y-%m-%d")
    rejects: list[dict[str, str]] = []

    leads_clean, raw_lead_ids, rejected_lead_ids = _clean_leads(raw_tables["leads"], config, rejects)
    acts_clean, act_merges, acts_rej = _clean_activities(
        raw_tables["activities"], today_iso, config, raw_lead_ids, rejected_lead_ids, rejects
    )
    opps_clean, opps_rej = _clean_opportunities(
        raw_tables["opportunities"], config, raw_lead_ids, rejected_lead_ids, rejects
    )
    orders_clean, orders_rej = _clean_orders(
        raw_tables["orders"], raw_lead_ids, rejected_lead_ids, rejects
    )
    tickets_clean, tickets_rej = _clean_tickets(
        raw_tables["tickets"], config, raw_lead_ids, rejected_lead_ids, rejects
    )

    reconciliation = {
        "leads": {
            "input_rows": len(raw_tables["leads"]),
            "clean_rows": len(leads_clean),
            "merged_rows": 0,  # updated after dedupe stage
            "rejected_rows": len(rejected_lead_ids),
        },
        "activities": {
            "input_rows": len(raw_tables["activities"]),
            "clean_rows": len(acts_clean),
            "merged_rows": len(act_merges),
            "rejected_rows": acts_rej,
        },
        "opportunities": {
            "input_rows": len(raw_tables["opportunities"]),
            "clean_rows": len(opps_clean),
            "merged_rows": 0,
            "rejected_rows": opps_rej,
        },
        "orders": {
            "input_rows": len(raw_tables["orders"]),
            "clean_rows": len(orders_clean),
            "merged_rows": 0,
            "rejected_rows": orders_rej,
        },
        "tickets": {
            "input_rows": len(raw_tables["tickets"]),
            "clean_rows": len(tickets_clean),
            "merged_rows": 0,
            "rejected_rows": tickets_rej,
        },
    }

    reject_cols = ["source_file", "record_id", "lead_id", "reason", "raw_values"]
    return CleanResult(
        tables={
            "leads": leads_clean,
            "activities": acts_clean,
            "opportunities": opps_clean,
            "orders": orders_clean,
            "tickets": tickets_clean,
        },
        rejects=pd.DataFrame(rejects, columns=reject_cols),
        activity_merges=act_merges,
        reconciliation=reconciliation,
    )
