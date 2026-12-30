"""Tests for app.agent.translator — Batch translation."""

from unittest.mock import AsyncMock

import pytest

from infitrans.engine.translator import Translator, chunk_segments


class TestChunkSegments:
    """Feature: Split segments into translation batches."""

    def test_empty_segments(self):
        assert chunk_segments([]) == []

    def test_single_segment(self):
        segs = [{"text": "テスト"}]
        result = chunk_segments(segs)
        assert len(result) == 1
        assert len(result[0]) == 1

    def test_splits_by_char_count(self):
        """Scenario: Long texts → split by max_chars."""
        segs = [{"text": "あ" * 100} for _ in range(5)]
        result = chunk_segments(segs, max_chars=250, max_segs=100)
        assert len(result) >= 2
        total = sum(len(b) for b in result)
        assert total == 5

    def test_splits_by_segment_count(self):
        """Scenario: Many segments → split by max_segs."""
        segs = [{"text": "短い"} for _ in range(25)]
        result = chunk_segments(segs, max_chars=10000, max_segs=10)
        assert len(result) == 3
        assert len(result[0]) == 10
        assert len(result[1]) == 10
        assert len(result[2]) == 5

    def test_preserves_all_segments(self):
        """Scenario: No segments lost during chunking."""
        segs = [{"text": f"text_{i}"} for i in range(17)]
        result = chunk_segments(segs, max_chars=50, max_segs=5)
        total = sum(len(b) for b in result)
        assert total == 17


@pytest.mark.asyncio
class TestTranslator:
    """Feature: Batch translation via LLM."""

    async def test_translate_batch_success(self, tmp_path):
        """Scenario: Batch translation with matching segment count."""
        client = AsyncMock()
        client.generate = AsyncMock(return_value="Dịch A|||Dịch B")

        translator = Translator(client, "gemma4:e4b", cache_db_path=str(tmp_path / "c1.db"))
        segments = [
            {"text": "文A", "location": "p[0]", "type": "body"},
            {"text": "文B", "location": "p[1]", "type": "body"},
        ]
        await translator._init_cache()
        result = await translator.translate_batch(segments, "docx")

        assert result[0]["translated_text"] == "Dịch A"
        assert result[1]["translated_text"] == "Dịch B"

    async def test_translate_single_segment(self, tmp_path):
        """Scenario: Single segment translation."""
        client = AsyncMock()
        client.generate = AsyncMock(return_value="Xin chào")

        translator = Translator(client, "gemma4:e4b", cache_db_path=str(tmp_path / "c2.db"))
        segments = [{"text": "こんにちは", "location": "p[0]", "type": "body"}]
        await translator._init_cache()
        result = await translator.translate_batch(segments, "docx")

        assert result[0]["translated_text"] == "Xin chào"

    async def test_count_mismatch_fallback(self, tmp_path):
        """Scenario: Count mismatch → falls back to 1-by-1."""
        client = AsyncMock()
        # First call returns wrong count, subsequent calls return single translations
        client.generate = AsyncMock(
            side_effect=["Wrong|||Count|||Extra", "Dịch A", "Dịch B"]
        )

        translator = Translator(client, "gemma4:e4b", cache_db_path=str(tmp_path / "c3.db"))
        segments = [
            {"text": "文A", "location": "p[0]", "type": "body"},
            {"text": "文B", "location": "p[1]", "type": "body"},
        ]
        await translator._init_cache()
        result = await translator.translate_batch(segments, "docx")

        assert result[0]["translated_text"] == "Dịch A"
        assert result[1]["translated_text"] == "Dịch B"

    async def test_empty_segments(self, tmp_path):
        """Scenario: Empty list → no-op."""
        client = AsyncMock()
        translator = Translator(client, "gemma4:e4b", cache_db_path=str(tmp_path / "c4.db"))
        result = await translator.translate_batch([], "docx")
        assert result == []
        client.generate.assert_not_called()

    async def test_cache_stores_model_in_model_column_and_invalidates_on_prompt_change(
        self, tmp_path
    ):
        """Cache persists model under model column and invalidates when prompt rules change."""
        import sqlite3

        client = AsyncMock()
        client.generate = AsyncMock(
            side_effect=["**Phòng ban (Department)**", "**Bộ phận (Department)**"]
        )
        db_file = str(tmp_path / "cache.db")
        translator = Translator(client, "gemma4:e4b", cache_db_path=db_file)
        await translator._init_cache()

        seg1 = [{"text": "**部署 (Department)**", "location": "line[1]:col[0]", "type": "table_cell"}]
        res1 = await translator.translate_batch(seg1, "md", domain_code="it_software")
        assert res1[0]["translated_text"] == "**Phòng ban (Department)**"
        assert client.generate.call_count == 1

        with sqlite3.connect(db_file) as conn:
            row = conn.execute("SELECT model, domain FROM translation_cache LIMIT 1").fetchone()
        assert row is not None
        assert row[0] == "gemma4:e4b"
        assert row[1].startswith("it_software#")

        # Second identical call hits SQLite cache without calling LLM
        seg2 = [{"text": "**部署 (Department)**", "location": "line[1]:col[0]", "type": "table_cell"}]
        res2 = await translator.translate_batch(seg2, "md", domain_code="it_software")
        assert res2[0]["translated_text"] == "**Phòng ban (Department)**"
        assert res2[0].get("cache_hit") is True
        assert client.generate.call_count == 1

        # Changing glossary / prompt invalidates prompt_hash and re-queries LLM
        seg3 = [{"text": "**部署 (Department)**", "location": "line[1]:col[0]", "type": "table_cell"}]
        res3 = await translator.translate_batch(
            seg3,
            "md",
            glossary=[{"source": "部署", "target": "Bộ phận"}],
            domain_code="it_software",
        )
        assert res3[0]["translated_text"] == "**Bộ phận (Department)**"
        assert client.generate.call_count == 2


def test_prompt_router_preserves_bilingual_terms_and_compound_formats():
    from infitrans.engine.prompt_router import PromptRouter

    prompt = PromptRouter().build_prompt(
        source_lang="ja",
        target_lang="vi",
        domain="it_software",
        file_type="md",
        mixed_languages=["en"],
    )
    assert "Phòng ban (Department)" in prompt or "TargetTerm (EnglishTerm)" in prompt
    assert "5桁-8桁" in prompt
    assert "ログアウト" in prompt

