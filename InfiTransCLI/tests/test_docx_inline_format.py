"""Tests for DOCX run coalescing, balanced <tagN> sentence splitting, and footnote anchoring."""

import os
import tempfile
import xml.etree.ElementTree as ET
import zipfile

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

from infitrans.engine.extractor import extract_docx
from infitrans.engine.reconstructor import reconstruct_docx
from infitrans.engine.reconstructor._ooxml import (
    NS,
    _ensure_sentence_spacing,
    _fix_run_boundaries,
    build_docx_paragraph_plan,
)

W_NS = NS["w"]


def _add_xml_run(
    p_elem,
    text: str,
    *,
    bold: bool = False,
    italic: bool = False,
    superscript: bool = False,
    rstyle: str | None = None,
    east_asia_font: str = "MS Mincho",
):
    r = OxmlElement("w:r")
    rPr = OxmlElement("w:rPr")
    if rstyle:
        st = OxmlElement("w:rStyle")
        st.set(qn("w:val"), rstyle)
        rPr.append(st)
    rf = OxmlElement("w:rFonts")
    rf.set(qn("w:eastAsia"), east_asia_font)
    rf.set(qn("w:hint"), "eastAsia")
    rPr.append(rf)
    if bold:
        rPr.append(OxmlElement("w:b"))
    if italic:
        rPr.append(OxmlElement("w:i"))
    if superscript:
        va = OxmlElement("w:vertAlign")
        va.set(qn("w:val"), "superscript")
        rPr.append(va)
    lang = OxmlElement("w:lang")
    lang.set(qn("w:eastAsia"), "ja-JP")
    rPr.append(lang)
    r.append(rPr)
    t = OxmlElement("w:t")
    if text != text.strip() or "  " in text:
        t.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
    t.text = text
    r.append(t)
    p_elem.append(r)
    return r


