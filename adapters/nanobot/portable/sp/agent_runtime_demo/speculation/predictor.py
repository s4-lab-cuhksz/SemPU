from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent_runtime_demo.planning import SPAWN_SUBTASKS_TOOL_NAME
from agent_runtime_demo.types import RuntimeState


_TOKEN_RE = re.compile(r"[A-Za-z0-9_./:-]+|[\u4e00-\u9fff]")
_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+|"
    r"(?<![A-Za-z0-9_./-])[A-Za-z0-9_-]+\.[A-Za-z0-9]{1,8}"
)
_PLANNED_CALL_RE = re.compile(
    r"\b([A-Za-z_][A-Za-z0-9_-]{1,63})\s*\(\s*([A-Za-z0-9_.:-]+)\s*\)"
)
_BENCHMARK_TOOLS = {
    "bench_fetch_get",
    "bench_db_query",
    "bench_vector_search",
    "mcp__latency__bench_remote_mcp",
}


def canonical_arguments(arguments: dict[str, Any]) -> str:
    return json.dumps(arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def action_key(name: str, arguments: dict[str, Any]) -> str:
    return name + "\0" + canonical_arguments(arguments)


def tokenize(text: str) -> list[str]:
    return [item.casefold() for item in _TOKEN_RE.findall(text)]


def state_text(state: RuntimeState) -> str:
    previous_tools: list[str] = []
    recent_observations: list[str] = []
    for message in state.messages[-10:]:
        role = str(message.get("role", ""))
        if role == "tool":
            name = str(message.get("name", ""))
            if name:
                previous_tools.append(name)
            content = str(message.get("content", ""))
            if content:
                recent_observations.append(content[:500])
    return " ".join(
        [
            state.task,
            f"step_{state.step}",
            f"scope_{state.scope_id}",
            "previous_tools",
            *previous_tools[-4:],
            *recent_observations[-2:],
        ]
    )


@dataclass(slots=True)
class ActionPrediction:
    action_type: str
    tool_name: str = ""
    arguments: dict[str, Any] = field(default_factory=dict)
    confidence: float = 0.0
    rank: int = 1
    source: str = "small_cpu_classifier"

    @property
    def key(self) -> str:
        return action_key(self.tool_name, self.arguments) if self.tool_name else self.action_type

    def to_dict(self) -> dict[str, Any]:
        return {
            "action_type": self.action_type,
            "tool_name": self.tool_name or None,
            "arguments": self.arguments,
            "confidence": round(self.confidence, 8),
            "rank": self.rank,
            "source": self.source,
        }


class SmallActionPredictor:
    """Dependency-free multinomial NB plus argument-example retrieval.

    The persisted model is deliberately JSON rather than a pickle.  It is safe
    to inspect, cheap to load on CPU, and keeps the optional speculation path
    independent from scikit-learn.
    """

    def __init__(self, model: dict[str, Any]):
        if model.get("schema_version") != "agent-speculator-model/v1":
            raise ValueError("unsupported speculation model schema")
        self.model = model
        self.action_model = dict(model.get("action_model") or {})
        self.tool_model = dict(model.get("tool_model") or {})
        self.examples = list(model.get("argument_examples") or [])

    @classmethod
    def load(cls, path: Path) -> "SmallActionPredictor":
        return cls(json.loads(path.read_text(encoding="utf-8")))

    def predict(self, state: RuntimeState, top_k: int = 3) -> list[ActionPrediction]:
        text = state_text(state)
        tokens = tokenize(text)
        planned = self._next_planned_call(state)
        if planned is not None:
            if planned[0] == "final_answer":
                return [ActionPrediction("final_answer", confidence=0.999, source="planned_sequence_extractor")]
            return [
                ActionPrediction(
                    "tool_call",
                    tool_name=planned[0],
                    arguments={"case_id": planned[1]},
                    confidence=0.999,
                    source="planned_sequence_extractor",
                )
            ]
        action_scores = self._probabilities(self.action_model, tokens)
        if not action_scores:
            return []
        best_action, action_probability = action_scores[0]
        has_tool_observation = any(
            str(message.get("role", "")) == "tool" for message in state.messages
        )
        known_tools = set((self.tool_model.get("labels") or {}).keys()) | {
            "read_file",
            "list_files",
            "search_text",
            SPAWN_SUBTASKS_TOOL_NAME,
            *_BENCHMARK_TOOLS,
        }
        explicit_tools = [
            name
            for name in known_tools
            if re.search(rf"\b(?:use|call|invoke)\s+{re.escape(name)}\b", state.task, re.IGNORECASE)
            or re.search(rf"\b{re.escape(name)}\s*\(", state.task)
        ]
        if explicit_tools and not has_tool_observation:
            best_action = (
                "dag_expand"
                if SPAWN_SUBTASKS_TOOL_NAME in explicit_tools
                else "tool_call"
            )
            action_probability = max(action_probability, 0.99)
        if best_action == "final_answer":
            return [ActionPrediction(best_action, confidence=action_probability)]

        tool_scores = self._probabilities(self.tool_model, tokens)
        if not tool_scores:
            return [ActionPrediction(best_action, confidence=action_probability)]
        if explicit_tools:
            probabilities = dict(tool_scores)
            tool_scores = [
                (name, 1.0)
                for name in explicit_tools
            ] + [
                (name, probability * 0.01)
                for name, probability in tool_scores
                if name not in explicit_tools
            ]

        query = set(tokens)
        candidates: list[ActionPrediction] = []
        for tool_name, tool_probability in tool_scores[: max(3, top_k)]:
            for arguments in self._heuristic_arguments(tool_name, text):
                candidates.append(
                    ActionPrediction(
                        "tool_call",
                        tool_name=tool_name,
                        arguments=arguments,
                        confidence=action_probability * tool_probability,
                        source="small_cpu_classifier+argument_extractor",
                    )
                )
            examples = self._nearest_examples(tool_name, query, limit=max(2, top_k))
            if not examples:
                candidates.append(
                    ActionPrediction(
                        "dag_expand" if tool_name == SPAWN_SUBTASKS_TOOL_NAME else "tool_call",
                        tool_name=tool_name,
                        confidence=action_probability * tool_probability * 0.25,
                    )
                )
                continue
            for example, similarity in examples:
                confidence = action_probability * tool_probability * max(0.1, similarity)
                candidates.append(
                    ActionPrediction(
                        "dag_expand" if tool_name == SPAWN_SUBTASKS_TOOL_NAME else "tool_call",
                        tool_name=tool_name,
                        arguments=dict(example.get("arguments") or {}),
                        confidence=confidence,
                    )
                )

        unique: dict[str, ActionPrediction] = {}
        for candidate in candidates:
            current = unique.get(candidate.key)
            if current is None or candidate.confidence > current.confidence:
                unique[candidate.key] = candidate
        ranked = sorted(unique.values(), key=lambda item: item.confidence, reverse=True)
        best_per_tool: list[ActionPrediction] = []
        seen_tools: set[str] = set()
        for candidate in ranked:
            if candidate.tool_name in seen_tools:
                continue
            best_per_tool.append(candidate)
            seen_tools.add(candidate.tool_name)
        ordered = best_per_tool[:top_k]
        if len(ordered) < top_k:
            selected_keys = {item.key for item in ordered}
            ordered.extend(
                item for item in ranked if item.key not in selected_keys
            )
            ordered = ordered[:top_k]
        for rank, candidate in enumerate(ordered, start=1):
            candidate.rank = rank
        return ordered

    @staticmethod
    def _next_planned_call(state: RuntimeState) -> tuple[str, str] | None:
        plan = [
            (name, case_id)
            for name, case_id in _PLANNED_CALL_RE.findall(state.task)
            if name in _BENCHMARK_TOOLS
        ]
        if not plan:
            return None
        completed: list[tuple[str, str]] = []
        for message in state.messages:
            if str(message.get("role") or "") != "assistant":
                continue
            for raw_call in message.get("tool_calls") or []:
                function = raw_call.get("function") or {}
                name = str(function.get("name") or raw_call.get("name") or "")
                raw_arguments = function.get("arguments") or raw_call.get("arguments") or {}
                if isinstance(raw_arguments, str):
                    try:
                        arguments = json.loads(raw_arguments)
                    except json.JSONDecodeError:
                        arguments = {}
                else:
                    arguments = raw_arguments if isinstance(raw_arguments, dict) else {}
                case_id = str(arguments.get("case_id") or "")
                if name and case_id:
                    completed.append((name, case_id))
        remaining = list(plan)
        for call in completed:
            if call in remaining:
                remaining.remove(call)
        return remaining[0] if remaining else ("final_answer", "")

    @staticmethod
    def _heuristic_arguments(tool_name: str, text: str) -> list[dict[str, Any]]:
        raw_paths = [item.rstrip(".,;:)]}\"'") for item in _PATH_RE.findall(text)]
        paths = list(dict.fromkeys(item for item in raw_paths if item and not item.startswith("http")))
        if tool_name == "read_file":
            return [{"path": path} for path in paths[:8]]
        if tool_name == "list_files":
            if paths:
                return [{"path": path} for path in paths[:8]]
            return [{"path": "."}]
        return []

    @staticmethod
    def _probabilities(model: dict[str, Any], tokens: list[str]) -> list[tuple[str, float]]:
        labels = dict(model.get("labels") or {})
        vocabulary_size = max(1, int(model.get("vocabulary_size") or 1))
        document_count = max(1, sum(int(item.get("documents") or 0) for item in labels.values()))
        vocabulary = {
            token
            for data in labels.values()
            for token in dict(data.get("tokens") or {})
        }
        observed_tokens = [token for token in tokens if token in vocabulary]
        log_scores: dict[str, float] = {}
        for label, data in labels.items():
            documents = int(data.get("documents") or 0)
            if documents <= 0:
                continue
            counts = dict(data.get("tokens") or {})
            total = int(data.get("total_tokens") or 0)
            score = math.log((documents + 1) / (document_count + len(labels)))
            denominator = total + vocabulary_size
            for token in observed_tokens:
                score += math.log((int(counts.get(token) or 0) + 1) / denominator)
            log_scores[label] = score
        if not log_scores:
            return []
        maximum = max(log_scores.values())
        unnormalised = {label: math.exp(score - maximum) for label, score in log_scores.items()}
        total_probability = sum(unnormalised.values()) or 1.0
        return sorted(
            ((label, value / total_probability) for label, value in unnormalised.items()),
            key=lambda item: item[1],
            reverse=True,
        )

    def _nearest_examples(
        self,
        tool_name: str,
        query: set[str],
        *,
        limit: int,
    ) -> list[tuple[dict[str, Any], float]]:
        scored: list[tuple[float, dict[str, Any]]] = []
        for example in self.examples:
            if example.get("tool_name") != tool_name:
                continue
            example_tokens = set(example.get("feature_tokens") or [])
            union = query | example_tokens
            similarity = len(query & example_tokens) / len(union) if union else 0.0
            scored.append((similarity, example))
        scored.sort(
            key=lambda item: (
                item[0],
                int(item[1].get("frequency") or 1),
            ),
            reverse=True,
        )
        return [(example, similarity) for similarity, example in scored[:limit]]
