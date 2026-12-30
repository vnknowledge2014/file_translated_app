"""Integration tests — wallet authentication and its abuse controls.

Covers the controls added after a scan found none of them present:
    * per-IP rate limiting on /challenge and /verify
    * a hard cap on the in-memory nonce store
    * REGISTRATION_ENABLED actually gating account creation
"""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

WALLET = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"


def _build_app():
    from app.routes.gap_graphql import router as gap_graphql_router

    app = FastAPI()
    app.include_router(gap_graphql_router, tags=["GAP GraphQL"])
    return app


def _challenge(client, wallet: str = WALLET):
    return client.post(
        "/graphql",
        json={
            "query": "mutation($w: String!) { walletChallenge(walletAddress: $w) { nonce message expires_at } }",
            "variables": {"w": wallet},
        },
    )


def _verify(client, *, wallet_address: str, signature: str, nonce: str, message: str = ""):
    return client.post(
        "/graphql",
        json={
            "query": "mutation($w: String!, $s: String!, $m: String!, $n: String!) { walletVerify(walletAddress: $w, signature: $s, message: $m, nonce: $n) { access_token token_type user { id username } } }",
            "variables": {"w": wallet_address, "s": signature, "m": message, "n": nonce},
        },
    )


@pytest.fixture
def client_and_db():
    """Test client with a mocked SurrealDB.

    The mock returns records directly, matching surrealdb 2.x — the shape
    app/auth.py:_resolve_jwt expects.
    """
    import app.routes.wallet_auth as wa

    mock_db = MagicMock()
    mock_db.query = AsyncMock(return_value=[])  # wallet not registered yet
    mock_db.create = AsyncMock(
        return_value=[{"id": "user:new", "username": "wallet_7xKXtg2C", "role": "user"}]
    )

    # Patch the name bound inside wallet_auth, not app.database.db: the module
    # does `from app.database import db` at import time, so rebinding the
    # source module leaves this reference pointing at the real client.
    with patch.object(wa, "db", mock_db):
        wa._nonces.clear()
        # Each test starts from a clean limiter so ordering cannot leak state.
        wa.challenge_limiter._hits.clear()
        wa.auth_limiter._hits.clear()
        wa._wallet_redis_client = None
        wa._wallet_redis_url_cached = ""
        yield TestClient(_build_app(), raise_server_exceptions=False), mock_db, wa


class TestChallenge:
    def test_returns_nonce_and_message(self, client_and_db):
        client, _, _ = client_and_db
        resp = _challenge(client, WALLET)
        assert resp.status_code == 200
        body = resp.json()["data"]["walletChallenge"]
        assert len(body["nonce"]) == 32  # os.urandom(16).hex()
        assert WALLET in body["message"]

    def test_rate_limited(self, client_and_db):
        """/challenge is unauthenticated and allocates memory per call.

        Without a limit it is a remote memory-exhaustion primitive.
        """
        client, _, wa = client_and_db
        codes = [
            _challenge(client, WALLET).status_code
            for _ in range(wa.challenge_limiter.max_events + 3)
        ]
        assert 429 in codes
        assert codes.count(200) == wa.challenge_limiter.max_events

    def test_nonce_store_is_bounded(self, client_and_db):
        """Expiry alone is not a bound — the cap must evict oldest-first."""
        _, _, wa = client_and_db
        for i in range(wa._MAX_NONCES + 500):
            wa._nonces[f"n{i}"] = {
                "wallet_address": WALLET,
                "message": "m",
                "created": i,
            }
        wa._cleanup_nonces()
        assert len(wa._nonces) <= wa._MAX_NONCES


class TestVerify:
    def test_unknown_nonce_rejected(self, client_and_db):
        client, _, _ = client_and_db
        resp = _verify(client, wallet_address=WALLET, signature="00" * 64, nonce="deadbeef")
        assert resp.status_code == 400
        assert "nonce" in resp.json()["errors"][0]["message"].lower()

    def test_invalid_signature_rejected(self, client_and_db):
        client, _, _ = client_and_db
        nonce = _challenge(client, WALLET).json()["data"]["walletChallenge"]["nonce"]
        resp = _verify(client, wallet_address=WALLET, signature="00" * 64, nonce=nonce)
        assert resp.status_code == 400
        assert "signature" in resp.json()["errors"][0]["message"].lower()

    def test_nonce_is_single_use(self, client_and_db):
        """A replayed nonce must not be accepted a second time."""
        client, _, wa = client_and_db
        nonce = _challenge(client, WALLET).json()["data"]["walletChallenge"]["nonce"]

        _verify(client, wallet_address=WALLET, signature="00" * 64, nonce=nonce)
        assert nonce not in wa._nonces

        second = _verify(client, wallet_address=WALLET, signature="00" * 64, nonce=nonce)
        assert second.status_code == 400
        assert "nonce" in second.json()["errors"][0]["message"].lower()

    def test_wallet_mismatch_rejected(self, client_and_db):
        """A nonce issued for one wallet must not authenticate another."""
        client, _, _ = client_and_db
        nonce = _challenge(client, WALLET).json()["data"]["walletChallenge"]["nonce"]
        resp = _verify(
            client,
            wallet_address="OtherWallet1111111111111111111111111111111",
            signature="00" * 64,
            nonce=nonce,
        )
        assert resp.status_code == 400
        assert "mismatch" in resp.json()["errors"][0]["message"].lower()

    def test_rate_limited(self, client_and_db):
        """Brute-force protection on the signature-verification endpoint."""
        client, _, wa = client_and_db
        codes = [
            _verify(client, wallet_address=WALLET, signature="00" * 64, nonce="nope").status_code
            for _ in range(wa.auth_limiter.max_events + 3)
        ]
        assert 429 in codes
        assert codes.count(400) == wa.auth_limiter.max_events


class TestRegistrationGate:
    def test_disabled_registration_blocks_new_wallet(self, client_and_db, monkeypatch):
        """REGISTRATION_ENABLED was read and displayed but never enforced.

        Turning it off left self-registration fully open, which is worse than
        not offering the setting at all.
        """
        client, _, wa = client_and_db
        from app.config import settings

        monkeypatch.setattr(settings, "REGISTRATION_ENABLED", False)
        monkeypatch.setattr(wa.settings, "REGISTRATION_ENABLED", False)
        monkeypatch.setattr(wa, "_verify_solana_signature", lambda *a, **k: True)

        nonce = _challenge(client, WALLET).json()["data"]["walletChallenge"]["nonce"]
        resp = _verify(client, wallet_address=WALLET, signature="00" * 64, nonce=nonce)
        assert resp.status_code == 403
        assert "registration" in resp.json()["errors"][0]["message"].lower()

    def test_enabled_registration_creates_user(self, client_and_db, monkeypatch):
        client, mock_db, wa = client_and_db
        from app.config import settings

        monkeypatch.setattr(settings, "REGISTRATION_ENABLED", True)
        monkeypatch.setattr(wa.settings, "REGISTRATION_ENABLED", True)
        monkeypatch.setattr(wa, "_verify_solana_signature", lambda *a, **k: True)

        nonce = _challenge(client, WALLET).json()["data"]["walletChallenge"]["nonce"]
        resp = _verify(client, wallet_address=WALLET, signature="00" * 64, nonce=nonce)
        assert resp.status_code == 200
        assert resp.json()["data"]["walletVerify"]["access_token"]
        mock_db.create.assert_awaited()
