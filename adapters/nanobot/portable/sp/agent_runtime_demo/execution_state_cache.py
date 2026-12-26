"""Incremental Runtime execution state for low-cost parallel shadow decisions.

This module intentionally stores current facts, not conversation memory.  Full
messages, tool outputs and audit hashes remain in the normal trace/DAG.
"""

from __future__ import annotations

import copy
import json
import threading
import time
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .dag import DEPENDENCY_SUCCESS_STATUSES, TERMINAL_STATUSES, ExecutionDAG


TARGET_KINDS = frozenset(
    {
        "tool_call",
        "control_expand",
        "parallel_mode_decision",
        "subtask",
        "subtask_attempt",
        "child_task",
    }
)
DONE_STATUSES = frozenset({"succeeded", "skipped"})
FAILED_STATUSES = frozenset(
    {"failed", "cancelled", "partial", "timed_out"}
)
EVENT_TYPES = (
    "task_started",
    "target_created",
    "target_started",
    "target_finished",
    "target_failed",
    "artifact_published",
    "join_resolved",
)


def _clip_count(value: int) -> int:
    return max(0, min(int(value), 4))


def _normalise_path(value: str) -> str:
    return value.replace("\\", "/").strip().lstrip("./")


def _argument_paths(arguments: dict[str, Any]) -> tuple[str, ...]:
    values: list[str] = []
    for key, value in arguments.items():
        lowered = str(key).lower()
        if lowered in {
            "path",
            "file",
            "filename",
            "directory",
            "root",
            "output",
            "output_path",
        } and isinstance(value, str):
            values.append(_normalise_path(value))
        elif lowered in {"paths", "files", "outputs"} and isinstance(value, list):
            values.extend(
                _normalise_path(item) for item in value if isinstance(item, str)
            )
    return tuple(sorted(set(item for item in values if item)))


@dataclass(frozen=True, slots=True)
class TargetState:
    target_id: str
    deps_ready: bool
    inputs_ready: bool
    conflict: bool
    conflict_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class ExecutionFrontierState:
    state_version: int
    last_event: str
    node_counts: dict[str, int]
    ready_count: int
    independent_ready_count: int
    join_pending: int
    has_failed_predecessor: bool
    has_missing_input: bool
    has_write_conflict: bool
    targets: tuple[TargetState, ...]
    scope_id: str
    update_ms: float

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["targets"] = [item.to_dict() for item in self.targets]
        return value

    def mlp_features(self, top_k: int = 4) -> dict[str, Any]:
        """Return the fixed 29-scalar dynamic projection from the v0.2 design."""

        if top_k != 4:
            raise ValueError("minimal-v1 fixes top_k at four")
        event = [1 if self.last_event == name else 0 for name in EVENT_TYPES]
        target_flags: list[int] = []
        for index in range(top_k):
            if index < len(self.targets):
                item = self.targets[index]
                target_flags.extend(
                    [int(item.deps_ready), int(item.inputs_ready), int(item.conflict)]
                )
            else:
                target_flags.extend([0, 0, 0])
        vector = [
            _clip_count(self.node_counts["pending"]),
            _clip_count(self.node_counts["running"]),
            _clip_count(self.node_counts["done"]),
            _clip_count(self.node_counts["failed"]),
            _clip_count(self.ready_count),
            _clip_count(self.independent_ready_count),
            _clip_count(self.join_pending),
            int(self.has_failed_predecessor),
            int(self.has_missing_input),
            int(self.has_write_conflict),
            *event,
            *target_flags,
        ]
        if len(vector) != 29:
            raise AssertionError(f"minimal-v1 feature length changed: {len(vector)}")
        return {
            "schema_version": "semserve.execution-frontier.minimal-v1",
            "feature_names": [
                "pending_count",
                "running_count",
                "done_count",
                "failed_count",
                "ready_count",
                "independent_ready_count",
                "join_pending_count",
                "has_failed_predecessor",
                "has_missing_input",
                "has_write_conflict",
                *[f"last_event_{name}" for name in EVENT_TYPES],
                *[
                    f"target_{index}_{field}"
                    for index in range(4)
                    for field in ("deps_ready", "inputs_ready", "conflict")
                ],
            ],
            "values": vector,
        }


