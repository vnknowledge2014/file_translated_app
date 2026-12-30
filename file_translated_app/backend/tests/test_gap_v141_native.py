"""GAP v1.4.1 (Milestone M18) native System-1 Decision v2, NOUL 2-key & config tests."""

from __future__ import annotations

import copy
import io
import json
import urllib.error
import urllib.request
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
    format_decision_warnings,
    verify_agent_card_signatures,
)
from app.agent.system1 import QuestionAnswer, System1Engine
from app.auth import create_access_token
from app.config import Settings, settings
from app.database import JobRecord
from app.routes.gap_graphql import reset_operation_cache, reset_response_cache
from app.security import upload_limiter
from tests.conftest import TEST_USER_A, TEST_USER_B


class _V141SurrealDouble:
    """Minimal in-memory Surreal double supporting JWT auth & A2A tasks."""

    def __init__(self) -> None:
        self.users: dict[str, dict[str, Any]] = {}
        self.api_keys: dict[str, dict[str, Any]] = {}
        self.jobs: dict[str, JobRecord] = {}
        self.a2a_tasks: dict[str, dict[str, Any]] = {}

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
        return []

    async def select(self, record_id: str) -> Any:
        if record_id in self.jobs:
            return self.jobs[record_id].model_dump()
        return None


@pytest.fixture
def v141_env(monkeypatch: pytest.MonkeyPatch):
    now = datetime.now(timezone.utc)
    store = _V141SurrealDouble()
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
    store.jobs["jobs:v141_a1"] = JobRecord(
        id="jobs:v141_a1",
        filename="m18_contract.docx",
        file_type="docx",
        file_path="uploads/v141_a1/m18_contract.docx",
        owner_id=TEST_USER_A["id"],
        status="completed",
        progress=1.0,
        source_lang="ja",
        target_lang="vi",
        domain="legal",
        model="gemini",
        segments_count=1,
        created_at=now,
        updated_at=now,
    )

    priv_srv, pub_srv = generate_ed25519_keypair(backend="pure_python")
    srv_pem = export_ed25519_privkey_pem(priv_srv).decode("ascii")
    _, pub_apr = generate_ed25519_keypair(backend="pure_python")
    apr_pub_pem = export_ed25519_pubkey_pem(pub_apr).decode("ascii")

    monkeypatch.setattr(settings, "GAP_ENABLED", True)
    monkeypatch.setattr(settings, "GAP_CONNECTOR_AUTH_SECRET", "v141-connector-secret-1234567890")
    monkeypatch.setattr(settings, "GAP_RECEIPT_SIGNING_KEY", srv_pem)
    monkeypatch.setattr(settings, "GAP_APPROVAL_PUBKEY", apr_pub_pem)
    monkeypatch.setattr(settings, "GAP_ROUTER_PROVIDER", "disabled")
    monkeypatch.setattr(settings, "GAP_ROUTER_PQC_TLS_MODE", "hybrid_preferred")
    monkeypatch.setattr(settings, "SYSTEM1_MIN_CONFIDENCE", None)
    monkeypatch.setattr(settings, "SYSTEM1_MAX_LEN", None)
    upload_limiter._hits.clear()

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
        patch.object(db_mod, "save_a2a_task", side_effect=fake_save_a2a_task),
        patch.object(db_mod, "get_a2a_task", side_effect=fake_get_a2a_task),
    ):
        reset_response_cache()
        reset_operation_cache()
        client = TestClient(app)
        yield {
            "client": client,
            "pub_srv": pub_srv,
            "headers_a": {"Authorization": f"Bearer {token_a}"},
            "ngc_headers_a": {
                "Authorization": f"Bearer {token_a}",
                "Content-Type": "application/json",
            },
        }

    reset_response_cache()
    reset_operation_cache()


