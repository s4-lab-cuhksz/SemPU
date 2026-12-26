from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


PlacementMode = Literal["co_locate", "spread"]


@dataclass(frozen=True, slots=True)
class SemanticPlacementDecision:
    """Translate join semantics into a gateway routing-key scope."""

    mode: PlacementMode
    routing_key: str
    reason: str


def placement_for_join(
    *,
    join_policy: str,
    run_id: str,
    plan_id: str,
    attempt_id: str,
) -> SemanticPlacementDecision:
    """Choose co-location for barrier joins and spread for reclaimable races.

    The SGLang Gateway manual policy provides sticky placement for equal
    ``X-SMG-Routing-Key`` values.  Sharing a plan-scoped key therefore puts an
    ``all_terminal`` plan on one worker, while attempt-scoped keys let the
    gateway distribute independently cancellable branches by current load.
    """

    if join_policy in {"all_terminal", "top_k"}:
        barrier_label = "all-terminal" if join_policy == "all_terminal" else "top-k"
        return SemanticPlacementDecision(
            mode="co_locate",
            routing_key=f"semserve:{run_id}:{plan_id}:{barrier_label}",
            reason=f"all branches are required by the {join_policy} barrier join",
        )
    return SemanticPlacementDecision(
        mode="spread",
        routing_key=f"semserve:{run_id}:{attempt_id}",
        reason=f"{join_policy} can make sibling branches reclaimable",
    )
