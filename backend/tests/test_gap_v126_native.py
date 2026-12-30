"""Comprehensive Native GAP v1.2.6 Integration & Security Tests (Strict Zero-MCP).

Covers:
  1. 2B Hard Cutover (all retired JSON REST routes return 404; binary + /api/health kept)
  2. Strict Zero-MCP (/mcp and /mcp/* return 404)
  3. EdDSA JWT + /.well-known/jwks.json + alg-confusion rejection + HS256 toggle + prod settings.validate()
  4. POST /graphql: Query.gap.decide (outputTokens == 0), APQ, @format(as: COLUMNAR),
     Anti-Harvesting (422 array batching, admin:schema introspection gate, sanitized errors)
  5. POST /graphql/stream (graphql-sse, Bearer-header only, rejects ?token=, tenant isolation)
  6. Native A2A v1.0 (/.well-known/agent.json, /a2a JSON-RPC + v0.2 aliases, /message:send,
     /message:stream, /tasks*, dual-mode 1A gapql+text, TraceExtension INV-20 loop guard, tenant isolation)
  7. AG-UI root mounts (/ag-ui, /ag-ui/capabilities), NGC decideDomain/decideQuality (1.2.6), PQC proofs
"""

from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import jwt
import pytest
from fastapi.testclient import TestClient

from app.agent.gap_crypto import (
    EDDSA_JCS_2022_CRYPTOSUITE,
    MLDSA65_JCS_2026_CRYPTOSUITE,
    MLDSA65_SIG_LEN,
    compute_persisted_sha256,
    export_ed25519_pubkey_pem,
    generate_ed25519_keypair,
    multibase_b58_encode,
    sign_approval_proof_v2,
    sign_eddsa_jwt,
    verify_eddsa_jwt,
)
from app.agent.gap_protocol import GAP_PROTOCOL_VERSION, GAP_TRACE_EXT_URI
from app.auth import create_access_token, hash_api_key
from app.config import Settings
from app.database import JobRecord
from app.models import SegmentReview


USER_A = {
    "id": "user:v126_a",
    "username": "alice_v126",
    "wallet_address": "ALicE111111111111111111111111111111111111111",
    "role": "user",
    "plan": "pro",
    "pages_used_month": 5,
    "pages_limit": 5000,
    "is_active": True,
}
USER_B = {
    "id": "user:v126_b",
    "username": "bob_v126",
    "wallet_address": "B0B11111111111111111111111111111111111111111",
    "role": "user",
    "plan": "free",
    "pages_used_month": 0,
    "pages_limit": 100,
    "is_active": True,
}
ADMIN_USER = {
    "id": "user:v126_admin",
    "username": "admin_v126",
    "wallet_address": "ADmIn111111111111111111111111111111111111111",
    "role": "superadmin",
    "plan": "enterprise",
    "pages_used_month": 0,
    "pages_limit": 999999,
    "is_active": True,
}


class _InMemoryStore:
    def __init__(self) -> None:
        now = datetime.now(timezone.utc).isoformat()
        self.users: dict[str, dict[str, Any]] = {
            USER_A["id"]: copy.deepcopy(USER_A),
            USER_B["id"]: copy.deepcopy(USER_B),
            ADMIN_USER["id"]: copy.deepcopy(ADMIN_USER),
        }
        self.jobs: dict[str, JobRecord] = {
            "jobs:j1": JobRecord(
                id="jobs:j1",
                filename="spec.docx",
                file_type="docx",
                file_path="s3://uploads/spec.docx",
                output_path="s3://outputs/spec_vi.docx",
                status="completed",
                progress=1.0,
                segments_count=2,
                source_lang="ja",
                target_lang="vi",
                domain="it_software",
                owner_id=USER_A["id"],
                duration_seconds=1.2,
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            ),
            "jobs:j2": JobRecord(
                id="jobs:j2",
                filename="secret_b.docx",
                file_type="docx",
                file_path="s3://uploads/secret_b.docx",
                status="completed",
                progress=1.0,
                segments_count=1,
                source_lang="ja",
                target_lang="vi",
                domain="legal",
                owner_id=USER_B["id"],
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            ),
        }
        self.segments: list[SegmentReview] = [
            SegmentReview(
                id="segment_reviews:0",
                job_id="jobs:j1",
                index=0,
                source="API仕様書",
                target="Tài liệu API",
                edited=None,
                confidence=0.95,
                status="approved",
                location="p:0",
            ),
            SegmentReview(
                id="segment_reviews:1",
                job_id="jobs:j1",
                index=1,
                source="認証トークン",
                target="Token xác thực",
                edited=None,
                confidence=0.72,
                status="pending",
                location="p:1",
            ),
        ]
        self.a2a_tasks: dict[str, dict[str, Any]] = {}
        self.receipts: list[dict[str, Any]] = []
        self.revoked_jtis: set[str] = set()
        raw_api = "itk_translate_v126_test_token_001"
        raw_api_read = "itk_read_v126_test_token_002"
        raw_api_admin = "itk_admin_v126_test_token_003"
        self.api_keys: dict[str, dict[str, Any]] = {
            "api_key:a1": {
                "id": "api_key:a1",
                "name": "a1",
                "key_prefix": raw_api[:16],
                "owner_id": USER_A["id"],
                "key_hash": hash_api_key(raw_api),
                "scope": "translate",
                "is_active": True,
                "created_at": now,
            },
            "api_key:a_read": {
                "id": "api_key:a_read",
                "name": "a_read",
                "key_prefix": raw_api_read[:16],
                "owner_id": USER_A["id"],
                "key_hash": hash_api_key(raw_api_read),
                "scope": "read",
                "is_active": True,
                "created_at": now,
            },
            "api_key:adm": {
                "id": "api_key:adm",
                "name": "adm",
                "key_prefix": raw_api_admin[:16],
                "owner_id": ADMIN_USER["id"],
                "key_hash": hash_api_key(raw_api_admin),
                "scope": "admin",
                "is_active": True,
                "created_at": now,
            },
        }
        self.raw_api_key = raw_api
        self.raw_api_key_read = raw_api_read
        self.raw_api_key_admin = raw_api_admin


