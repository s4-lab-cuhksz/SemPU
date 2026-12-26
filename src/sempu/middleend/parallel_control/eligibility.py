from __future__ import annotations

from dataclasses import dataclass

from sempu.middleend.parallel_control.config import ParallelControlConfig
from sempu.middleend.parallel_control.contracts import ParallelDecisionPoint


@dataclass(frozen=True, slots=True)
class EligibilityResult:
    eligible: bool
    reason: str


def check_parallel_eligibility(
    point: ParallelDecisionPoint,
    config: ParallelControlConfig,
) -> EligibilityResult:
    if point.decision_phase != config.decision_phase:
        return EligibilityResult(False, "decision_phase_mismatch")
    if point.has_non_idempotent_side_effects and not config.allow_write_tools:
        return EligibilityResult(False, "non_idempotent_side_effect")
    if point.decision_phase == "initial":
        if point.event_type != "initial_planning":
            return EligibilityResult(False, "invalid_initial_event")
        if point.depth != 0 or point.branch_id != "root":
            return EligibilityResult(False, "initial_offer_requires_root")
        if point.available_width < 2:
            return EligibilityResult(False, "parallel_capacity_below_two")
        if config.require_validator and not point.allowed_validator_refs:
            return EligibilityResult(False, "validator_unavailable")
        if (
            point.remaining_slo_ms is not None
            and point.remaining_slo_ms < config.minimum_remaining_slo_ms
        ):
            return EligibilityResult(False, "insufficient_remaining_slo")
        return EligibilityResult(True, "eligible")
    if point.depth + 1 >= config.maximum_depth:
        return EligibilityResult(False, "maximum_depth_reached")
    if point.local_expansions_used >= config.max_local_expansions:
        return EligibilityResult(False, "local_expansion_budget_exhausted")
    if point.available_width < 2:
        return EligibilityResult(False, "parallel_capacity_below_two")
    if config.require_validator and not point.allowed_validator_refs:
        return EligibilityResult(False, "validator_unavailable")
    if (
        point.remaining_slo_ms is not None
        and point.remaining_slo_ms < config.minimum_remaining_slo_ms
    ):
        return EligibilityResult(False, "insufficient_remaining_slo")
    if not (point.required_for_join or point.on_critical_path or point.join_blocked):
        return EligibilityResult(False, "non_critical_optional_path")
    return EligibilityResult(True, "eligible")
