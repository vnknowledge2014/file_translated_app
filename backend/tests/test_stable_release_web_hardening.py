"""Regression tests for Stable Release Web Backend, Storage, Worker & Auth Hardening.

Covers audit findings:
  - [C-05] RFC 5987 Content-Disposition helper & filename sanitization
  - [C-02] & [H-03] Standalone /api/import-xliff & per-job /api/upload/{job_id}/xliff
  - [C-03] WorkerPool.resize() dynamic scaling & Admin PUT /api/admin/system/config
  - [C-04] MinIO dual-prefix delete_job_outputs & Admin DELETE /api/admin/jobs/{id}
  - [H-05] retry_job rate limit, monthly quota enforcement & persisted config flags
  - [M-02] Upload magic-byte signature validation
  - [M-05] HTTP 404 on missing jobs (/jobs/{id}, /attempts, /segments) & ID normalization
  - [M-06] Wallet challenge nonce Redis store + graceful in-memory fallback
"""

from __future__ import annotations

import asyncio
import io
import os
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import unquote

import docx
import pytest
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient

from app.agent.xliff import export_xliff
from app.auth import get_current_user
from app.config import settings
from app.database import JobRecord
from app.utils.http_headers import build_content_disposition, sanitize_filename
from app.worker import JobItem, WorkerPool

USER_A = {
    "id": "user:alice",
    "username": "alice",
    "role": "user",
    "plan": "free",
    "pages_used_month": 0,
    "pages_limit": 100,
    "is_active": True,
}

USER_B = {
    "id": "user:bob",
    "username": "bob",
    "role": "user",
    "plan": "free",
    "pages_used_month": 0,
    "pages_limit": 100,
    "is_active": True,
}

SUPERADMIN_USER = {
    "id": "user:rootadmin",
    "username": "rootadmin",
    "role": "superadmin",
    "plan": "enterprise",
    "pages_used_month": 0,
    "pages_limit": 10000,
    "is_active": True,
}


def _make_docx_bytes(paragraph_text: str = "設計書サンプル") -> bytes:
    doc = docx.Document()
    doc.add_paragraph(paragraph_text)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _make_reviewed_xliff(
    source_text: str = "設計書サンプル",
    target_text: str = "Tài liệu thiết kế mẫu",
    source_lang: str = "ja",
    target_lang: str = "vi",
    version: str = "2.1",
) -> bytes:
    segs = [{"text": source_text, "translated_text": target_text}]
    with tempfile.NamedTemporaryFile(suffix=".xlf", delete=False) as tf:
        out_path = tf.name
    try:
        export_xliff(
            segs,
            "sample.docx",
            "docx",
            out_path,
            source_lang=source_lang,
            target_lang=target_lang,
            version=version,
        )
        with open(out_path, "rb") as fh:
            return fh.read()
    finally:
        if os.path.exists(out_path):
            os.remove(out_path)


def _build_test_app(current_user: dict = USER_A) -> FastAPI:
    from app.routes.download import router as download_router
    from app.routes.glossary import binary_router as glossary_binary_router
    from app.routes.segments import binary_router as segments_binary_router
    from app.routes.upload import router as upload_router
    from app.routes.xliff import router as xliff_router
    from app.routes.gap_graphql import router as gap_graphql_router

    app = FastAPI()
    app.include_router(upload_router, prefix="/api")
    app.include_router(download_router, prefix="/api")
    app.include_router(segments_binary_router, prefix="/api")
    app.include_router(xliff_router, prefix="/api")
    app.include_router(glossary_binary_router, prefix="/api")
    app.include_router(gap_graphql_router)
    app.dependency_overrides[get_current_user] = lambda: dict(current_user)

    pool = MagicMock()
    pool.submit = AsyncMock()
    pool.resize = AsyncMock()
    pool.max_workers = 1
    pool.queue_size = 0
    pool.active_count = 0
    pool._active_jobs = set()
    app.state.worker_pool = pool
    return app


# ══════════════════════════════════════════════════════════════════════════════
#  1. [C-05] RFC 5987 Content-Disposition & Header Injection Hardening
# ══════════════════════════════════════════════════════════════════════════════


