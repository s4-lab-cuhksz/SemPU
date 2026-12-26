from __future__ import annotations

import threading
import uuid
from pathlib import Path
from typing import Any, Protocol

from .config import ParallelControlConfig
from .admission import ResourceAdmissionController, SnapshotResourceAdmissionController
from .contracts import (
    ModelExecutionDecision,
    NoAction,
    ParallelControlAction,
    ParallelDecisionPoint,
    ParallelOffer,
    ParallelPrediction,
    ShadowRecord,
    parallel_patterns_for_phase,
)
from .eligibility import check_parallel_eligibility
from .features import extract_parallel_features
from .predictor import (
    ParallelBenefitPredictor,
    UnavailableParallelBenefitPredictor,
    load_parallel_predictor,
)
from .telemetry import NullParallelTelemetry, ParallelTelemetry
from .protocol import (
    InvalidExecutionModeDecision,
    build_execution_mode_schema,
    parse_execution_mode_decision,
    render_parallel_offer_prompt,
)


class ParallelController(Protocol):
    @property
    def mode(self) -> str:
        ...

    def evaluate(self, point: ParallelDecisionPoint) -> ParallelControlAction:
        ...

    def decision_tool_schema(self, offer: ParallelOffer) -> dict[str, Any]:
        ...

    def offer_prompt(self, offer: ParallelOffer) -> str:
        ...

    def consume_model_decision(
        self,
        arguments: dict[str, Any],
        offer: ParallelOffer,
        *,
        current_step: int,
        max_subtasks: int,
    ) -> ModelExecutionDecision:
        ...

    def abandon_offer(self, offer: ParallelOffer, reason: str) -> None:
        ...


class DisabledParallelController:
    @property
    def mode(self) -> str:
        return "off"

    def evaluate(self, point: ParallelDecisionPoint) -> ParallelControlAction:
        return NoAction("controller_disabled")

    def decision_tool_schema(self, offer: ParallelOffer) -> dict[str, Any]:
        raise RuntimeError("parallel controller is disabled")

    def offer_prompt(self, offer: ParallelOffer) -> str:
        raise RuntimeError("parallel controller is disabled")

    def consume_model_decision(
        self,
        arguments: dict[str, Any],
        offer: ParallelOffer,
        *,
        current_step: int,
        max_subtasks: int,
    ) -> ModelExecutionDecision:
        raise RuntimeError("parallel controller is disabled")

    def abandon_offer(self, offer: ParallelOffer, reason: str) -> None:
        return None


class ShadowParallelController:
    def __init__(
        self,
        config: ParallelControlConfig,
        *,
        predictor: ParallelBenefitPredictor,
        telemetry: ParallelTelemetry,
    ):
        if config.mode != "shadow":
            raise ValueError("ShadowParallelController requires shadow mode")
        self.config = config
        self.predictor = predictor
        self.telemetry = telemetry

    @property
    def mode(self) -> str:
        return "shadow"

    def evaluate(self, point: ParallelDecisionPoint) -> ParallelControlAction:
        eligibility = check_parallel_eligibility(point, self.config)
        features = extract_parallel_features(point)
        prediction = _safe_predict(self.predictor, point, features)
        payload = {
            "telemetry_version": "semserve.parallel-telemetry.v1",
            "mode": self.mode,
            "decision_point": point.to_dict(),
            "eligibility": {
                "eligible": eligibility.eligible,
                "reason": eligibility.reason,
            },
            "features": features.to_dict(),
            "prediction": prediction.to_dict(),
            "thresholds": {
                "offer_threshold": self.config.offer_threshold,
                "minimum_confidence": self.config.minimum_confidence,
            },
            "behavior_changed": False,
        }
        self.telemetry.record("parallel_control_shadow_evaluated", payload)
        return ShadowRecord(
            reason=eligibility.reason,
            eligible=eligibility.eligible,
            features=features,
            prediction=prediction,
        )

    def decision_tool_schema(self, offer: ParallelOffer) -> dict[str, Any]:
        raise RuntimeError("shadow controller cannot issue offers")

    def offer_prompt(self, offer: ParallelOffer) -> str:
        raise RuntimeError("shadow controller cannot issue offers")

    def consume_model_decision(
        self,
        arguments: dict[str, Any],
        offer: ParallelOffer,
        *,
        current_step: int,
        max_subtasks: int,
    ) -> ModelExecutionDecision:
        raise RuntimeError("shadow controller cannot consume model decisions")

    def abandon_offer(self, offer: ParallelOffer, reason: str) -> None:
        return None