def test_gap_v141_m18_capabilities_status_and_signed_agent_card(
    v141_env, monkeypatch: pytest.MonkeyPatch
):
    client: TestClient = v141_env["client"]
    assert GAP_PROTOCOL_VERSION in ("1.4.1", "1.5.0", "1.5.1", "2.0.0", "2.0.1", "2.1.0", "2.1.1", "2.2.0")

    expected_providers = ["gemini_decisions", "jev_lts", "laya_serve"]

    # Facade status exposes current GAP version & M18 S1 v2 metadata
    r_status = client.get("/api/gap/status", headers=v141_env["headers_a"])
    assert r_status.status_code == 200
    st = r_status.json()
    assert st["gapVersion"] == GAP_PROTOCOL_VERSION
    assert st["s1DecisionV2"] is True
    assert st["noulTwoKeyCriteria"] is True
    assert st["s1Providers"] == expected_providers
    assert st["capabilities"]["s1DecisionV2"] is True
    assert st["capabilities"]["noulTwoKeyCriteria"] is True
    assert st["capabilities"]["s1Providers"] == expected_providers

    # GraphQL gapStatus, gap.status, and gap.metaGraph advertise M18 + s1Router summary
    monkeypatch.setattr(settings, "GAP_ROUTER_PROVIDER", "laya")
    monkeypatch.setattr(settings, "GAP_ROUTER_PQC_TLS_MODE", "hybrid_strict")
    monkeypatch.setattr(settings, "SYSTEM1_MODEL", "vega")
    monkeypatch.setattr(settings, "SYSTEM1_MIN_CONFIDENCE", 0.75)
    monkeypatch.setattr(settings, "SYSTEM1_MAX_LEN", 73728)

    gql_q = """
    {
      gapStatus {
        gapVersion s1DecisionV2 noulTwoKeyCriteria s1Providers
        s1Router { provider model pqcTlsMode minConfidence maxLen }
      }
      gap {
        status {
          gapVersion s1DecisionV2 noulTwoKeyCriteria s1Providers
          s1Router { provider model pqcTlsMode minConfidence maxLen }
        }
        metaGraph {
          version s1DecisionV2 noulTwoKeyCriteria s1Providers
          s1Router { provider model pqcTlsMode minConfidence maxLen }
        }
      }
    }
    """
    r_gql = client.post("/graphql", headers=v141_env["headers_a"], json={"query": gql_q})
    assert r_gql.status_code == 200
    gql_data = r_gql.json()["data"]
    for view in (
        gql_data["gapStatus"],
        gql_data["gap"]["status"],
        gql_data["gap"]["metaGraph"],
    ):
        assert view["s1DecisionV2"] is True
        assert view["noulTwoKeyCriteria"] is True
        assert view["s1Providers"] == expected_providers
        assert view["s1Router"] == {
            "provider": "laya_serve",
            "model": "vega",
            "pqcTlsMode": "hybrid_strict",
            "minConfidence": 0.75,
            "maxLen": 73728,
        }

    # AG-UI capabilities advertise GAP_PROTOCOL_VERSION & M18 fields
    for path in ("/ag-ui/capabilities", "/api/gap/ag-ui/capabilities"):
        r_cap = client.get(path)
        assert r_cap.status_code == 200
        cap = r_cap.json()
        assert cap["gapVersion"] == GAP_PROTOCOL_VERSION
        assert f"GraphQL Native {GAP_PROTOCOL_VERSION}" in cap["protocolAxes"]
        assert cap["s1DecisionV2"] is True
        assert cap["noulTwoKeyCriteria"] is True
        assert cap["s1Providers"] == expected_providers

    # NGC Describe advertises GAP_PROTOCOL_VERSION & M18 fields
    r_desc = client.post(
        "/gap/ngc/v1/Describe", headers=v141_env["ngc_headers_a"], json={}
    )
    assert r_desc.status_code == 200
    desc = r_desc.json()["description"]
    assert desc["gapVersion"] == GAP_PROTOCOL_VERSION
    assert desc["s1DecisionV2"] is True
    assert desc["noulTwoKeyCriteria"] is True
    assert desc["s1Providers"] == expected_providers
    assert desc["capabilities"]["s1DecisionV2"] is True
    assert desc["capabilities"]["noulTwoKeyCriteria"] is True
    assert desc["capabilities"]["s1Providers"] == expected_providers

    # Signed A2A AgentCard carries GAP_PROTOCOL_VERSION M18 capabilities with valid detached EdDSA JWS
    for card_path in (
        "/.well-known/agent-card.json",
        "/api/gap/agent-card.json",
        "/.well-known/agent.json",
    ):
        r_card = client.get(card_path)
        assert r_card.status_code == 200
        card = r_card.json()
        assert card["gapVersion"] == GAP_PROTOCOL_VERSION
        assert card["capabilities"]["s1DecisionV2"] is True
        assert card["capabilities"]["noulTwoKeyCriteria"] is True
        assert card["capabilities"]["s1Providers"] == expected_providers
        assert verify_agent_card_signatures(card, v141_env["pub_srv"]) is True


