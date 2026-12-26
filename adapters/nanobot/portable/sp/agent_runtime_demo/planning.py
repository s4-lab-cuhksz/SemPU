from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
from typing import Any


SPAWN_SUBTASKS_TOOL_NAME = "spawn_subtasks"
POLICY_SCHEMA_VERSION = "semserve.dag-policy.v1"
MAX_SUBTASK_ID_LENGTH = 64
MAX_SUBTASK_TASK_LENGTH = 8192
MAX_DEADLINE_SECONDS = 300.0
SUBTASK_ID_PATTERN = r"^[A-Za-z][A-Za-z0-9_-]{0,63}$"

PLAN_FIELDS = frozenset(
    {
        "policy_version",
        "subtasks",
        "failure_policy",
        "join_policy",
        "acceptance_policy",
        "quorum",
        "top_k",
        "deadline_seconds",
    }
)
SUBTASK_FIELDS = frozenset(
    {"id", "task", "depends_on", "input_refs", "inputs", "completion_contract"}
)
ACCEPTANCE_FIELDS = frozenset({"operator", "validators", "minimum_score"})
COMPLETION_CONTRACT_FIELDS = frozenset({
    "required_artifact_kinds", "required_artifact_paths", "required_test_targets"
})
RACING_JOIN_POLICIES = frozenset(
    {"any_completed_success", "any_accepted", "best_score", "quorum", "deadline"}
)

FAILURE_POLICY_DESCRIPTION = (
    "Failure propagation only. Use continue to let independent siblings finish after "
    "a branch failure. Use fail_fast when any non-success makes remaining work useless."
)

JOIN_POLICY_DESCRIPTION = (
    "Completion semantics, independent from failure propagation. Use all_terminal when "
    "all branches contribute; any_completed_success for an unvalidated latency race; "
    "any_accepted when the first candidate that passes acceptance wins; best_score to "
    "select the highest validated score; top_k to retain the k highest validated "
    "candidates after all branches finish; quorum when enough accepted candidates agree; "
    "or deadline to select the best accepted candidate at the time limit. Racing join "
    "policies require at least two distinct, independent subtasks without depends_on "
    "edges. For one delegated branch, use all_terminal or execute serially."
)

ACCEPTANCE_POLICY_DESCRIPTION = (
    "Runtime-owned candidate validation. Plans may only reference trusted validator IDs "
    "registered by the application; they cannot submit executable commands."
)

HIERARCHICAL_DECOMPOSITION_DESCRIPTION = (
    "Do not include a downstream subtask when its concrete inputs depend on an unresolved "
    "tool result. First execute the prerequisite tool in the parent turn. After its result "
    "arrives, call spawn_subtasks with only the now fully specified independent children. "
    "Within one call, depends_on expresses execution ordering only among children whose "
    "concrete inputs are already known; it does not pass predecessor outputs or create "
    "inputs for a future child. Copy concrete values required by downstream tools, such "
    "as identifiers, ranks, paths, or keys, from prior results into each child task. Do "
    "not emit placeholder children for unresolved future "
    "fan-out, and do not rely on a child Runtime to decompose such placeholders."
)


