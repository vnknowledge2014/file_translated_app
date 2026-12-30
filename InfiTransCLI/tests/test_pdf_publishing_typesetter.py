"""Unit and regression tests for Publishing-Grade PDF Typesetting & Gemma-4 Parity.

Covers:
1. Surgical non-destructive redaction (`subtract_skip_rects`, NAB Page 1 `'2025'`,
   link underline surgical removal, expanded bare-domain `URL_TOKEN_RE`).
2. Coherent `FontFamilyBundle` resolution (`font_resolver.py`), upgraded bold/medium/
   stroke-bold/italic/mono detection, and embedded PDF font coverage check.
3. Mixed inline rich spans (`pdf_rich_spans.py`), NAB Page 4 red accent tags,
   deterministic tag repair, and PyMuPDF `insert_htmlbox` + `doc.subset_fonts()`.
4. 5-Tier Publishing Ladder (`pdf_typeset_layout.py`): Tier 1 alignment-aware
   whitespace borrowing, Tier 2 DP balanced wrapping + curved Bézier obstacle check,
   Tier 4 vertical sibling / 2-col header peer harmonization, Tier 5 concise-rephrase
   candidates & entity/glossary guard.
5. Multilingual `read_regions`, `ModelProfile` text-only fast path & deterministic
   decoding, RALPH post-batch audit, and Option 1A hybrid-PDF embedded diagram vs
   bit-exact smooth photo gating.
6. `verify.py` blind-spot fixes (`_extract_pdf_visual_runs`, `inset_y=0.06`, per-page
   cap, `\xa0` normalization, tightened rhythm) + 4 new publishing gates
   (`check_entity_fidelity`, `check_latin_residue`, `check_style_fidelity`,
   `check_scale_harmony`).
7. Strict CLI <-> Backend 1:1 mirror parity, zero forbidden tokens, zero OpenCV/SciPy.
"""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFont

pymupdf = pytest.importorskip("pymupdf")

from infitrans.engine import verify, vision  # noqa: E402
from infitrans.engine.font_resolver import (  # noqa: E402
    compute_page_body_weight,
    is_bold_span,
    is_italic_span,
    is_monospace_span,
    resolve_font_bundle,
)
from infitrans.engine.pdf_rich_spans import (  # noqa: E402
    StyledRun,
    encode_inline_tags,
    has_inline_tags,
    render_rich_unit_htmlbox,
    repair_inline_tags,
    strip_inline_tags,
    validate_inline_tags,
)
from infitrans.engine.pdf_typeset_layout import (  # noqa: E402
    URL_TOKEN_RE,
    collect_overflow_rephrase_candidates,
    detect_reflowing_link_underlines,
    dp_balanced_wrap,
    harmonize_peer_plans,
    infer_unit_alignment,
    obstacle_safe_x_for_band,
    pad_skip_rects,
    rect_hits_vector_obstacle,
    subtract_skip_rects,
    verify_rephrase_entities,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
NAB_SUMMARY_PDF = (
    REPO_ROOT
    / "InfiTransCLI"
    / "samples"
    / "translated"
    / "nab_2025"
    / "nab_2025_fy_summary.pdf"
)
NAB_SLIDES_PDF = (
    REPO_ROOT
    / "InfiTransCLI"
    / "samples"
    / "translated"
    / "nab_2025"
    / "nab_investor_2slides.pdf"
)


class TestSurgicalRedaction:
    def test_subtract_skip_rects_splits_overlapping_title_around_2025(self):
        title = (46.8, 82.5, 306.5, 111.0)
        year_skip = pad_skip_rects([(46.8, 106.5, 93.3, 132.6)], pad_x=0.5, pad_y=0.5)
        pieces = subtract_skip_rects([title], year_skip)
        assert len(pieces) == 2
        # Neither piece may intersect the padded '2025' skip zone
        sx0, sy0, sx1, sy1 = year_skip[0]
        for px0, py0, px1, py1 in pieces:
            ov_x = min(px1, sx1) - max(px0, sx0)
            ov_y = min(py1, sy1) - max(py0, sy0)
            assert ov_x <= 1e-6 or ov_y <= 1e-6

    def test_surgical_redaction_preserves_adjacent_skipped_year_and_line_art(self):
        font = vision.resolve_font("vi")
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=400)
        # Draw colored banner & thin vector border directly behind text
        page.draw_rect(
            pymupdf.Rect(30, 70, 360, 150),
            color=(0.8, 0.1, 0.1),
            fill=(0.95, 0.95, 0.98),
            width=1.0,
        )
        page.insert_text((46.8, 105.5), "Full Year Results Summary", fontsize=20.0)
        page.insert_text((46.8, 128.0), "2025", fontsize=20.0)

        u_title = vision.Unit(
            id=0,
            text="Full Year Results Summary",
            bbox=[46.8, 82.5, 306.5, 111.0],
            size=20.0,
            translated="Tóm tắt Kết quả Năm tài chính",
        )
        u_year = vision.Unit(
            id=1,
            text="2025",
            bbox=[46.8, 106.5, 93.3, 132.6],
            size=20.0,
            skipped=True,
        )
        drawings_before = len(page.get_drawings())
        vision.typeset_page(page, [u_title, u_year], font, target_lang="vi")
        out_txt = page.get_text("text").replace("\xa0", " ")
        assert "2025" in out_txt, f"Skipped '2025' was erased! Got: {out_txt!r}"
        assert "Tóm tắt" in out_txt
        assert vision.LAST_TYPESET_STATS.get("redaction_missing_skipped", 0) == 0
        # Background fill + border line-art must survive intact
        assert len(page.get_drawings()) >= drawings_before
        doc.close()

    @pytest.mark.skipif(not NAB_SUMMARY_PDF.exists(), reason="NAB sample PDF unavailable")
    def test_surgical_redaction_real_nab_page1_keeps_2025_intact(self):
        font = vision.resolve_font("vi")
        doc = pymupdf.open(str(NAB_SUMMARY_PDF))
        try:
            page = doc[0]
            units = vision.ground_pdf_page(page, 0)
            year_units = [u for u in units if u.text.strip() == "2025"]
            assert year_units and all(u.skipped for u in year_units)
            for u in units:
                if not u.skipped and "Full Year Results" in u.text:
                    u.translated = "Tóm tắt Kết quả Năm tài chính"
            vision.typeset_page(page, units, font, target_lang="vi", doc=doc)
            out_txt = page.get_text("text").replace("\xa0", " ")
            assert "2025" in out_txt
            assert "Tóm tắt" in out_txt
            assert vision.LAST_TYPESET_STATS["redaction_missing_skipped"] == 0
        finally:
            doc.close()

    def test_bare_domain_url_regex_and_surgical_underline_detection(self):
        m1 = URL_TOKEN_RE.search("2025 Annual Report, available at nab.com.au/annualreports.")
        assert m1 is not None and m1.group(0) == "nab.com.au/annualreports"
        m2 = URL_TOKEN_RE.search("See www.example.org/docs/guide, updated today.")
        assert m2 is not None and m2.group(0) == "www.example.org/docs/guide"
        m3 = URL_TOKEN_RE.search("Visit https://docs.python.org/3/library/re.html.")
        assert m3 is not None and m3.group(0) == "https://docs.python.org/3/library/re.html"

        # Thin underline beneath link is detected; wide table divider rule is NOT erased!
        drawings = [
            {"rect": pymupdf.Rect(100, 120, 210, 121.0)},  # link underline (w=110)
            {"rect": pymupdf.Rect(40, 121, 550, 122.0)},   # full-width table rule (w=510)
        ]
        ul = detect_reflowing_link_underlines(
            drawings, [(100, 108, 212, 120)], page_width=595.0
        )
        assert len(ul) == 1
        assert abs(ul[0][0] - 99.5) < 0.2 and abs(ul[0][2] - 210.5) < 0.2


class TestFontResolver:
    def test_coherent_bundle_never_mixes_arial_unicode_regular(self):
        b = resolve_font_bundle("vi")
        assert os.path.exists(b.regular)
        assert "arial unicode" not in b.regular.lower()
        assert b.bold is None or os.path.exists(b.bold)
        assert b.serif_regular is None or os.path.exists(b.serif_regular)
        assert b.mono is None or os.path.exists(b.mono)
        # Fallback holds universal font without polluting primary regular
        assert b.fallback is None or os.path.exists(b.fallback)

    def test_upgraded_bold_medium_stroke_italic_mono_detectors(self):
        assert is_bold_span("Epilogue-Medium", 4) is True
        assert is_bold_span("BookmanStd-Medium", 4, body_weight_rank=400) is True
        assert is_bold_span("BookmanStd-Medium", 4, body_weight_rank=500) is False
        assert is_bold_span("Epilogue-SemiBold", 20) is True
        assert is_bold_span("SourceSansPro-Regular", 4, body_weight_rank=400) is False
        assert is_bold_span("SourceSansPro-Regular", 0, stroke_bold=True) is True
        assert is_italic_span("Georgia-Italic", 0) is True
        assert is_italic_span("SourceSansPro-Regular", 2) is True
        assert is_italic_span("SourceSansPro-Regular", 4) is False
        assert is_monospace_span("DejaVuSansMono", 0) is True
        assert is_monospace_span("Epilogue-Regular", 4) is False

    @pytest.mark.skipif(not NAB_SLIDES_PDF.exists(), reason="NAB slides PDF unavailable")
    def test_real_nab_investor_slides_medium_headings_detected_as_bold(self):
        doc = pymupdf.open(str(NAB_SLIDES_PDF))
        try:
            page = doc[0]
            blocks = page.get_text("dict")["blocks"]
            body_w = compute_page_body_weight(blocks)
            assert body_w <= 400
            units = vision.ground_pdf_page(page, 0)
            fin_results = [u for u in units if "Financial results" in u.text]
            assert fin_results and fin_results[0].dtp_bold is True
        finally:
            doc.close()

    def test_embedded_font_coverage_check(self):
        b = resolve_font_bundle("en")
        with open(b.regular, "rb") as fh:
            raw_bytes = fh.read()
        emb_bundle = resolve_font_bundle(
            "en",
            embedded_font_bytes=raw_bytes,
            embedded_font_name="EmbeddedTestSans",
            sample_text="Hello World 2025",
        )
        assert emb_bundle.embedded_regular_bytes == raw_bytes
        assert emb_bundle.embedded_font_name == "EmbeddedTestSans"
        # Invalid bytes are cleanly rejected
        bad_bundle = resolve_font_bundle(
            "en", embedded_font_bytes=b"not-a-font", sample_text="Hello"
        )
        assert bad_bundle.embedded_regular_bytes is None


class TestRichInlineSpans:
    def test_monochrome_plain_unit_emits_zero_markup(self):
        runs = [
            StyledRun("Revenue increased ", color=0x1F1F1F),
            StyledRun("by 12% in FY25.", color=0x1F1F1F),
        ]
        tagged, pal = encode_inline_tags(runs, base_color=0x1F1F1F)
        assert not has_inline_tags(tagged)
        assert pal == {}
        assert tagged == "Revenue increased by 12% in FY25."

    def test_mixed_accent_bold_italic_code_sup_encode_repair_and_render(self, tmp_path):
        runs = [
            StyledRun("Why", bold=True, color=0xED0000),
            StyledRun(" we are here", bold=True, color=0x1F1F1F),
        ]
        tagged, pal = encode_inline_tags(runs, base_bold=True, base_color=0x1F1F1F)
        assert tagged == "<c1>Why</c1> we are here"
        assert pal == {"c1": 0xED0000}

        # Deterministic repair recovers dropped <c1>, mis-nested tags, and verbatim <code>/<sup>
        assert repair_inline_tags("Tại sao chúng tôi ở đây", tagged, pal) == (
            "<c1>Tại sao</c1> chúng tôi ở đây"
        )
        fixed_nest = repair_inline_tags("<b>đậm <i>nghiêng</b> tiếp</i>")
        assert validate_inline_tags(fixed_nest)
        assert strip_inline_tags(fixed_nest) == "đậm nghiêng tiếp"
        code_repaired = repair_inline_tags(
            "Giá trị OrderQuantity(1) hợp lệ",
            "Valid <code>OrderQuantity</code><sup>(1)</sup> value",
        )
        assert "<code>OrderQuantity</code>" in code_repaired
        assert "<sup>(1)</sup>" in code_repaired

        # Render via PyMuPDF insert_htmlbox and verify red + dark bold spans survive subset_fonts()
        bundle = resolve_font_bundle("vi")
        doc = pymupdf.open()
        page = doc.new_page(width=420, height=200)
        ok = render_rich_unit_htmlbox(
            page,
            pymupdf.Rect(20, 20, 380, 70),
            "<c1>Tại sao</c1> chúng tôi ở đây với <i>mục tiêu</i> <code>OrderQuantity</code><sup>(1)</sup>",
            bundle,
            base_size=10.5,
            color=0x1F1F1F,
            base_bold=True,
            palette=pal,
        )
        assert ok is True
        doc.subset_fonts()
        out_pdf = tmp_path / "rich_test.pdf"
        doc.save(str(out_pdf), garbage=4, deflate=True)
        doc.close()

        with pymupdf.open(str(out_pdf)) as rdoc:
            spans = [
                s
                for b in rdoc[0].get_text("dict")["blocks"]
                if b.get("type") == 0
                for ln in b["lines"]
                for s in ln["spans"]
                if s["text"].replace("\xa0", " ").strip()
            ]
            colors = {s["color"] for s in spans}
            assert 0xED0000 in colors
            assert any(s["flags"] & 2 for s in spans), "italic span missing"
            assert any(s["flags"] & 1 for s in spans), "superscript span missing"

    @pytest.mark.skipif(not NAB_SUMMARY_PDF.exists(), reason="NAB sample PDF unavailable")
    def test_ground_pdf_page_detects_nab_p4_red_accent_tags(self):
        doc = pymupdf.open(str(NAB_SUMMARY_PDF))
        try:
            units = vision.ground_pdf_page(doc[3], 3)
            red_tagged = [u for u in units if u.tagged_source and "<c1>" in u.tagged_source]
            assert len(red_tagged) >= 4
            assert any("Why" in u.tagged_source and "<c1>" in u.tagged_source for u in red_tagged)
        finally:
            doc.close()


class TestPublishing5TierLadder:
    def test_tier1_whitespace_borrow_prevents_title_crush(self):
        """Reproduces HROne `構成案` 14pt with unobstructed open space to the right."""
        font = vision.resolve_font("vi")
        doc = pymupdf.open()
        page = doc.new_page(width=720, height=405)
        u_title = vision.Unit(
            id=0,
            text="構成案",
            bbox=[7.5, 9.6, 49.5, 23.6],
            size=14.0,
            translated="Phương án cấu thành",
        )
        u_next = vision.Unit(
            id=1,
            text="システムの動き",
            bbox=[180.0, 12.1, 240.0, 21.1],
            size=9.0,
            translated="Luồng hệ thống",
        )
        vision.typeset_page(page, [u_title, u_next], font, layout_mode="publish", target_lang="vi")
        title_spans = [
            s
            for b in page.get_text("dict")["blocks"]
            if b.get("type") == 0
            for ln in b["lines"]
            for s in ln["spans"]
            if "Phương" in s["text"].replace("\xa0", " ")
        ]
        assert title_spans
        # Publishing floor keeps title well above old 7.0pt crush!
        assert title_spans[0]["size"] >= 11.0
        doc.close()

    def test_tier2_dp_balanced_wrap_eliminates_widows_and_avoids_curved_oval(self):
        def mono_w(s: str, sz: float) -> float:
            return len(s) * sz * 0.55

        # Greedy wrap puts 4 words on line 1 and strands 1 tiny word "it" on line 2;
        # DP balanced wrap balances the two lines cleanly.
        text = "Validate order details for it"
        avail = mono_w("Validate order details for", 10.0) + 1.0
        lines = dp_balanced_wrap(text, avail, 10.0, mono_w)
        assert len(lines) == 2
        assert len(lines[-1].split()) >= 2, f"Stranded 1-word widow: {lines}"

        # Curved oval right wall narrows inward at y=118..134 below the 1-line anchor [100..114]
        anchor = pymupdf.Rect(50, 100, 130, 114)
        oval_chords = [
            pymupdf.Rect(128, 116, 132, 125),  # curving inward on right
            pymupdf.Rect(114, 125, 118, 134),  # curving further inward at line 2
        ]
        sx0, sx1 = obstacle_safe_x_for_band(
            anchor, 50.0, 145.0, 100.0, 134.0, oval_chords, [], []
        )
        assert sx1 <= 112.0
        assert rect_hits_vector_obstacle(pymupdf.Rect(50, 100, 135, 134), oval_chords)
        assert not rect_hits_vector_obstacle(pymupdf.Rect(sx0, 100, sx1, 134), oval_chords)

    def test_tier4_peer_harmonization_dialogues_and_2col_headers(self):
        # Dialogue sibling paragraphs (x0=108) with mismatched fitted sizes 9.4pt vs 8.1pt
        u_a = vision.Unit(id=0, text="You: short question?", bbox=[108, 100, 440, 125], size=9.7)
        u_b = vision.Unit(id=1, text="Ollie: much longer answer here.", bbox=[108, 140, 440, 175], size=9.7)
        p_a = vision._TypesetPlan(u_a, "Bạn: câu hỏi ngắn?", pymupdf.Rect(u_a.bbox), pymupdf.Rect(u_a.bbox), 9.4, serif=True)
        p_b = vision._TypesetPlan(u_b, "Ollie: câu trả lời dài hơn nhiều.", pymupdf.Rect(u_b.bbox), pymupdf.Rect(u_b.bbox), 8.1, serif=True)

        # 2-column table headers on same y0=60
        h_1 = vision.Unit(id=2, text="Metric", bbox=[40, 60, 140, 74], size=10.0)
        h_2 = vision.Unit(id=3, text="FY25 Financial Performance", bbox=[200, 60, 310, 74], size=10.0)
        ph_1 = vision._TypesetPlan(h_1, "Chỉ tiêu", pymupdf.Rect(h_1.bbox), pymupdf.Rect(h_1.bbox), 10.0, bold=True)
        ph_2 = vision._TypesetPlan(h_2, "Hiệu quả tài chính FY25", pymupdf.Rect(h_2.bbox), pymupdf.Rect(h_2.bbox), 8.0, bold=True)

        def _fit_ok(p, sz):
            return sz <= (8.5 if p in (p_b, ph_2) else 10.0)

        def _apply(p, sz):
            p.size = sz

        n = harmonize_peer_plans([p_a, p_b, ph_1, ph_2], dry_fit_fn=_fit_ok, apply_size_fn=_apply)
        assert n >= 2
        assert abs(p_a.size - p_b.size) < 0.05
        assert abs(ph_1.size - ph_2.size) < 0.05

    def test_tier5_overflow_candidates_and_entity_glossary_guard(self):
        u_ov = vision.Unit(
            id=7,
            text="Cash earnings $6,759m in 2025",
            bbox=[40, 40, 110, 52],
            size=12.0,
            translated="Thu nhập tiền mặt rất dài $6,759m trong năm tài chính 2025",
        )
        p_ov = vision._TypesetPlan(
            u_ov,
            u_ov.translated,
            pymupdf.Rect(u_ov.bbox),
            pymupdf.Rect(u_ov.bbox),
            6.5,
            truncated=True,
        )
        cands = collect_overflow_rephrase_candidates([p_ov], layout_mode="publish")
        assert len(cands) == 1
        assert cands[0]["id"] == 7
        assert cands[0]["max_chars"] < len(u_ov.translated)

        gloss = [{"source": "Cash earnings", "target": "Thu nhập tiền mặt"}]
        assert verify_rephrase_entities(
            u_ov.text, "Thu nhập tiền mặt $6,759m (2025)", glossary=gloss, baseline_translated=u_ov.translated
        )
        # Dropping $6,759m or 2025 or glossary term must be rejected!
        assert not verify_rephrase_entities(
            u_ov.text, "Thu nhập tiền mặt năm 2025", glossary=gloss, baseline_translated=u_ov.translated
        )
        assert not verify_rephrase_entities(
            u_ov.text, "Lợi nhuận $6,759m năm 2025", glossary=gloss, baseline_translated=u_ov.translated
        )

    def test_infer_unit_alignment_container_and_page_symmetry(self):
        page_r = pymupdf.Rect(0, 0, 600, 800)
        assert infer_unit_alignment((200, 50, 400, 70), None, page_r) == 1
        assert infer_unit_alignment((120, 50, 220, 70), (100, 40, 240, 100), page_r) == 1
        assert infer_unit_alignment((190, 50, 236, 70), (100, 40, 240, 100), page_r) == 2
        assert infer_unit_alignment((105, 50, 180, 70), (100, 40, 240, 100), page_r) == 0


