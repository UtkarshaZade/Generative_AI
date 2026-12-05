from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import google.auth
import pytest

from src.cloud.gce_client import GCEClient, GCPConnectionError
from src.cloud.gce_client import _RestComputeClient
from src.cloud.live_analysis import analyze_live_resources
from src.cloud.live_store import list_live_recommendations
from src.cloud.monitoring_client import MonitoringClient
from src.cloud.resource_adapter import GCPPricingModel, adapt_gce_resource


class FakeComputeClient:
    def __init__(self, response=None, error=None):
        self.response = response if response is not None else []
        self.error = error
        self.calls = []

    def aggregated_list(self, **kwargs):
        self.calls.append(("aggregated_list", kwargs))
        if self.error:
            raise self.error
        return self.response


class FakeMachineTypesClient:
    def __init__(self, machine):
        self.machine = machine
        self.calls = []

    def get(self, **kwargs):
        self.calls.append(kwargs)
        return self.machine


def test_gce_connection_validates_adc_and_project_access():
    compute = FakeComputeClient()
    client = GCEClient(
        "sample-project",
        compute_client=compute,
        machine_types_client=FakeMachineTypesClient(None),
        credentials=object(),
    )

    status = client.connect()

    assert status["status"] == "connected"
    assert status["project_id"] == "sample-project"
    assert compute.calls == [("aggregated_list", {"project": "sample-project"})]


def test_invalid_adc_is_reported_without_exposing_credentials(monkeypatch):
    def fail_adc(**_kwargs):
        raise google.auth.exceptions.DefaultCredentialsError("ADC is unavailable")

    monkeypatch.setattr(google.auth, "default", fail_adc)
    client = GCEClient(
        "sample-project",
        compute_client=FakeComputeClient(),
        machine_types_client=FakeMachineTypesClient(None),
    )

    with pytest.raises(GCPConnectionError, match="ADC is unavailable"):
        client.connect()


def test_insufficient_compute_permission_is_reported():
    client = GCEClient(
        "sample-project",
        compute_client=FakeComputeClient(error=PermissionError("permission denied")),
        machine_types_client=FakeMachineTypesClient(None),
        credentials=object(),
    )

    with pytest.raises(GCPConnectionError, match="permission denied"):
        client.connect()


def test_rest_fallback_uses_only_read_requests():
    class Response:
        def __init__(self, payload):
            self.payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self.payload

    instance = {
        "id": "456",
        "name": "worker",
        "zone": "https://compute.googleapis.com/compute/v1/projects/p/zones/us-central1-a",
        "machineType": "https://compute.googleapis.com/compute/v1/projects/p/zones/us-central1-a/machineTypes/e2-medium",
        "status": "RUNNING",
    }

    class Session:
        def __init__(self):
            self.calls = []

        def get(self, url, **kwargs):
            self.calls.append((url, kwargs))
            if "aggregated/instances" in url:
                return Response({"items": {"zones/us-central1-a": {"instances": [instance]}}})
            return Response({"guestCpus": 2, "memoryMb": 4096})

    rest = object.__new__(_RestComputeClient)
    rest._session = Session()

    scoped = rest.aggregated_list(project="sample-project")
    instance_data = scoped[0][1].instances[0]
    shape = rest.get(
        project="sample-project", zone="us-central1-a", machine_type="e2-medium"
    )

    assert instance_data.name == "worker"
    assert shape.guest_cpus == 2
    assert shape.memory_mb == 4096
    assert all(url.startswith("https://compute.googleapis.com/") for url, _ in rest._session.calls)


def test_discovery_flattens_instances_and_reads_machine_shape():
    instance = SimpleNamespace(
        id=123,
        name="worker-a",
        zone="https://compute.googleapis.com/compute/v1/projects/p/zones/us-central1-a",
        machine_type="https://compute.googleapis.com/compute/v1/projects/p/zones/us-central1-a/machineTypes/e2-medium",
        status="RUNNING",
        creation_timestamp="2025-01-01T00:00:00Z",
        labels={"team": "finops"},
    )
    response = SimpleNamespace(instances=[instance], unreachables=[])
    compute = FakeComputeClient([("zones/us-central1-a", response)])
    machine_types = FakeMachineTypesClient(
        SimpleNamespace(guest_cpus=2, memory_mb=4096)
    )
    client = GCEClient(
        "sample-project",
        compute_client=compute,
        machine_types_client=machine_types,
        credentials=object(),
    )

    instances, warnings = client.discover_instances()

    assert warnings == []
    assert instances[0]["instance_id"] == "123"
    assert instances[0]["zone"] == "us-central1-a"
    assert instances[0]["machine_type"] == "e2-medium"
    assert instances[0]["vcpus"] == 2
    assert instances[0]["memory_gb"] == 4
    assert instances[0]["labels"] == {"team": "finops"}


def test_monitoring_returns_real_percentages_and_explicit_missing():
    point = SimpleNamespace(
        interval=SimpleNamespace(end_time=datetime.now(timezone.utc)),
        value=SimpleNamespace(double_value=0.42),
    )
    series = SimpleNamespace(points=[point])

    available = MonitoringClient("sample-project", client=SimpleNamespace(
        list_time_series=lambda **_kwargs: [series]
    )).get_cpu_utilization("123", "us-central1-a", 24)
    missing = MonitoringClient("sample-project", client=SimpleNamespace(
        list_time_series=lambda **_kwargs: []
    )).get_cpu_utilization("123", "us-central1-a", 48)

    assert available["status"] == "available"
    assert available["readings"][0]["avgcpu"] == pytest.approx(42.0)
    assert missing["status"] == "missing"
    assert missing["readings"] == []


