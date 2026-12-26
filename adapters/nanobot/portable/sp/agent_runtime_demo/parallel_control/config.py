from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


ParallelControlMode = Literal["off", "shadow", "active"]


@dataclass(frozen=True, slots=True)
class ParallelControlConfig:
    """Configuration for the optional parallel-control plane.

    Runtime execution remains model-autonomous when this control plane is off.
    Active mode is reserved until the structured model-decision protocol is
    installed; constructing it early fails closed instead of silently acting as
    another mode.
    """

    mode: ParallelControlMode = "off"
    decision_phase: Literal["initial", "recovery"] = "recovery"
    classifier_path: str = ""
    offer_threshold: float = 0.75
    minimum_confidence: float = 0.65
    max_parallel_width: int = 3
    max_local_expansions: int = 1
    maximum_depth: int = 2
    minimum_remaining_slo_ms: float = 2000.0
    # The Runtime permits one structured-decision repair after the first model
    # response, so the offer must remain valid through the following turn.
    offer_ttl_steps: int = 2
    allow_write_tools: bool = False
    require_validator: bool = True
    reject_unknown_resources: bool = False
    maximum_queue_depth: float = 32.0
    maximum_kv_pressure: float = 0.95
    enable_branch_local_expansion: bool = False

    def __post_init__(self) -> None:
        if self.mode not in {"off", "shadow", "active"}:
            raise ValueError("parallel control mode must be off, shadow, or active")
        if self.decision_phase not in {"initial", "recovery"}:
            raise ValueError("parallel decision phase must be initial or recovery")
        for name, value in (
            ("offer_threshold", self.offer_threshold),
            ("minimum_confidence", self.minimum_confidence),
        ):
            if not 0.0 <= value <= 1.0:
                raise ValueError(f"{name} must be between 0 and 1")
        if self.max_parallel_width < 2:
            raise ValueError("max_parallel_width must be at least 2")
        if self.max_local_expansions <= 0:
            raise ValueError("max_local_expansions must be positive")
        if self.maximum_depth <= 0:
            raise ValueError("maximum_depth must be positive")
        if self.minimum_remaining_slo_ms < 0:
            raise ValueError("minimum_remaining_slo_ms cannot be negative")
        if self.offer_ttl_steps <= 0:
            raise ValueError("offer_ttl_steps must be positive")
        if self.maximum_queue_depth < 0:
            raise ValueError("maximum_queue_depth cannot be negative")
        if not 0.0 <= self.maximum_kv_pressure <= 1.0:
            raise ValueError("maximum_kv_pressure must be between 0 and 1")
