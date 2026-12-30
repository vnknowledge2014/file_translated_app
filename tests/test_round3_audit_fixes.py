"""Round 3 deep-audit regression tests for InfiTransCLI.

Covers NEW-C1, NEW-H1/NEW-H3, NEW-H4/NEW-M2, H1, H2, M1, and all P2 polish
items (visual CJK/RTL/blank-input rules, vision language names & glossary
forwarding, prompt matrix tautology & literal hygiene, inline backtick span
restoration, pyproject packaging, Harness2 zh-TW surface, CLI auto-glossary
re-resolution, and optimize-prompts temp directory cleanup).
"""

from __future__ import annotations

import io
import json
import tempfile
import tomllib
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import docx
import openpyxl
import pytest
from click.testing import CliRunner

from infitrans.cli import cli
from infitrans.engine import regenerate, verify, vision
from infitrans.engine.extractor import extract_docx, extract_xlsx
from infitrans.engine.glossary import (
    GlossaryFormatError,
    format_glossary_prompt_block,
    parse_glossary_bytes,
)
from infitrans.engine.prompt_router import PromptRouter
from infitrans.engine.reconstructor._ooxml import build_docx_paragraph_plan
from infitrans.engine.reconstructor.docx import reconstruct_docx
from infitrans.engine.translator import (
    Translator,
    _build_single_segment_system_prompt,
    _restore_inline_backtick_tokens,
    _sanitize_unexpected_batch_delimiter,
)
from infitrans.utils import language_detect
from infitrans.utils.safe_xml import UnsafeXMLError, safe_fromstring, safe_parse
from omni_integration.harness2_substrate import (
    INFITRANS_SURFACE,
    OmniSubstrate,
    is_allowed,
)

CLI_ROOT = Path(__file__).resolve().parents[1]
PROMPTS_DIR = CLI_ROOT / "infitrans" / "prompts"


class TestNewC1FasttextDetect:
    """NEW-C1: _fasttext_detect supports fast-langdetect >=1.0 list[dict] and legacy dict."""

    def test_fasttext_detect_handles_list_of_dicts_and_legacy_dict_and_zh_tw(
        self, monkeypatch
    ):
        calls: list[str] = []

        def _fake_detect(text: str, **_kwargs):
            calls.append(text)
            if "日本語" in text:
                return [{"lang": "ja", "score": 0.98}]
            if "繁體" in text:
                return [{"lang": "zh-tw", "score": 0.93}]
            if "legacy" in text:
                return {"lang": "de", "score": 0.91}
            if "empty" in text:
                return []
            return [{"lang": "fr", "score": 0.89}]

        monkeypatch.setattr(language_detect, "_HAS_FAST_LANGDETECT", True)
        monkeypatch.setattr(language_detect, "ft_detect", _fake_detect)

        assert language_detect._fasttext_detect("日本語の文章\n二行目") == ("ja", 0.98)
        assert "\n" not in calls[-1]
        assert language_detect._fasttext_detect("繁體中文測試") == ("zh-TW", 0.93)
        assert language_detect._fasttext_detect("legacy dict sample") == ("de", 0.91)
        assert language_detect._fasttext_detect("empty sample") == (None, 0.0)
        assert language_detect._fasttext_detect("   ") == (None, 0.0)

        monkeypatch.setattr(
            language_detect, "ft_detect", lambda _t, **_k: [{"lang": "ms", "score": 0.95}]
        )
        assert language_detect._fasttext_detect("Selamat pagi semua") == ("id", 0.95)

    def test_live_fasttext_latin_and_cjk_detection_and_leak_checks(self):
        assert (
            language_detect.detect_document_language(
                [{"text": "Bonjour, comment allez-vous aujourd'hui dans ce projet ?"}]
            )
            == "fr"
        )
        assert (
            language_detect.detect_document_language(
                [{"text": "繁體中文系統管理與權限設定說明文件"}]
            )
            == "zh-TW"
        )
        # Unsupported FastText ISO codes (e.g. 'it') must return None rather than crashing PromptRouter
        detected_it = language_detect.detect_document_language(
            [{"text": "Ciao mondo, come stai oggi in questo progetto?"}]
        )
        assert detected_it is None
        PromptRouter().build_prompt(detected_it or "en", "vi", "general", "md")
        assert (
            language_detect.has_source_language(
                "This system requires administrator approval before deployment.",
                "en",
                "vi",
            )
            is True
        )
        assert (
            language_detect.has_source_language("系統管理與權限設定", "ja", "zh-TW")
            is False
        )
        assert (
            language_detect.has_source_language("システム管理の設定", "ja", "zh-TW")
            is True
        )
        assert (
            language_detect.has_source_language("简体软件系统", "zh", "zh-TW") is True
        )
        assert (
            language_detect.has_source_language("繁體中文系統", "zh", "zh-TW") is False
        )


