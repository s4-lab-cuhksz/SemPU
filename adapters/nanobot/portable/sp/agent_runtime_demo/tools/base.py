from __future__ import annotations

from dataclasses import dataclass, field
import threading
from typing import Any, Protocol


class ToolCancelled(RuntimeError):
    """Raised when a cooperative tool execution acknowledges cancellation."""


@dataclass(frozen=True, slots=True)
class ToolExecutionContext:
    node_id: str
    call_id: str
    scope_id: str
    cancel_event: threading.Event

    @property
    def cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def raise_if_cancelled(self) -> None:
        if self.cancelled:
            raise ToolCancelled("tool cancellation requested")


@dataclass(frozen=True, slots=True)
class ToolConcurrency:
    """Conservative execution metadata understood by :class:`ToolRegistry`.

    Tools that do not publish metadata are deliberately treated as mutable and
    registry-serial.  ``safety_hints`` are informational only; callers must not
    use them as authorization to relax the executable policy.
    """

    parallel_safe: bool = False
    read_only: bool = False
    concurrency_key: str | None = None
    safety_hints: dict[str, Any] = field(default_factory=dict)

    @property
    def serialization_key(self) -> str | None:
        """Backward-friendly descriptive alias for ``concurrency_key``."""

        return self.concurrency_key


class Tool(Protocol):
    name: str

    def schema(self) -> dict[str, Any]: ...

    def execute(self, arguments: dict[str, Any]) -> dict[str, Any]: ...
