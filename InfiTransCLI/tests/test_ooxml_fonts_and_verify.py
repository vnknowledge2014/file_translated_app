"""Tests for PPTX/DOCX font hygiene, icon-run sync, PDF metadata/TOC cleaning, zoom-safe DOM audit, and 4-layer verifiers."""

from __future__ import annotations

import os
import xml.etree.ElementTree as ET
import zipfile

import docx
import openpyxl
import pptx
from pptx.util import Inches
import pymupdf
import pytest

from infitrans.engine import regenerate, verify, vision
from infitrans.engine.extractor import extract_document
from infitrans.engine.reconstructor import reconstruct_document, reconstruct_plaintext

_A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _patch_zip_entries(archive_path: str, replacements: dict[str, bytes]) -> None:
    tmp = archive_path + ".patched"
    with (
        zipfile.ZipFile(archive_path, "r") as zin,
        zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zout,
    ):
        seen = set()
        for info in zin.infolist():
            if info.filename in replacements:
                zout.writestr(info, replacements[info.filename])
                seen.add(info.filename)
            else:
                zout.writestr(info, zin.read(info.filename))
        for name, data in replacements.items():
            if name not in seen:
                zout.writestr(name, data)
    os.replace(tmp, archive_path)


class TestPptxIconSyncCommentsAndFontHygiene:
    def test_material_icons_preserved_comments_translated_and_display_fonts_patched(
        self, tmp_path
    ):
        src = str(tmp_path / "deck_src.pptx")
        out = str(tmp_path / "deck_out.pptx")

        prs = pptx.Presentation()
        prs.core_properties.title = "アーキテクチャ提案書"
        slide = prs.slides.add_slide(prs.slide_layouts[6])

        # Box 1: Material Icons ligature run + Japanese prose run in the SAME paragraph
        tb1 = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(6), Inches(1))
        p1 = tb1.text_frame.paragraphs[0]
        r_icon = p1.add_run()
        r_icon.text = "hub"
        r_icon.font.name = "Material Icons"
        r_jp = p1.add_run()
        r_jp.text = "システム構成案"
        r_jp.font.name = "Rajdhani"

        # Box 2: Pure ASCII label in Rajdhani (must KEEP Rajdhani when no VI_EXT_RE chars)
        tb2 = slide.shapes.add_textbox(Inches(1), Inches(2.5), Inches(4), Inches(1))
        p2 = tb2.text_frame.paragraphs[0]
        r_ascii = p2.add_run()
        r_ascii.text = "01 / OVERVIEW"
        r_ascii.font.name = "Rajdhani"

        # Box 3: Share Tech Mono run that will receive Vietnamese extended diacritics
        tb3 = slide.shapes.add_textbox(Inches(1), Inches(4), Inches(5), Inches(1))
        p3 = tb3.text_frame.paragraphs[0]
        r_mono = p3.add_run()
        r_mono.text = "認証フロー"
        r_mono.font.name = "Share Tech Mono"

        prs.save(src)

        # Inject a legacy PPTX comment XML part and a SmartArt diagram data part
        comment_xml = (
            b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            b'<p:cmLst xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
            b'<p:cm authorId="0" idx="1"><p:pos x="0" y="0"/>'
            b"<p:text>\xe8\xa6\x81\xe7\xa2\xba\xe8\xaa\x8d\xe3\x82\xb3\xe3\x83\xa1\xe3\x83\xb3\xe3\x83\x88</p:text>"
            b"</p:cm></p:cmLst>"
        )
        diagram_xml = (
            b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            b'<dgm:dataModel xmlns:dgm="http://schemas.openxmlformats.org/drawingml/2006/diagram" '
            b'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            b'<dgm:ptLst><dgm:pt modelId="1"><dgm:t><a:bodyPr/><a:lstStyle/>'
            b"<a:p><a:r><a:t>\xe5\x9f\xba\xe7\x9b\xa4\xe5\xb1\xa4</a:t></a:r></a:p>"
            b"</dgm:t></dgm:pt></dgm:ptLst></dgm:dataModel>"
        )
        _patch_zip_entries(
            src,
            {
                "ppt/comments/comment1.xml": comment_xml,
                "ppt/diagrams/data1.xml": diagram_xml,
            },
        )

        segs = extract_document("pptx", src)
        src_texts = [s["text"] for s in segs]
        # Icon ligature "hub" MUST NOT be extracted!
        assert all("hub" not in t for t in src_texts)
        assert any("システム構成案" in t for t in src_texts)
        assert "要確認コメント" in src_texts
        assert "基盤層" in src_texts
        assert "アーキテクチャ提案書" in src_texts

        for seg in segs:
            st = seg["text"]
            if "システム構成案" in st:
                seg["translated_text"] = st.replace(
                    "システム構成案", "Đề xuất cấu trúc hệ thống"
                )
            elif "認証フロー" in st:
                seg["translated_text"] = st.replace(
                    "認証フロー", "Luồng xác thực người dùng"
                )
            elif st == "要確認コメント":
                seg["translated_text"] = "Ghi chú cần kiểm tra"
            elif st == "基盤層":
                seg["translated_text"] = "Tầng nền tảng"
            elif st == "アーキテクチャ提案書":
                seg["translated_text"] = "Đề xuất kiến trúc"
            else:
                seg["translated_text"] = st

        reconstruct_document("pptx", src, segs, out, target_lang="vi")

        rep = verify.verify_ooxml(src, out, source_lang="ja", target_lang="vi")
        assert rep.passed is True, rep.as_dict()

        with zipfile.ZipFile(out, "r") as zf:
            slide_root = ET.fromstring(zf.read("ppt/slides/slide1.xml"))
            cm_xml_out = zf.read("ppt/comments/comment1.xml").decode("utf-8")
            dgm_xml_out = zf.read("ppt/diagrams/data1.xml").decode("utf-8")

        assert "Ghi chú cần kiểm tra" in cm_xml_out
        assert "Tầng nền tảng" in dgm_xml_out

        runs = slide_root.findall(f".//{{{_A_NS}}}r")
        run_info = []
        for r in runs:
            txt = r.findtext(f"{{{_A_NS}}}t") or ""
            lat = r.find(f"{{{_A_NS}}}rPr/{{{_A_NS}}}latin")
            tf = lat.get("typeface") if lat is not None else None
            run_info.append((txt, tf))

        # Material Icons ligature 'hub' survived untouched at its exact run!
        assert ("hub", "Material Icons") in run_info
        # Rajdhani on Vietnamese extended text became Arial
        assert ("Đề xuất cấu trúc hệ thống", "Arial") in run_info
        # Rajdhani on pure ASCII text stayed Rajdhani!
        assert ("01 / OVERVIEW", "Rajdhani") in run_info
        # Share Tech Mono on Vietnamese extended text became Courier New
        assert ("Luồng xác thực người dùng", "Courier New") in run_info


class TestDocxFontHygieneAndCoreProps:
    def test_docx_strips_eastasia_hint_maps_jp_fonts_and_translates_core(
        self, tmp_path
    ):
        src = str(tmp_path / "doc_src.docx")
        out = str(tmp_path / "doc_out.docx")

        d = docx.Document()
        d.core_properties.title = "業務マニュアル"
        p = d.add_paragraph()
        r = p.add_run("運用手順書")
        r.font.name = "ＭＳ 明朝"
        d.save(src)

        # Inject w:hint="eastAsia" and w:eastAsia="ＭＳ 明朝" into word/document.xml
        with zipfile.ZipFile(src, "r") as zf:
            doc_xml = zf.read("word/document.xml").decode("utf-8")
        doc_xml = doc_xml.replace(
            'w:ascii="ＭＳ 明朝"',
            'w:ascii="ＭＳ 明朝" w:eastAsia="ＭＳ 明朝" w:hint="eastAsia" w:eastAsiaTheme="minorEastAsia"',
        )
        _patch_zip_entries(src, {"word/document.xml": doc_xml.encode("utf-8")})

        segs = extract_document("docx", src)
        for seg in segs:
            if seg["text"] == "業務マニュアル":
                seg["translated_text"] = "Tài liệu nghiệp vụ"
            elif seg["text"] == "運用手順書":
                seg["translated_text"] = "Quy trình vận hành hệ thống"
            else:
                seg["translated_text"] = seg["text"]

        reconstruct_document("docx", src, segs, out, target_lang="vi")

        rep = verify.verify_ooxml(src, out, source_lang="ja", target_lang="vi")
        assert rep.passed is True, rep.as_dict()

        with zipfile.ZipFile(out, "r") as zf:
            out_doc_xml = zf.read("word/document.xml")
        root = ET.fromstring(out_doc_xml)
        rfonts = root.findall(f".//{{{_W_NS}}}rFonts")
        assert rfonts
        for rf in rfonts:
            assert rf.get(f"{{{_W_NS}}}hint") is None
            assert rf.get(f"{{{_W_NS}}}eastAsiaTheme") is None
        assert any(
            rf.get(f"{{{_W_NS}}}ascii") == "Times New Roman" for rf in rfonts
        )


