"""Offline MRR / NDCG@k evaluator with safe handling for empty relevant sets and all-negative buckets."""

from __future__ import annotations

import math
from collections import defaultdict
from typing import Any, Iterable

from carbide_insert_query.carbide_eval_probe.contracts import (
    BucketEvalSummary,
    EvalCaseResult,
    EvalCaseStatus,
    EvalOverallStatus,
    EvalQueryCase,
    EvalReport,
)


class CarbideEvalProbeService:
    """Computes MRR, NDCG@k, and Recall@k safely across mixed and all-negative query buckets."""

    def __init__(self, default_k: int = 5) -> None:
        if default_k < 1:
            raise ValueError(f"default_k must be >= 1, got {default_k}")
        self.default_k = default_k

    @staticmethod
    def _dcg(gains: list[float]) -> float:
        total = 0.0
        for rank_idx, gain in enumerate(gains, start=1):
            if gain > 0.0:
                total += ((2.0 ** gain) - 1.0) / math.log2(rank_idx + 1)
        return total

    @staticmethod
    def _dedup_predictions(predicted_ids: tuple[str, ...], k: int) -> list[str]:
        seen: set[str] = set()
        deduped: list[str] = []
        for item in predicted_ids:
            if item not in seen:
                seen.add(item)
                deduped.append(item)
                if len(deduped) >= k:
                    break
        return deduped

    def evaluate_case(self, case: EvalQueryCase, k: int | None = None) -> EvalCaseResult:
        """Score a single query case while guarding 0/0 division on empty relevant sets."""
        cutoff = self.default_k if k is None else k
        if cutoff < 1:
            raise ValueError(f"k must be >= 1, got {cutoff}")

        positive_rels = [score for score in case.relevance.values() if score > 0.0]
        pos_count = len(positive_rels)

        if pos_count == 0:
            return EvalCaseResult(
                query_id=case.query_id,
                bucket=case.bucket,
                status_code=EvalCaseStatus.EMPTY_RELEVANT_SET,
                mrr=0.0,
                ndcg_at_k=0.0,
                recall_at_k=0.0,
                counted_in_valid_mean=False,
                positive_rel_count=0,
                prediction_count=len(case.predicted_ids),
            )

        if not case.predicted_ids:
            return EvalCaseResult(
                query_id=case.query_id,
                bucket=case.bucket,
                status_code=EvalCaseStatus.EMPTY_PREDICTIONS,
                mrr=0.0,
                ndcg_at_k=0.0,
                recall_at_k=0.0,
                counted_in_valid_mean=True,
                positive_rel_count=pos_count,
                prediction_count=0,
            )

        top_k = self._dedup_predictions(case.predicted_ids, cutoff)

        # Reciprocal rank of first positively relevant prediction
        mrr = 0.0
        for rank_idx, doc_id in enumerate(top_k, start=1):
            if case.relevance.get(doc_id, 0.0) > 0.0:
                mrr = 1.0 / rank_idx
                break

        gains = [max(0.0, case.relevance.get(doc_id, 0.0)) for doc_id in top_k]
        ideal_gains = sorted(positive_rels, reverse=True)[:cutoff]
        ideal_dcg = self._dcg(ideal_gains)
        ndcg = (self._dcg(gains) / ideal_dcg) if ideal_dcg > 0.0 else 0.0

        hits = sum(1 for doc_id in top_k if case.relevance.get(doc_id, 0.0) > 0.0)
        recall = hits / pos_count

        return EvalCaseResult(
            query_id=case.query_id,
            bucket=case.bucket,
            status_code=EvalCaseStatus.EVAL_OK,
            mrr=mrr,
            ndcg_at_k=ndcg,
            recall_at_k=recall,
            counted_in_valid_mean=True,
            positive_rel_count=pos_count,
            prediction_count=len(case.predicted_ids),
        )

    @staticmethod
    def _summarize_bucket(bucket_name: str, items: list[EvalCaseResult]) -> BucketEvalSummary:
        valid_items = [item for item in items if item.counted_in_valid_mean]
        empty_rel = sum(1 for item in items if item.status_code == EvalCaseStatus.EMPTY_RELEVANT_SET)
        empty_pred = sum(1 for item in items if item.status_code == EvalCaseStatus.EMPTY_PREDICTIONS)
        false_alarms = sum(
            1
            for item in items
            if item.status_code == EvalCaseStatus.EMPTY_RELEVANT_SET and item.prediction_count > 0
        )

        if not valid_items:
            return BucketEvalSummary(
                bucket=bucket_name,
                status_code=EvalOverallStatus.ALL_NEGATIVE_BUCKET,
                total_queries=len(items),
                valid_queries=0,
                empty_relevant_queries=empty_rel,
                empty_prediction_queries=empty_pred,
                mrr_valid_only=0.0,
                ndcg_valid_only=0.0,
                recall_valid_only=0.0,
                false_alarm_queries=false_alarms,
            )

        denom = float(len(valid_items))
        return BucketEvalSummary(
            bucket=bucket_name,
            status_code=EvalOverallStatus.EVAL_OK,
            total_queries=len(items),
            valid_queries=len(valid_items),
            empty_relevant_queries=empty_rel,
            empty_prediction_queries=empty_pred,
            mrr_valid_only=sum(i.mrr for i in valid_items) / denom,
            ndcg_valid_only=sum(i.ndcg_at_k for i in valid_items) / denom,
            recall_valid_only=sum(i.recall_at_k for i in valid_items) / denom,
            false_alarm_queries=false_alarms,
        )

    def evaluate_dataset(
        self,
        raw_cases: Iterable[EvalQueryCase | dict[str, Any]],
        k: int | None = None,
    ) -> EvalReport:
        """Evaluate an entire dataset slice and emit safe metrics + bucket diagnostics."""
        cutoff = self.default_k if k is None else k
        if cutoff < 1:
            raise ValueError(f"k must be >= 1, got {cutoff}")

        cases = [
            c if isinstance(c, EvalQueryCase) else EvalQueryCase.from_dict(c)
            for c in raw_cases
        ]
        if not cases:
            return EvalReport(
                k=cutoff,
                overall_status=EvalOverallStatus.EMPTY_DATASET,
                total_queries=0,
                valid_queries=0,
                empty_relevant_count=0,
                empty_prediction_count=0,
                mrr_valid_only=0.0,
                ndcg_at_k_valid_only=0.0,
                recall_at_k_valid_only=0.0,
                mrr_all_queries=0.0,
                ndcg_at_k_all_queries=0.0,
                buckets={},
                case_results=(),
            )

        results = [self.evaluate_case(case, k=cutoff) for case in cases]
        by_bucket: dict[str, list[EvalCaseResult]] = defaultdict(list)
        for res in results:
            by_bucket[res.bucket].append(res)

        bucket_summaries = {
            name: self._summarize_bucket(name, bucket_items)
            for name, bucket_items in sorted(by_bucket.items())
        }

        valid_results = [r for r in results if r.counted_in_valid_mean]
        empty_rel_count = sum(
            1 for r in results if r.status_code == EvalCaseStatus.EMPTY_RELEVANT_SET
        )
        empty_pred_count = sum(
            1 for r in results if r.status_code == EvalCaseStatus.EMPTY_PREDICTIONS
        )

        if not valid_results:
            return EvalReport(
                k=cutoff,
                overall_status=EvalOverallStatus.ALL_NEGATIVE_BUCKET,
                total_queries=len(results),
                valid_queries=0,
                empty_relevant_count=empty_rel_count,
                empty_prediction_count=empty_pred_count,
                mrr_valid_only=0.0,
                ndcg_at_k_valid_only=0.0,
                recall_at_k_valid_only=0.0,
                mrr_all_queries=0.0,
                ndcg_at_k_all_queries=0.0,
                buckets=bucket_summaries,
                case_results=tuple(results),
            )

        valid_denom = float(len(valid_results))
        total_denom = float(len(results))
        return EvalReport(
            k=cutoff,
            overall_status=EvalOverallStatus.EVAL_OK,
            total_queries=len(results),
            valid_queries=len(valid_results),
            empty_relevant_count=empty_rel_count,
            empty_prediction_count=empty_pred_count,
            mrr_valid_only=sum(r.mrr for r in valid_results) / valid_denom,
            ndcg_at_k_valid_only=sum(r.ndcg_at_k for r in valid_results) / valid_denom,
            recall_at_k_valid_only=sum(r.recall_at_k for r in valid_results) / valid_denom,
            mrr_all_queries=sum(r.mrr for r in results) / total_denom,
            ndcg_at_k_all_queries=sum(r.ndcg_at_k for r in results) / total_denom,
            buckets=bucket_summaries,
            case_results=tuple(results),
        )
