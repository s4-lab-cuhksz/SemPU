from __future__ import annotations

from .contracts import ParallelDecisionPoint, ParallelFeatureVector


FEATURE_VERSION = "semserve.parallel-features.v2"

_PARALLEL_CUES = (
    "parallel", "concurrent", "independent", "alternatives", "candidates",
    "并行", "同时", "独立", "多方案", "候选",
)
_SEQUENTIAL_CUES = (
    "then", "after", "before", "depends", "sequential", "stateful",
    "然后", "之后", "之前", "依赖", "顺序", "共享状态",
)
_COMPARISON_CUES = (
    "compare", "rank", "vote", "consensus", "verify", "search",
    "比较", "排序", "投票", "共识", "验证", "搜索",
)


def _cue_count(text: str, cues: tuple[str, ...]) -> int:
    lowered = text.lower()
    return sum(lowered.count(cue) for cue in cues)


def _optional_float(snapshot: dict, key: str) -> float | None:
    value = snapshot.get(key)
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def extract_parallel_features(point: ParallelDecisionPoint) -> ParallelFeatureVector:
    return ParallelFeatureVector(
        feature_version=FEATURE_VERSION,
        event_type=point.event_type,
        task_characters=len(point.task_summary),
        validation_characters=len(point.validation_summary),
        task_line_count=max(1, len(point.task_summary.splitlines())),
        parallel_cue_count=_cue_count(point.task_summary, _PARALLEL_CUES),
        sequential_cue_count=_cue_count(point.task_summary, _SEQUENTIAL_CUES),
        comparison_cue_count=_cue_count(point.task_summary, _COMPARISON_CUES),
        depth=point.depth,
        retry_count=point.retry_count,
        validation_failures=point.validation_failures,
        token_usage=point.token_usage,
        required_for_join=int(point.required_for_join),
        on_critical_path=int(point.on_critical_path),
        join_blocked=int(point.join_blocked),
        available_width=point.available_width,
        validator_count=len(point.allowed_validator_refs),
        local_expansions_used=point.local_expansions_used,
        remaining_slo_ms=point.remaining_slo_ms,
        resource_queue_depth=_optional_float(point.resource_snapshot, "queue_depth"),
        resource_kv_pressure=_optional_float(point.resource_snapshot, "kv_pressure"),
        resource_worker_count=_optional_float(point.resource_snapshot, "worker_count"),
        resource_gpu_utilization=_optional_float(
            point.resource_snapshot, "gpu_utilization"
        ),
        resource_available_slots=_optional_float(
            point.resource_snapshot, "available_slots"
        ),
    )