SPAWN_SUBTASKS_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": SPAWN_SUBTASKS_TOOL_NAME,
        "description": (
            "Schedule fully specified independent or dependency-ordered child-agent tasks. "
            "Ready child tasks run concurrently, and the runtime joins or "
            "cancels branches according to independent join/failure policies. "
            f"{HIERARCHICAL_DECOMPOSITION_DESCRIPTION} "
            "When this tool is appropriate, emit one call containing only the fully "
            "specified children ready at this decision point. Never include quorum unless "
            "join_policy is quorum, never include top_k unless join_policy is top_k, and "
            "never include deadline_seconds unless join_policy is deadline. Every model plan "
            f"must set policy_version={POLICY_SCHEMA_VERSION} and explicitly provide "
            "failure_policy, join_policy, and acceptance_policy. Critical-path status, "
            "retry, model escalation, cancellation, and resource cleanup are runtime-owned "
            "and must not be emitted as plan fields."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "policy_version": {
                    "type": "string",
                    "enum": [POLICY_SCHEMA_VERSION],
                    "description": "Version of the model-controlled DAG policy contract.",
                },
                "subtasks": {
                    "type": "array",
                    "minItems": 1,
                    "description": (
                        "Immediate child tasks whose concrete inputs are already known and "
                        "which are ready to schedule at this decision point. Do not encode "
                        "unresolved future work as a placeholder child. Racing joins require "
                        "at least two "
                        "distinct independent subtasks; a single delegated child is valid "
                        "only with all_terminal."
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {
                                "type": "string",
                                "pattern": SUBTASK_ID_PATTERN,
                                "maxLength": MAX_SUBTASK_ID_LENGTH,
                                "description": "Unique short identifier within this plan",
                            },
                            "task": {
                                "type": "string",
                                "minLength": 1,
                                "maxLength": MAX_SUBTASK_TASK_LENGTH,
                                "description": (
                                    "Self-contained immediate child-agent objective whose "
                                    "concrete inputs are already known. Include concrete values "
                                    "from prior results that its tools need, such as identifiers, "
                                    "ranks, paths, or keys. Do not ask this child to rediscover "
                                    "them or to discover inputs needed by future sibling branches."
                                ),
                            },
                            "depends_on": {
                                "type": "array",
                                "items": {
                                    "type": "string",
                                    "pattern": SUBTASK_ID_PATTERN,
                                    "maxLength": MAX_SUBTASK_ID_LENGTH,
                                },
                                "uniqueItems": True,
                                "default": [],
                                "description": (
                                    "Execution ordering only among already fully specified "
                                    "tasks. It does not pass predecessor outputs into this "
                                    "task. If this task's inputs depend on a predecessor result, "
                                    "defer creating it until the parent has that result."
                                ),
                            },
                            "input_refs": {
                                "type": "array",
                                "items": {"type": "string", "minLength": 1},
                                "uniqueItems": True,
                                "default": [],
                                "description": (
                                    "External record, dataset shard, scenario, or artifact "
                                    "identifiers assigned exclusively to this branch"
                                ),
                            },
                            "inputs": {
                                "type": "object",
                                "default": {},
                                "description": (
                                    "Concrete JSON values already known at this decision point "
                                    "and required by this child, for example entity, rank, path, "
                                    "or key. The Runtime places these values in the authoritative "
                                    "branch context; do not use this field for unresolved values."
                                ),
                                "additionalProperties": True,
                            },
                            "completion_contract": {
                                "type": "object",
                                "description": (
                                    "Optional task-level artifact completion requirement. When "
                                    "provided, a tool artifact completes this branch only if its "
                                    "kind and assigned targets match. For coding branches, declare "
                                    "workspace-relative required_artifact_paths and exact "
                                    "required_test_targets. Use [] when no trusted test attestation is required; "
                                    "deliver_files verifies actual file contents, not test correctness. "
                                    "Omitting the contract provides no delivery guarantee."
                                ),
                                "properties": {
                                    "required_artifact_kinds": {
                                        "type": "array",
                                        "items": {"type": "string", "minLength": 1},
                                        "minItems": 1,
                                        "uniqueItems": True,
                                    },
                                    "required_artifact_paths": {
                                        "type": "array", "items": {"type": "string", "minLength": 1},
                                        "minItems": 1, "uniqueItems": True,
                                        "description": "Assigned workspace-relative output files, not API paths.",
                                    },
                                    "required_test_targets": {
                                        "type": "array", "items": {"type": "string", "minLength": 1},
                                        "minItems": 0, "uniqueItems": True,
                                        "description": "Exact IDs only from a trusted verification tool. Use [] for file delivery via deliver_files, which does not attest tests. Never invent target IDs.",
                                    },
                                },
                                "required": ["required_artifact_kinds"],
                                "additionalProperties": False,
                            },
                        },
                        "required": ["id", "task"],
                        "additionalProperties": False,
                    },
                },
                "failure_policy": {
                    "type": "string",
                    "enum": ["continue", "fail_fast"],
                    "default": "continue",
                    "description": FAILURE_POLICY_DESCRIPTION,
                },
                "join_policy": {
                    "type": "string",
                    "enum": [
                        "all_terminal",
                        "any_completed_success",
                        "any_accepted",
                        "best_score",
                        "top_k",
                        "quorum",
                        "deadline",
                    ],
                    "default": "all_terminal",
                    "description": JOIN_POLICY_DESCRIPTION,
                },
                "acceptance_policy": {
                    "type": "object",
                    "description": ACCEPTANCE_POLICY_DESCRIPTION,
                    "properties": {
                        "operator": {"type": "string", "enum": ["all", "any"], "default": "all"},
                        "validators": {
                            "type": "array",
                            "items": {"type": "string"},
                            "uniqueItems": True,
                            "default": [],
                        },
                        "minimum_score": {"type": "number", "minimum": 0, "maximum": 1},
                    },
                    "required": ["operator", "validators", "minimum_score"],
                    "additionalProperties": False,
                },
                "quorum": {
                    "type": "integer",
                    "minimum": 2,
                    "description": (
                        "Include only when join_policy is quorum; omit for every "
                        "other join policy."
                    ),
                },
                "top_k": {
                    "type": "integer",
                    "minimum": 1,
                    "description": (
                        "Number of highest-scoring accepted candidates to retain. "
                        "Include only when join_policy is top_k; omit for every other "
                        "join policy."
                    ),
                },
                "deadline_seconds": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "maximum": MAX_DEADLINE_SECONDS,
                    "description": (
                        "Include only when join_policy is deadline; omit for every "
                        "other join policy."
                    ),
                },
            },
            "required": [
                "policy_version",
                "subtasks",
                "failure_policy",
                "join_policy",
                "acceptance_policy",
            ],
            "additionalProperties": False,
        },
    },
}


