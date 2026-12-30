"""Integration Tests — Admin Dashboard Routes with RBAC.

Tests:
- Only superadmin can access admin routes (RBAC enforcement)
- Platform stats, user management, job monitor, billing analytics, system health
"""

import pytest
from unittest.mock import AsyncMock, patch, MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient


# ── Test constants ──

SUPERADMIN_USER = {
    "id": "user:admin_001",
    "username": "superadmin",
    "wallet_address": "SUPERADMIN_WALLET_ADDRESS",
    "role": "superadmin",
    "is_active": True,
}

REGULAR_USER = {
    "id": "user:regular_001",
    "username": "alice",
    "wallet_address": "ALICE_WALLET_ADDRESS",
    "role": "user",
    "is_active": True,
}


def _create_admin_test_app():
    """Create test app mounting native GAP GraphQL."""
    from app.routes.gap_graphql import router as gap_graphql_router

    test_app = FastAPI()
    test_app.include_router(gap_graphql_router, tags=["GAP GraphQL"])
    return test_app


def _gql(client: TestClient, query: str, *, variables=None, headers=None):
    payload: dict = {"query": query}
    if variables is not None:
        payload["variables"] = variables
    return client.post("/graphql", json=payload, headers=headers)


@pytest.fixture
def admin_app_and_client():
    """Test app + client with admin routing."""
    import app.database as db_mod

    mock_db = MagicMock()

    async def mock_query(query_str, params=None):
        if params is None:
            params = {}
        # User lookup for JWT or adminUser/update detail
        if "FROM type::record($uid)" in query_str:
            uid = params.get("uid", "")
            if uid == SUPERADMIN_USER["id"]:
                return [dict(SUPERADMIN_USER)]
            return [dict(REGULAR_USER)]
        if "FROM user WHERE username" in query_str:
            username = params.get("username", "")
            if username == "superadmin":
                return [SUPERADMIN_USER]
            elif username == "alice":
                return [REGULAR_USER]
            return []
        # Count queries
        if "count()" in query_str.lower() and "GROUP ALL" in query_str:
            return [{"count": 42}]
        # Generic list
        if "FROM user" in query_str:
            return [SUPERADMIN_USER, REGULAR_USER]
        if "FROM jobs" in query_str:
            return []
        if "FROM payment" in query_str:
            return []
        if "FROM api_key" in query_str:
            return []
        if "math::sum" in query_str:
            return [{"total": 1250}]
        if "INFO FOR DB" in query_str:
            return []
        # Update queries (user edit, disable)
        if "UPDATE" in query_str:
            return []
        if "DELETE" in query_str:
            return []
        return []

    mock_db.query = AsyncMock(side_effect=mock_query)
    mock_db.select = AsyncMock(return_value=None)
    mock_db.delete = AsyncMock()
    mock_db.create = AsyncMock(return_value=[{}])
    mock_db.merge = AsyncMock()

    with (
        patch.object(db_mod, "db", mock_db),
        patch("app.auth.SUPERADMIN_WALLET", "SUPERADMIN_WALLET_ADDRESS"),
        patch(
            "app.routes.admin._get_storage_stats",
            return_value={"uploads_bytes": 0, "outputs_bytes": 0, "total_bytes": 0},
        ),
    ):
        test_app = _create_admin_test_app()
        client = TestClient(test_app, raise_server_exceptions=False)
        yield test_app, client, mock_db