class TestContentDispositionRFC5987:
    def test_ascii_filename_preserves_legacy_format(self):
        cd = build_content_disposition("poster_vi.png")
        assert cd == 'attachment; filename="poster_vi.png"'
        cd.encode("latin-1")

    @pytest.mark.parametrize(
        "unicode_name",
        [
            "【基本設計書】画面設計_vi.xlsx",
            "Báo_cáo_tài_chính_vi.docx",
            "기획서_번역본_ko.pptx",
        ],
    )
    def test_unicode_filenames_are_latin1_safe_with_rfc5987(self, unicode_name: str):
        cd = build_content_disposition(unicode_name)
        # Starlette encodes response headers using latin-1; this must NEVER raise
        cd.encode("latin-1")
        assert "filename*=" in cd
        assert "UTF-8''" in cd
        encoded_part = cd.split("UTF-8''", 1)[1]
        assert unquote(encoded_part) == unicode_name

    def test_crlf_and_quote_injection_neutralized(self):
        malicious = 'evil"\r\nX-Injected: 1.pdf'
        cleaned = sanitize_filename(malicious)
        assert "\r" not in cleaned
        assert "\n" not in cleaned
        assert '"' not in cleaned

        cd = build_content_disposition(malicious)
        assert "\r" not in cd
        assert "\n" not in cd
        assert cd.count('"') == 2

    def test_path_traversal_and_empty_fallbacks(self):
        assert sanitize_filename("../../../etc/passwd.docx") == "passwd.docx"
        assert sanitize_filename("") == "document"
        assert sanitize_filename("..") == "document"
        assert sanitize_filename("\x00\x07\x1f") == "document"

    def test_live_starlette_streaming_response_with_japanese_and_vietnamese_names(self):
        app = _build_test_app()

        @app.get("/_raw_stream")
        async def _raw_stream():
            return StreamingResponse(
                iter([b"hello world"]),
                media_type="application/octet-stream",
                headers={
                    "Content-Disposition": build_content_disposition(
                        "【基本設計書】Báo_cáo_vi.xlsx"
                    )
                },
            )

        fake_job = JobRecord(
            id="jobs:jp1",
            owner_id=USER_A["id"],
            filename="【基本設計書】画面設計.xlsx",
            file_type="xlsx",
            file_path="s3://uploads/in.xlsx",
            output_path="s3://outputs/jobs:jp1/out.xlsx",
            xliff_path="s3://outputs/jobs:jp1/out.xlf",
            status="completed",
            target_lang="vi",
        )

        with (
            patch("app.routes.download.get_job", AsyncMock(return_value=fake_job)),
            patch(
                "app.routes.download.storage.parse_s3_uri",
                return_value=("outputs", "jobs:jp1/out.xlsx"),
            ),
            patch(
                "app.routes.download.storage.get_object_stream",
                side_effect=lambda *_: iter([b"xlsx-bytes"]),
            ),
        ):
            client = TestClient(app)
            r_raw = client.get("/_raw_stream")
            assert r_raw.status_code == 200
            assert "UTF-8''" in r_raw.headers["content-disposition"]

            r_doc = client.get("/api/download/jp1")
            assert r_doc.status_code == 200
            assert (
                unquote(r_doc.headers["content-disposition"].split("UTF-8''", 1)[1])
                == "【基本設計書】画面設計_vi.xlsx"
            )

            r_xlf = client.get("/api/download/jp1?xliff=true")
            assert r_xlf.status_code == 200
            assert (
                unquote(r_xlf.headers["content-disposition"].split("UTF-8''", 1)[1])
                == "【基本設計書】画面設計_vi.xlf"
            )


# ══════════════════════════════════════════════════════════════════════════════
#  2. [C-02] & [H-03] Standalone & Per-Job XLIFF Import Flows
# ══════════════════════════════════════════════════════════════════════════════


