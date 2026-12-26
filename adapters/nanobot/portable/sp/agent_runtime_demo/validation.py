from __future__ import annotations

import json
import subprocess
import time
import uuid
from urllib.request import Request, urlopen
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

try:
    from jsonschema import Draft202012Validator
except ImportError:  # pragma: no cover - exercised only in minimal installs
    Draft202012Validator = None  # type: ignore[assignment]


@dataclass(frozen=True, slots=True)
class CandidateResult:
    candidate_id: str
    branch_id: str
    attempt_id: str
    answer: str
    workspace: Path
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ValidatorResult:
    validator_id: str
    validator_type: str
    passed: bool
    status: str
    score: float | None = None
    reason: str = ""
    details: dict[str, Any] = field(default_factory=dict)
    duration_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class AcceptanceDecision:
    candidate_id: str
    accepted: bool
    status: str
    results: tuple[ValidatorResult, ...]
    score: float
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "accepted": self.accepted,
            "status": self.status,
            "score": self.score,
            "reason": self.reason,
            "results": [result.to_dict() for result in self.results],
        }


class CandidateValidator(Protocol):
    validator_id: str
    validator_type: str

    def validate(self, candidate: CandidateResult) -> ValidatorResult:
        ...


class JSONSchemaValidator:
    validator_type = "json_schema"

    def __init__(self, validator_id: str, schema: dict[str, Any]):
        if Draft202012Validator is None:
            raise RuntimeError("jsonschema is required for JSON Schema validation")
        Draft202012Validator.check_schema(schema)
        self.validator_id = validator_id
        self._validator = Draft202012Validator(schema)

    def validate(self, candidate: CandidateResult) -> ValidatorResult:
        started = time.monotonic()
        try:
            document = json.loads(candidate.answer)
        except json.JSONDecodeError as exc:
            return ValidatorResult(
                self.validator_id,
                self.validator_type,
                False,
                "rejected",
                reason=f"candidate is not valid JSON: {exc.msg}",
                duration_ms=(time.monotonic() - started) * 1000,
            )
        errors = sorted(self._validator.iter_errors(document), key=lambda item: list(item.path))
        if errors:
            first = errors[0]
            return ValidatorResult(
                self.validator_id,
                self.validator_type,
                False,
                "rejected",
                reason=first.message,
                details={"path": list(first.path)},
                duration_ms=(time.monotonic() - started) * 1000,
            )
        return ValidatorResult(
            self.validator_id,
            self.validator_type,
            True,
            "passed",
            score=1.0,
            duration_ms=(time.monotonic() - started) * 1000,
        )


class ArtifactValidator:
    validator_type = "artifact"

    def __init__(self, validator_id: str, paths: list[str], workspace: Path):
        self.validator_id = validator_id
        self.paths = tuple(paths)
        self.workspace = workspace.resolve()

    def validate(self, candidate: CandidateResult) -> ValidatorResult:
        started = time.monotonic()
        missing: list[str] = []
        for relative in self.paths:
            target = (self.workspace / relative).resolve()
            if target != self.workspace and self.workspace not in target.parents:
                return ValidatorResult(
                    self.validator_id,
                    self.validator_type,
                    False,
                    "error",
                    reason=f"artifact path escapes validation workspace: {relative}",
                    duration_ms=(time.monotonic() - started) * 1000,
                )
            if not target.is_file():
                missing.append(relative)
        passed = not missing
        return ValidatorResult(
            self.validator_id,
            self.validator_type,
            passed,
            "passed" if passed else "rejected",
            score=1.0 if passed else 0.0,
            reason="" if passed else "required artifacts are missing",
            details={"missing": missing},
            duration_ms=(time.monotonic() - started) * 1000,
        )


