"""Brittle coating mis-substitution blocker with timezone-aware UTC half-open windows."""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

from carbide_insert_query.coating_compat_gate.contracts import (
    CoatingCheckResult,
    CoatingGateError,
    GateAction,
    GateWindowRule,
    InvalidTimezoneError,
    WindowOverlapConflict,
)
from carbide_insert_query.tool_edition_vault.contracts import EditionChangeEvent

BRITTLE_COATING_CLASSES = frozenset({"CERAMIC", "CERMET", "THICK_CVD", "CBN"})
IMPACT_CUT_MODES = frozenset({"INTERRUPTED", "HEAVY_INTERRUPTED", "SLOTTING_IMPACT"})


def parse_utc_timestamp(ts: str | datetime) -> datetime:
    """Parse an ISO-8601 timestamp string or aware datetime and normalize to UTC."""
    if isinstance(ts, datetime):
        dt = ts
    elif isinstance(ts, str):
        raw = ts.strip()
        if raw.endswith("Z") or raw.endswith("z"):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError as exc:
            raise InvalidTimezoneError(f"Invalid ISO-8601 timestamp: {ts!r}") from exc
    else:
        raise InvalidTimezoneError(f"Unsupported timestamp type: {type(ts).__name__}")

    if dt.tzinfo is None or dt.utcoffset() is None:
        raise InvalidTimezoneError(
            f"Timestamp must carry explicit timezone offset (e.g. 'Z' or '+08:00'): {ts!r}"
        )
    return dt.astimezone(timezone.utc)


def normalize_cut_mode(raw_mode: str | None, query_text: str = "") -> str:
    """Infer standardized cutting impact mode from explicit parameter or query text."""
    if raw_mode:
        upper = raw_mode.strip().upper()
        aliases = {
            "断续": "INTERRUPTED",
            "断续切削": "INTERRUPTED",
            "断续粗车": "INTERRUPTED",
            "重断续": "HEAVY_INTERRUPTED",
            "重切削": "HEAVY_INTERRUPTED",
            "连续": "CONTINUOUS",
            "连续切削": "CONTINUOUS",
        }
        return aliases.get(raw_mode.strip(), upper)

    if any(k in query_text for k in ("重断续", "重粗车断续", "强冲击")):
        return "HEAVY_INTERRUPTED"
    if any(k in query_text for k in ("断续", "断续切削", "断续铣削", "键槽")):
        return "INTERRUPTED"
    return "CONTINUOUS"


# Shop-floor workpiece descriptions -> ISO 513 material groups.  More specific
# keywords must be listed before generic ones (e.g. 不锈钢 before 钢).
_WORKPIECE_MATERIAL_ALIASES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("不锈钢", "不锈铁", "stainless"), "ISO-M"),
    (("高温合金", "钛合金", "镍基", "耐热合金", "钛材", "钛", "inconel", "gh4169", "tc4", "ti6al4v"), "ISO-S"),
    (("铸铁", "灰口铸铁", "灰铁", "球墨铸铁", "球铁", "生铁", "cast iron"), "ISO-K"),
    (("淬硬钢", "硬钢", "工具钢", "模具钢", "淬火钢", " hardened"), "ISO-H"),
    (("铝合金", "铝件", "铝材", "黄铜", "青铜", "铜件", "有色金属", "铝", "铜", "aluminum", "copper"), "ISO-N"),
    (
        ("45号钢", "45#", "45钢", "碳钢", "碳素钢", "合金钢", "结构钢", "钢件", "钢材", "钢", "steel"),
        "ISO-P",
    ),
)

_ISO_GROUP_RE = re.compile(r"ISO\s*[-_]?\s*([PMKSHN])(?![A-Za-z0-9])", re.IGNORECASE)
_UNSPECIFIED_WORKPIECE = {"", "UNKNOWN", "ANY", "NA", "N/A", "NONE", "未知", "未指定", "不详"}


def normalize_workpiece_group(raw_group: str | None, query_text: str = "") -> str:
    """Normalize an explicit workpiece group (or shop-floor material text) to an ISO group.

    Returns a canonical ``ISO-X`` code, ``""`` when the material is genuinely
    unspecified, or the uppercased raw value when it cannot be mapped (strict
    material membership then fails safely instead of silently matching).
    """
    explicit = str(raw_group or "").strip()
    if explicit:
        upper = explicit.upper()
        if upper in _UNSPECIFIED_WORKPIECE:
            explicit = ""
        else:
            match = _ISO_GROUP_RE.search(explicit)
            if match:
                return f"ISO-{match.group(1).upper()}"
            if len(upper) == 1 and upper in {"P", "M", "K", "S", "H", "N"}:
                return f"ISO-{upper}"

    haystack = f"{explicit} {query_text or ''}"
    if haystack.strip():
        lowered = haystack.lower()
        for keywords, group in _WORKPIECE_MATERIAL_ALIASES:
            for keyword in keywords:
                if keyword.lower() in lowered:
                    return group

    if explicit:
        return explicit.upper()
    return ""


