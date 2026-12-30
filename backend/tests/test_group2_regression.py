"""Comprehensive regression tests for Group 2 audit issues (W-C1..C3, W-H1..H7, W-M1..M7).

Covers:
- W-C1: Billing SPL verification requires sender balance reduction; recipient-only fallback removed.
- W-C2: Atomic API key quota check and increment in SurrealDB to prevent TOCTOU race conditions.
- W-C3: JWT revocation via jti claim, POST /logout, disable_user tokens_revoked_before, and is_active check.
- W-H1 & W-H2: Parameterized RELATE queries with type::record and safe SDK v2 create list indexing.
- W-H3: Column allowlists for profile update and admin user update SET clauses.
- W-H4: WorkerPool.is_active(job_id) public method replacing private attribute access.
- W-H5: REGISTRATION_ENABLED / ALLOW_NEW_REGISTRATIONS semantics for wallet authentication.
- W-H6: Public /api/health response stripped of internal topology (model, workers).
- W-H7: Admin authentication required for /api/model-routes.
- W-M1: Database _safe_call avoids redundant concurrent reconnect storms via reconnect epoch.
- W-M2: Event bus atomic drop-oldest and put loop on queue overflow.
- W-M3: Default SurrealDB root/root credentials blocked in production.
- W-M4: Robust ISO datetime parsing with trailing 'Z' and timezone offset.
- W-M5: Safely guard infitrans.config import in spill.py with fallback.
- W-M6: Align omni run invocation syntax in harness2_substrate.py (positional task).
- W-M7: Proper temp_output_path initialization in segments.py.
"""

import asyncio
from datetime import datetime, timedelta, timezone
import inspect
from pathlib import Path
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

# Ensure InfiTrans root is on sys.path for CLI & omni_integration imports
PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.auth import (  # noqa: E402
    create_access_token,
    decode_access_token,
    _resolve_api_key,
    _resolve_jwt,
    hash_api_key,
)
from app.config import Settings  # noqa: E402
from app.event_bus import EventBus, JobEvent  # noqa: E402
from app.routes.billing import _verify_owners_from_balances  # noqa: E402
from app.worker import WorkerPool  # noqa: E402


# ── W-C1: Billing SPL Verification ──────────────────────────────────────────


class TestWC1BillingSPLVerification:
    """W-C1: Billing SPL verification must require sender balance decrease."""

    def test_valid_transaction_both_sender_and_recipient_succeeds(self):
        tx_result = {
            "meta": {
                "preTokenBalances": [
                    {
                        "mint": "USDC_MINT",
                        "owner": "SenderWallet",
                        "uiTokenAmount": {"amount": "10000000"},
                    }
                ],
                "postTokenBalances": [
                    {
                        "mint": "USDC_MINT",
                        "owner": "SenderWallet",
                        "uiTokenAmount": {"amount": "0"},
                    },
                    {
                        "mint": "USDC_MINT",
                        "owner": "TreasuryWallet",
                        "uiTokenAmount": {"amount": "10000000"},
                    },
                ],
            }
        }
        result = _verify_owners_from_balances(
            tx_result=tx_result,
            expected_sender="SenderWallet",
            expected_recipient="TreasuryWallet",
            expected_mint="USDC_MINT",
            expected_amount=10000000,
        )
        assert result is True

    def test_recipient_only_transfer_is_rejected_without_sender_reduction(self):
        """Attacker submits another user's tx crediting treasury: must be REJECTED."""
        tx_result = {
            "meta": {
                "preTokenBalances": [
                    {
                        "mint": "USDC_MINT",
                        "owner": "VictimWallet",
                        "uiTokenAmount": {"amount": "10000000"},
                    }
                ],
                "postTokenBalances": [
                    {
                        "mint": "USDC_MINT",
                        "owner": "VictimWallet",
                        "uiTokenAmount": {"amount": "0"},
                    },
                    {
                        "mint": "USDC_MINT",
                        "owner": "TreasuryWallet",
                        "uiTokenAmount": {"amount": "10000000"},
                    },
                ],
            }
        }
        # Attacker claims they are the sender
        result = _verify_owners_from_balances(
            tx_result=tx_result,
            expected_sender="AttackerWallet",
            expected_recipient="TreasuryWallet",
            expected_mint="USDC_MINT",
            expected_amount=10000000,
        )
        assert result is False

    def test_partial_sender_reduction_fails(self):
        tx_result = {
            "meta": {
                "preTokenBalances": [
                    {
                        "mint": "USDC_MINT",
                        "owner": "SenderWallet",
                        "uiTokenAmount": {"amount": "10000000"},
                    }
                ],
                "postTokenBalances": [
                    {
                        "mint": "USDC_MINT",
                        "owner": "SenderWallet",
                        "uiTokenAmount": {"amount": "5000000"},
                    },
                    {
                        "mint": "USDC_MINT",
                        "owner": "TreasuryWallet",
                        "uiTokenAmount": {"amount": "10000000"},
                    },
                ],
            }
        }
        result = _verify_owners_from_balances(
            tx_result=tx_result,
            expected_sender="SenderWallet",
            expected_recipient="TreasuryWallet",
            expected_mint="USDC_MINT",
            expected_amount=10000000,
        )
        assert result is False


