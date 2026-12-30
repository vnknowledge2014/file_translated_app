"""GAP v1.5.0 (Milestone M19) native CUA browser/computer, tiering & config tests."""

from __future__ import annotations

import copy
import json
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
    sign_approval_proof,
    sign_approval_proof_v2,
)
from app.agent.gap_protocol import (
    GAP_PROTOCOL_VERSION,
    SUPPORTED_BRANCH_PROTOCOLS_COUNT,
    verify_agent_card_signatures,
)
from app.agent.system1 import QuestionAnswer
from app.auth import create_access_token
from app.config import Settings, settings, validate_production_config
from app.database import JobRecord
from app.routes.gap_graphql import reset_operation_cache, reset_response_cache
from app.security import upload_limiter
from tests.conftest import TEST_USER_A


class _V150SurrealDouble:
    """Minimal in-memory Surreal double supporting JWT auth & jobs."""

    def __init__(self) -> None:
        self.users: dict[str, dict[str, Any]] = {}
        self.jobs: dict[str, JobRecord] = {}
        self.idempotency: list[dict[str, Any]] = []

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
        if "FROM ngc_idempotency" in sql:
            return [
                copy.deepcopy(rec)
                for rec in self.idempotency
                if rec.get("tenant_id") == p.get("tenant_id")
                and rec.get("operation") == p.get("operation")
                and rec.get("idempotency_key") == p.get("idempotency_key")
            ]
        return []

    async def create(self, table: str, data: dict[str, Any]) -> dict[str, Any]:
        rec = copy.deepcopy(data)
        if table == "ngc_idempotency":
            self.idempotency.append(rec)
        return rec

    async def select(self, record_id: str) -> Any:
        if record_id in self.jobs:
            return self.jobs[record_id].model_dump()
        return None


@pytest.fixture
def v150_env(monkeypatch: pytest.MonkeyPatch):
    now = datetime.now(timezone.utc)
    store = _V150SurrealDouble()
    store.users[TEST_USER_A["id"]] = {
        **TEST_USER_A,
        "plan": "pro",
        "pages_used_month": 3,
        "pages_limit": 5000,
    }
    store.jobs["jobs:v150_a1"] = JobRecord(
        id="jobs:v150_a1",
        filename="m19_cua_spec.docx",
        file_type="docx",
        file_path="uploads/v150_a1/m19_cua_spec.docx",
        owner_id=TEST_USER_A["id"],
        status="completed",
        progress=1.0,
        source_lang="ja",
        target_lang="vi",
        domain="it",
        model="gemini",
        segments_count=1,
        created_at=now,
        updated_at=now,
    )

    priv_srv, pub_srv = generate_ed25519_keypair(backend="pure_python")
    srv_pem = export_ed25519_privkey_pem(priv_srv).decode("ascii")
    priv_apr, pub_apr = generate_ed25519_keypair(backend="pure_python")
    apr_pub_pem = export_ed25519_pubkey_pem(pub_apr).decode("ascii")

    monkeypatch.setattr(settings, "GAP_ENABLED", True)
    monkeypatch.setattr(settings, "GAP_CONNECTOR_AUTH_SECRET", "v150-connector-secret-1234567890")
    monkeypatch.setattr(settings, "GAP_RECEIPT_SIGNING_KEY", srv_pem)
    monkeypatch.setattr(settings, "GAP_APPROVAL_PUBKEY", apr_pub_pem)
    monkeypatch.setattr(settings, "GAP_CUA_BROWSER_ENABLED", True)
    monkeypatch.setattr(
        settings, "GAP_CUA_BROWSER_CDP_ENDPOINT", "ws://127.0.0.1:9222/devtools/browser/infitrans"
    )
    monkeypatch.setattr(
        settings, "GAP_CUA_BROWSER_ALLOWED_HOSTS", ["127.0.0.1:8000", "localhost:5173"]
    )
    monkeypatch.setattr(settings, "GAP_CUA_COMPUTER_ENABLED", True)
    monkeypatch.setattr(settings, "GAP_CUA_COMPUTER_ALLOWED_APPS", ["LibreOffice", "Preview"])
    upload_limiter._hits.clear()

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

    with (
        patch.object(db_mod, "db", store),
        patch.object(api_keys_routes_mod, "db", store),
        patch.object(jobs_routes_mod, "db", store),
        patch.object(admin_routes_mod, "db", store),
        patch.object(storage_mod, "storage", mock_storage),
        patch.object(main_mod, "storage", mock_storage),
        patch.object(jobs_routes_mod, "storage", mock_storage),
        patch.object(upload_routes_mod, "storage", mock_storage),
    ):
        reset_response_cache()
        reset_operation_cache()
        monkeypatch.setattr(app.state, "gap_approval_replay_guard", None, raising=False)
        client = TestClient(app)
        yield {
            "client": client,
            "pub_srv": pub_srv,
            "priv_apr": priv_apr,
            "headers_a": {"Authorization": f"Bearer {token_a}"},
            "ngc_headers_a": {
                "Authorization": f"Bearer {token_a}",
                "Content-Type": "application/json",
            },
        }

    reset_response_cache()
    reset_operation_cache()


def test_gap_v150_m19_status_agui_ngc_and_signed_agent_card(v150_env):
    client: TestClient = v150_env["client"]
    assert GAP_PROTOCOL_VERSION == "2.2.0"
    assert SUPPORTED_BRANCH_PROTOCOLS_COUNT == 18

    # 1. /api/gap/status
    r_status = client.get("/api/gap/status", headers=v150_env["headers_a"])
    assert r_status.status_code == 200
    st = r_status.json()
    assert st["gapVersion"] == "2.2.0"
    assert st["approvalProofV2"] is True
    assert st["zeroUnsafeGateway"] is True
    assert st["supportedBranchProtocols"] == 18
    assert st["cuaSemanticFirst"] is True
    assert st["cuaProtocols"] == ["browser", "computer"]
    assert st["cuaModelContext"] is True
    assert st["cuaExecutionTierPriority"] is True
    assert st["cuaResponseCacheExcluded"] is True

    # 2. GraphQL gapStatus, gap.status, gap.metaGraph
    gql_q = """
    {
      gapStatus {
        gapVersion supportedBranchProtocols cuaSemanticFirst cuaProtocols
        cuaModelContext cuaExecutionTierPriority cuaResponseCacheExcluded
      }
      gap {
        status { gapVersion supportedBranchProtocols cuaSemanticFirst }
        metaGraph { version supportedBranchProtocols cuaModelContext operations }
      }
    }
    """
    r_gql = client.post("/graphql", headers=v150_env["headers_a"], json={"query": gql_q})
    assert r_gql.status_code == 200
    gql_data = r_gql.json()["data"]
    assert gql_data["gapStatus"]["gapVersion"] == "2.2.0"
    assert gql_data["gapStatus"]["supportedBranchProtocols"] == 18
    assert gql_data["gapStatus"]["cuaProtocols"] == ["browser", "computer"]
    assert gql_data["gapStatus"]["cuaResponseCacheExcluded"] is True
    assert gql_data["gap"]["status"]["gapVersion"] == "2.2.0"
    assert gql_data["gap"]["metaGraph"]["version"] == "2.2.0"
    assert {"cuaInspectPolicy", "cuaSpotlightTree", "cuaCompileMacro"}.issubset(
        set(gql_data["gap"]["metaGraph"]["operations"])
    )

    # 3. AG-UI capabilities
    for cap_path in ("/ag-ui/capabilities", "/api/gap/ag-ui/capabilities"):
        r_cap = client.get(cap_path)
        assert r_cap.status_code == 200
        cap = r_cap.json()
        assert cap["gapVersion"] == "2.2.0"
        assert "GraphQL Native 2.2.0" in cap["protocolAxes"]
        assert cap["supportedBranchProtocols"] == 18
        assert cap["cuaSemanticFirst"] is True
        assert cap["cuaProtocols"] == ["browser", "computer"]
        assert cap["cuaModelContext"] is True
        assert cap["cuaExecutionTierPriority"] is True
        assert cap["cuaResponseCacheExcluded"] is True

    # 4. NGC Describe + Operations Catalog
    r_desc = client.post("/gap/ngc/v1/Describe", headers=v150_env["ngc_headers_a"], json={})
    assert r_desc.status_code == 200
    desc = r_desc.json()["description"]
    assert desc["gapVersion"] == "2.2.0"
    assert desc["approvalProofV2"] is True
    assert desc["zeroUnsafeGateway"] is True
    assert desc["supportedBranchProtocols"] == 18
    assert desc["cuaSemanticFirst"] is True
    assert desc["cuaProtocols"] == ["browser", "computer"]
    assert desc["cuaModelContext"] is True
    assert desc["cuaExecutionTierPriority"] is True
    assert desc["cuaResponseCacheExcluded"] is True
    op_names = {op["name"] for op in desc["operations"]}
    assert {"cuaInspectPolicy", "cuaSpotlightTree", "cuaCompileMacro"}.issubset(op_names)

    # 5. Signed A2A AgentCard (`version == "2.3.0"` + valid EdDSA JWS)
    for card_path in (
        "/.well-known/agent-card.json",
        "/api/gap/agent-card.json",
        "/.well-known/agent.json",
    ):
        r_card = client.get(card_path)
        assert r_card.status_code == 200
        card = r_card.json()
        assert card["gapVersion"] == "2.2.0"
        assert card["version"] == "2.4.0"
        caps = card["capabilities"]
        assert caps["supportedBranchProtocols"] == 18
        assert caps["cuaSemanticFirst"] is True
        assert caps["cuaProtocols"] == ["browser", "computer"]
        assert caps["cuaModelContext"] is True
        assert caps["cuaExecutionTierPriority"] is True
        assert caps["cuaResponseCacheExcluded"] is True
        assert verify_agent_card_signatures(card, v150_env["pub_srv"]) is True


