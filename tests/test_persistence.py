import json
import sqlite3

from src.arbitration import ArbitrationResult
from src.persistence import (
    get_recommendation,
    initialize_db,
    list_recommendations,
    save_recommendation,
    update_authorization,
)
from src.recommendations import process_arbitration_result


def sample_explanation():
    return {
        "structured": {
            "vm_id": "vm-db",
            "status": "accepted",
            "selected_actions": ["DOWNSIZE_SKU", "SWITCH_TO_RESERVED_1YR"],
            "current_configuration": {"vCPU_bucket": "8", "RAM_bucket_GB": "32"},
            "proposed_configurations": [
                {"action": "DOWNSIZE_SKU", "configuration": {"vCPU_bucket": "4"}},
                {"action": "SWITCH_TO_RESERVED_1YR", "configuration": {"term": "1yr"}},
            ],
            "estimated_monthly_savings": 140.16,
            "confidence": 0.91,
            "risk_penalty": 20.0,
            "arbitration_score": 107.55,
            "rounds_used": 2,
            "competing_plans": [],
        },
        "text": "Accepted plan for vm-db.",
    }


def sample_authorization():
    return {
        "authorization_required": True,
        "authorization_status": "pending",
        "reasons": ["estimated_monthly_savings_at_or_above_threshold", "one_year_reserved_action"],
        "threshold_amount": 100.0,
        "estimated_monthly_savings": 140.16,
        "status": "accepted",
    }


def test_initialize_db_creates_recommendation_schema(tmp_path):
    database = tmp_path / "data" / "app.db"

    initialize_db(database)

    with sqlite3.connect(database) as connection:
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(recommendations)")
        }
    assert {
        "recommendation_id", "vm_id", "decision_status", "chosen_actions",
        "estimated_monthly_savings", "explanation_text", "explanation_structured",
        "authorization_required", "authorization_status", "authorization_reasons",
        "created_at", "updated_at",
    }.issubset(columns)


def test_save_and_retrieve_recommendation_serializes_nested_json(tmp_path):
    database = tmp_path / "app.db"
    recommendation_id = save_recommendation(
        sample_explanation(),
        sample_authorization(),
        db_path=database,
        recommendation_id="recommendation-1",
    )

    record = get_recommendation(recommendation_id, db_path=database)

    assert record["vm_id"] == "vm-db"
    assert record["decision_status"] == "accepted"
    assert record["chosen_actions"] == ["DOWNSIZE_SKU", "SWITCH_TO_RESERVED_1YR"]
    assert record["current_configuration"]["vCPU_bucket"] == "8"
    assert record["proposed_configuration"][1]["configuration"]["term"] == "1yr"
    assert record["estimated_monthly_savings"] == 140.16
    assert record["confidence"] == 0.91
    assert record["risk_penalty"] == 20.0
    assert record["arbitration_score"] == 107.55
    assert record["rounds_used"] == 2
    assert record["explanation_text"] == "Accepted plan for vm-db."
    assert record["explanation_structured"]["competing_plans"] == []
    assert record["authorization_required"] is True
    assert record["authorization_reasons"][1] == "one_year_reserved_action"
    assert json.loads(json.dumps(record["explanation_structured"]))["vm_id"] == "vm-db"
    assert record["created_at"] and record["updated_at"]
    assert list_recommendations(db_path=database, vm_id="vm-db")[0]["recommendation_id"] == recommendation_id


def test_update_authorization_status_and_reasons(tmp_path):
    database = tmp_path / "app.db"
    recommendation_id = save_recommendation(
        sample_explanation(), sample_authorization(), db_path=database
    )

    assert update_authorization(
        recommendation_id,
        "approved",
        db_path=database,
        reasons=["approved_by_operator"],
    )
    record = get_recommendation(recommendation_id, db_path=database)

    assert record["authorization_status"] == "approved"
    assert record["authorization_required"] is True
    assert record["authorization_reasons"] == ["approved_by_operator"]
    assert record["updated_at"] >= record["created_at"]
    assert not update_authorization("missing", "approved", db_path=database)


def test_save_rejects_unknown_authorization_status(tmp_path):
    authorization = sample_authorization()
    authorization["authorization_status"] = "maybe"

    try:
        save_recommendation(sample_explanation(), authorization, db_path=tmp_path / "app.db")
    except ValueError as error:
        assert "Unsupported authorization status" in str(error)
    else:
        raise AssertionError("Expected invalid authorization status to fail")


def test_arbitration_explanation_authorization_persistence_integration(tmp_path):
    result = ArbitrationResult(
        vm_id="vm-pipeline",
        status="accepted",
        chosen_plan={
            "actions": ["DOWNSIZE_SKU"],
            "proposals": [{
                "action_type": "DOWNSIZE_SKU",
                "current_configuration": {"vCPU_bucket": "8"},
                "proposed_configuration": {"vCPU_bucket": "4"},
                "confidence": 0.9,
            }],
            "compounded_monthly_savings": 125.0,
            "mean_confidence": 0.9,
            "risk_penalty": 0.0,
            "score": 112.5,
        },
        runner_up_plan=None,
        rejected_proposals=[],
        rounds_used=1,
    )

    outcome = process_arbitration_result(
        result,
        vm_context={"vmcategory": "Unknown"},
        db_path=tmp_path / "app.db",
    )

    stored = get_recommendation(outcome["recommendation_id"], db_path=tmp_path / "app.db")
    assert outcome["authorization"]["authorization_required"] is True
    assert stored["decision_status"] == "accepted"
    assert stored["authorization_status"] == "pending"
    assert stored["arbitration_score"] == 112.5
