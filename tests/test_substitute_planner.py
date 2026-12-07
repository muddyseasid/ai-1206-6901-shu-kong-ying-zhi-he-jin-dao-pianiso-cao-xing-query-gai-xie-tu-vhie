"""Unit tests for the substitute_planner module and receipt cache dimension binding."""

from __future__ import annotations

import json
import math
import tempfile
import unittest
from pathlib import Path

from carbide_insert_query.carbide_logit_cal import CalibrationConfig, CarbideLogitCalService
from carbide_insert_query.coating_compat_gate import CoatingCompatGateService
from carbide_insert_query.coating_compat_gate.service import normalize_workpiece_group
from carbide_insert_query.insert_audit_log import AuditDecisionStatus, InsertAuditLogService
from carbide_insert_query.substitute_planner import (
    SubstituteOutcome,
    SubstitutePlannerConfig,
    SubstitutePlannerService,
)
from carbide_insert_query.tool_edition_vault import EditionChangeEvent
from carbide_insert_query.wal_store import WALConnectionManager

SEED_PROFILES = {
    "GC4325": {
        "coating_class": "THICK_CVD",
        "substrate": "WC-Co梯度硬质合金",
        "toughness_index": 0.58,
        "recommended_materials": ["ISO-P", "ISO-K"],
        "safe_fallback": "GC1125",
    },
    "YBC251": {
        "coating_class": "THICK_CVD",
        "recommended_materials": ["ISO-P"],
        "safe_fallback": "GC1125",
    },
    "GC1125": {
        "coating_class": "PVD_ALTIN",
        "substrate": "超细晶韧性硬质合金",
        "toughness_index": 0.88,
        "recommended_materials": ["ISO-M", "ISO-S", "ISO-P"],
        "safe_fallback": "GC1125",
    },
    "KC5010": {
        "coating_class": "PVD_ALTIN",
        "substrate": "细晶硬质合金",
        "toughness_index": 0.82,
        "recommended_materials": ["ISO-S", "ISO-M", "ISO-H"],
        "safe_fallback": "GC1125",
    },
    "CC650": {
        "coating_class": "CERAMIC",
        "substrate": "Al2O3-TiC混合陶瓷",
        "toughness_index": 0.22,
        "recommended_materials": ["ISO-K", "ISO-H"],
        "safe_fallback": "KC5010",
    },
    "TN60": {
        "coating_class": "CERMET",
        "substrate": "TiCN-Ni金属陶瓷",
        "toughness_index": 0.34,
        "recommended_materials": ["ISO-P"],
        "safe_fallback": "GC1125",
    },
}

SEED_WINDOWS = [
    {
        "rule_id": "gw-ceramic-interrupted-block",
        "coating_class": "CERAMIC",
        "cut_mode": "INTERRUPTED",
        "action": "BLOCK",
        "replacement_grade": "GC1125",
        "reason_code": "BRITTLE_CERAMIC_INTERRUPTED",
        "start_utc": "2026-01-01T00:00:00Z",
        "end_utc": "2027-01-01T00:00:00Z",
    },
    {
        "rule_id": "gw-cermet-interrupted-block",
        "coating_class": "CERMET",
        "cut_mode": "INTERRUPTED",
        "action": "BLOCK",
        "replacement_grade": "GC1125",
        "reason_code": "BRITTLE_CERMET_INTERRUPTED",
        "start_utc": "2026-01-01T00:00:00Z",
        "end_utc": "2027-01-01T00:00:00Z",
    },
    {
        "rule_id": "gw-thick-cvd-heavy-impact",
        "coating_class": "THICK_CVD",
        "cut_mode": "HEAVY_INTERRUPTED",
        "action": "BLOCK",
        "replacement_grade": "GC1125",
        "reason_code": "THICK_CVD_SPALLING_RISK",
        "start_utc": "2026-01-01T00:00:00Z",
        "end_utc": "2027-01-01T00:00:00Z",
    },
]

