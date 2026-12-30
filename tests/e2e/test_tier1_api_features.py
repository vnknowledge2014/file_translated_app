"""Tier 1: Comprehensive Feature Coverage for Web Application Native GAP v2.0.1 & Binary Endpoints.

Exercises public and authenticated endpoints as an end-user client under 2B Hard Cutover:
- Health and status: GET /api/health (strict W-H6 `{"status": ...}` only)
- Metadata via GraphQL: `languages`, `domains`, `modelRoutes` (retired REST -> 404)
- Job lifecycle & upload: POST /api/upload, GraphQL `jobs`, `job`, `jobSegments`, `updateSegment`, `approveAllSegments` (retired REST -> 404), POST /api/jobs/{id}/segments/reconstruct
- XLIFF interchange: GET /api/download/{id}?xliff=true, POST /api/jobs/{id}/xliff, GET /api/download/{id}
"""

from __future__ import annotations

import copy
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parents[2] / "file_translated_app" / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


def _build_opaque_api_app():
    """Build FastAPI app with GAP v2.0.1 native + binary routes and mocked DB/storage."""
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

    test_app = FastAPI()
    test_app.include_router(upload_router, prefix="/api", tags=["Upload"])
    test_app.include_router(download_router, prefix="/api", tags=["Download"])
    test_app.include_router(xliff_router, prefix="/api", tags=["XLIFF"])
    test_app.include_router(segments_binary_router, prefix="/api", tags=["Segments Binary"])
    test_app.include_router(glossary_binary_router, prefix="/api", tags=["Glossary Binary"])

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
    import app.config as config_mod
    import app.database as db_mod
    import app.storage as storage_mod
    from app.auth import create_access_token
    from app.security import upload_limiter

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
    admin_user = {
        "id": "user:admin",
        "username": "admin",
        "role": "superadmin",
        "scope": "admin",
        "is_active": True,
        "is_disabled": False,
        "plan": "enterprise",
        "pages_used_month": 0,
        "pages_limit": 100000,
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
    sample_segments = [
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
            uid = params.get("uid")
            uname = params.get("username")
            if uid == "user:admin" or uname == "admin":
                return [copy.deepcopy(admin_user)]
            return [copy.deepcopy(sample_user)]
        if query_str.startswith("UPDATE segment_reviews SET edited"):
            idx = params.get("index")
            for seg in sample_segments:
                if seg.get("index") == idx:
                    seg["edited"] = params.get("edited")
                    seg["status"] = params.get("status", "edited")
                    return [copy.deepcopy(seg)]
            return []
        if query_str.startswith("UPDATE segment_reviews SET status = 'approved'"):
            thresh = float(params.get("threshold", 0.85))
            updated = []
            for seg in sample_segments:
                if seg.get("status") == "pending" and float(seg.get("confidence", 0.0)) >= thresh:
                    seg["status"] = "approved"
                    updated.append(copy.deepcopy(seg))
            return updated
        if "FROM jobs" in query_str or "FROM ONLY jobs" in query_str:
            return [copy.deepcopy(sample_job)]
        if "segment_reviews" in query_str:
            return copy.deepcopy(sample_segments)
        return []

    mock_db.query = AsyncMock(side_effect=_query_mock)
    mock_db.select = AsyncMock(return_value=copy.deepcopy(sample_job))
    mock_db.update = AsyncMock(return_value=copy.deepcopy(sample_job))
    mock_db.create = AsyncMock(return_value=[{"id": "jobs:new123"}])

    monkeypatch.setattr(db_mod, "db", mock_db)

    mock_storage = MagicMock()
    mock_storage.upload_file = MagicMock(return_value="s3://uploads/document.docx")
    mock_storage.download_file = MagicMock(
        side_effect=lambda b, o, dest: Path(dest).write_bytes(b"PK\x03\x04fake docx content")
    )
    mock_storage.parse_s3_uri = MagicMock(return_value=("uploads", "document.docx"))
    mock_storage.get_object_stream = MagicMock(return_value=iter([b"PK\x03\x04fake docx content"]))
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

    test_app = _build_opaque_api_app()
    client = TestClient(test_app)

    token_alice = create_access_token({"sub": "alice", "role": "admin", "uid": "user:alice"})
    headers_alice = {"Authorization": f"Bearer {token_alice}"}

    token_admin = create_access_token({"sub": "admin", "role": "superadmin", "uid": "user:admin"})
    headers_admin = {"Authorization": f"Bearer {token_admin}"}

    return {
        "client": client,
        "auth_headers": headers_alice,
        "admin_headers": headers_admin,
        "mock_db": mock_db,
    }


class TestTier1PublicAndMetaEndpoints:
    """Feature 12: Public health (W-H6), metadata via GraphQL, and 2B REST retirement."""

    def test_api_health_endpoint_public_access(self, api_client):
        client = api_client["client"]
        res = client.get("/api/health")
        assert res.status_code == 200
        data = res.json()
        assert data == {"status": "ok"}

    def test_api_health_strips_internal_topology(self, api_client):
        """W-H6: /api/health must not leak internal model, llm, database, or worker topology."""
        client = api_client["client"]
        res = client.get("/api/health")
        data = res.json()
        assert list(data.keys()) == ["status"]
        for forbidden in ("model", "workers", "llm", "llm_backend", "database"):
            assert forbidden not in data

    def test_api_languages_endpoint(self, api_client):
        client = api_client["client"]
        assert client.get("/api/languages").status_code == 404

        res = client.post(
            "/graphql",
            json={"query": "{ languages { source target languages { code name } } }"},
        )
        assert res.status_code == 200
        data = res.json()["data"]["languages"]
        lang_list = data["languages"]
        assert isinstance(lang_list, list)
        assert len(lang_list) >= 10
        codes = [item["code"] for item in lang_list]
        assert "auto" in codes
        assert "ja" in codes
        assert "vi" in codes
        assert "en" in codes

    def test_api_domains_endpoint(self, api_client):
        client = api_client["client"]
        assert client.get("/api/domains").status_code == 404

        res = client.post(
            "/graphql",
            json={"query": "{ domains { code name } }"},
        )
        assert res.status_code == 200
        dom_list = res.json()["data"]["domains"]
        codes = [d["code"] for d in dom_list]
        assert "general" in codes
        assert "it" in codes
        assert "legal" in codes
        assert "medical" in codes

    def test_api_model_routes_accessible(self, api_client):
        client = api_client["client"]
        assert client.get("/api/model-routes", headers=api_client["admin_headers"]).status_code == 404
        assert client.post("/graphql", json={"query": "{ modelRoutes }"}).status_code == 401

        res = client.post(
            "/graphql",
            json={"query": "{ modelRoutes }"},
            headers=api_client["auth_headers"],
        )
        assert res.status_code == 200
        data = res.json()["data"]["modelRoutes"]
        assert isinstance(data, dict)


class TestTier1JobAndUploadEndpoints:
    """Feature 12: Job management, upload, download, and segments."""

    def test_api_upload_unauthenticated_rejected(self, api_client):
        client = api_client["client"]
        file_payload = ("test.docx", b"PK\x03\x04fake content", "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
        res = client.post("/api/upload", files={"file": file_payload})
        assert res.status_code in (401, 403)

    def test_api_upload_authenticated_success(self, api_client, make_docx_file):
        client = api_client["client"]
        real_docx = make_docx_file("valid.docx")
        with open(real_docx, "rb") as f:
            docx_bytes = f.read()

        file_payload = ("valid.docx", docx_bytes, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
        res = client.post(
            "/api/upload",
            files={"file": file_payload},
            data={"target_lang": "vi", "source_lang": "en", "domain": "general"},
            headers=api_client["auth_headers"],
        )
        assert res.status_code == 200
        data = res.json()
        assert "job_id" in data or "id" in data

    def test_api_jobs_list_authenticated(self, api_client):
        client = api_client["client"]
        assert client.get("/api/jobs", headers=api_client["auth_headers"]).status_code == 404

        res = client.post(
            "/graphql",
            json={"query": "{ jobs { id status filename } }"},
            headers=api_client["auth_headers"],
        )
        assert res.status_code == 200
        data = res.json()["data"]["jobs"]
        assert isinstance(data, list)
        assert len(data) > 0
        assert data[0]["id"] == "jobs:test1234"

    def test_api_get_job_by_id(self, api_client):
        client = api_client["client"]
        assert client.get("/api/jobs/test1234", headers=api_client["auth_headers"]).status_code == 404

        res = client.post(
            "/graphql",
            json={"query": '{ job(jobId: "test1234") { id status filename } }'},
            headers=api_client["auth_headers"],
        )
        assert res.status_code == 200
        data = res.json()["data"]["job"]
        assert data["id"] == "jobs:test1234"
        assert data["status"] == "completed"

    def test_api_get_job_segments(self, api_client):
        client = api_client["client"]
        assert (
            client.get("/api/jobs/test1234/segments", headers=api_client["auth_headers"]).status_code
            == 404
        )

        res = client.post(
            "/graphql",
            json={"query": '{ jobSegments(jobId: "test1234") { index source target edited status } }'},
            headers=api_client["auth_headers"],
        )
        assert res.status_code == 200
        segments = res.json()["data"]["jobSegments"]
        assert len(segments) == 2
        assert segments[0]["source"] == "こんにちは"

    def test_api_update_segment(self, api_client):
        client = api_client["client"]
        assert (
            client.put(
                "/api/jobs/test1234/segments/1",
                json={"edited": "Thế giới mới"},
                headers=api_client["auth_headers"],
            ).status_code
            == 404
        )

        res = client.post(
            "/graphql",
            json={
                "query": (
                    'mutation { updateSegment(jobId: "test1234", index: 1, '
                    'translated: "Thế giới mới") { index edited status } }'
                )
            },
            headers=api_client["auth_headers"],
        )
        assert res.status_code == 200
        seg = res.json()["data"]["updateSegment"]
        assert seg["edited"] == "Thế giới mới"
        assert seg["status"] == "edited"

    def test_api_approve_all_segments(self, api_client):
        client = api_client["client"]
        assert (
            client.post(
                "/api/jobs/test1234/segments/approve-all",
                headers=api_client["auth_headers"],
            ).status_code
            == 404
        )

        res = client.post(
            "/graphql",
            json={"query": 'mutation { approveAllSegments(jobId: "test1234") { ok approved } }'},
            headers=api_client["auth_headers"],
        )
        assert res.status_code == 200
        payload = res.json()["data"]["approveAllSegments"]
        assert payload["ok"] is True
        assert payload["approved"] >= 0

    def test_api_reconstruct_job(self, api_client):
        client = api_client["client"]
        res = client.post(
            "/api/jobs/test1234/segments/reconstruct",
            headers=api_client["auth_headers"],
        )
        assert res.status_code == 200


class TestTier1XliffEndpoints:
    """Feature 12: Web API XLIFF interchange endpoints."""

    def test_api_export_job_xliff_via_download(self, api_client):
        client = api_client["client"]
        res = client.get(
            "/api/download/test1234?xliff=true",
            headers=api_client["auth_headers"],
        )
        assert res.status_code == 200

    def test_api_reimport_job_xliff(self, api_client, monkeypatch):
        from app.routes import xliff as xliff_mod
        monkeypatch.setattr(xliff_mod, "extract_document", lambda *args, **kwargs: [{"text": "hello"}])
        monkeypatch.setattr(xliff_mod, "import_xliff", lambda *args, **kwargs: [{"source": "hello", "target": "xin chao"}])
        monkeypatch.setattr(xliff_mod, "reconstruct_document", lambda *args, **kwargs: None)

        client = api_client["client"]
        xliff_bytes = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<xliff xmlns="urn:oasis:names:tc:xliff:document:2.1" version="2.1" srcLang="ja" trgLang="vi">'
            b'<file id="f1"><unit id="u1"><segment><source>hello</source>'
            b'<target>xin chao</target></segment></unit></file></xliff>'
        )
        res = client.post(
            "/api/jobs/test1234/xliff",
            files={"file": ("reviewed.xlf", xliff_bytes, "application/x-xliff+xml")},
            headers=api_client["auth_headers"],
        )
        assert res.status_code == 200

    def test_api_download_unauthenticated_rejected(self, api_client):
        client = api_client["client"]
        res = client.get("/api/download/test1234")
        assert res.status_code in (401, 403)

    def test_api_download_authenticated_success(self, api_client):
        client = api_client["client"]
        res = client.get("/api/download/test1234", headers=api_client["auth_headers"])
        assert res.status_code == 200
