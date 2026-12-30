#![forbid(unsafe_code)]
#![deny(clippy::unwrap_used, clippy::expect_used, clippy::panic)]

//! Thin embedded GraphProtocol (`GAP v2.2.0`, Milestone M22+M23, Strict Zero-MCP) gateway for InfiTrans.
//!
//! Wraps [`EmbeddedGatewayBuilder`] (`embed-minimal` + `embed-ipc` + `s1` + `adapter-peer` +
//! `adapter-cli` + `adapter-openapi` + `adapter-surreal` + `adapter-browser` + `adapter-computer` +
//! `adapter-docs`) with:
//! - Outermost [`zero_mcp_and_proxy_middleware`] rejecting `/mcp` variants with `404 GAP_ZERO_MCP_POLICY`.
//! - Streaming HTTP proxy forwarding binary file transfers, `/api/health`, `/.well-known/jwks.json`,
//!   and `/ag-ui*` to the FastAPI backend (`INFITRANS_BACKEND_URL`) while stripping untrusted
//!   forwarding and `v1.3.0` transport provenance headers (`OPS-056`).
//! - Optional `local_ipc` Unix domain socket listener (`unix://`, `FED-020`) and warm `SnapshotCache`
//!   (`OPS-054`) behind [`InfiTransGatewayRuntime`].
//! - Static SvelteKit SPA asset serving & `index.html` fallback from `FRONTEND_DIR`.

pub mod inproc_connector;

pub use inproc_connector::{InfiTransInprocConnector, build_inproc_branch_spec};

use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
use std::path::{Component, Path, PathBuf};
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use apollo_compiler::ast::{Definition, Selection, Value as AstValue};
use apollo_compiler::parser::Parser;
use axum::body::{Body, to_bytes};
use axum::extract::State;
use axum::http::header::{ACCEPT, CONNECTION, CONTENT_LENGTH, CONTENT_TYPE, HOST, TRANSFER_ENCODING};
use axum::http::{HeaderMap, HeaderName, HeaderValue, Method, Request, Response, StatusCode, Uri};
use axum::middleware::{self, Next};
use axum::routing::any;
use axum::{Extension, Router};
use bytes::Bytes;
use gap_core::config::{
    AdaptiveEngineConfig, ConfigError, DEFAULT_CUA_DENIED_APPS, GapConfig, LimitsConfig, Profile,
};
use gap_core::context::{Budget, Principal, RequestContext};
use gap_core::decision::DecisionEvaluationService;
use gap_core::error::{ErrorCode, GapError, GapResult};
use gap_core::hw_profile::HardwareProfile;
use gap_core::ids::{BranchId, IdempotencyKey};
use gap_core::snapshot::TrustTier;
use gap_core::traits::{BoxFuture, GraphqlEngine, GraphqlRequest, GraphqlResponse};
use gap_core::transport_mode::{
    EndpointScheme, EndpointUri, LocalIpcModeConfig, OfflineLanModeConfig, TransportOrigin,
};
use gap_net::{HttpClient as GapNetHttpClient, HttpRequest as GapNetHttpRequest, PqcTlsMode, TlsClientConfig};
use gap_sec::authn::{
    Jwk, JwksCache, JwksCacheConfig, JwtValidationConfig, JwtValidator, MAX_ALLOWED_CLOCK_SKEW_SECS,
};
use gap_sec::egress::{AllowRule, EgressPolicy, Scheme, parse_target_url};
use gap_server::{
    A2aArtifact, A2aMessage, A2aPart, A2aRole, A2aTask, A2aTaskState, A2aTaskStatus,
    A2aTextAgentHandler, AssembleError, EmbeddedGateway, EmbeddedGatewayBuilder,
    InboundSendRequest, ServerConfigError, ServerFile,
};
use gap_transport::gateway::{
    authenticate_headers, check_json_depth, check_post_content_type, compute_request_deadline,
    resolve_request_id, resolve_trace_context,
};
use gap_transport::operation::{NegotiatedMedia, negotiate_accept};
use gap_transport::{
    AdmissionOutcome, AppState, RouteLabel, TransportEngine, format_sse_complete, format_sse_next,
};
use http_body_util::Limited;
use hyper_util::client::legacy::Client;
use hyper_util::client::legacy::connect::HttpConnector;
use hyper_util::rt::TokioExecutor;
use serde_json::{Map, Value, json};
use uuid::Uuid;

/// Default upstream FastAPI backend URL when `INFITRANS_BACKEND_URL` is unset.
pub const DEFAULT_BACKEND_URL: &str = "http://127.0.0.1:8000";

/// Maximum request body size (`60 MiB`) allowed on binary/XLIFF/glossary upload proxy routes.
pub const MAX_UPLOAD_PROXY_BODY_BYTES: usize = 60 * 1024 * 1024;

/// Maximum request body size (`1 MiB`) allowed on non-upload proxied routes.
pub const MAX_STANDARD_PROXY_BODY_BYTES: usize = 1024 * 1024;

/// InfiTrans A2A v1.0 text-intent handler for natural-language `{ text }` messages (`CMP-029`).
///
/// Structured `{ data: { gapql } }` A2A messages bypass this hook inside `gap-server` and execute
/// deterministically through `TaskEngine`.
#[derive(Debug, Default)]
pub struct InfiTransTextAgent {
    seq: AtomicU64,
}

impl InfiTransTextAgent {
    /// Creates a new stateless counter-backed A2A text agent for InfiTrans.
    #[must_use]
    pub fn new() -> Self {
        Self::default()
    }
}

impl A2aTextAgentHandler for InfiTransTextAgent {
    fn handle_text_message<'a>(
        &'a self,
        _ctx: &'a RequestContext,
        intent: &'a str,
        req: &'a InboundSendRequest,
    ) -> BoxFuture<'a, GapResult<Option<A2aTask>>> {
        Box::pin(async move {
            let trimmed = intent.trim();
            let lower = trimmed.to_ascii_lowercase();

            // Let deterministic `gap.resolve` handle generic graph/discovery lookups unless the caller
            // explicitly addresses translation workflows, status, languages/domains, receipts, or asks
            // for interactive clarification.
            let matches_infitrans = lower.contains("translate")
                || lower.contains("infitrans")
                || lower.contains("xliff")
                || lower.contains("glossary")
                || lower.contains("receipt")
                || lower.contains("clarify");
            if !matches_infitrans {
                return Ok(None);
            }

            let n = self.seq.fetch_add(1, Ordering::AcqRel) + 1;
            let (state, reply) = if lower.contains("clarify")
                || (lower.contains("translate") && lower.contains("?") && !lower.contains("from"))
            {
                (
                    A2aTaskState::InputRequired,
                    format!(
                        "InfiTrans clarification #{n}: please specify source_lang (or 'auto'), target_lang (ISO 639-1), and domain (general, it, legal, medical, finance, marketing) for: {trimmed}"
                    ),
                )
            } else {
                (
                    A2aTaskState::Completed,
                    format!(
                        "InfiTrans GAP v2.2.0 native agent ready (Zero-MCP): discover schemas/enums/approvals via POST /gap/ngc/v1/Describe, send deterministic GraphQL via application/gapql A2A DataPart (data: {{ gapql }}) or POST /graphql, upload binary documents via POST /api/upload, verify receipts via getJobReceipt/verifyReceipt, inspect A2A profiles/docs/ArtifactRef/CostBudgetCap, or run System-1 decisions via Query.gap.decide. Request: {trimmed}"
                    ),
                )
            };

            let task_id = format!("infitrans-a2a-{n}");
            let cid = req
                .message
                .context_id
                .clone()
                .unwrap_or_else(|| format!("ctx-{task_id}"));

            Ok(Some(A2aTask {
                id: task_id.clone(),
                context_id: cid.clone(),
                status: A2aTaskStatus {
                    state,
                    message: Some(A2aMessage {
                        message_id: format!("msg-infitrans-{n}"),
                        context_id: Some(cid),
                        task_id: Some(task_id),
                        role: A2aRole::Agent,
                        parts: vec![A2aPart::Text {
                            text: reply.clone(),
                            metadata: BTreeMap::new(),
                        }],
                        metadata: BTreeMap::new(),
                        extensions: Vec::new(),
                        reference_task_ids: Vec::new(),
                    }),
                    timestamp: None,
                },
                artifacts: vec![A2aArtifact {
                    artifact_id: format!("art-infitrans-{n}"),
                    name: Some("infitrans-a2a-response".to_owned()),
                    description: Some("InfiTrans native GAP v2.2.0 text agent output".to_owned()),
                    parts: vec![A2aPart::Text {
                        text: reply,
                        metadata: BTreeMap::new(),
                    }],
                    metadata: BTreeMap::new(),
                    extensions: Vec::new(),
                }],
                history: Vec::new(),
                metadata: BTreeMap::new(),
            }))
        })
    }
}

/// Shared state for proxy forwarding and optional SPA static asset serving.
#[derive(Clone)]
pub struct GatewayProxyState {
    backend_base_url: Arc<String>,
    frontend_dir: Option<Arc<PathBuf>>,
    client: Client<HttpConnector, Body>,
}

impl std::fmt::Debug for GatewayProxyState {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("GatewayProxyState")
            .field("backend_base_url", &self.backend_base_url)
            .field("frontend_dir", &self.frontend_dir)
            .finish_non_exhaustive()
    }
}

impl GatewayProxyState {
    /// Creates a proxy state targeting `backend_base_url` and optional `frontend_dir`.
    #[must_use]
    pub fn new(backend_base_url: impl Into<String>, frontend_dir: Option<PathBuf>) -> Self {
        let mut connector = HttpConnector::new();
        connector.enforce_http(false);
        let client = Client::builder(TokioExecutor::new()).build(connector);
        let cleaned = backend_base_url.into().trim_end_matches('/').to_owned();
        let canonical_frontend = frontend_dir.and_then(|d| match std::fs::canonicalize(&d) {
            Ok(canon) => Some(Arc::new(canon)),
            Err(err) => {
                tracing::warn!(
                    frontend_dir = %d.display(),
                    error = %err,
                    "FRONTEND_DIR could not be canonicalized; static SPA fallback disabled"
                );
                None
            }
        });
        Self {
            backend_base_url: Arc::new(cleaned),
            frontend_dir: canonical_frontend,
            client,
        }
    }
}

/// Builds the canonical Strict Zero-MCP `404` JSON response (`GAP_ZERO_MCP_POLICY`).
#[must_use]
pub fn zero_mcp_error_response() -> Response<Body> {
    let payload = json!({
        "error": {
            "code": "GAP_ZERO_MCP_POLICY",
            "message": "MCP endpoints (/mcp) are disabled under InfiTrans Strict Zero-MCP policy"
        }
    });
    let mut resp = Response::new(Body::from(payload.to_string()));
    *resp.status_mut() = StatusCode::NOT_FOUND;
    resp.headers_mut()
        .insert(CONTENT_TYPE, HeaderValue::from_static("application/json"));
    resp.headers_mut().insert(
        HeaderName::from_static("x-gap-zero-mcp"),
        HeaderValue::from_static("enforced"),
    );
    resp
}

fn json_error_response(status: StatusCode, code: &str, message: &str) -> Response<Body> {
    let payload = json!({
        "error": {
            "code": code,
            "message": message
        }
    });
    let mut resp = Response::new(Body::from(payload.to_string()));
    *resp.status_mut() = status;
    resp.headers_mut()
        .insert(CONTENT_TYPE, HeaderValue::from_static("application/json"));
    resp
}

fn decode_percent_once(raw: &str) -> Option<String> {
    let bytes = raw.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0usize;
    while i < bytes.len() {
        let b = bytes[i];
        if b < 0x20 || b == 0x7f || b == b'\\' {
            return None;
        }
        if b == b'%' {
            if i + 2 >= bytes.len() {
                return None;
            }
            let hi = (bytes[i + 1] as char).to_digit(16)?;
            let lo = (bytes[i + 2] as char).to_digit(16)?;
            let decoded = u8::try_from((hi << 4) | lo).ok()?;
            if decoded < 0x20 || decoded == 0x7f || decoded == b'\\' {
                return None;
            }
            out.push(decoded);
            i += 3;
        } else {
            out.push(b);
            i += 1;
        }
    }
    String::from_utf8(out).ok()
}

/// Normalizes a raw HTTP URI path (percent-decoding once, stripping matrix `;...` parameters,
/// collapsing empty/`.` segments) and rejects traversal (`..`), `%2e`, `\`, `%5c`, or control chars.
fn normalize_and_validate_path(raw_path: &str) -> Option<String> {
    let lower_raw = raw_path.to_ascii_lowercase();
    if lower_raw.contains("%2e") || lower_raw.contains("%5c") {
        return None;
    }
    let decoded = decode_percent_once(raw_path)?;
    let mut segments: Vec<&str> = Vec::new();
    for seg in decoded.split('/') {
        let base = seg.split(';').next().unwrap_or("");
        if base.is_empty() || base == "." {
            continue;
        }
        if base == ".." {
            return None;
        }
        segments.push(base);
    }
    if segments.is_empty() {
        Some("/".to_owned())
    } else {
        Some(format!("/{}", segments.join("/")))
    }
}

fn is_safe_binary_id(id: &str) -> bool {
    !id.is_empty()
        && id != "."
        && id != ".."
        && id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-'))
}

/// Returns `true` ONLY for case-sensitive exact single-segment ID binary routes
/// (`/api/jobs/<id>/xliff`, `/api/jobs/<id>/segments/reconstruct`, `/api/upload/<id>/xliff`,
/// `/api/download/<id>`) whose `<id>` contains exclusively ASCII `[A-Za-z0-9._-]+`.
fn is_safe_binary_id_proxy_path(norm_path: &str) -> bool {
    if let Some(rest) = norm_path.strip_prefix("/api/jobs/") {
        if let Some(id) = rest.strip_suffix("/xliff") {
            return is_safe_binary_id(id);
        }
        if let Some(id) = rest.strip_suffix("/segments/reconstruct") {
            return is_safe_binary_id(id);
        }
        return false;
    }
    if let Some(rest) = norm_path.strip_prefix("/api/upload/") {
        return rest.strip_suffix("/xliff").is_some_and(is_safe_binary_id);
    }
    if let Some(id) = norm_path.strip_prefix("/api/download/") {
        return is_safe_binary_id(id);
    }
    false
}

fn is_normalized_mcp_path(normalized_path: &str) -> bool {
    let lower = normalized_path.to_ascii_lowercase();
    let segments: Vec<&str> = lower
        .trim_start_matches('/')
        .split('/')
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .collect();
    const UNCONDITIONAL_PREFIXES: [&str; 7] =
        ["mcp ", "mcp%", "mcp;", "mcp#", "mcp?", "mcp,", "mcp:"];
    if segments.iter().any(|&seg| {
        seg == "mcp"
            || UNCONDITIONAL_PREFIXES
                .iter()
                .any(|prefix| seg.starts_with(prefix))
    }) {
        return true;
    }
    if is_safe_binary_id_proxy_path(normalized_path) {
        return false;
    }
    const SAFE_ID_PREFIXES: [&str; 3] = ["mcp.", "mcp-", "mcp_"];
    segments
        .iter()
        .any(|&seg| SAFE_ID_PREFIXES.iter().any(|prefix| seg.starts_with(prefix)))
}

/// Returns `true` for paths enforced under Strict Zero-MCP blocking (including percent-encoded,
/// matrix-parameter, case-folded, and dot-collapsed `/mcp` variants).
#[must_use]
pub fn is_mcp_path(path: &str) -> bool {
    normalize_and_validate_path(path).is_some_and(|norm| is_normalized_mcp_path(&norm))
}

/// Returns `true` for routes that must be streamed directly to the FastAPI backend.
#[must_use]
pub fn should_proxy_to_backend(path: &str) -> bool {
    if matches!(
        path,
        "/api/upload"
            | "/api/import-xliff"
            | "/api/glossary/upload"
            | "/api/glossary/export"
            | "/api/health"
            | "/.well-known/jwks.json"
            | "/ag-ui"
    ) {
        return true;
    }

    if path.starts_with("/api/download/") || path.starts_with("/ag-ui/") {
        return true;
    }

    if let Some(id) = path
        .strip_prefix("/api/upload/")
        .and_then(|rest| rest.strip_suffix("/xliff"))
    {
        return !id.is_empty() && !id.contains('/');
    }

    if let Some(rest) = path.strip_prefix("/api/jobs/") {
        if let Some(id) = rest.strip_suffix("/xliff") {
            return !id.is_empty() && !id.contains('/');
        }
        if let Some(id) = rest.strip_suffix("/segments/reconstruct") {
            return !id.is_empty() && !id.contains('/');
        }
    }

    false
}

