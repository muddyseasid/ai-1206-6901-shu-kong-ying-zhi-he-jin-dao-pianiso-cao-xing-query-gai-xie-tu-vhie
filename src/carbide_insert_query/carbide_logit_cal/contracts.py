"""Data contracts for temperature-scaled Softmax calibration and OOD rejection."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class CalibrationError(ValueError):
    """Raised when logits or calibration hyperparameters are malformed or non-finite."""


@dataclass(frozen=True)
class CalibrationConfig:
    """Parameters governing temperature scaling and Helmholtz free-energy OOD gating."""

    temperature: float = 1.35
    free_energy_threshold: float = -2.2
    min_top_probability: float = 0.36
    num_ece_bins: int = 10

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CalibrationConfig:
        return cls(
            temperature=float(data.get("temperature", 1.35)),
            free_energy_threshold=float(data.get("free_energy_threshold", -2.2)),
            min_top_probability=float(data.get("min_top_probability", 0.36)),
            num_ece_bins=int(data.get("num_ece_bins", 10)),
        )


@dataclass(frozen=True)
class CalibrationResult:
    """Calibrated candidate probabilities, Helmholtz free energy, and OOD status."""

    probabilities: dict[str, float]
    ranked_candidates: tuple[tuple[str, float], ...]
    top_candidate: str
    top_probability: float
    log_sum_exp: float
    free_energy: float
    temperature: float
    is_ood: bool
    ood_reasons: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "probabilities": {k: round(v, 8) for k, v in self.probabilities.items()},
            "ranked_candidates": [
                {"candidate": name, "probability": round(prob, 8)}
                for name, prob in self.ranked_candidates
            ],
            "top_candidate": self.top_candidate,
            "top_probability": round(self.top_probability, 8),
            "log_sum_exp": round(self.log_sum_exp, 8),
            "free_energy": round(self.free_energy, 8),
            "temperature": self.temperature,
            "is_ood": self.is_ood,
            "ood_reasons": list(self.ood_reasons),
        }


@dataclass(frozen=True)
class EceReport:
    """Expected Calibration Error and NLL summary before/after temperature scaling."""

    uncalibrated_ece: float
    calibrated_ece: float
    uncalibrated_nll: float
    calibrated_nll: float
    fitted_temperature: float
    sample_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "uncalibrated_ece": round(self.uncalibrated_ece, 6),
            "calibrated_ece": round(self.calibrated_ece, 6),
            "uncalibrated_nll": round(self.uncalibrated_nll, 6),
            "calibrated_nll": round(self.calibrated_nll, 6),
            "fitted_temperature": round(self.fitted_temperature, 4),
            "sample_count": self.sample_count,
        }
