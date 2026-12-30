"""Authentication routes — Wallet-only auth.

Auth flows:
    GET  /api/auth/me   → Current user info (requires JWT or API Key)
    PUT  /api/auth/me   → Update profile (username)

Wallet login is handled by routes/wallet_auth.py.
"""

import logging
import re
from datetime import datetime, timezone
from typing import Any

import jwt
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from app.auth import decode_access_token, ensure_jwt_auth, get_current_user
import app.database as _db_mod

_ORIG_DB = getattr(_db_mod, "_ORIGINAL_DB", _db_mod.db)
db = _ORIG_DB


def _get_db():
    if db is not _ORIG_DB:
        return db
    return _db_mod.db

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth", tags=["auth"])

ALLOWED_PROFILE_FIELDS = {"username", "username_changed_at"}


class UserResponse(BaseModel):
    id: str
    username: str
    role: str
    wallet_address: str | None = None
    plan: str = "free"


class UpdateProfileRequest(BaseModel):
    username: str | None = None


@router.get("/me", response_model=UserResponse)
async def read_users_me(current_user: dict = Depends(get_current_user)):
    return UserResponse(
        id=current_user.get("id"),
        username=current_user.get("username"),
        role=current_user.get("role"),
        wallet_address=current_user.get("wallet_address"),
        plan=current_user.get("plan", "free"),
    )


@router.put("/me")
async def update_profile(
    data: UpdateProfileRequest,
    current_user: dict = Depends(get_current_user),
) -> Any:
    """Update user profile (username)."""
    ensure_jwt_auth(current_user, "API keys cannot update profile. Use JWT login.")
    user_id = current_user.get("id")
    updates: dict = {}

    if data.username is not None:
        name = data.username.strip()
        if len(name) < 2 or len(name) > 32:
            raise HTTPException(400, "Username must be 2-32 characters")
        if not re.match(r"^[a-zA-Z0-9_.\- ]+$", name):
            raise HTTPException(
                400, "Username can only contain letters, numbers, spaces, and _.-"
            )

        # Check uniqueness
        result = await _get_db().query(
            "SELECT id FROM user WHERE username = $u AND id != $uid LIMIT 1",
            {"u": name, "uid": user_id},
        )
        records = result if isinstance(result, list) else [result] if result else []
        if records:
            raise HTTPException(409, "Username already taken")

        updates["username"] = name
        # Stamped so that tokens predating the rename can be rejected. Without
        # it, a still-valid legacy token (whose subject is the username) would
        # resolve to whoever claims the freed name next. See _resolve_jwt.
        updates["username_changed_at"] = datetime.now(timezone.utc).isoformat()

    if not updates:
        raise HTTPException(400, "No fields to update")

    # Enforce column allowlist (W-H3)
    for k in updates:
        if k not in ALLOWED_PROFILE_FIELDS:
            raise HTTPException(400, f"Disallowed field: {k}")

    set_clauses = ", ".join(f"{k} = ${k}" for k in updates)
    await _get_db().query(
        f"UPDATE type::record($uid) SET {set_clauses}", {"uid": user_id, **updates}
    )

    from app.routes.gap_graphql import invalidate_response_cache_for_tenant

    invalidate_response_cache_for_tenant(user_id, include_admin=True)

    return {"message": "Profile updated", **updates}


async def revoke_jwt_token(token: str, current_user: dict) -> dict[str, str]:
    """Revoke caller's JWT token by recording its jti in revoked_token (W-C3)."""
    ensure_jwt_auth(current_user, "API keys cannot invoke JWT logout. Use JWT login.")
    if not isinstance(token, str) or not token.strip():
        raise HTTPException(
            status_code=401,
            detail="Missing JWT token for revocation",
        )
    try:
        payload = decode_access_token(token.strip(), verify_exp=False)
    except jwt.PyJWTError as exc:
        logger.warning(f"Invalid JWT token provided to logout: {exc}")
        raise HTTPException(
            status_code=401,
            detail="Invalid token for revocation",
        ) from exc
    jti = payload.get("jti")
    if not isinstance(jti, str) or not jti.strip():
        raise HTTPException(
            status_code=401,
            detail="JWT missing jti claim for revocation",
        )
    exp = payload.get("exp")
    try:
        await _get_db().create(
            "revoked_token",
            {
                "jti": jti,
                "user_id": current_user.get("id"),
                "revoked_at": datetime.now(timezone.utc).isoformat(),
                "expires_at": exp,
            },
        )
    except Exception as exc:
        logger.error(f"Failed to record revoked token: {exc}")
        raise HTTPException(
            status_code=503,
            detail="Failed to persist token revocation",
        ) from exc

    from app.routes.gap_graphql import invalidate_response_cache_for_tenant

    invalidate_response_cache_for_tenant(current_user.get("id"), include_admin=True)

    return {"message": "Logged out successfully"}


@router.post("/logout")
async def logout(
    request: Request,
    current_user: dict = Depends(get_current_user),
) -> Any:
    """Revoke caller's JWT token by recording jti in revoked_token (W-C3)."""
    auth_header = request.headers.get("Authorization", "")
    token = ""
    if len(auth_header) >= 7 and auth_header[:7].lower() == "bearer ":
        token = auth_header[7:].strip()
    return await revoke_jwt_token(token, current_user)
