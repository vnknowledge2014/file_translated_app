"""Comprehensive tests for cross-format auto-fit upgrades, SVG/HTML, and embedded-image hooks."""

from __future__ import annotations

import io
import sys
import types
import xml.etree.ElementTree as ET
import zipfile

import openpyxl
import pytest
from docx import Document
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import qn
from docx.shared import Pt
from lxml import etree as lxml_et
from pptx import Presentation
from pptx.util import Inches, Pt as PptxPt

from infitrans.engine import extractor as extractor_mod
from infitrans.engine.reconstructor import (
    reconstruct_document,
    reconstruct_docx,
    reconstruct_epub,
    reconstruct_html,
    reconstruct_plaintext,
    reconstruct_pptx,
    reconstruct_xlsx,
)
from infitrans.engine.reconstructor import xlsx as xlsx_mod
from infitrans.engine.reconstructor._ooxml import NS
from infitrans.engine.reconstructor.docx import _resolve_font_for_text
from infitrans.engine.reconstructor.epub import (
    EPUB_MIMETYPE_BYTES,
    _append_safe_font_fallbacks,
)
from infitrans.engine.reconstructor.html import extract_html
from infitrans.engine.reconstructor.svg import extract_svg
from infitrans.utils.file_detect import detect_file_type, get_supported_types, verify_file_signature
from infitrans.utils.safe_xml import UnsafeXMLError

FAKE_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82"
)
FAKE_PNG_TRANSLATED = FAKE_PNG + b"TRANSLATED"


@pytest.fixture
def fake_raster_universal(monkeypatch):
    """Spy on `infitrans.engine.raster_universal.translate_raster_bytes` with real signature."""
    calls: list[dict] = []
    mod = types.ModuleType("infitrans.engine.raster_universal")

    def _translate_raster_bytes(
        data: bytes,
        *,
        translate_fn,
        source_lang: str,
        target_lang: str,
        layout_mode: str = "publish",
        is_embedded: bool = False,
    ):
        calls.append(
            {
                "data": data,
                "translate_fn": translate_fn,
                "source_lang": source_lang,
                "target_lang": target_lang,
                "layout_mode": layout_mode,
                "is_embedded": is_embedded,
            }
        )
        return FAKE_PNG_TRANSLATED, {"pim_outside_text_mask": 100.0}

    mod.translate_raster_bytes = _translate_raster_bytes
    monkeypatch.setitem(sys.modules, "infitrans.engine.raster_universal", mod)
    import infitrans.engine as eng_pkg

    monkeypatch.setattr(eng_pkg, "raster_universal", mod, raising=False)
    return calls


# ── 1. DOCX Upgrades ──────────────────────────────────────────────────────────


