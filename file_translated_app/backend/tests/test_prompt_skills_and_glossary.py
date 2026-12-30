"""Phase P4 comprehensive tests (Web Backend): Human-grade localization skills,
PromptRouter v2, multi-format `/api/glossary/upload`, WorkerPool `owner_id` & `auto`
glossary resolution, Auto-Glossary consistency, and Backend <-> CLI parity.
"""

from __future__ import annotations

import io
import json
import os
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import database
from app.agent.glossary import (
    GlossaryFormatError,
    collapse_bilingual_stutter,
    filter_glossary_for_texts,
    find_missing_user_glossary_terms,
    merge_user_and_auto_glossary,
    parse_glossary_bytes,
    scope_visual_glossary,
)
from app.agent.prompt_router import PromptRouter
from app.agent.translator import Translator
from app.auth import get_current_user
from app.domains import get_domain
from app.languages import SUPPORTED_LANGUAGES, get_language
from app.models import GlossaryTerm
from app.routes.glossary import binary_router as glossary_router
from app.worker import JobItem, WorkerPool, _resolve_job_glossary

PROMPTS_DIR = Path(__file__).resolve().parents[1] / "app" / "prompts"
CLI_ROOT = Path(__file__).resolve().parents[3] / "InfiTransCLI" / "infitrans"


def _build_minimal_xlsx(rows: list[list[str]]) -> bytes:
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
        row_xml: list[str] = []
        for r_idx, row in enumerate(rows, start=1):
            c_parts: list[str] = []
            for c_idx, val in enumerate(row):
                ref = f"{chr(ord('A') + c_idx)}{r_idx}"
                s_idx = len(shared)
                shared.append(val)
                c_parts.append(f'<c r="{ref}" t="s"><v>{s_idx}</v></c>')
            row_xml.append(f'<row r="{r_idx}">{"".join(c_parts)}</row>')

        zf.writestr(
            "xl/sharedStrings.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            + "".join(f"<si><t>{s}</t></si>" for s in shared)
            + "</sst>",
        )
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<sheetData>{"".join(row_xml)}</sheetData>'
            "</worksheet>",
        )
    return buf.getvalue()


class TestBackendSkillMatrixAndRouter:
    """Verify all 37 skill files + 2 format rules and PromptRouter v2 on Web Backend."""

    def test_all_37_skills_and_2_format_rules_complete(self):
        for code in SUPPORTED_LANGUAGES:
            src_f = PROMPTS_DIR / "skills" / "languages" / "source" / f"{code}.md"
            tgt_f = PROMPTS_DIR / "skills" / "languages" / "target" / f"{code}.md"
            assert src_f.is_file()
            assert tgt_f.is_file()
            for f in (src_f, tgt_f):
                txt = f.read_text(encoding="utf-8")
                assert "auto-generated" not in txt.lower()
                assert "- - " not in txt
                assert 1000 <= len(f.read_bytes()) <= 6144
            tgt_txt = tgt_f.read_text(encoding="utf-8")
            assert tgt_txt.count("❌") >= 4
            assert tgt_txt.count("✅") >= 4

        for dom in ("general", "it_software", "it", "legal", "finance", "medical", "marketing"):
            df = PROMPTS_DIR / "skills" / "domains" / f"{dom}.md"
            assert df.is_file()
            assert "- - " not in df.read_text(encoding="utf-8")

    def test_bug_p4_01_and_03_router_case_sensitive_and_visual_prompt(self, monkeypatch):
        real_isfile = os.path.isfile

        def _strict_case_isfile(path: str) -> bool:
            if not real_isfile(path):
                return False
            return os.path.basename(path) in os.listdir(os.path.dirname(path))

        monkeypatch.setattr(os.path, "isfile", _strict_case_isfile)

        assert get_language("zh-tw").code == "zh-TW"
        assert get_domain("it_software").preserve_english_terms is True

        router = PromptRouter()
        p_tw = router.build_prompt("zh-tw", "zh-TW", "it", "docx")
        assert "「系統」" in p_tw
        assert "{{" not in p_tw and "}}" not in p_tw

        vis = router.build_visual_prompt(
            source_lang="ja",
            target_lang="vi",
            domain="it",
            glossary=[
                {
                    "source_text": "定期チケット",
                    "target_text": "Phiếu định kỳ",
                    "context": "Helpdesk",
                }
            ],
        )
        assert "|||" not in vis
        assert "# Plaintext Translation Rules" not in vis
        assert "Phiếu định kỳ" in vis


