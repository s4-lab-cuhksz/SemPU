from __future__ import annotations

from dataclasses import dataclass, fields
import json
import math
from pathlib import Path
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .contracts import ParallelDecisionPoint, ParallelFeatureVector, ParallelPrediction
from .semantic_features import extract_semantic_extra_features


class ParallelBenefitPredictor(Protocol):
    def predict(
        self,
        point: ParallelDecisionPoint,
        features: ParallelFeatureVector,
    ) -> ParallelPrediction:
        ...


class UnavailableParallelBenefitPredictor:
    """Fail-closed predictor used until a trained artifact is configured."""

    def predict(
        self,
        point: ParallelDecisionPoint,
        features: ParallelFeatureVector,
    ) -> ParallelPrediction:
        return ParallelPrediction(
            parallelizable_probability=0.0,
            beneficial_probability=0.0,
            confidence=0.0,
            model_version="unavailable",
        )


@dataclass(frozen=True, slots=True)
class StaticParallelBenefitPredictor:
    """Deterministic test double; it is never selected by production config."""

    prediction: ParallelPrediction

    def predict(
        self,
        point: ParallelDecisionPoint,
        features: ParallelFeatureVector,
    ) -> ParallelPrediction:
        return self.prediction


class RuleBaselineParallelBenefitPredictor:
    """Transparent baseline for Shadow experiments, not a production policy."""

    model_version = "rule-baseline.v1"

    def predict(
        self,
        point: ParallelDecisionPoint,
        features: ParallelFeatureVector,
    ) -> ParallelPrediction:
        semantic_margin = (
            features.parallel_cue_count
            + features.comparison_cue_count
            - features.sequential_cue_count
        )
        parallelizable = _sigmoid(0.8 * semantic_margin - 0.4)
        resource_penalty = 0.0
        if features.resource_available_slots is not None:
            resource_penalty = max(0.0, 2.0 - features.resource_available_slots) * 0.8
        beneficial = _sigmoid(
            0.7 * semantic_margin
            + 0.6 * features.on_critical_path
            + 0.8 * features.join_blocked
            - 0.5 * features.local_expansions_used
            - resource_penalty
            - 0.5
        )
        pattern = (
            "independent_alternatives"
            if features.comparison_cue_count > 0
            else "independent_subtasks"
        )
        return ParallelPrediction(
            parallelizable_probability=parallelizable,
            beneficial_probability=beneficial,
            recommended_pattern=pattern,
            recommended_width=max(2, min(3, features.available_width)),
            confidence=min(0.95, 0.55 + abs(semantic_margin) * 0.1),
            model_version=self.model_version,
            supported_patterns=("independent_subtasks", "independent_alternatives"),
        )


