"""Unit tests for carbide_logit_cal module."""

from __future__ import annotations

import math
import unittest

from carbide_insert_query.carbide_logit_cal import (
    CalibrationConfig,
    CalibrationError,
    CarbideLogitCalService,
)


class TestCarbideLogitCal(unittest.TestCase):
    def setUp(self) -> None:
        self.cal = CarbideLogitCalService(
            CalibrationConfig(
                temperature=1.35,
                free_energy_threshold=-2.2,
                min_top_probability=0.36,
                num_ece_bins=10,
            )
        )

    def test_extreme_logits_and_ood_free_energy_rejection(self) -> None:
        # Anti-naive check: direct exp() overflows on large logits and underflows to 0/0 on negative logits
        with self.assertRaises(OverflowError):
            math.exp(800.0)
        self.assertEqual(math.exp(-800.0), 0.0)

        pos_logits = {"A": 500.0, "B": 498.5, "C": 495.0}
        lse_pos = self.cal.stable_logsumexp(list(pos_logits.values()))
        ref_pos = self.cal.decimal_reference_logsumexp(list(pos_logits.values()))
        self.assertLess(abs(lse_pos - ref_pos), 1e-6)

        neg_logits = {"A": -498.0, "B": -499.2, "C": -500.0}
        lse_neg = self.cal.stable_logsumexp(list(neg_logits.values()))
        ref_neg = self.cal.decimal_reference_logsumexp(list(neg_logits.values()))
        self.assertLess(abs(lse_neg - ref_neg), 1e-6)

        probs_pos = self.cal.stable_softmax(list(pos_logits.values()), temperature=1.35)
        self.assertAlmostEqual(sum(probs_pos), 1.0, places=9)
        self.assertTrue(all(not math.isnan(p) and not math.isinf(p) for p in probs_pos))

        probs_800 = self.cal.stable_softmax([800.0, 798.5, 796.0], temperature=1.0)
        self.assertAlmostEqual(sum(probs_800), 1.0, places=9)

        ood_result = self.cal.calibrate_candidates(neg_logits)
        self.assertTrue(ood_result.is_ood)
        self.assertIn("OOD_HIGH_FREE_ENERGY", ood_result.ood_reasons)

    def test_in_distribution_high_margin_accepted(self) -> None:
        res = self.cal.calibrate_candidates(
            {"CNMG::GC4325": 4.2, "CNMG::YBC251": 2.9, "CNMG::GC1125": 1.1}
        )
        self.assertFalse(res.is_ood)
        self.assertEqual(res.top_candidate, "CNMG::GC4325")
        self.assertGreater(res.top_probability, 0.5)
        self.assertLess(res.free_energy, -2.2)

    def test_flat_low_evidence_logits_rejected_as_ood(self) -> None:
        res = self.cal.calibrate_candidates(
            {"CNMG::GC4325": 0.2, "WNMG::GC1125": 0.19, "DCMT::KC5010": 0.18}
        )
        self.assertTrue(res.is_ood)
        self.assertIn("OOD_HIGH_FREE_ENERGY", res.ood_reasons)
        self.assertIn("LOW_CALIBRATED_CONFIDENCE", res.ood_reasons)

    def test_shift_invariance_of_calibrated_softmax(self) -> None:
        base = [3.1, 1.4, -0.5]
        shifted = [x + 450.0 for x in base]
        p_base = self.cal.stable_softmax(base, temperature=1.35)
        p_shifted = self.cal.stable_softmax(shifted, temperature=1.35)
        for a, b in zip(p_base, p_shifted):
            self.assertLess(abs(a - b), 1e-9)

    def test_temperature_fitting_reduces_overconfident_ece(self) -> None:
        # Deliberately overconfident logits (high margin with occasional misranking)
        logit_rows = [
            [8.0, 2.0, 0.0],
            [7.5, 2.5, 0.0],
            [6.0, 4.0, 0.0],
            [7.0, 5.0, 0.0],
            [2.0, 6.5, 0.0],
            [1.0, 5.5, 0.0],
            [4.5, 3.8, 0.0],
            [5.0, 4.2, 0.0],
        ]
        labels = [0, 0, 1, 0, 1, 0, 1, 0]
        report = self.cal.fit_temperature(logit_rows, labels)
        self.assertGreater(report.fitted_temperature, 1.0)
        self.assertLess(report.calibrated_nll, report.uncalibrated_nll)
        self.assertLessEqual(report.calibrated_ece, report.uncalibrated_ece)

    def test_non_finite_or_empty_logits_rejected(self) -> None:
        with self.assertRaises(CalibrationError):
            self.cal.stable_logsumexp([])
        with self.assertRaises(CalibrationError):
            self.cal.stable_logsumexp([1.0, float("nan")])
        with self.assertRaises(CalibrationError):
            self.cal.stable_softmax([1.0, 2.0], temperature=0.0)


if __name__ == "__main__":
    unittest.main()