@pytest.fixture
def native_env(monkeypatch: pytest.MonkeyPatch):
    import app.database as db_mod
    from app.config import settings
    from app.main import app

    priv_jwt, _ = generate_ed25519_keypair(backend="pure_python")
    priv_rec, pub_rec = generate_ed25519_keypair(backend="pure_python")
    priv_apr, pub_apr = generate_ed25519_keypair(backend="pure_python")
    monkeypatch.setattr(settings, "AUTH_ED25519_PRIVATE_KEY", priv_jwt.hex())
    monkeypatch.setattr(settings, "GAP_RECEIPT_SIGNING_KEY", priv_rec.hex())
    monkeypatch.setattr(
        settings,
        "GAP_APPROVAL_PUBKEY",
        export_ed25519_pubkey_pem(pub_apr).decode("ascii"),
    )
    monkeypatch.setattr(settings, "GAP_CONNECTOR_AUTH_SECRET", "c" * 40)
    monkeypatch.setattr(settings, "GAP_ENABLED", True)
    monkeypatch.setattr(settings, "GAP_MAX_HOPS", 3)

    store = _InMemoryStore()

    async def fake_query(sql: str, params: dict | None = None):
        params = params or {}
        if sql.strip() == "INFO FOR DB;":
            return []
        if "FROM revoked_token" in sql:
            jti = params.get("jti")
            return [{"jti": jti}] if jti in store.revoked_jtis else []
        if "FROM user WHERE" in sql:
            uid = params.get("uid")
            uname = params.get("username")
            if uid and uid in store.users:
                return [store.users[uid]]
            if uname:
                return [u for u in store.users.values() if u["username"] == uname]
            return []
        if "FROM api_key WHERE" in sql:
            kh = params.get("hash") or params.get("key_hash")
            return [k for k in store.api_keys.values() if k["key_hash"] == kh]
        if "FROM type::record($uid)" in sql and params.get("uid") in store.users:
            return [store.users[params["uid"]]]
        if "FROM execution_receipts" in sql:
            return []
        return []

    mock_db = MagicMock()
    mock_db.query = AsyncMock(side_effect=fake_query)
    mock_db.create = AsyncMock(return_value=[{}])

    async def fake_get_job(job_id: str):
        clean = str(job_id).split(":", 1)[-1]
        return store.jobs.get(f"jobs:{clean}")

    async def fake_list_jobs(**kwargs):
        oid = kwargs.get("owner_id")
        return [j for j in store.jobs.values() if oid is None or j.owner_id == oid]

    async def fake_get_segments(job_id: str, filter_status: str | None = None):
        clean = str(job_id).split(":", 1)[-1]
        rows = [s for s in store.segments if s.job_id == f"jobs:{clean}"]
        if filter_status:
            wanted = {x.strip() for x in filter_status.split(",")}
            rows = [r for r in rows if r.status in wanted]
        return rows

    async def fake_save_a2a(task: dict[str, Any]):
        tid = task["task_id"]
        now_iso = datetime.now(timezone.utc).isoformat()
        existing = store.a2a_tasks.get(tid) or {}
        merged = {**existing, **task, "updated_at": now_iso}
        merged.setdefault("created_at", now_iso)
        store.a2a_tasks[tid] = merged
        return merged

    async def fake_get_a2a(task_id: str, owner_id: str | None = None):
        rec = store.a2a_tasks.get(str(task_id))
        if not rec:
            return None
        if owner_id is not None and rec.get("owner_id") != owner_id:
            return None
        return rec

    async def fake_list_a2a(owner_id: str, **kwargs):
        ctx = kwargs.get("context_id")
        st = kwargs.get("state")
        rows = [r for r in store.a2a_tasks.values() if r.get("owner_id") == owner_id]
        if ctx:
            rows = [r for r in rows if r.get("context_id") == ctx]
        if st:
            rows = [r for r in rows if r.get("state") == st]
        return rows

    async def fake_save_receipt(*args, **kwargs):
        rec = {"args": args, **kwargs}
        if len(args) >= 2:
            rec["job_id"] = args[0]
            rec["receipt"] = args[1]
        store.receipts.append(rec)
        return rec

    mock_llm = MagicMock()
    mock_llm.health_check = AsyncMock(return_value=True)
    app.state.llm_client = mock_llm
    pool = MagicMock()
    pool.max_workers = 2
    pool.active_count = 0
    pool.queue_size = 0
    app.state.worker_pool = pool

    with (
        patch.object(db_mod, "db", mock_db),
        patch.object(db_mod, "get_job", AsyncMock(side_effect=fake_get_job)),
        patch.object(db_mod, "list_jobs", AsyncMock(side_effect=fake_list_jobs)),
        patch.object(db_mod, "get_job_attempts", AsyncMock(return_value=[])),
        patch.object(db_mod, "get_segments", AsyncMock(side_effect=fake_get_segments)),
        patch.object(db_mod, "save_a2a_task", AsyncMock(side_effect=fake_save_a2a)),
        patch.object(db_mod, "get_a2a_task", AsyncMock(side_effect=fake_get_a2a)),
        patch.object(db_mod, "list_a2a_tasks", AsyncMock(side_effect=fake_list_a2a)),
        patch.object(db_mod, "save_execution_receipt", AsyncMock(side_effect=fake_save_receipt)),
        patch.object(db_mod, "get_execution_receipt", AsyncMock(return_value=None)),
        patch.object(db_mod, "get_latest_receipt_chain_tip", AsyncMock(return_value=None)),
    ):
        tok_a = create_access_token(
            {"sub": USER_A["username"], "uid": USER_A["id"], "role": USER_A["role"]},
            expires_delta=timedelta(hours=1),
        )
        tok_b = create_access_token(
            {"sub": USER_B["username"], "uid": USER_B["id"], "role": USER_B["role"]},
            expires_delta=timedelta(hours=1),
        )
        tok_admin = create_access_token(
            {"sub": ADMIN_USER["username"], "uid": ADMIN_USER["id"], "role": ADMIN_USER["role"]},
            expires_delta=timedelta(hours=1),
        )
        yield {
            "client": TestClient(app, raise_server_exceptions=False),
            "store": store,
            "priv_jwt": priv_jwt,
            "priv_rec": priv_rec,
            "pub_rec": pub_rec,
            "priv_apr": priv_apr,
            "pub_apr": pub_apr,
            "tok_a": tok_a,
            "tok_b": tok_b,
            "tok_admin": tok_admin,
            "hdr_a": {"Authorization": f"Bearer {tok_a}"},
            "hdr_b": {"Authorization": f"Bearer {tok_b}"},
            "hdr_admin": {"Authorization": f"Bearer {tok_admin}"},
        }


# ---------------------------------------------------------------------------
# 1. Hard Cutover (`2B`) & Zero-MCP Enforcement
# ---------------------------------------------------------------------------


def test_2b_hard_cutover_retired_rest_and_zero_mcp_return_404(native_env):
    client: TestClient = native_env["client"]
    hdr_admin = native_env["hdr_admin"]

    retired = [
        ("GET", "/api/jobs"),
        ("GET", "/api/jobs/jobs:j1"),
        ("GET", "/api/jobs/jobs:j1/attempts"),
        ("POST", "/api/jobs/jobs:j1/retry"),
        ("DELETE", "/api/jobs/jobs:j1"),
        ("GET", "/api/jobs/stream"),
        ("GET", "/api/jobs/jobs:j1/segments"),
        ("PUT", "/api/jobs/jobs:j1/segments/0"),
        ("POST", "/api/jobs/jobs:j1/segments/approve-all"),
        ("GET", "/api/auth/me"),
        ("PUT", "/api/auth/me"),
        ("POST", "/api/auth/logout"),
        ("POST", "/api/auth/wallet/challenge"),
        ("POST", "/api/auth/wallet/verify"),
        ("POST", "/api/auth/wallet/link"),
        ("GET", "/api/keys"),
        ("POST", "/api/keys"),
        ("DELETE", "/api/keys/api_key:a1"),
        ("GET", "/api/glossary"),
        ("DELETE", "/api/glossary/t1"),
        ("GET", "/api/languages"),
        ("GET", "/api/domains"),
        ("GET", "/api/model-routes"),
        ("GET", "/api/billing/status"),
        ("POST", "/api/billing/create-payment"),
        ("POST", "/api/billing/confirm-payment"),
        ("GET", "/api/billing/history"),
        ("GET", "/api/admin/stats"),
        ("GET", "/api/admin/users"),
        ("GET", "/api/admin/jobs"),
        ("GET", "/api/admin/system/config"),
    ]
    for method, path in retired:
        resp = client.request(method, path, headers=hdr_admin)
        assert resp.status_code == 404, f"{method} {path} should be 404, got {resp.status_code}"

    # Strict Zero-MCP paths return 404
    for mcp_path in ("/mcp", "/mcp/sse", "/mcp/v1/tools", "/api/mcp"):
        assert client.get(mcp_path).status_code == 404
        assert client.post(mcp_path, json={}).status_code == 404

    # /api/health returns strictly {"status": ...}
    h = client.get("/api/health")
    assert h.status_code == 200
    assert list(h.json().keys()) == ["status"]

    # Binary streaming endpoints remain mounted (unauthenticated -> 401/422, NOT 404)
    for method, path in (
        ("GET", "/api/download/jobs:j1"),
        ("GET", "/api/glossary/export"),
        ("POST", "/api/jobs/jobs:j1/segments/reconstruct"),
    ):
        assert client.request(method, path).status_code == 401


# ---------------------------------------------------------------------------
# 2. EdDSA JWKS, Alg-Confusion, HS256 Legacy Toggle & Prod Config Validation
# ---------------------------------------------------------------------------


