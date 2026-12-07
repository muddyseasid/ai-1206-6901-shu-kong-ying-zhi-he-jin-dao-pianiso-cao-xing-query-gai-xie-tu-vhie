"""Public facade for ISO 1832 insert geometry and chipbreaker normalization."""

from carbide_insert_query.chipbreaker_norm.contracts import (
    ChipbreakerDuty,
    GeometryValidationError,
    NormalizedInsertSpec,
    SlangGeometryHint,
)
from carbide_insert_query.chipbreaker_norm.service import ChipbreakerNormService

__all__ = [
    "ChipbreakerDuty",
    "ChipbreakerNormService",
    "GeometryValidationError",
    "NormalizedInsertSpec",
    "SlangGeometryHint",
]
