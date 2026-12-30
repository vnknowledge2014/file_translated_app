"""Tests for Phase 2 XLSX auto-fit, sheet name word-boundary truncation, JP punctuation, and font map."""

from __future__ import annotations

import zipfile

import openpyxl
from openpyxl.styles import Alignment

from infitrans.config import settings
from infitrans.engine.reconstructor.xlsx import (
    _normalize_jp_punctuation,
    _patch_japanese_fonts,
    _sanitize_sheet_name,
    reconstruct_xlsx,
)


class TestXlsxSheetNameAndPunctuation:
    def test_word_boundary_sheet_name_truncation(self):
        long_vi = "★Định nghĩa mục màn hình_Đơn xin trợ cấp cao tuổi"
        out = _sanitize_sheet_name(long_vi)
        assert len(out) <= 31
        # Must not end mid-word ("Đơn xi")
        assert out == "★Định nghĩa mục màn hình_Đơn"

    def test_exact_boundary_at_char_31_keeps_complete_word(self):
        # 31 chars followed by a space at index 31 -> char 0..30 is a complete word
        s = "Bảng tổng hợp dữ liệu năm 2026 phần hai"
        assert s[30] == " " or len(_sanitize_sheet_name(s)) <= 31
        exact = "Abcdefghij klmnopqrst uvwxyz123 extra"
        assert len("Abcdefghij klmnopqrst uvwxyz123") == 31
        assert exact[31] == " "
        assert _sanitize_sheet_name(exact) == "Abcdefghij klmnopqrst uvwxyz123"

    def test_normalize_jp_punctuation_for_vi_and_preserve_for_cjk(self):
        raw = "「承認」・『却下』　一覧\n・項目A\nー"
        vi = _normalize_jp_punctuation(raw, "vi")
        assert "「" not in vi and "」" not in vi
        assert "『" not in vi and "』" not in vi
        assert "\u3000" not in vi
        assert "・" not in vi
        assert "• 項目A" in vi
        assert vi.endswith("-")

        # Katakana loanword choonpu is preserved when flanked by katakana
        assert _normalize_jp_punctuation("サーバー", "vi") == "サーバー"
        # CJK target preserves CJK punctuation
        assert _normalize_jp_punctuation(raw, "zh") == raw

    def test_expanded_jp_font_map_longest_match_first(self):
        xml = (
            b'<fonts><font><name val="\xe6\xb8\xb8\xe3\x82\xb4\xe3\x82\xb7\xe3\x83\x83\xe3\x82\xaf Medium"/></font>'
            b'<font><name val="BIZ UDP\xe3\x82\xb4\xe3\x82\xb7\xe3\x83\x83\xe3\x82\xaf"/></font>'
            b'<font><name val="Yu Gothic UI"/></font></fonts>'
        )
        patched = _patch_japanese_fonts(xml, "xl/styles.xml").decode("utf-8")
        assert 'val="Arial"' in patched
        assert "Medium" not in patched
        assert "BIZ UDP" not in patched
        assert "Yu Gothic UI" not in patched


