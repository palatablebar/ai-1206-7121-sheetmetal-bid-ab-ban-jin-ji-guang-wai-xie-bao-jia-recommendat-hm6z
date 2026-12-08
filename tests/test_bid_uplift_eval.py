"""Unit tests for bid_uplift_eval module."""

from __future__ import annotations

import unittest

from sheetmetal_bid_ab.bid_uplift_eval import BidUpliftEvalService, UpliftEvalError


class TestBidUpliftEval(unittest.TestCase):
    def setUp(self) -> None:
        self.evaluator = BidUpliftEvalService(min_bucket_samples=10)

    def test_distinguishes_empty_bucket_from_zero_defect_and_zero_outcome(self) -> None:
        obs = {
            "control_quote": {
                "sample_count": 100,
                "adopted_count": 40,
                "first_article_defect_rates": [0.015, 0.018],
            },
            "treat_empty": {
                "sample_count": 0,
                "adopted_count": 0,
                "first_article_defect_rates": [],
            },
            "treat_zero_defect": {
                "sample_count": 20,
                "adopted_count": 0,
                "first_article_defect_rates": [0.0, 0.0, 0.0],
            },
        }
        report = self.evaluator.evaluate(obs, control_bucket="control_quote")
        empty_b = report.buckets["treat_empty"]
        zero_b = report.buckets["treat_zero_defect"]

        self.assertEqual(empty_b.bucket_status, "EMPTY_BUCKET")
        self.assertEqual(empty_b.defect_status, "EMPTY_BUCKET")
        self.assertIsNone(empty_b.adoption_rate)
        self.assertIsNone(empty_b.first_article_defect_rate)
        self.assertIsNone(empty_b.wilson_ci)

        self.assertEqual(zero_b.bucket_status, "ZERO_OUTCOME_BUCKET")
        self.assertEqual(zero_b.defect_status, "ZERO_DEFECT_BUCKET")
        self.assertEqual(zero_b.adoption_rate, 0.0)
        self.assertEqual(zero_b.first_article_defect_rate, 0.0)
        self.assertIsNotNone(zero_b.wilson_ci)
        self.assertEqual(report.empty_bucket_count, 1)
        self.assertEqual(report.zero_defect_bucket_count, 1)

    def test_uplift_significance_and_defect_adjusted_yield(self) -> None:
        obs = {
            "control_quote": {
                "sample_count": 200,
                "adopted_count": 60,
                "first_article_defect_rates": [0.02],
            },
            "treat_nest_opt": {
                "sample_count": 200,
                "adopted_count": 96,
                "first_article_defect_rates": [0.01],
            },
        }
        report = self.evaluator.evaluate(obs)
        treat = report.buckets["treat_nest_opt"]
        self.assertAlmostEqual(treat.adoption_rate or 0.0, 0.48, places=5)
        self.assertAlmostEqual(treat.absolute_uplift_vs_control or 0.0, 0.18, places=5)
        self.assertAlmostEqual(treat.relative_uplift_vs_control or 0.0, 0.6, places=5)
        self.assertTrue(treat.statistically_significant)
        self.assertLess(treat.p_value_vs_control or 1.0, 0.001)
        self.assertEqual(report.best_treatment_bucket, "treat_nest_opt")

    def test_zero_control_adoption_avoids_relative_uplift_div_zero(self) -> None:
        obs = {
            "control_quote": {"sample_count": 20, "adopted_count": 0, "first_article_defect_rates": [0.01]},
            "treat_a": {"sample_count": 20, "adopted_count": 5, "first_article_defect_rates": [0.01]},
        }
        report = self.evaluator.evaluate(obs)
        self.assertEqual(report.control_status, "ZERO_OUTCOME_BUCKET")
        self.assertAlmostEqual(report.buckets["treat_a"].absolute_uplift_vs_control or 0.0, 0.25, places=5)
        self.assertIsNone(report.buckets["treat_a"].relative_uplift_vs_control)

    def test_empty_control_bucket_handled_gracefully(self) -> None:
        obs = {
            "control_quote": {"sample_count": 0, "adopted_count": 0},
            "treat_a": {"sample_count": 15, "adopted_count": 6},
        }
        report = self.evaluator.evaluate(obs)
        self.assertEqual(report.control_status, "EMPTY_BUCKET")
        self.assertIsNone(report.buckets["treat_a"].absolute_uplift_vs_control)

    def test_wilson_and_newcombe_bounds_stay_within_valid_range(self) -> None:
        w = self.evaluator.wilson_interval(0, 25)
        self.assertEqual(w.lower, 0.0)
        self.assertGreater(w.upper, 0.0)
        self.assertLess(w.upper, 1.0)
        lo, hi = self.evaluator.newcombe_difference_ci(12, 30, 8, 30)
        self.assertLess(lo, hi)

    def test_invalid_counts_raise_uplift_error(self) -> None:
        with self.assertRaises(UpliftEvalError):
            self.evaluator.evaluate({"control_quote": {"sample_count": 10, "adopted_count": 12}})
        with self.assertRaises(UpliftEvalError):
            self.evaluator.evaluate({"other": {"sample_count": 10, "adopted_count": 5}}, control_bucket="control_quote")


if __name__ == "__main__":
    unittest.main()
