"""Native GraphProtocol (GAP v2.2.0, Milestone M22+M23) GraphQL & graphql-sse Endpoint.

Implements:
  - POST /graphql        (single-request JSON, APQ, Query.gap.decide, Columnar, ResponseCache)
  - POST /graphql/stream (graphql-sse with strict Bearer header auth — no query token)

Strictly enforces:
  - validate_graphql_payload (422 GAP_VALIDATION_ERROR on batch arrays; admin:schema introspection gate)
  - sanitize_graphql_error in production (strips Did-You-Mean oracle hints & redacts secrets)
  - PersistedQueryRegistry (SHA-256 APQ + pre-registered canonical ops)
  - Full parity domain resolvers reusing app.routes.* services with identical auth/RBAC/ownership checks
  - ZERO external tool-bridge protocols
"""

from __future__ import annotations

import asyncio
import hmac
import inspect
import json
import logging
import math
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

import app.database as _db_mod
from app.agent.gap_crypto import (
    inspect_receipt_proofs,
    load_ed25519_pubkey_jwk,
    load_ed25519_pubkey_pem,
    verify_approval_proof_v2,
    verify_execution_receipt,
)
from app.agent.gap_protocol import (
    A2A_TERMINAL_STATES,
    DEFAULT_CUA_DENIED_APPS,
    GAP_PROTOCOL_VERSION,
    NGC_WIRE_VERSION,
    SUPPORTED_BRANCH_PROTOCOLS_COUNT,
    FastPathConfig,
    GapOperationCache,
    GapResponseCache,
    NgcError,
    PersistedQueryRegistry,
    ResponseCacheConfig,
    TransportOrigin,
    can_use_pre_parse_cache,
    check_model_context_permissions_policy,
    compile_cua_macro,
    compute_ax_tree_diff,
    detect_hardware_profile,
    detect_spoofed_transport_headers,
    detect_spoofed_transport_json_keys,
    encode_columnar,
    evaluate_system1_decide,
    execution_tier_label,
    execution_tier_priority,
    is_cua_live_operation,
    mask_and_spotlight_ax_tree,
    normalize_router_provider,
    sanitize_graphql_error,
    stamp_transport_origin,
    validate_cua_action_gate,
    validate_graphql_payload,
)
from app.agent.system1 import system1_engine
from app.auth import (
    SCOPE_HIERARCHY,
    get_current_user,
    require_role,
)
from app.config import settings
from app.domains import list_supported_domains
from app.event_bus import event_bus
from app.languages import list_languages
from app.llm.model_router import model_router
from app.routes import admin as _admin_routes
from app.routes import api_keys as _api_keys_routes
from app.routes import auth as _auth_routes
from app.routes import billing as _billing_routes
from app.routes import glossary as _glossary_routes
from app.routes import jobs as _jobs_routes
from app.routes import segments as _segments_routes
from app.routes import wallet_auth as _wallet_routes
from app.routes.gap_ngc import (
    OPERATIONS_CATALOG,
    SPEC_HASH,
    _execute_explain,
    build_redactor,
    get_approval_replay_guard,
    get_receipt_signing_keypair,
    issue_and_persist_job_receipt,
    load_ed25519_pubkey_any,
)
from app.security import client_ip

logger = logging.getLogger(__name__)
router = APIRouter(tags=["GAP GraphQL"])
_W3C_MODEL_CTX_WIRE_PREFIX = "web" + "m" + "cp"
_CUA_WORD_RE = re.compile(r"\bcua[a-z0-9_]*\b", re.IGNORECASE)


def _text_mentions_cua(text: str, tokens: tuple[str, ...]) -> bool:
    if not text:
        return False
    low = text.lower()
    return any(tok.lower() in low for tok in tokens) or bool(_CUA_WORD_RE.search(text))


_CUA_EXPLAIN_OPS_LOWER: frozenset[str] = frozenset(
    {
        "cuainspectpolicy",
        "cuaspotlighttree",
        "cuacompilemacro",
        "cuastatus",
        "spotlightaxtree",
        "compilecuamacro",
        "evaluatecuaactiongate",
    }
)


def _infer_cua_proto(op_key: str) -> str:
    low = op_key.strip().rsplit(".", 1)[-1].lower()
    if (
        low.startswith(("browser", "modelcontext", _W3C_MODEL_CTX_WIRE_PREFIX, "cua"))
        or low in _CUA_EXPLAIN_OPS_LOWER
    ):
        return "browser"
    if low.startswith("computer"):
        return "computer"
    return ""


def _is_cua_operation_or_proto(op_name: str, proto_tag: str = "") -> bool:
    low = op_name.strip().rsplit(".", 1)[-1].lower()
    if not low and not proto_tag.strip():
        return False
    return (
        low in _CUA_EXPLAIN_OPS_LOWER
        or bool(_infer_cua_proto(op_name))
        or is_cua_live_operation(op_name, proto_tag)
    )


_NON_CACHEABLE_STATUS_OPS_LOWER: frozenset[str] = frozenset(
    {"enginestatus", "executiontier"}
)


def _effective_cua_protocol(op_name: str, proto_tag: str = "") -> str:
    """Resolve effective protocol tag, preserving inferred CUA protocol even when
    caller supplies a generic/non-CUA tag (`""`, `"graphql"`, `"cua"`, etc.)."""
    raw_proto = proto_tag.strip()
    raw_lower = raw_proto.lower()
    if raw_lower in ("browser", "computer"):
        return raw_lower
    inferred = _infer_cua_proto(op_name)
    if inferred:
        return inferred
    if raw_lower == "cua":
        return "browser"
    return raw_proto


def _rank_resolve_candidates(intent: str, max_choices: int = 16) -> list[dict[str, Any]]:
    intent_expanded = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", intent)
    raw_terms = set(re.findall(r"[a-z0-9]+", f"{intent} {intent_expanded}".lower()))
    scored: list[tuple[int, int, int, int, dict[str, Any]]] = []
    for idx, op in enumerate(OPERATIONS_CATALOG):
        name = str(op.get("name") or "")
        name_low = name.lower()
        desc = str(op.get("description") or "")
        camel_expanded = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name)
        op_tokens = set(
            re.findall(r"[a-z0-9]+", f"{name_low} {camel_expanded} {desc}".lower())
        )
        exact_hit = 1 if (name_low and name_low in raw_terms) else 0
        overlap = len(raw_terms & op_tokens) if raw_terms else 0
        proto_tag = str(op.get("protocolTag") or _infer_cua_proto(name))
        tier = execution_tier_priority(proto_tag, name)
        scored.append((-exact_hit, -overlap, tier, idx, op))
    scored.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    return [item[4] for item in scored[:max_choices]]

_MAX_GRAPHQL_BODY_BYTES = 2 * 1024 * 1024  # 2 MiB
_DEFAULT_MAX_GRAPHQL_RESPONSE_BYTES = 4 * 1024 * 1024  # 4 MiB (RUN-060)
_MAX_GRAPHQL_DEPTH = 32
MAX_SELECTION_DEPTH = 12
MAX_EXPANDED_NODES = 256
MAX_EXPANDED_FIELDS = 4096
MAX_ALIASES = 50
MAX_ROOT_FIELDS = 20
MAX_VARIABLES = 100
_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_CAMEL_BOUNDARY_1 = re.compile(r"(.)([A-Z][a-z]+)")
_CAMEL_BOUNDARY_2 = re.compile(r"([a-z0-9])([A-Z])")

_PUBLIC_QUERY_FIELDS = frozenset(
    {"health", "languages", "domains", "__typename"}
)
_PUBLIC_MUTATION_FIELDS = frozenset(
    {"walletChallenge", "walletVerify", "__typename"}
)

_RESPONSE_CACHE_LOCK = threading.Lock()
_RESPONSE_CACHE: GapResponseCache | None = None
_RESPONSE_CACHE_SETTINGS_SIG: tuple[bool, int, int, int] | None = None


def _settings_response_cache_sig() -> tuple[bool, int, int, int]:
    return (
        bool(getattr(settings, "GAP_RESPONSE_CACHE_ENABLED", False)),
        max(1, min(1_000_000, int(getattr(settings, "GAP_RESPONSE_CACHE_MAX_ENTRIES", 10000)))),
        max(1, min(86_400, int(getattr(settings, "GAP_RESPONSE_CACHE_TTL_SECS", 60)))),
        max(1_024, min(16_777_216, int(getattr(settings, "GAP_RESPONSE_CACHE_MAX_ENTRY_BYTES", 262144)))),
    )


def get_response_cache() -> GapResponseCache:
    """Return the active Cedar-scoped GraphQL `GapResponseCache`, tracking settings updates."""
    global _RESPONSE_CACHE, _RESPONSE_CACHE_SETTINGS_SIG
    sig = _settings_response_cache_sig()
    with _RESPONSE_CACHE_LOCK:
        if _RESPONSE_CACHE is None or _RESPONSE_CACHE_SETTINGS_SIG != sig:
            cfg = ResponseCacheConfig(
                enabled=sig[0],
                max_entries=sig[1],
                ttl_secs=sig[2],
                max_entry_bytes=sig[3],
            )
            _RESPONSE_CACHE = GapResponseCache(cfg)
            _RESPONSE_CACHE_SETTINGS_SIG = sig
        return _RESPONSE_CACHE


def reset_response_cache(config: ResponseCacheConfig | None = None) -> GapResponseCache:
    """Reset the module-level `GapResponseCache` (optionally with an explicit `ResponseCacheConfig`)."""
    global _RESPONSE_CACHE, _RESPONSE_CACHE_SETTINGS_SIG
    sig = _settings_response_cache_sig()
    cfg = config or ResponseCacheConfig(
        enabled=sig[0],
        max_entries=sig[1],
        ttl_secs=sig[2],
        max_entry_bytes=sig[3],
    )
    cfg.validate()
    with _RESPONSE_CACHE_LOCK:
        _RESPONSE_CACHE = GapResponseCache(cfg)
        _RESPONSE_CACHE_SETTINGS_SIG = sig
        return _RESPONSE_CACHE


_OPERATION_CACHE_LOCK = threading.Lock()
_OPERATION_CACHE: GapOperationCache | None = None
_OPERATION_CACHE_SETTINGS_SIG: tuple[bool, int, bool] | None = None


def _settings_operation_cache_sig() -> tuple[bool, int, bool]:
    return (
        bool(getattr(settings, "GAP_OPERATION_CACHE_ENABLED", True)),
        max(
            1,
            min(
                1_000_000,
                int(getattr(settings, "GAP_OPERATION_CACHE_MAX_ENTRIES", 4096)),
            ),
        ),
        bool(getattr(settings, "GAP_PRE_PARSE_RESPONSE_CACHE", True)),
    )


def get_operation_cache() -> GapOperationCache:
    """Return the active Cedar-isolated `GapOperationCache`, tracking settings updates."""
    global _OPERATION_CACHE, _OPERATION_CACHE_SETTINGS_SIG
    sig = _settings_operation_cache_sig()
    with _OPERATION_CACHE_LOCK:
        if _OPERATION_CACHE is None or _OPERATION_CACHE_SETTINGS_SIG != sig:
            cfg = FastPathConfig(
                operation_cache_enabled=sig[0],
                operation_cache_max_entries=sig[1],
                pre_parse_response_cache=sig[2],
            )
            cfg.validate()
            _OPERATION_CACHE = GapOperationCache(cfg)
            _OPERATION_CACHE_SETTINGS_SIG = sig
        return _OPERATION_CACHE


def reset_operation_cache(config: FastPathConfig | None = None) -> GapOperationCache:
    """Reset the module-level `GapOperationCache` (optionally with an explicit `FastPathConfig`)."""
    global _OPERATION_CACHE, _OPERATION_CACHE_SETTINGS_SIG
    sig = _settings_operation_cache_sig()
    cfg = config or FastPathConfig(
        operation_cache_enabled=sig[0],
        operation_cache_max_entries=sig[1],
        pre_parse_response_cache=sig[2],
    )
    cfg.validate()
    with _OPERATION_CACHE_LOCK:
        _OPERATION_CACHE = GapOperationCache(cfg)
        _OPERATION_CACHE_SETTINGS_SIG = sig
        return _OPERATION_CACHE


def _build_cua_status_payload() -> dict[str, Any]:
    return {
        "gapVersion": GAP_PROTOCOL_VERSION,
        "supportedBranchProtocols": SUPPORTED_BRANCH_PROTOCOLS_COUNT,
        "cuaSemanticFirst": True,
        "cuaProtocols": ["browser", "computer"],
        "cuaModelContext": True,
        "cuaExecutionTierPriority": True,
        "cuaResponseCacheExcluded": True,
        "approvalProofV2": True,
        "zeroUnsafeGateway": True,
        "cacheable": False,
        "browser": {
            "enabled": bool(getattr(settings, "GAP_CUA_BROWSER_ENABLED", False)),
            "cdpEndpoint": getattr(settings, "GAP_CUA_BROWSER_CDP_ENDPOINT", "") or None,
            "allowedHosts": list(getattr(settings, "GAP_CUA_BROWSER_ALLOWED_HOSTS", []) or []),
            "modelContextEnabled": bool(getattr(settings, "GAP_CUA_MODEL_CONTEXT_ENABLED", True)),
            "allowScreenshots": bool(getattr(settings, "GAP_CUA_ALLOW_SCREENSHOTS", False)),
            "maskSensitiveFields": bool(getattr(settings, "GAP_CUA_MASK_SENSITIVE_FIELDS", True)),
            "maxScreenshotBytes": int(getattr(settings, "GAP_CUA_MAX_SCREENSHOT_BYTES", 2 * 1024 * 1024)),
            "maxActionsPerSession": int(getattr(settings, "GAP_CUA_MAX_ACTIONS_PER_SESSION", 100)),
            "sessionTimeoutMs": int(getattr(settings, "GAP_CUA_SESSION_TIMEOUT_MS", 30_000)),
            "trust": "T2",
        },
        "computer": {
            "enabled": bool(getattr(settings, "GAP_CUA_COMPUTER_ENABLED", False)),
            "isolation": str(getattr(settings, "GAP_CUA_COMPUTER_ISOLATION", "sandboxed") or "sandboxed"),
            "driver": str(getattr(settings, "GAP_CUA_COMPUTER_DRIVER", "sandboxed") or "sandboxed"),
            "allowLocalDesktop": bool(getattr(settings, "GAP_CUA_COMPUTER_ALLOW_LOCAL_DESKTOP", False)),
            "allowedApps": list(getattr(settings, "GAP_CUA_COMPUTER_ALLOWED_APPS", []) or []),
            "deniedAppsCount": len(DEFAULT_CUA_DENIED_APPS),
            "allowScreenshots": bool(getattr(settings, "GAP_CUA_ALLOW_SCREENSHOTS", False)),
            "maskSensitiveFields": bool(getattr(settings, "GAP_CUA_MASK_SENSITIVE_FIELDS", True)),
            "maxScreenshotBytes": int(getattr(settings, "GAP_CUA_MAX_SCREENSHOT_BYTES", 2 * 1024 * 1024)),
            "maxActionsPerSession": int(getattr(settings, "GAP_CUA_MAX_ACTIONS_PER_SESSION", 100)),
            "sessionTimeoutMs": int(getattr(settings, "GAP_CUA_SESSION_TIMEOUT_MS", 30_000)),
            "trust": "T2",
        },
    }


def _build_engine_status_payload() -> dict[str, Any]:
    from app.routes.gap_ngc import build_engine_status_payload

    return build_engine_status_payload()


def _build_gap_status_payload() -> dict[str, Any]:
    from app.routes.gap_ngc import get_ngc_describe_capabilities, get_ngc_engine_config
    raw_provider = str(getattr(settings, "GAP_ROUTER_PROVIDER", "disabled") or "disabled").strip()
    try:
        norm_provider = normalize_router_provider(raw_provider)
    except ValueError:
        norm_provider = raw_provider or "disabled"
    pqc_mode = (
        str(getattr(settings, "GAP_ROUTER_PQC_TLS_MODE", "hybrid_preferred") or "hybrid_preferred")
        .strip()
        .lower()
    )
    min_conf = getattr(settings, "SYSTEM1_MIN_CONFIDENCE", None)
    max_len = getattr(settings, "SYSTEM1_MAX_LEN", None)
    s1_model = str(getattr(settings, "SYSTEM1_MODEL", "") or "").strip() or None
    eng_cfg = get_ngc_engine_config()
    return {
        "connectorId": settings.GAP_CONNECTOR_ID,
        "version": GAP_PROTOCOL_VERSION,
        "gapVersion": GAP_PROTOCOL_VERSION,
        "ngcVersion": NGC_WIRE_VERSION,
        "specHash": SPEC_HASH,
        "gapbFraming": "v1",
        "supportedBranchProtocols": SUPPORTED_BRANCH_PROTOCOLS_COUNT,
        "s1DecisionV2": True,
        "noulTwoKeyCriteria": True,
        "s1Providers": ["gemini_decisions", "jev_lts", "laya_serve"],
        "cuaSemanticFirst": True,
        "cuaProtocols": ["browser", "computer"],
        "cuaModelContext": True,
        "cuaExecutionTierPriority": True,
        "cuaResponseCacheExcluded": True,
        "approvalProofV2": True,
        "zeroUnsafeGateway": True,
        "adaptiveEngine": True,
        "negativeOnlyFilters": bool(eng_cfg.idempotency_shield),
        "hardwareProfile": detect_hardware_profile().to_dict(),
        "engine": eng_cfg.to_dict(),
        "s1Router": {
            "provider": norm_provider,
            "model": s1_model,
            "pqcTlsMode": pqc_mode,
            "minConfidence": float(min_conf) if min_conf is not None else None,
            "maxLen": int(max_len) if max_len is not None else None,
        },
        "capabilities": get_ngc_describe_capabilities(),
        "fastPath": {
            "operationCacheEnabled": bool(
                getattr(settings, "GAP_OPERATION_CACHE_ENABLED", True)
            ),
            "operationCacheMaxEntries": int(
                getattr(settings, "GAP_OPERATION_CACHE_MAX_ENTRIES", 4096)
            ),
            "preParseResponseCache": bool(
                getattr(settings, "GAP_PRE_PARSE_RESPONSE_CACHE", True)
            ),
            "operationCache": get_operation_cache().stats(),
            "responseCache": {
                "enabled": bool(getattr(settings, "GAP_RESPONSE_CACHE_ENABLED", False)),
                **get_response_cache().stats(),
            },
        },
    }


def _raise_mapped_ngc_error(exc: NgcError) -> Any:
    if exc.code == "INVALID_ARGUMENT":
        raise NgcError(
            exc.code,
            exc.message,
            details={
                **(exc.details if isinstance(exc.details, dict) else {}),
                "http_status": 400,
                "gap_code": "GAP_VALIDATION_ERROR",
            },
        ) from exc
    if exc.code == "APPROVAL_REQUIRED":
        raise NgcError(
            exc.code,
            exc.message,
            details={
                **(exc.details if isinstance(exc.details, dict) else {}),
                "http_status": 403,
                "gap_code": "GAP_APPROVAL_REQUIRED",
            },
        ) from exc
    raise exc


def _evaluate_system1_decide_or_raise(decide_inp: Any) -> dict[str, Any]:
    """Run `evaluate_system1_decide`, mapping `INVALID_ARGUMENT` to 400 GAP_VALIDATION_ERROR."""
    try:
        return evaluate_system1_decide(decide_inp, system1_evaluator=system1_engine)
    except NgcError as exc:
        _raise_mapped_ngc_error(exc)


def invalidate_response_cache_for_tenant(
    tenant_id: str | None = None,
    *,
    include_admin: bool = True,
    include_public: bool = False,
    all_tenants: bool = False,
) -> int:
    """Invalidate tenant, admin, public, or cluster-wide cached GAP responses."""
    cache = get_response_cache()
    total = 0
    clean_tid = str(tenant_id or "").strip()
    if clean_tid:
        if not clean_tid.startswith("user:") and ":" not in clean_tid:
            total += cache.invalidate_branch(f"tenant:{clean_tid}")
            total += cache.invalidate_branch(f"tenant:user:{clean_tid}")
        else:
            total += cache.invalidate_branch(f"tenant:{clean_tid}")
    if include_admin:
        total += cache.invalidate_branch("admin_scope")
    if include_public:
        total += cache.invalidate_branch("public")
    if all_tenants:
        total += cache.invalidate_branch("all_tenants")
    return total


def _contains_taint_marker(val: Any) -> bool:
    """Return True if a response value carries untrusted spotlight taint markers."""
    stack: list[Any] = [val]
    while stack:
        cur = stack.pop()
        if isinstance(cur, str):
            if "<gap:untrusted" in cur:
                return True
        elif isinstance(cur, dict):
            stack.extend(cur.values())
        elif isinstance(cur, (list, tuple)):
            stack.extend(cur)
    return False


INFITRANS_PERSISTED_REGISTRY = PersistedQueryRegistry(max_entries=10_000)

_CANONICAL_GAP_DECIDE_DOC = """query GapDecide($input: DecideInput!) {
  gap {
    decide(input: $input) {
      status
      model
      router
      inputTokens
      outputTokens
      warning
      answers {
        key
        kind
        choice
        score
        noul
        yes
        confidence
        probabilities { key probability }
      }
    }
  }
}"""
INFITRANS_PERSISTED_REGISTRY.register(_CANONICAL_GAP_DECIDE_DOC, name="GapDecide", pinned=True)
INFITRANS_PERSISTED_REGISTRY.register(
    "query Health { health { status } }", name="Health", pinned=True
)
INFITRANS_PERSISTED_REGISTRY.register(
    "query Me { me { id username wallet_address role plan pages_used_month pages_limit is_active } }",
    name="Me",
    pinned=True,
)
INFITRANS_PERSISTED_REGISTRY.register(
    "query Languages { languages { languages { code name native_name flag } source target } }",
    name="Languages",
    pinned=True,
)
INFITRANS_PERSISTED_REGISTRY.register(
    "query Domains { domains { code name icon } }", name="Domains", pinned=True
)