class TestDocxCrossFormatUpgrades:
    def test_exact_row_height_relaxed_to_atleast_and_strict_mode_expands_val(self, tmp_path):
        src = tmp_path / "exact.docx"
        out_relaxed = tmp_path / "exact_relaxed.docx"
        out_strict = tmp_path / "exact_strict.docx"

        doc = Document()
        tbl = doc.add_table(rows=1, cols=1)
        tbl.cell(0, 0).text = "短いテキスト"
        # Set narrow col width (1.2 inches = 1728 dxa) & exact row height 14pt (280 dxa)
        tcPr = tbl.cell(0, 0)._tc.get_or_add_tcPr()
        tcW = tcPr.find(qn("w:tcW"))
        if tcW is None:
            tcW = OxmlElement("w:tcW")
            tcPr.append(tcW)
        tcW.set(qn("w:w"), "1728")
        tcW.set(qn("w:type"), "dxa")

        trPr = tbl.rows[0]._tr.get_or_add_trPr()
        trH = OxmlElement("w:trHeight")
        trH.set(qn("w:val"), "280")
        trH.set(qn("w:hRule"), "exact")
        trPr.append(trH)
        doc.save(src)

        segs = [
            {
                "text": "短いテキスト",
                "translated_text": "Đây là một đoạn văn bản rất dài cần tự động xuống nhiều dòng trong ô bảng hẹp này",
            }
        ]
        reconstruct_docx(str(src), segs, str(out_relaxed), target_lang="vi", strict_layout=False)
        reconstruct_docx(str(src), segs, str(out_strict), target_lang="vi", strict_layout=True)

        w_ns = f"{{{NS['w']}}}"
        with zipfile.ZipFile(out_relaxed) as zf:
            r_root = ET.fromstring(zf.read("word/document.xml"))
        trh_rel = r_root.find(f".//{w_ns}trHeight")
        assert trh_rel is not None
        assert trh_rel.get(f"{w_ns}hRule") == "atLeast"

        with zipfile.ZipFile(out_strict) as zf:
            s_root = ET.fromstring(zf.read("word/document.xml"))
        trh_str = s_root.find(f".//{w_ns}trHeight")
        assert trh_str is not None
        assert trh_str.get(f"{w_ns}hRule") == "exact"
        assert int(trh_str.get(f"{w_ns}val", "0")) > 280

    def test_fixed_layout_narrow_cell_guards_mid_word_break_floor_072(self, tmp_path):
        src = tmp_path / "fixed.docx"
        out = tmp_path / "fixed_out.docx"

        doc = Document()
        tbl = doc.add_table(rows=1, cols=1)
        tblPr = tbl._tbl.tblPr
        tblLayout = OxmlElement("w:tblLayout")
        tblLayout.set(qn("w:type"), "fixed")
        tblPr.append(tblLayout)

        # Very narrow cell: 640 dxa (~32pt)
        tc = tbl.cell(0, 0)
        p = tc.paragraphs[0]
        run = p.add_run("識別子")
        run.font.size = Pt(12)
        tcPr = tc._tc.get_or_add_tcPr()
        tcW = tcPr.find(qn("w:tcW"))
        if tcW is None:
            tcW = OxmlElement("w:tcW")
            tcPr.append(tcW)
        tcW.set(qn("w:w"), "640")
        tcW.set(qn("w:type"), "dxa")
        doc.save(src)

        reconstruct_docx(
            str(src),
            [{"text": "識別子", "translated_text": "Supercalifragilistic"}],
            str(out),
            target_lang="en",
        )

        w_ns = f"{{{NS['w']}}}"
        with zipfile.ZipFile(out) as zf:
            root = ET.fromstring(zf.read("word/document.xml"))
        sz = root.find(f".//{w_ns}tc//{w_ns}rPr/{w_ns}sz")
        assert sz is not None
        new_pt = int(sz.get(f"{w_ns}val")) / 2.0
        assert new_pt < 12.0
        # Strict floor >= 0.72 * 12pt = 8.64pt (half-pt rounded >= 8.5pt)
        assert new_pt >= 8.5

    def test_drawingml_and_vml_textboxes_autofit(self, tmp_path):
        src = tmp_path / "txbx.docx"
        out = tmp_path / "txbx_out.docx"

        doc = Document()
        dml_xml = (
            '<w:p xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
            ' xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"'
            ' xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
            ' xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape"'
            ' xmlns:v="urn:schemas-microsoft-com:vml">'
            '  <w:r><w:drawing>'
            '    <wp:anchor><wp:extent cx="914400" cy="304800"/>'
            '      <a:graphic><a:graphicData uri="http://schemas.microsoft.com/office/word/2010/wordprocessingShape">'
            '        <wps:wsp>'
            '          <wps:txbx><w:txbxContent><w:p><w:r>'
            '            <w:rPr><w:sz w:val="24"/></w:rPr>'
            '            <w:t>見出し</w:t>'
            '          </w:r></w:p></w:txbxContent></wps:txbx>'
            '          <wps:bodyPr lIns="91440" rIns="91440" tIns="45720" bIns="45720"><a:noAutofit/></wps:bodyPr>'
            '        </wps:wsp>'
            '      </a:graphicData></a:graphic>'
            '    </wp:anchor>'
            '  </w:drawing></w:r>'
            '  <w:r><w:pict>'
            '    <v:shape id="v1" style="width:72pt;height:22pt">'
            '      <v:textbox><w:txbxContent><w:p><w:r>'
            '        <w:rPr><w:sz w:val="24"/></w:rPr>'
            '        <w:t>ラベル</w:t>'
            '      </w:r></w:p></w:txbxContent></v:textbox>'
            '    </v:shape>'
            '  </w:pict></w:r>'
            '</w:p>'
        )
        doc._body._body.append(parse_xml(dml_xml))
        doc.save(src)

        reconstruct_docx(
            str(src),
            [
                {"text": "見出し", "translated_text": "Tiêu đề dài vượt khung vẽ DrawingML rất nhiều"},
                {"text": "ラベル", "translated_text": "Nhãn dài vượt quá hộp VML cổ điển"},
            ],
            str(out),
            target_lang="vi",
        )

        w_ns = f"{{{NS['w']}}}"
        a_ns = f"{{{NS['a']}}}"
        wps_ns = "{http://schemas.microsoft.com/office/word/2010/wordprocessingShape}"
        with zipfile.ZipFile(out) as zf:
            root = ET.fromstring(zf.read("word/document.xml"))
        # DrawingML textbox has <a:normAutofit/> and scaled <w:sz>
        norm = root.find(f".//{wps_ns}bodyPr/{a_ns}normAutofit")
        assert norm is not None
        sz_vals = [int(el.get(f"{w_ns}val")) for el in root.findall(f".//{w_ns}txbxContent//{w_ns}sz")]
        assert len(sz_vals) == 2
        assert all(v < 24 for v in sz_vals)

    def test_glyph_coverage_check_and_fallback(self, monkeypatch):
        # Static map fallback when font file not installed locally
        monkeypatch.setattr(
            "infitrans.engine.reconstructor.docx._cached_font_codepoints",
            lambda _name: None,
        )
        assert _resolve_font_for_text("Bebas Neue", "Trợ cấp", "vi") == "Arial"
        assert _resolve_font_for_text("Share Tech Mono", "Định dạng", "vi") == "Courier New"

        # Live cmap check: pretend font lacks Cyrillic 'Я' (0x042F) -> falls back to bucket safe font
        monkeypatch.setattr(
            "infitrans.engine.reconstructor.docx._cached_font_codepoints",
            lambda _name: frozenset(range(32, 127)),
        )
        assert _resolve_font_for_text("CustomDisplaySerif", "Привет", "ru") == "Times New Roman"
        # When cmap covers text, return None (keep original font!)
        monkeypatch.setattr(
            "infitrans.engine.reconstructor.docx._cached_font_codepoints",
            lambda _name: frozenset(range(32, 0x0500)),
        )
        assert _resolve_font_for_text("FullUnicodeFont", "Привет", "ru") is None

    def test_opt_in_embedded_image_hook(self, tmp_path, fake_raster_universal):
        src = tmp_path / "img.docx"
        out_off = tmp_path / "img_off.docx"
        out_on = tmp_path / "img_on.docx"

        doc = Document()
        doc.add_paragraph("説明")
        doc.add_picture(io.BytesIO(FAKE_PNG))
        doc.save(src)

        segs = [{"text": "説明", "translated_text": "Mô tả"}]
        stub_fn = lambda _img, _blocks, _s, _t: {}  # noqa: E731
        reconstruct_docx(
            str(src),
            segs,
            str(out_off),
            target_lang="vi",
            translate_embedded_images=False,
            image_translate_fn=stub_fn,
        )
        assert fake_raster_universal == []

        reconstruct_docx(
            str(src),
            segs,
            str(out_on),
            target_lang="vi",
            source_lang="ja",
            translate_embedded_images=True,
            image_translate_fn=stub_fn,
        )
        assert len(fake_raster_universal) == 1
        assert fake_raster_universal[0]["is_embedded"] is True
        assert fake_raster_universal[0]["source_lang"] == "ja"
        assert fake_raster_universal[0]["target_lang"] == "vi"
        assert fake_raster_universal[0]["translate_fn"] is stub_fn
        with zipfile.ZipFile(out_on) as zf:
            media = [n for n in zf.namelist() if n.startswith("word/media/")]
            assert len(media) == 1
            assert zf.read(media[0]) == FAKE_PNG_TRANSLATED

    def test_real_raster_universal_leaves_non_text_embedded_photo_bit_exact(self, tmp_path):
        """Real `raster_universal.translate_raster_bytes(..., is_embedded=True)` leaves smooth gradient PNG untouched."""
        from PIL import Image

        buf = io.BytesIO()
        img = Image.new("RGB", (64, 64))
        for y in range(64):
            for x in range(64):
                img.putpixel((x, y), (x * 4, y * 4, 128))
        img.save(buf, format="PNG")
        photo_bytes = buf.getvalue()

        src = tmp_path / "photo.docx"
        out = tmp_path / "photo_out.docx"
        doc = Document()
        doc.add_paragraph("写真")
        doc.add_picture(io.BytesIO(photo_bytes))
        doc.save(src)

        reconstruct_docx(
            str(src),
            [{"text": "写真", "translated_text": "Ảnh"}],
            str(out),
            source_lang="ja",
            target_lang="vi",
            translate_embedded_images=True,
            image_translate_fn=lambda _i, _b, _s, _t: {},
        )
        with zipfile.ZipFile(out) as zf:
            media = [n for n in zf.namelist() if n.startswith("word/media/")]
            assert len(media) == 1
            assert zf.read(media[0]) == photo_bytes


