"""Unit tests for insert_audit_log module."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from carbide_insert_query.insert_audit_log import (
    AuditDecisionStatus,
    InsertAuditLogService,
)
from carbide_insert_query.tool_edition_vault import EditionChangeEvent
from carbide_insert_query.wal_store import WALConnectionManager


class TestInsertAuditLog(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.wal = WALConnectionManager(self.tmp_path / "audit.sqlite3")
        self.audit = InsertAuditLogService(self.wal)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_hash_chain_records_and_verifies_integrity(self) -> None:
        r1 = self.audit.record_receipt(
            request_id="req-1",
            raw_query="CNMG120408-PM 黄皮",
            cut_mode="CONTINUOUS",
            config_hash="hash-1",
            decision_status=AuditDecisionStatus.ALLOWED,
            blocked_reason="",
            payload={"targets": ["GC4325"]},
        )
        r2 = self.audit.record_receipt(
            request_id="req-2",
            raw_query="WNMG080408 黑陶瓷 断续切削",
            cut_mode="INTERRUPTED",
            config_hash="hash-1",
            decision_status=AuditDecisionStatus.BLOCKED_BRITTLE,
            blocked_reason="BRITTLE_CERAMIC_INTERRUPTED",
            payload={"replacement": "GC1125"},
        )
        self.assertEqual(r2.prev_digest, r1.entry_digest)
        report = self.audit.verify_chain()
        self.assertTrue(report.valid)
        self.assertEqual(report.total_entries, 2)
        self.assertEqual(report.verified_entries, 2)
        self.assertEqual(report.head_digest, r2.entry_digest)

    def test_tampered_ledger_row_detected_by_chain_verifier(self) -> None:
        self.audit.record_receipt(
            request_id="req-1",
            raw_query="CNMG120408-PM",
            cut_mode="CONTINUOUS",
            config_hash="hash-1",
            decision_status=AuditDecisionStatus.ALLOWED,
            blocked_reason="",
            payload={"grade": "GC4325"},
        )
        r2 = self.audit.record_receipt(
            request_id="req-2",
            raw_query="CC650 断续",
            cut_mode="INTERRUPTED",
            config_hash="hash-1",
            decision_status=AuditDecisionStatus.BLOCKED_BRITTLE,
            blocked_reason="BRITTLE",
            payload={"grade": "CC650"},
        )
        with self.wal.immediate_transaction() as conn:
            conn.execute(
                "UPDATE audit_ledger SET decision_status = ? WHERE entry_id = ?",
                ("ALLOWED", r2.entry_id),
            )
        report = self.audit.verify_chain()
        self.assertFalse(report.valid)
        self.assertEqual(report.corrupted_entry_ids, (r2.entry_id,))

    def test_config_hash_bound_cache_invalidated_on_edition_change(self) -> None:
        self.audit.record_receipt(
            request_id="req-c1",
            raw_query="黄皮 CNMG120408",
            cut_mode="CONTINUOUS",
            config_hash="h-old",
            decision_status=AuditDecisionStatus.ALLOWED,
            blocked_reason="",
            payload={"grade": "GC4325"},
        )
        hit = self.audit.lookup_cached_receipt("黄皮 CNMG120408", "CONTINUOUS", "h-old")
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertTrue(hit.cache_hit)
        self.assertIsNone(self.audit.lookup_cached_receipt("黄皮 CNMG120408", "CONTINUOUS", "h-new"))

        evicted = self.audit.on_edition_changed(
            EditionChangeEvent(
                old_config_hash="h-old",
                new_config_hash="h-new",
                active_edition_id="ed-2",
                active_version=2,
                reason="PUBLISH",
                emitted_at="2026-12-06T00:00:00Z",
            )
        )
        self.assertEqual(evicted, 1)
        self.assertEqual(self.audit.cache_size(), 0)

    def test_atomic_json_export_succeeds_without_leftover_tmp_files(self) -> None:
        self.audit.record_receipt(
            request_id="req-exp",
            raw_query="DCMT11T304-MF",
            cut_mode="CONTINUOUS",
            config_hash="h-1",
            decision_status=AuditDecisionStatus.ALLOWED,
            blocked_reason="",
            payload={"grade": "KC5010"},
        )
        export_path = self.tmp_path / "exports" / "receipts.json"
        written = self.audit.export_receipts_json(export_path)
        self.assertEqual(written, export_path)
        doc = json.loads(export_path.read_text(encoding="utf-8"))
        self.assertEqual(doc["receipt_count"], 1)
        self.assertTrue(doc["chain_verification"]["valid"])
        leftovers = [p for p in export_path.parent.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_atomic_export_fails_cleanly_on_unwritable_parent_file(self) -> None:
        blocker_file = self.tmp_path / "not_a_directory"
        blocker_file.write_text("occupied", encoding="utf-8")
        with self.assertRaises(OSError):
            self.audit.export_receipts_json(blocker_file / "nested.json")
        if os.geteuid() != 0:
            ro_dir = self.tmp_path / "ro_dir"
            ro_dir.mkdir()
            ro_dir.chmod(0o555)
            try:
                with self.assertRaises(OSError):
                    self.audit.export_receipts_json(ro_dir / "blocked.json")
            finally:
                ro_dir.chmod(0o755)

    def test_filter_receipts_by_decision_status(self) -> None:
        self.audit.record_receipt(
            "r1", "q1", "CONTINUOUS", "h1", AuditDecisionStatus.ALLOWED, "", {}
        )
        self.audit.record_receipt(
            "r2", "q2", "INTERRUPTED", "h1", AuditDecisionStatus.BLOCKED_BRITTLE, "BRITTLE", {}
        )
        blocked = self.audit.list_receipts(decision_status=AuditDecisionStatus.BLOCKED_BRITTLE)
        self.assertEqual(len(blocked), 1)
        self.assertEqual(blocked[0].request_id, "r2")


if __name__ == "__main__":
    unittest.main()
