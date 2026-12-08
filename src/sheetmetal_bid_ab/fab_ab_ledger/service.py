"""SHA-256 hash-chained audit ledger, config-bound view cache, and atomic JSON export."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
from typing import Any

from sheetmetal_bid_ab.fab_ab_ledger.contracts import (
    GENESIS_LEDGER_HASH,
    ChainVerificationReport,
    LedgerChainError,
    LedgerExportSummary,
    LedgerRecord,
)
from sheetmetal_bid_ab.sheet_wal_db import SheetWalDatabase


class FabAbLedgerService:
    """Records experiment decisions into a SHA-256 hash chain with atomic export."""

    def __init__(
        self,
        db: SheetWalDatabase | None = None,
        config_hash: str = "bootstrap-hash",
    ) -> None:
        self._db = db
        self._active_config_hash = config_hash
        self._memory_rows: list[dict[str, Any]] = []
        self._view_cache: dict[tuple[str, str], dict[str, Any]] = {}

    @property
    def active_config_hash(self) -> str:
        return self._active_config_hash

    @property
    def cache_size(self) -> int:
        return len(self._view_cache)

    def invalidate_cache(self, new_config_hash: str) -> int:
        cleared = len(self._view_cache)
        self._view_cache.clear()
        self._active_config_hash = new_config_hash
        return cleared

    @staticmethod
    def _now_utc() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    @staticmethod
    def compute_entry_hash(
        seq_no: int,
        event_id: str,
        event_type: str,
        experiment_id: str,
        config_hash: str,
        payload_json: str,
        prev_hash: str,
        created_at_utc: str,
    ) -> str:
        material = (
            f"{seq_no}|{event_id}|{event_type}|{experiment_id}|{config_hash}|"
            f"{payload_json}|{prev_hash}|{created_at_utc}"
        )
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    def record_event(
        self,
        event_id: str,
        event_type: str,
        experiment_id: str,
        payload: dict[str, Any],
        config_hash: str | None = None,
        created_at_utc: str | None = None,
    ) -> LedgerRecord:
        if not event_id or not event_type:
            raise LedgerChainError("INVALID_EVENT", "event_id and event_type must be non-empty")
        eff_hash = config_hash or self._active_config_hash
        if eff_hash != self._active_config_hash:
            self.invalidate_cache(eff_hash)

        payload_json = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        ts = created_at_utc or self._now_utc()

        if self._db is not None:
            row = self._db.append_ledger_row(
                event_id=event_id,
                event_type=event_type,
                experiment_id=experiment_id,
                config_hash=eff_hash,
                payload_json=payload_json,
                created_at_utc=ts,
                genesis_hash=GENESIS_LEDGER_HASH,
            )
        else:
            existing = next((r for r in self._memory_rows if r["event_id"] == event_id), None)
            if existing is not None:
                row = existing
            else:
                seq_no = len(self._memory_rows) + 1
                prev_hash = self._memory_rows[-1]["entry_hash"] if self._memory_rows else GENESIS_LEDGER_HASH
                entry_hash = self.compute_entry_hash(
                    seq_no=seq_no,
                    event_id=event_id,
                    event_type=event_type,
                    experiment_id=experiment_id,
                    config_hash=eff_hash,
                    payload_json=payload_json,
                    prev_hash=prev_hash,
                    created_at_utc=ts,
                )
                row = {
                    "seq_no": seq_no,
                    "event_id": event_id,
                    "event_type": event_type,
                    "experiment_id": experiment_id,
                    "config_hash": eff_hash,
                    "payload_json": payload_json,
                    "prev_hash": prev_hash,
                    "entry_hash": entry_hash,
                    "created_at_utc": ts,
                }
                self._memory_rows.append(row)

        self._view_cache.clear()
        return LedgerRecord(
            seq_no=int(row["seq_no"]),
            event_id=str(row["event_id"]),
            event_type=str(row["event_type"]),
            experiment_id=str(row["experiment_id"]),
            config_hash=str(row["config_hash"]),
            payload=json.loads(row["payload_json"]),
            prev_hash=str(row["prev_hash"]),
            entry_hash=str(row["entry_hash"]),
            created_at_utc=str(row["created_at_utc"]),
        )

    def _raw_rows(self, limit: int = 1000) -> list[dict[str, Any]]:
        if self._db is not None:
            return self._db.fetch_ledger_rows(limit=limit)
        return list(self._memory_rows[:limit])

    def list_records(self, limit: int = 1000) -> list[LedgerRecord]:
        return [
            LedgerRecord(
                seq_no=int(r["seq_no"]),
                event_id=str(r["event_id"]),
                event_type=str(r["event_type"]),
                experiment_id=str(r["experiment_id"]),
                config_hash=str(r["config_hash"]),
                payload=json.loads(r["payload_json"]),
                prev_hash=str(r["prev_hash"]),
                entry_hash=str(r["entry_hash"]),
                created_at_utc=str(r["created_at_utc"]),
            )
            for r in self._raw_rows(limit=limit)
        ]

    def verify_chain(self, rows: list[dict[str, Any]] | None = None) -> ChainVerificationReport:
        source = self._raw_rows(limit=10000) if rows is None else rows
        expected_prev = GENESIS_LEDGER_HASH
        expected_seq = 1
        head_hash = GENESIS_LEDGER_HASH

        for r in source:
            seq_no = int(r["seq_no"])
            if seq_no != expected_seq:
                return ChainVerificationReport(
                    valid=False,
                    total_entries=len(source),
                    head_hash=head_hash,
                    active_config_hash=self._active_config_hash,
                    broken_seq_no=seq_no,
                    reason=f"Sequence gap: expected {expected_seq}, got {seq_no}",
                )
            if str(r["prev_hash"]) != expected_prev:
                return ChainVerificationReport(
                    valid=False,
                    total_entries=len(source),
                    head_hash=head_hash,
                    active_config_hash=self._active_config_hash,
                    broken_seq_no=seq_no,
                    reason=f"prev_hash mismatch at seq_no={seq_no}",
                )
            recomputed = self.compute_entry_hash(
                seq_no=seq_no,
                event_id=str(r["event_id"]),
                event_type=str(r["event_type"]),
                experiment_id=str(r["experiment_id"]),
                config_hash=str(r["config_hash"]),
                payload_json=str(r["payload_json"]),
                prev_hash=str(r["prev_hash"]),
                created_at_utc=str(r["created_at_utc"]),
            )
            if recomputed != str(r["entry_hash"]):
                return ChainVerificationReport(
                    valid=False,
                    total_entries=len(source),
                    head_hash=head_hash,
                    active_config_hash=self._active_config_hash,
                    broken_seq_no=seq_no,
                    reason=f"entry_hash tamper detected at seq_no={seq_no}",
                )
            expected_prev = recomputed
            head_hash = recomputed
            expected_seq += 1

        return ChainVerificationReport(
            valid=True,
            total_entries=len(source),
            head_hash=head_hash,
            active_config_hash=self._active_config_hash,
            broken_seq_no=None,
            reason="OK",
        )

    def get_chain_view(self, config_hash: str | None = None, limit: int = 500) -> dict[str, Any]:
        eff_hash = config_hash or self._active_config_hash
        if eff_hash != self._active_config_hash:
            self.invalidate_cache(eff_hash)

        records = self.list_records(limit=limit)
        head_hash = records[-1].entry_hash if records else GENESIS_LEDGER_HASH
        cache_key = (self._active_config_hash, f"{head_hash}:{len(records)}")
        cached = self._view_cache.get(cache_key)
        if cached is not None:
            copied = dict(cached)
            copied["cache_hit"] = True
            return copied

        verification = self.verify_chain()
        view = {
            "active_config_hash": self._active_config_hash,
            "head_hash": verification.head_hash,
            "total_entries": verification.total_entries,
            "chain_valid": verification.valid,
            "verification": verification.to_dict(),
            "entries": [rec.to_dict() for rec in records],
            "cache_hit": False,
        }
        self._view_cache[cache_key] = view
        return dict(view)

    def export_atomic_json(self, export_path: str | Path) -> LedgerExportSummary:
        target = Path(export_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        verification = self.verify_chain()
        if not verification.valid:
            raise LedgerChainError("CHAIN_CORRUPTED", f"Refusing atomic export: {verification.reason}")

        records = self.list_records(limit=10000)
        document = {
            "schema_version": "1.0",
            "genesis_hash": GENESIS_LEDGER_HASH,
            "active_config_hash": self._active_config_hash,
            "head_hash": verification.head_hash,
            "total_entries": len(records),
            "chain_valid": verification.valid,
            "entries": [rec.to_dict() for rec in records],
        }
        encoded = (json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")

        fd, tmp_name = tempfile.mkstemp(prefix=".ledger_tmp_", suffix=".json", dir=str(target.parent))
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

        return LedgerExportSummary(
            export_path=str(target),
            entry_count=len(records),
            head_hash=verification.head_hash,
            config_hash=self._active_config_hash,
            bytes_written=len(encoded),
        )
