"""Top-level coordinator wiring all eight sheetmetal A/B routing and guardrail subpackages."""

from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
from typing import Any
import uuid

from sheetmetal_bid_ab.bend_mutex_matrix.service import BendMutexMatrixService
from sheetmetal_bid_ab.bid_uplift_eval.service import BidUpliftEvalService
from sheetmetal_bid_ab.fab_ab_ledger.service import FabAbLedgerService
from sheetmetal_bid_ab.laser_guard_eval.service import LaserGuardEvalService
from sheetmetal_bid_ab.laser_req_router.service import LaserReqRouterService
from sheetmetal_bid_ab.sheet_exp_registry.contracts import RegistryError
from sheetmetal_bid_ab.sheet_exp_registry.service import SheetExpRegistryService
from sheetmetal_bid_ab.sheet_wal_db import SheetWalDatabase
from sheetmetal_bid_ab.srm_quote_probe.service import SrmQuoteProbeService
from sheetmetal_bid_ab.tolerance_breaker_gate.service import ToleranceBreakerGateService


class CoordinatorInputError(ValueError):
    """Raised when an API or CLI request payload fails structural validation."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def resolve_project_root() -> Path:
    return Path(__file__).resolve().parents[2]


class SheetmetalBidCoordinator:
    """Coordinates RFQ routing, mutex arbitration, SRM/Welford probes, breaker gate, registry, ledger, and eval."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        policy_path: str | Path | None = None,
        seed_path: str | Path | None = None,
    ) -> None:
        root = resolve_project_root()
        self.db_path = Path(db_path) if db_path is not None else root / "data" / "sheetmetal_bid_ab.sqlite3"
        self.policy_path = Path(policy_path) if policy_path is not None else root / "configs" / "sheetmetal_ab_policy.json"
        self.seed_path = Path(seed_path) if seed_path is not None else root / "configs" / "bend_layer_seed.json"

        with self.policy_path.open("r", encoding="utf-8") as f:
            initial_policy = json.load(f)
        with self.seed_path.open("r", encoding="utf-8") as f:
            initial_seed = json.load(f)

        self.db = SheetWalDatabase(self.db_path)
        routing_cfg = initial_policy.get("routing", {})
        guard_cfg = initial_policy.get("guardrail", {})
        uplift_cfg = initial_policy.get("uplift", {})

        self.router = LaserReqRouterService(
            allowed_materials=tuple(routing_cfg.get("allowed_materials", ("SUS304", "AL5052", "Q235"))),
            thickness_bounds=tuple(routing_cfg.get("thickness_mm_range", (0.5, 25.0))),
            it_bounds=tuple(routing_cfg.get("it_grade_range", (7, 13))),
            lead_days_bounds=tuple(routing_cfg.get("lead_days_range", (1, 60))),
        )
        self.mutex_matrix = BendMutexMatrixService()
        self.srm_probe = SrmQuoteProbeService(
            alpha=float(guard_cfg.get("srm_alpha", 0.001)),
            min_sample_size=int(guard_cfg.get("min_srm_sample_size", 30)),
            welford_eps=float(guard_cfg.get("welford_eps", 1e-12)),
        )
        self.breaker_gate = ToleranceBreakerGateService(
            max_first_article_defect_rate=float(guard_cfg.get("max_first_article_defect_rate", 0.035)),
            max_delivery_breach_rate=float(guard_cfg.get("max_delivery_breach_rate", 0.05)),
            temperature=float(guard_cfg.get("temperature", 1.5)),
            free_energy_ood_threshold=float(guard_cfg.get("free_energy_ood_threshold", -2.2)),
            fallback_bucket=str(routing_cfg.get("default_fallback_bucket", "control_quote")),
        )
        self.uplift_eval = BidUpliftEvalService(
            confidence_z=float(uplift_cfg.get("confidence_z", 1.959963984540054)),
            min_bucket_samples=int(uplift_cfg.get("min_bucket_samples_for_decision", 10)),
        )
        self.ledger = FabAbLedgerService(db=self.db)
        self.registry = SheetExpRegistryService(
            db=self.db,
            mutex_matrix=self.mutex_matrix,
            breaker_gate=self.breaker_gate,
            ledger=self.ledger,
        )
        self.guard_eval = LaserGuardEvalService(
            router=self.router,
            mutex_matrix=self.mutex_matrix,
            breaker_gate=self.breaker_gate,
            uplift_eval=self.uplift_eval,
        )
        self.registry.bootstrap(initial_policy, initial_seed)

    def _sync_router_bounds(self, policy: dict[str, Any]) -> None:
        routing_cfg = policy.get("routing", {})
        self.router.allowed_materials = tuple(m.upper() for m in routing_cfg.get("allowed_materials", ("SUS304", "AL5052", "Q235")))
        t_range = routing_cfg.get("thickness_mm_range", (0.5, 25.0))
        it_range = routing_cfg.get("it_grade_range", (7, 13))
        lead_range = routing_cfg.get("lead_days_range", (1, 60))
        self.router.thickness_bounds = (float(t_range[0]), float(t_range[1]))
        self.router.it_bounds = (int(it_range[0]), int(it_range[1]))
        self.router.lead_days_bounds = (int(lead_range[0]), int(lead_range[1]))

    def assign_quotes(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise CoordinatorInputError("INVALID_PAYLOAD", "Request body must be a JSON object")

        state = self.registry.get_state()
        self._sync_router_bounds(state.policy)
        domains = self.mutex_matrix.load_domains_from_seed(state.seed)

        at_utc = str(payload.get("request_time_utc") or state.updated_at_utc)
        sticky = bool(payload.get("sticky_by_buyer", True))
        record_ledger = bool(payload.get("record_ledger", True))
        allow_ood_check = bool(payload.get("allow_ood_check", False))

        raw_requests = payload.get("requests")
        if raw_requests is None:
            if "rfq_id" in payload:
                raw_requests = [payload]
            else:
                raise CoordinatorInputError("MISSING_REQUESTS", "Payload must provide 'requests' list or single RFQ fields")
        if not isinstance(raw_requests, list) or not raw_requests:
            raise CoordinatorInputError("EMPTY_REQUESTS", "'requests' must be a non-empty JSON list")

        parsed_reqs = [
            self.router.parse_request(item, allow_unknown_material=allow_ood_check)
            for item in raw_requests
        ]
        breaker_tripped = state.breaker_state in {"TRIPPED", "ROLLED_BACK"}

        assignments: list[dict[str, Any]] = []
        for idx, (raw_item, req) in enumerate(zip(raw_requests, parsed_reqs)):
            envelope = self.router.check_envelope(req)
            logits = raw_item.get("risk_logits")
            ood_dict: dict[str, Any] | None = None
            ood_rejected = not envelope.in_envelope

            if isinstance(logits, (list, tuple)) and logits:
                ood_res = self.breaker_gate.assess_ood_and_risk(
                    logits=logits,
                    physical_envelope_ok=envelope.in_envelope,
                    physical_reasons=envelope.reasons,
                )
                ood_dict = ood_res.to_dict()
                ood_rejected = ood_res.is_ood

            domain_decisions: dict[str, Any] = {}
            for dom in domains:
                slot_dec = self.router.assign_slot(
                    request=req,
                    layer_id=dom.domain_id,
                    layer_salt=dom.layer_salt,
                    total_bps=dom.total_bps,
                    sticky_by_buyer=sticky,
                )
                if ood_rejected:
                    domain_decisions[dom.domain_id] = {
                        "domain_id": dom.domain_id,
                        "bucket_name": state.fallback_bucket,
                        "experiment_id": "OOD_REJECTED",
                        "rule_id": "OOD_SAFETY_GATE",
                        "slot_bps": slot_dec.slot_bps,
                        "config_hash": state.config_hash,
                        "ood_rejected": True,
                    }
                else:
                    arb = self.mutex_matrix.arbitrate_domain(
                        request=req,
                        domain=dom,
                        at_utc=at_utc,
                        slot_bps=slot_dec.slot_bps,
                        config_hash=state.config_hash,
                        breaker_tripped=breaker_tripped,
                        fallback_bucket=state.fallback_bucket,
                    )
                    domain_decisions[dom.domain_id] = arb.to_dict()

            assignments.append(
                {
                    "index": idx,
                    "rfq": req.to_dict(),
                    "envelope": envelope.to_dict(),
                    "ood_assessment": ood_dict,
                    "ood_rejected": ood_rejected,
                    "domain_decisions": domain_decisions,
                }
            )

        if record_ledger:
            self.ledger.record_event(
                event_id=f"assign-{uuid.uuid4().hex[:12]}",
                event_type="RFQ_BATCH_ASSIGNED",
                experiment_id=str(state.policy.get("policy_id", "sheetmetal-ab")),
                payload={
                    "request_count": len(assignments),
                    "breaker_state": state.breaker_state,
                    "active_version": state.active_version,
                    "ood_rejected_count": sum(1 for a in assignments if a["ood_rejected"]),
                },
                config_hash=state.config_hash,
            )

        return {
            "active_version": state.active_version,
            "config_hash": state.config_hash,
            "breaker_state": state.breaker_state,
            "fallback_bucket": state.fallback_bucket,
            "request_time_utc": at_utc,
            "total_requests": len(assignments),
            "assignments": assignments,
        }

    def evaluate_guardrails(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise CoordinatorInputError("INVALID_PAYLOAD", "Request body must be a JSON object")

        state = self.registry.get_state()
        bucket_metrics = payload.get("bucket_metrics") or payload.get("bucket_observations")
        if not isinstance(bucket_metrics, dict) or not bucket_metrics:
            raise CoordinatorInputError("MISSING_BUCKET_METRICS", "Provide non-empty 'bucket_metrics' mapping")

        expected_weights = payload.get("expected_weights_bps")
        observed_counts = payload.get("observed_counts")
        srm_result: dict[str, Any] | None = None
        if isinstance(expected_weights, dict) and isinstance(observed_counts, dict):
            srm_result = self.srm_probe.check_srm(expected_weights, observed_counts).to_dict()

        welford_by_bucket: dict[str, Any] = {}
        for b_name in sorted(bucket_metrics):
            b_entry = bucket_metrics[b_name]
            rates = b_entry.get("first_article_defect_rates", [])
            welford_by_bucket[b_name] = self.srm_probe.summarize_defect_rates(rates).to_dict()

        breaker_eval = self.breaker_gate.evaluate_guardrail(
            bucket_metrics=bucket_metrics,
            current_state=state.breaker_state,
            config_hash=state.config_hash,
        )

        auto_trip = bool(payload.get("auto_trip", False))
        mutation: dict[str, Any] | None = None
        if auto_trip and breaker_eval.should_trip and state.breaker_state in {"ARMED", "HALF_OPEN"}:
            res = self.registry.trip_breaker(
                expected_version=state.active_version,
                actor="guardrail_auto_trip",
                reason="; ".join(breaker_eval.trip_reasons) or "Guardrail threshold breached",
                target_state="TRIPPED",
            )
            mutation = res.to_dict()

        return {
            "active_version": state.active_version,
            "config_hash": state.config_hash,
            "srm_probe": srm_result,
            "welford_defect_stats": welford_by_bucket,
            "breaker_evaluation": breaker_eval.to_dict(),
            "auto_trip_mutation": mutation,
        }

    def trip_breaker(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise CoordinatorInputError("INVALID_PAYLOAD", "Request body must be a JSON object")
        state = self.registry.get_state()
        expected_version = payload.get("expected_version", state.active_version)
        if isinstance(expected_version, bool) or not isinstance(expected_version, int):
            raise CoordinatorInputError("INVALID_VERSION", "expected_version must be an integer")
        target_state = str(payload.get("target_state", "TRIPPED"))
        actor = str(payload.get("actor", "operator"))
        reason = str(payload.get("reason", "Manual tolerance breaker trip"))
        res = self.registry.trip_breaker(
            expected_version=expected_version,
            actor=actor,
            reason=reason,
            target_state=target_state,
            expected_config_hash=payload.get("expected_config_hash"),
        )
        return res.to_dict()

    def get_exp_state(self) -> dict[str, Any]:
        state = self.registry.get_state()
        domains = self.mutex_matrix.load_domains_from_seed(state.seed)
        all_rules = [r for dom in domains for r in dom.rules]
        conflicts = [c.to_dict() for c in self.mutex_matrix.detect_window_conflicts(all_rules)]
        return {
            "snapshot": state.to_dict(),
            "history": self.registry.list_history(limit=25),
            "window_conflicts": conflicts,
        }

    def publish_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise CoordinatorInputError("INVALID_PAYLOAD", "Request body must be a JSON object")
        expected_version = payload.get("expected_version")
        if isinstance(expected_version, bool) or not isinstance(expected_version, int):
            raise CoordinatorInputError("INVALID_VERSION", "expected_version integer is required")
        state = self.registry.get_state()
        policy = payload.get("policy", deepcopy(state.policy))
        seed = payload.get("seed", deepcopy(state.seed))
        actor = str(payload.get("actor", "operator"))
        reason = str(payload.get("reason", "Policy update"))
        breaker_state = str(payload.get("breaker_state", "ARMED"))
        res = self.registry.publish(
            expected_version=expected_version,
            policy=policy,
            seed=seed,
            actor=actor,
            reason=reason,
            expected_config_hash=payload.get("expected_config_hash"),
            breaker_state=breaker_state,
        )
        return res.to_dict()

    def rollback_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise CoordinatorInputError("INVALID_PAYLOAD", "Request body must be a JSON object")
        state = self.registry.get_state()
        expected_version = payload.get("expected_version", state.active_version)
        if isinstance(expected_version, bool) or not isinstance(expected_version, int):
            raise CoordinatorInputError("INVALID_VERSION", "expected_version must be an integer")
        target_version = payload.get("target_version")
        if target_version is not None and (isinstance(target_version, bool) or not isinstance(target_version, int)):
            raise CoordinatorInputError("INVALID_TARGET_VERSION", "target_version must be an integer")
        actor = str(payload.get("actor", "operator"))
        reason = str(payload.get("reason", "Rollback configuration"))
        restore_state = str(payload.get("restore_breaker_state", "ROLLED_BACK"))
        res = self.registry.rollback(
            expected_version=expected_version,
            target_version=target_version,
            actor=actor,
            reason=reason,
            restore_breaker_state=restore_state,
            expected_config_hash=payload.get("expected_config_hash"),
        )
        return res.to_dict()

    def evaluate_uplift(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise CoordinatorInputError("INVALID_PAYLOAD", "Request body must be a JSON object")
        obs = payload.get("bucket_observations") or payload.get("bucket_metrics")
        if not isinstance(obs, dict) or not obs:
            raise CoordinatorInputError("MISSING_OBSERVATIONS", "Provide non-empty 'bucket_observations'")
        control_bucket = str(payload.get("control_bucket", "control_quote"))
        uplift = self.uplift_eval.evaluate(obs, control_bucket=control_bucket)
        empty_zero = self.guard_eval.evaluate_empty_and_zero_guardrails(obs, control_bucket=control_bucket)

        result: dict[str, Any] = {
            "uplift": uplift.to_dict(),
            "empty_zero_guardrail": empty_zero.to_dict(),
        }
        if isinstance(payload.get("oos_cases"), list) and payload["oos_cases"]:
            result["ood_eval"] = self.guard_eval.evaluate_ood_cases(payload["oos_cases"]).to_dict()
        return result

    def get_ledger_chain(self, export_path: str | Path | None = None) -> dict[str, Any]:
        state = self.registry.get_state()
        view = self.ledger.get_chain_view(config_hash=state.config_hash)
        if export_path is not None:
            summary = self.ledger.export_atomic_json(export_path)
            view["atomic_export"] = summary.to_dict()
        return view

    def run_demo(self, export_ledger_path: str | Path | None = None) -> dict[str, Any]:
        root = resolve_project_root()
        sample_file = root / "sample_data" / "laser_ab_requests.json"
        oos_file = root / "sample_data" / "laser_oos_cases.json"
        with sample_file.open("r", encoding="utf-8") as f:
            sample_data = json.load(f)
        with oos_file.open("r", encoding="utf-8") as f:
            oos_data = json.load(f)

        assign_out = self.assign_quotes(
            {
                "request_time_utc": sample_data["request_time_utc"],
                "requests": sample_data["requests"],
                "record_ledger": True,
            }
        )
        guard_out = self.evaluate_guardrails(
            {
                "bucket_metrics": sample_data["bucket_observations"],
                "expected_weights_bps": {"control_quote": 5000, "treat_nest_opt": 3000, "treat_speed_tier": 2000},
                "observed_counts": {k: int(v["sample_count"]) for k, v in sample_data["bucket_observations"].items()},
                "auto_trip": False,
            }
        )
        state = self.registry.get_state()
        domains = self.mutex_matrix.load_domains_from_seed(state.seed)
        parsed_reqs = [self.router.parse_request(r) for r in sample_data["requests"]]
        offline_eval = self.guard_eval.run_full_offline_eval(
            requests=parsed_reqs,
            domains=domains,
            at_utc=sample_data["request_time_utc"],
            config_hash=state.config_hash,
            oos_cases=oos_data["cases"],
            bucket_observations=sample_data["bucket_observations"],
        )
        uplift_out = self.uplift_eval.evaluate(sample_data["bucket_observations"])
        ledger_out = self.get_ledger_chain(export_path=export_ledger_path)

        return {
            "mode": "demo",
            "assignment_summary": {
                "total_requests": assign_out["total_requests"],
                "breaker_state": assign_out["breaker_state"],
                "config_hash": assign_out["config_hash"],
                "sample_decisions": [a["domain_decisions"]["laser_pricing_core"]["bucket_name"] for a in assign_out["assignments"]],
            },
            "guardrail_summary": guard_out,
            "uplift_summary": uplift_out.to_dict(),
            "offline_eval": offline_eval.to_dict(),
            "ledger_summary": {
                "total_entries": ledger_out["total_entries"],
                "chain_valid": ledger_out["chain_valid"],
                "head_hash": ledger_out["head_hash"],
                "atomic_export": ledger_out.get("atomic_export"),
            },
        }

    def run_degraded(self, export_ledger_path: str | Path | None = None) -> dict[str, Any]:
        root = resolve_project_root()
        dirty_file = root / "sample_data" / "tolerance_guardrail_dirty.json"
        oos_file = root / "sample_data" / "laser_oos_cases.json"
        with dirty_file.open("r", encoding="utf-8") as f:
            dirty_data = json.load(f)
        with oos_file.open("r", encoding="utf-8") as f:
            oos_data = json.load(f)

        # 1. Detect overlapping half-open windows across rules
        overlap_rules = [
            self.mutex_matrix.load_domains_from_seed(
                {
                    "domains": [
                        {
                            "domain_id": item["domain_id"],
                            "layer_salt": "probe_salt",
                            "rules": [
                                {
                                    "rule_id": item["rule_id"],
                                    "experiment_id": item["experiment_id"],
                                    "priority": item["priority"],
                                    "materials": ["SUS304"],
                                    "min_thickness_mm": 1.0,
                                    "max_thickness_mm": 10.0,
                                    "max_it_grade": 10,
                                    "max_lead_days": 15,
                                    "start_utc": item["start_utc"],
                                    "end_utc": item["end_utc"],
                                    "weights": {"control_quote": 0.5, "treat_nest_opt": 0.5},
                                }
                            ],
                        }
                    ]
                }
            )[0].rules[0]
            for item in dirty_data["overlapping_window_probe"]
        ]
        conflicts = [c.to_dict() for c in self.mutex_matrix.detect_window_conflicts(overlap_rules)]

        # 2. Guardrail evaluation + auto-trip on defect spike + SRM + extreme logits + large offset Welford
        guard_out = self.evaluate_guardrails(
            {
                "bucket_metrics": dirty_data["bucket_metrics"],
                "expected_weights_bps": dirty_data["expected_weights_bps"],
                "observed_counts": dirty_data["observed_counts"],
                "auto_trip": True,
            }
        )

        # 3. Verify stale version optimistic lock rejection
        stale_rejected = False
        stale_error = ""
        try:
            self.registry.trip_breaker(expected_version=0, actor="stale_worker", reason="stale attempt")
        except RegistryError as exc:
            stale_rejected = exc.code in {"INVALID_VERSION", "STALE_VERSION_CONFLICT"}
            stale_error = str(exc)

        state_after_trip = self.registry.get_state()
        try:
            self.registry.trip_breaker(expected_version=max(1, state_after_trip.active_version - 1), actor="stale_worker", reason="stale version check")
        except RegistryError as exc:
            stale_rejected = True
            stale_error = str(exc)

        # 4. OOD case rejection + Empty vs Zero-defect uplift distinction
        ood_eval = self.guard_eval.evaluate_ood_cases(oos_data["cases"]).to_dict()
        uplift_out = self.uplift_eval.evaluate(dirty_data["bucket_metrics"]).to_dict()
        ez_report = self.guard_eval.evaluate_empty_and_zero_guardrails(dirty_data["bucket_metrics"]).to_dict()

        # 5. Rollback to clean baseline
        rollback_out = self.rollback_config(
            {
                "expected_version": state_after_trip.active_version,
                "target_version": 1,
                "actor": "degraded_recovery",
                "reason": "Auto rollback after first-article defect spike",
                "restore_breaker_state": "ROLLED_BACK",
            }
        )
        ledger_out = self.get_ledger_chain(export_path=export_ledger_path)

        return {
            "mode": "degraded",
            "window_conflicts": conflicts,
            "guardrail_and_auto_trip": guard_out,
            "stale_version_rejected": stale_rejected,
            "stale_error": stale_error,
            "ood_eval": ood_eval,
            "uplift_dirty": uplift_out,
            "empty_zero_distinction": ez_report,
            "rollback_result": rollback_out,
            "ledger_summary": {
                "total_entries": ledger_out["total_entries"],
                "chain_valid": ledger_out["chain_valid"],
                "head_hash": ledger_out["head_hash"],
                "atomic_export": ledger_out.get("atomic_export"),
            },
        }
