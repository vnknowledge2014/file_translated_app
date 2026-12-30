"""Authentication module — JWT + API Key dual auth with RBAC.

Supports two authentication methods:
1. JWT Bearer token (for Web UI users via Phantom wallet)
2. API Key via X-API-Key header or ?api_key= query param (for API integrations)

Role hierarchy:
    user < admin < superadmin

The superadmin is identified by wallet address configured in SUPERADMIN_WALLET env var.

Usage:
    # Standard auth (accepts both JWT and API Key)
    @router.get("/resource")
    async def get_resource(user = Depends(get_current_user)):
        ...

    # Scope-restricted auth
    @router.post("/upload")
    async def upload(user = Depends(require_scope("translate"))):
        ...

    # Role-restricted auth (admin endpoints)
    @router.get("/admin/stats")
    async def stats(user = Depends(require_role("superadmin"))):
        ...
"""

import hashlib
import logging
import math
import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import jwt
from fastapi import Depends, HTTPException, Header, Query, status
from fastapi.security import OAuth2PasswordBearer

from app.config import settings

logger = logging.getLogger(__name__)

SECRET_KEY = settings.SECRET_KEY
_INITIAL_SECRET_KEY = SECRET_KEY
ALGORITHM = "EdDSA"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24 * 7  # 7 days

oauth2_scheme = OAuth2PasswordBearer(
    tokenUrl="/graphql", auto_error=False
)

# ── Scope hierarchy ──
SCOPE_HIERARCHY = {"read": 0, "translate": 1, "admin": 2}

# ── Role hierarchy ──
ROLE_HIERARCHY = {"user": 0, "admin": 1, "superadmin": 2}

# Superadmin wallet address (highest platform privileges)
SUPERADMIN_WALLET = settings.SUPERADMIN_WALLET


def _effective_secret_key() -> str:
    """Return active SECRET_KEY, respecting test monkeypatches on app.auth.SECRET_KEY or settings."""
    if SECRET_KEY != _INITIAL_SECRET_KEY:
        return SECRET_KEY
    return settings.SECRET_KEY


def _get_ed25519_keypair() -> tuple[Any, Any]:
    """Load or derive the Ed25519 SigningKey/VerifyKey dynamically from settings."""
    from app.agent.gap_crypto import load_ed25519_signing_key

    priv_raw = (getattr(settings, "AUTH_ED25519_PRIVATE_KEY", "") or "").strip()
    fallback_secret = _effective_secret_key()
    signing_key = load_ed25519_signing_key(
        priv_raw or None,
        fallback_secret=fallback_secret,
    )
    return signing_key, signing_key.verify_key


def get_jwks_document() -> dict[str, Any]:
    """Return the active public Ed25519 JWKS document for EdDSA JWT verification."""
    from app.agent.gap_crypto import build_jwks_document

    _, verify_key = _get_ed25519_keypair()
    kid = (
        getattr(settings, "AUTH_JWT_KEY_ID", "infitrans-jwt-ed25519-v1")
        or "infitrans-jwt-ed25519-v1"
    )
    return build_jwks_document(verify_key, kid=kid)


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None):
    to_encode = data.copy()
    now = datetime.now(timezone.utc)
    if expires_delta:
        expire = now + expires_delta
    else:
        expire = now + timedelta(minutes=15)
    # `iat` lets _resolve_jwt reject a legacy (username-subject) token issued
    # before the account was renamed.
    if "exp" not in to_encode:
        to_encode["exp"] = int(expire.timestamp())
    elif isinstance(to_encode["exp"], datetime):
        to_encode["exp"] = int(to_encode["exp"].timestamp())
    if "iat" not in to_encode:
        to_encode["iat"] = int(now.timestamp())
    elif isinstance(to_encode["iat"], datetime):
        to_encode["iat"] = int(to_encode["iat"].timestamp())
    if "jti" not in to_encode:
        to_encode["jti"] = str(uuid.uuid4())

    if ALGORITHM == "HS256":
        return jwt.encode(to_encode, _effective_secret_key(), algorithm="HS256")
    if ALGORITHM != "EdDSA":
        raise jwt.InvalidAlgorithmError(f"Unsupported signing algorithm: {ALGORITHM!r}")

    if "iss" not in to_encode:
        to_encode["iss"] = getattr(settings, "AUTH_JWT_ISSUER", "did:web:infitrans.local")
    if "aud" not in to_encode:
        to_encode["aud"] = getattr(settings, "AUTH_JWT_AUDIENCE", "infitrans-api")

    from app.agent.gap_crypto import sign_eddsa_jwt

    signing_key, _ = _get_ed25519_keypair()
    kid = (
        getattr(settings, "AUTH_JWT_KEY_ID", "infitrans-jwt-ed25519-v1")
        or "infitrans-jwt-ed25519-v1"
    )
    return sign_eddsa_jwt(to_encode, signing_key, kid=kid)


