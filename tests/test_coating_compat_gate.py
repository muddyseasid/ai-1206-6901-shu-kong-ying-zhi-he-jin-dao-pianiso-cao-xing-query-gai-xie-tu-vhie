"""Unit tests for coating_compat_gate module."""

from __future__ import annotations

import unittest

from carbide_insert_query.coating_compat_gate import (
    CoatingCompatGateService,
    GateAction,
    InvalidTimezoneError,
)
from carbide_insert_query.tool_edition_vault import EditionChangeEvent


class TestCoatingCompatGate(unittest.TestCase):
    def setUp(self) -> None:
        self.gate = CoatingCompatGateService(reject_overlapping_windows=True)
        self.profiles = {
            "CC650": {"coating_class": "CERAMIC", "safe_fallback": "KC5010", "recommended_materials": ["ISO-K"]},
            "TN60": {"coating_class": "CERMET", "safe_fallback": "GC1125", "recommended_materials": ["ISO-P"]},
            "GC4325": {"coating_class": "THICK_CVD", "safe_fallback": "GC1125", "recommended_materials": ["ISO-P"]},
            "GC1125": {"coating_class": "PVD_ALTIN", "safe_fallback": "GC1125", "recommended_materials": ["ISO-M", "ISO-P"]},
        }
        self.adjacent_windows = [
            {
                "rule_id": "gw-q1",
                "coating_class": "CERAMIC",
                "cut_mode": "INTERRUPTED",
                "action": "BLOCK",
                "replacement_grade": "GC1125",
                "reason_code": "BRITTLE_Q1",
                "start_utc": "2026-01-01T00:00:00Z",
                "end_utc": "2026-07-01T00:00:00Z",
            },
            {
                "rule_id": "gw-q3",
                "coating_class": "CERAMIC",
                "cut_mode": "INTERRUPTED",
                "action": "BLOCK",
                "replacement_grade": "KC5010",
                "reason_code": "BRITTLE_Q3",
                "start_utc": "2026-07-01T00:00:00Z",
                "end_utc": "2027-01-01T00:00:00Z",
            },
        ]

    def test_brittle_ceramic_and_cermet_blocked_in_interrupted_cutting(self) -> None:
        res_ceramic = self.gate.evaluate(
            grade="CC650",
            cut_mode="INTERRUPTED",
            eval_time="2026-06-15T08:00:00+08:00",
            grade_profiles=self.profiles,
            raw_windows=self.adjacent_windows,
            config_hash="cfg-1",
        )
        self.assertTrue(res_ceramic.blocked)
        self.assertEqual(res_ceramic.action, GateAction.BLOCK)
        self.assertEqual(res_ceramic.matched_rule_id, "gw-q1")
        self.assertEqual(res_ceramic.safe_replacement_grade, "GC1125")

        res_cermet = self.gate.evaluate(
            grade="TN60",
            cut_mode="INTERRUPTED",
            eval_time="2026-06-15T08:00:00Z",
            grade_profiles=self.profiles,
            raw_windows=self.adjacent_windows,
            config_hash="cfg-1",
        )
        self.assertTrue(res_cermet.blocked)
        self.assertEqual(res_cermet.reason_code, "INTRINSIC_BRITTLE_CERMET_IN_INTERRUPTED")

    def test_half_open_utc_boundaries_and_overlap_detection(self) -> None:
        # 2026-07-01T08:00:00+08:00 == 2026-07-01T00:00:00Z -> strictly falls into gw-q3, NOT gw-q1
        boundary_res = self.gate.evaluate(
            grade="CC650",
            cut_mode="INTERRUPTED",
            eval_time="2026-07-01T08:00:00+08:00",
            grade_profiles=self.profiles,
            raw_windows=self.adjacent_windows,
            config_hash="cfg-1",
        )
        self.assertEqual(boundary_res.matched_rule_id, "gw-q3")
        self.assertEqual(boundary_res.safe_replacement_grade, "KC5010")
        self.assertEqual(len(boundary_res.overlap_conflicts), 0)

        overlapping = [
            {
                "rule_id": "gw-a",
                "coating_class": "CERAMIC",
                "cut_mode": "INTERRUPTED",
                "action": "BLOCK",
                "replacement_grade": "GC1125",
                "reason_code": "A",
                "start_utc": "2026-06-01T00:00:00+08:00",
                "end_utc": "2026-06-30T16:00:00Z",
            },
            {
                "rule_id": "gw-b",
                "coating_class": "CERAMIC",
                "cut_mode": "INTERRUPTED",
                "action": "WARN",
                "replacement_grade": "KC5010",
                "reason_code": "B",
                "start_utc": "2026-06-15T00:00:00Z",
                "end_utc": "2026-07-15T00:00:00Z",
            },
        ]
        conflict_res = self.gate.evaluate(
            grade="CC650",
            cut_mode="INTERRUPTED",
            eval_time="2026-06-20T00:00:00Z",
            grade_profiles=self.profiles,
            raw_windows=overlapping,
            config_hash="cfg-overlap",
        )
        self.assertEqual(conflict_res.action, GateAction.OVERLAP_CONFLICT)
        self.assertTrue(conflict_res.blocked)
        self.assertEqual(len(conflict_res.overlap_conflicts), 1)
        self.assertEqual(conflict_res.overlap_conflicts[0].rule_a, "gw-a")
        self.assertEqual(conflict_res.overlap_conflicts[0].rule_b, "gw-b")

    def test_naive_timestamp_without_timezone_rejected(self) -> None:
        with self.assertRaises(InvalidTimezoneError):
            self.gate.evaluate(
                grade="GC1125",
                cut_mode="CONTINUOUS",
                eval_time="2026-06-15T12:00:00",
                grade_profiles=self.profiles,
                raw_windows=self.adjacent_windows,
                config_hash="cfg-1",
            )

    def test_tough_pvd_allowed_in_interrupted_cutting(self) -> None:
        res = self.gate.evaluate(
            grade="GC1125",
            cut_mode="INTERRUPTED",
            eval_time="2026-06-15T12:00:00Z",
            grade_profiles=self.profiles,
            raw_windows=self.adjacent_windows,
            config_hash="cfg-1",
            workpiece_group="ISO-M",
        )
        self.assertFalse(res.blocked)
        self.assertEqual(res.action, GateAction.ALLOW)
        self.assertEqual(res.reason_code, "COMPATIBLE")

    def test_suboptimal_workpiece_material_emits_warn_without_block(self) -> None:
        res = self.gate.evaluate(
            grade="GC4325",
            cut_mode="CONTINUOUS",
            eval_time="2026-06-15T12:00:00Z",
            grade_profiles=self.profiles,
            raw_windows=self.adjacent_windows,
            config_hash="cfg-1",
            workpiece_group="ISO-M",
        )
        self.assertFalse(res.blocked)
        self.assertEqual(res.action, GateAction.WARN)
        self.assertEqual(res.reason_code, "WORKPIECE_MATERIAL_SUBOPTIMAL")

    def test_cache_hit_and_invalidation_on_edition_change(self) -> None:
        first = self.gate.evaluate(
            grade="CC650",
            cut_mode="INTERRUPTED",
            eval_time="2026-06-15T00:00:00Z",
            grade_profiles=self.profiles,
            raw_windows=self.adjacent_windows,
            config_hash="cfg-a",
        )
        second = self.gate.evaluate(
            grade="CC650",
            cut_mode="INTERRUPTED",
            eval_time="2026-06-15T00:00:00Z",
            grade_profiles=self.profiles,
            raw_windows=self.adjacent_windows,
            config_hash="cfg-a",
        )
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)
        evicted = self.gate.on_edition_changed(
            EditionChangeEvent(
                old_config_hash="cfg-a",
                new_config_hash="cfg-b",
                active_edition_id="ed-b",
                active_version=2,
                reason="ROLLBACK",
                emitted_at="2026-12-06T00:00:00Z",
            )
        )
        self.assertEqual(evicted, 1)
        self.assertEqual(self.gate.cache_size(), 0)


if __name__ == "__main__":
    unittest.main()
