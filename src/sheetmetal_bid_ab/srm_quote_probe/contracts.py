"""Contracts for Sample Ratio Mismatch chi-square checks and Welford variance reduction."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class SrmProbeError(ValueError):
    """Raised when SRM or Welford inputs fail structural validation."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class SrmProbeResult:
    """Chi-square goodness-of-fit SRM inspection outcome."""

    status: str
    total_observed: int
    degrees_of_freedom: int
    chi2_statistic: float
    p_value: float
    alpha: float
    is_srm_detected: bool
    expected_counts: dict[str, float]
    observed_counts: dict[str, int]
    bucket_deviations_pct: dict[str, float]
    unexpected_buckets: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "total_observed": self.total_observed,
            "degrees_of_freedom": self.degrees_of_freedom,
            "chi2_statistic": self.chi2_statistic,
            "p_value": self.p_value,
            "alpha": self.alpha,
            "is_srm_detected": self.is_srm_detected,
            "expected_counts": dict(self.expected_counts),
            "observed_counts": dict(self.observed_counts),
            "bucket_deviations_pct": dict(self.bucket_deviations_pct),
            "unexpected_buckets": list(self.unexpected_buckets),
        }


@dataclass(frozen=True)
class WelfordStatsResult:
    """Numerically stable single-pass Welford statistics for first-article bend defect rates."""

    status: str
    count: int
    mean: float
    population_variance: float
    sample_variance: float
    population_std: float
    sample_std: float
    min_value: float
    max_value: float
    eps: float
    zero_variance_guarded: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "count": self.count,
            "mean": self.mean,
            "population_variance": self.population_variance,
            "sample_variance": self.sample_variance,
            "population_std": self.population_std,
            "sample_std": self.sample_std,
            "min_value": self.min_value,
            "max_value": self.max_value,
            "eps": self.eps,
            "zero_variance_guarded": self.zero_variance_guarded,
        }
