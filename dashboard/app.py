"""AI Cloud Waste Negotiator dashboard entry point and research CLI."""

import os
import sys
import pandas as pd
import numpy as np

# Ensure project root is in sys.path
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from src.data.loader import get_available_dataset_files, load_vmtable, load_cpu_readings, load_schema
from src.data.validator import validate_vmtable, validate_cpu_readings
from src.data.preprocessing import (
    add_derived_lifetime,
    map_core_memory_buckets,
    apply_lifetime_eligibility_filter,
    get_agent_specific_dataset,
)
from src.data.pricing import (
    add_pricing_columns,
    get_pricing_summary,
    RATE_CARD,
)
from src.data.analysis import (
    get_dataset_overview,
    analyze_cpu_utilisation,
    analyze_lifetime,
    analyze_category,
    analyze_memory_buckets,
    analyze_core_buckets,
    analyze_time_series_cpu,
    get_feature_relevance_matrix,
    get_data_gaps,
    get_deterministic_observations,
)
from src.agents import (
    RightsizingAgent,
    PricingAgent,
    SchedulingAgent,
    run_all_agents,
)


def run_cli_analysis():
    """Run CLI-based exploratory data analysis and multi-agent conflict evaluation report."""
    print("=" * 80)
    print("AI Cloud Waste Negotiator — Dataset Explorer & Multi-Agent Report")
    print("=" * 80)

    # 1. Dataset Files Availability
    files_status = get_available_dataset_files(PROJECT_ROOT)
    print("\n--- 1. DATASET FILES AVAILABILITY ---")
    for key, info in files_status.items():
        status_str = f"FOUND ({info['size_mb']} MB)" if info['exists'] else "MISSING / NOT PRESENT LOCALLY"
        print(f"  [{key}]: {status_str} -> {info['description']}")

    # 2. Data Loading & Validation
    print("\n--- 2. DATA LOADING & VALIDATION ---")
    sample_size = 50000
    print(f"Loading vmtable sample ({sample_size:,} records)...")
    vmtable_df, meta = load_vmtable(PROJECT_ROOT, sample_size=sample_size)

    if vmtable_df is None:
        print("ERROR: Failed to load vmtable dataset!")
        return

    vmtable_df = add_derived_lifetime(vmtable_df)
    vmtable_df = map_core_memory_buckets(vmtable_df, apply_approximation=False)
    vmtable_df = add_pricing_columns(vmtable_df)
    vmtable_df, life_filter_res = apply_lifetime_eligibility_filter(
        vmtable_df,
        min_lifetime_hours=24.0,
        min_scheduling_hours=48.0
    )

    val_res = validate_vmtable(vmtable_df)
    print(f"Validation Result: {'PASSED' if val_res['passed'] else 'FAILED / ATTENTION REQUIRED'}")
    print(f"  Total records loaded: {val_res['total_records']:,}")
    print(f"  Duplicate VM IDs: {val_res['duplicate_vmids']}")
    print(f"  Missing values count: {sum(val_res['missing_counts'].values())}")

    # 3. Overview
    overview = get_dataset_overview(vmtable_df, files_status, val_res, is_sample=meta['is_sample'], sample_size=meta['sample_size'])
    print(f"  Dataset designation: {overview['subset_description']}")
    print(f"  Unique VMs: {overview['unique_vms']:,}")
    print(f"  Unique Subscriptions: {overview['unique_subscriptions']:,}")
    print(f"  Unique Deployments: {overview['unique_deployments']:,}")

    # 4. CPU Utilisation
    print("\n--- 3. CPU UTILISATION STATISTICS ---")
    cpu_stats = analyze_cpu_utilisation(vmtable_df)
    for cpu_field, stats in cpu_stats.items():
        print(f"\n  [{cpu_field.upper()}]")
        print(f"    Mean: {stats['mean']:.2f}% | Median: {stats['median']:.2f}% | Std: {stats['std']:.2f}%")
        print(f"    Min: {stats['min']:.2f}% | Max: {stats['max']:.2f}%")
        print(f"    Percentiles: P25={stats['percentiles']['p25']:.2f}%, P50={stats['percentiles']['p50']:.2f}%, P75={stats['percentiles']['p75']:.2f}%, P95={stats['percentiles']['p95']:.2f}%")

    # 5. VM Lifetime & Eligibility Filters
    print("\n--- 4. VM LIFETIME ANALYSIS & AGENT ELIGIBILITY ---")
    life_stats = analyze_lifetime(vmtable_df)
    print(f"  Formula: {life_stats['derived_formula']}")
    print(f"  Mean lifetime: {life_stats['mean_hours']:.2f} hours")
    print(f"  Median lifetime: {life_stats['median_hours']:.2f} hours")

    rp_filter = life_filter_res['rightsizing_pricing_filter']
    sched_filter = life_filter_res['scheduling_filter']

    print(f"\n  [a] Rightsizing & Pricing Agent Filter (Threshold >= {rp_filter['threshold_hours']:.1f}h):")
    print(f"      Retained (Eligible): {rp_filter['retained_vms']:,} ({rp_filter['retained_pct']}%)")
    print(f"      Excluded (Short-lived): {rp_filter['excluded_vms']:,} ({rp_filter['excluded_pct']}%)")

    print(f"\n  [b] Scheduling & Autoscaling Agent Filter (Observation Window >= {sched_filter['threshold_hours']:.1f}h):")
    print(f"      Retained (Eligible): {sched_filter['retained_vms']:,} ({sched_filter['retained_pct']}%)")
    print(f"      Excluded (Short Observation): {sched_filter['excluded_vms']:,} ({sched_filter['excluded_pct']}%)")

    # 6. Synthetic Cloud Pricing Summary
    print("\n--- 5. SYNTHETIC CLOUD PRICING & MONTHLY COST SUMMARY ---")
    pricing_summary = get_pricing_summary(vmtable_df)
    print(f"  Total Sample VMs Analyzed: {pricing_summary['total_vms']:,}")
    print(f"  Total On-Demand Monthly Cost:  ${pricing_summary['total_on_demand_monthly_cost']:,.2f} (Mean: ${pricing_summary['mean_on_demand_monthly_cost']:.2f}/mo)")
    print(f"  Total 1-Yr Reserved Monthly:   ${pricing_summary['total_reserved_1yr_monthly_cost']:,.2f} (Potential Savings: {pricing_summary['potential_reserved_savings_pct']}%)")
    print(f"  Total Spot Monthly Cost:       ${pricing_summary['total_spot_monthly_cost']:,.2f} (Potential Savings: {pricing_summary['potential_spot_savings_pct']}%)")

    # 7. Time-series Telemetry Loading for Agents
    cpu_readings_df, cpu_meta = load_cpu_readings(PROJECT_ROOT, sample_size=100000)

    # 8. Multi-Agent Optimization Proposal & Conflict Evaluation
    print("\n--- 6. MULTI-AGENT PROPOSALS & CONFLICT ANALYSIS ---")
    agent_props, agent_summary = run_all_agents(vmtable_df, cpu_readings_df)

    p_counts = agent_summary['proposal_counts']
    c_metrics = agent_summary['conflict_metrics']
    c_breakdown = c_metrics['conflict_breakdown']

    print(f"  Rightsizing Agent Proposals:  {p_counts['RightsizingAgent']:,}")
    print(f"  Pricing Agent Proposals:      {p_counts['PricingAgent']:,}")
    print(f"  Scheduling Agent Proposals:   {p_counts['SchedulingAgent']:,}")
    print(f"  ------------------------------------------------")
    print(f"  Total Agent Proposals:        {p_counts['total_proposals']:,}")
    print(f"  Unique Proposal VMs:          {agent_summary['unique_vms_with_proposals']:,} ({agent_summary['proposal_coverage_pct']}% of sample)")
    print(f"  Total Predicted Monthly Savings: ${agent_summary['total_predicted_monthly_savings']:,.2f}/month")
    print(f"\n  🔥 CONFLICT COUNT (VMs with proposals from >1 agent): {c_metrics['conflict_vm_count']:,} ({c_metrics['conflict_vm_pct_of_proposal_vms']}% of proposal VMs)")
    print(f"    • Rightsizing + Pricing Conflict:   {c_breakdown['rightsizing_and_pricing']:,}")
    print(f"    • Pricing + Scheduling Conflict:     {c_breakdown['pricing_and_scheduling']:,}")
    print(f"    • Rightsizing + Scheduling Conflict: {c_breakdown['rightsizing_and_scheduling']:,}")
    print(f"    • All 3 Agents Conflict:            {c_breakdown['all_three_agents']:,}")

    # 9. VM Category Distribution
    print("\n--- 7. VM CATEGORY DISTRIBUTION ---")
    cat_df = analyze_category(vmtable_df)
    print(cat_df.to_string())

    # 10. Memory & Cores
    print("\n--- 8. RESOURCE CONFIGURATION BUCKETS ---")
    print(analyze_memory_buckets(vmtable_df).to_string())
    print(analyze_core_buckets(vmtable_df).to_string())

    # 11. Feature Relevance & Data Gaps
    print("\n--- 9. INITIAL FEATURE RELEVANCE MATRIX ---")
    print(get_feature_relevance_matrix().to_string(index=False))

    print("\n--- 10. MISSING DOMAIN INFORMATION (DATA GAPS) ---")
    for gap in get_data_gaps():
        print(f"  • [{gap['Category']}] {gap['Item']}: {gap['Impact']}")

    # 12. Empirical Observations
    print("\n--- 11. DETERMINISTIC RESEARCH OBSERVATIONS ---")
    obs_list = get_deterministic_observations(vmtable_df, cpu_readings_df)
    for idx, obs in enumerate(obs_list, 1):
        print(f"  {idx}. {obs}")

    print("\n" + "=" * 80)
    print("Report completed successfully!")
    print("=" * 80)


def run_streamlit_dashboard():
    """Run the final workflow-oriented Streamlit application."""
    from dashboard.ui import run_dashboard

    run_dashboard()


def is_running_with_streamlit() -> bool:
    """Check if script is executing inside a Streamlit runner context."""
    try:
        from streamlit.runtime.scriptrunner import get_script_run_ctx
        if get_script_run_ctx() is not None:
            return True
    except Exception:
        pass
    
    # Fallback check for command line args or environment
    for arg in sys.argv:
        if "streamlit" in str(arg).lower():
            return True
    return False


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--cli":
        run_cli_analysis()
    elif is_running_with_streamlit() or (len(sys.argv) > 1 and sys.argv[1] == "--streamlit"):
        run_streamlit_dashboard()
    else:
        # Default when run via python without flags: run CLI report, but inform user how to launch Streamlit UI
        run_cli_analysis()
