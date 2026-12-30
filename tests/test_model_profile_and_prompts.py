"""Unit tests for ModelProfile, OllamaClient/OpenAICompat upgrades, ModelRouter vision,
compact & concise-rephrase prompts, Translator DTP omission, and CLI/Orchestrator parity.
"""

from __future__ import annotations

import base64
import json
import re
from dataclasses import FrozenInstanceError
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from click.testing import CliRunner

from infitrans.engine.prompt_router import (
    PromptRouter,
    build_compact_unit_prompt,
    build_concise_rephrase_prompt,
)
from infitrans.llm.model_profile import (
    TIER_CLOUD_LARGE,
    TIER_LOCAL_COMPACT,
    TIER_LOCAL_MID,
    ModelProfile,
    estimate_num_predict,
    resolve_model_profile,
)
from infitrans.llm.openai_compat import OpenAICompatClient, detect_image_media_type
from infitrans.ollama.client import OllamaClient


class TestModelProfile:
    """Verify 3-tier Gemma-4 / multi-tier model capability resolution and token bounds."""

    def test_cloud_large_profiles(self):
        for name in (
            "gemma4:31b-cloud",
            "kimi-k3:cloud",
            "qwen2.5:72b",
            "gpt-4o",
            "anthropic/claude-sonnet-4-5",
        ):
            prof = resolve_model_profile(name, is_vision=True)
            assert isinstance(prof, ModelProfile)
            assert prof.tier == TIER_CLOUD_LARGE
            assert prof.json_format is None
            assert prof.think is False
            assert prof.max_concurrent == 4
            assert prof.batch_units == 24
            assert prof.batch_max_chars == 4800
            assert prof.crop_batch_size == 10
            assert prof.attach_page_image_born_digital is False
            assert prof.prompt_profile == "compact"

        assert resolve_model_profile("gemma4:31b-cloud").is_cloud is True
        assert resolve_model_profile("qwen2.5:72b").is_cloud is False

    def test_local_mid_profiles(self):
        for name in ("gemma4:12b", "qwen2.5:14b", "gemma4:26b-a4b", "qwen3.5:27b"):
            prof = resolve_model_profile(name)
            assert prof.tier == TIER_LOCAL_MID
            assert prof.is_cloud is False
            assert prof.json_format == "json"
            assert prof.think is False
            assert prof.max_concurrent == 1
            assert prof.batch_units == 14
            assert prof.batch_max_chars == 2400
            assert prof.crop_batch_size == 6
            assert prof.attach_page_image_born_digital is False
            assert prof.prompt_profile == "compact"

    def test_local_compact_profiles(self):
        for name in (
            "gemma4:e4b",
            "gemma4-tuned:e4b",
            "gemma4:e2b",
            "qwen3:8b",
            "translategemma:4b",
            "gemma4:latest",
        ):
            prof = resolve_model_profile(name, is_vision=True)
            assert prof.tier == TIER_LOCAL_COMPACT
            assert prof.is_cloud is False
            assert prof.json_format == "json"
            assert prof.think is False
            assert prof.temperature == pytest.approx(0.1)
            assert prof.top_k == 20
            assert prof.top_p == pytest.approx(0.7)
            assert prof.repeat_penalty == pytest.approx(1.05)
            assert prof.max_concurrent == 1
            assert prof.batch_units == 8
            assert prof.batch_max_chars == 1200
            assert prof.crop_batch_size == 1
            assert prof.attach_page_image_born_digital is False
            assert prof.prompt_profile == "compact"

    def test_profile_is_frozen(self):
        prof = resolve_model_profile("gemma4:e4b")
        with pytest.raises(FrozenInstanceError):
            prof.max_concurrent = 99  # type: ignore[misc]

    def test_estimate_num_predict_bounded_and_monotonic(self):
        small = estimate_num_predict(1, 20, tier=TIER_LOCAL_COMPACT)
        med = estimate_num_predict(8, 600, tier=TIER_LOCAL_COMPACT)
        huge = estimate_num_predict(100, 50_000, tier=TIER_LOCAL_COMPACT)
        assert small == 256
        assert small < med < huge
        assert huge == 2048

        mid_huge = estimate_num_predict(100, 50_000, tier=TIER_LOCAL_MID)
        cloud_huge = estimate_num_predict(100, 50_000, tier=TIER_CLOUD_LARGE)
        assert mid_huge == 4096
        assert cloud_huge == 8192
        assert estimate_num_predict(1, 10, tier=TIER_CLOUD_LARGE) == 512