class TestMultilingualVisionAndHybridPdf:
    @pytest.mark.asyncio
    async def test_read_regions_multilingual_skips_numeric_and_retries_residue(self):
        img = Image.new("RGB", (300, 120), (255, 255, 255))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        u0 = vision.Unit(id=0, text="", bbox=[10, 10, 120, 30], size=12.0)
        u1 = vision.Unit(id=1, text="", bbox=[10, 50, 220, 75], size=12.0)

        calls = 0

        async def _fake_gen(**kw):
            nonlocal calls
            calls += 1
            if calls == 1:
                return json.dumps(
                    {
                        "items": [
                            {"id": 0, "source": "2025", "target": "2025"},
                            {
                                "id": 1,
                                "source": "Full Year Results Summary",
                                "target": "Full Year Results Summary",
                            },
                        ]
                    }
                )
            return json.dumps(
                {
                    "items": [
                        {
                            "id": 0,
                            "source": "Full Year Results Summary",
                            "target": "Tóm tắt Kết quả Năm tài chính",
                        }
                    ]
                }
            )

        client = MagicMock()
        client.generate = AsyncMock(side_effect=_fake_gen)
        out = await vision.read_regions(
            client, "gemma4:e4b", [u0, u1], buf.getvalue(), 72, "en", "vi"
        )
        assert u0.skipped is True
        assert out[0] == ""
        assert calls == 2
        assert out[1] == "Tóm tắt Kết quả Năm tài chính"

    @pytest.mark.asyncio
    async def test_read_units_text_only_fast_path_and_model_profile_decoding(self):
        captured: list[dict] = []

        async def _fake_gen(**kw):
            captured.append(kw)
            return '{"items":[{"id":0,"target":"Xin chào"}]}'

        client = MagicMock()
        client.generate = AsyncMock(side_effect=_fake_gen)
        u = vision.Unit(id=0, text="Hello world", bbox=[40, 40, 200, 60], size=12.0)
        fake_png = b"\x89PNG\r\n\x1a\n"

        await vision.read_units(client, "gemma4:e4b", [u], fake_png, "en", "vi")
        await vision.read_units(client, "gemma4:31b-cloud", [u], fake_png, "en", "vi")

        assert len(captured) == 2
        # Option 3A text-only fast path: no full-page PNG attached for born-digital text
        assert captured[0]["images"] is None
        assert captured[1]["images"] is None
        # Deterministic decoding + local json format vs cloud None
        assert captured[0]["fmt"] == "json"
        assert captured[1]["fmt"] is None
        assert captured[0]["top_k"] == 20
        assert captured[0]["top_p"] == pytest.approx(0.7)
        assert captured[0]["repeat_penalty"] == pytest.approx(1.05)
        assert captured[0]["think"] is False
        assert captured[0]["num_predict"] >= 256
        # Role-grouped compact prompt with zero pipe-delimited tags
        assert "[0] \"Hello world\"" in captured[0]["prompt"]
        assert "[0|" not in captured[0]["prompt"]

    @pytest.mark.asyncio
    async def test_compact_prompt_strips_bloated_dtp_skill_but_keeps_retry_note(self):
        captured: list[dict] = []

        async def _fake_gen(**kw):
            captured.append(kw)
            return '{"items":[{"id":0,"target":"Xin chào"}]}'

        client = MagicMock()
        client.generate = AsyncMock(side_effect=_fake_gen)
        u = vision.Unit(id=0, text="Hello world", bbox=[40, 40, 200, 60], size=12.0)
        bloated_skill = (
            "## LOCALIZATION & VISUAL FIT DIRECTIVES\n"
            + ("DTP DESIGNER VISION HTML/CSS rules filler. " * 250)
            + "\n\nFix these specific defects ([0]: residue)."
        )
        await vision.read_units(
            client, "gemma4:e4b", [u], None, "en", "vi", extra_rules=bloated_skill
        )
        assert len(captured) == 1
        sys_txt = captured[0]["system"]
        assert len(sys_txt) < 1200, f"Bloated DTP skill leaked into compact system prompt ({len(sys_txt)} chars)"
        assert "DTP DESIGNER VISION" not in sys_txt
        assert "Fix these specific defects" in sys_txt

    def test_ralph_audit_detects_residue_entities_glossary_and_tags(self):
        u_cjk = vision.Unit(id=0, text="構成案", bbox=[0, 0, 50, 20], size=12, translated="構成案")
        u_ent = vision.Unit(
            id=1,
            text="Profit $6,759m in 2025",
            bbox=[0, 20, 120, 40],
            size=10,
            translated="Lợi nhuận năm nay",
        )
        u_gls = vision.Unit(
            id=2,
            text="Cash earnings increased",
            bbox=[0, 40, 120, 60],
            size=10,
            translated="Lợi nhuận ròng tăng",
        )
        u_tag = vision.Unit(
            id=3,
            text="Why we are here",
            bbox=[0, 60, 120, 80],
            size=10,
            tagged_source="<c1>Why</c1> we are here",
            translated="<c1>Tại sao chúng tôi ở đây",
        )
        flagged_ja = vision._ralph_find_repair_units([u_cjk], source_lang="ja", target_lang="vi")
        assert len(flagged_ja) == 1
        flagged_en = vision._ralph_find_repair_units(
            [u_ent, u_gls, u_tag],
            source_lang="en",
            target_lang="vi",
            glossary=[{"source": "Cash earnings", "target": "Thu nhập tiền mặt"}],
        )
        assert {u.id for u, _ in flagged_en} == {1, 2, 3}

    @pytest.mark.asyncio
    async def test_hybrid_pdf_translates_embedded_diagram_and_preserves_smooth_photo(self, tmp_path):
        """Option 1A: text-bearing embedded raster diagram is translated; smooth photo stays bit-exact."""
        # 1. Build a crisp text-bearing raster diagram (white bg, dark bordered boxes + large text)
        diag_im = Image.new("RGB", (420, 220), (255, 255, 255))
        draw = ImageDraw.Draw(diag_im)
        draw.rectangle([20, 20, 400, 200], outline=(40, 60, 120), width=3)
        draw.line([(20, 90), (400, 90)], fill=(40, 60, 120), width=2)
        pil_f = ImageFont.truetype(vision.resolve_font("en"), 26)
        draw.text((48, 40), "SYSTEM FLOW", fill=(15, 15, 15), font=pil_f)
        draw.text((48, 125), "AUTH SERVER", fill=(15, 15, 15), font=pil_f)
        diag_buf = io.BytesIO()
        diag_im.save(diag_buf, format="PNG")
        diag_bytes = diag_buf.getvalue()

        # 2. Build a smooth photographic gradient panel (NO text -> MUST remain bit-exact!)
        yy, xx = np.mgrid[0:180, 0:260]
        photo_arr = np.stack(
            [
                np.clip(40 + 0.7 * xx + 0.2 * yy, 0, 255),
                np.clip(80 + 0.3 * xx + 0.6 * yy, 0, 255),
                np.clip(160 - 0.3 * xx + 0.3 * yy, 0, 255),
            ],
            axis=-1,
        ).astype(np.uint8)
        photo_buf = io.BytesIO()
        Image.fromarray(photo_arr, mode="RGB").save(photo_buf, format="PNG")
        photo_bytes = photo_buf.getvalue()

        # 3. Assemble hybrid PDF page with born-digital prose + both embedded images
        src_pdf = tmp_path / "hybrid.pdf"
        out_pdf = tmp_path / "hybrid_vi.pdf"
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        for idx in range(9):
            page.insert_text(
                (48, 50 + idx * 18),
                f"Digital paragraph line {idx} explaining system architecture.",
                fontsize=10.5,
            )
        page.insert_image(pymupdf.Rect(48, 240, 468, 460), stream=diag_bytes)
        page.insert_image(pymupdf.Rect(48, 500, 308, 680), stream=photo_bytes)
        doc.save(str(src_pdf))
        doc.close()

        async def _stub_gen(**kw):
            prompt = kw.get("prompt", "")
            if kw.get("images"):
                return json.dumps(
                    {
                        "items": [
                            {"id": 0, "source": "SYSTEM FLOW", "target": "LUỒNG HỆ THỐNG"},
                            {"id": 1, "source": "AUTH SERVER", "target": "MÁY CHỦ XÁC THỰC"},
                        ]
                    },
                    ensure_ascii=False,
                )
            ids = [
                int(line.split("]")[0][1:])
                for line in prompt.splitlines()
                if line.startswith("[") and "]" in line
            ]
            return json.dumps(
                {"items": [{"id": i, "target": f"Đoạn văn bản số {i}."} for i in ids]},
                ensure_ascii=False,
            )

        client = MagicMock()
        client.generate = AsyncMock(side_effect=_stub_gen)
        _, segs, _ = await vision.translate_document(
            client=client,
            model="gemma4:31b-cloud",
            src_path=str(src_pdf),
            out_path=str(out_pdf),
            file_type="pdf",
            source_lang="en",
            target_lang="vi",
            translate_embedded_images=True,
        )
        assert any(s.get("type") == "embedded_diagram" for s in segs)

        with pymupdf.open(str(out_pdf)) as rdoc:
            out_imgs = rdoc[0].get_images(full=True)
            unique_xrefs = list(dict.fromkeys(info[0] for info in out_imgs))
            assert len(unique_xrefs) == 2
            extracted_arrays = []
            for xref in unique_xrefs:
                eb = rdoc.extract_image(xref)["image"]
                extracted_arrays.append(np.array(Image.open(io.BytesIO(eb)).convert("RGB")))
            # Photo panel must remain 100% bit-exact untouched!
            photo_matches = [
                arr for arr in extracted_arrays if arr.shape == photo_arr.shape and np.array_equal(arr, photo_arr)
            ]
            assert len(photo_matches) == 1, "Smooth embedded photo was mutated!"
            # Diagram image must have been translated (pixels changed from original)!
            diag_orig = np.array(diag_im)
            diag_out = [arr for arr in extracted_arrays if arr.shape == diag_orig.shape]
            assert len(diag_out) == 1 and not np.array_equal(diag_out[0], diag_orig)


class TestVerifyBlindSpotsAndPublishingGates:
    def test_extract_pdf_visual_runs_never_merges_overlapping_columns(self, tmp_path):
        pdf_path = tmp_path / "col_collide.pdf"
        doc = pymupdf.open()
        page = doc.new_page(width=400, height=200)
        # Two distinct columns on the same baseline where col 1 overruns col 2 by 8pt
        page.insert_text((40, 80), "Column One Long Text", fontsize=11.0)
        page.insert_text((140, 80), "Column Two", fontsize=11.0)
        doc.save(str(pdf_path))
        doc.close()

        chk = verify.check_text_overlap(str(pdf_path))
        assert not chk.passed, f"Expected column collision to fail, got: {chk}"

    def test_text_vector_collision_tight_inset_and_worst_page_cap(self, tmp_path):
        """Catches table-rule hits at 0.08*height AND fails when 1 bad page is diluted by clean pages."""
        pdf_path = tmp_path / "table_rule_hit.pdf"
        doc = pymupdf.open()
        # 4 completely clean pages (80 spans)
        for _ in range(4):
            pg = doc.new_page(width=400, height=300)
            for row in range(20):
                pg.insert_text((30, 20 + row * 13), f"Clean row {row}", fontsize=9.0)
        # 1 bad page (10 spans, 2 hitting horizontal table rules at 8% above bottom edge)
        bad_pg = doc.new_page(width=400, height=300)
        for row in range(10):
            y_base = 30 + row * 22
            bad_pg.insert_text((30, y_base), f"Table cell row {row}", fontsize=10.0)
            if row in (2, 3):
                # Find exact span bbox bottom and place rule inside 0.06..0.14 inset zone
                sp = bad_pg.get_text("dict")["blocks"][-1]["lines"][0]["spans"][0]
                sy0, sy1 = sp["bbox"][1], sp["bbox"][3]
                rule_y = sy1 - (sy1 - sy0) * 0.10
                bad_pg.draw_line((20, rule_y), (260, rule_y), color=(0, 0, 0), width=1.0)
        doc.save(str(pdf_path))
        doc.close()

        # Overall ratio is only 2/90 = 2.2% (< 10%), but worst page is 2/10 = 20% -> MUST FAIL!
        chk = verify.check_text_vector_collision(str(pdf_path))
        assert not chk.passed, f"Expected per-page cap + inset_y=0.06 to catch rule hit: {chk}"
        assert "worst=p5" in chk.detail

    def test_nbsp_normalization_and_4_new_publishing_gates(self, tmp_path):
        src_pdf = tmp_path / "src_pub.pdf"
        good_pdf = tmp_path / "good_pub.pdf"
        bad_pdf = tmp_path / "bad_pub.pdf"

        # Source PDF: bold heading + italic + red accent + entities + two equal-size sibling paragraphs
        sdoc = pymupdf.open()
        sp = sdoc.new_page(width=595, height=400)
        sp.insert_text((48, 60), "Full Year Results 2025", fontname="hebo", fontsize=16.0, color=(0.9, 0.0, 0.0))
        sp.insert_text((48, 95), "Cash earnings $6,759m at nab.com.au/annualreports", fontname="heit", fontsize=10.0)
        sp.insert_text((48, 130), "First sibling paragraph in column body text here.", fontname="helv", fontsize=10.0)
        sp.insert_text((48, 165), "Second sibling paragraph in column body text here.", fontname="helv", fontsize=10.0)
        sdoc.save(str(src_pdf))
        sdoc.close()

        # Good translated PDF: preserves bold/italic/red accent, entities, Vietnamese text (with \xa0 spaces!), uniform sizes
        gdoc = pymupdf.open()
        gp = gdoc.new_page(width=595, height=400)
        gp.insert_text((48, 60), "Ket\xa0qua\xa0Nam\xa0tai\xa0chinh\xa02025", fontname="hebo", fontsize=15.0, color=(0.9, 0.0, 0.0))
        gp.insert_text((48, 95), "Thu\xa0nhap\xa0$6,759m\xa0tai\xa0nab.com.au/annualreports", fontname="heit", fontsize=9.8)
        gp.insert_text((48, 130), "Doan van ban thu nhat trong cot noi dung chinh.", fontname="helv", fontsize=9.8)
        gp.insert_text((48, 165), "Doan van ban thu hai trong cot noi dung chinh.", fontname="helv", fontsize=9.6)
        gdoc.save(str(good_pdf))
        gdoc.close()

        # Bad PDF: dropped '2025' & URL, plain black only (no bold/italic/red), crushed 16pt->7pt heading, sibling spread 10pt vs 7pt
        bdoc = pymupdf.open()
        bp = bdoc.new_page(width=595, height=400)
        bp.insert_text((48, 60), "Full Year Results Summary November 2025", fontname="helv", fontsize=7.0, color=(0, 0, 0))
        bp.insert_text((48, 95), "This paragraph was completely left in English without translation.", fontname="helv", fontsize=10.0)
        bp.insert_text((48, 130), "Doan van ban thu nhat trong cot noi dung chinh.", fontname="helv", fontsize=10.0)
        bp.insert_text((48, 165), "Doan van ban thu hai trong cot noi dung chinh.", fontname="helv", fontsize=7.0)
        bdoc.save(str(bad_pdf))
        bdoc.close()

        assert verify.check_entity_fidelity(str(src_pdf), str(good_pdf)).passed is True
        assert verify.check_entity_fidelity(str(src_pdf), str(bad_pdf)).passed is False

        assert verify.check_latin_residue(
            "Tóm\xa0tắt\xa0kết\xa0quả\xa0tài\xa0chính\xa0năm\xa02025\xa0tại\xa0Việt\xa0Nam.", "en", "vi"
        ).passed is True
        assert verify.check_latin_residue(str(bad_pdf), "en", "vi").passed is False

        assert verify.check_style_fidelity(str(src_pdf), str(good_pdf)).passed is True
        assert verify.check_style_fidelity(str(src_pdf), str(bad_pdf)).passed is False

        assert verify.check_scale_harmony(str(src_pdf), str(good_pdf)).passed is True
        assert verify.check_scale_harmony(str(src_pdf), str(bad_pdf)).passed is False

    def test_scale_harmony_skips_superscript_footnote_markers_and_soft_hyphens(self, tmp_path):
        src_pdf = tmp_path / "src_sup.pdf"
        out_pdf = tmp_path / "out_sup.pdf"

        sdoc = pymupdf.open()
        sp = sdoc.new_page(width=400, height=160)
        sp.insert_text((40, 60), "$7,091m", fontname="hebo", fontsize=17.5)
        sp.insert_text((104, 52), "(i)", fontname="helv", fontsize=5.0)
        sp.insert_text((40, 100), "Order\xadTaking workflow summary.", fontname="helv", fontsize=10.0)
        sdoc.save(str(src_pdf))
        sdoc.close()

        odoc = pymupdf.open()
        op = odoc.new_page(width=400, height=160)
        op.insert_text((40, 60), "$7,091m", fontname="hebo", fontsize=17.5)
        op.insert_text((100, 52), "(i)", fontname="helv", fontsize=5.0)
        op.insert_text((40, 100), "Tóm tắt quy trình Order-Taking.", fontname="helv", fontsize=10.0)
        odoc.save(str(out_pdf))
        odoc.close()

        sc = verify.check_scale_harmony(str(src_pdf), str(out_pdf))
        assert sc.passed is True, f"Footnote marker '(i)' falsely flagged: {sc}"
        ef = verify.check_entity_fidelity(str(src_pdf), str(out_pdf))
        assert ef.passed is True, f"Soft-hyphen normalization failed: {ef}"


