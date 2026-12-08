"""Contracts for offline mutex isolation, OOD rejection, and empty-vs-zero bucket verification."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class GuardEvalError(ValueError):
    """Raised when offline verification inputs are missing or malformed."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class MutexIsolationReport:
    """Offline proof of zero cross-experiment contamination within mutex domains."""

    total_requests: int
    domains_checked: tuple[str, ...]
    single_exposure_per_domain: bool
    batch_invariance_ok: bool
    orthogonal_layer_pair_count: int
    max_joint_deviation: float
    isolation_passed: bool
    violations: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_requests": self.total_requests,
            "domains_checked": list(self.domains_checked),
            "single_exposure_per_domain": self.single_exposure_per_domain,
            "batch_invariance_ok": self.batch_invariance_ok,
            "orthogonal_layer_pair_count": self.orthogonal_layer_pair_count,
            "max_joint_deviation": self.max_joint_deviation,
            "isolation_passed": self.isolation_passed,
            "violations": list(self.violations),
        }


@dataclass(frozen=True)
class OodCaseReport:
    """Single OOD or in-distribution case outcome."""

    case_id: str
    expected_ood: bool
    predicted_ood: bool
    matched_expectation: bool
    free_energy: float
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "expected_ood": self.expected_ood,
            "predicted_ood": self.predicted_ood,
            "matched_expectation": self.matched_expectation,
            "free_energy": self.free_energy,
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class OodEvalReport:
    """Aggregate OOD detection accuracy and false-positive rate."""

    total_cases: int
    ood_cases: int
    in_dist_cases: int
    ood_recall: float
    in_dist_false_positive_rate: float
    all_matched: bool
    cases: tuple[OodCaseReport, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_cases": self.total_cases,
            "ood_cases": self.ood_cases,
            "in_dist_cases": self.in_dist_cases,
            "ood_recall": self.ood_recall,
            "in_dist_false_positive_rate": self.in_dist_false_positive_rate,
            "all_matched": self.all_matched,
            "cases": [c.to_dict() for c in self.cases],
        }


@dataclass(frozen=True)
class EmptyZeroGuardrailReport:
    """Verification that empty-sample buckets and zero-defect buckets are cleanly distinguished."""

    empty_bucket_names: tuple[str, ...]
    zero_defect_bucket_names: tuple[str, ...]
    zero_outcome_bucket_names: tuple[str, ...]
    distinct_semantics_verified: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "empty_bucket_names": list(self.empty_bucket_names),
            "zero_defect_bucket_names": list(self.zero_defect_bucket_names),
            "zero_outcome_bucket_names": list(self.zero_outcome_bucket_names),
            "distinct_semantics_verified": self.distinct_semantics_verified,
        }


@dataclass(frozen=True)
class OfflineGuardEvalSummary:
    """Combined offline verification report across isolation, OOD, and guardrail checks."""

    overall_passed: bool
    mutex_isolation: MutexIsolationReport
    ood_eval: OodEvalReport
    empty_zero_guardrail: EmptyZeroGuardrailReport

    def to_dict(self) -> dict[str, Any]:
        return {
            "overall_passed": self.overall_passed,
            "mutex_isolation": self.mutex_isolation.to_dict(),
            "ood_eval": self.ood_eval.to_dict(),
            "empty_zero_guardrail": self.empty_zero_guardrail.to_dict(),
        }