class TestLLMClientUpgrades:
    """Verify OllamaClient num_predict/think/fmt and OpenAICompatClient MIME auto-detection."""

    @pytest.mark.asyncio
    async def test_ollama_generate_sends_num_predict_think_and_fmt(self):
        captured: list[dict] = []

        class _Transport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                captured.append(json.loads(request.content))
                return httpx.Response(200, json={"response": '{"items":[]}'})

        client = OllamaClient("http://mock:11434")
        client._client = httpx.AsyncClient(
            transport=_Transport(), base_url="http://mock:11434"
        )
        try:
            out = await client.generate(
                "gemma4:e4b",
                "hello",
                temperature=0.1,
                think=False,
                num_predict=768,
                fmt="json",
            )
            assert out == '{"items":[]}'
            assert captured[0]["think"] is False
            assert captured[0]["format"] == "json"
            assert captured[0]["options"]["num_predict"] == 768

            # Backwards compatibility: omitting new params does not emit keys
            await client.generate("gemma4:31b-cloud", "hello")
            assert "format" not in captured[1]
            assert "think" not in captured[1]
            assert "num_predict" not in captured[1]["options"]
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_ollama_generate_400_format_fallback(self):
        seen: list[dict] = []

        class _Transport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                body = json.loads(request.content)
                seen.append(body)
                if "format" in body:
                    return httpx.Response(400, json={"error": "unsupported format"})
                return httpx.Response(200, json={"response": "ok"})

        client = OllamaClient("http://mock:11434")
        client._client = httpx.AsyncClient(
            transport=_Transport(), base_url="http://mock:11434"
        )
        try:
            out = await client.generate("gemma4:e4b", "hi", fmt="json")
            assert out == "ok"
            assert len(seen) == 2
            assert "format" in seen[0]
            assert "format" not in seen[1]
        finally:
            await client.close()

    def test_detect_image_media_type_magic_bytes(self):
        png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16).decode()
        jpg_b64 = base64.b64encode(b"\xff\xd8\xff\xe0" + b"\x00" * 16).decode()
        webp_b64 = base64.b64encode(b"RIFF\x24\x00\x00\x00WEBP" + b"\x00" * 8).decode()
        gif_b64 = base64.b64encode(b"GIF89a" + b"\x00" * 10).decode()

        assert detect_image_media_type(png_b64) == "image/png"
        assert detect_image_media_type(jpg_b64) == "image/jpeg"
        assert detect_image_media_type(webp_b64) == "image/webp"
        assert detect_image_media_type(gif_b64) == "image/gif"
        assert detect_image_media_type(f"data:image/webp;base64,{webp_b64}") == "image/webp"
        assert detect_image_media_type("not-valid-magic") == "image/jpeg"

    @pytest.mark.asyncio
    async def test_openai_compat_uses_detected_mime_and_num_predict(self):
        captured: list[dict] = []

        class _Transport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                captured.append(json.loads(request.content))
                if str(request.url).endswith("/messages"):
                    return httpx.Response(
                        200, json={"content": [{"type": "text", "text": "ok"}]}
                    )
                return httpx.Response(
                    200, json={"choices": [{"message": {"content": "ok"}}]}
                )

        png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16).decode()
        webp_b64 = base64.b64encode(b"RIFF\x24\x00\x00\x00WEBP" + b"\x00" * 8).decode()

        oai = OpenAICompatClient("https://api.openai.com/v1", "sk-test")
        oai._client = httpx.AsyncClient(transport=_Transport())
        try:
            await oai.generate(
                "gpt-4o",
                "translate",
                images=[png_b64, webp_b64],
                num_predict=512,
                fmt="json",
            )
            user_content = captured[0]["messages"][0]["content"]
            assert user_content[1]["image_url"]["url"].startswith("data:image/png;base64,")
            assert user_content[2]["image_url"]["url"].startswith("data:image/webp;base64,")
            assert captured[0]["max_tokens"] == 512
            assert captured[0]["response_format"] == {"type": "json_object"}
        finally:
            await oai.close()

        anth = OpenAICompatClient(
            "https://api.anthropic.com/v1",
            "sk-ant",
            auth_header="x-api-key",
            extra_headers={"anthropic-version": "2023-06-01"},
        )
        anth._client = httpx.AsyncClient(transport=_Transport())
        try:
            await anth.generate("claude-sonnet-4-5", "translate", images=[png_b64])
            anth_img = captured[1]["messages"][0]["content"][0]
            assert anth_img["source"]["media_type"] == "image/png"
        finally:
            await anth.close()


