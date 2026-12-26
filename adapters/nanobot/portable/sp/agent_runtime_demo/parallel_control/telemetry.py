from __future__ import annotations

from typing import Any, Protocol

from agent_runtime_demo.tracing import JsonlTracer


class ParallelTelemetry(Protocol):
    def record(self, event: str, payload: dict[str, Any]) -> None:
        ...


class NullParallelTelemetry:
    def record(self, event: str, payload: dict[str, Any]) -> None:
        return None


class TracerParallelTelemetry:
    def __init__(self, tracer: JsonlTracer):
        self._tracer = tracer

    def record(self, event: str, payload: dict[str, Any]) -> None:
        self._tracer.emit(event, **payload)
