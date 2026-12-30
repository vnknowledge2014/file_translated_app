"""Shared fixtures and opaque-box test harnesses for InfiTrans E2E test suite."""

from __future__ import annotations

import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from click.testing import CliRunner

# Ensure InfiTransCLI is on sys.path so omni_integration and infitrans can be resolved
PROJECT_ROOT = Path(__file__).resolve().parents[2]
CLI_DIR = PROJECT_ROOT / "InfiTransCLI"
if str(CLI_DIR) not in sys.path:
    sys.path.insert(0, str(CLI_DIR))


@pytest.fixture
def cli_runner():
    """Isolated Click CLI runner."""
    return CliRunner()


def _synthesize_translation(text: str, target_lang: str) -> str:
    """Produce realistic translation without source-language leakage while preserving all XML/inline tags."""
    # Preserve tags: extract them and reconstruct
    tags_open = re.findall(r"<tag\d+>", text)
    tags_close = re.findall(r"</tag\d+>", text)
    self_closing = re.findall(r"<tag\d+/>", text)

    clean_content = re.sub(r"</?tag\d+/?>", "", text).strip()

    if target_lang == "vi":
        body = f"Bản dịch tiếng Việt hợp lệ {abs(hash(clean_content)) % 10000}"
    elif target_lang == "ja":
        body = f"有効な日本語翻訳 {abs(hash(clean_content)) % 10000}"
    elif target_lang == "fr":
        body = f"Traduction francaise valide {abs(hash(clean_content)) % 10000}"
    elif target_lang == "de":
        body = f"Gueltige deutsche Uebersetzung {abs(hash(clean_content)) % 10000}"
    else:  # en / default
        body = f"Valid English translation {abs(hash(clean_content)) % 10000}"

    result = body
    if tags_open and tags_close:
        result = f"{''.join(tags_open)}{body}{''.join(tags_close)}"
    elif self_closing:
        result = f"{''.join(self_closing)} {body}"

    return result


@pytest.fixture
def mock_llm_translate(monkeypatch, tmp_path):
    """Opaque-box mock for LLM generation that produces deterministic, realistic translations.

    Handles single-segment, batch delimiters ('|||'), thinking-model prefixes, and JSON context.
    """
    from infitrans.cache import get_cache

    # Isolate cache
    isolated_cache = get_cache(str(tmp_path / "e2e_isolated_cache.db"))
    monkeypatch.setattr(
        "infitrans.engine.translator.get_cache", lambda _p=None: isolated_cache
    )

    calls: list[dict] = []

    async def _fake_generate(prompt: str, **kwargs):
        calls.append({"prompt": prompt, "kwargs": kwargs})
        system = kwargs.get("system", "")

        # 1. Check if it's the pre-translation terminology lock pass
        if "TERMINOLOGY LOCK TASK" in system:
            return '{"document_brief": "Document summary", "auto_glossary": []}'

        # 2. Check if it's a domain/language classification or JSON context request
        if "JSON" in system and "|||" not in prompt:
            return '{"domain": "general", "style": "formal"}'

        # 3. Detect target language from system prompt
        target_lang = "en"
        m_tgt = re.search(r"translate\s+to\s+([a-zA-Z\-]+)", system, re.IGNORECASE)
        if m_tgt:
            target_lang = m_tgt.group(1).lower()

        # 4. If it's a batch translation request with '|||'
        if "|||" in prompt:
            parts = prompt.split("|||")
            translated_parts = [_synthesize_translation(p, target_lang) for p in parts]
            return "|||".join(translated_parts)

        # 5. Single segment
        return _synthesize_translation(prompt, target_lang)

    fake_client = MagicMock()
    fake_client.generate = AsyncMock(side_effect=_fake_generate)
    fake_client.health_check = AsyncMock(return_value=True)
    fake_client.list_models = AsyncMock(return_value=["qwen2.5:7b", "gemma4:e4b"])

    monkeypatch.setattr("infitrans.llm.factory.create_llm_client", lambda: fake_client)
    monkeypatch.setattr(
        "infitrans.ollama.model_manager.ModelManager.ensure_model",
        AsyncMock(),
    )

    return {"client": fake_client, "calls": calls}


