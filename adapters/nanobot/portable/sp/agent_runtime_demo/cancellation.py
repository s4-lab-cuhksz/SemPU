from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any


CancelCallback = Callable[[str], None]


class CancellationScope:
    """Hierarchical cooperative cancellation shared by one runtime scope."""

    def __init__(
        self,
        scope_id: str,
        *,
        parent: "CancellationScope | None" = None,
        event: threading.Event | None = None,
    ) -> None:
        self.scope_id = scope_id
        self.parent = parent
        self.event = event or threading.Event()
        self._lock = threading.RLock()
        self._children: set[CancellationScope] = set()
        self._reason = ""
        if parent is not None:
            parent._add_child(self)
            if parent.is_cancelled:
                self.cancel(parent.reason or "parent scope cancelled")

    @property
    def is_cancelled(self) -> bool:
        return self.event.is_set()

    @property
    def reason(self) -> str:
        with self._lock:
            return self._reason

    def child(self, scope_id: str) -> "CancellationScope":
        return CancellationScope(scope_id, parent=self)

    def cancel(self, reason: str = "cancellation requested") -> bool:
        with self._lock:
            first_request = not self.event.is_set()
            if first_request:
                self._reason = reason
                self.event.set()
            children = list(self._children)
        for child in children:
            child.cancel(reason)
        return first_request

    def close(self) -> None:
        parent = self.parent
        if parent is not None:
            parent._remove_child(self)

    def _add_child(self, child: "CancellationScope") -> None:
        with self._lock:
            self._children.add(child)

    def _remove_child(self, child: "CancellationScope") -> None:
        with self._lock:
            self._children.discard(child)


@dataclass(slots=True)
class ExecutionHandle:
    """Non-serializable live resources for one persisted DAG node."""

    node_id: str
    scope: CancellationScope
    kind: str
    cancel_callbacks: list[CancelCallback] = field(default_factory=list)
    future: Any = None
    metadata: dict[str, Any] = field(default_factory=dict)
    cancel_requested: bool = False
    cancel_reason: str = ""


class ExecutionRegistry:
    """Thread-safe address book from DAG node ids to live execution resources."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._handles: dict[str, ExecutionHandle] = {}

    def register(
        self,
        node_id: str,
        scope: CancellationScope,
        *,
        kind: str,
        cancel: CancelCallback | None = None,
        future: Any = None,
        metadata: dict[str, Any] | None = None,
    ) -> ExecutionHandle:
        with self._lock:
            handle = self._handles.get(node_id)
            if handle is None:
                handle = ExecutionHandle(node_id=node_id, scope=scope, kind=kind)
                self._handles[node_id] = handle
            elif handle.scope is not scope:
                raise ValueError(f"execution handle scope mismatch: {node_id}")
            if cancel is not None and cancel not in handle.cancel_callbacks:
                handle.cancel_callbacks.append(cancel)
            if future is not None:
                handle.future = future
            if metadata:
                handle.metadata.update(metadata)
            return handle

    def unregister(self, node_id: str) -> None:
        with self._lock:
            self._handles.pop(node_id, None)

    def request_cancel(self, node_id: str, reason: str) -> bool:
        with self._lock:
            handle = self._handles.get(node_id)
            if handle is None:
                return False
            handle.cancel_requested = True
            handle.cancel_reason = reason
            future = handle.future
            callbacks = list(handle.cancel_callbacks)
        handle.scope.cancel(reason)
        if future is not None:
            future.cancel()
        for callback in callbacks:
            callback(reason)
        return True

    def request_cancel_many(self, node_ids: list[str], reason: str) -> list[str]:
        return [node_id for node_id in node_ids if self.request_cancel(node_id, reason)]

    def active_node_ids(self) -> list[str]:
        with self._lock:
            return sorted(self._handles)

    def snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {
                    "node_id": handle.node_id,
                    "scope_id": handle.scope.scope_id,
                    "kind": handle.kind,
                    "cancel_requested": handle.cancel_requested,
                    "cancel_reason": handle.cancel_reason,
                    "has_future": handle.future is not None,
                    "metadata": dict(handle.metadata),
                }
                for handle in sorted(self._handles.values(), key=lambda item: item.node_id)
            ]


__all__ = ["CancellationScope", "ExecutionHandle", "ExecutionRegistry"]
