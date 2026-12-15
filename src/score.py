"""Lead scoring stage: compute intent-weighted, recency-decayed, capped lead scores."""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any

import pandas as pd

from src.rules_config import RulesConfig

logger = logging.getLogger(__name__)


def _parse_date(iso_str: str) -> date:
    return datetime.strptime(iso_str, "%Y-%m-%d").date()


def decay_multiplier(age_days: int, config: RulesConfig) -> float:
    """Return configured recency multiplier for an activity's age in days."""
    clamped_age = max(0, age_days)
    for bucket in config.scoring.decay_buckets:
        if clamped_age <= bucket.max_age_days:
            return bucket.multiplier
    return config.scoring.decay_buckets[-1].multiplier


def compute_lead_score(
    activities: list[dict[str, Any]],
    created_date: date,
    today: date,
    config: RulesConfig,
) -> dict[str, Any]:
    """Compute raw and recency-decayed capped score for a single lead."""
    raw_score = 0.0
    decayed_raw = 0.0
    last_act_date: date | None = None

    for act in activities:
        act_type = act["activity_type"]
        act_date = act["activity_date"]
        if isinstance(act_date, str):
            act_date = _parse_date(act_date)

        weight = config.scoring.weights.get(act_type, 0.0)
        age_days = max(0, (today - act_date).days)
        mult = decay_multiplier(age_days, config)

        raw_score += weight
        decayed_raw += weight * mult
        if last_act_date is None or act_date > last_act_date:
            last_act_date = act_date

    decayed_score = min(config.scoring.max_score, round(decayed_raw, 1))
    anchor_date = last_act_date if last_act_date is not None else created_date
    days_since_last_touch = max(0, (today - anchor_date).days)

    return {
        "raw_score": round(raw_score, 1),
        "decayed_score": decayed_score,
        "activity_count": len(activities),
        "last_activity_date": last_act_date.strftime("%Y-%m-%d") if last_act_date else None,
        "days_since_last_touch": days_since_last_touch,
    }


def score_leads(
    leads_df: pd.DataFrame,
    activities_df: pd.DataFrame,
    today: date,
    config: RulesConfig,
) -> pd.DataFrame:
    """Score every surviving clean lead from its clean, remapped activities."""
    acts_by_lead: dict[str, list[dict[str, Any]]] = {}
    if not activities_df.empty:
        for row in activities_df.to_dict(orient="records"):
            acts_by_lead.setdefault(row["lead_id"], []).append(row)

    score_rows: list[dict[str, Any]] = []
    for lead in leads_df.to_dict(orient="records"):
        lid = lead["lead_id"]
        created_dt = _parse_date(lead["created_date"])
        metrics = compute_lead_score(acts_by_lead.get(lid, []), created_dt, today, config)
        score_rows.append(
            {
                "lead_id": lid,
                **metrics,
                "rule_version": config.rule_version,
            }
        )

    scores_df = pd.DataFrame(score_rows)
    if not scores_df.empty:
        logger.info(
            "SCORE leads=%d avg_decayed=%.1f max_decayed=%.1f",
            len(scores_df),
            float(scores_df["decayed_score"].mean()),
            float(scores_df["decayed_score"].max()),
        )
    else:
        logger.info("SCORE leads=0")
    return scores_df