# ── Sample Document Generators ──


@pytest.fixture
def make_md_file(tmp_path):
    """Factory for sample Markdown files."""
    def _create(filename="sample.md", content=None):
        if content is None:
            content = (
                "# Hệ thống Xác thực\n\n"
                "## 1. Giới thiệu\n"
                "Tài liệu này mô tả kiến trúc xác thực đa người dùng.\n\n"
                "## 2. Thông số kỹ thuật\n"
                "- Giao thức: OAuth2 và JWT\n"
                "- Thời hạn mã token: 3600 giây\n"
            )
        filepath = tmp_path / filename
        filepath.write_text(content, encoding="utf-8")
        return filepath
    return _create


@pytest.fixture
def make_txt_file(tmp_path):
    """Factory for sample Plaintext files."""
    def _create(filename="sample.txt", content=None):
        if content is None:
            content = (
                "Bản ghi nhớ cuộc họp kỹ thuật.\n"
                "Thời gian: 10:00 sáng.\n"
                "Nội dung: Thảo luận việc nâng cấp hệ thống dịch tự động.\n"
            )
        filepath = tmp_path / filename
        filepath.write_text(content, encoding="utf-8")
        return filepath
    return _create


@pytest.fixture
def make_csv_file(tmp_path):
    """Factory for sample CSV files."""
    def _create(filename="sample.csv", content=None):
        if content is None:
            content = "ID,Tên,Mô tả\n1,Mục 1,Mô tả chi tiết mục một\n2,Mục 2,Mô tả chi tiết mục hai\n"
        filepath = tmp_path / filename
        filepath.write_text(content, encoding="utf-8")
        return filepath
    return _create


@pytest.fixture
def make_docx_file(tmp_path):
    """Factory for sample DOCX files."""
    def _create(filename="sample.docx", paragraphs=None):
        import docx
        if paragraphs is None:
            paragraphs = [
                "Hợp đồng cung cấp dịch vụ công nghệ thông tin.",
                "Điều 1: Phạm vi công việc và điều khoản thực hiện.",
                "Điều 2: Bảo mật thông tin và quyền sở hữu trí tuệ.",
            ]
        doc = docx.Document()
        for p in paragraphs:
            doc.add_paragraph(p)
        filepath = tmp_path / filename
        doc.save(str(filepath))
        return filepath
    return _create


@pytest.fixture
def make_xlsx_file(tmp_path):
    """Factory for sample XLSX files."""
    def _create(filename="sample.xlsx", rows=None):
        import openpyxl
        if rows is None:
            rows = [
                ["Mã", "Tên thiết bị", "Trạng thái", "Ghi chú"],
                ["DEV-001", "Máy chủ cơ sở dữ liệu", "Hoạt động", "Bảo trì định kỳ"],
                ["DEV-002", "Bộ cân bằng tải", "Dự phòng", "Sẵn sàng chuyển đổi"],
            ]
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Sheet1"
        for row in rows:
            ws.append(row)
        filepath = tmp_path / filename
        wb.save(str(filepath))
        return filepath
    return _create


@pytest.fixture
def make_pptx_file(tmp_path):
    """Factory for sample PPTX files."""
    def _create(filename="sample.pptx", slides=None):
        import pptx
        if slides is None:
            slides = [
                ("Báo cáo Tiến độ Dự án", "Quý 4 năm 2026"),
                ("Mục tiêu Đạt được", "Hoàn thành kiểm toán bảo mật và tối ưu hóa hệ thống"),
            ]
        prs = pptx.Presentation()
        for title, body in slides:
            slide_layout = prs.slide_layouts[0]
            slide = prs.slides.add_slide(slide_layout)
            slide.shapes.title.text = title
            if len(slide.placeholders) > 1:
                slide.placeholders[1].text = body
        filepath = tmp_path / filename
        prs.save(str(filepath))
        return filepath
    return _create


