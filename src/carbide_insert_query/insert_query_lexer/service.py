"""Query cleaning, NFKC/full-width conversion, and exact char/UTF-8 byte alignment."""

from __future__ import annotations

import re
import unicodedata
from typing import Iterable

from carbide_insert_query.insert_query_lexer.contracts import (
    AlignmentStats,
    LexedToken,
    LexerConfig,
    LexerError,
    LexerResult,
    TokenCategory,
)

ZERO_WIDTH_CODEPOINTS = frozenset(
    {
        "\u200b",  # ZERO WIDTH SPACE
        "\u200c",  # ZERO WIDTH NON-JOINER
        "\u200d",  # ZERO WIDTH JOINER
        "\u200e",  # LEFT-TO-RIGHT MARK
        "\u200f",  # RIGHT-TO-LEFT MARK
        "\u2060",  # WORD JOINER
        "\ufeff",  # BOM / ZERO WIDTH NO-BREAK SPACE
        "\u00ad",  # SOFT HYPHEN
        "\u180e",  # MONGOLIAN VOWEL SEPARATOR
    }
)

ISO_INSERT_RE = re.compile(
    r"^[CDRSTVW][ABCEFGKMNOP][EGKMNU][ACDFGHJMNRUWXT]\d{2}[T\d]{2}[M\d]{2}(?:-[A-Z0-9]{1,4})?$",
    re.IGNORECASE,
)
ISO_PREFIX_RE = re.compile(r"^(CNMG|WNMG|DNMG|SNMG|TNMG|VNMG|CCMT|DCMT|TCMT|SCMT|SNGA|CNGA)$", re.I)
GRADE_TOKEN_RE = re.compile(
    r"^(?:GC\d{4}|KC\d{4}|CC\d{3}|TN\d{2,3}|YBC\d{3}|YBD\d{3}|CN\d{4}|PR\d{4}|CA\d{4}|AC\d{4})$",
    re.IGNORECASE,
)

CUTTING_MODE_TERMS = frozenset(
    {
        "断续",
        "断续切削",
        "重断续",
        "断续粗车",
        "断续铣削",
        "连续切削",
        "连续车削",
        "精车",
        "半精车",
        "粗车",
        "重粗车",
        "interrupted",
        "heavy_interrupted",
        "continuous",
        "finishing",
        "roughing",
    }
)

MATERIAL_SLANG_TERMS = frozenset(
    {
        "不锈钢",
        "铸铁",
        "灰铸铁",
        "球墨铸铁",
        "淬硬钢",
        "碳钢",
        "45号钢",
        "钢件",
        "钛合金",
        "高温合金",
        "铝合金",
        "inconel",
        "iso-p",
        "iso-m",
        "iso-k",
        "iso-s",
        "iso-h",
    }
)

COATING_SLANG_TERMS = frozenset(
    {
        "黄皮",
        "黑皮",
        "紫皮",
        "金黄涂层",
        "金黄厚涂层",
        "陶瓷",
        "白陶瓷",
        "黑陶瓷",
        "混合陶瓷",
        "金属陶瓷",
        "pvd",
        "cvd",
        "cvd厚膜",
        "al2o3",
        "altin",
        "tialn",
        "ticn",
        "cbn",
    }
)

GEOMETRY_TERMS = frozenset(
    {
        "80度菱形",
        "55度菱形",
        "35度菱形",
        "桃形刀片",
        "正角精车",
        "负角刀片",
        "通用半精槽",
        "不锈钢精车槽",
        "重粗车双面槽",
        "断屑槽",
        "主偏角",
        "刀尖圆弧",
    }
)

TOKEN_SEGMENT_RE = re.compile(
    r"\d+(?:\.\d+)?度[\u4e00-\u9fff]+|\d+号钢|"
    r"[A-Za-z0-9\u00c0-\u024f]+(?:-[A-Za-z0-9\u00c0-\u024f]+)*|[\u4e00-\u9fff]+|\S"
)


def _is_zero_width(ch: str) -> bool:
    return ch in ZERO_WIDTH_CODEPOINTS or unicodedata.category(ch) == "Cf"


def _is_combining(ch: str) -> bool:
    return unicodedata.category(ch) in {"Mn", "Mc", "Me"}


def _is_fullwidth_printable(ch: str) -> bool:
    code = ord(ch)
    return ch == "\u3000" or (0xFF01 <= code <= 0xFF5E)


def _group_grapheme_clusters(raw_query: str) -> list[tuple[int, int, str]]:
    """Group base characters with trailing combining marks to keep NFKC alignment atomic."""
    clusters: list[tuple[int, int, str]] = []
    idx = 0
    length = len(raw_query)
    while idx < length:
        start = idx
        idx += 1
        while idx < length and _is_combining(raw_query[idx]):
            idx += 1
        clusters.append((start, idx, raw_query[start:idx]))
    return clusters