class TestDocxCoalesceAndFormatting:
    def test_coalesce_metadata_only_runs_and_heading_no_double_space(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            doc = Document()
            p = doc.add_paragraph()
            p_el = p._p
            _add_xml_run(p_el, "栽培法", rstyle="Heading1Char")
            _add_xml_run(p_el, "と品種", rstyle="Heading1Char")
            src = os.path.join(tmpdir, "heading.docx")
            doc.save(src)

            segs = extract_docx(src)
            assert len(segs) == 1
            assert segs[0]["text"] == "栽培法と品種"

            out = os.path.join(tmpdir, "heading_vi.docx")
            reconstruct_docx(
                src,
                [
                    {
                        "text": "栽培法と品種",
                        "translated_text": "Phương pháp canh tác và giống",
                    }
                ],
                out,
            )
            doc_out = Document(out)
            assert doc_out.paragraphs[0].text == "Phương pháp canh tác và giống"
            assert "  " not in doc_out.paragraphs[0].text
            rstyle_el = doc_out.paragraphs[0]._p.find(f".//{{{W_NS}}}rStyle")
            assert rstyle_el is not None
            assert rstyle_el.get(f"{{{W_NS}}}val") == "Heading1Char"

    def test_balanced_tag_sentence_splitting_preserves_inline_styles(self):
        """Paragraph with 6 bold terms across 6 sentences (12 tag markers > 8) keeps all bold runs."""
        with tempfile.TemporaryDirectory() as tmpdir:
            doc = Document()
            p_el = doc.add_paragraph()._p
            for idx in range(1, 7):
                _add_xml_run(p_el, f"第{idx}項の")
                _add_xml_run(p_el, f"重要規定{idx}", bold=True)
                _add_xml_run(p_el, "を遵守する。")
            src = os.path.join(tmpdir, "rich.docx")
            doc.save(src)

            segs = extract_docx(src)
            assert len(segs) >= 2
            for s in segs:
                assert "<tag1>" in s["text"]

            # Translate every chunk keeping its local <tagK> markers, omitting trailing spaces
            translated_segs = []
            for ci, s in enumerate(segs):
                vi = s["text"]
                for idx in range(1, 7):
                    vi = vi.replace(f"第{idx}項の", f"Mục {idx} quy định ")
                    vi = vi.replace(f"重要規定{idx}", f"điều khoản {idx}")
                    vi = vi.replace("を遵守する。", " phải tuân thủ.")
                translated_segs.append(
                    {"text": s["text"], "translated_text": vi.strip()}
                )

            out = os.path.join(tmpdir, "rich_vi.docx")
            reconstruct_docx(src, translated_segs, out)

            doc_out = Document(out)
            full_vi = doc_out.paragraphs[0].text
            assert ".Mục" not in full_vi
            for idx in range(1, 7):
                assert f"điều khoản {idx}" in full_vi

            bold_texts = [
                r.text for r in doc_out.paragraphs[0].runs if r.bold and r.text.strip()
            ]
            assert len(bold_texts) == 6
            for idx in range(1, 7):
                assert f"điều khoản {idx}" in bold_texts

    def test_footnote_anchoring_across_multi_sentence_paragraphs(self):
        """Visible [N] citation runs stay inline as <tagK>[N]</tagK> at exact semantic positions."""
        with tempfile.TemporaryDirectory() as tmpdir:
            doc = Document()

            # P0: [4] at end of sentence 1 of 3
            p1 = doc.add_paragraph()._p
            _add_xml_run(p1, "登録品種は85種")
            _add_xml_run(p1, "[4]", superscript=True)
            _add_xml_run(p1, "。多くの有名品種は登録されていない。世界には1万種ある。")

            # P1: [2] [3] with inter-footnote space at end of sentence 2 of 3
            p2 = doc.add_paragraph()._p
            _add_xml_run(p2, "伝統的な樹形ではマルバカイドウを用いる。矮性栽培ではM26等を使用する")
            _add_xml_run(p2, "[2]", superscript=True)
            _add_xml_run(p2, " ")
            _add_xml_run(p2, "[3]", superscript=True)
            _add_xml_run(p2, "。生産者の負担軽減に貢献した。")

            # P2: Western post-period footnote style 文。[1]次の文。
            p3 = doc.add_paragraph()._p
            _add_xml_run(p3, "最初の文である。")
            _add_xml_run(p3, "[1]", superscript=True)
            _add_xml_run(p3, "二番目の文である。")

            src = os.path.join(tmpdir, "fn.docx")
            doc.save(src)

            segs = extract_docx(src)
            assert len(segs) == 3
            assert "<tag1>[4]</tag1>" in segs[0]["text"]
            assert "<tag1>[2]</tag1> <tag2>[3]</tag2>" in segs[1]["text"]
            assert "<tag1>[1]</tag1>" in segs[2]["text"]

            out = os.path.join(tmpdir, "fn_vi.docx")
            reconstruct_docx(
                src,
                [
                    {
                        "text": segs[0]["text"],
                        "translated_text": (
                            "Số giống duy trì là 85 giống<tag1>[4]</tag1>.Nhiều giống nổi tiếng chưa đăng ký. "
                            "Trên thế giới có 10.000 giống."
                        ),
                    },
                    {
                        "text": segs[1]["text"],
                        "translated_text": (
                            "Dáng cây truyền thống dùng Marubakaido. "
                            "Canh tác lùn sử dụng M26...<tag1>[2]</tag1> <tag2>[3]</tag2>. "
                            "Giúp giảm gánh nặng cho nông dân."
                        ),
                    },
                    {
                        "text": segs[2]["text"],
                        "translated_text": "Đây là câu thứ nhất.<tag1>[1]</tag1>Đây là câu thứ hai.",
                    },
                ],
                out,
            )

            doc_out = Document(out)
            t0 = doc_out.paragraphs[0].text
            t1 = doc_out.paragraphs[1].text
            t2 = doc_out.paragraphs[2].text

            assert "85 giống[4]. Nhiều giống" in t0
            assert not t0.endswith("[4]")
            assert "M26...[2] [3]. Giúp giảm" in t1
            assert not t1.endswith("[3]")
            assert "câu thứ nhất.[1] Đây là câu thứ hai." in t2

            # Superscript preserved on all footnote runs
            for para in doc_out.paragraphs:
                for run in para.runs:
                    if run.text in ("[1]", "[2]", "[3]", "[4]"):
                        assert run.font.superscript is True

    def test_sentence_spacing_and_technical_token_safety(self):
        t_tag = f"{{{W_NS}}}t"
        r1 = ET.Element(f"{{{W_NS}}}r")
        ET.SubElement(r1, t_tag).text = (
            "Thu hoạch quả.Loại giống v1.2 tại docs/10_rbac_spec.md và Next.js (10.000 quả) ở U.S."
        )
        _ensure_sentence_spacing([r1], t_tag)
        res = r1.find(t_tag).text
        assert "quả. Loại" in res
        assert "v1.2" in res
        assert "docs/10_rbac_spec.md" in res
        assert "Next.js" in res
        assert "10.000" in res
        assert "U.S." in res

        # Duplicate boundary space cleanup
        ra = ET.Element(f"{{{W_NS}}}r")
        ET.SubElement(ra, t_tag).text = "canh tác "
        rb = ET.Element(f"{{{W_NS}}}r")
        ET.SubElement(rb, t_tag).text = " và giống"
        _fix_run_boundaries([ra, rb], t_tag)
        assert (ra.find(t_tag).text + rb.find(t_tag).text) == "canh tác và giống"

    def test_inline_hyperlink_and_linked_footnote_preserved_in_place(self):
        """Inline <w:hyperlink> text and linked [2] citations both stay inline via <tagK>."""
        from docx.opc.constants import RELATIONSHIP_TYPE as RT

        with tempfile.TemporaryDirectory() as tmpdir:
            doc = Document()
            p = doc.add_paragraph()
            p_el = p._p
            part = doc.part

            _add_xml_run(p_el, "日本の")

            r_id_wiki = part.relate_to(
                "https://ja.wikipedia.org/wiki/Apple", RT.HYPERLINK, is_external=True
            )
            hl_wiki = OxmlElement("w:hyperlink")
            hl_wiki.set(qn("r:id"), r_id_wiki)
            _add_xml_run(hl_wiki, "リンゴ生産", rstyle="Hyperlink")
            p_el.append(hl_wiki)

            _add_xml_run(p_el, "は青森県が中心である")

            r_id_fn = part.relate_to(
                "https://ja.wikipedia.org/wiki/Apple#cite_note-2",
                RT.HYPERLINK,
                is_external=True,
            )
            hl_fn = OxmlElement("w:hyperlink")
            hl_fn.set(qn("r:id"), r_id_fn)
            _add_xml_run(hl_fn, "[2]", superscript=True, rstyle="Hyperlink")
            p_el.append(hl_fn)

            _add_xml_run(p_el, "。世界中で栽培されている。")

            src = os.path.join(tmpdir, "hl.docx")
            doc.save(src)

            segs = extract_docx(src)
            assert len(segs) == 1
            assert "<tag1>リンゴ生産</tag1>" in segs[0]["text"]
            assert "<tag2>[2]</tag2>" in segs[0]["text"]

            out = os.path.join(tmpdir, "hl_vi.docx")
            reconstruct_docx(
                src,
                [
                    {
                        "text": segs[0]["text"],
                        "translated_text": (
                            "<tag1>Sản xuất táo</tag1> tại Nhật Bản tập trung ở tỉnh Aomori<tag2>[2]</tag2>. "
                            "Loại quả này được trồng trên toàn thế giới."
                        ),
                    }
                ],
                out,
            )

            with zipfile.ZipFile(out, "r") as zf:
                xml_root = ET.fromstring(zf.read("word/document.xml"))
            p_out = xml_root.find(f".//{{{W_NS}}}p")
            full_text = "".join(t.text or "" for t in p_out.iter(f"{{{W_NS}}}t"))
            assert "リンゴ生産" not in full_text
            assert (
                "Sản xuất táo tại Nhật Bản tập trung ở tỉnh Aomori[2]. Loại quả này"
                in full_text
            )
            assert not full_text.endswith("[2]")

            hl_nodes = p_out.findall(f"{{{W_NS}}}hyperlink")
            hl_texts = [
                "".join(t.text or "" for t in h.iter(f"{{{W_NS}}}t"))
                for h in hl_nodes
            ]
            assert "Sản xuất táo" in hl_texts
            assert "[2]" in hl_texts

    def test_real_sample_japanese_ja_docx_plan(self):
        import re

        import pytest

        candidates = [
            os.path.join(os.path.dirname(__file__), "../samples/japanese-ja.docx"),
            os.path.join(
                os.path.dirname(__file__),
                "../../../InfiTransCLI/samples/japanese-ja.docx",
            ),
        ]
        sample_path = next((p for p in candidates if os.path.exists(p)), None)
        if sample_path is None:
            pytest.skip("samples/japanese-ja.docx not present in workspace")
        segs = extract_docx(sample_path)
        assert segs[0]["text"] == "栽培法と品種"

        with zipfile.ZipFile(sample_path, "r") as z:
            root = ET.fromstring(z.read("word/document.xml"))
        paras = list(root.iter(f"{{{W_NS}}}p"))
        p2_plan = build_docx_paragraph_plan(paras[2])
        p4_plan = build_docx_paragraph_plan(paras[4])
        p6_plan = build_docx_paragraph_plan(paras[6])

        assert p2_plan.footnote_clusters == ()
        assert p4_plan.footnote_clusters == ()
        assert p6_plan.footnote_clusters == ()
        assert re.search(r"<tag\d+>\[1\]</tag\d+>", p2_plan.chunks[-1].text)
        assert re.search(
            r"<tag\d+>\[2\]</tag\d+>\s*<tag\d+>\[3\]</tag\d+>",
            p4_plan.chunks[0].text,
        )
        assert re.search(r"<tag\d+>\[4\]</tag\d+>", p6_plan.chunks[0].text)
