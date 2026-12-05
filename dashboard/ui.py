"""Streamlit user interface for the AI Cloud Waste Negotiator."""

import os
import re
import getpass
from pathlib import Path
from typing import Any, Dict, List, Optional
from uuid import uuid4

import pandas as pd
import plotly.express as px
import streamlit as st

from src.data.analysis import (
    analyze_category,
    analyze_core_buckets,
    analyze_cpu_utilisation,
    analyze_lifetime,
    analyze_memory_buckets,
    get_data_gaps,
    get_deterministic_observations,
    get_feature_relevance_matrix,
)
from src.data.loader import (
    get_available_dataset_files,
    load_cpu_readings,
    load_vmtable,
)
from src.data.preprocessing import (
    add_derived_lifetime,
    apply_lifetime_eligibility_filter,
)
from src.data.pricing import RATE_CARD, add_pricing_columns, get_pricing_summary
from src.data.validator import validate_vmtable
from src.monitoring import monitor_recommendation
from src.persistence import (
    get_authorization_audit,
    get_recommendation,
    list_recommendations,
)
from src.simulated_execution import execute_recommendation, rollback_recommendation
from src.workflow import run_headless_workflow


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATABASE_PATH = Path(
    os.environ.get("GENAI_APP_DB_PATH", str(PROJECT_ROOT / "data" / "app.db"))
)
REPORT_PATH = PROJECT_ROOT / "research" / "results_bundle1b.md"


@st.cache_data(show_spinner=False)
def _load_explorer_sample(base_dir: str, sample_size: int = 5000):
    vm_df, metadata = load_vmtable(base_dir=base_dir, sample_size=sample_size)
    if vm_df is None:
        return None, metadata, None
    vm_df = add_derived_lifetime(vm_df)
    vm_df = add_pricing_columns(vm_df)
    vm_df, lifetime_summary = apply_lifetime_eligibility_filter(vm_df)
    return vm_df, metadata, lifetime_summary


@st.cache_data(show_spinner=False)
def _load_vm_cpu_series(base_dir: str, vm_id: str, chunk_size: int = 100000):
    return load_cpu_readings(
        base_dir=base_dir,
        sample_size=None,
        target_vm_ids=[vm_id],
        chunk_size=chunk_size,
    )


@st.cache_data(show_spinner=False)
def _read_evaluation_report(report_path: str) -> str:
    path = Path(report_path)
    if not path.exists():
        return ""
    return path.read_text(encoding="utf-8")


def _records_for_active_run() -> List[Dict[str, Any]]:
    run_ids = st.session_state.get("current_run_recommendation_ids")
    if run_ids is None:
        return list_recommendations(db_path=DATABASE_PATH, limit=5000)
    records = []
    for recommendation_id in run_ids:
        record = get_recommendation(recommendation_id, db_path=DATABASE_PATH)
        if record is not None:
            records.append(record)
    return records


def _all_recommendations() -> List[Dict[str, Any]]:
    return list_recommendations(db_path=DATABASE_PATH, limit=100000)