class ActiveParallelController:
    """Advisory controller for one phase-specific parallel expansion.

    The predictor may offer parallelism, but only the model can accept it through
    the structured protocol. Runtime mints every execution identity after parsing.
    Branch-local expansion is deliberately deferred until identity reattachment is
    implemented and verified separately.
    """

    def __init__(
        self,
        config: ParallelControlConfig,
        *,
        predictor: ParallelBenefitPredictor,
        telemetry: ParallelTelemetry,
        admission: ResourceAdmissionController,
    ):
        if config.mode != "active":
            raise ValueError("ActiveParallelController requires active mode")
        self.config = config
        self.predictor = predictor
        self.telemetry = telemetry
        self.admission = admission
        self._lock = threading.RLock()
        self._offers_by_run: dict[str, ParallelOffer] = {}
        self._offer_status: dict[str, str] = {}

    @property
    def mode(self) -> str:
        return "active"

    def evaluate(self, point: ParallelDecisionPoint) -> ParallelControlAction:
        if point.branch_id != "root" and not self.config.enable_branch_local_expansion:
            return NoAction("branch_local_protocol_not_installed")
        with self._lock:
            if point.run_id in self._offers_by_run:
                return NoAction("root_offer_budget_exhausted")
        eligibility = check_parallel_eligibility(point, self.config)
        features = extract_parallel_features(point)
        prediction = _safe_predict(self.predictor, point, features)
        if not eligibility.eligible:
            self._record_evaluation(point, eligibility.reason, prediction, False)
            return NoAction(eligibility.reason)
        if prediction.model_version == "unavailable" or prediction.model_version.startswith(
            "predictor_error:"
        ):
            self._record_evaluation(point, "predictor_unavailable", prediction, False)
            return NoAction("predictor_unavailable")
        if prediction.confidence < self.config.minimum_confidence:
            self._record_evaluation(point, "confidence_below_threshold", prediction, False)
            return NoAction("confidence_below_threshold")
        if min(
            prediction.parallelizable_probability,
            prediction.beneficial_probability,
        ) < self.config.offer_threshold:
            self._record_evaluation(point, "benefit_below_threshold", prediction, False)
            return NoAction("benefit_below_threshold")

        requested_width = max(
            2,
            min(
                point.available_width,
                self.config.max_parallel_width,
                max(2, prediction.recommended_width),
            ),
        )
        admission = self.admission.admit(
            requested_width=requested_width,
            estimated_tokens=max(1, point.token_usage),
            remaining_slo_ms=point.remaining_slo_ms,
            resource_snapshot=point.resource_snapshot,
        )
        self.telemetry.record(
            "parallel_control_admission",
            {
                "telemetry_version": "semserve.parallel-telemetry.v1",
                "mode": self.mode,
                "run_id": point.run_id,
                "task_id": point.task_id,
                "requested_width": requested_width,
                "admission": admission.to_dict(),
            },
        )
        if not admission.accepted:
            self._record_evaluation(point, admission.reason, prediction, False)
            return NoAction(admission.reason)
        width = admission.admitted_width
        phase_patterns = parallel_patterns_for_phase(point.decision_phase)
        if prediction.supported_patterns:
            supported = set(prediction.supported_patterns)
            allowed_patterns = tuple(
                pattern for pattern in phase_patterns if pattern in supported
            )
        else:
            # Backward-compatible fallback for static and legacy remote
            # predictors that predate supported_patterns telemetry.
            allowed_patterns = phase_patterns
        if (
            prediction.supported_patterns
            and prediction.recommended_pattern not in allowed_patterns
        ):
            self._record_evaluation(
                point,
                "pattern_not_supported_for_phase",
                prediction,
                False,
            )
            return NoAction("pattern_not_supported_for_phase")
        offer = ParallelOffer(
            # This identifier is scoped by the controller's pending-offer table;
            # twelve random hex digits are sufficient and materially easier for
            # non-constrained model backends to copy exactly than a full UUID.
            offer_id=f"offer-{uuid.uuid4().hex[:12]}",
            run_id=point.run_id,
            task_id=point.task_id,
            parent_node_id=point.node_id,
            branch_id=point.branch_id,
            attempt_id=point.attempt_id,
            created_step=point.step,
            expires_after_step=point.step + self.config.offer_ttl_steps,
            maximum_width=width,
            allowed_patterns=allowed_patterns,
            allowed_validator_refs=point.allowed_validator_refs,
            prediction=prediction,
            task_summary=point.task_summary,
            validation_summary=point.validation_summary,
            decision_phase=point.decision_phase,
        )
        with self._lock:
            self._offers_by_run[point.run_id] = offer
            self._offer_status[offer.offer_id] = "pending"
        self._record_evaluation(point, "offer_created", prediction, True)
        self.telemetry.record(
            "parallel_control_offer_created",
            {
                "telemetry_version": "semserve.parallel-telemetry.v1",
                "mode": self.mode,
                "offer": offer.to_dict(),
                "behavior_changed": True,
            },
        )
        return offer

    def decision_tool_schema(self, offer: ParallelOffer) -> dict[str, Any]:
        self._require_pending(offer)
        return build_execution_mode_schema(offer)

    def offer_prompt(self, offer: ParallelOffer) -> str:
        self._require_pending(offer)
        return render_parallel_offer_prompt(offer)

    def consume_model_decision(
        self,
        arguments: dict[str, Any],
        offer: ParallelOffer,
        *,
        current_step: int,
        max_subtasks: int,
    ) -> ModelExecutionDecision:
        self._require_pending(offer)
        if current_step > offer.expires_after_step:
            self.abandon_offer(offer, "offer_expired")
            raise InvalidExecutionModeDecision("parallel offer expired")
        decision = parse_execution_mode_decision(
            arguments,
            offer,
            max_subtasks=max_subtasks,
        )
        with self._lock:
            self._offer_status[offer.offer_id] = "consumed"
        self.telemetry.record(
            "parallel_control_model_decision",
            {
                "telemetry_version": "semserve.parallel-telemetry.v1",
                "mode": self.mode,
                "offer_id": offer.offer_id,
                "decision": type(decision).__name__,
                "reason_code": decision.reason_code,
            },
        )
        return decision

    def abandon_offer(self, offer: ParallelOffer, reason: str) -> None:
        with self._lock:
            if self._offer_status.get(offer.offer_id) == "pending":
                self._offer_status[offer.offer_id] = "abandoned"
        self.telemetry.record(
            "parallel_control_offer_abandoned",
            {
                "telemetry_version": "semserve.parallel-telemetry.v1",
                "mode": self.mode,
                "offer_id": offer.offer_id,
                "reason": reason,
            },
        )

    def _require_pending(self, offer: ParallelOffer) -> None:
        with self._lock:
            status = self._offer_status.get(offer.offer_id)
        if status != "pending":
            raise InvalidExecutionModeDecision(
                f"parallel offer is not pending: {status or 'unknown'}"
            )

    def _record_evaluation(
        self,
        point: ParallelDecisionPoint,
        reason: str,
        prediction: Any,
        behavior_changed: bool,
    ) -> None:
        self.telemetry.record(
            "parallel_control_active_evaluated",
            {
                "telemetry_version": "semserve.parallel-telemetry.v1",
                "mode": self.mode,
                "decision_point": point.to_dict(),
                "reason": reason,
                "prediction": prediction.to_dict(),
                "thresholds": {
                    "offer_threshold": self.config.offer_threshold,
                    "minimum_confidence": self.config.minimum_confidence,
                },
                "behavior_changed": behavior_changed,
            },
        )


