from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


RESOURCE_KEYS = frozenset(
    {
        "worker_count",
        "available_slots",
        "queue_depth",
        "gpu_utilization",
        "kv_pressure",
        "timestamp_ms",
    }
)


class ResourceSnapshotProvider(Protocol):
    def snapshot(self) -> dict[str, Any]:
        ...


class NullResourceSnapshotProvider:
    def snapshot(self) -> dict[str, Any]:
        return {"available": False, "source": "none"}


@dataclass(frozen=True, slots=True)
class StaticResourceSnapshotProvider:
    values: dict[str, Any]

    def snapshot(self) -> dict[str, Any]:
        return _sanitize_snapshot(self.values, source="static")


class HTTPGatewayResourceSnapshotProvider:
    """Read an opt-in gateway summary endpoint without affecting scheduling."""

    def __init__(self, url: str, *, timeout_seconds: float = 0.2):
        if not url.strip():
            raise ValueError("resource summary URL cannot be empty")
        self.url = url.strip()
        self.timeout_seconds = max(0.01, float(timeout_seconds))

    def snapshot(self) -> dict[str, Any]:
        request = Request(self.url, headers={"Accept": "application/json"})
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                raw = json.loads(response.read().decode("utf-8"))
                status = int(response.status)
            if not isinstance(raw, dict):
                raise ValueError("resource summary must be a JSON object")
            result = _sanitize_snapshot(raw, source="gateway_http")
            result["http_status"] = status
            return result
        except (
            HTTPError,
            URLError,
            OSError,
            TimeoutError,
            UnicodeDecodeError,
            json.JSONDecodeError,
            ValueError,
        ) as exc:
            return {
                "available": False,
                "source": "gateway_http",
                "error_type": type(exc).__name__,
            }


def _sanitize_snapshot(values: dict[str, Any], *, source: str) -> dict[str, Any]:
    result: dict[str, Any] = {"available": True, "source": source}
    for key in RESOURCE_KEYS:
        value = values.get(key)
        if value is None or isinstance(value, bool):
            continue
        try:
            result[key] = float(value)
        except (TypeError, ValueError):
            continue
    return result
