"""Command-line entrypoint for sheetmetal laser-bending quote A/B routing and guardrails."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any, Sequence

from sheetmetal_bid_ab.bid_coordinator import CoordinatorInputError, SheetmetalBidCoordinator, resolve_project_root
from sheetmetal_bid_ab.laser_req_router.contracts import RfqValidationError
from sheetmetal_bid_ab.sheet_exp_registry.contracts import RegistryError


def _load_json(path: str | Path) -> dict[str, Any]:
    with Path(path).open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise CoordinatorInputError("INVALID_JSON_ROOT", f"Expected JSON object in {path}")
    return data


def _build_coordinator(args: argparse.Namespace) -> SheetmetalBidCoordinator:
    db_path = args.db or os.environ.get("SHEETMETAL_AB_DB")
    if not db_path and args.command in {"demo", "degraded"}:
        tmp_dir = Path(tempfile.mkdtemp(prefix="sheetmetal_ab_cli_"))
        db_path = str(tmp_dir / f"{args.command}.sqlite3")
    return SheetmetalBidCoordinator(
        db_path=db_path,
        policy_path=args.policy or os.environ.get("SHEETMETAL_AB_POLICY"),
        seed_path=args.seed or os.environ.get("SHEETMETAL_AB_SEED"),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m sheetmetal_bid_ab.cli",
        description="Sheetmetal laser-bending A/B mutex router and tolerance breaker CLI",
    )
    parser.add_argument("--db", help="Path to SQLite WAL database")
    parser.add_argument("--policy", help="Path to sheetmetal_ab_policy.json")
    parser.add_argument("--seed", help="Path to bend_layer_seed.json")

    subparsers = parser.add_subparsers(dest="command", required=True)

    demo_p = subparsers.add_parser("demo", help="Run end-to-end healthy A/B routing and guardrail demo")
    demo_p.add_argument("--export-ledger", help="Optional path for atomic ledger JSON export")

    deg_p = subparsers.add_parser("degraded", help="Run dirty/degraded spike, OOD, SRM, and rollback demo")
    deg_p.add_argument("--export-ledger", help="Optional path for atomic ledger JSON export")

    assign_p = subparsers.add_parser("assign", help="Assign one RFQ or a batch JSON file")
    assign_p.add_argument("--input", help="Path to JSON file containing requests")
    assign_p.add_argument("--rfq-id", default="RFQ-CLI-001")
    assign_p.add_argument("--buyer-id", default="BUYER-CLI-01")
    assign_p.add_argument("--material", default="SUS304")
    assign_p.add_argument("--thickness-mm", type=float, default=2.0)
    assign_p.add_argument("--it-grade", default="IT8")
    assign_p.add_argument("--lead-days", type=int, default=5)
    assign_p.add_argument("--bend-count", type=int, default=4)

    breaker_p = subparsers.add_parser("breaker", help="Evaluate guardrail metrics or trip breaker")
    breaker_p.add_argument("--input", help="Path to JSON file with bucket_metrics")
    breaker_p.add_argument("--trip", action="store_true", help="Explicitly trip or auto-trip breaker")
    breaker_p.add_argument("--expected-version", type=int, help="Optimistic lock version")
    breaker_p.add_argument("--reason", default="CLI tolerance breaker trigger")

    eval_p = subparsers.add_parser("eval", help="Run offline uplift, OOD, and empty-vs-zero evaluation")
    eval_p.add_argument("--input", help="Path to JSON file with bucket_observations")
    eval_p.add_argument("--oos-input", help="Path to JSON file with OOD cases")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    root = resolve_project_root()

    try:
        coord = _build_coordinator(args)
        if args.command == "demo":
            result = coord.run_demo(export_ledger_path=args.export_ledger)
        elif args.command == "degraded":
            result = coord.run_degraded(export_ledger_path=args.export_ledger)
        elif args.command == "assign":
            if args.input:
                payload = _load_json(args.input)
            else:
                payload = {
                    "rfq_id": args.rfq_id,
                    "buyer_id": args.buyer_id,
                    "material": args.material,
                    "thickness_mm": args.thickness_mm,
                    "it_grade": args.it_grade,
                    "lead_days": args.lead_days,
                    "bend_count": args.bend_count,
                }
            result = coord.assign_quotes(payload)
        elif args.command == "breaker":
            if args.input:
                payload = _load_json(args.input)
                if args.trip:
                    payload["auto_trip"] = True
                result = coord.evaluate_guardrails(payload)
            elif args.trip:
                trip_payload: dict[str, Any] = {"reason": args.reason, "actor": "cli"}
                if args.expected_version is not None:
                    trip_payload["expected_version"] = args.expected_version
                result = coord.trip_breaker(trip_payload)
            else:
                sample_path = root / "sample_data" / "laser_ab_requests.json"
                sample = _load_json(sample_path)
                result = coord.evaluate_guardrails({"bucket_metrics": sample["bucket_observations"]})
        elif args.command == "eval":
            in_path = Path(args.input) if args.input else root / "sample_data" / "tolerance_guardrail_dirty.json"
            oos_path = Path(args.oos_input) if args.oos_input else root / "sample_data" / "laser_oos_cases.json"
            obs_doc = _load_json(in_path)
            oos_doc = _load_json(oos_path)
            payload = {
                "bucket_observations": obs_doc.get("bucket_observations") or obs_doc.get("bucket_metrics"),
                "oos_cases": oos_doc.get("cases", []),
            }
            result = coord.evaluate_uplift(payload)
        else:
            parser.error(f"Unknown command {args.command}")
            return 2

        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    except (CoordinatorInputError, RfqValidationError, RegistryError, ValueError, OSError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