@pytest.fixture
def make_glossary_files(tmp_path):
    """Factory for glossaries in all 4 supported formats: CSV, TSV, XLSX, JSON."""
    def _create_all():
        # CSV
        csv_path = tmp_path / "glossary.csv"
        csv_path.write_text(
            "en,vi\nDatabase,Cơ sở dữ liệu\nAuthentication,Xác thực\nLoad Balancer,Bộ cân bằng tải\n",
            encoding="utf-8",
        )

        # TSV
        tsv_path = tmp_path / "glossary.tsv"
        tsv_path.write_text(
            "en\tvi\nEncryption\tMã hóa\nAuthorization\tPhân quyền\nLatency\tĐộ trễ\n",
            encoding="utf-8",
        )

        # JSON
        json_path = tmp_path / "glossary.json"
        json_data = [
            {"source": "Firewall", "target": "Tường lửa"},
            {"source": "Cluster", "target": "Cụm máy chủ"},
        ]
        json_path.write_text(json.dumps(json_data, ensure_ascii=False), encoding="utf-8")

        # XLSX
        import openpyxl
        xlsx_path = tmp_path / "glossary.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["en", "vi"])
        ws.append(["Microservice", "Dịch vụ vi mô"])
        ws.append(["Throughput", "Thông lượng"])
        wb.save(str(xlsx_path))

        return {
            "csv": csv_path,
            "tsv": tsv_path,
            "json": json_path,
            "xlsx": xlsx_path,
        }
    return _create_all


@pytest.fixture
def make_csv_glossary(tmp_path):
    """Factory for custom CSV glossary."""
    def _create(terms: dict[str, str], name="custom_glossary.csv"):
        path = tmp_path / name
        lines = ["source,target\n"]
        for s, t in terms.items():
            lines.append(f"{s},{t}\n")
        path.write_text("".join(lines), encoding="utf-8")
        return path
    return _create


@pytest.fixture
def make_tsv_glossary(tmp_path):
    """Factory for custom TSV glossary."""
    def _create(terms: dict[str, str], name="custom_glossary.tsv"):
        path = tmp_path / name
        lines = ["source\ttarget\n"]
        for s, t in terms.items():
            lines.append(f"{s}\t{t}\n")
        path.write_text("".join(lines), encoding="utf-8")
        return path
    return _create


@pytest.fixture
def make_json_glossary(tmp_path):
    """Factory for custom JSON glossary."""
    def _create(terms: dict[str, str], name="custom_glossary.json"):
        path = tmp_path / name
        items = [{"source": s, "target": t} for s, t in terms.items()]
        path.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
        return path
    return _create


BACKEND_DIR = PROJECT_ROOT / "file_translated_app" / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


def _build_opaque_api_app():
    """Build FastAPI app with GAP v2.0.1 native + binary streaming routes and mocked DB/storage."""
    import app.database as db_mod
    from app.routes.download import router as download_router
    from app.routes.gap_a2a import router as gap_a2a_router
    from app.routes.gap_facade import router as gap_facade_router
    from app.routes.gap_graphql import router as gap_graphql_router
    from app.routes.gap_ngc import router as gap_ngc_router
    from app.routes.glossary import binary_router as glossary_binary_router
    from app.routes.segments import binary_router as segments_binary_router
    from app.routes.upload import router as upload_router
    from app.routes.xliff import router as xliff_router
    from fastapi import FastAPI

    test_app = FastAPI()
    # Binary file/streaming endpoints stay under /api (2B Hard Cutover)
    test_app.include_router(upload_router, prefix="/api", tags=["Upload"])
    test_app.include_router(download_router, prefix="/api", tags=["Download"])
    test_app.include_router(xliff_router, prefix="/api", tags=["XLIFF"])
    test_app.include_router(segments_binary_router, prefix="/api", tags=["Segments Binary"])
    test_app.include_router(glossary_binary_router, prefix="/api", tags=["Glossary Binary"])

    # Native GAP v2.0.1 endpoints (GraphQL, A2A v1.0, AG-UI v1.0, NGC, JWKS, Receipts)
    test_app.include_router(gap_ngc_router)
    test_app.include_router(gap_facade_router)
    test_app.include_router(gap_graphql_router)
    test_app.include_router(gap_a2a_router)

    @test_app.get("/api/health")
    async def health():
        llm_ok = await test_app.state.llm_client.health_check()
        db_ok = False
        try:
            await db_mod.db.query("INFO FOR DB;")
            db_ok = True
        except (RuntimeError, ValueError, OSError):
            db_ok = False
        overall = "ok" if (llm_ok and db_ok) else "degraded"
        return {"status": overall}

    pool = MagicMock()
    pool.max_workers = 4
    pool.active_count = 0
    pool.queue_size = 0
    pool.submit = AsyncMock()
    pool.is_active = MagicMock(return_value=False)
    test_app.state.worker_pool = pool

    llm_mock = MagicMock()
    llm_mock.health_check = AsyncMock(return_value=True)
    test_app.state.llm_client = llm_mock
    test_app.state.gap_in_flight_limiter = None
    test_app.state.gap_tasks = {}
    test_app.state.gap_approval_replay_guard = None

    return test_app


