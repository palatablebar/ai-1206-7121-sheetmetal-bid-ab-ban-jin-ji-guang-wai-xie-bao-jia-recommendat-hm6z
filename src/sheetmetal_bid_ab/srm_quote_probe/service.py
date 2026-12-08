"""Pure-stdlib chi-square SRM detector and single-pass Welford variance engine."""

from __future__ import annotations

import math
from typing import Sequence

from sheetmetal_bid_ab.srm_quote_probe.contracts import (
    SrmProbeError,
    SrmProbeResult,
    WelfordStatsResult,
)


def _reg_gamma_p_series(a: float, x: float) -> float:
    """Lower regularized incomplete gamma P(a, x) via power series."""
    if x <= 0.0:
        return 0.0
    ap = a
    term = 1.0 / a
    total = term
    for _ in range(300):
        ap += 1.0
        term *= x / ap
        total += term
        if abs(term) <= abs(total) * 1e-14:
            break
    log_prefactor = -x + a * math.log(x) - math.lgamma(a)
    return min(1.0, max(0.0, total * math.exp(log_prefactor)))


def _reg_gamma_q_cf(a: float, x: float) -> float:
    """Upper regularized incomplete gamma Q(a, x) via modified Lentz continued fraction."""
    tiny = 1e-30
    b = x + 1.0 - a
    c = 1.0 / tiny
    d = 1.0 / b if abs(b) > tiny else 1.0 / tiny
    h = d
    for idx in range(1, 300):
        an = -idx * (idx - a)
        b += 2.0
        d = an * d + b
        if abs(d) < tiny:
            d = tiny
        c = b + an / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) <= 1e-14:
            break
    log_prefactor = -x + a * math.log(x) - math.lgamma(a)
    return min(1.0, max(0.0, math.exp(log_prefactor) * h))


def chi2_survival_function(chi2_stat: float, df: int) -> float:
    """Compute exact P(Chi2_df >= chi2_stat) in pure Python standard library."""
    if df <= 0:
        raise SrmProbeError("INVALID_DF", "Degrees of freedom must be positive")
    if chi2_stat <= 0.0:
        return 1.0
    a = 0.5 * df
    x = 0.5 * chi2_stat
    if x < a + 1.0:
        return max(0.0, min(1.0, 1.0 - _reg_gamma_p_series(a, x)))
    return _reg_gamma_q_cf(a, x)


class WelfordOnlineAccumulator:
    """Single-pass Welford accumulator resilient to large constant offsets and zero variance."""

    def __init__(self, eps: float = 1e-12) -> None:
        if eps <= 0.0 or not math.isfinite(eps):
            raise SrmProbeError("INVALID_EPS", "eps must be finite and > 0")
        self.eps = eps
        self.count = 0
        self.mean = 0.0
        self.m2 = 0.0
        self.min_value = 0.0
        self.max_value = 0.0

    def update(self, value: float) -> None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise SrmProbeError("INVALID_OBSERVATION", "Observation must be numeric")
        x = float(value)
        if not math.isfinite(x):
            raise SrmProbeError("NON_FINITE_OBSERVATION", f"Non-finite observation: {value!r}")

        self.count += 1
        if self.count == 1:
            self.min_value = x
            self.max_value = x
        else:
            if x < self.min_value:
                self.min_value = x
            if x > self.max_value:
                self.max_value = x

        delta = x - self.mean
        self.mean += delta / self.count
        delta2 = x - self.mean
        self.m2 += delta * delta2

    def update_many(self, values: Sequence[float]) -> None:
        for val in values:
            self.update(val)

    def summarize(self) -> WelfordStatsResult:
        if self.count == 0:
            return WelfordStatsResult(
                status="EMPTY_OBSERVATIONS",
                count=0,
                mean=0.0,
                population_variance=0.0,
                sample_variance=0.0,
                population_std=0.0,
                sample_std=0.0,
                min_value=0.0,
                max_value=0.0,
                eps=self.eps,
                zero_variance_guarded=True,
            )

        pop_var = max(0.0, self.m2 / self.count)
        samp_var = max(0.0, self.m2 / (self.count - 1)) if self.count >= 2 else 0.0
        # Keep eps strictly inside sqrt to prevent zero-variance division by zero.
        pop_std = math.sqrt(pop_var + self.eps)
        samp_std = math.sqrt(samp_var + self.eps)
        zero_guarded = pop_var <= 1e-18
        status = "ZERO_VARIANCE_CONSTANT" if zero_guarded else "OK"
        return WelfordStatsResult(
            status=status,
            count=self.count,
            mean=self.mean,
            population_variance=pop_var,
            sample_variance=samp_var,
            population_std=pop_std,
            sample_std=samp_std,
            min_value=self.min_value,
            max_value=self.max_value,
            eps=self.eps,
            zero_variance_guarded=zero_guarded,
        )

    def z_score(self, value: float) -> float:
        stats = self.summarize()
        if stats.count == 0:
            return 0.0
        denom = math.sqrt(max(0.0, stats.population_variance) + self.eps)
        return (float(value) - stats.mean) / denom


