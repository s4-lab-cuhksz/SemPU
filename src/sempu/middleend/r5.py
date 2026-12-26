"""Project the controller's verified frontier to the R5 checkpoint's wire format."""

from __future__ import annotations

import copy
import json
from typing import Any

from sempu.frontend.dynamic_frontier import canonical_work_unit_id
from sempu.middleend.parallel_control_v2 import DecisionContextV2

MODEL = "Qwen3-8B-R5"
SCHEMA = "semserve.value8b.compact.v1"
# Keep the installed runtime independent of the training checkout. Regression
# tests compare this string byte-for-byte with training/value-r5/system.txt.
SYSTEM = (
    "Judge whether the given runtime-admitted frontier is worth executing in parallel. "
    "Consider possible task-quality improvement, useful overlap, branch difficulty and "
    "remaining length, load balance, shared context and coordination. Independence is a "
    "prerequisite, not sufficient value. Do not assume missing workload estimates. "
    "Short or easy work is not automatically rejected. Return one JSON object containing "
    "only the boolean field worth_parallel."
)
OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {"worth_parallel": {"type": "boolean"}},
    "required": ["worth_parallel"],
    "additionalProperties": False,
}
_FIELDS = (
    "id", "kind", "goal", "needs", "read_set", "write_set", "owned_outputs",
    "completion_contract", "coding_ready", "validation_ready",
)


def packet(context: DecisionContextV2, *, task_model: str, thinking: str,
           include_profiles: bool) -> dict[str, Any]:
    """Use the same candidates, order and cap as ControllerV2.evaluate."""
    verified = context.frontier_memory.get("verified_classifier_state") or {}
    frontier = verified.get("dynamic_frontier") or {}
    ids = frontier.get("safe_candidate_ids") or []
    width = frontier.get("safe_width")
    if (frontier.get("schema_version") != "semserve.dynamic-frontier.v2"
            or type(width) is not int or not isinstance(ids, list)
            or width != len(ids) or len(set(ids)) != width
            or min(context.maximum_width, width) < 2):
        raise ValueError("R5 requires a verified compatible frontier")
    candidates = [
        {k: copy.deepcopy(row[k]) for k in _FIELDS if k in row}
        for row in frontier.get("ready_candidates", []) if row.get("id") in ids
    ]
    if len(candidates) != width or {c["id"] for c in candidates} != set(ids):
        raise ValueError("R5 candidate IDs disagree with the verified frontier")
    candidates = candidates[:context.maximum_width]
    claims = (verified.get("llm_reported_state") or {}).get("ready_claims", [])
    profiles = {
        canonical_work_unit_id(row.get("work_unit_id")): row for row in claims
    } if include_profiles else {}
    estimates = {}
    for item in candidates:
        claim = profiles.get(canonical_work_unit_id(item["id"]), {})
        # Null is an explicit missing estimate in the empirical validation data.
        estimates[item["id"]] = {
            "difficulty": claim.get("difficulty") if claim.get("difficulty") in ("low", "medium", "high") else None,
            "length": claim.get("length") if claim.get("length") in ("short", "medium", "long") else None,
        }
    return {
        "schema": SCHEMA,
        "original_task": context.task,
        "execution_backend": {"model": task_model, "thinking": thinking},
        "frontier": {"safe_width": len(candidates), "candidates": candidates},
        "branch_profiles": estimates,
        "runtime": {
            "fork_mode": "full_history_fork",
            # An expansion is counted before dispatch, even if the plan fails.
            "completed_prior_waves": sum(
                node.get("kind") == "join" and node.get("status") in ("done", "succeeded")
                for node in context.dag_nodes
            ),
        },
    }


def parse_decision(content: str) -> dict[str, bool]:
    def decision_object(pairs):
        if len(pairs) != 1 or pairs[0][0] != "worth_parallel" or type(pairs[0][1]) is not bool:
            raise ValueError("R5 requires exactly one boolean worth_parallel")
        return dict(pairs)

    value = json.loads(content, object_pairs_hook=decision_object)
    if not isinstance(value, dict):
        raise ValueError("R5 requires a JSON decision object")
    return value
