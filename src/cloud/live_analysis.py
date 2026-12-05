"""Provider-aware, read-only recommendation analysis for GCE resources."""

from typing import Any, Dict, Iterable, Mapping, Optional, Tuple

import pandas as pd

from src.agents.scheduling_agent import SchedulingAgent
from src.arbitration.constraints import VMConstraint, check_hard_constraint
from src.arbitration.engine import ArbitrationResult, calculate_subset_score
from src.authorization import evaluate_authorization
from src.cloud.live_store import DEFAULT_LIVE_DB_PATH, save_live_recommendation
from src.cloud.resource_adapter import (
    GCPPricingModel,
    adapt_gce_resource,
    to_agent_data_frame,
)
from src.explanations import explain_arbitration_result


SUPPORTED_WORKLOAD_POLICIES = {"Interactive", "Delay-insensitive", "Unknown"}
SUPPORTED_COMMITMENT_POLICIES = {"none", "1yr_reserved", "3yr_reserved"}


def analyze_live_resources(
    project_id: str,
    resources: Iterable[Mapping[str, Any]],
    telemetry_by_instance: Mapping[str, Mapping[str, Any]],
    *,
    pricing_model: Optional[GCPPricingModel],
    workload_policies: Mapping[str, Mapping[str, Any]],
    db_path=DEFAULT_LIVE_DB_PATH,
) -> Dict[str, Any]:
    """Analyze selected resources without calling research or simulated execution paths.

    Only the existing recurring-schedule detector is compatible with this explicit
    blended GCP price model. Azure-rate-card rightsizing and commitment proposals
    are deliberately suppressed; no machine resize candidate pricing is inferred.
    """
    results = {"recommendation_ids": [], "suppressed": [], "analyzed": 0}
    agent = SchedulingAgent(data_source_name="Google Cloud Monitoring telemetry")

    for resource in resources:
        vm_id = str(resource["instance_id"])
        telemetry = telemetry_by_instance.get(vm_id, {"status": "missing", "readings": []})
        policy = workload_policies.get(vm_id, {})
        adapted = adapt_gce_resource(
            resource,
            telemetry,
            workload_policy=policy,
            pricing_model=pricing_model,
        )
        results["analyzed"] += 1
        if not pricing_model:
            results["suppressed"].append(
                {"vm_id": vm_id, "reason": "Configure a GCP pricing model before analysis."}
            )
            continue
        if not adapted["pricing_available"]:
            results["suppressed"].append(
                {"vm_id": vm_id, "reason": "Machine vCPU/RAM shape is unavailable for pricing."}
            )
            continue
        if policy.get("vmcategory") not in SUPPORTED_WORKLOAD_POLICIES:
            results["suppressed"].append(
                {"vm_id": vm_id, "reason": "An explicit workload category policy is required."}
            )
            continue
        if policy.get("existing_commitment") not in SUPPORTED_COMMITMENT_POLICIES:
            results["suppressed"].append(
                {"vm_id": vm_id, "reason": "An explicit commitment policy is required."}
            )
            continue

        proposals = []
        if adapted["scheduling_eligible"]:
            vm_frame = to_agent_data_frame(adapted)
            readings = pd.DataFrame(telemetry.get("readings") or [])
            if not readings.empty:
                readings.insert(0, "vmid", vm_id)
                proposals = agent.generate_proposals(vm_frame, readings)
        else:
            reason = "Scheduling requires at least 48 hours of valid telemetry."
            if policy.get("vmcategory") != "Delay-insensitive":
                reason += " Only an explicit Delay-insensitive workload policy is eligible."
            results["suppressed"].append({"vm_id": vm_id, "reason": reason})

        gcp_hourly_rate = pricing_model.hourly_cost(
            float(resource["vcpus"]), float(resource["memory_gb"])
        )
        gcp_monthly_cost = round(gcp_hourly_rate * 730.0, 2)
        valid_proposals = []
        rejected = []
        constraint = VMConstraint(
            vm_id=vm_id,
            vmcategory=str(policy["vmcategory"]),
            existing_commitment=str(policy["existing_commitment"]),
            p95maxcpu=float(adapted["p95maxcpu"] or 0.0),
            current_vCPU=float(resource["vcpus"]),
            current_RAM=float(resource["memory_gb"]),
        )
        for proposal in proposals:
            pause_hours = float(proposal.proposed_configuration["pause_hours_per_day"])
            hours_paused_monthly = pause_hours * (730.0 / 24.0)
            estimated_savings = round(gcp_hourly_rate * hours_paused_monthly, 2)
            proposal.predicted_monthly_savings = estimated_savings
            proposal.current_configuration = {
                "provider": "Google Cloud",
                "machine_type": resource["machine_type"],
                "vCPUs": resource["vcpus"],
                "RAM_GB": resource["memory_gb"],
                "estimated_hourly_compute_cost": gcp_hourly_rate,
                "estimated_monthly_compute_cost": gcp_monthly_cost,
                "pricing_assumptions": pricing_model.label,
            }
            proposal.proposed_configuration = {
                "schedule_action": (
                    f"Pause {pause_hours:.0f} hours daily during recurring low-use periods"
                ),
                "pause_hours_per_day": pause_hours,
                "hours_paused_per_month": round(hours_paused_monthly, 2),
                "estimated_monthly_compute_cost_after_schedule": round(
                    gcp_monthly_cost - estimated_savings, 2
                ),
                "pricing_assumptions": pricing_model.label,
            }
            proposal.rationale = (
                f"Cloud Monitoring observed a recurring low-utilization window over "
                f"{adapted['telemetry_observed_hours']:.1f} hours. Estimated savings use "
                f"the configured GCP compute-only rate: {pricing_model.label}."
            )
            valid, reason = check_hard_constraint(proposal, constraint)
            if valid:
                valid_proposals.append(proposal)
            else:
                rejected.append(
                    {
                        "proposal_agent": proposal.agent_name,
                        "action_type": proposal.action_type,
                        "rule": reason,
                        "round": 1,
                    }
                )

        results["suppressed"].append(
            {
                "vm_id": vm_id,
                "reason": (
                    "Azure-priced rightsizing and Spot/Reserved recommendations are "
                    "not supported for GCP and were suppressed."
                ),
                "category": "unsupported_actions",
            }
        )
        if not proposals and adapted["scheduling_eligible"]:
            results["suppressed"].append(
                {
                    "vm_id": vm_id,
                    "reason": (
                        "No recurring low-utilization schedule met the existing detector "
                        "criteria; GCP resize and pricing actions are unsupported."
                    ),
                }
            )
        chosen_plan, runner_up, status = _provider_aware_single_action_decision(
            valid_proposals, gcp_monthly_cost, str(policy["vmcategory"])
        )
        decision_reason = None
        if not valid_proposals:
            decision_reason = (
                "score_non_positive_after_risk_penalty"
                if proposals
                else "no_valid_proposal"
            )
        result = ArbitrationResult(
            vm_id=vm_id,
            status=status,
            chosen_plan=chosen_plan,
            runner_up_plan=runner_up,
            rejected_proposals=rejected,
            rounds_used=1,
        )
        context = {
            "vm_id": vm_id,
            "vmcategory": policy["vmcategory"],
            "current_configuration": {
                "provider": "Google Cloud",
                "name": resource["name"],
                "machine_type": resource["machine_type"],
                "vCPUs": resource["vcpus"],
                "RAM_GB": resource["memory_gb"],
                "pricing_assumptions": pricing_model.label,
            },
            "decision_reason": decision_reason,
        }
        explanation = explain_arbitration_result(result, context)
        authorization = evaluate_authorization(result, context, explanation)
        recommendation_id = save_live_recommendation(
            project_id=project_id,
            vm_id=vm_id,
            resource=dict(resource),
            result=result,
            explanation=explanation,
            authorization=authorization,
            db_path=db_path,
        )
        results["recommendation_ids"].append(recommendation_id)
    return results