# ── 2. PPTX Upgrades ──────────────────────────────────────────────────────────


class TestPptxCrossFormatUpgrades:
    def test_table_autofit_uniform_scale_and_row_relaxation(self, tmp_path):
        src = tmp_path / "tbl.pptx"
        out = tmp_path / "tbl_out.pptx"

        prs = Presentation()
        slide = prs.slides.add_slide(prs.slide_layouts[6])
        tbl_shape = slide.shapes.add_table(2, 2, Inches(0.5), Inches(0.5), Inches(3.0), Inches(0.6))
        tbl = tbl_shape.table
        tbl.rows[0].height = Inches(0.3)
        tbl.rows[1].height = Inches(0.3)
        for r in range(2):
            for c in range(2):
                cell = tbl.cell(r, c)
                run = cell.text_frame.paragraphs[0].add_run()
                run.text = f"セル{r}{c}"
                run.font.size = PptxPt(16)
        prs.save(src)

        segs = [
            {"text": "セル00", "translated_text": "Tên hạng mục rất dài trong bảng biểu PowerPoint"},
            {"text": "セル01", "translated_text": "Giá trị"},
            {"text": "セル10", "translated_text": "Ghi chú chi tiết về điều kiện áp dụng thực tế"},
            {"text": "セル11", "translated_text": "OK"},
        ]
        reconstruct_pptx(str(src), segs, str(out), target_lang="vi")

        prs_out = Presentation(out)
        t_out = prs_out.slides[0].shapes[0].table
        sizes = [
            t_out.cell(r, c).text_frame.paragraphs[0].runs[0].font.size.pt
            for r in range(2)
            for c in range(2)
        ]
        # Uniform scale across all cells, floor >= 0.65 * 16 = 10.4pt
        assert len({round(s, 1) for s in sizes}) == 1
        assert sizes[0] < 16.0
        assert sizes[0] >= 10.3
        # Row height relaxed upward past 0.3"
        assert t_out.rows[0].height > Inches(0.3)

    def test_group_transform_scale_propagation_and_peer_card_harmonization(self, tmp_path):
        src = tmp_path / "grp_peers.pptx"
        out = tmp_path / "grp_peers_out.pptx"

        prs = Presentation()
        slide = prs.slides.add_slide(prs.slide_layouts[6])
        # Inject a <p:grpSp> with ext/chExt = 0.5x scaling horizontally and vertically!
        grp_xml = (
            f'<p:grpSp xmlns:p="{NS["p"]}" xmlns:a="{NS["a"]}">'
            '  <p:nvGrpSpPr><p:cNvPr id="10" name="G1"/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
            '  <p:grpSpPr><a:xfrm>'
            '    <a:off x="0" y="0"/><a:ext cx="1828800" cy="457200"/>'
            '    <a:chOff x="0" y="0"/><a:chExt cx="3657600" cy="914400"/>'
            '  </a:xfrm></p:grpSpPr>'
            '  <p:sp>'
            '    <p:nvSpPr><p:cNvPr id="11" name="S1"/><p:cNvSpPr/><p:nvPr/></p:nvSpPr>'
            '    <p:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="3657600" cy="914400"/></a:xfrm></p:spPr>'
            '    <p:txBody><a:bodyPr wrap="none"/><a:lstStyle/>'
            '      <a:p><a:r><a:rPr sz="1800"/><a:t>短い見出し</a:t></a:r></a:p>'
            '    </p:txBody>'
            '  </p:sp>'
            '</p:grpSp>'
        )
        sp_tree = slide.shapes._spTree
        sp_tree.append(lxml_et.fromstring(grp_xml.encode("utf-8")))

        # Add 2 aligned peer cards sharing original font size (16pt) and width (2.2")
        for idx, (x_in, text) in enumerate([(0.5, "カードA"), (3.2, "カードB")]):
            tb = slide.shapes.add_textbox(Inches(x_in), Inches(2.5), Inches(2.2), Inches(0.45))
            tb.text_frame.word_wrap = False
            r = tb.text_frame.paragraphs[0].add_run()
            r.text = text
            r.font.size = PptxPt(16)
        prs.save(src)

        reconstruct_pptx(
            str(src),
            [
                {"text": "短い見出し", "translated_text": "Tiêu đề bên trong nhóm thu nhỏ 50%"},
                {"text": "カードA", "translated_text": "Thẻ ngắn"},
                {"text": "カードB", "translated_text": "Thẻ chứa tiêu đề rất dài khiến chữ phải co lại"},
            ],
            str(out),
            target_lang="vi",
        )

        with zipfile.ZipFile(out) as zf:
            root = ET.fromstring(zf.read("ppt/slides/slide1.xml"))
        p_ns = f"{{{NS['p']}}}"
        a_ns = f"{{{NS['a']}}}"
        # Grouped shape scaled below 18pt because effective width is 0.5 * 3657600 EMU (~144pt)
        grp_rpr = root.find(f".//{p_ns}grpSp//{a_ns}rPr")
        assert grp_rpr is not None
        assert int(grp_rpr.get("sz")) < 1800

        # Both peer cards harmonized to the same shrunken font size!
        prs_out = Presentation(out)
        card_a_sz = prs_out.slides[0].shapes[1].text_frame.paragraphs[0].runs[0].font.size.pt
        card_b_sz = prs_out.slides[0].shapes[2].text_frame.paragraphs[0].runs[0].font.size.pt
        assert card_b_sz < 16.0
        assert abs(card_a_sz - card_b_sz) <= 0.6

    def test_smartart_chart_guards_and_embedded_media_hook(self, tmp_path, fake_raster_universal):
        src = tmp_path / "sc.pptx"
        out = tmp_path / "sc_out.pptx"
        prs = Presentation()
        prs.slides.add_slide(prs.slide_layouts[6])
        prs.save(src)

        dgm_xml = (
            f'<dgm:drawing xmlns:dgm="http://schemas.openxmlformats.org/drawingml/2006/diagram" xmlns:a="{NS["a"]}">'
            '<a:txBody><a:bodyPr/><a:p><a:r><a:rPr sz="1600"/><a:t>戦略</a:t></a:r></a:p></a:txBody>'
            '</dgm:drawing>'
        ).encode("utf-8")
        chart_xml = (
            f'<c:chartSpace xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" xmlns:a="{NS["a"]}">'
            '<c:chart><c:title><c:tx><c:rich><a:bodyPr/><a:p><a:r><a:rPr sz="1800"/><a:t>売上</a:t></a:r></a:p></c:rich></c:tx></c:title></c:chart>'
            '</c:chartSpace>'
        ).encode("utf-8")

        with zipfile.ZipFile(src, "a") as zf:
            zf.writestr("ppt/diagrams/drawing1.xml", dgm_xml)
            zf.writestr("ppt/charts/chart1.xml", chart_xml)
            zf.writestr("ppt/media/image1.png", FAKE_PNG)

        reconstruct_pptx(
            str(src),
            [
                {"text": "戦略", "translated_text": "Chiến lược phát triển dài hạn toàn cầu"},
                {"text": "売上", "translated_text": "Biểu đồ doanh thu quý tư năm 2026"},
            ],
            str(out),
            target_lang="vi",
            source_lang="ja",
            translate_embedded_images=True,
            image_translate_fn=lambda _i, _b, _s, _t: {},
        )

        a_ns = f"{{{NS['a']}}}"
        with zipfile.ZipFile(out) as zf:
            dgm_out = ET.fromstring(zf.read("ppt/diagrams/drawing1.xml"))
            cht_out = ET.fromstring(zf.read("ppt/charts/chart1.xml"))
            assert int(dgm_out.find(f".//{a_ns}rPr").get("sz")) < 1600
            assert int(cht_out.find(f".//{a_ns}rPr").get("sz")) < 1800
            assert zf.read("ppt/media/image1.png") == FAKE_PNG_TRANSLATED
        assert len(fake_raster_universal) == 1
        assert fake_raster_universal[0]["is_embedded"] is True


