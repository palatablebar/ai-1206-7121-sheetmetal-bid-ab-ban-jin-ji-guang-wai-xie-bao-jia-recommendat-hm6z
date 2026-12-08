"""Unit tests for srm_quote_probe module."""

from __future__ import annotations

import math
import unittest

from sheetmetal_bid_ab.srm_quote_probe import (
    SrmProbeError,
    SrmQuoteProbeService,
    WelfordOnlineAccumulator,
)


class TestSrmQuoteProbe(unittest.TestCase):
    def setUp(self) -> None:
        self.probe = SrmQuoteProbeService(alpha=0.001, min_sample_size=30, welford_eps=1e-12)

    def test_balanced_traffic_passes_srm_check(self) -> None:
        res = self.probe.check_srm(
            expected_weights_bps={"control_quote": 5000, "treat_nest_opt": 3000, "treat_speed_tier": 2000},
            observed_counts={"control_quote": 502, "treat_nest_opt": 298, "treat_speed_tier": 200},
        )
        self.assertEqual(res.status, "BALANCED")
        self.assertFalse(res.is_srm_detected)
        self.assertGreater(res.p_value, 0.5)

    def test_skewed_traffic_triggers_srm_alert(self) -> None:
        res = self.probe.check_srm(
            expected_weights_bps={"control_quote": 5000, "treat_nest_opt": 3000, "treat_speed_tier": 2000},
            observed_counts={"control_quote": 180, "treat_nest_opt": 42, "treat_speed_tier": 18},
        )
        self.assertEqual(res.status, "SRM_ALERT")
        self.assertTrue(res.is_srm_detected)
        self.assertLess(res.p_value, 0.001)

    def test_empty_and_small_sample_srm_do_not_crash(self) -> None:
        empty_res = self.probe.check_srm(
            expected_weights_bps={"control_quote": 5000, "treat_nest_opt": 5000},
            observed_counts={"control_quote": 0, "treat_nest_opt": 0},
        )
        self.assertEqual(empty_res.status, "EMPTY_TRAFFIC")
        self.assertFalse(empty_res.is_srm_detected)

        small_res = self.probe.check_srm(
            expected_weights_bps={"control_quote": 5000, "treat_nest_opt": 5000},
            observed_counts={"control_quote": 9, "treat_nest_opt": 1},
        )
        self.assertEqual(small_res.status, "INSUFFICIENT_SAMPLE")
        self.assertFalse(small_res.is_srm_detected)

    def test_welford_large_constant_offset_prevents_negative_variance(self) -> None:
        base_rates = [0.012, 0.015, 0.011, 0.014, 0.013]
        shifted_rates = [100000.0 + x for x in base_rates]

        base_stats = self.probe.summarize_defect_rates(base_rates)
        shifted_stats = self.probe.summarize_defect_rates(shifted_rates)

        self.assertGreater(shifted_stats.population_variance, 0.0)
        self.assertAlmostEqual(base_stats.population_variance, shifted_stats.population_variance, places=10)
        self.assertAlmostEqual(shifted_stats.mean - 100000.0, base_stats.mean, places=8)

    def test_welford_zero_variance_constant_row_safe_division(self) -> None:
        constant_rates = [0.025, 0.025, 0.025, 0.025]
        standardized, stats = self.probe.standardize_defect_rates(constant_rates)
        self.assertEqual(stats.status, "ZERO_VARIANCE_CONSTANT")
        self.assertTrue(stats.zero_variance_guarded)
        self.assertEqual(stats.population_variance, 0.0)
        self.assertGreater(stats.population_std, 0.0)
        self.assertTrue(all(math.isfinite(z) and abs(z) < 1e-9 for z in standardized))

        acc = WelfordOnlineAccumulator(eps=1e-12)
        acc.update_many(constant_rates)
        self.assertEqual(acc.z_score(0.025), 0.0)

    def test_welford_empty_and_invalid_inputs(self) -> None:
        empty_stats = self.probe.summarize_defect_rates([])
        self.assertEqual(empty_stats.status, "EMPTY_OBSERVATIONS")
        self.assertEqual(empty_stats.count, 0)
        with self.assertRaises(SrmProbeError):
            self.probe.summarize_defect_rates([float("nan")])
        with self.assertRaises(SrmProbeError):
            self.probe.check_srm({"only_one": 10000}, {"only_one": 10})


if __name__ == "__main__":
    unittest.main()
