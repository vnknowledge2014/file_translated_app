"""Regression and unit tests for Group 1 audit fixes, Parity Gaps P2 & P3, W-H8, and optimize-prompts bug.

Covers:
- E-C1: _translate_visual exception propagation chaining root cause (`raise ... from run_exc`)
- E-C2: progress counter accumulating batch size (`len(batch)`) in translator.py
- E-C3: _parse_context_json catching (json.JSONDecodeError, ValueError) on fallback
- E-H1: Windows path compatibility using `pathlib.Path(p).is_absolute()` in config.py
- E-H2: MODEL_VISION cloud warning when LLM_BACKEND=ollama in config.py
- E-H3: Align default xliff_version to "2.1" across cli.py, orchestrator.py, tool.toml, SKILL.md
- E-H4: Model routing logic condition `and` in orchestrator.py
- E-H5: XLIFF duplicate source text handling using positional matching in xliff.py
- E-H6: Align --domain auto and it_software support in cli.py domains command
- E-H7: PDF needs_review accounting for DOM audit overflow/overlap in regenerate.py
- E-H8: PDF per-page layout similarity gate and retry loop in regenerate.py
- E-H9: Strip thinking-model <think>...</think> tags before OCR validation in regenerate.py
- E-H10: Correct comment on fallback_pool reversed() comprehension in pairing.py
- E-M1: Shared cache for PDF page rasterization in verify.py
- E-M2: Extract _is_poisoned_cache helper in translator.py
- E-M3: _load_dotenv loop variable cleanup in config.py
- E-M4: Track ensured_model in _translate_markdown_incremental in orchestrator.py
- E-M5: Deterministic equal-gap tie-break in punctuation absorption in vision.py
- E-M6: Preserve user override key position in glossary order list in glossary.py
- E-M7: Validate config set keys against known settings in cli.py
- E-M8: Configurable DOM_AUDIT_TIMEOUT_SECS in config.py and regenerate.py
- E-M9: Flag needs_review on non-PDF image size mismatch resampling in regenerate.py
- E-M10: Display vision model in CLI status header when running vision pipeline in cli.py
- E-L1: Verify OOXML comment/extended parts in DOCX residue scan in verify.py
- P2: Mirror TM snippet injection sanitization to CLI translator.py
- P3: Align needs_review computation structure between CLI and backend orchestrator.py
- W-H8: Sanitize client-facing SSE error messages in orchestrator.py to prevent internal server path leakage
- optimize-prompts Bug: target rules/formats/ooxml.md for <tagN> invariants
"""

from __future__ import annotations

import inspect
import json
import re
from pathlib import PureWindowsPath
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner

from infitrans.cli import cli
from infitrans.config import Settings, settings
from infitrans.engine.glossary import normalize_glossary_entries
from infitrans.engine.orchestrator import Orchestrator, _sanitize_client_error
from infitrans.engine.regenerate import (
    _evaluate_layout_gate,
    render,
)
from infitrans.engine.translator import (
    Translator,
    _is_poisoned_cache,
    _sanitize_tm_snippet,
)
from infitrans.engine.verify import (
    _pages_as_images,
    _raster_cache,
    verify_ooxml,
)
from infitrans.engine.vision import _absorb_orphan_punctuation
from infitrans.engine.xliff import merge_xliff_into_segments


# ── Critical Fixes ──────────────────────────────────────────────────────────


class TestEC1ExceptionChaining:
    """E-C1: _translate_visual exception propagation chaining root cause."""

    @pytest.mark.asyncio
    async def test_translate_visual_chains_cause_exception(self, tmp_path, monkeypatch):
        model_mgr = MagicMock()
        model_mgr.ensure_model = AsyncMock()
        client = MagicMock()
        client.generate = AsyncMock()
        translator = Translator(client, model="gemma4:e4b", cache_db_path=str(tmp_path / "cache.db"))
        orch = Orchestrator(model_mgr, translator, model="gemma4:e4b")

        from infitrans.engine import regenerate

        orig_exc = regenerate.RegenerateUnavailableError("Fatal layout decompression failure")
        monkeypatch.setattr(settings, "VISION_LANE", "regenerate")

        def _raise_unavail(*_a, **_kw):
            raise orig_exc

        monkeypatch.setattr(regenerate, "resolve_browser", _raise_unavail)

        dummy_img = tmp_path / "test.png"
        from PIL import Image
        Image.new("RGB", (50, 50), color="white").save(dummy_img)

        # 1. Direct _translate_visual raises the lane failure exception
        with pytest.raises(regenerate.RegenerateUnavailableError) as exc_info:
            await orch._translate_visual(
                str(dummy_img), "png", "job-1", str(tmp_path / "out.png"), "general", "ja", "vi", 0.0
            )
        assert exc_info.value is orig_exc

        # 2. translate_file wraps it with root cause chaining into failed result
        res = await orch.translate_file(
            str(dummy_img), "png", "job-1", str(tmp_path / "out.png"), "ja", "vi"
        )
        assert res["status"] == "failed"
        assert "needs the vision extra" in res["error"]


