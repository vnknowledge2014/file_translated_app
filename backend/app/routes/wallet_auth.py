"""Wallet Authentication — Phantom/Solana wallet login.

Flow:
    1. POST /api/auth/wallet/challenge   → Get nonce to sign
    2. POST /api/auth/wallet/verify      → Verify signature → JWT
    3. POST /api/auth/wallet/link        → Link wallet to existing account (requires JWT)
"""

import logging
import os
import time
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from app.auth import (
    ACCESS_TOKEN_EXPIRE_MINUTES,
    create_access_token,
    ensure_jwt_auth,
    get_current_user,
)
from app.config import settings
import app.database as _db_mod
from app.security import auth_limiter, challenge_limiter, client_ip

_ORIG_DB = getattr(_db_mod, "_ORIGINAL_DB", _db_mod.db)
db = _ORIG_DB


def _get_db():
    if db is not _ORIG_DB:
        return db
    return _db_mod.db

router = APIRouter(prefix="/api/auth/wallet", tags=["wallet-auth"])
logger = logging.getLogger(__name__)

# In-memory nonce store (short-lived fallback when REDIS_URL is unset/unreachable).
# Hard-capped: /challenge is unauthenticated, so an unbounded store is a
# remote memory-exhaustion primitive — one entry per request, retained 5 min.
_NONCE_TTL_SECONDS = 300
_MAX_NONCES = 10_000

_nonces: dict[str, dict] = {}
_wallet_redis_client: Any = None
_wallet_redis_url_cached: str = ""


def _build_challenge_message(nonce: str, wallet_address: str) -> str:
    return (
        f"Sign this message to login to InfiTrans.\n\n"
        f"Nonce: {nonce}\nWallet: {wallet_address}"
    )


def _get_wallet_redis() -> Any:
    """Return a Redis client when settings.REDIS_URL is configured, else None."""
    global _wallet_redis_client, _wallet_redis_url_cached
    url = (getattr(settings, "REDIS_URL", "") or "").strip()
    if not url:
        _wallet_redis_client = None
        _wallet_redis_url_cached = ""
        return None
    if _wallet_redis_client is not None and _wallet_redis_url_cached == url:
        return _wallet_redis_client
    try:
        import redis  # noqa: PLC0415

        client = redis.Redis.from_url(url, decode_responses=True)
        client.ping()
        _wallet_redis_client = client
        _wallet_redis_url_cached = url
        return client
    except Exception as exc:
        logger.warning(
            f"Wallet nonce Redis unavailable ({exc}); falling back to in-memory nonces"
        )
        _wallet_redis_client = None
        _wallet_redis_url_cached = ""
        return None


def _redis_pop_str(r: Any, key: str) -> str | None:
    """Atomically read-and-delete a key from Redis (GETDEL with GET+DEL fallback)."""
    getdel = getattr(r, "getdel", None)
    if callable(getdel):
        val = getdel(key)
    else:
        val = r.get(key)
        if val is not None:
            r.delete(key)
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    return val


def _store_nonce(wallet_address: str, nonce: str, message: str) -> None:
    """Persist challenge nonce in Redis when configured, falling back to memory."""
    r = _get_wallet_redis()
    if r is not None:
        try:
            r.setex(f"wallet_nonce:{wallet_address}", _NONCE_TTL_SECONDS, nonce)
            r.setex(f"wallet_nonce_id:{nonce}", _NONCE_TTL_SECONDS, wallet_address)
            return
        except Exception as exc:
            logger.warning(
                f"Failed to write wallet nonce to Redis ({exc}); using in-memory store"
            )

    _cleanup_nonces()
    _nonces[nonce] = {
        "wallet_address": wallet_address,
        "message": message,
        "created": time.time(),
    }


