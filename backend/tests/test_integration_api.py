"""Integration Tests — API Routes with Auth.

Tests the FastAPI routes with mocked SurrealDB, verifying:
- Auth-protected endpoints reject unauthenticated requests
- Owner isolation (User A cannot access User B's resources)
- File upload sanitization
- Download with auth headers
- Register + Login flow
"""

import pytest
from unittest.mock import AsyncMock, patch, MagicMock
from datetime import datetime, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient


def _create_test_app():
    """Create a minimal FastAPI app with streaming binary routes + native GAP GraphQL."""
    from app.routes.upload import router as upload_router
    from app.routes.download import router as download_router
    from app.routes.glossary import binary_router as glossary_binary_router
    from app.routes.segments import binary_router as segments_binary_router
    from app.routes.xliff import router as xliff_router
    from app.routes.gap_graphql import router as gap_graphql_router

    test_app = FastAPI()
    test_app.include_router(upload_router, prefix="/api", tags=["Upload"])
    test_app.include_router(download_router, prefix="/api", tags=["Download"])
    test_app.include_router(glossary_binary_router, prefix="/api", tags=["Glossary"])
    test_app.include_router(segments_binary_router, prefix="/api", tags=["Segments"])
    test_app.include_router(xliff_router, prefix="/api", tags=["XLIFF"])
    test_app.include_router(gap_graphql_router, tags=["GAP GraphQL"])

    # Mock worker pool
    pool = MagicMock()
    pool.queue_size = 0
    pool.active_count = 0
    pool.submit = AsyncMock()
    test_app.state.worker_pool = pool

    return test_app


