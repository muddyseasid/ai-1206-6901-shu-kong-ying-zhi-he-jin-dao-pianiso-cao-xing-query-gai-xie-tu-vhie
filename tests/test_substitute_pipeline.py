"""End-to-end acceptance tests for interrupted-cutting substitute ranking/rejection.

These tests lock the task's operational invariants through
``CarbideQueryPipeline.process_query`` (and the HTTP router where relevant):

* blocked leading brittle grade no longer causes a whole-order miss -- the
  receipt carries a ranked, material-conforming substitute list or an explicit
  rejection with rationale;
* once the brittle interception fires, no high-risk grade remains available;
* substitutes must match the workpiece material;
* a receipt cached under an expired policy window / different material is not
  reused;
* sparse OOD noise is still rejected; extreme scores never overflow into a
  recommendation;
* the historical top-level ``decision_status`` contract stays stable.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from carbide_insert_query.pipeline import CarbideQueryPipeline
from carbide_insert_query.server import CarbideRouter

SAMPLE_QUERIES = json.loads(
    (Path(__file__).resolve().parents[1] / "sample_data" / "machinist_queries_dirty.json")
    .read_text(encoding="utf-8")
)["queries"]


def _sample(qid: str) -> dict:
    return next(q for q in SAMPLE_QUERIES if q["request_id"] == qid)


class TestSubstituteReceiptPipeline(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.pipeline = CarbideQueryPipeline(db_path=self.tmp_path / "sub_e2e.sqlite3")
        self.router = CarbideRouter(self.pipeline)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_sample(self, qid: str, **overrides):
        q = _sample(qid)
        params = dict(
            raw_query=q["raw_query"],
            cut_mode=q["cut_mode"],
            workpiece_group=q["workpiece_group"],
            request_id=q["request_id"],
            eval_time_utc=q["eval_time_utc"],
            candidate_logits=q["candidate_logits"],
        )
        params.update(overrides)
        return self.pipeline.process_query(**params)

    def test_req_dirty_003_cermet_leader_blocked_yields_ranked_gc1125_receipt(self):
        out = self._run_sample("req-dirty-003")
        # Back-compat: the immutable top-level verdict remains the brittle block.
        self.assertEqual(out["decision_status"], "BLOCKED_BRITTLE")
        self.assertEqual(out["blocked_reason"], "BRITTLE_CERMET_INTERRUPTED")
        # New receipt contract: ranked usable substitutes with basis.
        plan = out["substitute_plan"]
        self.assertEqual(plan["schema"], "substitute_plan/v1")
        self.assertEqual(plan["outcome"], "RANKED_SUBSTITUTES")
        self.assertTrue(plan["interception_triggered"])
        self.assertEqual(out["substitute_grades"], ["GC1125"])
        self.assertEqual([r["grade"] for r in plan["recommendations"]], ["GC1125"])

        rec = plan["recommendations"][0]
        self.assertEqual(rec["rank"], 1)
        self.assertEqual(rec["grade"], "GC1125")
        self.assertTrue(rec["material_match"])
        self.assertEqual(rec["coating_class"], "PVD_ALTIN")
        self.assertEqual(rec["gate_action"], "ALLOW")
        # Honest original confidence, not survivor-renormalized inflation.
        cal_prob = out["calibration"]["probabilities"]["DNMG150608::GC1125"]
        self.assertAlmostEqual(rec["calibrated_probability"], cal_prob, places=7)
        self.assertLess(rec["calibrated_probability"], 0.2)
        self.assertIn("ORIGINAL_FULL_SET_PROBABILITY_ORDER", rec["selection_reasons"])
        # The blocked ceramic/cermet and the material-mismatching PVD are both
        # accounted for in the exclusion ledger with explicit stages/reasons.
        by_grade = {e["grade"]: e for e in plan["excluded"]}
        self.assertEqual(by_grade["TN60"]["exclusion_stage"], "SAFETY_GATE")
        self.assertEqual(by_grade["TN60"]["reason_code"], "BRITTLE_CERMET_INTERRUPTED")
        self.assertTrue(by_grade["TN60"]["gate_blocked"])
        self.assertEqual(by_grade["KC5010"]["exclusion_stage"], "MATERIAL_MISMATCH")
        # The audit receipt persisted the full plan payload (hash-chained).
        receipts = self.pipeline.audit_log.list_receipts(limit=5)
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0].decision_status.value, "BLOCKED_BRITTLE")
        self.assertEqual(
            receipts[0].payload["substitute_plan"]["outcome"], "RANKED_SUBSTITUTES"
        )
        self.assertTrue(self.pipeline.audit_log.verify_chain().valid)

    def test_req_dirty_002_ceramic_iso_k_has_no_matching_safe_substitute_rejects(self):
        out = self._run_sample("req-dirty-002")
        self.assertEqual(out["decision_status"], "BLOCKED_BRITTLE")
        # The gate's policy-designated replacement hint stays GC1125 ...
        self.assertEqual(
            out["coating_gate"]["safe_replacement_grade"], "GC1125"
        )
        plan = out["substitute_plan"]
        # ... but GC1125/KC5010 do not list ISO-K, so material hard filter
        # leaves zero available slots -> explicit rejection, not a forced pick.
        self.assertEqual(plan["outcome"], "REJECTED_NO_SAFE_MATCH")
        self.assertEqual(out["substitute_grades"], [])
        self.assertEqual(plan["recommendations"], [])
        self.assertEqual(
            plan["rejection"]["reason_code"], "NO_MATERIAL_MATCHING_SAFE_GRADE"
        )
        self.assertIn("工件材质", plan["rejection"]["message"])
        stages = {(e["grade"], e["exclusion_stage"]) for e in plan["excluded"]}
        self.assertIn(("CC650", "SAFETY_GATE"), stages)
        self.assertIn(("GC1125", "MATERIAL_MISMATCH"), stages)
        self.assertIn(("KC5010", "MATERIAL_MISMATCH"), stages)

    def test_all_brittle_candidates_are_kept_out_of_available_positions(self):
        # Strong margins keep the query in-distribution (top calibrated
        # probability >= 0.36); the point of this case is the safety filter.
        out = self.pipeline.process_query(
            raw_query="DNMG150608 陶瓷 金属陶瓷 厚涂层 断续切削 钢件",
            cut_mode="INTERRUPTED",
            workpiece_group="ISO-P",
            request_id="inv-safe-1",
            eval_time_utc="2026-06-15T00:00:00Z",
            candidate_logits={
                "Q::CC650": 500.0,
                "Q::TN60": 499.0,
                "Q::GC4325": 498.0,
                "Q::YBC251": 497.0,
                "Q::GC1125": 490.0,
                "Q::KC5010": 489.0,
            },
        )
        plan = out["substitute_plan"]
        self.assertEqual(plan["outcome"], "RANKED_SUBSTITUTES")
        grades = out["substitute_grades"]
        # Only GC1125 is both gate-safe and ISO-P conforming.
        self.assertEqual(grades, ["GC1125"])
        for rec in plan["recommendations"]:
            self.assertNotIn(
                rec["coating_class"], {"CERAMIC", "CERMET", "THICK_CVD", "CBN"}
            )
        safety_excluded = [
            e for e in plan["excluded"] if e["exclusion_stage"] == "SAFETY_GATE"
        ]
        self.assertGreaterEqual(len(safety_excluded), 4)
        self.assertTrue(all(e["gate_blocked"] for e in safety_excluded))
        # The response must be plain JSON data (receipt export/API boundary).
        json.dumps(out, ensure_ascii=False)

    def test_expired_policy_window_never_reuses_old_receipt(self):
        query = "DNMG150608 金属陶瓷 断续切削 45号钢"
        logits = {
            "DNMG150608::TN60": 480.0,
            "DNMG150608::GC1125": 476.5,
            "DNMG150608::KC5010": 472.0,
        }
        t_active = "2026-06-15T00:00:00Z"   # inside seed windows [2026-01-01, 2027-01-01)
        t_expired = "2028-01-01T00:00:00Z"  # all seed release/block windows ended

        first = self.pipeline.process_query(
            raw_query=query, cut_mode="INTERRUPTED", workpiece_group="ISO-P",
            request_id="cache-exp-a", eval_time_utc=t_active,
            candidate_logits=logits,
        )
        self.assertFalse(first["receipt_cache_hit"])
        self.assertEqual(first["coating_gate"]["matched_rule_id"],
                         "gw-cermet-interrupted-block")

        # Same context without explicit logits -> the dimension-bound receipt hits.
        repeat = self.pipeline.process_query(
            raw_query=query, cut_mode="INTERRUPTED", workpiece_group="ISO-P",
            request_id="cache-exp-b", eval_time_utc=t_active,
        )
        self.assertTrue(repeat["receipt_cache_hit"])
        self.assertEqual(repeat["substitute_outcome"], "RANKED_SUBSTITUTES")

        # Same query but an evaluation instant after the windows expired: the
        # old receipt must not be reused; the gate re-evaluates (intrinsic
        # brittle fallback still blocks TN60) and a fresh receipt is written.
        after_expiry = self.pipeline.process_query(
            raw_query=query, cut_mode="INTERRUPTED", workpiece_group="ISO-P",
            request_id="cache-exp-c", eval_time_utc=t_expired,
        )
        self.assertFalse(after_expiry["receipt_cache_hit"])
        self.assertIsNone(after_expiry["coating_gate"]["matched_rule_id"])
        self.assertEqual(
            after_expiry["blocked_reason"], "INTRINSIC_BRITTLE_CERMET_IN_INTERRUPTED"
        )
        self.assertEqual(after_expiry["substitute_grades"], ["GC1125"])

        # A later identical call at the expired instant now hits the fresh receipt.
        after_expiry_repeat = self.pipeline.process_query(
            raw_query=query, cut_mode="INTERRUPTED", workpiece_group="ISO-P",
            request_id="cache-exp-d", eval_time_utc=t_expired,
        )
        self.assertTrue(after_expiry_repeat["receipt_cache_hit"])

        # Same active instant but a different workpiece material is a different
        # receipt context and must recompute into the material rejection.
        other_material = self.pipeline.process_query(
            raw_query=query, cut_mode="INTERRUPTED", workpiece_group="ISO-K",
            request_id="cache-exp-e", eval_time_utc=t_active,
        )
        self.assertFalse(other_material["receipt_cache_hit"])
        self.assertEqual(
            other_material["substitute_outcome"], "REJECTED_NO_SAFE_MATCH"
        )

    def test_sparse_ood_noise_rejects_even_with_single_candidate(self):
        out = self.pipeline.process_query(
            raw_query="家用厨房菜刀 磨刀石 砧板",
            cut_mode="CONTINUOUS",
            workpiece_group="UNKNOWN",
            request_id="sparse-ood-1",
            eval_time_utc="2026-08-20T14:05:00Z",
            candidate_logits={"CNMG120408-PM::GC1125": -500.0},
        )
        self.assertEqual(out["decision_status"], "REJECTED_OOD")
        self.assertEqual(out["substitute_outcome"], "REJECTED_OOD")
        self.assertEqual(out["substitute_grades"], [])
        self.assertEqual(out["substitute_plan"]["recommendations"], [])
        self.assertEqual(
            out["substitute_plan"]["rejection"]["reason_code"],
            "REJECTED_OOD_DISTRIBUTION_NOISE",
        )

    def test_extreme_scores_stay_numeric_and_do_not_become_recommendations(self):
        out = self.pipeline.process_query(
            raw_query="DCMT11T304-MF 紫皮 不锈钢精车槽",
            cut_mode="CONTINUOUS",
            workpiece_group="ISO-M",
            request_id="extreme-1",
            eval_time_utc="2026-08-20T14:00:00+08:00",
            candidate_logits={
                "DCMT11T304-MF::KC5010": 500.0,
                "DCMT11T304-MF::GC1125": 496.2,
                "DCMT11T304-MF::GC4325": 490.0,
            },
        )
        self.assertEqual(out["decision_status"], "ALLOWED")
        self.assertEqual(out["substitute_outcome"], "RANKED_SUBSTITUTES")
        # KC5010 and GC1125 match ISO-M; GC4325 (ISO-P/K) is material-excluded.
        self.assertEqual(out["substitute_grades"], ["KC5010", "GC1125"])
        for rec in out["substitute_plan"]["recommendations"]:
            self.assertGreaterEqual(rec["calibrated_probability"], 0.0)
            self.assertLessEqual(rec["calibrated_probability"], 1.0)
        json.dumps(out, allow_nan=False)

    def test_chinese_workpiece_alias_drives_material_filter(self):
        out = self.pipeline.process_query(
            raw_query="DNMG150608 金属陶瓷 断续切削 45号钢",
            cut_mode="INTERRUPTED",
            workpiece_group="45号钢",  # shop-floor carbon steel -> ISO-P
            request_id="wp-alias-1",
            eval_time_utc="2026-06-15T00:00:00Z",
            candidate_logits={
                "DNMG150608::TN60": 480.0,
                "DNMG150608::GC1125": 476.5,
                "DNMG150608::KC5010": 472.0,
            },
        )
        self.assertEqual(out["workpiece_group"], "ISO-P")
        self.assertEqual(out["substitute_grades"], ["GC1125"])

    def test_router_exposes_plan_and_rejects_non_finite_logits_with_400(self):
        code, resp = self.router.dispatch(
            "POST",
            "/api/query/rewrite",
            {
                "raw_query": "WNMG080408-MF 黑陶瓷 断续切削 铸铁",
                "cut_mode": "INTERRUPTED",
                "workpiece_group": "ISO-K",
                "eval_time_utc": "2026-06-15T12:00:00Z",
                "request_id": "router-sub-1",
                "candidate_logits": {
                    "WNMG080408-MF::CC650": 5.1,
                    "WNMG080408-MF::GC1125": 2.3,
                },
            },
        )
        self.assertEqual(code, 200)
        self.assertEqual(resp["decision_status"], "BLOCKED_BRITTLE")
        self.assertEqual(resp["substitute_outcome"], "REJECTED_NO_SAFE_MATCH")
        self.assertIn("substitute_plan", resp)
        self.assertIsInstance(resp["substitute_plan"]["excluded"], list)

        bad_code, bad_resp = self.router.dispatch(
            "POST",
            "/api/query/rewrite",
            {
                "raw_query": "CNMG120408-PM",
                "candidate_logits": {"Q::GC1125": float("nan")},
            },
        )
        self.assertEqual(bad_code, 400)
        self.assertEqual(bad_resp["error"], "VALIDATION_ERROR")

    def test_degraded_sample_suite_records_substitute_outcomes(self):
        report = self.pipeline.run_degraded_suite()
        outcomes = {q["request_id"]: q for q in report["query_outcomes"]}
        self.assertEqual(
            outcomes["req-dirty-002"]["substitute_outcome"],
            "REJECTED_NO_SAFE_MATCH",
        )
        self.assertEqual(
            outcomes["req-dirty-002"]["rejection_reason"],
            "NO_MATERIAL_MATCHING_SAFE_GRADE",
        )
        self.assertEqual(
            outcomes["req-dirty-003"]["substitute_outcome"],
            "RANKED_SUBSTITUTES",
        )
        self.assertEqual(outcomes["req-dirty-003"]["substitute_grades"], ["GC1125"])
        self.assertEqual(
            outcomes["req-ood-005"]["substitute_outcome"], "REJECTED_OOD"
        )


if __name__ == "__main__":
    unittest.main()
