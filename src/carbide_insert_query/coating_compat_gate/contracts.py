"""Data contracts for brittle coating compatibility gating and UTC effective windows."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any


class GateAction(str, Enum):
    """Decision status emitted by the coating compatibility gate."""

    ALLOW = "ALLOW"
    WARN = "WARN"
    BLOCK = "BLOCK"
    OVERLAP_CONFLICT = "OVERLAP_CONFLICT"


class CoatingGateError(ValueError):
    """Base error for invalid coating gate rules or evaluation parameters."""


class InvalidTimezoneError(CoatingGateError):
    """Raised when a timestamp lacks explicit timezone offset information."""


@dataclass(frozen=True)
class GateWindowRule:
    """Coating compatibility rule bound to a strict UTC half-open window [start, end)."""

    rule_id: str
    coating_class: str
    cut_mode: str
    action: GateAction
    replacement_grade: str
    reason_code: str
    start_utc: datetime
    end_utc: datetime

    def contains(self, eval_time_utc: datetime) -> bool:
        """Evaluate strict half-open membership: start_utc <= eval_time_utc < end_utc."""
        return self.start_utc <= eval_time_utc < self.end_utc

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "coating_class": self.coating_class,
            "cut_mode": self.cut_mode,
            "action": self.action.value,
            "replacement_grade": self.replacement_grade,
            "reason_code": self.reason_code,
            "start_utc": self.start_utc.isoformat(),
            "end_utc": self.end_utc.isoformat(),
        }


@dataclass(frozen=True)
class WindowOverlapConflict:
    """Diagnostic record identifying two overlapping rules in the same coating/mode scope."""

    coating_class: str
    cut_mode: str
    rule_a: str
    rule_b: str
    overlap_start_utc: datetime
    overlap_end_utc: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "coating_class": self.coating_class,
            "cut_mode": self.cut_mode,
            "rule_a": self.rule_a,
            "rule_b": self.rule_b,
            "overlap_start_utc": self.overlap_start_utc.isoformat(),
            "overlap_end_utc": self.overlap_end_utc.isoformat(),
        }


@dataclass(frozen=True)
class CoatingCheckResult:
    """Outcome of coating compatibility and effective window verification."""

    grade: str
    coating_class: str
    cut_mode: str
    eval_time_utc: str
    config_hash: str
    action: GateAction
    blocked: bool
    reason_code: str
    safe_replacement_grade: str | None
    matched_rule_id: str | None = None
    overlap_conflicts: tuple[WindowOverlapConflict, ...] = field(default_factory=tuple)
    cache_hit: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "grade": self.grade,
            "coating_class": self.coating_class,
            "cut_mode": self.cut_mode,
            "eval_time_utc": self.eval_time_utc,
            "config_hash": self.config_hash,
            "action": self.action.value,
            "blocked": self.blocked,
            "reason_code": self.reason_code,
            "safe_replacement_grade": self.safe_replacement_grade,
            "matched_rule_id": self.matched_rule_id,
            "overlap_conflicts": [c.to_dict() for c in self.overlap_conflicts],
            "cache_hit": self.cache_hit,
        }