def test_eddsa_jwks_and_alg_confusion_protection(native_env, monkeypatch):
    client: TestClient = native_env["client"]
    from app.config import settings

    r_jwks = client.get("/.well-known/jwks.json")
    assert r_jwks.status_code == 200
    assert "max-age=300" in r_jwks.headers.get("cache-control", "")
    keys = r_jwks.json()["keys"]
    assert len(keys) == 1
    assert keys[0]["kty"] == "OKP"
    assert keys[0]["crv"] == "Ed25519"
    assert keys[0]["alg"] == "EdDSA"

    # Verify token produced by create_access_token validates directly against published JWK
    claims = verify_eddsa_jwt(
        native_env["tok_a"],
        keys[0],
        expected_iss=settings.AUTH_JWT_ISSUER,
        expected_aud=settings.AUTH_JWT_AUDIENCE,
    )
    assert claims["uid"] == USER_A["id"]

    # Alg=none rejected
    none_tok = jwt.encode({"sub": USER_A["username"]}, "", algorithm=None)
    assert (
        client.post(
            "/graphql",
            json={"query": "{ me { id } }"},
            headers={"Authorization": f"Bearer {none_tok}"},
        ).status_code
        == 401
    )

    # HS256 rejected by default
    now_ts = int(datetime.now(timezone.utc).timestamp())
    hs_tok = jwt.encode(
        {
            "sub": USER_A["username"],
            "uid": USER_A["id"],
            "jti": "legacy-hs-1",
            "iat": now_ts,
            "exp": datetime.now(timezone.utc) + timedelta(hours=1),
        },
        settings.SECRET_KEY,
        algorithm="HS256",
    )
    assert (
        client.post(
            "/graphql",
            json={"query": "{ me { id } }"},
            headers={"Authorization": f"Bearer {hs_tok}"},
        ).status_code
        == 401
    )

    # Legacy toggle enables HS256 migration temporarily (with valid jti & finite iat)
    monkeypatch.setattr(settings, "AUTH_ACCEPT_LEGACY_HS256", True)
    assert (
        client.post(
            "/graphql",
            json={"query": "{ me { id } }"},
            headers={"Authorization": f"Bearer {hs_tok}"},
        ).status_code
        == 200
    )

    # Session JWT missing jti or invalid/non-finite iat -> 401
    tok_no_jti = sign_eddsa_jwt(
        {
            "sub": USER_A["username"],
            "uid": USER_A["id"],
            "iat": now_ts,
            "exp": now_ts + 3600,
            "iss": settings.AUTH_JWT_ISSUER,
            "aud": settings.AUTH_JWT_AUDIENCE,
        },
        native_env["priv_jwt"],
    )
    assert (
        client.post(
            "/graphql",
            json={"query": "{ me { id } }"},
            headers={"Authorization": f"Bearer {tok_no_jti}"},
        ).status_code
        == 401
    )
    tok_no_iat = sign_eddsa_jwt(
        {
            "sub": USER_A["username"],
            "uid": USER_A["id"],
            "jti": "jti-missing-iat",
            "exp": now_ts + 3600,
            "iss": settings.AUTH_JWT_ISSUER,
            "aud": settings.AUTH_JWT_AUDIENCE,
        },
        native_env["priv_jwt"],
    )
    assert (
        client.post(
            "/graphql",
            json={"query": "{ me { id } }"},
            headers={"Authorization": f"Bearer {tok_no_iat}"},
        ).status_code
        == 401
    )


def test_prod_settings_validate_eddsa_and_legacy_hs256_rules(monkeypatch):
    _, pub_apr = generate_ed25519_keypair(backend="pure_python")
    priv_rec, pub_rec = generate_ed25519_keypair(backend="pure_python")
    priv_jwt, _ = generate_ed25519_keypair(backend="pure_python")

    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("SURREALDB_USER", "produser")
    monkeypatch.setenv("SURREALDB_PASS", "StrongPass!999")
    monkeypatch.setenv("MINIO_ACCESS_KEY", "prodminio")
    monkeypatch.setenv("MINIO_SECRET_KEY", "prodminiosecret99")
    monkeypatch.setenv("CORS_ORIGINS", "https://infitrans.example.com")
    monkeypatch.setenv("GAP_CONNECTOR_AUTH_SECRET", "prod-connector-auth-secret-key-at-least-48-chars")
    monkeypatch.setenv("GAP_APPROVAL_PUBKEY", export_ed25519_pubkey_pem(pub_apr).decode("ascii"))
    monkeypatch.setenv("GAP_RECEIPT_SIGNING_KEY", priv_rec.hex())
    monkeypatch.setenv("AUTH_ED25519_PRIVATE_KEY", priv_jwt.hex())
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.setenv("AUTH_ACCEPT_LEGACY_HS256", "false")

    # HIGH-03: Weak SECRET_KEY MUST ALWAYS fail in production even when AUTH_ED25519_PRIVATE_KEY is set
    probs_weak_sec = Settings().validate()
    assert any("SECRET_KEY" in p for p in probs_weak_sec)

    # Set strong SECRET_KEY -> clean
    monkeypatch.setenv("SECRET_KEY", "prod-strong-hmac-secret-key-at-least-48-characters-ok")
    assert Settings().validate() == []

    # Legacy HS256 enabled with weak SECRET_KEY -> fatal even with AUTH_ED25519_PRIVATE_KEY
    monkeypatch.setenv("SECRET_KEY", "short-weak")
    monkeypatch.setenv("AUTH_ACCEPT_LEGACY_HS256", "true")
    probs = Settings().validate()
    assert any("AUTH_ACCEPT_LEGACY_HS256" in p for p in probs)

    # Restore strong SECRET_KEY, verify GAP key checks in prod (`HIGH-03`)
    monkeypatch.setenv("SECRET_KEY", "prod-strong-hmac-secret-key-at-least-48-characters-ok")
    monkeypatch.setenv("AUTH_ACCEPT_LEGACY_HS256", "false")

    # Invalid GAP_APPROVAL_PUBKEY -> fatal
    monkeypatch.setenv("GAP_APPROVAL_PUBKEY", "not-a-valid-pubkey")
    assert any("GAP_APPROVAL_PUBKEY" in p for p in Settings().validate())
    monkeypatch.setenv("GAP_APPROVAL_PUBKEY", export_ed25519_pubkey_pem(pub_apr).decode("ascii"))

    # Missing or invalid GAP_RECEIPT_SIGNING_KEY -> fatal
    monkeypatch.delenv("GAP_RECEIPT_SIGNING_KEY", raising=False)
    assert any("GAP_RECEIPT_SIGNING_KEY" in p for p in Settings().validate())
    monkeypatch.setenv("GAP_RECEIPT_SIGNING_KEY", "bad-priv-key")
    assert any("GAP_RECEIPT_SIGNING_KEY" in p for p in Settings().validate())

    # GAP_APPROVAL_PUBKEY == receipt signing pubkey -> fatal
    monkeypatch.setenv("GAP_RECEIPT_SIGNING_KEY", priv_rec.hex())
    monkeypatch.setenv("GAP_APPROVAL_PUBKEY", export_ed25519_pubkey_pem(pub_rec).decode("ascii"))
    probs_same = Settings().validate()
    assert any("must not equal" in p for p in probs_same)


# ---------------------------------------------------------------------------
# 3. Native GraphQL: `Query.gap.decide`, APQ, Columnar, Anti-Harvesting
# ---------------------------------------------------------------------------


def test_graphql_query_gap_decide_apq_and_columnar(native_env):
    client: TestClient = native_env["client"]
    hdr_a = native_env["hdr_a"]

    # 1. Pre-registered persisted GapDecide (CHOICE + SCORE + NOUL, outputTokens == 0)
    decide_doc = """query GapDecide($input: DecideInput!) {
  gap {
    decide(input: $input) {
      status
      model
      router
      inputTokens
      outputTokens
      warning
      answers {
        key
        kind
        choice
        score
        noul
        yes
        confidence
        probabilities { key probability }
      }
    }
  }
}"""
    decide_hash = compute_persisted_sha256(decide_doc)
    r_dec = client.post(
        "/graphql",
        json={
            "operationName": "GapDecide",
            "variables": {
                "input": {
                    "state": "Indemnification liability and governing law arbitration clause.",
                    "questions": [
                        {
                            "key": "domain",
                            "kind": "CHOICE",
                            "instructions": "Select document domain",
                            "criteria": [
                                {"key": "legal", "description": "Legal contracts and agreements"},
                                {"key": "general", "description": "General text"},
                            ],
                        },
                        {
                            "key": "clarity",
                            "kind": "SCORE",
                            "instructions": "Rate source clarity",
                            "criteria": [
                                {"key": "low", "description": "0"},
                                {"key": "high", "description": "1"},
                            ],
                        },
                        {
                            "key": "is_technical",
                            "kind": "NOUL",
                            "instructions": "Is this dense software API syntax?",
                        },
                    ],
                }
            },
            "extensions": {"persistedQuery": {"version": 1, "sha256Hash": decide_hash}},
        },
        headers=hdr_a,
    )
    assert r_dec.status_code == 200
    batch = r_dec.json()["data"]["gap"]["decide"]
    assert batch["status"] in ("COMPLETED", "DEGRADED")
    assert batch["outputTokens"] == 0
    assert len(batch["answers"]) == 3

    # 2. Dynamic APQ miss -> PERSISTED_QUERY_NOT_FOUND -> register -> hit!
    custom_doc = "query GetMyJob { job(jobId: \"jobs:j1\") { id filename status domain } }"
    custom_hash = compute_persisted_sha256(custom_doc)
    r_miss = client.post(
        "/graphql",
        json={"extensions": {"persistedQuery": {"version": 1, "sha256Hash": custom_hash}}},
        headers=hdr_a,
    )
    assert r_miss.status_code == 200
    assert r_miss.json()["errors"][0]["extensions"]["code"] == "PERSISTED_QUERY_NOT_FOUND"

    # Bad hash mismatch rejected
    r_bad_apq = client.post(
        "/graphql",
        json={
            "query": custom_doc,
            "extensions": {"persistedQuery": {"version": 1, "sha256Hash": "0" * 64}},
        },
        headers=hdr_a,
    )
    assert r_bad_apq.status_code == 400

    # Register & run
    r_reg = client.post(
        "/graphql",
        json={
            "query": custom_doc,
            "extensions": {"persistedQuery": {"version": 1, "sha256Hash": custom_hash}},
        },
        headers=hdr_a,
    )
    assert r_reg.status_code == 200
    assert r_reg.json()["data"]["job"]["domain"] == "it_software"

    # Second hash-only execution hits registered op
    r_hit = client.post(
        "/graphql",
        json={"extensions": {"persistedQuery": {"version": 1, "sha256Hash": custom_hash}}},
        headers=hdr_a,
    )
    assert r_hit.status_code == 200
    assert r_hit.json()["data"]["job"]["filename"] == "spec.docx"

    # 3. @format(as: COLUMNAR)
    r_col = client.post(
        "/graphql",
        json={
            "query": '{ jobSegments(jobId: "jobs:j1") @format(as: COLUMNAR) { index source target confidence status } }'
        },
        headers=hdr_a,
    )
    assert r_col.status_code == 200
    col_tbl = r_col.json()["data"]["jobSegments"]
    assert set(col_tbl["columns"]) == {"index", "source", "target", "confidence", "status"}
    assert len(col_tbl["rows"]) == 2
    from app.agent.gap_protocol import decode_columnar

    decoded_rows = decode_columnar(col_tbl)
    assert decoded_rows[0]["index"] == 0
    assert decoded_rows[1]["status"] == "pending"


