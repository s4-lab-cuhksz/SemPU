"""Only forked children stabilize headers; parent declarations pass unchanged."""
from __future__ import annotations

import copy
import hashlib
import json

CONTROL = frozenset({'spawn_subtasks', 'choose_execution_mode', 'choose_execution_mode_v2', 'finish_task', 'report_blocked'})


def schema_digest(schemas):
    return hashlib.sha256(json.dumps(schemas, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def apply_fork_envelope(runtime, state, legacy_schemas):
    """Snapshot an observed root envelope; never predict, fabricate or widen it.

    No root message or root declaration is modified. A child receives the exact
    envelope used by its parent planning request, including its actual dynamic
    bounds/id. These declarations confer no child authorization: ToolPolicy,
    depth, live-offer, file-ownership and delivery gates remain authoritative.
    """
    names = {s['function']['name'] for s in legacy_schemas}
    special = bool(state.tool_repair_mode or state.pending_parallel_offer is not None
                   or (runtime.depth == 0 and names == {'report_frontier_state'}
                       and getattr(runtime, '_frontier_report_request_active', False)))
    if runtime.depth == 0:
        if not special:
            runtime._fork_parent_tool_schemas = copy.deepcopy(legacy_schemas)
        runtime.tracer.emit('fork_only_parent_passthrough', scope_id=runtime.scope_id,
                            step=state.step, special_envelope=special,
                            sha256=schema_digest(legacy_schemas),
                            tool_names=[s['function']['name'] for s in legacy_schemas])
        return legacy_schemas
    if special:
        return legacy_schemas
    frozen = runtime._fork_parent_tool_schemas
    if frozen is None:
        runtime.tracer.emit('fork_only_envelope_fallback', scope_id=runtime.scope_id,
                            step=state.step, reason='no_observed_parent_business_envelope')
        return legacy_schemas
    current_base = [s for s in legacy_schemas if s['function']['name'] not in CONTROL]
    frozen_base = [s for s in frozen if s['function']['name'] not in CONTROL]
    if current_base != frozen_base:
        runtime.tracer.emit('fork_only_envelope_fallback', scope_id=runtime.scope_id,
                            step=state.step, reason='ordinary_tool_restriction_or_registry_changed')
        return legacy_schemas
    runtime.tracer.emit('fork_only_child_envelope', scope_id=runtime.scope_id,
                        step=state.step, sha256=schema_digest(frozen),
                        tool_names=[s['function']['name'] for s in frozen],
                        allowed_execution_tools=sorted(runtime.policy.allowed_tools),
                        depth=runtime.depth, allow_subtasks=runtime.allow_subtasks,
                        max_subtask_depth=runtime.max_subtask_depth)
    return copy.deepcopy(frozen)