def test_gap_v141_noul_2key_criteria_validation_and_graphql_400(
    v141_env, monkeypatch: pytest.MonkeyPatch
):
    client: TestClient = v141_env["client"]
    decide_q = """query GapDecide($input: DecideInput!) {
  gap {
    decide(input: $input) {
      status model router inputTokens outputTokens warning
      answers { key kind noul yes confidence probabilities { key probability } }
    }
  }
}"""

    # 1. Omitted criteria on NOUL -> 200 OK, outputTokens == 0
    r_omitted = client.post(
        "/graphql",
        headers=v141_env["headers_a"],
        json={
            "query": decide_q,
            "variables": {
                "input": {
                    "state": "Indemnification clause applies.",
                    "questions": [
                        {
                            "key": "is_legal",
                            "kind": "NOUL",
                            "instructions": "Is this legal text?",
                        }
                    ],
                }
            },
        },
    )
    assert r_omitted.status_code == 200
    batch_omitted = r_omitted.json()["data"]["gap"]["decide"]
    assert batch_omitted["outputTokens"] == 0
    assert batch_omitted["answers"][0]["kind"] == "NOUL"

    # 2. Exact 2-key {"true", "false"} criteria on NOUL -> 200 OK & forwarded to evaluator
    seen_specs: list[dict[str, Any]] = []

    class _SpyEvaluator:
        model = "laya-serve:vega"
        router_id = "s1:laya-serve:vega"
        last_batch_meta: dict[str, Any] = {}

        def evaluate(self, prompt: str, questions: dict[str, dict[str, Any]]):
            seen_specs.append(copy.deepcopy(questions))
            return {
                "is_legal": QuestionAnswer(
                    qtype="noul",
                    value=0.91,
                    confidence=0.88,
                    level="high",
                    probabilities={"true": 0.91, "false": 0.09},
                )
            }

    monkeypatch.setattr(gap_graphql_mod, "system1_engine", _SpyEvaluator())
    r_valid_2k = client.post(
        "/graphql",
        headers=v141_env["headers_a"],
        json={
            "query": decide_q,
            "variables": {
                "input": {
                    "state": "Indemnification clause applies.",
                    "questions": [
                        {
                            "key": "is_legal",
                            "kind": "NOUL",
                            "instructions": "Is this legal text?",
                            "criteria": [
                                {"key": "true", "description": "Contains legal terms"},
                                {"key": "false", "description": "Plain casual prose"},
                            ],
                        }
                    ],
                }
            },
        },
    )
    assert r_valid_2k.status_code == 200
    batch_2k = r_valid_2k.json()["data"]["gap"]["decide"]
    assert batch_2k["outputTokens"] == 0
    assert batch_2k["answers"][0]["yes"] is True
    assert batch_2k["answers"][0]["noul"] == pytest.approx(0.91)
    assert seen_specs and seen_specs[0]["is_legal"]["criteria"] == {
        "true": "Contains legal terms",
        "false": "Plain casual prose",
    }

    # 3. Invalid NOUL criteria (1-key, wrong keys, 3-key) -> 400 GAP_VALIDATION_ERROR (never 500)
    invalid_criteria_cases = [
        [{"key": "true", "description": "Only one"}],
        [{"key": "yes", "description": "Yes"}, {"key": "no", "description": "No"}],
        [
            {"key": "true", "description": "True"},
            {"key": "false", "description": "False"},
            {"key": "maybe", "description": "Third"},
        ],
    ]
    for bad_criteria in invalid_criteria_cases:
        r_bad = client.post(
            "/graphql",
            headers=v141_env["headers_a"],
            json={
                "query": decide_q,
                "variables": {
                    "input": {
                        "state": "Sample",
                        "questions": [
                            {
                                "key": "is_legal",
                                "kind": "NOUL",
                                "instructions": "Is this legal text?",
                                "criteria": bad_criteria,
                            }
                        ],
                    }
                },
            },
        )
        assert r_bad.status_code == 400, bad_criteria
        body = r_bad.json()
        assert body["errors"][0]["extensions"]["code"] == "GAP_VALIDATION_ERROR"

    # Also verify Mutation.gap.submitTask & Mutation.gap.runPipeline map INVALID_ARGUMENT -> 400 GAP_VALIDATION_ERROR
    for mut_doc in (
        """mutation BadSubmit($d: DecideInput!) {
          gap { submitTask(input: { kind: "decide", decide: $d }) { id } }
        }""",
        """mutation BadPipe($d: DecideInput!) {
          gap { runPipeline(input: { decide: $d }) { id status } }
        }""",
    ):
        r_mut = client.post(
            "/graphql",
            headers=v141_env["headers_a"],
            json={
                "query": mut_doc,
                "variables": {
                    "d": {
                        "state": "Sample",
                        "questions": [
                            {
                                "key": "q1",
                                "kind": "NOUL",
                                "instructions": "Check",
                                "criteria": [{"key": "true", "description": "Missing false"}],
                            }
                        ],
                    }
                },
            },
        )
        assert r_mut.status_code == 400
        assert r_mut.json()["errors"][0]["extensions"]["code"] == "GAP_VALIDATION_ERROR"


