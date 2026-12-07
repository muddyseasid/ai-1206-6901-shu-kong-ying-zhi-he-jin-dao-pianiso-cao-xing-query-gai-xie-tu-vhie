"""Unit tests for chipbreaker_norm module."""

from __future__ import annotations

import unittest

from carbide_insert_query.chipbreaker_norm import (
    ChipbreakerDuty,
    ChipbreakerNormService,
    GeometryValidationError,
)
from carbide_insert_query.insert_query_lexer import InsertQueryLexerService


class TestChipbreakerNorm(unittest.TestCase):
    def setUp(self) -> None:
        self.norm = ChipbreakerNormService()
        self.lexer = InsertQueryLexerService()

    def test_standard_negative_turning_insert_physical_dimensions(self) -> None:
        spec = self.norm.normalize_iso_code("cnmg120408-pm")
        self.assertEqual(spec.canonical_code, "CNMG120408-PM")
        self.assertEqual(spec.shape_code, "C")
        self.assertEqual(spec.shape_angle_deg, 80.0)
        self.assertEqual(spec.approach_angle_kr_deg, 95.0)
        self.assertEqual(spec.clearance_angle_deg, 0.0)
        self.assertAlmostEqual(spec.inscribed_circle_mm, 12.70, places=3)
        self.assertAlmostEqual(spec.thickness_mm, 4.76, places=2)
        self.assertAlmostEqual(spec.nose_radius_mm, 0.8, places=2)
        self.assertEqual(spec.duty_class, ChipbreakerDuty.MEDIUM)
        self.assertTrue(spec.is_negative_rake)

    def test_positive_clearance_t3_thickness_finishing_insert(self) -> None:
        spec = self.norm.normalize_iso_code("DCMT11T304-MF")
        self.assertEqual(spec.shape_code, "D")
        self.assertEqual(spec.shape_angle_deg, 55.0)
        self.assertEqual(spec.approach_angle_kr_deg, 93.0)
        self.assertEqual(spec.clearance_angle_deg, 7.0)
        self.assertAlmostEqual(spec.thickness_mm, 3.97, places=2)
        self.assertAlmostEqual(spec.nose_radius_mm, 0.4, places=2)
        self.assertEqual(spec.duty_class, ChipbreakerDuty.FINISHING)
        self.assertFalse(spec.is_negative_rake)

    def test_impossible_nose_radius_exceeding_inscribed_circle_rejected(self) -> None:
        with self.assertRaises(GeometryValidationError) as ctx:
            # W04 has iC=6.35mm, radius code 40 -> 4.0mm => 2*r=8.0 >= 6.35
            self.norm.normalize_iso_code("WNMG040440-PM")
        self.assertEqual(ctx.exception.code, "IMPOSSIBLE_NOSE_RADIUS")

    def test_clamping_and_clearance_mismatch_emits_warning(self) -> None:
        spec = self.norm.normalize_iso_code("CNMT120408-PR")
        self.assertIn("NEGATIVE_INSERT_POSITIVE_CLAMP_MISMATCH", spec.warnings)
        self.assertEqual(spec.duty_class, ChipbreakerDuty.ROUGHING)

    def test_prefix_synthesis_and_slang_inference(self) -> None:
        lex_prefix = self.lexer.lex("WNMG R0.4 精车")
        spec_prefix, hint = self.norm.normalize_from_tokens(
            lex_prefix.tokens, lex_prefix.normalized_query
        )
        self.assertIsNotNone(spec_prefix)
        assert spec_prefix is not None
        self.assertEqual(spec_prefix.source_kind, "ISO_PREFIX_SYNTHESIZED")
        self.assertAlmostEqual(spec_prefix.nose_radius_mm, 0.4, places=2)
        self.assertEqual(spec_prefix.duty_class, ChipbreakerDuty.FINISHING)
        self.assertEqual(hint.duty_class, ChipbreakerDuty.FINISHING)

        lex_slang = self.lexer.lex("80度菱形 粗车 钢件")
        spec_slang, _ = self.norm.normalize_from_tokens(
            lex_slang.tokens, lex_slang.normalized_query
        )
        self.assertIsNotNone(spec_slang)
        assert spec_slang is not None
        self.assertEqual(spec_slang.source_kind, "SLANG_INFERRED")
        self.assertEqual(spec_slang.shape_code, "C")

    def test_invalid_thickness_and_malformed_iso_code_rejected(self) -> None:
        with self.assertRaises(GeometryValidationError) as ctx_fmt:
            self.norm.normalize_iso_code("NOT-AN-ISO")
        self.assertEqual(ctx_fmt.exception.code, "INVALID_ISO_FORMAT")

        with self.assertRaises(GeometryValidationError) as ctx_thick:
            self.norm.normalize_iso_code("CNMG129908-PM")
        self.assertEqual(ctx_thick.exception.code, "UNKNOWN_THICKNESS")


if __name__ == "__main__":
    unittest.main()
