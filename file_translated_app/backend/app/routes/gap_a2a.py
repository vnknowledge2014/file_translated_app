"""Native GraphProtocol (GAP v2.2.0, Milestone M22+M23) A2A v1.0 & JWKS Endpoints (`CMP-020`..`CMP-023`, `INV-20`, `PROF-001`..`008`).

Exposes:
  - GET  /.well-known/jwks.json
  - GET  /.well-known/agent.json
  - POST /a2a                      (JSON-RPC 2.0 canonical + v0.2/v0.3 aliases)
  - POST /message:send             (HTTP+JSON A2A SendMessage)
  - POST /message:stream           (HTTP+JSON A2A SendStreamingMessage SSE)
  - GET  /tasks                    (HTTP+JSON A2A ListTasks)
  - GET  /tasks/{task_id}          (HTTP+JSON A2A GetTask)
  - POST /tasks/{task_id}:cancel   (HTTP+JSON A2A CancelTask)
  - GET  /tasks/{task_id}:subscribe (HTTP+JSON A2A SubscribeToTask SSE)

Strictly enforces authentication, tenant isolation (`INV-09`), dual-mode 1A
(`gapql` -> GraphQL execution, `text` -> System-1 `Query.gap.decide`),
`TraceExtension` loop detection (`INV-20`), `a2a_tasks` persistence,
and ZERO external tool-bridge protocols.
"""

from __future__ import annotations

import hmac
import json
import logging
import math
import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

import app.database as _db_mod
from app.agent.gap_protocol import (
    A2A_TERMINAL_STATES,
    FLEET_RUNTIME_PATH,
    GAP_TRACE_EXT_URI,
    NgcError,
    TraceExtension,
    evaluate_system1_decide,
    extract_a2a_message_mode,
    TransportOrigin,
    detect_spoofed_transport_headers,
    detect_spoofed_transport_json_keys,
    normalize_a2a_method,
    stamp_transport_origin,
)
from app.agent.system1 import system1_engine
from app.auth import SCOPE_HIERARCHY, get_jwks_document
from app.config import settings
from app.domains import list_supported_domains
from app.routes.gap_facade import _build_signed_agent_card
from app.routes.gap_graphql import _read_raw_body, _try_authenticate_request, execute_graphql_payload

logger = logging.getLogger(__name__)
router = APIRouter(tags=["GAP A2A"])

_MAX_A2A_BODY_BYTES = 1024 * 1024  # 1 MiB


def _jsonrpc_error(
    rpc_id: Any,
    *,
    code: int,
    message: str,
    data: dict[str, Any] | None = None,
    http_status: int = 400,
) -> JSONResponse:
    err_obj: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err_obj["data"] = data
    return JSONResponse(
        status_code=http_status,
        content={"jsonrpc": "2.0", "id": rpc_id, "error": err_obj},
    )


def _jsonrpc_ok(rpc_id: Any, result: Any) -> JSONResponse:
    return JSONResponse(
        status_code=200,
        content={"jsonrpc": "2.0", "id": rpc_id, "result": result},
    )


def _http_status_for_ngc(exc: NgcError) -> int:
    if isinstance(exc.details, dict) and exc.details.get("http_status"):
        return int(exc.details["http_status"])
    return exc.http_status()


