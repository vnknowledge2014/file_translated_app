"""Unit Tests — Auth Module.

Tests JWT lifecycle and get_current_user logic.
All tests run WITHOUT SurrealDB (mocked via conftest.py).
"""

import pytest
from datetime import timedelta, timezone, datetime
from unittest.mock import AsyncMock, patch

from app.auth import (
    create_access_token,
    decode_access_token,
    get_current_user,
    get_jwks_document,
    SECRET_KEY,
    ALGORITHM,
)
from app.agent.gap_crypto import generate_ed25519_keypair, sign_eddsa_jwt
import jwt


class TestJWTLifecycle:
    """Unit: EdDSA JWT token creation, decode, expiry, alg-confusion, JWKS."""

    def test_token_contains_subject(self):
        token = create_access_token(data={"sub": "alice"})
        hdr = jwt.get_unverified_header(token)
        assert hdr["alg"] == "EdDSA"
        assert hdr["alg"] == ALGORITHM
        assert "kid" in hdr
        payload = decode_access_token(token)
        assert payload["sub"] == "alice"

    def test_token_has_expiry(self):
        token = create_access_token(data={"sub": "alice"})
        payload = decode_access_token(token)
        assert "exp" in payload
        assert "iss" in payload
        assert "aud" in payload
        assert "jti" in payload

    def test_custom_expiry(self):
        token = create_access_token(
            data={"sub": "alice"}, expires_delta=timedelta(minutes=5)
        )
        payload = decode_access_token(token)
        assert "exp" in payload

    def test_expired_token_rejected(self):
        token = create_access_token(
            data={"sub": "alice"}, expires_delta=timedelta(seconds=-10)
        )
        with pytest.raises(jwt.ExpiredSignatureError):
            decode_access_token(token)

    def test_garbage_token_rejected(self):
        with pytest.raises(jwt.DecodeError):
            decode_access_token("not.valid.token")

    def test_wrong_key_rejected(self):
        other_priv, _ = generate_ed25519_keypair(backend="pure_python")
        token = sign_eddsa_jwt(
            {
                "sub": "alice",
                "exp": int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp()),
                "iss": "did:web:infitrans.local",
                "aud": "infitrans-api",
            },
            other_priv,
        )
        with pytest.raises(jwt.InvalidSignatureError):
            decode_access_token(token)

    def test_token_without_sub(self):
        token = create_access_token(data={"role": "admin"})
        payload = decode_access_token(token)
        assert payload.get("sub") is None

    def test_alg_confusion_and_legacy_hs256_toggle(self, monkeypatch):
        from app.config import settings

        # Reject "none" and "RS256" algorithms strictly
        none_tok = jwt.encode({"sub": "alice"}, "", algorithm=None)
        with pytest.raises(jwt.InvalidAlgorithmError):
            decode_access_token(none_tok)

        hs_tok = jwt.encode(
            {"sub": "alice", "exp": datetime.now(timezone.utc) + timedelta(hours=1)},
            SECRET_KEY,
            algorithm="HS256",
        )
        monkeypatch.setattr(settings, "AUTH_ACCEPT_LEGACY_HS256", False)
        with pytest.raises(jwt.InvalidAlgorithmError):
            decode_access_token(hs_tok)

        monkeypatch.setattr(settings, "AUTH_ACCEPT_LEGACY_HS256", True)
        decoded_hs = decode_access_token(hs_tok)
        assert decoded_hs["sub"] == "alice"

    def test_jwks_document_matches_eddsa_tokens(self):
        jwks = get_jwks_document()
        assert len(jwks["keys"]) == 1
        jwk = jwks["keys"][0]
        assert jwk["kty"] == "OKP"
        assert jwk["crv"] == "Ed25519"
        assert jwk["alg"] == "EdDSA"
        assert jwk["x"]


