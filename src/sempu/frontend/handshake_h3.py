"""Append-only C4 reporter view, leaving the Runtime ledger authoritative."""
from __future__ import annotations

import copy
import json

from sempu.frontend.handshake_compression import compact

PROFILE = "h3-c4-snapshot-tail-advisory-v2"
INPUT_BUDGET_MULTIPLIER = 2
DEFAULT_INPUT_MAX_CHARS = 65536 * INPUT_BUDGET_MULTIPLIER
NOTE = """HANDSHAKE INPUT H3: To preserve the reusable prefix, the last message keeps a
fixed `base` snapshot and appends only changes in `deltas`. Start from `base`;
apply every batch and every operation in order. Each change is [operation, path, value], where
path is a list of object keys or zero-based array indices. `set` replaces or adds
the addressed value, `remove` deletes it (and has no value), and `append` extends
the addressed array with the supplied array. For example,
["append",["delta_evidence"],[row]] adds one evidence row;
["remove",["verified_contract_read_evidence"]] drops the old contract evidence.
Later changes override earlier ones. Read the resulting current view for all
frontier decisions. H2 evidence references resolve in the final delta_evidence
list. `c4_advisory` is a separately refreshed historical summary. Its coverage
describes the advisory only. Apply all deltas and resolve runtime_history_ref
against the fixed index even when the advisory covers a later step. Current
Runtime facts and evidence take precedence. `control` supplies runtime_current_state.control;
the last `latest_report_request` is the current scoped request and repair
feedback. Old or removed evidence does not authorize action. Return the same
report_frontier_state schema.\n\n"""
NATIVE_NOTE = NOTE.replace(
    "H2 evidence references resolve in the final delta_evidence\nlist.",
    "Use the runtime_evidence_id from each row in the effective evidence list.",
).replace(
    "Apply all deltas and resolve runtime_history_ref\nagainst the fixed index even when the advisory covers a later step.",
    "Apply all deltas even when the advisory covers a later step.",
) + (
    "Explicitly omitted or partial evidence is not proof of a complete read.\n"
    "C4 implementation, validation, failure and join entries carry historical source quotes. "
    "Use their source tool and observation sequence to locate the cited version. "
    "Use current Runtime evidence to establish the latest implementation and check status.\n\n"
)


def _same(old, new):
    if type(old) is not type(new) or old != new:
        return False
    if isinstance(old, (dict, list, float)):
        return json.dumps(old, sort_keys=True) == json.dumps(new, sort_keys=True)
    return True


def _changes(old, new, path=()):
    if _same(old, new):
        return []
    if isinstance(old, dict) and isinstance(new, dict):
        changes = [["remove", [*path, key]] for key in old if key not in new]
        for key, value in new.items():
            if key in old:
                changes.extend(_changes(old[key], value, (*path, key)))
            else:
                changes.append(["set", [*path, key], value])
        return changes
    if isinstance(old, list) and isinstance(new, list):
        if len(new) > len(old) and _same(new[:len(old)], old):
            return [["append", list(path), new[len(old):]]]
        if len(new) == len(old):
            changes = []
            for i, (before, after) in enumerate(zip(old, new)):
                changes.extend(_changes(before, after, (*path, i)))
            return changes
    return [["set", list(path), new]]


def _apply(base, batches):
    result = copy.deepcopy(base)
    for batch in batches:
        for operation, path, *value in batch:
            parent = result
            for key in path[:-1]:
                parent = parent[key]
            key = path[-1]
            if operation == "append":
                parent[key].extend(copy.deepcopy(value[0]))
            elif operation == "remove":
                del parent[key]
            else:
                parent[key] = copy.deepcopy(value[0])
    return result


def materialize(messages):
    packet = json.loads(messages[3]["content"])
    result = _apply(packet["base"], packet["deltas"])
    result["runtime_current_state"]["control"] = packet["control"]
    result["latest_report_request"] = packet["latest_report_request"]
    return result


class Projector:
    def __init__(self):
        self._key = None
        self._base = None
        self._previous = None
        self._deltas = []
        self.native_limited_evidence = {}

    def project(self, messages, max_input_chars=DEFAULT_INPUT_MAX_CHARS, *, epoch=None, advisory=None,
                allow_unpublished=False, force_rebase=False, defer_rebase=False):
        if len(messages) != 4:
            return messages, {"h3_applied": False, "h3_bypass": "not_h2_packet"}
        if not allow_unpublished:
            from sempu.frontend.handshake_h2 import NOTE as H2_NOTE
            if H2_NOTE not in messages[0].get("content", ""):
                return messages, {"h3_applied": False, "h3_bypass": "not_h2_packet"}
        history = json.loads(messages[2]["content"])
        if history.get("generation") is None and not allow_unpublished:
            return messages, {"h3_applied": False, "h3_bypass": "no_published_summary"}
        narrative = history.pop("historical_memory_advisory")
        if advisory is None:
            advisory = {"generation": history["generation"], "covered_step": history["covered_step"],
                        "historical_memory_advisory": narrative}
        live = json.loads(messages[3]["content"])
        current = copy.deepcopy(live)
        control = current["runtime_current_state"].pop("control")
        request = current.pop("latest_report_request")
        output = [dict(message) for message in messages]
        output[2]["content"] = compact(history)
        key = (epoch, compact(output[:3]))
        rebase = force_rebase or key != self._key
        if rebase and defer_rebase:
            return messages, {"h3_applied": False, "h3_bypass": "snapshot_rebase_required"}
        base = current if rebase else self._base
        batches = [] if rebase else self._deltas.copy()
        changes = [] if rebase else _changes(self._previous, current)
        if changes:
            batches.append(changes)
        output[0]["content"] = (NATIVE_NOTE if allow_unpublished else NOTE) + output[0]["content"]
        packet = {"base": base, "deltas": batches, "c4_advisory": advisory, "control": control,
                  "latest_report_request": request}
        output[3]["content"] = compact(packet)
        budget_rebase = not rebase and len(compact(output)) > max_input_chars
        if budget_rebase:
            if defer_rebase:
                return messages, {"h3_applied": False, "h3_bypass": "budget_rebase_required"}
            # The historical C4 message is unchanged. Compact only the wire
            # journal so the current H2 view still fits the original budget.
            base, batches, changes = current, [], []
            packet.update(base=base, deltas=batches)
            output[3]["content"] = compact(packet)
        if len(compact(output)) > max_input_chars:
            return messages, {"h3_applied": False, "h3_bypass": "original_input_budget"}
        if not _same(materialize(output), live):
            raise ValueError("H3 tail deltas do not reconstruct the current view")
        self._key, self._base, self._previous, self._deltas = key, base, current, batches
        return output, {"h3_applied": True, "h3_rebased": rebase or budget_rebase,
                        "h3_budget_rebase": budget_rebase,
                        "h3_advisory_generation": advisory["generation"],
                        "h3_delta_batches": len(batches), "h3_new_operations": len(changes)}