class SrmQuoteProbeService:
    """Monitors experiment bucket SRM and stabilizes first-article defect variance."""

    def __init__(self, alpha: float = 0.001, min_sample_size: int = 30, welford_eps: float = 1e-12) -> None:
        if not (0.0 < alpha < 1.0):
            raise SrmProbeError("INVALID_ALPHA", "alpha must be in (0, 1)")
        if min_sample_size < 1:
            raise SrmProbeError("INVALID_MIN_SAMPLE", "min_sample_size must be >= 1")
        self.alpha = alpha
        self.min_sample_size = min_sample_size
        self.welford_eps = welford_eps

    def check_srm(
        self,
        expected_weights_bps: dict[str, int | float],
        observed_counts: dict[str, int],
        alpha: float | None = None,
    ) -> SrmProbeResult:
        eff_alpha = self.alpha if alpha is None else alpha
        if not (0.0 < eff_alpha < 1.0):
            raise SrmProbeError("INVALID_ALPHA", "alpha must be in (0, 1)")
        if not expected_weights_bps:
            raise SrmProbeError("EMPTY_EXPECTED_WEIGHTS", "expected_weights_bps cannot be empty")

        positive_weights: dict[str, float] = {}
        for bucket, w in expected_weights_bps.items():
            if isinstance(w, bool) or not isinstance(w, (int, float)) or w < 0:
                raise SrmProbeError("INVALID_WEIGHT", f"Invalid weight for {bucket!r}: {w!r}")
            if w > 0:
                positive_weights[bucket] = float(w)

        if len(positive_weights) < 2:
            raise SrmProbeError("INSUFFICIENT_BUCKETS", "SRM requires at least 2 positive-weight buckets")

        for bucket, cnt in observed_counts.items():
            if isinstance(cnt, bool) or not isinstance(cnt, int) or cnt < 0:
                raise SrmProbeError("INVALID_COUNT", f"Observed count for {bucket!r} must be int >= 0")

        unexpected = tuple(sorted(b for b, cnt in observed_counts.items() if cnt > 0 and b not in positive_weights))
        total_weight = sum(positive_weights.values())
        aligned_observed = {b: int(observed_counts.get(b, 0)) for b in sorted(positive_weights)}
        total_observed = sum(aligned_observed.values())
        df = len(positive_weights) - 1

        if total_observed == 0:
            return SrmProbeResult(
                status="EMPTY_TRAFFIC",
                total_observed=0,
                degrees_of_freedom=df,
                chi2_statistic=0.0,
                p_value=1.0,
                alpha=eff_alpha,
                is_srm_detected=False,
                expected_counts={b: 0.0 for b in sorted(positive_weights)},
                observed_counts=aligned_observed,
                bucket_deviations_pct={b: 0.0 for b in sorted(positive_weights)},
                unexpected_buckets=unexpected,
            )

        expected_counts: dict[str, float] = {}
        deviations_pct: dict[str, float] = {}
        chi2 = 0.0
        for bucket in sorted(positive_weights):
            exp_c = total_observed * (positive_weights[bucket] / total_weight)
            obs_c = aligned_observed[bucket]
            expected_counts[bucket] = round(exp_c, 6)
            diff = obs_c - exp_c
            chi2 += (diff * diff) / exp_c
            deviations_pct[bucket] = round((diff / exp_c) * 100.0, 4)

        p_val = chi2_survival_function(chi2, df)
        if total_observed < self.min_sample_size:
            status = "INSUFFICIENT_SAMPLE"
            detected = False
        else:
            detected = (p_val < eff_alpha) or bool(unexpected)
            status = "SRM_ALERT" if detected else "BALANCED"

        return SrmProbeResult(
            status=status,
            total_observed=total_observed,
            degrees_of_freedom=df,
            chi2_statistic=round(chi2, 6),
            p_value=p_val,
            alpha=eff_alpha,
            is_srm_detected=detected,
            expected_counts=expected_counts,
            observed_counts=aligned_observed,
            bucket_deviations_pct=deviations_pct,
            unexpected_buckets=unexpected,
        )

    def summarize_defect_rates(self, rates: Sequence[float], eps: float | None = None) -> WelfordStatsResult:
        acc = WelfordOnlineAccumulator(eps=self.welford_eps if eps is None else eps)
        acc.update_many(rates)
        return acc.summarize()

    def standardize_defect_rates(self, rates: Sequence[float], eps: float | None = None) -> tuple[list[float], WelfordStatsResult]:
        acc = WelfordOnlineAccumulator(eps=self.welford_eps if eps is None else eps)
        acc.update_many(rates)
        stats = acc.summarize()
        if stats.count == 0:
            return [], stats
        denom = math.sqrt(max(0.0, stats.population_variance) + stats.eps)
        standardized = [(float(r) - stats.mean) / denom for r in rates]
        return standardized, stats
