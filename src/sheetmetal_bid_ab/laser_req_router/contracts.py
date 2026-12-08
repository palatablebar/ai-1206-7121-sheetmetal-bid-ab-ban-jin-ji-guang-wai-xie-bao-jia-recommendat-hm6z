"""Data contracts and validation boundaries for sheetmetal laser-bending RFQs."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


ALLOWED_MATERIALS: tuple[str, ...] = ("SUS304", "AL5052", "Q235")

MATERIAL_ALIASES: dict[str, str] = {
    "SUS304": "SUS304",
    "SS304": "SUS304",
    "304": "SUS304",
    "AL5052": "AL5052",
    "5052": "AL5052",
    "Q235": "Q235",
    "Q235A": "Q235",
    "Q235B": "Q235",
}

DEFAULT_THICKNESS_BOUNDS: tuple[float, float] = (0.5, 25.0)
DEFAULT_IT_BOUNDS: tuple[int, int] = (7, 13)
DEFAULT_LEAD_DAYS_BOUNDS: tuple[int, int] = (1, 60)


class RfqValidationError(ValueError):
    """Raised when an incoming RFQ payload fails schema or physical parsing."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class LaserRfqRequest:
    """Normalized non-standard equipment sheetmetal laser-bending RFQ."""

    rfq_id: str
    buyer_id: str
    material: str
    thickness_mm: float
    it_grade_num: int
    lead_days: int
    bend_count: int = 1
    sheet_area_m2: float = 1.0
    complexity_tier: str = "STANDARD_FABRICATION"
    raw_material: str = ""

    @property
    def it_grade_label(self) -> str:
        return f"IT{self.it_grade_num}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "rfq_id": self.rfq_id,
            "buyer_id": self.buyer_id,
            "material": self.material,
            "thickness_mm": self.thickness_mm,
            "it_grade": self.it_grade_label,
            "it_grade_num": self.it_grade_num,
            "lead_days": self.lead_days,
            "bend_count": self.bend_count,
            "sheet_area_m2": self.sheet_area_m2,
            "complexity_tier": self.complexity_tier,
        }


@dataclass(frozen=True)
class RfqEnvelopeCheck:
    """Result of physical process envelope checks for an RFQ."""

    rfq_id: str
    in_envelope: bool
    reasons: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rfq_id": self.rfq_id,
            "in_envelope": self.in_envelope,
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class RoutingSlotDecision:
    """Deterministic SHA-256 salted slot decision for one RFQ in a layer."""

    rfq_id: str
    buyer_id: str
    layer_id: str
    layer_salt: str
    slot_bps: int
    total_bps: int
    digest_prefix: str
    routing_key: str
    envelope: RfqEnvelopeCheck

    def to_dict(self) -> dict[str, Any]:
        return {
            "rfq_id": self.rfq_id,
            "buyer_id": self.buyer_id,
            "layer_id": self.layer_id,
            "layer_salt": self.layer_salt,
            "slot_bps": self.slot_bps,
            "total_bps": self.total_bps,
            "digest_prefix": self.digest_prefix,
            "routing_key": self.routing_key,
            "envelope": self.envelope.to_dict(),
        }


@dataclass(frozen=True)
class BatchRoutingResult:
    """Batch routing output with invariance metadata."""

    layer_id: str
    total_requests: int
    decisions: tuple[RoutingSlotDecision, ...]
    out_of_envelope_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "total_requests": self.total_requests,
            "out_of_envelope_count": self.out_of_envelope_count,
            "decisions": [d.to_dict() for d in self.decisions],
        }
