from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal, TypeAlias


ParallelDecisionPhase = Literal["initial", "recovery"]


# These phase-specific registries are the single Runtime source of truth for
# classifier pattern heads and the choose_execution_mode schema.  Initial
# planning cannot emit independent_alternatives until its classifier has a
# corresponding learned head; Recovery currently supports the complete set.
INITIAL_PARALLEL_PATTERNS = (
    "consensus_needed",
    "independent_subtasks",
    "partial_dependency_graph",
    "ranked_candidates",
)

RECOVERY_PARALLEL_PATTERNS = (
    "consensus_needed",
    "independent_alternatives",
    "independent_subtasks",
    "partial_dependency_graph",
    "ranked_candidates",
)


def parallel_patterns_for_phase(phase: ParallelDecisionPhase) -> tuple[str, ...]:
    return (
        INITIAL_PARALLEL_PATTERNS
        if phase == "initial"
        else RECOVERY_PARALLEL_PATTERNS
    )


ParallelEventType = Literal[
    "initial_planning",
    "critical_validation_failure",
    "join_blocked",
    "before_strong_model_escalation",
]


@dataclass(frozen=True, slots=True)
class ParallelDecisionPoint:
    run_id: str
    task_id: str
    node_id: str
    branch_id: str
    attempt_id: str
    depth: int
    step: int
    event_type: ParallelEventType
    decision_phase: ParallelDecisionPhase = "recovery"
    failure_type: str = ""
    required_for_join: bool = False
    on_critical_path: bool = False
    join_blocked: bool = False
    available_width: int = 1
    remaining_slo_ms: float | None = None
    allowed_validator_refs: tuple[str, ...] = ()
    task_summary: str = ""
    validation_summary: str = ""
    resource_snapshot: dict[str, Any] = field(default_factory=dict)
    has_non_idempotent_side_effects: bool = False
    local_expansions_used: int = 0
    retry_count: int = 0
    validation_failures: int = 0
    token_usage: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class ParallelFeatureVector:
    feature_version: str
    event_type: str
    task_characters: int
    validation_characters: int
    task_line_count: int
    parallel_cue_count: int
    sequential_cue_count: int
    comparison_cue_count: int
    depth: int
    retry_count: int
    validation_failures: int
    token_usage: int
    required_for_join: int
    on_critical_path: int
    join_blocked: int
    available_width: int
    validator_count: int
    local_expansions_used: int
    remaining_slo_ms: float | None
    resource_queue_depth: float | None
    resource_kv_pressure: float | None
    resource_worker_count: float | None
    resource_gpu_utilization: float | None
    resource_available_slots: float | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class ParallelPrediction:
    parallelizable_probability: float
    beneficial_probability: float
    expected_quality_delta: float = 0.0
    expected_latency_delta_ms: float = 0.0
    expected_token_delta: float = 0.0
    expected_gpu_seconds_delta: float = 0.0
    recommended_pattern: str = "serial"
    recommended_width: int = 1
    confidence: float = 0.0
    model_version: str = "unavailable"
    # Empty means that the predictor cannot advertise its heads (for example a
    # legacy remote predictor).  In that case the controller uses the
    # phase-specific registry above.  Versioned local artifacts always fill it.
    supported_patterns: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class NoAction:
    reason: str


@dataclass(frozen=True, slots=True)
class ShadowRecord:
    reason: str
    eligible: bool
    features: ParallelFeatureVector
    prediction: ParallelPrediction


@dataclass(frozen=True, slots=True)
class ParallelOffer:
    offer_id: str
    run_id: str
    task_id: str
    parent_node_id: str
    branch_id: str
    attempt_id: str
    created_step: int
    expires_after_step: int
    maximum_width: int
    allowed_patterns: tuple[str, ...]
    allowed_validator_refs: tuple[str, ...]
    prediction: ParallelPrediction
    task_summary: str
    validation_summary: str
    decision_phase: ParallelDecisionPhase = "recovery"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class SerialDecision:
    offer_id: str
    reason_code: str
    serial_action: str


@dataclass(frozen=True, slots=True)
class ParallelPlanDecision:
    offer_id: str
    reason_code: str
    plan: Any
    logical_to_runtime_ids: dict[str, str]


ModelExecutionDecision: TypeAlias = SerialDecision | ParallelPlanDecision
ParallelControlAction: TypeAlias = NoAction | ShadowRecord | ParallelOffer
