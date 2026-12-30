"""GAP v2.2.0 (Milestone M22+M23) Facade Routes — AG-UI v1.0 SSE, A2A v1.0 AgentCard, W3C VC v2.0 Receipts.

Exposes:
  - GET  /api/gap/ag-ui/capabilities
  - POST /api/gap/ag-ui (authenticated SSE with compacted events & HITL interrupt/resume)
  - GET  /api/gap/receipts/{job_id}
  - POST /api/gap/receipts/verify
  - GET  /api/gap/status (authenticated)
  - GET  /api/gap/schema.graphql
  - GET  /.well-known/agent-card.json
  - GET  /api/gap/agent-card.json

Strictly ZERO external tool-bridge protocols.
"""

from __future__ import annotations

import json
import logging
import math
import re
import time
import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

import app.database as _db_mod
from app.agent.gap_crypto import (
    base64url_encode,
    ed25519_sign,
    export_ed25519_pubkey_jwk,
    export_ed25519_pubkey_pem,
    inspect_receipt_proofs,
    jcs_dumps,
    load_ed25519_pubkey_jwk,
    load_ed25519_pubkey_pem,
    verify_execution_receipt,
    wrap_untrusted_envelope,
)
from app.agent.gap_protocol import (
    A2aRuntimeProfileConfig,
    AG_UI_PROTOCOL_VERSION,
    GAP_PROTOCOL_VERSION,
    NGC_WIRE_VERSION,
    SUPPORTED_BRANCH_PROTOCOLS_COUNT,
    AgUiEvent,
    NgcError,
    RunAgentInput,
    TransportOrigin,
    build_infitrans_agent_card,
    compact_agui_events,
    detect_hardware_profile,
    detect_spoofed_transport_headers,
    detect_spoofed_transport_json_keys,
    format_agui_sse,
    parse_run_agent_input,
    scale_cluster_quota,
    stamp_transport_origin,
)
from app.config import settings
from app.domains import list_supported_domains
from app.languages import list_languages
from app.routes.gap_ngc import (
    get_ngc_a2a_profile_config,
    get_ngc_describe_capabilities,
    INFITRANS_SCHEMA_SDL,
    get_ngc_engine_config,
    SPEC_HASH,
    _compute_billing_status,
    _glossary_to_dict,
    _job_to_dict,
    _normalize_job_id,
    _require_mutation_scope,
    _segment_to_dict,
    authenticate_gap_request,
    build_redactor,
    get_receipt_signing_keypair,
    issue_and_persist_job_receipt,
    load_ed25519_pubkey_any,
)

logger = logging.getLogger(__name__)
router = APIRouter(tags=["GAP Facade"])

_MAX_AGUI_BODY_BYTES = 512 * 1024
_JOB_ID_IN_TEXT_RE = re.compile(r"\b(jobs:[A-Za-z0-9_-]+|[0-9a-f]{16,32})\b")
_SEG_INDEX_RE = re.compile(r"\bsegment\s+#?(\d+)\b", re.IGNORECASE)
_OP_NAMES: tuple[str, ...] = (
    "approveHighSegments",
    "updateSegment",
    "listJobSegments",
    "verifyReceipt",
    "getJob",
    "listJobs",
    "listGlossaryTerms",
    "listLanguages",
    "listDomains",
    "getBillingStatus",
)


def _maybe_spotlight(text: str, op_label: str) -> str:
    if not settings.GAP_SPOTLIGHT_UNTRUSTED or not text:
        return text
    return wrap_untrusted_envelope(f"{settings.GAP_CONNECTOR_ID}/{op_label}", text)


def _invalidate_cache(tenant_id: str | None) -> None:
    from app.routes.gap_graphql import invalidate_response_cache_for_tenant

    invalidate_response_cache_for_tenant(tenant_id, include_admin=True)


async def _authenticate_facade(
    request: Request,
    *,
    ctx_tenant_id: str = "",
) -> tuple[str, dict[str, Any] | None]:
    if detect_spoofed_transport_headers(request.headers):
        raise HTTPException(
            status_code=403,
            detail="caller-supplied transport provenance headers are forbidden (OPS-056)",
        )
    if hasattr(request, "state"):
        request.state.gap_transport_provenance = stamp_transport_origin(
            {}, TransportOrigin.HTTP_SERVER
        )
    try:
        _, tenant_id, user = await authenticate_gap_request(
            request,
            ctx_tenant_id=ctx_tenant_id,
            require_auth=True,
        )
    except NgcError as exc:
        raise HTTPException(
            status_code=exc.http_status(),
            detail=exc.message,
        ) from exc
    if not tenant_id:
        raise HTTPException(status_code=401, detail="Tenant identity required")
    return tenant_id, user