class TestXliffImportHardening:
    def test_import_xliff_oversized_rejected_with_413(self, monkeypatch, tmp_path):
        import app.security as sec

        sec.upload_limiter._hits.clear()
        monkeypatch.setattr(settings, "TEMP_DIR", str(tmp_path))
        monkeypatch.setattr(settings, "MAX_FILE_SIZE", 1024)

        client = TestClient(_build_test_app())
        resp = client.post(
            "/api/import-xliff",
            files={
                "original_file": ("big.txt", b"a" * 4096, "text/plain"),
                "xliff_file": ("big.xlf", _make_reviewed_xliff(), "application/xml"),
            },
        )
        assert resp.status_code == 413

    def test_import_xliff_visual_and_invalid_formats_return_400_not_200(
        self, monkeypatch, tmp_path
    ):
        import app.security as sec

        sec.upload_limiter._hits.clear()
        monkeypatch.setattr(settings, "TEMP_DIR", str(tmp_path))

        client = TestClient(_build_test_app())

        # Visual PDF format must return HTTP 400, not HTTP 200 {"error": ...}
        r_pdf = client.post(
            "/api/import-xliff",
            files={
                "original_file": ("scan.pdf", b"%PDF-1.4 fake", "application/pdf"),
                "xliff_file": ("scan.xlf", _make_reviewed_xliff(), "application/xml"),
            },
        )
        assert r_pdf.status_code == 400
        assert "detail" in r_pdf.json()

        # Spoofed .docx (non-ZIP bytes) must return HTTP 400
        r_spoof = client.post(
            "/api/import-xliff",
            files={
                "original_file": (
                    "spoof.docx",
                    b"MZ\x90\x00not-a-zip",
                    "application/octet-stream",
                ),
                "xliff_file": ("spoof.xlf", _make_reviewed_xliff(), "application/xml"),
            },
        )
        assert r_spoof.status_code == 400

    def test_import_xliff_valid_docx_with_unicode_filename(self, monkeypatch, tmp_path):
        import app.security as sec

        sec.upload_limiter._hits.clear()
        monkeypatch.setattr(settings, "TEMP_DIR", str(tmp_path))

        docx_bytes = _make_docx_bytes("設計書サンプル")
        xliff_bytes = _make_reviewed_xliff(
            source_text="設計書サンプル",
            target_text="Bản thiết kế mẫu đã duyệt",
            source_lang="ja",
            target_lang="vi",
        )

        stored_blobs: dict[str, bytes] = {}

        def _fake_upload(bucket: str, obj_name: str, file_path: str) -> str:
            with open(file_path, "rb") as fh:
                stored_blobs[obj_name] = fh.read()
            return f"s3://{bucket}/{obj_name}"

        def _fake_stream(bucket: str, obj_name: str):
            return iter([stored_blobs[obj_name]])

        with (
            patch("app.storage.storage.upload_file", side_effect=_fake_upload),
            patch("app.storage.storage.get_object_stream", side_effect=_fake_stream),
        ):
            client = TestClient(_build_test_app())
            resp = client.post(
                "/api/import-xliff",
                files={
                    "original_file": (
                        "【基本設計書】仕様.docx",
                        docx_bytes,
                        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    ),
                    "xliff_file": ("reviewed.xlf", xliff_bytes, "application/xml"),
                },
            )

        assert resp.status_code == 200
        cd = resp.headers["content-disposition"]
        assert unquote(cd.split("UTF-8''", 1)[1]) == "【基本設計書】仕様_vi.docx"

        reconstructed_doc = docx.Document(io.BytesIO(resp.content))
        texts = [p.text for p in reconstructed_doc.paragraphs]
        assert "Bản thiết kế mẫu đã duyệt" in texts

    def test_per_job_xliff_reimport_updates_minio_and_job_record(
        self, monkeypatch, tmp_path
    ):
        import app.security as sec

        sec.upload_limiter._hits.clear()
        monkeypatch.setattr(settings, "TEMP_DIR", str(tmp_path))

        docx_bytes = _make_docx_bytes("元のテキスト")
        xliff_bytes = _make_reviewed_xliff(
            source_text="元のテキスト",
            target_text="Văn bản đã hiệu đính",
            source_lang="ja",
            target_lang="vi",
        )

        fake_job = JobRecord(
            id="jobs:reimp1",
            owner_id=USER_A["id"],
            filename="Báo_cáo.docx",
            file_type="docx",
            file_path="s3://uploads/orig_Báo_cáo.docx",
            output_path="s3://outputs/jobs:reimp1/old.docx",
            xliff_path="s3://outputs/jobs:reimp1/Báo_cáo.xlf",
            status="completed",
            source_lang="ja",
            target_lang="vi",
        )

        uploaded: dict[str, bytes] = {}

        def _fake_download(bucket: str, obj_name: str, dest_path: str):
            with open(dest_path, "wb") as fh:
                fh.write(docx_bytes)

        def _fake_upload(bucket: str, obj_name: str, src_path: str) -> str:
            with open(src_path, "rb") as fh:
                uploaded[obj_name] = fh.read()
            return f"s3://{bucket}/{obj_name}"

        mock_update_job = AsyncMock(return_value=fake_job)

        with (
            patch("app.routes.xliff.get_job", AsyncMock(return_value=fake_job)),
            patch("app.routes.xliff.update_job", mock_update_job),
            patch(
                "app.storage.storage.parse_s3_uri",
                return_value=("uploads", "orig_Báo_cáo.docx"),
            ),
            patch("app.storage.storage.download_file", side_effect=_fake_download),
            patch("app.storage.storage.upload_file", side_effect=_fake_upload),
        ):
            client = TestClient(_build_test_app())
            resp = client.post(
                "/api/upload/reimp1/xliff",
                files={"file": ("reviewed.xlf", xliff_bytes, "application/xml")},
            )

        assert resp.status_code == 200
        payload = resp.json()
        assert payload["status"] == "completed"
        assert payload["job_id"] == "jobs:reimp1"
        assert payload["output_path"].startswith("s3://")
        mock_update_job.assert_awaited_once()

        saved_bytes = next(iter(uploaded.values()))
        doc = docx.Document(io.BytesIO(saved_bytes))
        assert "Văn bản đã hiệu đính" in [p.text for p in doc.paragraphs]


