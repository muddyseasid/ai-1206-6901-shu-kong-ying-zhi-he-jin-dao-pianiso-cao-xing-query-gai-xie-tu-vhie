"""Tamper-evident SHA-256 ledger, config_hash-bound cache, and atomic JSON export."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from carbide_insert_query.insert_audit_log.contracts import (
    AuditChainReport,
    AuditDecisionStatus,
    AuditReceipt,
)
from carbide_insert_query.tool_edition_vault.contracts import EditionChangeEvent
from carbide_insert_query.wal_store import (
    WALConnectionManager,
    atomic_write_json,
    canonical_json,
    utc_now_iso,
)

GENESIS_DIGEST = "0" * 64


class InsertAuditLogService:
    """Persists hash-chained rewrite & coating-block receipts and exports atomic snapshots."""

    def __init__(self, wal: WALConnectionManager) -> None:
        self.wal = wal
        # Cache key is (raw_query, cut_mode, config_hash, eval_time_bucket,
        # workpiece_bucket).  The extra dimensions ensure a receipt computed
        # under one policy effective window / workpiece material is never
        # reused for a later instant (rule expired) or a different material.
        self._receipt_cache: dict[tuple[Any, ...], AuditReceipt] = {}
        self.invalidation_count: int = 0

    def cache_size(self) -> int:
        """Return number of config_hash-bound audit receipts currently cached."""
        return len(self._receipt_cache)

    @staticmethod
    def _cache_dimensions(
        eval_time_utc: str | datetime | None,
        workpiece_group: str | None,
    ) -> tuple[str, str]:
        """Normalize the time/material cache dimensions.

        Time is bucketed to the canonical UTC second (matching the gate cache
        granularity).  An unparseable timestamp is kept verbatim so the later
        gate evaluation raises the proper timezone/format error rather than
        being masked by the cache layer.
        """
        time_bucket = ""
        if eval_time_utc is not None and str(eval_time_utc).strip():
            raw_ts = str(eval_time_utc).strip()
            try:
                from carbide_insert_query.coating_compat_gate.service import (
                    parse_utc_timestamp,
                )

                time_bucket = parse_utc_timestamp(raw_ts).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                )
            except Exception:
                time_bucket = raw_ts
        workpiece_bucket = str(workpiece_group or "").strip().upper()
        return time_bucket, workpiece_bucket

    @classmethod
    def _build_cache_key(
        cls,
        raw_query: str,
        cut_mode: str,
        config_hash: str,
        eval_time_utc: str | datetime | None = None,
        workpiece_group: str | None = None,
    ) -> tuple[Any, ...]:
        time_bucket, workpiece_bucket = cls._cache_dimensions(
            eval_time_utc, workpiece_group
        )
        return (raw_query, cut_mode, config_hash, time_bucket, workpiece_bucket)

    def on_edition_changed(self, event: EditionChangeEvent) -> int:
        """Invalidate cached query receipts bound to superseded dictionary config hashes."""
        stale_keys = [
            key for key in self._receipt_cache if key[2] != event.new_config_hash
        ]
        for key in stale_keys:
            del self._receipt_cache[key]
        self.invalidation_count += 1
        return len(stale_keys)

    @staticmethod
    def compute_entry_digest(
        prev_digest: str,
        entry_id: str,
        seq: int,
        request_id: str,
        raw_query: str,
        config_hash: str,
        decision_status: str,
        blocked_reason: str,
        payload: dict[str, Any],
    ) -> str:
        """Compute deterministic SHA-256 chain link digest over canonical receipt fields."""
        material = {
            "entry_id": entry_id,
            "seq": seq,
            "request_id": request_id,
            "raw_query": raw_query,
            "config_hash": config_hash,
            "decision_status": decision_status,
            "blocked_reason": blocked_reason,
            "payload": payload,
        }
        raw = f"{prev_digest}|{canonical_json(material)}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def lookup_cached_receipt(
        self,
        raw_query: str,
        cut_mode: str,
        config_hash: str,
        eval_time_utc: str | datetime | None = None,
        workpiece_group: str | None = None,
    ) -> AuditReceipt | None:
        """Fetch a cached receipt only if it matches the exact active config hash and context.

        The key binds the evaluation instant (UTC second bucket) and workpiece
        group in addition to query/mode/config_hash, so a receipt produced
        before a release/block window expired (or for another material) is
        never reused.  The three-argument form keeps the legacy default
        dimensions for direct callers/tests.
        """
        cache_key = self._build_cache_key(
            raw_query, cut_mode, config_hash, eval_time_utc, workpiece_group
        )
        cached = self._receipt_cache.get(cache_key)
        if cached is None:
            return None
        return AuditReceipt(
            entry_id=cached.entry_id,
            seq=cached.seq,
            request_id=cached.request_id,
            raw_query=cached.raw_query,
            config_hash=cached.config_hash,
            decision_status=cached.decision_status,
            blocked_reason=cached.blocked_reason,
            payload=cached.payload,
            prev_digest=cached.prev_digest,
            entry_digest=cached.entry_digest,
            created_at=cached.created_at,
            cache_hit=True,
        )

    def record_receipt(
        self,
        request_id: str,
        raw_query: str,
        cut_mode: str,
        config_hash: str,
        decision_status: AuditDecisionStatus,
        blocked_reason: str,
        payload: dict[str, Any],
        eval_time_utc: str | datetime | None = None,
        workpiece_group: str | None = None,
    ) -> AuditReceipt:
        """Append a tamper-evident receipt inside BEGIN IMMEDIATE and populate config_hash cache."""
        entry_id = f"rcpt-{uuid.uuid4().hex[:12]}"
        created_at = utc_now_iso()
        canonical_payload = json.loads(canonical_json(payload))

        with self.wal.immediate_transaction() as conn:
            last_row = conn.execute(
                "SELECT seq, entry_digest FROM audit_ledger ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            next_seq = (int(last_row["seq"]) + 1) if last_row else 1
            prev_digest = str(last_row["entry_digest"]) if last_row else GENESIS_DIGEST

            entry_digest = self.compute_entry_digest(
                prev_digest=prev_digest,
                entry_id=entry_id,
                seq=next_seq,
                request_id=request_id,
                raw_query=raw_query,
                config_hash=config_hash,
                decision_status=decision_status.value,
                blocked_reason=blocked_reason,
                payload=canonical_payload,
            )

            conn.execute(
                """
                INSERT INTO audit_ledger (
                    entry_id, seq, request_id, raw_query, config_hash, decision_status,
                    blocked_reason, payload_json, prev_digest, entry_digest, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry_id,
                    next_seq,
                    request_id,
                    raw_query,
                    config_hash,
                    decision_status.value,
                    blocked_reason,
                    canonical_json(canonical_payload),
                    prev_digest,
                    entry_digest,
                    created_at,
                ),
            )

        receipt = AuditReceipt(
            entry_id=entry_id,
            seq=next_seq,
            request_id=request_id,
            raw_query=raw_query,
            config_hash=config_hash,
            decision_status=decision_status,
            blocked_reason=blocked_reason,
            payload=canonical_payload,
            prev_digest=prev_digest,
            entry_digest=entry_digest,
            created_at=created_at,
            cache_hit=False,
        )
        self._receipt_cache[
            self._build_cache_key(
                raw_query,
                cut_mode,
                config_hash,
                eval_time_utc,
                workpiece_group,
            )
        ] = receipt
        return receipt

    def list_receipts(
        self,
        limit: int = 100,
        decision_status: AuditDecisionStatus | None = None,
    ) -> list[AuditReceipt]:
        """Query persisted audit receipts ordered from newest to oldest."""
        with self.wal.read_connection() as conn:
            if decision_status is not None:
                rows = conn.execute(
                    """
                    SELECT * FROM audit_ledger
                    WHERE decision_status = ?
                    ORDER BY seq DESC
                    LIMIT ?
                    """,
                    (decision_status.value, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM audit_ledger ORDER BY seq DESC LIMIT ?",
                    (limit,),
                ).fetchall()

        receipts: list[AuditReceipt] = []
        for row in rows:
            receipts.append(
                AuditReceipt(
                    entry_id=str(row["entry_id"]),
                    seq=int(row["seq"]),
                    request_id=str(row["request_id"]),
                    raw_query=str(row["raw_query"]),
                    config_hash=str(row["config_hash"]),
                    decision_status=AuditDecisionStatus(str(row["decision_status"])),
                    blocked_reason=str(row["blocked_reason"]),
                    payload=json.loads(str(row["payload_json"])),
                    prev_digest=str(row["prev_digest"]),
                    entry_digest=str(row["entry_digest"]),
                    created_at=str(row["created_at"]),
                    cache_hit=False,
                )
            )
        return receipts

    def verify_chain(self) -> AuditChainReport:
        """Verify sequential numbering, prev_digest continuity, and SHA-256 digests."""
        with self.wal.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM audit_ledger ORDER BY seq ASC"
            ).fetchall()

        if not rows:
            return AuditChainReport(
                valid=True,
                total_entries=0,
                verified_entries=0,
                head_digest=GENESIS_DIGEST,
            )

        expected_prev = GENESIS_DIGEST
        expected_seq = 1
        verified = 0
        corrupted: list[str] = []
        reasons: list[str] = []
        head_digest = GENESIS_DIGEST

        for row in rows:
            entry_id = str(row["entry_id"])
            seq = int(row["seq"])
            prev_digest = str(row["prev_digest"])
            stored_digest = str(row["entry_digest"])
            payload = json.loads(str(row["payload_json"]))

            row_ok = True
            if seq != expected_seq:
                row_ok = False
                reasons.append(f"{entry_id}: sequence gap expected={expected_seq} actual={seq}")
            if prev_digest != expected_prev:
                row_ok = False
                reasons.append(f"{entry_id}: prev_digest mismatch")

            recomputed = self.compute_entry_digest(
                prev_digest=prev_digest,
                entry_id=entry_id,
                seq=seq,
                request_id=str(row["request_id"]),
                raw_query=str(row["raw_query"]),
                config_hash=str(row["config_hash"]),
                decision_status=str(row["decision_status"]),
                blocked_reason=str(row["blocked_reason"]),
                payload=payload,
            )
            if recomputed != stored_digest:
                row_ok = False
                reasons.append(f"{entry_id}: entry_digest tamper detected")

            if row_ok:
                verified += 1
            else:
                corrupted.append(entry_id)

            expected_prev = stored_digest
            expected_seq = seq + 1
            head_digest = stored_digest

        return AuditChainReport(
            valid=(len(corrupted) == 0),
            total_entries=len(rows),
            verified_entries=verified,
            head_digest=head_digest,
            corrupted_entry_ids=tuple(corrupted),
            failure_reasons=tuple(reasons),
        )

    def export_receipts_json(self, output_path: str | Path, limit: int = 500) -> Path:
        """Atomically export audit receipts and chain verification report as JSON."""
        receipts = self.list_receipts(limit=limit)
        chain_report = self.verify_chain()
        bundle = {
            "exported_at": utc_now_iso(),
            "chain_verification": chain_report.to_dict(),
            "receipt_count": len(receipts),
            "receipts": [r.to_dict() for r in receipts],
        }
        return atomic_write_json(output_path, bundle)
