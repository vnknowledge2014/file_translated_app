"""Shared security primitives: SSRF-safe URL validation and rate limiting.

Both controls exist because the platform accepts attacker-influenced input on
unauthenticated or low-privilege paths:

    webhook_url  → POSTed to by the worker (SSRF)
    /auth/wallet → unauthenticated, allocates server memory per call (DoS)

Rate limits count in process memory unless REDIS_URL is set, in which case they
are shared across replicas.
"""

from __future__ import annotations

import ipaddress
import logging
import socket
import threading
import time
from urllib.parse import urlparse

from app.config import settings

logger = logging.getLogger(__name__)

# ── Shared counter backend ───────────────────────────────────────────────────

_redis_client = None
_redis_checked = False


def _get_redis():
    """Return a Redis client when REDIS_URL is configured, else None.

    Resolved once and cached. Absent Redis is a supported configuration — the
    limiter simply counts per process, which is correct for a single container.
    """
    global _redis_client, _redis_checked
    if _redis_checked:
        return _redis_client
    _redis_checked = True

    url = getattr(settings, "REDIS_URL", "")
    if not url:
        return None
    try:
        import redis  # noqa: PLC0415

        _redis_client = redis.Redis.from_url(url, decode_responses=True)
        _redis_client.ping()
        logger.info("Rate limiting is shared across replicas via Redis")
    except Exception as exc:
        logger.warning(
            f"REDIS_URL is set but unusable ({exc}); rate limits will be "
            "per-process. With more than one replica this multiplies every "
            "limit by the replica count."
        )
        _redis_client = None
    return _redis_client


# ── SSRF guard ───────────────────────────────────────────────────────────────

_ALLOWED_SCHEMES = {"http", "https"}

# Hostnames that resolve to infrastructure rather than a customer endpoint.
_BLOCKED_HOSTNAMES = {
    "localhost",
    "metadata.google.internal",
    "metadata",
    "instance-data",
}

_CGNAT = ipaddress.ip_network("100.64.0.0/10")


class UnsafeURLError(ValueError):
    """Raised when a user-supplied URL points somewhere it must not."""


