"""GAP v2.2.0 (Milestone M22+M23) Native Upgrade tests: ArtifactRef, CostBudgetCap, Docs/UNO, A2A Profiles."""

from __future__ import annotations

import copy
import math
import os
import shutil
import subprocess
import tomllib
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import app.database as db_mod
from app.agent.gap_protocol import (
    DOCS_MUTATION_OPERATIONS,
    DOCS_OPERATIONS,
    FLEET_RUNTIME_PATH,
    GAP_FLEET_INTROSPECTION_EXT_URI,
    GAP_PROTOCOL_VERSION,
    GAP_RUNTIME_PROFILE_EXT_URI,
    GAP_SUPPORTED_BRANCH_PROTOCOLS,
    GAP_SUPPORTED_SPECS,
    SUPPORTED_BRANCH_PROTOCOLS_COUNT,
    A2aRuntimeProfileConfig,
    ArtifactRef,
    CostBudgetCap,
    CostGateDecision,
    DocsBranchConfig,
    LibreOfficeUnoConfig,
    MediaProgressCheckpoint,
    MediaStage,
    build_translation_artifact_ref,
    validate_artifact_uri,
)
from app.auth import create_access_token
from app.config import Settings
from app.routes import gap_ngc
from app.routes.gap_graphql import reset_operation_cache, reset_response_cache
from tests.conftest import TEST_USER_A

REPO_ROOT = Path(__file__).resolve().parents[3]
DIGEST_64 = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"


