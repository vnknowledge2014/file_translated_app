"""Tests for 2D ASCII diagram box extraction/wrapping, flanked ASCII tokens, and spacing."""

import os
import tempfile

from infitrans.engine.extractor import _extract_diagram_tokens, extract_plaintext
from infitrans.engine.reconstructor.plaintext import (
    _wrap_into_n_lines,
    reconstruct_plaintext,
    visual_width,
)


class TestDiagramBox2DAndSpacing:
    def test_compact_2d_boxes_merged_and_wrapped_on_reconstruct(self):
        md_content = (
            "```\n"
            "┌──────────────────────────────────────────────────────────────┐\n"
            "│                  社内メンバー (Requester)                       │\n"
            "│                                                              │\n"
            "│  ┌──────────┐ ┌──────────┐ ┌──────────┐ ┌──────────┐       │\n"
            "│  │サービス   │ │ナレッジ  │ │施設予約  │ │イベント  │       │\n"
            "│  │ポータル   │ │閲覧     │ │          │ │参加     │       │\n"
            "│  └────┬─────┘ └────┬─────┘ └────┬─────┘ └────┬─────┘       │\n"
            "│  ┌──────────┐ ┌──────────┐ ┌──────────┐                     │\n"
            "│  │承認      │ │RBAC      │ │RAGチャット│                     │\n"
            "│  │ワーク    │ │権限管理  │ │(将来)    │                     │\n"
            "│  │フロー    │ │          │ │          │                     │\n"
            "│  └──────────┘ └──────────┘ └──────────┘                     │\n"
            "└──────────────────────────────────────────────────────────────┘\n"
            "```\n"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            src = os.path.join(tmpdir, "diag.md")
            with open(src, "w", encoding="utf-8") as f:
                f.write(md_content)

            segs = extract_plaintext(src)
            box_texts = [s["text"] for s in segs if s["type"] == "diagram_box"]
            assert box_texts == [
                "サービスポータル",
                "ナレッジ閲覧",
                "施設予約",
                "イベント参加",
                "承認ワークフロー",
                "RBAC 権限管理",
                "RAGチャット(将来)",
            ]

            translations = {
                "社内メンバー": "Thành viên nội bộ",
                "サービスポータル": "Cổng dịch vụ",
                "ナレッジ閲覧": "Xem tri thức",
                "施設予約": "Đặt chỗ cơ sở",
                "イベント参加": "Tham gia sự kiện",
                "承認ワークフロー": "Quy trình phê duyệt",
                "RBAC 権限管理": "Quản lý quyền RBAC",
                "RAGチャット(将来)": "Chat RAG (Tương lai)",
            }
            for s in segs:
                s["translated_text"] = translations.get(s["text"], s["text"])

            out = os.path.join(tmpdir, "diag_vi.md")
            reconstruct_plaintext(src, segs, out)
            with open(out, "r", encoding="utf-8") as f:
                rendered = f.read()

            # Separator space before (Requester) preserved
            assert "Thành viên nội bộ (Requester)" in rendered
            assert "Thành viên nội bộ(Requester)" not in rendered

            # Every container line inside ``` has identical visual width (aligned right border)
            diag_lines = [
                ln
                for ln in rendered.splitlines()
                if ln and not ln.startswith("```")
            ]
            widths = {visual_width(ln) for ln in diag_lines}
            assert len(widths) == 1, f"Misaligned container lines: {widths}\n{rendered}"

    def test_flanked_ascii_token_and_non_flanked_boundaries(self):
        # Flanked on both sides by JP -> single coherent phrase
        t1 = _extract_diagram_tokens("  │     ├── Agent (複数) ── 一部が Approver 兼任", 10)
        assert [s["text"] for s in t1] == ["複数", "一部が Approver 兼任"]

        # Trailing parenthetical English -> NOT absorbed
        t2 = _extract_diagram_tokens("│  社内メンバー (Requester)  │", 1)
        assert [s["text"] for s in t2] == ["社内メンバー"]

        # Parenthesized [ASCII + JP] -> outer identifier NOT absorbed, inner phrase kept intact
        t3 = _extract_diagram_tokens("SystemAdmin (Office OS 運営)", 2)
        assert [s["text"] for s in t3] == ["Office OS 運営"]

        # Unparenthesized leading English -> NOT absorbed
        t3_plain = _extract_diagram_tokens("SystemAdmin 運営", 2)
        assert [s["text"] for s in t3_plain] == ["運営"]

        # Wide alignment spaces (>2 spaces) after ASCII suffix -> NOT bridged across columns
        t4 = _extract_diagram_tokens("  項目A               項目B  ", 3)
        assert [s["text"] for s in t4] == ["項目", "項目"]

    def test_trailing_separator_space_preserved_on_overflow_and_exact_fit(self):
        md_content = (
            "```\n"
            "┌─────────────────────────────────────────────────────┐\n"
            "│  管理画面 (チケット処理 / 承認 / ナレッジ編集)       │\n"
            "│  管理 (Admin)                                       │\n"
            "└─────────────────────────────────────────────────────┘\n"
            "```\n"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            src = os.path.join(tmpdir, "sep.md")
            with open(src, "w", encoding="utf-8") as f:
                f.write(md_content)

            segs = extract_plaintext(src)
            tmap = {
                "管理画面": "Màn hình quản trị",
                "チケット処理": "Xử lý vé",
                "承認": "Phê duyệt",  # overflow before '/'
                "ナレッジ編集": "Chỉnh sửa tri thức",
                "管理": "Xử lý",  # exact fit: vw('管理')=4 + 1 space == vw('Xử lý')=5!
            }
            for s in segs:
                s["translated_text"] = tmap.get(s["text"], s["text"])

            out = os.path.join(tmpdir, "sep_vi.md")
            reconstruct_plaintext(src, segs, out)
            with open(out, "r", encoding="utf-8") as f:
                res = f.read()

            assert "Phê duyệt / " in res
            assert "Phê duyệt/" not in res
            assert "Xử lý (Admin)" in res
            assert "Xử lý(Admin)" not in res

    def test_terminal_status_prompt_skipped_but_markdown_blockquote_translated(self):
        md_content = (
            "> STATUS: ROOT ACCESS GRANTED.\n"
            "> CMD_EXEC: OK\n"
            "> 詳細: `docs/10_rbac_spec.md`\n"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            src = os.path.join(tmpdir, "term.md")
            with open(src, "w", encoding="utf-8") as f:
                f.write(md_content)

            segs = extract_plaintext(src)
            texts = [s["text"] for s in segs]
            assert "> STATUS: ROOT ACCESS GRANTED." not in texts
            assert "> CMD_EXEC: OK" not in texts
            assert "> 詳細: `docs/10_rbac_spec.md`" in texts

    def test_wrap_into_n_lines_balancing(self):
        assert _wrap_into_n_lines("Tham gia sự kiện", 2, orig_width=10) == [
            "Tham gia",
            "sự kiện",
        ]
        # Fits inside orig_width-2 -> stays on 1 line
        assert _wrap_into_n_lines("Hỗ trợ", 2, orig_width=10) == ["Hỗ trợ", ""]
        # 3-row box prefers 2 balanced lines over 3 when max width is identical
        assert _wrap_into_n_lines("Quy trình phê duyệt", 3, orig_width=10) == [
            "Quy trình",
            "phê duyệt",
            "",
        ]

    def test_freestanding_single_and_side_by_side_2d_boxes_preserved(self):
        """Freestanding leaf boxes (without an outer container) extract as 2D boxes and never merge."""
        md_content = (
            "~~~\n"
            "┌──────────┐  ┌──────────┐\n"
            "│サービス  │  │ナレッジ  │\n"
            "│ポータル  │  │閲覧      │\n"
            "└──────────┘  └──────────┘\n"
            "\n"
            "┌──────────┐\n"
            "│承認      │\n"
            "│フロー    │\n"
            "└──────────┘\n"
            "~~~\n"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            src = os.path.join(tmpdir, "free.md")
            with open(src, "w", encoding="utf-8") as f:
                f.write(md_content)

            segs = extract_plaintext(src)
            box_texts = [s["text"] for s in segs if s["type"] == "diagram_box"]
            assert box_texts == ["サービスポータル", "ナレッジ閲覧", "承認フロー"]

            tmap = {
                "サービスポータル": "Cổng thông tin dịch vụ",
                "ナレッジ閲覧": "Tra cứu kho tri thức",
                "承認フロー": "Quy trình phê duyệt",
            }
            for s in segs:
                s["translated_text"] = tmap[s["text"]]

            out = os.path.join(tmpdir, "free_vi.md")
            reconstruct_plaintext(src, segs, out)
            with open(out, "r", encoding="utf-8") as f:
                rendered = f.read()

            lines = [ln for ln in rendered.splitlines() if ln and not ln.startswith("~~~")]
            # Side-by-side top border keeps TWO separate boxes ("┐  ┌")
            assert "┐  ┌" in lines[0]
            assert "┘  └" in lines[3]
            assert len({visual_width(ln) for ln in lines[:4]}) == 1
            assert len({visual_width(ln) for ln in lines[4:]}) == 1

    def test_markdown_inline_code_cells_skipped_and_wrappers_preserved(self):
        """Standalone ASCII backtick cells are skipped, and dropped backtick/bold wrappers are restored."""
        md_content = (
            "| ファイル | 説明 |\n"
            "|---|---|\n"
            "| `01_requirements.md` | 要件定義書 |\n"
            "| `拠点設定.yaml` | **管理者 (Admin)** |\n"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            src = os.path.join(tmpdir, "tbl.md")
            with open(src, "w", encoding="utf-8") as f:
                f.write(md_content)

            segs = extract_plaintext(src)
            texts = [s["text"] for s in segs]
            assert "`01_requirements.md`" not in texts
            assert "`拠点設定.yaml`" in texts
            assert "**管理者 (Admin)**" in texts

            # Simulate an LLM batch that stripped outer backticks and bold markers
            tmap = {
                "ファイル": "Tệp",
                "説明": "Mô tả",
                "要件定義書": "Tài liệu định nghĩa yêu cầu",
                "`拠点設定.yaml`": "cau_hinh_co_so.yaml",
                "**管理者 (Admin)**": "Quản trị viên (Admin)",
            }
            for s in segs:
                s["translated_text"] = tmap[s["text"]]

            out = os.path.join(tmpdir, "tbl_vi.md")
            reconstruct_plaintext(src, segs, out)
            with open(out, "r", encoding="utf-8") as f:
                rendered = f.read()

            assert "| `01_requirements.md`  | Tài liệu định nghĩa yêu cầu |" in rendered
            assert "| `cau_hinh_co_so.yaml` | **Quản trị viên (Admin)**   |" in rendered
