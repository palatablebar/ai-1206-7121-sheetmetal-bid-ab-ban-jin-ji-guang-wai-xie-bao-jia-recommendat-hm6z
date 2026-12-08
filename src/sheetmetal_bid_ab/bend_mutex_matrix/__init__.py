"""Mutex domain and orthogonal layer conflict arbitration with config-hash cache."""

from __future__ import annotations

from sheetmetal_bid_ab.bend_mutex_matrix.contracts import (
    ConflictResolutionTrace,
    DomainArbitrationDecision,
    ExperimentRuleSpec,
    MutexDomainSpec,
    MutexMatrixError,
    WindowConflictReport,
)
from sheetmetal_bid_ab.bend_mutex_matrix.service import BendMutexMatrixService

__all__ = [
    "BendMutexMatrixService",
    "ConflictResolutionTrace",
    "DomainArbitrationDecision",
    "ExperimentRuleSpec",
    "MutexDomainSpec",
    "MutexMatrixError",
    "WindowConflictReport",
]
