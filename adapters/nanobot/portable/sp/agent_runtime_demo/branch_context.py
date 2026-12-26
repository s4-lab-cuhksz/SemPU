from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Iterable

from agent_runtime_demo.planning import SubtaskSpec, TaskPlan


@dataclass(frozen=True, slots=True)
class BranchContext:
    """Immutable, runtime-authored context for one planned child branch."""

    parent_task: str
    branch_id: str
    branch_objective: str
    plan_id: str
    policy_version: str
    failure_policy: str
    join_policy: str
    acceptance_operator: str
    acceptance_validators: tuple[str, ...]
    minimum_score: float
    dependencies: tuple[str, ...]
    input_refs: tuple[str, ...]
    inputs: dict[str, Any]
    required_artifact_kinds: tuple[str, ...]
    allowed_tools: tuple[str, ...]
    registered_validators: tuple[str, ...]
    required_for_join: bool
    on_critical_path: bool
    required_artifact_paths: tuple[str, ...] = ()
    required_test_targets: tuple[str, ...] = ()

    def render(self, *, include_parent_task: bool = True) -> str:
        contract = {
            "plan_id": self.plan_id,
            "branch_id": self.branch_id,
            "policy_version": self.policy_version,
            "failure_policy": self.failure_policy,
            "join_policy": self.join_policy,
            "required_for_join": self.required_for_join,
            "on_critical_path": self.on_critical_path,
            "acceptance_policy": {
                "operator": self.acceptance_operator,
                "validators": list(self.acceptance_validators),
                "minimum_score": self.minimum_score,
            },
            "depends_on": list(self.dependencies),
            "input_refs": list(self.input_refs),
            "inputs": self.inputs,
            "completion_contract": {
                "required_artifact_kinds": list(self.required_artifact_kinds),
                "required_artifact_paths": list(self.required_artifact_paths),
                "required_test_targets": list(self.required_test_targets),
            },
            "allowed_tools": list(self.allowed_tools),
            "registered_validators": list(self.registered_validators),
        }
        parent_section = (
            "AUTHORITATIVE PARENT TASK\n"
            "-------------------------\n"
            f"{self.parent_task.strip()}\n\n"
            if include_parent_task
            else (
                "INHERITED PARENT CONTEXT\n"
                "------------------------\n"
                "The protocol-complete parent history above is authoritative. "
                "All original task constraints and verified tool results remain binding. "
                "Those tool results are parent evidence; they do not mean this assigned "
                "branch has already executed.\n\n"
            )
        )
        return (
            parent_section
            + "ASSIGNED BRANCH OBJECTIVE\n"
            "-------------------------\n"
            f"{self.branch_objective.strip()}\n\n"
            "BRANCH EXECUTION CONTRACT\n"
            "-------------------------\n"
            f"{json.dumps(contract, ensure_ascii=False, sort_keys=True, indent=2)}\n\n"
            "NON-NEGOTIABLE RULES\n"
            "--------------------\n"
            "1. Every constraint in the authoritative parent task remains binding.\n"
            "2. Work only on the assigned branch objective; do not perform sibling work.\n"
            "3. Use only the allowed tools and exact registered validator references.\n"
            "4. Respect dependency and input-reference ownership boundaries.\n"
            "4a. Treat branch inputs as authoritative and already resolved; use them "
            "directly instead of rediscovering them. Business input names are not tool "
            "parameter bindings: an API path is not a workspace file path.\n"
            "4b. For a file delivery contract, materialize the assigned files and verify "
            "the exact required test targets. A prose answer or sibling target is not delivery.\n"
            "4c. If inputs contains _runtime_frontier_contract, it is an authoritative hard "
            "limit. Produce exactly its report_schema, remain within max_output_bytes, summarize "
            "rather than enumerate raw source, and call its delivery_tool once. Do not use "
            "write_file/write_file_chunk for that report; Runtime validates, materializes, and delivers it.\n"
            "4d. A Runtime frontier investigation has a finite max_evidence_tool_calls budget. "
            "Stop broad exploration early, prioritize decision-critical facts, and call the "
            "delivery_tool before that budget is exhausted.\n"
            "4e. If inputs contains _runtime_implementation_contract, the frontier reports and "
            "inherited verified facts are the implementation handoff. Read each report at most "
            "once, use original source only to resolve a named open question, and begin writing "
            "owned outputs within max_source_evidence_calls. Overlapping or widening source "
            "slice scans are forbidden.\n"
            "5. Before calling a tool, audit the candidate against every parent prohibition.\n"
            "6. The artifact must execute independently in isolation; do not reference sibling "
            "functions, sibling artifacts, or undeclared shared state.\n"
            "7. Submit only the assigned implementation artifact; do not embed ad hoc tests, "
            "assertions, or sibling work unless the parent task explicitly requests them.\n"
            "8. Return one self-contained branch result with the evidence needed by the parent join."
        )

    @property
    def sha256(self) -> str:
        return self.digest()

    def digest(self, *, include_parent_task: bool = True) -> str:
        return hashlib.sha256(
            self.render(include_parent_task=include_parent_task).encode("utf-8")
        ).hexdigest()


class BranchContextCompiler:
    """Deterministically compiles runtime state into a child-agent request."""

    def compile(
        self,
        *,
        parent_task: str,
        spec: SubtaskSpec,
        plan: TaskPlan,
        plan_id: str,
        allowed_tools: Iterable[str],
        registered_validators: Iterable[str],
        required_for_join: bool,
        on_critical_path: bool,
    ) -> BranchContext:
        if not parent_task.strip():
            raise ValueError("parent_task must not be empty")
        if not spec.task.strip():
            raise ValueError("branch objective must not be empty")
        return BranchContext(
            parent_task=parent_task,
            branch_id=spec.id,
            branch_objective=spec.task,
            plan_id=plan_id,
            policy_version=plan.policy_version,
            failure_policy=plan.failure_policy,
            join_policy=plan.join_policy,
            acceptance_operator=plan.acceptance_policy.operator,
            acceptance_validators=tuple(plan.acceptance_policy.validators),
            minimum_score=plan.acceptance_policy.minimum_score,
            dependencies=tuple(spec.depends_on),
            input_refs=tuple(spec.input_refs),
            inputs=dict(spec.inputs),
            required_artifact_kinds=tuple(spec.required_artifact_kinds),
            required_artifact_paths=tuple(spec.required_artifact_paths),
            required_test_targets=tuple(spec.required_test_targets),
            allowed_tools=tuple(sorted(set(allowed_tools))),
            registered_validators=tuple(sorted(set(registered_validators))),
            required_for_join=required_for_join,
            on_critical_path=on_critical_path,
        )
