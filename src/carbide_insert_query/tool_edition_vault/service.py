"""SQLite WAL edition controller with optimistic locking, canary rollout, and invalidation broadcast."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from carbide_insert_query.tool_edition_vault.contracts import (
    CacheInvalidationObserver,
    EditionChangeEvent,
    EditionNotFoundError,
    EditionSnapshot,
    EditionState,
    EditionStatus,
    InvalidCanaryRatioError,
    StaleEditionCommitError,
)
from carbide_insert_query.wal_store import (
    WALConnectionManager,
    canonical_json,
    compute_config_hash,
    utc_now_iso,
)


class ToolEditionVaultService:
    """Manages dictionary editions, canary routing, rollbacks, and cache invalidation."""

    def __init__(self, wal: WALConnectionManager) -> None:
        self.wal = wal
        self._observers: dict[str, CacheInvalidationObserver] = {}

    def register_cache_target(
        self,
        module_name: str,
        observer: CacheInvalidationObserver,
    ) -> None:
        """Register a downstream module observer to receive edition change invalidations."""
        self._observers[module_name] = observer

    def registered_targets(self) -> tuple[str, ...]:
        """Return registered downstream module names in deterministic order."""
        return tuple(sorted(self._observers))

    def _row_to_snapshot(self, row: Any) -> EditionSnapshot:
        return EditionSnapshot(
            edition_id=str(row["edition_id"]),
            version=int(row["version"]),
            status=EditionStatus(str(row["status"])),
            config_hash=str(row["config_hash"]),
            payload=json.loads(str(row["payload_json"])),
            description=str(row["description"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def ensure_seeded(self, seed_payload: dict[str, Any]) -> EditionState:
        """Idempotently initialize the vault with a baseline dictionary edition if empty."""
        with self.wal.immediate_transaction() as conn:
            ptr = conn.execute(
                "SELECT * FROM edition_pointer WHERE singleton_id = 1"
            ).fetchone()
            if ptr is not None:
                return EditionState(
                    active_edition_id=str(ptr["active_edition_id"]),
                    active_version=int(ptr["active_version"]),
                    active_config_hash=str(ptr["active_config_hash"]),
                    canary_edition_id=ptr["canary_edition_id"],
                    canary_ratio=float(ptr["canary_ratio"]),
                    updated_at=str(ptr["updated_at"]),
                )

            edition_id = str(seed_payload.get("edition_id") or "ed-2026-12-base")
            description = str(seed_payload.get("description") or "Initial carbide edition")
            body = {
                "alias_edges": seed_payload.get("alias_edges", []),
                "grade_profiles": seed_payload.get("grade_profiles", {}),
                "gate_windows": seed_payload.get("gate_windows", []),
            }
            config_hash = compute_config_hash(body)
            now = utc_now_iso()
            conn.execute(
                """
                INSERT INTO dictionary_editions (
                    edition_id, version, status, config_hash, payload_json, description, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    edition_id,
                    1,
                    EditionStatus.ACTIVE.value,
                    config_hash,
                    canonical_json(body),
                    description,
                    now,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO edition_pointer (
                    singleton_id, active_edition_id, active_version, canary_edition_id,
                    canary_ratio, active_config_hash, updated_at
                ) VALUES (1, ?, 1, NULL, 0.0, ?, ?)
                """,
                (edition_id, config_hash, now),
            )
            return EditionState(
                active_edition_id=edition_id,
                active_version=1,
                active_config_hash=config_hash,
                canary_edition_id=None,
                canary_ratio=0.0,
                updated_at=now,
            )

    def get_state(self) -> EditionState:
        """Fetch current active and canary pointer state from SQLite WAL."""
        with self.wal.read_connection() as conn:
            ptr = conn.execute(
                "SELECT * FROM edition_pointer WHERE singleton_id = 1"
            ).fetchone()
            if ptr is None:
                raise EditionNotFoundError("Edition vault is not initialized")
            return EditionState(
                active_edition_id=str(ptr["active_edition_id"]),
                active_version=int(ptr["active_version"]),
                active_config_hash=str(ptr["active_config_hash"]),
                canary_edition_id=ptr["canary_edition_id"],
                canary_ratio=float(ptr["canary_ratio"]),
                updated_at=str(ptr["updated_at"]),
            )

    def get_edition(self, edition_id: str) -> EditionSnapshot:
        """Retrieve a specific dictionary edition snapshot by ID."""
        with self.wal.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM dictionary_editions WHERE edition_id = ?",
                (edition_id,),
            ).fetchone()
            if row is None:
                raise EditionNotFoundError(f"Unknown edition_id: {edition_id}")
            return self._row_to_snapshot(row)

    def list_editions(self) -> list[EditionSnapshot]:
        """List all dictionary editions ordered by ascending monotonic version."""
        with self.wal.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM dictionary_editions ORDER BY version ASC"
            ).fetchall()
            return [self._row_to_snapshot(r) for r in rows]

    def list_invalidation_log(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return recent downstream cache invalidation broadcast records."""
        with self.wal.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT seq, target_module, old_config_hash, new_config_hash, reason, invalidated_at
                FROM cache_invalidation_log
                ORDER BY seq DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(row) for row in rows]

    def _broadcast_invalidation(
        self,
        old_config_hash: str,
        new_config_hash: str,
        active_edition_id: str,
        active_version: int,
        reason: str,
    ) -> EditionChangeEvent:
        now = utc_now_iso()
        notified: list[str] = []
        for module_name in sorted(self._observers):
            observer = self._observers[module_name]
            event = EditionChangeEvent(
                old_config_hash=old_config_hash,
                new_config_hash=new_config_hash,
                active_edition_id=active_edition_id,
                active_version=active_version,
                reason=reason,
                emitted_at=now,
                notified_modules=(module_name,),
            )
            observer.on_edition_changed(event)
            notified.append(module_name)

        if notified:
            with self.wal.immediate_transaction() as conn:
                for mod_name in notified:
                    conn.execute(
                        """
                        INSERT INTO cache_invalidation_log (
                            target_module, old_config_hash, new_config_hash, reason, invalidated_at
                        ) VALUES (?, ?, ?, ?, ?)
                        """,
                        (mod_name, old_config_hash, new_config_hash, reason, now),
                    )

        return EditionChangeEvent(
            old_config_hash=old_config_hash,
            new_config_hash=new_config_hash,
            active_edition_id=active_edition_id,
            active_version=active_version,
            reason=reason,
            emitted_at=now,
            notified_modules=tuple(notified),
        )

    def publish_edition(
        self,
        edition_id: str,
        payload: dict[str, Any],
        expected_version: int,
        description: str = "",
        activate: bool = True,
    ) -> tuple[EditionSnapshot, EditionChangeEvent | None]:
        """Publish a new edition under BEGIN IMMEDIATE optimistic lock and optionally activate it."""
        body = {
            "alias_edges": payload.get("alias_edges", []),
            "grade_profiles": payload.get("grade_profiles", {}),
            "gate_windows": payload.get("gate_windows", []),
        }
        new_hash = compute_config_hash(body)
        now = utc_now_iso()

        with self.wal.immediate_transaction() as conn:
            ptr = conn.execute(
                "SELECT * FROM edition_pointer WHERE singleton_id = 1"
            ).fetchone()
            if ptr is None:
                raise EditionNotFoundError("Edition vault is not initialized")

            actual_version = int(ptr["active_version"])
            if actual_version != expected_version:
                raise StaleEditionCommitError(expected_version, actual_version)

            max_ver_row = conn.execute(
                "SELECT COALESCE(MAX(version), 0) AS max_ver FROM dictionary_editions"
            ).fetchone()
            next_storage_version = max(actual_version, int(max_ver_row["max_ver"])) + 1
            old_hash = str(ptr["active_config_hash"])
            old_active_id = str(ptr["active_edition_id"])
            status = EditionStatus.ACTIVE if activate else EditionStatus.STAGED

            if activate:
                conn.execute(
                    "UPDATE dictionary_editions SET status = ?, updated_at = ? WHERE edition_id = ?",
                    (EditionStatus.ARCHIVED.value, now, old_active_id),
                )

            conn.execute(
                """
                INSERT INTO dictionary_editions (
                    edition_id, version, status, config_hash, payload_json, description, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    edition_id,
                    next_storage_version,
                    status.value,
                    new_hash,
                    canonical_json(body),
                    description,
                    now,
                    now,
                ),
            )

            if activate:
                conn.execute(
                    """
                    UPDATE edition_pointer
                    SET active_edition_id = ?, active_version = ?, active_config_hash = ?,
                        canary_edition_id = NULL, canary_ratio = 0.0, updated_at = ?
                    WHERE singleton_id = 1
                    """,
                    (edition_id, next_storage_version, new_hash, now),
                )

            snap_row = conn.execute(
                "SELECT * FROM dictionary_editions WHERE edition_id = ?",
                (edition_id,),
            ).fetchone()
            snapshot = self._row_to_snapshot(snap_row)

        event = None
        if activate:
            event = self._broadcast_invalidation(
                old_config_hash=old_hash,
                new_config_hash=new_hash,
                active_edition_id=edition_id,
                active_version=next_storage_version,
                reason=f"PUBLISH_ACTIVATE:{edition_id}",
            )
        return snapshot, event

    def start_canary(
        self,
        canary_edition_id: str,
        canary_ratio: float,
        expected_version: int,
    ) -> tuple[EditionState, EditionChangeEvent]:
        """Configure a staged/existing edition for deterministic canary traffic routing."""
        if not (0.0 <= canary_ratio <= 1.0):
            raise InvalidCanaryRatioError(f"canary_ratio must be in [0.0, 1.0], got {canary_ratio}")

        now = utc_now_iso()
        with self.wal.immediate_transaction() as conn:
            ptr = conn.execute(
                "SELECT * FROM edition_pointer WHERE singleton_id = 1"
            ).fetchone()
            if ptr is None:
                raise EditionNotFoundError("Edition vault is not initialized")

            actual_version = int(ptr["active_version"])
            if actual_version != expected_version:
                raise StaleEditionCommitError(expected_version, actual_version)

            canary_row = conn.execute(
                "SELECT * FROM dictionary_editions WHERE edition_id = ?",
                (canary_edition_id,),
            ).fetchone()
            if canary_row is None:
                raise EditionNotFoundError(f"Unknown canary edition_id: {canary_edition_id}")

            old_hash = str(ptr["active_config_hash"])
            canary_hash = str(canary_row["config_hash"])
            new_version = actual_version + 1

            conn.execute(
                "UPDATE dictionary_editions SET status = ?, updated_at = ? WHERE edition_id = ?",
                (EditionStatus.CANARY.value, now, canary_edition_id),
            )
            conn.execute(
                """
                UPDATE edition_pointer
                SET active_version = ?, canary_edition_id = ?, canary_ratio = ?, updated_at = ?
                WHERE singleton_id = 1
                """,
                (new_version, canary_edition_id, float(canary_ratio), now),
            )
            state = EditionState(
                active_edition_id=str(ptr["active_edition_id"]),
                active_version=new_version,
                active_config_hash=old_hash,
                canary_edition_id=canary_edition_id,
                canary_ratio=float(canary_ratio),
                updated_at=now,
            )

        event = self._broadcast_invalidation(
            old_config_hash=old_hash,
            new_config_hash=canary_hash,
            active_edition_id=state.active_edition_id,
            active_version=state.active_version,
            reason=f"CANARY_START:{canary_edition_id}:{canary_ratio:.2f}",
        )
        return state, event

    def rollback_edition(
        self,
        target_edition_id: str,
        expected_version: int,
        reason: str = "MANUAL_ROLLBACK",
    ) -> tuple[EditionState, EditionChangeEvent]:
        """Roll back the active pointer to a previous edition and invalidate stale caches."""
        now = utc_now_iso()
        with self.wal.immediate_transaction() as conn:
            ptr = conn.execute(
                "SELECT * FROM edition_pointer WHERE singleton_id = 1"
            ).fetchone()
            if ptr is None:
                raise EditionNotFoundError("Edition vault is not initialized")

            actual_version = int(ptr["active_version"])
            if actual_version != expected_version:
                raise StaleEditionCommitError(expected_version, actual_version)

            target_row = conn.execute(
                "SELECT * FROM dictionary_editions WHERE edition_id = ?",
                (target_edition_id,),
            ).fetchone()
            if target_row is None:
                raise EditionNotFoundError(f"Unknown rollback target edition_id: {target_edition_id}")

            old_active_id = str(ptr["active_edition_id"])
            old_hash = str(ptr["active_config_hash"])
            target_hash = str(target_row["config_hash"])
            new_version = actual_version + 1

            if old_active_id != target_edition_id:
                conn.execute(
                    "UPDATE dictionary_editions SET status = ?, updated_at = ? WHERE edition_id = ?",
                    (EditionStatus.ROLLED_BACK.value, now, old_active_id),
                )
            conn.execute(
                "UPDATE dictionary_editions SET status = ?, updated_at = ? WHERE edition_id = ?",
                (EditionStatus.ACTIVE.value, now, target_edition_id),
            )
            conn.execute(
                """
                UPDATE edition_pointer
                SET active_edition_id = ?, active_version = ?, active_config_hash = ?,
                    canary_edition_id = NULL, canary_ratio = 0.0, updated_at = ?
                WHERE singleton_id = 1
                """,
                (target_edition_id, new_version, target_hash, now),
            )
            state = EditionState(
                active_edition_id=target_edition_id,
                active_version=new_version,
                active_config_hash=target_hash,
                canary_edition_id=None,
                canary_ratio=0.0,
                updated_at=now,
            )

        event = self._broadcast_invalidation(
            old_config_hash=old_hash,
            new_config_hash=target_hash,
            active_edition_id=target_edition_id,
            active_version=state.active_version,
            reason=f"ROLLBACK:{reason}:{target_edition_id}",
        )
        return state, event

    def resolve_edition_for_request(self, request_id: str) -> tuple[EditionSnapshot, bool]:
        """Deterministically route a request to active or canary edition via SHA-256 hash."""
        state = self.get_state()
        if state.canary_edition_id and state.canary_ratio > 0.0:
            digest = hashlib.sha256(request_id.encode("utf-8")).hexdigest()[:8]
            bucket = int(digest, 16) / 0xFFFFFFFF
            if bucket < state.canary_ratio:
                return self.get_edition(state.canary_edition_id), True
        return self.get_edition(state.active_edition_id), False