def test_adapter_does_not_infer_workload_or_zero_fill_missing_telemetry():
    adapted = adapt_gce_resource(
        {"instance_id": "123", "name": "worker", "vcpus": 2, "memory_gb": 4},
        {"status": "missing", "readings": []},
        pricing_model=GCPPricingModel(0.03, 0.004),
    )

    assert adapted["vmcategory"] == "Unknown"
    assert adapted["existing_commitment"] == "unknown"
    assert adapted["avgcpu"] is None
    assert adapted["maxcpu"] is None
    assert adapted["scheduling_eligible"] is False
    assert adapted["estimated_monthly_compute_cost"] == pytest.approx(55.48)


def test_gcp_analysis_suppresses_missing_pricing_and_unsupported_actions(tmp_path):
    resource = {
        "instance_id": "123",
        "name": "worker",
        "project_id": "sample-project",
        "zone": "us-central1-a",
        "machine_type": "e2-medium",
        "vcpus": 2,
        "memory_gb": 4.0,
    }
    no_price = analyze_live_resources(
        "sample-project",
        [resource],
        {"123": {"status": "missing", "readings": []}},
        pricing_model=None,
        workload_policies={"123": {"vmcategory": "Delay-insensitive", "existing_commitment": "none"}},
        db_path=tmp_path / "live.db",
    )
    priced = analyze_live_resources(
        "sample-project",
        [resource],
        {"123": {"status": "missing", "readings": []}},
        pricing_model=GCPPricingModel(0.03, 0.004),
        workload_policies={"123": {"vmcategory": "Delay-insensitive", "existing_commitment": "none"}},
        db_path=tmp_path / "live.db",
    )

    assert any("pricing model" in row["reason"] for row in no_price["suppressed"])
    assert priced["recommendation_ids"]
    assert any("rightsizing and Spot/Reserved" in row["reason"] for row in priced["suppressed"])
    record = list_live_recommendations("sample-project", db_path=tmp_path / "live.db")[0]
    assert record["chosen_actions"] == []
    assert record["explanation"]["reason_code"] == "no_valid_proposal"
    assert not (tmp_path / "research.db").exists()


def test_live_analysis_requires_explicit_supported_workload_and_commitment_policy(tmp_path):
    resource = {
        "instance_id": "234",
        "name": "worker",
        "project_id": "sample-project",
        "zone": "us-central1-a",
        "machine_type": "e2-medium",
        "vcpus": 2,
        "memory_gb": 4.0,
    }
    outcome = analyze_live_resources(
        "sample-project",
        [resource],
        {"234": {"status": "missing", "readings": []}},
        pricing_model=GCPPricingModel(0.03, 0.004),
        workload_policies={"234": {"vmcategory": "inferred", "existing_commitment": "unknown"}},
        db_path=tmp_path / "live.db",
    )

    assert outcome["recommendation_ids"] == []
    assert any("explicit workload category" in row["reason"] for row in outcome["suppressed"])
    assert not (tmp_path / "live.db").exists()


def test_live_store_is_separate_and_never_uses_execution_records(tmp_path):
    resource = {
        "instance_id": "456",
        "name": "vm",
        "project_id": "sample-project",
        "zone": "us-central1-a",
        "machine_type": "e2-small",
        "vcpus": 2,
        "memory_gb": 2.0,
    }
    live_db = tmp_path / "live.db"
    result = analyze_live_resources(
        "sample-project",
        [resource],
        {"456": {"status": "missing", "readings": []}},
        pricing_model=GCPPricingModel(0.03, 0.004),
        workload_policies={"456": {"vmcategory": "Unknown", "existing_commitment": "none"}},
        db_path=live_db,
    )
    records = list_live_recommendations("sample-project", db_path=live_db)

    assert len(result["recommendation_ids"]) == len(records) == 1
    assert records[0]["status"] == "do_nothing"
    assert records[0]["authorization_status"] == "not_required"
    assert "execution" not in records[0]
    import sqlite3

    with sqlite3.connect(live_db) as connection:
        table_names = {
            row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
    assert table_names == {"live_recommendations", "live_authorization_audit"}


def test_scheduling_proposal_uses_only_configured_gcp_rates(tmp_path):
    resource = {
        "instance_id": "789",
        "name": "worker",
        "project_id": "sample-project",
        "zone": "us-central1-a",
        "machine_type": "e2-medium",
        "vcpus": 2,
        "memory_gb": 4.0,
    }
    readings = [
        {
            "timestamp": index * 300,
            "avgcpu": 5.0 if (index * 300 // 3600) % 24 < 8 else 35.0,
        }
        for index in range(600)
    ]

    outcome = analyze_live_resources(
        "sample-project",
        [resource],
        {"789": {"status": "available", "readings": readings}},
        pricing_model=GCPPricingModel(0.03, 0.004),
        workload_policies={
            "789": {"vmcategory": "Delay-insensitive", "existing_commitment": "none"}
        },
        db_path=tmp_path / "live.db",
    )
    record = list_live_recommendations("sample-project", db_path=tmp_path / "live.db")[0]
    chosen_proposal = record["explanation"]["proposed_configurations"][0]["configuration"]

    assert outcome["recommendation_ids"]
    assert record["status"] == "accepted"
    assert record["chosen_actions"] == ["SCHEDULE_OFF_PEAK_PAUSE"]
    assert record["estimated_monthly_savings"] == pytest.approx(
        0.076 * (8 * 730 / 24), abs=0.01
    )
    assert "Azure" not in str(chosen_proposal)
    assert "GCP" in chosen_proposal["pricing_assumptions"]