class CoatingCompatGateService:
    """Evaluates brittle coating safety and strict UTC [start, end) effective windows."""

    def __init__(self, reject_overlapping_windows: bool = True) -> None:
        self.reject_overlapping_windows = reject_overlapping_windows
        self._decision_cache: dict[tuple[str, str, str, str], CoatingCheckResult] = {}
        self.invalidation_count: int = 0

    def cache_size(self) -> int:
        """Return number of cached gate evaluations currently held."""
        return len(self._decision_cache)

    def on_edition_changed(self, event: EditionChangeEvent) -> int:
        """Evict all cached coating gate decisions whose config_hash is superseded."""
        stale_keys = [
            key for key in self._decision_cache if key[3] != event.new_config_hash
        ]
        for key in stale_keys:
            del self._decision_cache[key]
        self.invalidation_count += 1
        return len(stale_keys)

    @staticmethod
    def parse_rules(raw_windows: Iterable[GateWindowRule | dict[str, Any]]) -> list[GateWindowRule]:
        """Convert raw dictionary window rules into validated UTC half-open GateWindowRule objects."""
        parsed: list[GateWindowRule] = []
        for item in raw_windows:
            if isinstance(item, GateWindowRule):
                rule = item
            else:
                start_utc = parse_utc_timestamp(item["start_utc"])
                end_utc = parse_utc_timestamp(item["end_utc"])
                if end_utc <= start_utc:
                    raise CoatingGateError(
                        f"Rule {item.get('rule_id')} has invalid window: end_utc <= start_utc"
                    )
                rule = GateWindowRule(
                    rule_id=str(item["rule_id"]),
                    coating_class=str(item["coating_class"]).upper(),
                    cut_mode=str(item["cut_mode"]).upper(),
                    action=GateAction(str(item.get("action", "BLOCK")).upper()),
                    replacement_grade=str(item.get("replacement_grade", "GC1125")),
                    reason_code=str(item.get("reason_code", "BRITTLE_COATING_GATE")),
                    start_utc=start_utc,
                    end_utc=end_utc,
                )
            parsed.append(rule)
        return parsed

    @staticmethod
    def detect_window_overlaps(rules: Iterable[GateWindowRule]) -> list[WindowOverlapConflict]:
        """Detect overlapping half-open [start, end) windows within identical (coating_class, cut_mode)."""
        grouped: dict[tuple[str, str], list[GateWindowRule]] = defaultdict(list)
        for rule in rules:
            grouped[(rule.coating_class, rule.cut_mode)].append(rule)

        conflicts: list[WindowOverlapConflict] = []
        for (coating_cls, cut_mode), group in sorted(grouped.items()):
            ordered = sorted(group, key=lambda r: (r.start_utc, r.end_utc, r.rule_id))
            for idx in range(len(ordered)):
                a = ordered[idx]
                for jdx in range(idx + 1, len(ordered)):
                    b = ordered[jdx]
                    # Strictly half-open [start, end): adjacent [T1, T2) and [T2, T3) do NOT overlap
                    if b.start_utc < a.end_utc and a.start_utc < b.end_utc:
                        conflicts.append(
                            WindowOverlapConflict(
                                coating_class=coating_cls,
                                cut_mode=cut_mode,
                                rule_a=a.rule_id,
                                rule_b=b.rule_id,
                                overlap_start_utc=max(a.start_utc, b.start_utc),
                                overlap_end_utc=min(a.end_utc, b.end_utc),
                            )
                        )
        return conflicts

    def evaluate(
        self,
        grade: str,
        cut_mode: str,
        eval_time: str | datetime,
        grade_profiles: dict[str, dict[str, Any]],
        raw_windows: Iterable[GateWindowRule | dict[str, Any]],
        config_hash: str,
        workpiece_group: str | None = None,
    ) -> CoatingCheckResult:
        """Check whether a candidate grade is safe under cut_mode at eval_time under config_hash."""
        eval_utc = parse_utc_timestamp(eval_time)
        eval_utc_str = eval_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        norm_grade = grade.strip().upper()
        norm_mode = normalize_cut_mode(cut_mode)

        cache_key = (norm_grade, norm_mode, eval_utc_str, config_hash)
        cached = self._decision_cache.get(cache_key)
        if cached is not None:
            return CoatingCheckResult(
                grade=cached.grade,
                coating_class=cached.coating_class,
                cut_mode=cached.cut_mode,
                eval_time_utc=cached.eval_time_utc,
                config_hash=cached.config_hash,
                action=cached.action,
                blocked=cached.blocked,
                reason_code=cached.reason_code,
                safe_replacement_grade=cached.safe_replacement_grade,
                matched_rule_id=cached.matched_rule_id,
                overlap_conflicts=cached.overlap_conflicts,
                cache_hit=True,
            )

        rules = self.parse_rules(raw_windows)
        conflicts = self.detect_window_overlaps(rules)

        profile = grade_profiles.get(norm_grade) or {}
        coating_class = str(profile.get("coating_class", "UNKNOWN")).upper()
        safe_fallback = str(profile.get("safe_fallback", "GC1125"))

        relevant_conflicts = tuple(
            c
            for c in conflicts
            if c.coating_class == coating_class and c.cut_mode == norm_mode
        )
        if relevant_conflicts and self.reject_overlapping_windows:
            result = CoatingCheckResult(
                grade=norm_grade,
                coating_class=coating_class,
                cut_mode=norm_mode,
                eval_time_utc=eval_utc_str,
                config_hash=config_hash,
                action=GateAction.OVERLAP_CONFLICT,
                blocked=True,
                reason_code="POLICY_WINDOW_OVERLAP_CONFLICT",
                safe_replacement_grade=safe_fallback,
                matched_rule_id=relevant_conflicts[0].rule_a,
                overlap_conflicts=relevant_conflicts,
                cache_hit=False,
            )
            self._decision_cache[cache_key] = result
            return result

        # Find all rules matching (coating_class, cut_mode) whose [start, end) contains eval_utc
        active_matches = [
            rule
            for rule in rules
            if rule.coating_class == coating_class
            and rule.cut_mode == norm_mode
            and rule.contains(eval_utc)
        ]

        if active_matches:
            chosen = sorted(
                active_matches,
                key=lambda r: (0 if r.action == GateAction.BLOCK else 1, r.rule_id),
            )[0]
            result = CoatingCheckResult(
                grade=norm_grade,
                coating_class=coating_class,
                cut_mode=norm_mode,
                eval_time_utc=eval_utc_str,
                config_hash=config_hash,
                action=chosen.action,
                blocked=(chosen.action == GateAction.BLOCK),
                reason_code=chosen.reason_code,
                safe_replacement_grade=chosen.replacement_grade,
                matched_rule_id=chosen.rule_id,
                overlap_conflicts=tuple(conflicts),
                cache_hit=False,
            )
            self._decision_cache[cache_key] = result
            return result

        # Fallback intrinsic safety check when brittle coating meets impact cut mode
        if coating_class in BRITTLE_COATING_CLASSES and norm_mode in IMPACT_CUT_MODES:
            result = CoatingCheckResult(
                grade=norm_grade,
                coating_class=coating_class,
                cut_mode=norm_mode,
                eval_time_utc=eval_utc_str,
                config_hash=config_hash,
                action=GateAction.BLOCK,
                blocked=True,
                reason_code=f"INTRINSIC_BRITTLE_{coating_class}_IN_{norm_mode}",
                safe_replacement_grade=safe_fallback,
                matched_rule_id=None,
                overlap_conflicts=tuple(conflicts),
                cache_hit=False,
            )
            self._decision_cache[cache_key] = result
            return result

        # Optional workpiece suitability warning
        recommended = [str(m).upper() for m in profile.get("recommended_materials", ())]
        if workpiece_group and recommended and workpiece_group.upper() not in recommended:
            result = CoatingCheckResult(
                grade=norm_grade,
                coating_class=coating_class,
                cut_mode=norm_mode,
                eval_time_utc=eval_utc_str,
                config_hash=config_hash,
                action=GateAction.WARN,
                blocked=False,
                reason_code="WORKPIECE_MATERIAL_SUBOPTIMAL",
                safe_replacement_grade=safe_fallback,
                matched_rule_id=None,
                overlap_conflicts=tuple(conflicts),
                cache_hit=False,
            )
            self._decision_cache[cache_key] = result
            return result

        result = CoatingCheckResult(
            grade=norm_grade,
            coating_class=coating_class,
            cut_mode=norm_mode,
            eval_time_utc=eval_utc_str,
            config_hash=config_hash,
            action=GateAction.ALLOW,
            blocked=False,
            reason_code="COMPATIBLE",
            safe_replacement_grade=None,
            matched_rule_id=None,
            overlap_conflicts=tuple(conflicts),
            cache_hit=False,
        )
        self._decision_cache[cache_key] = result
        return result

    def evaluate_many(
        self,
        grades_by_candidate: Mapping[str, str],
        cut_mode: str,
        eval_time: str | datetime,
        grade_profiles: dict[str, dict[str, Any]],
        raw_windows: Iterable[GateWindowRule | dict[str, Any]],
        config_hash: str,
        workpiece_group: str | None = None,
    ) -> dict[str, CoatingCheckResult]:
        """Evaluate the gate for every ``candidate_key -> grade`` mapping.

        Each candidate is judged under the same request context so the
        substitute planner can enforce the safety filter uniformly; the
        per-grade decision cache keeps repeated grades cheap.
        """
        return {
            candidate_key: self.evaluate(
                grade=grade,
                cut_mode=cut_mode,
                eval_time=eval_time,
                grade_profiles=grade_profiles,
                raw_windows=raw_windows,
                config_hash=config_hash,
                workpiece_group=workpiece_group,
            )
            for candidate_key, grade in grades_by_candidate.items()
        }
