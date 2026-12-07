"""Data contracts for safe substitute ranking and explicit rejection receipts.

The planner is the safety-and-material resolution layer that turns the full
calibrated candidate list plus per-candidate coating-gate verdicts into a
deterministic receipt: either a ranked list of *available* substitutes or an
explicit rejection with a machine-readable rationale.

Hard invariants enforced here (and by the pipeline wiring):

1. Once an interrupted-cutting brittle interception fires for the request,
   every high-risk grade (any candidate whose gate verdict is ``blocked``) is
   removed from the available positions -- not only the leading grade.
2. Every offered substitute must conform to the workpiece material
   (``workpiece_group`` must be listed in the grade profile's
   ``recommended_materials`` when both are known).
3. Confidence attached to a substitute is the **original full-candidate**
   temperature-scaled probability.  The survivor set is never re-softmaxed,
   because renormalisation after deleting the blocked leader would inflate
   weak substitutes (e.g. 0.069 -> 0.966).
4. Distribution-out noise is rejected upstream by ``CarbideLogitCalService``
   for any candidate count (including a single candidate); the planner emits
   a ``REJECTED_OOD`` plan and never recommends noise.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


SUBSTITUTE_PLAN_SCHEMA = "substitute_plan/v1"


class SubstituteOutcome(str, Enum):
    """Final resolution of the substitute planning stage."""

    RANKED_SUBSTITUTES = "RANKED_SUBSTITUTES"
    """At least one candidate passed the safety and material hard gates."""

    REJECTED_OOD = "REJECTED_OOD"
    """The calibrated candidate distribution was flagged as out-of-distribution noise."""

    REJECTED_NO_SAFE_MATCH = "REJECTED_NO_SAFE_MATCH"
    """No candidate survived the safety/material/evidence gates; receipt is a rejection."""


class ExclusionStage(str, Enum):
    """Pipeline stage at which a candidate was removed from available positions."""

    OOD = "OOD"
    SAFETY_GATE = "SAFETY_GATE"
    MATERIAL_MISMATCH = "MATERIAL_MISMATCH"
    RANK_LIMIT = "RANK_LIMIT"


@dataclass(frozen=True)
class SubstitutePlannerConfig:
    """Tunables for substitute ranking.

    ``max_recommendations`` caps the emitted ranking (``0`` means unlimited).
    ``require_material_match`` turns workpiece material conformance into a hard
    filter; when the workpiece group or the profile material list is unknown
    the match is recorded as ``None`` (unverified) rather than fabricated.
    """

    max_recommendations: int = 5
    require_material_match: bool = True

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "SubstitutePlannerConfig":
        data = data or {}
        return cls(
            max_recommendations=max(0, int(data.get("max_recommendations", 5))),
            require_material_match=bool(data.get("require_material_match", True)),
        )


@dataclass(frozen=True)
class SubstituteItem:
    """A single available substitute in the ranked receipt."""

    rank: int
    original_rank: int
    candidate: str
    grade: str
    iso_code: str | None
    raw_logit: float
    calibrated_probability: float
    probability_basis: str
    coating_class: str
    gate_action: str
    gate_reason_code: str
    matched_rule_id: str | None
    gate_cache_hit: bool
    material_match: bool | None
    workpiece_group: str | None
    recommended_materials: tuple[str, ...]
    selection_reasons: tuple[str, ...]
    confidence_tier: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "original_rank": self.original_rank,
            "candidate": self.candidate,
            "grade": self.grade,
            "iso_code": self.iso_code,
            "raw_logit": self.raw_logit,
            "calibrated_probability": round(self.calibrated_probability, 8),
            "probability_basis": self.probability_basis,
            "coating_class": self.coating_class,
            "gate_action": self.gate_action,
            "gate_reason_code": self.gate_reason_code,
            "matched_rule_id": self.matched_rule_id,
            "gate_cache_hit": self.gate_cache_hit,
            "material_match": self.material_match,
            "workpiece_group": self.workpiece_group,
            "recommended_materials": list(self.recommended_materials),
            "selection_reasons": list(self.selection_reasons),
            "confidence_tier": self.confidence_tier,
        }


@dataclass(frozen=True)
class ExcludedCandidate:
    """A candidate that was kept out of the available positions with a reason."""

    candidate: str
    grade: str
    iso_code: str | None
    original_rank: int
    raw_logit: float
    calibrated_probability: float
    exclusion_stage: str
    reason_code: str
    detail: str
    coating_class: str
    gate_action: str | None
    gate_blocked: bool
    matched_rule_id: str | None
    material_match: bool | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate": self.candidate,
            "grade": self.grade,
            "iso_code": self.iso_code,
            "original_rank": self.original_rank,
            "raw_logit": self.raw_logit,
            "calibrated_probability": round(self.calibrated_probability, 8),
            "exclusion_stage": self.exclusion_stage,
            "reason_code": self.reason_code,
            "detail": self.detail,
            "coating_class": self.coating_class,
            "gate_action": self.gate_action,
            "gate_blocked": self.gate_blocked,
            "matched_rule_id": self.matched_rule_id,
            "material_match": self.material_match,
        }


@dataclass(frozen=True)
class RejectionSummary:
    """Machine- and human-readable rejection rationale."""

    reason_code: str
    message: str
    checked_candidates: int
    gate_safe_candidates: int
    material_matching_safe_candidates: int
    ood_reasons: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "reason_code": self.reason_code,
            "message": self.message,
            "checked_candidates": self.checked_candidates,
            "gate_safe_candidates": self.gate_safe_candidates,
            "material_matching_safe_candidates": self.material_matching_safe_candidates,
            "ood_reasons": list(self.ood_reasons),
        }


@dataclass(frozen=True)
class SubstitutePlan:
    """Complete substitute ranking or rejection result embedded in a receipt."""

    schema: str
    outcome: SubstituteOutcome
    interception_triggered: bool
    cut_mode: str
    eval_time_utc: str
    config_hash: str
    temperature: float
    workpiece_group: str | None
    ranking_basis: str
    confidence_policy: str
    recommendations: tuple[SubstituteItem, ...]
    excluded: tuple[ExcludedCandidate, ...]
    trigger: dict[str, Any] | None
    rejection: RejectionSummary | None
    counts: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        recommendation_dicts = [item.to_dict() for item in self.recommendations]
        return {
            "schema": self.schema,
            "outcome": self.outcome.value,
            "interception_triggered": self.interception_triggered,
            "cut_mode": self.cut_mode,
            "eval_time_utc": self.eval_time_utc,
            "config_hash": self.config_hash,
            "temperature": self.temperature,
            "workpiece_group": self.workpiece_group,
            "ranking_basis": self.ranking_basis,
            "confidence_policy": self.confidence_policy,
            # Canonical list plus a domain-language alias for receipt consumers.
            "recommendations": recommendation_dicts,
            "ranked_substitutes": recommendation_dicts,
            "excluded": [item.to_dict() for item in self.excluded],
            "excluded_candidates": [item.to_dict() for item in self.excluded],
            "trigger": self.trigger,
            "rejection": self.rejection.to_dict() if self.rejection is not None else None,
            "counts": dict(self.counts),
        }
