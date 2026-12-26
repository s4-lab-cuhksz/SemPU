"""C3 ablation: original task plus a sliding, protocol-complete recent window.

No cumulative evidence or workspace access is added back outside the window.
This intentionally trades historical evidence coverage for bounded turn count.
"""
from __future__ import annotations

import copy
import hashlib
import json
import time


C3_NOTE = """\n\nHANDSHAKE INPUT ENCODING C3: The original task below is retained verbatim.
Only the most recent completed business model/tool batches and intervening
messages are supplied; earlier tool evidence has been omitted. Do not assume
omitted files were inspected or omitted work completed. Report only the current
frontier justified by supplied evidence, using report_frontier_state once."""


def _compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _batches(messages):
    """Return completed non-report batch starts; reject malformed tool history."""
    pending, starts = set(), []
    batch_start, business = None, False
    for index, message in enumerate(messages):
        if message.get("role") == "assistant":
            calls = message.get("tool_calls") or []
            if pending:
                return None
            if not calls:
                continue
            ids = [c.get("id") for c in calls]
            if not all(ids) or len(set(ids)) != len(ids):
                return None
            pending = set(ids)
            batch_start = index
            business = any(c.get("function", c).get("name") != "report_frontier_state" for c in calls)
        elif message.get("role") == "tool":
            call_id = message.get("tool_call_id")
            if call_id not in pending:
                return None
            pending.remove(call_id)
            if not pending and business:
                starts.append(batch_start)
    return None if pending else starts


def build_recent_handshake_input(messages, window_turns=3):
    if not isinstance(window_turns, int) or isinstance(window_turns, bool) or window_turns < 1:
        raise ValueError("window_turns must be a positive integer")
    start = time.perf_counter()
    original = copy.deepcopy(messages)
    if not original or original[0].get("role") != "system":
        raise ValueError("C3 requires a leading system message")
    batches = _batches(original)
    task_index = next((i for i, m in enumerate(original) if m.get("role") == "user"), None)
    meta = {"mode": "c3", "window_turns": window_turns,
            "original_business_batches": len(batches) if batches is not None else None,
            "old_evidence_reintroduced": False}
    result = original
    if batches is None:
        meta["identity_fallback"] = "original_protocol_incomplete"
    elif task_index is None or len(batches) <= window_turns:
        meta["identity_fallback"] = "window_contains_all_business_batches"
    else:
        first = batches[-window_turns]
        if first <= task_index:
            meta["identity_fallback"] = "task_overlaps_window"
        else:
            system = copy.deepcopy(original[0])
            system["content"] += C3_NOTE
            candidate = [system, copy.deepcopy(original[task_index]), *copy.deepcopy(original[first:])]
            assert len(_batches(candidate)) == window_turns
            if len(_compact(candidate)) >= len(_compact(original)):
                meta["identity_fallback"] = "window_encoding_not_smaller"
            else:
                result = candidate
                meta.update(retained_business_batches=window_turns, original_window_start=first,
                            omitted_message_count=first - 2, latest_batch_retained=True)
    original_text, sent_text = _compact(messages), _compact(result)
    meta.update(original_chars=len(original_text), sent_chars=len(sent_text),
                original_sha256=hashlib.sha256(original_text.encode()).hexdigest(),
                sent_sha256=hashlib.sha256(sent_text.encode()).hexdigest(),
                compression_seconds=time.perf_counter() - start)
    return result, meta
