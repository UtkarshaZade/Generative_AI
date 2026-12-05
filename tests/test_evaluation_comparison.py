from types import SimpleNamespace

import pandas as pd

from src.agents.base import Proposal
from src.arbitration import VMConstraint
from src.eval.baselines import run_baseline_b1_single_agent, run_baseline_b2_constrained_single
import scratch.run_full_evaluation as evaluation


def make_proposal(vm_id, action, savings, target_vcpu=None):
    proposed_configuration = {}
    if target_vcpu is not None:
        proposed_configuration = {
            "vCPU_bucket": target_vcpu,
            "RAM_bucket_GB": "32"
        }
    return Proposal(
        vm_id=vm_id,
        agent_name="TestAgent",
        action_type=action,
        current_configuration={
            "vCPU_bucket": "8",
            "RAM_bucket_GB": "32",
            "p95_max_cpu_pct": 10.0
        },
        proposed_configuration=proposed_configuration,
        predicted_monthly_savings=savings,
        confidence=0.9,
        rationale="Test proposal"
    )


def test_b1_selects_highest_savings_even_when_invalid():
    constraint = VMConstraint(vm_id="vm", vmcategory="Interactive")
    invalid_spot = make_proposal("vm", "SWITCH_TO_SPOT", 90.0)
    valid_resize = make_proposal("vm", "DOWNSIZE_SKU", 50.0, target_vcpu="4")

    result = run_baseline_b1_single_agent("vm", [valid_resize, invalid_spot], constraint)

    assert result["chosen_actions"] == ["SWITCH_TO_SPOT"]
    assert result["total_monthly_savings"] == 90.0
    assert result["constraint_violations"] == 1


def test_b2_skips_invalid_proposal_and_selects_best_valid():
    constraint = VMConstraint(vm_id="vm", vmcategory="Interactive")
    invalid_spot = make_proposal("vm", "SWITCH_TO_SPOT", 90.0)
    valid_resize = make_proposal("vm", "DOWNSIZE_SKU", 50.0, target_vcpu="4")
    valid_reserved = make_proposal("vm", "SWITCH_TO_RESERVED_1YR", 60.0)

    result = run_baseline_b2_constrained_single(
        "vm", [invalid_spot, valid_resize, valid_reserved], constraint
    )

    assert result["chosen_actions"] == ["SWITCH_TO_RESERVED_1YR"]
    assert result["total_monthly_savings"] == 60.0
    assert result["constraint_violations"] == 0