def test_gap_v141_conformal_decision_warnings_and_unbound(
    v141_env, monkeypatch: pytest.MonkeyPatch
):
    client: TestClient = v141_env["client"]
    decide_q = """query GapDecide($input: DecideInput!) {
  gap {
    decide(input: $input) {
      status model router inputTokens outputTokens warning
      answers { key kind choice noul yes confidence }
    }
  }
}"""

    class _ConformalWarnEvaluator:
        model = "laya-serve:vega"
        router_id = "s1:laya-serve:vega"

        def __init__(self, *, truncated: bool, include_abstain_review: bool) -> None:
            self.last_batch_meta = {
                "input_tokens": 31,
                "truncated": truncated,
                "state_tokens_dropped": 42 if truncated else 0,
                "routing_model": "laya-serve:vega",
                "answer_meta": {
                    "q_abstain": QuestionAnswer(
                        qtype="choice",
                        value="legal",
                        confidence=0.25,
                        level="low",
                        probabilities={"legal": 0.52, "general": 0.48},
                        abstain=True if include_abstain_review else False,
                        route="review" if include_abstain_review else "fast",
                        unbound=False,
                    ),
                    "q_review": QuestionAnswer(
                        qtype="choice",
                        value="legal",
                        confidence=0.42,
                        level="low",
                        probabilities={"legal": 0.65, "general": 0.35},
                        abstain=False,
                        route="review" if include_abstain_review else "fast",
                        unbound=False,
                    ),
                    "q_unbound_only": QuestionAnswer(
                        qtype="noul",
                        value=0.92,
                        confidence=0.91,
                        level="high",
                        probabilities={"true": 0.92, "false": 0.08},
                        abstain=False,
                        route="fast",
                        unbound=True,
                    ),
                },
            }

        def evaluate(self, prompt: str, questions: dict[str, dict[str, Any]]):
            return dict(self.last_batch_meta["answer_meta"])

    decide_vars = {
        "input": {
            "state": "Ambiguous contract section",
            "questions": [
                {
                    "key": "q_abstain",
                    "kind": "CHOICE",
                    "instructions": "Domain 1",
                    "criteria": [
                        {"key": "legal", "description": "Legal"},
                        {"key": "general", "description": "General"},
                    ],
                },
                {
                    "key": "q_review",
                    "kind": "CHOICE",
                    "instructions": "Domain 2",
                    "criteria": [
                        {"key": "legal", "description": "Legal"},
                        {"key": "general", "description": "General"},
                    ],
                },
                {
                    "key": "q_unbound_only",
                    "kind": "NOUL",
                    "instructions": "Check ok",
                },
            ],
        }
    }

    # Case 1: ABSTAIN + REVIEW + TRUNCATED emitted; informational unbound alone omitted
    monkeypatch.setattr(
        gap_graphql_mod,
        "system1_engine",
        _ConformalWarnEvaluator(truncated=True, include_abstain_review=True),
    )
    r_warn = client.post(
        "/graphql",
        headers=v141_env["headers_a"],
        json={"query": decide_q, "variables": decide_vars},
    )
    assert r_warn.status_code == 200
    batch_warn = r_warn.json()["data"]["gap"]["decide"]
    assert batch_warn["outputTokens"] == 0
    assert batch_warn["inputTokens"] == 31
    assert batch_warn["warning"] == (
        "GAP_DECISION_ABSTAIN(q_abstain); GAP_DECISION_REVIEW(q_review); "
        "GAP_DECISION_TRUNCATED(dropped=42)"
    )

    # Case 2: informational unbound=True alone emits NO warning
    monkeypatch.setattr(
        gap_graphql_mod,
        "system1_engine",
        _ConformalWarnEvaluator(truncated=False, include_abstain_review=False),
    )
    r_clean = client.post(
        "/graphql",
        headers=v141_env["headers_a"],
        json={"query": decide_q, "variables": decide_vars},
    )
    assert r_clean.status_code == 200
    batch_clean = r_clean.json()["data"]["gap"]["decide"]
    assert batch_clean["outputTokens"] == 0
    assert batch_clean["warning"] is None

    # Direct unit parity check on format_decision_warnings
    assert (
        format_decision_warnings(
            ["a", "b"],
            {
                "a": {"unbound": True, "abstain": False, "route": "fast"},
                "b": {"unbound": True},
            },
        )
        is None
    )


