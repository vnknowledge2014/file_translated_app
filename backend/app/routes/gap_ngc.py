"""Native GraphProtocol (GAP v2.2.0, Milestone M22+M23) NGC v1 Connector Endpoint (`gap.ngc.v1`).

Implements all 11 POST RPCs under `/gap/ngc/v1/*`:
  Describe, Query, Mutate, Subscribe, StartTask, GetTask,
  CancelTask, WatchTask, Sketch, Health, Explain

Strictly enforces NGC-002 / NGC-094 HTTP semantics, dual authentication
(JWT / API Key / X-GAP-Connector-Auth), INV-09 tenant isolation,
INV-18 anti-N+1 batching, NGC-032 ApprovalProof verification,
NGC-050 BLAKE3 bottom-k sketches, and ZERO external tool-bridge protocols.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import hmac
import inspect
import json
import logging
import os
import re
import threading
import time
import uuid
import weakref
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

import app.database as _db_mod
import app.storage as _storage_mod
from app.agent.gap_crypto import (
    ApprovalReplayGuard,
    GapRedactor,
    base64url_decode,
    blake3_hash,
    blake3_hex,
    build_unsigned_execution_receipt,
    canonical_args_hash,
    canonical_result_hash,
    ed25519_public_key_from_private,
    generate_ed25519_keypair,
    jcs_dumps,
    load_ed25519_privkey_pem,
    load_ed25519_pubkey_jwk,
    load_ed25519_pubkey_pem,
    load_or_generate_signing_key,
    pseudonymize_actor,
    sign_execution_receipt_eddsa_jcs_2022,
    verify_approval_proof_v2,
    wrap_untrusted_envelope,
)
from app.agent.gap_protocol import (
    DEFAULT_CURSOR_TTL_SECONDS,
    DEFAULT_ENGINE_BLOOM_FPR,
    DEFAULT_ENGINE_MAX_BLOOM_BYTES,
    DEFAULT_HEALTH_TIMEOUT_MS,
    DEFAULT_MAX_LINE_BYTES,
    DEFAULT_MAX_ROWS_PER_CHUNK,
    DEFAULT_MAX_SKETCH_SAMPLE,
    DEFAULT_TIMEOUT_MS,
    DEFAULT_CUA_DENIED_APPS,
    DOCS_MUTATION_OPERATIONS,
    DOCS_OPERATIONS,
    GAP_PROTOCOL_VERSION,
    MAX_EXPR_DEPTH,
    NGC_RPC_METHODS,
    NGC_WIRE_VERSION,
    PREDICATE_OP_VALUES,
    SUPPORTED_BRANCH_PROTOCOLS_COUNT,
    A2aRuntimeProfileConfig,
    AdaptiveEngineConfig,
    AdaptiveSelector,
    ArtifactRef,
    Complete,
    CostBudgetCap,
    InFlightLimiter,
    NgcError,
    RotatingNegativeShield,
    RowSetChunk,
    SlotRows,
    apply_order_by,
    build_translation_artifact_ref,
    check_model_context_permissions_policy,
    compile_cua_macro,
    compute_bottom_k_sketch,
    decode_cursor,
    detect_hardware_profile,
    encode_cursor,
    evaluate_predicate,
    evaluate_system1_decide,
    execute_foreach_batch,
    mask_and_spotlight_ax_tree,
    parse_call_context,
    project_selection,
    TransportOrigin,
    detect_spoofed_transport_headers,
    detect_spoofed_transport_json_keys,
    sanitize_ngc_error,
    scale_cluster_quota,
    stamp_transport_origin,
    validate_cua_action_gate,
)
from app.agent.system1 import system1_engine
from app.auth import (
    SCOPE_HIERARCHY,
    _resolve_api_key,
    authenticate_token,
    get_current_user,
)
from app.config import settings
from app.domains import SUPPORTED_DOMAINS, list_supported_domains
from app.event_bus import JobEvent, event_bus
from app.languages import SUPPORTED_LANGUAGES, list_languages
from app.routes.jobs import _enforce_retry_quota
from app.security import client_ip, upload_limiter

logger = logging.getLogger(__name__)
router = APIRouter(tags=["GAP NGC"])

# ---------------------------------------------------------------------------
# Constants, Branch SDL, Capabilities & Operation Catalog (`NGC-010`..`016`)
# ---------------------------------------------------------------------------

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
SUPPORTED_PREDICATE_OPS: tuple[str, ...] = PREDICATE_OP_VALUES[1:]
DESTRUCTIVE_MUTATIONS: frozenset[str] = frozenset({"deleteJob", "deleteGlossaryTerm"})
ALLOWED_START_TASK_OPERATIONS: frozenset[str] = frozenset(
    {
        "translateDocument",
        "trackJob",
        "verifyJob",
        "reviewJob",
        "retryJob",
        "approveHighSegments",
        "updateSegment",
        "addGlossaryTerms",
        "deleteGlossaryTerm",
        "deleteJob",
    }
)
_MAX_TASK_STORE_SIZE = 512
_MAX_PUBKEY_FILE_BYTES = 64 * 1024

INFITRANS_SCHEMA_SDL = """\
type InfiTransJob {
  id: ID!
  filename: String!
  file_type: String!
  status: String!
  progress: Float!
  progress_message: String
  error_message: String
  segments_count: Int
  output_path: String
  xliff_path: String
  export_xliff: Boolean!
  xliff_version: String!
  no_translate: Boolean!
  duration_seconds: Float
  source_lang: String!
  target_lang: String!
  domain: String!
  model: String
  vision_model: String
  vision_lane: String
  layout_mode: String
  translate_embedded_images: Boolean
  created_at: String
  updated_at: String
}

type InfiTransSegment {
  id: ID
  job_id: ID!
  index: Int!
  source: String!
  target: String
  edited: String
  confidence: Float!
  status: String!
  location: String
  created_at: String
}

type InfiTransGlossaryTerm {
  id: ID!
  source_lang: String!
  target_lang: String!
  domain: String!
  source_text: String!
  target_text: String!
  context: String
  created_at: String
}

type InfiTransLanguage {
  code: String!
  name: String!
  native_name: String!
  flag: String!
}

type InfiTransDomain {
  code: String!
  name: String!
  icon: String!
}

type InfiTransBillingStatus {
  plan: String!
  pages_used: Int!
  pages_limit: Int
  plan_expires_at: String
  solana_network: String!
}

type InfiTransReceipt {
  id: ID!
  job_id: ID!
  receipt_id: String!
  request_id: String!
  audit_seq: String!
  audit_record_hash: String!
  audit_prev_hash: String!
  decision: String!
  valid_from: String!
  issuer: String!
  receipt_json: String!
}

type InfiTransMutationResult {
  ok: Boolean!
  message: String
  job_id: ID
  segment: InfiTransSegment
  approved_count: Int
  added_count: Int
  deleted: Boolean
  status: String
}

input GlossaryTermInput {
  source_text: String!
  target_text: String!
  context: String
}

type Query {
  listJobs(status: String, limit: Int): [InfiTransJob!]!
  getJob(job_id: ID!): InfiTransJob
  listJobSegments(job_id: ID!, filter_status: String): [InfiTransSegment!]!
  listGlossaryTerms(source_lang: String, target_lang: String, domain: String): [InfiTransGlossaryTerm!]!
  listLanguages: [InfiTransLanguage!]!
  listDomains: [InfiTransDomain!]!
  getBillingStatus: InfiTransBillingStatus!
  getJobReceipt(job_id: ID!): InfiTransReceipt
  decideDomain(text_sample: String!, domains: JSON): JSON!
  decideQuality(source: String!, target: String!, domain: String, source_lang: String): JSON!
  cuaInspectPolicy: JSON!
  cuaSpotlightTree(
    snapshot: JSON!
    source: String
    mask_sensitive: Boolean
    include_set_of_mark: Boolean
    permissions_policy: String
  ): JSON!
  engineStatus: JSON!
}

