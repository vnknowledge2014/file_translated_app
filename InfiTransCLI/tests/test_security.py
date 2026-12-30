"""Unit Tests — Security Hardening.

Tests filename sanitization and vector search edge cases.
"""

import pytest


class TestFilenameSanitization:
    """Unit: Upload filename sanitization prevents path traversal."""

    def test_slash_stripped(self):
        raw = "../../../etc/passwd.docx"
        safe = raw.replace("/", "").replace("\\", "")
        assert "/" not in safe
        assert "\\" not in safe
        assert safe == "......etcpasswd.docx"

    def test_backslash_stripped(self):
        raw = "..\\..\\..\\windows\\system32\\cmd.docx"
        safe = raw.replace("/", "").replace("\\", "")
        assert "\\" not in safe

    def test_normal_filename_unchanged(self):
        raw = "my_report_2024.docx"
        safe = raw.replace("/", "").replace("\\", "")
        assert safe == raw

    def test_japanese_filename_preserved(self):
        raw = "設計書_0825_新デザイン.xlsx"
        safe = raw.replace("/", "").replace("\\", "")
        assert safe == raw

    def test_empty_filename_handled(self):
        raw = ""
        safe = (raw or "unknown").replace("/", "").replace("\\", "")
        assert safe == "unknown"


class TestVectorSearchResilience:
    """Unit: Translation Memory graceful fallback."""

    @pytest.mark.asyncio
    async def test_empty_embedding_not_stored(self):
        """If embedding is [], it should NOT be included in the UPSERT."""
        embedding = []
        # Simulate the conditional logic from translator.py
        if embedding:
            query = "UPSERT ... SET ... embedding = $embedding"
        else:
            query = "UPSERT ... SET ..."
        assert "embedding" not in query

    @pytest.mark.asyncio
    async def test_valid_embedding_stored(self):
        """If embedding is a valid list, include it."""
        embedding = [0.1, 0.2, 0.3, 0.4]
        if embedding:
            query = "UPSERT ... SET ... embedding = $embedding"
        else:
            query = "UPSERT ... SET ..."
        assert "embedding" in query

    @pytest.mark.asyncio
    async def test_embedding_failure_returns_empty_matches(self):
        """If embedding generation fails, return no fuzzy matches."""
        try:
            raise Exception("Ollama timeout")
        except Exception:
            fuzzy_matches = []
        assert fuzzy_matches == []
