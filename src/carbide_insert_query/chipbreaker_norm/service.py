"""ISO 1832 geometry parser, shop-slang physical mapper, and dimensional validator."""

from __future__ import annotations

import re
from typing import Sequence

from carbide_insert_query.chipbreaker_norm.contracts import (
    ChipbreakerDuty,
    GeometryValidationError,
    NormalizedInsertSpec,
    SlangGeometryHint,
)
from carbide_insert_query.insert_query_lexer.contracts import LexedToken, TokenCategory

# Shape code -> (included_angle_deg, default_approach_angle_kr_deg, edge_to_ic_ratio)
SHAPE_SPEC_TABLE: dict[str, tuple[float | None, float, float]] = {
    "C": (80.0, 95.0, 1.015),
    "D": (55.0, 93.0, 1.220),
    "W": (80.0, 95.0, 0.680),
    "S": (90.0, 75.0, 1.000),
    "T": (60.0, 91.0, 1.732),
    "V": (35.0, 93.0, 1.745),
    "R": (None, 45.0, 1.000),
}

CLEARANCE_ANGLE_TABLE: dict[str, float] = {
    "N": 0.0,
    "B": 5.0,
    "C": 7.0,
    "P": 11.0,
    "E": 20.0,
}

# Inscribed circle iC (mm) keyed by (shape, size_digits) -> iC_mm
IC_BY_SHAPE_SIZE: dict[tuple[str, str], float] = {
    ("C", "06"): 6.35,
    ("C", "09"): 9.525,
    ("C", "12"): 12.70,
    ("C", "16"): 15.875,
    ("C", "19"): 19.05,
    ("D", "07"): 6.35,
    ("D", "11"): 9.525,
    ("D", "15"): 12.70,
    ("W", "04"): 6.35,
    ("W", "06"): 9.525,
    ("W", "08"): 12.70,
    ("S", "09"): 9.525,
    ("S", "12"): 12.70,
    ("S", "15"): 15.875,
    ("T", "11"): 6.35,
    ("T", "16"): 9.525,
    ("T", "22"): 12.70,
    ("V", "11"): 6.35,
    ("V", "16"): 9.525,
    ("R", "08"): 8.00,
    ("R", "10"): 10.00,
    ("R", "12"): 12.00,
}

THICKNESS_TABLE_MM: dict[str, float] = {
    "01": 1.59,
    "T1": 1.98,
    "02": 2.38,
    "03": 3.18,
    "T3": 3.97,
    "04": 4.76,
    "05": 5.56,
    "06": 6.35,
    "07": 7.94,
    "09": 9.52,
}

RADIUS_TABLE_MM: dict[str, float] = {
    "01": 0.1,
    "02": 0.2,
    "04": 0.4,
    "08": 0.8,
    "12": 1.2,
    "16": 1.6,
    "24": 2.4,
    "M0": 0.0,
    "00": 0.0,
}

CHIPBREAKER_DUTY_MAP: dict[str, ChipbreakerDuty] = {
    "FF": ChipbreakerDuty.FINISHING,
    "MF": ChipbreakerDuty.FINISHING,
    "PF": ChipbreakerDuty.FINISHING,
    "SF": ChipbreakerDuty.FINISHING,
    "FM": ChipbreakerDuty.FINISHING,
    "MM": ChipbreakerDuty.MEDIUM,
    "PM": ChipbreakerDuty.MEDIUM,
    "QM": ChipbreakerDuty.MEDIUM,
    "SM": ChipbreakerDuty.MEDIUM,
    "KM": ChipbreakerDuty.MEDIUM,
    "MR": ChipbreakerDuty.ROUGHING,
    "PR": ChipbreakerDuty.ROUGHING,
    "KR": ChipbreakerDuty.ROUGHING,
    "HR": ChipbreakerDuty.HEAVY_ROUGHING,
    "HM": ChipbreakerDuty.HEAVY_ROUGHING,
    "FLAT": ChipbreakerDuty.FLAT_TOP,
}

