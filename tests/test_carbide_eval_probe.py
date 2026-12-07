"""Unit tests for carbide_eval_probe module."""

from __future__ import annotations

import math
import unittest

from carbide_insert_query.carbide_eval_probe import (
    CarbideEvalProbeService,
    EvalCaseStatus,
    EvalOverallStatus,
    EvalQueryCase,
)


class TestCarbideEvalProbe(unittest.TestCase):
    def setUp(self) -> None:
        self.probe = CarbideEvalProbeService(default_k=5)

    def test_exact_mrr_ndcg_recall_calculation_for_graded_relevance(self) -> None:
        case = EvalQueryCase(
            query_id="q1",
            predicted_ids=("d2", "d1", "d3"),
            relevance={"d1": 3.0, "d2": 1.0},
            bucket="slang",
        )
        res = self.probe.evaluate_case(case, k=3)
        self.assertEqual(res.status_code, EvalCaseStatus.EVAL_OK)
        self.assertAlmostEqual(res.mrr, 1.0, places=6)
        self.assertAlmostEqual(res.recall_at_k, 1.0, places=6)
        # DCG = (2^1 - 1)/log2(2) + (2^3 - 1)/log2(3) = 1.0 + 7/1.5849625 = 5.416508
        # IDCG = (2^3 - 1)/log2(2) + (2^1 - 1)/log2(3) = 7.0 + 1/1.5849625 = 7.6309297
        expected_dcg = 1.0 / math.log2(2) + 7.0 / math.log2(3)
        expected_idcg = 7.0 / math.log2(2) + 1.0 / math.log2(3)
        self.assertAlmostEqual(res.ndcg_at_k, expected_dcg / expected_idcg, places=6)

    def test_empty_relevant_and_all_negative_bucket_safe(self) -> None:
        empty_rel = self.probe.evaluate_case(
            EvalQueryCase(query_id="q-empty", predicted_ids=("d1", "d2"), relevance={}),
            k=5,
        )
        self.assertEqual(empty_rel.status_code, EvalCaseStatus.EMPTY_RELEVANT_SET)
        self.assertEqual(empty_rel.mrr, 0.0)
        self.assertEqual(empty_rel.ndcg_at_k, 0.0)
        self.assertFalse(empty_rel.counted_in_valid_mean)

        all_neg_report = self.probe.evaluate_dataset(
            [
                {"query_id": "n1", "predicted_ids": ["d1"], "relevance": {"d1": 0}, "bucket": "neg"},
                {"query_id": "n2", "predicted_ids": [], "relevance": {}, "bucket": "neg"},
            ],
            k=5,
        )
        self.assertEqual(all_neg_report.overall_status, EvalOverallStatus.ALL_NEGATIVE_BUCKET)
        self.assertEqual(all_neg_report.valid_queries, 0)
        self.assertEqual(all_neg_report.empty_relevant_count, 2)
        self.assertEqual(all_neg_report.mrr_valid_only, 0.0)
        self.assertEqual(all_neg_report.buckets["neg"].false_alarm_queries, 1)

    def test_empty_predictions_case_counted_as_valid_zero_hit(self) -> None:
        case = EvalQueryCase(
            query_id="q-nopred",
            predicted_ids=(),
            relevance={"d1": 2.0},
            bucket="iso",
        )
        res = self.probe.evaluate_case(case, k=5)
        self.assertEqual(res.status_code, EvalCaseStatus.EMPTY_PREDICTIONS)
        self.assertTrue(res.counted_in_valid_mean)
        self.assertEqual(res.mrr, 0.0)
        self.assertEqual(res.ndcg_at_k, 0.0)

    def test_duplicate_predictions_deduplicated_before_scoring(self) -> None:
        case = EvalQueryCase(
            query_id="q-dup",
            predicted_ids=("d1", "d1", "d1"),
            relevance={"d1": 2.0, "d2": 2.0},
        )
        res = self.probe.evaluate_case(case, k=3)
        self.assertAlmostEqual(res.recall_at_k, 0.5, places=6)
        self.assertLess(res.ndcg_at_k, 1.0)

    def test_mixed_dataset_separates_valid_only_and_all_query_means(self) -> None:
        report = self.probe.evaluate_dataset(
            [
                {"query_id": "ok-1", "predicted_ids": ["d1"], "relevance": {"d1": 1}, "bucket": "a"},
                {"query_id": "empty-1", "predicted_ids": ["d9"], "relevance": {}, "bucket": "b"},
            ],
            k=5,
        )
        self.assertEqual(report.overall_status, EvalOverallStatus.EVAL_OK)
        self.assertEqual(report.valid_queries, 1)
        self.assertEqual(report.total_queries, 2)
        self.assertAlmostEqual(report.mrr_valid_only, 1.0, places=6)
        self.assertAlmostEqual(report.mrr_all_queries, 0.5, places=6)
        self.assertEqual(report.buckets["a"].status_code, EvalOverallStatus.EVAL_OK)
        self.assertEqual(report.buckets["b"].status_code, EvalOverallStatus.ALL_NEGATIVE_BUCKET)

    def test_empty_dataset_and_invalid_k_handling(self) -> None:
        empty_rep = self.probe.evaluate_dataset([], k=5)
        self.assertEqual(empty_rep.overall_status, EvalOverallStatus.EMPTY_DATASET)
        self.assertEqual(empty_rep.total_queries, 0)
        with self.assertRaises(ValueError):
            CarbideEvalProbeService(default_k=0)
        with self.assertRaises(ValueError):
            self.probe.evaluate_dataset([], k=0)


if __name__ == "__main__":
    unittest.main()