EVAL_T = "2026-06-15T12:00:00Z"
HASH = "cfg-sub-test"


class TestSubstitutePlanner(unittest.TestCase):
    def setUp(self) -> None:
        self.cal = CarbideLogitCalService(CalibrationConfig())
        self.gate = CoatingCompatGateService()
        self.planner = SubstitutePlannerService(SubstitutePlannerConfig())

    def _plan(self, logits, *, mode="INTERRUPTED", wp="ISO-P", when=EVAL_T,
              profiles=None, windows=None, config=None):
        cal_result = self.cal.calibrate_candidates(logits)
        gates = self.gate.evaluate_many(
            grades_by_candidate={k: k.split("::", 1)[-1] for k in logits},
            cut_mode=mode,
            eval_time=when,
            grade_profiles=profiles if profiles is not None else SEED_PROFILES,
            raw_windows=windows if windows is not None else SEED_WINDOWS,
            config_hash=HASH,
            workpiece_group=wp,
        )
        planner = self.planner if config is None else SubstitutePlannerService(config)
        return planner.build_plan(
            cal_result=cal_result,
            logits=logits,
            gate_results=gates,
            grade_profiles=profiles if profiles is not None else SEED_PROFILES,
            workpiece_group=wp,
            cut_mode=mode,
            eval_time_utc=when,
            config_hash=HASH,
        ), cal_result

    def test_headline_cermet_block_ranks_material_matching_gc1125_with_original_prob(self):
        logits = {
            "DNMG150608::TN60": 480.0,
            "DNMG150608::GC1125": 476.5,
            "DNMG150608::KC5010": 472.0,
        }
        plan, cal = self._plan(logits, wp="ISO-P", when="2026-07-01T00:00:00Z")
        self.assertEqual(plan.outcome, SubstituteOutcome.RANKED_SUBSTITUTES)
        self.assertTrue(plan.interception_triggered)
        self.assertEqual([i.grade for i in plan.recommendations], ["GC1125"])
        item = plan.recommendations[0]
        # Confidence must stay the original full-set probability (~0.0694),
        # NOT the renormalized survivor probability (~0.966).
        self.assertAlmostEqual(
            item.calibrated_probability,
            cal.probabilities["DNMG150608::GC1125"],
            places=12,
        )
        self.assertLess(item.calibrated_probability, 0.2)
        self.assertEqual(item.material_match, True)
        self.assertEqual(item.gate_action, "ALLOW")
        self.assertIn("MATERIAL_MATCH:ISO-P", item.selection_reasons)
        self.assertEqual(
            item.probability_basis,
            "FULL_CANDIDATE_TEMPERATURE_SOFTMAX_NOT_RENORMALIZED",
        )
        # Trigger basis points at the blocked leader with its rule.
        self.assertEqual(plan.trigger["grade"], "TN60")
        self.assertEqual(plan.trigger["matched_rule_id"], "gw-cermet-interrupted-block")
        stages = {e.grade: e.exclusion_stage for e in plan.excluded}
        self.assertEqual(stages["TN60"], "SAFETY_GATE")
        self.assertEqual(stages["KC5010"], "MATERIAL_MISMATCH")
        # Receipt dict is fully JSON serializable and carries both list aliases.
        blob = json.dumps(plan.to_dict(), ensure_ascii=False)
        self.assertIn("RANKED_SUBSTITUTES", blob)
        self.assertEqual(
            plan.to_dict()["ranked_substitutes"], plan.to_dict()["recommendations"]
        )

    def test_every_high_risk_grade_is_removed_from_available_positions(self):
        logits = {
            "Q::CC650": 500.0,   # CERAMIC
            "Q::TN60": 499.0,    # CERMET
            "Q::GC4325": 498.0,  # THICK_CVD (intrinsic block in INTERRUPTED)
            "Q::YBC251": 497.0,  # THICK_CVD
            "Q::GC1125": 490.0,  # PVD_ALTIN, ISO-P match
            "Q::KC5010": 489.0,  # PVD_ALTIN but no ISO-P
        }
        plan, _ = self._plan(logits, wp="ISO-P")
        self.assertEqual(plan.outcome, SubstituteOutcome.RANKED_SUBSTITUTES)
        self.assertEqual([i.grade for i in plan.recommendations], ["GC1125"])
        available_classes = {i.coating_class for i in plan.recommendations}
        self.assertNotIn("CERAMIC", available_classes)
        self.assertNotIn("CERMET", available_classes)
        self.assertNotIn("THICK_CVD", available_classes)
        blocked = [e for e in plan.excluded if e.exclusion_stage == "SAFETY_GATE"]
        self.assertEqual(
            {e.grade for e in blocked}, {"CC650", "TN60", "GC4325", "YBC251"}
        )
        self.assertTrue(all(e.gate_blocked for e in blocked))

    def test_heavy_interrupted_thick_cvd_rule_blocks_and_filters(self):
        logits = {"Q::GC4325": 9.0, "Q::GC1125": 4.0}
        plan, _ = self._plan(logits, mode="HEAVY_INTERRUPTED", wp="ISO-P")
        self.assertEqual([i.grade for i in plan.recommendations], ["GC1125"])
        trigger = plan.trigger
        self.assertEqual(trigger["grade"], "GC4325")
        self.assertEqual(trigger["matched_rule_id"], "gw-thick-cvd-heavy-impact")
        self.assertEqual(trigger["reason_code"], "THICK_CVD_SPALLING_RISK")

    def test_iso_k_cast_iron_without_matching_safe_grade_rejects(self):
        logits = {
            "WNMG::CC650": 5.1,
            "WNMG::GC1125": 2.3,
            "WNMG::KC5010": 1.8,
        }
        plan, _ = self._plan(logits, wp="ISO-K")
        self.assertEqual(plan.outcome, SubstituteOutcome.REJECTED_NO_SAFE_MATCH)
        self.assertEqual(plan.recommendations, ())
        self.assertIsNotNone(plan.rejection)
        self.assertEqual(
            plan.rejection.reason_code, "NO_MATERIAL_MATCHING_SAFE_GRADE"
        )
        self.assertEqual(plan.rejection.material_matching_safe_candidates, 0)
        mismatch = [e for e in plan.excluded if e.exclusion_stage == "MATERIAL_MISMATCH"]
        self.assertEqual({e.grade for e in mismatch}, {"GC1125", "KC5010"})
        safety = [e for e in plan.excluded if e.exclusion_stage == "SAFETY_GATE"]
        self.assertEqual([e.grade for e in safety], ["CC650"])

    def test_all_candidates_blocked_yields_all_blocked_rejection(self):
        # Only brittle candidates in the pool, all blocked in interrupted mode.
        logits = {"Q::CC650": 4.0, "Q::TN60": 3.0}
        plan, _ = self._plan(logits, wp="ISO-P")
        self.assertEqual(plan.outcome, SubstituteOutcome.REJECTED_NO_SAFE_MATCH)
        self.assertEqual(
            plan.rejection.reason_code, "ALL_CANDIDATES_BLOCKED_BY_BRITTLE_GATE"
        )
        self.assertEqual(plan.counts["safety_blocked"], 2)

    def test_sparse_and_flat_ood_noise_is_rejected_even_with_few_candidates(self):
        # Single extreme-negative candidate: free-energy OOD with n=1.
        plan_one, cal_one = self._plan({"Q::GC1125": -500.0}, wp="ISO-P")
        self.assertTrue(cal_one.is_ood)
        self.assertEqual(plan_one.outcome, SubstituteOutcome.REJECTED_OOD)
        self.assertEqual(plan_one.recommendations, ())
        self.assertEqual(plan_one.excluded[0].exclusion_stage, "OOD")
        self.assertEqual(plan_one.rejection.reason_code, "REJECTED_OOD_DISTRIBUTION_NOISE")

        # Two close flat logits: high free energy + low confidence.
        plan_flat, cal_flat = self._plan({"A": 0.2, "B": 0.19}, mode="CONTINUOUS", wp=None)
        self.assertTrue(cal_flat.is_ood)
        self.assertEqual(plan_flat.outcome, SubstituteOutcome.REJECTED_OOD)
        self.assertEqual(plan_flat.recommendations, ())

        # Sparse negative-ish interrupted pair still OOD before substitution.
        plan_sparse, _ = self._plan(
            {"Q::CC650": -3.1, "Q::GC1125": -3.0}, wp="ISO-P"
        )
        self.assertEqual(plan_sparse.outcome, SubstituteOutcome.REJECTED_OOD)

    def test_extreme_positive_logits_do_not_overflow_or_become_inflated(self):
        logits = {"Q::TN60": 800.0, "Q::GC1125": 796.0, "Q::KC5010": 790.0}
        plan, cal = self._plan(logits, wp="ISO-P")
        self.assertEqual(plan.outcome, SubstituteOutcome.RANKED_SUBSTITUTES)
        rec = plan.recommendations[0]
        self.assertEqual(rec.grade, "GC1125")
        self.assertTrue(
            all(math.isfinite(i.calibrated_probability) for i in plan.recommendations)
        )
        # Original probability is the stable full-set value; a naive survivor
        # re-softmax would push GC1125 close to 1.0.
        self.assertAlmostEqual(
            rec.calibrated_probability, cal.probabilities["Q::GC1125"], places=12
        )
        self.assertLess(rec.calibrated_probability, 0.5)
        # The whole receipt must serialize without OverflowError/NaN tokens.
        encoded = json.dumps(plan.to_dict(), allow_nan=False)
        self.assertTrue(encoded)

    def test_unspecified_workpiece_is_unverified_not_fabricated_match(self):
        logits = {"Q::CC650": 5.0, "Q::GC1125": 2.0}
        plan, _ = self._plan(logits, wp=None)
        self.assertEqual([i.grade for i in plan.recommendations], ["GC1125"])
        self.assertIsNone(plan.recommendations[0].material_match)
        self.assertIn("MATERIAL_UNVERIFIED:WORKPIECE_GROUP_UNSPECIFIED",
                      plan.recommendations[0].selection_reasons)

    def test_max_recommendations_cap_records_rank_limit_exclusions(self):
        logits = {
            "Q::GC1125": 5.0,
            "Q::KC5010": 4.0,
            "Q::GC4325": 3.0,  # CONTINUOUS mode -> gate safe
        }
        config = SubstitutePlannerConfig(max_recommendations=1)
        # Unspecified workpiece -> material conformance unverified, so all
        # three gate-safe candidates reach the ranking cap.
        plan, _ = self._plan(logits, mode="CONTINUOUS", wp=None, config=config)
        self.assertEqual(len(plan.recommendations), 1)
        self.assertEqual(plan.recommendations[0].grade, "GC1125")
        capped = [e for e in plan.excluded if e.exclusion_stage == "RANK_LIMIT"]
        self.assertEqual([e.grade for e in capped], ["KC5010", "GC4325"])