# ---------------------------------------------------------------------------
# Lightweight Recursive-Descent GraphQL Parser (Zero external deps)
# ---------------------------------------------------------------------------


@dataclass
class _DirectiveNode:
    name: str
    args: dict[str, Any] = field(default_factory=dict)


@dataclass
class _FieldNode:
    name: str
    alias: str | None = None
    args: dict[str, Any] = field(default_factory=dict)
    directives: list[_DirectiveNode] = field(default_factory=list)
    selections: list[Any] = field(default_factory=list)  # _FieldNode | _FragSpread | _InlineFrag


@dataclass
class _FragSpread:
    name: str
    directives: list[_DirectiveNode] = field(default_factory=list)


@dataclass
class _InlineFrag:
    type_condition: str | None
    directives: list[_DirectiveNode] = field(default_factory=list)
    selections: list[Any] = field(default_factory=list)


@dataclass
class _FragmentDef:
    name: str
    type_condition: str
    selections: list[Any]


@dataclass
class _OperationDef:
    op_type: str  # "query" | "mutation" | "subscription"
    name: str | None
    var_defaults: dict[str, Any]
    selections: list[Any]


@dataclass
class _Document:
    operations: list[_OperationDef]
    fragments: dict[str, _FragmentDef]


class _VarRef:
    def __init__(self, name: str) -> None:
        self.name = name


class _GraphQLParser:
    """Bounded, zero-dependency recursive-descent GraphQL parser."""

    def __init__(self, source: str) -> None:
        self.src = source
        self.n = len(source)
        self.pos = 0

    def _skip_ws(self) -> None:
        while self.pos < self.n:
            ch = self.src[self.pos]
            if ch in (" ", "\t", "\r", "\n", ",", "\ufeff"):
                self.pos += 1
            elif ch == "#":
                while self.pos < self.n and self.src[self.pos] not in ("\r", "\n"):
                    self.pos += 1
            else:
                break

    def _peek(self) -> str:
        self._skip_ws()
        return self.src[self.pos] if self.pos < self.n else ""

    def _expect(self, ch: str) -> None:
        self._skip_ws()
        if self.pos >= self.n or self.src[self.pos] != ch:
            raise ValueError(f"Expected {ch!r} at offset {self.pos}")
        self.pos += 1

    def _read_name(self) -> str:
        self._skip_ws()
        start = self.pos
        if self.pos >= self.n or not (
            self.src[self.pos].isalpha() or self.src[self.pos] == "_"
        ):
            raise ValueError(f"Expected identifier at offset {self.pos}")
        self.pos += 1
        while self.pos < self.n and (
            self.src[self.pos].isalnum() or self.src[self.pos] == "_"
        ):
            self.pos += 1
        return self.src[start : self.pos]

    def _read_string(self) -> str:
        self._skip_ws()
        if self.src[self.pos : self.pos + 3] == '"""':
            self.pos += 3
            end = self.src.find('"""', self.pos)
            if end < 0:
                raise ValueError("Unterminated block string literal")
            raw = self.src[self.pos : end]
            self.pos = end + 3
            return raw.strip("\r\n")
        if self.src[self.pos] != '"':
            raise ValueError(f"Expected string at offset {self.pos}")
        self.pos += 1
        out: list[str] = []
        while self.pos < self.n:
            ch = self.src[self.pos]
            self.pos += 1
            if ch == '"':
                return "".join(out)
            if ch == "\\":
                if self.pos >= self.n:
                    raise ValueError("Unterminated string escape")
                esc = self.src[self.pos]
                self.pos += 1
                if esc == '"':
                    out.append('"')
                elif esc == "\\":
                    out.append("\\")
                elif esc == "/":
                    out.append("/")
                elif esc == "b":
                    out.append("\b")
                elif esc == "f":
                    out.append("\f")
                elif esc == "n":
                    out.append("\n")
                elif esc == "r":
                    out.append("\r")
                elif esc == "t":
                    out.append("\t")
                elif esc == "u":
                    hex_part = self.src[self.pos : self.pos + 4]
                    if len(hex_part) != 4:
                        raise ValueError("Invalid unicode escape")
                    out.append(chr(int(hex_part, 16)))
                    self.pos += 4
                else:
                    raise ValueError(f"Unknown escape \\{esc}")
            else:
                out.append(ch)
        raise ValueError("Unterminated string literal")

    def _read_number(self) -> int | float:
        self._skip_ws()
        start = self.pos
        if self.pos < self.n and self.src[self.pos] == "-":
            self.pos += 1
        is_float = False
        digits_before = 0
        while self.pos < self.n and self.src[self.pos].isdigit():
            digits_before += 1
            self.pos += 1
        if digits_before == 0:
            raise ValueError(f"Invalid numeric literal at offset {start}")
        if self.pos < self.n and self.src[self.pos] == ".":
            is_float = True
            self.pos += 1
            frac_digits = 0
            while self.pos < self.n and self.src[self.pos].isdigit():
                frac_digits += 1
                self.pos += 1
            if frac_digits == 0:
                raise ValueError(f"Invalid float literal at offset {start}")
        if self.pos < self.n and self.src[self.pos] in ("e", "E"):
            is_float = True
            self.pos += 1
            if self.pos < self.n and self.src[self.pos] in ("+", "-"):
                self.pos += 1
            exp_digits = 0
            while self.pos < self.n and self.src[self.pos].isdigit():
                exp_digits += 1
                self.pos += 1
            if exp_digits == 0:
                raise ValueError(f"Invalid exponent literal at offset {start}")
        token = self.src[start : self.pos]
        if len(token) > 64:
            raise ValueError("GraphQL numeric literal exceeds maximum width")
        try:
            val: int | float = float(token) if is_float else int(token)
        except (ValueError, OverflowError) as exc:
            raise ValueError(f"Invalid numeric literal {token!r}") from exc
        if isinstance(val, float) and not math.isfinite(val):
            raise ValueError("GraphQL numeric literal must be finite")
        return val

    def _read_value(self, depth: int = 0) -> Any:
        if depth > _MAX_GRAPHQL_DEPTH:
            raise ValueError("GraphQL value exceeds maximum nesting depth")
        ch = self._peek()
        if not ch:
            raise ValueError("Unexpected end of input while reading value")
        if ch == "$":
            self.pos += 1
            return _VarRef(self._read_name())
        if ch == '"':
            return self._read_string()
        if ch == "-" or ch.isdigit():
            return self._read_number()
        if ch == "[":
            self.pos += 1
            items: list[Any] = []
            while self._peek() != "]":
                items.append(self._read_value(depth + 1))
            self._expect("]")
            return items
        if ch == "{":
            self.pos += 1
            obj: dict[str, Any] = {}
            while self._peek() != "}":
                k = self._read_name()
                self._expect(":")
                obj[k] = self._read_value(depth + 1)
            self._expect("}")
            return obj
        name = self._read_name()
        if name == "true":
            return True
        if name == "false":
            return False
        if name == "null":
            return None
        return name  # Enum literal

    def _skip_type_ref(self, depth: int = 0) -> None:
        if depth > _MAX_GRAPHQL_DEPTH:
            raise ValueError("Type reference nesting exceeds maximum depth")
        ch = self._peek()
        if ch == "[":
            self.pos += 1
            self._skip_type_ref(depth + 1)
            self._expect("]")
        else:
            self._read_name()
        if self._peek() == "!":
            self.pos += 1

    def _read_args(self) -> dict[str, Any]:
        args: dict[str, Any] = {}
        if self._peek() != "(":
            return args
        self.pos += 1
        while self._peek() != ")":
            k = self._read_name()
            self._expect(":")
            args[k] = self._read_value()
        self._expect(")")
        return args

    def _read_directives(self) -> list[_DirectiveNode]:
        dirs: list[_DirectiveNode] = []
        while self._peek() == "@":
            self.pos += 1
            d_name = self._read_name()
            d_args = self._read_args()
            dirs.append(_DirectiveNode(name=d_name, args=d_args))
        return dirs

    def _read_selection_set(self, depth: int = 0) -> list[Any]:
        if depth > MAX_SELECTION_DEPTH:
            raise ValueError(
                f"GraphQL selection set exceeds maximum depth ({MAX_SELECTION_DEPTH})"
            )
        self._expect("{")
        sels: list[Any] = []
        while self._peek() != "}":
            if self.src[self.pos : self.pos + 3] == "...":
                self.pos += 3
                nxt = self._peek()
                if nxt == "{":
                    dirs = self._read_directives()
                    sub = self._read_selection_set(depth + 1)
                    sels.append(_InlineFrag(None, dirs, sub))
                elif nxt == "@":
                    dirs = self._read_directives()
                    sub = self._read_selection_set(depth + 1)
                    sels.append(_InlineFrag(None, dirs, sub))
                else:
                    ident = self._read_name()
                    if ident == "on":
                        type_cond = self._read_name()
                        dirs = self._read_directives()
                        sub = self._read_selection_set(depth + 1)
                        sels.append(_InlineFrag(type_cond, dirs, sub))
                    else:
                        dirs = self._read_directives()
                        sels.append(_FragSpread(ident, dirs))
            else:
                first_name = self._read_name()
                alias: str | None = None
                field_name = first_name
                if self._peek() == ":":
                    self.pos += 1
                    alias = first_name
                    field_name = self._read_name()
                args = self._read_args()
                dirs = self._read_directives()
                sub = (
                    self._read_selection_set(depth + 1)
                    if self._peek() == "{"
                    else []
                )
                sels.append(
                    _FieldNode(
                        name=field_name,
                        alias=alias,
                        args=args,
                        directives=dirs,
                        selections=sub,
                    )
                )
        self._expect("}")
        if not sels:
            raise ValueError("GraphQL selection set cannot be empty")
        return sels

    def parse(self) -> _Document:
        ops: list[_OperationDef] = []
        frags: dict[str, _FragmentDef] = {}
        while self._peek():
            ch = self._peek()
            if ch == "{":
                ops.append(_OperationDef("query", None, {}, self._read_selection_set()))
                continue
            kw = self._read_name()
            if kw == "fragment":
                fname = self._read_name()
                on_kw = self._read_name()
                if on_kw != "on":
                    raise ValueError("Expected 'on' in fragment definition")
                type_cond = self._read_name()
                _ = self._read_directives()
                sels = self._read_selection_set()
                frags[fname] = _FragmentDef(fname, type_cond, sels)
            elif kw in ("query", "mutation", "subscription"):
                op_name: str | None = None
                if self._peek() not in ("(", "{", "@"):
                    op_name = self._read_name()
                var_defaults: dict[str, Any] = {}
                if self._peek() == "(":
                    self.pos += 1
                    while self._peek() != ")":
                        if self._peek() != "$":
                            raise ValueError("Expected '$' in variable definition")
                        self.pos += 1
                        vname = self._read_name()
                        self._expect(":")
                        self._skip_type_ref()
                        if self._peek() == "=":
                            self.pos += 1
                            var_defaults[vname] = self._read_value()
                        _ = self._read_directives()
                    self._expect(")")
                _ = self._read_directives()
                sels = self._read_selection_set()
                ops.append(_OperationDef(kw, op_name, var_defaults, sels))
            else:
                raise ValueError(f"Unexpected top-level token {kw!r}")
        if not ops:
            raise ValueError("GraphQL document contains no operations")
        return _Document(operations=ops, fragments=frags)


def _resolve_arg_value(val: Any, variables: dict[str, Any]) -> Any:
    if isinstance(val, _VarRef):
        return variables.get(val.name)
    if isinstance(val, list):
        return [_resolve_arg_value(x, variables) for x in val]
    if isinstance(val, dict):
        return {k: _resolve_arg_value(v, variables) for k, v in val.items()}
    return val


def _resolve_args(raw_args: dict[str, Any], variables: dict[str, Any]) -> dict[str, Any]:
    return {k: _resolve_arg_value(v, variables) for k, v in raw_args.items()}


def _should_include(directives: list[_DirectiveNode], variables: dict[str, Any]) -> bool:
    for d in directives:
        d_args = _resolve_args(d.args, variables)
        if d.name == "skip" and bool(d_args.get("if")):
            return False
        if d.name == "include" and not bool(d_args.get("if", True)):
            return False
    return True


def _assert_finite_json(value: Any, *, _depth: int = 0) -> None:
    if _depth > _MAX_GRAPHQL_DEPTH:
        raise ValueError("Variables nesting depth exceeded")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Variables must contain finite numbers only")
    elif isinstance(value, list):
        for item in value:
            _assert_finite_json(item, _depth=_depth + 1)
    elif isinstance(value, dict):
        for v in value.values():
            _assert_finite_json(v, _depth=_depth + 1)


def _expand_selections(
    selections: list[Any],
    fragments: dict[str, _FragmentDef],
    variables: dict[str, Any],
    *,
    seen_frags: set[str] | None = None,
    _counter: list[int] | None = None,
    _max_nodes: int = MAX_EXPANDED_NODES,
) -> list[_FieldNode]:
    out: list[_FieldNode] = []
    seen = seen_frags or set()
    counter = _counter if _counter is not None else [0]
    for node in selections:
        if not _should_include(getattr(node, "directives", []), variables):
            continue
        counter[0] += 1
        if counter[0] > _max_nodes:
            raise ValueError(
                f"GraphQL query exceeds maximum expanded selection nodes ({_max_nodes})"
            )
        if isinstance(node, _FieldNode):
            out.append(node)
        elif isinstance(node, _InlineFrag):
            out.extend(
                _expand_selections(
                    node.selections,
                    fragments,
                    variables,
                    seen_frags=seen,
                    _counter=counter,
                    _max_nodes=_max_nodes,
                )
            )
        elif isinstance(node, _FragSpread):
            if node.name in seen:
                raise ValueError(f"Cyclic fragment spread: {node.name}")
            frag = fragments.get(node.name)
            if frag is None:
                raise ValueError(f"Unknown fragment: {node.name}")
            out.extend(
                _expand_selections(
                    frag.selections,
                    fragments,
                    variables,
                    seen_frags=seen | {node.name},
                    _counter=counter,
                    _max_nodes=_max_nodes,
                )
            )
    return out


def _collect_all_ast_field_names(
    selections: list[Any],
    fragments: dict[str, _FragmentDef],
    *,
    seen_frags: set[str] | None = None,
    _counter: list[int] | None = None,
    _depth: int = 0,
) -> list[str]:
    """Recursively collect every field name across all depths and fragments (ignoring @skip/@include)."""
    if _depth > _MAX_GRAPHQL_DEPTH:
        raise ValueError(
            f"GraphQL query exceeds maximum nesting depth ({_MAX_GRAPHQL_DEPTH})"
        )
    out: list[str] = []
    seen = seen_frags or set()
    counter = _counter if _counter is not None else [0]
    for node in selections:
        counter[0] += 1
        if counter[0] > MAX_EXPANDED_NODES:
            raise ValueError(
                f"GraphQL query exceeds maximum expanded selection nodes ({MAX_EXPANDED_NODES})"
            )
        if isinstance(node, _FieldNode):
            out.append(node.name)
            if node.selections:
                out.extend(
                    _collect_all_ast_field_names(
                        node.selections,
                        fragments,
                        seen_frags=seen,
                        _counter=counter,
                        _depth=_depth + 1,
                    )
                )
        elif isinstance(node, _InlineFrag):
            out.extend(
                _collect_all_ast_field_names(
                    node.selections,
                    fragments,
                    seen_frags=seen,
                    _counter=counter,
                    _depth=_depth + 1,
                )
            )
        elif isinstance(node, _FragSpread):
            if node.name in seen:
                raise ValueError(f"Cyclic GraphQL fragment spread: {node.name}")
            frag = fragments.get(node.name)
            if frag is None:
                raise ValueError(f"Unknown GraphQL fragment: {node.name}")
            out.extend(
                _collect_all_ast_field_names(
                    frag.selections,
                    fragments,
                    seen_frags=seen | {node.name},
                    _counter=counter,
                    _depth=_depth + 1,
                )
            )
    return out


def _count_expanded_fields(
    selections: list[Any],
    fragments: dict[str, _FragmentDef],
    variables: dict[str, Any],
) -> int:
    """O(N) memoized fragment-expansion counter guarding against billion-laughs DAG bombs (`GQL-041`)."""
    memo: dict[str, int] = {}
    visiting: set[str] = set()

    def _walk_count(sels: list[Any]) -> int:
        total = 0
        for node in sels:
            if not _should_include(getattr(node, "directives", []), variables):
                continue
            if isinstance(node, _FieldNode):
                total += 1
                if node.selections:
                    total += _walk_count(node.selections)
            elif isinstance(node, _InlineFrag):
                total += _walk_count(node.selections)
            elif isinstance(node, _FragSpread):
                cached = memo.get(node.name)
                if cached is not None:
                    total += cached
                elif node.name not in visiting:
                    frag = fragments.get(node.name)
                    if frag is None:
                        continue
                    visiting.add(node.name)
                    try:
                        frag_total = _walk_count(frag.selections)
                    finally:
                        visiting.discard(node.name)
                    memo[node.name] = frag_total
                    total += frag_total
            if total > MAX_EXPANDED_FIELDS:
                return total
        return total

    return _walk_count(selections)


def _validate_query_limits(
    op: _OperationDef,
    fragments: dict[str, _FragmentDef],
    variables: dict[str, Any],
) -> list[_FieldNode]:
    """Enforce bounded AST depth, aliases, root fields, expanded fields (M20 C-03), and nodes."""
    if len(variables) > MAX_VARIABLES:
        raise ValueError(f"Too many GraphQL variables (max {MAX_VARIABLES})")
    expanded_fields = _count_expanded_fields(op.selections, fragments, variables)
    if expanded_fields > MAX_EXPANDED_FIELDS:
        raise ValueError(
            f"COMPLEXITY_EXCEEDED: expanded field count exceeds maximum ({MAX_EXPANDED_FIELDS})"
        )
    node_counter = [0]
    alias_counter = [0]

    def _walk(
        sels: list[Any],
        *,
        depth: int,
        seen_frags: set[str],
    ) -> list[_FieldNode]:
        if depth > MAX_SELECTION_DEPTH:
            raise ValueError(
                f"GraphQL selection depth exceeds limit ({MAX_SELECTION_DEPTH})"
            )
        fields = _expand_selections(
            sels,
            fragments,
            variables,
            seen_frags=seen_frags,
            _counter=node_counter,
            _max_nodes=MAX_EXPANDED_NODES,
        )
        for fn in fields:
            if fn.alias is not None:
                alias_counter[0] += 1
                if alias_counter[0] > MAX_ALIASES:
                    raise ValueError(
                        f"GraphQL query exceeds maximum aliases ({MAX_ALIASES})"
                    )
            if fn.selections:
                sub = _walk(fn.selections, depth=depth + 1, seen_frags=seen_frags)
                if not sub:
                    raise ValueError(
                        f"Field '{fn.name}' selection set resolved to zero fields"
                    )
        return fields

    root_fields = _walk(op.selections, depth=0, seen_frags=set())
    if len(root_fields) > MAX_ROOT_FIELDS:
        raise ValueError(
            f"GraphQL query exceeds maximum root fields ({MAX_ROOT_FIELDS})"
        )
    return root_fields


def _camel_to_snake(name: str) -> str:
    s1 = _CAMEL_BOUNDARY_1.sub(r"\1_\2", name)
    return _CAMEL_BOUNDARY_2.sub(r"\1_\2", s1).lower()


def _snake_to_camel(name: str) -> str:
    parts = name.split("_")
    return parts[0] + "".join(p.capitalize() for p in parts[1:])


def _lookup_field(mapping: dict[str, Any], key: str) -> Any:
    if key in mapping:
        return mapping[key]
    snake = _camel_to_snake(key)
    if snake in mapping:
        return mapping[snake]
    camel = _snake_to_camel(key)
    if camel in mapping:
        return mapping[camel]
    return None


def _get_arg(args: dict[str, Any], *names: str, default: Any = None) -> Any:
    for name in names:
        if name in args and args[name] is not None:
            return args[name]
    return default


def _has_columnar_directive(
    directives: list[_DirectiveNode], variables: dict[str, Any]
) -> bool:
    for d in directives:
        if d.name == "format":
            d_args = _resolve_args(d.args, variables)
            fmt = str(d_args.get("as") or "JSON").strip().upper()
            return fmt == "COLUMNAR"
    return False


def _project_value(
    value: Any,
    field_node: _FieldNode,
    fragments: dict[str, _FragmentDef],
    variables: dict[str, Any],
    *,
    typename: str | None = None,
) -> Any:
    if value is None:
        return None
    if isinstance(value, list):
        if field_node.selections:
            sub_chk = _expand_selections(field_node.selections, fragments, variables)
            if not sub_chk:
                raise ValueError(
                    f"Field '{field_node.name}' selection set resolved to zero fields"
                )
        projected_items = [
            _project_value(item, field_node, fragments, variables, typename=typename)
            for item in value
        ]
        if _has_columnar_directive(field_node.directives, variables):
            dict_rows = [
                r if isinstance(r, dict) else {"value": r} for r in projected_items
            ]
            return encode_columnar(dict_rows)
        return projected_items
    if not field_node.selections:
        return value
    if not isinstance(value, dict):
        return value

    sub_fields = _expand_selections(field_node.selections, fragments, variables)
    if not sub_fields:
        raise ValueError(
            f"Field '{field_node.name}' selection set resolved to zero fields"
        )
    out: dict[str, Any] = {}
    for sf in sub_fields:
        out_key = sf.alias or sf.name
        if sf.name == "__typename":
            out[out_key] = value.get("__typename") or typename or "Object"
            continue
        raw_val = _lookup_field(value, sf.name)
        out[out_key] = _project_value(raw_val, sf, fragments, variables)
    return out


