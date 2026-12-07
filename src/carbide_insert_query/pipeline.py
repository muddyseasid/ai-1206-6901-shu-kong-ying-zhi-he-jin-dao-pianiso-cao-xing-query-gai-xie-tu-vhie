"""End-to-end multi-module orchestration pipeline for carbide insert query rewriting."""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any

from carbide_insert_query.carbide_eval_probe import CarbideEvalProbeService, EvalReport
from carbide_insert_query.carbide_logit_cal import CalibrationConfig, CarbideLogitCalService
from carbide_insert_query.chipbreaker_norm import ChipbreakerNormService
from carbide_insert_query.coating_compat_gate import CoatingCompatGateService
from carbide_insert_query.coating_compat_gate.service import (
    normalize_cut_mode,
    normalize_workpiece_group,
)
from carbide_insert_query.grade_alias_dag import GradeAliasDagService, RewriteConfig
from carbide_insert_query.insert_audit_log import (
    AuditDecisionStatus,
    InsertAuditLogService,
)
from carbide_insert_query.insert_query_lexer import (
    InsertQueryLexerService,
    LexerConfig,
    TokenCategory,
)
from carbide_insert_query.substitute_planner import (
    SubstitutePlannerConfig,
    SubstitutePlannerService,
)
from carbide_insert_query.tool_edition_vault import ToolEditionVaultService
from carbide_insert_query.wal_store import WALConnectionManager, utc_now_iso


def default_project_root() -> Path:
    """Locate the repository root containing configs/ and sample_data/."""
    return Path(__file__).resolve().parents[2]