class ExecutionStateCache:
    """Thread-safe current-state cache incrementally fed by ExecutionDAG."""

    def __init__(self, dag: ExecutionDAG, *, top_k: int = 4) -> None:
        if top_k != 4:
            raise ValueError("minimal-v1 currently requires top_k=4")
        self.dag = dag
        self.top_k = top_k
        self._lock = threading.RLock()
        self._nodes: dict[str, dict[str, Any]] = {}
        self._incoming: dict[str, set[str]] = defaultdict(set)
        self._outgoing: dict[str, set[str]] = defaultdict(set)
        self._state_version = 0
        self._last_event = "task_started"
        self._last_update_ms = 0.0
        self._listener = self.apply_event
        self._reset(dag.snapshot())
        self.dag.add_mutation_listener(self._listener)

    def close(self) -> None:
        self.dag.remove_mutation_listener(self._listener)

    def _reset(self, snapshot: dict[str, Any]) -> None:
        with self._lock:
            self._nodes = {
                str(item["id"]): copy.deepcopy(item)
                for item in snapshot.get("nodes", [])
            }
            self._incoming = defaultdict(set)
            self._outgoing = defaultdict(set)
            for edge in snapshot.get("edges", []):
                source = str(edge["source"])
                target = str(edge["target"])
                self._incoming[target].add(source)
                self._outgoing[source].add(target)
            self._state_version = int(snapshot.get("last_seq", 0))

    def apply_event(self, event: dict[str, Any]) -> None:
        started = time.perf_counter_ns()
        with self._lock:
            kind = event.get("type")
            if kind in {"node_added", "node_transition"}:
                node = copy.deepcopy(event["node"])
                self._nodes[str(node["id"])] = node
                self._last_event = self._classify_event(kind, node)
            elif kind == "edge_added":
                edge = event["edge"]
                source = str(edge["source"])
                target = str(edge["target"])
                self._incoming[target].add(source)
                self._outgoing[source].add(target)
                self._last_event = "target_created"
            self._state_version = max(
                self._state_version, int(event.get("seq", self._state_version))
            )
            self._last_update_ms = (time.perf_counter_ns() - started) / 1_000_000

    @staticmethod
    def _classify_event(kind: str, node: dict[str, Any]) -> str:
        node_kind = str(node.get("kind") or "")
        status = str(node.get("status") or "")
        if kind == "node_added" and node_kind in {"task", "child_task"}:
            return "task_started"
        if node_kind == "verified_artifact" and status == "succeeded":
            return "artifact_published"
        if node_kind == "join" and status in TERMINAL_STATUSES:
            return "join_resolved"
        if status == "running":
            return "target_started"
        if status in FAILED_STATUSES:
            return "target_failed"
        if status in DONE_STATUSES:
            return "target_finished"
        return "target_created"

    def snapshot(self, scope_id: str = "root") -> ExecutionFrontierState:
        started = time.perf_counter_ns()
        with self._lock:
            nodes = copy.deepcopy(self._nodes)
            incoming = {key: set(value) for key, value in self._incoming.items()}
            state_version = self._state_version
            last_event = self._last_event
            update_ms = self._last_update_ms

        statuses = Counter(str(node.get("status")) for node in nodes.values())
        counts = {
            "pending": sum(statuses[name] for name in ("pending", "ready")),
            "running": sum(statuses[name] for name in ("running", "cancelling")),
            "done": sum(statuses[name] for name in DONE_STATUSES),
            "failed": sum(statuses[name] for name in FAILED_STATUSES),
        }
        join_pending = sum(
            1
            for node in nodes.values()
            if node.get("kind") == "join" and node.get("status") not in TERMINAL_STATUSES
        )

        candidates: list[dict[str, Any]] = []
        failed_predecessor = False
        missing_input = False
        for node in sorted(nodes.values(), key=lambda item: int(item.get("seq", 0))):
            if node.get("kind") not in TARGET_KINDS:
                continue
            if str(node.get("scope_id") or "root") != scope_id:
                continue
            if node.get("status") not in {"pending", "ready"}:
                continue
            predecessors = [nodes[item] for item in incoming.get(str(node["id"]), set())]
            predecessor_statuses = {str(item.get("status")) for item in predecessors}
            deps_ready = all(
                status in DEPENDENCY_SUCCESS_STATUSES for status in predecessor_statuses
            )
            failed = bool(predecessor_statuses.intersection(FAILED_STATUSES))
            failed_predecessor = failed_predecessor or failed
            inputs_ready = self._inputs_ready(node, nodes)
            missing_input = missing_input or not inputs_ready
            if (
                node.get("status") in {"pending", "ready"}
                and deps_ready
                and inputs_ready
                and not failed
            ):
                candidates.append(
                    {
                        "node": node,
                        "deps_ready": deps_ready,
                        "inputs_ready": inputs_ready,
                    }
                )

        chosen: list[dict[str, Any]] = []
        conflict_reasons: dict[str, str] = {}
        for candidate in candidates:
            reasons = [
                self._conflict_reason(candidate["node"], item["node"])
                for item in chosen
            ]
            reason = next((item for item in reasons if item), "")
            if reason:
                conflict_reasons[str(candidate["node"]["id"])] = reason
            else:
                chosen.append(candidate)

        has_conflict = bool(conflict_reasons)
        targets = tuple(
            TargetState(
                target_id=str(item["node"]["id"]),
                deps_ready=bool(item["deps_ready"]),
                inputs_ready=bool(item["inputs_ready"]),
                conflict=str(item["node"]["id"]) in conflict_reasons,
                conflict_reason=conflict_reasons.get(str(item["node"]["id"]), ""),
            )
            for item in candidates[: self.top_k]
        )
        total_ms = update_ms + (time.perf_counter_ns() - started) / 1_000_000
        return ExecutionFrontierState(
            state_version=state_version,
            last_event=last_event,
            node_counts=counts,
            ready_count=len(candidates),
            independent_ready_count=len(chosen),
            join_pending=join_pending,
            has_failed_predecessor=failed_predecessor,
            has_missing_input=missing_input,
            has_write_conflict=has_conflict,
            targets=targets,
            scope_id=scope_id,
            update_ms=round(total_ms, 6),
        )

    @staticmethod
    def _inputs_ready(node: dict[str, Any], nodes: dict[str, dict[str, Any]]) -> bool:
        input_data = node.get("input") if isinstance(node.get("input"), dict) else {}
        metadata = node.get("metadata") if isinstance(node.get("metadata"), dict) else {}
        refs = input_data.get("input_refs") or metadata.get("required_input_refs") or []
        paths = (
            input_data.get("required_artifact_paths")
            or metadata.get("required_artifact_paths")
            or []
        )
        if not refs and not paths:
            return True
        artifact_ids: set[str] = set()
        artifact_paths: set[str] = set()
        for item in nodes.values():
            if item.get("kind") != "verified_artifact" or item.get("status") != "succeeded":
                continue
            artifact_input = item.get("input") if isinstance(item.get("input"), dict) else {}
            artifact_output = item.get("output") if isinstance(item.get("output"), dict) else {}
            artifact_id = artifact_input.get("artifact_id") or artifact_output.get("artifact_id")
            if artifact_id:
                artifact_ids.add(str(artifact_id))
            files = artifact_output.get("materialized_files") or artifact_output.get("file_sha256") or {}
            if isinstance(files, dict):
                artifact_paths.update(_normalise_path(str(path)) for path in files)
        return set(map(str, refs)).issubset(artifact_ids) and {
            _normalise_path(str(path)) for path in paths
        }.issubset(artifact_paths)

    @staticmethod
    def _conflict_reason(left: dict[str, Any], right: dict[str, Any]) -> str:
        left_meta = left.get("metadata") if isinstance(left.get("metadata"), dict) else {}
        right_meta = right.get("metadata") if isinstance(right.get("metadata"), dict) else {}
        left_policy = left_meta.get("execution_policy") or {}
        right_policy = right_meta.get("execution_policy") or {}
        left_key = left_policy.get("concurrency_key")
        right_key = right_policy.get("concurrency_key")
        if left_key and left_key == right_key:
            return f"shared_runtime_lane:{left_key}"

        left_input = left.get("input") if isinstance(left.get("input"), dict) else {}
        right_input = right.get("input") if isinstance(right.get("input"), dict) else {}
        left_args = left_input.get("arguments") if isinstance(left_input.get("arguments"), dict) else {}
        right_args = right_input.get("arguments") if isinstance(right_input.get("arguments"), dict) else {}
        left_paths = set(_argument_paths(left_args))
        right_paths = set(_argument_paths(right_args))
        left_read = bool(left_policy.get("read_only", False))
        right_read = bool(right_policy.get("read_only", False))
        if left_read and right_read:
            return ""
        if left_paths.intersection(right_paths):
            return "same_resource_write"
        if left.get("kind") == "subtask" and right.get("kind") == "subtask":
            left_deps = set((left_input.get("depends_on") or []))
            right_deps = set((right_input.get("depends_on") or []))
            if str(left.get("id")) in right_deps or str(right.get("id")) in left_deps:
                return "dependency_edge"
            return ""
        if not left_read and not right_read and (not left_paths or not right_paths):
            return "unknown_mutating_effect"
        return ""