@pytest.fixture
def api_client(monkeypatch, tmp_path):
    """FastAPI TestClient fixture with mocked storage, database, and isolated filesystem."""
    import copy

    import app.config as config_mod
    import app.database as db_mod
    import app.storage as storage_mod
    from app.auth import create_access_token
    from app.security import upload_limiter
    from fastapi.testclient import TestClient

    upload_limiter._hits.clear()

    temp_dir = tmp_path / "app_temp"
    output_dir = tmp_path / "app_outputs"
    temp_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(config_mod.settings, "TEMP_DIR", str(temp_dir))

    mock_db = MagicMock()
    sample_user = {
        "id": "user:alice",
        "username": "alice",
        "role": "admin",
        "scope": "admin",
        "is_active": True,
        "is_disabled": False,
        "plan": "free",
        "pages_used_month": 0,
        "pages_limit": 100,
    }
    sample_job = {
        "id": "jobs:test1234",
        "job_id": "test1234",
        "owner_id": "user:alice",
        "filename": "document.docx",
        "file_type": "docx",
        "file_path": "s3://uploads/document.docx",
        "output_path": "s3://outputs/document_vi.docx",
        "xliff_path": "s3://outputs/document.xlf",
        "source_lang": "ja",
        "target_lang": "vi",
        "status": "completed",
        "progress": 100,
        "segments_count": 2,
        "created_at": datetime.now(UTC).isoformat(),
        "updated_at": datetime.now(UTC).isoformat(),
        "domain": "general",
        "export_xliff": True,
        "xliff_version": "2.1",
        "no_translate": False,
    }
    jobs_store: dict[str, dict] = {"jobs:test1234": copy.deepcopy(sample_job)}
    segments_store: list[dict] = [
        {
            "id": "segment_reviews:s0",
            "job_id": "jobs:test1234",
            "index": 0,
            "source": "こんにちは",
            "target": "Xin chào",
            "edited": None,
            "confidence": 0.95,
            "status": "approved",
            "created_at": datetime.now(UTC).isoformat(),
        },
        {
            "id": "segment_reviews:s1",
            "job_id": "jobs:test1234",
            "index": 1,
            "source": "世界",
            "target": "Thế giới",
            "edited": "Thế giới mới",
            "confidence": 0.90,
            "status": "pending",
            "created_at": datetime.now(UTC).isoformat(),
        },
    ]

    async def _query_mock(query_str, params=None):
        params = params or {}
        if query_str.strip() == "INFO FOR DB;":
            return []
        if "FROM revoked_token" in query_str:
            return []
        if "FROM user" in query_str:
            return [copy.deepcopy(sample_user)]
        if query_str.startswith("UPDATE segment_reviews SET edited"):
            matches = {params.get("full_id"), params.get("clean_id")}
            idx = params.get("index")
            for seg in segments_store:
                if seg.get("job_id") in matches and seg.get("index") == idx:
                    seg["edited"] = params.get("edited")
                    seg["status"] = params.get("status", "edited")
                    return [copy.deepcopy(seg)]
            return []
        if query_str.startswith("UPDATE segment_reviews SET status = 'approved'"):
            matches = {params.get("full_id"), params.get("clean_id")}
            thresh = float(params.get("threshold", 0.85))
            updated = []
            for seg in segments_store:
                if (
                    seg.get("job_id") in matches
                    and seg.get("status") == "pending"
                    and float(seg.get("confidence", 0.0)) >= thresh
                ):
                    seg["status"] = "approved"
                    updated.append(copy.deepcopy(seg))
            return updated
        if "FROM segment_reviews" in query_str or "segment_reviews" in query_str:
            matches = {params.get("full_id"), params.get("clean_id"), params.get("job_id")}
            if any(matches):
                return [
                    copy.deepcopy(s)
                    for s in segments_store
                    if s.get("job_id") in matches
                ]
            return copy.deepcopy(segments_store)
        if "FROM jobs" in query_str or "FROM ONLY jobs" in query_str:
            return [copy.deepcopy(j) for j in jobs_store.values()]
        return []

    async def _select_mock(record_id):
        if record_id in jobs_store:
            return copy.deepcopy(jobs_store[record_id])
        clean = str(record_id).split(":", 1)[-1]
        full = f"jobs:{clean}"
        if full in jobs_store:
            return copy.deepcopy(jobs_store[full])
        return None

    async def _create_mock(target, data):
        row = copy.deepcopy(data)
        row["id"] = target
        if str(target).startswith("jobs:"):
            row.setdefault("output_path", "s3://outputs/document_vi.docx")
            row.setdefault("xliff_path", "s3://outputs/document.xlf")
            row["status"] = "completed"
            row["progress"] = 100
            row["segments_count"] = 2
            jobs_store[target] = copy.deepcopy(row)
            now_iso = datetime.now(UTC).isoformat()
            segments_store.extend(
                [
                    {
                        "id": f"segment_reviews:{target}_0",
                        "job_id": target,
                        "index": 0,
                        "source": "Initial sentence.",
                        "target": "Câu ban đầu.",
                        "edited": None,
                        "confidence": 0.96,
                        "status": "pending",
                        "created_at": now_iso,
                    },
                    {
                        "id": f"segment_reviews:{target}_1",
                        "job_id": target,
                        "index": 1,
                        "source": "Second sentence.",
                        "target": "Câu thứ hai.",
                        "edited": None,
                        "confidence": 0.91,
                        "status": "pending",
                        "created_at": now_iso,
                    },
                ]
            )
        return [row]

    mock_db.query = AsyncMock(side_effect=_query_mock)
    mock_db.select = AsyncMock(side_effect=_select_mock)
    mock_db.update = AsyncMock(return_value=sample_job)
    mock_db.create = AsyncMock(side_effect=_create_mock)

    monkeypatch.setattr(db_mod, "db", mock_db)

    def _mock_download(bucket, obj_name, dest_path):
        Path(dest_path).write_bytes(b"Initial sentence.\n")

    mock_storage = MagicMock()
    mock_storage.upload_file = MagicMock(return_value="s3://uploads/document.docx")
    mock_storage.download_file = MagicMock(side_effect=_mock_download)
    mock_storage.parse_s3_uri = MagicMock(return_value=("uploads", "document.docx"))
    mock_storage.get_object_stream = MagicMock(side_effect=lambda *args, **kwargs: iter([b"PK\x03\x04fake docx content"]))
    mock_storage.uploads_bucket = "uploads"
    mock_storage.outputs_bucket = "outputs"
    monkeypatch.setattr(storage_mod, "storage", mock_storage)

    from app.agent import extractor, reconstructor
    monkeypatch.setattr(extractor, "extract_document", lambda *args, **kwargs: [{"text": "こんにちは"}])
    monkeypatch.setattr(
        reconstructor,
        "reconstruct_document",
        lambda ft, src, segs, out, **kw: Path(out).write_bytes(b"PK\x03\x04reconstructed"),
    )
    monkeypatch.setattr(
        reconstructor,
        "reconstruct_plaintext",
        lambda src, segs, out, **kw: Path(out).write_text("Translated plaintext\n", encoding="utf-8"),
    )

    test_app = _build_opaque_api_app()
    token = create_access_token({"sub": "alice", "uid": "user:alice", "scope": "admin", "role": "admin"})

    client = TestClient(test_app)
    client.headers.update({"Authorization": f"Bearer {token}"})
    return client
