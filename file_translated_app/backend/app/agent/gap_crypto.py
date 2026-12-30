"""Pure-Python Graph Agent Protocol (GAP v2.0.1) cryptographic & safety primitives.

Shared 1:1 between InfiTransCLI (`infitrans.engine.gap_crypto`) and the
InfiTrans Backend (`app.agent.gap_crypto`) with ZERO mandatory third-party
dependencies:

- Pure-Python BLAKE3-256 (`blake3_hash`, `blake3_hex`, `blake3_keyed_hash`,
  `blake3_keyed_u64` matching Rust GAP `Sketch` little-endian truncation)
- RFC 8785 JSON Canonicalization Scheme (`jcs_dumps`)
- Base58btc, multibase (`z...`), and strict Base64url codecs
- Triple-backend Ed25519 (`nacl.signing` -> `cryptography` -> pure-Python
  RFC 8032 fallback) with SPKI PEM, PKCS#8 PEM, OKP JWK, and strict `0600`
  key-file loading/generation
- W3C Verifiable Credentials v2.0 `GapExecutionReceipt` (`eddsa-jcs-2022`)
  builder, signer, and offline verifier compatible with `gap receipt verify`
- `AuditAnchor` v2 (`gap.audit.anchor.v2:`) & BLAKE3 `MerkleInclusionProof`
- `ApprovalProof` (`gap-approval-v1`) signing & verification
- RFC 10073 BLAKE3 Short Authentication String (`compute_lan_sas_code`) and
  `gap-pair://v1/...` TOFU pairing helpers (`FED-024`)
- BLAKE3 `SnapshotCache` key & envelope integrity helpers (`OPS-054`)
- `GapRedactor` (`ADR-034` pattern + exact secret redaction, 300-char clamp)
  and `<gap:untrusted>` spotlight envelope escaping (`SEC-083`)
"""

from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import stat
import struct
import threading
import time
import urllib.parse
import uuid
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

VC_V2_CONTEXT = "https://www.w3.org/ns/credentials/v2"
GAP_RECEIPT_CONTEXT = "https://gap.protocol/ns/receipt/v1"
PROV_O_CONTEXT = "http://www.w3.org/ns/prov#"
VC_TYPE = "VerifiableCredential"
GAP_RECEIPT_TYPE = "GapExecutionReceipt"
DATA_INTEGRITY_TYPE = "DataIntegrityProof"
EDDSA_JCS_2022_CRYPTOSUITE = "eddsa-jcs-2022"
MLDSA65_JCS_2026_CRYPTOSUITE = "mldsa65-jcs-2026"
MLDSA87_JCS_2026_CRYPTOSUITE = "mldsa87-jcs-2026"
HYBRID_ED25519_MLDSA65_JCS_2026_CRYPTOSUITE = "ed25519-mldsa65-jcs-2026"
MLDSA65_SIG_LEN = 3309
MLDSA87_SIG_LEN = 4627
HYBRID_ED25519_MLDSA65_SIG_LEN = 64 + MLDSA65_SIG_LEN
_PQC_SIG_LENS: dict[str, int] = {
    MLDSA65_JCS_2026_CRYPTOSUITE: MLDSA65_SIG_LEN,
    MLDSA87_JCS_2026_CRYPTOSUITE: MLDSA87_SIG_LEN,
    HYBRID_ED25519_MLDSA65_JCS_2026_CRYPTOSUITE: HYBRID_ED25519_MLDSA65_SIG_LEN,
}
_SUPPORTED_PROOF_SUITES: frozenset[str] = frozenset(
    (EDDSA_JCS_2022_CRYPTOSUITE, *_PQC_SIG_LENS.keys())
)
MAX_MLDSA65_PROOF_VALUE_CHARS = 8192
ASSERTION_METHOD_PURPOSE = "assertionMethod"

ANCHOR_V2_DOMAIN_SEPARATOR = b"gap.audit.anchor.v2:"
ANCHOR_V2_FORMAT = "gap.audit.anchor.v2"
APPROVAL_PROOF_DOMAIN = b"gap-approval-v1"

REDACTED_TOKEN = "***"
MAX_ERROR_MESSAGE_CHARS = 300
_FORBIDDEN_ORACLE_KEY = "determining_policies"

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_U64_STR_RE = re.compile(r"^(0|[1-9][0-9]*)$")
_U64_MAX = (1 << 64) - 1
_RFC3339_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:\d{2})$"
)

# ---------------------------------------------------------------------------
# BLAKE3-256 (Pure-Python Reference Implementation + Keyed Mode)
# ---------------------------------------------------------------------------

_BLAKE3_IV: tuple[int, ...] = (
    0x6A09E667,
    0xBB67AE85,
    0x3C6EF372,
    0xA54FF53A,
    0x510E527F,
    0x9B05688C,
    0x1F83D9AB,
    0x5BE0CD19,
)

_BLAKE3_MSG_PERM: tuple[int, ...] = (
    2, 6, 3, 10, 7, 0, 4, 13, 1, 11, 12, 5, 9, 14, 15, 8,
)

_CHUNK_START = 1 << 0
_CHUNK_END = 1 << 1
_PARENT = 1 << 2
_ROOT = 1 << 3
_KEYED_HASH = 1 << 4

_BLOCK_LEN = 64
_CHUNK_LEN = 1024
_MASK32 = 0xFFFFFFFF


def _rotr32(x: int, n: int) -> int:
    return ((x >> n) | (x << (32 - n))) & _MASK32


def _g(
    state: list[int],
    a: int,
    b: int,
    c: int,
    d: int,
    mx: int,
    my: int,
) -> None:
    state[a] = (state[a] + state[b] + mx) & _MASK32
    state[d] = _rotr32(state[d] ^ state[a], 16)
    state[c] = (state[c] + state[d]) & _MASK32
    state[b] = _rotr32(state[b] ^ state[c], 12)
    state[a] = (state[a] + state[b] + my) & _MASK32
    state[d] = _rotr32(state[d] ^ state[a], 8)
    state[c] = (state[c] + state[d]) & _MASK32
    state[b] = _rotr32(state[b] ^ state[c], 7)


def _round_fn(state: list[int], m: list[int]) -> None:
    _g(state, 0, 4, 8, 12, m[0], m[1])
    _g(state, 1, 5, 9, 13, m[2], m[3])
    _g(state, 2, 6, 10, 14, m[4], m[5])
    _g(state, 3, 7, 11, 15, m[6], m[7])
    _g(state, 0, 5, 10, 15, m[8], m[9])
    _g(state, 1, 6, 11, 12, m[10], m[11])
    _g(state, 2, 7, 8, 13, m[12], m[13])
    _g(state, 3, 4, 9, 14, m[14], m[15])


def _compress(
    chaining_value: list[int],
    block_words: list[int],
    counter: int,
    block_len: int,
    flags: int,
) -> list[int]:
    state = [
        chaining_value[0],
        chaining_value[1],
        chaining_value[2],
        chaining_value[3],
        chaining_value[4],
        chaining_value[5],
        chaining_value[6],
        chaining_value[7],
        _BLAKE3_IV[0],
        _BLAKE3_IV[1],
        _BLAKE3_IV[2],
        _BLAKE3_IV[3],
        counter & _MASK32,
        (counter >> 32) & _MASK32,
        block_len,
        flags,
    ]
    m = list(block_words)
    for rnd in range(7):
        _round_fn(state, m)
        if rnd < 6:
            m = [m[i] for i in _BLAKE3_MSG_PERM]
    for i in range(8):
        state[i] ^= state[i + 8]
        state[i + 8] ^= chaining_value[i]
    return state


def _words_from_bytes(block: bytes) -> list[int]:
    padded = block.ljust(_BLOCK_LEN, b"\x00")
    return list(struct.unpack("<16I", padded))


class _Blake3Output:
    __slots__ = ("input_cv", "block_words", "counter", "block_len", "flags")

    def __init__(
        self,
        input_cv: list[int],
        block_words: list[int],
        counter: int,
        block_len: int,
        flags: int,
    ) -> None:
        self.input_cv = input_cv
        self.block_words = block_words
        self.counter = counter
        self.block_len = block_len
        self.flags = flags

    def chaining_value(self) -> list[int]:
        return _compress(
            self.input_cv,
            self.block_words,
            self.counter,
            self.block_len,
            self.flags,
        )[:8]

    def root_bytes_32(self) -> bytes:
        words = _compress(
            self.input_cv,
            self.block_words,
            0,
            self.block_len,
            self.flags | _ROOT,
        )
        return struct.pack("<8I", *words[:8])


def _chunk_output(
    chunk: bytes,
    chunk_counter: int,
    key_words: tuple[int, ...],
    base_flags: int,
) -> _Blake3Output:
    cv = list(key_words)
    if not chunk:
        return _Blake3Output(
            cv,
            [0] * 16,
            chunk_counter,
            0,
            base_flags | _CHUNK_START | _CHUNK_END,
        )
    num_blocks = (len(chunk) + _BLOCK_LEN - 1) // _BLOCK_LEN
    for idx in range(num_blocks):
        start = idx * _BLOCK_LEN
        block = chunk[start : start + _BLOCK_LEN]
        flags = base_flags
        if idx == 0:
            flags |= _CHUNK_START
        if idx == num_blocks - 1:
            flags |= _CHUNK_END
            return _Blake3Output(
                cv, _words_from_bytes(block), chunk_counter, len(block), flags
            )
        cv = _compress(
            cv, _words_from_bytes(block), chunk_counter, len(block), flags
        )[:8]
    raise AssertionError("unreachable")


def _parent_output(
    left_cv: list[int],
    right_cv: list[int],
    key_words: tuple[int, ...],
    base_flags: int,
) -> _Blake3Output:
    return _Blake3Output(
        list(key_words),
        left_cv + right_cv,
        0,
        _BLOCK_LEN,
        base_flags | _PARENT,
    )


def _blake3_with_key_words(
    data: bytes,
    key_words: tuple[int, ...],
    base_flags: int,
) -> bytes:
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError("blake3 expects bytes-like input")
    buf = bytes(data)
    if len(buf) <= _CHUNK_LEN:
        return _chunk_output(buf, 0, key_words, base_flags).root_bytes_32()

    cv_stack: list[list[int]] = []
    total_chunks = (len(buf) + _CHUNK_LEN - 1) // _CHUNK_LEN
    for chunk_idx in range(total_chunks):
        chunk = buf[chunk_idx * _CHUNK_LEN : (chunk_idx + 1) * _CHUNK_LEN]
        out = _chunk_output(chunk, chunk_idx, key_words, base_flags)
        if chunk_idx == total_chunks - 1:
            final_out = out
            while cv_stack:
                left_cv = cv_stack.pop()
                final_out = _parent_output(
                    left_cv, final_out.chaining_value(), key_words, base_flags
                )
            return final_out.root_bytes_32()

        new_cv = out.chaining_value()
        total_completed = chunk_idx + 1
        while (total_completed & 1) == 0:
            left_cv = cv_stack.pop()
            new_cv = _parent_output(
                left_cv, new_cv, key_words, base_flags
            ).chaining_value()
            total_completed >>= 1
        cv_stack.append(new_cv)

    raise AssertionError("unreachable")


def blake3_hash(data: bytes) -> bytes:
    """Computes the 32-byte (256-bit) BLAKE3 hash of `data`."""
    return _blake3_with_key_words(data, _BLAKE3_IV, 0)


def blake3_hex(data: bytes) -> str:
    """Computes the 64-character lowercase hexadecimal BLAKE3 digest of `data`."""
    return blake3_hash(data).hex()


def blake3_keyed_hash(key: bytes, data: bytes) -> bytes:
    """Computes the 32-byte BLAKE3 keyed hash using a 32-byte key."""
    if not isinstance(key, (bytes, bytearray, memoryview)):
        raise TypeError("blake3_keyed_hash expects bytes-like key")
    raw_key = bytes(key)
    if len(raw_key) != 32:
        raise ValueError("blake3_keyed_hash requires a 32-byte key")
    key_words = struct.unpack("<8I", raw_key)
    return _blake3_with_key_words(data, key_words, _KEYED_HASH)


def blake3_keyed_u64(salt: bytes, value: bytes) -> int:
    """Computes `blake3(salt || value)` truncated to little-endian unsigned 64-bit int.

    Matches Rust GAP `Sketch` hashing (`u64::from_le_bytes(hash[0..8])`).
    """
    if not isinstance(salt, (bytes, bytearray, memoryview)):
        raise TypeError("blake3_keyed_u64 expects bytes-like salt")
    if not isinstance(value, (bytes, bytearray, memoryview)):
        raise TypeError("blake3_keyed_u64 expects bytes-like value")
    digest = blake3_hash(bytes(salt) + bytes(value))
    return int.from_bytes(digest[:8], "little")


# ---------------------------------------------------------------------------
# RFC 8785 JSON Canonicalization Scheme (JCS)
# ---------------------------------------------------------------------------


def _format_jcs_float(value: float) -> str:
    if not math.isfinite(value):
        raise ValueError(f"JCS forbids non-finite float: {value!r}")
    if value == 0.0:
        return "0"

    sign = "-" if value < 0 else ""
    av = abs(value)

    raw = repr(av)
    if "e" in raw or "E" in raw:
        mantissa_str, exp_str = raw.lower().split("e")
        exp = int(exp_str)
        digits = mantissa_str.replace(".", "")
        n = exp
        digits = digits.rstrip("0") or "0"
    elif "." in raw:
        int_part, frac_part = raw.split(".")
        if int_part != "0":
            n = len(int_part) - 1
            digits = (int_part + frac_part).rstrip("0")
        else:
            stripped = frac_part.lstrip("0")
            leading_zeros = len(frac_part) - len(stripped)
            n = -(leading_zeros + 1)
            digits = stripped.rstrip("0")
    else:
        n = len(raw) - 1
        digits = raw.rstrip("0") or "0"

    k = len(digits)
    if k <= n + 1 <= 21:
        return sign + digits + ("0" * (n + 1 - k))
    if 0 < n + 1 <= 21:
        return sign + digits[: n + 1] + "." + digits[n + 1 :]
    if -6 < n + 1 <= 0:
        return sign + "0." + ("0" * (-(n + 1))) + digits
    exp_sign = "+" if n >= 0 else "-"
    if k == 1:
        return f"{sign}{digits}e{exp_sign}{abs(n)}"
    return f"{sign}{digits[0]}.{digits[1:]}e{exp_sign}{abs(n)}"


def _validate_no_surrogates(s: str, *, context: str = "RFC 8785 JCS") -> None:
    for ch in s:
        code = ord(ch)
        if 0xD800 <= code <= 0xDFFF:
            raise ValueError(f"Lone UTF-16 surrogate is invalid in {context}")