def decode_access_token(token: str, *, verify_exp: bool = True) -> dict[str, Any]:
    """Decode and verify a JWT access token enforcing EdDSA and alg-confusion rules.

    - Reads the unverified JWT header `alg`.
    - Accepts `"EdDSA"` verified against the active Ed25519 public key + iss/aud.
    - Accepts `"HS256"` ONLY when `settings.AUTH_ACCEPT_LEGACY_HS256` is True.
    - Rejects `"none"`, `"RS256"`, or any other `alg` with `jwt.InvalidAlgorithmError`.
    """
    if not isinstance(token, str) or not token.strip():
        raise jwt.DecodeError("Empty token")

    header = jwt.get_unverified_header(token)
    alg = header.get("alg")

    if alg == "EdDSA":
        from app.agent.gap_crypto import (
            GapJwtError,
            GapJwtExpiredError,
            GapJwtSignatureError,
            verify_eddsa_jwt,
        )

        _, verify_key = _get_ed25519_keypair()
        expected_iss = getattr(settings, "AUTH_JWT_ISSUER", "did:web:infitrans.local")
        expected_aud = getattr(settings, "AUTH_JWT_AUDIENCE", "infitrans-api")
        try:
            return verify_eddsa_jwt(
                token,
                verify_key,
                leeway_secs=0,
                expected_iss=expected_iss,
                expected_aud=expected_aud,
                verify_exp=verify_exp,
            )
        except GapJwtExpiredError as exc:
            raise jwt.ExpiredSignatureError(str(exc)) from exc
        except GapJwtSignatureError as exc:
            raise jwt.InvalidSignatureError(str(exc)) from exc
        except GapJwtError as exc:
            msg = str(exc)
            if "alg" in msg.lower():
                raise jwt.InvalidAlgorithmError(msg) from exc
            if "malformed" in msg.lower() or "base64" in msg.lower() or "json" in msg.lower():
                raise jwt.DecodeError(msg) from exc
            raise jwt.InvalidTokenError(msg) from exc

    if alg == "HS256":
        if not getattr(settings, "AUTH_ACCEPT_LEGACY_HS256", False):
            raise jwt.InvalidAlgorithmError(
                "Legacy HS256 JWTs are disabled (AUTH_ACCEPT_LEGACY_HS256=false)"
            )
        return jwt.decode(
            token,
            _effective_secret_key(),
            algorithms=["HS256"],
            options={"verify_exp": verify_exp, "verify_aud": False},
        )

    raise jwt.InvalidAlgorithmError(f"Unsupported or disallowed JWT alg: {alg!r}")


def hash_api_key(raw_key: str) -> str:
    """Hash an API key using SHA-256."""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def generate_api_key(scope: str = "translate") -> tuple[str, str, str]:
    """Generate a new API key.

    Returns:
        Tuple of (raw_key, key_hash, key_prefix).
    """
    random_part = os.urandom(16).hex()  # 32 hex chars
    raw_key = f"itk_{scope}_{random_part}"
    key_hash = hash_api_key(raw_key)
    key_prefix = raw_key[:20]  # "itk_translate_a1b2c3"
    return raw_key, key_hash, key_prefix


def _apply_role_promotion(user: dict) -> dict:
    """Auto-promote user to superadmin if their wallet matches SUPERADMIN_WALLET."""
    if SUPERADMIN_WALLET and user.get("wallet_address") == SUPERADMIN_WALLET:
        user["role"] = "superadmin"
    return user