def build_parallel_controller(
    config: ParallelControlConfig,
    *,
    predictor: ParallelBenefitPredictor | None = None,
    telemetry: ParallelTelemetry | None = None,
    admission: ResourceAdmissionController | None = None,
) -> ParallelController:
    if config.mode == "off":
        return DisabledParallelController()
    if predictor is None and config.classifier_path:
        predictor = load_parallel_predictor(Path(config.classifier_path))
    if config.mode == "shadow":
        return ShadowParallelController(
            config,
            predictor=predictor or UnavailableParallelBenefitPredictor(),
            telemetry=telemetry or NullParallelTelemetry(),
        )
    return ActiveParallelController(
        config,
        predictor=predictor or UnavailableParallelBenefitPredictor(),
        telemetry=telemetry or NullParallelTelemetry(),
        admission=admission or SnapshotResourceAdmissionController(config),
    )


def _safe_predict(
    predictor: ParallelBenefitPredictor,
    point: ParallelDecisionPoint,
    features: Any,
) -> Any:
    try:
        prediction = predictor.predict(point, features)
        for value in (
            prediction.parallelizable_probability,
            prediction.beneficial_probability,
            prediction.confidence,
        ):
            if not 0.0 <= float(value) <= 1.0:
                raise ValueError("probability outside [0, 1]")
        return prediction
    except Exception as exc:
        return ParallelPrediction(
            parallelizable_probability=0.0,
            beneficial_probability=0.0,
            confidence=0.0,
            model_version=f"predictor_error:{type(exc).__name__}",
        )