class TestWebGlossaryUploadAndWorkerIsolation:
    """Verify BUG-P4-04 fixes across `/api/glossary/upload`, `database.py`, and `worker.py`."""

    def test_upload_glossary_endpoint_supports_xlsx_tsv_csv_json(self, monkeypatch):
        captured_calls: list[dict] = []

        async def _fake_add_glossary_terms(terms, **kwargs):
            captured_calls.append({"terms": terms, **kwargs})
            return len(terms)

        monkeypatch.setattr("app.routes.glossary.add_glossary_terms", _fake_add_glossary_terms)

        app = FastAPI()
        app.include_router(glossary_router, prefix="/api")
        app.dependency_overrides[get_current_user] = lambda: {"id": "users:alice"}
        client = TestClient(app)

        # 1. Upload `.xlsx`
        xlsx_bytes = _build_minimal_xlsx(
            [
                ["原文", "訳語", "備考"],
                ["上長自動解決", "Tự động xác định cấp trên", "承認"],
                ["テナント", "Đơn vị khách hàng", "SaaS"],
            ]
        )
        r_xlsx = client.post(
            "/api/glossary/upload",
            files={"file": ("terms.xlsx", xlsx_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
            data={"source_lang": "ja", "target_lang": "vi", "domain": "it", "replace": "true"},
        )
        assert r_xlsx.status_code == 200
        assert r_xlsx.json()["added"] == 2
        assert captured_calls[-1]["owner_id"] == "users:alice"
        assert captured_calls[-1]["terms"][0]["source_text"] == "上長自動解決"

        # 2. Upload `.tsv`
        r_tsv = client.post(
            "/api/glossary/upload",
            files={"file": ("terms.tsv", "Source\tTarget\nマスタ\tDữ liệu nguồn\n".encode("utf-8"), "text/tab-separated-values")},
        )
        assert r_tsv.status_code == 200
        assert r_tsv.json()["added"] == 1

        # 3. Upload `.json`
        r_json = client.post(
            "/api/glossary/upload",
            files={"file": ("terms.json", json.dumps([{"source": "半角", "target": "Ký tự 1 byte"}]).encode("utf-8"), "application/json")},
        )
        assert r_json.status_code == 200
        assert r_json.json()["added"] == 1

        # 4. Reject unsupported extension with HTTP 400
        r_bad = client.post(
            "/api/glossary/upload",
            files={"file": ("malware.exe", b"MZ...", "application/octet-stream")},
        )
        assert r_bad.status_code == 400

    @pytest.mark.asyncio
    async def test_database_add_glossary_terms_scopes_duplicate_check_by_owner_id(
        self, monkeypatch
    ):
        executed_queries: list[tuple[str, dict]] = []
        created_rows: list[dict] = []

        async def _fake_query(q: str, params: dict | None = None):
            executed_queries.append((q, params or {}))
            return []

        async def _fake_create(table: str, data: dict):
            created_rows.append(data)
            return [{"id": "glossary:1", **data}]

        monkeypatch.setattr(database.db, "query", _fake_query)
        monkeypatch.setattr(database.db, "create", _fake_create)

        added = await database.add_glossary_terms(
            [{"source": "テナント", "target": "Đơn vị thuê bao"}],
            replace=False,
            source_lang="ja",
            target_lang="vi",
            domain="it",
            owner_id="users:bob",
        )
        assert added == 1
        assert "owner_id = $owner_id" in executed_queries[0][0]
        assert executed_queries[0][1]["owner_id"] == "users:bob"
        assert created_rows[0]["source_text"] == "テナント"
        assert created_rows[0]["target_text"] == "Đơn vị thuê bao"

    @pytest.mark.asyncio
    async def test_worker_resolves_owner_glossary_with_domain_precedence_and_auto_mode(
        self, tmp_path, monkeypatch
    ):
        # 1. Domain-specific (`it_software` / `it`) overrides `general`, isolated by `owner_id`
        query_log: list[dict] = []

        async def _fake_fetch(**kwargs):
            query_log.append(kwargs)
            dom = kwargs.get("domain")
            if kwargs.get("owner_id") != "users:owner1":
                return []
            if dom == "it":
                return [
                    GlossaryTerm(
                        source_lang="ja",
                        target_lang="vi",
                        domain="it",
                        owner_id="users:owner1",
                        source_text="テナント",
                        target_text="Đơn vị SaaS",
                        context="IT override",
                    )
                ]
            if dom == "general":
                return [
                    GlossaryTerm(
                        source_lang="ja",
                        target_lang="vi",
                        domain="general",
                        owner_id="users:owner1",
                        source_text="テナント",
                        target_text="Khách thuê chung",
                    ),
                    GlossaryTerm(
                        source_lang="ja",
                        target_lang="vi",
                        domain="general",
                        owner_id="users:owner1",
                        source_text="部署",
                        target_text="Khối phòng ban",
                    ),
                ]
            return []

        resolved = await _resolve_job_glossary(
            _fake_fetch,
            source_lang="ja",
            target_lang="vi",
            domain="it_software",
            owner_id="users:owner1",
        )
        by_src = {r["source"]: r["target"] for r in resolved}
        # `it` entry beats `general` entry; `general` supplies non-overlapping `部署`!
        assert by_src["テナント"] == "Đơn vị SaaS"
        assert by_src["部署"] == "Khối phòng ban"

        # 2. End-to-end WorkerPool + Translator with `source_lang="auto"` & `domain="auto"`:
        #    verifies BUG-P4-04 (no KeyError: 'source'!) AND deferred auto-detection glossary!
        from app import event_bus as eb
        from app import storage as st
        from app import worker as worker_mod
        from app.config import settings
        from app.llm import factory, model_router as mr

        monkeypatch.setattr(settings, "TEMP_DIR", str(tmp_path))
        monkeypatch.setattr(worker_mod.settings, "TEMP_DIR", str(tmp_path))

        llm_client = AsyncMock()
        llm_client.close = AsyncMock()
        llm_client.list_models = AsyncMock(return_value=[{"name": "gemma4:12b"}])
        llm_client.generate = AsyncMock(return_value="Quản lý Đơn vị SaaS trong hệ thống")

        monkeypatch.setattr(factory, "create_llm_client", lambda *a, **kw: llm_client)
        monkeypatch.setattr(mr.model_router, "resolve", lambda *a, **kw: "gemma4:12b")

        def _fake_download(bucket: str, obj: str, dst: str):
            Path(dst).write_text(
                "APIサーバーのSQLデータベースおよびOAuth認証でテナントを管理します。\n",
                encoding="utf-8",
            )

        uploaded_files: list[str] = []

        def _fake_upload(bucket: str, obj: str, src: str) -> str:
            uploaded_files.append(Path(src).read_text(encoding="utf-8"))
            return f"s3://{bucket}/{obj}"

        monkeypatch.setattr(st.storage, "parse_s3_uri", lambda uri: ("inputs", "spec.md"))
        monkeypatch.setattr(st.storage, "download_file", _fake_download)
        monkeypatch.setattr(st.storage, "upload_file", _fake_upload)
        monkeypatch.setattr(database, "get_all_glossary_terms", _fake_fetch)
        monkeypatch.setattr(database, "update_job_status", AsyncMock())
        monkeypatch.setattr(database, "save_segments", AsyncMock())
        monkeypatch.setattr(eb.event_bus, "publish", AsyncMock())

        pool = WorkerPool(max_workers=1)
        job = JobItem(
            app=MagicMock(),
            job_id="job-auto-glossary",
            file_path="s3://inputs/spec.md",
            file_type="md",
            filename="spec.md",
            export_xliff=False,
            xliff_version="1.2",
            domain="auto",
            source_lang="auto",
            target_lang="vi",
            owner_id="users:owner1",
        )
        await pool._run_pipeline(job)

        assert len(uploaded_files) == 1
        assert "Đơn vị SaaS" in uploaded_files[0]
        sys_prompts = [
            c.kwargs["system"]
            for c in llm_client.generate.call_args_list
            if "system" in c.kwargs
        ]
        assert any("`テナント` -> `Đơn vị SaaS`" in sp for sp in sys_prompts)

    @pytest.mark.asyncio
    async def test_bug_p4_05_multi_batch_auto_glossary_and_compliance_gate(
        self, tmp_path, monkeypatch
    ):
        from app.config import settings

        monkeypatch.setattr(settings, "TEMP_DIR", str(tmp_path))

        merged = merge_user_and_auto_glossary(
            [{"source_text": "テナント", "target_text": "Đơn vị thuê bao"}],
            [{"source": "テナント", "target": "Tenant"}, {"source": "ナレッジ", "target": "Tri thức"}],
        )
        assert filter_glossary_for_texts(merged, ["テナントのナレッジ"])[0]["target"] == "Đơn vị thuê bao"
        assert find_missing_user_glossary_terms("テナント", "Tenant", merged) != []

        client = AsyncMock()
        client.generate = AsyncMock(
            side_effect=[
                json.dumps(
                    {
                        "document_brief": "Tài liệu thiết kế API ITSM.",
                        "glossary": [{"source": "定期チケット", "target": "Ticket định kỳ"}],
                    },
                    ensure_ascii=False,
                ),
                "Tạo Ticket định kỳ",
                "Xóa Ticket định kỳ",
            ]
        )
        translator = Translator(client, "gemma4:12b", max_concurrent=1)
        batches = [
            [{"text": "定期チケットを作成する。", "type": "paragraph"}],
            [{"text": "定期チケットを削除する。", "type": "paragraph"}],
        ]
        count = await translator.translate_all(
            batches, "md", domain_code="it_software", source_lang="ja", target_lang="vi"
        )
        assert count == 2
        assert "`定期チケット` -> `Ticket định kỳ`" in client.generate.call_args_list[1].kwargs["system"]

        with pytest.raises(GlossaryFormatError):
            parse_glossary_bytes(b"not-a-zip", "broken.xlsx")


class TestPhaseP4BackendHardeningRegressions:
    """Regressions for `/api/glossary` canonicalization + DTD hardening, Worker `auto`
    glossary fallback, PDF >120 glossary visual scoping, and inflected target compliance.
    """

    def test_upload_glossary_canonicalizes_zh_tw_and_rejects_xlsx_dtd_payload(
        self, monkeypatch
    ):
        captured: list[dict] = []

        async def _fake_add(terms, **kwargs):
            captured.append({"terms": terms, **kwargs})
            return len(terms)

        monkeypatch.setattr("app.routes.glossary.add_glossary_terms", _fake_add)

        app = FastAPI()
        app.include_router(glossary_router, prefix="/api")
        app.dependency_overrides[get_current_user] = lambda: {"id": "users:alice"}
        client = TestClient(app)

        # Lowercase `zh-tw` must canonicalize to `zh-TW` and align 3-column CSV headers
        r_ok = client.post(
            "/api/glossary/upload",
            files={
                "file": (
                    "tw.csv",
                    "日本語,英語,繁體中文\n定期チケット,Recurring ticket,定期工單\n".encode("utf-8"),
                    "text/csv",
                )
            },
            data={"source_lang": "en", "target_lang": "zh-tw", "domain": "it"},
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["target_lang"] == "zh-TW"
        assert captured[-1]["target_lang"] == "zh-TW"
        assert captured[-1]["terms"][0]["source_text"] == "Recurring ticket"
        assert captured[-1]["terms"][0]["target_text"] == "定期工單"

        # Malicious `.xlsx` with XML DTD / ENTITY expansion must return HTTP 400
        xxe_buf = io.BytesIO()
        with zipfile.ZipFile(xxe_buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(
                "xl/worksheets/sheet1.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<!DOCTYPE lolz [<!ENTITY lol "boom">]>'
                "<worksheet><sheetData>"
                '<row r="1"><c r="A1" t="inlineStr"><is><t>&lol;</t></is></c>'
                '<c r="B1" t="inlineStr"><is><t>x</t></is></c></row>'
                "</sheetData></worksheet>",
            )
        r_xxe = client.post(
            "/api/glossary/upload",
            files={"file": ("evil.xlsx", xxe_buf.getvalue(), "application/octet-stream")},
        )
        assert r_xxe.status_code == 400
        assert "DTD" in r_xxe.json()["detail"] or "ENTITY" in r_xxe.json()["detail"]

    @pytest.mark.asyncio
    async def test_worker_glossary_falls_back_to_auto_uploads_and_canonicalizes_zh_tw(self):
        async def _fake_fetch(**kwargs):
            sl = kwargs.get("source_lang")
            tl = kwargs.get("target_lang")
            dom = kwargs.get("domain")
            if tl != "zh-TW":
                return []
            if sl == "ja" and dom == "it":
                return [
                    GlossaryTerm(
                        source_lang="ja",
                        target_lang="zh-TW",
                        domain="it",
                        owner_id="users:u1",
                        source_text="テナント",
                        target_text="租戶（專屬）",
                    )
                ]
            if sl == "auto" and dom == "auto":
                return [
                    GlossaryTerm(
                        source_lang="auto",
                        target_lang="zh-TW",
                        domain="auto",
                        owner_id="users:u1",
                        source_text="テナント",
                        target_text="租戶（自動）",
                    ),
                    GlossaryTerm(
                        source_lang="auto",
                        target_lang="zh-TW",
                        domain="auto",
                        owner_id="users:u1",
                        source_text="定期チケット",
                        target_text="定期工單",
                    ),
                ]
            return []

        resolved = await _resolve_job_glossary(
            _fake_fetch,
            source_lang="ja",
            target_lang="zh-tw",
            domain="it_software",
            owner_id="users:u1",
        )
        by_src = {r["source"]: r["target"] for r in resolved}
        assert by_src["テナント"] == "租戶（專屬）"
        assert by_src["定期チケット"] == "定期工單"

    @pytest.mark.asyncio
    async def test_backend_pdf_visual_over_120_glossary_entries_and_inflected_compliance(
        self, tmp_path, monkeypatch
    ):
        from app.agent import regenerate, vision
        from app.agent.orchestrator import Orchestrator
        from app.ollama.model_manager import ModelManager

        monkeypatch.setattr(vision, "resolve_font", lambda: "/tmp/fake.ttf")
        monkeypatch.setattr(
            regenerate,
            "resolve_browser",
            MagicMock(side_effect=regenerate.RegenerateUnavailableError("no browser")),
        )
        monkeypatch.setattr(
            "app.agent.orchestrator.extract_document",
            lambda ftype, fpath: [{"text": "HROne様SSO構成と上長自動解決", "type": "paragraph"}],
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
        mm = MagicMock(spec=ModelManager)
        mm.ensure_model = AsyncMock()
        translator = Translator(client, "gemma4:12b")
        orch = Orchestrator(mm, translator, "gemma4:12b")

        src_pdf = tmp_path / "doc.pdf"
        src_pdf.write_bytes(b"%PDF-1.4\n%%EOF")
        out_pdf = tmp_path / "doc_vi.pdf"

        big_glossary = [
            {"source": f"未出現用語{i:03d}", "target": f"Unused {i:03d}"}
            for i in range(150)
        ] + [{"source": "上長自動解決", "target": "Tự động xác định cấp trên"}]

        res = await orch.translate_file(
            file_path=str(src_pdf),
            file_type="pdf",
            job_id="pdf-150",
            output_path=str(out_pdf),
            glossary=big_glossary,
            domain_code="it",
            source_lang="ja",
            target_lang="vi",
        )
        assert res["status"] == "completed"
        assert "Tự động xác định cấp trên" in captured_rules[0]
        assert "Unused 000" not in captured_rules[0]

        # Inflected target compliance in Translator.translate_batch (0 retries on plural `policies`)
        client_en = AsyncMock()
        client_en.generate = AsyncMock(return_value="Configure security policies")
        t_en = Translator(client_en, "gemma4:12b")
        segs = [{"text": "セキュリティポリシーを設定する", "type": "paragraph"}]
        await t_en.translate_batch(
            segs,
            file_type="md",
            glossary=[{"source": "ポリシー", "target": "policy"}],
            domain_code="it",
            source_lang="ja",
            target_lang="en",
        )
        assert client_en.generate.call_count == 1
        assert segs[0]["translated_text"] == "Configure security policies"


class TestBackendCLIParity:
    """Ensure 100% byte-for-byte parity with InfiTransCLI."""

    @staticmethod
    def _norm_cli(src: str) -> str:
        return (
            src.replace("from infitrans.engine.", "from app.agent.")
            .replace("from infitrans.engine import", "from app.agent import")
            .replace("import infitrans.engine.", "import app.agent.")
            .replace("from infitrans.", "from app.")
        )

    def test_prompts_and_glossary_match_cli_byte_for_byte(self):
        assert CLI_ROOT.is_dir(), f"Expected CLI package root at {CLI_ROOT}"
        cli_prompts = CLI_ROOT / "prompts"

        backend_files = {
            p.relative_to(PROMPTS_DIR): p.read_bytes()
            for p in PROMPTS_DIR.rglob("*.md")
        }
        cli_files = {
            p.relative_to(cli_prompts): p.read_bytes()
            for p in cli_prompts.rglob("*.md")
        }
        assert set(backend_files.keys()) == set(cli_files.keys())
        for rel, b_bytes in backend_files.items():
            assert b_bytes == cli_files[rel], f"Mismatch in prompts/{rel}"

        assert (
            Path(__file__).resolve().parents[1] / "app" / "agent" / "glossary.py"
        ).read_bytes() == (CLI_ROOT / "engine" / "glossary.py").read_bytes()

        backend_router_src = (
            Path(__file__).resolve().parents[1] / "app" / "agent" / "prompt_router.py"
        ).read_text(encoding="utf-8")
        cli_router_src = self._norm_cli(
            (CLI_ROOT / "engine" / "prompt_router.py").read_text(encoding="utf-8")
        )
        assert backend_router_src == cli_router_src

    def test_layout_preservation_and_vision_modules_match_cli(self):
        app_dir = Path(__file__).resolve().parents[1] / "app"
        agent_dir = app_dir / "agent"
        cli_engine_dir = CLI_ROOT / "engine"

        for subpkg in ("layout_preservation", "reconstructor"):
            be_sub = {
                p.relative_to(agent_dir / subpkg): p.read_text(encoding="utf-8")
                for p in (agent_dir / subpkg).glob("*.py")
            }
            cli_sub = {
                p.relative_to(cli_engine_dir / subpkg): self._norm_cli(
                    p.read_text(encoding="utf-8")
                )
                for p in (cli_engine_dir / subpkg).glob("*.py")
            }
            assert set(be_sub.keys()) == set(cli_sub.keys()), f"Key mismatch in {subpkg}"
            for rel, b_src in be_sub.items():
                assert b_src == cli_sub[rel], f"Mismatch in {subpkg}/{rel}"

        shared_engine_modules = (
            "classify.py",
            "confidence.py",
            "extractor.py",
            "facts.py",
            "flatassets.py",
            "font_metrics.py",
            "glossary.py",
            "layout_metric.py",
            "pairing.py",
            "prompt_router.py",
            "regenerate.py",
            "system1.py",
            "verify.py",
            "vision.py",
            "xliff.py",
        )
        for mod_name in shared_engine_modules:
            b_src = (agent_dir / mod_name).read_text(encoding="utf-8")
            c_src = self._norm_cli((cli_engine_dir / mod_name).read_text(encoding="utf-8"))
            assert b_src == c_src, f"Mismatch in agent/{mod_name}"

        for util_name in ("safe_xml.py", "file_detect.py"):
            b_util = (app_dir / "utils" / util_name).read_text(encoding="utf-8")
            c_util = self._norm_cli((CLI_ROOT / "utils" / util_name).read_text(encoding="utf-8"))
            assert b_util == c_util, f"Mismatch in utils/{util_name}"


class TestRound2BackendLocalizationHardening:
    """Round 2 backend regressions:
    1. Anti-stuttering (`Tenant (Tenant)`) + OOXML tag conservation + code/formula guard + `フロアマップ -> Sơ đồ tầng` lock.
    2. Neighbor-independent per-segment cache keying + cached `extract_document_context` + live SurrealDB `mem://` exact & fuzzy TM verification.
    3. Hybrid PDF (`has_text=True` + raster/vector diagrams) user glossary retention & bounds.
    """

    @pytest.mark.asyncio
    async def test_bilingual_stuttering_collapse_and_prompt_anti_stutter_rules(self):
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
        assert (
            collapse_bilingual_stutter(
                "<tag1>チケット</tag1> (Ticket)", "<tag1>Ticket</tag1> (Ticket)"
            )
            == "<tag1>Ticket</tag1>"
        )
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
        assert collapse_bilingual_stutter("[API](API)", "[API](API)") == "[API](API)"
        assert collapse_bilingual_stutter("最大値", "MAX(MAX)") == "MAX(MAX)"
        assert collapse_bilingual_stutter("合計", "SUM(SUM)") == "SUM(SUM)"
        assert collapse_bilingual_stutter("ユーザー取得", "GetUser(GetUser)") == "GetUser(GetUser)"
        assert (
            collapse_bilingual_stutter("Tenant (Tenant)", "Tenant (Tenant)")
            == "Tenant (Tenant)"
        )

        # Vision lane apply_translations also collapses stutters before typesetting
        from app.agent.vision import Unit, apply_translations

        v_units = [Unit(id=0, text="テナント (Tenant)", bbox=[0, 0, 100, 20], size=12.0)]
        apply_translations(v_units, {0: "Tenant (Tenant)"})
        assert v_units[0].translated == "Tenant"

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
        assert "〜を使用して" in vi_prompt

        # Strided non-diagram sampling in detect_domain classifies ASCII-diagram-led IT specs accurately
        sample_md = CLI_ROOT.parent / "samples" / "01_requirements.md"
        if sample_md.is_file():
            from app.agent.extractor import extract_document

            md_segs = extract_document("md", str(sample_md))
            det_dom, det_conf = router.detect_domain(md_segs)
            assert det_dom == "it_software"
            assert det_conf > 0.5

        client = AsyncMock()
        client.generate = AsyncMock(
            return_value="**Tenant (Tenant)**|||**Ticket (Ticket)**"
        )
        translator = Translator(client, "gemma4:12b")
        segs = [
            {"text": "**テナント (Tenant)**", "type": "body"},
            {"text": "**チケット (Ticket)**", "type": "body"},
        ]
        res = await translator.translate_batch(
            segs, "md", domain_code="it_software", source_lang="ja", target_lang="vi"
        )
        assert res[0]["translated_text"] == "**Tenant**"
        assert res[1]["translated_text"] == "**Ticket**"

    @pytest.mark.asyncio
    async def test_neighbor_independent_segment_cache_and_cached_document_context(
        self, monkeypatch
    ):
        from app.config import settings

        monkeypatch.setattr(settings, "ENABLE_FUZZY_CACHE", True)

        in_mem_cache: dict[tuple[str, str, str, str, str], str] = {}

        async def _fake_db_query(sql: str, params: dict | None = None):
            params = params or {}
            if "SELECT target FROM translation_cache" in sql:
                key = (
                    params["source"],
                    params["source_lang"],
                    params["target_lang"],
                    params["model"],
                    params["domain"],
                )
                if key in in_mem_cache:
                    return [{"target": in_mem_cache[key]}]
                return []
            if "UPSERT type::record($id)" in sql:
                d = params["data"]
                key = (
                    d["source"],
                    d["source_lang"],
                    d["target_lang"],
                    d["model"],
                    d["domain"],
                )
                in_mem_cache[key] = d["target"]
                return [{}]
            return []

        monkeypatch.setattr("app.agent.translator.db.query", _fake_db_query)

        # Part A: Neighbor glossary & prose brief must not poison segment cache domain
        client = AsyncMock()
        client.generate_embedding = AsyncMock(return_value=[0.1, 0.2, 0.3])
        client.generate = AsyncMock(
            side_effect=[
                "Bắt buộc|||Cấu hình Đơn vị thuê bao OAuth 2.0",
                "Quản lý Kho tri thức",
            ]
        )
        translator = Translator(client, "gemma4:12b")

        batch_1 = [
            {"text": "必須", "type": "table_cell"},
            {"text": "OAuth 2.0 テナント設定", "type": "table_cell"},
        ]
        await translator.translate_batch(
            batch_1,
            "xlsx",
            glossary=[{"source": "テナント", "target": "Đơn vị thuê bao"}],
            domain_code="it_software",
            document_brief="Đặc tả v1.",
        )

        batch_2 = [
            {"text": "必須", "type": "table_cell"},
            {"text": "ナレッジ管理", "type": "table_cell"},
        ]
        await translator.translate_batch(
            batch_2,
            "xlsx",
            glossary=[{"source": "ナレッジ", "target": "Kho tri thức"}],
            domain_code="it_software",
            document_brief="Đặc tả v2 sửa một từ.",
        )
        assert batch_2[0]["translated_text"] == "Bắt buộc"
        assert batch_2[1]["translated_text"] == "Quản lý Kho tri thức"
        assert client.generate.call_count == 2
        assert client.generate.call_args_list[1].kwargs["prompt"] == "ナレッジ管理"

        # Part B: Unchanged multi-batch translate_all hits cache with 0 LLM calls on re-run,
        # preserves matched user glossary seeds beyond row 40, and NEVER embeds `__doc_context__:`!
        in_mem_cache.clear()
        embed_prompts: list[str] = []

        async def _track_embed(model: str, prompt: str):
            embed_prompts.append(prompt)
            return [0.1, 0.2]

        large_user_glossary = [
            {"source": f"未出現用語{i:03d}", "target": f"Unused {i:03d}"}
            for i in range(55)
        ] + [{"source": "チケット", "target": "Phiếu hỗ trợ"}]

        client_multi = AsyncMock()
        client_multi.generate_embedding = AsyncMock(side_effect=_track_embed)
        client_multi.generate = AsyncMock(
            side_effect=[
                json.dumps(
                    {
                        "document_brief": "Đặc tả quản lý sơ đồ tầng.",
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
        t_multi = Translator(client_multi, "gemma4:12b", max_concurrent=1)

        run1 = [
            [{"text": "テナントのフロアマップとチケットを表示する。", "type": "paragraph"}],
            [{"text": "テナントのフロアマップとチケットを更新する。", "type": "paragraph"}],
        ]
        await t_multi.translate_all(
            run1,
            "md",
            glossary=large_user_glossary,
            domain_code="it_software",
            source_lang="ja",
            target_lang="vi",
        )
        assert client_multi.generate.call_count == 3
        assert "`チケット` -> `Phiếu hỗ trợ`" in client_multi.generate.call_args_list[0].kwargs["system"]
        assert "`テナント` -> `Tenant`" in client_multi.generate.call_args_list[1].kwargs["system"]
        assert not any("Document Excerpt / Headings:" in p for p in embed_prompts)

        run2 = [
            [{"text": "テナントのフロアマップとチケットを表示する。", "type": "paragraph"}],
            [{"text": "テナントのフロアマップとチケットを更新する。", "type": "paragraph"}],
        ]
        await t_multi.translate_all(
            run2,
            "md",
            glossary=large_user_glossary,
            domain_code="it_software",
            source_lang="ja",
            target_lang="vi",
        )
        assert client_multi.generate.call_count == 3  # ZERO extra LLM calls!
        assert run2[0][0]["translated_text"] == "Hiển thị Sơ đồ tầng và Phiếu hỗ trợ cho Tenant"
        assert run2[1][0]["translated_text"] == "Cập nhật Sơ đồ tầng và Phiếu hỗ trợ cho Tenant"

    @pytest.mark.asyncio
    async def test_live_surrealdb_mem_doc_context_and_fuzzy_tm_cache(self, monkeypatch):
        """Real embedded SurrealDB (`mem://`) integration test verifying:
        1. Exact cache + `__doc_context__:` metadata round-trip (`0` extra LLM calls on Run 2).
        2. Real SurrealQL `vector::similarity::cosine` fuzzy TM lookup succeeds when unembedded
           rows (`embedding` missing/NONE) and `__doc_context__:` rows coexist in `translation_cache`.
        """
        import importlib
        import sys

        from app import database as db_mod
        from app.config import settings

        # conftest.py installs a MagicMock in sys.modules["surrealdb"] before importing app.*;
        # temporarily load the real surrealdb C-extension for embedded `mem://` verification.
        saved_mock = sys.modules.pop("surrealdb", None)
        try:
            real_surreal = importlib.import_module("surrealdb")
        except ImportError:
            if saved_mock is not None:
                sys.modules["surrealdb"] = saved_mock
            pytest.skip("real surrealdb package not installed")
        finally:
            if saved_mock is not None:
                sys.modules["surrealdb"] = saved_mock

        monkeypatch.setattr(db_mod, "AsyncSurreal", real_surreal.AsyncSurreal)

        try:
            mem_db = db_mod.SafeSurrealDB("mem://")
        except Exception as exc:
            if "embedded" in str(exc).lower():
                pytest.skip("surrealdb[embedded] extra not installed")
            raise
        await mem_db.connect()
        try:
            await mem_db.use("test_ns", "test_db")
            await mem_db.query("DEFINE TABLE IF NOT EXISTS translation_cache SCHEMALESS")
            await mem_db.query(
                "DEFINE INDEX IF NOT EXISTS idx_cache_lookup ON translation_cache "
                "FIELDS source, source_lang, target_lang, model, domain"
            )
            await mem_db.query(
                "DEFINE INDEX IF NOT EXISTS idx_cache_lang ON translation_cache "
                "FIELDS source_lang, target_lang, domain"
            )
            monkeypatch.setattr("app.agent.translator.db", mem_db)

            # Step 1: Write an unembedded segment (`ENABLE_FUZZY_CACHE=False`) into the same domain
            monkeypatch.setattr(settings, "ENABLE_FUZZY_CACHE", False)
            client_no_embed = AsyncMock()
            client_no_embed.generate = AsyncMock(return_value="Cài đặt cơ bản")
            t_no_embed = Translator(client_no_embed, "gemma4:12b")
            await t_no_embed.translate_batch(
                [{"text": "基本設定", "type": "paragraph"}],
                "md",
                domain_code="it_software",
                source_lang="ja",
                target_lang="vi",
            )

            # Step 2: Enable fuzzy cache; run a 2-batch translate_all (writes `__doc_context__:` + 2 embedded rows)
            monkeypatch.setattr(settings, "ENABLE_FUZZY_CACHE", True)
            vectors = {
                "フロアマップを表示する。": [1.0, 0.0, 0.0],
                "フロアマップを保存する。": [0.0, 1.0, 0.0],
                # Slight variation for fuzzy TM query (cosine = 0.95 > 0.8 against [1.0, 0.0, 0.0])
                "フロアマップ画面を表示する。": [0.95, 0.3122, 0.0],
                # Unrelated sentence (cosine = 0.0 <= 0.8 against stored rows)
                "請求書を発行する。": [0.0, 0.0, 1.0],
            }

            async def _embed(model: str, prompt: str):
                return vectors[prompt]

            client_live = AsyncMock()
            client_live.generate_embedding = AsyncMock(side_effect=_embed)
            client_live.generate = AsyncMock(
                side_effect=[
                    json.dumps(
                        {
                            "document_brief": "Đặc tả sơ đồ tầng.",
                            "auto_glossary": [{"source": "フロアマップ", "target": "Sơ đồ tầng"}],
                        },
                        ensure_ascii=False,
                    ),
                    "Hiển thị Sơ đồ tầng",
                    "Lưu Sơ đồ tầng",
                ]
            )
            t_live = Translator(client_live, "gemma4:12b", max_concurrent=1)

            b_run1 = [
                [{"text": "フロアマップを表示する。", "type": "paragraph"}],
                [{"text": "フロアマップを保存する。", "type": "paragraph"}],
            ]
            await t_live.translate_all(
                b_run1, "md", domain_code="it_software", source_lang="ja", target_lang="vi"
            )
            assert client_live.generate.call_count == 3

            # Warm re-run against real SurrealDB mem:// -> 0 extra LLM calls!
            b_run2 = [
                [{"text": "フロアマップを表示する。", "type": "paragraph"}],
                [{"text": "フロアマップを保存する。", "type": "paragraph"}],
            ]
            await t_live.translate_all(
                b_run2, "md", domain_code="it_software", source_lang="ja", target_lang="vi"
            )
            assert client_live.generate.call_count == 3
            assert b_run2[0][0]["translated_text"] == "Hiển thị Sơ đồ tầng"
            assert b_run2[1][0]["translated_text"] == "Lưu Sơ đồ tầng"

            # Step 3: Fuzzy TM lookup across `it_software#*` containing BOTH the unembedded
            # "基本設定" row from Step 1 AND the two embedded rows from Step 2!
            exact_hit, fuzzy_matches = await t_live._get_cached_translation(
                "フロアマップ画面を表示する。", "ja", "vi", "it_software#probe"
            )
            assert exact_hit is None
            assert len(fuzzy_matches) == 1
            assert fuzzy_matches[0]["source"] == "フロアマップを表示する。"
            assert fuzzy_matches[0]["target"] == "Hiển thị Sơ đồ tầng"
            assert fuzzy_matches[0]["sim"] > 0.9

            miss_exact, miss_fuzzy = await t_live._get_cached_translation(
                "請求書を発行する。", "ja", "vi", "it_software#probe"
            )
            assert miss_exact is None
            assert miss_fuzzy == []
        finally:
            await mem_db.close()

    def test_hybrid_pdf_retains_compact_user_glossary_and_bounds_oversized_glossary(
        self, tmp_path
    ):
        import pymupdf
        from app.agent.orchestrator import _pdf_has_raster_images

        router = PromptRouter()
        mixed_glossary = [
            {"source_text": "図中のSSO基盤", "target_text": "Nền tảng SSO trong sơ đồ", "origin": "user"},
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

        scoped_digital = scope_visual_glossary(
            oversized_user,
            texts=["ヘッダ用語"],
            has_raster=False,
            max_user_supplement=40,
        )
        assert len(scoped_digital) == 1
        assert scoped_digital[0]["source"] == "ヘッダ用語"

        # Real PyMuPDF verification for born-digital corner logos vs vector hybrid vs raster hybrid
        sample_pdf = CLI_ROOT.parent / "samples" / "HROne様SSO構成.pdf"
        if sample_pdf.is_file():
            assert _pdf_has_raster_images(str(sample_pdf)) is False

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