class _V220SurrealDouble:
    def __init__(self, role: str = "admin") -> None:
        self.user = {
            **TEST_USER_A,
            "role": role,
            "plan": "pro",
            "pages_used_month": 1,
            "pages_limit": 5000,
        }

    async def query(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        p = params or {}
        if "FROM revoked_token" in sql:
            return []
        if "FROM user WHERE id = type::record($uid)" in sql or "FROM type::record($uid)" in sql:
            if str(p.get("uid") or "") == self.user["id"]:
                return [copy.deepcopy(self.user)]
        return []


def test_v220_version_and_protocol_matrix() -> None:
    assert GAP_PROTOCOL_VERSION == "2.2.0"
    for v in ("2.0.1", "2.1.0", "2.1.1", "2.2.0"):
        assert v in GAP_SUPPORTED_SPECS
    assert SUPPORTED_BRANCH_PROTOCOLS_COUNT == 18
    assert len(GAP_SUPPORTED_BRANCH_PROTOCOLS) == 18
    for proto in ("lsp", "docs", "media"):
        assert proto in GAP_SUPPORTED_BRANCH_PROTOCOLS
    assert "office_live_apply" in DOCS_MUTATION_OPERATIONS
    assert "office_live_status" in DOCS_OPERATIONS


def test_v220_artifact_ref_and_uri_validation(tmp_path: Path) -> None:
    for ok_uri in (
        "artifact://acme/report_vi.pdf",
        "file:///var/gap/out/report_vi.pdf",
        "https://files.example.com/report_vi.pdf",
    ):
        validate_artifact_uri(ok_uri)

    for bad_uri in (
        "data:application/pdf;base64,AAAA",
        "DATA:text/plain,abc",
        "javascript:alert(1)",
        "about:blank",
        "blob:https://example.com/1",
        "artifact://user:pass@acme/doc.pdf",
        "artifact://user@acme/doc.pdf",
        "file:///var/../etc/passwd",
        "file:///var/gap/a.pdf?dl=1",
        "file:///var/gap/a.pdf#frag",
        "file:///var/gap/%2e%2e/etc/passwd",
        "file:///var/gap/a%00.pdf",
        "file:///var/gap/dir%5cfile.pdf",
        "https://user:pass@example.com/a.pdf",
        "http://example.com/insecure.pdf",
        "https://",
        "",
        "https://example.com/has space.pdf",
    ):
        with pytest.raises(ValueError):
            validate_artifact_uri(bad_uri)

    out_file = tmp_path / "translated_vi.pdf"
    out_file.write_bytes(b"%PDF-1.7\nhello world\n")
    ref = build_translation_artifact_ref(
        out_file,
        artifact_id="job-test-1",
        tenant_id="acme",
        ttl_secs=3600,
    )
    d = ref.to_dict()
    assert d["artifactId"] == "job-test-1"
    assert d["uri"] == "artifact://acme/translated_vi.pdf"
    assert d["byteSize"] == len(out_file.read_bytes())
    assert len(d["blake3Digest"]) == 64

    with pytest.raises(ValueError):
        ArtifactRef(
            artifact_id="bad-fps",
            uri="artifact://acme/x.pdf",
            mime_type="application/pdf",
            byte_size=10,
            blake3_digest=DIGEST_64,
            ttl_secs=60,
            fps=math.nan,
        ).validate()
    with pytest.raises(ValueError):
        ArtifactRef(
            artifact_id="bad-ttl",
            uri="artifact://acme/x.pdf",
            mime_type="application/pdf",
            byte_size=10,
            blake3_digest=DIGEST_64,
            ttl_secs=0,
        ).validate()


def test_v220_cost_budget_cap_and_checkpoint() -> None:
    cap = CostBudgetCap(max_cost_micros=1_000, require_approval_above_micros=500)
    assert cap.check_cost(500) == CostGateDecision.ALLOWED
    assert cap.check_cost(501) == CostGateDecision.REQUIRES_APPROVAL
    with pytest.raises(ValueError, match="exceeds max_cost_micros"):
        cap.check_cost(1_001)
    with pytest.raises(ValueError):
        CostBudgetCap(max_cost_micros=100, require_approval_above_micros=200).validate()

    cp = MediaProgressCheckpoint(
        job_id="job-1",
        stage=MediaStage.RENDERING,
        completed_units=2,
        total_units=5,
        resume_token="tok-2",
        cost_spent_micros=250,
    )
    assert cp.to_dict()["stage"] == "rendering"
    with pytest.raises(ValueError):
        MediaProgressCheckpoint(
            job_id="job-1",
            stage=MediaStage.FAILED,
            completed_units=6,
            total_units=5,
            resume_token="tok-6",
        ).validate()


def test_v220_a2a_profile_and_docs_uno_validation() -> None:
    lite = A2aRuntimeProfileConfig()
    lite.validate()
    assert not lite.effective_fleet_introspection_enabled()
    assert lite.agent_card_extension_uris() == [GAP_RUNTIME_PROFILE_EXT_URI]

    ent = A2aRuntimeProfileConfig(
        runtime_profile="enterprise",
        fleet_introspection_enabled=True,
        require_mtls_or_ipc=True,
        max_trust_tier="T1",
        max_entries=128,
    )
    ent.validate(profile="prod")
    assert ent.effective_fleet_introspection_enabled()
    assert ent.agent_card_extension_uris() == [
        GAP_RUNTIME_PROFILE_EXT_URI,
        GAP_FLEET_INTROSPECTION_EXT_URI,
    ]

    with pytest.raises(ValueError):
        A2aRuntimeProfileConfig(max_trust_tier="T2").validate()
    with pytest.raises(ValueError):
        A2aRuntimeProfileConfig(
            runtime_profile="enterprise",
            fleet_introspection_enabled=True,
            require_mtls_or_ipc=False,
        ).validate(profile="prod")

    docs = DocsBranchConfig(
        kind="office",
        root_dir=".",
        retrieval_mode="vectorless",
        uno_bridge=LibreOfficeUnoConfig(endpoint="unix:///tmp/lo-uno.sock"),
    )
    docs.validate(profile="prod")
    assert "[branches.docs.uno_bridge]" in "\n".join(docs.to_toml_lines())

    with pytest.raises(ValueError):
        LibreOfficeUnoConfig(endpoint="http://127.0.0.1:2002", allow_loopback_http=False).validate()
    with pytest.raises(ValueError):
        LibreOfficeUnoConfig(endpoint="http://evil.example.com:2002", allow_loopback_http=True).validate()
    with pytest.raises(ValueError):
        DocsBranchConfig(root_dir="../escape").validate()


def test_v220_gap_configs_valid_under_gap_220_cli() -> None:
    cfgs = sorted((REPO_ROOT / "gap").glob("gap*.toml"))
    assert len(cfgs) >= 7
    for cfg in cfgs:
        tomllib.loads(cfg.read_text(encoding="utf-8"))
    gap_bin = Path(shutil.which("gap") or "/Users/mike/.cargo/bin/gap")
    if not gap_bin.is_file():
        if os.environ.get("CI") == "true" and os.environ.get("GAP_ALLOW_MISSING_BIN") == "1":
            pytest.skip(f"Rust gap binary unavailable in CI without GRAPHPROTOCOL_TOKEN ({gap_bin})")
        raise AssertionError(f"Missing Rust gap binary at {gap_bin}")
    for cfg in cfgs:
        res = subprocess.run(
            [str(gap_bin), "config", "check", str(cfg)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert res.returncode == 0, f"{cfg.name}: {res.stdout} {res.stderr}"


def test_v220_routes_graphql_agent_card_and_fleet_gate(tmp_path: Path) -> None:
    from app.main import app

    reset_operation_cache()
    reset_response_cache()
    fake_db = _V220SurrealDouble(role="admin")
    out_pdf = tmp_path / "sample_vi.pdf"
    out_pdf.write_bytes(b"%PDF-1.7\nv220 artifact\n")
    token = create_access_token(
        data={"sub": fake_db.user["username"], "uid": fake_db.user["id"]},
        expires_delta=timedelta(hours=1),
    )
    headers = {"Authorization": f"Bearer {token}"}

    class _FakeJob:
        id = "jobs:v220"
        user_id = fake_db.user["id"]
        owner_id = fake_db.user["id"]
        output_path = str(out_pdf)

    async def _fake_get_job(jid: str) -> Any:
        return _FakeJob() if jid == "jobs:v220" else None

    with (
        patch.object(db_mod, "db", fake_db),
        patch.object(db_mod, "get_job", side_effect=_fake_get_job),
    ):
        client = TestClient(app)

        # 1. NGC Describe advertises v2.2.0 + 18 protocols + Option 2 flags
        r_desc = client.post("/gap/ngc/v1/Describe", headers=headers, json={})
        assert r_desc.status_code == 200
        desc = r_desc.json()["description"]
        assert desc["gapVersion"] == "2.2.0"
        assert desc["supportedBranchProtocols"] == 18
        assert desc["artifactRefEnvelope"] is True
        assert desc["costBudgetCap"] is True
        assert desc["docsAdapter"] is True
        assert desc["unoBridgeSupported"] is True
        assert desc["a2aRuntimeProfile"] == "lite"

        # 2. AgentCard omits fleet-introspection extension under default lite profile
        r_card = client.get("/.well-known/agent-card.json")
        assert r_card.status_code == 200
        card = r_card.json()
        assert card["gapVersion"] == "2.2.0"
        ext_uris = [e["uri"] for e in card["capabilities"]["extensions"]]
        assert GAP_RUNTIME_PROFILE_EXT_URI in ext_uris
        assert GAP_FLEET_INTROSPECTION_EXT_URI not in ext_uris

        # 3. Fleet endpoint fails closed in lite profile
        r_fleet_lite = client.get(FLEET_RUNTIME_PATH, headers=headers)
        assert r_fleet_lite.status_code == 403

        # 4. GraphQL v2.2.0 fields: a2aProfile, docsStatus, artifactRef, checkCostBudget
        q = """
        query {
          gap {
            a2aProfile { gapVersion runtimeProfile fleetIntrospectionEnabled extensions }
            docsStatus { gapVersion adapterDocsEnabled retrievalMode unoBridgeSupported }
            artifactRef(jobId: "jobs:v220") { artifactId uri mimeType byteSize blake3Digest ttlSecs }
            checkCostBudget(estimatedCostMicros: 1500000) { decision requiresApproval }
          }
        }
        """
        r_gql = client.post("/graphql", headers=headers, json={"query": q})
        assert r_gql.status_code == 200, r_gql.text
        g = r_gql.json()["data"]["gap"]
        assert g["a2aProfile"]["runtimeProfile"] == "lite"
        assert g["docsStatus"]["adapterDocsEnabled"] is True
        assert g["docsStatus"]["retrievalMode"] == "vectorless"
        assert g["artifactRef"]["artifactId"] == "job-jobs-v220"
        assert g["artifactRef"]["byteSize"] == len(out_pdf.read_bytes())
        assert g["checkCostBudget"] == {"decision": "requires_approval", "requiresApproval": True}

        # 5. Enterprise + fleet_introspection enabled still requires verified mTLS or UDS IPC
        with (
            patch.object(gap_ngc.settings, "GAP_A2A_RUNTIME_PROFILE", "enterprise"),
            patch.object(gap_ngc.settings, "GAP_A2A_FLEET_INTROSPECTION_ENABLED", True),
            patch.object(gap_ngc.settings, "GAP_A2A_REQUIRE_MTLS_OR_IPC", True),
            patch.object(
                gap_ngc.settings,
                "GAP_CONNECTOR_AUTH_SECRET",
                "test-v220-gateway-secret",
            ),
        ):
            r_no_mtls = client.get(FLEET_RUNTIME_PATH, headers=headers)
            assert r_no_mtls.status_code == 403
            r_spoof = client.get(
                FLEET_RUNTIME_PATH,
                headers={**headers, "x-client-cert-verified": "true"},
            )
            assert r_spoof.status_code == 403
            r_wrong_conn = client.get(
                FLEET_RUNTIME_PATH,
                headers={
                    **headers,
                    "x-client-cert-verified": "true",
                    "X-GAP-Connector-Auth": "wrong-secret",
                },
            )
            assert r_wrong_conn.status_code == 401
            r_conn_no_jwt = client.get(
                FLEET_RUNTIME_PATH,
                headers={
                    "x-client-cert-verified": "true",
                    "X-GAP-Connector-Auth": "test-v220-gateway-secret",
                },
            )
            assert r_conn_no_jwt.status_code == 401
            r_mtls = client.get(
                FLEET_RUNTIME_PATH,
                headers={
                    **headers,
                    "x-client-cert-verified": "true",
                    "X-GAP-Connector-Auth": "test-v220-gateway-secret",
                },
            )
            assert r_mtls.status_code == 200
            body = r_mtls.json()
            assert body["runtimeProfile"] == "enterprise"
            assert body["nodes"][0]["trustTier"] == "T0"

            r_hop = client.get(
                FLEET_RUNTIME_PATH,
                headers={
                    **headers,
                    "x-client-cert-verified": "true",
                    "X-GAP-Connector-Auth": "test-v220-gateway-secret",
                    "x-gap-hop-count": "4",
                },
            )
            assert r_hop.status_code == 400
            r_cycle = client.get(
                FLEET_RUNTIME_PATH,
                headers={
                    **headers,
                    "x-client-cert-verified": "true",
                    "X-GAP-Connector-Auth": "test-v220-gateway-secret",
                    "x-gap-trace-path": "infitrans-web",
                },
            )
            assert r_cycle.status_code == 400

            r_card_ent = client.get("/.well-known/agent-card.json")
            ent_uris = [e["uri"] for e in r_card_ent.json()["capabilities"]["extensions"]]
            assert GAP_FLEET_INTROSPECTION_EXT_URI in ent_uris

        # 6. Strict Zero-MCP preserved
        r_mcp = client.get("/mcp")
        assert r_mcp.status_code == 404


def test_v220_settings_validation_rejects_bad_a2a_tier(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GAP_A2A_MAX_TRUST_TIER", "T2")
    s = Settings()
    probs = s.validate()
    assert any("T2" in p for p in probs), probs