def _db_row_to_a2a_task(row: dict[str, Any]) -> dict[str, Any]:
    task_id = str(row.get("task_id") or "")
    context_id = str(row.get("context_id") or "")
    state = str(row.get("state") or "TASK_STATE_SUBMITTED")
    updated_at = str(row.get("updated_at") or "")

    status_msg = None
    raw_msg = row.get("status_message")
    if isinstance(raw_msg, str) and raw_msg.strip():
        try:
            status_msg = json.loads(raw_msg)
        except Exception:
            status_msg = {"role": "ROLE_AGENT", "parts": [{"text": raw_msg}]}
    elif isinstance(raw_msg, dict):
        status_msg = raw_msg

    artifacts: list[dict[str, Any]] = []
    raw_art = row.get("artifacts_json")
    if isinstance(raw_art, str) and raw_art.strip():
        try:
            parsed = json.loads(raw_art)
            if isinstance(parsed, list):
                artifacts = parsed
        except Exception:
            pass
    elif isinstance(raw_art, list):
        artifacts = raw_art

    history: list[dict[str, Any]] = []
    pending_approvals: list[dict[str, Any]] = []
    resolved_approvals: list[dict[str, Any]] = []
    raw_inp = row.get("input_json")
    if isinstance(raw_inp, str) and raw_inp.strip():
        try:
            parsed_inp = json.loads(raw_inp)
            if isinstance(parsed_inp, dict):
                if isinstance(parsed_inp.get("history"), list):
                    history = parsed_inp["history"]
                if isinstance(parsed_inp.get("pendingApprovals"), list):
                    pending_approvals = [
                        x for x in parsed_inp["pendingApprovals"] if isinstance(x, dict)
                    ]
                if isinstance(parsed_inp.get("resolvedApprovals"), list):
                    resolved_approvals = [
                        x for x in parsed_inp["resolvedApprovals"] if isinstance(x, dict)
                    ]
        except Exception:
            pass

    meta: dict[str, Any] = {
        GAP_TRACE_EXT_URI: {
            "tracePath": list(row.get("trace_path") or []),
            "hopCount": int(row.get("hop_count") or 0),
            "maxHops": int(settings.GAP_MAX_HOPS),
        }
    }
    if pending_approvals or resolved_approvals:
        meta["pendingApprovals"] = pending_approvals
        meta["resolvedApprovals"] = resolved_approvals

    return {
        "id": task_id,
        "contextId": context_id,
        "status": {
            "state": state,
            "message": status_msg,
            "timestamp": updated_at,
        },
        "artifacts": artifacts,
        "history": history,
        "metadata": meta,
    }


def _invalidate_cache(tenant_id: str | None) -> None:
    from app.routes.gap_graphql import invalidate_response_cache_for_tenant

    invalidate_response_cache_for_tenant(tenant_id, include_admin=True)


async def _authenticate_a2a(request: Request) -> tuple[dict[str, Any], str]:
    if detect_spoofed_transport_headers(request.headers):
        raise HTTPException(
            status_code=403,
            detail="caller-supplied transport provenance headers are forbidden (OPS-056)",
        )
    if hasattr(request, "state"):
        request.state.gap_transport_provenance = stamp_transport_origin(
            {}, TransportOrigin.HTTP_SERVER
        )
    user, auth_err = await _try_authenticate_request(
        request, allow_query_api_key=False
    )
    if auth_err is not None:
        raise auth_err
    if user is None:
        raise HTTPException(
            status_code=401,
            detail="Authentication required for A2A operations.",
        )
    owner_id = str(user.get("id") or "").strip()
    if not owner_id:
        raise HTTPException(status_code=401, detail="Tenant identity required")
    return user, owner_id


def _advance_trace(
    params: dict[str, Any],
    message: dict[str, Any] | None,
    request: Request,
) -> TraceExtension:
    msg_meta = (
        message.get("metadata")
        if isinstance(message, dict) and isinstance(message.get("metadata"), dict)
        else {}
    )
    top_meta = (
        params.get("metadata")
        if isinstance(params, dict) and isinstance(params.get("metadata"), dict)
        else {}
    )
    raw_body_trace = None
    if GAP_TRACE_EXT_URI in msg_meta:
        raw_body_trace = msg_meta[GAP_TRACE_EXT_URI]
    elif GAP_TRACE_EXT_URI in top_meta:
        raw_body_trace = top_meta[GAP_TRACE_EXT_URI]
    elif isinstance(params, dict) and "trace" in params:
        raw_body_trace = params["trace"]

    raw_hdr_trace = None
    hdr_trace_str = request.headers.get("X-GAP-Trace")
    if hdr_trace_str:
        try:
            raw_hdr_trace = json.loads(hdr_trace_str)
        except Exception as exc:
            raise NgcError(
                "INVALID_ARGUMENT", f"Invalid X-GAP-Trace header JSON: {exc}"
            ) from exc

    cfg_hops = settings.GAP_MAX_HOPS
    configured_max = int(cfg_hops) if cfg_hops is not None else 4
    parse_bound = max(1, configured_max)

    body_trace = TraceExtension.from_dict(raw_body_trace, max_hops=parse_bound)
    hdr_trace = TraceExtension.from_dict(raw_hdr_trace, max_hops=parse_bound)

    merged_path: list[str] = []
    seen_peers: set[str] = set()
    for peer in (*hdr_trace.trace_path, *body_trace.trace_path):
        norm = peer.strip().lower()
        if norm and norm not in seen_peers:
            seen_peers.add(norm)
            merged_path.append(norm)

    merged_hop = max(body_trace.hop_count, hdr_trace.hop_count, len(merged_path))
    eff_max = min(configured_max, body_trace.max_hops, hdr_trace.max_hops)

    connector_id = (settings.GAP_CONNECTOR_ID or "infitrans-web").strip() or "infitrans-web"
    clean_conn = connector_id.lower()
    if clean_conn in seen_peers:
        raise NgcError(
            "FAILED_PRECONDITION",
            f"GAP_LOOP_DETECTED: A2A peer loop detected at node `{clean_conn}`",
            details={"gap_code": "GAP_LOOP_DETECTED", "node_id": clean_conn},
        )
    if eff_max < 1 or merged_hop > eff_max or (merged_hop + 1) > eff_max:
        raise NgcError(
            "FAILED_PRECONDITION",
            f"GAP_LOOP_DETECTED: A2A hopCount {merged_hop + 1} exceeds maxHops {eff_max}",
            details={"gap_code": "GAP_LOOP_DETECTED", "subcode": "GAP_HOP_LIMIT"},
        )

    trace = TraceExtension(
        trace_path=merged_path,
        hop_count=merged_hop,
        max_hops=eff_max,
    )
    return trace.advance(connector_id, max_hops=eff_max)


