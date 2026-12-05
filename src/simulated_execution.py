"""Deterministic simulation of recommendation execution and rollback."""

from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Union

from src.persistence import (
    get_recommendation,
    record_execution,
    record_rollback,
)


def _timestamp(value: Optional[str] = None) -> str:
    return value or datetime.now(timezone.utc).isoformat()


def execute_recommendation(
    recommendation: Mapping[str, Any],
    authorization_decision: Mapping[str, Any],
    db_path: Optional[Union[str, Path]] = None,
    simulated_at: Optional[str] = None,
) -> Dict[str, Any]:
    """Record a simulated execution decision; never contacts a cloud service."""
    recommendation_id = recommendation.get("recommendation_id")
    if not recommendation_id:
        raise ValueError("A persisted recommendation_id is required")
    stored = get_recommendation(str(recommendation_id), db_path=db_path)
    if stored is None:
        raise ValueError(f"Recommendation not found: {recommendation_id}")
    recommendation = stored

    existing_status = recommendation.get("execution_status", "not_started")
    if existing_status in {"executed", "rolled_back", "not_executed"}:
        return _execution_result(recommendation)

    decision_status = str(recommendation.get("decision_status", "unknown")).lower()
    required = bool(recommendation.get("authorization_required", False))
    authorization_status = str(
        recommendation.get("authorization_status", "not_required")
    ).lower()

    if decision_status == "do_nothing":
        execution_status = "not_executed"
        message = "No execution performed because the arbitration decision was do_nothing."
    elif authorization_status == "rejected":
        execution_status = "not_executed"
        message = "No execution performed because the recommendation was rejected."
    elif decision_status == "escalate":
        execution_status = "pending_approval"
        message = (
            "Human approval was recorded, but the arbitration escalation remains unresolved; "
            "no simulated execution was performed."
        )
    elif required:
        if authorization_status != "approved":
            execution_status = "pending_approval"
            message = "Simulated execution is pending human approval."
        else:
            execution_status = "executed"
            message = "Recommendation simulated as executed after approval; no cloud operation was performed."
    elif decision_status == "accepted":
        execution_status = "executed"
        message = "Recommendation simulated as executed; no cloud operation was performed."
    else:
        execution_status = "not_executed"
        message = f"No execution performed for unsupported decision status '{decision_status}'."

    result = {
        "recommendation_id": str(recommendation_id),
        "vm_id": recommendation.get("vm_id"),
        "previous_configuration": recommendation.get("current_configuration"),
        "target_configuration": recommendation.get("proposed_configuration"),
        "execution_status": execution_status,
        "simulated_timestamp": _timestamp(simulated_at),
        "execution_message": message,
        "rollback_available": execution_status == "executed",
    }
    if not record_execution(str(recommendation_id), result, db_path=db_path):
        raise RuntimeError(f"Failed to persist execution for recommendation {recommendation_id}")
    return result


def _execution_result(recommendation: Mapping[str, Any]) -> Dict[str, Any]:
    execution_status = recommendation.get("execution_status", "not_started")
    return {
        "recommendation_id": recommendation["recommendation_id"],
        "vm_id": recommendation.get("vm_id"),
        "previous_configuration": recommendation.get("execution_previous_configuration"),
        "target_configuration": recommendation.get("applied_configuration"),
        "execution_status": execution_status,
        "simulated_timestamp": recommendation.get("execution_timestamp"),
        "execution_message": recommendation.get("execution_message"),
        "rollback_available": execution_status == "executed",
    }


def rollback_recommendation(
    recommendation: Mapping[str, Any],
    reason: str,
    db_path: Optional[Union[str, Path]] = None,
    rolled_back_at: Optional[str] = None,
) -> Dict[str, Any]:
    """Restore the recorded prior configuration in simulation, idempotently."""
    recommendation_id = recommendation.get("recommendation_id")
    if not recommendation_id:
        raise ValueError("A persisted recommendation_id is required")
    stored = get_recommendation(str(recommendation_id), db_path=db_path)
    if stored is None:
        raise ValueError(f"Recommendation not found: {recommendation_id}")

    if stored.get("rollback_status") == "rolled_back":
        return {
            "recommendation_id": str(recommendation_id),
            "rollback_status": "rolled_back",
            "restored_configuration": stored.get("rollback_restored_configuration"),
            "rollback_timestamp": stored.get("rollback_timestamp"),
            "rollback_reason": stored.get("rollback_reason"),
            "idempotent_replay": True,
        }
    if stored.get("execution_status") != "executed":
        raise ValueError("Only an executed simulated recommendation can be rolled back")

    rollback = {
        "recommendation_id": str(recommendation_id),
        "rollback_status": "rolled_back",
        "restored_configuration": stored.get("execution_previous_configuration"),
        "rollback_timestamp": _timestamp(rolled_back_at),
        "rollback_reason": reason,
        "idempotent_replay": False,
    }
    if not record_rollback(str(recommendation_id), rollback, db_path=db_path):
        raise RuntimeError(f"Failed to persist rollback for recommendation {recommendation_id}")
    return rollback