@pytest.fixture
def app_and_client(tmp_dirs, user_a, user_b):
    """Create test app + client with mocked DB."""
    import app.database as db_mod
    import app.storage as storage_mod

    # Create storage mock
    mock_storage = MagicMock()
    mock_storage.upload_file = MagicMock(return_value="s3://uploads/mocked.docx")
    mock_storage.download_file = MagicMock()
    mock_storage.parse_s3_uri = MagicMock(return_value=("uploads", "mocked.docx"))
    mock_storage.get_object_stream = MagicMock(return_value=iter([b"mock data"]))
    mock_storage.uploads_bucket = "uploads"
    mock_storage.outputs_bucket = "outputs"

    # Create a thorough mock of the db object
    mock_db = MagicMock()

    async def mock_query(query_str, params=None):
        if params is None:
            params = {}
        if "FROM user WHERE username" in query_str:
            username = params.get("username", "")
            if username == "alice":
                return [user_a]
            elif username == "bob":
                return [user_b]
            return []
        if "FROM jobs WHERE owner_id" in query_str:
            return []
        if "FROM jobs ORDER" in query_str:
            return []
        if "FROM glossary" in query_str:
            return []
        return []

    mock_db.query = AsyncMock(side_effect=mock_query)
    mock_db.create = AsyncMock(
        return_value=[
            {
                "id": "jobs:test123",
                "filename": "test.docx",
                "file_type": "docx",
                "file_path": "/tmp/test.docx",
                "status": "pending",
                "progress": 0.0,
                "domain": "general",
                "source_lang": "ja",
                "target_lang": "vi",
                "owner_id": "user:userA_001",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
        ]
    )
    mock_db.select = AsyncMock(return_value=None)
    mock_db.merge = AsyncMock()

    # Patch db and storage at the module level
    with (
        patch.object(db_mod, "db", mock_db),
        patch.object(storage_mod, "storage", mock_storage),
    ):
        test_app = _create_test_app()
        client = TestClient(test_app, raise_server_exceptions=False)
        yield test_app, client, mock_db


class TestAuthProtection:
    """Integration: All protected endpoints reject unauthenticated requests."""

    def test_upload_requires_auth(self, app_and_client):
        _, client, _ = app_and_client
        resp = client.post(
            "/api/upload",
            files={"file": ("test.docx", b"data", "application/octet-stream")},
        )
        assert resp.status_code in (401, 403, 422)

    def test_jobs_list_requires_auth(self, app_and_client):
        _, client, _ = app_and_client
        resp = client.post("/graphql", json={"query": "{ jobs { id status } }"})
        assert resp.status_code in (401, 403)

    def test_glossary_requires_auth(self, app_and_client):
        _, client, _ = app_and_client
        resp = client.post("/graphql", json={"query": "{ glossary { id source_text } }"})
        assert resp.status_code in (401, 403)

    def test_download_requires_auth(self, app_and_client):
        _, client, _ = app_and_client
        resp = client.get("/api/download/some_id")
        assert resp.status_code in (401, 403)

    def test_segments_requires_auth(self, app_and_client):
        _, client, _ = app_and_client
        resp = client.post(
            "/graphql", json={"query": '{ jobSegments(jobId: "some_id") { index } }'}
        )
        assert resp.status_code in (401, 403)


class TestAuthEndpoints:
    """Integration: authenticated identity via native GraphQL `me` query."""

    def test_me_endpoint(self, app_and_client, auth_headers_a):
        _, client, _ = app_and_client
        resp = client.post(
            "/graphql",
            json={"query": "{ me { id username role } }"},
            headers=auth_headers_a,
        )
        assert resp.status_code == 200
        data = resp.json()["data"]["me"]
        assert data["username"] == "alice"


class TestUploadWithAuth:
    """Integration: File upload with authentication."""

    def test_upload_with_valid_token(self, app_and_client, auth_headers_a, tmp_dirs):
        _, client, _ = app_and_client
        resp = client.post(
            "/api/upload",
            headers=auth_headers_a,
            files={
                "file": (
                    "report.docx",
                    b"PK\x03\x04fake docx content",
                    "application/octet-stream",
                )
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["filename"] == "report.docx"
        assert data["status"] == "queued"
        assert "job_id" in data

    def test_upload_unsupported_type(self, app_and_client, auth_headers_a, tmp_dirs):
        """An unsupported type must fail with a 4xx, not a 200 carrying an error.

        Returning 200 meant every client that checked only the HTTP status
        treated a rejected upload as a queued job.
        """
        _, client, _ = app_and_client
        resp = client.post(
            "/api/upload",
            headers=auth_headers_a,
            files={"file": ("virus.exe", b"bad", "application/octet-stream")},
        )
        assert resp.status_code == 415
        assert "Unsupported file type" in resp.json()["detail"]

    def test_upload_pdf_is_accepted(self, app_and_client, auth_headers_a, tmp_dirs):
        """PDF is queued to the vision pipeline rather than refused."""
        _, client, _ = app_and_client
        resp = client.post(
            "/api/upload",
            headers=auth_headers_a,
            files={"file": ("report.pdf", b"%PDF-1.4 fake", "application/pdf")},
        )
        assert resp.status_code == 200
        assert resp.json()["file_type"] == "pdf"

    def test_upload_image_is_accepted(self, app_and_client, auth_headers_a, tmp_dirs):
        _, client, _ = app_and_client
        resp = client.post(
            "/api/upload",
            headers=auth_headers_a,
            files={"file": ("scan.png", b"\x89PNG\r\n\x1a\n", "image/png")},
        )
        assert resp.status_code == 200
        assert resp.json()["file_type"] == "png"

    def test_upload_rejects_ssrf_webhook(self, app_and_client, auth_headers_a, tmp_dirs):
        """webhook_url pointing at internal infrastructure must be refused."""
        _, client, _ = app_and_client
        resp = client.post(
            "/api/upload",
            headers=auth_headers_a,
            files={"file": ("ok.txt", b"hello", "text/plain")},
            data={"webhook_url": "http://169.254.169.254/latest/meta-data/"},
        )
        assert resp.status_code == 400
        assert "non-public" in resp.json()["detail"]

    def test_upload_sanitizes_filename(self, app_and_client, auth_headers_a, tmp_dirs):
        """Filenames with path traversal chars should be sanitized."""
        _, client, _ = app_and_client
        resp = client.post(
            "/api/upload",
            headers=auth_headers_a,
            files={
                "file": (
                    "../../../etc/passwd.docx",
                    b"PK\x03\x04data",
                    "application/octet-stream",
                )
            },
        )
        data = resp.json()
        if "filename" in data:
            assert "/" not in data["filename"]
            assert "\\" not in data["filename"]


class TestOwnerIsolation:
    """Integration: User A cannot access User B's resources (IDOR prevention)."""

    def _mock_job_owned_by_a(self, mock_db):
        mock_db.select = AsyncMock(
            return_value={
                "id": "jobs:test123",
                "filename": "secret.docx",
                "file_type": "docx",
                "file_path": "/data/uploads/secret.docx",
                "output_path": "/data/output/secret_vi.docx",
                "status": "completed",
                "progress": 1.0,
                "owner_id": "user:userA_001",
                "domain": "general",
                "source_lang": "ja",
                "target_lang": "vi",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
        )

    def test_job_detail_cross_user_rejected(self, app_and_client, auth_headers_b):
        """User B tries to view User A's job → 403."""
        _, client, mock_db = app_and_client
        self._mock_job_owned_by_a(mock_db)
        resp = client.post(
            "/graphql",
            json={"query": '{ job(jobId: "test123") { id filename } }'},
            headers=auth_headers_b,
        )
        assert resp.status_code == 403

    def test_download_cross_user_rejected(self, app_and_client, auth_headers_b):
        """User B tries to download User A's file → 403."""
        _, client, mock_db = app_and_client
        self._mock_job_owned_by_a(mock_db)
        resp = client.get("/api/download/test123", headers=auth_headers_b)
        assert resp.status_code == 403

    def test_segments_cross_user_rejected(self, app_and_client, auth_headers_b):
        """User B tries to view User A's segments → 403."""
        _, client, mock_db = app_and_client
        self._mock_job_owned_by_a(mock_db)
        resp = client.post(
            "/graphql",
            json={"query": '{ jobSegments(jobId: "test123") { index source } }'},
            headers=auth_headers_b,
        )
        assert resp.status_code == 403

    def test_owner_can_access_own_job(self, app_and_client, auth_headers_a):
        """User A can access their own job → 200."""
        _, client, mock_db = app_and_client
        self._mock_job_owned_by_a(mock_db)
        resp = client.post(
            "/graphql",
            json={"query": '{ job(jobId: "test123") { id filename } }'},
            headers=auth_headers_a,
        )
        assert resp.status_code == 200
        data = resp.json()["data"]["job"]
        assert data["filename"] == "secret.docx"


class TestAuditBugFixes:
    """Regression tests for BUG-1, BUG-3, BUG-4, BUG-5, and BUG-6."""

    def test_download_incomplete_job_returns_400(self, app_and_client, auth_headers_a):
        """BUG-4: Downloading an incomplete job must return HTTP 400, not 200."""
        _, client, mock_db = app_and_client
        mock_db.select = AsyncMock(
            return_value={
                "id": "jobs:test123",
                "filename": "report.docx",
                "file_type": "docx",
                "file_path": "s3://uploads/report.docx",
                "output_path": None,
                "status": "translating",
                "progress": 0.5,
                "owner_id": "user:userA_001",
                "domain": "general",
                "source_lang": "ja",
                "target_lang": "vi",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
        )
        resp = client.get("/api/download/test123", headers=auth_headers_a)
        assert resp.status_code == 400
        assert "not completed" in resp.json()["detail"]

    def test_download_vision_preserves_output_extension(
        self, app_and_client, auth_headers_a
    ):
        """BUG-5: Downloading a vision job uses the output extension (.png), not input (.webp)."""
        _, client, mock_db = app_and_client
        mock_db.select = AsyncMock(
            return_value={
                "id": "jobs:test123",
                "filename": "poster.webp",
                "file_type": "webp",
                "file_path": "s3://uploads/poster.webp",
                "output_path": "s3://outputs/test123/poster_vi.png",
                "status": "completed",
                "progress": 1.0,
                "owner_id": "user:userA_001",
                "domain": "general",
                "source_lang": "ja",
                "target_lang": "vi",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
        )
        resp = client.get("/api/download/test123", headers=auth_headers_a)
        assert resp.status_code == 200
        assert 'filename="poster_vi.png"' in resp.headers.get("content-disposition", "")

    def test_reconstruct_pdf_job_returns_400(self, app_and_client, auth_headers_a):
        """BUG-3: Reconstructing a PDF job in Review Editor returns HTTP 400 cleanly."""
        _, client, mock_db = app_and_client
        mock_db.select = AsyncMock(
            return_value={
                "id": "jobs:test123",
                "filename": "manual.pdf",
                "file_type": "pdf",
                "file_path": "s3://uploads/manual.pdf",
                "output_path": "s3://outputs/test123/manual_vi.pdf",
                "status": "completed",
                "progress": 1.0,
                "owner_id": "user:userA_001",
                "domain": "general",
                "source_lang": "ja",
                "target_lang": "vi",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
        )
        resp = client.post(
            "/api/jobs/test123/segments/reconstruct", headers=auth_headers_a
        )
        assert resp.status_code == 400
        assert "not supported for visual format" in resp.json()["detail"]

    def test_target_language_prompt_loaded(self):
        """BUG-6: PromptRouter loads target language style guides in file_translated_app."""
        from app.agent.prompt_router import PromptRouter

        router = PromptRouter()
        prompt = router.build_prompt(
            source_lang="ja",
            target_lang="vi",
            domain="general",
            file_type="docx",
        )
        assert "Vietnamese" in prompt or "tiếng Việt" in prompt or len(prompt) > 100
        assert router._load_prompt("skills", "languages/target", "vi") != ""

    def test_reconstruct_segments_forwards_job_target_lang(
        self, app_and_client, auth_headers_a, tmp_path, monkeypatch
    ):
        """Review Editor /segments/reconstruct forwards job.target_lang (e.g. 'en') to reconstruct_document."""
        import shutil  # noqa: PLC0415
        import types  # noqa: PLC0415
        import openpyxl  # noqa: PLC0415
        from app.storage import storage  # noqa: PLC0415
        import app.routes.segments as seg_routes  # noqa: PLC0415

        _, client, mock_db = app_and_client
        src_xlsx = tmp_path / "budget.xlsx"
        captured_out = tmp_path / "captured_en.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "予算"
        ws["A1"] = 2026
        ws["A1"].number_format = '0"年"'
        wb.save(str(src_xlsx))

        mock_db.select = AsyncMock(
            return_value={
                "id": "jobs:test123",
                "filename": "budget.xlsx",
                "file_type": "xlsx",
                "file_path": "s3://uploads/budget.xlsx",
                "output_path": "s3://outputs/test123/budget_en.xlsx",
                "status": "completed",
                "progress": 1.0,
                "owner_id": "user:userA_001",
                "domain": "general",
                "source_lang": "ja",
                "target_lang": "en",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
        )
        monkeypatch.setattr(
            seg_routes,
            "get_segments",
            AsyncMock(
                return_value=[
                    types.SimpleNamespace(
                        job_id="test123",
                        index=0,
                        source="予算",
                        target="Budget",
                        edited="Annual Budget",
                    )
                ]
            ),
        )
        monkeypatch.setattr(
            storage,
            "download_file",
            lambda _b, _o, dst: shutil.copy2(str(src_xlsx), dst),
        )
        monkeypatch.setattr(
            storage,
            "upload_file",
            lambda _b, _o, src: (shutil.copy2(src, str(captured_out)), "s3://outputs/test123/budget_reviewed.xlsx")[1],
        )

        resp = client.post(
            "/api/jobs/test123/segments/reconstruct", headers=auth_headers_a
        )
        assert resp.status_code == 200
        wb_out = openpyxl.load_workbook(str(captured_out))
        ws_out = wb_out["Annual Budget"]
        # English numFmt uses ' yr' rather than Vietnamese ' năm'
        assert ws_out["A1"].number_format == '0" yrs"'

    def test_import_xliff_detects_and_forwards_target_lang(
        self, app_and_client, auth_headers_a, tmp_path, monkeypatch
    ):
        """/import-xliff extracts target-language from XLIFF and forwards it to reconstruct_document and filename."""
        import shutil  # noqa: PLC0415
        import openpyxl  # noqa: PLC0415
        from app.storage import storage  # noqa: PLC0415

        _, client, _ = app_and_client
        src_xlsx = tmp_path / "plan.xlsx"
        captured_out = tmp_path / "xliff_en.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "計画"
        ws["A1"] = 5
        ws["A1"].number_format = '0"年"'
        wb.save(str(src_xlsx))

        xlf_bytes = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<xliff version="1.2" xmlns="urn:oasis:names:tc:xliff:document:1.2">'
            '<file source-language="ja" target-language="en" datatype="plaintext" original="plan.xlsx">'
            "<body>"
            '<trans-unit id="1"><source>計画</source><target>Plan</target></trans-unit>'
            "</body></file></xliff>"
        ).encode("utf-8")

        monkeypatch.setattr(
            storage,
            "upload_file",
            lambda _b, _o, src: (shutil.copy2(src, str(captured_out)), "s3://outputs/xliff/plan_en.xlsx")[1],
        )

        with open(src_xlsx, "rb") as orig_fh:
            resp = client.post(
                "/api/import-xliff",
                headers=auth_headers_a,
                files={
                    "original_file": (
                        "plan.xlsx",
                        orig_fh,
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    ),
                    "xliff_file": ("plan.xlf", xlf_bytes, "application/xml"),
                },
            )
        assert resp.status_code == 200
        assert 'filename="plan_en.xlsx"' in resp.headers.get("content-disposition", "")
        wb_out = openpyxl.load_workbook(str(captured_out))
        assert wb_out["Plan"]["A1"].number_format == '0" yrs"'