async def _resolve_jwt(token: str) -> dict:
    """Resolve user from JWT token."""
    from app.database import db

    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = decode_access_token(token)
        subject: str = payload.get("sub")
        if subject is None:
            raise credentials_exception
        jti = payload.get("jti")
        if not isinstance(jti, str) or not jti.strip():
            raise credentials_exception
        raw_iat = payload.get("iat")
        if isinstance(raw_iat, bool) or not isinstance(raw_iat, (int, float)):
            raise credentials_exception
        if not math.isfinite(float(raw_iat)):
            raise credentials_exception
    except jwt.PyJWTError:
        raise credentials_exception

    # Check server-side token revocation by jti (W-C3)
    jti = payload.get("jti")
    if jti:
        rev_res = await db.query(
            "SELECT id FROM revoked_token WHERE jti = $jti LIMIT 1",
            {"jti": jti},
        )
        rev_records = rev_res if isinstance(rev_res, list) else ([rev_res] if rev_res else [])
        if rev_records:
            first_rev = rev_records[0]
            if isinstance(first_rev, dict):
                rec_id = str(first_rev.get("id", ""))
                if rec_id.startswith("revoked_token") or first_rev.get("jti") == jti:
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail="Token has been revoked",
                        headers={"WWW-Authenticate": "Bearer"},
                    )

    # Resolve by immutable record id when the token carries one.
    #
    # `sub` used to hold the username, which PUT /api/auth/me lets a user
    # change. A token issued before a rename then resolved to whoever claimed
    # that username afterwards — the bearer would be authenticated as a
    # different account. Tokens now carry `uid`; the username path remains only
    # so credentials issued before this change keep working until they expire.
    uid = payload.get("uid")
    if uid:
        result = await db.query(
            "SELECT * FROM user WHERE id = type::record($uid) LIMIT 1", {"uid": uid}
        )
    else:
        # Legacy token: its subject is the username, which users can change.
        # Accepting it unconditionally means a token issued before a rename
        # authenticates as whoever claimed the freed name afterwards. Reject it
        # if the account has been renamed since the token was issued.
        logger.info(
            "Legacy JWT resolved by username; it will stop working once the "
            "token expires and is reissued with a uid claim."
        )
        result = await db.query(
            "SELECT * FROM user WHERE username = $username LIMIT 1",
            {"username": subject},
        )
        records = result if isinstance(result, list) else [result] if result else []
        if records:
            renamed_at = records[0].get("username_changed_at")
            issued_at = payload.get("iat")
            if renamed_at and issued_at:
                try:
                    renamed_str = str(renamed_at).replace("Z", "+00:00")
                    renamed = datetime.fromisoformat(renamed_str)
                    if renamed.tzinfo is None:
                        renamed = renamed.replace(tzinfo=timezone.utc)
                    if renamed.timestamp() > float(issued_at):
                        logger.warning(
                            "Rejecting legacy JWT for '%s': the account was "
                            "renamed after this token was issued.",
                            subject,
                        )
                        raise credentials_exception
                except (ValueError, TypeError):
                    pass  # unparseable stamp — fall through to normal handling
    # SDK v2 returns records directly
    records = result
    if not isinstance(records, list):
        records = [records] if records else []

    if not records:
        raise credentials_exception

    user = records[0]

    # Verify user account is not disabled (W-C3)
    if not user.get("is_active", True):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Account is disabled",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Check bulk revocation timestamp on user (e.g. from admin disable) (W-C3)
    revoked_before = user.get("tokens_revoked_before")
    token_iat = payload.get("iat")
    if revoked_before and token_iat:
        try:
            rb_str = str(revoked_before).replace("Z", "+00:00")
            rb_dt = datetime.fromisoformat(rb_str)
            if rb_dt.tzinfo is None:
                rb_dt = rb_dt.replace(tzinfo=timezone.utc)
            if float(token_iat) < rb_dt.timestamp():
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Token has been revoked",
                    headers={"WWW-Authenticate": "Bearer"},
                )
        except (ValueError, TypeError):
            pass

    # JWT users get full admin scope
    user["_api_key_scope"] = "admin"
    user["_auth_method"] = "jwt"
    # Auto-promote superadmin by wallet address
    _apply_role_promotion(user)
    return user


async def authenticate_token(token: str) -> dict:
    """Manually authenticate a raw JWT token (used for SSE)."""
    return await _resolve_jwt(token)


