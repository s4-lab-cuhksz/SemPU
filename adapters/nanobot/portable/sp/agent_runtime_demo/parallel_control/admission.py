from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Protocol

from .config import ParallelControlConfig


@dataclass(frozen=True, slots=True)
class AdmissionResult:
    accepted: bool
    admitted_width: int
    reason: str
    resource_available: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ResourceAdmissionController(Protocol):
    def admit(
        self,
        *,
        requested_width: int,
        estimated_tokens: int,
        remaining_slo_ms: float | None,
        resource_snapshot: dict[str, Any],
    ) -> AdmissionResult:
        ...


class SnapshotResourceAdmissionController:
    """Conservative admission over a read-only Gateway snapshot."""

    def __init__(self, config: ParallelControlConfig):
        self.config = config

    def admit(
        self,
        *,
        requested_width: int,
        estimated_tokens: int,
        remaining_slo_ms: float | None,
        resource_snapshot: dict[str, Any],
    ) -> AdmissionResult:
        requested_width = max(2, min(requested_width, self.config.max_parallel_width))
        available = bool(resource_snapshot.get("available"))
        if not available:
            if self.config.reject_unknown_resources:
                return AdmissionResult(False, 0, "resource_snapshot_unavailable", False)
            return AdmissionResult(True, requested_width, "resource_snapshot_optional", False)
        if (
            remaining_slo_ms is not None
            and remaining_slo_ms < self.config.minimum_remaining_slo_ms
        ):
            return AdmissionResult(False, 0, "insufficient_remaining_slo", True)
        queue_depth = _number(resource_snapshot.get("queue_depth"))
        if queue_depth is not None and queue_depth > self.config.maximum_queue_depth:
            return AdmissionResult(False, 0, "gateway_queue_overloaded", True)
        kv_pressure = _number(resource_snapshot.get("kv_pressure"))
        if kv_pressure is not None and kv_pressure >= self.config.maximum_kv_pressure:
            return AdmissionResult(False, 0, "kv_pressure_high", True)
        available_slots = _number(resource_snapshot.get("available_slots"))
        if available_slots is None:
            return AdmissionResult(True, requested_width, "slot_count_unavailable", True)
        admitted_width = min(requested_width, max(0, int(available_slots)))
        if admitted_width < 2:
            return AdmissionResult(False, 0, "parallel_slots_below_two", True)
        reason = "accepted" if admitted_width == requested_width else "width_reduced"
        return AdmissionResult(True, admitted_width, reason, True)


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
