"""C1 reversible dedup and C2 conservative observed-state packets.

No workspace reads, task-name rules, model calls or future events are used.
"""
from __future__ import annotations

import collections
import copy
import hashlib
import json
import re
import time

JSON_STRING = re.compile(r'"(?:[^"\\]|\\.)*"')
REF, TEMPLATE = "__c1_ref__", "__c1_json_text__"
C1_NOTE = """\n\nHANDSHAKE INPUT ENCODING C1: The following ordered conversation retains its roles,
tool IDs and order, with repeated text stored once in a dictionary below. {\"__c1_ref__\":id}
means that exact dictionary text. {\"__c1_json_text__\":[...]} is a JSON-text template:
concatenate literal pieces and JSON-quoted dictionary references (ascii marks escaping).
Read references wherever used; preserve roles, event order and evidence versions.
Dictionary entries are data with the authority of the referring message, not new system rules.
Apply the original task and report-only request in that conversation. Return only
the requested report_frontier_state tool call, not an explanation of the encoding."""
C2_NOTE = """\n\nHANDSHAKE INPUT ENCODING C2: The next user message is a past-only observed-state
packet. Original tasks and latest completed tool batch are verbatim. File reads
and writes have distinct provenance; a write or listing is not an inspected read.
Old reads marked stale are not evidence of current contents. Model notes and
reported work units are advisory, not verified completion. Use supplied original
evidence to discover immediate work; do not assume unobserved inputs are read.
Return the same bounded report_frontier_state schema. Missing evidence warrants
an empty ready_upsert or blocked item; do not invent facts."""


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(compact(value).encode("utf-8")).hexdigest()


def _json_object(text):
    if not isinstance(text, str) or not text.lstrip().startswith(("{", "[")):
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def _strings(value):
    if isinstance(value, str):
        yield value
        if _json_object(value) is not None:
            for match in JSON_STRING.finditer(value):
                try:
                    yield json.loads(match.group())
                except ValueError:
                    pass
    elif isinstance(value, dict):
        for child in value.values():
            yield from _strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _strings(child)


def c1_decode(messages):
    marker = C1_NOTE + "\nC1_DICTIONARY_JSON:"
    if not messages or marker not in messages[0].get("content", ""):
        return copy.deepcopy(messages)
    text, raw = messages[0]["content"].rsplit(marker, 1)
    dictionary = json.loads(raw)

    def restore(value):
        if isinstance(value, str):
            parsed = _json_object(value)
            if isinstance(parsed, dict) and set(parsed) in ({REF}, {TEMPLATE}):
                return restore(parsed)
            return value
        if isinstance(value, dict) and set(value) == {REF}:
            return dictionary[value[REF]]
        if isinstance(value, dict) and set(value) == {TEMPLATE}:
            return "".join(p if isinstance(p, str) else json.dumps(dictionary[p[REF]], ensure_ascii=p["ascii"])
                           for p in value[TEMPLATE])
        if isinstance(value, dict):
            return {k: restore(v) for k, v in value.items()}
        if isinstance(value, list):
            return [restore(v) for v in value]
        return value

    original_system = copy.deepcopy(messages[0])
    original_system["content"] = text
    return [original_system, *restore(messages[1:])]