type Mutation {
  updateSegment(job_id: ID!, index: Int!, edited: String!): InfiTransMutationResult!
  approveHighSegments(job_id: ID!, threshold: Float): InfiTransMutationResult!
  addGlossaryTerms(
    terms: [GlossaryTermInput!]!
    replace: Boolean
    source_lang: String
    target_lang: String
    domain: String
  ): InfiTransMutationResult!
  deleteGlossaryTerm(term_id: ID!): InfiTransMutationResult!
  retryJob(
    job_id: ID!
    model: String
    vision_model: String
    vision_lane: String
    layout_mode: String
    translate_embedded_images: Boolean
  ): InfiTransMutationResult!
  deleteJob(job_id: ID!): InfiTransMutationResult!
  cuaCompileMacro(
    kind: String
    branchId: ID
    trace: [JSON!]!
    macroId: ID
    macro_id: String
    label: String
    hotkey: String
    destructiveHint: Boolean
    consequentialHint: Boolean
    stateChanging: Boolean
    externalEgress: Boolean
    idempotencyKey: String
    approvalProof: JSON
  ): JSON!
}
"""

DESCRIBE_CAPABILITIES: dict[str, Any] = {
    "foreachBatch": True,
    "predicateOps": list(SUPPORTED_PREDICATE_OPS),
    "orderBy": True,
    "pagination": "PAGINATION_CURSOR",
    "nativeTraverse": False,
    "subscribe": True,
    "tasks": True,
    "dryRun": True,
    "idempotency": True,
    "sketch": True,
    "explain": True,
    "asOf": False,
    "transportOrigin": True,
    "responseCache": True,
    "endpointUriV13": True,
    "clusterQuota": True,
    "gapbFraming": "v1",
    "operationCache": True,
    "preParseResponseCache": True,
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
    "declarativeLocalPeers": True,
    "inProcessSubgraph": True,
    "serverlessStdioPeer": True,
    "cliBranchAdapter": True,
    "localIpcNamedPipeConfig": True,
    "localIpcNamedPipeRuntime": False,
    "adaptiveEngine": True,
    "negativeOnlyFilters": True,
    "artifactRefEnvelope": True,
    "costBudgetCap": True,
    "docsAdapter": True,
    "unoBridgeSupported": True,
    "supportedBranchProtocols": SUPPORTED_BRANCH_PROTOCOLS_COUNT,
}


def get_ngc_a2a_profile_config() -> A2aRuntimeProfileConfig:
    """Builds the validated active `[a2a]` runtime profile config from backend settings."""
    return A2aRuntimeProfileConfig(
        runtime_profile=str(getattr(settings, "GAP_A2A_RUNTIME_PROFILE", "lite") or "lite").strip().lower(),
        fleet_introspection_enabled=bool(getattr(settings, "GAP_A2A_FLEET_INTROSPECTION_ENABLED", False)),
        require_mtls_or_ipc=bool(getattr(settings, "GAP_A2A_REQUIRE_MTLS_OR_IPC", True)),
        max_trust_tier=str(getattr(settings, "GAP_A2A_MAX_TRUST_TIER", "T1") or "T1").strip().upper(),
        max_entries=int(getattr(settings, "GAP_A2A_MAX_ENTRIES", 256)),
    )


def build_a2a_profile_payload() -> dict[str, Any]:
    """Returns active `[a2a]` dual-tier runtime profile posture (`PROF-001`..`PROF-008`)."""
    return get_ngc_a2a_profile_config().to_dict()


def build_docs_status_payload() -> dict[str, Any]:
    """Returns `gap-ngc-docs` (`adapter-docs`) status metadata (`DOC-001`..`DOC-016`)."""
    return {
        "gapVersion": GAP_PROTOCOL_VERSION,
        "adapterDocsEnabled": True,
        "configuredEnabled": bool(getattr(settings, "GAP_DOCS_ENABLED", False)),
        "kind": str(getattr(settings, "GAP_DOCS_KIND", "pdf") or "pdf"),
        "supportedKinds": ["obsidian", "docs", "pdf", "office"],
        "retrievalMode": "vectorless",
        "allowOfficeWriteDefault": False,
        "allowOfficeWrite": bool(getattr(settings, "GAP_DOCS_ALLOW_OFFICE_WRITE", False)),
        "unoBridgeSupported": True,
        "unoBridgeConfigured": bool(str(getattr(settings, "GAP_DOCS_UNO_ENDPOINT", "") or "").strip()),
        "operations": list(DOCS_OPERATIONS),
        "mutationOperations": list(DOCS_MUTATION_OPERATIONS),
    }


def build_cost_budget_check_payload(estimated_cost_micros: int) -> dict[str, Any]:
    """Evaluates an estimated job cost against configured `CostBudgetCap` (`MED-005`)."""
    max_cost = int(getattr(settings, "GAP_TRANSLATION_MAX_COST_MICROS", 5_000_000))
    approve_above = int(getattr(settings, "GAP_TRANSLATION_APPROVAL_ABOVE_MICROS", 1_000_000))
    cap = CostBudgetCap(max_cost_micros=max_cost, require_approval_above_micros=approve_above)
    decision = cap.check_cost(int(estimated_cost_micros))
    return {
        "decision": decision.value,
        "costMicros": int(estimated_cost_micros),
        "maxCostMicros": max_cost,
        "requireApprovalAboveMicros": approve_above,
        "requiresApproval": decision.value == "requires_approval",
    }


def build_job_artifact_ref_dict(
    job_id: str,
    output_path: str | None,
    *,
    tenant_id: str = "default",
) -> dict[str, Any] | None:
    """Computes a validated `ArtifactRef` dict if `output_path` exists on disk (zero inline base64)."""
    if not output_path:
        return None
    p = Path(output_path)
    if not p.is_file():
        return None
    safe_id = re.sub(r"[^A-Za-z0-9._-]", "-", str(job_id))[:120] or "artifact"
    ttl = max(1, int(getattr(settings, "GAP_ARTIFACT_TTL_SECS", 86_400)))
    try:
        ref: ArtifactRef = build_translation_artifact_ref(
            p,
            artifact_id=f"job-{safe_id}",
            tenant_id=tenant_id,
            ttl_secs=ttl,
            trust_tier="T1",
        )
        return ref.to_dict()
    except (OSError, ValueError):
        return None

# M21 negative-only idempotency shield (`OPT-001`, `OPT-012`).
# Lazily initialized from `get_ngc_engine_config()` (`bloom_fpr`, `max_bloom_bytes`).
# Only short-circuits DB lookups when single-process/single-replica (`is_ngc_idempotency_shield_process_safe`)
# AND explicitly warmed (`bootstrap_ngc_idempotency_shield_from_db` / `warm_ngc_idempotency_shield`),
# guaranteeing 0% false negatives against pre-existing or cross-worker SurrealDB records.
_NGC_IDEMPOTENCY_SHIELD_LOCK = threading.RLock()
_NGC_IDEMPOTENCY_SHIELD: RotatingNegativeShield | None = None
_NGC_IDEMPOTENCY_SHIELD_WARMED = False
_NGC_IDEMPOTENCY_SHIELD_DEFAULT_ITEMS = 4_096


def get_ngc_engine_config() -> AdaptiveEngineConfig:
    """Builds the validated active `AdaptiveEngineConfig` from backend settings."""
    return AdaptiveEngineConfig(
        bloom_semi_join=bool(getattr(settings, "GAP_ENGINE_BLOOM_SEMI_JOIN", True)),
        idempotency_shield=bool(getattr(settings, "GAP_ENGINE_IDEMPOTENCY_SHIELD", True)),
        quantized_vector_mode=str(
            getattr(settings, "GAP_ENGINE_QUANTIZED_VECTOR_MODE", "auto") or "auto"
        ),
        redactor_automaton=bool(getattr(settings, "GAP_ENGINE_REDACTOR_AUTOMATON", True)),
        cedar_bitset_eval=bool(getattr(settings, "GAP_ENGINE_CEDAR_BITSET_EVAL", True)),
        slot_pool_ring=bool(getattr(settings, "GAP_ENGINE_SLOT_POOL_RING", True)),
        semi_join_selectivity_threshold=float(
            getattr(settings, "GAP_ENGINE_SEMI_JOIN_SELECTIVITY_THRESHOLD", 0.20)
        ),
        bloom_fpr=float(getattr(settings, "GAP_ENGINE_BLOOM_FPR", DEFAULT_ENGINE_BLOOM_FPR)),
        max_bloom_bytes=int(
            getattr(settings, "GAP_ENGINE_MAX_BLOOM_BYTES", DEFAULT_ENGINE_MAX_BLOOM_BYTES)
        ),
    )


def _parse_positive_worker_env(var_name: str) -> int:
    raw = str(os.environ.get(var_name, "") or "").strip()
    if not raw:
        return 1
    try:
        parsed = int(raw)
    except ValueError:
        return 2
    return parsed if parsed >= 1 else 2


def is_ngc_idempotency_shield_process_safe() -> bool:
    """True only when single-worker & single-replica so a process-local shield preserves 0% FN."""
    if not bool(getattr(settings, "GAP_ENGINE_IDEMPOTENCY_SHIELD", True)):
        return False
    replicas_raw = getattr(settings, "GAP_CLUSTER_REPLICAS", 1)
    try:
        replicas = int(replicas_raw if replicas_raw is not None else 1)
    except (TypeError, ValueError):
        return False
    if replicas > 1:
        return False
    if _parse_positive_worker_env("WEB_CONCURRENCY") > 1:
        return False
    if _parse_positive_worker_env("UVICORN_WORKERS") > 1:
        return False
    return True


def _ensure_shield_locked() -> RotatingNegativeShield:
    global _NGC_IDEMPOTENCY_SHIELD
    if _NGC_IDEMPOTENCY_SHIELD is None:
        eng = get_ngc_engine_config()
        _NGC_IDEMPOTENCY_SHIELD = RotatingNegativeShield(
            _NGC_IDEMPOTENCY_SHIELD_DEFAULT_ITEMS,
            eng.bloom_fpr,
            max_bloom_bytes=eng.max_bloom_bytes,
        )
    return _NGC_IDEMPOTENCY_SHIELD


def get_ngc_idempotency_shield() -> RotatingNegativeShield:
    """Returns the lazily initialized `RotatingNegativeShield` fronting `ngc_idempotency`."""
    with _NGC_IDEMPOTENCY_SHIELD_LOCK:
        return _ensure_shield_locked()


def is_ngc_idempotency_shield_warmed() -> bool:
    with _NGC_IDEMPOTENCY_SHIELD_LOCK:
        return _NGC_IDEMPOTENCY_SHIELD_WARMED


def should_bypass_ngc_idempotency_db(tenant_id: str, shield_key: str) -> bool:
    """Atomically checks safety, warm state, and definite absence under one lock (0% FN)."""
    with _NGC_IDEMPOTENCY_SHIELD_LOCK:
        if (
            not is_ngc_idempotency_shield_process_safe()
            or not _NGC_IDEMPOTENCY_SHIELD_WARMED
            or _NGC_IDEMPOTENCY_SHIELD is None
        ):
            return False
        return not _NGC_IDEMPOTENCY_SHIELD.might_contain_tenant_key(tenant_id, shield_key)


def record_ngc_idempotency_shield_key(tenant_id: str, shield_key: str) -> None:
    """Atomically inserts a persisted idempotency key into the process-local shield."""
    with _NGC_IDEMPOTENCY_SHIELD_LOCK:
        if bool(getattr(settings, "GAP_ENGINE_IDEMPOTENCY_SHIELD", True)):
            _ensure_shield_locked().insert_tenant_key(tenant_id, shield_key)


def reset_ngc_idempotency_shield(*, warmed: bool = False) -> RotatingNegativeShield:
    """Resets the NGC idempotency shield using configured `bloom_fpr` and `max_bloom_bytes`."""
    global _NGC_IDEMPOTENCY_SHIELD, _NGC_IDEMPOTENCY_SHIELD_WARMED
    eng = get_ngc_engine_config()
    with _NGC_IDEMPOTENCY_SHIELD_LOCK:
        _NGC_IDEMPOTENCY_SHIELD = RotatingNegativeShield(
            _NGC_IDEMPOTENCY_SHIELD_DEFAULT_ITEMS,
            eng.bloom_fpr,
            max_bloom_bytes=eng.max_bloom_bytes,
        )
        _NGC_IDEMPOTENCY_SHIELD_WARMED = bool(warmed) and is_ngc_idempotency_shield_process_safe()
        return _NGC_IDEMPOTENCY_SHIELD


def get_ngc_describe_capabilities() -> dict[str, Any]:
    """Returns a copy of `DESCRIBE_CAPABILITIES` with dynamic `negativeOnlyFilters` and `a2aRuntimeProfile`."""
    return {
        **copy.deepcopy(DESCRIBE_CAPABILITIES),
        "negativeOnlyFilters": bool(get_ngc_engine_config().idempotency_shield),
        "a2aRuntimeProfile": get_ngc_a2a_profile_config().runtime_profile,
        "fleetIntrospectionEnabled": get_ngc_a2a_profile_config().effective_fleet_introspection_enabled(),
    }


def warm_ngc_idempotency_shield(entries: list[tuple[str, str, str]]) -> RotatingNegativeShield:
    """Rebuilds and seeds `(tenant_id, operation, idempotency_key)` tuples atomically."""
    global _NGC_IDEMPOTENCY_SHIELD, _NGC_IDEMPOTENCY_SHIELD_WARMED
    eng = get_ngc_engine_config()
    expected_items = max(_NGC_IDEMPOTENCY_SHIELD_DEFAULT_ITEMS, len(entries))
    with _NGC_IDEMPOTENCY_SHIELD_LOCK:
        shield = RotatingNegativeShield(
            expected_items,
            eng.bloom_fpr,
            max_bloom_bytes=eng.max_bloom_bytes,
        )
        for tenant_id, op_name, idem_key in entries:
            if idem_key:
                shield.insert_tenant_key(tenant_id, f"{op_name}\x00{idem_key}")
        _NGC_IDEMPOTENCY_SHIELD = shield
        _NGC_IDEMPOTENCY_SHIELD_WARMED = is_ngc_idempotency_shield_process_safe()
        return shield


async def bootstrap_ngc_idempotency_shield_from_db(limit: int = 50_000) -> bool:
    """Warms the single-worker idempotency shield from SurrealDB, failing closed on truncation/error."""
    if not is_ngc_idempotency_shield_process_safe():
        reset_ngc_idempotency_shield(warmed=False)
        return False
    try:
        entries, truncated = await _db_mod.list_idempotency_keys(limit=limit)
    except Exception:
        reset_ngc_idempotency_shield(warmed=False)
        return False
    if truncated:
        reset_ngc_idempotency_shield(warmed=False)
        return False
    warm_ngc_idempotency_shield(entries)
    return is_ngc_idempotency_shield_warmed()


async def rotate_ngc_idempotency_shield_from_db(limit: int = 50_000) -> bool:
    """Atomically rotates shield windows while re-seeding unexpired DB keys (fail-closed on error)."""
    global _NGC_IDEMPOTENCY_SHIELD_WARMED
    if not is_ngc_idempotency_shield_process_safe():
        with _NGC_IDEMPOTENCY_SHIELD_LOCK:
            _NGC_IDEMPOTENCY_SHIELD_WARMED = False
        return False
    try:
        entries, truncated = await _db_mod.list_idempotency_keys(limit=limit)
    except Exception:
        with _NGC_IDEMPOTENCY_SHIELD_LOCK:
            _NGC_IDEMPOTENCY_SHIELD_WARMED = False
        return False
    if truncated:
        with _NGC_IDEMPOTENCY_SHIELD_LOCK:
            _NGC_IDEMPOTENCY_SHIELD_WARMED = False
        return False
    reseed = [(t, f"{op}\x00{k}") for t, op, k in entries if k]
    with _NGC_IDEMPOTENCY_SHIELD_LOCK:
        if not is_ngc_idempotency_shield_process_safe():
            _NGC_IDEMPOTENCY_SHIELD_WARMED = False
            return False
        shield = _ensure_shield_locked()
        shield.rotate_window(reseed_tenant_keys=reseed)
        _NGC_IDEMPOTENCY_SHIELD_WARMED = True
    return True


def build_engine_status_payload() -> dict[str, Any]:
    """Builds the live non-cacheable M21 `engineStatus` payload shared by GraphQL and NGC."""
    eng = get_ngc_engine_config()
    hw = detect_hardware_profile()
    with _NGC_IDEMPOTENCY_SHIELD_LOCK:
        shield = _ensure_shield_locked()
        warmed = _NGC_IDEMPOTENCY_SHIELD_WARMED
        process_safe = is_ngc_idempotency_shield_process_safe()
        shield_stats = shield.stats()
    return {
        "gapVersion": GAP_PROTOCOL_VERSION,
        "adaptiveEngine": True,
        "negativeOnlyFilters": bool(eng.idempotency_shield),
        "artifactRefEnvelope": True,
        "costBudgetCap": True,
        "docsAdapter": True,
        "unoBridgeSupported": True,
        "a2aRuntimeProfile": get_ngc_a2a_profile_config().runtime_profile,
        "zeroUnsafeGateway": True,
        "zeroNewCrates": True,
        "cacheable": False,
        "hardwareProfile": hw.to_dict(),
        "engine": eng.to_dict(),
        "selector": {
            "vectorSmall": AdaptiveSelector.select_vector_strategy(
                256, 384, eng.quantized_vector_mode, hw
            ),
            "vectorMedium": AdaptiveSelector.select_vector_strategy(
                10_000, 384, eng.quantized_vector_mode, hw
            ),
            "vectorLarge": AdaptiveSelector.select_vector_strategy(
                100_000, 384, eng.quantized_vector_mode, hw
            ),
            "joinSelective": AdaptiveSelector.select_join_strategy(128, 0.10, 8_192, eng),
            "joinDense": AdaptiveSelector.select_join_strategy(128, 0.80, 8_192, eng),
            "waitIdle": AdaptiveSelector.select_wait_strategy(5, hw),
            "waitBalanced": AdaptiveSelector.select_wait_strategy(40, hw),
            "waitHot": AdaptiveSelector.select_wait_strategy(95, hw),
            "s1Accelerator": AdaptiveSelector.select_s1_accelerator(16, 128, hw),
        },
        "idempotencyShield": {
            "enabled": bool(eng.idempotency_shield),
            "processSafe": process_safe,
            "warmed": warmed,
            "activeBypass": bool(process_safe and warmed),
            "bloomFpr": float(eng.bloom_fpr),
            "maxBloomBytes": int(eng.max_bloom_bytes),
            **shield_stats,
        },
    }


_DOMAIN_CODES: tuple[str, ...] = tuple(sorted(SUPPORTED_DOMAINS.keys()))
_LANG_CODES: tuple[str, ...] = tuple(sorted(SUPPORTED_LANGUAGES.keys()))
_SOURCE_LANG_CODES: tuple[str, ...] = ("auto", *_LANG_CODES)
_JOB_STATUS_ENUM: tuple[str, ...] = ("queued", "processing", "completed", "failed")
_SEGMENT_FILTER_ENUM: tuple[str, ...] = ("pending", "approved", "edited", "high", "low")
_CUA_KIND_ENUM: tuple[str, ...] = ("browser", "computer")


def _op_descriptor(
    name: str,
    kind: str,
    description: str,
    input_schema: dict[str, Any],
    output_schema: dict[str, Any],
    *,
    side_effect: str = "SE_NONE",
    idempotent: bool = True,
    supports_dry_run: bool = False,
    pagination: str = "PAGINATION_NONE",
    key_fields: list[str] | None = None,
    annotations: dict[str, str] | None = None,
    pos_examples: list[tuple[str, str]] | None = None,
    neg_examples: list[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    examples: list[dict[str, Any]] = []
    for intent, gapql in pos_examples or []:
        examples.append({"intent": intent, "gapql": gapql, "negative": False})
    for intent, gapql in neg_examples or []:
        examples.append({"intent": intent, "gapql": gapql, "negative": True})
    clean_annotations = {str(k): str(v) for k, v in (annotations or {}).items()}
    return {
        "name": name,
        "kind": kind,
        "description": description,
        "inputSchema": input_schema,
        "outputSchema": output_schema,
        "sideEffectHint": side_effect,
        "idempotentHint": idempotent,
        "supportsDryRun": supports_dry_run,
        "pagination": pagination,
        "keyFields": key_fields or [],
        "annotations": clean_annotations,
        "examples": examples,
    }


def _op_annotations(
    synopsis: str,
    *,
    required_scopes: str = "read",
    requires_approval: str = "false",
    approval_gate: str = "none",
    trust_tier: str = "T1",
    policy_effect: str = "permit",
    graphql_syntax: str = "query",
    return_kind: str = "object",
) -> dict[str, str]:
    anns = {
        "synopsis": synopsis[:120],
        "requiredScopes": required_scopes,
        "requiresApproval": requires_approval,
        "approvalGate": approval_gate,
        "trustTier": trust_tier,
        "policyEffect": policy_effect,
        "graphqlSyntax": graphql_syntax,
        "returnKind": return_kind,
    }
    if requires_approval != "false":
        anns["approvalProofVersion"] = "gap-approval-v2"
    return anns


OPERATIONS_CATALOG: list[dict[str, Any]] = [
    _op_descriptor(
        "listJobs",
        "QUERY",
        "List translation jobs owned by the authenticated tenant.",
        {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": list(_JOB_STATUS_ENUM),
                    "description": "Filter jobs by lifecycle status.",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 256,
                    "default": 20,
                    "description": "Maximum number of jobs to return.",
                },
            },
        },
        {"type": "array", "items": {"type": "object"}},
        pagination="PAGINATION_CURSOR",
        key_fields=["id"],
        annotations=_op_annotations("List tenant translation jobs with optional status filter"),
        pos_examples=[
            ("List all my translation jobs", "{ listJobs { id filename status } }"),
            ("Show completed translation jobs", '{ listJobs(status: "completed") { id filename progress } }'),
            ("Fetch my 10 most recent jobs", "{ listJobs(limit: 10) { id status created_at } }"),
        ],
        neg_examples=[
            ("Delete a translation job permanently", 'mutation { deleteJob(job_id: "jobs:1") { deleted } }'),
            ("Edit translated text in segment 0", 'mutation { updateSegment(job_id: "jobs:1", index: 0, edited: "x") { ok } }'),
        ],
    ),
    _op_descriptor(
        "getJob",
        "QUERY",
        "Fetch detailed metadata and status for a single tenant-owned translation job.",
        {
            "type": "object",
            "required": ["job_id"],
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "Tenant-owned job identifier (e.g. jobs:abc).",
                }
            },
        },
        {"type": "object"},
        key_fields=["id"],
        annotations=_op_annotations("Fetch metadata and status for a single translation job"),
        pos_examples=[
            ("Get details for translation job jobs:abc", '{ getJob(job_id: "jobs:abc") { id status progress } }'),
            ("Check output path and languages for job", '{ getJob(job_id: "jobs:abc") { output_path source_lang target_lang } }'),
            ("Inspect error message of failed job", '{ getJob(job_id: "jobs:abc") { id error_message } }'),
        ],
        neg_examples=[
            ("List all jobs across my account", "{ listJobs { id status } }"),
            ("Retry a failed job", 'mutation { retryJob(job_id: "jobs:abc") { status } }'),
        ],
    ),
    _op_descriptor(
        "listJobSegments",
        "QUERY",
        "Fetch review segments for one or more tenant-owned jobs (supports batched foreach).",
        {
            "type": "object",
            "required": ["job_id"],
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "Tenant-owned job identifier (e.g. jobs:abc).",
                },
                "filter_status": {
                    "type": "string",
                    "enum": list(_SEGMENT_FILTER_ENUM),
                    "description": "Filter segments by review status or confidence bucket.",
                },
            },
        },
        {"type": "array", "items": {"type": "object"}},
        pagination="PAGINATION_CURSOR",
        key_fields=["job_id", "index"],
        annotations=_op_annotations("Fetch review segments for one or more jobs (batched foreach)"),
        pos_examples=[
            ("List all segments for job jobs:abc", '{ listJobSegments(job_id: "jobs:abc") { index source target status } }'),
            ("Show pending low-confidence segments for review", '{ listJobSegments(job_id: "jobs:abc", filter_status: "pending") { index source target confidence } }'),
            ("Inspect edited segments in a translation job", '{ listJobSegments(job_id: "jobs:abc", filter_status: "edited") { index edited status } }'),
        ],
        neg_examples=[
            ("Approve all high-confidence segments", 'mutation { approveHighSegments(job_id: "jobs:abc") { approved_count } }'),
            ("List glossary terms for ja to vi", '{ listGlossaryTerms(source_lang: "ja", target_lang: "vi") { source_text target_text } }'),
        ],
    ),
    _op_descriptor(
        "listGlossaryTerms",
        "QUERY",
        "List tenant-isolated glossary terminology entries filtered by language pair and domain.",
        {
            "type": "object",
            "properties": {
                "source_lang": {
                    "type": "string",
                    "enum": list(_SOURCE_LANG_CODES),
                    "description": "Source ISO 639-1 language code or 'auto'.",
                },
                "target_lang": {
                    "type": "string",
                    "enum": list(_LANG_CODES),
                    "description": "Target ISO 639-1 language code.",
                },
                "domain": {
                    "type": "string",
                    "enum": list(_DOMAIN_CODES),
                    "description": "Translation specialization domain code.",
                },
            },
        },
        {"type": "array", "items": {"type": "object"}},
        pagination="PAGINATION_CURSOR",
        key_fields=["id"],
        annotations=_op_annotations("List tenant glossary terms by language pair and domain"),
        pos_examples=[
            ("List my IT glossary terms from Japanese to Vietnamese", '{ listGlossaryTerms(source_lang: "ja", target_lang: "vi", domain: "it") { id source_text target_text } }'),
            ("Show all glossary entries for my account", "{ listGlossaryTerms { id source_text target_text domain } }"),
            ("Fetch medical domain glossary terms", '{ listGlossaryTerms(domain: "medical") { source_text target_text } }'),
        ],
        neg_examples=[
            ("Add new glossary terms", 'mutation { addGlossaryTerms(terms: [{ source_text: "a", target_text: "b" }]) { added_count } }'),
            ("Delete a glossary term", 'mutation { deleteGlossaryTerm(term_id: "glossary:1") { deleted } }'),
        ],
    ),
    _op_descriptor(
        "listLanguages",
        "QUERY",
        "List all supported translation languages and auto-detect metadata.",
        {"type": "object", "properties": {}},
        {"type": "array", "items": {"type": "object"}},
        pagination="PAGINATION_CURSOR",
        key_fields=["code"],
        annotations=_op_annotations("List supported ISO 639-1 translation languages"),
        pos_examples=[
            ("List supported languages", "{ listLanguages { code name native_name } }"),
            ("Check if Japanese and Vietnamese are supported", "{ listLanguages { code name flag } }"),
            ("Show native names of supported languages", "{ listLanguages { code native_name } }"),
        ],
        neg_examples=[
            ("List supported translation domains", "{ listDomains { code name } }"),
            ("Check my billing plan usage", "{ getBillingStatus { plan pages_used } }"),
        ],
    ),
    _op_descriptor(
        "listDomains",
        "QUERY",
        "List supported domain translation profiles.",
        {"type": "object", "properties": {}},
        {"type": "array", "items": {"type": "object"}},
        pagination="PAGINATION_CURSOR",
        key_fields=["code"],
        annotations=_op_annotations("List supported translation domain specialization profiles"),
        pos_examples=[
            ("List supported translation domains", "{ listDomains { code name icon } }"),
            ("Check available domain specialization codes", "{ listDomains { code name } }"),
            ("Show domain profile names", "{ listDomains { name } }"),
        ],
        neg_examples=[
            ("List supported languages", "{ listLanguages { code name } }"),
            ("List translation jobs", "{ listJobs { id status } }"),
        ],
    ),
    _op_descriptor(
        "getBillingStatus",
        "QUERY",
        "Get current plan tier, monthly page quota usage, and network status for caller.",
        {"type": "object", "properties": {}},
        {"type": "object"},
        key_fields=["plan"],
        annotations=_op_annotations("Get caller billing plan, quota usage, and network status"),
        pos_examples=[
            ("Check my billing plan and monthly page quota", "{ getBillingStatus { plan pages_used pages_limit } }"),
            ("Verify plan expiration date", "{ getBillingStatus { plan plan_expires_at } }"),
            ("Check Solana billing network", "{ getBillingStatus { solana_network } }"),
        ],
        neg_examples=[
            ("List my translation jobs", "{ listJobs { id filename } }"),
            ("List glossary terminology", "{ listGlossaryTerms { source_text target_text } }"),
        ],
    ),
    _op_descriptor(
        "getJobReceipt",
        "QUERY",
        "Fetch or lazily issue the signed W3C VC v2.0 execution receipt for a completed tenant-owned job.",
        {
            "type": "object",
            "required": ["job_id"],
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "Completed tenant-owned job identifier (e.g. jobs:abc).",
                }
            },
        },
        {"type": "object"},
        key_fields=["receipt_id"],
        annotations=_op_annotations("Fetch signed W3C VC v2.0 receipt for a completed job"),
        pos_examples=[
            ("Fetch signed W3C VC execution receipt for job jobs:abc", '{ getJobReceipt(job_id: "jobs:abc") { receipt_id issuer audit_seq decision } }'),
            ("Retrieve audit chain hashes for completed translation job", '{ getJobReceipt(job_id: "jobs:abc") { job_id audit_record_hash audit_prev_hash valid_from } }'),
            ("Download raw verifiable credential JSON string for a job", '{ getJobReceipt(job_id: "jobs:abc") { id receipt_json } }'),
        ],
        neg_examples=[
            ("Delete a translation job permanently", 'mutation { deleteJob(job_id: "jobs:abc") { deleted } }'),
            ("List all translation jobs across tenant", "{ listJobs { id status } }"),
        ],
    ),
    _op_descriptor(
        "updateSegment",
        "MUTATION",
        "Update edited translation text for a specific segment in a tenant-owned job.",
        {
            "type": "object",
            "required": ["job_id", "index", "edited"],
            "properties": {
                "job_id": {"type": "string", "description": "Tenant-owned job identifier."},
                "index": {"type": "integer", "minimum": 0, "description": "Zero-based segment index."},
                "edited": {"type": "string", "description": "Updated translated text for the segment."},
            },
        },
        {"type": "object"},
        side_effect="SE_REVERSIBLE",
        idempotent=True,
        supports_dry_run=True,
        annotations=_op_annotations(
            "Update edited translation text for a single segment",
            required_scopes="translate",
            graphql_syntax="mutation",
        ),
        pos_examples=[
            ("Edit segment 0 translation text", 'mutation { updateSegment(job_id: "jobs:abc", index: 0, edited: "Updated text") { ok } }'),
            ("Fix wording in segment 3 of job jobs:abc", 'mutation { updateSegment(job_id: "jobs:abc", index: 3, edited: "Fixed") { ok segment { status } } }'),
            ("Replace translated text on segment 1", 'mutation { updateSegment(job_id: "jobs:abc", index: 1, edited: "New") { ok } }'),
        ],
        neg_examples=[
            ("Read segments without editing", '{ listJobSegments(job_id: "jobs:abc") { index target } }'),
            ("Delete the entire translation job", 'mutation { deleteJob(job_id: "jobs:abc") { deleted } }'),
        ],
    ),
    _op_descriptor(
        "approveHighSegments",
        "MUTATION",
        "Bulk-approve pending segments meeting or exceeding a confidence threshold.",
        {
            "type": "object",
            "required": ["job_id"],
            "properties": {
                "job_id": {"type": "string", "description": "Tenant-owned job identifier."},
                "threshold": {
                    "type": "number",
                    "minimum": 0.0,
                    "maximum": 1.0,
                    "default": 0.85,
                    "description": "Minimum confidence score (0.0..1.0) to auto-approve.",
                },
            },
        },
        {"type": "object"},
        side_effect="SE_REVERSIBLE",
        idempotent=True,
        supports_dry_run=True,
        annotations=_op_annotations(
            "Bulk-approve pending segments meeting confidence threshold",
            required_scopes="translate",
            graphql_syntax="mutation",
        ),
        pos_examples=[
            ("Approve all high-confidence segments for job jobs:abc", 'mutation { approveHighSegments(job_id: "jobs:abc") { approved_count } }'),
            ("Approve segments with confidence >= 0.9", 'mutation { approveHighSegments(job_id: "jobs:abc", threshold: 0.9) { approved_count } }'),
            ("Bulk approve confident segments after review", 'mutation { approveHighSegments(job_id: "jobs:abc", threshold: 0.85) { ok approved_count } }'),
        ],
        neg_examples=[
            ("Edit a single segment's text", 'mutation { updateSegment(job_id: "jobs:abc", index: 0, edited: "x") { ok } }'),
            ("View job status", '{ getJob(job_id: "jobs:abc") { status } }'),
        ],
    ),
    _op_descriptor(
        "addGlossaryTerms",
        "MUTATION",
        "Add or replace glossary terms scoped to the authenticated tenant.",
        {
            "type": "object",
            "required": ["terms"],
            "properties": {
                "terms": {
                    "type": "array",
                    "description": "Glossary terminology entries to insert or replace.",
                    "items": {
                        "type": "object",
                        "required": ["source_text", "target_text"],
                        "properties": {
                            "source_text": {"type": "string", "description": "Source term text."},
                            "target_text": {"type": "string", "description": "Preferred target translation."},
                            "context": {"type": "string", "description": "Optional disambiguation note."},
                        },
                    },
                },
                "replace": {"type": "boolean", "default": False, "description": "Replace existing entries when true."},
                "source_lang": {"type": "string", "enum": list(_SOURCE_LANG_CODES), "description": "Source language code."},
                "target_lang": {"type": "string", "enum": list(_LANG_CODES), "description": "Target language code."},
                "domain": {"type": "string", "enum": list(_DOMAIN_CODES), "description": "Translation domain code."},
            },
        },
        {"type": "object"},
        side_effect="SE_REVERSIBLE",
        idempotent=False,
        supports_dry_run=True,
        annotations=_op_annotations(
            "Add or replace tenant-scoped glossary terminology entries",
            required_scopes="translate",
            graphql_syntax="mutation",
        ),
        pos_examples=[
            ("Add technical glossary terms for ja->vi", 'mutation { addGlossaryTerms(terms: [{ source_text: "認証", target_text: "Xác thực" }], source_lang: "ja", target_lang: "vi") { added_count } }'),
            ("Replace IT glossary entries", 'mutation { addGlossaryTerms(terms: [{ source_text: "画面", target_text: "Màn hình" }], replace: true, domain: "it") { ok } }'),
            ("Append a single glossary mapping", 'mutation { addGlossaryTerms(terms: [{ source_text: "契約", target_text: "Hợp đồng" }], replace: false) { added_count } }'),
        ],
        neg_examples=[
            ("Query existing glossary terms", "{ listGlossaryTerms { source_text target_text } }"),
            ("Remove a glossary term by id", 'mutation { deleteGlossaryTerm(term_id: "glossary:1") { deleted } }'),
        ],
    ),
    _op_descriptor(
        "deleteGlossaryTerm",
        "MUTATION",
        "Permanently delete a tenant-owned glossary term (requires ApprovalProof when configured).",
        {
            "type": "object",
            "required": ["term_id"],
            "properties": {
                "term_id": {"type": "string", "description": "Tenant-owned glossary term identifier."}
            },
        },
        {"type": "object"},
        side_effect="SE_IRREVERSIBLE",
        idempotent=True,
        supports_dry_run=True,
        annotations=_op_annotations(
            "Permanently delete a glossary term (four-eyes ApprovalProof)",
            required_scopes="translate,approval",
            requires_approval="true",
            approval_gate="four_eyes_v2",
            policy_effect="permit_with_approval",
            graphql_syntax="mutation",
        ),
        pos_examples=[
            ("Delete obsolete glossary term glossary:123", 'mutation { deleteGlossaryTerm(term_id: "glossary:123") { deleted } }'),
            ("Remove incorrect terminology entry", 'mutation { deleteGlossaryTerm(term_id: "glossary:456") { ok deleted } }'),
            ("Purge deprecated glossary entry", 'mutation { deleteGlossaryTerm(term_id: "glossary:789") { deleted } }'),
        ],
        neg_examples=[
            ("List glossary entries", "{ listGlossaryTerms { id source_text } }"),
            ("Add new glossary entries", 'mutation { addGlossaryTerms(terms: [{ source_text: "a", target_text: "b" }]) { added_count } }'),
        ],
    ),
    _op_descriptor(
        "retryJob",
        "MUTATION",
        "Re-queue a failed or completed translation job using its stored source artifact.",
        {
            "type": "object",
            "required": ["job_id"],
            "properties": {
                "job_id": {"type": "string", "description": "Tenant-owned job identifier to retry."},
                "model": {"type": "string", "description": "Optional text translation model override."},
                "vision_model": {"type": "string", "description": "Optional vision translation model override."},
                "vision_lane": {
                    "type": "string",
                    "enum": ["auto", "measure", "regenerate"],
                    "description": "Optional visual lane override.",
                },
                "layout_mode": {
                    "type": "string",
                    "enum": ["publish", "strict", "reflow"],
                    "description": "Optional layout preservation mode override.",
                },
                "translate_embedded_images": {
                    "type": "boolean",
                    "description": "Optional override to translate embedded images inside container documents.",
                },
            },
        },
        {"type": "object"},
        side_effect="SE_REVERSIBLE",
        idempotent=False,
        supports_dry_run=True,
        annotations=_op_annotations(
            "Re-queue a failed or completed translation job",
            required_scopes="translate",
            graphql_syntax="mutation",
        ),
        pos_examples=[
            ("Retry failed translation job jobs:abc", 'mutation { retryJob(job_id: "jobs:abc") { ok status } }'),
            ("Re-run translation pipeline for job", 'mutation { retryJob(job_id: "jobs:abc") { job_id status } }'),
            ("Requeue interrupted job", 'mutation { retryJob(job_id: "jobs:xyz") { status } }'),
        ],
        neg_examples=[
            ("Permanently delete a job", 'mutation { deleteJob(job_id: "jobs:abc") { deleted } }'),
            ("Check job status", '{ getJob(job_id: "jobs:abc") { status } }'),
        ],
    ),
    _op_descriptor(
        "deleteJob",
        "MUTATION",
        "Permanently delete a job, its outputs, segments, attempts, and receipts (requires ApprovalProof when configured).",
        {
            "type": "object",
            "required": ["job_id"],
            "properties": {
                "job_id": {"type": "string", "description": "Tenant-owned job identifier to permanently delete."}
            },
        },
        {"type": "object"},
        side_effect="SE_IRREVERSIBLE",
        idempotent=True,
        supports_dry_run=True,
        annotations=_op_annotations(
            "Permanently delete a job and artifacts (four-eyes ApprovalProof)",
            required_scopes="translate,approval",
            requires_approval="true",
            approval_gate="four_eyes_v2",
            policy_effect="permit_with_approval",
            graphql_syntax="mutation",
        ),
        pos_examples=[
            ("Permanently delete job jobs:abc", 'mutation { deleteJob(job_id: "jobs:abc") { ok deleted } }'),
            ("Remove expired translation job and artifacts", 'mutation { deleteJob(job_id: "jobs:old") { deleted } }'),
            ("Purge job from tenant workspace", 'mutation { deleteJob(job_id: "jobs:123") { job_id deleted } }'),
        ],
        neg_examples=[
            ("Retry a failed translation job", 'mutation { retryJob(job_id: "jobs:abc") { status } }'),
            ("View job details", '{ getJob(job_id: "jobs:abc") { id filename } }'),
        ],
    ),
    _op_descriptor(
        "decideDomain",
        "QUERY",
        "Run non-generative System-1 calibrated classification to detect the best translation domain (outputTokens == 0).",
        {
            "type": "object",
            "required": ["text_sample"],
            "properties": {
                "text_sample": {"type": "string", "description": "Representative text sample to classify."},
                "domains": {
                    "type": "object",
                    "description": f"Optional domain code->description map. Supported codes: {', '.join(_DOMAIN_CODES)}.",
                },
            },
        },
        {"type": "object"},
        key_fields=["domain"],
        annotations=_op_annotations(
            "System-1 non-generative domain classification (returns JSON scalar)",
            return_kind="scalar_json",
        ),
        pos_examples=[
            ("Detect translation domain of legal contract text", '{ decideDomain(text_sample: "This Agreement sets forth indemnification obligations.") }'),
            ("Classify software API documentation snippet", 'query ItDomain { decideDomain(text_sample: "POST /graphql uses EdDSA JWT bearer tokens.") }'),
            ("Classify medical clinical trial abstract", 'query MedicalDomain { domain: decideDomain(text_sample: "Phase III randomized placebo-controlled dosage efficacy study.") }'),
        ],
        neg_examples=[
            ("List all supported domain options", "{ listDomains { code name } }"),
            ("Delete a translation job", 'mutation { deleteJob(job_id: "jobs:abc") { deleted } }'),
        ],
    ),
    _op_descriptor(
        "decideQuality",
        "QUERY",
        "Run non-generative System-1 semantic fidelity, fluency, and terminology evaluation on a segment pair (outputTokens == 0).",
        {
            "type": "object",
            "required": ["source", "target"],
            "properties": {
                "source": {"type": "string", "description": "Original source text segment."},
                "target": {"type": "string", "description": "Candidate translated text segment."},
                "domain": {"type": "string", "enum": list(_DOMAIN_CODES), "description": "Domain profile for terminology scoring."},
                "source_lang": {"type": "string", "enum": list(_SOURCE_LANG_CODES), "description": "Source language ISO code or 'auto'."},
            },
        },
        {"type": "object"},
        key_fields=["semantic_score"],
        annotations=_op_annotations(
            "System-1 semantic translation quality score (returns JSON scalar)",
            return_kind="scalar_json",
        ),
        pos_examples=[
            ("Score translation quality of a single segment", '{ decideQuality(source: "利用規約に同意する", target: "Accept Terms of Service") }'),
            ("Evaluate medical terminology preservation", 'query MedicalQuality { decideQuality(source: "血圧を測定する", target: "Measure blood pressure", domain: "medical", source_lang: "ja") }'),
            ("Assess fluency of Vietnamese output", 'query ViQuality { quality: decideQuality(source: "APIキーを保存してください", target: "Vui lòng lưu khóa API") }'),
        ],
        neg_examples=[
            ("Edit a segment translation in DB", 'mutation { updateSegment(job_id: "jobs:abc", index: 0, edited: "Fixed") { ok } }'),
            ("List glossary terminology", "{ listGlossaryTerms { source_text target_text } }"),
        ],
    ),
    _op_descriptor(
        "cuaInspectPolicy",
        "QUERY",
        "Inspect live GAP v2.2.0 CUA browser/computer policy bounds, modelContext support, and denied-app defaults.",
        {"type": "object", "properties": {}},
        {"type": "object"},
        side_effect="SE_NONE",
        idempotent=True,
        annotations=_op_annotations(
            "Inspect live CUA browser/computer policy bounds (returns JSON scalar)",
            required_scopes="cua:read",
            trust_tier="T2",
            return_kind="scalar_json",
        ),
        pos_examples=[
            ("Inspect configured browser and computer CUA policy", "{ cuaInspectPolicy }"),
            ("Check CUA denied apps and isolation mode", "query CuaPolicy { cuaInspectPolicy }"),
            ("Check whether browser modelContext tools are enabled", "query CuaModelCtx { policy: cuaInspectPolicy }"),
        ],
        neg_examples=[
            ("Spotlight an accessibility snapshot", "{ cuaSpotlightTree(snapshot: { nodes: [] }) }"),
            ("Compile a verified CUA action macro", 'mutation { cuaCompileMacro(kind: "browser", trace: [{ op: "browserClick", nodeId: "n1" }]) }'),
        ],
    ),
    _op_descriptor(
        "cuaSpotlightTree",
        "QUERY",
        "Mask sensitive fields, apply T2 untrusted spotlighting, and optionally tag Set-of-Mark targets on a CUA accessibility snapshot.",
        {
            "type": "object",
            "required": ["snapshot"],
            "properties": {
                "snapshot": {
                    "type": "object",
                    "description": "Accessibility tree snapshot payload.",
                    "required": ["nodes"],
                    "properties": {
                        "title": {"type": "string", "description": "Window or document title."},
                        "url": {"type": "string", "description": "Origin URL if browser snapshot."},
                        "nodes": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "nodeId": {"type": "string"},
                                    "role": {"type": "string"},
                                    "label": {"type": "string"},
                                    "value": {"type": "string"},
                                    "interactive": {"type": "boolean"},
                                },
                            },
                        },
                    },
                },
                "source": {"type": "string", "description": "Untrusted content source tag."},
                "mask_sensitive": {"type": "boolean", "default": True},
                "include_set_of_mark": {"type": "boolean", "default": False},
                "permissions_policy": {"type": "string", "description": "Optional Permissions-Policy header string."},
            },
        },
        {"type": "object"},
        side_effect="SE_NONE",
        idempotent=True,
        annotations=_op_annotations(
            "Mask sensitive fields and spotlight T2 AX snapshot (JSON scalar)",
            required_scopes="cua:read",
            trust_tier="T2",
            return_kind="scalar_json",
        ),
        pos_examples=[
            ("Spotlight and mask sensitive inputs in a browser AX snapshot", '{ cuaSpotlightTree(snapshot: { title: "Login", nodes: [] }) }'),
            ("Produce Set-of-Mark annotations for interactive AX controls", '{ cuaSpotlightTree(snapshot: { nodes: [{ nodeId: "b1", role: "button", interactive: true }] }, include_set_of_mark: true) }'),
            ("Evaluate modelContext Permissions-Policy alongside AX spotlighting", 'query SpotlightPolicy { cuaSpotlightTree(snapshot: { nodes: [] }, permissions_policy: "tools=(self)") }'),
        ],
        neg_examples=[
            ("Inspect static CUA runtime policy settings", "{ cuaInspectPolicy }"),
            ("Compile a CUA trace into a replayable macro", 'mutation { cuaCompileMacro(kind: "computer", trace: [{ op: "computerClick", nodeId: "ok" }]) }'),
        ],
    ),
    _op_descriptor(
        "cuaCompileMacro",
        "MUTATION",
        "Compile a verified T2 browser or computer trace into a deterministic BLAKE3 macro using SecretRef placeholders.",
        {
            "type": "object",
            "required": ["trace"],
            "properties": {
                "kind": {
                    "type": "string",
                    "enum": list(_CUA_KIND_ENUM),
                    "description": "Target CUA branch protocol.",
                },
                "branchId": {"type": "string", "description": "Optional branch identifier overriding kind."},
                "trace": {
                    "type": "array",
                    "description": "Verified ordered CUA steps to compile.",
                    "items": {
                        "type": "object",
                        "required": ["op"],
                        "properties": {
                            "op": {"type": "string"},
                            "nodeId": {"type": "string"},
                            "url": {"type": "string"},
                            "secretRef": {"type": "string"},
                            "verified": {"type": "boolean"},
                        },
                    },
                },
                "macroId": {"type": "string"},
                "macro_id": {"type": "string"},
                "label": {"type": "string"},
                "hotkey": {"type": "string"},
                "destructiveHint": {"type": "boolean", "default": False},
                "consequentialHint": {"type": "boolean", "default": False},
                "stateChanging": {"type": "boolean", "default": False},
                "externalEgress": {"type": "boolean", "default": False},
                "idempotencyKey": {"type": "string"},
                "approvalProof": {"type": "object"},
            },
        },
        {"type": "object"},
        side_effect="SE_REVERSIBLE",
        idempotent=True,
        supports_dry_run=True,
        annotations=_op_annotations(
            "Compile verified T2 CUA trace into deterministic macro (JSON scalar)",
            required_scopes="translate,cua:write",
            requires_approval="conditional",
            approval_gate="cua_action_gate",
            trust_tier="T2",
            policy_effect="conditional_approval",
            graphql_syntax="mutation",
            return_kind="scalar_json",
        ),
        pos_examples=[
            ("Compile verified browser form macro", 'mutation { cuaCompileMacro(kind: "browser", trace: [{ op: "browserClick", nodeId: "submit" }]) }'),
            ("Compile computer SecretRef typing step cleanly", 'mutation { cuaCompileMacro(kind: "computer", trace: [{ op: "computerTypeSecret", secretRef: "secret://vault/token", verified: true }]) }'),
            ("Compile named deterministic macro from trace", 'mutation CompileLogin { cuaCompileMacro(kind: "browser", trace: [{ op: "browserNavigate", url: "https://example.com" }], macro_id: "login-v1") }'),
        ],
        neg_examples=[
            ("Inspect current CUA policy posture", "{ cuaInspectPolicy }"),
            ("Spotlight a raw accessibility tree snapshot", "{ cuaSpotlightTree(snapshot: { nodes: [] }) }"),
        ],
    ),
    _op_descriptor(
        "engineStatus",
        "QUERY",
        "Inspect live M21 Adaptive Hardware-Symbiotic Engine config, HardwareProfile, selector hints, and idempotency shield status (non-cacheable).",
        {"type": "object", "properties": {}},
        {"type": "object"},
        side_effect="SE_NONE",
        idempotent=True,
        annotations=_op_annotations(
            "Inspect live M21 Adaptive Engine hardware and shield status (JSON scalar)",
            return_kind="scalar_json",
        ),
        pos_examples=[
            ("Inspect adaptive engine status and hardware profile", "{ engineStatus }"),
            ("Check active M21 adaptive engine diagnostics and SIMD tier", "query EngineDiagnostics { engineStatus }"),
            ("Verify negative-only idempotency shield status and selector hints", "query ShieldStatus { status: engineStatus }"),
        ],
        neg_examples=[
            ("Inspect CUA browser and computer policy posture", "{ cuaInspectPolicy }"),
            ("List supported target languages", "{ listLanguages { code name } }"),
        ],
    ),
]

SPEC_HASH = blake3_hex(
    jcs_dumps({"sdl": INFITRANS_SCHEMA_SDL, "operations": OPERATIONS_CATALOG}).encode(
        "utf-8"
    )
)

# ---------------------------------------------------------------------------
# Ephemeral / Configured Ed25519 Keypair, Redactor & Shared Helpers
# ---------------------------------------------------------------------------

_EPHEMERAL_SIGNING_KEYPAIR: tuple[bytes, bytes] | None = None


def get_receipt_signing_keypair() -> tuple[bytes, bytes]:
    """Return `(priv_32, pub_32)` Ed25519 keypair from config or deterministic process fallback."""
    global _EPHEMERAL_SIGNING_KEYPAIR
    raw = (settings.GAP_RECEIPT_SIGNING_KEY or "").strip()
    if raw:
        priv = _parse_ed25519_privkey_input(raw)
        return priv, ed25519_public_key_from_private(priv)
    if _EPHEMERAL_SIGNING_KEYPAIR is None:
        _EPHEMERAL_SIGNING_KEYPAIR = generate_ed25519_keypair()
    return _EPHEMERAL_SIGNING_KEYPAIR


def _parse_ed25519_privkey_input(raw: str) -> bytes:
    if "BEGIN PRIVATE KEY" in raw:
        return load_ed25519_privkey_pem(raw)
    if len(raw) == 64 and _HEX64_RE.fullmatch(raw.lower()):
        return bytes.fromhex(raw)
    if raw.startswith("{"):
        obj = json.loads(raw)
        if isinstance(obj, dict):
            if "d" in obj:
                priv = base64url_decode(str(obj["d"]))
                if len(priv) == 32:
                    return priv
            if "privateKeyB64" in obj:
                priv = base64.b64decode(str(obj["privateKeyB64"]), validate=True)
                if len(priv) == 32:
                    return priv
    p = Path(raw)
    if p.exists() or p.is_symlink():
        priv, _ = load_or_generate_signing_key(p)
        return priv
    try:
        decoded = base64url_decode(raw)
        if len(decoded) == 32:
            return decoded
    except Exception:
        pass
    raise ValueError("Unsupported GAP_RECEIPT_SIGNING_KEY format")


def _parse_ed25519_pubkey_text(text: str) -> bytes:
    """Parse an Ed25519 public key from PEM, JWK JSON, 64-hex, base64url, or base64 text (no file I/O)."""
    clean = text.strip()
    if not clean:
        raise ValueError("Public key must be non-empty")
    if "BEGIN PUBLIC KEY" in clean:
        return load_ed25519_pubkey_pem(clean)
    if clean.startswith("{"):
        return load_ed25519_pubkey_jwk(clean)
    if len(clean) == 64 and _HEX64_RE.fullmatch(clean.lower()):
        return bytes.fromhex(clean)
    try:
        decoded = base64url_decode(clean)
        if len(decoded) == 32:
            return decoded
    except Exception:
        pass
    try:
        decoded_b64 = base64.b64decode(clean, validate=True)
        if len(decoded_b64) == 32:
            return decoded_b64
    except Exception:
        pass
    raise ValueError("Unsupported Ed25519 public key format")


def load_ed25519_pubkey_any(
    raw: str | dict[str, Any], *, allow_file_path: bool = False
) -> bytes:
    """Parse an Ed25519 public key from SPKI PEM, OKP JWK, 64-hex, base64url, or (if allowed) file path."""
    if isinstance(raw, dict):
        return load_ed25519_pubkey_jwk(raw)
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("Public key must be non-empty")
    text = raw.strip()
    if (
        allow_file_path
        and "BEGIN PUBLIC KEY" not in text
        and not text.startswith("{")
        and len(text) <= 4096
    ):
        p = Path(text)
        if p.is_file():
            data = p.read_bytes()
            if len(data) > _MAX_PUBKEY_FILE_BYTES:
                raise ValueError("Public key file exceeds 64 KiB limit")
            return _parse_ed25519_pubkey_text(data.decode("utf-8"))
    return _parse_ed25519_pubkey_text(text)


def build_redactor() -> GapRedactor:
    """Build a `GapRedactor` registered with current runtime secrets."""
    secrets: list[str] = []
    for candidate in (
        settings.SECRET_KEY,
        settings.GAP_CONNECTOR_AUTH_SECRET,
        settings.GAP_RECEIPT_SIGNING_KEY,
    ):
        if isinstance(candidate, str) and len(candidate) >= 8:
            secrets.append(candidate)
    return GapRedactor(secrets=secrets)


_EPHEMERAL_CURSOR_KEY = os.urandom(32)


def _derive_cursor_key() -> bytes:
    material = settings.GAP_CONNECTOR_AUTH_SECRET or settings.SECRET_KEY or ""
    if not material:
        return _EPHEMERAL_CURSOR_KEY
    return blake3_hash(b"infitrans.gap.cursor.v1:" + material.encode("utf-8"))


def get_in_flight_limiter(app: Any) -> InFlightLimiter:
    """Return the app-scoped `InFlightLimiter` aligned with `settings.GAP_MAX_IN_FLIGHT`."""
    desired = max(1, int(settings.GAP_MAX_IN_FLIGHT))
    limiter = getattr(app.state, "gap_in_flight_limiter", None)
    if not isinstance(limiter, InFlightLimiter):
        limiter = InFlightLimiter(max_in_flight=desired)
        app.state.gap_in_flight_limiter = limiter
    elif limiter.max_in_flight != desired and limiter.in_flight == 0:
        limiter.max_in_flight = desired
    return limiter


def get_approval_replay_guard(app: Any) -> ApprovalReplayGuard:
    """Return the app-scoped persistent `ApprovalReplayGuard` (`NGC-032`)."""
    guard = getattr(app.state, "gap_approval_replay_guard", None)
    if not isinstance(guard, ApprovalReplayGuard):
        guard = ApprovalReplayGuard()
        app.state.gap_approval_replay_guard = guard
    return guard


_RECEIPT_LOCKS_BY_LOOP: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[str, asyncio.Lock]
] = weakref.WeakKeyDictionary()
_IDEMPOTENCY_LOCKS_BY_LOOP: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[tuple[str, str, str], asyncio.Lock]
] = weakref.WeakKeyDictionary()


def _get_loop_lock(
    registry: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[Any, asyncio.Lock]],
    key: Any,
) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    bucket = registry.get(loop)
    if bucket is None:
        bucket = {}
        registry[loop] = bucket
    lock = bucket.get(key)
    if lock is None:
        lock = asyncio.Lock()
        bucket[key] = lock
    return lock


@asynccontextmanager
async def _maybe_lock(lock: asyncio.Lock | None):
    if lock is None:
        yield
        return
    async with lock:
        yield


def _normalize_job_id(job_id: str) -> tuple[str, str]:
    clean = str(job_id or "").split(":", 1)[-1]
    return f"jobs:{clean}", clean


def _get_storage():
    return _storage_mod.storage


# ---------------------------------------------------------------------------
# Receipt Issuance Helper (Shared with worker.py & gap_facade.py)
# ---------------------------------------------------------------------------


async def issue_and_persist_job_receipt(
    *,
    job_id: str,
    filename: str,
    file_type: str,
    source_lang: str,
    target_lang: str,
    domain: str,
    owner_id: str | None,
    segments_count: int | None = None,
    duration_seconds: float | None = None,
    output_path: str | None = None,
    status: str = "completed",
) -> dict[str, Any]:
    """Build, sign (W3C VC v2.0 `eddsa-jcs-2022`), hash-chain, and store a job receipt."""
    full_jid, clean_jid = _normalize_job_id(job_id)
    privkey, _ = get_receipt_signing_keypair()
    issuer = settings.GAP_RECEIPT_ISSUER or "did:web:infitrans.local"
    key_id = settings.GAP_RECEIPT_KEY_ID or "infitrans-ed25519-v1"
    vm = f"{issuer}#{key_id}"

    args_hash = canonical_args_hash(
        "translateDocument",
        {
            "job_id": full_jid,
            "filename_hash": blake3_hex(str(filename or "").encode("utf-8")),
            "file_type": str(file_type or ""),
            "source_lang": str(source_lang or ""),
            "target_lang": str(target_lang or ""),
            "domain": str(domain or "general"),
        },
    )
    result_hash = canonical_result_hash(
        {
            "status": status,
            "segments_count": int(segments_count or 0),
            "duration_seconds": round(float(duration_seconds or 0.0), 4),
            "output_hash": blake3_hex(str(output_path or "").encode("utf-8")),
        }
    )
    chain_commitment = blake3_hex(
        f"infitrans:chain:{owner_id or 'public'}".encode("utf-8")
    )
    branch_set_hash = blake3_hex(
        jcs_dumps(
            {"connectorId": settings.GAP_CONNECTOR_ID, "specHash": SPEC_HASH}
        ).encode("utf-8")
    )
    plan_hash = blake3_hex(
        jcs_dumps(
            {
                "job_id": full_jid,
                "file_type": str(file_type or ""),
                "source_lang": str(source_lang or ""),
                "target_lang": str(target_lang or ""),
                "domain": str(domain or "general"),
            }
        ).encode("utf-8")
    )
    policy_version_hex = blake3_hex(b"infitrans.policy.v1")
    actor_entry = pseudonymize_actor(
        "human", owner_id or "anonymous", b"infitrans.actor.v1"
    )
    connector_actor = f"agent:{settings.GAP_CONNECTOR_ID}"
    branches = [
        {
            "branchUid": settings.GAP_CONNECTOR_ID,
            "branchId": settings.GAP_CONNECTOR_ID,
            "trustTier": "T1",
            "specHash": SPEC_HASH,
            "pinnedDescHash": SPEC_HASH,
            "operationId": f"{settings.GAP_CONNECTOR_ID}.translateDocument",
            "operationDescHash": blake3_hex(b"translateDocument"),
        }
    ]
    redactor = build_redactor()
    lock_key = _db_mod._normalize_owner_id(owner_id) or "public"
    chain_lock = _get_loop_lock(_RECEIPT_LOCKS_BY_LOOP, lock_key)

    async with chain_lock:
        for attempt in range(3):
            tip = await _db_mod.get_latest_receipt_chain_tip(owner_id)
            if isinstance(tip, dict):
                try:
                    prev_seq = int(tip.get("audit_seq", 0) or 0)
                except (ValueError, TypeError):
                    prev_seq = 0
                raw_prev = str(tip.get("audit_record_hash") or "")
                audit_prev_hash = (
                    raw_prev if _HEX64_RE.fullmatch(raw_prev) else ("0" * 64)
                )
                audit_seq = max(1, prev_seq + 1)
            else:
                audit_seq = 1
                audit_prev_hash = "0" * 64

            audit_record_hash = blake3_hex(
                jcs_dumps(
                    {
                        "seq": audit_seq,
                        "prev": audit_prev_hash,
                        "job_id": full_jid,
                        "args_hash": args_hash.hex(),
                        "result_hash": result_hash.hex(),
                    }
                ).encode("utf-8")
            )
            unsigned = build_unsigned_execution_receipt(
                issuer=issuer,
                request_id=f"job-{clean_jid}",
                audit_chain_commitment=chain_commitment,
                snapshot_generation=1,
                branch_set_hash=branch_set_hash,
                plan_hash=plan_hash,
                policy_version_u64=1,
                policy_version_hex=policy_version_hex,
                decision="ALLOW",
                actor_chain=[actor_entry, connector_actor],
                branches=branches,
                args_hash=args_hash,
                result_hash=result_hash,
                audit_seq=audit_seq,
                audit_prev_hash=audit_prev_hash,
                audit_record_hash=audit_record_hash,
                taint_summary={
                    "untrustedInput": True,
                    "sensitiveAccess": False,
                    "sideEffect": True,
                },
                redactor=redactor,
            )
            signed = sign_execution_receipt_eddsa_jcs_2022(
                unsigned,
                privkey,
                verification_method=vm,
                redactor=redactor,
            )
            try:
                await _db_mod.save_execution_receipt(
                    full_jid,
                    signed,
                    owner_id=owner_id,
                    audit_seq=audit_seq,
                    audit_record_hash=audit_record_hash,
                    audit_prev_hash=audit_prev_hash,
                )
                return signed
            except Exception as exc:
                msg = str(exc).lower()
                if attempt < 2 and (
                    "already contains" in msg
                    or "unique" in msg
                    or "duplicate" in msg
                ):
                    continue
                raise
    raise RuntimeError("Failed to persist receipt after chain sequence retries")


# ---------------------------------------------------------------------------
# Dual Authentication (`NGC-082`) & Tenant Isolation (`INV-09`)
# ---------------------------------------------------------------------------


async def authenticate_gap_request(
    request: Request,
    ctx_tenant_id: str = "",
    ctx_principal_id: str = "",
    *,
    require_auth: bool = True,
) -> tuple[str, str, dict[str, Any] | None]:
    """Authenticate an inbound GAP request (`JWT`, `X-API-Key`, or `X-GAP-Connector-Auth`).

    Never trusts `ctx.principal` without verified credentials (`NGC-082`).
    """
    conn_hdr = request.headers.get("X-GAP-Connector-Auth")
    if conn_hdr is not None:
        secret = settings.GAP_CONNECTOR_AUTH_SECRET or ""
        if not secret:
            raise NgcError("UNAUTHENTICATED", "connector authentication is not configured")
        if not hmac.compare_digest(conn_hdr.encode("utf-8"), secret.encode("utf-8")):
            raise NgcError("UNAUTHENTICATED", "invalid X-GAP-Connector-Auth secret")
        tenant = (ctx_tenant_id or ctx_principal_id or "").strip()
        return "connector_secret", tenant, None

    x_api_key = request.headers.get("X-API-Key")
    if x_api_key is not None:
        if not x_api_key.startswith("itk_"):
            raise NgcError("UNAUTHENTICATED", "invalid X-API-Key format")
        try:
            user = await _resolve_api_key(x_api_key)
        except HTTPException as exc:
            if exc.status_code == 429:
                raise NgcError(
                    "RESOURCE_EXHAUSTED",
                    str(exc.detail),
                    retryable=True,
                    retry_after_ms=1000,
                ) from exc
            raise NgcError("UNAUTHENTICATED", str(exc.detail)) from exc
        uid = str(user.get("id") or "")
        if not uid:
            raise NgcError("UNAUTHENTICATED", "authenticated user has no id")
        if ctx_tenant_id and ctx_tenant_id != uid:
            raise NgcError(
                "PERMISSION_DENIED",
                "ctx.tenantId does not match authenticated API key owner",
            )
        return "api_key", uid, user

    auth_hdr = request.headers.get("Authorization")
    if auth_hdr is not None:
        parts = auth_hdr.split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
            raise NgcError("UNAUTHENTICATED", "Authorization header must be Bearer <token>")
        token = parts[1].strip()
        secret = settings.GAP_CONNECTOR_AUTH_SECRET or ""
        if secret and hmac.compare_digest(token.encode("utf-8"), secret.encode("utf-8")):
            tenant = (ctx_tenant_id or ctx_principal_id or "").strip()
            return "connector_secret", tenant, None
        try:
            user = await authenticate_token(token)
        except HTTPException as exc:
            raise NgcError("UNAUTHENTICATED", str(exc.detail)) from exc
        uid = str(user.get("id") or "")
        if not uid:
            raise NgcError("UNAUTHENTICATED", "authenticated user has no id")
        if ctx_tenant_id and ctx_tenant_id != uid:
            raise NgcError(
                "PERMISSION_DENIED",
                "ctx.tenantId does not match authenticated JWT subject",
            )
        return "jwt", uid, user

    override = request.app.dependency_overrides.get(get_current_user)
    if callable(override):
        try:
            maybe_user = override()
            user = await maybe_user if asyncio.iscoroutine(maybe_user) else maybe_user
        except HTTPException as exc:
            raise NgcError("UNAUTHENTICATED", str(exc.detail)) from exc
        if isinstance(user, dict) and user.get("id"):
            uid = str(user["id"])
            if ctx_tenant_id and ctx_tenant_id != uid:
                raise NgcError(
                    "PERMISSION_DENIED",
                    "ctx.tenantId does not match authenticated user",
                )
            return "override", uid, user

    if require_auth:
        raise NgcError(
            "UNAUTHENTICATED",
            "authentication required: supply Bearer JWT, X-API-Key, or X-GAP-Connector-Auth",
        )
    return "anonymous", "", None


def _require_tenant_id(tenant_id: str) -> str:
    clean = (tenant_id or "").strip()
    if not clean:
        raise NgcError(
            "UNAUTHENTICATED",
            "tenant identity is required for tenant-scoped operations",
        )
    return clean


def _require_cua_read_scope(user: dict[str, Any] | None) -> None:
    """Enforce server-verified translate/admin scope for T2 CUA inspection (no admin bypass on read-only keys)."""
    if user is None:
        return
    scope = str(user.get("_api_key_scope", "admin"))
    if SCOPE_HIERARCHY.get(scope, 0) < SCOPE_HIERARCHY["translate"]:
        raise NgcError(
            "PERMISSION_DENIED",
            f"insufficient scope for T2 CUA inspection (requires translate, got {scope})",
        )


def _require_mutation_scope(
    user: dict[str, Any] | None, *, has_verified_approval: bool = False
) -> None:
    if user is None:
        if not has_verified_approval:
            raise NgcError(
                "PERMISSION_DENIED",
                "connector authentication requires a verified ApprovalProof for mutations",
            )
        return
    scope = str(user.get("_api_key_scope", "admin"))
    if SCOPE_HIERARCHY.get(scope, 0) < SCOPE_HIERARCHY["translate"]:
        raise NgcError(
            "PERMISSION_DENIED",
            f"insufficient API key scope for mutation (requires translate, got {scope})",
        )


# ---------------------------------------------------------------------------
# HTTP Error / Body Validation Helpers (`NGC-002`, `NGC-094`)
# ---------------------------------------------------------------------------


def _ngc_error_response(
    err: NgcError,
    redactor: GapRedactor,
    *,
    override_status: int | None = None,
    extra_headers: dict[str, str] | None = None,
) -> JSONResponse:
    sanitized = sanitize_ngc_error(err, redactor)
    status_code = override_status if override_status is not None else sanitized.http_status()
    headers = dict(extra_headers or {})
    retry_s = sanitized.retry_after_seconds()
    if retry_s is not None:
        headers["Retry-After"] = str(retry_s)
    return JSONResponse(
        content=sanitized.to_dict(),
        status_code=status_code,
        headers=headers,
    )


def _is_application_json(request: Request) -> bool:
    raw = request.headers.get("content-type", "")
    media_type = raw.split(";", 1)[0].strip().lower()
    return media_type == "application/json"


async def _read_bounded_json(
    request: Request,
    max_bytes: int = DEFAULT_MAX_LINE_BYTES,
) -> dict[str, Any]:
    cl_raw = request.headers.get("content-length")
    if cl_raw is not None:
        try:
            cl_val = int(cl_raw)
        except ValueError as exc:
            raise NgcError("INVALID_ARGUMENT", "invalid Content-Length header") from exc
        if cl_val > max_bytes:
            raise NgcError(
                "INVALID_ARGUMENT",
                "request body exceeds max_request_bytes",
                details={"http_override": 413},
            )

    buf = bytearray()
    async for chunk in request.stream():
        if len(buf) + len(chunk) > max_bytes:
            raise NgcError(
                "INVALID_ARGUMENT",
                "request body exceeds max_request_bytes",
                details={"http_override": 413},
            )
        buf.extend(chunk)

    if not buf:
        raise NgcError("INVALID_ARGUMENT", "request body must be a JSON object")

    try:
        parsed = json.loads(bytes(buf).decode("utf-8"))
    except Exception as exc:
        raise NgcError("INVALID_ARGUMENT", f"malformed JSON body: {exc}") from exc

    if not isinstance(parsed, dict):
        raise NgcError("INVALID_ARGUMENT", "NGC JSON payload must be an object")
    return parsed


# ---------------------------------------------------------------------------
# Serialization, Predicate AST Validation & Spotlighting
# ---------------------------------------------------------------------------

_UNTRUSTED_TEXT_FIELDS: frozenset[str] = frozenset(
    {
        "filename",
        "progress_message",
        "error_message",
        "source",
        "target",
        "edited",
        "location",
        "source_text",
        "target_text",
        "context",
    }
)


def _scrub_row(row: dict[str, Any], redactor: GapRedactor | None = None) -> dict[str, Any]:
    """Scrub secret patterns from string fields without altering keys or non-strings (`M-01`)."""
    red = redactor or build_redactor()
    return {k: (red.redact_text(v) if isinstance(v, str) else v) for k, v in row.items()}


def _job_to_dict(job: Any, redactor: GapRedactor | None = None) -> dict[str, Any]:
    art_ref = build_job_artifact_ref_dict(
        str(job.id),
        getattr(job, "output_path", None),
        tenant_id=str(getattr(job, "owner_id", None) or getattr(job, "user_id", None) or "default"),
    )
    return _scrub_row(
        {
            "id": job.id,
            "filename": job.filename,
            "file_type": job.file_type,
            "status": job.status,
            "progress": float(job.progress or 0.0),
            "progress_message": job.progress_message,
            "error_message": job.error_message,
            "segments_count": job.segments_count,
            "output_path": job.output_path,
            "artifact_ref": art_ref,
            "artifactRef": art_ref,
            "xliff_path": getattr(job, "xliff_path", None),
            "export_xliff": bool(getattr(job, "export_xliff", False)),
            "xliff_version": getattr(job, "xliff_version", "2.1") or "2.1",
            "no_translate": bool(getattr(job, "no_translate", False)),
            "duration_seconds": job.duration_seconds,
            "source_lang": getattr(job, "source_lang", "ja"),
            "target_lang": getattr(job, "target_lang", "vi"),
            "domain": getattr(job, "domain", "general"),
            "model": getattr(job, "model", None),
            "vision_model": getattr(job, "vision_model", None),
            "vision_lane": getattr(job, "vision_lane", None),
            "layout_mode": getattr(job, "layout_mode", "publish") or "publish",
            "translate_embedded_images": getattr(job, "translate_embedded_images", None),
            "created_at": job.created_at.isoformat() if getattr(job, "created_at", None) else None,
            "updated_at": job.updated_at.isoformat() if getattr(job, "updated_at", None) else None,
        },
        redactor,
    )


def _segment_to_dict(seg: Any, redactor: GapRedactor | None = None) -> dict[str, Any]:
    return _scrub_row(
        {
            "id": seg.id,
            "job_id": seg.job_id,
            "index": seg.index,
            "source": seg.source,
            "target": seg.target,
            "edited": seg.edited,
            "confidence": float(seg.confidence or 0.0),
            "status": seg.status,
            "location": seg.location,
            "created_at": seg.created_at.isoformat() if getattr(seg, "created_at", None) else None,
        },
        redactor,
    )


def _glossary_to_dict(term: Any, redactor: GapRedactor | None = None) -> dict[str, Any]:
    return _scrub_row(
        {
            "id": term.id,
            "source_lang": term.source_lang,
            "target_lang": term.target_lang,
            "domain": term.domain,
            "source_text": term.source_text,
            "target_text": term.target_text,
            "context": term.context,
            "created_at": term.created_at.isoformat() if getattr(term, "created_at", None) else None,
        },
        redactor,
    )


def _spotlight_row(row: dict[str, Any], operation: str) -> dict[str, Any]:
    if not settings.GAP_SPOTLIGHT_UNTRUSTED:
        return row
    source_tag = f"{settings.GAP_CONNECTOR_ID}/{operation}"
    out = copy.deepcopy(row)
    for k, v in list(out.items()):
        if k in _UNTRUSTED_TEXT_FIELDS and isinstance(v, str) and v:
            out[k] = wrap_untrusted_envelope(source_tag, v)
    return out


def _validate_predicate_ast(expr: Any, *, _depth: int = 0) -> None:
    if expr is None:
        return
    if _depth > MAX_EXPR_DEPTH:
        raise NgcError("INVALID_ARGUMENT", "predicate nesting exceeds maximum depth")
    if not isinstance(expr, dict):
        raise NgcError("INVALID_ARGUMENT", "predicate expr must be a JSON object")
    # Evaluate against an empty dummy row just to force full operator/shape validation (`NGC-023`).
    if "and" in expr:
        node = expr["and"]
        items = node.get("exprs", []) if isinstance(node, dict) else node
        if not isinstance(items, list) or not items:
            raise NgcError("INVALID_ARGUMENT", "AND predicate list must not be empty")
        for child in items:
            _validate_predicate_ast(child, _depth=_depth + 1)
        return
    if "or" in expr:
        node = expr["or"]
        items = node.get("exprs", []) if isinstance(node, dict) else node
        if not isinstance(items, list) or not items:
            raise NgcError("INVALID_ARGUMENT", "OR predicate list must not be empty")
        for child in items:
            _validate_predicate_ast(child, _depth=_depth + 1)
        return
    if "not" in expr:
        _validate_predicate_ast(expr["not"], _depth=_depth + 1)
        return
    if "exists" in expr:
        evaluate_predicate({}, expr, supported_ops=SUPPORTED_PREDICATE_OPS)
        return
    if "cmp" in expr:
        evaluate_predicate({}, expr, supported_ops=SUPPORTED_PREDICATE_OPS)
        return
    raise NgcError("INVALID_ARGUMENT", "predicate expression node cannot be empty or invalid")


def _parse_query_page(
    req: dict[str, Any],
    operation: str,
    args_for_hash: dict[str, Any],
    cursor_tenant: str,
) -> tuple[int, int]:
    raw_page = req.get("page")
    if raw_page is None:
        return 256, 0
    if not isinstance(raw_page, dict):
        raise NgcError("INVALID_ARGUMENT", "page must be a JSON object")
    raw_limit = raw_page.get("limit", 256)
    if isinstance(raw_limit, bool) or not isinstance(raw_limit, int):
        raise NgcError("INVALID_ARGUMENT", "page.limit must be an integer")
    limit = 256 if raw_limit == 0 else min(max(1, raw_limit), 256)
    if raw_limit < 0:
        raise NgcError("INVALID_ARGUMENT", "page.limit must be >= 0")

    raw_offset = raw_page.get("offset", 0)
    if isinstance(raw_offset, bool) or not isinstance(raw_offset, int) or raw_offset < 0:
        raise NgcError("INVALID_ARGUMENT", "page.offset must be >= 0")

    cursor = raw_page.get("cursor") or ""
    if cursor:
        if not isinstance(cursor, str):
            raise NgcError("INVALID_ARGUMENT", "page.cursor must be a string")
        args_hash = canonical_args_hash(operation, args_for_hash).hex()
        offset = decode_cursor(
            cursor,
            operation,
            args_hash,
            cursor_tenant,
            _derive_cursor_key(),
        )
        return limit, offset
    return limit, raw_offset


def _stable_tiebreak_key(operation: str) -> str:
    if operation == "listJobSegments":
        return "index"
    if operation in ("listLanguages", "listDomains"):
        return "code"
    if operation == "getBillingStatus":
        return "plan"
    return "id"


def _apply_filter_sort_project(
    rows: list[dict[str, Any]],
    *,
    operation: str,
    predicate: dict[str, Any] | None,
    order_by: list[Any] | None,
    selection: Any,
    with_tiebreak: bool,
) -> list[dict[str, Any]]:
    filtered = (
        [
            r
            for r in rows
            if evaluate_predicate(r, predicate, supported_ops=SUPPORTED_PREDICATE_OPS)
        ]
        if predicate is not None
        else list(rows)
    )
    eff_order = list(order_by or [])
    tiebreak_col = _stable_tiebreak_key(operation)
    if with_tiebreak and not any(
        (isinstance(o, dict) and o.get("path") == tiebreak_col)
        or (isinstance(o, tuple) and o[0] == tiebreak_col)
        for o in eff_order
    ):
        eff_order.append({"path": tiebreak_col, "descending": False})
    ordered = apply_order_by(filtered, eff_order) if eff_order else filtered
    spotlighted = [_spotlight_row(r, operation) for r in ordered]
    if selection is not None:
        return [project_selection(r, selection) for r in spotlighted]
    return spotlighted


# ---------------------------------------------------------------------------
# Upstream Query Execution (`Query` + `Sketch` + `Explain`)
# ---------------------------------------------------------------------------


async def _compute_billing_status(tenant_id: str, user: dict[str, Any] | None) -> dict[str, Any]:
    from app.routes.billing import PLAN_LIMITS

    record = user
    if record is None:
        res = await _db_mod.db.query(
            "SELECT * FROM type::record($uid) LIMIT 1", {"uid": tenant_id}
        )
        rows = res if isinstance(res, list) else [res] if res else []
        if not rows or not isinstance(rows[0], dict):
            raise NgcError("NOT_FOUND", "Billing account not found for tenant")
        record = rows[0]

    plan = str(record.get("plan") or "free")
    pages_used = int(record.get("pages_used_month", 0) or 0)
    pages_limit = record.get("pages_limit", PLAN_LIMITS.get(plan, 100))
    plan_expires_at = record.get("plan_expires_at")
    return {
        "plan": plan,
        "pages_used": pages_used,
        "pages_limit": pages_limit if plan != "enterprise" else None,
        "plan_expires_at": None if plan == "free" else (str(plan_expires_at) if plan_expires_at else None),
        "solana_network": settings.SOLANA_NETWORK,
    }


async def _fetch_owned_job_ids(tenant_id: str) -> set[str]:
    """Fetch all job IDs owned by `tenant_id` in ONE SurrealQL query (anti-N+1)."""
    res = await _db_mod.db.query(
        "SELECT id, owner_id FROM jobs WHERE owner_id = $owner_id",
        {"owner_id": tenant_id},
    )
    rows = res if isinstance(res, list) else []
    owned: set[str] = set()
    for row in rows:
        if isinstance(row, dict) and row.get("id"):
            full_jid, _ = _normalize_job_id(str(row["id"]))
            owned.add(full_jid)
    return owned


async def _run_single_query(
    operation: str,
    arguments: dict[str, Any],
    tenant_id: str,
    user: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], int]:
    """Execute one upstream query operation returning `(rows, upstream_calls)`."""
    if operation == "listLanguages":
        return list_languages(), 1
    if operation == "listDomains":
        return list_supported_domains()["domains"], 1
    if operation == "decideDomain":
        text_sample = str(
            arguments.get("text_sample")
            or arguments.get("textSample")
            or arguments.get("text")
            or ""
        )
        if not text_sample.strip():
            raise NgcError("INVALID_ARGUMENT", "decideDomain requires non-empty `text_sample`")
        custom_domains = arguments.get("domains")
        if custom_domains is not None and custom_domains != {}:
            if not isinstance(custom_domains, dict):
                raise NgcError(
                    "INVALID_ARGUMENT",
                    "decideDomain custom domains must map non-empty string keys to non-empty string descriptions",
                )
            criteria = []
            for k, v in custom_domains.items():
                if (
                    not isinstance(k, str)
                    or not isinstance(v, str)
                    or not k.strip()
                    or not v.strip()
                ):
                    raise NgcError(
                        "INVALID_ARGUMENT",
                        "decideDomain custom domains must map non-empty string keys to non-empty string descriptions",
                    )
                criteria.append({"key": k.strip(), "description": v.strip()})
        else:
            criteria = [
                {"key": d["code"], "description": f"{d['name']} translation domain"}
                for d in list_supported_domains()["domains"]
            ]
        batch = evaluate_system1_decide(
            {
                "state": text_sample[:8192],
                "questions": [
                    {
                        "key": "domain",
                        "kind": "CHOICE",
                        "instructions": "Which specialized translation domain best describes this document?",
                        "criteria": criteria,
                    }
                ],
            },
            system1_evaluator=system1_engine,
        )
        ans = (batch.get("answers") or [{}])[0]
        return [
            {
                "domain": ans.get("choice") or "general",
                "confidence": float(ans.get("confidence", 0.0)),
                "probabilities": ans.get("probabilities", []),
                "outputTokens": 0,
                "status": batch.get("status", "COMPLETED"),
                "model": batch.get("model", ""),
                "router": batch.get("router", ""),
            }
        ], 1
    if operation == "decideQuality":
        src = str(arguments.get("source") or "")
        tgt = str(arguments.get("target") or "")
        if not src.strip() or not tgt.strip():
            raise NgcError(
                "INVALID_ARGUMENT",
                "decideQuality requires non-empty `source` and `target`",
            )
        dom = str(arguments.get("domain") or "general")
        sl = str(arguments.get("source_lang") or arguments.get("sourceLang") or "ja")
        prompt = f"Domain: {dom}\nSource ({sl}): {src}\nTranslation: {tgt}"
        batch = evaluate_system1_decide(
            {
                "state": prompt,
                "questions": [
                    {
                        "key": "semantic_fidelity",
                        "kind": "SCORE",
                        "instructions": "How accurately does the translation preserve the full meaning of the source?",
                        "criteria": [
                            {"key": "mistranslated", "description": "0"},
                            {"key": "partial", "description": "1"},
                            {"key": "accurate", "description": "2"},
                            {"key": "exact", "description": "3"},
                        ],
                    },
                    {
                        "key": "fluency",
                        "kind": "SCORE",
                        "instructions": "How natural and grammatically well-formed is the target translation?",
                        "criteria": [
                            {"key": "broken", "description": "0"},
                            {"key": "awkward", "description": "1"},
                            {"key": "natural", "description": "2"},
                        ],
                    },
                    {
                        "key": "terminology_ok",
                        "kind": "NOUL",
                        "instructions": "Are domain terminology, numbers, and inline tags accurately preserved?",
                    },
                ],
            },
            system1_evaluator=system1_engine,
        )
        ans_map = {a["key"]: a for a in batch.get("answers", []) if isinstance(a, dict)}
        sem = float(ans_map.get("semantic_fidelity", {}).get("score") or 0.0)
        flu = float(ans_map.get("fluency", {}).get("score") or 0.0)
        term = float(ans_map.get("terminology_ok", {}).get("noul") or 0.0)
        combined = round(0.55 * sem + 0.25 * flu + 0.20 * term, 4)
        avg_conf = round(
            (
                float(ans_map.get("semantic_fidelity", {}).get("confidence") or 0.0)
                + float(ans_map.get("fluency", {}).get("confidence") or 0.0)
                + float(ans_map.get("terminology_ok", {}).get("confidence") or 0.0)
            )
            / 3.0,
            4,
        )
        return [
            {
                "semantic_score": combined,
                "semantic_fidelity": sem,
                "fluency": flu,
                "terminology_ok": term,
                "confidence": avg_conf,
                "outputTokens": 0,
                "answers": batch.get("answers", []),
                "status": batch.get("status", "COMPLETED"),
            }
        ], 1

    if operation == "cuaInspectPolicy":
        _require_cua_read_scope(user)
        return [
            {
                "gapVersion": GAP_PROTOCOL_VERSION,
                "supportedBranchProtocols": SUPPORTED_BRANCH_PROTOCOLS_COUNT,
                "cuaSemanticFirst": True,
                "cuaProtocols": ["browser", "computer"],
                "cuaModelContext": True,
                "cuaExecutionTierPriority": True,
                "cuaResponseCacheExcluded": True,
                "approvalProofV2": True,
                "zeroUnsafeGateway": True,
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
                    "isolation": str(getattr(settings, "GAP_CUA_COMPUTER_ISOLATION", "sandboxed")),
                    "driver": str(getattr(settings, "GAP_CUA_COMPUTER_DRIVER", "sandboxed")),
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
        ], 1

    if operation == "cuaSpotlightTree":
        _require_cua_read_scope(user)
        snapshot_arg = arguments.get("snapshot")
        if not isinstance(snapshot_arg, dict):
            raise NgcError("INVALID_ARGUMENT", "cuaSpotlightTree requires `snapshot` object")
        src_val = str(arguments.get("source") or "cua-ax-tree")
        raw_mask = arguments.get("mask_sensitive")
        if raw_mask is None:
            raw_mask = arguments.get("maskSensitive")
        server_mask = bool(getattr(settings, "GAP_CUA_MASK_SENSITIVE_FIELDS", True))
        mask_sens = True if server_mask else bool(raw_mask)
        inc_som = bool(arguments.get("include_set_of_mark", arguments.get("includeSetOfMark", False)))
        perm_hdr = arguments.get("permissions_policy", arguments.get("permissionsPolicy"))
        masked = mask_and_spotlight_ax_tree(
            snapshot_arg,
            source=src_val,
            mask_sensitive=mask_sens,
            redactor=build_redactor(),
            include_set_of_mark=inc_som,
        )
        masked["modelContextAllowed"] = check_model_context_permissions_policy(
            str(perm_hdr) if perm_hdr is not None else None
        )
        masked["trustTier"] = "T2"
        masked["cacheable"] = False
        return [masked], 1

    if operation == "engineStatus":
        return [build_engine_status_payload()], 1

    eff_tenant = _require_tenant_id(tenant_id)

    if operation == "listJobs":
        raw_limit = arguments.get("limit", 50)
        limit = 50 if raw_limit is None else min(max(1, int(raw_limit)), 256)
        status = arguments.get("status")
        jobs = await _db_mod.list_jobs(
            limit=limit,
            owner_id=eff_tenant,
            status=str(status) if status else None,
        )
        return [_job_to_dict(j) for j in jobs], 1

    if operation == "getJob":
        raw_jid = arguments.get("job_id") or arguments.get("jobId")
        if not isinstance(raw_jid, str) or not raw_jid.strip():
            raise NgcError("INVALID_ARGUMENT", "getJob requires non-empty `job_id`")
        job = await _db_mod.get_job(raw_jid.strip())
        if not job:
            raise NgcError("NOT_FOUND", "Job not found")
        if job.owner_id != eff_tenant:
            raise NgcError("PERMISSION_DENIED", "Not authorized to view this job")
        return [_job_to_dict(job)], 1

    if operation == "listJobSegments":
        raw_jid = arguments.get("job_id") or arguments.get("jobId")
        if not isinstance(raw_jid, str) or not raw_jid.strip():
            raise NgcError("INVALID_ARGUMENT", "listJobSegments requires non-empty `job_id`")
        job = await _db_mod.get_job(raw_jid.strip())
        if not job:
            raise NgcError("NOT_FOUND", "Job not found")
        if job.owner_id != eff_tenant:
            raise NgcError("PERMISSION_DENIED", "Not authorized to view this job")
        full_jid, _ = _normalize_job_id(job.id or raw_jid)
        fstatus = arguments.get("filter_status") or arguments.get("filterStatus") or arguments.get("filter")
        grouped = await _db_mod.batch_get_segments_by_job_ids(
            [full_jid], filter_status=str(fstatus) if fstatus else None
        )
        segs = grouped.get(full_jid, [])
        return [_segment_to_dict(s) for s in segs], 1

    if operation == "listGlossaryTerms":
        sl = arguments.get("source_lang") or arguments.get("sourceLang")
        tl = arguments.get("target_lang") or arguments.get("targetLang")
        dom = arguments.get("domain")
        fallback = bool(arguments.get("include_auto_fallback", sl is not None and sl != "auto"))
        terms = await _db_mod.get_all_glossary_terms(
            source_lang=str(sl) if sl else None,
            target_lang=str(tl) if tl else None,
            domain=str(dom) if dom else None,
            owner_id=eff_tenant,
            include_auto_fallback=fallback,
        )
        return [_glossary_to_dict(t) for t in terms], 1

    if operation == "getBillingStatus":
        return [await _compute_billing_status(eff_tenant, user)], 1

    if operation == "getJobReceipt":
        raw_jid = arguments.get("job_id") or arguments.get("jobId")
        if not isinstance(raw_jid, str) or not raw_jid.strip():
            raise NgcError("INVALID_ARGUMENT", "getJobReceipt requires non-empty `job_id`")
        job = await _db_mod.get_job(raw_jid.strip())
        if not job:
            raise NgcError("NOT_FOUND", "Job not found")
        if job.owner_id != eff_tenant:
            raise NgcError("PERMISSION_DENIED", "Not authorized to view receipt for this job")
        full_jid, _ = _normalize_job_id(job.id or raw_jid)
        existing = await _db_mod.get_execution_receipt(full_jid, owner_id=eff_tenant)
        if isinstance(existing, dict) and isinstance(existing.get("receipt"), dict):
            vc = existing["receipt"]
            rec_id = str(existing.get("id") or existing.get("receipt_id") or vc.get("id") or full_jid)
            audit_seq = str(existing.get("audit_seq") or "1")
            audit_rec_hash = str(existing.get("audit_record_hash") or "")
            audit_prev_hash = str(existing.get("audit_prev_hash") or "")
            request_id = str(existing.get("request_id") or "")
        else:
            if (job.status or "").lower() != "completed":
                raise NgcError(
                    "FAILED_PRECONDITION",
                    f"Execution receipt unavailable until job completes (status: {job.status})",
                )
            vc = await issue_and_persist_job_receipt(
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
            subj = vc.get("credentialSubject") if isinstance(vc.get("credentialSubject"), dict) else {}
            rec_id = str(vc.get("id") or full_jid)
            audit_seq = str(subj.get("auditSeq") or "1")
            audit_rec_hash = str(subj.get("auditRecordHash") or "")
            audit_prev_hash = str(subj.get("auditPrevHash") or "")
            request_id = str(subj.get("requestId") or "")
        subj = vc.get("credentialSubject") if isinstance(vc.get("credentialSubject"), dict) else {}
        return [
            {
                "id": rec_id,
                "job_id": full_jid,
                "receipt_id": str(vc.get("id") or ""),
                "request_id": request_id or str(subj.get("requestId") or ""),
                "audit_seq": audit_seq,
                "audit_record_hash": audit_rec_hash,
                "audit_prev_hash": audit_prev_hash,
                "decision": str(subj.get("decision") or "ALLOW"),
                "valid_from": str(vc.get("validFrom") or ""),
                "issuer": str(vc.get("issuer") or settings.GAP_RECEIPT_ISSUER or "did:web:infitrans.local"),
                "receipt_json": json.dumps(vc, separators=(",", ":"), ensure_ascii=False),
            }
        ], 1

    raise NgcError("INVALID_ARGUMENT", f"Unsupported Query operation: `{operation}`")


async def _execute_ngc_query(
    req: dict[str, Any],
    ctx: Any,
    tenant_id: str,
    user: dict[str, Any] | None,
    redactor: GapRedactor,
) -> list[dict[str, Any]]:
    operation = str(req.get("operation") or "").strip()
    if not operation:
        raise NgcError("INVALID_ARGUMENT", "QueryRequest.operation is required")

    valid_ops = {
        "listJobs",
        "getJob",
        "listJobSegments",
        "listGlossaryTerms",
        "listLanguages",
        "listDomains",
        "getBillingStatus",
        "getJobReceipt",
        "decideDomain",
        "decideQuality",
        "cuaInspectPolicy",
        "cuaSpotlightTree",
        "engineStatus",
    }
    if operation not in valid_ops:
        raise NgcError("INVALID_ARGUMENT", f"Unsupported Query operation: `{operation}`")

    arguments = req.get("arguments") or {}
    if not isinstance(arguments, dict):
        raise NgcError("INVALID_ARGUMENT", "QueryRequest.arguments must be a JSON object")

    predicate = req.get("predicate")
    _validate_predicate_ast(predicate)

    order_by = req.get("orderBy") if "orderBy" in req else req.get("order_by")
    if order_by is not None and not isinstance(order_by, list):
        raise NgcError("INVALID_ARGUMENT", "QueryRequest.orderBy must be a list")

    selection = req.get("selection")
    foreach_raw = req.get("foreach")
    if foreach_raw is not None and not isinstance(foreach_raw, list):
        raise NgcError("INVALID_ARGUMENT", "QueryRequest.foreach must be a list")

    cursor_tenant = tenant_id or "_global"
    args_for_hash = {
        "arguments": arguments,
        "predicate": predicate,
        "orderBy": order_by,
    }
    page_limit, page_offset = _parse_query_page(
        req, operation, args_for_hash, cursor_tenant
    )

    if foreach_raw:
        if operation in ("cuaInspectPolicy", "cuaSpotlightTree"):
            _require_cua_read_scope(user)
        # Enforce tenant ID up-front for tenant-scoped operations.
        if operation not in ("listLanguages", "listDomains"):
            eff_tenant = _require_tenant_id(tenant_id)
        else:
            eff_tenant = tenant_id

        async def _batch_fn(values_batch: list[dict[str, Any]]) -> list[Any]:
            if operation == "listJobSegments":
                fstatus = (
                    arguments.get("filter_status")
                    or arguments.get("filterStatus")
                    or arguments.get("filter")
                )
                owned_ids = await _fetch_owned_job_ids(eff_tenant)
                req_jids: list[str | None] = []
                auth_jids: list[str] = []
                seen_auth: set[str] = set()
                for vals in values_batch:
                    merged = {**arguments, **vals}
                    raw_jid = merged.get("job_id") or merged.get("jobId")
                    if not isinstance(raw_jid, str) or not raw_jid.strip():
                        req_jids.append(None)
                        continue
                    full_jid, _ = _normalize_job_id(raw_jid.strip())
                    req_jids.append(full_jid)
                    if full_jid in owned_ids and full_jid not in seen_auth:
                        seen_auth.add(full_jid)
                        auth_jids.append(full_jid)

                grouped = (
                    await _db_mod.batch_get_segments_by_job_ids(
                        auth_jids, filter_status=str(fstatus) if fstatus else None
                    )
                    if auth_jids
                    else {}
                )
                slot_results: list[Any] = []
                for full_jid in req_jids:
                    if full_jid is None:
                        slot_results.append(
                            NgcError(
                                "INVALID_ARGUMENT",
                                "listJobSegments foreach slot requires `job_id`",
                            )
                        )
                    elif full_jid not in owned_ids:
                        slot_results.append(
                            NgcError(
                                "PERMISSION_DENIED",
                                f"Job `{full_jid}` not found or not owned by tenant",
                            )
                        )
                    else:
                        raw_rows = [_segment_to_dict(s) for s in grouped.get(full_jid, [])]
                        processed = _apply_filter_sort_project(
                            raw_rows,
                            operation=operation,
                            predicate=predicate,
                            order_by=order_by,
                            selection=selection,
                            with_tiebreak=bool(req.get("page")),
                        )
                        slot_results.append(SlotRows(rows=processed))
                return slot_results

            # Other operations inside `foreach`
            out_slots: list[Any] = []
            for vals in values_batch:
                merged = {**arguments, **vals}
                try:
                    raw_rows, _ = await _run_single_query(
                        operation, merged, eff_tenant, user
                    )
                    processed = _apply_filter_sort_project(
                        raw_rows,
                        operation=operation,
                        predicate=predicate,
                        order_by=order_by,
                        selection=selection,
                        with_tiebreak=bool(req.get("page")),
                    )
                    out_slots.append(SlotRows(rows=processed))
                except NgcError as exc:
                    out_slots.append(exc)
            return out_slots

        responses = await execute_foreach_batch(
            foreach_raw,
            _batch_fn,
            max_batch_size=64,
            max_in_flight=4,
            max_rows_per_chunk=DEFAULT_MAX_ROWS_PER_CHUNK,
            max_response_bytes=16 * 1024 * 1024,
            deadline_unix_ms=ctx.effective_deadline_ms,
            redactor=redactor,
        )
        return [r.to_dict() for r in responses]

    # Single execution (non-foreach)
    started_ns = time.monotonic_ns()
    raw_rows, upstream_calls = await _run_single_query(
        operation, arguments, tenant_id, user
    )
    processed = _apply_filter_sort_project(
        raw_rows,
        operation=operation,
        predicate=predicate,
        order_by=order_by,
        selection=selection,
        with_tiebreak=bool(req.get("page")),
    )
    sliced = processed[page_offset : page_offset + page_limit]
    next_cursor = ""
    if page_offset + len(sliced) < len(processed):
        args_hash = canonical_args_hash(operation, args_for_hash).hex()
        next_cursor = encode_cursor(
            operation,
            args_hash,
            cursor_tenant,
            page_offset + len(sliced),
            _derive_cursor_key(),
            ttl_seconds=DEFAULT_CURSOR_TTL_SECONDS,
        )

    step = DEFAULT_MAX_ROWS_PER_CHUNK
    frames: list[dict[str, Any]] = []
    if not sliced:
        frames.append(
            RowSetChunk(foreach_index=0, rows=[], last_for_index=True).to_query_response_dict()
        )
    else:
        total_slices = (len(sliced) + step - 1) // step
        for idx in range(total_slices):
            chunk_rows = sliced[idx * step : (idx + 1) * step]
            frames.append(
                RowSetChunk(
                    foreach_index=0,
                    rows=chunk_rows,
                    last_for_index=(idx + 1 == total_slices),
                ).to_query_response_dict()
            )
    latency_us = max(0, (time.monotonic_ns() - started_ns) // 1000)
    frames.append(
        Complete(
            next_cursor=next_cursor,
            truncated=False,
            rows_total=len(sliced),
            upstream_calls=upstream_calls,
            latency_us=latency_us,
        ).to_query_response_dict()
    )
    return frames


# ---------------------------------------------------------------------------
# Mutations (`Mutate` — `NGC-030`..`NGC-033`)
# ---------------------------------------------------------------------------


def _infer_cua_macro_kind(arguments: dict[str, Any]) -> Any:
    macro_kind = arguments.get("kind")
    if isinstance(macro_kind, str) and macro_kind.strip():
        return macro_kind
    if macro_kind is not None and not isinstance(macro_kind, str):
        return macro_kind
    branch_val = arguments.get("branchId", arguments.get("branch_id"))
    if isinstance(branch_val, str) and branch_val.strip():
        bv = branch_val.strip().lower()
        if bv in ("browser", "computer"):
            return bv
        if bv.startswith(("browser", "infitrans_web")):
            return "browser"
        if bv.startswith(("computer", "infitrans_desktop")):
            return "computer"
        return branch_val
    return macro_kind


def _validate_ngc_cua_compile_macro_gate(
    arguments: dict[str, Any],
    approval: Any,
    idempotency_key: str,
    caller_id: str,
    *,
    tenant_id: str,
    macro_requires_approval: bool,
    replay_guard: ApprovalReplayGuard | None,
    dry_run: bool = False,
) -> dict[str, Any]:
    configured_pubkey = (settings.GAP_APPROVAL_PUBKEY or "").strip()
    pubkey_bytes: bytes | None = None
    if configured_pubkey:
        try:
            pubkey_bytes = load_ed25519_pubkey_any(configured_pubkey, allow_file_path=True)
        except ValueError as exc:
            raise NgcError(
                "APPROVAL_REQUIRED",
                f"invalid GAP_APPROVAL_PUBKEY configuration: {exc}",
            ) from exc

    caller_clean = caller_id.strip() if isinstance(caller_id, str) else ""
    dest_hint = bool(
        arguments.get("destructiveHint", arguments.get("destructive_hint", False))
        or macro_requires_approval
    )
    cons_hint = bool(
        arguments.get("consequentialHint", arguments.get("consequential_hint", False))
    )
    target_branch = str(
        arguments.get("branchId")
        or arguments.get("branch_id")
        or settings.GAP_CONNECTOR_ID
        or "infitrans-web"
    )
    gate_res = validate_cua_action_gate(
        label=str(arguments.get("label") or ""),
        hotkey=str(arguments.get("hotkey") or ""),
        destructive_hint=dest_hint,
        consequential_hint=cons_hint,
        untrusted_content=True,
        state_changing=bool(
            arguments.get("stateChanging", arguments.get("state_changing", False))
        ),
        external_egress=bool(
            arguments.get("externalEgress", arguments.get("external_egress", False))
        ),
        require_approval_for_destructive=True,
        approval_proof=approval,
        idempotency_key=idempotency_key,
        pubkey_bytes=pubkey_bytes,
        caller_id=caller_clean,
        expected_operation="cuaCompileMacro",
        expected_args=arguments,
        expected_tenant_id=tenant_id,
        expected_target_branch=target_branch,
        require_v2=True,
        replay_guard=None if dry_run else (replay_guard if caller_clean else None),
        require_verified_signature=True,
    )
    if gate_res.get("requiresApproval") and not caller_clean:
        raise NgcError(
            "APPROVAL_REQUIRED",
            "destructive or Rule-of-Two CUA action requires authenticated caller principal "
            "for four-eyes verification (CUA-006)",
        )
    return gate_res


def _verify_mutation_approval(
    operation: str,
    arguments: dict[str, Any],
    idempotency_key: str,
    approval: Any,
    dry_run: bool,
    *,
    tenant_id: str = "default",
    target_branch: str | None = None,
    replay_guard: ApprovalReplayGuard | None = None,
    require_for_connector: bool = False,
) -> bool:
    configured_pubkey = (settings.GAP_APPROVAL_PUBKEY or "").strip()
    is_destructive = operation in DESTRUCTIVE_MUTATIONS
    has_approval = approval is not None
    require_approval = bool(settings.GAP_REQUIRE_APPROVAL)

    if not (
        has_approval
        or require_for_connector
        or (not dry_run and (is_destructive or require_approval))
    ):
        return False

    if not configured_pubkey:
        raise NgcError(
            "PERMISSION_DENIED",
            "GAP_APPROVAL_PUBKEY must be configured separately from the receipt signing key",
        )
    if not isinstance(approval, dict):
        raise NgcError(
            "PERMISSION_DENIED",
            f"ApprovalProof is required for `{operation}`",
        )
    if not (idempotency_key or "").strip():
        raise NgcError(
            "PERMISSION_DENIED",
            "ctx.idempotencyKey is required with ApprovalProof (NGC-032)",
        )

    try:
        pubkey_bytes = load_ed25519_pubkey_any(configured_pubkey, allow_file_path=True)
    except ValueError as exc:
        raise NgcError(
            "PERMISSION_DENIED",
            f"invalid GAP_APPROVAL_PUBKEY configuration: {exc}",
        ) from exc

    eff_branch = str(
        target_branch
        or arguments.get("branchId")
        or arguments.get("branch_id")
        or settings.GAP_CONNECTOR_ID
        or "infitrans-web"
    )
    verified = verify_approval_proof_v2(
        approval,
        pubkey_bytes,
        expected_tenant_id=tenant_id,
        expected_target_branch=eff_branch,
        expected_operation=operation,
        expected_args=arguments,
        expected_idempotency_key=idempotency_key,
        replay_guard=None if dry_run else replay_guard,
    )
    if not verified:
        raise NgcError(
            "PERMISSION_DENIED",
            "invalid, expired, forged, or mismatched ApprovalProof (gap-approval-v2, NGC-032)",
        )
    return True


async def _execute_ngc_mutate(
    request: Request,
    req: dict[str, Any],
    ctx: Any,
    tenant_id: str,
    user: dict[str, Any] | None,
) -> dict[str, Any]:
    if user is not None:
        _require_mutation_scope(user)
    eff_tenant = _require_tenant_id(tenant_id)

    operation = str(req.get("operation") or "").strip()
    if not operation:
        raise NgcError("INVALID_ARGUMENT", "MutateRequest.operation is required")

    valid_mutations = {
        "updateSegment",
        "approveHighSegments",
        "addGlossaryTerms",
        "deleteGlossaryTerm",
        "retryJob",
        "deleteJob",
        "cuaCompileMacro",
    }
    if operation not in valid_mutations:
        raise NgcError("INVALID_ARGUMENT", f"Unsupported Mutate operation: `{operation}`")

    arguments = req.get("arguments") or {}
    if not isinstance(arguments, dict):
        raise NgcError("INVALID_ARGUMENT", "MutateRequest.arguments must be a JSON object")

    dry_run = bool(req.get("dryRun") if "dryRun" in req else req.get("dry_run", False))
    approval = req.get("approval")
    selection = req.get("selection")
    replay_guard = get_approval_replay_guard(request.app)

    try:
        req_args_hash = canonical_args_hash(operation, arguments).hex()
    except (TypeError, ValueError) as exc:
        raise NgcError("INVALID_ARGUMENT", f"invalid mutation arguments: {exc}") from exc

    idem_lock = (
        _get_loop_lock(
            _IDEMPOTENCY_LOCKS_BY_LOOP,
            (eff_tenant, operation, ctx.idempotency_key),
        )
        if ctx.idempotency_key and not dry_run
        else None
    )

    async with _maybe_lock(idem_lock):
        existing: dict[str, Any] | None = None
        if ctx.idempotency_key and not dry_run:
            shield_key = f"{operation}\x00{ctx.idempotency_key}"
            skip_db = should_bypass_ngc_idempotency_db(eff_tenant, shield_key)
            if not skip_db:
                maybe_existing = await _db_mod.get_idempotency_record(
                    eff_tenant, operation, ctx.idempotency_key
                )
                if isinstance(maybe_existing, dict) and isinstance(
                    maybe_existing.get("response"), dict
                ):
                    existing = maybe_existing
                    record_ngc_idempotency_shield_key(eff_tenant, shield_key)
        # Still verify Ed25519 gap-approval-v2 signature + tenant + branch + args on replay,
        # while only consuming the single-use replay guard on fresh mutations (`NGC-032`).
        eff_replay_guard = None if (dry_run or existing is not None) else replay_guard

        cua_compiled: dict[str, Any] | None = None
        cua_gate: dict[str, Any] | None = None
        if operation == "cuaCompileMacro":
            macro_kind = _infer_cua_macro_kind(arguments)
            trace_val = arguments.get("trace")
            macro_id = arguments.get("macro_id") or arguments.get("macroId")
            cua_compiled = compile_cua_macro(macro_kind, trace_val, macro_id=macro_id)
            caller_id = (
                str(user.get("id") or "")
                if user is not None
                else (
                    ctx.principal.id
                    if getattr(ctx, "principal", None) is not None
                    else ""
                )
            )
            cua_gate = _validate_ngc_cua_compile_macro_gate(
                arguments,
                approval,
                ctx.idempotency_key,
                caller_id,
                tenant_id=eff_tenant,
                macro_requires_approval=bool(cua_compiled.get("requiresApproval")),
                replay_guard=eff_replay_guard,
                dry_run=dry_run,
            )
            if cua_gate.get("requiresApproval"):
                approval_ok = True
            else:
                approval_ok = _verify_mutation_approval(
                    operation,
                    arguments,
                    ctx.idempotency_key,
                    approval,
                    dry_run,
                    tenant_id=eff_tenant,
                    replay_guard=eff_replay_guard,
                    require_for_connector=(user is None),
                )
        else:
            approval_ok = _verify_mutation_approval(
                operation,
                arguments,
                ctx.idempotency_key,
                approval,
                dry_run,
                tenant_id=eff_tenant,
                replay_guard=eff_replay_guard,
                require_for_connector=(user is None),
            )
        _require_mutation_scope(user, has_verified_approval=approval_ok)

        if existing is not None:
            prev_hash = str(existing.get("args_hash") or "")
            if prev_hash and prev_hash != req_args_hash:
                raise NgcError(
                    "CONFLICT",
                    "idempotencyKey was already used with different mutation arguments",
                )
            replayed = copy.deepcopy(existing["response"])
            replayed["wasReplayed"] = True
            return replayed

        return await _apply_ngc_mutation(
            request=request,
            operation=operation,
            arguments=arguments,
            dry_run=dry_run,
            selection=selection,
            ctx=ctx,
            eff_tenant=eff_tenant,
            user=user,
            req_args_hash=req_args_hash,
            cua_compiled=cua_compiled,
            cua_gate=cua_gate,
        )


async def _apply_ngc_mutation(
    *,
    request: Request,
    operation: str,
    arguments: dict[str, Any],
    dry_run: bool,
    selection: Any,
    ctx: Any,
    eff_tenant: str,
    user: dict[str, Any] | None,
    req_args_hash: str,
    cua_compiled: dict[str, Any] | None = None,
    cua_gate: dict[str, Any] | None = None,
) -> dict[str, Any]:
    result_payload: dict[str, Any]
    dry_report: dict[str, Any]

    if operation == "updateSegment":
        raw_jid = arguments.get("job_id") or arguments.get("jobId")
        raw_idx = arguments.get("index")
        edited = arguments.get("edited")
        if not isinstance(raw_jid, str) or not raw_jid.strip():
            raise NgcError("INVALID_ARGUMENT", "updateSegment requires `job_id`")
        if isinstance(raw_idx, bool) or not isinstance(raw_idx, int) or raw_idx < 0:
            raise NgcError("INVALID_ARGUMENT", "updateSegment requires non-negative integer `index`")
        if not isinstance(edited, str):
            raise NgcError("INVALID_ARGUMENT", "updateSegment requires string `edited`")

        job = await _db_mod.get_job(raw_jid.strip())
        if not job:
            raise NgcError("NOT_FOUND", "Job not found")
        if job.owner_id != eff_tenant:
            raise NgcError("PERMISSION_DENIED", "Not authorized to modify this job")
        full_jid, _ = _normalize_job_id(job.id or raw_jid)

        if dry_run:
            dry_report = {
                "operation": operation,
                "job_id": full_jid,
                "index": raw_idx,
                "wouldUpdate": True,
            }
            return {
                "outcome": "OUTCOME_DRY_RUN",
                "wasReplayed": False,
                "dryRunReport": dry_report,
            }

        seg = await _db_mod.update_segment(full_jid, raw_idx, edited)
        if not seg:
            raise NgcError("NOT_FOUND", "Segment not found")
        result_payload = {
            "ok": True,
            "job_id": full_jid,
            "segment": _segment_to_dict(seg),
            "status": seg.status,
        }

    elif operation == "approveHighSegments":
        raw_jid = arguments.get("job_id") or arguments.get("jobId")
        if not isinstance(raw_jid, str) or not raw_jid.strip():
            raise NgcError("INVALID_ARGUMENT", "approveHighSegments requires `job_id`")
        raw_thresh = arguments.get("threshold", 0.85)
        if isinstance(raw_thresh, bool) or not isinstance(raw_thresh, (int, float)):
            raise NgcError("INVALID_ARGUMENT", "approveHighSegments `threshold` must be numeric")
        threshold = float(raw_thresh)

        job = await _db_mod.get_job(raw_jid.strip())
        if not job:
            raise NgcError("NOT_FOUND", "Job not found")
        if job.owner_id != eff_tenant:
            raise NgcError("PERMISSION_DENIED", "Not authorized to modify this job")
        full_jid, _ = _normalize_job_id(job.id or raw_jid)

        if dry_run:
            segs = await _db_mod.get_segments(full_jid, filter_status="pending")
            eligible = sum(1 for s in segs if float(s.confidence or 0.0) >= threshold)
            dry_report = {
                "operation": operation,
                "job_id": full_jid,
                "threshold": threshold,
                "wouldApproveCount": eligible,
            }
            return {
                "outcome": "OUTCOME_DRY_RUN",
                "wasReplayed": False,
                "dryRunReport": dry_report,
            }

        count = await _db_mod.approve_high_segments(full_jid, threshold=threshold)
        result_payload = {
            "ok": True,
            "job_id": full_jid,
            "approved_count": count,
            "approved": count,
        }

    elif operation == "addGlossaryTerms":
        terms = arguments.get("terms")
        if not isinstance(terms, list) or not terms:
            raise NgcError("INVALID_ARGUMENT", "addGlossaryTerms requires non-empty `terms` list")
        replace = bool(arguments.get("replace", False))
        sl = str(arguments.get("source_lang") or arguments.get("sourceLang") or settings.SOURCE_LANG)
        tl = str(arguments.get("target_lang") or arguments.get("targetLang") or settings.TARGET_LANG)
        dom = str(arguments.get("domain") or settings.DEFAULT_DOMAIN)

        if dry_run:
            dry_report = {
                "operation": operation,
                "wouldAddCount": len(terms),
                "replace": replace,
                "source_lang": sl,
                "target_lang": tl,
                "domain": dom,
            }
            return {
                "outcome": "OUTCOME_DRY_RUN",
                "wasReplayed": False,
                "dryRunReport": dry_report,
            }

        try:
            added = await _db_mod.add_glossary_terms(
                terms,
                replace=replace,
                source_lang=sl,
                target_lang=tl,
                domain=dom,
                owner_id=eff_tenant,
            )
        except ValueError as exc:
            raise NgcError("INVALID_ARGUMENT", str(exc)) from exc
        result_payload = {
            "ok": True,
            "added_count": added,
            "source_lang": sl,
            "target_lang": tl,
            "domain": dom,
        }

    elif operation == "deleteGlossaryTerm":
        term_id = arguments.get("term_id") or arguments.get("termId")
        if not isinstance(term_id, str) or not term_id.strip():
            raise NgcError("INVALID_ARGUMENT", "deleteGlossaryTerm requires `term_id`")
        clean_tid = term_id.strip()
        if not clean_tid.startswith("glossary:"):
            clean_tid = f"glossary:{clean_tid}"

        if dry_run:
            owner_sql, owner_params = _db_mod._owner_scope_clause(eff_tenant)
            res = await _db_mod.db.query(
                f"SELECT id FROM type::record($tid) WHERE {owner_sql} LIMIT 1",
                {"tid": clean_tid, **owner_params},
            )
            found = bool(res)
            dry_report = {
                "operation": operation,
                "term_id": clean_tid,
                "wouldDelete": found,
            }
            return {
                "outcome": "OUTCOME_DRY_RUN",
                "wasReplayed": False,
                "dryRunReport": dry_report,
            }

        deleted = await _db_mod.delete_glossary_term(clean_tid, owner_id=eff_tenant)
        if not deleted:
            raise NgcError("NOT_FOUND", "Glossary term not found or not owned by tenant")
        result_payload = {"ok": True, "deleted": True, "message": f"Deleted {clean_tid}"}

    elif operation == "retryJob":
        raw_jid = arguments.get("job_id") or arguments.get("jobId")
        if not isinstance(raw_jid, str) or not raw_jid.strip():
            raise NgcError("INVALID_ARGUMENT", "retryJob requires `job_id`")
        job = await _db_mod.get_job(raw_jid.strip())
        if not job:
            raise NgcError("NOT_FOUND", "Job not found")
        if job.owner_id != eff_tenant:
            raise NgcError("PERMISSION_DENIED", "Not authorized to retry this job")
        full_jid, clean_id = _normalize_job_id(job.id or raw_jid)

        pool = getattr(request.app.state, "worker_pool", None)
        is_active = bool(pool and hasattr(pool, "is_active") and pool.is_active(full_jid))
        if job.status == "queued" or is_active:
            raise NgcError("CONFLICT", "Job is already queued or actively processing")

        from app.routes.upload import validate_requested_model

        raw_model = arguments.get("model")
        raw_vision_model = (
            arguments.get("vision_model")
            if "vision_model" in arguments
            else arguments.get("visionModel")
        )
        raw_vision_lane = (
            arguments.get("vision_lane")
            if "vision_lane" in arguments
            else arguments.get("visionLane")
        )
        raw_layout_mode = (
            arguments.get("layout_mode")
            if "layout_mode" in arguments
            else arguments.get("layoutMode")
        )
        raw_embedded = (
            arguments.get("translate_embedded_images")
            if "translate_embedded_images" in arguments
            else arguments.get("translateEmbeddedImages")
        )

        if raw_model is not None and not isinstance(raw_model, str):
            raise NgcError("INVALID_ARGUMENT", "retryJob `model` must be a string")
        if raw_vision_model is not None and not isinstance(raw_vision_model, str):
            raise NgcError("INVALID_ARGUMENT", "retryJob `vision_model` must be a string")
        if raw_vision_lane is not None and not isinstance(raw_vision_lane, str):
            raise NgcError("INVALID_ARGUMENT", "retryJob `vision_lane` must be a string")
        if raw_layout_mode is not None and not isinstance(raw_layout_mode, str):
            raise NgcError("INVALID_ARGUMENT", "retryJob `layout_mode` must be a string")
        if raw_embedded is not None and not isinstance(raw_embedded, bool):
            raise NgcError(
                "INVALID_ARGUMENT",
                "retryJob `translate_embedded_images` must be a boolean",
            )

        try:
            eff_model = (
                validate_requested_model(raw_model, field_name="model")
                if raw_model is not None
                else getattr(job, "model", None)
            )
            eff_vision_model = (
                validate_requested_model(raw_vision_model, field_name="vision_model")
                if raw_vision_model is not None
                else getattr(job, "vision_model", None)
            )
        except HTTPException as exc:
            raise NgcError(
                "PERMISSION_DENIED" if exc.status_code == 403 else "INVALID_ARGUMENT",
                str(exc.detail),
            ) from exc

        cand_vision_lane = (
            raw_vision_lane
            if raw_vision_lane is not None
            else getattr(job, "vision_lane", None)
        )
        eff_vision_lane = str(cand_vision_lane).strip().lower() if cand_vision_lane else None
        if eff_vision_lane is not None and eff_vision_lane not in ("auto", "measure", "regenerate"):
            raise NgcError(
                "INVALID_ARGUMENT",
                f"Invalid vision_lane '{eff_vision_lane}'. Expected one of: auto, measure, regenerate.",
            )

        cand_layout_mode = (
            raw_layout_mode
            if raw_layout_mode is not None
            else getattr(job, "layout_mode", None)
        )
        eff_layout_mode = str(cand_layout_mode).strip().lower() if cand_layout_mode else None
        if eff_layout_mode is not None and eff_layout_mode not in ("publish", "strict", "reflow"):
            raise NgcError(
                "INVALID_ARGUMENT",
                f"Invalid layout_mode '{eff_layout_mode}'. Expected one of: publish, strict, reflow.",
            )
        resolved_layout_mode = eff_layout_mode or getattr(settings, "LAYOUT_MODE", "publish")

        if raw_embedded is not None:
            eff_translate_embedded: bool | None = bool(raw_embedded)
        else:
            persisted_embedded = getattr(job, "translate_embedded_images", None)
            eff_translate_embedded = (
                None if persisted_embedded is None else bool(persisted_embedded)
            )

        if dry_run:
            dry_report = {
                "operation": operation,
                "job_id": full_jid,
                "currentStatus": job.status,
                "wouldRetry": True,
            }
            return {
                "outcome": "OUTCOME_DRY_RUN",
                "wasReplayed": False,
                "dryRunReport": dry_report,
            }

        limit_key = eff_tenant or client_ip(request)
        rate_res = upload_limiter.check(f"upload:{limit_key}")
        if inspect.isawaitable(rate_res):
            rate_res = await rate_res
        allowed, retry_after = (
            rate_res if isinstance(rate_res, tuple) else (bool(rate_res), 1.0)
        )
        if not allowed:
            raise NgcError(
                "RESOURCE_EXHAUSTED",
                "Too many uploads. Try again later.",
                retryable=True,
                retry_after_ms=max(1000, int((retry_after + 1) * 1000)),
            )

        no_translate = bool(getattr(job, "no_translate", False))
        if not no_translate:
            quota_user = user
            if quota_user is None:
                u_res = await _db_mod.db.query(
                    "SELECT * FROM type::record($uid) LIMIT 1",
                    {"uid": eff_tenant},
                )
                u_rows = u_res if isinstance(u_res, list) else [u_res] if u_res else []
                quota_user = (
                    u_rows[0]
                    if u_rows and isinstance(u_rows[0], dict)
                    else {"id": eff_tenant}
                )
            try:
                await _enforce_retry_quota(quota_user)
            except HTTPException as exc:
                if exc.status_code == 429:
                    raise NgcError(
                        "RESOURCE_EXHAUSTED",
                        str(exc.detail),
                        retryable=True,
                        retry_after_ms=1000,
                    ) from exc
                raise NgcError(
                    "PERMISSION_DENIED" if exc.status_code == 403 else "INVALID_ARGUMENT",
                    str(exc.detail),
                ) from exc

        st = _get_storage()
        try:
            bucket, object_name = st.parse_s3_uri(job.file_path)
            if not st.object_exists(bucket, object_name):
                raise NgcError(
                    "FAILED_PRECONDITION",
                    "Original file no longer exists on storage. Please re-upload.",
                )
        except ValueError as exc:
            raise NgcError("INVALID_ARGUMENT", "Invalid file path in job record") from exc

        try:
            st.delete_job_outputs(full_jid)
        except Exception:
            pass
        for table in ("job_segments", "segment_reviews", "job_attempts"):
            try:
                await _db_mod.db.query(
                    f"DELETE {table} WHERE job_id = $full_jid OR job_id = $clean_id",
                    {"full_jid": full_jid, "clean_id": clean_id},
                )
            except Exception:
                pass
        reset_kwargs: dict[str, Any] = {
            "status": "queued",
            "progress": 0.0,
            "progress_message": None,
            "error_message": None,
            "output_path": None,
            "xliff_path": None,
            "segments_count": None,
            "duration_seconds": None,
            "layout_preservation": None,
        }
        if raw_model is not None:
            reset_kwargs["model"] = eff_model
        if raw_vision_model is not None:
            reset_kwargs["vision_model"] = eff_vision_model
        if raw_vision_lane is not None:
            reset_kwargs["vision_lane"] = eff_vision_lane
        if raw_layout_mode is not None:
            reset_kwargs["layout_mode"] = resolved_layout_mode
        if raw_embedded is not None:
            reset_kwargs["translate_embedded_images"] = eff_translate_embedded

        await _db_mod.update_job_status(full_jid, **reset_kwargs)
        if pool is not None:
            from app.worker import JobItem

            await pool.submit(
                JobItem(
                    app=request.app,
                    job_id=full_jid,
                    file_path=job.file_path,
                    file_type=job.file_type,
                    filename=job.filename,
                    export_xliff=bool(getattr(job, "export_xliff", False)),
                    xliff_version=getattr(job, "xliff_version", "2.1") or "2.1",
                    no_translate=bool(getattr(job, "no_translate", False)),
                    webhook_url=getattr(job, "webhook_url", None),
                    domain=getattr(job, "domain", settings.DEFAULT_DOMAIN),
                    source_lang=getattr(job, "source_lang", settings.SOURCE_LANG),
                    target_lang=getattr(job, "target_lang", settings.TARGET_LANG),
                    owner_id=job.owner_id,
                    model=eff_model,
                    vision_model=eff_vision_model,
                    vision_lane=eff_vision_lane,
                    layout_mode=resolved_layout_mode,
                    translate_embedded_images=eff_translate_embedded,
                )
            )
        await event_bus.publish(
            JobEvent(
                job_id=full_jid,
                owner_id=eff_tenant,
                event_type="queued",
                data={"status": "queued", "progress": 0.0, "message": "Job retried via NGC"},
            )
        )
        result_payload = {"ok": True, "job_id": full_jid, "status": "queued"}

    elif operation == "deleteJob":
        raw_jid = arguments.get("job_id") or arguments.get("jobId")
        if not isinstance(raw_jid, str) or not raw_jid.strip():
            raise NgcError("INVALID_ARGUMENT", "deleteJob requires `job_id`")
        job = await _db_mod.get_job(raw_jid.strip())
        if not job:
            raise NgcError("NOT_FOUND", "Job not found")
        if job.owner_id != eff_tenant:
            raise NgcError("PERMISSION_DENIED", "Not authorized to delete this job")
        full_jid, clean_id = _normalize_job_id(job.id or raw_jid)

        if dry_run:
            dry_report = {
                "operation": operation,
                "job_id": full_jid,
                "currentStatus": job.status,
                "wouldDelete": True,
            }
            return {
                "outcome": "OUTCOME_DRY_RUN",
                "wasReplayed": False,
                "dryRunReport": dry_report,
            }

        st = _get_storage()
        if getattr(job, "file_path", None):
            try:
                bucket, object_name = st.parse_s3_uri(job.file_path)
                st.delete_object(bucket, object_name)
            except Exception:
                pass
        try:
            st.delete_job_outputs(full_jid)
        except Exception:
            pass
        for table in ("job_segments", "segment_reviews", "job_attempts", "execution_receipts"):
            try:
                await _db_mod.db.query(
                    f"DELETE {table} WHERE job_id = $full_jid OR job_id = $clean_id",
                    {"full_jid": full_jid, "clean_id": clean_id},
                )
            except Exception:
                pass
        await _db_mod.db.delete(full_jid)
        result_payload = {
            "ok": True,
            "job_id": full_jid,
            "deleted": True,
            "message": f"Job {full_jid} deleted",
        }

    elif operation == "cuaCompileMacro":
        compiled = (
            cua_compiled
            if cua_compiled is not None
            else compile_cua_macro(
                _infer_cua_macro_kind(arguments),
                arguments.get("trace"),
                macro_id=arguments.get("macro_id") or arguments.get("macroId"),
            )
        )
        compiled = dict(compiled)
        if cua_gate is not None:
            compiled["requiresApproval"] = bool(
                compiled.get("requiresApproval") or cua_gate.get("requiresApproval")
            )
        if dry_run:
            return {
                "outcome": "OUTCOME_DRY_RUN",
                "wasReplayed": False,
                "dryRunReport": {"operation": operation, **compiled},
            }
        result_payload = compiled

    else:  # pragma: no cover
        raise NgcError("INVALID_ARGUMENT", f"Unsupported Mutate operation: `{operation}`")

    projected = (
        project_selection(result_payload, selection)
        if selection is not None
        else result_payload
    )
    response_dict = {
        "result": projected,
        "outcome": "OUTCOME_APPLIED",
        "wasReplayed": False,
    }
    if ctx.idempotency_key:
        await _db_mod.store_idempotency_record(
            eff_tenant,
            operation,
            ctx.idempotency_key,
            response_dict,
            args_hash=req_args_hash,
        )
        record_ngc_idempotency_shield_key(
            eff_tenant, f"{operation}\x00{ctx.idempotency_key}"
        )
    return response_dict


# ---------------------------------------------------------------------------
# Tasks (`StartTask` / `GetTask` / `CancelTask` / `WatchTask`) & `Subscribe`
# ---------------------------------------------------------------------------

_TERMINAL_STATES: frozenset[str] = frozenset({"COMPLETED", "FAILED", "CANCELED", "REJECTED"})


@dataclass
class _NgcTaskRecord:
    task_id: str
    owner_id: str
    operation: str
    job_id: str | None = None
    state: str = "SUBMITTED"
    message: str = ""
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    seq: int = 1
    updated_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    history: list[dict[str, Any]] = field(default_factory=list)
    bg_task: asyncio.Task[Any] | None = None
    cond: asyncio.Condition = field(default_factory=asyncio.Condition)

    def snapshot(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "taskId": self.task_id,
            "state": self.state,
            "updatedAt": self.updated_at,
            "seq": str(self.seq),
        }
        if self.message:
            out["message"] = self.message
        if self.artifacts:
            out["artifacts"] = copy.deepcopy(self.artifacts)
        return out


def _get_task_store(app: Any) -> dict[str, _NgcTaskRecord]:
    store = getattr(app.state, "gap_tasks", None)
    if not isinstance(store, dict):
        store = {}
        app.state.gap_tasks = store
    return store


def _store_task_bounded(
    store: dict[str, _NgcTaskRecord],
    rec: _NgcTaskRecord,
    max_size: int = _MAX_TASK_STORE_SIZE,
) -> None:
    while len(store) >= max_size:
        evicted = False
        for tid in list(store):
            if store[tid].state in _TERMINAL_STATES:
                del store[tid]
                evicted = True
                break
        if not evicted:
            oldest_tid = next(iter(store), None)
            if oldest_tid is None:
                break
            del store[oldest_tid]
    store[rec.task_id] = rec


def _sse_deadline_error(message: str) -> str:
    err = sanitize_ngc_error(
        NgcError("DEADLINE_EXCEEDED", message, retryable=True),
        build_redactor(),
    )
    return f"event: error\ndata: {json.dumps(err.to_dict(), separators=(',', ':'))}\n\n"


def _job_status_to_task_state(status: str) -> str:
    norm = (status or "").strip().lower()
    if norm in ("pending", "queued"):
        return "SUBMITTED"
    if norm in ("completed", "done"):
        return "COMPLETED"
    if norm in ("failed", "error"):
        return "FAILED"
    if norm in ("canceled", "cancelled"):
        return "CANCELED"
    if norm == "rejected":
        return "REJECTED"
    return "WORKING"


def _receipt_artifact(receipt: dict[str, Any]) -> dict[str, Any]:
    raw_bytes = jcs_dumps(receipt).encode("utf-8")
    return {
        "id": str(receipt.get("id") or f"urn:uuid:{uuid.uuid4()}"),
        "name": "gap:execution-receipt",
        "mediaType": "application/vc+ld+json",
        "data": receipt,
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
    }


async def _ensure_receipt_artifact_for_job(job: Any) -> list[dict[str, Any]]:
    if (job.status or "").lower() != "completed":
        return []
    full_jid, _ = _normalize_job_id(job.id or "")
    rec = await _db_mod.get_execution_receipt(full_jid, owner_id=job.owner_id)
    receipt = rec.get("receipt") if isinstance(rec, dict) else None
    if not isinstance(receipt, dict):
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
    return [_receipt_artifact(receipt)]


async def _record_task_transition(
    task: _NgcTaskRecord,
    *,
    state: str,
    message: str = "",
    artifacts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    async with task.cond:
        task.state = state
        task.message = message
        if artifacts is not None:
            task.artifacts = artifacts
        task.seq += 1
        task.updated_at = datetime.now(timezone.utc).isoformat()
        snap = task.snapshot()
        task.history.append(snap)
        task.cond.notify_all()
        return snap


async def _sync_task_from_job(task: _NgcTaskRecord) -> dict[str, Any]:
    if not task.job_id or task.state in _TERMINAL_STATES:
        return task.snapshot()
    job = await _db_mod.get_job(task.job_id)
    if job is None:
        return task.snapshot()
    new_state = _job_status_to_task_state(job.status)
    new_msg = job.progress_message or job.error_message or f"job status={job.status}"
    artifacts: list[dict[str, Any]] | None = None
    if new_state == "COMPLETED":
        artifacts = await _ensure_receipt_artifact_for_job(job)
    if new_state != task.state or new_msg != task.message or artifacts is not None:
        return await _record_task_transition(
            task, state=new_state, message=new_msg, artifacts=artifacts
        )
    return task.snapshot()


async def _execute_start_task(
    request: Request,
    req: dict[str, Any],
    ctx: Any,
    tenant_id: str,
    user: dict[str, Any] | None,
) -> dict[str, Any]:
    if user is not None:
        _require_mutation_scope(user)
    eff_tenant = _require_tenant_id(tenant_id)

    operation = str(req.get("operation") or "").strip()
    if not operation:
        raise NgcError("INVALID_ARGUMENT", "StartTaskRequest.operation is required")
    if operation not in ALLOWED_START_TASK_OPERATIONS:
        raise NgcError("INVALID_ARGUMENT", f"Unsupported StartTask operation: `{operation}`")
    msg = req.get("message") or {}
    if not isinstance(msg, dict):
        raise NgcError("INVALID_ARGUMENT", "StartTaskRequest.message must be a JSON object")

    approval_ok = _verify_mutation_approval(
        operation,
        msg,
        ctx.idempotency_key,
        req.get("approval"),
        False,
        tenant_id=eff_tenant,
        replay_guard=get_approval_replay_guard(request.app),
        require_for_connector=(user is None),
    )
    _require_mutation_scope(user, has_verified_approval=approval_ok)

    store = _get_task_store(request.app)
    raw_jid = msg.get("job_id") or msg.get("jobId")

    if isinstance(raw_jid, str) and raw_jid.strip():
        job = await _db_mod.get_job(raw_jid.strip())
        if not job:
            raise NgcError("NOT_FOUND", "Referenced job not found")
        if job.owner_id != eff_tenant:
            raise NgcError("PERMISSION_DENIED", "Not authorized to manage this job")
        full_jid, _ = _normalize_job_id(job.id or raw_jid)
        task_id = f"task_{uuid.uuid4().hex}"
        state = _job_status_to_task_state(job.status)
        artifacts = await _ensure_receipt_artifact_for_job(job) if state == "COMPLETED" else []
        rec = _NgcTaskRecord(
            task_id=task_id,
            owner_id=eff_tenant,
            operation=operation,
            job_id=full_jid,
            state=state,
            message=job.progress_message or f"tracking job {full_jid}",
            artifacts=artifacts,
        )
        snap = rec.snapshot()
        rec.history.append(snap)
        _store_task_bounded(store, rec)
        return snap

    # Lightweight async connector task (e.g. batch verification / review prep)
    task_id = f"task_{uuid.uuid4().hex}"
    rec = _NgcTaskRecord(
        task_id=task_id,
        owner_id=eff_tenant,
        operation=operation,
        state="SUBMITTED",
        message=f"submitted {operation}",
    )
    snap = rec.snapshot()
    rec.history.append(snap)
    _store_task_bounded(store, rec)

    async def _run_bg() -> None:
        try:
            await asyncio.sleep(0)
            if rec.state == "CANCELED":
                return
            await _record_task_transition(rec, state="WORKING", message=f"running {operation}")
            receipt = await issue_and_persist_job_receipt(
                job_id=f"jobs:{task_id}",
                filename=str(msg.get("filename") or f"{operation}.json"),
                file_type=str(msg.get("file_type") or "txt"),
                source_lang=str(msg.get("source_lang") or settings.SOURCE_LANG),
                target_lang=str(msg.get("target_lang") or settings.TARGET_LANG),
                domain=str(msg.get("domain") or settings.DEFAULT_DOMAIN),
                owner_id=eff_tenant,
                segments_count=int(msg.get("segments_count") or 0),
                duration_seconds=0.01,
                output_path="",
                status="completed",
            )
            if rec.state != "CANCELED":
                await _record_task_transition(
                    rec,
                    state="COMPLETED",
                    message=f"completed {operation}",
                    artifacts=[_receipt_artifact(receipt)],
                )
        except asyncio.CancelledError:
            if rec.state not in _TERMINAL_STATES:
                await _record_task_transition(rec, state="CANCELED", message="task canceled")
            raise
        except Exception as exc:
            await _record_task_transition(
                rec, state="FAILED", message=f"task failed: {type(exc).__name__}"
            )

    rec.bg_task = asyncio.create_task(_run_bg())
    return snap


async def _resolve_task_or_job(
    request: Request,
    task_id: str,
    eff_tenant: str,
) -> tuple[_NgcTaskRecord | None, Any]:
    if not task_id:
        raise NgcError("INVALID_ARGUMENT", "taskId is required")
    store = _get_task_store(request.app)
    rec = store.get(task_id)
    if rec is not None:
        if rec.owner_id != eff_tenant:
            raise NgcError("PERMISSION_DENIED", "Not authorized to access this task")
        return rec, None
    job = await _db_mod.get_job(task_id)
    if job is not None:
        if job.owner_id != eff_tenant:
            raise NgcError("PERMISSION_DENIED", "Not authorized to access this job task")
        return None, job
    raise NgcError("NOT_FOUND", "Task not found")


async def _execute_get_task(
    request: Request, req: dict[str, Any], tenant_id: str
) -> dict[str, Any]:
    eff_tenant = _require_tenant_id(tenant_id)
    task_id = str(req.get("taskId") or req.get("task_id") or "").strip()
    rec, job = await _resolve_task_or_job(request, task_id, eff_tenant)
    if rec is not None:
        return await _sync_task_from_job(rec)
    full_jid, _ = _normalize_job_id(job.id or task_id)
    state = _job_status_to_task_state(job.status)
    artifacts = await _ensure_receipt_artifact_for_job(job) if state == "COMPLETED" else []
    out: dict[str, Any] = {
        "taskId": full_jid,
        "state": state,
        "message": job.progress_message or job.error_message or f"job status={job.status}",
        "updatedAt": (
            job.updated_at.isoformat()
            if getattr(job, "updated_at", None)
            else datetime.now(timezone.utc).isoformat()
        ),
        "seq": "1",
    }
    if artifacts:
        out["artifacts"] = artifacts
    return out


async def _execute_cancel_task(
    request: Request,
    req: dict[str, Any],
    ctx: Any,
    tenant_id: str,
    user: dict[str, Any] | None,
) -> dict[str, Any]:
    if user is not None:
        _require_mutation_scope(user)
    eff_tenant = _require_tenant_id(tenant_id)
    task_id = str(req.get("taskId") or req.get("task_id") or "").strip()
    reason = str(req.get("reason") or "canceled by caller").strip()
    approval_ok = _verify_mutation_approval(
        "cancelTask",
        {"taskId": task_id, "reason": reason},
        ctx.idempotency_key,
        req.get("approval"),
        False,
        tenant_id=eff_tenant,
        replay_guard=get_approval_replay_guard(request.app),
        require_for_connector=(user is None),
    )
    _require_mutation_scope(user, has_verified_approval=approval_ok)
    rec, job = await _resolve_task_or_job(request, task_id, eff_tenant)

    if rec is not None:
        if rec.state in _TERMINAL_STATES:
            return rec.snapshot()
        if rec.bg_task is not None and not rec.bg_task.done():
            rec.bg_task.cancel()
        if rec.job_id:
            try:
                await _db_mod.update_job_status(rec.job_id, "canceled", error_message=reason)
                await event_bus.publish(
                    JobEvent(
                        job_id=rec.job_id,
                        owner_id=eff_tenant,
                        event_type="failed",
                        data={"status": "canceled", "message": reason},
                    )
                )
            except Exception:
                pass
        return await _record_task_transition(rec, state="CANCELED", message=reason)

    full_jid, _ = _normalize_job_id(job.id or task_id)
    cur_state = _job_status_to_task_state(job.status)
    if cur_state not in _TERMINAL_STATES:
        await _db_mod.update_job_status(full_jid, "canceled", error_message=reason)
        cur_state = "CANCELED"
    return {
        "taskId": full_jid,
        "state": cur_state,
        "message": reason,
        "updatedAt": datetime.now(timezone.utc).isoformat(),
        "seq": "2",
    }


async def _watch_task_stream(
    request: Request,
    rec: _NgcTaskRecord | None,
    job: Any,
    from_seq: int,
    eff_tenant: str,
    deadline_ms: int,
) -> AsyncIterator[str]:
    if rec is not None:
        await _sync_task_from_job(rec)
        sent_seq = 0
        for snap in list(rec.history):
            s_num = int(snap.get("seq", 0))
            if s_num >= from_seq:
                sent_seq = s_num
                yield f"data: {json.dumps(snap, separators=(',', ':'), ensure_ascii=False)}\n\n"
        if rec.state in _TERMINAL_STATES:
            return

        queue = event_bus.subscribe(eff_tenant)
        try:
            while rec.state not in _TERMINAL_STATES:
                if await request.is_disconnected():
                    break
                rem_s = max(0.0, (deadline_ms - int(time.time() * 1000)) / 1000.0)
                if rem_s <= 0:
                    yield _sse_deadline_error("WatchTask deadline exceeded")
                    return
                wait_s = min(rem_s, 0.25)
                try:
                    ev = await asyncio.wait_for(queue.get(), timeout=wait_s)
                    if rec.job_id and _normalize_job_id(ev.job_id)[0] == rec.job_id:
                        await _sync_task_from_job(rec)
                except asyncio.TimeoutError:
                    await _sync_task_from_job(rec)
                for snap in list(rec.history):
                    s_num = int(snap.get("seq", 0))
                    if s_num > sent_seq and s_num >= from_seq:
                        sent_seq = s_num
                        yield f"data: {json.dumps(snap, separators=(',', ':'), ensure_ascii=False)}\n\n"
        finally:
            event_bus.unsubscribe(eff_tenant, queue)
        return

    # Direct job-backed WatchTask
    full_jid, _ = _normalize_job_id(job.id or "")
    seq = 1
    state = _job_status_to_task_state(job.status)
    artifacts = await _ensure_receipt_artifact_for_job(job) if state == "COMPLETED" else []
    snap: dict[str, Any] = {
        "taskId": full_jid,
        "state": state,
        "message": job.progress_message or job.error_message or f"job status={job.status}",
        "updatedAt": datetime.now(timezone.utc).isoformat(),
        "seq": str(seq),
    }
    if artifacts:
        snap["artifacts"] = artifacts
    if seq >= from_seq:
        yield f"data: {json.dumps(snap, separators=(',', ':'), ensure_ascii=False)}\n\n"
    if state in _TERMINAL_STATES:
        return

    queue = event_bus.subscribe(eff_tenant)
    try:
        while state not in _TERMINAL_STATES:
            if await request.is_disconnected():
                break
            rem_s = max(0.0, (deadline_ms - int(time.time() * 1000)) / 1000.0)
            if rem_s <= 0:
                yield _sse_deadline_error("WatchTask deadline exceeded")
                return
            try:
                ev = await asyncio.wait_for(queue.get(), timeout=min(rem_s, 0.5))
            except asyncio.TimeoutError:
                continue
            if _normalize_job_id(ev.job_id)[0] != full_jid:
                continue
            seq += 1
            ev_status = str(ev.data.get("status") or ev.event_type)
            state = _job_status_to_task_state(ev_status)
            upd: dict[str, Any] = {
                "taskId": full_jid,
                "state": state,
                "message": str(ev.data.get("message") or ev_status),
                "updatedAt": datetime.now(timezone.utc).isoformat(),
                "seq": str(seq),
            }
            if state == "COMPLETED":
                refreshed = await _db_mod.get_job(full_jid)
                if refreshed:
                    arts = await _ensure_receipt_artifact_for_job(refreshed)
                    if arts:
                        upd["artifacts"] = arts
            if seq >= from_seq:
                yield f"data: {json.dumps(upd, separators=(',', ':'), ensure_ascii=False)}\n\n"
    finally:
        event_bus.unsubscribe(eff_tenant, queue)


async def _subscribe_stream(
    request: Request,
    req: dict[str, Any],
    eff_tenant: str,
    deadline_ms: int,
) -> AsyncIterator[str]:
    arguments = req.get("arguments") or {}
    filter_job = arguments.get("job_id") or arguments.get("jobId")
    norm_filter = _normalize_job_id(str(filter_job))[0] if filter_job else None
    max_events_raw = arguments.get("max_events")
    max_events = int(max_events_raw) if isinstance(max_events_raw, int) and max_events_raw > 0 else None

    resume_token = str(req.get("resumeToken") or req.get("resume_token") or "").strip()
    seq_num = 0
    if resume_token.isdigit():
        seq_num = int(resume_token)

    queue = event_bus.subscribe(eff_tenant)
    emitted = 0
    try:
        redactor = build_redactor()
        # Emit an initial snapshot event of current tenant jobs so subscribers immediately sync.
        jobs = await _db_mod.list_jobs(limit=20, owner_id=eff_tenant)
        seq_num += 1
        init_payload = {
            "event": "snapshot",
            "jobs": [
                {
                    "id": j.id,
                    "status": j.status,
                    "progress": float(j.progress or 0.0),
                    "filename": (
                        wrap_untrusted_envelope(
                            f"{settings.GAP_CONNECTOR_ID}/Subscribe",
                            redactor.redact_text(j.filename),
                        )
                        if settings.GAP_SPOTLIGHT_UNTRUSTED
                        else redactor.redact_text(j.filename)
                    ),
                }
                for j in jobs
                if norm_filter is None or _normalize_job_id(j.id or "")[0] == norm_filter
            ],
        }
        init_ev = {
            "id": f"evt-{seq_num}",
            "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "payload": init_payload,
            "resumeToken": str(seq_num),
        }
        yield f"data: {json.dumps(init_ev, separators=(',', ':'), ensure_ascii=False)}\n\n"
        emitted += 1
        if max_events is not None and emitted >= max_events:
            return

        while True:
            if await request.is_disconnected():
                break
            rem_s = max(0.0, (deadline_ms - int(time.time() * 1000)) / 1000.0)
            if rem_s <= 0:
                yield _sse_deadline_error("Subscribe deadline exceeded")
                return
            try:
                ev = await asyncio.wait_for(queue.get(), timeout=min(rem_s, 1.0))
            except asyncio.TimeoutError:
                continue
            norm_jid = _normalize_job_id(ev.job_id)[0]
            if norm_filter is not None and norm_jid != norm_filter:
                continue
            seq_num += 1
            frame = {
                "id": f"evt-{seq_num}",
                "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "payload": redactor.redact_value(
                    {
                        "event": ev.event_type,
                        "job_id": norm_jid,
                        **ev.data,
                    }
                ),
                "resumeToken": str(seq_num),
            }
            yield f"data: {json.dumps(frame, separators=(',', ':'), ensure_ascii=False)}\n\n"
            emitted += 1
            if max_events is not None and emitted >= max_events:
                return
    finally:
        event_bus.unsubscribe(eff_tenant, queue)


# ---------------------------------------------------------------------------
# Sketch (`NGC-050`) & Explain
# ---------------------------------------------------------------------------


def _decode_sketch_salt(raw_salt: Any) -> bytes:
    if isinstance(raw_salt, bytes):
        if not raw_salt:
            raise NgcError("INVALID_ARGUMENT", "SketchRequest.salt must be non-empty")
        return raw_salt
    if isinstance(raw_salt, list) and all(isinstance(x, int) and 0 <= x <= 255 for x in raw_salt):
        if not raw_salt:
            raise NgcError("INVALID_ARGUMENT", "SketchRequest.salt must be non-empty")
        return bytes(raw_salt)
    if isinstance(raw_salt, str) and raw_salt:
        try:
            decoded = base64.b64decode(raw_salt, validate=True)
            if decoded:
                return decoded
        except Exception:
            pass
        return raw_salt.encode("utf-8")
    raise NgcError("INVALID_ARGUMENT", "SketchRequest.salt is required")


async def _execute_sketch(req: dict[str, Any], tenant_id: str) -> dict[str, Any]:
    eff_tenant = _require_tenant_id(tenant_id)
    operation = str(req.get("operation") or "").strip()
    field_path = str(req.get("fieldPath") or req.get("field_path") or "").strip()
    if not operation or not field_path:
        raise NgcError("INVALID_ARGUMENT", "SketchRequest requires `operation` and `fieldPath`")
    arguments = req.get("arguments") or {}
    if not isinstance(arguments, dict):
        raise NgcError("INVALID_ARGUMENT", "SketchRequest.arguments must be a JSON object")

    raw_sample = req.get("sampleSize") if "sampleSize" in req else req.get("sample_size", DEFAULT_MAX_SKETCH_SAMPLE)
    if isinstance(raw_sample, bool) or not isinstance(raw_sample, int) or raw_sample < 0:
        raise NgcError("INVALID_ARGUMENT", "SketchRequest.sampleSize must be >= 0")
    sample_size = DEFAULT_MAX_SKETCH_SAMPLE if raw_sample == 0 else min(raw_sample, DEFAULT_MAX_SKETCH_SAMPLE)

    raw_bk = req.get("bottomK") if "bottomK" in req else req.get("bottom_k", 1024)
    if isinstance(raw_bk, bool) or not isinstance(raw_bk, int) or raw_bk < 0:
        raise NgcError("INVALID_ARGUMENT", "SketchRequest.bottomK must be >= 0")
    bottom_k = 1024 if raw_bk == 0 else min(raw_bk, 10_000)

    salt = _decode_sketch_salt(req.get("salt"))

    if operation in ("listJobs", "jobs"):
        jobs = await _db_mod.list_jobs(limit=sample_size, owner_id=eff_tenant)
        rows = [_job_to_dict(j) for j in jobs]
    elif operation in ("listGlossaryTerms", "glossary"):
        terms = await _db_mod.get_all_glossary_terms(owner_id=eff_tenant)
        rows = [_glossary_to_dict(t) for t in terms]
    elif operation in ("listJobSegments", "segment_reviews"):
        raw_jid = arguments.get("job_id") or arguments.get("jobId")
        if raw_jid:
            job = await _db_mod.get_job(str(raw_jid))
            if not job:
                raise NgcError("NOT_FOUND", "Job not found")
            if job.owner_id != eff_tenant:
                raise NgcError("PERMISSION_DENIED", "Not authorized to sketch this job")
            full_jid, _ = _normalize_job_id(job.id or str(raw_jid))
            grouped = await _db_mod.batch_get_segments_by_job_ids([full_jid])
            rows = [_segment_to_dict(s) for s in grouped.get(full_jid, [])]
        else:
            owned_ids = sorted(await _fetch_owned_job_ids(eff_tenant))
            grouped = await _db_mod.batch_get_segments_by_job_ids(owned_ids)
            rows = [
                _segment_to_dict(seg)
                for jid in owned_ids
                for seg in grouped.get(jid, [])
            ]
    else:
        raise NgcError("INVALID_ARGUMENT", f"Sketch does not support operation `{operation}`")

    values: list[Any] = []
    for row in rows:
        cur: Any = row
        found = True
        for part in field_path.split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                found = False
                break
        values.append(cur if found else None)

    sketch = compute_bottom_k_sketch(
        values,
        salt,
        bottom_k=bottom_k,
        sample_size=sample_size,
    )
    return sketch.to_dict()


def _execute_explain(req: dict[str, Any], tenant_id: str) -> dict[str, Any]:
    operation = str(req.get("operation") or "").strip()
    if not operation:
        raise NgcError("INVALID_ARGUMENT", "Explain requires QueryRequest.operation")
    arguments = req.get("arguments") or {}
    if not isinstance(arguments, dict):
        raise NgcError("INVALID_ARGUMENT", "Explain arguments must be a JSON object")

    plans: dict[str, str] = {
        "listJobs": "SELECT * FROM jobs WHERE owner_id = $owner_id ORDER BY created_at DESC LIMIT $limit",
        "getJob": "SELECT * FROM type::record($job_id) WHERE owner_id = $owner_id LIMIT 1",
        "listJobSegments": "SELECT * FROM segment_reviews WHERE job_id INSIDE $job_ids ORDER BY index ASC",
        "listGlossaryTerms": "SELECT * FROM glossary WHERE owner_id = $owner_id ORDER BY created_at ASC",
        "listLanguages": "IN_MEMORY(app.languages.list_languages)",
        "listDomains": "IN_MEMORY(app.domains.list_supported_domains)",
        "getBillingStatus": "SELECT * FROM type::record($uid) LIMIT 1",
        "getJobReceipt": "SELECT * FROM execution_receipts WHERE job_id = $job_id AND owner_id = $owner_id ORDER BY created_at DESC LIMIT 1",
        "decideDomain": "SYSTEM1_DECIDE(app.agent.system1.system1_engine, choice=domain)",
        "decideQuality": "SYSTEM1_DECIDE(app.agent.system1.system1_engine, score+noul=quality)",
        "cuaInspectPolicy": "CUA_POLICY(app.config.settings, gap_protocol.cua)",
        "cuaSpotlightTree": "CUA_SPOTLIGHT(gap_protocol.mask_and_spotlight_ax_tree, trust=T2)",
        "engineStatus": "ENGINE_STATUS(app.config.settings, gap_protocol.m21)",
    }
    native_query = plans.get(operation)
    if native_query is None:
        raise NgcError("INVALID_ARGUMENT", f"Unsupported operation for Explain: `{operation}`")
    return {
        "nativeQuery": native_query,
        "details": {
            "operation": operation,
            "parameterized": True,
            "tenantScoped": operation not in ("listLanguages", "listDomains"),
            "tenantId": tenant_id or None,
            "batched": operation == "listJobSegments" and bool(req.get("foreach")),
        },
    }


# ---------------------------------------------------------------------------
# Health & Describe Handlers
# ---------------------------------------------------------------------------


def _build_health_response(request: Request) -> dict[str, Any]:
    """Build NGC-070/072 Health response without leaking model names or hosts."""
    pool = getattr(request.app.state, "worker_pool", None)
    limiter = get_in_flight_limiter(request.app)

    max_workers = max(1, int(getattr(pool, "max_workers", settings.MAX_WORKERS) or 1))
    active_count = max(0, int(getattr(pool, "active_count", 0) or 0))
    queue_size = max(0, int(getattr(pool, "queue_size", 0) or 0))

    total_load = active_count + queue_size
    if total_load == 0 and limiter.available > 0:
        capacity_weight = 1.0
        status = "SERVING"
    else:
        raw_weight = max_workers / (max_workers + total_load)
        if limiter.max_in_flight > 0:
            ngc_ratio = max(0.05, limiter.available / limiter.max_in_flight)
            raw_weight = min(raw_weight, ngc_ratio)
        capacity_weight = round(min(1.0, max(0.05, raw_weight)), 4)
        status = "DEGRADED" if (queue_size > 0 or limiter.available == 0) else "SERVING"

    return {
        "status": status,
        "version": NGC_WIRE_VERSION,
        "gapVersion": GAP_PROTOCOL_VERSION,
        "ngc_version": GAP_PROTOCOL_VERSION,
        "details": {
            "capacityWeight": capacity_weight,
            "activeJobs": active_count,
            "queueDepth": queue_size,
        },
    }


def _build_describe_response(
    req: dict[str, Any],
    *,
    auth_mode: str = "anonymous",
    user: dict[str, Any] | None = None,
    ctx: Any = None,
) -> dict[str, Any]:
    known_hash = str(
        req.get("knownSpecHash") or req.get("known_spec_hash") or ""
    ).strip()

    ops = copy.deepcopy(OPERATIONS_CATALOG)
    cua_browser_on = str(bool(getattr(settings, "GAP_CUA_BROWSER_ENABLED", False))).lower()
    cua_computer_on = str(bool(getattr(settings, "GAP_CUA_COMPUTER_ENABLED", False))).lower()
    for op in ops:
        anns = op.setdefault("annotations", {})
        if anns.get("trustTier") == "T2":
            anns["cuaBrowserEnabled"] = cua_browser_on
            anns["cuaComputerEnabled"] = cua_computer_on

    caller_scope_label = "all"
    effective_scopes = ["read", "translate", "admin"]
    filtered_out = 0
    if auth_mode in ("api_key", "jwt", "override") and user is not None:
        caller_scope = str(user.get("_api_key_scope", "admin"))
        # Strictly derive permissions from server-verified credential scope (no role bypass on read-only keys).
        can_mutate = SCOPE_HIERARCHY.get(caller_scope, 0) >= SCOPE_HIERARCHY["translate"]
        can_cua_read = can_mutate
        kept: list[dict[str, Any]] = []
        for op in ops:
            if not can_mutate and op.get("kind") == "MUTATION":
                filtered_out += 1
                continue
            if not can_cua_read and op.get("annotations", {}).get("trustTier") == "T2":
                filtered_out += 1
                continue
            kept.append(op)
        ops = kept
        caller_scope_label = caller_scope
        effective_scopes = (
            ["read", "translate", "admin"]
            if caller_scope == "admin"
            else (["read", "translate"] if can_mutate else ["read"])
        )

    effective_spec_hash = (
        SPEC_HASH
        if len(ops) == len(OPERATIONS_CATALOG)
        else blake3_hex(
            jcs_dumps(
                {
                    "sdl": INFITRANS_SCHEMA_SDL,
                    "operations": ops,
                    "callerScope": caller_scope_label,
                }
            ).encode("utf-8")
        )
    )
    if known_hash and known_hash == effective_spec_hash:
        return {"notModified": True}

    approval_required_ops = [
        op["name"]
        for op in ops
        if op.get("annotations", {}).get("requiresApproval", "false") != "false"
    ]
    replicas = max(1, int(settings.GAP_CLUSTER_REPLICAS))
    max_in_flight = max(1, int(settings.GAP_MAX_IN_FLIGHT))
    return {
        "notModified": False,
        "description": {
            "connectorId": settings.GAP_CONNECTOR_ID,
            "connectorVersion": "2.4.0",
            "ngcVersion": NGC_WIRE_VERSION,
            "gapVersion": GAP_PROTOCOL_VERSION,
            "ngc_version": GAP_PROTOCOL_VERSION,
            "protocol": "CUSTOM",
            "specHash": effective_spec_hash,
            "transportOrigin": TransportOrigin.HTTP_SERVER.value,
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
            "negativeOnlyFilters": bool(get_ngc_engine_config().idempotency_shield),
            "artifactRefEnvelope": True,
            "costBudgetCap": True,
            "docsAdapter": True,
            "unoBridgeSupported": True,
            "a2aRuntimeProfile": get_ngc_a2a_profile_config().runtime_profile,
            "fleetIntrospectionEnabled": get_ngc_a2a_profile_config().effective_fleet_introspection_enabled(),
            "engine": get_ngc_engine_config().to_dict(),
            "hardwareProfile": detect_hardware_profile().to_dict(),
            "fastPath": {
                "operationCacheEnabled": bool(settings.GAP_OPERATION_CACHE_ENABLED),
                "operationCacheMaxEntries": int(settings.GAP_OPERATION_CACHE_MAX_ENTRIES),
                "preParseResponseCache": bool(settings.GAP_PRE_PARSE_RESPONSE_CACHE),
            },
            "capabilities": get_ngc_describe_capabilities(),
            "limits": {
                "maxBatchSize": 64,
                "maxInFlight": max_in_flight,
                "clusterReplicas": replicas,
                "effectivePerReplicaInFlight": scale_cluster_quota(
                    max_in_flight, replicas
                ),
                "maxPageSize": 256,
                "defaultTimeoutMs": DEFAULT_TIMEOUT_MS,
                "maxResponseBytes": str(16 * 1024 * 1024),
            },
            "schemaSdl": INFITRANS_SCHEMA_SDL,
            "operations": ops,
            "meta": {
                "ngc_version": GAP_PROTOCOL_VERSION,
                "gapVersion": GAP_PROTOCOL_VERSION,
                "gapbFraming": "v1",
                "nodeCategories": [
                    "InfiTransJob",
                    "InfiTransSegment",
                    "InfiTransGlossaryTerm",
                    "InfiTransLanguage",
                    "InfiTransDomain",
                    "InfiTransBillingStatus",
                    "InfiTransReceipt",
                ],
                "edgePredicates": ["has_segment", "has_attempt", "has_receipt"],
                "synopsisHint": "Multilingual translation jobs, segments, glossaries, billing, and receipts",
                "callerView": {
                    "authMode": auth_mode,
                    "scope": caller_scope_label,
                    "filteredOutCount": filtered_out,
                    "approvalRequiredOps": approval_required_ops,
                },
            },
            "auth": {
                "scopes": ["read", "translate", "admin"],
                "effectiveScopes": effective_scopes,
                "needsEndUserDelegation": False,
            },
        },
    }


# ---------------------------------------------------------------------------
# Unified Dispatcher (`/gap/ngc/v1/*`) Enforcing NGC-002 & NGC-094
# ---------------------------------------------------------------------------


@router.api_route(
    "/gap/ngc/v1",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
    include_in_schema=False,
)
async def ngc_base_not_found(request: Request) -> JSONResponse:
    return _ngc_error_response(
        NgcError("NOT_FOUND", "unknown NGC HTTP endpoint"),
        build_redactor(),
        override_status=404,
    )


@router.api_route(
    "/gap/ngc/v1/{rpc_name:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
)
async def ngc_http_dispatch(request: Request, rpc_name: str) -> Any:
    """Dispatch all 11 `/gap/ngc/v1/<Method>` endpoints per NGC-002 & NGC-094."""
    redactor = build_redactor()

    if rpc_name not in NGC_RPC_METHODS:
        return _ngc_error_response(
            NgcError("NOT_FOUND", "unknown NGC HTTP endpoint"),
            redactor,
            override_status=404,
        )

    if request.method != "POST":
        return _ngc_error_response(
            NgcError("INVALID_ARGUMENT", "only POST is supported"),
            redactor,
            override_status=405,
            extra_headers={"Allow": "POST"},
        )

    if not _is_application_json(request):
        return _ngc_error_response(
            NgcError("INVALID_ARGUMENT", "Content-Type must be application/json"),
            redactor,
            override_status=415,
        )

    try:
        body = await _read_bounded_json(request, DEFAULT_MAX_LINE_BYTES)
    except NgcError as exc:
        override = exc.details.get("http_override") if exc.details else None
        clean_exc = NgcError(exc.code, exc.message, retryable=exc.retryable, retry_after_ms=exc.retry_after_ms)
        return _ngc_error_response(
            clean_exc,
            redactor,
            override_status=int(override) if override else None,
        )

    if detect_spoofed_transport_headers(dict(request.headers)):
        return _ngc_error_response(
            NgcError(
                "PERMISSION_DENIED",
                "caller-supplied transport provenance headers are forbidden (OPS-056)",
            ),
            redactor,
            override_status=403,
        )
    request.state.gap_transport_provenance = stamp_transport_origin(
        {}, TransportOrigin.HTTP_SERVER
    )
    try:
        spoofed_ngc_json = detect_spoofed_transport_json_keys(body)
    except ValueError as exc:
        return _ngc_error_response(
            NgcError("INVALID_ARGUMENT", str(exc)),
            redactor,
            override_status=400,
        )
    if spoofed_ngc_json:
        return _ngc_error_response(
            NgcError(
                "PERMISSION_DENIED",
                "caller-supplied transport provenance attributes are forbidden (OPS-056)",
            ),
            redactor,
            override_status=403,
        )

    if not settings.GAP_ENABLED:
        return _ngc_error_response(
            NgcError("UNAVAILABLE", "GAP integration is disabled"),
            redactor,
        )

    # Health bypasses InFlightLimiter (`NGC-070` / `NGC-093 (c)`).
    if rpc_name == "Health":
        try:
            await authenticate_gap_request(request, require_auth=False)
            payload = await asyncio.wait_for(
                asyncio.sleep(0, result=_build_health_response(request)),
                timeout=DEFAULT_HEALTH_TIMEOUT_MS / 1000.0,
            )
            return JSONResponse(content=payload, status_code=200)
        except TimeoutError:
            return _ngc_error_response(
                NgcError("DEADLINE_EXCEEDED", "Health check timed out"),
                redactor,
            )
        except NgcError as exc:
            return _ngc_error_response(exc, redactor)

    limiter = get_in_flight_limiter(request.app)
    try:
        permit = limiter.try_acquire()
    except NgcError as exc:
        return _ngc_error_response(exc, redactor)

    try:
        raw_ctx = body.get("ctx")
        ctx = parse_call_context(
            raw_ctx,
            default_timeout_ms=DEFAULT_TIMEOUT_MS,
            max_hops=max(0, int(settings.GAP_MAX_HOPS)),
            connector_id=settings.GAP_CONNECTOR_ID,
        )
        ctx_principal_id = ctx.principal.id if ctx.principal else ""

        if rpc_name == "Describe":
            auth_mode, _, desc_user = await authenticate_gap_request(
                request,
                ctx.tenant_id,
                ctx_principal_id,
                require_auth=False,
            )
            return JSONResponse(
                content=_build_describe_response(
                    body, auth_mode=auth_mode, user=desc_user, ctx=ctx
                ),
                status_code=200,
            )

        _, tenant_id, user = await authenticate_gap_request(
            request,
            ctx.tenant_id,
            ctx_principal_id,
            require_auth=True,
        )
        timeout_s = max(0.001, ctx.remaining_timeout_s())

        if rpc_name == "Query":
            frames = await asyncio.wait_for(
                _execute_ngc_query(body, ctx, tenant_id, user, redactor),
                timeout=timeout_s,
            )
            held_permit = permit
            permit = None

            async def _ndjson_gen() -> AsyncIterator[bytes]:
                try:
                    for frame in frames:
                        yield (
                            json.dumps(frame, separators=(",", ":"), ensure_ascii=False)
                            + "\n"
                        ).encode("utf-8")
                except Exception as stream_exc:
                    err = sanitize_ngc_error(
                        NgcError("INTERNAL", str(stream_exc) or "query serialization failed"),
                        redactor,
                    )
                    yield (
                        json.dumps({"error": err.to_dict()}, separators=(",", ":"))
                        + "\n"
                    ).encode("utf-8")
                finally:
                    held_permit.release()

            return StreamingResponse(
                _ndjson_gen(),
                media_type="application/x-ndjson",
            )

        if rpc_name == "Mutate":
            res = await asyncio.wait_for(
                _execute_ngc_mutate(request, body, ctx, tenant_id, user),
                timeout=timeout_s,
            )
            if res.get("outcome") != "OUTCOME_DRY_RUN":
                from app.routes.gap_graphql import invalidate_response_cache_for_tenant

                invalidate_response_cache_for_tenant(tenant_id, include_admin=True)
            return JSONResponse(content=res, status_code=200)

        if rpc_name == "StartTask":
            res = await asyncio.wait_for(
                _execute_start_task(request, body, ctx, tenant_id, user),
                timeout=timeout_s,
            )
            from app.routes.gap_graphql import invalidate_response_cache_for_tenant

            invalidate_response_cache_for_tenant(tenant_id, include_admin=True)
            return JSONResponse(content=res, status_code=200)

        if rpc_name == "GetTask":
            res = await asyncio.wait_for(
                _execute_get_task(request, body, tenant_id),
                timeout=timeout_s,
            )
            return JSONResponse(content=res, status_code=200)

        if rpc_name == "CancelTask":
            res = await asyncio.wait_for(
                _execute_cancel_task(request, body, ctx, tenant_id, user),
                timeout=timeout_s,
            )
            from app.routes.gap_graphql import invalidate_response_cache_for_tenant

            invalidate_response_cache_for_tenant(tenant_id, include_admin=True)
            return JSONResponse(content=res, status_code=200)

        if rpc_name == "WatchTask":
            eff_tenant = _require_tenant_id(tenant_id)
            task_id = str(body.get("taskId") or body.get("task_id") or "").strip()
            raw_from_seq = body.get("fromSeq") if "fromSeq" in body else body.get("from_seq", 0)
            try:
                from_seq = int(raw_from_seq or 0)
            except (ValueError, TypeError) as exc:
                raise NgcError("INVALID_ARGUMENT", "fromSeq must be an integer") from exc
            rec, job = await _resolve_task_or_job(request, task_id, eff_tenant)
            held_permit = permit
            permit = None

            async def _watch_gen() -> AsyncIterator[str]:
                try:
                    async for frame in _watch_task_stream(
                        request, rec, job, from_seq, eff_tenant, ctx.effective_deadline_ms
                    ):
                        yield frame
                finally:
                    held_permit.release()

            return StreamingResponse(
                _watch_gen(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        if rpc_name == "Subscribe":
            eff_tenant = _require_tenant_id(tenant_id)
            held_permit = permit
            permit = None

            async def _sub_gen() -> AsyncIterator[str]:
                try:
                    async for frame in _subscribe_stream(
                        request, body, eff_tenant, ctx.effective_deadline_ms
                    ):
                        yield frame
                finally:
                    held_permit.release()

            return StreamingResponse(
                _sub_gen(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        if rpc_name == "Sketch":
            res = await asyncio.wait_for(
                _execute_sketch(body, tenant_id),
                timeout=timeout_s,
            )
            return JSONResponse(content=res, status_code=200)

        if rpc_name == "Explain":
            explain_op = str(body.get("operation") or "").strip()
            if explain_op in ("cuaInspectPolicy", "cuaSpotlightTree", "cuaCompileMacro"):
                _require_cua_read_scope(user)
            res = _execute_explain(body, tenant_id)
            return JSONResponse(content=res, status_code=200)

        raise NgcError("UNIMPLEMENTED", f"Unhandled NGC method: {rpc_name}")

    except TimeoutError:
        return _ngc_error_response(
            NgcError("DEADLINE_EXCEEDED", f"{rpc_name} exceeded deadline"),
            redactor,
        )
    except NgcError as exc:
        return _ngc_error_response(exc, redactor)
    except Exception as exc:
        logger.error("NGC %s internal error: %s", rpc_name, exc, exc_info=True)
        return _ngc_error_response(
            NgcError("INTERNAL", f"{rpc_name} internal error"),
            redactor,
        )
    finally:
        if permit is not None:
            permit.release()