def test_comparison_aggregates_exclusive_outcomes_and_full_round_metrics(monkeypatch):
    vm_ids = ["accepted_round1", "accepted_round2", "escalated", "no_valid", "score_zero", "no_proposal"]
    df = pd.DataFrame({
        "vmid": vm_ids,
        "vmcreated": [0] * len(vm_ids),
        "vmdeleted": [3_000_000] * len(vm_ids),
        "maxcpu": [20.0] * len(vm_ids),
        "avgcpu": [10.0] * len(vm_ids),
        "p95maxcpu": [10.0] * len(vm_ids),
        "vmcategory": ["Interactive" if vm_id == "no_valid" else "Unknown" for vm_id in vm_ids],
        "vmcorecountbucket": ["8"] * len(vm_ids),
        "vmmemorybucket": ["32"] * len(vm_ids),
    })
    proposals = [
        make_proposal("accepted_round1", "DOWNSIZE_SKU", 20.0, target_vcpu="4"),
        make_proposal("accepted_round2", "DOWNSIZE_SKU", 30.0, target_vcpu="4"),
        make_proposal("escalated", "DOWNSIZE_SKU", 40.0, target_vcpu="4"),
        make_proposal("no_valid", "SWITCH_TO_SPOT", 50.0),
        make_proposal("score_zero", "DOWNSIZE_SKU", 60.0, target_vcpu="4"),
    ]
    monkeypatch.setattr(
        evaluation,
        "run_all_agents",
        lambda *args, **kwargs: (
            {"RightsizingAgent": proposals, "PricingAgent": [], "SchedulingAgent": []},
            {}
        )
    )

    class FixedEngine:
        def __init__(self, **kwargs):
            pass

        def arbitrate_vm(self, vm_id, proposals, constraint):
            results = {
                "accepted_round1": ("accepted", 11.0, 1, [], ["DOWNSIZE_SKU"]),
                "accepted_round2": ("accepted", 22.0, 2, [], ["DOWNSIZE_SKU"]),
                "escalated": (
                    "escalate", 999.0, 2,
                    [
                        {"round": 1, "rule": "RULE_PROJECTED_P95_EXCEEDED"},
                        {"round": 2, "rule": "RULE_PROJECTED_P95_EXCEEDED"}
                    ],
                    ["DOWNSIZE_SKU"]
                ),
                "no_valid": (
                    "do_nothing", 0.0, 1,
                    [{"round": 1, "rule": "RULE_PROJECTED_P95_EXCEEDED"}],
                    []
                ),
                "score_zero": ("do_nothing", 0.0, 1, [], []),
                "no_proposal": ("do_nothing", 0.0, 1, [], [])
            }
            status, savings, rounds, rejected, actions = results[vm_id]
            return SimpleNamespace(
                status=status,
                chosen_plan={
                    "compounded_monthly_savings": savings,
                    "proposals": [],
                    "actions": actions
                },
                rejected_proposals=rejected,
                rounds_used=rounds
            )

    monkeypatch.setattr(evaluation, "ArbitrationEngine", FixedEngine)
    metrics, funnel = evaluation.evaluate_dataset_scenario(
        df,
        pd.DataFrame(columns=["timestamp", "vmid", "mincpu", "maxcpu", "avgcpu"]),
        "comparison test"
    )
    checks = evaluation.validate_scenario_results(metrics, funnel)

    full = metrics["Full Negotiator (Arbitration)"]
    b1 = metrics["B1 Single-Agent Baseline"]
    b2 = metrics["B2 Constrained-Single Baseline"]
    assert (full["total_vms"], full["acted_on_count"], full["do_nothing_count"], full["escalated_count"]) == (6, 2, 3, 1)
    assert full["savings"] == 33.0
    assert full["round1_rejections"] == 2
    assert full["round2_recoveries"] == 1
    assert full["negotiation_rounds"] == 8
    assert b2["acted_on_count"] > full["acted_on_count"]
    assert b1["acted_on_count"] + b1["do_nothing_count"] == b1["total_vms"] == 6
    assert b2["acted_on_count"] + b2["do_nothing_count"] == b2["total_vms"] == 6
    assert b1["escalated_count"] == b2["escalated_count"] == 0
    assert b1["negotiation_rounds"] == b2["negotiation_rounds"] == 0
    assert funnel["round1_rejections"] == 2
    assert funnel["round2_recovered_vms"] == 1
    assert funnel["negotiation_rounds"] == 8
    assert funnel["acted_on_vms"] + funnel["do_nothing_vms"] + funnel["escalated_vms"] == funnel["total_vms"] == 6
    assert "B1 has hard-constraint violations" in checks
    assert "B2 has zero hard-constraint violations" in checks
    assert "Full has zero hard-constraint violations" in checks
    assert "Full outcomes reconcile" in checks
    assert "Full accepted savings reconcile" in checks

    table = evaluation.format_markdown_table(metrics, total_vms=6)
    assert "| Metric | B1 | B2 | Full Negotiator |" in table
    assert "| Total VMs | 6 | 6 | 6 |" in table
    assert "| Accepted / acted-on | 5 | 4 | 2 |" in table
    assert "| Round-1 rejections | N/A | N/A | 2 |" in table
    assert "| Round-2 recoveries | N/A | N/A | 1 |" in table
    assert "| Negotiation rounds | 0 | 0 | 8 |" in table
    assert "B1/B2 use single-proposal estimates" in table
    assert "| No-action: no valid proposal | N/A | N/A | 2 |" in table
