"""Mutex arbitration, UTC half-open window validation, Hamilton bps allocation, and config-hash caching."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
from typing import Any, Sequence

from sheetmetal_bid_ab.bend_mutex_matrix.contracts import (
    ConflictResolutionTrace,
    DomainArbitrationDecision,
    ExperimentRuleSpec,
    MutexDomainSpec,
    MutexMatrixError,
    WindowConflictReport,
)
from sheetmetal_bid_ab.laser_req_router.contracts import LaserRfqRequest


class BendMutexMatrixService:
    """Arbitrates mutex experiment domains with order-independent priority and config-bound caching."""

    def __init__(self, config_hash: str = "bootstrap-hash", fallback_bucket: str = "control_quote") -> None:
        self._active_config_hash = config_hash
        self._fallback_bucket = fallback_bucket
        self._cache: dict[tuple[str, str, str, str, int], DomainArbitrationDecision] = {}
        self._bps_cache: dict[tuple[str, str], dict[str, int]] = {}

    @property
    def active_config_hash(self) -> str:
        return self._active_config_hash

    @property
    def cache_size(self) -> int:
        return len(self._cache) + len(self._bps_cache)

    def invalidate_cache(self, new_config_hash: str, fallback_bucket: str | None = None) -> int:
        cleared = len(self._cache) + len(self._bps_cache)
        self._cache.clear()
        self._bps_cache.clear()
        self._active_config_hash = new_config_hash
        if fallback_bucket is not None:
            self._fallback_bucket = fallback_bucket
        return cleared

    @staticmethod
    def parse_utc_timestamp(raw_ts: str) -> datetime:
        if not isinstance(raw_ts, str) or not raw_ts.strip():
            raise MutexMatrixError("INVALID_TIMESTAMP", "UTC timestamp must be a non-empty ISO-8601 string")
        normalized = raw_ts.strip()
        if normalized.endswith("Z"):
            normalized = normalized[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(normalized)
        except ValueError as exc:
            raise MutexMatrixError("INVALID_TIMESTAMP", f"Malformed ISO timestamp: {raw_ts!r}") from exc
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    @classmethod
    def validate_half_open_window(cls, start_utc: str, end_utc: str) -> tuple[datetime, datetime]:
        start_dt = cls.parse_utc_timestamp(start_utc)
        end_dt = cls.parse_utc_timestamp(end_utc)
        if start_dt >= end_dt:
            raise MutexMatrixError(
                "EMPTY_OR_REVERSED_WINDOW",
                f"Half-open window [start, end) requires start < end, got {start_utc} >= {end_utc}",
            )
        return start_dt, end_dt

    @classmethod
    def is_in_half_open_window(cls, at_utc: str, start_utc: str, end_utc: str) -> bool:
        at_dt = cls.parse_utc_timestamp(at_utc)
        start_dt, end_dt = cls.validate_half_open_window(start_utc, end_utc)
        return start_dt <= at_dt < end_dt

    @classmethod
    def detect_window_conflicts(cls, rules: Sequence[ExperimentRuleSpec]) -> list[WindowConflictReport]:
        """Detect overlapping UTC half-open windows across distinct experiments in the same mutex domain."""
        parsed: list[tuple[ExperimentRuleSpec, datetime, datetime]] = []
        for rule in rules:
            s_dt, e_dt = cls.validate_half_open_window(rule.start_utc, rule.end_utc)
            parsed.append((rule, s_dt, e_dt))

        # Sort deterministically so conflict reporting does not depend on input order.
        parsed.sort(key=lambda item: (item[0].domain_id, item[0].rule_id))
        conflicts: list[WindowConflictReport] = []
        for idx in range(len(parsed)):
            rule_a, a_start, a_end = parsed[idx]
            for jdx in range(idx + 1, len(parsed)):
                rule_b, b_start, b_end = parsed[jdx]
                if rule_a.domain_id != rule_b.domain_id:
                    continue
                if rule_a.experiment_id == rule_b.experiment_id:
                    continue
                if a_start < b_end and b_start < a_end:
                    # Check if physical ranges also intersect
                    mats_intersect = bool(set(rule_a.materials) & set(rule_b.materials))
                    thick_intersect = (
                        rule_a.min_thickness_mm <= rule_b.max_thickness_mm
                        and rule_b.min_thickness_mm <= rule_a.max_thickness_mm
                    )
                    if not (mats_intersect and thick_intersect):
                        continue
                    ov_start = max(a_start, b_start).strftime("%Y-%m-%dT%H:%M:%SZ")
                    ov_end = min(a_end, b_end).strftime("%Y-%m-%dT%H:%M:%SZ")
                    winner = min(
                        (rule_a, rule_b),
                        key=lambda r: (-r.priority, r.experiment_id, r.rule_id),
                    )
                    conflicts.append(
                        WindowConflictReport(
                            domain_id=rule_a.domain_id,
                            rule_a=rule_a.rule_id,
                            experiment_a=rule_a.experiment_id,
                            rule_b=rule_b.rule_id,
                            experiment_b=rule_b.experiment_id,
                            overlap_start_utc=ov_start,
                            overlap_end_utc=ov_end,
                            resolution_winner_rule=winner.rule_id,
                        )
                    )
        return conflicts

    @staticmethod
    def allocate_bps_largest_remainder(weights: dict[str, float], total_bps: int = 10000) -> dict[str, int]:
        """Convert fractional bucket weights to integer basis points conserving exact total_bps."""
        if total_bps <= 0:
            raise MutexMatrixError("INVALID_TOTAL_BPS", "total_bps must be positive")
        if not weights:
            raise MutexMatrixError("EMPTY_WEIGHTS", "Rule weights mapping cannot be empty")

        decimal_weights: list[tuple[str, Decimal]] = []
        total_w = Decimal("0")
        for bucket in sorted(weights):
            raw_w = weights[bucket]
            if isinstance(raw_w, bool) or not isinstance(raw_w, (int, float, Decimal)):
                raise MutexMatrixError("INVALID_WEIGHT", f"Weight for {bucket!r} must be numeric")
            dw = Decimal(str(raw_w))
            if dw < Decimal("0"):
                raise MutexMatrixError("NEGATIVE_WEIGHT", f"Weight for {bucket!r} cannot be negative")
            decimal_weights.append((bucket, dw))
            total_w += dw

        if total_w <= Decimal("0"):
            raise MutexMatrixError("ZERO_TOTAL_WEIGHT", "Sum of bucket weights must be positive")

        total_dec = Decimal(total_bps)
        floors: dict[str, int] = {}
        remainders: list[tuple[Decimal, str]] = []
        allocated_sum = 0

        for bucket, dw in decimal_weights:
            exact_share = (dw / total_w) * total_dec
            floor_val = int(exact_share.to_integral_value(rounding=ROUND_DOWN))
            rem_val = exact_share - Decimal(floor_val)
            floors[bucket] = floor_val
            remainders.append((rem_val, bucket))
            allocated_sum += floor_val

        deficit = total_bps - allocated_sum
        # Deterministic tie-breaking on bucket name ensures exact order-independence.
        remainders.sort(key=lambda item: (-item[0], item[1]))
        for idx in range(deficit):
            _, bucket = remainders[idx]
            floors[bucket] += 1

        assert sum(floors.values()) == total_bps, "Basis points conservation invariant violated"
        return floors

    def get_allocated_bps(self, rule: ExperimentRuleSpec, total_bps: int = 10000) -> dict[str, int]:
        key = (self._active_config_hash, f"{rule.domain_id}:{rule.rule_id}:{total_bps}")
        cached = self._bps_cache.get(key)
        if cached is not None:
            return dict(cached)
        allocated = self.allocate_bps_largest_remainder(rule.weights, total_bps=total_bps)
        self._bps_cache[key] = dict(allocated)
        return allocated

    @staticmethod
    def load_domains_from_seed(seed: dict[str, Any]) -> list[MutexDomainSpec]:
        domains_raw = seed.get("domains")
        if not isinstance(domains_raw, list) or not domains_raw:
            raise MutexMatrixError("INVALID_SEED", "seed must contain non-empty 'domains' list")
        domains: list[MutexDomainSpec] = []
        for dom in domains_raw:
            domain_id = str(dom["domain_id"])
            layer_salt = str(dom["layer_salt"])
            total_bps = int(dom.get("total_bps", 10000))
            rules: list[ExperimentRuleSpec] = []
            for r in dom.get("rules", []):
                rules.append(
                    ExperimentRuleSpec(
                        rule_id=str(r["rule_id"]),
                        domain_id=domain_id,
                        experiment_id=str(r["experiment_id"]),
                        priority=int(r["priority"]),
                        materials=tuple(str(m).upper() for m in r["materials"]),
                        min_thickness_mm=float(r["min_thickness_mm"]),
                        max_thickness_mm=float(r["max_thickness_mm"]),
                        max_it_grade=int(r["max_it_grade"]),
                        max_lead_days=int(r["max_lead_days"]),
                        start_utc=str(r["start_utc"]),
                        end_utc=str(r["end_utc"]),
                        weights={str(k): float(v) for k, v in r["weights"].items()},
                    )
                )
            domains.append(
                MutexDomainSpec(
                    domain_id=domain_id,
                    layer_salt=layer_salt,
                    total_bps=total_bps,
                    description=str(dom.get("description", "")),
                    rules=tuple(rules),
                )
            )
        return domains

    def _rule_matches_request(
        self,
        rule: ExperimentRuleSpec,
        request: LaserRfqRequest,
        at_utc: str,
    ) -> bool:
        if not self.is_in_half_open_window(at_utc, rule.start_utc, rule.end_utc):
            return False
        if request.material not in rule.materials:
            return False
        if not (rule.min_thickness_mm <= request.thickness_mm <= rule.max_thickness_mm):
            return False
        if request.it_grade_num > rule.max_it_grade:
            return False
        if request.lead_days > rule.max_lead_days:
            return False
        return True

    def arbitrate_domain(
        self,
        request: LaserRfqRequest,
        domain: MutexDomainSpec,
        at_utc: str,
        slot_bps: int,
        config_hash: str | None = None,
        breaker_tripped: bool = False,
        fallback_bucket: str | None = None,
    ) -> DomainArbitrationDecision:
        effective_hash = config_hash or self._active_config_hash
        if effective_hash != self._active_config_hash:
            self.invalidate_cache(effective_hash, fallback_bucket=fallback_bucket)

        if slot_bps < 0 or slot_bps >= domain.total_bps:
            raise MutexMatrixError(
                "INVALID_SLOT",
                f"slot_bps {slot_bps} outside [0, {domain.total_bps})",
            )

        effective_fallback = fallback_bucket or self._fallback_bucket
        if breaker_tripped:
            return DomainArbitrationDecision(
                rfq_id=request.rfq_id,
                domain_id=domain.domain_id,
                experiment_id="BREAKER_FALLBACK",
                rule_id="BREAKER_SAFE_CONTROL",
                bucket_name=effective_fallback,
                slot_bps=slot_bps,
                total_bps=domain.total_bps,
                allocated_bps_map={effective_fallback: domain.total_bps},
                config_hash=self._active_config_hash,
                cache_hit=False,
                conflict_trace=ConflictResolutionTrace(
                    matched_rule_ids=(),
                    suppressed_rule_ids=(),
                    winner_rule_id="BREAKER_SAFE_CONTROL",
                    winner_priority=0,
                ),
            )

        cache_key = (self._active_config_hash, domain.domain_id, request.rfq_id, at_utc, slot_bps)
        cached = self._cache.get(cache_key)
        if cached is not None and cached.config_hash == self._active_config_hash:
            return DomainArbitrationDecision(
                rfq_id=cached.rfq_id,
                domain_id=cached.domain_id,
                experiment_id=cached.experiment_id,
                rule_id=cached.rule_id,
                bucket_name=cached.bucket_name,
                slot_bps=cached.slot_bps,
                total_bps=cached.total_bps,
                allocated_bps_map=dict(cached.allocated_bps_map),
                config_hash=cached.config_hash,
                cache_hit=True,
                conflict_trace=cached.conflict_trace,
            )

        matched = [rule for rule in domain.rules if self._rule_matches_request(rule, request, at_utc)]
        if not matched:
            decision = DomainArbitrationDecision(
                rfq_id=request.rfq_id,
                domain_id=domain.domain_id,
                experiment_id="DEFAULT_FALLBACK",
                rule_id="NO_RULE_MATCHED",
                bucket_name=effective_fallback,
                slot_bps=slot_bps,
                total_bps=domain.total_bps,
                allocated_bps_map={effective_fallback: domain.total_bps},
                config_hash=self._active_config_hash,
                cache_hit=False,
                conflict_trace=ConflictResolutionTrace(
                    matched_rule_ids=(),
                    suppressed_rule_ids=(),
                    winner_rule_id="NO_RULE_MATCHED",
                    winner_priority=0,
                ),
            )
            self._cache[cache_key] = decision
            return decision

        # Explicit order-independent deterministic priority arbitration.
        ordered = sorted(matched, key=lambda r: (-r.priority, r.experiment_id, r.rule_id))
        winner = ordered[0]
        allocated = self.get_allocated_bps(winner, total_bps=domain.total_bps)

        cursor = 0
        chosen_bucket = effective_fallback
        for bucket in sorted(allocated):
            width = allocated[bucket]
            if cursor <= slot_bps < cursor + width:
                chosen_bucket = bucket
                break
            cursor += width

        trace = ConflictResolutionTrace(
            matched_rule_ids=tuple(r.rule_id for r in ordered),
            suppressed_rule_ids=tuple(r.rule_id for r in ordered[1:]),
            winner_rule_id=winner.rule_id,
            winner_priority=winner.priority,
        )
        decision = DomainArbitrationDecision(
            rfq_id=request.rfq_id,
            domain_id=domain.domain_id,
            experiment_id=winner.experiment_id,
            rule_id=winner.rule_id,
            bucket_name=chosen_bucket,
            slot_bps=slot_bps,
            total_bps=domain.total_bps,
            allocated_bps_map=allocated,
            config_hash=self._active_config_hash,
            cache_hit=False,
            conflict_trace=trace,
        )
        self._cache[cache_key] = decision
        return decision