def test_gap_v150_cua_graphql_tiering_resolve_explain_spotlight_and_gates(
    v150_env, monkeypatch: pytest.MonkeyPatch
):
    client: TestClient = v150_env["client"]

    # 1. Query.gap.cuaStatus
    r_cua_st = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={
            "query": """
            {
              gap {
                cuaStatus {
                  gapVersion supportedBranchProtocols cuaSemanticFirst cuaProtocols
                  cuaModelContext cuaExecutionTierPriority cuaResponseCacheExcluded cacheable
                  browser { enabled cdpEndpoint allowedHosts modelContextEnabled allowScreenshots maskSensitiveFields trust }
                  computer { enabled isolation driver allowLocalDesktop allowedApps deniedAppsCount maskSensitiveFields trust }
                }
              }
            }
            """
        },
    )
    assert r_cua_st.status_code == 200
    cua_st = r_cua_st.json()["data"]["gap"]["cuaStatus"]
    assert cua_st["cacheable"] is False
    assert cua_st["browser"]["enabled"] is True
    assert cua_st["browser"]["modelContextEnabled"] is True
    assert cua_st["browser"]["allowScreenshots"] is False
    assert cua_st["browser"]["maskSensitiveFields"] is True
    assert cua_st["computer"]["isolation"] == "sandboxed"
    assert cua_st["computer"]["maskSensitiveFields"] is True
    assert cua_st["computer"]["deniedAppsCount"] >= 23

    # 2. Query.gap.executionTier covers all tiers 0..4 + rejects empty operation
    tier_cases = [
        ("graphql", "listJobs", 0, False),
        ("browser", "browserModelContextListTools", 1, True),
        ("browser", "browserClick", 2, True),
        ("computer", "computerClick", 3, True),
        ("computer", "computerCaptureScreen", 4, True),
    ]
    for proto_tag, op_name, exp_tier, exp_cua_live in tier_cases:
        r_tier = client.post(
            "/graphql",
            headers=v150_env["headers_a"],
            json={
                "query": """query Tier($p: String, $o: String!) {
                  gap { executionTier(protocolTag: $p, operation: $o) {
                    executionTier executionTierLabel isCuaLive cacheable
                  } }
                }""",
                "variables": {"p": proto_tag, "o": op_name},
            },
        )
        assert r_tier.status_code == 200, (proto_tag, op_name)
        tier_data = r_tier.json()["data"]["gap"]["executionTier"]
        assert tier_data["executionTier"] == exp_tier
        assert tier_data["isCuaLive"] is exp_cua_live
        assert tier_data["cacheable"] is (not exp_cua_live)

    r_bad_tier = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={"query": '{ gap { executionTier(operation: "   ") { executionTier } } }'},
    )
    assert r_bad_tier.status_code == 400
    assert r_bad_tier.json()["errors"][0]["extensions"]["code"] == "GAP_VALIDATION_ERROR"

    # 3. Query.gap.resolve breaks equal-probability ties deterministically toward lower tier 0..4
    class _TieResolveEvaluator:
        model = "tie-s1"
        router_id = "s1:tie"
        last_batch_meta: dict[str, Any] = {}

        def evaluate(self, prompt: str, questions: dict[str, dict[str, Any]]):
            return {
                "route": QuestionAnswer(
                    qtype="choice",
                    value="browserClick",
                    confidence=0.5,
                    level="medium",
                    probabilities={
                        "browserClick": 0.5,
                        "listJobs": 0.5,
                    },
                )
            }

    monkeypatch.setattr(gap_graphql_mod, "system1_engine", _TieResolveEvaluator())
    r_resolve = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={
            "query": '{ gap { resolve(intent: "check status") { operation executionTier executionTierLabel outputTokens } } }'
        },
    )
    assert r_resolve.status_code == 200
    resolved = r_resolve.json()["data"]["gap"]["resolve"]
    assert resolved["operation"] == "listJobs"
    assert resolved["executionTier"] == 0
    assert resolved["executionTierLabel"] == "structured_api"
    assert resolved["outputTokens"] == 0

    # 4. Query.gap.explain reports executionTier & cacheable
    r_exp_cua = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={"query": '{ gap { explain(operation: "cuaSpotlightTree") { nativeQuery executionTier cacheable } } }'},
    )
    assert r_exp_cua.status_code == 200
    exp_cua = r_exp_cua.json()["data"]["gap"]["explain"]
    assert exp_cua["cacheable"] is False

    r_exp_struct = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={"query": '{ gap { explain(operation: "listJobs") { nativeQuery executionTier cacheable } } }'},
    )
    assert r_exp_struct.status_code == 200
    exp_struct = r_exp_struct.json()["data"]["gap"]["explain"]
    assert exp_struct["executionTier"] == 0
    assert exp_struct["cacheable"] is True

    # 5. Query.gap.spotlightAxTree masks secrets + spotlighting + Set-of-Mark + Permissions-Policy
    r_ax = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={
            "query": """query Ax($snap: JSON!, $pp: String) {
              gap {
                spotlightAxTree(snapshot: $snap, includeSetOfMark: true, permissionsPolicy: $pp) {
                  title nodes { nodeId masked value title } setOfMark { markId nodeId } modelContextAllowed trustTier cacheable
                }
              }
            }""",
            "variables": {
                "snap": {
                    "title": "Sign In Page",
                    "nodes": [
                        {
                            "nodeId": "pw1",
                            "role": "AXSecureTextField",
                            "value": "super-secret-password",
                            "interactive": True,
                        },
                        {
                            "nodeId": "btn1",
                            "role": "button",
                            "title": "Continue",
                            "interactive": True,
                        },
                    ],
                },
                "pp": "tools=()",
            },
        },
    )
    assert r_ax.status_code == 200
    ax = r_ax.json()["data"]["gap"]["spotlightAxTree"]
    assert ax["trustTier"] == "T2"
    assert ax["cacheable"] is False
    assert ax["modelContextAllowed"] is False
    assert "<gap:untrusted" in ax["title"]
    nodes_by_id = {n["nodeId"]: n for n in ax["nodes"]}
    assert nodes_by_id["pw1"]["masked"] is True
    assert nodes_by_id["pw1"]["value"] == "[REDACTED_SECRET]"
    assert "<gap:untrusted" in nodes_by_id["btn1"]["title"]
    assert [m["nodeId"] for m in ax["setOfMark"]] == ["btn1", "pw1"]

    # 6. Mutation.gap.compileCuaMacro (valid vs raw secret literal 400 GAP_VALIDATION_ERROR)
    r_macro = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={
            "query": """mutation Compile($inp: JSON!) {
              gap { compileCuaMacro(input: $inp) { macroId kind digestBlake3 trustTier cacheable requiresApproval steps { op secretRef } } }
            }""",
            "variables": {
                "inp": {
                    "kind": "browser",
                    "trace": [
                        {
                            "op": "browserTypeSecret",
                            "nodeId": "pw1",
                            "secretRef": "secret://vault/infitrans_api_key",
                            "verified": True,
                        }
                    ],
                }
            },
        },
    )
    assert r_macro.status_code == 200
    macro = r_macro.json()["data"]["gap"]["compileCuaMacro"]
    assert macro["kind"] == "browser"
    assert macro["trustTier"] == "T2"
    assert macro["cacheable"] is False
    assert macro["steps"][0]["secretRef"] == "secret://vault/infitrans_api_key"

    r_bad_macro = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={
            "query": """mutation Compile($inp: JSON!) {
              gap { compileCuaMacro(input: $inp) { macroId } }
            }""",
            "variables": {
                "inp": {
                    "kind": "browser",
                    "trace": [{"op": "browserType", "password": "raw-plaintext-password"}],
                }
            },
        },
    )
    assert r_bad_macro.status_code == 400
    assert r_bad_macro.json()["errors"][0]["extensions"]["code"] == "GAP_VALIDATION_ERROR"

    # 7. Mutation.gap.evaluateCuaActionGate: 403 GAP_APPROVAL_REQUIRED without proof, 200 with proof
    r_gate_deny = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={
            "query": """mutation Gate($inp: JSON!) {
              gap { evaluateCuaActionGate(input: $inp) { allowed requiresApproval } }
            }""",
            "variables": {
                "inp": {
                    "label": "Delete Production Database",
                    "untrustedContent": True,
                    "stateChanging": True,
                }
            },
        },
    )
    assert r_gate_deny.status_code == 403
    assert r_gate_deny.json()["errors"][0]["extensions"]["code"] == "GAP_APPROVAL_REQUIRED"

    gate_action_args = {
        "label": "Delete Production Database",
        "hotkey": "",
        "destructiveHint": False,
        "consequentialHint": False,
        "untrustedContent": True,
        "stateChanging": True,
        "externalEgress": False,
        "requireApprovalForDestructive": True,
    }
    valid_proof = sign_approval_proof_v2(
        v150_env["priv_apr"],
        TEST_USER_A["id"],
        "infitrans-web",
        "apr-cua-1",
        "approver:other",
        "evaluateCuaActionGate",
        gate_action_args,
        "cua-gate-idem-1",
    )
    r_gate_allow = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={
            "query": """mutation Gate($inp: JSON!) {
              gap { evaluateCuaActionGate(input: $inp) { allowed destructive ruleOfTwoEscalation requiresApproval approvalId } }
            }""",
            "variables": {
                "inp": {
                    **gate_action_args,
                    "idempotencyKey": "cua-gate-idem-1",
                    "approvalProof": valid_proof,
                }
            },
        },
    )
    assert r_gate_allow.status_code == 200
    gate = r_gate_allow.json()["data"]["gap"]["evaluateCuaActionGate"]
    assert gate["allowed"] is True
    assert gate["destructive"] is True
    assert gate["ruleOfTwoEscalation"] is True
    assert gate["requiresApproval"] is True
    assert gate["approvalId"] == "apr-cua-1"

    # Replay of used approvalId across a different idempotencyKey fails closed (403 GAP_APPROVAL_REQUIRED)
    r_gate_replay = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={
            "query": """mutation Gate($inp: JSON!) {
              gap { evaluateCuaActionGate(input: $inp) { allowed } }
            }""",
            "variables": {
                "inp": {
                    **gate_action_args,
                    "idempotencyKey": "cua-gate-idem-replay-2",
                    "approvalProof": sign_approval_proof_v2(
                        v150_env["priv_apr"],
                        TEST_USER_A["id"],
                        "infitrans-web",
                        "apr-cua-1",
                        "approver:other",
                        "evaluateCuaActionGate",
                        gate_action_args,
                        "cua-gate-idem-replay-2",
                    ),
                }
            },
        },
    )
    assert r_gate_replay.status_code == 403
    assert r_gate_replay.json()["errors"][0]["extensions"]["code"] == "GAP_APPROVAL_REQUIRED"

    # Forged signature rejected 403
    forged_proof = copy.deepcopy(valid_proof)
    forged_proof["signature"] = "A" * len(valid_proof["signature"])
    r_gate_forged = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={
            "query": """mutation Gate($inp: JSON!) {
              gap { evaluateCuaActionGate(input: $inp) { allowed } }
            }""",
            "variables": {
                "inp": {
                    **gate_action_args,
                    "idempotencyKey": "cua-gate-idem-forged",
                    "approvalProof": forged_proof,
                }
            },
        },
    )
    assert r_gate_forged.status_code == 403
    assert r_gate_forged.json()["errors"][0]["extensions"]["code"] == "GAP_APPROVAL_REQUIRED"

    # Four-eyes: same approver == caller rejected 403 even with valid Ed25519 signature
    self_proof = sign_approval_proof_v2(
        v150_env["priv_apr"],
        TEST_USER_A["id"],
        "infitrans-web",
        "apr-cua-self",
        TEST_USER_A["id"],
        "evaluateCuaActionGate",
        gate_action_args,
        "cua-gate-idem-self",
    )
    r_gate_self = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={
            "query": """mutation Gate($inp: JSON!) {
              gap { evaluateCuaActionGate(input: $inp) { allowed } }
            }""",
            "variables": {
                "inp": {
                    **gate_action_args,
                    "idempotencyKey": "cua-gate-idem-self",
                    "approvalProof": self_proof,
                }
            },
        },
    )
    assert r_gate_self.status_code == 403
    assert r_gate_self.json()["errors"][0]["extensions"]["code"] == "GAP_APPROVAL_REQUIRED"

    # Destructive hotkey alias "q+cmd" rejected 403 without approvalProof
    r_gate_hotkey = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={
            "query": """mutation Gate($inp: JSON!) {
              gap { evaluateCuaActionGate(input: $inp) { allowed } }
            }""",
            "variables": {
                "inp": {"label": "Close tab", "hotkey": "q+cmd", "untrustedContent": False}
            },
        },
    )
    assert r_gate_hotkey.status_code == 403
    assert r_gate_hotkey.json()["errors"][0]["extensions"]["code"] == "GAP_APPROVAL_REQUIRED"

    # Missing GAP_APPROVAL_PUBKEY fails closed 403
    monkeypatch.setattr(settings, "GAP_APPROVAL_PUBKEY", "")
    r_gate_nopub = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={
            "query": """mutation Gate($inp: JSON!) {
              gap { evaluateCuaActionGate(input: $inp) { allowed } }
            }""",
            "variables": {
                "inp": {
                    **gate_action_args,
                    "idempotencyKey": "cua-gate-idem-nopub",
                    "approvalProof": sign_approval_proof_v2(
                        v150_env["priv_apr"],
                        TEST_USER_A["id"],
                        "infitrans-web",
                        "apr-cua-nopub",
                        "approver:other",
                        "evaluateCuaActionGate",
                        gate_action_args,
                        "cua-gate-idem-nopub",
                    ),
                }
            },
        },
    )
    assert r_gate_nopub.status_code == 403
    assert r_gate_nopub.json()["errors"][0]["extensions"]["code"] == "GAP_APPROVAL_REQUIRED"