def test_graphql_anti_harvesting_and_introspection_gating(native_env, monkeypatch):
    client: TestClient = native_env["client"]
    from app.config import settings

    # 1. Batch array -> 422 GAP_VALIDATION_ERROR
    r_batch = client.post(
        "/graphql",
        json=[{"query": "{ health { status } }"}],
    )
    assert r_batch.status_code == 422
    assert r_batch.json()["errors"][0]["extensions"]["code"] == "GAP_VALIDATION_ERROR"

    # 2. Introspection gated when GAP_DISABLE_INTROSPECTION=True
    monkeypatch.setattr(settings, "GAP_DISABLE_INTROSPECTION", True)
    assert (
        client.post(
            "/graphql",
            json={"query": "{ __schema { types { name } } }"},
            headers=native_env["hdr_a"],
        ).status_code
        == 403
    )
    # __typename always permitted
    r_tn = client.post("/graphql", json={"query": "{ __typename }"})
    assert r_tn.status_code == 200
    assert r_tn.json()["data"]["__typename"] == "Query"

    # Superadmin has admin:schema scope and succeeds
    r_adm = client.post(
        "/graphql",
        json={"query": "{ __schema { queryType { name } } }"},
        headers=native_env["hdr_admin"],
    )
    assert r_adm.status_code == 200

    # 3. Production error sanitization strips "Did you mean" & secrets
    monkeypatch.setattr(settings, "APP_ENV", "production")
    r_err = client.post(
        "/graphql",
        json={"query": "{ unknownSecretField }"},
        headers=native_env["hdr_a"],
    )
    msg = r_err.json()["errors"][0]["message"]
    assert "did you mean" not in msg.lower()


# ---------------------------------------------------------------------------
# 4. `/graphql/stream` (`graphql-sse`, Bearer Header Only)
# ---------------------------------------------------------------------------


def test_graphql_stream_header_only_auth_and_tenant_isolation(native_env):
    client: TestClient = native_env["client"]
    tok_a = native_env["tok_a"]

    # Query-string ?token= must NEVER authenticate /graphql/stream
    r_qs = client.post(
        f"/graphql/stream?token={tok_a}",
        json={"query": 'subscription { jobEvents(jobId: "jobs:j1") { job_id status } }'},
    )
    assert r_qs.status_code == 401

    # Cross-tenant jobEvents rejected
    r_cross = client.post(
        "/graphql/stream",
        json={"query": 'subscription { jobEvents(jobId: "jobs:j2") { job_id status } }'},
        headers=native_env["hdr_a"],
    )
    assert r_cross.status_code == 403

    # Owned completed job streams initial event: next + event: complete cleanly
    r_ok = client.post(
        "/graphql/stream",
        json={"query": 'subscription { jobEvents(jobId: "jobs:j1") { job_id status progress } }'},
        headers=native_env["hdr_a"],
    )
    assert r_ok.status_code == 200
    assert "event: next" in r_ok.text
    assert '"job_id": "jobs:j1"' in r_ok.text
    assert "event: complete" in r_ok.text


# ---------------------------------------------------------------------------
# 5. Native A2A v1.0 & `TraceExtension` (`INV-20`)
# ---------------------------------------------------------------------------


def test_a2a_dual_mode_task_isolation_and_inv20_loop_guard(native_env):
    client: TestClient = native_env["client"]
    hdr_a = native_env["hdr_a"]
    hdr_b = native_env["hdr_b"]

    # Discovery metadata (/.well-known/agent.json & /.well-known/agent-card.json)
    for card_path in ("/.well-known/agent.json", "/.well-known/agent-card.json"):
        rc = client.get(card_path)
        assert rc.status_code == 200
        card = rc.json()
        assert card["gapVersion"] == GAP_PROTOCOL_VERSION
        assert card["jwksUri"].endswith("/.well-known/jwks.json")

    # Unauthenticated A2A calls rejected
    assert (
        client.post(
            "/a2a",
            json={"jsonrpc": "2.0", "id": 1, "method": "ListTasks", "params": {}},
        ).status_code
        == 401
    )

    # Mode 1A-gapql via JSON-RPC SendMessage
    r_gql = client.post(
        "/a2a",
        json={
            "jsonrpc": "2.0",
            "id": "r1",
            "method": "SendMessage",
            "params": {
                "message": {
                    "messageId": "m1",
                    "role": "ROLE_USER",
                    "parts": [{"data": {"gapql": "{ health { status } }"}}],
                }
            },
        },
        headers=hdr_a,
    )
    assert r_gql.status_code == 200
    t_gql = r_gql.json()["result"]["task"]
    assert t_gql["status"]["state"] == "TASK_STATE_COMPLETED"
    assert t_gql["artifacts"][0]["parts"][0]["data"]["data"]["health"]["status"] == "ok"
    task_id = t_gql["id"]

    # Tenant isolation on GetTask (HTTP+JSON alias + JSON-RPC)
    assert client.get(f"/tasks/{task_id}", headers=hdr_b).status_code == 403
    assert client.get(f"/tasks/{task_id}", headers=hdr_a).status_code == 200

    # Mode 1A-text via v0.2 alias message/send -> routes to System-1 Decide
    r_txt = client.post(
        "/a2a",
        json={
            "jsonrpc": "2.0",
            "id": "r2",
            "method": "message/send",
            "params": {
                "message": {
                    "messageId": "m2",
                    "role": "ROLE_USER",
                    "parts": [{"text": "Review NDA legal clauses"}],
                }
            },
        },
        headers=hdr_a,
    )
    assert r_txt.status_code == 200
    t_txt = r_txt.json()["result"]["task"]
    assert t_txt["artifacts"][0]["parts"][1]["data"]["outputTokens"] == 0

    # Streaming HTTP+JSON endpoint /message:stream
    r_stream = client.post(
        "/message:stream",
        json={
            "message": {
                "messageId": "m3",
                "role": "ROLE_USER",
                "parts": [{"text": "Status check"}],
            }
        },
        headers=hdr_a,
    )
    assert r_stream.status_code == 200
    assert "TASK_STATE_COMPLETED" in r_stream.text

    # INV-20 Loop Guard: tracePath cycle or hopCount >= maxHops rejected
    r_loop = client.post(
        "/a2a",
        json={
            "jsonrpc": "2.0",
            "id": "loop1",
            "method": "SendMessage",
            "params": {
                "message": {
                    "messageId": "m-loop",
                    "role": "ROLE_USER",
                    "metadata": {
                        GAP_TRACE_EXT_URI: {
                            "tracePath": ["infitrans-web"],
                            "hopCount": 1,
                        }
                    },
                    "parts": [{"text": "Loop test"}],
                }
            },
        },
        headers=hdr_a,
    )
    assert r_loop.status_code >= 400
    assert "GAP_LOOP_DETECTED" in r_loop.text


# ---------------------------------------------------------------------------
# 6. AG-UI Root Mounts, NGC `decideDomain`/`decideQuality`, & PQC Receipts
# ---------------------------------------------------------------------------