class TestPdfMetadataCleaningAndDomAudit:
    def test_clean_pdf_metadata_and_toc_removes_cjk_while_keeping_author(
        self, tmp_path
    ):
        pdf_path = str(tmp_path / "meta.pdf")
        doc = pymupdf.open()
        page = doc.new_page(width=400, height=300)
        page.insert_text((30, 50), "Bao cao cau hinh", fontsize=12)
        doc.set_metadata(
            {
                "title": "システム構成案",
                "subject": "インフラ設計",
                "keywords": "クラウド,AWS",
                "author": "Tanaka Taro",
            }
        )
        doc.set_toc([[1, "第1章 概要", 1], [1, "Chapter 2", 1]])
        doc.save(pdf_path)
        doc.close()

        # Before cleaning, check_pdf_metadata flags residue
        chk_before = verify.check_pdf_metadata(pdf_path, "ja")
        assert chk_before.passed is False

        with pymupdf.open(pdf_path) as d2:
            vision.clean_pdf_metadata_and_toc(
                d2,
                [{"text": "第1章 概要", "translated_text": "Chương 1 Tổng quan"}],
                source_lang="ja",
                out_path=pdf_path,
            )
            cleaned_bytes = d2.tobytes()
        with open(pdf_path, "wb") as fh:
            fh.write(cleaned_bytes)

        chk_after = verify.check_pdf_metadata(pdf_path, "ja")
        assert chk_after.passed is True
        with pymupdf.open(pdf_path) as d3:
            assert d3.metadata["author"] == "Tanaka Taro"
            assert d3.metadata["title"] == "Chương 1 Tổng quan"
            assert d3.metadata["subject"] == ""
            assert d3.get_toc() == [[1, "Chương 1 Tổng quan", 1], [1, "Chapter 2", 1]]

    def test_zoom_safe_dom_audit_on_1440x2755_and_autofit_compaction(self):
        try:
            browser = regenerate.resolve_browser()
        except regenerate.RegenerateUnavailableError as exc:
            pytest.skip(str(exc))

        w, h = 1440, 2755  # Exceeds _MAX_LAYOUT=2000 -> injects html { zoom: 0.72595 }
        clean_html = (
            "<!doctype html><html><head><meta charset='utf-8'></head>"
            "<body style='margin:0;padding:24px;box-sizing:border-box;position:relative;"
            "width:1440px;height:2755px;'>"
            "<h1>Trang quản trị người dùng</h1>"
            "<input type='text' style='width:340px' value='Nhập mã nhân viên'>"
            "<footer style='position:absolute;bottom:16px;left:24px;'>Bản quyền 2026</footer>"
            "</body></html>"
        )
        prep_clean, lw, lh, scale = regenerate._prepare_html(clean_html, w, h)
        assert scale > 1.0  # confirms CSS zoom is active
        aud_clean = regenerate.audit_dom_layout(prep_clean, lw, lh, browser=browser)
        assert aud_clean["available"] is True
        assert aud_clean["overflow_y_px"] <= 2.0
        assert aud_clean["clipped_inputs"] == 0
        assert regenerate._needs_dom_compaction(aud_clean) is False

        overflow_html = (
            "<!doctype html><html><head><meta charset='utf-8'></head>"
            "<body style='margin:0;padding:24px;box-sizing:border-box;'>"
            "<div style='height:3300px;'>Nội dung vượt quá chiều cao trang</div>"
            "<input type='text' style='width:55px;font-size:16px' "
            "value='Nhập địa chỉ thư điện tử công ty của nhân viên mới'>"
            "</body></html>"
        )
        # Bypass _with_font_floor input pre-widening to directly test live canvas input-clipping detection
        prep_ov_raw = overflow_html.replace(
            "</head>", f"<style>html {{ zoom: {1.0 / scale:.8f}; }}</style></head>"
        )
        aud_ov = regenerate.audit_dom_layout(prep_ov_raw, lw, lh, browser=browser)
        assert aud_ov["available"] is True
        assert aud_ov["overflow_y_px"] > 100.0
        assert aud_ov["clipped_inputs"] >= 1
        assert regenerate._needs_dom_compaction(aud_ov) is True

        compacted = regenerate._apply_autofit_style(overflow_html, aud_ov, float(h))
        assert 'id="infitrans-autofit"' in compacted
        # Idempotent on repeat application
        assert regenerate._apply_autofit_style(compacted, aud_ov, float(h)) == compacted


class TestVerifierPlantedDefects:
    def test_verify_ooxml_catches_planted_schema_dv_residue_and_font_defects(
        self, tmp_path
    ):
        src = str(tmp_path / "base.xlsx")
        bad = str(tmp_path / "bad.xlsx")
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Sheet1"
        ws["A1"] = "Hello"
        dv = openpyxl.worksheet.datavalidation.DataValidation(
            type="list",
            formula1='"' + ",".join([f"Mục lựa chọn dài số {i}" for i in range(20)]) + '"',
        )
        ws.add_data_validation(dv)
        dv.add("A2:A5")
        wb.save(src)
        wb.save(bad)

        # Plant wrong CT_Workbook order (<calcPr> before <definedNames>) + >255 inline DV + Japanese residue + JP font
        with zipfile.ZipFile(bad, "r") as zf:
            wb_xml = zf.read("xl/workbook.xml").decode("utf-8")
            sh_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
            st_xml = zf.read("xl/styles.xml").decode("utf-8")
            sst_xml = (
                zf.read("xl/sharedStrings.xml").decode("utf-8")
                if "xl/sharedStrings.xml" in zf.namelist()
                else ""
            )

        wb_xml = wb_xml.replace(
            "</sheets>",
            '</sheets><calcPr calcId="1"/><definedNames><definedName name="_x">Sheet1!$A$1</definedName></definedNames>',
        )
        st_xml = st_xml.replace("Calibri", "ＭＳ Ｐゴシック")
        updates = {
            "xl/workbook.xml": wb_xml.encode("utf-8"),
            "xl/styles.xml": st_xml.encode("utf-8"),
        }
        if sst_xml:
            updates["xl/sharedStrings.xml"] = sst_xml.replace(
                "Hello", "Hello 残存テキスト"
            ).encode("utf-8")
        else:
            updates["xl/worksheets/sheet1.xml"] = sh_xml.replace(
                "Hello", "Hello 残存テキスト"
            ).encode("utf-8")
        _patch_zip_entries(bad, updates)

        rep = verify.verify_ooxml(src, bad, source_lang="ja", target_lang="vi")
        assert rep.passed is False
        by_name = {c.name: c for c in rep.checks}
        assert by_name["ooxml_spec"].passed is False
        assert "CT_Workbook" in by_name["ooxml_spec"].detail
        assert "255 UTF-16" in by_name["ooxml_spec"].detail
        assert by_name["residue"].passed is False
        assert by_name["fonts"].passed is False

    def test_verify_plaintext_passes_clean_and_flags_line_drift_or_residue(
        self, tmp_path
    ):
        src = tmp_path / "src.csv"
        clean = tmp_path / "clean.csv"
        bad_drift = tmp_path / "drift.csv"
        bad_empty = tmp_path / "empty.csv"

        src.write_text("ID,名前\n1,田中\n2,佐藤\n", encoding="utf-8")
        segs = extract_document("csv", str(src))
        for s in segs:
            s["translated_text"] = (
                s["text"]
                .replace("名前", "Họ tên")
                .replace("田中", "Tanaka")
                .replace("佐藤", "Sato")
            )
        reconstruct_plaintext(str(src), segs, str(clean))

        rep_ok = verify.verify_plaintext(str(src), str(clean), source_lang="ja")
        assert rep_ok.passed is True, rep_ok.as_dict()

        bad_drift.write_text("ID,Họ tên\n1,Tanaka 残り\n", encoding="utf-8")
        rep_drift = verify.verify_plaintext(str(src), str(bad_drift), source_lang="ja")
        assert rep_drift.passed is False
        names_failed = {c.name for c in rep_drift.checks if not c.passed}
        assert "line_parity" in names_failed
        assert "residue" in names_failed

        bad_empty.write_text("   \n", encoding="utf-8")
        rep_empty = verify.verify_plaintext(str(src), str(bad_empty), source_lang="ja")
        assert rep_empty.passed is False


