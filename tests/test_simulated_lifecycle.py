import pytest

from src.monitoring import monitor_recommendation
from src.persistence import (
    get_recommendation,
    save_recommendation,
    update_authorization,
)
from src.simulated_execution import execute_recommendation, rollback_recommendation


def save_record(
    tmp_path,
    *,
    status="accepted",
    required=False,
    authorization_status="not_required",
    actions=None,
    savings=80.0,
):
    explanation = {
        "structured": {
            "vm_id": "vm-sim",
            "status": status,
            "selected_actions": actions or ["DOWNSIZE_SKU"],
            "current_configuration": {"vCPU_bucket": "8", "RAM_bucket_GB": "32"},
            "proposed_configurations": [
                {"action": "DOWNSIZE_SKU", "configuration": {"vCPU_bucket": "4", "RAM_bucket_GB": "32"}}
            ],
            "estimated_monthly_savings": savings,
            "confidence": 0.9,
            "risk_penalty": 0.0,
            "arbitration_score": 72.0,
            "rounds_used": 1,
        },
        "text": "Simulated lifecycle test recommendation.",
    }
    authorization = {
        "authorization_required": required,
        "authorization_status": authorization_status,
        "reasons": ["test_reason"] if required else [],
    }
    recommendation_id = save_recommendation(
        explanation,
        authorization,
        db_path=tmp_path / "app.db",
    )
    return get_recommendation(recommendation_id, db_path=tmp_path / "app.db")


def test_do_nothing_does_not_execute(tmp_path):
    recommendation = save_record(
        tmp_path, status="do_nothing", actions=[], savings=0.0
    )

    result = execute_recommendation(
        recommendation,
        {"authorization_required": False, "authorization_status": "not_required"},
        db_path=tmp_path / "app.db",
        simulated_at="2026-01-01T00:00:00+00:00",
    )

    assert result["execution_status"] == "not_executed"
    assert result["rollback_available"] is False
    assert get_recommendation(recommendation["recommendation_id"], tmp_path / "app.db")[
        "execution_status"
    ] == "not_executed"


def test_escalated_recommendation_waits_for_approval(tmp_path):
    recommendation = save_record(
        tmp_path, status="escalate", required=True, authorization_status="pending"
    )

    result = execute_recommendation(
        recommendation,
        {"authorization_required": True, "authorization_status": "pending"},
        db_path=tmp_path / "app.db",
        simulated_at="2026-01-01T00:00:00+00:00",
    )

    assert result["execution_status"] == "pending_approval"
    assert result["rollback_available"] is False


def test_approval_required_executes_after_approval(tmp_path):
    recommendation = save_record(
        tmp_path, required=True, authorization_status="pending"
    )
    assert update_authorization(
        recommendation["recommendation_id"], "approved", db_path=tmp_path / "app.db"
    )
    persisted = get_recommendation(recommendation["recommendation_id"], tmp_path / "app.db")

    result = execute_recommendation(
        persisted,
        {
            "authorization_required": persisted["authorization_required"],
            "authorization_status": persisted["authorization_status"],
        },
        db_path=tmp_path / "app.db",
        simulated_at="2026-01-01T00:00:00+00:00",
    )

    assert result["execution_status"] == "executed"
    assert result["previous_configuration"]["vCPU_bucket"] == "8"
    assert result["target_configuration"][0]["configuration"]["vCPU_bucket"] == "4"


def test_recommendation_not_requiring_approval_executes(tmp_path):
    recommendation = save_record(tmp_path)

    result = execute_recommendation(
        recommendation,
        {"authorization_required": False, "authorization_status": "not_required"},
        db_path=tmp_path / "app.db",
        simulated_at="2026-01-01T00:00:00+00:00",
    )

    assert result["execution_status"] == "executed"


def test_execution_is_deterministic_and_idempotent(tmp_path):
    recommendation = save_record(tmp_path)
    db_path = tmp_path / "app.db"
    auth = {"authorization_required": False, "authorization_status": "not_required"}

    first = execute_recommendation(
        recommendation, auth, db_path=db_path, simulated_at="2026-01-01T00:00:00+00:00"
    )
    second = execute_recommendation(
        recommendation, auth, db_path=db_path, simulated_at="2027-01-01T00:00:00+00:00"
    )

    assert first == second
    assert "no cloud operation was performed" in first["execution_message"]


@pytest.mark.parametrize(
    ("factor", "expected_actual", "expected_variance", "expected_status"),
    [
        (0.9, 72.0, -8.0, "below_estimate"),
        (1.1, 88.0, 8.0, "above_estimate"),
    ],
)
def test_monitoring_compares_estimated_and_simulated_actual(
    tmp_path, factor, expected_actual, expected_variance, expected_status
):
    recommendation = save_record(tmp_path, savings=80.0)
    db_path = tmp_path / "app.db"
    execute_recommendation(
        recommendation,
        {"authorization_required": False, "authorization_status": "not_required"},
        db_path=db_path,
        simulated_at="2026-01-01T00:00:00+00:00",
    )

    result = monitor_recommendation(
        recommendation,
        db_path=db_path,
        simulated_actual_factor=factor,
        simulated_at="2026-02-01T00:00:00+00:00",
    )
    stored = get_recommendation(recommendation["recommendation_id"], db_path)

    assert result["estimated_savings"] == 80.0
    assert result["simulated_actual_savings"] == expected_actual
    assert result["variance_amount"] == expected_variance
    assert result["variance_percentage"] == expected_variance / 80.0 * 100.0
    assert result["monitoring_status"] == expected_status
    assert stored["simulated_actual_savings"] == expected_actual
    assert stored["monitoring_status"] == expected_status


def test_rollback_restores_previous_configuration_and_is_idempotent(tmp_path):
    recommendation = save_record(tmp_path)
    db_path = tmp_path / "app.db"
    executed = execute_recommendation(
        recommendation,
        {"authorization_required": False, "authorization_status": "not_required"},
        db_path=db_path,
        simulated_at="2026-01-01T00:00:00+00:00",
    )
    assert executed["execution_status"] == "executed"

    first = rollback_recommendation(
        recommendation,
        reason="Operator requested rollback",
        db_path=db_path,
        rolled_back_at="2026-01-02T00:00:00+00:00",
    )
    second = rollback_recommendation(
        recommendation,
        reason="Different retry reason",
        db_path=db_path,
        rolled_back_at="2027-01-02T00:00:00+00:00",
    )
    stored = get_recommendation(recommendation["recommendation_id"], db_path)

    assert first["restored_configuration"] == recommendation["current_configuration"]
    assert first["rollback_status"] == "rolled_back"
    assert second["idempotent_replay"] is True
    assert second["rollback_timestamp"] == first["rollback_timestamp"]
    assert second["rollback_reason"] == "Operator requested rollback"
    assert stored["execution_status"] == "rolled_back"
    assert stored["rollback_status"] == "rolled_back"
    assert stored["rollback_restored_configuration"] == recommendation["current_configuration"]


def test_rollback_rejects_recommendation_that_was_not_executed(tmp_path):
    recommendation = save_record(tmp_path, required=True)

    with pytest.raises(ValueError, match="Only an executed"):
        rollback_recommendation(recommendation, "not yet executed", db_path=tmp_path / "app.db")


def test_monitoring_rejects_nonexecuted_recommendation(tmp_path):
    recommendation = save_record(tmp_path)

    with pytest.raises(ValueError, match="only for an executed"):
        monitor_recommendation(recommendation, db_path=tmp_path / "app.db")
