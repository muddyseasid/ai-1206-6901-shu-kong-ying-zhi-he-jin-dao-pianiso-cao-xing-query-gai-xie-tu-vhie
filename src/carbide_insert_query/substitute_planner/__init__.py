"""Public facade for safe substitute ranking and explicit rejection planning."""

from carbide_insert_query.substitute_planner.contracts import (
    ExcludedCandidate,
    ExclusionStage,
    RejectionSummary,
    SubstituteItem,
    SubstituteOutcome,
    SubstitutePlan,
    SubstitutePlannerConfig,
    SUBSTITUTE_PLAN_SCHEMA,
)
from carbide_insert_query.substitute_planner.service import (
    SubstitutePlannerService,
    confidence_tier,
    material_match_status,
    split_candidate_key,
)

__all__ = [
    "ExcludedCandidate",
    "ExclusionStage",
    "RejectionSummary",
    "SubstituteItem",
    "SubstituteOutcome",
    "SubstitutePlan",
    "SubstitutePlannerConfig",
    "SubstitutePlannerService",
    "SUBSTITUTE_PLAN_SCHEMA",
    "confidence_tier",
    "material_match_status",
    "split_candidate_key",
]