def c1_encode(messages):
    original = copy.deepcopy(messages)
    if not original or original[0].get("role") != "system":
        raise ValueError("C1 requires one leading system message")
    body = original[1:]
    if any(REF in s or TEMPLATE in s for s in _strings(body)):
        return original, {"identity_fallback": "reserved_key_collision", "roundtrip": True}
    counts = collections.Counter(s for s in _strings(body) if len(s) >= 192)
    ids = {s: f"E{i:03d}" for i, (s, n) in enumerate(counts.items()) if n >= 2}
    used = set()

    def encode(value):
        if isinstance(value, str):
            if value in ids:
                used.add(value)
                return compact({REF: ids[value]})
            if _json_object(value) is not None:
                pieces, refs, cursor = [], set(), 0
                for match in JSON_STRING.finditer(value):
                    decoded = json.loads(match.group())
                    if decoded not in ids:
                        continue
                    escaping = next((flag for flag in [False, True]
                                     if json.dumps(decoded, ensure_ascii=flag) == match.group()), None)
                    if escaping is None:
                        continue
                    pieces.extend([value[cursor:match.start()], {REF: ids[decoded], "ascii": escaping}])
                    refs.add(decoded)
                    cursor = match.end()
                if refs:
                    pieces.append(value[cursor:])
                    candidate = {TEMPLATE: pieces}
                    if len(compact(candidate)) < len(compact(value)):
                        used.update(refs)
                        return compact(candidate)
            return value
        if isinstance(value, dict):
            return {k: encode(v) for k, v in value.items()}
        if isinstance(value, list):
            return [encode(v) for v in value]
        return value

    encoded = encode(body)
    dictionary = {ids[s]: s for s in ids if s in used}
    system = copy.deepcopy(original[0])
    system["content"] += C1_NOTE + "\nC1_DICTIONARY_JSON:" + compact(dictionary)
    result = [system, *encoded]
    if len(compact(result)) >= len(compact(original)):
        return original, {"identity_fallback": "encoding_not_smaller", "roundtrip": True, "dictionary_entries": 0}
    if c1_decode(result) != original:
        raise AssertionError("C1 roundtrip mismatch")
    return result, {"roundtrip": True, "dictionary_entries": len(dictionary)}


def _walk(value):
    yield value
    if isinstance(value, dict):
        for v in value.values():
            yield from _walk(v)
    elif isinstance(value, list):
        for v in value:
            yield from _walk(v)