# ══════════════════════════════════════════════════════════════════════════════
#  3. [C-03] WorkerPool.resize() & Admin Config Endpoint
# ══════════════════════════════════════════════════════════════════════════════


class TestWorkerPoolResizeAndAdminConfig:
    @pytest.mark.asyncio
    async def test_worker_pool_scales_up_and_down_without_cancelling_inflight_job(self):
        pool = WorkerPool(max_workers=1)
        job_started = asyncio.Event()
        release_job = asyncio.Event()
        completed_jobs: list[str] = []

        async def _fake_execute(item: JobItem):
            job_started.set()
            await release_job.wait()
            completed_jobs.append(item.job_id)

        pool._run_pipeline = _fake_execute  # type: ignore[method-assign]

        await pool.start()
        try:
            assert len([t for t in pool._workers if not t.done()]) == 1

            await pool.resize(3)
            assert pool.max_workers == 3
            assert len([t for t in pool._workers if not t.done()]) == 3

            # Submit an in-flight job, then scale down 3 -> 1 while it is running
            await pool.submit(
                JobItem(
                    app=None,
                    job_id="jobs:inflight1",
                    file_path="s3://uploads/a.txt",
                    file_type="txt",
                    filename="a.txt",
                )
            )
            await asyncio.wait_for(job_started.wait(), timeout=2.0)

            await pool.resize(1)
            assert pool.max_workers == 1
            # Allow idle workers to consume retire sentinels
            await asyncio.sleep(0.05)
            assert len([t for t in pool._workers if not t.done()]) == 1

            # Release the in-flight job and verify it completed cleanly
            release_job.set()
            await asyncio.sleep(0.05)
            assert completed_jobs == ["jobs:inflight1"]
        finally:
            release_job.set()
            await pool.stop()
            assert pool._running is False

    def test_admin_update_system_config_resizes_live_pool(self, monkeypatch):
        monkeypatch.setattr(settings, "MAX_WORKERS", 1)
        app = _build_test_app(current_user=SUPERADMIN_USER)
        client = TestClient(app)

        resp = client.post(
            "/graphql",
            json={
                "query": "mutation($cfg: JSON!) { adminUpdateSystemConfig(config: $cfg) }",
                "variables": {"cfg": {"max_workers": 3}},
            },
        )
        assert resp.status_code == 200
        assert resp.json()["data"]["adminUpdateSystemConfig"]["changes"]["max_workers"] == 3
        app.state.worker_pool.resize.assert_awaited_once_with(3)


# ══════════════════════════════════════════════════════════════════════════════
#  4. [C-04] MinIO Dual-Prefix Output Cleanup & Admin Job Delete
# ══════════════════════════════════════════════════════════════════════════════