def _provider_aware_single_action_decision(
    proposals: list, baseline_monthly_cost: float, vmcategory: str
) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]], str]:
    """Use existing constraints and scoring with GCP-priced single-action plans."""
    empty_score, empty_confidence, empty_risk = calculate_subset_score([], 0.0, vmcategory)
    empty = {
        "actions": [],
        "proposals": [],
        "baseline_monthly_cost": baseline_monthly_cost,
        "final_monthly_cost": baseline_monthly_cost,
        "compounded_monthly_savings": 0.0,
        "mean_confidence": empty_confidence,
        "risk_penalty": empty_risk,
        "score": empty_score,
        "execution_details": {"pricing_provider": "Google Cloud"},
    }
    if not proposals:
        return empty, None, "do_nothing"

    proposal = proposals[0]
    savings = float(proposal.predicted_monthly_savings)
    score, confidence, risk = calculate_subset_score(
        [proposal], savings, vmcategory
    )
    action_plan = {
        "actions": [proposal.action_type],
        "proposals": [proposal.to_dict()],
        "baseline_monthly_cost": baseline_monthly_cost,
        "final_monthly_cost": round(max(0.0, baseline_monthly_cost - savings), 2),
        "compounded_monthly_savings": savings,
        "mean_confidence": confidence,
        "risk_penalty": risk,
        "score": score,
        "execution_details": {"pricing_provider": "Google Cloud"},
    }
    if score > 0:
        return action_plan, empty, "accepted"
    return empty, action_plan, "do_nothing"
