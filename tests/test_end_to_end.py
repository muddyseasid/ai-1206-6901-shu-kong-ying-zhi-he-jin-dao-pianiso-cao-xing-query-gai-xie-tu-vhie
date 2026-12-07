"""End-to-end integration tests covering pipeline, HTTP router, CLI, and cross-module invalidation."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
import tempfile
import unittest
from pathlib import Path

from carbide_insert_query.cli import main as cli_main
from carbide_insert_query.pipeline import CarbideQueryPipeline
from carbide_insert_query.server import CarbideRouter


class TestEndToEndCarbidePipeline(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.db_path = self.tmp_path / "e2e_vault.sqlite3"
        self.pipeline = CarbideQueryPipeline(db_path=self.db_path)
        self.router = CarbideRouter(self.pipeline)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_full_rewrite_and_brittle_block_via_http_router(self) -> None:
        status_h, health = self.router.dispatch("GET", "/healthz")
        self.assertEqual(status_h, 200)
        self.assertEqual(health["status"], "ok")

        status_r, routes = self.router.dispatch("GET", "/routes")
        self.assertEqual(status_r, 200)
        self.assertGreaterEqual(len(routes["routes"]), 10)

        code_allow, resp_allow = self.router.dispatch(
            "POST",
            "/api/query/rewrite",
            {
                "raw_query": "ＣＮＭＧ１２０４０８-ＰＭ 通用半精槽 黄皮 钢件",
                "cut_mode": "CONTINUOUS",
                "workpiece_group": "ISO-P",
                "eval_time_utc": "2026-06-15T08:30:00+08:00",
                "request_id": "e2e-req-1",
            },
        )
        self.assertEqual(code_allow, 200)
        self.assertEqual(resp_allow["decision_status"], "ALLOWED")
        self.assertTrue(resp_allow["lexer"]["span_roundtrip_ok"])

        code_block, resp_block = self.router.dispatch(
            "POST",
            "/api/query/rewrite",
            {
                "raw_query": "\ufeffＷＮＭＧ\u200b０８０４０８-ＭＦ ⚙️ 黑陶瓷 断续切削",
                "cut_mode": "INTERRUPTED",
                "workpiece_group": "ISO-K",
                "eval_time_utc": "2026-06-15T12:00:00Z",
                "request_id": "e2e-req-2",
                "candidate_logits": {"WNMG080408-MF::CC650": 5.1, "WNMG080408-MF::GC1125": 2.0},
            },
        )
        self.assertEqual(code_block, 200)
        self.assertEqual(resp_block["decision_status"], "BLOCKED_BRITTLE")
        self.assertEqual(resp_block["coating_gate"]["safe_replacement_grade"], "GC1125")

    def test_cross_three_module_cache_invalidation_on_edition_publish_and_rollback(self) -> None:
        # Warm caches in grade_alias_dag, coating_compat_gate, and insert_audit_log
        first = self.pipeline.process_query(
            raw_query="CNMG120408-PM 黄皮",
            cut_mode="CONTINUOUS",
            workpiece_group="ISO-P",
            request_id="inv-req-1",
            eval_time_utc="2026-06-15T00:00:00Z",
        )
        self.assertFalse(first["receipt_cache_hit"])
        second = self.pipeline.process_query(
            raw_query="CNMG120408-PM 黄皮",
            cut_mode="CONTINUOUS",
            workpiece_group="ISO-P",
            request_id="inv-req-2",
            eval_time_utc="2026-06-15T00:00:00Z",
        )
        self.assertTrue(second["receipt_cache_hit"])
        self.assertGreater(self.pipeline.alias_dag.cache_size(), 0)
        self.assertGreater(self.pipeline.coating_gate.cache_size(), 0)
        self.assertGreater(self.pipeline.audit_log.cache_size(), 0)

        # Publish new edition via HTTP router -> must invalidate all 3 module caches
        sample_ed_path = self.pipeline.project_root / "sample_data" / "coating_editions_dirty.json"
        cyclic_payload = json.loads(sample_ed_path.read_text(encoding="utf-8"))["cyclic_edition"]
        pub_code, pub_resp = self.router.dispatch(
            "POST",
            "/api/editions/publish",
            {
                "edition_id": "ed-e2e-v2",
                "payload": cyclic_payload,
                "expected_version": 1,
                "description": "E2E cyclic dictionary publish",
                "activate": True,
            },
        )
        self.assertEqual(pub_code, 201)
        self.assertEqual(
            pub_resp["invalidation_event"]["notified_modules"],
            ["coating_compat_gate", "grade_alias_dag", "insert_audit_log"],
        )
        self.assertEqual(self.pipeline.alias_dag.cache_size(), 0)
        self.assertEqual(self.pipeline.coating_gate.cache_size(), 0)
        self.assertEqual(self.pipeline.audit_log.cache_size(), 0)

        # Stale version conflict returns HTTP 409
        stale_code, stale_resp = self.router.dispatch(
            "POST",
            "/api/editions/publish",
            {
                "edition_id": "ed-stale",
                "payload": cyclic_payload,
                "expected_version": 1,
            },
        )
        self.assertEqual(stale_code, 409)
        self.assertEqual(stale_resp["error"], "STALE_VERSION")

        # Subsequent query under v2 recomputes (cache miss) with new config_hash
        third = self.pipeline.process_query(
            raw_query="CNMG120408-PM 黄皮",
            cut_mode="CONTINUOUS",
            workpiece_group="ISO-P",
            request_id="inv-req-3",
            eval_time_utc="2026-06-15T00:00:00Z",
        )
        self.assertFalse(third["receipt_cache_hit"])
        self.assertNotEqual(third["config_hash"], first["config_hash"])

        # Roll back to v1 and verify config_hash restores and caches clear again
        rb_code, rb_resp = self.router.dispatch(
            "POST",
            "/api/editions/rollback",
            {
                "target_edition_id": "ed-2026-12-base",
                "expected_version": 2,
                "reason": "E2E_ROLLBACK_CHECK",
            },
        )
        self.assertEqual(rb_code, 200)
        self.assertEqual(rb_resp["state"]["active_config_hash"], first["config_hash"])
        self.assertEqual(self.pipeline.audit_log.cache_size(), 0)

    def test_audit_export_and_chain_verification_via_http_router(self) -> None:
        self.pipeline.process_query(
            "DCMT11T304-MF 紫皮",
            cut_mode="CONTINUOUS",
            eval_time_utc="2026-06-15T00:00:00Z",
        )
        export_file = self.tmp_path / "exported_audit.json"
        exp_code, exp_resp = self.router.dispatch(
            "POST", "/api/audit/export", {"output_path": str(export_file)}
        )
        self.assertEqual(exp_code, 200)
        self.assertTrue(Path(exp_resp["exported_path"]).is_file())

        list_code, list_resp = self.router.dispatch("GET", "/api/audit/receipts?limit=10")
        self.assertEqual(list_code, 200)
        self.assertTrue(list_resp["chain_verification"]["valid"])
        self.assertEqual(len(list_resp["receipts"]), 1)

    def test_demo_and_degraded_suites_execute_cleanly(self) -> None:
        demo_out = self.pipeline.run_demo_suite()
        self.assertTrue(demo_out["repeat_cache_hit"])
        self.assertTrue(demo_out["audit_chain_valid"])
        self.assertEqual(demo_out["eval_summary"]["overall_status"], "EVAL_OK")

        degraded_out = self.pipeline.run_degraded_suite()
        self.assertTrue(degraded_out["stale_version_rejected"])
        self.assertEqual(degraded_out["all_negative_eval_status"], "ALL_NEGATIVE_BUCKET")
        self.assertGreaterEqual(degraded_out["collapsed_cycle_count"], 1)
        self.assertGreaterEqual(len(degraded_out["overlapping_window_conflicts"]), 1)

    def test_cli_demo_degraded_and_eval_commands(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc_demo = cli_main(["demo"])
            rc_deg = cli_main(["degraded"])
            rc_rw = cli_main(
                [
                    "--db-path",
                    str(self.db_path),
                    "rewrite",
                    "--query",
                    "CNMG120408-PM 黄皮",
                    "--at",
                    "2026-06-15T00:00:00Z",
                ]
            )
            rc_eval = cli_main(["--db-path", str(self.db_path), "eval", "--k", "5"])
        self.assertEqual(rc_demo, 0)
        self.assertEqual(rc_deg, 0)
        self.assertEqual(rc_rw, 0)
        self.assertEqual(rc_eval, 0)
        self.assertIn("initial_query_outcome", buf.getvalue())

    def test_validation_errors_return_http_400_and_unknown_route_404(self) -> None:
        bad_lex_code, bad_lex = self.router.dispatch(
            "POST", "/api/query/rewrite", {"raw_query": "\u200b\ufeff"}
        )
        self.assertEqual(bad_lex_code, 400)
        self.assertEqual(bad_lex["error"], "VALIDATION_ERROR")

        bad_geo_code, _ = self.router.dispatch(
            "POST", "/api/geometry/normalize", {"iso_code": "INVALID"}
        )
        self.assertEqual(bad_geo_code, 400)

        not_found_code, _ = self.router.dispatch("GET", "/api/unknown/endpoint")
        self.assertEqual(not_found_code, 404)


if __name__ == "__main__":
    unittest.main()