class TestNewH1AndH3SecurityAndSanitization:
    """NEW-H1 & NEW-H3: UTF-16/UTF-32 XXE blocking, XLSX bomb caps, prompt sanitization."""

    @pytest.mark.parametrize("encoding", ["utf-8", "utf-16", "utf-16-le", "utf-16-be", "utf-32"])
    def test_safe_xml_blocks_xxe_across_utf8_utf16_and_utf32(
        self, tmp_path, encoding: str
    ):
        xxe_xml = (
            '<?xml version="1.0"?>'
            '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
            "<root>&xxe;</root>"
        )
        raw = xxe_xml.encode(encoding)
        if encoding == "utf-16-le":
            raw = b"\xff\xfe" + raw
        elif encoding == "utf-16-be":
            raw = b"\xfe\xff" + raw

        with pytest.raises(UnsafeXMLError):
            safe_fromstring(raw)

        xml_file = tmp_path / f"xxe_{encoding}.xml"
        xml_file.write_bytes(raw)
        with pytest.raises(UnsafeXMLError):
            safe_parse(xml_file)

    @pytest.mark.parametrize(
        "encoding", ["utf-8", "utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"]
    )
    def test_safe_xml_and_glossary_block_padded_no_bom_and_long_comment_dtd_bypasses(
        self, encoding: str
    ):
        # 140+ leading spaces (pushes '<' past 256 bytes in UTF-16/UTF-32 without BOM)
        padded_dtd = (
            " " * 160
            + '<!DOCTYPE lolz [<!ENTITY lol "EXPANDED_SECRET_PAYLOAD">]>'
            + "<sst><si><t>テナント</t></si><si><t>&lol;</t></si></sst>"
        ).encode(encoding)
        with pytest.raises(UnsafeXMLError):
            safe_fromstring(padded_dtd)

        # >64KB XML comment prefix before <!DOCTYPE ...>
        long_comment_dtd = (
            "<!--"
            + ("A" * 70_000)
            + '-->\n<!DOCTYPE lolz [<!ENTITY lol "UTF8_ENTITY_EXPANDED">]>'
            + "<root>&lol;</root>"
        ).encode(encoding)
        with pytest.raises(UnsafeXMLError):
            safe_fromstring(long_comment_dtd)

        # Unparsed entity / notation declaration
        notation_dtd = (
            '<!DOCTYPE doc [<!NOTATION png SYSTEM "image/png">'
            '<!ENTITY ext SYSTEM "file:///etc/passwd" NDATA png>]><doc/>'
        ).encode(encoding)
        with pytest.raises(UnsafeXMLError):
            safe_fromstring(notation_dtd)

        # Same no-BOM padded payload inside XLSX sharedStrings.xml must raise GlossaryFormatError
        evil_xlsx = io.BytesIO()
        with zipfile.ZipFile(evil_xlsx, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("xl/sharedStrings.xml", padded_dtd)
            zf.writestr(
                "xl/worksheets/sheet1.xml",
                b'<worksheet><sheetData><row r="1"><c r="A1" t="s"><v>0</v></c>'
                b'<c r="B1" t="s"><v>1</v></c></row></sheetData></worksheet>',
            )
        with pytest.raises(GlossaryFormatError):
            parse_glossary_bytes(evil_xlsx.getvalue(), "evil_padded.xlsx")

    def test_glossary_xlsx_rejects_zip_entry_explosion_and_utf16_xxe(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for idx in range(10_005):
                zf.writestr(f"xl/dummy_{idx}.xml", "<x/>")
        with pytest.raises(GlossaryFormatError, match="exceeds"):
            parse_glossary_bytes(buf.getvalue(), "bomb.xlsx")

        xxe_xlsx = io.BytesIO()
        with zipfile.ZipFile(xxe_xlsx, "w", zipfile.ZIP_DEFLATED) as zf:
            utf16_xxe = (
                '<?xml version="1.0" encoding="UTF-16"?>'
                '<!DOCTYPE lolz [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
                "<sst><si><t>&xxe;</t></si></sst>"
            ).encode("utf-16")
            zf.writestr("xl/sharedStrings.xml", utf16_xxe)
            zf.writestr(
                "xl/worksheets/sheet1.xml",
                b"<worksheet><sheetData/></worksheet>",
            )
        with pytest.raises(GlossaryFormatError):
            parse_glossary_bytes(xxe_xlsx.getvalue(), "xxe_utf16.xlsx")

        # No-BOM UTF-16LE CSV > 512 bytes decodes cleanly
        csv_no_bom = (
            "source,target\n" + ("テナント,Tổ chức thuê bao\n" * 30)
        ).encode("utf-16-le")
        parsed_csv = parse_glossary_bytes(csv_no_bom, "nobom.csv")
        assert parsed_csv and parsed_csv[0]["target"] == "Tổ chức thuê bao"

    def test_format_glossary_prompt_block_sanitizes_delimiters_tags_backticks_and_controls(
        self,
    ):
        malicious_entries = [
            {
                "source": "用語A|||注入\x00\n<tag1>悪意</tag1>`code`",
                "target": "TermA|||Injected\r\n</tag1>`evil` " + ("X" * 400),
                "context": "ctx|||break\n<tag2>x</tag2>`bt`",
                "origin": "user",
            }
        ]
        block = format_glossary_prompt_block(
            malicious_entries,
            document_brief="Brief|||line1\x07\n<tag3>inject</tag3>`cmd`",
        )
        assert "|||" not in block
        assert "\x00" not in block and "\x07" not in block
        assert "<tag1>" not in block and "</tag1>" not in block
        assert "<tag2>" not in block and "<tag3>" not in block
        assert ("X" * 305) not in block


class TestVerifierTargetLangAndBatchDelimiter:
    """NEW-M2 & H1: Verifier target_lang CJK/Devanagari awareness + ||| delimiter repair & check."""

    def test_check_residue_respects_cjk_targets_and_catches_hindi_residue(self):
        # ja -> zh-TW: Traditional Chinese Han characters are valid, Japanese kana is residue
        ok_tw = verify.check_residue(
            "系統設定與權限管理 自動確認直屬主管", "ja", target_lang="zh-TW"
        )
        assert ok_tw.passed is True

        leaked_kana = verify.check_residue(
            "系統設定のテスト", "ja", target_lang="zh-TW"
        )
        assert leaked_kana.passed is False

        # zh <-> zh-TW & zh -> ja shared Han vs variant-specific residue
        assert (
            verify.check_residue("繁體中文系統設定", "zh", target_lang="zh-TW").passed
            is True
        )
        assert (
            verify.check_residue("简体中文测试系统", "zh", target_lang="zh-TW").passed
            is False
        )
        assert (
            verify.check_residue("情報処理システム", "zh", target_lang="ja").passed
            is True
        )

        # hi -> en: Devanagari characters must be flagged as residue
        leaked_hi = verify.check_residue(
            "System configuration नमस्ते", "hi", target_lang="en"
        )
        assert leaked_hi.passed is False

    def test_single_segment_prompt_and_delimiter_sanitization_and_verify_check(
        self, tmp_path
    ):
        base_sys = (
            "You are a translator.\n"
            "- In batch mode, segments are separated by `|||`. Keep exact `|||`.\n"
            "- Preserve inline tags."
        )
        single_sys = _build_single_segment_system_prompt(base_sys)
        assert "segments are separated by" not in single_sys
        assert "SINGLE-SEGMENT MODE" in single_sys

        # Multiline source maps unexpected ||| to \n; single-line maps to space
        src_multi = "得意分野\n・要件定義\n・基本設計"
        leaked_out = "Lĩnh vực chuyên môn|||• Định nghĩa yêu cầu|||• Thiết kế cơ bản"
        repaired = _sanitize_unexpected_batch_delimiter(src_multi, leaked_out)
        assert "|||" not in repaired
        assert repaired.splitlines() == [
            "Lĩnh vực chuyên môn",
            "• Định nghĩa yêu cầu",
            "• Thiết kế cơ bản",
        ]
        assert _sanitize_unexpected_batch_delimiter("A|||B", "A|||B") == "A|||B"

        # Verify plaintext delimiter check catches unexpected |||
        src_md = tmp_path / "src.md"
        bad_md = tmp_path / "bad.md"
        good_md = tmp_path / "good.md"
        src_md.write_text("# 概要\n要件定義と設計\n", encoding="utf-8")
        bad_md.write_text("# Tổng quan\nĐịnh nghĩa|||Thiết kế\n", encoding="utf-8")
        good_md.write_text("# Tổng quan\nĐịnh nghĩa và thiết kế\n", encoding="utf-8")

        rep_bad = verify.verify_plaintext(
            str(src_md), str(bad_md), "ja", target_lang="vi"
        )
        assert rep_bad.passed is False
        assert any(c.name == "delimiter" and not c.passed for c in rep_bad.checks)

        rep_good = verify.verify_plaintext(
            str(src_md), str(good_md), "ja", target_lang="vi"
        )
        assert rep_good.passed is True

    @pytest.mark.asyncio
    async def test_poisoned_cache_entry_with_delimiter_is_ignored_and_healed(
        self, tmp_path
    ):
        db_path = str(tmp_path / "poison.db")
        client = AsyncMock()
        client.generate = AsyncMock(return_value="Dòng 1\nDòng 2")
        translator = Translator(client, "gemma4:e4b", cache_db_path=db_path)
        await translator._init_cache()

        seg_text = "一行目\n二行目"
        import hashlib

        seg_hash = hashlib.sha256("0\n\n".encode("utf-8")).hexdigest()[:8]
        await translator._set_cached_translation(
            seg_text, "Dòng 1|||Dòng 2", "ja", "vi", f"general#{seg_hash}"
        )

        segs = [{"text": seg_text, "type": "table_cell"}]
        await translator.translate_batch(
            segs, "xlsx", domain_code="general", source_lang="ja", target_lang="vi"
        )
        assert segs[0]["translated_text"] == "Dòng 1\nDòng 2"
        assert "|||" not in segs[0]["translated_text"]
        assert client.generate.call_count == 1
        assert "SINGLE-SEGMENT MODE" in client.generate.call_args.kwargs["system"]

        # 1-segment batch whose source legitimately contains ||| preserves it without splitting
        client_pipe = AsyncMock()
        client_pipe.generate = AsyncMock(return_value="Mục A ||| Mục B")
        t_pipe = Translator(client_pipe, "gemma4:e4b", cache_db_path=db_path)
        pipe_segs = [{"text": "項目A ||| 項目B", "type": "body"}]
        await t_pipe.translate_batch(
            pipe_segs, "md", domain_code="general", source_lang="ja", target_lang="vi"
        )
        assert pipe_segs[0]["translated_text"] == "Mục A ||| Mục B"
        assert client_pipe.generate.call_count == 1


class TestH2TechnicalIdentifierProtection:
    """H2: Standalone PascalCase / camelCase / snake_case identifiers stay untouched."""

    def test_xlsx_skips_pascal_camel_snake_api_identifiers_but_keeps_natural_english(
        self, tmp_path
    ):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "API"
        ws.append(["No", "機能名", "Method", "API名", "English Label"])
        ws.append([1, "テナント詳細取得", "GET", "GetTenantDetail", "Save Changes"])
        ws.append([2, "ユーザー作成", "POST", "createUserAccount", "User Profile"])
        ws.append([3, "IDカラム", "GET", "tenant_org_id", "Overview"])
        ws.append([4, "FAQキー", "GET", "FAQId", "APIs"])
        ws.append([5, "内部ID", "GET", "_user_id", "URLs"])
        ws.append([6, "ルート", "GET", "GET /api/v1/users", "Introduction"])
        xlsx_path = tmp_path / "api.xlsx"
        wb.save(str(xlsx_path))

        segs_ja = extract_xlsx(str(xlsx_path))
        extracted_texts = {s["text"] for s in segs_ja}
        assert "GetTenantDetail" not in extracted_texts
        assert "createUserAccount" not in extracted_texts
        assert "tenant_org_id" not in extracted_texts
        assert "FAQId" not in extracted_texts
        assert "_user_id" not in extracted_texts
        assert "GET /api/v1/users" not in extracted_texts
        assert "テナント詳細取得" in extracted_texts
        assert "Save Changes" in extracted_texts
        assert "Overview" in extracted_texts
        assert "APIs" in extracted_texts
        assert "URLs" in extracted_texts
        assert "Introduction" in extracted_texts

        for code_id in (
            "GetTenantDetail",
            "createUserAccount",
            "tenant_org_id",
            "FAQId",
            "SSOId",
            "_user_id",
            "GET /api/v1/users",
        ):
            assert language_detect.is_technical_term(code_id, "it_software") is True
            assert language_detect.has_source_language(code_id, "en", "vi") is False
        assert (
            language_detect.has_source_language(
                "Please save your changes before leaving.", "en", "vi"
            )
            is True
        )


class TestM1DocxFootnoteAnchorAndNonCjkSentenceSplit:
    """M1: Inline <tagK>[N]</tagK> citation runs (DOCX & PPTX), native <w:footnoteReference>, and sentence split."""

    def test_docx_native_footnote_and_multi_chunk_citation_stay_anchored(
        self, tmp_path
    ):
        from docx.oxml import parse_xml
        from pptx import Presentation

        from infitrans.engine.extractor import extract_pptx
        from infitrans.engine.reconstructor.pptx import reconstruct_pptx

        doc = docx.Document()
        # Paragraph 1: native Word <w:footnoteReference w:id="1"/> after ellipsis 'M26, M9, JM7...'
        p = doc.add_paragraph()
        r_bold = p.add_run("ギ酸（ぎさん、英: formic acid）")
        r_bold.bold = True
        p.add_run("とは、低級のカルボン酸の一つである。台木は M26, M9, JM7...")

        w_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
        p._p.append(
            parse_xml(
                f'<w:r xmlns:w="{w_ns}">'
                f'<w:rPr><w:rStyle w:val="FootnoteReference"/></w:rPr>'
                f'<w:footnoteReference w:id="1"/>'
                f"</w:r>"
            )
        )
        p.add_run("。分子量は 46.03 である。")

        # Paragraph 2: >500-char 2-chunk paragraph with [1] superscript at end of chunk 1
        p_long = doc.add_paragraph()
        chunk0_jp = ("リンゴの有袋栽培には貯蔵性向上と着色向上の効果がある。" * 20)
        p_long.add_run(chunk0_jp + "近年は人工授粉も広く行われている。またはギ酸カルシウム剤を散布する場合もある")
        r_sup = p_long.add_run("[1]")
        r_sup.font.superscript = True
        p_long.add_run("。")

        # Paragraph 3: Mid-sentence citations + [注1] citation stay at exact semantic positions
        p_mid = doc.add_paragraph()
        p_mid.add_run("スミス氏")
        r_m1 = p_mid.add_run("[1]")
        r_m1.font.superscript = True
        p_mid.add_run("は増加したと述べ、佐藤氏")
        r_m2 = p_mid.add_run("[注2]")
        r_m2.font.superscript = True
        p_mid.add_run("は減少したと述べた。")

        # Paragraph 4: >500-char non-CJK English paragraph splits cleanly on '. '
        p_en = doc.add_paragraph()
        p_en.add_run(
            "First architectural sentence describes the authentication layer in detail. " * 10
        )
        en_plan = build_docx_paragraph_plan(p_en._p, max_seg_chars=300)
        assert len(en_plan.chunks) >= 2

        src_docx = tmp_path / "fn_src.docx"
        out_docx = tmp_path / "fn_out.docx"
        doc.save(str(src_docx))

        segs = extract_docx(str(src_docx))
        assert len(segs) >= 5
        assert "<tag1>[1]</tag1>" in segs[2]["text"]
        assert "<tag1>[1]</tag1>" in segs[3]["text"]
        assert "<tag2>[注2]</tag2>" in segs[3]["text"]

        segs[0]["translated_text"] = (
            "<tag1>Axit formic (tiếng Anh: formic acid)</tag1> là một trong những "
            "axit cacboxylic bậc thấp. Gốc ghép gồm M26, M9, JM7... Khối lượng phân tử là 46,03."
        )
        segs[1]["translated_text"] = (
            "Việc bao túi giúp tăng thời gian bảo quản. Ngoài ra, nó còn giúp quả lên màu đẹp hơn. " * 5
        ).strip()
        segs[2]["translated_text"] = (
            "Gần đây phương pháp thụ phấn nhân tạo được áp dụng rộng rãi. "
            "Ngoài ra một số nơi phun chế phẩm canxi formate<tag1>[1]</tag1>."
        )
        segs[3]["translated_text"] = (
            "Ông Smith<tag1>[1]</tag1> cho biết đã tăng, còn ông Sato<tag2>[注2]</tag2> cho biết đã giảm."
        )
        for s in segs[4:]:
            s["translated_text"] = s["text"]

        reconstruct_docx(str(src_docx), segs, str(out_docx), target_lang="vi")

        with zipfile.ZipFile(out_docx, "r") as zf:
            xml_bytes = zf.read("word/document.xml")
        root = safe_fromstring(xml_bytes)
        paras = root.findall(f".//{{{w_ns}}}p")

        tokens_p0: list[str] = []
        for r in paras[0].findall(f"./{{{w_ns}}}r"):
            fn = r.find(f"./{{{w_ns}}}footnoteReference")
            if fn is not None:
                tokens_p0.append(f"[FN:{fn.get(f'{{{w_ns}}}id')}]")
            t_txt = "".join(t.text or "" for t in r.findall(f"./{{{w_ns}}}t"))
            if t_txt:
                tokens_p0.append(t_txt)
        joined_p0 = "".join(tokens_p0)
        assert "JM7...[FN:1]" in joined_p0
        assert "JM7..[FN:1]" not in joined_p0

        joined_p1 = "".join(
            t.text or "" for t in paras[1].findall(f".//{{{w_ns}}}t")
        )
        assert "canxi formate[1]." in joined_p1
        assert "rộng rãi[1]" not in joined_p1

        joined_p2 = "".join(
            t.text or "" for t in paras[2].findall(f".//{{{w_ns}}}t")
        )
        assert "Ông Smith[1] cho biết đã tăng, còn ông Sato[注2] cho biết đã giảm." in joined_p2

        # PPTX inline [1] superscript citation run translates cleanly instead of leaving slide text untranslated
        prs = Presentation()
        slide = prs.slides.add_slide(prs.slide_layouts[6])
        tb = slide.shapes.add_textbox(100, 100, 400, 100)
        tf_p = tb.text_frame.paragraphs[0]
        r_ppt1 = tf_p.add_run()
        r_ppt1.text = "最新モデルの評価結果"
        r_ppt2 = tf_p.add_run()
        r_ppt2.text = "[1]"
        src_pptx = tmp_path / "cite.pptx"
        out_pptx = tmp_path / "cite_vi.pptx"
        prs.save(str(src_pptx))

        ppt_segs = extract_pptx(str(src_pptx))
        assert len(ppt_segs) == 1
        assert "<tag1>[1]</tag1>" in ppt_segs[0]["text"]
        ppt_segs[0]["translated_text"] = "Kết quả đánh giá mô hình mới nhất<tag1>[1]</tag1>"
        reconstruct_pptx(str(src_pptx), ppt_segs, str(out_pptx), target_lang="vi")
        prs_out = Presentation(str(out_pptx))
        slide_text = "".join(
            sh.text_frame.text for sh in prs_out.slides[0].shapes if sh.has_text_frame
        )
        assert slide_text == "Kết quả đánh giá mô hình mới nhất[1]"


class TestP2VisualPromptsPackagingAndCli:
    """P2: Visual CJK/RTL/blank-input, vision names/glossary, prompts, packaging, CLI."""

    def test_regenerate_cjk_font_preservation_arabic_rtl_and_blank_input_rule(self):
        ja_prompt = regenerate.build_prompt(800, 600, "en", "ja", [])
        assert "Noto Sans CJK JP" in ja_prompt
        assert 'NEVER invent, guess, or add `placeholder="..."` text' in ja_prompt

        ar_prompt = regenerate.build_prompt(800, 600, "en", "ar", [])
        assert 'dir="rtl"' in ar_prompt

        html_tw, _ = regenerate._postprocess_page_html(
            "<html><body><p>《繁體中文》</p></body></html>", [], target_lang="zh-TW"
        )
        assert "《繁體中文》" in html_tw
        floored_tw = regenerate._with_font_floor(html_tw)
        assert "Noto Sans CJK TC" in floored_tw

        html_vi, _ = regenerate._postprocess_page_html(
            '<html><head><style>.a::before{content:"《keep》"}</style></head>'
            '<body data-label="《attr》"><!-- 《comment》 -->'
            "<h2>《Người không đăng ký trợ cấp》</h2><p>「Mục A」・【Quan trọng】</p>"
            "<script>const s = '《js》';</script></body></html>",
            [],
            target_lang="vi",
        )
        assert "“Người không đăng ký trợ cấp”" in html_vi
        assert "“Mục A”•[Quan trọng]" in html_vi
        assert "《Người" not in html_vi
        assert 'data-label="《attr》"' in html_vi
        assert 'content:"《keep》"' in html_vi
        assert "const s = '《js》';" in html_vi

        html_ar, _ = regenerate._postprocess_page_html(
            "<html><body><p>مرحبا</p></body></html>", [], target_lang="ar"
        )
        assert 'dir="rtl"' in html_ar
        floored_ar = regenerate._with_font_floor(html_ar)
        assert "direction:rtl" in floored_ar.replace(" ", "")

    @pytest.mark.asyncio
    async def test_vision_uses_full_language_names_and_forwards_glossary_to_stutter_collapse(
        self,
    ):
        client = AsyncMock()
        client.generate = AsyncMock(return_value='{"items":[{"id":0,"target":"Xin chào"}]}')
        u = vision.Unit(id=0, text="こんにちは", bbox=[0, 0, 50, 20], size=12.0)
        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGB", (60, 30), "white").save(buf, "PNG")
        await vision.read_units(client, "gemma4:e4b", [u], buf.getvalue(), "ja", "zh-TW")
        sys_sent = client.generate.call_args.kwargs["system"]
        assert "Chinese (Traditional)" in sys_sent
        assert "Japanese" in sys_sent

        u_gloss = vision.Unit(id=0, text="テナント", bbox=[0, 0, 50, 20], size=12.0)
        vision.apply_translations(
            [u_gloss],
            {0: "Tenant (Tenant)"},
            glossary=[{"source": "テナント", "target": "Tenant (Tenant)", "origin": "user"}],
        )
        assert u_gloss.translated == "Tenant (Tenant)"

    def test_prompt_router_it_alias_no_english_tautologies_and_backtick_restoration(
        self,
    ):
        router = PromptRouter()
        it_loaded = router._load_prompt("skills", "domains", "it")
        it_soft_loaded = router._load_prompt("skills", "domains", "it_software")
        assert it_loaded == it_soft_loaded and len(it_loaded) > 500
        assert "EVT-*" in it_loaded

        # Check target_lang="en" and source_lang="en" produce zero tautologies
        for dom in ("general", "it_software", "legal", "finance"):
            p_to_en = router.build_prompt("ja", "en", dom, "docx", mixed_languages=["en"])
            assert "is not English" not in p_to_en
            assert "is English" not in p_to_en
            p_from_en = router.build_visual_prompt("en", "vi", dom, mixed_languages=["en"])
            assert "pairs English with an English term" not in p_from_en

        # Legal & Finance inviolable sections contain no Japanese source literals
        legal_txt = (PROMPTS_DIR / "skills/domains/legal.md").read_text(encoding="utf-8")
        finance_txt = (PROMPTS_DIR / "skills/domains/finance.md").read_text(encoding="utf-8")
        assert "第5条第2項" not in legal_txt
        for jp_tok in ("令和7年度", "千円", "百万円", "億円"):
            assert jp_tok not in finance_txt

        # Vietnamese skill maps 高年齢雇用継続給付金 cleanly without 'thuê mướn'
        vi_txt = (PROMPTS_DIR / "skills/languages/target/vi.md").read_text(encoding="utf-8")
        assert "Trợ cấp tiếp tục việc làm đối với người cao tuổi" in vi_txt

        # Inline backtick restoration in Markdown
        restored = _restore_inline_backtick_tokens(
            "詳細: `docs/50_announcement_spec.md`",
            "Chi tiết: docs/50_announcement_spec.md",
            "md",
        )
        assert restored == "Chi tiết: `docs/50_announcement_spec.md`"

    def test_pyproject_includes_omni_integration_and_harness2_allows_zh_tw(self):
        pyproject_data = tomllib.loads(
            (CLI_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        )
        includes = pyproject_data["tool"]["setuptools"]["packages"]["find"]["include"]
        assert "omni_integration*" in includes

        assert is_allowed(INFITRANS_SURFACE, "skills/languages/target/zh-TW.md") is True
        assert is_allowed(INFITRANS_SURFACE, "skills/languages/source/zh-TW.md") is True
        substrate = OmniSubstrate(base_dir=PROMPTS_DIR, surface_spec=INFITRANS_SURFACE)
        tree = substrate.read_base_tree()
        assert "skills/languages/target/zh-TW.md" in tree
        assert "skills/languages/source/ja.md" in tree
        assert "skills/dtp_designer_vision.md" in tree
        assert "rules/formats/epub.md" in tree
        assert len(tree) == 41

    def test_cli_optimize_prompts_cleans_up_default_temp_dir(self):
        tmp_root = Path(tempfile.gettempdir())
        before = {p.name for p in tmp_root.glob("harness2_probe_*")}
        runner = CliRunner()
        res = runner.invoke(cli, ["optimize-prompts", "--domain", "general", "--json"])
        assert res.exit_code == 0
        payload = json.loads(res.output)
        assert payload["status"] == "completed"
        assert payload["work_dir"] is None
        after = {p.name for p in tmp_root.glob("harness2_probe_*")}
        assert after - before == set()

    @pytest.mark.asyncio
    async def test_cli_run_translate_reresolves_multilingual_glossary_when_source_auto(
        self, tmp_path, monkeypatch
    ):
        from infitrans import cli as cli_mod
        from infitrans.cache import get_cache
        from infitrans.config import settings

        monkeypatch.setattr(settings, "SOURCE_LANG", settings.SOURCE_LANG)
        monkeypatch.setattr(settings, "TARGET_LANG", settings.TARGET_LANG)
        isolated_cache = get_cache(str(tmp_path / "cli_isolated.db"))
        monkeypatch.setattr(
            "infitrans.engine.translator.get_cache", lambda _p=None: isolated_cache
        )

        # Multilingual glossary CSV: en, ja, ko, vi — when source is auto on a Korean doc,
        # upfront load with 'auto' picks 'ja', while glossary_resolver('ko', 'vi', ...) picks 'ko'!
        gloss_csv = tmp_path / "multi.csv"
        gloss_csv.write_text(
            "en,ja,ko,vi\nTenant,テナント,테넌트,Tổ chức thuê bao\n",
            encoding="utf-8",
        )
        ko_md = tmp_path / "korean.md"
        ko_md.write_text("# 테넌트 관리 시스템 설계서\n테넌트 설정을 확인합니다.\n", encoding="utf-8")
        out_md = tmp_path / "korean_vi.md"

        fake_client = MagicMock()
        fake_client.generate = AsyncMock(
            return_value="# Đặc tả hệ thống quản lý Tổ chức thuê bao|||Kiểm tra cấu hình Tổ chức thuê bao."
        )
        monkeypatch.setattr("infitrans.llm.factory.create_llm_client", lambda: fake_client)
        monkeypatch.setattr(
            "infitrans.ollama.model_manager.ModelManager.ensure_model",
            AsyncMock(),
        )

        initial_entries = cli_mod._load_glossary(
            str(gloss_csv), source_lang="auto", target_lang="vi"
        )
        assert initial_entries[0]["source"] == "テナント"  # upfront before detection

        res = await cli_mod._run_translate(
            file_path=str(ko_md),
            file_type="md",
            output_path=str(out_md),
            source_lang="auto",
            target_lang="vi",
            domain="it_software",
            glossary=initial_entries,
            export_xliff=False,
            xliff_version="1.2",
            no_translate=False,
            import_xliff=None,
            json_output=True,
            glossary_path=str(gloss_csv),
        )
        assert res["status"] == "completed"
        sys_prompt = fake_client.generate.call_args.kwargs["system"]
        assert "`테넌트` -> `Tổ chức thuê bao`" in sys_prompt
