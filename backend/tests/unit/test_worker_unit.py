"""Unit Tests — Worker Pool.

Tests WorkerPool queue management, lifecycle, and webhook HMAC.
"""

import hashlib
import hmac
import json
import pytest
from unittest.mock import MagicMock


class TestWorkerPoolInit:
    """Unit: WorkerPool initialization."""

    def test_pool_creates_with_max_workers(self):
        from app.worker import WorkerPool

        pool = WorkerPool(max_workers=3)
        assert pool.max_workers == 3

    def test_pool_defaults_from_settings(self):
        from app.worker import WorkerPool
        from app.config import settings

        pool = WorkerPool()
        assert pool.max_workers == settings.MAX_WORKERS

    def test_pool_starts_not_started(self):
        from app.worker import WorkerPool

        pool = WorkerPool(max_workers=1)
        assert not pool._started
        assert pool.active_count == 0
        assert pool.queue_size == 0


class TestWorkerPoolLifecycle:
    """Unit: WorkerPool start/shutdown lifecycle."""

    @pytest.mark.asyncio
    async def test_pool_starts(self):
        from app.worker import WorkerPool

        pool = WorkerPool(max_workers=2)
        await pool.start()
        assert pool._started
        assert len(pool._workers) == 2
        await pool.shutdown()

    @pytest.mark.asyncio
    async def test_pool_shutdown(self):
        from app.worker import WorkerPool

        pool = WorkerPool(max_workers=1)
        await pool.start()
        await pool.shutdown()
        assert not pool._started
        assert len(pool._workers) == 0

    @pytest.mark.asyncio
    async def test_double_start_idempotent(self):
        from app.worker import WorkerPool

        pool = WorkerPool(max_workers=1)
        await pool.start()
        await pool.start()  # Should not create extra workers
        assert len(pool._workers) == 1
        await pool.shutdown()


class TestWorkerPoolQueue:
    """Unit: WorkerPool queue management."""

    @pytest.mark.asyncio
    async def test_submit_increments_queue(self):
        from app.worker import WorkerPool, JobItem

        pool = WorkerPool(max_workers=1)
        # Don't start workers — just test queue
        job = JobItem(
            app=MagicMock(),
            job_id="test-1",
            file_path="/tmp/test.docx",
            file_type="docx",
            filename="test.docx",
            export_xliff=False,
            xliff_version="2.1",
        )
        await pool._queue.put(job)
        assert pool.queue_size == 1

    def test_active_count_empty(self):
        from app.worker import WorkerPool

        pool = WorkerPool(max_workers=1)
        assert pool.active_count == 0


class TestJobItem:
    """Unit: JobItem dataclass."""

    def test_job_item_fields(self):
        from app.worker import JobItem

        job = JobItem(
            app=MagicMock(),
            job_id="abc-123",
            file_path="/data/test.docx",
            file_type="docx",
            filename="test.docx",
            export_xliff=True,
            xliff_version="2.1",
            domain="legal",
            source_lang="ja",
            target_lang="vi",
        )
        assert job.job_id == "abc-123"
        assert job.domain == "legal"
        assert job.source_lang == "ja"
        assert job.target_lang == "vi"

    def test_job_item_defaults(self):
        from app.worker import JobItem

        job = JobItem(
            app=MagicMock(),
            job_id="test",
            file_path="/tmp/x",
            file_type="docx",
            filename="x.docx",
            export_xliff=False,
            xliff_version="2.1",
        )
        assert job.domain == "general"
        assert job.source_lang == "ja"
        assert job.target_lang == "vi"
        assert job.no_translate is False
        assert job.webhook_url is None


