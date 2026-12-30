"""Tests for app.config — Settings."""

from app.config import Settings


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

    def test_default_max_workers(self, monkeypatch):
        monkeypatch.delenv("MAX_WORKERS", raising=False)
        settings = Settings()
        assert settings.MAX_WORKERS == 1

    def test_env_override_max_workers(self, monkeypatch):
        monkeypatch.setenv("MAX_WORKERS", "4")
        settings = Settings()
        assert settings.MAX_WORKERS == 4

    def test_supported_file_types(self):
        settings = Settings()
        assert "docx" in settings.SUPPORTED_TYPES
        assert "xlsx" in settings.SUPPORTED_TYPES
        assert "pptx" in settings.SUPPORTED_TYPES
        assert "epub" in settings.SUPPORTED_TYPES
        # PDF and images are handled by the vision pipeline.
        assert "pdf" in settings.SUPPORTED_TYPES
        assert "png" in settings.SUPPORTED_TYPES
        # Native vector & web formats (Option 2A).
        assert "svg" in settings.SUPPORTED_TYPES
        assert "html" in settings.SUPPORTED_TYPES
        assert "htm" in settings.SUPPORTED_TYPES
        assert len(settings.SUPPORTED_TYPES) == 16

    def test_layout_mode_and_embedded_images_defaults(self, monkeypatch):
        import pytest
        from app.config import resolve_translate_embedded_images

        monkeypatch.delenv("LAYOUT_MODE", raising=False)
        monkeypatch.delenv("TRANSLATE_EMBEDDED_IMAGES", raising=False)
        monkeypatch.delenv("OLLAMA_THINK", raising=False)
        monkeypatch.delenv("ALLOWED_MODELS", raising=False)
        s = Settings()
        assert s.LAYOUT_MODE == "publish"
        assert s.TRANSLATE_EMBEDDED_IMAGES is None
        assert resolve_translate_embedded_images(None, "pdf", s.TRANSLATE_EMBEDDED_IMAGES) is True
        assert resolve_translate_embedded_images(None, "docx", s.TRANSLATE_EMBEDDED_IMAGES) is False
        assert resolve_translate_embedded_images(False, "pdf", s.TRANSLATE_EMBEDDED_IMAGES) is False
        assert resolve_translate_embedded_images(True, "docx", s.TRANSLATE_EMBEDDED_IMAGES) is True
        assert s.OLLAMA_THINK is False
        assert s.ALLOWED_MODELS == []

        monkeypatch.setenv("LAYOUT_MODE", "reflow")
        monkeypatch.setenv("TRANSLATE_EMBEDDED_IMAGES", "1")
        monkeypatch.setenv("OLLAMA_THINK", "true")
        monkeypatch.setenv("ALLOWED_MODELS", "gemma4:e4b,gemma4:31b-cloud")
        s2 = Settings()
        assert s2.LAYOUT_MODE == "reflow"
        assert s2.TRANSLATE_EMBEDDED_IMAGES is True
        assert s2.OLLAMA_THINK is True
        assert s2.ALLOWED_MODELS == ["gemma4:e4b", "gemma4:31b-cloud"]

        monkeypatch.setenv("TRANSLATE_EMBEDDED_IMAGES", "false")
        assert Settings().TRANSLATE_EMBEDDED_IMAGES is False

        monkeypatch.setenv("TRANSLATE_EMBEDDED_IMAGES", "auto")
        assert Settings().TRANSLATE_EMBEDDED_IMAGES is None

        monkeypatch.setenv("LAYOUT_MODE", "bogus")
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

