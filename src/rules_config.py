"""Typed configuration loader for lifecycle scoring and routing rules."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "rules.json"


@dataclass(frozen=True)
class DecayBucket:
    """Recency decay bracket for lead scoring."""

    max_age_days: int
    multiplier: float


@dataclass(frozen=True)
class ScoringConfig:
    """Activity weights, decay brackets, and score ceiling."""

    weights: dict[str, float]
    decay_buckets: tuple[DecayBucket, ...]
    max_score: float


@dataclass(frozen=True)
class ThresholdsConfig:
    """Business thresholds governing lifecycle stages and routing."""

    mql_score: float
    sql_score: float
    sql_high_priority_score: float
    renewal_window_days: int
    renewal_urgent_days: int
    onboarding_days: int
    dormant_days: int
    enterprise_company_size: int
    enterprise_opp_amount: float
    high_ltv_threshold: float


@dataclass(frozen=True)
class RulesConfig:
    """Full versioned rule configuration loaded from config/rules.json."""

    rule_version: str
    effective_date: str
    allowed_teams: tuple[str, ...]
    priority_ranks: dict[str, int]
    scoring: ScoringConfig
    thresholds: ThresholdsConfig
    normalization: dict[str, Any]


def load_rules_config(path: Path | str | None = None) -> RulesConfig:
    """Load and validate lifecycle rules from JSON configuration."""
    config_path = Path(path) if path is not None else DEFAULT_CONFIG_PATH
    with config_path.open("r", encoding="utf-8") as fh:
        raw = json.load(fh)

    scoring_raw = raw["scoring"]
    buckets = tuple(
        DecayBucket(max_age_days=int(b["max_age_days"]), multiplier=float(b["multiplier"]))
        for b in sorted(scoring_raw["decay_buckets"], key=lambda item: int(item["max_age_days"]))
    )
    scoring = ScoringConfig(
        weights={k: float(v) for k, v in scoring_raw["weights"].items()},
        decay_buckets=buckets,
        max_score=float(scoring_raw["max_score"]),
    )

    t_raw = raw["thresholds"]
    thresholds = ThresholdsConfig(
        mql_score=float(t_raw["mql_score"]),
        sql_score=float(t_raw["sql_score"]),
        sql_high_priority_score=float(t_raw["sql_high_priority_score"]),
        renewal_window_days=int(t_raw["renewal_window_days"]),
        renewal_urgent_days=int(t_raw["renewal_urgent_days"]),
        onboarding_days=int(t_raw["onboarding_days"]),
        dormant_days=int(t_raw["dormant_days"]),
        enterprise_company_size=int(t_raw["enterprise_company_size"]),
        enterprise_opp_amount=float(t_raw["enterprise_opp_amount"]),
        high_ltv_threshold=float(t_raw["high_ltv_threshold"]),
    )

    return RulesConfig(
        rule_version=str(raw["rule_version"]),
        effective_date=str(raw["effective_date"]),
        allowed_teams=tuple(raw["allowed_teams"]),
        priority_ranks={k: int(v) for k, v in raw["priority_ranks"].items()},
        scoring=scoring,
        thresholds=thresholds,
        normalization=raw["normalization"],
    )