class InvalidTaskPlan(ValueError):
    """Raised before any child task starts when a generated plan is invalid."""


@dataclass(frozen=True, slots=True)
class SubtaskSpec:
    id: str
    task: str
    depends_on: tuple[str, ...] = ()
    ordinal: int = 0
    input_refs: tuple[str, ...] = ()
    inputs: dict[str, Any] = field(default_factory=dict)
    required_artifact_kinds: tuple[str, ...] = ()
    required_artifact_paths: tuple[str, ...] = ()
    required_test_targets: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class TaskPlan:
    subtasks: tuple[SubtaskSpec, ...]
    failure_policy: str = "continue"
    join_policy: str = "all_terminal"
    acceptance_policy: "AcceptancePolicy" = None  # type: ignore[assignment]
    quorum: int = 1
    deadline_seconds: float | None = None
    policy_version: str = POLICY_SCHEMA_VERSION
    top_k: int = 1

    def __post_init__(self) -> None:
        if self.acceptance_policy is None:
            object.__setattr__(self, "acceptance_policy", AcceptancePolicy())


@dataclass(frozen=True, slots=True)
class AcceptancePolicy:
    validators: tuple[str, ...] = ()
    operator: str = "all"
    minimum_score: float = 0.0


def parse_task_plan(
    arguments: dict[str, Any],
    max_subtasks: int = 8,
    *,
    strict_model_contract: bool = False,
) -> TaskPlan:
    if not isinstance(arguments, dict):
        raise InvalidTaskPlan("spawn_subtasks arguments must be an object")
    unknown_plan_fields = sorted(set(arguments) - PLAN_FIELDS)
    if unknown_plan_fields:
        raise InvalidTaskPlan(
            "spawn_subtasks contains unsupported fields: "
            + ", ".join(unknown_plan_fields)
        )
    if strict_model_contract:
        required_fields = {
            "policy_version",
            "subtasks",
            "failure_policy",
            "join_policy",
            "acceptance_policy",
        }
        missing_fields = sorted(required_fields - set(arguments))
        if missing_fields:
            raise InvalidTaskPlan(
                "model plan must explicitly provide: " + ", ".join(missing_fields)
            )
        if arguments.get("policy_version") != POLICY_SCHEMA_VERSION:
            raise InvalidTaskPlan(
                f"policy_version must be {POLICY_SCHEMA_VERSION}"
            )
    elif "policy_version" in arguments and (
        arguments.get("policy_version") != POLICY_SCHEMA_VERSION
    ):
        raise InvalidTaskPlan(f"unsupported policy_version: {arguments.get('policy_version')}")
    raw_subtasks = arguments.get("subtasks")
    if not isinstance(raw_subtasks, list) or not raw_subtasks:
        raise InvalidTaskPlan("subtasks must be a non-empty array")
    if len(raw_subtasks) > max_subtasks:
        raise InvalidTaskPlan(
            f"plan contains {len(raw_subtasks)} subtasks; maximum is {max_subtasks}"
        )

    legacy_policy = arguments.get("failure_policy", "continue")
    join_policy = arguments.get("join_policy")
    if strict_model_contract and legacy_policy not in {"continue", "fail_fast"}:
        raise InvalidTaskPlan("failure_policy must be continue or fail_fast")
    if legacy_policy == "all_terminal":
        failure_policy = "continue"
        join_policy = join_policy or "all_terminal"
    elif legacy_policy == "first_success":
        failure_policy = "continue"
        join_policy = join_policy or "any_completed_success"
    elif legacy_policy in {"continue", "fail_fast"}:
        failure_policy = legacy_policy
    else:
        raise InvalidTaskPlan("failure_policy must be continue or fail_fast")
    join_policy = join_policy or "all_terminal"
    valid_join_policies = {"all_terminal", "top_k"} | RACING_JOIN_POLICIES
    if join_policy not in valid_join_policies:
        raise InvalidTaskPlan("unsupported join_policy: " + str(join_policy))

    raw_acceptance = arguments.get("acceptance_policy", {})
    if not isinstance(raw_acceptance, dict):
        raise InvalidTaskPlan("acceptance_policy must be an object")
    unknown_acceptance_fields = sorted(set(raw_acceptance) - ACCEPTANCE_FIELDS)
    if unknown_acceptance_fields:
        raise InvalidTaskPlan(
            "acceptance_policy contains unsupported fields: "
            + ", ".join(unknown_acceptance_fields)
        )
    if strict_model_contract:
        missing_acceptance_fields = sorted(ACCEPTANCE_FIELDS - set(raw_acceptance))
        if missing_acceptance_fields:
            raise InvalidTaskPlan(
                "acceptance_policy must explicitly provide: "
                + ", ".join(missing_acceptance_fields)
            )
    operator = raw_acceptance.get("operator", "all")
    validators = raw_acceptance.get("validators", [])
    minimum_score = raw_acceptance.get("minimum_score", 0.0)
    if operator not in {"all", "any"}:
        raise InvalidTaskPlan("acceptance_policy.operator must be all or any")
    if not isinstance(validators, list) or not all(
        isinstance(item, str) and item.strip() for item in validators
    ):
        raise InvalidTaskPlan("acceptance_policy.validators must contain validator refs")
    if len(validators) != len(set(validators)):
        raise InvalidTaskPlan("acceptance_policy.validators must not repeat refs")
    if (
        isinstance(minimum_score, bool)
        or not isinstance(minimum_score, (int, float))
        or not 0 <= minimum_score <= 1
    ):
        raise InvalidTaskPlan("acceptance_policy.minimum_score must be between 0 and 1")
    acceptance_policy = AcceptancePolicy(
        tuple(item.strip() for item in validators), operator, float(minimum_score)
    )

    quorum = arguments.get("quorum", 1)
    if isinstance(quorum, bool) or not isinstance(quorum, int) or quorum <= 0:
        raise InvalidTaskPlan("quorum must be a positive integer")
    top_k = arguments.get("top_k", 1)
    if isinstance(top_k, bool) or not isinstance(top_k, int) or top_k <= 0:
        raise InvalidTaskPlan("top_k must be a positive integer")
    deadline_seconds = arguments.get("deadline_seconds")
    if deadline_seconds is not None and (
        isinstance(deadline_seconds, bool)
        or not isinstance(deadline_seconds, (int, float))
        or deadline_seconds <= 0
        or deadline_seconds > MAX_DEADLINE_SECONDS
    ):
        raise InvalidTaskPlan(
            f"deadline_seconds must be greater than zero and at most "
            f"{MAX_DEADLINE_SECONDS:g}"
        )
    if join_policy == "deadline" and deadline_seconds is None:
        raise InvalidTaskPlan("deadline join requires deadline_seconds")
    if strict_model_contract and join_policy == "quorum" and "quorum" not in arguments:
        raise InvalidTaskPlan("quorum join requires quorum")
    if join_policy != "quorum" and "quorum" in arguments:
        raise InvalidTaskPlan("quorum is only valid when join_policy is quorum")
    if strict_model_contract and join_policy == "top_k" and "top_k" not in arguments:
        raise InvalidTaskPlan("top_k join requires top_k")
    if join_policy != "top_k" and "top_k" in arguments:
        raise InvalidTaskPlan("top_k is only valid when join_policy is top_k")
    if join_policy != "deadline" and deadline_seconds is not None:
        raise InvalidTaskPlan(
            "deadline_seconds is only valid when join_policy is deadline"
        )
    specs: list[SubtaskSpec] = []
    seen: set[str] = set()
    seen_tasks: dict[str, str] = {}
    for ordinal, raw in enumerate(raw_subtasks):
        if not isinstance(raw, dict):
            raise InvalidTaskPlan(f"subtask at index {ordinal} must be an object")
        unknown_subtask_fields = sorted(set(raw) - SUBTASK_FIELDS)
        if unknown_subtask_fields:
            raise InvalidTaskPlan(
                f"subtask at index {ordinal} contains unsupported fields: "
                + ", ".join(unknown_subtask_fields)
            )
        subtask_id = raw.get("id")
        task = raw.get("task")
        dependencies = raw.get("depends_on", [])
        input_refs = raw.get("input_refs", [])
        inputs = raw.get("inputs", {})
        raw_completion_contract = raw.get("completion_contract", {})
        if not isinstance(subtask_id, str) or not subtask_id.strip():
            raise InvalidTaskPlan(f"subtask at index {ordinal} has an invalid id")
        subtask_id = subtask_id.strip()
        if not re.fullmatch(SUBTASK_ID_PATTERN, subtask_id):
            raise InvalidTaskPlan(
                f"subtask id {subtask_id!r} must match {SUBTASK_ID_PATTERN}"
            )
        if subtask_id in seen:
            raise InvalidTaskPlan(f"duplicate subtask id: {subtask_id}")
        seen.add(subtask_id)
        if not isinstance(task, str) or not task.strip():
            raise InvalidTaskPlan(f"subtask {subtask_id} has an invalid task")
        if len(task) > MAX_SUBTASK_TASK_LENGTH:
            raise InvalidTaskPlan(
                f"subtask {subtask_id} task exceeds {MAX_SUBTASK_TASK_LENGTH} characters"
            )
        if not isinstance(dependencies, list) or not all(
            isinstance(item, str) and item.strip() for item in dependencies
        ):
            raise InvalidTaskPlan(f"subtask {subtask_id} has invalid depends_on")
        dependency_ids = tuple(item.strip() for item in dependencies)
        if not all(re.fullmatch(SUBTASK_ID_PATTERN, item) for item in dependency_ids):
            raise InvalidTaskPlan(f"subtask {subtask_id} has invalid dependency ids")
        if len(dependency_ids) != len(set(dependency_ids)):
            raise InvalidTaskPlan(f"subtask {subtask_id} repeats a dependency")
        if subtask_id in dependency_ids:
            raise InvalidTaskPlan(f"subtask {subtask_id} depends on itself")
        if not isinstance(input_refs, list) or not all(
            isinstance(item, str) and item.strip() for item in input_refs
        ):
            raise InvalidTaskPlan(f"subtask {subtask_id} has invalid input_refs")
        normalized_refs = tuple(item.strip() for item in input_refs)
        if len(normalized_refs) != len(set(normalized_refs)):
            raise InvalidTaskPlan(f"subtask {subtask_id} repeats an input_ref")
        if not isinstance(inputs, dict) or not all(
            isinstance(key, str) and key.strip() for key in inputs
        ):
            raise InvalidTaskPlan(f"subtask {subtask_id} has invalid inputs")
        normalized_inputs = {key.strip(): value for key, value in inputs.items()}
        try:
            canonical_inputs = json.dumps(
                normalized_inputs, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )
        except (TypeError, ValueError) as exc:
            raise InvalidTaskPlan(
                f"subtask {subtask_id} inputs must contain JSON values"
            ) from exc
        if not isinstance(raw_completion_contract, dict):
            raise InvalidTaskPlan(
                f"subtask {subtask_id} has invalid completion_contract"
            )
        unknown_completion_fields = sorted(
            set(raw_completion_contract) - COMPLETION_CONTRACT_FIELDS
        )
        if unknown_completion_fields:
            raise InvalidTaskPlan(
                f"subtask {subtask_id} completion_contract contains unsupported fields: "
                + ", ".join(unknown_completion_fields)
            )
        required_artifact_kinds = raw_completion_contract.get(
            "required_artifact_kinds", []
        )
        if not isinstance(required_artifact_kinds, list) or not all(
            isinstance(item, str) and item.strip() for item in required_artifact_kinds
        ):
            raise InvalidTaskPlan(
                f"subtask {subtask_id} completion_contract.required_artifact_kinds "
                "must contain artifact kinds"
            )
        normalized_artifact_kinds = tuple(
            item.strip() for item in required_artifact_kinds
        )
        if len(normalized_artifact_kinds) != len(set(normalized_artifact_kinds)):
            raise InvalidTaskPlan(
                f"subtask {subtask_id} repeats a required artifact kind"
            )
        if "completion_contract" in raw and not normalized_artifact_kinds:
            raise InvalidTaskPlan(
                f"subtask {subtask_id} completion_contract requires at least one artifact kind"
            )
        delivery_fields = {}
        for field_name in ("required_artifact_paths", "required_test_targets"):
            values = raw_completion_contract.get(field_name, [])
            if not isinstance(values, list) or not all(
                isinstance(value, str) and value.strip() for value in values
            ):
                raise InvalidTaskPlan(f"subtask {subtask_id} has invalid {field_name}")
            values = [value.strip() for value in values]
            if len(values) != len(set(values)):
                raise InvalidTaskPlan(f"subtask {subtask_id} repeats {field_name}")
            if field_name == "required_artifact_paths" and any(
                value.startswith("/") or "\\" in value or ":" in value
                or any(part in ("", ".", "..") for part in value.split("/"))
                for value in values
            ):
                raise InvalidTaskPlan(f"subtask {subtask_id} requires normalized workspace-relative paths")
            delivery_fields[field_name] = tuple(values)
        if "file" in normalized_artifact_kinds and (
            not delivery_fields["required_artifact_paths"]
            or "required_test_targets" not in raw_completion_contract
        ):
            raise InvalidTaskPlan(
                f"subtask {subtask_id}: file delivery requires required_artifact_paths "
                "and an explicit required_test_targets array ([] is valid for file-only delivery)"
            )
        normalized_task = " ".join(task.lower().split())
        objective_key = (
            normalized_task
            + "\0"
            + "\0".join(sorted(normalized_refs))
            + "\0"
            + canonical_inputs
        )
        if objective_key in seen_tasks:
            raise InvalidTaskPlan(
                f"subtasks {seen_tasks[objective_key]} and {subtask_id} have "
                "duplicate objectives; every parallel branch must have a distinct "
                "objective or assigned input"
            )
        seen_tasks[objective_key] = subtask_id
        specs.append(
            SubtaskSpec(
                id=subtask_id,
                task=task.strip(),
                depends_on=dependency_ids,
                ordinal=ordinal,
                input_refs=normalized_refs,
                inputs=normalized_inputs,
                required_artifact_kinds=normalized_artifact_kinds,
                **delivery_fields,
            )
        )

    known = {spec.id for spec in specs}
    for spec in specs:
        missing = set(spec.depends_on) - known
        if missing:
            raise InvalidTaskPlan(
                f"subtask {spec.id} references unknown dependencies: "
                + ", ".join(sorted(missing))
            )
    if join_policy in RACING_JOIN_POLICIES and len(specs) < 2:
        raise InvalidTaskPlan(
            f"{join_policy} requires at least two distinct independent subtasks; "
            "use all_terminal for one delegated branch or execute serially"
        )
    if join_policy in RACING_JOIN_POLICIES and any(spec.depends_on for spec in specs):
        raise InvalidTaskPlan(
            f"{join_policy} requires independent subtasks without depends_on"
        )
    if join_policy == "quorum" and quorum < 2:
        raise InvalidTaskPlan("quorum must be at least 2")
    if join_policy == "quorum" and quorum > len(specs):
        raise InvalidTaskPlan("quorum cannot exceed the number of subtasks")
    if join_policy == "top_k" and top_k > len(specs):
        raise InvalidTaskPlan("top_k cannot exceed the number of subtasks")
    _assert_acyclic(specs)
    _assert_concurrent_file_ownership(specs)
    return TaskPlan(
        subtasks=tuple(specs),
        failure_policy=failure_policy,
        join_policy=join_policy,
        acceptance_policy=acceptance_policy,
        quorum=quorum,
        deadline_seconds=(
            float(deadline_seconds) if deadline_seconds is not None else None
        ),
        policy_version=str(arguments.get("policy_version") or POLICY_SCHEMA_VERSION),
        top_k=top_k,
    )