class TestMetadataInheritedFontsChartsAndLangRouting:
    def test_docprops_core_all_five_metadata_fields_roundtrip(self, tmp_path):
        src = str(tmp_path / "core5_src.docx")
        out = str(tmp_path / "core5_out.docx")
        bad_cat = str(tmp_path / "core5_bad_cat.docx")

        doc = docx.Document()
        doc.add_paragraph("システム概要")
        cp = doc.core_properties
        cp.title = "設計書タイトル"
        cp.subject = "基本設計対象"
        cp.comments = "詳細説明テキスト"
        cp.keywords = "設計, 仕様書"
        cp.category = "技術ドキュメント"
        doc.save(src)

        segs = extract_document("docx", src)
        texts = {s["text"] for s in segs}
        assert {
            "システム概要",
            "設計書タイトル",
            "基本設計対象",
            "詳細説明テキスト",
            "設計, 仕様書",
            "技術ドキュメント",
        }.issubset(texts)

        for seg in segs:
            seg["translated_text"] = f"Bản dịch ({len(seg['text'])})"

        reconstruct_document("docx", src, segs, out, target_lang="vi")
        rep = verify.verify_ooxml(src, out, source_lang="ja", target_lang="vi")
        assert rep.passed is True, rep.as_dict()

        doc_out = docx.Document(out)
        assert "Bản dịch" in doc_out.core_properties.comments
        assert "Bản dịch" in doc_out.core_properties.keywords
        assert "Bản dịch" in doc_out.core_properties.category

        # Leaving cp:category untranslated must be flagged by verify_ooxml
        doc_bad = docx.Document(out)
        doc_bad.core_properties.category = "未翻訳カテゴリ名リスト一覧表"
        doc_bad.save(bad_cat)
        rep_bad = verify.verify_ooxml(src, bad_cat, source_lang="ja", target_lang="vi")
        assert rep_bad.passed is False
        res_chk = next(c for c in rep_bad.checks if c.name == "residue")
        assert res_chk.passed is False

    def test_pptx_inherited_theme_and_lststyle_non_vi_display_fonts(self, tmp_path):
        src = str(tmp_path / "inh_src.pptx")
        out = str(tmp_path / "inh_out.pptx")
        unpatched = str(tmp_path / "inh_unpatched.pptx")

        prs = pptx.Presentation()
        slide = prs.slides.add_slide(prs.slide_layouts[1])
        slide.shapes.title.text = "成長率目標"
        slide.placeholders[1].text = "技術スキル一覧"
        tb_ascii = slide.shapes.add_textbox(Inches(1), Inches(5), Inches(4), Inches(0.8))
        tb_ascii.text_frame.paragraphs[0].text = "章番号"
        prs.save(src)

        # Patch theme1.xml so majorFont=Rajdhani, minorFont=Share Tech Mono (runs have NO local <a:latin>)
        with zipfile.ZipFile(src, "r") as zf:
            t_xml = zf.read("ppt/theme/theme1.xml").decode("utf-8")
        t_xml = t_xml.replace(
            '<a:majorFont><a:latin typeface="Calibri"',
            '<a:majorFont><a:latin typeface="Rajdhani"',
            1,
        ).replace(
            '<a:minorFont><a:latin typeface="Calibri"',
            '<a:minorFont><a:latin typeface="Share Tech Mono"',
            1,
        )
        _patch_zip_entries(src, {"ppt/theme/theme1.xml": t_xml.encode("utf-8")})

        segs = extract_document("pptx", src)
        for seg in segs:
            if seg["text"] == "成長率目標":
                # Uses only Latin Extended-A ă (\u0103) to guard VI_EXT_RE + theme inheritance
                seg["translated_text"] = "Tăng 200% sau 5 năm"
            elif seg["text"] == "技術スキル一覧":
                # Uses ĩ (\u0129) + ă (\u0103)
                seg["translated_text"] = "Kĩ năng phát triển"
            elif seg["text"] == "章番号":
                seg["translated_text"] = "01 / ARCHITECTURE"
            else:
                seg["translated_text"] = seg["text"]

        reconstruct_document("pptx", src, segs, out, target_lang="vi")
        rep = verify.verify_ooxml(src, out, source_lang="ja", target_lang="vi")
        assert rep.passed is True, rep.as_dict()

        with zipfile.ZipFile(out, "r") as zf:
            s1_root = ET.fromstring(zf.read("ppt/slides/slide1.xml"))
        run_fonts: dict[str, str] = {}
        for r in s1_root.iter(f"{{{_A_NS}}}r"):
            txt = "".join(t.text or "" for t in r.findall(f"{{{_A_NS}}}t"))
            lat = r.find(f"{{{_A_NS}}}rPr/{{{_A_NS}}}latin")
            run_fonts[txt] = lat.get("typeface", "") if lat is not None else ""

        assert run_fonts["Tăng 200% sau 5 năm"] == "Arial"
        assert run_fonts["Kĩ năng phát triển"] == "Courier New"
        # Pure ASCII run keeps inherited theme display font
        assert run_fonts["01 / ARCHITECTURE"] == ""

        # Verify that stripping the local <a:latin> override on the VI run fails verify_ooxml
        with zipfile.ZipFile(out, "r") as zf:
            s1_raw = zf.read("ppt/slides/slide1.xml").decode("utf-8")
        import shutil  # noqa: PLC0415

        shutil.copy2(out, unpatched)
        _patch_zip_entries(
            unpatched,
            {
                "ppt/slides/slide1.xml": s1_raw.replace(
                    'typeface="Arial"', 'typeface="+mj-lt"'
                ).encode("utf-8")
            },
        )
        rep_bad = verify.verify_ooxml(src, unpatched, source_lang="ja", target_lang="vi")
        assert rep_bad.passed is False
        f_chk = next(c for c in rep_bad.checks if c.name == "fonts")
        assert f_chk.passed is False

    def test_docx_inherited_style_non_vi_display_font(self, tmp_path):
        src = str(tmp_path / "style_inh.docx")
        out = str(tmp_path / "style_inh_vi.docx")
        unpatched = str(tmp_path / "style_inh_bad.docx")

        doc = docx.Document()
        h = doc.add_heading("成長スキル", level=1)
        doc.styles["Heading 1"].font.name = "Rajdhani"
        for r in h.runs:
            r.font.name = None
        doc.save(src)

        segs = extract_document("docx", src)
        for seg in segs:
            seg["translated_text"] = "Tăng kĩ năng"
        reconstruct_document("docx", src, segs, out, target_lang="vi")
        rep = verify.verify_ooxml(src, out, source_lang="ja", target_lang="vi")
        assert rep.passed is True, rep.as_dict()

        with zipfile.ZipFile(out, "r") as zf:
            d_root = ET.fromstring(zf.read("word/document.xml"))
        rfonts = d_root.findall(f".//{{{_W_NS}}}rFonts")
        assert any(rf.get(f"{{{_W_NS}}}ascii") == "Arial" for rf in rfonts)

        # Stripping local <w:rFonts> so Heading 1 inherits Rajdhani must fail verify_ooxml
        import shutil  # noqa: PLC0415

        shutil.copy2(out, unpatched)
        with zipfile.ZipFile(unpatched, "r") as zf:
            d_raw = zf.read("word/document.xml").decode("utf-8")
        _patch_zip_entries(
            unpatched,
            {
                "word/document.xml": d_raw.replace(
                    'w:ascii="Arial" w:hAnsi="Arial"', ""
                ).encode("utf-8")
            },
        )
        rep_bad = verify.verify_ooxml(src, unpatched, source_lang="ja", target_lang="vi")
        assert rep_bad.passed is False
        assert next(c for c in rep_bad.checks if c.name == "fonts").passed is False

    def test_pptx_chart_string_caches_and_smartart_drawing_residue(self, tmp_path):
        from pptx.chart.data import CategoryChartData  # noqa: PLC0415
        from pptx.enum.chart import XL_CHART_TYPE  # noqa: PLC0415

        src = str(tmp_path / "chart_src.pptx")
        out = str(tmp_path / "chart_out.pptx")
        bad_diag = str(tmp_path / "chart_bad_diag.pptx")

        prs = pptx.Presentation()
        slide = prs.slides.add_slide(prs.slide_layouts[5])
        slide.shapes.title.text = "売上レポート"
        cd = CategoryChartData()
        cd.categories = ["東京支店", "大阪支店"]
        cd.add_series("売上実績", (120, 150))
        slide.shapes.add_chart(
            XL_CHART_TYPE.COLUMN_CLUSTERED,
            Inches(1),
            Inches(2),
            Inches(6),
            Inches(4),
            cd,
        )
        prs.save(src)

        segs = extract_document("pptx", src)
        texts = {s["text"] for s in segs}
        assert {"売上レポート", "東京支店", "大阪支店", "売上実績"}.issubset(texts)

        mapping = {
            "売上レポート": "Báo cáo doanh thu",
            "東京支店": "Chi nhánh Tokyo",
            "大阪支店": "Chi nhánh Osaka",
            "売上実績": "Doanh thu thực tế",
        }
        for seg in segs:
            seg["translated_text"] = mapping.get(seg["text"], seg["text"])

        reconstruct_document("pptx", src, segs, out, target_lang="vi")
        rep = verify.verify_ooxml(src, out, source_lang="ja", target_lang="vi")
        assert rep.passed is True, rep.as_dict()

        with zipfile.ZipFile(out, "r") as zf:
            chart_xml = zf.read("ppt/charts/chart1.xml").decode("utf-8")
        assert "Chi nhánh Tokyo" in chart_xml
        assert "Chi nhánh Osaka" in chart_xml
        assert "Doanh thu thực tế" in chart_xml
        assert "<c:v>120</c:v>" in chart_xml and "<c:v>150</c:v>" in chart_xml

        # Plant untranslated SmartArt cached drawing1.xml and confirm verify_ooxml catches it
        import shutil  # noqa: PLC0415

        shutil.copy2(out, bad_diag)
        smartart_drawing_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<dsp:drawing xmlns:dsp="http://schemas.microsoft.com/office/drawing/2008/diagram" '
            f'xmlns:a="{_A_NS}">'
            "<dsp:spTree><dsp:sp><dsp:txBody><a:bodyPr/><a:p><a:r>"
            "<a:t>未翻訳のスマートアート図解テキスト一覧表</a:t>"
            "</a:r></a:p></dsp:txBody></dsp:sp></dsp:spTree></dsp:drawing>"
        ).encode("utf-8")
        _patch_zip_entries(bad_diag, {"ppt/diagrams/drawing1.xml": smartart_drawing_xml})
        rep_diag = verify.verify_ooxml(src, bad_diag, source_lang="ja", target_lang="vi")
        assert rep_diag.passed is False
        assert next(c for c in rep_diag.checks if c.name == "residue").passed is False

    def test_hangul_target_lang_resolution_and_xliff_target_lang_detection(
        self, tmp_path
    ):
        from infitrans.engine.reconstructor._ooxml import (  # noqa: PLC0415
            resolve_effective_target_lang,
        )
        from infitrans.engine.xliff import detect_xliff_target_lang  # noqa: PLC0415

        assert (
            resolve_effective_target_lang(
                None, {"設計書": "시스템 아키텍처 설계 문서입니다"}
            )
            == "ko"
        )
        assert (
            resolve_effective_target_lang(None, {"設計書": "系统架构设计文档说明"})
            == "zh"
        )

        xlf12 = tmp_path / "sample12.xlf"
        xlf12.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<xliff version="1.2" xmlns="urn:oasis:names:tc:xliff:document:1.2">'
            '<file source-language="ja" target-language="en" datatype="plaintext" original="doc">'
            "<body/></file></xliff>",
            encoding="utf-8",
        )
        assert detect_xliff_target_lang(str(xlf12)) == "en"

        xlf21 = tmp_path / "sample21.xlf"
        xlf21.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<xliff version="2.1" srcLang="ja" trgLang="ko" '
            'xmlns="urn:oasis:names:tc:xliff:document:2.0"/>',
            encoding="utf-8",
        )
        assert detect_xliff_target_lang(str(xlf21)) == "ko"


