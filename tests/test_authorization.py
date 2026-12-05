import pytest

from src.arbitration import ArbitrationResult
from src.authorization import evaluate_authorization


def arbitration_result(status="accepted", actions=None, savings=0.0):
    return ArbitrationResult(
        vm_id="vm-auth",
        status=status,
        chosen_plan={
            "actions": actions or [],
            "compounded_monthly_savings": savings,
            "proposals": [],
        },
        runner_up_plan=None,
        rejected_proposals=[],
        rounds_used=1,
    )


@pytest.mark.parametrize("savings", [100.0, 125.25])
def test_savings_at_or_above_threshold_requires_approval(savings):
    decision = evaluate_authorization(arbitration_result(savings=savings))

    assert decision["authorization_required"] is True
    assert decision["reasons"] == ["estimated_monthly_savings_at_or_above_threshold"]
    assert decision["threshold_amount"] == 100.0
    assert decision["estimated_monthly_savings"] == savings
    assert decision["status"] == "accepted"
    assert decision["authorization_status"] == "pending"


def test_reserved_action_requires_approval():
    decision = evaluate_authorization(
        arbitration_result(actions=["SWITCH_TO_RESERVED_1YR"], savings=10.0)
    )

    assert decision["authorization_required"] is True
    assert "one_year_reserved_action" in decision["reasons"]


def test_interactive_pricing_action_requires_approval():
    decision = evaluate_authorization(
        arbitration_result(actions=["SWITCH_TO_SPOT"], savings=10.0),
        vm_context={"vmcategory": "Interactive"},
    )

    assert decision["authorization_required"] is True
    assert "interactive_pricing_action" in decision["reasons"]


def test_escalated_result_requires_approval():
    decision = evaluate_authorization(
        arbitration_result(status="escalate", savings=0.0)
    )

    assert decision["authorization_required"] is True
    assert decision["reasons"] == ["arbitration_escalated"]


def test_accepted_action_below_threshold_needs_no_approval():
    decision = evaluate_authorization(
        arbitration_result(actions=["DOWNSIZE_SKU"], savings=99.99)
    )

    assert decision["authorization_required"] is False
    assert decision["reasons"] == []
    assert decision["authorization_status"] == "not_required"


def test_do_nothing_does_not_require_approval():
    decision = evaluate_authorization(
        arbitration_result(status="do_nothing", savings=0.0)
    )

    assert decision["authorization_required"] is False
    assert decision["status"] == "do_nothing"


def test_explanation_data_can_supply_authorization_fields():
    decision = evaluate_authorization(
        {},
        explanation={
            "structured": {
                "status": "accepted",
                "selected_actions": ["SWITCH_TO_RESERVED_1YR"],
                "estimated_monthly_savings": 15.0,
            }
        },
    )

    assert decision["authorization_required"] is True
    assert decision["estimated_monthly_savings"] == 15.0