def _require_a2a_write_scope(user: dict[str, Any]) -> None:
    """Enforce translate+ scope for task-creating/canceling A2A mutations (matching policy.cedar)."""
    scope = str(user.get("_api_key_scope", "admin"))
    if SCOPE_HIERARCHY.get(scope, 0) < SCOPE_HIERARCHY["translate"]:
        raise HTTPException(
            status_code=403,
            detail=f"Insufficient scope for A2A task mutation (requires translate, got {scope})",
        )


async def _execute_a2a_send(
    params: dict[str, Any],
    *,
    request: Request,
    user: dict[str, Any],
    owner_id: str,
) -> dict[str, Any]:
    _require_a2a_write_scope(user)
    if not isinstance(params, dict) or not isinstance(params.get("message"), dict):
        raise NgcError(
            "INVALID_ARGUMENT", "A2A SendMessage requires params.message object"
        )
    message = params["message"]
    trace = _advance_trace(params, message, request)
    mode, payload = extract_a2a_message_mode(message)

    ctx_id = str(message.get("contextId") or f"ctx-{uuid.uuid4().hex[:12]}")
    if "taskId" in message and message.get("taskId") is not None:
        raw_tid = str(message.get("taskId")).strip()
        if not raw_tid:
            raise NgcError("INVALID_ARGUMENT", "A2A message.taskId cannot be blank")
        task_id = raw_tid
    else:
        task_id = f"task-{uuid.uuid4().hex[:12]}"

    # If resuming or referencing an existing task, verify ownership first
    existing = await _db_mod.get_a2a_task(task_id)
    if existing is not None and existing.get("owner_id") != owner_id:
        raise HTTPException(403, "Not authorized to access this A2A task")

    history: list[dict[str, Any]] = []
    existing_pending: list[dict[str, Any]] = []
    existing_resolved: list[dict[str, Any]] = []
    if existing is not None:
        existing_state = str(existing.get("state") or "")
        if isinstance(existing.get("input_json"), str):
            try:
                prev_inp = json.loads(existing["input_json"])
                if isinstance(prev_inp, dict):
                    if isinstance(prev_inp.get("history"), list):
                        history = list(prev_inp["history"])
                    if isinstance(prev_inp.get("pendingApprovals"), list):
                        existing_pending = [
                            x for x in prev_inp["pendingApprovals"] if isinstance(x, dict)
                        ]
                    if isinstance(prev_inp.get("resolvedApprovals"), list):
                        existing_resolved = [
                            x for x in prev_inp["resolvedApprovals"] if isinstance(x, dict)
                        ]
            except Exception:
                pass
        if existing_state == "TASK_STATE_INPUT_REQUIRED" and existing_pending:
            raise NgcError(
                "FAILED_PRECONDITION",
                "Task has pending four-eyes approvals; resolve via Mutation.gap.decideApproval before continuing",
                details={"gap_code": "GAP_APPROVAL_REQUIRED", "http_status": 409},
            )
        if existing_state in A2A_TERMINAL_STATES:
            raise NgcError(
                "FAILED_PRECONDITION",
                f"Cannot send message to task in terminal state {existing_state}",
                details={"http_status": 409},
            )
    history.append(message)

    artifacts: list[dict[str, Any]] = []
    agent_text = ""
    final_state = "TASK_STATE_COMPLETED"

    if mode == "gapql":
        gql_body, gql_status = await execute_graphql_payload(
            {
                "query": payload["gapql"],
                "variables": payload.get("variables") or {},
            },
            request=request,
            user=user,
            auth_err=None,
        )
        if gql_status >= 400 or gql_body.get("errors"):
            first_err = (gql_body.get("errors") or [{}])[0]
            err_ext = first_err.get("extensions") if isinstance(first_err, dict) else {}
            http_err = (
                int(err_ext.get("httpStatus", gql_status))
                if isinstance(err_ext, dict)
                else gql_status
            )
            if http_err in (401, 403):
                raise HTTPException(
                    status_code=http_err,
                    detail=str(first_err.get("message") or "Forbidden"),
                )
            final_state = "TASK_STATE_FAILED"
            agent_text = str(first_err.get("message") or "GAP-QL execution failed")
        else:
            agent_text = "GAP-QL query executed successfully."
        artifacts.append(
            {
                "artifactId": f"{task_id}-gapql",
                "name": "gapql-result",
                "parts": [{"data": gql_body, "mediaType": "application/json"}],
            }
        )
    else:
        prompt_text = str(payload["text"])
        dom_info = list_supported_domains()["domains"]
        domain_criteria = [
            {"key": d["code"], "description": f"{d['name']} translation domain"}
            for d in dom_info
        ]
        decide_res = evaluate_system1_decide(
            {
                "state": prompt_text,
                "questions": [
                    {
                        "key": "intent",
                        "kind": "CHOICE",
                        "instructions": "Classify the user's localization request intent.",
                        "criteria": [
                            {
                                "key": "domain_detection",
                                "description": "Detect document translation domain or analyze source text",
                            },
                            {
                                "key": "job_status",
                                "description": "Check translation job status, progress, or receipts",
                            },
                            {
                                "key": "glossary_help",
                                "description": "Look up or manage domain terminology and glossaries",
                            },
                            {
                                "key": "general_translation",
                                "description": "General multilingual translation workflow assistance",
                            },
                        ],
                    },
                    {
                        "key": "domain",
                        "kind": "CHOICE",
                        "instructions": "Which specialized translation domain best describes this text?",
                        "criteria": domain_criteria,
                    },
                ],
            },
            system1_evaluator=system1_engine,
        )
        ans_map = {a["key"]: a for a in decide_res.get("answers", []) if isinstance(a, dict)}
        intent_ans = ans_map.get("intent", {})
        dom_ans = ans_map.get("domain", {})
        agent_text = (
            f"intent={intent_ans.get('choice') or 'general_translation'} "
            f"(confidence={intent_ans.get('confidence', 0.0)}), "
            f"domain={dom_ans.get('choice') or 'general'}"
        )
        artifacts.append(
            {
                "artifactId": f"{task_id}-decision",
                "name": "system1-decision",
                "parts": [
                    {"text": agent_text},
                    {"data": decide_res, "mediaType": "application/json"},
                ],
            }
        )

    status_msg = {
        "messageId": f"agent-{task_id}",
        "role": "ROLE_AGENT",
        "parts": [{"text": agent_text}],
    }
    history.append(status_msg)

    next_input_obj: dict[str, Any] = {"history": history, "mode": mode}
    if existing_pending or existing_resolved:
        next_input_obj["pendingApprovals"] = existing_pending
        next_input_obj["resolvedApprovals"] = existing_resolved

    row = await _db_mod.save_a2a_task(
        {
            "task_id": task_id,
            "owner_id": owner_id,
            "state": final_state,
            "context_id": ctx_id,
            "trace_path": list(trace.trace_path),
            "hop_count": int(trace.hop_count),
            "input_json": json.dumps(next_input_obj),
            "artifacts_json": json.dumps(artifacts),
            "status_message": json.dumps(status_msg),
        }
    )
    _invalidate_cache(owner_id)
    return _db_row_to_a2a_task(row)