class TestRegenerateAutofitRollbackAndPdfDimensions:
    def test_direct_clamped_audit_zero_margin_rollback_positive_compaction_and_fractional_pdf(
        self, tmp_path
    ):
        try:
            browser = regenerate.resolve_browser()
        except regenerate.RegenerateUnavailableError:
            pytest.skip("no headless Chromium available")

        # Bug 2b: Direct call with unclamped 1440x2755 (as_pdf=True style) clamps internally
        zero_margin_html = (
            "<!doctype html><html><head><meta charset='utf-8'>"
            "<style>*{margin:0;padding:0;box-sizing:border-box}</style></head>"
            "<body><section class='card'><p style='line-height:1.1'>Đoạn mở đầu sát lề</p>"
            "<div style='height:3100px'>Khối cố định vượt khung</div>"
            "</section></body></html>"
        )
        direct_aud = regenerate.audit_dom_layout(
            zero_margin_html, 1440, 2755, browser=browser
        )
        assert direct_aud["available"] is True
        assert direct_aud["overflow_y_px"] > 50.0

        # Bug 2a: Zero margins/paddings are never inflated, and un-compactable fixed height rolls back
        rolled_html, rolled_aud = regenerate._compact_html_with_rollback(
            zero_margin_html, 1440, 2755, browser=browser
        )
        assert rolled_html == zero_margin_html
        assert rolled_aud["compacted"] is False
        assert 'id="infitrans-autofit"' not in rolled_html

        # Bug 2a + 2c: Positive spacing on tall 1440x2755 page compacts in zoomed lh space and reduces overflow
        cards = "".join(
            f"<section style='padding:26px 20px;margin-bottom:26px'>"
            f"<p style='margin:18px 0;line-height:1.75;font-size:22px'>"
            f"Nội dung báo cáo phân tích chi tiết hạng mục kiểm định số {i} cho hệ thống quản trị."
            f"</p></section>"
            for i in range(40)
        )
        spacious_html = (
            "<!doctype html><html><head><meta charset='utf-8'></head>"
            f"<body style='margin:0;padding:24px'>{cards}</body></html>"
        )
        prep_sp, lw_sp, lh_sp, _ = regenerate._prepare_html(spacious_html, 1440, 2755)
        before_sp = regenerate.audit_dom_layout(prep_sp, lw_sp, lh_sp, browser=browser)
        assert before_sp["overflow_y_px"] > 20.0

        comp_html, comp_aud = regenerate._compact_html_with_rollback(
            spacious_html, 1440, 2755, browser=browser
        )
        assert comp_aud["compacted"] is True
        assert 'id="infitrans-autofit"' in comp_html
        assert comp_aud["overflow_y_px"] < before_sp["overflow_y_px"]

        # Bug 2d: Fractional A4 PDF dimensions (595.28 x 841.89pt) preserved without int() truncation
        out_pdf = str(tmp_path / "exact_a4.pdf")
        a4_html = regenerate._page_wrapper(
            595.28, 841.89, ["<div style='padding:24pt'>Báo cáo chuẩn A4</div>"]
        )
        regenerate.render(a4_html, out_pdf, 595.28, 841.89, as_pdf=True)
        with pymupdf.open(out_pdf) as pdoc:
            assert len(pdoc) == 1
            assert abs(pdoc[0].rect.width - 595.28) < 0.02
            assert abs(pdoc[0].rect.height - 841.89) < 0.02


