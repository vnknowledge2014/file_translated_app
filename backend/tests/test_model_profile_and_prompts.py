"""Backend unit tests for ModelProfile, LLM client upgrades, ModelRouter vision,
compact/concise prompts, Translator DTP omission, WorkerPool per-job forwarding,
and upload/retryJob propagation.
"""

from __future__ import annotations

import base64
import json
import re
import types
from dataclasses import FrozenInstanceError
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import HTTPException

from app.agent.prompt_router import (
    build_compact_unit_prompt,
    build_concise_rephrase_prompt,
)
from app.llm.model_profile import (
    TIER_CLOUD_LARGE,
    TIER_LOCAL_COMPACT,
    TIER_LOCAL_MID,
    ModelProfile,
    estimate_num_predict,
    resolve_model_profile,
)
from app.llm.openai_compat import OpenAICompatClient, detect_image_media_type
from app.ollama.client import OllamaClient


class TestBackendModelProfile:
    def test_tiers_and_frozen(self):
        cloud = resolve_model_profile("gemma4:31b-cloud", is_vision=True)
        mid = resolve_model_profile("gemma4:12b")
        compact = resolve_model_profile("gemma4:e4b", is_vision=True)

        assert isinstance(cloud, ModelProfile)
        assert cloud.tier == TIER_CLOUD_LARGE
        assert cloud.json_format is None
        assert cloud.think is False
        assert cloud.max_concurrent == 4
        assert cloud.batch_units == 24
        assert cloud.batch_max_chars == 4800

        assert mid.tier == TIER_LOCAL_MID
        assert mid.json_format == "json"
        assert mid.max_concurrent == 1
        assert mid.batch_units == 14

        assert compact.tier == TIER_LOCAL_COMPACT
        assert compact.json_format == "json"
        assert compact.temperature == pytest.approx(0.1)
        assert compact.top_k == 20
        assert compact.top_p == pytest.approx(0.7)
        assert compact.repeat_penalty == pytest.approx(1.05)
        assert compact.batch_units == 8
        assert compact.batch_max_chars == 1200
        assert compact.crop_batch_size == 1

        with pytest.raises(FrozenInstanceError):
            compact.batch_units = 20  # type: ignore[misc]

        assert 256 <= estimate_num_predict(4, 300, tier=TIER_LOCAL_COMPACT) <= 2048
        assert 512 <= estimate_num_predict(24, 4800, tier=TIER_CLOUD_LARGE) <= 8192