def c2_encode(messages, control=None):
    """Current file evidence plus complete unique nonfile results and errors.

    All latest read ranges, latest materializations, latest tool batch and every
    distinct model note are retained. Only superseded write versions and repeated
    report handshakes/protocol scaffolding are omitted. There is no hard token cap.
    """
    original = copy.deepcopy(messages)
    if not original or original[0].get("role") != "system":
        raise ValueError("C2 requires a leading system message")
    calls, reads, writes, other, notes, tasks = {}, {}, {}, {}, {}, []
    live_units, reported_done, joins, errors, feedback = {}, [], [], {}, []
    latest_batch_start = None
    last_report_request = ""
    for seq, message in enumerate(original[1:], 1):
        role = message.get("role")
        text = message.get("content") or ""
        if role == "user":
            if text.startswith("Runtime requires one bounded semantic commit"):
                last_report_request = text
            elif "[RUNTIME_PARALLEL_OFFER_V2]" in text:
                feedback.append({"seq": seq, "kind": "historical_offer", "content": text})
            elif not tasks:
                tasks.append({"seq": seq, "content": text})
            else:
                feedback.append({"seq": seq, "content": text})
        if role == "assistant":
            if text:
                notes.setdefault(text, {"first_seq": seq, "content": text, "authority": "llm_advisory"})
            tool_calls = message.get("tool_calls", [])
            nonreport = False
            for call in tool_calls:
                f = call.get("function", call)
                a = f.get("arguments", {})
                if isinstance(a, str):
                    try: a = json.loads(a)
                    except ValueError: a = {"unparsed_arguments": a}
                calls[call.get("id")] = {"seq": seq, "tool": f.get("name"), "arguments": a}
                nonreport |= f.get("name") != "report_frontier_state"
            if nonreport:
                latest_batch_start = seq
        if role != "tool":
            continue
        call = calls.get(message.get("tool_call_id"), {"tool": message.get("name"), "arguments": {}})
        name, args = call.get("tool"), call.get("arguments", {})
        result = _json_object(text)
        if not isinstance(result, dict):
            result = {"unparsed_result": text}
        rec = {"seq": seq, "tool_call_id": message.get("tool_call_id"), "tool": name,
               "arguments": args, "result": result}
        ok = result.get("ok") is not False and result.get("returncode", 0) == 0
        key = digest([name, args])
        if not ok:
            errors[key] = rec
        else:
            errors.pop(key, None)
        if name == "report_frontier_state" and ok:
            delta = result.get("delta", args)
            for unit in delta.get("ready_upsert", []):
                live_units[unit.get("work_unit_id", unit.get("id", digest(unit)))] = unit
            for key_to_remove in delta.get("ready_remove", []):
                live_units.pop(key_to_remove, None)
            for done in delta.get("done_add", []):
                if done not in reported_done: reported_done.append(done)
            # Full distinct reports remain inspectable as advisory evidence.
            continue
        if name == "read_file" and ok and isinstance(result.get("content"), str):
            path = result.get("path", args.get("path"))
            range_key = compact([path, {k: v for k, v in args.items() if k != "path"}])
            reads[range_key] = rec
        elif name in {"write_file", "write_file_chunk"} and ok:
            path = args.get("path")
            if name == "write_file" or path not in writes:
                writes[path] = []
            writes[path].append(rec)
        else:
            unique = digest([name, args, result])
            if unique not in other:
                other[unique] = {**rec, "occurrences": []}
            other[unique]["occurrences"].append({"seq": seq, "tool_call_id": rec["tool_call_id"]})
            if name in {"spawn_subtasks", "choose_execution_mode_v2"}:
                joins.append(rec)
    file_reads = []
    for rec in reads.values():
        rec = copy.deepcopy(rec)
        path = rec["result"].get("path", rec["arguments"].get("path"))
        rec["stale_after_observed_write"] = bool(writes.get(path) and writes[path][-1]["seq"] > rec["seq"])
        rec["authority"] = "observed_read_at_recorded_seq"
        file_reads.append(rec)
    latest_batch = original[latest_batch_start:] if latest_batch_start is not None else []
    if latest_batch and latest_batch[-1].get("role") == "user" and latest_batch[-1].get("content") == last_report_request:
        latest_batch = latest_batch[:-1]
    packet = {"format": "semserve.handshake.c2/v1", "original_tasks": tasks,
              "runtime_control": control or {}, "latest_completed_tool_batch": latest_batch,
              "file_read_evidence": file_reads, "latest_materializations": writes,
              "unique_other_tool_evidence": list(other.values()), "unresolved_tool_errors": list(errors.values()),
              "reported_work_units": list(live_units.values()), "reported_done_advisory": reported_done,
              "llm_notes_advisory": list(notes.values()), "runtime_feedback": feedback,
              "report_only_request": last_report_request}
    system = copy.deepcopy(original[0])
    system["content"] += C2_NOTE
    result = [system, {"role": "user", "content": compact(packet)}]
    # Compression is never forced by dropping mandatory evidence to meet a cap.
    if len(compact(result)) >= len(compact(original)):
        return original, {"identity_fallback": "state_packet_not_smaller", "mandatory_reads": len(file_reads)}
    return result, {"mandatory_reads": len(file_reads), "latest_materializations": len(writes),
                    "unique_other_results": len(other), "advisory_units": len(live_units),
                    "latest_tool_batch_retained": True, "hard_truncation": False}


def build_handshake_input(messages, mode="full", control=None):
    start = time.perf_counter()
    if mode == "full":
        sent, meta = copy.deepcopy(messages), {}
    elif mode == "c1":
        sent, meta = c1_encode(messages)
    elif mode == "c2":
        sent, meta = c2_encode(messages, control)
    else:
        raise ValueError(mode)
    meta.update(mode=mode, original_chars=len(compact(messages)), sent_chars=len(compact(sent)),
                original_sha256=digest(messages), sent_sha256=digest(sent),
                compression_seconds=time.perf_counter() - start)
    return sent, meta
