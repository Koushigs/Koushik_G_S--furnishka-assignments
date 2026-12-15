"""Deduplication stage: merge duplicate leads on normalized email and remap child records."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import pandas as pd

logger = logging.getLogger(__name__)

BACKFILL_FIELDS = ("phone", "company", "company_size", "industry", "country", "source", "owner")


@dataclass
class DedupeResult:
    """Deduplicated tables and id mapping."""

    tables: dict[str, pd.DataFrame]
    dedupe_map: pd.DataFrame
    merged_leads_count: int


def dedupe_and_remap(
    clean_tables: dict[str, pd.DataFrame],
    activity_merges: pd.DataFrame | None = None,
) -> DedupeResult:
    """Deduplicate leads by email (oldest created_date survives) and remap child lead_ids."""
    leads_df = clean_tables["leads"].copy()
    if leads_df.empty:
        cols = ["entity_type", "old_id", "surviving_id", "match_key", "match_value", "reason"]
        empty_map = activity_merges.copy() if activity_merges is not None else pd.DataFrame(columns=cols)
        return DedupeResult(tables=dict(clean_tables), dedupe_map=empty_map, merged_leads_count=0)

    # Sort deterministically so earliest created_date (then lowest lead_id) is survivor
    leads_sorted = leads_df.sort_values(by=["created_date", "lead_id"], ascending=[True, True])

    survivors: list[dict[str, Any]] = []
    old_to_surviving: dict[str, str] = {}
    map_rows: list[dict[str, str]] = []

    for email, group in leads_sorted.groupby("email", sort=False):
        records = group.to_dict(orient="records")
        survivor = dict(records[0])
        surviving_id = survivor["lead_id"]
        old_to_surviving[surviving_id] = surviving_id

        for dup in records[1:]:
            dup_id = dup["lead_id"]
            old_to_surviving[dup_id] = surviving_id
            # Backfill blank non-key attributes on survivor from duplicate
            for field in BACKFILL_FIELDS:
                if (survivor.get(field) is None or pd.isna(survivor.get(field))) and (
                    dup.get(field) is not None and not pd.isna(dup.get(field))
                ):
                    survivor[field] = dup[field]

            map_rows.append(
                {
                    "entity_type": "lead",
                    "old_id": dup_id,
                    "surviving_id": surviving_id,
                    "match_key": "email",
                    "match_value": str(email),
                    "reason": "duplicate_normalized_email_keep_earliest",
                }
            )

        survivors.append(survivor)

    surviving_leads_df = pd.DataFrame(survivors).sort_values("lead_id").reset_index(drop=True)

    remapped_tables: dict[str, pd.DataFrame] = {"leads": surviving_leads_df}
    for child_name in ("activities", "opportunities", "orders", "tickets"):
        child_df = clean_tables[child_name].copy()
        if not child_df.empty:
            before = child_df["lead_id"].copy()
            child_df["lead_id"] = child_df["lead_id"].map(lambda lid: old_to_surviving.get(lid, lid))
            remapped_count = int((before != child_df["lead_id"]).sum())
        else:
            remapped_count = 0
        remapped_tables[child_name] = child_df
        logger.info("DEDUPE remap %-14s rows=%d remapped_lead_ids=%d", child_name, len(child_df), remapped_count)

    cols = ["entity_type", "old_id", "surviving_id", "match_key", "match_value", "reason"]
    lead_map_df = pd.DataFrame(map_rows, columns=cols)
    if activity_merges is not None and not activity_merges.empty:
        dedupe_map_df = pd.concat([lead_map_df, activity_merges], ignore_index=True)
    else:
        dedupe_map_df = lead_map_df

    logger.info(
        "DEDUPE leads         before=%d surviving=%d merged=%d",
        len(leads_df),
        len(surviving_leads_df),
        len(map_rows),
    )
    return DedupeResult(
        tables=remapped_tables,
        dedupe_map=dedupe_map_df,
        merged_leads_count=len(map_rows),
    )
