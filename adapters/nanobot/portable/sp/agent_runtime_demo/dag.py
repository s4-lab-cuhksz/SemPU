"""Thread-safe execution DAG and durable JSON snapshots.

The runtime owns this graph.  Model turns and tool calls may append nodes while a
run is in progress, but every committed mutation leaves the graph valid: node
references exist, edges are unique, and the graph remains acyclic.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable


NODE_STATUSES = frozenset(
    {
        "pending",
        "ready",
        "running",
        "cancelling",
        "succeeded",
        "failed",
        "cancelled",
        "skipped",
        "partial",
        "timed_out",
    }
)
TERMINAL_STATUSES = frozenset(
    {"succeeded", "failed", "cancelled", "skipped", "partial", "timed_out"}
)
DEPENDENCY_SUCCESS_STATUSES = frozenset({"succeeded", "skipped"})

_ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "pending": frozenset(
        {"ready", "running", "failed", "cancelled", "skipped", "timed_out"}
    ),
    "ready": frozenset({"running", "failed", "cancelled", "skipped", "timed_out"}),
    "running": TERMINAL_STATUSES | frozenset({"cancelling"}),
    "cancelling": frozenset({"cancelled", "failed", "timed_out"}),
    "succeeded": frozenset(),
    "failed": frozenset(),
    "cancelled": frozenset(),
    "skipped": frozenset(),
    "partial": frozenset(),
    "timed_out": frozenset(),
}


class DAGError(RuntimeError):
    """Base error for execution-DAG operations."""


class DuplicateNodeError(DAGError):
    pass


class DuplicateEdgeError(DAGError):
    pass


class UnknownNodeError(DAGError):
    pass


class InvalidTransitionError(DAGError):
    pass


class DAGValidationError(DAGError):
    pass


@dataclass(slots=True)
class _Node:
    id: str
    kind: str
    label: str
    scope_id: str | None
    status: str
    seq: int
    input: Any
    metadata: dict[str, Any]
    created_wall_time: float
    created_monotonic_ns: int
    updated_wall_time: float
    updated_monotonic_ns: int
    output: Any = None
    error: Any = None
    started_wall_time: float | None = None
    started_monotonic_ns: int | None = None
    finished_wall_time: float | None = None
    finished_monotonic_ns: int | None = None
    transitions: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "label": self.label,
            "scope_id": self.scope_id,
            "status": self.status,
            "seq": self.seq,
            "input": self.input,
            "output": self.output,
            "error": self.error,
            "metadata": self.metadata,
            "created_wall_time": self.created_wall_time,
            "created_monotonic_ns": self.created_monotonic_ns,
            "updated_wall_time": self.updated_wall_time,
            "updated_monotonic_ns": self.updated_monotonic_ns,
            "started_wall_time": self.started_wall_time,
            "started_monotonic_ns": self.started_monotonic_ns,
            "finished_wall_time": self.finished_wall_time,
            "finished_monotonic_ns": self.finished_monotonic_ns,
            "transitions": self.transitions,
        }


@dataclass(slots=True)
class _Edge:
    source: str
    target: str
    kind: str
    seq: int
    created_wall_time: float
    created_monotonic_ns: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "target": self.target,
            "kind": self.kind,
            "seq": self.seq,
            "created_wall_time": self.created_wall_time,
            "created_monotonic_ns": self.created_monotonic_ns,
        }


class ExecutionDAG:
    """A mutable, thread-safe execution DAG.

    ``seq`` is a graph-wide mutation sequence.  Node creation, edge creation,
    and node transitions therefore form one deterministic execution timeline,
    even when worker threads complete concurrently.
    """

    schema_version = "execution-dag/v2"

    def __init__(
        self,
        tracer: Any = None,
        run_id: str | None = None,
        path: str | Path | None = None,
    ) -> None:
        self.tracer = tracer
        self.run_id = run_id or uuid.uuid4().hex
        self.path = Path(path) if path is not None else None
        self._lock = threading.RLock()
        self._save_lock = threading.Lock()
        self._nodes: dict[str, _Node] = {}
        self._edges: dict[tuple[str, str, str], _Edge] = {}
        self._mutation_listeners: list[Callable[[dict[str, Any]], None]] = []
        self._seq = 0
        wall_time, monotonic_ns = _now()
        self._created_wall_time = wall_time
        self._created_monotonic_ns = monotonic_ns
        self._updated_wall_time = wall_time
        self._updated_monotonic_ns = monotonic_ns

    def add_node(
        self,
        kind: str,
        label: str,
        scope_id: str | None,
        status: str = "pending",
        input: Any = None,
        metadata: dict[str, Any] | None = None,
        node_id: str | None = None,
        output: Any = None,
        error: Any = None,
    ) -> str:
        """Append a node and return its unique ID.

        ``node_id`` is optional for normal execution, but lets adapters retain a
        provider/tool call ID.  User data is copied through JSON so later caller
        mutations cannot silently alter a snapshot.
        """

        kind = _non_empty("kind", kind)
        label = _non_empty("label", label)
        if scope_id is not None and not isinstance(scope_id, str):
            raise TypeError("scope_id must be a string or None")
        _check_status(status)
        input_copy = _json_copy(input, "input")
        output_copy = _json_copy(output, "output")
        error_copy = _json_copy(_normalise_error(error), "error")
        metadata_copy = _metadata_copy(metadata)
        if node_id is not None:
            node_id = _non_empty("node_id", node_id)

        with self._lock:
            if node_id is not None and node_id in self._nodes:
                raise DuplicateNodeError(f"node already exists: {node_id}")
            seq = self._next_seq_locked()
            resolved_id = node_id or self._generated_id_locked(kind, seq)

            wall_time, monotonic_ns = _now()
            node = _Node(
                id=resolved_id,
                kind=kind,
                label=label,
                scope_id=scope_id,
                status=status,
                seq=seq,
                input=input_copy,
                output=output_copy,
                error=error_copy,
                metadata=metadata_copy,
                created_wall_time=wall_time,
                created_monotonic_ns=monotonic_ns,
                updated_wall_time=wall_time,
                updated_monotonic_ns=monotonic_ns,
                transitions=[
                    {
                        "seq": seq,
                        "from": None,
                        "to": status,
                        "wall_time": wall_time,
                        "monotonic_ns": monotonic_ns,
                        "metadata": {},
                    }
                ],
            )
            if status == "running":
                node.started_wall_time = wall_time
                node.started_monotonic_ns = monotonic_ns
            if status in TERMINAL_STATUSES:
                node.finished_wall_time = wall_time
                node.finished_monotonic_ns = monotonic_ns
            self._nodes[resolved_id] = node
            self._touch_locked(wall_time, monotonic_ns)

        self._emit("dag_node_added", node_id=resolved_id, kind=kind, status=status, seq=seq)
        self._notify_mutation(
            {
                "type": "node_added",
                "seq": seq,
                "node": self.get_node(resolved_id),
            }
        )
        return resolved_id

    def add_edge(self, source: str, target: str, kind: str = "control") -> None:
        """Add an edge, rejecting dangling references, duplicates, and cycles."""

        source = _non_empty("source", source)
        target = _non_empty("target", target)
        kind = _non_empty("kind", kind)
        key = (source, target, kind)

        with self._lock:
            self._require_node_locked(source)
            self._require_node_locked(target)
            if source == target:
                raise DAGValidationError(f"self-cycle is not allowed: {source}")
            if key in self._edges:
                raise DuplicateEdgeError(f"edge already exists: {source} -[{kind}]-> {target}")
            if self._path_exists_locked(target, source):
                raise DAGValidationError(
                    f"edge would create a cycle: {source} -[{kind}]-> {target}"
                )

            seq = self._next_seq_locked()
            wall_time, monotonic_ns = _now()
            self._edges[key] = _Edge(source, target, kind, seq, wall_time, monotonic_ns)
            self._touch_locked(wall_time, monotonic_ns)

        self._emit(
            "dag_edge_added", source=source, target=target, kind=kind, seq=seq
        )
        self._notify_mutation(
            {
                "type": "edge_added",
                "seq": seq,
                "edge": self._edges[key].to_dict(),
            }
        )

    def transition(
        self,
        node_id: str,
        status: str,
        output: Any = None,
        error: Any = None,
        metadata: dict[str, Any] | None = None,
        *,
        cancellation_wins: bool = False,
    ) -> dict[str, Any]:
        """Apply one legal lifecycle transition and return the node snapshot.

        ``cancellation_wins`` is reserved for execution-result finalization.  A
        worker may finish immediately after the scheduler has acknowledged a
        cancellation.  In that race, preserve the worker result as evidence,
        but settle the lifecycle as ``cancelled`` instead of attempting the
        illegal and semantically incorrect ``cancelling -> succeeded`` edge.
        The decision is made while holding the DAG lock so cancellation and
        result commitment have one linearization point.
        """

        _check_status(status)
        output_copy = _json_copy(output, "output")
        error_copy = _json_copy(_normalise_error(error), "error")
        metadata_copy = _metadata_copy(metadata)

        with self._lock:
            node = self._require_node_locked(node_id)
            previous = node.status
            requested_status = status
            if (
                cancellation_wins
                and previous == "cancelling"
                and requested_status in TERMINAL_STATUSES
            ):
                status = "cancelled"
                if requested_status != "cancelled":
                    metadata_copy = {
                        **metadata_copy,
                        "cancellation_won": True,
                        "late_result_status": requested_status,
                    }
            if status not in _ALLOWED_TRANSITIONS[previous]:
                raise InvalidTransitionError(
                    f"invalid node transition for {node_id}: {previous} -> {status}"
                )

            seq = self._next_seq_locked()
            wall_time, monotonic_ns = _now()
            node.status = status
            node.updated_wall_time = wall_time
            node.updated_monotonic_ns = monotonic_ns
            if output is not None:
                node.output = output_copy
            if error is not None:
                node.error = error_copy
            if metadata_copy:
                node.metadata.update(metadata_copy)
            if status == "running" and node.started_wall_time is None:
                node.started_wall_time = wall_time
                node.started_monotonic_ns = monotonic_ns
            if status in TERMINAL_STATUSES:
                node.finished_wall_time = wall_time
                node.finished_monotonic_ns = monotonic_ns
            node.transitions.append(
                {
                    "seq": seq,
                    "from": previous,
                    "to": status,
                    "wall_time": wall_time,
                    "monotonic_ns": monotonic_ns,
                    "metadata": metadata_copy,
                }
            )
            self._touch_locked(wall_time, monotonic_ns)
            result = _json_clone(node.to_dict())

        self._emit(
            "dag_node_transition",
            node_id=node_id,
            previous_status=previous,
            status=status,
            seq=seq,
        )
        self._notify_mutation(
            {
                "type": "node_transition",
                "seq": seq,
                "previous_status": previous,
                "node": result,
            }
        )
        return result

    def add_mutation_listener(
        self,
        listener: Callable[[dict[str, Any]], None],
    ) -> None:
        """Subscribe to committed graph mutations.

        Listeners run after the graph lock is released.  They are observational:
        a listener failure is traced but can never roll back or fail Runtime
        execution.
        """

        if not callable(listener):
            raise TypeError("listener must be callable")
        with self._lock:
            if listener not in self._mutation_listeners:
                self._mutation_listeners.append(listener)

    def remove_mutation_listener(
        self,
        listener: Callable[[dict[str, Any]], None],
    ) -> None:
        with self._lock:
            self._mutation_listeners = [
                item for item in self._mutation_listeners if item != listener
            ]

    def _notify_mutation(self, event: dict[str, Any]) -> None:
        with self._lock:
            listeners = tuple(self._mutation_listeners)
        for listener in listeners:
            try:
                listener(_json_clone(event))
            except BaseException as exc:
                self._emit(
                    "dag_mutation_listener_failed",
                    event_type=event.get("type"),
                    seq=event.get("seq"),
                    error_type=type(exc).__name__,
                    error=str(exc),
                )

    def get_node(self, node_id: str) -> dict[str, Any]:
        """Return an isolated JSON-compatible copy of a node."""

        with self._lock:
            return _json_clone(self._require_node_locked(node_id).to_dict())

    def predecessors(self, node_id: str) -> list[str]:
        with self._lock:
            self._require_node_locked(node_id)
            ids = {edge.source for edge in self._edges.values() if edge.target == node_id}
            return sorted(ids, key=lambda item: self._nodes[item].seq)

    def successors(self, node_id: str) -> list[str]:
        with self._lock:
            self._require_node_locked(node_id)
            ids = {edge.target for edge in self._edges.values() if edge.source == node_id}
            return sorted(ids, key=lambda item: self._nodes[item].seq)

    def ready_nodes(
        self,
        scope_id: str | None = None,
        success_statuses: Iterable[str] = DEPENDENCY_SUCCESS_STATUSES,
    ) -> list[str]:
        """Return pending nodes whose predecessors completed successfully.

        This is a read-only scheduler helper.  Callers deliberately transition
        returned nodes to ``ready``/``running``; two schedulers racing on the same
        node are resolved by the state machine under the graph lock.
        """

        accepted = frozenset(success_statuses)
        unknown = accepted - NODE_STATUSES
        if unknown:
            raise ValueError(f"unknown dependency success status: {sorted(unknown)}")
        with self._lock:
            incoming: dict[str, set[str]] = {node_id: set() for node_id in self._nodes}
            for edge in self._edges.values():
                incoming[edge.target].add(edge.source)
            ready = [
                node
                for node in self._nodes.values()
                if node.status == "pending"
                and (scope_id is None or node.scope_id == scope_id)
                and all(self._nodes[parent].status in accepted for parent in incoming[node.id])
            ]
            return [node.id for node in sorted(ready, key=lambda item: item.seq)]

    def is_terminal(self, node_id: str | None = None) -> bool:
        """Check one node, or check that a non-empty graph is fully terminal."""

        with self._lock:
            if node_id is not None:
                return self._require_node_locked(node_id).status in TERMINAL_STATUSES
            return bool(self._nodes) and all(
                node.status in TERMINAL_STATUSES for node in self._nodes.values()
            )

    def unfinished_nodes(self) -> list[str]:
        with self._lock:
            return [
                node.id
                for node in sorted(self._nodes.values(), key=lambda item: item.seq)
                if node.status not in TERMINAL_STATUSES
            ]

    def validate(self) -> bool:
        """Validate identifiers, lifecycle records, dangling edges, and acyclicity."""

        with self._lock:
            for node_id, node in self._nodes.items():
                if node_id != node.id:
                    raise DAGValidationError(f"node map key does not match node id: {node_id}")
                if node.status not in NODE_STATUSES:
                    raise DAGValidationError(f"unknown status on node {node_id}: {node.status}")
                if not node.transitions or node.transitions[-1]["to"] != node.status:
                    raise DAGValidationError(f"transition history mismatch on node: {node_id}")
                transition_seqs = [item["seq"] for item in node.transitions]
                if transition_seqs != sorted(transition_seqs) or len(transition_seqs) != len(
                    set(transition_seqs)
                ):
                    raise DAGValidationError(
                        f"transition sequence is not strictly increasing on node: {node_id}"
                    )
                monotonic_times = [item["monotonic_ns"] for item in node.transitions]
                if monotonic_times != sorted(monotonic_times):
                    raise DAGValidationError(
                        f"transition monotonic time moved backwards on node: {node_id}"
                    )
                if node.status in TERMINAL_STATUSES and node.finished_wall_time is None:
                    raise DAGValidationError(f"terminal node has no finish time: {node_id}")

            seen_edge_keys: set[tuple[str, str, str]] = set()
            adjacency: dict[str, list[str]] = {node_id: [] for node_id in self._nodes}
            indegree: dict[str, int] = {node_id: 0 for node_id in self._nodes}
            for key, edge in self._edges.items():
                actual = (edge.source, edge.target, edge.kind)
                if key != actual or actual in seen_edge_keys:
                    raise DAGValidationError(f"duplicate or malformed edge: {actual}")
                seen_edge_keys.add(actual)
                if edge.source not in self._nodes or edge.target not in self._nodes:
                    raise DAGValidationError(
                        f"dangling edge: {edge.source} -[{edge.kind}]-> {edge.target}"
                    )
                if edge.source == edge.target:
                    raise DAGValidationError(f"self-cycle on node: {edge.source}")
                adjacency[edge.source].append(edge.target)
                indegree[edge.target] += 1

            queue = deque(node_id for node_id, degree in indegree.items() if degree == 0)
            visited = 0
            while queue:
                source = queue.popleft()
                visited += 1
                for target in adjacency[source]:
                    indegree[target] -= 1
                    if indegree[target] == 0:
                        queue.append(target)
            if visited != len(self._nodes):
                raise DAGValidationError("execution graph contains a cycle")
            return True

    def snapshot(self) -> dict[str, Any]:
        """Return a consistent, detached, JSON-serializable graph snapshot."""

        with self._lock:
            self.validate()
            snapshot = {
                "schema_version": self.schema_version,
                "run_id": self.run_id,
                "created_wall_time": self._created_wall_time,
                "created_monotonic_ns": self._created_monotonic_ns,
                "updated_wall_time": self._updated_wall_time,
                "updated_monotonic_ns": self._updated_monotonic_ns,
                "last_seq": self._seq,
                "terminal": bool(self._nodes)
                and all(node.status in TERMINAL_STATUSES for node in self._nodes.values()),
                "nodes": [
                    node.to_dict()
                    for node in sorted(self._nodes.values(), key=lambda item: item.seq)
                ],
                "edges": [
                    edge.to_dict()
                    for edge in sorted(self._edges.values(), key=lambda item: item.seq)
                ],
            }
            return _json_clone(snapshot)

    def save(self, path: str | Path | None = None) -> Path:
        """Atomically save a validated snapshot and return its path."""

        target = Path(path) if path is not None else self.path
        if target is None:
            raise ValueError("save path is required")
        target = target.expanduser().resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        with self._save_lock:
            snapshot = self.snapshot()
            data = json.dumps(snapshot, ensure_ascii=False, indent=2, sort_keys=True)
            temporary_name: str | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    newline="\n",
                    prefix=f".{target.name}.",
                    suffix=".tmp",
                    dir=target.parent,
                    delete=False,
                ) as handle:
                    temporary_name = handle.name
                    handle.write(data)
                    handle.write("\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary_name, target)
                temporary_name = None
            finally:
                if temporary_name is not None:
                    try:
                        os.unlink(temporary_name)
                    except FileNotFoundError:
                        pass

        self._emit("dag_snapshot_saved", path=str(target), last_seq=snapshot["last_seq"])
        return target

    def _generated_id_locked(self, kind: str, seq: int) -> str:
        stem = re.sub(r"[^A-Za-z0-9_-]+", "-", kind).strip("-").lower() or "node"
        candidate = f"{stem}-{seq:06d}"
        while candidate in self._nodes:
            candidate = f"{stem}-{uuid.uuid4().hex[:12]}"
        return candidate

    def _next_seq_locked(self) -> int:
        self._seq += 1
        return self._seq

    def _require_node_locked(self, node_id: str) -> _Node:
        try:
            return self._nodes[node_id]
        except KeyError as exc:
            raise UnknownNodeError(f"unknown node: {node_id}") from exc

    def _path_exists_locked(self, start: str, destination: str) -> bool:
        adjacency: dict[str, list[str]] = {}
        for edge in self._edges.values():
            adjacency.setdefault(edge.source, []).append(edge.target)
        pending = [start]
        seen: set[str] = set()
        while pending:
            current = pending.pop()
            if current == destination:
                return True
            if current in seen:
                continue
            seen.add(current)
            pending.extend(adjacency.get(current, ()))
        return False

    def _touch_locked(self, wall_time: float, monotonic_ns: int) -> None:
        self._updated_wall_time = wall_time
        self._updated_monotonic_ns = monotonic_ns

    def _emit(self, event: str, **data: Any) -> None:
        if self.tracer is None:
            return
        try:
            emitter = getattr(self.tracer, "emit", None)
            if emitter is not None:
                emitter(event, run_id=self.run_id, **data)
            elif callable(self.tracer):
                self.tracer(event, run_id=self.run_id, **data)
        except Exception:
            # A graph mutation has already committed. Observability is
            # best-effort and must not make the caller retry the mutation.
            return


def _now() -> tuple[float, int]:
    return time.time(), time.monotonic_ns()


def _non_empty(field_name: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value


def _check_status(status: str) -> None:
    if status not in NODE_STATUSES:
        raise ValueError(f"unknown node status: {status}")


def _metadata_copy(metadata: dict[str, Any] | None) -> dict[str, Any]:
    if metadata is None:
        return {}
    if not isinstance(metadata, dict):
        raise TypeError("metadata must be a dictionary or None")
    return _json_copy(metadata, "metadata")


def _normalise_error(error: Any) -> Any:
    if isinstance(error, BaseException):
        return {"type": type(error).__name__, "message": str(error)}
    return error


def _json_copy(value: Any, field_name: str) -> Any:
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
        return json.loads(encoded)
    except (TypeError, ValueError) as exc:
        raise TypeError(f"{field_name} must be JSON serializable: {exc}") from exc


def _json_clone(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))


__all__ = [
    "DAGError",
    "DAGValidationError",
    "DEPENDENCY_SUCCESS_STATUSES",
    "DuplicateEdgeError",
    "DuplicateNodeError",
    "ExecutionDAG",
    "InvalidTransitionError",
    "NODE_STATUSES",
    "TERMINAL_STATUSES",
    "UnknownNodeError",
]