class TestWorkpieceNormalization(unittest.TestCase):
    def test_explicit_iso_codes_and_offsets(self):
        self.assertEqual(normalize_workpiece_group("ISO-P"), "ISO-P")
        self.assertEqual(normalize_workpiece_group("iso-m"), "ISO-M")
        self.assertEqual(normalize_workpiece_group("ISO_P"), "ISO-P")
        self.assertEqual(normalize_workpiece_group(" ISO-K "), "ISO-K")
        self.assertEqual(normalize_workpiece_group("P"), "ISO-P")
        self.assertEqual(normalize_workpiece_group("UNKNOWN"), "")
        self.assertEqual(normalize_workpiece_group(None), "")

    def test_shop_floor_material_aliases(self):
        self.assertEqual(normalize_workpiece_group("45号钢"), "ISO-P")
        self.assertEqual(normalize_workpiece_group("45#钢"), "ISO-P")
        self.assertEqual(normalize_workpiece_group("铸铁"), "ISO-K")
        self.assertEqual(normalize_workpiece_group("球墨铸铁"), "ISO-K")
        self.assertEqual(normalize_workpiece_group("不锈钢"), "ISO-M")
        self.assertEqual(normalize_workpiece_group("钛合金"), "ISO-S")
        self.assertEqual(normalize_workpiece_group("铝合金"), "ISO-N")
        self.assertEqual(normalize_workpiece_group("淬硬钢"), "ISO-H")

    def test_query_text_fallback_and_unknown_passthrough(self):
        self.assertEqual(
            normalize_workpiece_group(None, "黑陶瓷 断续切削 铸铁"), "ISO-K"
        )
        # Explicit structured value is authoritative over query text.
        self.assertEqual(
            normalize_workpiece_group("ISO-P", "铸铁 断续"), "ISO-P"
        )
        # Unmappable explicit value passes through upper-cased so strict
        # membership fails safely rather than matching a random group.
        self.assertEqual(normalize_workpiece_group("某种未知材质"), "某种未知材质")