fn is_upload_proxy_path(norm_path: &str) -> bool {
    matches!(
        norm_path,
        "/api/upload" | "/api/import-xliff" | "/api/glossary/upload"
    ) || norm_path
        .strip_prefix("/api/upload/")
        .and_then(|rest| rest.strip_suffix("/xliff"))
        .is_some_and(|id| !id.is_empty() && !id.contains('/'))
        || norm_path
            .strip_prefix("/api/jobs/")
            .and_then(|rest| rest.strip_suffix("/xliff"))
            .is_some_and(|id| !id.is_empty() && !id.contains('/'))
}

fn proxy_body_limit_bytes(norm_path: &str) -> usize {
    if is_upload_proxy_path(norm_path) {
        MAX_UPLOAD_PROXY_BODY_BYTES
    } else {
        MAX_STANDARD_PROXY_BODY_BYTES
    }
}

/// Outermost guard enforcing path normalization/traversal blocking, Strict Zero-MCP (`/mcp*` -> `404`),
/// and proxying intercepted backend routes (`/ag-ui*`, `/.well-known/jwks.json`, `/api/health`,
/// binary routes) cleanly without overlapping routes registered on `gap-server`'s router.
pub async fn zero_mcp_and_proxy_middleware(
    State(state): State<GatewayProxyState>,
    req: Request<Body>,
    next: Next,
) -> Response<Body> {
    let raw_path = req.uri().path();
    let Some(norm_path) = normalize_and_validate_path(raw_path) else {
        return json_error_response(
            StatusCode::NOT_FOUND,
            "GAP_INVALID_PATH",
            "disallowed or malformed request path",
        );
    };
    if is_normalized_mcp_path(&norm_path) {
        return zero_mcp_error_response();
    }
    if should_proxy_to_backend(&norm_path) {
        return proxy_request(&state, req, &norm_path).await;
    }
    next.run(req).await
}

fn is_hop_by_hop_header(lower_name: &str) -> bool {
    matches!(
        lower_name,
        "connection"
            | "keep-alive"
            | "proxy-authenticate"
            | "proxy-authorization"
            | "te"
            | "trailers"
            | "transfer-encoding"
            | "upgrade"
            | "proxy-connection"
    )
}

/// Maximum JSON nesting depth inspected for spoofed `OPS-056` provenance attributes.
pub const MAX_OPS056_JSON_DEPTH: usize = 64;

/// Canonical set of caller-supplied `OPS-056` transport provenance headers that MUST be rejected
/// (`403 GAP_FORBIDDEN`) on native GAP routes and stripped on proxied FastAPI routes.
pub const SPOOFED_ORIGIN_HEADERS: &[&str] = &[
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
];

fn is_normalized_spoofed_origin_name(normalized_underscore_lower: &str) -> bool {
    matches!(
        normalized_underscore_lower,
        "transport_origin"
            | "x_transport_origin"
            | "gap_transport_origin"
            | "x_gap_transport_origin"
            | "transport_uid"
            | "x_transport_uid"
            | "gap_transport_uid"
            | "x_gap_transport_uid"
            | "transport_fingerprint"
            | "x_transport_fingerprint"
            | "gap_transport_fingerprint"
            | "x_gap_transport_fingerprint"
            | "peer_uid"
    ) || normalized_underscore_lower.starts_with("gap_transport_")
        || normalized_underscore_lower.starts_with("x_gap_transport_")
}

fn has_spoofed_origin_header(headers: &HeaderMap) -> bool {
    headers.keys().any(|name| {
        let normalized = name.as_str().to_ascii_lowercase().replace('-', "_");
        is_normalized_spoofed_origin_name(&normalized)
    })
}

fn is_untrusted_proxy_header(lower_name: &str) -> bool {
    let normalized = lower_name.to_ascii_lowercase().replace('-', "_");
    is_normalized_spoofed_origin_name(&normalized)
        || matches!(
            normalized.as_str(),
            "x_gap_connector_auth"
                | "x_gap_tenant_id"
                | "x_client_cert_verified"
                | "x_forwarded_for"
                | "x_forwarded_host"
                | "x_forwarded_proto"
                | "x_real_ip"
                | "forwarded"
        )
}

fn is_provenance_container_key(key: &str) -> bool {
    let normalized = key.trim().to_ascii_lowercase().replace('-', "_");
    matches!(
        normalized.as_str(),
        "extensions" | "gap" | "headers" | "principal" | "transport" | "auth" | "provenance"
    )
}

fn is_spoofed_origin_json_key_with_context(key: &str, in_provenance_container: bool) -> bool {
    let normalized = key.trim().to_ascii_lowercase().replace('-', "_");
    let compact = normalized.replace('_', "");
    if matches!(
        compact.as_str(),
        "transportorigin"
            | "xtransportorigin"
            | "gaptransportorigin"
            | "xgaptransportorigin"
            | "transportuid"
            | "xtransportuid"
            | "gaptransportuid"
            | "xgaptransportuid"
            | "transportfingerprint"
            | "xtransportfingerprint"
            | "gaptransportfingerprint"
            | "xgaptransportfingerprint"
            | "peeruid"
    ) || compact.starts_with("gaptransport")
        || compact.starts_with("xgaptransport")
    {
        return true;
    }
    in_provenance_container && compact == "origin"
}