def test_agui_root_ngc_decide_and_pqc_receipt_verification(native_env):
    client: TestClient = native_env["client"]
    hdr_a = native_env["hdr_a"]

    # Root AG-UI aliases
    cap = client.get("/ag-ui/capabilities")
    assert cap.status_code == 200
    assert cap.json()["gapVersion"] == GAP_PROTOCOL_VERSION

    sse = client.post(
        "/ag-ui",
        json={"threadId": "th-root", "messages": [{"id": "u1", "role": "user", "content": "list languages"}]},
        headers=hdr_a,
    )
    assert sse.status_code == 200
    assert "RUN_FINISHED" in sse.text

    # NGC 1.2.6 Health + Describe + decideDomain + decideQuality
    r_desc = client.post("/gap/ngc/v1/Describe", json={}, headers=hdr_a)
    assert r_desc.status_code == 200
    assert r_desc.json()["description"]["gapVersion"] == GAP_PROTOCOL_VERSION

    r_dom = client.post(
        "/gap/ngc/v1/Query",
        json={
            "operation": "decideDomain",
            "arguments": {"text_sample": "Phase III clinical trial dosage evaluation"},
        },
        headers=hdr_a,
    )
    assert r_dom.status_code == 200
    dom_lines = [json.loads(line) for line in r_dom.text.splitlines() if line.strip()]
    dom_row = dom_lines[0]["rows"]["rows"][0]
    assert dom_row["outputTokens"] == 0

    r_qual = client.post(
        "/gap/ngc/v1/Query",
        json={
            "operation": "decideQuality",
            "arguments": {"source": "利用規約", "target": "Terms of Service"},
        },
        headers=hdr_a,
    )
    assert r_qual.status_code == 200
    qual_lines = [json.loads(line) for line in r_qual.text.splitlines() if line.strip()]
    qual_row = qual_lines[0]["rows"]["rows"][0]
    assert qual_row["outputTokens"] == 0
    assert "semantic_score" in qual_row

    # PQC-aware fail-closed receipt verification via GraphQL verifyReceipt & REST facade
    r_rec = client.get("/api/gap/receipts/jobs:j1", headers=hdr_a)
    assert r_rec.status_code == 200
    vc = r_rec.json()
    vc_hybrid = copy.deepcopy(vc)
    vc_hybrid["proof"] = [
        vc["proof"],
        {
            "type": "DataIntegrityProof",
            "cryptosuite": MLDSA65_JCS_2026_CRYPTOSUITE,
            "created": vc["proof"]["created"],
            "verificationMethod": "did:web:infitrans.local#mldsa65-v1",
            "proofPurpose": "assertionMethod",
            "proofValue": multibase_b58_encode(b"\x01" * MLDSA65_SIG_LEN),
        },
    ]

    r_v = client.post(
        "/graphql",
        json={
            "query": "mutation($r: JSON!) { verifyReceipt(receipt: $r) { valid pqc_verified proof_suites pqc_present } }",
            "variables": {"r": vc_hybrid},
        },
        headers=hdr_a,
    )
    assert r_v.status_code == 200
    v_res = r_v.json()["data"]["verifyReceipt"]
    assert EDDSA_JCS_2022_CRYPTOSUITE in v_res["proof_suites"]
    assert MLDSA65_JCS_2026_CRYPTOSUITE in v_res["proof_suites"]
    assert v_res["pqc_present"] is True
    # Fail-closed without verified PQC verifier (`CRITICAL-01` + `HIGH-06`)
    assert v_res["valid"] is False
    assert v_res["pqc_verified"] is False

    # Forged / truncated PQC entry also fails closed over REST facade
    vc_forged_pqc = copy.deepcopy(vc)
    vc_forged_pqc["proof"] = [
        vc["proof"],
        {
            "type": "DataIntegrityProof",
            "cryptosuite": MLDSA65_JCS_2026_CRYPTOSUITE,
            "created": vc["proof"]["created"],
            "verificationMethod": "did:web:infitrans.local#mldsa65-v1",
            "proofPurpose": "assertionMethod",
            "proofValue": multibase_b58_encode(b"\x01" * 16),
        },
    ]
    r_forged = client.post("/api/gap/receipts/verify", json={"receipt": vc_forged_pqc}, headers=hdr_a)
    assert r_forged.status_code == 200
    forged_json = r_forged.json()
    assert forged_json["valid"] is False
    assert forged_json["pqc_verified"] is False


# ---------------------------------------------------------------------------
# 7. Wave R1b Security Hardening Regressions (`CRITICAL-02/03`, `HIGH-01..10`, `MEDIUM-01..08`)
# ---------------------------------------------------------------------------


def test_r1b_graphql_introspection_gap_auth_and_connector_isolation(
    native_env, monkeypatch: pytest.MonkeyPatch
):
    client: TestClient = native_env["client"]
    from app.config import settings

    # CRITICAL-02: `gap` and `__schema`/`__type` MUST require authentication (even when GAP_DISABLE_INTROSPECTION=False)
    monkeypatch.setattr(settings, "GAP_DISABLE_INTROSPECTION", False)
    r_unauth_gap = client.post(
        "/graphql",
        json={
            "query": 'mutation { __typename }'
        },
    )
    assert r_unauth_gap.status_code == 200

    assert (
        client.post(
            "/graphql",
            json={
                "query": '{ gap { metaGraph { connectorId } } }'
            },
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/graphql",
            json={"query": "{ __schema { types { name } } }"},
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/graphql",
            json={"query": '{ __type(name: "Query") { name } }'},
        ).status_code
        == 401
    )

    # Regular authenticated user lacks admin:schema scope even when GAP_DISABLE_INTROSPECTION=False
    assert (
        client.post(
            "/graphql",
            json={"query": "{ __schema { types { name } } }"},
            headers=native_env["hdr_a"],
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/graphql",
            json={"query": '{ __type(name: "Query") { name } }'},
            headers=native_env["hdr_a"],
        ).status_code
        == 403
    )

    # Superadmin succeeds
    assert (
        client.post(
            "/graphql",
            json={"query": '{ __type(name: "Query") { name } }'},
            headers=native_env["hdr_admin"],
        ).status_code
        == 200
    )

    # CRITICAL-03: X-GAP-Connector-Auth NEVER gets admin scope or JWT privileges
    conn_hdrs = {
        "X-GAP-Connector-Auth": settings.GAP_CONNECTOR_AUTH_SECRET,
        "X-GAP-Tenant-Id": USER_A["id"],
    }
    assert (
        client.post("/graphql", json={"query": "{ me { id role } }"}, headers=conn_hdrs).json()[
            "data"
        ]["me"]["role"]
        == "service"
    )
    assert (
        client.post("/graphql", json={"query": "{ adminStats }"}, headers=conn_hdrs).status_code
        == 403
    )
    assert (
        client.post(
            "/graphql", json={"query": "{ __schema { types { name } } }"}, headers=conn_hdrs
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/graphql",
            json={"query": 'mutation { gap { submitTask(input: { id: "t-conn" }) { task_id } } }'},
            headers=conn_hdrs,
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/graphql",
            json={"query": "mutation { logout { ok } }"},
            headers=conn_hdrs,
        ).status_code
        == 403
    )

    # HIGH-08: Read-only API key cannot invoke Mutation.gap.*
    hdr_read = {"X-API-Key": native_env["store"].raw_api_key_read}
    assert (
        client.post(
            "/graphql",
            json={"query": 'mutation { gap { submitTask(input: { id: "t-read" }) { task_id } } }'},
            headers=hdr_read,
        ).status_code
        == 403
    )

    # NGC StartTask & CancelTask reject connector auth without ApprovalProof (`CRITICAL-03`)
    assert (
        client.post(
            "/gap/ngc/v1/StartTask",
            json={
                "ctx": {"tenantId": USER_A["id"]},
                "operation": "translateDocument",
                "message": {"job_id": "jobs:j1"},
            },
            headers={"X-GAP-Connector-Auth": settings.GAP_CONNECTOR_AUTH_SECRET},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/gap/ngc/v1/CancelTask",
            json={"ctx": {"tenantId": USER_A["id"]}, "taskId": "jobs:j1"},
            headers={"X-GAP-Connector-Auth": settings.GAP_CONNECTOR_AUTH_SECRET},
        ).status_code
        == 403
    )


