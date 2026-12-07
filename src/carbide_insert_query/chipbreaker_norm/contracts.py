"""Data contracts for ISO 1832 carbide insert geometry and chipbreaker specifications."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class ChipbreakerDuty(str, Enum):
    """Machining duty classification derived from chipbreaker geometry."""

    FINISHING = "FINISHING"
    MEDIUM = "MEDIUM"
    ROUGHING = "ROUGHING"
    HEAVY_ROUGHING = "HEAVY_ROUGHING"
    FLAT_TOP = "FLAT_TOP"


class GeometryValidationError(ValueError):
    """Raised when an insert specification is physically impossible or unparseable."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"[{code}] {message}")


@dataclass(frozen=True)
class SlangGeometryHint:
    """Partial geometry parameters extracted from shop-floor Chinese slang."""

    shape_code: str | None = None
    approach_angle_kr_deg: float | None = None
    nose_radius_mm: float | None = None
    duty_class: ChipbreakerDuty | None = None
    matched_terms: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "shape_code": self.shape_code,
            "approach_angle_kr_deg": self.approach_angle_kr_deg,
            "nose_radius_mm": self.nose_radius_mm,
            "duty_class": self.duty_class.value if self.duty_class else None,
            "matched_terms": list(self.matched_terms),
        }


@dataclass(frozen=True)
class NormalizedInsertSpec:
    """Normalized physical geometry and chipbreaker profile for a carbide insert."""

    canonical_code: str
    shape_code: str
    shape_angle_deg: float | None
    approach_angle_kr_deg: float
    clearance_code: str
    clearance_angle_deg: float
    tolerance_code: str
    clamping_code: str
    inscribed_circle_mm: float
    cutting_edge_length_mm: float
    thickness_mm: float
    nose_radius_mm: float
    chipbreaker_code: str
    duty_class: ChipbreakerDuty
    is_negative_rake: bool
    source_kind: str
    warnings: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "canonical_code": self.canonical_code,
            "shape_code": self.shape_code,
            "shape_angle_deg": self.shape_angle_deg,
            "approach_angle_kr_deg": self.approach_angle_kr_deg,
            "clearance_code": self.clearance_code,
            "clearance_angle_deg": self.clearance_angle_deg,
            "tolerance_code": self.tolerance_code,
            "clamping_code": self.clamping_code,
            "inscribed_circle_mm": self.inscribed_circle_mm,
            "cutting_edge_length_mm": self.cutting_edge_length_mm,
            "thickness_mm": self.thickness_mm,
            "nose_radius_mm": self.nose_radius_mm,
            "chipbreaker_code": self.chipbreaker_code,
            "duty_class": self.duty_class.value,
            "is_negative_rake": self.is_negative_rake,
            "source_kind": self.source_kind,
            "warnings": list(self.warnings),
        }
