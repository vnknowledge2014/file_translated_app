"""GAP v1.4.0 (Milestone M17) native integration & fast-path cache tests."""

from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import app.database as db_mod
import app.routes.gap_graphql as gap_graphql_mod
import app.storage as storage_mod
from app.agent.gap_crypto import (
    export_ed25519_privkey_pem,
    export_ed25519_pubkey_pem,
    generate_ed25519_keypair,
)
from app.agent.gap_protocol import (
    GAP_PROTOCOL_VERSION,
    verify_agent_card_signatures,
)
from app.auth import create_access_token, hash_api_key
from app.config import Settings, settings
from app.database import JobRecord
from app.routes.gap_graphql import (
    get_operation_cache,
    get_response_cache,
    reset_operation_cache,
    reset_response_cache,
)
from app.security import upload_limiter
from tests.conftest import TEST_USER_A, TEST_USER_B

RAW_API_KEY_A = "itk_read_v140_unit_test_secret_key_001"


class _V140SurrealDouble:
    """In-memory Surreal double supporting JWT/API-key auth and M17 fast-path tests."""

    def __init__(self) -> None:
        self.users: dict[str, dict[str, Any]] = {}
        self.api_keys: dict[str, dict[str, Any]] = {}
        self.jobs: dict[str, JobRecord] = {}
        self.a2a_tasks: dict[str, dict[str, Any]] = {}
        self.calls: dict[str, int] = {"list_jobs": 0}

    async def query(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        p = params or {}
        if "FROM revoked_token" in sql:
            return []
        if "FROM user WHERE id = type::record($uid)" in sql or "FROM type::record($uid)" in sql:
            uid = str(p.get("uid") or "")
            u = self.users.get(uid)
            return [copy.deepcopy(u)] if u else []
        if "FROM api_key WHERE key_hash = $hash" in sql:
            kh = str(p.get("hash") or "")
            for k in self.api_keys.values():
                if k.get("key_hash") == kh and k.get("is_active", True):
                    return [copy.deepcopy(k)]
            return []
        if "FROM jobs" in sql:
            owner_id = p.get("owner_id")
            status = p.get("status")
            return [
                j.model_dump()
                for j in self.jobs.values()
                if (not owner_id or j.owner_id == owner_id)
                and (not status or j.status == status)
            ]
        return []

    async def select(self, record_id: str) -> Any:
        if record_id in self.jobs:
            return self.jobs[record_id].model_dump()
        return None


def _seed_v140_double() -> _V140SurrealDouble:
    now = datetime.now(timezone.utc)
    store = _V140SurrealDouble()
    store.users[TEST_USER_A["id"]] = {
        **TEST_USER_A,
        "plan": "pro",
        "pages_used_month": 3,
        "pages_limit": 5000,
    }
    store.users[TEST_USER_B["id"]] = {
        **TEST_USER_B,
        "plan": "free",
        "pages_used_month": 1,
        "pages_limit": 100,
    }
    store.api_keys["api_key:v140_a"] = {
        "id": "api_key:v140_a",
        "name": "v140-read",
        "key_prefix": RAW_API_KEY_A[:20],
        "owner_id": TEST_USER_A["id"],
        "key_hash": hash_api_key(RAW_API_KEY_A),
        "scope": "read",
        "requests_count": 0,
        "requests_limit": None,
        "pages_used": 0,
        "pages_limit": None,
        "is_active": True,
        "created_at": now.isoformat(),
    }
    store.jobs["jobs:v140_a1"] = JobRecord(
        id="jobs:v140_a1",
        owner_id=TEST_USER_A["id"],
        filename="alice_v140_completed.docx",
        file_type="docx",
        file_path="uploads/v140_a1/alice_v140_completed.docx",
        status="completed",
        progress=1.0,
        source_lang="ja",
        target_lang="vi",
        domain="it",
        model="gemini",
        created_at=now - timedelta(minutes=5),
        updated_at=now - timedelta(minutes=1),
    )
    store.jobs["jobs:v140_a2"] = JobRecord(
        id="jobs:v140_a2",
        owner_id=TEST_USER_A["id"],
        filename="alice_v140_queued.docx",
        file_type="docx",
        file_path="uploads/v140_a2/alice_v140_queued.docx",
        status="queued",
        progress=0.0,
        source_lang="ja",
        target_lang="vi",
        domain="general",
        model="gemini",
        created_at=now - timedelta(minutes=2),
        updated_at=now - timedelta(minutes=1),
    )
    store.jobs["jobs:v140_b1"] = JobRecord(
        id="jobs:v140_b1",
        owner_id=TEST_USER_B["id"],
        filename="bob_v140_private.docx",
        file_type="docx",
        file_path="uploads/v140_b1/bob_v140_private.docx",
        status="completed",
        progress=1.0,
        source_lang="en",
        target_lang="vi",
        domain="legal",
        model="gemini",
        created_at=now - timedelta(minutes=3),
        updated_at=now - timedelta(minutes=1),
    )
    return store


@pytest.fixture
def v140_env(monkeypatch: pytest.MonkeyPatch, tmp_path):
    temp_dir = tmp_path / "temp"
    temp_dir.mkdir(exist_ok=True)
    monkeypatch.setattr(settings, "TEMP_DIR", str(temp_dir))

    store = _seed_v140_double()
    priv_srv, pub_srv = generate_ed25519_keypair(backend="pure_python")
    _, pub_apr = generate_ed25519_keypair(backend="pure_python")

    monkeypatch.setattr(settings, "GAP_ENABLED", True)
    monkeypatch.setattr(settings, "GAP_CONNECTOR_ID", "infitrans-web")
    monkeypatch.setattr(
        settings,
        "GAP_CONNECTOR_AUTH_SECRET",
        "gap-v140-connector-shared-secret-token-value-1234",
    )
    monkeypatch.setattr(
        settings,
        "GAP_RECEIPT_SIGNING_KEY",
        export_ed25519_privkey_pem(priv_srv).decode("ascii"),
    )
    monkeypatch.setattr(
        settings,
        "GAP_APPROVAL_PUBKEY",
        export_ed25519_pubkey_pem(pub_apr).decode("ascii"),
    )
    monkeypatch.setattr(settings, "GAP_SPOTLIGHT_UNTRUSTED", False)
    monkeypatch.setattr(settings, "GAP_RESPONSE_CACHE_ENABLED", False)
    monkeypatch.setattr(settings, "GAP_OPERATION_CACHE_ENABLED", True)
    monkeypatch.setattr(settings, "GAP_OPERATION_CACHE_MAX_ENTRIES", 4096)
    monkeypatch.setattr(settings, "GAP_PRE_PARSE_RESPONSE_CACHE", True)
    upload_limiter._hits.clear()
    reset_response_cache()
    reset_operation_cache()

    async def fake_list_jobs(
        limit: int = 20,
        owner_id: str | None = None,
        status: str | None = None,
        offset: int = 0,
        ids: list[str] | None = None,
    ) -> list[JobRecord]:
        store.calls["list_jobs"] += 1
        out = [
            copy.deepcopy(j)
            for j in store.jobs.values()
            if (not owner_id or j.owner_id == owner_id)
            and (not status or j.status == status)
            and (not ids or j.id in ids)
        ]
        out.sort(
            key=lambda x: x.created_at or datetime.min.replace(tzinfo=timezone.utc),
            reverse=True,
        )
        return out[offset : offset + limit]

    async def fake_get_job(job_id: str) -> JobRecord | None:
        full_id = job_id if str(job_id).startswith("jobs:") else f"jobs:{job_id}"
        rec = store.jobs.get(full_id)
        return copy.deepcopy(rec) if rec else None

    async def fake_save_a2a_task(task_data: dict[str, Any]) -> dict[str, Any]:
        tid = str(task_data.get("task_id") or "")
        row = copy.deepcopy(task_data)
        row.setdefault("id", f"a2a_tasks:{tid}")
        store.a2a_tasks[tid] = row
        return copy.deepcopy(row)

    async def fake_get_a2a_task(
        task_id: str, *, owner_id: str | None = None
    ) -> dict[str, Any] | None:
        row = store.a2a_tasks.get(task_id)
        if not row:
            return None
        if owner_id is not None and row.get("owner_id") != owner_id:
            return None
        return copy.deepcopy(row)

    async def fake_list_a2a_tasks(
        owner_id: str,
        *,
        context_id: str | None = None,
        state: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        rows = [
            copy.deepcopy(row)
            for row in store.a2a_tasks.values()
            if row.get("owner_id") == owner_id
            and (not context_id or row.get("context_id") == context_id)
            and (not state or row.get("state") == state)
        ]
        return rows[offset : offset + max(1, min(int(limit), 200))]

    from app import main as main_mod
    from app.main import app
    from app.routes import admin as admin_routes_mod
    from app.routes import api_keys as api_keys_routes_mod
    from app.routes import jobs as jobs_routes_mod
    from app.routes import upload as upload_routes_mod

    mock_storage = MagicMock()
    mock_storage.uploads_bucket = "uploads"
    mock_storage.outputs_bucket = "outputs"
    mock_storage.ensure_buckets = MagicMock()
    mock_storage.parse_s3_uri = MagicMock(return_value=("uploads", "mock.docx"))

    pool = MagicMock()
    pool.max_workers = 2
    pool.active_count = 0
    pool.queue_size = 0
    pool.is_active = MagicMock(return_value=False)
    llm_client = MagicMock()
    llm_client.health_check = AsyncMock(return_value=True)
    monkeypatch.setattr(app.state, "llm_client", llm_client, raising=False)
    monkeypatch.setattr(app.state, "worker_pool", pool, raising=False)
    monkeypatch.setattr(app.state, "gap_in_flight_limiter", None, raising=False)
    monkeypatch.setattr(db_mod, "_initialized", False)

    token_a = create_access_token(
        data={"sub": "alice", "uid": TEST_USER_A["id"]},
        expires_delta=timedelta(hours=1),
    )
    token_b = create_access_token(
        data={"sub": "bob", "uid": TEST_USER_B["id"]},
        expires_delta=timedelta(hours=1),
    )

    with (
        patch.object(db_mod, "db", store),
        patch.object(api_keys_routes_mod, "db", store),
        patch.object(jobs_routes_mod, "db", store),
        patch.object(admin_routes_mod, "db", store),
        patch.object(storage_mod, "storage", mock_storage),
        patch.object(main_mod, "storage", mock_storage),
        patch.object(jobs_routes_mod, "storage", mock_storage),
        patch.object(upload_routes_mod, "storage", mock_storage),
        patch.object(db_mod, "list_jobs", side_effect=fake_list_jobs),
        patch.object(db_mod, "get_job", side_effect=fake_get_job),
        patch.object(db_mod, "save_a2a_task", side_effect=fake_save_a2a_task),
        patch.object(db_mod, "get_a2a_task", side_effect=fake_get_a2a_task),
        patch.object(db_mod, "list_a2a_tasks", side_effect=fake_list_a2a_tasks),
    ):
        client = TestClient(app)
        yield {
            "client": client,
            "store": store,
            "pub_srv": pub_srv,
            "headers_a": {"Authorization": f"Bearer {token_a}"},
            "headers_b": {"Authorization": f"Bearer {token_b}"},
            "api_key_headers_a": {"X-API-Key": RAW_API_KEY_A},
            "ngc_headers_a": {
                "Authorization": f"Bearer {token_a}",
                "Content-Type": "application/json",
            },
        }

    reset_response_cache()
    reset_operation_cache()


def test_gap_v140_capabilities_status_and_agent_card(v140_env):
    client: TestClient = v140_env["client"]
    assert GAP_PROTOCOL_VERSION in ("1.4.0", "1.4.1", "1.5.0", "1.5.1", "2.0.0", "2.0.1", "2.1.0", "2.1.1", "2.2.0")

    # Facade status exposes current GAP version, gapbFraming, and fastPath metadata
    r_status = client.get("/api/gap/status", headers=v140_env["headers_a"])
    assert r_status.status_code == 200
    st = r_status.json()
    assert st["gapVersion"] == GAP_PROTOCOL_VERSION
    assert st["gapbFraming"] == "v1"
    assert st["fastPath"]["operationCacheEnabled"] is True
    assert st["fastPath"]["operationCacheMaxEntries"] == 4096
    assert st["fastPath"]["preParseResponseCache"] is True
    assert "hits" in st["fastPath"]["operationCache"]
    assert "entries" in st["fastPath"]["responseCache"]

    # GraphQL gapStatus, gap.status, and gap.metaGraph expose fastPath & gapVersion
    gql_status_q = """
    {
      gapStatus { version gapVersion gapbFraming fastPath { operationCacheEnabled preParseResponseCache } }
      gap {
        status { gapVersion gapbFraming fastPath { operationCacheMaxEntries } }
        metaGraph { version gapbFraming fastPath { operationCacheEnabled } }
      }
    }
    """
    r_gql = client.post(
        "/graphql", headers=v140_env["headers_a"], json={"query": gql_status_q}
    )
    assert r_gql.status_code == 200
    gql_data = r_gql.json()["data"]
    assert gql_data["gapStatus"]["gapVersion"] == GAP_PROTOCOL_VERSION
    assert gql_data["gapStatus"]["gapbFraming"] == "v1"
    assert gql_data["gapStatus"]["fastPath"]["preParseResponseCache"] is True
    assert gql_data["gap"]["status"]["fastPath"]["operationCacheMaxEntries"] == 4096
    assert gql_data["gap"]["metaGraph"]["version"] == GAP_PROTOCOL_VERSION
    assert gql_data["gap"]["metaGraph"]["gapbFraming"] == "v1"

    # AG-UI capabilities advertise GAP_PROTOCOL_VERSION + gapbFraming + fastPath
    for path in ("/ag-ui/capabilities", "/api/gap/ag-ui/capabilities"):
        r_cap = client.get(path)
        assert r_cap.status_code == 200
        cap = r_cap.json()
        assert cap["gapVersion"] == GAP_PROTOCOL_VERSION
        assert cap["gapbFraming"] == "v1"
        assert cap["fastPath"]["operationCacheEnabled"] is True
        assert cap["fastPath"]["preParseResponseCache"] is True
        assert f"GraphQL Native {GAP_PROTOCOL_VERSION}" in cap["protocolAxes"]

    # NGC Describe advertises GAP_PROTOCOL_VERSION fastPath & gapbFraming
    r_desc = client.post(
        "/gap/ngc/v1/Describe", headers=v140_env["ngc_headers_a"], json={}
    )
    assert r_desc.status_code == 200
    desc = r_desc.json()["description"]
    assert desc["gapVersion"] == GAP_PROTOCOL_VERSION
    assert desc["gapbFraming"] == "v1"
    assert desc["capabilities"]["gapbFraming"] == "v1"
    assert desc["capabilities"]["operationCache"] is True
    assert desc["capabilities"]["preParseResponseCache"] is True
    assert desc["fastPath"]["operationCacheEnabled"] is True
    assert desc["meta"]["gapbFraming"] == "v1"

    # A2A AgentCard endpoints carry signed GAP_PROTOCOL_VERSION fastPath capabilities
    for card_path in (
        "/.well-known/agent-card.json",
        "/api/gap/agent-card.json",
        "/.well-known/agent.json",
    ):
        r_card = client.get(card_path)
        assert r_card.status_code == 200
        card = r_card.json()
        assert card["gapVersion"] == GAP_PROTOCOL_VERSION
        assert card["capabilities"]["responseCache"]["gapbFraming"] == "v1"
        assert card["capabilities"]["responseCache"]["operationCacheEnabled"] is True
        assert card["capabilities"]["responseCache"]["preParseResponseCache"] is True
        assert verify_agent_card_signatures(card, v140_env["pub_srv"]) is True


def test_operation_cache_hit_miss_isolation_and_variable_coercion(
    v140_env, monkeypatch: pytest.MonkeyPatch
):
    client: TestClient = v140_env["client"]
    monkeypatch.setattr(settings, "GAP_RESPONSE_CACHE_ENABLED", False)
    monkeypatch.setattr(settings, "GAP_OPERATION_CACHE_ENABLED", True)
    reset_response_cache()
    reset_operation_cache()

    orig_parse = gap_graphql_mod._parse_graphql_query
    parse_calls = 0

    def spy_parse(doc_str: str, op_name: str | None):
        nonlocal parse_calls
        parse_calls += 1
        return orig_parse(doc_str, op_name)

    monkeypatch.setattr(gap_graphql_mod, "_parse_graphql_query", spy_parse)

    q_jobs = "query JobsByStatus($st: String) { jobs(status: $st) { id status } }"

    # 1. First request -> OperationCache miss, parser called once
    r1 = client.post(
        "/graphql",
        headers=v140_env["headers_a"],
        json={"query": q_jobs, "variables": {"st": "completed"}},
    )
    assert r1.status_code == 200
    assert r1.headers.get("X-GAP-Operation-Cache") == "miss"
    assert parse_calls == 1
    assert [j["id"] for j in r1.json()["data"]["jobs"]] == ["jobs:v140_a1"]

    # 2. Second request with DIFFERENT variable -> OperationCache hit, parser SKIPPED, variable coerced
    r2 = client.post(
        "/graphql",
        headers=v140_env["headers_a"],
        json={"query": q_jobs, "variables": {"st": "queued"}},
    )
    assert r2.status_code == 200
    assert r2.headers.get("X-GAP-Operation-Cache") == "hit"
    assert parse_calls == 1
    assert [j["id"] for j in r2.json()["data"]["jobs"]] == ["jobs:v140_a2"]

    # 3. @skip(if: $skipDom) evaluates per-request even on OperationCache hit
    q_skip = "query DynSkip($skipDom: Boolean!) { jobs { id } domains @skip(if: $skipDom) { code } }"
    rs1 = client.post(
        "/graphql",
        headers=v140_env["headers_a"],
        json={"query": q_skip, "variables": {"skipDom": False}},
    )
    assert rs1.status_code == 200
    assert rs1.headers.get("X-GAP-Operation-Cache") == "miss"
    assert "domains" in rs1.json()["data"]
    assert parse_calls == 2

    rs2 = client.post(
        "/graphql",
        headers=v140_env["headers_a"],
        json={"query": q_skip, "variables": {"skipDom": True}},
    )
    assert rs2.status_code == 200
    assert rs2.headers.get("X-GAP-Operation-Cache") == "hit"
    assert "domains" not in rs2.json()["data"]
    assert parse_calls == 2

    # 4. Tenant isolation: Bob gets miss even for identical query AST
    r_bob = client.post(
        "/graphql",
        headers=v140_env["headers_b"],
        json={"query": q_jobs, "variables": {"st": "completed"}},
    )
    assert r_bob.status_code == 200
    assert r_bob.headers.get("X-GAP-Operation-Cache") == "miss"
    assert [j["id"] for j in r_bob.json()["data"]["jobs"]] == ["jobs:v140_b1"]
    assert parse_calls == 3

    # 5. Principal visibility isolation: Alice via API Key gets miss vs Alice via JWT
    r_apikey = client.post(
        "/graphql",
        headers=v140_env["api_key_headers_a"],
        json={"query": q_jobs, "variables": {"st": "completed"}},
    )
    assert r_apikey.status_code == 200
    assert r_apikey.headers.get("X-GAP-Operation-Cache") == "miss"
    assert parse_calls == 4

    # 6. Policy version isolation: changing GAP_SPOTLIGHT_UNTRUSTED causes miss
    monkeypatch.setattr(settings, "GAP_SPOTLIGHT_UNTRUSTED", True)
    r_pol = client.post(
        "/graphql",
        headers=v140_env["headers_a"],
        json={"query": q_jobs, "variables": {"st": "completed"}},
    )
    assert r_pol.status_code == 200
    assert r_pol.headers.get("X-GAP-Operation-Cache") == "miss"
    assert parse_calls == 5

    # 7. Syntax error or unauthenticated private op does NOT populate OperationCache
    bad_before = get_operation_cache().stats()["entries"]
    r_bad = client.post("/graphql", headers=v140_env["headers_a"], json={"query": "{ broken ("})
    r_unauth = client.post("/graphql", json={"query": q_jobs, "variables": {"st": "completed"}})
    assert r_bad.status_code == 400
    assert r_unauth.status_code == 401
    assert get_operation_cache().stats()["entries"] == bad_before


def test_pre_parse_response_cache_fast_path_and_bypasses(
    v140_env, monkeypatch: pytest.MonkeyPatch
):
    client: TestClient = v140_env["client"]
    store: _V140SurrealDouble = v140_env["store"]
    monkeypatch.setattr(settings, "GAP_RESPONSE_CACHE_ENABLED", True)
    monkeypatch.setattr(settings, "GAP_OPERATION_CACHE_ENABLED", True)
    monkeypatch.setattr(settings, "GAP_PRE_PARSE_RESPONSE_CACHE", True)
    reset_response_cache()
    reset_operation_cache()

    orig_parse = gap_graphql_mod._parse_graphql_query
    parse_calls = 0

    def spy_parse(doc_str: str, op_name: str | None):
        nonlocal parse_calls
        parse_calls += 1
        return orig_parse(doc_str, op_name)

    monkeypatch.setattr(gap_graphql_mod, "_parse_graphql_query", spy_parse)

    q = "{ jobs { id filename status } }"

    # 1. Miss -> populates both OperationCache and pre-parse ResponseCache
    r1 = client.post("/graphql", headers=v140_env["headers_a"], json={"query": q})
    assert r1.status_code == 200
    assert r1.headers.get("X-GAP-Response-Cache") == "miss"
    assert r1.headers.get("X-GAP-Operation-Cache") == "miss"
    assert r1.headers.get("X-GAP-Fast-Path") is None
    assert parse_calls == 1
    assert store.calls["list_jobs"] == 1

    # 2. Pre-Parse fast-path HIT -> parser & DB skipped completely!
    r2 = client.post("/graphql", headers=v140_env["headers_a"], json={"query": q})
    assert r2.status_code == 200
    assert r2.headers.get("X-GAP-Response-Cache") == "hit"
    assert r2.headers.get("X-GAP-Fast-Path") == "pre-parse"
    assert parse_calls == 1
    assert store.calls["list_jobs"] == 1
    assert r2.json() == r1.json()
    assert get_response_cache().stats()["hits"] >= 1

    # 3. Tenant isolation: Bob MUST miss
    r_bob = client.post("/graphql", headers=v140_env["headers_b"], json={"query": q})
    assert r_bob.status_code == 200
    assert r_bob.headers.get("X-GAP-Response-Cache") == "miss"
    assert r_bob.headers.get("X-GAP-Fast-Path") is None
    assert [j["id"] for j in r_bob.json()["data"]["jobs"]] == ["jobs:v140_b1"]

    # 4. Fail-closed pre-parse bypasses (`requires_receipt`, `dry_run`, `idempotency_key`, `tainted`, `SSE`)
    bypass_payloads = [
        {"query": q, "extensions": {"gap": {"requireReceipt": True}}},
        {"query": q, "extensions": {"gap": {"dryRun": True}}},
        {"query": q, "extensions": {"gap": {"idempotencyKey": "idem-v140"}}},
    ]
    for payload in bypass_payloads:
        rb1 = client.post("/graphql", headers=v140_env["headers_a"], json=payload)
        rb2 = client.post("/graphql", headers=v140_env["headers_a"], json=payload)
        assert rb1.status_code == 200 and rb2.status_code == 200
        assert rb1.headers.get("X-GAP-Fast-Path") != "pre-parse"
        assert rb2.headers.get("X-GAP-Fast-Path") != "pre-parse"
        assert rb2.headers.get("X-GAP-Response-Cache") != "hit"

    monkeypatch.setattr(settings, "GAP_SPOTLIGHT_UNTRUSTED", True)
    rt1 = client.post("/graphql", headers=v140_env["headers_a"], json={"query": q})
    rt2 = client.post("/graphql", headers=v140_env["headers_a"], json={"query": q})
    assert rt1.headers.get("X-GAP-Fast-Path") != "pre-parse"
    assert rt2.headers.get("X-GAP-Fast-Path") != "pre-parse"
    assert rt2.headers.get("X-GAP-Response-Cache") != "hit"
    monkeypatch.setattr(settings, "GAP_SPOTLIGHT_UNTRUSTED", False)

    r_sse = client.post(
        "/graphql/stream",
        headers=v140_env["headers_a"],
        json={
            "query": 'subscription { jobEvents(jobId: "jobs:v140_a1") { job_id status } }',
            "extensions": {"gap": {"maxEvents": 1, "deadlineMs": 100}},
        },
    )
    assert r_sse.status_code == 200
    assert r_sse.headers.get("X-GAP-Fast-Path") != "pre-parse"
    assert r_sse.headers.get("X-GAP-Response-Cache") != "hit"

    # 5. Immediate mutation invalidation (including nested partial mutation under `gap`)
    r_hit_before = client.post("/graphql", headers=v140_env["headers_a"], json={"query": q})
    assert r_hit_before.headers.get("X-GAP-Response-Cache") == "hit"
    assert r_hit_before.headers.get("X-GAP-Fast-Path") == "pre-parse"

    r_nested_mut = client.post(
        "/graphql",
        headers=v140_env["headers_a"],
        json={
            "query": (
                'mutation { gap { '
                's: submitTask(input: { id: "v140-t1", kind: "translation_ping", prompt: "ok" }) { id status } '
                'c: cancelTask(id: "missing-999") { id } '
                '} }'
            )
        },
    )
    assert r_nested_mut.status_code == 404
    r_after_mut = client.post("/graphql", headers=v140_env["headers_a"], json={"query": q})
    assert r_after_mut.status_code == 200
    assert r_after_mut.headers.get("X-GAP-Response-Cache") == "miss"

    # 6. Pre-parse disabled fallback still uses post-parse ResponseCache without X-GAP-Fast-Path
    monkeypatch.setattr(settings, "GAP_PRE_PARSE_RESPONSE_CACHE", False)
    reset_response_cache()
    rp1 = client.post("/graphql", headers=v140_env["headers_a"], json={"query": q})
    rp2 = client.post("/graphql", headers=v140_env["headers_a"], json={"query": q})
    assert rp1.headers.get("X-GAP-Response-Cache") == "miss"
    assert rp2.headers.get("X-GAP-Response-Cache") == "hit"
    assert rp2.headers.get("X-GAP-Fast-Path") is None


def test_config_v140_operation_cache_settings_and_validate(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("GAP_OPERATION_CACHE_ENABLED", raising=False)
    monkeypatch.delenv("GAP_OPERATION_CACHE_MAX_ENTRIES", raising=False)
    monkeypatch.delenv("GAP_PRE_PARSE_RESPONSE_CACHE", raising=False)

    cfg = Settings()
    cfg.APP_ENV = "production"
    cfg.SECRET_KEY = "p" * 48
    cfg.SURREALDB_PASS = "non-default-db-secret"
    cfg.MINIO_SECRET_KEY = "non-default-minio-secret"
    cfg.CORS_ORIGINS = ["https://app.infitrans.local"]
    cfg.GAP_CONNECTOR_AUTH_SECRET = "gap-prod-connector-auth-secret-1234567890"
    assert cfg.GAP_OPERATION_CACHE_ENABLED is True
    assert cfg.GAP_OPERATION_CACHE_MAX_ENTRIES == 4096
    assert cfg.GAP_PRE_PARSE_RESPONSE_CACHE is True
    assert not any("GAP_OPERATION_CACHE_MAX_ENTRIES" in p for p in cfg.validate())

    # Runtime attribute override below 1 or above 1_000_000 triggers validation error
    for invalid_max in (0, -5, 1_000_001):
        cfg_bad = Settings()
        cfg_bad.APP_ENV = "production"
        cfg_bad.SECRET_KEY = "p" * 48
        cfg_bad.SURREALDB_PASS = "non-default-db-secret"
        cfg_bad.MINIO_SECRET_KEY = "non-default-minio-secret"
        cfg_bad.CORS_ORIGINS = ["https://app.infitrans.local"]
        cfg_bad.GAP_CONNECTOR_AUTH_SECRET = "gap-prod-connector-auth-secret-1234567890"
        cfg_bad.GAP_OPERATION_CACHE_MAX_ENTRIES = invalid_max
        assert any(
            "GAP_OPERATION_CACHE_MAX_ENTRIES" in p for p in cfg_bad.validate()
        )

    # Env override out of range clamps cleanly AND still reports validate() error
    monkeypatch.setenv("GAP_OPERATION_CACHE_MAX_ENTRIES", "0")
    cfg_env_low = Settings()
    assert cfg_env_low.GAP_OPERATION_CACHE_MAX_ENTRIES == 1
    assert any("GAP_OPERATION_CACHE_MAX_ENTRIES" in p for p in cfg_env_low.validate())

    monkeypatch.setenv("GAP_OPERATION_CACHE_MAX_ENTRIES", "2000000")
    cfg_env_high = Settings()
    assert cfg_env_high.GAP_OPERATION_CACHE_MAX_ENTRIES == 1_000_000
    assert any("GAP_OPERATION_CACHE_MAX_ENTRIES" in p for p in cfg_env_high.validate())


def test_response_cache_canonical_bypasses_and_promote_isolation(
    v140_env, monkeypatch: pytest.MonkeyPatch
):
    client: TestClient = v140_env["client"]
    store: _V140SurrealDouble = v140_env["store"]
    monkeypatch.setattr(settings, "GAP_RESPONSE_CACHE_ENABLED", True)
    monkeypatch.setattr(settings, "GAP_OPERATION_CACHE_ENABLED", True)
    monkeypatch.setattr(settings, "GAP_PRE_PARSE_RESPONSE_CACHE", True)
    reset_response_cache()
    reset_operation_cache()

    q = "{ jobs { id filename status } }"

    # Warm pre-parse + post-parse cache cleanly
    r_warm1 = client.post("/graphql", headers=v140_env["headers_a"], json={"query": q})
    r_warm2 = client.post("/graphql", headers=v140_env["headers_a"], json={"query": q})
    assert r_warm1.status_code == 200 and r_warm2.status_code == 200
    assert r_warm1.headers.get("X-GAP-Response-Cache") == "miss"
    assert r_warm2.headers.get("X-GAP-Response-Cache") == "hit"
    assert r_warm2.headers.get("X-GAP-Fast-Path") == "pre-parse"
    assert "extensions" not in r_warm2.json()

    # MEDIUM-1: Canonical receipt/budget/taint JSON extension bypasses NEVER get pre-parse hit
    canonical_bypass_payloads = [
        {"query": q, "extensions": {"gap": {"requires": ["executionReceipt"]}}},
        {"query": q, "extensions": {"gap": {"features": ["executionReceipt"]}}},
        {"query": q, "extensions": {"gap": {"budget": {"costUnits": 100}}}},
        {"query": q, "extensions": {"gap": {"maxCost": 0}}},
        {"query": q, "extensions": {"gap": {"costBudget": 0}}},
        {"query": q, "extensions": {"gap": {"clientCostBudget": 0}}},
        {"query": q, "extensions": {"gap": {"tainted": True}}},
        {"query": q, "extensions": {"gap": {"taintedDataflow": True}}},
        {"query": q, "extensions": {"gap": {"tainted_dataflow": True}}},
    ]
    for payload in canonical_bypass_payloads:
        r_a = client.post("/graphql", headers=v140_env["headers_a"], json=payload)
        r_b = client.post("/graphql", headers=v140_env["headers_a"], json=payload)
        assert r_a.status_code == 200 and r_b.status_code == 200
        assert r_a.headers.get("X-GAP-Fast-Path") is None, payload
        assert r_b.headers.get("X-GAP-Fast-Path") is None, payload
        assert r_a.headers.get("X-GAP-Response-Cache") != "hit", payload
        assert r_b.headers.get("X-GAP-Response-Cache") != "hit", payload

    # M20 C5: HTTP Idempotency-Key header bypasses both pre-parse and post-parse cache;
    # legacy X-Idempotency-Key is ignored.
    idem_headers = {**v140_env["headers_a"], "Idempotency-Key": "http-idem-v140-1"}
    r_hi1 = client.post("/graphql", headers=idem_headers, json={"query": q})
    r_hi2 = client.post("/graphql", headers=idem_headers, json={"query": q})
    assert r_hi1.status_code == 200 and r_hi2.status_code == 200
    assert r_hi1.headers.get("X-GAP-Fast-Path") is None
    assert r_hi2.headers.get("X-GAP-Fast-Path") is None
    assert r_hi2.headers.get("X-GAP-Response-Cache") != "hit"

    reset_response_cache()
    legacy_x_hdrs = {**v140_env["headers_a"], "X-Idempotency-Key": "legacy-ignored-v151"}
    r_lx1 = client.post("/graphql", headers=legacy_x_hdrs, json={"query": q})
    r_lx2 = client.post("/graphql", headers=legacy_x_hdrs, json={"query": q})
    assert r_lx1.headers.get("X-GAP-Response-Cache") == "miss"
    assert r_lx2.headers.get("X-GAP-Response-Cache") == "hit"

    # MEDIUM-1: tokensEstimate / features:["tokensEstimate"] / requires:["tokensEstimate"]
    # NEVER collide with warmed unflagged (tokens=0) cache entry
    for tok_ext in (
        {"tokensEstimate": True},
        {"features": ["tokensEstimate"]},
        {"requires": ["tokensEstimate"]},
    ):
        reset_response_cache()
        r_u1 = client.post("/graphql", headers=v140_env["headers_a"], json={"query": q})
        r_u2 = client.post("/graphql", headers=v140_env["headers_a"], json={"query": q})
        assert r_u1.headers.get("X-GAP-Response-Cache") == "miss"
        assert r_u2.headers.get("X-GAP-Fast-Path") == "pre-parse"
        assert "extensions" not in r_u2.json()

        r_tok = client.post(
            "/graphql",
            headers=v140_env["headers_a"],
            json={"query": q, "extensions": {"gap": tok_ext}},
        )
        assert r_tok.status_code == 200
        assert r_tok.headers.get("X-GAP-Response-Cache") == "miss", tok_ext
        assert r_tok.headers.get("X-GAP-Fast-Path") is None, tok_ext
        assert r_tok.json()["extensions"]["gap"]["inputTokens"] >= 1, tok_ext

    # MEDIUM-2: promoteNonNullVars bypasses pre-parse AND isolates post-parse cache keys
    reset_response_cache()
    calls_before = store.calls["list_jobs"]
    r_pa1 = client.post(
        "/graphql",
        headers=v140_env["headers_a"],
        json={"query": q, "extensions": {"gap": {"promoteNonNullVars": ["a"]}}},
    )
    assert r_pa1.status_code == 200
    assert r_pa1.headers.get("X-GAP-Response-Cache") == "miss"
    assert r_pa1.headers.get("X-GAP-Fast-Path") is None
    assert store.calls["list_jobs"] == calls_before + 1

    r_pa2 = client.post(
        "/graphql",
        headers=v140_env["headers_a"],
        json={"query": q, "extensions": {"gap": {"promoteNonNullVars": ["a"]}}},
    )
    assert r_pa2.status_code == 200
    assert r_pa2.headers.get("X-GAP-Response-Cache") == "hit"
    assert r_pa2.headers.get("X-GAP-Fast-Path") is None
    assert store.calls["list_jobs"] == calls_before + 1

    r_pb = client.post(
        "/graphql",
        headers=v140_env["headers_a"],
        json={"query": q, "extensions": {"gap": {"promoteNonNullVars": ["b"]}}},
    )
    assert r_pb.status_code == 200
    assert r_pb.headers.get("X-GAP-Response-Cache") == "miss"
    assert r_pb.headers.get("X-GAP-Fast-Path") is None
    assert store.calls["list_jobs"] == calls_before + 2

    # MEDIUM-2: tainted / taintedDataflow / tainted_dataflow bypasses post-parse reads & writes
    # BOTH when pre-parse is enabled and when pre-parse is disabled
    for pre_parse_flag in (True, False):
        monkeypatch.setattr(settings, "GAP_PRE_PARSE_RESPONSE_CACHE", pre_parse_flag)
        reset_response_cache()
        rw1 = client.post("/graphql", headers=v140_env["headers_a"], json={"query": q})
        rw2 = client.post("/graphql", headers=v140_env["headers_a"], json={"query": q})
        assert rw1.headers.get("X-GAP-Response-Cache") == "miss"
        assert rw2.headers.get("X-GAP-Response-Cache") == "hit"

        for taint_ext in (
            {"tainted": True},
            {"taintedDataflow": True},
            {"tainted_dataflow": True},
        ):
            rt1 = client.post(
                "/graphql",
                headers=v140_env["headers_a"],
                json={"query": q, "extensions": {"gap": taint_ext}},
            )
            rt2 = client.post(
                "/graphql",
                headers=v140_env["headers_a"],
                json={"query": q, "extensions": {"gap": taint_ext}},
            )
            assert rt1.status_code == 200 and rt2.status_code == 200
            assert rt1.headers.get("X-GAP-Response-Cache") != "hit", (pre_parse_flag, taint_ext)
            assert rt2.headers.get("X-GAP-Response-Cache") != "hit", (pre_parse_flag, taint_ext)
            assert rt1.headers.get("X-GAP-Fast-Path") is None, (pre_parse_flag, taint_ext)
            assert rt2.headers.get("X-GAP-Fast-Path") is None, (pre_parse_flag, taint_ext)

