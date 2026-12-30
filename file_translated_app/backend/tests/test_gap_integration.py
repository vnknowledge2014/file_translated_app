"""Comprehensive integration tests for native GraphProtocol (GAP v1.2.4) in backend."""

from __future__ import annotations

import asyncio
import base64
import copy
import io
import json
import os
import shutil
import subprocess
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import app.database as db_mod
import app.storage as storage_mod
from app.agent.gap_crypto import (
    active_ed25519_backend,
    blake3_keyed_u64,
    export_ed25519_privkey_pem,
    export_ed25519_pubkey_jwk,
    export_ed25519_pubkey_pem,
    generate_ed25519_keypair,
    sign_approval_proof_v2,
    verify_execution_receipt,
)
from app.agent.gap_protocol import (
    NGC_RPC_METHODS,
    NGC_WIRE_VERSION,
    verify_agent_card_signatures,
)
from app.auth import create_access_token, hash_api_key
from app.config import Settings, settings
from app.routes import gap_ngc
from app.security import upload_limiter
from app.worker import JobItem, WorkerPool
from tests.conftest import TEST_USER_A, TEST_USER_B

def _resolve_gap_bin() -> Path:
    local_debug = Path("/Users/mike/Documents/GraphProtocol/target/debug/gap")
    if local_debug.is_file():
        return local_debug
    found = shutil.which("gap")
    if found:
        return Path(found)
    return Path("/Users/mike/.cargo/bin/gap")


GAP_CLI_BIN = _resolve_gap_bin()


def _require_gap_bin() -> Path:
    if GAP_CLI_BIN.is_file():
        return GAP_CLI_BIN
    if os.environ.get("CI") == "true" and os.environ.get("GAP_ALLOW_MISSING_BIN") == "1":
        pytest.skip(f"Rust gap binary unavailable in CI without GRAPHPROTOCOL_TOKEN ({GAP_CLI_BIN})")
    raise AssertionError(f"Missing Rust gap binary at {GAP_CLI_BIN}")


# ---------------------------------------------------------------------------
# In-memory SurrealDB Store for Realistic Multi-Tenant Integration Tests
# ---------------------------------------------------------------------------


