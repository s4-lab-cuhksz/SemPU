from __future__ import annotations

import json
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent_runtime_demo.planning import (
    SPAWN_SUBTASKS_TOOL_NAME,
    InvalidTaskPlan,
    parse_task_plan,
)
from agent_runtime_demo.speculation.predictor import (
    ActionPrediction,
    SmallActionPredictor,
    action_key,
)
from agent_runtime_demo.tools.base import ToolExecutionContext
from agent_runtime_demo.tools.registry import ToolRegistry
from agent_runtime_demo.tracing import JsonlTracer
from agent_runtime_demo.types import RuntimeState, ToolCall


@dataclass(frozen=True, slots=True)
class SpeculationConfig:
    mode: str = "off"
    confidence_threshold: float = 0.35
    top_k: int = 3
    max_workers: int = 4
    trusted_readonly_tools: frozenset[str] = frozenset()
    overlay_path: Path | None = None

    def __post_init__(self) -> None:
        if self.mode not in {"off", "shadow", "readonly"}:
            raise ValueError("speculation mode must be off, shadow, or readonly")
        if not 0 <= self.confidence_threshold <= 1:
            raise ValueError("speculation confidence must be between 0 and 1")
        if self.top_k <= 0:
            raise ValueError("speculation top_k must be positive")
        if self.max_workers <= 0:
            raise ValueError("speculation max_workers must be positive")


@dataclass(slots=True)
class SpeculativeCandidate:
    prediction: ActionPrediction
    key: str
    node_id: str
    future: Future[dict[str, Any]] | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    launched_at: float | None = None
    completed_at: float | None = None
    matched_at: float | None = None
    result: dict[str, Any] | None = None
    snapshot_before: str | None = None
    state: str = "predicted"
    actual_call_id: str = ""
    canonical_node_id: str = ""


@dataclass(slots=True)
class SpeculationTurn:
    prediction_id: str
    scope_id: str
    step: int
    base_dag_seq: int
    created_at: float
    predictions: list[ActionPrediction]
    candidates: dict[str, SpeculativeCandidate]
    overlay: dict[str, Any]
    actual_action_type: str = ""
    state: str = "running"


@dataclass(slots=True)
class SpeculativeToolResult:
    result: dict[str, Any]
    prediction_id: str
    speculative_node_id: str
    launched_at: float
    completed_at: float
    claimed_at: float