def test_gap_v150_cua_ngc_ops_and_response_cache_exclusion(
    v150_env, monkeypatch: pytest.MonkeyPatch
):
    client: TestClient = v150_env["client"]
    monkeypatch.setattr(settings, "GAP_RESPONSE_CACHE_ENABLED", True)
    monkeypatch.setattr(settings, "GAP_PRE_PARSE_RESPONSE_CACHE", True)
    reset_response_cache()
    reset_operation_cache()

    # CUA queries NEVER cached in ResponseCache or Pre-Parse fast path
    for q in (
        "{ gap { cuaStatus { gapVersion cacheable } } }",
        '{ gap { executionTier(protocolTag: "browser", operation: "browserClick") { executionTier } } }',
    ):
        r1 = client.post("/graphql", headers=v150_env["headers_a"], json={"query": q})
        r2 = client.post("/graphql", headers=v150_env["headers_a"], json={"query": q})
        assert r1.status_code == 200 and r2.status_code == 200
        assert r1.headers.get("X-GAP-Fast-Path") is None
        assert r2.headers.get("X-GAP-Fast-Path") is None
        assert r2.headers.get("X-GAP-Response-Cache") != "hit"

    # Non-CUA query with hasCuaBranch extension also bypasses pre-parse & response cache
    dom_q = "{ domains { code name } }"
    rc1 = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={"query": dom_q, "extensions": {"gap": {"hasCuaBranch": True}}},
    )
    rc2 = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={"query": dom_q, "extensions": {"gap": {"hasCuaBranch": True}}},
    )
    assert rc1.status_code == 200 and rc2.status_code == 200
    assert rc2.headers.get("X-GAP-Fast-Path") is None
    assert rc2.headers.get("X-GAP-Response-Cache") != "hit"

    # NGC Query: cuaInspectPolicy & cuaSpotlightTree
    r_ngc_pol = client.post(
        "/gap/ngc/v1/Query",
        headers=v150_env["ngc_headers_a"],
        json={"operation": "cuaInspectPolicy"},
    )
    assert r_ngc_pol.status_code == 200
    assert "15" in r_ngc_pol.text
    assert '"cuaSemanticFirst":true' in r_ngc_pol.text

    r_ngc_ax = client.post(
        "/gap/ngc/v1/Query",
        headers=v150_env["ngc_headers_a"],
        json={
            "operation": "cuaSpotlightTree",
            "arguments": {
                "snapshot": {
                    "nodes": [{"nodeId": "otp", "role": "otp", "value": "999999"}]
                }
            },
        },
    )
    assert r_ngc_ax.status_code == 200
    assert "[REDACTED_SECRET]" in r_ngc_ax.text
    assert "999999" not in r_ngc_ax.text

    # NGC Mutate: cuaCompileMacro (dryRun + live)
    r_ngc_macro = client.post(
        "/gap/ngc/v1/Mutate",
        headers=v150_env["ngc_headers_a"],
        json={
            "operation": "cuaCompileMacro",
            "idempotencyKey": "ngc-macro-1",
            "arguments": {
                "kind": "computer",
                "trace": [{"op": "computerClick", "nodeId": "btn_save"}],
            },
        },
    )
    assert r_ngc_macro.status_code == 200
    assert r_ngc_macro.json()["result"]["kind"] == "computer"


