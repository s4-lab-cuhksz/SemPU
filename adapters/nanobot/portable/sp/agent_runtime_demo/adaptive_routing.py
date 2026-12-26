from __future__ import annotations

from dataclasses import dataclass
import os
from typing import Literal

from agent_runtime_demo.types import RuntimeState


@dataclass(frozen=True, slots=True)
class AdaptiveRoutingPolicy:
    """Deterministic weak-to-strong escalation after semantic validation failure."""

    enabled: bool = False
    weak_model: str = "Qwen3-4B"
    strong_model: str = "Qwen3-8B"
    weak_validation_failure_threshold: int = 2
    critical_path_failure_threshold: int = 1
    max_branch_attempts: int = 2
    escalation_action: Literal["strong_model", "thinking"] = "strong_model"

    def __post_init__(self) -> None:
        if self.weak_validation_failure_threshold <= 0:
            raise ValueError("weak_validation_failure_threshold must be positive")
        if self.critical_path_failure_threshold <= 0:
            raise ValueError("critical_path_failure_threshold must be positive")
        if self.max_branch_attempts <= 0:
            raise ValueError("max_branch_attempts must be positive")
        if self.escalation_action not in {"strong_model", "thinking"}:
            raise ValueError("escalation_action must be strong_model or thinking")
        forbid_reasoning = os.getenv(
            "AGENT_RUNTIME_FORBID_REASONING", "true"
        ).strip().lower() in {"1", "true", "yes", "on"}
        if forbid_reasoning and self.escalation_action == "thinking":
            raise ValueError(
                "thinking escalation is disabled by the experiment no-reasoning policy"
            )

    @property
    def retry_model(self) -> str:
        # VSR v0.3 applies semantic reasoning decisions only through the MoM
        # entry.  An explicit weak-model request would bypass the reasoning
        # decision and silently leave Qwen thinking disabled.
        return self.strong_model if self.escalation_action == "strong_model" else ""

    @property
    def retry_target_model(self) -> str:
        return self.strong_model if self.escalation_action == "strong_model" else self.weak_model

    @property
    def retry_reasoning_mode(self) -> str:
        return "on" if self.escalation_action == "thinking" else "off"

    def record_validation_failure(self, state: RuntimeState) -> bool:
        """Update failure pressure and return True exactly when escalation starts."""

        if state.last_selected_model != self.weak_model:
            return False
        state.weak_validation_failures += 1
        already_escalated = (
            state.route_mode == "require_strong"
            if self.escalation_action == "strong_model"
            else state.reasoning_mode == "on"
        )
        if not self.enabled or already_escalated:
            return False
        threshold = self.weak_validation_failure_threshold
        if state.required_for_join and state.on_critical_path:
            threshold = self.critical_path_failure_threshold
        if state.weak_validation_failures < threshold:
            return False
        if self.escalation_action == "strong_model":
            state.route_mode = "require_strong"
            state.requested_model = self.strong_model
            target = f"require {self.strong_model}"
        else:
            state.route_mode = "auto"
            state.requested_model = ""
            state.reasoning_mode = "on"
            target = f"enable thinking on {self.weak_model}"
        state.escalation_reason = (
            f"{self.weak_model} validation failed "
            f"{state.weak_validation_failures} time(s); {target}"
        )
        return True

    def should_escalate_branch(
        self,
        *,
        last_selected_model: str,
        weak_failure_count: int,
        required_for_join: bool,
        on_critical_path: bool,
        attempt_ordinal: int,
    ) -> bool:
        if not self.enabled or last_selected_model != self.weak_model:
            return False
        if attempt_ordinal >= self.max_branch_attempts:
            return False
        threshold = self.weak_validation_failure_threshold
        if required_for_join and on_critical_path:
            threshold = self.critical_path_failure_threshold
        return weak_failure_count >= threshold
