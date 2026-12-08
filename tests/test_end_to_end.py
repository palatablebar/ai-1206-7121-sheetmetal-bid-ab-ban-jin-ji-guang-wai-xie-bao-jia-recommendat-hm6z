"""End-to-end integration tests covering Coordinator, CLI subcommands, and HTTP JSON API."""

from __future__ import annotations

from contextlib import redirect_stdout
from copy import deepcopy
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from sheetmetal_bid_ab.bid_coordinator import SheetmetalBidCoordinator
from sheetmetal_bid_ab.cli import main as cli_main
from sheetmetal_bid_ab.server import create_http_server


class TestEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "e2e.sqlite3"
        self.coordinator = SheetmetalBidCoordinator(db_path=self.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_demo_and_degraded_workflows_with_atomic_export(self) -> None:
        demo_export = Path(self.tmp.name) / "demo_ledger.json"
        demo_res = self.coordinator.run_demo(export_ledger_path=demo_export)
        self.assertEqual(demo_res["mode"], "demo")
        self.assertEqual(demo_res["assignment_summary"]["total_requests"], 8)
        self.assertTrue(demo_res["offline_eval"]["overall_passed"])
        self.assertTrue(demo_export.is_file())

        deg_export = Path(self.tmp.name) / "degraded_ledger.json"
        deg_res = self.coordinator.run_degraded(export_ledger_path=deg_export)
        self.assertEqual(deg_res["mode"], "degraded")
        self.assertTrue(deg_res["guardrail_and_auto_trip"]["breaker_evaluation"]["should_trip"])
        self.assertTrue(deg_res["stale_version_rejected"])
        self.assertTrue(deg_res["ood_eval"]["all_matched"])
        self.assertTrue(deg_res["empty_zero_distinction"]["distinct_semantics_verified"])
        self.assertEqual(deg_res["rollback_result"]["snapshot"]["breaker_state"], "ROLLED_BACK")
        self.assertTrue(deg_res["ledger_summary"]["chain_valid"])

    def test_cli_all_five_subcommands_exit_zero(self) -> None:
        cli_db = Path(self.tmp.name) / "cli.sqlite3"
        for argv in (
            ["--db", str(cli_db), "demo"],
            ["--db", str(cli_db), "degraded"],
            ["--db", str(cli_db), "assign", "--material", "SUS304", "--thickness-mm", "2.0", "--it-grade", "IT8", "--lead-days", "5"],
            ["--db", str(cli_db), "breaker"],
            ["--db", str(cli_db), "eval"],
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = cli_main(argv)
            self.assertEqual(code, 0, f"CLI failed for argv={argv}")
            self.assertIn("{", buf.getvalue())

    def test_http_server_routes_happy_path_and_invalid_400_and_stale_409(self) -> None:
        server = create_http_server(self.coordinator, host="127.0.0.1", port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def call_api(method: str, path: str, body: dict | bytes | None = None) -> tuple[int, dict]:
            url = f"http://127.0.0.1:{port}{path}"
            data = None
            headers = {}
            if isinstance(body, dict):
                data = json.dumps(body).encode("utf-8")
                headers["Content-Type"] = "application/json"
            elif isinstance(body, bytes):
                data = body
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as err:
                return err.code, json.loads(err.read().decode("utf-8"))

        try:
            st, health = call_api("GET", "/healthz")
            self.assertEqual(st, 200)
            self.assertEqual(health["status"], "ok")

            st, routes = call_api("GET", "/routes")
            self.assertEqual(st, 200)
            paths = {r["path"] for r in routes["routes"]}
            self.assertIn("/api/ab/assign", paths)
            self.assertIn("/api/ledger/chain", paths)

            st, assign_out = call_api(
                "POST",
                "/api/ab/assign",
                {
                    "rfq_id": "RFQ-HTTP-1",
                    "buyer_id": "BUYER-HTTP-1",
                    "material": "AL5052",
                    "thickness_mm": 3.0,
                    "it_grade": "IT9",
                    "lead_days": 6,
                },
            )
            self.assertEqual(st, 200)
            self.assertEqual(assign_out["total_requests"], 1)

            st, guard_out = call_api(
                "POST",
                "/api/ab/guardrail",
                {
                    "bucket_metrics": {
                        "control_quote": {"sample_count": 60, "first_article_defect_rates": [0.012], "delivery_breach_count": 1},
                        "treat_nest_opt": {"sample_count": 40, "first_article_defect_rates": [0.081], "delivery_breach_count": 0},
                    },
                    "auto_trip": True,
                },
            )
            self.assertEqual(st, 200)
            self.assertTrue(guard_out["breaker_evaluation"]["should_trip"])
            self.assertEqual(guard_out["auto_trip_mutation"]["snapshot"]["breaker_state"], "TRIPPED")

            st, exp_state = call_api("GET", "/api/exp/state")
            self.assertEqual(st, 200)
            cur_ver = exp_state["snapshot"]["active_version"]

            # Stale version conflict -> 409 JSON
            st, stale_resp = call_api(
                "POST",
                "/api/exp/publish",
                {"expected_version": 1, "policy": exp_state["snapshot"]["policy"], "seed": exp_state["snapshot"]["seed"]},
            )
            self.assertEqual(st, 409)
            self.assertEqual(stale_resp["code"], "STALE_VERSION_CONFLICT")

            # Valid publish then rollback
            updated_policy = deepcopy(exp_state["snapshot"]["policy"])
            updated_policy["guardrail"]["max_first_article_defect_rate"] = 0.03
            st, pub_resp = call_api(
                "POST",
                "/api/exp/publish",
                {"expected_version": cur_ver, "policy": updated_policy, "seed": exp_state["snapshot"]["seed"]},
            )
            self.assertEqual(st, 200)
            next_ver = pub_resp["snapshot"]["active_version"]

            st, trip_resp = call_api("POST", "/api/ab/trip", {"expected_version": next_ver, "reason": "manual check"})
            self.assertEqual(st, 200)
            rb_ver = trip_resp["snapshot"]["active_version"]

            st, rb_resp = call_api("POST", "/api/exp/rollback", {"expected_version": rb_ver, "target_version": 1})
            self.assertEqual(st, 200)
            self.assertEqual(rb_resp["snapshot"]["breaker_state"], "ROLLED_BACK")

            st, uplift_resp = call_api(
                "POST",
                "/api/eval/uplift",
                {
                    "bucket_observations": {
                        "control_quote": {"sample_count": 50, "adopted_count": 20, "first_article_defect_rates": [0.01]},
                        "treat_empty": {"sample_count": 0, "adopted_count": 0, "first_article_defect_rates": []},
                    }
                },
            )
            self.assertEqual(st, 200)
            self.assertEqual(uplift_resp["uplift"]["empty_bucket_count"], 1)

            st, ledger_resp = call_api("GET", "/api/ledger/chain")
            self.assertEqual(st, 200)
            self.assertTrue(ledger_resp["chain_valid"])

            # Invalid JSON & invalid domain request & unknown route -> HTTP 400 JSON
            st_bad_json, err1 = call_api("POST", "/api/ab/assign", b"{bad-json")
            self.assertEqual(st_bad_json, 400)
            self.assertIn("error", err1)

            st_bad_rfq, err2 = call_api(
                "POST",
                "/api/ab/assign",
                {"rfq_id": "R-BAD", "buyer_id": "B-1", "material": "UNKNOWN_MAT", "thickness_mm": -2, "it_grade": "IT8", "lead_days": 5},
            )
            self.assertEqual(st_bad_rfq, 400)
            self.assertIn("error", err2)

            st_unknown, err3 = call_api("GET", "/api/nonexistent")
            self.assertEqual(st_unknown, 400)
            self.assertEqual(err3["code"], "UNKNOWN_ROUTE")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
