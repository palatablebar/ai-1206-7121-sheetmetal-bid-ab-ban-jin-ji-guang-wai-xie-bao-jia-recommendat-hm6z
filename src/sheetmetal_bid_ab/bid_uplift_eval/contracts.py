"""Contracts for quote adoption uplift, confidence intervals, and bucket status codes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class UpliftEvalError(ValueError):
    """Raised when uplift input observations violate numerical or schema constraints."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class WilsonInterval:
    """Confidence interval bounds in [0.0, 1.0]."""

    lower: float
    upper: float
    z_score: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "lower": self.lower,
            "upper": self.upper,
            "z_score": self.z_score,
        }


@dataclass(frozen=True)
class BucketUpliftReport:
    """Adoption and defect-adjusted yield report for a single experiment bucket."""

    bucket_name: str
    bucket_status: str
    defect_status: str
    sample_count: int
    adopted_count: int
    adoption_rate: float | None
    first_article_defect_rate: float | None
    defect_adjusted_yield: float | None
    wilson_ci: WilsonInterval | None
    absolute_uplift_vs_control: float | None
    relative_uplift_vs_control: float | None
    diff_ci_lower: float | None
    diff_ci_upper: float | None
    p_value_vs_control: float | None
    statistically_significant: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "bucket_name": self.bucket_name,
            "bucket_status": self.bucket_status,
            "defect_status": self.defect_status,
            "sample_count": self.sample_count,
            "adopted_count": self.adopted_count,
            "adoption_rate": self.adoption_rate,
            "first_article_defect_rate": self.first_article_defect_rate,
            "defect_adjusted_yield": self.defect_adjusted_yield,
            "wilson_ci": None if self.wilson_ci is None else self.wilson_ci.to_dict(),
            "absolute_uplift_vs_control": self.absolute_uplift_vs_control,
            "relative_uplift_vs_control": self.relative_uplift_vs_control,
            "diff_ci_lower": self.diff_ci_lower,
            "diff_ci_upper": self.diff_ci_upper,
            "p_value_vs_control": self.p_value_vs_control,
            "statistically_significant": self.statistically_significant,
        }


@dataclass(frozen=True)
class UpliftSummaryReport:
    """Experiment-level uplift summary across all observed buckets."""

    control_bucket: str
    control_status: str
    empty_bucket_count: int
    zero_defect_bucket_count: int
    zero_outcome_bucket_count: int
    best_treatment_bucket: str | None
    buckets: dict[str, BucketUpliftReport]

    def to_dict(self) -> dict[str, Any]:
        return {
            "control_bucket": self.control_bucket,
            "control_status": self.control_status,
            "empty_bucket_count": self.empty_bucket_count,
            "zero_defect_bucket_count": self.zero_defect_bucket_count,
            "zero_outcome_bucket_count": self.zero_outcome_bucket_count,
            "best_treatment_bucket": self.best_treatment_bucket,
            "buckets": {k: v.to_dict() for k, v in self.buckets.items()},
        }