class InsertQueryLexerService:
    """Lexical preprocessor preserving exact source character and UTF-8 byte coordinates."""

    def __init__(self, config: LexerConfig | None = None) -> None:
        self.config = config or LexerConfig()

    def _classify_token(self, norm_text: str) -> TokenCategory:
        upper = norm_text.upper()
        lower = norm_text.lower()
        if ISO_INSERT_RE.match(upper) or ISO_PREFIX_RE.match(upper):
            return TokenCategory.ISO_CODE
        if GRADE_TOKEN_RE.match(upper):
            return TokenCategory.GRADE_TOKEN
        if norm_text in CUTTING_MODE_TERMS or lower in CUTTING_MODE_TERMS:
            return TokenCategory.CUTTING_MODE
        if norm_text in MATERIAL_SLANG_TERMS or lower in MATERIAL_SLANG_TERMS:
            return TokenCategory.MATERIAL_SLANG
        if norm_text in COATING_SLANG_TERMS or lower in COATING_SLANG_TERMS:
            return TokenCategory.COATING_SLANG
        if norm_text in GEOMETRY_TERMS or re.match(r"^(?:\d+(?:\.\d+)?度|r\d+(?:\.\d+)?|\d{6})$", lower):
            return TokenCategory.GEOMETRY_TERM
        return TokenCategory.GENERAL_TERM

    @staticmethod
    def _utf8_prefix_offsets(raw_query: str) -> list[int]:
        offsets = [0]
        running = 0
        for ch in raw_query:
            running += len(ch.encode("utf-8"))
            offsets.append(running)
        return offsets

    @staticmethod
    def _is_separating_token(ch: str) -> bool:
        return ch.isspace() or unicodedata.category(ch).startswith(("Z", "P")) and ch not in {"-", "."}

    def lex(self, raw_query: str) -> LexerResult:
        """Clean raw query and emit aligned tokens with exact char and UTF-8 byte spans."""
        if not isinstance(raw_query, str):
            raise LexerError("INVALID_TYPE", "Query input must be a string")
        if len(raw_query) > self.config.max_query_chars:
            raise LexerError(
                "QUERY_TOO_LONG",
                f"Query length {len(raw_query)} exceeds max {self.config.max_query_chars}",
            )
        if not raw_query.strip():
            raise LexerError("EMPTY_QUERY", "Query must contain non-whitespace characters")

        byte_offsets = self._utf8_prefix_offsets(raw_query)
        clusters = _group_grapheme_clusters(raw_query)

        norm_chars: list[str] = []
        norm_char_starts: list[int] = []
        norm_char_ends: list[int] = []
        stripped_zw = 0
        fullwidth_count = 0
        nfkc_expanded = 0
        warnings: list[str] = []

        for c_start, c_end, cluster in clusters:
            if len(cluster) == 1 and self.config.strip_zero_width and _is_zero_width(cluster):
                stripped_zw += 1
                continue

            if len(cluster) == 1 and _is_fullwidth_printable(cluster):
                fullwidth_count += 1

            transformed = unicodedata.normalize("NFKC", cluster) if self.config.apply_nfkc else cluster
            if len(transformed) > len(cluster):
                nfkc_expanded += 1

            if len(transformed) == 1 and self.config.strip_zero_width and _is_zero_width(transformed):
                stripped_zw += 1
                continue

            for out_ch in transformed:
                norm_chars.append(out_ch)
                norm_char_starts.append(c_start)
                norm_char_ends.append(c_end)

        normalized_query = "".join(norm_chars)
        if not normalized_query.strip():
            raise LexerError("ONLY_CONTROL_CHARS", "Query contains only zero-width or whitespace characters")

        if stripped_zw > 0:
            warnings.append(f"STRIPPED_ZERO_WIDTH:{stripped_zw}")

        tokens: list[LexedToken] = []
        for match in TOKEN_SEGMENT_RE.finditer(normalized_query):
            n_start, n_end = match.span()
            segment = match.group(0)
            if len(segment) == 1 and self._is_separating_token(segment):
                continue

            orig_start = min(norm_char_starts[n_start:n_end])
            orig_end = max(norm_char_ends[n_start:n_end])
            byte_start = byte_offsets[orig_start]
            byte_end = byte_offsets[orig_end]
            raw_slice = raw_query[orig_start:orig_end]
            category = self._classify_token(segment)

            norm_value = segment
            if self.config.uppercase_ascii_codes and category in {
                TokenCategory.ISO_CODE,
                TokenCategory.GRADE_TOKEN,
            }:
                norm_value = segment.upper()

            tokens.append(
                LexedToken(
                    raw_slice=raw_slice,
                    normalized=norm_value,
                    category=category,
                    char_start=orig_start,
                    char_end=orig_end,
                    byte_start=byte_start,
                    byte_end=byte_end,
                    norm_start=n_start,
                    norm_end=n_end,
                )
            )

        stats = AlignmentStats(
            raw_char_length=len(raw_query),
            raw_byte_length=byte_offsets[-1],
            normalized_char_length=len(normalized_query),
            stripped_zero_width_count=stripped_zw,
            fullwidth_converted_count=fullwidth_count,
            nfkc_expanded_count=nfkc_expanded,
        )
        return LexerResult(
            raw_query=raw_query,
            normalized_query=normalized_query,
            tokens=tuple(tokens),
            stats=stats,
            warnings=tuple(warnings),
        )

    def batch_lex(self, queries: Iterable[str]) -> list[LexerResult]:
        """Lex multiple queries sequentially with identical per-query invariants."""
        return [self.lex(q) for q in queries]
