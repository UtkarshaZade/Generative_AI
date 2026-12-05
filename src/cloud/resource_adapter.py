"""Convert GCE metadata and real telemetry to the existing proposal input schema."""

from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional

import pandas as pd


@dataclass(frozen=True)
class GCPPricingModel:
    """Explicit user-supplied blended GCP compute rate assumptions."""

    hourly_vcpu_rate: float
    hourly_gb_ram_rate: float
    label: str = "User-configured GCP estimate (compute only; excludes disks, network, tax)"

    def __post_init__(self) -> None:
        if self.hourly_vcpu_rate < 0 or self.hourly_gb_ram_rate < 0:
            raise ValueError("Configured GCP rates cannot be negative.")
        if self.hourly_vcpu_rate + self.hourly_gb_ram_rate <= 0:
            raise ValueError("At least one configured GCP rate must be positive.")

    def hourly_cost(self, vcpus: float, memory_gb: float) -> float:
        return round(
            vcpus * self.hourly_vcpu_rate + memory_gb * self.hourly_gb_ram_rate, 6
        )

    def monthly_cost(self, vcpus: float, memory_gb: float) -> float:
        return round(self.hourly_cost(vcpus, memory_gb) * 730.0, 2)


def adapt_gce_resource(
    resource: Mapping[str, Any],
    telemetry: Mapping[str, Any],
    *,
    workload_policy: Optional[Mapping[str, Any]] = None,
    pricing_model: Optional[GCPPricingModel] = None,
) -> Dict[str, Any]:
    """Build the existing agents' input fields without inventing policy or telemetry."""
    readings = list(telemetry.get("readings") or [])
    cpu_values = [float(point["avgcpu"]) for point in readings]
    span_hours = (
        (float(readings[-1]["timestamp"]) - float(readings[0]["timestamp"])) / 3600.0
        if len(readings) >= 2
        else 0.0
    )
    vcpus = resource.get("vcpus")
    memory_gb = resource.get("memory_gb")
    policy = dict(workload_policy or {})
    return {
        "vmid": str(resource["instance_id"]),
        "vmcategory": str(policy.get("vmcategory", "Unknown")),
        "existing_commitment": str(policy.get("existing_commitment", "unknown")),
        "vmcorecountbucket": str(vcpus) if vcpus is not None else "",
        "vmmemorybucket": str(round(float(memory_gb))) if memory_gb is not None else "",
        "avgcpu": round(sum(cpu_values) / len(cpu_values), 3) if cpu_values else None,
        "maxcpu": round(max(cpu_values), 3) if cpu_values else None,
        "p95maxcpu": (
            round(float(pd.Series(cpu_values).quantile(0.95)), 3) if cpu_values else None
        ),
        "lifetime": round(span_hours, 2),
        "scheduling_eligible": (
            telemetry.get("status") == "available"
            and span_hours >= 48.0
            and policy.get("vmcategory") == "Delay-insensitive"
            and policy.get("existing_commitment") in {"none", "1yr_reserved", "3yr_reserved"}
        ),
        "telemetry_status": str(telemetry.get("status", "missing")),
        "telemetry_observed_hours": round(span_hours, 2),
        "pricing_model": pricing_model.label if pricing_model else None,
        "estimated_monthly_compute_cost": (
            pricing_model.monthly_cost(float(vcpus), float(memory_gb))
            if pricing_model and vcpus is not None and memory_gb is not None
            else None
        ),
        "pricing_available": bool(
            pricing_model and vcpus is not None and memory_gb is not None
        ),
        "resource": dict(resource),
    }


def to_agent_data_frame(adapted: Mapping[str, Any]) -> pd.DataFrame:
    """Return one row using the existing agents' expected column names."""
    return pd.DataFrame(
        [
            {
                key: adapted.get(key)
                for key in (
                    "vmid", "vmcategory", "existing_commitment", "vmcorecountbucket",
                    "vmmemorybucket", "avgcpu", "maxcpu", "p95maxcpu", "lifetime",
                    "scheduling_eligible",
                )
            }
        ]
    )
