"""Deep OOXML XLSX tests: dataValidation inline vs veryHidden spill, numFmt, headerFooter, charts, and coreProps."""

from __future__ import annotations

import os
import xml.etree.ElementTree as ET
import zipfile

import openpyxl
from openpyxl.worksheet.datavalidation import DataValidation

from infitrans.engine import verify
from infitrans.engine.extractor import extract_document
from infitrans.engine.reconstructor import reconstruct_document

_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


def _patch_zip_entries(xlsx_path: str, replacements: dict[str, bytes]) -> None:
    tmp = xlsx_path + ".patched"
    with (
        zipfile.ZipFile(xlsx_path, "r") as zin,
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
    os.replace(tmp, xlsx_path)


class TestDataValidationInlineAndSpill:
    def test_short_dv_stays_inline_and_long_or_comma_dv_spills_cleanly(self, tmp_path):
        src = str(tmp_path / "dv_src.xlsx")
        out = str(tmp_path / "dv_out.xlsx")

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "一覧"
        ws["A1"] = "状態"
        ws["B1"] = "分類"
        # Existing sheet-scoped definedName on sheet 0 to verify localSheetId stability
        wb.defined_names.add(
            openpyxl.workbook.defined_name.DefinedName(
                name="MyLocalRange", attr_text="'一覧'!$A$1:$B$1", localSheetId=0
            )
        )

        dv_short = DataValidation(type="list", formula1='"未着手,進行中,完了"')
        ws.add_data_validation(dv_short)
        dv_short.add("A2:A10")

        dv_long = DataValidation(
            type="list",
            formula1='"要件定義フェーズ,基本設計フェーズ,詳細設計フェーズ,実装および単体テストフェーズ,結合テストフェーズ,総合テストおよび受入検証フェーズ,本番リリース後運用保守フェーズ"',
        )
        ws.add_data_validation(dv_long)
        dv_long.add("B2:B10")

        dv_comma = DataValidation(type="list", formula1='"株式会社A,有限会社B"')
        ws.add_data_validation(dv_comma)
        dv_comma.add("C2:C10")

        wb.save(src)

        segs = extract_document("xlsx", src)
        dv_segs = [s for s in segs if ":dv[" in s["location"]]
        assert len(dv_segs) == 12

        translations = {
            "一覧": "Danh sách",
            "状態": "Trạng thái",
            "分類": "Phân loại",
            "未着手": "Chưa làm",
            "進行中": "Đang làm",
            "完了": "Hoàn tất",
            "要件定義フェーズ": "Giai đoạn phân tích và xác định yêu cầu nghiệp vụ chi tiết",
            "基本設計フェーズ": "Giai đoạn thiết kế kiến trúc cơ bản cho toàn bộ hệ thống",
            "詳細設計フェーズ": "Giai đoạn thiết kế chi tiết từng phân hệ và cơ sở dữ liệu",
            "実装および単体テストフェーズ": "Giai đoạn lập trình mã nguồn và kiểm thử đơn vị tự động",
            "結合テストフェーズ": "Giai đoạn kiểm thử tích hợp liên kết giữa các dịch vụ nội bộ",
            "総合テストおよび受入検証フェーズ": "Giai đoạn kiểm thử tổng thể hệ thống và nghiệm thu người dùng cuối",
            "本番リリース後運用保守フェーズ": "Giai đoạn triển khai môi trường thực tế và vận hành bảo trì định kỳ",
            "株式会社A": "Công ty A, Ltd.",
            "有限会社B": "Công ty B",
        }
        for seg in segs:
            seg["translated_text"] = translations.get(seg["text"], seg["text"])

        reconstruct_document("xlsx", src, segs, out, target_lang="vi")

        # Verify 4-layer OOXML verifier passes 100%
        rep = verify.verify_ooxml(src, out, source_lang="ja", target_lang="vi")
        assert rep.passed is True, rep.as_dict()

        wb_out = openpyxl.load_workbook(out)
        assert "_InfiTrans_DV" in wb_out.sheetnames
        dv_ws = wb_out["_InfiTrans_DV"]
        assert dv_ws.sheet_state == "veryHidden"

        # Verify existing localSheetId="0" was not shifted
        with zipfile.ZipFile(out, "r") as zf:
            wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
            sheet_root = ET.fromstring(zf.read("xl/worksheets/sheet1.xml"))
            dv_sheet_root = ET.fromstring(zf.read("xl/worksheets/sheet2.xml"))

        dnames = wb_root.findall(f".//{{{_MAIN_NS}}}definedName")
        by_name = {dn.get("name"): dn for dn in dnames}
        assert by_name["MyLocalRange"].get("localSheetId") == "0"
        assert "_InfiTrans_DV_1" in by_name
        assert "_InfiTrans_DV_2" in by_name

        # Short DV stayed inline, while >250 char DV and comma-containing DV spilled
        dvs = sheet_root.findall(f".//{{{_MAIN_NS}}}dataValidation")
        formulas = {
            dv.get("sqref"): dv.findtext(f"{{{_MAIN_NS}}}formula1") for dv in dvs
        }
        assert formulas["A2:A10"] == '"Chưa làm,Đang làm,Hoàn tất"'
        assert formulas["B2:B10"].lstrip("=") == "_InfiTrans_DV_1"
        assert formulas["C2:C10"].lstrip("=") == "_InfiTrans_DV_2"

        # Spill worksheet rows must be strictly ascending 1..N
        row_nums = [
            int(r.get("r", "0"))
            for r in dv_sheet_root.findall(f".//{{{_MAIN_NS}}}row")
        ]
        assert row_nums == sorted(row_nums)
        assert len(row_nums) == len(set(row_nums)) == 7

    def test_x14_extension_data_validation_spills_to_xm_f(self, tmp_path):
        src = str(tmp_path / "x14_src.xlsx")
        out = str(tmp_path / "x14_out.xlsx")
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Sheet1"
        ws["A1"] = "項目"
        wb.save(src)

        with zipfile.ZipFile(src, "r") as zf:
            s1 = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")

        ext_xml = (
            '<extLst><ext uri="{CCE6A557-97BC-4b89-ADB6-D9C93CAAB3DF}" '
            'xmlns:x14="http://schemas.microsoft.com/office/spreadsheetml/2009/9/main" '
            'xmlns:xm="http://schemas.microsoft.com/office/excel/2006/main">'
            '<x14:dataValidations count="1">'
            '<x14:dataValidation type="list" allowBlank="1">'
            '<x14:formula1><xm:f>"選択肢一,選択肢二"</xm:f></x14:formula1>'
            "<xm:sqref>A2:A5</xm:sqref>"
            "</x14:dataValidation></x14:dataValidations></ext></extLst>"
        )
        s1 = s1.replace("</worksheet>", ext_xml + "</worksheet>")
        _patch_zip_entries(src, {"xl/worksheets/sheet1.xml": s1.encode("utf-8")})

        segs = extract_document("xlsx", src)
        for seg in segs:
            if seg["text"] == "項目":
                seg["translated_text"] = "Hạng mục"
            elif seg["text"] == "選択肢一":
                seg["translated_text"] = "Lựa chọn kiểm thử mở rộng có dấu phẩy, số 1"
            elif seg["text"] == "選択肢二":
                seg["translated_text"] = "Lựa chọn số 2"
            else:
                seg["translated_text"] = seg["text"]

        reconstruct_document("xlsx", src, segs, out, target_lang="vi")
        rep = verify.verify_ooxml(src, out, source_lang="ja", target_lang="vi")
        assert rep.passed is True, rep.as_dict()

        with zipfile.ZipFile(out, "r") as zf:
            s1_out = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
        assert "_InfiTrans_DV_1" in s1_out


class TestNumFmtHeaderFooterChartsAndHalfwidth:
    def test_numfmt_headerfooter_chart_and_core_props_roundtrip(self, tmp_path):
        src = str(tmp_path / "rich_src.xlsx")
        out = str(tmp_path / "rich_out.xlsx")

        wb = openpyxl.Workbook()
        wb.properties.title = "システム設計書"
        ws = wb.active
        ws.title = "概要"
        ws["A1"] = 2026
        ws["A1"].number_format = '0"年"'
        ws["A2"] = "2026-10-29"
        ws["A2"].number_format = 'yyyy"年"m"月"d"日"'
        ws["A3"] = 50000
        ws["A3"].number_format = '#,##0"円"'
        ws["B1"] = "ｶﾀｶﾅ見出し"
        ws["B1"].alignment = openpyxl.styles.Alignment(wrap_text=True)
        ws.column_dimensions["B"].width = 14.0
        ws.row_dimensions[1].height = 15.0

        # Header/Footer with font spec, escaped ampersand R&&D, newline, and Ver1.00
        ws.oddHeader.left.text = "R&&D 部門\n機密資料"
        ws.oddHeader.left.font = "ＭＳ Ｐゴシック"
        ws.oddHeader.right.text = "Ver1.00 改訂版"
        ws.oddFooter.center.text = "ページ &P / &N"

        chart = openpyxl.chart.BarChart()
        chart.title = "月別売上推移"
        data = openpyxl.chart.Reference(ws, min_col=1, min_row=1, max_row=1)
        chart.add_data(data, titles_from_data=False)
        ws.add_chart(chart, "D2")

        wb.save(src)

        segs = extract_document("xlsx", src)
        texts = {s["text"] for s in segs}
        assert "システム設計書" in texts
        assert "月別売上推移" in texts
        assert "ｶﾀｶﾅ見出し" in texts
        assert any("R&&D" in t or "部門" in t for t in texts)

        mapping = {
            "システム設計書": "Tài liệu thiết kế hệ thống",
            "概要": "Tổng quan",
            "ｶﾀｶﾅ見出し": "Tiêu đề mở rộng rất dài cần tự động tăng chiều cao dòng trong bảng tính Excel",
            "月別売上推移": "Biểu đồ doanh thu theo tháng",
        }
        for seg in segs:
            st = seg["text"]
            if st in mapping:
                seg["translated_text"] = mapping[st]
            else:
                seg["translated_text"] = (
                    st.replace("部門", "Bộ phận")
                    .replace("機密資料", "Tài liệu mật")
                    .replace("改訂版", "Bản sửa đổi")
                    .replace("ページ", "Trang")
                )

        reconstruct_document("xlsx", src, segs, out, target_lang="vi")

        rep = verify.verify_ooxml(src, out, source_lang="ja", target_lang="vi")
        assert rep.passed is True, rep.as_dict()

        wb_out = openpyxl.load_workbook(out)
        assert wb_out.properties.title == "Tài liệu thiết kế hệ thống"
        ws_out = wb_out["Tổng quan"]
        assert ws_out["A1"].number_format == '0" năm"'
        assert "年" not in ws_out["A2"].number_format
        assert ws_out["A3"].number_format == '#,##0" JPY"'
        assert "R&&D" in (ws_out.oddHeader.left.text or "")
        assert "Ver1.00" in (ws_out.oddHeader.right.text or "")
        # Halfwidth Katakana triggered row autofit unlocking above 15pt
        assert (ws_out.row_dimensions[1].height or 0) > 15.0

    def test_headerfooter_bracketed_picture_page_and_three_digit_font_size(
        self, tmp_path
    ):
        raw = str(tmp_path / "hf_raw.xlsx")
        src = str(tmp_path / "hf_src.xlsx")
        out = str(tmp_path / "hf_out.xlsx")

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "設計"
        ws["A1"] = "見出し"
        ws.oddHeader.center.text = "&100システム設計書"
        wb.save(raw)

        with zipfile.ZipFile(raw, "r") as zin, zipfile.ZipFile(src, "w") as zout:
            for info in zin.infolist():
                data = zin.read(info.filename)
                if info.filename == "xl/worksheets/sheet1.xml":
                    data = data.replace(
                        b"<oddHeader>&amp;C&amp;100",
                        b"<oddHeader>&amp;L&amp;[Picture]&amp;R&amp;[Page]/&amp;N+1&amp;C&amp;100",
                    )
                zout.writestr(info, data)

        segs = extract_document("xlsx", src)
        texts = {s["text"] for s in segs}
        assert "システム設計書" in texts
        assert not any("[Picture]" in t or "[Page]" in t for t in texts)

        for seg in segs:
            if seg["text"] == "システム設計書":
                seg["translated_text"] = "2026 Tài liệu thiết kế"
            elif seg["text"] == "設計":
                seg["translated_text"] = "Thiết kế"
            else:
                seg["translated_text"] = "Tiêu đề"

        reconstruct_document("xlsx", src, segs, out, target_lang="vi")
        rep = verify.verify_ooxml(src, out, source_lang="ja", target_lang="vi")
        assert rep.passed is True, rep.as_dict()

        with zipfile.ZipFile(out, "r") as zf:
            s1_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
        assert "&amp;[Picture]" in s1_xml and "&amp;&amp;[Picture]" not in s1_xml
        assert "&amp;[Page]" in s1_xml and "&amp;&amp;[Page]" not in s1_xml
        assert "&amp;N+1" in s1_xml
        assert "&amp;100 2026 Tài liệu thiết kế" in s1_xml

    def test_multipass_dv_spill_idempotence_and_duplicate_definedname_check(
        self, tmp_path
    ):
        src = str(tmp_path / "mp_src.xlsx")
        pass1 = str(tmp_path / "mp_pass1.xlsx")
        mid = str(tmp_path / "mp_mid.xlsx")
        pass2 = str(tmp_path / "mp_pass2.xlsx")
        bad_dup = str(tmp_path / "mp_bad_dup.xlsx")

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "シート1"
        ws["A1"] = "項目"
        jp_opts = ",".join([f"選択肢番号{i}" for i in range(1, 20)])
        dv = openpyxl.worksheet.datavalidation.DataValidation(
            type="list", formula1=f'"{jp_opts}"', allow_blank=True
        )
        ws.add_data_validation(dv)
        dv.add("A2:A10")
        wb.save(src)

        segs1 = extract_document("xlsx", src)
        for seg in segs1:
            if "選択肢番号" in seg["text"]:
                seg["translated_text"] = (
                    f"Tùy chọn chi tiết mở rộng lần một cho hệ thống kiểm thử ({seg['text'][-1]})"
                )
            else:
                seg["translated_text"] = " Trang 1 " if "シート" in seg["text"] else "Mục"
        reconstruct_document("xlsx", src, segs1, pass1, target_lang="vi")
        assert verify.verify_ooxml(src, pass1, source_lang="ja", target_lang="vi").passed

        # Add a second sheet with a new Japanese >255 list on the already-spilled workbook
        wb_mid = openpyxl.load_workbook(pass1)
        ws2 = wb_mid.create_sheet("追加シート")
        ws2["A1"] = "新規項目"
        dv2 = openpyxl.worksheet.datavalidation.DataValidation(
            type="list", formula1=f'"{jp_opts}B"', allow_blank=True
        )
        ws2.add_data_validation(dv2)
        dv2.add("A2:A5")
        wb_mid.save(mid)

        segs2 = extract_document("xlsx", mid)
        assert not any("_InfiTrans_DV" in s["text"] for s in segs2)
        for seg in segs2:
            if "選択肢番号" in seg["text"]:
                seg["translated_text"] = (
                    f"Danh mục mở rộng lần hai phục vụ kiểm định chất lượng ({seg['text'][-2:]})"
                )
            elif seg["text"] == "追加シート":
                seg["translated_text"] = "Trang bổ sung"
            elif seg["text"] == "新規項目":
                seg["translated_text"] = "Mục mới"
            else:
                seg["translated_text"] = seg["text"]

        reconstruct_document("xlsx", mid, segs2, pass2, target_lang="vi")
        rep2 = verify.verify_ooxml(mid, pass2, source_lang="ja", target_lang="vi")
        assert rep2.passed is True, rep2.as_dict()

        wb_final = openpyxl.load_workbook(pass2)
        assert "_InfiTrans_DV" in wb_final.sheetnames
        assert "_InfiTrans_DV2" not in wb_final.sheetnames
        assert "InfiTrans_DV" not in wb_final.sheetnames
        assert "_InfiTrans_DV_1" in wb_final.defined_names
        assert "_InfiTrans_DV_2" in wb_final.defined_names
        assert "_InfiTrans_DV" in wb_final.defined_names["_InfiTrans_DV_1"].attr_text
        assert "_InfiTrans_DV2" not in wb_final.defined_names["_InfiTrans_DV_1"].attr_text
        assert "_InfiTrans_DV" in wb_final.defined_names["_InfiTrans_DV_2"].attr_text
        assert "_InfiTrans_DV2" not in wb_final.defined_names["_InfiTrans_DV_2"].attr_text

        # Plant duplicate <definedName name="_InfiTrans_DV_1"> and confirm verifier rejects it
        with zipfile.ZipFile(pass2, "r") as zin, zipfile.ZipFile(bad_dup, "w") as zout:
            for info in zin.infolist():
                data = zin.read(info.filename)
                if info.filename == "xl/workbook.xml":
                    txt = data.decode("utf-8").replace(
                        "</definedNames>",
                        '<definedName name="_InfiTrans_DV_1">_InfiTrans_DV!$A$1:$A$2</definedName></definedNames>',
                    )
                    data = txt.encode("utf-8")
                zout.writestr(info, data)
        rep_dup = verify.verify_ooxml(mid, bad_dup, source_lang="ja", target_lang="vi")
        assert rep_dup.passed is False
        spec_chk = next(c for c in rep_dup.checks if c.name == "ooxml_spec")
        assert spec_chk.passed is False
        assert "duplicate definedName" in spec_chk.detail

        # Plant forbidden numbered _InfiTrans_DV2 sheet and confirm verifier rejects it
        bad_dv2 = str(tmp_path / "bad_dv2.xlsx")
        with zipfile.ZipFile(pass2, "r") as zin, zipfile.ZipFile(bad_dv2, "w") as zout:
            for info in zin.infolist():
                data = zin.read(info.filename)
                if info.filename == "xl/workbook.xml":
                    txt = data.decode("utf-8").replace(
                        'name="_InfiTrans_DV"',
                        'name="_InfiTrans_DV2"',
                    )
                    data = txt.encode("utf-8")
                zout.writestr(info, data)
        rep_dv2 = verify.verify_ooxml(mid, bad_dv2, source_lang="ja", target_lang="vi")
        assert rep_dv2.passed is False
        assert "_InfiTrans_DV2" in next(
            c for c in rep_dv2.checks if c.name == "ooxml_spec"
        ).detail

    def test_multihop_spilled_dv_retranslation_ja_to_vi_to_en(self, tmp_path):
        src = str(tmp_path / "hop_ja.xlsx")
        hop_vi = str(tmp_path / "hop_vi.xlsx")
        hop_en = str(tmp_path / "hop_en.xlsx")

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "申請シート"
        ws["A1"] = "承認区分"
        jp_opts = ",".join([f"承認フロー選択肢{i}" for i in range(1, 18)])
        dv = DataValidation(type="list", formula1=f'"{jp_opts}"', allow_blank=True)
        ws.add_data_validation(dv)
        dv.add("A2:A6")
        wb.save(src)

        segs_vi = extract_document("xlsx", src)
        for seg in segs_vi:
            if seg["text"].startswith("承認フロー選択肢"):
                idx = seg["text"].replace("承認フロー選択肢", "")
                seg["translated_text"] = f"Tùy chọn quy trình phê duyệt cấp độ {idx}"
            elif seg["text"] == "申請シート":
                seg["translated_text"] = "Phiếu đăng ký"
            else:
                seg["translated_text"] = "Phân loại phê duyệt"
        reconstruct_document("xlsx", src, segs_vi, hop_vi, target_lang="vi")
        assert verify.verify_ooxml(src, hop_vi, source_lang="ja", target_lang="vi").passed

        # Hop 2: VI -> EN must extract the spilled _InfiTrans_DV_1 options and overwrite in place
        segs_en = extract_document("xlsx", hop_vi)
        extracted_texts = {s["text"] for s in segs_en}
        assert "Tùy chọn quy trình phê duyệt cấp độ 1" in extracted_texts
        assert "Tùy chọn quy trình phê duyệt cấp độ 17" in extracted_texts
        assert not any("_InfiTrans_DV" in t for t in extracted_texts)

        for seg in segs_en:
            if seg["text"].startswith("Tùy chọn quy trình phê duyệt cấp độ "):
                idx = seg["text"].rsplit(" ", 1)[-1]
                seg["translated_text"] = (
                    f"Enterprise approval workflow routing option level {idx}"
                )
            elif seg["text"] == "Phiếu đăng ký":
                seg["translated_text"] = "Application Form"
            else:
                seg["translated_text"] = "Approval Category"
        reconstruct_document("xlsx", hop_vi, segs_en, hop_en, target_lang="en")

        wb_en = openpyxl.load_workbook(hop_en)
        assert wb_en.sheetnames == ["Application Form", "_InfiTrans_DV"]
        dv_ws = wb_en["_InfiTrans_DV"]
        spilled_vals = [
            dv_ws.cell(row=r, column=1).value
            for r in range(1, 18)
        ]
        assert spilled_vals[0] == "Enterprise approval workflow routing option level 1"
        assert spilled_vals[-1] == "Enterprise approval workflow routing option level 17"

    def test_emperor_era_numfmt_localization_and_unreferenced_numfmt_audit(self, tmp_path):
        from infitrans.engine.reconstructor.xlsx import _localize_numfmt_code

        assert _localize_numfmt_code('ee"年"mm"月"dd"日"', "vi") == r"yyyy\-mm\-dd"
        assert _localize_numfmt_code('e"年"m"月"d"日"', "en") == r"yyyy\-mm\-dd"
        assert _localize_numfmt_code('[$-ja-JP,80]ggg"元年"m"月"d"日"', "vi") == r"yyyy\-mm\-dd"
        assert _localize_numfmt_code('[$-411]ggge"年"mm"月"dd"日"', "vi") == r"yyyy\-mm\-dd"

        src = str(tmp_path / "era_src.xlsx")
        out = str(tmp_path / "era_out.xlsx")
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "日付表"
        ws["A1"] = "発行日"
        ws["A2"] = 45500
        ws["A2"].number_format = 'ee"年"mm"月"dd"日"'
        wb.save(src)

        # Also plant an unreferenced custom era numFmt in xl/styles.xml
        with zipfile.ZipFile(src, "r") as zf:
            st_xml = zf.read("xl/styles.xml").decode("utf-8")
        st_xml = st_xml.replace(
            "</numFmts>",
            '<numFmt numFmtId="299" formatCode="ggg&quot;元年&quot;m&quot;月&quot;d&quot;日&quot;"/></numFmts>',
        )
        _patch_zip_entries(src, {"xl/styles.xml": st_xml.encode("utf-8")})

        segs = extract_document("xlsx", src)
        for seg in segs:
            seg["translated_text"] = (
                "Bảng ngày" if seg["text"] == "日付表" else "Ngày phát hành"
            )
        reconstruct_document("xlsx", src, segs, out, target_lang="vi")
        rep = verify.verify_ooxml(src, out, source_lang="ja", target_lang="vi")
        assert rep.passed is True, rep.as_dict()

        # Plant unlocalized unreferenced numFmt in output and confirm verify_ooxml flags it
        bad = str(tmp_path / "era_bad.xlsx")
        with zipfile.ZipFile(out, "r") as zf:
            out_st = zf.read("xl/styles.xml").decode("utf-8")
        import shutil  # noqa: PLC0415

        shutil.copy2(out, bad)
        _patch_zip_entries(
            bad,
            {
                "xl/styles.xml": out_st.replace(
                    r'numFmtId="299" formatCode="yyyy\-mm\-dd"',
                    'numFmtId="299" formatCode="ee&quot;年&quot;mm&quot;月&quot;dd&quot;日&quot;"',
                ).encode("utf-8")
            },
        )
        rep_bad = verify.verify_ooxml(src, bad, source_lang="ja", target_lang="vi")
        assert rep_bad.passed is False
        assert next(c for c in rep_bad.checks if c.name == "residue").passed is False

    def test_mc_ignorable_preserved_on_xlsx_charts_and_drawings_and_font_coverage(
        self, tmp_path
    ):
        import re as _re  # noqa: PLC0415
        from openpyxl.chart import BarChart, Reference
        from openpyxl.comments import Comment

        src = str(tmp_path / "chart_mc_src.xlsx")
        out = str(tmp_path / "chart_mc_out.xlsx")

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "売上表"
        ws["A1"] = "部門"
        ws["B1"] = "金額"
        ws["A2"] = "営業部"
        ws["B2"] = 100
        ws["A1"].comment = Comment("確認コメント", "Author")
        chart = BarChart()
        chart.title = "部門別売上"
        chart.add_data(Reference(ws, min_col=2, min_row=1, max_row=2), titles_from_data=True)
        chart.set_categories(Reference(ws, min_col=1, min_row=2, max_row=2))
        ws.add_chart(chart, "D2")
        wb.save(src)

        # Inject mc:Ignorable="c14" on chart1.xml & mc:Ignorable="a14" on drawing1.xml,
        # plus theme2.xml, comments1.xml rFont, and inlineStr rFont with mixed-case JP fonts.
        with zipfile.ZipFile(src, "r") as zf:
            names = set(zf.namelist())
            chart_xml = zf.read("xl/charts/chart1.xml").decode("utf-8")
            draw_xml = zf.read("xl/drawings/drawing1.xml").decode("utf-8")
            sh_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
            ct_xml = zf.read("[Content_Types].xml").decode("utf-8")
            comm_name = next((n for n in names if n.startswith("xl/comments") and n.endswith(".xml")), "")
            comm_xml = zf.read(comm_name).decode("utf-8") if comm_name else ""

        chart_xml = _re.sub(
            r"<(?:c:)?chartSpace\b",
            lambda m: (
                f'{m.group(0)} xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
                'xmlns:c14="http://schemas.microsoft.com/office/drawing/2007/8/2/chart" '
                'mc:Ignorable="c14"'
            ),
            chart_xml,
            count=1,
        )
        draw_xml = _re.sub(
            r"<(?:xdr:)?wsDr\b",
            lambda m: (
                f'{m.group(0)} xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
                'xmlns:a14="http://schemas.microsoft.com/office/drawing/2010/main" '
                'mc:Ignorable="a14"'
            ),
            draw_xml,
            count=1,
        )
        # Add an inlineStr cell with lowercase JP <rFont val="meiryo"/>
        sh_xml = sh_xml.replace(
            "</sheetData>",
            '<row r="10"><c r="A10" t="inlineStr"><is><r><rPr><rFont val="meiryo"/></rPr>'
            "<t>注記テキスト</t></r></is></c></row></sheetData>",
        )
        theme2_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" name="SubTheme">'
            '<a:themeElements><a:fontScheme name="JP"><a:majorFont>'
            '<a:latin typeface="ms mincho"/><a:ea typeface="Yu Gothic"/><a:cs typeface=""/>'
            '<a:font script="Jpan" typeface="ＭＳ Ｐゴシック"/>'
            "</a:majorFont><a:minorFont>"
            '<a:latin typeface="meiryo"/><a:ea typeface=""/><a:cs typeface=""/>'
            "</a:minorFont></a:fontScheme></a:themeElements></a:theme>"
        )
        ct_xml = ct_xml.replace(
            "</Types>",
            '<Override PartName="/xl/theme/theme2.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.theme+xml"/></Types>',
        )
        repls: dict[str, bytes] = {
            "xl/charts/chart1.xml": chart_xml.encode("utf-8"),
            "xl/drawings/drawing1.xml": draw_xml.encode("utf-8"),
            "xl/worksheets/sheet1.xml": sh_xml.encode("utf-8"),
            "xl/theme/theme2.xml": theme2_xml.encode("utf-8"),
            "[Content_Types].xml": ct_xml.encode("utf-8"),
        }
        if comm_name and comm_xml:
            comm_xml = comm_xml.replace(
                "<t>", "<rPr><rFont val=\"Yu Gothic\"/></rPr><t>", 1
            ) if "<r>" in comm_xml else comm_xml
            repls[comm_name] = comm_xml.encode("utf-8")
        _patch_zip_entries(src, repls)

        segs = extract_document("xlsx", src)
        jp_to_vi = {
            "売上表": "Bảng doanh thu",
            "部門": "Phòng ban",
            "金額": "Số tiền",
            "営業部": "Phòng kinh doanh",
            "確認コメント": "Ghi chú xác nhận",
            "部門別売上": "Doanh thu theo phòng ban",
            "注記テキスト": "Văn bản chú thích",
        }
        for seg in segs:
            seg["translated_text"] = jp_to_vi.get(seg["text"], "Đã dịch")
        reconstruct_document("xlsx", src, segs, out, target_lang="vi")

        rep = verify.verify_ooxml(src, out, source_lang="ja", target_lang="vi")
        assert rep.passed is True, rep.as_dict()

        with zipfile.ZipFile(out, "r") as zf:
            out_chart_b = zf.read("xl/charts/chart1.xml")
            out_draw_b = zf.read("xl/drawings/drawing1.xml")
            out_t2 = zf.read("xl/theme/theme2.xml").decode("utf-8")
            out_sh = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
        # Both XML parts parse cleanly AND retain their mc:Ignorable namespace bindings
        ET.fromstring(out_chart_b)
        ET.fromstring(out_draw_b)
        assert b"xmlns:c14=" in out_chart_b and b'mc:Ignorable="c14"' in out_chart_b
        assert b"xmlns:a14=" in out_draw_b and b'mc:Ignorable="a14"' in out_draw_b
        assert "Times New Roman" in out_t2 and "ms mincho" not in out_t2.lower()
        assert 'val="Arial"' in out_sh and "meiryo" not in out_sh.lower()

        # Stripping xmlns:c14 while leaving mc:Ignorable="c14" must fail ooxml_spec
        import shutil  # noqa: PLC0415

        bad_mc = str(tmp_path / "chart_mc_bad.xlsx")
        shutil.copy2(out, bad_mc)
        broken_chart = out_chart_b.replace(
            b'xmlns:c14="http://schemas.microsoft.com/office/drawing/2007/8/2/chart"',
            b"",
        )
        _patch_zip_entries(bad_mc, {"xl/charts/chart1.xml": broken_chart})
        rep_mc = verify.verify_ooxml(src, bad_mc, source_lang="ja", target_lang="vi")
        assert rep_mc.passed is False
        spec_c = next(c for c in rep_mc.checks if c.name == "ooxml_spec")
        assert spec_c.passed is False
        assert "unbound mc:Ignorable prefix 'c14'" in spec_c.detail

    def test_numfmt_weekday_quotes_fiscal_era_custom_literals_x14_children_and_leading_eq_dv(
        self, tmp_path
    ):
        import shutil  # noqa: PLC0415
        from infitrans.engine.reconstructor._ooxml import (  # noqa: PLC0415
            preserve_xml_declaration,
        )
        from infitrans.engine.reconstructor.xlsx import (  # noqa: PLC0415
            _localize_numfmt_code,
        )

        assert _localize_numfmt_code('yyyy"年"m"月"d"日("aaa")"', "vi") == r"yyyy\-mm\-dd"
        assert _localize_numfmt_code('yyyy"年"m"月"d"日"（aaa）', "vi") == r"yyyy\-mm\-dd"
        assert _localize_numfmt_code('yyyy"年"m"月"d"日""("aaa")"', "vi") == r"yyyy\-mm\-dd"
        assert _localize_numfmt_code('[$-ja-JP]ggge"年度"', "vi") == 'yyyy" năm TC"'
        assert _localize_numfmt_code('[$-ja-JP]ggge"年度"', "en") == 'yyyy" FY"'

        src = str(tmp_path / "nf_src.xlsx")
        out = str(tmp_path / "nf_out.xlsx")
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "集計表"
        ws["A1"] = 12
        ws["A1"].number_format = '#,##0"人月"'
        ws["A2"] = 8
        ws["A2"].number_format = '0"桁"'
        ws["A3"] = 2025
        ws["A3"].number_format = '0"年度"'
        ws["A4"] = 45800
        ws["A4"].number_format = '[$-411]ggge"年度"'
        ws["A5"] = 50000
        ws["A5"].number_format = '"合計: "#,##0"円"'
        ws["A6"] = 45800
        ws["A6"].number_format = 'yyyy"年"m"月"d"日("aaa")"'
        wb.save(src)

        # Inject x14:dataValidation with child <x14:errorTitle><xm:f>"..."</xm:f></x14:errorTitle>
        with zipfile.ZipFile(src, "r") as zf:
            sh1_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
        ext_block = (
            '<extLst><ext uri="{CCE6A557-97BC-4b89-ADB6-D9C93CAAB3DF}" '
            'xmlns:x14="http://schemas.microsoft.com/office/spreadsheetml/2009/9/main">'
            '<x14:dataValidations count="1" xmlns:xm="http://schemas.microsoft.com/office/excel/2006/main">'
            '<x14:dataValidation type="whole" operator="greaterThan">'
            '<x14:errorTitle><xm:f>"入力エラー"</xm:f></x14:errorTitle>'
            '<x14:prompt><xm:f>"正の整数を入力してください"</xm:f></x14:prompt>'
            "<x14:formula1><xm:f>0</xm:f></x14:formula1>"
            "<xm:sqref>B2:B10</xm:sqref>"
            "</x14:dataValidation></x14:dataValidations></ext></extLst>"
        )
        sh1_xml = sh1_xml.replace("</worksheet>", ext_block + "</worksheet>")
        _patch_zip_entries(src, {"xl/worksheets/sheet1.xml": sh1_xml.encode("utf-8")})

        segs = extract_document("xlsx", src)
        ext_texts = {s["text"] for s in segs}
        assert {"集計表", "合計:", "入力エラー", "正の整数を入力してください"}.issubset(
            ext_texts
        )

        mapping = {
            "集計表": "Bảng tổng hợp",
            "合計:": "Tổng cộng:",
            "入力エラー": "Lỗi nhập liệu",
            "正の整数を入力してください": "Vui lòng nhập số nguyên dương",
        }
        for s in segs:
            s["translated_text"] = mapping.get(s["text"], s["text"])
        reconstruct_document("xlsx", src, segs, out, target_lang="vi")
        rep = verify.verify_ooxml(src, out, source_lang="ja", target_lang="vi")
        assert rep.passed is True, rep.as_dict()

        with zipfile.ZipFile(out, "r") as zf:
            st_out = zf.read("xl/styles.xml").decode("utf-8")
            sh_out = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
        assert "Tổng cộng: " in st_out
        assert "người-tháng" in st_out
        assert "chữ số" in st_out
        assert "năm TC" in st_out
        assert "Lỗi nhập liệu" in sh_out
        assert "Vui lòng nhập số nguyên dương" in sh_out

        # Leading '=' on missing =_InfiTrans_DV_999 must fail ooxml_spec
        bad_dv = str(tmp_path / "nf_bad_eq_dv.xlsx")
        shutil.copy2(out, bad_dv)
        bad_sh = sh_out.replace(
            "<extLst>",
            '<dataValidations count="1"><dataValidation type="list" sqref="C2:C5">'
            "<formula1>=_InfiTrans_DV_999</formula1></dataValidation></dataValidations><extLst>",
        )
        _patch_zip_entries(bad_dv, {"xl/worksheets/sheet1.xml": bad_sh.encode("utf-8")})
        rep_bad_dv = verify.verify_ooxml(src, bad_dv, source_lang="ja", target_lang="vi")
        assert rep_bad_dv.passed is False
        assert "_InfiTrans_DV_999" in next(
            c for c in rep_bad_dv.checks if c.name == "ooxml_spec"
        ).detail

        # Document-declared xmlns URI takes priority over fallback NS defaults
        custom_raw = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<root xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006">'
            b'<child mc:Ignorable="a14" xmlns:a14="urn:custom-a14"><val>x</val></child></root>'
        )
        c_root = ET.fromstring(custom_raw)
        c_root.find(".//val").text = "y"
        preserved = preserve_xml_declaration(c_root, custom_raw)
        assert b'xmlns:a14="urn:custom-a14"' in preserved