class TestDocxCtRprNestedRunsAndFontTable:
    def test_ct_rpr_order_nested_hyperlink_ins_sdt_runs_and_fonttable_dedup(
        self, tmp_path
    ):
        import shutil  # noqa: PLC0415

        src = str(tmp_path / "nested_src.docx")
        out = str(tmp_path / "nested_out.docx")

        doc = docx.Document()
        doc.add_paragraph("通常の段落")
        doc.save(src)

        with zipfile.ZipFile(src, "r") as zf:
            names = set(zf.namelist())
            styles_xml = zf.read("word/styles.xml").decode("utf-8")
            doc_xml = zf.read("word/document.xml").decode("utf-8")
            ct_xml = zf.read("[Content_Types].xml").decode("utf-8")
            doc_rels = zf.read("word/_rels/document.xml.rels").decode("utf-8")

        # Add character style DispChar with Rajdhani
        char_style = (
            '<w:style w:type="character" w:styleId="DispChar">'
            '<w:name w:val="DispChar"/>'
            '<w:rPr><w:rFonts w:ascii="Rajdhani" w:hAnsi="Rajdhani"/></w:rPr>'
            "</w:style>"
        )
        styles_xml = styles_xml.replace("</w:styles>", char_style + "</w:styles>")

        # Add hyperlink relationship rId99
        doc_rels = doc_rels.replace(
            "</Relationships>",
            '<Relationship Id="rId99" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" '
            'Target="https://example.com" TargetMode="External"/></Relationships>',
        )

        # Build document.xml with:
        # 1) <w:r> having <w:rPr><w:rStyle w:val="DispChar"/></w:rPr> (no <w:rFonts>) -> Bug 3a
        # 2) <w:hyperlink r:id="rId99"><w:r>... -> Bug 3b
        # 3) <w:ins><w:r>... -> Bug 3b
        # 4) <w:sdt><w:sdtContent><w:r>... -> Bug 3b
        custom_body = (
            '<w:body>'
            '<w:p><w:r><w:rPr><w:rStyle w:val="DispChar"/></w:rPr>'
            "<w:t>見出しテキスト</w:t></w:r></w:p>"
            '<w:p><w:pPr><w:rPr><w:rFonts w:ascii="Rajdhani" w:hAnsi="Rajdhani"/></w:rPr></w:pPr>'
            '<w:hyperlink r:id="rId99"><w:r><w:t>リンク文字列</w:t></w:r></w:hyperlink>'
            '<w:ins w:id="1" w:author="A"><w:r><w:t>挿入テキスト</w:t></w:r></w:ins>'
            "<w:sdt><w:sdtContent><w:r><w:t>構造化タグ</w:t></w:r></w:sdtContent></w:sdt>"
            "</w:p></w:body>"
        )
        if "xmlns:r=" not in doc_xml:
            doc_xml = doc_xml.replace(
                "<w:document",
                '<w:document xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"',
                1,
            )
        doc_xml = (
            doc_xml[: doc_xml.index("<w:body")]
            + custom_body
            + doc_xml[doc_xml.index("</w:body>") + len("</w:body>") :]
        )

        # Build word/fontTable.xml containing BOTH MS Mincho AND existing Times New Roman -> Bug 3c
        font_table_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<w:fonts xmlns:w="{_W_NS}">'
            '<w:font w:name="Times New Roman"><w:charset w:val="00"/></w:font>'
            '<w:font w:name="MS Mincho"><w:altName w:val="ＭＳ 明朝"/><w:charset w:val="80"/></w:font>'
            '<w:font w:name="Yu Gothic"><w:charset w:val="80"/></w:font>'
            "</w:fonts>"
        )
        if "word/fontTable.xml" not in names and "fontTable.xml" not in ct_xml:
            ct_xml = ct_xml.replace(
                "</Types>",
                '<Override PartName="/word/fontTable.xml" '
                'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.fontTable+xml"/></Types>',
            )
        if "fontTable.xml" not in doc_rels:
            doc_rels = doc_rels.replace(
                "</Relationships>",
                '<Relationship Id="rId98" '
                'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/fontTable" '
                'Target="fontTable.xml"/></Relationships>',
            )

        _patch_zip_entries(
            src,
            {
                "word/styles.xml": styles_xml.encode("utf-8"),
                "word/document.xml": doc_xml.encode("utf-8"),
                "word/fontTable.xml": font_table_xml.encode("utf-8"),
                "word/_rels/document.xml.rels": doc_rels.encode("utf-8"),
                "[Content_Types].xml": ct_xml.encode("utf-8"),
            },
        )

        segs = extract_document("docx", src)
        seg_texts = {s["text"] for s in segs}
        assert {"見出しテキスト", "リンク文字列", "挿入テキスト", "構造化タグ"}.issubset(
            seg_texts
        )

        mapping = {
            "見出しテキスト": "Tiêu đề kiểm định tiếng Việt",
            "リンク文字列": "Liên kết trực tuyến",
            "挿入テキスト": "Nội dung bổ sung",
            "構造化タグ": "Thẻ cấu trúc",
        }
        for seg in segs:
            seg["translated_text"] = mapping.get(seg["text"], "Đã dịch")

        reconstruct_document("docx", src, segs, out, target_lang="vi")
        rep = verify.verify_ooxml(src, out, source_lang="ja", target_lang="vi")
        assert rep.passed is True, rep.as_dict()

        with zipfile.ZipFile(out, "r") as zf:
            out_doc_root = ET.fromstring(zf.read("word/document.xml"))
            out_ft_txt = zf.read("word/fontTable.xml").decode("utf-8")
            out_ft_root = ET.fromstring(out_ft_txt)

        # Bug 3a: <w:rStyle> strictly precedes <w:rFonts> inside every <w:rPr>
        for rpr in out_doc_root.iter(f"{{{_W_NS}}}rPr"):
            tags = [ch.tag.rsplit("}", 1)[-1] for ch in rpr]
            if "rStyle" in tags and "rFonts" in tags:
                assert tags.index("rStyle") < tags.index("rFonts")

        # Bug 3c: Zero MS Mincho / Yu Gothic and no duplicate Times New Roman in word/fontTable.xml
        assert "MS Mincho" not in out_ft_txt
        assert "ＭＳ 明朝" not in out_ft_txt
        assert "Yu Gothic" not in out_ft_txt
        ft_names = [
            el.get(f"{{{_W_NS}}}name") or el.get("name")
            for el in out_ft_root.findall(f"{{{_W_NS}}}font")
        ]
        assert ft_names.count("Times New Roman") == 1
        assert ft_names.count("Arial") == 1

        # Verify planted <w:rFonts> BEFORE <w:rStyle> fails Layer 2 ooxml_spec
        bad_order = str(tmp_path / "bad_rpr_order.docx")
        shutil.copy2(out, bad_order)
        bad_doc_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<w:document xmlns:w="{_W_NS}"><w:body><w:p><w:r>'
            '<w:rPr><w:rFonts w:ascii="Arial" w:hAnsi="Arial"/>'
            '<w:rStyle w:val="DispChar"/></w:rPr>'
            "<w:t>Tiêu đề kiểm định</w:t></w:r></w:p></w:body></w:document>"
        )
        _patch_zip_entries(bad_order, {"word/document.xml": bad_doc_xml.encode("utf-8")})
        rep_order = verify.verify_ooxml(src, bad_order, source_lang="ja", target_lang="vi")
        assert rep_order.passed is False
        assert "<w:rStyle> after <w:rFonts>" in next(
            c for c in rep_order.checks if c.name == "ooxml_spec"
        ).detail

        # Verify planted MS Mincho in word/fontTable.xml fails Layer 4 fonts
        bad_ft = str(tmp_path / "bad_ft.docx")
        shutil.copy2(out, bad_ft)
        _patch_zip_entries(bad_ft, {"word/fontTable.xml": font_table_xml.encode("utf-8")})
        rep_ft = verify.verify_ooxml(src, bad_ft, source_lang="ja", target_lang="vi")
        assert rep_ft.passed is False
        assert "word/fontTable.xml" in next(
            c for c in rep_ft.checks if c.name == "fonts"
        ).detail


class TestVerifyOoxmlExtendedLayers:
    def test_non_list_dv_app_titles_master_footer_eastasia_and_hyperlink_vi_leak(
        self, tmp_path
    ):
        import shutil  # noqa: PLC0415

        # 1. Non-list dataValidation error/prompt residue + docProps/app.xml TitlesOfParts residue
        x_src = str(tmp_path / "v_src.xlsx")
        x_clean = str(tmp_path / "v_clean.xlsx")
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Sheet1"
        ws["A1"] = "Gia tri"
        wb.save(x_src)
        shutil.copy2(x_src, x_clean)
        assert verify.verify_ooxml(x_src, x_clean, source_lang="ja", target_lang="vi").passed

        x_bad_dv = str(tmp_path / "v_bad_dv.xlsx")
        shutil.copy2(x_clean, x_bad_dv)
        with zipfile.ZipFile(x_bad_dv, "r") as zf:
            sh_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
        sh_xml = sh_xml.replace(
            "</worksheet>",
            '<dataValidations count="1">'
            '<dataValidation type="whole" operator="between" sqref="A2:A10" '
            'errorTitle="入力エラー" error="整数を入力してください">'
            "<formula1>1</formula1><formula2>100</formula2>"
            "</dataValidation></dataValidations></worksheet>",
        )
        _patch_zip_entries(x_bad_dv, {"xl/worksheets/sheet1.xml": sh_xml.encode("utf-8")})
        rep_dv = verify.verify_ooxml(x_src, x_bad_dv, source_lang="ja", target_lang="vi")
        assert rep_dv.passed is False
        assert ".dv." in next(c for c in rep_dv.checks if c.name == "residue").detail

        x_bad_app = str(tmp_path / "v_bad_app.xlsx")
        shutil.copy2(x_clean, x_bad_app)
        app_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties" '
            'xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">'
            '<HeadingPairs><vt:vector size="2" baseType="variant">'
            "<vt:variant><vt:lpstr>Worksheets</vt:lpstr></vt:variant>"
            "<vt:variant><vt:i4>1</vt:i4></vt:variant></vt:vector></HeadingPairs>"
            '<TitlesOfParts><vt:vector size="1" baseType="lpstr">'
            "<vt:lpstr>未翻訳シート名</vt:lpstr></vt:vector></TitlesOfParts>"
            "</Properties>"
        )
        _patch_zip_entries(x_bad_app, {"docProps/app.xml": app_xml.encode("utf-8")})
        rep_app = verify.verify_ooxml(x_src, x_bad_app, source_lang="ja", target_lang="vi")
        assert rep_app.passed is False
        assert "docProps/app.xml" in next(
            c for c in rep_app.checks if c.name == "residue"
        ).detail

        # 2. PPTX slideMaster non-placeholder shape residue caught while placeholder prompt ignored
        p_src = str(tmp_path / "m_src.pptx")
        p_bad = str(tmp_path / "m_bad.pptx")
        prs = pptx.Presentation()
        s = prs.slides.add_slide(prs.slide_layouts[5])
        s.shapes.title.text = "Báo cáo tổng kết"
        prs.save(p_src)
        assert verify.verify_ooxml(p_src, p_src, source_lang="ja", target_lang="vi").passed

        shutil.copy2(p_src, p_bad)
        with zipfile.ZipFile(p_bad, "r") as zf:
            sm_xml = zf.read("ppt/slideMasters/slideMaster1.xml").decode("utf-8")
        non_ph_footer = (
            "<p:sp><p:nvSpPr><p:cNvPr id=\"999\" name=\"CustomFooter\"/><p:cNvSpPr/><p:nvPr/></p:nvSpPr>"
            "<p:spPr/><p:txBody><a:bodyPr/><a:lstStyle/><a:p><a:r><a:t>社外秘フッター</a:t></a:r></a:p></p:txBody></p:sp>"
        )
        sm_xml = sm_xml.replace("</p:spTree>", non_ph_footer + "</p:spTree>")
        _patch_zip_entries(
            p_bad, {"ppt/slideMasters/slideMaster1.xml": sm_xml.encode("utf-8")}
        )
        rep_sm = verify.verify_ooxml(p_src, p_bad, source_lang="ja", target_lang="vi")
        assert rep_sm.passed is False
        assert "ppt/slideMasters/" in next(
            c for c in rep_sm.checks if c.name == "residue"
        ).detail

        # 3. DOCX w:eastAsia="MS Mincho" and unpatched <w:hyperlink> VI display font caught
        d_src = str(tmp_path / "d_src.docx")
        d_bad_ea = str(tmp_path / "d_bad_ea.docx")
        d_bad_hl = str(tmp_path / "d_bad_hl.docx")
        ddoc = docx.Document()
        ddoc.add_paragraph("Nội dung chuẩn")
        ddoc.save(d_src)
        shutil.copy2(d_src, d_bad_ea)
        ea_doc_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<w:document xmlns:w="{_W_NS}"><w:body><w:p><w:r>'
            '<w:rPr><w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" '
            'w:eastAsia="MS Mincho"/></w:rPr>'
            "<w:t>Nội dung chuẩn</w:t></w:r></w:p></w:body></w:document>"
        )
        _patch_zip_entries(d_bad_ea, {"word/document.xml": ea_doc_xml.encode("utf-8")})
        rep_ea = verify.verify_ooxml(d_src, d_bad_ea, source_lang="ja", target_lang="vi")
        assert rep_ea.passed is False
        assert "eastAsia='MS Mincho'" in next(
            c for c in rep_ea.checks if c.name == "fonts"
        ).detail

        shutil.copy2(d_src, d_bad_hl)
        hl_doc_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<w:document xmlns:w="{_W_NS}"><w:body><w:p>'
            '<w:pPr><w:rPr><w:rFonts w:ascii="Rajdhani" w:hAnsi="Rajdhani"/></w:rPr></w:pPr>'
            "<w:hyperlink><w:r><w:t>Bấm vào đường dẫn tiếng Việt</w:t></w:r></w:hyperlink>"
            "</w:p></w:body></w:document>"
        )
        _patch_zip_entries(d_bad_hl, {"word/document.xml": hl_doc_xml.encode("utf-8")})
        rep_hl = verify.verify_ooxml(d_src, d_bad_hl, source_lang="ja", target_lang="vi")
        assert rep_hl.passed is False
        assert "Rajdhani" in next(
            c for c in rep_hl.checks if c.name == "fonts"
        ).detail


