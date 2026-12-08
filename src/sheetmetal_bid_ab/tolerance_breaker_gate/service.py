"""First-article out-of-tolerance breaker state machine, stable Softmax/LogSumExp, and OOD gate."""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any, Sequence

from sheetmetal_bid_ab.tolerance_breaker_gate.contracts import (
    VALID_BREAKER_STATES,
    BreakerEvaluationResult,
    BreakerGateError,
    BucketGuardrailSnapshot,
    OodRiskAssessment,
)


class ToleranceBreakerGateService:
    """Protects quoting traffic against first-article bend defect spikes and OOD streams."""

    def __init__(
        self,
        max_first_article_defect_rate: float = 0.035,
        max_delivery_breach_rate: float = 0.05,
        temperature: float = 1.5,
        free_energy_ood_threshold: float = -2.2,
        fallback_bucket: str = "control_quote",
        config_hash: str = "bootstrap-hash",
    ) -> None:
        if max_first_article_defect_rate <= 0.0 or max_delivery_breach_rate <= 0.0:
            raise BreakerGateError("INVALID_THRESHOLD", "Guardrail thresholds must be positive")
        if temperature <= 0.0 or not math.isfinite(temperature):
            raise BreakerGateError("INVALID_TEMPERATURE", "temperature must be finite and > 0")
        self.max_first_article_defect_rate = max_first_article_defect_rate
        self.max_delivery_breach_rate = max_delivery_breach_rate
        self.temperature = temperature
        self.free_energy_ood_threshold = free_energy_ood_threshold
        self.fallback_bucket = fallback_bucket
        self._active_config_hash = config_hash
        self._cache: dict[tuple[str, str], BreakerEvaluationResult] = {}

    @property
    def active_config_hash(self) -> str:
        return self._active_config_hash

    @property
    def cache_size(self) -> int:
        return len(self._cache)

    def invalidate_cache(
        self,
        new_config_hash: str,
        max_first_article_defect_rate: float | None = None,
        max_delivery_breach_rate: float | None = None,
        temperature: float | None = None,
        free_energy_ood_threshold: float | None = None,
        fallback_bucket: str | None = None,
    ) -> int:
        cleared = len(self._cache)
        self._cache.clear()
        self._active_config_hash = new_config_hash
        if max_first_article_defect_rate is not None:
            self.max_first_article_defect_rate = max_first_article_defect_rate
        if max_delivery_breach_rate is not None:
            self.max_delivery_breach_rate = max_delivery_breach_rate
        if temperature is not None:
            self.temperature = temperature
        if free_energy_ood_threshold is not None:
            self.free_energy_ood_threshold = free_energy_ood_threshold
        if fallback_bucket is not None:
            self.fallback_bucket = fallback_bucket
        return cleared

    @staticmethod
    def _validate_logits(logits: Sequence[float], temperature: float) -> list[float]:
        if not logits:
            raise BreakerGateError("EMPTY_LOGITS", "logits sequence cannot be empty")
        if isinstance(temperature, bool) or not isinstance(temperature, (int, float)) or temperature <= 0.0 or not math.isfinite(temperature):
            raise BreakerGateError("INVALID_TEMPERATURE", "temperature must be finite and > 0")
        cleaned: list[float] = []
        for idx, raw in enumerate(logits):
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                raise BreakerGateError("INVALID_LOGIT", f"logit[{idx}] must be numeric")
            val = float(raw)
            if not math.isfinite(val):
                raise BreakerGateError("NON_FINITE_LOGIT", f"logit[{idx}] is not finite: {raw!r}")
            cleaned.append(val)
        return cleaned

    @classmethod
    def shifted_log_sum_exp(cls, logits: Sequence[float], temperature: float = 1.0) -> float:
        """Compute log(sum(exp(z_i / T))) using max-value shift to eliminate overflow/underflow."""
        cleaned = cls._validate_logits(logits, temperature)
        scaled = [z / temperature for z in cleaned]
        max_val = max(scaled)
        sum_exp = sum(math.exp(v - max_val) for v in scaled)
        return max_val + math.log(sum_exp)

    @classmethod
    def temperature_softmax(cls, logits: Sequence[float], temperature: float = 1.0) -> tuple[float, ...]:
        """Compute numerically stable temperature-scaled Softmax probabilities."""
        cleaned = cls._validate_logits(logits, temperature)
        scaled = [z / temperature for z in cleaned]
        max_val = max(scaled)
        exps = [math.exp(v - max_val) for v in scaled]
        denom = sum(exps)
        return tuple(e / denom for e in exps)

    @classmethod
    def helmholtz_free_energy(cls, logits: Sequence[float], temperature: float = 1.5) -> float:
        """Compute Helmholtz free energy E(x; T) = -T * LogSumExp(z / T)."""
        lse = cls.shifted_log_sum_exp(logits, temperature=temperature)
        return -temperature * lse

    @staticmethod
    def compute_ece(
        confidences: Sequence[float],
        correct_flags: Sequence[int | bool],
        num_bins: int = 10,
    ) -> float:
        """Compute Expected Calibration Error (ECE) over equal-width confidence bins."""
        if len(confidences) != len(correct_flags):
            raise BreakerGateError("LENGTH_MISMATCH", "confidences and correct_flags length mismatch")
        if not confidences:
            return 0.0
        if num_bins < 1:
            raise BreakerGateError("INVALID_BINS", "num_bins must be >= 1")

        bin_counts = [0] * num_bins
        bin_conf_sum = [0.0] * num_bins
        bin_acc_sum = [0.0] * num_bins
        total = len(confidences)

        for conf, corr in zip(confidences, correct_flags):
            c = max(0.0, min(1.0, float(conf)))
            idx = min(num_bins - 1, int(c * num_bins))
            bin_counts[idx] += 1
            bin_conf_sum[idx] += c
            bin_acc_sum[idx] += 1.0 if bool(corr) else 0.0

        ece = 0.0
        for idx in range(num_bins):
            cnt = bin_counts[idx]
            if cnt == 0:
                continue
            avg_conf = bin_conf_sum[idx] / cnt
            avg_acc = bin_acc_sum[idx] / cnt
            ece += (cnt / total) * abs(avg_acc - avg_conf)
        return round(ece, 8)

    def assess_ood_and_risk(
        self,
        logits: Sequence[float],
        physical_envelope_ok: bool = True,
        physical_reasons: Sequence[str] = (),
        temperature: float | None = None,
        free_energy_threshold: float | None = None,
    ) -> OodRiskAssessment:
        eff_temp = self.temperature if temperature is None else temperature
        eff_thresh = self.free_energy_ood_threshold if free_energy_threshold is None else free_energy_threshold
        probs = self.temperature_softmax(logits, temperature=eff_temp)
        lse = self.shifted_log_sum_exp(logits, temperature=eff_temp)
        energy = -eff_temp * lse

        reasons: list[str] = list(physical_reasons)
        if not physical_envelope_ok and not reasons:
            reasons.append("PHYSICAL_ENVELOPE_VIOLATION")
        if energy > eff_thresh:
            reasons.append("FREE_ENERGY_OOD")

        is_ood = len(reasons) > 0
        action = "REJECT_OOD" if is_ood else "ALLOW"
        return OodRiskAssessment(
            probabilities=probs,
            max_probability=max(probs),
            log_sum_exp=lse,
            free_energy=energy,
            temperature=eff_temp,
            free_energy_threshold=eff_thresh,
            is_ood=is_ood,
            ood_reasons=tuple(dict.fromkeys(reasons)),
            action=action,
        )

    @staticmethod
    def transition_state(current_state: str, event: str) -> str:
        if current_state not in VALID_BREAKER_STATES:
            raise BreakerGateError("INVALID_BREAKER_STATE", f"Unknown breaker state: {current_state!r}")
        transitions: dict[tuple[str, str], str] = {
            ("ARMED", "BREACH_DETECTED"): "TRIPPED",
            ("ARMED", "MANUAL_TRIP"): "TRIPPED",
            ("ARMED", "ROLLBACK"): "ROLLED_BACK",
            ("HALF_OPEN", "BREACH_DETECTED"): "TRIPPED",
            ("HALF_OPEN", "MANUAL_TRIP"): "TRIPPED",
            ("HALF_OPEN", "PROBE_PASSED"): "ARMED",
            ("HALF_OPEN", "ROLLBACK"): "ROLLED_BACK",
            ("TRIPPED", "COOLDOWN_ELAPSED"): "HALF_OPEN",
            ("TRIPPED", "ROLLBACK"): "ROLLED_BACK",
            ("TRIPPED", "RECOVER_ARMED"): "ARMED",
            ("ROLLED_BACK", "RECOVER_ARMED"): "ARMED",
        }
        if (current_state, event) in transitions:
            return transitions[(current_state, event)]
        if event == "HOLD":
            return current_state
        raise BreakerGateError(
            "ILLEGAL_TRANSITION",
            f"Illegal breaker transition from {current_state} on event {event}",
        )

    def evaluate_guardrail(
        self,
        bucket_metrics: dict[str, dict[str, Any]],
        current_state: str = "ARMED",
        config_hash: str | None = None,
    ) -> BreakerEvaluationResult:
        if current_state not in VALID_BREAKER_STATES:
            raise BreakerGateError("INVALID_BREAKER_STATE", f"Unknown breaker state: {current_state!r}")
        if not isinstance(bucket_metrics, dict) or not bucket_metrics:
            raise BreakerGateError("EMPTY_METRICS", "bucket_metrics must be a non-empty mapping")

        eff_hash = config_hash or self._active_config_hash
        if eff_hash != self._active_config_hash:
            self.invalidate_cache(eff_hash)

        sig_raw = json.dumps(
            {"state": current_state, "metrics": bucket_metrics},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        eval_sig = hashlib.sha256(sig_raw).hexdigest()
        cache_key = (self._active_config_hash, eval_sig)
        cached = self._cache.get(cache_key)
        if cached is not None and cached.config_hash == self._active_config_hash:
            return BreakerEvaluationResult(
                previous_state=cached.previous_state,
                next_state=cached.next_state,
                should_trip=cached.should_trip,
                fallback_bucket=cached.fallback_bucket,
                config_hash=cached.config_hash,
                cache_hit=True,
                trip_reasons=cached.trip_reasons,
                ood_rejected_buckets=cached.ood_rejected_buckets,
                bucket_snapshots=dict(cached.bucket_snapshots),
            )

        snapshots: dict[str, BucketGuardrailSnapshot] = {}
        trip_reasons: list[str] = []
        ood_buckets: list[str] = []

        for bucket in sorted(bucket_metrics):
            entry = bucket_metrics[bucket]
            sample_count = int(entry.get("sample_count", 0))
            raw_rates = list(entry.get("first_article_defect_rates", []))
            offset = float(entry.get("offset_baseline", 0.0))
            adjusted_rates = [float(r) - offset for r in raw_rates]

            if sample_count <= 0:
                defect_rate = 0.0
                breach_rate = 0.0
                defect_breached = False
                delivery_breached = False
                status = "EMPTY_BUCKET"
            else:
                defect_rate = (sum(adjusted_rates) / len(adjusted_rates)) if adjusted_rates else float(entry.get("first_article_defect_rate", 0.0))
                breach_cnt = int(entry.get("delivery_breach_count", 0))
                breach_rate = breach_cnt / sample_count
                defect_breached = defect_rate > self.max_first_article_defect_rate
                delivery_breached = breach_rate > self.max_delivery_breach_rate
                status = "BREACHED" if (defect_breached or delivery_breached) else "HEALTHY"

            logits = entry.get("risk_logits")
            ood_res: OodRiskAssessment | None = None
            if isinstance(logits, (list, tuple)) and logits:
                env_ok = bool(entry.get("physical_envelope_ok", True))
                env_reasons = tuple(entry.get("physical_reasons", ()))
                ood_res = self.assess_ood_and_risk(
                    logits=logits,
                    physical_envelope_ok=env_ok,
                    physical_reasons=env_reasons,
                )
                if ood_res.is_ood:
                    ood_buckets.append(bucket)
                    if sample_count > 0:
                        trip_reasons.append(f"{bucket}:OOD_RISK")

            if defect_breached:
                trip_reasons.append(
                    f"{bucket}:FIRST_ARTICLE_DEFECT_SPIKE({defect_rate:.4f}>{self.max_first_article_defect_rate:.4f})"
                )
            if delivery_breached:
                trip_reasons.append(
                    f"{bucket}:DELIVERY_SLA_BREACH({breach_rate:.4f}>{self.max_delivery_breach_rate:.4f})"
                )

            snapshots[bucket] = BucketGuardrailSnapshot(
                bucket_name=bucket,
                sample_count=sample_count,
                first_article_defect_rate=round(defect_rate, 6),
                delivery_breach_rate=round(breach_rate, 6),
                defect_breached=defect_breached,
                delivery_breached=delivery_breached,
                ood_assessment=ood_res,
                status=status,
            )

        should_trip = len(trip_reasons) > 0
        if should_trip and current_state in {"ARMED", "HALF_OPEN"}:
            next_state = self.transition_state(current_state, "BREACH_DETECTED")
        else:
            next_state = current_state

        result = BreakerEvaluationResult(
            previous_state=current_state,
            next_state=next_state,
            should_trip=should_trip,
            fallback_bucket=self.fallback_bucket,
            config_hash=self._active_config_hash,
            cache_hit=False,
            trip_reasons=tuple(trip_reasons),
            ood_rejected_buckets=tuple(sorted(ood_buckets)),
            bucket_snapshots=snapshots,
        )
        self._cache[cache_key] = result
        return result
