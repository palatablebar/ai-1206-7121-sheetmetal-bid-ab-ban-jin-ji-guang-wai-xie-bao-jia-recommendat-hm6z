"""Pure-stdlib ThreadingHTTPServer exposing JSON API routes for sheetmetal A/B routing and guardrails."""

from __future__ import annotations

import argparse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from typing import Any
from urllib.parse import parse_qs, urlparse

from sheetmetal_bid_ab.bend_mutex_matrix.contracts import MutexMatrixError
from sheetmetal_bid_ab.bid_coordinator import CoordinatorInputError, SheetmetalBidCoordinator
from sheetmetal_bid_ab.bid_uplift_eval.contracts import UpliftEvalError
from sheetmetal_bid_ab.fab_ab_ledger.contracts import LedgerChainError
from sheetmetal_bid_ab.laser_guard_eval.contracts import GuardEvalError
from sheetmetal_bid_ab.laser_req_router.contracts import RfqValidationError
from sheetmetal_bid_ab.sheet_exp_registry.contracts import RegistryError
from sheetmetal_bid_ab.srm_quote_probe.contracts import SrmProbeError
from sheetmetal_bid_ab.tolerance_breaker_gate.contracts import BreakerGateError

ROUTE_CATALOG: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "Liveness and active config hash probe"},
    {"method": "GET", "path": "/routes", "summary": "Supported HTTP API route catalog"},
    {"method": "POST", "path": "/api/ab/assign", "summary": "Assign RFQ batch across mutex domains and OOD gate"},
    {"method": "POST", "path": "/api/ab/guardrail", "summary": "Evaluate SRM, Welford defect variance, and breaker gate"},
    {"method": "POST", "path": "/api/ab/trip", "summary": "Trip or recover tolerance circuit breaker with version lock"},
    {"method": "GET", "path": "/api/exp/state", "summary": "Inspect active experiment snapshot, history, and conflicts"},
    {"method": "POST", "path": "/api/exp/publish", "summary": "Publish new policy/seed with optimistic locking"},
    {"method": "POST", "path": "/api/exp/rollback", "summary": "Rollback experiment config to a prior verified snapshot"},
    {"method": "POST", "path": "/api/eval/uplift", "summary": "Evaluate adoption uplift, CIs, empty/zero buckets, and OOD"},
    {"method": "GET", "path": "/api/ledger/chain", "summary": "Verify and inspect SHA-256 hash-chained audit ledger"},
)


class BadRequestJsonError(ValueError):
    """Raised when incoming HTTP request JSON body or path is malformed."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def create_http_server(
    coordinator: SheetmetalBidCoordinator,
    host: str = "0.0.0.0",
    port: int = 8000,
) -> ThreadingHTTPServer:
    """Create a configured ThreadingHTTPServer bound to the given coordinator."""

    class SheetmetalRequestHandler(BaseHTTPRequestHandler):
        server_version = "SheetmetalBidAB/0.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length")
            if raw_len is None:
                raise BadRequestJsonError("MISSING_CONTENT_LENGTH", "Content-Length header is required")
            try:
                length = int(raw_len)
            except ValueError as exc:
                raise BadRequestJsonError("INVALID_CONTENT_LENGTH", "Content-Length must be an integer") from exc
            if length <= 0:
                raise BadRequestJsonError("EMPTY_BODY", "Request body cannot be empty")
            raw_bytes = self.rfile.read(length)
            try:
                parsed = json.loads(raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise BadRequestJsonError("MALFORMED_JSON", f"Malformed JSON payload: {exc}") from exc
            if not isinstance(parsed, dict):
                raise BadRequestJsonError("JSON_OBJECT_REQUIRED", "JSON body must be an object")
            return parsed

        def _handle_error(self, exc: Exception) -> None:
            if isinstance(exc, RegistryError) and exc.code == "STALE_VERSION_CONFLICT":
                self._send_json(HTTPStatus.CONFLICT, {"error": str(exc), "code": exc.code})
                return
            if isinstance(
                exc,
                (
                    BadRequestJsonError,
                    CoordinatorInputError,
                    RfqValidationError,
                    MutexMatrixError,
                    SrmProbeError,
                    BreakerGateError,
                    UpliftEvalError,
                    RegistryError,
                    LedgerChainError,
                    GuardEvalError,
                    ValueError,
                ),
            ):
                code = getattr(exc, "code", "BAD_REQUEST")
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc), "code": code})
                return
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": "Internal server error", "code": "INTERNAL_ERROR"},
            )

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)
            try:
                if path == "/healthz":
                    state = coordinator.registry.get_state()
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "status": "ok",
                            "service": "sheetmetal_bid_ab",
                            "active_version": state.active_version,
                            "config_hash": state.config_hash,
                            "breaker_state": state.breaker_state,
                        },
                    )
                elif path == "/routes":
                    self._send_json(HTTPStatus.OK, {"routes": list(ROUTE_CATALOG)})
                elif path == "/api/exp/state":
                    self._send_json(HTTPStatus.OK, coordinator.get_exp_state())
                elif path == "/api/ledger/chain":
                    export_arg = query.get("export_path", [None])[0]
                    self._send_json(HTTPStatus.OK, coordinator.get_ledger_chain(export_path=export_arg))
                else:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": f"Unknown GET route: {path}", "code": "UNKNOWN_ROUTE"},
                    )
            except Exception as exc:
                self._handle_error(exc)

        def do_POST(self) -> None:
            path = urlparse(self.path).path
            try:
                body = self._read_json_body()
                if path == "/api/ab/assign":
                    self._send_json(HTTPStatus.OK, coordinator.assign_quotes(body))
                elif path == "/api/ab/guardrail":
                    self._send_json(HTTPStatus.OK, coordinator.evaluate_guardrails(body))
                elif path == "/api/ab/trip":
                    self._send_json(HTTPStatus.OK, coordinator.trip_breaker(body))
                elif path == "/api/exp/publish":
                    self._send_json(HTTPStatus.OK, coordinator.publish_config(body))
                elif path == "/api/exp/rollback":
                    self._send_json(HTTPStatus.OK, coordinator.rollback_config(body))
                elif path == "/api/eval/uplift":
                    self._send_json(HTTPStatus.OK, coordinator.evaluate_uplift(body))
                else:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": f"Unknown POST route: {path}", "code": "UNKNOWN_ROUTE"},
                    )
            except Exception as exc:
                self._handle_error(exc)

    return ThreadingHTTPServer((host, port), SheetmetalRequestHandler)


def main() -> None:
    parser = argparse.ArgumentParser(description="Sheetmetal laser-bending A/B HTTP API server")
    parser.add_argument("--host", default=os.environ.get("SHEETMETAL_AB_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("SHEETMETAL_AB_PORT", "8000")))
    parser.add_argument("--db", default=os.environ.get("SHEETMETAL_AB_DB"))
    parser.add_argument("--policy", default=os.environ.get("SHEETMETAL_AB_POLICY"))
    parser.add_argument("--seed", default=os.environ.get("SHEETMETAL_AB_SEED"))
    args = parser.parse_args()

    coordinator = SheetmetalBidCoordinator(db_path=args.db, policy_path=args.policy, seed_path=args.seed)
    server = create_http_server(coordinator, host=args.host, port=args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
