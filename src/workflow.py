"""Headless end-to-end simulated recommendation workflow."""

import argparse
import gc
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, Optional, Union

import pandas as pd

from src.agents.rightsizing_agent import RightsizingAgent, parse_bucket_num
from src.agents.runner import run_all_agents
from src.arbitration import ArbitrationEngine, VMConstraint
from src.data.loader import load_cpu_readings, load_vmtable
from src.data.preprocessing import (
    apply_lifetime_eligibility_filter,
    apply_synthetic_commitments,
)
from src.data.pricing import add_pricing_columns
from src.monitoring import monitor_recommendation
from src.persistence import (
    get_recommendation,
    list_recommendations,
    update_authorization,
)
from src.recommendations import process_arbitration_result
from src.simulated_execution import execute_recommendation, rollback_recommendation


def _select_seeded_vm_sample(
    vm_df: pd.DataFrame,
    sample_size: int,
    seed: int,
) -> pd.DataFrame:
    if len(vm_df) <= sample_size:
        return vm_df.reset_index(drop=True)
    return vm_df.sample(n=sample_size, random_state=seed).reset_index(drop=True)


def run_headless_workflow(
    base_dir: Union[str, Path] = ".",
    sample_size: int = 500,
    chunk_size: int = 100000,
    db_path: Optional[Union[str, Path]] = None,
    seed: int = 42,
    rollback_one: bool = True,
    commitment_prevalence: float = 0.0,
    auto_approve_required: bool = True,
    load_telemetry: bool = True,
) -> Dict[str, Any]:
    """Run the complete recommendation lifecycle on a deterministic VM sample."""
    if sample_size < 1:
        raise ValueError("sample_size must be positive")
    if chunk_size < 1:
        raise ValueError("chunk_size must be positive")

    source_sample_size = max(sample_size, 50000)
    vm_df, vm_metadata = load_vmtable(
        base_dir=str(base_dir),
        sample_size=source_sample_size,
        random_state=seed,
    )
    if vm_df is None:
        raise RuntimeError(f"Unable to load VM sample: {vm_metadata.get('error', 'unknown error')}")
    source_record_count = len(vm_df)
    vm_df = _select_seeded_vm_sample(vm_df, sample_size, seed)
    vm_metadata = {
        **vm_metadata,
        "source_record_count": source_record_count,
        "record_count": len(vm_df),
        "sample_size": len(vm_df),
        "selection_seed": seed,
    }
    requested_vm_ids = set(vm_df["vmid"].astype(str))
    if load_telemetry:
        cpu_df, cpu_metadata = load_cpu_readings(
            base_dir=str(base_dir),
            sample_size=None,
            target_vm_ids=sorted(requested_vm_ids),
            chunk_size=chunk_size,
        )
        if cpu_df is None:
            raise RuntimeError(
                f"Unable to load filtered CPU readings: {cpu_metadata.get('error', 'unknown error')}"
            )
    else:
        cpu_df = pd.DataFrame(columns=["timestamp", "vmid", "mincpu", "maxcpu", "avgcpu"])
        cpu_metadata = {
            "loaded": False,
            "record_count": 0,
            "unique_vms_in_sample": 0,
            "memory_usage_mb": 0.0,
        }
    unexpected_vm_ids = set(cpu_df["vmid"].astype(str).unique()) - requested_vm_ids
    if unexpected_vm_ids:
        raise RuntimeError("Chunk-filtered CPU readings contain IDs outside the VM sample")

    prepared_df = add_pricing_columns(vm_df)
    prepared_df, _ = apply_lifetime_eligibility_filter(
        prepared_df,
        min_lifetime_hours=24.0,
        min_scheduling_hours=48.0,
    )
    prepared_df = apply_synthetic_commitments(
        prepared_df,
        commitment_prevalence=commitment_prevalence,
        seed=seed,
    )
    proposal_groups, agent_summary = run_all_agents(
        prepared_df,
        cpu_readings_df=cpu_df,
        p95_threshold=20.0,
        avg_cpu_threshold=15.0,
        min_lifetime_hours=24.0,
        min_scheduling_hours=48.0,
        min_reserved_lifetime_hours=600.0,
        max_cpu_variance=100.0,
    )
    proposals_by_vm = defaultdict(list)
    for proposals in proposal_groups.values():
        for proposal in proposals:
            proposals_by_vm[proposal.vm_id].append(proposal)

    engine = ArbitrationEngine(
        rightsizing_agent=RightsizingAgent(p95_threshold=20.0, max_projected_p95=70.0)
    )
    pipeline_results = []
    lifecycle_counts = Counter()
    monitoring_results = []
    execution_replay_checks = 0

    for _, row in prepared_df.iterrows():
        vm_id = str(row["vmid"])
        constraint = VMConstraint(
            vm_id=vm_id,
            vmcategory=str(row.get("vmcategory", "Unknown")).strip(),
            existing_commitment=str(row.get("existing_commitment", "none")).strip().lower(),
            p95maxcpu=float(row.get("p95maxcpu", 0.0)),
            current_vCPU=parse_bucket_num(row.get("vmcorecountbucket", "2")),
            current_RAM=parse_bucket_num(row.get("vmmemorybucket", "4")),
        )
        arbitration_result = engine.arbitrate_vm(
            vm_id,
            proposals_by_vm.get(vm_id, []),
            constraint,
        )
        lifecycle = process_arbitration_result(
            arbitration_result,
            vm_context={
                "vmcategory": constraint.vmcategory,
                "existing_commitment": constraint.existing_commitment,
            },
            db_path=db_path,
        )
        recommendation_id = lifecycle["recommendation_id"]
        authorization = lifecycle["authorization"]
        lifecycle_counts[arbitration_result.status] += 1
        lifecycle_counts[
            "authorization_required" if authorization["authorization_required"]
            else "authorization_not_required"
        ] += 1

        if (
            auto_approve_required
            and arbitration_result.status == "accepted"
            and authorization["authorization_required"]
        ):
            if not update_authorization(recommendation_id, "approved", db_path=db_path):
                raise RuntimeError(f"Unable to simulate approval for {recommendation_id}")
            authorization = dict(authorization)
            authorization["authorization_status"] = "approved"
            lifecycle_counts["simulated_approvals"] += 1

        persisted = get_recommendation(recommendation_id, db_path=db_path)
        execution = execute_recommendation(
            persisted,
            authorization,
            db_path=db_path,
        )
        pipeline_results.append(
            {
                "recommendation_id": recommendation_id,
                "vm_id": vm_id,
                "agent_proposals": [
                    proposal.to_dict()
                    for proposal in proposals_by_vm.get(vm_id, [])
                ],
                "explanation": lifecycle["explanation"],
                "authorization": authorization,
                "execution": execution,
            }
        )
        lifecycle_counts[execution["execution_status"]] += 1

        if execution["execution_status"] == "executed":
            replay = execute_recommendation(
                persisted,
                authorization,
                db_path=db_path,
                simulated_at="2000-01-01T00:00:00+00:00",
            )
            if replay != execution:
                raise RuntimeError(f"Execution replay changed the result for {recommendation_id}")
            execution_replay_checks += 1
            monitoring = monitor_recommendation(
                persisted,
                db_path=db_path,
            )
            monitoring_results.append(monitoring)

    rolled_back_recommendation_id = None
    if rollback_one:
        executed_result = next(
            (
                result for result in pipeline_results
                if result["execution"]["execution_status"] == "executed"
            ),
            None,
        )
        if executed_result is not None:
            stored = get_recommendation(
                executed_result["recommendation_id"],
                db_path=db_path,
            )
            rollback = rollback_recommendation(
                stored,
                reason="Headless smoke test rollback verification",
                db_path=db_path,
            )
            if rollback["restored_configuration"] != stored["execution_previous_configuration"]:
                raise RuntimeError("Rollback did not restore the saved previous configuration")
            rolled_back_recommendation_id = executed_result["recommendation_id"]
            lifecycle_counts["rolled_back"] += 1
            lifecycle_counts["executed"] -= 1

    if len(pipeline_results) != len(prepared_df):
        raise RuntimeError("Workflow did not produce one persisted recommendation per VM")
    if lifecycle_counts["accepted"] + lifecycle_counts["do_nothing"] + lifecycle_counts["escalate"] != len(prepared_df):
        raise RuntimeError("Workflow arbitration outcomes do not reconcile with processed VMs")

    total_estimated = round(
        sum(item["estimated_savings"] for item in monitoring_results),
        2,
    )
    total_simulated_actual = round(
        sum(item["simulated_actual_savings"] for item in monitoring_results),
        2,
    )
    total_variance = round(
        sum(item["variance_amount"] for item in monitoring_results),
        2,
    )

    result = {
        "sample_selection": (
            f"Seeded random sample of {len(vm_df)} VMs from the first "
            f"{source_record_count} VM-table rows (seed={seed})"
        ),
        "commitment_prevalence": commitment_prevalence,
        "committed_vm_count": int(
            (prepared_df["existing_commitment"] == "1yr_reserved").sum()
        ),
        "total_vms_processed": len(prepared_df),
        "counts": {
            "accepted": lifecycle_counts["accepted"],
            "do_nothing": lifecycle_counts["do_nothing"],
            "escalated": lifecycle_counts["escalate"],
            "authorization_required": lifecycle_counts["authorization_required"],
            "authorization_not_required": lifecycle_counts["authorization_not_required"],
            "simulated_approvals": lifecycle_counts["simulated_approvals"],
            "executed": lifecycle_counts["executed"],
            "pending_approval": lifecycle_counts["pending_approval"],
            "not_executed": lifecycle_counts["not_executed"],
            "monitored": len(monitoring_results),
            "rolled_back": lifecycle_counts["rolled_back"],
            "execution_failures": 0,
            "execution_replay_checks": execution_replay_checks,
        },
        "estimated_savings_total": total_estimated,
        "simulated_actual_savings_total": total_simulated_actual,
        "variance_total": total_variance,
        "monitoring_record_count": len(monitoring_results),
        "rollback_recommendation_id": rolled_back_recommendation_id,
        "sample_metadata": vm_metadata,
        "cpu_metadata": cpu_metadata,
        "agent_summary": agent_summary,
        "recommendations": pipeline_results,
    }
    del cpu_df
    gc.collect()
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the headless simulated recommendation workflow.")
    parser.add_argument("--base-dir", default=".")
    parser.add_argument("--sample-size", type=int, default=500)
    parser.add_argument("--chunk-size", type=int, default=100000)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--db-path", default=None)
    args = parser.parse_args()

    summary = run_headless_workflow(
        base_dir=args.base_dir,
        sample_size=args.sample_size,
        chunk_size=args.chunk_size,
        seed=args.seed,
        db_path=args.db_path,
    )
    print(f"Total VMs processed: {summary['total_vms_processed']:,}")
    print(f"Sample selection: {summary['sample_selection']}")
    for key, value in summary["counts"].items():
        print(f"{key.replace('_', ' ').title()}: {value:,}")
    print(f"Total estimated savings (monitored): ${summary['estimated_savings_total']:,.2f}/month")
    print(
        "Total simulated actual savings (monitored): "
        f"${summary['simulated_actual_savings_total']:,.2f}/month"
    )
    print(f"Total estimated-vs-simulated variance: ${summary['variance_total']:,.2f}/month")
    print(f"Monitoring records: {summary['monitoring_record_count']:,}")
    print(
        "Chunk-filtered telemetry: "
        f"{summary['cpu_metadata']['record_count']:,} readings "
        f"({summary['cpu_metadata']['memory_usage_mb']:.2f} MB)"
    )


if __name__ == "__main__":
    main()