class TestAuditReceiptDimensionCache(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.wal = WALConnectionManager(Path(self._tmp.name) / "audit_dim.sqlite3")
        self.audit = InsertAuditLogService(self.wal)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _record(self, *, eval_time="2026-06-15T00:00:00Z", wp="ISO-P",
                 h="hash-1", q="CNMG 金属陶瓷 断续"):
        return self.audit.record_receipt(
            request_id="r1", raw_query=q, cut_mode="INTERRUPTED", config_hash=h,
            decision_status=AuditDecisionStatus.BLOCKED_BRITTLE,
            blocked_reason="BRITTLE", payload={"substitute_plan": {"outcome": "X"}},
            eval_time_utc=eval_time, workpiece_group=wp,
        )

    def test_cache_hit_requires_matching_time_and_workpiece_dimensions(self):
        self._record()
        hit = self.audit.lookup_cached_receipt(
            "CNMG 金属陶瓷 断续", "INTERRUPTED", "hash-1",
            eval_time_utc="2026-06-15T08:00:00+08:00",  # == 2026-06-15T00:00:00Z
            workpiece_group="iso-p",
        )
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertTrue(hit.cache_hit)

        # Different instant after the policy window expired -> no reuse.
        self.assertIsNone(
            self.audit.lookup_cached_receipt(
                "CNMG 金属陶瓷 断续", "INTERRUPTED", "hash-1",
                eval_time_utc="2028-01-01T00:00:00Z", workpiece_group="ISO-P",
            )
        )
        # Different workpiece material -> no reuse.
        self.assertIsNone(
            self.audit.lookup_cached_receipt(
                "CNMG 金属陶瓷 断续", "INTERRUPTED", "hash-1",
                eval_time_utc="2026-06-15T00:00:00Z", workpiece_group="ISO-K",
            )
        )

    def test_legacy_three_argument_cache_contract_still_works(self):
        self.audit.record_receipt(
            request_id="r0", raw_query="legacy q", cut_mode="CONTINUOUS",
            config_hash="h-old", decision_status=AuditDecisionStatus.ALLOWED,
            blocked_reason="", payload={},
        )
        self.assertIsNotNone(
            self.audit.lookup_cached_receipt("legacy q", "CONTINUOUS", "h-old")
        )
        evicted = self.audit.on_edition_changed(
            EditionChangeEvent(
                old_config_hash="h-old", new_config_hash="h-new",
                active_edition_id="ed-2", active_version=2,
                reason="PUBLISH", emitted_at="2026-12-06T00:00:00Z",
            )
        )
        self.assertEqual(evicted, 1)
        self.assertEqual(self.audit.cache_size(), 0)


if __name__ == "__main__":
    unittest.main()