class TestStoragePrefixAndAdminDelete:
    def test_delete_job_outputs_cleans_both_bare_and_prefixed_keys(self):
        from app.storage import StorageClient

        svc = StorageClient.__new__(StorageClient)
        svc.outputs_bucket = "outputs"
        svc.uploads_bucket = "uploads"
        mock_client = MagicMock()

        def _list_objects(bucket: str, prefix: str = "", recursive: bool = True):
            assert bucket == "outputs"
            if prefix == "jobs:abc-123/":
                return [SimpleNamespace(object_name="jobs:abc-123/doc_vi.docx")]
            if prefix == "abc-123/":
                return [SimpleNamespace(object_name="abc-123/legacy.xlf")]
            return []

        mock_client.list_objects.side_effect = _list_objects
        svc.client = mock_client

        svc.delete_job_outputs("abc-123")
        removed = [c.args[1] for c in mock_client.remove_object.call_args_list]
        assert "jobs:abc-123/doc_vi.docx" in removed
        assert "abc-123/legacy.xlf" in removed

    def test_admin_delete_job_cleans_minio_upload_outputs_and_db_children(self):
        app = _build_test_app(current_user=SUPERADMIN_USER)
        fake_job = JobRecord(
            id="jobs:del999",
            owner_id=USER_A["id"],
            filename="report.docx",
            file_type="docx",
            file_path="s3://uploads/prefix_report.docx",
            output_path="s3://outputs/jobs:del999/report_vi.docx",
            status="completed",
        )

        mock_db = MagicMock()
        mock_db.query = AsyncMock(return_value=[])
        mock_db.delete = AsyncMock(return_value=True)

        with (
            patch("app.routes.admin.db", mock_db),
            patch("app.database.get_job", AsyncMock(return_value=fake_job)),
            patch(
                "app.storage.storage.parse_s3_uri",
                return_value=("uploads", "prefix_report.docx"),
            ),
            patch("app.storage.storage.delete_object") as mock_del_obj,
            patch("app.storage.storage.delete_job_outputs") as mock_del_outputs,
        ):
            client = TestClient(app)
            resp = client.post(
                "/graphql",
                json={
                    "query": 'mutation { adminDeleteJob(jobId: "del999") { ok deleted message } }'
                },
            )

        assert resp.status_code == 200
        mock_del_obj.assert_called_once_with("uploads", "prefix_report.docx")
        mock_del_outputs.assert_called_once_with("jobs:del999")
        mock_db.delete.assert_awaited_once_with("jobs:del999")

        queried_sql = " ".join(c.args[0] for c in mock_db.query.call_args_list)
        assert "job_segments" in queried_sql
        assert "segment_reviews" in queried_sql
        assert "job_attempts" in queried_sql


# ══════════════════════════════════════════════════════════════════════════════
#  5. [H-05] & [M-02] Upload Signature Validation & retry_job Quota + Flags
# ══════════════════════════════════════════════════════════════════════════════


