"""Unit tests for fab_ab_ledger module."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from sheetmetal_bid_ab.fab_ab_ledger import (
    GENESIS_LEDGER_HASH,
    FabAbLedgerService,
    LedgerChainError,
)
from sheetmetal_bid_ab.sheet_wal_db import SheetWalDatabase


class TestFabAbLedger(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = SheetWalDatabase(Path(self.tmp.name) / "ledger.sqlite3")
        self.ledger = FabAbLedgerService(db=self.db, config_hash="ledger-h1")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_hash_chain_links_genesis_and_multiple_events(self) -> None:
        r1 = self.ledger.record_event("evt-1", "RFQ_ASSIGNED", "exp_1", {"bucket": "control_quote"})
        r2 = self.ledger.record_event("evt-2", "BREAKER_TRIPPED", "exp_1", {"rate": 0.072})
        self.assertEqual(r1.seq_no, 1)
        self.assertEqual(r1.prev_hash, GENESIS_LEDGER_HASH)
        self.assertEqual(r2.seq_no, 2)
        self.assertEqual(r2.prev_hash, r1.entry_hash)

        report = self.ledger.verify_chain()
        self.assertTrue(report.valid)
        self.assertEqual(report.total_entries, 2)
        self.assertEqual(report.head_hash, r2.entry_hash)

    def test_idempotent_event_id_prevents_duplicate_chain_entries(self) -> None:
        r1 = self.ledger.record_event("evt-dup", "CONFIG_PUBLISHED", "exp_1", {"v": 2})
        r2 = self.ledger.record_event("evt-dup", "CONFIG_PUBLISHED", "exp_1", {"v": 2})
        self.assertEqual(r1.seq_no, r2.seq_no)
        self.assertEqual(r1.entry_hash, r2.entry_hash)
        self.assertEqual(len(self.ledger.list_records()), 1)

    def test_tamper_detection_catches_payload_or_prev_hash_modification(self) -> None:
        self.ledger.record_event("evt-a", "RFQ_ASSIGNED", "exp_1", {"slot": 100})
        self.ledger.record_event("evt-b", "RFQ_ASSIGNED", "exp_1", {"slot": 200})
        raw = self.db.fetch_ledger_rows()
        raw[0]["payload_json"] = '{"slot":999}'
        tamper_report = self.ledger.verify_chain(rows=raw)
        self.assertFalse(tamper_report.valid)
        self.assertEqual(tamper_report.broken_seq_no, 1)

    def test_atomic_json_export_writes_valid_verified_document(self) -> None:
        self.ledger.record_event("evt-exp-1", "RFQ_ASSIGNED", "exp_1", {"bucket": "treat_nest_opt"})
        export_target = Path(self.tmp.name) / "exports" / "fab_ledger.json"
        summary = self.ledger.export_atomic_json(export_target)
        self.assertTrue(export_target.is_file())
        self.assertEqual(summary.entry_count, 1)
        self.assertGreater(summary.bytes_written, 50)
        parsed = json.loads(export_target.read_text(encoding="utf-8"))
        self.assertTrue(parsed["chain_valid"])
        self.assertEqual(parsed["entries"][0]["event_id"], "evt-exp-1")

    def test_config_hash_cache_hit_and_invalidation(self) -> None:
        self.ledger.record_event("evt-c1", "RFQ_ASSIGNED", "exp_1", {"ok": True})
        v1 = self.ledger.get_chain_view(config_hash="ledger-h1")
        v2 = self.ledger.get_chain_view(config_hash="ledger-h1")
        self.assertFalse(v1["cache_hit"])
        self.assertTrue(v2["cache_hit"])
        cleared = self.ledger.invalidate_cache("ledger-h2")
        self.assertEqual(cleared, 1)
        v3 = self.ledger.get_chain_view(config_hash="ledger-h2")
        self.assertFalse(v3["cache_hit"])
        self.assertEqual(v3["active_config_hash"], "ledger-h2")

    def test_in_memory_mode_and_invalid_event_rejected(self) -> None:
        mem_ledger = FabAbLedgerService(db=None, config_hash="mem-h1")
        mem_ledger.record_event("evt-m1", "TEST_EVENT", "exp_mem", {"x": 1})
        self.assertTrue(mem_ledger.verify_chain().valid)
        with self.assertRaises(LedgerChainError):
            mem_ledger.record_event("", "TEST_EVENT", "exp_mem", {})


if __name__ == "__main__":
    unittest.main()
