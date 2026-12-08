"""Unit tests for laser_req_router module."""

from __future__ import annotations

import unittest

from sheetmetal_bid_ab.laser_req_router import (
    LaserReqRouterService,
    RfqValidationError,
)


class TestLaserReqRouter(unittest.TestCase):
    def setUp(self) -> None:
        self.router = LaserReqRouterService()

    def test_material_alias_and_it_grade_normalization(self) -> None:
        req = self.router.parse_request(
            {
                "rfq_id": "RFQ-101",
                "buyer_id": "BUYER-A1",
                "material": "ss-304",
                "thickness_mm": 2.5,
                "it_grade": "it8",
                "lead_days": 5,
                "bend_count": 7,
            }
        )
        self.assertEqual(req.material, "SUS304")
        self.assertEqual(req.it_grade_num, 8)
        self.assertEqual(req.it_grade_label, "IT8")
        self.assertEqual(req.complexity_tier, "LIGHT_PRECISION")

    def test_invalid_thickness_and_material_rejected(self) -> None:
        with self.assertRaises(RfqValidationError) as ctx1:
            self.router.parse_request(
                {
                    "rfq_id": "RFQ-BAD-1",
                    "buyer_id": "BUYER-A1",
                    "material": "SUS304",
                    "thickness_mm": -1.5,
                    "it_grade": "IT8",
                    "lead_days": 5,
                }
            )
        self.assertEqual(ctx1.exception.code, "NON_POSITIVE_VALUE")

        with self.assertRaises(RfqValidationError) as ctx2:
            self.router.parse_request(
                {
                    "rfq_id": "RFQ-BAD-2",
                    "buyer_id": "BUYER-A1",
                    "material": "TI6AL4V",
                    "thickness_mm": 2.0,
                    "it_grade": "IT8",
                    "lead_days": 5,
                }
            )
        self.assertEqual(ctx2.exception.code, "UNSUPPORTED_MATERIAL")

    def test_boolean_and_out_of_range_it_grade_rejected(self) -> None:
        with self.assertRaises(RfqValidationError):
            self.router.parse_request(
                {
                    "rfq_id": "RFQ-BAD-3",
                    "buyer_id": "BUYER-A1",
                    "material": "Q235",
                    "thickness_mm": 5.0,
                    "it_grade": True,
                    "lead_days": 5,
                }
            )
        with self.assertRaises(RfqValidationError):
            self.router.parse_request(
                {
                    "rfq_id": "RFQ-BAD-4",
                    "buyer_id": "BUYER-A1",
                    "material": "Q235",
                    "thickness_mm": 5.0,
                    "it_grade": "IT25",
                    "lead_days": 5,
                }
            )

    def test_deterministic_salted_hash_slot_across_layers(self) -> None:
        req = self.router.parse_request(
            {
                "rfq_id": "RFQ-200",
                "buyer_id": "BUYER-STICKY-9",
                "material": "AL5052",
                "thickness_mm": 3.0,
                "it_grade": 9,
                "lead_days": 6,
            }
        )
        d1 = self.router.assign_slot(req, layer_id="laser_core", layer_salt="salt_alpha_1")
        d2 = self.router.assign_slot(req, layer_id="laser_core", layer_salt="salt_alpha_1")
        d3 = self.router.assign_slot(req, layer_id="surface_layer", layer_salt="salt_beta_2")
        self.assertEqual(d1, d2)
        self.assertTrue(0 <= d1.slot_bps < 10000)
        self.assertNotEqual(d1.digest_prefix, d3.digest_prefix)

    def test_single_request_matches_mixed_batch_invariance(self) -> None:
        raw_items = [
            {"rfq_id": f"RFQ-B-{i}", "buyer_id": f"BUYER-{i}", "material": "SUS304", "thickness_mm": 1.5 + i * 0.5, "it_grade": "IT8", "lead_days": 4 + i}
            for i in range(12)
        ]
        reqs = [self.router.parse_request(item) for item in raw_items]
        self.assertTrue(
            self.router.verify_batch_invariance(
                reqs,
                layer_id="laser_pricing_core",
                layer_salt="laser_core_2026_v3",
                total_bps=10000,
            )
        )
        single_third = self.router.assign_slot(reqs[3], "laser_pricing_core", "laser_core_2026_v3")
        batch_out = self.router.assign_batch(reqs, "laser_pricing_core", "laser_core_2026_v3")
        self.assertEqual(single_third, batch_out.decisions[3])

    def test_physical_envelope_flags_out_of_range_inputs(self) -> None:
        req = self.router.parse_request(
            {
                "rfq_id": "RFQ-ENV-9",
                "buyer_id": "BUYER-ENV-9",
                "material": "TI6AL4V",
                "thickness_mm": 42.0,
                "it_grade": "IT16",
                "lead_days": 95,
            },
            allow_unknown_material=True,
        )
        env = self.router.check_envelope(req)
        self.assertFalse(env.in_envelope)
        self.assertIn("UNSUPPORTED_MATERIAL", env.reasons)
        self.assertIn("THICKNESS_OUT_OF_ENVELOPE", env.reasons)
        self.assertIn("IT_GRADE_OUT_OF_ENVELOPE", env.reasons)
        self.assertIn("LEAD_DAYS_OUT_OF_ENVELOPE", env.reasons)


if __name__ == "__main__":
    unittest.main()
