"""Phase P4 comprehensive tests: Human-grade localization skills, PromptRouter v2,
multi-format User Glossary, Auto-Glossary consistency, and CLI <-> Backend parity.
"""

from __future__ import annotations

import io
import json
import os
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import click
import pytest

from infitrans.cli import _load_glossary
from infitrans.domains import get_domain
from infitrans.engine.glossary import (
    GlossaryFormatError,
    collapse_bilingual_stutter,
    extract_recurring_term_candidates,
    filter_glossary_for_texts,
    find_missing_user_glossary_terms,
    load_glossary_file,
    merge_user_and_auto_glossary,
    normalize_glossary_entries,
    parse_glossary_bytes,
    scope_visual_glossary,
)
from infitrans.engine.orchestrator import Orchestrator
from infitrans.engine.prompt_router import PromptRouter
from infitrans.engine.translator import Translator
from infitrans.languages import SUPPORTED_LANGUAGES, get_language
from omni_integration.harness2_substrate import (
    INFITRANS_SURFACE,
    OmniSubstrate,
    apply_patch_tree,
    assert_tree_has_no_grader_verdicts,
)

PROMPTS_DIR = Path(__file__).resolve().parents[1] / "infitrans" / "prompts"
BACKEND_ROOT = Path(__file__).resolve().parents[2] / "file_translated_app" / "backend" / "app"


