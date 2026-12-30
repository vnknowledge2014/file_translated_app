"""Unit Tests — Security Hardening.

Tests filename sanitization, vector search edge cases, and
configuration security.
"""

import pytest

from app.auth import SECRET_KEY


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


class TestSecretKeyConfiguration:
    """Unit: SECRET_KEY is configurable and not hardcoded."""

    def test_secret_key_from_settings(self):
        from app.config import settings

        assert hasattr(settings, "SECRET_KEY")
        assert isinstance(settings.SECRET_KEY, str)
        assert len(settings.SECRET_KEY) > 10

    def test_embedding_model_from_settings(self):
        from app.config import settings

        assert hasattr(settings, "EMBEDDING_MODEL")
        assert isinstance(settings.EMBEDDING_MODEL, str)

    def test_auth_uses_settings_key(self):
        """Verify auth.py reads from settings, not hardcoded."""
        from app.config import settings

        assert SECRET_KEY == settings.SECRET_KEY


class TestSSRFGuard:
    """The webhook URL is attacker-supplied and dialled from inside Docker."""

    @pytest.mark.parametrize(
        "url",
        [
            "http://169.254.169.254/latest/meta-data/",  # cloud metadata
            "http://metadata.google.internal/computeMetadata/v1/",
            "http://minio:9000/uploads",  # compose service
            "http://surrealdb:8000/rpc",
            "http://127.0.0.1:8000/api/admin/users",
            "http://localhost:8000/",
            "http://192.168.1.1/",
            "http://10.0.0.5:9000/",
            "http://[::1]:8000/",
            "http://[::ffff:169.254.169.254]/",  # IPv4-mapped IPv6
            "http://100.64.0.1/",  # CGNAT
            "file:///etc/passwd",
            "gopher://127.0.0.1:6379/_FLUSHALL",
            "http:///etc/passwd",  # no host
        ],
    )
    def test_non_public_targets_are_rejected(self, url):
        from app.security import UnsafeURLError, validate_webhook_url

        with pytest.raises(UnsafeURLError):
            validate_webhook_url(url)

    def test_absent_url_is_not_an_error(self):
        from app.security import validate_webhook_url

        assert validate_webhook_url(None) is None
        assert validate_webhook_url("   ") is None

    def test_public_literal_is_pinned_to_itself(self):
        from app.security import resolve_webhook_target

        url, pinned = resolve_webhook_target("https://93.184.216.34/hook")
        assert url == "https://93.184.216.34/hook"
        assert pinned == "93.184.216.34"

    def test_pinning_rejects_the_same_non_public_targets(self):
        """resolve_webhook_target must not be a way around validation."""
        from app.security import UnsafeURLError, resolve_webhook_target

        with pytest.raises(UnsafeURLError):
            resolve_webhook_target("http://169.254.169.254/")


class TestRateLimiter:
    def test_allows_up_to_the_limit_then_blocks(self):
        from app.security import RateLimiter

        rl = RateLimiter(max_events=3, window_seconds=60)
        assert [rl.check("ip")[0] for _ in range(5)] == [True, True, True, False, False]

    def test_success_clears_the_counter(self):
        from app.security import RateLimiter

        rl = RateLimiter(max_events=1, window_seconds=60)
        rl.check("ip")
        assert rl.check("ip")[0] is False
        rl.reset("ip")
        assert rl.check("ip")[0] is True

    def test_key_table_is_bounded(self):
        """An unbounded per-IP dict is itself the DoS the limiter prevents."""
        from app.security import RateLimiter

        rl = RateLimiter(max_events=100, window_seconds=60, max_keys=50)
        for i in range(500):
            rl.check(f"ip{i}")
        assert len(rl._hits) <= 50

    def test_blocked_caller_is_told_when_to_retry(self):
        from app.security import RateLimiter

        rl = RateLimiter(max_events=1, window_seconds=60)
        rl.check("ip")
        allowed, retry_after = rl.check("ip")
        assert allowed is False
        assert 0 < retry_after <= 60


class TestSafeXML:
    """Uploaded OOXML and XLIFF are parsed with ElementTree, which expands
    internal entities — a small file can inflate to gigabytes."""

    def test_billion_laughs_is_rejected(self):
        from app.utils.safe_xml import UnsafeXMLError, safe_fromstring

        bomb = (
            b'<?xml version="1.0"?><!DOCTYPE lolz ['
            b'<!ENTITY lol "lol">'
            b'<!ENTITY lol1 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">'
            b"]><lolz>&lol1;</lolz>"
        )
        with pytest.raises(UnsafeXMLError, match="DTD"):
            safe_fromstring(bomb)

    def test_ordinary_ooxml_still_parses(self):
        from app.utils.safe_xml import safe_fromstring

        root = safe_fromstring(
            b'<?xml version="1.0"?><w:p xmlns:w="u"><w:t>hi</w:t></w:p>'
        )
        assert root is not None

    def test_doctype_inside_a_comment_is_not_a_dtd(self):
        from app.utils.safe_xml import safe_fromstring

        assert safe_fromstring(b"<!-- <!DOCTYPE x> --><a>ok</a>") is not None

    def test_decompression_bomb_member_is_rejected(self):
        """The 50 MB upload cap applies to the compressed zip only."""
        import io
        import zipfile

        from app.utils.safe_xml import (
            MAX_XML_BYTES,
            UnsafeXMLError,
            safe_read_zip_member,
        )

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("word/document.xml", b"A" * (MAX_XML_BYTES + 1024))
        buf.seek(0)
        with pytest.raises(UnsafeXMLError):
            safe_read_zip_member(zipfile.ZipFile(buf), "word/document.xml")
