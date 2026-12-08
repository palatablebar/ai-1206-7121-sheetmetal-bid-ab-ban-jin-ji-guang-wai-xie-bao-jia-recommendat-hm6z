"""Experiment config registry service enforcing WAL optimistic locks and downstream invalidation."""

from __future__ import annotations

from copy import deepcopy
from typing import Any
import uuid

from sheetmetal_bid_ab.bend_mutex_matrix.service import BendMutexMatrixService
from sheetmetal_bid_ab.fab_ab_ledger.service import FabAbLedgerService
from sheetmetal_bid_ab.sheet_exp_registry.contracts import (
    InvalidationBroadcastReport,
    RegistryError,
    RegistryMutationResult,
    RegistryStateSnapshot,
)
from sheetmetal_bid_ab.sheet_wal_db import (
    ActiveSnapshotRow,
    SheetWalDatabase,
    StaleVersionError,
    VersionNotFoundError,
)
from sheetmetal_bid_ab.tolerance_breaker_gate.service import ToleranceBreakerGateService


class SheetExpRegistryService:
    """Coordinates versioned experiment configuration, breaker state, and cache invalidation."""

    def __init__(
        self,
        db: SheetWalDatabase,
        mutex_matrix: BendMutexMatrixService | None = None,
        breaker_gate: ToleranceBreakerGateService | None = None,
        ledger: FabAbLedgerService | None = None,
    ) -> None:
        self.db = db
        self.mutex_matrix = mutex_matrix or BendMutexMatrixService()
        self.breaker_gate = breaker_gate or ToleranceBreakerGateService()
        self.ledger = ledger or FabAbLedgerService(db=db)

    def _validate_policy_and_seed(self, policy: dict[str, Any], seed: dict[str, Any]) -> str:
        if not isinstance(policy, dict) or not isinstance(seed, dict):
            raise RegistryError("INVALID_CONFIG_PAYLOAD", "policy and seed must be JSON objects")
        routing = policy.get("routing")
        guardrail = policy.get("guardrail")
        if not isinstance(routing, dict) or not isinstance(guardrail, dict):
            raise RegistryError("MISSING_POLICY_SECTIONS", "policy must include 'routing' and 'guardrail'")
        fallback_bucket = str(routing.get("default_fallback_bucket", "")).strip()
        if not fallback_bucket:
            raise RegistryError("MISSING_FALLBACK_BUCKET", "routing.default_fallback_bucket must be non-empty")

        max_def = float(guardrail.get("max_first_article_defect_rate", 0.0))
        max_breach = float(guardrail.get("max_delivery_breach_rate", 0.0))
        temp = float(guardrail.get("temperature", 0.0))
        if max_def <= 0.0 or max_breach <= 0.0 or temp <= 0.0:
            raise RegistryError("INVALID_GUARDRAIL_THRESHOLDS", "Guardrail thresholds and temperature must be > 0")

        # Validate seed domain windows and bucket weights via BendMutexMatrixService
        domains = self.mutex_matrix.load_domains_from_seed(seed)
        for dom in domains:
            for rule in dom.rules:
                self.mutex_matrix.validate_half_open_window(rule.start_utc, rule.end_utc)
                self.mutex_matrix.allocate_bps_largest_remainder(rule.weights, total_bps=dom.total_bps)
        return fallback_bucket

    def _broadcast_invalidation(self, row: ActiveSnapshotRow) -> InvalidationBroadcastReport:
        guardrail = row.policy.get("guardrail", {})
        mutex_cleared = self.mutex_matrix.invalidate_cache(
            new_config_hash=row.config_hash,
            fallback_bucket=row.fallback_bucket,
        )
        breaker_cleared = self.breaker_gate.invalidate_cache(
            new_config_hash=row.config_hash,
            max_first_article_defect_rate=float(guardrail.get("max_first_article_defect_rate", 0.035)),
            max_delivery_breach_rate=float(guardrail.get("max_delivery_breach_rate", 0.05)),
            temperature=float(guardrail.get("temperature", 1.5)),
            free_energy_ood_threshold=float(guardrail.get("free_energy_ood_threshold", -2.2)),
            fallback_bucket=row.fallback_bucket,
        )
        ledger_cleared = self.ledger.invalidate_cache(new_config_hash=row.config_hash)
        return InvalidationBroadcastReport(
            new_config_hash=row.config_hash,
            mutex_matrix_cleared=mutex_cleared,
            breaker_gate_cleared=breaker_cleared,
            ledger_view_cleared=ledger_cleared,
            downstream_hashes=self._downstream_hashes(),
        )

    def _downstream_hashes(self) -> dict[str, str]:
        return {
            "bend_mutex_matrix": self.mutex_matrix.active_config_hash,
            "tolerance_breaker_gate": self.breaker_gate.active_config_hash,
            "fab_ab_ledger": self.ledger.active_config_hash,
        }

    def _to_snapshot(self, row: ActiveSnapshotRow) -> RegistryStateSnapshot:
        return RegistryStateSnapshot(
            active_version=row.active_version,
            config_hash=row.config_hash,
            breaker_state=row.breaker_state,
            fallback_bucket=row.fallback_bucket,
            policy=row.policy,
            seed=row.seed,
            updated_at_utc=row.updated_at_utc,
            updated_by=row.updated_by,
            reason=row.reason,
            downstream_hashes=self._downstream_hashes(),
        )

    def bootstrap(
        self,
        policy: dict[str, Any],
        seed: dict[str, Any],
        actor: str = "bootstrap",
        reason: str = "initial seed configuration",
    ) -> RegistryStateSnapshot:
        fallback_bucket = self._validate_policy_and_seed(policy, seed)
        row = self.db.init_if_empty(
            policy=policy,
            seed=seed,
            fallback_bucket=fallback_bucket,
            actor=actor,
            reason=reason,
        )
        self._broadcast_invalidation(row)
        return self._to_snapshot(row)

    def get_state(self) -> RegistryStateSnapshot:
        row = self.db.get_active_snapshot()
        return self._to_snapshot(row)

    def list_history(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.db.list_version_history(limit=limit)
        return [
            {
                "version": r.version,
                "config_hash": r.config_hash,
                "breaker_state": r.breaker_state,
                "fallback_bucket": r.fallback_bucket,
                "parent_version": r.parent_version,
                "action": r.action,
                "actor": r.actor,
                "reason": r.reason,
                "created_at_utc": r.created_at_utc,
            }
            for r in rows
        ]

    def publish(
        self,
        expected_version: int,
        policy: dict[str, Any],
        seed: dict[str, Any],
        actor: str = "operator",
        reason: str = "publish updated experiment configuration",
        expected_config_hash: str | None = None,
        breaker_state: str = "ARMED",
    ) -> RegistryMutationResult:
        if isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version < 1:
            raise RegistryError("INVALID_VERSION", "expected_version must be integer >= 1")
        fallback_bucket = self._validate_policy_and_seed(policy, seed)

        try:
            updated = self.db.commit_version_transition(
                expected_version=expected_version,
                breaker_state=breaker_state,
                fallback_bucket=fallback_bucket,
                policy=policy,
                seed=seed,
                action="PUBLISH",
                actor=actor,
                reason=reason,
                expected_config_hash=expected_config_hash,
            )
        except StaleVersionError as exc:
            raise RegistryError("STALE_VERSION_CONFLICT", str(exc)) from exc

        invalidation = self._broadcast_invalidation(updated)
        self.ledger.record_event(
            event_id=f"pub-v{updated.active_version}-{uuid.uuid4().hex[:8]}",
            event_type="CONFIG_PUBLISHED",
            experiment_id=str(updated.policy.get("policy_id", "sheetmetal-ab")),
            payload={
                "previous_version": expected_version,
                "active_version": updated.active_version,
                "breaker_state": updated.breaker_state,
                "actor": actor,
                "reason": reason,
            },
            config_hash=updated.config_hash,
        )
        return RegistryMutationResult(
            action="PUBLISH",
            previous_version=expected_version,
            snapshot=self._to_snapshot(updated),
            invalidation=invalidation,
        )

    def trip_breaker(
        self,
        expected_version: int,
        actor: str = "breaker_gate",
        reason: str = "first-article out-of-tolerance threshold breached",
        target_state: str = "TRIPPED",
        expected_config_hash: str | None = None,
    ) -> RegistryMutationResult:
        if target_state not in {"TRIPPED", "HALF_OPEN", "ARMED"}:
            raise RegistryError("INVALID_BREAKER_STATE", f"Unsupported breaker target state: {target_state!r}")
        current = self.db.get_active_snapshot()
        try:
            updated = self.db.commit_version_transition(
                expected_version=expected_version,
                breaker_state=target_state,
                fallback_bucket=current.fallback_bucket,
                policy=deepcopy(current.policy),
                seed=deepcopy(current.seed),
                action="TRIP" if target_state == "TRIPPED" else "RECOVER",
                actor=actor,
                reason=reason,
                expected_config_hash=expected_config_hash,
            )
        except StaleVersionError as exc:
            raise RegistryError("STALE_VERSION_CONFLICT", str(exc)) from exc

        invalidation = self._broadcast_invalidation(updated)
        self.ledger.record_event(
            event_id=f"trip-v{updated.active_version}-{uuid.uuid4().hex[:8]}",
            event_type="BREAKER_STATE_CHANGED",
            experiment_id=str(updated.policy.get("policy_id", "sheetmetal-ab")),
            payload={
                "previous_version": expected_version,
                "active_version": updated.active_version,
                "previous_state": current.breaker_state,
                "next_state": updated.breaker_state,
                "actor": actor,
                "reason": reason,
            },
            config_hash=updated.config_hash,
        )
        return RegistryMutationResult(
            action="TRIP",
            previous_version=expected_version,
            snapshot=self._to_snapshot(updated),
            invalidation=invalidation,
        )

    def rollback(
        self,
        expected_version: int,
        target_version: int | None = None,
        actor: str = "operator",
        reason: str = "rollback to prior verified snapshot",
        restore_breaker_state: str = "ROLLED_BACK",
        expected_config_hash: str | None = None,
    ) -> RegistryMutationResult:
        current = self.db.get_active_snapshot()
        resolved_target = target_version if target_version is not None else max(1, current.active_version - 1)
        if resolved_target < 1:
            raise RegistryError("INVALID_TARGET_VERSION", "target_version must be >= 1")
        try:
            hist = self.db.get_version_record(resolved_target)
        except VersionNotFoundError as exc:
            raise RegistryError("TARGET_VERSION_NOT_FOUND", str(exc)) from exc

        if restore_breaker_state not in {"ROLLED_BACK", "ARMED"}:
            raise RegistryError("INVALID_BREAKER_STATE", f"Invalid rollback breaker state: {restore_breaker_state!r}")

        try:
            updated = self.db.commit_version_transition(
                expected_version=expected_version,
                breaker_state=restore_breaker_state,
                fallback_bucket=hist.fallback_bucket,
                policy=deepcopy(hist.policy),
                seed=deepcopy(hist.seed),
                action="ROLLBACK",
                actor=actor,
                reason=reason,
                expected_config_hash=expected_config_hash,
            )
        except StaleVersionError as exc:
            raise RegistryError("STALE_VERSION_CONFLICT", str(exc)) from exc

        invalidation = self._broadcast_invalidation(updated)
        self.ledger.record_event(
            event_id=f"rb-v{updated.active_version}-{uuid.uuid4().hex[:8]}",
            event_type="CONFIG_ROLLED_BACK",
            experiment_id=str(updated.policy.get("policy_id", "sheetmetal-ab")),
            payload={
                "previous_version": expected_version,
                "restored_from_version": resolved_target,
                "active_version": updated.active_version,
                "breaker_state": updated.breaker_state,
                "actor": actor,
                "reason": reason,
            },
            config_hash=updated.config_hash,
        )
        return RegistryMutationResult(
            action="ROLLBACK",
            previous_version=expected_version,
            snapshot=self._to_snapshot(updated),
            invalidation=invalidation,
        )