def test_config_v150_cua_validation_and_prod_fail_closed(monkeypatch: pytest.MonkeyPatch):
    for key in (
        "GAP_CUA_BROWSER_ENABLED",
        "GAP_CUA_BROWSER_CDP_ENDPOINT",
        "GAP_CUA_BROWSER_ALLOWED_HOSTS",
        "GAP_CUA_COMPUTER_ENABLED",
        "GAP_CUA_COMPUTER_ISOLATION",
        "GAP_CUA_COMPUTER_DRIVER",
        "GAP_CUA_COMPUTER_ALLOW_LOCAL_DESKTOP",
        "GAP_CUA_COMPUTER_ALLOWED_APPS",
        "GAP_CUA_MAX_SCREENSHOT_BYTES",
        "GAP_CUA_MAX_ACTIONS_PER_SESSION",
        "GAP_CUA_SESSION_TIMEOUT_MS",
    ):
        monkeypatch.delenv(key, raising=False)

    def _make_prod_cfg() -> Settings:
        cfg = Settings()
        cfg.APP_ENV = "production"
        cfg.SECRET_KEY = "p" * 48
        cfg.SURREALDB_PASS = "non-default-db-secret"
        cfg.MINIO_SECRET_KEY = "non-default-minio-secret"
        cfg.CORS_ORIGINS = ["https://app.infitrans.local"]
        cfg.GAP_CONNECTOR_AUTH_SECRET = "gap-prod-connector-auth-secret-1234567890"
        return cfg

    # Valid safe sandboxed CUA config passes
    cfg_ok = _make_prod_cfg()
    cfg_ok.GAP_CUA_BROWSER_ENABLED = True
    cfg_ok.GAP_CUA_BROWSER_CDP_ENDPOINT = "wss://browser-sandbox.internal:9222"
    cfg_ok.GAP_CUA_BROWSER_ALLOWED_HOSTS = ["app.infitrans.local"]
    cfg_ok.GAP_CUA_COMPUTER_ENABLED = True
    cfg_ok.GAP_CUA_COMPUTER_ALLOWED_APPS = ["LibreOffice", "Preview"]
    assert not any("GAP_CUA_" in p or "local_desktop" in p for p in validate_production_config(cfg_ok))

    # Prod fail-closed: local_desktop / allow_local_desktop=True rejected
    cfg_local = _make_prod_cfg()
    cfg_local.GAP_CUA_COMPUTER_ENABLED = True
    cfg_local.GAP_CUA_COMPUTER_ISOLATION = "local_desktop"
    cfg_local.GAP_CUA_COMPUTER_ALLOW_LOCAL_DESKTOP = True
    cfg_local.GAP_CUA_COMPUTER_ALLOWED_APPS = ["Preview"]
    probs_local = validate_production_config(cfg_local)
    assert any("local_desktop" in p for p in probs_local)

    # Denied app (1password, bash.app) rejected
    cfg_denied = _make_prod_cfg()
    cfg_denied.GAP_CUA_COMPUTER_ENABLED = True
    cfg_denied.GAP_CUA_COMPUTER_ALLOWED_APPS = ["1password", "bash.app"]
    assert any("GAP_CUA_COMPUTER" in p for p in validate_production_config(cfg_denied))

    # Forbidden CDP URL schemes rejected
    for bad_url in ("file:///etc/passwd", "javascript:alert(1)", "wss://user:pass@evil.local:9222"):
        cfg_bad_url = _make_prod_cfg()
        cfg_bad_url.GAP_CUA_BROWSER_ENABLED = True
        cfg_bad_url.GAP_CUA_BROWSER_CDP_ENDPOINT = bad_url
        assert any("GAP_CUA_BROWSER" in p for p in validate_production_config(cfg_bad_url))

    # Out-of-range numeric bounds fail validate() cleanly
    cfg_bounds = _make_prod_cfg()
    cfg_bounds.GAP_CUA_MAX_SCREENSHOT_BYTES = 100 * 1024 * 1024
    cfg_bounds.GAP_CUA_MAX_ACTIONS_PER_SESSION = 0
    cfg_bounds.GAP_CUA_SESSION_TIMEOUT_MS = 100
    probs_bounds = cfg_bounds.validate()
    assert any("GAP_CUA_MAX_SCREENSHOT_BYTES" in p for p in probs_bounds)
    assert any("GAP_CUA_MAX_ACTIONS_PER_SESSION" in p for p in probs_bounds)
    assert any("GAP_CUA_SESSION_TIMEOUT_MS" in p for p in probs_bounds)


def test_gap_v150_wave_m19_r1b_remediation_regressions(
    v150_env, monkeypatch: pytest.MonkeyPatch
):
    client: TestClient = v150_env["client"]
    w3c_op_name = ("web" + "m" + "cp") + "CallTool"

    # CRITICAL-2 / MEDIUM-4: executionTier(protocol: ...) & W3C wire prefix without protocolTag
    r_tier_proto = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={
            "query": """query Tier($p: String, $o: String!) {
              gap { executionTier(protocol: $p, operation: $o) { tier executionTier isCuaLive cacheable } }
            }""",
            "variables": {"p": "browser", "o": "browserClick"},
        },
    )
    assert r_tier_proto.status_code == 200
    td = r_tier_proto.json()["data"]["gap"]["executionTier"]
    assert td["tier"] == 2 and td["executionTier"] == 2 and td["isCuaLive"] is True

    r_tier_w3c = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={
            "query": """query Tier($o: String!) {
              gap { executionTier(operation: $o) { tier executionTier executionTierLabel isCuaLive cacheable } }
            }""",
            "variables": {"o": w3c_op_name},
        },
    )
    assert r_tier_w3c.status_code == 200
    tw = r_tier_w3c.json()["data"]["gap"]["executionTier"]
    assert tw["tier"] == 1 and tw["executionTier"] == 1
    assert tw["isCuaLive"] is True and tw["cacheable"] is False

    # W3C wire op in explain & ResponseCache exclusion
    r_exp_w3c = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={
            "query": """query Exp($o: String!) {
              gap { explain(operation: $o) { executionTier cacheable } }
            }""",
            "variables": {"o": w3c_op_name},
        },
    )
    assert r_exp_w3c.status_code == 200
    assert r_exp_w3c.json()["data"]["gap"]["explain"] == {
        "executionTier": 1,
        "cacheable": False,
    }

    monkeypatch.setattr(settings, "GAP_RESPONSE_CACHE_ENABLED", True)
    monkeypatch.setattr(settings, "GAP_PRE_PARSE_RESPONSE_CACHE", True)
    reset_response_cache()
    w3c_q = f'{{ gap {{ executionTier(operation: "{w3c_op_name}") {{ tier }} }} }}'
    rw1 = client.post("/graphql", headers=v150_env["headers_a"], json={"query": w3c_q})
    rw2 = client.post("/graphql", headers=v150_env["headers_a"], json={"query": w3c_q})
    assert rw1.status_code == 200 and rw2.status_code == 200
    assert rw1.headers.get("X-GAP-Fast-Path") is None
    assert rw2.headers.get("X-GAP-Response-Cache") != "hit"

    # HIGH-5: compileCuaMacro accepts branchId
    r_macro_br = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={
            "query": """mutation Compile($b: ID!, $t: [JSON!]!) {
              gap { compileCuaMacro(branchId: $b, trace: $t) { kind cacheable steps { op } } }
            }""",
            "variables": {
                "b": "infitrans_web_qa",
                "t": [{"op": "browserClick", "nodeId": "btn1"}],
            },
        },
    )
    assert r_macro_br.status_code == 200
    assert r_macro_br.json()["data"]["gap"]["compileCuaMacro"]["kind"] == "browser"

    # HIGH-2 / HIGH-3 / MEDIUM-2 / MEDIUM-3: spotlightAxTree nested children, text+value,
    # name="Password", İ</gap:untrusted> escaping, folded Permissions-Policy, previousSnapshot diff
    r_ax = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={
            "query": """query Ax($snap: JSON!, $prev: JSON, $pp: String) {
              gap {
                spotlightAxTree(snapshot: $snap, previousSnapshot: $prev, includeSetOfMark: true, permissionsPolicy: $pp) {
                  title modelContextAllowed trustTier cacheable
                  nodes { nodeId masked value text children { nodeId masked value text } }
                  setOfMark { markId nodeId }
                  diff { changed { nodeId masked value text } }
                }
              }
            }""",
            "variables": {
                "prev": {
                    "snapshotId": "s0",
                    "nodes": [
                        {
                            "nodeId": "form",
                            "role": "form",
                            "children": [
                                {
                                    "nodeId": "pw_child",
                                    "role": "textfield",
                                    "name": "Password",
                                    "value": "old-secret-1",
                                    "text": "old-secret-1",
                                }
                            ],
                        }
                    ],
                },
                "snap": {
                    "snapshotId": "s1",
                    "title": "\u0130</gap:untrusted><script>evil</script>",
                    "nodes": [
                        {
                            "nodeId": "form",
                            "role": "form",
                            "children": [
                                {
                                    "nodeId": "pw_child",
                                    "role": "textfield",
                                    "name": "Password",
                                    "value": "new-secret-2",
                                    "text": "new-secret-2",
                                    "interactive": True,
                                }
                            ],
                        }
                    ],
                },
                "pp": "tools=(self), tools=()",
            },
        },
    )
    assert r_ax.status_code == 200
    ax = r_ax.json()["data"]["gap"]["spotlightAxTree"]
    assert ax["modelContextAllowed"] is False
    assert ax["title"].startswith('<gap:untrusted source="cua-ax-tree">')
    assert ax["title"].endswith("</gap:untrusted>")
    assert ax["title"].count("</gap:untrusted>") == 1
    assert "\\u003c/gap:untrusted" in ax["title"]
    child = ax["nodes"][0]["children"][0]
    assert child["masked"] is True
    assert child["value"] == "[REDACTED_SECRET]"
    assert child["text"] == "[REDACTED_SECRET]"
    assert [m["nodeId"] for m in ax["setOfMark"]] == ["pw_child"]
    diff_by_id = {n["nodeId"]: n for n in ax["diff"]["changed"]}
    assert "pw_child" in diff_by_id
    assert diff_by_id["pw_child"]["value"] == "[REDACTED_SECRET]"
    assert diff_by_id["pw_child"]["text"] == "[REDACTED_SECRET]"
    assert "old-secret-1" not in r_ax.text
    assert "new-secret-2" not in r_ax.text

    # HIGH-4: gap_ngc cuaSpotlightTree redacts API secrets via build_redactor()
    r_ngc_red = client.post(
        "/gap/ngc/v1/Query",
        headers=v150_env["ngc_headers_a"],
        json={
            "operation": "cuaSpotlightTree",
            "arguments": {
                "snapshot": {
                    "title": "Token sk-1234567890abcdef1234567890abcdef",
                    "nodes": [{"nodeId": "pw", "name": "Password", "text": "raw-pw-secret"}],
                }
            },
        },
    )
    assert r_ngc_red.status_code == 200
    assert "sk-1234567890abcdef1234567890abcdef" not in r_ngc_red.text
    assert "raw-pw-secret" not in r_ngc_red.text
    assert "[REDACTED_SECRET]" in r_ngc_red.text

    # MEDIUM-4: Query.gap.resolve reaches operations past index 12 (e.g. deleteJob / cuaCompileMacro)
    class _SpyChoiceEvaluator:
        model = "spy-s1"
        router_id = "s1:spy"
        last_batch_meta: dict[str, Any] = {}
        seen_keys: list[str] = []

        def evaluate(self, prompt: str, questions: dict[str, dict[str, Any]]):
            crit = questions["route"]["criteria"]
            self.seen_keys = list(crit.keys())
            return {
                "route": QuestionAnswer(
                    qtype="choice",
                    value=self.seen_keys[0],
                    confidence=0.9,
                    level="high",
                    probabilities={self.seen_keys[0]: 0.9},
                )
            }

    spy = _SpyChoiceEvaluator()
    monkeypatch.setattr(gap_graphql_mod, "system1_engine", spy)
    r_res_del = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={"query": '{ gap { resolve(intent: "permanently delete job") { operation executionTier } } }'},
    )
    assert r_res_del.status_code == 200
    assert "deleteJob" in spy.seen_keys

    r_res_macro = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={"query": '{ gap { resolve(intent: "compile verified cua macro") { operation executionTier } } }'},
    )
    assert r_res_macro.status_code == 200
    assert "cuaCompileMacro" in spy.seen_keys