def test_r1b_auth_allowlist_nbf_and_logout_fail_closed(native_env):
    import app.database as db_mod
    from fastapi import HTTPException
    from app.auth import decode_access_token, ensure_jwt_auth
    from app.config import settings
    from app.routes.api_keys import _require_jwt_key_mgmt
    from app.routes.auth import revoke_jwt_token

    # HIGH-01: ensure_jwt_auth & _require_jwt_key_mgmt require _auth_method == "jwt"
    for bad_method in (None, "connector", "api_key", "oauth"):
        with pytest.raises(HTTPException) as exc:
            ensure_jwt_auth({"id": "user:1", **({"_auth_method": bad_method} if bad_method else {})})
        assert exc.value.status_code == 403
        with pytest.raises(HTTPException) as exc2:
            _require_jwt_key_mgmt(
                {"id": "user:1", **({"_auth_method": bad_method} if bad_method else {})},
                "JWT required",
            )
        assert exc2.value.status_code == 403

    # HIGH-01: decode_access_token(..., verify_exp=False) MUST still reject future nbf!
    now_ts = int(datetime.now(timezone.utc).timestamp())
    future_nbf_tok = sign_eddsa_jwt(
        {
            "sub": USER_A["username"],
            "uid": USER_A["id"],
            "jti": "jti-nbf-test",
            "iat": now_ts,
            "nbf": now_ts + 3600,
            "exp": now_ts - 10,
            "iss": settings.AUTH_JWT_ISSUER,
            "aud": settings.AUTH_JWT_AUDIENCE,
        },
        native_env["priv_jwt"],
    )
    with pytest.raises(jwt.InvalidTokenError):
        decode_access_token(future_nbf_tok, verify_exp=False)

    # MEDIUM-01: revoke_jwt_token raises 503 if DB persistence fails (fail-closed)
    client: TestClient = native_env["client"]
    with patch.object(db_mod.db, "create", AsyncMock(side_effect=RuntimeError("db down"))):
        r_out = client.post(
            "/graphql",
            json={"query": "mutation { logout { ok message } }"},
            headers=native_env["hdr_a"],
        )
        assert r_out.status_code == 503

    # Direct call check too
    import asyncio

    with patch.object(db_mod.db, "create", AsyncMock(side_effect=RuntimeError("db down"))):
        with pytest.raises(HTTPException) as exc_db:
            asyncio.run(
                revoke_jwt_token(
                    native_env["tok_a"],
                    {"id": USER_A["id"], "_auth_method": "jwt"},
                )
            )
        assert exc_db.value.status_code == 503


def test_r1b_task_ownership_four_eyes_and_verify_receipt_guards(native_env):
    client: TestClient = native_env["client"]
    hdr_a = native_env["hdr_a"]
    hdr_b = native_env["hdr_b"]
    hdr_admin = native_env["hdr_admin"]

    # Create task owned by User A
    r_sub = client.post(
        "/graphql",
        json={
            "query": 'mutation { gap { submitTask(input: { id: "task-shared-1", contextId: "ctx-1" }) { task_id owner_id state } } }'
        },
        headers=hdr_a,
    )
    assert r_sub.status_code == 200
    assert r_sub.json()["data"]["gap"]["submitTask"]["task_id"] == "task-shared-1"

    # HIGH-05: User B cannot overwrite User A's task via submitTask
    r_hijack = client.post(
        "/graphql",
        json={
            "query": 'mutation { gap { submitTask(input: { id: "task-shared-1" }) { task_id } } }'
        },
        headers=hdr_b,
    )
    assert r_hijack.status_code == 403

    # HIGH-07: decideApproval requires non-empty approvalId, forbids self-approval, requires admin or ApprovalProof
    r_missing_aid = client.post(
        "/graphql",
        json={
            "query": 'mutation { gap { decideApproval(taskId: "task-shared-1", approvalId: "", decision: "approve") { state } } }'
        },
        headers=hdr_admin,
    )
    assert r_missing_aid.status_code == 400

    # User A cannot self-approve own task
    r_self = client.post(
        "/graphql",
        json={
            "query": 'mutation { gap { decideApproval(taskId: "task-shared-1", approvalId: "apr-1", decision: "approve") { state } } }'
        },
        headers=hdr_a,
    )
    assert r_self.status_code == 403

    # Non-admin User B cannot approve without ApprovalProof
    r_b_no_proof = client.post(
        "/graphql",
        json={
            "query": 'mutation { gap { decideApproval(taskId: "task-shared-1", approvalId: "apr-1", decision: "approve") { state } } }'
        },
        headers=hdr_b,
    )
    assert r_b_no_proof.status_code == 403

    # Distinct superadmin CAN approve under four-eyes policy and task stays owned by User A
    r_adm_ok = client.post(
        "/graphql",
        json={
            "query": 'mutation { gap { decideApproval(taskId: "task-shared-1", approvalId: "apr-1", decision: "approve") { task_id owner_id state } } }'
        },
        headers=hdr_admin,
    )
    assert r_adm_ok.status_code == 200
    approved_task = r_adm_ok.json()["data"]["gap"]["decideApproval"]
    assert approved_task["state"] == "TASK_STATE_COMPLETED"
    assert approved_task["owner_id"] == USER_A["id"]

    # Distinct user B WITH valid ApprovalProof CAN also approve a second task by User A
    r_sub2 = client.post(
        "/graphql",
        json={
            "query": 'mutation { gap { submitTask(input: { id: "task-shared-2" }) { task_id } } }'
        },
        headers=hdr_a,
    )
    assert r_sub2.status_code == 200
    apr_proof = sign_approval_proof_v2(
        native_env["priv_apr"],
        tenant_id=USER_B["id"],
        target_branch="infitrans-web",
        approval_id="apr-2",
        decided_by=USER_B["id"],
        operation="decideApproval",
        args={"taskId": "task-shared-2", "approvalId": "apr-2", "decision": "approve"},
        idempotency_key="apr-2",
    )
    r_b_proof_ok = client.post(
        "/graphql",
        json={
            "query": 'mutation($p: JSON!) { gap { decideApproval(taskId: "task-shared-2", approvalId: "apr-2", decision: "approve", approval: $p) { task_id owner_id state } } }',
            "variables": {"p": apr_proof},
        },
        headers=hdr_b,
    )
    assert r_b_proof_ok.status_code == 200
    assert r_b_proof_ok.json()["data"]["gap"]["decideApproval"]["state"] == "TASK_STATE_COMPLETED"

    # HIGH-06: verifyReceipt rejects malformed publicKeyHex with 400 (never falls back to server keypair)
    r_rec = client.get("/api/gap/receipts/jobs:j1", headers=hdr_a)
    vc = r_rec.json()
    r_bad_hex = client.post(
        "/graphql",
        json={
            "query": 'mutation($r: JSON!) { verifyReceipt(receipt: $r, publicKeyHex: "not-valid-hex") { valid } }',
            "variables": {"r": vc},
        },
        headers=hdr_a,
    )
    assert r_bad_hex.status_code == 400


