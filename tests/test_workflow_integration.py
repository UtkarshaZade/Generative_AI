from pathlib import Path

import pandas as pd

from src.arbitration import ArbitrationResult
from src.monitoring import monitor_recommendation
from src.persistence import get_recommendation, update_authorization
from src.recommendations import process_arbitration_result
from src.simulated_execution import execute_recommendation, rollback_recommendation
from src.workflow import _select_seeded_vm_sample, run_headless_workflow


def test_vm_sample_selection_is_seeded_and_reproducible():
    source = pd.DataFrame({"vmid": [f"vm-{index}" for index in range(1000)]})

    first = _select_seeded_vm_sample(source, 500, seed=42)
    repeat = _select_seeded_vm_sample(source, 500, seed=42)
    different_seed = _select_seeded_vm_sample(source, 500, seed=43)

    assert len(first) == 500
    assert first["vmid"].is_unique
    assert first["vmid"].tolist() == repeat["vmid"].tolist()
    assert first["vmid"].tolist() != different_seed["vmid"].tolist()


def test_headless_workflow_returns_individual_agent_proposals(tmp_path):
    summary = run_headless_workflow(
        base_dir=Path(__file__).resolve().parents[1],
        sample_size=2,
        db_path=tmp_path / "workflow-proposals.db",
        seed=42,
        rollback_one=False,
        auto_approve_required=False,
        load_telemetry=False,
    )

    assert len(summary["recommendations"]) == 2
    for item in summary["recommendations"]:
        assert isinstance(item["agent_proposals"], list)
        assert all(proposal["vm_id"] == item["vm_id"] for proposal in item["agent_proposals"])


def test_arbitration_to_rollback_end_to_end_with_temporary_database(tmp_path):
    database = tmp_path / "workflow.db"
    arbitration_result = ArbitrationResult(
        vm_id="vm-workflow",
        status="accepted",
        chosen_plan={
            "actions": ["DOWNSIZE_SKU"],
            "proposals": [{
                "action_type": "DOWNSIZE_SKU",
                "current_configuration": {"vCPU_bucket": "8", "RAM_bucket_GB": "32"},
                "proposed_configuration": {"vCPU_bucket": "4", "RAM_bucket_GB": "32"},
                "confidence": 0.95,
            }],
            "compounded_monthly_savings": 140.16,
            "mean_confidence": 0.95,
            "risk_penalty": 0.0,
            "score": 133.15,
        },
        runner_up_plan=None,
        rejected_proposals=[],
        rounds_used=1,
    )

    recommendation = process_arbitration_result(
        arbitration_result,
        vm_context={"vmcategory": "Unknown"},
        db_path=database,
    )
    recommendation_id = recommendation["recommendation_id"]
    assert recommendation["explanation"]["structured"]["vm_id"] == "vm-workflow"
    assert recommendation["authorization"]["authorization_required"] is True
    assert get_recommendation(recommendation_id, database)["authorization_status"] == "pending"

    assert update_authorization(recommendation_id, "approved", db_path=database)
    persisted = get_recommendation(recommendation_id, database)
    execution = execute_recommendation(
        persisted,
        {
            "authorization_required": persisted["authorization_required"],
            "authorization_status": persisted["authorization_status"],
        },
        db_path=database,
        simulated_at="2026-10-12T00:00:00+00:00",
    )
    assert execution["execution_status"] == "executed"

    monitoring = monitor_recommendation(
        persisted,
        db_path=database,
        simulated_at="2026-10-13T00:00:00+00:00",
    )
    assert monitoring["estimated_savings"] == 140.16
    assert monitoring["simulated_actual_savings"] == 126.14

    rollback = rollback_recommendation(
        persisted,
        reason="End-to-end test",
        db_path=database,
        rolled_back_at="2026-10-14T00:00:00+00:00",
    )
    final_record = get_recommendation(recommendation_id, database)
    assert rollback["restored_configuration"] == {"vCPU_bucket": "8", "RAM_bucket_GB": "32"}
    assert final_record["execution_status"] == "rolled_back"
    assert final_record["monitoring_status"] == "below_estimate"