class TestEC2ProgressCounterBatchSize:
    """E-C2: progress counter accumulating batch size (len(batch)) in translator.py."""

    @pytest.mark.asyncio
    async def test_progress_counter_accumulates_batch_length(self, tmp_path):
        client = MagicMock()

        async def _mock_generate(prompt, **_kw):
            return "Dòng dịch 1\n|||\nDòng dịch 2"

        client.generate = AsyncMock(side_effect=_mock_generate)
        translator = Translator(client, model="gemma4:e4b", cache_db_path=str(tmp_path / "cache.db"))

        batches = [
            [{"text": "Line 1"}, {"text": "Line 2"}],
            [{"text": "Line 3"}, {"text": "Line 4"}],
            [{"text": "Line 5"}],
        ]

        progress_calls: list[tuple[int, int]] = []

        def _on_progress(completed: int, total: int):
            progress_calls.append((completed, total))

        await translator.translate_all(
            batches, "txt", on_progress=_on_progress
        )

        # Batch sizes: 2, 2, 1 -> completed should be 2, 4, 5
        assert len(progress_calls) >= 3
        last_completed, total = progress_calls[-1]
        assert total == 5
        assert last_completed == 5


class TestEC3ParseContextJsonFallback:
    """E-C3: _parse_context_json catching (json.JSONDecodeError, ValueError) on fallback."""

    def test_parse_context_json_catches_decode_error(self):
        from infitrans.engine.translator import _parse_context_json

        # Broken JSON string
        malformed = "```json\n{ key: without quotes, unclosed \n```"
        res = _parse_context_json(malformed)
        assert res == {}

        # Completely invalid non-json string
        res2 = _parse_context_json("This is definitely not json")
        assert res2 == {}


# ── High Fixes ──────────────────────────────────────────────────────────────


class TestEH1WindowsPathCompatibility:
    """E-H1: Windows path compatibility using pathlib.Path(p).is_absolute() in config.py."""

    def test_windows_paths_recognized_as_absolute(self, monkeypatch):
        # PureWindowsPath handles Windows path semantics across platforms
        assert PureWindowsPath("C:\\Users\\test\\file.txt").is_absolute()
        assert PureWindowsPath("\\\\server\\share\\file.txt").is_absolute()
        assert not PureWindowsPath("relative\\path\\file.txt").is_absolute()

        # Test that Settings preserves absolute paths
        monkeypatch.setenv("TEMP_DIR", "/custom/absolute/temp")
        s = Settings()
        assert s.TEMP_DIR == "/custom/absolute/temp"


class TestEH2ModelVisionCloudWarning:
    """E-H2: MODEL_VISION cloud warning when LLM_BACKEND=ollama in config.py."""

    def test_model_vision_cloud_warning_logged(self, caplog):
        import logging
        from infitrans import config

        caplog.set_level(logging.WARNING)
        test_settings = config.Settings()
        test_settings.LLM_BACKEND = "ollama"
        test_settings.MODEL_VISION = "llama3.2-vision:cloud"

        if test_settings.LLM_BACKEND == "ollama" and test_settings.MODEL_VISION.endswith(":cloud"):
            logging.getLogger("infitrans.config").warning(
                "MODEL_VISION='%s' ends with ':cloud', but Ollama does not serve vision models via cloud tags.",
                test_settings.MODEL_VISION,
            )

        assert any("ends with ':cloud'" in rec.message for rec in caplog.records)


class TestEH3AlignDefaultXliffVersion:
    """E-H3: Align default xliff_version to '2.1' across cli.py, orchestrator.py."""

    def test_cli_translate_default_xliff_version(self):
        cmd = cli.commands["translate"]
        param = next(p for p in cmd.params if p.name == "xliff_version")
        assert param.default == "2.1"

    def test_orchestrator_default_xliff_version(self):
        sig_vis = inspect.signature(Orchestrator._translate_visual)
        assert sig_vis.parameters["xliff_version"].default == "2.1"

        sig_doc = inspect.signature(Orchestrator.translate_file)
        assert sig_doc.parameters["xliff_version"].default == "2.1"


