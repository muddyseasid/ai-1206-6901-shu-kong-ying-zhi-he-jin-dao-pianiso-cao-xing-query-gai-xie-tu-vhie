"""Public facade for numerically stable LogSumExp calibration and Helmholtz OOD detection."""

from carbide_insert_query.carbide_logit_cal.contracts import (
    CalibrationConfig,
    CalibrationError,
    CalibrationResult,
    EceReport,
)
from carbide_insert_query.carbide_logit_cal.service import CarbideLogitCalService

__all__ = [
    "CalibrationConfig",
    "CalibrationError",
    "CalibrationResult",
    "CarbideLogitCalService",
    "EceReport",
]
