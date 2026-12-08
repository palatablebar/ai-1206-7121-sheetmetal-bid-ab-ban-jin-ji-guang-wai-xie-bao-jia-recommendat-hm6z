"""Contracts for experiment registry snapshots, optimistic lock mutations, and cache invalidation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class RegistryError(ValueError):
    """Raised when experiment config publication, trip, or rollback fails validation or locking."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class InvalidationBroadcastReport:
    """Confirmation that downstream module caches received the updated config hash."""

    new_config_hash: str
    mutex_matrix_cleared: int
    breaker_gate_cleared: int
    ledger_view_cleared: int
    downstream_hashes: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "new_config_hash": self.new_config_hash,
            "mutex_matrix_cleared": self.mutex_matrix_cleared,
            "breaker_gate_cleared": self.breaker_gate_cleared,
            "ledger_view_cleared": self.ledger_view_cleared,
            "downstream_hashes": dict(self.downstream_hashes),
        }


@dataclass(frozen=True)
class RegistryStateSnapshot:
    """Current active experiment registry state."""

    active_version: int
    config_hash: str
    breaker_state: str
    fallback_bucket: str
    policy: dict[str, Any]
    seed: dict[str, Any]
    updated_at_utc: str
    updated_by: str
    reason: str
    downstream_hashes: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_version": self.active_version,
            "config_hash": self.config_hash,
            "breaker_state": self.breaker_state,
            "fallback_bucket": self.fallback_bucket,
            "policy": dict(self.policy),
            "seed": dict(self.seed),
            "updated_at_utc": self.updated_at_utc,
            "updated_by": self.updated_by,
            "reason": self.reason,
            "downstream_hashes": dict(self.downstream_hashes),
        }


@dataclass(frozen=True)
class RegistryMutationResult:
    """Outcome of a publish, trip, or rollback transaction."""

    action: str
    previous_version: int
    snapshot: RegistryStateSnapshot
    invalidation: InvalidationBroadcastReport

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "previous_version": self.previous_version,
            "snapshot": self.snapshot.to_dict(),
            "invalidation": self.invalidation.to_dict(),
        }
