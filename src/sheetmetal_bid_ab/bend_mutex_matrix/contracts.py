"""Contracts for mutex experiment domains, UTC half-open windows, and priority arbitration."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class MutexMatrixError(ValueError):
    """Raised when mutex domain specs, windows, or weights are invalid."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class ExperimentRuleSpec:
    """Single experiment traffic rule inside a mutex domain."""

    rule_id: str
    domain_id: str
    experiment_id: str
    priority: int
    materials: tuple[str, ...]
    min_thickness_mm: float
    max_thickness_mm: float
    max_it_grade: int
    max_lead_days: int
    start_utc: str
    end_utc: str
    weights: dict[str, float]

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "domain_id": self.domain_id,
            "experiment_id": self.experiment_id,
            "priority": self.priority,
            "materials": list(self.materials),
            "min_thickness_mm": self.min_thickness_mm,
            "max_thickness_mm": self.max_thickness_mm,
            "max_it_grade": self.max_it_grade,
            "max_lead_days": self.max_lead_days,
            "start_utc": self.start_utc,
            "end_utc": self.end_utc,
            "weights": dict(self.weights),
        }


@dataclass(frozen=True)
class MutexDomainSpec:
    """Mutex domain or orthogonal layer holding mutually exclusive rules."""

    domain_id: str
    layer_salt: str
    total_bps: int = 10000
    description: str = ""
    rules: tuple[ExperimentRuleSpec, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class WindowConflictReport:
    """Overlap conflict detected between two distinct experiments in the same domain."""

    domain_id: str
    rule_a: str
    experiment_a: str
    rule_b: str
    experiment_b: str
    overlap_start_utc: str
    overlap_end_utc: str
    resolution_winner_rule: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "domain_id": self.domain_id,
            "rule_a": self.rule_a,
            "experiment_a": self.experiment_a,
            "rule_b": self.rule_b,
            "experiment_b": self.experiment_b,
            "overlap_start_utc": self.overlap_start_utc,
            "overlap_end_utc": self.overlap_end_utc,
            "resolution_winner_rule": self.resolution_winner_rule,
        }


@dataclass(frozen=True)
class ConflictResolutionTrace:
    """Audit record of competing rules matched by one RFQ in a mutex domain."""

    matched_rule_ids: tuple[str, ...]
    suppressed_rule_ids: tuple[str, ...]
    winner_rule_id: str
    winner_priority: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "matched_rule_ids": list(self.matched_rule_ids),
            "suppressed_rule_ids": list(self.suppressed_rule_ids),
            "winner_rule_id": self.winner_rule_id,
            "winner_priority": self.winner_priority,
        }


@dataclass(frozen=True)
class DomainArbitrationDecision:
    """Final deterministic bucket allocation in a single mutex domain/layer."""

    rfq_id: str
    domain_id: str
    experiment_id: str
    rule_id: str
    bucket_name: str
    slot_bps: int
    total_bps: int
    allocated_bps_map: dict[str, int]
    config_hash: str
    cache_hit: bool
    conflict_trace: ConflictResolutionTrace

    def to_dict(self) -> dict[str, Any]:
        return {
            "rfq_id": self.rfq_id,
            "domain_id": self.domain_id,
            "experiment_id": self.experiment_id,
            "rule_id": self.rule_id,
            "bucket_name": self.bucket_name,
            "slot_bps": self.slot_bps,
            "total_bps": self.total_bps,
            "allocated_bps_map": dict(self.allocated_bps_map),
            "config_hash": self.config_hash,
            "cache_hit": self.cache_hit,
            "conflict_trace": self.conflict_trace.to_dict(),
        }
