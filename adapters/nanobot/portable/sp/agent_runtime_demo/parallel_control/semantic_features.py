from __future__ import annotations


SEMANTIC_EXTRA_FEATURES = (
    "validation_parallel_cue_count",
    "validation_sequential_cue_count",
    "localized_repair_cue_count",
    "redundancy_cue_count",
    "evidence_cue_count",
    "alternative_cue_count",
    "missing_coverage_cue_count",
    "side_effect_cue_count",
)

PARALLEL = ("parallel", "concurrent", "independent", "并行", "同时", "独立")
SEQUENTIAL = ("depends", "sequential", "then", "after", "before", "依赖", "顺序", "然后", "之后", "之前")
LOCAL = ("only", "just", "single", "localized", "one field", "即可", "只需", "仅", "局部", "一个字段", "一处")
REDUNDANT = ("redundant", "duplicate", "same", "repeat", "同质", "重复", "原样重试", "高度相似")
EVIDENCE = ("evidence", "source", "search", "audit", "证据", "来源", "搜索", "核验", "审计")
ALTERNATIVE = ("alternative", "candidate", "strategy", "approach", "方案", "候选", "策略", "方法")
MISSING = ("missing", "omitted", "lack", "incomplete", "缺失", "遗漏", "未覆盖", "不完整")
SIDE_EFFECT = ("side effect", "write", "commit", "transaction", "副作用", "写入", "提交", "事务", "不可重复")


def _count(text: str, cues: tuple[str, ...]) -> int:
    lowered = text.lower()
    return sum(lowered.count(cue) for cue in cues)


def extract_semantic_extra_features(
    task_summary: str,
    validation_summary: str,
) -> dict[str, int]:
    combined = f"{task_summary}\n{validation_summary}"
    return {
        "validation_parallel_cue_count": _count(validation_summary, PARALLEL),
        "validation_sequential_cue_count": _count(validation_summary, SEQUENTIAL),
        "localized_repair_cue_count": _count(combined, LOCAL),
        "redundancy_cue_count": _count(combined, REDUNDANT),
        "evidence_cue_count": _count(combined, EVIDENCE),
        "alternative_cue_count": _count(combined, ALTERNATIVE),
        "missing_coverage_cue_count": _count(combined, MISSING),
        "side_effect_cue_count": _count(combined, SIDE_EFFECT),
    }
