"""Offline verification engine for mutex isolation, OOD rejection, and empty-vs-zero guardrails."""

from __future__ import annotations

from collections import Counter
from typing import Any, Sequence

from sheetmetal_bid_ab.bend_mutex_matrix.contracts import MutexDomainSpec
from sheetmetal_bid_ab.bend_mutex_matrix.service import BendMutexMatrixService
from sheetmetal_bid_ab.bid_uplift_eval.service import BidUpliftEvalService
from sheetmetal_bid_ab.laser_guard_eval.contracts import (
    EmptyZeroGuardrailReport,
    GuardEvalError,
    MutexIsolationReport,
    OfflineGuardEvalSummary,
    OodCaseReport,
    OodEvalReport,
)
from sheetmetal_bid_ab.laser_req_router.contracts import LaserRfqRequest
from sheetmetal_bid_ab.laser_req_router.service import LaserReqRouterService
from sheetmetal_bid_ab.tolerance_breaker_gate.service import ToleranceBreakerGateService


class LaserGuardEvalService:
    """Runs offline safety, mutex isolation, and OOD checks across public module interfaces."""

    def __init__(
        self,
        router: LaserReqRouterService | None = None,
        mutex_matrix: BendMutexMatrixService | None = None,
        breaker_gate: ToleranceBreakerGateService | None = None,
        uplift_eval: BidUpliftEvalService | None = None,
    ) -> None:
        self.router = router or LaserReqRouterService()
        self.mutex_matrix = mutex_matrix or BendMutexMatrixService()
        self.breaker_gate = breaker_gate or ToleranceBreakerGateService()
        self.uplift_eval = uplift_eval or BidUpliftEvalService()

    def evaluate_mutex_isolation(
        self,
        requests: Sequence[LaserRfqRequest],
        domains: Sequence[MutexDomainSpec],
        at_utc: str,
        config_hash: str,
    ) -> MutexIsolationReport:
        if not requests:
            raise GuardEvalError("EMPTY_REQUESTS", "requests cannot be empty for mutex isolation check")
        if not domains:
            raise GuardEvalError("EMPTY_DOMAINS", "domains cannot be empty for mutex isolation check")

        violations: list[str] = []
        batch_ok = True
        per_domain_assignments: dict[str, dict[str, str]] = {d.domain_id: {} for d in domains}

        for domain in domains:
            if not self.router.verify_batch_invariance(
                requests=requests,
                layer_id=domain.domain_id,
                layer_salt=domain.layer_salt,
                total_bps=domain.total_bps,
            ):
                batch_ok = False
                violations.append(f"Batch invariance failed for domain {domain.domain_id}")

            batch_res = self.router.assign_batch(
                requests=requests,
                layer_id=domain.domain_id,
                layer_salt=domain.layer_salt,
                total_bps=domain.total_bps,
            )
            seen_rfqs: set[str] = set()
            for req, slot_dec in zip(requests, batch_res.decisions):
                if req.rfq_id in seen_rfqs:
                    violations.append(f"Duplicate RFQ {req.rfq_id} in domain {domain.domain_id}")
                seen_rfqs.add(req.rfq_id)
                arb = self.mutex_matrix.arbitrate_domain(
                    request=req,
                    domain=domain,
                    at_utc=at_utc,
                    slot_bps=slot_dec.slot_bps,
                    config_hash=config_hash,
                )
                # Ensure zero cross-experiment double exposure inside a single mutex domain.
                if arb.conflict_trace.winner_rule_id in arb.conflict_trace.suppressed_rule_ids:
                    violations.append(f"Rule {arb.conflict_trace.winner_rule_id} not isolated from suppressed set")
                per_domain_assignments[domain.domain_id][req.rfq_id] = f"{arb.experiment_id}:{arb.bucket_name}"

        # Check orthogonal cross-layer bucket spread when >= 2 domains exist
        pair_count = 0
        max_dev = 0.0
        domain_ids = [d.domain_id for d in domains]
        for i in range(len(domain_ids)):
            for j in range(i + 1, len(domain_ids)):
                pair_count += 1
                d1, d2 = domain_ids[i], domain_ids[j]
                c1 = Counter(per_domain_assignments[d1].values())
                c2 = Counter(per_domain_assignments[d2].values())
                joint = Counter(
                    (per_domain_assignments[d1][r.rfq_id], per_domain_assignments[d2][r.rfq_id])
                    for r in requests
                )
                n = len(requests)
                for (b1, b2), obs_cnt in joint.items():
                    expected = (c1[b1] / n) * (c2[b2] / n)
                    observed = obs_cnt / n
                    dev = abs(observed - expected)
                    if dev > max_dev:
                        max_dev = dev

        single_exposure = len(violations) == 0
        passed = single_exposure and batch_ok
        return MutexIsolationReport(
            total_requests=len(requests),
            domains_checked=tuple(domain_ids),
            single_exposure_per_domain=single_exposure,
            batch_invariance_ok=batch_ok,
            orthogonal_layer_pair_count=pair_count,
            max_joint_deviation=round(max_dev, 6),
            isolation_passed=passed,
            violations=tuple(violations),
        )

    def evaluate_ood_cases(self, oos_cases: Sequence[dict[str, Any]]) -> OodEvalReport:
        if not oos_cases:
            raise GuardEvalError("EMPTY_OOD_CASES", "oos_cases cannot be empty")

        case_reports: list[OodCaseReport] = []
        ood_total = 0
        ood_hits = 0
        in_total = 0
        in_fp = 0

        for item in oos_cases:
            case_id = str(item.get("case_id", "UNKNOWN"))
            rfq_raw = item.get("rfq")
            logits = item.get("risk_logits")
            expected_ood = bool(item.get("expected_ood", False))
            if not isinstance(rfq_raw, dict) or not isinstance(logits, (list, tuple)):
                raise GuardEvalError("INVALID_OOD_CASE", f"Case {case_id} missing rfq or risk_logits")

            req = self.router.parse_request(rfq_raw, allow_unknown_material=True)
            env = self.router.check_envelope(req)
            risk = self.breaker_gate.assess_ood_and_risk(
                logits=logits,
                physical_envelope_ok=env.in_envelope,
                physical_reasons=env.reasons,
            )
            predicted_ood = risk.is_ood
            matched = predicted_ood == expected_ood

            if expected_ood:
                ood_total += 1
                if predicted_ood:
                    ood_hits += 1
            else:
                in_total += 1
                if predicted_ood:
                    in_fp += 1

            case_reports.append(
                OodCaseReport(
                    case_id=case_id,
                    expected_ood=expected_ood,
                    predicted_ood=predicted_ood,
                    matched_expectation=matched,
                    free_energy=round(risk.free_energy, 6),
                    reasons=risk.ood_reasons,
                )
            )

        recall = (ood_hits / ood_total) if ood_total > 0 else 1.0
        fpr = (in_fp / in_total) if in_total > 0 else 0.0
        all_matched = all(c.matched_expectation for c in case_reports)
        return OodEvalReport(
            total_cases=len(case_reports),
            ood_cases=ood_total,
            in_dist_cases=in_total,
            ood_recall=round(recall, 6),
            in_dist_false_positive_rate=round(fpr, 6),
            all_matched=all_matched,
            cases=tuple(case_reports),
        )

    def evaluate_empty_and_zero_guardrails(
        self,
        bucket_observations: dict[str, dict[str, Any]],
        control_bucket: str = "control_quote",
    ) -> EmptyZeroGuardrailReport:
        summary = self.uplift_eval.evaluate(bucket_observations, control_bucket=control_bucket)
        empty_names = tuple(
            sorted(name for name, rep in summary.buckets.items() if rep.bucket_status == "EMPTY_BUCKET")
        )
        zero_defect_names = tuple(
            sorted(name for name, rep in summary.buckets.items() if rep.defect_status == "ZERO_DEFECT_BUCKET")
        )
        zero_outcome_names = tuple(
            sorted(name for name, rep in summary.buckets.items() if rep.bucket_status == "ZERO_OUTCOME_BUCKET")
        )

        # Verify empty buckets have None rates while zero-defect/zero-outcome buckets have finite 0.0 rates.
        empty_ok = all(summary.buckets[n].adoption_rate is None and summary.buckets[n].first_article_defect_rate is None for n in empty_names)
        zero_def_ok = all(summary.buckets[n].first_article_defect_rate == 0.0 and summary.buckets[n].sample_count > 0 for n in zero_defect_names)
        zero_out_ok = all(summary.buckets[n].adoption_rate == 0.0 and summary.buckets[n].sample_count > 0 for n in zero_outcome_names)

        return EmptyZeroGuardrailReport(
            empty_bucket_names=empty_names,
            zero_defect_bucket_names=zero_defect_names,
            zero_outcome_bucket_names=zero_outcome_names,
            distinct_semantics_verified=empty_ok and zero_def_ok and zero_out_ok,
        )

    def run_full_offline_eval(
        self,
        requests: Sequence[LaserRfqRequest],
        domains: Sequence[MutexDomainSpec],
        at_utc: str,
        config_hash: str,
        oos_cases: Sequence[dict[str, Any]],
        bucket_observations: dict[str, dict[str, Any]],
        control_bucket: str = "control_quote",
    ) -> OfflineGuardEvalSummary:
        iso = self.evaluate_mutex_isolation(
            requests=requests,
            domains=domains,
            at_utc=at_utc,
            config_hash=config_hash,
        )
        ood = self.evaluate_ood_cases(oos_cases)
        ez = self.evaluate_empty_and_zero_guardrails(bucket_observations, control_bucket=control_bucket)
        overall = iso.isolation_passed and ood.all_matched and ez.distinct_semantics_verified
        return OfflineGuardEvalSummary(
            overall_passed=overall,
            mutex_isolation=iso,
            ood_eval=ood,
            empty_zero_guardrail=ez,
        )