async def _handle_a2a_method(
    method: str,
    params: dict[str, Any],
    *,
    request: Request,
    user: dict[str, Any],
    owner_id: str,
) -> dict[str, Any]:
    canonical = normalize_a2a_method(method)

    if canonical == "SendMessage":
        task_obj = await _execute_a2a_send(
            params, request=request, user=user, owner_id=owner_id
        )
        return {"task": task_obj}

    if canonical == "GetTask":
        _advance_trace(params, None, request)
        tid = str(params.get("id") or params.get("taskId") or "").strip()
        if not tid:
            raise NgcError("INVALID_ARGUMENT", "GetTask requires params.id")
        rec = await _db_mod.get_a2a_task(tid)
        if not rec:
            raise HTTPException(404, "A2A task not found")
        if rec.get("owner_id") != owner_id:
            raise HTTPException(403, "Not authorized to view this A2A task")
        task_obj = _db_row_to_a2a_task(rec)
        hist_lim = params.get("historyLength")
        if isinstance(hist_lim, int) and not isinstance(hist_lim, bool) and hist_lim >= 0:
            task_obj["history"] = task_obj["history"][-hist_lim:] if hist_lim > 0 else []
        return task_obj

    if canonical == "ListTasks":
        _advance_trace(params, None, request)
        ctx_filter = params.get("contextId")
        raw_page_size = (
            params.get("pageSize")
            if params.get("pageSize") is not None
            else params.get("limit")
        )
        if raw_page_size is None:
            page_size = 50
        elif isinstance(raw_page_size, bool) or (
            isinstance(raw_page_size, float) and not math.isfinite(raw_page_size)
        ):
            raise NgcError("INVALID_ARGUMENT", "pageSize must be an integer")
        else:
            try:
                page_size = int(raw_page_size)
            except (OverflowError, ValueError, TypeError) as exc:
                raise NgcError("INVALID_ARGUMENT", "pageSize must be an integer") from exc
        rows = await _db_mod.list_a2a_tasks(
            owner_id=owner_id,
            context_id=str(ctx_filter) if ctx_filter else None,
            limit=max(1, min(page_size, 200)),
        )
        tasks_list = [_db_row_to_a2a_task(r) for r in rows]
        return {"tasks": tasks_list, "totalSize": len(tasks_list)}

    if canonical == "CancelTask":
        _require_a2a_write_scope(user)
        _advance_trace(params, None, request)
        tid = str(params.get("id") or params.get("taskId") or "").strip()
        if not tid:
            raise NgcError("INVALID_ARGUMENT", "CancelTask requires params.id")
        rec = await _db_mod.get_a2a_task(tid)
        if not rec:
            raise HTTPException(404, "A2A task not found")
        if rec.get("owner_id") != owner_id:
            raise HTTPException(403, "Not authorized to cancel this A2A task")
        cur_state = str(rec.get("state") or "")
        if cur_state in A2A_TERMINAL_STATES:
            raise NgcError(
                "FAILED_PRECONDITION",
                f"Cannot cancel task in terminal state {cur_state}",
                details={"http_status": 409},
            )
        cancel_msg = {
            "messageId": f"cancel-{tid}",
            "role": "ROLE_AGENT",
            "parts": [{"text": "Task canceled"}],
        }
        updated = await _db_mod.save_a2a_task(
            {
                **rec,
                "task_id": tid,
                "owner_id": owner_id,
                "state": "TASK_STATE_CANCELED",
                "status_message": json.dumps(cancel_msg),
            }
        )
        _invalidate_cache(owner_id)
        return _db_row_to_a2a_task(updated)

    raise NgcError("UNIMPLEMENTED", f"Unsupported A2A method: {method}")


