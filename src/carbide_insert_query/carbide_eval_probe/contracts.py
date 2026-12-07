"""Data contracts for MRR, NDCG@k, and zero-safe empty/all-negative evaluation probes."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class EvalCaseStatus(str, Enum):
    """Per-query evaluation status code handling empty and negative edge cases."""

    EVAL_OK = "EVAL_OK"
    EMPTY_RELEVANT_SET = "EMPTY_RELEVANT_SET"
    EMPTY_PREDICTIONS = "EMPTY_PREDICTIONS"


class EvalOverallStatus(str, Enum):
    """Aggregate evaluation slice status code."""

    EVAL_OK = "EVAL_OK"
    EMPTY_DATASET = "EMPTY_DATASET"
    ALL_NEGATIVE_BUCKET = "ALL_NEGATIVE_BUCKET"


@dataclass(frozen=True)
class EvalQueryCase:
    """Single offline query evaluation record with predicted ranking and relevance grades."""

    query_id: str
    predicted_ids: tuple[str, ...]
    relevance: dict[str, float]
    bucket: str = "default"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EvalQueryCase:
        return cls(
            query_id=str(data["query_id"]),
            predicted_ids=tuple(str(item) for item in data.get("predicted_ids", [])),
            relevance={str(k): float(v) for k, v in (data.get("relevance") or {}).items()},
            bucket=str(data.get("bucket", "default")),
        )


@dataclass(frozen=True)
class EvalCaseResult:
    """Computed metrics and status code for one query case."""

    query_id: str
    bucket: str
    status_code: EvalCaseStatus
    mrr: float
    ndcg_at_k: float
    recall_at_k: float
    counted_in_valid_mean: bool
    positive_rel_count: int
    prediction_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "bucket": self.bucket,
            "status_code": self.status_code.value,
            "mrr": round(self.mrr, 6),
            "ndcg_at_k": round(self.ndcg_at_k, 6),
            "recall_at_k": round(self.recall_at_k, 6),
            "counted_in_valid_mean": self.counted_in_valid_mean,
            "positive_rel_count": self.positive_rel_count,
            "prediction_count": self.prediction_count,
        }


@dataclass(frozen=True)
class BucketEvalSummary:
    """Per-bucket evaluation metrics with explicit empty-relevant and all-negative tracking."""

    bucket: str
    status_code: EvalOverallStatus
    total_queries: int
    valid_queries: int
    empty_relevant_queries: int
    empty_prediction_queries: int
    mrr_valid_only: float
    ndcg_valid_only: float
    recall_valid_only: float
    false_alarm_queries: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "bucket": self.bucket,
            "status_code": self.status_code.value,
            "total_queries": self.total_queries,
            "valid_queries": self.valid_queries,
            "empty_relevant_queries": self.empty_relevant_queries,
            "empty_prediction_queries": self.empty_prediction_queries,
            "mrr_valid_only": round(self.mrr_valid_only, 6),
            "ndcg_valid_only": round(self.ndcg_valid_only, 6),
            "recall_valid_only": round(self.recall_valid_only, 6),
            "false_alarm_queries": self.false_alarm_queries,
        }


@dataclass(frozen=True)
class EvalReport:
    """Complete offline evaluation report across all slices and buckets."""

    k: int
    overall_status: EvalOverallStatus
    total_queries: int
    valid_queries: int
    empty_relevant_count: int
    empty_prediction_count: int
    mrr_valid_only: float
    ndcg_at_k_valid_only: float
    recall_at_k_valid_only: float
    mrr_all_queries: float
    ndcg_at_k_all_queries: float
    buckets: dict[str, BucketEvalSummary] = field(default_factory=dict)
    case_results: tuple[EvalCaseResult, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "k": self.k,
            "overall_status": self.overall_status.value,
            "total_queries": self.total_queries,
            "valid_queries": self.valid_queries,
            "empty_relevant_count": self.empty_relevant_count,
            "empty_prediction_count": self.empty_prediction_count,
            "mrr_valid_only": round(self.mrr_valid_only, 6),
            "ndcg_at_k_valid_only": round(self.ndcg_at_k_valid_only, 6),
            "recall_at_k_valid_only": round(self.recall_at_k_valid_only, 6),
            "mrr_all_queries": round(self.mrr_all_queries, 6),
            "ndcg_at_k_all_queries": round(self.ndcg_at_k_all_queries, 6),
            "buckets": {name: b.to_dict() for name, b in self.buckets.items()},
            "case_results": [c.to_dict() for c in self.case_results],
        }