/// Returns `true` when a JSON key matches any normalized spoofed `OPS-056` transport provenance
/// identifier (regardless of case, hyphens, or underscores).
#[must_use]
pub fn is_spoofed_origin_json_key(key: &str) -> bool {
    is_spoofed_origin_json_key_with_context(key, false)
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum JsonProvenanceScan {
    Clean,
    Spoofed,
    DepthExceeded,
}

fn scan_spoofed_origin_in_json_with_context(
    root: &Value,
    max_depth: usize,
    initial_in_container: bool,
) -> JsonProvenanceScan {
    let mut stack: Vec<(usize, bool, &Value)> = Vec::new();
    match root {
        Value::Object(_) | Value::Array(_) => stack.push((1, initial_in_container, root)),
        _ => return JsonProvenanceScan::Clean,
    }
    while let Some((depth, in_container, val)) = stack.pop() {
        if depth > max_depth {
            return JsonProvenanceScan::DepthExceeded;
        }
        match val {
            Value::Object(map) => {
                for (k, v) in map {
                    if is_spoofed_origin_json_key_with_context(k, in_container) {
                        return JsonProvenanceScan::Spoofed;
                    }
                    if matches!(v, Value::Object(_) | Value::Array(_)) {
                        let next_in = in_container || is_provenance_container_key(k);
                        stack.push((depth + 1, next_in, v));
                    }
                }
            }
            Value::Array(items) => {
                for item in items {
                    if matches!(item, Value::Object(_) | Value::Array(_)) {
                        stack.push((depth + 1, in_container, item));
                    }
                }
            }
            _ => {}
        }
    }
    JsonProvenanceScan::Clean
}

fn scan_spoofed_origin_in_json(root: &Value, max_depth: usize) -> JsonProvenanceScan {
    scan_spoofed_origin_in_json_with_context(root, max_depth, false)
}

fn inspect_ops056_json_body_with_context(
    bytes: &[u8],
    max_depth: usize,
    initial_in_container: bool,
) -> Option<Response<Body>> {
    if bytes.trim_ascii().is_empty() {
        return None;
    }
    if let Err(err) = check_json_depth(bytes, max_depth) {
        return Some(ops056_error_response(
            StatusCode::BAD_REQUEST,
            "GAP_BAD_REQUEST",
            err.message(),
        ));
    }
    if let Ok(val) = serde_json::from_slice::<Value>(bytes) {
        match scan_spoofed_origin_in_json_with_context(&val, max_depth, initial_in_container) {
            JsonProvenanceScan::Spoofed => {
                return Some(ops056_error_response(
                    StatusCode::FORBIDDEN,
                    "GAP_FORBIDDEN",
                    "caller-supplied transport provenance attributes are forbidden (OPS-056)",
                ));
            }
            JsonProvenanceScan::DepthExceeded => {
                return Some(ops056_error_response(
                    StatusCode::BAD_REQUEST,
                    "GAP_BAD_REQUEST",
                    "JSON structural nesting depth exceeds limit",
                ));
            }
            JsonProvenanceScan::Clean => {}
        }
    }
    None
}

fn inspect_ops056_json_body(bytes: &[u8], max_depth: usize) -> Option<Response<Body>> {
    inspect_ops056_json_body_with_context(bytes, max_depth, false)
}

fn decode_form_component(raw: &str) -> String {
    let bytes = raw.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0usize;
    while i < bytes.len() {
        let b = bytes[i];
        if b == b'+' {
            out.push(b' ');
            i += 1;
        } else if b == b'%'
            && i + 2 < bytes.len()
            && let (Some(hi), Some(lo)) = (
                (bytes[i + 1] as char).to_digit(16),
                (bytes[i + 2] as char).to_digit(16),
            )
            && let Ok(decoded) = u8::try_from((hi << 4) | lo)
        {
            out.push(decoded);
            i += 3;
        } else {
            out.push(b);
            i += 1;
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}

fn inspect_ops056_query_params(
    raw_query: Option<&str>,
    max_depth: usize,
) -> Option<Response<Body>> {
    let query = raw_query?;
    if query.is_empty() {
        return None;
    }
    for pair in query.split('&') {
        if pair.is_empty() {
            continue;
        }
        let (raw_k, raw_v) = pair.split_once('=').unwrap_or((pair, ""));
        let key = decode_form_component(raw_k);
        if is_spoofed_origin_json_key(&key) {
            return Some(ops056_error_response(
                StatusCode::FORBIDDEN,
                "GAP_FORBIDDEN",
                "caller-supplied transport provenance query parameter is forbidden (OPS-056)",
            ));
        }
        let val = decode_form_component(raw_v);
        let key_norm = key.trim().to_ascii_lowercase();
        let trimmed_val = val.trim_start();
        if matches!(key_norm.as_str(), "variables" | "extensions")
            || trimmed_val.starts_with('{')
            || trimmed_val.starts_with('[')
        {
            let initial_in_container = is_provenance_container_key(&key);
            if let Some(err_resp) =
                inspect_ops056_json_body_with_context(val.as_bytes(), max_depth, initial_in_container)
            {
                return Some(err_resp);
            }
        }
    }
    None
}

fn ops056_error_response(status: StatusCode, code: &str, message: &str) -> Response<Body> {
    let payload = json!({
        "error": {
            "code": code,
            "message": message
        },
        "errors": [{
            "message": message,
            "extensions": { "code": code }
        }]
    });
    let mut resp = Response::new(Body::from(payload.to_string()));
    *resp.status_mut() = status;
    resp.headers_mut()
        .insert(CONTENT_TYPE, HeaderValue::from_static("application/json"));
    resp
}

fn build_graphql_http_response(
    status: StatusCode,
    media: NegotiatedMedia,
    body: Vec<u8>,
) -> Response<Body> {
    build_graphql_http_frames(status, media, &[body])
}

fn build_graphql_http_frames(
    status: StatusCode,
    media: NegotiatedMedia,
    frames: &[Vec<u8>],
) -> Response<Body> {
    let wire_body = match media {
        NegotiatedMedia::EventStream => {
            let mut sse = Vec::new();
            for frame in frames {
                sse.extend_from_slice(&format_sse_next(frame));
            }
            sse.extend_from_slice(&format_sse_complete());
            sse
        }
        NegotiatedMedia::GraphqlResponseJson | NegotiatedMedia::LegacyApplicationJson => {
            frames.first().cloned().unwrap_or_default()
        }
    };
    let mut resp = Response::new(Body::from(wire_body));
    *resp.status_mut() = status;
    let content_type = match media {
        NegotiatedMedia::GraphqlResponseJson => "application/graphql-response+json; charset=utf-8",
        NegotiatedMedia::LegacyApplicationJson => "application/json; charset=utf-8",
        NegotiatedMedia::EventStream => "text/event-stream; charset=utf-8",
    };
    if let Ok(val) = HeaderValue::from_str(content_type) {
        resp.headers_mut().insert(CONTENT_TYPE, val);
    }
    if media == NegotiatedMedia::EventStream {
        resp.headers_mut().insert(
            axum::http::header::CACHE_CONTROL,
            HeaderValue::from_static("no-cache"),
        );
    }
    resp
}

fn status_for_graphql_response(resp: &GraphqlResponse) -> StatusCode {
    if resp.data.is_some() {
        return StatusCode::OK;
    }
    for err in &resp.errors {
        match err.extensions.code {
            ErrorCode::Unauthenticated => return StatusCode::UNAUTHORIZED,
            ErrorCode::Forbidden
            | ErrorCode::AuthRequired
            | ErrorCode::ApprovalRequired
            | ErrorCode::TenantMismatch => return StatusCode::FORBIDDEN,
            ErrorCode::RateLimited | ErrorCode::BudgetExceeded => {
                return StatusCode::TOO_MANY_REQUESTS;
            }
            ErrorCode::Overloaded | ErrorCode::BranchUnavailable => {
                return StatusCode::SERVICE_UNAVAILABLE;
            }
            ErrorCode::DeadlineExceeded | ErrorCode::BranchTimeout => {
                return StatusCode::REQUEST_TIMEOUT;
            }
            _ => {}
        }
    }
    StatusCode::OK
}

fn error_graphql_response(err: GapError) -> GraphqlResponse {
    GraphqlResponse {
        data: None,
        errors: vec![err],
        extensions: Map::new(),
    }
}

fn parse_client_deadline_ms(headers: &HeaderMap) -> Option<u64> {
    headers
        .get("x-gap-deadline-ms")
        .and_then(|v| v.to_str().ok())
        .and_then(|s| s.trim().parse::<u64>().ok())
}

const MAX_EXPANDED_FIELDS: u64 = 4_096;
const PRE_GUARD_PARSER_RECURSION_LIMIT: usize = 256;
const PRE_GUARD_PARSER_TOKEN_LIMIT: usize = 100_000;
const MAX_EMBEDDED_GAPQL_DEPTH: usize = 4;

#[derive(Clone, Copy)]
struct FragMetrics {
    expanded_fields: u64,
    expanded_aliases: u64,
    root_fields: u64,
    selection_depth: u64,
}

fn measure_ast_selections(
    selections: &[Selection],
    fragments: &HashMap<&str, &[Selection]>,
    visiting: &mut HashSet<String>,
    memo: &mut HashMap<String, FragMetrics>,
) -> Result<FragMetrics, GapError> {
    let mut expanded_fields = 0_u64;
    let mut expanded_aliases = 0_u64;
    let mut root_fields = 0_u64;
    let mut selection_depth = 0_u64;

    for sel in selections {
        match sel {
            Selection::Field(field) => {
                root_fields = root_fields.saturating_add(1);
                expanded_fields = expanded_fields.saturating_add(1);
                if field.alias.is_some() {
                    expanded_aliases = expanded_aliases.saturating_add(1);
                }
                let child = measure_ast_selections(
                    &field.selection_set,
                    fragments,
                    visiting,
                    memo,
                )?;
                expanded_fields = expanded_fields.saturating_add(child.expanded_fields);
                expanded_aliases = expanded_aliases.saturating_add(child.expanded_aliases);
                selection_depth = selection_depth.max(child.selection_depth.saturating_add(1));
            }
            Selection::InlineFragment(inline) => {
                let child = measure_ast_selections(
                    &inline.selection_set,
                    fragments,
                    visiting,
                    memo,
                )?;
                root_fields = root_fields.saturating_add(child.root_fields);
                expanded_fields = expanded_fields.saturating_add(child.expanded_fields);
                expanded_aliases = expanded_aliases.saturating_add(child.expanded_aliases);
                selection_depth = selection_depth.max(child.selection_depth);
            }
            Selection::FragmentSpread(spread) => {
                let name = spread.fragment_name.as_str();
                if let Some(&cached) = memo.get(name) {
                    root_fields = root_fields.saturating_add(cached.root_fields);
                    expanded_fields = expanded_fields
                        .saturating_add(1)
                        .saturating_add(cached.expanded_fields);
                    expanded_aliases = expanded_aliases.saturating_add(cached.expanded_aliases);
                    selection_depth = selection_depth.max(cached.selection_depth);
                    continue;
                }
                if !visiting.insert(name.to_owned()) {
                    return Err(GapError::new(
                        ErrorCode::ValidationError,
                        format!("cyclic fragment spread `{name}`"),
                    ));
                }
                let child = if let Some(frag_sels) = fragments.get(name) {
                    measure_ast_selections(frag_sels, fragments, visiting, memo)?
                } else {
                    FragMetrics {
                        expanded_fields: 1,
                        expanded_aliases: 0,
                        root_fields: 0,
                        selection_depth: 0,
                    }
                };
                visiting.remove(name);
                memo.insert(name.to_owned(), child);
                root_fields = root_fields.saturating_add(child.root_fields);
                expanded_fields = expanded_fields
                    .saturating_add(1)
                    .saturating_add(child.expanded_fields);
                expanded_aliases = expanded_aliases.saturating_add(child.expanded_aliases);
                selection_depth = selection_depth.max(child.selection_depth);
            }
        }
    }

    Ok(FragMetrics {
        expanded_fields,
        expanded_aliases,
        root_fields,
        selection_depth,
    })
}

const MAX_EMBEDDED_JSON_DEPTH: usize = 32;
const MAX_EMBEDDED_AST_EXPANSION_BYTES: usize = 2 * 1024 * 1024;
const MAX_EMBEDDED_AST_NODES: usize = 4_096;
const MAX_EMBEDDED_AST_SCAN_NODES: usize = 16_384;
const MAX_EMBEDDED_JSON_SCAN_NODES: usize = 100_000;

/// Maximum number of operations allowed in a single JSON batch array on `POST /graphql`.
pub const MAX_GRAPHQL_BATCH_SIZE: usize = 32;

#[derive(Default)]
struct AstExpandBudget {
    bytes: usize,
    nodes: usize,
    gapql_parses: usize,
    ast_scan_nodes: usize,
    json_scan_nodes: usize,
}

impl AstExpandBudget {
    fn charge_gapql_parse(&mut self, limits: &LimitsConfig) -> Result<(), GapError> {
        let cap = usize::try_from(limits.max_pipeline_steps)
            .unwrap_or(64)
            .clamp(64, 128);
        self.gapql_parses = self.gapql_parses.saturating_add(1);
        if self.gapql_parses > cap {
            return Err(GapError::new(
                ErrorCode::ComplexityExceeded,
                format!("embedded gapql parse count exceeds maximum {cap}"),
            ));
        }
        Ok(())
    }

    fn charge_ast_scan_node(&mut self) -> Result<(), GapError> {
        self.ast_scan_nodes = self.ast_scan_nodes.saturating_add(1);
        if self.ast_scan_nodes > MAX_EMBEDDED_AST_SCAN_NODES {
            return Err(GapError::new(
                ErrorCode::ComplexityExceeded,
                format!(
                    "embedded AST scan node count exceeds maximum {MAX_EMBEDDED_AST_SCAN_NODES}"
                ),
            ));
        }
        Ok(())
    }

    fn charge_json_scan_node(&mut self) -> Result<(), GapError> {
        self.json_scan_nodes = self.json_scan_nodes.saturating_add(1);
        if self.json_scan_nodes > MAX_EMBEDDED_JSON_SCAN_NODES {
            return Err(GapError::new(
                ErrorCode::ComplexityExceeded,
                format!(
                    "embedded JSON scan node count exceeds maximum {MAX_EMBEDDED_JSON_SCAN_NODES}"
                ),
            ));
        }
        Ok(())
    }

    fn charge_node(&mut self) -> Result<(), GapError> {
        self.nodes = self.nodes.saturating_add(1);
        if self.nodes > MAX_EMBEDDED_AST_NODES {
            return Err(GapError::new(
                ErrorCode::ComplexityExceeded,
                format!("embedded AST expansion node count exceeds maximum {MAX_EMBEDDED_AST_NODES}"),
            ));
        }
        Ok(())
    }

    fn charge_bytes(&mut self, n: usize) -> Result<(), GapError> {
        self.bytes = self.bytes.saturating_add(n);
        if self.bytes > MAX_EMBEDDED_AST_EXPANSION_BYTES {
            return Err(GapError::new(
                ErrorCode::ComplexityExceeded,
                format!(
                    "embedded AST expansion size exceeds maximum {MAX_EMBEDDED_AST_EXPANSION_BYTES} bytes"
                ),
            ));
        }
        Ok(())
    }

    fn charge_json_value(&mut self, val: &Value, depth: usize) -> Result<(), GapError> {
        if depth > MAX_EMBEDDED_JSON_DEPTH {
            return Err(GapError::new(
                ErrorCode::DepthExceeded,
                "embedded AST value nesting depth exceeds limit",
            ));
        }
        self.charge_node()?;
        match val {
            Value::Null | Value::Bool(_) => self.charge_bytes(5),
            Value::Number(_) => self.charge_bytes(24),
            Value::String(s) => self.charge_bytes(s.len().saturating_add(2)),
            Value::Array(items) => {
                self.charge_bytes(2)?;
                for item in items {
                    self.charge_json_value(item, depth + 1)?;
                }
                Ok(())
            }
            Value::Object(map) => self.charge_json_map(map, depth),
        }
    }

    fn charge_json_map(
        &mut self,
        map: &serde_json::Map<String, Value>,
        depth: usize,
    ) -> Result<(), GapError> {
        if depth > MAX_EMBEDDED_JSON_DEPTH {
            return Err(GapError::new(
                ErrorCode::DepthExceeded,
                "embedded AST value nesting depth exceeds limit",
            ));
        }
        self.charge_bytes(2)?;
        for (k, v) in map {
            self.charge_bytes(k.len().saturating_add(3))?;
            self.charge_json_value(v, depth + 1)?;
        }
        Ok(())
    }
}

#[derive(Clone, Copy)]
struct VarScope<'a> {
    outer: Option<&'a serde_json::Map<String, Value>>,
    defaults: Option<&'a serde_json::Map<String, Value>>,
}

impl<'a> VarScope<'a> {
    fn get(&self, name: &str) -> Option<&'a Value> {
        self.outer
            .and_then(|m| m.get(name))
            .or_else(|| self.defaults.and_then(|m| m.get(name)))
    }
}

#[derive(Clone)]
enum SiblingVars<'a> {
    Borrowed(&'a serde_json::Map<String, Value>),
    Owned(Arc<serde_json::Map<String, Value>>),
}

impl<'a> SiblingVars<'a> {
    fn as_map(&self) -> &serde_json::Map<String, Value> {
        match self {
            Self::Borrowed(m) => m,
            Self::Owned(m) => m.as_ref(),
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Hash)]
enum SiblingVarsKey {
    None,
    Var(String),
    Inline(usize),
}

fn ast_value_to_json_value(
    val: &AstValue,
    scope: VarScope<'_>,
    depth: usize,
    budget: &mut AstExpandBudget,
) -> Result<Option<Value>, GapError> {
    if depth > MAX_EMBEDDED_JSON_DEPTH {
        return Err(GapError::new(
            ErrorCode::DepthExceeded,
            "embedded AST value nesting depth exceeds limit",
        ));
    }
    budget.charge_node()?;
    match val {
        AstValue::Null => {
            budget.charge_bytes(4)?;
            Ok(Some(Value::Null))
        }
        AstValue::Boolean(b) => {
            budget.charge_bytes(5)?;
            Ok(Some(Value::Bool(*b)))
        }
        AstValue::Int(i) => {
            budget.charge_bytes(i.as_str().len())?;
            Ok(i.as_str().parse::<i64>().ok().map(Value::from))
        }
        AstValue::Float(f) => {
            budget.charge_bytes(f.as_str().len())?;
            Ok(f.try_to_f64()
                .ok()
                .and_then(serde_json::Number::from_f64)
                .map(Value::Number))
        }
        AstValue::String(s) => {
            budget.charge_bytes(s.len().saturating_add(2))?;
            Ok(Some(Value::String(s.to_string())))
        }
        AstValue::Enum(e) => {
            budget.charge_bytes(e.as_str().len().saturating_add(2))?;
            Ok(Some(Value::String(e.as_str().to_owned())))
        }
        AstValue::Variable(var) => match scope.get(var.as_str()) {
            Some(v) => {
                budget.charge_json_value(v, depth)?;
                Ok(Some(v.clone()))
            }
            None => Ok(None),
        },
        AstValue::List(items) => {
            budget.charge_bytes(2)?;
            let mut out = Vec::with_capacity(items.len().min(MAX_EMBEDDED_AST_NODES));
            for item in items {
                let jv = ast_value_to_json_value(item.as_ref(), scope, depth + 1, budget)?
                    .unwrap_or(Value::Null);
                out.push(jv);
            }
            Ok(Some(Value::Array(out)))
        }
        AstValue::Object(entries) => {
            budget.charge_bytes(2)?;
            let mut seen_keys: HashSet<&str> = HashSet::with_capacity(entries.len());
            let mut map = serde_json::Map::new();
            for (k, v) in entries {
                if !seen_keys.insert(k.as_str()) {
                    return Err(GapError::new(
                        ErrorCode::ValidationError,
                        format!("duplicate input object field `{}` is not permitted", k.as_str()),
                    ));
                }
                budget.charge_bytes(k.as_str().len().saturating_add(3))?;
                if let Some(jv) = ast_value_to_json_value(v.as_ref(), scope, depth + 1, budget)? {
                    map.insert(k.as_str().to_owned(), jv);
                }
            }
            Ok(Some(Value::Object(map)))
        }
    }
}

fn ast_object_to_json_map(
    entries: &[(apollo_compiler::Name, apollo_compiler::Node<AstValue>)],
    scope: VarScope<'_>,
    budget: &mut AstExpandBudget,
) -> Result<serde_json::Map<String, Value>, GapError> {
    budget.charge_bytes(2)?;
    let mut seen_keys: HashSet<&str> = HashSet::with_capacity(entries.len());
    let mut map = serde_json::Map::new();
    for (k, v) in entries {
        if !seen_keys.insert(k.as_str()) {
            return Err(GapError::new(
                ErrorCode::ValidationError,
                format!("duplicate input object field `{}` is not permitted", k.as_str()),
            ));
        }
        budget.charge_bytes(k.as_str().len().saturating_add(3))?;
        if let Some(jv) = ast_value_to_json_value(v.as_ref(), scope, 1, budget)? {
            map.insert(k.as_str().to_owned(), jv);
        }
    }
    Ok(map)
}

fn resolve_sibling_vars<'a>(
    val: &AstValue,
    scope: VarScope<'a>,
    budget: &mut AstExpandBudget,
    inline_counter: &mut usize,
) -> Result<(Option<SiblingVars<'a>>, SiblingVarsKey), GapError> {
    match val {
        AstValue::Variable(var_name) => match scope
            .get(var_name.as_str())
            .and_then(Value::as_object)
        {
            Some(obj) => Ok((
                Some(SiblingVars::Borrowed(obj)),
                SiblingVarsKey::Var(var_name.as_str().to_owned()),
            )),
            None => Ok((None, SiblingVarsKey::None)),
        },
        AstValue::Object(inline_entries) => {
            let map = ast_object_to_json_map(inline_entries, scope, budget)?;
            *inline_counter = inline_counter.saturating_add(1);
            Ok((
                Some(SiblingVars::Owned(Arc::new(map))),
                SiblingVarsKey::Inline(*inline_counter),
            ))
        }
        _ => Ok((None, SiblingVarsKey::None)),
    }
}

type EmbeddedVarEntry<'a> = (String, Option<SiblingVars<'a>>);

#[allow(clippy::too_many_arguments)]
fn scan_ast_value_for_gapql_bombs<'a>(
    val: &AstValue,
    limits: &LimitsConfig,
    embed_depth: usize,
    scope: VarScope<'a>,
    in_gap_step_context: bool,
    check_steps_cap: bool,
    budget: &mut AstExpandBudget,
    inline_counter: &mut usize,
    seen_embedded_vars: &mut HashSet<(String, SiblingVarsKey)>,
    embedded_vars: &mut Vec<EmbeddedVarEntry<'a>>,
) -> Result<(), GapError> {
    if !in_gap_step_context {
        return Ok(());
    }
    budget.charge_ast_scan_node()?;
    match val {
        AstValue::Object(entries) => {
            let mut seen_keys: HashSet<&str> = HashSet::with_capacity(entries.len());
            for (k, _) in entries {
                if !seen_keys.insert(k.as_str()) {
                    return Err(GapError::new(
                        ErrorCode::ValidationError,
                        format!("duplicate input object field `{}` is not permitted", k.as_str()),
                    ));
                }
            }
            let (sibling_vars, sibling_key) =
                match entries.iter().find(|(k, _)| k.as_str() == "variables") {
                    Some((_, v)) => {
                        resolve_sibling_vars(v.as_ref(), scope, budget, inline_counter)?
                    }
                    None => (None, SiblingVarsKey::None),
                };
            for (k, v) in entries {
                if check_steps_cap
                    && k.as_str() == "steps"
                    && let AstValue::List(items) = v.as_ref()
                    && items.len() > limits.max_pipeline_steps as usize
                {
                    return Err(GapError::new(
                        ErrorCode::ComplexityExceeded,
                        format!(
                            "pipeline/task step count {} exceeds maximum {}",
                            items.len(),
                            limits.max_pipeline_steps
                        ),
                    ));
                }
                if k.as_str() == "gapql" {
                    match v.as_ref() {
                        AstValue::String(s) => {
                            check_graphql_document_expansion_limits_with_vars_inner(
                                s,
                                sibling_vars.as_ref().map(SiblingVars::as_map),
                                limits,
                                embed_depth + 1,
                                budget,
                            )?;
                        }
                        AstValue::Variable(var) => {
                            let dedup_key = (var.as_str().to_owned(), sibling_key.clone());
                            if seen_embedded_vars.insert(dedup_key) {
                                embedded_vars
                                    .push((var.as_str().to_owned(), sibling_vars.clone()));
                            }
                        }
                        _ => {
                            scan_ast_value_for_gapql_bombs(
                                v.as_ref(),
                                limits,
                                embed_depth,
                                scope,
                                true,
                                false,
                                budget,
                                inline_counter,
                                seen_embedded_vars,
                                embedded_vars,
                            )?;
                        }
                    }
                } else {
                    scan_ast_value_for_gapql_bombs(
                        v.as_ref(),
                        limits,
                        embed_depth,
                        scope,
                        true,
                        false,
                        budget,
                        inline_counter,
                        seen_embedded_vars,
                        embedded_vars,
                    )?;
                }
            }
        }
        AstValue::List(items) => {
            for item in items {
                scan_ast_value_for_gapql_bombs(
                    item.as_ref(),
                    limits,
                    embed_depth,
                    scope,
                    true,
                    false,
                    budget,
                    inline_counter,
                    seen_embedded_vars,
                    embedded_vars,
                )?;
            }
        }
        _ => {}
    }
    Ok(())
}