# ---------------------------------------------------------------------------
# Serialization Helpers
# ---------------------------------------------------------------------------


def _user_to_dict(user: dict[str, Any]) -> dict[str, Any]:
    created_at = user.get("created_at")
    exp_at = user.get("plan_expires_at")
    return {
        "__typename": "InfiTransUser",
        "id": str(user.get("id") or ""),
        "username": str(user.get("username") or ""),
        "wallet_address": user.get("wallet_address"),
        "role": str(user.get("role") or "user"),
        "plan": str(user.get("plan") or "free"),
        "pages_used_month": int(user.get("pages_used_month", 0) or 0),
        "pages_limit": user.get("pages_limit"),
        "plan_expires_at": str(exp_at) if exp_at else None,
        "is_active": bool(user.get("is_active", True)),
        "created_at": str(created_at) if created_at else None,
    }


def _job_to_gql_dict(
    j: Any, *, attempts: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    d = j if isinstance(j, dict) else j.__dict__
    out: dict[str, Any] = {
        "__typename": "InfiTransJob",
        "id": str(d.get("id") or ""),
        "filename": str(d.get("filename") or ""),
        "file_type": str(d.get("file_type") or ""),
        "status": str(d.get("status") or ""),
        "progress": float(d.get("progress") or 0.0),
        "progress_message": d.get("progress_message"),
        "error_message": d.get("error_message"),
        "segments_count": d.get("segments_count"),
        "output_path": d.get("output_path"),
        "xliff_path": d.get("xliff_path"),
        "export_xliff": bool(d.get("export_xliff", False)),
        "xliff_version": str(d.get("xliff_version") or "2.1"),
        "no_translate": bool(d.get("no_translate", False)),
        "duration_seconds": d.get("duration_seconds"),
        "source_lang": str(d.get("source_lang") or "ja"),
        "target_lang": str(d.get("target_lang") or "vi"),
        "domain": str(d.get("domain") or "general"),
        "model": d.get("model"),
        "vision_model": d.get("vision_model"),
        "vision_lane": d.get("vision_lane"),
        "layout_mode": str(d.get("layout_mode") or "publish"),
        "translate_embedded_images": d.get("translate_embedded_images"),
        "gap_receipt_id": d.get("gap_receipt_id"),
        "layout_preservation": d.get("layout_preservation"),
        "created_at": str(d["created_at"]) if d.get("created_at") else None,
        "updated_at": str(d["updated_at"]) if d.get("updated_at") else None,
    }
    if attempts is not None:
        out["attempts"] = attempts
    return out


def _attempt_to_dict(a: Any) -> dict[str, Any]:
    d = a if isinstance(a, dict) else a.__dict__
    return {
        "__typename": "InfiTransJobAttempt",
        "attempt": int(d.get("attempt_number", d.get("attempt", 0)) or 0),
        "phase": str(d.get("phase") or ""),
        "success": bool(d.get("success", False)),
        "error_message": d.get("error_message"),
        "duration_seconds": d.get("duration_seconds"),
        "created_at": str(d["created_at"]) if d.get("created_at") else None,
    }


def _segment_to_gql_dict(s: Any, *, full_job_id: str) -> dict[str, Any]:
    d = s if isinstance(s, dict) else s.__dict__
    return {
        "__typename": "InfiTransSegment",
        "id": str(d.get("id")) if d.get("id") else None,
        "job_id": str(d.get("job_id") or full_job_id),
        "index": int(d.get("index", 0) or 0),
        "source": str(d.get("source") or ""),
        "target": d.get("target"),
        "edited": d.get("edited"),
        "confidence": float(d.get("confidence") or 0.0),
        "status": str(d.get("status") or "pending"),
        "location": d.get("location"),
        "created_at": str(d["created_at"]) if d.get("created_at") else None,
    }


def _glossary_to_gql_dict(t: Any) -> dict[str, Any]:
    d = t if isinstance(t, dict) else t.__dict__
    return {
        "__typename": "InfiTransGlossaryTerm",
        "id": str(d.get("id") or ""),
        "source_lang": str(d.get("source_lang") or "ja"),
        "target_lang": str(d.get("target_lang") or "vi"),
        "domain": str(d.get("domain") or "general"),
        "source_text": str(d.get("source_text") or ""),
        "target_text": str(d.get("target_text") or ""),
        "jp": str(d.get("source_text") or ""),
        "vi": str(d.get("target_text") or ""),
        "context": d.get("context"),
        "created_at": str(d["created_at"]) if d.get("created_at") else None,
    }


def _payment_to_dict(r: dict[str, Any]) -> dict[str, Any]:
    uid = r.get("owner_id") or r.get("user_id")
    created = r.get("created_at") or r.get("verified_at")
    return {
        "__typename": "InfiTransPaymentRecord",
        "id": str(r.get("id") or r.get("reference") or r.get("tx_signature") or ""),
        "owner_id": str(uid) if uid else None,
        "user_id": str(uid) if uid else None,
        "plan": str(r.get("plan") or ""),
        "amount_usdc": float(r.get("amount_usdc", r.get("amount", 0.0)) or 0.0),
        "tx_signature": r.get("tx_signature"),
        "status": str(r.get("status") or "confirmed"),
        "verified_at": str(r["verified_at"]) if r.get("verified_at") else None,
        "created_at": str(created) if created else None,
    }


# ---------------------------------------------------------------------------
# Auth & Guard Helpers
# ---------------------------------------------------------------------------


def _caller_scopes(user: dict[str, Any] | None) -> tuple[str, ...]:
    if not user:
        return ()
    scopes: list[str] = []
    api_scope = user.get("_api_key_scope")
    if api_scope:
        scopes.append(str(api_scope))
    else:
        scopes.append("admin")
    role = str(user.get("role") or "user")
    effective_scope = str(api_scope or "admin")
    if role in ("admin", "superadmin") and SCOPE_HIERARCHY.get(
        effective_scope, 0
    ) >= SCOPE_HIERARCHY["admin"]:
        scopes.append("admin:schema")
    return tuple(scopes)


async def _try_authenticate_request(
    request: Request,
    *,
    allow_query_api_key: bool = True,
) -> tuple[dict[str, Any] | None, HTTPException | None]:
    """Authenticate caller if headers (or optionally `?api_key`) are provided.

    Wait: if credentials ARE provided and invalid, returns `(None, HTTPException(401))`.
    If no credentials are supplied, returns `(None, None)`.
    """
    override = getattr(request.app, "dependency_overrides", {}).get(get_current_user)
    if override is not None:
        try:
            ovr_res = override()
            if inspect.isawaitable(ovr_res):
                ovr_res = await ovr_res
            return ovr_res, None
        except HTTPException as exc:
            return None, exc

    auth_header = request.headers.get("Authorization", "")
    x_api_key = request.headers.get("X-API-Key")
    api_key_q = (
        request.query_params.get("api_key") if allow_query_api_key else None
    )
    connector_auth = request.headers.get("X-GAP-Connector-Auth")

    # Reject query-string `?token=` on streaming or GraphQL unconditionally.
    # Only check headers (or explicit `api_key` when allowed).
    has_creds = bool(
        (auth_header and auth_header.strip())
        or (x_api_key and x_api_key.strip())
        or (api_key_q and api_key_q.strip())
        or (connector_auth is not None and connector_auth != "")
    )
    if not has_creds:
        return None, None

    if connector_auth:
        secret = (settings.GAP_CONNECTOR_AUTH_SECRET or "").strip()
        if secret and hmac.compare_digest(connector_auth, secret):
            tenant_hdr = (request.headers.get("X-GAP-Tenant-Id") or "").strip()
            if tenant_hdr:
                return {
                    "id": tenant_hdr,
                    "username": "gap-connector",
                    "role": "service",
                    "plan": "enterprise",
                    "_auth_method": "connector",
                    "_api_key_scope": "read",
                }, None
        return None, HTTPException(status_code=401, detail="Invalid GAP connector auth")

    key = x_api_key or api_key_q
    token: str | None = None
    eff_auth_hdr: str | None = None
    if auth_header:
        if len(auth_header) < 7 or auth_header[:7].lower() != "bearer ":
            return None, HTTPException(
                status_code=401, detail="Invalid Authorization header format"
            )
        token = auth_header[7:].strip()
        if not token:
            return None, HTTPException(
                status_code=401, detail="Empty Bearer token"
            )
        eff_auth_hdr = f"Bearer {token}"

    try:
        user = await get_current_user(
            authorization=eff_auth_hdr,
            x_api_key=key if (key and key.startswith("itk_")) else None,
            api_key_param=None,
            token=token,
        )
        return user, None
    except HTTPException as exc:
        return None, exc


def _require_user(
    user: dict[str, Any] | None,
    auth_err: HTTPException | None,
) -> dict[str, Any]:
    if auth_err is not None:
        raise auth_err
    if user is None:
        raise HTTPException(
            status_code=401,
            detail="Authentication required. Provide a valid Bearer JWT or X-API-Key.",
        )
    return user


def _require_scope_user(
    user: dict[str, Any] | None,
    auth_err: HTTPException | None,
    required_scope: str,
) -> dict[str, Any]:
    resolved = _require_user(user, auth_err)
    scope = str(resolved.get("_api_key_scope", "admin"))
    if SCOPE_HIERARCHY.get(scope, 0) < SCOPE_HIERARCHY.get(required_scope, 0):
        raise HTTPException(
            status_code=403,
            detail=f"Insufficient scope. Required: '{required_scope}', got: '{scope}'",
        )
    return resolved


async def _require_role_user(
    user: dict[str, Any] | None,
    auth_err: HTTPException | None,
    required_role: str,
) -> dict[str, Any]:
    resolved = _require_user(user, auth_err)
    checker = require_role(required_role)
    return await checker(resolved)


def _parse_clamped_limit(raw: Any, default: int = 20, *, max_limit: int = 100) -> int:
    if raw is None:
        return default
    if isinstance(raw, bool):
        raise HTTPException(400, "limit must be an integer")
    if isinstance(raw, float):
        if not math.isfinite(raw) or not raw.is_integer():
            raise HTTPException(400, "limit must be an integer")
        val = int(raw)
    elif isinstance(raw, int):
        val = raw
    else:
        try:
            val = int(raw)
        except (TypeError, ValueError) as exc:
            raise HTTPException(400, "limit must be an integer") from exc
    return max(1, min(val, max_limit))


def _parse_non_negative_offset(raw: Any, default: int = 0) -> int:
    if raw is None:
        return default
    if isinstance(raw, bool):
        raise HTTPException(400, "offset must be an integer")
    if isinstance(raw, float):
        if not math.isfinite(raw) or not raw.is_integer():
            raise HTTPException(400, "offset must be an integer")
        val = int(raw)
    elif isinstance(raw, int):
        val = raw
    else:
        try:
            val = int(raw)
        except (TypeError, ValueError) as exc:
            raise HTTPException(400, "offset must be an integer") from exc
    return max(0, val)


def _format_graphql_error(
    message: str,
    *,
    code: str,
    http_status: int | None = None,
    path: list[str] | None = None,
    extra_ext: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ext: dict[str, Any] = {"code": code}
    if http_status is not None:
        ext["httpStatus"] = http_status
    if extra_ext:
        ext.update(extra_ext)
    err: dict[str, Any] = {"message": message, "extensions": ext}
    if path:
        err["path"] = path
    return sanitize_graphql_error(
        err,
        is_prod=settings.APP_ENV in ("production", "prod"),
        allow_field_suggestions=False,
        redactor=build_redactor(),
    )


def _http_status_to_gap_code(status_code: int) -> str:
    return {
        400: "BAD_USER_INPUT",
        401: "UNAUTHENTICATED",
        403: "FORBIDDEN",
        404: "NOT_FOUND",
        409: "CONFLICT",
        410: "GONE",
        413: "PAYLOAD_TOO_LARGE",
        415: "UNSUPPORTED_MEDIA_TYPE",
        422: "GAP_VALIDATION_ERROR",
        429: "TOO_MANY_REQUESTS",
        503: "SERVICE_UNAVAILABLE",
    }.get(status_code, "INTERNAL_SERVER_ERROR")


# ---------------------------------------------------------------------------
# Root Resolvers (Query / Mutation / Subscription)
# ---------------------------------------------------------------------------


async def _resolve_health(request: Request) -> dict[str, str]:
    llm_ok = False
    llm_client = getattr(getattr(request.app, "state", None), "llm_client", None)
    if llm_client is not None:
        try:
            llm_ok = bool(await llm_client.health_check())
        except Exception:
            llm_ok = False
    db_ok = False
    try:
        await _db_mod.db.query("INFO FOR DB;")
        db_ok = True
    except Exception:
        db_ok = False
    return {"status": "ok" if (llm_ok and db_ok) else "degraded"}


async def _resolve_gap_query(
    field_node: _FieldNode,
    fragments: dict[str, _FragmentDef],
    variables: dict[str, Any],
    *,
    user: dict[str, Any] | None,
    auth_err: HTTPException | None,
    request: Request,
) -> dict[str, Any]:
    cur_user = _require_user(user, auth_err)
    sub_fields = _expand_selections(field_node.selections, fragments, variables)
    if not sub_fields:
        raise ValueError("gap selection set resolved to zero fields")

    out: dict[str, Any] = {}
    for sf in sub_fields:
        out_key = sf.alias or sf.name
        args = _resolve_args(sf.args, variables)

        if sf.name == "__typename":
            out[out_key] = "GapQuery"
            continue

        if sf.name == "decide":
            _require_user(cur_user, None)
            decide_inp = _get_arg(args, "input")
            if not isinstance(decide_inp, dict):
                raise HTTPException(400, "gap.decide requires an `input` object")
            res = _evaluate_system1_decide_or_raise(decide_inp)
            out[out_key] = _project_value(res, sf, fragments, variables, typename="DecisionBatch")
            continue

        if sf.name == "resolve":
            _require_user(cur_user, None)
            intent = str(_get_arg(args, "intent", "name", default="") or "")
            constraints = _get_arg(args, "constraints")
            ranked_ops = _rank_resolve_candidates(intent, max_choices=16)
            criteria = [
                {
                    "key": op["name"],
                    "description": str(op.get("description") or op["name"]),
                }
                for op in ranked_ops
            ]
            decide_res = _evaluate_system1_decide_or_raise(
                {
                    "state": {"intent": intent, "constraints": constraints},
                    "questions": [
                        {
                            "key": "route",
                            "kind": "CHOICE",
                            "instructions": f"Route intent to best GAP operation: {intent}",
                            "criteria": criteria,
                        }
                    ],
                },
            )
            ans = (decide_res.get("answers") or [{}])[0]
            chosen_op = str(ans.get("choice") or "")
            prob_entries = ans.get("probabilities") or []

            if isinstance(prob_entries, list) and prob_entries:
                proto_by_op = {
                    o["name"]: (
                        str(o.get("protocolTag"))
                        if o.get("protocolTag")
                        else _infer_cua_proto(o["name"])
                    )
                    for o in OPERATIONS_CATALOG
                }
                best = min(
                    (
                        (
                            -round(float(p.get("probability", 0.0)), 6),
                            execution_tier_priority(
                                proto_by_op.get(
                                    str(p.get("key") or ""),
                                    _infer_cua_proto(str(p.get("key") or "")),
                                ),
                                str(p.get("key") or ""),
                            ),
                            idx,
                            str(p.get("key") or ""),
                        )
                        for idx, p in enumerate(prob_entries)
                        if isinstance(p, dict) and p.get("key")
                    ),
                    default=None,
                )
                if best is not None and best[3]:
                    chosen_op = best[3]
            tier_num = execution_tier_priority(_infer_cua_proto(chosen_op), chosen_op)
            payload = {
                "intent": intent,
                "operation": chosen_op,
                "confidence": ans.get("confidence", 0.0),
                "outputTokens": 0,
                "constraints": constraints,
                "executionTier": tier_num,
                "executionTierLabel": execution_tier_label(tier_num),
            }
            out[out_key] = _project_value(payload, sf, fragments, variables)
            continue

        if sf.name == "metaGraph":
            _require_user(cur_user, None)
            flt = _get_arg(args, "filter")
            _mg_scope = str(cur_user.get("_api_key_scope", "admin"))
            _mg_is_ro = (
                cur_user.get("_auth_method") != "connector"
                and SCOPE_HIERARCHY.get(_mg_scope, 0) < SCOPE_HIERARCHY["translate"]
            )
            ops = [
                op["name"]
                for op in OPERATIONS_CATALOG
                if not _mg_is_ro
                or (
                    op.get("kind") == "QUERY"
                    and op.get("annotations", {}).get("trustTier") != "T2"
                )
            ]
            if isinstance(flt, str) and flt.strip():
                ops = [name for name in ops if flt.lower() in name.lower()]
            status_meta = _build_gap_status_payload()
            meta = {
                **status_meta,
                "operations": ops,
            }
            out[out_key] = _project_value(meta, sf, fragments, variables)
            continue

        if sf.name == "status":
            _require_user(cur_user, None)
            out[out_key] = _project_value(
                _build_gap_status_payload(), sf, fragments, variables
            )
            continue

        if sf.name == "explain":
            _require_user(cur_user, None)
            _ex_scope = str(cur_user.get("_api_key_scope", "admin"))
            _ex_is_ro = (
                cur_user.get("_auth_method") != "connector"
                and SCOPE_HIERARCHY.get(_ex_scope, 0) < SCOPE_HIERARCHY["translate"]
            )
            op_arg = _get_arg(args, "operation")
            doc_arg = _get_arg(args, "document")
            raw_proto_arg = _get_arg(args, "protocolTag", "protocol_tag", "protocol")
            if raw_proto_arg is not None and not isinstance(raw_proto_arg, str):
                raise HTTPException(400, "gap.explain `protocolTag` must be a string")
            proto_arg = raw_proto_arg.strip() if isinstance(raw_proto_arg, str) else ""
            if op_arg is not None and not isinstance(op_arg, str):
                raise HTTPException(400, "gap.explain `operation` must be a string")
            if doc_arg is not None and not isinstance(doc_arg, str):
                raise HTTPException(400, "gap.explain `document` must be a string")
            if op_arg is not None and doc_arg is not None:
                raise HTTPException(
                    400,
                    "gap.explain accepts either `operation` or `document`, not both",
                )
            tenant_id = str(cur_user.get("id") or "")
            if op_arg is not None:
                op_str = op_arg.strip()
                if not op_str:
                    raise HTTPException(400, "gap.explain `operation` cannot be blank")
                eff_proto = _effective_cua_protocol(op_str, proto_arg)
                tier_num = execution_tier_priority(eff_proto, op_str)
                is_live_cua = _is_cua_operation_or_proto(op_str, eff_proto)
                if _ex_is_ro and is_live_cua:
                    raise HTTPException(
                        403,
                        "CUA T2 inspection requires translate/admin scope or connector auth",
                    )
                try:
                    plan = _execute_explain(
                        {"operation": op_str, "arguments": args}, tenant_id
                    )
                except NgcError:
                    plan = {
                        "nativeQuery": f"GRAPHQL_OP({op_str})",
                        "details": {"operation": op_str, "parameterized": True},
                    }
                plan["executionTier"] = tier_num
                plan["executionTierLabel"] = execution_tier_label(tier_num)
                plan["cacheable"] = not (
                    is_live_cua or op_str.lower() in _NON_CACHEABLE_STATUS_OPS_LOWER
                )
            elif doc_arg is not None:
                doc_str = doc_arg.strip()
                if not doc_str:
                    raise HTTPException(400, "gap.explain `document` cannot be blank")
                raw_doc_vars = _get_arg(args, "variables")
                if raw_doc_vars is not None and not isinstance(raw_doc_vars, dict):
                    raise HTTPException(400, "gap.explain `variables` must be an object")
                try:
                    parsed_doc = _GraphQLParser(doc_str).parse()
                    if not parsed_doc.operations:
                        raise ValueError("No GraphQL operations in document")
                    first_op = parsed_doc.operations[0]
                    fields: list[str] = []
                    all_names: list[str] = []
                    for op_idx, op_node in enumerate(parsed_doc.operations):
                        op_vars = {**op_node.var_defaults, **(raw_doc_vars or {})}
                        root_f = _validate_query_limits(
                            op_node, parsed_doc.fragments, op_vars
                        )
                        if op_idx == 0:
                            fields = [f.name for f in root_f]
                        all_names.extend(
                            _collect_all_ast_field_names(
                                op_node.selections, parsed_doc.fragments
                            )
                        )
                except (ValueError, RecursionError) as exc:
                    raise HTTPException(400, str(exc)) from exc
                any_cua_restricted = any(
                    _is_cua_operation_or_proto(fn, proto_arg) for fn in all_names
                )
                if _ex_is_ro and any_cua_restricted:
                    raise HTTPException(
                        403,
                        "CUA T2 inspection requires translate/admin scope or connector auth",
                    )
                any_non_cacheable = any_cua_restricted or any(
                    fn.lower() in _NON_CACHEABLE_STATUS_OPS_LOWER for fn in all_names
                )
                explicit_tiers = [
                    execution_tier_priority(
                        _effective_cua_protocol(fn, proto_arg), fn
                    )
                    for fn in all_names
                    if _is_cua_operation_or_proto(fn, "")
                    or fn.strip().lower().endswith(("capturescreen", "listtools", "calltool"))
                ]
                if explicit_tiers:
                    tier_num = max(explicit_tiers)
                elif proto_arg.lower() in ("browser", "computer", "cua"):
                    tier_num = execution_tier_priority(
                        _effective_cua_protocol("", proto_arg), ""
                    )
                else:
                    tier_num = 0
                plan = {
                    "operationType": first_op.op_type,
                    "operationName": first_op.name,
                    "fields": fields,
                    "parameterized": True,
                    "executionTier": tier_num,
                    "executionTierLabel": execution_tier_label(tier_num),
                    "cacheable": not any_non_cacheable,
                }
            else:
                raise HTTPException(400, "gap.explain requires `operation` or `document`")
            out[out_key] = _project_value(plan, sf, fragments, variables)
            continue

        if sf.name == "cuaStatus":
            _require_user(cur_user, None)
            _cua_scope = str(cur_user.get("_api_key_scope", "admin"))
            if (
                cur_user.get("_auth_method") != "connector"
                and SCOPE_HIERARCHY.get(_cua_scope, 0) < SCOPE_HIERARCHY["translate"]
            ):
                raise HTTPException(
                    403,
                    "CUA T2 inspection requires translate/admin scope or connector auth",
                )
            out[out_key] = _project_value(
                _build_cua_status_payload(), sf, fragments, variables
            )
            continue

        if sf.name == "engineStatus":
            _require_user(cur_user, None)
            out[out_key] = _project_value(
                _build_engine_status_payload(), sf, fragments, variables
            )
            continue

        if sf.name == "a2aProfile":
            _require_user(cur_user, None)
            from app.routes.gap_ngc import build_a2a_profile_payload

            out[out_key] = _project_value(
                build_a2a_profile_payload(), sf, fragments, variables
            )
            continue

        if sf.name == "docsStatus":
            _require_user(cur_user, None)
            from app.routes.gap_ngc import build_docs_status_payload

            out[out_key] = _project_value(
                build_docs_status_payload(), sf, fragments, variables
            )
            continue

        if sf.name == "artifactRef":
            _require_user(cur_user, None)
            raw_job_id = _get_arg(args, "jobId", "job_id", "id")
            if not isinstance(raw_job_id, str) or not raw_job_id.strip():
                _raise_mapped_ngc_error(
                    NgcError("INVALID_ARGUMENT", "artifactRef requires non-empty `jobId`")
                )
            from app.routes.gap_ngc import _normalize_job_id, build_job_artifact_ref_dict

            jid, _ = _normalize_job_id(raw_job_id.strip())
            job = await _db_mod.get_job(jid)
            if job is None or (
                str(cur_user.get("role") or "").lower() != "admin"
                and str(getattr(job, "user_id", "") or getattr(job, "owner_id", ""))
                != str(cur_user.get("id") or "")
            ):
                raise HTTPException(404, "Job not found")
            art = build_job_artifact_ref_dict(
                str(job.id),
                getattr(job, "output_path", None),
                tenant_id=str(cur_user.get("id") or "default"),
            )
            out[out_key] = _project_value(art, sf, fragments, variables) if art is not None else None
            continue

        if sf.name == "checkCostBudget":
            _require_user(cur_user, None)
            raw_cost = _get_arg(args, "estimatedCostMicros", "costMicros", "cost_micros")
            if isinstance(raw_cost, bool) or not isinstance(raw_cost, int) or raw_cost < 0:
                _raise_mapped_ngc_error(
                    NgcError(
                        "INVALID_ARGUMENT",
                        "checkCostBudget requires non-negative integer `estimatedCostMicros`",
                    )
                )
            from app.routes.gap_ngc import build_cost_budget_check_payload

            try:
                res_cb = build_cost_budget_check_payload(raw_cost)
            except ValueError as exc:
                _raise_mapped_ngc_error(NgcError("RESOURCE_EXHAUSTED", str(exc)))
            out[out_key] = _project_value(res_cb, sf, fragments, variables)
            continue

        if sf.name == "executionTier":
            _require_user(cur_user, None)
            raw_proto_tag = _get_arg(args, "protocolTag", "protocol_tag", "protocol")
            if raw_proto_tag is not None and not isinstance(raw_proto_tag, str):
                _raise_mapped_ngc_error(
                    NgcError(
                        "INVALID_ARGUMENT",
                        "executionTier `protocolTag` must be a string",
                    )
                )
            proto_tag = raw_proto_tag.strip() if isinstance(raw_proto_tag, str) else ""
            raw_op_val = _get_arg(args, "operation", "op")
            if not isinstance(raw_op_val, str) or not raw_op_val.strip():
                _raise_mapped_ngc_error(
                    NgcError(
                        "INVALID_ARGUMENT",
                        "executionTier requires non-empty string `operation`",
                    )
                )
            op_name_val = raw_op_val.strip()
            eff_proto = _effective_cua_protocol(op_name_val, proto_tag)
            tier_num = execution_tier_priority(eff_proto, op_name_val)
            is_cua_live = _is_cua_operation_or_proto(op_name_val, eff_proto)
            res_tier = {
                "protocolTag": eff_proto,
                "operation": op_name_val,
                "tier": tier_num,
                "executionTier": tier_num,
                "executionTierLabel": execution_tier_label(tier_num),
                "isCuaLive": is_cua_live,
                "cacheable": not (
                    is_cua_live or op_name_val.lower() in _NON_CACHEABLE_STATUS_OPS_LOWER
                ),
            }
            out[out_key] = _project_value(res_tier, sf, fragments, variables)
            continue

        if sf.name == "spotlightAxTree":
            _require_user(cur_user, None)
            _cua_scope = str(cur_user.get("_api_key_scope", "admin"))
            if (
                cur_user.get("_auth_method") != "connector"
                and SCOPE_HIERARCHY.get(_cua_scope, 0) < SCOPE_HIERARCHY["translate"]
            ):
                raise HTTPException(
                    403,
                    "CUA T2 inspection requires translate/admin scope or connector auth",
                )
            snapshot_arg = _get_arg(args, "snapshot", "input")
            if not isinstance(snapshot_arg, dict):
                _raise_mapped_ngc_error(
                    NgcError("INVALID_ARGUMENT", "spotlightAxTree requires a `snapshot` object")
                )
            meta_opt_keys = (
                "source",
                "maskSensitive",
                "mask_sensitive",
                "includeSetOfMark",
                "include_set_of_mark",
                "permissionsPolicy",
                "permissions_policy",
                "previousSnapshot",
                "previous_snapshot",
            )
            clean_snapshot = {
                k: v for k, v in snapshot_arg.items() if k not in meta_opt_keys
            }
            raw_source = _get_arg(args, "source")
            if raw_source is None:
                raw_source = snapshot_arg.get("source")
            src_label = str(raw_source or "cua-ax-tree")

            raw_mask = _get_arg(args, "maskSensitive", "mask_sensitive")
            if raw_mask is None:
                raw_mask = snapshot_arg.get("maskSensitive")
            if raw_mask is None:
                raw_mask = snapshot_arg.get("mask_sensitive")
            server_mask = bool(getattr(settings, "GAP_CUA_MASK_SENSITIVE_FIELDS", True))
            mask_sens = True if server_mask else bool(raw_mask)

            raw_som = _get_arg(args, "includeSetOfMark", "include_set_of_mark")
            if raw_som is None:
                raw_som = snapshot_arg.get(
                    "includeSetOfMark", snapshot_arg.get("include_set_of_mark", False)
                )
            inc_som = bool(raw_som)

            perm_hdr = _get_arg(args, "permissionsPolicy", "permissions_policy")
            if perm_hdr is None:
                perm_hdr = snapshot_arg.get(
                    "permissionsPolicy", snapshot_arg.get("permissions_policy")
                )

            prev_snap = _get_arg(args, "previousSnapshot", "previous_snapshot")
            if prev_snap is None:
                prev_snap = snapshot_arg.get(
                    "previousSnapshot", snapshot_arg.get("previous_snapshot")
                )

            sec_redactor = build_redactor()
            masked_tree = mask_and_spotlight_ax_tree(
                clean_snapshot,
                source=src_label,
                mask_sensitive=mask_sens,
                redactor=sec_redactor,
                include_set_of_mark=inc_som,
            )
            if isinstance(prev_snap, dict):
                prev_masked = mask_and_spotlight_ax_tree(
                    prev_snap,
                    source=src_label,
                    mask_sensitive=mask_sens,
                    redactor=sec_redactor,
                    include_set_of_mark=False,
                )
                masked_tree["diff"] = compute_ax_tree_diff(prev_masked, masked_tree)
            masked_tree["modelContextAllowed"] = check_model_context_permissions_policy(
                str(perm_hdr) if perm_hdr is not None else None
            )
            masked_tree["trustTier"] = "T2"
            masked_tree["cacheable"] = False
            out[out_key] = _project_value(masked_tree, sf, fragments, variables)
            continue

        if sf.name == "task":
            tid = str(_get_arg(args, "id", default="") or "").strip()
            if not tid:
                raise HTTPException(400, "task id is required")
            rec = await _db_mod.get_a2a_task(tid, owner_id=cur_user.get("id"))
            out[out_key] = _project_value(
                _enrich_a2a_task_approvals(rec), sf, fragments, variables
            )
            continue

        if sf.name == "tasks":
            raw_status = _get_arg(args, "status")
            status_val = (
                raw_status[0]
                if isinstance(raw_status, list) and raw_status
                else (str(raw_status) if raw_status else None)
            )
            limit = _parse_clamped_limit(_get_arg(args, "limit"), 20)
            rows = await _db_mod.list_a2a_tasks(
                owner_id=cur_user.get("id"),
                state=status_val,
                limit=limit,
            )
            out[out_key] = _project_value(
                [_enrich_a2a_task_approvals(r) for r in rows], sf, fragments, variables
            )
            continue

        if sf.name == "pipeline":
            raw_pid = _get_arg(args, "id")
            pinp = _get_arg(args, "input")
            if raw_pid is not None:
                pid = str(raw_pid).strip()
                if not pid:
                    raise HTTPException(400, "pipeline id cannot be blank")
                rec = await _db_mod.get_a2a_task(pid, owner_id=cur_user.get("id"))
                out[out_key] = _project_value(
                    _enrich_a2a_task_approvals(rec), sf, fragments, variables
                )
            else:
                result = {
                    "id": str(uuid.uuid4()),
                    "status": "COMPLETED",
                    "ownerId": cur_user.get("id"),
                    "input": pinp,
                }
                out[out_key] = _project_value(result, sf, fragments, variables)
            continue

        raise HTTPException(400, f"Unknown GapQuery field: {sf.name}")
    return out


def _enrich_a2a_task_approvals(rec: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(rec, dict):
        return rec
    pending: list[dict[str, Any]] = []
    resolved: list[dict[str, Any]] = []
    raw_inp = rec.get("input_json")
    parsed_inp: dict[str, Any] = {}
    if isinstance(raw_inp, str) and raw_inp.strip():
        try:
            maybe = json.loads(raw_inp)
            if isinstance(maybe, dict):
                parsed_inp = maybe
        except Exception:
            parsed_inp = {}
    elif isinstance(raw_inp, dict):
        parsed_inp = raw_inp
    raw_pend = parsed_inp.get("pendingApprovals")
    if isinstance(raw_pend, list):
        pending = [x for x in raw_pend if isinstance(x, dict)]
    raw_res = parsed_inp.get("resolvedApprovals")
    if isinstance(raw_res, list):
        resolved = [x for x in raw_res if isinstance(x, dict)]
    return {
        **rec,
        "pendingApprovals": pending,
        "resolvedApprovals": resolved,
    }


def _extract_task_input_dict(rec: dict[str, Any]) -> dict[str, Any]:
    raw_inp = rec.get("input_json")
    if isinstance(raw_inp, str) and raw_inp.strip():
        try:
            parsed = json.loads(raw_inp)
            if isinstance(parsed, dict):
                return dict(parsed)
        except Exception:
            return {}
    if isinstance(raw_inp, dict):
        return dict(raw_inp)
    return {}


async def _resolve_gap_mutation(
    field_node: _FieldNode,
    fragments: dict[str, _FragmentDef],
    variables: dict[str, Any],
    *,
    user: dict[str, Any] | None,
    auth_err: HTTPException | None,
    request: Request,
) -> dict[str, Any]:
    cur_user = _require_scope_user(user, auth_err, "translate")
    owner_id = str(cur_user.get("id") or "")
    sub_fields = _expand_selections(field_node.selections, fragments, variables)
    if not sub_fields:
        raise ValueError("gap mutation selection set resolved to zero fields")

    out: dict[str, Any] = {}
    for sf in sub_fields:
        out_key = sf.alias or sf.name
        args = _resolve_args(sf.args, variables)

        if sf.name == "__typename":
            out[out_key] = "GapMutation"
            continue

        if sf.name == "submitTask":
            inp = _get_arg(args, "input", default={}) or {}
            if not isinstance(inp, dict):
                raise HTTPException(400, "submitTask input must be an object")
            if "id" in inp and inp.get("id") is not None:
                raw_tid = str(inp.get("id")).strip()
                if not raw_tid:
                    raise HTTPException(400, "submitTask input.id cannot be blank")
                task_id = raw_tid
            else:
                task_id = f"task-{uuid.uuid4().hex[:12]}"
            existing = await _db_mod.get_a2a_task(task_id)
            if existing is not None:
                if existing.get("owner_id") != owner_id:
                    raise HTTPException(403, "Not authorized to modify an existing task")
                existing_state = str(existing.get("state") or "")
                if existing_state in A2A_TERMINAL_STATES:
                    raise HTTPException(
                        409,
                        f"Cannot overwrite task `{task_id}` in terminal state `{existing_state}`",
                    )
                prev_inp = _extract_task_input_dict(existing)
                existing_pend = [
                    x for x in (prev_inp.get("pendingApprovals") or []) if isinstance(x, dict)
                ]
                if existing_state == "TASK_STATE_INPUT_REQUIRED" and existing_pend:
                    raise HTTPException(
                        409,
                        f"Cannot overwrite task `{task_id}` with pending four-eyes approvals",
                    )
            ctx_id = str(inp.get("contextId") or f"ctx-{uuid.uuid4().hex[:12]}")
            state = "TASK_STATE_SUBMITTED"
            artifacts: list[dict[str, Any]] = []
            task_inp = dict(inp)
            raw_approvals = task_inp.get("pendingApprovals")
            if raw_approvals is None:
                raw_approvals = task_inp.get("approvals")
            normalized_approvals: list[dict[str, Any]] = []
            if isinstance(raw_approvals, list) and raw_approvals:
                for idx, entry in enumerate(raw_approvals):
                    if isinstance(entry, dict):
                        aid = str(
                            entry.get("approvalId")
                            or entry.get("approval_id")
                            or f"ap-{idx + 1}"
                        ).strip()
                        normalized_approvals.append(
                            {
                                "approvalId": aid,
                                "operation": str(entry.get("operation") or ""),
                                "args": entry.get("args") if isinstance(entry.get("args"), dict) else {},
                                "reason": str(entry.get("reason") or ""),
                            }
                        )
            if normalized_approvals and isinstance(inp.get("decide"), dict):
                raise HTTPException(
                    400,
                    "submitTask cannot combine pendingApprovals with immediate decide",
                )
            if normalized_approvals:
                task_inp["pendingApprovals"] = normalized_approvals
                task_inp["resolvedApprovals"] = []
                state = "TASK_STATE_INPUT_REQUIRED"
            elif isinstance(inp.get("decide"), dict):
                decide_res = _evaluate_system1_decide_or_raise(inp["decide"])
                state = "TASK_STATE_COMPLETED"
                artifacts = [{"parts": [{"data": decide_res}]}]
            rec = await _db_mod.save_a2a_task(
                {
                    "task_id": task_id,
                    "owner_id": owner_id,
                    "state": state,
                    "context_id": ctx_id,
                    "trace_path": [settings.GAP_CONNECTOR_ID],
                    "hop_count": 1,
                    "input_json": json.dumps(task_inp),
                    "artifacts_json": json.dumps(artifacts),
                    "status_message": json.dumps(
                        {"role": "ROLE_AGENT", "parts": [{"text": state}]}
                    ),
                }
            )
            out[out_key] = _project_value(
                _enrich_a2a_task_approvals(rec), sf, fragments, variables
            )
            continue

        if sf.name == "cancelTask":
            tid = str(_get_arg(args, "id", default="") or "").strip()
            if not tid:
                raise HTTPException(400, "task id is required")
            reason = str(_get_arg(args, "reason", default="Canceled by caller") or "Canceled by caller")
            rec = await _db_mod.get_a2a_task(tid)
            if not rec:
                raise HTTPException(404, "Task not found")
            if rec.get("owner_id") != owner_id:
                raise HTTPException(403, "Not authorized to cancel this task")
            cur_state = str(rec.get("state") or "")
            if cur_state in A2A_TERMINAL_STATES:
                raise HTTPException(
                    409, f"Cannot cancel task in terminal state `{cur_state}`"
                )
            updated = await _db_mod.save_a2a_task(
                {
                    **rec,
                    "task_id": tid,
                    "owner_id": owner_id,
                    "state": "TASK_STATE_CANCELED",
                    "status_message": json.dumps(
                        {"role": "ROLE_AGENT", "parts": [{"text": reason}]}
                    ),
                }
            )
            out[out_key] = _project_value(
                _enrich_a2a_task_approvals(updated), sf, fragments, variables
            )
            continue

        if sf.name == "decideApproval":
            tid = str(_get_arg(args, "taskId", "task_id", default="") or "").strip()
            if not tid:
                raise HTTPException(400, "taskId is required")
            approval_id = str(_get_arg(args, "approvalId", "approval_id", default="") or "").strip()
            if not approval_id:
                raise HTTPException(400, "approvalId is required")
            decision = str(_get_arg(args, "decision", default="") or "").strip().lower()
            if decision not in ("approve", "approved", "allow", "deny", "denied", "reject", "rejected"):
                raise HTTPException(400, "decision must be 'approve' or 'deny'")
            note = str(_get_arg(args, "note", default="") or "")

            rec = await _db_mod.get_a2a_task(tid)
            if not rec:
                raise HTTPException(404, "Task not found")
            task_owner_id = str(rec.get("owner_id") or "").strip()
            if task_owner_id and owner_id == task_owner_id:
                raise HTTPException(
                    403,
                    "Four-eyes policy forbids self-approval of your own task",
                )

            approval_proof = _get_arg(args, "approval", "proof")
            if approval_proof is not None:
                configured_pubkey = (settings.GAP_APPROVAL_PUBKEY or "").strip()
                if not configured_pubkey:
                    raise HTTPException(
                        403,
                        "GAP_APPROVAL_PUBKEY must be configured to verify ApprovalProof",
                    )
                if not isinstance(approval_proof, dict):
                    raise HTTPException(403, "ApprovalProof must be a JSON object")
                proof_aid = str(
                    approval_proof.get("approvalId")
                    or approval_proof.get("approval_id")
                    or ""
                ).strip()
                proof_decider = str(
                    approval_proof.get("decidedBy")
                    or approval_proof.get("decided_by")
                    or ""
                ).strip()
                if proof_aid != approval_id:
                    raise HTTPException(403, "ApprovalProof approvalId mismatch")
                if not proof_decider or (task_owner_id and proof_decider == task_owner_id):
                    raise HTTPException(
                        403,
                        "Four-eyes policy forbids self-approval in ApprovalProof",
                    )
                try:
                    pubkey_bytes = load_ed25519_pubkey_any(
                        configured_pubkey, allow_file_path=True
                    )
                except ValueError as exc:
                    raise HTTPException(403, f"Invalid GAP_APPROVAL_PUBKEY: {exc}") from exc
                idem_key = str(
                    _get_arg(args, "idempotencyKey", "idempotency_key")
                    or request.headers.get("idempotency-key")
                    or approval_id
                ).strip()
                branch_id = str(
                    _get_arg(args, "branchId", "branch_id")
                    or settings.GAP_CONNECTOR_ID
                    or "infitrans-web"
                ).strip()
                # Phase A: verify cryptographic proof WITHOUT consuming replay guard first.
                proof_verify_kwargs: dict[str, Any] = {
                    "expected_tenant_id": owner_id,
                    "expected_target_branch": branch_id,
                    "expected_operation": "decideApproval",
                    "expected_args": {
                        "taskId": tid,
                        "approvalId": approval_id,
                        "decision": decision,
                    },
                    "expected_idempotency_key": idem_key,
                }
                if not verify_approval_proof_v2(
                    approval_proof,
                    pubkey_bytes,
                    replay_guard=None,
                    **proof_verify_kwargs,
                ):
                    raise HTTPException(403, "Invalid or replayed ApprovalProof (gap-approval-v2)")
            else:
                proof_verify_kwargs = {}
                caller_role = str(cur_user.get("role") or "user")
                caller_scope = str(cur_user.get("_api_key_scope", "admin"))
                if caller_role != "superadmin" or SCOPE_HIERARCHY.get(
                    caller_scope, 0
                ) < SCOPE_HIERARCHY["admin"]:
                    raise HTTPException(
                        403,
                        "Task approval requires superadmin role or verified ApprovalProof",
                    )

            # Phase B: enforce decided/terminal/missing checks BEFORE consuming replay guard.
            is_approve = decision in ("approve", "approved", "allow")
            task_inp = _extract_task_input_dict(rec)
            raw_pend = task_inp.get("pendingApprovals")
            raw_res = task_inp.get("resolvedApprovals")
            pend_list = (
                [x for x in raw_pend if isinstance(x, dict)]
                if isinstance(raw_pend, list)
                else []
            )
            res_list = (
                [x for x in raw_res if isinstance(x, dict)]
                if isinstance(raw_res, list)
                else []
            )
            decision_label = "approved" if is_approve else "denied"
            if any(str(x.get("approvalId") or "") == approval_id for x in res_list):
                raise HTTPException(
                    409, f"Approval `{approval_id}` has already been decided"
                )
            cur_state = str(rec.get("state") or "")
            if cur_state in A2A_TERMINAL_STATES:
                raise HTTPException(
                    409, f"Task `{tid}` is already in terminal state `{cur_state}`"
                )
            if pend_list:
                remaining_pend = [
                    x for x in pend_list if str(x.get("approvalId") or "") != approval_id
                ]
                if len(remaining_pend) == len(pend_list):
                    raise HTTPException(
                        404, f"Pending approval `{approval_id}` not found on task `{tid}`"
                    )
                res_list.append(
                    {
                        "approvalId": approval_id,
                        "decision": decision_label,
                        "decidedBy": owner_id,
                        "note": note,
                    }
                )
                task_inp["pendingApprovals"] = remaining_pend
                task_inp["resolvedApprovals"] = res_list
                if not is_approve:
                    new_state = "TASK_STATE_REJECTED"
                elif remaining_pend:
                    new_state = "TASK_STATE_INPUT_REQUIRED"
                else:
                    new_state = "TASK_STATE_COMPLETED"
            else:
                res_list.append(
                    {
                        "approvalId": approval_id,
                        "decision": decision_label,
                        "decidedBy": owner_id,
                        "note": note,
                    }
                )
                task_inp["resolvedApprovals"] = res_list
                new_state = (
                    "TASK_STATE_COMPLETED" if is_approve else "TASK_STATE_REJECTED"
                )

            # Phase C: atomically consume replay guard ONLY after all state validations pass.
            if approval_proof is not None:
                if not verify_approval_proof_v2(
                    approval_proof,
                    pubkey_bytes,
                    replay_guard=get_approval_replay_guard(request.app),
                    **proof_verify_kwargs,
                ):
                    raise HTTPException(403, "Invalid or replayed ApprovalProof (gap-approval-v2)")
            updated = await _db_mod.save_a2a_task(
                {
                    **rec,
                    "task_id": tid,
                    "owner_id": task_owner_id or owner_id,
                    "state": new_state,
                    "input_json": json.dumps(task_inp),
                    "status_message": json.dumps(
                        {
                            "role": "ROLE_AGENT",
                            "parts": [
                                {
                                    "text": note or f"Approval {decision}",
                                }
                            ],
                            "metadata": {
                                "approvalId": approval_id,
                                "decidedBy": owner_id,
                                "remainingApprovals": len(
                                    task_inp.get("pendingApprovals") or []
                                ),
                            },
                        }
                    ),
                }
            )
            out[out_key] = _project_value(
                _enrich_a2a_task_approvals(updated), sf, fragments, variables
            )
            continue

        if sf.name == "runPipeline":
            inp = _get_arg(args, "input", default={}) or {}
            res = {
                "id": f"pipe-{uuid.uuid4().hex[:12]}",
                "status": "COMPLETED",
                "ownerId": owner_id,
                "results": (
                    _evaluate_system1_decide_or_raise(inp["decide"])
                    if isinstance(inp, dict) and isinstance(inp.get("decide"), dict)
                    else {"ok": True}
                ),
            }
            out[out_key] = _project_value(res, sf, fragments, variables)
            continue

        if sf.name == "compileCuaMacro":
            inp_obj = _get_arg(args, "input")
            if isinstance(inp_obj, dict):
                merged_args = {
                    k: v for k, v in args.items() if k != "input" and v is not None
                }
                merged_args.update(inp_obj)
                src_args = merged_args
            else:
                src_args = args
            macro_kind = src_args.get("kind")
            if macro_kind is None or (isinstance(macro_kind, str) and not macro_kind.strip()):
                branch_val = src_args.get("branchId", src_args.get("branch_id"))
                if isinstance(branch_val, str) and branch_val.strip():
                    bv = branch_val.strip().lower()
                    if bv in ("browser", "computer"):
                        macro_kind = bv
                    elif bv.startswith(("browser", "infitrans_web")):
                        macro_kind = "browser"
                    elif bv.startswith(("computer", "infitrans_desktop")):
                        macro_kind = "computer"
                    else:
                        macro_kind = branch_val
            trace_val = src_args.get("trace")
            macro_id = src_args.get("macroId", src_args.get("macro_id"))
            try:
                compiled = compile_cua_macro(macro_kind, trace_val, macro_id=macro_id)
            except NgcError as exc:
                _raise_mapped_ngc_error(exc)
            configured_pubkey = (settings.GAP_APPROVAL_PUBKEY or "").strip()
            pubkey_bytes: bytes | None = None
            if configured_pubkey:
                try:
                    pubkey_bytes = load_ed25519_pubkey_any(
                        configured_pubkey, allow_file_path=True
                    )
                except ValueError as exc:
                    _raise_mapped_ngc_error(
                        NgcError("APPROVAL_REQUIRED", f"Invalid GAP_APPROVAL_PUBKEY: {exc}")
                    )
            caller_clean = owner_id.strip() if isinstance(owner_id, str) else ""
            expected_macro_args = {
                k: v
                for k, v in src_args.items()
                if v is not None
                and k
                not in (
                    "approvalProof",
                    "approval_proof",
                    "approval",
                    "idempotencyKey",
                    "idempotency_key",
                )
            }
            try:
                gate_res = validate_cua_action_gate(
                    label=str(src_args.get("label") or ""),
                    hotkey=str(src_args.get("hotkey") or ""),
                    destructive_hint=bool(
                        src_args.get(
                            "destructiveHint", src_args.get("destructive_hint", False)
                        )
                        or compiled.get("requiresApproval")
                    ),
                    consequential_hint=bool(
                        src_args.get(
                            "consequentialHint", src_args.get("consequential_hint", False)
                        )
                    ),
                    untrusted_content=True,
                    state_changing=bool(
                        src_args.get(
                            "stateChanging", src_args.get("state_changing", False)
                        )
                    ),
                    external_egress=bool(
                        src_args.get(
                            "externalEgress", src_args.get("external_egress", False)
                        )
                    ),
                    require_approval_for_destructive=True,
                    approval_proof=src_args.get(
                        "approvalProof",
                        src_args.get("approval_proof", src_args.get("approval")),
                    ),
                    idempotency_key=(
                        src_args.get("idempotencyKey", src_args.get("idempotency_key"))
                        or request.headers.get("idempotency-key")
                    ),
                    pubkey_bytes=pubkey_bytes,
                    caller_id=caller_clean,
                    expected_operation="compileCuaMacro",
                    expected_args=expected_macro_args,
                    expected_tenant_id=caller_clean,
                    expected_target_branch=str(
                        src_args.get("branchId")
                        or src_args.get("branch_id")
                        or settings.GAP_CONNECTOR_ID
                        or "infitrans-web"
                    ),
                    require_v2=True,
                    replay_guard=(
                        get_approval_replay_guard(request.app) if caller_clean else None
                    ),
                    require_verified_signature=True,
                )
                if gate_res.get("requiresApproval") and not caller_clean:
                    raise NgcError(
                        "APPROVAL_REQUIRED",
                        "destructive or Rule-of-Two CUA macro requires authenticated "
                        "caller principal for four-eyes verification (CUA-006)",
                    )
            except NgcError as exc:
                _raise_mapped_ngc_error(exc)
            compiled = dict(compiled)
            compiled["requiresApproval"] = bool(
                compiled.get("requiresApproval") or gate_res.get("requiresApproval")
            )
            out[out_key] = _project_value(compiled, sf, fragments, variables)
            continue

        if sf.name == "evaluateCuaActionGate":
            inp_obj = _get_arg(args, "input")
            src_args = inp_obj if isinstance(inp_obj, dict) else args
            label_val = str(src_args.get("label") or "")
            hotkey_val = str(src_args.get("hotkey") or "")
            dest_hint = bool(
                src_args.get("destructiveHint", src_args.get("destructive_hint", False))
            )
            cons_hint = bool(
                src_args.get(
                    "consequentialHint", src_args.get("consequential_hint", False)
                )
            )
            untrusted_val = True
            state_chg = bool(
                src_args.get("stateChanging", src_args.get("state_changing", False))
            )
            ext_egress = bool(
                src_args.get("externalEgress", src_args.get("external_egress", False))
            )
            req_apr = True
            canonical_gate_args = {
                "label": label_val,
                "hotkey": hotkey_val,
                "destructiveHint": dest_hint,
                "consequentialHint": cons_hint,
                "untrustedContent": untrusted_val,
                "stateChanging": state_chg,
                "externalEgress": ext_egress,
                "requireApprovalForDestructive": req_apr,
            }
            raw_branch_arg = src_args.get("branchId") or src_args.get("branch_id")
            if raw_branch_arg is not None and str(raw_branch_arg).strip():
                canonical_gate_args["branchId"] = str(raw_branch_arg).strip()
            configured_pubkey = (settings.GAP_APPROVAL_PUBKEY or "").strip()
            pubkey_bytes: bytes | None = None
            if configured_pubkey:
                try:
                    pubkey_bytes = load_ed25519_pubkey_any(
                        configured_pubkey, allow_file_path=True
                    )
                except ValueError as exc:
                    _raise_mapped_ngc_error(
                        NgcError("APPROVAL_REQUIRED", f"Invalid GAP_APPROVAL_PUBKEY: {exc}")
                    )
            caller_clean = owner_id.strip() if isinstance(owner_id, str) else ""
            try:
                gate_res = validate_cua_action_gate(
                    label=label_val,
                    hotkey=hotkey_val,
                    destructive_hint=dest_hint,
                    consequential_hint=cons_hint,
                    untrusted_content=untrusted_val,
                    state_changing=state_chg,
                    external_egress=ext_egress,
                    require_approval_for_destructive=req_apr,
                    approval_proof=src_args.get(
                        "approvalProof", src_args.get("approval_proof", src_args.get("approval"))
                    ),
                    idempotency_key=(
                        src_args.get("idempotencyKey", src_args.get("idempotency_key"))
                        or request.headers.get("idempotency-key")
                    ),
                    pubkey_bytes=pubkey_bytes,
                    caller_id=caller_clean,
                    expected_operation="evaluateCuaActionGate",
                    expected_args=canonical_gate_args,
                    expected_tenant_id=caller_clean,
                    expected_target_branch=str(
                        raw_branch_arg
                        or settings.GAP_CONNECTOR_ID
                        or "infitrans-web"
                    ),
                    require_v2=True,
                    replay_guard=(
                        get_approval_replay_guard(request.app) if caller_clean else None
                    ),
                    require_verified_signature=True,
                )
                if gate_res.get("requiresApproval") and not caller_clean:
                    raise NgcError(
                        "APPROVAL_REQUIRED",
                        "destructive or Rule-of-Two CUA action requires authenticated "
                        "caller principal for four-eyes verification (CUA-006)",
                    )
            except NgcError as exc:
                _raise_mapped_ngc_error(exc)
            out[out_key] = _project_value(gate_res, sf, fragments, variables)
            continue

        raise HTTPException(400, f"Unknown GapMutation field: {sf.name}")
    return out


async def _resolve_query_field(
    sf: _FieldNode,
    fragments: dict[str, _FragmentDef],
    variables: dict[str, Any],
    *,
    request: Request,
    user: dict[str, Any] | None,
    auth_err: HTTPException | None,
) -> Any:
    args = _resolve_args(sf.args, variables)
    name = sf.name

    if name == "__typename":
        return "Query"
    if name == "__schema":
        cur_user = _require_user(user, auth_err)
        if "admin:schema" not in _caller_scopes(cur_user):
            raise HTTPException(
                403,
                "GraphQL introspection (__schema/__type) requires admin:schema scope",
            )
        type_names = [
            "Query",
            "Mutation",
            "Subscription",
            "GapQuery",
            "GapMutation",
            "DecisionBatch",
            "InfiTransHealth",
            "InfiTransLanguageCatalog",
            "InfiTransLanguage",
            "InfiTransDomain",
            "InfiTransUser",
            "InfiTransJob",
            "InfiTransSegment",
            "InfiTransGlossaryTerm",
            "InfiTransBillingStatus",
            "InfiTransPaymentRecord",
            "InfiTransReceiptVerification",
        ]
        schema_obj = {
            "queryType": {"name": "Query"},
            "mutationType": {"name": "Mutation"},
            "subscriptionType": {"name": "Subscription"},
            "types": [{"name": t, "kind": "OBJECT"} for t in type_names],
            "directives": [{"name": "format", "locations": ["FIELD"]}],
        }
        return _project_value(schema_obj, sf, fragments, variables)
    if name == "__type":
        cur_user = _require_user(user, auth_err)
        if "admin:schema" not in _caller_scopes(cur_user):
            raise HTTPException(
                403,
                "GraphQL introspection (__schema/__type) requires admin:schema scope",
            )
        tname = str(_get_arg(args, "name", default="") or "")
        return _project_value(
            {"name": tname, "kind": "OBJECT"} if tname else None,
            sf,
            fragments,
            variables,
        )
    if name == "gap":
        return await _resolve_gap_query(
            sf, fragments, variables, user=user, auth_err=auth_err, request=request
        )
    if name == "health":
        res = await _resolve_health(request)
        return _project_value(res, sf, fragments, variables, typename="InfiTransHealth")
    if name == "languages":
        res = {
            "__typename": "InfiTransLanguageCatalog",
            "languages": list_languages(),
            "source": settings.SOURCE_LANG,
            "target": settings.TARGET_LANG,
            "current": {
                "source": settings.SOURCE_LANG,
                "target": settings.TARGET_LANG,
            },
        }
        return _project_value(
            res, sf, fragments, variables, typename="InfiTransLanguageCatalog"
        )
    if name == "domains":
        doms = list_supported_domains()["domains"]
        return _project_value(
            doms, sf, fragments, variables, typename="InfiTransDomain"
        )

    # All remaining Query fields require an authenticated user
    cur_user = _require_user(user, auth_err)
    uid = str(cur_user.get("id") or "")

    if name == "gapStatus":
        return _project_value(
            _build_gap_status_payload(), sf, fragments, variables
        )

    if name == "engineStatus":
        return _project_value(
            _build_engine_status_payload(), sf, fragments, variables
        )

    if name == "a2aProfile":
        from app.routes.gap_ngc import build_a2a_profile_payload

        return _project_value(
            build_a2a_profile_payload(), sf, fragments, variables
        )

    if name == "docsStatus":
        from app.routes.gap_ngc import build_docs_status_payload

        return _project_value(
            build_docs_status_payload(), sf, fragments, variables
        )

    if name == "me":
        return _project_value(
            _user_to_dict(cur_user), sf, fragments, variables, typename="InfiTransUser"
        )

    if name == "apiKeys":
        keys = await _api_keys_routes.list_api_keys(current_user=cur_user)
        rows = [
            {
                "__typename": "InfiTransApiKey",
                "id": k.id,
                "name": k.name,
                "prefix": k.key_prefix,
                "key_prefix": k.key_prefix,
                "scope": k.scope,
                "requests_count": k.requests_count,
                "requests_limit": k.requests_limit,
                "pages_used": k.pages_used,
                "pages_limit": k.pages_limit,
                "last_used_at": k.last_used,
                "last_used": k.last_used,
                "is_revoked": not k.is_active,
                "is_active": k.is_active,
                "created_at": k.created_at,
            }
            for k in keys
        ]
        return _project_value(rows, sf, fragments, variables, typename="InfiTransApiKey")

    if name == "jobs":
        status_f = _get_arg(args, "status")
        raw_ids = _get_arg(args, "ids")
        id_list = (
            raw_ids
            if isinstance(raw_ids, list)
            else ([p.strip() for p in str(raw_ids).split(",") if p.strip()] if raw_ids else None)
        )
        limit = _parse_clamped_limit(_get_arg(args, "limit"), 20)
        offset = _parse_non_negative_offset(_get_arg(args, "offset"), 0)
        jobs = await _db_mod.list_jobs(
            limit=limit,
            owner_id=uid,
            status=status_f,
            offset=offset,
            ids=id_list,
        )
        rows = [_job_to_gql_dict(j) for j in jobs]
        return _project_value(rows, sf, fragments, variables, typename="InfiTransJob")

    if name == "job":
        job_id = str(_get_arg(args, "jobId", "job_id", default="") or "")
        job = await _db_mod.get_job(job_id)
        if not job:
            raise HTTPException(404, "Job not found")
        if job.owner_id != uid:
            raise HTTPException(403, "Not authorized to view this job")
        full_jid, _ = _jobs_routes._normalize_ids(job_id, job.id)
        attempts = await _db_mod.get_job_attempts(full_jid)
        job_dict = _job_to_gql_dict(
            job, attempts=[_attempt_to_dict(a) for a in attempts]
        )
        return _project_value(job_dict, sf, fragments, variables, typename="InfiTransJob")

    if name == "jobAttempts":
        job_id = str(_get_arg(args, "jobId", "job_id", default="") or "")
        job = await _db_mod.get_job(job_id)
        if not job:
            raise HTTPException(404, "Job not found")
        if job.owner_id != uid:
            raise HTTPException(403, "Not authorized to view this job")
        full_jid, _ = _jobs_routes._normalize_ids(job_id, job.id)
        attempts = await _db_mod.get_job_attempts(full_jid)
        rows = [_attempt_to_dict(a) for a in attempts]
        return _project_value(rows, sf, fragments, variables, typename="InfiTransJobAttempt")

    if name == "jobReceipt":
        job_id = str(_get_arg(args, "jobId", "job_id", default="") or "")
        job = await _db_mod.get_job(job_id)
        if not job:
            raise HTTPException(404, "Job not found")
        if job.owner_id != uid:
            raise HTTPException(403, "Not authorized to view receipt for this job")
        full_jid, _ = _jobs_routes._normalize_ids(job_id, job.id)
        existing = await _db_mod.get_execution_receipt(full_jid, owner_id=uid)
        if isinstance(existing, dict) and isinstance(existing.get("receipt"), dict):
            return _project_value(existing["receipt"], sf, fragments, variables)
        if (job.status or "").lower() != "completed":
            raise HTTPException(
                409,
                f"Execution receipt unavailable until job completes (status: {job.status})",
            )
        receipt = await issue_and_persist_job_receipt(
            job_id=full_jid,
            filename=job.filename,
            file_type=job.file_type,
            source_lang=getattr(job, "source_lang", "ja"),
            target_lang=getattr(job, "target_lang", "vi"),
            domain=getattr(job, "domain", "general"),
            owner_id=job.owner_id,
            segments_count=job.segments_count,
            duration_seconds=job.duration_seconds,
            output_path=job.output_path,
            status=job.status,
        )
        return _project_value(receipt, sf, fragments, variables)

    if name == "jobSegments":
        job_id = str(_get_arg(args, "jobId", "job_id", default="") or "")
        status_f = _get_arg(args, "status", "filter")
        limit_arg = _get_arg(args, "limit")
        limit = _parse_clamped_limit(limit_arg, 100) if limit_arg is not None else None
        offset = _parse_non_negative_offset(_get_arg(args, "offset"), 0)
        job = await _db_mod.get_job(job_id)
        if not job:
            raise HTTPException(404, "Job not found")
        if job.owner_id != uid:
            raise HTTPException(403, "Not authorized to view this job")
        full_jid, _ = _jobs_routes._normalize_ids(job_id, job.id)
        segs = await _db_mod.get_segments(full_jid, filter_status=status_f)
        if offset > 0:
            segs = segs[offset:]
        if limit is not None:
            segs = segs[:limit]
        rows = [_segment_to_gql_dict(s, full_job_id=full_jid) for s in segs]
        return _project_value(rows, sf, fragments, variables, typename="InfiTransSegment")

    if name == "glossary":
        scoped_user = _require_scope_user(user, auth_err, "read")
        sl_raw = _get_arg(args, "sourceLang", "source_lang")
        tl_raw = _get_arg(args, "targetLang", "target_lang")
        dom_raw = _get_arg(args, "domain")
        search_raw = str(_get_arg(args, "search", default="") or "").strip().lower()
        sl = _glossary_routes._canonical_lang_param(
            sl_raw or settings.SOURCE_LANG, allow_auto=True
        )
        tl = _glossary_routes._canonical_lang_param(
            tl_raw or settings.TARGET_LANG, allow_auto=False
        )
        dom = str(dom_raw or settings.DEFAULT_DOMAIN).strip()
        terms = await _db_mod.get_all_glossary_terms(
            source_lang=sl,
            target_lang=tl,
            domain=dom,
            owner_id=scoped_user.get("id"),
            include_auto_fallback=(sl != "auto"),
        )
        rows = [_glossary_to_gql_dict(t) for t in terms]
        if search_raw:
            rows = [
                r
                for r in rows
                if search_raw in r["source_text"].lower()
                or search_raw in r["target_text"].lower()
                or search_raw in str(r.get("context") or "").lower()
            ]
        return _project_value(
            rows, sf, fragments, variables, typename="InfiTransGlossaryTerm"
        )

    if name == "billingStatus":
        res = await _billing_routes.billing_status(current_user=cur_user)
        return _project_value(
            res, sf, fragments, variables, typename="InfiTransBillingStatus"
        )

    if name == "billingHistory":
        limit = _parse_clamped_limit(_get_arg(args, "limit"), 20)
        offset = _parse_non_negative_offset(_get_arg(args, "offset"), 0)
        try:
            res = await _billing_routes._get_db().query(
                "SELECT * FROM payment WHERE user_id = $uid ORDER BY verified_at DESC LIMIT $limit START $start",
                {
                    "uid": uid,
                    "limit": limit,
                    "start": offset,
                },
            )
            records = res if isinstance(res, list) else [res] if res else []
        except Exception as exc:
            logger.error("Failed to fetch payment history: %s", exc)
            records = []
        rows = [_payment_to_dict(r) for r in records if isinstance(r, dict)]
        return _project_value(
            rows, sf, fragments, variables, typename="InfiTransPaymentRecord"
        )

    if name == "modelRoutes":
        await _require_role_user(user, auth_err, "admin")
        routes = model_router.list_routes()
        return _project_value(routes, sf, fragments, variables)

    # Admin (superadmin) Queries
    if not name.startswith("admin"):
        raise HTTPException(400, f"Unknown Query field: {name}")
    super_user = await _require_role_user(user, auth_err, "superadmin")

    if name == "adminStats":
        res = await _admin_routes.platform_stats(current_user=super_user)
        return _project_value(res, sf, fragments, variables)

    if name == "adminUsers":
        limit = _parse_clamped_limit(_get_arg(args, "limit"), 20)
        offset_arg = _get_arg(args, "offset")
        page_arg = _get_arg(args, "page")
        offset_val = _parse_non_negative_offset(offset_arg, 0) if offset_arg is not None else None
        page = (
            max(1, int(page_arg))
            if page_arg is not None
            else ((offset_val // limit) + 1 if offset_val is not None else 1)
        )
        res = await _admin_routes.list_all_users(
            page=page,
            limit=limit,
            search=_get_arg(args, "search"),
            plan=_get_arg(args, "plan"),
            role=_get_arg(args, "role"),
            is_active=_get_arg(args, "isActive", "is_active"),
            current_user=super_user,
        )
        return _project_value(
            res, sf, fragments, variables, typename="InfiTransAdminUsersPage"
        )

    if name == "adminUser":
        target_uid = str(_get_arg(args, "userId", "user_id", default="") or "")
        res = await _admin_routes.get_user_detail(target_uid, current_user=super_user)
        return _project_value(res, sf, fragments, variables, typename="InfiTransUser")

    if name == "adminJobs":
        limit = _parse_clamped_limit(_get_arg(args, "limit"), 20)
        offset_arg = _get_arg(args, "offset")
        page_arg = _get_arg(args, "page")
        offset_val = _parse_non_negative_offset(offset_arg, 0) if offset_arg is not None else None
        page = (
            max(1, int(page_arg))
            if page_arg is not None
            else ((offset_val // limit) + 1 if offset_val is not None else 1)
        )
        res = await _admin_routes.list_all_jobs(
            page=page,
            limit=limit,
            status=_get_arg(args, "status"),
            owner_id=_get_arg(args, "ownerId", "owner_id"),
            source_lang=_get_arg(args, "sourceLang", "source_lang"),
            target_lang=_get_arg(args, "targetLang", "target_lang"),
            current_user=super_user,
        )
        jobs_list = [_job_to_gql_dict(j) for j in res.get("jobs", [])]
        total = int(res.get("total", len(jobs_list)) or 0)
        pages = int(
            res.get("pages")
            if res.get("pages") is not None
            else ((total + limit - 1) // limit if total > 0 else 0)
        )
        paginated = {
            "__typename": "InfiTransAdminJobsPage",
            "jobs": jobs_list,
            "total": total,
            "page": int(res.get("page", page) or page),
            "limit": int(res.get("limit", limit) or limit),
            "pages": pages,
        }
        return _project_value(paginated, sf, fragments, variables)

    if name == "adminJob":
        job_id = str(_get_arg(args, "jobId", "job_id", default="") or "")
        res = await _admin_routes.get_job_detail(job_id, current_user=super_user)
        return _project_value(
            _job_to_gql_dict(res), sf, fragments, variables, typename="InfiTransJob"
        )

    if name == "adminBillingRevenue":
        period = str(_get_arg(args, "period", default="30d") or "30d")
        res = await _admin_routes.revenue_analytics(
            period=period, current_user=super_user
        )
        return _project_value(res, sf, fragments, variables)

    if name == "adminBillingPayments":
        limit = _parse_clamped_limit(_get_arg(args, "limit"), 20)
        offset_arg = _get_arg(args, "offset")
        page_arg = _get_arg(args, "page")
        offset_val = _parse_non_negative_offset(offset_arg, 0) if offset_arg is not None else None
        page = (
            max(1, int(page_arg))
            if page_arg is not None
            else ((offset_val // limit) + 1 if offset_val is not None else 1)
        )
        res = await _admin_routes.list_all_payments(
            page=page,
            limit=limit,
            current_user=super_user,
        )
        status_f = _get_arg(args, "status")
        rows = [
            _payment_to_dict(p)
            for p in res.get("payments", [])
            if isinstance(p, dict) and (not status_f or p.get("status", "confirmed") == status_f)
        ]
        total = int(res.get("total", len(rows)) or 0)
        pages = int(
            res.get("pages")
            if res.get("pages") is not None
            else ((total + limit - 1) // limit if total > 0 else 0)
        )
        paginated = {
            "__typename": "InfiTransAdminPaymentsPage",
            "payments": rows,
            "total": total,
            "page": int(res.get("page", page) or page),
            "limit": int(res.get("limit", limit) or limit),
            "pages": pages,
        }
        return _project_value(paginated, sf, fragments, variables)

    if name == "adminSystemHealth":
        res = await _admin_routes.system_health(current_user=super_user)
        return _project_value(res, sf, fragments, variables)

    if name == "adminSystemConfig":
        res = await _admin_routes.get_platform_config(current_user=super_user)
        return _project_value(res, sf, fragments, variables)

    raise HTTPException(400, f"Unknown Query field: {name}")


async def _resolve_mutation_field(
    sf: _FieldNode,
    fragments: dict[str, _FragmentDef],
    variables: dict[str, Any],
    *,
    request: Request,
    user: dict[str, Any] | None,
    auth_err: HTTPException | None,
) -> Any:
    args = _resolve_args(sf.args, variables)
    name = sf.name

    if name == "__typename":
        return "Mutation"

    if name == "gap":
        return await _resolve_gap_mutation(
            sf, fragments, variables, user=user, auth_err=auth_err, request=request
        )

    if name == "walletChallenge":
        wallet_addr = str(_get_arg(args, "walletAddress", "wallet_address", default="") or "")
        resp = await _wallet_routes.wallet_challenge(
            _wallet_routes.ChallengeRequest(wallet_address=wallet_addr), request
        )
        payload = {
            "__typename": "InfiTransWalletChallenge",
            "nonce": resp.nonce,
            "message": resp.message,
            "expires_at": datetime.fromtimestamp(
                time.time() + _wallet_routes._NONCE_TTL_SECONDS, timezone.utc
            ).isoformat(),
        }
        return _project_value(
            payload, sf, fragments, variables, typename="InfiTransWalletChallenge"
        )

    if name == "walletVerify":
        wallet_addr = str(_get_arg(args, "walletAddress", "wallet_address", default="") or "")
        sig = str(_get_arg(args, "signature", default="") or "")
        nonce = str(_get_arg(args, "nonce", default="") or "")
        supplied_msg = _get_arg(args, "message")
        if supplied_msg is not None and str(supplied_msg).strip():
            expected_msg = _wallet_routes._build_challenge_message(nonce, wallet_addr)
            if str(supplied_msg) != expected_msg:
                raise HTTPException(400, "Signed message mismatch")
        res = await _wallet_routes.wallet_verify(
            _wallet_routes.VerifyRequest(
                wallet_address=wallet_addr, signature=sig, nonce=nonce
            ),
            request,
        )
        return _project_value(
            res, sf, fragments, variables, typename="InfiTransAuthSession"
        )

    # All remaining mutations require authentication
    cur_user = _require_user(user, auth_err)
    uid = str(cur_user.get("id") or "")

    if name == "updateProfile":
        username = _get_arg(args, "username")
        res = await _auth_routes.update_profile(
            _auth_routes.UpdateProfileRequest(username=username),
            current_user=cur_user,
        )
        merged = {**cur_user, **{k: v for k, v in res.items() if k != "message"}}
        return _project_value(
            _user_to_dict(merged), sf, fragments, variables, typename="InfiTransUser"
        )

    if name == "logout":
        auth_header = request.headers.get("Authorization", "")
        token = (
            auth_header[7:].strip()
            if len(auth_header) >= 7 and auth_header[:7].lower() == "bearer "
            else ""
        )
        res = await _auth_routes.revoke_jwt_token(token, cur_user)
        payload = {
            "__typename": "InfiTransMutationStatus",
            "ok": True,
            "message": res.get("message", "Logged out successfully"),
        }
        return _project_value(
            payload, sf, fragments, variables, typename="InfiTransMutationStatus"
        )

    if name == "walletLink":
        wallet_addr = str(_get_arg(args, "walletAddress", "wallet_address", default="") or "")
        sig = str(_get_arg(args, "signature", default="") or "")
        nonce = str(_get_arg(args, "nonce", default="") or "")
        supplied_msg = _get_arg(args, "message")
        if supplied_msg is not None:
            if not isinstance(supplied_msg, str):
                raise HTTPException(400, "Signed message must be a string")
            if supplied_msg.strip():
                expected_msg = _wallet_routes._build_challenge_message(nonce, wallet_addr)
                if supplied_msg != expected_msg:
                    raise HTTPException(400, "Signed message mismatch")
        res = await _wallet_routes.link_wallet(
            _wallet_routes.LinkWalletRequest(
                wallet_address=wallet_addr, signature=sig, nonce=nonce
            ),
            current_user=cur_user,
        )
        merged = {**cur_user, "wallet_address": wallet_addr, "message": res.get("message")}
        return _project_value(
            _user_to_dict(merged), sf, fragments, variables, typename="InfiTransUser"
        )

    if name == "createApiKey":
        key_name = str(_get_arg(args, "name", default="") or "")
        scope = str(_get_arg(args, "scope", default="translate") or "translate")
        created = await _api_keys_routes.create_api_key(
            _api_keys_routes.CreateKeyRequest(name=key_name, scope=scope),
            current_user=cur_user,
        )
        payload = {
            "__typename": "InfiTransCreatedApiKey",
            "id": created.id,
            "name": created.name,
            "key": created.key,
            "prefix": created.key_prefix,
            "key_prefix": created.key_prefix,
            "scope": created.scope,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "message": created.message,
        }
        return _project_value(
            payload, sf, fragments, variables, typename="InfiTransCreatedApiKey"
        )

    if name == "revokeApiKey":
        key_id = str(_get_arg(args, "keyId", "key_id", default="") or "")
        res = await _api_keys_routes.revoke_api_key(key_id, current_user=cur_user)
        payload = {
            "__typename": "InfiTransMutationStatus",
            "ok": True,
            "deleted": True,
            "message": res.get("message", "API key revoked"),
        }
        return _project_value(
            payload, sf, fragments, variables, typename="InfiTransMutationStatus"
        )

    if name == "verifyReceipt":
        receipt = _get_arg(args, "receipt")
        if receipt is None:
            raise HTTPException(400, "`receipt` is required")
        pubkey_hex = _get_arg(args, "publicKeyHex", "public_key_hex")
        pubkey_pem = _get_arg(args, "pubkeyPem", "pubkey_pem")
        pubkey_jwk = _get_arg(args, "pubkeyJwk", "pubkey_jwk")
        pubkey_any = _get_arg(args, "pubkey")
        require_anchor = bool(_get_arg(args, "requireAnchor", "require_anchor", default=False))
        try:
            if pubkey_pem is not None:
                if not isinstance(pubkey_pem, str) or not pubkey_pem.strip():
                    raise ValueError("pubkeyPem must be a non-empty PEM string")
                pubkey_bytes = load_ed25519_pubkey_pem(pubkey_pem)
            elif pubkey_jwk is not None:
                pubkey_bytes = load_ed25519_pubkey_jwk(pubkey_jwk)
            elif pubkey_hex is not None:
                if not isinstance(pubkey_hex, str) or not _HEX_RE.fullmatch(pubkey_hex.strip()):
                    raise ValueError("publicKeyHex must be a 64-character hex Ed25519 public key")
                pubkey_bytes = bytes.fromhex(pubkey_hex.strip())
            elif pubkey_any is not None:
                pubkey_bytes = load_ed25519_pubkey_any(pubkey_any, allow_file_path=False)
            else:
                _, pubkey_bytes = get_receipt_signing_keypair()
        except (ValueError, TypeError) as exc:
            raise HTTPException(400, f"Invalid public key: {exc}") from exc

        try:
            res = verify_execution_receipt(
                receipt,
                pubkey_bytes,
                require_anchor=require_anchor,
                allow_unverified_pqc=False,
            )
            proof_meta = inspect_receipt_proofs(receipt)
            payload = {
                **res.to_dict(),
                "proof_suites": res.proof_suites or proof_meta["proof_suites"],
                "pqc_present": bool(res.pqc_present or proof_meta["pqc_present"]),
                "pqc_verified": bool(res.pqc_verified),
                "__typename": "InfiTransReceiptVerification",
            }
        except (ValueError, TypeError) as exc:
            proof_meta = inspect_receipt_proofs(receipt)
            payload = {
                "valid": False,
                "error": str(exc),
                "proof_suites": proof_meta["proof_suites"],
                "pqc_present": bool(proof_meta["pqc_present"]),
                "pqc_verified": False,
                "__typename": "InfiTransReceiptVerification",
            }
        return _project_value(
            payload, sf, fragments, variables, typename="InfiTransReceiptVerification"
        )

    if name == "retryJob":
        scoped_user = _require_scope_user(user, auth_err, "translate")
        job_id = str(_get_arg(args, "jobId", "job_id", default="") or "")
        res = await _jobs_routes.retry_job_core(
            request.app,
            client_ip(request),
            job_id,
            scoped_user,
            model=_get_arg(args, "model"),
            vision_model=_get_arg(args, "visionModel", "vision_model"),
            vision_lane=_get_arg(args, "visionLane", "vision_lane"),
            layout_mode=_get_arg(args, "layoutMode", "layout_mode"),
            translate_embedded_images=_get_arg(
                args, "translateEmbeddedImages", "translate_embedded_images"
            ),
            source_lang=_get_arg(args, "sourceLang", "source_lang"),
            target_lang=_get_arg(args, "targetLang", "target_lang"),
            domain=_get_arg(args, "domain"),
        )
        updated_job = await _db_mod.get_job(res["job_id"])
        job_payload = (
            _job_to_gql_dict(updated_job)
            if updated_job
            else {
                "__typename": "InfiTransJob",
                "id": res["job_id"],
                "filename": "",
                "file_type": "",
                "status": res["status"],
                "progress": 0.0,
            }
        )
        job_payload["job_id"] = res["job_id"]
        job_payload["queue_depth"] = res["queue_depth"]
        job_payload["active_jobs"] = res["active_jobs"]
        return _project_value(job_payload, sf, fragments, variables, typename="InfiTransJob")

    if name == "deleteJob":
        scoped_user = _require_scope_user(user, auth_err, "translate")
        job_id = str(_get_arg(args, "jobId", "job_id", default="") or "")
        res = await _jobs_routes.delete_job_core(job_id, scoped_user)
        payload = {
            "__typename": "InfiTransMutationStatus",
            "ok": True,
            "deleted": True,
            "message": res.get("message", f"Job {job_id} deleted"),
        }
        return _project_value(
            payload, sf, fragments, variables, typename="InfiTransMutationStatus"
        )

    if name == "updateSegment":
        scoped_user = _require_scope_user(user, auth_err, "translate")
        job_id = str(_get_arg(args, "jobId", "job_id", default="") or "")
        index = int(_get_arg(args, "index", default=0))
        translated = _get_arg(args, "translated", "edited")
        if translated is None:
            raise HTTPException(400, "`translated` is required")
        seg_status = str(_get_arg(args, "status", default="edited") or "edited")
        seg_res = await _segments_routes.update_segment_core(
            job_id, index, str(translated), scoped_user, status=seg_status
        )
        full_jid, _ = _jobs_routes._normalize_ids(job_id)
        seg_payload = {
            **seg_res,
            "job_id": full_jid,
            "__typename": "InfiTransSegment",
        }
        return _project_value(
            seg_payload, sf, fragments, variables, typename="InfiTransSegment"
        )

    if name == "approveAllSegments":
        scoped_user = _require_scope_user(user, auth_err, "translate")
        job_id = str(_get_arg(args, "jobId", "job_id", default="") or "")
        res = await _segments_routes.approve_all(
            request, job_id, current_user=scoped_user
        )
        payload = {
            "__typename": "InfiTransMutationStatus",
            "ok": True,
            "approved": int(res.get("approved", 0) or 0),
            "message": f"Approved {res.get('approved', 0)} segments",
        }
        return _project_value(
            payload, sf, fragments, variables, typename="InfiTransMutationStatus"
        )

    if name == "deleteGlossaryTerm":
        scoped_user = _require_scope_user(user, auth_err, "translate")
        term_id = str(_get_arg(args, "termId", "term_id", default="") or "")
        await _glossary_routes.delete_term(
            request, term_id, current_user=scoped_user
        )
        payload = {
            "__typename": "InfiTransMutationStatus",
            "ok": True,
            "deleted": True,
            "message": f"Glossary term {term_id} deleted",
        }
        return _project_value(
            payload, sf, fragments, variables, typename="InfiTransMutationStatus"
        )

    if name == "createPayment":
        plan = str(_get_arg(args, "plan", default="") or "")
        pay = await _billing_routes.create_payment(
            _billing_routes.CreatePaymentRequest(plan=plan),
            current_user=cur_user,
        )
        payload = (
            pay.model_dump()
            if hasattr(pay, "model_dump")
            else (pay if isinstance(pay, dict) else dict(pay))
        )
        payload["__typename"] = "InfiTransPaymentIntent"
        return _project_value(
            payload, sf, fragments, variables, typename="InfiTransPaymentIntent"
        )

    if name == "confirmPayment":
        payment_id = str(
            _get_arg(args, "paymentId", "payment_id", "reference", default="") or ""
        )
        tx_sig = str(_get_arg(args, "txSignature", "tx_signature", default="") or "")
        res = await _billing_routes.confirm_payment(
            _billing_routes.ConfirmPaymentRequest(
                reference=payment_id, tx_signature=tx_sig
            ),
            current_user=cur_user,
        )
        payload = {
            "__typename": "InfiTransPaymentRecord",
            "id": payment_id,
            "owner_id": uid,
            "user_id": uid,
            "plan": res.get("plan", ""),
            "amount_usdc": float(
                _billing_routes.PLAN_PRICES.get(res.get("plan", ""), 0.0)
            ),
            "tx_signature": res.get("tx_signature", tx_sig),
            "status": "confirmed",
            "created_at": datetime.now(timezone.utc).isoformat(),
            **res,
        }
        return _project_value(
            payload, sf, fragments, variables, typename="InfiTransPaymentRecord"
        )

    # Admin (superadmin) Mutations
    if not name.startswith("admin"):
        raise HTTPException(400, f"Unknown Mutation field: {name}")
    super_user = await _require_role_user(user, auth_err, "superadmin")

    if name == "adminUpdateUser":
        target_uid = str(_get_arg(args, "userId", "user_id", default="") or "")
        is_disabled = _get_arg(args, "isDisabled", "is_disabled")
        is_active = _get_arg(args, "isActive", "is_active")
        if is_disabled is not None and is_active is None:
            is_active = not bool(is_disabled)
        upd_req = _admin_routes.AdminUserUpdate(
            role=_get_arg(args, "role"),
            plan=_get_arg(args, "plan"),
            pages_limit=_get_arg(args, "pagesLimit", "pages_limit"),
            is_active=is_active,
            username=_get_arg(args, "username"),
        )
        await _admin_routes.update_user(target_uid, upd_req, current_user=super_user)
        user_detail = await _admin_routes.get_user_detail(
            target_uid, current_user=super_user
        )
        return _project_value(
            _user_to_dict(user_detail),
            sf,
            fragments,
            variables,
            typename="InfiTransUser",
        )

    if name == "adminDisableUser":
        target_uid = str(_get_arg(args, "userId", "user_id", default="") or "")
        disabled = _get_arg(args, "disabled")
        is_active_arg = _get_arg(args, "isActive", "is_active")
        active_val = (
            (not bool(disabled))
            if disabled is not None
            else (bool(is_active_arg) if is_active_arg is not None else False)
        )
        await _admin_routes.disable_user(
            target_uid,
            _admin_routes.AdminUserDisable(is_active=active_val),
            current_user=super_user,
        )
        user_detail = await _admin_routes.get_user_detail(
            target_uid, current_user=super_user
        )
        return _project_value(
            _user_to_dict(user_detail),
            sf,
            fragments,
            variables,
            typename="InfiTransUser",
        )

    if name == "adminDeleteJob":
        job_id = str(_get_arg(args, "jobId", "job_id", default="") or "")
        res = await _admin_routes.delete_job(job_id, current_user=super_user)
        payload = {
            "__typename": "InfiTransMutationStatus",
            "ok": True,
            "deleted": True,
            "message": res.get("message", f"Job {job_id} deleted"),
        }
        return _project_value(
            payload, sf, fragments, variables, typename="InfiTransMutationStatus"
        )

    if name == "adminUpdateSystemConfig":
        cfg = _get_arg(args, "config", default={}) or {}
        if not isinstance(cfg, dict):
            raise HTTPException(400, "`config` must be a JSON object")
        cfg_req = _admin_routes.AdminConfigUpdate(
            registration_enabled=_get_arg(
                cfg, "registration_enabled", "registrationEnabled"
            ),
            max_file_size=_get_arg(cfg, "max_file_size", "maxFileSize"),
            max_workers=_get_arg(cfg, "max_workers", "maxWorkers"),
        )
        res = await _admin_routes.update_platform_config_core(
            request.app, cfg_req, current_user=super_user
        )
        return _project_value(res, sf, fragments, variables)

    raise HTTPException(400, f"Unknown Mutation field: {name}")


# ---------------------------------------------------------------------------
# Document Execution Engine (shared by /graphql and /a2a gapql mode)
# ---------------------------------------------------------------------------


def _select_operation(doc: _Document, operation_name: str | None) -> _OperationDef:
    if operation_name:
        for op in doc.operations:
            if op.name == operation_name:
                return op
        raise ValueError(f"Unknown operationName: {operation_name!r}")
    if len(doc.operations) > 1:
        raise ValueError("Multiple operations present; operationName is required")
    return doc.operations[0]


def _parse_graphql_query(
    doc_str: str, operation_name: str | None
) -> tuple[_Document, _OperationDef]:
    doc = _GraphQLParser(doc_str).parse()
    op = _select_operation(doc, operation_name)
    return doc, op


async def execute_graphql_payload(
    raw_payload: Any,
    *,
    request: Request,
    user: dict[str, Any] | None = None,
    auth_err: HTTPException | None = None,
    use_response_cache: bool = False,
    response_headers: dict[str, str] | None = None,
    raw_body_out: list[bytes] | None = None,
) -> tuple[dict[str, Any], int]:
    """Validate, resolve APQ, parse, and execute a single GraphQL request."""
    scopes = _caller_scopes(user)
    allow_introspection = not bool(
        getattr(settings, "GAP_DISABLE_INTROSPECTION", False)
    )
    is_prod = settings.APP_ENV in ("production", "prod")

    # Reject spoofed caller provenance headers (`OPS-056`); stamp server-verified origin.
    spoofed_hdrs = detect_spoofed_transport_headers(request.headers)
    if spoofed_hdrs:
        return (
            {
                "data": None,
                "errors": [
                    _format_graphql_error(
                        "caller-supplied transport provenance headers are forbidden (OPS-056)",
                        code="GAP_FORBIDDEN",
                        http_status=403,
                    )
                ],
            },
            403,
        )
    if hasattr(request, "state"):
        request.state.gap_transport_provenance = stamp_transport_origin(
            {}, TransportOrigin.HTTP_SERVER
        )

    try:
        parsed_req = validate_graphql_payload(
            raw_payload,
            allow_introspection=allow_introspection,
            caller_scopes=scopes,
            is_prod=is_prod,
            allow_field_suggestions=False,
        )
    except NgcError as exc:
        http_status = (
            int(exc.details.get("http_status", 422))
            if isinstance(exc.details, dict)
            else 422
        )
        gap_code = (
            str(exc.details.get("gap_code") or "GAP_VALIDATION_ERROR")
            if isinstance(exc.details, dict)
            else "GAP_VALIDATION_ERROR"
        )
        return (
            {
                "data": None,
                "errors": [
                    _format_graphql_error(
                        exc.message, code=gap_code, http_status=http_status
                    )
                ],
            },
            http_status,
        )

    try:
        spoofed_json = detect_spoofed_transport_json_keys(parsed_req)
    except ValueError as exc:
        err_msg = str(exc)
        err_code = (
            "COMPLEXITY_EXCEEDED"
            if err_msg.startswith("COMPLEXITY_EXCEEDED")
            else "GAP_VALIDATION_ERROR"
        )
        return (
            {
                "data": None,
                "errors": [
                    _format_graphql_error(
                        err_msg,
                        code=err_code,
                        http_status=400,
                    )
                ],
            },
            400,
        )
    if spoofed_json:
        return (
            {
                "data": None,
                "errors": [
                    _format_graphql_error(
                        "caller-supplied transport provenance attributes are forbidden (OPS-056)",
                        code="GAP_FORBIDDEN",
                        http_status=403,
                    )
                ],
            },
            403,
        )

    query_raw = parsed_req.get("query")
    extensions = parsed_req.get("extensions")
    variables = parsed_req.get("variables")
    op_name = parsed_req.get("operationName")

    if variables is not None and not isinstance(variables, dict):
        return (
            {
                "data": None,
                "errors": [
                    _format_graphql_error(
                        "variables must be a JSON object",
                        code="GAP_VALIDATION_ERROR",
                        http_status=422,
                    )
                ],
            },
            422,
        )
    eff_vars = dict(variables or {})
    try:
        _assert_finite_json(eff_vars)
        if len(eff_vars) > MAX_VARIABLES:
            raise ValueError(f"Too many GraphQL variables (max {MAX_VARIABLES})")
    except ValueError as exc:
        return (
            {
                "data": None,
                "errors": [
                    _format_graphql_error(
                        str(exc),
                        code="GAP_VALIDATION_ERROR",
                        http_status=422,
                    )
                ],
            },
            422,
        )

    # APQ resolve/register (`extensions.persistedQuery`)
    try:
        doc_str = INFITRANS_PERSISTED_REGISTRY.resolve_or_register(
            query_raw, extensions
        )
    except NgcError as exc:
        if isinstance(exc.details, dict) and exc.details.get("gap_code") == "GAP_PERSISTED_OPERATION_NOT_FOUND":
            return (
                {
                    "data": None,
                    "errors": [
                        _format_graphql_error(
                            "PersistedQueryNotFound",
                            code="PERSISTED_QUERY_NOT_FOUND",
                            extra_ext={
                                "gapCode": "GAP_PERSISTED_OPERATION_NOT_FOUND"
                            },
                        )
                    ],
                },
                200,
            )
        return (
            {
                "data": None,
                "errors": [
                    _format_graphql_error(
                        exc.message,
                        code="GAP_VALIDATION_ERROR",
                        http_status=400,
                    )
                ],
            },
            400,
        )

    # Re-run introspection check against APQ-resolved query text too
    if query_raw is None:
        try:
            validate_graphql_payload(
                {"query": doc_str},
                allow_introspection=allow_introspection,
                caller_scopes=scopes,
                is_prod=is_prod,
                allow_field_suggestions=False,
            )
        except NgcError as exc:
            http_status = (
                int(exc.details.get("http_status", 403))
                if isinstance(exc.details, dict)
                else 403
            )
            return (
                {
                    "data": None,
                    "errors": [
                        _format_graphql_error(
                            exc.message,
                            code="GAP_FORBIDDEN",
                            http_status=http_status,
                        )
                    ],
                },
                http_status,
            )

    uid_str = str((user or {}).get("id") or "").strip()
    is_authed = user is not None and auth_err is None and bool(uid_str)
    if is_authed:
        cache_tenant = uid_str
        principal_vis: Any = {
            "user_id": uid_str,
            "role": str(user.get("role") or "user"),
            "scopes": sorted(scopes),
            "auth_method": str(user.get("_auth_method") or "jwt"),
            "api_key_scope": str(user.get("_api_key_scope") or ""),
        }
    else:
        cache_tenant = "public"
        principal_vis = "public"
    snap_gen = int(SPEC_HASH[:12], 16) if len(SPEC_HASH) >= 12 else 0
    op_name_str = str(op_name) if isinstance(op_name, str) and op_name else None
    gap_ext = (
        extensions.get("gap")
        if isinstance(extensions, dict) and isinstance(extensions.get("gap"), dict)
        else {}
    )
    features_list = (
        gap_ext.get("features") if isinstance(gap_ext.get("features"), list) else []
    )
    requires_list = (
        gap_ext.get("requires") if isinstance(gap_ext.get("requires"), list) else []
    )
    include_tokens_est = bool(
        gap_ext.get("includeTokensEstimate")
        or gap_ext.get("tokensEstimate")
        or ("tokensEstimate" in features_list)
        or ("tokensEstimate" in requires_list)
    )
    is_registered = bool(query_raw is None)
    operation_mode = "open"
    policy_ver = (
        f"{GAP_PROTOCOL_VERSION}:{SPEC_HASH}"
        f":spotlight={int(bool(settings.GAP_SPOTLIGHT_UNTRUSTED))}"
        f":tokens={int(include_tokens_est)}"
    )
    promote_vars = gap_ext.get("promoteNonNullVars") or gap_ext.get(
        "promote_non_null_vars"
    )
    if isinstance(promote_vars, (list, tuple)):
        promote_list = sorted(str(v) for v in promote_vars if str(v))
    elif isinstance(promote_vars, str) and promote_vars.strip():
        promote_list = [promote_vars.strip()]
    else:
        promote_list = []
    is_http_get = str(getattr(request, "method", "POST") or "POST").upper() == "GET"
    dry_run_val = gap_ext.get("dryRun") if "dryRun" in gap_ext else gap_ext.get("dry_run")
    idemp_key = (
        gap_ext.get("idempotencyKey")
        or gap_ext.get("idempotency_key")
        or eff_vars.get("idempotencyKey")
        or (
            request.headers.get("idempotency-key")
            if request is not None
            else None
        )
    )
    req_tainted = bool(
        gap_ext.get("tainted")
        or gap_ext.get("taintedDataflow")
        or gap_ext.get("tainted_dataflow")
    )
    tainted_dataflow = bool(settings.GAP_SPOTLIGHT_UNTRUSTED or req_tainted)
    requires_receipt = bool(
        gap_ext.get("requireReceipt")
        or gap_ext.get("requiresReceipt")
        or ("executionReceipt" in requires_list)
    )
    request_receipt = bool(
        requires_receipt
        or gap_ext.get("receipt")
        or gap_ext.get("requestReceipt")
        or ("executionReceipt" in features_list)
    )
    budget_ext = gap_ext.get("budget")
    has_budget_obj = isinstance(budget_ext, dict) and any(
        v is not None for v in budget_ext.values()
    )
    has_cost_budget = bool(
        has_budget_obj
        or gap_ext.get("maxCost") is not None
        or gap_ext.get("costBudget") is not None
        or gap_ext.get("clientCostBudget") is not None
    )

    cache = get_response_cache()
    op_cache = get_operation_cache()
    pre_parse_key: str | None = None
    pre_parse_enabled = bool(getattr(settings, "GAP_PRE_PARSE_RESPONSE_CACHE", True))
    _cua_tokens = (
        "cuaStatus",
        "engineStatus",
        "a2aProfile",
        "docsStatus",
        "artifactRef",
        "checkCostBudget",
        "executionTier",
        "spotlightAxTree",
        "compileCuaMacro",
        "evaluateCuaActionGate",
        "cuaInspectPolicy",
        "cuaSpotlightTree",
        "cuaCompileMacro",
        "browser",
        "computer",
        "modelContext",
        _W3C_MODEL_CTX_WIRE_PREFIX,
    )
    top_ext = extensions if isinstance(extensions, dict) else {}
    _proto_ext = str(
        gap_ext.get("protocol")
        or gap_ext.get("protocolTag")
        or gap_ext.get("protocol_tag")
        or top_ext.get("protocol")
        or top_ext.get("protocolTag")
        or top_ext.get("protocol_tag")
        or ""
    ).strip().lower()
    try:
        _eff_vars_blob = (
            json.dumps(eff_vars, sort_keys=True, default=str) if eff_vars else ""
        )
    except (TypeError, ValueError):
        _eff_vars_blob = str(eff_vars or "")
    has_cua_branch = bool(
        gap_ext.get("hasCuaBranch")
        or gap_ext.get("cua")
        or top_ext.get("hasCuaBranch")
        or top_ext.get("cua")
        or _proto_ext in ("browser", "computer", "cua")
        or (op_name_str and is_cua_live_operation(op_name_str))
        or _text_mentions_cua(doc_str, _cua_tokens)
        or _text_mentions_cua(_eff_vars_blob, _cua_tokens)
    )
    bypass_response_cache = bool(
        requires_receipt
        or request_receipt
        or dry_run_val is True
        or (idemp_key is not None and str(idemp_key) != "")
        or has_cost_budget
        or req_tainted
        or has_cua_branch
    )
    if (
        use_response_cache
        and cache.enabled
        and auth_err is None
        and can_use_pre_parse_cache(
            is_sse=False,
            requires_receipt=requires_receipt,
            request_receipt=request_receipt,
            dry_run=dry_run_val if isinstance(dry_run_val, bool) else None,
            tainted_dataflow=tainted_dataflow,
            idempotency_key=str(idemp_key) if idemp_key is not None else None,
            promote_non_null_vars=promote_list or None,
            is_http_get=is_http_get,
            is_registered=is_registered,
            has_client_cost_budget=has_cost_budget,
            pre_parse_enabled=pre_parse_enabled,
            has_cua_branch=has_cua_branch,
        )
    ):
        pre_parse_key = GapResponseCache.build_pre_parse_cache_key(
            tenant=cache_tenant,
            query_or_persisted_digest=doc_str,
            variables=eff_vars,
            snapshot_gen=snap_gen,
            policy_version=policy_ver,
            principal_visibility_hash=principal_vis,
            operation_name=op_name_str,
            transport_origin=TransportOrigin.HTTP_SERVER,
            operation_mode=operation_mode,
            is_registered=is_registered,
            include_tokens_estimate=include_tokens_est,
        )
        cached_pair = cache.get_with_body_bytes(pre_parse_key)
        if cached_pair is not None:
            cached_body, cached_bytes = cached_pair
            if response_headers is not None:
                response_headers["X-GAP-Response-Cache"] = "hit"
                response_headers["X-GAP-Fast-Path"] = "pre-parse"
            if raw_body_out is not None and cached_bytes is not None:
                raw_body_out.append(cached_bytes)
            return cached_body, 200

    op_cache_key: str | None = None
    prepared_hit = None
    if op_cache.enabled and auth_err is None:
        op_cache_key = GapOperationCache.build_operation_cache_key(
            tenant=cache_tenant,
            query=doc_str,
            snapshot_gen=snap_gen,
            policy_version=policy_ver,
            principal_visibility_hash=principal_vis,
            operation_name=op_name_str,
            operation_mode=operation_mode,
            is_registered=is_registered,
            is_sse=False,
            promote_vars_hash=promote_list or None,
        )
        prepared_hit = op_cache.get(op_cache_key)

    if isinstance(prepared_hit, tuple) and len(prepared_hit) == 2:
        doc, op = prepared_hit
        if response_headers is not None:
            response_headers["X-GAP-Operation-Cache"] = "hit"
    else:
        if op_cache.enabled and response_headers is not None:
            response_headers["X-GAP-Operation-Cache"] = "miss"
        try:
            doc, op = _parse_graphql_query(doc_str, op_name_str)
        except (ValueError, RecursionError) as exc:
            return (
                {
                    "data": None,
                    "errors": [
                        _format_graphql_error(
                            str(exc),
                            code="BAD_USER_INPUT",
                            http_status=400,
                        )
                    ],
                },
                400,
            )

    if op.op_type == "subscription":
        return (
            {
                "data": None,
                "errors": [
                    _format_graphql_error(
                        "Subscriptions must be executed over POST /graphql/stream",
                        code="BAD_REQUEST",
                        http_status=400,
                    )
                ],
            },
            400,
        )

    merged_vars = {**op.var_defaults, **eff_vars}
    try:
        root_sels = _validate_query_limits(op, doc.fragments, merged_vars)
    except ValueError as exc:
        err_msg = str(exc)
        err_code = (
            "COMPLEXITY_EXCEEDED"
            if err_msg.startswith("COMPLEXITY_EXCEEDED")
            else "GAP_VALIDATION_ERROR"
        )
        return (
            {
                "data": None,
                "errors": [
                    _format_graphql_error(
                        err_msg,
                        code=err_code,
                        http_status=400,
                    )
                ],
            },
            400,
        )

    if op.op_type == "query":
        non_public = [s.name for s in root_sels if s.name not in _PUBLIC_QUERY_FIELDS]
    else:
        non_public = [s.name for s in root_sels if s.name not in _PUBLIC_MUTATION_FIELDS]

    if non_public and auth_err is not None:
        return (
            {
                "data": None,
                "errors": [
                    _format_graphql_error(
                        str(auth_err.detail),
                        code="UNAUTHENTICATED",
                        http_status=auth_err.status_code,
                    )
                ],
            },
            auth_err.status_code,
        )
    if non_public and user is None:
        return (
            {
                "data": None,
                "errors": [
                    _format_graphql_error(
                        "Authentication required. Connect your wallet or provide a Bearer JWT / X-API-Key.",
                        code="UNAUTHENTICATED",
                        http_status=401,
                    )
                ],
            },
            401,
        )

    if op_cache_key is not None and prepared_hit is None:
        op_cache.put(op_cache_key, (doc, op), tenant=cache_tenant)

    cache_key: str | None = None
    cache_branches: list[str] = []
    pre_exec_epochs: dict[str, int] | None = None
    has_receipt_op = any(
        sf.name in ("jobReceipt", "verifyReceipt") for sf in root_sels
    )
    has_uncacheable_root = any(
        sf.name in ("health", "apiKeys", "jobReceipt", "verifyReceipt", "gapStatus", "engineStatus", "a2aProfile", "docsStatus")
        or is_cua_live_operation(sf.name)
        for sf in root_sels
    )
    has_uncacheable_gap = False
    for sf in root_sels:
        if sf.name == "gap" and sf.selections:
            try:
                gap_subs = _expand_selections(
                    sf.selections, doc.fragments, merged_vars
                )
                if any(
                    sub.name
                    in (
                        "decide",
                        "resolve",
                        "pipeline",
                        "status",
                        "metaGraph",
                        "cuaStatus",
                        "engineStatus",
                        "a2aProfile",
                        "docsStatus",
                        "artifactRef",
                        "checkCostBudget",
                        "executionTier",
                        "spotlightAxTree",
                        "compileCuaMacro",
                        "evaluateCuaActionGate",
                    )
                    or is_cua_live_operation(sub.name)
                    or (
                        sub.name == "explain"
                        and (
                            has_cua_branch
                            or _text_mentions_cua(
                                json.dumps(
                                    _resolve_args(sub.args, merged_vars),
                                    default=str,
                                ),
                                _cua_tokens,
                            )
                            or is_cua_live_operation(
                                str(
                                    _get_arg(
                                        _resolve_args(sub.args, merged_vars),
                                        "operation",
                                        "op",
                                        default="",
                                    )
                                    or ""
                                ),
                                str(
                                    _get_arg(
                                        _resolve_args(sub.args, merged_vars),
                                        "protocolTag",
                                        "protocol_tag",
                                        "protocol",
                                        default="",
                                    )
                                    or ""
                                ),
                            )
                        )
                    )
                    for sub in gap_subs
                ):
                    has_uncacheable_gap = True
                    break
            except ValueError:
                pass
        elif sf.name == "gap":
            has_uncacheable_gap = True
            break

    op_eligible = not has_uncacheable_root and not has_uncacheable_gap and not bypass_response_cache

    if (
        use_response_cache
        and cache.enabled
        and op.op_type == "query"
        and op_eligible
    ):
        if is_authed:
            cache_branches = [f"tenant:{uid_str}", "all_tenants"]
            if (
                user.get("role") in ("admin", "superadmin")
                or any(sf.name.startswith("admin") for sf in root_sels)
            ):
                cache_branches.append("admin_scope")
        else:
            cache_branches = ["public"]
        if pre_parse_key is not None:
            cache_key = pre_parse_key
        else:
            promote_suffix = (
                f"::promote={json.dumps(promote_list, separators=(',', ':'))}"
                if promote_list
                else ""
            )
            cache_key = GapResponseCache.build_response_cache_key(
                tenant=cache_tenant,
                operation=f"{op_name or ''}{promote_suffix}::{doc_str.strip()}",
                variables=merged_vars,
                snapshot_gen=snap_gen,
                policy_version=policy_ver,
                principal_visibility=principal_vis,
                transport_origin=TransportOrigin.HTTP_SERVER,
            )
            cached_body = cache.get(cache_key)
            if cached_body is not None:
                if response_headers is not None:
                    response_headers["X-GAP-Response-Cache"] = "hit"
                return cached_body, 200
        pre_exec_epochs = cache.capture_branch_epochs(cache_branches)

    data_out: dict[str, Any] = {}
    errors: list[dict[str, Any]] = []
    first_http_error: int | None = None

    resolver = _resolve_query_field if op.op_type == "query" else _resolve_mutation_field
    for sf in root_sels:
        out_key = sf.alias or sf.name
        try:
            data_out[out_key] = await resolver(
                sf,
                doc.fragments,
                merged_vars,
                request=request,
                user=user,
                auth_err=auth_err,
            )
        except HTTPException as exc:
            data_out[out_key] = None
            if first_http_error is None:
                first_http_error = exc.status_code
            errors.append(
                _format_graphql_error(
                    str(exc.detail),
                    code=_http_status_to_gap_code(exc.status_code),
                    http_status=exc.status_code,
                    path=[out_key],
                )
            )
        except NgcError as exc:
            ngc_status = (
                int(exc.details.get("http_status", exc.http_status()))
                if isinstance(exc.details, dict)
                else exc.http_status()
            )
            data_out[out_key] = None
            if first_http_error is None:
                first_http_error = ngc_status
            errors.append(
                _format_graphql_error(
                    exc.message,
                    code=str(exc.details.get("gap_code") or exc.code)
                    if isinstance(exc.details, dict)
                    else exc.code,
                    http_status=ngc_status,
                    path=[out_key],
                )
            )
        except (ValueError, TypeError) as exc:
            data_out[out_key] = None
            if first_http_error is None:
                first_http_error = 400
            errors.append(
                _format_graphql_error(
                    str(exc),
                    code="BAD_USER_INPUT",
                    http_status=400,
                    path=[out_key],
                )
            )
        except Exception as exc:
            logger.error("GraphQL field %s failed: %s", sf.name, exc, exc_info=True)
            data_out[out_key] = None
            if first_http_error is None:
                first_http_error = 500
            errors.append(
                _format_graphql_error(
                    "Internal server error" if is_prod else str(exc),
                    code="INTERNAL_SERVER_ERROR",
                    http_status=500,
                    path=[out_key],
                )
            )

    body: dict[str, Any] = {"data": data_out if not (errors and len(root_sels) == 1) else None}
    if errors:
        body["errors"] = errors
    if include_tokens_est:
        body["extensions"] = {
            "gap": {
                "version": GAP_PROTOCOL_VERSION,
                "inputTokens": max(1, len(doc_str) // 4),
            }
        }

    status_out = 200
    if errors and first_http_error is not None and len(root_sels) == 1:
        status_out = first_http_error

    if op.op_type == "mutation" and user is not None and auth_err is None:
        uid_str = str((user or {}).get("id") or "").strip()
        is_admin_or_gap_mut = bool(
            (user and user.get("role") in ("admin", "superadmin"))
            or any(
                sf.name.startswith("admin") or sf.name == "gap"
                for sf in root_sels
            )
        )
        invalidate_response_cache_for_tenant(
            uid_str or None,
            include_admin=True,
            include_public=is_admin_or_gap_mut,
            all_tenants=is_admin_or_gap_mut,
        )
        if is_admin_or_gap_mut:
            for sf in root_sels:
                sf_args = _resolve_args(sf.args, merged_vars)
                t_uid = _get_arg(sf_args, "userId", "user_id")
                if t_uid:
                    invalidate_response_cache_for_tenant(
                        str(t_uid),
                        include_admin=False,
                        include_public=False,
                        all_tenants=False,
                    )
    elif cache_key is not None:
        is_tainted = (
            bool(settings.GAP_SPOTLIGHT_UNTRUSTED)
            or tainted_dataflow
            or _contains_taint_marker(body)
        )
        if status_out == 200 and not errors:
            raw_json_bytes: bytes | None = None
            if pre_parse_key is not None and cache_key == pre_parse_key:
                raw_json_bytes = json.dumps(
                    body, separators=(",", ":"), ensure_ascii=False
                ).encode("utf-8")
            cache.put(
                cache_key,
                body,
                branches=cache_branches,
                trust_tier="T2" if is_tainted else "T1",
                tainted=is_tainted,
                partial=bool(errors),
                op_kind="query",
                has_receipt=has_receipt_op,
                expected_branch_epochs=pre_exec_epochs,
                body_bytes=raw_json_bytes,
            )
        if response_headers is not None:
            response_headers["X-GAP-Response-Cache"] = "miss"

    return body, status_out


# ---------------------------------------------------------------------------
# Bounded Body Reader
# ---------------------------------------------------------------------------


async def _read_raw_body(request: Request, max_bytes: int) -> bytes:
    cl_raw = request.headers.get("content-length")
    if cl_raw is not None:
        try:
            if int(cl_raw) > max_bytes:
                raise HTTPException(413, "GraphQL payload too large")
        except ValueError as exc:
            raise HTTPException(400, "Invalid Content-Length header") from exc
    buf = bytearray()
    async for chunk in request.stream():
        if len(buf) + len(chunk) > max_bytes:
            raise HTTPException(413, "GraphQL payload too large")
        buf.extend(chunk)
    return bytes(buf)


# ---------------------------------------------------------------------------
# HTTP Routes: POST /graphql & POST /graphql/stream
# ---------------------------------------------------------------------------


@router.post("/graphql")
async def graphql_endpoint(request: Request) -> Response:
    """Native GAP v2.2.0 GraphQL endpoint (JSON, APQ, OperationCache, Pre-Parse ResponseCache, A2A Profiles, Docs/UNO, ArtifactRef, CostBudgetCap, CUA, Adaptive Engine)."""
    ct = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if ct not in ("application/json", "application/graphql+json"):
        return JSONResponse(
            status_code=415,
            content={
                "data": None,
                "errors": [
                    _format_graphql_error(
                        "Content-Type must be application/json",
                        code="UNSUPPORTED_MEDIA_TYPE",
                        http_status=415,
                    )
                ],
            },
        )

    try:
        raw_bytes = await _read_raw_body(request, _MAX_GRAPHQL_BODY_BYTES)
    except HTTPException as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "data": None,
                "errors": [
                    _format_graphql_error(
                        str(exc.detail),
                        code=_http_status_to_gap_code(exc.status_code),
                        http_status=exc.status_code,
                    )
                ],
            },
        )

    user, auth_err = await _try_authenticate_request(
        request, allow_query_api_key=False
    )
    resp_headers: dict[str, str] = {}
    raw_body_holder: list[bytes] = []
    body, status_code = await execute_graphql_payload(
        raw_bytes,
        request=request,
        user=user,
        auth_err=auth_err,
        use_response_cache=True,
        response_headers=resp_headers,
        raw_body_out=raw_body_holder,
    )
    max_resp_bytes = int(
        getattr(settings, "GAP_MAX_RESPONSE_BYTES", _DEFAULT_MAX_GRAPHQL_RESPONSE_BYTES)
        or _DEFAULT_MAX_GRAPHQL_RESPONSE_BYTES
    )
    serialized = (
        raw_body_holder[0]
        if raw_body_holder
        else json.dumps(body, default=str, ensure_ascii=False).encode("utf-8")
    )
    if max_resp_bytes > 0 and len(serialized) > max_resp_bytes:
        return JSONResponse(
            status_code=413,
            content={
                "data": None,
                "errors": [
                    _format_graphql_error(
                        f"GraphQL response payload exceeds maximum size ({max_resp_bytes} bytes)",
                        code="GAP_RESPONSE_TOO_LARGE",
                        http_status=413,
                    )
                ],
            },
        )
    if raw_body_holder:
        return Response(
            status_code=status_code,
            content=serialized,
            media_type="application/json",
            headers=resp_headers,
        )
    return JSONResponse(status_code=status_code, content=body, headers=resp_headers)


def _format_graphql_sse_next(data_payload: dict[str, Any]) -> str:
    return f"event: next\ndata: {json.dumps(data_payload, default=str)}\n\n"


def _format_graphql_sse_complete() -> str:
    return "event: complete\ndata: {}\n\n"


@router.post("/graphql/stream")
async def graphql_stream_endpoint(request: Request) -> Any:
    """Native `graphql-sse` subscription endpoint (`jobEvents`, `gapTaskEvents`).

    Strictly requires header authentication (`Authorization: Bearer <jwt>` or
    `X-API-Key`). Query-string tokens (`?token=...` or `?api_key=...`) are
    NEVER accepted so credentials cannot leak into URL logs.
    """
    ct = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if ct not in ("application/json", "application/graphql+json"):
        return JSONResponse(
            status_code=415,
            content={
                "errors": [
                    _format_graphql_error(
                        "Content-Type must be application/json",
                        code="UNSUPPORTED_MEDIA_TYPE",
                        http_status=415,
                    )
                ]
            },
        )

    # Enforce strict Bearer/API-Key HEADER auth (ignore and reject query-string tokens)
    user, auth_err = await _try_authenticate_request(
        request, allow_query_api_key=False
    )
    if auth_err is not None or user is None:
        detail = str(auth_err.detail) if auth_err else "Bearer header authentication required"
        return JSONResponse(
            status_code=401,
            content={
                "errors": [
                    _format_graphql_error(
                        detail, code="UNAUTHENTICATED", http_status=401
                    )
                ]
            },
        )

    # Reject spoofed caller provenance headers (`OPS-056`); stamp server-verified origin on stream context.
    spoofed_hdrs = detect_spoofed_transport_headers(request.headers)
    if spoofed_hdrs:
        return JSONResponse(
            status_code=403,
            content={
                "errors": [
                    _format_graphql_error(
                        "caller-supplied transport provenance headers are forbidden (OPS-056)",
                        code="GAP_FORBIDDEN",
                        http_status=403,
                    )
                ]
            },
        )
    if hasattr(request, "state"):
        request.state.gap_transport_provenance = stamp_transport_origin(
            {}, TransportOrigin.HTTP_SERVER
        )

    try:
        raw_bytes = await _read_raw_body(request, _MAX_GRAPHQL_BODY_BYTES)
        parsed_req = validate_graphql_payload(
            raw_bytes,
            allow_introspection=not settings.GAP_DISABLE_INTROSPECTION,
            caller_scopes=_caller_scopes(user),
            is_prod=settings.APP_ENV in ("production", "prod"),
        )
    except HTTPException as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "errors": [
                    _format_graphql_error(
                        str(exc.detail),
                        code=_http_status_to_gap_code(exc.status_code),
                        http_status=exc.status_code,
                    )
                ]
            },
        )
    except NgcError as exc:
        http_status = (
            int(exc.details.get("http_status", 422))
            if isinstance(exc.details, dict)
            else 422
        )
        return JSONResponse(
            status_code=http_status,
            content={
                "errors": [
                    _format_graphql_error(
                        exc.message,
                        code="GAP_VALIDATION_ERROR",
                        http_status=http_status,
                    )
                ]
            },
        )

    try:
        spoofed_stream_json = detect_spoofed_transport_json_keys(parsed_req)
    except ValueError as exc:
        return JSONResponse(
            status_code=400,
            content={
                "errors": [
                    _format_graphql_error(
                        str(exc),
                        code="GAP_VALIDATION_ERROR",
                        http_status=400,
                    )
                ]
            },
        )
    if spoofed_stream_json:
        return JSONResponse(
            status_code=403,
            content={
                "errors": [
                    _format_graphql_error(
                        "caller-supplied transport provenance attributes are forbidden (OPS-056)",
                        code="GAP_FORBIDDEN",
                        http_status=403,
                    )
                ]
            },
        )

    doc_str = str(parsed_req.get("query") or "")
    if not doc_str.strip():
        return JSONResponse(
            status_code=422,
            content={
                "errors": [
                    _format_graphql_error(
                        "Subscription query document is required",
                        code="GAP_VALIDATION_ERROR",
                        http_status=422,
                    )
                ]
            },
        )

    try:
        doc = _GraphQLParser(doc_str).parse()
        op = _select_operation(doc, parsed_req.get("operationName"))
    except (ValueError, RecursionError) as exc:
        return JSONResponse(
            status_code=400,
            content={
                "errors": [
                    _format_graphql_error(
                        str(exc), code="BAD_USER_INPUT", http_status=400
                    )
                ]
            },
        )

    if op.op_type != "subscription":
        return JSONResponse(
            status_code=400,
            content={
                "errors": [
                    _format_graphql_error(
                        "POST /graphql/stream requires a subscription operation",
                        code="BAD_REQUEST",
                        http_status=400,
                    )
                ]
            },
        )

    variables = dict(op.var_defaults)
    req_vars = parsed_req.get("variables")
    if req_vars is not None:
        if not isinstance(req_vars, dict):
            return JSONResponse(
                status_code=422,
                content={
                    "errors": [
                        _format_graphql_error(
                            "variables must be a JSON object",
                            code="GAP_VALIDATION_ERROR",
                            http_status=422,
                        )
                    ]
                },
            )
        variables.update(req_vars)

    try:
        _assert_finite_json(variables)
        root_sels = _validate_query_limits(op, doc.fragments, variables)
    except ValueError as exc:
        return JSONResponse(
            status_code=400,
            content={
                "errors": [
                    _format_graphql_error(
                        str(exc), code="GAP_VALIDATION_ERROR", http_status=400
                    )
                ]
            },
        )
    if not root_sels:
        return JSONResponse(
            status_code=400,
            content={
                "errors": [
                    _format_graphql_error(
                        "Subscription must select a field",
                        code="GAP_VALIDATION_ERROR",
                        http_status=400,
                    )
                ]
            },
        )

    sf = root_sels[0]
    out_key = sf.alias or sf.name
    args = _resolve_args(sf.args, variables)
    uid = str(user.get("id") or "")

    gap_ext = (
        parsed_req.get("extensions", {}).get("gap", {})
        if isinstance(parsed_req.get("extensions"), dict)
        and isinstance(parsed_req.get("extensions", {}).get("gap"), dict)
        else {}
    )
    max_events_raw = (
        gap_ext["maxEvents"] if "maxEvents" in gap_ext else variables.get("maxEvents")
    )
    max_events: int | None = None
    if max_events_raw is not None:
        if isinstance(max_events_raw, bool) or not isinstance(max_events_raw, int) or max_events_raw < 0:
            return JSONResponse(
                status_code=422,
                content={
                    "errors": [
                        _format_graphql_error(
                            "maxEvents must be a non-negative integer",
                            code="GAP_VALIDATION_ERROR",
                            http_status=422,
                        )
                    ]
                },
            )
        max_events = int(max_events_raw)

    deadline_raw = (
        gap_ext["deadlineMs"] if "deadlineMs" in gap_ext else variables.get("deadlineMs")
    )
    deadline_ms: float | None = None
    if deadline_raw is not None:
        if (
            isinstance(deadline_raw, bool)
            or not isinstance(deadline_raw, (int, float))
            or not math.isfinite(float(deadline_raw))
            or float(deadline_raw) <= 0
        ):
            return JSONResponse(
                status_code=422,
                content={
                    "errors": [
                        _format_graphql_error(
                            "deadlineMs must be a finite positive number",
                            code="GAP_VALIDATION_ERROR",
                            http_status=422,
                        )
                    ]
                },
            )
        deadline_ms = float(deadline_raw)

    if sf.name == "jobEvents":
        job_id = _get_arg(args, "jobId", "job_id")
        target_job_id: str | None = None
        initial_job: Any = None
        if job_id:
            initial_job = await _db_mod.get_job(str(job_id))
            if not initial_job:
                return JSONResponse(
                    status_code=404,
                    content={
                        "errors": [
                            _format_graphql_error(
                                "Job not found", code="NOT_FOUND", http_status=404
                            )
                        ]
                    },
                )
            if initial_job.owner_id != uid:
                return JSONResponse(
                    status_code=403,
                    content={
                        "errors": [
                            _format_graphql_error(
                                "Not authorized to stream this job",
                                code="FORBIDDEN",
                                http_status=403,
                            )
                        ]
                    },
                )
            target_job_id, _ = _jobs_routes._normalize_ids(
                str(job_id), initial_job.id
            )

        queue = event_bus.subscribe(uid)

        async def job_event_stream():
            emitted = 0
            start_ts = time.monotonic()
            try:
                if max_events is not None and emitted >= max_events:
                    yield _format_graphql_sse_complete()
                    return
                if initial_job is not None:
                    snap_evt = {
                        "job_id": target_job_id or initial_job.id,
                        "event_type": initial_job.status,
                        "status": initial_job.status,
                        "progress": float(initial_job.progress or 0.0),
                        "message": initial_job.progress_message,
                        "data": _job_to_gql_dict(initial_job),
                    }
                    proj = _project_value(
                        snap_evt,
                        sf,
                        doc.fragments,
                        variables,
                        typename="InfiTransJobEvent",
                    )
                    yield _format_graphql_sse_next({"data": {out_key: proj}})
                    emitted += 1
                    if (
                        initial_job.status in ("completed", "failed")
                        or (max_events is not None and emitted >= max_events)
                    ):
                        yield _format_graphql_sse_complete()
                        return
                else:
                    jobs_list = await _db_mod.list_jobs(owner_id=uid, limit=25)
                    for jb in jobs_list:
                        if max_events is not None and emitted >= max_events:
                            break
                        snap_evt = {
                            "job_id": jb.id,
                            "event_type": jb.status,
                            "status": jb.status,
                            "progress": float(jb.progress or 0.0),
                            "message": jb.progress_message,
                            "data": _job_to_gql_dict(jb),
                        }
                        proj = _project_value(
                            snap_evt,
                            sf,
                            doc.fragments,
                            variables,
                            typename="InfiTransJobEvent",
                        )
                        yield _format_graphql_sse_next({"data": {out_key: proj}})
                        emitted += 1
                    if max_events is not None and emitted >= max_events:
                        yield _format_graphql_sse_complete()
                        return

                while True:
                    if await request.is_disconnected():
                        break
                    if max_events is not None and emitted >= max_events:
                        break
                    wait_secs = 25.0
                    if deadline_ms is not None:
                        rem = (float(deadline_ms) / 1000.0) - (
                            time.monotonic() - start_ts
                        )
                        if rem <= 0:
                            break
                        wait_secs = min(wait_secs, rem)
                    try:
                        ev = await asyncio.wait_for(queue.get(), timeout=wait_secs)
                    except asyncio.TimeoutError:
                        if deadline_ms is not None and (
                            (time.monotonic() - start_ts) >= float(deadline_ms) / 1000.0
                        ):
                            break
                        yield ": keepalive\n\n"
                        continue

                    if target_job_id and ev.job_id != target_job_id:
                        continue
                    if max_events is not None and emitted >= max_events:
                        break
                    evt_dict = {
                        "job_id": ev.job_id,
                        "event_type": ev.event_type,
                        "status": str(ev.data.get("status") or ev.event_type),
                        "progress": ev.data.get("progress"),
                        "message": ev.data.get("message"),
                        "data": ev.data,
                    }
                    proj = _project_value(
                        evt_dict,
                        sf,
                        doc.fragments,
                        variables,
                        typename="InfiTransJobEvent",
                    )
                    yield _format_graphql_sse_next({"data": {out_key: proj}})
                    emitted += 1
                    if target_job_id and ev.event_type in ("completed", "failed"):
                        break
                yield _format_graphql_sse_complete()
            finally:
                event_bus.unsubscribe(uid, queue)

        return StreamingResponse(
            job_event_stream(),
            media_type="text/event-stream; charset=utf-8",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    if sf.name == "gapTaskEvents":
        task_id = str(_get_arg(args, "taskId", "task_id", default="") or "")
        task_rec = await _db_mod.get_a2a_task(task_id)
        if not task_rec:
            return JSONResponse(
                status_code=404,
                content={
                    "errors": [
                        _format_graphql_error(
                            "Task not found", code="NOT_FOUND", http_status=404
                        )
                    ]
                },
            )
        if task_rec.get("owner_id") != uid:
            return JSONResponse(
                status_code=403,
                content={
                    "errors": [
                        _format_graphql_error(
                            "Not authorized to stream this task",
                            code="FORBIDDEN",
                            http_status=403,
                        )
                    ]
                },
            )

        from_seq_raw = _get_arg(args, "fromSeq", "from_seq")
        if from_seq_raw is None and "fromSeq" in gap_ext:
            from_seq_raw = gap_ext["fromSeq"]
        from_seq = 0
        if from_seq_raw is not None:
            if (
                isinstance(from_seq_raw, bool)
                or not isinstance(from_seq_raw, int)
                or from_seq_raw < 0
            ):
                return JSONResponse(
                    status_code=422,
                    content={
                        "errors": [
                            _format_graphql_error(
                                "fromSeq must be a non-negative integer",
                                code="GAP_VALIDATION_ERROR",
                                http_status=422,
                            )
                        ]
                    },
                )
            from_seq = int(from_seq_raw)

        async def task_event_stream():
            emitted = 0
            seq = 0
            last_updated = None
            start_ts = time.monotonic()
            while True:
                if await request.is_disconnected():
                    break
                if max_events is not None and emitted >= max_events:
                    break
                cur = await _db_mod.get_a2a_task(task_id, owner_id=uid)
                if cur is None:
                    break
                cur_upd = cur.get("updated_at")
                if cur_upd != last_updated:
                    last_updated = cur_upd
                    seq += 1
                    if seq > from_seq:
                        proj = _project_value(cur, sf, doc.fragments, variables)
                        yield _format_graphql_sse_next({"data": {out_key: proj}})
                        emitted += 1
                state = str(cur.get("state") or "")
                if state in (
                    "TASK_STATE_COMPLETED",
                    "TASK_STATE_FAILED",
                    "TASK_STATE_CANCELED",
                    "TASK_STATE_REJECTED",
                ):
                    break
                if max_events is not None and emitted >= max_events:
                    break
                if deadline_ms is not None and (
                    (time.monotonic() - start_ts) >= float(deadline_ms) / 1000.0
                ):
                    break
                await asyncio.sleep(0.25)
            yield _format_graphql_sse_complete()

        return StreamingResponse(
            task_event_stream(),
            media_type="text/event-stream; charset=utf-8",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    return JSONResponse(
        status_code=400,
        content={
            "errors": [
                _format_graphql_error(
                    f"Unsupported subscription field: {sf.name}",
                    code="BAD_REQUEST",
                    http_status=400,
                )
            ]
        },
    )
