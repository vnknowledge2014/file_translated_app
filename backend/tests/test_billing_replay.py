"""Regression tests — payment replay protection and durable payment references.

Before these fixes a single on-chain USDC transfer could fund unlimited plan
renewals: /confirm-payment only guarded `confirmed` on one reference, so once a
plan lapsed the user could request a fresh reference and re-submit the same
tx_signature. It verified — the transaction genuinely happened — and the plan
was granted again, free.

Pending references also lived in a module-level dict, so a redeploy between
"user broadcast the transfer" and "user called confirm" lost the reference
while the money was already on-chain.
"""

import pytest
from unittest.mock import AsyncMock, MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

TX = "5xSigReplayTest111"
USER = {
    "id": "user:alice",
    "username": "alice",
    "role": "user",
    "wallet_address": "AliceWallet1111111111111111111111111111111",
    "plan": "free",
    "_auth_method": "jwt",
}


def _build_app():
    from app.routes.gap_graphql import router as gap_graphql_router

    app = FastAPI()
    app.include_router(gap_graphql_router, tags=["GAP GraphQL"])
    return app


@pytest.fixture
def billing(monkeypatch):
    """Client with a fake DB that enforces the UNIQUE index on tx_signature.

    The real guarantee is the database index (verified against surrealdb v3.2.4);
    this fake reproduces its behaviour so the route logic can be tested without
    a live server.
    """
    import app.routes.billing as bl
    from app.auth import get_current_user
    from app.config import settings

    # The route refuses to issue a reference without a treasury wallet.
    monkeypatch.setattr(settings, "SOLANA_WALLET_ADDRESS", "Treasury1111111111111")
    monkeypatch.setattr(settings, "SOLANA_USDC_MINT", "UsdcMint111111111111111")
    monkeypatch.setattr(settings, "SOLANA_RPC_URL", "https://rpc.invalid")

    payments: list[dict] = []
    pendings: list[dict] = []

    async def fake_query(q, params=None):
        params = params or {}
        if "FROM pending_payment WHERE reference" in q:
            return [p for p in pendings if p["reference"] == params.get("ref")][:1]
        if "FROM payment WHERE tx_signature" in q:
            return [p for p in payments if p["tx_signature"] == params.get("sig")][:1]
        if q.startswith("UPDATE pending_payment"):
            for p in pendings:
                if p["reference"] == params.get("ref"):
                    p["confirmed"] = True
            return []
        return []

    async def fake_create(table, data):
        if table == "payment":
            if any(p["tx_signature"] == data["tx_signature"] for p in payments):
                raise RuntimeError(
                    f"Database index `idx_payment_tx` already contains "
                    f"'{data['tx_signature']}'"
                )
            payments.append(dict(data))
        elif table == "pending_payment":
            pendings.append(dict(data))
        return [dict(data)]

    mock_db = MagicMock()
    mock_db.query = AsyncMock(side_effect=fake_query)
    mock_db.create = AsyncMock(side_effect=fake_create)

    # Every on-chain check succeeds: the transaction really did happen. That is
    # precisely why an on-chain check alone cannot stop a replay.
    async def always_verified(**_kwargs):
        return {"verified": True, "details": {"slot": 1, "block_time": 2}}

    monkeypatch.setattr(bl, "db", mock_db)
    monkeypatch.setattr(bl, "verify_solana_transaction", always_verified)

    app = _build_app()
    app.dependency_overrides[get_current_user] = lambda: dict(USER)
    client = TestClient(app, raise_server_exceptions=False)
    yield client, payments, pendings


def _new_reference(client):
    resp = client.post(
        "/graphql",
        json={"query": 'mutation { createPayment(plan: "pro") { reference } }'},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["createPayment"]["reference"]


def _confirm_gql(client, ref: str, tx: str = TX):
    return client.post(
        "/graphql",
        json={
            "query": "mutation($pid: ID!, $tx: String!) { confirmPayment(paymentId: $pid, txSignature: $tx) { id plan status tx_signature } }",
            "variables": {"pid": ref, "tx": tx},
        },
    )


class TestReplayProtection:
    def test_first_confirmation_succeeds(self, billing):
        client, payments, _ = billing
        ref = _new_reference(client)
        resp = _confirm_gql(client, ref, TX)
        assert resp.status_code == 200
        assert resp.json()["data"]["confirmPayment"]["plan"] == "pro"
        assert len(payments) == 1

    def test_same_tx_on_a_fresh_reference_is_rejected(self, billing):
        """The actual exploit: pay once, renew forever."""
        client, payments, _ = billing
        first = _new_reference(client)
        assert _confirm_gql(client, first, TX).status_code == 200

        # Plan lapses -> user requests a new reference -> replays the old tx.
        second = _new_reference(client)
        resp = _confirm_gql(client, second, TX)
        assert resp.status_code == 409
        assert "already been redeemed" in resp.json()["errors"][0]["message"]
        assert len(payments) == 1, "a replay must not create a second payment row"

    def test_reusing_the_same_reference_is_rejected(self, billing):
        client, _, _ = billing
        ref = _new_reference(client)
        _confirm_gql(client, ref, TX)
        resp = _confirm_gql(client, ref, TX)
        assert resp.status_code == 400
        assert "already confirmed" in resp.json()["errors"][0]["message"]

    def test_distinct_transaction_still_works(self, billing):
        """Replay protection must not block legitimate repeat purchases."""
        client, payments, _ = billing
        ref1 = _new_reference(client)
        _confirm_gql(client, ref1, TX)
        ref2 = _new_reference(client)
        resp = _confirm_gql(client, ref2, "A_DIFFERENT_SIGNATURE")
        assert resp.status_code == 200
        assert len(payments) == 2

    def test_unknown_reference_rejected(self, billing):
        client, _, _ = billing
        resp = _confirm_gql(client, "deadbeef", TX)
        assert resp.status_code == 400


class TestDurableReferences:
    def test_reference_is_persisted_not_in_memory(self, billing):
        """A redeploy must not strand a user who already paid on-chain."""
        import app.routes.billing as bl

        client, _, pendings = billing
        ref = _new_reference(client)
        assert any(p["reference"] == ref for p in pendings)
        assert not hasattr(
            bl, "_pending_payments"
        ), "pending payments must not live in module memory"

    def test_audit_row_written_before_plan_is_granted(self, billing):
        """A failed audit write must not silently grant a plan."""
        import app.routes.billing as bl

        client, payments, _ = billing
        ref = _new_reference(client)

        async def failing_create(table, data):
            raise RuntimeError("disk full")

        bl.db.create = AsyncMock(side_effect=failing_create)
        resp = _confirm_gql(client, ref, TX)
        assert resp.status_code == 503
        assert "not upgraded" in resp.json()["errors"][0]["message"]
        assert payments == []
