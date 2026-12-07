"""Safe substitute ranking and explicit rejection planning.

The service is intentionally stateless and depends only on calibration
contracts and coating-gate result contracts so it can be unit-tested without
SQLite or HTTP.  The pipeline supplies one :class:`CoatingCheckResult` per
candidate key (evaluated under the request's cut mode / evaluation instant /
config hash).
"""

from __future__ import annotations

from typing import Any, Mapping

from carbide_insert_query.carbide_logit_cal.contracts import CalibrationResult
from carbide_insert_query.coating_compat_gate.contracts import CoatingCheckResult
from carbide_insert_query.substitute_planner.contracts import (
    ExcludedCandidate,
    ExclusionStage,
    RejectionSummary,
    SubstituteItem,
    SubstituteOutcome,
    SubstitutePlannerConfig,
    SubstitutePlan,
    SUBSTITUTE_PLAN_SCHEMA,
)

RANKING_BASIS = (
    "硬门槛顺序：1) 校准 OOD 噪声整体拒答；2) 涂层门对每个候选按同一 "
    "(cut_mode, eval_time_utc, config_hash) 裁决，blocked 候选（脆性拦截/窗口冲突）"
    "一律移出可用位；3) 工件材质必须命中 grade_profiles.recommended_materials"
    "（工件组或材质表缺失时标记 material_match=null 不臆造）。"
    "通过后按原始全候选温度缩放校准概率降序排列，概率取自过滤前的完整候选集，"
    "不对幸存子集重新 softmax，避免删除首位高危牌号后抬高弱替补置信度。"
)

CONFIDENCE_POLICY = (
    "calibrated_probability 始终是过滤前完整候选集上的温度缩放 softmax 概率；"
    "排序键与该概率一致（softmax 单调，等价于原始 logit 顺序）；"
    "禁止在安全/材质过滤后的子集上重归一化，极端 logits 由 LogSumExp 平移稳定计算。"
)

# Confidence tiers are descriptive labels over the *original* full-set
# probability.  They never act as a hidden hard threshold: OOD policy owns
# noise rejection via the calibration contract.
_TIER_HIGH = 0.5
_TIER_MEDIUM = 0.15


def split_candidate_key(candidate_key: str) -> tuple[str | None, str]:
    """Split ``"<iso_code>::<GRADE>"`` into ``(iso_code, GRADE)``.

    Keys without the ``::`` separator are treated as a bare grade.
    """
    key = str(candidate_key)
    if "::" in key:
        prefix, grade = key.split("::", 1)
        return (prefix.strip() or None), grade.strip().upper()
    return None, key.strip().upper()


def material_match_status(
    grade_profile: Mapping[str, Any] | None,
    workpiece_group: str | None,
) -> tuple[bool | None, tuple[str, ...]]:
    """Return ``(match, recommended_materials)``.

    ``match`` is ``True``/``False`` when both the workpiece group and the
    profile material list are known; ``None`` means conformance cannot be
    verified (unspecified workpiece or profile without a material list).
    """
    profile = dict(grade_profile or {})
    materials = tuple(
        str(m).strip().upper() for m in profile.get("recommended_materials", ())
    )
    wp = str(workpiece_group or "").strip().upper()
    if not wp:
        return None, materials
    if not materials:
        return None, materials
    return wp in materials, materials


def confidence_tier(probability: float) -> str:
    if probability >= _TIER_HIGH:
        return "HIGH"
    if probability >= _TIER_MEDIUM:
        return "MEDIUM"
    return "LOW"


