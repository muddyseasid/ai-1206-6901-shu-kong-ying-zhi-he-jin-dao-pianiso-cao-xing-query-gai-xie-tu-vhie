"""Data contracts for carbide insert query lexical normalization and span alignment."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class TokenCategory(str, Enum):
    """Domain classification of lexical tokens in carbide insert search queries."""

    ISO_CODE = "ISO_CODE"
    GRADE_TOKEN = "GRADE_TOKEN"
    CUTTING_MODE = "CUTTING_MODE"
    MATERIAL_SLANG = "MATERIAL_SLANG"
    COATING_SLANG = "COATING_SLANG"
    GEOMETRY_TERM = "GEOMETRY_TERM"
    GENERAL_TERM = "GENERAL_TERM"


class LexerError(ValueError):
    """Raised when lexical normalization receives invalid or oversized input."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"[{code}] {message}")


@dataclass(frozen=True)
class LexerConfig:
    """Configuration parameters controlling character cleaning and tokenization."""

    strip_zero_width: bool = True
    apply_nfkc: bool = True
    max_query_chars: int = 512
    uppercase_ascii_codes: bool = True

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LexerConfig:
        return cls(
            strip_zero_width=bool(data.get("strip_zero_width", True)),
            apply_nfkc=bool(data.get("apply_nfkc", True)),
            max_query_chars=int(data.get("max_query_chars", 512)),
            uppercase_ascii_codes=bool(data.get("uppercase_ascii_codes", True)),
        )


@dataclass(frozen=True)
class AlignmentStats:
    """Summary counters describing character cleaning and Unicode expansion."""

    raw_char_length: int
    raw_byte_length: int
    normalized_char_length: int
    stripped_zero_width_count: int
    fullwidth_converted_count: int
    nfkc_expanded_count: int

    def to_dict(self) -> dict[str, int]:
        return {
            "raw_char_length": self.raw_char_length,
            "raw_byte_length": self.raw_byte_length,
            "normalized_char_length": self.normalized_char_length,
            "stripped_zero_width_count": self.stripped_zero_width_count,
            "fullwidth_converted_count": self.fullwidth_converted_count,
            "nfkc_expanded_count": self.nfkc_expanded_count,
        }


@dataclass(frozen=True)
class LexedToken:
    """Single token carrying both normalized form and exact original character/byte offsets."""

    raw_slice: str
    normalized: str
    category: TokenCategory
    char_start: int
    char_end: int
    byte_start: int
    byte_end: int
    norm_start: int
    norm_end: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_slice": self.raw_slice,
            "normalized": self.normalized,
            "category": self.category.value,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "norm_start": self.norm_start,
            "norm_end": self.norm_end,
        }


@dataclass(frozen=True)
class LexerResult:
    """Complete lexical analysis result preserving reversible source coordinates."""

    raw_query: str
    normalized_query: str
    tokens: tuple[LexedToken, ...]
    stats: AlignmentStats
    warnings: tuple[str, ...] = field(default_factory=tuple)

    def verify_span_roundtrip(self) -> bool:
        """Verify that every token's character and UTF-8 byte offsets roundtrip identically."""
        raw_bytes = self.raw_query.encode("utf-8")
        for tok in self.tokens:
            expected_slice = self.raw_query[tok.char_start : tok.char_end]
            decoded_bytes = raw_bytes[tok.byte_start : tok.byte_end].decode("utf-8")
            if tok.raw_slice != expected_slice or decoded_bytes != expected_slice:
                return False
        return True

    def tokens_by_category(self, category: TokenCategory) -> tuple[LexedToken, ...]:
        """Filter tokens belonging to a specific lexical category."""
        return tuple(tok for tok in self.tokens if tok.category == category)

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_query": self.raw_query,
            "normalized_query": self.normalized_query,
            "tokens": [tok.to_dict() for tok in self.tokens],
            "stats": self.stats.to_dict(),
            "warnings": list(self.warnings),
            "span_roundtrip_ok": self.verify_span_roundtrip(),
        }