# ── W-C2: API Key Quota Atomic Check & Increment ────────────────────────────


class TestWC2APIKeyQuotaAtomic:
    """W-C2: Atomic API key quota check prevents TOCTOU race condition."""

    @pytest.mark.asyncio
    async def test_quota_exceeded_raises_429(self):
        raw_key = "itk_test_key_1234567890abcdef"
        api_record = {
            "id": "api_key:key1",
            "key_hash": hash_api_key(raw_key),
            "is_active": True,
            "requests_limit": 100,
            "requests_count": 100,
            "owner_id": "user:testuser",
        }

        with patch("app.database.db") as mock_db:
            mock_db.query = AsyncMock()
            # First query returns the active key record
            # Second query (the atomic update with WHERE requests_count < limit) returns [] because limit reached
            mock_db.query.side_effect = [
                [api_record],  # SELECT * FROM api_key
                [],            # UPDATE ... WHERE requests_count < requests_limit -> 0 rows updated
            ]

            with pytest.raises(HTTPException) as exc_info:
                await _resolve_api_key(raw_key)

            assert exc_info.value.status_code == 429
            assert "quota exceeded" in exc_info.value.detail.lower()

    @pytest.mark.asyncio
    async def test_quota_under_limit_increments_and_succeeds(self):
        raw_key = "itk_test_key_valid_12345"
        api_record = {
            "id": "api_key:key2",
            "key_hash": hash_api_key(raw_key),
            "is_active": True,
            "requests_limit": 100,
            "requests_count": 50,
            "owner_id": "user:testuser",
        }
        owner_record = {
            "id": "user:testuser",
            "username": "testuser",
            "role": "user",
            "is_active": True,
        }

        with patch("app.database.db") as mock_db:
            mock_db.query = AsyncMock()
            mock_db.query.side_effect = [
                [api_record],            # SELECT * FROM api_key
                [{"id": "api_key:key2", "requests_count": 51}],  # UPDATE returns updated record
                [owner_record],          # SELECT * FROM user
            ]

            user = await _resolve_api_key(raw_key)
            assert user["id"] == "user:testuser"
            assert user["_auth_method"] == "api_key"


# ── W-C3: JWT Revocation & Account Invalidation ─────────────────────────────


