from __future__ import annotations

from statistics import median
from typing import Iterable


def dynamic_critical_branches(
    *,
    active_branches: Iterable[str],
    dependencies: dict[str, tuple[str, ...]],
    observed_duration_ms: dict[str, float],
) -> tuple[set[str], dict[str, float]]:
    """Estimate the longest remaining branch path over the active DAG frontier.

    Observed attempt duration is used when available. Unseen nodes use the
    median observed duration, or one unit before any branch has completed.
    """

    active = set(active_branches)
    if not active:
        return set(), {}
    baseline = median(observed_duration_ms.values()) if observed_duration_ms else 1.0
    dependents: dict[str, list[str]] = {item: [] for item in dependencies}
    for child, parents in dependencies.items():
        for parent in parents:
            dependents.setdefault(parent, []).append(child)

    memo: dict[str, float] = {}

    def remaining(branch_id: str) -> float:
        cached = memo.get(branch_id)
        if cached is not None:
            return cached
        own = max(0.001, observed_duration_ms.get(branch_id, baseline))
        children = [child for child in dependents.get(branch_id, []) if child in active]
        value = own + (max(remaining(child) for child in children) if children else 0.0)
        memo[branch_id] = value
        return value

    scores = {branch_id: remaining(branch_id) for branch_id in active}
    maximum = max(scores.values())
    critical = {
        branch_id
        for branch_id, score in scores.items()
        if abs(score - maximum) <= max(0.001, maximum * 0.01)
    }
    return critical, scores
