"""Tests for routing precedence, team guarantees, idempotent loading, and empty queues."""

import sqlite3
from datetime import date
from pathlib import Path

import pandas as pd

from src.main import run_pipeline
from src.route import route
from src.rules_config import load_rules_config

TODAY = date(2026, 11, 16)


def test_open_high_ticket_beats_renewal_window() -> None:
    cfg = load_rules_config()
    ctx = {
        "has_order": True,
        "total_ltv": 60000.0,
        "latest_order_date": "2025-12-01",
        "latest_contract_end_date": "2026-12-01",  # 15d left -> renewal window
        "open_high_tickets": [{"ticket_id": "T10", "status": "Open", "severity": "High"}],
    }
    stage, team, priority, reason = route(ctx, TODAY, cfg)
    assert stage == "Service / At-Risk"
    assert team == "Service"
    assert priority == "High"
    assert "overrides Renewal Window" in reason


def test_renewal_window_beats_sales_and_active_customer() -> None:
    cfg = load_rules_config()
    ctx = {
        "has_order": True,
        "total_ltv": 25000.0,
        "latest_order_date": "2025-12-01",
        "latest_contract_end_date": "2026-12-05",  # 19d left
        "open_opportunities": [{"opp_id": "P9", "stage": "Negotiation", "amount": 80000.0}],
        "open_high_tickets": [],
    }
    stage, team, priority, _ = route(ctx, TODAY, cfg)
    assert stage == "Renewal Window"
    assert team == "Renewals"
    assert priority == "High"


def test_score_above_sql_threshold_routes_to_inside_sales() -> None:
    cfg = load_rules_config()
    ctx = {
        "has_order": False,
        "lead_status": "Working",
        "company_size": 120,
        "decayed_score": 68.0,
        "days_since_last_touch": 4,
    }
    stage, team, priority, _ = route(ctx, TODAY, cfg)
    assert stage == "SQL"
    assert team == "Inside Sales"
    assert priority == "Medium"


def test_large_deal_or_enterprise_size_routes_to_enterprise_sales() -> None:
    cfg = load_rules_config()
    ctx_large_opp = {
        "has_order": False,
        "lead_status": "Qualified",
        "company_size": 40,
        "decayed_score": 70.0,
        "days_since_last_touch": 2,
        "open_opportunities": [{"opp_id": "P1", "stage": "Proposal", "amount": 65000.0}],
    }
    stage, team, priority, _ = route(ctx_large_opp, TODAY, cfg)
    assert stage == "Opportunity"
    assert team == "Enterprise Sales"
    assert priority == "High"

    ctx_ent_sql = {
        "has_order": False,
        "lead_status": "Qualified",
        "company_size": 1200,
        "decayed_score": 65.0,
        "days_since_last_touch": 3,
    }
    stage2, team2, priority2, _ = route(ctx_ent_sql, TODAY, cfg)
    assert stage2 == "SQL"
    assert team2 == "Enterprise Sales"
    assert priority2 == "High"


def test_expired_customer_routes_to_winback() -> None:
    cfg = load_rules_config()
    ctx = {
        "has_order": True,
        "total_ltv": 120000.0,
        "latest_order_date": "2025-04-01",
        "latest_contract_end_date": "2026-04-01",
        "open_high_tickets": [],
    }
    stage, team, priority, _ = route(ctx, TODAY, cfg)
    assert stage == "Lost / Lapsed"
    assert team == "Win-back"
    assert priority == "Medium"


def test_onboarding_mql_and_dormant_routing() -> None:
    cfg = load_rules_config()
    onboard = route(
        {
            "has_order": True,
            "total_ltv": 24000.0,
            "latest_order_date": "2026-11-01",
            "latest_contract_end_date": "2027-11-01",
        },
        TODAY,
        cfg,
    )
    assert onboard[:2] == ("New Customer / Onboarding", "Customer Success (Onboarding)")

    mql = route({"has_order": False, "lead_status": "New", "decayed_score": 38.0, "days_since_last_touch": 5}, TODAY, cfg)
    assert mql[:2] == ("MQL", "Marketing Nurture")

    dormant = route({"has_order": False, "lead_status": "New", "decayed_score": 2.0, "days_since_last_touch": 140}, TODAY, cfg)
    assert dormant[:2] == ("Dormant", "Reactivation")


def test_full_pipeline_idempotency_and_all_team_queues(tmp_path: Path) -> None:
    out_dir = tmp_path / "output"
    res1 = run_pipeline(today=TODAY, output_dir=out_dir)
    res2 = run_pipeline(today=TODAY, output_dir=out_dir)

    assert res1["reconciliation"] == res2["reconciliation"]
    assert res1["team_counts"] == res2["team_counts"]

    # Every clean lead has exactly one stage and one allowed team
    cfg = load_rules_config()
    routing_df = res2["routing_df"]
    assert len(routing_df) == 240
    assert routing_df["lead_id"].is_unique
    assert set(routing_df["team"]).issubset(set(cfg.allowed_teams))
    assert (routing_df["routing_reason"].str.len() > 0).all()

    # All 9 queue CSVs exist
    queue_files = list((out_dir / "queues").glob("*.csv"))
    assert len(queue_files) == len(cfg.allowed_teams)

    # SQLite row counts didn't double on rerun
    with sqlite3.connect(out_dir / "warehouse.db") as conn:
        assert conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0] == 240
        assert conn.execute("SELECT COUNT(*) FROM lead_routing").fetchone()[0] == 240
        assert conn.execute("SELECT COUNT(*) FROM pipeline_run_log").fetchone()[0] == 5
        assert conn.execute("SELECT COUNT(*) FROM daily_stage_snapshots").fetchone()[0] == 240


def test_empty_team_queue_file_still_created(tmp_path: Path) -> None:
    raw_dir = tmp_path / "raw"
    out_dir = tmp_path / "out"
    raw_dir.mkdir()

    pd.DataFrame(
        [
            {
                "lead_id": "L1",
                "first_name": "A",
                "last_name": "B",
                "email": "a@example.com",
                "phone": "",
                "company": "Co",
                "company_size": "20",
                "industry": "Retail",
                "country": "US",
                "source": "Website",
                "lead_status": "New",
                "created_date": "2026-11-10",
                "owner": "",
            }
        ]
    ).to_csv(raw_dir / "leads.csv", index=False)
    pd.DataFrame(columns=["activity_id", "lead_id", "activity_type", "activity_date"]).to_csv(
        raw_dir / "activities.csv", index=False
    )
    pd.DataFrame(columns=["opp_id", "lead_id", "stage", "amount", "close_date"]).to_csv(
        raw_dir / "opportunities.csv", index=False
    )
    pd.DataFrame(columns=["order_id", "lead_id", "order_date", "amount", "contract_end_date"]).to_csv(
        raw_dir / "orders.csv", index=False
    )
    pd.DataFrame(columns=["ticket_id", "lead_id", "opened_date", "status", "severity"]).to_csv(
        raw_dir / "tickets.csv", index=False
    )

    res = run_pipeline(today=TODAY, raw_dir=raw_dir, output_dir=out_dir)
    assert res["team_counts"]["Marketing Nurture"] == 1
    assert res["team_counts"]["Service"] == 0
    assert (out_dir / "queues" / "service.csv").exists()
    assert len(list((out_dir / "queues").glob("*.csv"))) == 9
