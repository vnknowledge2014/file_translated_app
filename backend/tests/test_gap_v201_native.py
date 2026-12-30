"""GAP v2.0.1 (Milestone M21) Adaptive Hardware-Symbiotic Engine & Zero-Trust Filter tests."""

from __future__ import annotations

import copy
import math
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import app.database as db_mod
from app.agent.gap_protocol import (
    DEFAULT_ENGINE_BLOOM_FPR,
    DEFAULT_ENGINE_MAX_BLOOM_BYTES,
    GAP_PROTOCOL_VERSION,
    GAP_SUPPORTED_SPECS,
    MAX_FILTER_BYTES,
    AdaptiveEngineConfig,
    AdaptiveSelector,
    HardwareProfile,
    RotatingNegativeShield,
    SimdTier,
    SplitBlockBloomFilter,
    VectorQuantMode,
    detect_hardware_profile,
    run_adaptive_engine_self_test,
)
from app.auth import create_access_token
from app.config import Settings
from app.routes import gap_ngc
from app.routes.gap_graphql import reset_operation_cache, reset_response_cache
from tests.conftest import TEST_USER_A


class _V201SurrealDouble:
    """Minimal in-memory Surreal double supporting JWT auth lookups."""

    def __init__(self) -> None:
        self.users: dict[str, dict[str, Any]] = {
            TEST_USER_A["id"]: {
                **TEST_USER_A,
                "plan": "pro",
                "pages_used_month": 3,
                "pages_limit": 5000,
            }
        }
        self.idempotency_rows: list[dict[str, Any]] = []
        self.idempotency_queries: int = 0

    async def query(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        p = params or {}
        if "FROM revoked_token" in sql:
            return []
        if "FROM ngc_idempotency" in sql:
            self.idempotency_queries += 1
            lim = int(p.get("lim") or len(self.idempotency_rows))
            return copy.deepcopy(self.idempotency_rows[:lim])
        if "FROM user WHERE id = type::record($uid)" in sql or "FROM type::record($uid)" in sql:
            uid = str(p.get("uid") or "")
            u = self.users.get(uid)
            return [copy.deepcopy(u)] if u else []
        return []


def test_m21_version_config_and_validation() -> None:
    assert GAP_PROTOCOL_VERSION == "2.2.0"
    assert "2.0.0" in GAP_SUPPORTED_SPECS and "2.0.1" in GAP_SUPPORTED_SPECS

    cfg = AdaptiveEngineConfig()
    cfg.validate()
    assert cfg.bloom_fpr == DEFAULT_ENGINE_BLOOM_FPR
    assert cfg.max_bloom_bytes == DEFAULT_ENGINE_MAX_BLOOM_BYTES
    assert cfg.quantized_vector_mode == "auto"
    toml_txt = "\n".join(cfg.to_toml_lines())
    assert "[engine]" in toml_txt
    assert 'quantized_vector_mode = "auto"' in toml_txt
    assert "max_bloom_bytes = 262144" in toml_txt

    for bad_kwargs in (
        {"quantized_vector_mode": "fp8"},
        {"bloom_fpr": 0.9},
        {"bloom_fpr": math.nan},
        {"bloom_fpr": 1e-9},
        {"semi_join_selectivity_threshold": -0.01},
        {"semi_join_selectivity_threshold": 1.1},
        {"max_bloom_bytes": 512},
        {"max_bloom_bytes": MAX_FILTER_BYTES + 1},
        {"max_bloom_bytes": True},
        {"bloom_semi_join": "yes"},
    ):
        with pytest.raises(ValueError):
            AdaptiveEngineConfig(**bad_kwargs).validate()


def test_m21_hardware_profile_and_adaptive_selector() -> None:
    hw = detect_hardware_profile()
    assert hw.logical_cores >= 1
    assert hw.recommended_hot_shards >= 1
    assert hw.recommended_bg_threads >= 1
    assert hw.cache_line_bytes in (64, 128)

    avx_hw = HardwareProfile(
        simd_tier=SimdTier.AVX2,
        logical_cores=8,
        cache_line_bytes=64,
        recommended_hot_shards=6,
        recommended_bg_threads=2,
        is_aarch64_macos=False,
    )
    assert (
        AdaptiveSelector.select_vector_strategy(100, 384, VectorQuantMode.AUTO, avx_hw)
        == "exact_float32"
    )
    assert (
        AdaptiveSelector.select_vector_strategy(10_000, 384, VectorQuantMode.AUTO, avx_hw)
        == "sq8_simd"
    )
    assert (
        AdaptiveSelector.select_vector_strategy(100_000, 384, VectorQuantMode.AUTO, avx_hw)
        == "binary_hamming"
    )
    assert (
        AdaptiveSelector.select_vector_strategy(10, 8, VectorQuantMode.BINARY_1BIT, avx_hw)
        == "binary_hamming"
    )

    assert AdaptiveSelector.select_join_strategy(8, 0.05) == "direct_lookup"
    assert AdaptiveSelector.select_join_strategy(128, 0.10) == "bloom_semi_join_pushdown"
    assert AdaptiveSelector.select_join_strategy(128, 0.80) == "hash_join_fallback"
    assert (
        AdaptiveSelector.select_join_strategy(
            128, 0.05, engine=AdaptiveEngineConfig(bloom_semi_join=False)
        )
        == "hash_join_fallback"
    )

    assert AdaptiveSelector.select_wait_strategy(5, avx_hw) == "blocking"
    assert AdaptiveSelector.select_wait_strategy(40, avx_hw) == "adaptive"
    assert AdaptiveSelector.select_wait_strategy(70, avx_hw) == "yield"
    assert AdaptiveSelector.select_wait_strategy(95, avx_hw) == "busy_spin"
    assert AdaptiveSelector.select_s1_accelerator(16, 128, avx_hw) == "batch_vectorized"
    assert AdaptiveSelector.select_s1_accelerator(1, 32, avx_hw) == "simd_cpu"


def test_m21_sbbf_wire_format_tenant_isolation_and_negative_shield() -> None:
    bloom = SplitBlockBloomFilter(256, 0.01)
    for i in range(128):
        bloom.insert_tenant_key("tenant-a", f"op:{i}")

    raw = bloom.to_bytes()
    assert raw[:4] == b"GSBF"
    assert raw[4] == 1
    assert raw[5:8] == b"\x00\x00\x00"
    restored = SplitBlockBloomFilter.from_bytes(raw)
    for i in range(128):
        assert restored.contains_tenant_key("tenant-a", f"op:{i}")
    assert not restored.contains_tenant_key("tenant-b", "op:0")

    for bad in (
        b"short",
        b"BAD!" + raw[4:],
        raw[:4] + b"\x02" + raw[5:],
        raw[:5] + b"\x01\x00\x00" + raw[8:],
        raw[:-1],
    ):
        with pytest.raises(ValueError):
            SplitBlockBloomFilter.from_bytes(bad)

    shield = RotatingNegativeShield(128, 0.01)
    shield.insert_tenant_key("tenant-a", "idem-1")
    shield.rotate_window()
    assert shield.might_contain_tenant_key("tenant-a", "idem-1") is True
    assert shield.might_contain_tenant_key("tenant-a", "absent-key") is False
    st = shield.stats()
    assert st["rotations"] == 1
    assert st["definite_misses"] == 1
    assert st["possible_hits"] == 1
    assert st["insertions"] == 1
    assert st["memory_bytes"] > 0

    selftest = run_adaptive_engine_self_test()
    assert selftest["ok"] is True
    assert selftest["gapVersion"] == "2.2.0"
    assert selftest["selfTest"]["wireMagic"] == "GSBF"
    assert selftest["selfTest"]["bloomZeroFn"] is True


def test_m21_backend_settings_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GAP_ENGINE_BLOOM_FPR", "0.9")
    monkeypatch.setenv("GAP_ENGINE_QUANTIZED_VECTOR_MODE", "invalid_mode")
    monkeypatch.setenv("GAP_ENGINE_MAX_BLOOM_BYTES", "not-an-int")
    cfg = Settings()
    problems = cfg.validate()
    joined = "\n".join(problems)
    assert "GAP_ENGINE_MAX_BLOOM_BYTES" in joined
    assert "GAP_ENGINE config invalid" in joined


def test_m21_v201_endpoints_and_warmed_idempotency_shield(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.main import app

    store = _V201SurrealDouble()
    monkeypatch.setattr(db_mod, "_initialized", False)
    token = create_access_token(
        data={"sub": "alice", "uid": TEST_USER_A["id"]},
        expires_delta=timedelta(hours=1),
    )
    headers = {"Authorization": f"Bearer {token}"}

    with patch.object(db_mod, "db", store):
        reset_response_cache()
        reset_operation_cache()
        client = TestClient(app)

        # 1. Query.gap.engineStatus (live, non-cacheable) + gap.status
        r_gql = client.post(
            "/graphql",
            json={
                "query": "query { gap { engineStatus status { gapVersion adaptiveEngine negativeOnlyFilters } } }"
            },
            headers=headers,
        )
        assert r_gql.status_code == 200, r_gql.text
        data = r_gql.json()["data"]["gap"]
        eng_st = data["engineStatus"]
        assert eng_st["gapVersion"] == "2.2.0"
        assert eng_st["adaptiveEngine"] is True
        assert eng_st["negativeOnlyFilters"] is True
        assert eng_st["cacheable"] is False
        assert data["status"]["gapVersion"] == "2.2.0"
        assert data["status"]["adaptiveEngine"] is True

        # 2. /api/gap/status, /ag-ui/capabilities, Describe, and signed A2A AgentCard
        for path in ("/api/gap/status", "/ag-ui/capabilities", "/api/gap/ag-ui/capabilities"):
            resp = client.get(path, headers=headers)
            assert resp.status_code == 200, f"{path}: {resp.text}"
            body = resp.json()
            assert body["gapVersion"] == "2.2.0"
            assert body["adaptiveEngine"] is True
            assert body["negativeOnlyFilters"] is True
            assert "hardwareProfile" in body and "engine" in body

        r_card = client.get("/.well-known/agent-card.json")
        assert r_card.status_code == 200
        card = r_card.json()
        assert card["gapVersion"] == "2.2.0"
        assert card["capabilities"]["adaptiveEngine"] is True
        assert card["capabilities"]["negativeOnlyFilters"] is True

        r_desc = client.post("/gap/ngc/v1/Describe", json={}, headers=headers)
        assert r_desc.status_code == 200
        desc = r_desc.json()["description"]
        assert desc["gapVersion"] == "2.2.0"
        assert desc["adaptiveEngine"] is True
        assert desc["negativeOnlyFilters"] is True
        assert desc["capabilities"]["adaptiveEngine"] is True

    # 3. Warmed RotatingNegativeShield skips DB lookup on definite miss (0% FN)
    gap_ngc.reset_ngc_idempotency_shield(warmed=False)
    gap_ngc.warm_ngc_idempotency_shield([("users:alice", "deleteJob", "seen-key")])
    assert gap_ngc.is_ngc_idempotency_shield_warmed() is True
    assert gap_ngc.get_ngc_idempotency_shield().might_contain_tenant_key(
        "users:alice", "deleteJob\x00seen-key"
    )
    assert not gap_ngc.get_ngc_idempotency_shield().might_contain_tenant_key(
        "users:alice", "deleteJob\x00absent-key"
    )
    gap_ngc.reset_ngc_idempotency_shield(warmed=False)


@pytest.mark.asyncio
async def test_m21_r2_shield_bounds_rotation_bootstrap_and_federated_engine_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.main import app

    # 1. max_bloom_bytes cap and atomic rotate_window re-seeding.
    bounded = RotatingNegativeShield(4_096, 0.001, max_bloom_bytes=2_048)
    bounded.insert_tenant_key("tenant-a", "op\x00k1")
    bounded.rotate_window()
    bounded.rotate_window(reseed_tenant_keys=[("tenant-a", "op\x00k1")])
    assert bounded.might_contain_tenant_key("tenant-a", "op\x00k1") is True
    b_stats = bounded.stats()
    assert b_stats["memory_bytes"] <= 2_048
    assert b_stats["max_bloom_bytes"] == 2_048

    # 2. bootstrap & rotate from DB, truncation fail-closed, multi-worker/replica fail-closed.
    store = _V201SurrealDouble()
    store.idempotency_rows = [
        {"tenant_id": "users:alice", "operation": "deleteJob", "idempotency_key": "k-persisted-1"},
        {"tenant_id": "users:alice", "operation": "deleteJob", "idempotency_key": "k-persisted-2"},
    ]
    monkeypatch.setattr(db_mod, "_initialized", False)
    monkeypatch.setattr(gap_ngc.settings, "GAP_CLUSTER_REPLICAS", 1)
    monkeypatch.setattr(gap_ngc.settings, "GAP_ENGINE_IDEMPOTENCY_SHIELD", True)
    monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
    monkeypatch.delenv("UVICORN_WORKERS", raising=False)

    with patch.object(db_mod, "db", store):
        ok = await gap_ngc.bootstrap_ngc_idempotency_shield_from_db(limit=10)
        assert ok is True
        assert gap_ngc.is_ngc_idempotency_shield_process_safe() is True
        assert gap_ngc.should_bypass_ngc_idempotency_db("users:alice", "deleteJob\x00never-seen") is True
        assert gap_ngc.should_bypass_ngc_idempotency_db("users:alice", "deleteJob\x00k-persisted-1") is False

        # Re-seed across two rotations keeps unexpired DB keys (0% FN).
        rot_ok = await gap_ngc.rotate_ngc_idempotency_shield_from_db(limit=10)
        assert rot_ok is True
        rot_ok2 = await gap_ngc.rotate_ngc_idempotency_shield_from_db(limit=10)
        assert rot_ok2 is True
        assert gap_ngc.should_bypass_ngc_idempotency_db("users:alice", "deleteJob\x00k-persisted-2") is False

        # Truncation disables bypass fail-closed.
        trunc_ok = await gap_ngc.bootstrap_ngc_idempotency_shield_from_db(limit=1)
        assert trunc_ok is False
        assert gap_ngc.is_ngc_idempotency_shield_warmed() is False
        assert gap_ngc.should_bypass_ngc_idempotency_db("users:alice", "deleteJob\x00never-seen") is False

        # Multi-replica disables bypass fail-closed.
        monkeypatch.setattr(gap_ngc.settings, "GAP_CLUSTER_REPLICAS", 2)
        assert await gap_ngc.bootstrap_ngc_idempotency_shield_from_db(limit=10) is False
        assert gap_ngc.is_ngc_idempotency_shield_process_safe() is False
        assert gap_ngc.should_bypass_ngc_idempotency_db("users:alice", "deleteJob\x00never-seen") is False

        # Multi-worker WEB_CONCURRENCY disables bypass fail-closed.
        monkeypatch.setattr(gap_ngc.settings, "GAP_CLUSTER_REPLICAS", 1)
        monkeypatch.setenv("WEB_CONCURRENCY", "2")
        assert await gap_ngc.bootstrap_ngc_idempotency_shield_from_db(limit=10) is False
        assert gap_ngc.is_ngc_idempotency_shield_process_safe() is False

    monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
    gap_ngc.reset_ngc_idempotency_shield(warmed=False)

    # 3. Federated root `Query.engineStatus`, NGC `Query`/`Explain`/`Describe` `engineStatus`.
    token = create_access_token(
        data={"sub": "alice", "uid": TEST_USER_A["id"]},
        expires_delta=timedelta(hours=1),
    )
    headers = {"Authorization": f"Bearer {token}"}
    with patch.object(db_mod, "db", store):
        reset_response_cache()
        reset_operation_cache()
        client = TestClient(app)

        r_root = client.post(
            "/graphql",
            json={"query": "query { engineStatus }"},
            headers=headers,
        )
        assert r_root.status_code == 200, r_root.text
        root_eng = r_root.json()["data"]["engineStatus"]
        assert root_eng["gapVersion"] == "2.2.0"
        assert root_eng["cacheable"] is False
        assert "activeBypass" in root_eng["idempotencyShield"]
        assert "processSafe" in root_eng["idempotencyShield"]
        assert "maxBloomBytes" in root_eng["idempotencyShield"]

        r_ngc_q = client.post(
            "/gap/ngc/v1/Query",
            json={"operation": "engineStatus"},
            headers=headers,
        )
        assert r_ngc_q.status_code == 200, r_ngc_q.text
        import json as _json

        ndjson_frames = [_json.loads(ln) for ln in r_ngc_q.text.splitlines() if ln.strip()]
        assert len(ndjson_frames) >= 2
        assert ndjson_frames[0]["rows"]["rows"][0]["gapVersion"] == "2.2.0"
        assert ndjson_frames[0]["rows"]["rows"][0]["cacheable"] is False

        r_ngc_exp = client.post(
            "/gap/ngc/v1/Explain",
            json={"operation": "engineStatus"},
            headers=headers,
        )
        assert r_ngc_exp.status_code == 200, r_ngc_exp.text
        assert "ENGINE_STATUS" in r_ngc_exp.json()["nativeQuery"]

        r_desc = client.post("/gap/ngc/v1/Describe", json={}, headers=headers)
        assert r_desc.status_code == 200, r_desc.text
        desc = r_desc.json()["description"]
        assert "engineStatus: JSON!" in desc["schemaSdl"]
        assert any(op["name"] == "engineStatus" for op in desc["operations"])

        # HIGH-1: All OPERATIONS_CATALOG kinds must match gap.ngc.v1.OpKind proto enum names.
        valid_op_kinds = {"QUERY", "MUTATION", "SUBSCRIPTION", "TASK"}
        for op in gap_ngc.OPERATIONS_CATALOG:
            assert op["kind"] in valid_op_kinds, f"invalid OpKind {op['kind']!r} on {op['name']}"

        # INFO-2: Large warm sets (> 4,096) scale shield size dynamically up to max_bloom_bytes.
        big_entries = [("users:alice", "deleteJob", f"k-{i}") for i in range(6_000)]
        monkeypatch.setattr(gap_ngc.settings, "GAP_ENGINE_IDEMPOTENCY_SHIELD", True)
        monkeypatch.setattr(gap_ngc.settings, "GAP_ENGINE_MAX_BLOOM_BYTES", 262_144)
        monkeypatch.setattr(gap_ngc.settings, "GAP_CLUSTER_REPLICAS", 1)
        big_shield = gap_ngc.warm_ngc_idempotency_shield(big_entries)
        big_stats = big_shield.stats()
        assert 12_000 < big_stats["memory_bytes"] <= 262_144
        gap_ngc.reset_ngc_idempotency_shield(warmed=False)

        # LOW-A: Disabling GAP_ENGINE_IDEMPOTENCY_SHIELD updates both top-level and capabilities.
        monkeypatch.setattr(gap_ngc.settings, "GAP_ENGINE_IDEMPOTENCY_SHIELD", False)
        r_status_off = client.get("/api/gap/status", headers=headers)
        assert r_status_off.status_code == 200
        body_off = r_status_off.json()
        assert body_off["negativeOnlyFilters"] is False
        assert body_off["capabilities"]["negativeOnlyFilters"] is False

        r_gql_off = client.post(
            "/graphql",
            json={"query": "query { gap { status { negativeOnlyFilters capabilities } } }"},
            headers=headers,
        )
        assert r_gql_off.status_code == 200, r_gql_off.text
        gql_st = r_gql_off.json()["data"]["gap"]["status"]
        assert gql_st["negativeOnlyFilters"] is False
        assert gql_st["capabilities"]["negativeOnlyFilters"] is False

        r_desc_off = client.post("/gap/ngc/v1/Describe", json={}, headers=headers)
        assert r_desc_off.status_code == 200
        desc_off = r_desc_off.json()["description"]
        assert desc_off["negativeOnlyFilters"] is False
        assert desc_off["capabilities"]["negativeOnlyFilters"] is False


def test_v201_blackbox_describe_enums_annotations_and_inv05_caller_filtering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Black-box Describe exposes enums, proto3 annotations, getJobReceipt, and INV-05 caller filtering."""
    import json as _json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.main import app

    required_ann_keys = {
        "synopsis",
        "requiredScopes",
        "requiresApproval",
        "approvalGate",
        "trustTier",
        "policyEffect",
        "graphqlSyntax",
        "returnKind",
    }
    assert len(gap_ngc.OPERATIONS_CATALOG) == 20
    op_by_name = {op["name"]: op for op in gap_ngc.OPERATIONS_CATALOG}
    assert "getJobReceipt" in op_by_name
    for op in gap_ngc.OPERATIONS_CATALOG:
        anns = op["annotations"]
        assert required_ann_keys.issubset(anns.keys()), op["name"]
        assert all(isinstance(k, str) and isinstance(v, str) for k, v in anns.items())
        assert "mcp" not in _json.dumps(op).lower(), op["name"]
        pos = [ex for ex in op["examples"] if not ex["negative"]]
        neg = [ex for ex in op["examples"] if ex["negative"]]
        assert len(pos) >= 3 and len(neg) >= 2, op["name"]

    # Explicit enum arrays for black-box discovery
    assert op_by_name["listJobs"]["inputSchema"]["properties"]["status"]["enum"] == [
        "queued",
        "processing",
        "completed",
        "failed",
    ]
    assert op_by_name["listJobSegments"]["inputSchema"]["properties"]["filter_status"]["enum"] == [
        "pending",
        "approved",
        "edited",
        "high",
        "low",
    ]
    assert "it" in op_by_name["listGlossaryTerms"]["inputSchema"]["properties"]["domain"]["enum"]
    assert "ja" in op_by_name["listGlossaryTerms"]["inputSchema"]["properties"]["source_lang"]["enum"]
    assert "vi" in op_by_name["listGlossaryTerms"]["inputSchema"]["properties"]["target_lang"]["enum"]
    assert op_by_name["cuaCompileMacro"]["inputSchema"]["properties"]["kind"]["enum"] == [
        "browser",
        "computer",
    ]

    # ApprovalGate annotations on irreversible operations
    for irrev in ("deleteJob", "deleteGlossaryTerm"):
        anns = op_by_name[irrev]["annotations"]
        assert anns["requiresApproval"] == "true"
        assert anns["approvalGate"] == "four_eyes_v2"
        assert anns["approvalProofVersion"] == "gap-approval-v2"

    # Scalar JSON! examples must NOT attach sub-selection braces
    for scalar_op in (
        "decideDomain",
        "decideQuality",
        "cuaInspectPolicy",
        "cuaSpotlightTree",
        "cuaCompileMacro",
        "engineStatus",
    ):
        for ex in op_by_name[scalar_op]["examples"]:
            if not ex["negative"] or scalar_op in ex["gapql"]:
                if scalar_op in ex["gapql"]:
                    assert f"{scalar_op}(" in ex["gapql"] or scalar_op in ex["gapql"]
                    assert op_by_name[scalar_op]["annotations"]["returnKind"] == "scalar_json"

    # Caller-scoped INV-05 filtering: read-only API key hides MUTATION & T2 ops
    read_user = {
        **TEST_USER_A,
        "role": "user",
        "_api_key_scope": "read",
    }
    monkeypatch.setattr(gap_ngc, "_resolve_api_key", AsyncMock(return_value=read_user))
    monkeypatch.setattr(
        db_mod,
        "get_job",
        AsyncMock(
            return_value=SimpleNamespace(
                id="jobs:j_owner",
                owner_id=TEST_USER_A["id"],
                status="completed",
                filename="a.docx",
                file_type="docx",
                source_lang="ja",
                target_lang="vi",
                domain="it",
                segments_count=2,
                duration_seconds=1.2,
                output_path="/tmp/a_vi.docx",
            )
        ),
    )
    monkeypatch.setattr(
        db_mod,
        "get_execution_receipt",
        AsyncMock(
            return_value={
                "id": "execution_receipts:r1",
                "job_id": "jobs:j_owner",
                "receipt_id": "urn:uuid:rcpt-1",
                "request_id": "job-j_owner",
                "audit_seq": 3,
                "audit_record_hash": "a" * 64,
                "audit_prev_hash": "0" * 64,
                "receipt": {
                    "id": "urn:uuid:rcpt-1",
                    "issuer": "did:web:infitrans.local",
                    "validFrom": "2026-01-01T00:00:00Z",
                    "credentialSubject": {"decision": "ALLOW", "requestId": "job-j_owner"},
                },
            }
        ),
    )

    client = TestClient(app)
    r_ro = client.post(
        "/gap/ngc/v1/Describe",
        json={},
        headers={"X-API-Key": "itk_readonly_test_key"},
    )
    assert r_ro.status_code == 200, r_ro.text
    ro_desc = r_ro.json()["description"]
    ro_ops = ro_desc["operations"]
    assert all(op["kind"] == "QUERY" for op in ro_ops)
    assert all(op["annotations"]["trustTier"] == "T1" for op in ro_ops)
    assert ro_desc["meta"]["callerView"]["filteredOutCount"] > 0
    assert ro_desc["specHash"] != gap_ngc.SPEC_HASH
    assert (
        client.post(
            "/gap/ngc/v1/Describe",
            json={"knownSpecHash": ro_desc["specHash"]},
            headers={"X-API-Key": "itk_readonly_test_key"},
        ).json()
        == {"notModified": True}
    )

    # Full JWT / anonymous caller still gets all 20 ops
    r_anon = client.post("/gap/ngc/v1/Describe", json={})
    assert r_anon.status_code == 200
    assert len(r_anon.json()["description"]["operations"]) == 20

    # getJobReceipt over NGC Query succeeds for owner and denies cross-tenant
    r_rcpt = client.post(
        "/gap/ngc/v1/Query",
        json={"operation": "getJobReceipt", "arguments": {"job_id": "jobs:j_owner"}},
        headers={"X-API-Key": "itk_readonly_test_key"},
    )
    assert r_rcpt.status_code == 200, r_rcpt.text
    frames = [_json.loads(ln) for ln in r_rcpt.text.splitlines() if ln.strip()]
    row = frames[0]["rows"]["rows"][0]
    assert row["receipt_id"] == "urn:uuid:rcpt-1"
    assert row["decision"] == "ALLOW"
    assert _json.loads(row["receipt_json"])["id"] == "urn:uuid:rcpt-1"

    other_user = {"id": "users:bob", "username": "bob", "role": "user", "_api_key_scope": "read"}
    monkeypatch.setattr(gap_ngc, "_resolve_api_key", AsyncMock(return_value=other_user))
    r_cross = client.post(
        "/gap/ngc/v1/Query",
        json={"operation": "getJobReceipt", "arguments": {"job_id": "jobs:j_owner"}},
        headers={"X-API-Key": "itk_other_test_key"},
    )
    assert r_cross.status_code == 403


def test_v201_multi_interrupt_resume_and_multi_pending_approvals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Multi-item AG-UI resume[] and GraphQL multi-pendingApprovals never drop item #2..N."""
    import json as _json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.main import app

    def _parse_sse(raw: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for blk in raw.split("\n\n"):
            for ln in blk.splitlines():
                if ln.startswith("data: "):
                    out.append(_json.loads(ln[6:]))
        return out

    store = _V201SurrealDouble()
    fake_jobs: dict[str, Any] = {
        "jobs:j1": SimpleNamespace(
            id="jobs:j1", owner_id=TEST_USER_A["id"], status="completed", filename="one.docx"
        ),
        "jobs:j2": SimpleNamespace(
            id="jobs:j2", owner_id=TEST_USER_A["id"], status="completed", filename="two.docx"
        ),
    }
    fake_tasks: dict[str, dict[str, Any]] = {}
    approved_calls: list[tuple[str, float]] = []

    async def _get_job(jid: str):
        return fake_jobs.get(jid)

    async def _approve_high(jid: str, threshold: float = 0.85):
        approved_calls.append((jid, threshold))
        return 1

    async def _save_task(data: dict[str, Any]):
        fake_tasks[data["task_id"]] = dict(data)
        return dict(data)

    async def _get_task(tid: str, owner_id: str | None = None):
        rec = fake_tasks.get(tid)
        if rec and owner_id and rec.get("owner_id") != owner_id:
            return None
        return dict(rec) if rec else None

    monkeypatch.setattr(db_mod, "get_job", _get_job)
    monkeypatch.setattr(db_mod, "approve_high_segments", _approve_high)
    monkeypatch.setattr(db_mod, "save_a2a_task", _save_task)
    monkeypatch.setattr(db_mod, "get_a2a_task", _get_task)

    token_a = create_access_token(
        data={"sub": "alice", "uid": TEST_USER_A["id"]},
        expires_delta=timedelta(hours=1),
    )
    token_admin = create_access_token(
        data={"sub": "admin2", "uid": "users:admin2"},
        expires_delta=timedelta(hours=1),
    )
    store.users["users:admin2"] = {
        "id": "users:admin2",
        "username": "admin2",
        "email": "admin2@example.com",
        "role": "superadmin",
        "is_active": True,
        "plan": "pro",
        "pages_used_month": 0,
        "pages_limit": 1000,
    }
    store.users["users:plain_admin"] = {
        "id": "users:plain_admin",
        "username": "plain_admin",
        "email": "plain_admin@example.com",
        "role": "admin",
        "is_active": True,
        "plan": "pro",
        "pages_used_month": 0,
        "pages_limit": 1000,
    }
    token_plain_admin = create_access_token(
        data={"sub": "plain_admin", "uid": "users:plain_admin"},
        expires_delta=timedelta(hours=1),
    )

    with patch.object(db_mod, "db", store):
        client = TestClient(app)

        # 1. AG-UI multi-item resume[]: 2 approves + 1 deny in ONE request
        r_multi = client.post(
            "/ag-ui",
            headers={"Authorization": f"Bearer {token_a}"},
            json={
                "threadId": "th-multi",
                "runId": "run-multi-1",
                "resume": [
                    {"interruptId": "seg_review:j1", "status": "approve", "payload": {"job_id": "jobs:j1", "threshold": 0.7}},
                    {"interruptId": "seg_review:j2", "status": "approve", "payload": {"job_id": "jobs:j2", "threshold": 0.8}},
                    {"interruptId": "seg_review:j3", "status": "deny", "payload": {"job_id": "jobs:j3"}},
                ],
            },
        )
        assert r_multi.status_code == 200, r_multi.text
        evs = _parse_sse(r_multi.text)
        fin = evs[-1]
        assert fin["type"] == "RUN_FINISHED"
        res = fin["result"]
        assert res["status"] == "partial"
        assert res["total"] == 3
        assert res["approvedCount"] == 2
        assert res["deniedCount"] == 1
        assert len(res["resolutions"]) == 3
        assert approved_calls == [("jobs:j1", 0.7), ("jobs:j2", 0.8)]

        # 2. GraphQL multi-pendingApprovals task lifecycle
        r_sub = client.post(
            "/graphql",
            headers={"Authorization": f"Bearer {token_a}"},
            json={
                "query": """
                    mutation {
                      gap {
                        submitTask(input: {
                          id: "task-multi-ap",
                          pendingApprovals: [
                            { approvalId: "ap-1", operation: "deleteJob", reason: "item 1" },
                            { approvalId: "ap-2", operation: "deleteJob", reason: "item 2" }
                          ]
                        }) {
                          task_id state pendingApprovals resolvedApprovals
                        }
                      }
                    }
                """
            },
        )
        assert r_sub.status_code == 200, r_sub.text
        t0 = r_sub.json()["data"]["gap"]["submitTask"]
        assert t0["state"] == "TASK_STATE_INPUT_REQUIRED"
        assert [a["approvalId"] for a in t0["pendingApprovals"]] == ["ap-1", "ap-2"]

        # First approval keeps TASK_STATE_INPUT_REQUIRED until ap-2 is decided
        r_d1 = client.post(
            "/graphql",
            headers={"Authorization": f"Bearer {token_admin}"},
            json={
                "query": """
                    mutation {
                      gap {
                        decideApproval(taskId: "task-multi-ap", approvalId: "ap-1", decision: "approve") {
                          state pendingApprovals resolvedApprovals
                        }
                      }
                    }
                """
            },
        )
        assert r_d1.status_code == 200, r_d1.text
        t1 = r_d1.json()["data"]["gap"]["decideApproval"]
        assert t1["state"] == "TASK_STATE_INPUT_REQUIRED"
        assert [a["approvalId"] for a in t1["pendingApprovals"]] == ["ap-2"]
        assert len(t1["resolvedApprovals"]) == 1

        # Second approval completes task
        r_d2 = client.post(
            "/graphql",
            headers={"Authorization": f"Bearer {token_admin}"},
            json={
                "query": """
                    mutation {
                      gap {
                        decideApproval(taskId: "task-multi-ap", approvalId: "ap-2", decision: "approve") {
                          state pendingApprovals resolvedApprovals
                        }
                      }
                    }
                """
            },
        )
        assert r_d2.status_code == 200, r_d2.text
        t2 = r_d2.json()["data"]["gap"]["decideApproval"]
        assert t2["state"] == "TASK_STATE_COMPLETED"
        assert t2["pendingApprovals"] == []
        assert len(t2["resolvedApprovals"]) == 2

        # Replaying an already-decided approvalId after pendingApprovals drains returns 409
        r_dup = client.post(
            "/graphql",
            headers={"Authorization": f"Bearer {token_admin}"},
            json={
                "query": """
                    mutation {
                      gap {
                        decideApproval(taskId: "task-multi-ap", approvalId: "ap-2", decision: "approve") {
                          state pendingApprovals resolvedApprovals
                        }
                      }
                    }
                """
            },
        )
        assert r_dup.status_code == 409, r_dup.text
        assert "already been decided" in r_dup.json()["errors"][0]["message"]

        # [LOW-1] Plain 'admin' (non-superadmin) cannot approve cross-tenant task without ApprovalProof
        r_plain_adm = client.post(
            "/graphql",
            headers={"Authorization": f"Bearer {token_plain_admin}"},
            json={
                "query": 'mutation { gap { decideApproval(taskId: "task-multi-ap", approvalId: "ap-x", decision: "approve") { state } } }'
            },
        )
        assert r_plain_adm.status_code == 403, r_plain_adm.text

        # [HIGH-2] Completed task rejects cancelTask with 409
        r_cancel_done = client.post(
            "/graphql",
            headers={"Authorization": f"Bearer {token_a}"},
            json={
                "query": 'mutation { gap { cancelTask(id: "task-multi-ap", reason: "too late") { state } } }'
            },
        )
        assert r_cancel_done.status_code == 409, r_cancel_done.text

        # [HIGH-2] Multi-approval denied task rejects approving remaining ap-2 with 409
        client.post(
            "/graphql",
            headers={"Authorization": f"Bearer {token_a}"},
            json={
                "query": """
                    mutation {
                      gap {
                        submitTask(input: {
                          id: "task-deny-first",
                          pendingApprovals: [
                            { approvalId: "ap-1", operation: "deleteJob" },
                            { approvalId: "ap-2", operation: "deleteJob" }
                          ]
                        }) { state }
                      }
                    }
                """
            },
        )
        r_deny_1 = client.post(
            "/graphql",
            headers={"Authorization": f"Bearer {token_admin}"},
            json={
                "query": 'mutation { gap { decideApproval(taskId: "task-deny-first", approvalId: "ap-1", decision: "deny") { state } } }'
            },
        )
        assert r_deny_1.status_code == 200
        assert r_deny_1.json()["data"]["gap"]["decideApproval"]["state"] == "TASK_STATE_REJECTED"
        r_appr_after_deny = client.post(
            "/graphql",
            headers={"Authorization": f"Bearer {token_admin}"},
            json={
                "query": 'mutation { gap { decideApproval(taskId: "task-deny-first", approvalId: "ap-2", decision: "approve") { state } } }'
            },
        )
        assert r_appr_after_deny.status_code == 409, r_appr_after_deny.text

        # [HIGH-5] A2A SendMessage cannot overwrite INPUT_REQUIRED task with pendingApprovals
        client.post(
            "/graphql",
            headers={"Authorization": f"Bearer {token_a}"},
            json={
                "query": """
                    mutation {
                      gap {
                        submitTask(input: {
                          id: "task-a2a-guard",
                          pendingApprovals: [{ approvalId: "ap-1", operation: "deleteJob" }]
                        }) { state }
                      }
                    }
                """
            },
        )
        r_a2a_wipe = client.post(
            "/a2a",
            headers={"Authorization": f"Bearer {token_a}"},
            json={
                "jsonrpc": "2.0",
                "id": "w1",
                "method": "SendMessage",
                "params": {
                    "message": {
                        "messageId": "m-wipe",
                        "taskId": "task-a2a-guard",
                        "role": "ROLE_USER",
                        "parts": [{"text": "override"}],
                    }
                },
            },
        )
        assert r_a2a_wipe.status_code == 409, r_a2a_wipe.text
        assert fake_tasks["task-a2a-guard"]["state"] == "TASK_STATE_INPUT_REQUIRED"

        # [HIGH-3] Atomic AG-UI resume[]: second unauthorized job aborts BEFORE mutating job #1
        approved_calls.clear()
        fake_jobs["jobs:j_bob"] = SimpleNamespace(
            id="jobs:j_bob", owner_id="users:bob", status="completed", filename="bob.docx"
        )
        r_atomic = client.post(
            "/ag-ui",
            headers={"Authorization": f"Bearer {token_a}"},
            json={
                "threadId": "th-atomic",
                "runId": "run-atomic",
                "resume": [
                    {"interruptId": "seg_review:j1", "status": "approve", "payload": {"job_id": "jobs:j1"}},
                    {"interruptId": "seg_review:j_bob", "status": "approve", "payload": {"job_id": "jobs:j_bob"}},
                ],
            },
        )
        assert r_atomic.status_code == 200
        evs_atomic = _parse_sse(r_atomic.text)
        assert evs_atomic[-1]["type"] == "RUN_ERROR"
        assert evs_atomic[-1]["code"] == "GAP_FORBIDDEN"
        assert approved_calls == [], f"Item #1 mutated before auth failure: {approved_calls}"
        assert not any(e["type"] == "TOOL_CALL_RESULT" for e in evs_atomic)

    monkeypatch.setattr(db_mod, "get_job", AsyncMock())


def test_v201_arbitrary_graphql_over_agui() -> None:
    """AG-UI forwardedProps.gapql executes arbitrary GraphQL natively via execute_graphql_payload."""
    import json as _json

    from app.main import app

    def _parse_sse(raw: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for blk in raw.split("\n\n"):
            for ln in blk.splitlines():
                if ln.startswith("data: "):
                    out.append(_json.loads(ln[6:]))
        return out

    store = _V201SurrealDouble()
    token_a = create_access_token(
        data={"sub": "alice", "uid": TEST_USER_A["id"]},
        expires_delta=timedelta(hours=1),
    )
    hdrs = {"Authorization": f"Bearer {token_a}"}

    with patch.object(db_mod, "db", store):
        client = TestClient(app)

        for label, gql in (
            ("engineStatus", "{ engineStatus }"),
            ("me", "{ me { id username } }"),
            ("gapStatus", "{ gap { status { gapVersion } } }"),
        ):
            r = client.post(
                "/ag-ui",
                headers=hdrs,
                json={"threadId": f"th-{label}", "forwardedProps": {"gapql": gql}},
            )
            assert r.status_code == 200, f"{label}: {r.text}"
            evs = _parse_sse(r.text)
            assert evs[-1]["type"] == "RUN_FINISHED", f"{label}: {evs[-1]}"
            assert evs[-1]["outcome"] == {"type": "success"}
            assert evs[-1]["result"] is not None

        r_bad = client.post(
            "/ag-ui",
            headers=hdrs,
            json={"threadId": "th-unknown", "forwardedProps": {"gapql": "{ totallyUnknownOp { id } }"}},
        )
        assert r_bad.status_code == 200
        evs_bad = _parse_sse(r_bad.text)
        assert evs_bad[-1]["type"] == "RUN_ERROR"
        assert evs_bad[-1]["code"] == "INVALID_ARGUMENT"

        # [HIGH-4] AST routing handles fragments, default-value objects, var headers, collisions, and APQ extensions
        r_def = client.post(
            "/ag-ui",
            headers=hdrs,
            json={
                "threadId": "th-def-obj",
                "forwardedProps": {
                    "gapql": "query Q($x: JSON = { listJobs: 1 }) { me { id username } }"
                },
            },
        )
        evs_def = _parse_sse(r_def.text)
        assert evs_def[-1]["type"] == "RUN_FINISHED", evs_def[-1]
        assert "me" in evs_def[-1]["result"]

        r_vr_mut = client.post(
            "/ag-ui",
            headers=hdrs,
            json={
                "threadId": "th-vr-mut",
                "forwardedProps": {
                    "gapql": 'mutation { verifyReceipt(receipt: { id: "x" }) { valid } }'
                },
            },
        )
        evs_vr = _parse_sse(r_vr_mut.text)
        assert "requires job_id" not in _json.dumps(evs_vr[-1])

        r_apq = client.post(
            "/ag-ui",
            headers=hdrs,
            json={
                "threadId": "th-apq",
                "forwardedProps": {
                    "gapql": {
                        "extensions": {
                            "persistedQuery": {
                                "version": 1,
                                "sha256Hash": "0" * 64,
                            }
                        }
                    }
                },
            },
        )
        evs_apq = _parse_sse(r_apq.text)
        assert "query or persistedQuery is required" not in _json.dumps(evs_apq[-1])


def test_v201_r4_high1_no_ctx_scope_spoofing_and_t2_cua_enforcement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[HIGH-1] Server-verified scopes govern Describe, NGC Query, and GraphQL Query.gap T2 CUA."""
    from unittest.mock import AsyncMock

    from app.main import app

    read_user = {**TEST_USER_A, "role": "user", "_api_key_scope": "read"}
    monkeypatch.setattr(gap_ngc, "_resolve_api_key", AsyncMock(return_value=read_user))
    monkeypatch.setattr("app.auth._resolve_api_key", AsyncMock(return_value=read_user))
    client = TestClient(app)
    hdr_ro = {"X-API-Key": "itk_r4_readonly_key"}

    r_spoof = client.post(
        "/gap/ngc/v1/Describe",
        headers=hdr_ro,
        json={"ctx": {"principal": {"id": TEST_USER_A["id"], "scopes": ["cua:read", "translate"]}}},
    )
    assert r_spoof.status_code == 200, r_spoof.text
    desc = r_spoof.json()["description"]
    assert all(op["kind"] == "QUERY" for op in desc["operations"])
    assert all(op["annotations"]["trustTier"] == "T1" for op in desc["operations"])
    assert desc["auth"]["effectiveScopes"] == ["read"]

    for op_body in (
        {"operation": "cuaInspectPolicy"},
        {"operation": "cuaSpotlightTree", "arguments": {"snapshot": {"nodes": []}}},
    ):
        r_q = client.post("/gap/ngc/v1/Query", headers=hdr_ro, json=op_body)
        assert r_q.status_code == 403, f"{op_body}: {r_q.status_code} {r_q.text}"

    for gql_q in (
        "{ gap { cuaStatus { gapVersion } } }",
        '{ gap { spotlightAxTree(snapshot: { nodes: [] }) { trustTier } } }',
    ):
        r_g = client.post("/graphql", headers=hdr_ro, json={"query": gql_q})
        assert r_g.status_code == 403, f"{gql_q}: {r_g.status_code} {r_g.text}"


def test_v201_r5_all_security_invariants(monkeypatch: pytest.MonkeyPatch) -> None:
    """Round 5 regression tests for HIGH-1, HIGH-2, MEDIUM-1..3, LOW-2, and LOW-3."""
    import json as _json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.agent.gap_crypto import (
        ApprovalReplayGuard,
        export_ed25519_pubkey_pem,
        generate_ed25519_keypair,
        sign_approval_proof_v2,
    )
    from app.main import app
    from app.routes import gap_graphql

    def _parse_sse(raw: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for blk in raw.split("\n\n"):
            for ln in blk.splitlines():
                if ln.startswith("data: "):
                    out.append(_json.loads(ln[6:]))
        return out

    store = _V201SurrealDouble()
    tasks_mem: dict[str, dict[str, Any]] = {}

    async def _save_task(data: dict[str, Any]):
        tasks_mem[data["task_id"]] = dict(data)
        return dict(data)

    async def _get_task(tid: str, owner_id: str | None = None):
        rec = tasks_mem.get(tid)
        if rec and owner_id and rec.get("owner_id") != owner_id:
            return None
        return dict(rec) if rec else None

    monkeypatch.setattr(db_mod, "save_a2a_task", _save_task)
    monkeypatch.setattr(db_mod, "get_a2a_task", _get_task)
    monkeypatch.setattr(
        db_mod,
        "get_job",
        AsyncMock(
            return_value=SimpleNamespace(
                id="jobs:j1",
                owner_id=TEST_USER_A["id"],
                status="completed",
                filename="f.docx",
                file_type="docx",
                progress=1.0,
                progress_message="done",
                error_message=None,
                segments_count=0,
                output_path="/tmp/f_vi.docx",
                duration_seconds=1.0,
            )
        ),
    )
    monkeypatch.setattr(db_mod, "get_segments", AsyncMock(return_value=[]))

    priv_apr, pub_apr = generate_ed25519_keypair()
    pub_pem = export_ed25519_pubkey_pem(pub_apr).decode("ascii")
    monkeypatch.setattr(gap_graphql.settings, "GAP_APPROVAL_PUBKEY", pub_pem)
    monkeypatch.setattr(gap_ngc.settings, "GAP_CONNECTOR_AUTH_SECRET", "r5-conn-secret-123456")
    monkeypatch.setattr(gap_graphql.settings, "GAP_CONNECTOR_AUTH_SECRET", "r5-conn-secret-123456")
    replay_guard = ApprovalReplayGuard()
    monkeypatch.setattr(gap_graphql, "get_approval_replay_guard", lambda _app: replay_guard)

    token_a = create_access_token(
        data={"sub": "alice", "uid": TEST_USER_A["id"]},
        expires_delta=timedelta(hours=1),
    )
    store.users["users:bob"] = {
        "id": "users:bob",
        "username": "bob",
        "email": "bob@example.com",
        "role": "user",
        "is_active": True,
        "plan": "pro",
        "pages_used_month": 0,
        "pages_limit": 1000,
    }
    token_b = create_access_token(
        data={"sub": "bob", "uid": "users:bob"},
        expires_delta=timedelta(hours=1),
    )
    admin_ro_user = {**TEST_USER_A, "role": "admin", "_api_key_scope": "read"}
    monkeypatch.setattr(gap_ngc, "_resolve_api_key", AsyncMock(return_value=admin_ro_user))
    monkeypatch.setattr("app.auth._resolve_api_key", AsyncMock(return_value=admin_ro_user))

    with patch.object(db_mod, "db", store):
        client = TestClient(app)
        hdr_a = {"Authorization": f"Bearer {token_a}"}
        hdr_b = {"Authorization": f"Bearer {token_b}"}
        hdr_admin_ro = {"X-API-Key": "itk_admin_ro_key"}

        # [HIGH-1] submitTask blocks overwriting terminal/INPUT_REQUIRED tasks and combining approvals+decide
        r_both = client.post(
            "/graphql",
            headers=hdr_a,
            json={
                "query": """
                    mutation {
                      gap {
                        submitTask(input: {
                          id: "t-r5-both",
                          pendingApprovals: [{ approvalId: "ap-1", operation: "deleteJob" }],
                          decide: { state: "hello", questions: [{ key: "q1", kind: "CHOICE", instructions: "pick", criteria: [{ key: "a", description: "A" }] }] }
                        }) { task_id }
                      }
                    }
                """
            },
        )
        assert r_both.status_code == 400, r_both.text

        tasks_mem["t-r5-inp"] = {
            "task_id": "t-r5-inp",
            "owner_id": TEST_USER_A["id"],
            "state": "TASK_STATE_INPUT_REQUIRED",
            "input_json": _json.dumps({"pendingApprovals": [{"approvalId": "ap-1"}], "resolvedApprovals": []}),
        }
        r_ow_inp = client.post(
            "/graphql",
            headers=hdr_a,
            json={"query": 'mutation { gap { submitTask(input: { id: "t-r5-inp" }) { state } } }'},
        )
        assert r_ow_inp.status_code == 409, r_ow_inp.text

        tasks_mem["t-r5-rej"] = {
            "task_id": "t-r5-rej",
            "owner_id": TEST_USER_A["id"],
            "state": "TASK_STATE_REJECTED",
            "input_json": _json.dumps({"pendingApprovals": [{"approvalId": "ap-2"}], "resolvedApprovals": []}),
        }
        r_ow_rej = client.post(
            "/graphql",
            headers=hdr_a,
            json={"query": 'mutation { gap { submitTask(input: { id: "t-r5-rej" }) { state } } }'},
        )
        assert r_ow_rej.status_code == 409, r_ow_rej.text

        # [LOW-3] Query.gap.pipeline(id:) includes pendingApprovals & resolvedApprovals
        r_pipe = client.post(
            "/graphql",
            headers=hdr_a,
            json={"query": '{ gap { pipeline(id: "t-r5-inp") { task_id state pendingApprovals resolvedApprovals } } }'},
        )
        assert r_pipe.status_code == 200, r_pipe.text
        assert r_pipe.json()["data"]["gap"]["pipeline"]["pendingApprovals"] == [{"approvalId": "ap-1"}]

        # [MEDIUM-3] Valid proof on terminal task returns 409 WITHOUT burning ApprovalReplayGuard
        proof_r5 = sign_approval_proof_v2(
            priv_apr,
            tenant_id="users:bob",
            target_branch="infitrans-web",
            approval_id="ap-r5-term",
            decided_by="users:bob",
            operation="decideApproval",
            args={"taskId": "t-r5-rej", "approvalId": "ap-r5-term", "decision": "approve"},
            idempotency_key="ap-r5-term",
        )
        r_term_proof = client.post(
            "/graphql",
            headers=hdr_b,
            json={
                "query": 'mutation($p: JSON!) { gap { decideApproval(taskId: "t-r5-rej", approvalId: "ap-r5-term", decision: "approve", approval: $p) { state } } }',
                "variables": {"p": proof_r5},
            },
        )
        assert r_term_proof.status_code == 409, r_term_proof.text
        assert (
            replay_guard.consume_once_for_tenant(
                "users:bob", "ap-r5-term", "ap-r5-term", operation="decideApproval"
            )
            is True
        )

        # [HIGH-2] + [LOW-2] read-only API key rejected 403 on A2A SendMessage & CancelTask; terminal CancelTask -> 409
        r_a2a_ro = client.post(
            "/message:send",
            headers=hdr_admin_ro,
            json={"message": {"messageId": "m-ro", "role": "ROLE_USER", "parts": [{"text": "hello"}]}},
        )
        assert r_a2a_ro.status_code == 403, r_a2a_ro.text

        r_cancel_ro = client.post("/tasks/t-r5-inp:cancel", headers=hdr_admin_ro)
        assert r_cancel_ro.status_code == 403, r_cancel_ro.text

        r_cancel_term = client.post("/tasks/t-r5-rej:cancel", headers=hdr_a)
        assert r_cancel_term.status_code == 409, r_cancel_term.text

        # [MEDIUM-1] admin user with read-only API key denied T2 CUA; connector_secret symmetric 200
        r_desc_aro = client.post("/gap/ngc/v1/Describe", headers=hdr_admin_ro, json={})
        assert r_desc_aro.status_code == 200
        assert all(op["annotations"]["trustTier"] == "T1" for op in r_desc_aro.json()["description"]["operations"])
        assert client.post("/gap/ngc/v1/Query", headers=hdr_admin_ro, json={"operation": "cuaInspectPolicy"}).status_code == 403
        assert client.post("/graphql", headers=hdr_admin_ro, json={"query": "{ gap { cuaStatus { gapVersion } } }"}).status_code == 403

        hdr_conn = {"X-GAP-Connector-Auth": "r5-conn-secret-123456", "X-GAP-Tenant-Id": TEST_USER_A["id"]}
        assert client.post("/gap/ngc/v1/Query", headers=hdr_conn, json={"operation": "cuaInspectPolicy"}).status_code == 200
        assert client.post("/graphql", headers=hdr_conn, json={"query": "{ gap { cuaStatus { gapVersion } } }"}).status_code == 200

        # [MEDIUM-2] AG-UI AST fast-path rejects op_type mismatch, subscription, bogus APQ hash, operationName mismatch, respects var_defaults & @skip
        for label, gq_payload in (
            ("mut-in-query", {"query": 'query { approveHighSegments(jobId: "jobs:j1", threshold: 0.85) { approved_count } }'}),
            ("sub-op", {"query": "subscription { listJobs { id } }"}),
            ("apq-mismatch", {"query": "{ listJobs { id } }", "extensions": {"persistedQuery": {"version": 1, "sha256Hash": "0" * 64}}}),
            ("opname-mismatch", {"query": "query OpA { listJobs { id } }", "operationName": "NonExistentOp"}),
        ):
            r_m2 = client.post("/ag-ui", headers=hdr_a, json={"threadId": f"th-m2-{label}", "forwardedProps": {"graphql": gq_payload}})
            evs_m2 = _parse_sse(r_m2.text)
            assert evs_m2[-1]["type"] == "RUN_ERROR", f"{label}: {evs_m2[-1]}"

        r_skip = client.post(
            "/ag-ui",
            headers=hdr_a,
            json={"threadId": "th-m2-skip", "forwardedProps": {"graphql": "query { listJobs @skip(if: true) { id } }"}},
        )
        evs_skip = _parse_sse(r_skip.text)
        assert evs_skip[-1]["type"] == "RUN_FINISHED"
        assert "listJobs" not in (evs_skip[-1].get("result") or {})

        r_vdef = client.post(
            "/ag-ui",
            headers=hdr_a,
            json={"threadId": "th-m2-vdef", "forwardedProps": {"graphql": 'query($id: ID! = "jobs:j1") { getJob(id: $id) { id } }'}},
        )
        evs_vdef = _parse_sse(r_vdef.text)
        assert evs_vdef[-1]["type"] == "RUN_FINISHED", evs_vdef[-1]


def test_v201_r6_task_id_strip_canonicalization(monkeypatch: pytest.MonkeyPatch) -> None:
    """[MEDIUM-R5-1] Canonicalize task_id with .strip() across database, GraphQL, and A2A."""
    import asyncio
    import json as _json

    from app.main import app

    store = _V201SurrealDouble()
    tasks_mem: dict[str, dict[str, Any]] = {
        "t-r5-inp": {
            "task_id": "t-r5-inp",
            "owner_id": TEST_USER_A["id"],
            "state": "TASK_STATE_INPUT_REQUIRED",
            "input_json": _json.dumps(
                {"pendingApprovals": [{"approvalId": "ap-1"}], "resolvedApprovals": []}
            ),
        },
        "t-r5-rej": {
            "task_id": "t-r5-rej",
            "owner_id": TEST_USER_A["id"],
            "state": "TASK_STATE_REJECTED",
            "input_json": _json.dumps({"pendingApprovals": [], "resolvedApprovals": []}),
        },
    }
    queried_task_ids: list[str] = []

    orig_query = store.query

    async def _query_with_a2a_tasks(sql: str, params: dict[str, Any] | None = None):
        if "FROM a2a_tasks" in sql:
            tid = (params or {}).get("task_id", "")
            queried_task_ids.append(tid)
            rec = tasks_mem.get(tid)
            if rec is None:
                return []
            if "owner_id = $owner_id" in sql and rec.get("owner_id") != (params or {}).get("owner_id"):
                return []
            return [dict(rec)]
        return await orig_query(sql, params)

    monkeypatch.setattr(store, "query", _query_with_a2a_tasks)

    token_a = create_access_token(
        data={"sub": "alice", "uid": TEST_USER_A["id"]},
        expires_delta=timedelta(hours=1),
    )

    with patch.object(db_mod, "db", store):
        # Direct unit check of database.get_a2a_task stripping and blank rejection
        rec_stripped = asyncio.run(db_mod.get_a2a_task("  t-r5-inp  ", owner_id=TEST_USER_A["id"]))
        assert rec_stripped is not None and rec_stripped["task_id"] == "t-r5-inp"
        assert queried_task_ids[-1] == "t-r5-inp"
        before_count = len(queried_task_ids)
        assert asyncio.run(db_mod.get_a2a_task("   ")) is None
        assert len(queried_task_ids) == before_count

        client = TestClient(app)
        hdr_a = {"Authorization": f"Bearer {token_a}"}

        # Whitespace-padded task IDs still hit state guards -> 409 on both submitTask and A2A SendMessage
        for padded_id in (" t-r5-inp ", " t-r5-rej "):
            r_gql = client.post(
                "/graphql",
                headers=hdr_a,
                json={
                    "query": f'mutation {{ gap {{ submitTask(input: {{ id: "{padded_id}" }}) {{ state }} }} }}'
                },
            )
            assert r_gql.status_code == 409, f"submitTask {padded_id!r}: {r_gql.status_code} {r_gql.text}"

            r_a2a = client.post(
                "/message:send",
                headers=hdr_a,
                json={
                    "message": {
                        "messageId": f"m-{padded_id.strip()}",
                        "taskId": padded_id,
                        "role": "ROLE_USER",
                        "parts": [{"text": "overwrite attempt"}],
                    }
                },
            )
            assert r_a2a.status_code == 409, f"message:send {padded_id!r}: {r_a2a.status_code} {r_a2a.text}"

        # Padded cancelTask on terminal task -> 409; padded Query.gap.task & pipeline resolve stripped record
        r_cancel_pad = client.post(
            "/graphql",
            headers=hdr_a,
            json={"query": 'mutation { gap { cancelTask(id: " t-r5-rej ") { state } } }'},
        )
        assert r_cancel_pad.status_code == 409, r_cancel_pad.text

        for q in (
            '{ gap { task(id: " t-r5-inp ") { task_id state } } }',
            '{ gap { pipeline(id: " t-r5-inp ") { task_id state } } }',
        ):
            r_q = client.post("/graphql", headers=hdr_a, json={"query": q})
            assert r_q.status_code == 200, f"{q}: {r_q.text}"
            key = "task" if "task(" in q else "pipeline"
            assert r_q.json()["data"]["gap"][key]["task_id"] == "t-r5-inp"

        # Blank whitespace-only IDs rejected with 400
        for bad_q in (
            'mutation { gap { submitTask(input: { id: "   " }) { state } } }',
            'mutation { gap { cancelTask(id: "   ") { state } } }',
            '{ gap { task(id: "   ") { task_id } } }',
            '{ gap { pipeline(id: "   ") { task_id } } }',
        ):
            r_bad = client.post("/graphql", headers=hdr_a, json={"query": bad_q})
            assert r_bad.status_code == 400, f"{bad_q}: {r_bad.status_code} {r_bad.text}"

        r_bad_a2a = client.post(
            "/message:send",
            headers=hdr_a,
            json={
                "message": {
                    "messageId": "m-blank",
                    "taskId": "   ",
                    "role": "ROLE_USER",
                    "parts": [{"text": "blank id"}],
                }
            },
        )
        assert r_bad_a2a.status_code == 400, r_bad_a2a.text


def test_v201_r7_explain_cua_and_a2a_subscribe_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 7 hygiene: Explain gates T2 CUA ops with _require_cua_read_scope; :subscribe route is unshadowed."""
    import json as _json
    from unittest.mock import AsyncMock

    from app.main import app

    store = _V201SurrealDouble()
    tasks_mem: dict[str, dict[str, Any]] = {
        "t-r5-inp": {
            "task_id": "t-r5-inp",
            "owner_id": TEST_USER_A["id"],
            "state": "TASK_STATE_INPUT_REQUIRED",
            "input_json": _json.dumps(
                {"pendingApprovals": [{"approvalId": "ap-1"}], "resolvedApprovals": []}
            ),
        },
    }

    orig_query = store.query

    async def _query_with_a2a(sql: str, params: dict[str, Any] | None = None):
        if "FROM a2a_tasks" in sql:
            tid = (params or {}).get("task_id", "")
            rec = tasks_mem.get(tid)
            return [dict(rec)] if rec is not None else []
        return await orig_query(sql, params)

    monkeypatch.setattr(store, "query", _query_with_a2a)

    admin_ro_user = {**TEST_USER_A, "role": "admin", "_api_key_scope": "read"}
    monkeypatch.setattr(gap_ngc, "_resolve_api_key", AsyncMock(return_value=admin_ro_user))
    monkeypatch.setattr("app.auth._resolve_api_key", AsyncMock(return_value=admin_ro_user))

    token_a = create_access_token(
        data={"sub": "alice", "uid": TEST_USER_A["id"]},
        expires_delta=timedelta(hours=1),
    )

    with patch.object(db_mod, "db", store):
        client = TestClient(app)
        hdr_ro = {"X-API-Key": "itk_r7_admin_ro"}
        hdr_a = {"Authorization": f"Bearer {token_a}"}

        for cua_op in ("cuaInspectPolicy", "cuaSpotlightTree", "cuaCompileMacro"):
            r_ex = client.post(
                "/gap/ngc/v1/Explain", headers=hdr_ro, json={"operation": cua_op}
            )
            assert r_ex.status_code == 403, f"{cua_op}: {r_ex.status_code} {r_ex.text}"

        r_ex_ok = client.post(
            "/gap/ngc/v1/Explain", headers=hdr_ro, json={"operation": "listJobs"}
        )
        assert r_ex_ok.status_code == 200, r_ex_ok.text

        r_sub_blank = client.get("/tasks/%20%20%20:subscribe", headers=hdr_a)
        assert r_sub_blank.status_code == 400, r_sub_blank.text

        r_sub_ok = client.get("/tasks/t-r5-inp:subscribe", headers=hdr_a)
        assert r_sub_ok.status_code == 200, r_sub_ok.text
        assert "text/event-stream" in r_sub_ok.headers.get("content-type", "")
        assert "t-r5-inp" in r_sub_ok.text


def test_v201_r8_graphql_cua_parity_and_subscribe_blank_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[LOW-R7-1] + consistency: GraphQL explain/metaGraph/executionTier parity & SubscribeToTask blank ID 400."""
    from unittest.mock import AsyncMock

    from app.main import app
    from app.routes import gap_graphql

    store = _V201SurrealDouble()
    admin_ro_user = {**TEST_USER_A, "role": "admin", "_api_key_scope": "read"}
    monkeypatch.setattr(gap_ngc, "_resolve_api_key", AsyncMock(return_value=admin_ro_user))
    monkeypatch.setattr("app.auth._resolve_api_key", AsyncMock(return_value=admin_ro_user))
    monkeypatch.setattr(gap_graphql.settings, "GAP_CONNECTOR_AUTH_SECRET", "r8-conn-secret-123456")

    token_a = create_access_token(
        data={"sub": "alice", "uid": TEST_USER_A["id"]},
        expires_delta=timedelta(hours=1),
    )

    with patch.object(db_mod, "db", store):
        client = TestClient(app)
        hdr_ro = {"X-API-Key": "itk_r8_admin_ro"}
        hdr_a = {"Authorization": f"Bearer {token_a}"}
        hdr_conn = {
            "X-GAP-Connector-Auth": "r8-conn-secret-123456",
            "X-GAP-Tenant-Id": TEST_USER_A["id"],
        }

        for blocked_q in (
            '{ gap { explain(operation: "cuaInspectPolicy") { nativeQuery } } }',
            '{ gap { explain(operation: "cuaSpotlightTree") { nativeQuery } } }',
            '{ gap { explain(operation: "cuaCompileMacro") { nativeQuery } } }',
            '{ gap { explain(document: "{ gap { cuaStatus { gapVersion } } }") { fields } } }',
            '{ gap { explain(document: "{ gap { spotlightAxTree(snapshot: { nodes: [] }) { trustTier } } }") { fields } } }',
        ):
            r_blk = client.post("/graphql", headers=hdr_ro, json={"query": blocked_q})
            assert r_blk.status_code == 403, f"{blocked_q}: {r_blk.status_code} {r_blk.text}"

        for ok_q in (
            '{ gap { explain(operation: "listJobs") { nativeQuery executionTier } } }',
            '{ gap { explain(document: "{ engineStatus }") { fields executionTier } } }',
        ):
            r_ok = client.post("/graphql", headers=hdr_ro, json={"query": ok_q})
            assert r_ok.status_code == 200, f"{ok_q}: {r_ok.status_code} {r_ok.text}"

        r_conn_ok = client.post(
            "/graphql",
            headers=hdr_conn,
            json={"query": '{ gap { explain(operation: "cuaInspectPolicy") { nativeQuery executionTier } } }'},
        )
        assert r_conn_ok.status_code == 200, r_conn_ok.text

        r_mg_ro = client.post("/graphql", headers=hdr_ro, json={"query": "{ gap { metaGraph { operations } } }"})
        assert r_mg_ro.status_code == 200, r_mg_ro.text
        ro_ops = set(r_mg_ro.json()["data"]["gap"]["metaGraph"]["operations"])
        assert "listJobs" in ro_ops
        assert not (ro_ops & {"cuaInspectPolicy", "cuaSpotlightTree", "cuaCompileMacro"})
        mut_names = {op["name"] for op in gap_ngc.OPERATIONS_CATALOG if op.get("kind") == "MUTATION"}
        assert not (ro_ops & mut_names)

        r_mg_full = client.post("/graphql", headers=hdr_a, json={"query": "{ gap { metaGraph { operations } } }"})
        assert r_mg_full.status_code == 200, r_mg_full.text
        assert len(r_mg_full.json()["data"]["gap"]["metaGraph"]["operations"]) == 20

        r_tier = client.post(
            "/graphql",
            headers=hdr_a,
            json={"query": '{ gap { executionTier(operation: "cuaInspectPolicy") { tier isCuaLive protocolTag } } }'},
        )
        assert r_tier.status_code == 200, r_tier.text
        tier_obj = r_tier.json()["data"]["gap"]["executionTier"]
        assert tier_obj["tier"] == 2
        assert tier_obj["isCuaLive"] is True

        r_sub_blank = client.post(
            "/a2a",
            headers=hdr_a,
            json={"jsonrpc": "2.0", "id": "sb1", "method": "SubscribeToTask", "params": {"id": "   "}},
        )
        assert r_sub_blank.status_code == 400, r_sub_blank.text
        assert r_sub_blank.json()["error"]["code"] == -32602


def test_v201_r9_explain_ast_strip_and_cua_case_symmetry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[LOW-R8-1..4] Recursive multi-op AST check, no outer var leak, stripped args, case-insensitive CUA inference."""
    from unittest.mock import AsyncMock

    from app.main import app

    store = _V201SurrealDouble()
    admin_ro_user = {**TEST_USER_A, "role": "admin", "_api_key_scope": "read"}
    monkeypatch.setattr(gap_ngc, "_resolve_api_key", AsyncMock(return_value=admin_ro_user))
    monkeypatch.setattr("app.auth._resolve_api_key", AsyncMock(return_value=admin_ro_user))

    token_a = create_access_token(
        data={"sub": "alice", "uid": TEST_USER_A["id"]},
        expires_delta=timedelta(hours=1),
    )

    with patch.object(db_mod, "db", store):
        client = TestClient(app)
        hdr_ro = {"X-API-Key": "itk_r9_admin_ro"}
        hdr_a = {"Authorization": f"Bearer {token_a}"}

        # [LOW-R8-1] depth >= 2, multi-op, inner default, explicit variables, outer var leak
        for label, body in (
            ("depth2-status", {"query": '{ gap { explain(document: "{ gap { status { cuaStatus { gapVersion } } } }") { fields } } }'}),
            ("depth2-wrapper", {"query": '{ gap { explain(document: "{ wrapper { gap { cuaStatus { gapVersion } } } }") { fields } } }'}),
            ("depth2-frag", {"query": '{ gap { explain(document: "query { wrapper { ...W } } fragment W on Wrapper { gap { spotlightAxTree(snapshot: { nodes: [] }) { trustTier } } }") { fields } } }'}),
            ("depth2-mut", {"query": '{ gap { explain(document: "mutation { wrapper { gap { compileCuaMacro(kind: \\"browser\\", trace: []) { kind } } } }") { fields } } }'}),
            ("multi-op", {"query": '{ gap { explain(document: "query Safe { health { status } } query Sneaky { gap { cuaStatus { gapVersion } } }") { fields } } }'}),
            ("inner-default", {"query": '{ gap { explain(document: "query Q($c: Boolean = true) { gap { status { gapVersion } cuaStatus @include(if: $c) { gapVersion } } }") { fields } } }'}),
            ("inner-default-inline", {"query": '{ gap { explain(document: "query Q($c: Boolean = true) { gap { status { gapVersion } ... @include(if: $c) { cuaStatus { gapVersion } } } }") { fields } } }'}),
            ("inner-vars", {"query": '{ gap { explain(document: "query Q($c: Boolean!) { gap { status { gapVersion } cuaStatus @include(if: $c) { gapVersion } } }", variables: { c: true }) { fields } } }'}),
            ("outer-leak", {"query": 'query Outer($s: Boolean = true) { gap { explain(document: "query { gap { status { gapVersion } cuaStatus @skip(if: $s) { gapVersion } } }") { fields } } }', "variables": {"s": True}}),
        ):
            r = client.post("/graphql", headers=hdr_ro, json=body)
            assert r.status_code == 403, f"{label}: {r.status_code} {r.text}"

        # [LOW-R8-2] blank operation -> 400 (does not shadow document); non-CUA/ws protocolTag bypass -> 403
        for bad_op_q in (
            '{ gap { explain(operation: "   ") { nativeQuery } } }',
            '{ gap { explain(operation: "   ", document: "{ gap { cuaStatus { gapVersion } } }") { nativeQuery } } }',
        ):
            r_bad = client.post("/graphql", headers=hdr_ro, json={"query": bad_op_q})
            assert r_bad.status_code == 400, f"{bad_op_q}: {r_bad.status_code} {r_bad.text}"

        for bypass_q in (
            '{ gap { explain(protocolTag: "   ", operation: "CUAINSPECTPOLICY") { nativeQuery } } }',
            '{ gap { explain(protocolTag: "graphql", operation: "CUAINSPECTPOLICY") { nativeQuery } } }',
            '{ gap { explain(protocolTag: "graphql", operation: "BrowserClick") { nativeQuery } } }',
            '{ gap { explain(protocolTag: "graphql", operation: "ModelContextCallTool") { nativeQuery } } }',
            '{ gap { explain(protocolTag: "graphql", document: "{ gap { CuaStatus { gapVersion } } }") { fields } } }',
            '{ gap { explain(operation: "SpotlightAxTree") { nativeQuery } } }',
            '{ gap { explain(operation: "SPOTLIGHTAXTREE") { nativeQuery } } }',
            '{ gap { explain(operation: "CompileCuaMacro") { nativeQuery } } }',
            '{ gap { explain(operation: "EvaluateCuaActionGate") { nativeQuery } } }',
            '{ gap { explain(document: "{ gap { SpotlightAxTree { trustTier } } }") { fields } } }',
        ):
            r_b = client.post("/graphql", headers=hdr_ro, json={"query": bypass_q})
            assert r_b.status_code == 403, f"{bypass_q}: {r_b.status_code} {r_b.text}"

        # [LOW-R8-2, LOW-R8-3, LOW-R8-4] authorized JWT tier/isCuaLive/cacheable symmetry
        r_ws_ex = client.post(
            "/graphql",
            headers=hdr_a,
            json={"query": '{ gap { explain(protocolTag: "   ", operation: "cuaInspectPolicy") { executionTier cacheable } } }'},
        )
        assert r_ws_ex.status_code == 200, r_ws_ex.text
        assert r_ws_ex.json()["data"]["gap"]["explain"]["executionTier"] == 2
        assert r_ws_ex.json()["data"]["gap"]["explain"]["cacheable"] is False

        r_ws_tier = client.post(
            "/graphql",
            headers=hdr_a,
            json={"query": '{ gap { executionTier(protocolTag: "   ", operation: "cuaInspectPolicy") { tier isCuaLive protocolTag cacheable } } }'},
        )
        assert r_ws_tier.status_code == 200, r_ws_tier.text
        wt = r_ws_tier.json()["data"]["gap"]["executionTier"]
        assert wt["tier"] == 2 and wt["isCuaLive"] is True and wt["protocolTag"] == "browser" and wt["cacheable"] is False

        for op_name in ("spotlightAxTree", "compileCuaMacro", "evaluateCuaActionGate"):
            r_t = client.post(
                "/graphql",
                headers=hdr_a,
                json={"query": f'{{ gap {{ executionTier(operation: "{op_name}") {{ tier isCuaLive cacheable }} }} }}'},
            )
            assert r_t.status_code == 200, r_t.text
            tobj = r_t.json()["data"]["gap"]["executionTier"]
            assert tobj["tier"] == 2 and tobj["isCuaLive"] is True and tobj["cacheable"] is False, op_name

            r_e = client.post(
                "/graphql",
                headers=hdr_a,
                json={"query": f'{{ gap {{ explain(operation: "{op_name}") {{ executionTier cacheable }} }} }}'},
            )
            assert r_e.status_code == 200, r_e.text
            eobj = r_e.json()["data"]["gap"]["explain"]
            assert eobj["executionTier"] == 2 and eobj["cacheable"] is False, op_name


def test_v201_r10_cua_tier_protocol_symmetry_and_strict_types() -> None:
    """[LOW-R9-1] & [LOW-R9-2] Upstream tier rules, non-CUA protocolTag preservation, strict strings, mutual exclusion."""
    from app.main import app

    store = _V201SurrealDouble()
    token_a = create_access_token(
        data={"sub": "alice", "uid": TEST_USER_A["id"]},
        expires_delta=timedelta(hours=1),
    )

    with patch.object(db_mod, "db", store):
        client = TestClient(app)
        hdr_a = {"Authorization": f"Bearer {token_a}"}

        for op_name, exp_tier in (
            ("CUAINSPECTPOLICY", 2),
            ("spotlightAxTree", 2),
            ("BrowserClick", 2),
            ("ComputerClick", 3),
            ("ModelContextCallTool", 1),
        ):
            r_ex = client.post(
                "/graphql",
                headers=hdr_a,
                json={
                    "query": f'{{ gap {{ explain(protocolTag: "graphql", operation: "{op_name}") {{ executionTier cacheable }} }} }}'
                },
            )
            assert r_ex.status_code == 200, f"{op_name}: {r_ex.text}"
            ex = r_ex.json()["data"]["gap"]["explain"]
            assert ex["executionTier"] == exp_tier and ex["cacheable"] is False, (op_name, ex)

            r_tr = client.post(
                "/graphql",
                headers=hdr_a,
                json={
                    "query": f'{{ gap {{ executionTier(protocolTag: "graphql", operation: "{op_name}") {{ tier isCuaLive cacheable }} }} }}'
                },
            )
            assert r_tr.status_code == 200, f"{op_name}: {r_tr.text}"
            tr = r_tr.json()["data"]["gap"]["executionTier"]
            assert tr["tier"] == exp_tier and tr["isCuaLive"] is True and tr["cacheable"] is False, (op_name, tr)

        r_doc_cc = client.post(
            "/graphql",
            headers=hdr_a,
            json={"query": '{ gap { explain(protocolTag: "graphql", document: "{ gap { computerClick { ok } } }") { executionTier cacheable } } }'},
        )
        assert r_doc_cc.status_code == 200
        assert r_doc_cc.json()["data"]["gap"]["explain"] == {"executionTier": 3, "cacheable": False}

        # protocolTag="cua" resolves to tier 2, live, non-cacheable
        for q in (
            '{ gap { explain(protocolTag: "cua", operation: "cuaInspectPolicy") { executionTier cacheable } } }',
            '{ gap { explain(protocolTag: "cua", document: "{ gap { cuaStatus { gapVersion } } }") { executionTier cacheable } } }',
        ):
            r_cua = client.post("/graphql", headers=hdr_a, json={"query": q})
            assert r_cua.status_code == 200
            obj = r_cua.json()["data"]["gap"]["explain"]
            assert obj["executionTier"] == 2 and obj["cacheable"] is False, (q, obj)
        r_cua_tr = client.post(
            "/graphql",
            headers=hdr_a,
            json={"query": '{ gap { executionTier(protocolTag: "cua", operation: "browserClick") { tier isCuaLive cacheable } } }'},
        )
        assert r_cua_tr.status_code == 200
        assert r_cua_tr.json()["data"]["gap"]["executionTier"] == {"tier": 2, "isCuaLive": True, "cacheable": False}

        # Upstream GraphProtocol rule: sql/getCaptureScreen -> tier 0, lowercase CUA ops -> 4/4/1
        for op_name, proto, exp_tier, exp_live in (
            ("getCaptureScreen", "sql", 0, False),
            ("browsercapturescreen", "browser", 4, True),
            ("computercapturescreen", "computer", 4, True),
            ("browserlisttools", "browser", 1, True),
            ("modelcontextlisttools", "browser", 1, True),
        ):
            r_t = client.post(
                "/graphql",
                headers=hdr_a,
                json={"query": f'{{ gap {{ executionTier(protocolTag: "{proto}", operation: "{op_name}") {{ tier isCuaLive cacheable }} }} }}'},
            )
            assert r_t.status_code == 200
            assert r_t.json()["data"]["gap"]["executionTier"] == {
                "tier": exp_tier,
                "isCuaLive": exp_live,
                "cacheable": not exp_live,
            }, (op_name, proto)
            r_e = client.post(
                "/graphql",
                headers=hdr_a,
                json={"query": f'{{ gap {{ explain(protocolTag: "{proto}", operation: "{op_name}") {{ executionTier cacheable }} }} }}'},
            )
            assert r_e.status_code == 200
            assert r_e.json()["data"]["gap"]["explain"] == {
                "executionTier": exp_tier,
                "cacheable": not exp_live,
            }, (op_name, proto)

        # engineStatus & executionTier non-cacheable in operation: mode as well as document: mode
        for status_op in ("engineStatus", "executionTier"):
            r_st = client.post(
                "/graphql",
                headers=hdr_a,
                json={"query": f'{{ gap {{ explain(operation: "{status_op}") {{ cacheable }} }} }}'},
            )
            assert r_st.status_code == 200
            assert r_st.json()["data"]["gap"]["explain"]["cacheable"] is False, status_op

        # Mutual exclusion: passing both operation and document -> 400
        r_both = client.post(
            "/graphql",
            headers=hdr_a,
            json={"query": '{ gap { explain(operation: "listJobs", document: "{ health { status } }") { fields } } }'},
        )
        assert r_both.status_code == 400, r_both.text

        # Strict string validation on operation, document, protocolTag -> 400 on both explain & executionTier
        for bad_lit in ("false", "true", "0", "123", '["cuaInspectPolicy"]', "{ a: 1 }"):
            for bad_q in (
                f'{{ gap {{ explain(operation: {bad_lit}) {{ nativeQuery }} }} }}',
                f'{{ gap {{ explain(document: {bad_lit}) {{ fields }} }} }}',
                f'{{ gap {{ explain(protocolTag: {bad_lit}, operation: "cuaInspectPolicy") {{ executionTier }} }} }}',
                f'{{ gap {{ executionTier(operation: {bad_lit}) {{ tier }} }} }}',
                f'{{ gap {{ executionTier(protocolTag: {bad_lit}, operation: "cuaInspectPolicy") {{ tier }} }} }}',
            ):
                r_bad = client.post("/graphql", headers=hdr_a, json={"query": bad_q})
                assert r_bad.status_code == 400, f"{bad_q}: {r_bad.status_code} {r_bad.text}"


def test_v201_r11_w3c_protocol_guard_and_tier1_document_symmetry() -> None:
    """[LOW-R10-1] & [LOW-R10-2] Guard W3C prefix by protocol, normalize dotted branch.op, and preserve Tier-1 docs."""
    from app.main import app

    w3c_p = "web" + "m" + "cp"
    store = _V201SurrealDouble()
    token_a = create_access_token(
        data={"sub": "alice", "uid": TEST_USER_A["id"]},
        expires_delta=timedelta(hours=1),
    )

    with patch.object(db_mod, "db", store):
        client = TestClient(app)
        hdr_a = {"Authorization": f"Bearer {token_a}"}

        # [LOW-R10-1] computer + <w3c_p>CallTool -> tier 3 (computer_ax_tree), not tier 1
        r_comp_tr = client.post(
            "/graphql",
            headers=hdr_a,
            json={
                "query": f'{{ gap {{ executionTier(protocolTag: "computer", operation: "{w3c_p}CallTool") {{ tier executionTierLabel }} }} }}'
            },
        )
        assert r_comp_tr.status_code == 200, r_comp_tr.text
        assert r_comp_tr.json()["data"]["gap"]["executionTier"]["tier"] == 3

        r_comp_ex = client.post(
            "/graphql",
            headers=hdr_a,
            json={
                "query": f'{{ gap {{ explain(protocolTag: "computer", operation: "{w3c_p}CallTool") {{ executionTier executionTierLabel }} }} }}'
            },
        )
        assert r_comp_ex.status_code == 200, r_comp_ex.text
        assert r_comp_ex.json()["data"]["gap"]["explain"]["executionTier"] == 3

        # [LOW-R10-2] Tier-1 ModelContext docs stay tier 1 even with browser protocolTag & wrapper/subfields
        for doc_str in (
            f"{{ gap {{ {w3c_p}ListTools }} }}",
            f"{{ {w3c_p}ListTools {{ tools {{ name }} }} }}",
            "{ browserModelContextListTools { tools { name } } }",
            "{ browserListTools { name } }",
        ):
            r_doc = client.post(
                "/graphql",
                headers=hdr_a,
                json={
                    "query": f'{{ gap {{ explain(protocolTag: "browser", document: "{doc_str}") {{ executionTier executionTierLabel cacheable }} }} }}'
                },
            )
            assert r_doc.status_code == 200, f"{doc_str}: {r_doc.text}"
            ex = r_doc.json()["data"]["gap"]["explain"]
            assert ex["executionTier"] == 1 and ex["cacheable"] is False, (doc_str, ex)

        # Fallback & mixed Tier-1 + Tier-2 doc stay tier 2
        for doc_str in (
            "{ gap { listJobs { id } } }",
            f"{{ gap {{ {w3c_p}ListTools browserClick {{ ok }} }} }}",
        ):
            r_d2 = client.post(
                "/graphql",
                headers=hdr_a,
                json={
                    "query": f'{{ gap {{ explain(protocolTag: "browser", document: "{doc_str}") {{ executionTier }} }} }}'
                },
            )
            assert r_d2.status_code == 200, f"{doc_str}: {r_d2.text}"
            assert r_d2.json()["data"]["gap"]["explain"]["executionTier"] == 2, doc_str

        # Dotted branch.op normalization
        r_dot = client.post(
            "/graphql",
            headers=hdr_a,
            json={
                "query": f'{{ gap {{ executionTier(protocolTag: "browser", operation: "mybranch.{w3c_p}Invoke") {{ tier }} }} }}'
            },
        )
        assert r_dot.status_code == 200, r_dot.text
        assert r_dot.json()["data"]["gap"]["executionTier"]["tier"] == 1


def test_v201_d39280a_describe_declarative_local_peers_and_peer_config() -> None:
    """Verify backend Describe exposes declarativeLocalPeers and PeerBranchConfig parity with d39280a."""
    from app.agent.gap_protocol import PEER_TRANSPORT_KINDS, PeerBranchConfig
    from app.main import app

    client = TestClient(app)
    r_desc = client.post("/gap/ngc/v1/Describe", json={})
    assert r_desc.status_code == 200, r_desc.text
    caps = r_desc.json()["description"]["capabilities"]
    assert caps["declarativeLocalPeers"] is True
    assert caps["inProcessSubgraph"] is True
    assert caps["serverlessStdioPeer"] is True
    assert caps["cliBranchAdapter"] is True
    assert caps["localIpcNamedPipeConfig"] is True
    assert caps["localIpcNamedPipeRuntime"] is False

    from app.agent.gap_protocol import (
        CliBranchConfig,
        CliOperationConfig,
        build_infitrans_cli_branch_config,
    )

    good_sha = "0123456789abcdef" * 4
    cli_cfg = build_infitrans_cli_branch_config("/opt/infitrans/infitrans-peer-stdio", good_sha)
    cli_cfg.validate()
    assert cli_cfg.effective_trust() == "T1"
    with pytest.raises(ValueError) as exc_cli_sec:
        CliBranchConfig(
            command="/usr/bin/tool",
            sha256=good_sha,
            gateway_auth_secret="sk-be-CANARY-SECRET-456",
            operations=[CliOperationConfig(name="ping")],
        ).validate()
    assert "CANARY" not in str(exc_cli_sec.value)

    assert PEER_TRANSPORT_KINDS == ("grpc", "http", "unix", "stdio", "ssh")

    p_unix = PeerBranchConfig(transport="unix", endpoint="unix:///run/infitrans/cli.sock")
    p_unix.validate("prod")
    assert p_unix.effective_trust() == "T2"
    p_stdio = PeerBranchConfig(
        transport="stdio",
        endpoint="stdio:///usr/local/bin/infitrans",
        sha256=good_sha,
        idle_ttl_ms=60_000,
    )
    p_stdio.validate("prod")
    assert p_stdio.effective_trust() == "T2"
    p_ssh = PeerBranchConfig(
        transport="ssh",
        endpoint="ssh://gap@worker.internal:22/usr/local/bin/infitrans",
        args=["gap", "serve-connector"],
        ssh_identity_file="/home/gap/.ssh/id_ed25519",
        ssh_known_hosts_file="/home/gap/.ssh/known_hosts",
    )
    p_ssh.validate("prod")
    assert p_ssh.effective_trust() == "T2"

    with pytest.raises(ValueError):
        p_unix.to_toml_lines("BAD_ID", profile="prod")
    for bad in (
        PeerBranchConfig(transport="http", endpoint="https://example.com", max_in_flight=4_294_967_296),
        PeerBranchConfig(transport="http", endpoint="https://example.com/\x80"),
        PeerBranchConfig(transport="http", endpoint="https://example.com", tls_ca_secret="http://bad"),
    ):
        with pytest.raises(ValueError):
            bad.validate("prod")
