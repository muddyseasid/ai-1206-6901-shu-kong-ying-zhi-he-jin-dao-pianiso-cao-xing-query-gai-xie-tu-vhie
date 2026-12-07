"""Data contracts for directed alias graphs, Tarjan SCC condensation, and rewrite trees."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class AliasCycleError(ValueError):
    """Raised when strict cycle rejection encounters cyclic alias dependencies."""

    def __init__(self, cycle_paths: list[list[str]]) -> None:
        self.cycle_paths = cycle_paths
        formatted = "; ".join(" -> ".join(path) for path in cycle_paths)
        super().__init__(f"Cyclic alias rules detected: {formatted}")


@dataclass(frozen=True)
class RewriteConfig:
    """Bounded beam search and length-normalization parameters for DAG expansion."""

    max_depth: int = 4
    beam_width: int = 6
    length_penalty_alpha: float = 0.65
    collapse_scc_cycles: bool = True

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RewriteConfig:
        return cls(
            max_depth=int(data.get("max_depth", 4)),
            beam_width=int(data.get("beam_width", 6)),
            length_penalty_alpha=float(data.get("length_penalty_alpha", 0.65)),
            collapse_scc_cycles=bool(data.get("collapse_scc_cycles", True)),
        )


@dataclass(frozen=True)
class AliasEdge:
    """Weighted directed synonym edge in the coating/chipbreaker alias graph."""

    src: str
    dst: str
    weight: float = 0.9
    priority: int = 10

    def to_dict(self) -> dict[str, Any]:
        return {
            "src": self.src,
            "dst": self.dst,
            "weight": self.weight,
            "priority": self.priority,
        }


@dataclass(frozen=True)
class CycleDiagnostic:
    """Diagnostic record emitted when Tarjan SCC collapses a strongly connected cycle."""

    members: tuple[str, ...]
    representative: str
    broken_edges: tuple[tuple[str, str], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "members": list(self.members),
            "representative": self.representative,
            "broken_edges": [f"{u}->{v}" for u, v in self.broken_edges],
        }


@dataclass(frozen=True)
class RewritePathNode:
    """Single canonical rewrite candidate produced by length-normalized beam search."""

    target_term: str
    path: tuple[str, ...]
    raw_log_score: float
    normalized_score: float
    hop_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_term": self.target_term,
            "path": list(self.path),
            "raw_log_score": round(self.raw_log_score, 6),
            "normalized_score": round(self.normalized_score, 6),
            "hop_count": self.hop_count,
        }


@dataclass(frozen=True)
class RewriteTree:
    """Bounded rewrite tree anchored to a specific dictionary config_hash."""

    source_term: str
    condensed_root: str
    config_hash: str
    candidates: tuple[RewritePathNode, ...]
    collapsed_cycles: tuple[CycleDiagnostic, ...] = field(default_factory=tuple)
    cache_hit: bool = False

    def canonical_targets(self) -> list[str]:
        """Return ordered canonical rewrite terms without duplicates."""
        seen: set[str] = set()
        ordered: list[str] = []
        for cand in self.candidates:
            if cand.target_term not in seen:
                seen.add(cand.target_term)
                ordered.append(cand.target_term)
        return ordered

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_term": self.source_term,
            "condensed_root": self.condensed_root,
            "config_hash": self.config_hash,
            "candidates": [c.to_dict() for c in self.candidates],
            "collapsed_cycles": [c.to_dict() for c in self.collapsed_cycles],
            "cache_hit": self.cache_hit,
        }