class TestUploadSignaturesAndRetryQuota:
    def test_upload_rejects_spoofed_magic_bytes_and_accepts_valid_files(
        self, monkeypatch, tmp_path
    ):
        import app.security as sec

        sec.upload_limiter._hits.clear()
        monkeypatch.setattr(settings, "TEMP_DIR", str(tmp_path))

        fake_created = JobRecord(
            id="jobs:up1",
            owner_id=USER_A["id"],
            filename="valid.docx",
            file_type="docx",
            file_path="s3://uploads/valid.docx",
            status="pending",
            export_xliff=True,
            xliff_version="1.2",
            no_translate=True,
        )
        mock_create_job = AsyncMock(return_value=fake_created)

        with (
            patch("app.routes.upload.storage.upload_file", return_value="s3://uploads/x"),
            patch("app.routes.upload.create_job", mock_create_job),
            patch("app.database.db.query", AsyncMock(return_value=[])),
        ):
            client = TestClient(_build_test_app())

            # Spoofed EXE renamed to .docx -> 400
            r_bad = client.post(
                "/api/upload",
                files={
                    "file": (
                        "malware.docx",
                        b"MZ\x90\x00\x03\x00\x00\x00",
                        "application/octet-stream",
                    )
                },
            )
            assert r_bad.status_code == 400
            assert "signature" in r_bad.json()["detail"].lower()

            # Valid .docx with export_xliff=true, xliff_version=1.2, no_translate=true -> 200
            r_ok = client.post(
                "/api/upload",
                files={
                    "file": (
                        "valid.docx",
                        _make_docx_bytes("テスト"),
                        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    )
                },
                data={
                    "export_xliff": "true",
                    "xliff_version": "1.2",
                    "no_translate": "true",
                },
            )
            assert r_ok.status_code == 200
            kwargs = mock_create_job.await_args.kwargs
            assert kwargs["export_xliff"] is True
            assert kwargs["xliff_version"] == "1.2"
            assert kwargs["no_translate"] is True

    def test_retry_job_rejects_over_quota_user_even_without_reset_date(self):
        import app.security as sec

        sec.upload_limiter._hits.clear()
        exhausted_user = {
            **USER_A,
            "plan": "free",
            "pages_used_month": 100,
            "pages_limit": 100,
            "usage_reset_date": None,
        }
        app = _build_test_app(current_user=exhausted_user)
        failed_job = JobRecord(
            id="jobs:q1",
            owner_id=USER_A["id"],
            filename="doc.docx",
            file_type="docx",
            file_path="s3://uploads/doc.docx",
            status="failed",
            no_translate=False,
        )

        with (
            patch("app.routes.jobs.get_job", AsyncMock(return_value=failed_job)),
            patch("app.routes.jobs.db.query", AsyncMock(return_value=[])),
        ):
            client = TestClient(app)
            resp = client.post(
                "/graphql",
                json={"query": 'mutation { retryJob(jobId: "q1") { id status } }'},
            )

        assert resp.status_code == 429
        assert "limit" in resp.json()["errors"][0]["message"].lower()

    def test_retry_job_preserves_export_xliff_version_no_translate_and_webhook(self):
        import app.security as sec

        sec.upload_limiter._hits.clear()
        exhausted_user = {
            **USER_A,
            "plan": "free",
            "pages_used_month": 100,
            "pages_limit": 100,
        }
        app = _build_test_app(current_user=exhausted_user)
        extract_only_job = JobRecord(
            id="jobs:cfg1",
            owner_id=USER_A["id"],
            filename="spec.docx",
            file_type="docx",
            file_path="s3://uploads/spec.docx",
            status="failed",
            export_xliff=True,
            xliff_version="1.2",
            no_translate=True,
            webhook_url="https://93.184.216.34/callback",
        )

        with (
            patch("app.routes.jobs.get_job", AsyncMock(return_value=extract_only_job)),
            patch("app.database.get_job", AsyncMock(return_value=extract_only_job)),
            patch(
                "app.routes.jobs.storage.parse_s3_uri",
                return_value=("uploads", "spec.docx"),
            ),
            patch("app.routes.jobs.storage.object_exists", return_value=True),
            patch("app.routes.jobs.storage.delete_job_outputs"),
            patch("app.routes.jobs.db.query", AsyncMock(return_value=[])),
            patch("app.routes.jobs.update_job_status", AsyncMock()),
        ):
            client = TestClient(app)
            resp = client.post(
                "/graphql",
                json={"query": 'mutation { retryJob(jobId: "cfg1") { id status } }'},
            )

        assert resp.status_code == 200
        submitted_item: JobItem = app.state.worker_pool.submit.await_args.args[0]
        assert submitted_item.job_id == "jobs:cfg1"
        assert submitted_item.export_xliff is True
        assert submitted_item.xliff_version == "1.2"
        assert submitted_item.no_translate is True
        assert submitted_item.webhook_url == "https://93.184.216.34/callback"


# ══════════════════════════════════════════════════════════════════════════════
#  6. [M-05] HTTP 404 on Missing Jobs & ID Prefix Normalization
# ══════════════════════════════════════════════════════════════════════════════


