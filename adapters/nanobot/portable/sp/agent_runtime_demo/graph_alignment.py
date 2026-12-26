from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from typing import Any

from .planning import InvalidTaskPlan, TaskPlan, parse_task_plan


@dataclass(frozen=True, slots=True)
class ValidationScore:
    score: float
    accepted: bool
    json_valid: bool
    schema_valid: bool
    exact_match: bool
    policy_match: bool
    node_f1: float
    edge_f1: float
    task_coverage: float
    errors: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def extract_json_object(text: str) -> dict[str, Any]:
    """Extract the first complete JSON object from a model completion."""
    candidate = text.strip()
    candidate = re.sub(r"^```(?:json)?\s*", "", candidate, flags=re.IGNORECASE)
    candidate = re.sub(r"\s*```$", "", candidate)
    decoder = json.JSONDecoder()
    for offset, char in enumerate(candidate):
        if char != "{":
            continue
        try:
            value, _ = decoder.raw_decode(candidate[offset:])
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    raise ValueError("completion does not contain a JSON object")


def _f1(expected: set[Any], actual: set[Any]) -> float:
    if not expected and not actual:
        return 1.0
    if not expected or not actual:
        return 0.0
    overlap = len(expected & actual)
    precision = overlap / len(actual)
    recall = overlap / len(expected)
    return 2 * precision * recall / (precision + recall) if overlap else 0.0


def _edges(plan: TaskPlan) -> set[tuple[str, str]]:
    return {
        (dependency, subtask.id)
        for subtask in plan.subtasks
        for dependency in subtask.depends_on
    }


def _task_terms(plan: TaskPlan) -> set[str]:
    terms: set[str] = set()
    for subtask in plan.subtasks:
        terms.update(re.findall(r"[A-Za-z][A-Za-z0-9_-]{2,}|[\u4e00-\u9fff]{2,}", subtask.task.lower()))
    return terms


def score_completion(
    completion: str,
    reference: dict[str, Any],
    *,
    max_subtasks: int = 8,
    acceptance_threshold: float = 0.72,
) -> ValidationScore:
    errors: list[str] = []
    try:
        candidate = extract_json_object(completion)
    except (TypeError, ValueError) as exc:
        return ValidationScore(0.0, False, False, False, False, False, 0.0, 0.0, 0.0, (str(exc),))

    try:
        candidate_plan = parse_task_plan(candidate, max_subtasks=max_subtasks)
    except (InvalidTaskPlan, TypeError, ValueError) as exc:
        return ValidationScore(0.15, False, True, False, False, False, 0.0, 0.0, 0.0, (str(exc),))

    reference_plan = parse_task_plan(reference, max_subtasks=max_subtasks)
    expected_nodes = {item.id for item in reference_plan.subtasks}
    actual_nodes = {item.id for item in candidate_plan.subtasks}
    node_f1 = _f1(expected_nodes, actual_nodes)
    edge_f1 = _f1(_edges(reference_plan), _edges(candidate_plan))
    expected_terms = _task_terms(reference_plan)
    actual_terms = _task_terms(candidate_plan)
    task_coverage = len(expected_terms & actual_terms) / max(1, len(expected_terms))
    policy_match = (
        candidate_plan.failure_policy == reference_plan.failure_policy
        and candidate_plan.join_policy == reference_plan.join_policy
        and candidate_plan.acceptance_policy == reference_plan.acceptance_policy
        and candidate_plan.quorum == reference_plan.quorum
        and candidate_plan.deadline_seconds == reference_plan.deadline_seconds
    )
    exact_match = candidate == reference
    score = (
        0.15
        + 0.25
        + 0.15 * float(policy_match)
        + 0.15 * node_f1
        + 0.20 * edge_f1
        + 0.10 * task_coverage
    )
    score = round(min(1.0, score), 6)
    if not policy_match:
        errors.append("policy mismatch")
    if node_f1 < 1.0:
        errors.append("node mismatch")
    if edge_f1 < 1.0:
        errors.append("edge mismatch")
    return ValidationScore(
        score,
        score >= acceptance_threshold,
        True,
        True,
        exact_match,
        policy_match,
        round(node_f1, 6),
        round(edge_f1, 6),
        round(task_coverage, 6),
        tuple(errors),
    )


def build_user_message(record: dict[str, Any]) -> str:
    instruction = str(record.get("instruction", "")).strip()
    input_text = str(record.get("input", "")).strip()
    return instruction if not input_text else f"{instruction}\n\n{input_text}"
