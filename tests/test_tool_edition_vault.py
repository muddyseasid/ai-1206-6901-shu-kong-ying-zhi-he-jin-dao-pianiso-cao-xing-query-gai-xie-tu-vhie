"""Unit tests for tool_edition_vault module."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from carbide_insert_query.tool_edition_vault import (
    EditionNotFoundError,
    EditionStatus,
    InvalidCanaryRatioError,
    StaleEditionCommitError,
    ToolEditionVaultService,
)
from carbide_insert_query.wal_store import WALConnectionManager


class _DummyObserver:
    def __init__(self) -> None:
        self.events = []

    def on_edition_changed(self, event) -> int:
        self.events.append(event)
        return 1


class TestToolEditionVault(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.wal = WALConnectionManager(Path(self._tmp.name) / "vault.sqlite3")
        self.vault = ToolEditionVaultService(self.wal)
        self.seed = {
            "edition_id": "ed-v1",
            "alias_edges": [{"src": "黄皮", "dst": "GC4325", "weight": 0.9, "priority": 10}],
            "grade_profiles": {"GC4325": {"coating_class": "THICK_CVD"}},
            "gate_windows": [],
        }
        self.vault.ensure_seeded(self.seed)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_wal_mode_enabled_and_seed_idempotent(self) -> None:
        self.assertEqual(self.wal.journal_mode().lower(), "wal")
        state1 = self.vault.get_state()
        state2 = self.vault.ensure_seeded({"edition_id": "ed-other", "alias_edges": []})
        self.assertEqual(state1.active_edition_id, "ed-v1")
        self.assertEqual(state2.active_edition_id, "ed-v1")
        self.assertEqual(state2.active_version, 1)

    def test_optimistic_lock_and_cross_module_invalidation(self) -> None:
        obs_dag = _DummyObserver()
        obs_gate = _DummyObserver()
        obs_audit = _DummyObserver()
        self.vault.register_cache_target("grade_alias_dag", obs_dag)
        self.vault.register_cache_target("coating_compat_gate", obs_gate)
        self.vault.register_cache_target("insert_audit_log", obs_audit)

        payload_v2 = {
            "alias_edges": [{"src": "黄皮", "dst": "YBC251", "weight": 0.92, "priority": 11}],
            "grade_profiles": {"YBC251": {"coating_class": "THICK_CVD"}},
            "gate_windows": [],
        }
        snap, event = self.vault.publish_edition(
            edition_id="ed-v2",
            payload=payload_v2,
            expected_version=1,
            description="Second edition",
            activate=True,
        )
        self.assertEqual(snap.version, 2)
        self.assertEqual(snap.status, EditionStatus.ACTIVE)
        self.assertIsNotNone(event)
        assert event is not None
        self.assertEqual(
            event.notified_modules,
            ("coating_compat_gate", "grade_alias_dag", "insert_audit_log"),
        )
        self.assertEqual(len(obs_dag.events), 1)
        self.assertEqual(len(obs_gate.events), 1)
        self.assertEqual(len(obs_audit.events), 1)

        # Stale commit with expected_version=1 must be rejected
        with self.assertRaises(StaleEditionCommitError) as ctx:
            self.vault.publish_edition(
                edition_id="ed-v3-stale",
                payload=payload_v2,
                expected_version=1,
            )
        self.assertEqual(ctx.exception.expected_version, 1)
        self.assertEqual(ctx.exception.actual_version, 2)

    def test_deterministic_canary_routing_and_ratio_validation(self) -> None:
        payload_canary = {
            "alias_edges": [{"src": "黑陶瓷", "dst": "CC650", "weight": 0.95, "priority": 12}],
            "grade_profiles": {},
            "gate_windows": [],
        }
        self.vault.publish_edition("ed-canary", payload_canary, expected_version=1, activate=False)
        state, _ = self.vault.start_canary("ed-canary", canary_ratio=0.5, expected_version=1)
        self.assertEqual(state.canary_edition_id, "ed-canary")
        self.assertAlmostEqual(state.canary_ratio, 0.5)

        first_pick, first_is_canary = self.vault.resolve_edition_for_request("machinist-req-42")
        second_pick, second_is_canary = self.vault.resolve_edition_for_request("machinist-req-42")
        self.assertEqual(first_pick.edition_id, second_pick.edition_id)
        self.assertEqual(first_is_canary, second_is_canary)

        with self.assertRaises(InvalidCanaryRatioError):
            self.vault.start_canary("ed-canary", canary_ratio=1.25, expected_version=state.active_version)

    def test_rollback_restores_previous_config_hash_and_logs_invalidation(self) -> None:
        obs = _DummyObserver()
        self.vault.register_cache_target("grade_alias_dag", obs)
        v1_hash = self.vault.get_state().active_config_hash

        self.vault.publish_edition(
            "ed-v2",
            {"alias_edges": [{"src": "紫皮", "dst": "KC5010"}], "grade_profiles": {}, "gate_windows": []},
            expected_version=1,
            activate=True,
        )
        rolled_state, rb_event = self.vault.rollback_edition(
            "ed-v1", expected_version=2, reason="BAD_REWRITE"
        )
        self.assertEqual(rolled_state.active_edition_id, "ed-v1")
        self.assertEqual(rolled_state.active_config_hash, v1_hash)
        self.assertEqual(rolled_state.active_version, 3)
        self.assertIn("ROLLBACK:BAD_REWRITE:ed-v1", rb_event.reason)
        inv_log = self.vault.list_invalidation_log()
        self.assertGreaterEqual(len(inv_log), 2)

    def test_config_hash_order_invariant(self) -> None:
        p1 = {
            "alias_edges": [{"src": "A", "dst": "B"}],
            "grade_profiles": {"G1": {"b": 2, "a": 1}},
            "gate_windows": [],
        }
        p2 = {
            "gate_windows": [],
            "grade_profiles": {"G1": {"a": 1, "b": 2}},
            "alias_edges": [{"dst": "B", "src": "A"}],
        }
        snap1, _ = self.vault.publish_edition("ed-order-1", p1, expected_version=1, activate=False)
        snap2, _ = self.vault.publish_edition("ed-order-2", p2, expected_version=1, activate=False)
        self.assertEqual(snap1.config_hash, snap2.config_hash)

    def test_missing_edition_raises_not_found(self) -> None:
        with self.assertRaises(EditionNotFoundError):
            self.vault.get_edition("non-existent-edition")
        with self.assertRaises(EditionNotFoundError):
            self.vault.rollback_edition("non-existent-edition", expected_version=1)


if __name__ == "__main__":
    unittest.main()
