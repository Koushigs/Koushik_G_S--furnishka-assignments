"""Extract stage: load raw CRM CSV extracts as text without silent type coercion."""

from __future__ import annotations

import logging
from pathlib import Path

import pandas as pd

logger = logging.getLogger(__name__)

RAW_FILES: dict[str, str] = {
    "leads": "leads.csv",
    "activities": "activities.csv",
    "opportunities": "opportunities.csv",
    "orders": "orders.csv",
    "tickets": "tickets.csv",
}


def extract_raw_tables(raw_dir: Path | str) -> dict[str, pd.DataFrame]:
    """Read all five raw CSV extracts as strings and log input row counts."""
    raw_path = Path(raw_dir)
    tables: dict[str, pd.DataFrame] = {}

    for table_name, filename in RAW_FILES.items():
        file_path = raw_path / filename
        if not file_path.exists():
            raise FileNotFoundError(f"Required raw extract not found: {file_path}")

        df = pd.read_csv(file_path, dtype=str, keep_default_na=False, encoding="utf-8")
        tables[table_name] = df
        logger.info("EXTRACT %-14s rows=%d source=%s", table_name, len(df), file_path.name)

    return tables