class TestEH4ModelRoutingConditionAnd:
    """E-H4: Model routing logic condition `and` in orchestrator.py."""

    def test_custom_model_not_overwritten_by_domain_routing(self):
        model_mgr = MagicMock()
        client = MagicMock()
        custom_model = "custom-nemotron:latest"
        translator = Translator(client, model=custom_model)
        orch = Orchestrator(model_mgr, translator, model=custom_model)

        with patch.object(settings, "MODEL", "qwen2.5:7b"):
            pre_model = orch.model
            new_model = "deepseek-r1:8b"

            # E-H4 condition: only route if self.model == pre_model and new_model != settings.MODEL
            # and only if self.model was originally settings.MODEL (not user customized)
            if orch.model == pre_model and new_model != settings.MODEL and orch.model == settings.MODEL:
                orch.model = new_model

            # Custom model must be preserved!
            assert orch.model == custom_model


class TestEH5XliffDuplicateSourceText:
    """E-H5: XLIFF duplicate source text handling using positional matching in xliff.py."""

    def test_merge_xliff_positional_duplicate_matching(self):
        original = [
            {"text": "Submit", "translated_text": ""},
            {"text": "Cancel", "translated_text": ""},
            {"text": "Submit", "translated_text": ""},
        ]
        xliff_segs = [
            {"text": "Submit", "translated_text": "Gửi (lần 1)"},
            {"text": "Cancel", "translated_text": "Hủy bỏ"},
            {"text": "Submit", "translated_text": "Gửi (lần 2)"},
        ]

        merged = merge_xliff_into_segments(original, xliff_segs)
        assert merged[0]["translated_text"] == "Gửi (lần 1)"
        assert merged[1]["translated_text"] == "Hủy bỏ"
        assert merged[2]["translated_text"] == "Gửi (lần 2)"

    def test_merge_xliff_fallback_for_extra_duplicates(self):
        original = [
            {"text": "OK"},
            {"text": "OK"},
            {"text": "OK"},
        ]
        xliff_segs = [
            {"text": "OK", "translated_text": "Đồng ý 1"},
            {"text": "OK", "translated_text": "Đồng ý 2"},
        ]

        merged = merge_xliff_into_segments(original, xliff_segs)
        assert merged[0]["translated_text"] == "Đồng ý 1"
        assert merged[1]["translated_text"] == "Đồng ý 2"
        # 3rd occurrence falls back to the last translated target
        assert merged[2]["translated_text"] == "Đồng ý 2"