# ── 3. XLSX Upgrades ──────────────────────────────────────────────────────────


class TestXlsxCrossFormatUpgrades:
    def test_dead_unsafe_process_drawing_text_removed(self):
        assert not hasattr(xlsx_mod, "_process_drawing_text")

    def test_multirow_merge_balances_height_evenly(self, tmp_path):
        src = tmp_path / "merge.xlsx"
        out = tmp_path / "merge_out.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.column_dimensions["A"].width = 14.0
        for r in (1, 2, 3):
            ws.row_dimensions[r].height = 15.0
        ws.merge_cells("A1:A3")
        ws["A1"] = "説明文"
        wb.save(src)

        reconstruct_xlsx(
            str(src),
            [
                {
                    "text": "説明文",
                    "translated_text": (
                        "Đây là một mô tả rất dài gồm nhiều câu cần tự động xuống dòng "
                        "và phân bổ đều chiều cao tăng thêm cho cả ba hàng gộp lại với nhau "
                        "thay vì dồn hết toàn bộ vào hàng cuối cùng."
                    ),
                }
            ],
            str(out),
            target_lang="vi",
        )

        ws_out = openpyxl.load_workbook(out).active
        h1 = ws_out.row_dimensions[1].height
        h2 = ws_out.row_dimensions[2].height
        h3 = ws_out.row_dimensions[3].height
        assert h1 > 15.0 and h2 > 15.0 and h3 > 15.0
        assert abs(h1 - h2) <= 0.1
        assert abs(h2 - h3) <= 0.1

    def test_drawingml_textbox_autofit_and_media_hook(self, tmp_path, fake_raster_universal):
        src = tmp_path / "dwg.xlsx"
        out = tmp_path / "dwg_out.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.column_dimensions["A"].width = 8.0
        ws.column_dimensions["B"].width = 8.0
        ws.row_dimensions[1].height = 18.0
        ws["A1"] = "表"
        wb.save(src)

        drawing_xml = (
            f'<xdr:wsDr xmlns:xdr="{NS["xdr"]}" xmlns:a="{NS["a"]}">'
            '  <xdr:twoCellAnchor>'
            '    <xdr:from><xdr:col>0</xdr:col><xdr:colOff>0</xdr:colOff><xdr:row>0</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:from>'
            '    <xdr:to><xdr:col>2</xdr:col><xdr:colOff>0</xdr:colOff><xdr:row>1</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:to>'
            '    <xdr:sp><xdr:nvSpPr><xdr:cNvPr id="2" name="Box1"/><xdr:cNvSpPr/></xdr:nvSpPr><xdr:spPr/>'
            '      <xdr:txBody><a:bodyPr><a:noAutofit/></a:bodyPr><a:lstStyle/>'
            '        <a:p><a:r><a:rPr sz="1600"/><a:t>ボタン</a:t></a:r></a:p>'
            '      </xdr:txBody>'
            '    </xdr:sp><xdr:clientData/>'
            '  </xdr:twoCellAnchor>'
            '</xdr:wsDr>'
        ).encode("utf-8")
        rels_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/drawing" Target="../drawings/drawing1.xml"/>'
            '</Relationships>'
        ).encode("utf-8")

        with zipfile.ZipFile(src, "a") as zf:
            zf.writestr("xl/drawings/drawing1.xml", drawing_xml)
            zf.writestr("xl/worksheets/_rels/sheet1.xml.rels", rels_xml)
            zf.writestr("xl/media/image1.png", FAKE_PNG)

        reconstruct_xlsx(
            str(src),
            [
                {"text": "表", "translated_text": "Bảng"},
                {"text": "ボタン", "translated_text": "Nút xác nhận dài vượt quá khung vẽ Excel"},
            ],
            str(out),
            target_lang="vi",
            source_lang="ja",
            translate_embedded_images=True,
            image_translate_fn=lambda _i, _b, _s, _t: {},
        )

        a_ns = f"{{{NS['a']}}}"
        with zipfile.ZipFile(out) as zf:
            dwg_out = ET.fromstring(zf.read("xl/drawings/drawing1.xml"))
            assert dwg_out.find(f".//{a_ns}normAutofit") is not None
            assert int(dwg_out.find(f".//{a_ns}rPr").get("sz")) < 1600
            assert zf.read("xl/media/image1.png") == FAKE_PNG_TRANSLATED
        assert len(fake_raster_universal) == 1
        assert fake_raster_universal[0]["is_embedded"] is True


# ── 4. EPUB Upgrades ──────────────────────────────────────────────────────────


