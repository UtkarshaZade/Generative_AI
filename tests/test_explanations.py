import json

from src.arbitration import ArbitrationResult
from src.explanations import explain_arbitration_result


def make_result(status, chosen, runner_up=None, rejected=None, rounds=1):
    return ArbitrationResult(
        vm_id="vm-123",
        status=status,
        chosen_plan=chosen,
        runner_up_plan=runner_up,
        rejected_proposals=rejected or [],
        rounds_used=rounds,
    )


def make_plan(
    actions=None,
    score=0.0,
    savings=0.0,
    confidence=0.9,
    risk_penalty=0.0,
    proposals=None,
):
    return {
        "actions": actions or [],
        "score": score,
        "compounded_monthly_savings": savings,
        "mean_confidence": confidence,
        "risk_penalty": risk_penalty,
        "proposals": proposals or [],
    }


def test_explains_accepted_decision_with_context():
    selected_proposal = {
        "action_type": "DOWNSIZE_SKU",
        "current_configuration": {"vCPU_bucket": "8", "RAM_bucket_GB": "32"},
        "proposed_configuration": {"vCPU_bucket": "4", "RAM_bucket_GB": "32"},
        "confidence": 0.9,
    }
    result = make_result(
        "accepted",
        make_plan(["DOWNSIZE_SKU"], 105.0, 140.16, 0.9, 0.0, [selected_proposal]),
    )

    explanation = explain_arbitration_result(result, {"vmcategory": "Unknown"})
    data = explanation["structured"]

    assert data["vm_id"] == "vm-123"
    assert data["selected_actions"] == ["DOWNSIZE_SKU"]
    assert data["current_configuration"] == {"vCPU_bucket": "8", "RAM_bucket_GB": "32"}
    assert data["proposed_configurations"][0]["configuration"]["vCPU_bucket"] == "4"
    assert data["estimated_monthly_savings"] == 140.16
    assert data["confidence"] == 0.9
    assert data["risk_penalty"] == 0.0
    assert data["arbitration_score"] == 105.0
    assert "survived hard-constraint validation" in data["validity_reason"]
    assert data["round_2_used"] is False
    assert "VM vm-123: accepted" in explanation["text"]


def test_explains_accepted_decision_after_round_two():
    result = make_result(
        "accepted",
        make_plan(["DOWNSIZE_SKU"], 80.0, 100.0),
        rounds=2,
    )

    data = explain_arbitration_result(result)["structured"]

    assert data["rounds_used"] == 2
    assert data["round_2_used"] is True


def test_explains_do_nothing_when_no_proposal_is_valid():
    result = make_result(
        "do_nothing",
        make_plan(),
        rejected=[{"action_type": "SWITCH_TO_SPOT", "rule": "RULE_INTERACTIVE_NO_SPOT"}],
    )

    explanation = explain_arbitration_result(result)

    assert explanation["structured"]["reason_code"] == "no_valid_proposal"
    assert "RULE_INTERACTIVE_NO_SPOT" in explanation["structured"]["reason"]
    assert "no action taken" in explanation["text"]


def test_explains_do_nothing_when_risk_adjusted_score_is_nonpositive():
    result = make_result(
        "do_nothing",
        make_plan(),
        runner_up=make_plan(["SWITCH_TO_RESERVED_1YR"], -10.32, 11.39, 0.85, 20.0),
    )

    data = explain_arbitration_result(result)["structured"]

    assert data["reason_code"] == "score_non_positive_after_risk_penalty"
    assert "at or below zero" in data["reason"]


def test_explains_escalation_with_competing_plans_and_margin():
    result = make_result(
        "escalate",
        make_plan(["SWITCH_TO_SPOT"], 90.43, 105.12, 0.9, 5.0),
        runner_up=make_plan(["DOWNSIZE_SKU", "SWITCH_TO_SPOT"], 89.61, 140.16, 0.9, 5.0),
        rounds=2,
    )

    explanation = explain_arbitration_result(result)
    data = explanation["structured"]

    assert data["human_review_required"] is True
    assert len(data["competing_plans"]) == 2
    assert data["score_difference"] == 0.82
    assert data["score_margin_pct"] == 0.91
    assert "Human review is required" in explanation["text"]


def test_optional_fields_have_deterministic_fallbacks_and_are_serializable():
    result = {
        "vm_id": "vm-minimal",
        "status": "accepted",
        "chosen_plan": {"actions": ["SCHEDULE_OFF_PEAK_PAUSE"]},
        "runner_up_plan": None,
        "rejected_proposals": [],
        "rounds_used": None,
    }

    first = explain_arbitration_result(result)
    second = explain_arbitration_result(result)

    assert first == second
    assert first["structured"]["current_configuration"] is None
    assert first["structured"]["risk_penalty"] is None
    assert first["structured"]["round_2_used"] is False
    json.dumps(first)


def test_unclassified_do_nothing_reports_other_reason():
    result = make_result(
        "do_nothing",
        make_plan(["DOWNSIZE_SKU"], score=None),
    )

    data = explain_arbitration_result(result)["structured"]

    assert data["reason_code"] == "other"
