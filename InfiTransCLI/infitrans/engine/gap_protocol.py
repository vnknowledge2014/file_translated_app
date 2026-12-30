"""Native Graph Agent Protocol (GAP v2.2.0) wire types, ArtifactRef, Docs/UNO, A2A Profiles, Adaptive Engine, GAPB, FastPath, Router, CUA, NGC, AG-UI, A2A & UDS.

Shared 1:1 mirror between InfiTransCLI and InfiTrans Backend using native GAP transport only.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import ctypes
import hashlib
import hmac
import inspect
import ipaddress
import json
import math
import os
import platform
import re
import socket
import stat
import struct
import sys
import threading
import time
import unicodedata
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from enum import Enum, StrEnum
from pathlib import Path
from typing import Any, Literal, Protocol as TypingProtocol, runtime_checkable

import httpx

from infitrans.engine.gap_crypto import (
    DEFAULT_MAX_APPROVAL_TTL_MS,
    MAX_ERROR_MESSAGE_CHARS,
    GapRedactor,
    base64url_decode,
    base64url_encode,
    blake3_hash,
    blake3_keyed_hash,
    blake3_keyed_u64,
    build_snapshot_cache_envelope,
    clamp_error_message,
    compute_persisted_sha256,
    ed25519_sign,
    ed25519_verify,
    jcs_dumps,
    sign_approval_proof_v2,
    verify_approval_proof,
    verify_approval_proof_v2,
    verify_snapshot_cache_envelope,
    wrap_untrusted_envelope,
)

# ---------------------------------------------------------------------------
# Normative Protocol Constants (`NGC-*`, `CMP-*`, `INV-*`, `CUA-*`)
# ---------------------------------------------------------------------------

GAP_PROTOCOL_VERSION = "2.2.0"
GAP_SUPPORTED_SPECS: tuple[str, ...] = (
    "1.2.4",
    "1.2.6",
    "1.3.0",
    "1.4.0",
    "1.4.1",
    "1.5.0",
    "1.5.1",
    "2.0.0",
    "2.0.1",
    "2.1.0",
    "2.1.1",
    "2.2.0",
)
SUPPORTED_BRANCH_PROTOCOLS_COUNT = 18
GAP_SUPPORTED_BRANCH_PROTOCOLS: tuple[str, ...] = (
    "openapi",
    "graphql",
    "grpc",
    "sql",
    "olap",
    "surreal",
    "vector",
    "code",
    "cli",
    "ndc",
    "peer",
    "a2a",
    "browser",
    "computer",
    "lsp",
    "docs",
    "media",
    "custom",
)
GAP_RUNTIME_PROFILE_EXT_URI = "https://gap-protocol.org/ext/runtime-profile/v1"
GAP_FLEET_INTROSPECTION_EXT_URI = "https://gap-protocol.org/ext/fleet-introspection/v1"
FLEET_RUNTIME_PATH = "/a2a/v1/fleet/runtime"
FLEET_INSPECT_ACTION = "inspect_fleet_runtime"
FORBIDDEN_ARTIFACT_SCHEMES: tuple[str, ...] = ("data:", "javascript:", "about:", "blob:")
DOCS_OPERATIONS: tuple[str, ...] = (
    "doc_outline",
    "doc_search",
    "doc_section",
    "doc_links",
    "vault_open_tasks",
    "vault_canvas_graph",
    "office_read_sheet",
    "office_convert",
    "office_recalculate",
    "office_live_status",
    "office_live_read",
    "office_live_apply",
    "office_write_workbook",
    "office_write_deck",
    "vault_create_note",
    "vault_append_note",
    "vault_update_section",
    "vault_toggle_task",
)
DOCS_MUTATION_OPERATIONS: tuple[str, ...] = (
    "office_write_workbook",
    "office_write_deck",
    "office_live_apply",
    "vault_create_note",
    "vault_append_note",
    "vault_update_section",
    "vault_toggle_task",
)
NGC_WIRE_VERSION = "gap/0.1"
AG_UI_PROTOCOL_VERSION = "1.0"
A2A_PROTOCOL_VERSION = "1.0"
DEFAULT_MAX_HOPS = 4

GAPB_MAGIC = b"GAPB"
GAPB_VERSION_V1 = 1
GAPB_HEADER_LEN = 10
GAPB_FLAG_BATCH = 0x01
GAPB_FLAG_REQUEST = 0x02
GAPB_FLAG_RESPONSE = 0x04
DEFAULT_MAX_FRAME_BYTES = 4 * 1024 * 1024
MAX_WIRE_BATCH_SIZE = 64

WaitStrategy = Literal["blocking", "adaptive", "yield", "busy_spin"]
VALID_WAIT_STRATEGIES: frozenset[str] = frozenset(
    ("blocking", "adaptive", "yield", "busy_spin")
)
RuntimeTopology = Literal["work_stealing", "thread_per_core"]
VALID_RUNTIME_TOPOLOGIES: frozenset[str] = frozenset(
    ("work_stealing", "thread_per_core")
)

ATTR_TRANSPORT_ORIGIN = "transport_origin"
ATTR_TRANSPORT_UID = "transport_uid"
ATTR_TRANSPORT_FINGERPRINT = "transport_fingerprint"

DEFAULT_RESPONSE_CACHE_MAX_ENTRIES = 10_000
DEFAULT_RESPONSE_CACHE_TTL_SECS = 60
DEFAULT_RESPONSE_CACHE_MAX_ENTRY_BYTES = 256 * 1024
DEFAULT_CLUSTER_REPLICAS = 1
MAX_CLUSTER_REPLICAS = 10_000

SPOOFED_TRANSPORT_ORIGIN_HEADERS: frozenset[str] = frozenset(
    (
        "transport-origin",
        "transport_origin",
        "x-transport-origin",
        "x_transport_origin",
        "gap-transport-origin",
        "gap_transport_origin",
        "x-gap-transport-origin",
        "x_gap_transport_origin",
        "transport-uid",
        "transport_uid",
        "x-transport-uid",
        "x_transport_uid",
        "gap-transport-uid",
        "gap_transport_uid",
        "x-gap-transport-uid",
        "x_gap_transport_uid",
        "transport-fingerprint",
        "transport_fingerprint",
        "x-transport-fingerprint",
        "x_transport_fingerprint",
        "gap-transport-fingerprint",
        "gap_transport_fingerprint",
        "x-gap-transport-fingerprint",
        "x_gap_transport_fingerprint",
        "peer-uid",
        "peer_uid",
    )
)

SPOOFED_TRANSPORT_ORIGIN_JSON_KEYS: frozenset[str] = frozenset(
    (
        "transport_origin",
        "transportOrigin",
        "transport-origin",
        "x_transport_origin",
        "xTransportOrigin",
        "x-transport-origin",
        "gap_transport_origin",
        "gapTransportOrigin",
        "gap-transport-origin",
        "x_gap_transport_origin",
        "xGapTransportOrigin",
        "x-gap-transport-origin",
        "transport_uid",
        "transportUid",
        "transport-uid",
        "x_transport_uid",
        "xTransportUid",
        "x-transport-uid",
        "gap_transport_uid",
        "gapTransportUid",
        "gap-transport-uid",
        "x_gap_transport_uid",
        "xGapTransportUid",
        "x-gap-transport-uid",
        "transport_fingerprint",
        "transportFingerprint",
        "transport-fingerprint",
        "x_transport_fingerprint",
        "xTransportFingerprint",
        "x-transport-fingerprint",
        "gap_transport_fingerprint",
        "gapTransportFingerprint",
        "gap-transport-fingerprint",
        "x_gap_transport_fingerprint",
        "xGapTransportFingerprint",
        "x-gap-transport-fingerprint",
        "peer_uid",
        "peerUid",
        "peer-uid",
    )
)

MAX_DECIDE_QUESTIONS = 32
MAX_DECIDE_CHOICES = 16

A2A_CONTENT_TYPE = "application/a2a+json"
A2A_CANONICAL_METHODS: tuple[str, ...] = (
    "SendMessage",
    "SendStreamingMessage",
    "GetTask",
    "ListTasks",
    "CancelTask",
    "SubscribeToTask",
)
A2A_METHOD_ALIASES: dict[str, str] = {
    "message/send": "SendMessage",
    "message/stream": "SendStreamingMessage",
    "tasks/get": "GetTask",
    "tasks/list": "ListTasks",
    "tasks/cancel": "CancelTask",
    "tasks/resubscribe": "SubscribeToTask",
}
A2A_TERMINAL_STATES: frozenset[str] = frozenset(
    (
        "TASK_STATE_COMPLETED",
        "TASK_STATE_FAILED",
        "TASK_STATE_CANCELED",
        "TASK_STATE_REJECTED",
    )
)
A2A_INTERRUPTED_STATES: frozenset[str] = frozenset(
    ("TASK_STATE_INPUT_REQUIRED", "TASK_STATE_AUTH_REQUIRED")
)

DEFAULT_TIMEOUT_MS = 60_000
DEFAULT_HEALTH_TIMEOUT_MS = 500
DEFAULT_MAX_IN_FLIGHT = 256
DEFAULT_MAX_LINE_BYTES = 4 * 1024 * 1024
DEFAULT_MAX_ERROR_DETAILS_BYTES = 4 * 1024
DEFAULT_SATURATED_RETRY_AFTER_MS = 100
DEFAULT_MAX_ROWS_PER_CHUNK = 256
DEFAULT_MAX_SKETCH_SAMPLE = 100_000
DEFAULT_CURSOR_TTL_SECONDS = 900
MIN_CURSOR_TTL_SECONDS = 600
MAX_EXPR_DEPTH = 64

GAP_TRACE_EXT_URI = "https://gap-protocol.org/ext/trace/v1"

JSONRPC_PARSE_ERROR = -32700
JSONRPC_INVALID_REQUEST = -32600
JSONRPC_METHOD_NOT_FOUND = -32601
JSONRPC_INVALID_PARAMS = -32602
JSONRPC_CONNECTOR_ERROR = -32001

NGC_HTTP_STATUS_MAP: dict[str, int] = {
    "ERROR_CODE_UNSPECIFIED": 500,
    "INVALID_ARGUMENT": 400,
    "NOT_FOUND": 404,
    "PERMISSION_DENIED": 403,
    "UNAUTHENTICATED": 401,
    "RESOURCE_EXHAUSTED": 429,
    "FAILED_PRECONDITION": 412,
    "DEADLINE_EXCEEDED": 504,
    "CANCELLED": 499,
    "UNAVAILABLE": 503,
    "UNIMPLEMENTED": 501,
    "INTERNAL": 500,
    "CONFLICT": 409,
    "UPSTREAM_ERROR": 502,
    "APPROVAL_REQUIRED": 403,
}

NGC_RPC_METHODS: tuple[str, ...] = (
    "Describe",
    "Query",
    "Mutate",
    "Subscribe",
    "StartTask",
    "GetTask",
    "CancelTask",
    "WatchTask",
    "Sketch",
    "Health",
    "Explain",
)

STREAMING_NGC_METHODS: frozenset[str] = frozenset(("Query", "Subscribe", "WatchTask"))

PROTOCOL_VALUES: tuple[str, ...] = (
    "PROTOCOL_UNSPECIFIED",
    "SQL",
    "REST",
    "GRPC",
    "GRAPHQL",
    "A2A",
    "CLI",
    "CODE_GRAPH",
    "CUSTOM",
)
OP_KIND_VALUES: tuple[str, ...] = (
    "OP_KIND_UNSPECIFIED",
    "QUERY",
    "MUTATION",
    "SUBSCRIPTION",
    "TASK",
)
SIDE_EFFECT_HINT_VALUES: tuple[str, ...] = (
    "SIDE_EFFECT_UNSPECIFIED",
    "SE_NONE",
    "SE_REVERSIBLE",
    "SE_IRREVERSIBLE",
)
PAGINATION_KIND_VALUES: tuple[str, ...] = (
    "PAGINATION_NONE",
    "PAGINATION_CURSOR",
    "PAGINATION_OFFSET",
)
PREDICATE_OP_VALUES: tuple[str, ...] = (
    "PREDICATE_OP_UNSPECIFIED",
    "P_EQ",
    "P_NE",
    "P_GT",
    "P_GTE",
    "P_LT",
    "P_LTE",
    "P_IN",
    "P_CONTAINS",
    "P_STARTS_WITH",
    "P_EXISTS",
    "P_AND",
    "P_OR",
    "P_NOT",
)
_PREDICATE_OP_BY_NUM: dict[int, str] = {
    idx: name for idx, name in enumerate(PREDICATE_OP_VALUES)
}
_VALID_PREDICATE_OPS: frozenset[str] = frozenset(PREDICATE_OP_VALUES[1:])

PRINCIPAL_KIND_VALUES: tuple[str, ...] = (
    "PRINCIPAL_KIND_UNSPECIFIED",
    "HUMAN",
    "AGENT",
    "SERVICE",
)
_PRINCIPAL_KIND_BY_NUM: dict[int, str] = {
    idx: name for idx, name in enumerate(PRINCIPAL_KIND_VALUES)
}

MUTATION_OUTCOME_VALUES: tuple[str, ...] = (
    "MUTATION_OUTCOME_UNSPECIFIED",
    "OUTCOME_APPLIED",
    "OUTCOME_DRY_RUN",
    "OUTCOME_REJECTED",
)
TASK_STATE_VALUES: tuple[str, ...] = (
    "TASK_STATE_UNSPECIFIED",
    "SUBMITTED",
    "WORKING",
    "INPUT_REQUIRED",
    "AUTH_REQUIRED",
    "COMPLETED",
    "FAILED",
    "CANCELED",
    "REJECTED",
)
SERVING_STATUS_VALUES: tuple[str, ...] = (
    "SERVING_STATUS_UNSPECIFIED",
    "SERVING",
    "DEGRADED",
    "NOT_SERVING",
)

AG_UI_EVENT_TYPES: frozenset[str] = frozenset(
    (
        "RUN_STARTED",
        "RUN_FINISHED",
        "RUN_ERROR",
        "STEP_STARTED",
        "STEP_FINISHED",
        "TEXT_MESSAGE_START",
        "TEXT_MESSAGE_CONTENT",
        "TEXT_MESSAGE_END",
        "TOOL_CALL_START",
        "TOOL_CALL_ARGS",
        "TOOL_CALL_END",
        "TOOL_CALL_RESULT",
        "STATE_SNAPSHOT",
        "STATE_DELTA",
        "ACTIVITY_SNAPSHOT",
        "RAW",
        "CUSTOM",
    )
)


# ---------------------------------------------------------------------------
# Errors & Sanitization (`NGC-060`..`063`, `NGC-093 (e)`, `INV-15`)
# ---------------------------------------------------------------------------


class NgcError(Exception):
    """Structured GAP Native Graph Connector error (`gap.ngc.v1.NgcError`)."""

    def __init__(
        self,
        code: str = "INTERNAL",
        message: str = "",
        *,
        retryable: bool = False,
        retry_after_ms: int = 0,
        details: dict[str, Any] | None = None,
    ) -> None:
        norm_code = code if code in NGC_HTTP_STATUS_MAP else "ERROR_CODE_UNSPECIFIED"
        self.code: str = norm_code
        self.message: str = str(message)
        self.retryable: bool = bool(retryable)
        self.retry_after_ms: int = max(0, int(retry_after_ms))
        self.details: dict[str, Any] | None = (
            dict(details) if isinstance(details, dict) else None
        )
        super().__init__(self.message)

    def http_status(self) -> int:
        """Returns the HTTP status code mapped per `NGC-094`."""
        return NGC_HTTP_STATUS_MAP.get(self.code, 500)

    def retry_after_seconds(self) -> int | None:
        """Whole-second ceiling Retry-After hint for `RESOURCE_EXHAUSTED`."""
        if self.code == "RESOURCE_EXHAUSTED" and self.retry_after_ms > 0:
            return (self.retry_after_ms + 999) // 1000
        return None

    def to_dict(self) -> dict[str, Any]:
        """Serializes to canonical Protobuf JSON `NgcError` representation."""
        out: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
        }
        if self.retryable:
            out["retryable"] = True
        if self.retry_after_ms > 0:
            out["retryAfterMs"] = self.retry_after_ms
        if self.details is not None:
            out["details"] = self.details
        return out

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> NgcError:
        """Parses an `NgcError` from a JSON object."""
        code = raw.get("code", "INTERNAL")
        if isinstance(code, int) and not isinstance(code, bool):
            code_map = list(NGC_HTTP_STATUS_MAP.keys())
            code = code_map[code] if 0 <= code < len(code_map) else "ERROR_CODE_UNSPECIFIED"
        if not isinstance(code, str) or code not in NGC_HTTP_STATUS_MAP:
            code = "ERROR_CODE_UNSPECIFIED"
        msg = str(raw.get("message", ""))
        retryable = bool(raw.get("retryable", False))
        raw_ram = raw.get("retryAfterMs", raw.get("retry_after_ms", 0))
        retry_after_ms = (
            int(raw_ram)
            if isinstance(raw_ram, int) and not isinstance(raw_ram, bool)
            else 0
        )
        details = raw.get("details")
        return cls(
            code=code,
            message=msg,
            retryable=retryable,
            retry_after_ms=retry_after_ms,
            details=details if isinstance(details, dict) else None,
        )


_DEFAULT_REDACTOR = GapRedactor()


def sanitize_ngc_error(
    err: NgcError | dict[str, Any],
    redactor: GapRedactor | None = None,
    *,
    max_details_bytes: int = DEFAULT_MAX_ERROR_DETAILS_BYTES,
) -> NgcError:
    """Redacts secrets, clamps message <= 300 chars, and drops details > 4 KiB (`NGC-093 (e)`)."""
    active_redactor = redactor or _DEFAULT_REDACTOR
    parsed = err if isinstance(err, NgcError) else NgcError.from_dict(err)
    clean_msg = active_redactor.redact_error_message(
        parsed.message, max_chars=MAX_ERROR_MESSAGE_CHARS
    )
    clean_details: dict[str, Any] | None = None
    if parsed.details is not None:
        redacted_details = active_redactor.redact_value(parsed.details)
        if isinstance(redacted_details, dict):
            try:
                encoded = json.dumps(
                    redacted_details, separators=(",", ":"), ensure_ascii=False
                ).encode("utf-8")
                if len(encoded) <= max_details_bytes:
                    clean_details = redacted_details
            except (TypeError, ValueError):
                clean_details = None
    return NgcError(
        code=parsed.code,
        message=clean_msg,
        retryable=parsed.retryable,
        retry_after_ms=parsed.retry_after_ms,
        details=clean_details,
    )


# ---------------------------------------------------------------------------
# CallContext & Loop / Hop / Deadline Validation (`INV-12`, `INV-20`, `NGC-042`)
# ---------------------------------------------------------------------------


def _pick_field(obj: dict[str, Any], camel: str, snake: str, default: Any = None) -> Any:
    if camel in obj:
        return obj[camel]
    if snake in obj:
        return obj[snake]
    return default


def _parse_int_field(val: Any, field_name: str, *, allow_str: bool = False) -> int:
    if val is None:
        return 0
    if isinstance(val, bool):
        raise NgcError("INVALID_ARGUMENT", f"`{field_name}` cannot be boolean")
    if isinstance(val, int):
        return val
    if allow_str and isinstance(val, str):
        s = val.strip()
        if not s:
            return 0
        try:
            return int(s, 10)
        except ValueError as exc:
            raise NgcError(
                "INVALID_ARGUMENT", f"`{field_name}` must be a base-10 integer string"
            ) from exc
    raise NgcError("INVALID_ARGUMENT", f"`{field_name}` must be an integer")


@dataclass
class Principal:
    """Caller identity passed in `CallContext` (never holds raw bearer tokens)."""

    id: str = ""
    kind: str = "PRINCIPAL_KIND_UNSPECIFIED"
    delegation_chain: list[str] = field(default_factory=list)
    scopes: list[str] = field(default_factory=list)
    attributes: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.id:
            out["id"] = self.id
        if self.kind != "PRINCIPAL_KIND_UNSPECIFIED":
            out["kind"] = self.kind
        if self.delegation_chain:
            out["delegationChain"] = list(self.delegation_chain)
        if self.scopes:
            out["scopes"] = list(self.scopes)
        if self.attributes:
            out["attributes"] = dict(self.attributes)
        return out

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Principal:
        if not isinstance(raw, dict):
            raise NgcError("INVALID_ARGUMENT", "principal must be a JSON object")
        pid = str(raw.get("id", ""))
        raw_kind = raw.get("kind", "PRINCIPAL_KIND_UNSPECIFIED")
        if isinstance(raw_kind, int) and not isinstance(raw_kind, bool):
            kind = _PRINCIPAL_KIND_BY_NUM.get(raw_kind, "PRINCIPAL_KIND_UNSPECIFIED")
        elif isinstance(raw_kind, str) and raw_kind in PRINCIPAL_KIND_VALUES:
            kind = raw_kind
        else:
            raise NgcError("INVALID_ARGUMENT", f"invalid PrincipalKind: {raw_kind!r}")
        raw_del = _pick_field(raw, "delegationChain", "delegation_chain", [])
        if not isinstance(raw_del, list) or not all(isinstance(x, str) for x in raw_del):
            raise NgcError("INVALID_ARGUMENT", "principal.delegationChain must be string list")
        raw_scopes = raw.get("scopes", [])
        if not isinstance(raw_scopes, list) or not all(isinstance(x, str) for x in raw_scopes):
            raise NgcError("INVALID_ARGUMENT", "principal.scopes must be string list")
        raw_attrs = raw.get("attributes", {})
        if not isinstance(raw_attrs, dict):
            raise NgcError("INVALID_ARGUMENT", "principal.attributes must be object")
        scrubbed_attrs = _DEFAULT_REDACTOR.redact_value(
            {str(k): str(v) for k, v in raw_attrs.items()}
        )
        return cls(
            id=pid,
            kind=kind,
            delegation_chain=list(raw_del),
            scopes=list(raw_scopes),
            attributes=scrubbed_attrs,
        )


@dataclass
class CallContext:
    """Validated NGC `CallContext` (`proto/gap/ngc/v1/ngc.proto`)."""

    tenant_id: str = ""
    request_id: str = ""
    traceparent: str = ""
    deadline_unix_ms: int = 0
    remaining_cost_units: int = 0
    principal: Principal | None = None
    hop_count: int = 0
    trace_path: list[str] = field(default_factory=list)
    idempotency_key: str = ""
    snapshot_generation: int = 0
    effective_deadline_ms: int = 0

    def remaining_timeout_s(self, *, now_ms: int | None = None) -> float:
        """Returns remaining seconds until `effective_deadline_ms`."""
        cur = int(time.time() * 1000) if now_ms is None else now_ms
        rem_ms = max(0, self.effective_deadline_ms - cur)
        return rem_ms / 1000.0

    def advance(
        self, node_id: str, *, max_hops: int = DEFAULT_MAX_HOPS
    ) -> CallContext:
        """Advances `hop_count + 1` and appends `node_id` to `trace_path` (`NGC-042`)."""
        if node_id in self.trace_path:
            raise NgcError(
                "FAILED_PRECONDITION",
                f"GAP_LOOP_DETECTED: node `{node_id}` already in trace_path",
                details={"gap_code": "GAP_LOOP_DETECTED"},
            )
        next_hop = self.hop_count + 1
        if next_hop > max_hops:
            raise NgcError(
                "FAILED_PRECONDITION",
                f"GAP_LOOP_DETECTED: hopCount {next_hop} exceeds max_hops {max_hops}",
                details={"gap_code": "GAP_LOOP_DETECTED", "subcode": "GAP_HOP_LIMIT"},
            )
        return CallContext(
            tenant_id=self.tenant_id,
            request_id=self.request_id,
            traceparent=self.traceparent,
            deadline_unix_ms=self.deadline_unix_ms,
            remaining_cost_units=self.remaining_cost_units,
            principal=copy.deepcopy(self.principal),
            hop_count=next_hop,
            trace_path=[*self.trace_path, node_id],
            idempotency_key=self.idempotency_key,
            snapshot_generation=self.snapshot_generation,
            effective_deadline_ms=self.effective_deadline_ms,
        )

    def to_dict(self) -> dict[str, Any]:
        """Serializes to canonical Protobuf JSON `CallContext` representation."""
        out: dict[str, Any] = {}
        if self.tenant_id:
            out["tenantId"] = self.tenant_id
        if self.request_id:
            out["requestId"] = self.request_id
        if self.traceparent:
            out["traceparent"] = self.traceparent
        if self.deadline_unix_ms:
            out["deadlineUnixMs"] = str(self.deadline_unix_ms)
        if self.remaining_cost_units:
            out["remainingCostUnits"] = self.remaining_cost_units
        if self.principal is not None:
            out["principal"] = self.principal.to_dict()
        if self.hop_count:
            out["hopCount"] = self.hop_count
        if self.trace_path:
            out["tracePath"] = list(self.trace_path)
        if self.idempotency_key:
            out["idempotencyKey"] = self.idempotency_key
        if self.snapshot_generation:
            out["snapshotGeneration"] = str(self.snapshot_generation)
        return out


def parse_call_context(
    raw_ctx: dict[str, Any] | CallContext | None,
    default_timeout_ms: int = DEFAULT_TIMEOUT_MS,
    max_hops: int = DEFAULT_MAX_HOPS,
    connector_id: str = "infitrans",
    *,
    now_ms: int | None = None,
) -> CallContext:
    """Parses and validates `CallContext`, enforcing deadline, hop ceiling, and loop guard."""
    if default_timeout_ms <= 0:
        raise NgcError("INVALID_ARGUMENT", "default_timeout_ms must be >= 1")
    if max_hops < 0:
        raise NgcError("INVALID_ARGUMENT", "max_hops must be >= 0")

    current_ms = int(time.time() * 1000) if now_ms is None else now_ms

    if raw_ctx is None:
        raw_dict: dict[str, Any] = {}
    elif isinstance(raw_ctx, CallContext):
        raw_dict = raw_ctx.to_dict()
    elif isinstance(raw_ctx, dict):
        raw_dict = raw_ctx
    else:
        raise NgcError("INVALID_ARGUMENT", "CallContext must be a JSON object")

    tenant_id = _pick_field(raw_dict, "tenantId", "tenant_id", "")
    request_id = _pick_field(raw_dict, "requestId", "request_id", "")
    traceparent = raw_dict.get("traceparent", "")
    idempotency_key = _pick_field(raw_dict, "idempotencyKey", "idempotency_key", "")
    for s_name, s_val in (
        ("tenantId", tenant_id),
        ("requestId", request_id),
        ("traceparent", traceparent),
        ("idempotencyKey", idempotency_key),
    ):
        if not isinstance(s_val, str):
            raise NgcError("INVALID_ARGUMENT", f"CallContext.{s_name} must be a string")

    deadline_unix_ms = _parse_int_field(
        _pick_field(raw_dict, "deadlineUnixMs", "deadline_unix_ms", 0),
        "deadlineUnixMs",
        allow_str=True,
    )
    remaining_cost_units = _parse_int_field(
        _pick_field(raw_dict, "remainingCostUnits", "remaining_cost_units", 0),
        "remainingCostUnits",
    )
    hop_count = _parse_int_field(
        _pick_field(raw_dict, "hopCount", "hop_count", 0),
        "hopCount",
    )
    snapshot_generation = _parse_int_field(
        _pick_field(raw_dict, "snapshotGeneration", "snapshot_generation", 0),
        "snapshotGeneration",
        allow_str=True,
    )
    if remaining_cost_units < 0 or hop_count < 0 or snapshot_generation < 0:
        raise NgcError("INVALID_ARGUMENT", "CallContext unsigned integer cannot be negative")

    raw_trace_path = _pick_field(raw_dict, "tracePath", "trace_path", [])
    if raw_trace_path is None:
        trace_path: list[str] = []
    elif isinstance(raw_trace_path, list) and all(isinstance(x, str) for x in raw_trace_path):
        trace_path = list(raw_trace_path)
    else:
        raise NgcError("INVALID_ARGUMENT", "CallContext.tracePath must be a string list")

    raw_principal = raw_dict.get("principal")
    principal = Principal.from_dict(raw_principal) if raw_principal is not None else None

    # INV-20 / NGC-042: Loop detection and hop-limit checks
    if connector_id and connector_id in trace_path:
        raise NgcError(
            "FAILED_PRECONDITION",
            f"GAP_LOOP_DETECTED: node `{connector_id}` already in tracePath",
            details={"gap_code": "GAP_LOOP_DETECTED"},
        )
    if hop_count > max_hops:
        raise NgcError(
            "FAILED_PRECONDITION",
            f"GAP_LOOP_DETECTED: hopCount {hop_count} exceeds max_hops {max_hops}",
            details={"gap_code": "GAP_LOOP_DETECTED", "subcode": "GAP_HOP_LIMIT"},
        )

    # INV-12 / NGC-093 (a): Deadline validation
    if deadline_unix_ms < 0:
        raise NgcError("DEADLINE_EXCEEDED", "CallContext.deadlineUnixMs expired")
    if deadline_unix_ms > 0:
        if deadline_unix_ms <= current_ms:
            raise NgcError("DEADLINE_EXCEEDED", "CallContext.deadlineUnixMs expired")
        effective_deadline_ms = deadline_unix_ms
    else:
        effective_deadline_ms = current_ms + default_timeout_ms

    return CallContext(
        tenant_id=tenant_id,
        request_id=request_id,
        traceparent=traceparent,
        deadline_unix_ms=deadline_unix_ms,
        remaining_cost_units=remaining_cost_units,
        principal=principal,
        hop_count=hop_count,
        trace_path=trace_path,
        idempotency_key=idempotency_key,
        snapshot_generation=snapshot_generation,
        effective_deadline_ms=effective_deadline_ms,
    )


# ---------------------------------------------------------------------------
# InFlightLimiter (`NGC-071`, `NGC-093 (c)`)
# ---------------------------------------------------------------------------


class _InFlightPermit:
    """RAII permit supporting both sync (`with`) and async (`async with`) release."""

    def __init__(self, limiter: InFlightLimiter) -> None:
        self._limiter = limiter
        self._released = False
        self._lock = threading.Lock()

    def release(self) -> None:
        with self._lock:
            if not self._released:
                self._released = True
                self._limiter._release_one()

    def __enter__(self) -> _InFlightPermit:
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.release()

    async def __aenter__(self) -> _InFlightPermit:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        self.release()


class InFlightLimiter:
    """Non-blocking concurrency cap rejecting saturation immediately (`NGC-093 (c)`)."""

    def __init__(
        self,
        max_in_flight: int = DEFAULT_MAX_IN_FLIGHT,
        *,
        retry_after_ms: int = DEFAULT_SATURATED_RETRY_AFTER_MS,
    ) -> None:
        if max_in_flight < 1:
            raise ValueError("max_in_flight must be >= 1")
        self.max_in_flight = int(max_in_flight)
        self.retry_after_ms = max(1, int(retry_after_ms))
        self._lock = threading.Lock()
        self._in_flight = 0

    @property
    def in_flight(self) -> int:
        with self._lock:
            return self._in_flight

    @property
    def available(self) -> int:
        with self._lock:
            return max(0, self.max_in_flight - self._in_flight)

    def try_acquire(self) -> _InFlightPermit:
        """Non-blocking acquire; raises retryable `RESOURCE_EXHAUSTED` on saturation."""
        with self._lock:
            if self._in_flight >= self.max_in_flight:
                raise NgcError(
                    "RESOURCE_EXHAUSTED",
                    "server max_in_flight saturated",
                    retryable=True,
                    retry_after_ms=self.retry_after_ms,
                )
            self._in_flight += 1
        return _InFlightPermit(self)

    def acquire(self) -> _InFlightPermit:
        """Alias of `try_acquire()` usable with `with` or `async with`."""
        return self.try_acquire()

    def _release_one(self) -> None:
        with self._lock:
            if self._in_flight > 0:
                self._in_flight -= 1

    def __enter__(self) -> _InFlightPermit:
        return self.try_acquire()

    def __exit__(self, *_exc: Any) -> None:
        self._release_one()

    async def __aenter__(self) -> _InFlightPermit:
        return self.try_acquire()

    async def __aexit__(self, *_exc: Any) -> None:
        self._release_one()


# ---------------------------------------------------------------------------
# QueryRequest / QueryResponse / foreach Batching (`NGC-020`, `NGC-096`)
# ---------------------------------------------------------------------------


@dataclass
class VariableSet:
    """Single `foreach` variable assignment (`gap.ngc.v1.VariableSet`)."""

    index: int
    values: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"index": self.index, "values": dict(self.values)}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> VariableSet:
        idx = raw.get("index", 0)
        if isinstance(idx, bool) or not isinstance(idx, int) or idx < 0:
            raise NgcError("INVALID_ARGUMENT", "VariableSet.index must be non-negative int")
        vals = raw.get("values")
        if vals is None:
            vals = {}
        elif not isinstance(vals, dict):
            raise NgcError("INVALID_ARGUMENT", "VariableSet.values must be JSON object")
        return cls(index=idx, values=dict(vals))


@dataclass
class SlotRows:
    """Per-slot `foreach` result carrying rows and explicit upstream `truncated` flag."""

    rows: list[dict[str, Any]] = field(default_factory=list)
    truncated: bool = False


@dataclass
class RowSetChunk:
    """Chunk emitted for one `foreach` index (`gap.ngc.v1.RowSetChunk`)."""

    foreach_index: int
    rows: list[dict[str, Any]] = field(default_factory=list)
    last_for_index: bool = False
    error: NgcError | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "foreachIndex": self.foreach_index,
            "rows": list(self.rows),
            "lastForIndex": self.last_for_index,
        }
        if self.error is not None:
            out["error"] = self.error.to_dict()
        return out

    def to_query_response_dict(self) -> dict[str, Any]:
        return {"rows": self.to_dict()}


@dataclass
class Complete:
    """Terminal frame of a `Query` stream (`gap.ngc.v1.Complete`)."""

    next_cursor: str = ""
    truncated: bool = False
    rows_total: int = 0
    upstream_calls: int = 0
    latency_us: int = 0

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "rowsTotal": str(self.rows_total),
            "upstreamCalls": self.upstream_calls,
            "latencyUs": self.latency_us,
        }
        if self.next_cursor:
            out["nextCursor"] = self.next_cursor
        if self.truncated:
            out["truncated"] = True
        return out

    def to_query_response_dict(self) -> dict[str, Any]:
        return {"complete": self.to_dict()}


@dataclass
class QueryResponse:
    """Wire frame of `Query` (`oneof chunk { RowSetChunk rows = 1; Complete complete = 2; }`)."""

    rows: RowSetChunk | None = None
    complete: Complete | None = None

    def to_dict(self) -> dict[str, Any]:
        if self.rows is not None:
            return {"rows": self.rows.to_dict()}
        if self.complete is not None:
            return {"complete": self.complete.to_dict()}
        return {}


def _canonicalize_foreach_value(val: Any) -> Any:
    """Normalizes JSON values matching Rust `CanonicalKey` (`1 == 1.0`, `-0.0 == 0`)."""
    if val is None or isinstance(val, (bool, str)):
        return val
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        if val == 0.0:
            return 0
        if math.isfinite(val) and val.is_integer() and abs(val) <= 9_007_199_254_740_992:
            return int(val)
        return val
    if isinstance(val, (list, tuple)):
        return [_canonicalize_foreach_value(item) for item in val]
    if isinstance(val, dict):
        return {str(k): _canonicalize_foreach_value(v) for k, v in val.items()}
    raise NgcError("INVALID_ARGUMENT", f"Unsupported foreach value type: {type(val).__name__}")


def _canonical_foreach_key(values: dict[str, Any]) -> str:
    return jcs_dumps(_canonicalize_foreach_value(values))


def _emit_rows_for_index(
    index: int,
    rows: list[dict[str, Any]],
    max_rows_per_chunk: int,
) -> list[RowSetChunk]:
    step = max(1, max_rows_per_chunk)
    if not rows:
        return [RowSetChunk(foreach_index=index, rows=[], last_for_index=True)]
    chunks: list[RowSetChunk] = []
    total_slices = (len(rows) + step - 1) // step
    for slice_idx in range(total_slices):
        start = slice_idx * step
        slice_rows = rows[start : start + step]
        chunks.append(
            RowSetChunk(
                foreach_index=index,
                rows=list(slice_rows),
                last_for_index=(slice_idx + 1 == total_slices),
            )
        )
    return chunks


async def execute_foreach_batch(
    variable_sets: Iterable[VariableSet | dict[str, Any]],
    batch_fn: Callable[[list[dict[str, Any]]], Any],
    *,
    max_batch_size: int = 64,
    max_in_flight: int = 4,
    max_rows_per_chunk: int = DEFAULT_MAX_ROWS_PER_CHUNK,
    max_response_bytes: int = 0,
    deadline_unix_ms: int = 0,
    cancel_event: asyncio.Event | None = None,
    redactor: GapRedactor | None = None,
) -> list[QueryResponse]:
    """Evaluates `foreach` variable sets in deduplicated, concurrency-bounded batches (`NGC-096`)."""
    if max_batch_size <= 0:
        raise NgcError(
            "INVALID_ARGUMENT",
            "foreach max_batch_size must be >= 1 (0 means foreach unsupported, NGC-015)",
        )
    if max_in_flight <= 0:
        raise NgcError("INVALID_ARGUMENT", "foreach max_in_flight must be >= 1")

    started_ns = time.monotonic_ns()
    seen_indices: set[int] = set()
    distinct_by_key: dict[str, int] = {}
    distinct_groups: list[tuple[dict[str, Any], list[int]]] = []

    for raw_vs in variable_sets:
        vs = raw_vs if isinstance(raw_vs, VariableSet) else VariableSet.from_dict(raw_vs)
        if vs.index in seen_indices:
            raise NgcError(
                "INVALID_ARGUMENT",
                f"duplicate foreach VariableSet.index {vs.index}",
            )
        seen_indices.add(vs.index)
        canon_key = _canonical_foreach_key(vs.values)
        pos = distinct_by_key.get(canon_key)
        if pos is None:
            distinct_by_key[canon_key] = len(distinct_groups)
            distinct_groups.append((dict(vs.values), [vs.index]))
        else:
            distinct_groups[pos][1].append(vs.index)

    if not distinct_groups:
        latency_us = max(0, (time.monotonic_ns() - started_ns) // 1000)
        return [
            QueryResponse(
                complete=Complete(
                    next_cursor="",
                    truncated=False,
                    rows_total=0,
                    upstream_calls=0,
                    latency_us=latency_us,
                )
            )
        ]

    batches: list[list[tuple[dict[str, Any], list[int]]]] = [
        distinct_groups[i : i + max_batch_size]
        for i in range(0, len(distinct_groups), max_batch_size)
    ]

    sem = asyncio.Semaphore(max_in_flight)
    upstream_calls = 0
    calls_lock = asyncio.Lock()
    slot_truncated = False

    async def _run_batch(
        batch_groups: list[tuple[dict[str, Any], list[int]]],
    ) -> list[RowSetChunk]:
        nonlocal upstream_calls, slot_truncated
        async with sem:
            if cancel_event is not None and cancel_event.is_set():
                err = sanitize_ngc_error(
                    NgcError("CANCELLED", "foreach cancelled"), redactor
                )
                return [
                    RowSetChunk(
                        foreach_index=idx, rows=[], last_for_index=True, error=err
                    )
                    for _, indices in batch_groups
                    for idx in indices
                ]
            if deadline_unix_ms > 0 and int(time.time() * 1000) >= deadline_unix_ms:
                err = sanitize_ngc_error(
                    NgcError("DEADLINE_EXCEEDED", "foreach deadline exceeded"), redactor
                )
                return [
                    RowSetChunk(
                        foreach_index=idx, rows=[], last_for_index=True, error=err
                    )
                    for _, indices in batch_groups
                    for idx in indices
                ]

            async with calls_lock:
                upstream_calls += 1

            inputs = [copy.deepcopy(vals) for vals, _ in batch_groups]
            try:
                raw_result = batch_fn(inputs)
                if inspect.isawaitable(raw_result):
                    raw_result = await raw_result
            except NgcError as exc:
                err = sanitize_ngc_error(exc, redactor)
                return [
                    RowSetChunk(
                        foreach_index=idx, rows=[], last_for_index=True, error=err
                    )
                    for _, indices in batch_groups
                    for idx in indices
                ]
            except Exception as exc:
                err = sanitize_ngc_error(
                    NgcError("UPSTREAM_ERROR", str(exc) or "foreach batch failed"),
                    redactor,
                )
                return [
                    RowSetChunk(
                        foreach_index=idx, rows=[], last_for_index=True, error=err
                    )
                    for _, indices in batch_groups
                    for idx in indices
                ]

            if not isinstance(raw_result, list) or len(raw_result) != len(batch_groups):
                actual_len = len(raw_result) if isinstance(raw_result, list) else -1
                err = sanitize_ngc_error(
                    NgcError(
                        "INTERNAL",
                        f"foreach upstream returned {actual_len} results for "
                        f"batch of {len(batch_groups)} distinct variable sets",
                    ),
                    redactor,
                )
                return [
                    RowSetChunk(
                        foreach_index=idx, rows=[], last_for_index=True, error=err
                    )
                    for _, indices in batch_groups
                    for idx in indices
                ]

            out_chunks: list[RowSetChunk] = []
            for (_, indices), elem in zip(batch_groups, raw_result, strict=True):
                if isinstance(elem, NgcError):
                    err = sanitize_ngc_error(elem, redactor)
                    for idx in indices:
                        out_chunks.append(
                            RowSetChunk(
                                foreach_index=idx,
                                rows=[],
                                last_for_index=True,
                                error=err,
                            )
                        )
                elif isinstance(elem, Exception):
                    err = sanitize_ngc_error(
                        NgcError("UPSTREAM_ERROR", str(elem) or "foreach slot failed"),
                        redactor,
                    )
                    for idx in indices:
                        out_chunks.append(
                            RowSetChunk(
                                foreach_index=idx,
                                rows=[],
                                last_for_index=True,
                                error=err,
                            )
                        )
                elif isinstance(elem, dict) and "error" in elem:
                    raw_err = elem["error"]
                    err_obj = (
                        raw_err
                        if isinstance(raw_err, NgcError)
                        else NgcError.from_dict(raw_err)
                        if isinstance(raw_err, dict)
                        else NgcError("UPSTREAM_ERROR", str(raw_err))
                    )
                    err = sanitize_ngc_error(err_obj, redactor)
                    for idx in indices:
                        out_chunks.append(
                            RowSetChunk(
                                foreach_index=idx,
                                rows=[],
                                last_for_index=True,
                                error=err,
                            )
                        )
                else:
                    if isinstance(elem, SlotRows):
                        slot_rows = elem.rows
                        if elem.truncated:
                            slot_truncated = True
                    elif isinstance(elem, dict) and "rows" in elem:
                        slot_rows = list(elem["rows"])
                        if elem.get("truncated"):
                            slot_truncated = True
                    elif isinstance(elem, list):
                        slot_rows = list(elem)
                    else:
                        err = sanitize_ngc_error(
                            NgcError("INTERNAL", "invalid foreach slot payload"),
                            redactor,
                        )
                        for idx in indices:
                            out_chunks.append(
                                RowSetChunk(
                                    foreach_index=idx,
                                    rows=[],
                                    last_for_index=True,
                                    error=err,
                                )
                            )
                        continue

                    for idx in indices:
                        out_chunks.extend(
                            _emit_rows_for_index(idx, slot_rows, max_rows_per_chunk)
                        )
            return out_chunks

    batch_results = await asyncio.gather(*(_run_batch(b) for b in batches))

    acc_bytes = 0
    byte_truncated = False
    rows_total = 0
    responses: list[QueryResponse] = []

    for chunk_list in batch_results:
        for chunk in chunk_list:
            if chunk.error is None:
                if byte_truncated:
                    chunk.rows = []
                    if not chunk.last_for_index:
                        continue
                elif max_response_bytes > 0 and chunk.rows:
                    kept: list[dict[str, Any]] = []
                    for row in chunk.rows:
                        row_bytes = len(
                            json.dumps(row, separators=(",", ":"), ensure_ascii=False).encode(
                                "utf-8"
                            )
                        )
                        if acc_bytes + row_bytes > max_response_bytes:
                            byte_truncated = True
                            break
                        acc_bytes += row_bytes
                        kept.append(row)
                    if byte_truncated:
                        chunk.rows = kept
                        if not chunk.last_for_index and not chunk.rows:
                            continue
                rows_total += len(chunk.rows)
            responses.append(QueryResponse(rows=chunk))

    latency_us = max(0, (time.monotonic_ns() - started_ns) // 1000)
    responses.append(
        QueryResponse(
            complete=Complete(
                next_cursor="",
                truncated=byte_truncated or slot_truncated,
                rows_total=rows_total,
                upstream_calls=upstream_calls,
                latency_us=latency_us,
            )
        )
    )
    return responses


# ---------------------------------------------------------------------------
# Predicate, OrderBy, Selection, Cursor, and Sketch (`NGC-021`..`024`, `NGC-050`)
# ---------------------------------------------------------------------------


def _resolve_path(row: dict[str, Any], path: str) -> tuple[bool, Any]:
    cur: Any = row
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return False, None
    return True, cur


def _normalize_predicate_op(raw_op: str | int) -> str:
    if isinstance(raw_op, bool):
        raise NgcError("INVALID_ARGUMENT", "PredicateOp cannot be bool")
    if isinstance(raw_op, int):
        op_name = _PREDICATE_OP_BY_NUM.get(raw_op)
        if not op_name or op_name == "PREDICATE_OP_UNSPECIFIED":
            raise NgcError("INVALID_ARGUMENT", f"unknown predicate operator {raw_op}")
        return op_name
    if isinstance(raw_op, str):
        upper = raw_op.strip().upper()
        if upper == "GE":
            return "P_GTE"
        if upper == "LE":
            return "P_LTE"
        if not upper.startswith("P_") and f"P_{upper}" in _VALID_PREDICATE_OPS:
            return f"P_{upper}"
        if upper in _VALID_PREDICATE_OPS:
            return upper
    raise NgcError("INVALID_ARGUMENT", f"unknown predicate operator {raw_op!r}")


def _normalize_supported_ops(
    supported_ops: Iterable[str | int] | None,
) -> set[str] | None:
    if supported_ops is None:
        return None
    return {_normalize_predicate_op(op) for op in supported_ops}


def _json_eq(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    return type(a) is type(b) and a == b


def _is_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def evaluate_predicate(
    row: dict[str, Any],
    expr: dict[str, Any] | None,
    supported_ops: Iterable[str | int] | None = None,
    *,
    _depth: int = 0,
    _allowed: set[str] | None = None,
) -> bool:
    """Evaluates an `ngc.proto` `Expr` over `row`, rejecting unadvertised ops (`NGC-023`)."""
    if _depth > MAX_EXPR_DEPTH:
        raise NgcError("INVALID_ARGUMENT", "predicate nesting exceeds maximum depth")
    if expr is None:
        return True
    if not isinstance(expr, dict):
        raise NgcError("INVALID_ARGUMENT", "predicate expr must be a JSON object")

    allowed = _allowed if _depth > 0 else _normalize_supported_ops(supported_ops)

    def _require_op(op_name: str) -> None:
        if allowed is not None and op_name not in allowed:
            raise NgcError(
                "INVALID_ARGUMENT",
                f"unadvertised predicate operator `{op_name}` (NGC-023)",
            )

    if "and" in expr:
        _require_op("P_AND")
        node = expr["and"]
        items = node.get("exprs", []) if isinstance(node, dict) else node
        if not isinstance(items, list) or not items:
            raise NgcError("INVALID_ARGUMENT", "AND predicate list must not be empty")
        return all(
            evaluate_predicate(
                row, child, None, _depth=_depth + 1, _allowed=allowed
            )
            for child in items
        )

    if "or" in expr:
        _require_op("P_OR")
        node = expr["or"]
        items = node.get("exprs", []) if isinstance(node, dict) else node
        if not isinstance(items, list) or not items:
            raise NgcError("INVALID_ARGUMENT", "OR predicate list must not be empty")
        return any(
            evaluate_predicate(
                row, child, None, _depth=_depth + 1, _allowed=allowed
            )
            for child in items
        )

    if "not" in expr:
        _require_op("P_NOT")
        return not evaluate_predicate(
            row, expr["not"], None, _depth=_depth + 1, _allowed=allowed
        )

    if "exists" in expr:
        _require_op("P_EXISTS")
        path = expr["exists"]
        if not isinstance(path, str) or not path:
            raise NgcError("INVALID_ARGUMENT", "EXISTS predicate path must be non-empty str")
        found, val = _resolve_path(row, path)
        return found and val is not None

    if "cmp" in expr:
        cmp_obj = expr["cmp"]
        if not isinstance(cmp_obj, dict):
            raise NgcError("INVALID_ARGUMENT", "cmp predicate must be an object")
        path = cmp_obj.get("path")
        if not isinstance(path, str) or not path:
            raise NgcError("INVALID_ARGUMENT", "cmp.path must be a non-empty string")
        op_name = _normalize_predicate_op(cmp_obj.get("op", 0))
        _require_op(op_name)
        if "value" not in cmp_obj:
            raise NgcError("INVALID_ARGUMENT", "comparison predicate requires a value")
        target = cmp_obj["value"]
        found, field_val = _resolve_path(row, path)

        if op_name == "P_EQ":
            if target is None:
                return (not found) or (field_val is None)
            return found and field_val is not None and _json_eq(field_val, target)
        if op_name == "P_NE":
            if target is None:
                return found and field_val is not None
            return (not found) or field_val is None or (not _json_eq(field_val, target))
        if op_name in ("P_GT", "P_GTE", "P_LT", "P_LTE"):
            if target is None or isinstance(target, (bool, list, dict)):
                raise NgcError(
                    "INVALID_ARGUMENT",
                    "range comparison predicate value must be scalar non-null",
                )
            if not found or field_val is None:
                return False
            if _is_number(field_val) and _is_number(target):
                if op_name == "P_GT":
                    return field_val > target
                if op_name == "P_GTE":
                    return field_val >= target
                if op_name == "P_LT":
                    return field_val < target
                return field_val <= target
            if isinstance(field_val, str) and isinstance(target, str):
                if op_name == "P_GT":
                    return field_val > target
                if op_name == "P_GTE":
                    return field_val >= target
                if op_name == "P_LT":
                    return field_val < target
                return field_val <= target
            return False
        if op_name == "P_IN":
            if not isinstance(target, list) or not target:
                raise NgcError("INVALID_ARGUMENT", "`IN` predicate requires non-empty list")
            if not found:
                return False
            return any(_json_eq(field_val, item) for item in target)
        if op_name == "P_CONTAINS":
            if target is None:
                raise NgcError("INVALID_ARGUMENT", "`CONTAINS` value must not be null")
            if not found or field_val is None:
                return False
            if isinstance(field_val, str) and isinstance(target, str):
                return target in field_val
            if isinstance(field_val, list):
                return any(_json_eq(item, target) for item in field_val)
            return False
        if op_name == "P_STARTS_WITH":
            if not isinstance(target, str):
                raise NgcError(
                    "INVALID_ARGUMENT", "`STARTS_WITH` predicate requires a string value"
                )
            if not found or not isinstance(field_val, str):
                return False
            return field_val.startswith(target)

    raise NgcError("INVALID_ARGUMENT", "predicate expression node cannot be empty or invalid")


def apply_order_by(
    rows: list[dict[str, Any]],
    order_by: list[dict[str, Any] | tuple[str, bool]] | None,
) -> list[dict[str, Any]]:
    """Sorts `rows` deterministically according to `OrderBy` specs (NULLS LAST)."""
    if not order_by:
        return list(rows)
    result = list(rows)
    for spec in reversed(order_by):
        if isinstance(spec, tuple):
            path, desc = spec
        elif isinstance(spec, dict):
            path = str(spec.get("path", ""))
            desc = bool(spec.get("descending", False))
        else:
            raise NgcError("INVALID_ARGUMENT", "order_by entry must be dict or (path, desc)")
        if not path:
            raise NgcError("INVALID_ARGUMENT", "order_by.path must be non-empty")

        non_null: list[tuple[Any, dict[str, Any]]] = []
        nulls: list[dict[str, Any]] = []
        for r in result:
            found, val = _resolve_path(r, path)
            if not found or val is None:
                nulls.append(r)
            else:
                non_null.append((val, r))

        def _sort_key(pair: tuple[Any, dict[str, Any]]) -> tuple[int, Any]:
            val = pair[0]
            if isinstance(val, bool):
                return (0, int(val))
            if isinstance(val, (int, float)):
                return (1, val)
            if isinstance(val, str):
                return (2, val)
            return (3, jcs_dumps(val))

        non_null.sort(key=_sort_key, reverse=desc)
        result = [r for _, r in non_null] + nulls
    return result


def project_selection(
    row: dict[str, Any],
    selection: dict[str, Any] | list[str] | None,
) -> dict[str, Any]:
    """Projects `row` according to `ngc.proto` `Selection` (honoring aliases & children)."""
    if selection is None:
        return copy.deepcopy(row)
    if isinstance(selection, list):
        fields_spec: list[dict[str, Any]] = [{"name": str(f)} for f in selection]
    elif isinstance(selection, dict):
        fields_spec = list(selection.get("fields", []))
    else:
        raise NgcError("INVALID_ARGUMENT", "selection must be dict, list, or None")

    if not fields_spec:
        return copy.deepcopy(row)

    out: dict[str, Any] = {}
    for field_spec in fields_spec:
        if isinstance(field_spec, str):
            name = field_spec
            alias = field_spec
            children = None
        elif isinstance(field_spec, dict):
            name = str(field_spec.get("name", ""))
            raw_alias = field_spec.get("alias")
            alias = str(raw_alias) if raw_alias else name
            children = field_spec.get("children")
        else:
            raise NgcError("INVALID_ARGUMENT", "selection field entry must be str or dict")
        if not name or name not in row:
            continue
        val = row[name]
        if children is not None:
            if isinstance(val, dict):
                out[alias] = project_selection(val, children)
            elif isinstance(val, list):
                out[alias] = [
                    project_selection(item, children) if isinstance(item, dict) else copy.deepcopy(item)
                    for item in val
                ]
            else:
                out[alias] = copy.deepcopy(val)
        else:
            out[alias] = copy.deepcopy(val)
    return out


_CURSOR_VERSION = 1
_CURSOR_MAC_DOMAIN = b"gap-cursor-v1"


def _normalize_cursor_key(key: bytes) -> bytes:
    if not isinstance(key, (bytes, bytearray, memoryview)) or not key:
        raise NgcError("INVALID_ARGUMENT", "cursor MAC key must be non-empty bytes")
    raw = bytes(key)
    return raw if len(raw) == 32 else blake3_hash(raw)


def _compute_cursor_mac(key_32: bytes, payload_bytes: bytes) -> bytes:
    return blake3_keyed_hash(key_32, _CURSOR_MAC_DOMAIN + b"\x00" + payload_bytes)


def encode_cursor(
    operation: str,
    args_hash: str,
    tenant_id: str,
    offset: int,
    key: bytes,
    *,
    ttl_seconds: int = DEFAULT_CURSOR_TTL_SECONDS,
    now_ms: int | None = None,
) -> str:
    """Encodes a keyed-BLAKE3 cursor bound to `(operation, args_hash, tenant_id)` (`NGC-022`)."""
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise NgcError("INVALID_ARGUMENT", "cursor offset must be non-negative int")
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or ttl_seconds < MIN_CURSOR_TTL_SECONDS:
        raise NgcError(
            "INVALID_ARGUMENT",
            f"cursor ttl_seconds must be >= {MIN_CURSOR_TTL_SECONDS}s (NGC-022)",
        )
    if not tenant_id or not tenant_id.strip():
        raise NgcError("INVALID_ARGUMENT", "cursor tenant_id must be non-empty")

    key_32 = _normalize_cursor_key(key)
    cur_ms = int(time.time() * 1000) if now_ms is None else now_ms
    payload = {
        "v": _CURSOR_VERSION,
        "op": operation,
        "args_hash": args_hash,
        "tenant": tenant_id,
        "offset": offset,
        "expires_at_unix_ms": cur_ms + ttl_seconds * 1000,
    }
    payload_bytes = jcs_dumps(payload).encode("utf-8")
    mac = _compute_cursor_mac(key_32, payload_bytes)
    return f"v{_CURSOR_VERSION}.{mac.hex()}.{payload_bytes.hex()}"


def decode_cursor(
    token: str,
    operation: str,
    args_hash: str,
    tenant_id: str,
    key: bytes,
    *,
    now_ms: int | None = None,
) -> int:
    """Verifies keyed-BLAKE3 MAC BEFORE JSON parsing and validates cursor binding (`NGC-022`)."""
    if not isinstance(token, str) or not token:
        raise NgcError("INVALID_ARGUMENT", "malformed pagination cursor")
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != f"v{_CURSOR_VERSION}":
        raise NgcError("INVALID_ARGUMENT", "unsupported pagination cursor format")
    try:
        mac_bytes = bytes.fromhex(parts[1])
        payload_bytes = bytes.fromhex(parts[2])
    except ValueError as exc:
        raise NgcError("INVALID_ARGUMENT", "malformed pagination cursor hex") from exc
    if len(mac_bytes) != 32:
        raise NgcError("INVALID_ARGUMENT", "invalid pagination cursor MAC length")

    key_32 = _normalize_cursor_key(key)
    expected_mac = _compute_cursor_mac(key_32, payload_bytes)
    if not hmac.compare_digest(expected_mac, mac_bytes):
        raise NgcError("INVALID_ARGUMENT", "invalid or tampered pagination cursor (NGC-022)")

    try:
        tok = json.loads(payload_bytes.decode("utf-8"))
    except Exception as exc:
        raise NgcError("INVALID_ARGUMENT", "invalid pagination cursor payload") from exc
    if not isinstance(tok, dict) or tok.get("v") != _CURSOR_VERSION:
        raise NgcError("INVALID_ARGUMENT", "unsupported cursor version")
    if tok.get("tenant") != tenant_id:
        raise NgcError("PERMISSION_DENIED", "cursor belongs to a different tenant (INV-09)")
    if tok.get("op") != operation or tok.get("args_hash") != args_hash:
        raise NgcError(
            "INVALID_ARGUMENT", "cursor does not match operation or query parameters"
        )
    cur_ms = int(time.time() * 1000) if now_ms is None else now_ms
    exp_ms = tok.get("expires_at_unix_ms")
    if not isinstance(exp_ms, int) or isinstance(exp_ms, bool) or cur_ms >= exp_ms:
        raise NgcError("INVALID_ARGUMENT", "pagination cursor has expired")
    offset = tok.get("offset")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise NgcError("INVALID_ARGUMENT", "invalid cursor offset")
    return offset


def _looks_like_uuid(s: str) -> bool:
    if len(s) != 36:
        return False
    for idx, ch in enumerate(s):
        if idx in (8, 13, 18, 23):
            if ch != "-":
                return False
        elif ch not in "0123456789abcdefABCDEF":
            return False
    return True


@dataclass
class SketchResponse:
    """Bottom-k salted BLAKE3 column sketch (`gap.ngc.v1.SketchResponse`, `NGC-050`)."""

    distinct_estimate: int
    null_ratio: float
    uniqueness_ratio: float
    bottom_k_hashes: list[int]
    sample_count: int
    value_kind: str
    exact: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "distinctEstimate": str(self.distinct_estimate),
            "nullRatio": self.null_ratio,
            "uniquenessRatio": self.uniqueness_ratio,
            "bottomKHashes": [str(h) for h in self.bottom_k_hashes],
            "sampleCount": self.sample_count,
            "valueKind": self.value_kind,
            "exact": self.exact,
        }


def compute_bottom_k_sketch(
    values: Iterable[Any],
    salt: bytes,
    bottom_k: int = 1024,
    *,
    sample_size: int = DEFAULT_MAX_SKETCH_SAMPLE,
) -> SketchResponse:
    """Computes a privacy-preserving salted BLAKE3 bottom-k sketch (`NGC-050`)."""
    if isinstance(bottom_k, bool) or bottom_k < 1:
        raise NgcError("INVALID_ARGUMENT", "bottom_k must be >= 1")
    if not isinstance(salt, (bytes, bytearray, memoryview)) or not salt:
        raise NgcError("INVALID_ARGUMENT", "salt must be non-empty bytes")
    salt_bytes = bytes(salt)
    cap = max(1, min(int(sample_size), DEFAULT_MAX_SKETCH_SAMPLE))

    all_values = list(values)
    exact = len(all_values) <= cap
    sample_count = 0
    null_count = 0
    hashes: set[int] = set()
    value_kind = "other"

    for val in all_values[:cap]:
        sample_count += 1
        if val is None:
            null_count += 1
            continue
        if isinstance(val, bool):
            value_kind = "other"
            canonical = "true" if val else "false"
        elif isinstance(val, int):
            value_kind = "integer"
            canonical = str(val)
        elif isinstance(val, float):
            norm = 0.0 if val == 0.0 else val
            if (
                math.isfinite(norm)
                and norm.is_integer()
                and -9_007_199_254_740_992.0 <= norm <= 9_007_199_254_740_992.0
            ):
                value_kind = "integer"
                canonical = str(int(norm))
            else:
                value_kind = "float"
                canonical = jcs_dumps(norm)
        elif isinstance(val, str):
            value_kind = "uuid" if _looks_like_uuid(val) else "string"
            canonical = val
        else:
            value_kind = "other"
            canonical = jcs_dumps(val)

        hashes.add(blake3_keyed_u64(salt_bytes, canonical.encode("utf-8")))

    distinct_estimate = len(hashes)
    non_null = sample_count - null_count
    null_ratio = 0.0 if sample_count == 0 else null_count / sample_count
    uniqueness_ratio = 0.0 if non_null == 0 else distinct_estimate / non_null
    bottom_k_hashes = sorted(hashes)[:bottom_k]

    return SketchResponse(
        distinct_estimate=distinct_estimate,
        null_ratio=null_ratio,
        uniqueness_ratio=uniqueness_ratio,
        bottom_k_hashes=bottom_k_hashes,
        sample_count=sample_count,
        value_kind=value_kind,
        exact=exact,
    )


# ---------------------------------------------------------------------------
# NGC Connector Handler & Stdio JSON-RPC 2.0 Server (`NGC-003`, `NGC-095`)
# ---------------------------------------------------------------------------


@runtime_checkable
class NgcConnectorHandler(TypingProtocol):
    """Protocol/base interface for all 11 Native Graph Connector RPCs."""

    def describe(self, request: dict[str, Any], ctx: CallContext | None = None) -> Any: ...

    def query(self, request: dict[str, Any], ctx: CallContext) -> Any: ...

    def mutate(self, request: dict[str, Any], ctx: CallContext) -> Any: ...

    def subscribe(self, request: dict[str, Any], ctx: CallContext) -> Any: ...

    def start_task(self, request: dict[str, Any], ctx: CallContext) -> Any: ...

    def get_task(self, request: dict[str, Any], ctx: CallContext) -> Any: ...

    def cancel_task(self, request: dict[str, Any], ctx: CallContext) -> Any: ...

    def watch_task(self, request: dict[str, Any], ctx: CallContext) -> Any: ...

    def sketch(self, request: dict[str, Any], ctx: CallContext) -> Any: ...

    def health(self, request: dict[str, Any], ctx: CallContext | None = None) -> Any: ...

    def explain(self, request: dict[str, Any], ctx: CallContext) -> Any: ...


class BaseNgcConnectorHandler:
    """Default base class for NGC connectors returning `UNIMPLEMENTED` for optional RPCs."""

    async def describe(
        self, request: dict[str, Any], ctx: CallContext | None = None
    ) -> dict[str, Any]:
        raise NgcError("UNIMPLEMENTED", "Describe is not implemented by this connector")

    async def query(
        self, request: dict[str, Any], ctx: CallContext
    ) -> AsyncIterator[dict[str, Any]]:
        raise NgcError("UNIMPLEMENTED", "Query is not implemented by this connector")
        yield {}  # pragma: no cover

    async def mutate(
        self, request: dict[str, Any], ctx: CallContext
    ) -> dict[str, Any]:
        raise NgcError("UNIMPLEMENTED", "Mutate is not implemented by this connector")

    async def subscribe(
        self, request: dict[str, Any], ctx: CallContext
    ) -> AsyncIterator[dict[str, Any]]:
        raise NgcError("UNIMPLEMENTED", "Subscribe is not implemented by this connector")
        yield {}  # pragma: no cover

    async def start_task(
        self, request: dict[str, Any], ctx: CallContext
    ) -> dict[str, Any]:
        raise NgcError("UNIMPLEMENTED", "StartTask is not implemented by this connector")

    async def get_task(
        self, request: dict[str, Any], ctx: CallContext
    ) -> dict[str, Any]:
        raise NgcError("UNIMPLEMENTED", "GetTask is not implemented by this connector")

    async def cancel_task(
        self, request: dict[str, Any], ctx: CallContext
    ) -> dict[str, Any]:
        raise NgcError("UNIMPLEMENTED", "CancelTask is not implemented by this connector")

    async def watch_task(
        self, request: dict[str, Any], ctx: CallContext
    ) -> AsyncIterator[dict[str, Any]]:
        raise NgcError("UNIMPLEMENTED", "WatchTask is not implemented by this connector")
        yield {}  # pragma: no cover

    async def sketch(
        self, request: dict[str, Any], ctx: CallContext
    ) -> dict[str, Any]:
        raise NgcError("UNIMPLEMENTED", "Sketch is not implemented by this connector")

    async def health(
        self, request: dict[str, Any], ctx: CallContext | None = None
    ) -> dict[str, Any]:
        return {"status": "SERVING", "version": NGC_WIRE_VERSION}

    async def explain(
        self, request: dict[str, Any], ctx: CallContext
    ) -> dict[str, Any]:
        raise NgcError("UNIMPLEMENTED", "Explain is not implemented by this connector")


_STDIO_METHOD_TO_ATTR: dict[str, tuple[str, bool, bool]] = {
    "gap.ngc.Describe": ("describe", False, True),
    "gap.ngc.Query": ("query", True, True),
    "gap.ngc.Mutate": ("mutate", False, True),
    "gap.ngc.Subscribe": ("subscribe", True, True),
    "gap.ngc.StartTask": ("start_task", False, True),
    "gap.ngc.GetTask": ("get_task", False, True),
    "gap.ngc.CancelTask": ("cancel_task", False, True),
    "gap.ngc.WatchTask": ("watch_task", True, True),
    "gap.ngc.Sketch": ("sketch", False, True),
    "gap.ngc.Health": ("health", False, False),
    "gap.ngc.Explain": ("explain", False, True),
}


def _call_handler_unary(
    fn: Callable[..., Any],
    params: dict[str, Any],
    ctx: CallContext,
    takes_ctx: bool,
) -> Any:
    """Invoke a unary NGC handler, passing `ctx` only when accepted by its signature."""
    if takes_ctx:
        try:
            sig_params = list(inspect.signature(fn).parameters.values())
            accepts_ctx = any(
                p.kind is inspect.Parameter.VAR_POSITIONAL for p in sig_params
            ) or sum(
                1
                for p in sig_params
                if p.kind
                in (
                    inspect.Parameter.POSITIONAL_ONLY,
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                )
            ) >= 2
        except (TypeError, ValueError):
            accepts_ctx = True
        if accepts_ctx:
            return fn(params, ctx)
    return fn(params)


def _rpc_id_key(raw_id: Any) -> tuple[str, str] | None:
    if isinstance(raw_id, str):
        return ("str", raw_id)
    if isinstance(raw_id, (int, float)) and not isinstance(raw_id, bool):
        return ("num", str(raw_id))
    return None


def _encode_jsonrpc_error(
    rpc_id: Any,
    rpc_code: int,
    err: NgcError,
    redactor: GapRedactor,
    max_details_bytes: int,
) -> str:
    sanitized = sanitize_ngc_error(err, redactor, max_details_bytes=max_details_bytes)
    envelope = {
        "jsonrpc": "2.0",
        "id": rpc_id,
        "error": {
            "code": rpc_code,
            "message": sanitized.message,
            "data": sanitized.to_dict(),
        },
    }
    return json.dumps(envelope, separators=(",", ":"), ensure_ascii=False)


def _encode_jsonrpc_result(rpc_id: Any, result: Any) -> str:
    envelope = {
        "jsonrpc": "2.0",
        "id": rpc_id,
        "result": result,
    }
    return json.dumps(envelope, separators=(",", ":"), ensure_ascii=False)


def _encode_stream_item(rpc_id: Any, item: Any) -> str:
    envelope = {
        "jsonrpc": "2.0",
        "method": "gap.ngc.item",
        "params": {
            "id": rpc_id,
            "item": item,
        },
    }
    return json.dumps(envelope, separators=(",", ":"), ensure_ascii=False)


class _LineReader:
    """Bounded reader supporting JSON-RPC 2.0 NDJSON lines and `GAPB` v1 binary frames."""

    def __init__(
        self, reader: Any, max_line_bytes: int, *, auto_binary: bool = True
    ) -> None:
        self._reader = reader
        self._max_bytes = max_line_bytes
        self._auto_binary = bool(auto_binary)
        self._binary_mode: bool = False
        self._buf = bytearray()
        self._eof = False

    async def _fill_until(self, min_len: int) -> bool:
        while len(self._buf) < min_len:
            if self._eof:
                return False
            chunk = await self._reader.read(65536)
            if not chunk:
                self._eof = True
                return len(self._buf) >= min_len
            self._buf.extend(chunk)
        return True

    async def next_line(self) -> tuple[str, Any]:
        if hasattr(self._reader, "read"):
            while True:
                while self._buf and self._buf[0] in (0x20, 0x09, 0x0D, 0x0A):
                    del self._buf[0]
                if not self._buf:
                    if not await self._fill_until(1):
                        return ("eof", b"")
                    continue
                if self._binary_mode and self._buf[0] != GAPB_MAGIC[0]:
                    self._buf.clear()
                    return (
                        "malformed_binary",
                        "unexpected non-GAPB frame bytes on active binary stream",
                    )
                if (self._binary_mode or self._auto_binary) and self._buf[0] == GAPB_MAGIC[0]:
                    self._binary_mode = True
                    if not await self._fill_until(GAPB_HEADER_LEN):
                        if len(self._buf) >= 4 and not is_gapb_magic(bytes(self._buf[:4])):
                            self._buf.clear()
                            return ("malformed_binary", "invalid GAPB frame magic header")
                        self._buf.clear()
                        return ("malformed_binary", "truncated GAPB frame header")
                    hdr_bytes = bytes(self._buf[:GAPB_HEADER_LEN])
                    try:
                        hdr = parse_gapb_header(hdr_bytes, self._max_bytes)
                    except GapWireFrameError as exc:
                        self._buf.clear()
                        if "exceeds" in str(exc):
                            return ("oversized_binary", str(exc))
                        return ("malformed_binary", str(exc))
                    total_len = GAPB_HEADER_LEN + hdr.payload_len
                    if not await self._fill_until(total_len):
                        self._buf.clear()
                        return ("malformed_binary", "truncated GAPB frame payload")
                    raw_frame = bytes(self._buf[:total_len])
                    del self._buf[:total_len]
                    try:
                        frame, _ = decode_gapb_frame(raw_frame, self._max_bytes)
                    except GapWireFrameError as exc:
                        return ("malformed_binary", str(exc))
                    return ("binary", frame)

                while True:
                    nl_idx = self._buf.find(b"\n")
                    if nl_idx != -1:
                        line = bytes(self._buf[:nl_idx])
                        del self._buf[: nl_idx + 1]
                        if line.endswith(b"\r"):
                            line = line[:-1]
                        if len(line) > self._max_bytes:
                            return ("oversized", b"")
                        return ("line", line)
                    if len(self._buf) > self._max_bytes:
                        return ("oversized", b"")
                    if self._eof:
                        if not self._buf:
                            return ("eof", b"")
                        line = bytes(self._buf)
                        self._buf.clear()
                        if line.endswith(b"\r"):
                            line = line[:-1]
                        return ("line", line)
                    chunk = await self._reader.read(65536)
                    if not chunk:
                        self._eof = True
                    else:
                        self._buf.extend(chunk)
        else:
            raw = await self._reader.readline()
            if not raw:
                return ("eof", b"")
            line = raw.rstrip(b"\r\n")
            if len(line) > self._max_bytes:
                return ("oversized", b"")
            return ("line", line)


class NgcStdioServer:
    """Auto-negotiating JSON-RPC 2.0 & `GAPB` v1 binary server implementing `NGC-095` over stdio."""

    def __init__(
        self,
        handler: NgcConnectorHandler,
        max_line_bytes: int = DEFAULT_MAX_LINE_BYTES,
        *,
        max_in_flight: int = DEFAULT_MAX_IN_FLIGHT,
        default_timeout_ms: int = DEFAULT_TIMEOUT_MS,
        health_timeout_ms: int = DEFAULT_HEALTH_TIMEOUT_MS,
        max_hops: int = DEFAULT_MAX_HOPS,
        connector_id: str = "infitrans",
        max_error_details_bytes: int = DEFAULT_MAX_ERROR_DETAILS_BYTES,
        redactor: GapRedactor | None = None,
        shutdown_grace_secs: float = 5.0,
    ) -> None:
        if max_line_bytes < 1:
            raise ValueError("max_line_bytes must be >= 1")
        if shutdown_grace_secs < 0:
            raise ValueError("shutdown_grace_secs must be >= 0")
        self.handler = handler
        self.max_line_bytes = int(max_line_bytes)
        self.limiter = InFlightLimiter(max_in_flight)
        self.default_timeout_ms = int(default_timeout_ms)
        self.health_timeout_ms = int(health_timeout_ms)
        self.max_hops = int(max_hops)
        self.connector_id = connector_id
        self.max_error_details_bytes = int(max_error_details_bytes)
        self.redactor = redactor or GapRedactor()
        self.shutdown_grace_secs = float(shutdown_grace_secs)

    def _wire_error_frame(
        self,
        stream_id: int,
        err: NgcError,
        *,
        default_status: int = 400,
        status_override: int | None = None,
    ) -> GapWireFrame:
        safe = sanitize_ngc_error(
            err, self.redactor, max_details_bytes=self.max_error_details_bytes
        )
        status = (
            int(status_override)
            if status_override is not None
            else NGC_HTTP_STATUS_MAP.get(safe.code, default_status)
        )
        return GapWireFrame(
            error=GapWireError(
                stream_id=stream_id,
                status_code=status,
                code=safe.code,
                message=safe.message,
            )
        )

    async def serve(self, reader: Any, writer: Any) -> None:
        """Serves newline-delimited JSON-RPC 2.0 and `GAPB` v1 binary requests until EOF."""
        write_lock = asyncio.Lock()
        in_flight: dict[tuple[str, str], asyncio.Task[Any]] = {}
        cancelled_ids: set[tuple[str, str]] = set()
        line_reader = _LineReader(reader, self.max_line_bytes)

        async def _write_bytes(data: bytes) -> None:
            async with write_lock:
                writer.write(data)
                drain = getattr(writer, "drain", None)
                if callable(drain):
                    res = drain()
                    if inspect.isawaitable(res):
                        await res

        async def _write_line(line: str) -> None:
            await _write_bytes((line + "\n").encode("utf-8"))

        async def _write_binary(frame: GapWireFrame) -> None:
            max_out = max(self.max_line_bytes, DEFAULT_MAX_FRAME_BYTES)
            await _write_bytes(encode_gapb_frame(frame, max_out))

        async def _cancel_all_and_wait() -> None:
            tasks = list(in_flight.values())
            for t in tasks:
                t.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

        async def _invoke_ngc_unary(
            method_name: str, params: dict[str, Any]
        ) -> Any:
            attr_name, is_streaming, takes_ctx = _STDIO_METHOD_TO_ATTR[method_name]
            if is_streaming:
                raise NgcError(
                    "INVALID_ARGUMENT",
                    "streaming RPCs are not valid inside GapWireBatchRequest",
                )
            is_health = method_name == "gap.ngc.Health"
            permit: _InFlightPermit | None = None
            try:
                timeout_ms = (
                    self.health_timeout_ms if is_health else self.default_timeout_ms
                )
                ctx = parse_call_context(
                    params.get("ctx") if takes_ctx else None,
                    default_timeout_ms=timeout_ms,
                    max_hops=self.max_hops,
                    connector_id=self.connector_id,
                )
                if not is_health:
                    permit = self.limiter.try_acquire()
                fn = getattr(self.handler, attr_name)
                timeout_s = max(0.001, ctx.remaining_timeout_s())

                async def _exec() -> Any:
                    res = _call_handler_unary(fn, params, ctx, takes_ctx)
                    if inspect.isawaitable(res):
                        res = await res
                    return res

                result = await asyncio.wait_for(_exec(), timeout=timeout_s)
                if hasattr(result, "to_dict"):
                    result = result.to_dict()
                return result
            finally:
                if permit is not None:
                    permit.release()

        def _parse_wire_request_params(wire_req: GapWireRequest) -> dict[str, Any]:
            hdr_pairs = [(h.key, h.value) for h in wire_req.headers]
            spoofed_hdrs = detect_spoofed_transport_headers(hdr_pairs)
            if spoofed_hdrs:
                raise NgcError(
                    "PERMISSION_DENIED",
                    f"spoofed transport provenance header `{spoofed_hdrs[0]}` forbidden",
                )
            if wire_req.extensions_json:
                try:
                    ext_obj = json.loads(wire_req.extensions_json.decode("utf-8"))
                except Exception as exc:
                    raise NgcError(
                        "INVALID_ARGUMENT", f"invalid GAPB extensions_json: {exc}"
                    ) from exc
                if not isinstance(ext_obj, dict):
                    raise NgcError(
                        "INVALID_ARGUMENT", "GAPB extensions_json must be a JSON object"
                    )
                spoofed_ext = detect_spoofed_transport_json_keys({"extensions": ext_obj})
                if spoofed_ext:
                    raise NgcError(
                        "PERMISSION_DENIED",
                        f"spoofed transport provenance attribute `{spoofed_ext[0]}` forbidden",
                    )
            if not wire_req.variables_json:
                return {}
            try:
                params_obj = json.loads(wire_req.variables_json.decode("utf-8"))
            except Exception as exc:
                raise NgcError(
                    "INVALID_ARGUMENT", f"invalid GAPB variables_json: {exc}"
                ) from exc
            if not isinstance(params_obj, dict):
                raise NgcError("INVALID_ARGUMENT", "GAPB params payload must be a JSON object")
            spoofed_vars = detect_spoofed_transport_json_keys(params_obj)
            if spoofed_vars:
                raise NgcError(
                    "PERMISSION_DENIED",
                    f"spoofed transport provenance attribute `{spoofed_vars[0]}` forbidden",
                )
            return params_obj

        async def _run_binary_call(
            stream_id: int,
            id_key: tuple[str, str],
            method_name: str,
            params: dict[str, Any],
        ) -> None:
            attr_name, is_streaming, takes_ctx = _STDIO_METHOD_TO_ATTR[method_name]
            is_health = method_name == "gap.ngc.Health"
            permit: _InFlightPermit | None = None
            try:
                raw_ctx = params.get("ctx")
                timeout_ms = (
                    self.health_timeout_ms if is_health else self.default_timeout_ms
                )
                ctx = parse_call_context(
                    raw_ctx if takes_ctx else None,
                    default_timeout_ms=timeout_ms,
                    max_hops=self.max_hops,
                    connector_id=self.connector_id,
                )
                if not is_health:
                    permit = self.limiter.try_acquire()
                fn = getattr(self.handler, attr_name)
                timeout_s = max(0.001, ctx.remaining_timeout_s())

                if not is_streaming:
                    async def _invoke_unary() -> Any:
                        res = _call_handler_unary(fn, params, ctx, takes_ctx)
                        if inspect.isawaitable(res):
                            res = await res
                        return res

                    result = await asyncio.wait_for(_invoke_unary(), timeout=timeout_s)
                    if hasattr(result, "to_dict"):
                        result = result.to_dict()
                    body = json.dumps(
                        result, separators=(",", ":"), ensure_ascii=False
                    ).encode("utf-8")
                    await _write_binary(
                        GapWireFrame(
                            response=GapWireResponse(
                                stream_id=stream_id,
                                status_code=200,
                                body_json=body,
                                content_type="application/json",
                                cache_hit=False,
                            )
                        )
                    )
                else:
                    async def _pump_bin_stream() -> None:
                        stream = fn(params, ctx)
                        if inspect.isawaitable(stream):
                            stream = await stream
                        if hasattr(stream, "__aiter__"):
                            async for item in stream:
                                payload = item.to_dict() if hasattr(item, "to_dict") else item
                                body = json.dumps(
                                    payload, separators=(",", ":"), ensure_ascii=False
                                ).encode("utf-8")
                                await _write_binary(
                                    GapWireFrame(
                                        response=GapWireResponse(
                                            stream_id=stream_id,
                                            status_code=206,
                                            body_json=body,
                                            content_type="application/json",
                                            cache_hit=False,
                                        )
                                    )
                                )
                        else:
                            for item in stream:
                                payload = item.to_dict() if hasattr(item, "to_dict") else item
                                body = json.dumps(
                                    payload, separators=(",", ":"), ensure_ascii=False
                                ).encode("utf-8")
                                await _write_binary(
                                    GapWireFrame(
                                        response=GapWireResponse(
                                            stream_id=stream_id,
                                            status_code=206,
                                            body_json=body,
                                            content_type="application/json",
                                            cache_hit=False,
                                        )
                                    )
                                )

                    await asyncio.wait_for(_pump_bin_stream(), timeout=timeout_s)
                    await _write_binary(
                        GapWireFrame(
                            response=GapWireResponse(
                                stream_id=stream_id,
                                status_code=200,
                                body_json=b"",
                                content_type="application/json",
                                cache_hit=False,
                            )
                        )
                    )
            except asyncio.CancelledError:
                if id_key in cancelled_ids:
                    await _write_binary(
                        self._wire_error_frame(
                            stream_id, NgcError("CANCELLED", "call cancelled"), default_status=499
                        )
                    )
                raise
            except TimeoutError:
                await _write_binary(
                    self._wire_error_frame(
                        stream_id,
                        NgcError("DEADLINE_EXCEEDED", "call deadline exceeded"),
                        default_status=504,
                    )
                )
            except NgcError as exc:
                await _write_binary(self._wire_error_frame(stream_id, exc))
            except Exception as exc:
                await _write_binary(
                    self._wire_error_frame(
                        stream_id,
                        NgcError("INTERNAL", str(exc) or "connector error"),
                        default_status=500,
                    )
                )
            finally:
                if permit is not None:
                    permit.release()
                in_flight.pop(id_key, None)
                cancelled_ids.discard(id_key)

        async def _run_call(
            id_val: Any,
            id_key: tuple[str, str],
            method_name: str,
            params: dict[str, Any],
        ) -> None:
            attr_name, is_streaming, takes_ctx = _STDIO_METHOD_TO_ATTR[method_name]
            is_health = method_name == "gap.ngc.Health"
            permit: _InFlightPermit | None = None
            try:
                raw_ctx = params.get("ctx")
                timeout_ms = (
                    self.health_timeout_ms if is_health else self.default_timeout_ms
                )
                ctx = parse_call_context(
                    raw_ctx if takes_ctx else None,
                    default_timeout_ms=timeout_ms,
                    max_hops=self.max_hops,
                    connector_id=self.connector_id,
                )
                if not is_health:
                    permit = self.limiter.try_acquire()

                fn = getattr(self.handler, attr_name)
                timeout_s = max(0.001, ctx.remaining_timeout_s())

                if not is_streaming:
                    async def _invoke_unary() -> Any:
                        res = _call_handler_unary(fn, params, ctx, takes_ctx)
                        if inspect.isawaitable(res):
                            res = await res
                        return res

                    result = await asyncio.wait_for(_invoke_unary(), timeout=timeout_s)
                    if hasattr(result, "to_dict"):
                        result = result.to_dict()
                    await _write_line(_encode_jsonrpc_result(id_val, result))
                else:
                    async def _pump_stream() -> None:
                        stream = fn(params, ctx)
                        if inspect.isawaitable(stream):
                            stream = await stream
                        if hasattr(stream, "__aiter__"):
                            async for item in stream:
                                payload = item.to_dict() if hasattr(item, "to_dict") else item
                                await _write_line(_encode_stream_item(id_val, payload))
                        else:
                            for item in stream:
                                payload = item.to_dict() if hasattr(item, "to_dict") else item
                                await _write_line(_encode_stream_item(id_val, payload))

                    await asyncio.wait_for(_pump_stream(), timeout=timeout_s)
                    await _write_line(_encode_jsonrpc_result(id_val, {"end": True}))

            except asyncio.CancelledError:
                if id_key in cancelled_ids:
                    await _write_line(
                        _encode_jsonrpc_error(
                            id_val,
                            JSONRPC_CONNECTOR_ERROR,
                            NgcError("CANCELLED", "call cancelled"),
                            self.redactor,
                            self.max_error_details_bytes,
                        )
                    )
                raise
            except TimeoutError:
                await _write_line(
                    _encode_jsonrpc_error(
                        id_val,
                        JSONRPC_CONNECTOR_ERROR,
                        NgcError("DEADLINE_EXCEEDED", "call deadline exceeded"),
                        self.redactor,
                        self.max_error_details_bytes,
                    )
                )
            except NgcError as exc:
                await _write_line(
                    _encode_jsonrpc_error(
                        id_val,
                        JSONRPC_CONNECTOR_ERROR,
                        exc,
                        self.redactor,
                        self.max_error_details_bytes,
                    )
                )
            except Exception as exc:
                await _write_line(
                    _encode_jsonrpc_error(
                        id_val,
                        JSONRPC_CONNECTOR_ERROR,
                        NgcError("INTERNAL", str(exc) or "connector error"),
                        self.redactor,
                        self.max_error_details_bytes,
                    )
                )
            finally:
                if permit is not None:
                    permit.release()
                in_flight.pop(id_key, None)
                cancelled_ids.discard(id_key)

        async def _dispatch_binary_frame(frame: GapWireFrame) -> None:
            if frame.ping is not None:
                await _write_binary(
                    GapWireFrame(pong=GapWireControl(nonce=frame.ping.nonce))
                )
                return
            if frame.request is not None:
                wire_req = frame.request
                method_str = wire_req.operation_name or wire_req.query
                if method_str == "gap.ngc.cancel":
                    cancel_key = ("bin", str(wire_req.stream_id))
                    if cancel_key in in_flight:
                        cancelled_ids.add(cancel_key)
                        in_flight[cancel_key].cancel()
                    return
                id_key = ("bin", str(wire_req.stream_id))
                if id_key in in_flight:
                    await _write_binary(
                        self._wire_error_frame(
                            wire_req.stream_id,
                            NgcError("INVALID_ARGUMENT", "request stream_id is already in flight"),
                        )
                    )
                    return
                if method_str not in _STDIO_METHOD_TO_ATTR:
                    await _write_binary(
                        self._wire_error_frame(
                            wire_req.stream_id,
                            NgcError("UNIMPLEMENTED", f"unknown method `{method_str}`"),
                            default_status=501,
                        )
                    )
                    return
                try:
                    params = _parse_wire_request_params(wire_req)
                except NgcError as exc:
                    await _write_binary(self._wire_error_frame(wire_req.stream_id, exc))
                    return
                task = asyncio.create_task(
                    _run_binary_call(wire_req.stream_id, id_key, method_str, params)
                )
                in_flight[id_key] = task
                return

            if frame.batch_request is not None:
                batch = frame.batch_request
                if len(batch.requests) > MAX_WIRE_BATCH_SIZE:
                    await _write_binary(
                        self._wire_error_frame(
                            batch.batch_id,
                            NgcError(
                                "INVALID_ARGUMENT",
                                f"GAPB batch size {len(batch.requests)} exceeds cap ({MAX_WIRE_BATCH_SIZE})",
                            ),
                        )
                    )
                    return

                async def _exec_batch_item(item: GapWireRequest) -> GapWireResponse:
                    m_name = item.operation_name or item.query
                    if m_name not in _STDIO_METHOD_TO_ATTR:
                        err = sanitize_ngc_error(
                            NgcError("UNIMPLEMENTED", f"unknown method `{m_name}`"),
                            self.redactor,
                            max_details_bytes=self.max_error_details_bytes,
                        )
                        return GapWireResponse(
                            stream_id=item.stream_id,
                            status_code=501,
                            body_json=json.dumps(err.to_dict()).encode("utf-8"),
                            content_type="application/json",
                        )
                    try:
                        item_params = _parse_wire_request_params(item)
                        res = await _invoke_ngc_unary(m_name, item_params)
                        return GapWireResponse(
                            stream_id=item.stream_id,
                            status_code=200,
                            body_json=json.dumps(
                                res, separators=(",", ":"), ensure_ascii=False
                            ).encode("utf-8"),
                            content_type="application/json",
                        )
                    except NgcError as exc:
                        safe = sanitize_ngc_error(
                            exc, self.redactor, max_details_bytes=self.max_error_details_bytes
                        )
                        return GapWireResponse(
                            stream_id=item.stream_id,
                            status_code=NGC_HTTP_STATUS_MAP.get(safe.code, 400),
                            body_json=json.dumps(safe.to_dict()).encode("utf-8"),
                            content_type="application/json",
                        )
                    except Exception as exc:
                        safe = sanitize_ngc_error(
                            NgcError("INTERNAL", str(exc) or "connector error"),
                            self.redactor,
                            max_details_bytes=self.max_error_details_bytes,
                        )
                        return GapWireResponse(
                            stream_id=item.stream_id,
                            status_code=500,
                            body_json=json.dumps(safe.to_dict()).encode("utf-8"),
                            content_type="application/json",
                        )

                batch_resps = await asyncio.gather(
                    *(_exec_batch_item(req) for req in batch.requests)
                )
                await _write_binary(
                    GapWireFrame(
                        batch_response=GapWireBatchResponse(
                            batch_id=batch.batch_id,
                            responses=list(batch_resps),
                        )
                    )
                )
                return

            await _write_binary(
                self._wire_error_frame(
                    0,
                    NgcError("INVALID_ARGUMENT", "unsupported GAPB frame payload on server stream"),
                )
            )

        while True:
            kind, raw_bytes = await line_reader.next_line()
            if kind == "eof":
                active = [t for t in in_flight.values() if not t.done()]
                if active and self.shutdown_grace_secs > 0:
                    await asyncio.wait(active, timeout=self.shutdown_grace_secs)
                await _cancel_all_and_wait()
                return
            if kind in ("malformed_binary", "oversized_binary"):
                status = 413 if kind == "oversized_binary" else 400
                await _write_binary(
                    self._wire_error_frame(
                        0,
                        NgcError("INVALID_ARGUMENT", str(raw_bytes)),
                        default_status=status,
                        status_override=status,
                    )
                )
                await _cancel_all_and_wait()
                return
            if kind == "binary":
                await _dispatch_binary_frame(raw_bytes)
                continue
            if kind == "oversized":
                fatal = _encode_jsonrpc_error(
                    None,
                    JSONRPC_INVALID_REQUEST,
                    NgcError(
                        "INVALID_ARGUMENT",
                        "stdio JSON-RPC line exceeds max_line_bytes",
                    ),
                    self.redactor,
                    self.max_error_details_bytes,
                )
                await _write_line(fatal)
                await _cancel_all_and_wait()
                return

            try:
                parsed = json.loads(raw_bytes.decode("utf-8"))
            except Exception as exc:
                await _write_line(
                    _encode_jsonrpc_error(
                        None,
                        JSONRPC_PARSE_ERROR,
                        NgcError("INVALID_ARGUMENT", f"JSON parse error: {exc}"),
                        self.redactor,
                        self.max_error_details_bytes,
                    )
                )
                continue

            if not isinstance(parsed, dict):
                await _write_line(
                    _encode_jsonrpc_error(
                        None,
                        JSONRPC_INVALID_REQUEST,
                        NgcError(
                            "INVALID_ARGUMENT",
                            "JSON-RPC request must be a single JSON object "
                            "(batch arrays are not supported)",
                        ),
                        self.redactor,
                        self.max_error_details_bytes,
                    )
                )
                continue

            raw_id = parsed.get("id")
            err_id = (
                raw_id
                if raw_id is None
                or isinstance(raw_id, str)
                or (isinstance(raw_id, (int, float)) and not isinstance(raw_id, bool))
                else None
            )

            if parsed.get("jsonrpc") != "2.0":
                await _write_line(
                    _encode_jsonrpc_error(
                        err_id,
                        JSONRPC_INVALID_REQUEST,
                        NgcError("INVALID_ARGUMENT", 'jsonrpc field must equal "2.0"'),
                        self.redactor,
                        self.max_error_details_bytes,
                    )
                )
                continue

            method_str = parsed.get("method")
            if not isinstance(method_str, str):
                await _write_line(
                    _encode_jsonrpc_error(
                        err_id,
                        JSONRPC_INVALID_REQUEST,
                        NgcError("INVALID_ARGUMENT", "method field must be a string"),
                        self.redactor,
                        self.max_error_details_bytes,
                    )
                )
                continue

            if method_str == "gap.ngc.cancel":
                cancel_params = parsed.get("params")
                if isinstance(cancel_params, dict):
                    cancel_key = _rpc_id_key(cancel_params.get("id"))
                    if cancel_key is not None and cancel_key in in_flight:
                        cancelled_ids.add(cancel_key)
                        in_flight[cancel_key].cancel()
                continue

            if "id" not in parsed:
                await _write_line(
                    _encode_jsonrpc_error(
                        None,
                        JSONRPC_INVALID_REQUEST,
                        NgcError("INVALID_ARGUMENT", "request id is required"),
                        self.redactor,
                        self.max_error_details_bytes,
                    )
                )
                continue

            id_key = _rpc_id_key(raw_id)
            if id_key is None:
                await _write_line(
                    _encode_jsonrpc_error(
                        None,
                        JSONRPC_INVALID_REQUEST,
                        NgcError(
                            "INVALID_ARGUMENT", "request id must be a string or number"
                        ),
                        self.redactor,
                        self.max_error_details_bytes,
                    )
                )
                continue

            if id_key in in_flight:
                await _write_line(
                    _encode_jsonrpc_error(
                        raw_id,
                        JSONRPC_INVALID_REQUEST,
                        NgcError("INVALID_ARGUMENT", "request id is already in flight"),
                        self.redactor,
                        self.max_error_details_bytes,
                    )
                )
                continue

            if method_str not in _STDIO_METHOD_TO_ATTR:
                await _write_line(
                    _encode_jsonrpc_error(
                        raw_id,
                        JSONRPC_METHOD_NOT_FOUND,
                        NgcError("UNIMPLEMENTED", f"unknown method `{method_str}`"),
                        self.redactor,
                        self.max_error_details_bytes,
                    )
                )
                continue

            params = parsed.get("params")
            if params is None:
                params = {}
            elif not isinstance(params, dict):
                await _write_line(
                    _encode_jsonrpc_error(
                        raw_id,
                        JSONRPC_INVALID_PARAMS,
                        NgcError("INVALID_ARGUMENT", "params must be a JSON object"),
                        self.redactor,
                        self.max_error_details_bytes,
                    )
                )
                continue

            task = asyncio.create_task(_run_call(raw_id, id_key, method_str, params))
            in_flight[id_key] = task

    async def serve_process_stdio(self) -> None:
        """Serves `self.handler` over current process `stdin`/`stdout`."""
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader(limit=self.max_line_bytes + 4096)
        protocol = asyncio.StreamReaderProtocol(reader)
        await loop.connect_read_pipe(lambda: protocol, sys.stdin.buffer)
        transport, writer_proto = await loop.connect_write_pipe(
            asyncio.streams.FlowControlMixin, sys.stdout.buffer
        )
        writer = asyncio.StreamWriter(transport, writer_proto, reader, loop)
        try:
            await self.serve(reader, writer)
        finally:
            writer.close()


# ---------------------------------------------------------------------------
# AG-UI v1.0 (`adapters/gap-agui/src/{events.rs, input.rs, compact.rs}`)
# ---------------------------------------------------------------------------


@dataclass
class AgUiEvent:
    """AG-UI v1.0 event envelope (`CMP-026`, `CMP-027`, `CMP-028`)."""

    type: str
    timestamp: int | None = None
    metadata: dict[str, Any] | None = None
    subagent_run_id: str | None = None
    raw_event: Any = None
    thread_id: str | None = None
    run_id: str | None = None
    parent_run_id: str | None = None
    step_name: str | None = None
    message_id: str | None = None
    role: str | None = None
    delta: str | None = None
    tool_call_id: str | None = None
    tool_call_name: str | None = None
    content: str | None = None
    snapshot: Any = None
    delta_ops: list[dict[str, Any]] | None = None
    result: Any = None
    outcome: dict[str, Any] | None = None
    message: str | None = None
    code: str | None = None
    name: str | None = None
    value: Any = None

    def __post_init__(self) -> None:
        if self.type not in AG_UI_EVENT_TYPES:
            raise ValueError(f"Unsupported AG-UI v1.0 event type: {self.type!r}")

    @property
    def event_type(self) -> str:
        return self.type

    def to_dict(self, *, redactor: GapRedactor | None = None) -> dict[str, Any]:
        """Serializes to camelCase AG-UI v1.0 JSON, redacting emitted fields (`CMP-028`)."""
        active_redactor = redactor or _DEFAULT_REDACTOR
        out: dict[str, Any] = {"type": self.type}
        if self.timestamp is not None:
            out["timestamp"] = self.timestamp
        if self.metadata is not None:
            out["metadata"] = active_redactor.redact_value(self.metadata)
        if self.subagent_run_id is not None:
            out["subagentRunId"] = active_redactor.redact_text(self.subagent_run_id)
        if self.raw_event is not None:
            out["rawEvent"] = active_redactor.redact_value(self.raw_event)
        if self.thread_id is not None:
            out["threadId"] = active_redactor.redact_text(self.thread_id)
        if self.run_id is not None:
            out["runId"] = active_redactor.redact_text(self.run_id)
        if self.parent_run_id is not None:
            out["parentRunId"] = active_redactor.redact_text(self.parent_run_id)
        if self.step_name is not None:
            out["stepName"] = active_redactor.redact_text(self.step_name)
        if self.message_id is not None:
            out["messageId"] = active_redactor.redact_text(self.message_id)
        if self.role is not None:
            out["role"] = active_redactor.redact_text(self.role)
        if self.delta is not None:
            out["delta"] = active_redactor.redact_value(self.delta)
        if self.tool_call_id is not None:
            out["toolCallId"] = active_redactor.redact_text(self.tool_call_id)
        if self.tool_call_name is not None:
            out["toolCallName"] = active_redactor.redact_text(self.tool_call_name)
        if self.content is not None:
            out["content"] = active_redactor.redact_value(self.content)
        if self.snapshot is not None:
            out["snapshot"] = active_redactor.redact_value(self.snapshot)
        if self.delta_ops is not None:
            out["deltaOps"] = active_redactor.redact_value(self.delta_ops)
        if self.result is not None:
            out["result"] = active_redactor.redact_value(self.result)
        if self.outcome is not None:
            out["outcome"] = active_redactor.redact_value(self.outcome)
        if self.message is not None:
            out["message"] = (
                active_redactor.redact_error_message(self.message)
                if self.type == "RUN_ERROR"
                else active_redactor.redact_text(self.message)
            )
        if self.code is not None:
            out["code"] = active_redactor.redact_text(self.code)
        if self.name is not None:
            out["name"] = active_redactor.redact_text(self.name)
        if self.value is not None:
            out["value"] = active_redactor.redact_value(self.value)
        return out

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> AgUiEvent:
        if not isinstance(raw, dict):
            raise NgcError("INVALID_ARGUMENT", "AgUiEvent must be a JSON object")
        ev_type = raw.get("type", raw.get("event_type"))
        if not isinstance(ev_type, str) or ev_type not in AG_UI_EVENT_TYPES:
            raise NgcError("INVALID_ARGUMENT", f"Unsupported AG-UI event type: {ev_type!r}")
        return cls(
            type=ev_type,
            timestamp=raw.get("timestamp"),
            metadata=raw.get("metadata"),
            subagent_run_id=_pick_field(raw, "subagentRunId", "subagent_run_id"),
            raw_event=_pick_field(raw, "rawEvent", "raw_event"),
            thread_id=_pick_field(raw, "threadId", "thread_id"),
            run_id=_pick_field(raw, "runId", "run_id"),
            parent_run_id=_pick_field(raw, "parentRunId", "parent_run_id"),
            step_name=_pick_field(raw, "stepName", "step_name"),
            message_id=_pick_field(raw, "messageId", "message_id"),
            role=raw.get("role"),
            delta=raw.get("delta"),
            tool_call_id=_pick_field(raw, "toolCallId", "tool_call_id"),
            tool_call_name=_pick_field(raw, "toolCallName", "tool_call_name"),
            content=raw.get("content"),
            snapshot=raw.get("snapshot"),
            delta_ops=_pick_field(raw, "deltaOps", "delta_ops"),
            result=raw.get("result"),
            outcome=raw.get("outcome"),
            message=raw.get("message"),
            code=raw.get("code"),
            name=raw.get("name"),
            value=raw.get("value"),
        )

    @classmethod
    def run_started(
        cls,
        thread_id: str,
        run_id: str,
        *,
        parent_run_id: str | None = None,
        timestamp: int | None = None,
    ) -> AgUiEvent:
        return cls(
            type="RUN_STARTED",
            thread_id=thread_id,
            run_id=run_id,
            parent_run_id=parent_run_id,
            timestamp=timestamp,
        )

    @classmethod
    def step_started(
        cls, step_name: str, *, timestamp: int | None = None
    ) -> AgUiEvent:
        return cls(type="STEP_STARTED", step_name=step_name, timestamp=timestamp)

    @classmethod
    def step_finished(
        cls, step_name: str, *, timestamp: int | None = None
    ) -> AgUiEvent:
        return cls(type="STEP_FINISHED", step_name=step_name, timestamp=timestamp)

    @classmethod
    def text_message_start(
        cls,
        message_id: str,
        role: str = "assistant",
        *,
        timestamp: int | None = None,
    ) -> AgUiEvent:
        return cls(
            type="TEXT_MESSAGE_START",
            message_id=message_id,
            role=role,
            timestamp=timestamp,
        )

    @classmethod
    def text_message_content(
        cls, message_id: str, delta: str, *, timestamp: int | None = None
    ) -> AgUiEvent:
        return cls(
            type="TEXT_MESSAGE_CONTENT",
            message_id=message_id,
            delta=delta,
            timestamp=timestamp,
        )

    @classmethod
    def text_message_end(
        cls, message_id: str, *, timestamp: int | None = None
    ) -> AgUiEvent:
        return cls(
            type="TEXT_MESSAGE_END", message_id=message_id, timestamp=timestamp
        )

    @classmethod
    def tool_call_start(
        cls,
        tool_call_id: str,
        tool_call_name: str,
        *,
        message_id: str | None = None,
        timestamp: int | None = None,
    ) -> AgUiEvent:
        return cls(
            type="TOOL_CALL_START",
            tool_call_id=tool_call_id,
            tool_call_name=tool_call_name,
            message_id=message_id,
            timestamp=timestamp,
        )

    @classmethod
    def tool_call_args(
        cls, tool_call_id: str, delta: str, *, timestamp: int | None = None
    ) -> AgUiEvent:
        return cls(
            type="TOOL_CALL_ARGS",
            tool_call_id=tool_call_id,
            delta=delta,
            timestamp=timestamp,
        )

    @classmethod
    def tool_call_end(
        cls, tool_call_id: str, *, timestamp: int | None = None
    ) -> AgUiEvent:
        return cls(
            type="TOOL_CALL_END", tool_call_id=tool_call_id, timestamp=timestamp
        )

    @classmethod
    def tool_call_result(
        cls,
        message_id: str,
        tool_call_id: str,
        content: str,
        *,
        timestamp: int | None = None,
    ) -> AgUiEvent:
        return cls(
            type="TOOL_CALL_RESULT",
            message_id=message_id,
            tool_call_id=tool_call_id,
            role="tool",
            content=content,
            timestamp=timestamp,
        )

    @classmethod
    def state_snapshot(
        cls, snapshot: Any, *, timestamp: int | None = None
    ) -> AgUiEvent:
        return cls(type="STATE_SNAPSHOT", snapshot=snapshot, timestamp=timestamp)

    @classmethod
    def state_delta(
        cls, delta_ops: list[dict[str, Any]], *, timestamp: int | None = None
    ) -> AgUiEvent:
        return cls(type="STATE_DELTA", delta_ops=delta_ops, timestamp=timestamp)

    @classmethod
    def run_finished(
        cls,
        thread_id: str,
        run_id: str,
        *,
        outcome: dict[str, Any] | None = None,
        result: Any = None,
        timestamp: int | None = None,
    ) -> AgUiEvent:
        return cls(
            type="RUN_FINISHED",
            thread_id=thread_id,
            run_id=run_id,
            outcome=outcome or {"type": "success"},
            result=result,
            timestamp=timestamp,
        )

    @classmethod
    def run_error(
        cls, message: str, code: str = "GAP_INTERNAL", *, timestamp: int | None = None
    ) -> AgUiEvent:
        return cls(
            type="RUN_ERROR", message=message, code=code, timestamp=timestamp
        )

    @classmethod
    def custom(
        cls, name: str, value: Any, *, timestamp: int | None = None
    ) -> AgUiEvent:
        return cls(type="CUSTOM", name=name, value=value, timestamp=timestamp)


@dataclass
class AgUiMessage:
    """Single message in `RunAgentInput.messages`."""

    role: str
    content: Any = None
    id: str | None = None


@dataclass
class InterruptResume:
    """Client interrupt resolution entry in `RunAgentInput.resume[]` (`CMP-027`)."""

    interrupt_id: str
    status: str
    payload: Any = None


@dataclass
class RunAgentInput:
    """Parsed AG-UI v1.0 `POST /ag-ui` request (`CMP-025`, `CMP-027`)."""

    thread_id: str
    run_id: str = ""
    parent_run_id: str | None = None
    state: Any = field(default_factory=dict)
    messages: list[AgUiMessage] = field(default_factory=list)
    tools: list[Any] = field(default_factory=list)
    context: list[Any] = field(default_factory=list)
    forwarded_props: dict[str, Any] = field(default_factory=dict)
    resume: list[InterruptResume] = field(default_factory=list)

    def extract_gapql(self) -> dict[str, Any] | None:
        """Extracts explicit GAP-QL request from `forwardedProps` (`input.rs`)."""
        props = self.forwarded_props
        if not isinstance(props, dict):
            return None
        gapql_val = props.get("gapql", props.get("graphql"))
        if gapql_val is None:
            return None

        req: dict[str, Any] = {"variables": {}, "extensions": {}}
        if isinstance(gapql_val, str) and gapql_val.strip():
            req["query"] = gapql_val
        elif isinstance(gapql_val, dict):
            q = gapql_val.get("query")
            if isinstance(q, str) and q.strip():
                req["query"] = q
            op = gapql_val.get("operationName")
            if isinstance(op, str):
                req["operationName"] = op
            if isinstance(gapql_val.get("variables"), dict):
                req["variables"].update(gapql_val["variables"])
            if isinstance(gapql_val.get("extensions"), dict):
                req["extensions"].update(gapql_val["extensions"])
        else:
            return None

        if isinstance(props.get("variables"), dict):
            req["variables"].update(props["variables"])
        if isinstance(props.get("extensions"), dict):
            for k, v in props["extensions"].items():
                if isinstance(req["extensions"].get(k), dict) and isinstance(v, dict):
                    for ik, iv in v.items():
                        req["extensions"][k].setdefault(ik, iv)
                else:
                    req["extensions"].setdefault(k, v)
        if "operationName" not in req and isinstance(props.get("operationName"), str):
            req["operationName"] = props["operationName"]
        if "query" not in req and not req["extensions"]:
            return None
        return req

    def extract_user_intent(self) -> str | None:
        """Extracts latest non-empty user message text."""
        for msg in reversed(self.messages):
            if msg.role.lower() == "user":
                if isinstance(msg.content, str):
                    trimmed = msg.content.strip()
                    if trimmed:
                        return trimmed
                elif msg.content is not None:
                    return json.dumps(msg.content, ensure_ascii=False)
        return None


def parse_run_agent_input(raw: dict[str, Any] | str | bytes) -> RunAgentInput:
    """Parses and validates AG-UI v1.0 `RunAgentInput` (`CMP-025`, `CMP-027`)."""
    if isinstance(raw, (str, bytes)):
        try:
            obj = json.loads(raw)
        except Exception as exc:
            raise NgcError("INVALID_ARGUMENT", f"Invalid RunAgentInput JSON: {exc}") from exc
    else:
        obj = raw

    if not isinstance(obj, dict):
        raise NgcError("INVALID_ARGUMENT", "RunAgentInput must be a JSON object")

    thread_id = _pick_field(obj, "threadId", "thread_id")
    if not isinstance(thread_id, str) or not thread_id.strip():
        raise NgcError("INVALID_ARGUMENT", "RunAgentInput.threadId is required")

    run_id = _pick_field(obj, "runId", "run_id", "")
    if run_id is None:
        run_id = ""
    elif not isinstance(run_id, str):
        raise NgcError("INVALID_ARGUMENT", "RunAgentInput.runId must be a string")

    parent_run_id = _pick_field(obj, "parentRunId", "parent_run_id", None)
    if parent_run_id is not None and not isinstance(parent_run_id, str):
        raise NgcError("INVALID_ARGUMENT", "RunAgentInput.parentRunId must be a string")

    raw_msgs = obj.get("messages", [])
    if not isinstance(raw_msgs, list):
        raise NgcError("INVALID_ARGUMENT", "RunAgentInput.messages must be a list")
    messages: list[AgUiMessage] = []
    for m in raw_msgs:
        if not isinstance(m, dict) or not isinstance(m.get("role"), str):
            raise NgcError("INVALID_ARGUMENT", "RunAgentInput.messages[] must have role")
        messages.append(
            AgUiMessage(id=m.get("id"), role=m["role"], content=m.get("content"))
        )

    tools = obj.get("tools", [])
    context = obj.get("context", [])
    forwarded_props = _pick_field(obj, "forwardedProps", "forwarded_props", {})
    if not isinstance(tools, list) or not isinstance(context, list):
        raise NgcError("INVALID_ARGUMENT", "RunAgentInput tools/context must be lists")
    if forwarded_props is None:
        forwarded_props = {}
    elif not isinstance(forwarded_props, dict):
        raise NgcError("INVALID_ARGUMENT", "RunAgentInput.forwardedProps must be object")

    raw_resume = obj.get("resume", [])
    if not isinstance(raw_resume, list):
        raise NgcError("INVALID_ARGUMENT", "RunAgentInput.resume must be a list")
    resume: list[InterruptResume] = []
    for item in raw_resume:
        if not isinstance(item, dict):
            raise NgcError("INVALID_ARGUMENT", "RunAgentInput.resume[] must be object")
        iid = _pick_field(item, "interruptId", "interrupt_id")
        status = item.get("status")
        if not isinstance(iid, str) or not iid or not isinstance(status, str) or not status:
            raise NgcError(
                "INVALID_ARGUMENT", "resume[] requires non-empty interruptId and status"
            )
        resume.append(
            InterruptResume(
                interrupt_id=iid, status=status, payload=item.get("payload")
            )
        )

    return RunAgentInput(
        thread_id=thread_id,
        run_id=run_id,
        parent_run_id=parent_run_id,
        state=obj.get("state", {}),
        messages=messages,
        tools=list(tools),
        context=list(context),
        forwarded_props=dict(forwarded_props),
        resume=resume,
    )


def _parse_json_pointer(ptr: str) -> list[str] | None:
    if ptr == "":
        return []
    if not ptr.startswith("/"):
        return None
    tokens: list[str] = []
    for raw in ptr[1:].split("/"):
        decoded: list[str] = []
        i = 0
        while i < len(raw):
            if raw[i] == "~":
                if i + 1 >= len(raw):
                    return None
                nxt = raw[i + 1]
                if nxt == "0":
                    decoded.append("~")
                elif nxt == "1":
                    decoded.append("/")
                else:
                    return None
                i += 2
            else:
                decoded.append(raw[i])
                i += 1
        tokens.append("".join(decoded))
    return tokens


def _parse_rfc6901_array_index(token: str) -> int | None:
    if token == "0":
        return 0
    if not token or token[0] not in "123456789" or not token.isdigit():
        return None
    return int(token)


def _get_at_pointer(root: Any, tokens: list[str]) -> tuple[bool, Any]:
    cur = root
    for tok in tokens:
        if isinstance(cur, dict):
            if tok not in cur:
                return False, None
            cur = cur[tok]
        elif isinstance(cur, list):
            idx = _parse_rfc6901_array_index(tok)
            if idx is None or idx >= len(cur):
                return False, None
            cur = cur[idx]
        else:
            return False, None
    return True, cur


def _resolve_parent(root: Any, parent_tokens: list[str]) -> Any | None:
    found, cur = _get_at_pointer(root, parent_tokens)
    return cur if found else None


def _apply_patch_op(root: Any, op: dict[str, Any]) -> tuple[bool, Any]:
    if not isinstance(op, dict):
        return False, root
    action = op.get("op")
    path_str = op.get("path")
    if not isinstance(action, str) or not isinstance(path_str, str):
        return False, root
    tokens = _parse_json_pointer(path_str)
    if tokens is None:
        return False, root

    if action == "add":
        if "value" not in op:
            return False, root
        val = copy.deepcopy(op["value"])
        if not tokens:
            return True, val
        parent = _resolve_parent(root, tokens[:-1])
        last = tokens[-1]
        if isinstance(parent, dict):
            parent[last] = val
            return True, root
        if isinstance(parent, list):
            if last == "-":
                parent.append(val)
                return True, root
            idx = _parse_rfc6901_array_index(last)
            if idx is None or idx > len(parent):
                return False, root
            parent.insert(idx, val)
            return True, root
        return False, root

    if action == "remove":
        if not tokens:
            return False, root
        parent = _resolve_parent(root, tokens[:-1])
        last = tokens[-1]
        if isinstance(parent, dict):
            if last not in parent:
                return False, root
            del parent[last]
            return True, root
        if isinstance(parent, list):
            idx = _parse_rfc6901_array_index(last)
            if idx is None or idx >= len(parent):
                return False, root
            parent.pop(idx)
            return True, root
        return False, root

    if action == "replace":
        if "value" not in op:
            return False, root
        val = copy.deepcopy(op["value"])
        if not tokens:
            return True, val
        parent = _resolve_parent(root, tokens[:-1])
        last = tokens[-1]
        if isinstance(parent, dict):
            if last not in parent:
                return False, root
            parent[last] = val
            return True, root
        if isinstance(parent, list):
            idx = _parse_rfc6901_array_index(last)
            if idx is None or idx >= len(parent):
                return False, root
            parent[idx] = val
            return True, root
        return False, root

    if action == "move":
        from_str = op.get("from")
        if not isinstance(from_str, str):
            return False, root
        from_tokens = _parse_json_pointer(from_str)
        if from_tokens is None:
            return False, root
        if len(from_tokens) < len(tokens) and tokens[: len(from_tokens)] == from_tokens:
            return False, root
        if from_tokens == tokens:
            found, _ = _get_at_pointer(root, from_tokens)
            return found, root
        found, moved_val = _get_at_pointer(root, from_tokens)
        if not found:
            return False, root
        ok_rem, root = _apply_patch_op(root, {"op": "remove", "path": from_str})
        if not ok_rem:
            return False, root
        return _apply_patch_op(root, {"op": "add", "path": path_str, "value": moved_val})

    if action == "copy":
        from_str = op.get("from")
        if not isinstance(from_str, str):
            return False, root
        from_tokens = _parse_json_pointer(from_str)
        if from_tokens is None:
            return False, root
        found, copied_val = _get_at_pointer(root, from_tokens)
        if not found:
            return False, root
        return _apply_patch_op(root, {"op": "add", "path": path_str, "value": copied_val})

    if action == "test":
        if "value" not in op:
            return False, root
        found, actual = _get_at_pointer(root, tokens)
        return (found and actual == op["value"]), root

    return False, root


def _apply_state_delta_ops(snapshot: Any, ops: list[dict[str, Any]]) -> tuple[bool, Any]:
    staged = copy.deepcopy(snapshot)
    for op in ops:
        ok, staged = _apply_patch_op(staged, op)
        if not ok:
            return False, snapshot
    return True, staged


def _merge_agui_metadata(
    target: dict[str, Any] | None, incoming: dict[str, Any] | None
) -> dict[str, Any] | None:
    if not incoming:
        return target
    dst = dict(target) if target is not None else {}
    dst.update(incoming)
    return dst


def compact_agui_events(
    events: Iterable[AgUiEvent | dict[str, Any]],
) -> list[AgUiEvent]:
    """Compacts AG-UI v1.0 event streams while preserving semantics (`CMP-026`)."""
    out: list[AgUiEvent] = []
    last_snapshot_idx: int | None = None

    for raw_ev in events:
        ev = (
            copy.deepcopy(raw_ev)
            if isinstance(raw_ev, AgUiEvent)
            else AgUiEvent.from_dict(raw_ev)
        )
        if ev.type == "TEXT_MESSAGE_CONTENT":
            if (
                out
                and out[-1].type == "TEXT_MESSAGE_CONTENT"
                and out[-1].message_id == ev.message_id
                and out[-1].subagent_run_id == ev.subagent_run_id
            ):
                prev = out[-1]
                prev.delta = (prev.delta or "") + (ev.delta or "")
                prev.metadata = _merge_agui_metadata(prev.metadata, ev.metadata)
                if ev.timestamp is not None:
                    prev.timestamp = ev.timestamp
                continue
            out.append(ev)
        elif ev.type == "TOOL_CALL_ARGS":
            if (
                out
                and out[-1].type == "TOOL_CALL_ARGS"
                and out[-1].tool_call_id == ev.tool_call_id
                and out[-1].subagent_run_id == ev.subagent_run_id
            ):
                prev = out[-1]
                prev.delta = (prev.delta or "") + (ev.delta or "")
                prev.metadata = _merge_agui_metadata(prev.metadata, ev.metadata)
                if ev.timestamp is not None:
                    prev.timestamp = ev.timestamp
                continue
            out.append(ev)
        elif ev.type == "STATE_SNAPSHOT":
            if last_snapshot_idx is not None:
                prev = out[last_snapshot_idx]
                prev.snapshot = copy.deepcopy(ev.snapshot)
                prev.metadata = _merge_agui_metadata(prev.metadata, ev.metadata)
                if ev.timestamp is not None:
                    prev.timestamp = ev.timestamp
                continue
            last_snapshot_idx = len(out)
            out.append(ev)
        elif ev.type == "STATE_DELTA":
            if (
                last_snapshot_idx is not None
                and out[last_snapshot_idx].snapshot is not None
                and ev.delta_ops is not None
            ):
                prev = out[last_snapshot_idx]
                ok, next_snap = _apply_state_delta_ops(prev.snapshot, ev.delta_ops)
                if ok:
                    prev.snapshot = next_snap
                    prev.metadata = _merge_agui_metadata(prev.metadata, ev.metadata)
                    if ev.timestamp is not None:
                        prev.timestamp = ev.timestamp
                    continue
            last_snapshot_idx = None
            out.append(ev)
        else:
            out.append(ev)
    return out


def format_agui_sse(
    events: Iterable[AgUiEvent | dict[str, Any]],
    *,
    redactor: GapRedactor | None = None,
) -> str:
    """Encodes AG-UI events as Server-Sent Events (`data: <json>\\n\\n`, `CMP-025`)."""
    chunks: list[str] = []
    for ev in events:
        payload = (
            ev.to_dict(redactor=redactor)
            if isinstance(ev, AgUiEvent)
            else AgUiEvent.from_dict(ev).to_dict(redactor=redactor)
        )
        line = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        chunks.append(f"data: {line}\n\n")
    return "".join(chunks)


# ---------------------------------------------------------------------------
# A2A v1.0 AgentCard (`CMP-020`, `spec/09-compat.md` §3)
# ---------------------------------------------------------------------------


def build_infitrans_agent_card(
    *,
    name: str = "infitrans",
    description: str = (
        "InfiTrans deterministic document translation and layout-preserving "
        f"localization agent over GAP v{GAP_PROTOCOL_VERSION}"
    ),
    version: str = "2.4.0",
    base_url: str = "http://127.0.0.1:8000",
    supported_interfaces: list[dict[str, Any]] | None = None,
    skills: list[dict[str, Any]] | None = None,
    provider_organization: str | None = "InfiTrans",
    provider_url: str | None = None,
    tenant: str | None = None,
    signing_key: bytes | None = None,
    kid: str | None = None,
    jwks_uri: str | None = None,
    gap_version: str = GAP_PROTOCOL_VERSION,
    transport_modes: Iterable[str] | None = None,
    response_cache: bool | dict[str, Any] = True,
) -> dict[str, Any]:
    """Builds a deterministic A2A v1.0 `AgentCard` with optional detached JWS over JCS."""
    clean_base = base_url.rstrip("/")
    if supported_interfaces is not None:
        if not supported_interfaces:
            raise ValueError("supported_interfaces must be non-empty")
        ifaces = copy.deepcopy(supported_interfaces)
    else:
        rpc_iface: dict[str, Any] = {
            "url": f"{clean_base}/a2a",
            "protocolBinding": "JSONRPC",
            "protocolVersion": A2A_PROTOCOL_VERSION,
        }
        http_iface: dict[str, Any] = {
            "url": clean_base,
            "protocolBinding": "HTTP+JSON",
            "protocolVersion": A2A_PROTOCOL_VERSION,
        }
        if tenant is not None:
            http_iface["tenant"] = tenant
            rpc_iface["tenant"] = tenant
        ifaces = [http_iface, rpc_iface]

    if skills is not None:
        card_skills = copy.deepcopy(skills)
    else:
        card_skills = [
            {
                "id": "infitrans.translate",
                "name": "Document Translation",
                "description": (
                    "Translate documents (DOCX, XLSX, PPTX, PDF, EPUB, XLIFF) with "
                    "glossary, System-1 confidence scoring, and layout preservation."
                ),
                "tags": ["gap", "translation", "documents", "localization"],
            },
            {
                "id": "infitrans.verify",
                "name": "Translation Verification",
                "description": (
                    "Verify translated artifacts for layout invariance, XML integrity, "
                    "tag parity, and source leakage."
                ),
                "tags": ["gap", "verification", "qa"],
            },
        ]

    card: dict[str, Any] = {
        "name": name,
        "description": description,
        "version": version,
        "url": f"{clean_base}/a2a",
        "gapVersion": gap_version,
        "jwksUri": jwks_uri or f"{clean_base}/.well-known/jwks.json",
        "defaultInputModes": ["application/json", "text/plain"],
        "defaultOutputModes": ["application/json", "text/plain"],
        "supportedInterfaces": ifaces,
        "capabilities": {
            "streaming": True,
            "pushNotifications": False,
            "extendedAgentCard": False,
            "transportModes": (
                list(transport_modes)
                if transport_modes is not None
                else [
                    TransportOrigin.HTTP_SERVER.value,
                    TransportOrigin.LOCAL_UNIX_SOCKET.value,
                    TransportOrigin.OFFLINE_LAN_PQC.value,
                ]
            ),
            "responseCache": copy.deepcopy(response_cache),
            "extensions": [
                {
                    "uri": GAP_TRACE_EXT_URI,
                    "description": "GAP loop detection and hop-limit trace propagation",
                    "required": False,
                }
            ],
        },
        "skills": card_skills,
    }
    if provider_organization or provider_url:
        prov: dict[str, str] = {}
        if provider_organization:
            prov["organization"] = provider_organization
        if provider_url:
            prov["url"] = provider_url
        card["provider"] = prov

    if signing_key is not None:
        key_id = kid or f"{name}-ed25519-1"
        protected_hdr = {"alg": "EdDSA", "kid": key_id}
        protected = base64url_encode(jcs_dumps(protected_hdr).encode("utf-8"))
        payload_b64 = base64url_encode(jcs_dumps(card).encode("utf-8"))
        signing_input = f"{protected}.{payload_b64}".encode("ascii")
        sig = ed25519_sign(signing_key, signing_input)
        card["signatures"] = [
            {"protected": protected, "signature": base64url_encode(sig)}
        ]

    return card


build_agent_card = build_infitrans_agent_card


def verify_agent_card_signatures(card: dict[str, Any], pubkey_bytes: bytes) -> bool:
    """Verifies inline detached JWS `signatures[]` on an A2A v1.0 `AgentCard` (`CMP-020`)."""
    if not isinstance(card, dict):
        return False
    sigs = card.get("signatures")
    if not isinstance(sigs, list) or not sigs:
        return False
    unsigned = copy.deepcopy(card)
    unsigned.pop("signatures", None)
    payload_b64 = base64url_encode(jcs_dumps(unsigned).encode("utf-8"))
    for entry in sigs:
        if not isinstance(entry, dict):
            return False
        protected = entry.get("protected")
        signature = entry.get("signature")
        if not isinstance(protected, str) or not isinstance(signature, str):
            return False
        try:
            hdr_bytes = base64url_decode(protected)
            hdr = json.loads(hdr_bytes.decode("utf-8"))
            if not isinstance(hdr, dict) or hdr.get("alg") != "EdDSA":
                return False
            sig_bytes = base64url_decode(signature)
        except Exception:
            return False
        signing_input = f"{protected}.{payload_b64}".encode("ascii")
        if not ed25519_verify(pubkey_bytes, signing_input, sig_bytes):
            return False
    return True


# ---------------------------------------------------------------------------
# GapGatewayClient (Pure `httpx.AsyncClient` native HTTP/SSE/NDJSON transport)
# ---------------------------------------------------------------------------


def _parse_sse_buffer(lines: list[str]) -> tuple[str | None, str] | None:
    if not lines:
        return None
    event_name: str | None = None
    data_lines: list[str] = []
    for raw_line in lines:
        if raw_line.startswith(":"):
            continue
        if raw_line.startswith("event:"):
            event_name = raw_line[6:].strip()
        elif raw_line.startswith("data:"):
            data_lines.append(raw_line[5:].lstrip())
    if not data_lines:
        return None
    return event_name, "\n".join(data_lines)


class GapGatewayClient:
    """Async/Sync HTTP/JSON + SSE + UDS (`unix://` NDJSON & `GAPB` v1 binary) GAP client."""

    def __init__(
        self,
        base_url: str,
        *,
        bearer_token: str | None = None,
        api_key: str | None = None,
        timeout: float = 30.0,
        headers: dict[str, str] | None = None,
        client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        redactor: GapRedactor | None = None,
        max_line_bytes: int = DEFAULT_MAX_LINE_BYTES,
        framing: str = "auto",
    ) -> None:
        if framing not in ("auto", "json", "binary"):
            raise ValueError(
                f"Unsupported GapGatewayClient framing {framing!r}; expected 'auto', 'json', or 'binary'"
            )
        self.redactor = redactor or GapRedactor()
        base_headers: dict[str, str] = dict(headers or {})
        if bearer_token:
            self.redactor.register_secret(bearer_token)
            base_headers["Authorization"] = f"Bearer {bearer_token}"
        if api_key:
            self.redactor.register_secret(api_key)
            base_headers["X-API-Key"] = api_key

        self._timeout = timeout
        self._max_line_bytes = max_line_bytes
        self._base_headers = base_headers
        self._framing = framing
        self._next_wire_stream_id = 1
        self._stream_id_lock = threading.Lock()

        stripped_url = base_url.strip()
        if stripped_url.lower().startswith("unix://"):
            ep = parse_endpoint_uri(stripped_url)
            self.base_url = ep.canonical
            self._unix_socket_path: str | None = ep.path
        else:
            self.base_url = base_url.rstrip("/")
            self._unix_socket_path = None

        if self._unix_socket_path is not None and client is None:
            self._owns_client = False
            self._client: httpx.AsyncClient | None = None
        else:
            self._owns_client = client is None
            self._client = client or httpx.AsyncClient(
                base_url=self.base_url,
                headers=base_headers,
                timeout=timeout,
                transport=transport,
            )

    def _require_http_client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise NgcError(
                "UNIMPLEMENTED",
                "HTTP endpoint method requires an http(s):// GAP gateway URL",
            )
        return self._client

    def _validate_unix_socket_path(self) -> str:
        if self._unix_socket_path is None:
            raise NgcError("INVALID_ARGUMENT", "unix:// endpoint socket path is not configured")
        sock_path = Path(self._unix_socket_path)
        if sock_path.is_symlink():
            raise NgcError(
                "FAILED_PRECONDITION",
                "Refusing symlinked Unix domain socket path",
            )
        try:
            st = os.lstat(sock_path)
        except OSError as exc:
            raise sanitize_ngc_error(
                NgcError("UNAVAILABLE", f"Unix socket unavailable: {exc}"),
                self.redactor,
            ) from exc
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISSOCK(st.st_mode):
            raise NgcError(
                "FAILED_PRECONDITION",
                "Target path is not a local Unix domain socket",
            )
        return self._unix_socket_path

    def _build_ndjson_frame(
        self,
        query: str | None = None,
        variables: dict[str, Any] | None = None,
        operation_name: str | None = None,
        *,
        extensions: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> bytes:
        merged_headers = {**self._base_headers, **(headers or {})}
        spoofed_hdrs = detect_spoofed_transport_headers(merged_headers)
        if spoofed_hdrs:
            raise NgcError(
                "INVALID_ARGUMENT",
                f"Spoofed transport provenance headers are forbidden: {spoofed_hdrs[0]}",
            )

        frame: dict[str, Any] = {}
        if query is not None:
            frame["query"] = query
        if variables is not None:
            frame["variables"] = variables
        if operation_name is not None:
            frame["operationName"] = operation_name
        if extensions is not None:
            spoofed_ext = detect_spoofed_transport_json_keys({"extensions": extensions})
            if spoofed_ext:
                raise NgcError(
                    "INVALID_ARGUMENT",
                    f"Spoofed transport provenance attributes are forbidden: {spoofed_ext[0]}",
                )
            frame["extensions"] = extensions

        safe_headers: dict[str, str] = {}
        for k, v in merged_headers.items():
            kl = k.lower()
            if kl == "authorization":
                frame["authorization"] = str(v)
            elif kl == "x-api-key":
                frame["x-api-key"] = str(v)
            else:
                safe_headers[str(k)] = str(v)
        if safe_headers:
            frame["headers"] = safe_headers

        encoded = json.dumps(frame, separators=(",", ":"), ensure_ascii=False)
        if "\n" in encoded or "\r" in encoded:
            raise NgcError("INVALID_ARGUMENT", "NDJSON frame must not contain raw newlines")
        raw = (encoded + "\n").encode("utf-8")
        if len(raw) > self._max_line_bytes:
            raise NgcError("INVALID_ARGUMENT", "NDJSON request exceeds max_line_bytes")
        return raw

    def _parse_ndjson_response_line(self, raw_line: bytes) -> dict[str, Any]:
        if len(raw_line) > self._max_line_bytes:
            raise NgcError("UPSTREAM_ERROR", "Unix IPC response line exceeded max_line_bytes")
        text = raw_line.decode("utf-8", errors="replace").strip()
        if not text:
            raise NgcError("UPSTREAM_ERROR", "Empty NDJSON response from Unix IPC server")
        try:
            data = json.loads(text)
        except Exception as exc:
            raise sanitize_ngc_error(
                NgcError("UPSTREAM_ERROR", f"Invalid NDJSON response from Unix IPC: {exc}"),
                self.redactor,
            ) from exc
        if not isinstance(data, dict):
            raise NgcError("UPSTREAM_ERROR", "GraphQL response must be a JSON object")
        return data

    def _next_stream_id(self) -> int:
        with self._stream_id_lock:
            sid = self._next_wire_stream_id
            self._next_wire_stream_id += 1
            return sid

    def _build_wire_request(
        self,
        query: str | None = None,
        variables: dict[str, Any] | None = None,
        operation_name: str | None = None,
        *,
        extensions: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        stream_id: int | None = None,
        media_type: str = "application/graphql-response+json",
    ) -> GapWireRequest:
        merged_headers = {**self._base_headers, **(headers or {})}
        spoofed_hdrs = detect_spoofed_transport_headers(merged_headers)
        if spoofed_hdrs:
            raise NgcError(
                "INVALID_ARGUMENT",
                f"Spoofed transport provenance headers are forbidden: {spoofed_hdrs[0]}",
            )
        if extensions is not None:
            spoofed_ext = detect_spoofed_transport_json_keys({"extensions": extensions})
            if spoofed_ext:
                raise NgcError(
                    "INVALID_ARGUMENT",
                    f"Spoofed transport provenance attributes are forbidden: {spoofed_ext[0]}",
                )
        wire_headers = [
            GapWireHeader(key=str(k).lower(), value=str(v))
            for k, v in merged_headers.items()
        ]
        vars_bytes = (
            json.dumps(variables, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            if variables
            else b""
        )
        ext_bytes = (
            json.dumps(extensions, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            if extensions
            else b""
        )
        sid = stream_id if stream_id is not None else self._next_stream_id()
        return GapWireRequest(
            stream_id=sid,
            query=query or "",
            operation_name=operation_name or "",
            variables_json=vars_bytes,
            extensions_json=ext_bytes,
            idempotency_key="",
            headers=wire_headers,
            media_type=media_type,
        )

    def _decode_wire_response_dict(
        self, resp: GapWireResponse, *, expected_stream_id: int | None = None
    ) -> dict[str, Any]:
        if expected_stream_id is not None and resp.stream_id != expected_stream_id:
            raise NgcError(
                "UPSTREAM_ERROR",
                f"GAPB response stream_id mismatch ({resp.stream_id} != {expected_stream_id})",
            )
        if not resp.body_json:
            if resp.status_code >= 400:
                code = next(
                    (c for c, st in NGC_HTTP_STATUS_MAP.items() if st == resp.status_code),
                    "UPSTREAM_ERROR",
                )
                raise NgcError(code, f"GAPB upstream error status {resp.status_code}")
            return {}
        data = self._parse_ndjson_response_line(resp.body_json)
        return data

    async def _unix_gapb_roundtrip_async(self, frame: GapWireFrame) -> GapWireFrame:
        sock_path = self._validate_unix_socket_path()
        max_frame = max(self._max_line_bytes, DEFAULT_MAX_FRAME_BYTES)
        encoded = encode_gapb_frame(frame, max_frame)
        writer: asyncio.StreamWriter | None = None
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(sock_path, limit=max_frame),
                timeout=self._timeout,
            )
            writer.write(encoded)
            await asyncio.wait_for(writer.drain(), timeout=self._timeout)
            if writer.can_write_eof():
                writer.write_eof()
            resp_frame = await asyncio.wait_for(
                async_read_gapb_frame(reader, max_frame), timeout=self._timeout
            )
        except NgcError:
            raise
        except GapWireFrameError as exc:
            raise sanitize_ngc_error(
                NgcError("UPSTREAM_ERROR", f"Invalid GAPB response frame: {exc}"),
                self.redactor,
            ) from exc
        except TimeoutError as exc:
            raise NgcError("DEADLINE_EXCEEDED", "Unix IPC GAPB request timed out") from exc
        except OSError as exc:
            raise sanitize_ngc_error(
                NgcError("UNAVAILABLE", f"Unix IPC GAPB connection failed: {exc}"),
                self.redactor,
            ) from exc
        finally:
            if writer is not None:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass
        if resp_frame is None:
            raise NgcError(
                "UNAVAILABLE", "Unix IPC server closed connection before sending GAPB response"
            )
        return resp_frame

    def _unix_gapb_roundtrip_sync(self, frame: GapWireFrame) -> GapWireFrame:
        sock_path = self._validate_unix_socket_path()
        max_frame = max(self._max_line_bytes, DEFAULT_MAX_FRAME_BYTES)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(self._timeout)
            sock.connect(sock_path)
            write_gapb_frame_sync(sock, frame, max_frame)
            try:
                sock.shutdown(socket.SHUT_WR)
            except OSError:
                pass
            resp_frame = read_gapb_frame_sync(sock, max_frame, allow_eof=False)
        except NgcError:
            raise
        except GapWireFrameError as exc:
            raise sanitize_ngc_error(
                NgcError("UPSTREAM_ERROR", f"Invalid GAPB response frame: {exc}"),
                self.redactor,
            ) from exc
        except TimeoutError as exc:
            raise NgcError("DEADLINE_EXCEEDED", "Unix IPC GAPB request timed out") from exc
        except OSError as exc:
            raise sanitize_ngc_error(
                NgcError("UNAVAILABLE", f"Unix IPC GAPB connection failed: {exc}"),
                self.redactor,
            ) from exc
        finally:
            sock.close()
        assert resp_frame is not None
        return resp_frame

    async def ping_unix(self, nonce: int = 1) -> int:
        """Sends a `GAPB` v1 `Ping` control frame over `unix://` and validates `Pong.nonce`."""
        if type(nonce) is not int or nonce < 0:
            raise ValueError("nonce must be a non-negative integer")
        resp_frame = await self._unix_gapb_roundtrip_async(
            GapWireFrame(ping=GapWireControl(nonce=nonce))
        )
        if resp_frame.error is not None:
            raise sanitize_ngc_error(
                NgcError(resp_frame.error.code or "UPSTREAM_ERROR", resp_frame.error.message),
                self.redactor,
            )
        if resp_frame.pong is None:
            raise NgcError("UPSTREAM_ERROR", "Expected GAPB Pong frame")
        if resp_frame.pong.nonce != nonce:
            raise NgcError("UPSTREAM_ERROR", "GAPB Pong nonce mismatch")
        return resp_frame.pong.nonce

    async def graphql_batch_unix(
        self,
        requests: list[dict[str, Any]],
        *,
        path: str | None = None,
        headers: dict[str, str] | None = None,
        batch_id: int = 1,
    ) -> list[dict[str, Any]]:
        """Executes a bounded `GAPB` v1 `GapWireBatchRequest` over `unix://` (`FED-029`)."""
        if path is not None:
            saved_path = self._unix_socket_path
            parsed = parse_endpoint_uri(
                path if path.lower().startswith("unix://") else f"unix://{path}"
            )
            self._unix_socket_path = parsed.path
            try:
                return await self.graphql_batch_unix(
                    requests, path=None, headers=headers, batch_id=batch_id
                )
            finally:
                self._unix_socket_path = saved_path

        if not isinstance(requests, list) or not requests:
            raise NgcError("INVALID_ARGUMENT", "requests batch must be a non-empty list")
        if len(requests) > MAX_WIRE_BATCH_SIZE:
            raise NgcError(
                "INVALID_ARGUMENT",
                f"requests batch size {len(requests)} exceeds cap ({MAX_WIRE_BATCH_SIZE})",
            )
        wire_reqs: list[GapWireRequest] = []
        for idx, item in enumerate(requests):
            if not isinstance(item, dict):
                raise NgcError("INVALID_ARGUMENT", f"batch item {idx} must be a dict")
            merged_hdrs = {**(headers or {}), **(item.get("headers") or {})}
            wire_reqs.append(
                self._build_wire_request(
                    query=item.get("query"),
                    variables=item.get("variables"),
                    operation_name=item.get("operation_name") or item.get("operationName"),
                    extensions=item.get("extensions"),
                    headers=merged_hdrs,
                )
            )
        resp_frame = await self._unix_gapb_roundtrip_async(
            GapWireFrame(
                batch_request=GapWireBatchRequest(batch_id=batch_id, requests=wire_reqs)
            )
        )
        if resp_frame.error is not None:
            raise sanitize_ngc_error(
                NgcError(resp_frame.error.code or "UPSTREAM_ERROR", resp_frame.error.message),
                self.redactor,
            )
        if resp_frame.batch_response is None:
            raise NgcError("UPSTREAM_ERROR", "Expected GAPB BatchResponse frame")
        if resp_frame.batch_response.batch_id != batch_id:
            raise NgcError("UPSTREAM_ERROR", "GAPB BatchResponse batch_id mismatch")
        out: list[dict[str, Any]] = []
        for item_req, item_resp in zip(wire_reqs, resp_frame.batch_response.responses, strict=False):
            out.append(
                self._decode_wire_response_dict(item_resp, expected_stream_id=item_req.stream_id)
            )
        return out

    async def _unix_graphql_async(
        self,
        query: str | None = None,
        variables: dict[str, Any] | None = None,
        operation_name: str | None = None,
        *,
        extensions: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        if self._framing == "binary":
            wire_req = self._build_wire_request(
                query=query,
                variables=variables,
                operation_name=operation_name,
                extensions=extensions,
                headers=headers,
            )
            resp_frame = await self._unix_gapb_roundtrip_async(GapWireFrame(request=wire_req))
            if resp_frame.error is not None:
                err_code = (
                    resp_frame.error.code
                    if resp_frame.error.code in NGC_HTTP_STATUS_MAP
                    else "UPSTREAM_ERROR"
                )
                raise sanitize_ngc_error(
                    NgcError(err_code, resp_frame.error.message), self.redactor
                )
            if resp_frame.response is None:
                raise NgcError("UPSTREAM_ERROR", "Expected GAPB Response frame")
            return self._decode_wire_response_dict(
                resp_frame.response, expected_stream_id=wire_req.stream_id
            )

        sock_path = self._validate_unix_socket_path()
        frame = self._build_ndjson_frame(
            query=query,
            variables=variables,
            operation_name=operation_name,
            extensions=extensions,
            headers=headers,
        )
        writer: asyncio.StreamWriter | None = None
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(sock_path, limit=self._max_line_bytes),
                timeout=self._timeout,
            )
            writer.write(frame)
            await asyncio.wait_for(writer.drain(), timeout=self._timeout)
            if writer.can_write_eof():
                writer.write_eof()
            try:
                raw_line = await asyncio.wait_for(
                    reader.readuntil(b"\n"), timeout=self._timeout
                )
            except asyncio.LimitOverrunError as exc:
                raise NgcError(
                    "UPSTREAM_ERROR", "Unix IPC response line exceeded max_line_bytes"
                ) from exc
            except asyncio.IncompleteReadError as exc:
                if not exc.partial:
                    raise NgcError(
                        "UNAVAILABLE",
                        "Unix IPC server closed connection before sending response",
                    ) from exc
                raw_line = exc.partial
        except NgcError:
            raise
        except TimeoutError as exc:
            raise NgcError("DEADLINE_EXCEEDED", "Unix IPC request timed out") from exc
        except OSError as exc:
            raise sanitize_ngc_error(
                NgcError("UNAVAILABLE", f"Unix IPC connection failed: {exc}"),
                self.redactor,
            ) from exc
        finally:
            if writer is not None:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass
        return self._parse_ndjson_response_line(raw_line)

    def graphql_sync(
        self,
        query: str | None = None,
        variables: dict[str, Any] | None = None,
        operation_name: str | None = None,
        *,
        extensions: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Executes a synchronous GAP-QL query over `unix:///path/to.sock` (NDJSON/`GAPB`) or HTTP."""
        if self._unix_socket_path is not None:
            if self._framing == "binary":
                wire_req = self._build_wire_request(
                    query=query,
                    variables=variables,
                    operation_name=operation_name,
                    extensions=extensions,
                    headers=headers,
                )
                resp_frame = self._unix_gapb_roundtrip_sync(GapWireFrame(request=wire_req))
                if resp_frame.error is not None:
                    err_code = (
                        resp_frame.error.code
                        if resp_frame.error.code in NGC_HTTP_STATUS_MAP
                        else "UPSTREAM_ERROR"
                    )
                    raise sanitize_ngc_error(
                        NgcError(err_code, resp_frame.error.message), self.redactor
                    )
                if resp_frame.response is None:
                    raise NgcError("UPSTREAM_ERROR", "Expected GAPB Response frame")
                return self._decode_wire_response_dict(
                    resp_frame.response, expected_stream_id=wire_req.stream_id
                )

            sock_path = self._validate_unix_socket_path()
            frame = self._build_ndjson_frame(
                query=query,
                variables=variables,
                operation_name=operation_name,
                extensions=extensions,
                headers=headers,
            )
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.settimeout(self._timeout)
                sock.connect(sock_path)
                sock.sendall(frame)
                try:
                    sock.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
                buf = bytearray()
                while True:
                    chunk = sock.recv(min(65536, self._max_line_bytes + 1 - len(buf)))
                    if not chunk:
                        break
                    nl = chunk.find(b"\n")
                    if nl != -1:
                        buf.extend(chunk[: nl + 1])
                        break
                    buf.extend(chunk)
                    if len(buf) > self._max_line_bytes:
                        raise NgcError(
                            "UPSTREAM_ERROR",
                            "Unix IPC response line exceeded max_line_bytes",
                        )
            except NgcError:
                raise
            except TimeoutError as exc:
                raise NgcError("DEADLINE_EXCEEDED", "Unix IPC request timed out") from exc
            except OSError as exc:
                raise sanitize_ngc_error(
                    NgcError("UNAVAILABLE", f"Unix IPC connection failed: {exc}"),
                    self.redactor,
                ) from exc
            finally:
                sock.close()
            if not buf:
                raise NgcError(
                    "UNAVAILABLE",
                    "Unix IPC server closed connection before sending response",
                )
            return self._parse_ndjson_response_line(bytes(buf))

        payload: dict[str, Any] = {}
        if query is not None:
            payload["query"] = query
        if variables is not None:
            payload["variables"] = variables
        if operation_name is not None:
            payload["operationName"] = operation_name
        if extensions is not None:
            payload["extensions"] = extensions
        req_headers = {"Content-Type": "application/json", **self._base_headers, **(headers or {})}
        with httpx.Client(base_url=self.base_url, timeout=self._timeout) as sync_client:
            resp = sync_client.post("/graphql", json=payload, headers=req_headers)
        if resp.status_code >= 400:
            raise self._ngc_error_from_response(resp)
        data = resp.json()
        if not isinstance(data, dict):
            raise NgcError("UPSTREAM_ERROR", "GraphQL response must be a JSON object")
        return data

    async def __aenter__(self) -> GapGatewayClient:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()

    def _ngc_error_from_response(self, resp: httpx.Response) -> NgcError:
        try:
            body = resp.json()
            if isinstance(body, dict) and "code" in body and "message" in body:
                err = NgcError.from_dict(body)
                if resp.status_code == 429 and err.retry_after_ms == 0:
                    ra = resp.headers.get("Retry-After")
                    if ra and ra.isdigit():
                        err.retry_after_ms = int(ra) * 1000
                        err.retryable = True
                return sanitize_ngc_error(err, self.redactor)
        except Exception:
            pass
        code = next(
            (c for c, st in NGC_HTTP_STATUS_MAP.items() if st == resp.status_code),
            "UPSTREAM_ERROR" if resp.status_code >= 500 else "INVALID_ARGUMENT",
        )
        return sanitize_ngc_error(
            NgcError(
                code=code,
                message=f"HTTP {resp.status_code}: {resp.text}",
                retryable=resp.status_code in (429, 503),
            ),
            self.redactor,
        )

    async def healthz(self) -> dict[str, Any]:
        """Calls `GET /healthz`."""
        resp = await self._require_http_client().get("/healthz")
        if resp.status_code >= 400:
            raise self._ngc_error_from_response(resp)
        data = resp.json()
        return data if isinstance(data, dict) else {"status": data}

    async def readyz(self) -> dict[str, Any]:
        """Calls `GET /readyz`."""
        resp = await self._require_http_client().get("/readyz")
        if resp.status_code >= 400:
            raise self._ngc_error_from_response(resp)
        data = resp.json()
        return data if isinstance(data, dict) else {"status": data}

    async def graphql(
        self,
        query: str | None = None,
        variables: dict[str, Any] | None = None,
        operation_name: str | None = None,
        *,
        extensions: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Executes a `POST /graphql` or `unix://` NDJSON query or mutation."""
        if self._unix_socket_path is not None:
            return await self._unix_graphql_async(
                query=query,
                variables=variables,
                operation_name=operation_name,
                extensions=extensions,
                headers=headers,
            )

        payload: dict[str, Any] = {}
        if query is not None:
            payload["query"] = query
        if variables is not None:
            payload["variables"] = variables
        if operation_name is not None:
            payload["operationName"] = operation_name
        if extensions is not None:
            payload["extensions"] = extensions

        req_headers = {"Content-Type": "application/json", **(headers or {})}
        resp = await self._require_http_client().post(
            "/graphql", json=payload, headers=req_headers
        )
        if resp.status_code >= 400:
            raise self._ngc_error_from_response(resp)
        data = resp.json()
        if not isinstance(data, dict):
            raise NgcError("UPSTREAM_ERROR", "GraphQL response must be a JSON object")
        return data

    async def graphql_apq(
        self,
        query: str,
        variables: dict[str, Any] | None = None,
        operation_name: str | None = None,
        *,
        sha256_hash: str | None = None,
        extensions: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Executes an Apollo APQ persisted query (`GQL-061`), registering on miss."""
        digest = (sha256_hash or hashlib.sha256(query.encode("utf-8")).hexdigest()).lower()
        merged_ext = copy.deepcopy(extensions) if extensions else {}
        merged_ext["persistedQuery"] = {"version": 1, "sha256Hash": digest}

        res = await self.graphql(
            query=None,
            variables=variables,
            operation_name=operation_name,
            extensions=merged_ext,
            headers=headers,
        )
        errors = res.get("errors")
        if isinstance(errors, list) and any(
            isinstance(e, dict)
            and (
                e.get("extensions", {}).get("code")
                in ("GAP_PERSISTED_OPERATION_NOT_FOUND", "PERSISTED_QUERY_NOT_FOUND")
                or "PersistedQueryNotFound" in str(e.get("message", ""))
            )
            for e in errors
        ):
            return await self.graphql(
                query=query,
                variables=variables,
                operation_name=operation_name,
                extensions=merged_ext,
                headers=headers,
            )
        return res

    async def graphql_stream(
        self,
        query: str | None = None,
        variables: dict[str, Any] | None = None,
        operation_name: str | None = None,
        *,
        extensions: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Streams SSE events from `POST /graphql/stream` (or yields UDS NDJSON result)."""
        if self._unix_socket_path is not None:
            yield await self._unix_graphql_async(
                query=query,
                variables=variables,
                operation_name=operation_name,
                extensions=extensions,
                headers=headers,
            )
            return

        payload: dict[str, Any] = {}
        if query is not None:
            payload["query"] = query
        if variables is not None:
            payload["variables"] = variables
        if operation_name is not None:
            payload["operationName"] = operation_name
        if extensions is not None:
            payload["extensions"] = extensions

        req_headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            **(headers or {}),
        }
        async with self._require_http_client().stream(
            "POST", "/graphql/stream", json=payload, headers=req_headers
        ) as resp:
            if resp.status_code >= 400:
                await resp.aread()
                raise self._ngc_error_from_response(resp)
            event_lines: list[str] = []
            async for line in resp.aiter_lines():
                if line == "":
                    parsed = _parse_sse_buffer(event_lines)
                    event_lines.clear()
                    if parsed is not None:
                        ev_name, data_str = parsed
                        item = json.loads(data_str)
                        if ev_name == "error" and isinstance(item, dict):
                            raise sanitize_ngc_error(NgcError.from_dict(item), self.redactor)
                        yield item
                else:
                    event_lines.append(line)
            parsed = _parse_sse_buffer(event_lines)
            if parsed is not None:
                ev_name, data_str = parsed
                item = json.loads(data_str)
                if ev_name == "error" and isinstance(item, dict):
                    raise sanitize_ngc_error(NgcError.from_dict(item), self.redactor)
                yield item

    async def ngc_unary(
        self,
        method: str,
        payload: dict[str, Any] | None = None,
        *,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Executes a unary NGC HTTP/JSON RPC (`POST /gap/ngc/v1/<Method>`)."""
        if method not in NGC_RPC_METHODS or method in STREAMING_NGC_METHODS:
            raise NgcError("INVALID_ARGUMENT", f"Unsupported unary NGC method: {method!r}")
        req_headers = {"Content-Type": "application/json", **(headers or {})}
        resp = await self._require_http_client().post(
            f"/gap/ngc/v1/{method}", json=payload or {}, headers=req_headers
        )
        if resp.status_code >= 400:
            raise self._ngc_error_from_response(resp)
        data = resp.json()
        if not isinstance(data, dict):
            raise NgcError("UPSTREAM_ERROR", "NGC unary response must be JSON object")
        return data

    async def ngc_describe(
        self, known_spec_hash: str = "", *, headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        payload = {"knownSpecHash": known_spec_hash} if known_spec_hash else {}
        return await self.ngc_unary("Describe", payload, headers=headers)

    async def ngc_mutate(
        self, request: dict[str, Any], *, headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        return await self.ngc_unary("Mutate", request, headers=headers)

    async def ngc_start_task(
        self, request: dict[str, Any], *, headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        return await self.ngc_unary("StartTask", request, headers=headers)

    async def ngc_get_task(
        self, request: dict[str, Any], *, headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        return await self.ngc_unary("GetTask", request, headers=headers)

    async def ngc_cancel_task(
        self, request: dict[str, Any], *, headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        return await self.ngc_unary("CancelTask", request, headers=headers)

    async def ngc_sketch(
        self, request: dict[str, Any], *, headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        return await self.ngc_unary("Sketch", request, headers=headers)

    async def ngc_health(
        self, *, headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        return await self.ngc_unary("Health", {}, headers=headers)

    async def ngc_explain(
        self, request: dict[str, Any], *, headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        return await self.ngc_unary("Explain", request, headers=headers)

    async def ngc_query(
        self, request: dict[str, Any], *, headers: dict[str, str] | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        """Streams NDJSON `QueryResponse` frames from `POST /gap/ngc/v1/Query`."""
        req_headers = {"Content-Type": "application/json", **(headers or {})}
        async with self._require_http_client().stream(
            "POST", "/gap/ngc/v1/Query", json=request, headers=req_headers
        ) as resp:
            if resp.status_code >= 400:
                await resp.aread()
                raise self._ngc_error_from_response(resp)
            async for line in resp.aiter_lines():
                stripped = line.strip()
                if not stripped:
                    continue
                item = json.loads(stripped)
                if isinstance(item, dict) and "error" in item and isinstance(item["error"], dict):
                    raise sanitize_ngc_error(
                        NgcError.from_dict(item["error"]), self.redactor
                    )
                yield item

    async def _ngc_sse_stream(
        self,
        method: str,
        request: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        req_headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            **(headers or {}),
        }
        async with self._require_http_client().stream(
            "POST", f"/gap/ngc/v1/{method}", json=request, headers=req_headers
        ) as resp:
            if resp.status_code >= 400:
                await resp.aread()
                raise self._ngc_error_from_response(resp)
            event_lines: list[str] = []
            async for line in resp.aiter_lines():
                if line == "":
                    parsed = _parse_sse_buffer(event_lines)
                    event_lines.clear()
                    if parsed is not None:
                        ev_name, data_str = parsed
                        item = json.loads(data_str)
                        if ev_name == "error" and isinstance(item, dict):
                            raise sanitize_ngc_error(NgcError.from_dict(item), self.redactor)
                        yield item
                else:
                    event_lines.append(line)
            parsed = _parse_sse_buffer(event_lines)
            if parsed is not None:
                ev_name, data_str = parsed
                item = json.loads(data_str)
                if ev_name == "error" and isinstance(item, dict):
                    raise sanitize_ngc_error(NgcError.from_dict(item), self.redactor)
                yield item

    async def ngc_subscribe(
        self, request: dict[str, Any], *, headers: dict[str, str] | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        """Streams SSE `Event` frames from `POST /gap/ngc/v1/Subscribe`."""
        async for ev in self._ngc_sse_stream("Subscribe", request, headers=headers):
            yield ev

    async def ngc_watch_task(
        self, request: dict[str, Any], *, headers: dict[str, str] | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        """Streams SSE `TaskStatus` frames from `POST /gap/ngc/v1/WatchTask`."""
        async for st in self._ngc_sse_stream("WatchTask", request, headers=headers):
            yield st

    def register_persisted_operation(
        self, document: str, name: str | None = None
    ) -> dict[str, Any]:
        """Registers a persisted GraphQL operation keyed by SHA-256 and optional name."""
        digest = compute_persisted_sha256(document)
        entry = {"sha256_hash": digest, "document": document, "name": name}
        if not hasattr(self, "_persisted_by_hash"):
            self._persisted_by_hash: dict[str, dict[str, Any]] = {}
            self._persisted_by_name: dict[str, dict[str, Any]] = {}
        self._persisted_by_hash[digest] = entry
        if name:
            self._persisted_by_name[name] = entry
        return dict(entry)

    async def execute_persisted(
        self,
        name_or_sha256: str,
        *,
        variables: dict[str, Any] | None = None,
        operation_name: str | None = None,
        include_query_on_miss: bool = True,
        extensions: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Executes a persisted GraphQL query by name or SHA-256 hash (`GQL-061`)."""
        by_hash = getattr(self, "_persisted_by_hash", {})
        by_name = getattr(self, "_persisted_by_name", {})
        entry = by_hash.get(name_or_sha256) or by_name.get(name_or_sha256)
        digest = entry["sha256_hash"] if entry is not None else name_or_sha256.lower()
        merged_ext = copy.deepcopy(extensions) if extensions else {}
        merged_ext["persistedQuery"] = {"version": 1, "sha256Hash": digest}
        res = await self.graphql(
            query=None,
            variables=variables,
            operation_name=operation_name,
            extensions=merged_ext,
            headers=headers,
        )
        errors = res.get("errors")
        if (
            include_query_on_miss
            and entry is not None
            and isinstance(errors, list)
            and any(
                isinstance(e, dict)
                and (
                    e.get("extensions", {}).get("code")
                    in ("GAP_PERSISTED_OPERATION_NOT_FOUND", "PERSISTED_QUERY_NOT_FOUND")
                    or "PersistedQueryNotFound" in str(e.get("message", ""))
                )
                for e in errors
            )
        ):
            return await self.graphql(
                query=entry["document"],
                variables=variables,
                operation_name=operation_name,
                extensions=merged_ext,
                headers=headers,
            )
        return res

    async def stream_operation(
        self,
        query: str,
        *,
        variables: dict[str, Any] | None = None,
        operation_name: str | None = None,
        extensions: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Streams a GraphQL subscription operation via `POST /graphql/stream`."""
        async for ev in self.graphql_stream(
            query=query,
            variables=variables,
            operation_name=operation_name,
            extensions=extensions,
            headers=headers,
        ):
            yield ev

    async def decide(
        self,
        *,
        state: Any,
        questions: list[DecisionQuestionInput | dict[str, Any]],
        operation_name: str | None = None,
        extensions: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Executes non-generative System-1 `Query.gap.decide` over `POST /graphql` (`GQL-025`)."""
        serialized = [
            q.to_dict() if isinstance(q, DecisionQuestionInput) else q for q in questions
        ]
        query = (
            "query GapDecide($input: DecideInput!) {\n"
            "  gap {\n"
            "    decide(input: $input) {\n"
            "      status model router inputTokens outputTokens warning\n"
            "      answers { key kind choice score noul yes confidence probabilities { key probability } }\n"
            "    }\n"
            "  }\n"
            "}"
        )
        res = await self.graphql(
            query=query,
            variables={"input": {"state": state, "questions": serialized}},
            operation_name=operation_name,
            extensions=extensions,
            headers=headers,
        )
        if res.get("errors"):
            first = res["errors"][0] if isinstance(res["errors"], list) else res["errors"]
            msg = first.get("message", "Query.gap.decide failed") if isinstance(first, dict) else str(first)
            code = "INTERNAL"
            if isinstance(first, dict) and isinstance(first.get("extensions"), dict):
                code = str(first["extensions"].get("code") or "INTERNAL")
            raise sanitize_ngc_error(NgcError(code, str(msg)), self.redactor)
        gap_obj = (res.get("data") or {}).get("gap")
        raw = gap_obj.get("decide") if isinstance(gap_obj, dict) else None
        if not isinstance(raw, dict):
            raise NgcError("UPSTREAM_ERROR", "Query.gap.decide response missing data.gap.decide")
        return raw

    async def agent_card(
        self, *, headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        """Fetches the remote A2A v1.0 AgentCard from `/.well-known/agent-card.json`."""
        req_headers = {"Accept": "application/json", **(headers or {})}
        resp = await self._require_http_client().get(
            "/.well-known/agent-card.json", headers=req_headers
        )
        if resp.status_code >= 400:
            raise self._ngc_error_from_response(resp)
        data = resp.json()
        if not isinstance(data, dict):
            raise NgcError("UPSTREAM_ERROR", "AgentCard response must be a JSON object")
        return data

    async def _post_a2a(
        self,
        method: str,
        params: dict[str, Any],
        *,
        extensions: list[str] | None = None,
        version: str = A2A_PROTOCOL_VERSION,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        canonical_method = normalize_a2a_method(method)
        counter = getattr(self, "_a2a_rpc_counter", 0) + 1
        self._a2a_rpc_counter = counter
        req_headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "A2A-Version": version,
        }
        if extensions:
            req_headers["A2A-Extensions"] = ", ".join(extensions)
        if headers:
            req_headers.update(headers)
        resp = await self._require_http_client().post(
            "/a2a",
            json={
                "jsonrpc": "2.0",
                "id": counter,
                "method": canonical_method,
                "params": params,
            },
            headers=req_headers,
        )
        if resp.status_code >= 400:
            raise self._ngc_error_from_response(resp)
        envelope = resp.json()
        if not isinstance(envelope, dict):
            raise NgcError("UPSTREAM_ERROR", f"A2A {canonical_method} response must be JSON object")
        if "error" in envelope and envelope["error"] is not None:
            err = envelope["error"]
            if isinstance(err, dict):
                data = err.get("data") if isinstance(err.get("data"), dict) else {}
                code = str(data.get("code") or err.get("code") or "UPSTREAM_ERROR")
                if code not in NGC_HTTP_STATUS_MAP:
                    code = "UPSTREAM_ERROR"
                raise sanitize_ngc_error(
                    NgcError(code, str(err.get("message") or f"A2A {canonical_method} error")),
                    self.redactor,
                )
            raise NgcError("UPSTREAM_ERROR", f"A2A {canonical_method} failed")
        result = envelope.get("result")
        if not isinstance(result, dict):
            raise NgcError("UPSTREAM_ERROR", f"A2A response missing result for {canonical_method}")
        return result

    async def send_a2a_message(
        self,
        message: dict[str, Any] | str,
        *,
        gapql: str | None = None,
        variables: dict[str, Any] | None = None,
        message_id: str | None = None,
        context_id: str | None = None,
        task_id: str | None = None,
        role: str = "ROLE_USER",
        return_immediately: bool | None = None,
        tenant: str | None = None,
        metadata: dict[str, Any] | None = None,
        extensions: list[str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Sends an A2A v1.0 `SendMessage` JSON-RPC 2.0 request to `/a2a`."""
        if isinstance(message, dict) and "parts" in message:
            normalized_msg = message
        else:
            counter = getattr(self, "_a2a_rpc_counter", 0) + 1
            mid = message_id or f"msg-{counter}"
            if gapql is not None:
                data_part: dict[str, Any] = {"gapql": gapql}
                if variables is not None:
                    data_part["variables"] = variables
                parts: list[dict[str, Any]] = [
                    {"data": data_part, "mediaType": "application/json"}
                ]
            else:
                parts = [{"text": str(message)}]
            normalized_msg = {
                "messageId": mid,
                "role": role,
                "parts": parts,
            }
            if context_id is not None:
                normalized_msg["contextId"] = context_id
            if task_id is not None:
                normalized_msg["taskId"] = task_id

        params: dict[str, Any] = {"message": normalized_msg}
        if return_immediately is not None:
            params["configuration"] = {"returnImmediately": return_immediately}
        if tenant is not None:
            params["tenant"] = tenant
        if metadata is not None:
            params["metadata"] = metadata
        return await self._post_a2a(
            "SendMessage", params, extensions=extensions, headers=headers
        )

    async def get_a2a_task(
        self,
        task_id: str,
        *,
        history_length: int | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Invokes A2A v1.0 `GetTask` on `/a2a`."""
        params: dict[str, Any] = {"id": task_id}
        if history_length is not None:
            params["historyLength"] = history_length
        return await self._post_a2a("GetTask", params, headers=headers)

    async def list_a2a_tasks(
        self,
        *,
        context_id: str | None = None,
        page_size: int | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Invokes A2A v1.0 `ListTasks` on `/a2a`."""
        params: dict[str, Any] = {}
        if context_id is not None:
            params["contextId"] = context_id
        if page_size is not None:
            params["pageSize"] = page_size
        return await self._post_a2a("ListTasks", params, headers=headers)

    async def cancel_a2a_task(
        self,
        task_id: str,
        *,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Invokes A2A v1.0 `CancelTask` on `/a2a`."""
        return await self._post_a2a("CancelTask", {"id": task_id}, headers=headers)


# ---------------------------------------------------------------------------
# GAP v1.2.6 Extensions: System-1 Decide, A2A Runtime, GQL Anti-Harvesting,
# Persisted Queries, and `@format(as: COLUMNAR)` (`GQL-025`, `GQL-063/064/073`)
# ---------------------------------------------------------------------------


class DecisionQuestionKind(StrEnum):
    """Non-generative System-1 question kinds (`GQL-025`, `builtin.graphql`)."""

    CHOICE = "CHOICE"
    SCORE = "SCORE"
    NOUL = "NOUL"


class DecisionStatus(StrEnum):
    """System-1 evaluation status (`GQL-025`, `builtin.graphql`)."""

    COMPLETED = "COMPLETED"
    DEGRADED = "DEGRADED"
    UNAVAILABLE = "UNAVAILABLE"


@dataclass(frozen=True)
class DecisionCriterionInput:
    """Candidate criterion for a `CHOICE`, `SCORE`, or 2-key `NOUL` decision question."""

    key: str
    description: str

    def __post_init__(self) -> None:
        if not isinstance(self.key, str) or not self.key.strip():
            raise NgcError("INVALID_ARGUMENT", "DecisionCriterionInput.key must be non-empty str")
        if not isinstance(self.description, str) or not self.description.strip():
            raise NgcError(
                "INVALID_ARGUMENT",
                "DecisionCriterionInput.description must be non-empty str",
            )
        object.__setattr__(self, "key", self.key.strip())
        object.__setattr__(self, "description", self.description.strip())

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> DecisionCriterionInput:
        if not isinstance(raw, dict):
            raise NgcError("INVALID_ARGUMENT", "DecisionCriterionInput must be a JSON object")
        key = raw.get("key")
        desc = raw.get("description")
        if not isinstance(key, str) or not key.strip():
            raise NgcError("INVALID_ARGUMENT", "DecisionCriterionInput.key must be non-empty str")
        if not isinstance(desc, str) or not desc.strip():
            raise NgcError(
                "INVALID_ARGUMENT",
                "DecisionCriterionInput.description must be non-empty str",
            )
        return cls(key=key.strip(), description=desc.strip())

    def to_dict(self) -> dict[str, str]:
        return {"key": self.key, "description": self.description}


@dataclass(frozen=True)
class DecisionQuestionInput:
    """Input question for `Query.gap.decide` (`GQL-025`)."""

    key: str
    kind: DecisionQuestionKind | str
    instructions: str
    criteria: list[DecisionCriterionInput] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not isinstance(self.key, str) or not self.key.strip():
            raise NgcError("INVALID_ARGUMENT", "DecisionQuestionInput.key must be non-empty str")
        kind_norm = str(self.kind).strip().upper()
        if kind_norm not in ("CHOICE", "SCORE", "NOUL"):
            raise NgcError(
                "INVALID_ARGUMENT", f"Invalid DecisionQuestionKind: {self.kind!r}"
            )
        object.__setattr__(self, "kind", DecisionQuestionKind(kind_norm))
        if not isinstance(self.instructions, str) or not self.instructions.strip():
            raise NgcError(
                "INVALID_ARGUMENT",
                "DecisionQuestionInput.instructions must be non-empty str",
            )
        if len(self.criteria) > MAX_DECIDE_CHOICES:
            raise NgcError(
                "INVALID_ARGUMENT",
                f"DecisionQuestionInput '{self.key}' exceeds max {MAX_DECIDE_CHOICES} criteria",
            )
        if self.kind == DecisionQuestionKind.CHOICE and len(self.criteria) < 2:
            raise NgcError(
                "INVALID_ARGUMENT",
                f"CHOICE question '{self.key}' requires at least 2 criteria",
            )
        if self.kind == DecisionQuestionKind.SCORE and 0 < len(self.criteria) < 2:
            raise NgcError(
                "INVALID_ARGUMENT",
                f"SCORE question '{self.key}' requires at least 2 criteria when criteria is provided",
            )
        if self.kind == DecisionQuestionKind.NOUL and self.criteria:
            if len(self.criteria) != 2 or {c.key for c in self.criteria} != {"true", "false"}:
                raise NgcError(
                    "INVALID_ARGUMENT",
                    f"NOUL question '{self.key}' criteria must be omitted/empty or contain "
                    "exact 2 keys `true` and `false` (`GQL-025`, `RTE-047`)",
                )
        seen_keys: set[str] = set()
        for c in self.criteria:
            if c.key in seen_keys:
                raise NgcError(
                    "INVALID_ARGUMENT",
                    f"Duplicate criterion key '{c.key}' in question '{self.key}'",
                )
            seen_keys.add(c.key)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> DecisionQuestionInput:
        if not isinstance(raw, dict):
            raise NgcError("INVALID_ARGUMENT", "DecisionQuestionInput must be a JSON object")
        raw_key = raw.get("key")
        if not isinstance(raw_key, str) or not raw_key.strip():
            raise NgcError("INVALID_ARGUMENT", "DecisionQuestionInput.key must be non-empty str")
        raw_kind = raw.get("kind")
        if isinstance(raw_kind, DecisionQuestionKind):
            kind_val: DecisionQuestionKind | str = raw_kind
        elif isinstance(raw_kind, str) and raw_kind.strip():
            kind_val = raw_kind.strip()
        else:
            raise NgcError(
                "INVALID_ARGUMENT",
                "DecisionQuestionInput.kind must be a valid DecisionQuestionKind str",
            )
        raw_instructions = raw.get("instructions")
        if not isinstance(raw_instructions, str) or not raw_instructions.strip():
            raise NgcError(
                "INVALID_ARGUMENT",
                "DecisionQuestionInput.instructions must be non-empty str",
            )
        if "criteria" not in raw or raw["criteria"] is None:
            raw_criteria: Any = []
        else:
            raw_criteria = raw["criteria"]
        if not isinstance(raw_criteria, list):
            raise NgcError("INVALID_ARGUMENT", "DecisionQuestionInput.criteria must be a list")
        criteria = [
            c if isinstance(c, DecisionCriterionInput) else DecisionCriterionInput.from_dict(c)
            for c in raw_criteria
        ]
        return cls(
            key=raw_key.strip(),
            kind=kind_val,
            instructions=raw_instructions.strip(),
            criteria=criteria,
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "key": self.key,
            "kind": str(self.kind),
            "instructions": self.instructions,
        }
        if self.criteria:
            out["criteria"] = [c.to_dict() for c in self.criteria]
        return out


@dataclass(frozen=True)
class DecideInput:
    """GraphQL `DecideInput` container bounded to at most 32 questions (`GQL-025`)."""

    state: Any
    questions: list[DecisionQuestionInput]

    def __post_init__(self) -> None:
        if not self.questions:
            raise NgcError("INVALID_ARGUMENT", "DecideInput.questions must be non-empty")
        if len(self.questions) > MAX_DECIDE_QUESTIONS:
            raise NgcError(
                "INVALID_ARGUMENT",
                f"DecideInput.questions exceeds maximum of {MAX_DECIDE_QUESTIONS}",
            )
        seen: set[str] = set()
        for q in self.questions:
            if q.key in seen:
                raise NgcError("INVALID_ARGUMENT", f"Duplicate question key: {q.key!r}")
            seen.add(q.key)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> DecideInput:
        if not isinstance(raw, dict):
            raise NgcError("INVALID_ARGUMENT", "DecideInput must be a JSON object")
        if "state" not in raw:
            raise NgcError("INVALID_ARGUMENT", "DecideInput.state is required")
        raw_qs = raw.get("questions")
        if not isinstance(raw_qs, list):
            raise NgcError("INVALID_ARGUMENT", "DecideInput.questions must be a list")
        questions = [
            q if isinstance(q, DecisionQuestionInput) else DecisionQuestionInput.from_dict(q)
            for q in raw_qs
        ]
        return cls(state=raw["state"], questions=questions)

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "questions": [q.to_dict() for q in self.questions],
        }


@dataclass(frozen=True)
class DecisionProbability:
    """Single probability bucket in a `DecisionAnswerView`."""

    key: str
    probability: float

    def to_dict(self) -> dict[str, Any]:
        return {"key": self.key, "probability": float(self.probability)}


@dataclass(frozen=True)
class DecisionAnswerView:
    """Normalized answer view for `DecisionBatch.answers[]` (`builtin.graphql`)."""

    key: str
    kind: str
    confidence: float
    choice: str | None = None
    score: float | None = None
    noul: float | None = None
    yes: bool | None = None
    probabilities: list[DecisionProbability] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "kind": self.kind,
            "choice": self.choice,
            "score": self.score,
            "noul": self.noul,
            "yes": self.yes,
            "confidence": float(self.confidence),
            "probabilities": [p.to_dict() for p in self.probabilities],
        }


@dataclass(frozen=True)
class AnswerCalibratedMeta:
    """Conformal prediction & routing metadata emitted by System-1 v2 providers (`RTE-047`)."""

    prediction_set: list[str] = field(default_factory=list)
    abstain: bool | None = None
    unbound: bool | None = None
    route: str | None = None
    route_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.prediction_set:
            out["predictionSet"] = list(self.prediction_set)
        if self.abstain is not None:
            out["abstain"] = self.abstain
        if self.unbound is not None:
            out["unbound"] = self.unbound
        if self.route is not None:
            out["route"] = self.route
        if self.route_reason is not None:
            out["routeReason"] = self.route_reason
        return out


def format_decision_warnings(
    question_keys: Iterable[str],
    answer_meta: Mapping[str, AnswerCalibratedMeta | Mapping[str, Any]] | None,
    *,
    truncated: bool = False,
    state_tokens_dropped: int = 0,
) -> str | None:
    """Formats GAP System-1 conformal abstention, review, and truncation warnings."""
    parts: list[str] = []
    meta_map = answer_meta or {}
    for q_key in question_keys:
        meta = meta_map.get(q_key)
        if meta is None:
            continue
        if isinstance(meta, AnswerCalibratedMeta):
            abstain = meta.abstain
            route = meta.route
        else:
            abstain = meta.get("abstain")
            route = meta.get("route")
        if abstain is True:
            parts.append(f"GAP_DECISION_ABSTAIN({q_key})")
        elif isinstance(route, str) and route.strip().lower() == "review":
            parts.append(f"GAP_DECISION_REVIEW({q_key})")
        # Intentionally never warn or gate solely on informational `unbound`.
    if truncated:
        dropped = max(0, int(state_tokens_dropped))
        parts.append(f"GAP_DECISION_TRUNCATED(dropped={dropped})")
    return "; ".join(parts) if parts else None


@dataclass(frozen=True)
class DecisionBatch:
    """Result returned by `Query.gap.decide` (strictly `outputTokens == 0`)."""

    status: str
    model: str
    router: str
    input_tokens: int
    output_tokens: int
    answers: list[DecisionAnswerView] = field(default_factory=list)
    warning: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "model": self.model,
            "router": self.router,
            "inputTokens": int(self.input_tokens),
            "outputTokens": 0,
            "answers": [a.to_dict() for a in self.answers],
            "warning": self.warning,
        }


def _entropy_confidence(probs: dict[str, float]) -> float:
    k = len(probs)
    if k <= 1:
        return 1.0
    total = sum(max(0.0, float(v)) for v in probs.values())
    if total <= 0.0:
        return 0.0
    normed = [max(0.0, float(v)) / total for v in probs.values()]
    entropy = -sum(p * math.log(p) for p in normed if p > 1e-12)
    max_entropy = math.log(k)
    if max_entropy <= 0.0:
        return 1.0
    return round(max(0.0, min(1.0, 1.0 - (entropy / max_entropy))), 4)


def _softmax_probs(logits: dict[str, float], temp: float = 1.0) -> dict[str, float]:
    if not logits:
        return {}
    t = max(temp, 1e-4)
    max_v = max(v / t for v in logits.values())
    exps = {k: math.exp((v / t) - max_v) for k, v in logits.items()}
    total = sum(exps.values()) or 1.0
    return {k: round(v / total, 4) for k, v in exps.items()}


def _tokenize_signal(text: str) -> set[str]:
    lower = text.lower()
    words = set(re.findall(r"[a-z0-9_]{2,}", lower))
    cjk = re.findall(r"[\u3040-\u30ff\u4e00-\u9fff]{1,2}", lower)
    return words | set(cjk)


def _fallback_evaluate_question(
    state_text: str, q: DecisionQuestionInput
) -> DecisionAnswerView:
    state_tokens = _tokenize_signal(state_text)
    lower_state = state_text.lower()

    if q.kind == DecisionQuestionKind.CHOICE:
        logits: dict[str, float] = {}
        for idx, c in enumerate(q.criteria):
            c_tokens = _tokenize_signal(f"{c.key} {c.description}")
            overlap = len(state_tokens & c_tokens)
            key_hit = 1.5 if c.key.lower() in lower_state else 0.0
            logits[c.key] = (overlap * 0.9) + key_hit - (idx * 1e-4)
        probs = _softmax_probs(logits, temp=0.8)
        winner = max(probs.items(), key=lambda kv: kv[1])[0]
        return DecisionAnswerView(
            key=q.key,
            kind=str(q.kind),
            choice=winner,
            confidence=_entropy_confidence(probs),
            probabilities=[DecisionProbability(k, p) for k, p in probs.items()],
        )

    if q.kind == DecisionQuestionKind.SCORE:
        if q.criteria:
            logits = {}
            for idx, c in enumerate(q.criteria):
                c_tokens = _tokenize_signal(f"{c.key} {c.description}")
                logits[c.key] = len(state_tokens & c_tokens) * 0.8 + (idx * 0.02)
            probs = _softmax_probs(logits, temp=0.9)
            n = len(q.criteria)
            if n <= 1:
                expected_norm = 0.5
            else:
                expected_norm = sum(
                    (idx / (n - 1)) * probs[c.key] for idx, c in enumerate(q.criteria)
                )
            score_1_5 = round(max(1.0, min(5.0, 1.0 + (4.0 * expected_norm))), 4)
            return DecisionAnswerView(
                key=q.key,
                kind=str(q.kind),
                score=score_1_5,
                confidence=_entropy_confidence(probs),
                probabilities=[DecisionProbability(k, p) for k, p in probs.items()],
            )
        inst_tokens = _tokenize_signal(q.instructions)
        overlap = len(state_tokens & inst_tokens)
        norm = min(1.0, 0.25 + (overlap * 0.15)) if state_tokens else 0.5
        score_1_5 = round(max(1.0, min(5.0, 1.0 + (4.0 * norm))), 4)
        buckets = {
            str(level): round(
                math.exp(-abs(level - score_1_5)), 4
            )
            for level in range(1, 6)
        }
        probs = _softmax_probs(buckets, temp=1.0)
        return DecisionAnswerView(
            key=q.key,
            kind=str(q.kind),
            score=score_1_5,
            confidence=_entropy_confidence(probs),
            probabilities=[DecisionProbability(k, p) for k, p in probs.items()],
        )

    # NOUL binary classification
    pos_words = frozenset(("true", "yes", "ok", "valid", "pass", "passed", "approved", "match", "safe"))
    neg_words = frozenset(("false", "no", "fail", "failed", "error", "deny", "denied", "invalid", "unsafe"))
    pos_hits = len(state_tokens & pos_words)
    neg_hits = len(state_tokens & neg_words)
    overlap = len(state_tokens & _tokenize_signal(q.instructions))
    margin = (pos_hits - neg_hits) * 1.1 + (0.25 * min(overlap, 3))
    probs = _softmax_probs({"yes": margin, "no": 0.0}, temp=1.0)
    p_yes = probs["yes"]
    return DecisionAnswerView(
        key=q.key,
        kind=str(q.kind),
        noul=p_yes,
        yes=p_yes >= 0.5,
        confidence=_entropy_confidence(probs),
        probabilities=[DecisionProbability("yes", p_yes), DecisionProbability("no", probs["no"])],
    )


def _resolve_s1_model_and_router(
    system1_evaluator: Any,
    batch_meta_dict: Mapping[str, Any] | None = None,
) -> tuple[str, str]:
    meta = batch_meta_dict or {}
    routing_model = meta.get("routing_model")
    meta_model = meta.get("model")
    eff_model: str | None = None
    resolver = getattr(system1_evaluator, "_resolve_effective_model", None)
    if callable(resolver):
        resolved = resolver()
        if isinstance(resolved, str) and resolved.strip():
            eff_model = resolved.strip()
    attr_model = getattr(system1_evaluator, "model", None)
    if isinstance(routing_model, str) and routing_model.strip():
        model = routing_model.strip()
    elif isinstance(meta_model, str) and meta_model.strip():
        model = meta_model.strip()
    elif eff_model:
        model = eff_model
    elif isinstance(attr_model, str) and attr_model.strip():
        model = attr_model.strip()
    else:
        model = "system1-engine"
    router = str(getattr(system1_evaluator, "router_id", None) or f"s1:{model}")
    return model, router


def evaluate_system1_decide(
    decide_input: DecideInput | dict[str, Any],
    system1_evaluator: Any = None,
) -> dict[str, Any]:
    """Evaluates non-generative `Query.gap.decide` bridging `system1.py` (`outputTokens == 0`)."""
    inp = (
        decide_input
        if isinstance(decide_input, DecideInput)
        else DecideInput.from_dict(decide_input)
    )
    state_text = (
        inp.state
        if isinstance(inp.state, str)
        else jcs_dumps(inp.state)
    )
    bounded_state = state_text[:8192]
    input_tokens = max(1, len(bounded_state) // 4)

    status = DecisionStatus.COMPLETED
    router = "baseline"
    model = "deterministic-fallback"
    warning: str | None = None
    answers: list[DecisionAnswerView] = []

    if system1_evaluator is not None:
        try:
            if hasattr(system1_evaluator, "evaluate"):
                q_spec: dict[str, dict[str, Any]] = {}
                for q in inp.questions:
                    if q.kind == DecisionQuestionKind.CHOICE:
                        q_spec[q.key] = {
                            "type": "choice",
                            "instructions": q.instructions,
                            "criteria": {c.key: c.description for c in q.criteria},
                        }
                    elif q.kind == DecisionQuestionKind.SCORE:
                        criteria_list = (
                            [c.description for c in q.criteria]
                            if q.criteria
                            else ["1", "2", "3", "4", "5"]
                        )
                        q_spec[q.key] = {
                            "type": "score",
                            "instructions": q.instructions,
                            "criteria": criteria_list,
                        }
                    else:
                        noul_spec: dict[str, Any] = {
                            "type": "noul",
                            "instructions": q.instructions,
                        }
                        if q.criteria:
                            noul_spec["criteria"] = {
                                c.key: c.description for c in q.criteria
                            }
                        q_spec[q.key] = noul_spec
                if getattr(system1_evaluator, "_supports_raise_on_remote_error", False):
                    raw_answers = system1_evaluator.evaluate(
                        bounded_state, q_spec, raise_on_remote_error=True
                    )
                else:
                    raw_answers = system1_evaluator.evaluate(bounded_state, q_spec)
                if not isinstance(raw_answers, dict):
                    raise ValueError("system1_evaluator.evaluate must return dict")
                batch_meta = getattr(system1_evaluator, "last_batch_meta", None)
                batch_meta_dict = batch_meta if isinstance(batch_meta, dict) else {}
                raw_batch_ans_meta = batch_meta_dict.get("answer_meta")
                batch_ans_meta = (
                    raw_batch_ans_meta if isinstance(raw_batch_ans_meta, dict) else {}
                )
                collected_meta: dict[str, AnswerCalibratedMeta] = {}
                for q in inp.questions:
                    ans_obj = raw_answers.get(q.key)
                    if ans_obj is None:
                        raise ValueError(
                            f"system1 evaluator omitted answer for question '{q.key}'"
                        )
                    probs_map = (
                        dict(getattr(ans_obj, "probabilities", None) or {})
                        if not isinstance(ans_obj, dict)
                        else dict(ans_obj.get("probabilities") or {})
                    )
                    conf_val = float(
                        getattr(ans_obj, "confidence", 0.0)
                        if not isinstance(ans_obj, dict)
                        else ans_obj.get("confidence", 0.0)
                    )
                    conf_clamped = round(max(0.0, min(1.0, conf_val)), 4)
                    raw_val = (
                        getattr(ans_obj, "value", None)
                        if not isinstance(ans_obj, dict)
                        else ans_obj.get("value")
                    )
                    raw_norm = (
                        getattr(ans_obj, "normalized_score", None)
                        if not isinstance(ans_obj, dict)
                        else ans_obj.get("normalized_score")
                    )
                    m_raw = batch_ans_meta.get(q.key)
                    m_dict = m_raw if isinstance(m_raw, dict) else {}
                    ans_get = (
                        ans_obj.get
                        if isinstance(ans_obj, dict)
                        else lambda name, default=None: getattr(ans_obj, name, default)
                    )
                    raw_pred = ans_get("prediction_set", m_dict.get("prediction_set", []))
                    pred_list = (
                        [str(x) for x in raw_pred if isinstance(x, str)]
                        if isinstance(raw_pred, list)
                        else []
                    )
                    raw_abstain = ans_get("abstain", m_dict.get("abstain"))
                    raw_unbound = ans_get("unbound", m_dict.get("unbound"))
                    raw_route = ans_get("route", m_dict.get("route"))
                    raw_reason = ans_get("route_reason", m_dict.get("route_reason"))
                    if (
                        pred_list
                        or isinstance(raw_abstain, bool)
                        or isinstance(raw_unbound, bool)
                        or isinstance(raw_route, str)
                        or isinstance(raw_reason, str)
                    ):
                        collected_meta[q.key] = AnswerCalibratedMeta(
                            prediction_set=pred_list,
                            abstain=raw_abstain if isinstance(raw_abstain, bool) else None,
                            unbound=raw_unbound if isinstance(raw_unbound, bool) else None,
                            route=raw_route if isinstance(raw_route, str) else None,
                            route_reason=(
                                raw_reason if isinstance(raw_reason, str) else None
                            ),
                        )
                    prob_items = [
                        DecisionProbability(str(k), round(float(v), 4))
                        for k, v in probs_map.items()
                    ]
                    if q.kind == DecisionQuestionKind.CHOICE:
                        valid_keys = {c.key for c in q.criteria}
                        chosen = str(raw_val) if raw_val is not None else ""
                        if chosen not in valid_keys:
                            chosen = (
                                max(probs_map.items(), key=lambda kv: kv[1])[0]
                                if probs_map
                                else q.criteria[0].key
                            )
                        answers.append(
                            DecisionAnswerView(
                                key=q.key,
                                kind=str(q.kind),
                                choice=chosen,
                                confidence=conf_clamped,
                                probabilities=prob_items,
                            )
                        )
                    elif q.kind == DecisionQuestionKind.SCORE:
                        if isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool):
                            score_val = round(float(raw_val), 4)
                        elif raw_norm is not None:
                            norm = max(0.0, min(1.0, float(raw_norm)))
                            score_val = round(1.0 + (4.0 * norm), 4)
                        else:
                            score_val = 3.0
                        score_prob_items = prob_items
                        if q.criteria and probs_map:
                            crit_keys = {c.key for c in q.criteria}
                            desc_to_key = {c.description: c.key for c in q.criteria}
                            desc_lower_to_key = {
                                c.description.lower(): c.key for c in q.criteria
                            }
                            crit_order = {c.key: idx for idx, c in enumerate(q.criteria)}
                            str_items = [
                                (str(k), round(float(v), 4)) for k, v in probs_map.items()
                            ]
                            if all(k in crit_keys for k, _ in str_items):
                                score_prob_items = [
                                    DecisionProbability(k, val)
                                    for k, val in sorted(
                                        str_items, key=lambda kv: crit_order[kv[0]]
                                    )
                                ]
                            elif all(k.strip() in desc_to_key for k, _ in str_items):
                                mapped = [
                                    (desc_to_key[k.strip()], val) for k, val in str_items
                                ]
                                score_prob_items = [
                                    DecisionProbability(k, val)
                                    for k, val in sorted(
                                        mapped, key=lambda kv: crit_order[kv[0]]
                                    )
                                ]
                            elif all(k.strip().lower() in desc_lower_to_key for k, _ in str_items):
                                mapped = [
                                    (desc_lower_to_key[k.strip().lower()], val)
                                    for k, val in str_items
                                ]
                                score_prob_items = [
                                    DecisionProbability(k, val)
                                    for k, val in sorted(
                                        mapped, key=lambda kv: crit_order[kv[0]]
                                    )
                                ]
                            elif all(k.isdigit() for k, _ in str_items):
                                score_prob_items = [
                                    DecisionProbability(
                                        q.criteria[int(k)].key
                                        if int(k) < len(q.criteria)
                                        else k,
                                        val,
                                    )
                                    for k, val in sorted(
                                        str_items, key=lambda kv: int(kv[0])
                                    )
                                ]
                            else:
                                score_prob_items = [
                                    DecisionProbability(
                                        q.criteria[idx].key
                                        if idx < len(q.criteria)
                                        else k,
                                        val,
                                    )
                                    for idx, (k, val) in enumerate(str_items)
                                ]
                        answers.append(
                            DecisionAnswerView(
                                key=q.key,
                                kind=str(q.kind),
                                score=score_val,
                                confidence=conf_clamped,
                                probabilities=score_prob_items,
                            )
                        )
                    else:
                        if isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool):
                            p_yes = round(max(0.0, min(1.0, float(raw_val))), 4)
                        elif "yes" in probs_map:
                            p_yes = round(max(0.0, min(1.0, float(probs_map["yes"]))), 4)
                        elif "true" in probs_map:
                            p_yes = round(max(0.0, min(1.0, float(probs_map["true"]))), 4)
                        else:
                            p_yes = 0.5
                        if not prob_items:
                            prob_items = [
                                DecisionProbability("yes", p_yes),
                                DecisionProbability("no", round(1.0 - p_yes, 4)),
                            ]
                        answers.append(
                            DecisionAnswerView(
                                key=q.key,
                                kind=str(q.kind),
                                noul=p_yes,
                                yes=p_yes >= 0.5,
                                confidence=conf_clamped,
                                probabilities=prob_items,
                            )
                        )
                meta_in_tokens = batch_meta_dict.get("input_tokens")
                if type(meta_in_tokens) is int and meta_in_tokens > 0:
                    input_tokens = meta_in_tokens
                model, router = _resolve_s1_model_and_router(
                    system1_evaluator, batch_meta_dict
                )
                warning = format_decision_warnings(
                    [q.key for q in inp.questions],
                    collected_meta,
                    truncated=bool(batch_meta_dict.get("truncated", False)),
                    state_tokens_dropped=int(
                        batch_meta_dict.get("state_tokens_dropped", 0) or 0
                    ),
                )
                return DecisionBatch(
                    status=str(status),
                    model=model,
                    router=router,
                    input_tokens=input_tokens,
                    output_tokens=0,
                    answers=answers,
                    warning=warning,
                ).to_dict()
            if callable(system1_evaluator):
                custom_res = system1_evaluator(inp)
                if isinstance(custom_res, DecisionBatch):
                    return custom_res.to_dict()
                if isinstance(custom_res, dict) and "answers" in custom_res:
                    out_copy = copy.deepcopy(custom_res)
                    out_copy["outputTokens"] = 0
                    return out_copy
        except Exception as exc:
            err_model, err_router = _resolve_s1_model_and_router(system1_evaluator, None)
            return DecisionBatch(
                status=str(DecisionStatus.DEGRADED),
                model=err_model,
                router=err_router,
                input_tokens=0,
                output_tokens=0,
                answers=[],
                warning=f"system1 evaluator degraded: {clamp_error_message(str(exc), 180)}",
            ).to_dict()

    if not answers:
        answers = [_fallback_evaluate_question(bounded_state, q) for q in inp.questions]

    return DecisionBatch(
        status=str(status),
        model=model,
        router=router,
        input_tokens=input_tokens,
        output_tokens=0,
        answers=answers,
        warning=warning,
    ).to_dict()


def normalize_a2a_method(method: str) -> str:
    """Normalizes canonical A2A v1.0 PascalCase or v0.2/v0.3 legacy method names."""
    if not isinstance(method, str) or not method.strip():
        raise NgcError("INVALID_ARGUMENT", "A2A JSON-RPC method must be non-empty string")
    raw = method.strip()
    if raw in A2A_CANONICAL_METHODS:
        return raw
    if raw in A2A_METHOD_ALIASES:
        return A2A_METHOD_ALIASES[raw]
    raise NgcError("UNIMPLEMENTED", f"Unknown A2A method {raw!r}")


@dataclass(frozen=True)
class TraceExtension:
    """A2A v1.0 trace loop-detection & hop-limit extension (`INV-20`, `CMP-022`)."""

    trace_path: list[str] = field(default_factory=list)
    hop_count: int = 0
    max_hops: int = DEFAULT_MAX_HOPS

    def __post_init__(self) -> None:
        if type(self.hop_count) is not int or self.hop_count < 0:
            raise NgcError("INVALID_ARGUMENT", "TraceExtension.hopCount must be >= 0 int")
        if type(self.max_hops) is not int or self.max_hops < 1:
            raise NgcError("INVALID_ARGUMENT", "TraceExtension.maxHops must be >= 1 int")
        norm_path: list[str] = []
        seen: set[str] = set()
        for raw_entry in self.trace_path:
            if not isinstance(raw_entry, str) or not raw_entry.strip():
                raise NgcError(
                    "INVALID_ARGUMENT",
                    "TraceExtension.tracePath entries must be non-empty strings",
                )
            norm = raw_entry.strip().lower()
            if norm in seen:
                raise NgcError(
                    "FAILED_PRECONDITION",
                    f"GAP_LOOP_DETECTED: duplicate peer `{norm}` in tracePath",
                    details={"gap_code": "GAP_LOOP_DETECTED", "node_id": norm},
                )
            seen.add(norm)
            norm_path.append(norm)
        object.__setattr__(self, "trace_path", norm_path)
        if len(norm_path) > self.max_hops or self.hop_count > self.max_hops:
            raise NgcError(
                "FAILED_PRECONDITION",
                f"GAP_LOOP_DETECTED: hopCount {self.hop_count} / path {len(norm_path)} exceeds maxHops {self.max_hops}",
                details={"gap_code": "GAP_LOOP_DETECTED", "subcode": "GAP_HOP_LIMIT"},
            )
        if self.hop_count < len(norm_path):
            raise NgcError(
                "INVALID_ARGUMENT",
                f"TraceExtension.hopCount ({self.hop_count}) cannot be less than len(tracePath) ({len(norm_path)})",
            )

    @property
    def tracePath(self) -> list[str]:
        return list(self.trace_path)

    @property
    def hopCount(self) -> int:
        return self.hop_count

    @property
    def maxHops(self) -> int:
        return self.max_hops

    @classmethod
    def from_dict(
        cls, raw: dict[str, Any] | None, *, max_hops: int = DEFAULT_MAX_HOPS
    ) -> TraceExtension:
        if raw is None:
            return cls(trace_path=[], hop_count=0, max_hops=max_hops)
        if not isinstance(raw, dict):
            raise NgcError("INVALID_ARGUMENT", "TraceExtension must be a JSON object")
        raw_path = raw.get("tracePath", raw.get("path", []))
        if not isinstance(raw_path, list) or not all(isinstance(p, str) for p in raw_path):
            raise NgcError("INVALID_ARGUMENT", "TraceExtension.tracePath must be list[str]")
        raw_hop = raw.get("hopCount", raw.get("hop", 0))
        if type(raw_hop) is not int:
            raise NgcError("INVALID_ARGUMENT", "TraceExtension.hopCount must be int")
        eff_max = raw.get("maxHops", max_hops)
        if type(eff_max) is not int or eff_max < 1:
            raise NgcError("INVALID_ARGUMENT", "TraceExtension.maxHops must be positive int")
        return cls(trace_path=list(raw_path), hop_count=raw_hop, max_hops=eff_max)

    def advance(self, node_id: str, *, max_hops: int | None = None) -> TraceExtension:
        """Checks for cycles/hop overflow on normalized `node_id` and returns advanced `TraceExtension`."""
        if not isinstance(node_id, str) or not node_id.strip():
            raise NgcError("INVALID_ARGUMENT", "node_id must be non-empty")
        clean_node = node_id.strip().lower()
        eff_max = self.max_hops if max_hops is None else max_hops
        if type(eff_max) is not int or eff_max < 1:
            raise NgcError("INVALID_ARGUMENT", "maxHops must be a positive int")
        if clean_node in self.trace_path:
            raise NgcError(
                "FAILED_PRECONDITION",
                f"GAP_LOOP_DETECTED: A2A peer loop detected at node `{clean_node}`",
                details={"gap_code": "GAP_LOOP_DETECTED", "node_id": clean_node},
            )
        next_hop = self.hop_count + 1
        if next_hop > eff_max:
            raise NgcError(
                "FAILED_PRECONDITION",
                f"GAP_LOOP_DETECTED: A2A hopCount {next_hop} exceeds maxHops {eff_max}",
                details={"gap_code": "GAP_LOOP_DETECTED", "subcode": "GAP_HOP_LIMIT"},
            )
        return TraceExtension(
            trace_path=[*self.trace_path, clean_node],
            hop_count=next_hop,
            max_hops=eff_max,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "tracePath": list(self.trace_path),
            "hopCount": self.hop_count,
            "maxHops": self.max_hops,
        }


_A2A_ALL_STATES = (
    A2A_TERMINAL_STATES
    | A2A_INTERRUPTED_STATES
    | frozenset(("TASK_STATE_SUBMITTED", "TASK_STATE_WORKING"))
)


@dataclass
class A2aTaskRecord:
    """In-memory A2A v1.0 Task lifecycle state machine (`CMP-021`)."""

    id: str
    context_id: str
    tenant_id: str = ""
    state: str = "TASK_STATE_SUBMITTED"
    status_message: dict[str, Any] | None = None
    timestamp: str = ""
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    history: list[dict[str, Any]] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    trace: TraceExtension | None = None

    def __post_init__(self) -> None:
        if self.state not in _A2A_ALL_STATES:
            raise NgcError("INVALID_ARGUMENT", f"Invalid A2A TaskState: {self.state!r}")
        if not self.timestamp:
            self.timestamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    @property
    def is_terminal(self) -> bool:
        return self.state in A2A_TERMINAL_STATES

    @property
    def is_interrupted(self) -> bool:
        return self.state in A2A_INTERRUPTED_STATES

    def transition(
        self,
        new_state: str,
        *,
        status_message: dict[str, Any] | None = None,
        artifacts: list[dict[str, Any]] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> A2aTaskRecord:
        if new_state not in _A2A_ALL_STATES:
            raise NgcError("INVALID_ARGUMENT", f"Invalid target A2A TaskState: {new_state!r}")
        if self.is_terminal and new_state != self.state:
            raise NgcError(
                "FAILED_PRECONDITION",
                f"Cannot transition terminal A2A task from {self.state} to {new_state}",
            )
        self.state = new_state
        self.timestamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        if status_message is not None:
            self.status_message = copy.deepcopy(status_message)
        if artifacts:
            self.artifacts.extend(copy.deepcopy(artifacts))
        if metadata:
            self.metadata.update(copy.deepcopy(metadata))
        return self

    def cancel(self) -> A2aTaskRecord:
        if self.state == "TASK_STATE_CANCELED":
            return self
        if self.is_terminal:
            raise NgcError(
                "FAILED_PRECONDITION",
                f"Cannot cancel A2A task already in terminal state {self.state}",
            )
        return self.transition("TASK_STATE_CANCELED")

    def to_dict(self) -> dict[str, Any]:
        status_obj: dict[str, Any] = {"state": self.state, "timestamp": self.timestamp}
        if self.status_message is not None:
            status_obj["message"] = copy.deepcopy(self.status_message)
        out: dict[str, Any] = {
            "id": self.id,
            "contextId": self.context_id,
            "status": status_obj,
        }
        if self.artifacts:
            out["artifacts"] = copy.deepcopy(self.artifacts)
        if self.history:
            out["history"] = copy.deepcopy(self.history)
        meta = copy.deepcopy(self.metadata)
        if self.trace is not None and GAP_TRACE_EXT_URI not in meta:
            meta[GAP_TRACE_EXT_URI] = self.trace.to_dict()
        if meta:
            out["metadata"] = meta
        return out

    def to_stream_events(self) -> list[dict[str, Any]]:
        task_snap = self.to_dict()
        events: list[dict[str, Any]] = [{"task": task_snap}]
        for idx, art in enumerate(self.artifacts):
            events.append(
                {
                    "artifactUpdate": {
                        "taskId": self.id,
                        "contextId": self.context_id,
                        "artifact": copy.deepcopy(art),
                        "lastChunk": idx == len(self.artifacts) - 1,
                    }
                }
            )
        events.append(
            {
                "statusUpdate": {
                    "taskId": self.id,
                    "contextId": self.context_id,
                    "status": copy.deepcopy(task_snap["status"]),
                }
            }
        )
        return events


def extract_a2a_message_mode(message: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Extracts dual-mode A2A payload (`gapql` vs `text`) from `message.parts[]` (`CMP-021`/`CMP-029`)."""
    if not isinstance(message, dict):
        raise NgcError("INVALID_ARGUMENT", "A2A message must be a JSON object")
    parts = message.get("parts")
    if not isinstance(parts, list) or not parts:
        raise NgcError("INVALID_ARGUMENT", "A2A message.parts must be a non-empty list")

    text_chunks: list[str] = []
    for part in parts:
        if not isinstance(part, dict):
            raise NgcError("INVALID_ARGUMENT", "A2A part must be a JSON object")
        data = part.get("data")
        if isinstance(data, dict) and isinstance(data.get("gapql"), str) and data["gapql"].strip():
            raw_vars = data.get("variables")
            if raw_vars is not None and not isinstance(raw_vars, dict):
                raise NgcError("INVALID_ARGUMENT", "A2A gapql variables must be a JSON object")
            return (
                "gapql",
                {
                    "gapql": data["gapql"],
                    "variables": dict(raw_vars) if raw_vars is not None else None,
                },
            )
        text = part.get("text")
        if isinstance(text, str) and text.strip():
            text_chunks.append(text.strip())

    if text_chunks:
        return "text", {"text": "\n".join(text_chunks)}
    raise NgcError(
        "INVALID_ARGUMENT",
        "A2A message.parts must contain a `{data: {gapql, variables?}}` or `{text}` part",
    )


async def dispatch_a2a_message(
    params: dict[str, Any],
    *,
    connector_id: str = "infitrans",
    max_hops: int = DEFAULT_MAX_HOPS,
    gapql_handler: Callable[..., Any] | None = None,
    text_handler: Callable[..., Any] | None = None,
    tenant_id: str = "",
) -> dict[str, Any]:
    """Dispatches A2A `SendMessage` (`{ data: { gapql, variables } }` vs `{ text }`) with trace propagation."""
    if not isinstance(params, dict) or not isinstance(params.get("message"), dict):
        raise NgcError("INVALID_ARGUMENT", "A2A SendMessage requires params.message object")
    message = params["message"]
    msg_meta = message.get("metadata") if isinstance(message.get("metadata"), dict) else {}
    top_meta = params.get("metadata") if isinstance(params.get("metadata"), dict) else {}
    raw_trace = (
        msg_meta.get(GAP_TRACE_EXT_URI)
        or top_meta.get(GAP_TRACE_EXT_URI)
        or params.get("trace")
    )
    trace = TraceExtension.from_dict(raw_trace, max_hops=max_hops).advance(
        connector_id, max_hops=max_hops
    )
    mode, payload = extract_a2a_message_mode(message)
    ctx_id = str(message.get("contextId") or f"ctx-{int(time.time() * 1000)}")
    task_id = str(message.get("taskId") or f"task-{int(time.time() * 1000)}")

    if mode == "gapql":
        if gapql_handler is not None:
            res = gapql_handler(
                payload["gapql"],
                payload.get("variables"),
                trace=trace,
                context_id=ctx_id,
                task_id=task_id,
                tenant_id=tenant_id,
            )
            if inspect.isawaitable(res):
                res = await res
            return {
                "mode": "gapql",
                "trace": trace.to_dict(),
                "result": res,
            }
        return A2aTaskRecord(
            id=task_id,
            context_id=ctx_id,
            tenant_id=tenant_id,
            state="TASK_STATE_COMPLETED",
            artifacts=[
                {
                    "artifactId": f"{task_id}-gapql",
                    "parts": [{"data": payload}],
                }
            ],
            history=[copy.deepcopy(message)],
            trace=trace,
        ).to_dict()

    if text_handler is not None:
        res = text_handler(
            payload["text"],
            trace=trace,
            context_id=ctx_id,
            task_id=task_id,
            tenant_id=tenant_id,
        )
        if inspect.isawaitable(res):
            res = await res
        return {
            "mode": "text",
            "trace": trace.to_dict(),
            "result": res,
        }

    return A2aTaskRecord(
        id=task_id,
        context_id=ctx_id,
        tenant_id=tenant_id,
        state="TASK_STATE_COMPLETED",
        status_message={
            "messageId": f"agent-{task_id}",
            "role": "ROLE_AGENT",
            "parts": [{"text": payload["text"]}],
        },
        history=[copy.deepcopy(message)],
        trace=trace,
    ).to_dict()


# ---------------------------------------------------------------------------
# GraphQL Anti-Harvesting (`GQL-063`/`064`), Persisted Ops, Columnar (`GQL-073`)
# ---------------------------------------------------------------------------

_INTROSPECTION_FIELD_RE = re.compile(r"\b(__schema|__type)\b")
_DID_YOU_MEAN_SUFFIX_RE = re.compile(r"\s*Did you mean\b.*?(?:\?|$)", re.IGNORECASE)


def _strip_graphql_comments_and_strings(doc: str) -> str:
    """Strips comments and string literals before scanning for introspection meta-fields."""
    out: list[str] = []
    i = 0
    n = len(doc)
    while i < n:
        ch = doc[i]
        if ch == "#":
            while i < n and doc[i] not in ("\r", "\n"):
                i += 1
            out.append(" ")
            continue
        if doc.startswith('"""', i):
            end = doc.find('"""', i + 3)
            i = n if end == -1 else end + 3
            out.append(" ")
            continue
        if ch == '"':
            i += 1
            while i < n:
                if doc[i] == "\\":
                    i += 2
                elif doc[i] == '"':
                    i += 1
                    break
                else:
                    i += 1
            out.append(" ")
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def validate_graphql_payload(
    raw_payload: Any,
    *,
    allow_introspection: bool = False,
    caller_scopes: Iterable[str] = (),
    is_prod: bool = True,
    allow_field_suggestions: bool | None = None,
) -> dict[str, Any]:
    """Validates POST `/graphql` payloads against batching & introspection (`GQL-063`/`064`)."""
    del is_prod, allow_field_suggestions
    if isinstance(raw_payload, (str, bytes, bytearray)):
        try:
            parsed = json.loads(
                raw_payload.decode("utf-8")
                if isinstance(raw_payload, (bytes, bytearray))
                else raw_payload
            )
        except Exception as exc:
            raise NgcError(
                "INVALID_ARGUMENT",
                f"Invalid JSON GraphQL request: {exc}",
                details={"gap_code": "GAP_VALIDATION_ERROR", "http_status": 422},
            ) from exc
    else:
        parsed = raw_payload

    if isinstance(parsed, list):
        raise NgcError(
            "INVALID_ARGUMENT",
            "GraphQL JSON array batching is disabled (GQL-064)",
            details={"gap_code": "GAP_VALIDATION_ERROR", "http_status": 422},
        )
    if not isinstance(parsed, dict):
        raise NgcError(
            "INVALID_ARGUMENT",
            "GraphQL payload must be a JSON object",
            details={"gap_code": "GAP_VALIDATION_ERROR", "http_status": 422},
        )

    query = parsed.get("query")
    if query is not None:
        if not isinstance(query, str):
            raise NgcError(
                "INVALID_ARGUMENT",
                "GraphQL query field must be a string",
                details={"gap_code": "GAP_VALIDATION_ERROR", "http_status": 422},
            )
        scopes = {str(s) for s in caller_scopes}
        if not allow_introspection and "admin:schema" not in scopes:
            stripped = _strip_graphql_comments_and_strings(query)
            if _INTROSPECTION_FIELD_RE.search(stripped):
                raise NgcError(
                    "PERMISSION_DENIED",
                    "GraphQL introspection (__schema/__type) requires admin:schema scope (GQL-064)",
                    details={"gap_code": "GAP_FORBIDDEN", "http_status": 403},
                )

    return parsed


def sanitize_graphql_error(
    err_entry: dict[str, Any],
    *,
    is_prod: bool = True,
    allow_field_suggestions: bool = False,
    redactor: GapRedactor | None = None,
) -> dict[str, Any]:
    """Strips schema-oracle `Did you mean` hints (`GQL-063`) and redacts secrets from errors."""
    active_redactor = redactor or _DEFAULT_REDACTOR
    out = copy.deepcopy(err_entry) if isinstance(err_entry, dict) else {"message": str(err_entry)}
    msg = str(out.get("message", ""))
    if is_prod and not allow_field_suggestions:
        msg = _DID_YOU_MEAN_SUFFIX_RE.sub("", msg).strip()
        ext = out.get("extensions")
        if isinstance(ext, dict):
            sugg = ext.get("suggestion")
            if isinstance(sugg, dict):
                for key in ("didYouMean", "template", "alternative"):
                    sugg.pop(key, None)
                if not sugg:
                    ext.pop("suggestion", None)
    out["message"] = active_redactor.redact_error_message(msg)
    return out


class PersistedQueryRegistry:
    """Thread-safe bounded SHA-256 GraphQL persisted operation registry (`GQL-061`)."""

    def __init__(self, max_entries: int = 10_000) -> None:
        if type(max_entries) is not int or max_entries < 1:
            raise ValueError("max_entries must be a positive integer")
        self._max_entries = max_entries
        self._lock = threading.Lock()
        self._pinned_by_hash: dict[str, str] = {}
        self._pinned_by_name: dict[str, str] = {}
        self._by_hash: OrderedDict[str, str] = OrderedDict()
        self._by_name: dict[str, str] = {}

    def register(
        self, document: str, name: str | None = None, *, pinned: bool = False
    ) -> str:
        if not isinstance(document, str) or not document.strip():
            raise NgcError("INVALID_ARGUMENT", "Persisted query document must be non-empty")
        digest = compute_persisted_sha256(document)
        with self._lock:
            if pinned or digest in self._pinned_by_hash:
                self._pinned_by_hash[digest] = document
                if name:
                    self._pinned_by_name[name] = digest
                self._by_hash.pop(digest, None)
                stale_dyn = [n for n, h in self._by_name.items() if h == digest]
                for n in stale_dyn:
                    self._by_name.pop(n, None)
                return digest

            self._by_hash[digest] = document
            self._by_hash.move_to_end(digest)
            if name:
                self._by_name[name] = digest
            while len(self._by_hash) > self._max_entries:
                evicted_hash, _ = self._by_hash.popitem(last=False)
                stale_names = [n for n, h in self._by_name.items() if h == evicted_hash]
                for n in stale_names:
                    self._by_name.pop(n, None)
        return digest

    def get(self, sha256_or_name: str) -> str | None:
        if not isinstance(sha256_or_name, str) or not sha256_or_name:
            return None
        with self._lock:
            pinned_hash = self._pinned_by_name.get(sha256_or_name, sha256_or_name.lower())
            pinned_doc = self._pinned_by_hash.get(pinned_hash)
            if pinned_doc is not None:
                return pinned_doc
            h = self._by_name.get(sha256_or_name, sha256_or_name.lower())
            doc = self._by_hash.get(h)
            if doc is not None:
                self._by_hash.move_to_end(h)
            return doc

    def resolve_or_register(
        self, query: str | None, extensions: dict[str, Any] | None
    ) -> str:
        pq = (
            extensions.get("persistedQuery")
            if isinstance(extensions, dict)
            else None
        )
        if pq is None:
            if isinstance(query, str) and query.strip():
                return query
            raise NgcError("INVALID_ARGUMENT", "GraphQL query or persistedQuery is required")
        if not isinstance(pq, dict):
            raise NgcError("INVALID_ARGUMENT", "extensions.persistedQuery must be an object")
        version = pq.get("version")
        sha256_hash = pq.get("sha256Hash")
        if version != 1 or not isinstance(sha256_hash, str) or not re.fullmatch(
            r"[0-9a-fA-F]{64}", sha256_hash
        ):
            raise NgcError(
                "INVALID_ARGUMENT",
                "extensions.persistedQuery must specify version=1 and 64-hex sha256Hash",
            )
        norm_hash = sha256_hash.lower()
        if isinstance(query, str) and query.strip():
            actual = compute_persisted_sha256(query)
            if not hmac.compare_digest(actual, norm_hash):
                raise NgcError(
                    "INVALID_ARGUMENT",
                    "APQ sha256Hash does not match supplied GraphQL document",
                )
            self.register(query)
            return query
        doc = self.get(norm_hash)
        if doc is None:
            raise NgcError(
                "NOT_FOUND",
                "PersistedQueryNotFound",
                details={"gap_code": "GAP_PERSISTED_OPERATION_NOT_FOUND"},
            )
        return doc


def encode_columnar(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Losslessly encodes homogeneous JSON objects into `{"columns":[...],"rows":[...]}` (`GQL-073`)."""
    if not isinstance(rows, list):
        raise NgcError("INVALID_ARGUMENT", "encode_columnar expects a list of dict rows")
    if not rows:
        return {"columns": [], "rows": []}
    first = rows[0]
    if not isinstance(first, dict):
        raise NgcError("INVALID_ARGUMENT", "columnar encoding requires dict items (index 0)")
    columns = sorted(str(k) for k in first)
    col_set = set(columns)
    table_rows: list[list[Any]] = []
    for idx, item in enumerate(rows):
        if not isinstance(item, dict):
            raise NgcError("INVALID_ARGUMENT", f"columnar encoding requires dict items (index {idx})")
        item_keys = {str(k) for k in item}
        if item_keys != col_set:
            raise NgcError(
                "INVALID_ARGUMENT",
                f"columnar encoding requires identical key sets across objects (mismatch at index {idx})",
            )
        table_rows.append([copy.deepcopy(item[col]) for col in columns])
    return {"columns": columns, "rows": table_rows}


def decode_columnar(table: dict[str, Any]) -> list[dict[str, Any]]:
    """Losslessly decodes a `@format(as: COLUMNAR)` table back into row dicts (`GQL-073`)."""
    if not isinstance(table, dict):
        raise NgcError("INVALID_ARGUMENT", "decode_columnar expects a dict table")
    columns = table.get("columns")
    rows = table.get("rows")
    if not isinstance(columns, list) or not all(isinstance(c, str) for c in columns):
        raise NgcError("INVALID_ARGUMENT", "columnar table.columns must be list[str]")
    if len(set(columns)) != len(columns):
        raise NgcError("INVALID_ARGUMENT", "duplicate column name in columnar table")
    if not isinstance(rows, list):
        raise NgcError("INVALID_ARGUMENT", "columnar table.rows must be list[list]")
    width = len(columns)
    out: list[dict[str, Any]] = []
    for idx, row in enumerate(rows):
        if not isinstance(row, list) or len(row) != width:
            raise NgcError(
                "INVALID_ARGUMENT",
                f"columnar row {idx} width mismatch: expected {width}",
            )
        out.append({col: copy.deepcopy(cell) for col, cell in zip(columns, row, strict=True)})
    return out


# ---------------------------------------------------------------------------
# GAP v1.3.0 Extensions (`M16`): Transport Origins, EndpointUri,
# Spoofed Origin Guard, Cedar ResponseCache & Cluster Quota Scaling
# ---------------------------------------------------------------------------


class TransportOrigin(StrEnum):
    """Authenticated transport channel on which a GAP request arrived (`OPS-056`, `FED-020`)."""

    IN_PROCESS = "in_process"
    LOCAL_UNIX_SOCKET = "local_unix_socket"
    LOCAL_NAMED_PIPE = "local_named_pipe"
    LOCAL_STDIO = "local_stdio"
    LOCAL_EXEC = "local_exec"
    SSH_TUNNEL = "ssh_tunnel"
    OFFLINE_LAN_PQC = "offline_lan_pqc"
    HTTP_SERVER = "http_server"
    GRPC_SERVER = "grpc_server"

    def is_local_ipc(self) -> bool:
        return self in (
            TransportOrigin.IN_PROCESS,
            TransportOrigin.LOCAL_UNIX_SOCKET,
            TransportOrigin.LOCAL_NAMED_PIPE,
            TransportOrigin.LOCAL_STDIO,
            TransportOrigin.LOCAL_EXEC,
        )

    def is_offline_lan(self) -> bool:
        return self == TransportOrigin.OFFLINE_LAN_PQC

    def is_http_or_grpc(self) -> bool:
        return self in (TransportOrigin.HTTP_SERVER, TransportOrigin.GRPC_SERVER)


class EndpointScheme(StrEnum):
    """Supported canonical transport schemes for `EndpointUri` (`OPS-052`)."""

    EXEC = "exec"
    STDIO = "stdio"
    UNIX = "unix"
    NPIPE = "npipe"
    SSH = "ssh"
    LAN_PQC = "lan+pqc"
    HTTPS = "https"
    H3 = "h3"
    GRPC = "grpc"

    def default_transport_origin(self) -> TransportOrigin:
        return _SCHEME_TO_ORIGIN[self]

    def default_port(self) -> int | None:
        return _SCHEME_DEFAULT_PORT[self]


_SCHEME_TO_ORIGIN: dict[EndpointScheme, TransportOrigin] = {
    EndpointScheme.EXEC: TransportOrigin.LOCAL_EXEC,
    EndpointScheme.STDIO: TransportOrigin.LOCAL_STDIO,
    EndpointScheme.UNIX: TransportOrigin.LOCAL_UNIX_SOCKET,
    EndpointScheme.NPIPE: TransportOrigin.LOCAL_NAMED_PIPE,
    EndpointScheme.SSH: TransportOrigin.SSH_TUNNEL,
    EndpointScheme.LAN_PQC: TransportOrigin.OFFLINE_LAN_PQC,
    EndpointScheme.HTTPS: TransportOrigin.HTTP_SERVER,
    EndpointScheme.H3: TransportOrigin.HTTP_SERVER,
    EndpointScheme.GRPC: TransportOrigin.GRPC_SERVER,
}

_SCHEME_DEFAULT_PORT: dict[EndpointScheme, int | None] = {
    EndpointScheme.EXEC: None,
    EndpointScheme.STDIO: None,
    EndpointScheme.UNIX: None,
    EndpointScheme.NPIPE: None,
    EndpointScheme.SSH: 22,
    EndpointScheme.LAN_PQC: 9444,
    EndpointScheme.HTTPS: 443,
    EndpointScheme.H3: 443,
    EndpointScheme.GRPC: 443,
}

_URI_FORBIDDEN_BYTES: frozenset[str] = frozenset(
    ";|&$`<>(){}*?!~'\"\\#"
)
_URI_FORBIDDEN_PERCENT_SEQS: tuple[str, ...] = (
    "%00",
    "%0a",
    "%0d",
    "%2e",
    "%2f",
    "%5c",
)
_LOCAL_IDENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_HOST_CHARS_RE = re.compile(r"^[A-Za-z0-9.-]{1,253}$")


class EndpointUriError(ValueError):
    """Validation failure from `parse_endpoint_uri` (`OPS-052`, `INV-15`, `TM-08`).

    Intentionally never echoes raw input URI text so embedded secrets cannot leak into logs.
    """

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"invalid endpoint URI: {reason}")


@dataclass(frozen=True)
class EndpointUri:
    """Validated, injection-safe and traversal-free endpoint URI (`OPS-052`)."""

    scheme: EndpointScheme
    user: str | None = None
    host: str | None = None
    port: int | None = None
    path: str | None = None
    canonical: str = ""

    def default_transport_origin(self) -> TransportOrigin:
        return self.scheme.default_transport_origin()

    def __str__(self) -> str:
        return self.canonical


def _validate_common_uri_safety(raw: str) -> None:
    if not isinstance(raw, str) or not raw:
        raise EndpointUriError("endpoint URI must not be empty")
    for ch in raw:
        code = ord(ch)
        if code <= 0x20 or code == 0x7F or ch.isspace() or ch in _URI_FORBIDDEN_BYTES:
            raise EndpointUriError(
                "contains whitespace, control characters, or forbidden shell metacharacters"
            )
    if any(seg == ".." for seg in raw.split("/")):
        raise EndpointUriError("path traversal `..` is forbidden")
    low = raw.lower()
    for encoded in _URI_FORBIDDEN_PERCENT_SEQS:
        if encoded in low:
            raise EndpointUriError(
                "percent-encoded traversal or control sequence is forbidden"
            )


def _reject_percent_encoding(part: str) -> None:
    if "%" in part:
        raise EndpointUriError("percent-encoding is forbidden in local/ssh endpoint URIs")


def _parse_nonzero_port(raw: str) -> int:
    if not raw or not raw.isascii() or not raw.isdigit():
        raise EndpointUriError("invalid numeric port")
    port = int(raw)
    if not (1 <= port <= 65535):
        raise EndpointUriError("port out of range 1..=65535")
    return port


def _validate_uri_host(raw: str) -> str:
    if (
        not raw
        or len(raw) > 253
        or raw == "."
        or raw.startswith("-")
        or raw.startswith(".")
        or ".." in raw
        or not _HOST_CHARS_RE.fullmatch(raw)
    ):
        raise EndpointUriError(
            "host must be a valid hostname or IPv4 literal without leading `-`"
        )
    return raw.lower()


def _parse_authority_host_port(authority: str) -> tuple[str, int | None]:
    if not authority:
        raise EndpointUriError("missing host in URI authority")
    if authority.startswith("["):
        if "]" not in authority:
            raise EndpointUriError("unclosed bracketed IPv6 host")
        ipv6_inner, tail = authority[1:].split("]", 1)
        if "%" in ipv6_inner:
            raise EndpointUriError("IPv6 zone identifiers are forbidden in endpoint URI")
        try:
            ipaddress.IPv6Address(ipv6_inner)
        except ValueError as exc:
            raise EndpointUriError("invalid bracketed IPv6 address") from exc
        if not tail:
            port_val = None
        elif tail.startswith(":"):
            port_val = _parse_nonzero_port(tail[1:])
        else:
            raise EndpointUriError("unexpected trailing authority characters")
        return f"[{ipv6_inner}]", port_val
    if ":" in authority:
        host_raw, port_raw = authority.rsplit(":", 1)
        if ":" in host_raw:
            raise EndpointUriError("unbracketed IPv6 literal must be wrapped in `[...]`")
        return _validate_uri_host(host_raw), _parse_nonzero_port(port_raw)
    return _validate_uri_host(authority), None


def _parse_unix_endpoint(rest: str) -> EndpointUri:
    _reject_percent_encoding(rest)
    if "@" in rest:
        raise EndpointUriError("userinfo is forbidden in unix:// URI")
    if not rest.startswith("/") or len(rest) < 2 or rest.endswith("/"):
        raise EndpointUriError(
            "unix:// URI requires an absolute non-directory socket path (`unix:///path/to.sock`)"
        )
    if "//" in rest:
        raise EndpointUriError("unix:// socket path must be normalized without empty `//` segments")
    if any(seg == "" or seg == "." or seg.startswith("-") for seg in rest.split("/")[1:]):
        raise EndpointUriError("unix:// socket path contains invalid `.` or leading-`-` segment")
    return EndpointUri(
        scheme=EndpointScheme.UNIX,
        path=rest,
        canonical=f"unix://{rest}",
    )


def _parse_npipe_endpoint(rest: str) -> EndpointUri:
    _reject_percent_encoding(rest)
    if "@" in rest:
        raise EndpointUriError("userinfo is forbidden in npipe:// URI")
    name = rest
    for prefix in ("//./pipe/", "./pipe/", "/pipe/", "pipe/"):
        if rest.startswith(prefix):
            name = rest[len(prefix) :]
            break
    else:
        name = rest.lstrip("/")
    if (
        not name
        or len(name) > 128
        or name.startswith("-")
        or name == "."
        or "/" in name
        or not _LOCAL_IDENT_RE.fullmatch(name)
    ):
        raise EndpointUriError(
            "npipe:// URI requires a valid pipe identifier (`npipe://./pipe/<name>`)"
        )
    return EndpointUri(
        scheme=EndpointScheme.NPIPE,
        path=f"/pipe/{name}",
        canonical=f"npipe://./pipe/{name}",
    )


def _parse_exec_or_stdio_endpoint(scheme: EndpointScheme, rest: str) -> EndpointUri:
    _reject_percent_encoding(rest)
    if "@" in rest:
        raise EndpointUriError("userinfo is forbidden in exec:///stdio:// URI")
    if rest.startswith("/"):
        if len(rest) < 2 or rest.endswith("/") or "//" in rest:
            raise EndpointUriError("executable path must be normalized and non-empty")
        if any(seg == "" or seg == "." or seg.startswith("-") for seg in rest.split("/")[1:]):
            raise EndpointUriError(
                "executable path contains invalid `.` or leading-`-` segment"
            )
        return EndpointUri(
            scheme=scheme,
            path=rest,
            canonical=f"{scheme.value}://{rest}",
        )

    if "/" in rest:
        target, raw_path = rest.split("/", 1)
        path_opt: str | None = f"/{raw_path}"
    else:
        target, path_opt = rest, None
    if (
        not target
        or target == "."
        or target.startswith("-")
        or not _LOCAL_IDENT_RE.fullmatch(target)
    ):
        raise EndpointUriError("invalid exec/stdio target identifier")
    if path_opt is not None and (
        path_opt == "/"
        or "//" in path_opt
        or any(seg == "." or seg.startswith("-") for seg in path_opt.split("/")[1:])
    ):
        raise EndpointUriError("invalid exec/stdio subpath")
    canonical = f"{scheme.value}://{target}{path_opt or ''}"
    return EndpointUri(
        scheme=scheme,
        host=target,
        path=path_opt,
        canonical=canonical,
    )


def _parse_ssh_endpoint(rest: str) -> EndpointUri:
    _reject_percent_encoding(rest)
    if "/" in rest:
        authority, raw_path = rest.split("/", 1)
        path_opt: str | None = f"/{raw_path}"
    else:
        authority, path_opt = rest, None

    if "@" in authority:
        user_part, host_port = authority.split("@", 1)
        if "@" in host_port:
            raise EndpointUriError("multiple `@` in ssh:// authority")
        if ":" in user_part:
            raise EndpointUriError("embedded ssh password (`user:pass@`) is forbidden (INV-15)")
        if (
            not user_part
            or len(user_part) > 64
            or user_part.startswith("-")
            or not _LOCAL_IDENT_RE.fullmatch(user_part)
        ):
            raise EndpointUriError("invalid ssh username")
        user_opt: str | None = user_part
    else:
        user_opt, host_port = None, authority

    host, port = _parse_authority_host_port(host_port)
    if path_opt is not None and (
        "//" in path_opt
        or any(seg == "." or seg.startswith("-") for seg in path_opt.split("/")[1:])
    ):
        raise EndpointUriError("ssh:// path contains invalid `.` or leading-`-` segment")
    auth = f"{user_opt}@{host}" if user_opt is not None else host
    auth_port = f"{auth}:{port}" if port is not None else auth
    canonical = f"ssh://{auth_port}{path_opt or ''}"
    return EndpointUri(
        scheme=EndpointScheme.SSH,
        user=user_opt,
        host=host,
        port=port,
        path=path_opt,
        canonical=canonical,
    )


def _parse_network_endpoint(scheme: EndpointScheme, rest: str) -> EndpointUri:
    if "/" in rest:
        authority, raw_path = rest.split("/", 1)
        path_opt: str | None = f"/{raw_path}"
    else:
        authority, path_opt = rest, None
    if "@" in authority:
        raise EndpointUriError("embedded userinfo is forbidden in endpoint URI (INV-15)")
    host, port = _parse_authority_host_port(authority)
    port_suffix = f":{port}" if port is not None else ""
    canonical = f"{scheme.value}://{host}{port_suffix}{path_opt or ''}"
    return EndpointUri(
        scheme=scheme,
        host=host,
        port=port,
        path=path_opt,
        canonical=canonical,
    )


def parse_endpoint_uri(raw: str) -> EndpointUri:
    """Parses and validates an endpoint URI across the 9 canonical schemes (`OPS-052`)."""
    _validate_common_uri_safety(raw)
    if "://" not in raw:
        raise EndpointUriError("expected `<scheme>://<target>`")
    scheme_str, rest = raw.split("://", 1)
    try:
        scheme = EndpointScheme(scheme_str.lower())
    except ValueError as exc:
        raise EndpointUriError(
            "unsupported scheme (expected exec, stdio, unix, npipe, ssh, lan+pqc, https, h3, or grpc)"
        ) from exc
    if not rest:
        raise EndpointUriError("endpoint target after `://` is empty")

    if scheme == EndpointScheme.UNIX:
        return _parse_unix_endpoint(rest)
    if scheme == EndpointScheme.NPIPE:
        return _parse_npipe_endpoint(rest)
    if scheme in (EndpointScheme.EXEC, EndpointScheme.STDIO):
        return _parse_exec_or_stdio_endpoint(scheme, rest)
    if scheme == EndpointScheme.SSH:
        return _parse_ssh_endpoint(rest)
    return _parse_network_endpoint(scheme, rest)


_SPOOFED_KEY_NORMALIZED: frozenset[str] = frozenset(
    {
        "transport_origin",
        "transportorigin",
        "transport_uid",
        "transportuid",
        "transport_fingerprint",
        "transportfingerprint",
        "x_transport_origin",
        "xtransportorigin",
        "x_transport_uid",
        "xtransportuid",
        "x_transport_fingerprint",
        "xtransportfingerprint",
        "gap_transport_origin",
        "gaptransportorigin",
        "gap_transport_uid",
        "gaptransportuid",
        "gap_transport_fingerprint",
        "gaptransportfingerprint",
        "x_gap_transport_origin",
        "xgaptransportorigin",
        "x_gap_transport_uid",
        "xgaptransportuid",
        "x_gap_transport_fingerprint",
        "xgaptransportfingerprint",
        "peer_uid",
        "peeruid",
    }
)
_SPOOFED_NESTED_CONTAINERS: frozenset[str] = frozenset(
    ("extensions", "headers", "principal", "transport", "auth")
)


def _is_spoofed_origin_key_name(raw_key: str) -> bool:
    if not isinstance(raw_key, str):
        return False
    norm = raw_key.strip().lower().replace("-", "_")
    return norm in _SPOOFED_KEY_NORMALIZED or raw_key in SPOOFED_TRANSPORT_ORIGIN_JSON_KEYS


def detect_spoofed_transport_headers(
    headers: Mapping[str, str] | Iterable[tuple[str, str]],
) -> list[str]:
    """Detects spoofed transport provenance HTTP headers (`OPS-056`, `SEC-010`)."""
    items = headers.items() if isinstance(headers, Mapping) else headers
    found: list[str] = []
    seen: set[str] = set()
    for name, _val in items:
        if not isinstance(name, str):
            continue
        low = name.strip().lower()
        if low in SPOOFED_TRANSPORT_ORIGIN_HEADERS or _is_spoofed_origin_key_name(name):
            if low not in seen:
                seen.add(low)
                found.append(low)
    return found


def detect_spoofed_transport_json_keys(
    payload: Any,
    *,
    max_depth: int = 64,
    max_nodes: int = 10_000,
) -> list[str]:
    """Detects spoofed transport provenance JSON keys iteratively (`OPS-056`, `FED-020`)."""
    found: list[str] = []
    seen: set[str] = set()
    stack: list[tuple[Any, int, bool]] = [(payload, 0, False)]
    visited = 0

    while stack:
        current, depth, inside_sensitive = stack.pop()
        if depth > max_depth:
            raise ValueError("JSON payload nesting depth exceeds limit")
        visited += 1
        if visited > max_nodes:
            raise ValueError("JSON payload nesting depth exceeds limit")

        if isinstance(current, dict):
            children: list[tuple[Any, int, bool]] = []
            for k, v in current.items():
                visited += 1
                if visited > max_nodes:
                    raise ValueError("JSON payload nesting depth exceeds limit")
                if not isinstance(k, str):
                    continue
                if _is_spoofed_origin_key_name(k) or (
                    inside_sensitive
                    and k.strip().lower() == "origin"
                    and isinstance(v, str)
                ):
                    if k not in seen:
                        seen.add(k)
                        found.append(k)
                if isinstance(v, (dict, list)):
                    nested_sensitive = (
                        inside_sensitive or k.strip().lower() in _SPOOFED_NESTED_CONTAINERS
                    )
                    children.append((v, depth + 1, nested_sensitive))
            for child in reversed(children):
                stack.append(child)
        elif isinstance(current, list):
            children = []
            for item in current:
                if isinstance(item, (dict, list)):
                    children.append((item, depth + 1, inside_sensitive))
                else:
                    visited += 1
                    if visited > max_nodes:
                        raise ValueError("JSON payload nesting depth exceeds limit")
            for child in reversed(children):
                stack.append(child)

    return found


def stamp_transport_origin(
    target: Principal | dict[str, Any],
    origin: TransportOrigin | str,
    uid: int | None = None,
    fingerprint: str | None = None,
) -> Principal | dict[str, Any]:
    """Overwrites server-verified transport provenance attributes (`OPS-056`, `SEC-010`)."""
    norm_origin = origin if isinstance(origin, TransportOrigin) else TransportOrigin(str(origin))
    if uid is not None:
        if type(uid) is not int or uid < 0:
            raise ValueError("transport uid must be a non-negative integer")
    norm_fp: str | None = None
    if fingerprint is not None:
        if not isinstance(fingerprint, str):
            raise TypeError("transport fingerprint must be a string")
        stripped = fingerprint.strip()
        if stripped:
            norm_fp = stripped

    def _scrub_and_stamp_attrs(attrs: dict[str, Any], *, stringify_uid: bool) -> dict[str, Any]:
        cleaned: dict[str, Any] = {
            k: v
            for k, v in attrs.items()
            if not _is_spoofed_origin_key_name(str(k))
        }
        cleaned[ATTR_TRANSPORT_ORIGIN] = norm_origin.value
        if uid is not None:
            cleaned[ATTR_TRANSPORT_UID] = str(uid) if stringify_uid else uid
        if norm_fp is not None:
            cleaned[ATTR_TRANSPORT_FINGERPRINT] = norm_fp
        return cleaned

    if isinstance(target, Principal):
        return Principal(
            id=target.id,
            kind=target.kind,
            delegation_chain=list(target.delegation_chain),
            scopes=list(target.scopes),
            attributes=_scrub_and_stamp_attrs(target.attributes, stringify_uid=True),
        )
    if isinstance(target, dict):
        out = copy.deepcopy(target)
        for key in list(out.keys()):
            if _is_spoofed_origin_key_name(str(key)):
                out.pop(key, None)
        if "attributes" in out and isinstance(out["attributes"], dict):
            out["attributes"] = _scrub_and_stamp_attrs(out["attributes"], stringify_uid=True)
            return out
        if "attrs" in out and isinstance(out["attrs"], dict):
            out["attrs"] = _scrub_and_stamp_attrs(out["attrs"], stringify_uid=False)
            return out
        return _scrub_and_stamp_attrs(out, stringify_uid=False)
    raise TypeError("target must be a Principal or dict")


@dataclass(frozen=True)
class ResponseCacheConfig:
    """Opt-in Cedar-scoped GraphQL response cache settings (`RUN-097`, `RUN-098`)."""

    enabled: bool = False
    max_entries: int = DEFAULT_RESPONSE_CACHE_MAX_ENTRIES
    ttl_secs: int = DEFAULT_RESPONSE_CACHE_TTL_SECS
    max_entry_bytes: int = DEFAULT_RESPONSE_CACHE_MAX_ENTRY_BYTES

    def validate(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ValueError("gateway.response_cache.enabled must be a bool")
        if type(self.max_entries) is not int or not (1 <= self.max_entries <= 1_000_000):
            raise ValueError("gateway.response_cache.max_entries must be in 1..=1_000_000")
        if type(self.ttl_secs) is not int or not (1 <= self.ttl_secs <= 86_400):
            raise ValueError("gateway.response_cache.ttl_secs must be in 1..=86_400")
        if type(self.max_entry_bytes) is not int or not (
            1_024 <= self.max_entry_bytes <= 16_777_216
        ):
            raise ValueError(
                "gateway.response_cache.max_entry_bytes must be in 1_024..=16_777_216"
            )


def build_response_cache_key(
    tenant: str,
    operation: str,
    variables: Any = None,
    *,
    snapshot_gen: int = 0,
    policy_version: str | int = "0",
    principal_visibility: Any = "",
    transport_origin: TransportOrigin | str = TransportOrigin.HTTP_SERVER,
    promote_non_null_vars: Iterable[str] | None = None,
) -> str:
    """Computes a Cedar-scoped deterministic BLAKE3 response cache key (`RUN-097`, `INV-09`)."""
    if not isinstance(tenant, str) or not tenant:
        raise ValueError("tenant must be a non-empty string")
    if not isinstance(operation, str) or not operation:
        raise ValueError("operation must be a non-empty string")
    if type(snapshot_gen) is not int or snapshot_gen < 0:
        raise ValueError("snapshot_gen must be a non-negative integer")
    origin_str = (
        transport_origin.value
        if isinstance(transport_origin, TransportOrigin)
        else str(transport_origin)
    )
    vis_bytes = (
        principal_visibility.to_dict()
        if isinstance(principal_visibility, Principal)
        else principal_visibility
    )
    vis_hash = blake3_hash(jcs_dumps(vis_bytes).encode("utf-8"))
    op_hash = blake3_hash(operation.encode("utf-8"))
    vars_hash = blake3_hash(jcs_dumps(variables if variables is not None else {}).encode("utf-8"))

    parts: list[bytes] = [
        tenant.encode("utf-8"),
        snapshot_gen.to_bytes(8, "little"),
        str(policy_version).encode("utf-8"),
        vis_hash,
        op_hash,
        vars_hash,
        origin_str.encode("utf-8"),
    ]
    if promote_non_null_vars is not None:
        raw_promote = (
            [promote_non_null_vars]
            if isinstance(promote_non_null_vars, str)
            else list(promote_non_null_vars)
        )
        norm_promote = sorted({str(v) for v in raw_promote if v is not None and str(v)})
        if norm_promote:
            promote_hash = blake3_hash(jcs_dumps(norm_promote).encode("utf-8"))
            parts.append(b"promote:" + promote_hash)

    preimage = bytearray(b"gap.response_cache.key.v1\x00")
    for part in parts:
        preimage.extend(len(part).to_bytes(4, "little"))
        preimage.extend(part)
    return blake3_hash(bytes(preimage)).hex()


@dataclass
class _CachedResponseEntry:
    response: dict[str, Any]
    branches: tuple[str, ...]
    branch_epochs: dict[str, int]
    expires_at: float
    byte_len: int
    body_bytes: bytes | None = None


def build_pre_parse_cache_key(
    tenant: str,
    query_or_persisted_digest: str,
    variables: Any = None,
    *,
    snapshot_gen: int = 0,
    policy_version: str | int = "0",
    principal_visibility_hash: Any = "",
    operation_name: str | None = None,
    transport_origin: TransportOrigin | str = TransportOrigin.HTTP_SERVER,
    operation_mode: str = "open",
    is_registered: bool = False,
    include_tokens_estimate: bool = False,
) -> str:
    """Computes pre-parse fast-path `ResponseCache` key (`RUN-108`, `INV-04`, `INV-09`)."""
    if not isinstance(tenant, str) or not tenant:
        raise ValueError("tenant must be a non-empty string")
    if not isinstance(query_or_persisted_digest, str) or not query_or_persisted_digest:
        raise ValueError("query_or_persisted_digest must be a non-empty string")
    if type(snapshot_gen) is not int or snapshot_gen < 0:
        raise ValueError("snapshot_gen must be a non-negative integer")
    origin_str = (
        transport_origin.value
        if isinstance(transport_origin, TransportOrigin)
        else str(transport_origin)
    )
    vis_obj = (
        principal_visibility_hash.to_dict()
        if isinstance(principal_visibility_hash, Principal)
        else principal_visibility_hash
    )
    if isinstance(vis_obj, (bytes, bytearray, memoryview)) and len(vis_obj) == 32:
        vis_digest = bytes(vis_obj)
    elif isinstance(vis_obj, str) and re.fullmatch(r"[0-9a-fA-F]{64}", vis_obj):
        vis_digest = bytes.fromhex(vis_obj)
    else:
        vis_digest = blake3_hash(jcs_dumps(vis_obj).encode("utf-8"))

    if re.fullmatch(r"[0-9a-fA-F]{64}", query_or_persisted_digest):
        doc_digest = bytes.fromhex(query_or_persisted_digest)
    else:
        doc_digest = blake3_hash(query_or_persisted_digest.encode("utf-8"))
    vars_digest = blake3_hash(
        jcs_dumps(variables if variables is not None else {}).encode("utf-8")
    )

    preimage = bytearray(b"gap.response_cache.pre_parse.v1\x00")
    for part in (
        tenant.encode("utf-8"),
        snapshot_gen.to_bytes(8, "little"),
        str(policy_version).encode("utf-8"),
        vis_digest,
        doc_digest,
        (operation_name or "").encode("utf-8"),
        vars_digest,
        origin_str.encode("utf-8"),
        str(operation_mode).encode("utf-8"),
        b"\x01" if is_registered else b"\x00",
        b"\x01" if include_tokens_estimate else b"\x00",
    ):
        preimage.extend(len(part).to_bytes(4, "little"))
        preimage.extend(part)
    return blake3_hash(bytes(preimage)).hex()


def can_use_pre_parse_cache(
    *,
    is_sse: bool = False,
    requires_receipt: bool = False,
    request_receipt: bool = False,
    dry_run: bool | None = None,
    tainted_dataflow: bool = False,
    idempotency_key: str | None = None,
    promote_non_null_vars: Iterable[str] | None = None,
    is_http_get: bool = False,
    is_registered: bool = False,
    has_client_cost_budget: bool = False,
    pre_parse_enabled: bool = True,
    has_cua_branch: bool = False,
) -> bool:
    """Fail-closed gate for pre-parse `ResponseCache` fast path (`RUN-108`, `CUA-014`)."""
    if (
        not pre_parse_enabled
        or has_cua_branch
        or is_sse
        or requires_receipt
        or request_receipt
        or dry_run is True
        or tainted_dataflow
        or (idempotency_key is not None and str(idempotency_key) != "")
        or has_client_cost_budget
        or (is_http_get and not is_registered)
    ):
        return False
    if promote_non_null_vars is not None and any(str(v) for v in promote_non_null_vars):
        return False
    return True


class GapResponseCache:
    """Thread-safe Cedar-scoped GraphQL response cache (`RUN-097`, `RUN-098`, `RUN-108`, `INV-04`, `INV-09`)."""

    def __init__(
        self,
        config: ResponseCacheConfig | None = None,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._config = config or ResponseCacheConfig()
        self._config.validate()
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, _CachedResponseEntry] = OrderedDict()
        self._branch_index: dict[str, set[str]] = {}
        self._branch_epochs: dict[str, int] = {}
        self._hits = 0
        self._misses = 0
        self._inserts = 0
        self._invalidations = 0
        self._skipped_uncacheable = 0

    @property
    def config(self) -> ResponseCacheConfig:
        return self._config

    @property
    def enabled(self) -> bool:
        return self._config.enabled

    @staticmethod
    def build_response_cache_key(
        tenant: str,
        operation: str,
        variables: Any = None,
        *,
        snapshot_gen: int = 0,
        policy_version: str | int = "0",
        principal_visibility: Any = "",
        transport_origin: TransportOrigin | str = TransportOrigin.HTTP_SERVER,
        promote_non_null_vars: Iterable[str] | None = None,
    ) -> str:
        return build_response_cache_key(
            tenant=tenant,
            operation=operation,
            variables=variables,
            snapshot_gen=snapshot_gen,
            policy_version=policy_version,
            principal_visibility=principal_visibility,
            transport_origin=transport_origin,
            promote_non_null_vars=promote_non_null_vars,
        )

    @staticmethod
    def build_pre_parse_cache_key(
        tenant: str,
        query_or_persisted_digest: str,
        variables: Any = None,
        *,
        snapshot_gen: int = 0,
        policy_version: str | int = "0",
        principal_visibility_hash: Any = "",
        operation_name: str | None = None,
        transport_origin: TransportOrigin | str = TransportOrigin.HTTP_SERVER,
        operation_mode: str = "open",
        is_registered: bool = False,
        include_tokens_estimate: bool = False,
    ) -> str:
        return build_pre_parse_cache_key(
            tenant=tenant,
            query_or_persisted_digest=query_or_persisted_digest,
            variables=variables,
            snapshot_gen=snapshot_gen,
            policy_version=policy_version,
            principal_visibility_hash=principal_visibility_hash,
            operation_name=operation_name,
            transport_origin=transport_origin,
            operation_mode=operation_mode,
            is_registered=is_registered,
            include_tokens_estimate=include_tokens_estimate,
        )

    @staticmethod
    def can_use_pre_parse_cache(
        *,
        is_sse: bool = False,
        requires_receipt: bool = False,
        request_receipt: bool = False,
        dry_run: bool | None = None,
        tainted_dataflow: bool = False,
        idempotency_key: str | None = None,
        promote_non_null_vars: Iterable[str] | None = None,
        is_http_get: bool = False,
        is_registered: bool = False,
        has_client_cost_budget: bool = False,
        pre_parse_enabled: bool = True,
        has_cua_branch: bool = False,
    ) -> bool:
        return can_use_pre_parse_cache(
            is_sse=is_sse,
            requires_receipt=requires_receipt,
            request_receipt=request_receipt,
            dry_run=dry_run,
            tainted_dataflow=tainted_dataflow,
            idempotency_key=idempotency_key,
            promote_non_null_vars=promote_non_null_vars,
            is_http_get=is_http_get,
            is_registered=is_registered,
            has_client_cost_budget=has_client_cost_budget,
            pre_parse_enabled=pre_parse_enabled,
            has_cua_branch=has_cua_branch,
        )

    def _evict_key_unlocked(self, key: str) -> bool:
        entry = self._entries.pop(key, None)
        if entry is None:
            return False
        for branch_id in entry.branches:
            keys = self._branch_index.get(branch_id)
            if keys is not None:
                keys.discard(key)
                if not keys:
                    self._branch_index.pop(branch_id, None)
        return True

    def _purge_expired_unlocked(self, now: float) -> None:
        expired = [k for k, entry in self._entries.items() if now >= entry.expires_at]
        for key in expired:
            self._evict_key_unlocked(key)

    def _get_entry(self, key: str) -> _CachedResponseEntry | None:
        if not self._config.enabled or not isinstance(key, str) or not key:
            return None
        now = self._clock()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                self._misses += 1
                return None
            if now >= entry.expires_at:
                self._evict_key_unlocked(key)
                self._misses += 1
                return None
            for branch_id, cached_epoch in entry.branch_epochs.items():
                if self._branch_epochs.get(branch_id, 0) != cached_epoch:
                    self._evict_key_unlocked(key)
                    self._misses += 1
                    return None
            self._entries.move_to_end(key)
            self._hits += 1
            return entry

    def get(self, key: str) -> dict[str, Any] | None:
        entry = self._get_entry(key)
        return copy.deepcopy(entry.response) if entry is not None else None

    def get_with_body_bytes(self, key: str) -> tuple[dict[str, Any], bytes | None] | None:
        """Returns `(response_dict, pre_serialized_body_bytes)` when present and un-invalidated."""
        entry = self._get_entry(key)
        if entry is None:
            return None
        return copy.deepcopy(entry.response), entry.body_bytes

    def capture_branch_epochs(self, branches: Iterable[str]) -> dict[str, int]:
        """Captures pre-execution branch epochs under lock for race-free caching (`H4`)."""
        names = [str(b) for b in branches if str(b)]
        with self._lock:
            return {b: self._branch_epochs.get(b, 0) for b in names}

    def put(
        self,
        key: str,
        response: dict[str, Any],
        *,
        branches: Iterable[str] | None = None,
        trust_tier: str = "T0",
        trust_tiers: Iterable[str] | None = None,
        tainted: bool = False,
        partial: bool = False,
        op_kind: str = "query",
        has_receipt: bool = False,
        expected_branch_epochs: Mapping[str, int] | None = None,
        body_bytes: bytes | None = None,
    ) -> bool:
        if not self._config.enabled:
            return False
        if not isinstance(key, str) or not key or not isinstance(response, dict):
            with self._lock:
                self._skipped_uncacheable += 1
            return False

        raw_body_bytes: bytes | None = None
        if body_bytes is not None:
            if not isinstance(body_bytes, (bytes, bytearray, memoryview)):
                with self._lock:
                    self._skipped_uncacheable += 1
                return False
            raw_body_bytes = bytes(body_bytes)
            if not raw_body_bytes or len(raw_body_bytes) > self._config.max_entry_bytes:
                with self._lock:
                    self._skipped_uncacheable += 1
                return False

        ext = response.get("extensions")
        ext_dict = ext if isinstance(ext, dict) else {}
        provenance = ext_dict.get("provenance")
        prov_list = provenance if isinstance(provenance, list) else []

        t2_hit = (
            str(trust_tier).upper() == "T2"
            or any(str(t).upper() == "T2" for t in (trust_tiers or ()))
            or any(
                isinstance(item, dict) and str(item.get("trust", "")).upper() == "T2"
                for item in prov_list
            )
        )
        if (
            op_kind.lower() != "query"
            or tainted
            or partial
            or has_receipt
            or t2_hit
            or bool(response.get("errors"))
            or response.get("data") is None
            or ext_dict.get("partial") is True
            or ext_dict.get("tainted") is True
            or ext_dict.get("receipt") is not None
        ):
            with self._lock:
                self._skipped_uncacheable += 1
            return False

        try:
            encoded = jcs_dumps(response).encode("utf-8")
        except (TypeError, ValueError):
            with self._lock:
                self._skipped_uncacheable += 1
            return False

        byte_len = len(raw_body_bytes) if raw_body_bytes is not None else len(encoded)
        if len(encoded) == 0 or len(encoded) > self._config.max_entry_bytes or byte_len > self._config.max_entry_bytes:
            with self._lock:
                self._skipped_uncacheable += 1
            return False

        touched_branches: set[str] = {str(b) for b in (branches or ()) if str(b)}
        for item in prov_list:
            if isinstance(item, dict) and item.get("branch"):
                touched_branches.add(str(item["branch"]))
        sorted_branches = tuple(sorted(touched_branches))

        now = self._clock()
        expires_at = now + float(self._config.ttl_secs)
        cached_copy = copy.deepcopy(response)

        with self._lock:
            self._purge_expired_unlocked(now)
            if expected_branch_epochs is not None:
                for branch_id, exp_epoch in expected_branch_epochs.items():
                    if self._branch_epochs.get(str(branch_id), 0) != exp_epoch:
                        self._skipped_uncacheable += 1
                        return False
            if key in self._entries:
                self._evict_key_unlocked(key)
            while len(self._entries) >= self._config.max_entries:
                oldest_key = next(iter(self._entries))
                self._evict_key_unlocked(oldest_key)
            epochs = {b: self._branch_epochs.get(b, 0) for b in sorted_branches}
            self._entries[key] = _CachedResponseEntry(
                response=cached_copy,
                branches=sorted_branches,
                branch_epochs=epochs,
                expires_at=expires_at,
                byte_len=byte_len,
                body_bytes=raw_body_bytes,
            )
            for branch_id in sorted_branches:
                self._branch_index.setdefault(branch_id, set()).add(key)
            self._inserts += 1
            return True

    def invalidate_branch(self, branch_id: str) -> int:
        if not isinstance(branch_id, str) or not branch_id:
            return 0
        with self._lock:
            self._branch_epochs[branch_id] = self._branch_epochs.get(branch_id, 0) + 1
            keys = list(self._branch_index.pop(branch_id, ()))
            count = 0
            for key in keys:
                if self._evict_key_unlocked(key):
                    count += 1
            self._invalidations += count
            return count

    def stats(self) -> dict[str, int]:
        with self._lock:
            self._purge_expired_unlocked(self._clock())
            return {
                "hits": self._hits,
                "misses": self._misses,
                "inserts": self._inserts,
                "invalidations": self._invalidations,
                "skipped_uncacheable": self._skipped_uncacheable,
                "entries": len(self._entries),
            }


def scale_cluster_quota(global_limit: int, cluster_replicas: int) -> int:
    """Computes effective per-replica quota `max(1, global_limit // cluster_replicas)` (`RUN-096`)."""
    if type(global_limit) is not int or global_limit < 0:
        raise ValueError("global_limit must be a non-negative integer")
    if type(cluster_replicas) is not int or not (1 <= cluster_replicas <= MAX_CLUSTER_REPLICAS):
        raise ValueError("cluster_replicas must be an integer in 1..=10_000")
    return max(1, global_limit // cluster_replicas)


# ---------------------------------------------------------------------------
# GAP v1.4.0 Extensions (`M17`): Runtime Profiles, `GAPB` v1 Binary Protobuf
# Wire Codec (`OPS-057`, `OPS-058`, `FED-029`), and `GapOperationCache` (`RUN-107`)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RuntimeProfileConfig:
    """`[server.runtime]` LMAX Disruptor topology & socket config (`OPS-059`, `RUN-101`)."""

    topology: RuntimeTopology = "work_stealing"
    shards: int | None = None
    wait_strategy: WaitStrategy = "adaptive"
    tcp_nodelay: bool = True
    listen_backlog: int = 1024

    def effective_shards(self) -> int:
        return self.shards if self.shards is not None else (os.cpu_count() or 1)

    def validate(self) -> None:
        if self.topology not in VALID_RUNTIME_TOPOLOGIES:
            raise ValueError(f"server.runtime.topology must be one of {sorted(VALID_RUNTIME_TOPOLOGIES)}")
        if self.shards is not None:
            if type(self.shards) is not int or not (1 <= self.shards <= 1024):
                raise ValueError("server.runtime.shards must be in 1..=1024")
        if self.wait_strategy not in VALID_WAIT_STRATEGIES:
            raise ValueError(
                f"server.runtime.wait_strategy must be one of {sorted(VALID_WAIT_STRATEGIES)}"
            )
        if type(self.tcp_nodelay) is not bool:
            raise ValueError("server.runtime.tcp_nodelay must be a bool")
        if type(self.listen_backlog) is not int or not (1 <= self.listen_backlog <= 65_535):
            raise ValueError("server.runtime.listen_backlog must be in 1..=65_535")


@dataclass(frozen=True)
class FastPathConfig:
    """`[gateway.fast_path]` Cedar-isolated `OperationCache` & pre-parse config (`RUN-107`, `RUN-108`)."""

    operation_cache_enabled: bool = True
    operation_cache_max_entries: int = 4096
    pre_parse_response_cache: bool = True

    def validate(self) -> None:
        if type(self.operation_cache_enabled) is not bool:
            raise ValueError("gateway.fast_path.operation_cache_enabled must be a bool")
        if type(self.pre_parse_response_cache) is not bool:
            raise ValueError("gateway.fast_path.pre_parse_response_cache must be a bool")
        if self.operation_cache_enabled:
            if type(self.operation_cache_max_entries) is not int or not (
                1 <= self.operation_cache_max_entries <= 1_000_000
            ):
                raise ValueError(
                    "gateway.fast_path.operation_cache_max_entries must be in 1..=1_000_000"
                )


@dataclass(frozen=True)
class MicroBatchConfig:
    """`[exec.micro_batch]` opt-in cross-request read coalescing config (`RUN-105`, `OPS-059`)."""

    enabled: bool = False
    window_us: int = 250
    max_batch: int = 64
    ring_capacity: int = 1024
    wait_strategy: WaitStrategy = "adaptive"

    def validate(self) -> None:
        if type(self.enabled) is not bool:
            raise ValueError("exec.micro_batch.enabled must be a bool")
        if self.wait_strategy not in VALID_WAIT_STRATEGIES:
            raise ValueError(
                f"exec.micro_batch.wait_strategy must be one of {sorted(VALID_WAIT_STRATEGIES)}"
            )
        if not self.enabled:
            return
        if type(self.window_us) is not int or not (1 <= self.window_us <= 100_000):
            raise ValueError("exec.micro_batch.window_us must be in 1..=100_000")
        if type(self.max_batch) is not int or not (1 <= self.max_batch <= 4_096):
            raise ValueError("exec.micro_batch.max_batch must be in 1..=4_096")
        if (
            type(self.ring_capacity) is not int
            or self.ring_capacity < 2
            or (self.ring_capacity & (self.ring_capacity - 1)) != 0
        ):
            raise ValueError("exec.micro_batch.ring_capacity must be a power of two >= 2")


class GapWireFrameError(ValueError):
    """Fail-closed `GAPB` v1 binary Protobuf framing / codec error (`OPS-057`)."""


@dataclass(frozen=True)
class GapWireFrameHeader:
    """Decoded 10-byte `GAPB` v1 binary header (`OPS-057`)."""

    version: int
    flags: int
    payload_len: int


@dataclass
class GapWireHeader:
    """Single HTTP/IPC metadata header carried on `GapWireRequest` (`OPS-057`)."""

    key: str = ""
    value: str = ""


@dataclass
class GapWireRequest:
    """Binary GraphQL / GAP-QL request frame (`OPS-057`, `OPS-058`, `FED-028`)."""

    stream_id: int = 0
    query: str = ""
    operation_name: str = ""
    variables_json: bytes = b""
    extensions_json: bytes = b""
    idempotency_key: str = ""
    headers: list[GapWireHeader] = field(default_factory=list)
    media_type: str = ""


@dataclass
class GapWireResponse:
    """Binary GraphQL / GAP-QL response frame (`OPS-057`, `OPS-058`)."""

    stream_id: int = 0
    status_code: int = 0
    body_json: bytes = b""
    content_type: str = ""
    cache_hit: bool = False


@dataclass
class GapWireBatchRequest:
    """Bounded multi-operation request batch (`FED-029`)."""

    batch_id: int = 0
    requests: list[GapWireRequest] = field(default_factory=list)


@dataclass
class GapWireBatchResponse:
    """Correlated multi-operation response batch (`FED-029`)."""

    batch_id: int = 0
    responses: list[GapWireResponse] = field(default_factory=list)


@dataclass
class GapWireError:
    """Transport or framing error carried inside `GapWireFrame` (`OPS-057`)."""

    stream_id: int = 0
    status_code: int = 0
    code: str = ""
    message: str = ""


@dataclass
class GapWireControl:
    """Keepalive / liveness nonce payload (`Ping` / `Pong`, `OPS-057`)."""

    nonce: int = 0


@dataclass
class GapWireFrame:
    """Top-level `GAPB` v1 binary Protobuf frame envelope (`oneof` tags `1..=7`)."""

    request: GapWireRequest | None = None
    response: GapWireResponse | None = None
    batch_request: GapWireBatchRequest | None = None
    batch_response: GapWireBatchResponse | None = None
    ping: GapWireControl | None = None
    pong: GapWireControl | None = None
    error: GapWireError | None = None

    @property
    def kind(self) -> str | None:
        for name in (
            "request",
            "response",
            "batch_request",
            "batch_response",
            "ping",
            "pong",
            "error",
        ):
            if getattr(self, name) is not None:
                return name
        return None


_U64_MAX_VAL = (1 << 64) - 1
_U32_MAX_VAL = 0xFFFFFFFF


def is_gapb_magic(prefix: bytes) -> bool:
    """Returns `True` iff `prefix` starts with the 4-byte `GAPB` magic (`OPS-057`)."""
    if not isinstance(prefix, (bytes, bytearray, memoryview)) or len(prefix) < len(GAPB_MAGIC):
        return False
    return bytes(prefix[:4]) == GAPB_MAGIC


def parse_gapb_header(
    header: bytes, max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES
) -> GapWireFrameHeader:
    """Parses and validates a fixed 10-byte `GAPB` v1 header fail-closed (`OPS-057`)."""
    if not isinstance(header, (bytes, bytearray, memoryview)):
        raise GapWireFrameError("GAPB header must be bytes-like")
    raw = bytes(header)
    if len(raw) < GAPB_HEADER_LEN:
        raise GapWireFrameError(f"truncated GAPB header: expected {GAPB_HEADER_LEN} bytes, got {len(raw)}")
    if not is_gapb_magic(raw[:4]):
        raise GapWireFrameError("invalid GAPB frame magic header")
    version = raw[4]
    if version != GAPB_VERSION_V1:
        raise GapWireFrameError(f"unsupported GAPB wire protocol version: {version}")
    flags = raw[5]
    payload_len = int.from_bytes(raw[6:10], "big")
    if payload_len == 0:
        raise GapWireFrameError("empty GAPB frame payload")
    if type(max_frame_bytes) is not int or max_frame_bytes <= 0 or payload_len > max_frame_bytes:
        raise GapWireFrameError(
            f"GAPB frame payload length {payload_len} exceeds maximum {max_frame_bytes} bytes"
        )
    return GapWireFrameHeader(version=version, flags=flags, payload_len=payload_len)


def _pb_encode_varint(val: int, buf: bytearray) -> None:
    if val < 0 or val > _U64_MAX_VAL:
        raise GapWireFrameError(f"varint out of uint64 range: {val}")
    while val >= 0x80:
        buf.append((val & 0x7F) | 0x80)
        val >>= 7
    buf.append(val)


def _pb_encode_tag(field_num: int, wire_type: int, buf: bytearray) -> None:
    _pb_encode_varint((field_num << 3) | wire_type, buf)


def _pb_encode_uint64(field_num: int, val: int, buf: bytearray) -> None:
    if type(val) is not int or val < 0 or val > _U64_MAX_VAL:
        raise GapWireFrameError(f"uint64 field {field_num} invalid: {val!r}")
    if val:
        _pb_encode_tag(field_num, 0, buf)
        _pb_encode_varint(val, buf)


def _pb_encode_uint32(field_num: int, val: int, buf: bytearray) -> None:
    if type(val) is not int or val < 0 or val > _U32_MAX_VAL:
        raise GapWireFrameError(f"uint32 field {field_num} invalid: {val!r}")
    if val:
        _pb_encode_tag(field_num, 0, buf)
        _pb_encode_varint(val, buf)


def _pb_encode_bool(field_num: int, val: bool, buf: bytearray) -> None:
    if type(val) is not bool:
        raise GapWireFrameError(f"bool field {field_num} invalid: {val!r}")
    if val:
        _pb_encode_tag(field_num, 0, buf)
        buf.append(1)


def _pb_encode_str(field_num: int, val: str, buf: bytearray) -> None:
    if not isinstance(val, str):
        raise GapWireFrameError(f"string field {field_num} must be str")
    if val:
        raw = val.encode("utf-8")
        _pb_encode_tag(field_num, 2, buf)
        _pb_encode_varint(len(raw), buf)
        buf.extend(raw)


def _pb_encode_bytes(field_num: int, val: bytes, buf: bytearray) -> None:
    if not isinstance(val, (bytes, bytearray, memoryview)):
        raise GapWireFrameError(f"bytes field {field_num} must be bytes-like")
    if val:
        raw = bytes(val)
        _pb_encode_tag(field_num, 2, buf)
        _pb_encode_varint(len(raw), buf)
        buf.extend(raw)


def _pb_encode_msg_field(field_num: int, encoded_msg: bytes, buf: bytearray) -> None:
    _pb_encode_tag(field_num, 2, buf)
    _pb_encode_varint(len(encoded_msg), buf)
    buf.extend(encoded_msg)


def _encode_wire_header(hdr: GapWireHeader) -> bytes:
    buf = bytearray()
    _pb_encode_str(1, hdr.key, buf)
    _pb_encode_str(2, hdr.value, buf)
    return bytes(buf)


def _encode_wire_request(req: GapWireRequest) -> bytes:
    buf = bytearray()
    _pb_encode_uint64(1, req.stream_id, buf)
    _pb_encode_str(2, req.query, buf)
    _pb_encode_str(3, req.operation_name, buf)
    _pb_encode_bytes(4, req.variables_json, buf)
    _pb_encode_bytes(5, req.extensions_json, buf)
    _pb_encode_str(6, req.idempotency_key, buf)
    for hdr in req.headers:
        _pb_encode_msg_field(7, _encode_wire_header(hdr), buf)
    _pb_encode_str(8, req.media_type, buf)
    return bytes(buf)


def _encode_wire_response(resp: GapWireResponse) -> bytes:
    buf = bytearray()
    _pb_encode_uint64(1, resp.stream_id, buf)
    _pb_encode_uint32(2, resp.status_code, buf)
    _pb_encode_bytes(3, resp.body_json, buf)
    _pb_encode_str(4, resp.content_type, buf)
    _pb_encode_bool(5, resp.cache_hit, buf)
    return bytes(buf)


def _encode_wire_batch_request(batch: GapWireBatchRequest) -> bytes:
    buf = bytearray()
    _pb_encode_uint64(1, batch.batch_id, buf)
    for req in batch.requests:
        _pb_encode_msg_field(2, _encode_wire_request(req), buf)
    return bytes(buf)


def _encode_wire_batch_response(batch: GapWireBatchResponse) -> bytes:
    buf = bytearray()
    _pb_encode_uint64(1, batch.batch_id, buf)
    for resp in batch.responses:
        _pb_encode_msg_field(2, _encode_wire_response(resp), buf)
    return bytes(buf)


def _encode_wire_error(err: GapWireError) -> bytes:
    buf = bytearray()
    _pb_encode_uint64(1, err.stream_id, buf)
    _pb_encode_uint32(2, err.status_code, buf)
    _pb_encode_str(3, err.code, buf)
    _pb_encode_str(4, err.message, buf)
    return bytes(buf)


def _encode_wire_control(ctrl: GapWireControl) -> bytes:
    buf = bytearray()
    _pb_encode_uint64(1, ctrl.nonce, buf)
    return bytes(buf)


def _pb_read_varint(buf: bytes, pos: int, end: int) -> tuple[int, int]:
    result = 0
    shift = 0
    for idx in range(10):
        if pos >= end:
            raise GapWireFrameError("truncated protobuf varint")
        byte = buf[pos]
        pos += 1
        if idx == 9 and byte > 0x01:
            raise GapWireFrameError("malformed protobuf varint overflow")
        result |= (byte & 0x7F) << shift
        if (byte & 0x80) == 0:
            return result, pos
        shift += 7
    raise GapWireFrameError("malformed protobuf varint")


def _pb_read_bytes(buf: bytes, pos: int, end: int) -> tuple[bytes, int]:
    length, pos = _pb_read_varint(buf, pos, end)
    if length > end - pos:
        raise GapWireFrameError("truncated protobuf length-delimited field")
    return buf[pos : pos + length], pos + length


def _pb_read_str(buf: bytes, pos: int, end: int) -> tuple[str, int]:
    raw, pos = _pb_read_bytes(buf, pos, end)
    try:
        return raw.decode("utf-8"), pos
    except UnicodeDecodeError as exc:
        raise GapWireFrameError("invalid UTF-8 in protobuf string field") from exc


def _pb_skip_field(wire_type: int, buf: bytes, pos: int, end: int) -> int:
    if wire_type == 0:
        _, pos = _pb_read_varint(buf, pos, end)
        return pos
    if wire_type == 1:
        if end - pos < 8:
            raise GapWireFrameError("truncated protobuf 64-bit field")
        return pos + 8
    if wire_type == 2:
        _, pos = _pb_read_bytes(buf, pos, end)
        return pos
    if wire_type == 5:
        if end - pos < 4:
            raise GapWireFrameError("truncated protobuf 32-bit field")
        return pos + 4
    raise GapWireFrameError(f"unsupported protobuf wire type: {wire_type}")


def _pb_iter_fields(buf: bytes, depth: int) -> list[tuple[int, int, int, int]]:
    if depth > 16:
        raise GapWireFrameError("protobuf submessage nesting depth exceeded")
    pos = 0
    end = len(buf)
    fields: list[tuple[int, int, int, int]] = []
    while pos < end:
        tag, next_pos = _pb_read_varint(buf, pos, end)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num == 0 or wire_type not in (0, 1, 2, 5):
            raise GapWireFrameError(f"invalid protobuf tag ({field_num}, wire={wire_type})")
        fields.append((field_num, wire_type, next_pos, end))
        pos = _pb_skip_field(wire_type, buf, next_pos, end)
    return fields


def _decode_wire_header(raw: bytes, depth: int) -> GapWireHeader:
    out = GapWireHeader()
    for field_num, wire_type, val_pos, end in _pb_iter_fields(raw, depth):
        if field_num == 1 and wire_type == 2:
            out.key, _ = _pb_read_str(raw, val_pos, end)
        elif field_num == 2 and wire_type == 2:
            out.value, _ = _pb_read_str(raw, val_pos, end)
        elif field_num in (1, 2):
            raise GapWireFrameError(f"wrong wire type {wire_type} for GapWireHeader.{field_num}")
    return out


def _decode_wire_request(raw: bytes, depth: int) -> GapWireRequest:
    out = GapWireRequest()
    for field_num, wire_type, val_pos, end in _pb_iter_fields(raw, depth):
        if field_num == 1 and wire_type == 0:
            out.stream_id, _ = _pb_read_varint(raw, val_pos, end)
        elif field_num == 2 and wire_type == 2:
            out.query, _ = _pb_read_str(raw, val_pos, end)
        elif field_num == 3 and wire_type == 2:
            out.operation_name, _ = _pb_read_str(raw, val_pos, end)
        elif field_num == 4 and wire_type == 2:
            out.variables_json, _ = _pb_read_bytes(raw, val_pos, end)
        elif field_num == 5 and wire_type == 2:
            out.extensions_json, _ = _pb_read_bytes(raw, val_pos, end)
        elif field_num == 6 and wire_type == 2:
            out.idempotency_key, _ = _pb_read_str(raw, val_pos, end)
        elif field_num == 7 and wire_type == 2:
            sub, _ = _pb_read_bytes(raw, val_pos, end)
            out.headers.append(_decode_wire_header(sub, depth + 1))
        elif field_num == 8 and wire_type == 2:
            out.media_type, _ = _pb_read_str(raw, val_pos, end)
        elif field_num in (1, 2, 3, 4, 5, 6, 7, 8):
            raise GapWireFrameError(f"wrong wire type {wire_type} for GapWireRequest.{field_num}")
    return out


def _decode_wire_response(raw: bytes, depth: int) -> GapWireResponse:
    out = GapWireResponse()
    for field_num, wire_type, val_pos, end in _pb_iter_fields(raw, depth):
        if field_num == 1 and wire_type == 0:
            out.stream_id, _ = _pb_read_varint(raw, val_pos, end)
        elif field_num == 2 and wire_type == 0:
            sc, _ = _pb_read_varint(raw, val_pos, end)
            if sc > _U32_MAX_VAL:
                raise GapWireFrameError("GapWireResponse.status_code exceeds uint32")
            out.status_code = sc
        elif field_num == 3 and wire_type == 2:
            out.body_json, _ = _pb_read_bytes(raw, val_pos, end)
        elif field_num == 4 and wire_type == 2:
            out.content_type, _ = _pb_read_str(raw, val_pos, end)
        elif field_num == 5 and wire_type == 0:
            bval, _ = _pb_read_varint(raw, val_pos, end)
            out.cache_hit = bval != 0
        elif field_num in (1, 2, 3, 4, 5):
            raise GapWireFrameError(f"wrong wire type {wire_type} for GapWireResponse.{field_num}")
    return out


def _decode_wire_batch_request(raw: bytes, depth: int) -> GapWireBatchRequest:
    out = GapWireBatchRequest()
    for field_num, wire_type, val_pos, end in _pb_iter_fields(raw, depth):
        if field_num == 1 and wire_type == 0:
            out.batch_id, _ = _pb_read_varint(raw, val_pos, end)
        elif field_num == 2 and wire_type == 2:
            sub, _ = _pb_read_bytes(raw, val_pos, end)
            out.requests.append(_decode_wire_request(sub, depth + 1))
        elif field_num in (1, 2):
            raise GapWireFrameError(
                f"wrong wire type {wire_type} for GapWireBatchRequest.{field_num}"
            )
    return out


def _decode_wire_batch_response(raw: bytes, depth: int) -> GapWireBatchResponse:
    out = GapWireBatchResponse()
    for field_num, wire_type, val_pos, end in _pb_iter_fields(raw, depth):
        if field_num == 1 and wire_type == 0:
            out.batch_id, _ = _pb_read_varint(raw, val_pos, end)
        elif field_num == 2 and wire_type == 2:
            sub, _ = _pb_read_bytes(raw, val_pos, end)
            out.responses.append(_decode_wire_response(sub, depth + 1))
        elif field_num in (1, 2):
            raise GapWireFrameError(
                f"wrong wire type {wire_type} for GapWireBatchResponse.{field_num}"
            )
    return out


def _decode_wire_error(raw: bytes, depth: int) -> GapWireError:
    out = GapWireError()
    for field_num, wire_type, val_pos, end in _pb_iter_fields(raw, depth):
        if field_num == 1 and wire_type == 0:
            out.stream_id, _ = _pb_read_varint(raw, val_pos, end)
        elif field_num == 2 and wire_type == 0:
            sc, _ = _pb_read_varint(raw, val_pos, end)
            if sc > _U32_MAX_VAL:
                raise GapWireFrameError("GapWireError.status_code exceeds uint32")
            out.status_code = sc
        elif field_num == 3 and wire_type == 2:
            out.code, _ = _pb_read_str(raw, val_pos, end)
        elif field_num == 4 and wire_type == 2:
            out.message, _ = _pb_read_str(raw, val_pos, end)
        elif field_num in (1, 2, 3, 4):
            raise GapWireFrameError(f"wrong wire type {wire_type} for GapWireError.{field_num}")
    return out


def _decode_wire_control(raw: bytes, depth: int) -> GapWireControl:
    out = GapWireControl()
    for field_num, wire_type, val_pos, end in _pb_iter_fields(raw, depth):
        if field_num == 1 and wire_type == 0:
            out.nonce, _ = _pb_read_varint(raw, val_pos, end)
        elif field_num == 1:
            raise GapWireFrameError(f"wrong wire type {wire_type} for GapWireControl.{field_num}")
    return out


def encode_gapb_frame(
    frame: GapWireFrame, max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES
) -> bytes:
    """Encodes a `GapWireFrame` prefixed with its 10-byte `GAPB` v1 header (`OPS-057`)."""
    if not isinstance(frame, GapWireFrame):
        raise GapWireFrameError("frame must be a GapWireFrame instance")
    present = [
        name
        for name in (
            "request",
            "response",
            "batch_request",
            "batch_response",
            "ping",
            "pong",
            "error",
        )
        if getattr(frame, name) is not None
    ]
    if not present:
        raise GapWireFrameError("empty GAPB frame payload")
    if len(present) > 1:
        raise GapWireFrameError(f"GapWireFrame oneof must set exactly 1 payload, got {present}")

    variant = present[0]
    payload_buf = bytearray()
    flags = 0
    if variant == "request" and frame.request is not None:
        flags = GAPB_FLAG_REQUEST
        _pb_encode_msg_field(1, _encode_wire_request(frame.request), payload_buf)
    elif variant == "response" and frame.response is not None:
        flags = GAPB_FLAG_RESPONSE
        _pb_encode_msg_field(2, _encode_wire_response(frame.response), payload_buf)
    elif variant == "batch_request" and frame.batch_request is not None:
        flags = GAPB_FLAG_BATCH | GAPB_FLAG_REQUEST
        _pb_encode_msg_field(3, _encode_wire_batch_request(frame.batch_request), payload_buf)
    elif variant == "batch_response" and frame.batch_response is not None:
        flags = GAPB_FLAG_BATCH | GAPB_FLAG_RESPONSE
        _pb_encode_msg_field(4, _encode_wire_batch_response(frame.batch_response), payload_buf)
    elif variant == "ping" and frame.ping is not None:
        _pb_encode_msg_field(5, _encode_wire_control(frame.ping), payload_buf)
    elif variant == "pong" and frame.pong is not None:
        _pb_encode_msg_field(6, _encode_wire_control(frame.pong), payload_buf)
    elif variant == "error" and frame.error is not None:
        _pb_encode_msg_field(7, _encode_wire_error(frame.error), payload_buf)

    payload_len = len(payload_buf)
    if (
        payload_len == 0
        or type(max_frame_bytes) is not int
        or max_frame_bytes <= 0
        or payload_len > max_frame_bytes
        or payload_len > _U32_MAX_VAL
    ):
        raise GapWireFrameError(
            f"GAPB frame payload length {payload_len} exceeds maximum {max_frame_bytes} bytes"
        )

    out = bytearray(GAPB_HEADER_LEN + payload_len)
    out[0:4] = GAPB_MAGIC
    out[4] = GAPB_VERSION_V1
    out[5] = flags
    out[6:10] = payload_len.to_bytes(4, "big")
    out[10:] = payload_buf
    return bytes(out)


def decode_gapb_frame(
    buf: bytes, max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES
) -> tuple[GapWireFrame, int]:
    """Decodes one `GAPB` v1 frame from `buf`, returning `(GapWireFrame, bytes_consumed)`."""
    if not isinstance(buf, (bytes, bytearray, memoryview)):
        raise GapWireFrameError("GAPB buffer must be bytes-like")
    raw = bytes(buf)
    if len(raw) >= 4 and not is_gapb_magic(raw[:4]):
        raise GapWireFrameError("invalid GAPB frame magic header")
    if len(raw) < GAPB_HEADER_LEN:
        raise GapWireFrameError(
            f"truncated GAPB frame: expected {GAPB_HEADER_LEN} bytes, got {len(raw)}"
        )
    hdr = parse_gapb_header(raw[:GAPB_HEADER_LEN], max_frame_bytes)
    total_len = GAPB_HEADER_LEN + hdr.payload_len
    if len(raw) < total_len:
        raise GapWireFrameError(
            f"truncated GAPB frame: expected {total_len} bytes, got {len(raw)}"
        )

    payload = raw[GAPB_HEADER_LEN:total_len]
    frame = GapWireFrame()
    for field_num, wire_type, val_pos, end in _pb_iter_fields(payload, 0):
        if field_num in (1, 2, 3, 4, 5, 6, 7):
            if wire_type != 2:
                raise GapWireFrameError(f"wrong wire type {wire_type} for GapWireFrame.{field_num}")
            sub, _ = _pb_read_bytes(payload, val_pos, end)
            frame = GapWireFrame()
            if field_num == 1:
                frame.request = _decode_wire_request(sub, 1)
            elif field_num == 2:
                frame.response = _decode_wire_response(sub, 1)
            elif field_num == 3:
                frame.batch_request = _decode_wire_batch_request(sub, 1)
            elif field_num == 4:
                frame.batch_response = _decode_wire_batch_response(sub, 1)
            elif field_num == 5:
                frame.ping = _decode_wire_control(sub, 1)
            elif field_num == 6:
                frame.pong = _decode_wire_control(sub, 1)
            elif field_num == 7:
                frame.error = _decode_wire_error(sub, 1)

    if frame.kind is None:
        raise GapWireFrameError("empty GAPB frame payload")
    return frame, total_len


async def async_read_gapb_frame(
    reader: Any, max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES
) -> GapWireFrame | None:
    """Asynchronously reads one `GAPB` v1 frame, returning `None` only on clean 0-byte EOF."""
    try:
        hdr_bytes = await reader.readexactly(GAPB_HEADER_LEN)
    except asyncio.IncompleteReadError as exc:
        if not exc.partial:
            return None
        if len(exc.partial) >= 4 and not is_gapb_magic(exc.partial[:4]):
            raise GapWireFrameError("invalid GAPB frame magic header") from exc
        raise GapWireFrameError(
            f"truncated GAPB frame header: got {len(exc.partial)} bytes"
        ) from exc

    hdr = parse_gapb_header(hdr_bytes, max_frame_bytes)
    try:
        payload = await reader.readexactly(hdr.payload_len)
    except asyncio.IncompleteReadError as exc:
        raise GapWireFrameError(
            f"truncated GAPB frame payload: expected {hdr.payload_len}, got {len(exc.partial)}"
        ) from exc

    frame, _ = decode_gapb_frame(hdr_bytes + payload, max_frame_bytes)
    return frame


def _read_exact_sync(reader: Any, n: int) -> bytes:
    buf = bytearray()
    recv_fn = getattr(reader, "recv", None)
    read_fn = getattr(reader, "read", None)
    while len(buf) < n:
        remaining = n - len(buf)
        chunk = recv_fn(remaining) if callable(recv_fn) else read_fn(remaining)
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


def read_gapb_frame_sync(
    reader: Any,
    max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES,
    *,
    allow_eof: bool = False,
) -> GapWireFrame | None:
    """Synchronously reads one `GAPB` v1 frame, failing closed on EOF unless `allow_eof=True`."""
    hdr_bytes = _read_exact_sync(reader, GAPB_HEADER_LEN)
    if not hdr_bytes:
        if allow_eof:
            return None
        raise GapWireFrameError(
            f"truncated GAPB frame: expected {GAPB_HEADER_LEN} bytes, got 0"
        )
    if len(hdr_bytes) < GAPB_HEADER_LEN:
        if len(hdr_bytes) >= 4 and not is_gapb_magic(hdr_bytes[:4]):
            raise GapWireFrameError("invalid GAPB frame magic header")
        raise GapWireFrameError(
            f"truncated GAPB frame: expected {GAPB_HEADER_LEN} bytes, got {len(hdr_bytes)}"
        )
    hdr = parse_gapb_header(hdr_bytes, max_frame_bytes)
    payload = _read_exact_sync(reader, hdr.payload_len)
    if len(payload) < hdr.payload_len:
        raise GapWireFrameError(
            f"truncated GAPB frame: expected {GAPB_HEADER_LEN + hdr.payload_len} bytes, "
            f"got {GAPB_HEADER_LEN + len(payload)}"
        )
    frame, _ = decode_gapb_frame(hdr_bytes + payload, max_frame_bytes)
    return frame


def write_gapb_frame_sync(
    writer: Any,
    frame: GapWireFrame,
    max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES,
) -> None:
    """Synchronously encodes and writes one `GAPB` v1 frame to `writer` (`OPS-057`)."""
    raw = encode_gapb_frame(frame, max_frame_bytes)
    sendall_fn = getattr(writer, "sendall", None)
    if callable(sendall_fn):
        sendall_fn(raw)
        return
    writer.write(raw)
    flush_fn = getattr(writer, "flush", None)
    if callable(flush_fn):
        flush_fn()


_OP_CACHE_KEY_TENANTS: OrderedDict[str, str] = OrderedDict()
_OP_CACHE_KEY_TENANTS_LOCK = threading.Lock()


def _hash_digest_or_jcs(value: Any) -> bytes:
    if isinstance(value, Principal):
        return blake3_hash(jcs_dumps(value.to_dict()).encode("utf-8"))
    if isinstance(value, (bytes, bytearray, memoryview)) and len(value) == 32:
        return bytes(value)
    if isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{64}", value):
        return bytes.fromhex(value)
    return blake3_hash(jcs_dumps(value).encode("utf-8"))


def build_operation_cache_key(
    tenant: str,
    query: str = "",
    *,
    snapshot_gen: int = 0,
    policy_version: str | int = "0",
    principal_visibility_hash: Any = "",
    query_blake3: str | bytes | None = None,
    operation_name: str | None = None,
    operation_mode: str = "open",
    is_registered: bool = False,
    is_sse: bool = False,
    promote_vars_hash: Any = None,
) -> str:
    """Computes Cedar-isolated `OperationCacheKey` BLAKE3 hex digest (`RUN-107`, `INV-04`, `INV-09`)."""
    if not isinstance(tenant, str) or not tenant:
        raise ValueError("tenant must be a non-empty string")
    if type(snapshot_gen) is not int or snapshot_gen < 0:
        raise ValueError("snapshot_gen must be a non-negative integer")
    vis_digest = _hash_digest_or_jcs(principal_visibility_hash)

    if query_blake3 is not None:
        if isinstance(query_blake3, (bytes, bytearray, memoryview)) and len(query_blake3) == 32:
            q_digest = bytes(query_blake3)
        elif isinstance(query_blake3, str) and re.fullmatch(r"[0-9a-fA-F]{64}", query_blake3):
            q_digest = bytes.fromhex(query_blake3)
        else:
            raise ValueError("query_blake3 must be 32 bytes or 64-char hex")
    elif isinstance(query, str) and query:
        q_digest = blake3_hash(query.encode("utf-8"))
    else:
        raise ValueError("query or query_blake3 must be provided")

    if promote_vars_hash is None:
        p_digest = blake3_hash(b"gap.op_cache.promote.v1\x00\x00\x00\x00\x00\x00\x00\x00\x00")
    elif (
        isinstance(promote_vars_hash, (list, tuple, set, frozenset))
    ):
        sorted_vars = sorted(str(v) for v in promote_vars_hash)
        p_buf = bytearray(b"gap.op_cache.promote.v1\x00")
        p_buf.extend(len(sorted_vars).to_bytes(8, "little"))
        for var in sorted_vars:
            vb = var.encode("utf-8")
            p_buf.extend(len(vb).to_bytes(8, "little"))
            p_buf.extend(vb)
        p_digest = blake3_hash(bytes(p_buf))
    else:
        p_digest = _hash_digest_or_jcs(promote_vars_hash)

    preimage = bytearray(b"gap.op_cache.key.v1\x00")
    for part in (
        tenant.encode("utf-8"),
        snapshot_gen.to_bytes(8, "little"),
        str(policy_version).encode("utf-8"),
        vis_digest,
        q_digest,
        (operation_name or "").encode("utf-8"),
        str(operation_mode).encode("utf-8"),
        b"\x01" if is_registered else b"\x00",
        b"\x01" if is_sse else b"\x00",
        p_digest,
    ):
        preimage.extend(len(part).to_bytes(4, "little"))
        preimage.extend(part)
    digest_hex = blake3_hash(bytes(preimage)).hex()

    with _OP_CACHE_KEY_TENANTS_LOCK:
        _OP_CACHE_KEY_TENANTS[digest_hex] = tenant
        _OP_CACHE_KEY_TENANTS.move_to_end(digest_hex)
        while len(_OP_CACHE_KEY_TENANTS) > 16_384:
            _OP_CACHE_KEY_TENANTS.popitem(last=False)
    return digest_hex


class GapOperationCache:
    """Thread-safe Cedar-isolated bounded LRU operation cache (`RUN-107`, `INV-01`, `INV-04`)."""

    def __init__(self, config: FastPathConfig | None = None) -> None:
        self._config = config or FastPathConfig()
        self._config.validate()
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, tuple[str | None, Any]] = OrderedDict()
        self._tenant_index: dict[str, set[str]] = {}
        self._hits = 0
        self._misses = 0
        self._inserts = 0
        self._invalidations = 0

    @property
    def config(self) -> FastPathConfig:
        return self._config

    @property
    def enabled(self) -> bool:
        return self._config.operation_cache_enabled

    @staticmethod
    def build_operation_cache_key(
        tenant: str,
        query: str = "",
        *,
        snapshot_gen: int = 0,
        policy_version: str | int = "0",
        principal_visibility_hash: Any = "",
        query_blake3: str | bytes | None = None,
        operation_name: str | None = None,
        operation_mode: str = "open",
        is_registered: bool = False,
        is_sse: bool = False,
        promote_vars_hash: Any = None,
    ) -> str:
        return build_operation_cache_key(
            tenant=tenant,
            query=query,
            snapshot_gen=snapshot_gen,
            policy_version=policy_version,
            principal_visibility_hash=principal_visibility_hash,
            query_blake3=query_blake3,
            operation_name=operation_name,
            operation_mode=operation_mode,
            is_registered=is_registered,
            is_sse=is_sse,
            promote_vars_hash=promote_vars_hash,
        )

    def _evict_key_unlocked(self, key: str) -> bool:
        item = self._entries.pop(key, None)
        if item is None:
            return False
        tenant, _ = item
        if tenant is not None:
            keys = self._tenant_index.get(tenant)
            if keys is not None:
                keys.discard(key)
                if not keys:
                    self._tenant_index.pop(tenant, None)
        return True

    def get(self, key: str) -> Any | None:
        if not self._config.operation_cache_enabled or not isinstance(key, str) or not key:
            return None
        with self._lock:
            item = self._entries.get(key)
            if item is None:
                self._misses += 1
                return None
            self._entries.move_to_end(key)
            self._hits += 1
            return copy.deepcopy(item[1])

    def put(
        self, key: str, prepared_op: Any, *, tenant: str | None = None
    ) -> bool:
        if not self._config.operation_cache_enabled:
            return False
        if not isinstance(key, str) or not key:
            return False
        resolved_tenant = tenant
        if resolved_tenant is None and isinstance(prepared_op, dict):
            raw_t = prepared_op.get("tenant")
            if isinstance(raw_t, str) and raw_t:
                resolved_tenant = raw_t
        if resolved_tenant is None:
            with _OP_CACHE_KEY_TENANTS_LOCK:
                resolved_tenant = _OP_CACHE_KEY_TENANTS.get(key)

        stored = copy.deepcopy(prepared_op)
        with self._lock:
            if key in self._entries:
                self._evict_key_unlocked(key)
            while len(self._entries) >= self._config.operation_cache_max_entries:
                oldest = next(iter(self._entries))
                self._evict_key_unlocked(oldest)
            self._entries[key] = (resolved_tenant, stored)
            if resolved_tenant is not None:
                self._tenant_index.setdefault(resolved_tenant, set()).add(key)
            self._inserts += 1
            return True

    def invalidate(self, key: str) -> bool:
        if not isinstance(key, str) or not key:
            return False
        with self._lock:
            removed = self._evict_key_unlocked(key)
            if removed:
                self._invalidations += 1
            return removed

    def invalidate_tenant(self, tenant: str) -> int:
        if not isinstance(tenant, str) or not tenant:
            return 0
        with self._lock:
            keys = list(self._tenant_index.pop(tenant, ()))
            count = 0
            for key in keys:
                if self._evict_key_unlocked(key):
                    count += 1
            self._invalidations += count
            return count

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "hits": self._hits,
                "misses": self._misses,
                "inserts": self._inserts,
                "invalidations": self._invalidations,
                "entries": len(self._entries),
            }


# ---------------------------------------------------------------------------
# GAP v1.4.1 (`M18`): `[router]` System-1 v2 Config Models (`ADR-054`, `RTE-047`..`051`)
# ---------------------------------------------------------------------------

RouterProviderConfig = Literal[
    "disabled",
    "laya_candle",
    "laya_ort",
    "http_sidecar",
    "receptron_laya",
    "laya_serve",
    "jev",
    "jev_lts",
    "gemini_decision_1",
    "gemini_decisions",
]

VALID_ROUTER_PROVIDERS: frozenset[str] = frozenset(
    (
        "disabled",
        "laya_candle",
        "laya_ort",
        "http_sidecar",
        "receptron_laya",
        "laya_serve",
        "jev",
        "jev_lts",
        "gemini_decision_1",
        "gemini_decisions",
    )
)

_ROUTER_PROVIDER_ALIASES: dict[str, str] = {
    "laya": "laya_serve",
    "laya_v06": "laya_serve",
    "laya_vega": "laya_serve",
    "jev_1_16": "jev_lts",
    "jev_ltsafe": "jev_lts",
    "gemini_decision_2": "gemini_decisions",
}

ROUTER_REMOTE_PROVIDERS: frozenset[str] = frozenset(
    (
        "http_sidecar",
        "receptron_laya",
        "laya_serve",
        "jev",
        "jev_lts",
        "gemini_decision_1",
        "gemini_decisions",
    )
)

ROUTER_DEFAULT_MODELS: dict[str, str] = {
    "receptron_laya": "convaiinnovations/laya",
    "laya_serve": "convaiinnovations/laya",
    "jev": "jev-latest",
    "jev_lts": "jev-1.16.0",
    "gemini_decision_1": "gemini-decision-1",
    "gemini_decisions": "gemini-decision-2",
}

VALID_ROUTER_PQC_TLS_MODES: tuple[str, ...] = (
    "hybrid_preferred",
    "hybrid_strict",
    "classical_only",
)


def normalize_router_provider(raw: str) -> str:
    """Normalizes `[router].provider` and its Rust serde aliases (`ADR-054`)."""
    if not isinstance(raw, str):
        raise ValueError("router.provider must be a string")
    norm = raw.strip().lower()
    norm = _ROUTER_PROVIDER_ALIASES.get(norm, norm)
    if norm not in VALID_ROUTER_PROVIDERS:
        raise ValueError(
            f"router.provider must be one of {sorted(VALID_ROUTER_PROVIDERS)}, got {raw!r}"
        )
    return norm


def router_model_id_prefix(provider: str, model: str | None = None) -> str:
    """Formats the canonical `GAP` System-1 model identifier (`RTE-067`)."""
    norm = normalize_router_provider(provider)
    clean_model = model.strip() if isinstance(model, str) and model.strip() else None
    if norm == "disabled":
        return "none"
    if norm == "laya_candle":
        return "laya-candle"
    if norm == "laya_ort":
        return clean_model or "laya-ort"
    if norm == "http_sidecar":
        return f"http-sidecar:{clean_model}" if clean_model else "http-sidecar"
    if norm == "receptron_laya":
        return f"receptron-laya:{clean_model or ROUTER_DEFAULT_MODELS['receptron_laya']}"
    if norm == "laya_serve":
        return f"laya-serve:{clean_model or ROUTER_DEFAULT_MODELS['laya_serve']}"
    if norm in ("jev", "jev_lts"):
        return f"jev:{clean_model or ROUTER_DEFAULT_MODELS[norm]}"
    return f"gemini:{clean_model or ROUTER_DEFAULT_MODELS[norm]}"


def _validate_router_http_url(url: str) -> None:
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        raise ValueError("router.endpoint must not contain control characters")
    if any(ch.isspace() for ch in url):
        raise ValueError("router.endpoint must not contain whitespace")
    low = url.lower()
    if low.startswith("http://"):
        rest = url[7:]
    elif low.startswith("https://"):
        rest = url[8:]
    else:
        raise ValueError("router.endpoint must start with http:// or https://")
    if not rest or rest.startswith("/"):
        raise ValueError("router.endpoint must contain a valid authority host")
    authority = rest.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if not authority or "@" in authority:
        raise ValueError("router.endpoint must not contain embedded userinfo")


@dataclass(frozen=True)
class RouterSectionConfig:
    """`[router]` discovery-plane System-1 v2 configuration (`ADR-054`, `RTE-047`..`051`)."""

    provider: str = "disabled"
    endpoint: str | None = None
    model: str | None = None
    api_key_secret: str | None = None
    timeout_ms: int = 400
    tls_ca_secret: str | None = None
    use_system_ca_bundle: bool = True
    pqc_tls_mode: str = "hybrid_preferred"
    min_confidence: float | None = None
    max_len: int | None = None

    def normalized_provider(self) -> str:
        return normalize_router_provider(self.provider)

    def resolved_model_id(self) -> str:
        return router_model_id_prefix(self.provider, self.model)

    def validate(self) -> None:
        norm_provider = normalize_router_provider(self.provider)
        if type(self.timeout_ms) is not int or self.timeout_ms < 1:
            raise ValueError("router.timeout_ms must be an integer >= 1")
        if type(self.use_system_ca_bundle) is not bool:
            raise ValueError("router.use_system_ca_bundle must be a bool")
        if not isinstance(self.pqc_tls_mode, str) or (
            self.pqc_tls_mode.strip() not in VALID_ROUTER_PQC_TLS_MODES
        ):
            raise ValueError(
                f"router.pqc_tls_mode must be one of {VALID_ROUTER_PQC_TLS_MODES}"
            )
        if self.min_confidence is not None:
            if isinstance(self.min_confidence, bool) or not isinstance(
                self.min_confidence, (int, float)
            ):
                raise ValueError("router.min_confidence must be a finite number in [0.0, 1.0]")
            mc = float(self.min_confidence)
            if not math.isfinite(mc) or not (0.0 <= mc <= 1.0):
                raise ValueError("router.min_confidence must be finite and within [0.0, 1.0]")
        if self.max_len is not None:
            if type(self.max_len) is not int or not (64 <= self.max_len <= 131_072):
                raise ValueError("router.max_len must be an integer in 64..=131_072")
        if self.endpoint is not None and not isinstance(self.endpoint, str):
            raise ValueError("router.endpoint must be a string")
        ep_clean = self.endpoint.strip() if isinstance(self.endpoint, str) else ""
        if norm_provider in ROUTER_REMOTE_PROVIDERS and not ep_clean:
            raise ValueError(
                f"remote router provider {norm_provider!r} requires a non-empty router.endpoint"
            )
        if self.endpoint is not None:
            if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in self.endpoint):
                raise ValueError("router.endpoint must not contain control characters")
            if ep_clean:
                _validate_router_http_url(ep_clean)


# ---------------------------------------------------------------------------
# GAP v1.5.0 (`M19`): Computer-Use (`browser`, `computer`), Snapshot & Batch Helpers
# ---------------------------------------------------------------------------

CUA_FORBIDDEN_SCHEMES: tuple[str, ...] = ("file:", "javascript:", "data:", "chrome:", "about:")
DEFAULT_CUA_MAX_ACTIONS_PER_SESSION = 100
MAX_CUA_MAX_ACTIONS_PER_SESSION = 10_000
DEFAULT_CUA_MAX_SCREENSHOT_BYTES = 2 * 1024 * 1024
MAX_CUA_MAX_SCREENSHOT_BYTES = 16 * 1024 * 1024
DEFAULT_CUA_SESSION_TIMEOUT_MS = 30_000
MIN_CUA_SESSION_TIMEOUT_MS = 1_000
MAX_CUA_SESSION_TIMEOUT_MS = 300_000
CUA_NORMALIZED_COORD_MAX = 1000

DEFAULT_CUA_DENIED_APPS: frozenset[str] = frozenset(
    (
        "1password",
        "bitwarden",
        "keychain",
        "keepass",
        "keepassxc",
        "dashlane",
        "lastpass",
        "gnome-keyring",
        "kwallet",
        "bash",
        "sh",
        "zsh",
        "fish",
        "powershell",
        "pwsh",
        "cmd",
        "cmd.exe",
        "terminal",
        "iterm",
        "iterm2",
        "alacritty",
        "kitty",
        "wezterm",
    )
)

CUA_SECURE_ROLES: frozenset[str] = frozenset(
    (
        "axsecuretextfield",
        "password",
        "pin",
        "otp",
        "secret",
        "passcode",
        "creditcard",
    )
)

CUA_DESTRUCTIVE_LABEL_TOKENS: frozenset[str] = frozenset(
    (
        "delete",
        "remove",
        "destroy",
        "drop",
        "wipe",
        "format",
        "erase",
        "purge",
        "transfer",
        "wire",
        "pay",
        "purchase",
        "submit order",
        "revoke",
        "reset",
        "terminate",
        "uninstall",
    )
)

CUA_DESTRUCTIVE_HOTKEYS: frozenset[str] = frozenset(
    (
        "cmd+q",
        "ctrl+q",
        "alt+f4",
        "ctrl+alt+delete",
        "cmd+backspace",
        "shift+cmd+backspace",
        "shift+cmd+delete",
        "shift+delete",
        "ctrl+w",
        "cmd+delete",
        "ctrl+shift+delete",
    )
)

_W3C_MODEL_CTX_WIRE_PREFIX = "web" + "m" + "cp"

CUA_BROWSER_OPERATIONS: tuple[str, ...] = (
    "browserSnapshotTree",
    "browserQueryNodes",
    "browserCaptureScreen",
    "browserModelContextListTools",
    "browserNavigate",
    "browserAct",
    "browserTypeSecret",
    "browserModelContextCallTool",
    "browserCompileMacro",
)

CUA_COMPUTER_OPERATIONS: tuple[str, ...] = (
    "computerListWindows",
    "computerSnapshotTree",
    "computerFindNodes",
    "computerCaptureScreen",
    "computerAct",
    "computerTypeSecret",
    "computerPressHotkey",
    "computerCompileMacro",
)

CUA_LIVE_OP_PREFIXES: tuple[str, ...] = ("browser", "computer", "cua", "modelContext")

_CUA_CONTROL_SCHEMES: tuple[str, ...] = ("ws://", "wss://", "http://", "https://")
_CUA_MASKED_VALUE = "[REDACTED_SECRET]"
_CUA_EXECUTION_TIER_LABELS: dict[int, str] = {
    0: "structured_api",
    1: "browser_model_context",
    2: "browser_ax_tree",
    3: "computer_ax_tree",
    4: "screen_capture",
}
_CUA_RAW_SECRET_KEYS: frozenset[str] = frozenset(
    (
        "secret",
        "password",
        "passwd",
        "token",
        "api_key",
        "apikey",
        "bearer",
        "pin",
        "otp",
        "passcode",
        "credential",
    )
)
_CUA_VALID_SECRET_REF_RE = re.compile(
    r"^(?:secret://[A-Za-z0-9._-]+/[A-Za-z0-9._/-]+|env://[A-Za-z_][A-Za-z0-9_]*|file:///[^\s]+)$"
)


class CuaIsolationMode(str, Enum):
    """Isolation boundary for desktop computer-use automation (`CUA-008`)."""

    SANDBOXED = "sandboxed"
    LOCAL_DESKTOP = "local_desktop"


class ComputerDriverKind(str, Enum):
    """OS accessibility driver backend for `protocol = "computer"` (`CUA-009`)."""

    SANDBOXED = "sandboxed"
    MAC_OS_AX = "mac_os_ax"
    LINUX_AT_SPI = "linux_at_spi"
    WINDOWS_UIA = "windows_uia"


def _has_forbidden_cua_scheme(url: str) -> bool:
    lower = url.strip().lower()
    return any(lower.startswith(scheme) for scheme in CUA_FORBIDDEN_SCHEMES)


def _validate_cua_control_url(field_name: str, url: str) -> None:
    if not isinstance(url, str):
        raise ValueError(f"{field_name} must be a string URL (CUA-003)")
    raw = url.strip()
    if not raw or any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in raw):
        raise ValueError(f"{field_name} must be a non-empty URL without whitespace (CUA-003)")
    if _has_forbidden_cua_scheme(raw):
        raise ValueError(f"{field_name} uses a forbidden URL scheme (CUA-003)")
    lower = raw.lower()
    matched = next((s for s in _CUA_CONTROL_SCHEMES if lower.startswith(s)), None)
    if matched is None:
        raise ValueError(
            f"{field_name} must use ws://, wss://, http://, or https:// (CUA-003)"
        )
    rest = raw[len(matched) :]
    if not rest or rest.startswith("/"):
        raise ValueError(f"{field_name} has a malformed URL authority (CUA-003)")
    authority = rest.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if not authority or "@" in authority:
        raise ValueError(
            f"{field_name} must not contain empty authority or embedded credentials (CUA-003)"
        )


def _validate_cua_bounds(
    prefix: str,
    *,
    allow_screenshots: bool,
    max_screenshot_bytes: int,
    max_actions_per_session: int,
    allow_set_of_mark: bool,
    require_approval_for_destructive: bool,
    mask_sensitive_fields: bool,
    session_timeout_ms: int,
    trust: str,
) -> None:
    for bname, bval in (
        ("allow_screenshots", allow_screenshots),
        ("allow_set_of_mark", allow_set_of_mark),
        ("require_approval_for_destructive", require_approval_for_destructive),
        ("mask_sensitive_fields", mask_sensitive_fields),
    ):
        if type(bval) is not bool:
            raise ValueError(f"{prefix}.{bname} must be a bool")
    if (
        type(max_actions_per_session) is not int
        or not (1 <= max_actions_per_session <= MAX_CUA_MAX_ACTIONS_PER_SESSION)
    ):
        raise ValueError(
            f"{prefix}.max_actions_per_session must be in 1..={MAX_CUA_MAX_ACTIONS_PER_SESSION}"
        )
    if (
        type(max_screenshot_bytes) is not int
        or not (1 <= max_screenshot_bytes <= MAX_CUA_MAX_SCREENSHOT_BYTES)
    ):
        raise ValueError(
            f"{prefix}.max_screenshot_bytes must be in 1..={MAX_CUA_MAX_SCREENSHOT_BYTES}"
        )
    if (
        type(session_timeout_ms) is not int
        or not (MIN_CUA_SESSION_TIMEOUT_MS <= session_timeout_ms <= MAX_CUA_SESSION_TIMEOUT_MS)
    ):
        raise ValueError(
            f"{prefix}.session_timeout_ms must be in "
            f"{MIN_CUA_SESSION_TIMEOUT_MS}..={MAX_CUA_SESSION_TIMEOUT_MS}"
        )
    if trust != "T2":
        raise ValueError(f"{prefix}.trust must remain 'T2' for computer-use branches (CUA-002)")


_CUA_APP_SUFFIXES: tuple[str, ...] = (
    ".app",
    ".exe",
    ".bat",
    ".cmd",
    ".sh",
    ".com",
    ".lnk",
    ".desktop",
)


def _normalize_app_token(raw: str) -> str:
    cleaned = raw.strip().lower().rstrip("/\\")
    base = cleaned.replace("\\", "/").rsplit("/", 1)[-1]
    changed = True
    while changed and base:
        changed = False
        for suffix in _CUA_APP_SUFFIXES:
            if base.endswith(suffix):
                base = base[: -len(suffix)]
                changed = True
                break
    return base


def _app_matches_denied(raw: str, denied: frozenset[str] | set[str]) -> str | None:
    norm = _normalize_app_token(raw)
    if norm in denied:
        return norm
    base = raw.strip().lower().rstrip("/\\").replace("\\", "/").rsplit("/", 1)[-1]
    if base in denied:
        return base
    return None


@dataclass
class BrowserBranchConfig:
    """`[branches.<name>]` config for `protocol = "browser"` (`CUA-001`..`CUA-007`)."""

    cdp_endpoint: str
    allowed_hosts: list[str] = field(default_factory=list)
    model_context_enabled: bool = True
    allow_screenshots: bool = False
    max_screenshot_bytes: int = DEFAULT_CUA_MAX_SCREENSHOT_BYTES
    max_actions_per_session: int = DEFAULT_CUA_MAX_ACTIONS_PER_SESSION
    allow_set_of_mark: bool = False
    require_approval_for_destructive: bool = True
    mask_sensitive_fields: bool = True
    session_timeout_ms: int = DEFAULT_CUA_SESSION_TIMEOUT_MS
    trust: str = "T2"

    def validate(self) -> None:
        _validate_cua_control_url("browser.cdp_endpoint", self.cdp_endpoint)
        if not isinstance(self.allowed_hosts, list):
            raise ValueError("browser.allowed_hosts must be a list of host[:port] strings")
        for idx, host in enumerate(self.allowed_hosts):
            if not isinstance(host, str):
                raise ValueError(f"browser.allowed_hosts[{idx}] must be a string")
            trimmed = host.strip()
            if (
                not trimmed
                or any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in trimmed)
                or _has_forbidden_cua_scheme(trimmed)
                or "://" in trimmed
                or "@" in trimmed
                or "/" in trimmed
            ):
                raise ValueError(
                    f"browser.allowed_hosts[{idx}] must be a clean host[:port] (CUA-003)"
                )
        if type(self.model_context_enabled) is not bool:
            raise ValueError("browser.model_context_enabled must be a bool")
        _validate_cua_bounds(
            "browser",
            allow_screenshots=self.allow_screenshots,
            max_screenshot_bytes=self.max_screenshot_bytes,
            max_actions_per_session=self.max_actions_per_session,
            allow_set_of_mark=self.allow_set_of_mark,
            require_approval_for_destructive=self.require_approval_for_destructive,
            mask_sensitive_fields=self.mask_sensitive_fields,
            session_timeout_ms=self.session_timeout_ms,
            trust=self.trust,
        )

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> BrowserBranchConfig:
        if not isinstance(raw, Mapping):
            raise ValueError("browser branch config must be a mapping")
        return cls(
            cdp_endpoint=str(raw.get("cdp_endpoint", raw.get("cdpEndpoint", ""))),
            allowed_hosts=list(raw.get("allowed_hosts", raw.get("allowedHosts", []))),
            model_context_enabled=raw.get(
                "model_context_enabled", raw.get("modelContextEnabled", True)
            ),
            allow_screenshots=raw.get("allow_screenshots", raw.get("allowScreenshots", False)),
            max_screenshot_bytes=raw.get(
                "max_screenshot_bytes",
                raw.get("maxScreenshotBytes", DEFAULT_CUA_MAX_SCREENSHOT_BYTES),
            ),
            max_actions_per_session=raw.get(
                "max_actions_per_session",
                raw.get("maxActionsPerSession", DEFAULT_CUA_MAX_ACTIONS_PER_SESSION),
            ),
            allow_set_of_mark=raw.get("allow_set_of_mark", raw.get("allowSetOfMark", False)),
            require_approval_for_destructive=raw.get(
                "require_approval_for_destructive",
                raw.get("requireApprovalForDestructive", True),
            ),
            mask_sensitive_fields=raw.get(
                "mask_sensitive_fields", raw.get("maskSensitiveFields", True)
            ),
            session_timeout_ms=raw.get(
                "session_timeout_ms",
                raw.get("sessionTimeoutMs", DEFAULT_CUA_SESSION_TIMEOUT_MS),
            ),
            trust=str(raw.get("trust", "T2")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "cdp_endpoint": self.cdp_endpoint,
            "allowed_hosts": list(self.allowed_hosts),
            "model_context_enabled": self.model_context_enabled,
            "allow_screenshots": self.allow_screenshots,
            "max_screenshot_bytes": self.max_screenshot_bytes,
            "max_actions_per_session": self.max_actions_per_session,
            "allow_set_of_mark": self.allow_set_of_mark,
            "require_approval_for_destructive": self.require_approval_for_destructive,
            "mask_sensitive_fields": self.mask_sensitive_fields,
            "session_timeout_ms": self.session_timeout_ms,
            "trust": self.trust,
        }


@dataclass
class ComputerBranchConfig:
    """`[branches.<name>]` config for `protocol = "computer"` (`CUA-001`..`CUA-010`)."""

    isolation: CuaIsolationMode = CuaIsolationMode.SANDBOXED
    driver: ComputerDriverKind = ComputerDriverKind.SANDBOXED
    allow_local_desktop: bool = False
    allowed_apps: list[str] = field(default_factory=list)
    denied_apps: list[str] = field(default_factory=lambda: sorted(DEFAULT_CUA_DENIED_APPS))
    sandbox_endpoint: str | None = None
    allow_screenshots: bool = False
    max_screenshot_bytes: int = DEFAULT_CUA_MAX_SCREENSHOT_BYTES
    max_actions_per_session: int = DEFAULT_CUA_MAX_ACTIONS_PER_SESSION
    allow_set_of_mark: bool = False
    require_approval_for_destructive: bool = True
    mask_sensitive_fields: bool = True
    session_timeout_ms: int = DEFAULT_CUA_SESSION_TIMEOUT_MS
    trust: str = "T2"

    def __post_init__(self) -> None:
        if not isinstance(self.isolation, CuaIsolationMode):
            self.isolation = CuaIsolationMode(self.isolation)
        if not isinstance(self.driver, ComputerDriverKind):
            self.driver = ComputerDriverKind(self.driver)

    def validate(self, profile: str = "dev") -> None:
        if not isinstance(profile, str) or not profile.strip():
            raise ValueError("profile must be a non-empty string")
        profile_norm = profile.strip().lower()
        if type(self.allow_local_desktop) is not bool:
            raise ValueError("computer.allow_local_desktop must be a bool")
        if profile_norm in ("prod", "production") and (
            self.isolation == CuaIsolationMode.LOCAL_DESKTOP or self.allow_local_desktop
        ):
            raise ValueError(
                "local_desktop and allow_local_desktop are forbidden in prod profile (CUA-008)"
            )
        if self.isolation == CuaIsolationMode.LOCAL_DESKTOP and not self.allow_local_desktop:
            raise ValueError(
                "isolation='local_desktop' requires allow_local_desktop=True (CUA-008)"
            )
        if not isinstance(self.allowed_apps, list) or not self.allowed_apps:
            raise ValueError("computer.allowed_apps must be a non-empty list (CUA-008)")
        if not isinstance(self.denied_apps, list):
            raise ValueError("computer.denied_apps must be a list of strings (CUA-008)")

        effective_denied: set[str] = set(DEFAULT_CUA_DENIED_APPS)
        for idx, entry in enumerate(self.denied_apps):
            if not isinstance(entry, str):
                raise ValueError(f"computer.denied_apps[{idx}] must be a string")
            trimmed = entry.strip()
            if not trimmed or "\x00" in trimmed or any(ord(c) < 0x20 for c in trimmed):
                raise ValueError(f"computer.denied_apps[{idx}] must be a valid app name (CUA-008)")
            norm = _normalize_app_token(trimmed)
            effective_denied.add(norm)
            if norm.endswith(".exe"):
                effective_denied.add(norm[:-4])

        for idx, entry in enumerate(self.allowed_apps):
            if not isinstance(entry, str):
                raise ValueError(f"computer.allowed_apps[{idx}] must be a string")
            trimmed = entry.strip()
            if (
                not trimmed
                or "\x00" in trimmed
                or any(ord(c) < 0x20 or ord(c) == 0x7F for c in trimmed)
                or ".." in trimmed
            ):
                raise ValueError(
                    f"computer.allowed_apps[{idx}] must be a clean app identifier (CUA-008)"
                )
            matched = _app_matches_denied(trimmed, effective_denied)
            if matched is not None:
                raise ValueError(
                    f"computer.allowed_apps[{idx}] application '{matched}' is denied by policy "
                    "(CUA-008)"
                )

        if self.sandbox_endpoint is not None:
            _validate_cua_control_url("computer.sandbox_endpoint", self.sandbox_endpoint)

        _validate_cua_bounds(
            "computer",
            allow_screenshots=self.allow_screenshots,
            max_screenshot_bytes=self.max_screenshot_bytes,
            max_actions_per_session=self.max_actions_per_session,
            allow_set_of_mark=self.allow_set_of_mark,
            require_approval_for_destructive=self.require_approval_for_destructive,
            mask_sensitive_fields=self.mask_sensitive_fields,
            session_timeout_ms=self.session_timeout_ms,
            trust=self.trust,
        )

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ComputerBranchConfig:
        if not isinstance(raw, Mapping):
            raise ValueError("computer branch config must be a mapping")
        denied_raw = raw.get("denied_apps", raw.get("deniedApps"))
        denied_apps = (
            list(denied_raw) if denied_raw is not None else sorted(DEFAULT_CUA_DENIED_APPS)
        )
        return cls(
            isolation=CuaIsolationMode(raw.get("isolation", CuaIsolationMode.SANDBOXED.value)),
            driver=ComputerDriverKind(raw.get("driver", ComputerDriverKind.SANDBOXED.value)),
            allow_local_desktop=raw.get(
                "allow_local_desktop", raw.get("allowLocalDesktop", False)
            ),
            allowed_apps=list(raw.get("allowed_apps", raw.get("allowedApps", []))),
            denied_apps=denied_apps,
            sandbox_endpoint=raw.get("sandbox_endpoint", raw.get("sandboxEndpoint")),
            allow_screenshots=raw.get("allow_screenshots", raw.get("allowScreenshots", False)),
            max_screenshot_bytes=raw.get(
                "max_screenshot_bytes",
                raw.get("maxScreenshotBytes", DEFAULT_CUA_MAX_SCREENSHOT_BYTES),
            ),
            max_actions_per_session=raw.get(
                "max_actions_per_session",
                raw.get("maxActionsPerSession", DEFAULT_CUA_MAX_ACTIONS_PER_SESSION),
            ),
            allow_set_of_mark=raw.get("allow_set_of_mark", raw.get("allowSetOfMark", False)),
            require_approval_for_destructive=raw.get(
                "require_approval_for_destructive",
                raw.get("requireApprovalForDestructive", True),
            ),
            mask_sensitive_fields=raw.get(
                "mask_sensitive_fields", raw.get("maskSensitiveFields", True)
            ),
            session_timeout_ms=raw.get(
                "session_timeout_ms",
                raw.get("sessionTimeoutMs", DEFAULT_CUA_SESSION_TIMEOUT_MS),
            ),
            trust=str(raw.get("trust", "T2")),
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "isolation": self.isolation.value,
            "driver": self.driver.value,
            "allow_local_desktop": self.allow_local_desktop,
            "allowed_apps": list(self.allowed_apps),
            "denied_apps": list(self.denied_apps),
            "allow_screenshots": self.allow_screenshots,
            "max_screenshot_bytes": self.max_screenshot_bytes,
            "max_actions_per_session": self.max_actions_per_session,
            "allow_set_of_mark": self.allow_set_of_mark,
            "require_approval_for_destructive": self.require_approval_for_destructive,
            "mask_sensitive_fields": self.mask_sensitive_fields,
            "session_timeout_ms": self.session_timeout_ms,
            "trust": self.trust,
        }
        if self.sandbox_endpoint is not None:
            out["sandbox_endpoint"] = self.sandbox_endpoint
        return out


def execution_tier_priority(protocol_tag: str, op_name: str) -> int:
    """Orders tool-routing priority across CUA vs structured APIs (`0..4`, `CUA-015`)."""
    op = op_name.strip().rsplit(".", 1)[-1]
    op_lower = op.lower()
    proto = protocol_tag.strip().lower()
    if proto in ("browser", "computer") and op_lower.endswith("capturescreen"):
        return 4
    if (proto in ("", "browser") and op_lower.startswith(_W3C_MODEL_CTX_WIRE_PREFIX)) or (
        proto == "browser"
        and (
            op_lower.endswith(("listtools", "calltool"))
            or op_lower.startswith(("browsermodelcontext", "modelcontext"))
        )
    ):
        return 1
    if proto == "browser":
        return 2
    if proto == "computer":
        return 3
    return 0


def execution_tier_label(tier: int) -> str:
    """Returns canonical execution tier label for tier priority `0..4` (`CUA-015`)."""
    if tier not in _CUA_EXECUTION_TIER_LABELS:
        raise ValueError(f"unsupported execution tier priority: {tier!r}")
    return _CUA_EXECUTION_TIER_LABELS[tier]


def is_cua_live_operation(op_name: str, protocol_tag: str = "") -> bool:
    """Returns `True` when an operation is a live browser/desktop action (`CUA-007`, `CUA-014`)."""
    proto = protocol_tag.strip().lower()
    if proto in ("browser", "computer", "cua"):
        return True
    op_lower = op_name.strip().rsplit(".", 1)[-1].lower()
    if not op_lower:
        return False
    return op_lower.startswith(
        tuple(p.lower() for p in CUA_LIVE_OP_PREFIXES)
    ) or op_lower.startswith(_W3C_MODEL_CTX_WIRE_PREFIX)


class CuaKillSwitch:
    """Thread-safe cooperative kill switch checked before every CUA action (`CUA-010`)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._triggered = False
        self._reason = ""

    def trigger(self, reason: str = "CUA kill switch triggered") -> None:
        with self._lock:
            self._triggered = True
            self._reason = str(reason or "CUA kill switch triggered")

    def is_triggered(self) -> bool:
        with self._lock:
            return self._triggered

    def check(self) -> None:
        with self._lock:
            if self._triggered:
                raise NgcError("CANCELLED", self._reason or "CUA kill switch triggered")


class CuaSessionBudget:
    """Thread-safe CUA session action and deadline budget (`CUA-010`)."""

    def __init__(
        self,
        max_actions: int = DEFAULT_CUA_MAX_ACTIONS_PER_SESSION,
        timeout_ms: int = DEFAULT_CUA_SESSION_TIMEOUT_MS,
        *,
        kill_switch: CuaKillSwitch | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if type(max_actions) is not int or not (1 <= max_actions <= MAX_CUA_MAX_ACTIONS_PER_SESSION):
            raise ValueError(f"max_actions must be in 1..={MAX_CUA_MAX_ACTIONS_PER_SESSION}")
        if type(timeout_ms) is not int or timeout_ms < 1:
            raise ValueError("timeout_ms must be a positive integer")
        self.max_actions = max_actions
        self.timeout_ms = timeout_ms
        self._kill_switch = kill_switch
        self._clock = clock if clock is not None else time.monotonic
        self._started_at = float(self._clock())
        self._used = 0
        self._lock = threading.Lock()

    @property
    def used(self) -> int:
        with self._lock:
            return self._used

    @property
    def remaining(self) -> int:
        with self._lock:
            return max(0, self.max_actions - self._used)

    def consume(self, count: int = 1) -> int:
        if type(count) is not int or count < 1:
            raise NgcError("INVALID_ARGUMENT", "consume count must be a positive integer")
        if self._kill_switch is not None:
            self._kill_switch.check()
        with self._lock:
            elapsed_ms = (float(self._clock()) - self._started_at) * 1000.0
            if elapsed_ms >= float(self.timeout_ms):
                raise NgcError("DEADLINE_EXCEEDED", "CUA session deadline exceeded (CUA-010)")
            if self._used + count > self.max_actions:
                raise NgcError(
                    "RESOURCE_EXHAUSTED",
                    f"CUA action budget exhausted ({self.max_actions} max, CUA-010)",
                )
            self._used += count
            return self._used


def _clamp_norm_coord(ratio: float) -> int:
    if not math.isfinite(ratio) or ratio <= 0.0:
        return 0
    if ratio >= 1.0:
        return CUA_NORMALIZED_COORD_MAX
    return max(0, min(CUA_NORMALIZED_COORD_MAX, int(round(ratio * CUA_NORMALIZED_COORD_MAX))))


def normalize_cua_bounds(
    x: float,
    y: float,
    width: float,
    height: float,
    viewport_w: float,
    viewport_h: float,
) -> dict[str, int]:
    """Normalizes pixel coordinates into `[0..1000]` viewport-relative integer bounds (`CUA-007`)."""
    vw = float(viewport_w) if math.isfinite(viewport_w) and viewport_w > 0.0 else 1.0
    vh = float(viewport_h) if math.isfinite(viewport_h) and viewport_h > 0.0 else 1.0
    return {
        "x": _clamp_norm_coord(float(x) / vw),
        "y": _clamp_norm_coord(float(y) / vh),
        "width": _clamp_norm_coord(float(width) / vw),
        "height": _clamp_norm_coord(float(height) / vh),
    }


_CUA_SENSITIVE_LABEL_TOKENS: frozenset[str] = frozenset(
    (
        "axsecuretextfield",
        "password",
        "passcode",
        "pin",
        "otp",
        "onetimecode",
        "secret",
        "cvv",
        "cvc",
        "ssn",
        "apikey",
        "creditcard",
        "token",
    )
)
_CUA_SENSITIVE_EXACT_CODES: frozenset[str] = frozenset(
    (
        "currentpassword",
        "newpassword",
        "onetimecode",
        "ccnumber",
        "cccsc",
        "ccexpiration",
        "axsecuretextfield",
        "password",
        "passcode",
        "creditcard",
        "apikey",
    )
)
_CUA_MAX_AX_DEPTH = 64


def _norm_sec_token(val: Any) -> str:
    if not isinstance(val, str):
        return ""
    return val.strip().lower().replace("-", "").replace("_", "").replace(" ", "")


def _extract_sec_words(val: Any) -> set[str]:
    if not isinstance(val, str) or not val.strip():
        return set()
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", val)
    return {tok for tok in re.split(r"[^a-z0-9]+", spaced.lower()) if tok}


def _text_has_sensitive_token(val: Any) -> bool:
    norm = _norm_sec_token(val)
    if not norm:
        return False
    if norm in _CUA_SENSITIVE_EXACT_CODES or norm in CUA_SECURE_ROLES:
        return True
    if any(
        sub in norm
        for sub in ("axsecuretextfield", "password", "passcode", "onetimecode", "creditcard", "apikey")
    ):
        return True
    words = _extract_sec_words(val)
    return bool(words & _CUA_SENSITIVE_LABEL_TOKENS)


def is_cua_sensitive_node(node: dict[str, Any]) -> bool:
    """Returns `True` if an AX node represents password, PIN, OTP, card, or secret input (`CUA-005`)."""
    if not isinstance(node, dict):
        return False
    if bool(node.get("isSecure") or node.get("is_secure") or node.get("sensitive")):
        return True
    for key in (
        "role",
        "inputType",
        "input_type",
        "autocomplete",
        "name",
        "label",
        "title",
        "placeholder",
        "ariaLabel",
        "aria_label",
    ):
        if _text_has_sensitive_token(node.get(key)):
            return True
    return False


def _spotlight_text(value: str, *, source: str, redactor: GapRedactor) -> str:
    return wrap_untrusted_envelope(source, redactor.redact_text(value))


def _sanitize_ax_nodes(
    raw_nodes: Any,
    *,
    clean_source: str,
    mask_sensitive: bool,
    redactor: GapRedactor,
    include_set_of_mark: bool,
    interactive_entries: list[tuple[str, dict[str, Any]]],
    depth: int,
    max_depth: int,
) -> list[dict[str, Any]]:
    if depth > max_depth:
        raise NgcError(
            "INVALID_ARGUMENT",
            f"AX tree depth exceeds max_depth={max_depth} (CUA-002)",
        )
    if not isinstance(raw_nodes, list):
        return []
    sanitized_nodes: list[dict[str, Any]] = []
    for raw_node in raw_nodes:
        if not isinstance(raw_node, dict):
            continue
        node = dict(raw_node)
        sensitive = is_cua_sensitive_node(node)
        node["sensitive"] = sensitive
        if sensitive and "isSecure" in node:
            node["isSecure"] = True
        if mask_sensitive and sensitive:
            node["masked"] = True
            if "value" in node and node["value"] is not None:
                node["value"] = _CUA_MASKED_VALUE
            if "text" in node and node["text"] is not None:
                node["text"] = _CUA_MASKED_VALUE
        else:
            node["masked"] = False
            if isinstance(node.get("value"), str):
                node["value"] = _spotlight_text(
                    node["value"], source=clean_source, redactor=redactor
                )
            if isinstance(node.get("text"), str):
                node["text"] = _spotlight_text(
                    node["text"], source=clean_source, redactor=redactor
                )
        for field_name in ("title", "name", "label", "description"):
            if isinstance(node.get(field_name), str):
                node[field_name] = _spotlight_text(
                    node[field_name], source=clean_source, redactor=redactor
                )
        if "children" in node and isinstance(node["children"], list):
            node["children"] = _sanitize_ax_nodes(
                node["children"],
                clean_source=clean_source,
                mask_sensitive=mask_sensitive,
                redactor=redactor,
                include_set_of_mark=include_set_of_mark,
                interactive_entries=interactive_entries,
                depth=depth + 1,
                max_depth=max_depth,
            )
        sanitized_nodes.append(node)
        if include_set_of_mark and bool(node.get("interactive")):
            nid = str(node.get("nodeId") or node.get("node_id") or "")
            interactive_entries.append((nid, node))
    return sanitized_nodes


def mask_and_spotlight_ax_tree(
    snapshot: dict[str, Any],
    *,
    source: str,
    mask_sensitive: bool = True,
    redactor: GapRedactor | None = None,
    include_set_of_mark: bool = False,
    max_depth: int = _CUA_MAX_AX_DEPTH,
) -> dict[str, Any]:
    """Masks sensitive AX node values and wraps untrusted text in spotlight delimiters (`CUA-002`, `CUA-005`)."""
    out = copy.deepcopy(snapshot) if isinstance(snapshot, dict) else {}
    sec_redactor = redactor if redactor is not None else GapRedactor()
    clean_source = source.strip() if isinstance(source, str) and source.strip() else "cua"

    if isinstance(out.get("url"), str):
        out["url"] = _spotlight_text(out["url"], source=clean_source, redactor=sec_redactor)

    interactive_entries: list[tuple[str, dict[str, Any]]] = []
    if "nodes" in out and isinstance(out.get("nodes"), list):
        if isinstance(out.get("title"), str):
            out["title"] = _spotlight_text(out["title"], source=clean_source, redactor=sec_redactor)
        out["nodes"] = _sanitize_ax_nodes(
            out["nodes"],
            clean_source=clean_source,
            mask_sensitive=mask_sensitive,
            redactor=sec_redactor,
            include_set_of_mark=include_set_of_mark,
            interactive_entries=interactive_entries,
            depth=0,
            max_depth=max_depth,
        )
    elif any(k in out for k in ("role", "name", "label", "value", "text", "children")):
        sanitized_root = _sanitize_ax_nodes(
            [out],
            clean_source=clean_source,
            mask_sensitive=mask_sensitive,
            redactor=sec_redactor,
            include_set_of_mark=include_set_of_mark,
            interactive_entries=interactive_entries,
            depth=0,
            max_depth=max_depth,
        )
        if sanitized_root and isinstance(sanitized_root[0], dict):
            out = sanitized_root[0]
    elif isinstance(out.get("title"), str):
        out["title"] = _spotlight_text(out["title"], source=clean_source, redactor=sec_redactor)

    if include_set_of_mark:
        interactive_entries.sort(key=lambda item: item[0])
        out["setOfMark"] = [
            {
                "markId": idx + 1,
                "nodeId": nid,
                "role": str(node.get("role", "")),
                "bounds": copy.deepcopy(node.get("bounds")),
            }
            for idx, (nid, node) in enumerate(interactive_entries)
        ]

    return out


def _pre_mask_diff_node(node: dict[str, Any], _depth: int = 0) -> dict[str, Any]:
    cloned = copy.deepcopy(node)
    if is_cua_sensitive_node(cloned):
        cloned["sensitive"] = True
        cloned["masked"] = True
        if "value" in cloned and cloned["value"] is not None:
            cloned["value"] = _CUA_MASKED_VALUE
        if "text" in cloned and cloned["text"] is not None:
            cloned["text"] = _CUA_MASKED_VALUE
    if isinstance(cloned.get("children"), list):
        if _depth < _CUA_MAX_AX_DEPTH:
            cloned["children"] = [
                _pre_mask_diff_node(ch, _depth + 1) if isinstance(ch, dict) else ch
                for ch in cloned["children"]
            ]
        else:
            cloned["children"] = []
    return cloned


def compute_ax_tree_diff(
    prev_snapshot: dict[str, Any], curr_snapshot: dict[str, Any]
) -> dict[str, Any]:
    """Computes an incremental AX diff keyed by `nodeId` (`CUA-013`)."""

    def _collect_nodes(
        raw_nodes: Any,
        indexed: dict[str, dict[str, Any]],
        depth: int,
    ) -> None:
        if depth > _CUA_MAX_AX_DEPTH or not isinstance(raw_nodes, list):
            return
        for node in raw_nodes:
            if not isinstance(node, dict):
                continue
            nid = node.get("nodeId") if "nodeId" in node else node.get("node_id")
            if isinstance(nid, str) and nid:
                indexed[nid] = _pre_mask_diff_node(node, depth)
            if "children" in node and isinstance(node["children"], list):
                _collect_nodes(node["children"], indexed, depth + 1)

    prev_map: dict[str, dict[str, Any]] = {}
    curr_map: dict[str, dict[str, Any]] = {}
    if isinstance(prev_snapshot, dict):
        _collect_nodes(prev_snapshot.get("nodes"), prev_map, 0)
    if isinstance(curr_snapshot, dict):
        _collect_nodes(curr_snapshot.get("nodes"), curr_map, 0)

    added: list[dict[str, Any]] = []
    changed: list[dict[str, Any]] = []
    for nid in sorted(curr_map.keys()):
        curr_node = curr_map[nid]
        if nid not in prev_map:
            added.append(curr_node)
        elif jcs_dumps(prev_map[nid]) != jcs_dumps(curr_node):
            changed.append(curr_node)

    removed = [nid for nid in sorted(prev_map.keys()) if nid not in curr_map]
    base_id = (
        prev_snapshot.get("snapshotId") or prev_snapshot.get("snapshot_id") or ""
        if isinstance(prev_snapshot, dict)
        else ""
    )
    next_id = (
        curr_snapshot.get("snapshotId") or curr_snapshot.get("snapshot_id") or ""
        if isinstance(curr_snapshot, dict)
        else ""
    )
    return {
        "baseSnapshotId": str(base_id),
        "nextSnapshotId": str(next_id),
        "added": added,
        "removed": removed,
        "changed": changed,
    }


def check_model_context_permissions_policy(header_value: str | None) -> bool:
    """Evaluates HTTP `Permissions-Policy` header for `navigator.modelContext` (`tools`) (`CUA-004`)."""
    if header_value is None:
        return True
    for directive in str(header_value).split(","):
        trimmed = directive.strip()
        if not trimmed:
            continue
        if "=" not in trimmed:
            if trimmed.lower() == "tools":
                return False
            continue
        key, rhs = trimmed.split("=", 1)
        if key.strip().lower() != "tools":
            continue
        val = rhs.strip()
        if val == "*":
            continue
        if val.startswith("(") and val.endswith(")"):
            if not val[1:-1].strip():
                return False
            continue
        return False
    return True


_CUA_HOTKEY_MODIFIER_ALIASES: dict[str, str] = {
    "command": "cmd",
    "meta": "cmd",
    "super": "cmd",
    "win": "cmd",
    "windows": "cmd",
    "cmd": "cmd",
    "control": "ctrl",
    "ctrl": "ctrl",
    "option": "alt",
    "opt": "alt",
    "alt": "alt",
    "shift": "shift",
}
_CUA_HOTKEY_MODIFIER_ORDER: tuple[str, ...] = ("ctrl", "alt", "shift", "cmd")
_CUA_HOTKEY_KEY_ALIASES: dict[str, str] = {
    "del": "delete",
    "delete": "delete",
    "bksp": "backspace",
    "backspace": "backspace",
    "esc": "escape",
    "escape": "escape",
}


def _canonicalize_hotkey(raw: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return ""
    mods: set[str] = set()
    primaries: list[str] = []
    for part in re.split(r"[+\-]", raw):
        tok = part.strip().lower()
        if not tok:
            continue
        if tok in _CUA_HOTKEY_MODIFIER_ALIASES:
            mods.add(_CUA_HOTKEY_MODIFIER_ALIASES[tok])
        else:
            primaries.append(_CUA_HOTKEY_KEY_ALIASES.get(tok, tok))
    ordered_mods = [m for m in _CUA_HOTKEY_MODIFIER_ORDER if m in mods]
    return "+".join([*ordered_mods, *primaries])


def _matches_destructive_label(label: str) -> bool:
    lower = label.strip().lower()
    if not lower:
        return False
    for token in CUA_DESTRUCTIVE_LABEL_TOKENS:
        if " " in token:
            if token in lower:
                return True
        elif re.search(rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])", lower):
            return True
    return False


def validate_cua_action_gate(
    *,
    label: str = "",
    hotkey: str = "",
    destructive_hint: bool = False,
    consequential_hint: bool = False,
    untrusted_content: bool = True,
    state_changing: bool = False,
    external_egress: bool = False,
    require_approval_for_destructive: bool = True,
    approval_proof: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
    pubkey_bytes: bytes | None = None,
    caller_id: str | None = None,
    expected_operation: str = "evaluateCuaActionGate",
    expected_args: dict[str, Any] | None = None,
    expected_tenant_id: str | None = None,
    expected_target_branch: str | None = None,
    max_approval_ttl_ms: int = DEFAULT_MAX_APPROVAL_TTL_MS,
    require_v2: bool = True,
    replay_guard: Any | None = None,
    require_verified_signature: bool = True,
) -> dict[str, Any]:
    """Enforces `CUA-006` ApprovalProof (`gap-approval-v2` by default), four-eyes & Rule-of-Two escalation."""
    norm_hotkey = _canonicalize_hotkey(hotkey)
    is_destructive = bool(
        destructive_hint
        or consequential_hint
        or _matches_destructive_label(label)
        or (norm_hotkey and norm_hotkey in CUA_DESTRUCTIVE_HOTKEYS)
    )
    tainted_dataflow = bool(untrusted_content and (state_changing or external_egress))
    requires_approval = bool(
        (is_destructive and require_approval_for_destructive) or tainted_dataflow
    )

    approval_id: str | None = None
    used_v2 = False
    if requires_approval:
        idem = idempotency_key.strip() if isinstance(idempotency_key, str) else ""
        if not idem:
            raise NgcError(
                "APPROVAL_REQUIRED",
                "destructive or Rule-of-Two escalated CUA action requires non-empty idempotency_key "
                "(CUA-006)",
            )
        if not isinstance(approval_proof, dict):
            raise NgcError(
                "APPROVAL_REQUIRED",
                "destructive or Rule-of-Two escalated CUA action requires ApprovalProof (CUA-006)",
            )
        aid = approval_proof.get("approvalId") or approval_proof.get("approval_id")
        decided_by = approval_proof.get("decidedBy") or approval_proof.get("decided_by")
        decided_at = approval_proof.get("decidedAt")
        if decided_at is None:
            decided_at = approval_proof.get("decided_at")
        sig = approval_proof.get("signature")
        if not (
            isinstance(aid, str)
            and aid.strip()
            and isinstance(decided_by, str)
            and decided_by.strip()
            and decided_at is not None
            and isinstance(sig, str)
            and sig.strip()
        ):
            raise NgcError(
                "APPROVAL_REQUIRED",
                "ApprovalProof is missing required metadata (CUA-006)",
            )
        if (
            isinstance(caller_id, str)
            and caller_id.strip()
            and decided_by.strip() == caller_id.strip()
        ):
            raise NgcError(
                "APPROVAL_REQUIRED",
                "four-eyes violation: decidedBy cannot match caller_id (CUA-006)",
            )
        used_v2 = bool(
            require_v2
            or approval_proof.get("version") == "v2"
            or approval_proof.get("domain") == "gap-approval-v2"
        )
        if require_verified_signature:
            if not isinstance(pubkey_bytes, (bytes, bytearray)) or len(pubkey_bytes) != 32:
                raise NgcError(
                    "APPROVAL_REQUIRED",
                    "verified CUA approval requires 32-byte Ed25519 pubkey_bytes (CUA-006)",
                )
            if used_v2:
                if not (
                    isinstance(expected_tenant_id, str)
                    and expected_tenant_id.strip()
                    and isinstance(expected_target_branch, str)
                    and expected_target_branch.strip()
                ):
                    raise NgcError(
                        "APPROVAL_REQUIRED",
                        "gap-approval-v2 requires expected_tenant_id and expected_target_branch (CUA-006)",
                    )
                verified = verify_approval_proof_v2(
                    approval_proof,
                    bytes(pubkey_bytes),
                    expected_tenant_id=expected_tenant_id,
                    expected_target_branch=expected_target_branch,
                    expected_operation=expected_operation,
                    expected_args=expected_args,
                    expected_idempotency_key=idem,
                    max_approval_ttl_ms=max_approval_ttl_ms,
                    replay_guard=replay_guard,
                )
            else:
                verified = verify_approval_proof(
                    approval_proof,
                    bytes(pubkey_bytes),
                    expected_operation=expected_operation,
                    expected_args=expected_args,
                    expected_idempotency_key=idem,
                    replay_guard=replay_guard,
                )
            if not verified:
                raise NgcError(
                    "APPROVAL_REQUIRED",
                    "invalid, expired, mismatched, or replayed ApprovalProof Ed25519 signature (CUA-006)",
                )
        approval_id = aid.strip()

    return {
        "allowed": True,
        "destructive": is_destructive,
        "ruleOfTwoEscalation": tainted_dataflow,
        "taintedDataflow": tainted_dataflow,
        "requiresApproval": requires_approval,
        "approvalId": approval_id,
        "approvalVersion": ("v2" if used_v2 else "v1") if requires_approval else None,
    }


def _scan_raw_secrets(obj: Any, *, allow_secret_ref: bool = True) -> None:
    if isinstance(obj, Mapping):
        for raw_k, raw_v in obj.items():
            key_norm = str(raw_k).strip().lower()
            if key_norm in _CUA_RAW_SECRET_KEYS:
                if raw_v is not None:
                    if isinstance(raw_v, str):
                        if raw_v.strip() and not (
                            allow_secret_ref and _CUA_VALID_SECRET_REF_RE.match(raw_v.strip())
                        ):
                            raise NgcError(
                                "INVALID_ARGUMENT",
                                f"macro step must use SecretRef instead of raw '{raw_k}' literal "
                                "(CUA-005, CUA-012)",
                            )
                    elif isinstance(raw_v, (int, float, bool)) or bool(raw_v):
                        raise NgcError(
                            "INVALID_ARGUMENT",
                            f"macro step must use SecretRef instead of raw '{raw_k}' literal "
                            "(CUA-005, CUA-012)",
                        )
            elif isinstance(raw_v, (Mapping, list)):
                _scan_raw_secrets(raw_v, allow_secret_ref=allow_secret_ref)
    elif isinstance(obj, list):
        for item in obj:
            _scan_raw_secrets(item, allow_secret_ref=allow_secret_ref)


def compile_cua_macro(
    kind: str,
    trace: list[dict[str, Any]],
    *,
    macro_id: str | None = None,
) -> dict[str, Any]:
    """Compiles a verified browser/computer action trace into a deterministic macro (`CUA-012`)."""
    kind_norm = kind.strip().lower() if isinstance(kind, str) else ""
    if kind_norm not in ("browser", "computer"):
        raise NgcError("INVALID_ARGUMENT", "macro kind must be 'browser' or 'computer' (CUA-012)")
    if not isinstance(trace, list) or not trace:
        raise NgcError("INVALID_ARGUMENT", "macro trace must be a non-empty list (CUA-012)")

    compiled_steps: list[dict[str, Any]] = []
    any_approval = False
    secret_ops = ("browserTypeSecret", "computerTypeSecret")

    for idx, entry in enumerate(trace):
        if not isinstance(entry, Mapping):
            raise NgcError("INVALID_ARGUMENT", f"trace step {idx} must be a dict")
        verified = entry.get("verified", True)
        if verified is not True:
            raise NgcError("INVALID_ARGUMENT", f"trace step {idx} is not verified (CUA-012)")
        op = entry.get("op")
        if not isinstance(op, str) or not op.strip():
            raise NgcError("INVALID_ARGUMENT", f"trace step {idx} missing non-empty op")
        op_clean = op.strip()

        _scan_raw_secrets(entry, allow_secret_ref=True)

        value_is_secret = bool(entry.get("valueIsSecret") or entry.get("value_is_secret"))
        is_secret_step = value_is_secret or op_clean in secret_ops
        raw_secret_ref = entry.get("secretRef")
        if raw_secret_ref is None:
            raw_secret_ref = entry.get("secret_ref")
        secret_ref: str | None = None
        literal_value = entry.get("literalValue", entry.get("literal_value"))

        if is_secret_step:
            if not isinstance(raw_secret_ref, str) or not _CUA_VALID_SECRET_REF_RE.match(
                raw_secret_ref.strip()
            ):
                raise NgcError(
                    "INVALID_ARGUMENT",
                    f"secret trace step {idx} must carry a valid SecretRef (CUA-005, CUA-012)",
                )
            if literal_value is not None:
                raise NgcError(
                    "INVALID_ARGUMENT",
                    f"secret trace step {idx} must not include literalValue (CUA-005, CUA-012)",
                )
            secret_ref = raw_secret_ref.strip()
        elif isinstance(raw_secret_ref, str) and raw_secret_ref.strip():
            if not _CUA_VALID_SECRET_REF_RE.match(raw_secret_ref.strip()):
                raise NgcError(
                    "INVALID_ARGUMENT",
                    f"trace step {idx} carries invalid SecretRef syntax (CUA-005, CUA-012)",
                )
            secret_ref = raw_secret_ref.strip()

        label_text = str(entry.get("label") or "")
        hotkey_text = str(entry.get("hotkey") or "")
        destructive = bool(
            entry.get("destructive")
            or entry.get("requiresApproval")
            or _matches_destructive_label(label_text)
            or _canonicalize_hotkey(hotkey_text) in CUA_DESTRUCTIVE_HOTKEYS
        )
        if destructive:
            any_approval = True

        step_obj: dict[str, Any] = {
            "index": idx,
            "op": op_clean,
            "requiresApproval": destructive,
        }
        for opt_key, camel_key in (
            ("nodeId", "nodeId"),
            ("node_id", "nodeId"),
            ("action", "action"),
            ("url", "url"),
            ("hotkey", "hotkey"),
            ("appId", "appId"),
            ("app_id", "appId"),
        ):
            if entry.get(opt_key) is not None and camel_key not in step_obj:
                step_obj[camel_key] = entry[opt_key]
        if secret_ref is not None:
            step_obj["secretRef"] = secret_ref
        if literal_value is not None:
            step_obj["literalValue"] = literal_value
        compiled_steps.append(step_obj)

    digest = blake3_hash(jcs_dumps({"kind": kind_norm, "steps": compiled_steps}).encode("utf-8")).hex()
    final_macro_id = (
        macro_id.strip()
        if isinstance(macro_id, str) and macro_id.strip()
        else f"macro-{digest[:16]}"
    )
    return {
        "macroId": final_macro_id,
        "kind": kind_norm,
        "digestBlake3": digest,
        "trustTier": "T2",
        "requiresApproval": any_approval,
        "cacheable": False,
        "steps": compiled_steps,
    }


def _clamp_som_bounds(bounds: Any) -> Any:
    if not isinstance(bounds, Mapping):
        return copy.deepcopy(bounds)
    clamped: dict[str, Any] = copy.deepcopy(dict(bounds))
    for axis in ("x", "y", "width", "height"):
        if axis in clamped:
            raw_v = clamped[axis]
            if isinstance(raw_v, (int, float)) and not isinstance(raw_v, bool) and math.isfinite(
                float(raw_v)
            ):
                clamped[axis] = max(0, min(CUA_NORMALIZED_COORD_MAX, int(round(float(raw_v)))))
            else:
                clamped[axis] = 0
    return clamped


def format_bounded_screenshot_result(
    *,
    image_bytes: bytes,
    viewport_w: int,
    viewport_h: int,
    allow_screenshots: bool,
    max_screenshot_bytes: int = DEFAULT_CUA_MAX_SCREENSHOT_BYTES,
    set_of_mark: list[dict[str, Any]] | None = None,
    allow_set_of_mark: bool = False,
    media_type: str = "image/png",
) -> dict[str, Any]:
    """Validates screenshot opt-in + byte cap and formats non-cacheable result (`CUA-007`)."""
    if not allow_screenshots:
        raise NgcError("PERMISSION_DENIED", "screenshots are disabled for this CUA branch (CUA-007)")
    if not isinstance(image_bytes, (bytes, bytearray)):
        raise NgcError("INVALID_ARGUMENT", "image_bytes must be bytes")
    raw = bytes(image_bytes)
    if not raw:
        raise NgcError("INVALID_ARGUMENT", "image_bytes must be non-empty (CUA-007)")
    if (
        type(max_screenshot_bytes) is not int
        or not (1 <= max_screenshot_bytes <= MAX_CUA_MAX_SCREENSHOT_BYTES)
    ):
        raise NgcError(
            "INVALID_ARGUMENT",
            f"max_screenshot_bytes must be in 1..={MAX_CUA_MAX_SCREENSHOT_BYTES} (CUA-007)",
        )
    if type(viewport_w) is not int or viewport_w <= 0 or type(viewport_h) is not int or viewport_h <= 0:
        raise NgcError("INVALID_ARGUMENT", "viewport_w and viewport_h must be positive integers")
    if len(raw) > max_screenshot_bytes:
        raise NgcError(
            "PERMISSION_DENIED",
            f"screenshot size {len(raw)} exceeds max_screenshot_bytes={max_screenshot_bytes} "
            "(CUA-007)",
        )
    sanitized_som: list[dict[str, Any]] = []
    if set_of_mark is not None:
        if not allow_set_of_mark:
            raise NgcError(
                "PERMISSION_DENIED",
                "Set-of-Mark overlays are disabled for this CUA branch (CUA-007)",
            )
        for mark in set_of_mark:
            if not isinstance(mark, Mapping):
                continue
            item = copy.deepcopy(dict(mark))
            if "bounds" in item:
                item["bounds"] = _clamp_som_bounds(item["bounds"])
            sanitized_som.append(item)
    return {
        "mediaType": media_type,
        "dataBase64": base64.b64encode(raw).decode("ascii"),
        "byteLen": len(raw),
        "blake3": blake3_hash(raw).hex(),
        "width": viewport_w,
        "height": viewport_h,
        "coordRange": [0, CUA_NORMALIZED_COORD_MAX],
        "cacheable": False,
        "cacheControl": "no-store",
        "setOfMark": sanitized_som,
    }


class SnapshotCacheEnvelope:
    """BLAKE3-verified atomic `SnapshotCache` persistence envelope (`OPS-054`, `M19`)."""

    @staticmethod
    def build(
        key: dict[str, Any],
        payload: dict[str, Any],
        *,
        mac_key: bytes | None = None,
        key_id: str | None = "tenant-salt-v1",
    ) -> dict[str, Any]:
        return build_snapshot_cache_envelope(key, payload, mac_key=mac_key, key_id=key_id)

    @staticmethod
    def verify(
        envelope: dict[str, Any],
        expected_digest: str | None = None,
        *,
        mac_key: bytes | None = None,
    ) -> bool:
        if not isinstance(envelope, dict):
            return False
        digest = expected_digest
        if digest is None:
            raw_pb3 = envelope.get("payload_blake3")
            if not isinstance(raw_pb3, str) or not raw_pb3.strip():
                return False
            digest = raw_pb3
        return verify_snapshot_cache_envelope(envelope, digest, mac_key=mac_key)

    @classmethod
    def save_atomic(
        cls,
        path: str | Path,
        key: dict[str, Any],
        payload: dict[str, Any],
        *,
        mac_key: bytes | None = None,
        key_id: str | None = "tenant-salt-v1",
    ) -> dict[str, Any]:
        target = Path(path)
        if target.is_symlink():
            raise ValueError("refusing to overwrite symlinked snapshot cache path")
        target.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            os.chmod(target.parent, 0o700)
        envelope = cls.build(key, payload, mac_key=mac_key, key_id=key_id)
        data = (jcs_dumps(envelope) + "\n").encode("utf-8")
        tmp_path = target.with_name(f".{target.name}.tmp.{os.getpid()}.{threading.get_ident()}")
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            if os.name == "posix":
                os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, target)
            if os.name == "posix":
                os.chmod(target, 0o600)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise
        return envelope

    @classmethod
    def load_verified(
        cls,
        path: str | Path,
        *,
        expected_digest: str | None = None,
        mac_key: bytes | None = None,
    ) -> dict[str, Any]:
        target = Path(path)
        if target.is_symlink():
            raise ValueError("refusing to load symlinked snapshot cache file")
        try:
            raw_text = target.read_text(encoding="utf-8")
            envelope = json.loads(raw_text)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"corrupt or unreadable snapshot cache file: {exc}") from exc
        if not isinstance(envelope, dict) or not cls.verify(
            envelope, expected_digest=expected_digest, mac_key=mac_key
        ):
            raise ValueError("snapshot cache envelope BLAKE3/MAC verification failed (fail-closed)")
        return envelope


class TenantMicroBatchCoalescer:
    """Tenant-isolated read batch coalescer keyed by `(tenant, op_key)` (`RUN-105`)."""

    def __init__(self, config: MicroBatchConfig | None = None) -> None:
        cfg = config if config is not None else MicroBatchConfig(enabled=True)
        cfg.validate()
        self.config = cfg
        self._lock = threading.Lock()
        self._partitions: dict[tuple[str, str], list[Any]] = {}
        self._total_pending = 0
        self._submitted = 0
        self._coalesced = 0
        self._batches_dispatched = 0
        self._rejected_full = 0

    def submit(self, tenant_id: str, op_key: str, item: Any) -> dict[str, Any]:
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            raise NgcError("INVALID_ARGUMENT", "tenant_id must be non-empty")
        if not isinstance(op_key, str) or not op_key.strip():
            raise NgcError("INVALID_ARGUMENT", "op_key must be non-empty")
        key = (tenant_id.strip(), op_key.strip())
        with self._lock:
            if self._total_pending >= self.config.ring_capacity:
                self._rejected_full += 1
                raise NgcError(
                    "RESOURCE_EXHAUSTED",
                    "micro-batch ring capacity exceeded",
                    retryable=True,
                    retry_after_ms=1,
                )
            bucket = self._partitions.setdefault(key, [])
            bucket.append(copy.deepcopy(item))
            self._total_pending += 1
            self._submitted += 1
            return {
                "tenant": key[0],
                "opKey": key[1],
                "partitionQueued": len(bucket),
                "totalPending": self._total_pending,
            }

    def drain_partition(self, tenant_id: str, op_key: str) -> list[Any]:
        key = (tenant_id.strip(), op_key.strip())
        batch_cap = self.config.max_batch if self.config.enabled else 1
        with self._lock:
            bucket = self._partitions.get(key)
            if not bucket:
                return []
            batch = bucket[:batch_cap]
            del bucket[:batch_cap]
            if not bucket:
                del self._partitions[key]
            self._total_pending -= len(batch)
            self._batches_dispatched += 1
            self._coalesced += max(0, len(batch) - 1)
            return batch

    def drain_all(self) -> list[tuple[str, str, list[Any]]]:
        batch_cap = self.config.max_batch if self.config.enabled else 1
        out: list[tuple[str, str, list[Any]]] = []
        with self._lock:
            for tenant_id, op_key in sorted(self._partitions.keys()):
                bucket = self._partitions[(tenant_id, op_key)]
                while bucket:
                    chunk = bucket[:batch_cap]
                    del bucket[:batch_cap]
                    self._total_pending -= len(chunk)
                    self._batches_dispatched += 1
                    self._coalesced += max(0, len(chunk) - 1)
                    out.append((tenant_id, op_key, chunk))
            self._partitions.clear()
        return out

    def metrics(self) -> dict[str, int]:
        with self._lock:
            return {
                "submitted": self._submitted,
                "coalesced": self._coalesced,
                "batchesDispatched": self._batches_dispatched,
                "rejectedFull": self._rejected_full,
                "pending": self._total_pending,
                "activePartitions": len(self._partitions),
            }


# ===========================================================================
# GAP v2.0.0 / v2.0.1 (`Milestone M21`, `OPT-001`..`OPT-016`, `ADR-057`..`ADR-059`)
# Adaptive Hardware-Symbiotic Engine & Zero-Trust Negative-Only Filters
# ===========================================================================

MAX_FILTER_BYTES = 4 * 1024 * 1024
DEFAULT_SEMI_JOIN_SELECTIVITY_THRESHOLD = 0.20
DEFAULT_ENGINE_BLOOM_FPR = 0.01
DEFAULT_ENGINE_MAX_BLOOM_BYTES = 262_144
MIN_ENGINE_BLOOM_BYTES = 1_024

_U64_MASK = 0xFFFF_FFFF_FFFF_FFFF
_U32_MASK = 0xFFFF_FFFF
_DEFAULT_SBBF_SEED = 0x9E37_79B9_7F4A_7C15
_SBBF_MAGIC = b"GSBF"
_SBBF_VERSION = 1
_SBBF_HEADER_LEN = 20
_SBBF_BLOCK_BYTES = 32
_MAX_SBBF_BLOCKS = (MAX_FILTER_BYTES - _SBBF_HEADER_LEN) // _SBBF_BLOCK_BYTES
_SBBF_SALT: tuple[int, ...] = (
    0x47B6_137B,
    0x4497_4D91,
    0x8824_AD5B,
    0xA2B7_289D,
    0x7054_95C7,
    0x2DF1_424B,
    0x9EFC_4947,
    0x5C6B_FB31,
)


def _splitmix64(x: int) -> int:
    x = (x + 0x9E37_79B9_7F4A_7C15) & _U64_MASK
    x = ((x ^ (x >> 30)) * 0xBF58_476D_1CE4_E5B9) & _U64_MASK
    x = ((x ^ (x >> 27)) * 0x94D0_49BB_1331_11EB) & _U64_MASK
    return (x ^ (x >> 31)) & _U64_MASK


def _folded_mul64(a: int, b: int) -> int:
    prod = (a & _U64_MASK) * (b & _U64_MASK)
    return ((prod & _U64_MASK) ^ ((prod >> 64) & _U64_MASK)) & _U64_MASK


def _hash_bytes_salted_u64(data: bytes, seed: int = _DEFAULT_SBBF_SEED) -> int:
    n = len(data)
    state = _splitmix64((seed ^ n) & _U64_MASK)
    full_end = (n // 8) * 8
    for off in range(0, full_end, 8):
        word = struct.unpack_from("<Q", data, off)[0]
        state = _folded_mul64(
            state ^ ((word + 0x9E37_79B9_7F4A_7C15) & _U64_MASK),
            0xA076_1D64_78BD_642F,
        )
    if full_end < n:
        tail = data[full_end:] + b"\x00" * (8 - (n - full_end))
        word = struct.unpack("<Q", tail)[0]
        state = _folded_mul64(state ^ word, 0xE703_7ED1_A0B4_28DB)
    rot_len = ((n << 17) | (n >> 47)) & _U64_MASK
    return _splitmix64(state ^ rot_len)


def _sbbf_block_index(hash_val: int, block_count: int) -> int:
    hi = (hash_val >> 32) & _U32_MASK
    return ((hi * block_count) >> 32) & _U32_MASK


def _sbbf_mask(hash_val: int) -> tuple[int, ...]:
    x = hash_val & _U32_MASK
    return tuple(1 << (((x * salt) & _U32_MASK) >> 27) for salt in _SBBF_SALT)


def _tenant_scoped_bytes(tenant_id: str, key: bytes | str) -> bytes:
    raw_tenant = (tenant_id or "default").encode("utf-8")
    raw_key = key.encode("utf-8") if isinstance(key, str) else bytes(key)
    return struct.pack("<I", len(raw_tenant)) + raw_tenant + b"\x00" + raw_key


class VectorQuantMode(StrEnum):
    """Configured vector quantization strategy (`[engine].quantized_vector_mode`, `OPT-007`, `OPT-010`)."""

    AUTO = "auto"
    FLOAT32 = "float32"
    SQ8 = "sq8"
    BINARY_1BIT = "binary_1bit"


class SimdTier(StrEnum):
    """Detected host CPU SIMD capability tier (`OPT-006`, `ADR-058`)."""

    SCALAR = "scalar"
    NEON = "neon"
    NEON_DOTPROD = "neon_dotprod"
    AVX2 = "avx2"
    AVX512_VNNI = "avx512_vnni"


PEER_TRANSPORT_KINDS: tuple[str, ...] = ("grpc", "http", "unix", "stdio", "ssh")
MIN_PEER_IDLE_TTL_MS = 1_000
MAX_PEER_IDLE_TTL_MS = 86_400_000
MAX_PEER_U32 = 4_294_967_295
_BRANCH_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,62}$")
_SECRET_REF_PROVIDER_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_SECRET_REF_ENV_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_SSH_SHELL_METACHARS: frozenset[str] = frozenset(";|&$`<>()\\'\"*?[]{}~!")


def _is_control_char(ch: str) -> bool:
    return unicodedata.category(ch) == "Cc"


def _toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def _toml_str_list(values: Iterable[str]) -> str:
    return "[" + ", ".join(_toml_str(v) for v in values) + "]"


def _validate_branch_id(branch_id: Any) -> None:
    if not isinstance(branch_id, str) or not _BRANCH_ID_RE.fullmatch(branch_id):
        raise ValueError(
            f"branches.id invalid: {branch_id!r}; expected 2..=63 chars matching ^[a-z][a-z0-9_-]{{1,62}}$"
        )


def _validate_secret_ref(
    field_name: str, value: Any, *, prefix: str = "branches.peer"
) -> None:
    if (
        not isinstance(value, str)
        or not value
        or any(ch.isspace() or _is_control_char(ch) for ch in value)
    ):
        raise ValueError(
            f"{prefix}.{field_name}: invalid SecretRef; "
            "must be non-empty without whitespace or control characters (INV-15)"
        )
    if value.startswith("secret://"):
        rest = value[len("secret://") :]
        if "/" not in rest:
            raise ValueError(
                f"{prefix}.{field_name}: secret:// ref must have form secret://<provider>/<name>"
            )
        provider, name = rest.split("/", 1)
        if (
            not _SECRET_REF_PROVIDER_RE.fullmatch(provider)
            or not name
            or name.startswith("/")
            or ".." in name
        ):
            raise ValueError(
                f"{prefix}.{field_name}: invalid secret:// provider or name"
            )
        return
    if value.startswith("env://"):
        var = value[len("env://") :]
        if not _SECRET_REF_ENV_RE.fullmatch(var):
            raise ValueError(
                f"{prefix}.{field_name}: env:// ref variable must match ^[A-Z_][A-Z0-9_]*$"
            )
        return
    if value.startswith("file:///"):
        fpath = value[len("file:///") :]
        if not fpath or ".." in fpath:
            raise ValueError(
                f"{prefix}.{field_name}: file:/// ref must be a non-empty path without '..'"
            )
        return
    raise ValueError(
        f"{prefix}.{field_name}: unsupported SecretRef scheme; "
        "expected secret://<provider>/<name>, env://<VAR>, or file:///<abs_path>"
    )


def _is_peer_hex64(value: str) -> bool:
    return len(value) == 64 and all(ch in "0123456789abcdefABCDEF" for ch in value)


def _is_peer_loopback_url(url: str) -> bool:
    import ipaddress
    from urllib.parse import urlsplit

    host = (urlsplit(url).hostname or "").strip().rstrip(".").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _check_ssh_peer_file_path(field_name: str, value: Any, *, forbid_comma: bool) -> None:
    if (
        not isinstance(value, str)
        or not value.startswith("/")
        or value.startswith("-")
        or any(seg == ".." for seg in value.split("/"))
        or any(ch.isspace() or _is_control_char(ch) for ch in value)
        or (forbid_comma and "," in value)
    ):
        extra = ", or `,`" if forbid_comma else ""
        raise ValueError(
            f"branches.peer.{field_name}: must be an absolute path without leading `-`, "
            f"`..` segments, whitespace, control characters{extra} (FED-022, TM-08)"
        )


@dataclass
class PeerBranchConfig:
    """Validated `[branches.peer]` / `[[federation.peers]]` config matching `gap-core` `d39280a` (`FED-002`, `FED-020`..`FED-022`)."""

    transport: str = "http"
    endpoint: str = ""
    trust: str | None = None
    allow_insecure: bool = False
    max_in_flight: int | None = None
    max_batch_size: int | None = None
    args: list[str] = field(default_factory=list)
    sha256: str | None = None
    idle_ttl_ms: int | None = None
    ssh_identity_file: str | None = None
    ssh_known_hosts_file: str | None = None
    needs_end_user_delegation: bool = False
    resource_indicator: str | None = None
    tls_ca_secret: str | None = None
    tls_cert_secret: str | None = None
    tls_key_secret: str | None = None
    pinned_spiffe_id: str | None = None

    def normalized_transport(self) -> str:
        return str(self.transport or "").strip().lower()

    def effective_trust(self) -> str:
        if self.trust is not None:
            norm_trust = str(self.trust).strip().upper()
            if norm_trust not in ("T0", "T1", "T2"):
                raise ValueError(
                    f"branches.trust invalid: {self.trust!r}; expected 'T0', 'T1', or 'T2'"
                )
            return norm_trust
        return "T2"

    def _reject_unsupported(self, transport: str, checks: list[tuple[str, bool]]) -> None:
        for fname, present in checks:
            if present:
                raise ValueError(
                    f"branches.peer.{fname}: unsupported for transport = \"{transport}\" (FED-020..FED-022)"
                )

    def _check_idle_ttl(self) -> None:
        if self.idle_ttl_ms is None:
            return
        if isinstance(self.idle_ttl_ms, bool) or not isinstance(self.idle_ttl_ms, int):
            raise ValueError(
                f"branches.peer.idle_ttl_ms must be an integer within {MIN_PEER_IDLE_TTL_MS}..={MAX_PEER_IDLE_TTL_MS}"
            )
        if not (MIN_PEER_IDLE_TTL_MS <= self.idle_ttl_ms <= MAX_PEER_IDLE_TTL_MS):
            raise ValueError(
                f"branches.peer.idle_ttl_ms must be within {MIN_PEER_IDLE_TTL_MS}..={MAX_PEER_IDLE_TTL_MS} "
                f"(got {self.idle_ttl_ms})"
            )

    def validate(self, profile: str = "dev") -> None:
        from urllib.parse import urlsplit

        norm_profile = str(profile or "dev").strip().lower()
        t = self.normalized_transport()
        if t not in PEER_TRANSPORT_KINDS:
            raise ValueError(
                f"branches.peer.transport invalid: {self.transport!r}; expected one of {PEER_TRANSPORT_KINDS}"
            )
        self.effective_trust()
        for fname, val in (
            ("max_in_flight", self.max_in_flight),
            ("max_batch_size", self.max_batch_size),
        ):
            if val is not None:
                if (
                    isinstance(val, bool)
                    or not isinstance(val, int)
                    or not (1 <= val <= MAX_PEER_U32)
                ):
                    raise ValueError(
                        f"branches.peer.{fname} must be an integer within 1..={MAX_PEER_U32}"
                    )
        if self.resource_indicator is not None and (
            not isinstance(self.resource_indicator, str)
            or not self.resource_indicator.strip()
            or any(ch.isspace() or _is_control_char(ch) for ch in self.resource_indicator)
        ):
            raise ValueError(
                "branches.peer.resource_indicator must be a non-empty URI without whitespace or control characters"
            )
        if self.needs_end_user_delegation and not (
            isinstance(self.resource_indicator, str) and self.resource_indicator.strip()
        ):
            raise ValueError(
                "branches.peer.resource_indicator: needs_end_user_delegation = true requires a non-empty RFC 8707 resource_indicator"
            )
        for sfname, sval in (
            ("tls_ca_secret", self.tls_ca_secret),
            ("tls_cert_secret", self.tls_cert_secret),
            ("tls_key_secret", self.tls_key_secret),
        ):
            if sval is not None:
                _validate_secret_ref(sfname, sval)
        if (self.tls_cert_secret is not None) != (self.tls_key_secret is not None):
            raise ValueError(
                "branches.peer.tls_cert_secret: tls_cert_secret and tls_key_secret must either both be set or both omitted (INV-15)"
            )
        if self.pinned_spiffe_id is not None and (
            not isinstance(self.pinned_spiffe_id, str)
            or not self.pinned_spiffe_id.strip()
            or any(ch.isspace() or _is_control_char(ch) for ch in self.pinned_spiffe_id)
        ):
            raise ValueError(
                "branches.peer.pinned_spiffe_id must be a non-empty URI without whitespace or control characters"
            )

        ep = str(self.endpoint or "")
        if t in ("grpc", "http"):
            parts = urlsplit(ep)
            if (
                parts.scheme.lower() not in ("http", "https")
                or not parts.hostname
                or "@" in parts.netloc
                or any(ch.isspace() or _is_control_char(ch) for ch in ep)
            ):
                raise ValueError(
                    "branches.peer.endpoint: must be an http:// or https:// URL without embedded credentials (INV-15)"
                )
            if parts.scheme.lower() == "http" and not self.allow_insecure:
                raise ValueError(
                    "branches.peer.endpoint: cleartext http:// peer endpoint requires allow_insecure = true (FED-008)"
                )
            if norm_profile == "prod" and self.allow_insecure and not _is_peer_loopback_url(ep):
                raise ValueError(
                    'branches.peer.allow_insecure: allow_insecure = true on non-loopback peer is forbidden when profile = "prod" (FED-008)'
                )
            self._reject_unsupported(
                t,
                [
                    ("args", bool(self.args)),
                    ("sha256", self.sha256 is not None),
                    ("idle_ttl_ms", self.idle_ttl_ms is not None),
                    ("ssh_identity_file", self.ssh_identity_file is not None),
                    ("ssh_known_hosts_file", self.ssh_known_hosts_file is not None),
                ],
            )
            return

        if t == "unix":
            parsed = parse_endpoint_uri(ep)
            if parsed.scheme != EndpointScheme.UNIX:
                raise ValueError(
                    'branches.peer.endpoint: transport = "unix" requires a unix:///path/to.sock endpoint (FED-020)'
                )
            self._reject_unsupported(
                t,
                [
                    ("tls_ca_secret", self.tls_ca_secret is not None),
                    ("tls_cert_secret", self.tls_cert_secret is not None),
                    ("tls_key_secret", self.tls_key_secret is not None),
                    ("pinned_spiffe_id", self.pinned_spiffe_id is not None),
                    ("sha256", self.sha256 is not None),
                    ("ssh_identity_file", self.ssh_identity_file is not None),
                    ("ssh_known_hosts_file", self.ssh_known_hosts_file is not None),
                    ("idle_ttl_ms", self.idle_ttl_ms is not None),
                    ("args", bool(self.args)),
                ],
            )
            return

        if t == "stdio":
            parsed = parse_endpoint_uri(ep)
            if (
                parsed.scheme not in (EndpointScheme.STDIO, EndpointScheme.EXEC)
                or parsed.host is not None
                or not (parsed.path or "").startswith("/")
            ):
                raise ValueError(
                    'branches.peer.endpoint: transport = "stdio" requires a stdio:///abs/path or exec:///abs/path endpoint (FED-021)'
                )
            if not isinstance(self.sha256, str) or not _is_peer_hex64(self.sha256):
                raise ValueError(
                    'branches.peer.sha256: transport = "stdio" requires the pinned sha256 of the executable (64 hex characters) (FED-021)'
                )
            for idx, arg in enumerate(self.args):
                if not isinstance(arg, str) or any(ch in arg for ch in ("\0", "\r", "\n")):
                    raise ValueError(
                        f"branches.peer.args[{idx}]: stdio argument must not contain NUL, CR, or LF bytes (FED-021)"
                    )
            self._check_idle_ttl()
            self._reject_unsupported(
                t,
                [
                    ("tls_ca_secret", self.tls_ca_secret is not None),
                    ("tls_cert_secret", self.tls_cert_secret is not None),
                    ("tls_key_secret", self.tls_key_secret is not None),
                    ("pinned_spiffe_id", self.pinned_spiffe_id is not None),
                    ("ssh_identity_file", self.ssh_identity_file is not None),
                    ("ssh_known_hosts_file", self.ssh_known_hosts_file is not None),
                ],
            )
            return

        # t == "ssh"
        parsed = parse_endpoint_uri(ep)
        if parsed.scheme != EndpointScheme.SSH:
            raise ValueError(
                'branches.peer.endpoint: transport = "ssh" requires an ssh://[user@]host[:port][/path] endpoint (FED-022)'
            )
        if not parsed.path and not self.args:
            raise ValueError(
                'branches.peer.args: transport = "ssh" requires either an endpoint path executable or non-empty args (FED-022)'
            )
        for idx, arg in enumerate(self.args):
            if (
                not isinstance(arg, str)
                or not arg
                or ".." in arg
                or any(
                    ch.isspace() or _is_control_char(ch) or ch in _SSH_SHELL_METACHARS
                    for ch in arg
                )
            ):
                raise ValueError(
                    f"branches.peer.args[{idx}]: ssh argument must be non-empty without whitespace, "
                    "control characters, shell metacharacters, or `..` (FED-022, TM-08)"
                )
            if not parsed.path and idx == 0 and arg.startswith("-"):
                raise ValueError(
                    "branches.peer.args[0]: leading '-' option injection is forbidden when endpoint omits a path (FED-022, TM-08)"
                )
        self._check_idle_ttl()
        if self.ssh_identity_file is not None:
            _check_ssh_peer_file_path("ssh_identity_file", self.ssh_identity_file, forbid_comma=False)
        if self.ssh_known_hosts_file is not None:
            _check_ssh_peer_file_path("ssh_known_hosts_file", self.ssh_known_hosts_file, forbid_comma=True)
        self._reject_unsupported(
            t,
            [
                ("tls_ca_secret", self.tls_ca_secret is not None),
                ("tls_cert_secret", self.tls_cert_secret is not None),
                ("tls_key_secret", self.tls_key_secret is not None),
                ("pinned_spiffe_id", self.pinned_spiffe_id is not None),
                ("sha256", self.sha256 is not None),
            ],
        )

    def to_toml_lines(self, branch_id: str, *, profile: str = "dev") -> list[str]:
        _validate_branch_id(branch_id)
        self.validate(profile=profile)
        t = self.normalized_transport()
        eff_trust = self.effective_trust()
        lines = [
            "[[branches]]",
            f"id = {_toml_str(branch_id)}",
            'protocol = "peer"',
            f'trust = "{eff_trust}"',
            "",
            "[branches.peer]",
            f'transport = "{t}"',
            f"endpoint = {_toml_str(self.endpoint)}",
        ]
        if t in ("http", "grpc") and self.allow_insecure:
            lines.append("allow_insecure = true")
        if self.max_in_flight is not None:
            lines.append(f"max_in_flight = {self.max_in_flight}")
        if self.max_batch_size is not None:
            lines.append(f"max_batch_size = {self.max_batch_size}")
        if self.args:
            lines.append(f"args = {_toml_str_list(self.args)}")
        if self.sha256 is not None:
            lines.append(f"sha256 = {_toml_str(self.sha256.lower())}")
        if self.idle_ttl_ms is not None:
            lines.append(f"idle_ttl_ms = {self.idle_ttl_ms}")
        if self.ssh_identity_file is not None:
            lines.append(f"ssh_identity_file = {_toml_str(self.ssh_identity_file)}")
        if self.ssh_known_hosts_file is not None:
            lines.append(f"ssh_known_hosts_file = {_toml_str(self.ssh_known_hosts_file)}")
        if self.needs_end_user_delegation:
            lines.append("needs_end_user_delegation = true")
        if self.resource_indicator is not None:
            lines.append(f"resource_indicator = {_toml_str(self.resource_indicator)}")
        if self.tls_ca_secret is not None:
            lines.append(f"tls_ca_secret = {_toml_str(self.tls_ca_secret)}")
        if self.tls_cert_secret is not None:
            lines.append(f"tls_cert_secret = {_toml_str(self.tls_cert_secret)}")
        if self.tls_key_secret is not None:
            lines.append(f"tls_key_secret = {_toml_str(self.tls_key_secret)}")
        if self.pinned_spiffe_id is not None:
            lines.append(f"pinned_spiffe_id = {_toml_str(self.pinned_spiffe_id)}")
        lines.append("")
        return lines


CLI_OP_KINDS: tuple[str, ...] = ("query", "mutation")
CLI_SIDE_EFFECT_KINDS: tuple[str, ...] = ("none", "reversible", "irreversible")
_CLI_OP_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


@dataclass
class CliOperationConfig:
    """Validated `[[branches.cli.operations]]` entry matching `gap-core/src/config/branches_v12.rs` (`CMP-060`)."""

    name: str
    kind: str = "query"
    side_effect: str = "none"
    args: list[str] = field(default_factory=list)
    description: str | None = None
    idempotent: bool = False
    supports_dry_run: bool = False
    timeout_ms: int | None = None

    def validate(self, idx: int = 0) -> None:
        if not isinstance(self.name, str) or not _CLI_OP_NAME_RE.fullmatch(self.name):
            raise ValueError(
                f"branches.cli.operations[{idx}].name invalid; expected ^[A-Za-z_][A-Za-z0-9_]{{0,63}}$"
            )
        norm_kind = str(self.kind or "").strip().lower()
        if norm_kind not in CLI_OP_KINDS:
            raise ValueError(
                f"branches.cli.operations[{idx}].kind invalid; expected one of {CLI_OP_KINDS}"
            )
        norm_se = str(self.side_effect or "").strip().lower()
        if norm_se not in CLI_SIDE_EFFECT_KINDS:
            raise ValueError(
                f"branches.cli.operations[{idx}].side_effect invalid; expected one of {CLI_SIDE_EFFECT_KINDS}"
            )
        if not isinstance(self.args, list):
            raise ValueError(f"branches.cli.operations[{idx}].args must be a list of strings")
        for aidx, tok in enumerate(self.args):
            if not isinstance(tok, str) or any(ch in tok for ch in ("\0", "\r", "\n")):
                raise ValueError(
                    f"branches.cli.operations[{idx}].args[{aidx}] must be a string without NUL, CR, or LF"
                )
        if self.description is not None and (
            not isinstance(self.description, str)
            or any(_is_control_char(ch) for ch in self.description)
        ):
            raise ValueError(
                f"branches.cli.operations[{idx}].description must not contain control characters"
            )
        if not isinstance(self.idempotent, bool):
            raise ValueError(f"branches.cli.operations[{idx}].idempotent must be a boolean")
        if not isinstance(self.supports_dry_run, bool):
            raise ValueError(f"branches.cli.operations[{idx}].supports_dry_run must be a boolean")
        if self.timeout_ms is not None and (
            isinstance(self.timeout_ms, bool)
            or not isinstance(self.timeout_ms, int)
            or self.timeout_ms < 1
        ):
            raise ValueError(
                f"branches.cli.operations[{idx}].timeout_ms must be an integer >= 1"
            )


@dataclass
class CliBranchConfig:
    """Validated `[branches.cli]` config matching `gap-core/src/config/branches_v12.rs::check_cli` (`CMP-060`, `SEC-061`)."""

    command: str
    sha256: str
    trust: str | None = None
    schema_sdl_path: str | None = None
    schema_sdl: str | None = None
    env_allowlist: list[str] = field(default_factory=list)
    gateway_auth_secret: str | None = None
    operations: list[CliOperationConfig] = field(default_factory=list)

    def effective_trust(self) -> str:
        if self.trust is not None:
            norm_trust = str(self.trust).strip().upper()
            if norm_trust not in ("T0", "T1", "T2"):
                raise ValueError(
                    f"branches.trust invalid: {self.trust!r}; expected 'T0', 'T1', or 'T2'"
                )
            return norm_trust
        return "T1"

    def validate(self) -> None:
        self.effective_trust()
        if (
            not isinstance(self.command, str)
            or not self.command.startswith("/")
            or any(_is_control_char(ch) for ch in self.command)
        ):
            raise ValueError(
                "branches.cli.command must be an absolute executable path without control characters (SEC-061)"
            )
        if not isinstance(self.sha256, str) or not _is_peer_hex64(self.sha256):
            raise ValueError(
                "branches.cli.sha256 must be the pinned 64-hex-character digest of the executable (SEC-061)"
            )
        if self.schema_sdl_path is not None and (
            not isinstance(self.schema_sdl_path, str)
            or not self.schema_sdl_path
            or self.schema_sdl_path.startswith("/")
            or "\\" in self.schema_sdl_path
            or any(seg == ".." for seg in self.schema_sdl_path.split("/"))
            or any(_is_control_char(ch) for ch in self.schema_sdl_path)
        ):
            raise ValueError(
                "branches.cli.schema_sdl_path must be a relative path without '..', backslashes, or control characters"
            )
        if self.schema_sdl is not None and (
            not isinstance(self.schema_sdl, str) or "\0" in self.schema_sdl
        ):
            raise ValueError("branches.cli.schema_sdl must be a string without NUL bytes")
        if not isinstance(self.env_allowlist, list):
            raise ValueError("branches.cli.env_allowlist must be a list of env var names")
        for idx, key in enumerate(self.env_allowlist):
            if not isinstance(key, str) or not _SECRET_REF_ENV_RE.fullmatch(key):
                raise ValueError(
                    f"branches.cli.env_allowlist[{idx}] must match ^[A-Z_][A-Z0-9_]*$"
                )
        if self.gateway_auth_secret is not None:
            _validate_secret_ref(
                "gateway_auth_secret", self.gateway_auth_secret, prefix="branches.cli"
            )
        if not isinstance(self.operations, list) or not self.operations:
            raise ValueError(
                "branches.cli.operations requires at least one allow-listed operation"
            )
        seen: set[str] = set()
        for idx, op in enumerate(self.operations):
            op.validate(idx)
            if op.name in seen:
                raise ValueError(
                    f"branches.cli.operations[{idx}].name duplicate CLI operation `{op.name}`"
                )
            seen.add(op.name)

    def to_toml_lines(self, branch_id: str) -> list[str]:
        _validate_branch_id(branch_id)
        self.validate()
        eff_trust = self.effective_trust()
        lines = [
            "[[branches]]",
            f"id = {_toml_str(branch_id)}",
            'protocol = "cli"',
            f'trust = "{eff_trust}"',
            "",
            "[branches.cli]",
            f"command = {_toml_str(self.command)}",
            f"sha256 = {_toml_str(self.sha256.lower())}",
        ]
        if self.schema_sdl_path is not None:
            lines.append(f"schema_sdl_path = {_toml_str(self.schema_sdl_path)}")
        if self.schema_sdl is not None:
            lines.append(f"schema_sdl = {_toml_str(self.schema_sdl)}")
        if self.env_allowlist:
            lines.append(f"env_allowlist = {_toml_str_list(self.env_allowlist)}")
        if self.gateway_auth_secret is not None:
            lines.append(f"gateway_auth_secret = {_toml_str(self.gateway_auth_secret)}")
        lines.append("")
        for op in self.operations:
            lines.extend(
                [
                    "[[branches.cli.operations]]",
                    f"name = {_toml_str(op.name)}",
                    f'kind = "{op.kind.strip().lower()}"',
                    f'side_effect = "{op.side_effect.strip().lower()}"',
                    f"args = {_toml_str_list(op.args)}",
                ]
            )
            if op.description is not None:
                lines.append(f"description = {_toml_str(op.description)}")
            if op.idempotent:
                lines.append("idempotent = true")
            if op.supports_dry_run:
                lines.append("supports_dry_run = true")
            if op.timeout_ms is not None:
                lines.append(f"timeout_ms = {op.timeout_ms}")
            lines.append("")
        return lines


def build_infitrans_cli_branch_config(
    command: str,
    sha256: str,
    *,
    trust: str = "T1",
) -> CliBranchConfig:
    """Builds the canonical 4-operation `CliBranchConfig` for `infitrans-peer-stdio` (`protocol = "cli"`)."""
    sdl = (
        "type CliLanguage {\n"
        "  code: String!\n"
        "  name: String!\n"
        "  nativeName: String!\n"
        "  script: String!\n"
        "  hasSpaces: Boolean!\n"
        "  flagEmoji: String!\n"
        "}\n"
        "type CliDomain {\n"
        "  code: String!\n"
        "  name: String!\n"
        "  preserveEnglishTerms: Boolean!\n"
        "  builtInTermsCount: Int!\n"
        "}\n"
        "type CliModelRoute {\n"
        "  sourceLang: String!\n"
        "  targetLang: String!\n"
        "  domain: String!\n"
        "  model: String!\n"
        "  defaultModel: String!\n"
        "  isOverride: Boolean!\n"
        "}\n"
        "type CliDomainDecision {\n"
        "  domain: String!\n"
        "  confidence: Float!\n"
        "  scoresJson: String!\n"
        "  outputTokens: Int!\n"
        "}\n"
        "type Query {\n"
        "  cliListLanguages(code: String): [CliLanguage!]! @cost(weight: 1)\n"
        "  cliListDomains(code: String): [CliDomain!]! @cost(weight: 1)\n"
        '  cliResolveModelRoute(sourceLang: String!, targetLang: String!, domain: String = "general"): CliModelRoute! @cost(weight: 1)\n'
        "  cliDecideDomain(text: String!): CliDomainDecision! @cost(weight: 1)\n"
        "}\n"
    )
    return CliBranchConfig(
        command=command,
        sha256=sha256,
        trust=trust,
        schema_sdl=sdl,
        operations=[
            CliOperationConfig(
                name="cliListLanguages",
                kind="query",
                side_effect="none",
                args=["cli", "list-languages", "--code", "{code}"],
                description="List supported InfiTrans languages via sandboxed CLI adapter.",
                idempotent=True,
                timeout_ms=5_000,
            ),
            CliOperationConfig(
                name="cliListDomains",
                kind="query",
                side_effect="none",
                args=["cli", "list-domains", "--code", "{code}"],
                description="List supported InfiTrans translation domains via sandboxed CLI adapter.",
                idempotent=True,
                timeout_ms=5_000,
            ),
            CliOperationConfig(
                name="cliResolveModelRoute",
                kind="query",
                side_effect="none",
                args=[
                    "cli",
                    "resolve-route",
                    "--source",
                    "{sourceLang}",
                    "--target",
                    "{targetLang}",
                    "--domain",
                    "{domain}",
                ],
                description="Resolve active InfiTrans model route via sandboxed CLI adapter (domain defaults to 'general').",
                idempotent=True,
                timeout_ms=5_000,
            ),
            CliOperationConfig(
                name="cliDecideDomain",
                kind="query",
                side_effect="none",
                args=["cli", "decide-domain", "--text", "{text}"],
                description="Deterministic zero-token domain classification via sandboxed CLI adapter (plain text without leading '-' or control chars per CMP-060).",
                idempotent=True,
                timeout_ms=5_000,
            ),
        ],
    )


@dataclass(frozen=True)
class AdaptiveEngineConfig:
    """Validated `[engine]` adaptive-engine configuration matching `gap-core::config::AdaptiveEngineConfig`."""

    bloom_semi_join: bool = True
    idempotency_shield: bool = True
    quantized_vector_mode: str = "auto"
    redactor_automaton: bool = True
    cedar_bitset_eval: bool = True
    slot_pool_ring: bool = True
    semi_join_selectivity_threshold: float = DEFAULT_SEMI_JOIN_SELECTIVITY_THRESHOLD
    bloom_fpr: float = DEFAULT_ENGINE_BLOOM_FPR
    max_bloom_bytes: int = DEFAULT_ENGINE_MAX_BLOOM_BYTES

    def normalized_quant_mode(self) -> VectorQuantMode:
        raw = str(self.quantized_vector_mode).strip().lower()
        return VectorQuantMode(raw)

    def validate(self) -> None:
        for flag_name in (
            "bloom_semi_join",
            "idempotency_shield",
            "redactor_automaton",
            "cedar_bitset_eval",
            "slot_pool_ring",
        ):
            if not isinstance(getattr(self, flag_name), bool):
                raise ValueError(f"engine.{flag_name} must be a boolean")
        try:
            self.normalized_quant_mode()
        except ValueError as exc:
            raise ValueError(
                f"engine.quantized_vector_mode invalid: {self.quantized_vector_mode!r}; "
                "expected one of 'auto', 'float32', 'sq8', 'binary_1bit'"
            ) from exc
        sel = self.semi_join_selectivity_threshold
        if isinstance(sel, bool) or not isinstance(sel, (int, float)) or not math.isfinite(float(sel)):
            raise ValueError("engine.semi_join_selectivity_threshold must be a finite float within 0.0..=1.0")
        if not (0.0 <= float(sel) <= 1.0):
            raise ValueError("engine.semi_join_selectivity_threshold must be a finite float within 0.0..=1.0")
        fpr = self.bloom_fpr
        if isinstance(fpr, bool) or not isinstance(fpr, (int, float)) or not math.isfinite(float(fpr)):
            raise ValueError("engine.bloom_fpr must be a finite float within 1e-6..=0.5")
        if not (1e-6 <= float(fpr) <= 0.5):
            raise ValueError("engine.bloom_fpr must be a finite float within 1e-6..=0.5")
        mbb = self.max_bloom_bytes
        if isinstance(mbb, bool) or not isinstance(mbb, int):
            raise ValueError(
                f"engine.max_bloom_bytes must be an integer within {MIN_ENGINE_BLOOM_BYTES}..={MAX_FILTER_BYTES}"
            )
        if not (MIN_ENGINE_BLOOM_BYTES <= mbb <= MAX_FILTER_BYTES):
            raise ValueError(
                f"engine.max_bloom_bytes must be within {MIN_ENGINE_BLOOM_BYTES}..={MAX_FILTER_BYTES} (got {mbb})"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "bloomSemiJoin": bool(self.bloom_semi_join),
            "idempotencyShield": bool(self.idempotency_shield),
            "quantizedVectorMode": self.normalized_quant_mode().value,
            "redactorAutomaton": bool(self.redactor_automaton),
            "cedarBitsetEval": bool(self.cedar_bitset_eval),
            "slotPoolRing": bool(self.slot_pool_ring),
            "semiJoinSelectivityThreshold": float(self.semi_join_selectivity_threshold),
            "bloomFpr": float(self.bloom_fpr),
            "maxBloomBytes": int(self.max_bloom_bytes),
        }

    def to_toml_lines(self) -> list[str]:
        self.validate()
        mode_val = self.normalized_quant_mode().value
        return [
            "[engine]",
            f"bloom_semi_join = {'true' if self.bloom_semi_join else 'false'}",
            f"idempotency_shield = {'true' if self.idempotency_shield else 'false'}",
            f'quantized_vector_mode = "{mode_val}"',
            f"redactor_automaton = {'true' if self.redactor_automaton else 'false'}",
            f"cedar_bitset_eval = {'true' if self.cedar_bitset_eval else 'false'}",
            f"slot_pool_ring = {'true' if self.slot_pool_ring else 'false'}",
            f"semi_join_selectivity_threshold = {float(self.semi_join_selectivity_threshold)}",
            f"bloom_fpr = {float(self.bloom_fpr)}",
            f"max_bloom_bytes = {int(self.max_bloom_bytes)}",
        ]


@dataclass(frozen=True)
class HardwareProfile:
    """Startup snapshot of host hardware capabilities (`OPT-006`, `ADR-058`)."""

    simd_tier: SimdTier
    logical_cores: int
    cache_line_bytes: int
    recommended_hot_shards: int
    recommended_bg_threads: int
    is_aarch64_macos: bool

    def to_dict(self) -> dict[str, Any]:
        tier = self.simd_tier.value if isinstance(self.simd_tier, SimdTier) else str(self.simd_tier)
        return {
            "simdTier": tier,
            "logicalCores": int(self.logical_cores),
            "cacheLineBytes": int(self.cache_line_bytes),
            "recommendedHotShards": int(self.recommended_hot_shards),
            "recommendedBgThreads": int(self.recommended_bg_threads),
            "isAarch64Macos": bool(self.is_aarch64_macos),
        }


def _recommend_hot_shards(logical_cores: int) -> int:
    if logical_cores <= 2:
        return 1
    if logical_cores <= 4:
        return logical_cores - 1
    return max(1, (logical_cores * 3) // 4)


def _detect_simd_tier() -> SimdTier:
    mach = (platform.machine() or "").strip().lower()
    if mach in ("arm64", "aarch64"):
        if sys.platform == "darwin":
            return SimdTier.NEON_DOTPROD
        return SimdTier.NEON
    if mach in ("x86_64", "amd64", "i386", "i686"):
        if sys.platform == "linux":
            try:
                cpuinfo = Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="ignore").lower()
                if "avx512f" in cpuinfo and "avx512_vnni" in cpuinfo:
                    return SimdTier.AVX512_VNNI
                if "avx2" in cpuinfo:
                    return SimdTier.AVX2
            except OSError:
                pass
        elif sys.platform == "darwin":
            try:
                libc = ctypes.CDLL(None)
                sysctlbyname = libc.sysctlbyname
                sysctlbyname.argtypes = [
                    ctypes.c_char_p,
                    ctypes.c_void_p,
                    ctypes.POINTER(ctypes.c_size_t),
                    ctypes.c_void_p,
                    ctypes.c_size_t,
                ]
                sysctlbyname.restype = ctypes.c_int

                def _sysctl_flag(name: bytes) -> int:
                    val = ctypes.c_int(0)
                    size = ctypes.c_size_t(ctypes.sizeof(val))
                    rc = sysctlbyname(
                        name,
                        ctypes.byref(val),
                        ctypes.byref(size),
                        None,
                        ctypes.c_size_t(0),
                    )
                    return int(val.value) if rc == 0 else 0

                if (
                    _sysctl_flag(b"hw.optional.avx512f") == 1
                    and _sysctl_flag(b"hw.optional.avx512vnni") == 1
                ):
                    return SimdTier.AVX512_VNNI
                if _sysctl_flag(b"hw.optional.avx2_0") == 1:
                    return SimdTier.AVX2
            except (OSError, AttributeError, TypeError, ValueError):
                pass
        return SimdTier.SCALAR
    return SimdTier.SCALAR


def detect_hardware_profile() -> HardwareProfile:
    """Detects host hardware capabilities safely in pure Python (`OPT-006`)."""
    logical_cores = max(1, int(os.cpu_count() or 1))
    mach = (platform.machine() or "").strip().lower()
    is_aarch64_macos = sys.platform == "darwin" and mach in ("arm64", "aarch64")
    cache_line_bytes = 128 if is_aarch64_macos else 64
    simd_tier = _detect_simd_tier()
    recommended_hot_shards = _recommend_hot_shards(logical_cores)
    recommended_bg_threads = max(1, logical_cores - recommended_hot_shards)
    return HardwareProfile(
        simd_tier=simd_tier,
        logical_cores=logical_cores,
        cache_line_bytes=cache_line_bytes,
        recommended_hot_shards=recommended_hot_shards,
        recommended_bg_threads=recommended_bg_threads,
        is_aarch64_macos=is_aarch64_macos,
    )


class AdaptiveSelector:
    """Pure, deterministic, ML-free adaptive strategy selector matching Rust `gap-core::hw_profile`."""

    @staticmethod
    def select_vector_strategy(
        num_vectors: int,
        dim: int,
        mode: VectorQuantMode | str,
        profile: HardwareProfile,
    ) -> str:
        norm_mode = mode if isinstance(mode, VectorQuantMode) else VectorQuantMode(str(mode).strip().lower())
        if norm_mode == VectorQuantMode.FLOAT32:
            return "exact_float32"
        if norm_mode == VectorQuantMode.SQ8:
            return "sq8_simd"
        if norm_mode == VectorQuantMode.BINARY_1BIT:
            return "binary_hamming"
        if num_vectors <= 512 or dim == 0:
            return "exact_float32"
        if num_vectors >= 50_000 and dim >= 256:
            return "binary_hamming"
        if (
            num_vectors >= 4_096
            or (
                dim >= 128
                and profile.simd_tier
                in (SimdTier.NEON, SimdTier.NEON_DOTPROD, SimdTier.AVX2, SimdTier.AVX512_VNNI)
            )
            or (dim >= 384 and num_vectors >= 1_024)
        ):
            return "sq8_simd"
        return "exact_float32"

    @staticmethod
    def select_join_strategy(
        lhs_len: int,
        selectivity: float | None = None,
        max_pushdown_keys: int = 8_192,
        engine: AdaptiveEngineConfig | None = None,
    ) -> str:
        cfg = engine or AdaptiveEngineConfig()
        if lhs_len <= 16:
            return "direct_lookup"
        if not cfg.bloom_semi_join or max_pushdown_keys <= 0 or lhs_len > max_pushdown_keys:
            return "hash_join_fallback"
        if selectivity is None:
            return "bloom_semi_join_pushdown"
        if math.isfinite(float(selectivity)) and 0.0 <= float(selectivity) <= float(
            cfg.semi_join_selectivity_threshold
        ):
            return "bloom_semi_join_pushdown"
        return "hash_join_fallback"

    @staticmethod
    def select_wait_strategy(hot_load_pct: int, profile: HardwareProfile) -> str:
        if profile.logical_cores <= 1:
            return "blocking"
        if hot_load_pct >= 90 and profile.logical_cores >= 8:
            return "busy_spin"
        if hot_load_pct >= 60 and profile.logical_cores >= 4:
            return "yield"
        if hot_load_pct <= 10:
            return "blocking"
        return "adaptive"

    @staticmethod
    def select_s1_accelerator(batch_size: int, seq_len: int, profile: HardwareProfile) -> str:
        if batch_size <= 0 or seq_len <= 0 or profile.simd_tier == SimdTier.SCALAR:
            return "scalar_cpu"
        if batch_size >= 8 and batch_size * seq_len >= 1_024:
            return "batch_vectorized"
        return "simd_cpu"


class SplitBlockBloomFilter:
    """Register-blocked 256-bit Split-Block Bloom Filter wire-compatible with Rust `GSBF` (`OPT-002`).

    Strict negative-only discipline (`OPT-001`): `False` proves definite absence (0% FN);
    `True` means "maybe present" and MUST be verified authoritatively.
    """

    def __init__(
        self,
        expected_items: int,
        fpr: float = DEFAULT_ENGINE_BLOOM_FPR,
        seed: int = _DEFAULT_SBBF_SEED,
        *,
        max_bytes: int | None = None,
        _blocks: list[list[int]] | None = None,
    ) -> None:
        self._seed = int(seed) & _U64_MASK
        if _blocks is not None:
            self._blocks = _blocks
            return
        max_blocks = _MAX_SBBF_BLOCKS
        if max_bytes is not None:
            if isinstance(max_bytes, bool):
                raise ValueError("max_bytes must be an integer, not bool")
            mb = int(max_bytes)
            if mb < _SBBF_BLOCK_BYTES or mb > MAX_FILTER_BYTES:
                raise ValueError(
                    f"max_bytes must be in {_SBBF_BLOCK_BYTES}..={MAX_FILTER_BYTES}, got {mb}"
                )
            max_blocks = max(1, min(_MAX_SBBF_BLOCKS, mb // _SBBF_BLOCK_BYTES))
        clamped_fpr = max(1e-6, min(0.5, float(fpr))) if math.isfinite(float(fpr)) else 0.01
        if expected_items <= 0:
            num_blocks = 1
        else:
            ln2 = math.log(2.0)
            bits_per_key = max(8.0, (-math.log(clamped_fpr)) / (ln2 * ln2) * 1.15)
            raw_blocks = math.ceil((float(expected_items) * bits_per_key) / 256.0)
            num_blocks = max(1, min(max_blocks, int(raw_blocks)))
        self._blocks = [[0] * 8 for _ in range(num_blocks)]

    @property
    def seed(self) -> int:
        return self._seed

    def block_count(self) -> int:
        return len(self._blocks)

    def memory_bytes(self) -> int:
        return len(self._blocks) * _SBBF_BLOCK_BYTES

    def insert_hash(self, hash_val: int) -> None:
        mixed = _splitmix64((hash_val ^ self._seed) & _U64_MASK)
        block = self._blocks[_sbbf_block_index(mixed, len(self._blocks))]
        for i, m in enumerate(_sbbf_mask(mixed)):
            block[i] |= m

    def contains_hash(self, hash_val: int) -> bool:
        mixed = _splitmix64((hash_val ^ self._seed) & _U64_MASK)
        block = self._blocks[_sbbf_block_index(mixed, len(self._blocks))]
        return all((block[i] & m) != 0 for i, m in enumerate(_sbbf_mask(mixed)))

    def insert_bytes(self, key: bytes | str) -> None:
        raw = key.encode("utf-8") if isinstance(key, str) else bytes(key)
        self.insert_hash(_hash_bytes_salted_u64(raw, self._seed))

    def contains_bytes(self, key: bytes | str) -> bool:
        raw = key.encode("utf-8") if isinstance(key, str) else bytes(key)
        return self.contains_hash(_hash_bytes_salted_u64(raw, self._seed))

    def insert_tenant_key(self, tenant_id: str, key: bytes | str) -> None:
        self.insert_bytes(_tenant_scoped_bytes(tenant_id, key))

    def contains_tenant_key(self, tenant_id: str, key: bytes | str) -> bool:
        return self.contains_bytes(_tenant_scoped_bytes(tenant_id, key))

    def merge_or(self, other: SplitBlockBloomFilter) -> None:
        if self._seed != other._seed:
            raise ValueError("cannot merge filters with different hash seeds")
        if len(self._blocks) != len(other._blocks):
            raise ValueError(
                f"cannot merge filters: lhs has {len(self._blocks)} blocks, rhs has {len(other._blocks)} blocks"
            )
        for dst, src in zip(self._blocks, other._blocks):
            for i in range(8):
                dst[i] |= src[i]

    def estimated_fpr(self) -> float:
        total_bits = len(self._blocks) * 256
        if total_bits == 0:
            return 1.0
        set_bits = sum(word.bit_count() for block in self._blocks for word in block)
        fill = set_bits / float(total_bits)
        return fill**8

    def to_bytes(self) -> bytes:
        block_count = len(self._blocks)
        payload_bytes = _SBBF_HEADER_LEN + block_count * _SBBF_BLOCK_BYTES
        if payload_bytes > MAX_FILTER_BYTES:
            raise ValueError(
                f"filter payload size {payload_bytes} exceeds maximum {MAX_FILTER_BYTES} bytes"
            )
        out = bytearray(payload_bytes)
        struct.pack_into("<4sB3xQI", out, 0, _SBBF_MAGIC, _SBBF_VERSION, self._seed, block_count)
        off = _SBBF_HEADER_LEN
        for block in self._blocks:
            struct.pack_into("<8I", out, off, *block)
            off += _SBBF_BLOCK_BYTES
        return bytes(out)

    @classmethod
    def from_bytes(cls, data: bytes) -> SplitBlockBloomFilter:
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise ValueError("malformed filter encoding: expected bytes")
        buf = bytes(data)
        if len(buf) > MAX_FILTER_BYTES:
            raise ValueError(
                f"filter payload size {len(buf)} exceeds maximum {MAX_FILTER_BYTES} bytes"
            )
        if len(buf) < _SBBF_HEADER_LEN:
            raise ValueError("malformed filter encoding: truncated header")
        if buf[:4] != _SBBF_MAGIC:
            raise ValueError("malformed filter encoding: invalid magic header")
        if buf[4] != _SBBF_VERSION:
            raise ValueError("malformed filter encoding: unsupported format version")
        if buf[5:8] != b"\x00\x00\x00":
            raise ValueError("malformed filter encoding: non-zero reserved header bytes")
        seed, block_count = struct.unpack_from("<QI", buf, 8)
        if block_count == 0 or block_count > _MAX_SBBF_BLOCKS:
            raise ValueError("malformed filter encoding: block count out of valid range")
        expected_len = _SBBF_HEADER_LEN + block_count * _SBBF_BLOCK_BYTES
        if len(buf) != expected_len:
            raise ValueError("malformed filter encoding: payload length does not match header")
        blocks: list[list[int]] = []
        off = _SBBF_HEADER_LEN
        for _ in range(block_count):
            blocks.append(list(struct.unpack_from("<8I", buf, off)))
            off += _SBBF_BLOCK_BYTES
        return cls(0, seed=seed, _blocks=blocks)


class RotatingNegativeShield:
    """Thread-safe dual-window negative-only Bloom shield (`OPT-001`, `OPT-012`).

    `False` guarantees definite absence across `current` and `previous` windows (0% FN);
    `True` requires authoritative store verification.
    """

    def __init__(
        self,
        expected_items_per_window: int = 4_096,
        fpr: float = DEFAULT_ENGINE_BLOOM_FPR,
        max_bloom_bytes: int = DEFAULT_ENGINE_MAX_BLOOM_BYTES,
    ) -> None:
        if isinstance(max_bloom_bytes, bool):
            raise ValueError("max_bloom_bytes must be an integer, not bool")
        mb = int(max_bloom_bytes)
        if mb < MIN_ENGINE_BLOOM_BYTES or mb > MAX_FILTER_BYTES:
            raise ValueError(
                f"max_bloom_bytes must be in {MIN_ENGINE_BLOOM_BYTES}..={MAX_FILTER_BYTES}, got {mb}"
            )
        self._lock = threading.RLock()
        self._expected = max(1, int(expected_items_per_window))
        self._fpr = float(fpr)
        self._max_bloom_bytes = mb
        self._per_window_max = max(64, (mb // 2) & ~31)
        self._current = SplitBlockBloomFilter(
            self._expected, self._fpr, max_bytes=self._per_window_max
        )
        self._previous = SplitBlockBloomFilter(
            self._expected, self._fpr, max_bytes=self._per_window_max
        )
        self._lookups = 0
        self._definite_misses = 0
        self._possible_hits = 0
        self._rotations = 0
        self._insertions = 0

    def insert_bytes(self, key: bytes | str) -> None:
        with self._lock:
            self._current.insert_bytes(key)
            self._insertions += 1

    def might_contain_bytes(self, key: bytes | str) -> bool:
        with self._lock:
            self._lookups += 1
            hit = self._current.contains_bytes(key) or self._previous.contains_bytes(key)
            if hit:
                self._possible_hits += 1
            else:
                self._definite_misses += 1
            return hit

    def insert_tenant_key(self, tenant_id: str, key: bytes | str) -> None:
        self.insert_bytes(_tenant_scoped_bytes(tenant_id, key))

    def might_contain_tenant_key(self, tenant_id: str, key: bytes | str) -> bool:
        return self.might_contain_bytes(_tenant_scoped_bytes(tenant_id, key))

    def rotate_window(
        self, reseed_tenant_keys: Iterable[tuple[str, str]] | None = None
    ) -> None:
        with self._lock:
            self._previous = self._current
            self._current = SplitBlockBloomFilter(
                self._expected, self._fpr, max_bytes=self._per_window_max
            )
            if reseed_tenant_keys is not None:
                for tenant_id, key in reseed_tenant_keys:
                    self._current.insert_bytes(_tenant_scoped_bytes(tenant_id, key))
                    self._insertions += 1
            self._rotations += 1

    def clear(self) -> None:
        with self._lock:
            self._current = SplitBlockBloomFilter(
                self._expected, self._fpr, max_bytes=self._per_window_max
            )
            self._previous = SplitBlockBloomFilter(
                self._expected, self._fpr, max_bytes=self._per_window_max
            )
            self._lookups = 0
            self._definite_misses = 0
            self._possible_hits = 0
            self._rotations = 0
            self._insertions = 0

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "lookups": self._lookups,
                "definite_misses": self._definite_misses,
                "possible_hits": self._possible_hits,
                "rotations": self._rotations,
                "insertions": self._insertions,
                "memory_bytes": self._current.memory_bytes() + self._previous.memory_bytes(),
                "max_bloom_bytes": self._max_bloom_bytes,
            }


def run_adaptive_engine_self_test(
    engine: AdaptiveEngineConfig | None = None,
) -> dict[str, Any]:
    """Validates `[engine]`, detects `HardwareProfile`, and verifies negative-only filters (`OPT-001`, `OPT-016`)."""
    cfg = engine or AdaptiveEngineConfig()
    cfg.validate()
    hw = detect_hardware_profile()

    bloom = SplitBlockBloomFilter(128, cfg.bloom_fpr)
    sample_keys = [f"infitrans:self-test:{i}".encode("utf-8") for i in range(64)]
    for k in sample_keys:
        bloom.insert_tenant_key("self-test", k)
    encoded = bloom.to_bytes()
    decoded = SplitBlockBloomFilter.from_bytes(encoded)
    bloom_zero_fn = all(decoded.contains_tenant_key("self-test", k) for k in sample_keys)
    tenant_isolated = not decoded.contains_tenant_key("other-tenant", sample_keys[0])

    shield = RotatingNegativeShield(64, cfg.bloom_fpr)
    shield.insert_tenant_key("self-test", b"idem-key-1")
    shield.rotate_window()
    shield_zero_fn_after_rotate = shield.might_contain_tenant_key("self-test", b"idem-key-1")
    shield_absent_miss = not shield.might_contain_tenant_key("self-test", b"definitely-absent-key")

    ok = bool(bloom_zero_fn and tenant_isolated and shield_zero_fn_after_rotate and shield_absent_miss)
    return {
        "ok": ok,
        "gapVersion": GAP_PROTOCOL_VERSION,
        "adaptiveEngine": True,
        "negativeOnlyFilters": True,
        "zeroUnsafeGateway": True,
        "hardwareProfile": hw.to_dict(),
        "engine": cfg.to_dict(),
        "selector": {
            "vectorSmall": AdaptiveSelector.select_vector_strategy(
                256, 384, cfg.quantized_vector_mode, hw
            ),
            "vectorMedium": AdaptiveSelector.select_vector_strategy(
                10_000, 384, cfg.quantized_vector_mode, hw
            ),
            "vectorLarge": AdaptiveSelector.select_vector_strategy(
                100_000, 384, cfg.quantized_vector_mode, hw
            ),
            "joinSelective": AdaptiveSelector.select_join_strategy(128, 0.10, 8_192, cfg),
            "joinDense": AdaptiveSelector.select_join_strategy(128, 0.80, 8_192, cfg),
            "waitIdle": AdaptiveSelector.select_wait_strategy(5, hw),
            "waitBalanced": AdaptiveSelector.select_wait_strategy(40, hw),
            "waitHot": AdaptiveSelector.select_wait_strategy(95, hw),
            "s1Accelerator": AdaptiveSelector.select_s1_accelerator(16, 128, hw),
        },
        "selfTest": {
            "wireMagic": _SBBF_MAGIC.decode("ascii"),
            "encodedBytes": len(encoded),
            "bloomZeroFn": bloom_zero_fn,
            "tenantIsolated": tenant_isolated,
            "shieldZeroFnAfterRotate": shield_zero_fn_after_rotate,
            "shieldAbsentMiss": shield_absent_miss,
            "estimatedFpr": round(decoded.estimated_fpr(), 6),
        },
    }


# ---------------------------------------------------------------------------
# GAP v2.1.0 / v2.2.0 (`Milestone M22+M23`, `spec/21`..`23`, `ADR-060`..`067`)
# ---------------------------------------------------------------------------

VALID_A2A_RUNTIME_PROFILES: frozenset[str] = frozenset(("lite", "enterprise"))
VALID_DOCS_BRANCH_KINDS: frozenset[str] = frozenset(("obsidian", "docs", "pdf", "office"))
VALID_RETRIEVAL_MODES: frozenset[str] = frozenset(("vectorless", "hybrid", "dense_only"))
DEFAULT_ARTIFACT_TTL_SECS = 86_400
DEFAULT_MAX_DOCS_FILE_BYTES = 1_073_741_824
DEFAULT_MAX_DOCS_ZIP_RATIO = 1_000
_SHELL_METACHARS_V22 = frozenset(";|&$`<>()\\'\"*?[]{}~!")


def is_blake3_hex64(text: str) -> bool:
    """True when `text` is a valid 64-character ASCII hexadecimal BLAKE3 digest."""
    return (
        isinstance(text, str)
        and len(text) == 64
        and all(ch in "0123456789abcdefABCDEF" for ch in text)
    )


def _is_valid_mime_type(mime: str) -> bool:
    if not isinstance(mime, str) or "/" not in mime:
        return False
    kind, subtype = mime.split("/", 1)
    if not kind or not subtype or "/" in subtype:
        return False

    def _ok(part: str) -> bool:
        return all(ch.isascii() and (ch.isalnum() or ch in "-.+_") for ch in part)

    return _ok(kind) and _ok(subtype)


def validate_artifact_uri(uri: str) -> None:
    """Validates `ArtifactRef.uri` matching `crates/gap-core/src/artifact.rs` (`MED-002`, `INV-15`)."""
    if not isinstance(uri, str) or not uri or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in uri):
        raise ValueError("unsafe artifact URI: must be non-empty without whitespace or control characters")
    lower = uri.lower()
    if any(lower.startswith(scheme) for scheme in FORBIDDEN_ARTIFACT_SCHEMES):
        raise ValueError("unsafe artifact URI: inline data:/javascript:/about:/blob: URIs are forbidden (MED-002)")
    if lower.startswith("file:///"):
        raw_tail = uri[len("file:///"):]
        rest = lower[len("file:///"):]
        if (
            not rest
            or "\\" in raw_tail
            or "?" in raw_tail
            or "#" in raw_tail
            or "%2e" in rest
            or "%00" in rest
            or "%5c" in rest
            or any(seg == ".." for seg in raw_tail.split("/"))
        ):
            raise ValueError(
                "unsafe artifact URI: file:/// URI must be a normalized absolute path without .., query, fragment, or encoded traversal"
            )
        return
    if lower.startswith("artifact://"):
        rest = uri[len("artifact://"):]
        if (
            not rest
            or rest.startswith("/")
            or "@" in rest
            or "\\" in rest
            or any(seg == ".." for seg in rest.split("/"))
        ):
            raise ValueError("unsafe artifact URI: artifact:// URI must be non-empty without userinfo or ..")
        return
    if lower.startswith("https://"):
        rest = uri[len("https://"):]
        authority = rest
        for sep in ("/", "?", "#"):
            idx = authority.find(sep)
            if idx != -1:
                authority = authority[:idx]
        if "@" in authority:
            raise ValueError("unsafe artifact URI: embedded userinfo in https:// URI is forbidden (INV-15)")
        if authority.startswith("["):
            host = authority[1:].split("]", 1)[0]
        else:
            host = authority.split(":", 1)[0]
        if not host:
            raise ValueError("unsafe artifact URI: https:// URI must include a non-empty host")
        return
    raise ValueError("unsafe artifact URI: scheme must be artifact://, file:///, or https://")


class MediaStage(str, Enum):
    QUEUED = "queued"
    PROBING = "probing"
    TRANSCODING = "transcoding"
    RENDERING = "rendering"
    MUXING = "muxing"
    VERIFYING = "verifying"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class CostGateDecision(str, Enum):
    ALLOWED = "allowed"
    REQUIRES_APPROVAL = "requires_approval"


@dataclass(frozen=True)
class ArtifactRef:
    """Typed `ArtifactRef` envelope forbidding inline base64 data URIs (`MED-001`..`MED-003`)."""

    artifact_id: str
    uri: str
    mime_type: str
    byte_size: int
    blake3_digest: str
    ttl_secs: int = DEFAULT_ARTIFACT_TTL_SECS
    trust_tier: str = "T1"
    duration_ms: int | None = None
    width: int | None = None
    height: int | None = None
    fps: float | None = None

    def validate(self) -> None:
        if (
            not isinstance(self.artifact_id, str)
            or not (1 <= len(self.artifact_id) <= 128)
            or not all(ch.isascii() and (ch.isalnum() or ch in "-_.") for ch in self.artifact_id)
        ):
            raise ValueError("artifact_id must be 1..=128 ASCII [A-Za-z0-9._-] characters")
        validate_artifact_uri(self.uri)
        if not _is_valid_mime_type(self.mime_type):
            raise ValueError("mime_type must be a valid type/subtype MIME identifier")
        if isinstance(self.byte_size, bool) or not isinstance(self.byte_size, int) or self.byte_size < 0:
            raise ValueError("byte_size must be a non-negative integer")
        if not is_blake3_hex64(self.blake3_digest):
            raise ValueError("blake3_digest must be a 64-hex-character BLAKE3 digest")
        if self.width is not None and (isinstance(self.width, bool) or self.width <= 0):
            raise ValueError("width must be >= 1 when present")
        if self.height is not None and (isinstance(self.height, bool) or self.height <= 0):
            raise ValueError("height must be >= 1 when present")
        if self.fps is not None and (isinstance(self.fps, bool) or not math.isfinite(float(self.fps)) or float(self.fps) <= 0.0):
            raise ValueError("fps must be a finite value > 0.0 when present")
        if isinstance(self.ttl_secs, bool) or not isinstance(self.ttl_secs, int) or self.ttl_secs <= 0:
            raise ValueError("ttl_secs must be >= 1 second (MED-003)")
        if self.trust_tier not in ("T0", "T1", "T2"):
            raise ValueError("trust_tier must be T0, T1, or T2")

    def to_dict(self) -> dict[str, Any]:
        self.validate()
        out: dict[str, Any] = {
            "artifactId": self.artifact_id,
            "uri": self.uri,
            "mimeType": self.mime_type,
            "byteSize": self.byte_size,
            "blake3Digest": self.blake3_digest.lower(),
            "ttlSecs": self.ttl_secs,
            "trustTier": self.trust_tier,
        }
        if self.duration_ms is not None:
            out["durationMs"] = self.duration_ms
        if self.width is not None:
            out["width"] = self.width
        if self.height is not None:
            out["height"] = self.height
        if self.fps is not None:
            out["fps"] = float(self.fps)
        return out


def build_translation_artifact_ref(
    file_path: str | os.PathLike[str],
    *,
    artifact_id: str,
    tenant_id: str = "default",
    mime_type: str | None = None,
    ttl_secs: int = DEFAULT_ARTIFACT_TTL_SECS,
    trust_tier: str = "T1",
    uri: str | None = None,
) -> ArtifactRef:
    """Builds and validates an `ArtifactRef` with a real BLAKE3 digest for a local translated file."""
    import mimetypes
    from pathlib import Path

    p = Path(file_path).resolve()
    raw = p.read_bytes()
    digest = blake3_hash(raw).hex()
    guessed_mime = mime_type or mimetypes.guess_type(p.name)[0] or "application/octet-stream"
    safe_tenant = "".join(ch if (ch.isascii() and (ch.isalnum() or ch in "-_")) else "_" for ch in (tenant_id or "default"))
    safe_name = "".join(ch if (ch.isascii() and (ch.isalnum() or ch in "-_.")) else "_" for ch in p.name) or "artifact.bin"
    safe_uri = uri or f"artifact://{safe_tenant}/{safe_name}"
    ref = ArtifactRef(
        artifact_id=artifact_id,
        uri=safe_uri,
        mime_type=guessed_mime,
        byte_size=len(raw),
        blake3_digest=digest,
        ttl_secs=ttl_secs,
        trust_tier=trust_tier,
    )
    ref.validate()
    return ref


@dataclass(frozen=True)
class MediaProgressCheckpoint:
    """Resumable checkpoint for long-running translation/media tasks (`MED-004`)."""

    job_id: str
    stage: MediaStage
    completed_units: int
    resume_token: str
    cost_spent_micros: int = 0
    total_units: int | None = None
    last_artifact_id: str | None = None

    def validate(self) -> None:
        if not self.job_id.strip() or any(ord(ch) < 32 for ch in self.job_id):
            raise ValueError("job_id must be non-empty without control characters")
        if not self.resume_token.strip() or any(ord(ch) < 32 for ch in self.resume_token):
            raise ValueError("resume_token must be non-empty without control characters")
        if isinstance(self.completed_units, bool) or self.completed_units < 0:
            raise ValueError("completed_units must be >= 0")
        if self.total_units is not None and self.completed_units > self.total_units:
            raise ValueError("completed_units must not exceed total_units")
        if isinstance(self.cost_spent_micros, bool) or self.cost_spent_micros < 0:
            raise ValueError("cost_spent_micros must be >= 0")

    def to_dict(self) -> dict[str, Any]:
        self.validate()
        return {
            "jobId": self.job_id,
            "stage": self.stage.value if isinstance(self.stage, MediaStage) else str(self.stage),
            "completedUnits": self.completed_units,
            "totalUnits": self.total_units,
            "lastArtifactId": self.last_artifact_id,
            "resumeToken": self.resume_token,
            "costSpentMicros": self.cost_spent_micros,
        }


@dataclass(frozen=True)
class CostBudgetCap:
    """Deterministic cost budget ceiling and human-approval threshold (`MED-005`)."""

    max_cost_micros: int = 5_000_000
    require_approval_above_micros: int = 1_000_000

    def validate(self) -> None:
        if isinstance(self.max_cost_micros, bool) or not isinstance(self.max_cost_micros, int) or self.max_cost_micros < 0:
            raise ValueError("max_cost_micros must be a non-negative integer")
        if (
            isinstance(self.require_approval_above_micros, bool)
            or not isinstance(self.require_approval_above_micros, int)
            or self.require_approval_above_micros < 0
        ):
            raise ValueError("require_approval_above_micros must be a non-negative integer")
        if self.require_approval_above_micros > self.max_cost_micros:
            raise ValueError("require_approval_above_micros must be <= max_cost_micros (MED-005)")

    def check_cost(self, cost_micros: int) -> CostGateDecision:
        self.validate()
        if isinstance(cost_micros, bool) or not isinstance(cost_micros, int) or cost_micros < 0:
            raise ValueError("cost_micros must be a non-negative integer")
        if cost_micros > self.max_cost_micros:
            raise ValueError(
                f"cost budget exceeded: cost {cost_micros} exceeds max_cost_micros {self.max_cost_micros}"
            )
        if cost_micros > self.require_approval_above_micros:
            return CostGateDecision.REQUIRES_APPROVAL
        return CostGateDecision.ALLOWED


@dataclass(frozen=True)
class A2aRuntimeProfileConfig:
    """Dual-tier A2A runtime profile & opt-in T0/T1 fleet introspection (`PROF-001`..`PROF-008`)."""

    runtime_profile: str = "lite"
    fleet_introspection_enabled: bool = False
    require_mtls_or_ipc: bool = True
    max_trust_tier: str = "T1"
    max_entries: int = 256

    def effective_fleet_introspection_enabled(self) -> bool:
        return self.runtime_profile == "enterprise" and bool(self.fleet_introspection_enabled)

    def agent_card_extension_uris(self) -> list[str]:
        uris = [GAP_RUNTIME_PROFILE_EXT_URI]
        if self.effective_fleet_introspection_enabled():
            uris.append(GAP_FLEET_INTROSPECTION_EXT_URI)
        return uris

    def validate(self, *, profile: str = "dev") -> None:
        if self.runtime_profile not in VALID_A2A_RUNTIME_PROFILES:
            raise ValueError(f"a2a.runtime_profile must be 'lite' or 'enterprise', got {self.runtime_profile!r}")
        if self.max_trust_tier == "T2" or self.max_trust_tier not in ("T0", "T1"):
            raise ValueError("a2a.fleet_introspection.max_trust_tier must be T0 or T1 (T2 is forbidden, PROF-006)")
        if isinstance(self.max_entries, bool) or not (1 <= int(self.max_entries) <= 4_096):
            raise ValueError("a2a.fleet_introspection.max_entries must be within 1..=4096")
        if profile == "prod" and self.effective_fleet_introspection_enabled() and not self.require_mtls_or_ipc:
            raise ValueError(
                "a2a.fleet_introspection.require_mtls_or_ipc must be true in prod (PROF-005)"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "gapVersion": GAP_PROTOCOL_VERSION,
            "runtimeProfile": self.runtime_profile,
            "fleetIntrospectionEnabled": self.effective_fleet_introspection_enabled(),
            "requireMtlsOrIpc": bool(self.require_mtls_or_ipc),
            "maxTrustTier": self.max_trust_tier,
            "maxEntries": int(self.max_entries),
            "extensions": self.agent_card_extension_uris(),
        }

    def to_toml_lines(self) -> list[str]:
        self.validate()
        return [
            "[a2a]",
            f'runtime_profile = "{self.runtime_profile}"',
            "",
            "[a2a.fleet_introspection]",
            f"enabled = {'true' if self.fleet_introspection_enabled else 'false'}",
            f"require_mtls_or_ipc = {'true' if self.require_mtls_or_ipc else 'false'}",
            f'max_trust_tier = "{self.max_trust_tier}"',
            f"max_entries = {int(self.max_entries)}",
        ]


@dataclass(frozen=True)
class LibreOfficeUnoConfig:
    """Optional live LibreOffice `.oxt` UNO bridge configuration (`DOC-013`..`DOC-015`, `ADR-065`)."""

    endpoint: str
    auth_secret: str = "env://GAP_UNO_TOKEN"
    allow_live_write: bool = False
    timeout_ms: int | None = 5_000
    allow_loopback_http: bool = False

    def validate(self) -> None:
        ep = (self.endpoint or "").strip()
        if not ep or any(ch.isspace() or ord(ch) < 32 for ch in ep):
            raise ValueError("uno_bridge.endpoint must be non-empty without whitespace/control chars")
        if "@" in ep:
            raise ValueError("uno_bridge.endpoint must not contain embedded userinfo (@)")
        low = ep.lower()
        if low.startswith("unix:///"):
            sock_path = ep[len("unix://"):]
            if ".." in sock_path.split("/") or not sock_path.startswith("/"):
                raise ValueError("uno_bridge unix:/// endpoint must be a normalized absolute socket path")
        elif low.startswith("http://"):
            if not self.allow_loopback_http:
                raise ValueError("uno_bridge loopback http:// requires allow_loopback_http = true (DOC-013)")
            from urllib.parse import urlsplit

            host = (urlsplit(ep).hostname or "").lower()
            if host not in ("127.0.0.1", "::1", "localhost"):
                raise ValueError("uno_bridge http:// endpoint must be loopback only (DOC-013)")
        else:
            raise ValueError("uno_bridge.endpoint must be unix:///abs/path.sock or loopback http://")
        sec = (self.auth_secret or "").strip()
        if not any(sec.startswith(pfx) for pfx in ("env://", "secret://", "file:///")):
            raise ValueError("uno_bridge.auth_secret must be a SecretRef (env://, secret://, file:///)")
        if self.timeout_ms is not None and (isinstance(self.timeout_ms, bool) or self.timeout_ms <= 0):
            raise ValueError("uno_bridge.timeout_ms must be >= 1")


@dataclass(frozen=True)
class DocsBranchConfig:
    """`[branches.docs]` universal vectorless docs / PDF / Office / Obsidian config (`DOC-001`..`DOC-016`)."""

    root_dir: str = "."
    kind: str = "docs"
    retrieval_mode: str = "vectorless"
    allow_office_write: bool = False
    libreoffice_bin: str | None = None
    libreoffice_sandbox: bool = True
    uno_bridge: LibreOfficeUnoConfig | None = None
    denied_globs: tuple[str, ...] = ()
    denied_tags: tuple[str, ...] = ()
    max_file_bytes: int | None = 52_428_800
    max_zip_ratio: int | None = 100

    def validate(self, *, profile: str = "dev") -> None:
        if self.kind not in VALID_DOCS_BRANCH_KINDS:
            raise ValueError(f"docs.kind must be one of {sorted(VALID_DOCS_BRANCH_KINDS)}")
        if self.retrieval_mode not in VALID_RETRIEVAL_MODES:
            raise ValueError(f"docs.retrieval_mode must be one of {sorted(VALID_RETRIEVAL_MODES)}")
        rd = (self.root_dir or "").strip()
        if (
            not rd
            or rd.startswith("/")
            or "\\" in rd
            or "\0" in rd
            or any(seg == ".." for seg in rd.split("/"))
        ):
            raise ValueError("docs.root_dir must be a safe relative path without .. or backslashes")
        if self.libreoffice_bin is not None:
            lb = self.libreoffice_bin
            if (
                not lb.startswith("/")
                or ".." in lb.split("/")
                or any(ch.isspace() or ord(ch) < 32 or ch in _SHELL_METACHARS_V22 for ch in lb)
            ):
                raise ValueError("docs.libreoffice_bin must be a safe absolute path without shell metacharacters")
            if profile == "prod" and not self.libreoffice_sandbox:
                raise ValueError("docs.libreoffice_sandbox must be true in prod (DOC-005)")
        if self.max_file_bytes is not None and not (1 <= int(self.max_file_bytes) <= DEFAULT_MAX_DOCS_FILE_BYTES):
            raise ValueError(f"docs.max_file_bytes must be within 1..={DEFAULT_MAX_DOCS_FILE_BYTES}")
        if self.max_zip_ratio is not None and not (1 <= int(self.max_zip_ratio) <= DEFAULT_MAX_DOCS_ZIP_RATIO):
            raise ValueError(f"docs.max_zip_ratio must be within 1..={DEFAULT_MAX_DOCS_ZIP_RATIO}")
        if self.uno_bridge is not None:
            self.uno_bridge.validate()

    def to_toml_lines(self, branch_id: str = "infitrans_docs", trust: str = "T1") -> list[str]:
        self.validate()
        lines = [
            "[[branches]]",
            f'id = "{branch_id}"',
            'protocol = "docs"',
            f'trust = "{trust}"',
            "",
            "[branches.docs]",
            f'kind = "{self.kind}"',
            f'root_dir = "{self.root_dir}"',
            f'retrieval_mode = "{self.retrieval_mode}"',
            f"allow_office_write = {'true' if self.allow_office_write else 'false'}",
            f"libreoffice_sandbox = {'true' if self.libreoffice_sandbox else 'false'}",
        ]
        if self.max_file_bytes is not None:
            lines.append(f"max_file_bytes = {int(self.max_file_bytes)}")
        if self.max_zip_ratio is not None:
            lines.append(f"max_zip_ratio = {int(self.max_zip_ratio)}")
        if self.denied_globs:
            globs = ", ".join(f'"{g}"' for g in self.denied_globs)
            lines.append(f"denied_globs = [{globs}]")
        if self.denied_tags:
            tags = ", ".join(f'"{t}"' for t in self.denied_tags)
            lines.append(f"denied_tags = [{tags}]")
        if self.uno_bridge is not None:
            lines.extend(
                [
                    "",
                    "[branches.docs.uno_bridge]",
                    f'endpoint = "{self.uno_bridge.endpoint}"',
                    f'auth_secret = "{self.uno_bridge.auth_secret}"',
                    f"allow_live_write = {'true' if self.uno_bridge.allow_live_write else 'false'}",
                    f"allow_loopback_http = {'true' if self.uno_bridge.allow_loopback_http else 'false'}",
                ]
            )
            if self.uno_bridge.timeout_ms is not None:
                lines.append(f"timeout_ms = {int(self.uno_bridge.timeout_ms)}")
        return lines


__all__ = [
    "A2aRuntimeProfileConfig",
    "ArtifactRef",
    "CostBudgetCap",
    "CostGateDecision",
    "DEFAULT_ARTIFACT_TTL_SECS",
    "DEFAULT_MAX_DOCS_FILE_BYTES",
    "DEFAULT_MAX_DOCS_ZIP_RATIO",
    "DOCS_MUTATION_OPERATIONS",
    "DOCS_OPERATIONS",
    "DocsBranchConfig",
    "FLEET_INSPECT_ACTION",
    "FLEET_RUNTIME_PATH",
    "FORBIDDEN_ARTIFACT_SCHEMES",
    "GAP_FLEET_INTROSPECTION_EXT_URI",
    "GAP_RUNTIME_PROFILE_EXT_URI",
    "GAP_SUPPORTED_BRANCH_PROTOCOLS",
    "LibreOfficeUnoConfig",
    "MediaProgressCheckpoint",
    "MediaStage",
    "VALID_A2A_RUNTIME_PROFILES",
    "VALID_DOCS_BRANCH_KINDS",
    "VALID_RETRIEVAL_MODES",
    "build_translation_artifact_ref",
    "is_blake3_hex64",
    "validate_artifact_uri",
    "AdaptiveEngineConfig",
    "AdaptiveSelector",
    "DEFAULT_ENGINE_BLOOM_FPR",
    "DEFAULT_ENGINE_MAX_BLOOM_BYTES",
    "DEFAULT_SEMI_JOIN_SELECTIVITY_THRESHOLD",
    "HardwareProfile",
    "MAX_FILTER_BYTES",
    "MIN_ENGINE_BLOOM_BYTES",
    "RotatingNegativeShield",
    "SimdTier",
    "SplitBlockBloomFilter",
    "VectorQuantMode",
    "detect_hardware_profile",
    "run_adaptive_engine_self_test",

    "A2A_CANONICAL_METHODS",
    "A2A_CONTENT_TYPE",
    "A2A_INTERRUPTED_STATES",
    "A2A_METHOD_ALIASES",
    "A2A_PROTOCOL_VERSION",
    "A2A_TERMINAL_STATES",
    "AG_UI_EVENT_TYPES",
    "AG_UI_PROTOCOL_VERSION",
    "ATTR_TRANSPORT_FINGERPRINT",
    "ATTR_TRANSPORT_ORIGIN",
    "ATTR_TRANSPORT_UID",
    "CUA_BROWSER_OPERATIONS",
    "CUA_COMPUTER_OPERATIONS",
    "CUA_DESTRUCTIVE_HOTKEYS",
    "CUA_DESTRUCTIVE_LABEL_TOKENS",
    "CUA_FORBIDDEN_SCHEMES",
    "CUA_LIVE_OP_PREFIXES",
    "CUA_NORMALIZED_COORD_MAX",
    "CUA_SECURE_ROLES",
    "DEFAULT_CLUSTER_REPLICAS",
    "DEFAULT_CUA_DENIED_APPS",
    "DEFAULT_CUA_MAX_ACTIONS_PER_SESSION",
    "DEFAULT_CUA_MAX_SCREENSHOT_BYTES",
    "DEFAULT_CUA_SESSION_TIMEOUT_MS",
    "DEFAULT_CURSOR_TTL_SECONDS",
    "DEFAULT_HEALTH_TIMEOUT_MS",
    "DEFAULT_MAX_ERROR_DETAILS_BYTES",
    "DEFAULT_MAX_FRAME_BYTES",
    "DEFAULT_MAX_HOPS",
    "DEFAULT_MAX_IN_FLIGHT",
    "DEFAULT_MAX_LINE_BYTES",
    "DEFAULT_MAX_ROWS_PER_CHUNK",
    "DEFAULT_MAX_SKETCH_SAMPLE",
    "DEFAULT_RESPONSE_CACHE_MAX_ENTRIES",
    "DEFAULT_RESPONSE_CACHE_MAX_ENTRY_BYTES",
    "DEFAULT_RESPONSE_CACHE_TTL_SECS",
    "DEFAULT_SATURATED_RETRY_AFTER_MS",
    "DEFAULT_TIMEOUT_MS",
    "GAPB_FLAG_BATCH",
    "GAPB_FLAG_REQUEST",
    "GAPB_FLAG_RESPONSE",
    "GAPB_HEADER_LEN",
    "GAPB_MAGIC",
    "GAPB_VERSION_V1",
    "GAP_PROTOCOL_VERSION",
    "GAP_SUPPORTED_SPECS",
    "GAP_TRACE_EXT_URI",
    "JSONRPC_CONNECTOR_ERROR",
    "JSONRPC_INVALID_PARAMS",
    "JSONRPC_INVALID_REQUEST",
    "JSONRPC_METHOD_NOT_FOUND",
    "JSONRPC_PARSE_ERROR",
    "MAX_CLUSTER_REPLICAS",
    "MAX_CUA_MAX_ACTIONS_PER_SESSION",
    "MAX_CUA_MAX_SCREENSHOT_BYTES",
    "MAX_CUA_SESSION_TIMEOUT_MS",
    "MAX_DECIDE_CHOICES",
    "MAX_DECIDE_QUESTIONS",
    "MAX_EXPR_DEPTH",
    "MAX_WIRE_BATCH_SIZE",
    "MIN_CUA_SESSION_TIMEOUT_MS",
    "MIN_CURSOR_TTL_SECONDS",
    "MUTATION_OUTCOME_VALUES",
    "NGC_HTTP_STATUS_MAP",
    "NGC_RPC_METHODS",
    "NGC_WIRE_VERSION",
    "OP_KIND_VALUES",
    "PAGINATION_KIND_VALUES",
    "PREDICATE_OP_VALUES",
    "PRINCIPAL_KIND_VALUES",
    "PROTOCOL_VALUES",
    "ROUTER_DEFAULT_MODELS",
    "ROUTER_REMOTE_PROVIDERS",
    "SERVING_STATUS_VALUES",
    "SIDE_EFFECT_HINT_VALUES",
    "SPOOFED_TRANSPORT_ORIGIN_HEADERS",
    "SPOOFED_TRANSPORT_ORIGIN_JSON_KEYS",
    "STREAMING_NGC_METHODS",
    "SUPPORTED_BRANCH_PROTOCOLS_COUNT",
    "TASK_STATE_VALUES",
    "VALID_ROUTER_PQC_TLS_MODES",
    "VALID_ROUTER_PROVIDERS",
    "VALID_RUNTIME_TOPOLOGIES",
    "VALID_WAIT_STRATEGIES",
    "A2aTaskRecord",
    "AgUiEvent",
    "AgUiMessage",
    "AnswerCalibratedMeta",
    "BaseNgcConnectorHandler",
    "BrowserBranchConfig",
    "CallContext",
    "Complete",
    "ComputerBranchConfig",
    "ComputerDriverKind",
    "CuaIsolationMode",
    "CuaKillSwitch",
    "CuaSessionBudget",
    "DecideInput",
    "DecisionAnswerView",
    "DecisionBatch",
    "DecisionCriterionInput",
    "DecisionProbability",
    "DecisionQuestionInput",
    "DecisionQuestionKind",
    "DecisionStatus",
    "EndpointScheme",
    "EndpointUri",
    "EndpointUriError",
    "FastPathConfig",
    "GapGatewayClient",
    "GapOperationCache",
    "GapResponseCache",
    "GapWireBatchRequest",
    "GapWireBatchResponse",
    "GapWireControl",
    "GapWireError",
    "GapWireFrame",
    "GapWireFrameError",
    "GapWireFrameHeader",
    "GapWireHeader",
    "GapWireRequest",
    "GapWireResponse",
    "InFlightLimiter",
    "InterruptResume",
    "MicroBatchConfig",
    "NgcConnectorHandler",
    "NgcError",
    "NgcStdioServer",
    "CLI_OP_KINDS",
    "CLI_SIDE_EFFECT_KINDS",
    "CliBranchConfig",
    "CliOperationConfig",
    "PEER_TRANSPORT_KINDS",
    "PeerBranchConfig",
    "build_infitrans_cli_branch_config",
    "PersistedQueryRegistry",
    "Principal",
    "QueryResponse",
    "ResponseCacheConfig",
    "RouterProviderConfig",
    "RouterSectionConfig",
    "RowSetChunk",
    "RunAgentInput",
    "RuntimeProfileConfig",
    "RuntimeTopology",
    "SketchResponse",
    "SlotRows",
    "SnapshotCacheEnvelope",
    "TenantMicroBatchCoalescer",
    "TraceExtension",
    "TransportOrigin",
    "VariableSet",
    "WaitStrategy",
    "apply_order_by",
    "async_read_gapb_frame",
    "build_agent_card",
    "build_infitrans_agent_card",
    "build_operation_cache_key",
    "build_pre_parse_cache_key",
    "build_response_cache_key",
    "can_use_pre_parse_cache",
    "check_model_context_permissions_policy",
    "compact_agui_events",
    "compile_cua_macro",
    "compute_ax_tree_diff",
    "compute_bottom_k_sketch",
    "decode_columnar",
    "decode_cursor",
    "decode_gapb_frame",
    "detect_spoofed_transport_headers",
    "detect_spoofed_transport_json_keys",
    "dispatch_a2a_message",
    "encode_columnar",
    "encode_cursor",
    "encode_gapb_frame",
    "evaluate_predicate",
    "evaluate_system1_decide",
    "execute_foreach_batch",
    "execution_tier_label",
    "execution_tier_priority",
    "extract_a2a_message_mode",
    "format_agui_sse",
    "format_bounded_screenshot_result",
    "format_decision_warnings",
    "is_cua_live_operation",
    "is_cua_sensitive_node",
    "is_gapb_magic",
    "mask_and_spotlight_ax_tree",
    "normalize_a2a_method",
    "normalize_cua_bounds",
    "normalize_router_provider",
    "parse_call_context",
    "parse_endpoint_uri",
    "parse_gapb_header",
    "parse_run_agent_input",
    "project_selection",
    "read_gapb_frame_sync",
    "router_model_id_prefix",
    "sanitize_graphql_error",
    "sanitize_ngc_error",
    "scale_cluster_quota",
    "sign_approval_proof_v2",
    "stamp_transport_origin",
    "validate_cua_action_gate",
    "validate_graphql_payload",
    "verify_agent_card_signatures",
    "verify_approval_proof_v2",
    "write_gapb_frame_sync",
]