def _assert_acyclic(specs: list[SubtaskSpec]) -> None:
    incoming = {spec.id: len(spec.depends_on) for spec in specs}
    dependents: dict[str, list[str]] = {spec.id: [] for spec in specs}
    for spec in specs:
        for dependency in spec.depends_on:
            dependents[dependency].append(spec.id)
    ready = [subtask_id for subtask_id, count in incoming.items() if count == 0]
    visited = 0
    while ready:
        current = ready.pop()
        visited += 1
        for dependent in dependents[current]:
            incoming[dependent] -= 1
            if incoming[dependent] == 0:
                ready.append(dependent)
    if visited != len(specs):
        cyclic = sorted(subtask_id for subtask_id, count in incoming.items() if count)
        raise InvalidTaskPlan("subtask dependency cycle: " + ", ".join(cyclic))


def _assert_concurrent_file_ownership(specs: list[SubtaskSpec]) -> None:
    """Reject overlapping output ownership unless dependency order serializes it."""

    by_id = {spec.id: spec for spec in specs}

    def reaches(source: str, target: str, seen: set[str] | None = None) -> bool:
        seen = set() if seen is None else seen
        if source in seen:
            return False
        seen.add(source)
        for dependency in by_id[source].depends_on:
            if dependency == target or reaches(dependency, target, seen):
                return True
        return False

    def overlaps(left: str, right: str) -> bool:
        return (
            left == right
            or left.startswith(right.rstrip("/") + "/")
            or right.startswith(left.rstrip("/") + "/")
        )

    for index, left in enumerate(specs):
        for right in specs[index + 1 :]:
            if reaches(left.id, right.id) or reaches(right.id, left.id):
                continue
            for left_path in left.required_artifact_paths:
                for right_path in right.required_artifact_paths:
                    if overlaps(left_path, right_path):
                        raise InvalidTaskPlan(
                            "concurrent subtasks have overlapping file ownership: "
                            f"{left.id}:{left_path} and {right.id}:{right_path}"
                        )