async def _call_get_current_user(token=None):
    """Invoke the get_current_user dependency outside of FastAPI.

    Its header/query parameters default to Header(...)/Query(...) sentinel
    objects, which FastAPI replaces at request time. Calling the function
    directly leaves those sentinels in place, and because they are truthy the
    API-key branch runs `key.startswith("itk_")` on a Header object and raises
    AttributeError instead of the expected 401. Passing them explicitly is what
    FastAPI would do for a request carrying no such headers.
    """
    return await get_current_user(
        authorization=None,
        x_api_key=None,
        api_key_param=None,
        token=token,
    )


class TestGetCurrentUser:
    """Unit: FastAPI dependency get_current_user()."""

    @pytest.mark.asyncio
    async def test_valid_token_returns_user(self, user_a, token_a):
        import app.database as db_mod

        with patch.object(db_mod, "db") as mock_db:
            mock_db.query = AsyncMock(return_value=[user_a])
            result = await _call_get_current_user(token=token_a)
            assert result["username"] == "alice"
            assert result["id"] == "user:userA_001"

    @pytest.mark.asyncio
    async def test_missing_sub_raises_401(self):
        token = create_access_token(data={"role": "admin"})
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            await _call_get_current_user(token=token)
        assert exc.value.status_code == 401

    @pytest.mark.asyncio
    async def test_user_not_in_db_raises_401(self, token_a):
        import app.database as db_mod

        with patch.object(db_mod, "db") as mock_db:
            mock_db.query = AsyncMock(return_value=[])
            from fastapi import HTTPException

            with pytest.raises(HTTPException) as exc:
                await _call_get_current_user(token=token_a)
            assert exc.value.status_code == 401

    @pytest.mark.asyncio
    async def test_expired_token_raises_401(self, expired_token):
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            await _call_get_current_user(token=expired_token)
        assert exc.value.status_code == 401

    @pytest.mark.asyncio
    async def test_garbage_token_raises_401(self):
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            await _call_get_current_user(token="garbage.token.here")
        assert exc.value.status_code == 401


class TestUsernameRenameTakeover:
    """`sub` is the username, and users can change it.

    A token issued before a rename must not authenticate as whoever claims the
    freed username afterwards.
    """

    @staticmethod
    async def _resolve(token, user):
        from unittest.mock import AsyncMock, MagicMock, patch

        import app.database as db_mod
        from app.auth import _resolve_jwt

        mock = MagicMock()
        mock.query = AsyncMock(return_value=[user])
        with patch.object(db_mod, "db", mock):
            return await _resolve_jwt(token)

    @pytest.mark.asyncio
    async def test_legacy_token_still_works_when_nothing_was_renamed(self):
        """Existing sessions must survive the fix."""
        token = create_access_token(
            data={"sub": "alice"}, expires_delta=timedelta(hours=1)
        )
        user = await self._resolve(
            token, {"id": "user:alice", "username": "alice", "role": "user"}
        )
        assert user["id"] == "user:alice"

    @pytest.mark.asyncio
    async def test_legacy_token_rejected_after_the_name_was_reclaimed(self):
        from datetime import datetime, timezone

        from fastapi import HTTPException

        token = create_access_token(
            data={"sub": "alice"}, expires_delta=timedelta(hours=1)
        )
        attacker = {
            "id": "user:mallory",
            "username": "alice",  # claimed the freed name
            "role": "user",
            "username_changed_at": datetime.now(timezone.utc).isoformat(),
        }
        with pytest.raises(HTTPException) as exc:
            await self._resolve(token, attacker)
        assert exc.value.status_code == 401

    @pytest.mark.asyncio
    async def test_uid_token_is_unaffected_by_renames(self):
        from datetime import datetime, timezone

        token = create_access_token(
            data={"sub": "alice", "uid": "user:alice", "username": "alice"},
            expires_delta=timedelta(hours=1),
        )
        user = await self._resolve(
            token,
            {
                "id": "user:alice",
                "username": "newname",
                "role": "user",
                "username_changed_at": datetime.now(timezone.utc).isoformat(),
            },
        )
        assert user["id"] == "user:alice"