#[allow(clippy::too_many_arguments)]
fn scan_ast_selections_for_gapql_bombs<'a>(
    selections: &[Selection],
    limits: &LimitsConfig,
    embed_depth: usize,
    scope: VarScope<'a>,
    budget: &mut AstExpandBudget,
    inline_counter: &mut usize,
    seen_embedded_vars: &mut HashSet<(String, SiblingVarsKey)>,
    embedded_vars: &mut Vec<EmbeddedVarEntry<'a>>,
    embedded_input_vars: &mut HashSet<String>,
) -> Result<(), GapError> {
    for sel in selections {
        budget.charge_ast_scan_node()?;
        match sel {
            Selection::Field(field) => {
                let fname = field.name.as_str();
                let is_explain = fname == "explain";
                let is_gap_step_field = matches!(fname, "submitTask" | "runPipeline" | "pipeline");
                if is_explain || is_gap_step_field {
                    let mut seen_args: HashSet<&str> =
                        HashSet::with_capacity(field.arguments.len());
                    for arg in &field.arguments {
                        if !seen_args.insert(arg.name.as_str()) {
                            return Err(GapError::new(
                                ErrorCode::ValidationError,
                                format!(
                                    "duplicate argument `{}` on `{fname}` is not permitted",
                                    arg.name.as_str()
                                ),
                            ));
                        }
                    }
                }
                if is_explain {
                    let (explain_vars, explain_key) = match field
                        .arguments
                        .iter()
                        .find(|a| a.name.as_str() == "variables")
                    {
                        Some(a) => {
                            resolve_sibling_vars(a.value.as_ref(), scope, budget, inline_counter)?
                        }
                        None => (None, SiblingVarsKey::None),
                    };
                    for arg in &field.arguments {
                        if arg.name.as_str() == "document" {
                            match arg.value.as_ref() {
                                AstValue::String(s) => {
                                    check_graphql_document_expansion_limits_with_vars_inner(
                                        s,
                                        explain_vars.as_ref().map(SiblingVars::as_map),
                                        limits,
                                        embed_depth + 1,
                                        budget,
                                    )?;
                                }
                                AstValue::Variable(var) => {
                                    let dedup_key = (var.as_str().to_owned(), explain_key.clone());
                                    if seen_embedded_vars.insert(dedup_key) {
                                        embedded_vars
                                            .push((var.as_str().to_owned(), explain_vars.clone()));
                                    }
                                }
                                _ => {
                                    scan_ast_value_for_gapql_bombs(
                                        arg.value.as_ref(),
                                        limits,
                                        embed_depth,
                                        scope,
                                        true,
                                        false,
                                        budget,
                                        inline_counter,
                                        seen_embedded_vars,
                                        embedded_vars,
                                    )?;
                                }
                            }
                        } else {
                            scan_ast_value_for_gapql_bombs(
                                arg.value.as_ref(),
                                limits,
                                embed_depth,
                                scope,
                                true,
                                false,
                                budget,
                                inline_counter,
                                seen_embedded_vars,
                                embedded_vars,
                            )?;
                        }
                    }
                } else if is_gap_step_field {
                    for arg in &field.arguments {
                        let arg_name = arg.name.as_str();
                        if arg_name == "input"
                            && let AstValue::Variable(var) = arg.value.as_ref()
                        {
                            embedded_input_vars.insert(var.as_str().to_owned());
                        } else if arg_name == "gapql" {
                            match arg.value.as_ref() {
                                AstValue::String(s) => {
                                    check_graphql_document_expansion_limits_with_vars_inner(
                                        s,
                                        None,
                                        limits,
                                        embed_depth + 1,
                                        budget,
                                    )?;
                                }
                                AstValue::Variable(var) => {
                                    let dedup_key = (var.as_str().to_owned(), SiblingVarsKey::None);
                                    if seen_embedded_vars.insert(dedup_key) {
                                        embedded_vars.push((var.as_str().to_owned(), None));
                                    }
                                }
                                _ => {
                                    scan_ast_value_for_gapql_bombs(
                                        arg.value.as_ref(),
                                        limits,
                                        embed_depth,
                                        scope,
                                        true,
                                        false,
                                        budget,
                                        inline_counter,
                                        seen_embedded_vars,
                                        embedded_vars,
                                    )?;
                                }
                            }
                        } else {
                            scan_ast_value_for_gapql_bombs(
                                arg.value.as_ref(),
                                limits,
                                embed_depth,
                                scope,
                                true,
                                arg_name == "input",
                                budget,
                                inline_counter,
                                seen_embedded_vars,
                                embedded_vars,
                            )?;
                        }
                    }
                }
                scan_ast_selections_for_gapql_bombs(
                    &field.selection_set,
                    limits,
                    embed_depth,
                    scope,
                    budget,
                    inline_counter,
                    seen_embedded_vars,
                    embedded_vars,
                    embedded_input_vars,
                )?;
            }
            Selection::InlineFragment(inline) => {
                scan_ast_selections_for_gapql_bombs(
                    &inline.selection_set,
                    limits,
                    embed_depth,
                    scope,
                    budget,
                    inline_counter,
                    seen_embedded_vars,
                    embedded_vars,
                    embedded_input_vars,
                )?;
            }
            Selection::FragmentSpread(_) => {}
        }
    }
    Ok(())
}

fn collect_reachable_fragments<'a>(
    selections: &'a [Selection],
    fragments: &HashMap<&'a str, &'a [Selection]>,
    out: &mut HashSet<&'a str>,
) {
    for sel in selections {
        match sel {
            Selection::Field(field) => {
                collect_reachable_fragments(&field.selection_set, fragments, out);
            }
            Selection::InlineFragment(inline) => {
                collect_reachable_fragments(&inline.selection_set, fragments, out);
            }
            Selection::FragmentSpread(spread) => {
                let name = spread.fragment_name.as_str();
                if out.insert(name)
                    && let Some(frag_sels) = fragments.get(name)
                {
                    collect_reachable_fragments(frag_sels, fragments, out);
                }
            }
        }
    }
}

fn scan_json_map_for_gapql_bombs(
    map: &serde_json::Map<String, Value>,
    limits: &LimitsConfig,
    depth: usize,
    max_depth: usize,
    embed_depth: usize,
    skip_top_keys: Option<&HashSet<String>>,
    budget: &mut AstExpandBudget,
) -> Result<(), GapError> {
    budget.charge_json_scan_node()?;
    if depth > max_depth {
        return Err(GapError::new(
            ErrorCode::DepthExceeded,
            "JSON structural nesting depth exceeds limit",
        ));
    }
    let sibling_vars = map.get("variables").and_then(Value::as_object);
    for (k, v) in map {
        if depth == 0
            && let Some(skip) = skip_top_keys
            && skip.contains(k.as_str())
        {
            continue;
        }
        if k == "gapql"
            && let Some(s) = v.as_str()
        {
            check_graphql_document_expansion_limits_with_vars_inner(
                s,
                sibling_vars,
                limits,
                embed_depth + 1,
                budget,
            )?;
        } else {
            scan_json_for_gapql_bombs_inner(v, limits, depth + 1, max_depth, embed_depth, budget)?;
        }
    }
    Ok(())
}

fn scan_json_for_gapql_bombs_inner(
    val: &Value,
    limits: &LimitsConfig,
    depth: usize,
    max_depth: usize,
    embed_depth: usize,
    budget: &mut AstExpandBudget,
) -> Result<(), GapError> {
    budget.charge_json_scan_node()?;
    if depth > max_depth {
        return Err(GapError::new(
            ErrorCode::DepthExceeded,
            "JSON structural nesting depth exceeds limit",
        ));
    }
    match val {
        Value::Object(map) => {
            scan_json_map_for_gapql_bombs(map, limits, depth, max_depth, embed_depth, None, budget)
        }
        Value::Array(items) => {
            for item in items {
                scan_json_for_gapql_bombs_inner(
                    item,
                    limits,
                    depth + 1,
                    max_depth,
                    embed_depth,
                    budget,
                )?;
            }
            Ok(())
        }
        _ => Ok(()),
    }
}

fn scan_json_for_gapql_bombs(
    val: &Value,
    limits: &LimitsConfig,
    depth: usize,
    max_depth: usize,
    embed_depth: usize,
) -> Result<(), GapError> {
    let mut budget = AstExpandBudget::default();
    scan_json_for_gapql_bombs_inner(val, limits, depth, max_depth, embed_depth, &mut budget)
}

