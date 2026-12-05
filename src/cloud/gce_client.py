"""Read-only Compute Engine discovery using Application Default Credentials."""

import re
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple


class GCPConnectionError(RuntimeError):
    """A safe, user-presentable GCP authentication or API access error."""


def _safe_error(error: Exception) -> str:
    message = re.sub(r"(?i)bearer\s+\S+", "Bearer [redacted]", str(error))
    message = re.sub(r"(?i)access_token[=:]\s*[^&\s]+", "access_token=[redacted]", message)
    return f"{type(error).__name__}: {message}"


class GCEClient:
    """Discovers GCE resources; this client intentionally exposes no mutations."""

    def __init__(
        self,
        project_id: str,
        *,
        compute_client: Any = None,
        machine_types_client: Any = None,
        credentials: Any = None,
    ) -> None:
        if not project_id or not project_id.strip():
            raise ValueError("A Google Cloud project ID is required.")
        self.project_id = project_id.strip()
        self._compute_client = compute_client
        self._machine_types_client = machine_types_client
        self._credentials = credentials

    def connect(self) -> Dict[str, str]:
        """Validate ADC, then verify project access with a read-only list call."""
        try:
            if self._credentials is None:
                import google.auth
                from google.auth.transport.requests import Request

                self._credentials, _ = google.auth.default(
                    scopes=["https://www.googleapis.com/auth/cloud-platform.read-only"]
                )
                self._credentials.refresh(Request())
            self._ensure_clients()
            iterator = self._compute_client.aggregated_list(project=self.project_id)
            next(iter(iterator), None)
            return {
                "status": "connected",
                "project_id": self.project_id,
                "authentication": "Application Default Credentials",
                "api_status": "Compute Engine project access verified",
            }
        except Exception as error:
            raise GCPConnectionError(
                f"Unable to validate Google Cloud access for project "
                f"'{self.project_id}'. {_safe_error(error)}"
            ) from error

    def discover_instances(self) -> Tuple[List[Dict[str, Any]], List[str]]:
        """List instances in all zones and enrich them with machine shape metadata."""
        self._ensure_credentials_and_clients()
        instances: List[Dict[str, Any]] = []
        warnings: List[str] = []
        machine_shapes: Dict[Tuple[str, str], Tuple[Optional[int], Optional[float]]] = {}
        try:
            for scope, response in self._compute_client.aggregated_list(
                project=self.project_id
            ):
                for item in getattr(response, "instances", []) or []:
                    zone = str(getattr(item, "zone", "")).rsplit("/", 1)[-1]
                    machine_type = str(getattr(item, "machine_type", "")).rsplit("/", 1)[-1]
                    shape_key = (zone, machine_type)
                    if shape_key not in machine_shapes:
                        try:
                            machine = self._machine_types_client.get(
                                project=self.project_id,
                                zone=zone,
                                machine_type=machine_type,
                            )
                            machine_shapes[shape_key] = (
                                int(machine.guest_cpus),
                                float(machine.memory_mb) / 1024.0,
                            )
                        except Exception as error:
                            machine_shapes[shape_key] = (None, None)
                            warnings.append(
                                f"Machine shape unavailable for {getattr(item, 'name', 'unknown')}: "
                                f"{_safe_error(error)}"
                            )
                    vcpus, memory_gb = machine_shapes[shape_key]

                    status = str(getattr(item, "status", "UNKNOWN")).lower()
                    instances.append(
                        {
                            "instance_id": str(getattr(item, "id", "")),
                            "name": str(getattr(item, "name", "")),
                            "project_id": self.project_id,
                            "zone": zone,
                            "machine_type": machine_type,
                            "status": status,
                            "vcpus": vcpus,
                            "memory_gb": memory_gb,
                            "creation_timestamp": str(
                                getattr(item, "creation_timestamp", "") or ""
                            ),
                            "labels": dict(getattr(item, "labels", {}) or {}),
                        }
                    )
                for error in getattr(response, "unreachables", []) or []:
                    warnings.append(f"Zone {scope} could not be listed: {error}")
                for warning in getattr(response, "warnings", []) or []:
                    warnings.append(f"Zone {scope}: {warning}")
        except Exception as error:
            raise GCPConnectionError(
                f"Unable to list Compute Engine instances in project "
                f"'{self.project_id}'. {_safe_error(error)}"
            ) from error
        return instances, warnings

    def _ensure_credentials_and_clients(self) -> None:
        if self._credentials is None:
            self.connect()
        else:
            self._ensure_clients()

    def _ensure_clients(self) -> None:
        if self._compute_client is None or self._machine_types_client is None:
            try:
                from google.cloud import compute_v1

                self._compute_client = self._compute_client or compute_v1.InstancesClient(
                    credentials=self._credentials
                )
                self._machine_types_client = (
                    self._machine_types_client
                    or compute_v1.MachineTypesClient(credentials=self._credentials)
                )
            except ImportError:
                if self._credentials is None:
                    import google.auth

                    self._credentials, _ = google.auth.default(
                        scopes=["https://www.googleapis.com/auth/cloud-platform.read-only"]
                    )
                rest_client = _RestComputeClient(self._credentials)
                self._compute_client = self._compute_client or rest_client
                self._machine_types_client = (
                    self._machine_types_client or rest_client
                )
            except Exception as error:
                raise GCPConnectionError(
                    f"Unable to initialize the Compute Engine client. {_safe_error(error)}"
                ) from error


class _RestComputeClient:
    """ADC-authenticated read-only REST fallback if the gRPC runtime is unavailable."""

    def __init__(self, credentials: Any):
        from google.auth.transport.requests import AuthorizedSession

        self._session = AuthorizedSession(credentials)

    def aggregated_list(self, *, project: str) -> List[Tuple[str, Any]]:
        url = (
            "https://compute.googleapis.com/compute/v1/projects/"
            f"{project}/aggregated/instances"
        )
        params = {"returnPartialSuccess": "true", "maxResults": 500}
        results = []
        while url:
            response = self._session.get(url, params=params, timeout=30)
            response.raise_for_status()
            payload = response.json()
            for scope, scoped in payload.get("items", {}).items():
                raw_instances = scoped.get("instances", [])
                instances = [
                    SimpleNamespace(
                        id=item.get("id", ""),
                        name=item.get("name", ""),
                        zone=item.get("zone", ""),
                        machine_type=item.get("machineType", ""),
                        status=item.get("status", "UNKNOWN"),
                        creation_timestamp=item.get("creationTimestamp", ""),
                        labels=item.get("labels", {}),
                    )
                    for item in raw_instances
                ]
                results.append(
                    (
                        scope,
                        SimpleNamespace(
                            instances=instances,
                            unreachables=scoped.get("unreachables", []),
                            warnings=scoped.get("warning", {}).get("warnings", []),
                        ),
                    )
                )
            token = payload.get("nextPageToken")
            url = (
                "https://compute.googleapis.com/compute/v1/projects/"
                f"{project}/aggregated/instances"
                if token
                else ""
            )
            params = {"returnPartialSuccess": "true", "maxResults": 500}
            if token:
                params["pageToken"] = token
        return results

    def get(self, *, project: str, zone: str, machine_type: str) -> Any:
        url = (
            "https://compute.googleapis.com/compute/v1/projects/"
            f"{project}/zones/{zone}/machineTypes/{machine_type}"
        )
        response = self._session.get(url, timeout=30)
        response.raise_for_status()
        machine = response.json()
        return SimpleNamespace(
            guest_cpus=machine["guestCpus"],
            memory_mb=machine["memoryMb"],
        )
