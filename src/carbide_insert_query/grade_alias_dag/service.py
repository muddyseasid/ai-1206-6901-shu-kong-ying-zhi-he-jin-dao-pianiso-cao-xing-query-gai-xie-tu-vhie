"""Directed alias graph condensation via Tarjan SCC and length-normalized beam expansion."""

from __future__ import annotations

import math
from collections import defaultdict
from typing import Any, Iterable

from carbide_insert_query.grade_alias_dag.contracts import (
    AliasCycleError,
    AliasEdge,
    CycleDiagnostic,
    RewriteConfig,
    RewritePathNode,
    RewriteTree,
)
from carbide_insert_query.tool_edition_vault.contracts import EditionChangeEvent


class _CompiledDag:
    """Internal condensed DAG representation compiled for a single config_hash."""

    def __init__(
        self,
        config_hash: str,
        node_to_rep: dict[str, str],
        adj: dict[str, list[tuple[str, float, int]]],
        cycles: tuple[CycleDiagnostic, ...],
    ) -> None:
        self.config_hash = config_hash
        self.node_to_rep = node_to_rep
        self.adj = adj
        self.cycles = cycles


class GradeAliasDagService:
    """Condenses cyclic synonym graphs via Tarjan SCC and expands bounded rewrite trees."""

    def __init__(self, config: RewriteConfig | None = None) -> None:
        self.config = config or RewriteConfig()
        self._compiled_by_hash: dict[str, _CompiledDag] = {}
        self._rewrite_cache: dict[tuple[str, str], RewriteTree] = {}
        self._active_config_hash: str | None = None
        self.invalidation_count: int = 0

    def cache_size(self) -> int:
        """Return the number of cached rewrite trees currently held."""
        return len(self._rewrite_cache)

    def on_edition_changed(self, event: EditionChangeEvent) -> int:
        """Evict cached rewrite trees and compiled graphs belonging to superseded editions."""
        self._active_config_hash = event.new_config_hash
        stale_keys = [
            key for key in self._rewrite_cache if key[1] != event.new_config_hash
        ]
        for key in stale_keys:
            del self._rewrite_cache[key]

        stale_hashes = [
            cfg_hash
            for cfg_hash in self._compiled_by_hash
            if cfg_hash != event.new_config_hash
        ]
        for cfg_hash in stale_hashes:
            del self._compiled_by_hash[cfg_hash]

        self.invalidation_count += 1
        return len(stale_keys)

    @staticmethod
    def _parse_edges(raw_edges: Iterable[AliasEdge | dict[str, Any]]) -> list[AliasEdge]:
        edges: list[AliasEdge] = []
        for item in raw_edges:
            if isinstance(item, AliasEdge):
                edges.append(item)
            else:
                edges.append(
                    AliasEdge(
                        src=str(item["src"]).strip(),
                        dst=str(item["dst"]).strip(),
                        weight=float(item.get("weight", 0.9)),
                        priority=int(item.get("priority", 10)),
                    )
                )
        return edges

    @staticmethod
    def _tarjan_scc(nodes: list[str], adj: dict[str, list[AliasEdge]]) -> list[list[str]]:
        """Iterative-safe Tarjan strongly connected components algorithm."""
        index_counter = 0
        indices: dict[str, int] = {}
        lowlink: dict[str, int] = {}
        stack: list[str] = []
        on_stack: set[str] = set()
        components: list[list[str]] = []

        def strongconnect(node: str) -> None:
            nonlocal index_counter
            indices[node] = index_counter
            lowlink[node] = index_counter
            index_counter += 1
            stack.append(node)
            on_stack.add(node)

            for edge in adj.get(node, ()):
                nxt = edge.dst
                if nxt not in indices:
                    strongconnect(nxt)
                    lowlink[node] = min(lowlink[node], lowlink[nxt])
                elif nxt in on_stack:
                    lowlink[node] = min(lowlink[node], indices[nxt])

            if lowlink[node] == indices[node]:
                comp: list[str] = []
                while True:
                    member = stack.pop()
                    on_stack.remove(member)
                    comp.append(member)
                    if member == node:
                        break
                components.append(sorted(comp))

        for vertex in sorted(nodes):
            if vertex not in indices:
                strongconnect(vertex)
        return components

    def compile_graph(
        self,
        raw_edges: Iterable[AliasEdge | dict[str, Any]],
        config_hash: str,
        strict_reject_cycles: bool = False,
    ) -> _CompiledDag:
        """Build a cycle-free condensed DAG from alias edges using Tarjan SCC."""
        if config_hash in self._compiled_by_hash and not strict_reject_cycles:
            return self._compiled_by_hash[config_hash]

        edges = self._parse_edges(raw_edges)
        nodes_set: set[str] = set()
        raw_adj: dict[str, list[AliasEdge]] = defaultdict(list)
        node_max_priority: dict[str, int] = defaultdict(int)

        for edge in edges:
            nodes_set.add(edge.src)
            nodes_set.add(edge.dst)
            raw_adj[edge.src].append(edge)
            node_max_priority[edge.dst] = max(node_max_priority[edge.dst], edge.priority)

        sccs = self._tarjan_scc(sorted(nodes_set), raw_adj)
        node_to_rep: dict[str, str] = {}
        cycles: list[CycleDiagnostic] = []
        cycle_paths_for_error: list[list[str]] = []

        for comp in sccs:
            has_self_loop = len(comp) == 1 and any(
                e.dst == comp[0] for e in raw_adj.get(comp[0], ())
            )
            if len(comp) > 1 or has_self_loop:
                if strict_reject_cycles or not self.config.collapse_scc_cycles:
                    cycle_paths_for_error.append(comp + [comp[0]])
                # Deterministic canonical representative: highest incoming priority, then alphabetical
                rep = sorted(
                    comp,
                    key=lambda name: (-node_max_priority.get(name, 0), len(name), name),
                )[0]
                comp_set = set(comp)
                broken = sorted(
                    (e.src, e.dst)
                    for u in comp
                    for e in raw_adj.get(u, ())
                    if e.dst in comp_set
                )
                cycles.append(
                    CycleDiagnostic(
                        members=tuple(comp),
                        representative=rep,
                        broken_edges=tuple(broken),
                    )
                )
                for member in comp:
                    node_to_rep[member] = rep
            else:
                node_to_rep[comp[0]] = comp[0]

        if cycle_paths_for_error and (strict_reject_cycles or not self.config.collapse_scc_cycles):
            raise AliasCycleError(cycle_paths_for_error)

        # Build condensed DAG adjacency without self-loops; keep max weight for parallel edges
        merged_edges: dict[tuple[str, str], tuple[float, int]] = {}
        for edge in edges:
            u = node_to_rep[edge.src]
            v = node_to_rep[edge.dst]
            if u == v:
                continue
            key = (u, v)
            prev = merged_edges.get(key)
            if prev is None or (edge.priority, edge.weight) > (prev[1], prev[0]):
                merged_edges[key] = (edge.weight, edge.priority)

        dag_adj: dict[str, list[tuple[str, float, int]]] = defaultdict(list)
        for (u, v), (weight, priority) in sorted(merged_edges.items()):
            dag_adj[u].append((v, weight, priority))
        for u in dag_adj:
            dag_adj[u].sort(key=lambda item: (-item[2], -item[1], item[0]))

        compiled = _CompiledDag(
            config_hash=config_hash,
            node_to_rep=node_to_rep,
            adj=dict(dag_adj),
            cycles=tuple(cycles),
        )
        self._compiled_by_hash[config_hash] = compiled
        return compiled

    def _length_normalized_score(self, raw_log_score: float, hop_count: int) -> float:
        denom = max(1, hop_count) ** self.config.length_penalty_alpha
        return raw_log_score / denom

    def expand_term(
        self,
        source_term: str,
        raw_edges: Iterable[AliasEdge | dict[str, Any]],
        config_hash: str,
    ) -> RewriteTree:
        """Expand a source term through the condensed DAG using bounded beam search."""
        self._active_config_hash = config_hash
        cache_key = (source_term, config_hash)
        cached = self._rewrite_cache.get(cache_key)
        if cached is not None:
            return RewriteTree(
                source_term=cached.source_term,
                condensed_root=cached.condensed_root,
                config_hash=cached.config_hash,
                candidates=cached.candidates,
                collapsed_cycles=cached.collapsed_cycles,
                cache_hit=True,
            )

        compiled = self.compile_graph(raw_edges, config_hash)
        root = compiled.node_to_rep.get(source_term, source_term)

        # Beam elements: (current_node, path_tuple, cumulative_log_score)
        beam: list[tuple[str, tuple[str, ...], float]] = [(root, (root,), 0.0)]
        collected: dict[str, RewritePathNode] = {}

        if root != source_term:
            collected[root] = RewritePathNode(
                target_term=root,
                path=(source_term, root),
                raw_log_score=math.log(0.95),
                normalized_score=self._length_normalized_score(math.log(0.95), 1),
                hop_count=1,
            )

        for depth in range(1, self.config.max_depth + 1):
            next_beam: list[tuple[str, tuple[str, ...], float]] = []
            for cur_node, path, cum_log in beam:
                for dst, weight, _priority in compiled.adj.get(cur_node, ()):
                    if dst in path:
                        continue
                    clamped_w = min(max(weight, 1e-4), 1.0)
                    new_log = cum_log + math.log(clamped_w)
                    new_path = path + (dst,)
                    norm_score = self._length_normalized_score(new_log, depth)
                    cand = RewritePathNode(
                        target_term=dst,
                        path=new_path,
                        raw_log_score=new_log,
                        normalized_score=norm_score,
                        hop_count=depth,
                    )
                    existing = collected.get(dst)
                    if existing is None or cand.normalized_score > existing.normalized_score:
                        collected[dst] = cand
                    next_beam.append((dst, new_path, new_log))
            if not next_beam:
                break
            next_beam.sort(
                key=lambda item: -self._length_normalized_score(item[2], depth)
            )
            beam = next_beam[: self.config.beam_width]

        ordered_candidates = tuple(
            sorted(
                collected.values(),
                key=lambda c: (-c.normalized_score, c.hop_count, c.target_term),
            )
        )
        tree = RewriteTree(
            source_term=source_term,
            condensed_root=root,
            config_hash=config_hash,
            candidates=ordered_candidates,
            collapsed_cycles=compiled.cycles,
            cache_hit=False,
        )
        self._rewrite_cache[cache_key] = tree
        return tree

    def expand_query_terms(
        self,
        terms: Iterable[str],
        raw_edges: Iterable[AliasEdge | dict[str, Any]],
        config_hash: str,
    ) -> list[RewriteTree]:
        """Expand a sequence of query terms against the active dictionary edition."""
        return [self.expand_term(term, raw_edges, config_hash) for term in terms]