class TestOrchestratorXliffAutoTargetLang:
    @pytest.mark.asyncio
    async def test_translate_file_import_xliff_auto_detects_target_lang(self, tmp_path):
        from infitrans.engine.orchestrator import Orchestrator
        from infitrans.engine.xliff import export_xliff

        src = str(tmp_path / "xlf_src.docx")
        xlf_ko = str(tmp_path / "reviewed_ko.xlf")
        out_ko = str(tmp_path / "xlf_out_ko.docx")

        doc = docx.Document()
        p = doc.add_paragraph()
        r = p.add_run("システム設計書")
        r.font.name = "MS Mincho"
        doc.save(src)

        segs = extract_document("docx", src)
        for seg in segs:
            seg["translated_text"] = "시스템 설계 문서"
        export_xliff(
            segs,
            "xlf_src.docx",
            "docx",
            xlf_ko,
            source_lang="ja",
            target_lang="ko",
            version="2.1",
        )

        class _DummyMM:
            async def ensure_model(self, _m: str) -> None:
                pass

        class _DummyTranslator:
            model = "dummy"

        orch = Orchestrator(_DummyMM(), _DummyTranslator(), "dummy")
        # Caller leaves target_lang at default "vi", but XLIFF declares trgLang="ko"
        res = await orch.translate_file(
            file_path=src,
            file_type="docx",
            job_id="test-xlf-ko",
            output_path=out_ko,
            domain_code="general",
            import_xliff_path=xlf_ko,
            source_lang="ja",
            target_lang="vi",
        )
        assert res["status"] == "completed", res
        assert res["verify"]["passed"] is True, res["verify"]
        # Because target_lang auto-resolved to "ko" (CJK), MS Mincho on the run was preserved
        with zipfile.ZipFile(out_ko, "r") as zf:
            doc_txt = zf.read("word/document.xml").decode("utf-8")
        assert "시스템 설계 문서" in doc_txt
        assert "MS Mincho" in doc_txt

    def test_mixed_paragraph_inline_wrappers_order_embedded_fonttable_and_theme_precedence(
        self, tmp_path
    ):
        import shutil  # noqa: PLC0415

        _r_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
        src = str(tmp_path / "mixed_order_src.docx")
        out = str(tmp_path / "mixed_order_out.docx")
        doc = docx.Document()
        doc.add_paragraph("プレースホルダ")
        doc.save(src)

        with zipfile.ZipFile(src, "r") as zf:
            doc_xml = zf.read("word/document.xml").decode("utf-8")
            ct_xml = zf.read("[Content_Types].xml").decode("utf-8")
            theme_xml = zf.read("word/theme/theme1.xml").decode("utf-8")

        mixed_body = (
            "<w:body>"
            '<w:p><w:pPr><w:rPr><w:rFonts w:asciiTheme="majorHAnsi" w:hAnsiTheme="majorHAnsi"/></w:rPr></w:pPr>'
            "<w:r><w:t>先頭部分</w:t></w:r>"
            '<w:ins w:id="3" w:author="A"><w:r><w:t>中間挿入</w:t></w:r></w:ins>'
            "<w:r><w:t>中間通常</w:t></w:r>"
            "<w:sdt><w:sdtContent><w:r><w:t>構造タグ</w:t></w:r></w:sdtContent></w:sdt>"
            "<w:r><w:t>末尾部分</w:t></w:r>"
            "</w:p></w:body>"
        )
        doc_xml = (
            doc_xml[: doc_xml.index("<w:body")]
            + mixed_body
            + doc_xml[doc_xml.index("</w:body>") + len("</w:body>") :]
        )
        import re as _re  # noqa: PLC0415

        theme_xml, n_sub = _re.subn(
            r'(<a:majorFont>\s*<a:latin\s+typeface=")[^"]+"',
            r'\1Rajdhani"',
            theme_xml,
            count=1,
        )
        assert n_sub == 1

        ft_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<w:fonts xmlns:w="{_W_NS}" xmlns:r="{_r_ns}">'
            '<w:font w:name="MS Mincho"><w:embedRegular r:id="rId1"/><w:charset w:val="80"/></w:font>'
            '<w:font w:name="Yu Mincho"><w:embedRegular r:id="rId2"/><w:charset w:val="80"/></w:font>'
            "</w:fonts>"
        )
        if "fontTable.xml" not in ct_xml:
            ct_xml = ct_xml.replace(
                "</Types>",
                '<Override PartName="/word/fontTable.xml" '
                'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.fontTable+xml"/></Types>',
            )
        _patch_zip_entries(
            src,
            {
                "word/document.xml": doc_xml.encode("utf-8"),
                "word/theme/theme1.xml": theme_xml.encode("utf-8"),
                "word/fontTable.xml": ft_xml.encode("utf-8"),
                "[Content_Types].xml": ct_xml.encode("utf-8"),
            },
        )

        segs = extract_document("docx", src)
        assert [s["text"] for s in segs] == [
            "先頭部分",
            "中間挿入",
            "中間通常",
            "構造タグ",
            "末尾部分",
        ]
        t_dict = {
            "先頭部分": "Phần mở đầu",
            "中間挿入": "Đoạn chèn giữa",
            "中間通常": "Đoạn nối tiếp",
            "構造タグ": "Thẻ nội dung",
            "末尾部分": "Phần kết thúc",
        }
        for s in segs:
            s["translated_text"] = t_dict[s["text"]]
        reconstruct_document("docx", src, segs, out, target_lang="vi")
        rep = verify.verify_ooxml(src, out, source_lang="ja", target_lang="vi")
        assert rep.passed is True, rep.as_dict()

        with zipfile.ZipFile(out, "r") as zf:
            d_root = ET.fromstring(zf.read("word/document.xml"))
            ft_out = ET.fromstring(zf.read("word/fontTable.xml"))
        p_el = d_root.find(f".//{{{_W_NS}}}p")
        assert [t.text for t in p_el.iter(f"{{{_W_NS}}}t")] == [
            "Phần mở đầu",
            "Đoạn chèn giữa",
            "Đoạn nối tiếp",
            "Thẻ nội dung",
            "Phần kết thúc",
        ]
        ft_fonts = ft_out.findall(f"{{{_W_NS}}}font")
        assert len(ft_fonts) == 1
        assert ft_fonts[0].get(f"{{{_W_NS}}}name") == "Times New Roman"
        assert not any(
            ch.tag.rsplit("}", 1)[-1].startswith("embed") for ch in ft_fonts[0]
        )

        # Verify ECMA-376 asciiTheme precedence over ascii="Arial" is caught by verify_ooxml Layer 4
        bad_theme = str(tmp_path / "mixed_bad_theme.docx")
        shutil.copy2(out, bad_theme)
        bad_doc = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<w:document xmlns:w="{_W_NS}"><w:body><w:p><w:r>'
            '<w:rPr><w:rFonts w:ascii="Arial" w:hAnsi="Arial" w:asciiTheme="majorHAnsi"/></w:rPr>'
            "<w:t>Phần mở đầu</w:t></w:r></w:p></w:body></w:document>"
        )
        _patch_zip_entries(bad_theme, {"word/document.xml": bad_doc.encode("utf-8")})
        rep_bad = verify.verify_ooxml(src, bad_theme, source_lang="ja", target_lang="vi")
        assert rep_bad.passed is False
        assert "Rajdhani" in next(
            c for c in rep_bad.checks if c.name == "fonts"
        ).detail