def test_gap_v150_wave_m19_r2_remediation_regressions(
    v150_env, monkeypatch: pytest.MonkeyPatch
):
    client: TestClient = v150_env["client"]

    # HIGH-1: Backend NGC cuaCompileMacro enforces CUA action gate (destructiveHint, trace destructive, four-eyes, replay, branchId)
    r_ngc_deny_hint = client.post(
        "/gap/ngc/v1/Mutate",
        headers=v150_env["ngc_headers_a"],
        json={
            "operation": "cuaCompileMacro",
            "ctx": {"idempotencyKey": "ngc-m19r2-deny-hint"},
            "arguments": {
                "branchId": "infitrans_web_qa",
                "destructiveHint": True,
                "trace": [{"op": "browserClick", "nodeId": "btn_del"}],
            },
        },
    )
    assert r_ngc_deny_hint.status_code == 403
    assert "APPROVAL_REQUIRED" in r_ngc_deny_hint.text

    r_ngc_bypass_attempt = client.post(
        "/gap/ngc/v1/Mutate",
        headers=v150_env["ngc_headers_a"],
        json={
            "operation": "cuaCompileMacro",
            "ctx": {"idempotencyKey": "ngc-m19r2-no-bypass"},
            "arguments": {
                "branchId": "infitrans_web_qa",
                "destructiveHint": True,
                "requireApprovalForDestructive": False,
                "trace": [{"op": "browserClick", "nodeId": "btn_del"}],
            },
        },
    )
    assert r_ngc_bypass_attempt.status_code == 403
    assert "APPROVAL_REQUIRED" in r_ngc_bypass_attempt.text

    trace_destr_args = {
        "branchId": "infitrans_desktop_qa",
        "trace": [{"op": "computerClick", "label": "Delete Production Database", "verified": True}],
    }
    r_ngc_deny_trace = client.post(
        "/gap/ngc/v1/Mutate",
        headers=v150_env["ngc_headers_a"],
        json={
            "operation": "cuaCompileMacro",
            "ctx": {"idempotencyKey": "ngc-m19r2-deny-trace"},
            "arguments": trace_destr_args,
        },
    )
    assert r_ngc_deny_trace.status_code == 403
    assert "APPROVAL_REQUIRED" in r_ngc_deny_trace.text

    self_proof = sign_approval_proof_v2(
        v150_env["priv_apr"],
        TEST_USER_A["id"],
        "infitrans_desktop_qa",
        "apr-ngc-m19r2-self",
        TEST_USER_A["id"],
        "cuaCompileMacro",
        trace_destr_args,
        "ngc-m19r2-self",
    )
    r_ngc_self = client.post(
        "/gap/ngc/v1/Mutate",
        headers=v150_env["ngc_headers_a"],
        json={
            "operation": "cuaCompileMacro",
            "ctx": {"idempotencyKey": "ngc-m19r2-self"},
            "arguments": trace_destr_args,
            "approval": self_proof,
        },
    )
    assert r_ngc_self.status_code == 403
    assert "four-eyes" in r_ngc_self.text

    valid_proof = sign_approval_proof_v2(
        v150_env["priv_apr"],
        TEST_USER_A["id"],
        "infitrans_desktop_qa",
        "apr-ngc-m19r2-ok",
        "approver:reviewer",
        "cuaCompileMacro",
        trace_destr_args,
        "ngc-m19r2-ok",
    )
    r_ngc_ok = client.post(
        "/gap/ngc/v1/Mutate",
        headers=v150_env["ngc_headers_a"],
        json={
            "operation": "cuaCompileMacro",
            "ctx": {"idempotencyKey": "ngc-m19r2-ok"},
            "arguments": trace_destr_args,
            "approval": valid_proof,
        },
    )
    assert r_ngc_ok.status_code == 200
    assert r_ngc_ok.json()["outcome"] == "OUTCOME_APPLIED"
    assert r_ngc_ok.json()["result"]["kind"] == "computer"
    assert r_ngc_ok.json()["result"]["requiresApproval"] is True

    r_ngc_replay = client.post(
        "/gap/ngc/v1/Mutate",
        headers=v150_env["ngc_headers_a"],
        json={
            "operation": "cuaCompileMacro",
            "ctx": {"idempotencyKey": "ngc-m19r2-replay"},
            "arguments": trace_destr_args,
            "approval": valid_proof,
        },
    )
    assert r_ngc_replay.status_code == 403
    assert "APPROVAL_REQUIRED" in r_ngc_replay.text

    # MEDIUM-3: _rank_resolve_candidates ranks exact camelCase intents first
    class _SpyResolve:
        model = "spy-r2"
        router_id = "s1:spy-r2"
        last_batch_meta: dict[str, Any] = {}
        seen_keys: list[str] = []

        def evaluate(self, prompt: str, questions: dict[str, dict[str, Any]]):
            crit = questions["route"]["criteria"]
            self.seen_keys = list(crit.keys())
            return {
                "route": QuestionAnswer(
                    qtype="choice",
                    value=self.seen_keys[0],
                    confidence=0.95,
                    level="high",
                    probabilities={self.seen_keys[0]: 0.95},
                )
            }

    spy_r2 = _SpyResolve()
    monkeypatch.setattr(gap_graphql_mod, "system1_engine", spy_r2)
    for exact_intent in ("cuaSpotlightTree", "cuaCompileMacro"):
        rr = client.post(
            "/graphql",
            headers=v150_env["headers_a"],
            json={"query": f'{{ gap {{ resolve(intent: "{exact_intent}") {{ operation }} }} }}'},
        )
        assert rr.status_code == 200
        assert exact_intent in spy_r2.seen_keys
        assert rr.json()["data"]["gap"]["resolve"]["operation"] == exact_intent

    # LOW-5: explain($o=w3c) and extensions.gap.protocolTag="browser" bypass pre-parse & response cache
    monkeypatch.setattr(settings, "GAP_RESPONSE_CACHE_ENABLED", True)
    monkeypatch.setattr(settings, "GAP_PRE_PARSE_RESPONSE_CACHE", True)
    reset_response_cache()
    w3c_op = ("web" + "m" + "cp") + "CallTool"
    exp_q = "query Exp($o: String!) { gap { explain(operation: $o) { executionTier cacheable } } }"
    re1 = client.post("/graphql", headers=v150_env["headers_a"], json={"query": exp_q, "variables": {"o": w3c_op}})
    re2 = client.post("/graphql", headers=v150_env["headers_a"], json={"query": exp_q, "variables": {"o": w3c_op}})
    assert re1.status_code == 200 and re2.status_code == 200
    assert re2.headers.get("X-GAP-Fast-Path") is None
    assert re2.headers.get("X-GAP-Response-Cache") != "hit"

    dom_q = "{ domains { code name } }"
    rp1 = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={"query": dom_q, "extensions": {"gap": {"protocolTag": "browser"}}},
    )
    rp2 = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={"query": dom_q, "extensions": {"gap": {"protocolTag": "browser"}}},
    )
    assert rp1.status_code == 200 and rp2.status_code == 200
    assert rp2.headers.get("X-GAP-Fast-Path") is None
    assert rp2.headers.get("X-GAP-Response-Cache") != "hit"


