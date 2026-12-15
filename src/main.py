"""CLI entrypoint for the CRM Lifecycle ETL pipeline."""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import date, datetime
from pathlib import Path

from src.clean import clean_all_tables
from src.dedupe import dedupe_and_remap
from src.extract import extract_raw_tables
from src.load import load_outputs
from src.route import route_all_leads
from src.rules_config import DEFAULT_CONFIG_PATH, load_rules_config
from src.score import score_leads

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def configure_logging() -> None:
    """Configure structured console logging."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        force=True,
    )


def verify_reconciliation(reconciliation: dict[str, dict[str, int]]) -> None:
    """Assert input_rows == clean_rows + merged_rows + rejected_rows for every source file."""
    for table_name, counts in reconciliation.items():
        lhs = counts["input_rows"]
        rhs = counts["clean_rows"] + counts["merged_rows"] + counts["rejected_rows"]
        if lhs != rhs:
            raise ValueError(
                f"Reconciliation mismatch for {table_name}: input={lhs} != "
                f"clean({counts['clean_rows']}) + merged({counts['merged_rows']}) + "
                f"rejected({counts['rejected_rows']}) = {rhs}"
            )


def run_pipeline(
    today: date,
    raw_dir: Path | str | None = None,
    output_dir: Path | str | None = None,
    config_path: Path | str | None = None,
) -> dict[str, object]:
    """Execute extract -> clean -> dedupe -> score -> route -> load end-to-end."""
    logger = logging.getLogger(__name__)
    raw_path = Path(raw_dir) if raw_dir else PROJECT_ROOT / "data" / "raw"
    out_path = Path(output_dir) if output_dir else PROJECT_ROOT / "output"
    cfg_path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH

    config = load_rules_config(cfg_path)
    logger.info("START pipeline today=%s rule_version=%s", today.isoformat(), config.rule_version)

    # 1. Extract
    raw_tables = extract_raw_tables(raw_path)

    # 2. Clean & Quarantine
    clean_res = clean_all_tables(raw_tables, today=today, config=config)

    # 3. Deduplicate leads & remap child foreign keys
    dedupe_res = dedupe_and_remap(clean_res.tables, activity_merges=clean_res.activity_merges)

    reconciliation = {k: dict(v) for k, v in clean_res.reconciliation.items()}
    reconciliation["leads"]["clean_rows"] = len(dedupe_res.tables["leads"])
    reconciliation["leads"]["merged_rows"] = dedupe_res.merged_leads_count

    verify_reconciliation(reconciliation)
    for name, counts in reconciliation.items():
        logger.info(
            "RECONCILE %-14s input=%d clean=%d merged=%d rejected=%d",
            name,
            counts["input_rows"],
            counts["clean_rows"],
            counts["merged_rows"],
            counts["rejected_rows"],
        )

    # 4. Score leads
    scores_df = score_leads(dedupe_res.tables["leads"], dedupe_res.tables["activities"], today=today, config=config)

    # 5. Route every clean lead once
    routing_df = route_all_leads(dedupe_res.tables, scores_df, today=today, config=config)
    if len(routing_df) != len(dedupe_res.tables["leads"]):
        raise ValueError(
            f"Routing invariant violated: routed={len(routing_df)} != clean_leads={len(dedupe_res.tables['leads'])}"
        )

    # 6. Load warehouse & write queues/rejects
    team_counts = load_outputs(
        tables=dedupe_res.tables,
        scores_df=scores_df,
        routing_df=routing_df,
        dedupe_map_df=dedupe_res.dedupe_map,
        rejects_df=clean_res.rejects,
        reconciliation=reconciliation,
        today=today,
        config=config,
        output_dir=out_path,
    )

    logger.info("DONE pipeline today=%s clean_leads=%d", today.isoformat(), len(dedupe_res.tables["leads"]))
    return {
        "reconciliation": reconciliation,
        "team_counts": team_counts,
        "routing_df": routing_df,
        "scores_df": scores_df,
        "rejects_df": clean_res.rejects,
        "dedupe_map_df": dedupe_res.dedupe_map,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run Furnishka CRM Lifecycle ETL pipeline.")
    parser.add_argument(
        "--today",
        required=True,
        help="Logical run date in YYYY-MM-DD format (e.g. 2026-11-16). Never uses system clock.",
    )
    parser.add_argument("--raw-dir", default=None, help="Path to raw CSV directory.")
    parser.add_argument("--output-dir", default=None, help="Path to output directory.")
    parser.add_argument("--config", default=None, help="Path to rules JSON configuration.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    configure_logging()
    logger = logging.getLogger(__name__)
    try:
        args = parse_args(argv)
        today_date = datetime.strptime(args.today, "%Y-%m-%d").date()
        run_pipeline(
            today=today_date,
            raw_dir=args.raw_dir,
            output_dir=args.output_dir,
            config_path=args.config,
        )
        return 0
    except Exception as exc:  # pragma: no cover - CLI error boundary
        logger.exception("Pipeline failed: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