def test_config_v141_router_and_system1_validate(monkeypatch: pytest.MonkeyPatch):
    for key in (
        "GAP_ROUTER_PROVIDER",
        "GAP_ROUTER_PQC_TLS_MODE",
        "SYSTEM1_MIN_CONFIDENCE",
        "SYSTEM1_MAX_LEN",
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

    # Defaults valid
    cfg_default = _make_prod_cfg()
    assert cfg_default.GAP_ROUTER_PROVIDER == "disabled"
    assert cfg_default.GAP_ROUTER_PQC_TLS_MODE == "hybrid_preferred"
    assert cfg_default.SYSTEM1_MIN_CONFIDENCE is None
    assert cfg_default.SYSTEM1_MAX_LEN is None
    assert not any(
        k in p
        for p in cfg_default.validate()
        for k in ("GAP_ROUTER_PROVIDER", "GAP_ROUTER_PQC_TLS_MODE", "SYSTEM1_MIN_CONFIDENCE", "SYSTEM1_MAX_LEN")
    )

    # Canonical names + aliases + valid bounds accepted
    for prov_alias in ("laya", "laya_v06", "jev_1_16", "gemini_decision_2", "laya_serve", "jev_lts", "gemini_decisions"):
        monkeypatch.setenv("GAP_ROUTER_PROVIDER", prov_alias)
        monkeypatch.setenv("GAP_ROUTER_PQC_TLS_MODE", "hybrid_strict")
        monkeypatch.setenv("SYSTEM1_MIN_CONFIDENCE", "0.75")
        monkeypatch.setenv("SYSTEM1_MAX_LEN", "73728")
        cfg_ok = _make_prod_cfg()
        assert cfg_ok.SYSTEM1_MIN_CONFIDENCE == pytest.approx(0.75)
        assert cfg_ok.SYSTEM1_MAX_LEN == 73728
        assert not any(
            k in p
            for p in cfg_ok.validate()
            for k in ("GAP_ROUTER_PROVIDER", "GAP_ROUTER_PQC_TLS_MODE", "SYSTEM1_MIN_CONFIDENCE", "SYSTEM1_MAX_LEN")
        )

    # Invalid values recorded in validate() without crashing module/Settings init
    monkeypatch.setenv("GAP_ROUTER_PROVIDER", "unknown_router")
    monkeypatch.setenv("GAP_ROUTER_PQC_TLS_MODE", "pq_invalid")
    monkeypatch.setenv("SYSTEM1_MIN_CONFIDENCE", "1.5")
    monkeypatch.setenv("SYSTEM1_MAX_LEN", "32")
    cfg_bad = _make_prod_cfg()
    probs = cfg_bad.validate()
    assert any("GAP_ROUTER_PROVIDER" in p for p in probs)
    assert any("GAP_ROUTER_PQC_TLS_MODE" in p for p in probs)
    assert any("SYSTEM1_MIN_CONFIDENCE" in p for p in probs)
    assert any("SYSTEM1_MAX_LEN" in p for p in probs)

    # Malformed non-numeric strings + out-of-range high max_len + NaN do not crash init
    monkeypatch.setenv("GAP_ROUTER_PROVIDER", "")
    monkeypatch.setenv("GAP_ROUTER_PQC_TLS_MODE", "classical_only")
    monkeypatch.setenv("SYSTEM1_MIN_CONFIDENCE", "not-a-float")
    monkeypatch.setenv("SYSTEM1_MAX_LEN", "not-an-int")
    cfg_parse_err = _make_prod_cfg()
    probs_parse = cfg_parse_err.validate()
    assert any("GAP_ROUTER_PROVIDER" in p for p in probs_parse)
    assert any("SYSTEM1_MIN_CONFIDENCE" in p for p in probs_parse)
    assert any("SYSTEM1_MAX_LEN" in p for p in probs_parse)

    monkeypatch.delenv("GAP_ROUTER_PROVIDER", raising=False)
    monkeypatch.delenv("GAP_ROUTER_PQC_TLS_MODE", raising=False)
    monkeypatch.delenv("SYSTEM1_MIN_CONFIDENCE", raising=False)
    monkeypatch.delenv("SYSTEM1_MAX_LEN", raising=False)
    cfg_rt_bad = _make_prod_cfg()
    cfg_rt_bad.SYSTEM1_MIN_CONFIDENCE = float("nan")
    cfg_rt_bad.SYSTEM1_MAX_LEN = 131_073
    probs_rt = cfg_rt_bad.validate()
    assert any("SYSTEM1_MIN_CONFIDENCE" in p for p in probs_rt)
    assert any("SYSTEM1_MAX_LEN" in p for p in probs_rt)


def test_gap_v141_wave_r1_empty_criterion_desc_rejected_across_graphql(v141_env):
    client: TestClient = v141_env["client"]
    decide_q = """query GapDecide($input: DecideInput!) {
  gap { decide(input: $input) { status outputTokens answers { key kind } } }
}"""
    submit_mut = """mutation BadSubmit($d: DecideInput!) {
  gap { submitTask(input: { kind: "decide", decide: $d }) { id } }
}"""
    pipe_mut = """mutation BadPipe($d: DecideInput!) {
  gap { runPipeline(input: { decide: $d }) { id status } }
}"""

    invalid_noul_questions = [
        {
            "key": "q_empty",
            "kind": "NOUL",
            "instructions": "Is this clause safe?",
            "criteria": [
                {"key": "true", "description": ""},
                {"key": "false", "description": "Unsafe clause"},
            ],
        },
        {
            "key": "q_whitespace",
            "kind": "NOUL",
            "instructions": "Is this clause safe?",
            "criteria": [
                {"key": "true", "description": "   \t  "},
                {"key": "false", "description": "Unsafe clause"},
            ],
        },
        {
            "key": "q_omitted_desc",
            "kind": "NOUL",
            "instructions": "Is this clause safe?",
            "criteria": [
                {"key": "true"},
                {"key": "false", "description": "Unsafe clause"},
            ],
        },
        {
            "key": "q_single_key",
            "kind": "NOUL",
            "instructions": "Is this clause safe?",
            "criteria": [
                {"key": "true", "description": "Only one criterion provided"},
            ],
        },
    ]

    for bad_q in invalid_noul_questions:
        decide_input = {"state": "Clause sample", "questions": [bad_q]}
        for query_doc, var_name in (
            (decide_q, "input"),
            (submit_mut, "d"),
            (pipe_mut, "d"),
        ):
            r = client.post(
                "/graphql",
                headers=v141_env["headers_a"],
                json={"query": query_doc, "variables": {var_name: decide_input}},
            )
            assert r.status_code == 400, (bad_q["key"], var_name)
            body = r.json()
            assert body["errors"][0]["extensions"]["code"] == "GAP_VALIDATION_ERROR"

    # Empty CHOICE description also rejected 400 GAP_VALIDATION_ERROR; omitted SCORE criteria still 200
    r_bad_choice = client.post(
        "/graphql",
        headers=v141_env["headers_a"],
        json={
            "query": decide_q,
            "variables": {
                "input": {
                    "state": "Clause sample",
                    "questions": [
                        {
                            "key": "dom",
                            "kind": "CHOICE",
                            "instructions": "Pick domain",
                            "criteria": [
                                {"key": "legal", "description": "   "},
                                {"key": "general", "description": "General prose"},
                            ],
                        }
                    ],
                }
            },
        },
    )
    assert r_bad_choice.status_code == 400
    assert r_bad_choice.json()["errors"][0]["extensions"]["code"] == "GAP_VALIDATION_ERROR"

    r_score_omitted = client.post(
        "/graphql",
        headers=v141_env["headers_a"],
        json={
            "query": decide_q,
            "variables": {
                "input": {
                    "state": "Clear translation clause",
                    "questions": [
                        {
                            "key": "clarity",
                            "kind": "SCORE",
                            "instructions": "Rate clarity 1..5",
                        }
                    ],
                }
            },
        },
    )
    assert r_score_omitted.status_code == 200
    assert r_score_omitted.json()["data"]["gap"]["decide"]["outputTokens"] == 0


def test_gap_v141_wave_r1_remote_http_fail_closed_degraded_and_model_resolution(
    v141_env, monkeypatch: pytest.MonkeyPatch
):
    client: TestClient = v141_env["client"]
    decide_q = """query GapDecide($input: DecideInput!) {
  gap {
    decide(input: $input) {
      status model router inputTokens outputTokens warning
      answers { key kind }
    }
  }
}"""
    decide_vars = {
        "input": {
            "state": "Confidential arbitration clause.",
            "questions": [
                {
                    "key": "is_legal",
                    "kind": "NOUL",
                    "instructions": "Legal clause?",
                    "criteria": [
                        {"key": "true", "description": "Legal"},
                        {"key": "false", "description": "Non-legal"},
                    ],
                }
            ],
        }
    }

    for backend_mode, expected_model in (
        ("jev_lts", "jev-1.16.0"),
        ("laya_serve", "convaiinnovations/laya"),
    ):
        for exc_factory in (
            lambda: urllib.error.HTTPError(
                "http://127.0.0.1:9999/v1/systemone",
                400,
                "Bad Request",
                None,
                io.BytesIO(b'{"error":"bad request"}'),
            ),
            lambda: urllib.error.URLError("connection refused"),
        ):

            def _failing_urlopen(req, timeout=5.0, _mk=exc_factory):
                raise _mk()

            monkeypatch.setattr(urllib.request, "urlopen", _failing_urlopen)
            eng = System1Engine(
                backend_mode=backend_mode,
                url="http://127.0.0.1:9999",
                model="openjev-latest",
                timeout=1.0,
            )
            monkeypatch.setattr(gap_graphql_mod, "system1_engine", eng)

            resp = client.post(
                "/graphql",
                headers=v141_env["headers_a"],
                json={"query": decide_q, "variables": decide_vars},
            )
            assert resp.status_code == 200
            batch = resp.json()["data"]["gap"]["decide"]
            assert batch["status"] == "DEGRADED"
            assert batch["answers"] == []
            assert batch["outputTokens"] == 0
            assert batch["warning"]
            assert "system1 evaluator degraded" in batch["warning"]
            assert batch["model"] == expected_model
            assert batch["model"] != "openjev-latest"
            assert batch["router"] == f"s1:{expected_model}"


def test_gap_v141_wave_r1_remote_score_unclamped_and_wire_schema(
    v141_env, monkeypatch: pytest.MonkeyPatch
):
    client: TestClient = v141_env["client"]
    captured_wire: list[dict[str, Any]] = []

    class _MockHttpResp:
        def __init__(self, body_bytes: bytes) -> None:
            self._body = body_bytes

        def read(self) -> bytes:
            return self._body

        def __enter__(self) -> _MockHttpResp:
            return self

        def __exit__(self, exc_type, exc, tb) -> None:
            return None

    remote_resp = {
        "model": "laya-0.6.0-vega",
        "answers": {
            "q_score_high": {
                "score": 2.8,
                "probabilities": {"0": 0.05, "1": 0.15, "2": 0.55, "3": 0.25},
                "answer_confidence": 0.87,
            },
            "q_score_mid": {
                "score": 2.0,
                "probabilities": {"0": 0.1, "1": 0.2, "2": 0.5, "3": 0.2},
                "answer_confidence": 0.79,
            },
            "q_noul": {
                "true": 0.92,
                "false": 0.08,
                "answer_confidence": 0.91,
            },
        },
        "usage": {"total_input_tokens": 27},
    }

    def _fake_urlopen(req, timeout=5.0):
        captured_wire.append(
            {
                "url": req.full_url,
                "headers": dict(req.header_items()),
                "body": json.loads(req.data.decode("utf-8")),
            }
        )
        return _MockHttpResp(json.dumps(remote_resp).encode("utf-8"))

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    eng = System1Engine(
        backend_mode="laya_serve",
        url="https://laya.local:8443",
        api_key="test-laya-token",
        model="openjev-latest",
        timeout=2.0,
    )
    monkeypatch.setattr(gap_graphql_mod, "system1_engine", eng)

    decide_q = """query GapDecide($input: DecideInput!) {
  gap {
    decide(input: $input) {
      status model router inputTokens outputTokens
      answers { key kind score noul yes confidence probabilities { key probability } }
    }
  }
}"""
    state_obj = {"doc": "Payment due within 30 days.", "lang": "en"}
    decide_vars = {
        "input": {
            "state": state_obj,
            "questions": [
                {
                    "key": "q_score_high",
                    "kind": "SCORE",
                    "instructions": "Rate accuracy 0..3",
                    "criteria": [
                        {"key": "poor", "description": "0"},
                        {"key": "fair", "description": "1"},
                        {"key": "good", "description": "2"},
                        {"key": "exact", "description": "3"},
                    ],
                },
                {
                    "key": "q_score_mid",
                    "kind": "SCORE",
                    "instructions": "Rate fluency 0..3",
                    "criteria": [
                        {"key": "broken", "description": "0"},
                        {"key": "awkward", "description": "1"},
                        {"key": "natural", "description": "2"},
                        {"key": "fluent", "description": "3"},
                    ],
                },
                {
                    "key": "q_noul",
                    "kind": "NOUL",
                    "instructions": "Terminology preserved?",
                    "criteria": [
                        {"key": "true", "description": "Terminology intact"},
                        {"key": "false", "description": "Terminology broken"},
                    ],
                },
            ],
        }
    }

    resp = client.post(
        "/graphql",
        headers=v141_env["headers_a"],
        json={"query": decide_q, "variables": decide_vars},
    )
    assert resp.status_code == 200
    batch = resp.json()["data"]["gap"]["decide"]
    assert batch["status"] == "COMPLETED"
    assert batch["model"] == "laya-0.6.0-vega"
    assert batch["router"] == "s1:laya-0.6.0-vega"
    assert batch["outputTokens"] == 0
    assert batch["inputTokens"] == 27

    ans_by_key = {a["key"]: a for a in batch["answers"]}
    assert ans_by_key["q_score_high"]["score"] == pytest.approx(2.8)
    assert ans_by_key["q_score_mid"]["score"] == pytest.approx(2.0)
    assert [p["key"] for p in ans_by_key["q_score_high"]["probabilities"]] == [
        "poor",
        "fair",
        "good",
        "exact",
    ]
    assert [p["key"] for p in ans_by_key["q_score_mid"]["probabilities"]] == [
        "broken",
        "awkward",
        "natural",
        "fluent",
    ]
    assert ans_by_key["q_noul"]["noul"] == pytest.approx(0.92)
    assert ans_by_key["q_noul"]["yes"] is True

    assert len(captured_wire) == 1
    wire_body = captured_wire[0]["body"]
    assert wire_body["model"] == "convaiinnovations/laya"
    assert wire_body["state"] == state_obj
    assert wire_body["questions"]["q_score_high"] == {
        "type": "score",
        "instructions": "Rate accuracy 0..3",
        "criteria": ["0", "1", "2", "3"],
    }
    assert wire_body["questions"]["q_noul"] == {
        "type": "noul",
        "instructions": "Terminology preserved?",
        "criteria": {
            "true": "Terminology intact",
            "false": "Terminology broken",
        },
    }

    # Also verify Gemini Decision 2 sends JSON object under `input` with `instructions` & `criteria`
    captured_wire.clear()
    eng_gemini = System1Engine(
        backend_mode="gemini_decisions",
        url="https://generativelanguage.googleapis.com",
        api_key="test-gemini-key",
        model="openjev-latest",
        timeout=2.0,
    )
    monkeypatch.setattr(gap_graphql_mod, "system1_engine", eng_gemini)
    resp_gem = client.post(
        "/graphql",
        headers=v141_env["headers_a"],
        json={"query": decide_q, "variables": decide_vars},
    )
    assert resp_gem.status_code == 200
    assert len(captured_wire) == 1
    gem_wire = captured_wire[0]["body"]
    assert gem_wire["model"] == "gemini-decision-2"
    assert gem_wire["input"] == state_obj
    assert gem_wire["questions"]["q_score_high"] == {
        "type": "score",
        "instructions": "Rate accuracy 0..3",
        "criteria": ["0", "1", "2", "3"],
    }


def test_gap_v141_wave_r3_decide_validation_and_ngc_custom_domains(v141_env):
    client: TestClient = v141_env["client"]
    decide_q = """query GapDecide($input: DecideInput!) {
  gap { decide(input: $input) { status outputTokens answers { key kind } } }
}"""

    invalid_inputs = [
        # Non-string / null / whitespace instructions
        {
            "state": "Clause sample",
            "questions": [
                {
                    "key": "q_null_instr",
                    "kind": "NOUL",
                    "instructions": None,
                }
            ],
        },
        {
            "state": "Clause sample",
            "questions": [
                {
                    "key": "q_blank_instr",
                    "kind": "NOUL",
                    "instructions": "   \n ",
                }
            ],
        },
        # Invalid non-list criteria ({}, "", 0, False)
        {
            "state": "Clause sample",
            "questions": [
                {
                    "key": "q_dict_crit",
                    "kind": "NOUL",
                    "instructions": "Valid question?",
                    "criteria": {},
                }
            ],
        },
        {
            "state": "Clause sample",
            "questions": [
                {
                    "key": "q_str_crit",
                    "kind": "NOUL",
                    "instructions": "Valid question?",
                    "criteria": "",
                }
            ],
        },
        {
            "state": "Clause sample",
            "questions": [
                {
                    "key": "q_zero_crit",
                    "kind": "NOUL",
                    "instructions": "Valid question?",
                    "criteria": 0,
                }
            ],
        },
        # Single-criterion CHOICE and SCORE rejected
        {
            "state": "Clause sample",
            "questions": [
                {
                    "key": "q_choice_1",
                    "kind": "CHOICE",
                    "instructions": "Pick one domain",
                    "criteria": [{"key": "legal", "description": "Legal text"}],
                }
            ],
        },
        {
            "state": "Clause sample",
            "questions": [
                {
                    "key": "q_score_1",
                    "kind": "SCORE",
                    "instructions": "Rate accuracy",
                    "criteria": [{"key": "only", "description": "1"}],
                }
            ],
        },
    ]

    for bad_input in invalid_inputs:
        r = client.post(
            "/graphql",
            headers=v141_env["headers_a"],
            json={"query": decide_q, "variables": {"input": bad_input}},
        )
        assert r.status_code == 400, bad_input
        assert r.json()["errors"][0]["extensions"]["code"] == "GAP_VALIDATION_ERROR"

    # LOW-R2-1b: NGC decideDomain rejects null/blank/non-string custom domain keys or values
    for bad_domains in (
        {"legal": None, "medical": "Clinical"},
        {"legal": "   ", "medical": "Clinical"},
        {"": "Legal", "medical": "Clinical"},
        {"legal": 123, "medical": "Clinical"},
        ["legal", "medical"],
    ):
        r_dom = client.post(
            "/gap/ngc/v1/Query",
            headers=v141_env["ngc_headers_a"],
            json={
                "operation": "decideDomain",
                "arguments": {
                    "text_sample": "Phase III clinical trial dosage schedule",
                    "domains": bad_domains,
                },
            },
        )
        assert r_dom.status_code == 400, bad_domains
        assert r_dom.json()["code"] == "INVALID_ARGUMENT"


def test_gap_v141_wave_r3_strict_remote_answers_degraded_and_desc_score_probs(
    v141_env, monkeypatch: pytest.MonkeyPatch
):
    client: TestClient = v141_env["client"]
    decide_q = """query GapDecide($input: DecideInput!) {
  gap {
    decide(input: $input) {
      status model router inputTokens outputTokens warning
      answers { key kind score noul yes confidence probabilities { key probability } }
    }
  }
}"""

    class _MockHttpResp:
        def __init__(self, body_bytes: bytes) -> None:
            self._body = body_bytes

        def read(self) -> bytes:
            return self._body

        def __enter__(self) -> _MockHttpResp:
            return self

        def __exit__(self, exc_type, exc, tb) -> None:
            return None

    # Case 1 & 2: Malformed HTTP 200 (missing `answers`, partial `answers`) -> DEGRADED,
    # answers=[], inputTokens=0, outputTokens=0
    two_q_vars = {
        "input": {
            "state": "Payment due within 30 days.",
            "questions": [
                {
                    "key": "q1",
                    "kind": "NOUL",
                    "instructions": "Legal text?",
                    "criteria": [
                        {"key": "true", "description": "Legal"},
                        {"key": "false", "description": "Non-legal"},
                    ],
                },
                {
                    "key": "q2",
                    "kind": "NOUL",
                    "instructions": "Urgent?",
                    "criteria": [
                        {"key": "true", "description": "Urgent"},
                        {"key": "false", "description": "Normal"},
                    ],
                },
            ],
        }
    }

    for malformed_body in (
        {"status": "ok"},
        {"answers": {"q1": {"true": 0.9, "false": 0.1, "answer_confidence": 0.85}}},
    ):
        monkeypatch.setattr(
            urllib.request,
            "urlopen",
            lambda req, timeout=5.0, _b=malformed_body: _MockHttpResp(
                json.dumps(_b).encode("utf-8")
            ),
        )
        eng = System1Engine(
            backend_mode="laya_serve",
            url="https://laya.local:8443",
            model="openjev-latest",
            timeout=2.0,
        )
        monkeypatch.setattr(gap_graphql_mod, "system1_engine", eng)
        r_deg = client.post(
            "/graphql",
            headers=v141_env["headers_a"],
            json={"query": decide_q, "variables": two_q_vars},
        )
        assert r_deg.status_code == 200, malformed_body
        batch = r_deg.json()["data"]["gap"]["decide"]
        assert batch["status"] == "DEGRADED"
        assert batch["answers"] == []
        assert batch["inputTokens"] == 0
        assert batch["outputTokens"] == 0
        assert batch["warning"]

    # Case 3: Description-keyed alphabetical SCORE probabilities map by criterion description
    # without scrambling positional indices
    desc_prob_body = {
        "model": "laya-0.6.0-vega",
        "answers": {
            "q_quality": {
                "score": 2.4,
                "probabilities": {
                    "accurate": 0.5,
                    "broken": 0.1,
                    "exact": 0.3,
                    "partial": 0.1,
                },
                "answer_confidence": 0.84,
            }
        },
        "usage": {"total_input_tokens": 19},
    }
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=5.0: _MockHttpResp(json.dumps(desc_prob_body).encode("utf-8")),
    )
    eng_ok = System1Engine(
        backend_mode="laya_serve",
        url="https://laya.local:8443",
        model="openjev-latest",
        timeout=2.0,
    )
    monkeypatch.setattr(gap_graphql_mod, "system1_engine", eng_ok)

    r_ok = client.post(
        "/graphql",
        headers=v141_env["headers_a"],
        json={
            "query": decide_q,
            "variables": {
                "input": {
                    "state": "Translation preserves terms faithfully.",
                    "questions": [
                        {
                            "key": "q_quality",
                            "kind": "SCORE",
                            "instructions": "Rate quality",
                            "criteria": [
                                {"key": "k_broken", "description": "broken"},
                                {"key": "k_partial", "description": "partial"},
                                {"key": "k_accurate", "description": "accurate"},
                                {"key": "k_exact", "description": "exact"},
                            ],
                        }
                    ],
                }
            },
        },
    )
    assert r_ok.status_code == 200
    ans = r_ok.json()["data"]["gap"]["decide"]["answers"][0]
    assert ans["score"] == pytest.approx(2.4)
    prob_map = {p["key"]: p["probability"] for p in ans["probabilities"]}
    assert prob_map == {
        "k_broken": pytest.approx(0.1),
        "k_partial": pytest.approx(0.1),
        "k_accurate": pytest.approx(0.5),
        "k_exact": pytest.approx(0.3),
    }