class TestPromptRouterCompactAndRephrase:
    """Verify compact role-grouped prompts, concise rephrase prompts, and DTP compatibility."""

    def test_build_visual_prompt_default_keeps_dtp_skill_and_supports_compact_profile(self):
        router = PromptRouter()
        full_p = router.build_visual_prompt("ja", "vi", "finance")
        compact_p = router.build_visual_prompt(
            "ja", "vi", "finance", prompt_profile="compact"
        )
        micro_p = router.build_visual_prompt(
            "ja", "vi", "finance", prompt_profile="micro"
        )
        assert "Designer Vision & DTP Layout Skill" in full_p
        assert "Designer Vision & DTP Layout Skill" not in compact_p
        assert "Designer Vision & DTP Layout Skill" not in micro_p
        assert len(micro_p) < len(compact_p) < len(full_p) // 5
        assert "Vietnamese (Tiếng Việt)" in compact_p
        assert "|||" not in compact_p and "{{" not in compact_p

    def test_build_compact_unit_prompt_role_grouped_and_no_pipe_tags(self):
        units = [
            {"id": 0, "role": "diagram_title", "text": "HROne様SSO構成案"},
            {"id": 1, "role": "heading", "text": "2025 Financial Highlights"},
            {"id": 2, "role": "table_header", "text": "FY25 ($6,759m)"},
            {"id": 3, "role": "body", "text": "③ <b>Frontend</b> grew +11.70%."},
            {"id": 4, "role": "footnote", "text": "Source: nab.com.au/annualreports"},
        ]
        prompt = PromptRouter.build_compact_unit_prompt(
            units,
            "ja",
            "vi",
            domain="finance",
            glossary_block="## GLOSSARY\n- 構成案 -> Đề xuất kiến trúc",
            doc_brief="SSO architecture & FY25 financial report.",
            profile="compact",
        )
        # Module-level alias produces identical output
        assert prompt == build_compact_unit_prompt(
            units,
            "ja",
            "vi",
            domain="finance",
            glossary_block="## GLOSSARY\n- 構成案 -> Đề xuất kiến trúc",
            doc_brief="SSO architecture & FY25 financial report.",
            profile="compact",
        )

        # Explicit full language names & 1-line Vietnamese anchor
        assert "Japanese" in prompt
        assert "Vietnamese (Tiếng Việt)" in prompt
        assert 'Example output: {"items":[{"id":0,"target":"Báo cáo tài chính năm 2025"}]}' in prompt

        # Role-grouped headings present
        assert "## Short diagram titles & labels (keep concise):" in prompt
        assert "## Headings:" in prompt
        assert "## Table headers & cells (keep concise):" in prompt
        assert "## Captions & footnotes:" in prompt
        assert "## Body prose:" in prompt

        # Standard [id] "text" entries — NEVER pipe-delimited inline tags like [0|H1|<=18ch]
        assert '[0] "HROne様SSO構成案"' in prompt
        assert '[3] "③ <b>Frontend</b> grew +11.70%."' in prompt
        assert not re.search(r"\[\d+\|", prompt)
        assert "|||" not in prompt
        assert "<c1>" in prompt and "<sup>" in prompt

    def test_build_concise_rephrase_prompt(self):
        items = [
            {
                "id": 7,
                "source": "システム構成案",
                "current": "Phương án đề xuất kiến trúc hệ thống tổng thể",
                "max_chars": 24,
            }
        ]
        prompt = build_concise_rephrase_prompt(
            items, "vi", glossary_block="## GLOSSARY\n- 構成案 -> Kiến trúc đề xuất"
        )
        assert "Vietnamese (Tiếng Việt)" in prompt
        assert "[7] max_chars=24" in prompt
        assert 'source: "システム構成案"' in prompt
        assert "Kiến trúc đề xuất" in prompt
        assert not re.search(r"\[\d+\|", prompt)
        assert '{"items":[{"id":0,"target":' in prompt