class TestJobNotFound404AndIdNormalization:
    def test_missing_job_returns_404_across_detail_attempts_and_segments(self):
        app = _build_test_app()
        with (
            patch("app.database.get_job", AsyncMock(return_value=None)),
            patch("app.routes.jobs.get_job", AsyncMock(return_value=None)),
            patch("app.routes.segments.get_job", AsyncMock(return_value=None)),
        ):
            client = TestClient(app)
            assert (
                client.post(
                    "/graphql",
                    json={"query": '{ job(jobId: "missing123") { id } }'},
                ).status_code
                == 404
            )
            assert (
                client.post(
                    "/graphql",
                    json={"query": '{ jobAttempts(jobId: "missing123") { attempt } }'},
                ).status_code
                == 404
            )
            assert (
                client.post(
                    "/graphql",
                    json={"query": '{ jobSegments(jobId: "missing123") { index } }'},
                ).status_code
                == 404
            )
            assert (
                client.post(
                    "/graphql",
                    json={
                        "query": 'mutation { updateSegment(jobId: "missing123", index: 0, translated: "x") { index } }'
                    },
                ).status_code
                == 404
            )

    @pytest.mark.asyncio
    async def test_database_helpers_normalize_bare_uuid_and_prefixed_job_id(self):
        import app.database as db_mod

        mock_db = MagicMock()
        mock_db.create = AsyncMock(
            return_value=[
                {
                    "id": "job_attempts:1",
                    "job_id": "jobs:norm1",
                    "attempt_number": 1,
                    "phase": "translate",
                    "success": True,
                }
            ]
        )
        mock_db.query = AsyncMock(
            return_value=[
                {
                    "id": "segment_reviews:1",
                    "job_id": "jobs:norm1",
                    "index": 0,
                    "source": "原文",
                    "target": "Bản dịch",
                    "confidence": 0.95,
                    "status": "pending",
                }
            ]
        )

        with patch.object(db_mod, "db", mock_db):
            attempt = await db_mod.add_job_attempt(
                job_id="norm1",
                attempt=1,
                phase="translate",
                code="",
                stderr="",
                success=True,
            )
            assert attempt.job_id == "jobs:norm1"
            created_payload = mock_db.create.await_args.args[1]
            assert created_payload["job_id"] == "jobs:norm1"

            segs = await db_mod.get_segments("norm1")
            assert len(segs) == 1
            query_params = mock_db.query.await_args.args[1]
            assert query_params["full_id"] == "jobs:norm1"
            assert query_params["clean_id"] == "norm1"


# ══════════════════════════════════════════════════════════════════════════════
#  7. [M-06] Wallet Nonce Redis Store + In-Memory Fallback
# ══════════════════════════════════════════════════════════════════════════════


class _FakeRedis:
    def __init__(self, fail_on_ops: bool = False):
        self.store: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.fail_on_ops = fail_on_ops

    def ping(self):
        if self.fail_on_ops:
            raise ConnectionError("Redis down")
        return True

    def setex(self, key: str, ttl: int, value: str):
        if self.fail_on_ops:
            raise ConnectionError("Redis write failed")
        self.store[key] = value
        self.ttls[key] = ttl

    def getdel(self, key: str):
        if self.fail_on_ops:
            raise ConnectionError("Redis getdel failed")
        return self.store.pop(key, None)

    def delete(self, key: str):
        self.store.pop(key, None)