def _consume_nonce(wallet_address: str, nonce: str) -> dict[str, str]:
    """Consume a single-use nonce and return {'wallet_address', 'message'} or raise 400."""
    r = _get_wallet_redis()
    if r is not None:
        try:
            stored_nonce = _redis_pop_str(r, f"wallet_nonce:{wallet_address}")
            nonce_owner = _redis_pop_str(r, f"wallet_nonce_id:{nonce}")

            if nonce_owner and nonce_owner != wallet_address:
                try:
                    r.delete(f"wallet_nonce:{nonce_owner}")
                except Exception:
                    pass
                raise HTTPException(status_code=400, detail="Wallet address mismatch")

            if stored_nonce == nonce or (stored_nonce is None and nonce_owner == wallet_address):
                return {
                    "wallet_address": wallet_address,
                    "message": _build_challenge_message(nonce, wallet_address),
                }

            # Also check in-memory fallback in case nonce was issued before Redis came up
            _cleanup_nonces()
            mem_pending = _nonces.pop(nonce, None)
            if mem_pending:
                if mem_pending["wallet_address"] != wallet_address:
                    raise HTTPException(
                        status_code=400, detail="Wallet address mismatch"
                    )
                return mem_pending

            raise HTTPException(status_code=400, detail="Invalid or expired nonce")
        except HTTPException:
            raise
        except Exception as exc:
            logger.warning(
                f"Failed to consume wallet nonce from Redis ({exc}); checking in-memory store"
            )

    _cleanup_nonces()
    pending = _nonces.pop(nonce, None)
    if not pending:
        raise HTTPException(status_code=400, detail="Invalid or expired nonce")
    if pending["wallet_address"] != wallet_address:
        raise HTTPException(status_code=400, detail="Wallet address mismatch")
    return pending


def _cleanup_nonces():
    """Remove expired nonces, then enforce the hard cap.

    Expiry alone is not a bound: at a high enough request rate an attacker
    accumulates arbitrarily many entries within a single TTL window. When the
    cap is still exceeded after expiry, evict oldest-first.
    """
    now = time.time()
    expired = [
        k for k, v in _nonces.items() if now - v.get("created", 0) > _NONCE_TTL_SECONDS
    ]
    for k in expired:
        del _nonces[k]

    if len(_nonces) > _MAX_NONCES:
        oldest = sorted(_nonces.items(), key=lambda kv: kv[1].get("created", 0))
        for k, _ in oldest[: len(_nonces) - _MAX_NONCES]:
            del _nonces[k]


def _verify_solana_signature(message: str, signature_hex: str, pubkey: str) -> bool:
    """Verify an Ed25519 signature from Phantom wallet.

    Uses nacl (PyNaCl) for Ed25519 verification.
    """
    try:
        import base58
        import nacl.signing

        # Decode public key from base58
        pubkey_bytes = base58.b58decode(pubkey)
        verify_key = nacl.signing.VerifyKey(pubkey_bytes)

        # Decode signature from hex
        sig_bytes = bytes.fromhex(signature_hex)

        # Verify
        message_bytes = message.encode("utf-8")
        verify_key.verify(message_bytes, sig_bytes)
        return True
    except Exception:
        return False


# ── Request/Response Models ──


class ChallengeRequest(BaseModel):
    wallet_address: str


class ChallengeResponse(BaseModel):
    nonce: str
    message: str


class VerifyRequest(BaseModel):
    wallet_address: str
    signature: str  # Hex-encoded Ed25519 signature
    nonce: str


class LinkWalletRequest(BaseModel):
    wallet_address: str
    signature: str
    nonce: str


class WalletUserResponse(BaseModel):
    id: str
    username: str
    wallet_address: str
    role: str
    plan: str


# ══════════════════════════════════════════════════════
#  Challenge (Step 1)
# ══════════════════════════════════════════════════════


@router.post("/challenge", response_model=ChallengeResponse)
async def wallet_challenge(data: ChallengeRequest, request: Request) -> Any:
    """Generate a nonce for the wallet to sign."""
    allowed, retry_after = challenge_limiter.check(client_ip(request))
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="Too many challenge requests. Try again shortly.",
            headers={"Retry-After": str(int(retry_after) + 1)},
        )

    nonce = os.urandom(16).hex()
    message = _build_challenge_message(nonce, data.wallet_address)
    _store_nonce(data.wallet_address, nonce, message)

    return ChallengeResponse(nonce=nonce, message=message)


# ══════════════════════════════════════════════════════
#  Verify Signature (Step 2) → JWT
# ══════════════════════════════════════════════════════


