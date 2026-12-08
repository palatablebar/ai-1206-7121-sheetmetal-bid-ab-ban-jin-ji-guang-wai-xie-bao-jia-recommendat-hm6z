"""Unit tests for bend_mutex_matrix module."""

from __future__ import annotations

import unittest

from sheetmetal_bid_ab.bend_mutex_matrix import (
    BendMutexMatrixService,
    ExperimentRuleSpec,
    MutexDomainSpec,
    MutexMatrixError,
)
from sheetmetal_bid_ab.laser_req_router import LaserReqRouterService


class TestBendMutexMatrix(unittest.TestCase):
    def setUp(self) -> None:
        self.router = LaserReqRouterService()
        self.matrix = BendMutexMatrixService(config_hash="hash-v1")
        self.sample_req = self.router.parse_request(
            {
                "rfq_id": "RFQ-M-1",
                "buyer_id": "BUYER-M-1",
                "material": "SUS304",
                "thickness_mm": 2.0,
                "it_grade": "IT8",
                "lead_days": 5,
            }
        )

    def test_priority_arbitration_is_order_independent(self) -> None:
        rule_low = ExperimentRuleSpec(
            rule_id="rule_base",
            domain_id="laser_pricing_core",
            experiment_id="exp_base",
            priority=50,
            materials=("SUS304",),
            min_thickness_mm=0.5,
            max_thickness_mm=20.0,
            max_it_grade=12,
            max_lead_days=30,
            start_utc="2026-01-01T00:00:00Z",
            end_utc="2027-01-01T00:00:00Z",
            weights={"control_quote": 0.5, "treat_a": 0.5},
        )
        rule_high = ExperimentRuleSpec(
            rule_id="rule_precision",
            domain_id="laser_pricing_core",
            experiment_id="exp_precision",
            priority=120,
            materials=("SUS304",),
            min_thickness_mm=0.5,
            max_thickness_mm=6.0,
            max_it_grade=9,
            max_lead_days=10,
            start_utc="2026-01-01T00:00:00Z",
            end_utc="2027-01-01T00:00:00Z",
            weights={"control_quote": 0.4, "treat_b": 0.6},
        )
        dom_forward = MutexDomainSpec(domain_id="laser_pricing_core", layer_salt="s1", rules=(rule_low, rule_high))
        dom_reverse = MutexDomainSpec(domain_id="laser_pricing_core", layer_salt="s1", rules=(rule_high, rule_low))

        dec_fwd = self.matrix.arbitrate_domain(self.sample_req, dom_forward, "2026-06-01T12:00:00Z", slot_bps=4500)
        self.matrix.invalidate_cache("hash-v1-check")
        dec_rev = self.matrix.arbitrate_domain(self.sample_req, dom_reverse, "2026-06-01T12:00:00Z", slot_bps=4500)

        self.assertEqual(dec_fwd.rule_id, "rule_precision")
        self.assertEqual(dec_fwd.rule_id, dec_rev.rule_id)
        self.assertEqual(dec_fwd.bucket_name, dec_rev.bucket_name)
        self.assertEqual(dec_fwd.conflict_trace.suppressed_rule_ids, ("rule_base",))

    def test_half_open_utc_window_boundary_and_timezone_normalization(self) -> None:
        self.assertTrue(
            self.matrix.is_in_half_open_window(
                "2026-06-01T00:00:00Z",
                "2026-06-01T00:00:00Z",
                "2026-06-02T00:00:00Z",
            )
        )
        # End boundary is strictly excluded [start, end)
        self.assertFalse(
            self.matrix.is_in_half_open_window(
                "2026-06-02T00:00:00Z",
                "2026-06-01T00:00:00Z",
                "2026-06-02T00:00:00Z",
            )
        )
        # +08:00 timezone normalization to UTC
        self.assertTrue(
            self.matrix.is_in_half_open_window(
                "2026-06-01T08:00:00+08:00",
                "2026-06-01T00:00:00Z",
                "2026-06-01T01:00:00Z",
            )
        )

    def test_adjacent_windows_do_not_conflict_but_overlapping_windows_flag(self) -> None:
        r1 = ExperimentRuleSpec(
            rule_id="r_win_1",
            domain_id="d1",
            experiment_id="exp_1",
            priority=90,
            materials=("SUS304",),
            min_thickness_mm=1.0,
            max_thickness_mm=5.0,
            max_it_grade=10,
            max_lead_days=10,
            start_utc="2026-06-01T00:00:00Z",
            end_utc="2026-06-15T00:00:00Z",
            weights={"control_quote": 0.5, "treat": 0.5},
        )
        r_adjacent = ExperimentRuleSpec(
            rule_id="r_win_2",
            domain_id="d1",
            experiment_id="exp_2",
            priority=100,
            materials=("SUS304",),
            min_thickness_mm=1.0,
            max_thickness_mm=5.0,
            max_it_grade=10,
            max_lead_days=10,
            start_utc="2026-06-15T00:00:00Z",
            end_utc="2026-06-30T00:00:00Z",
            weights={"control_quote": 0.5, "treat": 0.5},
        )
        self.assertEqual(self.matrix.detect_window_conflicts([r1, r_adjacent]), [])

        r_overlap = ExperimentRuleSpec(
            rule_id="r_win_3",
            domain_id="d1",
            experiment_id="exp_3",
            priority=110,
            materials=("SUS304",),
            min_thickness_mm=2.0,
            max_thickness_mm=8.0,
            max_it_grade=10,
            max_lead_days=10,
            start_utc="2026-06-10T00:00:00Z",
            end_utc="2026-06-20T00:00:00Z",
            weights={"control_quote": 0.5, "treat": 0.5},
        )
        conflicts = self.matrix.detect_window_conflicts([r1, r_overlap])
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0].overlap_start_utc, "2026-06-10T00:00:00Z")
        self.assertEqual(conflicts[0].overlap_end_utc, "2026-06-15T00:00:00Z")
        self.assertEqual(conflicts[0].resolution_winner_rule, "r_win_3")

    def test_hamilton_largest_remainder_conserves_exact_10000_bps(self) -> None:
        bps = self.matrix.allocate_bps_largest_remainder(
            {"bucket_a": 1.0 / 3.0, "bucket_b": 1.0 / 3.0, "bucket_c": 1.0 / 3.0},
            total_bps=10000,
        )
        self.assertEqual(sum(bps.values()), 10000)
        self.assertEqual(bps, {"bucket_a": 3334, "bucket_b": 3333, "bucket_c": 3333})

        bps_odd = self.matrix.allocate_bps_largest_remainder(
            {"b1": 0.142857, "b2": 0.285714, "b3": 0.571429},
            total_bps=10000,
        )
        self.assertEqual(sum(bps_odd.values()), 10000)

    def test_config_hash_cache_hit_and_invalidation(self) -> None:
        rule = ExperimentRuleSpec(
            rule_id="r_cache",
            domain_id="d_cache",
            experiment_id="exp_c",
            priority=80,
            materials=("SUS304",),
            min_thickness_mm=1.0,
            max_thickness_mm=10.0,
            max_it_grade=10,
            max_lead_days=10,
            start_utc="2026-01-01T00:00:00Z",
            end_utc="2027-01-01T00:00:00Z",
            weights={"control_quote": 0.5, "treat_nest_opt": 0.5},
        )
        dom = MutexDomainSpec(domain_id="d_cache", layer_salt="sc", rules=(rule,))
        d1 = self.matrix.arbitrate_domain(self.sample_req, dom, "2026-06-01T00:00:00Z", 1200, config_hash="h1")
        d2 = self.matrix.arbitrate_domain(self.sample_req, dom, "2026-06-01T00:00:00Z", 1200, config_hash="h1")
        self.assertFalse(d1.cache_hit)
        self.assertTrue(d2.cache_hit)
        cleared = self.matrix.invalidate_cache("h2")
        self.assertGreaterEqual(cleared, 1)
        d3 = self.matrix.arbitrate_domain(self.sample_req, dom, "2026-06-01T00:00:00Z", 1200, config_hash="h2")
        self.assertFalse(d3.cache_hit)
        self.assertEqual(d3.config_hash, "h2")

    def test_reversed_window_and_negative_weight_rejected(self) -> None:
        with self.assertRaises(MutexMatrixError):
            self.matrix.validate_half_open_window("2026-06-05T00:00:00Z", "2026-06-05T00:00:00Z")
        with self.assertRaises(MutexMatrixError):
            self.matrix.allocate_bps_largest_remainder({"a": -0.2, "b": 1.2})


if __name__ == "__main__":
    unittest.main()