class TestWebhookHMAC:
    """Unit: Webhook HMAC signature generation."""

    def test_webhook_hmac_valid(self):
        """Verify HMAC-SHA256 signature matches expected format."""
        from app.config import settings

        payload = {
            "event": "job.completed",
            "job_id": "test-123",
            "status": "completed",
        }
        payload_bytes = json.dumps(payload, sort_keys=True).encode()
        signature = hmac.new(
            settings.SECRET_KEY.encode(), payload_bytes, hashlib.sha256
        ).hexdigest()

        # Verify format
        assert len(signature) == 64  # SHA-256 hex
        assert isinstance(signature, str)

    def test_webhook_hmac_consistency(self):
        """Same payload produces same signature."""
        from app.config import settings

        payload = {"event": "job.failed", "job_id": "abc"}
        payload_bytes = json.dumps(payload, sort_keys=True).encode()
        sig1 = hmac.new(
            settings.SECRET_KEY.encode(), payload_bytes, hashlib.sha256
        ).hexdigest()
        sig2 = hmac.new(
            settings.SECRET_KEY.encode(), payload_bytes, hashlib.sha256
        ).hexdigest()
        assert sig1 == sig2

    def test_different_payloads_different_signatures(self):
        from app.config import settings

        payload1 = json.dumps({"a": 1}, sort_keys=True).encode()
        payload2 = json.dumps({"b": 2}, sort_keys=True).encode()
        sig1 = hmac.new(
            settings.SECRET_KEY.encode(), payload1, hashlib.sha256
        ).hexdigest()
        sig2 = hmac.new(
            settings.SECRET_KEY.encode(), payload2, hashlib.sha256
        ).hexdigest()
        assert sig1 != sig2


class TestProcessJobExecution:
    """Unit: WorkerPool._process_job end-to-end execution with mocked IO."""

    @pytest.mark.asyncio
    async def test_process_job_uploads_completed_output_with_target_lang(
        self, tmp_path, monkeypatch
    ):
        from unittest.mock import AsyncMock
        from app import worker as worker_mod
        from app.worker import WorkerPool, JobItem
        from app.config import settings
        from app import database, event_bus as eb, storage as st
        from app.llm import factory, model_router as mr
        from app.agent import orchestrator as orch_mod

        monkeypatch.setattr(settings, "TEMP_DIR", str(tmp_path))
        monkeypatch.setattr(worker_mod.settings, "TEMP_DIR", str(tmp_path))

        fake_client = MagicMock()
        fake_client.close = AsyncMock()
        monkeypatch.setattr(factory, "create_llm_client", lambda **kw: fake_client)
        monkeypatch.setattr(mr.model_router, "resolve", lambda **kw: "gemma4:12b")

        uploaded: list[tuple[str, str, str]] = []

        def _fake_download(bucket: str, obj: str, dst: str):
            with open(dst, "wb") as f:
                f.write(b"source-bytes")

        def _fake_upload(bucket: str, obj: str, src: str) -> str:
            assert os.path.exists(src)
            uploaded.append((bucket, obj, src))
            return f"s3://{bucket}/{obj}"

        import os

        monkeypatch.setattr(st.storage, "parse_s3_uri", lambda uri: ("inputs", "doc1.pdf"))
        monkeypatch.setattr(st.storage, "download_file", _fake_download)
        monkeypatch.setattr(st.storage, "upload_file", _fake_upload)
        monkeypatch.setattr(database, "get_all_glossary_terms", AsyncMock(return_value=[]))
        status_calls = AsyncMock()
        monkeypatch.setattr(database, "update_job_status", status_calls)
        monkeypatch.setattr(eb.event_bus, "publish", AsyncMock())

        class _FakeOrch:
            def __init__(self, **kwargs):
                pass

            async def translate_file(self, **kwargs):
                # Simulate PDF/image pipeline returning a .pdf or .png output
                out_path = kwargs["output_path"]
                with open(out_path, "wb") as f:
                    f.write(b"translated-bytes")
                return {
                    "status": "completed",
                    "output_path": out_path,
                    "segments_count": 5,
                    "duration_seconds": 1.2,
                }

        monkeypatch.setattr(orch_mod, "Orchestrator", _FakeOrch)

        pool = WorkerPool(max_workers=1)
        job = JobItem(
            app=MagicMock(),
            job_id="job-999",
            file_path="s3://inputs/doc1.pdf",
            file_type="pdf",
            filename="report.pdf",
            export_xliff=False,
            xliff_version="2.1",
            source_lang="ja",
            target_lang="vi",
        )
        await pool._run_pipeline(job)

        assert len(uploaded) == 1
        assert uploaded[0][1] == "job-999/report_vi.pdf"
        status_calls.assert_awaited()

