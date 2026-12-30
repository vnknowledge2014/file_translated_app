"""GAP v1.3.0 (Milestone M16) native integration & conformance tests."""

from __future__ import annotations

import asyncio
import copy
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import app.database as db_mod
import app.storage as storage_mod
from app.agent.gap_crypto import (
    export_ed25519_privkey_pem,
    export_ed25519_pubkey_pem,
    generate_ed25519_keypair,
)
from app.agent.gap_protocol import (
    ATTR_TRANSPORT_ORIGIN,
    GAP_PROTOCOL_VERSION,
    GapResponseCache,
    ResponseCacheConfig,
    TransportOrigin,
    detect_spoofed_transport_headers,
    detect_spoofed_transport_json_keys,
    scale_cluster_quota,
    stamp_transport_origin,
)
from app.auth import create_access_token, hash_api_key
from app.config import Settings, settings
from app.database import JobRecord
from app.models import SegmentReview
from app.routes.gap_graphql import (
    get_response_cache,
    invalidate_response_cache_for_tenant,
    reset_response_cache,
)
from app.security import upload_limiter
from app.worker import JobItem, WorkerPool
from tests.conftest import TEST_USER_A, TEST_USER_B

TEST_ADMIN_USER = {
    "id": "user:admin_001",
    "username": "rootadmin",
    "wallet_address": "ADMiN111111111111111111111111111111111111111",
    "role": "superadmin",
    "is_active": True,
}
RAW_READ_API_KEY_A = "itk_read_v130_unit_test_secret_key_001"


