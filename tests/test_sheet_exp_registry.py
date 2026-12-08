"""Unit tests for sheet_exp_registry module."""

from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest

from sheetmetal_bid_ab.bend_mutex_matrix import BendMutexMatrixService
from sheetmetal_bid_ab.fab_ab_ledger import FabAbLedgerService
from sheetmetal_bid_ab.laser_req_router import LaserReqRouterService
from sheetmetal_bid_ab.sheet_exp_registry import RegistryError, SheetExpRegistryService
from sheetmetal_bid_ab.sheet_wal_db import SheetWalDatabase
from sheetmetal_bid_ab.tolerance_breaker_gate import ToleranceBreakerGateService


class TestSheetExpRegistry(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "registry.sqlite3"
        root = Path(__file__).resolve().parents[1]
        self.policy = json.loads((root / "configs" / "sheetmetal_ab_policy.json").read_text(encoding="utf-8"))
        self.seed = json.loads((root / "configs" / "bend_layer_seed.json").read_text(encoding="utf-8"))
        self.db = SheetWalDatabase(self.db_path)
        self.matrix = BendMutexMatrixService()
        self.gate = ToleranceBreakerGateService()
        self.ledger = FabAbLedgerService(db=self.db)
        self.registry = SheetExpRegistryService(
            db=self.db,
            mutex_matrix=self.matrix,
            breaker_gate=self.gate,
            ledger=self.ledger,
        )
        self.init_snap = self.registry.bootstrap(self.policy, self.seed)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_bootstrap_syncs_all_three_downstream_hashes(self) -> None:
        self.assertEqual(self.init_snap.active_version, 1)
        self.assertEqual(self.init_snap.breaker_state, "ARMED")
        self.assertEqual(self.matrix.active_config_hash, self.init_snap.config_hash)
        self.assertEqual(self.gate.active_config_hash, self.init_snap.config_hash)
        self.assertEqual(self.ledger.active_config_hash, self.init_snap.config_hash)

    def test_publish_broadcasts_invalidation_to_three_downstream_caches(self) -> None:
        router = LaserReqRouterService()
        req = router.parse_request(
            {
                "rfq_id": "RFQ-REG-1",
                "buyer_id": "BUYER-REG-1",
                "material": "SUS304",
                "thickness_mm": 2.0,
                "it_grade": "IT8",
                "lead_days": 5,
            }
        )
        domains = self.matrix.load_domains_from_seed(self.seed)
        self.matrix.arbitrate_domain(req, domains[0], "2026-06-01T00:00:00Z", 1500, config_hash=self.init_snap.config_hash)
        self.gate.evaluate_guardrail(
            {"control_quote": {"sample_count": 20, "first_article_defect_rates": [0.01]}},
            current_state="ARMED",
            config_hash=self.init_snap.config_hash,
        )
        self.ledger.get_chain_view(config_hash=self.init_snap.config_hash)

        self.assertGreater(self.matrix.cache_size, 0)
        self.assertGreater(self.gate.cache_size, 0)
        self.assertGreater(self.ledger.cache_size, 0)

        new_policy = deepcopy(self.policy)
        new_policy["guardrail"]["max_first_article_defect_rate"] = 0.025
        res = self.registry.publish(
            expected_version=1,
            policy=new_policy,
            seed=self.seed,
            actor="qa_lead",
            reason="tighten tolerance guardrail",
        )
        self.assertEqual(res.snapshot.active_version, 2)
        self.assertNotEqual(res.snapshot.config_hash, self.init_snap.config_hash)
        self.assertEqual(self.matrix.cache_size, 0)
        self.assertEqual(self.gate.cache_size, 0)
        self.assertEqual(self.ledger.cache_size, 0)
        self.assertEqual(res.invalidation.downstream_hashes["bend_mutex_matrix"], res.snapshot.config_hash)
        self.assertEqual(res.invalidation.downstream_hashes["tolerance_breaker_gate"], res.snapshot.config_hash)
        self.assertEqual(res.invalidation.downstream_hashes["fab_ab_ledger"], res.snapshot.config_hash)

    def test_stale_expected_version_rejected_without_mutating_state(self) -> None:
        new_policy = deepcopy(self.policy)
        new_policy["version"] = 2
        v2 = self.registry.publish(expected_version=1, policy=new_policy, seed=self.seed, reason="advance to v2")
        self.assertEqual(v2.snapshot.active_version, 2)

        stale_policy = deepcopy(self.policy)
        stale_policy["guardrail"]["max_first_article_defect_rate"] = 0.099
        with self.assertRaises(RegistryError) as ctx:
            self.registry.publish(expected_version=1, policy=stale_policy, seed=self.seed, reason="stale overwrite")
        self.assertEqual(ctx.exception.code, "STALE_VERSION_CONFLICT")

        current = self.registry.get_state()
        self.assertEqual(current.active_version, 2)
        self.assertEqual(current.config_hash, v2.snapshot.config_hash)

    def test_stale_expected_config_hash_rejected(self) -> None:
        with self.assertRaises(RegistryError) as ctx:
            self.registry.trip_breaker(
                expected_version=1,
                expected_config_hash="wrong-hash-000",
                reason="stale hash test",
            )
        self.assertEqual(ctx.exception.code, "STALE_VERSION_CONFLICT")
        self.assertEqual(self.registry.get_state().breaker_state, "ARMED")

    def test_trip_and_rollback_restore_prior_policy_and_record_history(self) -> None:
        updated_policy = deepcopy(self.policy)
        updated_policy["guardrail"]["max_first_article_defect_rate"] = 0.045
        self.registry.publish(expected_version=1, policy=updated_policy, seed=self.seed, reason="relax temporarily")
        tripped = self.registry.trip_breaker(expected_version=2, reason="defect burst")
        self.assertEqual(tripped.snapshot.breaker_state, "TRIPPED")

        rolled = self.registry.rollback(expected_version=3, target_version=1, reason="restore baseline")
        self.assertEqual(rolled.snapshot.active_version, 4)
        self.assertEqual(rolled.snapshot.breaker_state, "ROLLED_BACK")
        self.assertEqual(rolled.snapshot.policy["guardrail"]["max_first_article_defect_rate"], 0.035)
        history = self.registry.list_history()
        self.assertEqual(len(history), 4)

    def test_invalid_policy_or_window_blocks_publish(self) -> None:
        bad_seed = deepcopy(self.seed)
        bad_seed["domains"][0]["rules"][0]["start_utc"] = "2027-05-01T00:00:00Z"
        bad_seed["domains"][0]["rules"][0]["end_utc"] = "2026-01-01T00:00:00Z"
        with self.assertRaises(Exception):
            self.registry.publish(expected_version=1, policy=self.policy, seed=bad_seed, reason="bad window")
        self.assertEqual(self.registry.get_state().active_version, 1)


if __name__ == "__main__":
    unittest.main()