class TestWalletNonceRedisAndFallback:
    def test_wallet_nonce_stored_and_atomically_consumed_via_redis(self, monkeypatch):
        import app.routes.wallet_auth as wa

        fake_redis = _FakeRedis()
        wallet = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"

        wa._nonces.clear()
        wa.challenge_limiter._hits.clear()
        wa.auth_limiter._hits.clear()
        monkeypatch.setattr(settings, "REDIS_URL", "redis://localhost:6379/0")
        monkeypatch.setattr(settings, "REGISTRATION_ENABLED", True)
        monkeypatch.setattr(wa, "_get_wallet_redis", lambda: fake_redis)
        monkeypatch.setattr(wa, "_verify_solana_signature", lambda *a, **k: True)

        mock_db = MagicMock()
        mock_db.query = AsyncMock(return_value=[])
        mock_db.create = AsyncMock(
            return_value=[{"id": "user:w1", "username": "wallet_7xKXtg2C", "role": "user"}]
        )

        from app.routes.gap_graphql import router as gap_graphql_router

        app = FastAPI()
        app.include_router(gap_graphql_router)
        with patch.object(wa, "db", mock_db):
            client = TestClient(app)
            ch = client.post(
                "/graphql",
                json={
                    "query": "mutation($w: String!) { walletChallenge(walletAddress: $w) { nonce message } }",
                    "variables": {"w": wallet},
                },
            )
            assert ch.status_code == 200
            nonce = ch.json()["data"]["walletChallenge"]["nonce"]
            assert fake_redis.store.get(f"wallet_nonce:{wallet}") == nonce
            assert fake_redis.ttls.get(f"wallet_nonce:{wallet}") == 300
            assert nonce not in wa._nonces

            v1 = client.post(
                "/graphql",
                json={
                    "query": 'mutation($w: String!, $s: String!, $n: String!) { walletVerify(walletAddress: $w, signature: $s, message: "", nonce: $n) { access_token } }',
                    "variables": {"w": wallet, "s": "00" * 64, "n": nonce},
                },
            )
            assert v1.status_code == 200
            assert f"wallet_nonce:{wallet}" not in fake_redis.store

            # Replay must fail with 400
            v2 = client.post(
                "/graphql",
                json={
                    "query": 'mutation($w: String!, $s: String!, $n: String!) { walletVerify(walletAddress: $w, signature: $s, message: "", nonce: $n) { access_token } }',
                    "variables": {"w": wallet, "s": "00" * 64, "n": nonce},
                },
            )
            assert v2.status_code == 400

    def test_wallet_nonce_gracefully_falls_back_when_redis_errors(self, monkeypatch):
        import app.routes.wallet_auth as wa

        broken_redis = _FakeRedis(fail_on_ops=True)
        wallet = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"

        wa._nonces.clear()
        wa.challenge_limiter._hits.clear()
        wa.auth_limiter._hits.clear()
        monkeypatch.setattr(wa, "_get_wallet_redis", lambda: broken_redis)
        monkeypatch.setattr(wa, "_verify_solana_signature", lambda *a, **k: True)
        monkeypatch.setattr(settings, "REGISTRATION_ENABLED", True)

        mock_db = MagicMock()
        mock_db.query = AsyncMock(return_value=[])
        mock_db.create = AsyncMock(
            return_value=[{"id": "user:w2", "username": "wallet_7xKXtg2C", "role": "user"}]
        )

        from app.routes.gap_graphql import router as gap_graphql_router

        app = FastAPI()
        app.include_router(gap_graphql_router)
        with patch.object(wa, "db", mock_db):
            client = TestClient(app)
            ch = client.post(
                "/graphql",
                json={
                    "query": "mutation($w: String!) { walletChallenge(walletAddress: $w) { nonce message } }",
                    "variables": {"w": wallet},
                },
            )
            assert ch.status_code == 200
            nonce = ch.json()["data"]["walletChallenge"]["nonce"]
            assert nonce in wa._nonces

            v1 = client.post(
                "/graphql",
                json={
                    "query": 'mutation($w: String!, $s: String!, $n: String!) { walletVerify(walletAddress: $w, signature: $s, message: "", nonce: $n) { access_token } }',
                    "variables": {"w": wallet, "s": "00" * 64, "n": nonce},
                },
            )
            assert v1.status_code == 200
            assert v1.json()["data"]["walletVerify"]["access_token"]


# ══════════════════════════════════════════════════════════════════════════════
#  8. [H-01] Authenticated Glossary CSV Export & Safe Content-Disposition
# ══════════════════════════════════════════════════════════════════════════════


class TestGlossaryCsvExport:
    def test_glossary_csv_export_authenticated_and_rfc5987_header(self):
        fake_terms = [
            SimpleNamespace(
                source_text="基本設計",
                target_text="Thiết kế cơ bản",
                context="system",
            )
        ]
        with patch(
            "app.routes.glossary.get_all_glossary_terms",
            AsyncMock(return_value=fake_terms),
        ):
            client = TestClient(_build_test_app())
            resp = client.get(
                "/api/glossary/export?domain=it&source_lang=ja&target_lang=vi"
            )
        assert resp.status_code == 200
        assert "glossary_ja_vi_it.csv" in resp.headers["content-disposition"]
        text = resp.content.decode("utf-8-sig")
        assert "基本設計,Thiết kế cơ bản,system" in text