class TestBackendLLMClientsAndPrompts:
    @pytest.mark.asyncio
    async def test_ollama_and_openai_compat(self):
        seen: list[dict] = []

        class _Transport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                seen.append(json.loads(request.content))
                if str(request.url).endswith("/api/generate"):
                    return httpx.Response(200, json={"response": '{"items":[]}'})
                return httpx.Response(
                    200, json={"choices": [{"message": {"content": "ok"}}]}
                )

        ol = OllamaClient("http://mock:11434")
        ol._client = httpx.AsyncClient(transport=_Transport(), base_url="http://mock:11434")
        try:
            await ol.generate("gemma4:e4b", "hi", think=False, num_predict=512, fmt="json")
            assert seen[0]["format"] == "json"
            assert seen[0]["think"] is False
            assert seen[0]["options"]["num_predict"] == 512
        finally:
            await ol.close()

        png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16).decode()
        assert detect_image_media_type(png_b64) == "image/png"

        oai = OpenAICompatClient("https://api.openai.com/v1", "sk-test")
        oai._client = httpx.AsyncClient(transport=_Transport())
        try:
            await oai.generate("gpt-4o", "hi", images=[png_b64], num_predict=400)
            assert seen[1]["messages"][0]["content"][1]["image_url"]["url"].startswith(
                "data:image/png;base64,"
            )
            assert seen[1]["max_tokens"] == 400
        finally:
            await oai.close()

    def test_compact_and_concise_prompts(self):
        prompt = build_compact_unit_prompt(
            [
                {"id": 0, "role": "diagram_label", "text": "構成案"},
                {"id": 1, "role": "heading", "text": "2025 Summary"},
                {"id": 2, "role": "body", "text": "Revenue $6,759m (+11.70%)."},
            ],
            "ja",
            "vi",
            domain="finance",
        )
        assert "Vietnamese (Tiếng Việt)" in prompt
        assert "## Short diagram titles & labels (keep concise):" in prompt
        assert "## Headings:" in prompt
        assert "## Body prose:" in prompt
        assert not re.search(r"\[\d+\|", prompt)

        rephrase = build_concise_rephrase_prompt(
            [{"id": 0, "source": "構成案", "current": "Kiến trúc hệ thống đề xuất", "max_chars": 16}],
            "vi",
        )
        assert "[0] max_chars=16" in rephrase
        assert "Vietnamese (Tiếng Việt)" in rephrase

    @pytest.mark.asyncio
    async def test_translator_extract_document_context_omits_dtp_skill(self, tmp_path):
        from app.agent.translator import Translator

        captured: list[dict] = []

        class _FakeClient:
            async def generate(self, model, prompt, system=None, **kw):
                captured.append({"system": system or "", **kw})
                return '{"document_brief":"Finance brief","auto_glossary":[]}'

        tr = Translator(_FakeClient(), "gemma4:e4b", max_concurrent=1)  # type: ignore[arg-type]
        tr._get_cached_translation = AsyncMock(return_value=(None, []))  # type: ignore[method-assign]
        tr._set_cached_translation = AsyncMock()  # type: ignore[method-assign]
        tr._init_cache = AsyncMock()  # type: ignore[method-assign]

        brief, _ = await tr.extract_document_context(
            [{"text": "Annual report 2025", "type": "title"}],
            source_lang="en",
            target_lang="vi",
        )
        assert brief == "Finance brief"
        assert "Designer Vision & DTP Layout Skill" not in captured[0]["system"]
        assert len(captured[0]["system"]) < 3500
        assert captured[0]["think"] is False
        assert captured[0]["fmt"] == "json"
        assert isinstance(captured[0]["num_predict"], int)

        # Also verify translate_batch overrides settings.OLLAMA_THINK with ModelProfile.think=False
        captured.clear()
        await tr.translate_batch(
            [{"text": "Annual report 2025", "type": "paragraph"}],
            "docx",
            source_lang="en",
            target_lang="vi",
        )
        assert captured[0]["think"] is False
        assert isinstance(captured[0]["num_predict"], int)
        assert "fmt" not in captured[0]

        from app.agent.prompt_router import PromptRouter
        from app.agent.translator import _restore_bare_dollar_currency

        assert "NEVER turn bare `$` into `USD`" in PromptRouter().build_prompt(
            "en", "vi", "general", "epub"
        )
        assert (
            _restore_bare_dollar_currency("Cost $0/month", "Chi phí 0 USD/tháng")
            == "Chi phí $0/tháng"
        )
        assert (
            _restore_bare_dollar_currency("Cost 10 USD", "Chi phí 10 USD")
            == "Chi phí 10 USD"
        )