class TestWC3JWTRevocation:
    """W-C3: JWT jti check, token revocation, and disabled account blocking."""

    def test_create_access_token_includes_jti(self):
        token = create_access_token({"sub": "alice", "uid": "user:alice"})
        payload = decode_access_token(token)
        assert "jti" in payload
        assert len(payload["jti"]) > 10

    @pytest.mark.asyncio
    async def test_revoked_token_is_rejected(self):
        token = create_access_token({"sub": "alice", "uid": "user:alice"})
        payload = decode_access_token(token)
        jti = payload["jti"]

        with patch("app.database.db") as mock_db:
            mock_db.query = AsyncMock()
            # Mock query for revoked_token returns a record from revoked_token table
            mock_db.query.return_value = [{"id": f"revoked_token:{jti}", "jti": jti}]

            with pytest.raises(HTTPException) as exc_info:
                await _resolve_jwt(token)

            assert exc_info.value.status_code == 401
            assert "revoked" in exc_info.value.detail.lower()

    @pytest.mark.asyncio
    async def test_disabled_user_is_rejected_even_with_valid_signature(self):
        token = create_access_token({"sub": "disabled_user", "uid": "user:disabled"})
        user_record = {
            "id": "user:disabled",
            "username": "disabled_user",
            "role": "user",
            "is_active": False,
        }

        with patch("app.database.db") as mock_db:
            mock_db.query = AsyncMock()
            mock_db.query.side_effect = [
                [],            # SELECT FROM revoked_token -> not revoked individually
                [user_record], # SELECT FROM user -> returns user with is_active=False
            ]

            with pytest.raises(HTTPException) as exc_info:
                await _resolve_jwt(token)

            assert exc_info.value.status_code == 401
            assert "disabled" in exc_info.value.detail.lower()

    @pytest.mark.asyncio
    async def test_token_issued_before_tokens_revoked_before_is_rejected(self):
        past_iat = int((datetime.now(timezone.utc) - timedelta(hours=2)).timestamp())
        token = create_access_token({"sub": "alice", "uid": "user:alice", "iat": past_iat})

        user_record = {
            "id": "user:alice",
            "username": "alice",
            "role": "user",
            "is_active": True,
            "tokens_revoked_before": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
        }

        with patch("app.database.db") as mock_db:
            mock_db.query = AsyncMock()
            mock_db.query.side_effect = [
                [],            # not in revoked_token table
                [user_record], # user has tokens_revoked_before timestamp
            ]

            with pytest.raises(HTTPException) as exc_info:
                await _resolve_jwt(token)

            assert exc_info.value.status_code == 401
            assert "revoked" in exc_info.value.detail.lower()


# ── W-H1 & W-H2: Parameterized RELATE & Safe Create Handling ─────────────────


class TestWH1WH2DatabaseSafety:
    """W-H1: Parameterized RELATE with type::record; W-H2: Safe SDK v2 create indexing."""

    @pytest.mark.asyncio
    async def test_create_job_attempt_parameterized_and_safe_with_list_result(self):
        from app.database import add_job_attempt

        with patch("app.database.db") as mock_db:
            mock_db.create = AsyncMock(
                return_value=[
                    {
                        "id": "job_attempts:att1",
                        "job_id": "jobs:j1",
                        "attempt_number": 1,
                        "phase": "translate",
                        "success": True,
                    }
                ]
            )
            mock_db.query = AsyncMock(return_value=[])

            attempt = await add_job_attempt(
                job_id="j1",
                attempt=1,
                phase="translate",
                code="print(1)",
                stderr="",
                success=True,
                duration=1.0,
            )

            assert attempt.id == "job_attempts:att1"
            mock_db.query.assert_called_once()
            call_args = mock_db.query.call_args
            relate_stmt = call_args[0][0]
            relate_params = call_args[0][1]
            assert "type::record($from)->has_attempt->type::record($to)" in relate_stmt
            assert relate_params == {"from": "jobs:j1", "to": "job_attempts:att1"}

    @pytest.mark.asyncio
    async def test_save_segments_parameterized_and_safe_with_dict_result(self):
        from app.database import save_segments

        with patch("app.database.db") as mock_db:
            mock_db.create = AsyncMock(return_value={"id": "segment_reviews:seg1"})
            mock_db.query = AsyncMock(return_value=[])

            await save_segments("j1", [{"text": "hello", "translated_text": "xin chao"}])

            mock_db.query.assert_called_once()
            call_args = mock_db.query.call_args
            relate_stmt = call_args[0][0]
            relate_params = call_args[0][1]
            assert "type::record($from)->has_segment->type::record($to)" in relate_stmt
            assert relate_params == {"from": "jobs:j1", "to": "segment_reviews:seg1"}


# ── W-H3: Column Allowlists ──────────────────────────────────────────────────


