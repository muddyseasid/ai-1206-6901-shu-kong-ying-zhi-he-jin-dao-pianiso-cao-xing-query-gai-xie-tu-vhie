"""SQLite WAL persistence engine, optimistic transaction helpers, and atomic JSON export."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


class WalStorageError(RuntimeError):
    """Base error raised on SQLite WAL or atomic storage failure."""


class OptimisticLockError(WalStorageError):
    """Raised when an optimistic version check fails inside BEGIN IMMEDIATE."""

    def __init__(self, expected_version: int, actual_version: int) -> None:
        self.expected_version = expected_version
        self.actual_version = actual_version
        super().__init__(
            f"Stale version conflict: expected={expected_version}, actual={actual_version}"
        )


def utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp string ending in 'Z'."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def canonical_json(data: Any) -> str:
    """Serialize Python data deterministically for hashing and digest chaining."""
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def compute_config_hash(payload: dict[str, Any]) -> str:
    """Compute a stable 16-hex-character configuration digest from edition payload."""
    digest = hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()
    return digest[:16]


def atomic_write_json(target_path: str | Path, payload: Any) -> Path:
    """Atomically write JSON via a sibling temp file, fsync, and os.replace."""
    dest = Path(target_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{dest.name}.",
        suffix=".tmp",
        dir=str(dest.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise
    return dest


SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS dictionary_editions (
        edition_id TEXT PRIMARY KEY,
        version INTEGER NOT NULL UNIQUE,
        status TEXT NOT NULL,
        config_hash TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS edition_pointer (
        singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
        active_edition_id TEXT NOT NULL,
        active_version INTEGER NOT NULL,
        canary_edition_id TEXT,
        canary_ratio REAL NOT NULL DEFAULT 0.0,
        active_config_hash TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cache_invalidation_log (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        target_module TEXT NOT NULL,
        old_config_hash TEXT NOT NULL,
        new_config_hash TEXT NOT NULL,
        reason TEXT NOT NULL,
        invalidated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS audit_ledger (
        entry_id TEXT PRIMARY KEY,
        seq INTEGER NOT NULL UNIQUE,
        request_id TEXT NOT NULL,
        raw_query TEXT NOT NULL,
        config_hash TEXT NOT NULL,
        decision_status TEXT NOT NULL,
        blocked_reason TEXT NOT NULL DEFAULT '',
        payload_json TEXT NOT NULL,
        prev_digest TEXT NOT NULL,
        entry_digest TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
)


class WALConnectionManager:
    """Thread-safe SQLite WAL connection factory and transaction coordinator."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def connect(self) -> sqlite3.Connection:
        """Open a SQLite connection configured for WAL concurrency and integrity."""
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=10.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _init_schema(self) -> None:
        with self.immediate_transaction() as conn:
            for stmt in SCHEMA_STATEMENTS:
                conn.execute(stmt)

    @contextmanager
    def read_connection(self) -> Iterator[sqlite3.Connection]:
        """Yield a read-only style connection that always closes on exit."""
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def immediate_transaction(self) -> Iterator[sqlite3.Connection]:
        """Execute statements inside a SQLite BEGIN IMMEDIATE write transaction."""
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def journal_mode(self) -> str:
        """Return the active SQLite journal_mode pragma string."""
        with self.read_connection() as conn:
            row = conn.execute("PRAGMA journal_mode").fetchone()
            return str(row[0]) if row else ""