class SubstitutePlannerService:
    """Build the ranked substitute receipt or an explicit rejection plan."""

    def __init__(self, config: SubstitutePlannerConfig | None = None) -> None:
        self.config = config or SubstitutePlannerConfig()

    def build_plan(
        self,
        *,
        cal_result: CalibrationResult,
        logits: Mapping[str, float],
        gate_results: Mapping[str, CoatingCheckResult],
        grade_profiles: Mapping[str, Mapping[str, Any]],
        workpiece_group: str | None,
        cut_mode: str,
        eval_time_utc: str,
        config_hash: str,
    ) -> SubstitutePlan:
        """Resolve every calibrated candidate into ranked items or exclusions."""
        wp = str(workpiece_group or "").strip().upper() or None
        ood = bool(cal_result.is_ood)
        ood_reasons = tuple(cal_result.ood_reasons)

        recommendations: list[SubstituteItem] = []
        excluded: list[ExcludedCandidate] = []
        blocked_trigger: dict[str, Any] | None = None
        gate_safe_count = 0
        material_safe_count = 0
        safety_blocked_count = 0
        material_mismatch_count = 0

        # cal_result.ranked_candidates is already sorted by original probability desc.
        for original_rank, (candidate_key, probability) in enumerate(
            cal_result.ranked_candidates, start=1
        ):
            iso_code, grade = split_candidate_key(candidate_key)
            raw_logit = float(logits.get(candidate_key, 0.0))
            gate = gate_results.get(candidate_key)
            profile = grade_profiles.get(grade) or {}
            coating_class = str(
                profile.get("coating_class")
                or (gate.coating_class if gate is not None else "UNKNOWN")
            ).upper()
            mat_match, materials = material_match_status(profile, wp)

            gate_blocked = bool(gate is not None and gate.blocked)
            gate_action = gate.action.value if gate is not None else None
            gate_reason = gate.reason_code if gate is not None else "NO_GATE_VERDICT"
            matched_rule = gate.matched_rule_id if gate is not None else None
            gate_cache_hit = bool(gate.cache_hit) if gate is not None else False

            # Stage 0: query-level distribution-out noise.  The calibration
            # contract already guarantees stable math for sparse/extreme inputs.
            if ood:
                excluded.append(
                    ExcludedCandidate(
                        candidate=candidate_key,
                        grade=grade,
                        iso_code=iso_code,
                        original_rank=original_rank,
                        raw_logit=raw_logit,
                        calibrated_probability=float(probability),
                        exclusion_stage=ExclusionStage.OOD.value,
                        reason_code=",".join(ood_reasons) or "OOD_QUERY",
                        detail=(
                            "校准器判定整条查询为分布外噪声（自由能/置信度阈值），"
                            "候选即便很少也不得给出替补推荐"
                        ),
                        coating_class=coating_class,
                        gate_action=gate_action,
                        gate_blocked=gate_blocked,
                        matched_rule_id=matched_rule,
                        material_match=mat_match,
                    )
                )
                continue

            # Stage 1: safety gate -- any blocked grade is a high-risk grade
            # and must never occupy an available position.  The first
            # (highest-original-rank) block becomes the receipt trigger basis.
            if gate_blocked:
                safety_blocked_count += 1
                if blocked_trigger is None and gate is not None:
                    blocked_trigger = {
                        "candidate": candidate_key,
                        "grade": gate.grade,
                        "original_rank": original_rank,
                        "reason_code": gate.reason_code,
                        "action": gate.action.value,
                        "matched_rule_id": gate.matched_rule_id,
                        "coating_class": gate.coating_class,
                        "cut_mode": gate.cut_mode,
                        "eval_time_utc": gate.eval_time_utc,
                        "safe_replacement_grade_hint": gate.safe_replacement_grade,
                        "overlap_conflicts": [
                            c.to_dict() for c in gate.overlap_conflicts
                        ],
                    }
                excluded.append(
                    ExcludedCandidate(
                        candidate=candidate_key,
                        grade=grade,
                        iso_code=iso_code,
                        original_rank=original_rank,
                        raw_logit=raw_logit,
                        calibrated_probability=float(probability),
                        exclusion_stage=ExclusionStage.SAFETY_GATE.value,
                        reason_code=gate_reason,
                        detail=(
                            f"涂层门在 {cut_mode} @ {eval_time_utc}（config={config_hash}）"
                            f"裁决 blocked：{gate_reason}；高危牌号不得留在可用位"
                        ),
                        coating_class=coating_class,
                        gate_action=gate_action,
                        gate_blocked=True,
                        matched_rule_id=matched_rule,
                        material_match=mat_match,
                    )
                )
                continue

            gate_safe_count += 1

            # Stage 2: workpiece material conformance is a hard requirement.
            if self.config.require_material_match and wp and mat_match is False:
                material_mismatch_count += 1
                excluded.append(
                    ExcludedCandidate(
                        candidate=candidate_key,
                        grade=grade,
                        iso_code=iso_code,
                        original_rank=original_rank,
                        raw_logit=raw_logit,
                        calibrated_probability=float(probability),
                        exclusion_stage=ExclusionStage.MATERIAL_MISMATCH.value,
                        reason_code="WORKPIECE_MATERIAL_NOT_RECOMMENDED",
                        detail=(
                            f"工件材质 {wp} 不在 {grade} 的推荐材质 "
                            f"{list(materials) or '<profile 未声明>'} 内，不得作为符合材质的替补"
                        ),
                        coating_class=coating_class,
                        gate_action=gate_action,
                        gate_blocked=False,
                        matched_rule_id=matched_rule,
                        material_match=False,
                    )
                )
                continue

            material_safe_count += 1

            reasons: list[str] = [
                f"GATE_{gate_action or 'ALLOW'}:{gate_reason}",
            ]
            if mat_match is True:
                reasons.append(f"MATERIAL_MATCH:{wp}")
            elif mat_match is None:
                reasons.append(
                    "MATERIAL_UNVERIFIED:"
                    + ("WORKPIECE_GROUP_UNSPECIFIED" if not wp else "PROFILE_MATERIAL_LIST_MISSING")
                )
            if gate is not None and gate.action.value == "WARN":
                reasons.append("GATE_WARN_BUT_NON_BLOCKING")
            reasons.append("ORIGINAL_FULL_SET_PROBABILITY_ORDER")

            recommendations.append(
                SubstituteItem(
                    rank=len(recommendations) + 1,
                    original_rank=original_rank,
                    candidate=candidate_key,
                    grade=grade,
                    iso_code=iso_code,
                    raw_logit=raw_logit,
                    calibrated_probability=float(probability),
                    probability_basis="FULL_CANDIDATE_TEMPERATURE_SOFTMAX_NOT_RENORMALIZED",
                    coating_class=coating_class,
                    gate_action=gate_action or "ALLOW",
                    gate_reason_code=gate_reason,
                    matched_rule_id=matched_rule,
                    gate_cache_hit=gate_cache_hit,
                    material_match=mat_match,
                    workpiece_group=wp,
                    recommended_materials=materials,
                    selection_reasons=tuple(reasons),
                    confidence_tier=confidence_tier(float(probability)),
                )
            )

        # Apply the deterministic top-k cap, accounting for capped candidates.
        capped: list[SubstituteItem] = recommendations
        if self.config.max_recommendations > 0 and len(recommendations) > self.config.max_recommendations:
            kept = recommendations[: self.config.max_recommendations]
            for item in recommendations[self.config.max_recommendations :]:
                excluded.append(
                    ExcludedCandidate(
                        candidate=item.candidate,
                        grade=item.grade,
                        iso_code=item.iso_code,
                        original_rank=item.original_rank,
                        raw_logit=item.raw_logit,
                        calibrated_probability=item.calibrated_probability,
                        exclusion_stage=ExclusionStage.RANK_LIMIT.value,
                        reason_code="BEYOND_MAX_RECOMMENDATIONS",
                        detail=(
                            f"通过安全与材质门槛但超出 max_recommendations="
                            f"{self.config.max_recommendations} 的展示排序截断"
                        ),
                        coating_class=item.coating_class,
                        gate_action=item.gate_action,
                        gate_blocked=False,
                        matched_rule_id=item.matched_rule_id,
                        material_match=item.material_match,
                    )
                )
            capped = tuple(kept)
        else:
            capped = tuple(recommendations)

        interception_triggered = safety_blocked_count > 0

        if ood:
            outcome = SubstituteOutcome.REJECTED_OOD
            rejection = RejectionSummary(
                reason_code="REJECTED_OOD_DISTRIBUTION_NOISE",
                message=(
                    "候选分布被校准器判定为分布外噪声（"
                    + ",".join(ood_reasons)
                    + "）；候选数量再少也不产出替补推荐，整单拒答。"
                ),
                checked_candidates=len(cal_result.ranked_candidates),
                gate_safe_candidates=gate_safe_count,
                material_matching_safe_candidates=material_safe_count,
                ood_reasons=ood_reasons,
            )
        elif capped:
            outcome = SubstituteOutcome.RANKED_SUBSTITUTES
            rejection = None
        else:
            outcome = SubstituteOutcome.REJECTED_NO_SAFE_MATCH
            rejection = self._build_empty_rejection(
                checked=len(cal_result.ranked_candidates),
                gate_safe=gate_safe_count,
                material_safe=material_safe_count,
                safety_blocked=safety_blocked_count,
                material_mismatch=material_mismatch_count,
                interception_triggered=interception_triggered,
            )

        return SubstitutePlan(
            schema=SUBSTITUTE_PLAN_SCHEMA,
            outcome=outcome,
            interception_triggered=interception_triggered,
            cut_mode=cut_mode,
            eval_time_utc=eval_time_utc,
            config_hash=config_hash,
            temperature=float(cal_result.temperature),
            workpiece_group=wp,
            ranking_basis=RANKING_BASIS,
            confidence_policy=CONFIDENCE_POLICY,
            recommendations=capped,
            excluded=tuple(excluded),
            trigger=blocked_trigger,
            rejection=rejection,
            counts={
                "checked_candidates": len(cal_result.ranked_candidates),
                "safety_blocked": safety_blocked_count,
                "gate_safe": gate_safe_count,
                "material_mismatch": material_mismatch_count,
                "material_matching_safe": material_safe_count,
                "recommended": len(capped),
                "excluded_total": len(excluded),
            },
        )

    @staticmethod
    def _build_empty_rejection(
        *,
        checked: int,
        gate_safe: int,
        material_safe: int,
        safety_blocked: int,
        material_mismatch: int,
        interception_triggered: bool,
    ) -> RejectionSummary:
        if interception_triggered and gate_safe == 0:
            code = "ALL_CANDIDATES_BLOCKED_BY_BRITTLE_GATE"
            message = (
                "断续切削脆性拦截已触发，且全部候选均被涂层门裁决为高危；"
                "高危牌号不得留在可用位，且候选池中没有任何门控放行牌号，整单拒答。"
            )
        elif gate_safe > 0 and material_safe == 0:
            code = "NO_MATERIAL_MATCHING_SAFE_GRADE"
            message = (
                "存在门控放行的韧性牌号，但没有任何一个符合当前工件材质的推荐材料表；"
                "规则指定的替换牌号若材质不符也不得作为可用替补，整单拒答并列出排除依据。"
            )
        elif material_safe > 0:
            code = "NO_RANKED_SUBSTITUTE_AFTER_LIMIT"
            message = "通过安全与材质门槛的候选被排序上限全部截断，未产出可用替补。"
        else:
            code = "NO_ELIGIBLE_SUBSTITUTE"
            message = "没有候选通过安全与材质硬门槛，按拒答处理。"
        return RejectionSummary(
            reason_code=code,
            message=message,
            checked_candidates=checked,
            gate_safe_candidates=gate_safe,
            material_matching_safe_candidates=material_safe,
        )