class TestTranslatorAndRouterAndCLIWiring:
    """Verify Translator DTP omission, ModelRouter vision cascade, and CLI/Orchestrator flags."""

    @pytest.mark.asyncio
    async def test_extract_document_context_passes_include_dtp_skill_false(self, tmp_path):
        from infitrans.engine.translator import Translator

        captured_calls: list[dict] = []

        class _FakeClient:
            async def generate(self, model, prompt, system=None, **kw):
                captured_calls.append({"system": system or "", **kw})
                return '{"document_brief":"Test brief","auto_glossary":[]}'

        tr = Translator(
            client=_FakeClient(),  # type: ignore[arg-type]
            model="gemma4:e4b",
            cache_db_path=str(tmp_path / "cache.db"),
        )
        segs = [
            {"text": "# システム設計書", "type": "title"},
            {"text": "認証サーバーの構成について説明します。", "type": "paragraph"},
            {"text": "認証サーバーはSAML 2.0を使用します。", "type": "paragraph"},
        ]
        brief, _ = await tr.extract_document_context(segs, source_lang="ja", target_lang="vi")
        assert brief == "Test brief"
        assert len(captured_calls) == 1
        assert "Designer Vision & DTP Layout Skill" not in captured_calls[0]["system"]
        assert len(captured_calls[0]["system"]) < 3500
        assert captured_calls[0]["think"] is False
        assert captured_calls[0]["fmt"] == "json"
        assert isinstance(captured_calls[0]["num_predict"], int)
        assert 256 <= captured_calls[0]["num_predict"] <= 2048

    @pytest.mark.asyncio
    async def test_translate_batch_uses_model_profile_think_false_and_num_predict(
        self, tmp_path, monkeypatch
    ):
        from infitrans.config import settings
        from infitrans.engine.translator import Translator

        monkeypatch.setattr(settings, "OLLAMA_THINK", True)
        seen_kwargs: list[dict] = []

        class _FakeClient:
            async def generate(self, model, prompt, system=None, **kw):
                seen_kwargs.append(kw)
                return "Xin chào thế giới"

        tr = Translator(
            client=_FakeClient(),  # type: ignore[arg-type]
            model="gemma4:e4b",
            cache_db_path=str(tmp_path / "cache2.db"),
        )
        await tr._init_cache()
        await tr.translate_batch(
            [{"text": "Hello world", "type": "paragraph"}],
            "docx",
            source_lang="en",
            target_lang="vi",
        )
        assert len(seen_kwargs) == 1
        assert seen_kwargs[0]["think"] is False
        assert isinstance(seen_kwargs[0]["num_predict"], int)
        assert 256 <= seen_kwargs[0]["num_predict"] <= 2048
        assert "fmt" not in seen_kwargs[0]

    @pytest.mark.asyncio
    async def test_bare_dollar_currency_rule_and_restoration(self, tmp_path):
        from infitrans.engine.translator import Translator, _restore_bare_dollar_currency

        text_prompt = PromptRouter().build_prompt("en", "vi", "general", "epub")
        assert "NEVER turn bare `$` into `USD`" in text_prompt

        assert (
            _restore_bare_dollar_currency(
                "Launch at $0/month and scale to $6,759m.",
                "Ra mắt ở mức 0 USD/tháng và mở rộng đến 6,759m USD.",
            )
            == "Ra mắt ở mức $0/tháng và mở rộng đến $6,759m."
        )
        # Explicit USD in source stays untouched
        assert (
            _restore_bare_dollar_currency("Price is 100 USD.", "Giá là 100 USD.")
            == "Giá là 100 USD."
        )

        class _FakeClient:
            async def generate(self, model, prompt, system=None, **kw):
                return "Chi phí 0 USD mỗi tháng"

        tr = Translator(
            client=_FakeClient(),  # type: ignore[arg-type]
            model="gemma4:e4b",
            cache_db_path=str(tmp_path / "cache_cur.db"),
        )
        await tr._init_cache()
        out = await tr.translate_batch(
            [{"text": "Cost $0 per month", "type": "paragraph"}],
            "epub",
            source_lang="en",
            target_lang="vi",
        )
        assert out[0]["translated_text"] == "Chi phí $0 mỗi tháng"

    def test_model_router_resolve_vision_cascade(self, monkeypatch):
        from infitrans.config import settings
        from infitrans.llm.model_router import ModelRouter

        monkeypatch.setattr(settings, "MODEL_VISION", "gemma4:31b-cloud")
        monkeypatch.setenv("MODEL_VISION_JA_VI_FINANCE", "gemma4:31b-cloud")
        monkeypatch.setenv("MODEL_VISION_JA_VI", "gemma4:e4b")
        monkeypatch.setenv("MODEL_VISION_JA", "gemma4-tuned:e4b")
        monkeypatch.setenv("MODEL_VISION_DOMAIN_LEGAL", "qwen3.5:27b")

        router = ModelRouter()
        assert router.resolve_vision("ja", "vi", "finance") == "gemma4:31b-cloud"
        assert router.resolve_vision("ja", "vi", "general") == "gemma4:e4b"
        assert router.resolve_vision("ja", "en", "general") == "gemma4-tuned:e4b"
        assert router.resolve_vision("en", "vi", "legal") == "qwen3.5:27b"
        assert router.resolve_vision("en", "vi", "general") == "gemma4:31b-cloud"
        routes = router.list_routes()
        assert routes["_default_vision"] == "gemma4:31b-cloud"
        assert routes["vision_ja_vi"] == "gemma4:e4b"

    def test_cli_translate_propagates_new_flags(self, tmp_path, monkeypatch):
        from infitrans import cli as cli_mod
        from infitrans.config import settings

        src = tmp_path / "note.txt"
        src.write_text("Hello world\n", encoding="utf-8")

        captured: dict = {}

        async def _fake_run_translate(**kw):
            captured.update(kw)
            return {
                "status": "completed",
                "output_path": str(tmp_path / "note_vi.txt"),
                "segments_count": 1,
                "duration_seconds": 0.1,
            }

        monkeypatch.setattr(cli_mod, "_run_translate", _fake_run_translate)
        orig_model = settings.MODEL
        orig_lane = settings.VISION_LANE

        runner = CliRunner()
        res = runner.invoke(
            cli_mod.cli,
            [
                "translate",
                "-f",
                str(src),
                "-s",
                "en",
                "-t",
                "vi",
                "--model",
                "gemma4:e4b",
                "--vision-model",
                "gemma4:31b-cloud",
                "--vision-lane",
                "measure",
                "--layout-mode",
                "strict",
                "--translate-embedded-images",
                "--json",
            ],
        )
        assert res.exit_code == 0, res.output
        assert captured["model"] == "gemma4:e4b"
        assert captured["vision_model"] == "gemma4:31b-cloud"
        assert captured["vision_lane"] == "measure"
        assert captured["layout_mode"] == "strict"
        assert captured["translate_embedded_images"] is True
        # Global settings were NOT mutated
        assert settings.MODEL == orig_model
        assert settings.VISION_LANE == orig_lane

        # Tri-state CLI default (flag omitted -> None; --no-translate-embedded-images -> False)
        captured.clear()
        res_auto = runner.invoke(
            cli_mod.cli,
            ["translate", "-f", str(src), "-s", "en", "-t", "vi", "--json"],
        )
        assert res_auto.exit_code == 0, res_auto.output
        assert captured["translate_embedded_images"] is None

        captured.clear()
        res_no = runner.invoke(
            cli_mod.cli,
            [
                "translate",
                "-f",
                str(src),
                "-s",
                "en",
                "-t",
                "vi",
                "--no-translate-embedded-images",
                "--json",
            ],
        )
        assert res_no.exit_code == 0, res_no.output
        assert captured["translate_embedded_images"] is False

    @pytest.mark.asyncio
    async def test_orchestrator_passes_per_job_model_and_layout_to_visual(
        self, tmp_path, monkeypatch
    ):
        from infitrans.config import settings
        from infitrans.engine import orchestrator as orch_mod
        from infitrans.engine import vision as vision_mod

        fake_png = tmp_path / "sample.png"
        fake_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
        out_png = tmp_path / "sample_vi.png"

        vision_calls: list[dict] = []

        async def _fake_translate_doc(**kw):
            vision_calls.append(kw)
            Path(kw["out_path"]).write_bytes(fake_png.read_bytes())
            return kw["out_path"], [{"text": "Hi", "translated_text": "Chào"}], []

        monkeypatch.setattr(vision_mod, "resolve_font", lambda *_a, **_kw: "/tmp/f.ttf")
        monkeypatch.setattr(vision_mod, "translate_document", _fake_translate_doc)

        mm = MagicMock()
        mm.ensure_model = AsyncMock()
        tr = MagicMock()
        tr.client = MagicMock()
        tr.router = PromptRouter()
        tr.model = "gemma4:31b-cloud"

        orig_vision_model = settings.MODEL_VISION
        orig_vision_lane = settings.VISION_LANE

        orch = orch_mod.Orchestrator(mm, tr, model="gemma4:31b-cloud")
        res = await orch.translate_file(
            file_path=str(fake_png),
            file_type="png",
            job_id="job-1",
            output_path=str(out_png),
            source_lang="en",
            target_lang="vi",
            model="gemma4:e4b",
            vision_lane="measure",
            layout_mode="strict",
            translate_embedded_images=True,
        )
        assert res["status"] == "completed"
        assert len(vision_calls) == 1
        assert vision_calls[0]["model"] == "gemma4:e4b"
        assert vision_calls[0]["layout_mode"] == "strict"
        assert vision_calls[0]["translate_embedded_images"] is True
        assert vision_calls[0]["vision_lane"] == "measure"
        assert "Designer Vision & DTP Layout Skill" not in vision_calls[0]["extra_rules"]
        assert len(vision_calls[0]["extra_rules"]) < 2500
        mm.ensure_model.assert_awaited_once_with("gemma4:e4b")
        # Global settings untouched
        assert settings.MODEL_VISION == orig_vision_model
        assert settings.VISION_LANE == orig_vision_lane

    @pytest.mark.asyncio
    async def test_orchestrator_builds_real_image_translate_fn_for_office_embedded_images(
        self, tmp_path, monkeypatch
    ):
        from PIL import Image
        from infitrans.engine import orchestrator as orch_mod
        from infitrans.engine import vision as vision_mod
        from infitrans.engine.raster_universal import UniversalTextBlock

        fake_docx = tmp_path / "doc.docx"
        fake_docx.write_bytes(b"PK\x03\x04dummy")
        out_docx = tmp_path / "doc_vi.docx"

        captured_recon: dict = {}
        read_region_calls: list[dict] = []

        async def _fake_read_regions(client, model, units, png_bytes, **kw):
            read_region_calls.append({"model": model, "count": len(units), **kw})
            return {u.id: "Bản dịch sơ đồ" for u in units}

        def _fake_extract(_ft, _fp):
            return [{"text": "Hello", "translated_text": "Xin chào", "type": "paragraph"}]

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
            captured_recon.update(
                {
                    "layout_mode": layout_mode,
                    "strict_layout": strict_layout,
                    "translate_embedded_images": translate_embedded_images,
                    "source_lang": source_lang,
                    "has_fn": callable(image_translate_fn),
                }
            )
            assert callable(image_translate_fn)
            blk = UniversalTextBlock(
                id=0,
                bbox=(10, 10, 100, 30),
                estimated_font_px=16.0,
            )
            im = Image.new("RGB", (120, 40), (255, 255, 255))
            res_map = image_translate_fn(im, [blk], "en", "vi")
            captured_recon["fn_result"] = res_map
            Path(output_path).write_bytes(b"PK\x03\x04out")
            return output_path

        monkeypatch.setattr(orch_mod, "extract_document", _fake_extract)
        monkeypatch.setattr(orch_mod, "reconstruct_document", _fake_reconstruct)
        monkeypatch.setattr(vision_mod, "read_regions", _fake_read_regions)

        mm = MagicMock()
        mm.ensure_model = AsyncMock()
        tr = MagicMock()
        tr.client = MagicMock()
        tr.router = PromptRouter()
        tr.model = "gemma4:e4b"
        tr.translate_all = AsyncMock(return_value=1)

        orch = orch_mod.Orchestrator(mm, tr, model="gemma4:e4b")
        res = await orch.translate_file(
            file_path=str(fake_docx),
            file_type="docx",
            job_id="job-docx-img",
            output_path=str(out_docx),
            source_lang="en",
            target_lang="vi",
            model="gemma4:e4b",
            layout_mode="strict",
            translate_embedded_images=True,
        )
        assert res["status"] == "completed"
        assert captured_recon["layout_mode"] == "strict"
        assert captured_recon["strict_layout"] is True
        assert captured_recon["translate_embedded_images"] is True
        assert captured_recon["source_lang"] == "en"
        assert captured_recon["has_fn"] is True
        assert captured_recon["fn_result"] == {0: "Bản dịch sơ đồ"}
        assert len(read_region_calls) == 1
        assert read_region_calls[0]["model"] == "gemma4:e4b"

    @pytest.mark.asyncio
    async def test_orchestrator_zero_text_container_allowed_when_embedded_images_enabled(
        self, tmp_path, monkeypatch
    ):
        from infitrans.engine import orchestrator as orch_mod

        fake_docx = tmp_path / "images_only.docx"
        fake_docx.write_bytes(b"PK\x03\x04dummy")
        out_docx = tmp_path / "images_only_vi.docx"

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
                    "segments": list(segments),
                    "translate_embedded_images": translate_embedded_images,
                    "has_fn": callable(image_translate_fn),
                    "source_lang": source_lang,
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

        # Default (embedded images disabled for DOCX): still fails cleanly
        res_disabled = await orch.translate_file(
            file_path=str(fake_docx),
            file_type="docx",
            job_id="job-empty-off",
            output_path=str(out_docx),
            source_lang="ja",
            target_lang="vi",
            translate_embedded_images=False,
        )
        assert res_disabled["status"] == "failed"
        assert "No translatable text" in (res_disabled["error"] or "")

        # With translate_embedded_images=True: proceeds cleanly without text translation
        res_enabled = await orch.translate_file(
            file_path=str(fake_docx),
            file_type="docx",
            job_id="job-empty-on",
            output_path=str(out_docx),
            source_lang="ja",
            target_lang="vi",
            model="gemma4:e4b",
            translate_embedded_images=True,
        )
        assert res_enabled["status"] == "completed", res_enabled
        assert res_enabled["segments_count"] == 0
        tr.translate_all.assert_not_awaited()
        assert len(recon_calls) == 1
        assert recon_calls[0]["translate_embedded_images"] is True
        assert recon_calls[0]["has_fn"] is True
        assert recon_calls[0]["source_lang"] == "ja"

    def test_env_example_ollama_think_default_false(self):
        env_ex = Path(__file__).resolve().parents[1] / ".env.example"
        lines = [ln.strip() for ln in env_ex.read_text(encoding="utf-8").splitlines()]
        assert "OLLAMA_THINK=false" in lines
        assert "OLLAMA_THINK=true" not in lines