@router.post("/verify")
async def wallet_verify(data: VerifyRequest, request: Request) -> Any:
    """Verify wallet signature and issue JWT.

    If the wallet is not registered, a new user is created — subject to
    REGISTRATION_ENABLED.
    """
    ip = client_ip(request)
    allowed, retry_after = auth_limiter.check(ip)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="Too many authentication attempts. Try again later.",
            headers={"Retry-After": str(int(retry_after) + 1)},
        )

    # Validate & atomically consume nonce (Redis when configured, else memory)
    pending = _consume_nonce(data.wallet_address, data.nonce)

    # Verify signature
    if not _verify_solana_signature(
        pending["message"], data.signature, data.wallet_address
    ):
        raise HTTPException(status_code=400, detail="Invalid signature")

    # Find or create user
    result = await _get_db().query(
        "SELECT * FROM user WHERE wallet_address = $addr LIMIT 1",
        {"addr": data.wallet_address},
    )
    records = result
    if not isinstance(records, list):
        records = [records] if records else []

    if records:
        user = records[0]
    else:
        # Registration gate. Enforced for new account creation only: existing
        # registered accounts are always permitted to log in (W-H5).
        if not settings.REGISTRATION_ENABLED:
            raise HTTPException(
                status_code=403,
                detail="New user registration is currently disabled. Existing accounts may still log in.",
            )

        # Auto-create user with wallet
        short_addr = data.wallet_address[:8]
        username = f"wallet_{short_addr}"

        # Ensure unique username
        check = await _get_db().query(
            "SELECT * FROM user WHERE username = $u LIMIT 1", {"u": username}
        )
        existing = check
        if not isinstance(existing, list):
            existing = [existing] if existing else []
        if existing:
            username = f"wallet_{short_addr}_{os.urandom(2).hex()}"

        # Create user (wallet-only, no password needed)
        user_data = {
            "username": username,
            "role": "user",
            "wallet_address": data.wallet_address,
            "plan": "free",
            "pages_used_month": 0,
            "pages_limit": 100,
            "is_active": True,
        }
        created = await _get_db().create("user", user_data)
        user = created[0] if isinstance(created, list) else created

    if not user.get("is_active", True):
        raise HTTPException(status_code=400, detail="Account is disabled")

    # A successful login clears the attempt counter for this IP.
    auth_limiter.reset(ip)

    # Issue JWT
    # `uid` is the immutable record id and is what _resolve_jwt looks up.
    # `sub` stays for compatibility with anything reading the standard claim.
    access_token = create_access_token(
        data={
            "sub": user.get("username"),
            "uid": str(user.get("id")),
            "username": user.get("username"),
        },
        expires_delta=timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES),
    )

    return {
        "access_token": access_token,
        "token_type": "bearer",
        "user": {
            "id": user.get("id"),
            "username": user.get("username"),
            "wallet_address": data.wallet_address,
            "role": user.get("role", "user"),
            "plan": user.get("plan", "free"),
        },
    }


# ══════════════════════════════════════════════════════
#  Link Wallet to Existing Account
# ══════════════════════════════════════════════════════


@router.post("/link")
async def link_wallet(
    data: LinkWalletRequest,
    current_user: dict = Depends(get_current_user),
) -> Any:
    """Link a Solana wallet to an existing account."""
    ensure_jwt_auth(current_user, "API keys cannot link wallets. Use JWT login.")
    pending = _consume_nonce(data.wallet_address, data.nonce)

    if not _verify_solana_signature(
        pending["message"], data.signature, data.wallet_address
    ):
        raise HTTPException(status_code=400, detail="Invalid signature")

    # Check if wallet is already linked to another account
    result = await _get_db().query(
        "SELECT * FROM user WHERE wallet_address = $addr LIMIT 1",
        {"addr": data.wallet_address},
    )
    records = result
    if not isinstance(records, list):
        records = [records] if records else []

    if records and records[0].get("id") != current_user.get("id"):
        raise HTTPException(
            status_code=400, detail="Wallet is already linked to another account"
        )

    # Link wallet
    user_id = current_user.get("id")
    await _get_db().query(
        "UPDATE type::record($uid) SET wallet_address = $addr",
        {"uid": user_id, "addr": data.wallet_address},
    )

    return {"message": f"Wallet {data.wallet_address[:8]}... linked successfully"}