class CommandValidator:
    validator_type = "command"

    def __init__(
        self,
        validator_id: str,
        argv: tuple[str, ...],
        workspace: Path,
        timeout_seconds: float = 30.0,
    ):
        if not argv:
            raise ValueError("validation command argv cannot be empty")
        self.validator_id = validator_id
        self.argv = argv
        self.workspace = workspace.resolve()
        self.timeout_seconds = timeout_seconds

    def validate(self, candidate: CandidateResult) -> ValidatorResult:
        started = time.monotonic()
        try:
            completed = subprocess.run(
                self.argv,
                cwd=self.workspace,
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
                shell=False,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return ValidatorResult(
                self.validator_id,
                self.validator_type,
                False,
                "timed_out",
                reason=f"validation command timed out after {self.timeout_seconds}s",
                duration_ms=(time.monotonic() - started) * 1000,
            )
        except OSError as exc:
            return ValidatorResult(
                self.validator_id,
                self.validator_type,
                False,
                "error",
                reason=f"validation command could not start: {exc}",
                duration_ms=(time.monotonic() - started) * 1000,
            )
        passed = completed.returncode == 0
        return ValidatorResult(
            self.validator_id,
            self.validator_type,
            passed,
            "passed" if passed else "rejected",
            score=1.0 if passed else 0.0,
            reason="" if passed else f"validation command exited {completed.returncode}",
            details={
                "argv": list(self.argv),
                "exit_code": completed.returncode,
                "stdout_tail": completed.stdout[-4000:],
                "stderr_tail": completed.stderr[-4000:],
            },
            duration_ms=(time.monotonic() - started) * 1000,
        )


class CallableJudgeValidator:
    """Trusted adapter for an application-owned judge/model callback."""

    validator_type = "llm_judge"

    def __init__(
        self,
        validator_id: str,
        judge: Callable[[CandidateResult], tuple[bool, float, str]],
    ):
        self.validator_id = validator_id
        self.judge = judge

    def validate(self, candidate: CandidateResult) -> ValidatorResult:
        started = time.monotonic()
        try:
            passed, score, reason = self.judge(candidate)
        except BaseException as exc:
            return ValidatorResult(
                self.validator_id,
                self.validator_type,
                False,
                "error",
                reason=f"judge failed: {type(exc).__name__}: {exc}",
                duration_ms=(time.monotonic() - started) * 1000,
            )
        return ValidatorResult(
            self.validator_id,
            self.validator_type,
            bool(passed),
            "passed" if passed else "rejected",
            score=max(0.0, min(1.0, float(score))),
            reason=reason,
            duration_ms=(time.monotonic() - started) * 1000,
        )


class OpenAIJudgeValidator:
    """OpenAI-compatible judge that returns strict JSON; use a separate provider session."""

    validator_type = "llm_judge"

    def __init__(
        self,
        validator_id: str,
        base_url: str,
        model: str,
        task: str,
        api_key: str = "",
        timeout_seconds: float = 30.0,
        opener: Callable[..., Any] = urlopen,
    ):
        self.validator_id = validator_id
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.model = model
        self.task = task
        self.api_key = api_key
        self.timeout_seconds = timeout_seconds
        self.opener = opener

    def validate(self, candidate: CandidateResult) -> ValidatorResult:
        started = time.monotonic()
        payload = {
            "model": self.model,
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are an independent acceptance judge. Return only JSON with "
                        "accepted:boolean, score:number from 0 to 1, and reason:string."
                    ),
                },
                {
                    "role": "user",
                    "content": f"Task:\n{self.task}\n\nCandidate:\n{candidate.answer}",
                },
            ],
        }
        request = Request(
            self.url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                **({"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}),
            },
            method="POST",
        )
        try:
            with self.opener(request, timeout=self.timeout_seconds) as response:
                raw = json.loads(response.read().decode("utf-8"))
            verdict = json.loads(raw["choices"][0]["message"]["content"])
            accepted = verdict["accepted"]
            score = verdict["score"]
            reason = verdict.get("reason", "")
            if not isinstance(accepted, bool) or not isinstance(score, (int, float)):
                raise ValueError("judge verdict has invalid accepted/score fields")
        except BaseException as exc:
            return ValidatorResult(
                self.validator_id,
                self.validator_type,
                False,
                "error",
                reason=f"judge request failed: {type(exc).__name__}: {exc}",
                duration_ms=(time.monotonic() - started) * 1000,
            )
        return ValidatorResult(
            self.validator_id,
            self.validator_type,
            accepted,
            "passed" if accepted else "rejected",
            score=max(0.0, min(1.0, float(score))),
            reason=str(reason),
            duration_ms=(time.monotonic() - started) * 1000,
        )


class MultiReviewerValidator:
    validator_type = "multi_reviewer"

    def __init__(
        self,
        validator_id: str,
        reviewers: tuple[CandidateValidator, ...],
        required_passes: int | None = None,
    ):
        if not reviewers:
            raise ValueError("multi-reviewer validation requires reviewers")
        self.validator_id = validator_id
        self.reviewers = reviewers
        self.required_passes = required_passes or (len(reviewers) // 2 + 1)
        if self.required_passes > len(reviewers):
            raise ValueError("required reviewer passes exceeds reviewer count")

    def validate(self, candidate: CandidateResult) -> ValidatorResult:
        started = time.monotonic()
        results = [reviewer.validate(candidate) for reviewer in self.reviewers]
        passed_count = sum(result.passed for result in results)
        scores = [result.score for result in results if result.score is not None]
        passed = passed_count >= self.required_passes
        return ValidatorResult(
            self.validator_id,
            self.validator_type,
            passed,
            "passed" if passed else "rejected",
            score=sum(scores) / len(scores) if scores else (1.0 if passed else 0.0),
            reason=(
                f"reviewer agreement {passed_count}/{len(results)}; "
                f"required {self.required_passes}"
            ),
            details={"reviewers": [result.to_dict() for result in results]},
            duration_ms=(time.monotonic() - started) * 1000,
        )


class ValidationRegistry:
    """Runtime-owned registry. Plans may reference validators but cannot define commands."""

    def __init__(self) -> None:
        self._validators: dict[str, CandidateValidator] = {}

    def register(self, ref: str, validator: CandidateValidator) -> None:
        if not ref or ref in self._validators:
            raise ValueError(f"duplicate or empty validator ref: {ref}")
        self._validators[ref] = validator

    def registered_refs(self) -> tuple[str, ...]:
        """Return the validator references that a generated plan may use."""
        return tuple(sorted(self._validators))

    def resolve(self, ref: str) -> CandidateValidator:
        try:
            return self._validators[ref]
        except KeyError as exc:
            raise ValueError(f"unknown trusted validator ref: {ref}") from exc


class ValidationEngine:
    def __init__(self, registry: ValidationRegistry):
        self.registry = registry

    def evaluate(self, candidate: CandidateResult, policy: Any) -> AcceptanceDecision:
        refs = tuple(getattr(policy, "validators", ()))
        if not refs:
            return AcceptanceDecision(candidate.candidate_id, True, "accepted", (), 1.0)
        results: list[ValidatorResult] = []
        operator = getattr(policy, "operator", "all")
        for ref in refs:
            result = self.registry.resolve(ref).validate(candidate)
            results.append(result)
            if operator == "all" and not result.passed:
                break
            if operator == "any" and result.passed:
                break
        accepted = (
            all(result.passed for result in results) and len(results) == len(refs)
            if operator == "all"
            else any(result.passed for result in results)
        )
        scores = [result.score for result in results if result.score is not None]
        score = sum(scores) / len(scores) if scores else (1.0 if accepted else 0.0)
        minimum_score = float(getattr(policy, "minimum_score", 0.0))
        accepted = accepted and score >= minimum_score
        reason = "" if accepted else next(
            (result.reason for result in results if not result.passed and result.reason),
            f"candidate score {score:.3f} is below {minimum_score:.3f}",
        )
        return AcceptanceDecision(
            candidate.candidate_id,
            accepted,
            "accepted" if accepted else "rejected",
            tuple(results),
            score,
            reason,
        )


def new_candidate(branch_id: str, attempt_id: str, answer: str, workspace: Path) -> CandidateResult:
    return CandidateResult(
        candidate_id=f"candidate-{uuid.uuid4().hex}",
        branch_id=branch_id,
        attempt_id=attempt_id,
        answer=answer,
        workspace=workspace.resolve(),
    )