class CodexShadowPredictor:
    """Codex-authored deterministic stand-in for the future trained MLP.

    It never affects Runtime execution.  Action/width consume only Minimal
    Memory.  Workload uses an explicit experiment profile because execution
    state alone cannot supply a trustworthy semantic workload label.
    """

    def __init__(self, *, workload_level: str = "medium") -> None:
        if workload_level not in {"easy", "medium", "hard"}:
            raise ValueError("invalid workload level")
        self.workload_level = workload_level

    def predict(self, state: ExecutionFrontierState) -> dict[str, Any]:
        if state.has_missing_input or state.join_pending:
            action = "wait_for_input"
            reason = "hard dependency or join is unresolved"
        elif state.independent_ready_count >= 2:
            action = "parallel_ready"
            reason = "two or more executable targets are independent"
        elif state.ready_count >= 1:
            action = "serial"
            reason = "only one executable lane remains after conflict checks"
        else:
            action = "wait_for_input"
            reason = "no executable target is visible in the current DAG"
        width = max(1, state.independent_ready_count)
        if width <= 1:
            width_bucket = "1"
        elif width == 2:
            width_bucket = "2"
        elif width <= 4:
            width_bucket = "3-4"
        elif width <= 8:
            width_bucket = "5-8"
        else:
            width_bucket = "9-20"
        return {
            "action": action,
            "width_bucket": width_bucket,
            "suggested_width": width,
            "workload_level": self.workload_level,
            "workload_source": "codex_experiment_profile",
            "reason": reason,
            "model_version": "codex-shadow-minimal-memory-v1",
            "affects_runtime": False,
        }