def test_r1b_graphql_dos_limits_streaming_walletlink_and_pagination(native_env):
    client: TestClient = native_env["client"]
    hdr_a = native_env["hdr_a"]

    # MEDIUM-02: ?api_key= query string MUST NOT authenticate /graphql or /a2a
    raw_key = native_env["store"].raw_api_key
    assert (
        client.post(
            f"/graphql?api_key={raw_key}",
            json={"query": "{ me { id } }"},
        ).status_code
        == 401
    )
    assert (
        client.post(
            f"/a2a?api_key={raw_key}",
            json={"jsonrpc": "2.0", "id": 1, "method": "ListTasks", "params": {}},
        ).status_code
        == 401
    )

    # MEDIUM-04: GraphQL DAG fragment bomb, depth > 12, non-finite 1e1000, empty effective selection -> 400 (NEVER 500)
    bomb_query = """
    query Bomb { ...F0 }
    fragment F0 on Query { ...F1 ...F1 ...F1 }
    fragment F1 on Query { ...F2 ...F2 ...F2 }
    fragment F2 on Query { ...F3 ...F3 ...F3 }
    fragment F3 on Query { ...F4 ...F4 ...F4 }
    fragment F4 on Query { ...F5 ...F5 ...F5 }
    fragment F5 on Query { ...F6 ...F6 ...F6 }
    fragment F6 on Query { health { status } }
    """
    r_bomb = client.post("/graphql", json={"query": bomb_query})
    assert r_bomb.status_code == 400

    # Deep nesting > 12 -> 400
    deep_inner = "status"
    for _ in range(14):
        deep_inner = f"a {{ {deep_inner} }}"
    assert client.post("/graphql", json={"query": f"{{ {deep_inner} }}"}).status_code == 400

    # Too many aliases (> 50)
    many_aliases = " ".join(f"a{i}: __typename" for i in range(55))
    assert client.post("/graphql", json={"query": f"{{ {many_aliases} }}"}).status_code == 400

    # 1e1000 non-finite number -> 400 (never 500)
    r_inf = client.post(
        "/graphql",
        json={"query": "{ jobs(limit: 1e1000) { id } }"},
        headers=hdr_a,
    )
    assert r_inf.status_code in (400, 422)

    # Empty effective Object selection via @skip(if: true) -> 400 (never leaks full dict)
    r_empty_sel = client.post(
        "/graphql",
        json={"query": '{ job(jobId: "jobs:j1") { status @skip(if: true) } }'},
        headers=hdr_a,
    )
    assert r_empty_sel.status_code == 400

    # Negative limit/offset clamped safely without crash
    r_neg = client.post(
        "/graphql",
        json={"query": "{ jobs(limit: -5, offset: -10) { id } }"},
        headers=hdr_a,
    )
    assert r_neg.status_code == 200
    assert len(r_neg.json()["data"]["jobs"]) >= 1

    # MEDIUM-05: Pinned startup ops survive 10,005 dynamic inserts
    from app.routes.gap_graphql import INFITRANS_PERSISTED_REGISTRY

    for idx in range(10_005):
        INFITRANS_PERSISTED_REGISTRY.register(f"query Dyn_{idx} {{ __typename }}")
    assert INFITRANS_PERSISTED_REGISTRY.get("GapDecide") is not None
    assert INFITRANS_PERSISTED_REGISTRY.get("Health") is not None

    # MEDIUM-03: /graphql/stream validates maxEvents/deadlineMs, emits 0 frames for maxEvents=0, filters fromSeq
    r_neg_me = client.post(
        "/graphql/stream",
        json={
            "query": "subscription { jobEvents { job_id status } }",
            "extensions": {"gap": {"maxEvents": -1}},
        },
        headers=hdr_a,
    )
    assert r_neg_me.status_code == 422

    r_bad_dl = client.post(
        "/graphql/stream",
        json={
            "query": "subscription { jobEvents { job_id status } }",
            "extensions": {"gap": {"deadlineMs": 0}},
        },
        headers=hdr_a,
    )
    assert r_bad_dl.status_code == 422

    r_zero_ev = client.post(
        "/graphql/stream",
        json={
            "query": 'subscription { jobEvents(jobId: "jobs:j1") { job_id status } }',
            "extensions": {"gap": {"maxEvents": 0}},
        },
        headers=hdr_a,
    )
    assert r_zero_ev.status_code == 200
    assert "event: next" not in r_zero_ev.text
    assert "event: complete" in r_zero_ev.text

    # gapTaskEvents with fromSeq=1 skips initial snapshot (seq=1)
    client.post(
        "/graphql",
        json={
            "query": 'mutation { gap { submitTask(input: { id: "task-sse-1", decide: { state: "hello", questions: [{ key: "q", kind: "NOUL", instructions: "ok?" }] } }) { task_id } } }'
        },
        headers=hdr_a,
    )
    r_t_sse = client.post(
        "/graphql/stream",
        json={
            "query": 'subscription { gapTaskEvents(taskId: "task-sse-1", fromSeq: 1) }',
        },
        headers=hdr_a,
    )
    assert r_t_sse.status_code == 200
    assert "event: next" not in r_t_sse.text
    assert "event: complete" in r_t_sse.text

    # MEDIUM-06: walletLink rejects mismatched challenge message with 400
    r_wl = client.post(
        "/graphql",
        json={
            "query": 'mutation { walletLink(walletAddress: "11111111111111111111111111111111", signature: "sig", message: "forged message", nonce: "nonce123") { id } }'
        },
        headers=hdr_a,
    )
    assert r_wl.status_code == 400
    assert "mismatch" in r_wl.json()["errors"][0]["message"].lower()


def test_r1b_a2a_trace_header_body_merge_max_hops_zero_and_all_endpoints(
    native_env, monkeypatch: pytest.MonkeyPatch
):
    client: TestClient = native_env["client"]
    hdr_a = native_env["hdr_a"]
    from app.config import settings

    # First create a task for GetTask / SubscribeToTask / CancelTask checks
    r_send = client.post(
        "/message:send",
        json={
            "message": {
                "messageId": "m-r1b-1",
                "taskId": "task-r1b-a2a",
                "role": "ROLE_USER",
                "parts": [{"text": "Clinical trial consent clause"}],
            }
        },
        headers=hdr_a,
    )
    assert r_send.status_code == 200

    # HIGH-09: Empty body trace MUST NOT wipe X-GAP-Trace header loop!
    r_wipe = client.post(
        "/message:send",
        json={
            "message": {
                "messageId": "m-r1b-2",
                "role": "ROLE_USER",
                "metadata": {GAP_TRACE_EXT_URI: {"tracePath": [], "hopCount": 0}},
                "parts": [{"text": "Loop wipe check"}],
            }
        },
        headers={
            **hdr_a,
            "X-GAP-Trace": json.dumps({"tracePath": ["infitrans-web"], "hopCount": 1}),
        },
    )
    assert r_wipe.status_code == 412
    assert "GAP_LOOP_DETECTED" in r_wipe.text

    # HIGH-09: GetTask, ListTasks, CancelTask, SubscribeToTask enforce TraceExtension
    loop_hdr = {
        **hdr_a,
        "X-GAP-Trace": json.dumps({"tracePath": ["InfiTrans-Web"], "hopCount": 1}),
    }
    for method, path, body in (
        ("POST", "/a2a", {"jsonrpc": "2.0", "id": 1, "method": "GetTask", "params": {"id": "task-r1b-a2a"}}),
        ("POST", "/a2a", {"jsonrpc": "2.0", "id": 2, "method": "ListTasks", "params": {}}),
        ("POST", "/a2a", {"jsonrpc": "2.0", "id": 3, "method": "CancelTask", "params": {"id": "task-r1b-a2a"}}),
        ("POST", "/a2a", {"jsonrpc": "2.0", "id": 4, "method": "SubscribeToTask", "params": {"id": "task-r1b-a2a"}}),
        ("GET", "/tasks", None),
        ("GET", "/tasks/task-r1b-a2a", None),
        ("POST", "/tasks/task-r1b-a2a:cancel", None),
        ("GET", "/tasks/task-r1b-a2a:subscribe", None),
    ):
        resp = client.request(method, path, json=body, headers=loop_hdr)
        assert resp.status_code == 412, f"{method} {path} expected 412 loop reject, got {resp.status_code}: {resp.text}"
        assert "GAP_LOOP_DETECTED" in resp.text

    # HIGH-09: GAP_MAX_HOPS=0 must fail closed instead of falling back to 4
    monkeypatch.setattr(settings, "GAP_MAX_HOPS", 0)
    r_zero = client.post(
        "/message:send",
        json={
            "message": {
                "messageId": "m-r1b-zero",
                "role": "ROLE_USER",
                "parts": [{"text": "Zero hop check"}],
            }
        },
        headers=hdr_a,
    )
    assert r_zero.status_code == 412
    assert "GAP_LOOP_DETECTED" in r_zero.text


def test_r1b_database_save_a2a_task_owner_isolation_and_spa_path_guard(tmp_path):
    import asyncio
    from unittest.mock import AsyncMock, patch
    import app.database as db_mod
    from app.main import app

    # HIGH-05: database.save_a2a_task rejects cross-tenant overwrite & uses owner_id WHERE clause
    queries: list[tuple[str, dict]] = []

    async def fake_query(sql: str, params: dict | None = None):
        queries.append((sql, dict(params or {})))
        if sql.startswith("SELECT * FROM a2a_tasks"):
            return [{"task_id": "t-own-1", "owner_id": "user:owner_a", "state": "TASK_STATE_SUBMITTED"}]
        return []

    mock_db = MagicMock()
    mock_db.query = AsyncMock(side_effect=fake_query)
    with patch.object(db_mod, "db", mock_db):
        with pytest.raises(PermissionError):
            asyncio.run(
                db_mod.save_a2a_task(
                    {"task_id": "t-own-1", "owner_id": "user:owner_b", "state": "TASK_STATE_CANCELED"}
                )
            )
        asyncio.run(
            db_mod.save_a2a_task(
                {"task_id": "t-own-1", "owner_id": "user:owner_a", "state": "TASK_STATE_COMPLETED"}
            )
        )
    upd_sqls = [q for q in queries if q[0].startswith("UPDATE a2a_tasks")]
    assert len(upd_sqls) == 1
    assert "owner_id = $owner_id" in upd_sqls[0][0]
    assert upd_sqls[0][1]["owner_id"] == "user:owner_a"

    # HIGH-10: Bare ".well-known" returns 404 (not SPA HTML)
    client = TestClient(app, raise_server_exceptions=False)
    assert client.get("/.well-known").status_code == 404