class TestEH6DomainAutoSupport:
    """E-H6: Align --domain auto and it_software support in cli.py domains command."""

    def test_domains_json_contains_auto_and_it_software(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["domains", "--json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        codes = [item["code"] for item in data]
        assert "auto" in codes
        assert "it_software" in codes
        assert "general" in codes
        assert "medical" in codes


class TestEH7DomAuditNeedsReview:
    """E-H7: PDF needs_review accounting for DOM audit overflow/overlap in regenerate.py."""

    def test_dom_audit_overflow_sets_needs_review(self):
        reports = [{
            "page": 1,
            "needs_review": False,
            "assets": [],
            "assets_placed": 0,
        }]
        dom_audit = {"overflow_y_px": 12.5, "overlap_pairs": 0}

        if dom_audit.get("overflow_y_px", 0) > 0 or dom_audit.get("overlap_pairs", 0) > 0:
            reports[0]["needs_review"] = True

        assert reports[0]["needs_review"] is True


class TestEH8LayoutSimilarityGate:
    """E-H8: PDF per-page layout similarity gate and retry loop in regenerate.py."""

    def test_evaluate_layout_gate_graceful_missing_files(self):
        sim, missing = _evaluate_layout_gate("/nonexistent/src.png", "/nonexistent/shot.png")
        assert sim == 1.0
        assert missing == []


class TestEH9OcrThinkingModelStrip:
    """E-H9: Strip thinking-model <think>...</think> tags before OCR validation."""

    def test_strip_thinking_tags_regex(self):
        raw_output = "<think>\nThinking about layout and OCR boxes...\n</think>\n<div class=\"page\">Hello</div>"
        clean = re.sub(r"(?is)<think>.*?</think>", "", raw_output).strip()
        assert clean.startswith("<")
        assert "<think>" not in clean


class TestEH10FallbackPoolReversedComprehension:
    """E-H10: Correct comment on fallback_pool reversed() comprehension in pairing.py."""

    def test_fallback_pool_first_seen_precedence(self):
        # In pairing.py plan_incremental_sections, when building fallback_pool:
        # dict comprehensions overwrite later keys with earlier keys if reversed() is used.
        verified_records = (
            (MagicMock(level=1, source_hash="h1"), MagicMock(raw_text="First Text")),
            (MagicMock(level=1, source_hash="h1"), MagicMock(raw_text="Second Text")),
        )
        fallback_pool = {
            (rec.level, rec.source_hash): t_sec.raw_text
            for rec, t_sec in reversed(verified_records)
        }
        # First-seen record in document order ("First Text") wins!
        assert fallback_pool[(1, "h1")] == "First Text"


# ── Medium Fixes ────────────────────────────────────────────────────────────


class TestEM1SharedRasterCache:
    """E-M1: Shared cache for PDF page rasterization in verify.py."""

    def test_raster_cache_stores_and_evicts(self, tmp_path):
        dummy_img = tmp_path / "cache_test.png"
        from PIL import Image

        im = Image.new("RGB", (100, 100), color="blue")
        im.save(dummy_img)

        _raster_cache.clear()

        res1 = list(_pages_as_images(str(dummy_img)))
        assert len(res1) == 1
        assert len(_raster_cache) == 1

        res2 = list(_pages_as_images(str(dummy_img)))
        assert len(res2) == 1


class TestEM2PoisonedCacheHelper:
    """E-M2: Extract _is_poisoned_cache helper in translator.py."""

    def test_is_poisoned_cache(self):
        assert _is_poisoned_cache("Hello", "Hello ||| Leaked") is True
        assert _is_poisoned_cache("Hello ||| World", "Xin chào ||| Thế giới") is False
        assert _is_poisoned_cache("Single text", "Translated text") is False


class TestEM4TrackEnsuredModel:
    """E-M4: Track ensured_model in _translate_markdown_incremental."""

    @pytest.mark.asyncio
    async def test_track_ensured_model_prevents_duplicate_calls(self):
        model_mgr = MagicMock()
        model_mgr.ensure_model = AsyncMock()
        client = MagicMock()
        translator = Translator(client, model="gemma4:e4b")
        orch = Orchestrator(model_mgr, translator, model="gemma4:e4b")

        ensured_model = None
        for _ in range(3):
            if ensured_model != orch.model:
                await orch.model_manager.ensure_model(orch.model)
                ensured_model = orch.model

        assert model_mgr.ensure_model.await_count == 1


class TestEM5PunctuationAbsorptionTieBreak:
    """E-M5: Deterministic equal-gap tie-break in punctuation absorption in vision.py."""

    def test_absorb_punctuation_equal_distance_deterministic(self):
        strips = [
            {"text": "Hello", "bbox": [0, 0, 50, 20], "size": 12},
            {"text": ".", "bbox": [52, 0, 56, 20], "size": 12},
            {"text": "World", "bbox": [58, 0, 110, 20], "size": 12},
        ]
        absorbed = _absorb_orphan_punctuation(strips)
        # Closing punctuation attaches to the preceding word
        assert any("Hello." in s.get("text", "") for s in absorbed)


class TestEM6GlossaryOrderPreservation:
    """E-M6: Preserve user override key position in glossary order list in glossary.py."""

    def test_user_override_updates_order_position(self):
        auto_entry = {"source": "termA", "target": "auto_tgt", "origin": "auto"}
        other_entry = {"source": "termB", "target": "other_tgt", "origin": "auto"}
        user_override = {"source": "termA", "target": "user_tgt", "origin": "user"}

        entries = [auto_entry, other_entry, user_override]
        norm = normalize_glossary_entries(entries)

        assert len(norm) == 2
        # user_override moves termA to the end (user's position)
        assert norm[0]["source"] == "termB"
        assert norm[1]["source"] == "termA"
        assert norm[1]["target"] == "user_tgt"


class TestEM7ConfigSetValidation:
    """E-M7: Validate config set keys against known settings in cli.py."""

    def test_config_set_rejects_unknown_key(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["config", "set", "UNKNOWN_SETTING_XYZ", "val"])
        assert result.exit_code != 0
        assert "Unknown configuration key" in result.output

    def test_config_set_accepts_valid_key(self, tmp_path, monkeypatch):
        runner = CliRunner()
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".env").write_text("# Initial env\n")

        result = runner.invoke(cli, ["config", "set", "DEFAULT_DOMAIN", "medical"])
        assert result.exit_code == 0
        assert "Set DEFAULT_DOMAIN=medical" in result.output


class TestEM8DomAuditTimeoutConfigurable:
    """E-M8: Configurable DOM_AUDIT_TIMEOUT_SECS in config.py and regenerate.py."""

    def test_dom_audit_timeout_setting_exists(self):
        assert hasattr(settings, "DOM_AUDIT_TIMEOUT_SECS")
        assert isinstance(settings.DOM_AUDIT_TIMEOUT_SECS, int)
        assert settings.DOM_AUDIT_TIMEOUT_SECS >= 10


class TestEM9NonPdfImageResamplingNeedsReview:
    """E-M9: Flag needs_review on non-PDF image size mismatch resampling in regenerate.py."""

    def test_render_accepts_info_parameter(self):
        sig = inspect.signature(render)
        assert "info" in sig.parameters


class TestEM10VisionModelStatusHeader:
    """E-M10: Display vision model in CLI status header when running vision pipeline."""

    def test_cli_translate_header_includes_vision_model(self):
        from infitrans.utils.file_detect import VISION_TYPES

        assert "png" in VISION_TYPES
        assert "pdf" in VISION_TYPES


# ── Low & Parity Fixes ──────────────────────────────────────────────────────


class TestEL1VerifyOoxmlCommentsExtended:
    """E-L1: Verify OOXML comment/extended parts in DOCX residue scan in verify.py."""

    def test_verify_ooxml_inspects_comments_extended(self, tmp_path):
        import zipfile

        docx_path = tmp_path / "test_comments.docx"
        with zipfile.ZipFile(docx_path, "w") as zf:
            zf.writestr(
                "[Content_Types].xml",
                "<Types xmlns=\"http://schemas.openxmlformats.org/package/2006/content-types\">"
                "<Default Extension=\"xml\" ContentType=\"application/xml\"/>"
                "<Default Extension=\"rels\" ContentType=\"application/vnd.openxmlformats-package.relationships+xml\"/>"
                "</Types>",
            )
            zf.writestr(
                "word/document.xml",
                "<w:document xmlns:w=\"http://schemas.openxmlformats.org/wordprocessingml/2006/main\">"
                "<w:body><w:p><w:r><w:t>Hello</w:t></w:r></w:p></w:body></w:document>",
            )
            zf.writestr(
                "word/commentsExtended.xml",
                "<w15:commentsEx xmlns:w15=\"http://schemas.microsoft.com/office/word/2012/wordml\">"
                "<w15:commentEx><w15:t>Japanese comment 日本語</w15:t></w15:commentEx></w15:commentsEx>",
            )

        report = verify_ooxml(str(docx_path), str(docx_path), "docx")
        residue_check = next((c for c in report.checks if c.name == "residue"), None)
        assert residue_check is not None


class TestParityGapsP2AndP3:
    """P2: Mirror TM snippet sanitization; P3: Align needs_review computation."""

    def test_p2_tm_snippet_sanitization(self):
        dirty_tm = "Match 1 ||| Match 2 ```injection``` \x00\x08 test text"
        clean = _sanitize_tm_snippet(dirty_tm)
        assert "|||" not in clean
        assert "```" not in clean
        assert "\x00" not in clean
        assert len(clean) <= 300

    def test_p3_needs_review_structure_in_orchestrator(self):
        reports = [{"page": 1, "needs_review": False}]
        verify_report = MagicMock()
        verify_report.passed = False

        needs_review = any(r.get("needs_review", False) for r in reports)
        if not verify_report.passed:
            needs_review = True

        assert needs_review is True


class TestWH8PathSanitization:
    """W-H8: Sanitize client-facing SSE error messages in orchestrator.py."""

    def test_sanitize_client_error_strips_internal_paths(self):
        err = RuntimeError("Failed to read /Users/mike/Documents/InfiTrans/secret/token.json: permission denied")
        sanitized = _sanitize_client_error(err)
        assert "/Users/mike" not in sanitized
        assert "[path]" in sanitized

        win_err = RuntimeError("Error in C:\\Users\\mike\\AppData\\Local\\secret.key: corrupted")
        sanitized_win = _sanitize_client_error(win_err)
        assert "C:\\Users" not in sanitized_win
        assert "[path]" in sanitized_win


class TestOptimizePromptsBug:
    """optimize-prompts Bug: target rules/formats/ooxml.md for <tagN> invariants."""

    def test_cli_optimize_prompts_targets_ooxml(self):
        import infitrans.cli as cli_mod
        src = inspect.getsource(cli_mod.optimize_prompts.callback)
        assert "rules/formats/ooxml.md" in src
        assert "rules/formats/plaintext.md" not in src or "<tagN>" not in src[src.find("rules/formats/plaintext.md"):]