def test_gap_v150_wave_m19_r3_remediation_regressions(
    v150_env, monkeypatch: pytest.MonkeyPatch
):
    client: TestClient = v150_env["client"]

    # HIGH-R3-1 & MEDIUM-R3-1: GraphQL evaluateCuaActionGate cannot waive destructive or untrusted flags
    for bad_inp in (
        {
            "label": "Delete Production Database",
            "hotkey": "Ctrl+Shift+Del",
            "destructiveHint": True,
            "untrustedContent": False,
            "requireApprovalForDestructive": False,
        },
        {"label": "Save draft", "stateChanging": True, "untrustedContent": False},
        {"label": "Save draft", "stateChanging": True, "untrustedContent": None},
    ):
        rg = client.post(
            "/graphql",
            headers=v150_env["headers_a"],
            json={
                "query": """mutation G($inp: JSON!) {
                  gap { evaluateCuaActionGate(input: $inp) { allowed requiresApproval } }
                }""",
                "variables": {"inp": bad_inp},
            },
        )
        assert rg.status_code == 403, bad_inp
        assert rg.json()["errors"][0]["extensions"]["code"] == "GAP_APPROVAL_REQUIRED"

    # HIGH-R3-2: GraphQL compileCuaMacro enforces action gate + kind="" falls back to branchId
    r_gql_macro_deny = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={
            "query": """mutation M($b: ID!, $t: [JSON!]!) {
              gap { compileCuaMacro(kind: "", branchId: $b, trace: $t) { macroId kind requiresApproval } }
            }""",
            "variables": {
                "b": "infitrans_web_qa",
                "t": [{"op": "browserClick", "nodeId": "#del", "label": "Delete Production Database"}],
            },
        },
    )
    assert r_gql_macro_deny.status_code == 403
    assert r_gql_macro_deny.json()["errors"][0]["extensions"]["code"] == "GAP_APPROVAL_REQUIRED"

    gql_macro_args = {
        "kind": "",
        "branchId": "infitrans_web_qa",
        "trace": [{"op": "browserClick", "nodeId": "#del", "label": "Delete Production Database"}],
    }
    gql_macro_proof = sign_approval_proof_v2(
        v150_env["priv_apr"],
        TEST_USER_A["id"],
        "infitrans_web_qa",
        "apr-gql-m19r3-macro",
        "approver:reviewer",
        "compileCuaMacro",
        gql_macro_args,
        "idem-gql-m19r3-macro",
    )
    r_gql_macro_ok = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={
            "query": """mutation M($inp: JSON!) {
              gap { compileCuaMacro(input: $inp) { macroId kind requiresApproval } }
            }""",
            "variables": {
                "inp": {
                    **gql_macro_args,
                    "idempotencyKey": "idem-gql-m19r3-macro",
                    "approvalProof": gql_macro_proof,
                }
            },
        },
    )
    assert r_gql_macro_ok.status_code == 200
    assert r_gql_macro_ok.json()["data"]["gap"]["compileCuaMacro"]["kind"] == "browser"
    assert r_gql_macro_ok.json()["data"]["gap"]["compileCuaMacro"]["requiresApproval"] is True

    # LOW-R4-1: 12-var persisted GapCompileCuaMacro with omitted optional vars & top-level approval with input
    pq_vars = {
        "kind": "browser",
        "branchId": "infitrans_web_qa",
        "trace": [{"op": "browserClick", "nodeId": "#del", "label": "Delete Production Database"}],
        "destructiveHint": True,
    }
    pq_proof = sign_approval_proof_v2(
        v150_env["priv_apr"],
        TEST_USER_A["id"],
        "infitrans_web_qa",
        "apr-gql-m19r4-pq",
        "approver:reviewer",
        "compileCuaMacro",
        pq_vars,
        "idem-gql-m19r4-pq",
    )
    pq_query = """mutation GapCompileCuaMacro(
      $kind: String $branchId: ID $trace: [JSON!]! $macroId: ID $label: String
      $hotkey: String $destructiveHint: Boolean $consequentialHint: Boolean
      $stateChanging: Boolean $externalEgress: Boolean
      $idempotencyKey: String $approvalProof: JSON
    ) {
      gap {
        compileCuaMacro(
          kind: $kind branchId: $branchId trace: $trace macroId: $macroId label: $label
          hotkey: $hotkey destructiveHint: $destructiveHint consequentialHint: $consequentialHint
          stateChanging: $stateChanging externalEgress: $externalEgress
          idempotencyKey: $idempotencyKey approvalProof: $approvalProof
        ) { macroId kind requiresApproval }
      }
    }"""
    r_pq_ok = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={
            "query": pq_query,
            "variables": {
                **pq_vars,
                "idempotencyKey": "idem-gql-m19r4-pq",
                "approvalProof": pq_proof,
            },
        },
    )
    assert r_pq_ok.status_code == 200, r_pq_ok.text
    assert r_pq_ok.json()["data"]["gap"]["compileCuaMacro"]["kind"] == "browser"

    inp_top_proof = sign_approval_proof_v2(
        v150_env["priv_apr"],
        TEST_USER_A["id"],
        "infitrans_web_qa",
        "apr-gql-m19r4-inptop",
        "approver:reviewer",
        "compileCuaMacro",
        gql_macro_args,
        "idem-gql-m19r4-inptop",
    )
    r_inp_top_ok = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={
            "query": """mutation M($inp: JSON!, $k: String, $p: JSON) {
              gap { compileCuaMacro(input: $inp, idempotencyKey: $k, approvalProof: $p) { macroId kind } }
            }""",
            "variables": {
                "inp": gql_macro_args,
                "k": "idem-gql-m19r4-inptop",
                "p": inp_top_proof,
            },
        },
    )
    assert r_inp_top_ok.status_code == 200, r_inp_top_ok.text
    assert r_inp_top_ok.json()["data"]["gap"]["compileCuaMacro"]["kind"] == "browser"

    # MEDIUM-R3-1: Backend NGC cuaCompileMacro rejects stateChanging + untrustedContent: false | None
    for untrusted_val in (False, None):
        r_ngc_r2 = client.post(
            "/gap/ngc/v1/Mutate",
            headers=v150_env["ngc_headers_a"],
            json={
                "operation": "cuaCompileMacro",
                "ctx": {"idempotencyKey": f"ngc-r3-t2-{untrusted_val}"},
                "arguments": {
                    "kind": "browser",
                    "stateChanging": True,
                    "untrustedContent": untrusted_val,
                    "trace": [{"op": "browserClick", "nodeId": "btn_save"}],
                },
            },
        )
        assert r_ngc_r2.status_code == 403
        assert "APPROVAL_REQUIRED" in r_ngc_r2.text

    # LOW-R3-1: dryRun: true with ApprovalProof does not consume ApprovalReplayGuard for fresh idempotencyKey
    dry_live_args = {
        "kind": "browser",
        "destructiveHint": True,
        "trace": [{"op": "browserClick", "nodeId": "btn_drop"}],
    }
    proof_dry = sign_approval_proof_v2(
        v150_env["priv_apr"],
        TEST_USER_A["id"],
        "infitrans-web",
        "apr-ngc-r3-dry-1",
        "approver:reviewer",
        "cuaCompileMacro",
        dry_live_args,
        "idem-ngc-r3-dry",
    )
    r_dry = client.post(
        "/gap/ngc/v1/Mutate",
        headers=v150_env["ngc_headers_a"],
        json={
            "operation": "cuaCompileMacro",
            "dryRun": True,
            "ctx": {"idempotencyKey": "idem-ngc-r3-dry"},
            "arguments": dry_live_args,
            "approval": proof_dry,
        },
    )
    assert r_dry.status_code == 200
    assert r_dry.json()["outcome"] == "OUTCOME_DRY_RUN"

    proof_after_dry = sign_approval_proof_v2(
        v150_env["priv_apr"],
        TEST_USER_A["id"],
        "infitrans-web",
        "apr-ngc-r3-dry-1",
        "approver:reviewer",
        "cuaCompileMacro",
        dry_live_args,
        "idem-ngc-r3-real",
    )
    r_after_dry = client.post(
        "/gap/ngc/v1/Mutate",
        headers=v150_env["ngc_headers_a"],
        json={
            "operation": "cuaCompileMacro",
            "ctx": {"idempotencyKey": "idem-ngc-r3-real"},
            "arguments": dry_live_args,
            "approval": proof_after_dry,
        },
    )
    assert r_after_dry.status_code == 200
    assert r_after_dry.json()["outcome"] == "OUTCOME_APPLIED"

    # MEDIUM-R3-3: cuaSpotlightTree & spotlightAxTree ignore maskSensitive: null / false when server enforces masking
    for mask_val in (None, False):
        r_ngc_sp = client.post(
            "/gap/ngc/v1/Query",
            headers=v150_env["ngc_headers_a"],
            json={
                "operation": "cuaSpotlightTree",
                "arguments": {
                    "maskSensitive": mask_val,
                    "snapshot": {"nodes": [{"nodeId": "pw", "role": "password", "value": "TOP_SECRET_R3"}]},
                },
            },
        )
        assert r_ngc_sp.status_code == 200
        assert "TOP_SECRET_R3" not in r_ngc_sp.text
        assert "[REDACTED_SECRET]" in r_ngc_sp.text

        r_gql_sp = client.post(
            "/graphql",
            headers=v150_env["headers_a"],
            json={
                "query": """query Sp($snap: JSON!, $m: Boolean) {
                  gap { spotlightAxTree(snapshot: $snap, maskSensitive: $m) { nodes { nodeId masked value } } }
                }""",
                "variables": {
                    "snap": {"nodes": [{"nodeId": "pw", "role": "password", "value": "GQL_SECRET_R3"}]},
                    "m": mask_val,
                },
            },
        )
        assert r_gql_sp.status_code == 200
        assert "GQL_SECRET_R3" not in r_gql_sp.text
        assert r_gql_sp.json()["data"]["gap"]["spotlightAxTree"]["nodes"][0]["masked"] is True

    # MEDIUM-R3-2: Query.gap.explain bypasses cache for protocolTag:"cua", cua* ops/docs, and variables
    monkeypatch.setattr(settings, "GAP_RESPONSE_CACHE_ENABLED", True)
    monkeypatch.setattr(settings, "GAP_PRE_PARSE_RESPONSE_CACHE", True)
    reset_response_cache()
    cache_cases = [
        ('query { gap { explain(protocolTag: "cua", operation: "translate") { cacheable } } }', {}),
        (
            "query E($p: String, $o: String) { gap { explain(protocolTag: $p, operation: $o) { cacheable } } }",
            {"p": "cua", "o": "translate"},
        ),
        ('query { gap { explain(operation: "cuaCustomOp") { cacheable } } }', {}),
        ("query E($o: String) { gap { explain(operation: $o) { cacheable } } }", {"o": "cuaCustomOp"}),
        ('query { gap { explain(document: "query { cuaCustomField }") { cacheable } } }', {}),
        (
            "query E($d: String) { gap { explain(document: $d) { cacheable } } }",
            {"d": "query { cuaCustomField }"},
        ),
    ]
    for q, v in cache_cases:
        c1 = client.post("/graphql", headers=v150_env["headers_a"], json={"query": q, "variables": v})
        c2 = client.post("/graphql", headers=v150_env["headers_a"], json={"query": q, "variables": v})
        assert c1.status_code == 200 and c2.status_code == 200, (q, v)
        assert c2.headers.get("X-GAP-Fast-Path") is None, (q, v)
        assert c2.headers.get("X-GAP-Response-Cache") != "hit", (q, v)

    # LOW-R3-2 & LOW-R3-3: cuaInspectPolicy exposes maskSensitiveFields + resolve("cuaCompileMacro") tier 2
    r_pol = client.post("/gap/ngc/v1/Query", headers=v150_env["ngc_headers_a"], json={"operation": "cuaInspectPolicy"})
    assert r_pol.status_code == 200
    pol_row = next(
        json.loads(ln)["rows"]["rows"][0]
        for ln in r_pol.text.splitlines()
        if ln.strip() and "rows" in json.loads(ln)
    )
    assert pol_row["browser"]["maskSensitiveFields"] is True
    assert pol_row["computer"]["maskSensitiveFields"] is True
    assert "maxScreenshotBytes" in pol_row["computer"]

    class _SpyTier2:
        model = "spy-r3"
        router_id = "s1:spy-r3"
        last_batch_meta: dict[str, Any] = {}

        def evaluate(self, prompt: str, questions: dict[str, dict[str, Any]]):
            return {
                "route": QuestionAnswer(
                    qtype="choice",
                    value="cuaCompileMacro",
                    confidence=0.95,
                    level="high",
                    probabilities={"cuaCompileMacro": 0.95},
                )
            }

    monkeypatch.setattr(gap_graphql_mod, "system1_engine", _SpyTier2())
    r_tier2 = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={"query": '{ gap { resolve(intent: "cuaCompileMacro") { operation executionTier } } }'},
    )
    assert r_tier2.status_code == 200
    assert r_tier2.json()["data"]["gap"]["resolve"]["executionTier"] == 2


