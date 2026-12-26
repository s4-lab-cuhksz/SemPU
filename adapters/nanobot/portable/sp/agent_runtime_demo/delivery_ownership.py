"""Reconcile explicit write declarations with the existing exact-file contract.

This does not discover work, authorize a frontier, or inspect the workspace.
An advisory proposal may constrain an autonomous plan's file declaration but
never becomes a verified/ready candidate through this helper.
"""
from __future__ import annotations

from dataclasses import replace
from typing import Any

from .planning import InvalidTaskPlan, TaskPlan, _assert_concurrent_file_ownership


def _concrete_path(value: Any) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise InvalidTaskPlan("ownership declaration requires explicit normalized file paths")
    if value.startswith(("/", "~")) or any(c in value for c in "\\:*?[]{}"):
        raise InvalidTaskPlan(f"unsafe ownership declaration: {value!r}")
    if any(part in ("", ".", "..") for part in value.split("/")):
        raise InvalidTaskPlan(f"ownership declaration requires concrete file paths: {value!r}")
    return value


def reconcile_delivery_ownership(
    plan: TaskPlan, frontier: dict[str, Any] | None = None
) -> tuple[TaskPlan, list[dict[str, Any]]]:
    """Extend mandatory delivery only by explicitly declared branch writes.

    Preserve all original delivery requirements, bind by exact work-unit ID
    (or one unambiguous identical nonempty completion-path set), then rerun the
    normal dependency-aware ownership conflict check on the expanded plan.
    Unknown units keep the original fail-closed exact-file policy.
    """
    frontier = frontier or {}
    candidates = [c for name in ("ready_candidates", "blocked_candidates", "advisory_candidates")
                  for c in frontier.get(name, []) if isinstance(c, dict)]
    result, changes = [], []
    for spec in plan.subtasks:
        matches = [c for c in candidates if str(c.get("id", "")).removeprefix("llm:") == spec.id]
        if not matches and spec.required_artifact_paths:
            matches = [c for c in candidates if set((c.get("completion_contract") or {}).get("required_artifact_paths") or [])
                       == set(spec.required_artifact_paths)]
        if len(matches) > 1:
            raise InvalidTaskPlan(f"ambiguous ownership declarations for subtask {spec.id!r}")
        declared = []
        source = ""
        if matches:
            candidate = matches[0]
            source = str(candidate.get("id", ""))
            declared.extend(candidate.get("write_set") or [])
            # Do not drop a completion obligation already reported for this unit.
            declared.extend((candidate.get("completion_contract") or {}).get("required_artifact_paths") or [])
        # Accepted Offers already carry Runtime-authored ownership in branch
        # inputs. Use that same declaration even when no frontier is supplied.
        for key in ("_runtime_frontier_contract", "_runtime_implementation_contract"):
            contract = spec.inputs.get(key)
            if isinstance(contract, dict):
                declared.extend(contract.get("owned_outputs") or [])
        paths = list(spec.required_artifact_paths)
        for raw in declared:
            path = _concrete_path(raw)
            if path not in paths:
                paths.append(path)
        added = [p for p in paths if p not in spec.required_artifact_paths]
        if added:
            if spec.required_artifact_kinds != ("file",):
                raise InvalidTaskPlan(f"subtask {spec.id!r} declares file writes without a file delivery contract")
            changes.append({"branch_id": spec.id, "candidate_id": source or None,
                            "old_required_artifact_paths": list(spec.required_artifact_paths),
                            "added_required_artifact_paths": added,
                            "required_artifact_paths": paths,
                            "source": "explicit_write_declarations_not_readiness_authorization"})
        result.append(replace(spec, required_artifact_paths=tuple(paths)))
    _assert_concurrent_file_ownership(result)
    return replace(plan, subtasks=tuple(result)), changes