def _escape_jcs_string(s: str) -> str:
    _validate_no_surrogates(s, context="RFC 8785 JCS")
    out = ['"']
    for ch in s:
        code = ord(ch)
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif code == 0x08:
            out.append("\\b")
        elif code == 0x0C:
            out.append("\\f")
        elif code == 0x0A:
            out.append("\\n")
        elif code == 0x0D:
            out.append("\\r")
        elif code == 0x09:
            out.append("\\t")
        elif code < 0x20:
            out.append(f"\\u{code:04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _write_jcs(val: Any, out: list[str]) -> None:
    if val is None:
        out.append("null")
    elif isinstance(val, bool):
        out.append("true" if val else "false")
    elif isinstance(val, int):
        out.append(str(val))
    elif isinstance(val, float):
        out.append(_format_jcs_float(val))
    elif isinstance(val, str):
        out.append(_escape_jcs_string(val))
    elif isinstance(val, (list, tuple)):
        out.append("[")
        for idx, item in enumerate(val):
            if idx > 0:
                out.append(",")
            _write_jcs(item, out)
        out.append("]")
    elif isinstance(val, dict):
        for k in val:
            if not isinstance(k, str):
                raise TypeError(
                    f"JCS object keys must be strings, got {type(k).__name__}"
                )
            _validate_no_surrogates(k, context="RFC 8785 JCS")
        out.append("{")
        items = sorted(val.items(), key=lambda kv: kv[0].encode("utf-16-be"))
        for idx, (k, v) in enumerate(items):
            if idx > 0:
                out.append(",")
            out.append(_escape_jcs_string(k))
            out.append(":")
            _write_jcs(v, out)
        out.append("}")
    else:
        raise TypeError(
            f"Unsupported type for JCS serialization: {type(val).__name__}"
        )


def jcs_dumps(obj: Any) -> str:
    """Serializes `obj` according to RFC 8785 JSON Canonicalization Scheme (JCS)."""
    out: list[str] = []
    _write_jcs(obj, out)
    return "".join(out)


# ---------------------------------------------------------------------------
# Base58btc, Multibase, and Base64url Codecs
# ---------------------------------------------------------------------------

_B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_B58_MAP = {ch: idx for idx, ch in enumerate(_B58_ALPHABET)}
_B64URL_RE = re.compile(r"^[A-Za-z0-9_-]*={0,2}$")


def b58encode(data: bytes) -> str:
    """Encodes raw bytes into base58btc."""
    if not data:
        return ""
    num = int.from_bytes(data, "big")
    chars: list[str] = []
    while num > 0:
        num, rem = divmod(num, 58)
        chars.append(_B58_ALPHABET[rem])
    for b in data:
        if b == 0:
            chars.append(_B58_ALPHABET[0])
        else:
            break
    return "".join(reversed(chars))


def b58decode(encoded: str) -> bytes:
    """Decodes a base58btc string into raw bytes."""
    if not isinstance(encoded, str):
        raise ValueError("Expected base58btc string")
    if not encoded:
        return b""
    num = 0
    for ch in encoded:
        if ch not in _B58_MAP:
            raise ValueError(f"Invalid base58btc character: {ch!r}")
        num = num * 58 + _B58_MAP[ch]
    leading_zeros = 0
    for ch in encoded:
        if ch == _B58_ALPHABET[0]:
            leading_zeros += 1
        else:
            break
    raw = num.to_bytes((num.bit_length() + 7) // 8, "big") if num > 0 else b""
    return (b"\x00" * leading_zeros) + raw


def multibase_b58_encode(data: bytes) -> str:
    """Encodes bytes using multibase base58btc prefix `z`."""
    return "z" + b58encode(data)


def multibase_b58_decode(encoded: str) -> bytes:
    """Decodes a `z...` multibase base58btc string."""
    if not isinstance(encoded, str) or not encoded.startswith("z"):
        raise ValueError("Expected multibase base58btc string starting with 'z'")
    return b58decode(encoded[1:])


def base64url_encode(data: bytes) -> str:
    """Encodes bytes using unpadded URL-safe base64."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def base64url_decode(encoded: str) -> bytes:
    """Decodes unpadded (or padded) URL-safe base64 string strictly."""
    if not isinstance(encoded, str) or not _B64URL_RE.fullmatch(encoded):
        raise ValueError("Invalid base64url characters")
    if "=" in encoded:
        if len(encoded) % 4 != 0:
            raise ValueError("Invalid padded base64url length")
        decoded = base64.urlsafe_b64decode(encoded)
    else:
        if len(encoded) % 4 == 1:
            raise ValueError("Invalid unpadded base64url length")
        padding = (-len(encoded)) % 4
        decoded = base64.urlsafe_b64decode(encoded + ("=" * padding))
    if base64url_encode(decoded) != encoded.rstrip("="):
        raise ValueError("Non-canonical base64url padding bits")
    return decoded


# ---------------------------------------------------------------------------
# Pure-Python RFC 8032 Ed25519 Fallback + Triple-Backend Dispatch
# ---------------------------------------------------------------------------

_ED25519_P = (1 << 255) - 19
_ED25519_L = (1 << 252) + 27742317777372353535851937790883648493
_ED25519_D = (-121665 * pow(121666, _ED25519_P - 2, _ED25519_P)) % _ED25519_P
_ED25519_D2 = (2 * _ED25519_D) % _ED25519_P
_ED25519_I = pow(2, (_ED25519_P - 1) // 4, _ED25519_P)

_IDENTITY_PT = (0, 1, 1, 0)


def _point_add(
    p1: tuple[int, int, int, int], p2: tuple[int, int, int, int]
) -> tuple[int, int, int, int]:
    x1, y1, z1, t1 = p1
    x2, y2, z2, t2 = p2
    a = ((y1 - x1) * (y2 - x2)) % _ED25519_P
    b = ((y1 + x1) * (y2 + x2)) % _ED25519_P
    c = (t1 * _ED25519_D2 * t2) % _ED25519_P
    d = (2 * z1 * z2) % _ED25519_P
    e = (b - a) % _ED25519_P
    f = (d - c) % _ED25519_P
    g = (d + c) % _ED25519_P
    h = (b + a) % _ED25519_P
    return (
        (e * f) % _ED25519_P,
        (g * h) % _ED25519_P,
        (f * g) % _ED25519_P,
        (e * h) % _ED25519_P,
    )


def _point_mul(
    pt: tuple[int, int, int, int], scalar: int
) -> tuple[int, int, int, int]:
    res = _IDENTITY_PT
    cur = pt
    s = scalar
    while s > 0:
        if s & 1:
            res = _point_add(res, cur)
        cur = _point_add(cur, cur)
        s >>= 1
    return res


def _point_encode(pt: tuple[int, int, int, int]) -> bytes:
    x, y, z, _ = pt
    zi = pow(z, _ED25519_P - 2, _ED25519_P)
    xp = (x * zi) % _ED25519_P
    yp = (y * zi) % _ED25519_P
    out = bytearray(yp.to_bytes(32, "little"))
    if xp & 1:
        out[31] |= 0x80
    return bytes(out)


def _point_decode(raw: bytes) -> tuple[int, int, int, int]:
    if len(raw) != 32:
        raise ValueError("Ed25519 point must be 32 bytes")
    sign = (raw[31] >> 7) & 1
    y_bytes = bytearray(raw)
    y_bytes[31] &= 0x7F
    y = int.from_bytes(y_bytes, "little")
    if y >= _ED25519_P:
        raise ValueError("Non-canonical Ed25519 y coordinate")
    y2 = (y * y) % _ED25519_P
    u = (y2 - 1) % _ED25519_P
    v = (_ED25519_D * y2 + 1) % _ED25519_P
    v3 = pow(v, 3, _ED25519_P)
    v7 = (v3 * v3 * v) % _ED25519_P
    x = (u * v3 * pow((u * v7) % _ED25519_P, (_ED25519_P - 5) // 8, _ED25519_P)) % _ED25519_P
    vx2 = (v * x * x) % _ED25519_P
    if vx2 != u:
        if vx2 == (-u) % _ED25519_P:
            x = (x * _ED25519_I) % _ED25519_P
        else:
            raise ValueError("Invalid Ed25519 compressed point")
    if x == 0 and sign == 1:
        raise ValueError("Non-canonical Ed25519 sign bit on zero x")
    if (x & 1) != sign:
        x = (_ED25519_P - x) % _ED25519_P
    return (x, y, 1, (x * y) % _ED25519_P)


def _make_basepoint() -> tuple[int, int, int, int]:
    by = (4 * pow(5, _ED25519_P - 2, _ED25519_P)) % _ED25519_P
    raw = bytearray(by.to_bytes(32, "little"))
    raw[31] &= 0x7F
    return _point_decode(bytes(raw))


_BASEPOINT = _make_basepoint()


def _rfc8032_expand_seed(seed: bytes) -> tuple[int, bytes, bytes]:
    if len(seed) != 32:
        raise ValueError("Ed25519 private seed must be 32 bytes")
    h = hashlib.sha512(seed).digest()
    a_buf = bytearray(h[:32])
    a_buf[0] &= 248
    a_buf[31] &= 127
    a_buf[31] |= 64
    a_scalar = int.from_bytes(a_buf, "little")
    prefix = h[32:]
    pub = _point_encode(_point_mul(_BASEPOINT, a_scalar))
    return a_scalar, prefix, pub


def _rfc8032_pubkey_from_seed(seed: bytes) -> bytes:
    _, _, pub = _rfc8032_expand_seed(seed)
    return pub


def _rfc8032_sign(seed: bytes, message: bytes) -> bytes:
    a_scalar, prefix, pub = _rfc8032_expand_seed(seed)
    r = int.from_bytes(hashlib.sha512(prefix + message).digest(), "little") % _ED25519_L
    r_bytes = _point_encode(_point_mul(_BASEPOINT, r))
    k = (
        int.from_bytes(hashlib.sha512(r_bytes + pub + message).digest(), "little")
        % _ED25519_L
    )
    s = (r + k * a_scalar) % _ED25519_L
    return r_bytes + s.to_bytes(32, "little")


def _rfc8032_verify(pubkey: bytes, message: bytes, signature: bytes) -> bool:
    if len(pubkey) != 32 or len(signature) != 64:
        return False
    s_scalar = int.from_bytes(signature[32:], "little")
    if s_scalar >= _ED25519_L:
        return False
    try:
        a_pt = _point_decode(pubkey)
        r_pt = _point_decode(signature[:32])
    except ValueError:
        return False
    k = (
        int.from_bytes(
            hashlib.sha512(signature[:32] + pubkey + message).digest(), "little"
        )
        % _ED25519_L
    )
    lhs = _point_mul(_BASEPOINT, s_scalar)
    rhs = _point_add(r_pt, _point_mul(a_pt, k))
    lx, ly, lz, _ = lhs
    rx, ry, rz, _ = rhs
    return (lx * rz - rx * lz) % _ED25519_P == 0 and (
        ly * rz - ry * lz
    ) % _ED25519_P == 0


def _detect_ed25519_backend() -> str:
    try:
        import nacl.exceptions  # noqa: F401
        import nacl.signing  # noqa: F401

        return "nacl"
    except ImportError:
        pass
    try:
        from cryptography.exceptions import InvalidSignature  # noqa: F401
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (  # noqa: F401
            Ed25519PrivateKey,
            Ed25519PublicKey,
        )

        return "cryptography"
    except ImportError:
        pass
    return "pure_python"


def active_ed25519_backend() -> str:
    """Returns the currently selected Ed25519 backend (`nacl`, `cryptography`, or `pure_python`)."""
    return _detect_ed25519_backend()


def generate_ed25519_keypair(*, backend: str | None = None) -> tuple[bytes, bytes]:
    """Generates an Ed25519 keypair returning `(raw_32_privkey, raw_32_pubkey)`."""
    selected = backend or _detect_ed25519_backend()
    if selected == "nacl":
        import nacl.signing

        sk = nacl.signing.SigningKey.generate()
        return bytes(sk), bytes(sk.verify_key)
    if selected == "cryptography":
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PrivateKey,
        )

        priv = Ed25519PrivateKey.generate()
        priv_raw = priv.private_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PrivateFormat.Raw,
            encryption_algorithm=serialization.NoEncryption(),
        )
        pub_raw = priv.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        return priv_raw, pub_raw
    if selected == "pure_python":
        seed = os.urandom(32)
        return seed, _rfc8032_pubkey_from_seed(seed)
    raise ValueError(f"Unknown Ed25519 backend: {selected!r}")


def ed25519_public_key_from_private(
    privkey_bytes: bytes, *, backend: str | None = None
) -> bytes:
    """Derives the 32-byte Ed25519 public key from a 32-byte private seed."""
    if not isinstance(privkey_bytes, (bytes, bytearray, memoryview)) or len(privkey_bytes) != 32:
        raise ValueError("Ed25519 private key must be 32 bytes")
    seed = bytes(privkey_bytes)
    selected = backend or _detect_ed25519_backend()
    if selected == "nacl":
        import nacl.signing

        return bytes(nacl.signing.SigningKey(seed).verify_key)
    if selected == "cryptography":
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PrivateKey,
        )

        priv = Ed25519PrivateKey.from_private_bytes(seed)
        return priv.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
    if selected == "pure_python":
        return _rfc8032_pubkey_from_seed(seed)
    raise ValueError(f"Unknown Ed25519 backend: {selected!r}")


def ed25519_sign(
    privkey_bytes: bytes, message: bytes, *, backend: str | None = None
) -> bytes:
    """Signs `message` with raw 32-byte Ed25519 seed, returning a 64-byte signature."""
    if not isinstance(privkey_bytes, (bytes, bytearray, memoryview)) or len(privkey_bytes) != 32:
        raise ValueError("Ed25519 private key must be 32 bytes")
    seed = bytes(privkey_bytes)
    msg = bytes(message)
    selected = backend or _detect_ed25519_backend()
    if selected == "nacl":
        import nacl.signing

        return nacl.signing.SigningKey(seed).sign(msg).signature
    if selected == "cryptography":
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PrivateKey,
        )

        return Ed25519PrivateKey.from_private_bytes(seed).sign(msg)
    if selected == "pure_python":
        return _rfc8032_sign(seed, msg)
    raise ValueError(f"Unknown Ed25519 backend: {selected!r}")


def ed25519_verify(
    pubkey_bytes: bytes,
    message: bytes,
    signature: bytes,
    *,
    backend: str | None = None,
) -> bool:
    """Verifies a 64-byte Ed25519 signature against `pubkey_bytes` and `message`."""
    if (
        not isinstance(pubkey_bytes, (bytes, bytearray, memoryview))
        or len(pubkey_bytes) != 32
        or not isinstance(signature, (bytes, bytearray, memoryview))
        or len(signature) != 64
    ):
        return False
    pub_raw = bytes(pubkey_bytes)
    msg = bytes(message)
    sig_raw = bytes(signature)
    selected = backend or _detect_ed25519_backend()
    if selected == "nacl":
        import nacl.exceptions
        import nacl.signing

        try:
            nacl.signing.VerifyKey(pub_raw).verify(msg, sig_raw)
            return True
        except (nacl.exceptions.BadSignatureError, ValueError, TypeError):
            return False
    if selected == "cryptography":
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PublicKey,
        )

        try:
            Ed25519PublicKey.from_public_bytes(pub_raw).verify(sig_raw, msg)
            return True
        except (InvalidSignature, ValueError, TypeError):
            return False
    if selected == "pure_python":
        return _rfc8032_verify(pub_raw, msg, sig_raw)
    raise ValueError(f"Unknown Ed25519 backend: {selected!r}")


# ---------------------------------------------------------------------------
# Ed25519 PEM / JWK & Strict 0600 Key Storage
# ---------------------------------------------------------------------------

_ED25519_SPKI_PREFIX = bytes.fromhex("302a300506032b6570032100")
_ED25519_PKCS8_PREFIX = bytes.fromhex("302e020100300506032b657004220420")


def _extract_pem_der(pem_bytes: bytes | str, begin_marker: str, end_marker: str) -> bytes:
    text = pem_bytes.decode("utf-8") if isinstance(pem_bytes, bytes) else pem_bytes
    if not isinstance(text, str):
        raise ValueError("PEM input must be bytes or str")
    trimmed = text.strip()
    if not trimmed.startswith(begin_marker) or not trimmed.endswith(end_marker):
        raise ValueError(f"Invalid PEM markers (expected {begin_marker} ... {end_marker})")
    body = trimmed[len(begin_marker) : len(trimmed) - len(end_marker)]
    b64 = "".join(body.split())
    if not b64:
        raise ValueError("Empty PEM body")
    return base64.b64decode(b64, validate=True)


def export_ed25519_pubkey_pem(pubkey_bytes: bytes) -> bytes:
    """Exports raw 32-byte Ed25519 public key as RFC 8410 SubjectPublicKeyInfo PEM."""
    if not isinstance(pubkey_bytes, (bytes, bytearray, memoryview)) or len(pubkey_bytes) != 32:
        raise ValueError("Ed25519 public key must be 32 bytes")
    der = _ED25519_SPKI_PREFIX + bytes(pubkey_bytes)
    b64 = base64.b64encode(der).decode("ascii")
    lines = [b64[i : i + 64] for i in range(0, len(b64), 64)]
    pem = "-----BEGIN PUBLIC KEY-----\n" + "\n".join(lines) + "\n-----END PUBLIC KEY-----\n"
    return pem.encode("ascii")


def load_ed25519_pubkey_pem(pem_bytes: bytes | str) -> bytes:
    """Loads raw 32-byte Ed25519 public key from SubjectPublicKeyInfo PEM."""
    der = _extract_pem_der(pem_bytes, "-----BEGIN PUBLIC KEY-----", "-----END PUBLIC KEY-----")
    if len(der) != 44 or der[:12] != _ED25519_SPKI_PREFIX:
        raise ValueError("PEM does not contain an Ed25519 SubjectPublicKeyInfo key")
    raw = der[12:44]
    _point_decode(raw)
    return raw


def export_ed25519_privkey_pem(privkey_bytes: bytes) -> bytes:
    """Exports raw 32-byte Ed25519 private seed as RFC 8410 PKCS#8 v1 PEM."""
    if not isinstance(privkey_bytes, (bytes, bytearray, memoryview)) or len(privkey_bytes) != 32:
        raise ValueError("Ed25519 private key must be 32 bytes")
    der = _ED25519_PKCS8_PREFIX + bytes(privkey_bytes)
    b64 = base64.b64encode(der).decode("ascii")
    lines = [b64[i : i + 64] for i in range(0, len(b64), 64)]
    pem = "-----BEGIN PRIVATE KEY-----\n" + "\n".join(lines) + "\n-----END PRIVATE KEY-----\n"
    return pem.encode("ascii")


def load_ed25519_privkey_pem(pem_bytes: bytes | str) -> bytes:
    """Loads raw 32-byte Ed25519 private seed from PKCS#8 PEM."""
    der = _extract_pem_der(pem_bytes, "-----BEGIN PRIVATE KEY-----", "-----END PRIVATE KEY-----")
    if len(der) == 48 and der[:16] == _ED25519_PKCS8_PREFIX:
        return der[16:48]
    # Support PKCS#8 v2 / extended DER carrying CurvePrivateKey (04 22 04 20 <32B>)
    alg_marker = bytes.fromhex("300506032b657004220420")
    pos = der.find(alg_marker)
    if pos != -1 and len(der) >= pos + len(alg_marker) + 32:
        start = pos + len(alg_marker)
        return der[start : start + 32]
    raise ValueError("PEM does not contain an Ed25519 PKCS#8 private key")


def export_ed25519_pubkey_jwk(
    pubkey_bytes: bytes, kid: str | None = None
) -> dict[str, Any]:
    """Exports raw 32-byte Ed25519 public key as an RFC 8037 OKP JWK dict."""
    if not isinstance(pubkey_bytes, (bytes, bytearray, memoryview)) or len(pubkey_bytes) != 32:
        raise ValueError("Ed25519 public key must be 32 bytes")
    jwk: dict[str, Any] = {
        "kty": "OKP",
        "crv": "Ed25519",
        "x": base64url_encode(bytes(pubkey_bytes)),
    }
    if kid is not None:
        jwk["kid"] = kid
    return jwk


def load_ed25519_pubkey_jwk(jwk: dict[str, Any] | str) -> bytes:
    """Loads raw 32-byte Ed25519 public key from an OKP JWK dict or JSON string."""
    parsed = json.loads(jwk) if isinstance(jwk, str) else jwk
    if not isinstance(parsed, dict):
        raise ValueError("Expected OKP/Ed25519 JWK object")
    if parsed.get("kty") != "OKP" or parsed.get("crv") != "Ed25519":
        raise ValueError("Expected OKP/Ed25519 JWK")
    x_val = parsed.get("x")
    if not isinstance(x_val, str):
        raise ValueError("Missing 'x' coordinate in Ed25519 JWK")
    raw = base64url_decode(x_val)
    if len(raw) != 32:
        raise ValueError("Ed25519 public key JWK 'x' must decode to 32 bytes")
    _point_decode(raw)
    return raw


def load_or_generate_signing_key(
    path: str | Path,
    *,
    strict_permissions: bool = True,
) -> tuple[bytes, bytes]:
    """Loads an Ed25519 signing key from `path` or generates and persists a `0600` key.

    When `strict_permissions=True` on POSIX platforms, rejects symlinks, non-regular
    files, and permissions wider than `0600` (`mode & 0o077 != 0`) per `SEC-040`.
    """
    key_path = Path(path)
    if key_path.exists() or key_path.is_symlink():
        st = os.lstat(key_path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Signing key path must be a regular non-symlink file: {key_path}")
        if strict_permissions and os.name == "posix":
            mode = st.st_mode & 0o777
            if (mode & 0o077) != 0:
                raise PermissionError(
                    f"Signing key `{key_path}` has insecure permissions {mode:#05o}; "
                    "0600 required"
                )
        raw_bytes = key_path.read_bytes()
        if len(raw_bytes) == 32:
            priv = raw_bytes
        else:
            text = raw_bytes.decode("utf-8").strip()
            if "BEGIN PRIVATE KEY" in text:
                priv = load_ed25519_privkey_pem(text)
            elif len(text) == 64 and _HEX64_RE.fullmatch(text.lower()):
                priv = bytes.fromhex(text)
            elif text.startswith("{"):
                obj = json.loads(text)
                if "d" in obj:
                    priv = base64url_decode(obj["d"])
                elif "privateKeyB64" in obj:
                    priv = base64.b64decode(obj["privateKeyB64"], validate=True)
                else:
                    raise ValueError("Unsupported JSON signing key format")
            else:
                raise ValueError("Unsupported signing key file format")
        if len(priv) != 32:
            raise ValueError("Loaded Ed25519 private key must be 32 bytes")
        return priv, ed25519_public_key_from_private(priv)

    key_path.parent.mkdir(parents=True, exist_ok=True)
    priv, pub = generate_ed25519_keypair()
    pem_bytes = export_ed25519_privkey_pem(priv)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    fd = os.open(key_path, flags, 0o600)
    try:
        os.write(fd, pem_bytes)
    finally:
        os.close(fd)
    if os.name == "posix":
        os.chmod(key_path, 0o600)
    return priv, pub


# ---------------------------------------------------------------------------
# GapRedactor (`ADR-034`, `SEC-041`) & `<gap:untrusted>` Spotlighting (`SEC-083`)
# ---------------------------------------------------------------------------

_SENSITIVE_KEY_NAMES: tuple[str, ...] = (
    "proxy-authorization",
    "authorization",
    "set-cookie",
    "cookie",
    "x-goog-api-key",
    "x-api-key",
    "api_key",
    "api-key",
    "apikey",
    "access_token",
    "refresh_token",
    "id_token",
    "bearer_token",
    "client_secret",
    "private_key",
    "secret_key",
    "password",
    "passwd",
    "secret",
    "token",
)

_WHOLE_HEADER_KEYS = frozenset(
    ("authorization", "proxy-authorization", "cookie", "set-cookie")
)

_TOKEN_PREFIXES: tuple[tuple[str, int], ...] = (
    ("itk_", 8),
    ("AKIA", 20),
    ("ASIA", 20),
    ("ghp_", 16),
    ("github_pat_", 20),
    ("gho_", 16),
    ("ghu_", 16),
    ("sk-", 10),
    ("sk_", 10),
    ("xoxb-", 16),
    ("xoxa-", 16),
    ("xoxp-", 16),
    ("xoxr-", 16),
    ("xoxs-", 16),
    ("AIza", 24),
)

_PEM_PRIV_RE = re.compile(
    r"-----BEGIN [^-\r\n]*(?:PRIVATE|SECRET) KEY-----[\s\S]*?"
    r"(?:-----END [^-\r\n]*-----|$)",
    re.IGNORECASE,
)
_URL_USERINFO_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)([^\s/?#\"']+)@")
_BEARER_RE = re.compile(
    r"(?<![A-Za-z0-9_])(Bearer)(\s+)(?:\"([^\"\r\n]*)\"|'([^'\r\n]*)'|([A-Za-z0-9._~+/=*-]+))",
    re.IGNORECASE,
)
_JWT_RE = re.compile(
    r"(?<![A-Za-z0-9_-])"
    r"(ew[A-Za-z0-9_-]{2,}|ey[A-Za-z0-9_-]{2,})"
    r"\.(?:[A-Za-z0-9_-]{2,}\.){1,4}[A-Za-z0-9_-]*(?:={0,2})"
)


def _is_word_boundary_before(text: str, pos: int) -> bool:
    if pos == 0:
        return True
    prev = text[pos - 1]
    return not (prev.isalnum() or prev == "_")


def _is_sensitive_key(key: str) -> bool:
    lower = key.strip().lower()
    return any(lower == cand or lower.endswith(cand) for cand in _SENSITIVE_KEY_NAMES)


def _scrub_pem_blocks(text: str) -> str:
    if "-----begin " not in text.lower():
        return text
    return _PEM_PRIV_RE.sub(REDACTED_TOKEN, text)


def _scrub_url_userinfo(text: str) -> str:
    if "://" not in text:
        return text

    def _repl(match: re.Match[str]) -> str:
        scheme = match.group(1)
        userinfo = match.group(2)
        if not userinfo:
            return match.group(0)
        return f"{scheme}{REDACTED_TOKEN}@"

    return _URL_USERINFO_RE.sub(_repl, text)


def _scrub_bearer_tokens(text: str) -> str:
    if "bearer" not in text.lower():
        return text

    def _repl(match: re.Match[str]) -> str:
        kw = match.group(1)
        ws = match.group(2)
        if match.group(3) is not None:
            return f'{kw}{ws}"{REDACTED_TOKEN}"' if match.group(3) else match.group(0)
        if match.group(4) is not None:
            return f"{kw}{ws}'{REDACTED_TOKEN}'" if match.group(4) else match.group(0)
        return f"{kw}{ws}{REDACTED_TOKEN}"

    return _BEARER_RE.sub(_repl, text)


def _scrub_jwts(text: str) -> str:
    if "." not in text:
        return text

    def _repl(match: re.Match[str]) -> str:
        header_seg = match.group(1)
        try:
            decoded = base64url_decode(header_seg).decode("utf-8").lstrip()
            if decoded.startswith("{"):
                return REDACTED_TOKEN
        except Exception:
            pass
        return match.group(0)

    return _JWT_RE.sub(_repl, text)


def _scrub_kv_assignments(text: str) -> str:
    lower = text.lower()
    n = len(text)
    out: list[str] = []
    i = 0

    while i < n:
        matched: tuple[str, int, bool] | None = None
        if _is_word_boundary_before(text, i):
            for key in _SENSITIVE_KEY_NAMES:
                if lower.startswith(key, i):
                    after = i + len(key)
                    if after < n and text[after] in ('"', "'"):
                        key_quoted = True
                        sep = after + 1
                    else:
                        key_quoted = False
                        sep = after
                    while sep < n and text[sep] in (" ", "\t"):
                        sep += 1
                    if sep < n and (
                        text[sep] == "="
                        or (text[sep] == ":" and not text.startswith("://", sep))
                    ):
                        matched = (key, sep, key_quoted)
                        break
        if matched is None:
            out.append(text[i])
            i += 1
            continue

        key, sep_idx, key_quoted = matched
        out.append(text[i : sep_idx + 1])
        j = sep_idx + 1
        while j < n and text[j] in (" ", "\t"):
            out.append(text[j])
            j += 1

        if not key_quoted and text[sep_idx] == ":" and key in _WHOLE_HEADER_KEYS:
            k = j
            while k < n and text[k] not in ("\r", "\n", "\x00"):
                k += 1
            val_end = k
            while val_end > j and text[val_end - 1] in (" ", "\t"):
                val_end -= 1
            if val_end > j:
                out.append(REDACTED_TOKEN)
            out.append(text[val_end:k])
            i = k
            continue

        if j < n and text[j] in ('"', "'"):
            quote = text[j]
            out.append(quote)
            k = j + 1
            closed = False
            while k < n:
                ch = text[k]
                if ch == quote:
                    closed = True
                    break
                if ch in ("\r", "\n", "\x00"):
                    break
                if ch == "\\":
                    k = min(n, k + 2)
                    continue
                k += 1
            if k > j + 1:
                out.append(REDACTED_TOKEN)
            if closed:
                out.append(quote)
                i = k + 1
            else:
                i = k
            continue

        k = j
        while k < n and text[k] not in (
            " ", "\t", "\r", "\n", "\x00", ",", ";", "&", "#", ")", "]", "}", '"', "'"
        ):
            k += 1
        if k > j and lower[j:k] == "bearer":
            ws_end = k
            while ws_end < n and text[ws_end].isspace():
                ws_end += 1
            if ws_end > k and ws_end < n:
                if text[ws_end] in ('"', "'"):
                    q = text[ws_end]
                    q_end = ws_end + 1
                    while q_end < n and text[q_end] not in (q, "\r", "\n", "\x00"):
                        q_end += 2 if text[q_end] == "\\" else 1
                    k = q_end + 1 if q_end < n and text[q_end] == q else q_end
                else:
                    tok_end = ws_end
                    while tok_end < n and text[tok_end] not in (
                        " ", "\t", "\r", "\n", "\x00", ",", ";", "&", "#", ")", "]", "}", '"', "'"
                    ):
                        tok_end += 1
                    if tok_end > ws_end:
                        k = tok_end
        if k > j:
            out.append(REDACTED_TOKEN)
            i = k
        else:
            i = j

    return "".join(out)


def _scrub_known_token_prefixes(text: str) -> str:
    n = len(text)
    out: list[str] = []
    i = 0
    token_chars = frozenset("-_~+/=")

    while i < n:
        matched_len: int | None = None
        if _is_word_boundary_before(text, i):
            for prefix, min_len in _TOKEN_PREFIXES:
                if text.startswith(prefix, i):
                    j = i + len(prefix)
                    while j < n and (text[j].isalnum() or text[j] in token_chars):
                        j += 1
                    if j - i >= min_len:
                        matched_len = j - i
                        break
        if matched_len is not None:
            out.append(REDACTED_TOKEN)
            i += matched_len
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def _scrub_builtin_patterns(text: str) -> str:
    s = _scrub_pem_blocks(text)
    s = _scrub_kv_assignments(s)
    s = _scrub_bearer_tokens(s)
    s = _scrub_url_userinfo(s)
    s = _scrub_jwts(s)
    return _scrub_known_token_prefixes(s)


def clamp_error_message(message: str, max_chars: int = MAX_ERROR_MESSAGE_CHARS) -> str:
    """Clamps `message` to at most `max_chars` (default 300) Unicode scalar values."""
    if max_chars <= 0:
        return ""
    if len(message) <= max_chars:
        return message
    if max_chars <= 3:
        return message[:max_chars]
    return message[: max_chars - 3] + "..."


MAX_REGISTERED_SECRETS = 4096


def _push_secret_fifo(store: OrderedDict[str, None], value: str) -> None:
    if not value or value in REDACTED_TOKEN:
        return
    if value in store:
        store.move_to_end(value)
        return
    store[value] = None
    while len(store) > MAX_REGISTERED_SECRETS:
        store.popitem(last=False)


class GapRedactor:
    """Stateful + pattern-based secret redactor (`ADR-034`, `SEC-041`, `INV-15`).

    Redacts bearer tokens, `itk_*`, `sk-*`, `://user:pass@`, PEM private keys,
    JWT/JWS tokens, sensitive key-value pairs, and exact registered secrets
    (bounded FIFO with URL-encoded and JSON-escaped variants), and clamps error
    messages to <= 300 characters.
    """

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        self._lock = threading.RLock()
        self._secrets: OrderedDict[str, None] = OrderedDict()
        for secret in secrets:
            self.register_secret(secret)

    def register_secret(self, secret: str) -> None:
        """Registers an exact secret string plus URL/JSON-escaped variants (`MAX_REGISTERED_SECRETS`)."""
        if not isinstance(secret, str) or not secret or secret in REDACTED_TOKEN:
            return
        pct_upper = urllib.parse.quote(secret, safe="")
        pct_lower = re.sub(
            r"%[0-9A-F]{2}", lambda m: m.group(0).lower(), pct_upper
        )
        json_esc = json.dumps(secret, ensure_ascii=False)[1:-1]
        with self._lock:
            _push_secret_fifo(self._secrets, secret)
            if pct_upper != secret:
                _push_secret_fifo(self._secrets, pct_upper)
            if pct_lower != secret and pct_lower != pct_upper:
                _push_secret_fifo(self._secrets, pct_lower)
            if json_esc != secret:
                _push_secret_fifo(self._secrets, json_esc)

    def redact_text(self, text: str) -> str:
        """Idempotently scrubs built-in patterns and registered secrets from `text`."""
        if not isinstance(text, str) or not text:
            return text
        s = _scrub_builtin_patterns(text)
        with self._lock:
            secrets_snapshot = sorted(self._secrets.keys(), key=len, reverse=True)
        replaced_exact = False
        for needle in secrets_snapshot:
            if needle in s:
                s = s.replace(needle, REDACTED_TOKEN)
                replaced_exact = True
        if replaced_exact:
            after_patterns = _scrub_builtin_patterns(s)
            if after_patterns != s:
                s = after_patterns
                for needle in secrets_snapshot:
                    if needle in s:
                        s = s.replace(needle, REDACTED_TOKEN)
        return s

    def redact_error_message(
        self, message: str, max_chars: int = MAX_ERROR_MESSAGE_CHARS
    ) -> str:
        """Redacts secrets from `message` and clamps it to `max_chars` (300)."""
        redacted = self.redact_text(message)
        clamped = clamp_error_message(redacted, max_chars=max_chars)
        return self.redact_text(clamped)

    def redact_value(self, value: Any) -> Any:
        """Recursively scrubs secrets in strings, lists, and dicts."""
        if isinstance(value, str):
            return self.redact_text(value)
        if isinstance(value, list):
            return [self.redact_value(item) for item in value]
        if isinstance(value, dict):
            out: dict[str, Any] = {}
            for k, v in value.items():
                k_clean = self.redact_text(str(k))
                if _is_sensitive_key(str(k)):
                    out[k_clean] = REDACTED_TOKEN
                else:
                    out[k_clean] = self.redact_value(v)
            return out
        return value

    def contains_secret_pattern(self, text: str) -> bool:
        """Returns True iff `text` is not a fixed point of `redact_text`."""
        return self.redact_text(text) != text


_DEFAULT_REDACTOR = GapRedactor()


def _strip_hidden_unicode(text: str) -> str:
    return "".join(
        ch
        for ch in text
        if ch != "\x00"
        and not ("\u202A" <= ch <= "\u202E")
        and not ("\u2066" <= ch <= "\u2069")
        and ch not in ("\u200E", "\u200F")
    )


_UNTRUSTED_TAG_RE = re.compile(r"</?gap:untrusted", re.ASCII | re.IGNORECASE)


def _escape_untrusted_tags(raw: str) -> str:
    if "<" not in raw:
        return raw
    return _UNTRUSTED_TAG_RE.sub(lambda m: "\\u003c" + m.group(0)[1:], raw)


def wrap_untrusted_envelope(source: str, body: Any) -> str:
    """Wraps untrusted external content in an escaped `<gap:untrusted>` spotlight envelope."""
    clean_source = (
        _strip_hidden_unicode(str(source))
        .replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("\r", "")
        .replace("\n", "")
    )
    if isinstance(body, str):
        body_str = body
    else:
        body_str = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    clean_body = _escape_untrusted_tags(_strip_hidden_unicode(body_str))
    return f'<gap:untrusted source="{clean_source}">{clean_body}</gap:untrusted>'


# ---------------------------------------------------------------------------
# Email / Privacy Scrubber (`REC-005`, `SEC-041` — mirrors Rust `receipt.rs`)
# ---------------------------------------------------------------------------


def _is_redacted_email_or_userinfo_at(tok: str, at_idx: int) -> bool:
    left = tok[:at_idx]
    right = tok[at_idx + 1 :]
    clean_left = left.lstrip("\"'([{<")
    clean_right = right.rstrip("\"')]}>,.;")
    if clean_left == "***" and clean_right == "***":
        return True
    return (
        left.endswith("://***") or left.endswith("://***:***")
    ) and bool(right)


def _contains_email_pattern(raw: str) -> bool:
    if "@" not in raw:
        return False
    for tok in raw.split():
        start = 0
        while True:
            at_idx = tok.find("@", start)
            if at_idx == -1:
                break
            left = tok[:at_idx]
            right = tok[at_idx + 1 :]
            if (
                left
                and not left.endswith("@")
                and right
                and not right.startswith("@")
                and not _is_redacted_email_or_userinfo_at(tok, at_idx)
            ):
                return True
            start = at_idx + 1
    return False


def _scrub_emails_in_metadata(text: str) -> str:
    if "@" not in text:
        return text
    out: list[str] = []
    pos = 0
    for idx, ch in enumerate(text):
        if ch.isspace():
            if pos < idx:
                tok = text[pos:idx]
                out.append("***@***" if _contains_email_pattern(tok) else tok)
            out.append(ch)
            pos = idx + 1
    if pos < len(text):
        tok = text[pos:]
        out.append("***@***" if _contains_email_pattern(tok) else tok)
    return "".join(out)


def _scrub_receipt_text(raw: str, redactor: GapRedactor) -> str:
    scrubbed = _scrub_emails_in_metadata(redactor.redact_text(raw))
    return redactor.redact_text(scrubbed)


def _contains_forbidden_security_oracle(val: Any) -> bool:
    if isinstance(val, str):
        return _FORBIDDEN_ORACLE_KEY in val
    if isinstance(val, list):
        return any(_contains_forbidden_security_oracle(item) for item in val)
    if isinstance(val, dict):
        return any(
            k == _FORBIDDEN_ORACLE_KEY or _contains_forbidden_security_oracle(v)
            for k, v in val.items()
        )
    return False


def _contains_unredacted_receipt_content(
    val: Any, redactor: GapRedactor
) -> bool:
    if isinstance(val, str):
        return _scrub_receipt_text(val, redactor) != val
    if isinstance(val, list):
        return any(
            _contains_unredacted_receipt_content(item, redactor) for item in val
        )
    if isinstance(val, dict):
        for k, v in val.items():
            if _scrub_receipt_text(str(k), redactor) != str(k):
                return True
            if k not in (
                "proofValue",
                "anchorSignatureB64",
                "anchorSignaturePqcB64",
            ) and _contains_unredacted_receipt_content(v, redactor):
                return True
    return False


# ---------------------------------------------------------------------------
# Execution Receipt Helpers (`REC-001`..`REC-010`)
# ---------------------------------------------------------------------------


def _validate_approval_json_value(val: Any) -> None:
    if val is None or isinstance(val, (bool, int)):
        return
    if isinstance(val, float):
        if math.isnan(val) or math.isinf(val):
            raise ValueError("Out of range float values are not JSON compliant")
        return
    if isinstance(val, str):
        _validate_no_surrogates(val, context="ApprovalProof JSON")
        return
    if isinstance(val, (list, tuple)):
        for item in val:
            _validate_approval_json_value(item)
        return
    if isinstance(val, dict):
        for k, v in val.items():
            if not isinstance(k, str):
                raise TypeError(
                    f"ApprovalProof object keys must be strings, got {type(k).__name__}"
                )
            _validate_no_surrogates(k, context="ApprovalProof JSON")
            _validate_approval_json_value(v)
        return
    raise TypeError(f"Unsupported type for canonical_args_hash: {type(val).__name__}")


def canonical_args_hash(operation: str, args: Any) -> bytes:
    """Computes `blake3(operation || 0x00 || canonical_json(args))` matching `approval.rs`."""
    if not isinstance(operation, str):
        raise TypeError(f"operation must be str, got {type(operation).__name__}")
    _validate_no_surrogates(operation, context="ApprovalProof operation")
    _validate_approval_json_value(args)
    canonical = json.dumps(
        args,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return blake3_hash(operation.encode("utf-8") + b"\x00" + canonical)


def canonical_result_hash(data: Any, errors: Any = None) -> bytes:
    """Computes `blake3(JCS({"data": data, "errors": errors}))` (32 bytes)."""
    payload = jcs_dumps({"data": data, "errors": errors}).encode("utf-8")
    return blake3_hash(payload)


def _is_already_pseudonymous_human(s: str) -> bool:
    if s.startswith("human:sha256:"):
        return bool(_HEX64_RE.fullmatch(s[len("human:sha256:") :]))
    return s.startswith("human:usr_") and "@" not in s


def pseudonymize_actor(
    kind: str, raw_id: str, tenant_salt: bytes | str
) -> str:
    """Pseudonymizes an actor identifier so plaintext emails/PII never enter `actorChain`."""
    norm_kind = kind.strip().lower()
    trimmed = raw_id.strip()
    salt_bytes = (
        tenant_salt.encode("utf-8")
        if isinstance(tenant_salt, str)
        else bytes(tenant_salt)
    )
    if norm_kind == "human" or "@" in trimmed:
        if _is_already_pseudonymous_human(trimmed):
            return trimmed
        digest = hashlib.sha256(
            salt_bytes + b":" + trimmed.encode("utf-8")
        ).hexdigest()
        return f"human:sha256:{digest}"

    scrubbed = _DEFAULT_REDACTOR.redact_text(trimmed)
    if norm_kind == "agent":
        core = scrubbed.removeprefix("agent:")
        return f"agent:{core}"
    if norm_kind == "service":
        core = scrubbed.removeprefix("service:")
        return f"service:{core}"
    raise ValueError(f"Unsupported actor kind: {kind!r}")


def _to_hex64(val: bytes | str, field_name: str) -> str:
    if isinstance(val, (bytes, bytearray, memoryview)):
        raw = bytes(val)
        if len(raw) != 32:
            raise ValueError(f"{field_name} bytes must be 32 bytes, got {len(raw)}")
        return raw.hex()
    if isinstance(val, str) and _HEX64_RE.fullmatch(val):
        return val
    raise ValueError(f"{field_name} must be 32 bytes or 64-char lowercase hex")


def _to_u64_str(val: int | str, field_name: str) -> str:
    if isinstance(val, bool):
        raise ValueError(f"{field_name} cannot be bool")
    if isinstance(val, int):
        if val < 0 or val > _U64_MAX:
            raise ValueError(f"{field_name} out of u64 range")
        return str(val)
    if isinstance(val, str) and _U64_STR_RE.fullmatch(val):
        if int(val) > _U64_MAX:
            raise ValueError(f"{field_name} exceeds u64::MAX")
        return val
    raise ValueError(f"{field_name} must be non-negative int or canonical u64 str")


def _format_rfc3339_utc(secs: int, nanos: int = 0) -> str:
    if nanos < 0 or nanos >= 1_000_000_000:
        raise ValueError("nanos must be in 0..999_999_999")
    dt = datetime.fromtimestamp(secs, tz=timezone.utc)
    if nanos:
        frac = f"{nanos:09d}".rstrip("0")
        return dt.strftime("%Y-%m-%dT%H:%M:%S") + f".{frac}Z"
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_rfc3339(ts: str) -> tuple[int, int]:
    if not isinstance(ts, str):
        raise ValueError("Timestamp must be RFC 3339 string")
    m = _RFC3339_RE.fullmatch(ts)
    if not m:
        raise ValueError(f"Invalid RFC 3339 timestamp: {ts!r}")
    base_str, frac_str, tz_str = m.groups()
    dt = datetime.fromisoformat(f"{base_str}{'+00:00' if tz_str == 'Z' else tz_str}")
    secs = int(dt.timestamp())
    nanos = int(frac_str.ljust(9, "0")) if frac_str else 0
    return secs, nanos


def _default_receipt_context() -> list[Any]:
    return [VC_V2_CONTEXT, GAP_RECEIPT_CONTEXT, {"prov": PROV_O_CONTEXT}]


def build_unsigned_execution_receipt(
    *,
    issuer: str,
    request_id: str,
    audit_chain_commitment: bytes | str,
    snapshot_generation: int | str,
    branch_set_hash: bytes | str,
    plan_hash: bytes | str,
    policy_version_u64: int | str,
    policy_version_hex: bytes | str,
    decision: str,
    actor_chain: list[str],
    branches: list[dict[str, Any]],
    args_hash: bytes | str,
    result_hash: bytes | str,
    audit_seq: int | str,
    audit_prev_hash: bytes | str,
    audit_record_hash: bytes | str,
    receipt_id: str | None = None,
    subject_id: str | None = None,
    valid_from: str | None = None,
    approval_proof_ref: dict[str, Any] | None = None,
    taint_summary: dict[str, bool] | None = None,
    anchor_proof: dict[str, Any] | None = None,
    sub_receipts: list[dict[str, Any]] | None = None,
    redactor: GapRedactor | None = None,
) -> dict[str, Any]:
    """Builds an unsigned W3C VC v2.0 `GapExecutionReceipt` dict matching `receipt.rs`."""
    active_redactor = redactor or _DEFAULT_REDACTOR
    if not issuer or not issuer.strip():
        raise ValueError("issuer must be non-empty")
    if not request_id or not request_id.strip():
        raise ValueError("request_id must be non-empty")
    if decision not in ("ALLOW", "PARTIAL_ALLOW", "DENY"):
        raise ValueError(f"Invalid decision: {decision!r}")
    if not actor_chain:
        raise ValueError("actor_chain must be non-empty")
    if not branches:
        raise ValueError("branches must be non-empty")

    rid = receipt_id or f"urn:uuid:{uuid.uuid4()}"
    if not rid.startswith("urn:uuid:") or not rid[len("urn:uuid:") :].strip():
        raise ValueError("receipt_id must start with 'urn:uuid:'")
    sid = subject_id or f"urn:gap:exec:{request_id}"
    vf = valid_from or _format_rfc3339_utc(int(time.time()))
    _parse_rfc3339(vf)

    clean_actors: list[str] = []
    for actor in actor_chain:
        cleaned = active_redactor.redact_text(str(actor)).strip()
        if not cleaned:
            raise ValueError("actor_chain entry must be non-empty")
        if _contains_email_pattern(cleaned):
            cleaned = pseudonymize_actor("human", cleaned, b"gap.actor.pii")
        clean_actors.append(cleaned)

    norm_branches: list[dict[str, Any]] = []
    for br in branches:
        b_uid = _scrub_receipt_text(str(br.get("branchUid", br.get("branch_uid", ""))), active_redactor)
        b_id = _scrub_receipt_text(str(br.get("branchId", br.get("branch_id", ""))), active_redactor)
        tier = _scrub_receipt_text(str(br.get("trustTier", br.get("trust_tier", ""))), active_redactor)
        op_id = _scrub_receipt_text(str(br.get("operationId", br.get("operation_id", ""))), active_redactor)
        if not (b_uid.strip() and b_id.strip() and tier.strip() and op_id.strip()):
            raise ValueError("branches[] identifiers must be non-empty")
        norm_branches.append(
            {
                "branchUid": b_uid,
                "branchId": b_id,
                "trustTier": tier,
                "specHash": _to_hex64(br.get("specHash", br.get("spec_hash", "")), "specHash"),
                "pinnedDescHash": _to_hex64(
                    br.get("pinnedDescHash", br.get("pinned_desc_hash", "")),
                    "pinnedDescHash",
                ),
                "operationId": op_id,
                "operationDescHash": _to_hex64(
                    br.get("operationDescHash", br.get("operation_desc_hash", "")),
                    "operationDescHash",
                ),
            }
        )
    norm_branches.sort(key=lambda b: (b["branchId"], b["operationId"]))

    norm_approval: dict[str, Any] | None = None
    if approval_proof_ref is not None:
        a_id = _scrub_receipt_text(
            str(approval_proof_ref.get("approvalId", approval_proof_ref.get("approval_id", ""))),
            active_redactor,
        )
        d_by = active_redactor.redact_text(
            str(approval_proof_ref.get("decidedBy", approval_proof_ref.get("decided_by", "")))
        )
        if _contains_email_pattern(d_by):
            d_by = pseudonymize_actor("human", d_by, b"gap.actor.pii")
        if not a_id.strip() or not d_by.strip():
            raise ValueError("approvalProofRef approvalId and decidedBy must be non-empty")
        d_at = str(approval_proof_ref.get("decidedAt", approval_proof_ref.get("decided_at", "")))
        _parse_rfc3339(d_at)
        sig_hash = _to_hex64(
            approval_proof_ref.get(
                "approvalSignatureHash",
                approval_proof_ref.get("approval_signature_hash", ""),
            ),
            "approvalSignatureHash",
        )
        norm_approval = {
            "approvalId": a_id,
            "decidedBy": d_by,
            "decidedAt": d_at,
            "approvalSignatureHash": sig_hash,
        }

    subj: dict[str, Any] = {
        "id": _scrub_receipt_text(sid, active_redactor),
        "auditChainCommitment": _to_hex64(audit_chain_commitment, "auditChainCommitment"),
        "requestId": _scrub_receipt_text(request_id, active_redactor),
        "snapshotGeneration": _to_u64_str(snapshot_generation, "snapshotGeneration"),
        "branchSetHash": _to_hex64(branch_set_hash, "branchSetHash"),
        "planHash": _to_hex64(plan_hash, "planHash"),
        "policyVersionU64": _to_u64_str(policy_version_u64, "policyVersionU64"),
        "policyVersionHex": _to_hex64(policy_version_hex, "policyVersionHex"),
        "decision": decision,
        "actorChain": clean_actors,
        "approvalProofRef": norm_approval,
        "branches": norm_branches,
        "argsHash": _to_hex64(args_hash, "argsHash"),
        "resultHash": _to_hex64(result_hash, "resultHash"),
        "auditSeq": _to_u64_str(audit_seq, "auditSeq"),
        "auditPrevHash": _to_hex64(audit_prev_hash, "auditPrevHash"),
        "auditRecordHash": _to_hex64(audit_record_hash, "auditRecordHash"),
    }

    if taint_summary is not None:
        subj["taintSummary"] = {
            "untrustedInput": bool(
                taint_summary.get("untrustedInput", taint_summary.get("untrusted_input", False))
            ),
            "sensitiveAccess": bool(
                taint_summary.get("sensitiveAccess", taint_summary.get("sensitive_access", False))
            ),
            "sideEffect": bool(
                taint_summary.get("sideEffect", taint_summary.get("side_effect", False))
            ),
        }

    if anchor_proof is not None:
        subj["anchorProof"] = copy.deepcopy(anchor_proof)

    if sub_receipts is not None:
        norm_subs: list[dict[str, Any]] = []
        for sub in sub_receipts:
            peer_id = _scrub_receipt_text(
                str(sub.get("peerNodeId", sub.get("peer_node_id", ""))),
                active_redactor,
            )
            if not peer_id.strip():
                raise ValueError("subReceipts[].peerNodeId must be non-empty")
            norm_subs.append(
                {
                    "peerNodeId": peer_id,
                    "peerSpecHash": _to_hex64(
                        sub.get("peerSpecHash", sub.get("peer_spec_hash", "")),
                        "peerSpecHash",
                    ),
                    "peerResultHash": _to_hex64(
                        sub.get("peerResultHash", sub.get("peer_result_hash", "")),
                        "peerResultHash",
                    ),
                }
            )
        subj["subReceipts"] = norm_subs

    doc = {
        "@context": _default_receipt_context(),
        "id": _scrub_receipt_text(rid, active_redactor),
        "type": [VC_TYPE, GAP_RECEIPT_TYPE],
        "issuer": _scrub_receipt_text(issuer, active_redactor),
        "validFrom": vf,
        "credentialSubject": subj,
    }
    if _contains_forbidden_security_oracle(doc):
        raise ValueError("Receipt violates SEC-023 by containing determining_policies")
    if _contains_unredacted_receipt_content(doc, active_redactor):
        raise ValueError("Receipt contains unredacted secret or PII pattern")
    return doc


def _eddsa_jcs_2022_signing_input(
    unsecured_doc: dict[str, Any],
    proof_options: dict[str, Any],
) -> bytes:
    options_hash = hashlib.sha256(jcs_dumps(proof_options).encode("utf-8")).digest()
    doc_hash = hashlib.sha256(jcs_dumps(unsecured_doc).encode("utf-8")).digest()
    return options_hash + doc_hash


def sign_execution_receipt_eddsa_jcs_2022(
    vc_without_proof: dict[str, Any],
    privkey_bytes: bytes,
    verification_method: str,
    created: str | None = None,
    *,
    proof_purpose: str = ASSERTION_METHOD_PURPOSE,
    include_context_in_proof_options: bool = True,
    redactor: GapRedactor | None = None,
) -> dict[str, Any]:
    """Signs a W3C VC v2.0 `GapExecutionReceipt` with Data Integrity `eddsa-jcs-2022`."""
    active_redactor = redactor or _DEFAULT_REDACTOR
    unsecured = copy.deepcopy(vc_without_proof)
    unsecured.pop("proof", None)

    created_ts = created or _format_rfc3339_utc(int(time.time()))
    _parse_rfc3339(created_ts)
    vm = _scrub_receipt_text(verification_method, active_redactor)
    if not vm.strip():
        raise ValueError("verification_method must be non-empty")

    proof_options: dict[str, Any] = {
        "type": DATA_INTEGRITY_TYPE,
        "cryptosuite": EDDSA_JCS_2022_CRYPTOSUITE,
        "verificationMethod": vm,
        "proofPurpose": proof_purpose,
        "created": created_ts,
    }
    if include_context_in_proof_options and "@context" in unsecured:
        proof_options["@context"] = copy.deepcopy(unsecured["@context"])

    if _contains_forbidden_security_oracle(unsecured) or _contains_forbidden_security_oracle(
        proof_options
    ):
        raise ValueError("Receipt violates SEC-023 by containing determining_policies")
    if _contains_unredacted_receipt_content(
        unsecured, active_redactor
    ) or _contains_unredacted_receipt_content(proof_options, active_redactor):
        raise ValueError("Receipt violates REC-005/SEC-041 by containing raw secret or PII")

    signing_bytes = _eddsa_jcs_2022_signing_input(unsecured, proof_options)
    sig = ed25519_sign(privkey_bytes, signing_bytes)

    proof = dict(proof_options)
    proof.pop("@context", None)
    proof["proofValue"] = multibase_b58_encode(sig)

    signed_vc = copy.deepcopy(unsecured)
    signed_vc["proof"] = proof
    return signed_vc


@dataclass
class ReceiptVerificationResult:
    """Structured result returned by `verify_execution_receipt`."""

    valid: bool
    error: str | None = None
    receipt_id: str | None = None
    request_id: str | None = None
    decision: str | None = None
    snapshot_generation: str | None = None
    policy_version_hex: str | None = None
    policy_version_u64: str | None = None
    audit_seq: str | None = None
    anchor_verified: bool = False
    branches_count: int = 0
    proof_suites: list[str] = field(default_factory=list)
    pqc_present: bool = False
    pqc_verified: bool = False
    receipt: dict[str, Any] | None = field(default=None, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "error": self.error,
            "receipt_id": self.receipt_id,
            "request_id": self.request_id,
            "decision": self.decision,
            "snapshot_generation": self.snapshot_generation,
            "policy_version_hex": self.policy_version_hex,
            "policy_version_u64": self.policy_version_u64,
            "audit_seq": self.audit_seq,
            "anchor_verified": self.anchor_verified,
            "branches_count": self.branches_count,
            "proof_suites": list(self.proof_suites),
            "pqc_present": self.pqc_present,
            "pqc_verified": self.pqc_verified,
        }

    def __getitem__(self, key: str) -> Any:
        if hasattr(self, key):
            return getattr(self, key)
        raise KeyError(key)

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and key in self.to_dict()


def _fail_receipt(
    msg: str,
    *,
    proof_suites: list[str] | None = None,
    pqc_present: bool = False,
) -> ReceiptVerificationResult:
    return ReceiptVerificationResult(
        valid=False,
        error=msg,
        proof_suites=list(proof_suites or ()),
        pqc_present=pqc_present,
        pqc_verified=False,
    )


def verify_execution_receipt(
    vc_or_json: dict[str, Any] | str | bytes,
    pubkey_bytes: bytes,
    *,
    expected_spec_hash: str | None = None,
    expected_policy_version: str | None = None,
    allow_base64url_multibase: bool = False,
    anchor: dict[str, Any] | None = None,
    require_anchor: bool = False,
    pqc_verifier: Callable[[str, bytes, bytes], bool] | None = None,
    require_pqc: bool = False,
    allow_unverified_pqc: bool = False,
) -> ReceiptVerificationResult:
    """Verifies a W3C VC v2.0 `GapExecutionReceipt` (`REC-001`..`REC-011`)."""
    if expected_spec_hash is not None:
        if not isinstance(expected_spec_hash, str):
            return _fail_receipt("expected_spec_hash must be a string")
        if not _HEX64_RE.fullmatch(expected_spec_hash):
            return _fail_receipt("expected_spec_hash must be 64-char lowercase hex")
    if expected_policy_version is not None:
        if not isinstance(expected_policy_version, str):
            return _fail_receipt("expected_policy_version must be a string")
        if not (
            _HEX64_RE.fullmatch(expected_policy_version)
            or (
                _U64_STR_RE.fullmatch(expected_policy_version)
                and int(expected_policy_version) <= _U64_MAX
            )
        ):
            return _fail_receipt(
                "expected_policy_version must be 64-char lowercase hex or canonical u64 string"
            )

    if isinstance(vc_or_json, (str, bytes)):
        try:
            vc = json.loads(vc_or_json)
        except Exception as exc:
            return _fail_receipt(f"Invalid JSON receipt: {exc}")
    else:
        vc = vc_or_json

    if not isinstance(vc, dict):
        return _fail_receipt("Receipt JSON must be an object")
    if _contains_forbidden_security_oracle(vc):
        return _fail_receipt("Receipt violates SEC-023 by containing determining_policies")
    if _contains_unredacted_receipt_content(vc, _DEFAULT_REDACTOR):
        return _fail_receipt("Receipt violates REC-005/SEC-041 by containing raw secret or PII")

    ctx = vc.get("@context")
    if not isinstance(ctx, list) or VC_V2_CONTEXT not in ctx or GAP_RECEIPT_CONTEXT not in ctx:
        return _fail_receipt("Receipt @context must pin credentials/v2 and gap receipt/v1")

    rid = vc.get("id")
    if not isinstance(rid, str) or not rid.startswith("urn:uuid:") or not rid[len("urn:uuid:") :].strip():
        return _fail_receipt("Receipt id must start with 'urn:uuid:'")
    if "issuanceDate" in vc:
        return _fail_receipt("W3C VC v2.0 receipt must use validFrom, not issuanceDate")
    if vc.get("type") != [VC_TYPE, GAP_RECEIPT_TYPE]:
        return _fail_receipt("Receipt type must be ['VerifiableCredential', 'GapExecutionReceipt']")
    issuer = vc.get("issuer")
    if not isinstance(issuer, str) or not issuer.strip():
        return _fail_receipt("Receipt missing non-empty issuer")
    valid_from = vc.get("validFrom")
    if not isinstance(valid_from, str):
        return _fail_receipt("Receipt missing validFrom")
    try:
        _parse_rfc3339(valid_from)
    except ValueError as exc:
        return _fail_receipt(str(exc))

    raw_proof = vc.get("proof")
    if isinstance(raw_proof, dict):
        proof_entries: list[dict[str, Any]] = [raw_proof]
    elif isinstance(raw_proof, list) and raw_proof:
        if not all(isinstance(item, dict) for item in raw_proof):
            return _fail_receipt("Receipt proof array entries must be objects")
        proof_entries = list(raw_proof)
    else:
        return _fail_receipt("Receipt proof must be an object or non-empty array")

    proof_suites: list[str] = []
    ed_entries: list[dict[str, Any]] = []
    pqc_entries: list[tuple[str, dict[str, Any], bytes]] = []

    for item in proof_entries:
        p_type = item.get("type")
        if p_type != DATA_INTEGRITY_TYPE:
            return _fail_receipt(
                f"Unsupported proof type {p_type!r} (expected {DATA_INTEGRITY_TYPE!r})"
            )
        suite = item.get("cryptosuite")
        if not isinstance(suite, str) or suite not in _SUPPORTED_PROOF_SUITES:
            return _fail_receipt(f"Unsupported or unknown proof cryptosuite {suite!r}")
        proof_suites.append(suite)

        if suite == EDDSA_JCS_2022_CRYPTOSUITE:
            if ed_entries:
                return _fail_receipt("Duplicate eddsa-jcs-2022 proof entry in receipt")
            ed_entries.append(item)
            continue

        # Validate PQC proof entry structure and exact signature byte length (`REC-011`).
        if pqc_entries:
            return _fail_receipt(
                "Duplicate PQC proof entry in receipt",
                proof_suites=proof_suites,
                pqc_present=True,
            )
        pqc_created = item.get("created")
        pqc_vm = item.get("verificationMethod")
        pqc_purpose = item.get("proofPurpose")
        pqc_val = item.get("proofValue")
        if (
            pqc_purpose != ASSERTION_METHOD_PURPOSE
            or not isinstance(pqc_created, str)
            or not isinstance(pqc_vm, str)
            or not pqc_vm.strip()
        ):
            return _fail_receipt(
                f"Malformed post-quantum proof entry ({suite}) metadata",
                proof_suites=proof_suites,
                pqc_present=True,
            )
        try:
            _parse_rfc3339(pqc_created)
        except ValueError as exc:
            return _fail_receipt(
                f"Invalid PQC proof created timestamp: {exc}",
                proof_suites=proof_suites,
                pqc_present=True,
            )
        if not isinstance(pqc_val, str) or len(pqc_val) < 2 or len(pqc_val) > MAX_MLDSA65_PROOF_VALUE_CHARS:
            return _fail_receipt(
                f"Invalid PQC proofValue length for {suite}",
                proof_suites=proof_suites,
                pqc_present=True,
            )
        try:
            if pqc_val.startswith("z"):
                pqc_sig = multibase_b58_decode(pqc_val)
            elif pqc_val.startswith("u"):
                pqc_sig = base64url_decode(pqc_val[1:])
            else:
                return _fail_receipt(
                    "Unsupported PQC multibase proofValue prefix (expected 'u' or 'z')",
                    proof_suites=proof_suites,
                    pqc_present=True,
                )
        except ValueError as exc:
            return _fail_receipt(
                f"Invalid PQC proofValue encoding: {exc}",
                proof_suites=proof_suites,
                pqc_present=True,
            )
        expected_pqc_len = _PQC_SIG_LENS[suite]
        if len(pqc_sig) != expected_pqc_len:
            return _fail_receipt(
                f"{suite} proofValue must decode to {expected_pqc_len} bytes, got {len(pqc_sig)}",
                proof_suites=proof_suites,
                pqc_present=True,
            )
        pqc_entries.append((suite, item, pqc_sig))

    pqc_present = bool(pqc_entries)
    if not ed_entries:
        return _fail_receipt(
            "Receipt proof missing eddsa-jcs-2022 proof",
            proof_suites=proof_suites,
            pqc_present=pqc_present,
        )
    proof = ed_entries[0]

    if proof.get("proofPurpose") != ASSERTION_METHOD_PURPOSE:
        return _fail_receipt(
            "Receipt proof must be DataIntegrityProof / eddsa-jcs-2022 / assertionMethod",
            proof_suites=proof_suites,
            pqc_present=pqc_present,
        )
    created = proof.get("created")
    vm = proof.get("verificationMethod")
    proof_value = proof.get("proofValue")
    if not isinstance(created, str) or not isinstance(vm, str) or not vm.strip():
        return _fail_receipt("Receipt proof missing created or verificationMethod")
    try:
        _parse_rfc3339(created)
    except ValueError as exc:
        return _fail_receipt(str(exc))
    if not isinstance(proof_value, str) or len(proof_value) < 2 or len(proof_value) > 128:
        return _fail_receipt("Invalid proofValue length")

    try:
        if proof_value.startswith("z"):
            sig = multibase_b58_decode(proof_value)
        elif allow_base64url_multibase and proof_value.startswith("u"):
            sig = base64url_decode(proof_value[1:])
        else:
            return _fail_receipt("Unsupported or invalid multibase proofValue prefix")
    except ValueError as exc:
        return _fail_receipt(f"Invalid proofValue encoding: {exc}")

    if len(sig) != 64:
        return _fail_receipt("proofValue signature must decode to 64 bytes")

    unsecured = copy.deepcopy(vc)
    unsecured.pop("proof", None)
    proof_options = copy.deepcopy(proof)
    proof_options.pop("proofValue", None)
    if "@context" in unsecured and "@context" not in proof_options:
        proof_options["@context"] = copy.deepcopy(unsecured["@context"])

    try:
        signing_bytes = _eddsa_jcs_2022_signing_input(unsecured, proof_options)
    except (ValueError, TypeError) as exc:
        return _fail_receipt(f"JCS canonicalization failed: {exc}")

    if not ed25519_verify(pubkey_bytes, signing_bytes, sig):
        return _fail_receipt(
            "eddsa-jcs-2022 Ed25519 signature verification failed",
            proof_suites=proof_suites,
            pqc_present=pqc_present,
        )

    pqc_verified = False
    if pqc_present:
        pqc_suite, pqc_item, pqc_sig = pqc_entries[0]
        pqc_opts = copy.deepcopy(pqc_item)
        pqc_opts.pop("proofValue", None)
        if "@context" in unsecured and "@context" not in pqc_opts:
            pqc_opts["@context"] = copy.deepcopy(unsecured["@context"])
        try:
            pqc_signing_bytes = _eddsa_jcs_2022_signing_input(unsecured, pqc_opts)
        except (ValueError, TypeError) as exc:
            return _fail_receipt(
                f"PQC JCS canonicalization failed: {exc}",
                proof_suites=proof_suites,
                pqc_present=True,
            )
        if pqc_verifier is not None:
            try:
                ok_pqc = bool(pqc_verifier(pqc_suite, pqc_signing_bytes, pqc_sig))
            except Exception as exc:
                return _fail_receipt(
                    f"PQC verifier callback raised error: {exc}",
                    proof_suites=proof_suites,
                    pqc_present=True,
                )
            if not ok_pqc:
                return _fail_receipt(
                    f"PQC signature verification failed ({pqc_suite})",
                    proof_suites=proof_suites,
                    pqc_present=True,
                )
            pqc_verified = True
        elif not allow_unverified_pqc:
            return _fail_receipt(
                f"PQC proof ({pqc_suite}) present but no pqc_verifier was provided",
                proof_suites=proof_suites,
                pqc_present=True,
            )

    if require_pqc and not pqc_verified:
        return _fail_receipt(
            "require_pqc failed: receipt has no cryptographically verified PQC proof",
            proof_suites=proof_suites,
            pqc_present=pqc_present,
        )

    subj = vc.get("credentialSubject")
    if not isinstance(subj, dict):
        return _fail_receipt("Receipt missing credentialSubject object")

    for req_str in ("id", "requestId"):
        val = subj.get(req_str)
        if not isinstance(val, str) or not val.strip():
            return _fail_receipt(f"credentialSubject missing/empty {req_str}")

    for hex_field in (
        "auditChainCommitment",
        "branchSetHash",
        "planHash",
        "policyVersionHex",
        "argsHash",
        "resultHash",
        "auditPrevHash",
        "auditRecordHash",
    ):
        val = subj.get(hex_field)
        if not isinstance(val, str) or not _HEX64_RE.fullmatch(val):
            return _fail_receipt(f"credentialSubject.{hex_field} must be 64-char lowercase hex")

    for u64_field in ("snapshotGeneration", "policyVersionU64", "auditSeq"):
        val = subj.get(u64_field)
        if not isinstance(val, str) or not _U64_STR_RE.fullmatch(val) or int(val) > _U64_MAX:
            return _fail_receipt(
                f"credentialSubject.{u64_field} must be canonical base-10 u64 string"
            )

    decision = subj.get("decision")
    if decision not in ("ALLOW", "PARTIAL_ALLOW", "DENY"):
        return _fail_receipt("Invalid credentialSubject.decision")

    actor_chain = subj.get("actorChain")
    if not isinstance(actor_chain, list) or not actor_chain:
        return _fail_receipt("credentialSubject.actorChain must be non-empty list")
    for actor in actor_chain:
        if not isinstance(actor, str) or not actor.strip() or _contains_email_pattern(actor):
            return _fail_receipt("actorChain contains empty or plaintext email entry")

    appr = subj.get("approvalProofRef")
    if appr is not None:
        if not isinstance(appr, dict):
            return _fail_receipt("approvalProofRef must be object or null")
        for f in ("approvalId", "decidedBy", "decidedAt", "approvalSignatureHash"):
            if not isinstance(appr.get(f), str) or not appr[f].strip():
                return _fail_receipt(f"approvalProofRef missing {f}")
        if _contains_email_pattern(appr["decidedBy"]):
            return _fail_receipt("approvalProofRef.decidedBy must not contain email PII")
        try:
            _parse_rfc3339(appr["decidedAt"])
        except ValueError as exc:
            return _fail_receipt(str(exc))
        if not _HEX64_RE.fullmatch(appr["approvalSignatureHash"]):
            return _fail_receipt("approvalSignatureHash must be 64-char lowercase hex")

    branches = subj.get("branches")
    if not isinstance(branches, list) or not branches:
        return _fail_receipt("credentialSubject.branches must be non-empty list")
    prev_sort_key: tuple[str, str] | None = None
    for br in branches:
        if not isinstance(br, dict):
            return _fail_receipt("branches[] elements must be objects")
        for f in ("branchUid", "branchId", "trustTier", "operationId"):
            if not isinstance(br.get(f), str) or not br[f].strip():
                return _fail_receipt(f"branches[] missing/empty {f}")
        for hf in ("specHash", "pinnedDescHash", "operationDescHash"):
            if not isinstance(br.get(hf), str) or not _HEX64_RE.fullmatch(br[hf]):
                return _fail_receipt(f"branches[].{hf} must be 64-char lowercase hex")
        cur_sort_key = (br["branchId"], br["operationId"])
        if prev_sort_key is not None and prev_sort_key > cur_sort_key:
            return _fail_receipt(
                "branches[] must be sorted deterministically by (branchId, operationId)"
            )
        prev_sort_key = cur_sort_key

    taint = subj.get("taintSummary")
    if taint is not None:
        if not isinstance(taint, dict):
            return _fail_receipt("taintSummary must be an object or null")
        for tf in ("untrustedInput", "sensitiveAccess", "sideEffect"):
            if not isinstance(taint.get(tf), bool):
                return _fail_receipt(f"taintSummary.{tf} must be bool")

    sub_receipts = subj.get("subReceipts")
    if sub_receipts is not None:
        if not isinstance(sub_receipts, list):
            return _fail_receipt("subReceipts must be an array")
        for sub in sub_receipts:
            if not isinstance(sub, dict):
                return _fail_receipt("subReceipts[] entries must be objects")
            pid = sub.get("peerNodeId")
            if not isinstance(pid, str) or not pid.strip():
                return _fail_receipt("subReceipts[] missing/empty peerNodeId")
            for shf in ("peerSpecHash", "peerResultHash"):
                if not isinstance(sub.get(shf), str) or not _HEX64_RE.fullmatch(sub[shf]):
                    return _fail_receipt(f"subReceipts[].{shf} must be 64-char lowercase hex")

    if expected_spec_hash is not None and not any(
        b["specHash"] == expected_spec_hash for b in branches
    ):
        return _fail_receipt("Receipt branches do not match expected_spec_hash")
    if (
        expected_policy_version is not None
        and subj["policyVersionHex"] != expected_policy_version
        and subj["policyVersionU64"] != expected_policy_version
    ):
        return _fail_receipt("Receipt policyVersion does not match expected_policy_version")

    anchor_proof = subj.get("anchorProof")
    if require_anchor and (anchor is None or anchor_proof is None):
        return _fail_receipt("require_anchor failed because anchor or anchorProof is missing")

    anchor_verified = False
    if anchor is not None:
        if not verify_audit_anchor_v2(anchor, pubkey_bytes):
            return _fail_receipt("External AuditAnchor v2 signature verification failed")
        if anchor_proof is None:
            return _fail_receipt("External anchor provided but receipt has no anchorProof")
        if not isinstance(anchor_proof, dict):
            return _fail_receipt("anchorProof must be an object")
        ext_body = _normalize_anchor_v2_body(anchor)
        emb_body = _normalize_anchor_v2_body(anchor_proof.get("anchor", {}))
        if ext_body != emb_body:
            return _fail_receipt("Receipt anchorProof.anchor does not match external anchor")

    if anchor_proof is not None:
        if not _verify_embedded_anchor_proof(
            anchor_proof,
            subj["auditChainCommitment"],
            int(subj["auditSeq"]),
            subj["auditRecordHash"],
            pubkey_bytes,
        ):
            return _fail_receipt("Embedded anchorProof verification failed")
        anchor_verified = True

    return ReceiptVerificationResult(
        valid=True,
        error=None,
        receipt_id=rid,
        request_id=subj["requestId"],
        decision=decision,
        snapshot_generation=subj["snapshotGeneration"],
        policy_version_hex=subj["policyVersionHex"],
        policy_version_u64=subj["policyVersionU64"],
        audit_seq=subj["auditSeq"],
        anchor_verified=anchor_verified,
        branches_count=len(branches),
        proof_suites=proof_suites,
        pqc_present=pqc_present,
        pqc_verified=pqc_verified,
        receipt=vc,
    )


# ---------------------------------------------------------------------------
# AuditAnchor v2 & MerkleInclusionProof (`REC-004`, `REC-008`)
# ---------------------------------------------------------------------------


def _normalize_anchor_v2_body(anchor: dict[str, Any]) -> dict[str, Any]:
    def _pick(*keys: str, default: Any = None) -> Any:
        for k in keys:
            if k in anchor:
                return anchor[k]
        return default

    anchored_at = _pick("anchored_at", "anchoredAt")
    chain_commitment = _pick("chain_commitment", "chainCommitment")
    chain_id = _pick("chain_id", "chainId", default=None)
    epoch_merkle_root_hex = _pick("epoch_merkle_root_hex", "epochMerkleRootHex")
    epoch_start_seq = _pick("epoch_start_seq", "epochStartSeq")
    head_hash_hex = _pick("head_hash_hex", "headHashHex")
    head_seq = _pick("head_seq", "headSeq")
    key_id = _pick("key_id", "keyId")

    if not isinstance(anchored_at, str) or not anchored_at:
        raise ValueError("AuditAnchor v2 missing/invalid anchored_at")
    _parse_rfc3339(anchored_at)
    if not isinstance(key_id, str) or not key_id.strip():
        raise ValueError("AuditAnchor v2 missing/invalid key_id")

    for hex_field, val in (
        ("chain_commitment", chain_commitment),
        ("epoch_merkle_root_hex", epoch_merkle_root_hex),
        ("head_hash_hex", head_hash_hex),
    ):
        if not isinstance(val, str) or not _HEX64_RE.fullmatch(val):
            raise ValueError(f"AuditAnchor v2 {hex_field} must be 64-char lowercase hex")

    for u64_field, val in (
        ("epoch_start_seq", epoch_start_seq),
        ("head_seq", head_seq),
    ):
        if not isinstance(val, str) or not _U64_STR_RE.fullmatch(val) or int(val) > _U64_MAX:
            raise ValueError(f"AuditAnchor v2 {u64_field} must be canonical base-10 u64 string")

    if int(epoch_start_seq) > int(head_seq):
        raise ValueError("AuditAnchor v2 epoch_start_seq cannot exceed head_seq")
    if chain_id is not None and not isinstance(chain_id, str):
        raise ValueError("AuditAnchor v2 chain_id must be string or null")

    return {
        "anchored_at": anchored_at,
        "chain_commitment": chain_commitment,
        "chain_id": chain_id,
        "epoch_merkle_root_hex": epoch_merkle_root_hex,
        "epoch_start_seq": epoch_start_seq,
        "head_hash_hex": head_hash_hex,
        "head_seq": head_seq,
        "key_id": key_id,
    }


def sign_audit_anchor_v2(
    anchor_body: dict[str, Any],
    privkey_bytes: bytes,
    *,
    camel_case: bool = False,
) -> dict[str, Any]:
    """Signs an `AuditAnchor` v2 checkpoint using `"gap.audit.anchor.v2:" || JCS(body)`."""
    canonical_body = _normalize_anchor_v2_body(anchor_body)
    payload = ANCHOR_V2_DOMAIN_SEPARATOR + jcs_dumps(canonical_body).encode("utf-8")
    sig_b64 = base64.b64encode(ed25519_sign(privkey_bytes, payload)).decode("ascii")

    if camel_case:
        return {
            "anchoredAt": canonical_body["anchored_at"],
            "chainCommitment": canonical_body["chain_commitment"],
            "chainId": canonical_body["chain_id"],
            "epochMerkleRootHex": canonical_body["epoch_merkle_root_hex"],
            "epochStartSeq": canonical_body["epoch_start_seq"],
            "headHashHex": canonical_body["head_hash_hex"],
            "headSeq": canonical_body["head_seq"],
            "keyId": canonical_body["key_id"],
            "anchorSignatureB64": sig_b64,
        }
    out = dict(canonical_body)
    out["signature_b64"] = sig_b64
    return out


def verify_audit_anchor_v2(anchor: dict[str, Any], pubkey_bytes: bytes) -> bool:
    """Verifies an `AuditAnchor` v2 Ed25519 signature and canonical field formats."""
    if not isinstance(anchor, dict):
        return False
    sig_str = (
        anchor.get("anchorSignatureB64")
        or anchor.get("signature_b64")
        or anchor.get("signature")
    )
    if not isinstance(sig_str, str) or not sig_str:
        return False
    try:
        canonical_body = _normalize_anchor_v2_body(anchor)
        payload = ANCHOR_V2_DOMAIN_SEPARATOR + jcs_dumps(canonical_body).encode("utf-8")
        try:
            sig = base64.b64decode(sig_str, validate=True)
        except Exception:
            sig = base64url_decode(sig_str)
        if len(sig) != 64:
            return False
        return ed25519_verify(pubkey_bytes, payload, sig)
    except (ValueError, TypeError):
        return False


def build_merkle_tree_and_proof(
    leaf_hashes_hex: list[str],
    leaf_index: int,
) -> tuple[str, list[str]]:
    """Computes the BLAKE3 binary Merkle root and flat hex sibling proof matching `anchor.rs`."""
    if not leaf_hashes_hex:
        raise ValueError("Merkle tree requires at least 1 leaf")
    if leaf_index < 0 or leaf_index >= len(leaf_hashes_hex):
        raise IndexError(f"leaf_index {leaf_index} out of range [0, {len(leaf_hashes_hex)})")
    for h in leaf_hashes_hex:
        if not isinstance(h, str) or not _HEX64_RE.fullmatch(h):
            raise ValueError(f"Invalid leaf hash hex: {h!r}")

    level = [bytes.fromhex(h) for h in leaf_hashes_hex]
    idx = leaf_index
    proof: list[str] = []

    while len(level) > 1:
        next_level: list[bytes] = []
        for pos in range(0, len(level), 2):
            if pos + 1 < len(level):
                left = level[pos]
                right = level[pos + 1]
                parent = blake3_hash(left + right)
                next_level.append(parent)
                if idx == pos:
                    proof.append(right.hex())
                    idx = len(next_level) - 1
                elif idx == pos + 1:
                    proof.append(left.hex())
                    idx = len(next_level) - 1
            else:
                next_level.append(level[pos])
                if idx == pos:
                    idx = len(next_level) - 1
        level = next_level

    return level[0].hex(), proof


def _expected_merkle_directions(leaf_index: int, tree_size: int) -> list[str]:
    if tree_size < 1 or leaf_index < 0 or leaf_index >= tree_size:
        raise ValueError(f"Invalid leaf_index={leaf_index} for tree_size={tree_size}")
    dirs: list[str] = []
    idx = leaf_index
    n = tree_size
    while n > 1:
        if idx == n - 1 and (n % 2 == 1):
            pass
        elif idx % 2 == 0:
            dirs.append("right")
        else:
            dirs.append("left")
        idx //= 2
        n = (n + 1) // 2
    return dirs


def verify_merkle_inclusion(
    leaf_hex: str,
    audit_seq: int,
    epoch_start_seq: int,
    root_hex: str,
    proof: list[dict[str, str]] | list[str],
    *,
    head_seq: int | None = None,
    leaf_index: int | None = None,
) -> bool:
    """Verifies a BLAKE3 `MerkleInclusionProof` against `root_hex`."""
    if not (isinstance(leaf_hex, str) and isinstance(root_hex, str)):
        return False
    if not (_HEX64_RE.fullmatch(leaf_hex) and _HEX64_RE.fullmatch(root_hex)):
        return False
    if isinstance(audit_seq, bool) or isinstance(epoch_start_seq, bool):
        return False
    if audit_seq < 0 or epoch_start_seq < 0 or audit_seq < epoch_start_seq:
        return False
    if head_seq is not None:
        if isinstance(head_seq, bool) or head_seq < epoch_start_seq or audit_seq > head_seq:
            return False

    expected_idx = audit_seq - epoch_start_seq
    if leaf_index is not None:
        if isinstance(leaf_index, bool) or leaf_index != expected_idx:
            return False
    if not isinstance(proof, list):
        return False

    expected_dirs: list[str] | None = None
    if head_seq is not None:
        tree_size = head_seq - epoch_start_seq + 1
        expected_dirs = _expected_merkle_directions(expected_idx, tree_size)
        if len(proof) != len(expected_dirs):
            return False

    current = bytes.fromhex(leaf_hex)
    if all(isinstance(step, str) for step in proof):
        if expected_dirs is None:
            return False
        for sibling_hex, position in zip(proof, expected_dirs, strict=True):
            if not _HEX64_RE.fullmatch(sibling_hex):
                return False
            sibling = bytes.fromhex(sibling_hex)
            if position == "left":
                current = blake3_hash(sibling + current)
            else:
                current = blake3_hash(current + sibling)
        return hmac.compare_digest(current.hex(), root_hex)

    if not all(isinstance(step, dict) for step in proof):
        return False

    for step_idx, step in enumerate(proof):
        assert isinstance(step, dict)
        position = step.get("position")
        sibling_hex = step.get("hash")
        if position not in ("left", "right"):
            return False
        if expected_dirs is not None and position != expected_dirs[step_idx]:
            return False
        if not isinstance(sibling_hex, str) or not _HEX64_RE.fullmatch(sibling_hex):
            return False
        sibling = bytes.fromhex(sibling_hex)
        if position == "left":
            current = blake3_hash(sibling + current)
        else:
            current = blake3_hash(current + sibling)

    return hmac.compare_digest(current.hex(), root_hex)


def _verify_embedded_anchor_proof(
    ap: Any,
    audit_chain_commitment: str,
    audit_seq: int,
    audit_record_hash: str,
    pubkey_bytes: bytes,
) -> bool:
    if not isinstance(ap, dict):
        return False
    if ap.get("anchorFormat") != ANCHOR_V2_FORMAT:
        return False
    anchor = ap.get("anchor")
    inclusion = ap.get("inclusion")
    if not isinstance(anchor, dict) or not isinstance(inclusion, dict):
        return False
    if not verify_audit_anchor_v2(anchor, pubkey_bytes):
        return False
    try:
        norm = _normalize_anchor_v2_body(anchor)
    except ValueError:
        return False
    if not hmac.compare_digest(norm["chain_commitment"], audit_chain_commitment):
        return False
    leaf_index = inclusion.get("leafIndex")
    sibling_hashes = inclusion.get("siblingHashes")
    if not isinstance(leaf_index, int) or isinstance(leaf_index, bool):
        return False
    if not isinstance(sibling_hashes, list):
        return False
    return verify_merkle_inclusion(
        audit_record_hash,
        audit_seq,
        int(norm["epoch_start_seq"]),
        norm["epoch_merkle_root_hex"],
        sibling_hashes,
        head_seq=int(norm["head_seq"]),
        leaf_index=leaf_index,
    )


# ---------------------------------------------------------------------------
# ApprovalProof (`gap-approval-v1` & `gap-approval-v2`, `NGC-032`, `INV-09`)
# ---------------------------------------------------------------------------

APPROVAL_PROOF_DOMAIN_V2 = b"gap-approval-v2"
APPROVAL_CLOCK_SKEW_TOLERANCE_MS = 60_000
DEFAULT_MAX_APPROVAL_TTL_MS = 24 * 60 * 60 * 1_000
MAX_APPROVAL_REPLAY_ENTRIES = 65_536


def _push_len_prefixed(buf: bytearray, data: bytes) -> None:
    buf.extend(struct.pack("<I", len(data)))
    buf.extend(data)


def _validate_approval_field(val: Any, name: str) -> str:
    if not isinstance(val, str) or not val or "\x00" in val:
        raise ValueError(
            f"approval proof field `{name}` must be non-empty and contain no NUL bytes"
        )
    return val


def _approval_proof_signing_bytes_v2(
    tenant_id: str,
    target_branch: str,
    approval_id: str,
    decided_by: str,
    secs: int,
    nanos: int,
    operation: str,
    args_hash: bytes,
    idempotency_key: str,
) -> bytes:
    buf = bytearray()
    _push_len_prefixed(buf, APPROVAL_PROOF_DOMAIN_V2)
    _push_len_prefixed(buf, tenant_id.encode("utf-8"))
    _push_len_prefixed(buf, target_branch.encode("utf-8"))
    _push_len_prefixed(buf, approval_id.encode("utf-8"))
    _push_len_prefixed(buf, decided_by.encode("utf-8"))
    buf.extend(struct.pack("<qi", secs, nanos))
    _push_len_prefixed(buf, operation.encode("utf-8"))
    _push_len_prefixed(buf, args_hash.hex().encode("ascii"))
    _push_len_prefixed(buf, idempotency_key.encode("utf-8"))
    return bytes(buf)


def _approval_proof_signing_bytes(
    approval_id: str,
    decided_by: str,
    secs: int,
    nanos: int,
    operation: str,
    args_hash: bytes,
    idempotency_key: str,
) -> bytes:
    return (
        APPROVAL_PROOF_DOMAIN
        + b"\x00"
        + approval_id.encode("utf-8")
        + b"\x00"
        + decided_by.encode("utf-8")
        + b"\x00"
        + struct.pack("<qi", secs, nanos)
        + b"\x00"
        + operation.encode("utf-8")
        + b"\x00"
        + args_hash.hex().encode("ascii")
        + b"\x00"
        + idempotency_key.encode("utf-8")
    )


class ApprovalReplayGuard:
    """Thread-safe bounded anti-replay guard for `gap-approval-v1` & `v2` proofs (`NGC-032`)."""

    def __init__(self, max_entries: int = MAX_APPROVAL_REPLAY_ENTRIES) -> None:
        if type(max_entries) is not int or max_entries < 1:
            raise ValueError("max_entries must be a positive integer")
        self._max_entries = max_entries
        self._lock = threading.Lock()
        self._seen: OrderedDict[str, tuple[str, str, str]] = OrderedDict()
        self._seen_tenant: OrderedDict[tuple[str, str], tuple[str, str, str]] = OrderedDict()

    def consume_once(
        self,
        approval_id: str,
        idempotency_key: str,
        *,
        operation: str = "",
        args_hash_hex: str = "",
    ) -> bool:
        """Records `(operation, args_hash_hex, idempotency_key)` for `approval_id`; rejects mismatched replay."""
        if (
            not isinstance(approval_id, str)
            or not approval_id.strip()
            or "\x00" in approval_id
            or not isinstance(idempotency_key, str)
            or not idempotency_key.strip()
            or "\x00" in idempotency_key
        ):
            return False
        op_str = operation if isinstance(operation, str) else str(operation)
        hash_str = args_hash_hex if isinstance(args_hash_hex, str) else str(args_hash_hex)
        binding = (op_str, hash_str, idempotency_key)
        with self._lock:
            prev = self._seen.get(approval_id)
            if prev is not None:
                if prev != binding:
                    return False
                self._seen.move_to_end(approval_id)
                return True
            self._seen[approval_id] = binding
            while len(self._seen) > self._max_entries:
                self._seen.popitem(last=False)
            return True

    def consume_once_for_tenant(
        self,
        tenant_id: str,
        approval_id: str,
        idempotency_key: str,
        *,
        operation: str = "",
        args_hash_hex: str = "",
    ) -> bool:
        """Strictly single-use tenant-scoped replay guard keyed by `(tenant_id, approval_id)` (`gap-approval-v2`)."""
        if (
            not isinstance(tenant_id, str)
            or not tenant_id.strip()
            or "\x00" in tenant_id
            or not isinstance(approval_id, str)
            or not approval_id.strip()
            or "\x00" in approval_id
            or not isinstance(idempotency_key, str)
            or not idempotency_key.strip()
            or "\x00" in idempotency_key
        ):
            return False
        op_str = operation if isinstance(operation, str) else str(operation)
        hash_str = args_hash_hex if isinstance(args_hash_hex, str) else str(args_hash_hex)
        key = (tenant_id, approval_id)
        binding = (op_str, hash_str, idempotency_key)
        with self._lock:
            if key in self._seen_tenant:
                return False
            self._seen_tenant[key] = binding
            while len(self._seen_tenant) > self._max_entries:
                self._seen_tenant.popitem(last=False)
            return True


def _parse_decided_at(decided_at: Any) -> tuple[int, int]:
    if isinstance(decided_at, dict):
        raw_secs = decided_at.get("seconds", 0)
        raw_nanos = decided_at.get("nanos", 0)
        if type(raw_secs) is not int or type(raw_nanos) is not int:
            raise ValueError("Timestamp seconds/nanos must be integers")
        if raw_secs < -62135596800 or raw_secs > 253402300799:
            raise ValueError("Timestamp seconds out of range")
        if raw_nanos < 0 or raw_nanos >= 1_000_000_000:
            raise ValueError("Timestamp nanos out of range")
        return raw_secs, raw_nanos
    if isinstance(decided_at, str):
        return _parse_rfc3339(decided_at)
    raise ValueError("decided_at must be an RFC 3339 string or {seconds, nanos} dict")


def sign_approval_proof_v2(
    privkey_bytes: bytes,
    tenant_id: str,
    target_branch: str,
    approval_id: str,
    decided_by: str,
    operation: str,
    args: Any,
    idempotency_key: str,
    *,
    decided_at_secs: int | None = None,
    decided_at_nanos: int = 0,
) -> dict[str, Any]:
    """Signs a domain-separated `gap-approval-v2` proof bound to `(tenant_id, target_branch)`."""
    tenant_id = _validate_approval_field(tenant_id, "tenant_id")
    target_branch = _validate_approval_field(target_branch, "target_branch")
    approval_id = _validate_approval_field(approval_id, "approval_id")
    decided_by = _validate_approval_field(decided_by, "decided_by")
    operation = _validate_approval_field(operation, "operation")
    idempotency_key = _validate_approval_field(idempotency_key, "idempotency_key")
    secs = int(time.time()) if decided_at_secs is None else decided_at_secs
    if type(secs) is not int or secs < -62135596800 or secs > 253402300799:
        raise ValueError("decided_at_secs out of range")
    if type(decided_at_nanos) is not int or decided_at_nanos < 0 or decided_at_nanos >= 1_000_000_000:
        raise ValueError("decided_at_nanos out of range")
    args_hash = canonical_args_hash(operation, args)
    msg = _approval_proof_signing_bytes_v2(
        tenant_id,
        target_branch,
        approval_id,
        decided_by,
        secs,
        decided_at_nanos,
        operation,
        args_hash,
        idempotency_key,
    )
    sig = ed25519_sign(privkey_bytes, msg)
    return {
        "approval_id": approval_id,
        "decided_by": decided_by,
        "decided_at": _format_rfc3339_utc(secs, decided_at_nanos),
        "signature": base64url_encode(sig),
        "version": "v2",
        "domain": "gap-approval-v2",
        "tenant_id": tenant_id,
        "target_branch": target_branch,
    }


def verify_approval_proof_v2(
    proof: dict[str, Any],
    pubkey_bytes: bytes,
    expected_tenant_id: str,
    expected_target_branch: str,
    expected_operation: str,
    expected_args: Any,
    expected_idempotency_key: str,
    *,
    now_ms: int | None = None,
    max_approval_ttl_ms: int = DEFAULT_MAX_APPROVAL_TTL_MS,
    replay_guard: ApprovalReplayGuard | None = None,
) -> bool:
    """Verifies a `gap-approval-v2` proof with tenant, branch, TTL, and anti-replay binding."""
    if not isinstance(proof, dict):
        return False
    if type(max_approval_ttl_ms) is not int or max_approval_ttl_ms <= 0:
        return False
    try:
        tenant_id = _validate_approval_field(expected_tenant_id, "tenant_id")
        target_branch = _validate_approval_field(expected_target_branch, "target_branch")
        operation = _validate_approval_field(expected_operation, "operation")
        idempotency_key = _validate_approval_field(expected_idempotency_key, "idempotency_key")
        approval_id = _validate_approval_field(
            proof.get("approvalId") if "approvalId" in proof else proof.get("approval_id"),
            "approval_id",
        )
        decided_by = _validate_approval_field(
            proof.get("decidedBy") if "decidedBy" in proof else proof.get("decided_by"),
            "decided_by",
        )
        decided_at = proof.get("decidedAt") if "decidedAt" in proof else proof.get("decided_at")
        sig_b64 = proof.get("signature")
        if decided_at is None or not isinstance(sig_b64, str) or not sig_b64:
            return False
        secs, nanos = _parse_decided_at(decided_at)
        if not (0 <= nanos < 1_000_000_000):
            return False
        decided_ms = secs * 1_000 + (nanos // 1_000_000)
        eff_now_ms = int(time.time() * 1_000) if now_ms is None else int(now_ms)
        if decided_ms > eff_now_ms + APPROVAL_CLOCK_SKEW_TOLERANCE_MS:
            return False
        if eff_now_ms - decided_ms > max_approval_ttl_ms:
            return False
        sig = base64url_decode(sig_b64)
        if len(sig) != 64:
            return False
        args_hash = canonical_args_hash(operation, expected_args)
        msg = _approval_proof_signing_bytes_v2(
            tenant_id,
            target_branch,
            approval_id,
            decided_by,
            secs,
            nanos,
            operation,
            args_hash,
            idempotency_key,
        )
        if not ed25519_verify(pubkey_bytes, msg, sig):
            return False
        if replay_guard is not None:
            return replay_guard.consume_once_for_tenant(
                tenant_id,
                approval_id,
                idempotency_key,
                operation=operation,
                args_hash_hex=args_hash.hex(),
            )
        return True
    except (ValueError, TypeError):
        return False


def sign_approval_proof(
    privkey_bytes: bytes,
    approval_id: str,
    decided_by: str,
    operation: str,
    args: Any,
    idempotency_key: str,
    *,
    decided_at_secs: int | None = None,
    decided_at_nanos: int = 0,
) -> dict[str, Any]:
    """Signs a legacy NGC `ApprovalProof` using the `gap-approval-v1` domain separator."""
    approval_id = _validate_approval_field(approval_id, "approval_id")
    decided_by = _validate_approval_field(decided_by, "decided_by")
    operation = _validate_approval_field(operation, "operation")
    idempotency_key = _validate_approval_field(idempotency_key, "idempotency_key")
    secs = int(time.time()) if decided_at_secs is None else decided_at_secs
    if type(secs) is not int or secs < -62135596800 or secs > 253402300799:
        raise ValueError("decided_at_secs out of range")
    if type(decided_at_nanos) is not int or decided_at_nanos < 0 or decided_at_nanos >= 1_000_000_000:
        raise ValueError("decided_at_nanos out of range")
    args_hash = canonical_args_hash(operation, args)
    msg = _approval_proof_signing_bytes(
        approval_id,
        decided_by,
        secs,
        decided_at_nanos,
        operation,
        args_hash,
        idempotency_key,
    )
    sig = ed25519_sign(privkey_bytes, msg)
    return {
        "approval_id": approval_id,
        "decided_by": decided_by,
        "decided_at": _format_rfc3339_utc(secs, decided_at_nanos),
        "signature": base64url_encode(sig),
    }


def verify_approval_proof(
    proof: dict[str, Any],
    pubkey_bytes: bytes,
    expected_operation: str,
    expected_args: Any,
    expected_idempotency_key: str,
    replay_guard: ApprovalReplayGuard | None = None,
) -> bool:
    """Verifies a legacy `gap-approval-v1` `ApprovalProof` against `(operation, args, idempotency_key)`."""
    if not isinstance(proof, dict):
        return False
    try:
        expected_operation = _validate_approval_field(expected_operation, "operation")
        expected_idempotency_key = _validate_approval_field(
            expected_idempotency_key, "idempotency_key"
        )
        approval_id = _validate_approval_field(
            proof.get("approvalId") if "approvalId" in proof else proof.get("approval_id"),
            "approval_id",
        )
        decided_by = _validate_approval_field(
            proof.get("decidedBy") if "decidedBy" in proof else proof.get("decided_by"),
            "decided_by",
        )
    except ValueError:
        return False
    decided_at = (
        proof.get("decidedAt") if "decidedAt" in proof else proof.get("decided_at")
    )
    sig_b64 = proof.get("signature")
    if decided_at is None or not isinstance(sig_b64, str) or not sig_b64:
        return False

    try:
        secs, nanos = _parse_decided_at(decided_at)
        sig = base64url_decode(sig_b64)
        if len(sig) != 64:
            return False
        args_hash = canonical_args_hash(expected_operation, expected_args)
        msg = _approval_proof_signing_bytes(
            approval_id,
            decided_by,
            secs,
            nanos,
            expected_operation,
            args_hash,
            expected_idempotency_key,
        )
        if not ed25519_verify(pubkey_bytes, msg, sig):
            return False
        if replay_guard is not None:
            return replay_guard.consume_once(
                approval_id,
                expected_idempotency_key,
                operation=expected_operation,
                args_hash_hex=args_hash.hex(),
            )
        return True
    except (ValueError, TypeError):
        return False


# ---------------------------------------------------------------------------
# GAP v1.2.6 Helpers: SHA-256 Persisted Ops, Hybrid PQC Inspection, EdDSA JWT
# ---------------------------------------------------------------------------

verify_receipt = verify_execution_receipt


def inspect_receipt_proofs(vc_or_json: dict[str, Any] | str | bytes) -> dict[str, Any]:
    """Inspects `proof` / `proof[]` suites (`REC-011`) on a W3C VC v2.0 receipt (unverified)."""
    if isinstance(vc_or_json, (str, bytes)):
        try:
            vc = json.loads(vc_or_json)
        except (ValueError, TypeError, json.JSONDecodeError):
            vc = None
    else:
        vc = vc_or_json
    if not isinstance(vc, dict):
        return {
            "proof_suites": [],
            "pqc_present": False,
            "classical_present": False,
            "is_hybrid": False,
            "verified": False,
            "proof_count": 0,
        }
    raw_proof = vc.get("proof")
    entries = raw_proof if isinstance(raw_proof, list) else ([raw_proof] if isinstance(raw_proof, dict) else [])
    suites: list[str] = []
    for entry in entries:
        if isinstance(entry, dict):
            suite = str(entry.get("cryptosuite") or entry.get("type") or "").strip()
            if suite:
                suites.append(suite)
    pqc_present = any(s in _PQC_SIG_LENS for s in suites)
    classical_present = (
        EDDSA_JCS_2022_CRYPTOSUITE in suites
        or HYBRID_ED25519_MLDSA65_JCS_2026_CRYPTOSUITE in suites
    )
    return {
        "proof_suites": suites,
        "pqc_present": pqc_present,
        "classical_present": classical_present,
        "is_hybrid": (pqc_present and classical_present)
        or (HYBRID_ED25519_MLDSA65_JCS_2026_CRYPTOSUITE in suites),
        "verified": False,
        "proof_count": len(entries),
    }


def compute_persisted_sha256(query: str) -> str:
    """Computes canonical lowercase SHA-256 hex digest for GraphQL APQ (`GQL-061`)."""
    if not isinstance(query, str):
        raise TypeError("query must be a string")
    return hashlib.sha256(query.encode("utf-8")).hexdigest()


class GapJwtError(ValueError):
    """Base error raised for GAP EdDSA (RFC 8037) JWT failures."""


class GapJwtExpiredError(GapJwtError):
    """Raised when an EdDSA JWT has expired (`exp`)."""


class GapJwtSignatureError(GapJwtError):
    """Raised when an EdDSA JWT has an invalid algorithm or signature."""


class _SignedMessageBytes(bytes):
    """Compatibility wrapper mirroring `nacl.signing.SignedMessage` attributes."""

    signature: bytes
    message: bytes

    def __new__(cls, signature: bytes, message: bytes) -> _SignedMessageBytes:
        obj = super().__new__(cls, signature + message)
        obj.signature = signature
        obj.message = message
        return obj


class _FallbackVerifyKey:
    """Pure-Python / triple-backend stand-in mirroring `nacl.signing.VerifyKey`."""

    def __init__(self, key_bytes: bytes) -> None:
        raw = bytes(key_bytes)
        if len(raw) != 32:
            raise GapJwtError("Ed25519 verify key must be 32 bytes")
        _point_decode(raw)
        self._key = raw

    def __bytes__(self) -> bytes:
        return self._key

    def verify(self, smessage: bytes, signature: bytes | None = None) -> bytes:
        if signature is None:
            if len(smessage) < 64:
                raise GapJwtSignatureError("Signed message too short")
            sig = smessage[:64]
            msg = smessage[64:]
        else:
            sig = signature
            msg = smessage
        if not ed25519_verify(self._key, msg, sig):
            raise GapJwtSignatureError("Signature was forged or corrupt")
        return msg


class _FallbackSigningKey:
    """Pure-Python / triple-backend stand-in mirroring `nacl.signing.SigningKey`."""

    def __init__(self, seed: bytes) -> None:
        raw = bytes(seed)
        if len(raw) != 32:
            raise GapJwtError("Ed25519 signing seed must be 32 bytes")
        self._seed = raw
        self.verify_key = _FallbackVerifyKey(ed25519_public_key_from_private(raw))

    def __bytes__(self) -> bytes:
        return self._seed

    def sign(self, message: bytes) -> _SignedMessageBytes:
        sig = ed25519_sign(self._seed, message)
        return _SignedMessageBytes(sig, message)


def derive_ed25519_seed_from_secret(
    secret: str | bytes,
    domain: str = "infitrans:jwt:ed25519:v1",
) -> bytes:
    """Deterministically derives a 32-byte Ed25519 seed from an application secret using BLAKE3."""
    if isinstance(secret, str):
        if not secret.strip():
            raise GapJwtError("secret must be non-empty")
        secret_bytes = secret.encode("utf-8")
    elif isinstance(secret, (bytes, bytearray)):
        if not secret:
            raise GapJwtError("secret must be non-empty")
        secret_bytes = bytes(secret)
    else:
        raise GapJwtError("secret must be str or bytes")
    if not isinstance(domain, str) or not domain:
        raise GapJwtError("domain must be a non-empty string")
    return blake3_hash(domain.encode("utf-8") + b"\x00" + secret_bytes)


def _wrap_signing_key(seed: bytes) -> Any:
    if len(seed) != 32:
        raise GapJwtError("Ed25519 signing key seed must be 32 bytes")
    try:
        import nacl.signing

        return nacl.signing.SigningKey(seed)
    except ImportError:
        return _FallbackSigningKey(seed)


def load_ed25519_signing_key(
    key_str: str | None = None,
    fallback_secret: str | bytes | None = None,
) -> Any:
    """Loads an Ed25519 signing key (`nacl.signing.SigningKey` or compatible wrapper).

    Supports 64-char hex seed, padded/unpadded base64url 32-byte seed, PKCS#8 PEM,
    or deterministic derivation from `fallback_secret`.
    """
    if isinstance(key_str, str) and key_str.strip():
        raw = key_str.strip()
        seed: bytes | None = None
        if "BEGIN PRIVATE KEY" in raw:
            try:
                seed = load_ed25519_privkey_pem(raw)
            except ValueError as exc:
                raise GapJwtError(f"Invalid PKCS#8 Ed25519 PEM signing key: {exc}") from exc
        elif re.fullmatch(r"[0-9a-fA-F]{64}", raw):
            seed = bytes.fromhex(raw)
        else:
            try:
                decoded = base64url_decode(raw)
            except ValueError as exc:
                raise GapJwtError(
                    "Invalid Ed25519 signing key: expected 64-hex or 32-byte base64url seed"
                ) from exc
            if len(decoded) != 32:
                raise GapJwtError(
                    f"Ed25519 signing key must decode to 32 bytes, got {len(decoded)}"
                )
            seed = decoded
        return _wrap_signing_key(seed)

    if fallback_secret is not None:
        if isinstance(fallback_secret, str) and not fallback_secret.strip():
            fallback_secret = None
        elif isinstance(fallback_secret, (bytes, bytearray)) and not fallback_secret:
            fallback_secret = None
    if fallback_secret is not None:
        return _wrap_signing_key(derive_ed25519_seed_from_secret(fallback_secret))
    raise GapJwtError("No Ed25519 signing key or fallback secret provided")


def _extract_raw_ed25519_seed(signing_key: Any) -> bytes:
    if isinstance(signing_key, (bytes, bytearray)):
        raw = bytes(signing_key)
        if len(raw) == 64:
            raw = raw[:32]
        if len(raw) != 32:
            raise GapJwtError("Ed25519 signing_key bytes must be 32 bytes")
        return raw
    if hasattr(signing_key, "private_bytes_raw"):
        return bytes(signing_key.private_bytes_raw())
    try:
        raw = bytes(signing_key)
    except TypeError as exc:
        raise GapJwtError("Unsupported signing_key type") from exc
    if len(raw) != 32:
        raise GapJwtError("Ed25519 signing_key must expose 32 seed bytes")
    return raw


def _extract_raw_ed25519_pub(verify_key: Any) -> bytes:
    if hasattr(verify_key, "verify_key"):
        verify_key = verify_key.verify_key
    if isinstance(verify_key, dict):
        try:
            return load_ed25519_pubkey_jwk(verify_key)
        except ValueError as exc:
            raise GapJwtError(f"Invalid Ed25519 JWK verify_key: {exc}") from exc
    if isinstance(verify_key, str):
        raw_s = verify_key.strip()
        if "BEGIN PUBLIC KEY" in raw_s:
            try:
                return load_ed25519_pubkey_pem(raw_s)
            except ValueError as exc:
                raise GapJwtError(f"Invalid Ed25519 PEM verify_key: {exc}") from exc
        if raw_s.startswith("{"):
            try:
                return load_ed25519_pubkey_jwk(raw_s)
            except ValueError as exc:
                raise GapJwtError(f"Invalid Ed25519 JSON JWK verify_key: {exc}") from exc
        if re.fullmatch(r"[0-9a-fA-F]{64}", raw_s):
            return bytes.fromhex(raw_s)
        try:
            dec = base64url_decode(raw_s)
            if len(dec) == 32:
                return dec
        except ValueError:
            pass
        raise GapJwtError("Invalid Ed25519 verify_key string")
    if isinstance(verify_key, (bytes, bytearray)):
        raw = bytes(verify_key)
        if b"BEGIN PUBLIC KEY" in raw:
            try:
                return load_ed25519_pubkey_pem(raw)
            except ValueError as exc:
                raise GapJwtError(f"Invalid Ed25519 PEM verify_key: {exc}") from exc
        if len(raw) != 32:
            raise GapJwtError("Ed25519 verify_key bytes must be 32 bytes")
        return raw
    if hasattr(verify_key, "public_bytes_raw"):
        return bytes(verify_key.public_bytes_raw())
    try:
        raw = bytes(verify_key)
    except TypeError as exc:
        raise GapJwtError("Unsupported verify_key type") from exc
    if len(raw) != 32:
        raise GapJwtError("Ed25519 verify_key must expose 32 public key bytes")
    return raw


def sign_eddsa_jwt(
    claims: dict[str, Any],
    signing_key: Any,
    kid: str = "infitrans-jwt-ed25519-v1",
) -> str:
    """Signs a compact RFC 8037 `EdDSA` JWT using Ed25519."""
    if not isinstance(claims, dict):
        raise GapJwtError("claims must be a dict")
    if not isinstance(kid, str) or not kid.strip():
        raise GapJwtError("kid must be a non-empty string")
    header = {"alg": "EdDSA", "typ": "JWT", "kid": kid}
    hdr_b64 = base64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    pay_b64 = base64url_encode(
        json.dumps(claims, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    )
    signing_input = f"{hdr_b64}.{pay_b64}".encode("ascii")
    seed = _extract_raw_ed25519_seed(signing_key)
    sig = ed25519_sign(seed, signing_input)
    return f"{hdr_b64}.{pay_b64}.{base64url_encode(sig)}"


def _reject_non_finite_json(const: str) -> Any:
    raise GapJwtError(f"Non-finite JSON constant not allowed in JWT: {const!r}")


def _to_finite_float(val: Any, label: str) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise GapJwtError(f"{label} must be a finite number")
    try:
        num = float(val)
    except (OverflowError, TypeError, ValueError) as exc:
        raise GapJwtError(f"{label} must be a finite number: {exc}") from exc
    if not math.isfinite(num):
        raise GapJwtError(f"{label} must be a finite number")
    return num


def _parse_numeric_date_claim(val: Any, label: str, *, round_up: bool) -> int:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise GapJwtError(f"Malformed non-numeric {label} claim")
    if isinstance(val, int):
        if val < -9_223_372_036_854_775_808 or val >= 9_223_372_036_854_775_808:
            raise GapJwtError(f"Malformed out-of-range {label} claim")
        return val
    if not math.isfinite(val):
        raise GapJwtError(f"{label} must be a finite number")
    rounded = math.ceil(val) if round_up else math.floor(val)
    if rounded < -9_223_372_036_854_775_808 or rounded >= 9_223_372_036_854_775_808:
        raise GapJwtError(f"Malformed out-of-range {label} claim")
    return int(rounded)


def verify_eddsa_jwt(
    token: str,
    verify_key: Any,
    *,
    leeway_secs: int = 0,
    expected_iss: str | None = None,
    expected_aud: str | Iterable[str] | None = None,
    now_secs: float | None = None,
    require_exp: bool = True,
    verify_exp: bool = True,
) -> dict[str, Any]:
    """Verifies an RFC 8037 `EdDSA` JWT strictly (`alg == 'EdDSA'`, sig, `exp`/`nbf`/`iss`/`aud`/`sub`)."""
    if not isinstance(token, str) or not token.strip():
        raise GapJwtError("JWT token must be a non-empty string")
    parts = token.strip().split(".")
    if len(parts) != 3 or not all(parts):
        raise GapJwtError("Malformed compact JWT (expected 3 dot-separated parts)")
    hdr_b64, pay_b64, sig_b64 = parts

    try:
        header_raw = json.loads(
            base64url_decode(hdr_b64).decode("utf-8"),
            parse_constant=_reject_non_finite_json,
        )
    except GapJwtError:
        raise
    except Exception as exc:
        raise GapJwtError(f"Malformed JWT header: {exc}") from exc
    if not isinstance(header_raw, dict):
        raise GapJwtError("JWT header must be a JSON object")

    alg = header_raw.get("alg")
    if alg != "EdDSA":
        raise GapJwtSignatureError(f"Unsupported or disallowed JWT algorithm: {alg!r}")
    if "crit" in header_raw:
        raise GapJwtError("Unsupported critical header extension ('crit') in JWT")

    try:
        sig = base64url_decode(sig_b64)
    except ValueError as exc:
        raise GapJwtSignatureError(f"Malformed JWT signature encoding: {exc}") from exc
    if len(sig) != 64:
        raise GapJwtSignatureError("EdDSA JWT signature must decode to 64 bytes")

    pub_bytes = _extract_raw_ed25519_pub(verify_key)
    signing_input = f"{hdr_b64}.{pay_b64}".encode("ascii")
    if not ed25519_verify(pub_bytes, signing_input, sig):
        raise GapJwtSignatureError("EdDSA JWT signature verification failed")

    try:
        claims = json.loads(
            base64url_decode(pay_b64).decode("utf-8"),
            parse_constant=_reject_non_finite_json,
        )
    except GapJwtError:
        raise
    except Exception as exc:
        raise GapJwtError(f"Malformed JWT payload: {exc}") from exc
    if not isinstance(claims, dict):
        raise GapJwtError("JWT payload must be a JSON object")

    if "sub" in claims:
        raw_sub = claims["sub"]
        if not isinstance(raw_sub, str) or not raw_sub.strip():
            raise GapJwtError("JWT 'sub' claim must be a non-empty, non-whitespace string")

    leeway = _to_finite_float(leeway_secs, "leeway_secs")
    if leeway < 0:
        raise GapJwtError("leeway_secs must be a non-negative finite number")

    now = (
        _to_finite_float(now_secs, "now_secs")
        if now_secs is not None
        else float(time.time())
    )

    parsed_times: dict[str, int] = {}
    for time_claim, round_up in (("exp", False), ("nbf", True), ("iat", False)):
        if time_claim in claims:
            parsed_times[time_claim] = _parse_numeric_date_claim(
                claims[time_claim], f"JWT '{time_claim}' claim", round_up=round_up
            )

    if verify_exp:
        if "exp" not in parsed_times:
            if require_exp:
                raise GapJwtError("EdDSA JWT missing required 'exp' claim")
        elif now >= parsed_times["exp"] + leeway:
            raise GapJwtExpiredError("EdDSA JWT has expired")

    if "nbf" in parsed_times and now + leeway < parsed_times["nbf"]:
        raise GapJwtError("EdDSA JWT is not yet valid (nbf)")

    if expected_iss is not None and claims.get("iss") != expected_iss:
        raise GapJwtError(f"JWT issuer mismatch: expected {expected_iss!r}")

    if expected_aud is not None:
        allowed_auds = (
            {expected_aud}
            if isinstance(expected_aud, str)
            else {str(a) for a in expected_aud}
        )
        raw_aud = claims.get("aud")
        if isinstance(raw_aud, str):
            token_auds = {raw_aud}
        elif isinstance(raw_aud, list) and all(isinstance(a, str) for a in raw_aud):
            token_auds = set(raw_aud)
        else:
            raise GapJwtError("JWT missing or invalid 'aud' claim")
        if not (token_auds & allowed_auds):
            raise GapJwtError("JWT audience mismatch")

    return claims


def build_jwks_document(
    verify_key: Any,
    kid: str = "infitrans-jwt-ed25519-v1",
) -> dict[str, Any]:
    """Builds an RFC 8037 / RFC 7517 JWKS document advertising an Ed25519 `OKP` key."""
    if not isinstance(kid, str) or not kid.strip():
        raise GapJwtError("kid must be a non-empty string")
    pub_bytes = _extract_raw_ed25519_pub(verify_key)
    return {
        "keys": [
            {
                "kty": "OKP",
                "crv": "Ed25519",
                "alg": "EdDSA",
                "use": "sig",
                "kid": kid,
                "x": base64url_encode(pub_bytes),
            }
        ]
    }


# ---------------------------------------------------------------------------
# GAP v1.3.0 Helpers: RFC 10073 SAS / `gap-pair://v1/` TOFU & SnapshotCache
# ---------------------------------------------------------------------------

_LAN_SAS_DOMAIN = b"gap.lan.pairing.sas.v1:"
_PAIR_URI_PREFIX = "gap-pair://v1/"
_PAIR_SIG_DOMAIN = b"gap-pair-v1:"
MAX_PAIRING_URI_BYTES = 16_384
MAX_PAIRING_NONCE_BYTES = 128
SNAPSHOT_CACHE_ENVELOPE_VERSION = 1
SNAPSHOT_CACHE_DOMAIN_SEPARATOR = "gap.snapshot.cache.envelope.v1"
_SNAPSHOT_MAC_ALGORITHM = "blake3-keyed-256"

SAS_WORDLIST: tuple[str, ...] = (
    "acorn", "adobe", "agate", "alder", "amber", "anchor", "anise", "anvil",
    "apple", "apron", "arbor", "arrow", "aspen", "atlas", "audio", "aurora",
    "azure", "badge", "basil", "beacon", "beech", "berry", "birch", "bison",
    "blaze", "bloom", "board", "bough", "boxer", "brave", "bread", "briar",
    "brick", "bride", "brief", "brisk", "broad", "brook", "broom", "brush",
    "cabin", "cable", "cacao", "cadet", "cairn", "camel", "canal", "candy",
    "canoe", "canyon", "caper", "cargo", "carol", "carry", "cedar", "cello",
    "chalk", "champ", "charm", "chart", "chase", "cheek", "chess", "chest",
    "chief", "chill", "chime", "china", "choir", "chord", "cider", "cigar",
    "cinch", "civic", "claim", "clamp", "clang", "clasp", "clean", "clear",
    "clerk", "click", "cliff", "climb", "cloak", "clock", "cloud", "clove",
    "coach", "coast", "cobra", "cocoa", "comet", "coral", "cornet", "couch",
    "court", "cover", "craft", "crane", "crate", "creek", "crest", "crisp",
    "cross", "crowd", "crown", "crumb", "crust", "cubic", "curry", "curve",
    "cycle", "dairy", "daisy", "dance", "datum", "delta", "depot", "derby",
    "diner", "disco", "diver", "dizzy", "dodge", "donor", "dozen", "draft",
    "drain", "drake", "drama", "drape", "drawn", "dream", "drift", "drill",
    "drink", "drive", "drone", "drops", "druid", "dryer", "eagle", "early",
    "earth", "easel", "ebony", "echo", "eddy", "elder", "ember", "emerald",
    "empty", "enact", "entry", "envoy", "epoch", "equal", "equip", "essay",
    "ether", "evoke", "exact", "exert", "exile", "extra", "fable", "facet",
    "faint", "fairy", "faith", "fancy", "farce", "feast", "fence", "ferry",
    "fetch", "fiber", "field", "fiery", "fifth", "fifty", "finch", "first",
    "fjord", "flame", "flank", "flare", "flash", "flask", "fleet", "flesh",
    "flick", "flint", "float", "flock", "flood", "floor", "flora", "flour",
    "fluid", "fluke", "flute", "focus", "foggy", "folio", "force", "forge",
    "forth", "forum", "fossil", "found", "foyer", "frame", "frank", "fresh",
    "front", "frost", "fruit", "fudge", "fully", "fungi", "gable", "gaily",
    "gamma", "gauge", "gavel", "gecko", "genie", "genre", "ghost", "giant",
    "giddy", "gipsy", "glade", "gland", "glare", "glass", "gleam", "glide",
    "glint", "globe", "gloom", "glory", "gloss", "glove", "glyph", "gnome",
    "grape", "gravel", "green", "grill", "grove", "guess", "guide", "harbor",
)

_PAIR_NODE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
_PAIR_SAS_RE = re.compile(r"^\d{3}-\d{3}$")
_FORBIDDEN_PAIR_URI_RE = re.compile(r"[\x00-\x20\x7f;|&$`<>(){}*?!~'\"\\#]")
_PAIR_HOST_RE = re.compile(r"^[A-Za-z0-9.-]{1,253}$")


def _sas_fields_from_digest(digest: bytes) -> tuple[str, list[str], str]:
    num = int.from_bytes(digest[:8], "big") % 1_000_000
    digits = f"{num // 1_000:03d}-{num % 1_000:03d}"
    words = [
        SAS_WORDLIST[digest[8]],
        SAS_WORDLIST[digest[9]],
        SAS_WORDLIST[digest[10]],
        SAS_WORDLIST[digest[11]],
    ]
    return digits, words, "-".join(words)


def derive_lan_sas(
    local_pubkey_bytes: bytes,
    peer_pubkey_bytes: bytes,
    nonce: bytes = b"gap-lan-pqc-v1",
    *,
    context: bytes | None = None,
) -> dict[str, Any]:
    """Derives symmetric RFC 10073 BLAKE3 SAS digits, 4-word mnemonic, and `gap-pair://v1/sas` URI."""
    if not isinstance(local_pubkey_bytes, (bytes, bytearray, memoryview)):
        raise TypeError("local_pubkey_bytes must be bytes-like")
    if not isinstance(peer_pubkey_bytes, (bytes, bytearray, memoryview)):
        raise TypeError("peer_pubkey_bytes must be bytes-like")
    nonce_src = context if context is not None else nonce
    if not isinstance(nonce_src, (bytes, bytearray, memoryview)):
        raise TypeError("nonce must be bytes-like")

    local_raw = bytes(local_pubkey_bytes)
    peer_raw = bytes(peer_pubkey_bytes)
    nonce_raw = bytes(nonce_src)
    if not local_raw or not peer_raw:
        raise ValueError("public keys must not be empty")
    if not (1 <= len(nonce_raw) <= MAX_PAIRING_NONCE_BYTES):
        raise ValueError("pairing nonce must be 1..=128 bytes")

    lo, hi = (local_raw, peer_raw) if local_raw <= peer_raw else (peer_raw, local_raw)
    preimage = bytearray(_LAN_SAS_DOMAIN)
    for part in (lo, hi, nonce_raw):
        preimage.extend(len(part).to_bytes(4, "big"))
        preimage.extend(part)
    digest = blake3_hash(bytes(preimage))
    digits, words, mnemonic = _sas_fields_from_digest(digest)
    digest_hex = digest.hex()
    qr_uri = (
        f"{_PAIR_URI_PREFIX}sas?a={blake3_hex(lo)}&b={blake3_hex(hi)}"
        f"&n={base64url_encode(nonce_raw)}&d={digest_hex}"
    )
    return {
        "digits": digits,
        "words": words,
        "mnemonic": mnemonic,
        "qr_uri": qr_uri,
        "digest_hex": digest_hex,
    }


def compute_lan_sas_code(
    local_pubkey_bytes: bytes,
    peer_pubkey_bytes: bytes,
    nonce: bytes = b"gap-lan-pqc-v1",
    *,
    context: bytes | None = None,
) -> str:
    """Computes symmetric RFC 10073 BLAKE3 `NNN-NNN` SAS over sorted pubkeys (`FED-024`)."""
    return str(
        derive_lan_sas(
            local_pubkey_bytes,
            peer_pubkey_bytes,
            nonce,
            context=context,
        )["digits"]
    )


def _validate_lan_pqc_endpoint(raw_endpoint: str) -> str:
    if not isinstance(raw_endpoint, str) or not raw_endpoint:
        raise ValueError("pairing endpoint must be a non-empty lan+pqc:// URI")
    ep = raw_endpoint.strip()
    if (
        not ep
        or len(ep) > 2048
        or _FORBIDDEN_PAIR_URI_RE.search(ep)
        or any(ch.isspace() for ch in ep)
    ):
        raise ValueError("invalid characters in lan+pqc:// pairing endpoint")
    if any(seg == ".." for seg in ep.split("/")):
        raise ValueError("path traversal forbidden in lan+pqc:// pairing endpoint")
    low = ep.lower()
    if any(enc in low for enc in ("%00", "%0a", "%0d", "%2e", "%2f", "%5c")):
        raise ValueError("percent-encoded traversal or control sequence forbidden in endpoint")
    if not low.startswith("lan+pqc://"):
        raise ValueError("pairing endpoint must use the lan+pqc:// scheme")
    rest = ep[len("lan+pqc://") :]
    if not rest:
        raise ValueError("pairing endpoint missing authority after lan+pqc://")

    if "/" in rest:
        authority, raw_path = rest.split("/", 1)
        path_part = "/" + raw_path
        if "//" in path_part or any(
            seg == "." or seg.startswith("-") for seg in path_part.split("/")[1:]
        ):
            raise ValueError("invalid path segment in lan+pqc:// pairing endpoint")
    else:
        authority, path_part = rest, ""

    if "@" in authority:
        raise ValueError("embedded userinfo forbidden in lan+pqc:// pairing endpoint")
    if not authority:
        raise ValueError("pairing endpoint missing host")

    port_val: int | None = None
    if authority.startswith("["):
        if "]" not in authority:
            raise ValueError("unclosed bracketed IPv6 host in lan+pqc:// endpoint")
        inner, tail = authority[1:].split("]", 1)
        if "%" in inner:
            raise ValueError("IPv6 zone identifiers are forbidden in lan+pqc:// endpoint")
        try:
            ipaddress.IPv6Address(inner)
        except ValueError as exc:
            raise ValueError("invalid IPv6 host in lan+pqc:// endpoint") from exc
        host_norm = f"[{inner}]"
        if tail:
            if not tail.startswith(":"):
                raise ValueError("unexpected trailing authority characters")
            port_str = tail[1:]
            if not port_str.isdigit():
                raise ValueError("invalid port in lan+pqc:// endpoint")
            port_val = int(port_str)
    elif ":" in authority:
        host_raw, port_str = authority.rsplit(":", 1)
        if ":" in host_raw:
            raise ValueError("unbracketed IPv6 host must use [...]")
        host_norm = _validate_pair_host(host_raw)
        if not port_str.isdigit():
            raise ValueError("invalid port in lan+pqc:// endpoint")
        port_val = int(port_str)
    else:
        host_norm = _validate_pair_host(authority)

    if port_val is not None and not (1 <= port_val <= 65535):
        raise ValueError("port out of range 1..=65535 in lan+pqc:// endpoint")

    port_suffix = f":{port_val}" if port_val is not None else ""
    return f"lan+pqc://{host_norm}{port_suffix}{path_part}"


def _validate_pair_host(raw: str) -> str:
    if (
        not raw
        or raw == "."
        or raw.startswith("-")
        or raw.startswith(".")
        or ".." in raw
        or not _PAIR_HOST_RE.fullmatch(raw)
    ):
        raise ValueError("invalid host in lan+pqc:// pairing endpoint")
    return raw.lower()


def _validate_gap_pair_fields(
    node_id: str,
    endpoint: str,
    pubkey_fp: str,
    sas_code: str,
) -> tuple[str, str, str, str]:
    if not isinstance(node_id, str):
        raise ValueError("node_id must be a string")
    norm_node = node_id.strip()
    if ".." in norm_node or not _PAIR_NODE_ID_RE.fullmatch(norm_node):
        raise ValueError("invalid node_id for gap-pair URI")

    norm_ep = _validate_lan_pqc_endpoint(endpoint)

    if not isinstance(pubkey_fp, str):
        raise ValueError("pubkey_fp must be a string")
    fp_clean = pubkey_fp.strip().lower()
    if fp_clean.startswith("blake3:"):
        fp_clean = fp_clean[len("blake3:") :]
    if not _HEX64_RE.fullmatch(fp_clean):
        raise ValueError("pubkey_fp must be a 64-character hex BLAKE3 fingerprint")

    if not isinstance(sas_code, str):
        raise ValueError("sas_code must be a string")
    norm_sas = sas_code.strip()
    if not _PAIR_SAS_RE.fullmatch(norm_sas):
        raise ValueError("sas_code must match NNN-NNN format")

    return norm_node, norm_ep, fp_clean, norm_sas


def build_gap_pair_uri(
    node_id: str,
    endpoint: str,
    pubkey_fp: str,
    sas_code: str,
    *,
    signing_key: bytes | None = None,
) -> str:
    """Builds a canonical `gap-pair://v1/...` TOFU pairing URI with optional Ed25519 signature."""
    norm_node, norm_ep, norm_fp, norm_sas = _validate_gap_pair_fields(
        node_id, endpoint, pubkey_fp, sas_code
    )
    params: list[tuple[str, str]] = [
        ("node_id", norm_node),
        ("endpoint", norm_ep),
        ("pubkey_fp", norm_fp),
        ("sas_code", norm_sas),
    ]
    if signing_key is not None:
        seed = _extract_raw_ed25519_seed(signing_key)
        pub_bytes = ed25519_public_key_from_private(seed)
        if not hmac.compare_digest(blake3_hex(pub_bytes), norm_fp):
            raise ValueError("gap-pair signer public key does not match pubkey_fp")
        pk_b64 = base64url_encode(pub_bytes)
        payload = {
            "v": 1,
            "node_id": norm_node,
            "endpoint": norm_ep,
            "pubkey_fp": norm_fp,
            "sas_code": norm_sas,
            "pk": pk_b64,
        }
        signing_input = _PAIR_SIG_DOMAIN + jcs_dumps(payload).encode("utf-8")
        sig_b64 = base64url_encode(ed25519_sign(seed, signing_input))
        params.append(("pk", pk_b64))
        params.append(("sig", sig_b64))
    return f"{_PAIR_URI_PREFIX}pair?{urllib.parse.urlencode(params)}"


def _parse_gap_pair_sas_query(
    pairs: list[tuple[str, str]],
    *,
    expected_pubkey: bytes | None,
) -> dict[str, Any]:
    if expected_pubkey is not None:
        raise ValueError("expected signed gap-pair URI when expected_pubkey is supplied")
    allowed = {"a", "b", "n", "d"}
    parsed_map: dict[str, str] = {}
    for k, v in pairs:
        if k not in allowed:
            raise ValueError(f"unexpected query parameter in gap-pair sas URI: {k!r}")
        if k in parsed_map:
            raise ValueError(f"duplicate query parameter in gap-pair sas URI: {k!r}")
        parsed_map[k] = v
    for req in ("a", "b", "n", "d"):
        if req not in parsed_map:
            raise ValueError(f"gap-pair sas URI missing required parameter '{req}'")

    a_fp = parsed_map["a"].strip().lower().removeprefix("blake3:")
    b_fp = parsed_map["b"].strip().lower().removeprefix("blake3:")
    d_hex = parsed_map["d"].strip().lower()
    if not _HEX64_RE.fullmatch(a_fp) or not _HEX64_RE.fullmatch(b_fp):
        raise ValueError("gap-pair sas fingerprints 'a' and 'b' must be 64-character hex")
    if not _HEX64_RE.fullmatch(d_hex):
        raise ValueError("gap-pair sas digest 'd' must be 64-character hex")

    nonce_bytes = base64url_decode(parsed_map["n"])
    if not (1 <= len(nonce_bytes) <= MAX_PAIRING_NONCE_BYTES):
        raise ValueError("gap-pair sas nonce must be 1..=128 bytes")

    digest_bytes = bytes.fromhex(d_hex)
    digits, words, mnemonic = _sas_fields_from_digest(digest_bytes)
    return {
        "version": "v1",
        "kind": "sas",
        "a": a_fp,
        "b": b_fp,
        "nonce": base64url_encode(nonce_bytes),
        "digest_hex": d_hex,
        "sas_code": digits,
        "words": words,
        "mnemonic": mnemonic,
        "signed": False,
        "verified": False,
        "signer_pubkey": None,
    }


def parse_gap_pair_uri(
    uri: str,
    *,
    expected_pubkey: bytes | None = None,
) -> dict[str, Any]:
    """Parses and validates a `gap-pair://v1/...` TOFU pairing URI (`FED-024`)."""
    if not isinstance(uri, str) or not uri.strip():
        raise ValueError("gap-pair URI must be a non-empty string")
    trimmed = uri.strip()
    if len(trimmed) > MAX_PAIRING_URI_BYTES or any(
        ord(c) <= 0x20 or ord(c) == 0x7F or c.isspace() for c in trimmed
    ):
        raise ValueError("gap-pair URI contains invalid whitespace/control chars or is too long")
    if not trimmed.startswith(_PAIR_URI_PREFIX):
        raise ValueError("gap-pair URI must start with gap-pair://v1/")

    rest = trimmed[len(_PAIR_URI_PREFIX) :]
    if "?" not in rest:
        raise ValueError("gap-pair URI missing query parameters")
    route, qs = rest.split("?", 1)
    if route not in ("", "pair", "sas") or not qs:
        raise ValueError("invalid gap-pair://v1/ path or empty query")

    try:
        pairs = urllib.parse.parse_qsl(qs, keep_blank_values=True, strict_parsing=True)
    except ValueError as exc:
        raise ValueError(f"malformed gap-pair query string: {exc}") from exc

    if route == "sas":
        return _parse_gap_pair_sas_query(pairs, expected_pubkey=expected_pubkey)

    allowed = {"node_id", "endpoint", "pubkey_fp", "sas_code", "pk", "sig"}
    parsed_map: dict[str, str] = {}
    for k, v in pairs:
        if k not in allowed:
            raise ValueError(f"unexpected query parameter in gap-pair URI: {k!r}")
        if k in parsed_map:
            raise ValueError(f"duplicate query parameter in gap-pair URI: {k!r}")
        parsed_map[k] = v

    for req in ("node_id", "endpoint", "pubkey_fp", "sas_code"):
        if req not in parsed_map:
            raise ValueError(f"gap-pair URI missing required parameter '{req}'")

    norm_node, norm_ep, norm_fp, norm_sas = _validate_gap_pair_fields(
        parsed_map["node_id"],
        parsed_map["endpoint"],
        parsed_map["pubkey_fp"],
        parsed_map["sas_code"],
    )

    pk_str = parsed_map.get("pk")
    sig_str = parsed_map.get("sig")
    if pk_str is not None and sig_str is None:
        raise ValueError("gap-pair URI contains 'pk' without 'sig'")

    verified = False
    signer_pubkey_b64: str | None = None
    if sig_str is not None:
        sig_bytes = base64url_decode(sig_str)
        if len(sig_bytes) != 64:
            raise ValueError("gap-pair Ed25519 signature must decode to 64 bytes")
        if pk_str is not None:
            pub_bytes = base64url_decode(pk_str)
            if len(pub_bytes) != 32:
                raise ValueError("gap-pair public key must decode to 32 bytes")
            if expected_pubkey is not None:
                exp_bytes = _extract_raw_ed25519_pub(expected_pubkey)
                if not hmac.compare_digest(pub_bytes, exp_bytes):
                    raise ValueError("gap-pair signer public key mismatch")
            pk_field = pk_str
        elif expected_pubkey is not None:
            pub_bytes = _extract_raw_ed25519_pub(expected_pubkey)
            pk_field = base64url_encode(pub_bytes)
        else:
            raise ValueError("signed gap-pair URI requires 'pk' parameter or expected_pubkey")

        if not hmac.compare_digest(blake3_hex(pub_bytes), norm_fp):
            raise ValueError("gap-pair signer public key does not match pubkey_fp")

        payload = {
            "v": 1,
            "node_id": norm_node,
            "endpoint": norm_ep,
            "pubkey_fp": norm_fp,
            "sas_code": norm_sas,
            "pk": pk_field,
        }
        signing_input = _PAIR_SIG_DOMAIN + jcs_dumps(payload).encode("utf-8")
        if not ed25519_verify(pub_bytes, signing_input, sig_bytes):
            raise ValueError("gap-pair URI Ed25519 signature verification failed")
        verified = True
        signer_pubkey_b64 = pk_field
    elif expected_pubkey is not None:
        raise ValueError("expected signed gap-pair URI when expected_pubkey is supplied")

    return {
        "version": "v1",
        "kind": "pair",
        "node_id": norm_node,
        "endpoint": norm_ep,
        "pubkey_fp": norm_fp,
        "sas_code": norm_sas,
        "signed": sig_str is not None,
        "verified": verified,
        "signer_pubkey": signer_pubkey_b64,
    }


def _parse_format_version_u32(format_version: int | str) -> int:
    if type(format_version) is int:
        ver_u32 = format_version
    elif isinstance(format_version, str):
        fv = format_version.strip()
        if fv.lower().startswith("v") and fv[1:].isdigit():
            fv = fv[1:]
        if not fv.isascii() or not fv.isdigit():
            raise ValueError("format_version must be an integer or integer string")
        ver_u32 = int(fv, 10)
    else:
        raise ValueError("format_version must be an integer or integer string")
    if not (0 <= ver_u32 <= 0xFFFFFFFF):
        raise ValueError("format_version out of u32 range")
    return ver_u32


def _parse_branch_set_hash_bytes(branch_set_hash: str | bytes) -> bytes:
    if isinstance(branch_set_hash, (bytes, bytearray, memoryview)):
        raw = bytes(branch_set_hash)
        if len(raw) != 32:
            raise ValueError("branch_set_hash bytes must be 32 bytes")
        return raw
    if isinstance(branch_set_hash, str):
        cleaned = branch_set_hash.strip().lower().removeprefix("blake3:")
        if not _HEX64_RE.fullmatch(cleaned):
            raise ValueError("branch_set_hash must be a 64-character hex string")
        return bytes.fromhex(cleaned)
    raise TypeError("branch_set_hash must be str or bytes")


def compute_snapshot_cache_key(
    tenant_id: str,
    format_version: int | str,
    branch_set_hash: str | bytes,
    embedding_model_id: str | None = None,
) -> str:
    """Computes collision-free BLAKE3 `SnapshotCacheKey` matching Rust `gap-snapshot` (`OPS-054`)."""
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise ValueError("tenant_id must be a non-empty string")
    tenant_bytes = tenant_id.encode("utf-8")
    ver_u32 = _parse_format_version_u32(format_version)
    hash_bytes = _parse_branch_set_hash_bytes(branch_set_hash)

    buf = bytearray(b"gap.snapshot.cache.key.v1\x00")
    buf.extend(len(tenant_bytes).to_bytes(8, "little"))
    buf.extend(tenant_bytes)
    buf.extend(ver_u32.to_bytes(4, "little"))
    buf.extend(hash_bytes)
    if embedding_model_id is None or embedding_model_id in ("", "disabled"):
        buf.append(0)
    else:
        if not isinstance(embedding_model_id, str):
            raise TypeError("embedding_model_id must be a string or None")
        model_bytes = embedding_model_id.encode("utf-8")
        buf.append(1)
        buf.extend(len(model_bytes).to_bytes(8, "little"))
        buf.extend(model_bytes)
    return blake3_hash(bytes(buf)).hex()


def _normalize_snapshot_mac_key(mac_key: bytes) -> bytes | None:
    if not isinstance(mac_key, (bytes, bytearray, memoryview)):
        return None
    raw = bytes(mac_key)
    if not raw:
        return None
    if len(raw) == 32:
        return raw
    return blake3_hash(b"gap.snapshot_cache.key_pad.v1:" + raw)


def build_snapshot_cache_envelope(
    key: dict[str, Any],
    payload: dict[str, Any],
    *,
    mac_key: bytes | None = None,
    key_id: str | None = "tenant-salt-v1",
) -> dict[str, Any]:
    """Builds a canonical `SnapshotCache` envelope (`OPS-054`) matching Rust `gap-snapshot`."""
    if not isinstance(key, dict):
        raise TypeError("key must be a dict")
    if not isinstance(payload, dict):
        raise TypeError("payload must be a dict")
    signed_doc = {
        "domain": SNAPSHOT_CACHE_DOMAIN_SEPARATOR,
        "envelope_version": SNAPSHOT_CACHE_ENVELOPE_VERSION,
        "key": key,
        "payload": payload,
    }
    canonical_bytes = jcs_dumps(signed_doc).encode("utf-8")
    digest_hex = blake3_hash(canonical_bytes).hex()

    sig_obj: dict[str, Any] | None = None
    if mac_key is not None:
        norm_key = _normalize_snapshot_mac_key(mac_key)
        if norm_key is None:
            raise ValueError("mac_key must be non-empty bytes")
        sig_bytes = blake3_keyed_hash(norm_key, canonical_bytes)
        sig_obj = {
            "algorithm": _SNAPSHOT_MAC_ALGORITHM,
            "key_id": key_id,
            "bytes": sig_bytes.hex(),
        }

    return {
        "envelope_version": SNAPSHOT_CACHE_ENVELOPE_VERSION,
        "key": copy.deepcopy(key),
        "payload": copy.deepcopy(payload),
        "payload_blake3": digest_hex,
        "signature": sig_obj,
    }


def _verify_snapshot_mac_field(
    sig_obj: Any,
    canonical_bytes: bytes,
    mac_key: bytes | None,
) -> bool:
    if mac_key is None:
        return sig_obj is None
    norm_key = _normalize_snapshot_mac_key(mac_key)
    if norm_key is None:
        return False
    expected_mac_hex = blake3_keyed_hash(norm_key, canonical_bytes).hex()
    if isinstance(sig_obj, str):
        sig_hex = sig_obj.strip().lower()
        return bool(_HEX64_RE.fullmatch(sig_hex)) and hmac.compare_digest(
            expected_mac_hex, sig_hex
        )
    if isinstance(sig_obj, dict):
        alg = sig_obj.get("algorithm")
        if alg != _SNAPSHOT_MAC_ALGORITHM:
            return False
        raw_bytes = sig_obj.get("bytes")
        if not isinstance(raw_bytes, str):
            return False
        sig_hex = raw_bytes.strip().lower()
        return bool(_HEX64_RE.fullmatch(sig_hex)) and hmac.compare_digest(
            expected_mac_hex, sig_hex
        )
    return False


def verify_snapshot_cache_envelope(
    payload: dict[str, Any],
    expected_digest: str,
    *,
    mac_key: bytes | None = None,
) -> bool:
    """Fail-closed BLAKE3 + optional keyed MAC verifier for `SnapshotCache` envelopes (`OPS-054`)."""
    if not isinstance(payload, dict) or not isinstance(expected_digest, str):
        return False
    expected_hex = expected_digest.strip().lower()
    if not _HEX64_RE.fullmatch(expected_hex):
        return False
    if mac_key is not None and _normalize_snapshot_mac_key(mac_key) is None:
        return False

    try:
        if "envelope_version" in payload:
            allowed_keys = {
                "envelope_version",
                "key",
                "payload",
                "payload_blake3",
                "signature",
            }
            if set(payload.keys()) - allowed_keys:
                return False
            env_ver = payload.get("envelope_version")
            if type(env_ver) is not int or env_ver != SNAPSHOT_CACHE_ENVELOPE_VERSION:
                return False
            key_val = payload.get("key")
            inner_val = payload.get("payload")
            if not isinstance(key_val, dict) or not isinstance(inner_val, dict):
                return False
            pb3 = payload.get("payload_blake3")
            if not isinstance(pb3, str) or not _HEX64_RE.fullmatch(pb3.strip().lower()):
                return False
            signed_doc = {
                "domain": SNAPSHOT_CACHE_DOMAIN_SEPARATOR,
                "envelope_version": SNAPSHOT_CACHE_ENVELOPE_VERSION,
                "key": key_val,
                "payload": inner_val,
            }
            canonical_bytes = jcs_dumps(signed_doc).encode("utf-8")
            actual_hex = blake3_hash(canonical_bytes).hex()
            if not hmac.compare_digest(actual_hex, pb3.strip().lower()):
                return False
            if not hmac.compare_digest(actual_hex, expected_hex):
                return False
            return _verify_snapshot_mac_field(payload.get("signature"), canonical_bytes, mac_key)

        body = {
            k: v
            for k, v in payload.items()
            if k not in ("payload_blake3", "signature", "mac")
        }
        canonical_bytes = jcs_dumps(body).encode("utf-8")
        actual_hex = blake3_hash(canonical_bytes).hex()

        if "payload_blake3" in payload:
            pb3 = payload.get("payload_blake3")
            if not isinstance(pb3, str) or not _HEX64_RE.fullmatch(pb3.strip().lower()):
                return False
            if not hmac.compare_digest(actual_hex, pb3.strip().lower()):
                return False

        sig_present = ("signature" in payload and payload["signature"] is not None) or (
            "mac" in payload and payload["mac"] is not None
        )
        sig_field = payload.get("signature") if "signature" in payload else payload.get("mac")

        if mac_key is not None:
            if sig_present:
                if not hmac.compare_digest(actual_hex, expected_hex):
                    return False
                return _verify_snapshot_mac_field(sig_field, canonical_bytes, mac_key)
            if "payload_blake3" in payload:
                return False
            norm_key = _normalize_snapshot_mac_key(mac_key)
            if norm_key is None:
                return False
            mac_hex = blake3_keyed_hash(norm_key, canonical_bytes).hex()
            return hmac.compare_digest(mac_hex, expected_hex)

        if sig_present:
            return False
        return hmac.compare_digest(actual_hex, expected_hex)
    except (TypeError, ValueError):
        return False


__all__ = [
    "ANCHOR_V2_DOMAIN_SEPARATOR",
    "ANCHOR_V2_FORMAT",
    "APPROVAL_CLOCK_SKEW_TOLERANCE_MS",
    "APPROVAL_PROOF_DOMAIN",
    "APPROVAL_PROOF_DOMAIN_V2",
    "ASSERTION_METHOD_PURPOSE",
    "DATA_INTEGRITY_TYPE",
    "DEFAULT_MAX_APPROVAL_TTL_MS",
    "EDDSA_JCS_2022_CRYPTOSUITE",
    "GAP_RECEIPT_CONTEXT",
    "GAP_RECEIPT_TYPE",
    "HYBRID_ED25519_MLDSA65_JCS_2026_CRYPTOSUITE",
    "HYBRID_ED25519_MLDSA65_SIG_LEN",
    "MAX_APPROVAL_REPLAY_ENTRIES",
    "MAX_ERROR_MESSAGE_CHARS",
    "MAX_MLDSA65_PROOF_VALUE_CHARS",
    "MAX_PAIRING_NONCE_BYTES",
    "MAX_PAIRING_URI_BYTES",
    "MAX_REGISTERED_SECRETS",
    "MLDSA65_JCS_2026_CRYPTOSUITE",
    "MLDSA65_SIG_LEN",
    "MLDSA87_JCS_2026_CRYPTOSUITE",
    "MLDSA87_SIG_LEN",
    "PROV_O_CONTEXT",
    "REDACTED_TOKEN",
    "SAS_WORDLIST",
    "SNAPSHOT_CACHE_DOMAIN_SEPARATOR",
    "SNAPSHOT_CACHE_ENVELOPE_VERSION",
    "VC_TYPE",
    "VC_V2_CONTEXT",
    "ApprovalReplayGuard",
    "GapJwtError",
    "GapJwtExpiredError",
    "GapJwtSignatureError",
    "GapRedactor",
    "ReceiptVerificationResult",
    "active_ed25519_backend",
    "b58decode",
    "b58encode",
    "base64url_decode",
    "base64url_encode",
    "blake3_hash",
    "blake3_hex",
    "blake3_keyed_hash",
    "blake3_keyed_u64",
    "build_gap_pair_uri",
    "build_jwks_document",
    "build_merkle_tree_and_proof",
    "build_snapshot_cache_envelope",
    "build_unsigned_execution_receipt",
    "canonical_args_hash",
    "canonical_result_hash",
    "clamp_error_message",
    "compute_lan_sas_code",
    "compute_persisted_sha256",
    "compute_snapshot_cache_key",
    "derive_ed25519_seed_from_secret",
    "derive_lan_sas",
    "ed25519_public_key_from_private",
    "ed25519_sign",
    "ed25519_verify",
    "export_ed25519_privkey_pem",
    "export_ed25519_pubkey_jwk",
    "export_ed25519_pubkey_pem",
    "generate_ed25519_keypair",
    "inspect_receipt_proofs",
    "jcs_dumps",
    "load_ed25519_privkey_pem",
    "load_ed25519_pubkey_jwk",
    "load_ed25519_pubkey_pem",
    "load_ed25519_signing_key",
    "load_or_generate_signing_key",
    "multibase_b58_decode",
    "multibase_b58_encode",
    "parse_gap_pair_uri",
    "pseudonymize_actor",
    "sign_approval_proof",
    "sign_approval_proof_v2",
    "sign_audit_anchor_v2",
    "sign_eddsa_jwt",
    "sign_execution_receipt_eddsa_jcs_2022",
    "verify_approval_proof",
    "verify_approval_proof_v2",
    "verify_audit_anchor_v2",
    "verify_eddsa_jwt",
    "verify_execution_receipt",
    "verify_merkle_inclusion",
    "verify_receipt",
    "verify_snapshot_cache_envelope",
    "wrap_untrusted_envelope",
]