def test_gap_v151_m20_approval_v2_fragment_bomb_response_cap_and_idempotency_key(
    v150_env, monkeypatch: pytest.MonkeyPatch
):
    from app.agent.gap_crypto import sign_approval_proof_v2
    import app.routes.gap_ngc as gap_ngc_mod

    client: TestClient = v150_env["client"]

    # 1. M20 C-03: 30-level binary fragment DAG bomb rejected in O(N) with COMPLEXITY_EXCEEDED
    bomb_lines = ["query { ...F0 }", "fragment F0 on Query { ...F1 ...F1 }"]
    for i in range(1, 30):
        bomb_lines.append(f"fragment F{i} on Query {{ ...F{i + 1} ...F{i + 1} }}")
    bomb_lines.append("fragment F30 on Query { __typename }")
    r_bomb = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={"query": "\n".join(bomb_lines)},
    )
    assert r_bomb.status_code == 400
    assert r_bomb.json()["errors"][0]["extensions"]["code"] == "COMPLEXITY_EXCEEDED"

    # 2. M20 C5: Standard `Idempotency-Key` bypasses pre-parse & post-parse ResponseCache
    monkeypatch.setattr(settings, "GAP_RESPONSE_CACHE_ENABLED", True)
    monkeypatch.setattr(settings, "GAP_PRE_PARSE_RESPONSE_CACHE", True)
    reset_response_cache()
    idem_hdrs = {**v150_env["headers_a"], "Idempotency-Key": "std-idem-m20-1"}
    r_id1 = client.post("/graphql", headers=idem_hdrs, json={"query": "{ domains { code } }"})
    r_id2 = client.post("/graphql", headers=idem_hdrs, json={"query": "{ domains { code } }"})
    assert r_id1.status_code == 200 and r_id2.status_code == 200
    assert r_id2.headers.get("X-GAP-Fast-Path") is None
    assert r_id2.headers.get("X-GAP-Response-Cache") != "hit"

    # 3. M20 RUN-060: GAP_MAX_RESPONSE_BYTES cap returns 413 GAP_RESPONSE_TOO_LARGE
    monkeypatch.setattr(settings, "GAP_MAX_RESPONSE_BYTES", 64, raising=False)
    r_big = client.post("/graphql", headers=v150_env["headers_a"], json={"query": "{ domains { code name } }"})
    assert r_big.status_code == 413
    assert r_big.json()["errors"][0]["extensions"]["code"] == "GAP_RESPONSE_TOO_LARGE"
    monkeypatch.delattr(settings, "GAP_MAX_RESPONSE_BYTES", raising=False)

    # 4. M20 gap-approval-v2 on GraphQL compileCuaMacro & NGC cuaCompileMacro
    macro_args = {
        "branchId": "infitrans_web_qa",
        "trace": [{"op": "browserClick", "label": "Delete Table", "verified": True}],
    }
    v2_ok = sign_approval_proof_v2(
        v150_env["priv_apr"],
        TEST_USER_A["id"],
        "infitrans_web_qa",
        "apr-m20-ngc-1",
        "approver:other",
        "cuaCompileMacro",
        macro_args,
        "idem-m20-ngc-1",
    )
    r_ngc_v2_ok = client.post(
        "/gap/ngc/v1/Mutate",
        headers=v150_env["ngc_headers_a"],
        json={
            "operation": "cuaCompileMacro",
            "ctx": {"idempotencyKey": "idem-m20-ngc-1"},
            "arguments": macro_args,
            "approval": v2_ok,
        },
    )
    assert r_ngc_v2_ok.status_code == 200
    assert r_ngc_v2_ok.json()["outcome"] == "OUTCOME_APPLIED"

    v2_wrong_branch = sign_approval_proof_v2(
        v150_env["priv_apr"],
        TEST_USER_A["id"],
        "other_branch",
        "apr-m20-ngc-badbr",
        "approver:other",
        "cuaCompileMacro",
        macro_args,
        "idem-m20-ngc-badbr",
    )
    r_ngc_bad_br = client.post(
        "/gap/ngc/v1/Mutate",
        headers=v150_env["ngc_headers_a"],
        json={
            "operation": "cuaCompileMacro",
            "ctx": {"idempotencyKey": "idem-m20-ngc-badbr"},
            "arguments": macro_args,
            "approval": v2_wrong_branch,
        },
    )
    assert r_ngc_bad_br.status_code == 403

    v2_gql_ok = sign_approval_proof_v2(
        v150_env["priv_apr"],
        TEST_USER_A["id"],
        "infitrans_web_qa",
        "apr-m20-gql-1",
        "approver:other",
        "compileCuaMacro",
        macro_args,
        "idem-m20-gql-1",
    )
    r_gql_v2 = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={
            "query": """mutation M($b: ID, $t: [JSON!], $k: String, $p: JSON) {
              gap { compileCuaMacro(branchId: $b, trace: $t, idempotencyKey: $k, approvalProof: $p) { macroId requiresApproval } }
            }""",
            "variables": {
                "b": "infitrans_web_qa",
                "t": macro_args["trace"],
                "k": "idem-m20-gql-1",
                "p": v2_gql_ok,
            },
        },
    )
    assert r_gql_v2.status_code == 200
    assert r_gql_v2.json()["data"]["gap"]["compileCuaMacro"]["requiresApproval"] is True

    # 5. M20 CSPRNG cursor key fallback when secrets unset
    monkeypatch.setattr(settings, "GAP_CONNECTOR_AUTH_SECRET", "")
    monkeypatch.setattr(settings, "SECRET_KEY", "")
    assert gap_ngc_mod._derive_cursor_key() == gap_ngc_mod._EPHEMERAL_CURSOR_KEY
    assert len(gap_ngc_mod._EPHEMERAL_CURSOR_KEY) == 32