class LinearJSONParallelBenefitPredictor:
    """Small calibrated linear model stored as auditable JSON."""

    SCHEMA_VERSION = "semserve.parallel-linear.v1"

    def __init__(self, artifact: dict[str, Any]):
        if artifact.get("schema_version") != self.SCHEMA_VERSION:
            raise ValueError("unsupported parallel classifier schema_version")
        self.artifact = artifact
        self.feature_names = tuple(artifact.get("feature_names") or ())
        if not self.feature_names:
            raise ValueError("classifier feature_names cannot be empty")
        if artifact.get("feature_version") != "semserve.parallel-features.v2":
            raise ValueError("classifier feature_version is incompatible")
        self.means = self._vector("means", default=0.0)
        self.scales = self._vector("scales", default=1.0)
        if any(scale <= 0 for scale in self.scales):
            raise ValueError("classifier scales must be positive")
        self.parallel_head = self._head("parallelizable")
        self.benefit_head = self._head("beneficial")
        self.pattern_heads = {
            name: self._validate_head(value, f"patterns.{name}")
            for name, value in (artifact.get("patterns") or {}).items()
        }
        self.width = artifact.get("width") or {"value": 2}
        raw_confidence = artifact.get("confidence", 0.5)
        self.confidence_head = (
            self._validate_head(raw_confidence, "confidence")
            if isinstance(raw_confidence, dict) and "weights" in raw_confidence
            else None
        )
        self.fixed_confidence = (
            None if self.confidence_head is not None else float(raw_confidence)
        )
        self.model_version = str(artifact.get("model_version") or "unnamed")

    @classmethod
    def load(cls, path: Path | str) -> "LinearJSONParallelBenefitPredictor":
        return cls(json.loads(Path(path).read_text(encoding="utf-8")))

    def predict(
        self,
        point: ParallelDecisionPoint,
        features: ParallelFeatureVector,
    ) -> ParallelPrediction:
        raw = features.to_dict()
        raw.update(
            extract_semantic_extra_features(
                point.task_summary,
                point.validation_summary,
            )
        )
        vector = []
        for index, name in enumerate(self.feature_names):
            value = raw.get(name)
            numeric = 0.0 if value is None or isinstance(value, str) else float(value)
            vector.append((numeric - self.means[index]) / self.scales[index])
        parallelizable = _sigmoid(_linear(self.parallel_head, vector))
        beneficial = _sigmoid(_linear(self.benefit_head, vector))
        if self.pattern_heads:
            pattern = max(
                self.pattern_heads,
                key=lambda name: _linear(self.pattern_heads[name], vector),
            )
        else:
            pattern = "independent_subtasks"
        if "weights" in self.width:
            width_value = round(_linear(self._validate_head(self.width, "width"), vector))
        else:
            width_value = int(self.width.get("value", 2))
        width_value = max(
            int(self.width.get("minimum", 2)),
            min(int(self.width.get("maximum", 8)), int(width_value)),
        )
        confidence = (
            _sigmoid(_linear(self.confidence_head, vector))
            if self.confidence_head is not None
            else float(self.fixed_confidence)
        )
        return ParallelPrediction(
            parallelizable_probability=parallelizable,
            beneficial_probability=beneficial,
            expected_quality_delta=float(self.artifact.get("expected_quality_delta", 0.0)),
            expected_latency_delta_ms=float(
                self.artifact.get("expected_latency_delta_ms", 0.0)
            ),
            expected_token_delta=float(self.artifact.get("expected_token_delta", 0.0)),
            expected_gpu_seconds_delta=float(
                self.artifact.get("expected_gpu_seconds_delta", 0.0)
            ),
            recommended_pattern=pattern,
            recommended_width=width_value,
            confidence=confidence,
            model_version=self.model_version,
            supported_patterns=tuple(self.pattern_heads),
        )

    def _head(self, name: str) -> dict[str, Any]:
        return self._validate_head(self.artifact.get(name), name)

    def _validate_head(self, head: Any, name: str) -> dict[str, Any]:
        if not isinstance(head, dict):
            raise ValueError(f"classifier head {name} must be an object")
        weights = head.get("weights")
        if not isinstance(weights, list) or len(weights) != len(self.feature_names):
            raise ValueError(f"classifier head {name} has invalid weight count")
        return {
            "weights": [float(value) for value in weights],
            "intercept": float(head.get("intercept", 0.0)),
        }

    def _vector(self, name: str, *, default: float) -> list[float]:
        value = self.artifact.get(name)
        if value is None:
            return [default] * len(self.feature_names)
        if not isinstance(value, list) or len(value) != len(self.feature_names):
            raise ValueError(f"classifier {name} has invalid length")
        return [float(item) for item in value]


class RemoteParallelBenefitPredictor:
    def __init__(self, url: str, *, timeout_seconds: float = 0.2):
        self.url = url
        self.timeout_seconds = max(0.01, timeout_seconds)

    def predict(
        self,
        point: ParallelDecisionPoint,
        features: ParallelFeatureVector,
    ) -> ParallelPrediction:
        payload = json.dumps(
            {"decision_point": point.to_dict(), "features": features.to_dict()}
        ).encode("utf-8")
        request = Request(
            self.url,
            data=payload,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                body = json.loads(response.read().decode("utf-8"))
        except (HTTPError, URLError, OSError, TimeoutError, json.JSONDecodeError) as exc:
            raise RuntimeError("remote parallel predictor unavailable") from exc
        allowed = {item.name for item in fields(ParallelPrediction)}
        unknown = set(body) - allowed
        if unknown:
            raise ValueError("remote predictor returned unsupported fields")
        if "supported_patterns" in body:
            body["supported_patterns"] = tuple(body["supported_patterns"])
        return ParallelPrediction(**body)


def load_parallel_predictor(path: Path | str) -> ParallelBenefitPredictor:
    return LinearJSONParallelBenefitPredictor.load(path)


def _linear(head: dict[str, Any], vector: list[float]) -> float:
    return float(head["intercept"]) + sum(
        weight * value for weight, value in zip(head["weights"], vector)
    )


def _sigmoid(value: float) -> float:
    bounded = max(-40.0, min(40.0, value))
    return 1.0 / (1.0 + math.exp(-bounded))
