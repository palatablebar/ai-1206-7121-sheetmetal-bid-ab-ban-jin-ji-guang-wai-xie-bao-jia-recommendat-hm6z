"""Unit tests for tolerance_breaker_gate module."""

from __future__ import annotations

from decimal import Decimal, getcontext
import math
import unittest

from sheetmetal_bid_ab.tolerance_breaker_gate import (
    BreakerGateError,
    ToleranceBreakerGateService,
)


class TestToleranceBreakerGate(unittest.TestCase):
    def setUp(self) -> None:
        self.gate = ToleranceBreakerGateService(
            max_first_article_defect_rate=0.035,
            max_delivery_breach_rate=0.05,
            temperature=1.5,
            free_energy_ood_threshold=-2.2,
            fallback_bucket="control_quote",
            config_hash="gate-h1",
        )

    def test_extreme_500_logits_lse_and_softmax_match_decimal_oracle(self) -> None:
        logits = [-500.0, 480.0, 500.0]
        temp = 1.5
        lse = self.gate.shifted_log_sum_exp(logits, temperature=temp)
        probs = self.gate.temperature_softmax(logits, temperature=temp)

        getcontext().prec = 70
        d_temp = Decimal(str(temp))
        scaled = [Decimal(str(z)) / d_temp for z in logits]
        shift = max(scaled)
        exps = [(s - shift).exp() for s in scaled]
        sum_exp = sum(exps)
        oracle_lse = float(shift + sum_exp.ln())
        oracle_probs = [float(e / sum_exp) for e in exps]

        self.assertTrue(math.isfinite(lse))
        self.assertLess(abs(lse - oracle_lse), 1e-6)
        self.assertAlmostEqual(sum(probs), 1.0, places=9)
        for p, op in zip(probs, oracle_probs):
            self.assertTrue(math.isfinite(p))
            self.assertLess(abs(p - op), 1e-6)

    def test_free_energy_ood_rejection_and_in_dist_acceptance(self) -> None:
        in_dist = self.gate.assess_ood_and_risk([4.2, -1.4, -2.1], physical_envelope_ok=True)
        self.assertFalse(in_dist.is_ood)
        self.assertEqual(in_dist.action, "ALLOW")
        self.assertLess(in_dist.free_energy, -2.2)

        ood_flat = self.gate.assess_ood_and_risk([0.1, 0.05, -0.05], physical_envelope_ok=True)
        self.assertTrue(ood_flat.is_ood)
        self.assertEqual(ood_flat.action, "REJECT_OOD")
        self.assertIn("FREE_ENERGY_OOD", ood_flat.ood_reasons)

    def test_temperature_scaling_reduces_ece(self) -> None:
        raw_logits_list = [[3.0, 0.2], [2.6, 0.1], [2.4, 0.3], [2.8, 0.0]]
        labels = [1, 0, 1, 0]
        uncalibrated = [max(self.gate.temperature_softmax(lg, temperature=1.0)) for lg in raw_logits_list]
        calibrated = [max(self.gate.temperature_softmax(lg, temperature=3.0)) for lg in raw_logits_list]
        ece_raw = self.gate.compute_ece(uncalibrated, labels)
        ece_cal = self.gate.compute_ece(calibrated, labels)
        self.assertLess(ece_cal, ece_raw)

    def test_guardrail_trips_on_first_article_defect_spike(self) -> None:
        metrics = {
            "control_quote": {
                "sample_count": 120,
                "first_article_defect_rates": [0.012, 0.015],
                "delivery_breach_count": 1,
                "risk_logits": [4.0, -1.0, -2.0],
            },
            "treat_nest_opt": {
                "sample_count": 40,
                "first_article_defect_rates": [0.072, 0.081],
                "delivery_breach_count": 1,
                "risk_logits": [3.8, -1.1, -1.8],
            },
        }
        res = self.gate.evaluate_guardrail(metrics, current_state="ARMED", config_hash="gate-h1")
        self.assertTrue(res.should_trip)
        self.assertEqual(res.next_state, "TRIPPED")
        self.assertEqual(res.fallback_bucket, "control_quote")
        self.assertTrue(res.bucket_snapshots["treat_nest_opt"].defect_breached)

    def test_state_machine_transitions_and_illegal_guards(self) -> None:
        s1 = self.gate.transition_state("ARMED", "BREACH_DETECTED")
        s2 = self.gate.transition_state(s1, "COOLDOWN_ELAPSED")
        s3 = self.gate.transition_state(s2, "PROBE_PASSED")
        self.assertEqual((s1, s2, s3), ("TRIPPED", "HALF_OPEN", "ARMED"))
        with self.assertRaises(BreakerGateError):
            self.gate.transition_state("ROLLED_BACK", "PROBE_PASSED")

    def test_config_hash_cache_invalidation(self) -> None:
        metrics = {
            "control_quote": {
                "sample_count": 50,
                "first_article_defect_rates": [0.01, 0.012],
                "delivery_breach_count": 0,
            }
        }
        r1 = self.gate.evaluate_guardrail(metrics, current_state="ARMED", config_hash="gate-h1")
        r2 = self.gate.evaluate_guardrail(metrics, current_state="ARMED", config_hash="gate-h1")
        self.assertFalse(r1.cache_hit)
        self.assertTrue(r2.cache_hit)
        self.gate.invalidate_cache("gate-h2")
        r3 = self.gate.evaluate_guardrail(metrics, current_state="ARMED", config_hash="gate-h2")
        self.assertFalse(r3.cache_hit)
        self.assertEqual(r3.config_hash, "gate-h2")


if __name__ == "__main__":
    unittest.main()
