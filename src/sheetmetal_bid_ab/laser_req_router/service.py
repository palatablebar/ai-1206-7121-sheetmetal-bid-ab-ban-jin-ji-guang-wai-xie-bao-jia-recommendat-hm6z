"""Deterministic RFQ parser, physical envelope validator, and SHA-256 salted bucket router."""

from __future__ import annotations

import hashlib
import math
import re
from typing import Any, Sequence

from sheetmetal_bid_ab.laser_req_router.contracts import (
    ALLOWED_MATERIALS,
    DEFAULT_IT_BOUNDS,
    DEFAULT_LEAD_DAYS_BOUNDS,
    DEFAULT_THICKNESS_BOUNDS,
    MATERIAL_ALIASES,
    BatchRoutingResult,
    LaserRfqRequest,
    RfqEnvelopeCheck,
    RfqValidationError,
    RoutingSlotDecision,
)

_IT_GRADE_PATTERN = re.compile(r"^(?:IT)?\s*([0-9]{1,2})$", re.IGNORECASE)


class LaserReqRouterService:
    """Parses sheetmetal RFQs and assigns deterministic salted slots with batch invariance."""

    def __init__(
        self,
        allowed_materials: Sequence[str] = ALLOWED_MATERIALS,
        thickness_bounds: tuple[float, float] = DEFAULT_THICKNESS_BOUNDS,
        it_bounds: tuple[int, int] = DEFAULT_IT_BOUNDS,
        lead_days_bounds: tuple[int, int] = DEFAULT_LEAD_DAYS_BOUNDS,
    ) -> None:
        self.allowed_materials = tuple(m.upper() for m in allowed_materials)
        self.thickness_bounds = thickness_bounds
        self.it_bounds = it_bounds
        self.lead_days_bounds = lead_days_bounds

    @staticmethod
    def normalize_material(raw_value: Any) -> tuple[str, str]:
        if not isinstance(raw_value, str) or not raw_value.strip():
            raise RfqValidationError("INVALID_MATERIAL", "material must be a non-empty string")
        cleaned = raw_value.strip().upper().replace("-", "").replace(" ", "")
        canonical = MATERIAL_ALIASES.get(cleaned, cleaned)
        return canonical, raw_value.strip()

    @staticmethod
    def parse_it_grade(raw_grade: Any) -> int:
        if isinstance(raw_grade, bool):
            raise RfqValidationError("INVALID_IT_GRADE", "it_grade cannot be boolean")
        if isinstance(raw_grade, int):
            grade_num = raw_grade
        elif isinstance(raw_grade, str):
            match = _IT_GRADE_PATTERN.match(raw_grade.strip())
            if not match:
                raise RfqValidationError("INVALID_IT_GRADE", f"Unrecognized IT tolerance grade: {raw_grade!r}")
            grade_num = int(match.group(1))
        else:
            raise RfqValidationError("INVALID_IT_GRADE", f"Unsupported it_grade type: {type(raw_grade).__name__}")
        if grade_num < 1 or grade_num > 18:
            raise RfqValidationError("INVALID_IT_GRADE", f"IT grade {grade_num} outside valid ISO range [1, 18]")
        return grade_num

    @staticmethod
    def parse_positive_float(raw_value: Any, field_name: str) -> float:
        if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
            raise RfqValidationError("INVALID_NUMBER", f"{field_name} must be numeric")
        value = float(raw_value)
        if not math.isfinite(value) or value <= 0.0:
            raise RfqValidationError("NON_POSITIVE_VALUE", f"{field_name} must be finite and > 0")
        return round(value, 6)

    @staticmethod
    def parse_int_ge(raw_value: Any, field_name: str, minimum: int) -> int:
        if isinstance(raw_value, bool) or not isinstance(raw_value, int):
            raise RfqValidationError("INVALID_INTEGER", f"{field_name} must be an integer")
        if raw_value < minimum:
            raise RfqValidationError("OUT_OF_RANGE", f"{field_name} must be >= {minimum}")
        return raw_value

    def classify_complexity(self, thickness_mm: float, it_grade_num: int, bend_count: int) -> str:
        if thickness_mm <= 3.0 and it_grade_num <= 8 and bend_count >= 5:
            return "LIGHT_PRECISION"
        if thickness_mm >= 10.0:
            return "HEAVY_STRUCTURAL"
        return "STANDARD_FABRICATION"

    def parse_request(self, payload: dict[str, Any], allow_unknown_material: bool = False) -> LaserRfqRequest:
        if not isinstance(payload, dict):
            raise RfqValidationError("INVALID_PAYLOAD", "RFQ payload must be a JSON object")

        rfq_id = payload.get("rfq_id")
        buyer_id = payload.get("buyer_id")
        if not isinstance(rfq_id, str) or not rfq_id.strip():
            raise RfqValidationError("MISSING_RFQ_ID", "rfq_id must be a non-empty string")
        if not isinstance(buyer_id, str) or not buyer_id.strip():
            raise RfqValidationError("MISSING_BUYER_ID", "buyer_id must be a non-empty string")

        canonical_mat, raw_mat = self.normalize_material(payload.get("material"))
        if not allow_unknown_material and canonical_mat not in self.allowed_materials:
            raise RfqValidationError(
                "UNSUPPORTED_MATERIAL",
                f"Material {canonical_mat!r} is outside allowed set {self.allowed_materials}",
            )

        thickness_mm = self.parse_positive_float(payload.get("thickness_mm"), "thickness_mm")
        it_grade_num = self.parse_it_grade(payload.get("it_grade"))
        lead_days = self.parse_int_ge(payload.get("lead_days"), "lead_days", 1)
        bend_count = self.parse_int_ge(payload.get("bend_count", 1), "bend_count", 0)
        sheet_area_m2 = self.parse_positive_float(payload.get("sheet_area_m2", 1.0), "sheet_area_m2")

        tier = self.classify_complexity(thickness_mm, it_grade_num, bend_count)
        return LaserRfqRequest(
            rfq_id=rfq_id.strip(),
            buyer_id=buyer_id.strip(),
            material=canonical_mat,
            thickness_mm=thickness_mm,
            it_grade_num=it_grade_num,
            lead_days=lead_days,
            bend_count=bend_count,
            sheet_area_m2=sheet_area_m2,
            complexity_tier=tier,
            raw_material=raw_mat,
        )

    def check_envelope(self, request: LaserRfqRequest) -> RfqEnvelopeCheck:
        reasons: list[str] = []
        if request.material not in self.allowed_materials:
            reasons.append("UNSUPPORTED_MATERIAL")
        min_t, max_t = self.thickness_bounds
        if request.thickness_mm < min_t or request.thickness_mm > max_t:
            reasons.append("THICKNESS_OUT_OF_ENVELOPE")
        min_it, max_it = self.it_bounds
        if request.it_grade_num < min_it or request.it_grade_num > max_it:
            reasons.append("IT_GRADE_OUT_OF_ENVELOPE")
        min_lead, max_lead = self.lead_days_bounds
        if request.lead_days < min_lead or request.lead_days > max_lead:
            reasons.append("LEAD_DAYS_OUT_OF_ENVELOPE")
        return RfqEnvelopeCheck(
            rfq_id=request.rfq_id,
            in_envelope=len(reasons) == 0,
            reasons=tuple(reasons),
        )

    @staticmethod
    def compute_salted_slot(
        entity_key: str,
        layer_salt: str,
        total_bps: int = 10000,
    ) -> tuple[int, str]:
        if total_bps <= 0:
            raise RfqValidationError("INVALID_TOTAL_BPS", "total_bps must be positive")
        if not entity_key or not layer_salt:
            raise RfqValidationError("EMPTY_ROUTING_KEY", "entity_key and layer_salt must be non-empty")
        raw = f"{layer_salt}:{entity_key}".encode("utf-8")
        digest_bytes = hashlib.sha256(raw).digest()
        value = int.from_bytes(digest_bytes[:8], byteorder="big", signed=False)
        return value % total_bps, digest_bytes.hex()[:16]

    def assign_slot(
        self,
        request: LaserRfqRequest,
        layer_id: str,
        layer_salt: str,
        total_bps: int = 10000,
        sticky_by_buyer: bool = True,
    ) -> RoutingSlotDecision:
        routing_key = request.buyer_id if sticky_by_buyer else f"{request.buyer_id}:{request.rfq_id}"
        slot_bps, digest_prefix = self.compute_salted_slot(
            entity_key=routing_key,
            layer_salt=layer_salt,
            total_bps=total_bps,
        )
        envelope = self.check_envelope(request)
        return RoutingSlotDecision(
            rfq_id=request.rfq_id,
            buyer_id=request.buyer_id,
            layer_id=layer_id,
            layer_salt=layer_salt,
            slot_bps=slot_bps,
            total_bps=total_bps,
            digest_prefix=digest_prefix,
            routing_key=routing_key,
            envelope=envelope,
        )

    def assign_batch(
        self,
        requests: Sequence[LaserRfqRequest],
        layer_id: str,
        layer_salt: str,
        total_bps: int = 10000,
        sticky_by_buyer: bool = True,
    ) -> BatchRoutingResult:
        # Strictly stateless per-request slot evaluation guarantees single vs batch invariance.
        decisions = tuple(
            self.assign_slot(
                request=req,
                layer_id=layer_id,
                layer_salt=layer_salt,
                total_bps=total_bps,
                sticky_by_buyer=sticky_by_buyer,
            )
            for req in requests
        )
        out_count = sum(1 for item in decisions if not item.envelope.in_envelope)
        return BatchRoutingResult(
            layer_id=layer_id,
            total_requests=len(decisions),
            decisions=decisions,
            out_of_envelope_count=out_count,
        )

    def verify_batch_invariance(
        self,
        requests: Sequence[LaserRfqRequest],
        layer_id: str,
        layer_salt: str,
        total_bps: int = 10000,
        sticky_by_buyer: bool = True,
    ) -> bool:
        single_decisions = [
            self.assign_slot(req, layer_id=layer_id, layer_salt=layer_salt, total_bps=total_bps, sticky_by_buyer=sticky_by_buyer)
            for req in requests
        ]
        batch_result = self.assign_batch(
            requests=requests,
            layer_id=layer_id,
            layer_salt=layer_salt,
            total_bps=total_bps,
            sticky_by_buyer=sticky_by_buyer,
        )
        return tuple(single_decisions) == batch_result.decisions
