"""Data contracts for hash-chained rewrite audit receipts and chain verification."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class AuditDecisionStatus(str, Enum):
    """Final query resolution status recorded in the immutable audit ledger."""

    ALLOWED = "ALLOWED"
    BLOCKED_BRITTLE = "BLOCKED_BRITTLE"
    REJECTED_OOD = "REJECTED_OOD"
    DEGRADED_FALLBACK = "DEGRADED_FALLBACK"


class AuditTamperError(RuntimeError):
    """Raised when hash-chain verification detects tampering or broken digest links."""


@dataclass(frozen=True)
class AuditReceipt:
    """Single hash-chained audit receipt bound to a dictionary config_hash."""

    entry_id: str
    seq: int
    request_id: str
    raw_query: str
    config_hash: str
    decision_status: AuditDecisionStatus
    blocked_reason: str
    payload: dict[str, Any]
    prev_digest: str
    entry_digest: str
    created_at: str
    cache_hit: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "seq": self.seq,
            "request_id": self.request_id,
            "raw_query": self.raw_query,
            "config_hash": self.config_hash,
            "decision_status": self.decision_status.value,
            "blocked_reason": self.blocked_reason,
            "payload": self.payload,
            "prev_digest": self.prev_digest,
            "entry_digest": self.entry_digest,
            "created_at": self.created_at,
            "cache_hit": self.cache_hit,
        }


@dataclass(frozen=True)
class AuditChainReport:
    """Integrity verification summary across the entire SQLite audit ledger."""

    valid: bool
    total_entries: int
    verified_entries: int
    head_digest: str
    corrupted_entry_ids: tuple[str, ...] = field(default_factory=tuple)
    failure_reasons: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "total_entries": self.total_entries,
            "verified_entries": self.verified_entries,
            "head_digest": self.head_digest,
            "corrupted_entry_ids": list(self.corrupted_entry_ids),
            "failure_reasons": list(self.failure_reasons),
        }
