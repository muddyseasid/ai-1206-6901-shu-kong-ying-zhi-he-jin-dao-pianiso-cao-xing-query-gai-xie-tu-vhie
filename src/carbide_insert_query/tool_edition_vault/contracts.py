"""Data contracts and observer protocols for coating dictionary editions."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Protocol


class EditionStatus(str, Enum):
    """Lifecycle status of a coating & alias dictionary edition."""

    ACTIVE = "ACTIVE"
    CANARY = "CANARY"
    STAGED = "STAGED"
    ROLLED_BACK = "ROLLED_BACK"
    ARCHIVED = "ARCHIVED"


class StaleEditionCommitError(RuntimeError):
    """Raised when optimistic version check detects concurrent or stale modification."""

    def __init__(self, expected_version: int, actual_version: int) -> None:
        self.expected_version = expected_version
        self.actual_version = actual_version
        super().__init__(
            f"Edition optimistic lock failed: expected_version={expected_version}, "
            f"actual_version={actual_version}"
        )


class EditionNotFoundError(KeyError):
    """Raised when a referenced edition_id does not exist in the vault."""


class InvalidCanaryRatioError(ValueError):
    """Raised when canary traffic ratio is outside [0.0, 1.0]."""


@dataclass(frozen=True)
class EditionSnapshot:
    """Immutable snapshot of a stored coating and alias dictionary edition."""

    edition_id: str
    version: int
    status: EditionStatus
    config_hash: str
    payload: dict[str, Any]
    description: str
    created_at: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "edition_id": self.edition_id,
            "version": self.version,
            "status": self.status.value,
            "config_hash": self.config_hash,
            "description": self.description,
            "alias_edge_count": len(self.payload.get("alias_edges", [])),
            "grade_profile_count": len(self.payload.get("grade_profiles", {})),
            "gate_window_count": len(self.payload.get("gate_windows", [])),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class EditionState:
    """Current active and canary pointer state of the edition vault."""

    active_edition_id: str
    active_version: int
    active_config_hash: str
    canary_edition_id: str | None
    canary_ratio: float
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_edition_id": self.active_edition_id,
            "active_version": self.active_version,
            "active_config_hash": self.active_config_hash,
            "canary_edition_id": self.canary_edition_id,
            "canary_ratio": self.canary_ratio,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class EditionChangeEvent:
    """Broadcast event emitted whenever active or canary edition changes."""

    old_config_hash: str
    new_config_hash: str
    active_edition_id: str
    active_version: int
    reason: str
    emitted_at: str
    notified_modules: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "old_config_hash": self.old_config_hash,
            "new_config_hash": self.new_config_hash,
            "active_edition_id": self.active_edition_id,
            "active_version": self.active_version,
            "reason": self.reason,
            "emitted_at": self.emitted_at,
            "notified_modules": list(self.notified_modules),
        }


class CacheInvalidationObserver(Protocol):
    """Protocol implemented by downstream modules holding config_hash-bound caches."""

    def on_edition_changed(self, event: EditionChangeEvent) -> int:
        """Invalidate stale caches for the old config hash and return evicted item count."""
