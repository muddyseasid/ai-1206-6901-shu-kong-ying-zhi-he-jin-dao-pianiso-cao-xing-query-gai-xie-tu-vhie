"""Public facade for brittle coating compatibility gating and UTC half-open window enforcement."""

from carbide_insert_query.coating_compat_gate.contracts import (
    CoatingCheckResult,
    CoatingGateError,
    GateAction,
    GateWindowRule,
    InvalidTimezoneError,
    WindowOverlapConflict,
)
from carbide_insert_query.coating_compat_gate.service import CoatingCompatGateService

__all__ = [
    "CoatingCheckResult",
    "CoatingCompatGateService",
    "CoatingGateError",
    "GateAction",
    "GateWindowRule",
    "InvalidTimezoneError",
    "WindowOverlapConflict",
]