fn check_embedded_var_entries(
    entries: &[EmbeddedVarEntry<'_>],
    scope: VarScope<'_>,
    default_strings: &HashMap<String, Vec<String>>,
    limits: &LimitsConfig,
    embed_depth: usize,
    budget: &mut AstExpandBudget,
) -> Result<(), GapError> {
    for (vname, sibling_vars) in entries {
        let sibling_map = sibling_vars.as_ref().map(SiblingVars::as_map);
        let runtime_str = scope.get(vname).and_then(Value::as_str);
        if let Some(s) = runtime_str {
            check_graphql_document_expansion_limits_with_vars_inner(
                s,
                sibling_map,
                limits,
                embed_depth + 1,
                budget,
            )?;
        }
        if let Some(defaults) = default_strings.get(vname) {
            for def_s in defaults {
                if runtime_str != Some(def_s.as_str()) {
                    check_graphql_document_expansion_limits_with_vars_inner(
                        def_s,
                        sibling_map,
                        limits,
                        embed_depth + 1,
                        budget,
                    )?;
                }
            }
        }
    }
    Ok(())
}

fn count_ast_selections_aliases(selections: &[Selection]) -> u64 {
    let mut total = 0_u64;
    for sel in selections {
        match sel {
            Selection::Field(field) => {
                if field.alias.is_some() {
                    total = total.saturating_add(1);
                }
                total = total.saturating_add(count_ast_selections_aliases(&field.selection_set));
            }
            Selection::InlineFragment(inline) => {
                total = total.saturating_add(count_ast_selections_aliases(&inline.selection_set));
            }
            Selection::FragmentSpread(_) => {}
        }
    }
    total
}

fn check_graphql_document_expansion_limits_with_vars_inner(
    query: &str,
    variables: Option<&serde_json::Map<String, Value>>,
    limits: &LimitsConfig,
    embed_depth: usize,
    budget: &mut AstExpandBudget,
) -> Result<(), GapError> {
    if embed_depth > MAX_EMBEDDED_GAPQL_DEPTH {
        return Err(GapError::new(
            ErrorCode::DepthExceeded,
            format!("nested gapql depth exceeds maximum {MAX_EMBEDDED_GAPQL_DEPTH}"),
        ));
    }
    let max_vars = u64::from(limits.max_variables);
    if let Some(vars) = variables
        && (vars.len() as u64) > max_vars
    {
        return Err(GapError::new(
            ErrorCode::ValidationError,
            format!("variables count {} exceeds maximum {max_vars}", vars.len()),
        ));
    }
    if query.trim().is_empty() {
        return Ok(());
    }
    budget.charge_gapql_parse(limits)?;
    let ast_doc = Parser::new()
        .recursion_limit(PRE_GUARD_PARSER_RECURSION_LIMIT)
        .token_limit(PRE_GUARD_PARSER_TOKEN_LIMIT)
        .parse_ast(query, "request.graphql")
        .map_err(|_| {
            GapError::new(
                ErrorCode::ParseError,
                "invalid GraphQL syntax or parser token/recursion limit exceeded",
            )
        })?;

    // Fast structural pass BEFORE any AST value expansion or embedded `gapql` parsing (`H-02`).
    let mut declared_vars = 0_u64;
    let mut ast_aliases = 0_u64;
    let mut fragments: HashMap<&str, &[Selection]> = HashMap::new();
    for def in &ast_doc.definitions {
        match def {
            Definition::OperationDefinition(op) => {
                declared_vars = declared_vars.saturating_add(op.variables.len() as u64);
                ast_aliases =
                    ast_aliases.saturating_add(count_ast_selections_aliases(&op.selection_set));
            }
            Definition::FragmentDefinition(frag) => {
                ast_aliases =
                    ast_aliases.saturating_add(count_ast_selections_aliases(&frag.selection_set));
                fragments.insert(frag.name.as_str(), &frag.selection_set);
            }
            _ => {}
        }
    }

    if declared_vars > max_vars {
        return Err(GapError::new(
            ErrorCode::ValidationError,
            format!("declared variables count {declared_vars} exceeds maximum {max_vars}"),
        ));
    }

    let max_aliases = u64::from(limits.max_aliases);
    if ast_aliases > max_aliases {
        return Err(GapError::new(
            ErrorCode::ComplexityExceeded,
            format!("alias count {ast_aliases} exceeds maximum {max_aliases}"),
        ));
    }

    let max_roots = u64::from(limits.max_root_fields);
    let max_depth = u64::from(limits.max_selection_depth);
    let expanded_cap = MAX_EXPANDED_FIELDS.max(max_roots).max(max_aliases);

    let mut visiting = HashSet::new();
    let mut memo = HashMap::new();

    for def in &ast_doc.definitions {
        let (is_op, metrics) = match def {
            Definition::OperationDefinition(op) => (
                true,
                measure_ast_selections(&op.selection_set, &fragments, &mut visiting, &mut memo)?,
            ),
            Definition::FragmentDefinition(frag) => {
                let name = frag.name.as_str();
                let m = if let Some(&cached) = memo.get(name) {
                    cached
                } else {
                    visiting.insert(name.to_owned());
                    let computed = measure_ast_selections(
                        &frag.selection_set,
                        &fragments,
                        &mut visiting,
                        &mut memo,
                    )?;
                    visiting.remove(name);
                    memo.insert(name.to_owned(), computed);
                    computed
                };
                (false, m)
            }
            _ => continue,
        };

        if metrics.expanded_fields > expanded_cap {
            return Err(GapError::new(
                ErrorCode::ComplexityExceeded,
                format!(
                    "expanded field count {} exceeds maximum {expanded_cap}",
                    metrics.expanded_fields
                ),
            ));
        }
        if metrics.expanded_aliases > max_aliases {
            return Err(GapError::new(
                ErrorCode::ComplexityExceeded,
                format!(
                    "alias count {} exceeds maximum {max_aliases}",
                    metrics.expanded_aliases
                ),
            ));
        }
        if is_op && metrics.root_fields > max_roots {
            return Err(GapError::new(
                ErrorCode::ComplexityExceeded,
                format!(
                    "root field count {} exceeds maximum {max_roots}",
                    metrics.root_fields
                ),
            ));
        }
        if metrics.selection_depth > max_depth {
            return Err(GapError::new(
                ErrorCode::DepthExceeded,
                format!(
                    "selection depth {} exceeds maximum {max_depth}",
                    metrics.selection_depth
                ),
            ));
        }
    }

    // Per-operation reachable fragment scanning with zero-copy `VarScope` (`R11-H-02`, `R11-H-03`,
    // `R11-M-01`, `R11-L-01`). Never clones or charges unrelated `variables`.
    let mut visited_frags_any_op: HashSet<&str> = HashSet::new();
    let mut scanned_frags_no_defaults: HashSet<&str> = HashSet::new();
    let mut scanned_outer_input_vars: HashSet<String> = HashSet::new();
    let empty_scope = VarScope {
        outer: None,
        defaults: None,
    };

    for def in &ast_doc.definitions {
        if let Definition::OperationDefinition(op) = def {
            let mut op_defaults: Option<serde_json::Map<String, Value>> = None;
            let mut op_default_strings: HashMap<String, Vec<String>> = HashMap::new();

            let mut seen_var_defs: HashSet<&str> = HashSet::with_capacity(op.variables.len());
            for vd in &op.variables {
                if !seen_var_defs.insert(vd.name.as_str()) {
                    return Err(GapError::new(
                        ErrorCode::ValidationError,
                        format!("duplicate variable definition `${}` is not permitted", vd.name.as_str()),
                    ));
                }
                if let Some(default_val) = &vd.default_value {
                    let converted =
                        ast_value_to_json_value(default_val.as_ref(), empty_scope, 0, budget)?;
                    if let Some(Value::String(ref def_s)) = converted {
                        op_default_strings
                            .entry(vd.name.as_str().to_owned())
                            .or_default()
                            .push(def_s.clone());
                    }
                    if let Some(val) = converted {
                        op_defaults
                            .get_or_insert_with(serde_json::Map::new)
                            .insert(vd.name.as_str().to_owned(), val);
                    }
                }
            }

            let scope = VarScope {
                outer: variables,
                defaults: op_defaults.as_ref(),
            };
            let mut op_frags: HashSet<&str> = HashSet::new();
            collect_reachable_fragments(&op.selection_set, &fragments, &mut op_frags);
            visited_frags_any_op.extend(op_frags.iter().copied());

            let mut inline_counter = 0_usize;
            let mut seen_embedded_vars: HashSet<(String, SiblingVarsKey)> = HashSet::new();
            let mut embedded_vars: Vec<EmbeddedVarEntry<'_>> = Vec::new();
            let mut embedded_input_vars: HashSet<String> = HashSet::new();

            scan_ast_selections_for_gapql_bombs(
                &op.selection_set,
                limits,
                embed_depth,
                scope,
                budget,
                &mut inline_counter,
                &mut seen_embedded_vars,
                &mut embedded_vars,
                &mut embedded_input_vars,
            )?;

            for &frag_name in &op_frags {
                if op_defaults.is_none() && !scanned_frags_no_defaults.insert(frag_name) {
                    continue;
                }
                if let Some(frag_sels) = fragments.get(frag_name) {
                    scan_ast_selections_for_gapql_bombs(
                        frag_sels,
                        limits,
                        embed_depth,
                        scope,
                        budget,
                        &mut inline_counter,
                        &mut seen_embedded_vars,
                        &mut embedded_vars,
                        &mut embedded_input_vars,
                    )?;
                }
            }

            check_embedded_var_entries(
                &embedded_vars,
                scope,
                &op_default_strings,
                limits,
                embed_depth,
                budget,
            )?;
            for in_var in &embedded_input_vars {
                if let Some(val) = variables.and_then(|m| m.get(in_var))
                    && scanned_outer_input_vars.insert(in_var.clone())
                {
                    scan_json_for_gapql_bombs_inner(
                        val,
                        limits,
                        0,
                        MAX_EMBEDDED_JSON_DEPTH,
                        embed_depth,
                        budget,
                    )?;
                }
                if let Some(def_val) = op_defaults.as_ref().and_then(|m| m.get(in_var)) {
                    scan_json_for_gapql_bombs_inner(
                        def_val,
                        limits,
                        0,
                        MAX_EMBEDDED_JSON_DEPTH,
                        embed_depth,
                        budget,
                    )?;
                }
            }
            if let Some(ref defs) = op_defaults {
                // [R12-L-04]: Scan structural/non-object variable defaults (e.g. `steps: $steps`
                // or `explain(variables: $v)` array/object defaults) at pre-guard time.
                scan_json_map_for_gapql_bombs(
                    defs,
                    limits,
                    0,
                    MAX_EMBEDDED_JSON_DEPTH,
                    embed_depth,
                    Some(&embedded_input_vars),
                    budget,
                )?;
            }
        }
    }

    let orphan_scope = VarScope {
        outer: variables,
        defaults: None,
    };
    let empty_default_strings: HashMap<String, Vec<String>> = HashMap::new();
    for def in &ast_doc.definitions {
        if let Definition::FragmentDefinition(frag) = def
            && !visited_frags_any_op.contains(frag.name.as_str())
        {
            let mut inline_counter = 0_usize;
            let mut seen_embedded_vars: HashSet<(String, SiblingVarsKey)> = HashSet::new();
            let mut embedded_vars: Vec<EmbeddedVarEntry<'_>> = Vec::new();
            let mut embedded_input_vars: HashSet<String> = HashSet::new();
            scan_ast_selections_for_gapql_bombs(
                &frag.selection_set,
                limits,
                embed_depth,
                orphan_scope,
                budget,
                &mut inline_counter,
                &mut seen_embedded_vars,
                &mut embedded_vars,
                &mut embedded_input_vars,
            )?;
            check_embedded_var_entries(
                &embedded_vars,
                orphan_scope,
                &empty_default_strings,
                limits,
                embed_depth,
                budget,
            )?;
            if let Some(vars) = variables {
                for in_var in &embedded_input_vars {
                    if let Some(val) = vars.get(in_var)
                        && scanned_outer_input_vars.insert(in_var.clone())
                    {
                        scan_json_for_gapql_bombs_inner(
                            val,
                            limits,
                            0,
                            MAX_EMBEDDED_JSON_DEPTH,
                            embed_depth,
                            budget,
                        )?;
                    }
                }
            }
        }
    }

    if let Some(vars) = variables {
        scan_json_map_for_gapql_bombs(
            vars,
            limits,
            0,
            MAX_EMBEDDED_JSON_DEPTH,
            embed_depth,
            Some(&scanned_outer_input_vars),
            budget,
        )?;
    }

    Ok(())
}

/// Fail-closed O(N) memoized pre-guard rejecting cyclic fragment spreads, exponential
/// fragment-DAG bombs (`M20 C-03`), parser token-limit bypasses, and embedded `gapql` bombs
/// before `GraphqlEngine::execute` or A2A task submission enters downstream walks.
fn check_graphql_document_expansion_limits(
    query: &str,
    limits: &LimitsConfig,
) -> Result<(), GapError> {
    let mut budget = AstExpandBudget::default();
    check_graphql_document_expansion_limits_with_vars_inner(query, None, limits, 0, &mut budget)
}

fn check_graphql_document_expansion_limits_with_vars(
    query: &str,
    variables: &serde_json::Map<String, Value>,
    limits: &LimitsConfig,
) -> Result<(), GapError> {
    let mut budget = AstExpandBudget::default();
    check_graphql_document_expansion_limits_with_vars_inner(
        query,
        Some(variables),
        limits,
        0,
        &mut budget,
    )
}

async fn execute_single_graphql(
    state: &Arc<AppState>,
    engine: &TransportEngine,
    headers: &HeaderMap,
    req: GraphqlRequest,
    principal: &Principal,
) -> (StatusCode, GraphqlResponse) {
    let mut budget = AstExpandBudget::default();
    execute_single_graphql_with_budget(state, engine, headers, req, principal, &mut budget).await
}

async fn execute_single_graphql_with_budget(
    state: &Arc<AppState>,
    engine: &TransportEngine,
    headers: &HeaderMap,
    req: GraphqlRequest,
    principal: &Principal,
    budget: &mut AstExpandBudget,
) -> (StatusCode, GraphqlResponse) {
    let admit_guard = match state.admission.admit(principal, headers) {
        Ok(guard) => guard,
        Err(err) => {
            let status = match err.code() {
                ErrorCode::RateLimited => StatusCode::TOO_MANY_REQUESTS,
                ErrorCode::Overloaded => StatusCode::SERVICE_UNAVAILABLE,
                _ => StatusCode::FORBIDDEN,
            };
            return (status, error_graphql_response(err));
        }
    };

    let now = tokio::time::Instant::now();
    let deadline = compute_request_deadline(
        now,
        parse_client_deadline_ms(headers),
        state.config.default_deadline,
        state.config.max_deadline,
    )
    .into_std();
    let trace = resolve_trace_context(headers);
    let request_id_str = resolve_request_id(headers);
    let request_id = Uuid::parse_str(&request_id_str).unwrap_or_else(|_| Uuid::now_v7());
    let idempotency_key = headers
        .get("idempotency-key")
        .and_then(|v| v.to_str().ok())
        .and_then(|raw| IdempotencyKey::new(raw).ok());
    let hop = headers
        .get("x-gap-hop")
        .and_then(|v| v.to_str().ok())
        .and_then(|raw| raw.trim().parse::<u8>().ok())
        .unwrap_or(0);

    let snapshot_arc = gap_transport::engine::scope_snapshot_to_tenant(
        state.snapshot.pin(),
        &principal.tenant,
    );
    let ctx = match RequestContext::try_new(
        request_id,
        principal.tenant.clone(),
        principal.clone(),
        deadline,
        Budget::new(state.config.limits.max_cost_units),
        trace,
        hop,
        idempotency_key,
        snapshot_arc,
    ) {
        Ok(ctx) => ctx,
        Err(err) => {
            admit_guard.set_outcome(AdmissionOutcome::Ignore);
            admit_guard.release();
            return (StatusCode::FORBIDDEN, error_graphql_response(err));
        }
    };

    let max_json_depth = state.config.max_json_depth.min(MAX_OPS056_JSON_DEPTH);
    if (req.variables.len() as u64) > u64::from(state.config.limits.max_variables) {
        admit_guard.set_outcome(AdmissionOutcome::Dropped);
        admit_guard.release();
        return (
            StatusCode::BAD_REQUEST,
            error_graphql_response(GapError::new(
                ErrorCode::ValidationError,
                format!(
                    "variables count {} exceeds maximum {}",
                    req.variables.len(),
                    state.config.limits.max_variables
                ),
            )),
        );
    }
    if let Some(q) = req.query.as_deref().map(str::trim).filter(|s| !s.is_empty()) {
        if let Err(err) = check_graphql_document_expansion_limits_with_vars_inner(
            q,
            Some(&req.variables),
            &state.config.limits,
            0,
            budget,
        ) {
            admit_guard.set_outcome(AdmissionOutcome::Dropped);
            admit_guard.release();
            return (StatusCode::BAD_REQUEST, error_graphql_response(err));
        }
    } else if !req.variables.is_empty()
        && let Err(err) = scan_json_map_for_gapql_bombs(
            &req.variables,
            &state.config.limits,
            0,
            max_json_depth.min(MAX_EMBEDDED_JSON_DEPTH),
            0,
            None,
            budget,
        )
    {
        admit_guard.set_outcome(AdmissionOutcome::Dropped);
        admit_guard.release();
        return (StatusCode::BAD_REQUEST, error_graphql_response(err));
    }

    let resp = Box::pin(GraphqlEngine::execute(engine, &ctx, req)).await;
    if resp.errors.is_empty() {
        admit_guard.set_outcome(AdmissionOutcome::Success);
    } else if resp.data.is_none() {
        admit_guard.set_outcome(AdmissionOutcome::Dropped);
    } else {
        admit_guard.set_outcome(AdmissionOutcome::Ignore);
    }
    admit_guard.release();

    (status_for_graphql_response(&resp), resp)
}

const JWKS_FETCH_TIMEOUT: Duration = Duration::from_secs(5);
const JWKS_MAX_BODY_BYTES: usize = 256 * 1024;
const JWKS_REFRESH_COOLDOWN_SECS: i64 = 15;

fn resolve_jwks_ca_pem(custom_ca_pem: Option<&[u8]>) -> Option<Vec<u8>> {
    if let Some(pem) = custom_ca_pem
        && !pem.is_empty()
    {
        return Some(pem.to_vec());
    }
    if let Some(env_path) = std::env::var_os("GAP_JWKS_CA_CERT_FILE")
        && !env_path.is_empty()
        && let Ok(bytes) = std::fs::read(&env_path)
        && !bytes.is_empty()
    {
        return Some(bytes);
    }
    gap_server::enrich_wiring::resolve_system_ca_bundle_pem()
}

fn build_jwks_http_client(
    jwks_uri: &str,
    profile: Profile,
    custom_ca_pem: Option<&[u8]>,
) -> Option<GapNetHttpClient> {
    let parsed = match parse_target_url(jwks_uri) {
        Ok(p) => p,
        Err(err) => {
            tracing::warn!(jwks_uri = %jwks_uri, error = %err, "invalid configured jwks_uri");
            return None;
        }
    };

    let is_loopback = parsed.literal_ip.is_some_and(|ip| ip.is_loopback())
        || parsed.normalized_host == "localhost";
    let mut policy = EgressPolicy {
        max_redirects: 0,
        connect_timeout: JWKS_FETCH_TIMEOUT,
        ..EgressPolicy::default()
    };
    if is_loopback {
        let _ = policy.add_allow_entry("127.0.0.0/8");
        let _ = policy.add_allow_entry("::1/128");
    }
    if parsed.literal_ip.is_none() {
        policy.allow_rules.push(AllowRule::Host(parsed.normalized_host.clone()));
        if !matches!(profile, Profile::Prod) {
            for cidr in ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7"] {
                let _ = policy.add_allow_entry(cidr);
            }
        }
    }
    if parsed.scheme == Scheme::Http && (!matches!(profile, Profile::Prod) || is_loopback) {
        policy
            .allow_insecure_http_hosts
            .push(parsed.normalized_host.clone());
    }

    let mut client = GapNetHttpClient::new(policy)
        .with_timeout(JWKS_FETCH_TIMEOUT)
        .with_max_response_bytes(JWKS_MAX_BODY_BYTES)
        .with_max_redirects(0);
    if parsed.scheme == Scheme::Https {
        let Some(ca_pem) = resolve_jwks_ca_pem(custom_ca_pem) else {
            tracing::warn!(
                jwks_uri = %jwks_uri,
                "no CA bundle found for HTTPS jwks_uri; JWKS auth will fail closed"
            );
            return None;
        };
        let tls = match TlsClientConfig::from_pem_bundle_with_pqc(
            &ca_pem,
            None,
            None,
            PqcTlsMode::HybridPreferred,
        ) {
            Ok(cfg) => cfg,
            Err(err) => {
                tracing::warn!(
                    jwks_uri = %jwks_uri,
                    error = %err,
                    "invalid CA bundle for HTTPS jwks_uri; JWKS auth will fail closed"
                );
                return None;
            }
        };
        client = client.with_tls(tls);
    }
    Some(client)
}

/// Asynchronous OIDC/JWKS authenticator (`EdDSA` / PQC JWTs) backed by `gap_sec::authn::JwksCache`
/// and `gap_net::HttpClient` (`rustls` + `EgressGuard` DNS pinning for `https://` `jwks_uri` in prod),
/// enforcing fail-closed signature, `iss`, `aud`, `exp`/`nbf` validation with 15 s refresh throttling.
pub struct GatewayJwksAuth {
    jwks_uri: String,
    validation: JwtValidationConfig,
    cache: JwksCache,
    client: Option<GapNetHttpClient>,
    last_refresh_unix: tokio::sync::Mutex<Option<i64>>,
}

impl std::fmt::Debug for GatewayJwksAuth {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("GatewayJwksAuth")
            .field("jwks_uri", &self.jwks_uri)
            .field("validation", &self.validation)
            .field("has_client", &self.client.is_some())
            .finish_non_exhaustive()
    }
}

impl GatewayJwksAuth {
    /// Constructs a [`GatewayJwksAuth`] when `cfg.auth` sets `jwks_uri`, `issuer`, and `audience`.
    ///
    /// For `https://` `jwks_uri`, CA trust roots are resolved in order from `GAP_JWKS_CA_CERT_FILE`
    /// and system trust bundles (`gap_server::enrich_wiring::resolve_system_ca_bundle_pem`). When
    /// no valid CA bundle is available or `jwks_uri` is invalid, `client` remains `None` so token
    /// validation fails closed with `401 GAP_UNAUTHENTICATED`.
    #[must_use]
    pub fn from_gap_config(cfg: &GapConfig) -> Option<Self> {
        Self::from_gap_config_with_ca_pem(cfg, None)
    }

    /// Same as [`Self::from_gap_config`], allowing callers/tests to supply an explicit PEM CA
    /// bundle for `https://` `jwks_uri` verification (`rustls` / `ring`, hybrid PQC preferred).
    #[must_use]
    pub fn from_gap_config_with_ca_pem(cfg: &GapConfig, custom_ca_pem: Option<&[u8]>) -> Option<Self> {
        let jwks_uri = cfg
            .auth
            .jwks_uri
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())?
            .to_owned();
        let issuer = cfg
            .auth
            .issuer
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())?
            .to_owned();
        let audience = cfg
            .auth
            .audience
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())?
            .to_owned();

        let mut validation = JwtValidationConfig::new([issuer.clone()], audience);
        validation.max_clock_skew_secs =
            i64::from(cfg.auth.clock_skew_secs).min(MAX_ALLOWED_CLOCK_SKEW_SECS);
        validation
            .issuer_default_tenants
            .insert(issuer, cfg.gateway.default_tenant.clone());

        let client = build_jwks_http_client(&jwks_uri, cfg.profile, custom_ca_pem);

        Some(Self {
            jwks_uri,
            validation,
            cache: JwksCache::new(JwksCacheConfig::default(), Vec::new(), 0),
            client,
            last_refresh_unix: tokio::sync::Mutex::new(None),
        })
    }

    fn current_unix_secs() -> i64 {
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_or(0, |d| i64::try_from(d.as_secs()).unwrap_or(i64::MAX))
    }

    async fn fetch_and_rotate(&self, now: i64) -> GapResult<()> {
        let client = self.client.as_ref().ok_or_else(|| {
            GapError::new(
                ErrorCode::Unauthenticated,
                "JWKS client unavailable (invalid jwks_uri or missing TLS CA bundle)",
            )
        })?;
        let req = GapNetHttpRequest::get(&self.jwks_uri)
            .with_header(ACCEPT, HeaderValue::from_static("application/json"))
            .with_timeout(JWKS_FETCH_TIMEOUT)
            .with_max_response_bytes(JWKS_MAX_BODY_BYTES)
            .with_max_redirects(0);
        let resp = tokio::time::timeout(JWKS_FETCH_TIMEOUT, client.send(req))
            .await
            .map_err(|_| GapError::new(ErrorCode::Unauthenticated, "JWKS fetch timed out"))?
            .map_err(|err| {
                tracing::warn!(jwks_uri = %self.jwks_uri, error = %err, "JWKS fetch failed");
                GapError::new(ErrorCode::Unauthenticated, "JWKS endpoint unreachable")
            })?;
        if !resp.status.is_success() {
            return Err(GapError::new(
                ErrorCode::Unauthenticated,
                "JWKS endpoint returned non-success status",
            ));
        }
        let raw_json = std::str::from_utf8(&resp.body)
            .map_err(|_| GapError::new(ErrorCode::Unauthenticated, "JWKS payload is not UTF-8"))?;
        let keys = Jwk::parse_jwks_json(raw_json)?;
        self.cache.rotate_keys(keys, now)
    }

    /// Validates an incoming compact JWS `Bearer` token against the JWKS cache (refreshing from
    /// `jwks_uri` on cache miss or TTL expiry, throttled to at most once per 15 seconds).
    ///
    /// # Errors
    ///
    /// Returns [`GapError`] (`ErrorCode::Unauthenticated`) if JWKS fetch, signature verification,
    /// or `iss`/`aud`/`exp`/`nbf`/`tenant` validation fails.
    pub async fn authenticate_bearer_jwt(&self, token: &str) -> GapResult<Principal> {
        let now = Self::current_unix_secs();
        let validator = JwtValidator::new(self.validation.clone(), &self.cache);
        let first_err = match validator.validate(token, None, None, now) {
            Ok(derived) => return Ok(derived.principal),
            Err(err) => err,
        };

        let key_missing = first_err.message().contains("signing key not found");
        let cache_ttl = JwksCacheConfig::default().cache_ttl_secs;
        let mut last_guard = self.last_refresh_unix.lock().await;
        let should_refresh = match *last_guard {
            None => true,
            Some(last) => {
                now.saturating_sub(last) >= JWKS_REFRESH_COOLDOWN_SECS
                    && (key_missing || now.saturating_sub(last) >= cache_ttl)
            }
        };
        if should_refresh {
            *last_guard = Some(now);
            let _ = self.fetch_and_rotate(now).await;
        }
        drop(last_guard);

        let retry_validator = JwtValidator::new(self.validation.clone(), &self.cache);
        retry_validator
            .validate(token, None, None, now)
            .map(|derived| derived.principal)
            .map_err(|retry_err| {
                if retry_err.message().contains("signing key not found") && !key_missing {
                    first_err
                } else {
                    retry_err
                }
            })
    }
}

