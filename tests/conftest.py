"""Shared test fixtures for the infitrans translation tool."""

import pytest
from unittest.mock import MagicMock, AsyncMock


@pytest.fixture
def sample_jp_text():
    """Sample Japanese text for testing."""
    return "これはテスト文です。翻訳されるべきテキストです。"


@pytest.fixture
def sample_vi_text():
    """Sample Vietnamese text for testing."""
    return "Xin chào thế giới. Đây là văn bản thử nghiệm."


@pytest.fixture
def sample_mixed_text():
    """Sample mixed JP/EN text."""
    return "Hello こんにちは World 世界"


@pytest.fixture
def tmp_dirs(tmp_path):
    """Create temp directory and patch settings."""
    temp = tmp_path / "temp"
    temp.mkdir()

    from infitrans.config import settings

    orig_temp = settings.TEMP_DIR

    settings.TEMP_DIR = str(temp)

    yield {"temp": str(temp)}

    settings.TEMP_DIR = orig_temp


@pytest.fixture
def mock_client():
    """Mock LLM client for unit tests."""
    client = MagicMock()
    client.generate = AsyncMock(return_value="translated text")
    client.list_models = AsyncMock(return_value=[])
    client.pull_model = AsyncMock()
    return client