class SpeculationManager:
    """Owns predictions, effect gating, result futures, and DAG overlays."""

    def __init__(
        self,
        predictor: SmallActionPredictor,
        tools: ToolRegistry,
        tracer: JsonlTracer,
        config: SpeculationConfig,
    ):
        self.predictor = predictor
        self.tools = tools
        self.tracer = tracer
        self.config = config
        self._lock = threading.RLock()
        self._executor = ThreadPoolExecutor(max_workers=config.max_workers, thread_name_prefix="agent-spec")
        self._turns: dict[str, SpeculationTurn] = {}
        self._overlays: list[dict[str, Any]] = []
        self._closed = False

    def begin_turn(self, state: RuntimeState, *, base_dag_seq: int) -> SpeculationTurn | None:
        if self.config.mode == "off":
            return None
        prediction_started = time.perf_counter()
        predictions = self.predictor.predict(state, top_k=self.config.top_k)
        prediction_latency_ms = (time.perf_counter() - prediction_started) * 1000
        prediction_id = f"spec-{uuid.uuid4().hex[:16]}"
        created_at = time.time()
        overlay = self._build_overlay(prediction_id, state, base_dag_seq, predictions, created_at)
        candidates: dict[str, SpeculativeCandidate] = {}
        turn = SpeculationTurn(
            prediction_id=prediction_id,
            scope_id=state.scope_id,
            step=state.step,
            base_dag_seq=base_dag_seq,
            created_at=created_at,
            predictions=predictions,
            candidates=candidates,
            overlay=overlay,
        )
        with self._lock:
            self._turns[prediction_id] = turn
            self._overlays.append(overlay)
        for index, prediction in enumerate(predictions, start=1):
            if not prediction.tool_name:
                continue
            key = prediction.key
            node_id = f"{prediction_id}:candidate:{index}"
            candidate = SpeculativeCandidate(prediction, key, node_id)
            candidates[key] = candidate
            if self._may_execute(prediction):
                candidate.snapshot_before = self.tools.speculation_snapshot(
                    prediction.tool_name, prediction.arguments
                )
                candidate.launched_at = time.time()
                candidate.state = "executing"
                candidate.future = self._executor.submit(self._execute_candidate, turn, candidate)
                self._update_overlay_candidate(turn, candidate)
                self.tracer.emit(
                    "speculative_tool_launched",
                    prediction_id=prediction_id,
                    speculative_node_id=node_id,
                    scope_id=state.scope_id,
                    step=state.step,
                    tool=prediction.tool_name,
                    arguments=prediction.arguments,
                    confidence=prediction.confidence,
                    base_dag_seq=base_dag_seq,
                )
        self.tracer.emit(
            "speculation_prediction",
            prediction_id=prediction_id,
            mode=self.config.mode,
            scope_id=state.scope_id,
            step=state.step,
            base_dag_seq=base_dag_seq,
            predictions=[item.to_dict() for item in predictions],
            prediction_latency_ms=round(prediction_latency_ms, 3),
        )
        return turn

    def reconcile(self, turn: SpeculationTurn | None, actual_calls: list[ToolCall]) -> None:
        if turn is None:
            return
        actual_action_type = self._actual_action_type(actual_calls)
        actual_keys = {action_key(call.name, call.arguments) for call in actual_calls}
        predicted_keys = {item.key for item in turn.predictions if item.tool_name}
        matched = actual_keys & predicted_keys
        predicted_action = turn.predictions[0].action_type if turn.predictions else "none"
        action_hit = predicted_action == actual_action_type
        if not actual_keys and action_hit:
            turn.state = "committed"
        elif actual_keys and matched == actual_keys and action_hit:
            turn.state = "committed"
        elif matched:
            turn.state = "partial"
        else:
            turn.state = "discarded"
        turn.actual_action_type = actual_action_type
        turn.overlay["state"] = turn.state
        turn.overlay["resolved_at"] = time.time()
        self._set_overlay_root_state(turn, turn.state)
        turn.overlay["actual"] = {
            "action_type": actual_action_type,
            "calls": [
                {"call_id": call.id, "tool_name": call.name, "arguments": call.arguments}
                for call in actual_calls
            ],
        }
        for key, candidate in turn.candidates.items():
            if key in matched:
                candidate.state = "matched"
                candidate.matched_at = time.time()
            else:
                candidate.state = "discarded"
                candidate.cancel_event.set()
                if candidate.future is not None:
                    candidate.future.cancel()
            self._update_overlay_candidate(turn, candidate)
        for node in turn.overlay["nodes"]:
            prediction = node.get("prediction")
            if not isinstance(prediction, dict) or prediction.get("tool_name"):
                continue
            node["state"] = (
                "committed"
                if prediction.get("action_type") == actual_action_type and not actual_calls
                else "discarded"
            )
        self.tracer.emit(
            "speculation_reconciled",
            prediction_id=turn.prediction_id,
            scope_id=turn.scope_id,
            step=turn.step,
            state=turn.state,
            action_hit=action_hit,
            predicted_action_type=predicted_action,
            actual_action_type=actual_action_type,
            predicted_keys=sorted(predicted_keys),
            actual_keys=sorted(actual_keys),
            matched_keys=sorted(matched),
        )
        self._save_overlays()

    def abort_turn(self, turn: SpeculationTurn | None, reason: str) -> None:
        if turn is None:
            return
        turn.state = "discarded"
        turn.overlay["state"] = "discarded"
        turn.overlay["resolved_at"] = time.time()
        turn.overlay["discard_reason"] = reason
        self._set_overlay_root_state(turn, "discarded")
        for candidate in turn.candidates.values():
            candidate.state = "discarded"
            candidate.cancel_event.set()
            if candidate.future is not None:
                candidate.future.cancel()
            self._update_overlay_candidate(turn, candidate)
        self.tracer.emit(
            "speculation_aborted",
            prediction_id=turn.prediction_id,
            scope_id=turn.scope_id,
            step=turn.step,
            reason=reason,
        )
        self._save_overlays()

    def claim(
        self,
        turn: SpeculationTurn | None,
        call: ToolCall,
        *,
        canonical_node_id: str,
    ) -> SpeculativeToolResult | None:
        if turn is None or self.config.mode != "readonly":
            return None
        candidate = turn.candidates.get(action_key(call.name, call.arguments))
        if candidate is None or candidate.future is None or candidate.state not in {"matched", "completed"}:
            return None
        result = candidate.future.result()
        snapshot_after = self.tools.speculation_snapshot(call.name, call.arguments)
        if candidate.snapshot_before != snapshot_after:
            candidate.state = "invalidated"
            self.tracer.emit(
                "speculative_tool_invalidated",
                prediction_id=turn.prediction_id,
                speculative_node_id=candidate.node_id,
                tool=call.name,
                reason="snapshot_changed",
            )
            return None
        claimed_at = time.time()
        matched_at = candidate.matched_at or claimed_at
        candidate.state = "committed"
        candidate.actual_call_id = call.id
        candidate.canonical_node_id = canonical_node_id
        self._update_overlay_candidate(turn, candidate)
        self.tracer.emit(
            "speculative_tool_committed",
            prediction_id=turn.prediction_id,
            speculative_node_id=candidate.node_id,
            canonical_node_id=canonical_node_id,
            actual_call_id=call.id,
            tool=call.name,
            speculative_elapsed_ms=round(
                ((candidate.completed_at or claimed_at) - (candidate.launched_at or claimed_at)) * 1000,
                3,
            ),
            tool_latency_hidden_ms=round(
                max(
                    0.0,
                    min(
                        (candidate.completed_at or claimed_at) - (candidate.launched_at or claimed_at),
                        matched_at - (candidate.launched_at or matched_at),
                    ),
                )
                * 1000,
                3,
            ),
            result_ready_ahead_ms=round(
                max(0.0, matched_at - (candidate.completed_at or matched_at)) * 1000,
                3,
            ),
            residual_wait_ms=round(
                max(0.0, (candidate.completed_at or matched_at) - matched_at) * 1000,
                3,
            ),
        )
        self._save_overlays()
        return SpeculativeToolResult(
            result=result,
            prediction_id=turn.prediction_id,
            speculative_node_id=candidate.node_id,
            launched_at=candidate.launched_at or claimed_at,
            completed_at=candidate.completed_at or claimed_at,
            claimed_at=claimed_at,
        )

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            turns = list(self._turns.values())
        for turn in turns:
            for candidate in turn.candidates.values():
                if candidate.state in {"predicted", "executing", "matched"}:
                    candidate.cancel_event.set()
                    if candidate.future is not None:
                        candidate.future.cancel()
                    candidate.state = "discarded"
                    self._update_overlay_candidate(turn, candidate)
        self._executor.shutdown(wait=True, cancel_futures=True)
        self._save_overlays()

    def _may_execute(self, prediction: ActionPrediction) -> bool:
        if self.config.mode != "readonly":
            return False
        if prediction.action_type != "tool_call":
            return False
        if prediction.confidence < self.config.confidence_threshold:
            return False
        return self.tools.can_speculate_readonly(
            prediction.tool_name,
            prediction.arguments,
            trusted_names=self.config.trusted_readonly_tools,
        )

    def _execute_candidate(
        self,
        turn: SpeculationTurn,
        candidate: SpeculativeCandidate,
    ) -> dict[str, Any]:
        prediction = candidate.prediction
        context = ToolExecutionContext(
            node_id=candidate.node_id,
            call_id=turn.prediction_id,
            scope_id=turn.scope_id,
            cancel_event=candidate.cancel_event,
        )
        result = self.tools.execute(prediction.tool_name, prediction.arguments, context)
        candidate.completed_at = time.time()
        candidate.result = result
        if candidate.state == "executing":
            candidate.state = "completed"
        self._update_overlay_candidate(turn, candidate)
        self.tracer.emit(
            "speculative_tool_completed",
            prediction_id=turn.prediction_id,
            speculative_node_id=candidate.node_id,
            scope_id=turn.scope_id,
            step=turn.step,
            tool=prediction.tool_name,
            status="succeeded" if result.get("ok") is not False else "failed",
            duration_ms=round((candidate.completed_at - (candidate.launched_at or candidate.completed_at)) * 1000, 3),
        )
        return result

    @staticmethod
    def _actual_action_type(calls: list[ToolCall]) -> str:
        if not calls:
            return "final_answer"
        if any(call.name == SPAWN_SUBTASKS_TOOL_NAME for call in calls):
            return "dag_expand"
        return "tool_call"

    def _build_overlay(
        self,
        prediction_id: str,
        state: RuntimeState,
        base_dag_seq: int,
        predictions: list[ActionPrediction],
        created_at: float,
    ) -> dict[str, Any]:
        nodes: list[dict[str, Any]] = [
            {
                "id": f"{prediction_id}:root",
                "kind": "speculative_prediction",
                "state": "running",
                "input": {"scope_id": state.scope_id, "step": state.step},
            }
        ]
        edges: list[dict[str, str]] = []
        for index, prediction in enumerate(predictions, start=1):
            candidate_id = f"{prediction_id}:candidate:{index}"
            nodes.append(
                {
                    "id": candidate_id,
                    "kind": (
                        "speculative_dag_expand"
                        if prediction.tool_name == SPAWN_SUBTASKS_TOOL_NAME
                        else "speculative_tool_call"
                        if prediction.tool_name
                        else "speculative_final_answer"
                    ),
                    "state": "predicted",
                    "prediction": prediction.to_dict(),
                }
            )
            edges.append({"source": f"{prediction_id}:root", "target": candidate_id, "kind": "predicts"})
            if prediction.tool_name != SPAWN_SUBTASKS_TOOL_NAME:
                continue
            try:
                plan = parse_task_plan(prediction.arguments)
            except InvalidTaskPlan:
                continue
            for spec in plan.subtasks:
                subtask_id = f"{candidate_id}:subtask:{spec.id}"
                nodes.append(
                    {
                        "id": subtask_id,
                        "kind": "speculative_subtask",
                        "state": "predicted",
                        "input": {"id": spec.id, "task": spec.task, "depends_on": list(spec.depends_on)},
                    }
                )
                edges.append({"source": candidate_id, "target": subtask_id, "kind": "speculative_spawn"})
            for spec in plan.subtasks:
                for dependency in spec.depends_on:
                    edges.append(
                        {
                            "source": f"{candidate_id}:subtask:{dependency}",
                            "target": f"{candidate_id}:subtask:{spec.id}",
                            "kind": "depends_on",
                        }
                    )
        return {
            "schema_version": "speculative-dag-overlay/v1",
            "prediction_id": prediction_id,
            "base_dag_seq": base_dag_seq,
            "scope_id": state.scope_id,
            "step": state.step,
            "created_at": created_at,
            "resolved_at": None,
            "state": "running",
            "nodes": nodes,
            "edges": edges,
        }

    @staticmethod
    def _update_overlay_candidate(turn: SpeculationTurn, candidate: SpeculativeCandidate) -> None:
        for node in turn.overlay["nodes"]:
            if node.get("id") == candidate.node_id:
                node["state"] = candidate.state
                node["actual_call_id"] = candidate.actual_call_id or None
                node["canonical_node_id"] = candidate.canonical_node_id or None
                node["launched_at"] = candidate.launched_at
                node["completed_at"] = candidate.completed_at
                node["matched_at"] = candidate.matched_at
                break

    @staticmethod
    def _set_overlay_root_state(turn: SpeculationTurn, state: str) -> None:
        root_id = f"{turn.prediction_id}:root"
        for node in turn.overlay["nodes"]:
            if node.get("id") == root_id:
                node["state"] = state
                break

    def _save_overlays(self) -> None:
        path = self.config.overlay_path
        if path is None:
            return
        with self._lock:
            payload = {
                "schema_version": "speculative-dag-overlays/v1",
                "overlays": self._overlays,
            }
            data = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_name(
                f"{path.name}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
            )
            temporary.write_text(data, encoding="utf-8")
            temporary.replace(path)
