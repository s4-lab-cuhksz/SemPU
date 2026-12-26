from __future__ import annotations

import json
import re
from typing import Any


FRONTIER_REPORT_PREFIX = ".semserve/frontier/"
FRONTIER_REPORT_SUFFIX = "-evidence.json"
# This artifact is an execution handoff, not classifier input. The predictor
# receives only its verified path/digest and completion state. A larger bound
# preserves implementation semantics without enlarging the online three-head
# control input.
FRONTIER_REPORT_MAX_BYTES = 24_576
FRONTIER_REPORT_FIELDS = (
    "surface",
    "source_files",
    "critical_invariants",
    "interfaces",
    "open_questions",
)
FRONTIER_REPORT_LIMITS = {
    "source_files": (12, 2_048),
    "critical_invariants": (24, 3_072),
    "interfaces": (16, 3_072),
    "open_questions": (4, 2_048),
}


def is_frontier_report_path(path: Any) -> bool:
    return (
        isinstance(path, str)
        and path.startswith(FRONTIER_REPORT_PREFIX)
        and path.endswith(FRONTIER_REPORT_SUFFIX)
    )


def frontier_report_schema(surface: str) -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(FRONTIER_REPORT_FIELDS),
        "properties": {
            "surface": {"type": "string", "const": surface},
            **{
                field: {
                    "type": "array", "maxItems": max_items,
                    "items": {"type": "string", "maxLength": max_chars},
                }
                for field, (max_items, max_chars) in FRONTIER_REPORT_LIMITS.items()
            },
        },
    }


def validate_frontier_report(raw: bytes, *, expected_surface: str | None = None) -> dict[str, Any]:
    if not 1 <= len(raw) <= FRONTIER_REPORT_MAX_BYTES:
        raise ValueError(
            f"Runtime frontier report must contain 1..{FRONTIER_REPORT_MAX_BYTES} UTF-8 bytes"
        )
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Runtime frontier report must be valid UTF-8 JSON") from exc
    if not isinstance(payload, dict) or set(payload) != set(FRONTIER_REPORT_FIELDS):
        raise ValueError(
            "Runtime frontier report must contain exactly: "
            + ", ".join(FRONTIER_REPORT_FIELDS)
        )
    surface = payload.get("surface")
    if not isinstance(surface, str) or not surface or len(surface) > 32:
        raise ValueError("Runtime frontier report surface must be a short nonempty string")
    if expected_surface is not None and surface != expected_surface:
        raise ValueError(
            f"Runtime frontier report surface must be {expected_surface!r}, got {surface!r}"
        )
    for field, (max_items, max_chars) in FRONTIER_REPORT_LIMITS.items():
        items = payload.get(field)
        if not isinstance(items, list) or len(items) > max_items:
            raise ValueError(
                f"Runtime frontier report {field} must be an array with at most {max_items} items"
            )
        if not all(
            isinstance(item, str) and item.strip() and len(item) <= max_chars
            for item in items
        ):
            raise ValueError(
                f"Runtime frontier report {field} entries must be nonempty strings "
                f"of at most {max_chars} characters"
            )
    return payload


def compact_frontier_report_payload(
    payload: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Deterministically fit a model-extracted report without another model turn.

    Ordering is retained.  Whitespace is always normalized; semantic shortening
    happens only when the compact JSON would exceed the Runtime byte budget.
    Source paths receive a smaller cap than behavior/interface statements.
    """

    value = {
        "surface": payload["surface"],
        **{
            field: [re.sub(r"\s+", " ", item).strip() for item in payload[field]]
            for field in FRONTIER_REPORT_LIMITS
        },
    }

    def encode() -> bytes:
        return (
            json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            + "\n"
        ).encode("utf-8")

    original_bytes = len(encode())
    dropped_items: dict[str, int] = {}
    compacted_items = 0
    for field, (max_items, _) in FRONTIER_REPORT_LIMITS.items():
        dropped = max(0, len(value[field]) - max_items)
        if dropped:
            value[field] = value[field][:max_items]
            dropped_items[field] = dropped
            compacted_items += dropped
    normalized_bytes = len(encode())
    if normalized_bytes > FRONTIER_REPORT_MAX_BYTES:
        target_chars = {
            "source_files": 128,
            "critical_invariants": 320,
            "interfaces": 320,
            "open_questions": 192,
        }
        for field, limit in target_chars.items():
            for index, item in enumerate(value[field]):
                if len(item) <= limit:
                    continue
                prefix = item[: limit - 1]
                boundary = max(prefix.rfind(". "), prefix.rfind("; "), prefix.rfind(", "))
                if boundary >= limit // 2:
                    prefix = prefix[: boundary + 1]
                value[field][index] = prefix.rstrip(" ;,.") + "…"
                compacted_items += 1

    raw = encode()
    # The fixed per-field targets normally fit.  This fallback proportionally
    # shortens the longest remaining entry while retaining every list item.
    while len(raw) > FRONTIER_REPORT_MAX_BYTES:
        entries = [
            (len(item), field, index)
            for field in FRONTIER_REPORT_LIMITS
            for index, item in enumerate(value[field])
            if len(item) > 96
        ]
        if not entries:
            raise ValueError("Runtime could not compact frontier report within byte budget")
        _, field, index = max(entries)
        item = value[field][index]
        remove = max(16, min(len(item) - 96, len(raw) - FRONTIER_REPORT_MAX_BYTES))
        value[field][index] = item[: len(item) - remove - 1].rstrip(" ;,.") + "…"
        compacted_items += 1
        raw = encode()

    return value, {
        "applied": compacted_items > 0,
        "original_bytes": original_bytes,
        "final_bytes": len(raw),
        "compacted_items": compacted_items,
        "dropped_items": dropped_items,
        "algorithm": "bounded_whitespace_and_word_prefix_v1",
    }
