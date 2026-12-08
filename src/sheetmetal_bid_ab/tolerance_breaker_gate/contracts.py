"""Contracts for tolerance breaker state machine, risk logit calibration, and OOD rejection."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


VALID_BREAKER_STATES: tuple[str, ...] = ("ARMED", "TRIPPED", "HALF_OPEN", "ROLLED_BACK")


class BreakerGateError(ValueError):
    """Raised when risk logits, calibration inputs, or breaker transitions are invalid."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class OodRiskAssessment:
    """Calibrated Softmax risk probabilities and Helmholtz free-energy OOD verdict."""

    probabilities: tuple[float, ...]
    max_probability: float
    log_sum_exp: float
    free_energy: float
    temperature: float
    free_energy_threshold: float
    is_ood: bool
    ood_reasons: tuple[str, ...] = field(default_factory=tuple)
    action: str = "ALLOW"

    def to_dict(self) -> dict[str, Any]:
        return {
            "probabilities": list(self.probabilities),
            "max_probability": self.max_probability,
            "log_sum_exp": self.log_sum_exp,
            "free_energy": self.free_energy,
            "temperature": self.temperature,
            "free_energy_threshold": self.free_energy_threshold,
            "is_ood": self.is_ood,
            "ood_reasons": list(self.ood_reasons),
            "action": self.action,
        }


@dataclass(frozen=True)
class BucketGuardrailSnapshot:
    """Per-bucket first-article defect and delivery SLA guardrail status."""

    bucket_name: str
    sample_count: int
    first_article_defect_rate: float
    delivery_breach_rate: float
    defect_breached: bool
    delivery_breached: bool
    ood_assessment: OodRiskAssessment | None
    status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "bucket_name": self.bucket_name,
            "sample_count": self.sample_count,
            "first_article_defect_rate": self.first_article_defect_rate,
            "delivery_breach_rate": self.delivery_breach_rate,
            "defect_breached": self.defect_breached,
            "delivery_breached": self.delivery_breached,
            "ood_assessment": None if self.ood_assessment is None else self.ood_assessment.to_dict(),
            "status": self.status,
        }


@dataclass(frozen=True)
class BreakerEvaluationResult:
    """Aggregate guardrail evaluation and circuit-breaker transition decision."""

    previous_state: str
    next_state: str
    should_trip: bool
    fallback_bucket: str
    config_hash: str
    cache_hit: bool
    trip_reasons: tuple[str, ...]
    ood_rejected_buckets: tuple[str, ...]
    bucket_snapshots: dict[str, BucketGuardrailSnapshot]

    def to_dict(self) -> dict[str, Any]:
        return {
            "previous_state": self.previous_state,
            "next_state": self.next_state,
            "should_trip": self.should_trip,
            "fallback_bucket": self.fallback_bucket,
            "config_hash": self.config_hash,
            "cache_hit": self.cache_hit,
            "trip_reasons": list(self.trip_reasons),
            "ood_rejected_buckets": list(self.ood_rejected_buckets),
            "bucket_snapshots": {k: v.to_dict() for k, v in self.bucket_snapshots.items()},
        }