def _build_minimal_xlsx(
    rows: list[list[str]],
    use_inline_str: bool = False,
    with_furigana: bool = False,
) -> bytes:
    """Create a valid minimal OOXML `.xlsx` archive in memory for testing."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            "</Types>",
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="用語集" sheetId="1" r:id="rId1"/></sheets>'
            "</workbook>",
        )

        shared: list[str] = []
        row_xml_parts: list[str] = []
        for r_idx, row in enumerate(rows, start=1):
            c_parts: list[str] = []
            for c_idx, val in enumerate(row):
                col_letter = chr(ord("A") + c_idx)
                ref = f"{col_letter}{r_idx}"
                if use_inline_str:
                    c_parts.append(
                        f'<c r="{ref}" t="inlineStr"><is><t>{val}</t></is></c>'
                    )
                else:
                    s_idx = len(shared)
                    shared.append(val)
                    c_parts.append(f'<c r="{ref}" t="s"><v>{s_idx}</v></c>')
            row_xml_parts.append(f'<row r="{r_idx}">{"".join(c_parts)}</row>')

        if not use_inline_str:
            si_xml = []
            for s in shared:
                if with_furigana and s == "上長自動解決":
                    si_xml.append(
                        "<si><t>上長自動解決</t><rPh sb=\"0\" eb=\"2\"><t>ジョウチョウ</t></rPh></si>"
                    )
                else:
                    si_xml.append(f"<si><t>{s}</t></si>")
            zf.writestr(
                "xl/sharedStrings.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                + "".join(si_xml)
                + "</sst>",
            )

        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<sheetData>{"".join(row_xml_parts)}</sheetData>'
            "</worksheet>",
        )
    return buf.getvalue()


class TestSkillMatrixCompletenessAndHygiene:
    """Verify all 37 skill files + 2 format rules meet Phase P4 quality & size invariants."""

    def test_all_37_skills_and_2_format_rules_exist_and_clean(self):
        expected_langs = set(SUPPORTED_LANGUAGES.keys())
        assert len(expected_langs) == 15
        assert "zh-TW" in expected_langs

        for code in expected_langs:
            src_file = PROMPTS_DIR / "skills" / "languages" / "source" / f"{code}.md"
            tgt_file = PROMPTS_DIR / "skills" / "languages" / "target" / f"{code}.md"
            assert src_file.is_file(), f"Missing source skill: {src_file}"
            assert tgt_file.is_file(), f"Missing target skill: {tgt_file}"

            for fpath in (src_file, tgt_file):
                raw = fpath.read_bytes()
                assert 1000 <= len(raw) <= 6144, f"Out-of-budget skill size {len(raw)}B: {fpath}"
                txt = raw.decode("utf-8")
                assert "auto-generated" not in txt.lower(), f"Stub marker left in {fpath}"
                assert "- - " not in txt, f"Bullet typo in {fpath}"
                assert "{TARGET_LANG}" not in txt.replace("{{TARGET_LANG}}", ""), f"Single-brace var in {fpath}"
                assert "{SOURCE_LANG}" not in txt.replace("{{SOURCE_LANG}}", ""), f"Single-brace var in {fpath}"

            tgt_txt = tgt_file.read_text(encoding="utf-8")
            assert "## 1. Natural Syntax & Voice" in tgt_txt
            assert "## 2. Banned AI-isms" in tgt_txt
            assert "## 3. Register Split" in tgt_txt
            assert "## 4. Contrastive Calibration" in tgt_txt
            assert tgt_txt.count("❌") >= 4, f"Expected >=4 contrastive pairs in {tgt_file}"
            assert tgt_txt.count("✅") >= 4, f"Expected >=4 contrastive pairs in {tgt_file}"

        expected_domains = (
            "general",
            "it_software",
            "it",
            "legal",
            "finance",
            "medical",
            "marketing",
        )
        for dom in expected_domains:
            dfile = PROMPTS_DIR / "skills" / "domains" / f"{dom}.md"
            assert dfile.is_file(), f"Missing domain skill: {dfile}"
            raw = dfile.read_bytes()
            assert 1200 <= len(raw) <= 6144
            txt = raw.decode("utf-8")
            assert "auto-generated" not in txt.lower()
            assert "- - " not in txt

        # `it.md` and `it_software.md` must stay byte-identical
        assert (PROMPTS_DIR / "skills/domains/it.md").read_bytes() == (
            PROMPTS_DIR / "skills/domains/it_software.md"
        ).read_bytes()

    def test_harness2_surface_caps_and_zero_grader_verdicts(self):
        substrate = OmniSubstrate(base_dir=PROMPTS_DIR, surface_spec=INFITRANS_SURFACE)
        preflight = substrate.preflight()
        assert preflight["ok"] is True
        tree = substrate.read_base_tree()
        assert_tree_has_no_grader_verdicts(tree)

        for rel in ("rules/formats/ooxml.md", "rules/formats/plaintext.md"):
            size = len((PROMPTS_DIR / rel).read_bytes())
            assert size < 4096, f"{rel} should stay compact (<4KB), got {size}B"

        for rel in INFITRANS_SURFACE.always_on:
            size = len((PROMPTS_DIR / rel).read_bytes())
            assert size < INFITRANS_SURFACE.always_on_max, (
                f"{rel} must stay strictly under {INFITRANS_SURFACE.always_on_max}B, got {size}B"
            )
            merged = apply_patch_tree(tree, {rel: tree[rel]}, INFITRANS_SURFACE)
            assert merged[rel] == tree[rel]

    def test_all_language_and_domain_combinations_render_without_leaked_placeholders(self):
        router = PromptRouter()
        langs = list(SUPPORTED_LANGUAGES.keys())
        domains = ["general", "it", "it_software", "legal", "finance", "medical", "marketing"]

        for sl in langs:
            for tl in ("vi", "en", "zh-TW", "ja", "ar"):
                if sl == tl:
                    continue
                p_text = router.build_prompt(sl, tl, "it", "docx", mixed_languages=["en"])
                p_vis = router.build_visual_prompt(sl, tl, "it")
                for rendered in (p_text, p_vis):
                    assert "{{" not in rendered and "}}" not in rendered
                    assert "{TARGET_LANG}" not in rendered
                    assert "{SOURCE_LANG}" not in rendered
                    assert "auto-generated" not in rendered.lower()
                    assert "Untrusted Source Data Guard" in rendered

        for dom in domains:
            p_dom = router.build_prompt("ja", "vi", dom, "md")
            assert "{{" not in p_dom and "}}" not in p_dom


class TestArchitecturalBugRegressions:
    """Explicit regression tests for BUG-P4-01 through BUG-P4-05."""

    def test_bug_p4_01_case_sensitive_zh_tw_lookup_both_directions(self, monkeypatch):
        """Simulate Linux ext4 case-sensitive filesystem for zh-TW.md."""
        real_isfile = os.path.isfile

        def _strict_case_isfile(path: str) -> bool:
            if not real_isfile(path):
                return False
            parent = os.path.dirname(path)
            base = os.path.basename(path)
            return base in os.listdir(parent)

        monkeypatch.setattr(os.path, "isfile", _strict_case_isfile)

        assert get_language("zh-TW").code == "zh-TW"
        assert get_language("zh-tw").code == "zh-TW"
        assert get_domain("it_software").preserve_english_terms is True

        router = PromptRouter()
        # Both canonical "zh-TW" and lowercase "zh-tw" must load zh-TW.md on case-sensitive FS
        p_target = router.build_prompt("ja", "zh-tw", "it", "md")
        assert "「系統」" in p_target
        assert "軟體" in p_target

        p_source = router.build_prompt("zh-TW", "vi", "legal", "docx")
        assert "民國紀年" in p_source
        assert "Tự động xác định cấp trên" in p_source

    def test_bug_p4_02_single_brace_variable_guard_in_custom_prompt_dir(self, tmp_path):
        src_dir = tmp_path / "skills" / "languages" / "source"
        src_dir.mkdir(parents=True)
        (src_dir / "EN.MD").write_text(
            "# Custom Source\nTranslate from {SOURCE_LANG} into {TARGET_LANG} cleanly.",
            encoding="utf-8",
        )
        router = PromptRouter(prompts_dir=str(tmp_path))
        rendered = router.build_prompt("en", "vi", "general", "txt")
        assert "Translate from English into Vietnamese cleanly." in rendered
        assert "{TARGET_LANG}" not in rendered
        assert "{SOURCE_LANG}" not in rendered

    @pytest.mark.asyncio
    async def test_bug_p4_03_visual_prompt_excludes_batch_delimiters_and_injects_glossary(
        self, tmp_path, monkeypatch
    ):
        router = PromptRouter()
        vis_prompt = router.build_visual_prompt(
            source_lang="ja",
            target_lang="vi",
            domain="it",
            glossary=[
                {
                    "source_text": "上長自動解決",
                    "target_text": "Tự động tìm quản lý trực tiếp",
                    "context": "SSO workflow",
                }
            ],
        )
        assert "|||" not in vis_prompt
        assert "# Plaintext Translation Rules" not in vis_prompt
        assert "Do NOT add `#`" not in vis_prompt
        assert "Tự động tìm quản lý trực tiếp" in vis_prompt
        assert "USER GLOSSARY (MANDATORY OVERRIDE)" in vis_prompt

        # Verify Orchestrator._translate_visual wires build_visual_prompt + glossary_resolver
        captured_rules: list[str] = []

        from infitrans.engine import regenerate, vision

        monkeypatch.setattr(vision, "resolve_font", lambda: "/tmp/fake.ttf")
        monkeypatch.setattr(
            regenerate,
            "resolve_browser",
            MagicMock(side_effect=regenerate.RegenerateUnavailableError("no browser")),
        )

        async def _fake_translate_doc(**kwargs):
            captured_rules.append(kwargs["extra_rules"])
            out = kwargs["out_path"]
            Path(out).write_bytes(b"png-bytes")
            return out, [{"text": "テナント", "translated_text": "Đơn vị thuê bao"}], []

        monkeypatch.setattr(vision, "translate_document", _fake_translate_doc)

        client = AsyncMock()
        mm = MagicMock()
        mm.ensure_model = AsyncMock()
        translator = Translator(client, "gemma4:e4b", cache_db_path=str(tmp_path / "c.db"))
        orch = Orchestrator(mm, translator, "gemma4:e4b")

        src_img = tmp_path / "diag.png"
        src_img.write_bytes(b"\x89PNG\r\n\x1a\n")
        out_img = tmp_path / "diag_vi.png"

        resolver_calls: list[tuple[str, str, str]] = []

        async def _resolver(sl: str, tl: str, dom: str):
            resolver_calls.append((sl, tl, dom))
            return [{"source": "テナント", "target": "Đơn vị thuê bao"}]

        res = await orch.translate_file(
            file_path=str(src_img),
            file_type="png",
            job_id="vis-1",
            output_path=str(out_img),
            domain_code="auto",
            source_lang="auto",
            target_lang="vi",
            glossary_resolver=_resolver,
        )
        assert res["status"] == "completed"
        assert len(resolver_calls) == 1
        assert len(captured_rules) == 1
        assert "|||" not in captured_rules[0]
        assert "Đơn vị thuê bao" in captured_rules[0]

    def test_bug_p4_04_dual_schema_and_multiformat_glossary_loaders(self, tmp_path):
        assert normalize_glossary_entries(None) == []
        assert normalize_glossary_entries([None, {"source": "", "target": "x"}]) == []
        slash_opt = normalize_glossary_entries(
            [{"source": "テナント", "target": "Tenant / Tổ chức thuê bao"}]
        )
        assert (
            find_missing_user_glossary_terms("テナント設定", "Cấu hình Tenant", slash_opt)
            == []
        )

        # 1. Dual schema + 3-tier precedence (`user` always beats `auto` regardless of order)
        merged = merge_user_and_auto_glossary(
            user_glossary=[
                {
                    "source_text": "テナント",
                    "target_text": "Đơn vị khách hàng",
                    "context": "Customer terminology",
                }
            ],
            auto_glossary=[
                {"source": "テナント", "target": "Tenant"},
                {"source": "定期チケット", "target": "Phiếu yêu cầu định kỳ"},
            ],
        )
        by_src = {m["source"]: m for m in merged}
        assert by_src["テナント"]["target"] == "Đơn vị khách hàng"
        assert by_src["テナント"]["origin"] == "user"
        assert by_src["定期チケット"]["target"] == "Phiếu yêu cầu định kỳ"
        assert by_src["定期チケット"]["origin"] == "auto"

        # 2. Shift-JIS CSV with Japanese headers (`原文,訳語,備考`)
        sjis_csv = tmp_path / "jp_terms.csv"
        sjis_csv.write_bytes(
            "原文,訳語,備考\n上長自動解決,Automatic manager resolution,承認ルート\n".encode("cp932")
        )
        loaded_sjis = _load_glossary(str(sjis_csv))
        assert len(loaded_sjis) == 1
        assert loaded_sjis[0]["source"] == "上長自動解決"
        assert loaded_sjis[0]["target"] == "Automatic manager resolution"
        assert loaded_sjis[0]["context"] == "承認ルート"

        # 3. TSV with Vietnamese headers
        tsv_file = tmp_path / "terms.tsv"
        tsv_file.write_text(
            "Tiếng Nhật\tTiếng Việt\tGhi chú\n定期チケット\tPhiếu định kỳ\tITSM\n",
            encoding="utf-8-sig",
        )
        loaded_tsv = load_glossary_file(str(tsv_file))
        assert loaded_tsv[0]["source"] == "定期チケット"
        assert loaded_tsv[0]["target"] == "Phiếu định kỳ"

        # 4. Native OOXML `.xlsx` with title banner row + furigana `<rPh>` stripping
        xlsx_bytes = _build_minimal_xlsx(
            [
                ["プロジェクト用語集 (2026)"],
                ["No.", "日本語", "ベトナム語", "備考"],
                ["1", "上長自動解決", "Tự động xác định cấp trên", "承認ルート"],
                ["2", "マスタ", "Dữ liệu nguồn", "DB"],
            ],
            use_inline_str=False,
            with_furigana=True,
        )
        xlsx_file = tmp_path / "customer_glossary.xlsx"
        xlsx_file.write_bytes(xlsx_bytes)
        loaded_xlsx = _load_glossary(str(xlsx_file))
        assert [e["source"] for e in loaded_xlsx] == ["上長自動解決", "マスタ"]
        assert loaded_xlsx[0]["target"] == "Tự động xác định cấp trên"

        # 5. InlineStr `.xlsx` + JSON flat dict + invalid file error handling
        inline_xlsx = parse_glossary_bytes(
            _build_minimal_xlsx([["原文", "訳語"], ["半角", "Ký tự 1 byte"]], use_inline_str=True),
            "inline.xlsx",
        )
        assert inline_xlsx[0]["target"] == "Ký tự 1 byte"

        flat_json = parse_glossary_bytes(
            json.dumps({"ナレッジ": "Tri thức"}).encode("utf-8"),
            "flat.json",
        )
        assert flat_json[0]["source"] == "ナレッジ"
        assert flat_json[0]["target"] == "Tri thức"

        bad_json = tmp_path / "bad.json"
        bad_json.write_text('[{"only_source": "x"}]', encoding="utf-8")
        with pytest.raises(click.BadParameter):
            _load_glossary(str(bad_json))
        with pytest.raises(GlossaryFormatError):
            parse_glossary_bytes(b"", "empty.csv")

    @pytest.mark.asyncio
    async def test_batch_scoping_and_ralph_user_glossary_compliance_gate(self, tmp_path):
        # 1,000-entry glossary: only terms in the batch are injected, longest-first
        huge_glossary = [
            {"source": f"未出現用語{i:04d}", "target": f"Unused {i:04d}"}
            for i in range(1000)
        ] + [
            {"source": "チケット", "target": "Yêu cầu"},
            {"source": "定期チケット", "target": "Phiếu định kỳ"},
            {"source": "API", "target": "Giao diện API"},
        ]

        scoped = filter_glossary_for_texts(
            huge_glossary,
            ["定期チケットをCAPITAL環境で作成する"],
        )
        # "定期チケット" and "チケット" match; "API" must NOT match inside "CAPITAL"!
        assert [e["source"] for e in scoped] == ["定期チケット", "チケット"]

        # Span masking: "定期チケット" masks "チケット", so "Phiếu định kỳ" satisfies compliance!
        missing_masked = find_missing_user_glossary_terms(
            "定期チケットを作成する",
            "Tạo Phiếu định kỳ",
            scoped,
        )
        assert missing_masked == []

        # When LLM ignores mandatory user glossary in batch mode, RALPH 1-by-1 retry fixes it
        client = AsyncMock()
        client.generate = AsyncMock(
            side_effect=[
                # Batch pass: ignores mandatory user glossary ("Khách thuê" instead of "Đơn vị khách hàng")
                "Tạo vé tháng cho Khách thuê|||Lưu cấu hình",
                # RALPH 1-by-1 retry for segment 0 after compliance gate fires
                "Tạo Phiếu định kỳ cho Đơn vị khách hàng",
            ]
        )
        translator = Translator(client, "gemma4:e4b", cache_db_path=str(tmp_path / "g.db"))
        segs = [
            {"text": "テナントの定期チケットを作成する", "type": "paragraph"},
            {"text": "設定を保存", "type": "table_cell"},
        ]
        user_glossary = [
            {"source": "テナント", "target": "Đơn vị khách hàng"},
            {"source": "定期チケット", "target": "Phiếu định kỳ"},
        ]
        out = await translator.translate_batch(
            segs,
            file_type="md",
            glossary=user_glossary,
            domain_code="it_software",
            source_lang="ja",
            target_lang="vi",
        )
        assert out[0]["translated_text"] == "Tạo Phiếu định kỳ cho Đơn vị khách hàng"
        assert out[1]["translated_text"] == "Lưu cấu hình"
        assert client.generate.call_count == 2
        retry_system = client.generate.call_args_list[1].kwargs["system"]
        assert "Mandatory user glossary term" in retry_system
        assert "Đơn vị khách hàng" in retry_system

    @pytest.mark.asyncio
    async def test_bug_p4_05_multi_batch_auto_glossary_consistency_and_fallback(
        self, tmp_path
    ):
        # Single-batch translate_all MUST NOT invoke extract_document_context (1 LLM call total)
        client_single = AsyncMock()
        client_single.generate = AsyncMock(return_value="Xin chào")
        t_single = Translator(
            client_single, "gemma4:e4b", cache_db_path=str(tmp_path / "s1.db")
        )
        b1 = [[{"text": "こんにちは", "type": "paragraph"}]]
        await t_single.translate_all(b1, "md", source_lang="ja", target_lang="vi")
        assert client_single.generate.call_count == 1

        # Multi-batch translate_all (>= 2 batches) runs 1 pre-batch context pass + 2 batch calls,
        # locking recurring terms while never overriding user_glossary!
        recurring_candidates = extract_recurring_term_candidates(
            [
                {"text": "# 定期チケット管理とテナント設定", "type": "header"},
                {"text": "定期チケットを自動生成し、ナレッジを参照する。", "type": "paragraph"},
                {"text": "テナントごとに定期チケットとナレッジを分離する。", "type": "paragraph"},
            ]
        )
        assert "定期チケット" in recurring_candidates
        assert "ナレッジ" in recurring_candidates

        client_multi = AsyncMock()
        client_multi.generate = AsyncMock(
            side_effect=[
                # 1. Pre-batch extract_document_context JSON response (tries to override テナント too!)
                json.dumps(
                    {
                        "document_brief": "Đặc tả hệ thống quản lý Helpdesk đa Tenant.",
                        "glossary": [
                            {"source": "テナント", "target": "Tổ chức"},
                            {"source": "定期チケット", "target": "Ticket định kỳ"},
                            {"source": "ナレッジ", "target": "Bài viết tri thức"},
                        ],
                    },
                    ensure_ascii=False,
                ),
                # 2. Batch 1 response
                "Quản lý Ticket định kỳ và Bài viết tri thức cho Đơn vị thuê bao",
                # 3. Batch 2 response
                "Phân tách Ticket định kỳ và Bài viết tri thức theo Đơn vị thuê bao",
            ]
        )
        t_multi = Translator(
            client_multi,
            "gemma4:e4b",
            max_concurrent=1,
            cache_db_path=str(tmp_path / "m.db"),
        )
        batches = [
            [{"text": "テナントの定期チケットとナレッジを管理する。", "type": "paragraph"}],
            [{"text": "テナントごとに定期チケットとナレッジを分離する。", "type": "paragraph"}],
        ]
        user_seed = [{"source": "テナント", "target": "Đơn vị thuê bao"}]
        await t_multi.translate_all(
            batches,
            "md",
            glossary=user_seed,
            domain_code="it_software",
            source_lang="ja",
            target_lang="vi",
        )
        assert client_multi.generate.call_count == 3
        batch1_sys = client_multi.generate.call_args_list[1].kwargs["system"]
        # User glossary MUST win over auto-glossary for テナント, while auto-glossary locks 定期チケット
        assert "`テナント` -> `Đơn vị thuê bao`" in batch1_sys
        assert "`定期チケット` -> `Ticket định kỳ`" in batch1_sys
        assert "Đặc tả hệ thống quản lý Helpdesk đa Tenant." in batch1_sys

        # Malformed LLM output in extract_document_context must degrade gracefully without failing
        client_bad = AsyncMock()
        client_bad.generate = AsyncMock(
            side_effect=["NOT VALID JSON {{{", "Bản dịch 1", "Bản dịch 2"]
        )
        t_bad = Translator(
            client_bad, "gemma4:e4b", max_concurrent=1, cache_db_path=str(tmp_path / "b.db")
        )
        b_bad = [
            [{"text": "定期チケットを作成する。", "type": "paragraph"}],
            [{"text": "定期チケットを更新する。", "type": "paragraph"}],
        ]
        count = await t_bad.translate_all(b_bad, "md", source_lang="ja", target_lang="vi")
        assert count == 2
        assert b_bad[0][0]["translated_text"] == "Bản dịch 1"
        assert b_bad[1][0]["translated_text"] == "Bản dịch 2"


class TestPhaseP4HardeningRegressions:
    """Regressions for PDF >120 glossary scoping, multilingual headers, cover-sheet XLSX,
    XML entity hardening, Unicode word boundaries, and inflected target compliance.
    """

    @pytest.mark.asyncio
    async def test_pdf_visual_pipeline_with_over_120_glossary_entries_scopes_without_crash(
        self, tmp_path, monkeypatch
    ):
        from infitrans.engine import regenerate, vision

        monkeypatch.setattr(vision, "resolve_font", lambda: "/tmp/fake.ttf")
        monkeypatch.setattr(
            regenerate,
            "resolve_browser",
            MagicMock(side_effect=regenerate.RegenerateUnavailableError("no browser")),
        )
        monkeypatch.setattr(
            "infitrans.engine.orchestrator.extract_document",
            lambda ftype, fpath: [{"text": "HROne様SSO構成と上長自動解決の設計", "type": "paragraph"}],
        )

        captured_rules: list[str] = []

        async def _fake_translate_doc(**kwargs):
            captured_rules.append(kwargs["extra_rules"])
            Path(kwargs["out_path"]).write_bytes(b"%PDF-1.4\n%%EOF")
            return (
                kwargs["out_path"],
                [{"text": "上長自動解決", "translated_text": "Tự động xác định cấp trên"}],
                [],
            )

        monkeypatch.setattr(vision, "translate_document", _fake_translate_doc)

        client = AsyncMock()
        mm = MagicMock()
        mm.ensure_model = AsyncMock()
        translator = Translator(client, "gemma4:e4b", cache_db_path=str(tmp_path / "p.db"))
        orch = Orchestrator(mm, translator, "gemma4:e4b")

        src_pdf = tmp_path / "sso.pdf"
        src_pdf.write_bytes(b"%PDF-1.4\n%%EOF")
        out_pdf = tmp_path / "sso_vi.pdf"

        big_glossary = [
            {"source": f"未出現用語{i:03d}", "target": f"Unused {i:03d}"}
            for i in range(160)
        ] + [{"source": "上長自動解決", "target": "Tự động xác định cấp trên"}]

        res = await orch.translate_file(
            file_path=str(src_pdf),
            file_type="pdf",
            job_id="pdf-big-gloss",
            output_path=str(out_pdf),
            glossary=big_glossary,
            domain_code="it",
            source_lang="ja",
            target_lang="vi",
        )
        assert res["status"] == "completed"
        assert "Tự động xác định cấp trên" in captured_rules[0]
        assert "Unused 000" not in captured_rules[0]

        # Digital PDF where 0 glossary entries match must NOT inject 120 unrelated fallback entries
        unmatched_prompt = PromptRouter().build_visual_prompt(
            source_lang="ja",
            target_lang="vi",
            domain="it",
            glossary=big_glossary[:-1],
            texts=["HROne様SSO構成"],
        )
        assert "USER GLOSSARY" not in unmatched_prompt

    def test_bidirectional_and_multilingual_headers_plus_multisheet_xlsx_and_dtd_guard(
        self, tmp_path
    ):
        # 1. Reverse VI -> JA TSV (`Tiếng Việt` -> `Tiếng Nhật`)
        vi_ja = parse_glossary_bytes(
            "Tiếng Việt\tTiếng Nhật\nĐơn vị thuê bao\tテナント\n".encode("utf-8"),
            "vi_ja.tsv",
        )
        assert vi_ja[0]["source"] == "Đơn vị thuê bao"
        assert vi_ja[0]["target"] == "テナント"

        # 2. Indexed JA -> TH CSV (`No.,ja,th`)
        ja_th = parse_glossary_bytes(
            "No.,ja,th\n1,定期チケット,ทิกเก็ตตามรอบ\n".encode("utf-8"),
            "ja_th.csv",
        )
        assert len(ja_th) == 1
        assert ja_th[0]["source"] == "定期チケット"
        assert ja_th[0]["target"] == "ทิกเก็ตตามรอบ"

        # 3. 3-column master glossary (`日本語,英語,ベトナム語`) routed via language hints (`en -> vi`)
        tri_csv = tmp_path / "master.csv"
        tri_csv.write_text(
            "日本語,英語,ベトナム語\n定期チケット,Recurring ticket,Phiếu định kỳ\n",
            encoding="utf-8",
        )
        en_vi = _load_glossary(str(tri_csv), source_lang="en", target_lang="vi")
        assert en_vi[0]["source"] == "Recurring ticket"
        assert en_vi[0]["target"] == "Phiếu định kỳ"

        # 4. Multi-sheet `.xlsx` with `表紙` cover tab on Sheet 1, `用語一覧` on Sheet 2, `改訂履歴` on Sheet 3
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(
                "xl/_rels/workbook.xml.rels",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" Type="worksheet" Target="worksheets/sheet1.xml"/>'
                '<Relationship Id="rId2" Type="worksheet" Target="worksheets/sheet2.xml"/>'
                '<Relationship Id="rId3" Type="worksheet" Target="worksheets/sheet3.xml"/>'
                "</Relationships>",
            )
            zf.writestr(
                "xl/workbook.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                '<sheets>'
                '<sheet name="表紙" sheetId="1" r:id="rId1"/>'
                '<sheet name="用語一覧" sheetId="2" r:id="rId2"/>'
                '<sheet name="改訂履歴" sheetId="3" r:id="rId3"/>'
                "</sheets></workbook>",
            )
            zf.writestr(
                "xl/worksheets/sheet1.xml",
                '<?xml version="1.0" encoding="UTF-8"?><worksheet><sheetData>'
                '<row r="1"><c r="A1" t="inlineStr"><is><t>プロジェクト用語集</t></is></c></row>'
                '<row r="2"><c r="A2" t="inlineStr"><is><t>作成日</t></is></c>'
                '<c r="B2" t="inlineStr"><is><t>2026-05-20</t></is></c></row>'
                "</sheetData></worksheet>",
            )
            zf.writestr(
                "xl/worksheets/sheet2.xml",
                '<?xml version="1.0" encoding="UTF-8"?><worksheet><sheetData>'
                '<row r="1"><c r="A1" t="inlineStr"><is><t>原文</t></is></c>'
                '<c r="B1" t="inlineStr"><is><t>訳語</t></is></c></row>'
                '<row r="2"><c r="A2" t="inlineStr"><is><t>定期チケット</t></is></c>'
                '<c r="B2" t="inlineStr"><is><t>Phiếu định kỳ</t></is></c></row>'
                "</sheetData></worksheet>",
            )
            zf.writestr(
                "xl/worksheets/sheet3.xml",
                '<?xml version="1.0" encoding="UTF-8"?><worksheet><sheetData>'
                '<row r="1"><c r="A1" t="inlineStr"><is><t>2026-05-01</t></is></c>'
                '<c r="B1" t="inlineStr"><is><t>田中</t></is></c></row>'
                "</sheetData></worksheet>",
            )
        multi_entries = parse_glossary_bytes(buf.getvalue(), "customer_cover.xlsx")
        assert len(multi_entries) == 1
        assert multi_entries[0]["source"] == "定期チケット"
        assert multi_entries[0]["target"] == "Phiếu định kỳ"

        # 5. Reject XML DTD / entity expansion in `.xlsx` with GlossaryFormatError
        xxe_buf = io.BytesIO()
        with zipfile.ZipFile(xxe_buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(
                "xl/worksheets/sheet1.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<!DOCTYPE lolz [<!ENTITY lol "boom">]>'
                "<worksheet><sheetData>"
                '<row r="1"><c r="A1" t="inlineStr"><is><t>&lol;</t></is></c>'
                '<c r="B1" t="inlineStr"><is><t>target</t></is></c></row>'
                "</sheetData></worksheet>",
            )
        with pytest.raises(GlossaryFormatError, match="DTD|ENTITY"):
            parse_glossary_bytes(xxe_buf.getvalue(), "entity_bomb.xlsx")

    def test_unicode_word_boundaries_casefolding_and_inflected_target_compliance(self):
        # Accented Latin boundaries: "an" must NOT match inside "océan"; "café" must NOT match "caféine"
        fr_gloss = [
            {"source": "an", "target": "year"},
            {"source": "café", "target": "coffee"},
            {"source": "API", "target": "API"},
        ]
        assert filter_glossary_for_texts(fr_gloss, ["L'océan Atlantique et la caféine"]) == []
        assert [
            e["source"] for e in filter_glossary_for_texts(fr_gloss, ["Un an et un café"])
        ] == ["café", "an"]
        # Unbounded scripts (Japanese Kanji + Korean Hangul particles) MUST still match adjacent to ASCII
        assert len(filter_glossary_for_texts(fr_gloss, ["API一覧"])) == 1
        assert len(filter_glossary_for_texts(fr_gloss, ["API를 호출합니다"])) == 1

        # Cyrillic case-insensitive source matching
        ru_gloss = [{"source": "Система", "target": "Hệ thống"}]
        assert len(filter_glossary_for_texts(ru_gloss, ["система работает стабильно"])) == 1

        # Inflected target languages pass natural morphological inflections without false violations
        assert (
            find_missing_user_glossary_terms(
                "ポリシーを設定する",
                "Configure multiple policies",
                [{"source": "ポリシー", "target": "policy"}],
                target_lang="en",
            )
            == []
        )
        assert (
            find_missing_user_glossary_terms(
                "申請の一覧",
                "Список заявок",
                [{"source": "申請", "target": "заявка"}],
                target_lang="ru",
            )
            == []
        )
        assert (
            find_missing_user_glossary_terms(
                "すべての申請を承認",
                "Alle Anträge genehmigen",
                [{"source": "申請", "target": "Antrag"}],
                target_lang="de",
            )
            == []
        )
        assert (
            find_missing_user_glossary_terms(
                "定期チケットを作成",
                "Créer des tickets récurrents",
                [{"source": "定期チケット", "target": "ticket récurrent"}],
                target_lang="fr",
            )
            == []
        )
        assert (
            find_missing_user_glossary_terms(
                "テナントへ通知を送信",
                "إرسال إشعار للمستأجر",
                [{"source": "テナント", "target": "المستأجر"}],
                target_lang="ar",
            )
            == []
        )
        assert (
            find_missing_user_glossary_terms(
                "申請を承認する",
                "요청을 승인합니다",
                [{"source": "承認する", "target": "승인하다"}],
                target_lang="ko",
            )
            == []
        )

        # Genuine violations in both inflecting and analytic languages are still caught
        assert (
            len(
                find_missing_user_glossary_terms(
                    "ポリシーを設定する",
                    "Configure multiple rules",
                    [{"source": "ポリシー", "target": "policy"}],
                    target_lang="en",
                )
            )
            == 1
        )
        assert (
            len(
                find_missing_user_glossary_terms(
                    "定期チケットを作成する",
                    "Tạo Vé định kỳ",
                    [{"source": "定期チケット", "target": "Phiếu định kỳ"}],
                    target_lang="vi",
                )
            )
            == 1
        )


class TestCLIBackendParity:
    """Guarantee 100% byte-for-byte parity of prompts/ and glossary.py across CLI & Backend."""

    def test_prompts_and_glossary_engine_are_byte_identical(self):
        assert BACKEND_ROOT.is_dir(), f"Expected backend app directory at {BACKEND_ROOT}"
        backend_prompts = BACKEND_ROOT / "prompts"

        cli_files = {
            p.relative_to(PROMPTS_DIR): p.read_bytes()
            for p in PROMPTS_DIR.rglob("*.md")
        }
        backend_files = {
            p.relative_to(backend_prompts): p.read_bytes()
            for p in backend_prompts.rglob("*.md")
        }
        assert set(cli_files.keys()) == set(backend_files.keys())
        for rel, cli_bytes in cli_files.items():
            assert cli_bytes == backend_files[rel], f"Drift detected in prompts/{rel}"

        cli_glossary = (
            Path(__file__).resolve().parents[1] / "infitrans" / "engine" / "glossary.py"
        ).read_bytes()
        backend_glossary = (BACKEND_ROOT / "agent" / "glossary.py").read_bytes()
        assert cli_glossary == backend_glossary


class TestRound2LocalizationHardening:
    """Round 2 regressions:
    1. Anti-stuttering (`Tenant (Tenant)`) + `フロアマップ -> Sơ đồ tầng` lock.
    2. Neighbor-independent per-segment cache keying + cached `extract_document_context`.
    3. Hybrid PDF (`has_text=True` + raster diagrams) user glossary retention & bounds.
    """

    @pytest.mark.asyncio
    async def test_bilingual_stuttering_collapse_and_prompt_anti_stutter_rules(
        self, tmp_path
    ):
        # 1. Exact stutter cases from 01_requirements_vi.md (L308, L310, L311, L313)
        assert (
            collapse_bilingual_stutter(
                "- **テナント (Tenant)**", "- **Tenant (Tenant)**"
            )
            == "- **Tenant**"
        )
        assert (
            collapse_bilingual_stutter(
                "- **サービスアイテム (Service Item)**",
                "- **Service Item (Service Item)**",
            )
            == "- **Service Item**"
        )
        assert (
            collapse_bilingual_stutter(
                "- **チケット (Ticket)**", "- **Ticket (Ticket)**"
            )
            == "- **Ticket**"
        )
        assert (
            collapse_bilingual_stutter(
                "- **エージェント (Agent)**", "- **Agent (Agent)**"
            )
            == "- **Agent**"
        )
        # Full-width parens & OOXML inline tags
        assert (
            collapse_bilingual_stutter("エージェント（Agent）", "Agent（Agent）")
            == "Agent"
        )
        assert (
            collapse_bilingual_stutter(
                "<tag1>チケット</tag1> (Ticket)", "<tag1>Ticket</tag1> (Ticket)"
            )
            == "<tag1>Ticket</tag1>"
        )
        assert (
            collapse_bilingual_stutter(
                "<tag1>チケット (Ticket)</tag1>", "<tag1>Ticket (Ticket)</tag1>"
            )
            == "<tag1>Ticket</tag1>"
        )

        # 2. Genuine bilingual pairs, compound prefixes, Markdown links, code, and source stutters preserved
        assert (
            collapse_bilingual_stutter(
                "**テナント (Tenant)**", "**Tổ chức thuê bao (Tenant)**"
            )
            == "**Tổ chức thuê bao (Tenant)**"
        )
        assert (
            collapse_bilingual_stutter(
                "マルチテナント (Tenant)", "Multi-Tenant (Tenant)"
            )
            == "Multi-Tenant (Tenant)"
        )
        assert (
            collapse_bilingual_stutter("サブテナント (Tenant)", "Subtenant (Tenant)")
            == "Subtenant (Tenant)"
        )
        assert collapse_bilingual_stutter("[API](API)", "[API](API)") == "[API](API)"
        assert collapse_bilingual_stutter("init", "init(init)") == "init(init)"
        assert (
            collapse_bilingual_stutter("Tenant (Tenant)", "Tenant (Tenant)")
            == "Tenant (Tenant)"
        )
        assert (
            collapse_bilingual_stutter(
                "テナント",
                "Tenant (Tenant)",
                glossary=[{"source": "テナント", "target": "Tenant (Tenant)"}],
            )
            == "Tenant (Tenant)"
        )

        # Nested OOXML tags, backticks, quotes, bold-in-parens, & zero-space code/formula protection
        assert (
            collapse_bilingual_stutter(
                "**<tag1>サービスアイテム</tag1> (<tag2>Service Item</tag2>)**",
                "**<tag1>Service Item</tag1> (<tag2>Service Item</tag2>)**",
            )
            == "**<tag1>Service Item</tag1><tag2></tag2>**"
        )
        assert (
            collapse_bilingual_stutter(
                "<tag1>チケット</tag1><tag2> (Ticket)</tag2>",
                "<tag1>Ticket</tag1><tag2> (Ticket)</tag2>",
            )
            == "<tag1>Ticket</tag1><tag2></tag2>"
        )
        assert collapse_bilingual_stutter("`テナント` (Tenant)", "`Tenant` (Tenant)") == "`Tenant`"
        assert collapse_bilingual_stutter('"テナント" (Tenant)', '"Tenant" (Tenant)') == '"Tenant"'
        assert collapse_bilingual_stutter("テナント (**Tenant**)", "Tenant (**Tenant**)") == "Tenant"
        assert collapse_bilingual_stutter("最大値", "MAX(MAX)") == "MAX(MAX)"
        assert collapse_bilingual_stutter("合計", "SUM(SUM)") == "SUM(SUM)"
        assert collapse_bilingual_stutter("ユーザー取得", "GetUser(GetUser)") == "GetUser(GetUser)"

        # Vision lane apply_translations also collapses stutters prior to typesetting
        from infitrans.engine.vision import Unit, apply_translations

        v_units = [Unit(id=0, text="テナント (Tenant)", bbox=[0, 0, 100, 20], size=12.0)]
        apply_translations(v_units, {0: "Tenant (Tenant)"})
        assert v_units[0].translated == "Tenant"

        # 3. Prompt rules explicitly forbid Term (Term) stuttering and lock フロアマップ -> Sơ đồ tầng
        router = PromptRouter()
        vi_prompt = router.build_prompt(
            "ja", "vi", "it_software", "md", mixed_languages=["en"]
        )
        assert "Tổ chức thuê bao (Tenant)" in vi_prompt
        assert "Hạng mục dịch vụ (Service Item)" in vi_prompt
        assert "Phiếu yêu cầu (Ticket)" in vi_prompt
        assert "Nhân viên xử lý (Agent)" in vi_prompt
        assert "Sơ đồ tầng" in vi_prompt
        assert "NEVER repeat the English loanword verbatim" in vi_prompt

        # Strided non-diagram sampling in detect_domain classifies ASCII-diagram-led IT specs accurately
        sample_md = Path(__file__).resolve().parents[1] / "samples" / "01_requirements.md"
        if sample_md.is_file():
            from infitrans.engine.extractor import extract_document

            md_segs = extract_document("md", str(sample_md))
            det_dom, det_conf = router.detect_domain(md_segs)
            assert det_dom == "it_software"
            assert det_conf > 0.5

        # 4. Translator.translate_batch post-processes accidental stutters before caching
        client = AsyncMock()
        client.generate = AsyncMock(
            return_value="**Tenant (Tenant)**|||**Service Item (Service Item)**"
        )
        translator = Translator(
            client, "gemma4:e4b", cache_db_path=str(tmp_path / "stutter.db")
        )
        await translator._init_cache()
        segs = [
            {"text": "**テナント (Tenant)**", "type": "body"},
            {"text": "**サービスアイテム (Service Item)**", "type": "body"},
        ]
        res = await translator.translate_batch(
            segs, "md", domain_code="it_software", source_lang="ja", target_lang="vi"
        )
        assert res[0]["translated_text"] == "**Tenant**"
        assert res[1]["translated_text"] == "**Service Item**"

    @pytest.mark.asyncio
    async def test_neighbor_independent_segment_cache_and_cached_document_context(
        self, tmp_path
    ):
        # Part A: Neighbor segments' glossary terms, English tokens, and prose document_brief
        # MUST NOT poison a segment's cache domain across batches.
        client = AsyncMock()
        client.generate = AsyncMock(
            side_effect=[
                "Bắt buộc|||Cấu hình Đơn vị thuê bao OAuth 2.0",
                "Quản lý Kho tri thức",
            ]
        )
        db_file = str(tmp_path / "seg_cache.db")
        translator = Translator(client, "gemma4:e4b", cache_db_path=db_file)
        await translator._init_cache()

        batch_1 = [
            {"text": "必須", "type": "table_cell"},
            {"text": "OAuth 2.0 テナント設定", "type": "table_cell"},
        ]
        await translator.translate_batch(
            batch_1,
            "xlsx",
            glossary=[{"source": "テナント", "target": "Đơn vị thuê bao"}],
            domain_code="it_software",
            document_brief="Đặc tả thiết kế phiên bản 1.",
        )
        assert batch_1[0]["translated_text"] == "Bắt buộc"
        assert client.generate.call_count == 1

        # Batch 2 has "必須" paired with a completely different Japanese neighbor,
        # different neighbor glossary, no English token, and a modified document_brief:
        batch_2 = [
            {"text": "必須", "type": "table_cell"},
            {"text": "ナレッジ管理", "type": "table_cell"},
        ]
        await translator.translate_batch(
            batch_2,
            "xlsx",
            glossary=[{"source": "ナレッジ", "target": "Kho tri thức"}],
            domain_code="it_software",
            document_brief="Đặc tả thiết kế phiên bản 2 (thay đổi một từ).",
        )
        assert batch_2[0]["translated_text"] == "Bắt buộc"
        assert batch_2[0]["cache_hit"] is True
        assert batch_2[1]["translated_text"] == "Quản lý Kho tri thức"
        # LLM prompt in Batch 2 must ONLY contain the uncached segment "ナレッジ管理"
        assert client.generate.call_count == 2
        assert client.generate.call_args_list[1].kwargs["prompt"] == "ナレッジ管理"

        # Part B: Re-running an unchanged multi-batch (>= 2 batches) document hits cache
        # for BOTH extract_document_context AND all segments -> 0 LLM calls on second run,
        # AND document-matched user glossary seeds beyond row 40 are preserved!
        large_user_glossary = [
            {"source": f"未出現用語{i:03d}", "target": f"Unused {i:03d}"}
            for i in range(55)
        ] + [{"source": "チケット", "target": "Phiếu hỗ trợ"}]

        client_multi = AsyncMock()
        client_multi.generate = AsyncMock(
            side_effect=[
                json.dumps(
                    {
                        "document_brief": "Đặc tả hệ thống quản lý sơ đồ tầng.",
                        "auto_glossary": [
                            {"source": "フロアマップ", "target": "Sơ đồ tầng"},
                            {"source": "テナント", "target": "Tenant (Tenant)"},
                        ],
                    },
                    ensure_ascii=False,
                ),
                "Hiển thị Sơ đồ tầng và Phiếu hỗ trợ cho Tenant",
                "Cập nhật Sơ đồ tầng và Phiếu hỗ trợ cho Tenant",
            ]
        )
        multi_db = str(tmp_path / "multi_cache.db")
        t_run1 = Translator(
            client_multi, "gemma4:e4b", max_concurrent=1, cache_db_path=multi_db
        )
        run1_batches = [
            [{"text": "テナントのフロアマップとチケットを表示する。", "type": "paragraph"}],
            [{"text": "テナントのフロアマップとチケットを更新する。", "type": "paragraph"}],
        ]
        await t_run1.translate_all(
            run1_batches,
            "md",
            glossary=large_user_glossary,
            domain_code="it_software",
            source_lang="ja",
            target_lang="vi",
        )
        assert client_multi.generate.call_count == 3
        # Entry #55 (`チケット -> Phiếu hỗ trợ`) MUST be included in extract_document_context seed!
        ctx_sys = client_multi.generate.call_args_list[0].kwargs["system"]
        assert "`チケット` -> `Phiếu hỗ trợ`" in ctx_sys
        # Stuttered auto-glossary target `Tenant (Tenant)` was also sanitized to `Tenant`
        assert "`テナント` -> `Tenant`" in client_multi.generate.call_args_list[1].kwargs["system"]

        t_run2 = Translator(
            client_multi, "gemma4:e4b", max_concurrent=1, cache_db_path=multi_db
        )
        run2_batches = [
            [{"text": "テナントのフロアマップとチケットを表示する。", "type": "paragraph"}],
            [{"text": "テナントのフロアマップとチケットを更新する。", "type": "paragraph"}],
        ]
        await t_run2.translate_all(
            run2_batches,
            "md",
            glossary=large_user_glossary,
            domain_code="it_software",
            source_lang="ja",
            target_lang="vi",
        )
        assert client_multi.generate.call_count == 3  # ZERO extra LLM calls!
        assert run2_batches[0][0]["translated_text"] == "Hiển thị Sơ đồ tầng và Phiếu hỗ trợ cho Tenant"
        assert run2_batches[1][0]["translated_text"] == "Cập nhật Sơ đồ tầng và Phiếu hỗ trợ cho Tenant"

    def test_hybrid_pdf_retains_compact_user_glossary_and_bounds_oversized_glossary(
        self, tmp_path
    ):
        import pymupdf
        from infitrans.engine.orchestrator import _pdf_has_raster_images

        router = PromptRouter()

        # 1. Compact customer glossary (<= 40 user entries) on a hybrid PDF where digital text
        # only has a header ("Header Only") and diagram terms live in raster bitmaps:
        mixed_glossary = [
            {"source": "図中のSSO基盤", "target": "Nền tảng SSO trong sơ đồ", "origin": "user"},
            {"source": "自動抽出ノイズ", "target": "Nhiễu tự động", "origin": "auto"},
        ]
        hybrid_prompt = router.build_visual_prompt(
            source_lang="ja",
            target_lang="vi",
            domain="it_software",
            glossary=mixed_glossary,
            texts=["Header Only"],
        )
        assert "`図中のSSO基盤` -> `Nền tảng SSO trong sơ đồ`" in hybrid_prompt
        assert "自動抽出ノイズ" not in hybrid_prompt

        # 2. Hybrid PDF with raster images (`has_raster=True`) and oversized 100-entry user glossary:
        oversized_user = [
            {"source": f"図用語{i:03d}", "target": f"DiagramTerm {i:03d}", "origin": "user"}
            for i in range(100)
        ] + [{"source": "ヘッダ用語", "target": "Thuật ngữ tiêu đề", "origin": "user"}]

        scoped_raster = scope_visual_glossary(
            oversized_user,
            texts=["ヘッダ用語"],
            has_raster=True,
            max_user_supplement=40,
        )
        assert len(scoped_raster) == 40
        assert any(g["source"] == "ヘッダ用語" for g in scoped_raster)

        # Pure digital PDF (`has_raster=False`) with oversized 101-entry glossary only injects matched
        scoped_digital = scope_visual_glossary(
            oversized_user,
            texts=["ヘッダ用語"],
            has_raster=False,
            max_user_supplement=40,
        )
        assert len(scoped_digital) == 1
        assert scoped_digital[0]["source"] == "ヘッダ用語"

        # 3. Real PyMuPDF verification:
        # (a) Born-digital HROne様SSO構成.pdf has tiny <1% corner logos -> MUST NOT trigger has_raster!
        sample_pdf = Path(__file__).resolve().parents[1] / "samples" / "HROne様SSO構成.pdf"
        if sample_pdf.is_file():
            assert _pdf_has_raster_images(str(sample_pdf)) is False

        # (b) Hybrid PDF with sparse digital header + outlined vector diagram (`0` raster XObjects) -> True!
        vec_hybrid = tmp_path / "vector_hybrid.pdf"
        with pymupdf.open() as doc:
            page = doc.new_page(width=595, height=842)
            page.insert_text((40, 40), "Architecture Overview v1.0")
            shape = page.new_shape()
            shape.draw_rect(pymupdf.Rect(60, 100, 500, 600))
            shape.finish(color=(0, 0, 0))
            shape.commit()
            doc.save(str(vec_hybrid))
        assert _pdf_has_raster_images(str(vec_hybrid)) is True

        # (c) Hybrid PDF with >=8 digital spans + embedded raster diagram (>=4% page area) -> True!
        ras_hybrid = tmp_path / "raster_hybrid.pdf"
        pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 200, 200), False)
        png_bytes = pix.tobytes("png")
        with pymupdf.open() as doc:
            page = doc.new_page(width=595, height=842)
            for idx in range(10):
                page.insert_text((40, 30 + idx * 18), f"Specification paragraph line {idx + 1}")
            page.insert_image(pymupdf.Rect(80, 300, 480, 650), stream=png_bytes)
            doc.save(str(ras_hybrid))
        assert _pdf_has_raster_images(str(ras_hybrid)) is True