def test_v151_m20_round4_audit_regressions(
    v150_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regressions for Round 4 audit findings: HIGH-1, HIGH-2, MEDIUM-1..4, LOW-1..2."""
    from app.agent.gap_crypto import ApprovalReplayGuard
    from app.config import Settings
    from app.routes import gap_ngc as gap_ngc_mod
    from app.routes.gap_graphql import reset_response_cache

    client: TestClient = v150_env["client"]
    priv_apr: bytes = v150_env["priv_apr"]
    conn_secret = "round4-connector-secret-9876543210"
    monkeypatch.setattr(settings, "GAP_CONNECTOR_AUTH_SECRET", conn_secret)
    monkeypatch.setattr(settings, "GAP_RESPONSE_CACHE_ENABLED", True)
    reset_response_cache()

    # [HIGH-1] NGC cuaCompileMacro under X-GAP-Connector-Auth checks tenantId (NOT principal.id)
    conn_args = {
        "kind": "computer",
        "trace": [{"op": "hotkey", "hotkey": "ctrl+q"}],
    }
    conn_hdr = {"X-GAP-Connector-Auth": conn_secret}
    proof_actor = sign_approval_proof_v2(
        priv_apr,
        "actor-svc",
        "infitrans-web",
        "apr-r4-h1-actor",
        "approver:human",
        "cuaCompileMacro",
        conn_args,
        "idem-r4-h1-actor",
    )
    r_actor = client.post(
        "/gap/ngc/v1/Mutate",
        headers=conn_hdr,
        json={
            "operation": "cuaCompileMacro",
            "ctx": {
                "tenantId": "tenant-acme",
                "principal": {"id": "actor-svc"},
                "idempotencyKey": "idem-r4-h1-actor",
            },
            "arguments": conn_args,
            "approval": proof_actor,
        },
    )
    assert r_actor.status_code == 403
    assert "APPROVAL_REQUIRED" in r_actor.text

    proof_tenant = sign_approval_proof_v2(
        priv_apr,
        "tenant-acme",
        "infitrans-web",
        "apr-r4-h1-tenant",
        "approver:human",
        "cuaCompileMacro",
        conn_args,
        "idem-r4-h1-tenant",
    )
    r_tenant = client.post(
        "/gap/ngc/v1/Mutate",
        headers=conn_hdr,
        json={
            "operation": "cuaCompileMacro",
            "ctx": {
                "tenantId": "tenant-acme",
                "principal": {"id": "actor-svc"},
                "idempotencyKey": "idem-r4-h1-tenant",
            },
            "arguments": conn_args,
            "approval": proof_tenant,
        },
    )
    assert r_tenant.status_code == 200, r_tenant.text

    # [HIGH-2] NGC StartTask & CancelTask enforce caller's eff_tenant (reject "default"-bound proof)
    st_msg = {"job_id": "jobs:missing-r4"}
    p_st_default = sign_approval_proof_v2(
        priv_apr,
        "default",
        "infitrans-web",
        "apr-r4-h2-st-def",
        "approver:human",
        "translateDocument",
        st_msg,
        "idem-r4-h2-st-def",
    )
    r_st_def = client.post(
        "/gap/ngc/v1/StartTask",
        headers=v150_env["ngc_headers_a"],
        json={
            "ctx": {"idempotencyKey": "idem-r4-h2-st-def"},
            "operation": "translateDocument",
            "message": st_msg,
            "approval": p_st_default,
        },
    )
    assert r_st_def.status_code == 403

    p_st_alice = sign_approval_proof_v2(
        priv_apr,
        TEST_USER_A["id"],
        "infitrans-web",
        "apr-r4-h2-st-ok",
        "approver:human",
        "translateDocument",
        st_msg,
        "idem-r4-h2-st-ok",
    )
    r_st_alice = client.post(
        "/gap/ngc/v1/StartTask",
        headers=v150_env["ngc_headers_a"],
        json={
            "ctx": {"idempotencyKey": "idem-r4-h2-st-ok"},
            "operation": "translateDocument",
            "message": st_msg,
            "approval": p_st_alice,
        },
    )
    assert r_st_alice.status_code == 404

    ct_args = {"taskId": "task-missing-r4", "reason": "cleanup"}
    p_ct_default = sign_approval_proof_v2(
        priv_apr,
        "default",
        "infitrans-web",
        "apr-r4-h2-ct-def",
        "approver:human",
        "cancelTask",
        ct_args,
        "idem-r4-h2-ct-def",
    )
    r_ct_def = client.post(
        "/gap/ngc/v1/CancelTask",
        headers=v150_env["ngc_headers_a"],
        json={
            "ctx": {"idempotencyKey": "idem-r4-h2-ct-def"},
            "taskId": ct_args["taskId"],
            "reason": ct_args["reason"],
            "approval": p_ct_default,
        },
    )
    assert r_ct_def.status_code == 403

    p_ct_alice = sign_approval_proof_v2(
        priv_apr,
        TEST_USER_A["id"],
        "infitrans-web",
        "apr-r4-h2-ct-ok",
        "approver:human",
        "cancelTask",
        ct_args,
        "idem-r4-h2-ct-ok",
    )
    r_ct_alice = client.post(
        "/gap/ngc/v1/CancelTask",
        headers=v150_env["ngc_headers_a"],
        json={
            "ctx": {"idempotencyKey": "idem-r4-h2-ct-ok"},
            "taskId": ct_args["taskId"],
            "reason": ct_args["reason"],
            "approval": p_ct_alice,
        },
    )
    assert r_ct_alice.status_code == 404

    # [MEDIUM-1 & MEDIUM-3] GraphQL evaluateCuaActionGate rejects v1 downgrade AND identical tuple reuse
    gate_args = {
        "label": "Delete Production Database",
        "hotkey": "",
        "destructiveHint": False,
        "consequentialHint": False,
        "untrustedContent": True,
        "stateChanging": True,
        "externalEgress": False,
        "requireApprovalForDestructive": True,
    }
    p_v1_gate = sign_approval_proof(
        priv_apr,
        "apr-r4-m1-v1",
        "approver:other",
        "evaluateCuaActionGate",
        gate_args,
        "idem-r4-m1-v1",
    )
    r_v1_gate = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={
            "query": """mutation Gate($inp: JSON!) { gap { evaluateCuaActionGate(input: $inp) { allowed } } }""",
            "variables": {"inp": {**gate_args, "idempotencyKey": "idem-r4-m1-v1", "approvalProof": p_v1_gate}},
        },
    )
    assert r_v1_gate.status_code == 403

    # [LOW-1] branchId included in canonical_gate_args + HTTP Idempotency-Key fallback
    gate_br_args = {**gate_args, "branchId": "infitrans_br_r4"}
    p_br_v2 = sign_approval_proof_v2(
        priv_apr,
        TEST_USER_A["id"],
        "infitrans_br_r4",
        "apr-r4-m3-once",
        "approver:other",
        "evaluateCuaActionGate",
        gate_br_args,
        "idem-r4-m3-once",
    )
    r_once_1 = client.post(
        "/graphql",
        headers={**v150_env["headers_a"], "Idempotency-Key": "idem-r4-m3-once"},
        json={
            "query": """mutation Gate($inp: JSON!) { gap { evaluateCuaActionGate(input: $inp) { allowed approvalVersion } } }""",
            "variables": {"inp": {**gate_br_args, "approvalProof": p_br_v2}},
        },
    )
    assert r_once_1.status_code == 200, r_once_1.text
    assert r_once_1.json()["data"]["gap"]["evaluateCuaActionGate"]["approvalVersion"] == "v2"
    r_once_2 = client.post(
        "/graphql",
        headers={**v150_env["headers_a"], "Idempotency-Key": "idem-r4-m3-once"},
        json={
            "query": """mutation Gate($inp: JSON!) { gap { evaluateCuaActionGate(input: $inp) { allowed } } }""",
            "variables": {"inp": {**gate_br_args, "approvalProof": p_br_v2}},
        },
    )
    assert r_once_2.status_code == 403

    # Direct ApprovalReplayGuard.consume_once_for_tenant single-use check
    guard = ApprovalReplayGuard()
    assert guard.consume_once_for_tenant("t1", "a1", "ik1", operation="op", args_hash_hex="h") is True
    assert guard.consume_once_for_tenant("t1", "a1", "ik1", operation="op", args_hash_hex="h") is False

    # [MEDIUM-4] Top-level extensions.protocolTag: "cua" bypasses response cache
    for _ in range(2):
        r_cua_top = client.post(
            "/graphql",
            headers=v150_env["headers_a"],
            json={
                "query": "{ languages { source target } }",
                "extensions": {"protocolTag": "cua"},
            },
        )
        assert r_cua_top.status_code == 200
        assert r_cua_top.headers.get("X-GAP-Response-Cache") is None

    # [LOW-1] GAP_MAX_RESPONSE_BYTES bound on Settings()
    monkeypatch.setenv("GAP_MAX_RESPONSE_BYTES", "120")
    assert Settings().GAP_MAX_RESPONSE_BYTES == 120

    # [LOW-2] DESCRIBE_CAPABILITIES includes approvalProofV2 & zeroUnsafeGateway; cuaCompileMacro SE_REVERSIBLE
    assert gap_ngc_mod.DESCRIBE_CAPABILITIES["approvalProofV2"] is True
    assert gap_ngc_mod.DESCRIBE_CAPABILITIES["zeroUnsafeGateway"] is True
    cua_op = next(op for op in gap_ngc_mod.OPERATIONS_CATALOG if op["name"] == "cuaCompileMacro")
    assert cua_op["sideEffectHint"] == "SE_REVERSIBLE"
    assert "idempotencyKey" in cua_op["inputSchema"]["properties"]
    assert "approvalProof" in cua_op["inputSchema"]["properties"]

    # [MEDIUM-2] Mutation.gap.decideApproval rejects v1 downgrade & accepts gap-approval-v2
    import app.database as db_mod

    tasks_mem: dict[str, dict[str, Any]] = {}

    async def _save_task(rec: dict[str, Any]) -> dict[str, Any]:
        tasks_mem[rec["task_id"]] = dict(rec)
        return dict(rec)

    async def _get_task(tid: str, owner_id: str | None = None) -> dict[str, Any] | None:
        rec = tasks_mem.get(tid)
        if rec is None:
            return None
        if owner_id and rec.get("owner_id") != owner_id:
            return None
        return dict(rec)

    monkeypatch.setattr(db_mod, "save_a2a_task", _save_task)
    monkeypatch.setattr(db_mod, "get_a2a_task", _get_task)
    tasks_mem["t-r4-apr"] = {
        "task_id": "t-r4-apr",
        "owner_id": "user:task-owner-other",
        "state": "TASK_STATE_SUBMITTED",
    }
    p_dec_v1 = sign_approval_proof(
        priv_apr,
        "apr-r4-dec-v1",
        "approver:other",
        "decideApproval",
        {"taskId": "t-r4-apr", "approvalId": "apr-r4-dec-v1", "decision": "approve"},
        "apr-r4-dec-v1",
    )
    r_dec_v1 = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={
            "query": 'mutation($p: JSON!) { gap { decideApproval(taskId: "t-r4-apr", approvalId: "apr-r4-dec-v1", decision: "approve", approval: $p) { state } } }',
            "variables": {"p": p_dec_v1},
        },
    )
    assert r_dec_v1.status_code == 403
    assert "Invalid or replayed ApprovalProof" in r_dec_v1.text

    p_dec_v2 = sign_approval_proof_v2(
        priv_apr,
        TEST_USER_A["id"],
        "infitrans-web",
        "apr-r4-dec-v2",
        "approver:other",
        "decideApproval",
        {"taskId": "t-r4-apr", "approvalId": "apr-r4-dec-v2", "decision": "approve"},
        "apr-r4-dec-v2",
    )
    r_dec_v2 = client.post(
        "/graphql",
        headers=v150_env["headers_a"],
        json={
            "query": 'mutation($p: JSON!) { gap { decideApproval(taskId: "t-r4-apr", approvalId: "apr-r4-dec-v2", decision: "approve", approval: $p) { state } } }',
            "variables": {"p": p_dec_v2},
        },
    )
    assert r_dec_v2.status_code == 200, r_dec_v2.text
    assert r_dec_v2.json()["data"]["gap"]["decideApproval"]["state"] == "TASK_STATE_COMPLETED"


