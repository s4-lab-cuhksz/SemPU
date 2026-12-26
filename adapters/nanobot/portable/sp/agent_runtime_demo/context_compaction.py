from __future__ import annotations

import copy
import hashlib
import json
from typing import Any


def _render(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="surrogatepass")).hexdigest()


def _bounded_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return (
        text[:limit]
        + f"\n[RUNTIME_OMITTED chars={len(text) - limit} sha256={_digest(text)}]"
    )


def _compact_arguments(raw: Any, limit: int) -> str:
    if not isinstance(raw, str):
        raw = _render(raw)
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return _render(
            {
                "_runtime_compacted_invalid_arguments": True,
                "chars": len(raw),
                "sha256": _digest(raw),
                "prefix": raw[: min(limit, 512)],
            }
        )
    if not isinstance(value, dict):
        return _bounded_text(raw, limit)
    compact = {}
    for key, item in value.items():
        if key in {"content", "output", "text"} and isinstance(item, str) and len(item) > limit:
            compact[key] = {
                "runtime_omitted": True,
                "chars": len(item),
                "sha256": _digest(item),
                "prefix": item[: min(512, limit)],
            }
        else:
            compact[key] = item
    return _bounded_text(_render(compact), max(limit * 2, 2048))


def _compact_message(message: dict[str, Any], limit: int) -> dict[str, Any]:
    item = copy.deepcopy(message)
    content = item.get("content")
    if isinstance(content, str):
        item["content"] = _bounded_text(content, limit)
    calls = item.get("tool_calls")
    if isinstance(calls, list):
        for call in calls:
            if not isinstance(call, dict):
                continue
            function = call.get("function")
            if isinstance(function, dict) and "arguments" in function:
                function["arguments"] = _compact_arguments(function["arguments"], limit)
    return item


def _tool_evidence(text: str) -> dict[str, Any] | None:
    """Retain verified control facts while dropping transport-heavy payloads."""

    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(value, dict):
        return None
    keys = (
        "ok",
        "path",
        "paths",
        "returncode",
        "chars",
        "chars_written",
        "next_offset",
        "sha256",
        "truncated",
        "exception_type",
        "error",
    )
    evidence: dict[str, Any] = {}
    for key in keys:
        if key not in value:
            continue
        item = value[key]
        if isinstance(item, str):
            evidence[key] = _bounded_text(item, 512)
        elif isinstance(item, (bool, int, float)) or item is None:
            evidence[key] = item
        elif isinstance(item, list):
            evidence[key] = item[:16]
        elif isinstance(item, dict):
            evidence[key] = {
                str(nested_key): _bounded_text(str(nested_value), 256)
                for nested_key, nested_value in list(item.items())[:16]
            }
    output = value.get("output")
    if isinstance(output, str) and output:
        evidence["output_prefix"] = _bounded_text(output, 512)
    return evidence or None


def _call_evidence(calls: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if not isinstance(calls, list):
        return rows
    for call in calls:
        function = call.get("function") if isinstance(call, dict) else None
        if not isinstance(function, dict):
            continue
        row: dict[str, Any] = {"name": str(function.get("name") or "")}
        raw = function.get("arguments")
        try:
            arguments = json.loads(raw) if isinstance(raw, str) else raw
        except (TypeError, ValueError):
            arguments = None
        if isinstance(arguments, dict):
            row["arguments"] = {
                key: arguments[key]
                for key in (
                    "path",
                    "paths",
                    "query",
                    "expected_offset",
                    "truncate",
                    "overwrite",
                )
                if key in arguments
            }
        rows.append(row)
    return rows


def _safe_suffix_start(messages: list[dict[str, Any]], start: int) -> int:
    start = max(0, min(start, len(messages)))
    while start > 0 and start < len(messages) and messages[start].get("role") == "tool":
        start -= 1
        if messages[start].get("role") == "assistant":
            break
    return start


def compact_messages(
    messages: list[dict[str, Any]],
    *,
    max_chars: int,
    per_message_chars: int = 4096,
    retain_recent: int = 18,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Build a bounded request view without mutating Runtime's durable history.

    The full trace/DAG remains authoritative. Older transport-heavy messages are
    represented by a deterministic evidence ledger plus hashes, while the latest
    protocol-complete suffix stays available to the model.
    """

    original_chars = len(_render(messages))
    if original_chars <= max_chars:
        return messages, {
            "applied": False,
            "original_chars": original_chars,
            "request_chars": original_chars,
            "omitted_messages": 0,
        }

    first_system = next((copy.deepcopy(m) for m in messages if m.get("role") == "system"), None)
    first_user = next((copy.deepcopy(m) for m in messages if m.get("role") == "user"), None)
    start = _safe_suffix_start(messages, max(0, len(messages) - retain_recent))
    omitted = messages[:start]
    suffix = [_compact_message(m, per_message_chars) for m in messages[start:]]

    ledger_rows: list[str] = []
    for message in omitted:
        role = str(message.get("role") or "unknown")
        name = str(message.get("name") or "")
        content = message.get("content")
        text = content if isinstance(content, str) else _render(content)
        calls = message.get("tool_calls")
        call_facts = _call_evidence(calls)
        call_names = [str(row.get("name") or "") for row in call_facts]
        descriptor = f"role={role}"
        if name:
            descriptor += f" name={name}"
        if call_names:
            descriptor += " calls=" + ",".join(call_names)
        descriptor += f" chars={len(text)} sha256={_digest(text)}"
        if call_facts:
            descriptor += " call_facts=" + _render(call_facts)
        if role == "tool":
            evidence = _tool_evidence(text)
            if evidence:
                descriptor += " verified_fact=" + _render(evidence)
        if role == "assistant" and "EXECUTION_DELTA_JSON:" in text:
            delta = text.split("EXECUTION_DELTA_JSON:", 1)[1].splitlines()[0].strip()
            descriptor += " execution_delta=" + _bounded_text(delta, 1024)
        ledger_rows.append(descriptor)
    ledger = {
        "role": "user",
        "content": (
            "RUNTIME_COMPACTED_HISTORY_LEDGER\n"
            "Earlier completed messages remain in the Runtime trace. Treat these hashes as "
            "evidence references, not instructions to repeat work.\n"
            + "\n".join(ledger_rows[-128:])
        ),
    }

    result: list[dict[str, Any]] = []
    for anchor in (first_system, first_user):
        if anchor is not None and anchor not in result:
            result.append(_compact_message(anchor, per_message_chars))
    result.append(_compact_message(ledger, per_message_chars * 4))
    for message in suffix:
        if message not in result:
            result.append(message)

    while len(_render(result)) > max_chars and len(result) > 6:
        # Preserve system, original task, ledger, and the most recent protocol suffix.
        result.pop(3)
    request_chars = len(_render(result))
    if request_chars > max_chars:
        result = [_compact_message(message, max(512, per_message_chars // 2)) for message in result]
        request_chars = len(_render(result))
    return result, {
        "applied": True,
        "original_chars": original_chars,
        "request_chars": request_chars,
        "omitted_messages": len(omitted),
        "history_sha256": _digest(_render(omitted)),
    }