def _a2a_sse_frame(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, default=str)}\n\n"


# ---------------------------------------------------------------------------
# Discovery & JWKS Routes
# ---------------------------------------------------------------------------


@router.get("/.well-known/jwks.json")
async def well_known_jwks() -> JSONResponse:
    """Serve active Ed25519 EdDSA public JWK set with cache headers."""
    return JSONResponse(
        content=get_jwks_document(),
        headers={"Cache-Control": "public, max-age=300"},
    )


@router.get("/.well-known/agent.json")
async def well_known_agent_json_alias(request: Request) -> JSONResponse:
    """Serve A2A AgentCard at `/.well-known/agent.json` alias."""
    return JSONResponse(content=_build_signed_agent_card(request))


# ---------------------------------------------------------------------------
# A2A JSON-RPC 2.0 Entrypoint (`POST /a2a`)
# ---------------------------------------------------------------------------


@router.post("/a2a")
async def a2a_jsonrpc_endpoint(request: Request) -> Any:
    """A2A v1.0 JSON-RPC 2.0 dispatcher supporting canonical + v0.2/v0.3 aliases."""
    try:
        user, owner_id = await _authenticate_a2a(request)
    except HTTPException as exc:
        return _jsonrpc_error(
            None,
            code=-32001,
            message=str(exc.detail),
            data={"code": "UNAUTHENTICATED"},
            http_status=exc.status_code,
        )

    try:
        raw_bytes = await _read_raw_body(request, _MAX_A2A_BODY_BYTES)
        rpc_req = json.loads(raw_bytes.decode("utf-8"))
    except HTTPException as exc:
        return _jsonrpc_error(
            None,
            code=-32600,
            message=str(exc.detail),
            http_status=exc.status_code,
        )
    except Exception as exc:
        return _jsonrpc_error(None, code=-32700, message=f"Parse error: {exc}", http_status=400)

    if not isinstance(rpc_req, dict):
        return _jsonrpc_error(None, code=-32600, message="JSON-RPC request must be an object")

    rpc_id = rpc_req.get("id")
    method = str(rpc_req.get("method") or "").strip()
    params = rpc_req.get("params") or {}
    if not method:
        return _jsonrpc_error(rpc_id, code=-32600, message="method is required")
    if not isinstance(params, dict):
        return _jsonrpc_error(rpc_id, code=-32602, message="params must be an object")

    try:
        spoofed_a2a_json = detect_spoofed_transport_json_keys(rpc_req)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if spoofed_a2a_json:
        raise HTTPException(
            status_code=403,
            detail="caller-supplied transport provenance attributes are forbidden (OPS-056)",
        )

    try:
        canonical = normalize_a2a_method(method)
        if canonical == "SendStreamingMessage":
            task_obj = await _execute_a2a_send(
                params, request=request, user=user, owner_id=owner_id
            )
            frames = [
                _a2a_sse_frame({"jsonrpc": "2.0", "id": rpc_id, "result": {"task": task_obj}}),
                _a2a_sse_frame(
                    {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "result": {
                            "statusUpdate": {
                                "taskId": task_obj["id"],
                                "contextId": task_obj["contextId"],
                                "status": task_obj["status"],
                                "final": True,
                            }
                        },
                    }
                ),
            ]
            return StreamingResponse(
                iter(frames),
                media_type="text/event-stream; charset=utf-8",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        if canonical == "SubscribeToTask":
            _advance_trace(params, None, request)
            tid = str(params.get("id") or params.get("taskId") or "").strip()
            if not tid:
                return _jsonrpc_error(
                    rpc_id,
                    code=-32602,
                    message="SubscribeToTask requires params.id",
                    http_status=400,
                )
            rec = await _db_mod.get_a2a_task(tid)
            if not rec:
                return _jsonrpc_error(rpc_id, code=-32004, message="A2A task not found", http_status=404)
            if rec.get("owner_id") != owner_id:
                return _jsonrpc_error(rpc_id, code=-32003, message="Not authorized", http_status=403)
            task_obj = _db_row_to_a2a_task(rec)
            frames = [
                _a2a_sse_frame({"jsonrpc": "2.0", "id": rpc_id, "result": {"task": task_obj}})
            ]
            return StreamingResponse(
                iter(frames),
                media_type="text/event-stream; charset=utf-8",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        res = await _handle_a2a_method(
            method, params, request=request, user=user, owner_id=owner_id
        )
        return _jsonrpc_ok(rpc_id, res)
    except HTTPException as exc:
        return _jsonrpc_error(
            rpc_id,
            code=-32000,
            message=str(exc.detail),
            data={"httpStatus": exc.status_code},
            http_status=exc.status_code,
        )
    except NgcError as exc:
        err_data: dict[str, Any] = {"code": exc.code}
        if isinstance(exc.details, dict):
            err_data.update(exc.details)
            if "gap_code" in exc.details:
                err_data["code"] = exc.details["gap_code"]
        return _jsonrpc_error(
            rpc_id,
            code=-32000,
            message=exc.message,
            data=err_data,
            http_status=_http_status_for_ngc(exc),
        )


# ---------------------------------------------------------------------------
# HTTP+JSON A2A Rest Bindings
# ---------------------------------------------------------------------------


@router.post("/message:send")
async def a2a_http_send(request: Request) -> JSONResponse:
    user, owner_id = await _authenticate_a2a(request)
    raw_bytes = await _read_raw_body(request, _MAX_A2A_BODY_BYTES)
    try:
        body = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:
        raise HTTPException(400, f"Invalid JSON: {exc}") from exc
    if not isinstance(body, dict):
        raise HTTPException(400, "JSON body must be an object")
    try:
        spoofed_a2a_body = detect_spoofed_transport_json_keys(body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if spoofed_a2a_body:
        raise HTTPException(
            status_code=403,
            detail="caller-supplied transport provenance attributes are forbidden (OPS-056)",
        )
    try:
        task_obj = await _execute_a2a_send(
            body, request=request, user=user, owner_id=owner_id
        )
        return JSONResponse(status_code=200, content={"task": task_obj})
    except NgcError as exc:
        raise HTTPException(status_code=_http_status_for_ngc(exc), detail=exc.message) from exc


@router.post("/message:stream")
async def a2a_http_stream(request: Request) -> StreamingResponse:
    user, owner_id = await _authenticate_a2a(request)
    raw_bytes = await _read_raw_body(request, _MAX_A2A_BODY_BYTES)
    try:
        body = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:
        raise HTTPException(400, f"Invalid JSON: {exc}") from exc
    if not isinstance(body, dict):
        raise HTTPException(400, "JSON body must be an object")
    try:
        spoofed_a2a_body = detect_spoofed_transport_json_keys(body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if spoofed_a2a_body:
        raise HTTPException(
            status_code=403,
            detail="caller-supplied transport provenance attributes are forbidden (OPS-056)",
        )
    try:
        task_obj = await _execute_a2a_send(
            body, request=request, user=user, owner_id=owner_id
        )
    except NgcError as exc:
        raise HTTPException(status_code=_http_status_for_ngc(exc), detail=exc.message) from exc

    frames = [
        _a2a_sse_frame({"task": task_obj}),
        _a2a_sse_frame(
            {
                "statusUpdate": {
                    "taskId": task_obj["id"],
                    "contextId": task_obj["contextId"],
                    "status": task_obj["status"],
                    "final": True,
                }
            }
        ),
    ]
    return StreamingResponse(
        iter(frames),
        media_type="text/event-stream; charset=utf-8",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/tasks")
async def a2a_http_list_tasks(
    request: Request,
    contextId: str | None = None,
    pageSize: int = 50,
) -> JSONResponse:
    user, owner_id = await _authenticate_a2a(request)
    try:
        res = await _handle_a2a_method(
            "ListTasks",
            {"contextId": contextId, "pageSize": pageSize},
            request=request,
            user=user,
            owner_id=owner_id,
        )
    except NgcError as exc:
        raise HTTPException(status_code=_http_status_for_ngc(exc), detail=exc.message) from exc
    return JSONResponse(status_code=200, content=res)


@router.get("/tasks/{task_id}:subscribe")
async def a2a_http_subscribe_task(request: Request, task_id: str) -> StreamingResponse:
    user, owner_id = await _authenticate_a2a(request)
    try:
        task_obj = await _handle_a2a_method(
            "GetTask",
            {"id": task_id},
            request=request,
            user=user,
            owner_id=owner_id,
        )
    except NgcError as exc:
        raise HTTPException(status_code=_http_status_for_ngc(exc), detail=exc.message) from exc
    return StreamingResponse(
        iter([_a2a_sse_frame({"task": task_obj})]),
        media_type="text/event-stream; charset=utf-8",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/tasks/{task_id}")
async def a2a_http_get_task(request: Request, task_id: str) -> JSONResponse:
    user, owner_id = await _authenticate_a2a(request)
    try:
        res = await _handle_a2a_method(
            "GetTask",
            {"id": task_id},
            request=request,
            user=user,
            owner_id=owner_id,
        )
    except NgcError as exc:
        raise HTTPException(status_code=_http_status_for_ngc(exc), detail=exc.message) from exc
    return JSONResponse(status_code=200, content=res)


@router.post("/tasks/{task_id}:cancel")
async def a2a_http_cancel_task(request: Request, task_id: str) -> JSONResponse:
    user, owner_id = await _authenticate_a2a(request)
    try:
        res = await _handle_a2a_method(
            "CancelTask",
            {"id": task_id},
            request=request,
            user=user,
            owner_id=owner_id,
        )
        return JSONResponse(status_code=200, content=res)
    except NgcError as exc:
        raise HTTPException(status_code=_http_status_for_ngc(exc), detail=exc.message) from exc


@router.get(FLEET_RUNTIME_PATH)
async def a2a_fleet_runtime(request: Request) -> JSONResponse:
    """Opt-in T0/T1 fleet runtime introspection (`PROF-005`..`PROF-008`, fail-closed in `lite`)."""
    from app.routes.gap_ngc import get_ngc_a2a_profile_config

    a2a_cfg = get_ngc_a2a_profile_config()
    if not a2a_cfg.effective_fleet_introspection_enabled():
        raise HTTPException(
            status_code=403,
            detail="Fleet introspection is disabled under the active A2A runtime profile (PROF-001/PROF-005)",
        )
    provided_conn = str(request.headers.get("x-gap-connector-auth", "")).strip()
    conn_secret = (settings.GAP_CONNECTOR_AUTH_SECRET or "").strip()
    verified_connector_proxy = False
    if provided_conn:
        if not conn_secret or not hmac.compare_digest(
            provided_conn.encode("utf-8"), conn_secret.encode("utf-8")
        ):
            raise HTTPException(status_code=401, detail="Invalid GAP connector auth")
        verified_connector_proxy = True
    auth_request = request
    if verified_connector_proxy:
        filtered_scope = dict(request.scope)
        filtered_scope["headers"] = [
            (k, v)
            for k, v in request.scope.get("headers", [])
            if k.lower() != b"x-gap-connector-auth"
        ]
        auth_request = Request(filtered_scope)
    user, owner_id = await _authenticate_a2a(auth_request)
    role = str(user.get("role") or "").lower()
    scope = str(user.get("_api_key_scope") or "").lower()
    if role != "admin" and SCOPE_HIERARCHY.get(scope, 0) < SCOPE_HIERARCHY.get("admin", 99):
        raise HTTPException(
            status_code=403,
            detail="Fleet introspection requires admin authorization (PROF-006)",
        )
    if a2a_cfg.require_mtls_or_ipc:
        scope_origin = str(request.scope.get("transport_origin") or "").strip().lower()
        is_ipc = scope_origin == TransportOrigin.LOCAL_UNIX_SOCKET.value
        is_scope_mtls = bool(request.scope.get("mtls_verified"))
        client_cert = str(request.headers.get("x-client-cert-verified", "")).strip().lower()
        is_trusted_gateway_mtls = bool(
            verified_connector_proxy and client_cert == "true"
        )
        if not (is_ipc or is_scope_mtls or is_trusted_gateway_mtls):
            raise HTTPException(
                status_code=403,
                detail="Fleet introspection requires verified mTLS or local Unix IPC peer credentials (PROF-005)",
            )
    # Loop / hop guard (`PROF-008`, `INV-20`)
    raw_hop = str(request.headers.get("x-gap-hop-count") or "0").strip()
    try:
        hop = int(raw_hop)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="invalid x-gap-hop-count") from exc
    if hop < 0 or hop >= int(settings.GAP_MAX_HOPS):
        raise HTTPException(status_code=400, detail="fleet introspection max hops exceeded (INV-20)")
    node_id = settings.GAP_CONNECTOR_ID or "infitrans-web"
    trace_hdr = str(request.headers.get("x-gap-trace-path") or "")
    trace_nodes = [t.strip() for t in trace_hdr.split(",") if t.strip()]
    if node_id in trace_nodes:
        raise HTTPException(status_code=400, detail="fleet introspection cycle detected (INV-20)")
    tenant_id = str(user.get("tenant_id") or owner_id or "default")
    descriptor = {
        "nodeId": node_id,
        "tenantId": tenant_id,
        "trustTier": "T0",
        "runtimeProfile": a2a_cfg.runtime_profile,
        "maxTrustTier": a2a_cfg.max_trust_tier,
        "hopCount": hop + 1,
        "tracePath": trace_nodes + [node_id],
        "capabilities": {
            "artifactRefEnvelope": True,
            "costBudgetCap": True,
            "docsAdapter": True,
            "unoBridgeSupported": True,
        },
    }
    return JSONResponse(
        status_code=200,
        content={
            "runtimeProfile": a2a_cfg.runtime_profile,
            "maxTrustTier": a2a_cfg.max_trust_tier,
            "maxEntries": a2a_cfg.max_entries,
            "nodes": [descriptor][: a2a_cfg.max_entries],
        },
    )