def _is_forbidden_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True for any address that is not a public internet destination.

    Covers loopback, RFC1918, link-local (including 169.254.169.254 cloud
    metadata), CGNAT, multicast, reserved and unspecified ranges, plus the
    IPv4-mapped form of all of the above.
    """
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped

    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return True

    # 100.64.0.0/10 — carrier-grade NAT, not covered by is_private
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT:
        return True

    return False


def resolve_webhook_target(url: str | None) -> tuple[str | None, str | None]:
    """Validate a callback URL and return it with the address to dial.

    Returns (url, pinned_ip). `pinned_ip` is the address that passed validation;
    dialling it directly is what closes the DNS-rebinding window, since the name
    is otherwise resolved twice — once here and once by httpx — and an attacker
    controlling the zone can answer differently the second time.

    Raises:
        UnsafeURLError: The URL is malformed or resolves somewhere non-public.
    """
    checked = validate_webhook_url(url)
    if checked is None:
        return None, None

    parsed = urlparse(checked)
    host = parsed.hostname or ""
    try:
        ipaddress.ip_address(host)
        return checked, host  # already a literal; nothing to pin
    except ValueError:
        pass

    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    for info in infos:
        addr = info[4][0]
        try:
            if not _is_forbidden_ip(ipaddress.ip_address(addr)):
                return checked, addr
        except ValueError:
            continue
    raise UnsafeURLError(f"webhook_url host '{host}' has no usable public address")


def validate_webhook_url(url: str | None) -> str | None:
    """Validate a user-supplied callback URL, or raise UnsafeURLError.

    Resolves the hostname and rejects the request if *any* returned address is
    non-public. Checking every address matters: a hostname can resolve to both
    a public and a private address, and httpx may connect to either.

    This validates; it does not pin. Callers about to make the request should
    use resolve_webhook_target(), which also returns the address to dial and so
    closes the rebinding window between validation and connection.

    Returns:
        The URL unchanged when safe, or None when no URL was supplied.
    """
    if not url or not url.strip():
        return None

    url = url.strip()
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()

    if scheme not in _ALLOWED_SCHEMES:
        shown = parsed.scheme or "none"
        raise UnsafeURLError(
            f"webhook_url scheme must be http or https, got '{shown}'"
        )

    host = parsed.hostname
    if not host:
        raise UnsafeURLError("webhook_url has no host")

    if host.lower() in _BLOCKED_HOSTNAMES:
        raise UnsafeURLError(f"webhook_url host '{host}' is not permitted")

    # A literal IP skips DNS entirely.
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None

    if literal is not None:
        if _is_forbidden_ip(literal):
            raise UnsafeURLError(f"webhook_url points at a non-public address ({host})")
        return url

    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise UnsafeURLError(f"webhook_url host '{host}' does not resolve") from exc

    if not infos:
        raise UnsafeURLError(f"webhook_url host '{host}' does not resolve")

    for info in infos:
        addr = info[4][0]
        try:
            resolved = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if _is_forbidden_ip(resolved):
            raise UnsafeURLError(
                f"webhook_url host '{host}' resolves to a non-public address ({addr})"
            )

    return url


# ── Rate limiting ────────────────────────────────────────────────────────────


class RateLimiter:
    """Fixed-window rate limiter with a bounded key table.

    Counts in process memory by default, which is correct for a single app
    container. Set REDIS_URL and the counters move to Redis, so every replica
    shares one window — see `_redis_check`. Without that, N replicas silently
    multiply every limit by N.

    The bound on the key table is the point of the in-memory path: an unbounded
    dict keyed by client IP is itself a memory-exhaustion vector, which is the
    very thing the limiter is meant to prevent.
    """

    def __init__(
        self,
        max_events: int,
        window_seconds: float,
        max_keys: int = 10_000,
        namespace: str = "rl",
    ):
        self.max_events = max_events
        self.window = window_seconds
        self.max_keys = max_keys
        self.namespace = namespace
        self._hits: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _redis_check(self, key: str) -> tuple[bool, float] | None:
        """Count this event in Redis, or return None if Redis is unavailable.

        INCR plus EXPIRE is atomic enough for a fixed window and needs no Lua:
        the first hit in a window sets the TTL, and the key disappears on its
        own. Returning None on any failure means a Redis outage degrades to
        per-process limiting rather than to no limiting at all.
        """
        client = _get_redis()
        if client is None:
            return None
        redis_key = f"{self.namespace}:{key}"
        try:
            count = client.incr(redis_key)
            if count == 1:
                client.expire(redis_key, int(self.window) + 1)
            if count > self.max_events:
                ttl = client.ttl(redis_key)
                return False, float(ttl if ttl and ttl > 0 else self.window)
            return True, 0.0
        except Exception as exc:  # pragma: no cover - depends on a live Redis
            logger.warning(f"Rate limiter falling back to in-process counters: {exc}")
            return None

    def _prune(self, now: float) -> None:
        """Drop keys whose window has fully elapsed. Caller holds the lock."""
        stale = [
            k for k, ts in self._hits.items() if not ts or now - ts[-1] > self.window
        ]
        for k in stale:
            del self._hits[k]

    def check(self, key: str) -> tuple[bool, float]:
        """Record an event for `key`.

        Returns:
            (allowed, retry_after_seconds). retry_after is 0.0 when allowed.
        """
        shared = self._redis_check(key)
        if shared is not None:
            return shared

        now = time.time()
        with self._lock:
            if len(self._hits) >= self.max_keys:
                self._prune(now)
                if len(self._hits) >= self.max_keys:
                    # Still saturated — shed load rather than grow unbounded.
                    return False, self.window

            timestamps = self._hits.setdefault(key, [])
            cutoff = now - self.window
            timestamps[:] = [t for t in timestamps if t > cutoff]

            if len(timestamps) >= self.max_events:
                return False, max(0.0, self.window - (now - timestamps[0]))

            timestamps.append(now)
            return True, 0.0

    def reset(self, key: str) -> None:
        """Clear a key — call after a successful authentication."""
        client = _get_redis()
        if client is not None:
            try:
                client.delete(f"{self.namespace}:{key}")
            except Exception:  # pragma: no cover - depends on a live Redis
                pass
        with self._lock:
            self._hits.pop(key, None)


def client_ip(request) -> str:
    """Best-effort client identity for rate limiting.

    Trusts X-Forwarded-For only when TRUST_PROXY_HEADERS is enabled, because a
    spoofable header would let an attacker mint a fresh bucket per request and
    bypass the limiter entirely.
    """
    if getattr(settings, "TRUST_PROXY_HEADERS", False):
        fwd = request.headers.get("x-forwarded-for")
        if fwd:
            return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


# Shared limiters. Auth is the brute-force surface; challenge is the memory one.
auth_limiter = RateLimiter(max_events=10, window_seconds=900, namespace="rl:auth")
challenge_limiter = RateLimiter(
    max_events=20, window_seconds=300, namespace="rl:challenge"
)
upload_limiter = RateLimiter(max_events=60, window_seconds=3600, namespace="rl:upload")