# ---------------------------------------------------------------------------
# 8. Wave R2b Security & Parity Regressions (`MEDIUM-R2-01..03`, `LOW-R2-01..04/07`)
# ---------------------------------------------------------------------------


def test_r2b_recursion_receipt_versions_jwt_a2a_typename_and_db_fixes(native_env):
    import asyncio
    from fastapi import HTTPException
    from app.config import settings
    from app.main import app
    from app.routes.auth import revoke_jwt_token

    client: TestClient = native_env["client"]
    hdr_a = native_env["hdr_a"]
    hdr_admin = native_env["hdr_admin"]

    # [MEDIUM-R2-01] Deeply nested type ref `[[[...1200...]]]` -> 400 cleanly (never 500 RecursionError)
    nested_type = ("[" * 1200) + "String" + ("]" * 1200)
    r_deep_type = client.post(
        "/graphql",
        json={"query": f"query($x: {nested_type}) {{ __typename }}"},
        headers=hdr_a,
    )
    assert r_deep_type.status_code == 400
    assert "errors" in r_deep_type.json()

    r_explain_deep = client.post(
        "/graphql",
        json={
            "query": "query($d: String!) { gap { explain(document: $d) } }",
            "variables": {"d": f"query($x: {nested_type}) {{ __typename }}"},
        },
        headers=hdr_a,
    )
    assert r_explain_deep.status_code == 400

    r_stream_deep = client.post(
        "/graphql/stream",
        json={"query": f"subscription($x: {nested_type}) {{ jobEvents {{ status }} }}"},
        headers=hdr_a,
    )
    assert r_stream_deep.status_code == 400

    # [MEDIUM-R2-03] Runtime versions synced to 2.2.0
    assert app.version == "2.4.0"
    r_card = client.get("/.well-known/agent-card.json")
    assert r_card.status_code == 200
    assert r_card.json()["version"] == "2.4.0"
    r_desc = client.post("/gap/ngc/v1/Describe", json={}, headers=hdr_a)
    assert r_desc.status_code == 200
    assert r_desc.json()["description"]["connectorVersion"] == "2.4.0"

    # [LOW-R2-02] Malformed receipt JSON / non-string expected_spec_hash -> 200 valid=False (never 500)
    r_bad_rec = client.post(
        "/api/gap/receipts/verify",
        json={"receipt": "not json"},
        headers=hdr_a,
    )
    assert r_bad_rec.status_code == 200
    assert r_bad_rec.json()["valid"] is False

    vc = client.get("/api/gap/receipts/jobs:j1", headers=hdr_a).json()
    r_bad_spec = client.post(
        "/api/gap/receipts/verify",
        json={"receipt": vc, "expected_spec_hash": 123},
        headers=hdr_a,
    )
    assert r_bad_spec.status_code == 200
    assert r_bad_spec.json()["valid"] is False

    r_gql_bad_rec = client.post(
        "/graphql",
        json={
            "query": 'mutation { verifyReceipt(receipt: "bad json") { valid error pqc_verified } }'
        },
        headers=hdr_a,
    )
    assert r_gql_bad_rec.status_code == 200
    assert r_gql_bad_rec.json()["data"]["verifyReceipt"]["valid"] is False

    # [LOW-R2-03] A2A ListTasks invalid pageSize="abc" and pageSize=1e400 -> 400 (never 500)
    r_bad_ps = client.post(
        "/a2a",
        json={"jsonrpc": "2.0", "id": 1, "method": "ListTasks", "params": {"pageSize": "abc"}},
        headers=hdr_a,
    )
    assert r_bad_ps.status_code == 400
    assert r_bad_ps.json()["error"]["data"]["code"] == "INVALID_ARGUMENT"

    r_inf_ps = client.post(
        "/a2a",
        content='{"jsonrpc":"2.0","id":2,"method":"ListTasks","params":{"pageSize":1e400}}',
        headers={"Content-Type": "application/json", **hdr_a},
    )
    assert r_inf_ps.status_code == 400
    assert r_inf_ps.json()["error"]["data"]["code"] == "INVALID_ARGUMENT"

    # [LOW-R2-06] EdDSA JWT with huge iat=10**400 -> 401 cleanly (never 500 OverflowError)
    now_ts = int(datetime.now(timezone.utc).timestamp())
    huge_iat_tok = sign_eddsa_jwt(
        {
            "sub": USER_A["username"],
            "uid": USER_A["id"],
            "jti": "jti-huge-iat",
            "iat": 10**400,
            "exp": now_ts + 3600,
            "iss": settings.AUTH_JWT_ISSUER,
            "aud": settings.AUTH_JWT_AUDIENCE,
        },
        native_env["priv_jwt"],
    )
    assert (
        client.post(
            "/graphql",
            json={"query": "{ me { id } }"},
            headers={"Authorization": f"Bearer {huge_iat_tok}"},
        ).status_code
        == 401
    )

    # [LOW-R2-01] Case-insensitive bearer prefix + fail-closed revoke_jwt_token on empty token / missing jti
    with pytest.raises(HTTPException) as exc_empty:
        asyncio.run(revoke_jwt_token("", {"id": USER_A["id"], "_auth_method": "jwt"}))
    assert exc_empty.value.status_code == 401

    tok_no_jti = sign_eddsa_jwt(
        {
            "sub": USER_A["username"],
            "uid": USER_A["id"],
            "iat": now_ts,
            "exp": now_ts + 3600,
            "iss": settings.AUTH_JWT_ISSUER,
            "aud": settings.AUTH_JWT_AUDIENCE,
        },
        native_env["priv_jwt"],
    )
    with pytest.raises(HTTPException) as exc_nojti:
        asyncio.run(revoke_jwt_token(tok_no_jti, {"id": USER_A["id"], "_auth_method": "jwt"}))
    assert exc_nojti.value.status_code == 401

    r_lower_bearer = client.post(
        "/graphql",
        json={"query": "mutation { logout { ok message } }"},
        headers={"Authorization": f"bearer {native_env['tok_a']}"},
    )
    assert r_lower_bearer.status_code == 200
    assert r_lower_bearer.json()["data"]["logout"]["ok"] is True

    # [LOW-R2-04] Admin page __typename matches InfiTransAdmin{Users,Jobs,Payments}Page
    r_au = client.post(
        "/graphql",
        json={"query": "{ adminUsers { __typename total page limit pages users { id } } }"},
        headers=hdr_admin,
    )
    assert r_au.status_code == 200
    assert r_au.json()["data"]["adminUsers"]["__typename"] == "InfiTransAdminUsersPage"

    r_aj = client.post(
        "/graphql",
        json={"query": "{ adminJobs { __typename total page pages jobs { id } } }"},
        headers=hdr_admin,
    )
    assert r_aj.status_code == 200
    assert r_aj.json()["data"]["adminJobs"]["__typename"] == "InfiTransAdminJobsPage"

    r_ap = client.post(
        "/graphql",
        json={"query": "{ adminBillingPayments { __typename total page pages payments { id } } }"},
        headers=hdr_admin,
    )
    assert r_ap.status_code == 200
    assert r_ap.json()["data"]["adminBillingPayments"]["__typename"] == "InfiTransAdminPaymentsPage"

    # [MEDIUM-R2-02] orchestrator return dicts include source_lang & detected_source_lang
    import inspect
    from app.agent.orchestrator import Orchestrator

    orch_src = inspect.getsource(Orchestrator)
    assert orch_src.count('"detected_source_lang": source_lang') >= 4


def test_r2b_save_a2a_task_legacy_empty_owner():
    import asyncio
    import app.database as db_mod

    # [LOW-R2-07] database.save_a2a_task legacy empty owner_id SQL WHERE handling
    legacy_queries: list[tuple[str, dict]] = []

    async def fake_legacy_query(sql: str, params: dict | None = None):
        legacy_queries.append((sql, dict(params or {})))
        if sql.startswith("SELECT * FROM a2a_tasks"):
            return [{"task_id": "t-legacy-1", "owner_id": "", "state": "TASK_STATE_SUBMITTED"}]
        return []

    mock_legacy_db = MagicMock()
    mock_legacy_db.query = AsyncMock(side_effect=fake_legacy_query)
    with patch.object(db_mod, "db", mock_legacy_db):
        asyncio.run(
            db_mod.save_a2a_task(
                {"task_id": "t-legacy-1", "owner_id": "user:any", "state": "TASK_STATE_COMPLETED"}
            )
        )
    upd_legacy = [q for q in legacy_queries if q[0].startswith("UPDATE a2a_tasks")]
    assert len(upd_legacy) == 1
    assert "(owner_id = '' OR owner_id = NONE)" in upd_legacy[0][0]
