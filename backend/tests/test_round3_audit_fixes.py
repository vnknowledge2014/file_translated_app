"""Round 3 deep-audit regression tests for file_translated_app/backend.

Covers NEW-C1, NEW-C2 (cross-tenant cache & glossary isolation across Translator,
regenerate, worker, and database), NEW-H1/NEW-H3 (UTF-16/UTF-32 XXE, ZIP caps,
require_scope("translate"), 10k cap, batch glossary insert, prompt sanitization),
NEW-H2 (TRANSLATION_NUM_CTX = 16384), H3 (extract_pdf & pdf_text.py), NEW-H4
(OLLAMA_API_KEY), NEW-M2 (Verifier zh-TW/hi/CJK), H1 (||| delimiter), H2
(PascalCase/camelCase/snake_case protection), M1 (DOCX footnote anchor), and P2
(visual CJK/RTL/blank-input, vision names/glossary, prompt parity & hygiene).
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock

import docx
import httpx
import openpyxl
import pymupdf
import pytest
from fastapi import FastAPI

from app.agent import regenerate, verify, vision
from app.agent.extractor import extract_document, extract_docx, extract_xlsx
from app.agent.glossary import (
    GlossaryFormatError,
    format_glossary_prompt_block,
    parse_glossary_bytes,
)
from app.agent.prompt_router import PromptRouter
from app.agent.reconstructor import reconstruct_pdf_text
from app.agent.reconstructor.docx import reconstruct_docx
from app.agent.translator import (
    Translator,
    _build_single_segment_system_prompt,
    _restore_inline_backtick_tokens,
    _sanitize_tm_snippet,
    _sanitize_unexpected_batch_delimiter,
)
from app.auth import get_current_user
from app.config import settings
from app.ollama.client import OllamaClient
from app.routes.gap_graphql import router as gap_graphql_router
from app.routes.glossary import binary_router as glossary_binary_router
from app.utils import language_detect
from app.utils.safe_xml import UnsafeXMLError, safe_fromstring, safe_parse

BACKEND_APP = Path(__file__).resolve().parents[1] / "app"
CLI_PROMPTS = Path(__file__).resolve().parents[3] / "InfiTransCLI" / "infitrans" / "prompts"
BE_PROMPTS = BACKEND_APP / "prompts"


class TestNewC1AndNewH2AndNewH4AndH3:
    """NEW-C1, NEW-H2, NEW-H4, H3: fasttext >=1.0, 16384 num_ctx, OLLAMA_API_KEY, PDF text fallback."""

    def test_fasttext_detect_handles_list_of_dicts_and_zh_tw(self, monkeypatch):
        def _fake_detect(text: str, **_kwargs):
            if "日本語" in text:
                return [{"lang": "ja", "score": 0.97}]
            if "繁體" in text:
                return [{"lang": "zh-tw", "score": 0.92}]
            if "legacy" in text:
                return {"lang": "de", "score": 0.89}
            return []

        monkeypatch.setattr(language_detect, "_HAS_FAST_LANGDETECT", True)
        monkeypatch.setattr(language_detect, "ft_detect", _fake_detect)
        assert language_detect._fasttext_detect("日本語\n二行目") == ("ja", 0.97)
        assert language_detect._fasttext_detect("繁體中文") == ("zh-TW", 0.92)
        assert language_detect._fasttext_detect("legacy") == ("de", 0.89)
        assert language_detect._fasttext_detect("none") == (None, 0.0)

        monkeypatch.setattr(
            language_detect, "ft_detect", lambda _t, **_k: [{"lang": "ms", "score": 0.95}]
        )
        assert language_detect._fasttext_detect("Selamat pagi semua") == ("id", 0.95)

    def test_live_fasttext_latin_and_cjk_detection(self):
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
        detected_it = language_detect.detect_document_language(
            [{"text": "Ciao mondo, come stai oggi in questo progetto?"}]
        )
        assert detected_it is None
        PromptRouter().build_prompt(detected_it or "en", "vi", "general", "md")

    @pytest.mark.asyncio
    async def test_backend_num_ctx_16384_and_ollama_api_key_header(self):
        assert settings.TRANSLATION_NUM_CTX == 16384
        client = OllamaClient(
            base_url="http://localhost:11434", api_key="secret-ollama-token"
        )
        try:
            http_client = await client._get_client()
            assert http_client.headers.get("Authorization") == "Bearer secret-ollama-token"
        finally:
            await client.close()

    def test_backend_extract_pdf_and_reconstruct_pdf_text_fallback(self, tmp_path):
        src_pdf = tmp_path / "sample.pdf"
        out_txt = tmp_path / "sample_vi.txt"
        with pymupdf.open() as doc:
            page = doc.new_page()
            page.insert_text((50, 72), "System Architecture Overview")
            doc.save(str(src_pdf))

        segs = extract_document("pdf", str(src_pdf))
        assert len(segs) >= 1
        assert "System Architecture Overview" in segs[0]["text"]
        for s in segs:
            s["translated_text"] = "Tổng quan kiến trúc hệ thống"

        res_path = reconstruct_pdf_text(segs, str(out_txt))
        assert Path(res_path).is_file()
        assert "Tổng quan kiến trúc hệ thống" in Path(res_path).read_text(encoding="utf-8")


class TestNewC2CrossTenantIsolation:
    """NEW-C2: Strict per-owner isolation across translation_cache, fuzzy TM, glossary, and regenerate."""

    @pytest.mark.asyncio
    async def test_translator_isolates_exact_and_fuzzy_cache_by_owner_id(
        self, monkeypatch
    ):
        rows: dict[str, dict] = {}
        fuzzy_queries: list[str] = []

        async def _fake_db_query(sql: str, params: dict | None = None):
            p = params or {}
            if sql.startswith("UPSERT"):
                rows[p["id"]] = dict(p["data"])
                return [p["data"]]
            if "vector::similarity::cosine" in sql:
                assert "owner_id = $owner_id" in sql
                owner = p["owner_id"]
                fuzzy_queries.append(owner)
                base_dom = p["base_domain"]
                dom_pref = p["domain_prefix"]
                matches = []
                for r in rows.values():
                    r_owner = r.get("owner_id") or ""
                    if (
                        r_owner == owner
                        and r["source_lang"] == p["source_lang"]
                        and r["target_lang"] == p["target_lang"]
                        and (
                            r["domain"] == base_dom
                            or str(r["domain"]).startswith(dom_pref)
                        )
                    ):
                        matches.append(
                            {
                                "source": r["source"],
                                "target": r["target"],
                                "sim": 0.95,
                            }
                        )
                return matches[:3]
            if "SELECT target FROM translation_cache" in sql:
                assert "owner_id = $owner_id" in sql
                owner = p["owner_id"]
                for r in rows.values():
                    r_owner = r.get("owner_id") or ""
                    if (
                        r_owner == owner
                        and r["source"] == p["source"]
                        and r["source_lang"] == p["source_lang"]
                        and r["target_lang"] == p["target_lang"]
                        and r["model"] == p["model"]
                        and r["domain"] == p["domain"]
                    ):
                        return [{"target": r["target"]}]
                return []
            return []

        monkeypatch.setattr("app.agent.translator.db.query", _fake_db_query)
        monkeypatch.setattr(settings, "ENABLE_FUZZY_CACHE", True)

        client_alice = AsyncMock()
        client_alice.generate = AsyncMock(return_value="Bản dịch riêng của Alice")
        client_alice.generate_embedding = AsyncMock(return_value=[0.1, 0.2, 0.3])
        t_alice = Translator(client_alice, "gemma4:e4b", owner_id="user:alice")
        await t_alice.translate_batch(
            [{"text": "機密プロジェクト", "type": "body"}],
            "md",
            domain_code="general",
            source_lang="ja",
            target_lang="vi",
        )
        assert client_alice.generate.call_count == 1
        assert "SINGLE-SEGMENT MODE" in client_alice.generate.call_args.kwargs["system"]

        # Alice gets exact cache hit on repeat
        alice_repeat = [{"text": "機密プロジェクト", "type": "body"}]
        await t_alice.translate_batch(
            alice_repeat,
            "md",
            domain_code="general",
            source_lang="ja",
            target_lang="vi",
        )
        assert alice_repeat[0]["translated_text"] == "Bản dịch riêng của Alice"
        assert client_alice.generate.call_count == 1

        # Bob must NOT receive Alice's exact cache OR Alice's fuzzy TM prompt snippets
        client_bob = AsyncMock()
        client_bob.generate = AsyncMock(return_value="Bản dịch riêng của Bob")
        client_bob.generate_embedding = AsyncMock(return_value=[0.1, 0.2, 0.3])
        t_bob = Translator(client_bob, "gemma4:e4b", owner_id="user:bob")
        bob_segs = [{"text": "機密プロジェクト", "type": "body"}]
        await t_bob.translate_batch(
            bob_segs,
            "md",
            domain_code="general",
            source_lang="ja",
            target_lang="vi",
        )
        assert bob_segs[0]["translated_text"] == "Bản dịch riêng của Bob"
        assert client_bob.generate.call_count == 1
        bob_sys = client_bob.generate.call_args.kwargs.get("system", "")
        assert "Bản dịch riêng của Alice" not in bob_sys

        # Anonymous (owner_id=None -> '') is strictly isolated from Alice and Bob
        client_anon = AsyncMock()
        client_anon.generate = AsyncMock(return_value="Bản dịch ẩn danh")
        client_anon.generate_embedding = AsyncMock(return_value=[0.1, 0.2, 0.3])
        t_anon = Translator(client_anon, "gemma4:e4b", owner_id=None)
        anon_segs = [{"text": "機密プロジェクト", "type": "body"}]
        await t_anon.translate_batch(
            anon_segs,
            "md",
            domain_code="general",
            source_lang="ja",
            target_lang="vi",
        )
        assert anon_segs[0]["translated_text"] == "Bản dịch ẩn danh"
        assert client_anon.generate.call_count == 1
        anon_sys = client_anon.generate.call_args.kwargs.get("system", "")
        assert "Alice" not in anon_sys and "Bob" not in anon_sys

    @pytest.mark.asyncio
    async def test_live_surrealdb_anonymous_cannot_read_delete_or_wipe_tenant_glossary(
        self, monkeypatch
    ):
        import importlib
        import sys

        from app import database

        saved_mock = sys.modules.pop("surrealdb", None)
        try:
            real_surreal = importlib.import_module("surrealdb")
        finally:
            if saved_mock is not None:
                sys.modules["surrealdb"] = saved_mock
        monkeypatch.setattr(database, "AsyncSurreal", real_surreal.AsyncSurreal)

        try:
            mem_db = database.SafeSurrealDB("mem://")
        except Exception as exc:
            if "embedded" in str(exc).lower():
                pytest.skip("surrealdb[embedded] extra not installed")
            raise
        await mem_db.connect()
        await mem_db.use("test_ns", "test_db")
        monkeypatch.setattr(database, "db", mem_db)
        try:
            await database._run_migrations()

            # Verify translation_cache composite indexes lead with owner_id
            info = await mem_db.query("INFO FOR TABLE translation_cache;")
            info_str = str(info)
            assert "idx_cache_lookup" in info_str and "owner_id" in info_str
            assert "idx_cache_lang" in info_str

            # Alice uploads a confidential glossary entry
            added_alice = await database.add_glossary_terms(
                [{"source": "ProjectNightfall", "target": "Dự án Mật của Alice"}],
                source_lang="en",
                target_lang="vi",
                domain="it_software",
                owner_id="user:alice",
                replace=True,
            )
            assert added_alice == 1
            alice_terms = await database.get_all_glossary_terms(
                source_lang="en",
                target_lang="vi",
                domain="it_software",
                owner_id="user:alice",
            )
            assert len(alice_terms) == 1
            alice_term_id = alice_terms[0].id

            # Anonymous (owner_id=None and owner_id="") MUST NOT read, delete, or overwrite Alice's glossary
            assert (
                await database.get_all_glossary_terms(
                    source_lang="en",
                    target_lang="vi",
                    domain="it_software",
                    owner_id=None,
                )
                == []
            )
            assert (
                await database.get_all_glossary_terms(
                    source_lang="en",
                    target_lang="vi",
                    domain="it_software",
                    owner_id="",
                )
                == []
            )
            assert await database.delete_glossary_term(alice_term_id, owner_id=None) is False
            assert await database.delete_glossary_term(alice_term_id, owner_id="") is False

            await database.add_glossary_terms(
                [{"source": "PublicTerm", "target": "Thuật ngữ Công khai"}],
                source_lang="en",
                target_lang="vi",
                domain="it_software",
                owner_id=None,
                replace=True,
            )
            # Alice's glossary remains intact and isolated from public scope
            alice_after = await database.get_all_glossary_terms(
                source_lang="en",
                target_lang="vi",
                domain="it_software",
                owner_id="user:alice",
            )
            assert len(alice_after) == 1
            assert alice_after[0].target_text == "Dự án Mật của Alice"

            anon_after = await database.get_all_glossary_terms(
                source_lang="en",
                target_lang="vi",
                domain="it_software",
                owner_id=None,
            )
            assert len(anon_after) == 1
            assert anon_after[0].target_text == "Thuật ngữ Công khai"
            assert await database.delete_glossary_term(alice_term_id, owner_id="user:alice") is True
            assert (
                await database.get_all_glossary_terms(
                    source_lang="en",
                    target_lang="vi",
                    domain="it_software",
                    owner_id="user:alice",
                )
                == []
            )

            # Live unmocked Translator fuzzy TM check against embedded SurrealDB
            # (with NONE and [] embedding rows present, and no v2-only type::is::array syntax)
            import inspect

            from app.agent import translator as tr_mod

            assert "type::is::" not in inspect.getsource(tr_mod.Translator._get_cached_translation)
            monkeypatch.setattr(tr_mod, "db", mem_db)
            monkeypatch.setattr(settings, "ENABLE_FUZZY_CACHE", True)

            await mem_db.query(
                "CREATE translation_cache:empty_row SET source='s_empty', target='t_empty', "
                "source_lang='en', target_lang='vi', domain='it_software', owner_id='user:alice', embedding=[];"
                "CREATE translation_cache:none_row SET source='s_none', target='t_none', "
                "source_lang='en', target_lang='vi', domain='it_software', owner_id='user:alice', embedding=NONE;"
            )

            c_alice = AsyncMock()
            c_alice.generate = AsyncMock(return_value=" Triển khai hệ thống Alice")
            c_alice.generate_embedding = AsyncMock(return_value=[1.0, 0.0, 0.0])
            tr_alice = Translator(c_alice, "gemma4:e4b", owner_id="user:alice")
            await tr_alice._set_cached_translation(
                "Deploy Alice system",
                "Triển khai hệ thống Alice",
                "en",
                "vi",
                "it_software#abc123",
            )

            # Near-duplicate lookup for Alice hits fuzzy TM cleanly without WebSocket error
            c_alice.generate_embedding = AsyncMock(return_value=[0.99, 0.01, 0.0])
            exact_hit, fuzzy_alice = await tr_alice._get_cached_translation(
                "Deploy Alice system v2", "en", "vi", "it_software#def456"
            )
            assert exact_hit is None
            assert len(fuzzy_alice) == 1
            assert fuzzy_alice[0]["target"] == "Triển khai hệ thống Alice"

            # Bob cannot see Alice's fuzzy TM entry in real SurrealDB
            c_bob = AsyncMock()
            c_bob.generate_embedding = AsyncMock(return_value=[0.99, 0.01, 0.0])
            tr_bob = Translator(c_bob, "gemma4:e4b", owner_id="user:bob")
            _, fuzzy_bob = await tr_bob._get_cached_translation(
                "Deploy Alice system v2", "en", "vi", "it_software#def456"
            )
            assert fuzzy_bob == []
        finally:
            await mem_db.close()

    def test_sanitize_tm_snippet_strips_prompt_injection_vectors(self):
        raw = "evil|||inject\x00\n<tag1>hack</tag1>`backtick` " + ("Z" * 400)
        cleaned = _sanitize_tm_snippet(raw)
        assert "|||" not in cleaned
        assert "`" not in cleaned
        assert "<tag1>" not in cleaned and "</tag1>" not in cleaned
        assert "\x00" not in cleaned and "\n" not in cleaned
        assert len(cleaned) <= 300


class TestNewH1AndNewH3SecurityAndGlossaryRoutes:
    """NEW-H1 & NEW-H3: UTF-16/UTF-32 XXE, require_scope('translate'), 10k cap, batch insert."""

    @pytest.mark.parametrize("encoding", ["utf-8", "utf-16", "utf-16-le", "utf-16-be", "utf-32"])
    def test_safe_xml_blocks_xxe_in_all_utf_encodings(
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
        padded_dtd = (
            " " * 160
            + '<!DOCTYPE lolz [<!ENTITY lol "EXPANDED_SECRET_PAYLOAD">]>'
            + "<sst><si><t>テナント</t></si><si><t>&lol;</t></si></sst>"
        ).encode(encoding)
        with pytest.raises(UnsafeXMLError):
            safe_fromstring(padded_dtd)

        long_comment_dtd = (
            "<!--"
            + ("A" * 70_000)
            + '-->\n<!DOCTYPE lolz [<!ENTITY lol "UTF8_ENTITY_EXPANDED">]>'
            + "<root>&lol;</root>"
        ).encode(encoding)
        with pytest.raises(UnsafeXMLError):
            safe_fromstring(long_comment_dtd)

        notation_dtd = (
            '<!DOCTYPE doc [<!NOTATION png SYSTEM "image/png">'
            '<!ENTITY ext SYSTEM "file:///etc/passwd" NDATA png>]><doc/>'
        ).encode(encoding)
        with pytest.raises(UnsafeXMLError):
            safe_fromstring(notation_dtd)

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

    @pytest.mark.asyncio
    async def test_glossary_routes_enforce_translate_scope_and_batch_insert(
        self, monkeypatch
    ):
        test_app = FastAPI()
        test_app.include_router(glossary_binary_router, prefix="/api")
        test_app.include_router(gap_graphql_router)

        # 1. Read-only API key ('read' scope) MUST be rejected with 403 on upload & delete
        async def _read_only_user():
            return {"id": "user:reader", "_api_key_scope": "read"}

        test_app.dependency_overrides[get_current_user] = _read_only_user
        transport = httpx.ASGITransport(app=test_app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as ac:
            r_up = await ac.post(
                "/api/glossary/upload",
                files={"file": ("terms.csv", b"source,target\nA,B\n", "text/csv")},
            )
            assert r_up.status_code == 403

            r_del = await ac.post(
                "/graphql",
                json={
                    "query": 'mutation { deleteGlossaryTerm(termId: "glossary_term:123") { ok deleted } }'
                },
            )
            assert r_del.status_code == 403

        # 2. 'translate' scope succeeds and uses batch SurrealDB INSERT INTO glossary $rows
        recorded_queries: list[tuple[str, dict]] = []
        create_calls: list[tuple] = []

        async def _fake_glossary_db_query(sql: str, params: dict | None = None):
            recorded_queries.append((sql, params or {}))
            return []

        async def _fake_glossary_db_create(*args, **kwargs):
            create_calls.append((args, kwargs))
            return {}

        monkeypatch.setattr("app.database.db.query", _fake_glossary_db_query)
        monkeypatch.setattr("app.database.db.create", _fake_glossary_db_create)

        async def _translate_user():
            return {"id": "user:writer", "_api_key_scope": "translate"}

        test_app.dependency_overrides[get_current_user] = _translate_user
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as ac:
            csv_payload = "source,target\nテナント,Tổ chức thuê bao\n上長自動解決,Tự động xác định cấp trên\n".encode(
                "utf-8"
            )
            r_ok = await ac.post(
                "/api/glossary/upload",
                files={"file": ("terms.csv", csv_payload, "text/csv")},
                data={"source_lang": "ja", "target_lang": "vi", "domain": "it"},
            )
            assert r_ok.status_code == 200
            assert r_ok.json()["added"] == 2
            assert create_calls == []
            delete_q = [q for q in recorded_queries if q[0].startswith("DELETE glossary")]
            insert_q = [q for q in recorded_queries if q[0].startswith("INSERT INTO glossary")]
            assert len(delete_q) == 1
            assert delete_q[0][1]["sls"] == ["ja", "auto"]
            assert delete_q[0][1]["owner_id"] == "user:writer"
            assert len(insert_q) == 1
            assert len(insert_q[0][1]["rows"]) == 2
            assert all(r["owner_id"] == "user:writer" for r in insert_q[0][1]["rows"])

    def test_glossary_cap_and_prompt_sanitization(self):
        big_csv = "source,target\n" + "".join(
            f"term_{i},val_{i}\n" for i in range(10_005)
        )
        with pytest.raises(GlossaryFormatError, match="exceeds"):
            parse_glossary_bytes(big_csv.encode("utf-8"), "huge.csv")

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for idx in range(10_005):
                zf.writestr(f"xl/dummy_{idx}.xml", "<x/>")
        with pytest.raises(GlossaryFormatError, match="exceeds"):
            parse_glossary_bytes(buf.getvalue(), "bomb.xlsx")

        block = format_glossary_prompt_block(
            [
                {
                    "source": "用語|||A\n<tag1>x</tag1>`c`",
                    "target": "Term|||B\r</tag1>`d`",
                    "origin": "user",
                }
            ]
        )
        assert "|||" not in block
        assert "<tag1>" not in block and "</tag1>" not in block


class TestH1H2M1AndP2Parity:
    """H1, H2, M1, NEW-M2 & P2: Delimiter, PascalCase, DOCX footnote, visual CJK/RTL, parity."""

    def test_verifier_cjk_hindi_and_delimiter_and_pascalcase_and_footnote(
        self, tmp_path
    ):
        from pptx import Presentation

        from app.agent.extractor import extract_pptx
        from app.agent.reconstructor.pptx import reconstruct_pptx

        assert (
            verify.check_residue("繁體中文設定", "ja", target_lang="zh-TW").passed is True
        )
        assert (
            verify.check_residue("設定のテスト", "ja", target_lang="zh-TW").passed is False
        )
        assert (
            verify.check_residue("繁體中文設定", "zh", target_lang="zh-TW").passed is True
        )
        assert (
            verify.check_residue("简体中文测试", "zh", target_lang="zh-TW").passed is False
        )
        assert (
            verify.check_residue("Hello नमस्ते", "hi", target_lang="en").passed is False
        )

        assert "SINGLE-SEGMENT MODE" in _build_single_segment_system_prompt(
            "Batch `|||` rule\nKeep tags."
        )
        assert _sanitize_unexpected_batch_delimiter("A\nB", "X|||Y") == "X\nY"
        assert (
            _restore_inline_backtick_tokens(
                "詳細: `docs/50_announcement_spec.md`",
                "Chi tiết: docs/50_announcement_spec.md",
                "md",
            )
            == "Chi tiết: `docs/50_announcement_spec.md`"
        )

        # H2: PascalCase / camelCase / snake_case / FAQId / _user_id / HTTP routes skipped
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "API"
        ws.append(["API", "説明"])
        ws.append(["GetTenantDetail", "テナント詳細を取得"])
        ws.append(["FAQId", "APIs"])
        ws.append(["_user_id", "Overview"])
        ws.append(["GET /api/v1/users", "Save Changes"])
        xlsx_p = tmp_path / "api.xlsx"
        wb.save(str(xlsx_p))
        segs = extract_xlsx(str(xlsx_p))
        assert {s["text"] for s in segs} == {
            "説明",
            "テナント詳細を取得",
            "APIs",
            "Overview",
            "Save Changes",
        }
        for code_id in (
            "GetTenantDetail",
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

        # M1: DOCX native <w:footnoteReference> (ellipsis-safe) + inline <tagK>[N]</tagK> mid-sentence citations
        doc = docx.Document()
        p = doc.add_paragraph()
        rb = p.add_run("ギ酸")
        rb.bold = True
        p.add_run("はカルボン酸である。台木は M26, M9, JM7...")
        w_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
        from docx.oxml import parse_xml

        p._p.append(
            parse_xml(
                f'<w:r xmlns:w="{w_ns}"><w:footnoteReference w:id="1"/></w:r>'
            )
        )
        p.add_run("。分子量は 46.03 である。")

        p2 = doc.add_paragraph()
        p2.add_run("スミス氏")
        r_c1 = p2.add_run("[1]")
        r_c1.font.superscript = True
        p2.add_run("は増加したと述べ、佐藤氏")
        r_c2 = p2.add_run("[注2]")
        r_c2.font.superscript = True
        p2.add_run("は減少したと述べた。")

        src_d = tmp_path / "s.docx"
        out_d = tmp_path / "o.docx"
        doc.save(str(src_d))
        d_segs = extract_docx(str(src_d))
        assert "<tag1>[1]</tag1>" in d_segs[1]["text"]
        assert "<tag2>[注2]</tag2>" in d_segs[1]["text"]
        d_segs[0]["translated_text"] = (
            "<tag1>Axit formic</tag1> là axit cacboxylic. Gốc ghép là M26, M9, JM7... Khối lượng phân tử là 46,03."
        )
        d_segs[1]["translated_text"] = (
            "Ông Smith<tag1>[1]</tag1> cho biết đã tăng, còn ông Sato<tag2>[注2]</tag2> cho biết đã giảm."
        )
        reconstruct_docx(str(src_d), d_segs, str(out_d), target_lang="vi")
        with zipfile.ZipFile(out_d, "r") as zf:
            root = safe_fromstring(zf.read("word/document.xml"))
        paras = root.findall(f".//{{{w_ns}}}p")
        tokens = []
        for r in paras[0].findall(f"./{{{w_ns}}}r"):
            if r.find(f"./{{{w_ns}}}footnoteReference") is not None:
                tokens.append("[FN:1]")
            txt = "".join(t.text or "" for t in r.findall(f"./{{{w_ns}}}t"))
            if txt:
                tokens.append(txt)
        joined = "".join(tokens)
        assert "JM7...[FN:1]" in joined
        assert "JM7..[FN:1]" not in joined

        joined_p2 = "".join(t.text or "" for t in paras[1].findall(f".//{{{w_ns}}}t"))
        assert "Ông Smith[1] cho biết đã tăng, còn ông Sato[注2] cho biết đã giảm." in joined_p2

        # PPTX inline [1] citation extraction + reconstruction
        prs = Presentation()
        slide = prs.slides.add_slide(prs.slide_layouts[6])
        tb = slide.shapes.add_textbox(100, 100, 400, 100)
        tf_p = tb.text_frame.paragraphs[0]
        tf_p.add_run().text = "最新モデルの評価結果"
        tf_p.add_run().text = "[1]"
        src_pptx = tmp_path / "cite.pptx"
        out_pptx = tmp_path / "cite_vi.pptx"
        prs.save(str(src_pptx))
        ppt_segs = extract_pptx(str(src_pptx))
        assert "<tag1>[1]</tag1>" in ppt_segs[0]["text"]
        ppt_segs[0]["translated_text"] = "Kết quả đánh giá mô hình mới nhất<tag1>[1]</tag1>"
        reconstruct_pptx(str(src_pptx), ppt_segs, str(out_pptx), target_lang="vi")
        prs_out = Presentation(str(out_pptx))
        assert (
            "".join(sh.text_frame.text for sh in prs_out.slides[0].shapes if sh.has_text_frame)
            == "Kết quả đánh giá mô hình mới nhất[1]"
        )

    def test_visual_cjk_rtl_vision_names_and_100_percent_cli_prompt_parity(self):
        assert "Noto Sans CJK JP" in regenerate.build_prompt(800, 600, "en", "ja", [])
        assert 'NEVER invent, guess, or add `placeholder="..."` text' in regenerate.build_prompt(
            800, 600, "ja", "vi", []
        )
        html_vi, _ = regenerate._postprocess_page_html(
            '<html><body><h2>《Người không đăng ký trợ cấp》</h2></body></html>',
            [],
            target_lang="vi",
        )
        assert "“Người không đăng ký trợ cấp”" in html_vi
        assert "《" not in html_vi
        html_ar, _ = regenerate._postprocess_page_html(
            "<html><body><p>مرحبا</p></body></html>", [], target_lang="ar"
        )
        assert 'dir="rtl"' in html_ar
        assert "direction:rtl" in regenerate._with_font_floor(html_ar).replace(" ", "")
        assert vision._language_names("ja", "zh-TW") == (
            "Japanese",
            "Chinese (Traditional)",
        )

        router = PromptRouter()
        assert router._load_prompt("skills", "domains", "it") == router._load_prompt(
            "skills", "domains", "it_software"
        )
        p_en = router.build_prompt("ja", "en", "general", "docx", mixed_languages=["en"])
        assert "is not English" not in p_en and "is English" not in p_en

        if CLI_PROMPTS.is_dir():
            cli_files = {
                str(p.relative_to(CLI_PROMPTS)): p.read_bytes()
                for p in CLI_PROMPTS.rglob("*.md")
            }
            be_files = {
                str(p.relative_to(BE_PROMPTS)): p.read_bytes()
                for p in BE_PROMPTS.rglob("*.md")
            }
            assert cli_files == be_files
