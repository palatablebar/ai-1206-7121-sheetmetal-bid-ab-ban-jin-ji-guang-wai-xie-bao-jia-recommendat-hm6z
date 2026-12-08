"""SQLite WAL state store with BEGIN IMMEDIATE optimistic locking for experiment registry and audit chain."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any


class WalStoreError(Exception):
    """Base exception for WAL state store failures."""


class StaleVersionError(WalStoreError):
    """Raised when optimistic version check fails inside BEGIN IMMEDIATE."""

    def __init__(self, expected_version: int, actual_version: int, active_hash: str) -> None:
        self.expected_version = expected_version
        self.actual_version = actual_version
        self.active_hash = active_hash
        super().__init__(
            f"Stale version conflict: expected version {expected_version}, active version is {actual_version} "
            f"(hash={active_hash})"
        )


class VersionNotFoundError(WalStoreError):
    """Raised when a requested historical snapshot version does not exist."""


@dataclass(frozen=True)
class ActiveSnapshotRow:
    active_version: int
    config_hash: str
    breaker_state: str
    fallback_bucket: str
    policy: dict[str, Any]
    seed: dict[str, Any]
    updated_at_utc: str
    updated_by: str
    reason: str


@dataclass(frozen=True)
class VersionHistoryRow:
    version: int
    config_hash: str
    breaker_state: str
    fallback_bucket: str
    policy: dict[str, Any]
    seed: dict[str, Any]
    parent_version: int | None
    action: str
    actor: str
    reason: str
    created_at_utc: str


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def compute_canonical_config_hash(
    version: int,
    breaker_state: str,
    fallback_bucket: str,
    policy: dict[str, Any],
    seed: dict[str, Any],
) -> str:
    payload = {
        "version": version,
        "breaker_state": breaker_state,
        "fallback_bucket": fallback_bucket,
        "policy": policy,
        "seed": seed,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class SheetWalDatabase:
    """Thread-safe SQLite WAL persistence with explicit BEGIN IMMEDIATE version guards."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._ensure_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _ensure_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS exp_config_snapshots (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        active_version INTEGER NOT NULL,
                        config_hash TEXT NOT NULL,
                        breaker_state TEXT NOT NULL,
                        fallback_bucket TEXT NOT NULL,
                        policy_json TEXT NOT NULL,
                        seed_json TEXT NOT NULL,
                        updated_at_utc TEXT NOT NULL,
                        updated_by TEXT NOT NULL,
                        reason TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS exp_version_history (
                        version INTEGER PRIMARY KEY,
                        config_hash TEXT NOT NULL,
                        breaker_state TEXT NOT NULL,
                        fallback_bucket TEXT NOT NULL,
                        policy_json TEXT NOT NULL,
                        seed_json TEXT NOT NULL,
                        parent_version INTEGER,
                        action TEXT NOT NULL,
                        actor TEXT NOT NULL,
                        reason TEXT NOT NULL,
                        created_at_utc TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS fab_ledger_entries (
                        seq_no INTEGER PRIMARY KEY,
                        event_id TEXT NOT NULL UNIQUE,
                        event_type TEXT NOT NULL,
                        experiment_id TEXT NOT NULL,
                        config_hash TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        prev_hash TEXT NOT NULL,
                        entry_hash TEXT NOT NULL,
                        created_at_utc TEXT NOT NULL
                    )
                    """
                )
            finally:
                conn.close()

    def init_if_empty(
        self,
        policy: dict[str, Any],
        seed: dict[str, Any],
        fallback_bucket: str = "control_quote",
        actor: str = "bootstrap",
        reason: str = "initial seed policy",
    ) -> ActiveSnapshotRow:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute(
                    "SELECT * FROM exp_config_snapshots WHERE id = 1"
                ).fetchone()
                if existing is not None:
                    conn.execute("ROLLBACK")
                    return self._row_to_active(existing)

                now = utc_now_iso()
                version = 1
                breaker_state = "ARMED"
                config_hash = compute_canonical_config_hash(
                    version=version,
                    breaker_state=breaker_state,
                    fallback_bucket=fallback_bucket,
                    policy=policy,
                    seed=seed,
                )
                policy_json = json.dumps(policy, sort_keys=True, ensure_ascii=False)
                seed_json = json.dumps(seed, sort_keys=True, ensure_ascii=False)
                conn.execute(
                    """
                    INSERT INTO exp_config_snapshots (
                        id, active_version, config_hash, breaker_state, fallback_bucket,
                        policy_json, seed_json, updated_at_utc, updated_by, reason
                    ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        version,
                        config_hash,
                        breaker_state,
                        fallback_bucket,
                        policy_json,
                        seed_json,
                        now,
                        actor,
                        reason,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO exp_version_history (
                        version, config_hash, breaker_state, fallback_bucket,
                        policy_json, seed_json, parent_version, action, actor, reason, created_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, NULL, 'INIT', ?, ?, ?)
                    """,
                    (
                        version,
                        config_hash,
                        breaker_state,
                        fallback_bucket,
                        policy_json,
                        seed_json,
                        actor,
                        reason,
                        now,
                    ),
                )
                conn.execute("COMMIT")
                row = conn.execute("SELECT * FROM exp_config_snapshots WHERE id = 1").fetchone()
                assert row is not None
                return self._row_to_active(row)
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    def get_active_snapshot(self) -> ActiveSnapshotRow:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM exp_config_snapshots WHERE id = 1").fetchone()
                if row is None:
                    raise WalStoreError("Experiment snapshot has not been initialized")
                return self._row_to_active(row)
            finally:
                conn.close()

    def get_version_record(self, version: int) -> VersionHistoryRow:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM exp_version_history WHERE version = ?",
                    (version,),
                ).fetchone()
                if row is None:
                    raise VersionNotFoundError(f"Snapshot version {version} not found")
                return self._row_to_history(row)
            finally:
                conn.close()

    def list_version_history(self, limit: int = 50) -> list[VersionHistoryRow]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM exp_version_history ORDER BY version DESC LIMIT ?",
                    (limit,),
                ).fetchall()
                return [self._row_to_history(r) for r in rows]
            finally:
                conn.close()

    def commit_version_transition(
        self,
        expected_version: int,
        breaker_state: str,
        fallback_bucket: str,
        policy: dict[str, Any],
        seed: dict[str, Any],
        action: str,
        actor: str,
        reason: str,
        expected_config_hash: str | None = None,
    ) -> ActiveSnapshotRow:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                current = conn.execute(
                    "SELECT * FROM exp_config_snapshots WHERE id = 1"
                ).fetchone()
                if current is None:
                    raise WalStoreError("Experiment snapshot has not been initialized")

                actual_version = int(current["active_version"])
                actual_hash = str(current["config_hash"])
                if expected_version != actual_version:
                    conn.execute("ROLLBACK")
                    raise StaleVersionError(expected_version, actual_version, actual_hash)
                if expected_config_hash is not None and expected_config_hash != actual_hash:
                    conn.execute("ROLLBACK")
                    raise StaleVersionError(expected_version, actual_version, actual_hash)

                next_version = actual_version + 1
                next_hash = compute_canonical_config_hash(
                    version=next_version,
                    breaker_state=breaker_state,
                    fallback_bucket=fallback_bucket,
                    policy=policy,
                    seed=seed,
                )
                now = utc_now_iso()
                policy_json = json.dumps(policy, sort_keys=True, ensure_ascii=False)
                seed_json = json.dumps(seed, sort_keys=True, ensure_ascii=False)

                conn.execute(
                    """
                    UPDATE exp_config_snapshots
                    SET active_version = ?,
                        config_hash = ?,
                        breaker_state = ?,
                        fallback_bucket = ?,
                        policy_json = ?,
                        seed_json = ?,
                        updated_at_utc = ?,
                        updated_by = ?,
                        reason = ?
                    WHERE id = 1 AND active_version = ?
                    """,
                    (
                        next_version,
                        next_hash,
                        breaker_state,
                        fallback_bucket,
                        policy_json,
                        seed_json,
                        now,
                        actor,
                        reason,
                        expected_version,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO exp_version_history (
                        version, config_hash, breaker_state, fallback_bucket,
                        policy_json, seed_json, parent_version, action, actor, reason, created_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        next_version,
                        next_hash,
                        breaker_state,
                        fallback_bucket,
                        policy_json,
                        seed_json,
                        actual_version,
                        action,
                        actor,
                        reason,
                        now,
                    ),
                )
                conn.execute("COMMIT")
                updated = conn.execute("SELECT * FROM exp_config_snapshots WHERE id = 1").fetchone()
                assert updated is not None
                return self._row_to_active(updated)
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    def append_ledger_row(
        self,
        event_id: str,
        event_type: str,
        experiment_id: str,
        config_hash: str,
        payload_json: str,
        created_at_utc: str,
        genesis_hash: str,
    ) -> dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute(
                    "SELECT * FROM fab_ledger_entries WHERE event_id = ?",
                    (event_id,),
                ).fetchone()
                if existing is not None:
                    conn.execute("ROLLBACK")
                    return dict(existing)

                tail = conn.execute(
                    "SELECT seq_no, entry_hash FROM fab_ledger_entries ORDER BY seq_no DESC LIMIT 1"
                ).fetchone()
                if tail is None:
                    seq_no = 1
                    prev_hash = genesis_hash
                else:
                    seq_no = int(tail["seq_no"]) + 1
                    prev_hash = str(tail["entry_hash"])

                material = (
                    f"{seq_no}|{event_id}|{event_type}|{experiment_id}|{config_hash}|"
                    f"{payload_json}|{prev_hash}|{created_at_utc}"
                )
                entry_hash = hashlib.sha256(material.encode("utf-8")).hexdigest()
                conn.execute(
                    """
                    INSERT INTO fab_ledger_entries (
                        seq_no, event_id, event_type, experiment_id, config_hash,
                        payload_json, prev_hash, entry_hash, created_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        seq_no,
                        event_id,
                        event_type,
                        experiment_id,
                        config_hash,
                        payload_json,
                        prev_hash,
                        entry_hash,
                        created_at_utc,
                    ),
                )
                conn.execute("COMMIT")
                return {
                    "seq_no": seq_no,
                    "event_id": event_id,
                    "event_type": event_type,
                    "experiment_id": experiment_id,
                    "config_hash": config_hash,
                    "payload_json": payload_json,
                    "prev_hash": prev_hash,
                    "entry_hash": entry_hash,
                    "created_at_utc": created_at_utc,
                }
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    def fetch_ledger_rows(self, limit: int = 1000) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM fab_ledger_entries ORDER BY seq_no ASC LIMIT ?",
                    (limit,),
                ).fetchall()
                return [dict(r) for r in rows]
            finally:
                conn.close()

    @staticmethod
    def _row_to_active(row: sqlite3.Row) -> ActiveSnapshotRow:
        return ActiveSnapshotRow(
            active_version=int(row["active_version"]),
            config_hash=str(row["config_hash"]),
            breaker_state=str(row["breaker_state"]),
            fallback_bucket=str(row["fallback_bucket"]),
            policy=json.loads(row["policy_json"]),
            seed=json.loads(row["seed_json"]),
            updated_at_utc=str(row["updated_at_utc"]),
            updated_by=str(row["updated_by"]),
            reason=str(row["reason"]),
        )

    @staticmethod
    def _row_to_history(row: sqlite3.Row) -> VersionHistoryRow:
        return VersionHistoryRow(
            version=int(row["version"]),
            config_hash=str(row["config_hash"]),
            breaker_state=str(row["breaker_state"]),
            fallback_bucket=str(row["fallback_bucket"]),
            policy=json.loads(row["policy_json"]),
            seed=json.loads(row["seed_json"]),
            parent_version=None if row["parent_version"] is None else int(row["parent_version"]),
            action=str(row["action"]),
            actor=str(row["actor"]),
            reason=str(row["reason"]),
            created_at_utc=str(row["created_at_utc"]),
        )