/// Shared state mounted into [`ops056_http_origin_middleware`].
#[derive(Clone, Debug)]
pub struct GatewayMiddlewareState {
    /// Embedded GAP runtime holding the router engine, `AppState`, and caches.
    pub gateway: Arc<EmbeddedGateway>,
    /// Optional JWKS validator enabled when `[auth]` configures `jwks_uri`, `issuer`, and `audience`.
    pub jwks_auth: Option<Arc<GatewayJwksAuth>>,
}

fn extract_bearer_jwt(headers: &HeaderMap) -> Option<&str> {
    if headers.get("x-api-key").is_some() {
        return None;
    }
    let auth_str = headers.get("authorization")?.to_str().ok()?;
    let (scheme, rest) = auth_str.trim().split_once(' ')?;
    if !scheme.eq_ignore_ascii_case("bearer") {
        return None;
    }
    let token = rest.trim();
    if token.split('.').count() == 3 {
        Some(token)
    } else {
        None
    }
}

async fn handle_origin_stamped_graphql(
    state: &GatewayMiddlewareState,
    parts: http::request::Parts,
    bytes: &[u8],
    media: NegotiatedMedia,
) -> Response<Body> {
    let gateway = &state.gateway;
    let app_state = &gateway.assembled().app_state;
    if app_state.config.draining.load(Ordering::Acquire) {
        return json_error_response(
            StatusCode::SERVICE_UNAVAILABLE,
            "GAP_UNAVAILABLE",
            "gateway is draining",
        );
    }

    let max_depth = app_state.config.max_json_depth.min(MAX_OPS056_JSON_DEPTH);
    if let Err(err) = check_json_depth(bytes, max_depth) {
        return ops056_error_response(StatusCode::BAD_REQUEST, "GAP_BAD_REQUEST", err.message());
    }

    let raw_json: Value = match serde_json::from_slice(bytes) {
        Ok(val) => val,
        Err(err) => {
            return ops056_error_response(
                StatusCode::BAD_REQUEST,
                "GAP_GRAPHQL_PARSE_FAILED",
                &format!("invalid GraphQL JSON payload: {err}"),
            );
        }
    };

    match scan_spoofed_origin_in_json(&raw_json, max_depth) {
        JsonProvenanceScan::Spoofed => {
            return ops056_error_response(
                StatusCode::FORBIDDEN,
                "GAP_FORBIDDEN",
                "caller-supplied transport provenance attributes are forbidden (OPS-056)",
            );
        }
        JsonProvenanceScan::DepthExceeded => {
            return ops056_error_response(
                StatusCode::BAD_REQUEST,
                "GAP_BAD_REQUEST",
                "JSON structural nesting depth exceeds limit",
            );
        }
        JsonProvenanceScan::Clean => {}
    }

    let auth_res = if let (Some(jwks), Some(jwt_token)) = (
        state.jwks_auth.as_deref(),
        extract_bearer_jwt(&parts.headers),
    ) {
        jwks.authenticate_bearer_jwt(jwt_token).await
    } else {
        authenticate_headers(
            &parts.headers,
            &app_state.config,
            &*app_state.api_key_verifier,
        )
    };
    let principal = match auth_res {
        Ok(p) => p.with_transport_origin(TransportOrigin::HttpServer, None, None),
        Err(err) => {
            return ops056_error_response(
                StatusCode::UNAUTHORIZED,
                "GAP_UNAUTHENTICATED",
                err.message(),
            );
        }
    };

    let engine = &gateway.assembled().engine;
    match raw_json {
        Value::Object(_) => {
            let gql_req: GraphqlRequest = match serde_json::from_value(raw_json) {
                Ok(req) => req,
                Err(err) => {
                    return ops056_error_response(
                        StatusCode::BAD_REQUEST,
                        "GAP_BAD_REQUEST",
                        &format!("invalid GraphQL request object: {err}"),
                    );
                }
            };
            let (status, resp) = Box::pin(execute_single_graphql(
                app_state,
                engine,
                &parts.headers,
                gql_req,
                &principal,
            ))
            .await;
            let body = serde_json::to_vec(&resp).unwrap_or_else(|_| b"{}".to_vec());
            build_graphql_http_response(status, media, body)
        }
        Value::Array(items) => {
            if items.is_empty() {
                return ops056_error_response(
                    StatusCode::BAD_REQUEST,
                    "GAP_BAD_REQUEST",
                    "empty GraphQL batch array",
                );
            }
            if items.len() > MAX_GRAPHQL_BATCH_SIZE {
                return ops056_error_response(
                    StatusCode::BAD_REQUEST,
                    "GAP_COMPLEXITY_EXCEEDED",
                    &format!(
                        "GraphQL batch size {} exceeds maximum {MAX_GRAPHQL_BATCH_SIZE}",
                        items.len()
                    ),
                );
            }
            let mut batch_budget = AstExpandBudget::default();
            let mut results = Vec::with_capacity(items.len());
            for item in items {
                let gql_req: GraphqlRequest = match serde_json::from_value(item) {
                    Ok(req) => req,
                    Err(err) => {
                        return ops056_error_response(
                            StatusCode::BAD_REQUEST,
                            "GAP_BAD_REQUEST",
                            &format!("invalid GraphQL batch item: {err}"),
                        );
                    }
                };
                let (_status, resp) = Box::pin(execute_single_graphql_with_budget(
                    app_state,
                    engine,
                    &parts.headers,
                    gql_req,
                    &principal,
                    &mut batch_budget,
                ))
                .await;
                results.push(resp);
            }
            if media == NegotiatedMedia::EventStream {
                let frames: Vec<Vec<u8>> = results
                    .iter()
                    .map(|r| serde_json::to_vec(r).unwrap_or_else(|_| b"{}".to_vec()))
                    .collect();
                build_graphql_http_frames(StatusCode::OK, media, &frames)
            } else {
                let body = serde_json::to_vec(&results).unwrap_or_else(|_| b"[]".to_vec());
                build_graphql_http_response(StatusCode::OK, media, body)
            }
        }
        _ => ops056_error_response(
            StatusCode::BAD_REQUEST,
            "GAP_BAD_REQUEST",
            "GraphQL request payload must be a JSON object or non-empty batch array",
        ),
    }
}

fn is_ops056_json_body_route(norm_path: &str, method: &Method) -> bool {
    if *method != Method::POST {
        return false;
    }
    matches!(
        norm_path,
        "/graphql/stream" | "/a2a" | "/message:send" | "/message:stream" | "/ag-ui" | "/agui"
    ) || norm_path == "/gap/ngc/v1"
        || norm_path.starts_with("/gap/ngc/v1/")
        || norm_path.starts_with("/gap.ngc.v1.")
        || norm_path.starts_with("/ag-ui/")
        || norm_path.starts_with("/agui/")
        || norm_path.starts_with("/tasks")
}

/// Enforces `OPS-056` transport provenance hygiene across all native `routes_explicit()` handlers:
/// rejects caller-supplied `SPOOFED_ORIGIN_HEADERS` (`403 GAP_FORBIDDEN`, normalized across `-`
/// and `_`), inspects bounded JSON payloads (`<= 64` depth) across `POST /graphql`,
/// `POST /graphql/stream`, `/a2a`, `/message:*`, `/gap/ngc/v1*`, `/gap.ngc.v1.*`, `/ag-ui*`,
/// and `/tasks*`, and stamps [`TransportOrigin::HttpServer`] onto authenticated GraphQL principals.
pub async fn ops056_http_origin_middleware(
    State(state): State<Arc<GatewayMiddlewareState>>,
    req: Request<Body>,
    next: Next,
) -> Response<Body> {
    if has_spoofed_origin_header(req.headers()) {
        return ops056_error_response(
            StatusCode::FORBIDDEN,
            "GAP_FORBIDDEN",
            "caller-supplied transport provenance headers are forbidden (OPS-056)",
        );
    }

    let Some(norm_path) = normalize_and_validate_path(req.uri().path()) else {
        return json_error_response(
            StatusCode::NOT_FOUND,
            "GAP_INVALID_PATH",
            "disallowed or malformed request path",
        );
    };

    let app_state = &state.gateway.assembled().app_state;
    let max_bytes = usize::try_from(app_state.config.limits.max_request_body_bytes)
        .unwrap_or(1024 * 1024)
        .max(1);
    let max_depth = app_state.config.max_json_depth.min(MAX_OPS056_JSON_DEPTH);

    if matches!(norm_path.as_str(), "/graphql" | "/graphql/stream") {
        if let Some(err_resp) = inspect_ops056_query_params(req.uri().query(), max_depth) {
            return err_resp;
        }
        if *req.method() == Method::GET
            && let Some(raw_q) = req.uri().query()
        {
            if raw_q.len() > max_bytes {
                return ops056_error_response(
                    StatusCode::PAYLOAD_TOO_LARGE,
                    "GAP_PAYLOAD_TOO_LARGE",
                    "GET query string exceeds max_request_body_bytes",
                );
            }
            let mut queries: Vec<String> = Vec::new();
            let mut vars_maps: Vec<serde_json::Map<String, Value>> = Vec::new();
            let mut seen_query_count = 0_usize;
            let mut seen_operation_name_count = 0_usize;
            let mut seen_variables_count = 0_usize;
            let mut seen_extensions_count = 0_usize;
            for pair in raw_q.split('&') {
                if pair.is_empty() {
                    continue;
                }
                let (raw_k, raw_v) = pair.split_once('=').unwrap_or((pair, ""));
                let key = decode_form_component(raw_k);
                match key.as_str() {
                    "query" => {
                        seen_query_count = seen_query_count.saturating_add(1);
                        queries.push(decode_form_component(raw_v));
                    }
                    "operationName" => {
                        seen_operation_name_count = seen_operation_name_count.saturating_add(1);
                    }
                    "variables" => {
                        seen_variables_count = seen_variables_count.saturating_add(1);
                        let v_raw = decode_form_component(raw_v);
                        if let Ok(Value::Object(map)) = serde_json::from_str::<Value>(&v_raw) {
                            vars_maps.push(map);
                        }
                    }
                    "extensions" => {
                        seen_extensions_count = seen_extensions_count.saturating_add(1);
                    }
                    _ => {}
                }
            }
            let map_get_err = |err: GapError| {
                let code = match err.code() {
                    ErrorCode::ParseError => "GAP_PARSE_ERROR",
                    ErrorCode::DepthExceeded => "GAP_DEPTH_EXCEEDED",
                    ErrorCode::ValidationError => "GAP_VALIDATION_ERROR",
                    _ => "GAP_COMPLEXITY_EXCEEDED",
                };
                ops056_error_response(StatusCode::BAD_REQUEST, code, err.message())
            };
            let max_vars = u64::from(app_state.config.limits.max_variables);
            let mut budget = AstExpandBudget::default();
            // Step A (O(V)): inspect every valid variables map once before duplicate rejection (`L-03`).
            for vm in &vars_maps {
                if (vm.len() as u64) > max_vars {
                    return ops056_error_response(
                        StatusCode::BAD_REQUEST,
                        "GAP_VALIDATION_ERROR",
                        &format!("variables count {} exceeds maximum {max_vars}", vm.len()),
                    );
                }
                if let Err(err) = scan_json_map_for_gapql_bombs(
                    vm,
                    &app_state.config.limits,
                    0,
                    max_depth.min(MAX_EMBEDDED_JSON_DEPTH),
                    0,
                    None,
                    &mut budget,
                ) {
                    return map_get_err(err);
                }
            }
            // Step B: reject duplicate query/operationName/variables/extensions before query parsing (`R11-L-02`).
            if seen_query_count > 1
                || seen_operation_name_count > 1
                || seen_variables_count > 1
                || seen_extensions_count > 1
            {
                return ops056_error_response(
                    StatusCode::BAD_REQUEST,
                    "GAP_VALIDATION_ERROR",
                    "duplicate GraphQL GET query parameter is not permitted",
                );
            }
            // Step C: parse the sole query string at most once.
            if let Some(q_text) = queries.first() {
                let res = if let Some(vm) = vars_maps.first() {
                    check_graphql_document_expansion_limits_with_vars(
                        q_text,
                        vm,
                        &app_state.config.limits,
                    )
                } else {
                    check_graphql_document_expansion_limits(q_text, &app_state.config.limits)
                };
                if let Err(err) = res {
                    return map_get_err(err);
                }
            }
        }
        if *req.method() == Method::POST {
            let route_label = if norm_path == "/graphql/stream" {
                RouteLabel::GraphqlStream
            } else {
                RouteLabel::Graphql
            };
            let media = match negotiate_accept(req.headers(), route_label) {
                Ok(media) => media,
                Err(err) => {
                    return ops056_error_response(
                        StatusCode::NOT_ACCEPTABLE,
                        "GAP_UNSUPPORTED_FEATURE",
                        err.message(),
                    );
                }
            };
            if let Err(err) = check_post_content_type(req.headers()) {
                return ops056_error_response(
                    StatusCode::UNSUPPORTED_MEDIA_TYPE,
                    "GAP_UNSUPPORTED_MEDIA_TYPE",
                    err.message(),
                );
            }
            let (parts, body) = req.into_parts();
            let Ok(bytes) = to_bytes(body, max_bytes).await else {
                return ops056_error_response(
                    StatusCode::PAYLOAD_TOO_LARGE,
                    "GAP_PAYLOAD_TOO_LARGE",
                    "HTTP request body exceeds max_request_body_bytes",
                );
            };
            return Box::pin(handle_origin_stamped_graphql(&state, parts, &bytes, media)).await;
        }
    }

    if is_ops056_json_body_route(&norm_path, req.method()) {
        let (parts, body) = req.into_parts();
        let Ok(bytes) = to_bytes(body, max_bytes).await else {
            return ops056_error_response(
                StatusCode::PAYLOAD_TOO_LARGE,
                "GAP_PAYLOAD_TOO_LARGE",
                "HTTP request body exceeds max_request_body_bytes",
            );
        };
        if let Some(err_resp) = inspect_ops056_json_body(&bytes, max_depth) {
            return err_resp;
        }
        if matches!(norm_path.as_str(), "/a2a" | "/message:send" | "/message:stream")
            && let Ok(parsed) = serde_json::from_slice::<Value>(&bytes)
            && let Err(err) =
                scan_json_for_gapql_bombs(&parsed, &app_state.config.limits, 0, max_depth, 0)
        {
            let code = match err.code() {
                ErrorCode::DepthExceeded => "GAP_DEPTH_EXCEEDED",
                ErrorCode::ValidationError => "GAP_VALIDATION_ERROR",
                ErrorCode::ParseError => "GAP_GRAPHQL_PARSE_FAILED",
                _ => "GAP_COMPLEXITY_EXCEEDED",
            };
            return ops056_error_response(StatusCode::BAD_REQUEST, code, err.message());
        }
        let rebuilt = Request::from_parts(parts, Body::from(bytes));
        return next.run(rebuilt).await;
    }

    next.run(req).await
}