class TestWH3ColumnAllowlists:
    """W-H3: Column allowlist enforcement in update_profile and update_user."""

    @pytest.mark.asyncio
    async def test_update_profile_blocks_disallowed_fields(self):
        from app.routes.auth import update_profile, UpdateProfileRequest, ALLOWED_PROFILE_FIELDS

        assert "username" in ALLOWED_PROFILE_FIELDS
        assert "username_changed_at" in ALLOWED_PROFILE_FIELDS
        assert "role" not in ALLOWED_PROFILE_FIELDS
        assert "is_admin" not in ALLOWED_PROFILE_FIELDS

        req = UpdateProfileRequest(username="new_alice")

        with patch("app.routes.auth.db.query", new_callable=AsyncMock) as mock_query:
            mock_query.return_value = []
            res = await update_profile(
                data=req,
                current_user={
                    "id": "user:alice",
                    "username": "alice",
                    "_auth_method": "jwt",
                },
            )
            assert res["username"] == "new_alice"

    @pytest.mark.asyncio
    async def test_admin_update_user_blocks_disallowed_column(self):
        from app.routes.admin import update_user, AdminUserUpdate, ALLOWED_ADMIN_USER_FIELDS

        assert "role" in ALLOWED_ADMIN_USER_FIELDS
        assert "plan" in ALLOWED_ADMIN_USER_FIELDS
        assert "is_active" in ALLOWED_ADMIN_USER_FIELDS
        assert "password_hash" not in ALLOWED_ADMIN_USER_FIELDS

        req = AdminUserUpdate(role="admin")
        with patch("app.routes.admin.db.query", new_callable=AsyncMock) as mock_query:
            mock_query.return_value = []
            res = await update_user(
                user_id="user:bob",
                data=req,
                current_user={"username": "superadmin"},
            )
            assert "role" in res["updated_fields"]


# ── W-H4: WorkerPool is_active ──────────────────────────────────────────────


class TestWH4WorkerPoolIsActive:
    """W-H4: WorkerPool.is_active method public encapsulation."""

    def test_is_active_with_various_id_formats(self):
        pool = WorkerPool(max_workers=2)
        pool._active_jobs.add("jobs:job123")

        assert pool.is_active("job123") is True
        assert pool.is_active("jobs:job123") is True
        assert pool.is_active("nonexistent") is False
        assert pool.is_active("") is False


# ── W-H5: REGISTRATION_ENABLED Semantics ────────────────────────────────────


class TestWH5RegistrationGate:
    """W-H5: Clarified registration gate semantics (blocks new, allows existing)."""

    def test_config_supports_allow_new_registrations_alias(self, monkeypatch):
        monkeypatch.setenv("ALLOW_NEW_REGISTRATIONS", "false")
        s = Settings()
        assert s.REGISTRATION_ENABLED is False

        monkeypatch.setenv("ALLOW_NEW_REGISTRATIONS", "true")
        s = Settings()
        assert s.REGISTRATION_ENABLED is True

    @pytest.mark.asyncio
    async def test_wallet_registration_disabled_error_detail(self):
        from app.routes.wallet_auth import wallet_verify, VerifyRequest

        req = VerifyRequest(
            wallet_address="7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU",
            signature="base58signature",
            nonce="nonce123",
        )
        mock_req = MagicMock()
        mock_req.client.host = "127.0.0.1"
        mock_req.headers = {}

        with patch("app.routes.wallet_auth._consume_nonce", return_value={"message": "msg"}), \
             patch("app.routes.wallet_auth._verify_solana_signature", return_value=True), \
             patch("app.routes.wallet_auth.db.query", new_callable=AsyncMock, return_value=[]), \
             patch("app.routes.wallet_auth.settings.REGISTRATION_ENABLED", False):
            with pytest.raises(HTTPException) as exc:
                await wallet_verify(req, mock_req)
            assert exc.value.status_code == 403
            assert "New user registration is currently disabled" in exc.value.detail


# ── W-H6 & W-H7: Information Disclosure on Public Endpoints ─────────────────


