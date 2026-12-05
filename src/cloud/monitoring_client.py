"""Read-only Cloud Monitoring access for GCE CPU utilization."""

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

from src.cloud.gce_client import GCPConnectionError, _safe_error


TELEMETRY_WINDOWS_HOURS = {"24 hours": 24, "48 hours": 48, "7 days": 168}
_ALIGN_MEAN = 3
_TIME_SERIES_VIEW_FULL = 1


class MonitoringClient:
    def __init__(self, project_id: str, *, client: Any = None, credentials: Any = None):
        self.project_id = project_id
        self._client = client
        self._credentials = credentials

    def get_cpu_utilization(
        self, instance_id: str, zone: str, window_hours: int
    ) -> Dict[str, Any]:
        """Return percentage readings, or an explicit missing status (never zero-fill)."""
        if window_hours not in TELEMETRY_WINDOWS_HOURS.values():
            raise ValueError("Telemetry window must be 24, 48, or 168 hours.")
        self._ensure_client()
        end_time = datetime.now(timezone.utc)
        start_time = end_time - timedelta(hours=window_hours)
        try:
            from google.protobuf.duration_pb2 import Duration
            from google.protobuf.timestamp_pb2 import Timestamp

            start = Timestamp()
            start.FromDatetime(start_time)
            end = Timestamp()
            end.FromDatetime(end_time)
            request = {
                "name": f"projects/{self.project_id}",
                "filter": (
                    'metric.type = "compute.googleapis.com/instance/cpu/utilization" '
                    'AND resource.type = "gce_instance" '
                    f'AND resource.labels.instance_id = "{instance_id}" '
                    f'AND resource.labels.zone = "{zone}"'
                ),
                "interval": {"start_time": start, "end_time": end},
                "aggregation": {
                    "alignment_period": Duration(seconds=300),
                    "per_series_aligner": _ALIGN_MEAN,
                },
                "view": _TIME_SERIES_VIEW_FULL,
            }
            series = list(self._client.list_time_series(request=request))
        except Exception as error:
            raise GCPConnectionError(
                f"Unable to retrieve Cloud Monitoring CPU telemetry. {_safe_error(error)}"
            ) from error

        readings: List[Dict[str, Any]] = []
        for time_series in series:
            points = (
                time_series.get("points", [])
                if isinstance(time_series, dict)
                else time_series.points
            )
            for point in points:
                if isinstance(point, dict):
                    value = point.get("value", {}).get("doubleValue")
                    timestamp = datetime.fromisoformat(
                        point["interval"]["endTime"].replace("Z", "+00:00")
                    ).timestamp()
                else:
                    value = point.value.double_value
                    timestamp = point.interval.end_time.timestamp()
                if value is None:
                    continue
                readings.append(
                    {
                        "timestamp": timestamp,
                        "avgcpu": float(value) * 100.0,
                    }
                )
        readings.sort(key=lambda point: point["timestamp"])
        if not readings:
            return {
                "status": "missing",
                "readings": [],
                "window_hours": window_hours,
                "message": "No CPU utilization telemetry was returned for this window.",
            }
        return {
            "status": "available",
            "readings": readings,
            "window_hours": window_hours,
            "observed_hours": round(
                (readings[-1]["timestamp"] - readings[0]["timestamp"]) / 3600.0, 2
            ),
            "message": "CPU utilization telemetry available.",
        }

    def _ensure_client(self) -> None:
        if self._client is not None:
            return
        try:
            from google.cloud import monitoring_v3

            self._client = monitoring_v3.MetricServiceClient(
                credentials=self._credentials
            )
        except ImportError:
            self._client = _RestMonitoringClient(self._credentials)
        except Exception as error:
            raise GCPConnectionError(
                f"Unable to initialize Cloud Monitoring. {_safe_error(error)}"
            ) from error


class _RestMonitoringClient:
    """ADC-authenticated REST fallback when the gRPC runtime is unavailable."""

    def __init__(self, credentials: Any):
        import google.auth
        from google.auth.transport.requests import AuthorizedSession

        if credentials is None:
            credentials, _ = google.auth.default(
                scopes=["https://www.googleapis.com/auth/monitoring.read"]
            )
        self._session = AuthorizedSession(credentials)

    def list_time_series(self, *, request: Dict[str, Any]) -> List[Dict[str, Any]]:
        from urllib.parse import urlencode

        interval = request["interval"]
        aggregation = request["aggregation"]
        query = urlencode(
            {
                "filter": request["filter"],
                "interval.startTime": interval["start_time"].ToJsonString(),
                "interval.endTime": interval["end_time"].ToJsonString(),
                "aggregation.alignmentPeriod": aggregation[
                    "alignment_period"
                ].ToJsonString(),
                "aggregation.perSeriesAligner": "ALIGN_MEAN",
                "view": "FULL",
            }
        )
        url = (
            f"https://monitoring.googleapis.com/v3/{request['name']}/timeSeries?"
            f"{query}"
        )
        response = self._session.get(url, timeout=30)
        response.raise_for_status()
        return response.json().get("timeSeries", [])
