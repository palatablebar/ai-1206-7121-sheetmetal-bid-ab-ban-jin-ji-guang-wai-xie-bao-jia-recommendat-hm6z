"""Unit tests for laser_guard_eval module."""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from sheetmetal_bid_ab.bend_mutex_matrix import BendMutexMatrixService
from sheetmetal_bid_ab.laser_guard_eval import GuardEvalError, LaserGuardEvalService
from sheetmetal_bid_ab.laser_req_router import LaserReqRouterService


class TestLaserGuardEval(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(__file__).resolve().parents[1]
        self.sample_doc = json.loads((root / "sample_data" / "laser_ab_requests.json").read_text(encoding="utf-8"))
        self.dirty_doc = json.loads((root / "sample_data" / "tolerance_guardrail_dirty.json").read_text(encoding="utf-8"))
        self.oos_doc = json.loads((root / "sample_data" / "laser_oos_cases.json").read_text(encoding="utf-8"))
        self.seed = json.loads((root / "configs" / "bend_layer_seed.json").read_text(encoding="utf-8"))

        self.router = LaserReqRouterService()
        self.matrix = BendMutexMatrixService(config_hash="eval-h1")
        self.eval_svc = LaserGuardEvalService(router=self.router, mutex_matrix=self.matrix)

    def test_mutex_isolation_passes_zero_cross_contamination(self) -> None:
        reqs = [self.router.parse_request(r) for r in self.sample_doc["requests"]]
        domains = self.matrix.load_domains_from_seed(self.seed)
        iso = self.eval_svc.evaluate_mutex_isolation(
            requests=reqs,
            domains=domains,
            at_utc=self.sample_doc["request_time_utc"],
            config_hash="eval-h1",
        )
        self.assertTrue(iso.isolation_passed)
        self.assertTrue(iso.single_exposure_per_domain)
        self.assertTrue(iso.batch_invariance_ok)
        self.assertEqual(iso.orthogonal_layer_pair_count, 1)
        self.assertEqual(iso.violations, ())

    def test_ood_cases_achieve_full_recall_and_zero_false_positives(self) -> None:
        ood_rep = self.eval_svc.evaluate_ood_cases(self.oos_doc["cases"])
        self.assertTrue(ood_rep.all_matched)
        self.assertEqual(ood_rep.ood_recall, 1.0)
        self.assertEqual(ood_rep.in_dist_false_positive_rate, 0.0)
        by_id = {c.case_id: c for c in ood_rep.cases}
        self.assertIn("UNSUPPORTED_MATERIAL", by_id["OOS-001"].reasons)
        self.assertIn("THICKNESS_OUT_OF_ENVELOPE", by_id["OOS-002"].reasons)
        self.assertIn("FREE_ENERGY_OOD", by_id["OOS-003"].reasons)

    def test_empty_and_zero_defect_guardrail_distinction_verified(self) -> None:
        ez = self.eval_svc.evaluate_empty_and_zero_guardrails(self.dirty_doc["bucket_metrics"])
        self.assertTrue(ez.distinct_semantics_verified)
        self.assertIn("treat_speed_tier", ez.empty_bucket_names)
        self.assertIn("treat_zero_defect_pilot", ez.zero_defect_bucket_names)
        self.assertIn("treat_zero_defect_pilot", ez.zero_outcome_bucket_names)

    def test_full_offline_eval_passes_end_to_end(self) -> None:
        reqs = [self.router.parse_request(r) for r in self.sample_doc["requests"]]
        domains = self.matrix.load_domains_from_seed(self.seed)
        summary = self.eval_svc.run_full_offline_eval(
            requests=reqs,
            domains=domains,
            at_utc=self.sample_doc["request_time_utc"],
            config_hash="eval-h1",
            oos_cases=self.oos_doc["cases"],
            bucket_observations=self.dirty_doc["bucket_metrics"],
        )
        self.assertTrue(summary.overall_passed)

    def test_empty_inputs_raise_guard_eval_error(self) -> None:
        with self.assertRaises(GuardEvalError):
            self.eval_svc.evaluate_ood_cases([])
        with self.assertRaises(GuardEvalError):
            self.eval_svc.evaluate_mutex_isolation([], [], "2026-06-01T00:00:00Z", "h1")

    def test_ood_case_missing_fields_rejected(self) -> None:
        with self.assertRaises(GuardEvalError):
            self.eval_svc.evaluate_ood_cases([{"case_id": "BAD-1"}])


if __name__ == "__main__":
    unittest.main()