ISO_FULL_PATTERN = re.compile(
    r"^([CDRSTVW])([BNCEP])([EGKMU])([AGMNTW])(\d{2})([T\d]{2})([M\d]{2})(?:-([A-Z0-9]{1,4}))?$",
    re.IGNORECASE,
)
ISO_PREFIX_ONLY = re.compile(r"^([CDRSTVW])([BNCEP])([EGKMU])([AGMNTW])$", re.IGNORECASE)
SLANG_RADIUS_RE = re.compile(r"(?:R|r|刀尖)\s*([0-2](?:\.\d{1,2})?)")


class ChipbreakerNormService:
    """Physical normalizer for ISO 1832 carbide inserts and machining chipbreakers."""

    def extract_slang_hints(self, text: str) -> SlangGeometryHint:
        """Extract partial shape, approach angle, nose radius, and duty from shop slang."""
        matched: list[str] = []
        shape_code: str | None = None
        kr_deg: float | None = None
        duty: ChipbreakerDuty | None = None
        nose_radius: float | None = None

        if "80度菱形" in text or "C型" in text:
            shape_code = "C"
            kr_deg = 95.0
            matched.append("80度菱形")
        elif "桃形" in text or "W型" in text:
            shape_code = "W"
            kr_deg = 95.0
            matched.append("桃形刀片")
        elif "55度菱形" in text or "D型" in text:
            shape_code = "D"
            kr_deg = 93.0
            matched.append("55度菱形")
        elif "35度菱形" in text or "V型" in text:
            shape_code = "V"
            kr_deg = 93.0
            matched.append("35度菱形")

        if "精车" in text or "精加工" in text:
            duty = ChipbreakerDuty.FINISHING
            matched.append("精车")
        elif "重粗" in text or "重切削" in text:
            duty = ChipbreakerDuty.HEAVY_ROUGHING
            matched.append("重粗车")
        elif "半精" in text:
            duty = ChipbreakerDuty.MEDIUM
            matched.append("半精车")
        elif "粗车" in text:
            duty = ChipbreakerDuty.ROUGHING
            matched.append("粗车")

        rad_match = SLANG_RADIUS_RE.search(text)
        if rad_match:
            nose_radius = float(rad_match.group(1))
            matched.append(rad_match.group(0))

        return SlangGeometryHint(
            shape_code=shape_code,
            approach_angle_kr_deg=kr_deg,
            nose_radius_mm=nose_radius,
            duty_class=duty,
            matched_terms=tuple(matched),
        )

    def normalize_iso_code(self, code: str) -> NormalizedInsertSpec:
        """Parse and validate a full ISO 1832 insert designation."""
        cleaned = code.strip().upper()
        match = ISO_FULL_PATTERN.match(cleaned)
        if not match:
            raise GeometryValidationError(
                "INVALID_ISO_FORMAT",
                f"Cannot parse ISO 1832 insert code: {code!r}",
            )

        shape, clearance, tol, clamp, size_digits, thick_digits, rad_digits, chip = match.groups()
        if shape not in SHAPE_SPEC_TABLE:
            raise GeometryValidationError("UNKNOWN_SHAPE", f"Unsupported ISO shape code {shape!r}")
        if clearance not in CLEARANCE_ANGLE_TABLE:
            raise GeometryValidationError("UNKNOWN_CLEARANCE", f"Unsupported clearance {clearance!r}")

        shape_angle, kr_deg, edge_ratio = SHAPE_SPEC_TABLE[shape]
        clearance_deg = CLEARANCE_ANGLE_TABLE[clearance]

        ic_mm = IC_BY_SHAPE_SIZE.get((shape, size_digits))
        if ic_mm is None:
            ic_mm = round(float(size_digits) / edge_ratio, 3)

        edge_len_mm = round(ic_mm * edge_ratio, 2) if shape != "R" else ic_mm
        thickness_mm = THICKNESS_TABLE_MM.get(thick_digits)
        if thickness_mm is None:
            raise GeometryValidationError("UNKNOWN_THICKNESS", f"Unsupported thickness code {thick_digits!r}")

        nose_radius_mm = RADIUS_TABLE_MM.get(rad_digits)
        if nose_radius_mm is None:
            nose_radius_mm = round(int(rad_digits) / 10.0, 2) if rad_digits.isdigit() else 0.0

        if shape != "R" and nose_radius_mm > 0 and 2.0 * nose_radius_mm >= ic_mm:
            raise GeometryValidationError(
                "IMPOSSIBLE_NOSE_RADIUS",
                f"Nose diameter {2.0 * nose_radius_mm:.2f}mm cannot equal/exceed iC {ic_mm:.2f}mm",
            )

        warnings: list[str] = []
        if clearance == "N" and clamp in {"T", "P"}:
            warnings.append("NEGATIVE_INSERT_POSITIVE_CLAMP_MISMATCH")
        if clearance != "N" and clamp == "M":
            warnings.append("POSITIVE_INSERT_NEGATIVE_HOLE_MISMATCH")

        chip_norm = chip or "FLAT"
        duty = CHIPBREAKER_DUTY_MAP.get(chip_norm, ChipbreakerDuty.MEDIUM)
        if chip is None:
            duty = ChipbreakerDuty.FLAT_TOP
            warnings.append("MISSING_CHIPBREAKER_SUFFIX")

        canonical = f"{shape}{clearance}{tol}{clamp}{size_digits}{thick_digits}{rad_digits}"
        if chip:
            canonical = f"{canonical}-{chip}"

        return NormalizedInsertSpec(
            canonical_code=canonical,
            shape_code=shape,
            shape_angle_deg=shape_angle,
            approach_angle_kr_deg=kr_deg,
            clearance_code=clearance,
            clearance_angle_deg=clearance_deg,
            tolerance_code=tol,
            clamping_code=clamp,
            inscribed_circle_mm=ic_mm,
            cutting_edge_length_mm=edge_len_mm,
            thickness_mm=thickness_mm,
            nose_radius_mm=nose_radius_mm,
            chipbreaker_code=chip_norm,
            duty_class=duty,
            is_negative_rake=(clearance == "N"),
            source_kind="ISO_EXACT",
            warnings=tuple(warnings),
        )

    def normalize_from_tokens(
        self,
        tokens: Sequence[LexedToken],
        normalized_query: str = "",
    ) -> tuple[NormalizedInsertSpec | None, SlangGeometryHint]:
        """Resolve an ISO specification from lexed tokens or synthesize from slang hints."""
        slang_hint = self.extract_slang_hints(normalized_query)
        iso_tokens = [tok for tok in tokens if tok.category == TokenCategory.ISO_CODE]

        for tok in iso_tokens:
            if ISO_FULL_PATTERN.match(tok.normalized):
                spec = self.normalize_iso_code(tok.normalized)
                return spec, slang_hint

        for tok in iso_tokens:
            prefix_match = ISO_PREFIX_ONLY.match(tok.normalized)
            if prefix_match:
                shape, clearance, tol, clamp = prefix_match.groups()
                default_size = {"C": "12", "W": "08", "D": "15", "S": "12", "T": "16", "V": "16", "R": "12"}[
                    shape.upper()
                ]
                radius_code = "08"
                if slang_hint.nose_radius_mm is not None:
                    radius_code = f"{int(round(slang_hint.nose_radius_mm * 10)):02d}"
                chip_suffix = "-PM"
                if slang_hint.duty_class == ChipbreakerDuty.FINISHING:
                    chip_suffix = "-MF"
                elif slang_hint.duty_class == ChipbreakerDuty.ROUGHING:
                    chip_suffix = "-PR"
                synthesized = f"{shape}{clearance}{tol}{clamp}{default_size}04{radius_code}{chip_suffix}"
                spec = self.normalize_iso_code(synthesized)
                return (
                    NormalizedInsertSpec(
                        **{
                            **spec.__dict__,
                            "source_kind": "ISO_PREFIX_SYNTHESIZED",
                            "warnings": spec.warnings + ("SYNTHESIZED_SIZE_DEFAULT",),
                        }
                    ),
                    slang_hint,
                )

        if slang_hint.shape_code:
            default_map = {"C": "CNMG120408-PM", "W": "WNMG080408-PM", "D": "DNMG150608-PM", "V": "VNMG160404-MF"}
            base = default_map.get(slang_hint.shape_code, "CNMG120408-PM")
            spec = self.normalize_iso_code(base)
            return (
                NormalizedInsertSpec(
                    **{
                        **spec.__dict__,
                        "source_kind": "SLANG_INFERRED",
                        "warnings": spec.warnings + ("INFERRED_FROM_SHOP_SLANG",),
                    }
                ),
                slang_hint,
            )

        return None, slang_hint