async def _read_json_body(request: Request, max_bytes: int) -> dict[str, Any]:
    cl_raw = request.headers.get("content-length")
    if cl_raw is not None:
        try:
            if int(cl_raw) > max_bytes:
                raise HTTPException(status_code=413, detail="Request body too large")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid Content-Length") from exc

    buf = bytearray()
    async for chunk in request.stream():
        if len(buf) + len(chunk) > max_bytes:
            raise HTTPException(status_code=413, detail="Request body too large")
        buf.extend(chunk)
    if not buf:
        raise HTTPException(status_code=400, detail="Empty JSON body")
    try:
        data = json.loads(bytes(buf).decode("utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object")
    return data


# ---------------------------------------------------------------------------
# Public Schema, Status & A2A v1.0 AgentCard Endpoints
# ---------------------------------------------------------------------------


@router.get("/api/gap/schema.graphql")
async def get_gap_schema() -> Response:
    """Return canonical InfiTrans branch GraphQL SDL."""
    return Response(
        content=INFITRANS_SCHEMA_SDL,
        media_type="text/plain; charset=utf-8",
    )


@router.get("/api/gap/status")
async def get_gap_status(request: Request) -> dict[str, Any]:
    """Return authenticated GAP connector metadata and public verification keys (no secrets)."""
    await _authenticate_facade(request)
    from app.routes.gap_graphql import get_operation_cache, get_response_cache

    _, pubkey = get_receipt_signing_keypair()
    issuer = settings.GAP_RECEIPT_ISSUER or "did:web:infitrans.local"
    key_id = settings.GAP_RECEIPT_KEY_ID or "infitrans-ed25519-v1"
    replicas = max(1, int(settings.GAP_CLUSTER_REPLICAS))
    max_in_flight = max(1, int(settings.GAP_MAX_IN_FLIGHT))
    transport_modes = [TransportOrigin.HTTP_SERVER.value]
    if settings.GAP_LOCAL_IPC_ENABLED and str(settings.GAP_LOCAL_IPC_SOCKET).strip():
        transport_modes.append(TransportOrigin.LOCAL_UNIX_SOCKET.value)
    response_cache_stats = {
        "enabled": bool(settings.GAP_RESPONSE_CACHE_ENABLED),
        **get_response_cache().stats(),
    }
    return {
        "enabled": settings.GAP_ENABLED,
        "connectorId": settings.GAP_CONNECTOR_ID,
        "gapVersion": GAP_PROTOCOL_VERSION,
        "ngcVersion": NGC_WIRE_VERSION,
        "milestone": "M23",
        "specHash": SPEC_HASH,
        "gapbFraming": "v1",
        "supportedBranchProtocols": SUPPORTED_BRANCH_PROTOCOLS_COUNT,
        "artifactRefEnvelope": True,
        "costBudgetCap": True,
        "docsAdapter": True,
        "unoBridgeSupported": True,
        "a2aRuntimeProfile": get_ngc_a2a_profile_config().to_dict(),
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
        "hardwareProfile": detect_hardware_profile().to_dict(),
        "engine": get_ngc_engine_config().to_dict(),
        "publicKeyPem": export_ed25519_pubkey_pem(pubkey).decode("ascii"),
        "publicKeyJwk": export_ed25519_pubkey_jwk(pubkey, kid=key_id),
        "receiptKeyId": key_id,
        "issuer": issuer,
        "jwksUri": "/.well-known/jwks.json",
        "graphqlEndpoint": "/graphql",
        "transportOrigin": TransportOrigin.HTTP_SERVER.value,
        "transportModes": transport_modes,
        "clusterReplicas": replicas,
        "effectivePerReplicaInFlight": scale_cluster_quota(max_in_flight, replicas),
        "responseCache": response_cache_stats,
        "fastPath": {
            "operationCacheEnabled": bool(settings.GAP_OPERATION_CACHE_ENABLED),
            "operationCacheMaxEntries": int(settings.GAP_OPERATION_CACHE_MAX_ENTRIES),
            "preParseResponseCache": bool(settings.GAP_PRE_PARSE_RESPONSE_CACHE),
            "operationCache": get_operation_cache().stats(),
            "responseCache": response_cache_stats,
        },
        "capabilities": get_ngc_describe_capabilities(),
    }


def _build_signed_agent_card(request: Request) -> dict[str, Any]:
    privkey, _ = get_receipt_signing_keypair()
    issuer = settings.GAP_RECEIPT_ISSUER or "did:web:infitrans.local"
    key_id = settings.GAP_RECEIPT_KEY_ID or "infitrans-ed25519-v1"
    base_url = str(request.base_url).rstrip("/")
    full_kid = f"{issuer}#{key_id}"
    card = build_infitrans_agent_card(
        name=settings.GAP_CONNECTOR_ID or "infitrans",
        version="2.4.0",
        base_url=base_url,
        signing_key=None,
        kid=full_kid,
        jwks_uri=f"{base_url}/.well-known/jwks.json",
        gap_version=GAP_PROTOCOL_VERSION,
        response_cache={
            "enabled": bool(settings.GAP_RESPONSE_CACHE_ENABLED),
            "operationCacheEnabled": bool(settings.GAP_OPERATION_CACHE_ENABLED),
            "preParseResponseCache": bool(settings.GAP_PRE_PARSE_RESPONSE_CACHE),
            "gapbFraming": "v1",
        },
    )
    caps = card.setdefault("capabilities", {})
    a2a_prof: A2aRuntimeProfileConfig = get_ngc_a2a_profile_config()
    ext_uris = a2a_prof.agent_card_extension_uris()
    caps["s1DecisionV2"] = True
    caps["noulTwoKeyCriteria"] = True
    caps["s1Providers"] = ["gemini_decisions", "jev_lts", "laya_serve"]
    caps["supportedBranchProtocols"] = SUPPORTED_BRANCH_PROTOCOLS_COUNT
    caps["artifactRefEnvelope"] = True
    caps["costBudgetCap"] = True
    caps["docsAdapter"] = True
    caps["unoBridgeSupported"] = True
    caps["a2aRuntimeProfile"] = a2a_prof.runtime_profile
    caps["fleetIntrospectionEnabled"] = a2a_prof.effective_fleet_introspection_enabled()
    caps["extensions"] = [
        {"uri": u, "required": False} for u in ext_uris
    ]
    caps["cuaSemanticFirst"] = True
    caps["cuaProtocols"] = ["browser", "computer"]
    caps["cuaModelContext"] = True
    caps["cuaExecutionTierPriority"] = True
    caps["cuaResponseCacheExcluded"] = True
    caps["approvalProofV2"] = True
    caps["zeroUnsafeGateway"] = True
    caps["adaptiveEngine"] = True
    caps["negativeOnlyFilters"] = bool(get_ngc_engine_config().idempotency_shield)
    caps["primarySyntax"] = "graphql"
    caps["arbitraryGraphqlOverAgUi"] = True
    caps["multiApprovalQueue"] = True
    caps["describeCallerScoped"] = True
    caps["endpoints"] = {
        "graphql": "/graphql",
        "graphqlStream": "/graphql/stream",
        "ngc": "/gap/ngc/v1",
        "a2a": "/a2a",
        "agUi": "/ag-ui",
        "jwks": "/.well-known/jwks.json",
    }
    caps["hardwareProfile"] = detect_hardware_profile().to_dict()
    caps["engine"] = get_ngc_engine_config().to_dict()
    protected_hdr = {"alg": "EdDSA", "kid": full_kid}
    protected = base64url_encode(jcs_dumps(protected_hdr).encode("utf-8"))
    payload_b64 = base64url_encode(jcs_dumps(card).encode("utf-8"))
    signing_input = f"{protected}.{payload_b64}".encode("ascii")
    sig = ed25519_sign(privkey, signing_input)
    card["signatures"] = [
        {"protected": protected, "signature": base64url_encode(sig)}
    ]
    return card


@router.get("/.well-known/agent-card.json")
async def well_known_agent_card(request: Request) -> JSONResponse:
    """Serve deterministic, JWS-signed A2A v1.0 AgentCard (`CMP-020`)."""
    return JSONResponse(content=_build_signed_agent_card(request))


@router.get("/api/gap/agent-card.json")
async def api_gap_agent_card(request: Request) -> JSONResponse:
    """Serve deterministic, JWS-signed A2A v1.0 AgentCard under `/api/gap` (`CMP-020`)."""
    return JSONResponse(content=_build_signed_agent_card(request))


# ---------------------------------------------------------------------------
# W3C VC v2.0 Execution Receipts (`/api/gap/receipts/*`)
# ---------------------------------------------------------------------------


@router.get("/api/gap/receipts/{job_id}")
async def get_job_receipt(request: Request, job_id: str) -> JSONResponse:
    """Return tenant-owned W3C VC v2.0 `GapExecutionReceipt`, signing lazily if completed."""
    tenant_id, _ = await _authenticate_facade(request)
    job = await _db_mod.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.owner_id != tenant_id:
        raise HTTPException(
            status_code=403, detail="Not authorized to view receipt for this job"
        )

    full_jid, _ = _normalize_job_id(job.id or job_id)
    existing = await _db_mod.get_execution_receipt(full_jid, owner_id=tenant_id)
    if isinstance(existing, dict) and isinstance(existing.get("receipt"), dict):
        return JSONResponse(content=existing["receipt"])

    if (job.status or "").lower() != "completed":
        raise HTTPException(
            status_code=409,
            detail=f"Execution receipt unavailable until job completes (status: {job.status})",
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
    return JSONResponse(content=receipt)


@router.post("/api/gap/receipts/verify")
async def verify_receipt_endpoint(request: Request) -> JSONResponse:
    """Verify a W3C VC v2.0 `GapExecutionReceipt` against supplied or server Ed25519 key."""
    await _authenticate_facade(request)
    body = await _read_json_body(request, _MAX_AGUI_BODY_BYTES)

    if "@context" in body and "credentialSubject" in body and "receipt" not in body:
        receipt_obj: Any = body
        pubkey_pem = None
        pubkey_jwk = None
        pubkey_any = None
        expected_spec_hash = None
        expected_policy_version = None
        anchor = None
        require_anchor = False
    else:
        receipt_obj = body.get("receipt")
        if receipt_obj is None:
            raise HTTPException(status_code=400, detail="`receipt` is required")
        pubkey_pem = body.get("pubkey_pem") or body.get("pubkeyPem")
        pubkey_jwk = body.get("pubkey_jwk") or body.get("pubkeyJwk")
        pubkey_any = body.get("pubkey")
        expected_spec_hash = body.get("expected_spec_hash") or body.get("expectedSpecHash")
        expected_policy_version = body.get("expected_policy_version") or body.get("expectedPolicyVersion")
        anchor = body.get("anchor")
        require_anchor = bool(body.get("require_anchor") or body.get("requireAnchor", False))

    try:
        if pubkey_pem:
            pubkey_bytes = load_ed25519_pubkey_pem(pubkey_pem)
        elif pubkey_jwk:
            pubkey_bytes = load_ed25519_pubkey_jwk(pubkey_jwk)
        elif pubkey_any:
            pubkey_bytes = load_ed25519_pubkey_any(pubkey_any, allow_file_path=False)
        else:
            _, pubkey_bytes = get_receipt_signing_keypair()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid public key: {exc}") from exc

    try:
        res = verify_execution_receipt(
            receipt_obj,
            pubkey_bytes,
            expected_spec_hash=expected_spec_hash,
            expected_policy_version=expected_policy_version,
            anchor=anchor,
            require_anchor=require_anchor,
            allow_unverified_pqc=False,
        )
        payload = res.to_dict()
        proof_meta = inspect_receipt_proofs(receipt_obj)
    except (ValueError, TypeError) as exc:
        proof_meta = inspect_receipt_proofs(receipt_obj)
        payload = {
            "valid": False,
            "error": str(exc),
            "pqc_present": bool(proof_meta.get("pqc_present")),
            "pqc_verified": False,
        }
    payload.setdefault("proof_suites", proof_meta["proof_suites"])
    if not payload.get("proof_suites"):
        payload["proof_suites"] = proof_meta["proof_suites"]
    payload["pqc_present"] = bool(payload.get("pqc_present") or proof_meta["pqc_present"])
    payload["classical_present"] = proof_meta["classical_present"]
    payload["is_hybrid"] = proof_meta["is_hybrid"]
    return JSONResponse(content=payload)


# ---------------------------------------------------------------------------
# AG-UI v1.0 Capabilities & SSE Endpoint (`CMP-025`..`CMP-028`)
# ---------------------------------------------------------------------------


@router.get("/ag-ui/capabilities")
@router.get("/api/gap/ag-ui/capabilities")
async def ag_ui_capabilities() -> dict[str, Any]:
    """Advertise AG-UI v1.0 capabilities (`CMP-025`)."""
    return {
        "protocol": "ag-ui",
        "version": AG_UI_PROTOCOL_VERSION,
        "gapVersion": GAP_PROTOCOL_VERSION,
        "milestone": "M23",
        "gapbFraming": "v1",
        "supportedBranchProtocols": SUPPORTED_BRANCH_PROTOCOLS_COUNT,
        "artifactRefEnvelope": True,
        "costBudgetCap": True,
        "docsAdapter": True,
        "unoBridgeSupported": True,
        "a2aRuntimeProfile": get_ngc_a2a_profile_config().runtime_profile,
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
        "hardwareProfile": detect_hardware_profile().to_dict(),
        "engine": get_ngc_engine_config().to_dict(),
        "fastPath": {
            "operationCacheEnabled": bool(settings.GAP_OPERATION_CACHE_ENABLED),
            "operationCacheMaxEntries": int(settings.GAP_OPERATION_CACHE_MAX_ENTRIES),
            "preParseResponseCache": bool(settings.GAP_PRE_PARSE_RESPONSE_CACHE),
        },
        "mountPath": "/ag-ui",
        "aliases": ["/ag-ui", "/api/gap/ag-ui"],
        "transport": "sse",
        "interrupts": True,
        "multiInterruptResume": True,
        "arbitraryGraphql": True,
        "streamCompaction": True,
        "spotlighting": settings.GAP_SPOTLIGHT_UNTRUSTED,
        "supportedEvents": [
            "RUN_STARTED",
            "STEP_STARTED",
            "TOOL_CALL_START",
            "TOOL_CALL_ARGS",
            "TOOL_CALL_END",
            "TOOL_CALL_RESULT",
            "STATE_SNAPSHOT",
            "STATE_DELTA",
            "TEXT_MESSAGE_START",
            "TEXT_MESSAGE_CONTENT",
            "TEXT_MESSAGE_END",
            "STEP_FINISHED",
            "RUN_FINISHED",
            "RUN_ERROR",
        ],
        "supportedIntents": [
            "listJobs",
            "getJob",
            "listJobSegments",
            "approveHighSegments",
            "updateSegment",
            "verifyReceipt",
        ],
        "protocolAxes": [
            f"GraphQL Native {GAP_PROTOCOL_VERSION}",
            "NGC gap/0.1",
            "A2A 1.0",
            "AG-UI 1.0",
        ],
    }


_AGUI_QUERY_OPS: frozenset[str] = frozenset(
    {
        "listJobs",
        "getJob",
        "listJobSegments",
        "verifyReceipt",
        "listGlossaryTerms",
        "listLanguages",
        "listDomains",
        "getBillingStatus",
    }
)
_AGUI_MUTATION_OPS: frozenset[str] = frozenset(
    {"approveHighSegments", "updateSegment"}
)


def _resolve_agui_operation(inp: RunAgentInput) -> tuple[str, dict[str, Any]]:
    props = inp.forwarded_props if isinstance(inp.forwarded_props, dict) else {}
    state_dict = inp.state if isinstance(inp.state, dict) else {}

    gapql_req = inp.extract_gapql()
    if gapql_req is not None:
        gql_payload: dict[str, Any] = {
            "variables": dict(gapql_req.get("variables") or {}),
        }
        raw_q = gapql_req.get("query")
        if isinstance(raw_q, str) and raw_q.strip():
            gql_payload["query"] = raw_q
        if gapql_req.get("operationName"):
            gql_payload["operationName"] = gapql_req["operationName"]
        raw_ext = gapql_req.get("extensions")
        if isinstance(raw_ext, dict) and raw_ext:
            gql_payload["extensions"] = dict(raw_ext)

        # Forward hash-only or extended (APQ) payloads straight to execute_graphql_payload
        if "query" not in gql_payload or gql_payload.get("extensions"):
            return "__graphql__", gql_payload

        from app.routes.gap_graphql import _FieldNode, _GraphQLParser, _resolve_args

        try:
            doc = _GraphQLParser(gql_payload["query"]).parse()
        except Exception:
            return "__graphql__", gql_payload

        if len(doc.operations) != 1 or doc.fragments:
            return "__graphql__", gql_payload
        op_def = doc.operations[0]
        if op_def.op_type == "subscription":
            return "__graphql__", gql_payload
        req_op_name = gql_payload.get("operationName")
        if req_op_name and req_op_name != op_def.name:
            return "__graphql__", gql_payload
        if len(op_def.selections) != 1 or not isinstance(op_def.selections[0], _FieldNode):
            return "__graphql__", gql_payload

        rf = op_def.selections[0]
        if rf.name not in _OP_NAMES or getattr(rf, "directives", None):
            return "__graphql__", gql_payload
        if rf.name in _AGUI_QUERY_OPS and op_def.op_type != "query":
            return "__graphql__", gql_payload
        if rf.name in _AGUI_MUTATION_OPS and op_def.op_type != "mutation":
            return "__graphql__", gql_payload

        effective_vars = {
            **dict(getattr(op_def, "var_defaults", None) or {}),
            **gql_payload["variables"],
        }
        resolved_args = _resolve_args(rf.args, effective_vars)
        if rf.name == "verifyReceipt" and "receipt" in resolved_args:
            return "__graphql__", gql_payload
        if rf.name == "updateSegment" and (
            "translated" in resolved_args
            or "segmentIndex" in resolved_args
            or "status" in resolved_args
        ):
            return "__graphql__", gql_payload
        if rf.name in (
            "getJob",
            "listJobSegments",
            "approveHighSegments",
            "updateSegment",
            "verifyReceipt",
        ):
            if "job_id" not in resolved_args:
                if "jobId" in resolved_args:
                    resolved_args["job_id"] = resolved_args["jobId"]
                elif "id" in resolved_args:
                    resolved_args["job_id"] = resolved_args["id"]
        return rf.name, resolved_args

    explicit_intent = props.get("intent")
    intent_text = (
        str(explicit_intent).strip()
        if isinstance(explicit_intent, str) and explicit_intent.strip()
        else (inp.extract_user_intent() or "")
    )
    args: dict[str, Any] = {}
    for k in ("job_id", "jobId", "index", "edited", "threshold", "filter_status", "status", "limit"):
        if k in props:
            args[k] = props[k]
        elif k in state_dict:
            args[k] = state_dict[k]
    if "jobId" in args and "job_id" not in args:
        args["job_id"] = args["jobId"]

    if "job_id" not in args and intent_text:
        m_jid = _JOB_ID_IN_TEXT_RE.search(intent_text)
        if m_jid:
            args["job_id"] = m_jid.group(1)
    if "index" not in args and intent_text:
        m_idx = _SEG_INDEX_RE.search(intent_text)
        if m_idx:
            args["index"] = int(m_idx.group(1))
    if "edited" not in args and intent_text:
        m_ed = re.search(r'"([^"]+)"', intent_text)
        if m_ed:
            args["edited"] = m_ed.group(1)

    low = intent_text.lower()
    if intent_text in _OP_NAMES:
        return intent_text, args
    if "receipt" in low and ("verify" in low or "check" in low):
        return "verifyReceipt", args
    if "approve" in low and ("segment" in low or "high" in low or "job_id" in args):
        return "approveHighSegments", args
    if ("update" in low or "edit" in low) and "segment" in low:
        return "updateSegment", args
    if "segment" in low or "review" in low:
        return "listJobSegments", args
    if "glossary" in low:
        return "listGlossaryTerms", args
    if "language" in low:
        return "listLanguages", args
    if "domain" in low:
        return "listDomains", args
    if "billing" in low or "plan" in low or "quota" in low:
        return "getBillingStatus", args
    if "job_id" in args and "list" not in low:
        return "getJob", args
    return "listJobs", args


def _emit_tool_roundtrip(
    events: list[AgUiEvent],
    *,
    tool_name: str,
    args: dict[str, Any],
    result_obj: Any,
    msg_id: str,
    now_ms: int,
) -> None:
    tc_id = f"tc_{uuid.uuid4().hex[:12]}"
    args_json = json.dumps(args, separators=(",", ":"), ensure_ascii=False)
    mid = len(args_json) // 2
    events.append(AgUiEvent.tool_call_start(tc_id, tool_name, message_id=msg_id, timestamp=now_ms))
    if args_json:
        events.append(AgUiEvent.tool_call_args(tc_id, args_json[:mid] or args_json, timestamp=now_ms))
        if mid > 0 and args_json[mid:]:
            events.append(AgUiEvent.tool_call_args(tc_id, args_json[mid:], timestamp=now_ms))
    events.append(AgUiEvent.tool_call_end(tc_id, timestamp=now_ms))
    result_json = json.dumps(result_obj, separators=(",", ":"), ensure_ascii=False)
    events.append(AgUiEvent.tool_call_result(msg_id, tc_id, result_json, timestamp=now_ms))


def _emit_text_message(
    events: list[AgUiEvent],
    msg_id: str,
    text: str,
    now_ms: int,
) -> None:
    events.append(AgUiEvent.text_message_start(msg_id, "assistant", timestamp=now_ms))
    mid = max(1, len(text) // 2)
    events.append(AgUiEvent.text_message_content(msg_id, text[:mid], timestamp=now_ms))
    if text[mid:]:
        events.append(AgUiEvent.text_message_content(msg_id, text[mid:], timestamp=now_ms))
    events.append(AgUiEvent.text_message_end(msg_id, timestamp=now_ms))


def _extract_resume_job_id(item_payload: Any, inp: RunAgentInput, interrupt_id: str) -> str:
    if isinstance(item_payload, dict):
        jid = item_payload.get("job_id") or item_payload.get("jobId")
        if isinstance(jid, str) and jid.strip():
            return jid.strip()
    if isinstance(inp.forwarded_props, dict):
        jid = inp.forwarded_props.get("job_id") or inp.forwarded_props.get("jobId")
        if isinstance(jid, str) and jid.strip():
            return jid.strip()
    if isinstance(inp.state, dict):
        jid = inp.state.get("job_id") or inp.state.get("jobId")
        if isinstance(jid, str) and jid.strip():
            return jid.strip()
    if interrupt_id.startswith("seg_review:"):
        clean = interrupt_id.split(":", 1)[1].strip()
        if clean:
            return f"jobs:{clean}"
    return ""


def _enforce_agui_mutation_scope(user: dict[str, Any] | None) -> None:
    try:
        _require_mutation_scope(user)
    except NgcError as exc:
        raise NgcError(
            "PERMISSION_DENIED",
            exc.message,
            details={"agui_code": "GAP_FORBIDDEN"},
        ) from exc


def _parse_valid_threshold(raw: Any) -> float:
    if isinstance(raw, bool) or raw is None:
        raise ValueError("threshold must be a number between 0.0 and 1.0")
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid threshold: {raw!r}") from exc
    if math.isnan(val) or math.isinf(val) or not (0.0 <= val <= 1.0):
        raise ValueError("threshold must be between 0.0 and 1.0")
    return val


def _parse_valid_index(raw: Any) -> int:
    if isinstance(raw, bool) or raw is None:
        raise ValueError("index must be a non-negative integer")
    if isinstance(raw, float) and not raw.is_integer():
        raise ValueError("index must be an integer")
    try:
        idx = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid segment index: {raw!r}") from exc
    if idx < 0:
        raise ValueError("index must be non-negative")
    return idx


@router.post("/ag-ui")
@router.post("/api/gap/ag-ui")
async def ag_ui_run(request: Request) -> StreamingResponse:
    """Execute authenticated AG-UI v1.0 run streaming compacted SSE (`CMP-025`..`CMP-028`)."""
    tenant_id, user = await _authenticate_facade(request)
    body = await _read_json_body(request, _MAX_AGUI_BODY_BYTES)
    try:
        spoofed_keys = detect_spoofed_transport_json_keys(body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if spoofed_keys:
        raise HTTPException(
            status_code=403,
            detail="caller-supplied transport provenance attributes are forbidden (OPS-056)",
        )
    redactor = build_redactor()

    try:
        inp = parse_run_agent_input(body)
    except NgcError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc

    thread_id = inp.thread_id
    run_id = inp.run_id or str(uuid.uuid4())
    msg_id = f"msg_{run_id}"
    now_ms = int(time.time() * 1000)

    events: list[AgUiEvent] = []
    start_ev = AgUiEvent.run_started(
        thread_id, run_id, parent_run_id=inp.parent_run_id, timestamp=now_ms
    )
    start_ev.metadata = {"tenant": tenant_id, "protocol": "ag-ui/1.0"}
    events.append(start_ev)

    step_name = "infitrans.run"
    step_started = False

    try:
        # ── 1. Handle HITL Interrupt Resume (`CMP-027`) — process ALL entries ──
        if inp.resume:
            step_name = "infitrans.segment_review_resume"
            events.append(AgUiEvent.step_started(step_name, timestamp=now_ms))
            step_started = True

            normalized_items: list[tuple[Any, str]] = []
            has_approve = False
            for r_item in inp.resume:
                st_low = (r_item.status or "").strip().lower()
                if st_low in ("approve", "approved"):
                    normalized_items.append((r_item, "approved"))
                    has_approve = True
                elif st_low in ("deny", "denied"):
                    normalized_items.append((r_item, "denied"))
                else:
                    raise NgcError(
                        "INVALID_ARGUMENT",
                        f"Unsupported resume status: {r_item.status}",
                        details={"agui_code": "GAP_VALIDATION_ERROR"},
                    )

            if has_approve:
                _enforce_agui_mutation_scope(user)

            # Phase 1: pre-validate & authorize EVERY resume item before mutating DB or emitting TOOL_CALL_*
            planned: list[tuple[str, Any, str | None, dict[str, Any] | None, Any]] = []
            for r_item, norm_status in normalized_items:
                if norm_status == "denied":
                    planned.append(("denied", r_item, None, None, None))
                    continue

                target_jid = _extract_resume_job_id(
                    r_item.payload, inp, r_item.interrupt_id
                )
                if not target_jid:
                    raise NgcError(
                        "INVALID_ARGUMENT",
                        "Resume payload missing job_id for segment review approval",
                        details={"agui_code": "GAP_VALIDATION_ERROR"},
                    )
                job = await _db_mod.get_job(target_jid)
                if not job or job.owner_id != tenant_id:
                    raise NgcError(
                        "PERMISSION_DENIED" if job else "NOT_FOUND",
                        "Job not found or not authorized for caller",
                        details={
                            "agui_code": "GAP_FORBIDDEN" if job else "GAP_NOT_FOUND"
                        },
                    )

                full_jid, _ = _normalize_job_id(job.id or target_jid)
                payload = r_item.payload if isinstance(r_item.payload, dict) else {}
                if "index" in payload and "edited" in payload:
                    seg_idx = _parse_valid_index(payload["index"])
                    if not isinstance(payload["edited"], str):
                        raise ValueError("edited text must be a string")
                    planned.append(
                        ("updateSegment", r_item, full_jid, payload, (seg_idx, payload["edited"]))
                    )
                else:
                    thresh = (
                        _parse_valid_threshold(payload["threshold"])
                        if "threshold" in payload
                        else 0.85
                    )
                    planned.append(("approveHighSegments", r_item, full_jid, payload, thresh))

            # Phase 2: execute validated mutations with guaranteed cache invalidation in finally
            resolutions: list[dict[str, Any]] = []
            mutated_any = False
            single_action_res: dict[str, Any] | None = None
            single_tool_name = ""
            single_full_jid = ""

            try:
                for kind, r_item, full_jid, payload, exec_arg in planned:
                    if kind == "denied":
                        resolutions.append(
                            {
                                "interruptId": r_item.interrupt_id,
                                "status": "denied",
                                "executed": False,
                            }
                        )
                        continue
                    assert full_jid is not None and payload is not None
                    if kind == "updateSegment":
                        seg_idx, edited_txt = exec_arg
                        seg = await _db_mod.update_segment(full_jid, seg_idx, edited_txt)
                        mutated_any = True
                        action_res: dict[str, Any] = {
                            "job_id": full_jid,
                            "updated": seg is not None,
                            "segment": (
                                _segment_to_dict(seg, redactor=redactor) if seg else None
                            ),
                        }
                        tool_name = "updateSegment"
                    else:
                        thresh = exec_arg
                        approved_count = await _db_mod.approve_high_segments(
                            full_jid, threshold=thresh
                        )
                        mutated_any = True
                        action_res = {
                            "job_id": full_jid,
                            "approved": approved_count,
                            "threshold": thresh,
                        }
                        tool_name = "approveHighSegments"

                    _emit_tool_roundtrip(
                        events,
                        tool_name=tool_name,
                        args={"job_id": full_jid, **payload},
                        result_obj=action_res,
                        msg_id=msg_id,
                        now_ms=now_ms,
                    )
                    resolutions.append(
                        {
                            "interruptId": r_item.interrupt_id,
                            "status": "approved",
                            "executed": True,
                            "tool": tool_name,
                            **action_res,
                        }
                    )
                    single_action_res = action_res
                    single_tool_name = tool_name
                    single_full_jid = full_jid
            finally:
                if mutated_any:
                    _invalidate_cache(tenant_id)

            if len(resolutions) == 1:
                only = resolutions[0]
                if only["status"] == "denied":
                    events.append(
                        AgUiEvent.state_snapshot(
                            {
                                "resumedInterruptId": only["interruptId"],
                                "decision": "pending",
                                "executed": False,
                            },
                            timestamp=now_ms,
                        )
                    )
                    events.append(
                        AgUiEvent.state_delta(
                            [
                                {
                                    "op": "replace",
                                    "path": "/decision",
                                    "value": "denied",
                                }
                            ],
                            timestamp=now_ms,
                        )
                    )
                    _emit_text_message(
                        events,
                        msg_id,
                        f"Interrupt {only['interruptId']} denied; no segment modifications were applied.",
                        now_ms,
                    )
                    events.append(AgUiEvent.step_finished(step_name, timestamp=now_ms))
                    step_started = False
                    events.append(
                        AgUiEvent.run_finished(
                            thread_id,
                            run_id,
                            outcome={"type": "success"},
                            result={
                                "status": "denied",
                                "interruptId": only["interruptId"],
                                "executed": False,
                                "resolutions": resolutions,
                            },
                            timestamp=now_ms,
                        )
                    )
                else:
                    events.append(
                        AgUiEvent.state_snapshot(
                            {
                                "job_id": single_full_jid,
                                "resumedInterruptId": only["interruptId"],
                                "decision": "pending",
                                "pendingCount": 1,
                            },
                            timestamp=now_ms,
                        )
                    )
                    events.append(
                        AgUiEvent.state_delta(
                            [
                                {
                                    "op": "replace",
                                    "path": "/decision",
                                    "value": "approved",
                                },
                                {
                                    "op": "replace",
                                    "path": "/pendingCount",
                                    "value": 0,
                                },
                            ],
                            timestamp=now_ms,
                        )
                    )
                    _emit_text_message(
                        events,
                        msg_id,
                        f"Resumed {only['interruptId']} and applied {single_tool_name} on {single_full_jid}.",
                        now_ms,
                    )
                    events.append(AgUiEvent.step_finished(step_name, timestamp=now_ms))
                    step_started = False
                    events.append(
                        AgUiEvent.run_finished(
                            thread_id,
                            run_id,
                            outcome={"type": "success"},
                            result={
                                **(single_action_res or {}),
                                "resolutions": resolutions,
                            },
                            timestamp=now_ms,
                        )
                    )
            else:
                approved_cnt = sum(1 for r in resolutions if r["status"] == "approved")
                denied_cnt = sum(1 for r in resolutions if r["status"] == "denied")
                overall = (
                    "approved"
                    if denied_cnt == 0
                    else ("denied" if approved_cnt == 0 else "partial")
                )
                events.append(
                    AgUiEvent.state_snapshot(
                        {
                            "totalResumes": len(resolutions),
                            "pendingCount": len(resolutions),
                            "decision": "pending",
                            "resolutions": [],
                        },
                        timestamp=now_ms,
                    )
                )
                events.append(
                    AgUiEvent.state_delta(
                        [
                            {"op": "replace", "path": "/decision", "value": overall},
                            {"op": "replace", "path": "/pendingCount", "value": 0},
                            {
                                "op": "replace",
                                "path": "/resolutions",
                                "value": resolutions,
                            },
                        ],
                        timestamp=now_ms,
                    )
                )
                _emit_text_message(
                    events,
                    msg_id,
                    f"Processed {len(resolutions)} interrupts ({approved_cnt} approved, {denied_cnt} denied).",
                    now_ms,
                )
                events.append(AgUiEvent.step_finished(step_name, timestamp=now_ms))
                step_started = False
                events.append(
                    AgUiEvent.run_finished(
                        thread_id,
                        run_id,
                        outcome={"type": "success"},
                        result={
                            "status": overall,
                            "total": len(resolutions),
                            "approvedCount": approved_cnt,
                            "deniedCount": denied_cnt,
                            "resolutions": resolutions,
                        },
                        timestamp=now_ms,
                    )
                )

        # ── 2. Normal GAP-QL or Natural-Intent Execution ──
        else:
            op_name, args = _resolve_agui_operation(inp)
            step_name = f"infitrans.{op_name}"
            events.append(AgUiEvent.step_started(step_name, timestamp=now_ms))
            step_started = True

            if op_name == "__graphql__":
                from app.routes.gap_graphql import execute_graphql_payload

                gql_body, gql_status = await execute_graphql_payload(
                    args,
                    request=request,
                    user=user,
                    auth_err=None,
                )
                if gql_status >= 400 or gql_body.get("errors"):
                    first_err = (gql_body.get("errors") or [{}])[0]
                    err_msg = (
                        str(first_err.get("message") or "GraphQL execution failed")
                        if isinstance(first_err, dict)
                        else "GraphQL execution failed"
                    )
                    err_ext = (
                        first_err.get("extensions")
                        if isinstance(first_err, dict) and isinstance(first_err.get("extensions"), dict)
                        else {}
                    )
                    ext_code = str(err_ext.get("code") or "")
                    if gql_status in (401, 403) or ext_code in (
                        "GAP_FORBIDDEN",
                        "PERMISSION_DENIED",
                        "UNAUTHENTICATED",
                    ):
                        agui_code = "GAP_FORBIDDEN"
                        ngc_code = "PERMISSION_DENIED"
                    elif (
                        gql_status in (400, 422)
                        or "Unknown" in err_msg
                        or "validation" in err_msg.lower()
                        or "syntax" in err_msg.lower()
                    ):
                        agui_code = "INVALID_ARGUMENT"
                        ngc_code = "INVALID_ARGUMENT"
                    else:
                        agui_code = ext_code or "GAP_INTERNAL"
                        ngc_code = "INTERNAL"
                    raise NgcError(
                        ngc_code,
                        err_msg,
                        details={"agui_code": agui_code},
                    )

                tool_label = str(args.get("operationName") or "graphql")
                gql_data = gql_body.get("data")
                _emit_tool_roundtrip(
                    events,
                    tool_name=tool_label,
                    args={
                        "query": args.get("query", ""),
                        "variables": args.get("variables") or {},
                    },
                    result_obj=gql_data,
                    msg_id=msg_id,
                    now_ms=now_ms,
                )
                events.append(
                    AgUiEvent.state_snapshot(
                        {"operation": tool_label, "data": gql_data},
                        timestamp=now_ms,
                    )
                )
                _emit_text_message(
                    events,
                    msg_id,
                    f"Executed GraphQL operation {tool_label} successfully.",
                    now_ms,
                )
                events.append(AgUiEvent.step_finished(step_name, timestamp=now_ms))
                step_started = False
                events.append(
                    AgUiEvent.run_finished(
                        thread_id,
                        run_id,
                        outcome={"type": "success"},
                        result=gql_data,
                        timestamp=now_ms,
                    )
                )

            elif op_name == "listJobs":
                jobs = await _db_mod.list_jobs(
                    limit=int(args.get("limit") or 20),
                    owner_id=tenant_id,
                    status=args.get("status"),
                )
                job_rows = [
                    {**_job_to_dict(j, redactor=redactor), "filename": _maybe_spotlight(j.filename, op_name)}
                    for j in jobs
                ]
                _emit_tool_roundtrip(
                    events,
                    tool_name="listJobs",
                    args=args,
                    result_obj={"jobs": job_rows, "count": len(job_rows)},
                    msg_id=msg_id,
                    now_ms=now_ms,
                )
                events.append(
                    AgUiEvent.state_snapshot(
                        {"operation": "listJobs", "jobCount": len(job_rows), "jobs": job_rows},
                        timestamp=now_ms,
                    )
                )
                _emit_text_message(
                    events, msg_id, f"Found {len(job_rows)} job(s) for tenant.", now_ms
                )
                events.append(AgUiEvent.step_finished(step_name, timestamp=now_ms))
                step_started = False
                events.append(
                    AgUiEvent.run_finished(
                        thread_id,
                        run_id,
                        outcome={"type": "success"},
                        result={"jobs": job_rows},
                        timestamp=now_ms,
                    )
                )

            elif op_name in ("getJob", "listJobSegments"):
                raw_props = inp.forwarded_props if isinstance(inp.forwarded_props, dict) else {}
                raw_job_ids = raw_props.get("job_ids")
                if isinstance(raw_job_ids, list) and raw_job_ids:
                    multi_ids = [
                        str(x).strip() for x in raw_job_ids[:20] if str(x).strip()
                    ]
                    if not multi_ids:
                        raise NgcError("INVALID_ARGUMENT", f"{op_name} requires non-empty job_ids")
                    multi_interrupts: list[dict[str, Any]] = []
                    multi_jobs: list[dict[str, Any]] = []
                    total_pending = 0
                    for rjid in multi_ids:
                        mjob = await _db_mod.get_job(rjid)
                        if not mjob:
                            raise NgcError("NOT_FOUND", f"Job not found: {rjid}")
                        if mjob.owner_id != tenant_id:
                            raise NgcError("PERMISSION_DENIED", f"Not authorized to access job: {rjid}")
                        mfjid, mclean = _normalize_job_id(mjob.id or rjid)
                        msegs = await _db_mod.get_segments(
                            mfjid, filter_status=args.get("filter_status")
                        )
                        mpend = [s for s in msegs if s.status == "pending"]
                        total_pending += len(mpend)
                        mseg_dicts = [
                            {
                                **_segment_to_dict(s, redactor=redactor),
                                "source": _maybe_spotlight(s.source, op_name),
                                "target": _maybe_spotlight(s.target or "", op_name),
                            }
                            for s in msegs
                        ]
                        multi_jobs.append({"job_id": mfjid, "segments": mseg_dicts, "pending_count": len(mpend)})
                        if mpend:
                            multi_interrupts.append(
                                {
                                    "id": f"seg_review:{mclean}",
                                    "reason": "segment_review_required",
                                    "payload": {
                                        "job_id": mfjid,
                                        "filename": _maybe_spotlight(mjob.filename, op_name),
                                        "pending_count": len(mpend),
                                        "pending_segments": [
                                            {
                                                "index": s.index,
                                                "source": _maybe_spotlight(s.source, op_name),
                                                "target": _maybe_spotlight(s.target or "", op_name),
                                                "confidence": float(s.confidence or 0.0),
                                            }
                                            for s in mpend[:20]
                                        ],
                                    },
                                }
                            )
                    tool_out_multi = {"jobs": multi_jobs, "pendingCount": total_pending}
                    _emit_tool_roundtrip(
                        events,
                        tool_name=op_name,
                        args={"job_ids": multi_ids},
                        result_obj=tool_out_multi,
                        msg_id=msg_id,
                        now_ms=now_ms,
                    )
                    events.append(
                        AgUiEvent.state_snapshot(
                            {
                                "job_ids": [mj["job_id"] for mj in multi_jobs],
                                "pendingCount": total_pending,
                                "interruptCount": len(multi_interrupts),
                            },
                            timestamp=now_ms,
                        )
                    )
                    if multi_interrupts:
                        _emit_text_message(
                            events,
                            msg_id,
                            f"{len(multi_interrupts)} job(s) have {total_pending} pending segment(s) requiring review.",
                            now_ms,
                        )
                        events.append(AgUiEvent.step_finished(step_name, timestamp=now_ms))
                        step_started = False
                        events.append(
                            AgUiEvent.run_finished(
                                thread_id,
                                run_id,
                                outcome={"type": "interrupt", "interrupts": multi_interrupts},
                                timestamp=now_ms,
                            )
                        )
                    else:
                        _emit_text_message(
                            events,
                            msg_id,
                            f"Inspected {len(multi_jobs)} job(s) (0 pending segments).",
                            now_ms,
                        )
                        events.append(AgUiEvent.step_finished(step_name, timestamp=now_ms))
                        step_started = False
                        events.append(
                            AgUiEvent.run_finished(
                                thread_id,
                                run_id,
                                outcome={"type": "success"},
                                result=tool_out_multi,
                                timestamp=now_ms,
                            )
                        )
                    continue_multi = True
                else:
                    continue_multi = False
                if continue_multi:
                    pass
                else:
                    raw_jid = str(args.get("job_id") or "").strip()
                    if not raw_jid:
                        raise NgcError("INVALID_ARGUMENT", f"{op_name} requires job_id")
                    job = await _db_mod.get_job(raw_jid)
                    if not job:
                        raise NgcError("NOT_FOUND", "Job not found")
                    if job.owner_id != tenant_id:
                        raise NgcError("PERMISSION_DENIED", "Not authorized to access this job")
                    full_jid, clean_jid = _normalize_job_id(job.id or raw_jid)
                    segs = await _db_mod.get_segments(
                        full_jid,
                        filter_status=args.get("filter_status"),
                    )
                    pending_segs = [s for s in segs if s.status == "pending"]
                    seg_dicts = [
                        {
                            **_segment_to_dict(s, redactor=redactor),
                            "source": _maybe_spotlight(s.source, op_name),
                            "target": _maybe_spotlight(s.target or "", op_name),
                        }
                        for s in segs
                    ]
                    job_dict = {
                        **_job_to_dict(job, redactor=redactor),
                        "filename": _maybe_spotlight(job.filename, op_name),
                    }
                    tool_out = (
                        {"job": job_dict, "segments": seg_dicts}
                        if op_name == "getJob"
                        else {"job_id": full_jid, "segments": seg_dicts}
                    )
                    _emit_tool_roundtrip(
                        events,
                        tool_name=op_name,
                        args={"job_id": full_jid},
                        result_obj=tool_out,
                        msg_id=msg_id,
                        now_ms=now_ms,
                    )
                    events.append(
                        AgUiEvent.state_snapshot(
                            {
                                "job_id": full_jid,
                                "status": job.status,
                                "totalSegments": len(segs),
                                "pendingCount": len(pending_segs),
                                "segments": seg_dicts,
                            },
                            timestamp=now_ms,
                        )
                    )
                    if pending_segs:
                        interrupt_id = f"seg_review:{clean_jid}"
                        interrupt_payload = {
                            "job_id": full_jid,
                            "filename": _maybe_spotlight(job.filename, op_name),
                            "pending_count": len(pending_segs),
                            "pending_segments": [
                                {
                                    "index": s.index,
                                    "source": _maybe_spotlight(s.source, op_name),
                                    "target": _maybe_spotlight(s.target or "", op_name),
                                    "confidence": float(s.confidence or 0.0),
                                }
                                for s in pending_segs[:20]
                            ],
                        }
                        _emit_text_message(
                            events,
                            msg_id,
                            f"Job {full_jid} has {len(pending_segs)} pending segment(s) requiring review.",
                            now_ms,
                        )
                        events.append(AgUiEvent.step_finished(step_name, timestamp=now_ms))
                        step_started = False
                        events.append(
                            AgUiEvent.run_finished(
                                thread_id,
                                run_id,
                                outcome={
                                    "type": "interrupt",
                                    "interrupts": [
                                        {
                                            "id": interrupt_id,
                                            "reason": "segment_review_required",
                                            "payload": interrupt_payload,
                                        }
                                    ],
                                },
                                timestamp=now_ms,
                            )
                        )
                    else:
                        _emit_text_message(
                            events,
                            msg_id,
                            f"Inspected {full_jid} ({len(segs)} segments, 0 pending).",
                            now_ms,
                        )
                        events.append(AgUiEvent.step_finished(step_name, timestamp=now_ms))
                        step_started = False
                        events.append(
                            AgUiEvent.run_finished(
                                thread_id,
                                run_id,
                                outcome={"type": "success"},
                                result=tool_out,
                                timestamp=now_ms,
                            )
                        )

            elif op_name == "approveHighSegments":
                _enforce_agui_mutation_scope(user)
                raw_jid = str(args.get("job_id") or "").strip()
                if not raw_jid:
                    raise NgcError("INVALID_ARGUMENT", "approveHighSegments requires job_id")
                job = await _db_mod.get_job(raw_jid)
                if not job:
                    raise NgcError("NOT_FOUND", "Job not found")
                if job.owner_id != tenant_id:
                    raise NgcError("PERMISSION_DENIED", "Not authorized to approve this job")
                full_jid, _ = _normalize_job_id(job.id or raw_jid)
                thresh = (
                    _parse_valid_threshold(args["threshold"])
                    if "threshold" in args
                    else 0.85
                )
                count = await _db_mod.approve_high_segments(full_jid, threshold=thresh)
                _invalidate_cache(tenant_id)
                res_obj = {"job_id": full_jid, "approved_count": count, "threshold": thresh}
                _emit_tool_roundtrip(
                    events,
                    tool_name="approveHighSegments",
                    args={"job_id": full_jid, "threshold": thresh},
                    result_obj=res_obj,
                    msg_id=msg_id,
                    now_ms=now_ms,
                )
                events.append(AgUiEvent.state_snapshot({"job_id": full_jid, "approvedCount": 0}, timestamp=now_ms))
                events.append(
                    AgUiEvent.state_delta(
                        [{"op": "replace", "path": "/approvedCount", "value": count}],
                        timestamp=now_ms,
                    )
                )
                _emit_text_message(
                    events,
                    msg_id,
                    f"Approved {count} high-confidence segment(s) on {full_jid}.",
                    now_ms,
                )
                events.append(AgUiEvent.step_finished(step_name, timestamp=now_ms))
                step_started = False
                events.append(
                    AgUiEvent.run_finished(
                        thread_id, run_id, outcome={"type": "success"}, result=res_obj, timestamp=now_ms
                    )
                )

            elif op_name == "updateSegment":
                _enforce_agui_mutation_scope(user)
                raw_jid = str(args.get("job_id") or "").strip()
                if not raw_jid or "index" not in args or "edited" not in args:
                    raise NgcError("INVALID_ARGUMENT", "updateSegment requires job_id, index, edited")
                job = await _db_mod.get_job(raw_jid)
                if not job:
                    raise NgcError("NOT_FOUND", "Job not found")
                if job.owner_id != tenant_id:
                    raise NgcError("PERMISSION_DENIED", "Not authorized to edit this job")
                full_jid, _ = _normalize_job_id(job.id or raw_jid)
                seg_idx = _parse_valid_index(args["index"])
                if not isinstance(args["edited"], str):
                    raise ValueError("edited text must be a string")
                seg = await _db_mod.update_segment(full_jid, seg_idx, args["edited"])
                if not seg:
                    raise NgcError("NOT_FOUND", "Segment not found")
                _invalidate_cache(tenant_id)
                res_obj = {"ok": True, "segment": _segment_to_dict(seg, redactor=redactor)}
                _emit_tool_roundtrip(
                    events,
                    tool_name="updateSegment",
                    args={"job_id": full_jid, "index": seg_idx, "edited": args["edited"]},
                    result_obj=res_obj,
                    msg_id=msg_id,
                    now_ms=now_ms,
                )
                events.append(AgUiEvent.state_snapshot({"job_id": full_jid, "segment": res_obj["segment"]}, timestamp=now_ms))
                _emit_text_message(
                    events, msg_id, f"Updated segment {seg.index} on {full_jid}.", now_ms
                )
                events.append(AgUiEvent.step_finished(step_name, timestamp=now_ms))
                step_started = False
                events.append(
                    AgUiEvent.run_finished(
                        thread_id, run_id, outcome={"type": "success"}, result=res_obj, timestamp=now_ms
                    )
                )

            elif op_name == "verifyReceipt":
                raw_jid = str(args.get("job_id") or "").strip()
                if not raw_jid:
                    raise NgcError("INVALID_ARGUMENT", "verifyReceipt requires job_id")
                job = await _db_mod.get_job(raw_jid)
                if not job:
                    raise NgcError("NOT_FOUND", "Job not found")
                if job.owner_id != tenant_id:
                    raise NgcError("PERMISSION_DENIED", "Not authorized to verify receipt for this job")
                full_jid, _ = _normalize_job_id(job.id or raw_jid)
                rec = await _db_mod.get_execution_receipt(full_jid, owner_id=tenant_id)
                if not rec or not isinstance(rec.get("receipt"), dict):
                    if (job.status or "").lower() != "completed":
                        raise NgcError("FAILED_PRECONDITION", "Job is not completed yet")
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
                else:
                    vc = rec["receipt"]
                _, pubkey = get_receipt_signing_keypair()
                ver = verify_execution_receipt(vc, pubkey).to_dict()
                _emit_tool_roundtrip(
                    events,
                    tool_name="verifyReceipt",
                    args={"job_id": full_jid},
                    result_obj=ver,
                    msg_id=msg_id,
                    now_ms=now_ms,
                )
                events.append(AgUiEvent.state_snapshot({"job_id": full_jid, "verification": ver}, timestamp=now_ms))
                _emit_text_message(
                    events,
                    msg_id,
                    f"Receipt verification for {full_jid}: valid={ver['valid']}.",
                    now_ms,
                )
                events.append(AgUiEvent.step_finished(step_name, timestamp=now_ms))
                step_started = False
                events.append(
                    AgUiEvent.run_finished(
                        thread_id, run_id, outcome={"type": "success"}, result=ver, timestamp=now_ms
                    )
                )

            elif op_name == "listGlossaryTerms":
                terms = await _db_mod.get_all_glossary_terms(owner_id=tenant_id)
                rows = [_glossary_to_dict(t, redactor=redactor) for t in terms]
                _emit_tool_roundtrip(
                    events, tool_name="listGlossaryTerms", args={}, result_obj=rows, msg_id=msg_id, now_ms=now_ms
                )
                events.append(AgUiEvent.state_snapshot({"terms": rows}, timestamp=now_ms))
                _emit_text_message(events, msg_id, f"Returned {len(rows)} glossary term(s).", now_ms)
                events.append(AgUiEvent.step_finished(step_name, timestamp=now_ms))
                step_started = False
                events.append(
                    AgUiEvent.run_finished(
                        thread_id, run_id, outcome={"type": "success"}, result={"terms": rows}, timestamp=now_ms
                    )
                )

            elif op_name == "listLanguages":
                langs = list_languages()
                _emit_tool_roundtrip(
                    events, tool_name="listLanguages", args={}, result_obj=langs, msg_id=msg_id, now_ms=now_ms
                )
                events.append(AgUiEvent.state_snapshot({"languages": langs}, timestamp=now_ms))
                _emit_text_message(events, msg_id, f"{len(langs)} languages supported.", now_ms)
                events.append(AgUiEvent.step_finished(step_name, timestamp=now_ms))
                step_started = False
                events.append(
                    AgUiEvent.run_finished(
                        thread_id, run_id, outcome={"type": "success"}, result={"languages": langs}, timestamp=now_ms
                    )
                )

            elif op_name == "listDomains":
                doms = list_supported_domains()["domains"]
                _emit_tool_roundtrip(
                    events, tool_name="listDomains", args={}, result_obj=doms, msg_id=msg_id, now_ms=now_ms
                )
                events.append(AgUiEvent.state_snapshot({"domains": doms}, timestamp=now_ms))
                _emit_text_message(events, msg_id, f"{len(doms)} domains supported.", now_ms)
                events.append(AgUiEvent.step_finished(step_name, timestamp=now_ms))
                step_started = False
                events.append(
                    AgUiEvent.run_finished(
                        thread_id, run_id, outcome={"type": "success"}, result={"domains": doms}, timestamp=now_ms
                    )
                )

            elif op_name == "getBillingStatus":
                billing = await _compute_billing_status(tenant_id, user)
                _emit_tool_roundtrip(
                    events, tool_name="getBillingStatus", args={}, result_obj=billing, msg_id=msg_id, now_ms=now_ms
                )
                events.append(AgUiEvent.state_snapshot({"billing": billing}, timestamp=now_ms))
                _emit_text_message(
                    events, msg_id, f"Plan={billing['plan']}, pages_used={billing['pages_used']}.", now_ms
                )
                events.append(AgUiEvent.step_finished(step_name, timestamp=now_ms))
                step_started = False
                events.append(
                    AgUiEvent.run_finished(
                        thread_id, run_id, outcome={"type": "success"}, result=billing, timestamp=now_ms
                    )
                )

    except HTTPException as exc:
        if step_started:
            events.append(AgUiEvent.step_finished(step_name, timestamp=now_ms))
        events.append(
            AgUiEvent.run_error(str(exc.detail), f"HTTP_{exc.status_code}", timestamp=now_ms)
        )
    except NgcError as exc:
        if step_started:
            events.append(AgUiEvent.step_finished(step_name, timestamp=now_ms))
        agui_code = (
            str(exc.details["agui_code"])
            if isinstance(exc.details, dict) and exc.details.get("agui_code")
            else exc.code
        )
        events.append(AgUiEvent.run_error(exc.message, agui_code, timestamp=now_ms))
    except (ValueError, TypeError) as exc:
        if step_started:
            events.append(AgUiEvent.step_finished(step_name, timestamp=now_ms))
        events.append(
            AgUiEvent.run_error(str(exc), "GAP_VALIDATION_ERROR", timestamp=now_ms)
        )
    except Exception as exc:
        logger.error("AG-UI run failed: %s", exc, exc_info=True)
        if step_started:
            events.append(AgUiEvent.step_finished(step_name, timestamp=now_ms))
        events.append(AgUiEvent.run_error("AG-UI execution error", "GAP_INTERNAL", timestamp=now_ms))

    compacted = compact_agui_events(events)
    sse_payload = format_agui_sse(compacted, redactor=redactor)
    return StreamingResponse(
        iter([sse_payload]),
        media_type="text/event-stream; charset=utf-8",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