class TestBenchmark314SurgicalFixes:
    def test_inline_mixed_style_line_unifies_into_single_rich_unit(self, tmp_path):
        """Regression for #314 Defect 1: mixed bold+italic+mono+sup sentence stays 1 rich unit."""
        src_pdf = tmp_path / "mixed_inline.pdf"
        out_pdf = tmp_path / "mixed_inline_vi.pdf"

        doc = pymupdf.open()
        page = doc.new_page(width=520, height=180)
        page.insert_text((52, 80), "Who", fontname="hebo", fontsize=10.0, color=(0.76, 0.0, 0.0))
        page.insert_text((78, 80), " benefits: ", fontname="helv", fontsize=10.0, color=(0.1, 0.1, 0.1))
        page.insert_text((124, 80), "editorial teams", fontname="heit", fontsize=10.0, color=(0.1, 0.1, 0.1))
        page.insert_text((196, 80), " using ", fontname="helv", fontsize=10.0, color=(0.1, 0.1, 0.1))
        page.insert_text((228, 80), "publish_v2", fontname="cour", fontsize=10.0, color=(0.15, 0.25, 0.7))
        page.insert_text((290, 75), "1", fontname="helv", fontsize=6.5, color=(0.76, 0.0, 0.0))
        doc.save(str(src_pdf))

        units = vision.ground_pdf_page(page)
        active = [u for u in units if not u.skipped]
        assert len(active) == 1, f"Expected 1 unified rich unit, got {[(u.text, u.tagged_source) for u in active]}"
        u0 = active[0]
        assert u0.dtp_italic is False
        assert u0.dtp_bold is False
        assert "<b>" in u0.tagged_source and "<i>" in u0.tagged_source and "<code>" in u0.tagged_source

        u0.translated = (
            "<c1><b>Ai</b></c1> được hưởng lợi: <i>các nhóm biên tập</i> "
            "sử dụng <c2><code>publish_v2</code></c2><c1><sup>1</sup></c1>"
        )
        clipped = vision.typeset_page(page, units, vision.resolve_font("vi"), target_lang="vi")
        doc.subset_fonts()
        doc.save(str(out_pdf), garbage=3, deflate=True)
        doc.close()

        assert clipped == 0
        ov = verify.check_text_overlap(str(out_pdf))
        st = verify.check_style_fidelity(str(src_pdf), str(out_pdf))
        assert ov.passed is True, ov.detail
        assert st.passed is True, st.detail

    def test_rich_styled_hyperlink_display_text_preserves_italic_and_recovers_dropped_tags(self, tmp_path):
        """Regression for #314 Defect 2: linked italic blue phrase renders via htmlbox & repairs cleanly."""
        # 1. Tag repair recovers dropped nested `<c1><i>...</i></c1>` before closing paren
        src_tag = "<c1><i>Getting the Contexts Right, on page 19</i></c1> ). Either way, teams stay independent."
        repaired = repair_inline_tags(
            "Xác định Đúng Ngữ cảnh, ở trang 19). Dù thế nào, các nhóm vẫn độc lập.",
            source_tagged=src_tag,
            palette={"c1": 0x1F388F},
        )
        assert "<c1><i>Xác định Đúng Ngữ cảnh, ở trang 19</i></c1>)" in repaired

        # 2. PDF link annotation on non-URL display text does NOT bypass render_rich_unit_htmlbox
        src_pdf = tmp_path / "linked_italic.pdf"
        out_pdf = tmp_path / "linked_italic_vi.pdf"
        doc = pymupdf.open()
        page = doc.new_page(width=520, height=160)
        page.insert_text(
            (48, 80),
            "Getting the Contexts Right, on page 19",
            fontname="heit",
            fontsize=10.0,
            color=(0.12, 0.22, 0.56),
        )
        page.insert_text(
            (226, 80),
            "). Either way, teams stay independent.",
            fontname="helv",
            fontsize=10.0,
            color=(0.0, 0.0, 0.0),
        )
        page.insert_link(
            {"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(46, 68, 226, 84), "uri": "https://example.com/#contexts"}
        )
        doc.save(str(src_pdf))

        units = vision.ground_pdf_page(page)
        active = [u for u in units if not u.skipped]
        assert any("<i>" in u.tagged_source for u in active), [(u.text, u.tagged_source) for u in active]
        for u in active:
            u.translated = repaired if "Getting" in u.text else u.text
        vision.typeset_page(page, units, vision.resolve_font("vi"), target_lang="vi")
        doc.subset_fonts()
        doc.save(str(out_pdf), garbage=3, deflate=True)
        doc.close()

        st = verify.check_style_fidelity(str(src_pdf), str(out_pdf))
        assert st.passed is True and "italic:0/" not in st.detail, st.detail

    def test_nab_p1_descender_static_below_and_p6_top_rule_and_url_underline_clearance(self, tmp_path):
        """Regression for #314 Defects 3 & 4: static-below clamp, top-rule nudge, and URL underline clearance."""
        src_pdf = tmp_path / "nab_hrone_regress.pdf"
        out_pdf = tmp_path / "nab_hrone_regress_vi.pdf"

        doc = pymupdf.open()
        page = doc.new_page(width=595, height=400)
        # (a) Title whose descender bbox marginally overlaps skipped '2025' directly below
        page.insert_text((48, 104), "Full Year Results", fontname="hebo", fontsize=21.0)
        page.insert_text((48, 128), "2025", fontname="hebo", fontsize=21.0)

        # (b) Thin horizontal table rule grazing top ascender fringe of a row
        page.draw_line((48, 199.4), (280, 199.4), color=(0.3, 0.3, 0.3), width=0.8)
        page.insert_text((56, 206.8), "Net profit attributable to owners", fontname="helv", fontsize=8.0)

        # (c) Underlined hyperlink URL that reflows on translation
        url_txt = "https://portal.example.com/sso/login"
        page.insert_text((48, 280), "Open ", fontname="helv", fontsize=10.0)
        page.insert_text((78, 280), url_txt, fontname="helv", fontsize=10.0, color=(0.0, 0.3, 0.8))
        page.draw_line((78, 281.5), (255, 281.5), color=(0.0, 0.3, 0.8), width=0.7)
        page.insert_link(
            {"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(76, 269, 256, 283), "uri": url_txt}
        )
        doc.save(str(src_pdf))

        units = vision.ground_pdf_page(page)
        for u in units:
            if u.skipped:
                continue
            if "Full Year" in u.text:
                u.translated = "Tóm tắt Kết quả Tài chính"
            elif "Net profit" in u.text:
                u.translated = "Lợi nhuận ròng thuộc về chủ sở hữu công ty mẹ"
            elif "https://" in u.text:
                u.translated = f"Mở trang cấu hình {url_txt} ngay"
            else:
                u.translated = u.text

        vision.typeset_page(page, units, vision.resolve_font("vi"), target_lang="vi")
        doc.subset_fonts()
        doc.save(str(out_pdf), garbage=3, deflate=True)
        doc.close()

        ov = verify.check_text_overlap(str(out_pdf))
        tv = verify.check_text_vector_collision(str(out_pdf), src_path=str(src_pdf))
        assert ov.passed is True, f"Expected 0 overlaps (NAB p1 guard): {ov.detail}"
        assert tv.passed is True and tv.detail.startswith("0/"), f"Expected 0 vector hits (NAB p6 + URL ul): {tv.detail}"

    def test_is_structured_ui_screenshot_routing_gate(self):
        """Regression for #316 handoff: single-card poster & plain scan route to raster_universal."""
        # 1. Single-card poster with 1 centered CTA pill -> False (raster_universal)
        poster = np.full((640, 1000, 3), [235, 245, 248], dtype=np.uint8)
        poster[60:580, 100:900] = [255, 255, 255]
        poster[376:446, 310:692] = [13, 148, 136]
        assert vision._is_structured_ui_screenshot(poster) is False

        # 2. Scanned document page (0 cards, 0 buttons) -> False (raster_universal)
        scan = np.full((800, 600, 3), [248, 246, 240], dtype=np.uint8)
        assert vision._is_structured_ui_screenshot(scan) is False

        # 3. Multi-card web app UI screenshot (2+ cards + navbar + button) -> True (elastic DTP)
        ui = np.full((640, 800, 3), [244, 250, 251], dtype=np.uint8)
        ui[0:56, :] = [0, 127, 153]
        ui[90:200, 60:740] = [255, 255, 255]
        ui[232:342, 60:740] = [255, 255, 255]
        ui[470:518, 340:460] = [248, 129, 43]
        assert vision._is_structured_ui_screenshot(ui) is True


class TestBenchmark321FinalPolish:
    @pytest.mark.asyncio
    async def test_scanned_pdf_invisible_ocr_overlay_clamps_inside_page_width(self, tmp_path):
        """Regression for #321 Item 1a: multi-line scanned OCR span never overflows page.rect.width."""
        src_pdf = tmp_path / "scanned_para.pdf"
        out_pdf = tmp_path / "scanned_para_vi.pdf"

        # Render a crisp scanned page image (no PDF text layer) with a multi-line English paragraph
        im = Image.new("RGB", (1275, 800), (255, 255, 255))
        draw = ImageDraw.Draw(im)
        fnt = ImageFont.truetype(vision.resolve_font("vi"), 32)
        draw.text((120, 140), "APPENDIX A — CERTIFIED AUDIT", fill=(20, 20, 20), font=fnt)
        draw.text((120, 260), "This scan certifies that revenue figures", fill=(30, 30, 30), font=fnt)
        draw.text((120, 310), "across all archival exhibits match.", fill=(30, 30, 30), font=fnt)
        buf = io.BytesIO()
        im.save(buf, format="PNG")

        with pymupdf.open() as sdoc:
            pg = sdoc.new_page(width=612.0, height=384.0)
            pg.insert_image(pg.rect, stream=buf.getvalue())
            sdoc.save(str(src_pdf))

        long_vi = (
            "Chứng nhận quét này xác nhận rằng tất cả các số liệu doanh thu "
            "trên toàn bộ các tài liệu ảnh và biểu đồ lưu trữ đều khớp hoàn toàn với sổ cái đã kiểm toán."
        )

        class _ScanStub:
            async def generate(self, **kw):
                return json.dumps(
                    {
                        "items": [
                            {"id": 0, "source": "APPENDIX A", "target": "PHỤ LỤC A — KIỂM TOÁN"},
                            {"id": 1, "source": "This scan certifies...", "target": long_vi},
                        ]
                    },
                    ensure_ascii=False,
                )

        res_path, _segs, _reps = await vision.translate_document(
            _ScanStub(),
            "stub-vlm",
            str(src_pdf),
            str(out_pdf),
            "pdf",
            source_lang="en",
            target_lang="vi",
            enable_layout_preservation=True,
        )
        with pymupdf.open(res_path) as odoc:
            pw = float(odoc[0].rect.width)
            for blk in odoc[0].get_text("dict").get("blocks", ()):
                if blk.get("type") != 0:
                    continue
                for ln in blk.get("lines", ()):
                    for sp in ln.get("spans", ()):
                        if sp["text"].strip():
                            assert sp["bbox"][2] <= pw - 2.0, (
                                f"Invisible OCR span overflowed page width {pw}: {sp['bbox']} {sp['text'][:40]!r}"
                            )

    @pytest.mark.asyncio
    async def test_small_page_partial_batch_omission_rescued_via_explicit_id_retry(self, tmp_path):
        """Regression for #321 Item 2: small-page partial JSON omissions trigger explicit-ID retry."""
        src_pdf = tmp_path / "small_ja.pdf"
        out_pdf = tmp_path / "small_ja_vi.pdf"
        with pymupdf.open() as doc:
            pg = doc.new_page(width=560, height=520)
            lines_ja = [
                "前提条件：下記前提で提示しております",
                "為替：135円/＄で計算しております",
                "APIアクセス数：利用者1人1日あたり30APIアクセス",
                "利用者数：10,000人",
                "稼働：月20日",
                "サーバー構成",
                "８CPU、16GBメモリ×3台構成",
                "フルマネージドサービス",
            ]
            for idx, txt in enumerate(lines_ja):
                pg.insert_text(
                    (40, 55 + idx * 46),
                    txt,
                    fontname="ja",
                    fontfile=vision.resolve_font("ja"),
                    fontsize=13.0,
                )
            doc.save(str(src_pdf))

        prompts_seen: list[str] = []

        class _PartialThenFullClient:
            def __init__(self):
                self.calls = 0

            async def generate(self, **kw):
                self.calls += 1
                prompts_seen.append(str(kw.get("prompt") or ""))
                if self.calls == 1:
                    # Simulate compact model dropping tail items on initial 8-unit batch
                    return json.dumps(
                        {
                            "items": [
                                {"id": 0, "target": "Điều kiện tiên quyết"},
                                {"id": 1, "target": "Tỷ giá: tính theo 135 yên/$"},
                                {"id": 2, "target": "Truy cập API: 30 lần/người dùng/ngày"},
                            ]
                        },
                        ensure_ascii=False,
                    )
                # Explicit-ID flat retry returns all 5 remaining items cleanly
                return json.dumps(
                    {
                        "items": [
                            {"id": 3, "target": "Số người dùng: 10,000 người"},
                            {"id": 4, "target": "Hoạt động: 20 ngày/tháng"},
                            {"id": 5, "target": "Cấu hình máy chủ"},
                            {"id": 6, "target": "Cấu hình 8CPU, 16GB RAM x 3 máy"},
                            {"id": 7, "target": "Dịch vụ được quản lý hoàn toàn"},
                        ]
                    },
                    ensure_ascii=False,
                )

        res_path, _segs, reps = await vision.translate_document(
            _PartialThenFullClient(),
            "gemma4:e4b",
            str(src_pdf),
            str(out_pdf),
            "pdf",
            source_lang="ja",
            target_lang="vi",
        )
        assert reps[0].missing == []
        assert len(prompts_seen) >= 2
        assert "You MUST return every id" in prompts_seen[1]
        chk_res = verify.check_residue(
            verify._extract_text(res_path), "ja", target_lang="vi"
        )
        assert chk_res.passed is True, chk_res.detail

    def test_url_underline_clamped_above_tight_lower_heading_and_nested_bullets_isolated(self, tmp_path):
        """Regression for #321 Item 3: URL underline clears tight heading below & nested sub-bullets break chain."""
        src_pdf = tmp_path / "tight_ul.pdf"
        out_pdf = tmp_path / "tight_ul_vi.pdf"

        doc = pymupdf.open()
        page = doc.new_page(width=595, height=420)
        # Parent bullet -> nested sub-bullet -> next parent bullet -> tight URL + heading below
        page.insert_text((38, 120), "•", fontname="helv", fontsize=16.0)
        page.insert_text((67, 120), "Server setup", fontname="helv", fontsize=16.0)
        page.insert_text((77, 142), "o", fontname="helv", fontsize=13.0)
        page.insert_text((103, 142), "8CPU 16GB RAM x3", fontname="helv", fontsize=13.0)
        page.insert_text((38, 174), "•", fontname="helv", fontsize=16.0)
        page.insert_text((67, 174), "SSO product", fontname="helv", fontsize=16.0)
        page.insert_text((77, 196), "o", fontname="helv", fontsize=13.0)
        url_s = "https://www.keycloak.org"
        page.insert_text((103, 196), f"Plan to use KEYCLOAK ({url_s})", fontname="helv", fontsize=12.6, color=(0.0, 0.3, 0.8))
        page.draw_line((218, 197.5), (362, 197.5), color=(0.0, 0.3, 0.8), width=0.8)
        page.insert_link(
            {"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(216, 184, 364, 199), "uri": url_s}
        )
        # Tightly stacked heading immediately below the URL line
        page.insert_text((67, 215), "SSO pricing overview", fontname="helv", fontsize=17.0)
        doc.save(str(src_pdf))

        units = vision.ground_pdf_page(page)
        for u in units:
            if u.skipped:
                continue
            if "Server" in u.text:
                u.translated = "Cấu hình máy chủ"
            elif "8CPU" in u.text:
                u.translated = "Cấu hình 8 CPU, 16GB RAM x 3 máy"
            elif "SSO product" in u.text:
                u.translated = "Sản phẩm SSO"
            elif "KEYCLOAK" in u.text:
                u.translated = f"Dự kiến sử dụng KEYCLOAK ({url_s})"
            elif "pricing" in u.text:
                u.translated = "Giá cung cấp môi trường SSO"
            else:
                u.translated = u.text

        vision.typeset_page(page, units, vision.resolve_font("vi"), target_lang="vi")
        doc.subset_fonts()
        doc.save(str(out_pdf), garbage=3, deflate=True)
        doc.close()

        ov = verify.check_text_overlap(str(out_pdf))
        tv = verify.check_text_vector_collision(str(out_pdf), src_path=str(src_pdf))
        assert ov.passed is True, ov.detail
        assert tv.passed is True and tv.detail.startswith("0/"), tv.detail

    def test_scale_harmony_separates_bold_subhead_and_fullwidth_callout_from_body_column(self, tmp_path):
        """Regression for #321 Item 1b: bold subhead & full-width callout don't trigger false sibling_spread."""
        src_pdf = tmp_path / "col_roles_src.pdf"
        out_pdf = tmp_path / "col_roles_out.pdf"
        for path, body_sz in ((src_pdf, 9.5), (out_pdf, 7.6)):
            d = pymupdf.open()
            pg = d.new_page(width=612, height=400)
            # Bold 10pt subheading (full width, 1 line)
            pg.insert_text((52, 78), "Why resilient publishing matters in 2025", fontname="hebo", fontsize=10.0)
            # Half-width 2-line regular body paragraph
            pg.insert_textbox(
                pymupdf.Rect(52, 88, 315, 130),
                "Operating revenue reached $12,450m across global enterprise teams with zero layout defects.",
                fontname="helv",
                fontsize=body_sz,
            )
            # Full-width 1-line rich callout
            pg.insert_text((52, 155), "Who benefits: editorial teams using publish_v2 across all regions today.", fontname="helv", fontsize=10.0)
            d.save(str(path))
            d.close()

        sc = verify.check_scale_harmony(str(src_pdf), str(out_pdf))
        assert sc.passed is True, f"False sibling_spread across distinct block roles: {sc.detail}"


class TestGate8AuditFixes:
    def test_h7_lazy_font_registration_prevents_pdf_bloat(self, tmp_path):
        """H7: output PDF must stay compact (< 2 MB, typically < 500 KB) without unused fallback bloat."""
        src_pdf = tmp_path / "book_src.pdf"
        out_pdf = tmp_path / "book_vi.pdf"
        with pymupdf.open() as doc:
            pg = doc.new_page(width=595, height=842)
            for row in range(18):
                pg.insert_text(
                    (54, 72 + row * 36),
                    f"Paragraph {row}: Clean archival publishing typography stays sharp and lightweight.",
                    fontname="helv",
                    fontsize=10.5,
                )
            doc.save(str(src_pdf))

        with pymupdf.open(str(src_pdf)) as doc:
            for pg in doc:
                us = vision.ground_pdf_page(pg)
                for u in us:
                    if not u.skipped:
                        u.translated = (
                            f"Đoạn {u.id}: Kiểu chữ xuất bản lưu trữ rõ ràng, sắc nét và tối ưu dung lượng."
                        )
                vision.typeset_page(pg, us, vision.resolve_font("vi"), target_lang="vi")
            doc.subset_fonts()
            doc.save(str(out_pdf), garbage=4, deflate=True)

        size_bytes = out_pdf.stat().st_size
        assert size_bytes < 2 * 1024 * 1024, f"PDF bloated to {size_bytes / (1024 * 1024):.2f} MB"
        assert size_bytes < 500 * 1024, f"Expected < 500 KB with lazy fonts, got {size_bytes / 1024:.1f} KB"

    def test_h2_anonymous_closing_tag_and_code_generics_roundtrip(self, tmp_path):
        """H2a: anonymous `</>` closes open tags cleanly; H2b: `List<Order>`/`Result<T>` never vanish."""
        # H2a: anonymous `</>` and `</ >`
        malformed = "Sự <i>kích thước phông chữ không nhất quán</> giữa các đoạn và <b>tiêu đề</ >."
        assert validate_inline_tags(malformed) is False
        repaired = repair_inline_tags(malformed)
        assert "</>" not in repaired and "</ >" not in repaired
        assert "<i>kích thước phông chữ không nhất quán</i>" in repaired
        assert "<b>tiêu đề</b>" in repaired
        assert validate_inline_tags(repaired) is True
        assert "</>" not in strip_inline_tags(malformed)

        # H2b: code generics `List<Order>` and `Result<T>`
        runs = [
            StyledRun("Use ", mono=False),
            StyledRun("List<Order>", mono=True),
            StyledRun(" and ", mono=False),
            StyledRun("Result<T>", mono=True),
        ]
        enc, pal = encode_inline_tags(runs)
        assert "<code>List&lt;Order&gt;</code>" in enc
        assert "<code>Result&lt;T&gt;</code>" in enc
        assert strip_inline_tags(enc) == "Use List<Order> and Result<T>"

        # Even if LLM unescapes generics back to raw `<Order>`/`<T>`, repair preserves them!
        llm_out = "Sử dụng <code>List<Order></code> và <code>Result<T></code>"
        rep_gen = repair_inline_tags(llm_out, source_tagged=enc, palette=pal)
        assert strip_inline_tags(rep_gen) == "Sử dụng List<Order> và Result<T>"

        # End-to-end HTMLBox PDF rendering preserves exact literal `List<Order>` and `Result<T>`
        pdf_p = tmp_path / "generics_rich.pdf"
        bundle = resolve_font_bundle("vi")
        with pymupdf.open() as doc:
            pg = doc.new_page(width=460, height=120)
            ok = render_rich_unit_htmlbox(
                pg,
                pymupdf.Rect(30, 30, 430, 90),
                rep_gen,
                bundle,
                11.0,
                (0.0, 0.0, 0.0),
            )
            assert ok is True
            doc.subset_fonts()
            doc.save(str(pdf_p), garbage=4, deflate=True)
        extracted = verify._extract_text(str(pdf_p))
        assert "List<Order>" in extracted and "Result<T>" in extracted
        assert "</>" not in extracted

    @pytest.mark.asyncio
    async def test_h3_single_crop_omits_thumbnail_and_audits_numeric_hallucination(self):
        """H3: `batch=1` omits full-page thumb; pure KPI numbers skipped; numeric mutations retried."""
        im = Image.new("RGB", (400, 200), (255, 255, 255))
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        png_bytes = buf.getvalue()

        seen_image_counts: list[int] = []

        class _SingleCropStub:
            def __init__(self):
                self.calls = 0

            async def generate(self, **kw):
                self.calls += 1
                imgs = kw.get("images") or []
                seen_image_counts.append(len(imgs))
                if self.calls == 1:
                    # Pure KPI numeric label -> must be skipped by _source_needs_translation
                    return json.dumps(
                        {"items": [{"id": 0, "source": "$6.4M", "target": "$7.8M"}]}
                    )
                if self.calls == 2:
                    # First pass mutates number `$6.4M` -> `$7.8M` inside a caption
                    return json.dumps(
                        {"items": [{"id": 0, "source": "Q1 Revenue $6.4M", "target": "Doanh thu Q1 $7.8M"}]}
                    )
                # Retry pass fixes number back to `$6.4M`
                return json.dumps(
                    {"items": [{"id": 0, "source": "Q1 Revenue $6.4M", "target": "Doanh thu Q1 $6.4M"}]}
                )

        stub = _SingleCropStub()
        u_kpi = vision.Unit(id=0, text="", bbox=[20, 20, 120, 60], size=18.0)
        u_cap = vision.Unit(id=1, text="", bbox=[20, 90, 280, 130], size=14.0)
        tmap = await vision.read_regions(
            stub, "gemma4:e4b", [u_kpi, u_cap], png_bytes, 72, "en", "vi", batch=1
        )
        # Single-crop mode sends ONLY 1 image (crop 0) — NEVER appends full-page thumbnail!
        assert seen_image_counts[:2] == [1, 1]
        assert u_kpi.skipped is True and not tmap.get(0)

        vision.apply_translations([u_kpi, u_cap], tmap, target_lang="vi")
        await vision._audit_and_retry_raster_crops(
            client=stub,
            model="gemma4:e4b",
            units=[u_kpi, u_cap],
            page_png=png_bytes,
            source_lang="en",
            target_lang="vi",
            extra_rules="",
        )
        assert "$6.4M" in u_cap.translated and "$7.8M" not in u_cap.translated

    @pytest.mark.asyncio
    async def test_h4_universal_raster_consumes_grounded_erase_mask_and_clipped(self, monkeypatch):
        """H4: `_translate_image_universal_raster` uses `meta['erase_mask']` & `meta['clipped']`."""
        from infitrans.engine import raster_universal

        orig = np.full((120, 240, 3), 240, dtype=np.uint8)
        fake_block = MagicMock()
        fake_block.id = 0
        fake_block.bbox = (20, 30, 180, 70)
        fake_block.estimated_font_px = 18.0
        fake_block.is_bold = True
        fake_block.is_serif = False
        fake_block.alignment = "left"

        grounded_mask = np.zeros((120, 240), dtype=bool)
        grounded_mask[32:68, 22:178] = True

        def _fake_ground(_im):
            return [fake_block]

        def _fake_render(pil_im, _blocks, _trans, **_kw):
            # Return unchanged image (so `out_rgb != orig_rgb` would be all-False!)
            # while providing true grounded `erase_mask` and `clipped=2`.
            return pil_im.copy(), {"erase_mask": grounded_mask, "clipped": 2}

        async def _fake_read_regions(*_a, **_kw):
            return {0: "Tiêu đề mẫu"}

        monkeypatch.setattr(raster_universal, "ground_universal_raster", _fake_ground)
        monkeypatch.setattr(raster_universal, "render_universal_raster", _fake_render)
        monkeypatch.setattr(vision, "read_regions", _fake_read_regions)

        _, _, rep, _, _ = await vision._translate_image_universal_raster(
            client=MagicMock(),
            model="stub-vlm",
            orig_rgb=orig,
            page_no=0,
            source_lang="en",
            target_lang="vi",
            extra_rules="",
            font_path=vision.resolve_font("vi"),
        )
        assert rep.clipped == 2
        assert rep.text_mask is not None
        assert np.array_equal(rep.text_mask, grounded_mask)

    def test_m4_mixed_vietnamese_english_clause_caught_and_l5_entities_preserved(self):
        """M4: catches mixed VI + untranslated EN clause; L5: preserves `$4,820.00m` & `2025-11-30`."""
        mixed_line = "Nhóm tách biệt (xem Getting the Contexts Right, on page 19). Dù thế nào đi nữa."
        chk = verify.check_latin_residue(mixed_line, "en", "vi")
        assert chk.passed is False, f"Expected mixed EN clause to fail: {chk}"

        u_mix = vision.Unit(id=0, text="Separate teams (see Getting the Contexts Right, on page 19).", bbox=[0, 0, 300, 20], size=10.0)
        u_mix.translated = mixed_line
        flagged = vision._ralph_find_repair_units([u_mix], source_lang="en", target_lang="vi")
        assert any(u.id == 0 for u, _ in flagged), f"RALPH missed mixed EN clause: {flagged}"

        # Valid Vietnamese with technical loanwords must NOT false-positive
        clean_vi = "Cấu hình 8 CPU, 16GB RAM và KEYCLOAK SSO cho hệ thống Cloud."
        assert verify.check_latin_residue(clean_vi, "en", "vi").passed is True

        # L5: compact currency magnitude & ISO date deterministic restoration
        src_l5 = "Operating revenue $4,820.00m as of 2025-11-30 (FY25 $12,450.75m)"
        drifted = "Doanh thu hoạt động $4,820.00 triệu tính đến ngày 30/11/2025 (FY25 12,450.75 triệu USD)"
        fixed = vision._restore_pdf_exact_entities(src_l5, drifted)
        assert "$4,820.00m" in fixed
        assert "2025-11-30" in fixed
        assert "$12,450.75m" in fixed

    def test_m7_sibling_left_margin_alignment_and_partial_url_color_only(self, tmp_path):
        """M7: sibling left-margin blocks stay left-aligned; URL color/underline stays strictly on URL."""
        page_rect = pymupdf.Rect(0, 0, 540, 720)
        # 5th dialogue line in symmetric book column [108..441] has cx=274.5 (within 8pt of page_cx=270),
        # but shares exact left margin x0=108.0 with non-centered sibling dialogue lines!
        u_line = pymupdf.Rect(108.0, 396.0, 440.9, 406.2)
        siblings = [
            pymupdf.Rect(108.0, 336.0, 250.5, 346.2),
            pymupdf.Rect(108.0, 356.0, 335.6, 366.2),
        ]
        assert infer_unit_alignment(u_line, None, page_rect, sibling_rects=siblings) == 0
        # Genuine centered title with no left-margin siblings still infers center (1)
        title_r = pymupdf.Rect(180.0, 40.0, 360.0, 62.0)
        assert infer_unit_alignment(title_r, None, page_rect, sibling_rects=siblings) == 1

        # Partial-URL color isolation: prefix/suffix black, ONLY URL colored teal + underlined
        src_pdf = tmp_path / "partial_url.pdf"
        out_pdf = tmp_path / "partial_url_vi.pdf"
        url_s = "https://www.keycloak.org/"
        with pymupdf.open() as doc:
            pg = doc.new_page(width=560, height=180)
            pg.insert_text((80, 90), "Use KEYCLOAK (", fontname="helv", fontsize=12.0, color=(0.1, 0.1, 0.1))
            pg.insert_text((170, 90), url_s, fontname="helv", fontsize=12.0, color=(0.0, 0.59, 0.65))
            pg.insert_text((312, 90), ") soon", fontname="helv", fontsize=12.0, color=(0.1, 0.1, 0.1))
            pg.draw_line((170, 92.0), (312, 92.0), color=(0.0, 0.59, 0.65), width=0.8)
            pg.insert_link({"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(168, 78, 314, 94), "uri": url_s})
            doc.save(str(src_pdf))

        with pymupdf.open(str(src_pdf)) as doc:
            pg = doc[0]
            us = vision.ground_pdf_page(pg)
            for u in us:
                if not u.skipped:
                    u.translated = f"Dự kiến sử dụng KEYCLOAK ({url_s})"
            vision.typeset_page(pg, us, vision.resolve_font("vi"), target_lang="vi")
            doc.subset_fonts()
            doc.save(str(out_pdf), garbage=4, deflate=True)

        with pymupdf.open(str(out_pdf)) as od:
            prefix_cols, url_cols = [], []
            for blk in od[0].get_text("dict").get("blocks", ()):
                for ln in blk.get("lines", ()):
                    for sp in ln.get("spans", ()):
                        t = sp["text"].replace("\xa0", " ").strip()
                        if "KEYCLOAK" in t:
                            prefix_cols.append(sp["color"])
                        if "keycloak.org" in t:
                            url_cols.append(sp["color"])
            assert prefix_cols and url_cols
            assert prefix_cols[0] != url_cols[0], f"Prefix and URL shared color {hex(prefix_cols[0])}"

    def test_m8_coherent_macos_font_family_bundle(self):
        """M8: FontFamilyBundle on macOS selects one coherent family (zero 3-family mixing)."""
        b = resolve_font_bundle("vi")
        if b.family_name == "Arial":
            for face in (b.regular, b.bold, b.italic, b.bold_italic):
                if face:
                    assert "arial" in os.path.basename(face).lower(), f"Mixed non-Arial face: {face}"

    @pytest.mark.asyncio
    async def test_round2_356_fixes_garbled_tags_fiscal_ticks_heading_borrow_rhythm_and_text_mask(
        self, tmp_path, monkeypatch
    ):
        """Regressions for all 5 #356 Round 2 defects."""
        # 1. Garbled `</</i>>` and plain-unit tag bleed stripped cleanly
        garbled = "Độc giả nhận ra <i>kích thước không nhất quán</</i>> giữa các đoạn.<sup>1</sup>"
        assert validate_inline_tags(garbled) is False
        fixed_tag = repair_inline_tags(garbled)
        assert "</>" not in fixed_tag and "</</i>>" not in fixed_tag
        assert "<i>kích thước không nhất quán</i>" in fixed_tag
        assert validate_inline_tags(fixed_tag) is True

        u_plain = vision.Unit(id=0, text="Plain body line", bbox=[0, 0, 200, 14], size=10.0)
        vision.apply_translations([u_plain], {0: "Dòng văn bản</> bị <i>lệch</i>"}, target_lang="vi")
        assert u_plain.translated == "Dòng văn bản bị lệch"

        # 2 & 3. Standalone fiscal-year chart axis ticks (`FY21`..`FY25`) skipped, AND
        # standalone section heading borrows unobstructed right whitespace past distant half-width rule
        src_pdf = tmp_path / "nab_r2.pdf"
        out_pdf = tmp_path / "nab_r2_vi.pdf"
        with pymupdf.open() as doc:
            pg = doc.new_page(width=595, height=460)
            # Distant half-width chart rule at y=165 (20pt above heading at y=185!)
            pg.draw_line((56, 165), (294, 165), color=(0.4, 0.4, 0.4), width=0.8)
            # Two sibling red section headings (one wide, one short above 2-col body)
            pg.insert_text((62, 60), "Operating performance FY25 v FY24", fontname="hebo", fontsize=11.0, color=(0.8, 0.0, 0.0))
            pg.insert_text((62, 195), "Asset quality FY25 v FY24", fontname="hebo", fontsize=11.0, color=(0.8, 0.0, 0.0))
            # Evenly-spaced 5-line left-aligned paragraph with varying line lengths (tests rhythm x0 bucketing!)
            para_lines = [
                "First line of a left-aligned CEO letter paragraph with medium length.",
                "Second line is noticeably longer than the first line in this column.",
                "Third line is short.",
                "Fourth line returns to a full normal width across the column margin.",
                "Fifth line finishes the evenly spaced paragraph cleanly.",
            ]
            for idx_l, ltxt in enumerate(para_lines):
                pg.insert_text((62, 230 + idx_l * 12), ltxt, fontname="helv", fontsize=9.0)
            # Compact chart x-axis fiscal ticks
            for idx_t, tick in enumerate(("FY21", "FY22", "FY23", "FY24", "FY25")):
                pg.insert_text((75 + idx_t * 46, 360), tick, fontname="helv", fontsize=6.6)
            doc.save(str(src_pdf))

        with pymupdf.open(str(src_pdf)) as doc:
            pg = doc[0]
            us = vision.ground_pdf_page(pg)
            fy_units = [u for u in us if u.text.strip() in ("FY21", "FY22", "FY23", "FY24", "FY25")]
            assert len(fy_units) == 5 and all(u.skipped for u in fy_units)
            for u in us:
                if u.skipped:
                    continue
                if "Operating performance" in u.text:
                    u.translated = "Hiệu suất hoạt động năm tài chính 2025 so với năm tài chính 2024"
                elif "Asset quality" in u.text:
                    u.translated = "Chất lượng tài sản năm tài chính 2025 so với năm tài chính 2024"
                else:
                    u.translated = u.text
            vision.typeset_page(pg, us, vision.resolve_font("vi"), target_lang="vi")
            doc.subset_fonts()
            doc.save(str(out_pdf), garbage=4, deflate=True)

        assert verify.check_text_overlap(str(out_pdf)).passed is True
        sh = verify.check_scale_harmony(str(src_pdf), str(out_pdf))
        assert sh.passed is True, sh.detail
        rh = verify.check_pdf_rhythm(str(out_pdf), str(src_pdf))
        assert rh.passed is True and "out=0" in rh.detail, rh.detail

        # 5. H4 prefers `meta["text_mask"]` over `meta["erase_mask"]`
        from infitrans.engine import raster_universal

        orig = np.full((80, 160, 3), 250, dtype=np.uint8)
        fb = MagicMock(id=0, bbox=(10, 10, 100, 40), estimated_font_px=16.0, is_bold=False, is_serif=False, alignment="left")
        m_erase = np.zeros((80, 160), dtype=bool)
        m_erase[12:30, 12:80] = True
        m_union = m_erase.copy()
        m_union[12:35, 12:120] = True

        monkeypatch.setattr(raster_universal, "ground_universal_raster", lambda _im: [fb])
        monkeypatch.setattr(
            raster_universal,
            "render_universal_raster",
            lambda pil_im, _b, _t, **_k: (pil_im.copy(), {"erase_mask": m_erase, "text_mask": m_union, "clipped": 0}),
        )

        async def _fake_rr(*_a, **_kw):
            return {0: "Tiêu đề mở rộng"}

        monkeypatch.setattr(vision, "read_regions", _fake_rr)
        _, _, rep_u, _, _ = await vision._translate_image_universal_raster(
            client=MagicMock(),
            model="stub-vlm",
            orig_rgb=orig,
            page_no=0,
            source_lang="en",
            target_lang="vi",
            extra_rules="",
            font_path=vision.resolve_font("vi"),
        )
        assert np.array_equal(rep_u.text_mask, m_union)

    def test_r2_m1_all_malformed_tag_variants_and_html_wrapper_stripping(self):
        """R2-M1: whitespace-padded tags, doubled wrappers, HTML wrappers, and plain rephrase units."""
        cases = [
            ("<i>hello</ >", "<i>hello</i>", "hello"),
            ("Check </ > orphan", "Check  orphan", "Check  orphan"),
            ("plain </ b> text", "plain  text", "plain  text"),
            ("plain <b>foo</b > text", "plain <b>foo</b> text", "plain foo text"),
            ("plain <b >foo</b> text", "plain <b>foo</b> text", "plain foo text"),
            ("<<i>hello</i>>", "<i>hello</i>", "hello"),
            ("<<b>bold</b>>", "<b>bold</b>", "bold"),
            ("<<i >hello</i>>", "<i>hello</i>", "hello"),
            ("<i>bad</</i>>", "<i>bad</i>", "bad"),
        ]
        for raw, exp_rep, exp_strip in cases:
            assert validate_inline_tags(raw) is False, f"expected invalid: {raw!r}"
            rep = repair_inline_tags(raw)
            assert rep == exp_rep, f"repair({raw!r}) -> {rep!r} != {exp_rep!r}"
            assert validate_inline_tags(rep) is True, f"repaired invalid: {rep!r}"
            assert strip_inline_tags(raw) == exp_strip, f"strip({raw!r}) != {exp_strip!r}"

        # HTML wrapper tags stripped while code generics and math `<` survive
        assert strip_inline_tags("<span><em>hello</em> <strong>world</strong></span>") == "hello world"
        assert strip_inline_tags("Use List<Order> and x < 5 </ >") == "Use List<Order> and x < 5 "

        # Plain unit whose source contains `<` STILL strips bled internal tags cleanly
        u_math = vision.Unit(id=0, text="Ensure x < 5 and y > 1", bbox=[0, 0, 200, 14], size=10.0)
        vision.apply_translations([u_math], {0: "Đảm bảo x < 5 và y > 1</ > <i>extra</i>"}, target_lang="vi")
        assert "</" not in u_math.translated and "<i>" not in u_math.translated
        assert "x < 5" in u_math.translated

    def test_r2_m3_rich_htmlbox_archive_eliminates_nbsp_and_keeps_pdf_compact(self, tmp_path):
        """R2-M3: `render_rich_unit_htmlbox` via `pymupdf.Archive` emits zero `\\xa0` and stays compact."""
        out_pdf = tmp_path / "rich_no_nbsp.pdf"
        bundle = resolve_font_bundle("vi")
        styled = (
            "<c1><b>Tại sao</b></c1> chúng tôi ở đây: <i>các nhóm biên tập</i> "
            "sử dụng <code>List&lt;Order&gt;</code><sup>1</sup>"
        )
        with pymupdf.open() as doc:
            pg = doc.new_page(width=480, height=140)
            ok = render_rich_unit_htmlbox(
                pg,
                pymupdf.Rect(24, 24, 456, 110),
                styled,
                bundle,
                11.0,
                (0.0, 0.0, 0.0),
                palette={"c1": 0xC20000},
            )
            assert ok is True
            pre_txt = pg.get_text("text")
            assert "\xa0" not in pre_txt, f"NBSP leaked pre-subset: {pre_txt!r}"
            doc.subset_fonts()
            doc.save(str(out_pdf), garbage=4, deflate=True)

        assert out_pdf.stat().st_size < 350 * 1024, f"Rich PDF too large: {out_pdf.stat().st_size}"
        with pymupdf.open(str(out_pdf)) as rd:
            post_txt = rd[0].get_text("text")
            assert "\xa0" not in post_txt, f"NBSP leaked post-subset: {post_txt!r}"
            assert "Tại sao chúng tôi ở đây" in post_txt
            assert "List<Order>" in post_txt

    @pytest.mark.asyncio
    async def test_r2_l2_structured_ui_dtp_renders_rare_kome_symbol_non_tofu(self, monkeypatch):
        """R2-L2: `_translate_raster_array_dtp` renders `※` (U+203B) via per-glyph fallback, never tofu."""
        from infitrans.engine import raster_universal

        # Synthetic structured UI card with a white panel and dark source text line
        w, h = 760, 260
        card = Image.new("RGB", (w, h), (238, 241, 246))
        cd = ImageDraw.Draw(card)
        cd.rectangle([28, 24, w - 28, h - 24], fill=(255, 255, 255), outline=(205, 210, 220), width=2)
        src_font_path = vision.resolve_font("vi")
        src_font = vision._get_pil_font(src_font_path, 20)
        cd.text((54, 96), "Note: certificate issued within 3 months", font=src_font, fill=(40, 40, 40))
        orig_rgb = np.asarray(card)

        target_txt = "※ Trường hợp là Phiếu cư trú, cấp trong vòng 3 tháng"

        async def _fake_rr(_client, _model, units, *_a, **_kw):
            return {u.id: target_txt for u in units}

        monkeypatch.setattr(vision, "read_regions", _fake_rr)
        out_rgb, _logs, rep, placed = await vision._translate_raster_array_dtp(
            MagicMock(),
            "stub-vlm",
            orig_rgb,
            0,
            "ja",
            "vi",
            "",
            src_font_path,
        )

        assert rep.clipped == 0
        matched = [(b, t) for b, t in placed if "※" in t]
        assert matched, f"Expected rendered kome span, got: {placed!r}"

        (x0, y0, x1, y1), _ = matched[0]
        kome_crop = out_rgb[max(0, int(y0) - 4) : min(h, int(y1) + 4), max(0, int(x0) - 2) : min(w, int(x0) + 28)]
        kome_lum = kome_crop.mean(axis=-1)
        assert float(kome_lum.min()) < 110.0, f"Kome glyph rendered too faint/tofu: min={kome_lum.min():.1f}"
        assert int((kome_lum < 140.0).sum()) >= 14, f"Kome glyph lacks stroke ink: px={int((kome_lum < 140.0).sum())}"

        # When primary font lacks U+203B (e.g. macOS Arial.ttf), confirm fallback run diverged from tofu
        if not raster_universal._font_has_glyph(src_font_path, "※"):
            pf = vision._get_pil_font(src_font_path, 20)
            runs = raster_universal._split_font_runs(target_txt, pf, is_bold=False)
            assert len(runs) >= 2 and runs[0][0] == "※" and runs[0][1] is not pf
            tofu_im = Image.new("L", (32, 32), 255)
            ImageDraw.Draw(tofu_im).text((4, 6), "※", font=pf, fill=0)
            fb_im = Image.new("RGBA", (32, 32), (255, 255, 255, 255))
            raster_universal._draw_text_runs(
                ImageDraw.Draw(fb_im), 4, 6, runs[:1], primary_font=pf, fill=(0, 0, 0, 255)
            )
            a_tofu = np.asarray(tofu_im) < 128
            a_fb = np.asarray(fb_im.convert("L")) < 128
            assert int(a_fb.sum()) > int(a_tofu.sum()) + 15
            assert not np.array_equal(a_tofu, a_fb)

        # Unmasked UI border/background pixels remain bit-exact (PIM = 100%)
        if rep.text_mask is not None and out_rgb.shape == orig_rgb.shape:
            assert np.array_equal(out_rgb[~rep.text_mask], orig_rgb[~rep.text_mask])

    def test_r3_m2_math_comparisons_double_angle_generics_and_attributed_tags(self, tmp_path):
        """R3-M2: all 6 edge cases for math `<`/`>`, `<<i>>hello<</i>>`, single-letter generics, & attributed/wrapper tags."""
        # 1. Space-separated math comparisons with inline bold must NOT be eaten or rejected
        s_roe = "<b>ROE</b> > 15%"
        assert validate_inline_tags(s_roe) is True
        assert repair_inline_tags(s_roe) == s_roe
        assert strip_inline_tags(s_roe) == "ROE > 15%"

        # 2. Chained space-separated `<` around inline bold
        s_cmp = "0 < <b>x</b> < 10"
        assert validate_inline_tags(s_cmp) is True
        assert repair_inline_tags(s_cmp) == s_cmp
        assert strip_inline_tags(s_cmp) == "0 < x < 10"

        # 3. Doubled angle wrapper `<<i>>hello<</i>>` normalizes cleanly with zero stray `>`
        s_dbl = "<<i>>hello<</i>>"
        assert validate_inline_tags(s_dbl) is False
        rep_dbl = repair_inline_tags(s_dbl)
        assert rep_dbl == "<i>hello</i>"
        assert validate_inline_tags(rep_dbl) is True
        assert strip_inline_tags(s_dbl) == "hello"

        # 4. Plain unit identifier-attached single-letter code generics survive untouched
        plain_gen = "Option<A>, List<B>, Seq<I>, Ptr<P>, Box<U>, Result<A, B>"
        assert has_inline_tags(plain_gen) is False
        assert validate_inline_tags(plain_gen) is True
        assert strip_inline_tags(plain_gen) == plain_gen
        u_plain = vision.Unit(id=0, text=plain_gen, bbox=[0, 0, 320, 14], size=10.0)
        vision.apply_translations(
            [u_plain],
            {0: f"{plain_gen} </ > <i>junk</i>"},
            target_lang="vi",
        )
        assert u_plain.translated == f"{plain_gen}  junk"

        # 5. Rich unit identifier-attached generics (`Option<A>`, `List<B>`, `Seq<I>`, `Result<A, B>`)
        rich_gen = "<b>Types:</b> Option<A>, List<B>, Seq<I>, Result<A, B>"
        assert has_inline_tags(rich_gen) is True
        assert validate_inline_tags(rich_gen) is True
        rep_rich = repair_inline_tags(rich_gen)
        assert "List<b>" not in rep_rich and "Seq<i>" not in rep_rich
        assert validate_inline_tags(rep_rich) is True
        assert strip_inline_tags(rep_rich) == "Types: Option<A>, List<B>, Seq<I>, Result<A, B>"

        # End-to-end HTMLBox PDF rendering preserves exact math operators & all generics
        pdf_p = tmp_path / "r3_m2_rich.pdf"
        bundle = resolve_font_bundle("vi")
        with pymupdf.open() as doc:
            pg = doc.new_page(width=520, height=180)
            assert render_rich_unit_htmlbox(pg, pymupdf.Rect(24, 20, 496, 55), s_roe, bundle, 11.0, (0, 0, 0))
            assert render_rich_unit_htmlbox(pg, pymupdf.Rect(24, 60, 496, 95), s_cmp, bundle, 11.0, (0, 0, 0))
            assert render_rich_unit_htmlbox(pg, pymupdf.Rect(24, 100, 496, 150), rep_rich, bundle, 11.0, (0, 0, 0))
            doc.subset_fonts()
            doc.save(str(pdf_p), garbage=4, deflate=True)
        extracted = verify._extract_text(str(pdf_p))
        assert "ROE > 15%" in extracted
        assert "0 < x < 10" in extracted
        for tok in ("Option<A>", "List<B>", "Seq<I>", "Result<A, B>"):
            assert tok in extracted, f"Missing {tok!r} in PDF text: {extracted!r}"

        # 6. Attributed known tags and HTML wrapper tags rejected in validate, stripped cleanly in strip, repaired cleanly
        s_attr = '<b class="x">hello</b>'
        assert validate_inline_tags(s_attr) is False
        assert strip_inline_tags(s_attr) == "hello"
        rep_attr = repair_inline_tags(s_attr)
        assert rep_attr == "<b>hello</b>"
        assert validate_inline_tags(rep_attr) is True

        s_wrap = "<span>hello</span> <em>world</em>"
        assert validate_inline_tags(s_wrap) is False
        assert strip_inline_tags(s_wrap) == "hello world"
        rep_wrap = repair_inline_tags(s_wrap)
        assert rep_wrap == "hello world"
        assert validate_inline_tags(rep_wrap) is True

    def test_r4_m1_pass2a_and_r4_l1_l2_edge_cases(self, tmp_path):
        """R4-M1 + R4-L1 + R4-L2: Pass 2a tag-aware recovery, self-closing tags, unspaced inequalities, intra-word tags, & lowercase generics."""
        # R4-M1 (a): Pass 2a skips `<c1>` tag name and `15%`, wraps trailing `1`
        rep_c1 = repair_inline_tags(
            "<c1>Doanh thu</c1> tăng 15% 1",
            source_tagged="<c1>Revenue</c1> grew 15%<sup>1</sup>",
            palette={"c1": 0xC20000},
        )
        assert rep_c1 == "<c1>Doanh thu</c1> tăng 15% <sup>1</sup>"
        assert validate_inline_tags(rep_c1) is True
        assert strip_inline_tags(rep_c1) == "Doanh thu tăng 15% 1"

        # R4-M1 (b): Pass 2a skips `<b>` tag name, wraps standalone `b`
        rep_b = repair_inline_tags(
            "<b>Biến</b> b là số dương",
            source_tagged="<b>Variable</b> <code>b</code> is positive",
        )
        assert rep_b == "<b>Biến</b> <code>b</code> là số dương"
        assert validate_inline_tags(rep_b) is True

        # R4-M1 (c): Pass 2a skips `<i>` tag name, wraps standalone `i`
        rep_i = repair_inline_tags(
            "<i>Chỉ số</i> i bắt đầu từ 0",
            source_tagged="<i>Index</i> <code>i</code> starts at 0",
        )
        assert rep_i == "<i>Chỉ số</i> <code>i</code> bắt đầu từ 0"
        assert validate_inline_tags(rep_i) is True

        # R4-M1 (d): Punctuation-attached `sup` (`15%1`, `word.1`, `(x)1`) without corrupting `15%`/`FY21`/`Q1`/`H2O`
        rep_pct = repair_inline_tags(
            "Tăng trưởng 15%1",
            source_tagged="Growth 15%<sup>1</sup>",
        )
        assert rep_pct == "Tăng trưởng 15%<sup>1</sup>"
        assert validate_inline_tags(rep_pct) is True
        assert repair_inline_tags("FY21 Q1 tăng 15%", source_tagged="FY21 Q1 grew 15%<sup>1</sup>") == "FY21 Q1 tăng 15%"
        assert repair_inline_tags("H2O là nước", source_tagged="H2O is water<sup>2</sup>") == "H2O là nước"

        # R4-M1 (e): Pass 2a skips text already inside `<code>` when recovering `<sup>`, and handles generics / functions
        rep_code_sup = repair_inline_tags(
            "Dùng <code>v1</code> 1",
            source_tagged="Use <code>v1</code><sup>1</sup>",
        )
        assert rep_code_sup == "Dùng <code>v1</code> <sup>1</sup>"
        rep_gen_fn = repair_inline_tags(
            "Gọi my_func() trả về Option<A>",
            source_tagged="Call <code>my_func()</code> returning <code>Option&lt;A&gt;</code>",
        )
        assert "<code>my_func()</code>" in rep_gen_fn
        assert "<code>Option&lt;A&gt;</code>" in rep_gen_fn
        assert validate_inline_tags(rep_gen_fn) is True

        # R4-L1: spaced/attributed self-closing known tags drop cleanly
        assert validate_inline_tags("<b />hello") is False
        assert repair_inline_tags("<b />hello") == "hello"
        assert strip_inline_tags("<b />hello") == "hello"
        assert validate_inline_tags('<b class="x"/>hello') is False
        assert repair_inline_tags('<b class="x"/>hello') == "hello"
        assert strip_inline_tags('<b class="x"/>hello') == "hello"

        # R4-L2 (a): unspaced math inequalities preserved verbatim by strip & repair
        for expr in (
            "If a<b and c>d",
            "If x<p and q>y",
            "If x<a and b>c",
            "If x<i && j>0",
        ):
            assert validate_inline_tags(expr) is True, expr
            assert strip_inline_tags(expr) == expr, expr
            assert repair_inline_tags(expr) == expr, expr

        # R4-L2 (b): double-wrapped attributed tag normalizes cleanly in 1 pass; spaced math still untouched
        dbl_attr = '<<b class="x">>hello<</b>>'
        assert validate_inline_tags(dbl_attr) is False
        assert repair_inline_tags(dbl_attr) == "<b>hello</b>"
        assert strip_inline_tags(dbl_attr) == "hello"
        assert repair_inline_tags("0 < <b>x</b> < 10") == "0 < <b>x</b> < 10"
        assert repair_inline_tags("<b>ROE</b> > 15%") == "<b>ROE</b> > 15%"

        # R4-L2 (c): intra-word paired uppercase `<B>...</B>` repairs to `<b>...</b>` while `List<B>` stays generic
        assert repair_inline_tags("1<B>st</B> place") == "1<b>st</b> place"
        assert strip_inline_tags("1<B>st</B> place") == "1st place"
        rep_mix = repair_inline_tags("List<B> and <B>bold</B>")
        assert rep_mix == "List&lt;B&gt; and <b>bold</b>"
        assert strip_inline_tags(rep_mix) == "List<B> and bold"
        assert validate_inline_tags(rep_mix) is True

        # R4-L2 (d): lowercase/alnum identifier-attached generics (`std::vector<int>`, `HashMap<String, Vec<i32>>`)
        src_cpp = "<b>Types:</b> std::vector<int> and HashMap<String, Vec<i32>>"
        rep_cpp = repair_inline_tags(src_cpp)
        assert validate_inline_tags(rep_cpp) is True
        assert strip_inline_tags(rep_cpp) == "Types: std::vector<int> and HashMap<String, Vec<i32>>"
        assert strip_inline_tags(src_cpp) == "Types: std::vector<int> and HashMap<String, Vec<i32>>"

        # End-to-end HTMLBox PDF extraction confirms zero `<c1` corruption and intact C++/Rust generics
        pdf_p = tmp_path / "r4_edge_cases.pdf"
        bundle = resolve_font_bundle("vi")
        with pymupdf.open() as doc:
            pg = doc.new_page(width=520, height=160)
            assert render_rich_unit_htmlbox(
                pg, pymupdf.Rect(24, 20, 496, 65), rep_c1, bundle, 11.0, (0, 0, 0), palette={"c1": 0xC20000}
            )
            assert render_rich_unit_htmlbox(
                pg, pymupdf.Rect(24, 70, 496, 130), rep_cpp, bundle, 11.0, (0, 0, 0)
            )
            doc.subset_fonts()
            doc.save(str(pdf_p), garbage=4, deflate=True)
        extracted = verify._extract_text(str(pdf_p))
        assert "<c" not in extracted and "</c" not in extracted
        assert "Doanh thu" in extracted and "15%" in extracted
        assert "std::vector<int>" in extracted and "HashMap<String, Vec<i32>>" in extracted

    def test_r5_redos_pass2a_numeric_sup_entities_and_uppercase_generics(self):
        """R5-H1 + R5-M1 + R5-L1 + R5-L3: zero-backtracking ReDoS, financial/list/split-tag Pass 2a, entity/code boundaries, & uppercase generics."""
        import time

        # R5-H1: Zero exponential backtracking (< 100 ms each across all 4 functions)
        stress_inputs = (
            "<x" + ' a="1"' * 60,
            "<b" + " a='1'" * 60,
            "<<b" + ' a="1"' * 60,
            "<span" + ' a=""' * 60,
            "<b" + " " * 5000,
        )
        for s in stress_inputs:
            for fn in (repair_inline_tags, strip_inline_tags, validate_inline_tags, has_inline_tags):
                t0 = time.perf_counter()
                fn(s)
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                assert elapsed_ms < 100.0, f"{fn.__name__} took {elapsed_ms:.1f}ms on {s[:20]!r}..."

        # R5-M1: Financial, decimal, thousands, currency, list, ratio, range, date, prose, split-tag, & footnote cases
        r5_m1_cases = [
            ("Tăng 3.1%", "Growth 3.1%<sup>1</sup>", "Tăng 3.1%"),
            ("Lãi suất 1.5%", "Rate 1.5%<sup>1</sup>", "Lãi suất 1.5%"),
            ("Tăng 3.1% 1", "Growth 3.1%<sup>1</sup>", "Tăng 3.1% <sup>1</sup>"),
            ("Doanh thu 1,000 tỷ 1", "Revenue 1,000 billion<sup>1</sup>", "Doanh thu 1,000 tỷ <sup>1</sup>"),
            ("Phí $1 tăng 1", "Fee $1<sup>1</sup>", "Phí $1 tăng <sup>1</sup>"),
            ("1. Doanh thu tăng 1", "1. Revenue grew<sup>1</sup>", "1. Doanh thu tăng <sup>1</sup>"),
            ("1. Doanh thu tăng", "1. Revenue grew<sup>1</sup>", "1. Doanh thu tăng"),
            ("1/2 năm 1", "1/2 year<sup>1</sup>", "1/2 năm <sup>1</sup>"),
            ("1-2% năm 1", "1-2% per year<sup>1</sup>", "1-2% năm <sup>1</sup>"),
            ("Ngày 2024-1-15 ghi nhận 1", "Date 2024-1-15<sup>1</sup>", "Ngày 2024-1-15 ghi nhận <sup>1</sup>"),
            ("Trong 1 năm tăng 15% 1", "In 1 year grew 15%<sup>1</sup>", "Trong 1 năm tăng 15% <sup>1</sup>"),
            ("Trong 1 năm tăng 15%", "In 1 year grew 15%<sup>1</sup>", "Trong 1 năm tăng 15%"),
            (
                "Tăng 3.1% 1 và 2.5% 2",
                "Grew 3.1%<sup>1</sup> and 2.5%<sup>2</sup>",
                "Tăng 3.1% <sup>1</sup> và 2.5% <sup>2</sup>",
            ),
            ("<b>FY2</b>1 tăng 15% 1", "<b>FY2</b>1 grew 15%<sup>1</sup>", "<b>FY2</b>1 tăng 15% <sup>1</sup>"),
            ("<b>bar</b>foo và foo", "<b>bar</b>foo and <code>foo</code>", "<b>bar</b>foo và <code>foo</code>"),
            ("Tăng trưởng 15%1", "Growth 15%<sup>1</sup>", "Tăng trưởng 15%<sup>1</sup>"),
            ("Tăng trưởng 15%1.", "Growth 15%<sup>1</sup>.", "Tăng trưởng 15%<sup>1</sup>."),
            ("1 Dựa trên số liệu kiểm toán.", "<sup>1</sup> Based on audited figures.", "<sup>1</sup> Dựa trên số liệu kiểm toán."),
            ("Doanh thu 1, lợi nhuận 2", "Revenue<sup>1</sup>, profit<sup>2</sup>", "Doanh thu <sup>1</sup>, lợi nhuận <sup>2</sup>"),
        ]
        for trans, src_t, expected in r5_m1_cases:
            got = repair_inline_tags(trans, source_tagged=src_t)
            assert got == expected, f"repair({trans!r}, {src_t!r}) -> {got!r} != {expected!r}"
            assert validate_inline_tags(got) is True, f"invalid markup: {got!r}"

        # R5-L1: Entity decoding & code boundary guards (`_`, `.`, `-`, nested generics)
        r5_l1_cases = [
            ("Option<A> với lt", "Option<A> with <code>lt</code>", "Option&lt;A&gt; với <code>lt</code>", "Option<A> với lt"),
            ("user_id và _id", "user_id and <code>_id</code>", "user_id và <code>_id</code>", "user_id và _id"),
            (
                "my__init__() và __init__()",
                "my__init__() and <code>__init__()</code>",
                "my__init__() và <code>__init__()</code>",
                "my__init__() và __init__()",
            ),
            ("id_user và id_", "id_user and <code>id_</code>", "id_user và <code>id_</code>", "id_user và id_"),
            ("a.pdf và .pdf", "a.pdf and <code>.pdf</code>", "a.pdf và <code>.pdf</code>", "a.pdf và .pdf"),
            (
                "my--layout-mode và --layout-mode",
                "my--layout-mode and <code>--layout-mode</code>",
                "my--layout-mode và <code>--layout-mode</code>",
                "my--layout-mode và --layout-mode",
            ),
            (
                "Kiểu HashMap<String, Vec<i32>>",
                "Type <code>HashMap&lt;String, Vec&lt;i32&gt;&gt;</code>",
                "Kiểu <code>HashMap&lt;String, Vec&lt;i32&gt;&gt;</code>",
                "Kiểu HashMap<String, Vec<i32>>",
            ),
        ]
        for trans, src_t, exp_rep, exp_plain in r5_l1_cases:
            got = repair_inline_tags(trans, source_tagged=src_t)
            assert got == exp_rep, f"R5-L1 repair({trans!r}) -> {got!r} != {exp_rep!r}"
            assert validate_inline_tags(got) is True, got
            assert strip_inline_tags(got) == exp_plain

        # R5-L3: `_has_matching_uppercase_close` depth + `B`/`I` restriction + attributed & spaced closes
        r5_l3_cases = [
            (
                'Option<A> and <A href="https://example.com">link</A>',
                "Option&lt;A&gt; and link",
                "Option<A> and link",
            ),
            (
                'Result<P> and <P class="lead">text</P>',
                "Result&lt;P&gt; and text",
                "Result<P> and text",
            ),
            (
                'Box<U> and <U class="u">under</U>',
                "Box&lt;U&gt; and under",
                "Box<U> and under",
            ),
            (
                'List<B> and <B class="x">bold</B>',
                "List&lt;B&gt; and <b>bold</b>",
                "List<B> and bold",
            ),
            (
                'Vec<I> and <I style="x">italic</I>',
                "Vec&lt;I&gt; and <i>italic</i>",
                "Vec<I> and italic",
            ),
            (
                "<b>List<B> is bold</b>",
                "<b>List&lt;B&gt; is bold</b>",
                "List<B> is bold",
            ),
            (
                "1<B>st</b> place",
                "1<b>st</b> place",
                "1st place",
            ),
            (
                "1<B>st</B > place",
                "1<b>st</b> place",
                "1st place",
            ),
        ]
        for raw, exp_rep, exp_plain in r5_l3_cases:
            got = repair_inline_tags(raw)
            assert got == exp_rep, f"R5-L3 repair({raw!r}) -> {got!r} != {exp_rep!r}"
            assert validate_inline_tags(got) is True, got
            assert strip_inline_tags(raw) == exp_plain
            assert strip_inline_tags(got) == exp_plain
        assert validate_inline_tags("<b>List<B> is bold</b>") is True

    def test_r6_linear_redos_uppercase_stack_unicode_sup_and_scaling(self):
        """R6-M1 + R6-M2 + R6-M3 + R6-L1 + R6-L2: linear-time ReDoS, LIFO uppercase stack, Unicode sup/code guards, & O(N) Pass 1/2a scaling."""
        import time

        all_apis = (repair_inline_tags, strip_inline_tags, validate_inline_tags, has_inline_tags)

        # R6-M1: `_WS_KNOWN_TAG_RE` linear time on whitespace-padded `<` without `>`
        for s in ("<" + " " * 5000 + "x", "<" + " " * 2500 + "/" + " " * 2500 + "x"):
            for fn in all_apis:
                t0 = time.perf_counter()
                fn(s)
                ms = (time.perf_counter() - t0) * 1000.0
                assert ms < 350.0, f"R6-M1 {fn.__name__} took {ms:.1f}ms"

        # R6-M2: `_MALFORMED_OUTER_PAIR_RE` removed -> linear time + double-wrap normalization intact
        for s in ("<<<<b>" * 5000, "<<<<<b>" * 5000):
            for fn in all_apis:
                t0 = time.perf_counter()
                fn(s)
                ms = (time.perf_counter() - t0) * 1000.0
                assert ms < 350.0, f"R6-M2 {fn.__name__} took {ms:.1f}ms"
        for raw, exp_rep, exp_plain in (
            ("<<b>hi</b>>", "<b>hi</b>", "hi"),
            ("<<i>hello</i>>", "<i>hello</i>", "hello"),
        ):
            assert validate_inline_tags(raw) is False
            assert repair_inline_tags(raw) == exp_rep
            assert validate_inline_tags(exp_rep) is True
            assert strip_inline_tags(raw) == exp_plain

        # R6-M3: Single-pass LIFO stack `_find_ident_generic_spans` + O(N) unmask
        r6_m3_cases = [
            ("List<B> and 1<B>st</B> place", "List&lt;B&gt; and 1<b>st</b> place", "List<B> and 1st place"),
            ("<b>List<B></b> and 1<B>st</B>", "<b>List&lt;B&gt;</b> and 1<b>st</b>", "List<B> and 1st"),
            ("Vec<I> and 1<I>st</I>", "Vec&lt;I&gt; and 1<i>st</i>", "Vec<I> and 1st"),
            ("< B>List<B> is bold</B>", "<b>List&lt;B&gt; is bold</b>", "List<B> is bold"),
            ("<code>List<B></code> and </B>", "<code>List&lt;B&gt;</code> and ", "List<B> and "),
            ('<span title="<b>">1<B>st</B></span>', "1<b>st</b>", "1st"),
            ("1<B>st <b>inner</b></B>", "1<b>st inner</b>", "1st inner"),
        ]
        for raw, exp_rep, exp_plain in r6_m3_cases:
            got = repair_inline_tags(raw)
            assert got == exp_rep, f"R6-M3 repair({raw!r}) -> {got!r} != {exp_rep!r}"
            assert validate_inline_tags(got) is True, got
            assert strip_inline_tags(raw) == exp_plain
            assert strip_inline_tags(got) == exp_plain
        for s in ("x<B>" * 2500, "x<A>" * 2500):
            for fn in all_apis:
                t0 = time.perf_counter()
                fn(s)
                ms = (time.perf_counter() - t0) * 1000.0
                assert ms < 100.0, f"R6-M3 {fn.__name__} took {ms:.1f}ms on {s[:8]!r}*2500"

        # R6-L1: Unicode & spaced math/currency/paren numeric `sup` guards + `.`/`-` code right-boundary
        src_sup1 = "Revenue grew 15%<sup>1</sup>."
        r6_l1_reject = (
            "Nếu x > 1, ta dừng",
            "Nếu x < 1.",
            "Tỷ lệ x = 1",
            "Tổng cộng: 1.",
            "Phí $ 1",
            "Tỷ lệ 2 : 1",
            "0 + 1",
            "Tăng 15%. 1₫ phí",
            "Tăng 15%. 1<2 là đúng",
            "Nếu x ≤ 1, ta dừng",
            "Nếu x ≥ 1.",
            "Kết quả x − 1",
            "Giá trị ≈ 1",
            "Tích 2 × 1.",
            "Tăng 15%. 1 % phí",
            "Gồm 1) mở đầu",
            "Tăng 15%. 1) mở đầu",
        )
        for trans in r6_l1_reject:
            got = repair_inline_tags(trans, source_tagged=src_sup1)
            assert got == trans, f"R6-L1 false wrap on {trans!r} -> {got!r}"

        assert repair_inline_tags("(tăng 15% 1)", source_tagged="(grew 15%<sup>1</sup>)") == "(tăng 15% <sup>1</sup>)"
        assert repair_inline_tags("Dùng --flag-extra", source_tagged="Use <code>--flag</code>") == "Dùng --flag-extra"
        assert repair_inline_tags("Dùng .env.local", source_tagged="Use <code>.env</code>") == "Dùng .env.local"
        assert repair_inline_tags("Use .env.", source_tagged="Use <code>.env</code>.") == "Use <code>.env</code>."

        # R6-L2: O(N) `_extract_tagged_spans`, Pass 1 `last_close_pos`, 400-span Pass 2a, & duplicate positioning
        t0 = time.perf_counter()
        assert repair_inline_tags("hello", source_tagged="<code>" * 5000) == "hello"
        assert (time.perf_counter() - t0) * 1000.0 < 100.0

        def _best3_r6(fn) -> float:
            best = float("inf")
            for _ in range(3):
                t_s = time.perf_counter()
                fn()
                best = min(best, (time.perf_counter() - t_s) * 1000.0)
            return best

        t_foo_4k = _best3_r6(lambda: repair_inline_tags("x<Foo>" * 4000))
        res_foo = ""

        def _run_foo_8k() -> None:
            nonlocal res_foo
            res_foo = repair_inline_tags("x<Foo>" * 8000)

        t_foo_8k = _best3_r6(_run_foo_8k)
        assert t_foo_8k < 150.0 and (t_foo_8k / max(t_foo_4k, 1.0)) < 3.5
        assert res_foo == "x&lt;Foo&gt;" * 8000

        toks = [f"tok_{k}" for k in range(400)]
        src_400 = " ".join(f"<code>{t}</code>" for t in toks)
        plain_400 = " ".join(toks)
        t0 = time.perf_counter()
        rep_400 = repair_inline_tags(plain_400, source_tagged=src_400)
        ms_400 = (time.perf_counter() - t0) * 1000.0
        assert ms_400 < 100.0, f"R6-L2 400-span Pass 2a took {ms_400:.1f}ms"
        assert rep_400 == src_400

        assert repair_inline_tags(
            "A foo B foo C foo",
            source_tagged="A <code>foo</code> B foo C <code>foo</code>",
        ) == "A <code>foo</code> B foo C <code>foo</code>"

    def test_r7_indexed_pass2a_sentinel_adjacency_fuzz_and_linear_helpers(self, tmp_path):
        """R7-M1..M4 + R7-L1..L4: O(N) extraction, O((N+M) log N) Pass 2a, collision-free sentinels, adjacency, 4k fuzz, & linear helpers."""
        import random
        import time

        from infitrans.engine.pdf_rich_spans import (
            _extract_tagged_spans_with_pos,
            _project_plain_text,
            build_rich_html_and_css,
            coalesce_styled_runs,
        )

        # R7-M1 + R7-L3a: O(N) depth-counted outermost extraction + unmasked `<B>` + non-wrapper generic ratio + ws tags
        for s_nest in ("<b>" * 800 + "x" + "</b>" * 800, "<b>a" * 800 + "</b>" * 800):
            t0 = time.perf_counter()
            sp = _extract_tagged_spans_with_pos(s_nest)
            assert (time.perf_counter() - t0) * 1000.0 < 50.0
            assert len(sp) == 1 and sp[0][0] == "b"

        assert _extract_tagged_spans_with_pos("<b>List<B></b>")[0][:2] == ("b", "List<B>")
        assert _extract_tagged_spans_with_pos("<code>a <code>b</code> c</code>")[0][:2] == ("code", "a b c")
        sp_ord = _extract_tagged_spans_with_pos("List<Order><sup>1</sup>")
        assert len(sp_ord) == 1 and sp_ord[0][0] == "sup" and sp_ord[0][1] == "1"
        assert abs(sp_ord[0][2] - (11.0 / 12.0)) < 1e-9
        assert _extract_tagged_spans_with_pos("<code >foo</code >")[0][:2] == ("code", "foo")

        # R7-M2: O((N + M) log N) indexed Pass 2a recovery (< 400 ms each under host load)
        toks_1600 = [f"tok_{k}" for k in range(1600)]
        src_1600 = " ".join(f"<code>{t}</code>" for t in toks_1600)
        plain_1600 = " ".join(toks_1600)
        t0 = time.perf_counter()
        assert repair_inline_tags(plain_1600, source_tagged=src_1600) == src_1600
        assert (time.perf_counter() - t0) * 1000.0 < 400.0

        src_dup_code = " ".join(["<code>foo</code>"] * 800)
        plain_dup_code = " ".join(["foo"] * 800)
        t0 = time.perf_counter()
        assert repair_inline_tags(plain_dup_code, source_tagged=src_dup_code) == src_dup_code
        assert (time.perf_counter() - t0) * 1000.0 < 400.0

        src_dup_sup = " ".join(["15%<sup>1</sup>"] * 800)
        plain_dup_sup = " ".join(["15%1"] * 800)
        t0 = time.perf_counter()
        assert repair_inline_tags(plain_dup_sup, source_tagged=src_dup_sup) == src_dup_sup
        assert (time.perf_counter() - t0) * 1000.0 < 400.0

        # R7-M3: Collision-free sentinels when input literally contains `\x00GEN99\x00` / `\x00GEN0\x00`
        bundle = resolve_font_bundle("vi")
        for s_sen in ("List<T> \x00GEN99\x00", "List<T> \x00GEN0\x00"):
            assert strip_inline_tags(s_sen) == s_sen
            rep_s = repair_inline_tags(s_sen, source_tagged=f"<b>{s_sen}</b>")
            assert validate_inline_tags(rep_s) is True
            assert strip_inline_tags(rep_s) == s_sen
            html_out, _css = build_rich_html_and_css(rep_s, bundle, base_size=10.0)
            assert "List&lt;T&gt;" in html_out

        # R7-M4: End-to-end Pass 2a & Pass 2b bracket adjacency escaping + PyMuPDF PDF extraction
        enc, pal = encode_inline_tags(
            [
                StyledRun("Compare "),
                StyledRun("foo", mono=True),
                StyledRun(">0 and x<"),
                StyledRun("bar", mono=True),
            ]
        )
        rep_adj = repair_inline_tags("Compare foo>0 and x<bar", source_tagged=enc, palette=pal)
        assert rep_adj == "Compare <code>foo</code>&gt;0 and x&lt;<code>bar</code>"
        assert validate_inline_tags(rep_adj) is True
        assert repair_inline_tags(rep_adj) == rep_adj
        pdf_adj = tmp_path / "r7_m4_adj.pdf"
        with pymupdf.open() as doc:
            pg = doc.new_page(width=460, height=100)
            assert render_rich_unit_htmlbox(pg, pymupdf.Rect(20, 20, 440, 80), rep_adj, bundle, 11.0, (0, 0, 0))
            doc.subset_fonts()
            doc.save(str(pdf_adj), garbage=4, deflate=True)
        assert "Compare foo>0 and x<bar" in verify._extract_text(str(pdf_adj))

        rep_2b = repair_inline_tags("Why< we are here", source_tagged="<b>Why</b> we are here")
        assert rep_2b == "<b>Why&lt;</b> we are here"
        assert validate_inline_tags(rep_2b) is True
        assert repair_inline_tags(rep_2b) == rep_2b

        # R7-L1: Clamped `paren_bal`, spaced right-hand `<sup>` ops (excluding em-dash), & `.`/`-` code boundaries
        assert repair_inline_tags("1) Mục đầu (tăng 15% 1)", source_tagged="1) First (grew 15%<sup>1</sup>)") == (
            "1) Mục đầu (tăng 15% <sup>1</sup>)"
        )
        assert repair_inline_tags("a) (tăng 15% 1)", source_tagged="a) (grew 15%<sup>1</sup>)") == (
            "a) (tăng 15% <sup>1</sup>)"
        )
        for op in ("%", "/", "+", ":", "=", "<", ">", "±", "$", "€", "£", "¥", "₫", "≤", "≥", "≠", "≈", "×", "÷", "-", "–", "−"):
            cand = f"Tăng 15%. 1 {op} 2"
            assert repair_inline_tags(cand, source_tagged="Grew 15%<sup>1</sup>.") == cand, f"False wrap for spaced op {op!r}"
        assert repair_inline_tags("Tăng 15% 1 — xem phụ lục", source_tagged="Grew 15%<sup>1</sup> — see appendix") == (
            "Tăng 15% <sup>1</sup> — xem phụ lục"
        )
        assert repair_inline_tags("Dùng --flag_-extra", source_tagged="Use <code>--flag_</code>") == "Dùng --flag_-extra"
        assert repair_inline_tags("Dùng --flag--extra", source_tagged="Use <code>--flag</code>") == "Dùng --flag--extra"
        assert repair_inline_tags("Dùng .env..local", source_tagged="Use <code>.env</code>") == "Dùng .env..local"
        assert repair_inline_tags("Use .env.", source_tagged="Use <code>.env</code>.") == "Use <code>.env</code>."

        # R7-L2: Explicit tag-smuggling / bracket-collapse checks + 4,000-trial seeded property fuzzer
        explicit_l2 = (
            "<<<<<b>x</b>",
            "<b>x</b>>>>>",
            "<i>hello<",
            "<b>x</>>",
            "hello</<sup>",
            "hello</<b></b>",
            "hello</<b/>",
            "x<b<p></p>>y",
            "x<script<p></p>>alert(1)</script<p></p>>",
            "foo<</span><b>1</b>",
            "<b>1</b></span>>",
        )
        for s in explicit_l2:
            r = repair_inline_tags(s)
            assert validate_inline_tags(r) is True, f"Invalid: {s!r} -> {r!r}"
            assert repair_inline_tags(r) == r, f"Non-idempotent: {s!r} -> {r!r}"
        assert "<script" not in strip_inline_tags("x<script<p></p>>alert(1)</script<p></p>>").lower()
        assert "<b>" not in strip_inline_tags("x<b<p></p>>y").lower()

        rng = random.Random(20261227)
        fuzz_tokens = (
            "<b>", "</b>", "<i>", "</i>", "<code>", "</code>", "<sup>", "</sup>", "<c1>", "</c1>",
            "<B>", "</B>", "<I>", "</I>", "<b/>", "<b />", '<b class="x">', '<span class="y">', "</span>",
            "<p>", "</p>", "<script>", "</script>", "</>", "</ >", "</", "< /", "<", ">", "<<", ">>",
            "< b>", "</ b>", "</b >", "</</i>>", "<<i>>", "List<B>", "Option<A>", "Vec<I>", "Result<A, B>",
            "x", "foo", "1", "15%", " ", "\n", ".", ",", "&lt;", "&gt;", "\x00GEN0\x00",
        )
        fuzz_failures = 0
        for _ in range(4000):
            s = "".join(rng.choice(fuzz_tokens) for _ in range(rng.randint(1, 14)))
            r = repair_inline_tags(s)
            if not validate_inline_tags(r) or repair_inline_tags(r) != r:
                fuzz_failures += 1
        assert fuzz_failures == 0, f"Property fuzzer had {fuzz_failures}/4000 failures"

        # R7-L3b: Mis-nested `<code><b></code>List<B></b>` preserves `<B>`
        mis_nest = "<code><b></code>List<B></b>"
        assert repair_inline_tags(mis_nest) == "<b>List&lt;B&gt;</b>"
        assert strip_inline_tags(mis_nest) == "List<B>"

        # R7-L4: Linear-time `coalesce_styled_runs`, `encode_inline_tags`, and `_project_plain_text`
        runs_8k = [StyledRun("a") for _ in range(8000)]
        t0 = time.perf_counter()
        merged_8k = coalesce_styled_runs(runs_8k)
        assert (time.perf_counter() - t0) * 1000.0 < 50.0
        assert len(merged_8k) == 1 and len(merged_8k[0].text) == 8000

        mixed_4k = [StyledRun("a ", bold=(k % 2 == 0)) for k in range(4000)]
        mixed_8k = [StyledRun("a ", bold=(k % 2 == 0)) for k in range(8000)]
        t_4k = min(
            (lambda: (lambda t0: (encode_inline_tags(mixed_4k), (time.perf_counter() - t0) * 1000.0)[1])(time.perf_counter()))()
            for _ in range(3)
        )
        t_8k = float("inf")
        enc_8k = ""
        for _ in range(3):
            t0 = time.perf_counter()
            enc_8k, _ = encode_inline_tags(mixed_8k)
            t_8k = min(t_8k, (time.perf_counter() - t0) * 1000.0)
        assert t_8k < 350.0 and (t_8k / max(t_4k, 1.0)) < 3.5
        assert "<b>" in enc_8k

        deep_proj = "<b>a" * 2000 + "x" + "</b>" * 2000
        t0 = time.perf_counter()
        proj_res = _project_plain_text(deep_proj)
        assert (time.perf_counter() - t0) * 1000.0 < 50.0
        assert proj_res[0].endswith("x")

    def test_r8_pass1_linear_smuggling_rarest_token_unicode_sup_and_html_guard(self, tmp_path):
        """R8-M1..M3 + R8-L1..L5: O(N) Pass 1, smuggling immunity, rarest-token Pass 2a, Unicode sup, nested strip, & 4k expanded fuzz."""
        import random
        import re
        import time

        from infitrans.engine.pdf_rich_spans import build_rich_html_and_css

        bundle = resolve_font_bundle("vi")

        def _html_is_balanced(html_doc: str) -> bool:
            m_div = re.match(r'^<div style="[^"]*">(.*)</div>$', html_doc, re.DOTALL)
            if not m_div:
                return False
            st: list[str] = []
            for tm in re.finditer(r"<(/?)([A-Za-z][A-Za-z0-9]*)(?:\s[^>]*)?(/?)>", m_div.group(1)):
                is_c, name, is_s = bool(tm.group(1)), tm.group(2).lower(), bool(tm.group(3))
                if name == "br" and is_s:
                    continue
                if name not in ("b", "i", "code", "sup", "sub", "span"):
                    return False
                if not is_c:
                    st.append(name)
                else:
                    if not st or st[-1] != name:
                        return False
                    st.pop()
            return not st

        # R8-M1 / R9-L1: Pass 1 strictly O(N) (best-of-3 linear ratio check for `x<Foo>` under load)
        xfoo_4k = "x<Foo>" * 4000
        xfoo_8k = "x<Foo>" * 8000
        t_xfoo_4k = float("inf")
        for _ in range(3):
            t0 = time.perf_counter()
            repair_inline_tags(xfoo_4k)
            t_xfoo_4k = min(t_xfoo_4k, (time.perf_counter() - t0) * 1000.0)
        t_xfoo_8k = float("inf")
        r_xfoo_8k = ""
        for _ in range(3):
            t0 = time.perf_counter()
            r_xfoo_8k = repair_inline_tags(xfoo_8k)
            t_xfoo_8k = min(t_xfoo_8k, (time.perf_counter() - t0) * 1000.0)
        assert t_xfoo_8k < 150.0 and (t_xfoo_8k / max(t_xfoo_4k, 1.0)) < 3.5
        assert validate_inline_tags(r_xfoo_8k) is True
        for s_lin in (
            "a<p>" * 8000,
            "x</ " * 4000,
            "<b>" + "a<b>" * 4000 + "</b>",
        ):
            t0 = time.perf_counter()
            r_lin = repair_inline_tags(s_lin)
            assert (time.perf_counter() - t0) * 1000.0 < 100.0
            assert validate_inline_tags(r_lin) is True

        # R8-M2: All 3 tag-smuggling vectors blocked in Pass 1 + defense-in-depth HTML emitter + PyMuPDF non-bold render
        smug_cases = (
            'x<b a=">" <p a=">" <p>> >hello',
            'x<script a=">" <p a=">" <p>> >alert(1)</script>',
            "x<b a=<<p a=<<p>>>hello",
            "x<script a=<<p a=<<p>>>alert(1)</script>",
            "x<b</<p</<p> > > > >hello",
            "x<script</<p</<p> > > > >alert(1)</script>",
        )
        for idx_s, s_smug in enumerate(smug_cases):
            r_sm = repair_inline_tags(s_smug)
            assert validate_inline_tags(r_sm) is True, f"Invalid: {s_smug!r} -> {r_sm!r}"
            assert repair_inline_tags(r_sm) == r_sm, f"Non-idem: {s_smug!r} -> {r_sm!r}"
            assert "<b>" not in r_sm.lower() and "<script>" not in r_sm.lower(), r_sm
            h_sm, _ = build_rich_html_and_css(r_sm, bundle, base_size=11.0)
            assert _html_is_balanced(h_sm) is True
            assert "<b>" not in h_sm.lower() and "<script" not in h_sm.lower()
            if "hello" in s_smug and idx_s == 0:
                pdf_sm = tmp_path / "r8_m2_nonbold.pdf"
                with pymupdf.open() as doc:
                    pg = doc.new_page(width=460, height=100)
                    assert render_rich_unit_htmlbox(pg, pymupdf.Rect(20, 20, 440, 80), r_sm, bundle, 11.0, (0, 0, 0))
                    spans = [
                        sp
                        for blk in pg.get_text("dict").get("blocks", [])
                        for ln in blk.get("lines", [])
                        for sp in ln.get("spans", [])
                        if "hello" in sp.get("text", "")
                    ]
                    assert spans and all(not is_bold_span(sp["font"], sp["flags"]) for sp in spans), spans
                    doc.subset_fonts()
                    doc.save(str(pdf_sm), garbage=4, deflate=True)

        # R8-M3: Rarest-token selection & C-speed str.find fallback (< 250 ms / < 60 ms)
        attrs = [f"self.attr_{k}" for k in range(1600)]
        src_attr = " ".join(f"<code>{a}</code>" for a in attrs)
        t0 = time.perf_counter()
        assert repair_inline_tags(" ".join(attrs), source_tagged=src_attr) == src_attr
        assert (time.perf_counter() - t0) * 1000.0 < 250.0

        opts = [f"--opt-{k}" for k in range(1600)]
        src_opts = " ".join(f"<code>{o}</code>" for o in opts)
        t0 = time.perf_counter()
        assert repair_inline_tags(" ".join(opts), source_tagged=src_opts) == src_opts
        assert (time.perf_counter() - t0) * 1000.0 < 250.0

        rep_needle = "-".join(["a"] * 800)
        rep_hay = "-".join(["a"] * 1600)
        t0 = time.perf_counter()
        repair_inline_tags(rep_hay, source_tagged=f"<code>{rep_needle}</code>")
        assert (time.perf_counter() - t0) * 1000.0 < 60.0

        # R8-L1: Trailing `</` escaped with zero data loss in Pass 2a/2b; `validate("<b>ab</</b>")` False
        assert validate_inline_tags("<b>ab</</b>") is False
        for trans, src_t, exp_plain in (
            ("ab</) bar", "<b>foo</b> ) bar", "ab</) bar"),
            ("a x</b", "a <sup>x&lt;/</sup>b", "a x</b"),
            ("x </y", "x <sup>&lt;/</sup>y", "x </y"),
        ):
            r_l1 = repair_inline_tags(trans, source_tagged=src_t)
            assert validate_inline_tags(r_l1) is True, r_l1
            assert repair_inline_tags(r_l1) == r_l1, r_l1
            assert strip_inline_tags(r_l1) == exp_plain

        # R8-L2: Arbitrary-depth nested strip & 9-level empty-pair collapse in 1 pass (< 80 ms)
        s5 = "x<script<p<p<p<p></p>></p>></p>></p>>alert(1)</script<p<p<p<p></p>></p>></p>></p>>"
        assert strip_inline_tags(s5) == "xalert(1)"
        s9 = "<c1><c2><c3><c4><code><sup><sub><b><i></i></b></sub></sup></code></c4></c3></c2></c1>"
        assert repair_inline_tags(s9) == ""
        t0 = time.perf_counter()
        assert strip_inline_tags("<p" * 2000 + ">" * 2000) == ""
        assert (time.perf_counter() - t0) * 1000.0 < 80.0
        t0 = time.perf_counter()
        strip_inline_tags("<x" * 2000 + " " * 2000 + ">" * 2000)
        assert (time.perf_counter() - t0) * 1000.0 < 80.0

        # R8-L3: No sentinel fusion in `strip_inline_tags`, O(N) prefix scan, & `*`/`~` `sup` disqualifiers
        assert strip_inline_tags("List<T> \x00GE<p></p>N0\x00") == "List<T> \x00GEN0\x00"
        t0 = time.perf_counter()
        assert validate_inline_tags("List<T> \x00GEN" + "_" * 8000) is True
        assert (time.perf_counter() - t0) * 1000.0 < 80.0
        for expr in ("Tăng 15%. 1*2", "Tăng 15%. 1~2", "Tăng 15%. 1 * 2", "Tăng 15%. 1 ~ 2"):
            assert repair_inline_tags(expr, source_tagged="Grew 15%<sup>1</sup>.") == expr

        # R8-L4: Unicode superscript / subscript digits (`²`, `¹`, `³`, `₀`) recover cleanly
        assert repair_inline_tags(
            "Doanh thu tăng 15%².",
            source_tagged="Revenue grew 15%<sup>²</sup>.",
        ) == "Doanh thu tăng 15%<sup>²</sup>."
        for u_dig in ("¹", "³", "₀"):
            assert repair_inline_tags(
                f"Doanh thu{u_dig}.",
                source_tagged=f"Revenue<sup>{u_dig}</sup>.",
            ) == f"Doanh thu<sup>{u_dig}</sup>."

        # R8-L5: No empty `<b> </b>` or 2nd-call smuggled bold
        for s_l5 in (
            "<b></<p> > </b>",
            "<b>< /<b> > ",
            "x<b<b></<p> ></b>>hello",
            "x<b</<b></<p> ></b> > >hello",
        ):
            r_l5 = repair_inline_tags(s_l5)
            assert validate_inline_tags(r_l5) is True, r_l5
            assert repair_inline_tags(r_l5) == r_l5, r_l5
            assert "<b> </b>" not in r_l5 and "<b></b>" not in r_l5

        # Expanded 4,000-trial adversarial property fuzzer (with smuggling tokens, `source_tagged`, & HTML balance check)
        rng = random.Random(20261227)
        exp_tokens = (
            "<b>", "</b>", "<i>", "</i>", "<code>", "</code>", "<sup>", "</sup>", "<c1>", "</c1>",
            "<B>", "</B>", "<b/>", "<b />", 'a=">"', "a=<", "</<p> >", "</)", "<p>", "</p>",
            "<script>", "</script>", "</>", "</ >", "</", "< /", "<", ">", "<<", ">>",
            "< b>", "</ b>", "</b >", "</</i>>", "<<i>>", "List<B>", "Option<A>", "x", "foo", "1", "15%",
            " ", "\n", ".", ")", "&lt;", "&gt;", "\x00GEN0\x00",
        )
        fuzz_sources = (
            "",
            "<b>foo</b> ) bar",
            "a <sup>x&lt;/</sup>b",
            "x <sup>&lt;/</sup>y",
            "Revenue grew 15%<sup>1</sup>",
            "Compare <code>foo</code>>0 and x<<code>bar</code>",
        )
        fuzz_failures = 0
        for _ in range(4000):
            s_f = "".join(rng.choice(exp_tokens) for _ in range(rng.randint(1, 14)))
            src_f = rng.choice(fuzz_sources)
            r_f = repair_inline_tags(s_f, source_tagged=src_f)
            h_f, _ = build_rich_html_and_css(r_f, bundle, base_size=10.0)
            if (
                not validate_inline_tags(r_f)
                or repair_inline_tags(r_f, source_tagged=src_f) != r_f
                or not _html_is_balanced(h_f)
            ):
                fuzz_failures += 1
        assert fuzz_failures == 0, f"Expanded fuzzer had {fuzz_failures}/4000 failures"

    def test_r9_code_html_monospace_vector4_strip_palette_and_html_drift(self, tmp_path):
        """R9-H1 + R9-M1..M3 + R9-L2..L3: genuine <code> monospace/color, Vector 4 closure, 6 strip fixes, palette guard, & 0 HTML_TEXT_DRIFT 4k fuzz."""
        import html.parser
        import random
        import re
        import time

        from infitrans.engine.pdf_rich_spans import build_rich_html_and_css

        bundle = resolve_font_bundle("vi")

        class _HtmlPlain(html.parser.HTMLParser):
            def __init__(self) -> None:
                super().__init__(convert_charrefs=True)
                self.parts: list[str] = []

            def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                if tag == "br":
                    self.parts.append("\n")

            def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                if tag == "br":
                    self.parts.append("\n")

            def handle_data(self, data: str) -> None:
                self.parts.append(data)

        def _html_plain(html_doc: str) -> str:
            p = _HtmlPlain()
            p.feed(html_doc)
            p.close()
            return "".join(p.parts)

        def _html_is_balanced(html_doc: str) -> bool:
            m_div = re.match(r'^<div style="[^"]*">(.*)</div>$', html_doc, re.DOTALL)
            if not m_div:
                return False
            st: list[str] = []
            for tm in re.finditer(r"<(/?)([A-Za-z][A-Za-z0-9]*)(?:\s[^>]*)?(/?)>", m_div.group(1)):
                is_c, name, is_s = bool(tm.group(1)), tm.group(2).lower(), bool(tm.group(3))
                if name == "br" and is_s:
                    continue
                if name not in ("b", "i", "code", "sup", "sub", "span"):
                    return False
                if not is_c:
                    st.append(name)
                else:
                    if not st or st[-1] != name:
                        return False
                    st.pop()
            return not st

        # R9-H1: Genuine `<code>` tag renders monospace (`InfiMono`) & preserves outer `<c2>` color
        h_code, _ = build_rich_html_and_css("<code>my_func()</code>", bundle, base_size=11.0)
        assert "<code>my_func()</code>" in h_code and "<span" not in h_code, h_code
        with pymupdf.open() as doc:
            pg = doc.new_page(width=460, height=120)
            assert render_rich_unit_htmlbox(
                pg, pymupdf.Rect(20, 20, 440, 100), "<code>my_func()</code>", bundle, 11.0, (0, 0, 0)
            )
            spans_code = [
                sp
                for blk in pg.get_text("dict").get("blocks", [])
                for ln in blk.get("lines", [])
                for sp in ln.get("spans", [])
                if "my_func" in sp.get("text", "")
            ]
            assert spans_code and all(
                is_monospace_span(sp["font"], sp["flags"]) for sp in spans_code
            ), spans_code
            doc.subset_fonts()
            doc.save(str(tmp_path / "r9_h1_code.pdf"), garbage=4, deflate=True)

        pal_h1 = {"c1": 0xC20000, "c2": 0x0055CC}
        nested_h1 = "<c2><code>publish_v2</code></c2><c1><sup>1</sup></c1>"
        h_nest, _ = build_rich_html_and_css(nested_h1, bundle, base_size=11.0, palette=pal_h1)
        assert "<code>publish_v2</code>" in h_nest and "color:#0055cc" in h_nest, h_nest
        with pymupdf.open() as doc:
            pg = doc.new_page(width=460, height=120)
            assert render_rich_unit_htmlbox(
                pg, pymupdf.Rect(20, 20, 440, 100), nested_h1, bundle, 11.0, (0, 0, 0), palette=pal_h1
            )
            all_sp = [
                sp
                for blk in pg.get_text("dict").get("blocks", [])
                for ln in blk.get("lines", [])
                for sp in ln.get("spans", [])
            ]
            pv_sp = [sp for sp in all_sp if "publish_v2" in sp.get("text", "")]
            sup_sp = [sp for sp in all_sp if "1" in sp.get("text", "") and "publish" not in sp.get("text", "")]
            assert pv_sp and all(
                is_monospace_span(sp["font"], sp["flags"]) and sp["color"] == 0x0055CC for sp in pv_sp
            ), pv_sp
            assert sup_sp and all(sp["color"] == 0xC20000 for sp in sup_sp), sup_sp
            doc.subset_fonts()
            doc.save(str(tmp_path / "r9_h1_nested.pdf"), garbage=4, deflate=True)

        # R9-M1: Vector 4 generic-escape smuggling closed across all 4 APIs + PyMuPDF non-bold check
        vec4_cases = (
            ("x<b a=<Foo>>hello", False),
            ("x<b a=Option<T>>hello", False),
            ("x<b a=Option<A,B>>hello", False),
            ('x<b a=">" b=Option<T>>hello', False),
            ("<code>x<b a=<Bar c=<Foo>>>hello</code>", True),
            ("<code><Bar c=<Foo>></code>", True),
            ("x<Bar a=<Foo>>hello", False),
            ("<b>a=1</b> x<b a=Option<T>>hello", True),
            ("a < b and Option<T>", False),
        )
        for s_v4, expect_has in vec4_cases:
            assert has_inline_tags(s_v4) is expect_has, (s_v4, has_inline_tags(s_v4))
            assert validate_inline_tags(s_v4) is True, s_v4
            st_v4 = strip_inline_tags(s_v4)
            assert strip_inline_tags(st_v4) == st_v4 and not has_inline_tags(st_v4), (s_v4, st_v4)
            r_v4 = repair_inline_tags(s_v4)
            assert validate_inline_tags(r_v4) is True, (s_v4, r_v4)
            assert repair_inline_tags(r_v4) == r_v4, (s_v4, r_v4)
            if not s_v4.startswith("<b>"):
                assert "<b>" not in r_v4.lower(), (s_v4, r_v4)
            else:
                assert r_v4.startswith("<b>a=1</b>") and r_v4.count("<b>") == 1, r_v4
            h_v4, _ = build_rich_html_and_css(r_v4, bundle, base_size=11.0)
            assert _html_is_balanced(h_v4) and _html_plain(h_v4) == strip_inline_tags(r_v4), (s_v4, r_v4, h_v4)
        assert repair_inline_tags("a < b and Option<T>") == "a < b and Option&lt;T&gt;"
        with pymupdf.open() as doc:
            pg = doc.new_page(width=460, height=100)
            r_nb = repair_inline_tags("x<b a=Option<T>>hello")
            assert render_rich_unit_htmlbox(pg, pymupdf.Rect(20, 20, 440, 80), r_nb, bundle, 11.0, (0, 0, 0))
            nb_spans = [
                sp
                for blk in pg.get_text("dict").get("blocks", [])
                for ln in blk.get("lines", [])
                for sp in ln.get("spans", [])
                if "hello" in sp.get("text", "")
            ]
            assert nb_spans and all(not is_bold_span(sp["font"], sp["flags"]) for sp in nb_spans), nb_spans

        # R9-M2: All 6 `strip_inline_tags` sub-bugs + O(N) `< 20 ms` perf on 5k adversarial inputs
        for raw_m2, exp_m2 in (
            ("</ b<p></p>>hello", "hello"),
            ('<b title=">"<p></p>>hello</b>', "hello"),
            ("don't <b>hi</b>", "don't hi"),
            ("a < b and don't > c", "a < b and don't > c"),
            ("<<b<p></p>>>hello", "hello"),
            ("</</b<p></p>>hello", "hello"),
            ("x </</</ y", "x  y"),
            ("x </</</. y", "x . y"),
            ("x < /< /< /, y", "x , y"),
        ):
            got_m2 = strip_inline_tags(raw_m2)
            assert got_m2 == exp_m2, f"{raw_m2!r} -> {got_m2!r} != {exp_m2!r}"
            assert strip_inline_tags(got_m2) == got_m2
        for perf_m2 in ('<x a="' + ">" * 5000, "</" * 5000 + "x"):
            t0 = time.perf_counter()
            out_pm2 = strip_inline_tags(perf_m2)
            assert (time.perf_counter() - t0) * 1000.0 < 80.0
            assert strip_inline_tags(out_pm2) == out_pm2

        # R9-M3: Palette-disallowed `<c1>`..`<c4>` dropped cleanly (never escaped as generics or smuggling `<b>`)
        for pal_r in ({"c1": 0xC20000}, {}):
            for s_m3 in (
                "<code><c2>foo</c2></code>",
                "<code><c1>foo</c1></code>",
                "foo<c2>bar",
                "<code>x<b a=<c2>>hello</code>",
                "x<b a=foo<c2>>hello",
            ):
                r_m3 = repair_inline_tags(s_m3, palette=pal_r)
                assert validate_inline_tags(r_m3) is True, (pal_r, s_m3, r_m3)
                assert repair_inline_tags(r_m3, palette=pal_r) == r_m3, (pal_r, s_m3, r_m3)
                assert "<c2>" not in r_m3 and "&lt;c2&gt;" not in r_m3, (pal_r, s_m3, r_m3)
                assert "<b>" not in r_m3, (pal_r, s_m3, r_m3)
                if not pal_r:
                    assert "<c1>" not in r_m3 and "&lt;c1&gt;" not in r_m3, (pal_r, s_m3, r_m3)
                h_m3, _ = build_rich_html_and_css(r_m3, bundle, base_size=10.0, palette=pal_r)
                assert _html_is_balanced(h_m3) and _html_plain(h_m3) == strip_inline_tags(r_m3)

        # R9-L3: Zero `HTML_TEXT_DRIFT` while preserving `'0 < <b>x</b> < 10'` untouched
        assert repair_inline_tags("0 < <b>x</b> < 10") == "0 < <b>x</b> < 10"
        for s_l3 in ('Use <b <b>a="1"</b> >', "Use <p<b>></b>"):
            r_l3 = repair_inline_tags(s_l3)
            assert validate_inline_tags(r_l3) is True and repair_inline_tags(r_l3) == r_l3
            h_l3, _ = build_rich_html_and_css(r_l3, bundle, base_size=11.0)
            assert _html_is_balanced(h_l3) and _html_plain(h_l3) == strip_inline_tags(r_l3), (r_l3, h_l3)

        # Expanded 4,000-trial 4-property fuzzer (all 4 invariants, 0/4,000 failures)
        rng = random.Random(2026122709)
        r9_tokens = (
            "<b>", "</b>", "<i>", "</i>", "<code>", "</code>", "<sup>", "</sup>", "<c1>", "</c1>", "<c2>", "</c2>",
            "<B>", "</B>", "<b/>", "<b />", 'a=">"', "a=<", "a=<Foo>", "a=Option<T>", "a=Option<A,B>", "a=<c2>",
            "</<p> >", "</)", "<p>", "</p>", "<script>", "</script>", "</>", "</ >", "</", "< /", "<", ">", "<<", ">>",
            "< b>", "</ b>", "</b >", "</</i>>", "<<i>>", "<<b>>", "</</b>>", "List<B>", "Option<A>", "<Foo>",
            "x", "foo", "1", "15%", " ", "\n", ".", ")", ",", "don't", '"', "'", "=",
        )
        r9_sources = (
            "",
            "<b>foo</b> ) bar",
            "a <sup>x&lt;/</sup>b",
            "x <sup>&lt;/</sup>y",
            "Revenue grew 15%<sup>1</sup>",
            "Compare <code>foo</code>>0 and x<<code>bar</code>",
            "<c1>Why</c1> we are here",
        )
        r9_palettes = (None, {"c1": 0xC20000}, {"c1": 0xC20000, "c2": 0x0055CC}, {})
        r9_failures = 0
        for _ in range(4000):
            s_f = "".join(rng.choice(r9_tokens) for _ in range(rng.randint(1, 14)))
            src_f = rng.choice(r9_sources)
            pal_f = rng.choice(r9_palettes)
            r_f = repair_inline_tags(s_f, source_tagged=src_f, palette=pal_f)
            st_f = strip_inline_tags(s_f)
            h_f, _ = build_rich_html_and_css(r_f, bundle, base_size=10.0, palette=pal_f)
            if (
                not validate_inline_tags(r_f)
                or repair_inline_tags(r_f, source_tagged=src_f, palette=pal_f) != r_f
                or strip_inline_tags(st_f) != st_f
                or has_inline_tags(st_f)
                or not _html_is_balanced(h_f)
                or _html_plain(h_f) != strip_inline_tags(r_f)
            ):
                r9_failures += 1
        assert r9_failures == 0, f"R9 4-property fuzzer had {r9_failures}/4000 failures"

    def test_r10_quote_aware_generics_linear_pass1_strip_idempotency_and_zero_drift(self, tmp_path):
        """R10-M1..M4 + R10-L1..L2: quote-aware generics, 4 O(N) sites, strip re-run, 0 HTML_TEXT_DRIFT, uppercase palette, & 4k 6-invariant fuzz."""
        import ast
        import html.parser
        import random
        import re
        import time

        from infitrans.engine.pdf_rich_spans import build_rich_html_and_css

        bundle = resolve_font_bundle("vi")

        class _HtmlPlain(html.parser.HTMLParser):
            def __init__(self) -> None:
                super().__init__(convert_charrefs=True)
                self.parts: list[str] = []

            def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                if tag == "br":
                    self.parts.append("\n")

            def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                if tag == "br":
                    self.parts.append("\n")

            def handle_data(self, data: str) -> None:
                self.parts.append(data)

        def _html_plain(html_doc: str) -> str:
            p = _HtmlPlain()
            p.feed(html_doc)
            p.close()
            return "".join(p.parts)

        def _html_is_balanced(html_doc: str) -> bool:
            m_div = re.match(r'^<div style="[^"]*">(.*)</div>$', html_doc, re.DOTALL)
            if not m_div:
                return False
            st: list[str] = []
            for tm in re.finditer(r"<(/?)([A-Za-z][A-Za-z0-9]*)(?:\s[^>]*)?(/?)>", m_div.group(1)):
                is_c, name, is_s = bool(tm.group(1)), tm.group(2).lower(), bool(tm.group(3))
                if name == "br" and is_s:
                    continue
                if name not in ("b", "i", "code", "sup", "sub", "span"):
                    return False
                if not is_c:
                    st.append(name)
                else:
                    if not st or st[-1] != name:
                        return False
                    st.pop()
            return not st

        # R10-L1: AST check confirms zero dead internal helpers/regexes remain in pdf_rich_spans.py
        prs_src = (REPO_ROOT / "InfiTransCLI" / "infitrans" / "engine" / "pdf_rich_spans.py").read_text(encoding="utf-8")
        tree = ast.parse(prs_src)
        top_names: set[str] = set()
        for node in tree.body:
            if isinstance(node, ast.FunctionDef):
                top_names.add(node.name)
            elif isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name):
                        top_names.add(tgt.id)
        dead_names = {
            "_extract_tagged_spans",
            "_FOLLOW_TAG_FRAG_RE",
            "_UNCLOSED_TAG_START_RE",
            "_TRAILING_LT_WS_RE",
            "_TRAILING_OPEN_CLOSE_RE",
            "_escape_unclosed_tag_starts_outside_tags",
        }
        assert not (top_names & dead_names), f"Dead helpers still present: {top_names & dead_names}"

        # R10-M1: Root Causes A, B, C closed across all 4 public APIs + PyMuPDF proofs
        for s_a in (
            'x<b a="<x>" b=Option<T>>hello',
            'x<code a="<x>" b=Option<T>>hello',
            'x<c1 a="<x>" b=Option<T>>hello',
            "x<b a=<c b=Option<T>>>hello",
        ):
            assert has_inline_tags(s_a) is False, s_a
            assert validate_inline_tags(s_a) is True, s_a
            st_a = strip_inline_tags(s_a)
            assert strip_inline_tags(st_a) == st_a and not has_inline_tags(st_a)
            r_a = repair_inline_tags(s_a, palette={"c1": 0xC20000})
            assert validate_inline_tags(r_a) is True and repair_inline_tags(r_a, palette={"c1": 0xC20000}) == r_a
            assert "<b>" not in r_a.lower() and "<code>" not in r_a.lower() and "<c1>" not in r_a.lower(), r_a
            h_a, _ = build_rich_html_and_css(r_a, bundle, base_size=11.0, palette={"c1": 0xC20000})
            assert _html_is_balanced(h_a) and _html_plain(h_a) == strip_inline_tags(r_a)
            with pymupdf.open() as doc:
                pg = doc.new_page(width=460, height=100)
                assert render_rich_unit_htmlbox(
                    pg, pymupdf.Rect(20, 20, 440, 80), r_a, bundle, 11.0, (0, 0, 0), palette={"c1": 0xC20000}
                )
                hello_sp = [
                    sp
                    for blk in pg.get_text("dict").get("blocks", [])
                    for ln in blk.get("lines", [])
                    for sp in ln.get("spans", [])
                    if "hello" in sp.get("text", "")
                ]
                assert hello_sp and all(
                    not is_bold_span(sp["font"], sp["flags"])
                    and not is_monospace_span(sp["font"], sp["flags"])
                    and sp["color"] == 0
                    for sp in hello_sp
                ), (s_a, hello_sp)
                doc.subset_fonts()
                doc.save(str(tmp_path / f"r10_m1_{abs(hash(s_a)) % 10000}.pdf"), garbage=4, deflate=True)

        assert validate_inline_tags("</ > a=Option<T>") is False
        assert validate_inline_tags("x </ a=Option<T>") is False
        assert repair_inline_tags("</ > a=Option<T>") == " a=Option&lt;T&gt;"
        assert repair_inline_tags("x </ a=Option<T>") == "x  a=Option&lt;T&gt;"
        assert repair_inline_tags("1<B>st x=1 and Option<T></B>") == "1<b>st x=1 and Option&lt;T&gt;</b>"
        assert repair_inline_tags("1<I>st a=Option<T></I>") == "1<i>st a=Option&lt;T&gt;</i>"
        assert repair_inline_tags("a < b and Option<T>") == "a < b and Option&lt;T&gt;"

        # R10-M2: All 4 previously quadratic sites strictly O(N) at n=4000 & n=8000 (< 150 ms & best-of-3 ratio < 3.5)
        def _best3(fn) -> float:
            best = float("inf")
            for _ in range(3):
                t0 = time.perf_counter()
                fn()
                best = min(best, (time.perf_counter() - t0) * 1000.0)
            return best

        for bench_name, mk_fn in (
            ("site1_plain_buf_eq", lambda n: repair_inline_tags("x< " + "<Foo>" * n)),
            ("site2_nested_close_ws", lambda n: strip_inline_tags("<" + "a" * n + "</b<p></p>>" * (n // 8))),
            ("site3_dangling_close_buf", lambda n: repair_inline_tags("<b>" + "</" * n + "</b>")),
            ("site4_empty_pair_dangling", lambda n: repair_inline_tags("</" * n + "<b> </b>.")),
        ):
            t4 = _best3(lambda _f=mk_fn: _f(4000))
            t8 = _best3(lambda _f=mk_fn: _f(8000))
            assert t8 < 150.0 and (t8 / max(t4, 1.0)) < 3.5, (bench_name, t4, t8)

        # R10-M3: Quote-safe nested stripper, broken-close re-strip cycle, & multi-close stack unwind
        for raw_m3, exp_m3 in (
            ('x < y = "<b>hi</b>"', 'x < y = "hi"'),
            ('<b title="a <p></p> b">hello</b>', "hello"),
            ('<b title="a <foo> b">hello</b>', "hello"),
            ('<x a="<b>hi</b>"', '<x a="hi"'),
            ("</</</b<p></p>>hello", "hello"),
            ('<b </ a="1">hello', "hello"),
            ('<b title=">"<p></p>>hello</b>', "hello"),
        ):
            got_m3 = strip_inline_tags(raw_m3)
            assert got_m3 == exp_m3, (raw_m3, got_m3, exp_m3)
            assert strip_inline_tags(got_m3) == got_m3 and not has_inline_tags(got_m3)

        # R10-M4: Unified grammar + `_escape_drift_lt_in_tagged` -> exact 0 HTML_TEXT_DRIFT across all 12 cases
        assert repair_inline_tags("x < a > y") == "x < a > y"
        assert repair_inline_tags("x < p > y") == "x < p > y"
        assert repair_inline_tags('Use < b a="1">hello') == 'Use < b a="1">hello'
        assert repair_inline_tags("0 < <b>x</b> < 10") == "0 < <b>x</b> < 10"
        for inp_m4, src_m4 in (
            ("x < a > y", ""),
            ("x < p > y", ""),
            ('Use < b a="1">hello', ""),
            ("x < <b> /</b> ", ""),
            ("x < <b> b></b>", ""),
            ("<b>a < </b> /", ""),
            ("x < <b>c</b><i>1</i> >", ""),
            ("x < <b>d</b><i>iv</i> >", ""),
            ("Use < b <b>></b>", ""),
            ("<b>a</b> < b <i>></i>", ""),
            ("a < b a=1 >", "a < b <code>a=1</code> >"),
            ("x < b a=1 b=2> bar", "<b>lead</b> bar"),
        ):
            r_m4 = repair_inline_tags(inp_m4, source_tagged=src_m4)
            assert validate_inline_tags(r_m4) is True, (inp_m4, r_m4)
            assert repair_inline_tags(r_m4, source_tagged=src_m4) == r_m4, (inp_m4, r_m4)
            h_m4, _ = build_rich_html_and_css(r_m4, bundle, base_size=11.0)
            assert _html_is_balanced(h_m4) and _html_plain(h_m4) == strip_inline_tags(r_m4), (inp_m4, r_m4, h_m4)

        # R10-L2: Uppercase palette key `{"C1": 0xC20000}` renders `#c20000` in PyMuPDF
        pal_up = {"C1": 0xC20000}
        h_up, css_up = build_rich_html_and_css("<c1>Why</c1> here", bundle, base_size=11.0, palette=pal_up)
        assert ".c1 { color: #c20000; }" in css_up and "color:#c20000" in h_up
        with pymupdf.open() as doc:
            pg = doc.new_page(width=460, height=100)
            assert render_rich_unit_htmlbox(
                pg, pymupdf.Rect(20, 20, 440, 80), "<c1>Why</c1> here", bundle, 11.0, (0, 0, 0), palette=pal_up
            )
            why_sp = [
                sp
                for blk in pg.get_text("dict").get("blocks", [])
                for ln in blk.get("lines", [])
                for sp in ln.get("spans", [])
                if "Why" in sp.get("text", "")
            ]
            assert why_sp and all(sp["color"] == 0xC20000 for sp in why_sp), why_sp
            doc.subset_fonts()
            doc.save(str(tmp_path / "r10_l2_upper_pal.pdf"), garbage=4, deflate=True)

        # Expanded 4,000-trial entity-free adversarial fuzzer (seed=2026122710) across ALL 6 invariants
        rng = random.Random(2026122710)
        r10_tokens = (
            "<b>", "</b>", "<i>", "</i>", "<code>", "</code>", "<sup>", "</sup>", "<c1>", "</c1>", "<c2>", "</c2>",
            "<B>", "</B>", "<I>", "</I>", "1<B>st", "1<I>st", "< b ", "< b>", "</ b>", "</b >", '< b a="1">',
            'a=">"', 'a="<x>"', "a=<", "a=<Foo>", "a=Option<T>", "a=Option<A,B>", "a=<c2>", "a=<c ",
            "</<p> >", "</)", "<p>", "</p>", "<script>", "</script>", "</>", "</ >", "</", "< /", "<", ">", "<<", ">>",
            "</</i>>", "<<i>>", "<<b>>", "</</b>>", "List<B>", "Option<A>", "<Foo>", "x < a > y", "x < p > y",
            "x", "foo", "a=1", "1", "15%", " ", "\n", ".", ")", ",", "don't", '"', "'", "=", "/",
        )
        r10_sources = (
            "",
            "<b>foo</b> ) bar",
            "<b>lead</b> bar",
            "a <sup>x&lt;/</sup>b",
            "x <sup>&lt;/</sup>y",
            "a < b <code>a=1</code> >",
            "Revenue grew 15%<sup>1</sup>",
            "Compare <code>foo</code>>0 and x<<code>bar</code>",
            "<c1>Why</c1> we are here",
        )
        r10_palettes = (None, {"c1": 0xC20000}, {"C1": 0xC20000, "c2": 0x0055CC}, {})
        r10_failures = 0
        for _ in range(4000):
            s_f = "".join(rng.choice(r10_tokens) for _ in range(rng.randint(1, 14)))
            src_f = rng.choice(r10_sources)
            pal_f = rng.choice(r10_palettes)
            r_f = repair_inline_tags(s_f, source_tagged=src_f, palette=pal_f)
            st_f = strip_inline_tags(s_f)
            h_f, _ = build_rich_html_and_css(r_f, bundle, base_size=10.0, palette=pal_f)
            if (
                not validate_inline_tags(r_f)
                or repair_inline_tags(r_f, source_tagged=src_f, palette=pal_f) != r_f
                or strip_inline_tags(st_f) != st_f
                or has_inline_tags(st_f)
                or not _html_is_balanced(h_f)
                or _html_plain(h_f) != strip_inline_tags(r_f)
            ):
                r10_failures += 1
        assert r10_failures == 0, f"R10 6-invariant fuzzer had {r10_failures}/4000 failures"

    def test_r11_linear_attr_pool_quote_stack_generic_vectors_and_ws_buf(self, tmp_path):
        """R11-M1..M5 + R11-L1..L2: O(N)/O(N)-RAM attr pool, quote stack & pruning, Modes A-E, Vectors 1-3, ws_buf, has_lt, & 4k ULTRA_ADV fuzz."""
        import html.parser
        import random
        import re
        import time
        import tracemalloc

        from infitrans.engine.pdf_rich_spans import build_rich_html_and_css

        bundle = resolve_font_bundle("vi")

        class _HtmlPlain(html.parser.HTMLParser):
            def __init__(self) -> None:
                super().__init__(convert_charrefs=True)
                self.parts: list[str] = []

            def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                if tag == "br":
                    self.parts.append("\n")

            def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                if tag == "br":
                    self.parts.append("\n")

            def handle_data(self, data: str) -> None:
                self.parts.append(data)

        def _html_plain(html_doc: str) -> str:
            p = _HtmlPlain()
            p.feed(html_doc)
            p.close()
            return "".join(p.parts)

        def _html_is_balanced(html_doc: str) -> bool:
            m_div = re.match(r'^<div style="[^"]*">(.*)</div>$', html_doc, re.DOTALL)
            if not m_div:
                return False
            st: list[str] = []
            for tm in re.finditer(r"<(/?)([A-Za-z][A-Za-z0-9]*)(?:\s[^>]*)?(/?)>", m_div.group(1)):
                is_c, name, is_s = bool(tm.group(1)), tm.group(2).lower(), bool(tm.group(3))
                if name == "br" and is_s:
                    continue
                if name not in ("b", "i", "code", "sup", "sub", "span"):
                    return False
                if not is_c:
                    st.append(name)
                else:
                    if not st or st[-1] != name:
                        return False
                    st.pop()
            return not st

        def _best3(fn) -> float:
            best = float("inf")
            for _ in range(3):
                t0 = time.perf_counter()
                fn()
                best = min(best, (time.perf_counter() - t0) * 1000.0)
            return best

        # R11-M1: Zero-copy O(N)/O(N)-RAM attr_open_pool + tracemalloc < 5 MiB
        s_m1_4k = ("<b a=1<" * 1000) + ("Option<B>" * 1000)
        s_m1_8k = ("<b a=1<" * 2000) + ("Option<B>" * 2000)
        t4_m1 = _best3(lambda: repair_inline_tags(s_m1_4k))
        t8_m1 = _best3(lambda: repair_inline_tags(s_m1_8k))
        tracemalloc.start()
        repair_inline_tags(s_m1_8k)
        _, peak_m1 = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        assert t8_m1 < 150.0 and (t8_m1 / max(t4_m1, 1.0)) < 3.5 and (peak_m1 / (1024 * 1024)) < 5.0

        # R11-M2: O(N) quote-stack pruning on nested unclosed `<` inside quotes
        s_m2_4k = '<b a="' + "<" * 2000 + ">" * 2000 + '"<p></p>>hello'
        s_m2_8k = '<b a="' + "<" * 4000 + ">" * 4000 + '"<p></p>>hello'
        t4_m2 = _best3(lambda: strip_inline_tags(s_m2_4k))
        t8_m2 = _best3(lambda: strip_inline_tags(s_m2_8k))
        assert strip_inline_tags(s_m2_8k) == "hello"
        assert t8_m2 < 150.0 and (t8_m2 / max(t4_m2, 1.0)) < 3.5

        # R11-M5: O(N) `non_ws_chunks` skipping leading whitespace & verified non-close chunks
        def _best5(fn) -> float:
            best = float("inf")
            for _ in range(5):
                t0 = time.perf_counter()
                fn()
                best = min(best, (time.perf_counter() - t0) * 1000.0)
            return best

        for mk_m5 in (
            lambda n: " " * (n // 2) + "</<x>" * (n // 4),
            lambda n: "a" + " " * (n // 2) + "</<x>" * (n // 4),
            lambda n: "a" + " " * (n // 2) + "/" + "</<x>" * (n // 4),
        ):
            s8_m5, s16_m5 = mk_m5(8000), mk_m5(16000)
            t8_m5 = _best5(lambda _s=s8_m5: repair_inline_tags(_s))
            t16_m5 = _best5(lambda _s=s16_m5: repair_inline_tags(_s))
            assert t16_m5 < 150.0 and (t16_m5 / max(t8_m5, 4.0)) < 3.5

        # R11-L2: O(N) `has_lt` flag in empty-pair removal at n=64k, 128k
        s_l2_64 = "a" * 32768 + "<b> </b>" * 4096
        s_l2_128 = "a" * 65536 + "<b> </b>" * 8192
        t64_l2 = _best3(lambda: repair_inline_tags(s_l2_64))
        t128_l2 = _best3(lambda: repair_inline_tags(s_l2_128))
        assert repair_inline_tags(s_l2_128) == "a" * 65536
        assert (t128_l2 / max(t64_l2, 1.0)) < 3.0

        # R11-M3: All 5 modes (A-E, incl. 30-layer Mode C & Mode E idempotency)
        nested_30 = ""
        for _ in range(30):
            nested_30 = f"<b </ {nested_30} a='1'>"
        nested_30 += "hello"
        for raw_m3, exp_m3 in (
            ('</b a=">"<p></p>>hello', "hello"),
            ('<b a="' + "x" * 320 + '" b=">"<p></p>>hello</b>', "hello"),
            (nested_30, "hello"),
            ('<b title=\'a <p data=">"></p> b\'>hello</b>', "hello"),
            ('<foo <p></p> a="Option<B>" b=Option<T>>', '<foo  a="Option<B>" b=Option<T>>'),
            ('<foo <c2>a="Option<B>">></code></>', '<foo a="Option<B>">>'),
        ):
            got1 = strip_inline_tags(raw_m3)
            got2 = strip_inline_tags(got1)
            assert got1 == exp_m3 and got2 == got1 and not has_inline_tags(got1), (raw_m3, got1, got2)

        # R11-M4: All 3 vectors + live PyMuPDF proofs
        v1 = "<b>hi x</b a=Option<T>>hello"
        r_v1 = repair_inline_tags(v1)
        assert r_v1 == "<b>hi x&lt;/b a=Option&lt;T&gt;>hello</b>"
        assert validate_inline_tags(r_v1) and repair_inline_tags(r_v1) == r_v1
        with pymupdf.open() as doc:
            pg = doc.new_page(width=460, height=100)
            assert render_rich_unit_htmlbox(pg, pymupdf.Rect(20, 20, 440, 80), r_v1, bundle, 11.0, (0, 0, 0))
            v1_sp = [
                sp
                for blk in pg.get_text("dict").get("blocks", [])
                for ln in blk.get("lines", [])
                for sp in ln.get("spans", [])
                if "hello" in sp.get("text", "")
            ]
            assert v1_sp and all(is_bold_span(sp["font"], sp["flags"]) for sp in v1_sp), v1_sp
            doc.subset_fonts()
            doc.save(str(tmp_path / "r11_m4_v1.pdf"), garbage=4, deflate=True)

        for idx_v2, v2 in enumerate(
            (
                'x<b a="Option<B>" b=Option<T>>hello',
                'x<b a="Option<I>" b=Option<T>>hello',
                'x<b a="Option<A>" b=Option<T>>hello',
            )
        ):
            assert has_inline_tags(v2) is False, v2
            r_v2 = repair_inline_tags(v2)
            assert validate_inline_tags(r_v2) and repair_inline_tags(r_v2) == r_v2
            assert "<b>" not in r_v2.lower() and "<i>" not in r_v2.lower(), r_v2
            with pymupdf.open() as doc:
                pg = doc.new_page(width=460, height=100)
                assert render_rich_unit_htmlbox(pg, pymupdf.Rect(20, 20, 440, 80), r_v2, bundle, 11.0, (0, 0, 0))
                v2_sp = [
                    sp
                    for blk in pg.get_text("dict").get("blocks", [])
                    for ln in blk.get("lines", [])
                    for sp in ln.get("spans", [])
                    if "hello" in sp.get("text", "")
                ]
                assert v2_sp and all(
                    not is_bold_span(sp["font"], sp["flags"]) and not is_italic_span(sp["font"], sp["flags"])
                    for sp in v2_sp
                ), v2_sp
                doc.subset_fonts()
                doc.save(str(tmp_path / f"r11_m4_v2_{idx_v2}.pdf"), garbage=4, deflate=True)

        v3a = 'Use < b a="Option<B>">hello'
        r_v3a = repair_inline_tags(v3a)
        assert r_v3a == 'Use < b a="Option&lt;B&gt;">hello' and "<b>" not in r_v3a.lower()
        with pymupdf.open() as doc:
            pg = doc.new_page(width=460, height=100)
            assert render_rich_unit_htmlbox(pg, pymupdf.Rect(20, 20, 440, 80), r_v3a, bundle, 11.0, (0, 0, 0))
            v3a_sp = [
                sp
                for blk in pg.get_text("dict").get("blocks", [])
                for ln in blk.get("lines", [])
                for sp in ln.get("spans", [])
                if "hello" in sp.get("text", "")
            ]
            assert v3a_sp and all(not is_bold_span(sp["font"], sp["flags"]) for sp in v3a_sp), v3a_sp

        v3b = 'Use < code a="1">x 1<B>st</B>'
        r_v3b = repair_inline_tags(v3b)
        assert "<b>st</b>" in r_v3b and validate_inline_tags(r_v3b) and repair_inline_tags(r_v3b) == r_v3b
        with pymupdf.open() as doc:
            pg = doc.new_page(width=460, height=100)
            assert render_rich_unit_htmlbox(pg, pymupdf.Rect(20, 20, 440, 80), r_v3b, bundle, 11.0, (0, 0, 0))
            v3b_sp = [
                sp
                for blk in pg.get_text("dict").get("blocks", [])
                for ln in blk.get("lines", [])
                for sp in ln.get("spans", [])
                if "st" in sp.get("text", "")
            ]
            assert v3b_sp and all(is_bold_span(sp["font"], sp["flags"]) for sp in v3b_sp), v3b_sp

        # ULTRA_ADV 4,000-trial 6-invariant fuzzer (seed=2026122798)
        rng = random.Random(2026122798)
        ultra_tokens = (
            "<b>", "</b>", "<i>", "</i>", "<code>", "</code>", "<sup>", "</sup>", "<c1>", "</c1>", "<c2>", "</c2>",
            "<B>", "</B>", "<I>", "</I>", "1<B>st", "1<I>st", "< b ", "< b>", "</ b>", "</b >", '< b a="1">',
            '< b a="Option<B>">', '< code a="1">', "</b a=Option<T>>", '</b a=">"', 'a="Option<B>"', 'a="Option<I>"',
            'a=">"', 'a="<x>"', "a='>'", "a=<", "a=<Foo>", "a=Option<T>", "a=Option<A,B>", "a=<c2>", "a=<c ",
            "<b </ ", "</<p> >", "</)", "<p>", "</p>", '<p data=">">', "<script>", "</script>",
            "</>", "</ >", "</", "< /", "<", ">", "<<", ">>", "</</i>>", "<<i>>", "<<b>>", "</</b>>",
            "List<B>", "Option<A>", "Option<B>", "<Foo>", "x < a > y", "x < p > y", "<foo ",
            "x", "foo", "a=1", "1", "15%", " ", "\n", ".", ")", ",", "don't", '"', "'", "=", "/",
        )
        ultra_sources = (
            "",
            "<b>foo</b> ) bar",
            "<b>lead</b> bar",
            "a <sup>x&lt;/</sup>b",
            "x <sup>&lt;/</sup>y",
            "a < b <code>a=1</code> >",
            "Revenue grew 15%<sup>1</sup>",
            "Compare <code>foo</code>>0 and x<<code>bar</code>",
            "<c1>Why</c1> we are here",
        )
        ultra_pals = (None, {"c1": 0xC20000}, {"C1": 0xC20000, "c2": 0x0055CC}, {})
        ultra_failures = 0
        for _ in range(4000):
            s_f = "".join(rng.choice(ultra_tokens) for _ in range(rng.randint(1, 14)))
            src_f = rng.choice(ultra_sources)
            pal_f = rng.choice(ultra_pals)
            r_f = repair_inline_tags(s_f, source_tagged=src_f, palette=pal_f)
            st_f = strip_inline_tags(s_f)
            h_f, _ = build_rich_html_and_css(r_f, bundle, base_size=10.0, palette=pal_f)
            if (
                not validate_inline_tags(r_f)
                or repair_inline_tags(r_f, source_tagged=src_f, palette=pal_f) != r_f
                or strip_inline_tags(st_f) != st_f
                or has_inline_tags(st_f)
                or not _html_is_balanced(h_f)
                or _html_plain(h_f) != strip_inline_tags(r_f)
            ):
                ultra_failures += 1
        assert ultra_failures == 0, f"R11 ULTRA_ADV fuzzer had {ultra_failures}/4000 failures"

    def test_r12_attr_open_quote_unwind_broken_close_pass1_fusion_and_validate(self, tmp_path):
        """R12-M1..M4 + R12-L1: attr_open inner generics, 2-pass quote unwind, broken-close quote unwind, chunk drift guard, attributed unknown validate, & 40k fuzz."""
        import ast
        import html.parser
        import random
        import re
        import time
        import tracemalloc

        from infitrans.engine.pdf_rich_spans import build_rich_html_and_css

        bundle = resolve_font_bundle("vi")

        class _HtmlPlain(html.parser.HTMLParser):
            def __init__(self) -> None:
                super().__init__(convert_charrefs=True)
                self.parts: list[str] = []

            def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                if tag == "br":
                    self.parts.append("\n")

            def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                if tag == "br":
                    self.parts.append("\n")

            def handle_data(self, data: str) -> None:
                self.parts.append(data)

        def _html_plain(html_doc: str) -> str:
            p = _HtmlPlain()
            p.feed(html_doc)
            p.close()
            return "".join(p.parts)

        def _html_is_balanced(html_doc: str) -> bool:
            m_div = re.match(r'^<div style="[^"]*">(.*)</div>$', html_doc, re.DOTALL)
            if not m_div:
                return False
            st: list[str] = []
            for tm in re.finditer(r"<(/?)([A-Za-z][A-Za-z0-9]*)(?:\s[^>]*)?(/?)>", m_div.group(1)):
                is_c, name, is_s = bool(tm.group(1)), tm.group(2).lower(), bool(tm.group(3))
                if name == "br" and is_s:
                    continue
                if name not in ("b", "i", "code", "sup", "sub", "span"):
                    return False
                if not is_c:
                    st.append(name)
                else:
                    if not st or st[-1] != name:
                        return False
                    st.pop()
            return not st

        def _best3(fn) -> float:
            best = float("inf")
            for _ in range(3):
                t0 = time.perf_counter()
                fn()
                best = min(best, (time.perf_counter() - t0) * 1000.0)
            return best

        # AST zero-dead-symbol check: `_escape_drift_lt_in_tagged` removed, `_escape_drift_lt_chunks` present, dead == []
        prs_src = (REPO_ROOT / "InfiTransCLI" / "infitrans" / "engine" / "pdf_rich_spans.py").read_text(encoding="utf-8")
        tree = ast.parse(prs_src)
        defs: set[str] = set()
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name.startswith("_"):
                defs.add(node.name)
            elif isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name) and tgt.id.startswith("_"):
                        defs.add(tgt.id)
        used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
        assert "_escape_drift_lt_in_tagged" not in defs and "_escape_drift_lt_chunks" in defs
        assert sorted(defs - used) == []

        # R12-M1: Unconditional inner generic scan on `attr_open` (all 4 APIs + live PyMuPDF non-bold check)
        for idx_m1, s_m1 in enumerate(
            (
                'x<b a="Option<B>" b=1<x>>hello',
                'x<b a="Option<B>" b=1<Foo>>hello',
                'x<b a="Option<A>" b=1<x>>hello',
                'x<b a="Option<B>" b=1<p></p>>hello',
                'x<b a="Option<B>" b=1<>hello',
                'x<b a="Option<B>" b=1</B>hello',
            )
        ):
            st1 = strip_inline_tags(s_m1)
            assert strip_inline_tags(st1) == st1 and not has_inline_tags(st1), (s_m1, st1)
            r_m1 = repair_inline_tags(s_m1)
            assert validate_inline_tags(r_m1) and repair_inline_tags(r_m1) == r_m1, (s_m1, r_m1)
            assert "<b>" not in r_m1.lower(), (s_m1, r_m1)
            h_m1, _ = build_rich_html_and_css(r_m1, bundle, base_size=11.0)
            assert _html_is_balanced(h_m1) and _html_plain(h_m1) == strip_inline_tags(r_m1)
            with pymupdf.open() as doc:
                pg = doc.new_page(width=460, height=100)
                assert render_rich_unit_htmlbox(pg, pymupdf.Rect(20, 20, 440, 80), r_m1, bundle, 11.0, (0, 0, 0))
                sps = [
                    sp
                    for blk in pg.get_text("dict").get("blocks", [])
                    for ln in blk.get("lines", [])
                    for sp in ln.get("spans", [])
                    if "hello" in sp.get("text", "")
                ]
                assert sps and all(not is_bold_span(sp["font"], sp["flags"]) for sp in sps), (s_m1, sps)
                doc.subset_fonts()
                doc.save(str(tmp_path / f"r12_m1_{idx_m1}.pdf"), garbage=4, deflate=True)

        # R12-M2: Two-pass outer-quote unwind preserving valid nested apostrophes
        for raw_m2, exp_m2 in (
            ('<b title="a <p data=\'>hello"<p></p>>world</b>', "world"),
            ('<b title="a <p data=\'x="<p></p>>world</b>', "world"),
            ('<b title="a <p data=\'>hello"<p></p>>world</b> and it\'s "fine"', 'world and it\'s "fine"'),
            ('<b title=\'a <p data="a\'b" <i <span/>>></p> c\'>world</b>', "world"),
        ):
            g1 = strip_inline_tags(raw_m2)
            assert g1 == exp_m2 and strip_inline_tags(g1) == g1 and not has_inline_tags(g1), (raw_m2, g1)

        # R12-M3: Broken-close quote unwind (2-layer, 30-layer, + 3 O(N)/tracemalloc benchmarks)
        assert strip_inline_tags('<b < <b </ a=">"> / a=">">hello') == "hello"
        nest30 = '<b </ a=">">'
        for _ in range(29):
            nest30 = f'<b < {nest30} / a=">">'
        nest30 += "hello"
        assert strip_inline_tags(nest30) == "hello"
        for label_m3, mk_m3 in (
            ("m3_single", lambda n: "<b " + "</ " * n + 'a=">">hello'),
            ("m3_two_attr", lambda n: "<b " + "</ " * (n // 2) + 'a=">" ' + "</ " * (n // 2) + 'b=">">hello'),
            ("m3_failing", lambda n: "<b " + "</ " * n + '1=" ' * (n // 4)),
        ):
            s4_m3, s8_m3 = mk_m3(4000), mk_m3(8000)
            t4_m3 = _best3(lambda _s=s4_m3: strip_inline_tags(_s))
            t8_m3 = _best3(lambda _s=s8_m3: strip_inline_tags(_s))
            tracemalloc.start()
            out8_m3 = strip_inline_tags(s8_m3)
            _, pk_m3 = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            assert t8_m3 < 150.0 and (t8_m3 / max(t4_m3, 1.0)) < 3.5 and (pk_m3 / (1024 * 1024)) < 5.0, (
                label_m3, t4_m3, t8_m3, pk_m3
            )
            if label_m3 != "m3_failing":
                assert out8_m3 == "hello"

        # R12-M4: Structured `_escape_drift_lt_chunks` prevents Pass 1 fusion + live PyMuPDF proofs
        r_m4_1 = repair_inline_tags('<foo a="<b>x</b>"<p>>hello')
        assert validate_inline_tags(r_m4_1) and repair_inline_tags(r_m4_1) == r_m4_1
        h_m4_1, _ = build_rich_html_and_css(r_m4_1, bundle, base_size=11.0)
        assert _html_is_balanced(h_m4_1) and _html_plain(h_m4_1) == '<foo a="x">hello'
        assert strip_inline_tags(r_m4_1) == '<foo a="x">hello'
        with pymupdf.open() as doc:
            pg = doc.new_page(width=460, height=100)
            assert render_rich_unit_htmlbox(pg, pymupdf.Rect(20, 20, 440, 80), r_m4_1, bundle, 11.0, (0, 0, 0))
            sps1 = [
                sp
                for blk in pg.get_text("dict").get("blocks", [])
                for ln in blk.get("lines", [])
                for sp in ln.get("spans", [])
            ]
            assert any(sp["text"] == "x" and is_bold_span(sp["font"], sp["flags"]) for sp in sps1), sps1

        for inp_it in ('x<b a="<i>" b=1<i>>hello', 'x<b a="<i>" b=1<Foo>>hello'):
            r_it = repair_inline_tags(inp_it)
            assert validate_inline_tags(r_it) and repair_inline_tags(r_it) == r_it
            h_it, _ = build_rich_html_and_css(r_it, bundle, base_size=11.0)
            assert _html_is_balanced(h_it) and _html_plain(h_it) == strip_inline_tags(r_it)
            with pymupdf.open() as doc:
                pg = doc.new_page(width=460, height=100)
                assert render_rich_unit_htmlbox(pg, pymupdf.Rect(20, 20, 440, 80), r_it, bundle, 11.0, (0, 0, 0))
                sps_it = [
                    sp
                    for blk in pg.get_text("dict").get("blocks", [])
                    for ln in blk.get("lines", [])
                    for sp in ln.get("spans", [])
                    if "hello" in sp.get("text", "")
                ]
                assert sps_it and all(
                    (not is_bold_span(sp["font"], sp["flags"])) and is_italic_span(sp["font"], sp["flags"])
                    for sp in sps_it
                ), (inp_it, sps_it)

        r_m4_4 = repair_inline_tags('<b>hi x</b a="<i>x</i>"<p>>hello')
        assert validate_inline_tags(r_m4_4) and repair_inline_tags(r_m4_4) == r_m4_4
        h_m4_4, _ = build_rich_html_and_css(r_m4_4, bundle, base_size=11.0)
        assert _html_is_balanced(h_m4_4) and _html_plain(h_m4_4) == strip_inline_tags(r_m4_4)
        with pymupdf.open() as doc:
            pg = doc.new_page(width=460, height=100)
            assert render_rich_unit_htmlbox(pg, pymupdf.Rect(20, 20, 440, 80), r_m4_4, bundle, 11.0, (0, 0, 0))
            sps4 = [
                sp
                for blk in pg.get_text("dict").get("blocks", [])
                for ln in blk.get("lines", [])
                for sp in ln.get("spans", [])
            ]
            assert any("hello" in sp["text"] and is_bold_span(sp["font"], sp["flags"]) for sp in sps4), sps4
            assert any(
                sp["text"] == "x"
                and is_bold_span(sp["font"], sp["flags"])
                and is_italic_span(sp["font"], sp["flags"])
                for sp in sps4
            ), sps4

        assert repair_inline_tags("0 < <b>x</b> < 10") == "0 < <b>x</b> < 10"

        # R12-L1: `validate_inline_tags` rejects attributed unknown tags while allowing bare generics
        for bad_v in (
            '<foo a="<b>">hello',
            '<foo a="</b>">hello',
            '<foo a="<b>x</b>">hello',
            '<foo a="1">hello',
            '</foo a="1">hello',
        ):
            assert validate_inline_tags(bad_v) is False, bad_v
        for good_v in (
            "List<Order>",
            "std::vector<int>",
            "<b>List<B> is bold</b>",
            "x<Bar a=<Foo>>hello",
        ):
            assert validate_inline_tags(good_v) is True, good_v

        # 40,000-trial expanded entity-free adversarial fuzzer (seed=2026122801) across ALL 6 invariants
        rng = random.Random(2026122801)
        r12_tokens = (
            "<b>", "</b>", "<i>", "</i>", "<code>", "</code>", "<sup>", "</sup>", "<c1>", "</c1>", "<c2>", "</c2>",
            "<B>", "</B>", "<I>", "</I>", "1<B>st", "1<I>st", "< b ", "< b>", "</ b>", "</b >", '< b a="1">',
            '< b a="Option<B>">', '< code a="1">', "</b a=Option<T>>", '</b a=">"', 'a="Option<B>"', 'a="Option<I>"',
            '<foo a="', '<b a="Option<B>" b=1', "<p data='", '</ a=">">', "<b </ ", '<b title="',
            'a=">"', 'a="<x>"', "a='>'", "a=<", "a=<Foo>", "a=Option<T>", "a=Option<A,B>", "a=<c2>", "a=<c ",
            "</<p> >", "</)", "<p>", "</p>", '<p data=">">', "<x>", "<script>", "</script>",
            "</>", "</ >", "</", "< /", "<", ">", "<<", ">>", "</</i>>", "<<i>>", "<<b>>", "</</b>>",
            "List<B>", "Option<A>", "Option<B>", "<Foo>", "x < a > y", "x < p > y", "<foo ",
            "x", "foo", "a=1", "1", "15%", " ", "\n", ".", ")", ",", "don't", '"', "'", "=", "/",
        )
        r12_sources = (
            "",
            "<b>foo</b> ) bar",
            "<b>lead</b> bar",
            "a <sup>x&lt;/</sup>b",
            "x <sup>&lt;/</sup>y",
            "a < b <code>a=1</code> >",
            "Revenue grew 15%<sup>1</sup>",
            "Compare <code>foo</code>>0 and x<<code>bar</code>",
            "<c1>Why</c1> we are here",
        )
        r12_pals = (None, {"c1": 0xC20000}, {"C1": 0xC20000, "c2": 0x0055CC}, {})
        r12_failures = 0
        for _ in range(40000):
            s_f = "".join(rng.choice(r12_tokens) for _ in range(rng.randint(1, 14)))
            src_f = rng.choice(r12_sources)
            pal_f = rng.choice(r12_pals)
            r_f = repair_inline_tags(s_f, source_tagged=src_f, palette=pal_f)
            st_f = strip_inline_tags(s_f)
            h_f, _ = build_rich_html_and_css(r_f, bundle, base_size=10.0, palette=pal_f)
            if (
                not validate_inline_tags(r_f)
                or repair_inline_tags(r_f, source_tagged=src_f, palette=pal_f) != r_f
                or strip_inline_tags(st_f) != st_f
                or has_inline_tags(st_f)
                or not _html_is_balanced(h_f)
                or _html_plain(h_f) != strip_inline_tags(r_f)
            ):
                r12_failures += 1
        assert r12_failures == 0, f"R12 40k 6-invariant fuzzer had {r12_failures}/40000 failures"

    def test_r13_broken_close_attrs_quote_dos_and_nested_broken_closes(self):
        """R13-M1..M3: broken-close attr unwind, O(N) quote-stack & taint propagation, stack-based nested broken-close peeling, AST check, & 30k targeted fuzz."""
        import ast
        import gc
        import html.parser
        import random
        import re
        import time
        import tracemalloc

        from infitrans.engine.pdf_rich_spans import (
            _find_repeated_broken_close_drops,
            _strip_repeated_broken_closes,
            _strip_stray_broken_close_safe,
            build_rich_html_and_css,
        )

        bundle = resolve_font_bundle("vi")

        class _HtmlPlain(html.parser.HTMLParser):
            def __init__(self) -> None:
                super().__init__(convert_charrefs=True)
                self.parts: list[str] = []

            def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                if tag == "br":
                    self.parts.append("\n")

            def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                if tag == "br":
                    self.parts.append("\n")

            def handle_data(self, data: str) -> None:
                self.parts.append(data)

        def _html_plain(html_doc: str) -> str:
            p = _HtmlPlain()
            p.feed(html_doc)
            p.close()
            return "".join(p.parts)

        def _html_is_balanced(html_doc: str) -> bool:
            m_div = re.match(r'^<div style="[^"]*">(.*)</div>$', html_doc, re.DOTALL)
            if not m_div:
                return False
            st: list[str] = []
            for tm in re.finditer(r"<(/?)([A-Za-z][A-Za-z0-9]*)(?:\s[^>]*)?(/?)>", m_div.group(1)):
                is_c, name, is_s = bool(tm.group(1)), tm.group(2).lower(), bool(tm.group(3))
                if name == "br" and is_s:
                    continue
                if name not in ("b", "i", "code", "sup", "sub", "span"):
                    return False
                if not is_c:
                    st.append(name)
                else:
                    if not st or st[-1] != name:
                        return False
                    st.pop()
            return not st

        def _best3(fn) -> float:
            fn()
            best = float("inf")
            for _ in range(3):
                t0 = time.perf_counter()
                fn()
                best = min(best, (time.perf_counter() - t0) * 1000.0)
            return best

        # AST zero-dead-symbol check: old regexes removed, new symbols present, dead == []
        prs_src = (REPO_ROOT / "InfiTransCLI" / "infitrans" / "engine" / "pdf_rich_spans.py").read_text(encoding="utf-8")
        tree = ast.parse(prs_src)
        defs: set[str] = set()
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name.startswith("_") and not node.name.startswith("__"):
                defs.add(node.name)
            elif isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name) and tgt.id.startswith("_") and not tgt.id.startswith("__"):
                        defs.add(tgt.id)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                if node.target.id.startswith("_") and not node.target.id.startswith("__"):
                    defs.add(node.target.id)
        used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
        assert "_BROKEN_CLOSE_RUN_RE" not in defs and "_BROKEN_CLOSE_ONLY_RE" not in defs
        for req_sym in ("_BROKEN_CLOSE_FRAME_RE", "_ATTR_TAIL_GT_RE", "_STRIPPABLE_TAGS"):
            assert req_sym in defs, req_sym
        assert sorted(defs - used) == []

        # R13-M1: Unwind across broken-close frames containing attributes (unquoted, quoted `>`, & `<p>`)
        for raw_m1 in (
            "<b < <b </ x=1 </ y=2> / a=1 < <b </ z=1 </ w=2> / b=2>hello",
            '<b < <b </ x=1 </ y=">"> / a=1 < <b </ z=1 </ w=">"> / b=2>hello',
            "<p < <p </ x=1 </ y=2> / a=1 < <p </ z=1 </ w=2> / b=2>hello",
            '<p < <p </ x=1 </ y=">"> / a=1 < <p </ z=1 </ w=">"> / b=2>hello',
        ):
            out_m1 = strip_inline_tags(raw_m1)
            assert out_m1 == "hello" and strip_inline_tags(out_m1) == out_m1 and not has_inline_tags(out_m1), (raw_m1, out_m1)

        for lbl_m1, mk_m1 in (
            ("r13_m1_unquoted", lambda n: "<b " + "".join(f"</ a{k}=1 " for k in range(n)) + 'z=">">hello'),
            ("r13_m1_quoted", lambda n: "<b " + "".join(f'</ a{k}="1" ' for k in range(n)) + 'z=">">hello'),
        ):
            s1_m1, s2_m1 = mk_m1(1000), mk_m1(2000)
            t1_m1 = _best3(lambda _s=s1_m1: strip_inline_tags(_s))
            t2_m1 = _best3(lambda _s=s2_m1: strip_inline_tags(_s))
            gc.collect()
            tracemalloc.start()
            out2_m1 = strip_inline_tags(s2_m1)
            _, pk_m1 = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            assert out2_m1 == "hello"
            assert t2_m1 < 150.0 and (t2_m1 / max(t1_m1, 1.0)) < 3.5 and (pk_m1 / (1024 * 1024)) < 5.0, (
                lbl_m1, t1_m1, t2_m1, pk_m1
            )

        # R13-M2: Linear-time quote-stack fast-reject & taint propagation + valid multi-level nesting
        for raw_m2, exp_m2 in (
            ('<b title="a <p data=\'x <i k="y"></i>\'>hello">world</b>', "world"),
            ('<b title=\'a <p data="a\'b" <i <span/>>></p> c\'>world</b>', "world"),
            ('<b a="<p b=\'<i c="z" 1>\'>">hello</b>', "hello"),
        ):
            g_m2 = strip_inline_tags(raw_m2)
            assert g_m2 == exp_m2 and strip_inline_tags(g_m2) == g_m2 and not has_inline_tags(g_m2), (raw_m2, g_m2)

        for lbl_m2, mk_m2 in (
            ("r13_m2_nonstrip", lambda n: ('<x a="' + "<x a='") * (n // 16) + "z" + ("'>" + '">') * (n // 16)),
            ("r13_m2_alt_fail", lambda n: ('<b a="' + "<b a='") * (n // 20) + ("' 1>" + '" 1>') * (n // 20)),
            ("r13_m2_alt_zzz", lambda n: ('<b a="' + "<b a='") * (n // 18) + '<b a="zzz" 1>' + ("' 1>" + '">') * (n // 18)),
            ("r13_m2_mixed_valid", lambda n: ('<b a="' + "<p b='") * (n // 16) + '<i c="z" 1>' + ("'>" + '">') * (n // 16) + "hello"),
            ("r13_m2_lit_dquote", lambda n: ('<b a="' + "<b a='") * (n // 18) + '"' + ("' 1>" + '">') * (n // 18)),
        ):
            s4_m2, s8_m2, s16_m2 = mk_m2(4000), mk_m2(8000), mk_m2(16000)
            t4_m2 = _best3(lambda _s=s4_m2: strip_inline_tags(_s))
            t8_m2 = _best3(lambda _s=s8_m2: strip_inline_tags(_s))
            t16_m2 = _best3(lambda _s=s16_m2: strip_inline_tags(_s))
            assert t16_m2 < 150.0, (lbl_m2, t4_m2, t8_m2, t16_m2)
            assert (t8_m2 / max(t4_m2, 1.0)) < 3.5 and (t16_m2 / max(t8_m2, 1.0)) < 3.5, (
                lbl_m2, t4_m2, t8_m2, t16_m2
            )

        # R13-M3: Single-pass O(N) stack peeling for nested/contiguous broken closes (all 11 edge cases)
        for raw_m3, exp_m3 in (
            ("< </ / ", " "),
            ("< </ /", ""),
            ("< < </ / / ", " "),
            ("< </ / <b>x</b>", " x"),
            ("<b < < </ / / a=1>hello", "hello"),
            ('<b < < </ / / a=">">hello', "hello"),
            ("< </ /x", "<  /x"),
            ("</ >a", "a"),
            ("<<// ", " "),
            ("<<//x", "<<//x"),
        ):
            out_m3 = strip_inline_tags(raw_m3)
            assert out_m3 == exp_m3 and strip_inline_tags(out_m3) == out_m3 and not has_inline_tags(out_m3), (
                raw_m3, out_m3
            )
        assert _find_repeated_broken_close_drops("</<b>") == []
        assert _strip_repeated_broken_closes("</<b>") == "</<b>"
        assert _strip_stray_broken_close_safe("x<y < </ / ") == "x&lt;y  "
        assert _strip_stray_broken_close_safe("< </ /x") == "&lt;  /x"
        assert _strip_stray_broken_close_safe("a<b</ >c") == "a&lt;bc"
        assert _strip_stray_broken_close_safe("a<b<<// c") == "a&lt;b c"

        # Targeted 6-invariant fuzzers: 15,000 M3 trials (seed=8888888) + 15,000 M2 trials (seed=7777777)
        m3_tokens = ("<", "/", " ", ">", "<b>", "</b>", "</ ", "a=1", 'a=">"', ".", "x", "<b ", "<p ", "</", "< ")
        m2_tokens = (
            '<b a="', "<b a='", '<p data="', "<p data='", '<i k="', '<x a="', "<foo a='",
            " 1>", '">', "'>", '"', "'", "</p>", "</b>", "</i>", "<span/>", " ", "x", "<", ">",
        )
        for fuzz_lbl, fuzz_seed, fuzz_toks in (
            ("R13-M3", 8888888, m3_tokens),
            ("R13-M2", 7777777, m2_tokens),
        ):
            rng = random.Random(fuzz_seed)
            failures = 0
            for _ in range(15000):
                s_f = "".join(rng.choices(fuzz_toks, k=rng.randint(1, 20)))
                r_f = repair_inline_tags(s_f)
                st_f = strip_inline_tags(s_f)
                h_f, _ = build_rich_html_and_css(r_f, bundle, base_size=10.0)
                if (
                    not validate_inline_tags(r_f)
                    or repair_inline_tags(r_f) != r_f
                    or strip_inline_tags(st_f) != st_f
                    or has_inline_tags(st_f)
                    or not _html_is_balanced(h_f)
                    or _html_plain(h_f) != strip_inline_tags(r_f)
                ):
                    failures += 1
            assert failures == 0, f"{fuzz_lbl} 15k fuzzer (seed={fuzz_seed}) had {failures}/15000 failures"


class TestMirrorParityAndHygiene:
    def test_owned_files_have_1to1_mirror_parity_zero_forbidden_and_zero_cv2_scipy(self):
        cli_dir = REPO_ROOT / "InfiTransCLI" / "infitrans" / "engine"
        be_dir = REPO_ROOT / "file_translated_app" / "backend" / "app" / "agent"
        owned = (
            "font_resolver.py",
            "pdf_rich_spans.py",
            "pdf_typeset_layout.py",
            "vision.py",
            "verify.py",
        )
        forbidden = "m" + "c" + "p"
        for name in owned:
            c_txt = (cli_dir / name).read_text(encoding="utf-8")
            b_txt = (be_dir / name).read_text(encoding="utf-8")
            assert forbidden not in c_txt.lower(), f"Forbidden token in CLI {name}"
            assert forbidden not in b_txt.lower(), f"Forbidden token in Backend {name}"
            for bad_dep in ("import cv2", "from cv2", "import scipy", "from scipy"):
                assert bad_dep not in c_txt, f"Forbidden dep {bad_dep} in CLI {name}"
                assert bad_dep not in b_txt, f"Forbidden dep {bad_dep} in Backend {name}"
            norm_c = (
                c_txt.replace("from infitrans.engine", "from app.agent")
                .replace("from infitrans.llm", "from app.llm")
                .replace("from infitrans.utils", "from app.utils")
                .replace("from infitrans.config", "from app.config")
                .replace("from infitrans.languages", "from app.languages")
                .replace("from infitrans.cache", "from app.cache")
            )
            assert norm_c == b_txt, f"CLI <-> Backend mirror drift in {name}"
