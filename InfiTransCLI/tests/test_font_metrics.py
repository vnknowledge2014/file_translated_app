"""Unit tests for TrueType font glyph metrics, font hygiene maps, and CJK script detection."""

from __future__ import annotations

import unicodedata

from infitrans.engine import font_metrics, verify
from infitrans.utils.language_detect import detect_language


class TestGlyphMeasurement:
    def test_empty_and_non_positive_point_sizes(self):
        assert font_metrics.measure_text_width_pt("") == 0.0
        assert font_metrics.measure_text_width_pt("Hello", font_pt=0.0) == 0.0
        assert font_metrics.measure_text_width_pt("Hello", font_pt=-5.0) == 0.0
        assert font_metrics.excel_max_digit_width_pt("Calibri", font_pt=0.0) == 5.335

    def test_proportional_advance_distinguishes_narrow_and_wide_glyphs(self):
        narrow = font_metrics.measure_text_width_pt("iiiiiiiiii", "Arial", 11.0)
        wide = font_metrics.measure_text_width_pt("WWWWWWWWWW", "Arial", 11.0)
        assert narrow > 0.0
        assert wide > narrow * 2.0

    def test_vietnamese_nfc_and_nfd_produce_identical_width(self):
        nfc = unicodedata.normalize("NFC", "Tiếng Việt Đắk Lắk — Hệ thống quản lý")
        nfd = unicodedata.normalize("NFD", nfc)
        w_nfc = font_metrics.measure_text_width_pt(nfc, "Arial", 11.0)
        w_nfd = font_metrics.measure_text_width_pt(nfd, "Arial", 11.0)
        assert abs(w_nfc - w_nfd) < 1e-6

    def test_mixed_cjk_latin_run_splitting_and_multiline_max(self):
        runs = font_metrics._split_script_runs("テストAPI構成123")
        assert runs == [
            (True, "テスト"),
            (False, "API"),
            (True, "構成"),
            (False, "123"),
        ]
        single = font_metrics.measure_text_width_pt(
            "Dòng thứ hai dài hơn nhiều", "Arial", 10.0
        )
        multi = font_metrics.measure_text_width_pt(
            "Ngắn\nDòng thứ hai dài hơn nhiều\nVừa", "Arial", 10.0
        )
        assert abs(multi - single) < 1e-6

    def test_lru_cache_memoizes_repeated_runs(self):
        font_metrics._cached_run_width_100pt.cache_clear()
        _ = font_metrics.measure_text_width_pt("Kiểm tra bộ nhớ đệm", "Arial", 11.0)
        misses_after_first = font_metrics.cache_info().misses
        _ = font_metrics.measure_text_width_pt("Kiểm tra bộ nhớ đệm", "Arial", 14.0)
        info = font_metrics.cache_info()
        assert info.hits >= 1
        assert info.misses == misses_after_first

    def test_calibri_excel_mdw_is_narrower_than_arial(self):
        cal_mdw = font_metrics.excel_max_digit_width_pt("Calibri", 11.0)
        ari_mdw = font_metrics.excel_max_digit_width_pt("Arial", 11.0)
        assert 4.5 <= cal_mdw < ari_mdw


class TestFontHygieneAndScriptDetection:
    def test_vietnamese_extended_detection(self):
        assert font_metrics.has_vietnamese_ext("") is False
        assert font_metrics.has_vietnamese_ext("01 / SYSTEM OVERVIEW") is False
        assert font_metrics.has_vietnamese_ext("Café résumé") is False
        assert font_metrics.has_vietnamese_ext("Đăng nhập hệ thống") is True
        assert font_metrics.has_vietnamese_ext("Tăng 200% sau 5 năm") is True
        assert font_metrics.has_vietnamese_ext("Ăn sáng") is True
        assert font_metrics.has_vietnamese_ext("Kĩ năng") is True
        assert font_metrics.has_vietnamese_ext("Mũ bảo hiểm") is True
        assert (
            font_metrics.has_vietnamese_ext(
                unicodedata.normalize("NFD", "Tăng kĩ năng")
            )
            is True
        )
        assert (
            font_metrics.has_vietnamese_ext(
                unicodedata.normalize("NFD", "Ước tính chi phí")
            )
            is True
        )

    def test_jp_and_non_vi_display_font_resolvers(self):
        assert font_metrics.resolve_jp_font("") is None
        assert font_metrics.resolve_jp_font("ＭＳ Ｐゴシック") == "Arial"
        assert font_metrics.resolve_jp_font("ms pgothic") == "Arial"
        assert font_metrics.resolve_jp_font("游明朝") == "Times New Roman"
        assert font_metrics.resolve_non_vi_display_font("Rajdhani") == "Arial"
        assert (
            font_metrics.resolve_non_vi_display_font("share tech mono")
            == "Courier New"
        )
        assert font_metrics.resolve_non_vi_display_font("Arial") is None
        assert "material icons" in font_metrics.ICON_TYPEFACES

    def test_halfwidth_katakana_and_decorative_brackets(self):
        assert detect_language("ｶﾀｶﾅ ﾃｽﾄ ｼｽﾃﾑ") == "ja"
        chk_hw = verify.check_residue("Báo cáo ｶﾀｶﾅ", "ja")
        assert chk_hw.passed is False

        chk_ext_a = verify.check_residue("Ký tự hiếm 㐀㐁", "ja")
        assert chk_ext_a.passed is False

        # Decorative lenticular brackets 【...】 are intentional section markers, not residue
        chk_brackets = verify.check_residue("【Báo cáo tổng hợp】 Nội dung sạch", "ja")
        assert chk_brackets.passed is True
        assert chk_brackets.score == 1.0