fn collect_connection_headers(headers: &HeaderMap) -> BTreeSet<String> {
    let mut set = BTreeSet::new();
    for val in headers.get_all(CONNECTION) {
        if let Ok(text) = val.to_str() {
            for tok in text.split(',') {
                let clean = tok.trim().to_ascii_lowercase();
                if !clean.is_empty() {
                    set.insert(clean);
                }
            }
        }
    }
    set
}

async fn proxy_request(
    state: &GatewayProxyState,
    req: Request<Body>,
    norm_path: &str,
) -> Response<Body> {
    let max_body = proxy_body_limit_bytes(norm_path);
    if let Some(raw_len) = req.headers().get(CONTENT_LENGTH) {
        let Ok(len) = raw_len
            .to_str()
            .ok()
            .and_then(|s| s.trim().parse::<usize>().ok())
            .ok_or(())
        else {
            return json_error_response(
                StatusCode::BAD_REQUEST,
                "GAP_INVALID_CONTENT_LENGTH",
                "invalid Content-Length header",
            );
        };
        if len > max_body {
            return json_error_response(
                StatusCode::PAYLOAD_TOO_LARGE,
                "GAP_PAYLOAD_TOO_LARGE",
                "request body exceeds proxy limit",
            );
        }
    }

    let query = req
        .uri()
        .query()
        .map_or_else(String::new, |q| format!("?{q}"));
    let target = format!("{}{}{}", state.backend_base_url, norm_path, query);
    let target_uri: Uri = match target.parse() {
        Ok(u) => u,
        Err(err) => {
            return json_error_response(
                StatusCode::BAD_GATEWAY,
                "GAP_PROXY_URI_ERROR",
                &format!("invalid backend target URI: {err}"),
            );
        }
    };

    let (parts, body) = req.into_parts();
    let bounded_body = if is_upload_proxy_path(norm_path) {
        Body::new(Limited::new(body, max_body))
    } else {
        match to_bytes(body, max_body).await {
            Ok(bytes) => {
                if parts.method == Method::POST
                    && (norm_path == "/ag-ui" || norm_path.starts_with("/ag-ui/"))
                    && let Some(err_resp) = inspect_ops056_json_body(&bytes, MAX_OPS056_JSON_DEPTH)
                {
                    return err_resp;
                }
                Body::from(bytes)
            }
            Err(_) => {
                return json_error_response(
                    StatusCode::PAYLOAD_TOO_LARGE,
                    "GAP_PAYLOAD_TOO_LARGE",
                    "request body exceeds proxy limit",
                );
            }
        }
    };

    let mut builder = Request::builder().method(parts.method).uri(target_uri);
    let req_conn_tokens = collect_connection_headers(&parts.headers);

    if let Some(headers) = builder.headers_mut() {
        for (name, val) in &parts.headers {
            let lower = name.as_str().to_ascii_lowercase();
            if name == HOST
                || is_hop_by_hop_header(&lower)
                || req_conn_tokens.contains(&lower)
                || is_untrusted_proxy_header(&lower)
            {
                continue;
            }
            headers.append(name.clone(), val.clone());
        }
    }

    let upstream_req = match builder.body(bounded_body) {
        Ok(r) => r,
        Err(err) => {
            return json_error_response(
                StatusCode::INTERNAL_SERVER_ERROR,
                "GAP_PROXY_BUILD_ERROR",
                &format!("failed to construct upstream request: {err}"),
            );
        }
    };

    match state.client.request(upstream_req).await {
        Ok(upstream_resp) => {
            let (resp_parts, resp_body) = upstream_resp.into_parts();
            let resp_conn_tokens = collect_connection_headers(&resp_parts.headers);
            let mut out = Response::new(Body::new(resp_body));
            *out.status_mut() = resp_parts.status;
            for (name, val) in &resp_parts.headers {
                let lower = name.as_str().to_ascii_lowercase();
                if (is_hop_by_hop_header(&lower) || resp_conn_tokens.contains(&lower))
                    && name != CONTENT_LENGTH
                {
                    continue;
                }
                if name == TRANSFER_ENCODING {
                    continue;
                }
                out.headers_mut().append(name.clone(), val.clone());
            }
            out
        }
        Err(err) => json_error_response(
            StatusCode::BAD_GATEWAY,
            "GAP_UPSTREAM_UNREACHABLE",
            &format!("backend upstream proxy failure: {err}"),
        ),
    }
}

async fn proxy_handler(
    State(state): State<GatewayProxyState>,
    req: Request<Body>,
) -> Response<Body> {
    let raw_path = req.uri().path().to_owned();
    if let Some(norm) = normalize_and_validate_path(&raw_path) {
        proxy_request(&state, req, &norm).await
    } else {
        json_error_response(
            StatusCode::NOT_FOUND,
            "GAP_INVALID_PATH",
            "disallowed or malformed request path",
        )
    }
}

fn content_type_for_path(path: &Path) -> &'static str {
    match path.extension().and_then(|e| e.to_str()).unwrap_or("") {
        "html" => "text/html; charset=utf-8",
        "js" | "mjs" => "application/javascript; charset=utf-8",
        "css" => "text/css; charset=utf-8",
        "json" => "application/json; charset=utf-8",
        "svg" => "image/svg+xml",
        "png" => "image/png",
        "jpg" | "jpeg" => "image/jpeg",
        "webp" => "image/webp",
        "ico" => "image/x-icon",
        "woff2" => "font/woff2",
        "woff" => "font/woff",
        "txt" => "text/plain; charset=utf-8",
        "wasm" => "application/wasm",
        _ => "application/octet-stream",
    }
}

fn sanitize_relative_path(raw: &str) -> Option<PathBuf> {
    let trimmed = raw.trim_start_matches('/');
    let mut out = PathBuf::new();
    for comp in Path::new(trimmed).components() {
        match comp {
            Component::Normal(seg) => out.push(seg),
            Component::CurDir => {}
            Component::ParentDir | Component::RootDir | Component::Prefix(_) => return None,
        }
    }
    Some(out)
}

async fn read_static_file(root: &Path, candidate: &Path, method: &Method) -> Option<Response<Body>> {
    let canon = tokio::fs::canonicalize(candidate).await.ok()?;
    if !canon.starts_with(root) || !canon.is_file() {
        return None;
    }
    let bytes = if *method == Method::HEAD {
        Vec::new()
    } else {
        tokio::fs::read(&canon).await.ok()?
    };
    let mime = content_type_for_path(&canon);
    let mut resp = Response::new(Body::from(Bytes::from(bytes)));
    *resp.status_mut() = StatusCode::OK;
    resp.headers_mut()
        .insert(CONTENT_TYPE, HeaderValue::from_static(mime));
    Some(resp)
}

async fn spa_fallback_handler(
    State(state): State<GatewayProxyState>,
    req: Request<Body>,
) -> Response<Body> {
    let raw_path = req.uri().path();
    let Some(norm_path) = normalize_and_validate_path(raw_path) else {
        return json_error_response(
            StatusCode::NOT_FOUND,
            "GAP_INVALID_PATH",
            "disallowed or malformed request path",
        );
    };
    if is_normalized_mcp_path(&norm_path) {
        return zero_mcp_error_response();
    }
    if norm_path == "/api" || norm_path.starts_with("/api/") {
        return json_error_response(
            StatusCode::NOT_FOUND,
            "GAP_ROUTE_NOT_FOUND",
            "API endpoint is retired or unavailable; use POST /graphql, /graphql/stream, /a2a, or streaming binary routes",
        );
    }

    let Some(root) = state.frontend_dir.as_deref() else {
        return json_error_response(StatusCode::NOT_FOUND, "NOT_FOUND", "route not found");
    };

    let method = req.method();
    if *method != Method::GET && *method != Method::HEAD {
        return json_error_response(StatusCode::METHOD_NOT_ALLOWED, "METHOD_NOT_ALLOWED", "method not allowed");
    }

    let Some(rel) = sanitize_relative_path(&norm_path) else {
        return json_error_response(StatusCode::NOT_FOUND, "NOT_FOUND", "invalid path");
    };

    if !rel.as_os_str().is_empty() {
        let direct = root.join(&rel);
        if let Some(resp) = read_static_file(root, &direct, method).await {
            return resp;
        }
        let dir_index = direct.join("index.html");
        if let Some(resp) = read_static_file(root, &dir_index, method).await {
            return resp;
        }
    }

    // SPA route fallback to `index.html` when path has no explicit file extension.
    if rel.extension().is_none() {
        let index_path = root.join("index.html");
        if let Some(resp) = read_static_file(root, &index_path, method).await {
            return resp;
        }
    }

    json_error_response(StatusCode::NOT_FOUND, "NOT_FOUND", "static asset not found")
}

/// Optional configuration overrides when constructing the InfiTrans gateway router.
#[derive(Default)]
pub struct InfiTransGatewayOptions {
    /// Upstream backend base URL (defaults to `DEFAULT_BACKEND_URL`).
    pub backend_url: Option<String>,
    /// Optional built SvelteKit static directory for SPA serving.
    pub frontend_dir: Option<PathBuf>,
    /// Optional base directory override for resolving relative config references.
    pub base_dir: Option<PathBuf>,
    /// Optional SQLite state path override.
    pub sqlite_path: Option<PathBuf>,
    /// Optional DecisionEvaluationService override (`Query.gap.decide`).
    pub decision_service: Option<Arc<dyn DecisionEvaluationService>>,
    /// Optional inline Cedar policy text override (primarily for tests).
    pub cedar_policy: Option<String>,
    /// Optional inline Cedar schema override paired with `cedar_policy` (`OPS-056`).
    pub cedar_schema: Option<String>,
    /// Optional Unix domain socket path enabling `local_ipc` (`FED-020`, `OPS-050`).
    pub local_ipc_socket: Option<PathBuf>,
    /// Optional Windows Named Pipe URI (`npipe://./pipe/<name>`, `FED-020`).
    pub local_ipc_named_pipe: Option<String>,
    /// Mount Model A native in-process `InfiTransInprocConnector` (`FED-013`, 0 process, 0 socket).
    pub enable_inproc_branch: bool,
    /// Optional branch ID override for the in-process connector (defaults to `"infitrans_inproc"`).
    pub inproc_branch_id: Option<String>,
    /// Optional trust tier for the in-process connector (defaults to `TrustTier::T1`).
    pub inproc_branch_trust: Option<TrustTier>,
}

/// Full assembled embedded GAP v2.2.0 runtime alongside its hardened Axum router.
#[derive(Debug)]
pub struct InfiTransGatewayRuntime {
    /// Validated `gap.toml` configuration.
    pub config: GapConfig,
    /// Shared embedded GAP gateway keeping transport listeners and caches alive.
    pub gateway: Arc<EmbeddedGateway>,
    /// Hardened Zero-MCP HTTP router wrapping `gateway.routes_explicit()`.
    pub router: Router,
}

impl InfiTransGatewayRuntime {
    /// Returns the startup-detected [`HardwareProfile`] attached to the runtime (`OPT-006`).
    #[must_use]
    pub fn hardware_profile(&self) -> &HardwareProfile {
        &self.gateway.assembled().app_state.hardware_profile
    }

    /// Returns the active [`AdaptiveEngineConfig`] attached to the runtime (`OPT-007`).
    #[must_use]
    pub fn engine_config(&self) -> &AdaptiveEngineConfig {
        &self.gateway.assembled().app_state.engine_config
    }
}

/// Returns `true` for single-underscore InfiTrans/Compose helper `GAP_*` environment variables
/// (such as `GAP_LOCAL_IPC_SOCKET`, `GAP_LISTEN`, `GAP_RESPONSE_CACHE_*`, `GAP_CLUSTER_REPLICAS`,
/// `GAP_OPERATION_CACHE_ENABLED`, `GAP_OPERATION_CACHE_MAX_ENTRIES`,
/// `GAP_PRE_PARSE_RESPONSE_CACHE`, `GAP_FRAMING`, `GAP_RUNTIME_TOPOLOGY`,
/// `GAP_ROUTER_PROVIDER`, `GAP_ROUTER_ENDPOINT`, `GAP_ROUTER_MODEL`, `GAP_ROUTER_PQC_TLS_MODE`,
/// `GAP_ROUTER_MIN_CONFIDENCE`, `GAP_ROUTER_MAX_LEN`, `GAP_CUA_*`, `GAP_ENGINE_*`,
/// `GAP_A2A_*`, `GAP_DOCS_*`, `GAP_ARTIFACT_*`, `GAP_TRANSLATION_*`,
/// `GAP_GATEWAY_URL`, `GAP_JWKS_CA_CERT_FILE`, `GAP_CONFIG`, etc.) that must be excluded before `GapConfig::from_toml_and_env`
/// parses `gap.toml` under `#[serde(deny_unknown_fields)]`.
///
/// Retains non-`GAP_*` variables (used for `env://` `SecretRef` resolution), structured
/// `GAP_<SECTION>__<FIELD>` overrides (`GAP_SERVER__RUNTIME__*`, `GAP_GATEWAY__FAST_PATH__*`,
/// `GAP_EXEC__MICRO_BATCH__*`, `GAP_ENGINE__*`, `GAP_ROUTER__*`, `GAP_A2A__*`, `GAP_BRANCHES__*`, etc.), top-level `GapConfig` keys
/// (`GAP_PROFILE`, `GAP_API_KEYS`, `GAP_BRANCHES`), `GAP_VAULT_*`, and built-in `gap-server`
/// runtime helper keys.
#[must_use]
pub fn is_infitrans_helper_gap_env(key: &str) -> bool {
    key.starts_with("GAP_")
        && !key.contains("__")
        && !matches!(
            key,
            "GAP_PROFILE"
                | "GAP_API_KEYS"
                | "GAP_BRANCHES"
                | "GAP_DRIFT_POLL_INTERVAL_MS"
                | "GAP_PEER_SUBJECT_ASSERTION"
                | "GAP_WORKER_NO_NETWORK"
        )
        && !key.starts_with("GAP_VAULT_")
}

/// Complement of [`is_infitrans_helper_gap_env`] indicating whether an environment variable should
/// be forwarded into [`ServerFile::load_with_env`].
#[must_use]
pub fn should_forward_env_to_server_file(key: &str) -> bool {
    !is_infitrans_helper_gap_env(key)
}

fn normalize_cua_app_token(raw: &str) -> String {
    const SUFFIXES: &[&str] = &[
        ".app",
        ".exe",
        ".bat",
        ".cmd",
        ".sh",
        ".com",
        ".lnk",
        ".desktop",
    ];
    let trimmed = raw
        .trim()
        .to_ascii_lowercase()
        .trim_end_matches(['/', '\\'])
        .to_owned();
    let basename = trimmed.rsplit(['/', '\\']).next().unwrap_or(&trimmed);
    let mut stem = basename.to_owned();
    loop {
        let mut stripped = false;
        for suffix in SUFFIXES {
            if let Some(rest) = stem.strip_suffix(suffix) {
                stem = rest.trim_end_matches('.').to_owned();
                stripped = true;
                break;
            }
        }
        if !stripped {
            break;
        }
    }
    stem
}

