"""H2 reporter-view projection. Never mutate Runtime facts or execute tools."""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import PurePosixPath

PROFILE = "h2-c4-synchronized-history-evidence-first-v1"
NOTE = """\n\nHANDSHAKE INPUT H2: runtime_history_index is a historical Runtime index,
published with the same validated C4 snapshot, not current readiness or task
verification. A current candidate with runtime_history_ref is still ineligible
for the stated reason; newer full current records override that history.
An evidence body_ref shares arguments/result with the earlier full evidence row
in THIS request. Preserve each row's own runtime_evidence_id. No reference gives
tool authorization, implies a missing body was read, or changes the output schema.
In current state, result_ref means the exact result of that evidence row;
output_excerpt_ref means its exact result.output. Full error/E1 bodies remain
in evidence. The final scoped repair feedback stays verbatim.
Current Runtime state and the final scoped request/repair feedback are authoritative."""


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                      separators=(",", ":")).encode()).hexdigest()


def make_history_snapshot(verified, sources):
    """Capture only Runtime-retired candidates whose evidence is in this prefix.

    'already_completed' is the existing Runtime eligibility verdict, not our
    claim that code or all tests are correct. Failures have no reliable resolved
    marker in the current ledger, so H2 does not summarize or remove them.
    """
    frontier = verified.get("dynamic_frontier", verified.get("current_frontier", {})) or {}
    protected = set(frontier.get("safe_candidate_ids") or [])
    for key in ("ready_candidates", "blocked_candidates"):
        protected.update(x.get("id") for x in frontier.get(key) or [] if isinstance(x, dict))
    ids = [x.get("id") for x in frontier.get("advisory_candidates") or [] if isinstance(x, dict)]
    covered = {r.get("runtime_evidence_id") for r in sources.values()}
    entries, summaries = [], []
    for candidate in frontier.get("advisory_candidates") or []:
        if not isinstance(candidate, dict):
            continue
        cid = candidate.get("id")
        evidence = candidate.get("evidence_ids") or []
        if (not cid or ids.count(cid) != 1 or cid in protected
                or candidate.get("validation_errors") != ["already_completed"]
                or candidate.get("integration_pending") is True
                or candidate.get("current_operation") == "validate"
                or not evidence or not set(evidence).issubset(covered)):
            continue
        ref = "hc" + str(len(entries))
        summary = {k: copy.deepcopy(candidate[k]) for k in
                   ("id", "goal", "write_set", "completion_contract", "evidence_ids") if k in candidate}
        summary.update(ref=ref, runtime_retirement_reason="already_completed")
        # This limits only optional compression metadata. Unindexed candidates
        # stay complete; it never prunes active work or changes frontier limits.
        if len(compact([*summaries, summary])) > 4096 or len(entries) >= 8:
            continue
        if len(compact(candidate)) <= len(compact(summary)) + 100:
            continue
        entries.append({"ref": ref, "candidate": copy.deepcopy(candidate),
                        "fingerprint": fingerprint(candidate), "summary": summary})
        summaries.append(summary)
    return {"entries": entries}


def _path(value):
    text = str(value or "").replace("\\", "/")
    if text.startswith("/workspace/"):
        text = text[len("/workspace/"):]
    return str(PurePosixPath(text)) if text else ""


def _affected(candidate, new_sources):
    paths = {_path(p) for key in ("read_set", "write_set", "validation_read_set", "owned_outputs")
             for p in candidate.get(key) or []}
    paths.update(_path(p) for p in (candidate.get("completion_contract") or {}).get("required_artifact_paths") or [])
    paths.discard("")
    for row in new_sources:
        args, result = row.get("arguments") or {}, row.get("result") or {}
        if isinstance(result, dict) and result.get("not_executed") is True:
            continue
        if row.get("tool") not in {"read_file", "write_file", "write_file_chunk", "edit_file", "list_files"}:
            # Shell/patch/join can change arbitrary sources. Do not guess their
            # filesystem effects from command text or task-specific patterns.
            return True
        path = _path(args.get("path") if isinstance(args, dict) else "")
        if path in paths:
            return True
        if isinstance(result, dict) and result.get("ok") is False and not path:
            return True
    return False


def _protected_body(value):
    if isinstance(value, dict):
        return "runtime_fact" in value or any(_protected_body(v) for v in value.values())
    if isinstance(value, list):
        return any(_protected_body(v) for v in value)
    return False