@pytest.mark.asyncio
class TestWorkerUploadAndRetryForwarding:
    """Verify concurrency-safe per-job model/vision_lane/layout_mode/embedded-image forwarding."""

    async def test_worker_forwards_per_job_overrides_without_mutating_settings(
        self, tmp_path, monkeypatch
    ):
        from app import database, event_bus as eb, storage as st, worker as worker_mod
        from app.agent import orchestrator as orch_mod
        from app.config import settings
        from app.llm import factory

        monkeypatch.setattr(settings, "TEMP_DIR", str(tmp_path))
        monkeypatch.setattr(worker_mod.settings, "TEMP_DIR", str(tmp_path))
        orig_model = settings.MODEL
        orig_lane = settings.VISION_LANE
        orig_layout = settings.LAYOUT_MODE

        fake_client = MagicMock()
        fake_client.close = AsyncMock()
        monkeypatch.setattr(factory, "create_llm_client", lambda **kw: fake_client)
        monkeypatch.setattr(st.storage, "parse_s3_uri", lambda _u: ("uploads", "doc.pdf"))
        monkeypatch.setattr(
            st.storage,
            "download_file",
            lambda _b, _o, dst: Path(dst).write_bytes(b"%PDF-1.4"),
        )
        monkeypatch.setattr(st.storage, "upload_file", lambda b, o, _s: f"s3://{b}/{o}")
        monkeypatch.setattr(database, "get_all_glossary_terms", AsyncMock(return_value=[]))
        monkeypatch.setattr(database, "update_job_status", AsyncMock())
        monkeypatch.setattr(eb.event_bus, "publish", AsyncMock())

        seen_init: list[dict] = []
        seen_translate: list[dict] = []

        class _CaptureOrch:
            def __init__(self, **kw):
                seen_init.append(kw)

            async def translate_file(self, **kw):
                seen_translate.append(kw)
                Path(kw["output_path"]).write_bytes(b"%PDF-1.4-out")
                return {
                    "status": "completed",
                    "output_path": kw["output_path"],
                    "segments_count": 2,
                    "duration_seconds": 0.2,
                }

        monkeypatch.setattr(orch_mod, "Orchestrator", _CaptureOrch)

        pool = worker_mod.WorkerPool(max_workers=1)
        job = worker_mod.JobItem(
            app=MagicMock(),
            job_id="jobs:per_job_01",
            file_path="s3://uploads/doc.pdf",
            file_type="pdf",
            filename="doc.pdf",
            source_lang="en",
            target_lang="vi",
            model="gemma4:e4b",
            vision_lane="measure",
            layout_mode="strict",
            translate_embedded_images=True,
        )
        await pool._run_pipeline(job)

        assert seen_init[0]["model"] == "gemma4:e4b"
        assert seen_translate[0]["model"] == "gemma4:e4b"
        assert seen_translate[0]["vision_model"] == "gemma4:e4b"
        assert seen_translate[0]["vision_lane"] == "measure"
        assert seen_translate[0]["layout_mode"] == "strict"
        assert seen_translate[0]["translate_embedded_images"] is True

        # Global settings remained completely untouched
        assert settings.MODEL == orig_model
        assert settings.VISION_LANE == orig_lane
        assert settings.LAYOUT_MODE == orig_layout

    async def test_upload_accepts_svg_html_and_layout_options(self, tmp_path, monkeypatch):
        from app.routes import upload as upload_mod
        from app.worker import WorkerPool

        class _FakeUpload:
            def __init__(self, filename: str, data: bytes):
                self.filename = filename
                self._data = data
                self._pos = 0

            async def read(self, size: int = -1) -> bytes:
                if self._pos >= len(self._data):
                    return b""
                chunk = self._data[self._pos : self._pos + (size if size > 0 else len(self._data))]
                self._pos += len(chunk)
                return chunk

        monkeypatch.setattr(upload_mod.settings, "TEMP_DIR", str(tmp_path))
        monkeypatch.setattr(upload_mod.upload_limiter, "check", lambda _k: (True, 0.0))
        monkeypatch.setattr(upload_mod.storage, "upload_file", lambda b, o, _s: f"s3://{b}/{o}")
        monkeypatch.setattr(
            upload_mod,
            "create_job",
            AsyncMock(return_value=types.SimpleNamespace(id="jobs:svg_01")),
        )

        pool = WorkerPool(max_workers=1)
        fake_req = types.SimpleNamespace(
            app=types.SimpleNamespace(state=types.SimpleNamespace(worker_pool=pool)),
            headers={},
            client=types.SimpleNamespace(host="127.0.0.1"),
        )

        assert upload_mod._fallback_verify_signature(b"<svg><text>Hi</text></svg>", "svg")
        assert upload_mod._fallback_verify_signature(b"<!DOCTYPE html><html><body>Hi</body></html>", "html")

        # Validate invalid layout_mode rejected with 400
        with pytest.raises(HTTPException) as bad_exc:
            await upload_mod.upload_file(
                request=fake_req,
                file=_FakeUpload("doc.txt", b"Hello"),
                export_xliff=False,
                xliff_version="2.1",
                no_translate=False,
                webhook_url=None,
                domain="general",
                source_lang="en",
                target_lang="vi",
                layout_mode="invalid",
                current_user={"id": "user:1", "plan": "pro", "pages_used_month": 0},
            )
        assert bad_exc.value.status_code == 400

        resp = await upload_mod.upload_file(
            request=fake_req,
            file=_FakeUpload("doc.txt", b"Hello world"),
            export_xliff=False,
            xliff_version="2.1",
            no_translate=False,
            webhook_url=None,
            domain="general",
            source_lang="en",
            target_lang="vi",
            model="gemma4:e4b",
            vision_lane="measure",
            layout_mode="reflow",
            translate_embedded_images=True,
            current_user={"id": "user:1", "plan": "pro", "pages_used_month": 0},
        )
        assert resp["layout_mode"] == "reflow"
        assert resp["model"] == "gemma4:e4b"
        assert resp["translate_embedded_images"] is True
        queued = pool._queue.get_nowait()
        assert queued.model == "gemma4:e4b"
        assert queued.vision_lane == "measure"
        assert queued.layout_mode == "reflow"
        assert queued.translate_embedded_images is True

    async def test_retry_job_core_forwards_layout_mode_and_embedded_images(self, monkeypatch):
        from app.routes import jobs as jobs_mod
        from app.worker import WorkerPool

        fake_job = types.SimpleNamespace(
            id="jobs:retry_01",
            owner_id="user:1",
            status="failed",
            file_path="s3://uploads/doc.docx",
            file_type="docx",
            filename="doc.docx",
            source_lang="ja",
            target_lang="vi",
            domain="it",
            export_xliff=False,
            xliff_version="2.1",
            no_translate=False,
            webhook_url=None,
        )
        monkeypatch.setattr(jobs_mod, "get_job", AsyncMock(return_value=fake_job))
        monkeypatch.setattr(jobs_mod, "update_job_status", AsyncMock())
        monkeypatch.setattr(jobs_mod.upload_limiter, "check", lambda _k: (True, 0.0))
        monkeypatch.setattr(jobs_mod.storage, "parse_s3_uri", lambda _u: ("uploads", "doc.docx"))
        monkeypatch.setattr(jobs_mod.storage, "object_exists", lambda _b, _o: True)
        monkeypatch.setattr(jobs_mod.storage, "delete_job_outputs", lambda _j: None)
        fake_db = MagicMock()
        fake_db.query = AsyncMock()
        monkeypatch.setattr(jobs_mod, "db", fake_db)

        pool = WorkerPool(max_workers=1)
        fake_app = types.SimpleNamespace(state=types.SimpleNamespace(worker_pool=pool))

        res = await jobs_mod.retry_job_core(
            fake_app,
            "127.0.0.1",
            "jobs:retry_01",
            {"id": "user:1", "plan": "pro", "pages_used_month": 0},
            model="gemma4:e4b",
            vision_lane="measure",
            layout_mode="strict",
            translate_embedded_images=True,
        )
        assert res["status"] == "queued"
        queued = pool._queue.get_nowait()
        assert queued.model == "gemma4:e4b"
        assert queued.vision_lane == "measure"
        assert queued.layout_mode == "strict"
        assert queued.translate_embedded_images is True

    async def test_m3_db_persistence_and_m9_multitenant_model_validation(
        self, tmp_path, monkeypatch
    ):
        from app import database as db_mod
        from app.routes import upload as upload_mod

        # 1. M3: JobRecord / create_job persists all 5 per-job fields cleanly
        created_payloads: list[dict] = []

        async def _fake_db_create(record_id: str, data: dict):
            created_payloads.append(data)
            return [{**data, "id": record_id}]

        monkeypatch.setattr(db_mod.db, "create", _fake_db_create)
        rec = await db_mod.create_job(
            filename="report.pdf",
            file_type="pdf",
            file_path="s3://uploads/report.pdf",
            domain="finance",
            source_lang="en",
            target_lang="vi",
            owner_id="user:1",
            model="gemma4:e4b",
            vision_model="gemma4:31b-cloud",
            vision_lane="measure",
            layout_mode="strict",
            translate_embedded_images=None,
        )
        assert rec.model == "gemma4:e4b"
        assert rec.vision_model == "gemma4:31b-cloud"
        assert rec.vision_lane == "measure"
        assert rec.layout_mode == "strict"
        assert rec.translate_embedded_images is None
        assert created_payloads[0]["layout_mode"] == "strict"
        assert created_payloads[0]["translate_embedded_images"] is None

        # Legacy row hydration defaults layout_mode="publish", translate_embedded_images=None
        legacy = db_mod._hydrate_job_record(
            {
                "id": "jobs:legacy1",
                "filename": "old.docx",
                "file_type": "docx",
                "file_path": "s3://uploads/old.docx",
            }
        )
        assert legacy.layout_mode == "publish"
        assert legacy.translate_embedded_images is None

        # 2. M9: Multi-tenant model validation
        assert upload_mod.validate_requested_model("gemma4:e4b") == "gemma4:e4b"
        assert upload_mod.validate_requested_model(None) is None

        # Reject control chars, spaces, invalid symbols, >128 chars
        for bad in (
            "gemma4:e4b\nINJECT",
            "gemma4 e4b",
            "gemma4;rm -rf /",
            "a" * 129,
        ):
            with pytest.raises(HTTPException) as exc:
                upload_mod.validate_requested_model(bad)
            assert exc.value.status_code == 400

        # Allowlist enforcement
        monkeypatch.setattr(upload_mod.settings, "ALLOWED_MODELS", ["gemma4:e4b"])
        assert upload_mod.validate_requested_model("gemma4:e4b") == "gemma4:e4b"
        with pytest.raises(HTTPException) as denied:
            upload_mod.validate_requested_model("gemma4:31b-cloud")
        assert denied.value.status_code == 403

        # Non-dev multi-tenant rejects unauthorized :cloud overrides when ALLOWED_MODELS empty
        monkeypatch.setattr(upload_mod.settings, "ALLOWED_MODELS", [])
        monkeypatch.setattr(upload_mod.settings, "APP_ENV", "production")
        monkeypatch.setattr(upload_mod.settings, "LLM_BACKEND", "ollama")
        monkeypatch.setattr(upload_mod.settings, "MODEL", "gemma4:e4b")
        monkeypatch.setattr(upload_mod.settings, "MODEL_VISION", "gemma4:e4b")
        with pytest.raises(HTTPException) as cloud_denied:
            upload_mod.validate_requested_model("unauthorized:cloud")
        assert cloud_denied.value.status_code == 403
        assert upload_mod.validate_requested_model("gemma4:e4b") == "gemma4:e4b"

        # R2-L4: Non-dev production with non-ollama backend rejects arbitrary non-default paid models
        monkeypatch.setattr(upload_mod.settings, "LLM_BACKEND", "openrouter")
        monkeypatch.setattr(upload_mod.settings, "MODEL", "google/gemma-4-27b-it")
        monkeypatch.setattr(upload_mod.settings, "MODEL_VISION", "google/gemma-4-27b-it")
        with pytest.raises(HTTPException) as paid_denied:
            upload_mod.validate_requested_model("openai/gpt-5-pro", field_name="model")
        assert paid_denied.value.status_code == 403
        with pytest.raises(HTTPException) as paid_vis_denied:
            upload_mod.validate_requested_model("anthropic/claude-opus-4", field_name="vision_model")
        assert paid_vis_denied.value.status_code == 403
        assert (
            upload_mod.validate_requested_model("google/gemma-4-27b-it")
            == "google/gemma-4-27b-it"
        )

    @pytest.mark.asyncio
    async def test_backend_orchestrator_zero_text_container_with_embedded_images(
        self, tmp_path, monkeypatch
    ):
        from app.agent import orchestrator as orch_mod
        from app.agent.prompt_router import PromptRouter

        fake_pptx = tmp_path / "slides_only.pptx"
        fake_pptx.write_bytes(b"PK\x03\x04dummy")
        out_pptx = tmp_path / "slides_only_vi.pptx"

        recon_calls: list[dict] = []

        def _fake_reconstruct(
            file_type,
            file_path,
            segments,
            output_path,
            target_lang=None,
            *,
            layout_mode="publish",
            strict_layout=None,
            translate_embedded_images=False,
            source_lang=None,
            image_translate_fn=None,
        ):
            recon_calls.append(
                {
                    "translate_embedded_images": translate_embedded_images,
                    "has_fn": callable(image_translate_fn),
                    "source_lang": source_lang,
                    "layout_mode": layout_mode,
                }
            )
            Path(output_path).write_bytes(b"PK\x03\x04out")
            return output_path

        monkeypatch.setattr(orch_mod, "extract_document", lambda _ft, _fp: [])
        monkeypatch.setattr(orch_mod, "reconstruct_document", _fake_reconstruct)

        mm = MagicMock()
        mm.ensure_model = AsyncMock()
        tr = MagicMock()
        tr.client = MagicMock()
        tr.router = PromptRouter()
        tr.model = "gemma4:e4b"
        tr.translate_all = AsyncMock(return_value=0)

        orch = orch_mod.Orchestrator(mm, tr, model="gemma4:e4b")
        res_off = await orch.translate_file(
            file_path=str(fake_pptx),
            file_type="pptx",
            job_id="be-empty-off",
            output_path=str(out_pptx),
            source_lang="ja",
            target_lang="vi",
            translate_embedded_images=False,
        )
        assert res_off["status"] == "failed"

        res_on = await orch.translate_file(
            file_path=str(fake_pptx),
            file_type="pptx",
            job_id="be-empty-on",
            output_path=str(out_pptx),
            source_lang="ja",
            target_lang="vi",
            model="gemma4:e4b",
            layout_mode="strict",
            translate_embedded_images=True,
        )
        assert res_on["status"] == "completed", res_on
        tr.translate_all.assert_not_awaited()
        assert len(recon_calls) == 1
        assert recon_calls[0]["translate_embedded_images"] is True
        assert recon_calls[0]["has_fn"] is True
        assert recon_calls[0]["layout_mode"] == "strict"

    @pytest.mark.asyncio
    async def test_r2_l5_segments_and_xliff_forward_job_layout_mode(
        self, tmp_path, monkeypatch
    ):
        from io import BytesIO
        from fastapi import UploadFile
        from app.models import Job, SegmentReview
        from app.routes import segments as seg_mod
        from app.routes import xliff as xliff_mod
        from app import storage as storage_mod

        job = Job(
            id="jobs:r2l5",
            filename="report.docx",
            file_type="docx",
            file_path="s3://uploads/report.docx",
            status="completed",
            owner_id="user:u1",
            source_lang="ja",
            target_lang="vi",
            layout_mode="strict",
        )
        seen_modes: list[str | None] = []

        def _fake_recon(ft, src, segs, out, **kw):
            seen_modes.append(kw.get("layout_mode"))
            Path(out).write_bytes(b"PK\x03\x04out")
            return out

        mock_st = MagicMock()
        mock_st.outputs_bucket = "outputs"
        mock_st.parse_s3_uri.return_value = ("uploads", "report.docx")
        mock_st.download_file.side_effect = lambda _b, _o, dst: Path(dst).write_bytes(
            b"PK\x03\x04in"
        )
        mock_st.upload_file.return_value = "s3://outputs/jobs:r2l5/out.docx"
        mock_st.get_object_stream.return_value = iter([b"PK\x03\x04out"])

        monkeypatch.setattr(storage_mod, "storage", mock_st)
        monkeypatch.setattr(seg_mod.settings, "TEMP_DIR", str(tmp_path))
        monkeypatch.setattr(xliff_mod.settings, "TEMP_DIR", str(tmp_path))
        monkeypatch.setattr(seg_mod, "get_job", AsyncMock(return_value=job))
        monkeypatch.setattr(
            seg_mod,
            "get_segments",
            AsyncMock(
                return_value=[
                    SegmentReview(
                        job_id="jobs:r2l5",
                        index=0,
                        source="こんにちは",
                        target="Xin chào",
                    )
                ]
            ),
        )
        from app.agent import extractor as ext_mod
        from app.agent import reconstructor as recon_mod

        monkeypatch.setattr(ext_mod, "extract_document", lambda *_a, **_kw: [{"text": "こんにちは"}])
        monkeypatch.setattr(recon_mod, "reconstruct_document", _fake_recon)
        monkeypatch.setattr(xliff_mod, "get_job", AsyncMock(return_value=job))
        monkeypatch.setattr(xliff_mod, "_enforce_upload_limit", AsyncMock())
        monkeypatch.setattr(xliff_mod, "extract_document", lambda *_a, **_kw: [{"text": "こんにちは"}])
        monkeypatch.setattr(
            xliff_mod,
            "import_xliff",
            lambda *_a, **_kw: [{"source": "こんにちは", "target": "Xin chào"}],
        )
        monkeypatch.setattr(xliff_mod, "detect_xliff_target_lang", lambda *_a, **_kw: "vi")
        monkeypatch.setattr(xliff_mod, "reconstruct_document", _fake_recon)
        monkeypatch.setattr(xliff_mod, "update_job", AsyncMock())

        req = MagicMock()
        user = {"id": "user:u1"}
        await seg_mod.reconstruct_from_editor(req, "jobs:r2l5", current_user=user)

        xlf_bytes = b'<?xml version="1.0" encoding="UTF-8"?><xliff version="2.1"/>'
        uf = UploadFile(filename="reviewed.xlf", file=BytesIO(xlf_bytes))
        await xliff_mod.reimport_job_xliff(req, "jobs:r2l5", file=uf, current_user=user)

        assert seen_modes == ["strict", "strict"]

def test_r2_l5_docs_and_r2_l6_env_example():
    app_root = Path(__file__).resolve().parents[2]
    env_ex = app_root / ".env.example"
    lines = [ln.strip() for ln in env_ex.read_text(encoding="utf-8").splitlines()]
    assert "OLLAMA_THINK=false" in lines
    assert "OLLAMA_THINK=true" not in lines

    for rel in (
        "docs/api_reference.md",
        "frontend/src/routes/(marketing)/api-docs/+page.svelte",
    ):
        doc_text = (app_root / rel).read_text(encoding="utf-8")
        for field in (
            "model",
            "vision_model",
            "vision_lane",
            "layout_mode",
            "translate_embedded_images",
        ):
            assert field in doc_text, f"Missing '{field}' in {rel}"