class TestEpubCrossFormatUpgrades:
    def test_fixed_layout_guard_css_fallback_inline_svg_and_media_hook(self, tmp_path, fake_raster_universal):
        src = tmp_path / "fxl.epub"
        out = tmp_path / "fxl_out.epub"

        container = """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>"""
        opf = """<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" xmlns:dc="http://purl.org/dc/elements/1.1/" version="3.0" unique-identifier="id">
  <metadata>
    <dc:title>図解本</dc:title>
    <dc:language>ja</dc:language>
    <meta property="rendition:layout">pre-paginated</meta>
  </metadata>
  <manifest>
    <item id="ch1" href="ch1.xhtml" media-type="application/xhtml+xml"/>
    <item id="css" href="style.css" media-type="text/css"/>
    <item id="img1" href="img.png" media-type="image/png"/>
  </manifest>
  <spine><itemref idref="ch1"/></spine>
</package>"""
        css = "p { font-family: 'Hiragino Kaku Gothic ProN'; }\npre { font-family: 'Courier New', monospace; }"
        ch1 = """<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="ja">
<head><title>ch1</title><link rel="stylesheet" href="style.css"/></head>
<body>
  <p>短い説明</p>
  <svg xmlns="http://www.w3.org/2000/svg" width="200" height="80">
    <style>.s { font-family: 'MS Gothic'; }</style>
    <text x="10" y="30" font-size="14">開始</text>
    <script>var x = 'do_not_translate';</script>
  </svg>
</body>
</html>"""

        with zipfile.ZipFile(src, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            mi = zipfile.ZipInfo("mimetype")
            mi.compress_type = zipfile.ZIP_STORED
            mi.extra = b""
            zf.writestr(mi, EPUB_MIMETYPE_BYTES)
            zf.writestr("META-INF/container.xml", container)
            zf.writestr("OEBPS/content.opf", opf)
            zf.writestr("OEBPS/style.css", css)
            zf.writestr("OEBPS/img.png", FAKE_PNG)
            zf.writestr("OEBPS/ch1.xhtml", ch1)

        segs = extractor_mod.extract_epub(str(src))
        texts = [s["text"] for s in segs]
        assert "短い説明" in texts
        assert "開始" in texts
        assert "do_not_translate" not in " ".join(texts)

        reconstruct_epub(
            str(src),
            [
                {"text": "図解本", "translated_text": "Sách minh họa"},
                {"text": "短い説明", "translated_text": "Đoạn văn bản giải thích dài hơn rất nhiều sau dịch"},
                {"text": "開始", "translated_text": "Bắt đầu quy trình"},
            ],
            str(out),
            target_lang="vi",
            source_lang="ja",
            translate_embedded_images=True,
            image_translate_fn=lambda _i, _b, _s, _t: {},
        )

        with zipfile.ZipFile(out) as zf:
            out_css = zf.read("OEBPS/style.css").decode("utf-8")
            out_xhtml = zf.read("OEBPS/ch1.xhtml").decode("utf-8")
            assert "'Noto Sans'" in out_css
            assert "'Courier New', monospace" in out_css
            assert "infitrans-fxl-guard" in out_xhtml
            assert "overflow-wrap: break-word" in out_xhtml
            assert "font-size:" in out_xhtml
            assert "Bắt đầu quy trình" in out_xhtml
            assert "textLength=" in out_xhtml
            assert "lengthAdjust=\"spacingAndGlyphs\"" in out_xhtml
            assert "do_not_translate" in out_xhtml
            assert zf.read("OEBPS/img.png") == FAKE_PNG_TRANSLATED
        assert len(fake_raster_universal) == 1
        assert fake_raster_universal[0]["is_embedded"] is True

    def test_append_safe_font_fallbacks_serif_and_sans(self):
        out_serif = _append_safe_font_fallbacks("p { font-family: 'MS Mincho', serif; }", "vi")
        assert "'Georgia', 'Noto Serif', serif" in out_serif
        out_mono = _append_safe_font_fallbacks("code { font-family: 'MS Gothic', monospace; }", "vi")
        assert out_mono == "code { font-family: 'MS Gothic', monospace; }"


# ── 5. Markdown Pipe-Table Column Re-Alignment ───────────────────────────────


class TestMarkdownPipeTableRealignment:
    def test_wcwidth_realignment_preserves_alignment_markers_and_untouched_table(self, tmp_path):
        src = tmp_path / "doc.md"
        out = tmp_path / "doc_out.md"
        src.write_text(
            "| 項目 | 説明 | 値 |\n"
            "| :--- | :---: | ---: |\n"
            "| 名称 | `a\\|b` | 10 |\n"
            "\n"
            "| Untouched | Val |\n"
            "| --- | --- |\n"
            "| Keep | 1 |\n",
            encoding="utf-8",
        )
        segs = [
            {"location": "line[0]", "type": "table_cell", "text": "項目", "translated_text": "Hạng mục"},
            {"location": "line[0]", "type": "table_cell", "text": "説明", "translated_text": "Mô tả chi tiết"},
            {"location": "line[0]", "type": "table_cell", "text": "値", "translated_text": "Giá trị"},
            {"location": "line[2]", "type": "table_cell", "text": "名称", "translated_text": "Tên"},
        ]
        reconstruct_plaintext(str(src), segs, str(out), target_lang="vi")
        lines = out.read_text(encoding="utf-8").splitlines()
        # Alignment markers preserved
        assert lines[1].startswith("| :")
        assert ":--" in lines[1] or ":-" in lines[1]
        assert lines[1].count(":") == 4  # :--- (1) + :---: (2) + ---: (1)
        # All 3 unescaped column pipe positions match across header, sep, and data row
        def _unescaped_pipes(ln: str) -> list[int]:
            return [i for i, ch in enumerate(ln) if ch == "|" and (i == 0 or ln[i - 1] != "\\")]

        pipe_cols = [_unescaped_pipes(ln) for ln in lines[:3]]
        assert pipe_cols[0] == pipe_cols[1] == pipe_cols[2]
        # Untouched second table kept verbatim
        assert lines[4] == "| Untouched | Val |"


# ── 6. Native SVG, HTML & file_detect ────────────────────────────────────────


class TestNativeSvgAndHtml:
    def test_file_detect_supports_16_formats_and_signatures(self):
        assert len(get_supported_types()) == 16
        assert detect_file_type("chart.svg") == "svg"
        assert detect_file_type("index.html") == "html"
        assert detect_file_type("legacy.HTM") == "htm"
        assert verify_file_signature(b'<svg xmlns="http://www.w3.org/2000/svg"></svg>', "svg") is True
        assert verify_file_signature(FAKE_PNG, "svg") is False
        assert verify_file_signature(b"<!DOCTYPE html><html><body>Hi</body></html>", "html") is True
        assert verify_file_signature(b"%PDF-1.7\n", "html") is False

    def test_svg_roundtrip_preserves_artwork_and_autofits_text(self, tmp_path):
        src = tmp_path / "arch.svg"
        out = tmp_path / "arch_out.svg"
        src.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 300 200">'
            '  <defs><linearGradient id="g1"><stop offset="0%" stop-color="#fff"/></linearGradient></defs>'
            '  <style>.lbl { font-family: "MS Gothic"; font-size: 14px; }</style>'
            '  <g transform="translate(10,10)">'
            '    <rect x="0" y="0" width="90" height="30" fill="url(#g1)"/>'
            '    <path d="M0 40 L200 40 Z" stroke="#000"/>'
            '    <text x="8" y="20" class="lbl">開始</text>'
            '    <rect x="0" y="70" width="120" height="80" fill="#eee"/>'
            '    <text x="6" y="92" font-size="14">説明</text>'
            '    <text x="10" y="180" font-size="16"><tspan>次へ</tspan></text>'
            '  </g>'
            '</svg>',
            encoding="utf-8",
        )
        segs = extract_svg(str(src))
        assert [s["text"] for s in segs] == ["開始", "説明", "次へ"]
        reconstruct_document(
            "svg",
            str(src),
            [
                {"text": "開始", "translated_text": "Khởi động"},
                {"text": "説明", "translated_text": "Mô tả chi tiết rất dài nhiều từ cần tự ngắt dòng trong khung"},
                {"text": "次へ", "translated_text": "Bước tiếp theo rất dài"},
            ],
            str(out),
            target_lang="vi",
        )
        root = lxml_et.fromstring(out.read_bytes())
        out_str = out.read_text(encoding="utf-8")
        # Vector artwork preserved
        assert 'd="M0 40 L200 40 Z"' in out_str
        assert 'transform="translate(10,10)"' in out_str
        assert '<linearGradient id="g1">' in out_str
        assert "'Noto Sans'" in out_str
        # Text translated + auto-fit applied (textLength / font-size / tspan wrap)
        assert "Khởi động" in out_str
        assert "textLength=" in out_str or "<tspan x=" in out_str
        assert root is not None

        # DTD/ENTITY rejected safely
        bad = tmp_path / "bad.svg"
        bad.write_text('<!DOCTYPE svg [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><svg>&xxe;</svg>', encoding="utf-8")
        with pytest.raises(UnsafeXMLError):
            extract_svg(str(bad))

    def test_html_roundtrip_preserves_dom_skips_code_and_injects_guards(self, tmp_path):
        src = tmp_path / "card.html"
        out = tmp_path / "card_out.html"
        src.write_text(
            '<!DOCTYPE html>\n'
            '<html lang="ja"><head><title>製品案内</title>'
            '<style>.card { width: 220px; font-family: "Hiragino Sans"; }</style>'
            '</head><body>'
            '<div class="card" style="width: 220px"><h1>概要</h1>'
            '<p>システム構成の説明です。</p>'
            '<code>const x = 1;</code><pre>SELECT * FROM t;</pre>'
            '<script>console.log("KEEP_SCRIPT");</script>'
            '<svg width="100" height="40"><text x="5" y="20">図</text></svg>'
            '</div></body></html>',
            encoding="utf-8",
        )
        segs = extract_html(str(src))
        seg_texts = [s["text"] for s in segs]
        assert "製品案内" in seg_texts
        assert "概要" in seg_texts
        assert "図" in seg_texts
        assert "const x = 1;" not in " ".join(seg_texts)
        assert "SELECT * FROM t;" not in " ".join(seg_texts)
        assert "KEEP_SCRIPT" not in " ".join(seg_texts)

        reconstruct_html(
            str(src),
            [
                {"text": "製品案内", "translated_text": "Giới thiệu sản phẩm"},
                {"text": "概要", "translated_text": "Tổng quan"},
                {"text": "システム構成の説明です。", "translated_text": "Giải thích kiến trúc hệ thống."},
                {"text": "図", "translated_text": "Sơ đồ chi tiết"},
            ],
            str(out),
            target_lang="vi",
        )
        html_out = out.read_text(encoding="utf-8")
        assert html_out.startswith("<!DOCTYPE html>")
        assert 'lang="vi"' in html_out
        assert "Giới thiệu sản phẩm" in html_out
        assert "Tổng quan" in html_out
        assert "const x = 1;" in html_out
        assert "SELECT * FROM t;" in html_out
        assert 'console.log("KEEP_SCRIPT")' in html_out
        assert "'Noto Sans'" in html_out
        assert "infitrans-html-layout-guard" in html_out
        assert "overflow-wrap: break-word" in html_out
        assert "Sơ đồ chi tiết" in html_out

    def test_gate8_h1_reconstruct_document_forwards_strict_and_embedded_kwargs(self, tmp_path, fake_raster_universal):
        src = tmp_path / "h1.docx"
        out = tmp_path / "h1_out.docx"
        doc = Document()
        tbl = doc.add_table(rows=1, cols=1)
        tbl.cell(0, 0).text = "項目"
        tcPr = tbl.cell(0, 0)._tc.get_or_add_tcPr()
        tcW = tcPr.find(qn("w:tcW"))
        if tcW is None:
            tcW = OxmlElement("w:tcW")
            tcPr.append(tcW)
        tcW.set(qn("w:w"), "1600")
        tcW.set(qn("w:type"), "dxa")
        trPr = tbl.rows[0]._tr.get_or_add_trPr()
        trH = OxmlElement("w:trHeight")
        trH.set(qn("w:val"), "280")
        trH.set(qn("w:hRule"), "exact")
        trPr.append(trH)
        doc.add_picture(io.BytesIO(FAKE_PNG))
        doc.save(src)

        stub_fn = lambda _i, _b, _s, _t: {}  # noqa: E731
        reconstruct_document(
            "docx",
            str(src),
            [{"text": "項目", "translated_text": "Một đoạn văn bản rất dài cần mở rộng chiều cao chính xác của hàng bảng"}],
            str(out),
            target_lang="vi",
            layout_mode="strict",
            translate_embedded_images=True,
            source_lang="ja",
            image_translate_fn=stub_fn,
        )
        w_ns = f"{{{NS['w']}}}"
        with zipfile.ZipFile(out) as zf:
            root = ET.fromstring(zf.read("word/document.xml"))
            trh = root.find(f".//{w_ns}trHeight")
            assert trh is not None
            assert trh.get(f"{w_ns}hRule") == "exact"
            assert int(trh.get(f"{w_ns}val", "0")) > 280
            media = [n for n in zf.namelist() if n.startswith("word/media/")]
            assert len(media) == 1 and zf.read(media[0]) == FAKE_PNG_TRANSLATED
        assert len(fake_raster_universal) == 1
        assert fake_raster_universal[0]["source_lang"] == "ja"
        assert fake_raster_universal[0]["is_embedded"] is True

    def test_gate8_m1_svg_utf16_billion_laughs_external_dtd_strip_and_size_cap(self, tmp_path, monkeypatch):
        from infitrans.engine.reconstructor import svg as svg_mod

        # UTF-16LE billion-laughs ENTITY rejected
        utf16_bad = tmp_path / "bad_u16.svg"
        payload = (
            '<?xml version="1.0" encoding="UTF-16"?>'
            '<!DOCTYPE svg [<!ENTITY lol "lol">]>'
            '<svg xmlns="http://www.w3.org/2000/svg"><text>&lol;</text></svg>'
        )
        utf16_bad.write_bytes(b"\xff\xfe" + payload.encode("utf-16-le"))
        with pytest.raises(UnsafeXMLError):
            extract_svg(str(utf16_bad))

        # External SYSTEM/PUBLIC DOCTYPE stripped from reconstructed SVG output
        ext_svg = tmp_path / "ext.svg"
        ext_out = tmp_path / "ext_out.svg"
        ext_svg.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN" "http://169.254.169.254/ssrf.dtd">\n'
            '<svg xmlns="http://www.w3.org/2000/svg" viewbox="0 0 120 40">'
            '<text x="5" y="20" font-size="14">開始</text></svg>',
            encoding="utf-8",
        )
        reconstruct_document(
            "svg",
            str(ext_svg),
            [{"text": "開始", "translated_text": "Khởi động rất dài vượt khung"}],
            str(ext_out),
            target_lang="vi",
        )
        out_txt = ext_out.read_text(encoding="utf-8")
        assert "169.254.169.254" not in out_txt
        assert "<!DOCTYPE" not in out_txt
        assert "textLength=" in out_txt  # lowercase viewbox respected!

        # MAX_XML_BYTES enforced on bounded read
        monkeypatch.setattr(svg_mod, "MAX_XML_BYTES", 64)
        big_svg = tmp_path / "big.svg"
        big_svg.write_text('<svg xmlns="http://www.w3.org/2000/svg">' + ("A" * 200) + "</svg>", encoding="utf-8")
        with pytest.raises(UnsafeXMLError):
            extract_svg(str(big_svg))

    def test_gate8_m2_l6_html_inline_spacing_bom_shiftjis_and_child_tail_type(self, tmp_path):
        # 1. Inline spacing around <strong> when source JP had no spaces + child.tail keeps heading type
        src = tmp_path / "inline.html"
        out = tmp_path / "inline_out.html"
        src.write_bytes(
            b"\xef\xbb\xbf<!DOCTYPE html>\n"
            + '<html lang="ja"><head><meta charset="UTF-8"><title>表題</title></head>'
            '<body><h1>見出し<strong>強調</strong>末尾</h1>'
            '<p>ようこそ、<strong>ホーム</strong>へ</p></body></html>'.encode("utf-8")
        )
        segs = extract_html(str(src))
        # L6: tail after <strong> inside <h1> inherits "heading" type, NOT parent "body"
        tail_seg = next(s for s in segs if s["text"] == "末尾")
        assert tail_seg["type"] == "heading"

        reconstruct_html(
            str(src),
            [
                {"text": "表題", "translated_text": "Tiêu đề"},
                {"text": "見出し", "translated_text": "Mục"},
                {"text": "強調", "translated_text": "nổi bật"},
                {"text": "末尾", "translated_text": "cuối"},
                {"text": "ようこそ、", "translated_text": "Chào mừng,"},
                {"text": "ホーム", "translated_text": "Trang chủ"},
                {"text": "へ", "translated_text": "sẽ sẵn sàng"},
            ],
            str(out),
            target_lang="vi",
        )
        rendered = out.read_text(encoding="utf-8")
        assert rendered.startswith("<!DOCTYPE html>")
        assert "Chào mừng, <strong>Trang chủ</strong> sẽ sẵn sàng" in rendered
        assert "Mục <strong>nổi bật</strong> cuối" in rendered

        # 2. Shift_JIS meta charset decoded without mojibake & rewritten to utf-8
        sjis_in = tmp_path / "sjis.html"
        sjis_out = tmp_path / "sjis_out.html"
        sjis_html = (
            '<!DOCTYPE html><html><head><meta charset="Shift_JIS"></head>'
            '<body><p>日本語テスト</p></body></html>'
        )
        sjis_in.write_bytes(sjis_html.encode("cp932"))
        sjis_segs = extract_html(str(sjis_in))
        assert [s["text"] for s in sjis_segs] == ["日本語テスト"]
        reconstruct_html(
            str(sjis_in),
            [{"text": "日本語テスト", "translated_text": "Kiểm thử tiếng Nhật"}],
            str(sjis_out),
            target_lang="vi",
        )
        sjis_rendered = sjis_out.read_text(encoding="utf-8")
        assert 'charset="utf-8"' in sjis_rendered.lower()
        assert "Kiểm thử tiếng Nhật" in sjis_rendered

    def test_gate8_m2_epub_sans_serif_never_gets_serif_fallback(self):
        out_sans = _append_safe_font_fallbacks("p { font-family: 'MS Gothic', sans-serif; }", "vi")
        assert "'Noto Sans'" in out_sans
        assert "Georgia" not in out_sans
        assert "Noto Serif" not in out_sans

    def test_gate8_l4_file_detect_utf16_svg_html_and_tif(self):
        assert detect_file_type("scan.tif") == "tiff"
        assert detect_file_type("scan.TIF") == "tiff"
        assert len(get_supported_types()) == 16
        u16_svg = b"\xff\xfe" + '<svg xmlns="http://www.w3.org/2000/svg"></svg>'.encode("utf-16-le")
        u16_html = b"\xfe\xff" + "<!DOCTYPE html><html><body>Hi</body></html>".encode("utf-16-be")
        assert verify_file_signature(u16_svg, "svg") is True
        assert verify_file_signature(u16_html, "html") is True

    def test_gate8_r2_m2_html_strips_external_and_internal_subset_doctypes(self, tmp_path):
        # 1. External SYSTEM DOCTYPE stripped cleanly (no URL echoed)
        sys_in = tmp_path / "sys.html"
        sys_out = tmp_path / "sys_out.html"
        sys_in.write_text(
            '<!DOCTYPE html SYSTEM "http://evil.invalid/ssrf.dtd">\n'
            '<html><body><p>テスト</p></body></html>',
            encoding="utf-8",
        )
        reconstruct_html(
            str(sys_in),
            [{"text": "テスト", "translated_text": "Kiểm thử"}],
            str(sys_out),
            target_lang="vi",
        )
        sys_rendered = sys_out.read_text(encoding="utf-8")
        assert "evil.invalid" not in sys_rendered
        assert "<!DOCTYPE" not in sys_rendered
        assert "Kiểm thử" in sys_rendered

        # 2. Internal-subset [<!ENTITY ...>] DOCTYPE stripped cleanly (no truncated ]&gt; leak in body)
        ent_in = tmp_path / "ent.html"
        ent_out = tmp_path / "ent_out.html"
        ent_in.write_text(
            '<!DOCTYPE html [<!ENTITY xxe "boom">]>\n'
            '<html><body><p>本文</p></body></html>',
            encoding="utf-8",
        )
        reconstruct_html(
            str(ent_in),
            [{"text": "本文", "translated_text": "Nội dung"}],
            str(ent_out),
            target_lang="vi",
        )
        ent_rendered = ent_out.read_text(encoding="utf-8")
        assert "<!ENTITY" not in ent_rendered
        assert "]&gt;" not in ent_rendered
        assert "]>" not in ent_rendered
        assert "Nội dung" in ent_rendered

    def test_gate8_r2_l7_html_adjacent_and_nested_inline_spacing(self, tmp_path):
        src = tmp_path / "nested.html"
        out = tmp_path / "nested_out.html"
        src.write_text(
            "<!DOCTYPE html><html><body>"
            "<p>日本語<b>太字</b><i>斜体</i></p>"
            "<p>日本語<span><b>ネスト</b></span>次</p>"
            "</body></html>",
            encoding="utf-8",
        )
        reconstruct_html(
            str(src),
            [
                {"text": "日本語", "translated_text": "Tiếng Nhật"},
                {"text": "太字", "translated_text": "in đậm"},
                {"text": "斜体", "translated_text": "in nghiêng"},
                {"text": "ネスト", "translated_text": "lồng nhau"},
                {"text": "次", "translated_text": "tiếp theo"},
            ],
            str(out),
            target_lang="vi",
        )
        rendered = out.read_text(encoding="utf-8")
        assert "<b>in đậm</b> <i>in nghiêng</i>" in rendered
        assert "Tiếng Nhật <span><b>lồng nhau</b></span> tiếp theo" in rendered

    def test_gate8_r2_l1_image_only_cjk_ooxml_runs_embedded_hook(self, tmp_path, fake_raster_universal):
        stub_fn = lambda _i, _b, _s, _t: {}  # noqa: E731

        # DOCX with 0 text segments, target_lang='ja', translate_embedded_images=True
        d_in, d_out = tmp_path / "img_only.docx", tmp_path / "img_only_out.docx"
        doc = Document()
        doc.add_picture(io.BytesIO(FAKE_PNG))
        doc.save(d_in)
        reconstruct_docx(
            str(d_in), [], str(d_out), target_lang="ja", translate_embedded_images=True, image_translate_fn=stub_fn
        )

        # PPTX with 0 text segments, target_lang='ja', translate_embedded_images=True
        p_in, p_out = tmp_path / "img_only.pptx", tmp_path / "img_only_out.pptx"
        prs = Presentation()
        prs.slides.add_slide(prs.slide_layouts[6])
        prs.save(p_in)
        with zipfile.ZipFile(p_in, "a") as zf:
            zf.writestr("ppt/media/image1.png", FAKE_PNG)
        reconstruct_pptx(
            str(p_in), [], str(p_out), target_lang="ja", translate_embedded_images=True, image_translate_fn=stub_fn
        )

        # XLSX with 0 text segments, target_lang='ja', translate_embedded_images=True
        x_in, x_out = tmp_path / "img_only.xlsx", tmp_path / "img_only_out.xlsx"
        wb = openpyxl.Workbook()
        wb.save(x_in)
        with zipfile.ZipFile(x_in, "a") as zf:
            zf.writestr("xl/media/image1.png", FAKE_PNG)
        reconstruct_xlsx(
            str(x_in), [], str(x_out), target_lang="ja", translate_embedded_images=True, image_translate_fn=stub_fn
        )

        assert len(fake_raster_universal) == 3
        with zipfile.ZipFile(d_out) as zf:
            media = [n for n in zf.namelist() if n.startswith("word/media/")]
            assert zf.read(media[0]) == FAKE_PNG_TRANSLATED
        with zipfile.ZipFile(p_out) as zf:
            assert zf.read("ppt/media/image1.png") == FAKE_PNG_TRANSLATED
        with zipfile.ZipFile(x_out) as zf:
            assert zf.read("xl/media/image1.png") == FAKE_PNG_TRANSLATED

    def test_gate8_r3_l1_html_prolog_comment_xmldecl_subset_apostrophe_and_no_double_space(self, tmp_path):
        # 1. Leading comment + <?xml ...?> + internal subset containing apostrophe in comment
        src = tmp_path / "prolog.html"
        out = tmp_path / "prolog_out.html"
        src.write_text(
            '<!-- leading comment -->\n'
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE html [<!-- Bob\'s comment with > angle --> <!ENTITY xxe "boom">]>\n'
            '<html><body><p>本文</p></body></html>',
            encoding="utf-8",
        )
        reconstruct_html(
            str(src),
            [{"text": "本文", "translated_text": "Nội dung sạch"}],
            str(out),
            target_lang="vi",
        )
        rendered = out.read_text(encoding="utf-8")
        assert "<?xml" not in rendered
        assert "<!ENTITY" not in rendered
        assert "<!DOCTYPE" not in rendered
        assert "]&gt;" not in rendered
        assert "Nội dung sạch" in rendered

        # 1b. Leading comment + safe <!DOCTYPE html> normalizes cleanly to <!DOCTYPE html>
        safe_in = tmp_path / "safe_prolog.html"
        safe_out = tmp_path / "safe_prolog_out.html"
        safe_in.write_text(
            "<!-- leading comment -->\n<!DOCTYPE html>\n<html><body><p>本文</p></body></html>",
            encoding="utf-8",
        )
        reconstruct_html(
            str(safe_in),
            [{"text": "本文", "translated_text": "An toàn"}],
            str(safe_out),
            target_lang="vi",
        )
        safe_rendered = safe_out.read_text(encoding="utf-8")
        assert safe_rendered.startswith("<!DOCTYPE html>\n")
        assert "An toàn" in safe_rendered

        # 2. Adjacent inline tag already ending with whitespace does NOT get double space
        sp_in = tmp_path / "sp.html"
        sp_out = tmp_path / "sp_out.html"
        sp_in.write_text(
            "<!DOCTYPE html><html><body><p><b>太字 </b><i>斜体</i></p></body></html>",
            encoding="utf-8",
        )
        reconstruct_html(
            str(sp_in),
            [
                {"text": "太字", "translated_text": "in đậm"},
                {"text": "斜体", "translated_text": "in nghiêng"},
            ],
            str(sp_out),
            target_lang="vi",
        )
        sp_rendered = sp_out.read_text(encoding="utf-8")
        assert "<b>in đậm </b><i>in nghiêng</i>" in sp_rendered
        assert "</b> <i>" not in sp_rendered