class TestRegenerateImageLayoutGate:
    @staticmethod
    def _chrome_page_html(
        *,
        with_bars: bool,
        header_txt: str,
        card1_txt: str,
        card2_txt: str,
        footer_txt: str,
    ) -> str:
        bg = "#f4fafb" if with_bars else "#ffffff"
        top_bar = (
            "<div style='position:absolute;top:0;left:0;width:100%;height:52px;"
            "background:#007f99;color:#ffffff;display:flex;align-items:center;"
            f"padding:0 24px;box-sizing:border-box;z-index:1'><b>{header_txt}</b></div>"
            if with_bars
            else f"<div style='padding:8px 24px'><b>{header_txt}</b></div>"
        )
        bot_bar = (
            "<div style='position:absolute;bottom:0;left:0;width:100%;height:44px;"
            "background:#007f99;color:#ffffff;display:flex;align-items:center;"
            "justify-content:center;font-size:12px;z-index:1'>"
            f"{footer_txt}</div>"
            if with_bars
            else f"<div style='padding:8px 24px;font-size:12px'>{footer_txt}</div>"
        )
        return (
            "<!doctype html><html><head><meta charset='utf-8'></head>"
            f"<body style='width:800px;height:600px;margin:0;box-sizing:border-box;"
            f"overflow:hidden;position:relative;background:{bg};"
            "font-family:Arial,sans-serif'>"
            f"{top_bar}"
            "<main style='padding:76px 64px 64px;box-sizing:border-box'>"
            "<section style='background:#ffffff;padding:24px;margin-bottom:24px;"
            "border:1px solid #d8e6ea;border-radius:4px'>"
            "<label style='display:flex;align-items:center;gap:8px'>"
            f"<input type='radio' checked><span>{card1_txt}</span></label></section>"
            "<section style='background:#ffffff;padding:24px;"
            "border:1px solid #d8e6ea;border-radius:4px'>"
            "<label style='display:flex;align-items:center;gap:8px'>"
            f"<input type='checkbox' checked><span>{card2_txt}</span></label></section>"
            "</main>"
            f"{bot_bar}"
            "</body></html>"
        )

    def test_prompt_reinforces_full_bleed_chrome_bars_behind_pinned_assets(self):
        prompt = regenerate.build_prompt(
            1440,
            2755,
            "ja",
            "vi",
            [
                {
                    "id": 0,
                    "left_pct": 16.7,
                    "top_pct": 0.8,
                    "width_pct": 17.6,
                    "height_pct": 2.0,
                }
            ],
        )
        assert "left: 0; width: 100%" in prompt
        assert "position: absolute; top: 0" in prompt
        assert "position: absolute; bottom: 0" in prompt
        assert "data-asset" in prompt

    def test_with_font_floor_preserves_adjacent_header_tag_without_trailing_semicolon(
        self,
    ):
        html_dq = (
            '<html><body style="margin:0;font-family:\'Noto Sans\',Arial,sans-serif">'
            '<header style="position:absolute;top:0;left:0;width:100%;height:100px;'
            'background:#007f99">HR One Portal</header></body></html>'
        )
        out_dq = regenerate._with_font_floor(html_dq)
        assert '<header style="position:absolute;top:0;left:0;width:100%' in out_dq

        html_sq = (
            "<html><body style='margin:0;font-family:MS Gothic,Arial,sans-serif'>"
            "<div style='position:absolute;top:0;left:0;width:100%;height:100px;"
            "background:#007f99'>HR One Portal</div></body></html>"
        )
        out_sq = regenerate._with_font_floor(html_sq)
        assert "<div style='position:absolute;top:0;left:0;width:100%" in out_sq
        assert "MS Gothic" not in out_sq

    @pytest.mark.asyncio
    async def test_regenerate_image_retries_when_chrome_bands_omitted_and_repairs_layout(
        self, tmp_path, monkeypatch
    ):
        from infitrans.engine import layout_metric

        async def _no_strips(*_a, **_kw):
            return ""

        monkeypatch.setattr(regenerate, "_ground_and_translate_strips", _no_strips)
        regenerate.resolve_browser()
        src_png = str(tmp_path / "src_ui.png")
        out_png = str(tmp_path / "out_ui_vi.png")
        src_html = self._chrome_page_html(
            with_bars=True,
            header_txt="人事ポータル管理画面",
            card1_txt="対象者を選択してください（必須）",
            card2_txt="確認事項に同意して申請する",
            footer_txt="Copyright 2026 HR Portal",
        )
        regenerate.render(src_html, src_png, 800, 600, as_pdf=False)

        bad_html = self._chrome_page_html(
            with_bars=False,
            header_txt="Cổng quản trị nhân sự",
            card1_txt="Vui lòng chọn đối tượng áp dụng (Bắt buộc)",
            card2_txt="Đồng ý với nội dung xác nhận và gửi đơn",
            footer_txt="Copyright 2026 HR Portal",
        )
        repaired_html = self._chrome_page_html(
            with_bars=True,
            header_txt="Cổng quản trị nhân sự",
            card1_txt="Vui lòng chọn đối tượng áp dụng (Bắt buộc)",
            card2_txt="Đồng ý với nội dung xác nhận và gửi đơn",
            footer_txt="Copyright 2026 HR Portal",
        )

        calls: list[dict] = []
        replies = [bad_html, repaired_html]

        class _FakeVLM:
            async def generate(self, **kwargs):
                idx = len(calls)
                calls.append(kwargs)
                return replies[idx]

        res_path, segs, reports = await regenerate.translate_document(
            client=_FakeVLM(),
            model="fake-vlm",
            src_path=src_png,
            out_path=out_png,
            file_type="png",
            source_lang="ja",
            target_lang="vi",
        )

        assert res_path == out_png
        assert len(calls) == 2
        assert "LAYOUT REPAIR FEEDBACK" in calls[1]["system"]
        assert "#007f99" in calls[1]["system"].lower()
        assert "MANDATORY TOP HEADER BAR" in calls[1]["system"]
        assert "MANDATORY BOTTOM FOOTER BAR" in calls[1]["system"]
        assert reports[0]["layout_retried"] is True
        assert reports[0]["layout_similarity"] >= 0.80
        assert layout_metric.page_layout_similarity(src_png, out_png) >= 0.80
        assert any("Bắt buộc" in s["translated_text"] for s in segs)

        v_rep = verify.verify_document(src_png, out_png, "ja", "vi")
        assert v_rep.passed is True, v_rep.as_dict()
        by_name = {c.name: c for c in v_rep.checks}
        assert "dom_audit" in by_name and by_name["dom_audit"].passed is True
        assert by_name["residue"].passed is True

    @pytest.mark.asyncio
    async def test_regenerate_image_keeps_initial_render_when_retry_scores_lower_or_has_residue(
        self, tmp_path, monkeypatch
    ):
        from PIL import Image

        src_png = str(tmp_path / "stub_src.png")
        out_png = str(tmp_path / "stub_out.png")
        Image.new("RGB", (400, 300), (244, 250, 251)).save(src_png)

        monkeypatch.setattr(regenerate, "resolve_browser", lambda: "/bin/true")
        monkeypatch.setattr(
            regenerate,
            "_compact_html_with_rollback",
            lambda h, w, ht, browser=None: (h, {"available": False}),
        )
        monkeypatch.setattr(
            regenerate,
            "render",
            lambda html_str, path, w, ht, as_pdf=False: Image.new(
                "RGB", (int(w), int(ht)), (255, 255, 255)
            ).save(path),
        )

        # Case A: Attempt 1 scores 0.64 (< 0.70), Attempt 2 scores 0.42 -> keep Attempt 1
        scores_a = iter([0.64, 0.42])
        monkeypatch.setattr(
            regenerate, "page_layout_similarity", lambda s, o: next(scores_a)
        )
        replies_a = iter(
            [
                "<html><body><p>Bản dịch ứng viên một tốt hơn</p></body></html>",
                "<html><body><p>Bản dịch ứng viên hai bố cục kém</p></body></html>",
            ]
        )

        class _ClientA:
            async def generate(self, **kwargs):
                return next(replies_a)

        _, segs_a, rep_a = await regenerate.regenerate_image(
            client=_ClientA(),
            model="fake-vlm",
            src_path=src_png,
            out_path=out_png,
            file_type="png",
            source_lang="ja",
            target_lang="vi",
        )
        assert rep_a[0]["layout_retried"] is True
        assert rep_a[0]["layout_similarity"] == pytest.approx(0.64)
        assert any("ứng viên một" in s["translated_text"] for s in segs_a)

        # Case B: Attempt 2 scores higher layout (0.91) but leaves untranslated Japanese -> keep Attempt 1
        scores_b = iter([0.62, 0.91])
        monkeypatch.setattr(
            regenerate, "page_layout_similarity", lambda s, o: next(scores_b)
        )
        replies_b = iter(
            [
                "<html><body><p>Bản dịch tiếng Việt sạch sẽ</p></body></html>",
                "<html><body><p>未翻訳の日本語見出しテキストが残っている</p></body></html>",
            ]
        )

        class _ClientB:
            async def generate(self, **kwargs):
                return next(replies_b)

        _, segs_b, rep_b = await regenerate.regenerate_image(
            client=_ClientB(),
            model="fake-vlm",
            src_path=src_png,
            out_path=out_png,
            file_type="png",
            source_lang="ja",
            target_lang="vi",
        )
        assert rep_b[0]["layout_retried"] is True
        assert rep_b[0]["layout_similarity"] == pytest.approx(0.62)
        assert any("tiếng Việt sạch sẽ" in s["translated_text"] for s in segs_b)

    @pytest.mark.asyncio
    async def test_regenerate_image_skips_retry_when_first_render_passes_gate(
        self, tmp_path, monkeypatch
    ):
        async def _no_strips(*_a, **_kw):
            return ""

        monkeypatch.setattr(regenerate, "_ground_and_translate_strips", _no_strips)
        regenerate.resolve_browser()
        src_png = str(tmp_path / "pass_src.png")
        out_png = str(tmp_path / "pass_out.png")
        src_html = self._chrome_page_html(
            with_bars=True,
            header_txt="管理ポータル",
            card1_txt="従業員番号を入力",
            card2_txt="申請内容を確認",
            footer_txt="Copyright 2026",
        )
        good_html = self._chrome_page_html(
            with_bars=True,
            header_txt="Cổng quản lý",
            card1_txt="Nhập mã nhân viên",
            card2_txt="Xác nhận nội dung đơn",
            footer_txt="Copyright 2026",
        )
        regenerate.render(src_html, src_png, 800, 600, as_pdf=False)

        call_count = 0

        class _SinglePassVLM:
            async def generate(self, **kwargs):
                nonlocal call_count
                call_count += 1
                return good_html

        _, _, reports = await regenerate.regenerate_image(
            client=_SinglePassVLM(),
            model="fake-vlm",
            src_path=src_png,
            out_path=out_png,
            file_type="png",
            source_lang="ja",
            target_lang="vi",
        )
        assert call_count == 1
        assert reports[0]["layout_retried"] is False
        assert reports[0]["layout_similarity"] >= 0.80

    def test_html_postprocessing_preserves_css_comments_doctype_single_quote_assets_and_input_attrs(
        self,
    ):
        from infitrans.engine import flatassets

        css_doc = (
            "<style>/* Do not use font-family: Hiragino Sans */\n"
            ".topbar { position: absolute; top: 0; left: 0; width: 100%; height: 80px; background: #007f99; }\n"
            "body { font-family: var(--ui-font, sans-serif); }</style>"
            "<body><h1>Xin chào</h1></body>"
        )
        out_css = regenerate._with_font_floor(css_doc)
        assert (
            ".topbar { position: absolute; top: 0; left: 0; width: 100%; height: 80px; background: #007f99; }"
            in out_css
        )
        assert "var(--ui-font, sans-serif)" in out_css

        dt_doc = "<!doctype html><html><body><div>Xin chào</div></body></html>"
        assert regenerate._with_font_floor(dt_doc).lstrip().lower().startswith(
            "<!doctype html>"
        )
        assert regenerate._prepare_html(dt_doc, 800, 600)[0].lstrip().lower().startswith(
            "<!doctype html>"
        )
        assert regenerate._apply_autofit_style(
            dt_doc,
            {"overflow_y_px": 40.0, "clipped_inputs": 1, "max_req_input_px": 200},
            600.0,
        ).lstrip().lower().startswith("<!doctype html>")

        inp_doc = (
            '<input data-type="checkbox" type="text" style="width:60px" '
            'placeholder="Ví dụ) 12345678">'
        )
        widened = regenerate._ensure_input_widths(inp_doc)
        assert "width:60px" not in widened
        assert "min-width:170px" in widened

        assets = [
            {
                "id": 0,
                "uri": "data:image/png;base64,iVBORw0KGgo=",
                "x": 2.0,
                "y": 1.0,
                "w": 15.0,
                "h": 3.0,
                "bbox_px": (10, 10, 110, 40),
            }
        ]
        sq_html = "<html><body><img data-asset='0' style='width:15%'></body></html>"
        comp_html, placed = regenerate.composite_assets(sq_html, assets)
        pinned_html = flatassets.pin_flat_assets(comp_html, assets)
        assert placed == 1
        assert pinned_html.lower().count("<img") == 1

        vis_lines = regenerate._extract_visible_lines(
            "<!doctype html><html><head><title>未翻訳タイトル</title></head>"
            "<body><p>Tiếng Việt</p>"
            '<input type="radio" value="未翻訳ラジオ">'
            '<input type="text" placeholder="例）楽天銀行">'
            '<textarea placeholder="例）備考"></textarea></body></html>'
        )
        assert vis_lines == ["Tiếng Việt", "例）楽天銀行", "例）備考"]

    @pytest.mark.asyncio
    async def test_regenerate_image_retries_when_placeholder_has_source_residue(
        self, tmp_path, monkeypatch
    ):
        from PIL import Image

        src_png = str(tmp_path / "ph_src.png")
        out_png = str(tmp_path / "ph_out.png")
        Image.new("RGB", (400, 300), (244, 250, 251)).save(src_png)

        monkeypatch.setattr(regenerate, "resolve_browser", lambda: "/bin/true")
        monkeypatch.setattr(
            regenerate,
            "_compact_html_with_rollback",
            lambda h, w, ht, browser=None: (h, {"available": False}),
        )
        monkeypatch.setattr(
            regenerate,
            "render",
            lambda html_str, path, w, ht, as_pdf=False: Image.new(
                "RGB", (int(w), int(ht)), (255, 255, 255)
            ).save(path),
        )
        monkeypatch.setattr(
            regenerate, "page_layout_similarity", lambda s, o: 0.88
        )

        calls: list[dict] = []
        replies = [
            '<!doctype html><html><body><p>Ngân hàng</p><input type="text" placeholder="例）楽天銀行"></body></html>',
            '<!doctype html><html><body><p>Ngân hàng</p><input type="text" placeholder="Ví dụ) Ngân hàng Rakuten"></body></html>',
        ]

        class _PlaceholderVLM:
            async def generate(self, **kwargs):
                calls.append(kwargs)
                return replies[len(calls) - 1]

        _, segs, reps = await regenerate.regenerate_image(
            client=_PlaceholderVLM(),
            model="fake-vlm",
            src_path=src_png,
            out_path=out_png,
            file_type="png",
            source_lang="ja",
            target_lang="vi",
        )
        assert len(calls) == 2
        assert "UNTRANSLATED SOURCE TEXT DETECTED" in calls[1]["system"]
        assert reps[0]["layout_retried"] is True
        assert reps[0]["needs_review"] is False
        assert any("Ngân hàng Rakuten" in s["translated_text"] for s in segs)

    @pytest.mark.asyncio
    async def test_regenerate_image_non_png_preserves_sibling_source_and_verifies_exif_and_untagged_residue(
        self, tmp_path, monkeypatch
    ):
        from PIL import Image

        async def _no_strips(*_a, **_kw):
            return ""

        monkeypatch.setattr(regenerate, "_ground_and_translate_strips", _no_strips)
        regenerate.resolve_browser()
        sub = tmp_path / "job.work"
        sub.mkdir()
        src_png = str(sub / "page.png")
        src_html = self._chrome_page_html(
            with_bars=True,
            header_txt="人事ポータル管理画面",
            card1_txt="対象者を選択してください（必須）",
            card2_txt="確認事項に同意して申請する",
            footer_txt="Copyright 2026 HR Portal",
        )
        regenerate.render(src_html, src_png, 800, 600, as_pdf=False)

        bad_html = self._chrome_page_html(
            with_bars=False,
            header_txt="Cổng quản trị nhân sự",
            card1_txt="Vui lòng chọn đối tượng áp dụng (Bắt buộc)",
            card2_txt="Đồng ý với nội dung xác nhận và gửi đơn",
            footer_txt="Copyright 2026 HR Portal",
        )
        good_html = self._chrome_page_html(
            with_bars=True,
            header_txt="Cổng quản trị nhân sự",
            card1_txt="Vui lòng chọn đối tượng áp dụng (Bắt buộc)",
            card2_txt="Đồng ý với nội dung xác nhận và gửi đơn",
            footer_txt="Copyright 2026 HR Portal",
        )

        for ft in ("jpg", "webp"):
            replies = iter([bad_html, good_html])

            class _NonPngVLM:
                async def generate(self, **kwargs):
                    return next(replies)

            out_base = str(sub / "page")
            res_out, _, reps = await regenerate.translate_document(
                client=_NonPngVLM(),
                model="fake-vlm",
                src_path=src_png,
                out_path=out_base,
                file_type=ft,
                source_lang="ja",
                target_lang="vi",
            )
            assert os.path.isfile(src_png)
            assert os.path.dirname(res_out) == str(sub)
            assert res_out.endswith(f".{ft}")
            assert reps[0]["layout_retried"] is True
            assert reps[0]["layout_similarity"] >= 0.80

            vr = verify.verify_document(src_png, res_out, "ja", "vi")
            assert vr.passed is True, vr.as_dict()
            by_name = {c.name: c for c in vr.checks}
            assert "dom_audit" in by_name and by_name["dom_audit"].passed is True
            assert by_name["residue"].passed is True

        untagged_png = str(sub / "untagged.png")
        Image.new("RGB", (800, 600), (244, 250, 251)).save(untagged_png)
        vr_untagged = verify.verify_document(src_png, untagged_png, "ja", "vi")
        by_untagged = {c.name: c for c in vr_untagged.checks}
        assert by_untagged["residue"].passed is False