class InMemoryGapSurreal:
    """Stateful in-memory SurrealDB double enforcing parameter & tenant semantics."""

    def __init__(self) -> None:
        self.users: dict[str, dict[str, Any]] = {}
        self.api_keys: dict[str, dict[str, Any]] = {}
        self.jobs: dict[str, dict[str, Any]] = {}
        self.segments: list[dict[str, Any]] = []
        self.glossary: dict[str, dict[str, Any]] = {}
        self.receipts: list[dict[str, Any]] = []
        self.idempotency: list[dict[str, Any]] = []
        self.query_log: list[tuple[str, dict[str, Any]]] = []
        self.raise_on_receipt_create: bool = False

    async def select(self, record_id: str) -> Any:
        if record_id in self.jobs:
            return copy.deepcopy(self.jobs[record_id])
        return None

    async def create(self, target: str, data: dict[str, Any]) -> list[dict[str, Any]]:
        row = copy.deepcopy(data)
        if target.startswith("jobs:"):
            row["id"] = target
            self.jobs[target] = row
            return [copy.deepcopy(row)]
        if target == "glossary":
            gid = f"glossary:{uuid.uuid4().hex[:12]}"
            row["id"] = gid
            self.glossary[gid] = row
            return [copy.deepcopy(row)]
        if target == "segment_reviews":
            sid = f"segment_reviews:{uuid.uuid4().hex[:12]}"
            row["id"] = sid
            self.segments.append(row)
            return [copy.deepcopy(row)]
        if target == "api_key":
            kid = f"api_key:{uuid.uuid4().hex[:12]}"
            row["id"] = kid
            row.setdefault("requests_count", 0)
            row.setdefault("pages_used", 0)
            row.setdefault("is_active", True)
            row.setdefault("created_at", datetime.now(timezone.utc).isoformat())
            self.api_keys[kid] = row
            return [copy.deepcopy(row)]
        if target == "execution_receipts":
            if self.raise_on_receipt_create:
                raise RuntimeError("simulated receipt write failure")
            for existing_rec in self.receipts:
                if (
                    existing_rec.get("owner_id") == row.get("owner_id")
                    and int(existing_rec.get("audit_seq", 0)) == int(row.get("audit_seq", 0))
                ):
                    raise RuntimeError(
                        "Database index `idx_receipts_owner_seq` already contains key"
                    )
            rid = f"execution_receipts:{uuid.uuid4().hex[:12]}"
            row["id"] = rid
            self.receipts.append(row)
            return [copy.deepcopy(row)]
        if target == "ngc_idempotency":
            for rec in self.idempotency:
                if (
                    rec["tenant_id"] == row["tenant_id"]
                    and rec["operation"] == row["operation"]
                    and rec["idempotency_key"] == row["idempotency_key"]
                ):
                    raise RuntimeError("Database index `idx_ngc_idem_key` already contains key")
            row["id"] = f"ngc_idempotency:{uuid.uuid4().hex[:12]}"
            self.idempotency.append(row)
            return [copy.deepcopy(row)]
        return [row]

    async def delete(self, record_id: str) -> Any:
        if record_id in self.jobs:
            return [self.jobs.pop(record_id)]
        if record_id in self.glossary:
            return [self.glossary.pop(record_id)]
        return []

    async def query(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        p = dict(params or {})
        self.query_log.append((sql, p))

        if "INFO FOR DB" in sql:
            return [{"tables": {}}]
        if "FROM revoked_token" in sql:
            return []
        if "FROM user WHERE username" in sql:
            uname = p.get("username")
            return [copy.deepcopy(u) for u in self.users.values() if u.get("username") == uname]
        if "FROM user WHERE id = type::record($uid)" in sql or "FROM type::record($uid)" in sql:
            uid = p.get("uid")
            if uid in self.users:
                return [copy.deepcopy(self.users[uid])]
            return []
        if "FROM api_key WHERE key_hash" in sql:
            kh = p.get("hash")
            return [
                copy.deepcopy(k)
                for k in self.api_keys.values()
                if k.get("key_hash") == kh and k.get("is_active", True)
            ]
        if "FROM api_key WHERE owner_id" in sql:
            oid = p.get("owner_id")
            rows = [copy.deepcopy(k) for k in self.api_keys.values() if k.get("owner_id") == oid]
            rows.sort(key=lambda r: str(r.get("created_at", "")), reverse=True)
            return rows
        if "FROM type::record($kid) WHERE owner_id = $owner_id" in sql:
            kid = p.get("kid")
            rec = self.api_keys.get(kid)
            if rec and rec.get("owner_id") == p.get("owner_id"):
                return [copy.deepcopy(rec)]
            return []
        if sql.startswith("UPDATE type::record($kid) SET is_active = false"):
            kid = p.get("kid")
            if kid in self.api_keys:
                self.api_keys[kid]["is_active"] = False
                return [copy.deepcopy(self.api_keys[kid])]
            return []
        if sql.startswith("UPDATE type::record($kid) SET requests_count"):
            kid = p.get("kid")
            if kid in self.api_keys:
                self.api_keys[kid]["requests_count"] += 1
                return [copy.deepcopy(self.api_keys[kid])]
            return []
        if sql.startswith("UPDATE type::record($job_id) MERGE"):
            jid = p.get("job_id")
            if jid in self.jobs:
                self.jobs[jid].update(copy.deepcopy(p.get("data", {})))
                return [copy.deepcopy(self.jobs[jid])]
            return []
        if "SELECT id, owner_id FROM jobs WHERE owner_id = $owner_id" in sql:
            oid = p.get("owner_id")
            return [
                {"id": j["id"], "owner_id": j["owner_id"]}
                for j in self.jobs.values()
                if j.get("owner_id") == oid
            ]
        if "FROM jobs" in sql:
            rows = list(self.jobs.values())
            if "owner_id = $owner_id" in sql:
                rows = [r for r in rows if r.get("owner_id") == p.get("owner_id")]
            if "status = $status" in sql:
                rows = [r for r in rows if r.get("status") == p.get("status")]
            if "id INSIDE" in sql:
                wanted_ids = set(p.get("ids") or [])
                rows = [r for r in rows if r.get("id") in wanted_ids]
            rows.sort(key=lambda r: r.get("created_at", ""), reverse=True)
            off = p.get("offset")
            if isinstance(off, int) and off > 0:
                rows = rows[off:]
            lim = p.get("limit")
            if isinstance(lim, int):
                rows = rows[:lim]
            return [copy.deepcopy(r) for r in rows]

        if "FROM segment_reviews WHERE job_id INSIDE $job_ids" in sql:
            jids = set(p.get("job_ids") or [])
            rows = [r for r in self.segments if r.get("job_id") in jids]
            if "status INSIDE $statuses" in sql:
                sts = set(p.get("statuses") or [])
                rows = [r for r in rows if r.get("status") in sts]
            rows.sort(key=lambda r: r.get("index", 0))
            return [copy.deepcopy(r) for r in rows]

        if "FROM segment_reviews WHERE (job_id = $full_id OR job_id = $clean_id)" in sql:
            matches = {p.get("full_id"), p.get("clean_id")}
            rows = [r for r in self.segments if r.get("job_id") in matches]
            if "status IN $statuses" in sql:
                sts = set(p.get("statuses") or [])
                rows = [r for r in rows if r.get("status") in sts]
            rows.sort(key=lambda r: r.get("index", 0))
            return [copy.deepcopy(r) for r in rows]

        if sql.startswith("UPDATE segment_reviews SET edited = $edited"):
            matches = {p.get("full_id"), p.get("clean_id")}
            idx = p.get("index")
            for seg in self.segments:
                if seg.get("job_id") in matches and seg.get("index") == idx:
                    seg["edited"] = p.get("edited")
                    seg["status"] = "edited"
                    return [copy.deepcopy(seg)]
            return []

        if sql.startswith("UPDATE segment_reviews SET status = 'approved'"):
            matches = {p.get("full_id"), p.get("clean_id")}
            thresh = float(p.get("threshold", 0.85))
            updated = []
            for seg in self.segments:
                if (
                    seg.get("job_id") in matches
                    and seg.get("status") == "pending"
                    and float(seg.get("confidence", 0.0)) >= thresh
                ):
                    seg["status"] = "approved"
                    updated.append(copy.deepcopy(seg))
            return updated

        if "FROM glossary" in sql:
            rows = list(self.glossary.values())
            if "owner_id = $owner_id" in sql:
                rows = [r for r in rows if r.get("owner_id") == p.get("owner_id")]
            elif "owner_id IS NONE" in sql:
                rows = [r for r in rows if not r.get("owner_id")]
            if "source_lang IN $sls" in sql:
                sls = set(p.get("sls") or [])
                rows = [r for r in rows if r.get("source_lang") in sls]
            elif "source_lang = $sl" in sql:
                rows = [r for r in rows if r.get("source_lang") == p.get("sl")]
            if "target_lang = $tl" in sql:
                rows = [r for r in rows if r.get("target_lang") == p.get("tl")]
            if "domain = $dom" in sql:
                rows = [r for r in rows if r.get("domain") == p.get("dom")]
            return [copy.deepcopy(r) for r in rows]

        if sql.startswith("DELETE glossary"):
            to_del = []
            for gid, row in self.glossary.items():
                if (
                    row.get("source_lang") in (p.get("sls") or [])
                    and row.get("target_lang") == p.get("tl")
                    and row.get("domain") == p.get("dom")
                    and row.get("owner_id") == p.get("owner_id")
                ):
                    to_del.append(gid)
            for gid in to_del:
                del self.glossary[gid]
            return []

        if sql.startswith("INSERT INTO glossary $rows"):
            out = []
            for item in p.get("rows") or []:
                gid = f"glossary:{uuid.uuid4().hex[:12]}"
                rec = {**copy.deepcopy(item), "id": gid}
                self.glossary[gid] = rec
                out.append(copy.deepcopy(rec))
            return out

        if "SELECT id FROM type::record($tid)" in sql:
            tid = p.get("tid")
            row = self.glossary.get(tid)
            if row and row.get("owner_id") == p.get("owner_id"):
                return [{"id": tid}]
            return []

        if sql.startswith("DELETE "):
            table = sql.split()[1]
            matches = {p.get("full_jid"), p.get("clean_id"), p.get("full_id")}
            if table == "segment_reviews":
                self.segments = [r for r in self.segments if r.get("job_id") not in matches]
            elif table == "execution_receipts":
                self.receipts = [r for r in self.receipts if r.get("job_id") not in matches]
            return []

        if "SELECT audit_seq, audit_record_hash, created_at FROM execution_receipts" in sql:
            if "owner_id = $owner_id" in sql:
                rows = [r for r in self.receipts if r.get("owner_id") == p.get("owner_id")]
            else:
                rows = [r for r in self.receipts if not r.get("owner_id")]
            rows.sort(key=lambda r: (int(r.get("audit_seq", 0)), r.get("created_at", "")), reverse=True)
            return [copy.deepcopy(rows[0])] if rows else []

        if "FROM execution_receipts WHERE" in sql:
            matches = {p.get("full_id"), p.get("clean_id")}
            rows = [r for r in self.receipts if r.get("job_id") in matches]
            if "owner_id = $owner_id" in sql:
                rows = [r for r in rows if r.get("owner_id") == p.get("owner_id")]
            elif "owner_id IS NONE" in sql:
                rows = [r for r in rows if not r.get("owner_id")]
            rows.sort(key=lambda r: r.get("created_at", ""), reverse=True)
            return [copy.deepcopy(rows[0])] if rows else []

        if "FROM ngc_idempotency WHERE" in sql:
            for rec in self.idempotency:
                if (
                    rec["tenant_id"] == p.get("tenant_id")
                    and rec["operation"] == p.get("operation")
                    and rec["idempotency_key"] == p.get("key")
                ):
                    return [copy.deepcopy(rec)]
            return []

        return []


def _seed_store(store: InMemoryGapSurreal) -> None:
    now = datetime.now(timezone.utc)
    user_a = {**TEST_USER_A, "plan": "pro", "pages_used_month": 12, "pages_limit": 5000}
    user_b = {**TEST_USER_B, "plan": "free", "pages_used_month": 2, "pages_limit": 100}
    store.users[user_a["id"]] = user_a
    store.users[user_b["id"]] = user_b

    raw_api_key = "itk_translate_unit_test_secret_key_001"
    store.api_keys["api_key:a1"] = {
        "id": "api_key:a1",
        "name": "translate-key",
        "key_prefix": raw_api_key[:16],
        "owner_id": user_a["id"],
        "key_hash": hash_api_key(raw_api_key),
        "scope": "translate",
        "requests_count": 0,
        "requests_limit": None,
        "is_active": True,
        "created_at": now.isoformat(),
    }
    raw_read_key = "itk_read_unit_test_secret_key_002"
    store.api_keys["api_key:a_read"] = {
        "id": "api_key:a_read",
        "name": "readonly-key",
        "key_prefix": raw_read_key[:16],
        "owner_id": user_a["id"],
        "key_hash": hash_api_key(raw_read_key),
        "scope": "read",
        "requests_count": 0,
        "requests_limit": None,
        "is_active": True,
        "created_at": now.isoformat(),
    }

    for idx, (jid, status, fname) in enumerate(
        [
            ("jobs:jobA1", "completed", "spec_a1.docx"),
            ("jobs:jobA2", "completed", "manual_a2.xlsx"),
            ("jobs:jobA3", "failed", "broken_a3.txt"),
            ("jobs:jobA4", "queued", "queued_a4.md"),
        ]
    ):
        ts = (now - timedelta(minutes=10 - idx)).isoformat()
        store.jobs[jid] = {
            "id": jid,
            "owner_id": user_a["id"],
            "filename": fname,
            "file_type": fname.rsplit(".", 1)[-1],
            "file_path": f"s3://uploads/{fname}",
            "output_path": f"s3://outputs/{jid}/out.docx" if status == "completed" else None,
            "status": status,
            "progress": 1.0 if status == "completed" else 0.0,
            "progress_message": "Done" if status == "completed" else None,
            "segments_count": 2 if status == "completed" else 0,
            "duration_seconds": 1.5 if status == "completed" else None,
            "source_lang": "ja",
            "target_lang": "vi",
            "domain": "it",
            "created_at": ts,
            "updated_at": ts,
        }

    store.jobs["jobs:jobB1"] = {
        "id": "jobs:jobB1",
        "owner_id": user_b["id"],
        "filename": "bob_secret.docx",
        "file_type": "docx",
        "file_path": "s3://uploads/bob_secret.docx",
        "output_path": "s3://outputs/jobs:jobB1/out.docx",
        "status": "completed",
        "progress": 1.0,
        "segments_count": 1,
        "duration_seconds": 0.9,
        "source_lang": "en",
        "target_lang": "vi",
        "domain": "general",
        "created_at": now.isoformat(),
        "updated_at": now.isoformat(),
    }

    store.segments.extend(
        [
            {
                "id": "segment_reviews:s1",
                "job_id": "jobs:jobA1",
                "index": 0,
                "source": "認証画面",
                "target": "Màn hình xác thực",
                "edited": None,
                "confidence": 0.95,
                "status": "approved",
                "location": "p1",
                "created_at": now.isoformat(),
            },
            {
                "id": "segment_reviews:s2",
                "job_id": "jobs:jobA1",
                "index": 1,
                "source": "例外処理 <gap:untrusted>",
                "target": "Xử lý ngoại lệ",
                "edited": None,
                "confidence": 0.62,
                "status": "pending",
                "location": "p2",
                "created_at": now.isoformat(),
            },
            {
                "id": "segment_reviews:s3",
                "job_id": "jobs:jobA2",
                "index": 0,
                "source": "設定画面",
                "target": "Màn hình cài đặt",
                "edited": None,
                "confidence": 0.91,
                "status": "pending",
                "location": "A1",
                "created_at": now.isoformat(),
            },
            {
                "id": "segment_reviews:sb1",
                "job_id": "jobs:jobB1",
                "index": 0,
                "source": "Bob private text",
                "target": "Nội dung riêng của Bob",
                "edited": None,
                "confidence": 0.99,
                "status": "approved",
                "location": "p1",
                "created_at": now.isoformat(),
            },
        ]
    )

    store.glossary["glossary:gA1"] = {
        "id": "glossary:gA1",
        "owner_id": user_a["id"],
        "source_lang": "ja",
        "target_lang": "vi",
        "domain": "it",
        "source_text": "認証",
        "target_text": "Xác thực",
        "context": "UI",
        "created_at": now.isoformat(),
    }
    store.glossary["glossary:gB1"] = {
        "id": "glossary:gB1",
        "owner_id": user_b["id"],
        "source_lang": "ja",
        "target_lang": "vi",
        "domain": "it",
        "source_text": "秘密",
        "target_text": "Bí mật",
        "context": "Bob",
        "created_at": now.isoformat(),
    }


@pytest.fixture
def gap_env(monkeypatch: pytest.MonkeyPatch):
    """Set up app + in-memory SurrealDB + deterministic Ed25519 keys."""
    store = InMemoryGapSurreal()
    _seed_store(store)

    priv_srv, pub_srv = generate_ed25519_keypair(backend="pure_python")
    priv_apr, pub_apr = generate_ed25519_keypair(backend="pure_python")

    monkeypatch.setattr(settings, "GAP_ENABLED", True)
    monkeypatch.setattr(settings, "GAP_CONNECTOR_ID", "infitrans-web")
    monkeypatch.setattr(
        settings,
        "GAP_CONNECTOR_AUTH_SECRET",
        "gap-connector-super-secret-token-value-123456",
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
    monkeypatch.setattr(settings, "GAP_REQUIRE_APPROVAL", False)
    monkeypatch.setattr(settings, "GAP_MAX_IN_FLIGHT", 16)
    monkeypatch.setattr(settings, "GAP_MAX_HOPS", 4)
    upload_limiter._hits.clear()

    mock_storage = MagicMock()
    mock_storage.uploads_bucket = "uploads"
    mock_storage.outputs_bucket = "outputs"
    mock_storage.parse_s3_uri = MagicMock(return_value=("uploads", "mock.docx"))
    mock_storage.object_exists = MagicMock(return_value=True)
    mock_storage.delete_object = MagicMock()
    mock_storage.delete_job_outputs = MagicMock()

    pool = MagicMock()
    pool.max_workers = 2
    pool.active_count = 0
    pool.queue_size = 0
    pool.is_active = MagicMock(return_value=False)
    pool.submit = AsyncMock()

    from app.main import app
    from app.routes import admin as admin_routes_mod
    from app.routes import api_keys as api_keys_routes_mod
    from app.routes import jobs as jobs_routes_mod
    from app.routes import upload as upload_routes_mod

    app.state.worker_pool = pool
    app.state.gap_in_flight_limiter = None
    app.state.gap_approval_replay_guard = None
    app.state.gap_tasks = {}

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
        patch.object(jobs_routes_mod, "storage", mock_storage),
        patch.object(upload_routes_mod, "storage", mock_storage),
    ):
        client = TestClient(app, raise_server_exceptions=False)
        yield {
            "app": app,
            "client": client,
            "store": store,
            "pool": pool,
            "storage": mock_storage,
            "token_a": token_a,
            "token_b": token_b,
            "api_key_a": "itk_translate_unit_test_secret_key_001",
            "api_key_read_a": "itk_read_unit_test_secret_key_002",
            "connector_secret": settings.GAP_CONNECTOR_AUTH_SECRET,
            "priv_srv": priv_srv,
            "pub_srv": pub_srv,
            "priv_apr": priv_apr,
            "pub_apr": pub_apr,
        }


def _parse_ndjson(text: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _parse_sse(text: str) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        for line in block.splitlines():
            if line.startswith("data:"):
                frames.append(json.loads(line[5:].lstrip()))
    return frames


# ---------------------------------------------------------------------------
# 1. NGC-002 / NGC-094 HTTP Framing, Auth (`NGC-082`), Health (`NGC-070/072`)
# ---------------------------------------------------------------------------


def test_ngc_http_envelope_errors_and_dual_auth(gap_env: dict[str, Any]) -> None:
    client: TestClient = gap_env["client"]
    hdr_a = {"Authorization": f"Bearer {gap_env['token_a']}"}

    # Unknown RPC -> 404 NgcError
    r404 = client.post("/gap/ngc/v1/UnknownRpc", json={})
    assert r404.status_code == 404
    assert r404.json()["code"] == "NOT_FOUND"

    # Non-POST on all 11 RPCs -> 405 with Allow: POST + NgcError JSON
    for rpc in NGC_RPC_METHODS:
        r405 = client.get(f"/gap/ngc/v1/{rpc}")
        assert r405.status_code == 405
        assert r405.headers.get("allow") == "POST"
        assert r405.json()["code"] == "INVALID_ARGUMENT"

    # Non-application/json Content-Type -> 415
    r415 = client.post(
        "/gap/ngc/v1/Describe",
        content=b"{}",
        headers={"Content-Type": "text/plain"},
    )
    assert r415.status_code == 415
    assert r415.json()["code"] == "INVALID_ARGUMENT"

    # Oversized body (> 4 MiB) -> 413
    oversized = b'{"pad":"' + (b"a" * (4 * 1024 * 1024 + 64)) + b'"}'
    r413 = client.post(
        "/gap/ngc/v1/Describe",
        content=oversized,
        headers={"Content-Type": "application/json"},
    )
    assert r413.status_code == 413
    assert r413.json()["code"] == "INVALID_ARGUMENT"

    # Unauthenticated calls to all 9 context-bearing RPCs -> 401 UNAUTHENTICATED
    # Even when ctx.principal is supplied without credentials (`NGC-082`)!
    spoof_ctx = {
        "tenantId": TEST_USER_A["id"],
        "principal": {"id": TEST_USER_A["id"], "kind": "HUMAN"},
    }
    for rpc in (
        "Query",
        "Mutate",
        "Subscribe",
        "StartTask",
        "GetTask",
        "CancelTask",
        "WatchTask",
        "Sketch",
        "Explain",
    ):
        r401 = client.post(f"/gap/ngc/v1/{rpc}", json={"ctx": spoof_ctx})
        assert r401.status_code == 401, f"{rpc} allowed unauth: {r401.text}"
        assert r401.json()["code"] == "UNAUTHENTICATED"

    # Wrong X-GAP-Connector-Auth -> 401
    r_bad_conn = client.post(
        "/gap/ngc/v1/Query",
        json={"operation": "listJobs", "ctx": {"tenantId": TEST_USER_A["id"]}},
        headers={"X-GAP-Connector-Auth": "wrong-secret"},
    )
    assert r_bad_conn.status_code == 401

    # Valid X-GAP-Connector-Auth -> 200
    r_conn = client.post(
        "/gap/ngc/v1/Query",
        json={"operation": "listJobs", "ctx": {"tenantId": TEST_USER_A["id"]}},
        headers={"X-GAP-Connector-Auth": gap_env["connector_secret"]},
    )
    assert r_conn.status_code == 200

    # Valid X-API-Key -> 200
    r_key = client.post(
        "/gap/ngc/v1/Query",
        json={"operation": "listLanguages"},
        headers={"X-API-Key": gap_env["api_key_a"]},
    )
    assert r_key.status_code == 200

    # JWT caller trying to spoof another tenant via ctx.tenantId -> 403 PERMISSION_DENIED
    r_spoof = client.post(
        "/gap/ngc/v1/Query",
        json={"operation": "listJobs", "ctx": {"tenantId": TEST_USER_B["id"]}},
        headers=hdr_a,
    )
    assert r_spoof.status_code == 403
    assert r_spoof.json()["code"] == "PERMISSION_DENIED"

    # CallContext expired deadline -> 504 DEADLINE_EXCEEDED; loop/hop -> 412 FAILED_PRECONDITION
    r_dl = client.post(
        "/gap/ngc/v1/Query",
        json={"operation": "listJobs", "ctx": {"deadlineUnixMs": 1000}},
        headers=hdr_a,
    )
    assert r_dl.status_code == 504
    assert r_dl.json()["code"] == "DEADLINE_EXCEEDED"

    r_loop = client.post(
        "/gap/ngc/v1/Query",
        json={"operation": "listJobs", "ctx": {"tracePath": ["gw", "infitrans-web"]}},
        headers=hdr_a,
    )
    assert r_loop.status_code == 412
    assert r_loop.json()["details"]["gap_code"] == "GAP_LOOP_DETECTED"


def test_ngc_health_capacity_weight_and_limiter_bypass(gap_env: dict[str, Any]) -> None:
    client: TestClient = gap_env["client"]
    pool = gap_env["pool"]
    hdr_a = {"Authorization": f"Bearer {gap_env['token_a']}"}

    # Idle pool -> SERVING with capacityWeight == 1.0
    r_idle = client.post("/gap/ngc/v1/Health", json={})
    assert r_idle.status_code == 200
    body_idle = r_idle.json()
    assert body_idle["status"] == "SERVING"
    assert body_idle["version"] == NGC_WIRE_VERSION
    assert body_idle["details"]["capacityWeight"] == 1.0
    serialized_idle = json.dumps(body_idle).lower()
    assert "model" not in serialized_idle
    assert "ollama" not in serialized_idle
    assert "127.0.0.1" not in serialized_idle

    # Busy / queued pool -> DEGRADED with 0 < capacityWeight < 1.0
    pool.active_count = 2
    pool.queue_size = 4
    r_busy = client.post("/gap/ngc/v1/Health", json={})
    assert r_busy.status_code == 200
    body_busy = r_busy.json()
    assert body_busy["status"] == "DEGRADED"
    cw = body_busy["details"]["capacityWeight"]
    assert 0.0 < cw < 1.0

    # Saturate InFlightLimiter: Query fails 429 RESOURCE_EXHAUSTED, Health STILL returns 200!
    limiter = gap_ngc.get_in_flight_limiter(gap_env["app"])
    permits = [limiter.try_acquire() for _ in range(limiter.max_in_flight)]
    try:
        r_sat = client.post(
            "/gap/ngc/v1/Query",
            json={"operation": "listJobs"},
            headers=hdr_a,
        )
        assert r_sat.status_code == 429
        assert r_sat.json()["code"] == "RESOURCE_EXHAUSTED"
        assert r_sat.json()["retryable"] is True
        assert int(r_sat.headers["retry-after"]) >= 1

        r_health_sat = client.post("/gap/ngc/v1/Health", json={})
        assert r_health_sat.status_code == 200
        assert r_health_sat.json()["status"] == "DEGRADED"
    finally:
        for p in permits:
            p.release()


# ---------------------------------------------------------------------------
# 2. Describe (`NGC-016`), Query, Foreach anti-N+1 (`INV-18`), Sketch & Explain
# ---------------------------------------------------------------------------


def test_ngc_describe_sdl_examples_and_not_modified(gap_env: dict[str, Any]) -> None:
    client: TestClient = gap_env["client"]

    r1 = client.post("/gap/ngc/v1/Describe", json={})
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["notModified"] is False
    desc = d1["description"]
    assert desc["ngcVersion"] == NGC_WIRE_VERSION
    assert desc["capabilities"]["foreachBatch"] is True
    assert desc["capabilities"]["sketch"] is True
    assert desc["limits"]["maxBatchSize"] == 64

    sdl = desc["schemaSdl"]
    for sym in (
        "InfiTransJob",
        "InfiTransSegment",
        "InfiTransGlossaryTerm",
        "InfiTransLanguage",
        "InfiTransDomain",
        "InfiTransBillingStatus",
        "InfiTransReceipt",
        "Query",
        "Mutation",
    ):
        assert sym in sdl

    # NGC-016: >= 3 positive and >= 2 negative examples per operation.
    assert len(desc["operations"]) >= 13
    for op in desc["operations"]:
        pos = [ex for ex in op["examples"] if not ex["negative"]]
        neg = [ex for ex in op["examples"] if ex["negative"]]
        assert len(pos) >= 3, f"{op['name']} needs >=3 positive examples"
        assert len(neg) >= 2, f"{op['name']} needs >=2 negative examples"

    # notModified support
    r2 = client.post(
        "/gap/ngc/v1/Describe",
        json={"knownSpecHash": desc["specHash"]},
    )
    assert r2.status_code == 200
    assert r2.json() == {"notModified": True}


def test_ngc_query_foreach_batching_predicates_pagination_and_isolation(
    gap_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    client: TestClient = gap_env["client"]
    store: InMemoryGapSurreal = gap_env["store"]
    hdr_a = {"Authorization": f"Bearer {gap_env['token_a']}"}
    hdr_b = {"Authorization": f"Bearer {gap_env['token_b']}"}

    # 1. foreach batching on listJobSegments across multiple job_ids -> upstreamCalls == 1!
    store.query_log.clear()
    r_fe = client.post(
        "/gap/ngc/v1/Query",
        json={
            "operation": "listJobSegments",
            "foreach": [
                {"index": 0, "values": {"job_id": "jobs:jobA1"}},
                {"index": 1, "values": {"job_id": "jobs:jobA2"}},
                {"index": 2, "values": {"job_id": "jobs:jobB1"}},  # Bob's job -> isolated slot error!
            ],
        },
        headers=hdr_a,
    )
    assert r_fe.status_code == 200
    assert r_fe.headers["content-type"].startswith("application/x-ndjson")
    frames = _parse_ndjson(r_fe.text)
    chunks = [f["rows"] for f in frames if "rows" in f]
    complete = frames[-1]["complete"]
    assert complete["upstreamCalls"] == 1
    assert complete["rowsTotal"] == "3"  # 2 segs from jobA1 + 1 seg from jobA2 (uint64 JSON string)

    seg_queries = [
        sql for sql, _ in store.query_log if "FROM segment_reviews WHERE job_id INSIDE $job_ids" in sql
    ]
    assert len(seg_queries) == 1

    by_idx = {c["foreachIndex"]: c for c in chunks}
    assert len(by_idx[0]["rows"]) == 2 and by_idx[0]["lastForIndex"] is True
    assert len(by_idx[1]["rows"]) == 1 and by_idx[1]["lastForIndex"] is True
    assert by_idx[2]["error"]["code"] == "PERMISSION_DENIED"

    # 2. Cross-tenant getJob & listJobs isolation (`INV-09`)
    r_cross = client.post(
        "/gap/ngc/v1/Query",
        json={"operation": "getJob", "arguments": {"job_id": "jobs:jobA1"}},
        headers=hdr_b,
    )
    assert r_cross.status_code == 403
    assert r_cross.json()["code"] == "PERMISSION_DENIED"

    r_list_b = client.post(
        "/gap/ngc/v1/Query",
        json={"operation": "listJobs"},
        headers=hdr_b,
    )
    assert r_list_b.status_code == 200
    b_rows = _parse_ndjson(r_list_b.text)[0]["rows"]["rows"]
    assert [r["id"] for r in b_rows] == ["jobs:jobB1"]

    # 3. Predicate pushdown, unadvertised op rejection, orderBy, selection, spotlighting
    monkeypatch.setattr(settings, "GAP_SPOTLIGHT_UNTRUSTED", True)
    r_pred = client.post(
        "/gap/ngc/v1/Query",
        json={
            "operation": "listJobSegments",
            "arguments": {"job_id": "jobs:jobA1"},
            "predicate": {"cmp": {"op": "P_EQ", "path": "status", "value": "pending"}},
            "orderBy": [{"path": "index", "descending": True}],
            "selection": {"fields": [{"name": "index"}, {"name": "source", "alias": "src"}]},
        },
        headers=hdr_a,
    )
    assert r_pred.status_code == 200
    pred_rows = _parse_ndjson(r_pred.text)[0]["rows"]["rows"]
    assert len(pred_rows) == 1
    assert pred_rows[0]["index"] == 1
    assert pred_rows[0]["src"].startswith('<gap:untrusted source="infitrans-web/listJobSegments">')
    assert "\\u003cgap:untrusted" in pred_rows[0]["src"]
    monkeypatch.setattr(settings, "GAP_SPOTLIGHT_UNTRUSTED", False)

    r_bad_op = client.post(
        "/gap/ngc/v1/Query",
        json={
            "operation": "listJobs",
            "predicate": {"cmp": {"op": "P_REGEX", "path": "status", "value": ".*"}},
        },
        headers=hdr_a,
    )
    assert r_bad_op.status_code == 400
    assert r_bad_op.json()["code"] == "INVALID_ARGUMENT"

    # 4. Keyed cursor pagination (`NGC-022`) + cross-tenant cursor rejection
    r_p1 = client.post(
        "/gap/ngc/v1/Query",
        json={"operation": "listJobs", "page": {"limit": 2}},
        headers=hdr_a,
    )
    assert r_p1.status_code == 200
    p1_frames = _parse_ndjson(r_p1.text)
    assert len(p1_frames[0]["rows"]["rows"]) == 2
    cursor = p1_frames[-1]["complete"]["nextCursor"]
    assert cursor

    r_p2 = client.post(
        "/gap/ngc/v1/Query",
        json={"operation": "listJobs", "page": {"limit": 2, "cursor": cursor}},
        headers=hdr_a,
    )
    assert r_p2.status_code == 200
    p2_frames = _parse_ndjson(r_p2.text)
    assert len(p2_frames[0]["rows"]["rows"]) == 2
    assert "nextCursor" not in p2_frames[-1]["complete"]

    # User B cannot replay User A's cursor!
    r_cursor_cross = client.post(
        "/gap/ngc/v1/Query",
        json={"operation": "listJobs", "page": {"limit": 2, "cursor": cursor}},
        headers=hdr_b,
    )
    assert r_cursor_cross.status_code == 403
    assert r_cursor_cross.json()["code"] == "PERMISSION_DENIED"

    # Query catalog ops + billing
    for op in ("listGlossaryTerms", "listLanguages", "listDomains", "getBillingStatus"):
        r_op = client.post("/gap/ngc/v1/Query", json={"operation": op}, headers=hdr_a)
        assert r_op.status_code == 200


def test_ngc_sketch_and_explain(gap_env: dict[str, Any]) -> None:
    client: TestClient = gap_env["client"]
    hdr_a = {"Authorization": f"Bearer {gap_env['token_a']}"}
    salt_raw = b"tenant-a-sketch-salt"
    salt_b64 = base64.b64encode(salt_raw).decode("ascii")

    r_sk = client.post(
        "/gap/ngc/v1/Sketch",
        json={
            "operation": "listJobs",
            "fieldPath": "status",
            "salt": salt_b64,
            "bottomK": 16,
        },
        headers=hdr_a,
    )
    assert r_sk.status_code == 200
    sk = r_sk.json()
    assert sk["sampleCount"] == 4
    assert sk["distinctEstimate"] == "3"  # completed, failed, queued
    expected_hashes = sorted(
        {
            str(blake3_keyed_u64(salt_raw, s.encode("utf-8")))
            for s in ("completed", "failed", "queued")
        },
        key=int,
    )
    assert sk["bottomKHashes"] == expected_hashes
    # Raw values MUST NOT appear in Sketch output!
    raw_dump = json.dumps(sk)
    assert "completed" not in raw_dump
    assert "spec_a1" not in raw_dump

    r_ex = client.post(
        "/gap/ngc/v1/Explain",
        json={"operation": "listJobSegments", "foreach": [{"index": 0, "values": {"job_id": "jobs:jobA1"}}]},
        headers=hdr_a,
    )
    assert r_ex.status_code == 200
    ex = r_ex.json()
    assert "INSIDE $job_ids" in ex["nativeQuery"]
    assert ex["details"]["batched"] is True


# ---------------------------------------------------------------------------
# 3. Mutate (`NGC-030`..`NGC-033`: Idempotency, DryRun, ApprovalProof)
# ---------------------------------------------------------------------------


def test_ngc_mutate_idempotency_dry_run_and_approval_proof(gap_env: dict[str, Any]) -> None:
    client: TestClient = gap_env["client"]
    store: InMemoryGapSurreal = gap_env["store"]
    hdr_a = {"Authorization": f"Bearer {gap_env['token_a']}"}
    hdr_b = {"Authorization": f"Bearer {gap_env['token_b']}"}
    priv_apr: bytes = gap_env["priv_apr"]

    # 1. Dry-run updateSegment makes zero state changes.
    r_dry = client.post(
        "/gap/ngc/v1/Mutate",
        json={
            "operation": "updateSegment",
            "arguments": {"job_id": "jobs:jobA1", "index": 1, "edited": "Preview text"},
            "dryRun": True,
        },
        headers=hdr_a,
    )
    assert r_dry.status_code == 200
    assert r_dry.json()["outcome"] == "OUTCOME_DRY_RUN"
    seg1 = next(s for s in store.segments if s["job_id"] == "jobs:jobA1" and s["index"] == 1)
    assert seg1["edited"] is None and seg1["status"] == "pending"

    # 2. Cross-tenant mutation rejected
    r_cross_mut = client.post(
        "/gap/ngc/v1/Mutate",
        json={
            "operation": "updateSegment",
            "arguments": {"job_id": "jobs:jobA1", "index": 1, "edited": "Hijack"},
        },
        headers=hdr_b,
    )
    assert r_cross_mut.status_code == 403

    # 3. Idempotent addGlossaryTerms replay + conflicting args rejection
    idem_key = "idem-glossary-add-001"
    add_req = {
        "ctx": {"idempotencyKey": idem_key},
        "operation": "addGlossaryTerms",
        "arguments": {
            "terms": [{"source_text": "決済", "target_text": "Thanh toán"}],
            "replace": False,
            "source_lang": "ja",
            "target_lang": "vi",
            "domain": "it",
        },
    }
    r_add1 = client.post("/gap/ngc/v1/Mutate", json=add_req, headers=hdr_a)
    assert r_add1.status_code == 200
    assert r_add1.json()["outcome"] == "OUTCOME_APPLIED"
    assert r_add1.json()["wasReplayed"] is False
    assert r_add1.json()["result"]["added_count"] == 1
    glossary_count_after_first = len(store.glossary)

    r_add2 = client.post("/gap/ngc/v1/Mutate", json=add_req, headers=hdr_a)
    assert r_add2.status_code == 200
    assert r_add2.json()["wasReplayed"] is True
    assert len(store.glossary) == glossary_count_after_first

    conflict_req = copy.deepcopy(add_req)
    conflict_req["arguments"]["terms"][0]["target_text"] = "Different"
    r_conflict = client.post("/gap/ngc/v1/Mutate", json=conflict_req, headers=hdr_a)
    assert r_conflict.status_code == 409
    assert r_conflict.json()["code"] == "CONFLICT"

    # 4. Destructive deleteJob ApprovalProof enforcement (`NGC-032`)
    del_args = {"job_id": "jobs:jobA3"}
    del_idem = "idem-del-job-a3"

    # Missing ApprovalProof -> 403 PERMISSION_DENIED
    r_no_apr = client.post(
        "/gap/ngc/v1/Mutate",
        json={"ctx": {"idempotencyKey": del_idem}, "operation": "deleteJob", "arguments": del_args},
        headers=hdr_a,
    )
    assert r_no_apr.status_code == 403
    assert r_no_apr.json()["code"] == "PERMISSION_DENIED"
    assert "jobs:jobA3" in store.jobs

    # Valid proof signed for deleteJob
    valid_proof = sign_approval_proof_v2(
        priv_apr,
        tenant_id=TEST_USER_A["id"],
        target_branch="infitrans-web",
        approval_id="apr-del-1",
        decided_by="human:sha256:admin001",
        operation="deleteJob",
        args=del_args,
        idempotency_key=del_idem,
    )

    # Tampered signature -> 403
    forged_proof = copy.deepcopy(valid_proof)
    forged_proof["signature"] = "A" * len(forged_proof["signature"])
    r_forged = client.post(
        "/gap/ngc/v1/Mutate",
        json={
            "ctx": {"idempotencyKey": del_idem},
            "operation": "deleteJob",
            "arguments": del_args,
            "approval": forged_proof,
        },
        headers=hdr_a,
    )
    assert r_forged.status_code == 403

    # Wrong operation (signed for deleteJob, sent as deleteGlossaryTerm) -> 403
    r_wrong_op = client.post(
        "/gap/ngc/v1/Mutate",
        json={
            "ctx": {"idempotencyKey": del_idem},
            "operation": "deleteGlossaryTerm",
            "arguments": {"term_id": "glossary:gA1"},
            "approval": valid_proof,
        },
        headers=hdr_a,
    )
    assert r_wrong_op.status_code == 403

    # Tampered args -> 403
    r_wrong_args = client.post(
        "/gap/ngc/v1/Mutate",
        json={
            "ctx": {"idempotencyKey": del_idem},
            "operation": "deleteJob",
            "arguments": {"job_id": "jobs:jobA2"},
            "approval": valid_proof,
        },
        headers=hdr_a,
    )
    assert r_wrong_args.status_code == 403

    # Valid ApprovalProof -> 200 OUTCOME_APPLIED
    r_ok_del = client.post(
        "/gap/ngc/v1/Mutate",
        json={
            "ctx": {"idempotencyKey": del_idem},
            "operation": "deleteJob",
            "arguments": del_args,
            "approval": valid_proof,
        },
        headers=hdr_a,
    )
    assert r_ok_del.status_code == 200
    assert r_ok_del.json()["outcome"] == "OUTCOME_APPLIED"
    assert r_ok_del.json()["result"]["deleted"] is True
    assert "jobs:jobA3" not in store.jobs

    # Valid ApprovalProof for deleteGlossaryTerm
    gloss_args = {"term_id": "glossary:gA1"}
    gloss_idem = "idem-del-gloss-a1"
    gloss_proof = sign_approval_proof_v2(
        priv_apr,
        tenant_id=TEST_USER_A["id"],
        target_branch="infitrans-web",
        approval_id="apr-del-gloss-1",
        decided_by="human:sha256:admin001",
        operation="deleteGlossaryTerm",
        args=gloss_args,
        idempotency_key=gloss_idem,
    )
    r_del_gloss = client.post(
        "/gap/ngc/v1/Mutate",
        json={
            "ctx": {"idempotencyKey": gloss_idem},
            "operation": "deleteGlossaryTerm",
            "arguments": gloss_args,
            "approval": gloss_proof,
        },
        headers=hdr_a,
    )
    assert r_del_gloss.status_code == 200
    assert r_del_gloss.json()["result"]["deleted"] is True
    assert "glossary:gA1" not in store.glossary

    # Also test approveHighSegments and retryJob
    r_approve = client.post(
        "/gap/ngc/v1/Mutate",
        json={
            "operation": "approveHighSegments",
            "arguments": {"job_id": "jobs:jobA2", "threshold": 0.85},
        },
        headers=hdr_a,
    )
    assert r_approve.status_code == 200
    assert r_approve.json()["result"]["approved"] == 1

    r_retry = client.post(
        "/gap/ngc/v1/Mutate",
        json={"operation": "retryJob", "arguments": {"job_id": "jobs:jobA2"}},
        headers=hdr_a,
    )
    assert r_retry.status_code == 200
    assert r_retry.json()["result"]["status"] == "queued"


# ---------------------------------------------------------------------------
# 4. Subscribe & Tasks (`StartTask`, `GetTask`, `CancelTask`, `WatchTask`)
# ---------------------------------------------------------------------------


def test_ngc_tasks_and_subscribe_sse(gap_env: dict[str, Any]) -> None:
    client: TestClient = gap_env["client"]
    hdr_a = {"Authorization": f"Bearer {gap_env['token_a']}"}
    hdr_b = {"Authorization": f"Bearer {gap_env['token_b']}"}

    # StartTask on completed job returns COMPLETED with W3C VC receipt artifact.
    r_start = client.post(
        "/gap/ngc/v1/StartTask",
        json={"operation": "translateDocument", "message": {"job_id": "jobs:jobA1"}},
        headers=hdr_a,
    )
    assert r_start.status_code == 200
    st = r_start.json()
    assert st["state"] == "COMPLETED"
    assert st["artifacts"][0]["name"] == "gap:execution-receipt"
    task_id = st["taskId"]

    # GetTask + cross-tenant isolation
    r_get = client.post("/gap/ngc/v1/GetTask", json={"taskId": task_id}, headers=hdr_a)
    assert r_get.status_code == 200
    assert r_get.json()["state"] == "COMPLETED"

    r_get_b = client.post("/gap/ngc/v1/GetTask", json={"taskId": task_id}, headers=hdr_b)
    assert r_get_b.status_code == 403

    # WatchTask SSE on completed task emits TaskStatus frame with receipt artifact and closes cleanly
    r_watch = client.post(
        "/gap/ngc/v1/WatchTask",
        json={"taskId": task_id, "fromSeq": 1},
        headers=hdr_a,
    )
    assert r_watch.status_code == 200
    assert r_watch.headers["content-type"].startswith("text/event-stream")
    watch_frames = _parse_sse(r_watch.text)
    assert len(watch_frames) == 1
    assert watch_frames[0]["state"] == "COMPLETED"
    assert watch_frames[0]["artifacts"][0]["name"] == "gap:execution-receipt"

    # CancelTask on queued job
    r_cancel = client.post(
        "/gap/ngc/v1/CancelTask",
        json={"taskId": "jobs:jobA4", "reason": "user canceled"},
        headers=hdr_a,
    )
    assert r_cancel.status_code == 200
    assert r_cancel.json()["state"] == "CANCELED"

    # Unallowlisted StartTask operation rejected (`M-06`)
    r_bad_op = client.post(
        "/gap/ngc/v1/StartTask",
        json={"operation": "verifyBundle", "message": {"filename": "bundle.txt"}},
        headers=hdr_a,
    )
    assert r_bad_op.status_code == 400
    assert r_bad_op.json()["code"] == "INVALID_ARGUMENT"

    # StartTask async background execution -> GetTask reaches COMPLETED with receipt artifact
    r_bg = client.post(
        "/gap/ngc/v1/StartTask",
        json={"operation": "verifyJob", "message": {"filename": "bundle.txt"}},
        headers=hdr_a,
    )
    assert r_bg.status_code == 200
    bg_tid = r_bg.json()["taskId"]
    final_bg = client.post("/gap/ngc/v1/GetTask", json={"taskId": bg_tid}, headers=hdr_a).json()
    for _ in range(10):
        if final_bg["state"] == "COMPLETED":
            break
        final_bg = client.post("/gap/ngc/v1/GetTask", json={"taskId": bg_tid}, headers=hdr_a).json()
    assert final_bg["state"] == "COMPLETED"
    assert final_bg["artifacts"][0]["name"] == "gap:execution-receipt"

    # Subscribe SSE snapshot (`max_events=1` closes stream immediately)
    r_sub = client.post(
        "/gap/ngc/v1/Subscribe",
        json={"operation": "jobs", "arguments": {"max_events": 1}},
        headers=hdr_a,
    )
    assert r_sub.status_code == 200
    assert r_sub.headers["content-type"].startswith("text/event-stream")
    sub_frames = _parse_sse(r_sub.text)
    assert len(sub_frames) == 1
    assert sub_frames[0]["payload"]["event"] == "snapshot"
    assert all(j["id"] != "jobs:jobB1" for j in sub_frames[0]["payload"]["jobs"])


# ---------------------------------------------------------------------------
# 5. AG-UI v1.0 Facade (`CMP-025`..`CMP-028`), A2A AgentCard (`CMP-020`), Status
# ---------------------------------------------------------------------------


def test_agui_sse_compaction_and_hitl_interrupt_resume(gap_env: dict[str, Any]) -> None:
    client: TestClient = gap_env["client"]
    store: InMemoryGapSurreal = gap_env["store"]
    hdr_a = {"Authorization": f"Bearer {gap_env['token_a']}"}

    # Capabilities
    r_cap = client.get("/api/gap/ag-ui/capabilities")
    assert r_cap.status_code == 200
    cap = r_cap.json()
    assert cap["version"] == "1.0"
    assert cap["interrupts"] is True
    assert "mcp" not in json.dumps(cap).lower()

    # Unauthenticated AG-UI rejected
    assert client.post("/api/gap/ag-ui", json={"threadId": "t1"}).status_code == 401

    # GAP-QL listJobs over AG-UI
    r_list = client.post(
        "/api/gap/ag-ui",
        json={
            "threadId": "th-list",
            "runId": "run-list",
            "forwardedProps": {"gapql": "{ listJobs { id status } }"},
        },
        headers=hdr_a,
    )
    assert r_list.status_code == 200
    assert r_list.headers["content-type"].startswith("text/event-stream")
    ev_list = _parse_sse(r_list.text)
    ev_types = [e["type"] for e in ev_list]
    assert ev_types[0] == "RUN_STARTED"
    assert "STEP_STARTED" in ev_types
    assert "TOOL_CALL_START" in ev_types
    assert "TOOL_CALL_ARGS" in ev_types
    assert "TOOL_CALL_END" in ev_types
    assert "TOOL_CALL_RESULT" in ev_types
    assert "STATE_SNAPSHOT" in ev_types
    assert "TEXT_MESSAGE_CONTENT" in ev_types
    assert ev_types[-1] == "RUN_FINISHED"
    assert ev_list[-1]["outcome"] == {"type": "success"}

    # Inspecting jobA1 (has pending segment 1) triggers HITL interrupt!
    r_int = client.post(
        "/api/gap/ag-ui",
        json={
            "threadId": "th-rev",
            "runId": "run-rev-1",
            "messages": [{"role": "user", "content": "Review segments for jobs:jobA1"}],
        },
        headers=hdr_a,
    )
    assert r_int.status_code == 200
    ev_int = _parse_sse(r_int.text)
    fin = ev_int[-1]
    assert fin["type"] == "RUN_FINISHED"
    assert fin["outcome"]["type"] == "interrupt"
    interrupt = fin["outcome"]["interrupts"][0]
    assert interrupt["reason"] == "segment_review_required"
    interrupt_id = interrupt["id"]
    assert interrupt["payload"]["pending_count"] == 1

    # Resume with deny -> no DB mutation
    r_deny = client.post(
        "/api/gap/ag-ui",
        json={
            "threadId": "th-rev",
            "runId": "run-rev-deny",
            "resume": [{"interruptId": interrupt_id, "status": "deny"}],
        },
        headers=hdr_a,
    )
    assert r_deny.status_code == 200
    ev_deny = _parse_sse(r_deny.text)
    assert ev_deny[-1]["outcome"] == {"type": "success"}
    assert ev_deny[-1]["result"]["status"] == "denied"
    snap_deny = next(e for e in ev_deny if e["type"] == "STATE_SNAPSHOT")
    assert snap_deny["snapshot"]["decision"] == "denied"
    seg1 = next(s for s in store.segments if s["job_id"] == "jobs:jobA1" and s["index"] == 1)
    assert seg1["status"] == "pending"

    # Resume with approve defaulting threshold to 0.85 -> 0.62 pending segment stays pending (`H-01`)
    r_appr_default = client.post(
        "/api/gap/ag-ui",
        json={
            "threadId": "th-rev",
            "runId": "run-rev-approve-default",
            "resume": [
                {
                    "interruptId": interrupt_id,
                    "status": "approve",
                    "payload": {"job_id": "jobs:jobA1"},
                }
            ],
        },
        headers=hdr_a,
    )
    assert r_appr_default.status_code == 200
    ev_appr_def = _parse_sse(r_appr_default.text)
    assert ev_appr_def[-1]["outcome"] == {"type": "success"}
    assert ev_appr_def[-1]["result"]["threshold"] == pytest.approx(0.85)
    assert ev_appr_def[-1]["result"]["approved"] == 0
    assert seg1["status"] == "pending"

    # Resume with approve + explicit threshold=0.5 -> approves pending segment cleanly + folds STATE_DELTA
    r_appr = client.post(
        "/api/gap/ag-ui",
        json={
            "threadId": "th-rev",
            "runId": "run-rev-approve",
            "resume": [
                {
                    "interruptId": interrupt_id,
                    "status": "approve",
                    "payload": {"job_id": "jobs:jobA1", "threshold": 0.5},
                }
            ],
        },
        headers=hdr_a,
    )
    assert r_appr.status_code == 200
    ev_appr = _parse_sse(r_appr.text)
    assert ev_appr[-1]["outcome"] == {"type": "success"}
    assert ev_appr[-1]["result"]["approved"] == 1
    snap_appr = next(e for e in ev_appr if e["type"] == "STATE_SNAPSHOT")
    assert snap_appr["snapshot"]["decision"] == "approved"
    assert snap_appr["snapshot"]["pendingCount"] == 0
    assert seg1["status"] == "approved"

    # AG-UI natural intents: updateSegment & verifyReceipt
    r_upd = client.post(
        "/api/gap/ag-ui",
        json={
            "threadId": "th-upd",
            "forwardedProps": {
                "gapql": 'mutation { updateSegment(job_id: "jobs:jobA1", index: 1, edited: "Reviewed text") { ok } }'
            },
        },
        headers=hdr_a,
    )
    assert r_upd.status_code == 200
    ev_upd = _parse_sse(r_upd.text)
    assert ev_upd[-1]["outcome"] == {"type": "success"}
    assert seg1["edited"] == "Reviewed text"

    r_vr = client.post(
        "/api/gap/ag-ui",
        json={
            "threadId": "th-vr",
            "messages": [{"role": "user", "content": "Verify receipt for jobs:jobA1"}],
        },
        headers=hdr_a,
    )
    assert r_vr.status_code == 200
    ev_vr = _parse_sse(r_vr.text)
    assert ev_vr[-1]["outcome"] == {"type": "success"}
    assert ev_vr[-1]["result"]["valid"] is True


def test_gap_status_schema_agent_card_and_health_wh6(gap_env: dict[str, Any]) -> None:
    client: TestClient = gap_env["client"]
    hdr_a = {"Authorization": f"Bearer {gap_env['token_a']}"}

    # Status requires auth & leaks zero secrets
    assert client.get("/api/gap/status").status_code == 401
    r_st = client.get("/api/gap/status", headers=hdr_a)
    assert r_st.status_code == 200
    st = r_st.json()
    assert st["connectorId"] == "infitrans-web"
    assert "BEGIN PUBLIC KEY" in st["publicKeyPem"]
    assert st["publicKeyJwk"]["kty"] == "OKP"
    assert gap_env["connector_secret"] not in json.dumps(st)

    # Schema endpoint
    r_sdl = client.get("/api/gap/schema.graphql")
    assert r_sdl.status_code == 200
    assert r_sdl.headers["content-type"].startswith("text/plain")
    assert "type InfiTransJob" in r_sdl.text

    # A2A AgentCard endpoints & signature verification
    for path in ("/.well-known/agent-card.json", "/api/gap/agent-card.json"):
        r_card = client.get(path)
        assert r_card.status_code == 200
        card = r_card.json()
        assert verify_agent_card_signatures(card, gap_env["pub_srv"]) is True

    # W-H6 /api/health invariance
    mock_llm = MagicMock()
    mock_llm.health_check = AsyncMock(return_value=True)
    gap_env["app"].state.llm_client = mock_llm
    r_h = client.get("/api/health")
    assert r_h.status_code == 200
    assert r_h.json() == {"status": "ok"}


# ---------------------------------------------------------------------------
# 6. W3C VC v2.0 Receipts, Worker Chain & Live Rust `gap receipt verify`
# ---------------------------------------------------------------------------


def test_receipt_endpoints_and_live_rust_cli_verify(
    gap_env: dict[str, Any], tmp_path: Path
) -> None:
    client: TestClient = gap_env["client"]
    hdr_a = {"Authorization": f"Bearer {gap_env['token_a']}"}
    hdr_b = {"Authorization": f"Bearer {gap_env['token_b']}"}

    # Unauthenticated -> 401; Cross-tenant -> 403; Pending/queued job -> 409
    assert client.get("/api/gap/receipts/jobs:jobA1").status_code == 401
    assert client.get("/api/gap/receipts/jobs:jobA1", headers=hdr_b).status_code == 403
    assert client.get("/api/gap/receipts/jobs:jobA4", headers=hdr_a).status_code == 409

    # Lazy issuance on completed job
    r_vc = client.get("/api/gap/receipts/jobs:jobA1", headers=hdr_a)
    assert r_vc.status_code == 200
    vc = r_vc.json()
    assert vc["type"] == ["VerifiableCredential", "GapExecutionReceipt"]
    assert vc["credentialSubject"]["auditSeq"] == "1"
    assert vc["credentialSubject"]["auditPrevHash"] == "0" * 64

    # Second completed job chains auditSeq=2 & auditPrevHash == jobA1's auditRecordHash
    r_vc2 = client.get("/api/gap/receipts/jobs:jobA2", headers=hdr_a)
    assert r_vc2.status_code == 200
    vc2 = r_vc2.json()
    assert vc2["credentialSubject"]["auditSeq"] == "2"
    assert vc2["credentialSubject"]["auditPrevHash"] == vc["credentialSubject"]["auditRecordHash"]

    # Verify via HTTP endpoint requires authentication + rejects file paths (`H-02`)
    assert client.post("/api/gap/receipts/verify", json={"receipt": vc2}).status_code == 401

    r_ver1 = client.post(
        "/api/gap/receipts/verify",
        json={"receipt": vc2},
        headers=hdr_a,
    )
    assert r_ver1.status_code == 200 and r_ver1.json()["valid"] is True

    pub_pem = export_ed25519_pubkey_pem(gap_env["pub_srv"]).decode("ascii")
    pub_jwk = export_ed25519_pubkey_jwk(gap_env["pub_srv"], kid="k1")
    r_ver_pem = client.post(
        "/api/gap/receipts/verify",
        json={"receipt": vc2, "pubkey_pem": pub_pem},
        headers=hdr_a,
    )
    assert r_ver_pem.status_code == 200 and r_ver_pem.json()["valid"] is True
    r_ver_jwk = client.post(
        "/api/gap/receipts/verify",
        json={"receipt": vc2, "pubkey_jwk": pub_jwk},
        headers=hdr_a,
    )
    assert r_ver_jwk.status_code == 200 and r_ver_jwk.json()["valid"] is True

    tampered = copy.deepcopy(vc2)
    tampered["credentialSubject"]["decision"] = "DENY"
    r_bad = client.post(
        "/api/gap/receipts/verify",
        json={"receipt": tampered},
        headers=hdr_a,
    )
    assert r_bad.status_code == 200 and r_bad.json()["valid"] is False

    # Cross-language verification with compiled Rust `gap receipt verify`
    pub_path = tmp_path / "server.pub.pem"
    pub_path.write_text(pub_pem, encoding="utf-8")
    # Passing local file path to verify endpoint must fail (`allow_file_path=False`, H-02)
    r_lfi = client.post(
        "/api/gap/receipts/verify",
        json={"receipt": vc2, "pubkey": str(pub_path)},
        headers=hdr_a,
    )
    assert r_lfi.status_code == 400
    _require_gap_bin()
    vc_path = tmp_path / "jobA2.receipt.json"
    vc_path.write_text(json.dumps(vc2, indent=2), encoding="utf-8")
    tampered_path = tmp_path / "jobA2.tampered.json"
    tampered_path.write_text(json.dumps(tampered, indent=2), encoding="utf-8")

    proc_ok = subprocess.run(
        [
            str(GAP_CLI_BIN),
            "receipt",
            "verify",
            str(vc_path),
            "--pubkey",
            str(pub_path),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_ok.returncode == 0, f"stdout={proc_ok.stdout} stderr={proc_ok.stderr}"
    assert json.loads(proc_ok.stdout)["valid"] is True

    proc_fail = subprocess.run(
        [
            str(GAP_CLI_BIN),
            "receipt",
            "verify",
            str(tampered_path),
            "--pubkey",
            str(pub_path),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_fail.returncode != 0


async def test_worker_pipeline_receipt_chain_and_nonfatal_error(
    gap_env: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import event_bus as eb
    from app import worker as worker_mod
    from app.agent import orchestrator as orch_mod
    from app.llm import factory, model_router as mr

    store: InMemoryGapSurreal = gap_env["store"]
    monkeypatch.setattr(settings, "TEMP_DIR", str(tmp_path))
    monkeypatch.setattr(worker_mod.settings, "TEMP_DIR", str(tmp_path))

    fake_client = MagicMock()
    fake_client.close = AsyncMock()
    monkeypatch.setattr(factory, "create_llm_client", lambda **kw: fake_client)
    monkeypatch.setattr(mr.model_router, "resolve", lambda **kw: "gemma4:12b")

    def _fake_download(bucket: str, obj: str, dst: str) -> None:
        Path(dst).write_bytes(b"src")

    def _fake_upload(bucket: str, obj: str, src: str) -> str:
        return f"s3://{bucket}/{obj}"

    monkeypatch.setattr(storage_mod.storage, "parse_s3_uri", lambda uri: ("uploads", "doc.txt"))
    monkeypatch.setattr(storage_mod.storage, "download_file", _fake_download)
    monkeypatch.setattr(storage_mod.storage, "upload_file", _fake_upload)

    published: list[Any] = []

    async def _cap_publish(ev: Any) -> None:
        published.append(ev)

    monkeypatch.setattr(eb.event_bus, "publish", _cap_publish)

    class _FakeOrch:
        def __init__(self, **_kw: Any) -> None:
            pass

        async def translate_file(self, **kw: Any) -> dict[str, Any]:
            Path(kw["output_path"]).write_bytes(b"translated")
            return {
                "status": "completed",
                "output_path": kw["output_path"],
                "segments_count": 3,
                "duration_seconds": 0.4,
            }

    monkeypatch.setattr(orch_mod, "Orchestrator", _FakeOrch)

    pool = WorkerPool(max_workers=1)
    job = JobItem(
        app=gap_env["app"],
        job_id="jobs:jobA1",
        file_path="s3://uploads/doc.txt",
        file_type="txt",
        filename="doc.txt",
        source_lang="ja",
        target_lang="vi",
        owner_id=TEST_USER_A["id"],
    )
    await pool._run_pipeline(job)

    assert len(store.receipts) == 1
    assert verify_execution_receipt(store.receipts[0]["receipt"], gap_env["pub_srv"]).valid is True
    completed_events = [e for e in published if e.event_type == "completed"]
    assert completed_events and completed_events[0].data.get("gap_receipt_id") == store.receipts[0]["receipt_id"]

    # Non-fatal fallback: even if receipt DB write raises, pipeline still completes cleanly.
    store.raise_on_receipt_create = True
    published.clear()
    await pool._run_pipeline(job)
    assert any(e.event_type == "completed" for e in published)


# ---------------------------------------------------------------------------
# 7. Production Config Validation & Zero-MCP Audit
# ---------------------------------------------------------------------------


def test_prod_config_validate_checks_gap_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.delenv("GAP_REQUIRE_APPROVAL", raising=False)
    monkeypatch.setenv("SECRET_KEY", "prod-jwt-signing-secret-key-at-least-32-chars")
    monkeypatch.setenv("MINIO_ACCESS_KEY", "prodminio")
    monkeypatch.setenv("MINIO_SECRET_KEY", "prodminiosecret123")
    monkeypatch.setenv("SURREALDB_USER", "prodadmin")
    monkeypatch.setenv("SURREALDB_PASS", "prodpassword")
    monkeypatch.setenv("CORS_ORIGINS", "https://infitrans.example.com")
    monkeypatch.delenv("GAP_APPROVAL_PUBKEY", raising=False)

    monkeypatch.setenv("GAP_CONNECTOR_AUTH_SECRET", "short-secret")
    monkeypatch.delenv("GAP_RECEIPT_SIGNING_KEY", raising=False)
    s_bad = Settings()
    assert s_bad.GAP_REQUIRE_APPROVAL is True
    problems_bad = s_bad.validate()
    assert any("GAP_CONNECTOR_AUTH_SECRET" in p for p in problems_bad)
    assert any("GAP_APPROVAL_PUBKEY" in p for p in problems_bad)
    assert any("GAP_RECEIPT_SIGNING_KEY" in p for p in problems_bad)

    _, pub_apr = generate_ed25519_keypair(backend="pure_python")
    priv_rec, _ = generate_ed25519_keypair(backend="pure_python")
    monkeypatch.setenv(
        "GAP_CONNECTOR_AUTH_SECRET",
        "very-strong-production-gap-connector-secret-64-chars-abcdef123456",
    )
    monkeypatch.setenv(
        "GAP_APPROVAL_PUBKEY",
        export_ed25519_pubkey_pem(pub_apr).decode("ascii"),
    )
    monkeypatch.setenv("GAP_RECEIPT_SIGNING_KEY", priv_rec.hex())
    assert Settings().validate() == []

    monkeypatch.setenv("APP_ENV", "development")
    assert Settings().GAP_REQUIRE_APPROVAL is False


def test_zero_forbidden_protocol_refs_in_backend_app() -> None:
    backend_app_dir = Path(__file__).resolve().parents[1] / "app"
    forbidden = "m" + "cp"
    for py_file in backend_app_dir.rglob("*.py"):
        text = py_file.read_text(encoding="utf-8").lower()
        assert forbidden not in text, f"Forbidden token {forbidden!r} found in {py_file}"


# ---------------------------------------------------------------------------
# 8. Wave R2 Security & Reliability Regressions (`H-01`..`H-09`, `M-01`..`M-06`, `L-01`)
# ---------------------------------------------------------------------------


def test_r2_h01_scope_enforcement_api_keys_and_agui_resume(
    gap_env: dict[str, Any], tmp_path: Path
) -> None:
    client: TestClient = gap_env["client"]
    hdr_read = {"X-API-Key": gap_env["api_key_read_a"]}
    hdr_trans = {"X-API-Key": gap_env["api_key_a"]}
    hdr_jwt = {"Authorization": f"Bearer {gap_env['token_a']}"}

    # Read-only API keys must be rejected with 403 on all translate mutation operations
    assert client.post(
        "/graphql",
        json={"query": 'mutation { updateSegment(jobId: "jobs:jobA1", index: 0, translated: "x") { index } }'},
        headers=hdr_read,
    ).status_code == 403
    assert client.post(
        "/graphql",
        json={"query": 'mutation { approveAllSegments(jobId: "jobs:jobA1") { ok approved } }'},
        headers=hdr_read,
    ).status_code == 403
    assert client.post(
        "/api/jobs/jobs:jobA1/segments/reconstruct",
        headers=hdr_read,
    ).status_code == 403
    assert client.post(
        "/graphql",
        json={"query": 'mutation { retryJob(jobId: "jobs:jobA1") { id status } }'},
        headers=hdr_read,
    ).status_code == 403
    assert client.post(
        "/graphql",
        json={"query": 'mutation { deleteJob(jobId: "jobs:jobA1") { ok deleted } }'},
        headers=hdr_read,
    ).status_code == 403
    assert client.post(
        "/api/upload",
        files={"file": ("hello.txt", io.BytesIO(b"hello world"), "text/plain")},
        headers=hdr_read,
    ).status_code == 403
    xliff_xml = b'<?xml version="1.0"?><xliff version="1.2"><file original="a.txt" source-language="ja" target-language="vi"><body></body></file></xliff>'
    assert client.post(
        "/api/import-xliff",
        files={
            "xliff_file": ("r.xlf", io.BytesIO(xliff_xml), "application/xml"),
            "original_file": ("a.txt", io.BytesIO(b"hi"), "text/plain"),
        },
        headers=hdr_read,
    ).status_code == 403
    assert client.post(
        "/api/jobs/jobs:jobA1/xliff",
        files={"file": ("r.xlf", io.BytesIO(xliff_xml), "application/xml")},
        headers=hdr_read,
    ).status_code == 403

    # API key management via GraphQL rejects API keys for list/revoke and rejects non-admin admin-scoped key creation
    assert client.post(
        "/graphql",
        json={"query": "{ apiKeys { id name } }"},
        headers=hdr_trans,
    ).status_code == 403
    assert client.post(
        "/graphql",
        json={"query": 'mutation { revokeApiKey(keyId: "api_key:a1") { ok deleted } }'},
        headers=hdr_trans,
    ).status_code == 403
    r_adm_key = client.post(
        "/graphql",
        json={"query": 'mutation { createApiKey(name: "escalate", scope: "admin") { id scope } }'},
        headers=hdr_jwt,
    )
    assert r_adm_key.status_code == 403

    # Regular admin/superadmin JWT can create admin-scoped key & list/revoke keys
    gap_env["store"].users["user:admin1"] = {
        **TEST_USER_A,
        "id": "user:admin1",
        "username": "admin1",
        "role": "admin",
    }
    admin_tok = create_access_token(
        data={"sub": "admin1", "uid": "user:admin1", "role": "admin"},
        expires_delta=timedelta(hours=1),
    )
    r_ok_adm = client.post(
        "/graphql",
        json={"query": 'mutation { createApiKey(name: "ops-admin", scope: "admin") { id scope } }'},
        headers={"Authorization": f"Bearer {admin_tok}"},
    )
    assert r_ok_adm.status_code == 200
    assert r_ok_adm.json()["data"]["createApiKey"]["scope"] == "admin"
    assert client.post(
        "/graphql",
        json={"query": "{ apiKeys { id name } }"},
        headers=hdr_jwt,
    ).status_code == 200
    assert client.post(
        "/graphql",
        json={"query": 'mutation { revokeApiKey(keyId: "api_key:a1") { ok deleted } }'},
        headers=hdr_jwt,
    ).status_code == 200

    # AG-UI read-only API key rejected on resume approve / approveHighSegments / updateSegment
    for body in (
        {
            "threadId": "th-s1",
            "resume": [
                {"interruptId": "seg_review:jobA1", "status": "approve", "payload": {"job_id": "jobs:jobA1"}}
            ],
        },
        {
            "threadId": "th-s2",
            "forwardedProps": {"gapql": 'mutation { approveHighSegments(job_id: "jobs:jobA1") { approved_count } }'},
        },
        {
            "threadId": "th-s3",
            "forwardedProps": {"gapql": 'mutation { updateSegment(job_id: "jobs:jobA1", index: 0, edited: "x") { ok } }'},
        },
    ):
        resp = client.post("/api/gap/ag-ui", json=body, headers=hdr_read)
        assert resp.status_code == 200
        evs = _parse_sse(resp.text)
        assert evs[-1]["type"] == "RUN_ERROR"
        assert evs[-1]["code"] == "GAP_FORBIDDEN"

    # AG-UI resume invalid threshold/index and unsupported status return RUN_ERROR GAP_VALIDATION_ERROR
    for bad_resume in (
        [{"interruptId": "seg_review:jobA1", "status": "approve", "payload": {"job_id": "jobs:jobA1", "threshold": "not-a-float"}}],
        [{"interruptId": "seg_review:jobA1", "status": "approve", "payload": {"job_id": "jobs:jobA1", "threshold": 1.5}}],
        [{"interruptId": "seg_review:jobA1", "status": "approve", "payload": {"job_id": "jobs:jobA1", "index": "abc", "edited": "x"}}],
        [{"interruptId": "seg_review:jobA1", "status": "maybe", "payload": {"job_id": "jobs:jobA1"}}],
    ):
        resp = client.post(
            "/api/gap/ag-ui",
            json={"threadId": "th-bad", "resume": bad_resume},
            headers=hdr_jwt,
        )
        assert resp.status_code == 200
        evs = _parse_sse(resp.text)
        assert evs[-1]["type"] == "RUN_ERROR"
        assert evs[-1]["code"] == "GAP_VALIDATION_ERROR"


def test_r2_h03_fail_closed_key_separation_replay_guard_and_start_task(
    gap_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    client: TestClient = gap_env["client"]
    hdr_a = {"Authorization": f"Bearer {gap_env['token_a']}"}
    priv_apr: bytes = gap_env["priv_apr"]
    priv_srv: bytes = gap_env["priv_srv"]

    # 1. ApprovalReplayGuard rejects reusing approval_id with a different idempotencyKey
    del_args = {"job_id": "jobs:jobA3"}
    proof = sign_approval_proof_v2(
        priv_apr,
        tenant_id=TEST_USER_A["id"],
        target_branch="infitrans-web",
        approval_id="apr-replay-once",
        decided_by="human:sha256:admin001",
        operation="deleteJob",
        args=del_args,
        idempotency_key="idem-replay-1",
    )
    r_ok = client.post(
        "/gap/ngc/v1/Mutate",
        json={"ctx": {"idempotencyKey": "idem-replay-1"}, "operation": "deleteJob", "arguments": del_args, "approval": proof},
        headers=hdr_a,
    )
    assert r_ok.status_code == 200
    # Same approval_id re-signed payload attempt with same approval_id & different idempotencyKey -> 403
    proof_diff_idem = sign_approval_proof_v2(
        priv_apr,
        tenant_id=TEST_USER_A["id"],
        target_branch="infitrans-web",
        approval_id="apr-replay-once",
        decided_by="human:sha256:admin001",
        operation="deleteJob",
        args={"job_id": "jobs:jobA4"},
        idempotency_key="idem-replay-2",
    )
    r_rep = client.post(
        "/gap/ngc/v1/Mutate",
        json={"ctx": {"idempotencyKey": "idem-replay-2"}, "operation": "deleteJob", "arguments": {"job_id": "jobs:jobA4"}, "approval": proof_diff_idem},
        headers=hdr_a,
    )
    assert r_rep.status_code == 403
    assert "jobs:jobA4" in gap_env["store"].jobs

    # 2. Key separation: unset GAP_APPROVAL_PUBKEY must NOT fall back to receipt key
    monkeypatch.setattr(settings, "GAP_APPROVAL_PUBKEY", "")
    srv_proof = sign_approval_proof_v2(
        priv_srv,
        tenant_id=TEST_USER_A["id"],
        target_branch="infitrans-web",
        approval_id="apr-srv-fallback-test",
        decided_by="human:sha256:admin001",
        operation="deleteJob",
        args={"job_id": "jobs:jobA4"},
        idempotency_key="idem-srv-fallback",
    )
    r_nofb = client.post(
        "/gap/ngc/v1/Mutate",
        json={"ctx": {"idempotencyKey": "idem-srv-fallback"}, "operation": "deleteJob", "arguments": {"job_id": "jobs:jobA4"}, "approval": srv_proof},
        headers=hdr_a,
    )
    assert r_nofb.status_code == 403
    assert "GAP_APPROVAL_PUBKEY" in r_nofb.json()["message"]

    # 3. StartTask destructive op requires ApprovalProof even with GAP_REQUIRE_APPROVAL=False
    monkeypatch.setattr(
        settings,
        "GAP_APPROVAL_PUBKEY",
        export_ed25519_pubkey_pem(gap_env["pub_apr"]).decode("ascii"),
    )
    r_st_no = client.post(
        "/gap/ngc/v1/StartTask",
        json={"ctx": {"idempotencyKey": "idem-st-del"}, "operation": "deleteJob", "message": {"job_id": "jobs:jobA4"}},
        headers=hdr_a,
    )
    assert r_st_no.status_code == 403

    # 4. GAP_REQUIRE_APPROVAL=True enforces proof on Mutate updateSegment and StartTask translateDocument
    monkeypatch.setattr(settings, "GAP_REQUIRE_APPROVAL", True)
    r_req_mut = client.post(
        "/gap/ngc/v1/Mutate",
        json={"ctx": {"idempotencyKey": "idem-req-1"}, "operation": "updateSegment", "arguments": {"job_id": "jobs:jobA1", "index": 0, "edited": "Blocked"}},
        headers=hdr_a,
    )
    assert r_req_mut.status_code == 403
    r_req_st = client.post(
        "/gap/ngc/v1/StartTask",
        json={"ctx": {"idempotencyKey": "idem-req-st-1"}, "operation": "translateDocument", "message": {"job_id": "jobs:jobA1"}},
        headers=hdr_a,
    )
    assert r_req_st.status_code == 403

    st_args = {"job_id": "jobs:jobA1"}
    st_proof = sign_approval_proof_v2(
        priv_apr,
        tenant_id=TEST_USER_A["id"],
        target_branch="infitrans-web",
        approval_id="apr-req-st-1",
        decided_by="human:sha256:admin001",
        operation="translateDocument",
        args=st_args,
        idempotency_key="idem-req-st-1",
    )
    r_req_st_ok = client.post(
        "/gap/ngc/v1/StartTask",
        json={"ctx": {"idempotencyKey": "idem-req-st-1"}, "operation": "translateDocument", "message": st_args, "approval": st_proof},
        headers=hdr_a,
    )
    assert r_req_st_ok.status_code == 200


def test_r2_h08_h09_bearer_connector_auth_and_retry_parity(gap_env: dict[str, Any]) -> None:
    client: TestClient = gap_env["client"]
    hdr_bearer_conn = {"Authorization": f"Bearer {gap_env['connector_secret']}"}
    hdr_a = {"Authorization": f"Bearer {gap_env['token_a']}"}

    # H-08: Authorization: Bearer <GAP_CONNECTOR_AUTH_SECRET> authenticates as connector_secret
    r_q = client.post(
        "/gap/ngc/v1/Query",
        json={"ctx": {"tenantId": TEST_USER_A["id"]}, "operation": "listJobs"},
        headers=hdr_bearer_conn,
    )
    assert r_q.status_code == 200
    rows = _parse_ndjson(r_q.text)[0]["rows"]["rows"]
    assert all(r["id"] != "jobs:jobB1" for r in rows)

    # H-09: missing source file in storage fails with FAILED_PRECONDITION BEFORE deleting segments
    gap_env["storage"].object_exists.return_value = False
    before_segs = len([s for s in gap_env["store"].segments if s["job_id"] == "jobs:jobA2"])
    r_miss = client.post(
        "/gap/ngc/v1/Mutate",
        json={"operation": "retryJob", "arguments": {"job_id": "jobs:jobA2"}},
        headers=hdr_a,
    )
    assert r_miss.status_code == 412
    assert r_miss.json()["code"] == "FAILED_PRECONDITION"
    after_segs = len([s for s in gap_env["store"].segments if s["job_id"] == "jobs:jobA2"])
    assert after_segs == before_segs
    gap_env["storage"].object_exists.return_value = True

    # CRITICAL-03: connector_secret WITHOUT ApprovalProof must fail closed with 403 PERMISSION_DENIED
    r_conn_no_proof = client.post(
        "/gap/ngc/v1/Mutate",
        json={"ctx": {"tenantId": TEST_USER_A["id"]}, "operation": "retryJob", "arguments": {"job_id": "jobs:jobA2"}},
        headers=hdr_bearer_conn,
    )
    assert r_conn_no_proof.status_code == 403
    assert r_conn_no_proof.json()["code"] == "PERMISSION_DENIED"

    # H-09: Over-quota retry via connector_secret + verified ApprovalProof loads user from DB and returns 429 RESOURCE_EXHAUSTED
    gap_env["store"].users[TEST_USER_A["id"]]["pages_used_month"] = 5000
    gap_env["store"].users[TEST_USER_A["id"]]["usage_reset_date"] = (
        datetime.now(timezone.utc) + timedelta(days=10)
    ).isoformat()
    retry_args = {"job_id": "jobs:jobA2"}
    retry_proof = sign_approval_proof_v2(
        gap_env["priv_apr"],
        tenant_id=TEST_USER_A["id"],
        target_branch="infitrans-web",
        approval_id="apr-conn-retry-1",
        decided_by="human:sha256:admin001",
        operation="retryJob",
        args=retry_args,
        idempotency_key="idem-conn-retry-1",
    )
    r_quota = client.post(
        "/gap/ngc/v1/Mutate",
        json={
            "ctx": {"tenantId": TEST_USER_A["id"], "idempotencyKey": "idem-conn-retry-1"},
            "operation": "retryJob",
            "arguments": retry_args,
            "approval": retry_proof,
        },
        headers=hdr_bearer_conn,
    )
    assert r_quota.status_code == 429
    assert r_quota.json()["code"] == "RESOURCE_EXHAUSTED"
    assert r_quota.json()["retryable"] is True

    # H-09: Rate limit exceeded on upload_limiter -> 429 RESOURCE_EXHAUSTED
    gap_env["store"].users[TEST_USER_A["id"]]["pages_used_month"] = 1
    with patch.object(gap_ngc.upload_limiter, "check", return_value=(False, 2.5)):
        r_rl = client.post(
            "/gap/ngc/v1/Mutate",
            json={"operation": "retryJob", "arguments": {"job_id": "jobs:jobA2"}},
            headers=hdr_a,
        )
    assert r_rl.status_code == 429
    assert r_rl.json()["code"] == "RESOURCE_EXHAUSTED"


async def test_r2_m01_m02_m03_m04_m05_m06_l01_and_nacl_backend(
    gap_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib.util

    expected_backend = "nacl" if importlib.util.find_spec("nacl") else "cryptography"
    assert active_ed25519_backend() == expected_backend

    client: TestClient = gap_env["client"]
    store: InMemoryGapSurreal = gap_env["store"]
    hdr_a = {"Authorization": f"Bearer {gap_env['token_a']}"}

    # M-01: Secret patterns scrubbed in NGC Query and AG-UI outputs
    store.jobs["jobs:jobA1"]["error_message"] = "leaked token sk-secret1234567890abcdef and " + gap_env["connector_secret"]
    r_scrub = client.post(
        "/gap/ngc/v1/Query",
        json={"operation": "getJob", "arguments": {"job_id": "jobs:jobA1"}},
        headers=hdr_a,
    )
    assert r_scrub.status_code == 200
    assert "sk-secret1234567890abcdef" not in r_scrub.text
    assert gap_env["connector_secret"] not in r_scrub.text

    # M-03: GraphQL jobs supports ids, limit, offset; GraphQL languages serves canonical dict
    r_jobs_pg = client.post(
        "/graphql",
        json={"query": '{ jobs(ids: ["jobs:jobA1", "jobs:jobA3"], limit: 1, offset: 1) { id status } }'},
        headers=hdr_a,
    )
    assert r_jobs_pg.status_code == 200
    jobs_pg = r_jobs_pg.json()["data"]["jobs"]
    assert len(jobs_pg) == 1
    assert jobs_pg[0]["id"] in ("jobs:jobA1", "jobs:jobA3")

    r_langs = client.post("/graphql", json={"query": "{ languages }"})
    assert r_langs.status_code == 200
    langs_body = r_langs.json()["data"]["languages"]
    assert isinstance(langs_body, dict) and "languages" in langs_body and "current" in langs_body

    # M-02: Concurrent issue_and_persist_job_receipt serializes audit_seq cleanly
    results = await asyncio.gather(
        gap_ngc.issue_and_persist_job_receipt(
            job_id="jobs:c1", filename="c1.txt", file_type="txt",
            source_lang="ja", target_lang="vi", domain="general", owner_id=TEST_USER_A["id"],
        ),
        gap_ngc.issue_and_persist_job_receipt(
            job_id="jobs:c2", filename="c2.txt", file_type="txt",
            source_lang="ja", target_lang="vi", domain="general", owner_id=TEST_USER_A["id"],
        ),
        gap_ngc.issue_and_persist_job_receipt(
            job_id="jobs:c3", filename="c3.txt", file_type="txt",
            source_lang="ja", target_lang="vi", domain="general", owner_id=TEST_USER_A["id"],
        ),
    )
    seqs = sorted(int(r["credentialSubject"]["auditSeq"]) for r in results)
    assert seqs == [1, 2, 3]

    # M-04: GraphQL deleteJob and adminDeleteJob clean execution_receipts too
    await gap_ngc.issue_and_persist_job_receipt(
        job_id="jobs:jobA1", filename="spec_a1.docx", file_type="docx",
        source_lang="ja", target_lang="vi", domain="it", owner_id=TEST_USER_A["id"],
    )
    assert any(r.get("job_id") == "jobs:jobA1" for r in store.receipts)
    r_del_rest = client.post(
        "/graphql",
        json={"query": 'mutation { deleteJob(jobId: "jobs:jobA1") { ok deleted } }'},
        headers=hdr_a,
    )
    assert r_del_rest.status_code == 200
    assert not any(r.get("job_id") == "jobs:jobA1" for r in store.receipts)

    await gap_ngc.issue_and_persist_job_receipt(
        job_id="jobs:jobA2", filename="manual_a2.xlsx", file_type="xlsx",
        source_lang="ja", target_lang="vi", domain="it", owner_id=TEST_USER_A["id"],
    )
    assert any(r.get("job_id") == "jobs:jobA2" for r in store.receipts)
    store.users["user:sa1"] = {
        **TEST_USER_A,
        "id": "user:sa1",
        "username": "sa1",
        "role": "superadmin",
    }
    sa_tok = create_access_token(
        data={"sub": "sa1", "uid": "user:sa1", "role": "superadmin"},
        expires_delta=timedelta(hours=1),
    )
    r_del_adm = client.post(
        "/graphql",
        json={"query": 'mutation { adminDeleteJob(jobId: "jobs:jobA2") { ok deleted } }'},
        headers={"Authorization": f"Bearer {sa_tok}"},
    )
    assert r_del_adm.status_code == 200
    assert not any(r.get("job_id") == "jobs:jobA2" for r in store.receipts)

    # M-05: WatchTask and Subscribe emit DEADLINE_EXCEEDED error event on timeout
    short_deadline_ms = int(time.time() * 1000) + 150
    r_watch_to = client.post(
        "/gap/ngc/v1/WatchTask",
        json={"ctx": {"deadlineUnixMs": short_deadline_ms}, "taskId": "jobs:jobA4"},
        headers=hdr_a,
    )
    assert r_watch_to.status_code == 200
    assert "event: error" in r_watch_to.text
    assert "DEADLINE_EXCEEDED" in r_watch_to.text

    short_sub_deadline_ms = int(time.time() * 1000) + 150
    r_sub_to = client.post(
        "/gap/ngc/v1/Subscribe",
        json={"ctx": {"deadlineUnixMs": short_sub_deadline_ms}, "operation": "jobs"},
        headers=hdr_a,
    )
    assert r_sub_to.status_code == 200
    assert "event: error" in r_sub_to.text
    assert "DEADLINE_EXCEEDED" in r_sub_to.text

    # M-06: StartTask task store bounded at 512 entries
    for idx in range(515):
        gap_ngc._store_task_bounded(
            gap_ngc._get_task_store(gap_env["app"]),
            gap_ngc._NgcTaskRecord(
                task_id=f"task_cap_{idx}",
                owner_id=TEST_USER_A["id"],
                operation="trackJob",
                state="COMPLETED" if idx % 2 == 0 else "WORKING",
            ),
        )
    assert len(gap_ngc._get_task_store(gap_env["app"])) == 512

    # L-01: AG-UI unrecognized explicit gapql rejects with RUN_ERROR INVALID_ARGUMENT
    r_bad_ql = client.post(
        "/api/gap/ag-ui",
        json={
            "threadId": "th-bad-ql",
            "forwardedProps": {"gapql": "{ totallyUnknownOp { id } }"},
        },
        headers=hdr_a,
    )
    assert r_bad_ql.status_code == 200
    ev_bad_ql = _parse_sse(r_bad_ql.text)
    assert ev_bad_ql[-1]["type"] == "RUN_ERROR"
    assert ev_bad_ql[-1]["code"] == "INVALID_ARGUMENT"


# ---------------------------------------------------------------------------
# 9. Wave R4 Final Auth & Role Scope Hardening (`NF-01`, `NF-02`, `NF-05`)
# ---------------------------------------------------------------------------


def test_r4_nf01_nf02_nf05_auth_and_role_scope_guards(gap_env: dict[str, Any]) -> None:
    client: TestClient = gap_env["client"]
    store: InMemoryGapSurreal = gap_env["store"]
    now_iso = datetime.now(timezone.utc).isoformat()

    # NF-05: Disabled user's active API key must be rejected with 401
    store.users[TEST_USER_A["id"]]["is_active"] = False
    try:
        r_dis_me = client.post(
            "/graphql",
            json={"query": "{ me { id username } }"},
            headers={"X-API-Key": gap_env["api_key_a"]},
        )
        assert r_dis_me.status_code == 401
        assert "disabled" in r_dis_me.json()["errors"][0]["message"].lower()

        r_dis_ngc = client.post(
            "/gap/ngc/v1/Query",
            json={"operation": "listJobs"},
            headers={"X-API-Key": gap_env["api_key_a"]},
        )
        assert r_dis_ngc.status_code == 401
    finally:
        store.users[TEST_USER_A["id"]]["is_active"] = True

    # NF-01: Superadmin API key with `read` / `translate` scope blocked (403) on admin ops,
    # whereas `admin`-scoped superadmin API key succeeds cleanly.
    sa_uid = "user:sa_r4"
    store.users[sa_uid] = {
        **TEST_USER_A,
        "id": sa_uid,
        "username": "sa_r4",
        "role": "superadmin",
        "is_active": True,
    }
    sa_keys: dict[str, str] = {}
    for scope in ("read", "translate", "admin"):
        raw = f"itk_{scope}_sa_r4_test_secret_0001"
        sa_keys[scope] = raw
        store.api_keys[f"api_key:sa_r4_{scope}"] = {
            "id": f"api_key:sa_r4_{scope}",
            "name": f"sa-{scope}",
            "key_prefix": raw[:16],
            "owner_id": sa_uid,
            "key_hash": hash_api_key(raw),
            "scope": scope,
            "requests_count": 0,
            "requests_limit": None,
            "is_active": True,
            "created_at": now_iso,
        }

    for restricted_scope in ("read", "translate"):
        hdr = {"X-API-Key": sa_keys[restricted_scope]}
        assert (
            client.post("/graphql", json={"query": "{ adminStats }"}, headers=hdr).status_code
            == 403
        )
        assert (
            client.post(
                "/graphql",
                json={"query": f'mutation {{ adminUpdateUser(userId: "{TEST_USER_A["id"]}", plan: "pro") {{ id plan }} }}'},
                headers=hdr,
            ).status_code
            == 403
        )
        assert (
            client.post("/graphql", json={"query": "{ modelRoutes }"}, headers=hdr).status_code
            == 403
        )

    with patch(
        "app.routes.admin._get_storage_stats",
        return_value={"uploads_bytes": 0, "outputs_bytes": 0, "total_bytes": 0},
    ):
        hdr_adm = {"X-API-Key": sa_keys["admin"]}
        assert (
            client.post("/graphql", json={"query": "{ adminStats }"}, headers=hdr_adm).status_code
            == 200
        )
        assert (
            client.post("/graphql", json={"query": "{ modelRoutes }"}, headers=hdr_adm).status_code
            == 200
        )

    # NF-02: API keys (even `admin`-scoped) rejected with 403 on JWT-only account/billing mutations
    for hdr in (
        {"X-API-Key": gap_env["api_key_a"]},
        {"X-API-Key": sa_keys["admin"]},
    ):
        assert (
            client.post(
                "/graphql",
                json={
                    "query": 'mutation { walletLink(walletAddress: "11111111111111111111111111111111", signature: "sig", message: "", nonce: "nonce") { id } }'
                },
                headers=hdr,
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/graphql",
                json={"query": 'mutation { updateProfile(username: "renamed") { id username } }'},
                headers=hdr,
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/graphql",
                json={"query": "mutation { logout { ok message } }"},
                headers=hdr,
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/graphql",
                json={"query": 'mutation { createPayment(plan: "pro") { reference } }'},
                headers=hdr,
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/graphql",
                json={
                    "query": 'mutation { confirmPayment(paymentId: "ref_1", txSignature: "tx_1") { id status } }'
                },
                headers=hdr,
            ).status_code
            == 403
        )


def test_ngc_r2_m4_job_fields_and_retry_preserves_overrides(
    gap_env: dict[str, Any],
) -> None:
    """R2-M4: NGC SDL, getJob/listJobs, and retryJob expose & preserve all 5 persisted fields."""
    client: TestClient = gap_env["client"]
    store: InMemoryGapSurreal = gap_env["store"]
    pool = gap_env["pool"]
    hdr_a = {"Authorization": f"Bearer {gap_env['token_a']}"}

    # 1. Describe SDL exposes all 5 fields on InfiTransJob & Mutation.retryJob
    r_desc = client.post("/gap/ngc/v1/Describe", json={}, headers=hdr_a)
    assert r_desc.status_code == 200
    sdl = r_desc.json()["description"]["schemaSdl"]
    for field in (
        "model: String",
        "vision_model: String",
        "vision_lane: String",
        "layout_mode: String",
        "translate_embedded_images: Boolean",
    ):
        assert field in sdl, f"Missing '{field}' in NGC INFITRANS_SCHEMA_SDL"

    # Seed persisted overrides on jobs:jobA2 (failed job owned by alice)
    store.jobs["jobs:jobA2"].update(
        {
            "model": "gemma4:e4b",
            "vision_model": "gemma4:31b-cloud",
            "vision_lane": "measure",
            "layout_mode": "strict",
            "translate_embedded_images": True,
        }
    )

    # 2. Query getJob and listJobs return all 5 fields
    r_get = client.post(
        "/gap/ngc/v1/Query",
        json={"operation": "getJob", "arguments": {"job_id": "jobs:jobA2"}},
        headers=hdr_a,
    )
    assert r_get.status_code == 200
    get_rows = _parse_ndjson(r_get.text)[0]["rows"]["rows"]
    assert len(get_rows) == 1
    row = get_rows[0]
    assert row["model"] == "gemma4:e4b"
    assert row["vision_model"] == "gemma4:31b-cloud"
    assert row["vision_lane"] == "measure"
    assert row["layout_mode"] == "strict"
    assert row["translate_embedded_images"] is True

    r_list = client.post(
        "/gap/ngc/v1/Query",
        json={"operation": "listJobs", "arguments": {}},
        headers=hdr_a,
    )
    assert r_list.status_code == 200
    list_rows = _parse_ndjson(r_list.text)[0]["rows"]["rows"]
    row_a2 = next(r for r in list_rows if r["id"] == "jobs:jobA2")
    assert row_a2["model"] == "gemma4:e4b"
    assert row_a2["vision_model"] == "gemma4:31b-cloud"
    assert row_a2["vision_lane"] == "measure"
    assert row_a2["layout_mode"] == "strict"
    assert row_a2["translate_embedded_images"] is True

    # 3. Mutate retryJob without override arguments preserves all 5 persisted fields on JobItem
    pool.submit.reset_mock()
    r_retry = client.post(
        "/gap/ngc/v1/Mutate",
        json={"operation": "retryJob", "arguments": {"job_id": "jobs:jobA2"}},
        headers=hdr_a,
    )
    assert r_retry.status_code == 200, r_retry.text
    assert r_retry.json()["result"]["status"] == "queued"
    pool.submit.assert_awaited_once()
    submitted = pool.submit.await_args.args[0]
    assert submitted.model == "gemma4:e4b"
    assert submitted.vision_model == "gemma4:31b-cloud"
    assert submitted.vision_lane == "measure"
    assert submitted.layout_mode == "strict"
    assert submitted.translate_embedded_images is True

    # 4. Mutate retryJob with explicit overrides validates, persists, and forwards them
    store.jobs["jobs:jobA2"]["status"] = "failed"
    pool.submit.reset_mock()
    r_bad = client.post(
        "/gap/ngc/v1/Mutate",
        json={
            "operation": "retryJob",
            "arguments": {"job_id": "jobs:jobA2", "layout_mode": "invalid_mode"},
        },
        headers=hdr_a,
    )
    assert r_bad.status_code == 400
    assert r_bad.json()["code"] == "INVALID_ARGUMENT"

    r_retry2 = client.post(
        "/gap/ngc/v1/Mutate",
        json={
            "operation": "retryJob",
            "arguments": {
                "job_id": "jobs:jobA2",
                "model": "gemma4:31b-cloud",
                "vision_lane": "regenerate",
                "layout_mode": "reflow",
                "translate_embedded_images": False,
            },
        },
        headers=hdr_a,
    )
    assert r_retry2.status_code == 200, r_retry2.text
    submitted2 = pool.submit.await_args.args[0]
    assert submitted2.model == "gemma4:31b-cloud"
    assert submitted2.vision_model == "gemma4:31b-cloud"
    assert submitted2.vision_lane == "regenerate"
    assert submitted2.layout_mode == "reflow"
    assert submitted2.translate_embedded_images is False
    assert store.jobs["jobs:jobA2"]["layout_mode"] == "reflow"
    assert store.jobs["jobs:jobA2"]["translate_embedded_images"] is False


def test_graphql_r3_m1_retry_validation_runs_before_destructive_cleanup(
    gap_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """R3-M1 & R3-L2: Invalid GraphQL retryJob args fail before touching storage or DB records."""
    from pathlib import Path
    from app.routes import upload as upload_mod

    client: TestClient = gap_env["client"]
    store: InMemoryGapSurreal = gap_env["store"]
    storage = gap_env["storage"]
    pool = gap_env["pool"]
    hdr_a = {"Authorization": f"Bearer {gap_env['token_a']}"}

    # Ensure jobA2 is retryable (failed) and has existing segments + attempts
    store.jobs["jobs:jobA2"]["status"] = "failed"
    before_segments = [dict(s) for s in store.segments if s["job_id"] == "jobs:jobA2"]
    assert len(before_segments) > 0
    delete_queries: list[str] = []
    orig_query = store.query

    async def _spy_query(sql: str, params: dict[str, Any] | None = None):
        if sql.lstrip().upper().startswith("DELETE "):
            delete_queries.append(sql)
        return await orig_query(sql, params)

    monkeypatch.setattr(store, "query", _spy_query)
    storage.delete_job_outputs.reset_mock()
    pool.submit.reset_mock()

    # 1. Invalid layoutMode -> 400, zero cleanup
    r_bad_layout = client.post(
        "/graphql",
        json={
            "query": (
                'mutation { retryJob(jobId: "jobs:jobA2", layoutMode: "bogus") '
                "{ id status } }"
            )
        },
        headers=hdr_a,
    )
    assert r_bad_layout.status_code == 400, r_bad_layout.text

    # 2. Invalid visionLane -> 400, zero cleanup
    r_bad_lane = client.post(
        "/graphql",
        json={
            "query": (
                'mutation { retryJob(jobId: "jobs:jobA2", visionLane: "bogus") '
                "{ id status } }"
            )
        },
        headers=hdr_a,
    )
    assert r_bad_lane.status_code == 400, r_bad_lane.text

    # 3. Non-bool string "false" for translateEmbeddedImages -> 400 (never coerced to True!), zero cleanup
    r_bad_bool = client.post(
        "/graphql",
        json={
            "query": (
                "mutation RetryBadBool($jobId: ID!, $emb: Boolean) { "
                "retryJob(jobId: $jobId, translateEmbeddedImages: $emb) { id status } }"
            ),
            "variables": {"jobId": "jobs:jobA2", "emb": "false"},
        },
        headers=hdr_a,
    )
    assert r_bad_bool.status_code == 400, r_bad_bool.text

    # 4. Unauthorized model override in production non-ollama mode -> 403, zero cleanup
    monkeypatch.setattr(upload_mod.settings, "APP_ENV", "production")
    monkeypatch.setattr(upload_mod.settings, "ALLOWED_MODELS", [])
    monkeypatch.setattr(upload_mod.settings, "LLM_BACKEND", "openrouter")
    monkeypatch.setattr(upload_mod.settings, "MODEL", "google/gemma-4-27b-it")
    monkeypatch.setattr(upload_mod.settings, "MODEL_VISION", "google/gemma-4-27b-it")
    r_bad_model = client.post(
        "/graphql",
        json={
            "query": (
                'mutation { retryJob(jobId: "jobs:jobA2", model: "openai/gpt-5-pro") '
                "{ id status } }"
            )
        },
        headers=hdr_a,
    )
    assert r_bad_model.status_code == 403, r_bad_model.text

    # 5. R4-M2: Non-string sourceLang, targetLang, domain -> 400, zero cleanup
    for var_name, bad_val in (
        ("sourceLang", 123),
        ("targetLang", 456),
        ("domain", ["finance"]),
    ):
        r_bad_str = client.post(
            "/graphql",
            json={
                "query": (
                    f"mutation RetryBadStr($jobId: ID!, $v: String) {{ "
                    f"retryJob(jobId: $jobId, {var_name}: $v) {{ id status }} }}"
                ),
                "variables": {"jobId": "jobs:jobA2", "v": bad_val},
            },
            headers=hdr_a,
        )
        assert r_bad_str.status_code == 400, f"{var_name}={bad_val!r}: {r_bad_str.text}"
        assert r_bad_str.json().get("errors")

    # Verify ZERO destructive side effects across all 7 rejected requests
    storage.delete_job_outputs.assert_not_called()
    assert delete_queries == []
    pool.submit.assert_not_awaited()
    assert store.jobs["jobs:jobA2"]["status"] == "failed"
    after_segments = [dict(s) for s in store.segments if s["job_id"] == "jobs:jobA2"]
    assert after_segments == before_segments
    hydrated = db_mod._hydrate_job_record(store.jobs["jobs:jobA2"])
    assert hydrated.id == "jobs:jobA2"
    assert isinstance(hydrated.source_lang, str)
    assert isinstance(hydrated.target_lang, str)
    assert isinstance(hydrated.domain, str)
    r_read_back = client.post(
        "/graphql",
        json={"query": '{ job(jobId: "jobs:jobA2") { id status source_lang target_lang domain } }'},
        headers=hdr_a,
    )
    assert r_read_back.status_code == 200, r_read_back.text
    assert r_read_back.json()["data"]["job"]["id"] == "jobs:jobA2"

    # R3-L2: Canonical gap/schema.graphql & frontend gap-operations.ts stay in sync
    repo_root = Path(__file__).resolve().parents[3]
    schema_sdl = (repo_root / "gap" / "schema.graphql").read_text(encoding="utf-8")
    for field in (
        "model: String",
        "vision_model: String",
        "vision_lane: String",
        "layout_mode: String",
        "translate_embedded_images: Boolean",
    ):
        assert field in schema_sdl, f"Missing '{field}' in gap/schema.graphql"
    for arg in (
        "visionModel: String",
        "layoutMode: String",
        "translateEmbeddedImages: Boolean",
    ):
        assert arg in schema_sdl, f"Missing '{arg}' in gap/schema.graphql Mutation.retryJob"

    ops_ts = (
        repo_root / "file_translated_app" / "frontend" / "src" / "lib" / "gap-operations.ts"
    ).read_text(encoding="utf-8")
    retry_block = ops_ts.split("RetryJob:", 1)[1].split("DeleteJob:", 1)[0]
    assert "vision_model" in retry_block
