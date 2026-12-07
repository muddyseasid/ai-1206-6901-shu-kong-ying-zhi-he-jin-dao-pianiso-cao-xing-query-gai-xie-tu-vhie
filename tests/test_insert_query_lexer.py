"""Unit tests for insert_query_lexer module."""

from __future__ import annotations

import unittest

from carbide_insert_query.insert_query_lexer import (
    InsertQueryLexerService,
    LexerConfig,
    LexerError,
    TokenCategory,
)


class TestInsertQueryLexer(unittest.TestCase):
    def setUp(self) -> None:
        self.lexer = InsertQueryLexerService()

    def test_nfkc_emoji_zero_width_span_alignment(self) -> None:
        raw = "\ufeffＷＮＭＧ\u200b０８０４０８-ＭＦ ⚙️ 黑陶瓷 断续切削 🔥"
        result = self.lexer.lex(raw)
        self.assertTrue(result.verify_span_roundtrip())
        self.assertGreaterEqual(result.stats.stripped_zero_width_count, 2)
        self.assertGreater(result.stats.fullwidth_converted_count, 5)

        iso_tokens = result.tokens_by_category(TokenCategory.ISO_CODE)
        self.assertEqual(len(iso_tokens), 1)
        iso_tok = iso_tokens[0]
        self.assertEqual(iso_tok.normalized, "WNMG080408-MF")
        self.assertEqual(raw[iso_tok.char_start : iso_tok.char_end], iso_tok.raw_slice)
        raw_bytes = raw.encode("utf-8")
        self.assertEqual(
            raw_bytes[iso_tok.byte_start : iso_tok.byte_end].decode("utf-8"),
            iso_tok.raw_slice,
        )

        slang_tokens = result.tokens_by_category(TokenCategory.COATING_SLANG)
        self.assertEqual([t.normalized for t in slang_tokens], ["黑陶瓷"])
        slang_tok = slang_tokens[0]
        self.assertEqual(raw[slang_tok.char_start : slang_tok.char_end], "黑陶瓷")
        self.assertEqual(
            raw_bytes[slang_tok.byte_start : slang_tok.byte_end].decode("utf-8"),
            "黑陶瓷",
        )

    def test_combining_diacritic_and_ligature_offset_preservation(self) -> None:
        raw = "caf\u0065\u0301 \ufb01nish CNMG120408-PM"
        result = self.lexer.lex(raw)
        self.assertTrue(result.verify_span_roundtrip())
        iso_tok = result.tokens_by_category(TokenCategory.ISO_CODE)[0]
        self.assertEqual(iso_tok.normalized, "CNMG120408-PM")
        self.assertEqual(raw[iso_tok.char_start : iso_tok.char_end], "CNMG120408-PM")
        first_tok = result.tokens[0]
        self.assertEqual(raw[first_tok.char_start : first_tok.char_end], "caf\u0065\u0301")

    def test_token_category_classification_for_shop_slang(self) -> None:
        raw = "80度菱形 黄皮 不锈钢 断续粗车 GC4325"
        result = self.lexer.lex(raw)
        cats = {t.normalized: t.category for t in result.tokens}
        self.assertEqual(cats["80度菱形"], TokenCategory.GEOMETRY_TERM)
        self.assertEqual(cats["黄皮"], TokenCategory.COATING_SLANG)
        self.assertEqual(cats["不锈钢"], TokenCategory.MATERIAL_SLANG)
        self.assertEqual(cats["断续粗车"], TokenCategory.CUTTING_MODE)
        self.assertEqual(cats["GC4325"], TokenCategory.GRADE_TOKEN)

    def test_empty_and_zero_width_only_queries_raise_explicit_error(self) -> None:
        with self.assertRaises(LexerError) as ctx_empty:
            self.lexer.lex("   \t\n  ")
        self.assertEqual(ctx_empty.exception.code, "EMPTY_QUERY")

        with self.assertRaises(LexerError) as ctx_zw:
            self.lexer.lex("\u200b\ufeff\u200d\u2060")
        self.assertEqual(ctx_zw.exception.code, "ONLY_CONTROL_CHARS")

    def test_max_query_length_boundary_enforced(self) -> None:
        bounded = InsertQueryLexerService(LexerConfig(max_query_chars=16))
        ok = bounded.lex("CNMG120408-PM")
        self.assertEqual(ok.tokens[0].normalized, "CNMG120408-PM")
        with self.assertRaises(LexerError) as ctx:
            bounded.lex("CNMG120408-PM 断续切削 超长查询")
        self.assertEqual(ctx.exception.code, "QUERY_TOO_LONG")

    def test_batch_lex_matches_single_lex_elementwise(self) -> None:
        samples = [
            "ＣＮＭＧ１２０４０８-ＰＭ",
            "ＤＣＭＴ11T304-MF 紫皮",
            "CC650 黑陶瓷 连续切削",
        ]
        batch_out = self.lexer.batch_lex(samples)
        single_out = [self.lexer.lex(s) for s in samples]
        self.assertEqual([b.to_dict() for b in batch_out], [s.to_dict() for s in single_out])


if __name__ == "__main__":
    unittest.main()
