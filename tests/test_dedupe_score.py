"""Tests for deduplication, child foreign-key remapping, and lead scoring."""

from datetime import date

import pandas as pd

from src.dedupe import dedupe_and_remap
from src.rules_config import load_rules_config
from src.score import compute_lead_score


def test_dedupe_survivor_backfill_and_child_remapping() -> None:
    tables = {
        "leads": pd.DataFrame(
            [
                {
                    "lead_id": "L0010",
                    "first_name": "Sam",
                    "last_name": "Lee",
                    "email": "sam@example.com",
                    "phone": None,
                    "company": "Acme",
                    "company_size": 100,
                    "industry": "Software",
                    "country": "United States",
                    "source": "Website",
                    "lead_status": "Working",
                    "created_date": "2026-06-01",
                    "owner": None,
                },
                {
                    "lead_id": "L9001",
                    "first_name": "Sam",
                    "last_name": "Lee",
                    "email": "sam@example.com",
                    "phone": "+14155551234",
                    "company": "Acme",
                    "company_size": 100,
                    "industry": "Software",
                    "country": "United States",
                    "source": "Website",
                    "lead_status": "Working",
                    "created_date": "2026-11-12",
                    "owner": "m.chen",
                },
            ]
        ),
        "activities": pd.DataFrame(
            [
                {"activity_id": "A1", "lead_id": "L9001", "activity_type": "web_visit", "activity_date": "2026-11-12"}
            ]
        ),
        "opportunities": pd.DataFrame(
            [
                {"opp_id": "P1", "lead_id": "L9001", "stage": "Proposal", "amount": 20000.0, "close_date": "2026-12-15"}
            ]
        ),
        "orders": pd.DataFrame(
            [
                {
                    "order_id": "O1",
                    "lead_id": "L9001",
                    "order_date": "2026-11-01",
                    "amount": 20000.0,
                    "contract_end_date": "2027-11-01",
                }
            ]
        ),
        "tickets": pd.DataFrame(
            [
                {"ticket_id": "T1", "lead_id": "L9001", "opened_date": "2026-11-10", "status": "Open", "severity": "High"}
            ]
        ),
    }

    res = dedupe_and_remap(tables)
    assert len(res.tables["leads"]) == 1
    survivor = res.tables["leads"].iloc[0]
    assert survivor["lead_id"] == "L0010"
    assert survivor["phone"] == "+14155551234"
    assert survivor["owner"] == "m.chen"

    assert res.tables["activities"].iloc[0]["lead_id"] == "L0010"
    assert res.tables["opportunities"].iloc[0]["lead_id"] == "L0010"
    assert res.tables["orders"].iloc[0]["lead_id"] == "L0010"
    assert res.tables["tickets"].iloc[0]["lead_id"] == "L0010"
    assert len(res.dedupe_map) == 1
    assert res.dedupe_map.iloc[0]["old_id"] == "L9001"
    assert res.dedupe_map.iloc[0]["surviving_id"] == "L0010"


def test_scoring_recency_decay_and_cap() -> None:
    cfg = load_rules_config()
    today = date(2026, 11, 16)
    acts = [
        {"activity_type": "demo_request", "activity_date": "2026-11-10"},  # 6d -> 30 * 1.0 = 30
        {"activity_type": "meeting", "activity_date": "2026-10-01"},       # 46d -> 25 * 0.75 = 18.75
        {"activity_type": "call", "activity_date": "2026-07-01"},          # 138d -> 15 * 0.50 = 7.5
        {"activity_type": "meeting", "activity_date": "2026-01-01"},       # 319d -> 25 * 0.25 = 6.25
    ]
    res = compute_lead_score(acts, created_date=date(2025, 12, 1), today=today, config=cfg)
    assert res["raw_score"] == 95.0
    assert res["decayed_score"] == 62.5
    assert res["days_since_last_touch"] == 6

    # Cap at 100
    many_demos = [{"activity_type": "demo_request", "activity_date": "2026-11-15"} for _ in range(5)]
    capped = compute_lead_score(many_demos, created_date=date(2026, 11, 1), today=today, config=cfg)
    assert capped["decayed_score"] == 100.0