async def _resolve_api_key(raw_key: str) -> dict:
    """Resolve user from API key."""
    from app.database import db

    key_h = hash_api_key(raw_key)

    result = await db.query(
        "SELECT * FROM api_key WHERE key_hash = $hash AND is_active = true LIMIT 1",
        {"hash": key_h},
    )
    records = result
    if not isinstance(records, list):
        records = [records] if records else []

    if not records:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or revoked API key",
        )

    api_key_record = records[0]

    # Atomic quota check and increment (W-C2) to eliminate TOCTOU race conditions
    key_id = api_key_record.get("id")
    limit = api_key_record.get("requests_limit")

    if limit is not None:
        update_res = await db.query(
            "UPDATE type::record($kid) SET requests_count += 1, last_used = time::now() "
            "WHERE requests_limit = NONE OR requests_count < requests_limit RETURN AFTER",
            {"kid": key_id},
        )
        upd_records = (
            update_res
            if isinstance(update_res, list)
            else ([update_res] if update_res else [])
        )
        updated = False
        if upd_records:
            first_upd = upd_records[0]
            if (isinstance(first_upd, dict) and first_upd) or (
                isinstance(first_upd, list) and len(first_upd) > 0
            ):
                updated = True
        if not updated:
            raise HTTPException(
                status_code=429,
                detail="API key request quota exceeded",
            )
    else:
        try:
            await db.query(
                "UPDATE type::record($kid) SET requests_count += 1, last_used = time::now()",
                {"kid": key_id},
            )
        except Exception:
            pass

    # Fetch the owner user
    owner_id = api_key_record.get("owner_id")
    user_result = await db.query(
        "SELECT * FROM type::record($uid) LIMIT 1", {"uid": owner_id}
    )
    user_records = user_result
    if not isinstance(user_records, list):
        user_records = [user_records] if user_records else []

    if not user_records:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="API key owner not found",
        )

    user = user_records[0]
    if not user.get("is_active", True):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Account is disabled",
        )
    user["_api_key_scope"] = api_key_record.get("scope", "read")
    user["_api_key_id"] = key_id
    user["_auth_method"] = "api_key"
    # Auto-promote superadmin by wallet address
    _apply_role_promotion(user)
    return user


async def get_current_user(
    authorization: Optional[str] = Header(None),
    x_api_key: Optional[str] = Header(None, alias="X-API-Key"),
    api_key_param: Optional[str] = Query(None, alias="api_key"),
    token: Optional[str] = Depends(oauth2_scheme),
) -> dict:
    """Resolve user from JWT Bearer token or API Key.

    Priority:
    1. Authorization: Bearer <JWT>
    2. X-API-Key: itk_xxx header
    3. ?api_key=itk_xxx query param
    4. OAuth2 scheme (Bearer from Authorization header)
    """
    # 1. Check X-API-Key header first
    key = x_api_key or api_key_param
    if key and key.startswith("itk_"):
        return await _resolve_api_key(key)

    # 2. JWT from Authorization header or OAuth2 scheme
    jwt_token = None
    if authorization and authorization.startswith("Bearer "):
        jwt_token = authorization[7:]
    elif token:
        jwt_token = token

    if jwt_token:
        return await _resolve_jwt(jwt_token)

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Authentication required. Connect your Phantom wallet or provide an API key.",
        headers={"WWW-Authenticate": "Bearer"},
    )


def require_scope(required: str):
    """FastAPI dependency that checks API key scope.

    Usage:
        @router.post("/upload")
        async def upload(user = Depends(require_scope("translate"))):
            ...
    """

    async def checker(user: dict = Depends(get_current_user)):
        scope = user.get("_api_key_scope", "admin")
        if SCOPE_HIERARCHY.get(scope, 0) < SCOPE_HIERARCHY.get(required, 0):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Insufficient scope. Required: '{required}', got: '{scope}'",
            )
        return user

    return checker


def ensure_jwt_auth(
    user: dict,
    detail: str = "API keys cannot perform this operation. Use JWT login.",
) -> None:
    """Reject non-JWT callers on JWT-only account/billing routes (`NF-02`)."""
    if user.get("_auth_method") != "jwt":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=detail,
        )


def require_role(required: str):
    """FastAPI dependency that checks user role.

    Role hierarchy: user < admin < superadmin

    Usage:
        @router.get("/admin/stats")
        async def stats(user = Depends(require_role("superadmin"))):
            ...
    """

    async def checker(user: dict = Depends(get_current_user)):
        user_role = user.get("role", "user")
        if ROLE_HIERARCHY.get(user_role, 0) < ROLE_HIERARCHY.get(required, 0):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Insufficient role. Required: '{required}', got: '{user_role}'",
            )
        scope = user.get("_api_key_scope", "admin")
        if (
            required in ("admin", "superadmin")
            and SCOPE_HIERARCHY.get(scope, 0) < SCOPE_HIERARCHY["admin"]
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Insufficient API key scope for role '{required}'. Required scope: 'admin', got: '{scope}'",
            )
        return user

    return checker