class TestMirrorParityAndZeroForbiddenTokens:
    """Enforce 1:1 CLI <-> Backend mirror parity on owned LLM/Prompt modules."""

    @staticmethod
    def _norm(src: str) -> str:
        return (
            src.replace("from infitrans.engine.", "from app.agent.")
            .replace("from infitrans.engine import", "from app.agent import")
            .replace("import infitrans.engine.", "import app.agent.")
            .replace("from infitrans.", "from app.")
        )

    def test_owned_mirrors_match_cli_backend(self):
        repo_root = Path(__file__).resolve().parents[2]
        cli_pkg = repo_root / "InfiTransCLI" / "infitrans"
        be_pkg = repo_root / "file_translated_app" / "backend" / "app"
        if not be_pkg.is_dir():
            pytest.skip("Backend mirror not present in standalone CLI checkout")

        pairs = [
            (cli_pkg / "llm" / "model_profile.py", be_pkg / "llm" / "model_profile.py"),
            (cli_pkg / "ollama" / "client.py", be_pkg / "ollama" / "client.py"),
            (cli_pkg / "llm" / "openai_compat.py", be_pkg / "llm" / "openai_compat.py"),
            (cli_pkg / "llm" / "model_router.py", be_pkg / "llm" / "model_router.py"),
            (cli_pkg / "engine" / "prompt_router.py", be_pkg / "agent" / "prompt_router.py"),
        ]
        for cli_f, be_f in pairs:
            assert be_f.read_text(encoding="utf-8") == self._norm(
                cli_f.read_text(encoding="utf-8")
            ), f"Parity drift between {cli_f} and {be_f}"
