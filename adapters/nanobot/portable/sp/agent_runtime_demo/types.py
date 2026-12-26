from dataclasses import asdict, dataclass, field
from typing import Any, Literal


@dataclass(slots=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(slots=True)
class ModelTurn:
    assistant_message: dict[str, Any]
    content: str
    tool_calls: list[ToolCall]
    usage: dict[str, int] = field(default_factory=dict)
    route_info: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class RoutingContext:
    """Runtime facts recorded locally while VSR owns semantic classification."""

    semantic_owner: Literal["vsr"] = "vsr"
    input_source: Literal["request_body"] = "request_body"
    retry_count: int = 0
    tools_available: bool = False
    route_mode: Literal["auto", "require_strong"] = "auto"
    requested_model: str = ""
    last_selected_model: str = ""
    weak_validation_failures: int = 0
    required_for_join: bool = False
    on_critical_path: bool = False
    escalation_reason: str = ""
    # SemServe experiments are non-reasoning by default.  A caller must opt
    # into a separate, explicitly non-benchmark configuration to change this.
    reasoning_mode: Literal["auto", "off", "on"] = "off"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class RuntimeState:
    task: str
    messages: list[dict[str, Any]]
    run_id: str = ""
    task_id: str = ""
    parent_task_id: str = ""
    plan_id: str = "root"
    scope_id: str = "root"
    branch_id: str = ""
    branch_key: str = ""
    attempt_id: str = ""
    inference_session_id: str = ""
    inference_request_id: str = ""
    gateway_routing_key: str = ""
    step: int = 0
    retry_count: int = 0
    # A truncated large write is repaired in a bounded turn that exposes only
    # write_file_chunk. This is Runtime protocol state, not model narration.
    tool_repair_mode: str = ""
    tool_repair_attempts: int = 0
    # Trusted Runtime phase, never inferred from model narration or filenames.
    serial_selfcheck: bool = False
    route_mode: Literal["auto", "require_strong"] = "auto"
    requested_model: str = ""
    last_selected_model: str = ""
    weak_validation_failures: int = 0
    validation_failures: int = 0
    plan_expansion_count: int = 0
    initial_plan_expansion_count: int = 0
    recovery_plan_expansion_count: int = 0
    plan_validation_failures: int = 0
    pending_parallel_offer: Any | None = None
    pending_parallel_controller: Any | None = None
    # Message boundary immediately before the Runtime injected the v1 offer.
    # A child fork inherits only the protocol-complete parent prefix ending at
    # (or before) this boundary, so the offer and its decision never become a
    # dangling tool protocol in the child request.
    parallel_offer_history_cut: int | None = None
    deferred_parallel_offer: Any | None = None
    parallel_decision_repairs: int = 0
    pending_v2_offer: Any | None = None
    # v2 counterpart of parallel_offer_history_cut.
    v2_offer_history_cut: int | None = None
    v2_decision_repairs: int = 0
    v2_expansion_count: int = 0
    v2_last_fact_digest: str = ""
    # Digest of Runtime-verified execution evidence at the moment a v2 offer
    # was issued. Model narration/frontier summaries are intentionally absent.
    v2_pending_evidence_digest: str = ""
    v2_next_event: str = "task_started"
    # Frontier reports are commit-style semantic handshakes.  A pending
    # generation exposes only report_frontier_state; the successful tool
    # result must be merged and evaluated before ordinary work resumes.
    v2_frontier_handshake_pending: bool = False
    v2_frontier_handshake_reason: str = ""
    v2_frontier_handshake_generation: int = 0
    v2_frontier_committed_generation: int = 0
    v2_frontier_seen_boundary_signatures: set[str] = field(default_factory=set)
    # High-recall handshake scheduling is driven by verified root tool-result
    # batches, not task-specific path/name conventions.  Exact batch digests
    # suppress replayed results without hiding later, genuinely changed facts.
    v2_frontier_seen_evidence_signatures: set[str] = field(default_factory=set)
    # After a root join reports exactly one immediate producer, watch that
    # producer's output once.  Its materialization can unlock a second wave.
    v2_post_join_watch_paths: tuple[str, ...] = ()
    v2_post_join_followup_available: bool = False
    required_for_join: bool = False
    on_critical_path: bool = False
    escalation_reason: str = ""
    reasoning_mode: Literal["auto", "off", "on"] = "off"
    status: Literal["running", "completed", "failed", "cancelled"] = "running"
    usage: dict[str, int] = field(default_factory=dict)
