"""Contracts for tamper-evident SHA-256 hash-chained audit ledger and atomic exports."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from typing import Any


GENESIS_LEDGER_HASH = hashlib.sha256(b"SHEETMETAL_BID_AB_LEDGER_GENESIS_V1").hexdigest()


class LedgerChainError(ValueError):
    """Raised when hash chain verification fails or export target is invalid."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class LedgerRecord:
    """Single immutable entry in the SHA-256 audit hash chain."""

    seq_no: int
    event_id: str
    event_type: str
    experiment_id: str
    config_hash: str
    payload: dict[str, Any]
    prev_hash: str
    entry_hash: str
    created_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq_no": self.seq_no,
            "event_id": self.event_id,
            "event_type": self.event_type,
            "experiment_id": self.experiment_id,
            "config_hash": self.config_hash,
            "payload": dict(self.payload),
            "prev_hash": self.prev_hash,
            "entry_hash": self.entry_hash,
            "created_at_utc": self.created_at_utc,
        }


@dataclass(frozen=True)
class ChainVerificationReport:
    """Integrity report across all entries in the audit ledger."""

    valid: bool
    total_entries: int
    head_hash: str
    active_config_hash: str
    broken_seq_no: int | None = None
    reason: str = "OK"

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "total_entries": self.total_entries,
            "head_hash": self.head_hash,
            "active_config_hash": self.active_config_hash,
            "broken_seq_no": self.broken_seq_no,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class LedgerExportSummary:
    """Metadata returned after atomic fsync + os.replace ledger export."""

    export_path: str
    entry_count: int
    head_hash: str
    config_hash: str
    bytes_written: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "export_path": self.export_path,
            "entry_count": self.entry_count,
            "head_hash": self.head_hash,
            "config_hash": self.config_hash,
            "bytes_written": self.bytes_written,
        }