@pytest.fixture
def superadmin_headers():
    from app.auth import create_access_token
    from datetime import timedelta

    token = create_access_token(
        data={"sub": "superadmin"}, expires_delta=timedelta(hours=1)
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def regular_headers():
    from app.auth import create_access_token
    from datetime import timedelta

    token = create_access_token(data={"sub": "alice"}, expires_delta=timedelta(hours=1))
    return {"Authorization": f"Bearer {token}"}


# ══════════════════════════════════════════════════════
#  RBAC Enforcement
# ══════════════════════════════════════════════════════


class TestAdminRBAC:
    """Only superadmin can access admin GraphQL operations."""

    def test_unauthenticated_denied(self, admin_app_and_client):
        _, client, _ = admin_app_and_client
        resp = _gql(client, "{ adminStats }")
        assert resp.status_code in (401, 403)

    def test_regular_user_denied(self, admin_app_and_client, regular_headers):
        _, client, _ = admin_app_and_client
        resp = _gql(client, "{ adminStats }", headers=regular_headers)
        assert resp.status_code == 403
        assert "Insufficient role" in resp.json()["errors"][0]["message"]

    def test_superadmin_allowed(self, admin_app_and_client, superadmin_headers):
        _, client, _ = admin_app_and_client
        resp = _gql(client, "{ adminStats }", headers=superadmin_headers)
        assert resp.status_code == 200

    def test_regular_user_denied_users(self, admin_app_and_client, regular_headers):
        _, client, _ = admin_app_and_client
        resp = _gql(client, "{ adminUsers }", headers=regular_headers)
        assert resp.status_code == 403

    def test_regular_user_denied_jobs(self, admin_app_and_client, regular_headers):
        _, client, _ = admin_app_and_client
        resp = _gql(client, "{ adminJobs { jobs { id status } total page pages } }", headers=regular_headers)
        assert resp.status_code == 403

    def test_regular_user_denied_system(self, admin_app_and_client, regular_headers):
        _, client, _ = admin_app_and_client
        resp = _gql(client, "{ adminSystemConfig }", headers=regular_headers)
        assert resp.status_code == 403

    def test_regular_user_denied_billing(self, admin_app_and_client, regular_headers):
        _, client, _ = admin_app_and_client
        resp = _gql(client, "{ adminBillingRevenue }", headers=regular_headers)
        assert resp.status_code == 403


# ══════════════════════════════════════════════════════
#  Platform Stats
# ══════════════════════════════════════════════════════


class TestAdminStats:
    """Admin stats GraphQL query returns structured platform data."""

    def test_stats_structure(self, admin_app_and_client, superadmin_headers):
        _, client, _ = admin_app_and_client
        resp = _gql(client, "{ adminStats }", headers=superadmin_headers)
        assert resp.status_code == 200
        data = resp.json()["data"]["adminStats"]
        assert "users" in data
        assert "jobs" in data
        assert "revenue" in data
        assert "storage" in data
        assert "recent_jobs" in data

    def test_stats_users_section(self, admin_app_and_client, superadmin_headers):
        _, client, _ = admin_app_and_client
        data = _gql(client, "{ adminStats }", headers=superadmin_headers).json()["data"]["adminStats"]
        assert "total" in data["users"]
        assert "active" in data["users"]

    def test_stats_revenue_section(self, admin_app_and_client, superadmin_headers):
        _, client, _ = admin_app_and_client
        data = _gql(client, "{ adminStats }", headers=superadmin_headers).json()["data"]["adminStats"]
        assert "total_usdc" in data["revenue"]
        assert "this_month_usdc" in data["revenue"]


# ══════════════════════════════════════════════════════
#  User Management
# ══════════════════════════════════════════════════════


class TestAdminUserManagement:
    """Admin user CRUD operations via GraphQL."""

    def test_list_all_users(self, admin_app_and_client, superadmin_headers):
        _, client, _ = admin_app_and_client
        resp = _gql(client, "{ adminUsers }", headers=superadmin_headers)
        assert resp.status_code == 200
        data = resp.json()["data"]["adminUsers"]
        assert "users" in data
        assert "total" in data
        assert "page" in data
        assert "limit" in data

    def test_list_users_pagination(self, admin_app_and_client, superadmin_headers):
        _, client, _ = admin_app_and_client
        resp = _gql(
            client,
            "{ adminUsers(limit: 5, offset: 0) }",
            headers=superadmin_headers,
        )
        assert resp.status_code == 200
        data = resp.json()["data"]["adminUsers"]
        assert data["page"] == 1
        assert data["limit"] == 5

    def test_list_users_search(self, admin_app_and_client, superadmin_headers):
        _, client, _ = admin_app_and_client
        resp = _gql(
            client,
            '{ adminUsers(search: "alice") }',
            headers=superadmin_headers,
        )
        assert resp.status_code == 200

    def test_list_users_filter_by_plan(self, admin_app_and_client, superadmin_headers):
        _, client, _ = admin_app_and_client
        resp = _gql(
            client,
            '{ adminUsers(plan: "pro") }',
            headers=superadmin_headers,
        )
        assert resp.status_code == 200

    def test_update_user_role(self, admin_app_and_client, superadmin_headers):
        _, client, mock_db = admin_app_and_client
        resp = _gql(
            client,
            'mutation { adminUpdateUser(userId: "admin_001", role: "admin") { id role } }',
            headers=superadmin_headers,
        )
        assert resp.status_code == 200
        update_calls = [
            c.args[0] for c in mock_db.query.call_args_list if "UPDATE type::record" in c.args[0]
        ]
        assert any("role = $role" in q for q in update_calls)

    def test_update_user_plan(self, admin_app_and_client, superadmin_headers):
        _, client, _ = admin_app_and_client
        resp = _gql(
            client,
            'mutation { adminUpdateUser(userId: "admin_001", plan: "pro") { id plan } }',
            headers=superadmin_headers,
        )
        assert resp.status_code == 200

    def test_update_user_invalid_role(self, admin_app_and_client, superadmin_headers):
        _, client, _ = admin_app_and_client
        resp = _gql(
            client,
            'mutation { adminUpdateUser(userId: "admin_001", role: "godmode") { id } }',
            headers=superadmin_headers,
        )
        assert resp.status_code == 400

    def test_update_user_no_fields(self, admin_app_and_client, superadmin_headers):
        _, client, _ = admin_app_and_client
        resp = _gql(
            client,
            'mutation { adminUpdateUser(userId: "admin_001") { id } }',
            headers=superadmin_headers,
        )
        assert resp.status_code == 400

    def test_disable_user(self, admin_app_and_client, superadmin_headers):
        _, client, mock_db = admin_app_and_client
        resp = _gql(
            client,
            'mutation { adminDisableUser(userId: "regular_001", disabled: true) { id is_active } }',
            headers=superadmin_headers,
        )
        assert resp.status_code == 200
        update_calls = [
            (c.args[0], c.args[1])
            for c in mock_db.query.call_args_list
            if "tokens_revoked_before" in c.args[0]
        ]
        assert update_calls and update_calls[-1][1]["active"] is False

    def test_enable_user(self, admin_app_and_client, superadmin_headers):
        _, client, mock_db = admin_app_and_client
        resp = _gql(
            client,
            'mutation { adminDisableUser(userId: "regular_001", disabled: false) { id is_active } }',
            headers=superadmin_headers,
        )
        assert resp.status_code == 200
        update_calls = [
            (c.args[0], c.args[1])
            for c in mock_db.query.call_args_list
            if "SET is_active = $active" in c.args[0]
        ]
        assert update_calls and update_calls[-1][1]["active"] is True


# ══════════════════════════════════════════════════════
#  Job Monitor
# ══════════════════════════════════════════════════════


class TestAdminJobMonitor:
    """Admin job monitoring operations via GraphQL."""

    def test_list_all_jobs(self, admin_app_and_client, superadmin_headers):
        _, client, _ = admin_app_and_client
        resp = _gql(client, "{ adminJobs { jobs { id status } total page pages } }", headers=superadmin_headers)
        assert resp.status_code == 200
        data = resp.json()["data"]["adminJobs"]
        assert isinstance(data["jobs"], list)
        assert "total" in data
        assert "page" in data
        assert "pages" in data

    def test_list_jobs_filter_status(self, admin_app_and_client, superadmin_headers):
        _, client, _ = admin_app_and_client
        resp = _gql(
            client,
            '{ adminJobs(status: "completed") { jobs { id status } total page pages } }',
            headers=superadmin_headers,
        )
        assert resp.status_code == 200


# ══════════════════════════════════════════════════════
#  Billing
# ══════════════════════════════════════════════════════


class TestAdminBilling:
    """Admin revenue analytics via GraphQL."""

    def test_revenue_analytics(self, admin_app_and_client, superadmin_headers):
        _, client, _ = admin_app_and_client
        resp = _gql(client, "{ adminBillingRevenue }", headers=superadmin_headers)
        assert resp.status_code == 200
        data = resp.json()["data"]["adminBillingRevenue"]
        assert "total_usdc" in data
        assert "period" in data

    def test_revenue_analytics_period(self, admin_app_and_client, superadmin_headers):
        _, client, _ = admin_app_and_client
        resp = _gql(
            client,
            '{ adminBillingRevenue(period: "7d") }',
            headers=superadmin_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["data"]["adminBillingRevenue"]["period"] == "7d"

    def test_all_payments_list(self, admin_app_and_client, superadmin_headers):
        _, client, _ = admin_app_and_client
        resp = _gql(
            client,
            "{ adminBillingPayments { payments { id plan amount_usdc } total page pages } }",
            headers=superadmin_headers,
        )
        assert resp.status_code == 200
        data = resp.json()["data"]["adminBillingPayments"]
        assert isinstance(data["payments"], list)
        assert "total" in data
        assert "page" in data
        assert "pages" in data


# ══════════════════════════════════════════════════════
#  System Health & Config
# ══════════════════════════════════════════════════════


class TestAdminSystem:
    """Admin system health and config via GraphQL."""

    def test_get_platform_config(self, admin_app_and_client, superadmin_headers):
        _, client, _ = admin_app_and_client
        resp = _gql(client, "{ adminSystemConfig }", headers=superadmin_headers)
        assert resp.status_code == 200
        data = resp.json()["data"]["adminSystemConfig"]
        assert "llm" in data
        assert "translation" in data
        assert "security" in data

    def test_update_config(self, admin_app_and_client, superadmin_headers):
        _, client, _ = admin_app_and_client
        resp = _gql(
            client,
            "mutation($cfg: JSON!) { adminUpdateSystemConfig(config: $cfg) }",
            variables={"cfg": {"registration_enabled": False}},
            headers=superadmin_headers,
        )
        assert resp.status_code == 200
        assert "changes" in resp.json()["data"]["adminUpdateSystemConfig"]
        # Restore registration_enabled
        _gql(
            client,
            "mutation($cfg: JSON!) { adminUpdateSystemConfig(config: $cfg) }",
            variables={"cfg": {"registration_enabled": True}},
            headers=superadmin_headers,
        )

    def test_update_config_no_changes(self, admin_app_and_client, superadmin_headers):
        _, client, _ = admin_app_and_client
        resp = _gql(
            client,
            "mutation($cfg: JSON!) { adminUpdateSystemConfig(config: $cfg) }",
            variables={"cfg": {}},
            headers=superadmin_headers,
        )
        assert resp.status_code == 400

    def test_update_config_invalid_workers(
        self, admin_app_and_client, superadmin_headers
    ):
        _, client, _ = admin_app_and_client
        resp = _gql(
            client,
            "mutation($cfg: JSON!) { adminUpdateSystemConfig(config: $cfg) }",
            variables={"cfg": {"max_workers": 0}},
            headers=superadmin_headers,
        )
        assert resp.status_code == 400