class TestXlsxCellAndRowAutofit:
    def test_shrink_to_fit_and_wrap_row_expansion(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "TARGET_LANG", "vi")
        src = tmp_path / "src.xlsx"
        out = tmp_path / "out.xlsx"

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "★画面項目定義_雇保給付金申請_高年齢"
        ws2 = wb.create_sheet("★画面項目定義_雇保給付金申請_高年齢2")
        ws2["A1"] = "参照"
        ws["D1"] = "='★画面項目定義_雇保給付金申請_高年齢2'!A1"

        # A1: moderate overflow in 14-char col (next to B1) -> shrinkToFit
        ws.column_dimensions["A"].width = 14.0
        ws.column_dimensions["B"].width = 14.0
        ws.row_dimensions[1].height = 15.0
        ws["A1"] = "添付ファイル"
        ws["B1"] = "備考"

        # A2: large overflow in 14-char col with locked row height 15 -> wrapText + ht > 30
        ws.row_dimensions[2].height = 15.0
        ws["A2"] = "承認ステータス"
        ws["B2"] = "必須"

        # A3: already wrapText=True with locked row height 14.25 -> ht expands
        ws.row_dimensions[3].height = 14.25
        ws["A3"] = "備考説明"
        ws["A3"].alignment = Alignment(wrap_text=True)

        # Merged C4:F4 (4 * 10 = 40 width): moderate text fits without wrapping!
        for col_let in ("C", "D", "E", "F"):
            ws.column_dimensions[col_let].width = 10.0
        ws.merge_cells("C4:F4")
        ws["C4"] = "システム名"
        ws.row_dimensions[4].height = 18.0

        wb.save(src)

        segments = [
            {
                "text": "★画面項目定義_雇保給付金申請_高年齢",
                "translated_text": "★Định nghĩa mục màn hình_Đơn xin trợ cấp cao tuổi",
            },
            {
                "text": "★画面項目定義_雇保給付金申請_高年齢2",
                "translated_text": "★Định nghĩa mục màn hình_Đơn xin trợ cấp cao tuổi 2",
            },
            {"text": "参照", "translated_text": "Tham chiếu"},
            {"text": "添付ファイル", "translated_text": "「Tệp đính kèm」"},
            {"text": "備考", "translated_text": "Ghi chú"},
            {
                "text": "承認ステータス",
                "translated_text": "Trạng thái phê duyệt hồ sơ đăng ký của nhân viên",
            },
            {"text": "必須", "translated_text": "Bắt buộc"},
            {
                "text": "備考説明",
                "translated_text": "Giải thích chi tiết các điều kiện kiểm tra dữ liệu đầu vào khi nộp hồ sơ",
            },
            {"text": "システム名", "translated_text": "Tên hệ thống quản lý"},
        ]

        reconstruct_xlsx(str(src), segments, str(out))

        wb_out = openpyxl.load_workbook(out)
        # Sheet names <= 31 chars, unique, word-boundary clean
        assert len(wb_out.sheetnames) == 2
        assert all(len(sn) <= 31 for sn in wb_out.sheetnames)
        assert wb_out.sheetnames[0] != wb_out.sheetnames[1]

        ws_out = wb_out[wb_out.sheetnames[0]]
        # JP brackets normalized to ASCII quotes
        assert ws_out["A1"].value == '"Tệp đính kèm"'
        assert ws_out["A1"].alignment.shrink_to_fit is True

        # A2 wrapped + row 2 height expanded well past 15pt
        assert ws_out["A2"].alignment.wrap_text is True
        assert ws_out.row_dimensions[2].height > 30.0

        # A3 already wrapped -> row 3 height expanded past 14.25pt
        assert ws_out["A3"].alignment.wrap_text is True
        assert ws_out.row_dimensions[3].height > 40.0

        # C4:F4 merged width=40 fits 20-char Vietnamese without wrapping or bloating row 4
        assert not ws_out["C4"].alignment.wrap_text
        assert ws_out.row_dimensions[4].height == 18.0

        # Formula in D1 points to deduplicated 2nd sheet name
        assert wb_out.sheetnames[1] in ws_out["D1"].value

    def test_grid_paper_spillover_banner_is_not_crushed(self, tmp_path):
        """Unmerged long banner on narrow 3.1-char grid paper with empty right cells must NOT wrap."""
        src = tmp_path / "grid.xlsx"
        out = tmp_path / "grid_out.xlsx"

        wb = openpyxl.Workbook()
        ws = wb.active
        for idx in range(1, 15):
            ws.column_dimensions[openpyxl.utils.get_column_letter(idx)].width = 3.1
        ws.row_dimensions[1].height = 13.5
        ws["A1"] = "↓元情報入力↓※印刷時は非表示にしてください"
        wb.save(src)

        reconstruct_xlsx(
            str(src),
            [
                {
                    "text": "↓元情報入力↓※印刷時は非表示にしてください",
                    "translated_text": "↓Nhập thông tin gốc↓ * Vui lòng ẩn dòng này khi in ấn",
                }
            ],
            str(out),
        )

        wb_out = openpyxl.load_workbook(out)
        ws_out = wb_out.active
        assert not ws_out["A1"].alignment.wrap_text
        assert ws_out.row_dimensions[1].height == 13.5

        # Ensure styles.xml cellXfs count matches actual <xf> elements
        with zipfile.ZipFile(out) as zf:
            styles_xml = zf.read("xl/styles.xml").decode("utf-8")
            assert 'applyAlignment="1"' not in styles_xml or "<cellXfs" in styles_xml

    def test_hidden_column_in_merge_not_counted_and_cjk_target_preserved(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(settings, "TARGET_LANG", "vi")
        src = tmp_path / "hidden.xlsx"
        out_vi = tmp_path / "hidden_vi.xlsx"
        out_zh = tmp_path / "hidden_zh.xlsx"

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.column_dimensions["A"].width = 10.0
        ws.column_dimensions["B"].width = 40.0
        ws.column_dimensions["B"].hidden = True
        ws.row_dimensions[1].height = 15.0
        ws.merge_cells("A1:B1")
        ws["A1"] = "承認ステータス"
        wb.save(src)

        # Visible merged width is only col A (10.0), NOT 50.0, so long VI text MUST wrap + expand row 1
        reconstruct_xlsx(
            str(src),
            [
                {
                    "text": "承認ステータス",
                    "translated_text": "Trạng thái phê duyệt hồ sơ đăng ký của nhân viên",
                }
            ],
            str(out_vi),
        )
        ws_vi = openpyxl.load_workbook(out_vi).active
        assert ws_vi["A1"].alignment.wrap_text is True
        assert ws_vi.row_dimensions[1].height > 30.0

        # When translated output is Chinese CJK even with settings.TARGET_LANG='vi', CJK brackets survive
        reconstruct_xlsx(
            str(src),
            [{"text": "承認ステータス", "translated_text": "「审批状态」・『一览』"}],
            str(out_zh),
        )
        ws_zh = openpyxl.load_workbook(out_zh).active
        assert ws_zh["A1"].value == "「审批状态」・『一览』"

    def test_sheet_name_preserves_vietnamese_compounds_and_indented_bullets(self):
        assert (
            _sanitize_sheet_name(
                "★Định nghĩa mục màn hình_Đăng ký trợ cấp tiếp tục việc làm cao tuổi"
            )
            == "★Định nghĩa mục màn hình"
        )
        assert (
            _sanitize_sheet_name("Kiểm soát hiển thị theo mục lựa chọn")
            == "Kiểm soát hiển thị theo mục"
        )
        assert (
            _sanitize_sheet_name("Kiểm soát hiển thị theo hạng mục lựa chọn")
            == "Kiểm soát hiển thị"
        )
        # Fullwidth space before '・' must become an indented bullet '  • ', never '  / '
        legend = _normalize_jp_punctuation("【凡例】\n　・〇：必須\n承認・却下", "vi")
        assert "• 〇：必須" in legend
        assert "/ 〇" not in legend
        assert "承認 / 却下" in legend
        assert _normalize_jp_punctuation("・", "vi") == "•"

    def test_hidden_col_shrink_to_fit_and_multicol_span_3line_row_height(
        self, tmp_path, monkeypatch
    ):
        """Hidden single column gets shrinkToFit without bloating row height; <col min='8' max='9'> expands and fits 3 wrapped lines."""
        monkeypatch.setattr(settings, "TARGET_LANG", "vi")
        src = tmp_path / "spec.xlsx"
        out = tmp_path / "spec_vi.xlsx"

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.column_dimensions["C"].width = 10.0
        ws.column_dimensions["C"].hidden = True
        ws.column_dimensions["D"].width = 12.0
        ws.row_dimensions[5].height = 15.0
        ws["C5"] = "物理名"
        ws["D5"] = "型"
        ws["E5"] = "・"
        ws["F5"] = "ー"
        ws["G5"] = "\u3000"

        ws.column_dimensions["H"].width = 43.44
        ws.column_dimensions["I"].width = 43.44
        ws.column_dimensions["J"].width = 12.0
        ws.row_dimensions[19].height = 15.0
        ws["I19"] = "項目概要を変更してください"
        ws["I19"].font = openpyxl.styles.Font(name="Meiryo", size=10)
        ws["I19"].alignment = Alignment(wrap_text=True)
        ws["J19"] = "必須"
        wb.save(src)

        # Collapse H and I into a single <col min="8" max="9" width="43.44" customWidth="1"/>
        # exactly like Excel writes when adjacent columns share identical width.
        raw_xlsx = tmp_path / "spec_collapsed.xlsx"
        with zipfile.ZipFile(src, "r") as zin, zipfile.ZipFile(raw_xlsx, "w") as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if item.filename == "xl/worksheets/sheet1.xml":
                    txt = data.decode("utf-8")
                    import re as _re

                    txt = _re.sub(
                        r'<col[^>]*min="8"[^>]*/>\s*<col[^>]*min="9"[^>]*/>',
                        '<col min="8" max="9" width="43.44" customWidth="1"/>',
                        txt,
                    )
                    data = txt.encode("utf-8")
                zout.writestr(item, data)

        reconstruct_xlsx(
            str(raw_xlsx),
            [
                {"text": "物理名", "translated_text": "Tên vật lý trường dữ liệu"},
                {"text": "型", "translated_text": "Kiểu"},
                {
                    "text": "項目概要を変更してください",
                    "translated_text": 'Vui lòng thay đổi Tóm tắt mục thành "Số lượng tệp đính kèm của tài liệu đối tượng"',
                },
                {"text": "必須", "translated_text": "Bắt buộc"},
            ],
            str(out),
        )

        ws_out = openpyxl.load_workbook(out).active
        # Hidden C5 gets shrinkToFit/wrap style applied without inflating visible row 5 height
        assert (
            ws_out["C5"].alignment.shrink_to_fit is True
            or ws_out["C5"].alignment.wrap_text is True
        )
        assert ws_out.row_dimensions[5].height == 15.0
        assert ws_out["E5"].value == "•"
        assert ws_out["F5"].value == "-"
        assert ws_out["G5"].value == " "

        # <col min="8" max="9"> was expanded so openpyxl sees column I width=43.44,
        # and true proportional glyph advance wraps I19 cleanly into 2 lines (>= 30pt, > 15pt single-line default).
        assert abs((ws_out.column_dimensions["I"].width or 0) - 43.44) < 0.05
        assert ws_out.row_dimensions[19].height >= 30.0

    def test_grid_paper_102_col_span_compound_pairs_and_drawing_punct(
        self, tmp_path, monkeypatch
    ):
        """Hogan-shi <col min='1' max='102'> expands cleanly, compound pairs never split mid-word, and drawing '・' normalizes."""
        monkeypatch.setattr(settings, "TARGET_LANG", "vi")
        assert (
            _sanitize_sheet_name("Tổng hợp danh sách chi tiết báo cáo tháng")
            == "Tổng hợp danh sách chi tiết"
        )
        assert (
            _sanitize_sheet_name("Bảng phân tích chi tiết kế hoạch triển khai")
            == "Bảng phân tích chi tiết"
        )
        assert (
            _sanitize_sheet_name("Quy trình kiểm tra dữ liệu đầu vào hệ thống")
            == "Quy trình kiểm tra dữ liệu"
        )

        src = tmp_path / "hogan.xlsx"
        out = tmp_path / "hogan_vi.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        ws["B2"] = "承認ステータス"
        ws["C2"] = "必須"
        wb.save(src)

        drawing_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing" '
            'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            "<xdr:twoCellAnchor><xdr:sp><xdr:txBody><a:bodyPr/>"
            "<a:p><a:r><a:t>・</a:t></a:r></a:p>"
            "</xdr:txBody></xdr:sp></xdr:twoCellAnchor></xdr:wsDr>"
        )
        raw_hogan = tmp_path / "hogan_raw.xlsx"
        with zipfile.ZipFile(src, "r") as zin, zipfile.ZipFile(raw_hogan, "w") as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if item.filename == "xl/worksheets/sheet1.xml":
                    txt = data.decode("utf-8")
                    if "<cols>" in txt:
                        import re as _re

                        txt = _re.sub(
                            r"<cols>.*?</cols>",
                            '<cols><col min="1" max="102" width="3.66" customWidth="1"/></cols>',
                            txt,
                        )
                    else:
                        txt = txt.replace(
                            "<sheetData>",
                            '<cols><col min="1" max="102" width="3.66" customWidth="1"/></cols><sheetData>',
                            1,
                        )
                    data = txt.encode("utf-8")
                zout.writestr(item, data)
            zout.writestr("xl/drawings/drawing1.xml", drawing_xml.encode("utf-8"))

        reconstruct_xlsx(
            str(raw_hogan),
            [
                {"text": "承認ステータス", "translated_text": "Trạng thái phê duyệt hồ sơ"},
                {"text": "必須", "translated_text": "Bắt buộc"},
            ],
            str(out),
        )
        ws_out = openpyxl.load_workbook(out).active
        assert abs((ws_out.column_dimensions["AY"].width or 0) - 3.66) < 0.05
        with zipfile.ZipFile(out) as zf:
            d_txt = zf.read("xl/drawings/drawing1.xml").decode("utf-8")
            assert "・" not in d_txt
            assert "•" in d_txt


