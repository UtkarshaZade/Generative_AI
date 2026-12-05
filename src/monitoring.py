"""Deterministic monitoring for simulated recommendation outcomes."""

import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Union

from src.persistence import get_recommendation, record_monitoring


DEFAULT_SIMULATED_ACTUAL_FACTOR = 0.9


def monitor_recommendation(
    recommendation: Mapping[str, Any],
    db_path: Optional[Union[str, Path]] = None,
    simulated_actual_factor: float = DEFAULT_SIMULATED_ACTUAL_FACTOR,
    simulated_at: Optional[str] = None,
) -> Dict[str, Any]:
    """Calculate and persist simulated actual savings for an executed action.

    By default, simulated actual savings are 90% of estimated savings. Supplying
    another non-negative factor allows deterministic above-estimate scenarios.
    """
    recommendation_id = recommendation.get("recommendation_id")
    if not recommendation_id:
        raise ValueError("A persisted recommendation_id is required")
    if not math.isfinite(simulated_actual_factor) or simulated_actual_factor < 0.0:
        raise ValueError("simulated_actual_factor must be a finite non-negative number")
    stored = get_recommendation(str(recommendation_id), db_path=db_path)
    if stored is None:
        raise ValueError(f"Recommendation not found: {recommendation_id}")
    if stored.get("execution_status") != "executed":
        raise ValueError("Monitoring is available only for an executed, non-rolled-back recommendation")

    estimated = float(stored.get("estimated_monthly_savings") or 0.0)
    simulated_actual = round(estimated * simulated_actual_factor, 2)
    variance = round(simulated_actual - estimated, 2)
    variance_percentage = (
        round(variance / abs(estimated) * 100.0, 2)
        if estimated != 0.0
        else None
    )
    if variance > 0.0:
        status = "above_estimate"
    elif variance < 0.0:
        status = "below_estimate"
    else:
        status = "matches_estimate"

    result: Dict[str, Any] = {
        "recommendation_id": str(recommendation_id),
        "estimated_savings": estimated,
        "simulated_actual_savings": simulated_actual,
        "variance_amount": variance,
        "variance_percentage": variance_percentage,
        "monitoring_status": status,
        "simulated_timestamp": simulated_at or datetime.now(timezone.utc).isoformat(),
    }
    if not record_monitoring(str(recommendation_id), result, db_path=db_path):
        raise RuntimeError(f"Failed to persist monitoring for recommendation {recommendation_id}")
    return result
