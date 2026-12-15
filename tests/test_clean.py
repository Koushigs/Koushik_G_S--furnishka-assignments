"""Tests for field-level cleaning, validation, and quarantine logic."""

from datetime import date

import pandas as pd

from src.clean import (
    clean_all_tables,
    normalize_country,
    normalize_email,
    normalize_phone,
    parse_amount,
    parse_iso_date,
)
from src.rules_config import load_rules_config


def test_email_cleaning_and_validation() -> None:
    assert normalize_email("  USER@Example.COM ") == ("user@example.com", None)
    assert normalize_email("") == (None, "missing_email")
    assert normalize_email("john.doe@@mail.com") == (None, "invalid_email")
    assert normalize_email("no-at-sign.com") == (None, "invalid_email")
    assert normalize_email("a@b") == (None, "invalid_email")
    assert normalize_email("x y@z.com") == (None, "invalid_email")


def test_phone_normalization_and_placeholders() -> None:
    assert normalize_phone("(885) 555-6147") == "+18855556147"
    assert normalize_phone("+91 9877834855") == "+919877834855"
    assert normalize_phone("12345") is None
    assert normalize_phone("   ") is None


def test_mixed_date_parsing_to_iso() -> None:
    assert parse_iso_date("2026-10-30") == "2026-10-30"
    assert parse_iso_date("27/10/2026") == "2026-10-27"
    assert parse_iso_date("15-Mar-2025") == "2025-03-15"
    assert parse_iso_date("not-a-date") is None


def test_amount_parsing() -> None:
    assert parse_amount("$60,000") == 60000.0
    assert parse_amount("24000") == 24000.0
    assert parse_amount("-100") is None
    assert parse_amount("abc") is None


def test_country_normalization() -> None:
    cfg = load_rules_config()
    cmap = cfg.normalization["countries"]
    assert normalize_country("US", cmap) == "United States"
    assert normalize_country("USA", cmap) == "United States"
    assert normalize_country("United States", cmap) == "United States"
    assert normalize_country("uk", cmap) == "United Kingdom"
    assert normalize_country("india", cmap) == "India"
    assert normalize_country("IN", cmap) == "India"
    assert normalize_country("", cmap) is None


def test_future_activity_and_orphans_quarantined() -> None:
    cfg = load_rules_config()
    raw = {
        "leads": pd.DataFrame(
            [
                {
                    "lead_id": "L0001",
                    "first_name": "Ada",
                    "last_name": "Lovelace",
                    "email": "ada@example.com",
                    "phone": "12345",
                    "company": "Analytical Co",
                    "company_size": "50",
                    "industry": "Software",
                    "country": "UK",
                    "source": "Website",
                    "lead_status": "new",
                    "created_date": "01/11/2026",
                    "owner": "",
                }
            ]
        ),
        "activities": pd.DataFrame(
            [
                {"activity_id": "A1", "lead_id": "L0001", "activity_type": "web_visit", "activity_date": "2026-11-10"},
                {"activity_id": "A2", "lead_id": "L0001", "activity_type": "demo_request", "activity_date": "2026-12-01"},
                {"activity_id": "A3", "lead_id": "L9999", "activity_type": "web_visit", "activity_date": "2026-11-10"},
            ]
        ),
        "opportunities": pd.DataFrame(columns=["opp_id", "lead_id", "stage", "amount", "close_date"]),
        "orders": pd.DataFrame(columns=["order_id", "lead_id", "order_date", "amount", "contract_end_date"]),
        "tickets": pd.DataFrame(columns=["ticket_id", "lead_id", "opened_date", "status", "severity"]),
    }
    res = clean_all_tables(raw, today=date(2026, 11, 16), config=cfg)
    assert len(res.tables["leads"]) == 1
    assert res.tables["leads"].iloc[0]["phone"] is None
    assert len(res.tables["activities"]) == 1
    assert set(res.rejects["reason"]) == {"future_activity_date", "orphan_lead_id"}