fn validate_hardened_cua_allowed_apps(server_file: &ServerFile) -> Result<(), AssembleError> {
    for (idx, branch) in server_file.config().branches.iter().enumerate() {
        let Some(comp) = branch.computer.as_ref() else {
            continue;
        };
        let extra_denied: BTreeSet<String> = comp
            .denied_apps
            .iter()
            .map(|app| normalize_cua_app_token(app))
            .filter(|t| !t.is_empty())
            .collect();
        for raw_app in &comp.allowed_apps {
            let raw_lower = raw_app.trim().to_ascii_lowercase();
            let norm = normalize_cua_app_token(raw_app);
            let is_default_denied = DEFAULT_CUA_DENIED_APPS
                .iter()
                .any(|denied| normalize_cua_app_token(denied) == norm || *denied == raw_lower);
            if norm.is_empty() || is_default_denied || extra_denied.contains(&norm) {
                return Err(ServerConfigError::from(ConfigError::Validation {
                    field: "branches[].computer.allowed_apps",
                    reason: format!(
                        "branches[{idx}] (`{}`): allowed_apps entry `{raw_app}` resolves to denied CUA application `{norm}` (`CUA-008`)",
                        branch.id
                    ),
                })
                .into());
            }
        }
    }
    Ok(())
}

/// Loads a `gap.toml` [`ServerFile`] from disk using process environment variables filtered via
/// [`is_infitrans_helper_gap_env`], enforcing hardened CUA denied-app canonicalization (`CUA-008`).
///
/// # Errors
///
/// Returns [`AssembleError`] if reading, parsing, or validating `config_path` (including any
/// forwarded `GAP_*__*` override or denied CUA `allowed_apps` token) fails.
pub fn load_filtered_server_file(config_path: impl AsRef<Path>) -> Result<ServerFile, AssembleError> {
    load_filtered_server_file_with_env(config_path, std::env::vars())
}

/// Same as [`load_filtered_server_file`], accepting an explicit environment iterator for
/// deterministic tests without mutating process environment variables (`edition = "2024"`).
///
/// # Errors
///
/// Returns [`AssembleError`] if reading, parsing, or validating `config_path` (including any
/// forwarded `GAP_*__*` override or denied CUA `allowed_apps` token) fails.
pub fn load_filtered_server_file_with_env<I, K, V>(
    config_path: impl AsRef<Path>,
    env_vars: I,
) -> Result<ServerFile, AssembleError>
where
    I: IntoIterator<Item = (K, V)>,
    K: Into<String>,
    V: Into<String>,
{
    let filtered_env: Vec<(String, String)> = env_vars
        .into_iter()
        .map(|(k, v)| (k.into(), v.into()))
        .filter(|(k, _)| should_forward_env_to_server_file(k))
        .collect();
    let server_file = ServerFile::load_with_env(config_path, filtered_env)?;
    validate_hardened_cua_allowed_apps(&server_file)?;
    Ok(server_file)
}

/// Assembles an [`InfiTransGatewayRuntime`] from a `gap.toml` file path using process
/// environment variables (filtering out flat InfiTrans runtime helper `GAP_*` env vars),
/// optionally enables `local_ipc` (`unix://`), and mounts all InfiTrans guards, streaming binary
/// proxy routes, and SPA fallback on [`InfiTransGatewayRuntime::router`].
///
/// NOTE: Deliberately avoids `EmbeddedGateway::enable_http_server(...)` because `gap-server`'s
/// internal HTTP server mounts `gap_transport::router` (`/mcp`); HTTP MUST stay behind
/// [`wrap_embedded_gateway_arc`] + [`zero_mcp_and_proxy_middleware`].
///
/// # Errors
///
/// Returns [`AssembleError`] if reading `config_path`, assembling the gateway, compiling Cedar
/// policies/schema, or binding optional `local_ipc` fails.
pub async fn build_gateway_from_config_file(
    config_path: impl AsRef<Path>,
    opts: InfiTransGatewayOptions,
) -> Result<InfiTransGatewayRuntime, AssembleError> {
    build_gateway_from_config_file_with_env(config_path, std::env::vars(), opts).await
}

/// Same as [`build_gateway_from_config_file`], accepting an explicit environment iterator for
/// deterministic testing without mutating process environment variables (`edition = "2024"`).
///
/// # Errors
///
/// Returns [`AssembleError`] if reading `config_path`, assembling the gateway, compiling Cedar
/// policies/schema, or binding optional `local_ipc` fails.
pub async fn build_gateway_from_config_file_with_env<I, K, V>(
    config_path: impl AsRef<Path>,
    env_vars: I,
    opts: InfiTransGatewayOptions,
) -> Result<InfiTransGatewayRuntime, AssembleError>
where
    I: IntoIterator<Item = (K, V)>,
    K: Into<String>,
    V: Into<String>,
{
    let env_vec: Vec<(String, String)> = env_vars
        .into_iter()
        .map(|(k, v)| (k.into(), v.into()))
        .collect();
    let server_file = load_filtered_server_file_with_env(
        config_path,
        env_vec.iter().map(|(k, v)| (k.as_str(), v.as_str())),
    )?;
    let mut cfg = server_file.config().clone();
    let mut builder = EmbeddedGatewayBuilder::from_server_file(server_file)
        .with_a2a_text_agent(Arc::new(InfiTransTextAgent::new()));
    if cfg.profile != Profile::Prod || cfg.federation.inbound_enabled {
        cfg.federation.inbound_enabled = true;
        builder = builder.with_peer_inbound(true);
    }
    if opts.enable_inproc_branch {
        let raw_id = opts
            .inproc_branch_id
            .as_deref()
            .unwrap_or("infitrans_inproc");
        let branch_id = BranchId::new(raw_id).map_err(|err| {
            ServerConfigError::Config(ConfigError::InvalidEntry {
                path: "inproc_branch_id".to_owned(),
                reason: err.to_string(),
            })
        })?;
        if cfg.branches.iter().any(|b| b.id == branch_id) {
            return Err(ServerConfigError::Config(ConfigError::InvalidEntry {
                path: "inproc_branch_id".to_owned(),
                reason: format!("duplicate branch id `{branch_id}` collides with configured [[branches]]"),
            })
            .into());
        }
        let trust = opts.inproc_branch_trust.unwrap_or(TrustTier::T1);
        let spec = build_inproc_branch_spec(branch_id, trust)?;
        let connector = InfiTransInprocConnector::from_env_iter(
            "inproc",
            "in_process",
            env_vec.iter().map(|(k, v)| (k.as_str(), v.as_str())),
        )
        .map_err(|reason| {
            ServerConfigError::Config(ConfigError::InvalidEntry {
                path: "inproc_connector".to_owned(),
                reason,
            })
        })?;
        cfg.branches.push(spec.clone());
        builder = builder.with_branch_config(spec, connector);
    }
    if let Some(base_dir) = opts.base_dir.clone() {
        builder = builder.with_base_dir(base_dir);
    }
    if let Some(sqlite_path) = opts.sqlite_path.clone() {
        cfg.storage.sqlite_path = sqlite_path.display().to_string();
        builder = builder.with_sqlite_path(sqlite_path);
    }
    if let Some(service) = opts.decision_service.clone() {
        builder = builder.with_decision_service(service);
    }
    if let Some(policy) = opts.cedar_policy.clone() {
        if let Some(schema) = opts.cedar_schema.as_deref() {
            builder = builder.with_cedar_policy_with_schema(schema, policy)?;
        } else {
            builder = builder.with_cedar_policy(policy)?;
        }
    }
    let gateway = builder.build().await?;
    if opts.local_ipc_socket.is_some()
        || opts.local_ipc_named_pipe.is_some()
        || cfg.transport_modes.local_ipc.enabled
    {
        let mut local_ipc_cfg: LocalIpcModeConfig = cfg.transport_modes.local_ipc.clone();
        local_ipc_cfg.enabled = true;
        if let Some(sock) = opts.local_ipc_socket.as_ref() {
            local_ipc_cfg.unix_socket = Some(sock.display().to_string());
        }
        if let Some(pipe) = opts.local_ipc_named_pipe.as_deref() {
            let trimmed = pipe.trim();
            let candidate = if trimmed
                .get(..8)
                .is_some_and(|prefix| prefix.eq_ignore_ascii_case("npipe://"))
            {
                format!("npipe://{}", trimmed.get(8..).unwrap_or_default())
            } else {
                format!("npipe://{trimmed}")
            };
            let parsed = EndpointUri::parse(&candidate).map_err(|err| {
                ServerConfigError::Config(ConfigError::InvalidEntry {
                    path: "transport_modes.local_ipc.named_pipe".to_owned(),
                    reason: err.to_string(),
                })
            })?;
            if parsed.scheme() != EndpointScheme::Npipe {
                return Err(ServerConfigError::Config(ConfigError::InvalidEntry {
                    path: "transport_modes.local_ipc.named_pipe".to_owned(),
                    reason: "expected npipe://./pipe/<name> URI".to_owned(),
                })
                .into());
            }
            local_ipc_cfg.named_pipe = Some(parsed.as_str().to_owned());
            return Err(AssembleError::TransportMode(
                "transport_modes.local_ipc.named_pipe is config-validated only; Windows named-pipe listener runtime is not supported by GraphProtocol d39280a on this target (use unix_socket / unix:// instead)".to_owned(),
            ));
        }
        if local_ipc_cfg.named_pipe.is_some() && opts.local_ipc_socket.is_none() {
            return Err(AssembleError::TransportMode(
                "transport_modes.local_ipc.named_pipe is config-validated only; Windows named-pipe listener runtime is not supported by GraphProtocol d39280a on this target (use unix_socket / unix:// instead)".to_owned(),
            ));
        }
        gateway
            .enable_local_ipc(local_ipc_cfg.clone())
            .await
            .map_err(|err| AssembleError::TransportMode(err.to_string()))?;
        cfg.transport_modes.local_ipc = local_ipc_cfg;
    }
    if cfg.transport_modes.offline_lan.enabled {
        let offline_lan_cfg: OfflineLanModeConfig = cfg.transport_modes.offline_lan.clone();
        gateway
            .enable_offline_lan(offline_lan_cfg)
            .await
            .map_err(|err| AssembleError::TransportMode(err.to_string()))?;
    }
    let gateway = Arc::new(gateway);
    let jwks_auth = GatewayJwksAuth::from_gap_config(&cfg).map(Arc::new);
    let router = wrap_embedded_gateway_arc_with_jwks(
        Arc::clone(&gateway),
        opts.backend_url,
        opts.frontend_dir,
        jwks_auth,
    );
    Ok(InfiTransGatewayRuntime {
        config: cfg,
        gateway,
        router,
    })
}

/// Assembles an [`EmbeddedGateway`] from a `gap.toml` file path and mounts all InfiTrans
/// guards, streaming binary proxy routes, and SPA fallback on an [`axum::Router`].
///
/// # Errors
///
/// Returns [`AssembleError`] if reading `config_path`, assembling the underlying gateway, or
/// enabling `local_ipc` fails.
pub async fn build_router_from_config_file(
    config_path: impl AsRef<Path>,
    opts: InfiTransGatewayOptions,
) -> Result<(GapConfig, Router), AssembleError> {
    let runtime = build_gateway_from_config_file(config_path, opts).await?;
    Ok((runtime.config, runtime.router))
}

/// Wraps an already-built `Arc<EmbeddedGateway>` with Strict Zero-MCP enforcement, streaming
/// backend proxy routes, and optional static SPA serving (without JWKS validation).
///
/// Uses `gateway.routes_explicit()` + `Extension(Arc::clone(&gateway))` so `TransportModeController`
/// and assembled caches remain alive without invoking `gap_transport::router` (`/mcp`).
pub fn wrap_embedded_gateway_arc(
    gateway: Arc<EmbeddedGateway>,
    backend_url: Option<String>,
    frontend_dir: Option<PathBuf>,
) -> Router {
    wrap_embedded_gateway_arc_with_jwks(gateway, backend_url, frontend_dir, None)
}

/// Same as [`wrap_embedded_gateway_arc`], attaching optional [`GatewayJwksAuth`] for asymmetric
/// `EdDSA` / PQC `Authorization: Bearer <jwt>` validation on `POST /graphql` and `/graphql/stream`.
pub fn wrap_embedded_gateway_arc_with_jwks(
    gateway: Arc<EmbeddedGateway>,
    backend_url: Option<String>,
    frontend_dir: Option<PathBuf>,
    jwks_auth: Option<Arc<GatewayJwksAuth>>,
) -> Router {
    let proxy_state = GatewayProxyState::new(
        backend_url.unwrap_or_else(|| DEFAULT_BACKEND_URL.to_owned()),
        frontend_dir,
    );

    let spa_router: Router = Router::new()
        .fallback(spa_fallback_handler)
        .with_state(proxy_state.clone());

    let mw_state = Arc::new(GatewayMiddlewareState {
        gateway: Arc::clone(&gateway),
        jwks_auth,
    });

    let native_gap_routes = gateway
        .routes_explicit()
        .layer(middleware::from_fn_with_state(
            mw_state,
            ops056_http_origin_middleware,
        ))
        .layer(Extension(gateway));

    Router::new()
        .route("/api/upload", any(proxy_handler))
        .route("/api/upload/{id}/xliff", any(proxy_handler))
        .route("/api/download/{*rest}", any(proxy_handler))
        .route("/api/import-xliff", any(proxy_handler))
        .route("/api/jobs/{id}/xliff", any(proxy_handler))
        .route("/api/jobs/{id}/segments/reconstruct", any(proxy_handler))
        .route("/api/glossary/upload", any(proxy_handler))
        .route("/api/glossary/export", any(proxy_handler))
        .route("/api/health", any(proxy_handler))
        .route("/.well-known/jwks.json", any(proxy_handler))
        .with_state(proxy_state.clone())
        .merge(native_gap_routes)
        .fallback_service(spa_router)
        .layer(middleware::from_fn_with_state(
            proxy_state,
            zero_mcp_and_proxy_middleware,
        ))
}

/// Wraps an already-built [`EmbeddedGateway`] with Strict Zero-MCP enforcement, streaming
/// backend proxy routes, and optional static SPA serving.
pub fn wrap_embedded_gateway(
    gateway: EmbeddedGateway,
    backend_url: Option<String>,
    frontend_dir: Option<PathBuf>,
) -> Router {
    wrap_embedded_gateway_arc(Arc::new(gateway), backend_url, frontend_dir)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn r12_l01_preguard_scopes_steps_cap_to_pipeline_and_submit_task_only() {
        let limits = LimitsConfig {
            max_pipeline_steps: 16,
            ..LimitsConfig::default()
        };
        let twenty_ints = (0..20).map(|i| i.to_string()).collect::<Vec<_>>().join(", ");
        let explain_doc = format!(
            r#"query {{ gap {{ explain(document: "{{ __typename }}", variables: {{ steps: [{twenty_ints}] }}) {{ estimatedCost }} }} }}"#
        );
        let empty_vars = serde_json::Map::new();
        assert!(
            check_graphql_document_expansion_limits_with_vars(&explain_doc, &empty_vars, &limits)
                .is_ok(),
            "R12-L-01: pre-guard must allow domain variables.steps > max_pipeline_steps inside explain"
        );

        let twenty_steps = (0..20)
            .map(|i| format!(r#"{{ id: "s{i}", gapql: "{{ __typename }}" }}"#))
            .collect::<Vec<_>>()
            .join(", ");
        let pipeline_doc = format!(
            r#"query {{ gap {{ pipeline(input: {{ steps: [{twenty_steps}] }}) {{ state }} }} }}"#
        );
        let res = check_graphql_document_expansion_limits_with_vars(
            &pipeline_doc,
            &empty_vars,
            &limits,
        );
        assert!(matches!(
            res,
            Err(ref err) if err.code() == ErrorCode::ComplexityExceeded
        ));
    }

    #[test]
    fn medium01_should_proxy_to_backend_rejects_overlapping_prefix_suffix_without_panic() {
        for bad in [
            "/api/upload/xliff",
            "/api/jobs/xliff",
            "/api/jobs/segments/reconstruct",
            "/api/upload//xliff",
            "/api/jobs//xliff",
        ] {
            assert!(
                !should_proxy_to_backend(bad),
                "should_proxy_to_backend must return false without panicking for {bad}"
            );
            assert!(
                !is_upload_proxy_path(bad),
                "is_upload_proxy_path must return false without panicking for {bad}"
            );
        }
        assert!(should_proxy_to_backend("/api/upload/abc/xliff"));
        assert!(should_proxy_to_backend("/api/jobs/abc/xliff"));
        assert!(should_proxy_to_backend("/api/jobs/abc/segments/reconstruct"));
        assert!(is_upload_proxy_path("/api/upload/abc/xliff"));
        assert!(is_upload_proxy_path("/api/jobs/abc/xliff"));
        assert!(!is_upload_proxy_path("/api/jobs/abc/segments/reconstruct"));
    }
}
