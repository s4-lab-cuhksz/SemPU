from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_runtime_demo.tools.base import ToolConcurrency, ToolExecutionContext


@dataclass(frozen=True, slots=True)
class LatencyCase:
    delay_ms: float
    payload: str


class ReadonlyLatencyBenchmarkTool:
    """Opt-in controlled benchmark tool; never registered by default."""

    speculation_safe = True
    parallel_safe = True
    read_only = True

    def __init__(self, name: str, category: str, cases: dict[str, LatencyCase]):
        self.name = name
        self.category = category
        self.cases = cases
        self.concurrency_key = f"latency-benchmark:{name}"

    def schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": (
                    f"Controlled read-only {self.category} benchmark. "
                    "Call with exactly one configured case_id."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "case_id": {"type": "string", "enum": sorted(self.cases)},
                    },
                    "required": ["case_id"],
                    "additionalProperties": False,
                },
            },
        }

    def execution_policy(self, _arguments: dict[str, Any]) -> ToolConcurrency:
        return ToolConcurrency(
            parallel_safe=True,
            read_only=True,
            concurrency_key=self.concurrency_key,
            safety_hints={"benchmark_only": True, "category": self.category},
        )

    def execute(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return self._execute(arguments, None)

    def execute_with_context(
        self,
        arguments: dict[str, Any],
        context: ToolExecutionContext,
    ) -> dict[str, Any]:
        return self._execute(arguments, context)

    def _execute(
        self,
        arguments: dict[str, Any],
        context: ToolExecutionContext | None,
    ) -> dict[str, Any]:
        case_id = str(arguments.get("case_id") or "")
        case = self.cases.get(case_id)
        if case is None:
            return {"ok": False, "error": f"unknown case_id: {case_id}"}
        started = time.perf_counter()
        deadline = started + case.delay_ms / 1000.0
        while True:
            if context is not None:
                context.raise_if_cancelled()
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                break
            time.sleep(min(0.01, remaining))
        workload = self._workload(case_id, case.payload)
        return {
            "ok": True,
            "category": self.category,
            "case_id": case_id,
            "configured_delay_ms": case.delay_ms,
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 3),
            "result": workload,
        }

    def _workload(self, case_id: str, payload: str) -> str:
        if self.category == "readonly_database":
            connection = sqlite3.connect(":memory:")
            try:
                connection.execute("create table facts(k text primary key, v text)")
                connection.execute("insert into facts values (?, ?)", (case_id, payload))
                row = connection.execute("select v from facts where k = ?", (case_id,)).fetchone()
                return str(row[0]) if row else ""
            finally:
                connection.close()
        if self.category == "rag_vector_search":
            query = [((index * 17 + len(case_id)) % 101) / 101 for index in range(64)]
            best = (-1.0, "")
            for document in range(64):
                vector = [((document * 13 + index * 7) % 103) / 103 for index in range(64)]
                dot = sum(a * b for a, b in zip(query, vector))
                norm = math.sqrt(sum(a * a for a in query) * sum(b * b for b in vector)) or 1.0
                score = dot / norm
                if score > best[0]:
                    best = (score, f"doc-{document}:{payload}")
            return best[1]
        digest = hashlib.sha256(f"{self.category}:{case_id}:{payload}".encode()).hexdigest()[:16]
        return f"{payload}:{digest}"


def load_latency_benchmark_tools(path: Path) -> list[ReadonlyLatencyBenchmarkTool]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    tools: list[ReadonlyLatencyBenchmarkTool] = []
    for item in payload.get("native_tools") or []:
        name = str(item.get("name") or "")
        category = str(item.get("category") or "")
        raw_cases = item.get("cases") or {}
        if not name or not category or not isinstance(raw_cases, dict):
            raise ValueError("invalid latency benchmark tool configuration")
        cases = {
            str(case_id): LatencyCase(
                delay_ms=float(case["delay_ms"]),
                payload=str(case.get("payload") or case_id),
            )
            for case_id, case in raw_cases.items()
        }
        tools.append(ReadonlyLatencyBenchmarkTool(name, category, cases))
    return tools