def _latest_recommendation_per_vm(
    records: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    latest_by_vm: Dict[str, Dict[str, Any]] = {}
    for record in sorted(
        records,
        key=lambda item: (
            item.get("created_at") or "",
            item.get("recommendation_id") or "",
        ),
    ):
        latest_by_vm[str(record.get("vm_id") or "")] = record
    return list(latest_by_vm.values())


def _action_names(record: Dict[str, Any]) -> str:
    return ", ".join(record.get("chosen_actions") or []) or "—"


def _money(value: Optional[float]) -> str:
    return "—" if value is None else f"${value:,.2f}"


def _status_label(status: str) -> str:
    return {
        "accepted": "Accepted",
        "do_nothing": "Do nothing",
        "escalate": "Escalated",
        "pending": "Pending approval",
        "pending_approval": "Pending approval",
        "approved": "Approved",
        "rejected": "Rejected",
        "not_required": "Not required",
        "executed": "Executed (simulated)",
        "rolled_back": "Rolled back (simulated)",
        "not_executed": "Not executed",
        "not_started": "Not started",
    }.get(status, status.replace("_", " ").title())


def _scenario_from_report(report: str) -> Dict[int, Dict[str, Dict[str, Any]]]:
    scenarios: Dict[int, Dict[str, Dict[str, Any]]] = {}
    current_prevalence = None
    for line in report.splitlines():
        heading = re.match(r"###\s+(\d+)% commitment prevalence", line)
        if heading:
            current_prevalence = int(heading.group(1))
            scenarios[current_prevalence] = {}
            continue
        if current_prevalence is None or not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if len(cells) != 4 or cells[0] in {"Metric", ":---", ":---:"}:
            continue
        metric, b1, b2, full = cells
        if set(metric) <= {":", "-", " "}:
            continue
        scenarios[current_prevalence][metric] = {
            "B1": b1,
            "B2": b2,
            "Full": full,
        }
    return scenarios


def _numeric_metric(value: str) -> float:
    cleaned = value.replace("$", "").replace("/mo", "").replace(",", "").strip()
    return float(cleaned) if cleaned not in {"", "N/A", "—"} else 0.0


def _style_figure(figure):
    figure.update_layout(
        template="plotly_white",
        font={"family": "Inter, Segoe UI, sans-serif", "color": "#27364B"},
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        margin={"l": 16, "r": 16, "t": 56, "b": 16},
        legend={"orientation": "h", "yanchor": "bottom", "y": 1.02, "xanchor": "left", "x": 0},
    )
    return figure


def _configuration_comparison(record: Dict[str, Any]) -> pd.DataFrame:
    current = record.get("current_configuration") or {}
    proposed = record.get("proposed_configuration") or []
    if isinstance(proposed, dict):
        proposed = [{"action": _action_names(record), "configuration": proposed}]
    if not isinstance(proposed, list):
        return pd.DataFrame()

    rows = []
    for item in proposed:
        if not isinstance(item, dict):
            continue
        action = item.get("action") or "Proposed"
        configuration = item.get("configuration") or {}
        if not isinstance(configuration, dict):
            continue
        for field in sorted(set(current) | set(configuration)):
            before = current.get(field, "—")
            after = configuration.get(field, "—")
            rows.append({
                "Action": action,
                "Setting": field,
                "Current": before if isinstance(before, (str, int, float, bool)) else str(before),
                "Proposed": after if isinstance(after, (str, int, float, bool)) else str(after),
            })
    return pd.DataFrame(rows)


def _render_setup_placeholder(title: str, message: str) -> None:
    st.title(title)
    st.info(message)
    st.markdown(
        "This capability is not configured in Phase 1. No cloud account, notification "
        "service, or live integration is being represented as active."
    )


def _live_project_id() -> Optional[str]:
    project_id = st.session_state.get("live_connected_project_id")
    return str(project_id) if project_id else None


def _live_resources() -> List[Dict[str, Any]]:
    return list(st.session_state.get("live_resources", []))


def _live_records() -> List[Dict[str, Any]]:
    project_id = _live_project_id()
    if not project_id:
        return []
    from src.cloud.live_store import list_live_recommendations

    return list_live_recommendations(project_id=project_id)


def _refresh_live_resources(project_id: str) -> None:
    from src.cloud.gce_client import GCEClient

    client = GCEClient(project_id)
    status = client.connect()
    resources, warnings = client.discover_instances()
    st.session_state["live_connected_project_id"] = project_id
    st.session_state["live_resources"] = resources
    st.session_state["live_connection_status"] = status
    st.session_state["live_connection_warnings"] = warnings
    st.session_state["live_telemetry_cache"] = {}
    st.session_state.pop("live_connection_error", None)


def _show_cloud_accounts() -> None:
    st.title("Cloud Accounts")
    st.caption("Google Cloud access uses Application Default Credentials (ADC); this app never asks for or stores credentials.")
    project_id = st.text_input(
        "Google Cloud project ID",
        value=os.environ.get("GOOGLE_CLOUD_PROJECT", ""),
        key="live_project_id",
    )
    connect_col, refresh_col, disconnect_col = st.columns(3)
    with connect_col:
        connect = st.button("Connect", type="primary", disabled=not project_id.strip())
    with refresh_col:
        refresh = st.button("Refresh resources", disabled=not bool(_live_project_id()))
    with disconnect_col:
        disconnect = st.button("Disconnect", disabled=not bool(_live_project_id()))

    if disconnect:
        for key in (
            "live_connected_project_id", "live_resources", "live_connection_status",
            "live_connection_warnings", "live_telemetry_cache",
        ):
            st.session_state.pop(key, None)
        st.success("Disconnected. No cloud resources or credentials remain in this session.")
    elif connect or refresh:
        selected_project = project_id.strip() if connect else _live_project_id()
        try:
            with st.spinner("Validating ADC and reading Compute Engine resources..."):
                _refresh_live_resources(selected_project)
            st.success(f"Connected to project {selected_project}; Compute Engine access verified.")
        except Exception as error:
            st.session_state.pop("live_connected_project_id", None)
            st.session_state["live_connection_error"] = str(error)
            st.error(f"Google Cloud connection failed: {error}")

    if st.session_state.get("live_connection_error"):
        st.error(st.session_state["live_connection_error"])
    status = st.session_state.get("live_connection_status")
    if status:
        st.success(f"Authentication: {status['authentication']} · {status['api_status']}")
        st.caption("Cloud Monitoring access is validated when telemetry is requested.")
    warnings = st.session_state.get("live_connection_warnings", [])
    for warning in warnings:
        st.warning(warning)

    resources = _live_resources()
    if not resources:
        st.info("Connect a project to discover its Compute Engine instances.")
        return
    st.subheader(f"Discovered resources · {len(resources)} instances")
    search = st.text_input("Search by name, ID, zone, or machine type", key="live_resource_search")
    filtered = [
        resource for resource in resources
        if search.lower() in " ".join(
            str(resource.get(field, "")) for field in
            ("name", "instance_id", "zone", "machine_type", "status")
        ).lower()
    ]
    st.dataframe(
        pd.DataFrame([
            {
                "Name": item["name"],
                "Instance ID": item["instance_id"],
                "Zone": item["zone"],
                "Machine type": item["machine_type"],
                "Status": item["status"].title(),
                "vCPUs": item["vcpus"],
                "RAM (GB)": item["memory_gb"],
            }
            for item in filtered
        ]),
        use_container_width=True,
        hide_index=True,
    )
    if not filtered:
        st.info("No instances match this search.")
        return
    _show_live_resource_details(filtered, key_prefix="accounts")


def _show_live_resource_details(
    resources: List[Dict[str, Any]], *, key_prefix: str
) -> None:
    from src.cloud.monitoring_client import MonitoringClient, TELEMETRY_WINDOWS_HOURS

    labels = {
        f"{item['name']} · {item['zone']} · {item['instance_id']}": item
        for item in resources
    }
    selected_label = st.selectbox(
        "Resource details", list(labels), key=f"{key_prefix}_resource_details"
    )
    resource = labels[selected_label]
    with st.expander("Instance metadata", expanded=True):
        st.json({
            "project": resource["project_id"],
            "zone": resource["zone"],
            "machine_type": resource["machine_type"],
            "status": resource["status"],
            "vCPUs": resource["vcpus"],
            "RAM_GB": resource["memory_gb"],
            "created": resource["creation_timestamp"],
            "labels": resource["labels"],
        })
    window = st.selectbox(
        "CPU telemetry window",
        list(TELEMETRY_WINDOWS_HOURS),
        key=f"{key_prefix}_telemetry_window",
    )
    cache = st.session_state.setdefault("live_telemetry_cache", {})
    cache_key = f"{resource['instance_id']}:{window}"
    if st.button("Load CPU telemetry", key=f"{key_prefix}_load_telemetry"):
        try:
            telemetry = MonitoringClient(resource["project_id"]).get_cpu_utilization(
                resource["instance_id"],
                resource["zone"],
                TELEMETRY_WINDOWS_HOURS[window],
            )
            cache[cache_key] = telemetry
        except Exception as error:
            st.error(f"Cloud Monitoring request failed: {error}")
    telemetry = cache.get(cache_key)
    if telemetry:
        if telemetry["status"] == "missing":
            st.warning("CPU utilization telemetry is missing for this window; no zero values were substituted.")
        else:
            chart_data = pd.DataFrame(telemetry["readings"])
            chart_data["timestamp"] = pd.to_datetime(chart_data["timestamp"], unit="s", utc=True)
            observed_hours = float(telemetry.get("observed_hours") or 0.0)
            st.caption(
                f"Observed span: {observed_hours:.1f} hours · "
                "Values are actual Cloud Monitoring readings."
            )
            if observed_hours < 48:
                st.info(
                    f"Only {observed_hours:.1f} hours of telemetry are available. "
                    "Scheduling analysis requires at least 48 hours; no schedule proposal "
                    "will be generated from this window."
                )
            st.plotly_chart(
                _style_figure(
                    px.line(chart_data, x="timestamp", y="avgcpu", title="CPU utilization (%)")
                    .update_yaxes(rangemode="tozero", ticksuffix="%")
                ),
                use_container_width=True,
                config={"displayModeBar": False, "responsive": True},
            )


def _show_live_overview() -> None:
    st.title("Overview")
    project_id = _live_project_id()
    if not project_id:
        st.info("Connect a Google Cloud project in Cloud Accounts to see live resource metrics.")
        return
    resources = _live_resources()
    records = _live_records()
    latest_by_vm = {}
    for record in records:
        latest_by_vm.setdefault(record["vm_id"], record)
    accepted = [item for item in latest_by_vm.values() if item["status"] == "accepted"]
    pending = sum(
        record["authorization_required"] and record["authorization_status"] == "pending"
        for record in records
    )
    telemetry_cache = st.session_state.get("live_telemetry_cache", {})
    available_metrics = len({
        cache_key.split(":", 1)[0]
        for cache_key, item in telemetry_cache.items()
        if item.get("status") == "available"
    })
    estimated = sum(float(item["estimated_monthly_savings"] or 0) for item in accepted)
    running = sum(item["status"] == "running" for item in resources)
    stopped = sum(item["status"] == "terminated" for item in resources)
    st.caption(f"Live GCP data · project {project_id} · read-only integration")
    metrics = st.columns(6)
    for column, label, value in zip(
        metrics,
        [
            "Connected resources",
            "Running instances",
            "Stopped instances",
            "Resources with CPU telemetry*",
            "Estimated opportunities",
            "Estimated monthly savings*",
        ],
        [len(resources), running, stopped, available_metrics, len(accepted), _money(estimated)],
    ):
        column.metric(label, value)
    st.caption("*CPU metric count covers telemetry queried in this browser session. Savings use each VM's latest accepted recommendation only.")
    st.metric("Pending approvals", pending)
    if resources:
        st.subheader("Resource status")
        st.dataframe(
            pd.DataFrame([
                {"Name": item["name"], "Zone": item["zone"], "Machine type": item["machine_type"], "Status": item["status"].title()}
                for item in resources
            ]),
            use_container_width=True,
            hide_index=True,
        )
    if records:
        st.subheader("Recent live recommendations")
        st.dataframe(
            pd.DataFrame([
                {
                    "VM": row["vm_id"],
                    "Decision": row["status"].replace("_", " ").title(),
                    "Actions": ", ".join(row["chosen_actions"]) or "None",
                    "Estimated savings/month": _money(row["estimated_monthly_savings"]),
                    "Authorization": row["authorization_status"],
                }
                for row in records[:20]
            ]),
            use_container_width=True,
            hide_index=True,
        )
        if latest_by_vm:
            decision_names = {
                "accepted": "Accepted",
                "do_nothing": "Do nothing",
                "escalate": "Escalated",
            }
            distribution = pd.DataFrame([
                {"Decision": decision_names.get(row["status"], row["status"]), "VMs": 1}
                for row in latest_by_vm.values()
            ]).groupby("Decision", as_index=False)["VMs"].sum()
            st.plotly_chart(
                _style_figure(px.pie(
                    distribution,
                    names="Decision",
                    values="VMs",
                    hole=0.5,
                    title="Live decision distribution · latest per VM",
                    color="Decision",
                    color_discrete_map={
                        "Accepted": "#2878C8",
                        "Do nothing": "#A7B2C0",
                        "Escalated": "#D9912B",
                    },
                )),
                use_container_width=True,
            )
            agent_counts = sum(
                row["status"] == "accepted"
                and "SCHEDULE_OFF_PEAK_PAUSE" in row["chosen_actions"]
                for row in latest_by_vm.values()
            )
            if agent_counts:
                st.plotly_chart(
                    _style_figure(px.bar(
                        pd.DataFrame([{
                            "Agent": "SchedulingAgent",
                            "Recommendations": agent_counts,
                        }]),
                        x="Agent",
                        y="Recommendations",
                        title="Agent-wise live recommendation distribution",
                    )),
                    use_container_width=True,
                )
    else:
        st.info("No live recommendations have been saved for this project.")
    status = st.session_state.get("live_connection_status", {})
    st.subheader("System status")
    st.write(f"Compute Engine: {status.get('api_status', 'Not connected')}")
    st.write("Cloud Monitoring: Validated on first telemetry request")
    st.write("Resource changes: Disabled · live integration is read-only")


def _show_live_analysis() -> None:
    st.title("Run Analysis")
    resources = _live_resources()
    project_id = _live_project_id()
    if not project_id or not resources:
        st.info("Connect to a GCP project and discover instances before running live analysis.")
        return
    labels = {
        f"{item['name']} · {item['zone']} · {item['instance_id']}": item
        for item in resources
    }
    chosen_labels = st.multiselect("Select resources", list(labels), key="live_analysis_resources")
    select_all = st.checkbox(
        "Select all discovered resources (eligibility checked during analysis)",
        key="live_analysis_select_all",
    )
    selected = resources if select_all else [labels[label] for label in chosen_labels]
    window_label = st.selectbox(
        "Telemetry window", ["24 hours", "48 hours", "7 days"], index=1,
        key="live_analysis_window",
    )
    category = st.selectbox(
        "Explicit workload policy for selected resources",
        ["Select a workload policy", "Interactive", "Delay-insensitive", "Unknown"],
        key="live_workload_policy",
    )
    commitment = st.selectbox(
        "Existing commitment policy",
        ["Select a commitment policy", "none", "1yr_reserved", "3yr_reserved"],
        key="live_commitment_policy",
    )
    st.subheader("GCP compute pricing assumptions")
    rate_col1, rate_col2 = st.columns(2)
    vcpu_rate = rate_col1.number_input(
        "Estimated USD per vCPU-hour", min_value=0.0, value=0.0, step=0.001,
        format="%.4f", key="gcp_vcpu_rate",
    )
    memory_rate = rate_col2.number_input(
        "Estimated USD per GB-hour", min_value=0.0, value=0.0, step=0.001,
        format="%.4f", key="gcp_memory_rate",
    )
    st.caption(
        "These user-configured blended rates estimate compute only; they exclude disks, network, "
        "tax, discounts, and machine-family-specific pricing. Rightsizing and Spot/Reserved "
        "actions are suppressed because compatible GCP candidate prices are not configured."
    )
    run = st.button(
        "Analyze selected resources",
        type="primary",
        disabled=not selected,
    )
    if not run:
        return
    if category == "Select a workload policy" or commitment == "Select a commitment policy":
        st.error("Choose an explicit workload and commitment policy before analysis.")
        return
    if vcpu_rate + memory_rate <= 0:
        st.error("Configure a positive GCP vCPU-hour and/or GB-hour rate before analysis.")
        return

    from src.cloud.live_analysis import analyze_live_resources
    from src.cloud.monitoring_client import MonitoringClient, TELEMETRY_WINDOWS_HOURS
    from src.cloud.resource_adapter import GCPPricingModel

    telemetry_by_instance = {}
    progress = st.progress(0.0, text="Retrieving Cloud Monitoring telemetry...")
    for index, resource in enumerate(selected):
        try:
            telemetry_by_instance[resource["instance_id"]] = MonitoringClient(
                project_id
            ).get_cpu_utilization(
                resource["instance_id"],
                resource["zone"],
                TELEMETRY_WINDOWS_HOURS[window_label],
            )
        except Exception as error:
            telemetry_by_instance[resource["instance_id"]] = {
                "status": "missing", "readings": [], "message": str(error)
            }
        progress.progress((index + 1) / len(selected), text=f"Retrieved {index + 1} of {len(selected)} resources")
    policies = {
        item["instance_id"]: {"vmcategory": category, "existing_commitment": commitment}
        for item in selected
    }
    try:
        result = analyze_live_resources(
            project_id,
            selected,
            telemetry_by_instance,
            pricing_model=GCPPricingModel(vcpu_rate, memory_rate),
            workload_policies=policies,
        )
    except Exception as error:
        st.error(f"Live analysis failed: {error}")
        return
    st.success(f"Analysis completed for {result['analyzed']} selected resources.")
    st.caption("This runs the compatible recurring-schedule detector and GCP-safe single-action scoring only.")
    if result["recommendation_ids"]:
        st.subheader("Saved live recommendations")
        from src.cloud.live_store import get_live_recommendation

        live_records = [
            get_live_recommendation(recommendation_id)
            for recommendation_id in result["recommendation_ids"]
        ]
        _emit_analysis_notifications(
            [record for record in live_records if record],
            "live",
            str(result["recommendation_ids"][0])
            if result["recommendation_ids"] else str(uuid4()),
        )
        for record in live_records:
            if not record:
                continue
            with st.container(border=True):
                st.markdown(
                    f"**{record['vm_id']} · {record['status'].replace('_', ' ').title()}**"
                )
                st.write(", ".join(record["chosen_actions"]) or "No supported action")
                st.write(record["explanation_text"])
                st.caption(
                    f"Estimated monthly savings: {_money(record['estimated_monthly_savings'])} · "
                    f"Authorization: {record['authorization_status']}"
                )
    suppressed = [item for item in result["suppressed"] if item.get("category") != "unsupported_actions"]
    if suppressed:
        with st.expander(f"Suppressed opportunities ({len(suppressed)})"):
            st.dataframe(pd.DataFrame(suppressed), use_container_width=True, hide_index=True)


def _show_live_inspector() -> None:
    st.title("VM Inspector")
    project_id = _live_project_id()
    resources = _live_resources()
    if not project_id or not resources:
        st.info("Connect to a GCP project to inspect live instances.")
        return
    _show_live_resource_details(resources, key_prefix="inspector")
    selected_ids = {item["instance_id"] for item in resources}
    recommendations = [
        item for item in _live_records() if item["vm_id"] in selected_ids
    ]
    from src.cloud.live_store import get_live_authorization_audit

    if recommendations:
        st.subheader("Live analysis decisions")
        for record in recommendations[:100]:
            with st.expander(
                f"{record['vm_id']} · {record['status'].replace('_', ' ').title()} · "
                f"{', '.join(record['chosen_actions']) or 'No action'}"
            ):
                st.write(record["explanation_text"])
                st.json({
                    "current_configuration": record["current_configuration"],
                    "proposed_configuration": record["proposed_configuration"],
                    "estimated_monthly_savings": record["estimated_monthly_savings"],
                    "confidence": record["confidence"],
                    "risk_penalty": record["risk_penalty"],
                    "arbitration_score": record["arbitration_score"],
                })
                audit = get_live_authorization_audit(record["recommendation_id"])
                if audit:
                    st.markdown("**Authorization audit history**")
                    st.write(
                        f"{audit['decision'].title()} by {audit['reviewer']} on "
                        f"{audit['decided_at']}"
                    )
                    st.write(f"Comment / rejection reason: {audit['comment'] or 'None'}")


def _show_live_approval_queue() -> None:
    st.title("Approval Queue")
    from src.cloud.live_store import DEFAULT_LIVE_DB_PATH, get_live_authorization_audit
    from src.notifications.service import record_live_authorization_decision

    records = [
        row for row in _live_records()
        if row["authorization_required"] and row["authorization_status"] == "pending"
    ]
    all_records = _live_records()
    unresolved_escalations = [
        row for row in all_records
        if row["status"] == "escalate"
        and row["authorization_status"] in {"approved", "rejected"}
    ]
    st.caption("Live GCP decisions are isolated from research approvals. Approval records authorization only; no cloud execution or mutation is possible.")
    reviewer_default = os.environ.get("USERNAME") or getpass.getuser()
    if not records:
        st.info("There are no live recommendations awaiting authorization.")
    for record in records:
        with st.container(border=True):
            resource = record["resource"]
            st.markdown(
                f"**{resource.get('name', record['vm_id'])} · {resource.get('zone', 'zone unknown')} · "
                f"{record['vm_id']} · {record['status'].title()}**"
            )
            st.write("**Recommended action:**", ", ".join(record["chosen_actions"]) or "No selected action")
            st.write(record["explanation_text"])
            st.caption(
                f"Estimated monthly savings: {_money(record['estimated_monthly_savings'])} · "
                f"Confidence: {record['confidence'] if record['confidence'] is not None else 'Not available'} · "
                f"Risk penalty: {record['risk_penalty'] if record['risk_penalty'] is not None else 'Not available'} · "
                f"Arbitration score: {record['arbitration_score'] if record['arbitration_score'] is not None else 'Not available'} · "
                f"Reasons: {', '.join(record['authorization_reasons'])}"
            )
            st.json({
                "current_configuration": record["current_configuration"],
                "proposed_configuration": record["proposed_configuration"],
            })
            reviewer = st.text_input(
                "Reviewer identity",
                value=reviewer_default,
                key=f"live_reviewer_{record['recommendation_id']}",
            )
            comment = st.text_area(
                "Approval comment (optional)",
                key=f"live_approval_comment_{record['recommendation_id']}",
            )
            rejection_reason = st.text_area(
                "Rejection reason (required to reject)",
                key=f"live_rejection_reason_{record['recommendation_id']}",
            )
            approve_col, reject_col = st.columns(2)
            if approve_col.button(
                "Approve",
                type="primary",
                key=f"live_approve_{record['recommendation_id']}",
            ):
                try:
                    audit = record_live_authorization_decision(
                        record["recommendation_id"],
                        "approved",
                        reviewer,
                        comment,
                        db_path=DEFAULT_LIVE_DB_PATH,
                    )
                    if audit.get("notification_error"):
                        st.warning(audit["notification_error"])
                    st.success("Live authorization recorded. No GCP resource was changed.")
                    st.rerun()
                except Exception as error:
                    st.error(f"Could not approve this live recommendation: {error}")
            if reject_col.button(
                "Reject",
                key=f"live_reject_{record['recommendation_id']}",
            ):
                if not rejection_reason.strip():
                    st.error("Enter a rejection reason before rejecting.")
                else:
                    try:
                        audit = record_live_authorization_decision(
                            record["recommendation_id"],
                            "rejected",
                            reviewer,
                            rejection_reason,
                            db_path=DEFAULT_LIVE_DB_PATH,
                        )
                        if audit.get("notification_error"):
                            st.warning(audit["notification_error"])
                        st.success("Live rejection recorded. No GCP resource was changed.")
                        st.rerun()
                    except Exception as error:
                        st.error(f"Could not reject this live recommendation: {error}")
    if unresolved_escalations:
        st.subheader("Escalations still unresolved")
        for record in unresolved_escalations:
            audit = get_live_authorization_audit(record["recommendation_id"])
            st.warning(
                f"{record['vm_id']} remains escalated for arbitration review. "
                f"Authorization was {record['authorization_status']}; this does not resolve "
                "the competing-plan decision or initiate any cloud operation."
            )
            if audit:
                st.caption(
                    f"Reviewed by {audit['reviewer']} on {audit['decided_at']}. "
                    f"Comment: {audit['comment'] or 'None'}"
                )


def _emit_notification(**kwargs: Any) -> Optional[Dict[str, Any]]:
    from src.notifications.service import notify

    try:
        return notify(**kwargs)
    except Exception as error:
        st.warning(f"Notification could not be stored: {error}")
        return None


def _emit_analysis_notifications(
    records: List[Dict[str, Any]], source_mode: str, run_id: str
) -> None:
    from src.notifications.service import notify_analysis

    try:
        notify_analysis(records, source_mode=source_mode, run_id=run_id)
        for record in records:
            if record.get("execution_status") == "executed":
                _emit_notification(
                    event_type="simulated_execution_completed",
                    recommendation_id=record.get("recommendation_id"),
                    source_mode=source_mode,
                    message=(
                        f"Simulated execution completed for VM {record.get('vm_id')}. "
                        "No cloud resource was changed."
                    ),
                )
    except Exception as error:
        st.warning(f"Analysis completed, but notifications could not be recorded: {error}")


def _show_notifications(current_mode: str) -> None:
    from src.notifications.service import (
        save_chat_id_to_dotenv,
        send_test_notification,
        telegram_client,
    )
    from src.notifications.store import mark_all_notifications_read

    st.title("Notifications")
    configuration_feedback = st.session_state.pop(
        "telegram_configuration_feedback", None
    )
    if configuration_feedback:
        st.success(configuration_feedback)
    mode_key = "research" if current_mode == "Research Mode" else "live"
    client = telegram_client()
    st.subheader("Telegram configuration")
    if client.configured:
        st.success("Bot token and recipient are configured. The bot token is never displayed.")
    else:
        st.info("In-app notifications are available. Configure Telegram to enable delivery.")
    if not client.token_available:
        st.warning("No Telegram bot token was found. Set TELEGRAM_BOT_TOKEN in .env or the process environment.")
    elif st.button("Verify bot token (getMe)", key="verify_telegram_bot"):
        result = client.get_me()
        if result["ok"]:
            st.success(f"Telegram bot verified: @{result.get('bot_username') or 'bot'}")
        else:
            st.error(result["error"])

    discover_col, selection_col = st.columns([1, 2])
    with discover_col:
        discover = st.button(
            "Discover Chat ID",
            disabled=not client.token_available,
            key="discover_telegram_chats",
        )
    if discover:
        result = client.get_updates()
        if result["ok"]:
            st.session_state["telegram_discovered_chats"] = result["chats"]
            if not result["chats"]:
                st.info(
                    "No private chat updates were found. Open your Telegram bot, press Start "
                    "or send it a message such as /start, then click Discover Chat ID again."
                )
            else:
                st.success(f"Found {len(result['chats'])} private chat(s). Select the intended recipient below.")
        else:
            st.error(result["error"])

    chats = st.session_state.get("telegram_discovered_chats", [])
    if chats:
        chat_labels = {
            f"{chat['name']}"
            f"{' @' + chat['username'] if chat.get('username') else ''}"
            f" · ID {chat['chat_id']}": chat["chat_id"]
            for chat in chats
        }
        selected_label = selection_col.selectbox(
            "Discovered private chats",
            list(chat_labels),
            key="telegram_selected_chat",
        )
        confirmed = st.checkbox(
            "I confirm this is the intended recipient for FinOps notifications.",
            key="telegram_recipient_confirmed",
        )
        if st.button(
            "Save selected Chat ID to .env",
            disabled=not confirmed,
            key="save_telegram_chat_id",
        ):
            try:
                save_chat_id_to_dotenv(
                    chat_labels[selected_label],
                    confirmed=confirmed,
                )
                st.session_state["telegram_configuration_feedback"] = (
                    "Selected Chat ID saved securely to the local .env file."
                )
                st.rerun()
            except Exception as error:
                st.error(f"Could not save the selected Chat ID: {error}")

    if st.button(
        "Send Test Notification",
        disabled=not client.configured,
        key="send_telegram_test",
    ):
        result = send_test_notification(source_mode=mode_key)
        if result["telegram_status"] == "sent":
            st.success("Test notification sent.")
        elif result["telegram_status"] == "failed":
            st.error(result.get("telegram_detail") or "Telegram delivery failed.")
        else:
            st.warning(
                result.get("telegram_detail")
                or "Test notification was recorded in-app but not delivered."
            )

    st.subheader("In-app notification center")
    if st.button("Mark all notifications as read", key="mark_all_notifications_read"):
        marked = mark_all_notifications_read()
        st.success(f"Marked {marked} notification(s) as read.")
        st.rerun()
    _render_notification_feed(mode_key)


@st.fragment(run_every="30s")
def _render_notification_feed(current_mode: str) -> None:
    from src.notifications.store import (
        list_notifications,
        mark_notification_read,
        notification_event_types,
        unread_notification_count,
    )
    from src.notifications.service import retry_telegram_delivery

    retry_feedback = st.session_state.pop("telegram_retry_feedback", None)
    if retry_feedback:
        if retry_feedback["success"]:
            st.success(retry_feedback["message"])
        else:
            st.warning(retry_feedback["message"])
    st.metric(
        "Unread notifications",
        f"{unread_notification_count(source_mode=current_mode):,}",
    )
    filter_col, event_col = st.columns(2)
    mode_filter_label = filter_col.selectbox(
        "Operating mode",
        ["Current mode", "All modes", "Research", "Live Cloud"],
        index=0,
    )
    mode_filter = {
        "Current mode": current_mode,
        "All modes": None,
        "Research": "research",
        "Live Cloud": "live",
    }[mode_filter_label]
    event_filter = event_col.selectbox(
        "Event type", ["All event types"] + notification_event_types()
    )
    records = list_notifications(
        source_mode=mode_filter,
        event_type=None if event_filter == "All event types" else event_filter,
        limit=200,
    )
    if not records:
        st.info("No notifications match these filters.")
        return
    st.caption("Latest notifications · refreshes automatically every 30 seconds.")
    for record in records:
        with st.container(border=True):
            heading = (
                f"{'● ' if not record['is_read'] else ''}"
                f"{record['event_type'].replace('_', ' ').title()} · "
                f"{record['source_mode'].title()} Mode"
            )
            st.markdown(f"**{heading}**")
            st.write(record["message"])
            st.caption(
                f"{record['created_at']} · Telegram: "
                f"{record['telegram_status'].replace('_', ' ').title()}"
                f" · Delivery attempts: {record.get('telegram_attempt_count', 0)}"
                + (
                    f" · {record['telegram_detail']}"
                    if record.get("telegram_detail") else ""
                )
            )
            if not record["is_read"] and st.button(
                "Mark as read", key=f"mark_notification_{record['notification_id']}"
            ):
                mark_notification_read(record["notification_id"])
                st.rerun()
            if record["telegram_status"] in {"failed", "not_configured"} and st.button(
                "Retry Telegram delivery",
                key=f"retry_telegram_{record['notification_id']}",
            ):
                try:
                    retried = retry_telegram_delivery(record["notification_id"])
                    if retried["telegram_status"] == "sent":
                        st.session_state["telegram_retry_feedback"] = {
                            "success": True,
                            "message": "Telegram retry delivered.",
                        }
                    else:
                        st.session_state["telegram_retry_feedback"] = {
                            "success": False,
                            "message": (
                                retried.get("telegram_detail")
                                or "Telegram retry did not deliver the message."
                            ),
                        }
                    st.rerun()
                except Exception as error:
                    st.error(f"Telegram retry failed: {error}")


def _show_system_status(recommendation_store_connected: bool = True) -> None:
    st.subheader("System and integration status")
    try:
        dataset_files = get_available_dataset_files(str(PROJECT_ROOT))
        dataset_available = dataset_files.get("vmtable", {}).get("exists", False)
        cpu_available = dataset_files.get("vm_cpu_readings_chunk1", {}).get("exists", False)
        dataset_status = (
            "VM table and CPU telemetry available"
            if dataset_available and cpu_available
            else "One or more local research datasets are missing"
        )
    except Exception as error:
        dataset_status = f"Dataset check failed: {error}"
    try:
        from src.notifications.service import telegram_client

        telegram_status = (
            "Configured; delivery reported per notification"
            if telegram_client().configured
            else "Not configured"
        )
    except Exception as error:
        telegram_status = f"Configuration check failed: {error}"
    status_items = [
        ("Research dataset", dataset_status),
        (
            "Recommendation store",
            "SQLite connected" if recommendation_store_connected else "SQLite unavailable",
        ),
        ("Cloud execution", "Simulation only"),
        ("Google Cloud integration", "Not configured"),
        ("In-app notifications", "Available in both operating modes"),
        ("Telegram notifications", telegram_status),
        ("Background monitoring worker", "Not configured"),
    ]
    columns = st.columns(3)
    for index, (name, value) in enumerate(status_items):
        with columns[index % 3]:
            with st.container(border=True):
                st.markdown(f"**{name}**")
                st.caption(value)


def _show_overview(records: List[Dict[str, Any]]) -> None:
    st.title("Overview")
    st.caption("Research mode · Azure public dataset · simulated lifecycle only")
    recommendation_store_connected = True
    try:
        records = _all_recommendations()
    except Exception as error:
        st.error(f"Could not load recommendation records from SQLite: {error}")
        records = []
        recommendation_store_connected = False
    latest_records = _latest_recommendation_per_vm(records)
    run_summary = st.session_state.get("latest_analysis_summary", {})
    accepted_count = sum(row.get("decision_status") == "accepted" for row in latest_records)
    do_nothing_count = sum(row.get("decision_status") == "do_nothing" for row in latest_records)
    escalated_count = sum(row.get("decision_status") == "escalate" for row in latest_records)
    pending_count = sum(
        row.get("authorization_required")
        and row.get("authorization_status") == "pending"
        for row in records
    )
    estimated_savings = sum(
        float(row.get("estimated_monthly_savings") or 0.0)
        for row in latest_records
        if row.get("decision_status") == "accepted"
    )

    st.subheader("Recommendation snapshot")
    kpi_rows = [
        [
            ("Unique resources analyzed", f"{len(latest_records):,}", "Distinct VM IDs with a recommendation"),
            ("Recommendations recorded", f"{len(records):,}", "Cumulative database records; repeat runs included"),
            ("Accepted recommendations", f"{accepted_count:,}", "Latest decision per VM"),
        ],
        [
            ("Estimated monthly savings", _money(estimated_savings), "Latest accepted recommendation per VM; no repeat-run double count"),
            ("Pending approvals", f"{pending_count:,}", "Pending recommendation records"),
            ("Escalated recommendations", f"{escalated_count:,}", "Latest decision per VM"),
        ],
    ]
    for row in kpi_rows:
        columns = st.columns(3)
        for column, (label, value, help_text) in zip(columns, row):
            with column:
                with st.container(border=True):
                    st.metric(label, value, help=help_text)

    if not records:
        st.info("The recommendation database is empty. Run an analysis to create the first recommendations.")

    left, right = st.columns([1, 1])
    with left:
        st.subheader("Decision Distribution")
        decision_frame = pd.DataFrame(
            {
                "Decision": ["Accepted", "Do nothing", "Escalated"],
                "Resources": [accepted_count, do_nothing_count, escalated_count],
            }
        )
        figure = _style_figure(px.pie(
            decision_frame,
            names="Decision",
            values="Resources",
            hole=0.5,
            color="Decision",
            color_discrete_map={
                "Accepted": "#2878C8",
                "Do nothing": "#A7B2C0",
                "Escalated": "#D9912B",
            },
        ))
        st.plotly_chart(
            figure,
            use_container_width=True,
            config={"displayModeBar": False, "responsive": True},
        )
    with right:
        st.subheader("Agent-wise proposal distribution")
        proposal_counts = (
            run_summary.get("agent_summary", {}).get("proposal_counts", {})
            if run_summary else {}
        )
        agent_counts = {
            name: count
            for name, count in proposal_counts.items()
            if name != "total_proposals"
        }
        if agent_counts:
            agent_frame = pd.DataFrame(
                [{"Agent": name, "Proposals": count} for name, count in agent_counts.items()]
            ).sort_values("Proposals", ascending=True)
            figure = _style_figure(px.bar(
                agent_frame,
                x="Proposals",
                y="Agent",
                orientation="h",
                color_discrete_sequence=["#2878C8"],
            ))
            st.plotly_chart(
                figure,
                use_container_width=True,
                config={"displayModeBar": False, "responsive": True},
            )
            st.caption("Counts are from the latest analysis run. Historical agent attribution is not stored.")
        else:
            st.info("Run an analysis to view agent proposal counts. Historical agent attribution is not stored.")

    st.subheader("Recent recommendations")
    recent_records = records[:10]
    if recent_records:
        st.dataframe(
            pd.DataFrame([
                {
                    "Created": row.get("created_at"),
                    "VM ID": row.get("vm_id"),
                    "Decision": _status_label(row.get("decision_status", "unknown")),
                    "Action": _action_names(row),
                    "Estimated monthly savings": _money(row.get("estimated_monthly_savings")),
                    "Approval": _status_label(row.get("authorization_status", "unknown")),
                }
                for row in recent_records
            ]),
            use_container_width=True,
            hide_index=True,
        )
    else:
        st.info("No recent recommendations are available.")

    _show_system_status(recommendation_store_connected)

    with st.expander("Data & Methodology Explorer (preserved dataset tools)"):
        vm_df, metadata, lifetime_summary = _load_explorer_sample(str(PROJECT_ROOT))
        if vm_df is None:
            st.warning(f"Dataset sample unavailable: {metadata.get('error', 'file not found')}")
        else:
            file_status = get_available_dataset_files(str(PROJECT_ROOT))
            st.subheader("Dataset validation and coverage")
            validation = validate_vmtable(vm_df)
            st.write(
                f"Validation: {'passed' if validation['passed'] else 'attention required'} · "
                f"{validation.get('total_records', 0):,} records · "
                f"{validation.get('duplicate_vmids', 0):,} duplicate VM IDs · "
                f"{sum(validation.get('missing_counts', {}).values()):,} missing values."
            )
            subscriptions = vm_df["subscriptionid"].nunique() if "subscriptionid" in vm_df else 0
            deployments = vm_df["deploymentid"].nunique() if "deploymentid" in vm_df else 0
            st.write(
                f"Subscriptions: {subscriptions:,} · Deployments: {deployments:,}"
            )
            st.write(
                f"Loaded {len(vm_df):,} VM records; {vm_df['vmid'].nunique():,} unique VMs; "
                f"sample source size {metadata.get('file_size_mb', 0):,.2f} MB."
            )
            st.dataframe(
                pd.DataFrame([
                    {"Dataset file": name, "Present": info["exists"], "Size (MB)": info["size_mb"]}
                    for name, info in file_status.items()
                ]),
                use_container_width=True,
            )
            cpu_left, cpu_right = st.columns(2)
            cpu_stats = analyze_cpu_utilisation(vm_df)
            with cpu_left:
                st.markdown("**CPU utilization statistics (%)**")
                st.dataframe(pd.DataFrame(cpu_stats).T, use_container_width=True)
            with cpu_right:
                category_frame = analyze_category(vm_df).reset_index()
                st.markdown("**VM category distribution**")
                st.dataframe(category_frame, use_container_width=True)

            lifetime = analyze_lifetime(vm_df)
            st.markdown(
                f"**Lifetime:** mean {lifetime['mean_hours']:.1f} h, median "
                f"{lifetime['median_hours']:.1f} h; "
                f"{lifetime_summary['rightsizing_pricing_filter']['retained_vms']:,} "
                "eligible for rightsizing/pricing."
            )
            cost = get_pricing_summary(vm_df)
            st.markdown(
                f"**Synthetic rate-card summary:** on-demand monthly estimate "
                f"${cost['total_on_demand_monthly_cost']:,.2f}; Reserved potential "
                f"savings {cost['potential_reserved_savings_pct']}%; Spot potential "
                f"savings {cost['potential_spot_savings_pct']}%."
            )
            with st.expander("Resource buckets and rate card"):
                a, b = st.columns(2)
                a.dataframe(analyze_core_buckets(vm_df), use_container_width=True)
                b.dataframe(analyze_memory_buckets(vm_df), use_container_width=True)
                rate_frame = pd.DataFrame([
                    {
                        "vCPU": key[0],
                        "RAM GB": key[1],
                        "Matched family": value["matched_family"],
                        "On-demand $/hour": value["on_demand_hourly"],
                        "1-year Reserved $/hour": value["reserved_1yr_hourly"],
                        "Spot $/hour": value["spot_hourly"],
                    }
                    for key, value in RATE_CARD.items()
                ])
                st.dataframe(rate_frame, use_container_width=True)
            with st.expander("Feature relevance and known data gaps"):
                st.dataframe(get_feature_relevance_matrix(), use_container_width=True)
                st.dataframe(pd.DataFrame(get_data_gaps()), use_container_width=True)
            with st.expander("Deterministic research observations"):
                for observation in get_deterministic_observations(vm_df, None):
                    st.markdown(f"- {observation}")


def _show_run_analysis() -> None:
    st.title("Run Analysis")
    st.caption(
        "Research mode uses the local Azure public dataset. Submitting the form is the only "
        "action that starts an analysis."
    )
    with st.form("analysis_form"):
        st.subheader("Sample and scenario")
        input_columns = st.columns(3)
        sample_size = input_columns[0].number_input(
            "VM sample size", min_value=100, max_value=5000, value=500, step=100
        )
        prevalence = input_columns[1].selectbox(
            "Synthetic commitment prevalence",
            options=[0.0, 0.2, 0.4],
            format_func=lambda value: f"{value:.0%}",
            help="Deterministically assigned to eligible VMs for this research run.",
        )
        seed = input_columns[2].number_input(
            "Random seed", min_value=0, max_value=2_147_483_647, value=42
        )
        st.subheader("Telemetry")
        use_telemetry = st.checkbox("Load filtered CPU telemetry", value=True)
        st.caption(
            "Telemetry is streamed in chunks and filtered to the selected VM sample; "
            "the full CPU readings CSV is not loaded into memory."
        )
        submitted = st.form_submit_button("Run research analysis", type="primary")

    if submitted:
        try:
            with st.spinner(
                "Loading the seeded VM sample, filtering telemetry, and running the "
                "recommendation lifecycle..."
            ):
                summary = run_headless_workflow(
                    base_dir=PROJECT_ROOT,
                    sample_size=int(sample_size),
                    chunk_size=100000,
                    db_path=DATABASE_PATH,
                    seed=int(seed),
                    rollback_one=False,
                    commitment_prevalence=float(prevalence),
                    auto_approve_required=False,
                    load_telemetry=use_telemetry,
                )
            st.session_state["latest_analysis_summary"] = summary
            st.session_state["current_run_recommendation_ids"] = [
                item["recommendation_id"] for item in summary["recommendations"]
            ]
            active_records = _records_for_active_run()
            _emit_analysis_notifications(
                active_records,
                "research",
                str(summary["recommendations"][0]["recommendation_id"])
                if summary["recommendations"] else str(uuid4()),
            )
            st.success(
                f"Analysis completed for {summary['total_vms_processed']:,} VMs. "
                "Recommendations were saved to the local SQLite database."
            )
        except Exception as error:
            st.error(f"Analysis could not be completed: {error}")

    summary = st.session_state.get("latest_analysis_summary")
    if not summary:
        st.info("No analysis run in this session yet.")
        return
    active_records = _records_for_active_run()
    counts = {
        "accepted": sum(row["decision_status"] == "accepted" for row in active_records),
        "do_nothing": sum(row["decision_status"] == "do_nothing" for row in active_records),
        "escalated": sum(row["decision_status"] == "escalate" for row in active_records),
        "authorization_required": sum(row["authorization_required"] for row in active_records),
        "executed": sum(row["execution_status"] == "executed" for row in active_records),
        "monitored": sum(row["simulated_actual_savings"] is not None for row in active_records),
        "rolled_back": sum(row["rollback_status"] == "rolled_back" for row in active_records),
        "execution_failures": sum(
            row["execution_status"] in {"failed", "error"}
            for row in active_records
        ),
    }
    st.subheader("Latest run")
    metrics = [
        ("VMs processed", f"{summary['total_vms_processed']:,}"),
        ("Accepted", f"{counts['accepted']:,}"),
        ("Do nothing", f"{counts['do_nothing']:,}"),
        ("Escalated", f"{counts['escalated']:,}"),
        ("Approval required", f"{counts['authorization_required']:,}"),
        ("Executed (simulated)", f"{counts['executed']:,}"),
        ("Monitored (simulated)", f"{counts['monitored']:,}"),
        ("Rolled back (simulated)", f"{counts['rolled_back']:,}"),
        ("Execution failures", f"{counts['execution_failures']:,}"),
    ]
    for offset in range(0, len(metrics), 3):
        columns = st.columns(3)
        for column, (label, value) in zip(columns, metrics[offset:offset + 3]):
            with column:
                with st.container(border=True):
                    st.metric(label, value)
    estimated_savings = sum(
        float(row.get("estimated_monthly_savings") or 0.0)
        for row in active_records
        if row.get("decision_status") == "accepted"
    )
    monitored_records = [
        row for row in active_records if row.get("simulated_actual_savings") is not None
    ]
    savings_columns = st.columns(2)
    savings_columns[0].metric("Estimated monthly savings", _money(estimated_savings))
    savings_columns[1].metric(
        "Simulated actual monthly savings",
        _money(sum(float(row.get("simulated_actual_savings") or 0.0) for row in monitored_records)),
    )
    st.caption(
        f"Commitment prevalence: {summary['commitment_prevalence']:.0%}; "
        f"synthetic commitments assigned: {summary['committed_vm_count']:,}. "
        "Savings are shown only for accepted recommendations. Execution and monitoring are simulated."
    )
    proposal_summary = summary.get("agent_summary", {}).get("proposal_counts", {})
    if proposal_summary:
        with st.expander("Agent proposal counts"):
            st.json(proposal_summary)
            st.write("Proposal overlap/conflict analysis")
            st.json(summary.get("agent_summary", {}).get("conflict_metrics", {}))
    run_items = summary.get("recommendations", [])
    if run_items:
        st.subheader("Proposal and arbitration detail")
        recommendation_labels = {
            item["recommendation_id"]: (
                f"{item['vm_id']} · "
                f"{_status_label(item['explanation']['structured']['status'])}"
            )
            for item in run_items
        }
        selected_id = st.selectbox(
            "Select a VM to inspect agent proposals and arbitration",
            list(recommendation_labels),
            format_func=lambda item: recommendation_labels[item],
            key="run_proposal_inspection",
        )
        selected_item = next(
            item for item in run_items if item["recommendation_id"] == selected_id
        )
        proposals = selected_item.get("agent_proposals", [])
        if proposals:
            for index, proposal in enumerate(proposals):
                with st.expander(
                    f"{proposal['agent_name']} · {proposal['action_type']} · "
                    f"{_money(proposal['predicted_monthly_savings'])}",
                    expanded=index == 0,
                ):
                    st.write(proposal["rationale"])
                    st.json({
                        "current_configuration": proposal["current_configuration"],
                        "proposed_configuration": proposal["proposed_configuration"],
                        "confidence": proposal["confidence"],
                    })
        else:
            st.info("No agent proposals were generated for this VM.")
        arbitration = selected_item["explanation"]["structured"]
        st.markdown("**Negotiation and arbitration result**")
        st.write(selected_item["explanation"]["text"])
        st.json({
            "decision": arbitration["status"],
            "selected_actions": arbitration["selected_actions"],
            "arbitration_score": arbitration["arbitration_score"],
            "risk_penalty": arbitration["risk_penalty"],
            "rounds_used": arbitration["rounds_used"],
            "reason": arbitration["reason"],
            "competing_plans": arbitration["competing_plans"],
        })


def _show_vm_inspector(records: List[Dict[str, Any]]) -> None:
    st.title("VM Inspector")
    st.caption("Inspect the recommendation, arbitration decision, and simulated lifecycle for one VM.")
    if not records:
        st.info("No recommendation records are available. Run a research analysis first.")
        return
    labels = {
        row["recommendation_id"]:
            f"{row.get('vm_id', 'VM')} · {_status_label(row.get('decision_status', 'unknown'))}"
        for row in records
    }
    recommendation_id = st.selectbox(
        "Select VM / recommendation",
        options=list(labels),
        format_func=lambda item: labels[item],
        key="inspector_recommendation",
    )
    record = get_recommendation(recommendation_id, db_path=DATABASE_PATH)
    if record is None:
        st.warning("Selected recommendation is no longer available.")
        return

    status_columns = st.columns(4)
    for column, label, value in zip(
        status_columns,
        ("VM ID", "Decision", "Authorization", "Execution"),
        (
            str(record["vm_id"]),
            _status_label(record["decision_status"]),
            _status_label(record["authorization_status"]),
            _status_label(record["execution_status"]),
        ),
    ):
        with column:
            with st.container(border=True):
                st.metric(label, value)

    st.subheader("Configuration comparison")
    comparison = _configuration_comparison(record)
    if comparison.empty:
        st.info("No configuration details were persisted for this recommendation.")
    else:
        st.dataframe(comparison, use_container_width=True, hide_index=True)

    st.subheader("Recommendation and arbitration")
    fields = st.columns(5)
    for column, label, value in zip(
        fields,
        ("Action", "Estimated monthly savings", "Confidence", "Risk penalty", "Arbitration score"),
        (
            _action_names(record),
            _money(record["estimated_monthly_savings"]),
            "—" if record["confidence"] is None else f"{record['confidence']:.3f}",
            _money(record["risk_penalty"]),
            "—" if record["arbitration_score"] is None else f"{record['arbitration_score']:.2f}",
        ),
    ):
        column.metric(label, value)
    rounds = st.columns(2)
    rounds[0].metric("Negotiation rounds", str(record["rounds_used"] or "—"))
    rounds[1].metric("Round 2 used", "Yes" if (record["rounds_used"] or 0) > 1 else "No")

    explanation = record.get("explanation_structured") or {}
    with st.container(border=True):
        st.markdown("**Arbitration reasoning**")
        st.write(record.get("explanation_text") or "No explanation text is stored.")
        if explanation.get("validity_reason"):
            st.caption(explanation["validity_reason"])
        if explanation.get("reason"):
            st.caption(explanation["reason"])
    if record["decision_status"] == "escalate":
        st.warning("Human review is required for this escalated recommendation.")
        competing_plans = explanation.get("competing_plans", [])
        if competing_plans:
            st.dataframe(
                pd.DataFrame([
                    {
                        "Actions": ", ".join(plan.get("actions", [])) or "No action",
                        "Estimated savings": _money(plan.get("estimated_monthly_savings")),
                        "Score": plan.get("score"),
                        "Risk penalty": _money(plan.get("risk_penalty")),
                    }
                    for plan in competing_plans
                ]),
                use_container_width=True,
                hide_index=True,
            )
        st.caption(
            f"Score difference: {explanation.get('score_difference', '—')} · "
            f"Score margin: {explanation.get('score_margin_pct', '—')}%"
        )
    with st.expander("Proposal and explanation details"):
        st.json(explanation)

    st.subheader("Authorization and simulated lifecycle")
    lifecycle_columns = st.columns(4)
    lifecycle_columns[0].write(
        f"**Approval required:** {'Yes' if record['authorization_required'] else 'No'}"
    )
    lifecycle_columns[1].write(
        f"**Authorization reasons:** {', '.join(record['authorization_reasons'] or []) or 'None'}"
    )
    lifecycle_columns[2].write(
        f"**Execution:** {_status_label(record['execution_status'])}"
    )
    lifecycle_columns[3].write(
        f"**Rollback:** {_status_label(record['rollback_status'])}"
    )
    authorization_audit = get_authorization_audit(
        recommendation_id, db_path=DATABASE_PATH
    )
    if authorization_audit:
        with st.expander("Authorization audit history", expanded=True):
            st.write(f"Decision: {authorization_audit['decision'].title()}")
            st.write(f"Reviewer: {authorization_audit['reviewer']}")
            st.write(f"Timestamp: {authorization_audit['decided_at']}")
            st.write(f"Comment / rejection reason: {authorization_audit['comment'] or 'None'}")
    monitoring_columns = st.columns(4)
    monitoring_columns[0].metric("Estimated savings", _money(record["estimated_monthly_savings"]))
    monitoring_columns[1].metric(
        "Simulated actual savings", _money(record["simulated_actual_savings"])
    )
    monitoring_columns[2].metric("Variance", _money(record["variance_amount"]))
    monitoring_columns[3].metric("Monitoring status", record["monitoring_status"] or "Not monitored")
    st.caption("Execution, monitoring, and rollback shown here are simulated; no cloud resources are changed.")

    if st.button("Load selected VM CPU time series", key=f"load-cpu-{recommendation_id}"):
        try:
            with st.spinner("Streaming CPU telemetry and retaining only this VM..."):
                cpu_df, metadata = _load_vm_cpu_series(str(PROJECT_ROOT), str(record["vm_id"]))
            if cpu_df is None:
                st.warning(metadata.get("error", "CPU telemetry is unavailable."))
            elif cpu_df.empty:
                st.info("No CPU readings were found for this VM in the available telemetry file.")
            else:
                cpu_df = cpu_df.sort_values("timestamp")
                cpu_df["hours_from_start"] = cpu_df["timestamp"] / 3600.0
                figure = px.line(
                    cpu_df,
                    x="hours_from_start",
                    y=["avgcpu", "maxcpu"],
                    title=f"CPU time series for {record['vm_id']}",
                    labels={"value": "CPU utilization (%)", "hours_from_start": "Hours from trace start"},
                )
                st.plotly_chart(figure, use_container_width=True)
                st.caption(
                    f"{metadata['record_count']:,} filtered readings; "
                    f"{metadata['memory_usage_mb']:.2f} MB retained."
                )
        except Exception as error:
            st.warning(f"Optional CPU time series is unavailable: {error}")


def _show_approval_queue(records: List[Dict[str, Any]]) -> None:
    st.title("Approval Queue")
    from src.notifications.service import record_research_authorization_decision

    st.caption("Review recommendations requiring authorization. Approved accepted recommendations may enter simulated execution; rejected items never execute.")
    records = [
        row for row in _all_recommendations()
        if row.get("authorization_required")
        and row.get("authorization_status") == "pending"
    ]
    pending_records = [
        row for row in records
        if row.get("authorization_required")
        and row.get("authorization_status") == "pending"
    ]
    if not pending_records:
        st.info("There are no recommendations awaiting approval.")
    if pending_records:
        table = pd.DataFrame([
            {
                "VM ID": row["vm_id"],
                "Decision": _status_label(row["decision_status"]),
                "Action": _action_names(row),
                "Estimated Monthly Savings": _money(row["estimated_monthly_savings"]),
                "Risk Penalty": _money(row.get("risk_penalty")),
                "Confidence": row.get("confidence"),
                "Authorization Reasons": ", ".join(row.get("authorization_reasons") or []),
                "Created": row.get("created_at"),
            }
            for row in pending_records
        ])
        st.dataframe(table, use_container_width=True, hide_index=True)
        st.subheader("Recommendation details")
        for row in pending_records:
            with st.expander(
                f"{row['vm_id']} · {_action_names(row)} · "
                f"{_money(row['estimated_monthly_savings'])}"
            ):
                st.dataframe(
                    _configuration_comparison(row),
                    use_container_width=True,
                    hide_index=True,
                )
                st.write(
                    "**Authorization reasons:**",
                    ", ".join(row.get("authorization_reasons") or []) or "None",
                )
                st.write(
                    row.get("explanation_text") or "No explanation text is stored."
                )
                st.caption(
                    f"Risk: {_money(row.get('risk_penalty'))} · "
                    f"Confidence: {row.get('confidence') if row.get('confidence') is not None else 'Not available'}"
                )
        choices = [row["recommendation_id"] for row in pending_records]
        selected = st.selectbox(
            "Select pending recommendation",
            choices,
            format_func=lambda rid: next(
                f"{row['vm_id']} · {_money(row['estimated_monthly_savings'])}"
                for row in pending_records if row["recommendation_id"] == rid
            ),
            key="approval_recommendation",
        )
        selected_record = next(
            row for row in pending_records if row["recommendation_id"] == selected
        )
        with st.container(border=True):
            st.markdown(
                f"**{selected_record['vm_id']} · {_action_names(selected_record)} · "
                f"{_status_label(selected_record['decision_status'])}**"
            )
            st.dataframe(
                _configuration_comparison(selected_record),
                use_container_width=True,
                hide_index=True,
            )
            details = st.columns(4)
            details[0].metric(
                "Estimated monthly savings",
                _money(selected_record.get("estimated_monthly_savings")),
            )
            details[1].metric("Risk penalty", _money(selected_record.get("risk_penalty")))
            details[2].metric(
                "Confidence",
                "—" if selected_record.get("confidence") is None
                else f"{selected_record['confidence']:.3f}",
            )
            details[3].metric(
                "Arbitration score",
                "—" if selected_record.get("arbitration_score") is None
                else f"{selected_record['arbitration_score']:.2f}",
            )
            st.write(
                "**Authorization reasons:**",
                ", ".join(selected_record.get("authorization_reasons") or []) or "None",
            )
            st.write(
                selected_record.get("explanation_text") or "No explanation text is stored."
            )
            reviewer = st.text_input(
                "Reviewer identity",
                value=os.environ.get("USERNAME") or getpass.getuser(),
                key=f"research_reviewer_{selected}",
            )
            approval_comment = st.text_area(
                "Approval comment (optional)", key=f"research_approval_comment_{selected}"
            )
            rejection_reason = st.text_area(
                "Rejection reason (required to reject)",
                key=f"research_rejection_reason_{selected}",
            )
            approve_col, reject_col = st.columns(2)
            if approve_col.button("Approve", type="primary", key=f"approve_{selected}"):
                try:
                    audit = record_research_authorization_decision(
                        selected,
                        "approved",
                        reviewer,
                        approval_comment,
                        db_path=DATABASE_PATH,
                    )
                    if audit.get("notification_error"):
                        st.warning(audit["notification_error"])
                    record = get_recommendation(selected, db_path=DATABASE_PATH)
                    if record["decision_status"] == "accepted":
                        execution = execute_recommendation(
                            record,
                            {
                                "authorization_required": True,
                                "authorization_status": "approved",
                            },
                            db_path=DATABASE_PATH,
                        )
                        if execution["execution_status"] == "executed":
                            monitor_recommendation(record, db_path=DATABASE_PATH)
                            _emit_notification(
                                event_type="simulated_execution_completed",
                                recommendation_id=selected,
                                source_mode="research",
                                message=(
                                    f"Simulated execution completed for VM {record['vm_id']}. "
                                    "No cloud operation was performed."
                                ),
                            )
                        outcome = f"simulated execution status: {execution['execution_status']}"
                    else:
                        outcome = (
                            "approval recorded; arbitration escalation remains unresolved "
                            "and no simulated execution was performed"
                        )
                    st.success(f"Approval recorded; {outcome}.")
                    st.rerun()
                except Exception as error:
                    st.error(f"Unable to approve this recommendation: {error}")
            if reject_col.button("Reject", key=f"reject_{selected}"):
                if not rejection_reason.strip():
                    st.error("Enter a rejection reason before rejecting.")
                else:
                    try:
                        audit = record_research_authorization_decision(
                            selected,
                            "rejected",
                            reviewer,
                            rejection_reason,
                            db_path=DATABASE_PATH,
                        )
                        if audit.get("notification_error"):
                            st.warning(audit["notification_error"])
                        record = get_recommendation(selected, db_path=DATABASE_PATH)
                        execution = execute_recommendation(
                            record,
                            {
                                "authorization_required": True,
                                "authorization_status": "rejected",
                            },
                            db_path=DATABASE_PATH,
                        )
                        st.success(
                            f"Rejection recorded. Execution status: {execution['execution_status']}."
                        )
                        st.rerun()
                    except Exception as error:
                        st.error(f"Unable to reject this recommendation: {error}")

    escalations = [
        row for row in _all_recommendations()
        if row.get("decision_status") == "escalate"
        and row.get("authorization_status") in {"approved", "rejected"}
    ]
    if escalations:
        st.subheader("Escalations still unresolved")
        for record in escalations[:100]:
            audit = get_authorization_audit(
                record["recommendation_id"], db_path=DATABASE_PATH
            )
            st.warning(
                f"VM {record['vm_id']} remains escalated for arbitration review. "
                f"Authorization is {record['authorization_status']}; this does not resolve "
                "the competing-plan decision or authorize simulated execution."
            )
            if audit:
                st.caption(
                    f"Reviewed by {audit['reviewer']} on {audit['decided_at']}. "
                    f"Comment: {audit['comment'] or 'None'}"
                )


def _show_execution_monitoring(records: List[Dict[str, Any]]) -> None:
    st.title("Execution & Monitoring")
    st.caption("Simulated lifecycle records only. No real cloud execution, monitoring, or rollback is performed.")
    records = _all_recommendations()
    counts = {
        "Executed": sum(row["execution_status"] == "executed" for row in records),
        "Pending": sum(row["execution_status"] == "pending_approval" for row in records),
        "Not Executed": sum(row["execution_status"] == "not_executed" for row in records),
        "Rolled Back": sum(row["rollback_status"] == "rolled_back" for row in records),
        "Execution Failures": sum(
            row["execution_status"] in {"failed", "error"}
            for row in records
        ),
        "Monitored": sum(row["simulated_actual_savings"] is not None for row in records),
    }
    columns = st.columns(6)
    for column, (label, value) in zip(columns, counts.items()):
        column.metric(label, f"{value:,}")
    monitored_records = [
        row for row in records
        if row.get("simulated_actual_savings") is not None
    ]
    if monitored_records:
        savings_frame = pd.DataFrame([
            {
                "VM ID": row["vm_id"],
                "Estimated monthly savings": row["estimated_monthly_savings"] or 0.0,
                "Simulated actual savings": row["simulated_actual_savings"] or 0.0,
            }
            for row in monitored_records
        ])
        melted = savings_frame.melt(
            id_vars="VM ID",
            var_name="Savings type",
            value_name="Monthly savings ($)",
        )
        st.plotly_chart(
            px.bar(
                melted,
                x="VM ID",
                y="Monthly savings ($)",
                color="Savings type",
                barmode="group",
                title="Estimated vs simulated actual monthly savings",
            ),
            use_container_width=True,
        )
        st.dataframe(
            pd.DataFrame([
                {
                    "VM ID": row["vm_id"],
                    "Execution Status": row["execution_status"],
                    "Estimated Savings": _money(row["estimated_monthly_savings"]),
                    "Simulated Actual Savings": _money(row["simulated_actual_savings"]),
                    "Variance": _money(row["variance_amount"]),
                    "Monitoring Status": row["monitoring_status"],
                    "Rollback Status": row["rollback_status"],
                }
                for row in records
            ]),
            use_container_width=True,
            hide_index=True,
        )
    else:
        st.info("No monitoring records yet. Approve or run an eligible simulated recommendation.")

    rollback_candidates = [
        row for row in records if row.get("execution_status") == "executed"
    ]
    if not rollback_candidates:
        st.info("No currently executed recommendation is available for rollback.")
        return
    selected = st.selectbox(
        "Select executed recommendation to roll back",
        [row["recommendation_id"] for row in rollback_candidates],
        format_func=lambda rid: next(
            f"{row['vm_id']} · {_action_names(row)}"
            for row in rollback_candidates if row["recommendation_id"] == rid
        ),
        key="rollback_selection",
    )
    reason = st.text_input("Rollback reason", value="Operator requested simulated rollback")
    if st.button("↩ Roll Back"):
        try:
            record = get_recommendation(selected, db_path=DATABASE_PATH)
            rollback = rollback_recommendation(
                record, reason=reason, db_path=DATABASE_PATH
            )
            _emit_notification(
                event_type="simulated_rollback_triggered",
                recommendation_id=selected,
                source_mode="research",
                message=(
                    f"Simulated rollback triggered for VM {record['vm_id']}. "
                    f"Previous configuration restored. Reason: {rollback['rollback_reason']}."
                ),
            )
            st.success("Simulated rollback completed; previous configuration was restored.")
            st.rerun()
        except Exception as error:
            st.error(f"Rollback could not be completed: {error}")


def _show_evaluation() -> None:
    st.title("Research Evaluation")
    st.caption("Saved B1, B2, and Full Negotiator results; this page does not rerun the 50K evaluation.")
    report = _read_evaluation_report(str(REPORT_PATH))
    scenarios = _scenario_from_report(report)
    if not scenarios:
        st.warning(f"Saved evaluation report is not available at {REPORT_PATH}.")
        return
    prevalence = st.selectbox("Commitment prevalence", sorted(scenarios), format_func=lambda value: f"{value}%")
    scenario = scenarios[prevalence]
    methods = ["B1", "B2", "Full"]
    metric_names = [
        "Accepted / acted-on", "Do nothing", "Escalated",
        "Estimated monthly savings", "Constraint violations",
        "Round-1 rejections", "Round-2 recoveries",
    ]
    rows = []
    for metric in metric_names:
        values = scenario.get(metric)
        if values:
            rows.append({"Metric": metric, **values})
    if not rows:
        st.warning("The selected saved evaluation scenario has no comparison table.")
        return
    st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
    st.caption(
        "B1 is the savings-only single-proposal baseline; B2 filters proposals against hard "
        "constraints; Full performs risk-aware negotiation and arbitration. Full may intentionally "
        "accept fewer VMs than B2 and does not necessarily have the highest estimated savings."
    )
    chart_metrics = [
        ("Estimated monthly savings", "Estimated monthly savings by method"),
        ("Accepted / acted-on", "Acted-on VMs by method"),
        ("Constraint violations", "Hard-constraint violations by method"),
    ]
    chart_cols = st.columns(3)
    for column, (metric, title) in zip(chart_cols, chart_metrics):
        values = scenario.get(metric, {})
        chart_frame = pd.DataFrame(
            [{"Method": method, "Value": _numeric_metric(values.get(method, "0"))} for method in methods]
        )
        column.plotly_chart(
            _style_figure(px.bar(
                chart_frame,
                x="Method",
                y="Value",
                title=title,
                color="Method",
                color_discrete_sequence=["#2878C8", "#526983", "#12233F"],
            )),
            use_container_width=True,
            config={"displayModeBar": False, "responsive": True},
        )

    impact_rows = []
    full_distribution_rows = []
    for scenario_pct, metrics in sorted(scenarios.items()):
        savings_row = metrics.get("Estimated monthly savings", {})
        acted_row = metrics.get("Accepted / acted-on", {})
        if "Full" in savings_row:
            impact_rows.append({
                "Commitment prevalence": f"{scenario_pct}%",
                "Estimated monthly savings": _numeric_metric(savings_row["Full"]),
                "Acted-on VMs": _numeric_metric(acted_row.get("Full", "0")),
            })
        if scenario_pct == prevalence:
            for label, metric in (
                ("Accepted", "Accepted / acted-on"),
                ("Do Nothing", "Do nothing"),
                ("Escalated", "Escalated"),
            ):
                full_distribution_rows.append({
                    "Decision": label,
                    "VMs": _numeric_metric(metrics.get(metric, {}).get("Full", "0")),
                })
    if impact_rows:
        impact_frame = pd.DataFrame(impact_rows)
        left, right = st.columns(2)
        left.plotly_chart(
            _style_figure(px.line(
                impact_frame,
                x="Commitment prevalence",
                y="Estimated monthly savings",
                markers=True,
                title="Commitment prevalence impact on Full estimated savings",
                color_discrete_sequence=["#2878C8"],
            )),
            use_container_width=True,
            config={"displayModeBar": False, "responsive": True},
        )
        right.plotly_chart(
            _style_figure(px.bar(
                impact_frame,
                x="Commitment prevalence",
                y="Acted-on VMs",
                title="Commitment prevalence impact on Full decisions",
                color_discrete_sequence=["#526983"],
            )),
            use_container_width=True,
            config={"displayModeBar": False, "responsive": True},
        )
    if full_distribution_rows:
        st.plotly_chart(
            _style_figure(px.pie(
                pd.DataFrame(full_distribution_rows),
                names="Decision",
                values="VMs",
                hole=0.5,
                title=f"Full decision distribution — {prevalence}% commitments",
                color="Decision",
                color_discrete_map={
                    "Accepted": "#2878C8",
                    "Do Nothing": "#A7B2C0",
                    "Escalated": "#D9912B",
                },
            )),
            use_container_width=True,
            config={"displayModeBar": False, "responsive": True},
        )
    with st.expander("Saved research report and methodology"):
        st.markdown(report)


def run_dashboard() -> None:
    st.set_page_config(
        page_title="AI Cloud Waste Negotiator",
        layout="wide",
    )
    st.markdown(
        """
        <style>
        :root {
            --navy: #10233f;
            --blue: #2878c8;
            --ink: #1d2b3f;
            --muted: #64748b;
            --canvas: #f4f7fb;
            --border: #dce4ee;
        }
        [data-testid="stAppViewContainer"] {background: var(--canvas);}
        [data-testid="stSidebar"] {
            background: var(--navy);
            border-right: 1px solid #203957;
        }
        [data-testid="stSidebar"] [data-testid="stMarkdownContainer"],
        [data-testid="stSidebar"] label,
        [data-testid="stSidebar"] p,
        [data-testid="stSidebar"] span {color: #e7eef8;}
        [data-testid="stSidebar"] [data-testid="stRadio"] label {
            border-radius: 6px;
            padding: .35rem .45rem;
        }
        [data-testid="stSidebar"] [data-testid="stRadio"] label:hover {
            background: #1a3658;
        }
        .block-container {max-width: 1440px; padding: 2rem 2rem 3rem;}
        h1, h2, h3 {color: var(--ink); letter-spacing: -.02em;}
        [data-testid="stCaptionContainer"] p {color: var(--muted);}
        [data-testid="stMetric"] {
            background: #fff;
            border: 1px solid var(--border);
            padding: .85rem 1rem;
            border-radius: 10px;
            box-shadow: 0 1px 2px rgba(16, 35, 63, .04);
        }
        [data-testid="stDataFrame"] {
            border: 1px solid var(--border);
            border-radius: 8px;
        }
        div.stButton > button, div.stFormSubmitButton > button {
            border-radius: 7px;
            font-weight: 600;
        }
        div.stButton > button[kind="primary"],
        div.stFormSubmitButton > button[kind="primary"] {
            background: var(--blue);
            border-color: var(--blue);
        }
        @media (max-width: 800px) {
            .block-container {padding: 1rem .75rem 2rem;}
        }
        </style>
        """,
        unsafe_allow_html=True,
    )
    st.sidebar.title("Cloud Waste Negotiator")
    mode = st.sidebar.radio(
        "Operating mode",
        ["Research Mode", "Live Cloud Mode"],
        help="Live Cloud Mode discovers GCP resources and analyzes them without cloud mutations.",
        key="operating_mode",
    )
    st.sidebar.caption(
        "Research workflows use local Azure dataset files and simulated execution."
        if mode == "Research Mode"
        else "Google Cloud · read-only discovery and analysis · no resource changes."
    )
    try:
        from src.notifications.store import unread_notification_count

        unread = unread_notification_count(
            source_mode="research" if mode == "Research Mode" else "live"
        )
        st.sidebar.caption(f"Unread notifications: {unread}")
    except Exception as error:
        st.sidebar.caption(f"Notification count unavailable: {error}")
    page = st.sidebar.radio(
        "Navigation",
        [
            "Overview",
            "Cloud Accounts",
            "Run Analysis",
            "VM Inspector",
            "Approval Queue",
            "Notifications",
            "Execution & Monitoring",
            "Research Evaluation",
        ],
        key="dashboard_navigation",
    )

    if mode == "Live Cloud Mode":
        if page == "Cloud Accounts":
            _show_cloud_accounts()
        elif page == "Overview":
            _show_live_overview()
        elif page == "Run Analysis":
            _show_live_analysis()
        elif page == "VM Inspector":
            _show_live_inspector()
        elif page == "Approval Queue":
            _show_live_approval_queue()
        elif page == "Notifications":
            _show_notifications(mode)
        elif page == "Execution & Monitoring":
            st.title(page)
            st.info(
                "Live execution, simulated execution, monitoring workers, and rollback are "
                "not available in Live Cloud Mode."
            )
            st.caption("No GCP mutations or live recommendation execution can be initiated.")
        elif page == "Research Evaluation":
            st.title(page)
            st.info("Research evaluation data is intentionally hidden in Live Cloud Mode.")
            st.caption("Switch to Research Mode to view B1, B2, and Full experiment results.")
        else:
            st.title(page)
            st.info("This page is not available in Live Cloud Mode.")
        return

    records = _records_for_active_run()
    if page == "Overview":
        _show_overview(records)
    elif page == "Cloud Accounts":
        _render_setup_placeholder(
            "Cloud Accounts",
            "Google Cloud project and credential management are planned for a later phase.",
        )
    elif page == "Run Analysis":
        _show_run_analysis()
    elif page == "VM Inspector":
        _show_vm_inspector(records)
    elif page == "Approval Queue":
        _show_approval_queue(records)
    elif page == "Notifications":
        _show_notifications(mode)
    elif page == "Execution & Monitoring":
        _show_execution_monitoring(records)
    elif page == "Research Evaluation":
        _show_evaluation()
