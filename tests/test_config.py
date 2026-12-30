"""Tests for infitrans.config — Settings."""

from infitrans.config import Settings


class TestSettings:
    """Feature: Load config from .env file and env vars with defaults."""

    def test_default_ollama_url(self, monkeypatch):
        """Scenario: No env var → default URL (unset any .env value first)"""
        monkeypatch.delenv("OLLAMA_URL", raising=False)
        settings = Settings()
        assert settings.OLLAMA_URL == "http://ollama:11434"

    def test_env_override_ollama_url(self, monkeypatch):
        """Scenario: Env var set → overrides default"""
        monkeypatch.setenv("OLLAMA_URL", "http://localhost:11434")
        settings = Settings()
        assert settings.OLLAMA_URL == "http://localhost:11434"

    def test_default_output_dir(self, monkeypatch):
        monkeypatch.delenv("OUTPUT_DIR", raising=False)
        settings = Settings()
        assert settings.OUTPUT_DIR.endswith("output")

    def test_env_override_output_dir(self, monkeypatch):
        monkeypatch.setenv("OUTPUT_DIR", "/tmp/my_output")
        settings = Settings()
        assert settings.OUTPUT_DIR == "/tmp/my_output"

    def test_supported_file_types(self):
        settings = Settings()
        assert "docx" in settings.SUPPORTED_TYPES
        assert "xlsx" in settings.SUPPORTED_TYPES
        assert "pptx" in settings.SUPPORTED_TYPES
        assert "epub" in settings.SUPPORTED_TYPES
        assert "pdf" in settings.SUPPORTED_TYPES
        # PDF and images are handled by the vision pipeline.
        assert "png" in settings.SUPPORTED_TYPES
        # Native vector & web formats (Option 2A).
        assert "svg" in settings.SUPPORTED_TYPES
        assert "html" in settings.SUPPORTED_TYPES
        assert "htm" in settings.SUPPORTED_TYPES
        assert len(settings.SUPPORTED_TYPES) == 16

    def test_layout_mode_and_embedded_images_defaults(self, monkeypatch):
        import pytest
        from infitrans.config import resolve_translate_embedded_images

        monkeypatch.delenv("LAYOUT_MODE", raising=False)
        monkeypatch.delenv("TRANSLATE_EMBEDDED_IMAGES", raising=False)
        monkeypatch.delenv("OLLAMA_THINK", raising=False)
        monkeypatch.delenv("ALLOWED_MODELS", raising=False)
        s = Settings()
        assert s.LAYOUT_MODE == "publish"
        # Tri-state Option 1A default: None -> True for PDF, False for Office/EPUB
        assert s.TRANSLATE_EMBEDDED_IMAGES is None
        assert resolve_translate_embedded_images(None, "pdf", s.TRANSLATE_EMBEDDED_IMAGES) is True
        assert resolve_translate_embedded_images(None, "docx", s.TRANSLATE_EMBEDDED_IMAGES) is False
        assert resolve_translate_embedded_images(False, "pdf", s.TRANSLATE_EMBEDDED_IMAGES) is False
        assert resolve_translate_embedded_images(True, "docx", s.TRANSLATE_EMBEDDED_IMAGES) is True
        # L6: OLLAMA_THINK defaults to False, explicit env honored
        assert s.OLLAMA_THINK is False
        assert s.ALLOWED_MODELS == []

        monkeypatch.setenv("LAYOUT_MODE", "strict")
        monkeypatch.setenv("TRANSLATE_EMBEDDED_IMAGES", "true")
        monkeypatch.setenv("OLLAMA_THINK", "true")
        monkeypatch.setenv("ALLOWED_MODELS", "gemma4:e4b, gemma4:31b-cloud")
        s2 = Settings()
        assert s2.LAYOUT_MODE == "strict"
        assert s2.TRANSLATE_EMBEDDED_IMAGES is True
        assert s2.OLLAMA_THINK is True
        assert s2.ALLOWED_MODELS == ["gemma4:e4b", "gemma4:31b-cloud"]

        monkeypatch.setenv("TRANSLATE_EMBEDDED_IMAGES", "false")
        assert Settings().TRANSLATE_EMBEDDED_IMAGES is False

        monkeypatch.setenv("TRANSLATE_EMBEDDED_IMAGES", "auto")
        assert Settings().TRANSLATE_EMBEDDED_IMAGES is None

        monkeypatch.setenv("LAYOUT_MODE", "invalid_mode")
        with pytest.raises(ValueError, match="LAYOUT_MODE"):
            Settings()

    # ── New settings from .env externalization ──

    def test_translation_temperature_default(self, monkeypatch):
        monkeypatch.delenv("TRANSLATION_TEMPERATURE", raising=False)
        settings = Settings()
        assert settings.TRANSLATION_TEMPERATURE == 0.3

    def test_translation_temperature_override(self, monkeypatch):
        monkeypatch.setenv("TRANSLATION_TEMPERATURE", "0.5")
        settings = Settings()
        assert settings.TRANSLATION_TEMPERATURE == 0.5

    def test_translation_num_ctx_default(self, monkeypatch):
        monkeypatch.delenv("TRANSLATION_NUM_CTX", raising=False)
        settings = Settings()
        assert settings.TRANSLATION_NUM_CTX == 16384

    def test_max_output_tokens_is_independent_of_num_ctx(self, monkeypatch):
        """Output length must not be derived from the input context window.

        openai_compat previously set max_tokens = min(num_ctx, 4096), so raising
        TRANSLATION_NUM_CTX to widen context silently capped completions and
        truncated long batches mid-response.
        """
        monkeypatch.delenv("MAX_OUTPUT_TOKENS", raising=False)
        monkeypatch.setenv("TRANSLATION_NUM_CTX", "131072")
        settings = Settings()
        assert settings.MAX_OUTPUT_TOKENS == 8192
        assert settings.MAX_OUTPUT_TOKENS != settings.TRANSLATION_NUM_CTX

    def test_max_inline_tags_default(self, monkeypatch):
        monkeypatch.delenv("MAX_INLINE_TAGS", raising=False)
        settings = Settings()
        assert settings.MAX_INLINE_TAGS == 8

    def test_max_segment_chars_default(self, monkeypatch):
        monkeypatch.delenv("MAX_SEGMENT_CHARS", raising=False)
        settings = Settings()
        assert settings.MAX_SEGMENT_CHARS == 500

    def test_batch_max_chars_default(self, monkeypatch):
        monkeypatch.delenv("BATCH_MAX_CHARS", raising=False)
        settings = Settings()
        assert settings.BATCH_MAX_CHARS == 3000

    def test_batch_max_segments_default(self, monkeypatch):
        monkeypatch.delenv("BATCH_MAX_SEGMENTS", raising=False)
        settings = Settings()
        assert settings.BATCH_MAX_SEGMENTS == 12

    def test_save_redline_diff_default_and_override(self, monkeypatch):
        monkeypatch.delenv("SAVE_REDLINE_DIFF", raising=False)
        assert Settings().SAVE_REDLINE_DIFF is False
        for truthy in ("true", "TRUE", "1", "yes", " true "):
            monkeypatch.setenv("SAVE_REDLINE_DIFF", truthy)
            assert Settings().SAVE_REDLINE_DIFF is True
        for falsy in ("false", "0", "no", ""):
            monkeypatch.setenv("SAVE_REDLINE_DIFF", falsy)
            assert Settings().SAVE_REDLINE_DIFF is False

    def test_gap_cua_m19_defaults_overrides_and_prod_guard(self, monkeypatch):
        import pytest

        s = Settings()
        assert s.GAP_CUA_BROWSER_ENABLED is False
        assert s.GAP_CUA_BROWSER_CDP_ENDPOINT.startswith("ws://127.0.0.1:9222")
        assert s.GAP_CUA_BROWSER_ALLOWED_HOSTS == ["127.0.0.1:8000", "localhost:5173"]
        assert s.GAP_CUA_MODEL_CONTEXT_ENABLED is True
        assert s.GAP_CUA_ALLOW_SCREENSHOTS is False
        assert s.GAP_CUA_MASK_SENSITIVE_FIELDS is True
        assert s.GAP_CUA_MAX_SCREENSHOT_BYTES == 2 * 1024 * 1024
        assert s.GAP_CUA_MAX_ACTIONS_PER_SESSION == 100
        assert s.GAP_CUA_SESSION_TIMEOUT_MS == 30_000
        assert s.GAP_CUA_COMPUTER_ENABLED is False
        assert s.GAP_CUA_COMPUTER_ISOLATION == "sandboxed"
        assert s.GAP_CUA_COMPUTER_DRIVER == "sandboxed"
        assert s.GAP_CUA_COMPUTER_ALLOW_LOCAL_DESKTOP is False
        assert s.GAP_CUA_COMPUTER_ALLOWED_APPS == ["LibreOffice", "Preview"]

        monkeypatch.setenv("GAP_CUA_BROWSER_ENABLED", "true")
        monkeypatch.setenv("GAP_CUA_COMPUTER_ENABLED", "true")
        monkeypatch.setenv("GAP_CUA_COMPUTER_ISOLATION", "local_desktop")
        monkeypatch.setenv("GAP_CUA_COMPUTER_ALLOW_LOCAL_DESKTOP", "true")
        monkeypatch.setenv("GAP_PROFILE", "dev")
        dev_s = Settings()
        assert dev_s.GAP_CUA_COMPUTER_ISOLATION == "local_desktop"
        with pytest.raises(ValueError, match="prod"):
            dev_s.validate_cua_config(profile="prod")

        monkeypatch.setenv("GAP_PROFILE", "prod")
        with pytest.raises(ValueError, match="prod"):
            Settings()

        monkeypatch.delenv("GAP_PROFILE", raising=False)
        monkeypatch.setenv("GAP_CUA_COMPUTER_ALLOWED_APPS", "1password")
        with pytest.raises(ValueError, match="denied"):
            Settings()

        monkeypatch.setenv("GAP_CUA_COMPUTER_ENABLED", "false")
        monkeypatch.setenv("GAP_CUA_BROWSER_CDP_ENDPOINT", "javascript:alert(1)")
        with pytest.raises(ValueError, match="CUA-003"):
            Settings()

    def test_gap_cua_mask_sensitive_fields_override(self, monkeypatch):
        monkeypatch.setenv("GAP_CUA_BROWSER_CDP_ENDPOINT", "ws://127.0.0.1:9222/devtools/browser/infitrans")
        monkeypatch.setenv("GAP_CUA_MASK_SENSITIVE_FIELDS", "false")
        assert Settings().GAP_CUA_MASK_SENSITIVE_FIELDS is False

