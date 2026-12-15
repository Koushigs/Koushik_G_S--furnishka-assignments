"""Load stage: idempotent SQLite warehouse load, per-team work queues, and rejects CSV."""

from __future__ import annotations

import logging
import re
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd

from src.rules_config import RulesConfig

logger = logging.getLogger(__name__)

QUEUE_COLUMNS = [
    "lead_id",
    "first_name",
    "last_name",
    "email",
    "phone",
    "company",
    "company_size",
    "country",
    "source",
    "owner",
    "stage",
    "team",
    "priority",
    "lead_score",
    "total_ltv",
    "open_opp_amount",
    "latest_contract_end_date",
    "routing_reason",
    "rule_version",
]


def team_to_filename(team: str) -> str:
    """Convert canonical team name to deterministic snake_case CSV filename."""
    slug = re.sub(r"[^a-z0-9]+", "_", team.lower()).strip("_")
    return f"{slug}.csv"


def _init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS leads (
            lead_id TEXT PRIMARY KEY,
            first_name TEXT,
            last_name TEXT,
            email TEXT NOT NULL UNIQUE,
            phone TEXT,
            company TEXT,
            company_size INTEGER,
            industry TEXT,
            country TEXT,
            source TEXT,
            lead_status TEXT NOT NULL,
            created_date TEXT NOT NULL,
            owner TEXT
        );

        CREATE TABLE IF NOT EXISTS activities (
            activity_id TEXT PRIMARY KEY,
            lead_id TEXT NOT NULL,
            activity_type TEXT NOT NULL,
            activity_date TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS opportunities (
            opp_id TEXT PRIMARY KEY,
            lead_id TEXT NOT NULL,
            stage TEXT NOT NULL,
            amount REAL NOT NULL,
            close_date TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS orders (
            order_id TEXT PRIMARY KEY,
            lead_id TEXT NOT NULL,
            order_date TEXT NOT NULL,
            amount REAL NOT NULL,
            contract_end_date TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS tickets (
            ticket_id TEXT PRIMARY KEY,
            lead_id TEXT NOT NULL,
            opened_date TEXT NOT NULL,
            status TEXT NOT NULL,
            severity TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS lead_scores (
            lead_id TEXT PRIMARY KEY,
            raw_score REAL NOT NULL,
            decayed_score REAL NOT NULL,
            activity_count INTEGER NOT NULL,
            last_activity_date TEXT,
            days_since_last_touch INTEGER NOT NULL,
            rule_version TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS lead_routing (
            lead_id TEXT PRIMARY KEY,
            stage TEXT NOT NULL,
            team TEXT NOT NULL,
            priority TEXT NOT NULL,
            priority_rank INTEGER NOT NULL,
            lead_score REAL NOT NULL,
            has_order INTEGER NOT NULL,
            total_ltv REAL NOT NULL,
            open_opp_amount REAL NOT NULL,
            latest_order_date TEXT,
            latest_contract_end_date TEXT,
            routing_reason TEXT NOT NULL,
            rule_version TEXT NOT NULL,
            run_date TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS dedupe_map (
            entity_type TEXT NOT NULL,
            old_id TEXT NOT NULL,
            surviving_id TEXT NOT NULL,
            match_key TEXT NOT NULL,
            match_value TEXT NOT NULL,
            reason TEXT NOT NULL,
            PRIMARY KEY (entity_type, old_id, surviving_id)
        );

        CREATE TABLE IF NOT EXISTS rejects (
            source_file TEXT NOT NULL,
            record_id TEXT NOT NULL,
            lead_id TEXT,
            reason TEXT NOT NULL,
            raw_values TEXT NOT NULL,
            PRIMARY KEY (source_file, record_id, reason)
        );

        CREATE TABLE IF NOT EXISTS pipeline_run_log (
            run_date TEXT NOT NULL,
            table_name TEXT NOT NULL,
            input_rows INTEGER NOT NULL,
            clean_rows INTEGER NOT NULL,
            merged_rows INTEGER NOT NULL,
            rejected_rows INTEGER NOT NULL,
            rule_version TEXT NOT NULL,
            status TEXT NOT NULL,
            executed_at TEXT NOT NULL,
            PRIMARY KEY (run_date, table_name)
        );

        CREATE TABLE IF NOT EXISTS daily_stage_snapshots (
            run_date TEXT NOT NULL,
            lead_id TEXT NOT NULL,
            stage TEXT NOT NULL,
            team TEXT NOT NULL,
            priority TEXT NOT NULL,
            decayed_score REAL NOT NULL,
            rule_version TEXT NOT NULL,
            PRIMARY KEY (run_date, lead_id)
        );
        """
    )


def _replace_table(conn: sqlite3.Connection, table_name: str, df: pd.DataFrame) -> None:
    conn.execute(f"DELETE FROM {table_name}")
    if not df.empty:
        df.to_sql(table_name, conn, if_exists="append", index=False)


def load_outputs(
    tables: dict[str, pd.DataFrame],
    scores_df: pd.DataFrame,
    routing_df: pd.DataFrame,
    dedupe_map_df: pd.DataFrame,
    rejects_df: pd.DataFrame,
    reconciliation: dict[str, dict[str, int]],
    today: date,
    config: RulesConfig,
    output_dir: Path | str,
) -> dict[str, int]:
    """Load warehouse SQLite DB idempotently and write per-team queue CSVs and rejects CSV."""
    out_path = Path(output_dir)
    queues_dir = out_path / "queues"
    rejects_dir = out_path / "rejects"
    queues_dir.mkdir(parents=True, exist_ok=True)
    rejects_dir.mkdir(parents=True, exist_ok=True)

    db_path = out_path / "warehouse.db"
    run_date_str = today.strftime("%Y-%m-%d")
    executed_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    run_log_rows = [
        {
            "run_date": run_date_str,
            "table_name": table_name,
            "input_rows": counts["input_rows"],
            "clean_rows": counts["clean_rows"],
            "merged_rows": counts["merged_rows"],
            "rejected_rows": counts["rejected_rows"],
            "rule_version": config.rule_version,
            "status": "SUCCESS",
            "executed_at": executed_at,
        }
        for table_name, counts in reconciliation.items()
    ]
    run_log_df = pd.DataFrame(run_log_rows)

    snapshots_df = routing_df[
        ["run_date", "lead_id", "stage", "team", "priority", "lead_score", "rule_version"]
    ].rename(columns={"lead_score": "decayed_score"})

    with sqlite3.connect(db_path) as conn:
        _init_schema(conn)
        with conn:
            for name in ("leads", "activities", "opportunities", "orders", "tickets"):
                _replace_table(conn, name, tables[name])
            _replace_table(conn, "lead_scores", scores_df)
            _replace_table(conn, "lead_routing", routing_df)
            _replace_table(conn, "dedupe_map", dedupe_map_df)
            _replace_table(conn, "rejects", rejects_df)

            conn.execute("DELETE FROM pipeline_run_log WHERE run_date = ?", (run_date_str,))
            if not run_log_df.empty:
                run_log_df.to_sql("pipeline_run_log", conn, if_exists="append", index=False)

            conn.execute("DELETE FROM daily_stage_snapshots WHERE run_date = ?", (run_date_str,))
            if not snapshots_df.empty:
                snapshots_df.to_sql("daily_stage_snapshots", conn, if_exists="append", index=False)

    logger.info("LOAD warehouse=%s leads=%d rejects=%d", db_path, len(tables["leads"]), len(rejects_df))

    # Write rejects.csv
    rejects_path = rejects_dir / "rejects.csv"
    rejects_df.to_csv(rejects_path, index=False, encoding="utf-8")
    logger.info("LOAD rejects_csv=%s rows=%d", rejects_path, len(rejects_df))

    # Build combined queue dataframe and write one CSV per allowed team (even if empty)
    if not tables["leads"].empty and not routing_df.empty:
        merged_queues = tables["leads"].merge(routing_df, on="lead_id", how="inner")
    else:
        merged_queues = pd.DataFrame(columns=QUEUE_COLUMNS + ["priority_rank"])

    team_counts: dict[str, int] = {}
    for team in config.allowed_teams:
        team_df = merged_queues[merged_queues["team"] == team].copy()
        if not team_df.empty:
            team_df = team_df.sort_values(
                by=["priority_rank", "lead_score", "lead_id"],
                ascending=[True, False, True],
            )
            team_df = team_df[QUEUE_COLUMNS]
        else:
            team_df = pd.DataFrame(columns=QUEUE_COLUMNS)

        q_path = queues_dir / team_to_filename(team)
        team_df.to_csv(q_path, index=False, encoding="utf-8")
        team_counts[team] = len(team_df)
        logger.info("LOAD queue %-30s rows=%d file=%s", team, len(team_df), q_path.name)

    return team_counts
