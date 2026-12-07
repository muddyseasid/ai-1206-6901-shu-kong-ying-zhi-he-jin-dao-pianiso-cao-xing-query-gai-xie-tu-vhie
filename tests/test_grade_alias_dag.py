"""Unit tests for grade_alias_dag module."""

from __future__ import annotations

import unittest

from carbide_insert_query.grade_alias_dag import (
    AliasCycleError,
    AliasEdge,
    GradeAliasDagService,
    RewriteConfig,
)
from carbide_insert_query.tool_edition_vault import EditionChangeEvent


class TestGradeAliasDag(unittest.TestCase):
    def setUp(self) -> None:
        self.dag = GradeAliasDagService(
            RewriteConfig(max_depth=4, beam_width=6, length_penalty_alpha=0.65)
        )

    def test_tarjan_scc_collapses_cyclic_aliases(self) -> None:
        cyclic_edges = [
            AliasEdge("黄皮", "CVD厚膜", 0.92, 10),
            AliasEdge("CVD厚膜", "金黄厚涂层", 0.90, 9),
            AliasEdge("金黄厚涂层", "黄皮", 0.88, 8),
            AliasEdge("CVD厚膜", "GC4325", 0.95, 14),
        ]
        tree = self.dag.expand_term("黄皮", cyclic_edges, config_hash="hash-v1")
        self.assertEqual(len(tree.collapsed_cycles), 1)
        cycle_diag = tree.collapsed_cycles[0]
        self.assertEqual(set(cycle_diag.members), {"黄皮", "CVD厚膜", "金黄厚涂层"})
        self.assertIn("GC4325", tree.canonical_targets())

    def test_strict_cycle_rejection_raises_explicit_cycle_paths(self) -> None:
        cyclic_edges = [
            {"src": "A", "dst": "B", "weight": 0.9, "priority": 10},
            {"src": "B", "dst": "C", "weight": 0.9, "priority": 10},
            {"src": "C", "dst": "A", "weight": 0.9, "priority": 10},
        ]
        with self.assertRaises(AliasCycleError) as ctx:
            self.dag.compile_graph(cyclic_edges, config_hash="strict-h1", strict_reject_cycles=True)
        self.assertTrue(ctx.exception.cycle_paths)
        self.assertEqual(set(ctx.exception.cycle_paths[0]), {"A", "B", "C"})

    def test_self_loop_detected_and_condensed(self) -> None:
        edges = [
            AliasEdge("黑陶瓷", "黑陶瓷", 1.0, 5),
            AliasEdge("黑陶瓷", "CC650", 0.96, 12),
        ]
        tree = self.dag.expand_term("黑陶瓷", edges, config_hash="hash-self")
        self.assertEqual(len(tree.collapsed_cycles), 1)
        self.assertEqual(tree.collapsed_cycles[0].broken_edges, (("黑陶瓷", "黑陶瓷"),))
        self.assertEqual(tree.canonical_targets(), ["CC650"])

    def test_length_normalized_scoring_prevents_depth_bias(self) -> None:
        edges = [
            AliasEdge("紫皮", "PVD-AlTiN", 0.85, 10),
            AliasEdge("PVD-AlTiN", "KC5010", 0.85, 10),
            AliasEdge("紫皮", "通用替代", 0.70, 5),
        ]
        tree = self.dag.expand_term("紫皮", edges, config_hash="hash-norm")
        by_target = {c.target_term: c for c in tree.candidates}
        # 2-hop path log(0.85)+log(0.85) = -0.3250, normalized by 2^0.65 = 1.569 -> -0.207
        # 1-hop path log(0.70) = -0.3567, normalized by 1^0.65 = 1.0 -> -0.3567
        self.assertGreater(by_target["KC5010"].normalized_score, by_target["通用替代"].normalized_score)
        self.assertGreater(by_target["KC5010"].normalized_score, by_target["KC5010"].raw_log_score)

    def test_bounded_depth_and_beam_width_respected(self) -> None:
        bounded = GradeAliasDagService(RewriteConfig(max_depth=2, beam_width=2))
        edges = [
            AliasEdge("N0", "N1", 0.95, 10),
            AliasEdge("N1", "N2", 0.95, 10),
            AliasEdge("N2", "N3_OUT_OF_DEPTH", 0.95, 10),
        ]
        tree = bounded.expand_term("N0", edges, config_hash="hash-depth")
        targets = tree.canonical_targets()
        self.assertIn("N1", targets)
        self.assertIn("N2", targets)
        self.assertNotIn("N3_OUT_OF_DEPTH", targets)

    def test_config_hash_cache_hit_and_edition_change_invalidation(self) -> None:
        edges_v1 = [AliasEdge("黄皮", "GC4325", 0.95, 12)]
        first = self.dag.expand_term("黄皮", edges_v1, config_hash="h-v1")
        second = self.dag.expand_term("黄皮", edges_v1, config_hash="h-v1")
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)
        self.assertEqual(self.dag.cache_size(), 1)

        evicted = self.dag.on_edition_changed(
            EditionChangeEvent(
                old_config_hash="h-v1",
                new_config_hash="h-v2",
                active_edition_id="ed-v2",
                active_version=2,
                reason="PUBLISH",
                emitted_at="2026-12-06T00:00:00Z",
            )
        )
        self.assertEqual(evicted, 1)
        self.assertEqual(self.dag.cache_size(), 0)

        edges_v2 = [AliasEdge("黄皮", "YBC251", 0.95, 12)]
        after = self.dag.expand_term("黄皮", edges_v2, config_hash="h-v2")
        self.assertFalse(after.cache_hit)
        self.assertEqual(after.canonical_targets(), ["YBC251"])


if __name__ == "__main__":
    unittest.main()
