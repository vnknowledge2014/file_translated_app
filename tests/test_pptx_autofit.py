"""Tests for Phase 2 PPTX DrawingML shape auto-fit in reconstructor/pptx.py."""

from __future__ import annotations

import xml.etree.ElementTree as ET
import zipfile

from pptx import Presentation
from pptx.util import Inches, Pt

from infitrans.engine.reconstructor._ooxml import NS
from infitrans.engine.reconstructor.pptx import reconstruct_pptx


def _make_pptx(path, shapes_spec):
    prs = Presentation()
    blank = prs.slide_layouts[6]
    slide = prs.slides.add_slide(blank)
    for left_in, top_in, w_in, h_in, text, pt_size, word_wrap in shapes_spec:
        tb = slide.shapes.add_textbox(
            Inches(left_in), Inches(top_in), Inches(w_in), Inches(h_in)
        )
        tf = tb.text_frame
        tf.word_wrap = word_wrap
        p = tf.paragraphs[0]
        run = p.add_run()
        run.text = text
        run.font.size = Pt(pt_size)
    prs.save(str(path))


class TestPptxShapeAutofit:
    def test_wrap_none_moderate_overflow_scales_font_size_down(self, tmp_path):
        src = tmp_path / "src.pptx"
        out = tmp_path / "out.pptx"
        # 2.2 inch wide (~158pt), 0.35 inch tall (~25pt, 1-line strip), wrap=False, 16pt
        _make_pptx(
            src,
            [
                (0.5, 0.5, 2.2, 0.35, "不朽の要塞", 16, False),
                (0.5, 1.5, 0.7, 0.35, "Netflix", 12, False),  # unchanged English!
            ],
        )

        reconstruct_pptx(
            str(src),
            [{"text": "不朽の要塞", "translated_text": "Pháo đài bất khả xâm phạm"}],
            str(out),
        )

        prs_out = Presentation(str(out))
        slide = prs_out.slides[0]
        translated_run = slide.shapes[0].text_frame.paragraphs[0].runs[0]
        unchanged_run = slide.shapes[1].text_frame.paragraphs[0].runs[0]

        assert translated_run.text == "Pháo đài bất khả xâm phạm"
        assert translated_run.font.size.pt < 15.0
        assert translated_run.font.size.pt >= 6.5
        # Unchanged "Netflix" shape must NOT be shrunk!
        assert round(unchanged_run.font.size.pt, 1) == 12.0

    def test_wrap_none_extreme_overflow_in_tall_box_enables_wrap_and_norm_autofit(
        self, tmp_path
    ):
        src = tmp_path / "tall.pptx"
        out = tmp_path / "tall_out.pptx"
        # Narrow 1.6 inch wide (~115pt), tall 1.2 inch high (~86pt), wrap=False, 16pt
        _make_pptx(
            src,
            [(0.5, 0.5, 1.6, 1.2, "概要", 16, False)],
        )

        reconstruct_pptx(
            str(src),
            [
                {
                    "text": "概要",
                    "translated_text": "Tổng quan kiến trúc bảo mật hạ tầng hệ thống viễn thông toàn cầu",
                }
            ],
            str(out),
        )

        with zipfile.ZipFile(out) as zf:
            root = ET.fromstring(zf.read("ppt/slides/slide1.xml"))
        a_ns = f"{{{NS['a']}}}"
        body_pr = root.find(f".//{a_ns}bodyPr")
        assert body_pr is not None
        assert body_pr.get("wrap") == "square"
        assert body_pr.find(f"{a_ns}normAutofit") is not None

    def test_wrapped_box_vertical_overflow_scales_font_and_adds_autofit(self, tmp_path):
        src = tmp_path / "card.pptx"
        out = tmp_path / "card_out.pptx"
        # Card 2.5" x 0.8" (~180pt x 57pt), wrap=True, 14pt
        _make_pptx(
            src,
            [(0.5, 0.5, 2.5, 0.8, "カーネル脆弱性の自動検出と修正", 14, True)],
        )

        reconstruct_pptx(
            str(src),
            [
                {
                    "text": "カーネル脆弱性の自動検出と修正",
                    "translated_text": (
                        "Tự động phát hiện, phân tích nguyên nhân gốc rễ và vá lỗ hổng "
                        "bảo mật trong nhân hệ điều hành bằng tác tử trí tuệ nhân tạo"
                    ),
                }
            ],
            str(out),
        )

        prs_out = Presentation(str(out))
        run = prs_out.slides[0].shapes[0].text_frame.paragraphs[0].runs[0]
        assert run.font.size.pt < 13.5
        assert run.font.size.pt >= 6.5

    def test_wrap_none_hero_callout_with_fixed_spcpts_has_zero_overflow(self, tmp_path):
        """Reproduces FreeBSD Slide 5 sp[8]: 80.8x52.8pt box, 47.84pt bold, 52pt spcPts, WE -> CHÚNG TA."""
        from infitrans.engine.reconstructor.pptx import _measure_txbody

        src = tmp_path / "hero.pptx"
        out = tmp_path / "hero_out.pptx"
        prs = Presentation()
        slide = prs.slides.add_slide(prs.slide_layouts[6])
        tb = slide.shapes.add_textbox(0, 0, 1209644, 761999)
        tf = tb.text_frame
        tf.word_wrap = False
        p = tf.paragraphs[0]
        p.line_spacing = Pt(52)
        run = p.add_run()
        run.text = "WE"
        run.font.size = Pt(47.84)
        run.font.bold = True
        prs.save(str(src))

        reconstruct_pptx(
            str(src),
            [{"text": "WE", "translated_text": "CHÚNG TA"}],
            str(out),
        )

        with zipfile.ZipFile(out) as zf:
            root = ET.fromstring(zf.read("ppt/slides/slide1.xml"))
        p_ns = f"{{{NS['p']}}}"
        a_ns = f"{{{NS['a']}}}"
        tx_body = root.find(f".//{p_ns}txBody")
        body_pr = tx_body.find(f"{a_ns}bodyPr")
        avail_w = (1209644 - 2 * 91440) / 12700.0
        avail_h = (761999 - 2 * 45720) / 12700.0
        max_line_w, wrapped_h, _, max_word_w = _measure_txbody(tx_body, avail_w)

        if body_pr.get("wrap") == "square":
            assert max_word_w <= avail_w * 1.01
            assert wrapped_h <= avail_h * 1.01
        else:
            assert max_line_w <= avail_w * 1.01

        spc_pts = tx_body.find(f".//{a_ns}lnSpc/{a_ns}spcPts")
        assert spc_pts is not None
        assert int(spc_pts.get("val", "5200")) < 3500

    def test_placeholder_shape_inherits_bounds_from_slide_layout(self, tmp_path):
        """A slide placeholder lacking local <a:ext> inherits (cx, cy) from its slideLayout."""
        src = tmp_path / "ph.pptx"
        out = tmp_path / "ph_out.pptx"
        prs = Presentation()
        layout = prs.slide_layouts[1]
        # Shrink layout title placeholder to a narrow 2.0" x 0.45" box
        layout.placeholders[0].width = Inches(2.0)
        layout.placeholders[0].height = Inches(0.45)
        slide = prs.slides.add_slide(layout)
        title_ph = slide.shapes.title
        p = title_ph.text_frame.paragraphs[0]
        r = p.add_run()
        r.text = "見出し"
        r.font.size = Pt(28)
        prs.save(str(src))

        # Confirm slide1.xml placeholder has no local <a:ext>
        with zipfile.ZipFile(src) as zf:
            s_root = ET.fromstring(zf.read("ppt/slides/slide1.xml"))
        assert s_root.find(f".//{{{NS['a']}}}ext") is None

        reconstruct_pptx(
            str(src),
            [
                {
                    "text": "見出し",
                    "translated_text": "Tiêu đề báo cáo phân tích bảo mật hệ thống nhân",
                }
            ],
            str(out),
        )

        prs_out = Presentation(str(out))
        out_run = prs_out.slides[0].shapes.title.text_frame.paragraphs[0].runs[0]
        assert out_run.font.size.pt < 22.0
        assert out_run.font.size.pt >= 6.5

    def test_micro_borderless_textbox_expands_cx_into_unobstructed_space(self, tmp_path):
        """Reproduces FreeBSD Slide 4 sp[20]/sp[25]: 30.7pt wide '1年後' -> 'Sau 1 năm'."""
        src = tmp_path / "micro.pptx"
        out = tmp_path / "micro_out.pptx"
        _make_pptx(
            src,
            [
                (1.0, 2.0, 0.42, 0.25, "1年後", 10, False),
                (5.0, 2.0, 0.30, 0.25, "x4", 10, False),
            ],
        )

        reconstruct_pptx(
            str(src),
            [{"text": "1年後", "translated_text": "Sau 1 năm"}],
            str(out),
        )

        prs_out = Presentation(str(out))
        s0 = prs_out.slides[0].shapes[0]
        s1 = prs_out.slides[0].shapes[1]
        assert s0.width > Inches(0.42)
        assert s0.left + s0.width < s1.left
