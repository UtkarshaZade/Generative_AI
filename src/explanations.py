"""Deterministic, structured explanations for arbitration recommendations."""

import json
from collections.abc import Mapping, Sequence
from typing import Any, Dict, Optional, Union

from src.arbitration.engine import ArbitrationResult


ResultInput = Union[ArbitrationResult, Mapping[str, Any]]


def _get(value: Any, key: str, default: Any = None) -> Any:
    if isinstance(value, Mapping):
        return value.get(key, default)
    return getattr(value, key, default)


def _plan_actions(plan: Any) -> list:
    actions = _get(plan, "actions", [])
    return list(actions) if isinstance(actions, Sequence) and not isinstance(actions, str) else []


def _plan_summary(plan: Any) -> Dict[str, Any]:
    proposals = _get(plan, "proposals", []) or []
    return {
        "actions": _plan_actions(plan),
        "score": _get(plan, "score"),
        "estimated_monthly_savings": _get(plan, "compounded_monthly_savings"),
        "risk_penalty": _get(plan, "risk_penalty"),
        "confidence": _get(plan, "mean_confidence"),
        "proposed_configurations": [
            {
                "action": _get(proposal, "action_type"),
                "configuration": _get(proposal, "proposed_configuration", {}) or {},
            }
            for proposal in proposals
        ],
    }


def _format_configuration(configuration: Any) -> str:
    if configuration is None:
        return "not provided"
    return json.dumps(configuration, sort_keys=True, default=str)


def explain_arbitration_result(
    result: ResultInput,
    vm_context: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Return a JSON-serializable explanation and its deterministic text rendering.

    ``vm_context`` may provide ``current_configuration`` and ``vmcategory`` when
    these are not present in the result's selected proposals.
    """
    context = vm_context or {}
    status = str(_get(result, "status", "unknown")).lower()
    vm_id = _get(result, "vm_id", context.get("vm_id"))
    chosen_plan = _get(result, "chosen_plan", {}) or {}
    runner_up_plan = _get(result, "runner_up_plan")
    rejected_proposals = _get(result, "rejected_proposals", []) or []
    rounds_used = _get(result, "rounds_used")
    proposals = _get(chosen_plan, "proposals", []) or []

    current_configuration = context.get("current_configuration")
    if current_configuration is None and proposals:
        current_configuration = _get(proposals[0], "current_configuration")

    proposed_configurations = [
        {
            "action": _get(proposal, "action_type"),
            "configuration": _get(proposal, "proposed_configuration", {}) or {},
        }
        for proposal in proposals
    ]
    actions = _plan_actions(chosen_plan)
    score = _get(chosen_plan, "score")
    risk_penalty = _get(chosen_plan, "risk_penalty")
    confidence = _get(chosen_plan, "mean_confidence")
    if confidence is None and proposals:
        confidences = [_get(proposal, "confidence") for proposal in proposals]
        confidences = [float(value) for value in confidences if value is not None]
        if confidences:
            confidence = round(sum(confidences) / len(confidences), 3)

    data: Dict[str, Any] = {
        "vm_id": vm_id,
        "status": status,
        "selected_actions": actions,
        "current_configuration": current_configuration,
        "proposed_configurations": proposed_configurations,
        "estimated_monthly_savings": _get(chosen_plan, "compounded_monthly_savings"),
        "confidence": confidence,
        "risk_penalty": risk_penalty,
        "arbitration_score": score,
        "validity_reason": None,
        "reason_code": None,
        "reason": None,
        "rounds_used": rounds_used,
        "round_2_used": bool(rounds_used is not None and rounds_used > 1),
        "competing_plans": [],
        "score_difference": None,
        "score_margin_pct": None,
        "human_review_required": status == "escalate",
    }

    if status == "accepted":
        data["validity_reason"] = (
            "The selected proposal set survived hard-constraint validation "
            "and mutual-exclusivity filtering."
        )
        lead = f"VM {vm_id}: accepted action(s) {', '.join(actions) or 'unspecified'}."
        detail = (
            f"Estimated monthly savings: {data['estimated_monthly_savings']}; "
            f"confidence: {confidence}; risk penalty: {risk_penalty}; "
            f"arbitration score: {score}. "
            f"Round 2 used: {'yes' if data['round_2_used'] else 'no'}."
        )
        text = (
            f"{lead} Current configuration: {_format_configuration(current_configuration)}. "
            f"Proposed configuration(s): {_format_configuration(proposed_configurations)}. "
            f"{detail} {data['validity_reason']}"
        )
    elif status == "do_nothing":
        explicit_reason = _get(result, "decision_reason") or context.get("decision_reason")
        candidate_plans = [chosen_plan, runner_up_plan]
        has_nonpositive_action_plan = any(
            _plan_actions(plan)
            and _get(plan, "score") is not None
            and float(_get(plan, "score")) <= 0.0
            for plan in candidate_plans if plan is not None
        )
        if explicit_reason:
            reason_code = str(explicit_reason)
            reason = str(explicit_reason)
        elif has_nonpositive_action_plan:
            reason_code = "score_non_positive_after_risk_penalty"
            reason = "Valid candidate action plans had scores at or below zero after risk penalties."
        elif not any(_plan_actions(plan) for plan in candidate_plans if plan is not None):
            reason_code = "no_valid_proposal"
            if rejected_proposals:
                rules = sorted({
                    str(_get(rejection, "rule"))
                    for rejection in rejected_proposals
                    if _get(rejection, "rule")
                })
                reason = "No proposal survived validation."
                if rules:
                    reason += " Rejection rules: " + "; ".join(rules)
            else:
                reason = "No valid proposal was available for arbitration."
        else:
            reason_code = "other"
            reason = "The result does not include enough detail to classify the no-action decision."
        data["reason_code"] = reason_code
        data["reason"] = reason
        text = f"VM {vm_id}: no action taken. Reason: {reason}"
    elif status == "escalate":
        plans = [chosen_plan]
        if runner_up_plan is not None:
            plans.append(runner_up_plan)
        data["competing_plans"] = [_plan_summary(plan) for plan in plans]
        if len(plans) >= 2:
            top_score = _get(plans[0], "score")
            next_score = _get(plans[1], "score")
            if top_score is not None and next_score is not None:
                data["score_difference"] = round(float(top_score) - float(next_score), 2)
                if float(top_score) != 0.0:
                    data["score_margin_pct"] = round(
                        abs(float(top_score) - float(next_score)) / abs(float(top_score)) * 100.0,
                        2,
                    )
        competition = "; ".join(
            f"actions {', '.join(plan['actions']) or 'no action'} (score {plan['score']})"
            for plan in data["competing_plans"]
        )
        text = (
            f"VM {vm_id}: decision escalated for human review because competing plans "
            f"have close arbitration scores. {competition}. "
            f"Score difference: {data['score_difference']}; "
            f"relative margin: {data['score_margin_pct']}%. Human review is required."
        )
    else:
        data["reason_code"] = "unknown_status"
        data["reason"] = f"Unsupported arbitration status: {status}."
        text = f"VM {vm_id}: {data['reason']}"

    return {"structured": data, "text": text}