class CarbideQueryPipeline:
    """Coordinates all eight domain services and enforces edition cache invalidation."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        policy_path: str | Path | None = None,
        seed_path: str | Path | None = None,
    ) -> None:
        root = default_project_root()
        resolved_db = Path(
            db_path or os.environ.get("CARBIDE_DB_PATH") or (root / "data" / "carbide_vault.sqlite3")
        )
        resolved_policy = Path(
            policy_path or os.environ.get("CARBIDE_POLICY_PATH") or (root / "configs" / "carbide_policy.json")
        )
        resolved_seed = Path(
            seed_path or os.environ.get("CARBIDE_SEED_PATH") or (root / "configs" / "coating_catalog_seed.json")
        )

        self.project_root = root
        self.policy = json.loads(resolved_policy.read_text(encoding="utf-8"))
        self.seed_catalog = json.loads(resolved_seed.read_text(encoding="utf-8"))

        self.wal = WALConnectionManager(resolved_db)
        self.vault = ToolEditionVaultService(self.wal)
        self.vault.ensure_seeded(self.seed_catalog)

        self.lexer = InsertQueryLexerService(
            LexerConfig.from_dict(self.policy.get("lexer", {}))
        )
        self.chipbreaker = ChipbreakerNormService()
        self.alias_dag = GradeAliasDagService(
            RewriteConfig.from_dict(self.policy.get("rewrite_dag", {}))
        )
        self.coating_gate = CoatingCompatGateService(
            reject_overlapping_windows=bool(
                self.policy.get("coating_gate", {}).get("reject_overlapping_windows", True)
            )
        )
        self.logit_cal = CarbideLogitCalService(
            CalibrationConfig.from_dict(self.policy.get("calibration", {}))
        )
        self.substitute_planner = SubstitutePlannerService(
            SubstitutePlannerConfig.from_dict(self.policy.get("substitute_planner", {}))
        )
        self.audit_log = InsertAuditLogService(self.wal)
        self.eval_probe = CarbideEvalProbeService(
            default_k=int(self.policy.get("eval", {}).get("default_k", 5))
        )

        # Wire cross-module cache invalidation targets to tool_edition_vault
        self.vault.register_cache_target("grade_alias_dag", self.alias_dag)
        self.vault.register_cache_target("coating_compat_gate", self.coating_gate)
        self.vault.register_cache_target("insert_audit_log", self.audit_log)

    @staticmethod
    def _extract_grade_from_candidate(candidate_key: str) -> str:
        if "::" in candidate_key:
            return candidate_key.split("::", 1)[1].strip().upper()
        return candidate_key.strip().upper()

    def _synthesize_candidate_logits(
        self,
        tokens: tuple[Any, ...],
        rewrite_targets: list[str],
        grade_profiles: dict[str, Any],
        canonical_code: str | None,
    ) -> dict[str, float]:
        """Deterministically score known insert-grade candidates from domain token matches."""
        prefix = canonical_code or "CNMG120408-PM"
        known_grades = sorted(grade_profiles.keys()) or ["GC4325", "GC1125", "KC5010"]
        token_norms = {t.normalized.upper() for t in tokens}
        rewrite_upper = {r.upper() for r in rewrite_targets}

        domain_signal = any(
            t.category
            in {
                TokenCategory.ISO_CODE,
                TokenCategory.GRADE_TOKEN,
                TokenCategory.COATING_SLANG,
                TokenCategory.GEOMETRY_TERM,
            }
            for t in tokens
        )

        if not domain_signal and not rewrite_targets:
            # No carbide domain signal: produce low flat noise logits so OOD gate rejects cleanly
            return {f"{prefix}::{grade}": -3.5 - 0.1 * idx for idx, grade in enumerate(known_grades[:3])}

        logits: dict[str, float] = {}
        for idx, grade in enumerate(known_grades):
            score = 0.8 - 0.15 * idx
            if grade.upper() in token_norms:
                score += 4.2
            elif grade.upper() in rewrite_upper:
                score += 3.4
            logits[f"{prefix}::{grade}"] = round(score, 4)
        return logits

    def process_query(
        self,
        raw_query: str,
        cut_mode: str | None = None,
        workpiece_group: str | None = None,
        request_id: str | None = None,
        eval_time_utc: str | None = None,
        candidate_logits: dict[str, float] | None = None,
        use_receipt_cache: bool = True,
    ) -> dict[str, Any]:
        """Run full query lexing, geometry norm, DAG rewrite, calibration, gating, and auditing."""
        req_id = request_id or f"req-{uuid.uuid4().hex[:10]}"
        edition, is_canary = self.vault.resolve_edition_for_request(req_id)
        effective_mode = normalize_cut_mode(cut_mode, raw_query)
        effective_workpiece = normalize_workpiece_group(workpiece_group, raw_query)
        eval_ts = eval_time_utc or utc_now_iso()

        if use_receipt_cache and candidate_logits is None:
            cached_receipt = self.audit_log.lookup_cached_receipt(
                raw_query=raw_query,
                cut_mode=effective_mode,
                config_hash=edition.config_hash,
                eval_time_utc=eval_ts,
                workpiece_group=effective_workpiece,
            )
            if cached_receipt is not None:
                return {
                    "request_id": req_id,
                    "edition_id": edition.edition_id,
                    "edition_version": edition.version,
                    "config_hash": edition.config_hash,
                    "is_canary": is_canary,
                    "decision_status": cached_receipt.decision_status.value,
                    "blocked_reason": cached_receipt.blocked_reason,
                    "receipt_cache_hit": True,
                    "audit_receipt": cached_receipt.to_dict(),
                    **cached_receipt.payload,
                }

        lex_result = self.lexer.lex(raw_query)
        geometry_spec, slang_hint = self.chipbreaker.normalize_from_tokens(
            lex_result.tokens,
            lex_result.normalized_query,
        )

        expandable_terms: list[str] = []
        for tok in lex_result.tokens:
            if tok.category in {
                TokenCategory.COATING_SLANG,
                TokenCategory.GEOMETRY_TERM,
                TokenCategory.GRADE_TOKEN,
            }:
                expandable_terms.append(tok.normalized)

        alias_edges = edition.payload.get("alias_edges", [])
        rewrite_trees = self.alias_dag.expand_query_terms(
            expandable_terms,
            alias_edges,
            edition.config_hash,
        )
        all_rewrite_targets: list[str] = []
        for tree in rewrite_trees:
            for target in tree.canonical_targets():
                if target not in all_rewrite_targets:
                    all_rewrite_targets.append(target)

        grade_profiles = edition.payload.get("grade_profiles", {})
        logits_map = candidate_logits or self._synthesize_candidate_logits(
            lex_result.tokens,
            all_rewrite_targets,
            grade_profiles,
            geometry_spec.canonical_code if geometry_spec else None,
        )
        cal_result = self.logit_cal.calibrate_candidates(logits_map)

        top_grade = self._extract_grade_from_candidate(cal_result.top_candidate)
        if top_grade not in grade_profiles:
            for cand in all_rewrite_targets:
                if cand.upper() in grade_profiles:
                    top_grade = cand.upper()
                    break

        gate_windows = edition.payload.get("gate_windows", [])
        gate_result = self.coating_gate.evaluate(
            grade=top_grade,
            cut_mode=effective_mode,
            eval_time=eval_ts,
            grade_profiles=grade_profiles,
            raw_windows=gate_windows,
            config_hash=edition.config_hash,
            workpiece_group=effective_workpiece or None,
        )

        # Evaluate the coating gate for EVERY calibrated candidate under the
        # same request context so the substitute plan can remove all high-risk
        # grades (not merely the leading one) and enforce material conformance.
        grades_by_candidate = {
            candidate_key: self._extract_grade_from_candidate(candidate_key)
            for candidate_key in logits_map
        }
        candidate_gate_results = self.coating_gate.evaluate_many(
            grades_by_candidate=grades_by_candidate,
            cut_mode=effective_mode,
            eval_time=eval_ts,
            grade_profiles=grade_profiles,
            raw_windows=gate_windows,
            config_hash=edition.config_hash,
            workpiece_group=effective_workpiece or None,
        )
        substitute_plan = self.substitute_planner.build_plan(
            cal_result=cal_result,
            logits=logits_map,
            gate_results=candidate_gate_results,
            grade_profiles=grade_profiles,
            workpiece_group=effective_workpiece or None,
            cut_mode=effective_mode,
            eval_time_utc=eval_ts,
            config_hash=edition.config_hash,
        )
        plan_dict = substitute_plan.to_dict()

        if cal_result.is_ood:
            status = AuditDecisionStatus.REJECTED_OOD
            blocked_reason = ",".join(cal_result.ood_reasons)
        elif gate_result.blocked:
            status = AuditDecisionStatus.BLOCKED_BRITTLE
            blocked_reason = gate_result.reason_code
        elif geometry_spec is None:
            status = AuditDecisionStatus.DEGRADED_FALLBACK
            blocked_reason = "MISSING_ISO_GEOMETRY"
        else:
            status = AuditDecisionStatus.ALLOWED
            blocked_reason = ""

        payload = {
            "lexer": lex_result.to_dict(),
            "geometry": geometry_spec.to_dict() if geometry_spec else None,
            "slang_hint": slang_hint.to_dict(),
            "rewrite_trees": [t.to_dict() for t in rewrite_trees],
            "canonical_targets": all_rewrite_targets,
            "calibration": cal_result.to_dict(),
            "coating_gate": gate_result.to_dict(),
            # Substitute ranking / explicit rejection receipt with rationale.
            "substitute_plan": plan_dict,
            "substitutes": [item.to_dict() for item in substitute_plan.recommendations],
            "substitute_grades": [item.grade for item in substitute_plan.recommendations],
            "substitute_outcome": substitute_plan.outcome.value,
            "workpiece_group": effective_workpiece or None,
        }

        receipt = self.audit_log.record_receipt(
            request_id=req_id,
            raw_query=raw_query,
            cut_mode=effective_mode,
            config_hash=edition.config_hash,
            decision_status=status,
            blocked_reason=blocked_reason,
            payload=payload,
            eval_time_utc=eval_ts,
            workpiece_group=effective_workpiece,
        )

        return {
            "request_id": req_id,
            "edition_id": edition.edition_id,
            "edition_version": edition.version,
            "config_hash": edition.config_hash,
            "is_canary": is_canary,
            "decision_status": status.value,
            "blocked_reason": blocked_reason,
            "receipt_cache_hit": False,
            "audit_receipt": receipt.to_dict(),
            **payload,
        }

    def resolve_substitute_plan(
        self,
        candidate_logits: dict[str, float],
        cut_mode: str | None = None,
        workpiece_group: str | None = None,
        eval_time_utc: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Run calibration + per-candidate gate + substitute planning only.

        This is the lightweight, audit-free entry point for callers that already
        hold candidate logits and want the ranked-substitute/rejection receipt
        contract without lexing or ledger writes.
        """
        req_id = request_id or f"req-{uuid.uuid4().hex[:10]}"
        edition, _ = self.vault.resolve_edition_for_request(req_id)
        effective_mode = normalize_cut_mode(cut_mode, "")
        effective_workpiece = normalize_workpiece_group(workpiece_group)
        eval_ts = eval_time_utc or utc_now_iso()
        grade_profiles = edition.payload.get("grade_profiles", {})
        gate_windows = edition.payload.get("gate_windows", [])

        cal_result = self.logit_cal.calibrate_candidates(candidate_logits)
        grades_by_candidate = {
            key: self._extract_grade_from_candidate(key) for key in candidate_logits
        }
        gate_results = self.coating_gate.evaluate_many(
            grades_by_candidate=grades_by_candidate,
            cut_mode=effective_mode,
            eval_time=eval_ts,
            grade_profiles=grade_profiles,
            raw_windows=gate_windows,
            config_hash=edition.config_hash,
            workpiece_group=effective_workpiece or None,
        )
        plan = self.substitute_planner.build_plan(
            cal_result=cal_result,
            logits=candidate_logits,
            gate_results=gate_results,
            grade_profiles=grade_profiles,
            workpiece_group=effective_workpiece or None,
            cut_mode=effective_mode,
            eval_time_utc=eval_ts,
            config_hash=edition.config_hash,
        )
        return {
            "request_id": req_id,
            "edition_id": edition.edition_id,
            "config_hash": edition.config_hash,
            "workpiece_group": effective_workpiece or None,
            "calibration": cal_result.to_dict(),
            "substitute_plan": plan.to_dict(),
        }

    def publish_and_invalidate(
        self,
        edition_id: str,
        payload: dict[str, Any],
        expected_version: int,
        description: str = "",
        activate: bool = True,
    ) -> dict[str, Any]:
        """Publish a new dictionary edition and return snapshot + invalidation event."""
        snapshot, event = self.vault.publish_edition(
            edition_id=edition_id,
            payload=payload,
            expected_version=expected_version,
            description=description,
            activate=activate,
        )
        return {
            "edition": snapshot.to_dict(),
            "invalidation_event": event.to_dict() if event else None,
            "state": self.vault.get_state().to_dict(),
        }

    def start_canary_rollout(
        self,
        canary_edition_id: str,
        canary_ratio: float,
        expected_version: int,
    ) -> dict[str, Any]:
        """Enable deterministic canary routing for an edition."""
        state, event = self.vault.start_canary(
            canary_edition_id=canary_edition_id,
            canary_ratio=canary_ratio,
            expected_version=expected_version,
        )
        return {
            "state": state.to_dict(),
            "invalidation_event": event.to_dict(),
        }

    def rollback_to_edition(
        self,
        target_edition_id: str,
        expected_version: int,
        reason: str = "MANUAL_ROLLBACK",
    ) -> dict[str, Any]:
        """Roll back active dictionary edition and clear downstream caches."""
        state, event = self.vault.rollback_edition(
            target_edition_id=target_edition_id,
            expected_version=expected_version,
            reason=reason,
        )
        return {
            "state": state.to_dict(),
            "invalidation_event": event.to_dict(),
        }

    def evaluate_cases(self, cases: list[dict[str, Any]], k: int | None = None) -> EvalReport:
        """Run offline MRR/NDCG@k probe across evaluation query cases."""
        return self.eval_probe.evaluate_dataset(cases, k=k)

    def run_demo_suite(self, sample_dir: Path | None = None) -> dict[str, Any]:
        """Run standard operational walkthrough across query rewrite, edition publish, and eval."""
        sdir = sample_dir or (self.project_root / "sample_data")
        queries_doc = json.loads((sdir / "machinist_queries_dirty.json").read_text(encoding="utf-8"))
        editions_doc = json.loads((sdir / "coating_editions_dirty.json").read_text(encoding="utf-8"))
        eval_doc = json.loads((sdir / "eval_queries_mixed.json").read_text(encoding="utf-8"))

        first_query = queries_doc["queries"][0]
        res_first = self.process_query(
            raw_query=first_query["raw_query"],
            cut_mode=first_query["cut_mode"],
            workpiece_group=first_query["workpiece_group"],
            request_id=first_query["request_id"],
            eval_time_utc=first_query["eval_time_utc"],
            candidate_logits=first_query["candidate_logits"],
        )

        # Warm receipt cache on repeat lookup
        res_cached = self.process_query(
            raw_query=first_query["raw_query"],
            cut_mode=first_query["cut_mode"],
            workpiece_group=first_query["workpiece_group"],
            request_id="req-std-001-repeat",
            eval_time_utc=first_query["eval_time_utc"],
        )

        state_before = self.vault.get_state()
        cyclic_ed = editions_doc["cyclic_edition"]
        pub_result = self.publish_and_invalidate(
            edition_id=f"{cyclic_ed['edition_id']}-{uuid.uuid4().hex[:4]}",
            payload=cyclic_ed,
            expected_version=state_before.active_version,
            description=cyclic_ed["description"],
            activate=True,
        )

        eval_report = self.evaluate_cases(eval_doc["mixed_cases"], k=5)
        chain_report = self.audit_log.verify_chain()

        return {
            "initial_query_outcome": res_first["decision_status"],
            "initial_config_hash": res_first["config_hash"],
            "initial_substitute_outcome": res_first.get("substitute_outcome"),
            "initial_substitute_grades": res_first.get("substitute_grades", []),
            "repeat_cache_hit": res_cached["receipt_cache_hit"],
            "published_config_hash": pub_result["state"]["active_config_hash"],
            "notified_modules": pub_result["invalidation_event"]["notified_modules"],
            "audit_chain_valid": chain_report.valid,
            "audit_total_entries": chain_report.total_entries,
            "eval_summary": {
                "overall_status": eval_report.overall_status.value,
                "valid_queries": eval_report.valid_queries,
                "empty_relevant_count": eval_report.empty_relevant_count,
                "mrr_valid_only": round(eval_report.mrr_valid_only, 4),
                "ndcg_at_k_valid_only": round(eval_report.ndcg_at_k_valid_only, 4),
            },
        }

    def run_degraded_suite(self, sample_dir: Path | None = None) -> dict[str, Any]:
        """Run dirty-data, brittle-block, extreme-logit, OOD, overlap, and lock-conflict suite."""
        sdir = sample_dir or (self.project_root / "sample_data")
        queries_doc = json.loads((sdir / "machinist_queries_dirty.json").read_text(encoding="utf-8"))
        editions_doc = json.loads((sdir / "coating_editions_dirty.json").read_text(encoding="utf-8"))
        eval_doc = json.loads((sdir / "eval_queries_mixed.json").read_text(encoding="utf-8"))

        query_outcomes = []
        for q in queries_doc["queries"]:
            out = self.process_query(
                raw_query=q["raw_query"],
                cut_mode=q["cut_mode"],
                workpiece_group=q["workpiece_group"],
                request_id=q["request_id"],
                eval_time_utc=q["eval_time_utc"],
                candidate_logits=q["candidate_logits"],
            )
            query_outcomes.append(
                {
                    "request_id": q["request_id"],
                    "decision_status": out["decision_status"],
                    "blocked_reason": out["blocked_reason"],
                    "span_roundtrip_ok": out["lexer"]["span_roundtrip_ok"],
                    "is_ood": out["calibration"]["is_ood"],
                    "substitute_outcome": out.get("substitute_outcome"),
                    "substitute_grades": out.get("substitute_grades", []),
                    "rejection_reason": (
                        (out.get("substitute_plan") or {}).get("rejection") or {}
                    ).get("reason_code"),
                    "interception_triggered": (
                        (out.get("substitute_plan") or {}).get("interception_triggered")
                    ),
                }
            )

        # Overlapping policy window conflict check
        overlap_rules = self.coating_gate.parse_rules(editions_doc["overlapping_gate_windows"])
        overlaps = self.coating_gate.detect_window_overlaps(overlap_rules)

        # Cyclic alias Tarjan SCC condensation check
        cyclic_tree = self.alias_dag.expand_term(
            "黄皮",
            editions_doc["cyclic_edition"]["alias_edges"],
            "degraded-probe-hash",
        )

        # Stale optimistic lock rejection check
        current_state = self.vault.get_state()
        stale_rejected = False
        try:
            self.vault.publish_edition(
                edition_id="ed-stale-reject",
                payload=editions_doc["cyclic_edition"],
                expected_version=max(0, current_state.active_version - 1),
            )
        except Exception:
            stale_rejected = True

        all_neg_report = self.evaluate_cases(eval_doc["all_negative_bucket_cases"], k=5)
        return {
            "query_outcomes": query_outcomes,
            "overlapping_window_conflicts": [c.to_dict() for c in overlaps],
            "collapsed_cycle_count": len(cyclic_tree.collapsed_cycles),
            "stale_version_rejected": stale_rejected,
            "all_negative_eval_status": all_neg_report.overall_status.value,
        }