class ExecutionStateObserver:
    """Capture Minimal Memory and optional Codex shadow predictions as JSONL."""

    def __init__(
        self,
        dag: ExecutionDAG,
        path: str | Path,
        *,
        workload_level: str = "medium",
        enable_codex_shadow: bool = True,
    ) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.cache = ExecutionStateCache(dag)
        self.predictor = (
            CodexShadowPredictor(workload_level=workload_level)
            if enable_codex_shadow
            else None
        )
        self._write_lock = threading.Lock()

    def observe(
        self,
        *,
        task: str,
        scope_id: str,
        boundary: str,
        step: int,
    ) -> dict[str, Any]:
        started = time.perf_counter_ns()
        state = self.cache.snapshot(scope_id)
        row = {
            "schema_version": "semserve.execution-frontier-observation/v1",
            "timestamp": time.time(),
            "boundary": boundary,
            "step": step,
            "task_chars": len(task),
            "task_embedding": {
                "dimension": 1024,
                "status": "not_materialized_in_codex_shadow",
            },
            "memory": state.to_dict(),
            "mlp_dynamic_input": state.mlp_features(),
            "prediction": self.predictor.predict(state) if self.predictor else None,
        }
        row["observer_ms"] = round(
            (time.perf_counter_ns() - started) / 1_000_000, 6
        )
        encoded = json.dumps(row, ensure_ascii=False, sort_keys=True)
        with self._write_lock:
            with self.path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(encoded + "\n")
        return row

    def close(self) -> None:
        self.cache.close()