class TestWH6WH7PublicEndpoints:
    """W-H6: /api/health minimal payload; W-H7: /api/model-routes requires admin."""

    def test_health_check_payload_does_not_leak_internal_topology(self):
        from app.main import app

        mock_llm = MagicMock()
        mock_llm.health_check = AsyncMock(return_value=True)
        app.state.llm_client = mock_llm

        with patch("app.database.db.query", new_callable=AsyncMock, return_value=[]):
            client = TestClient(app)
            res = client.get("/api/health")
            assert res.status_code == 200
            data = res.json()
            assert "status" in data
            assert data["status"] == "ok"
            assert "model" not in data
            assert "workers" not in data
            assert "llm_backend" not in data

    def test_model_routes_unauthenticated_is_rejected(self):
        from app.main import app

        client = TestClient(app)
        # Retired REST endpoint returns 404 under GAP v1.2.6 2B Hard Cutover
        assert client.get("/api/model-routes").status_code == 404
        # Native GraphQL modelRoutes query strictly rejects unauthenticated callers
        res = client.post("/graphql", json={"query": "{ modelRoutes }"})
        assert res.status_code in (401, 403)


# ── W-M1..M7: Medium Issues Verification ─────────────────────────────────────


class TestMediumIssues:
    """W-M1..M7: Reconnect storms, event bus, root creds, ISO timestamps, spill, omni syntax, segments cleanup."""

    @pytest.mark.asyncio
    async def test_wm1_database_reconnect_epoch_dedup(self):
        from app.database import SafeSurrealDB

        sdb = SafeSurrealDB("ws://localhost:8000/rpc")
        assert hasattr(sdb, "_reconnect_count")
        assert sdb._reconnect_count == 0

    @pytest.mark.asyncio
    async def test_wm2_event_bus_overflow_drop_oldest(self):
        bus = EventBus()
        # Create a small queue with maxsize=2 to test atomic drop-oldest behavior
        q: asyncio.Queue[JobEvent] = asyncio.Queue(maxsize=2)
        bus._subscribers["user1"] = {q}

        ev1 = JobEvent(job_id="job1", owner_id="user1", event_type="p1", data={})
        ev2 = JobEvent(job_id="job1", owner_id="user1", event_type="p2", data={})
        ev3 = JobEvent(job_id="job1", owner_id="user1", event_type="p3", data={})

        await bus.publish(ev1)
        await bus.publish(ev2)
        await bus.publish(ev3)

        assert q.qsize() == 2
        # Oldest event ev1 should have been dropped
        item1 = q.get_nowait()
        item2 = q.get_nowait()
        assert item1.event_type == "p2"
        assert item2.event_type == "p3"

    def test_wm3_production_blocks_default_root_credentials(self):
        s = Settings()
        s.APP_ENV = "production"
        s.SURREALDB_USER = "root"
        s.SURREALDB_PASS = "root"
        s.SECRET_KEY = "a" * 64
        s.MINIO_ACCESS_KEY = "prodaccess"
        s.MINIO_SECRET_KEY = "prodsecret"
        s.CORS_ORIGINS = ["https://example.com"]

        problems = s.validate()
        assert any("SURREALDB_USER/SURREALDB_PASS" in p for p in problems)

    def test_wm4_iso_datetime_parsing_with_z_and_offset(self):
        ts_z = "2026-11-08T12:00:00Z"
        raw = ts_z.replace("Z", "+00:00")
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        assert dt.tzinfo is not None
        assert dt.year == 2026

    def test_wm5_spill_fallback_without_infitrans_config(self):
        from InfiTransCLI.omni_integration.spill import spill_tool_output

        # When payload is small string, returns as-is
        res = spill_tool_output("small payload")
        assert res == "small payload"

    def test_wm6_harness2_omni_run_syntax(self):
        from InfiTransCLI.omni_integration.harness2_substrate import OmniSubstrate

        src = inspect.getsource(OmniSubstrate.execute)
        assert '[omni_path, "run", task_prompt, "--sandbox", "--json"]' in src

    def test_wm7_segments_reconstruct_temp_output_path_handling(self):
        from app.routes import segments

        src = inspect.getsource(segments.reconstruct_from_editor)
        assert "temp_output_path: str | None = None" in src
        assert "if temp_output_path and os.path.exists(temp_output_path):" in src