def project(messages, memo=None, all_sources=None, max_input_chars=65536):
    """C1 is untouched. C4 uses the same evidence set, budget and output schema."""
    if len(messages) != 4:
        return messages, {"h2_applied": False, "h2_bypass": "not_c4_packet"}
    try:
        history = json.loads(messages[2]["content"])
        live = json.loads(messages[3]["content"])
    except (KeyError, TypeError, ValueError):
        return messages, {"h2_applied": False, "h2_bypass": "not_c4_packet"}
    if (not isinstance(history, dict) or "historical_memory_advisory" not in history
            or not isinstance(live, dict) or not isinstance(live.get("runtime_current_state"), dict)):
        return messages, {"h2_applied": False, "h2_bypass": "not_c4_packet"}
    out = copy.deepcopy(messages)
    state = live["runtime_current_state"]
    stats = {"h2_applied": True, "h2_history_records": 0,
             "h2_compacted_current_records": 0, "h2_reexpanded_records": 0,
             "h2_deduplicated_evidence_bodies": 0,
             "h2_deduplicated_failure_results": 0,
             "h2_deduplicated_validation_excerpts": 0}
    # Publication is atomic: only an adopted, validated memo carries this index.
    entries = ((memo or {}).get("h2_history_snapshot") or {}).get("entries") or []
    if memo and entries and history.get("generation") == memo.get("generation"):
        history["runtime_history_index"] = {
            "generation": memo["generation"], "covered_step": memo.get("step"),
            "authority": "historical_runtime_eligibility_not_task_verification",
            "candidates": [copy.deepcopy(e["summary"]) for e in entries]}
        stats["h2_history_records"] = len(entries)
        frontier = state.get("current_frontier") or {}
        protected = set(frontier.get("safe_candidate_ids") or [])
        for key in ("ready_candidates", "blocked_candidates"):
            protected.update(x.get("id") for x in frontier.get(key) or [] if isinstance(x, dict))
        definitions = {e["candidate"]["id"]: e for e in entries}
        new_sources = [v for k, v in (all_sources or {}).items() if k not in (memo.get("sources") or {})]
        for i, candidate in enumerate(frontier.get("advisory_candidates") or []):
            if not isinstance(candidate, dict) or candidate.get("id") not in definitions:
                continue
            entry = definitions[candidate["id"]]
            if (all_sources is None or candidate.get("id") in protected
                    or fingerprint(candidate) != entry["fingerprint"]
                    or _affected(candidate, new_sources)):
                stats["h2_reexpanded_records"] += 1
                continue
            frontier["advisory_candidates"][i] = {
                "id": candidate["id"], "runtime_history_ref": entry["ref"],
                "current_eligibility": "already_completed"}
            stats["h2_compacted_current_records"] += 1
    pinned = {r.get("runtime_evidence_id") for r in live.get("verified_contract_read_evidence") or []}
    bodies = {}
    for row in live.get("delta_evidence") or []:
        if (not isinstance(row, dict) or row.get("body_complete") is not True
                or row.get("tool") not in {"read_file", "write_file", "write_file_chunk", "edit_file"}
                or row.get("runtime_evidence_id") in pinned or "arguments" not in row or "result" not in row
                or _protected_body(row) or not isinstance(row["result"], dict)
                or row["result"].get("ok") is False):
            continue
        key = fingerprint({"arguments": row["arguments"], "result": row["result"]})
        previous = bodies.get(key)
        eid = row.get("runtime_evidence_id")
        if previous and previous != eid:
            row.pop("arguments"); row.pop("result")
            row["body_ref"] = previous
            stats["h2_deduplicated_evidence_bodies"] += 1
        elif eid:
            bodies[key] = eid
    # Share only exact mirrored results already present in this packet. Never
    # remove the original full error, or infer that an old failure was resolved.
    complete = [r for r in live.get("delta_evidence") or []
                if isinstance(r, dict) and r.get("body_complete") is True
                and r.get("runtime_evidence_id") and "arguments" in r
                and isinstance(r.get("result"), dict)]
    for failure in state.get("recent_failures") or []:
        if not isinstance(failure, dict) or not isinstance(failure.get("result"), dict):
            continue
        match = next((r for r in complete if r.get("tool") == failure.get("tool")
                      and r["result"] == failure["result"]), None)
        if match:
            failure.pop("result")
            failure["result_ref"] = match["runtime_evidence_id"]
            stats["h2_deduplicated_failure_results"] += 1
    for check in state.get("successful_validation_checks") or []:
        if not isinstance(check, dict) or not check.get("output_excerpt"):
            continue
        match = next((r for r in complete if isinstance(r["arguments"], dict)
                      and r["arguments"].get("command") == check.get("command")
                      and r["result"].get("returncode") == check.get("returncode")
                      and r["result"].get("output") == check["output_excerpt"]), None)
        if match:
            check.pop("output_excerpt")
            check["output_excerpt_ref"] = match["runtime_evidence_id"]
            stats["h2_deduplicated_validation_excerpts"] += 1
    # Original delta order is kept; first occurrences form a stable evidence
    # prefix within each C4 epoch. No filename/schema-specific sorting.
    ordered = {}
    for key in ("delta_evidence", "verified_contract_read_evidence"):
        if key in live:
            ordered[key] = live[key]
    for key, value in live.items():
        if key not in ordered and key not in {"runtime_current_state", "latest_report_request"}:
            ordered[key] = value
    ordered["runtime_current_state"] = state
    if "latest_report_request" in live:
        ordered["latest_report_request"] = live["latest_report_request"]
    out[0]["content"] += NOTE
    out[2]["content"] = compact(history)
    out[3]["content"] = compact(ordered)
    if len(compact(out)) > max_input_chars:
        return messages, {"h2_applied": False, "h2_bypass": "original_input_budget"}
    return out, stats


def expand_evidence(messages):
    """Audit helper: expand aliases using only complete bodies in this request."""
    out = copy.deepcopy(messages)
    live = json.loads(out[3]["content"])
    bodies = {}
    for row in live.get("delta_evidence") or []:
        if "body_ref" in row:
            args, result = bodies[row.pop("body_ref")]
            row.update(arguments=copy.deepcopy(args), result=copy.deepcopy(result))
        if "arguments" in row and "result" in row:
            bodies[row.get("runtime_evidence_id")] = (row["arguments"], row["result"])
    state = live.get("runtime_current_state") or {}
    for failure in state.get("recent_failures") or []:
        if "result_ref" in failure:
            failure["result"] = copy.deepcopy(bodies[failure.pop("result_ref")][1])
    for check in state.get("successful_validation_checks") or []:
        if "output_excerpt_ref" in check:
            check["output_excerpt"] = bodies[check.pop("output_excerpt_ref")][1]["output"]
    out[3]["content"] = compact(live)
    return out
