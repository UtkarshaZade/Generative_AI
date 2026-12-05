"""Deterministic human-approval requirements for VM recommendations."""

from collections.abc import Mapping, Sequence
from typing import Any, Dict, Optional


APPROVAL_THRESHOLD_AMOUNT = 100.0
RESERVED_ACTION = "SWITCH_TO_RESERVED_1YR"
PRICING_ACTIONS = {"SWITCH_TO_RESERVED_1YR", "SWITCH_TO_SPOT"}


def _get(value: Any, key: str, default: Any = None) -> Any:
    if isinstance(value, Mapping):
        return value.get(key, default)
    return getattr(value, key, default)


def _actions(result: Any, explanation: Optional[Mapping[str, Any]]) -> list:
    if explanation is not None:
        structured = explanation.get("structured", explanation)
        explained_actions = structured.get("selected_actions")
        if explained_actions is not None:
            return list(explained_actions)
    plan = _get(result, "chosen_plan", {}) or {}
    actions = _get(plan, "actions", [])
    return list(actions) if isinstance(actions, Sequence) and not isinstance(actions, str) else []


def evaluate_authorization(
    result: Any,
    vm_context: Optional[Mapping[str, Any]] = None,
    explanation: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Determine whether human approval is required for an arbitration result."""
    context = vm_context or {}
    structured_explanation = (
        explanation.get("structured", explanation) if explanation is not None else {}
    )
    status = str(
        structured_explanation.get("status", _get(result, "status", "unknown"))
    ).lower()
    chosen_plan = _get(result, "chosen_plan", {}) or {}
    savings = structured_explanation.get("estimated_monthly_savings")
    if savings is None:
        savings = _get(chosen_plan, "compounded_monthly_savings", 0.0)
    savings = float(savings or 0.0)
    actions = _actions(result, explanation)
    category = str(context.get("vmcategory", "")).strip().lower()

    reasons = []
    if savings >= APPROVAL_THRESHOLD_AMOUNT:
        reasons.append("estimated_monthly_savings_at_or_above_threshold")
    if RESERVED_ACTION in actions:
        reasons.append("one_year_reserved_action")
    if category == "interactive" and any(action in PRICING_ACTIONS for action in actions):
        reasons.append("interactive_pricing_action")
    if status == "escalate":
        reasons.append("arbitration_escalated")

    required = bool(reasons)
    return {
        "authorization_required": required,
        "reasons": reasons,
        "threshold_amount": APPROVAL_THRESHOLD_AMOUNT,
        "estimated_monthly_savings": savings,
        "status": status,
        "authorization_status": "pending" if required else "not_required",
    }


authorize_recommendation = evaluate_authorization
