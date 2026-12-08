"""Uplift statistical evaluator separating empty-sample buckets from zero-defect buckets."""

from __future__ import annotations

import math
from typing import Any

from sheetmetal_bid_ab.bid_uplift_eval.contracts import (
    BucketUpliftReport,
    UpliftEvalError,
    UpliftSummaryReport,
    WilsonInterval,
)


class BidUpliftEvalService:
    """Computes quote adoption uplift, Wilson/Newcombe CIs, and zero/empty bucket distinctions."""

    def __init__(self, confidence_z: float = 1.959963984540054, min_bucket_samples: int = 10) -> None:
        if confidence_z <= 0.0 or not math.isfinite(confidence_z):
            raise UpliftEvalError("INVALID_Z", "confidence_z must be finite and > 0")
        if min_bucket_samples < 1:
            raise UpliftEvalError("INVALID_MIN_SAMPLES", "min_bucket_samples must be >= 1")
        self.confidence_z = confidence_z
        self.min_bucket_samples = min_bucket_samples

    @staticmethod
    def _normal_two_sided_p(z_stat: float) -> float:
        return math.erfc(abs(z_stat) / math.sqrt(2.0))

    def wilson_interval(self, successes: int, total: int, z: float | None = None) -> WilsonInterval:
        if total <= 0:
            raise UpliftEvalError("EMPTY_WILSON_DENOM", "total must be > 0 for Wilson interval")
        if successes < 0 or successes > total:
            raise UpliftEvalError("INVALID_SUCCESSES", f"successes {successes} outside [0, {total}]")
        eff_z = self.confidence_z if z is None else z
        p_hat = successes / total
        z2 = eff_z * eff_z
        denom = 1.0 + z2 / total
        center = (p_hat + z2 / (2.0 * total)) / denom
        margin = (eff_z * math.sqrt((p_hat * (1.0 - p_hat) + z2 / (4.0 * total)) / total)) / denom
        return WilsonInterval(
            lower=round(max(0.0, center - margin), 6),
            upper=round(min(1.0, center + margin), 6),
            z_score=eff_z,
        )

    def newcombe_difference_ci(
        self,
        treat_succ: int,
        treat_n: int,
        ctrl_succ: int,
        ctrl_n: int,
    ) -> tuple[float, float]:
        w_t = self.wilson_interval(treat_succ, treat_n)
        w_c = self.wilson_interval(ctrl_succ, ctrl_n)
        p_t = treat_succ / treat_n
        p_c = ctrl_succ / ctrl_n
        diff = p_t - p_c
        lower_err = math.sqrt((p_t - w_t.lower) ** 2 + (w_c.upper - p_c) ** 2)
        upper_err = math.sqrt((w_t.upper - p_t) ** 2 + (p_c - w_c.lower) ** 2)
        return round(diff - lower_err, 6), round(diff + upper_err, 6)

    @staticmethod
    def _extract_defect_rate(entry: dict[str, Any], sample_count: int) -> tuple[float | None, str]:
        if sample_count == 0:
            return None, "EMPTY_BUCKET"
        raw_rates = entry.get("first_article_defect_rates")
        offset = float(entry.get("offset_baseline", 0.0))
        if isinstance(raw_rates, (list, tuple)) and len(raw_rates) > 0:
            mean_defect = sum(float(x) - offset for x in raw_rates) / len(raw_rates)
            mean_defect = max(0.0, mean_defect)
        else:
            mean_defect = max(0.0, float(entry.get("first_article_defect_rate", 0.0)))
        if mean_defect == 0.0:
            return 0.0, "ZERO_DEFECT_BUCKET"
        return round(mean_defect, 6), "NON_ZERO_DEFECT"

    def evaluate(
        self,
        bucket_observations: dict[str, dict[str, Any]],
        control_bucket: str = "control_quote",
    ) -> UpliftSummaryReport:
        if not isinstance(bucket_observations, dict) or not bucket_observations:
            raise UpliftEvalError("EMPTY_OBSERVATIONS", "bucket_observations must be non-empty")
        if control_bucket not in bucket_observations:
            raise UpliftEvalError("MISSING_CONTROL", f"Control bucket {control_bucket!r} not found")

        ctrl_entry = bucket_observations[control_bucket]
        ctrl_n = int(ctrl_entry.get("sample_count", 0))
        ctrl_adopted = int(ctrl_entry.get("adopted_count", 0))
        if ctrl_n < 0 or ctrl_adopted < 0 or ctrl_adopted > ctrl_n:
            raise UpliftEvalError("INVALID_CONTROL_COUNTS", "Control bucket counts are invalid")

        ctrl_rate = (ctrl_adopted / ctrl_n) if ctrl_n > 0 else None
        if ctrl_n == 0:
            ctrl_status = "EMPTY_BUCKET"
        elif ctrl_adopted == 0:
            ctrl_status = "ZERO_OUTCOME_BUCKET"
        else:
            ctrl_status = "ACTIVE_CONTROL"

        reports: dict[str, BucketUpliftReport] = {}
        empty_cnt = 0
        zero_defect_cnt = 0
        zero_outcome_cnt = 0
        best_bucket: str | None = None
        best_yield = -1.0

        for bucket in sorted(bucket_observations):
            entry = bucket_observations[bucket]
            sample_count = int(entry.get("sample_count", 0))
            adopted_count = int(entry.get("adopted_count", 0))
            if sample_count < 0 or adopted_count < 0 or adopted_count > sample_count:
                raise UpliftEvalError(
                    "INVALID_BUCKET_COUNTS",
                    f"Bucket {bucket!r} has invalid sample_count={sample_count}, adopted_count={adopted_count}",
                )

            defect_rate, defect_status = self._extract_defect_rate(entry, sample_count)
            if defect_status == "ZERO_DEFECT_BUCKET":
                zero_defect_cnt += 1

            if sample_count == 0:
                empty_cnt += 1
                reports[bucket] = BucketUpliftReport(
                    bucket_name=bucket,
                    bucket_status="EMPTY_BUCKET",
                    defect_status=defect_status,
                    sample_count=0,
                    adopted_count=0,
                    adoption_rate=None,
                    first_article_defect_rate=None,
                    defect_adjusted_yield=None,
                    wilson_ci=None,
                    absolute_uplift_vs_control=None,
                    relative_uplift_vs_control=None,
                    diff_ci_lower=None,
                    diff_ci_upper=None,
                    p_value_vs_control=None,
                    statistically_significant=False,
                )
                continue

            adoption_rate = adopted_count / sample_count
            wilson = self.wilson_interval(adopted_count, sample_count)
            adj_yield = adoption_rate * (1.0 - (defect_rate or 0.0))

            if adopted_count == 0:
                zero_outcome_cnt += 1
                bucket_status = "ZERO_OUTCOME_BUCKET"
            elif sample_count < self.min_bucket_samples:
                bucket_status = "LOW_SAMPLE_BUCKET"
            else:
                bucket_status = "EVALUABLE_BUCKET"

            abs_uplift: float | None = None
            rel_uplift: float | None = None
            diff_lo: float | None = None
            diff_hi: float | None = None
            p_val: float | None = None
            sig = False

            if bucket != control_bucket and ctrl_rate is not None and ctrl_n > 0:
                abs_uplift = round(adoption_rate - ctrl_rate, 6)
                rel_uplift = round((adoption_rate - ctrl_rate) / ctrl_rate, 6) if ctrl_rate > 0.0 else None
                diff_lo, diff_hi = self.newcombe_difference_ci(adopted_count, sample_count, ctrl_adopted, ctrl_n)
                pooled = (adopted_count + ctrl_adopted) / (sample_count + ctrl_n)
                se = math.sqrt(max(0.0, pooled * (1.0 - pooled) * (1.0 / sample_count + 1.0 / ctrl_n)))
                if se > 0.0:
                    z_stat = (adoption_rate - ctrl_rate) / se
                    p_val = round(self._normal_two_sided_p(z_stat), 8)
                else:
                    p_val = 1.0
                sig = (
                    sample_count >= self.min_bucket_samples
                    and ctrl_n >= self.min_bucket_samples
                    and p_val < 0.05
                )

            if bucket != control_bucket and sample_count >= self.min_bucket_samples and adj_yield > best_yield:
                best_yield = adj_yield
                best_bucket = bucket

            reports[bucket] = BucketUpliftReport(
                bucket_name=bucket,
                bucket_status=bucket_status,
                defect_status=defect_status,
                sample_count=sample_count,
                adopted_count=adopted_count,
                adoption_rate=round(adoption_rate, 6),
                first_article_defect_rate=defect_rate,
                defect_adjusted_yield=round(adj_yield, 6),
                wilson_ci=wilson,
                absolute_uplift_vs_control=abs_uplift,
                relative_uplift_vs_control=rel_uplift,
                diff_ci_lower=diff_lo,
                diff_ci_upper=diff_hi,
                p_value_vs_control=p_val,
                statistically_significant=sig,
            )

        return UpliftSummaryReport(
            control_bucket=control_bucket,
            control_status=ctrl_status,
            empty_bucket_count=empty_cnt,
            zero_defect_bucket_count=zero_defect_cnt,
            zero_outcome_bucket_count=zero_outcome_cnt,
            best_treatment_bucket=best_bucket,
            buckets=reports,
        )