class _V130SurrealDouble:
    """Minimal in-memory Surreal double supporting JWT/API-key auth and GAP v1.3.0 ops."""

    def __init__(self) -> None:
        self.users: dict[str, dict[str, Any]] = {}
        self.api_keys: dict[str, dict[str, Any]] = {}
        self.jobs: dict[str, JobRecord] = {}
        self.segments: dict[tuple[str, int], SegmentReview] = {}
        self.a2a_tasks: dict[str, dict[str, Any]] = {}
        self.receipts: list[dict[str, Any]] = []
        self.calls: dict[str, int] = {"list_jobs": 0, "update_segment": 0}
        self.on_list_jobs: Any = None

    async def query(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        p = params or {}
        if "FROM revoked_token" in sql:
            return []
        if "FROM user WHERE id = type::record($uid)" in sql:
            uid = str(p.get("uid") or "")
            u = self.users.get(uid)
            return [copy.deepcopy(u)] if u else []
        if "FROM type::record($uid)" in sql:
            uid = str(p.get("uid") or "")
            u = self.users.get(uid)
            return [copy.deepcopy(u)] if u else []
        if "FROM user WHERE username = $username" in sql:
            uname = str(p.get("username") or "")
            for u in self.users.values():
                if u.get("username") == uname:
                    return [copy.deepcopy(u)]
            return []
        if "FROM api_key WHERE key_hash = $hash" in sql:
            kh = str(p.get("hash") or "")
            for k in self.api_keys.values():
                if k.get("key_hash") == kh and k.get("is_active", True):
                    return [copy.deepcopy(k)]
            return []
        if "FROM api_key WHERE owner_id = $owner_id" in sql:
            oid = str(p.get("owner_id") or "")
            return [
                copy.deepcopy(k)
                for k in self.api_keys.values()
                if k.get("owner_id") == oid
            ]
        if "UPDATE type::record($uid) SET" in sql:
            uid = str(p.get("uid") or "")
            u = self.users.get(uid)
            if u is not None:
                for k, v in p.items():
                    if k != "uid":
                        u[k] = v
            return [copy.deepcopy(u)] if u else []
        if "SELECT count() FROM jobs" in sql:
            owner_id = p.get("owner_id")
            status = p.get("status")
            rows = [
                j
                for j in self.jobs.values()
                if (not owner_id or j.owner_id == owner_id)
                and (not status or j.status == status)
            ]
            return [{"count": len(rows)}]
        if "FROM jobs" in sql:
            owner_id = p.get("owner_id")
            status = p.get("status")
            rows = [
                j.model_dump()
                for j in self.jobs.values()
                if (not owner_id or j.owner_id == owner_id)
                and (not status or j.status == status)
            ]
            return rows
        return []

    async def connect(self) -> None:
        return None

    async def signin(self, creds: dict[str, Any]) -> None:
        return None

    async def use(self, ns: str, db_name: str) -> None:
        return None

    async def close(self) -> None:
        return None

    async def create(self, target: str, data: dict[str, Any]) -> list[dict[str, Any]]:
        return [copy.deepcopy(data)]

    async def merge(self, target: str, data: dict[str, Any]) -> None:
        return None

    async def select(self, record_id: str) -> Any:
        if record_id in self.jobs:
            return self.jobs[record_id].model_dump()
        return None


def _build_seed_double() -> _V130SurrealDouble:
    now = datetime.now(timezone.utc)
    double = _V130SurrealDouble()
    double.users[TEST_USER_A["id"]] = {
        **TEST_USER_A,
        "plan": "pro",
        "pages_used_month": 5,
        "pages_limit": 5000,
    }
    double.users[TEST_USER_B["id"]] = {
        **TEST_USER_B,
        "plan": "free",
        "pages_used_month": 1,
        "pages_limit": 100,
    }
    double.users[TEST_ADMIN_USER["id"]] = {
        **TEST_ADMIN_USER,
        "plan": "enterprise",
        "pages_used_month": 0,
        "pages_limit": 100000,
    }
    double.api_keys["api_key:a_read"] = {
        "id": "api_key:a_read",
        "name": "v130-read-key",
        "key_prefix": RAW_READ_API_KEY_A[:20],
        "owner_id": TEST_USER_A["id"],
        "key_hash": hash_api_key(RAW_READ_API_KEY_A),
        "scope": "read",
        "requests_count": 0,
        "requests_limit": None,
        "pages_used": 0,
        "pages_limit": None,
        "is_active": True,
        "created_at": now.isoformat(),
    }

    double.jobs["jobs:jobA1"] = JobRecord(
        id="jobs:jobA1",
        owner_id=TEST_USER_A["id"],
        filename="alice_spec_v130.docx",
        file_type="docx",
        file_path="uploads/jobA1/alice_spec_v130.docx",
        status="completed",
        progress=1.0,
        source_lang="ja",
        target_lang="vi",
        domain="it",
        model="gemini",
        segments_count=2,
        pages_count=2,
        created_at=now - timedelta(minutes=5),
        updated_at=now - timedelta(minutes=1),
    )
    double.jobs["jobs:jobA2"] = JobRecord(
        id="jobs:jobA2",
        owner_id=TEST_USER_A["id"],
        filename="alice_large_payload.docx",
        file_type="docx",
        file_path="uploads/jobA2/alice_large_payload.docx",
        status="completed",
        progress=1.0,
        source_lang="ja",
        target_lang="vi",
        domain="finance",
        model="gemini",
        segments_count=1,
        pages_count=1,
        output_path="outputs/jobA2/alice_large_payload.docx",
        created_at=now - timedelta(minutes=4),
        updated_at=now - timedelta(minutes=1),
    )
    double.jobs["jobs:jobB1"] = JobRecord(
        id="jobs:jobB1",
        owner_id=TEST_USER_B["id"],
        filename="bob_secret_contract.docx",
        file_type="docx",
        file_path="uploads/jobB1/bob_secret_contract.docx",
        status="completed",
        progress=1.0,
        source_lang="en",
        target_lang="vi",
        domain="legal",
        model="gemini",
        segments_count=1,
        pages_count=1,
        created_at=now - timedelta(minutes=3),
        updated_at=now - timedelta(minutes=1),
    )

    double.segments[("jobs:jobA1", 0)] = SegmentReview(
        id="segment_reviews:a1_0",
        job_id="jobs:jobA1",
        index=0,
        source="認証システム",
        target="Hệ thống xác thực",
        edited=None,
        confidence=0.96,
        status="pending",
        location="p1",
        created_at=now,
    )
    return double


@pytest.fixture
def v130_env(monkeypatch: pytest.MonkeyPatch, tmp_path):
    """Configure FastAPI app with isolated in-memory store and clean response cache."""
    temp_dir = tmp_path / "temp"
    temp_dir.mkdir(exist_ok=True)
    monkeypatch.setattr(settings, "TEMP_DIR", str(temp_dir))
    store = _build_seed_double()
    priv_srv, _ = generate_ed25519_keypair(backend="pure_python")
    _, pub_apr = generate_ed25519_keypair(backend="pure_python")

    monkeypatch.setattr(settings, "GAP_ENABLED", True)
    monkeypatch.setattr(settings, "GAP_CONNECTOR_ID", "infitrans-web")
    monkeypatch.setattr(
        settings,
        "GAP_CONNECTOR_AUTH_SECRET",
        "gap-v130-connector-shared-secret-token-value-1234",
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
    monkeypatch.setattr(settings, "GAP_MAX_IN_FLIGHT", 16)
    monkeypatch.setattr(settings, "GAP_CLUSTER_REPLICAS", 1)
    monkeypatch.setattr(settings, "GAP_LOCAL_IPC_ENABLED", False)
    monkeypatch.setattr(settings, "GAP_LOCAL_IPC_SOCKET", "")
    monkeypatch.setattr(settings, "GAP_RESPONSE_CACHE_ENABLED", False)
    monkeypatch.setattr(settings, "GAP_RESPONSE_CACHE_MAX_ENTRIES", 10000)
    monkeypatch.setattr(settings, "GAP_RESPONSE_CACHE_TTL_SECS", 60)
    monkeypatch.setattr(settings, "GAP_RESPONSE_CACHE_MAX_ENTRY_BYTES", 262144)

    upload_limiter._hits.clear()
    reset_response_cache()

    async def fake_list_jobs(
        limit: int = 20,
        owner_id: str | None = None,
        status: str | None = None,
        offset: int = 0,
        ids: list[str] | None = None,
    ) -> list[JobRecord]:
        store.calls["list_jobs"] += 1
        if callable(store.on_list_jobs):
            store.on_list_jobs()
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

    async def fake_create_job(**kwargs: Any) -> JobRecord:
        jid = f"jobs:created_{len(store.jobs) + 1}"
        now_dt = datetime.now(timezone.utc)
        rec = JobRecord(
            id=jid,
            owner_id=str(kwargs.get("owner_id") or TEST_USER_A["id"]),
            filename=str(kwargs.get("filename") or "uploaded.txt"),
            file_type=str(kwargs.get("file_type") or "txt"),
            file_path=str(kwargs.get("file_path") or f"uploads/{jid}.txt"),
            domain=str(kwargs.get("domain") or "general"),
            source_lang=str(kwargs.get("source_lang") or "ja"),
            target_lang=str(kwargs.get("target_lang") or "vi"),
            status="queued",
            progress=0.0,
            created_at=now_dt,
            updated_at=now_dt,
        )
        store.jobs[jid] = rec
        return copy.deepcopy(rec)

    async def fake_get_job_attempts(job_id: str) -> list[Any]:
        return []

    async def fake_get_segments(
        job_id: str, filter_status: str | None = None
    ) -> list[SegmentReview]:
        full_id = job_id if str(job_id).startswith("jobs:") else f"jobs:{job_id}"
        rows = [
            copy.deepcopy(s)
            for (jid, _), s in sorted(store.segments.items())
            if jid == full_id and (not filter_status or s.status == filter_status)
        ]
        return rows

    async def fake_approve_high_segments(
        job_id: str, threshold: float = 0.85
    ) -> int:
        full_id = job_id if str(job_id).startswith("jobs:") else f"jobs:{job_id}"
        cnt = 0
        for (jid, _), seg in store.segments.items():
            if jid == full_id and seg.status == "pending" and (seg.confidence or 0.0) >= threshold:
                seg.status = "approved"
                cnt += 1
        return cnt

    async def fake_update_segment(
        job_id: str, index: int, edited: str, *, status: str = "edited"
    ) -> SegmentReview | None:
        store.calls["update_segment"] += 1
        full_id = job_id if str(job_id).startswith("jobs:") else f"jobs:{job_id}"
        seg = store.segments.get((full_id, int(index)))
        if not seg:
            return None
        seg.edited = edited
        seg.status = status
        return copy.deepcopy(seg)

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
    mock_storage.upload_file = MagicMock(return_value="s3://uploads/mock.txt")
    mock_storage.parse_s3_uri = MagicMock(return_value=("uploads", "mock.docx"))
    mock_storage.object_exists = MagicMock(return_value=True)
    mock_storage.delete_object = MagicMock()
    mock_storage.delete_job_outputs = MagicMock()

    pool = MagicMock()
    pool.max_workers = 2
    pool.active_count = 0
    pool.queue_size = 0
    pool.is_active = MagicMock(return_value=False)
    pool.start = MagicMock()
    pool.stop = MagicMock()
    pool.submit = AsyncMock()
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
    token_admin = create_access_token(
        data={"sub": "rootadmin", "uid": TEST_ADMIN_USER["id"]},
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
        patch.object(upload_routes_mod, "create_job", side_effect=fake_create_job),
        patch.object(db_mod, "get_job_attempts", side_effect=fake_get_job_attempts),
        patch.object(db_mod, "get_segments", side_effect=fake_get_segments),
        patch.object(
            db_mod, "approve_high_segments", side_effect=fake_approve_high_segments
        ),
        patch.object(db_mod, "update_segment", side_effect=fake_update_segment),
        patch.object(db_mod, "save_a2a_task", side_effect=fake_save_a2a_task),
        patch.object(db_mod, "get_a2a_task", side_effect=fake_get_a2a_task),
        patch.object(db_mod, "list_a2a_tasks", side_effect=fake_list_a2a_tasks),
    ):
        client = TestClient(app)
        yield {
            "client": client,
            "store": store,
            "token_a": token_a,
            "token_b": token_b,
            "token_admin": token_admin,
            "headers_a": {"Authorization": f"Bearer {token_a}"},
            "headers_b": {"Authorization": f"Bearer {token_b}"},
            "headers_admin": {"Authorization": f"Bearer {token_admin}"},
            "api_key_headers_a": {"X-API-Key": RAW_READ_API_KEY_A},
            "ngc_headers_a": {
                "Authorization": f"Bearer {token_a}",
                "Content-Type": "application/json",
            },
        }

    reset_response_cache()


def test_gap_v130_metadata_and_capabilities(v130_env, monkeypatch: pytest.MonkeyPatch):
    client: TestClient = v130_env["client"]
    assert GAP_PROTOCOL_VERSION in ("1.3.0", "1.4.0", "1.4.1", "1.5.0", "1.5.1", "2.0.0", "2.0.1", "2.1.0", "2.1.1", "2.2.0")

    # GET /api/gap/status reflects GAP version, transportOrigin, clusterReplicas, cache stats
    r_status = client.get("/api/gap/status", headers=v130_env["headers_a"])
    assert r_status.status_code == 200
    status_body = r_status.json()
    assert status_body["gapVersion"] == GAP_PROTOCOL_VERSION
    assert status_body["transportOrigin"] == TransportOrigin.HTTP_SERVER.value
    assert status_body["transportModes"] == ["http_server"]
    assert status_body["clusterReplicas"] == 1
    assert status_body["effectivePerReplicaInFlight"] == 16
    assert status_body["responseCache"]["enabled"] is False
    assert "entries" in status_body["responseCache"]

    # Local IPC advertisement appears only when enabled & configured
    monkeypatch.setattr(settings, "GAP_LOCAL_IPC_ENABLED", True)
    monkeypatch.setattr(settings, "GAP_LOCAL_IPC_SOCKET", "unix:///tmp/infitrans-gap.sock")
    r_status_ipc = client.get("/api/gap/status", headers=v130_env["headers_a"])
    assert r_status_ipc.status_code == 200
    assert r_status_ipc.json()["transportModes"] == [
        "http_server",
        "local_unix_socket",
    ]

    # POST /gap/ngc/v1/Describe carries GAP v1.3.0+ capabilities & limits
    r_desc = client.post(
        "/gap/ngc/v1/Describe",
        headers=v130_env["ngc_headers_a"],
        json={},
    )
    assert r_desc.status_code == 200
    desc = r_desc.json()["description"]
    assert desc["gapVersion"] == GAP_PROTOCOL_VERSION
    assert desc["transportOrigin"] == "http_server"
    assert desc["capabilities"]["transportOrigin"] is True
    assert desc["capabilities"]["responseCache"] is True
    assert desc["capabilities"]["endpointUriV13"] is True
    assert desc["capabilities"]["clusterQuota"] is True
    assert desc["limits"]["clusterReplicas"] == 1
    assert desc["limits"]["effectivePerReplicaInFlight"] == 16

    # GET /api/gap/ag-ui/capabilities carries GraphQL Native protocolAxis
    r_agui_caps = client.get("/api/gap/ag-ui/capabilities", headers=v130_env["headers_a"])
    assert r_agui_caps.status_code == 200
    assert f"GraphQL Native {GAP_PROTOCOL_VERSION}" in r_agui_caps.json()["protocolAxes"]


def test_ops056_spoofed_transport_provenance_rejected(v130_env):
    client: TestClient = v130_env["client"]

    # Direct provenance primitive sanity
    detected = detect_spoofed_transport_headers(
        {"X-GAP-Transport-Origin": "local_ipc", "X-Request-Id": "req-1"}
    )
    assert "x-gap-transport-origin" in detected
    assert "x-request-id" not in detected
    stamped = stamp_transport_origin({}, TransportOrigin.HTTP_SERVER)
    assert stamped[ATTR_TRANSPORT_ORIGIN] == "http_server"
    assert detect_spoofed_transport_json_keys(
        {"principal": {"attributes": {"transport_origin": "local_unix_socket"}}}
    )

    # Spoofed HTTP headers rejected cleanly (403 OPS-056) across ALL GAP endpoints
    spoof_hdr = {"X-GAP-Transport-Origin": "local_unix_socket"}
    hdr_cases = [
        ("POST", "/graphql", v130_env["headers_a"], {"query": "{ domains { code name } }"}),
        (
            "POST",
            "/graphql/stream",
            v130_env["headers_a"],
            {"query": 'subscription { jobEvents(jobId: "jobs:jobA1") { job_id status } }'},
        ),
        (
            "POST",
            "/ag-ui",
            v130_env["headers_a"],
            {"threadId": "t1", "runId": "r1", "messages": [{"role": "user", "content": "listJobs"}]},
        ),
        (
            "POST",
            "/api/gap/ag-ui",
            v130_env["headers_a"],
            {"threadId": "t2", "runId": "r2", "messages": [{"role": "user", "content": "listJobs"}]},
        ),
        ("GET", "/tasks", v130_env["headers_a"], None),
        ("GET", "/tasks/task-none", v130_env["headers_a"], None),
        ("POST", "/tasks/task-none:cancel", v130_env["headers_a"], None),
        ("GET", "/tasks/task-none:subscribe", v130_env["headers_a"], None),
        (
            "POST",
            "/a2a",
            v130_env["headers_a"],
            {
                "jsonrpc": "2.0",
                "id": "hdr-1",
                "method": "ListTasks",
                "params": {},
            },
        ),
        (
            "POST",
            "/message:send",
            v130_env["headers_a"],
            {"message": {"messageId": "m-hdr", "role": "ROLE_USER", "parts": [{"text": "hello"}]}},
        ),
        (
            "POST",
            "/message:stream",
            v130_env["headers_a"],
            {"message": {"messageId": "m-hdr2", "role": "ROLE_USER", "parts": [{"text": "hello"}]}},
        ),
        ("POST", "/gap/ngc/v1/Query", v130_env["ngc_headers_a"], {"operation": "listJobs"}),
        ("POST", "/gap/ngc/v1/Health", v130_env["ngc_headers_a"], {}),
        ("POST", "/gap/ngc/v1/Describe", v130_env["ngc_headers_a"], {}),
    ]
    for method, path, headers, payload in hdr_cases:
        merged_hdrs = {**headers, **spoof_hdr}
        if method == "GET":
            resp_h = client.get(path, headers=merged_hdrs)
        elif payload is None:
            resp_h = client.post(path, headers=merged_hdrs)
        else:
            resp_h = client.post(path, headers=merged_hdrs, json=payload)
        assert resp_h.status_code == 403, f"expected 403 header reject on {method} {path}, got {resp_h.status_code}: {resp_h.text}"
        assert "OPS-056" in resp_h.text or "GAP_FORBIDDEN" in resp_h.text

    # Spoofed transport provenance keys in JSON payloads rejected across ALL entrypoints (OPS-056)
    spoof_cases = [
        (
            "/graphql",
            v130_env["headers_a"],
            {
                "query": "{ domains { code } }",
                "variables": {"gap_transport_origin": "local_unix_socket"},
            },
        ),
        (
            "/graphql/stream",
            v130_env["headers_a"],
            {
                "query": 'subscription { jobEvents(jobId: "jobs:jobA1") { job_id status } }',
                "gap_transport_origin": "local_unix_socket",
            },
        ),
        (
            "/ag-ui",
            v130_env["headers_a"],
            {
                "threadId": "t-agui",
                "runId": "r-agui",
                "messages": [{"role": "user", "content": "listJobs"}],
                "forwardedProps": {"gap_transport_origin": "local_unix_socket"},
            },
        ),
        (
            "/api/gap/ag-ui",
            v130_env["headers_a"],
            {
                "threadId": "t-agui2",
                "runId": "r-agui2",
                "messages": [{"role": "user", "content": "listJobs"}],
                "transport_origin": "local_unix_socket",
            },
        ),
        (
            "/gap/ngc/v1/Query",
            v130_env["ngc_headers_a"],
            {
                "operation": "listJobs",
                "gap_transport_origin": "local_unix_socket",
            },
        ),
        (
            "/a2a",
            v130_env["headers_a"],
            {
                "jsonrpc": "2.0",
                "id": "rpc-1",
                "method": "SendMessage",
                "params": {
                    "gap_transport_origin": "local_unix_socket",
                    "message": {
                        "messageId": "m-1",
                        "role": "ROLE_USER",
                        "parts": [{"text": "hello"}],
                    },
                },
            },
        ),
        (
            "/message:send",
            v130_env["headers_a"],
            {
                "message": {
                    "messageId": "m-2",
                    "role": "ROLE_USER",
                    "parts": [{"text": "hello"}],
                },
                "transport_origin": "local_unix_socket",
            },
        ),
        (
            "/message:stream",
            v130_env["headers_a"],
            {
                "message": {
                    "messageId": "m-3",
                    "role": "ROLE_USER",
                    "parts": [{"text": "hello"}],
                },
                "gap_transport_origin": "local_unix_socket",
            },
        ),
    ]
    for path, headers, payload in spoof_cases:
        resp = client.post(path, headers=headers, json=payload)
        assert resp.status_code == 403, f"expected 403 on {path}, got {resp.status_code}: {resp.text}"
        assert "OPS-056" in resp.text or "GAP_FORBIDDEN" in resp.text or "provenance" in resp.text


def test_gap_response_cache_hit_miss_isolation_and_invalidation(
    v130_env, monkeypatch: pytest.MonkeyPatch
):
    client: TestClient = v130_env["client"]
    store: _V130SurrealDouble = v130_env["store"]

    read_jobs_query = "{ jobs { id filename status } }"

    # Disabled by default -> never returns hit
    r_disabled_1 = client.post(
        "/graphql", headers=v130_env["headers_a"], json={"query": read_jobs_query}
    )
    r_disabled_2 = client.post(
        "/graphql", headers=v130_env["headers_a"], json={"query": read_jobs_query}
    )
    assert r_disabled_1.status_code == 200
    assert r_disabled_2.status_code == 200
    assert r_disabled_1.headers.get("X-GAP-Response-Cache") != "hit"
    assert r_disabled_2.headers.get("X-GAP-Response-Cache") != "hit"
    assert store.calls["list_jobs"] == 2

    # Enable response cache cleanly
    store.calls["list_jobs"] = 0
    monkeypatch.setattr(settings, "GAP_RESPONSE_CACHE_ENABLED", True)
    reset_response_cache()

    # 1. Miss -> Hit for Alice
    r_a1 = client.post(
        "/graphql", headers=v130_env["headers_a"], json={"query": read_jobs_query}
    )
    assert r_a1.status_code == 200
    assert r_a1.headers.get("X-GAP-Response-Cache") == "miss"
    assert store.calls["list_jobs"] == 1
    alice_ids = {j["id"] for j in r_a1.json()["data"]["jobs"]}
    assert alice_ids == {"jobs:jobA1", "jobs:jobA2"}

    r_a2 = client.post(
        "/graphql", headers=v130_env["headers_a"], json={"query": read_jobs_query}
    )
    assert r_a2.status_code == 200
    assert r_a2.headers.get("X-GAP-Response-Cache") == "hit"
    assert r_a2.json() == r_a1.json()
    assert store.calls["list_jobs"] == 1

    # 2. Cross-tenant isolation: Bob executing identical query gets miss + only Bob's jobs
    r_b1 = client.post(
        "/graphql", headers=v130_env["headers_b"], json={"query": read_jobs_query}
    )
    assert r_b1.status_code == 200
    assert r_b1.headers.get("X-GAP-Response-Cache") == "miss"
    assert store.calls["list_jobs"] == 2
    bob_ids = {j["id"] for j in r_b1.json()["data"]["jobs"]}
    assert bob_ids == {"jobs:jobB1"}

    # 3. Query.gap.decide & streaming (/graphql/stream) are excluded from response caching
    decide_query = (
        '{ gap { decide(input: { state: "contract review", '
        'questions: [{ key: "q1", kind: "CHOICE", instructions: "Choose domain", '
        'criteria: [{ key: "legal", description: "Legal docs" }, '
        '{ key: "it", description: "IT docs" }] }] }) { answers { key choice } } } }'
    )
    r_dec_1 = client.post(
        "/graphql", headers=v130_env["headers_a"], json={"query": decide_query}
    )
    r_dec_2 = client.post(
        "/graphql", headers=v130_env["headers_a"], json={"query": decide_query}
    )
    assert r_dec_1.status_code == 200
    assert r_dec_2.status_code == 200
    assert r_dec_1.headers.get("X-GAP-Response-Cache") != "hit"
    assert r_dec_2.headers.get("X-GAP-Response-Cache") != "hit"

    r_stream_1 = client.post(
        "/graphql/stream",
        headers=v130_env["headers_a"],
        json={
            "query": 'subscription { jobEvents(jobId: "jobs:jobA1") { job_id status } }',
            "extensions": {"gap": {"maxEvents": 1, "deadlineMs": 100}},
        },
    )
    assert r_stream_1.status_code == 200
    assert r_stream_1.headers.get("X-GAP-Response-Cache") != "hit"

    # 4. GraphQL error responses are excluded from caching
    r_err_1 = client.post(
        "/graphql", headers=v130_env["headers_a"], json={"query": "{ unknownField }"}
    )
    r_err_2 = client.post(
        "/graphql", headers=v130_env["headers_a"], json={"query": "{ unknownField }"}
    )
    assert r_err_1.headers.get("X-GAP-Response-Cache") != "hit"
    assert r_err_2.headers.get("X-GAP-Response-Cache") != "hit"

    # 5. Immediate branch invalidation on mutation (updateSegment invalidates tenant:alice)
    r_mut = client.post(
        "/graphql",
        headers=v130_env["headers_a"],
        json={
            "query": (
                'mutation { updateSegment(jobId: "jobs:jobA1", index: 0, '
                'translated: "Bản dịch cập nhật") { index edited status } }'
            )
        },
    )
    assert r_mut.status_code == 200
    assert store.calls["update_segment"] == 1
    assert r_mut.json()["data"]["updateSegment"]["edited"] == "Bản dịch cập nhật"

    r_a3 = client.post(
        "/graphql", headers=v130_env["headers_a"], json={"query": read_jobs_query}
    )
    assert r_a3.status_code == 200
    assert r_a3.headers.get("X-GAP-Response-Cache") == "miss"
    assert store.calls["list_jobs"] == 3

    # Bob's cached entry was NOT invalidated by Alice's tenant mutation
    r_b2 = client.post(
        "/graphql", headers=v130_env["headers_b"], json={"query": read_jobs_query}
    )
    assert r_b2.status_code == 200
    assert r_b2.headers.get("X-GAP-Response-Cache") == "hit"
    assert store.calls["list_jobs"] == 3

    # 6. Public read caching (domains)
    r_dom_1 = client.post(
        "/graphql",
        headers=v130_env["headers_a"],
        json={"query": "{ domains { code name } }"},
    )
    r_dom_2 = client.post(
        "/graphql",
        headers=v130_env["headers_b"],
        json={"query": "{ domains { code name } }"},
    )
    assert r_dom_1.status_code == 200
    assert r_dom_2.status_code == 200
    assert r_dom_1.headers.get("X-GAP-Response-Cache") == "miss"
    assert r_dom_2.headers.get("X-GAP-Response-Cache") == "miss"
    r_dom_a2 = client.post(
        "/graphql",
        headers=v130_env["headers_a"],
        json={"query": "{ domains { code name } }"},
    )
    assert r_dom_a2.headers.get("X-GAP-Response-Cache") == "hit"

    # 7. Tainted (GAP_SPOTLIGHT_UNTRUSTED=True) queries must NOT be cached
    monkeypatch.setattr(settings, "GAP_SPOTLIGHT_UNTRUSTED", True)
    reset_response_cache()
    r_taint_1 = client.post(
        "/graphql", headers=v130_env["headers_a"], json={"query": read_jobs_query}
    )
    r_taint_2 = client.post(
        "/graphql", headers=v130_env["headers_a"], json={"query": read_jobs_query}
    )
    assert r_taint_1.headers.get("X-GAP-Response-Cache") != "hit"
    assert r_taint_2.headers.get("X-GAP-Response-Cache") != "hit"
    monkeypatch.setattr(settings, "GAP_SPOTLIGHT_UNTRUSTED", False)

    # 8. Oversized entries exceeding GAP_RESPONSE_CACHE_MAX_ENTRY_BYTES skipped cleanly
    monkeypatch.setattr(settings, "GAP_RESPONSE_CACHE_MAX_ENTRY_BYTES", 1024)
    reset_response_cache()
    # Inflate jobA1 filename so serialized JSON payload > 1024 bytes
    store.jobs["jobs:jobA1"].filename = "x" * 1400
    r_big_1 = client.post(
        "/graphql", headers=v130_env["headers_a"], json={"query": read_jobs_query}
    )
    r_big_2 = client.post(
        "/graphql", headers=v130_env["headers_a"], json={"query": read_jobs_query}
    )
    assert r_big_1.status_code == 200
    assert r_big_2.status_code == 200
    assert r_big_1.headers.get("X-GAP-Response-Cache") != "hit"
    assert r_big_2.headers.get("X-GAP-Response-Cache") != "hit"
    assert get_response_cache().stats()["entries"] == 0


def test_cluster_quota_scaling(v130_env, monkeypatch: pytest.MonkeyPatch):
    client: TestClient = v130_env["client"]
    monkeypatch.setattr(settings, "GAP_MAX_IN_FLIGHT", 32)
    monkeypatch.setattr(settings, "GAP_CLUSTER_REPLICAS", 4)

    expected_per_replica = scale_cluster_quota(32, 4)
    assert expected_per_replica == 8

    r_desc = client.post(
        "/gap/ngc/v1/Describe",
        headers=v130_env["ngc_headers_a"],
        json={},
    )
    assert r_desc.status_code == 200
    limits = r_desc.json()["description"]["limits"]
    assert limits["maxInFlight"] == 32
    assert limits["clusterReplicas"] == 4
    assert limits["effectivePerReplicaInFlight"] == expected_per_replica

    r_status = client.get("/api/gap/status", headers=v130_env["headers_a"])
    assert r_status.status_code == 200
    assert r_status.json()["clusterReplicas"] == 4
    assert r_status.json()["effectivePerReplicaInFlight"] == expected_per_replica


def test_config_validate_v130_uris_and_cache_bounds_no_leak():
    def _prod_cfg(**overrides: Any) -> Settings:
        cfg = Settings()
        cfg.APP_ENV = "production"
        cfg.SECRET_KEY = "p" * 48
        cfg.SURREALDB_PASS = "non-default-db-secret"
        cfg.MINIO_SECRET_KEY = "non-default-minio-secret"
        cfg.CORS_ORIGINS = ["https://app.infitrans.local"]
        cfg.GAP_CONNECTOR_AUTH_SECRET = "gap-prod-connector-auth-secret-1234567890"
        for k, v in overrides.items():
            setattr(cfg, k, v)
        return cfg

    # Valid GAP v1.3.0 gateway URIs (canonical schemes + internal http dev URL)
    for valid_uri in (
        "",
        "unix:///var/run/gap/gateway.sock",
        "lan+pqc://192.168.1.50:8443",
        "https://gap.example.com:8443/v1",
        "h3://gap.example.com:443",
        "grpc://gap.example.com:9090",
        "http://gateway-internal:8080",
    ):
        cfg = _prod_cfg(GAP_GATEWAY_URL=valid_uri, GAP_LOCAL_IPC_ENABLED=False)
        problems = cfg.validate()
        assert not any("GAP_GATEWAY_URL" in p for p in problems), (
            f"unexpected error for {valid_uri!r}: {problems}"
        )

    # Invalid GAP_GATEWAY_URL entries must fail without echoing secrets/raw URI (INV-15)
    invalid_cases = [
        ("ftp://bad-ftp-host.example/secret-token-xyz", "bad-ftp-host", "secret-token-xyz"),
        ("https://alice:topsecretpw@gateway.local/api", "topsecretpw", "gateway.local"),
        ("unix:///var/run/../escape_sock/gw.sock", "escape_sock", "gw.sock"),
        ("https://gateway.local;rm_rf/api", "rm_rf", "gateway.local"),
    ]
    for bad_uri, secret_a, secret_b in invalid_cases:
        cfg = _prod_cfg(GAP_GATEWAY_URL=bad_uri)
        problems = cfg.validate()
        gw_errors = [p for p in problems if "GAP_GATEWAY_URL" in p]
        assert len(gw_errors) == 1, f"expected 1 error for {bad_uri!r}, got {problems}"
        assert secret_a not in gw_errors[0]
        assert secret_b not in gw_errors[0]

    # Local IPC validation (`unix://` only, no path leakage)
    cfg_missing_ipc = _prod_cfg(GAP_LOCAL_IPC_ENABLED=True, GAP_LOCAL_IPC_SOCKET="")
    assert any("GAP_LOCAL_IPC_SOCKET" in p for p in cfg_missing_ipc.validate())

    cfg_bad_ipc = _prod_cfg(
        GAP_LOCAL_IPC_ENABLED=True,
        GAP_LOCAL_IPC_SOCKET="https://secret-ipc-host.internal/sock",
    )
    ipc_errs = [p for p in cfg_bad_ipc.validate() if "GAP_LOCAL_IPC_SOCKET" in p]
    assert len(ipc_errs) == 1
    assert "secret-ipc-host" not in ipc_errs[0]

    cfg_good_ipc = _prod_cfg(
        GAP_LOCAL_IPC_ENABLED=True,
        GAP_LOCAL_IPC_SOCKET="unix:///tmp/infitrans-gap.sock",
    )
    assert not any("GAP_LOCAL_IPC_SOCKET" in p for p in cfg_good_ipc.validate())

    # Cache and cluster replica bounds
    cfg_bad_bounds = _prod_cfg(
        GAP_RESPONSE_CACHE_TTL_SECS=0,
        GAP_RESPONSE_CACHE_MAX_ENTRY_BYTES=256,
        GAP_CLUSTER_REPLICAS=0,
    )
    bound_errs = cfg_bad_bounds.validate()
    assert any("GAP_RESPONSE_CACHE_TTL_SECS" in p for p in bound_errs)
    assert any("GAP_RESPONSE_CACHE_MAX_ENTRY_BYTES" in p for p in bound_errs)
    assert any("GAP_CLUSTER_REPLICAS" in p for p in bound_errs)


def test_zero_mcp_and_health_wh6_v130(v130_env):
    client: TestClient = v130_env["client"]
    assert client.get("/mcp").status_code == 404
    assert client.post("/mcp", json={"jsonrpc": "2.0", "method": "tools/list"}).status_code == 404

    r_health = client.get("/api/health")
    assert r_health.status_code == 200
    assert set(r_health.json().keys()) == {"status"}


def test_m1_deep_json_rejected_400_never_500(v130_env):
    client: TestClient = v130_env["client"]
    deep: Any = "leaf"
    for _ in range(1500):
        deep = {"n": deep}

    deep_cases = [
        ("/graphql", v130_env["headers_a"], {"query": "{ domains { code } }", "variables": deep}),
        (
            "/graphql/stream",
            v130_env["headers_a"],
            {"query": 'subscription { jobEvents(jobId: "jobs:jobA1") { job_id status } }', "variables": deep},
        ),
        (
            "/ag-ui",
            v130_env["headers_a"],
            {"threadId": "t-deep", "runId": "r-deep", "messages": [{"role": "user", "content": "listJobs"}], "state": deep},
        ),
        (
            "/a2a",
            v130_env["headers_a"],
            {
                "jsonrpc": "2.0",
                "id": "deep-1",
                "method": "ListTasks",
                "params": {"deep": deep},
            },
        ),
        (
            "/message:send",
            v130_env["headers_a"],
            {
                "message": {"messageId": "m-deep", "role": "ROLE_USER", "parts": [{"text": "hello"}], "metadata": deep},
            },
        ),
        (
            "/gap/ngc/v1/Query",
            v130_env["ngc_headers_a"],
            {"operation": "listJobs", "arguments": deep},
        ),
    ]
    for path, headers, payload in deep_cases:
        resp = client.post(path, headers=headers, json=payload)
        assert resp.status_code in (400, 422), (
            f"expected 400/422 for deep JSON on {path}, got {resp.status_code}: {resp.text}"
        )


def test_h1_cross_entrypoint_and_worker_cache_invalidation(
    v130_env, monkeypatch: pytest.MonkeyPatch
):
    client: TestClient = v130_env["client"]
    monkeypatch.setattr(settings, "GAP_RESPONSE_CACHE_ENABLED", True)
    reset_response_cache()

    read_jobs_query = "{ jobs { id filename status } }"

    def _warm_cache() -> None:
        r1 = client.post("/graphql", headers=v130_env["headers_a"], json={"query": read_jobs_query})
        r2 = client.post("/graphql", headers=v130_env["headers_a"], json={"query": read_jobs_query})
        assert r1.status_code == 200 and r2.status_code == 200
        assert r2.headers.get("X-GAP-Response-Cache") == "hit"

    def _assert_invalidated() -> None:
        r_after = client.post("/graphql", headers=v130_env["headers_a"], json={"query": read_jobs_query})
        assert r_after.status_code == 200
        assert r_after.headers.get("X-GAP-Response-Cache") == "miss"

    # 1. AG-UI approveHighSegments invalidates Alice's GraphQL response cache
    _warm_cache()
    r_agui = client.post(
        "/ag-ui",
        headers=v130_env["headers_a"],
        json={
            "threadId": "t-h1",
            "runId": "r-h1",
            "forwardedProps": {"intent": "approveHighSegments", "job_id": "jobs:jobA1", "threshold": 0.8},
        },
    )
    assert r_agui.status_code == 200
    _assert_invalidated()

    # 2. NGC Mutate invalidates Alice's GraphQL response cache
    _warm_cache()
    r_ngc = client.post(
        "/gap/ngc/v1/Mutate",
        headers=v130_env["ngc_headers_a"],
        json={
            "operation": "updateSegment",
            "arguments": {"job_id": "jobs:jobA1", "index": 0, "edited": "NGC Edit"},
        },
    )
    assert r_ngc.status_code == 200
    _assert_invalidated()

    # 3. A2A SendMessage invalidates Alice's GraphQL response cache
    _warm_cache()
    r_a2a = client.post(
        "/message:send",
        headers=v130_env["headers_a"],
        json={
            "message": {
                "messageId": "m-h1-a2a",
                "role": "ROLE_USER",
                "parts": [{"text": "check status"}],
            }
        },
    )
    assert r_a2a.status_code == 200
    _assert_invalidated()

    # 4. REST glossary binary upload (`glossary.py`) & segment service (`segments.py`) invalidate cache
    _warm_cache()
    with patch("app.routes.glossary.add_glossary_terms", new=AsyncMock(return_value=1)):
        r_glos = client.post(
            "/api/glossary/upload",
            headers=v130_env["headers_a"],
            files={"file": ("terms.csv", b"Source,Target\nauth,xac thuc\n", "text/csv")},
        )
        assert r_glos.status_code == 200
    _assert_invalidated()

    from app.routes import segments as segments_routes_mod

    _warm_cache()
    asyncio.run(
        segments_routes_mod.update_segment_core(
            "jobs:jobA1",
            0,
            "Domain service edit v130",
            {**TEST_USER_A},
        )
    )
    _assert_invalidated()

    # 5. REST upload (`upload.py`) invalidates cache
    _warm_cache()
    r_up = client.post(
        "/api/upload",
        headers=v130_env["headers_a"],
        files={"file": ("hello_v130.txt", b"Hello GAP v1.3.0 translation", "text/plain")},
    )
    assert r_up.status_code == 200
    _assert_invalidated()

    # 6. Worker job completion/failure (`worker.py` finally block) invalidates cache
    _warm_cache()
    worker_pool = WorkerPool()
    fake_item = JobItem(
        app=None,
        job_id="jobs:jobA1",
        file_path="uploads/jobA1/alice_spec_v130.docx",
        file_type="txt",
        filename="alice_spec_v130.docx",
        owner_id=TEST_USER_A["id"],
    )
    with (
        patch("app.storage.storage.download_file", side_effect=RuntimeError("simulated")),
        patch("app.database.update_job_status", new=AsyncMock()),
    ):
        asyncio.run(worker_pool._run_pipeline(fake_item))
    _assert_invalidated()


def test_h2_h3_h4_admin_cross_partial_mutation_and_epoch_race(
    v130_env, monkeypatch: pytest.MonkeyPatch
):
    client: TestClient = v130_env["client"]
    store: _V130SurrealDouble = v130_env["store"]
    monkeypatch.setattr(settings, "GAP_RESPONSE_CACHE_ENABLED", True)
    reset_response_cache()

    read_jobs_q = "{ jobs { id status } }"
    admin_jobs_q = "{ adminJobs { total jobs { id status } } }"

    # H2 (user -> admin): admin warms adminJobs; Alice mutates -> admin cache MUST miss
    ra1 = client.post("/graphql", headers=v130_env["headers_admin"], json={"query": admin_jobs_q})
    ra2 = client.post("/graphql", headers=v130_env["headers_admin"], json={"query": admin_jobs_q})
    assert ra1.status_code == 200 and ra2.status_code == 200
    assert ra2.headers.get("X-GAP-Response-Cache") == "hit"

    ru_mut = client.post(
        "/graphql",
        headers=v130_env["headers_a"],
        json={"query": 'mutation { updateSegment(jobId: "jobs:jobA1", index: 0, translated: "H2 edit") { index } }'},
    )
    assert ru_mut.status_code == 200
    ra3 = client.post("/graphql", headers=v130_env["headers_admin"], json={"query": admin_jobs_q})
    assert ra3.status_code == 200
    assert ra3.headers.get("X-GAP-Response-Cache") == "miss"

    # H2 (admin -> user): Alice warms jobs; admin updates Alice -> Alice cache MUST miss
    ru1 = client.post("/graphql", headers=v130_env["headers_a"], json={"query": read_jobs_q})
    ru2 = client.post("/graphql", headers=v130_env["headers_a"], json={"query": read_jobs_q})
    assert ru1.status_code == 200 and ru2.status_code == 200
    assert ru2.headers.get("X-GAP-Response-Cache") == "hit"

    r_admin_mut = client.post(
        "/graphql",
        headers=v130_env["headers_admin"],
        json={"query": 'mutation { adminUpdateUser(userId: "user:userA_001", plan: "enterprise") { id plan } }'},
    )
    assert r_admin_mut.status_code == 200
    ru3 = client.post("/graphql", headers=v130_env["headers_a"], json={"query": read_jobs_q})
    assert ru3.status_code == 200
    assert ru3.headers.get("X-GAP-Response-Cache") == "miss"

    # H3 (multi-root partial mutation): 1 root succeeds + 1 root fails -> cache MUST invalidate
    ru4 = client.post("/graphql", headers=v130_env["headers_a"], json={"query": read_jobs_q})
    assert ru4.headers.get("X-GAP-Response-Cache") == "hit"

    r_partial_mut = client.post(
        "/graphql",
        headers=v130_env["headers_a"],
        json={
            "query": (
                'mutation { okSeg: updateSegment(jobId: "jobs:jobA1", index: 0, translated: "Partial OK") { index edited } '
                'badJob: deleteJob(jobId: "jobs:nonexistent_999") { ok } }'
            )
        },
    )
    assert r_partial_mut.status_code == 200
    p_body = r_partial_mut.json()
    assert p_body["data"]["okSeg"]["edited"] == "Partial OK"
    assert len(p_body.get("errors") or []) >= 1

    ru5 = client.post("/graphql", headers=v130_env["headers_a"], json={"query": read_jobs_q})
    assert ru5.headers.get("X-GAP-Response-Cache") == "miss"

    # H4 (pre-execution branch epoch fencing): unit check + end-to-end concurrent invalidation
    unit_cache = GapResponseCache(ResponseCacheConfig(enabled=True))
    epochs = unit_cache.capture_branch_epochs(["tenant:user:userA_001", "all_tenants"])
    unit_cache.invalidate_branch("tenant:user:userA_001")
    stored = unit_cache.put(
        "k1",
        {"data": {"ok": True}},
        branches=["tenant:user:userA_001", "all_tenants"],
        expected_branch_epochs=epochs,
    )
    assert stored is False

    reset_response_cache()

    def _race_invalidate() -> None:
        store.on_list_jobs = None
        invalidate_response_cache_for_tenant(TEST_USER_A["id"], include_admin=True)

    store.on_list_jobs = _race_invalidate
    r_race_1 = client.post("/graphql", headers=v130_env["headers_a"], json={"query": read_jobs_q})
    assert r_race_1.status_code == 200
    assert r_race_1.headers.get("X-GAP-Response-Cache") == "miss"
    # Since mid-query invalidation bumped branch epoch, r_race_1 was fenced & NOT cached!
    r_race_2 = client.post("/graphql", headers=v130_env["headers_a"], json={"query": read_jobs_q})
    assert r_race_2.status_code == 200
    assert r_race_2.headers.get("X-GAP-Response-Cache") == "miss"


def test_h7_m2_auth_method_scoping_tokens_est_and_live_exclusions(
    v130_env, monkeypatch: pytest.MonkeyPatch
):
    client: TestClient = v130_env["client"]
    monkeypatch.setattr(settings, "GAP_RESPONSE_CACHE_ENABLED", True)
    reset_response_cache()

    # H7: API key calling apiKeys AFTER JWT warm-up STILL gets 403 (never cached 200 hit!)
    r_jwt_keys_1 = client.post(
        "/graphql", headers=v130_env["headers_a"], json={"query": "{ apiKeys { id name } }"}
    )
    r_jwt_keys_2 = client.post(
        "/graphql", headers=v130_env["headers_a"], json={"query": "{ apiKeys { id name } }"}
    )
    assert r_jwt_keys_1.status_code == 200 and r_jwt_keys_2.status_code == 200
    assert r_jwt_keys_1.headers.get("X-GAP-Response-Cache") != "hit"
    assert r_jwt_keys_2.headers.get("X-GAP-Response-Cache") != "hit"

    r_apikey_keys = client.post(
        "/graphql", headers=v130_env["api_key_headers_a"], json={"query": "{ apiKeys { id name } }"}
    )
    assert r_apikey_keys.status_code == 403

    # Distinct auth_method/scope produces distinct cache entries on cacheable queries
    r_jwt_jobs = client.post(
        "/graphql", headers=v130_env["headers_a"], json={"query": "{ jobs { id } }"}
    )
    assert r_jwt_jobs.status_code == 200 and r_jwt_jobs.headers.get("X-GAP-Response-Cache") == "miss"
    r_apikey_jobs = client.post(
        "/graphql", headers=v130_env["api_key_headers_a"], json={"query": "{ jobs { id } }"}
    )
    assert r_apikey_jobs.status_code == 200
    assert r_apikey_jobs.headers.get("X-GAP-Response-Cache") == "miss"

    # M2: includeTokensEstimate produces distinct cached variants
    dom_q = "{ domains { code name } }"
    r_plain_1 = client.post("/graphql", headers=v130_env["headers_a"], json={"query": dom_q})
    r_plain_2 = client.post("/graphql", headers=v130_env["headers_a"], json={"query": dom_q})
    assert r_plain_1.headers.get("X-GAP-Response-Cache") == "miss"
    assert r_plain_2.headers.get("X-GAP-Response-Cache") == "hit"
    assert "extensions" not in r_plain_2.json()

    r_tok_1 = client.post(
        "/graphql",
        headers=v130_env["headers_a"],
        json={"query": dom_q, "extensions": {"gap": {"includeTokensEstimate": True}}},
    )
    r_tok_2 = client.post(
        "/graphql",
        headers=v130_env["headers_a"],
        json={"query": dom_q, "extensions": {"gap": {"includeTokensEstimate": True}}},
    )
    assert r_tok_1.status_code == 200 and r_tok_2.status_code == 200
    assert r_tok_1.headers.get("X-GAP-Response-Cache") == "miss"
    assert r_tok_2.headers.get("X-GAP-Response-Cache") == "hit"
    assert r_tok_2.json()["extensions"]["gap"]["inputTokens"] >= 1

    # M2: health, gap.resolve, gap.pipeline NEVER cached
    for non_cacheable_q in (
        "{ health { status } }",
        '{ gap { resolve(intent: "listJobs") { intent operation } } }',
        '{ gap { pipeline(input: {}) { id status } } }',
    ):
        rn1 = client.post("/graphql", headers=v130_env["headers_a"], json={"query": non_cacheable_q})
        rn2 = client.post("/graphql", headers=v130_env["headers_a"], json={"query": non_cacheable_q})
        assert rn1.status_code == 200 and rn2.status_code == 200
        assert rn1.headers.get("X-GAP-Response-Cache") != "hit"
        assert rn2.headers.get("X-GAP-Response-Cache") != "hit"


def test_h3_nested_gap_partial_mutation_invalidates_cache(
    v130_env, monkeypatch: pytest.MonkeyPatch
):
    client: TestClient = v130_env["client"]
    monkeypatch.setattr(settings, "GAP_RESPONSE_CACHE_ENABLED", True)
    reset_response_cache()

    tasks_q = "{ gap { tasks(limit: 10) { id task_id state } } }"

    # Warm query { gap { tasks(limit: 10) } } -> miss then hit
    r1 = client.post("/graphql", headers=v130_env["headers_a"], json={"query": tasks_q})
    r2 = client.post("/graphql", headers=v130_env["headers_a"], json={"query": tasks_q})
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.headers.get("X-GAP-Response-Cache") == "miss"
    assert r2.headers.get("X-GAP-Response-Cache") == "hit"
    assert r2.json()["data"]["gap"]["tasks"] == []

    # Nested partial mutation under `gap`: submitTask commits to DB, then cancelTask 404s,
    # leaving data_out["gap"] = None and len(errors) == len(root_sels) == 1.
    nested_mut = (
        'mutation { gap { '
        's: submitTask(input: { id: "task-nested-h3-1", kind: "translation_ping", prompt: "ok" }) { id status } '
        'c: cancelTask(id: "nonexistent-999") { id } '
        '} }'
    )
    r_mut = client.post("/graphql", headers=v130_env["headers_a"], json={"query": nested_mut})
    assert r_mut.status_code == 404
    mut_body = r_mut.json()
    assert mut_body.get("data") is None
    assert len(mut_body.get("errors") or []) >= 1

    # Cache MUST be invalidated (`miss`) and MUST reflect the committed submitTask row!
    r3 = client.post("/graphql", headers=v130_env["headers_a"], json={"query": tasks_q})
    assert r3.status_code == 200
    assert r3.headers.get("X-GAP-Response-Cache") == "miss"
    tasks_out = r3.json()["data"]["gap"]["tasks"]
    assert len(tasks_out) == 1
    assert tasks_out[0]["task_id"] == "task-nested-h3-1"
