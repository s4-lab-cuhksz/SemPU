from __future__ import annotations

import copy
from dataclasses import replace
from typing import Any

from agent_runtime_demo.planning import (
    SPAWN_SUBTASKS_SCHEMA,
    InvalidTaskPlan,
    SubtaskSpec,
    TaskPlan,
    parse_task_plan,
)

from .contracts import ParallelOffer, ParallelPlanDecision, SerialDecision


CHOOSE_EXECUTION_MODE_TOOL_NAME = "choose_execution_mode"


class InvalidExecutionModeDecision(ValueError):
    pass


def build_execution_mode_schema(offer: ParallelOffer) -> dict[str, Any]:
    plan_schema = copy.deepcopy(SPAWN_SUBTASKS_SCHEMA["function"]["parameters"])
    plan_schema["properties"]["subtasks"]["maxItems"] = offer.maximum_width
    plan_schema["properties"]["quorum"]["maximum"] = offer.maximum_width
    validators = plan_schema["properties"]["acceptance_policy"]["properties"][
        "validators"
    ]
    validators["description"] = "Use only validator references authorized by this offer."
    if offer.allowed_validator_refs:
        validators["items"]["enum"] = list(offer.allowed_validator_refs)
    else:
        validators["maxItems"] = 0
    return {
        "type": "function",
        "function": {
            "name": CHOOSE_EXECUTION_MODE_TOOL_NAME,
            "description": (
                "Accept or reject one Runtime parallelization offer. Serial and "
                "parallel decisions are mutually exclusive. A parallel decision "
                "must include the complete supported TaskPlan and must not include "
                "Runtime-owned identity, routing, retry, cancellation, or resource fields."
            ),
            "parameters": {
                "oneOf": [
                    {
                        "type": "object",
                        "properties": {
                            "offer_id": {"type": "string", "enum": [offer.offer_id]},
                            "decision": {"type": "string", "const": "serial"},
                            "reason_code": {
                                "type": "string",
                                "enum": [
                                    "dependent_steps",
                                    "low_expected_gain",
                                    "redundant_paths",
                                    "single_local_repair",
                                    "resource_sensitive",
                                ],
                            },
                            "serial_action": {
                                "type": "string",
                                "enum": ["retry", "continue", "synthesize"],
                            },
                        },
                        "required": [
                            "offer_id",
                            "decision",
                            "reason_code",
                            "serial_action",
                        ],
                        "additionalProperties": False,
                    },
                    {
                        "type": "object",
                        "properties": {
                            "offer_id": {"type": "string", "enum": [offer.offer_id]},
                            "decision": {"type": "string", "const": "parallel"},
                            "reason_code": {
                                "type": "string",
                                "enum": [
                                    "independent_subtasks",
                                    "independent_alternatives",
                                    "ranked_candidates",
                                    "consensus_needed",
                                    "partial_dependency_graph",
                                ],
                            },
                            "plan": plan_schema,
                        },
                        "required": ["offer_id", "decision", "reason_code", "plan"],
                        "additionalProperties": False,
                    },
                ]
            },
        },
    }


def parse_execution_mode_decision(
    arguments: dict[str, Any],
    offer: ParallelOffer,
    *,
    max_subtasks: int,
) -> SerialDecision | ParallelPlanDecision:
    if not isinstance(arguments, dict):
        raise InvalidExecutionModeDecision("execution-mode decision must be an object")
    if arguments.get("offer_id") != offer.offer_id:
        raise InvalidExecutionModeDecision("offer_id is stale or does not match")
    decision = arguments.get("decision")
    if decision == "serial":
        allowed = {"offer_id", "decision", "reason_code", "serial_action"}
        unknown = sorted(set(arguments) - allowed)
        if unknown:
            raise InvalidExecutionModeDecision(
                "serial decision contains unsupported fields: " + ", ".join(unknown)
            )
        reason = str(arguments.get("reason_code") or "")
        action = str(arguments.get("serial_action") or "")
        if reason not in {
            "dependent_steps",
            "low_expected_gain",
            "redundant_paths",
            "single_local_repair",
            "resource_sensitive",
        }:
            raise InvalidExecutionModeDecision("unsupported serial reason_code")
        if action not in {"retry", "continue", "synthesize"}:
            raise InvalidExecutionModeDecision("unsupported serial_action")
        return SerialDecision(offer.offer_id, reason, action)
    if decision != "parallel":
        raise InvalidExecutionModeDecision("decision must be serial or parallel")
    allowed = {"offer_id", "decision", "reason_code", "plan"}
    unknown = sorted(set(arguments) - allowed)
    if unknown:
        raise InvalidExecutionModeDecision(
            "parallel decision contains unsupported fields: " + ", ".join(unknown)
        )
    reason = str(arguments.get("reason_code") or "")
    if reason not in {
        "independent_subtasks",
        "independent_alternatives",
        "ranked_candidates",
        "consensus_needed",
        "partial_dependency_graph",
    }:
        raise InvalidExecutionModeDecision("unsupported parallel reason_code")
    try:
        plan = parse_task_plan(
            arguments.get("plan"),
            max_subtasks=min(max_subtasks, offer.maximum_width),
            strict_model_contract=True,
        )
    except InvalidTaskPlan as exc:
        raise InvalidExecutionModeDecision(str(exc)) from exc
    unauthorized = sorted(
        set(plan.acceptance_policy.validators) - set(offer.allowed_validator_refs)
    )
    if unauthorized:
        raise InvalidExecutionModeDecision(
            "plan references validators not authorized by the offer: "
            + ", ".join(unauthorized)
        )

    # Model labels remain useful for trace interpretation, but execution IDs
    # are minted by Runtime from the unforgeable offer ID.
    prefix = "pc-" + offer.offer_id.rsplit("-", 1)[-1][:8]
    logical_to_runtime = {
        spec.id: f"{prefix}-{index:02d}"
        for index, spec in enumerate(plan.subtasks, start=1)
    }
    runtime_subtasks = tuple(
        replace(
            spec,
            id=logical_to_runtime[spec.id],
            depends_on=tuple(logical_to_runtime[item] for item in spec.depends_on),
        )
        for spec in plan.subtasks
    )
    runtime_plan = replace(plan, subtasks=runtime_subtasks)
    return ParallelPlanDecision(
        offer_id=offer.offer_id,
        reason_code=reason,
        plan=runtime_plan,
        logical_to_runtime_ids=logical_to_runtime,
    )


def render_parallel_offer_prompt(offer: ParallelOffer) -> str:
    return (
        "[RUNTIME_PARALLEL_OFFER]\n"
        f"offer_id: {offer.offer_id}\n"
        f"maximum_width: {offer.maximum_width}\n"
        f"target_branch: {offer.branch_id}\n"
        f"recommended_pattern: {offer.prediction.recommended_pattern}\n"
        f"beneficial_probability: {offer.prediction.beneficial_probability:.4f}\n"
        f"validation_evidence: {offer.validation_summary[:2000]}\n\n"
        "This offer is a Runtime instruction to use parallel execution. Use the "
        "choose_execution_mode tool exactly once and select parallel. Produce a "
        "valid plan whose branches preserve the original task contract and do "
        "not choose serial while this offer is pending."
    )
