#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]

use std::collections::BTreeMap;
#[cfg(unix)]
use std::os::unix::fs::PermissionsExt;
use std::sync::Arc;
use std::sync::atomic::{AtomicUsize, Ordering};

use std::time::Duration;

use axum::Router;
use axum::body::{Body, to_bytes};
use axum::http::header::{CONTENT_TYPE, HeaderValue};
use axum::http::{Method, Request, StatusCode};
use axum::routing::{get, post};
use futures_util::stream;
use gap_core::config::GapConfig;
use gap_core::context::RequestContext;
use gap_core::decision::{
    DecideBatchRequest, DecisionAnswerView, DecisionBatchView, DecisionEvaluationService,
    DecisionProbabilityView, DecisionQuestionKind, DecisionStatus,
};
use gap_core::error::GapResult;
use gap_core::snapshot::TrustTier;
use gap_core::traits::{BoxFuture, GraphqlRequest};
use gap_ngc_sdk::error::json_map_to_prost_struct;
use gap_ngc_sdk::mock::MockConnector;
use gap_proto::ngc::v1::{
    Capabilities as ProtoCapabilities, Complete, ConnectorDescription, DescribeResponse, Limits,
    OpKind, OperationDescriptor, Protocol as ProtoProtocol, QueryResponse, RowSetChunk,
    SideEffectHint, query_response,
};
use gap_proto::wire::{
    DEFAULT_MAX_FRAME_BYTES, GAPB_HEADER_LEN, GapWireControl, GapWireFrame, GapWireHeader,
    decode_frame, encode_frame, gap_wire_frame, parse_frame_header,
};
use gap_sec::authn::crypto::{Ed25519SigningKey, base64url_encode};
use gap_sec::authz::DEFAULT_CEDAR_SCHEMA;
use gap_sec::crypto::{blake3_hash, hex_encode};
use gap_server::{CancellationToken, EmbeddedGatewayBuilder, ServerFile};
use gap_transport::{LocalIpcClient, ServeOptions};
use infitrans_gateway::{
    InfiTransGatewayOptions, InfiTransTextAgent, build_gateway_from_config_file,
    build_gateway_from_config_file_with_env, is_infitrans_helper_gap_env, wrap_embedded_gateway,
    wrap_embedded_gateway_arc,
};
use serde_json::{Map, Value, json};
use tempfile::TempDir;
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::net::{TcpListener, UnixStream};
use tower::ServiceExt as _;

const TEST_API_KEY: &str = "infitrans_gateway_test_key_01";

fn test_policy() -> &'static str {
    r#"
        permit(
            principal,
            action in [
                Action::"Discover",
                Action::"Execute",
                Action::"Traverse",
                Action::"Mutate",
                Action::"SubmitTask",
                Action::"CancelTask",
                Action::"AdminSchema"
            ],
            resource
        ) when {
            resource has tenant && principal.tenant == resource.tenant
        };
    "#
}

fn minimal_dev_config(raw_key: &str) -> GapConfig {
    let key_hash = hex_encode(&blake3_hash(raw_key.as_bytes()));
    let toml = format!(
        r#"
profile = "dev"

[auth]
allow_anonymous = false

[federation]
node_id = "infitrans-gateway-test"
max_hops = 4

[[api_keys]]
id = "infitrans-test-client"
key_hash = "{key_hash}"
tenant = "default"
scopes = ["read", "read:all", "mutate:run", "translate", "tasks:decide", "admin:schema"]
"#
    );
    GapConfig::from_toml_str(&toml).expect("valid GapConfig")
}

fn mock_languages_connector_counted(calls: Option<Arc<AtomicUsize>>) -> MockConnector {
    let sdl = "type InfiTransLanguage { code: String! name: String! }\ntype Query { languages: [InfiTransLanguage!]! @cost(weight: 1) }".to_owned();
    let desc = ConnectorDescription {
        connector_id: "infitrans_mock".to_owned(),
        connector_version: "1.3.0".to_owned(),
        ngc_version: "gap/0.1".to_owned(),
        protocol: ProtoProtocol::Custom as i32,
        spec_hash: "ab".repeat(32),
        capabilities: Some(ProtoCapabilities {
            idempotency: true,
            ..ProtoCapabilities::default()
        }),
        limits: Some(Limits {
            max_batch_size: 16,
            max_in_flight: 16,
            max_page_size: 100,
            default_timeout_ms: 10_000,
            max_response_bytes: 1_048_576,
        }),
        schema_sdl: sdl,
        operations: vec![OperationDescriptor {
            name: "languages".to_owned(),
            kind: OpKind::Query as i32,
            description: "List supported translation languages".to_owned(),
            side_effect_hint: SideEffectHint::SeNone as i32,
            idempotent_hint: true,
            cost_weight: 1,
            ..OperationDescriptor::default()
        }],
        meta: None,
        auth: None,
    };

    let rows: Vec<Map<String, Value>> = vec![
        json!({ "code": "ja", "name": "Japanese" })
            .as_object()
            .unwrap()
            .clone(),
        json!({ "code": "vi", "name": "Vietnamese" })
            .as_object()
            .unwrap()
            .clone(),
    ];

    MockConnector::new()
        .on_describe(move |_, _| {
            Ok(DescribeResponse {
                description: Some(desc.clone()),
                ..DescribeResponse::default()
            })
        })
        .on_query(move |_, _| {
            if let Some(counter) = calls.as_ref() {
                counter.fetch_add(1, Ordering::AcqRel);
            }
            let mapped = rows.iter().map(json_map_to_prost_struct).collect();
            Ok(Box::pin(stream::iter(vec![
                Ok(QueryResponse {
                    chunk: Some(query_response::Chunk::Rows(RowSetChunk {
                        foreach_index: 0,
                        rows: mapped,
                        last_for_index: true,
                        error: None,
                    })),
                }),
                Ok(QueryResponse {
                    chunk: Some(query_response::Chunk::Complete(Complete {
                        upstream_calls: 1,
                        ..Complete::default()
                    })),
                }),
            ])))
        })
}

fn mock_languages_connector() -> MockConnector {
    mock_languages_connector_counted(None)
}

#[derive(Debug)]
struct StubDecisionService;

impl DecisionEvaluationService for StubDecisionService {
    fn evaluate_decisions<'a>(
        &'a self,
        _ctx: &'a RequestContext,
        req: DecideBatchRequest,
    ) -> BoxFuture<'a, GapResult<DecisionBatchView>> {
        Box::pin(async move {
            let answers = req
                .questions
                .into_iter()
                .map(|q| {
                    let picked = q
                        .criteria
                        .first()
                        .map_or_else(|| "general".to_owned(), |c| c.key.clone());
                    DecisionAnswerView {
                        key: q.key,
                        kind: q.kind,
                        choice: (q.kind == DecisionQuestionKind::Choice).then_some(picked),
                        score: (q.kind == DecisionQuestionKind::Score).then_some(4.6),
                        noul: (q.kind == DecisionQuestionKind::Noul).then_some(0.95),
                        yes: (q.kind == DecisionQuestionKind::Noul).then_some(true),
                        confidence: 0.95,
                        probabilities: vec![DecisionProbabilityView {
                            key: "it".to_owned(),
                            probability: 0.95,
                        }],
                    }
                })
                .collect();
            Ok(DecisionBatchView {
                status: DecisionStatus::Completed,
                model: "infitrans-s1".to_owned(),
                router: "s1:infitrans-s1".to_owned(),
                input_tokens: 16,
                output_tokens: 0,
                answers,
                warning: None,
            })
        })
    }
}

async fn spawn_mock_backend() -> (String, tokio::task::JoinHandle<()>) {
    let app = Router::new()
        .route("/api/health", get(|| async { axum::Json(json!({ "status": "healthy" })) }))
        .route(
            "/.well-known/jwks.json",
            get(|| async {
                axum::Json(json!({
                    "keys": [{ "kty": "OKP", "crv": "Ed25519", "alg": "EdDSA", "kid": "infitrans-jwt-ed25519-v1", "x": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA" }]
                }))
            }),
        )
        .route(
            "/api/upload",
            post(|body: axum::body::Bytes| async move {
                axum::Json(json!({ "job_id": "jobs:test1", "received_bytes": body.len() }))
            }),
        )
        .route(
            "/api/jobs/{id}/xliff",
            get(|axum::extract::Path(id): axum::extract::Path<String>| async move {
                axum::Json(json!({ "job_id": id, "xliff_version": "2.1" }))
            }),
        )
        .route(
            "/api/upload/{id}/xliff",
            get(|axum::extract::Path(id): axum::extract::Path<String>| async move {
                axum::Json(json!({ "job_id": id, "upload_xliff": true }))
            }),
        )
        .route(
            "/api/download/{id}",
            get(|axum::extract::Path(id): axum::extract::Path<String>| async move {
                axum::Json(json!({ "job_id": id, "download": true }))
            }),
        )
        .route(
            "/ag-ui/capabilities",
            get(|headers: axum::http::HeaderMap| async move {
                let has_key = |k: &str| headers.contains_key(k);
                axum::Json(json!({
                    "protocol": "ag-ui",
                    "version": "1.0",
                    "spoof_headers_present": {
                        "x_gap_connector_auth": has_key("x-gap-connector-auth"),
                        "x_gap_tenant_id": has_key("x-gap-tenant-id"),
                        "x_forwarded_for": has_key("x-forwarded-for"),
                        "x_forwarded_host": has_key("x-forwarded-host"),
                        "x_forwarded_proto": has_key("x-forwarded-proto"),
                        "x_real_ip": has_key("x-real-ip"),
                        "forwarded": has_key("forwarded"),
                        "x_evil": has_key("x-evil"),
                        "transport_origin": has_key("transport-origin"),
                        "x_gap_transport_origin": has_key("x-gap-transport-origin"),
                        "gap_transport_uid": has_key("gap_transport_uid"),
                        "x_gap_transport_uid": has_key("x_gap_transport_uid"),
                        "gap_transport_fingerprint": has_key("gap_transport_fingerprint"),
                        "x_gap_transport_fingerprint": has_key("x_gap_transport_fingerprint"),
                        "gap_transport_origin_mixed": has_key("gap-transport_origin"),
                        "peer_uid": has_key("peer-uid")
                    }
                }))
            }),
        )
        .route(
            "/ag-ui",
            post(|body: axum::body::Bytes| async move {
                axum::Json(json!({ "ok": true, "bytes": body.len() }))
            }),
        );

    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let handle = tokio::spawn(async move {
        let _ = axum::serve(listener, app).await;
    });
    (format!("http://{addr}"), handle)
}

#[tokio::test]
async fn embedded_gateway_graphql_decide_a2a_proxy_spa_and_zero_mcp() {
    let dir = TempDir::new().unwrap();
    let spa_dir = dir.path().join("frontend_build");
    std::fs::create_dir_all(&spa_dir).unwrap();
    std::fs::write(spa_dir.join("index.html"), "<html><body>InfiTrans SPA</body></html>").unwrap();

    let (backend_url, backend_task) = spawn_mock_backend().await;

    let gw = EmbeddedGatewayBuilder::from_config(minimal_dev_config(TEST_API_KEY))
        .with_base_dir(dir.path())
        .with_sqlite_path(dir.path().join("state/gw.db"))
        .with_branch("infitrans_mock", TrustTier::T1, mock_languages_connector())
        .unwrap()
        .with_peer_inbound(true)
        .with_a2a_text_agent(Arc::new(InfiTransTextAgent::new()))
        .with_decision_service(Arc::new(StubDecisionService))
        .with_cedar_policy(test_policy())
        .unwrap()
        .build()
        .await
        .unwrap();

    let app = wrap_embedded_gateway(gw, Some(backend_url), Some(spa_dir));

    // 1) GraphQL root query (`embed-minimal`)
    let gql_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {TEST_API_KEY}"))
                .body(Body::from(r#"{"query":"{ languages { code name } }"}"#))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(gql_resp.status(), StatusCode::OK);
    let gql_json: Value =
        serde_json::from_slice(&to_bytes(gql_resp.into_body(), 65_536).await.unwrap()).unwrap();
    assert_eq!(gql_json["data"]["languages"][0]["code"], "ja");

    // 2) System-1 `Query.gap.decide` via GraphQL (`GQL-025`, `outputTokens == 0`)
    let decide_query = json!({
        "query": r#"
            query {
                gap {
                    decide(input: {
                        state: "{\"filename\":\"spec.docx\"}",
                        questions: [{
                            key: "domain",
                            kind: CHOICE,
                            instructions: "Classify domain",
                            criteria: [
                                { key: "it", description: "IT / Software" },
                                { key: "legal", description: "Legal / Contracts" }
                            ]
                        }]
                    }) {
                        status
                        outputTokens
                        answers { key choice confidence }
                    }
                }
            }
        "#
    });
    let decide_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {TEST_API_KEY}"))
                .body(Body::from(decide_query.to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(decide_resp.status(), StatusCode::OK);
    let decide_json: Value =
        serde_json::from_slice(&to_bytes(decide_resp.into_body(), 65_536).await.unwrap()).unwrap();
    assert_eq!(
        decide_json["data"]["gap"]["decide"]["status"], "COMPLETED",
        "unexpected Query.gap.decide response: {decide_json}"
    );
    assert_eq!(
        decide_json["data"]["gap"]["decide"]["outputTokens"], 0,
        "unexpected Query.gap.decide response: {decide_json}"
    );
    assert_eq!(
        decide_json["data"]["gap"]["decide"]["answers"][0]["choice"], "it",
        "unexpected Query.gap.decide response: {decide_json}"
    );

    // 3) Discovery: `GET /.well-known/agent-card.json` + A2A `SendMessage` (`{ text }` & `{ gapql }`)
    let card_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::GET)
                .uri("/.well-known/agent-card.json")
                .header("authorization", format!("Bearer {TEST_API_KEY}"))
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(card_resp.status(), StatusCode::OK);
    let card_json: Value =
        serde_json::from_slice(&to_bytes(card_resp.into_body(), 65_536).await.unwrap()).unwrap();
    assert!(card_json.get("name").is_some(), "agent card missing name: {card_json}");

    let a2a_req = json!({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "SendMessage",
        "params": {
            "message": {
                "messageId": "msg-1",
                "role": "ROLE_USER",
                "parts": [{ "text": "translate contract from ja to vi" }]
            }
        }
    });
    let a2a_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/a2a")
                .header(CONTENT_TYPE, "application/json")
                .header("a2a-version", "1.0")
                .header("authorization", format!("Bearer {TEST_API_KEY}"))
                .body(Body::from(a2a_req.to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(a2a_resp.status(), StatusCode::OK);
    let a2a_json: Value =
        serde_json::from_slice(&to_bytes(a2a_resp.into_body(), 65_536).await.unwrap()).unwrap();
    assert_eq!(
        a2a_json["result"]["task"]["status"]["state"], "TASK_STATE_COMPLETED",
        "unexpected A2A response: {a2a_json}"
    );

    // 4) Strict Zero-MCP guard blocks `/mcp` and `/mcp/tools` with `404 GAP_ZERO_MCP_POLICY`
    for mcp_uri in ["/mcp", "/mcp/", "/mcp/tools"] {
        let mcp_resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri(mcp_uri)
                    .header(CONTENT_TYPE, "application/json")
                    .header("authorization", format!("Bearer {TEST_API_KEY}"))
                    .body(Body::from(r#"{"jsonrpc":"2.0","id":1,"method":"tools/list"}"#))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(mcp_resp.status(), StatusCode::NOT_FOUND, "uri={mcp_uri}");
        assert_eq!(
            mcp_resp.headers().get("x-gap-zero-mcp"),
            Some(&HeaderValue::from_static("enforced"))
        );
        let mcp_json: Value =
            serde_json::from_slice(&to_bytes(mcp_resp.into_body(), 65_536).await.unwrap()).unwrap();
        assert_eq!(mcp_json["error"]["code"], "GAP_ZERO_MCP_POLICY");
    }

    // 5) Backend proxy routes (`/api/health`, `/.well-known/jwks.json`, `/api/upload`, `/ag-ui/capabilities`)
    let health_resp = app
        .clone()
        .oneshot(Request::builder().uri("/api/health").body(Body::empty()).unwrap())
        .await
        .unwrap();
    assert_eq!(health_resp.status(), StatusCode::OK);

    let jwks_resp = app
        .clone()
        .oneshot(Request::builder().uri("/.well-known/jwks.json").body(Body::empty()).unwrap())
        .await
        .unwrap();
    assert_eq!(jwks_resp.status(), StatusCode::OK);
    let jwks_json: Value =
        serde_json::from_slice(&to_bytes(jwks_resp.into_body(), 65_536).await.unwrap()).unwrap();
    assert_eq!(jwks_json["keys"][0]["alg"], "EdDSA");

    let agui_caps = app
        .clone()
        .oneshot(Request::builder().uri("/ag-ui/capabilities").body(Body::empty()).unwrap())
        .await
        .unwrap();
    assert_eq!(agui_caps.status(), StatusCode::OK);

    let upload_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/api/upload")
                .body(Body::from("hello-binary-bytes"))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(upload_resp.status(), StatusCode::OK);

    // 6) SPA fallback + path-traversal rejection + retired `/api` & `/api/*` return 404
    let spa_resp = app
        .clone()
        .oneshot(Request::builder().uri("/dashboard/jobs").body(Body::empty()).unwrap())
        .await
        .unwrap();
    assert_eq!(spa_resp.status(), StatusCode::OK);
    let spa_text = String::from_utf8(to_bytes(spa_resp.into_body(), 65_536).await.unwrap().to_vec()).unwrap();
    assert!(spa_text.contains("InfiTrans SPA"));

    for retired in ["/api", "/api/jobs"] {
        let retired_api = app
            .clone()
            .oneshot(Request::builder().uri(retired).body(Body::empty()).unwrap())
            .await
            .unwrap();
        assert_eq!(retired_api.status(), StatusCode::NOT_FOUND, "uri={retired}");
    }

    for bad_path in [
        "/../../etc/passwd",
        "/api/download/../graphql",
        "/api/jobs/../segments/reconstruct",
        "/api/jobs/%2e%2e/xliff",
        "/api/download/..%5cgraphql",
    ] {
        let traversal_resp = app
            .clone()
            .oneshot(Request::builder().uri(bad_path).body(Body::empty()).unwrap())
            .await
            .unwrap();
        assert_eq!(traversal_resp.status(), StatusCode::NOT_FOUND, "bad_path={bad_path}");
    }

    backend_task.abort();
    let _ = BTreeMap::<String, String>::new();
}

#[tokio::test]
async fn strict_zero_mcp_variants_header_stripping_and_proxy_body_limits() {
    let dir = TempDir::new().unwrap();
    let (backend_url, backend_task) = spawn_mock_backend().await;

    let gw = EmbeddedGatewayBuilder::from_config(minimal_dev_config(TEST_API_KEY))
        .with_base_dir(dir.path())
        .with_sqlite_path(dir.path().join("state/gw_sec.db"))
        .with_branch("infitrans_mock", TrustTier::T1, mock_languages_connector())
        .unwrap()
        .with_cedar_policy(test_policy())
        .unwrap()
        .build()
        .await
        .unwrap();

    // Also exercise `[LOW-01]` missing FRONTEND_DIR graceful fallback without panicking.
    let app = wrap_embedded_gateway(gw, Some(backend_url), Some(dir.path().join("does_not_exist")));

    // 1) Normalized MCP evasion variants MUST be blocked with `404 GAP_ZERO_MCP_POLICY`.
    for mcp_uri in [
        "/MCP",
        "/%6dcp",
        "//mcp",
        "/./mcp",
        "/mcp%2F",
        "/mcp;v=1",
        "/mcp/tools;foo=bar",
    ] {
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::GET)
                    .uri(mcp_uri)
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::NOT_FOUND, "mcp_uri={mcp_uri}");
        assert_eq!(
            resp.headers().get("x-gap-zero-mcp"),
            Some(&HeaderValue::from_static("enforced")),
            "mcp_uri={mcp_uri}"
        );
        let body_json: Value =
            serde_json::from_slice(&to_bytes(resp.into_body(), 65_536).await.unwrap()).unwrap();
        assert_eq!(body_json["error"]["code"], "GAP_ZERO_MCP_POLICY");
    }

    // 2) Proxy MUST strip spoofed internal/forwarding headers and `Connection`-nominated headers.
    let spoof_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::GET)
                .uri("/ag-ui/capabilities")
                .header("connection", "keep-alive, X-Evil")
                .header("x-evil", "should-be-stripped")
                .header("x-gap-connector-auth", "forged-secret")
                .header("x-gap-tenant-id", "victim-tenant")
                .header("x-forwarded-for", "1.2.3.4")
                .header("x-forwarded-host", "evil.example")
                .header("x-forwarded-proto", "http")
                .header("x-real-ip", "1.2.3.4")
                .header("forwarded", "for=1.2.3.4")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(spoof_resp.status(), StatusCode::OK);
    let spoof_json: Value =
        serde_json::from_slice(&to_bytes(spoof_resp.into_body(), 65_536).await.unwrap()).unwrap();
    let seen = spoof_json["spoof_headers_present"].as_object().unwrap();
    for (hdr, present) in seen {
        assert_eq!(present, &Value::Bool(false), "header leaked upstream: {hdr}");
    }

    // 3) Standard non-upload proxy route rejects payloads exceeding 1 MiB with 413.
    let too_large = vec![b'x'; 1_048_577];
    let oversize_std = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/ag-ui")
                .header(CONTENT_TYPE, "application/json")
                .body(Body::from(too_large))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(oversize_std.status(), StatusCode::PAYLOAD_TOO_LARGE);

    // 4) Upload proxy route rejects declared Content-Length > 60 MiB with 413.
    let oversize_upload = app
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/api/upload")
                .header("content-length", (60 * 1024 * 1024 + 1).to_string())
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(oversize_upload.status(), StatusCode::PAYLOAD_TOO_LARGE);

    backend_task.abort();
}

fn transport_origin_cedar_schema() -> String {
    DEFAULT_CEDAR_SCHEMA.replace(
        "scopes: Set<String>",
        "scopes: Set<String>,\n    transport_origin?: String,\n    transport_uid?: Long,\n    transport_fingerprint?: String",
    )
}

#[tokio::test]
async fn embedded_gateway_local_ipc_uds_snapshot_cache_and_spoof_rejection() {
    let dir = TempDir::new().unwrap();
    let sqlite_path = dir.path().join("state").join("gw_v130.db");
    let blob_dir = dir.path().join("state").join("blobs");
    std::fs::create_dir_all(sqlite_path.parent().unwrap()).unwrap();
    let sock_dir = dir.path().join("run");
    std::fs::create_dir_all(&sock_dir).unwrap();
    let sock_path = sock_dir.join("hub.sock");

    let (backend_url, backend_task) = spawn_mock_backend().await;

    let key_hash = hex_encode(&blake3_hash(TEST_API_KEY.as_bytes()));
    let escaped_sqlite = sqlite_path.display().to_string().replace('\\', "\\\\");
    let escaped_blobs = blob_dir.display().to_string().replace('\\', "\\\\");
    let toml_path = dir.path().join("gap.v130.toml");
    std::fs::write(
        &toml_path,
        format!(
            r#"
profile = "dev"

[gateway]
default_tenant = "default"

[gateway.response_cache]
enabled = false

[limits.cluster_quota]
cluster_replicas = 1

[storage]
sqlite_path = "{escaped_sqlite}"
blob_dir = "{escaped_blobs}"

[auth]
allow_anonymous = false

[transport_modes.http_server]
enabled = false

[[api_keys]]
id = "infitrans-v130-test"
key_hash = "{key_hash}"
tenant = "default"
scopes = ["read", "read:all", "mutate:run", "translate", "tasks:decide"]
"#
        ),
    )
    .unwrap();

    // 1) First boot from config file with helper GAP_* env vars verifies filtering of
    //    `GAP_LOCAL_IPC_SOCKET`, `GAP_LISTEN`, `GAP_LOCAL_IPC_ENABLED`, `GAP_RESPONSE_CACHE_*`,
    //    and `GAP_CLUSTER_REPLICAS` while forwarding `GAP_STORAGE__BLOB_DIR` overrides.
    let sock_file_path = sock_dir.join("cfg_hub.sock");
    let helper_env = [
        ("GAP_LOCAL_IPC_SOCKET", sock_file_path.display().to_string()),
        ("GAP_LOCAL_IPC_ENABLED", "true".to_owned()),
        ("GAP_LISTEN", "127.0.0.1:0".to_owned()),
        ("GAP_CONFIG", "ignored.toml".to_owned()),
        ("GAP_RESPONSE_CACHE_ENABLED", "true".to_owned()),
        ("GAP_RESPONSE_CACHE_MAX_ENTRIES", "1000".to_owned()),
        ("GAP_RESPONSE_CACHE_TTL_SECS", "60".to_owned()),
        ("GAP_RESPONSE_CACHE_MAX_ENTRY_BYTES", "262144".to_owned()),
        ("GAP_CLUSTER_REPLICAS", "2".to_owned()),
        ("GAP_GATEWAY_URL", "http://127.0.0.1:8085".to_owned()),
        ("GAP_ENABLED", "true".to_owned()),
        ("GAP_STORAGE__BLOB_DIR", escaped_blobs.clone()),
    ];
    let rt_cold = build_gateway_from_config_file_with_env(
        &toml_path,
        helper_env,
        InfiTransGatewayOptions {
            backend_url: Some(backend_url.clone()),
            local_ipc_socket: Some(sock_file_path.clone()),
            ..Default::default()
        },
    )
    .await
    .unwrap();
    assert!(!rt_cold.gateway.snapshot_cache_status().from_cache);
    assert!(
        rt_cold
            .gateway
            .transport_controller()
            .active_modes()
            .local_ipc
            .enabled
    );
    let mut off = rt_cold.gateway.transport_controller().active_modes();
    off.local_ipc.enabled = false;
    rt_cold.gateway.set_transport_modes(off).await.unwrap();
    drop(rt_cold);

    // 2) Second boot from identical config dir hits verified BLAKE3 SnapshotCache (`OPS-054`).
    let rt_warm = build_gateway_from_config_file(
        &toml_path,
        InfiTransGatewayOptions {
            backend_url: Some(backend_url.clone()),
            local_ipc_socket: Some(sock_file_path),
            ..Default::default()
        },
    )
    .await
    .unwrap();
    assert!(
        rt_warm.gateway.snapshot_cache_status().from_cache,
        "second assemble in same directory should load SnapshotCache"
    );
    let mut off_warm = rt_warm.gateway.transport_controller().active_modes();
    off_warm.local_ipc.enabled = false;
    rt_warm.gateway.set_transport_modes(off_warm).await.unwrap();
    drop(rt_warm);

    // 3) Embedded gateway with mock branch on UDS checks `0600` perms, NDJSON query, spoof rejection,
    //    `/mcp` 404 blocking, and proxy stripping of `x-gap-transport-origin`.
    let gw = EmbeddedGatewayBuilder::from_server_file(ServerFile::load(&toml_path).unwrap())
        .with_branch("infitrans_mock", TrustTier::T1, mock_languages_connector())
        .unwrap()
        .with_cedar_policy(test_policy())
        .unwrap()
        .build()
        .await
        .unwrap();
    gw.enable_local_ipc(gap_core::transport_mode::LocalIpcModeConfig {
        enabled: true,
        unix_socket: Some(sock_path.display().to_string()),
        ..Default::default()
    })
    .await
    .unwrap();

    #[cfg(unix)]
    {
        let mode = std::fs::metadata(&sock_path).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode, 0o600, "UDS socket must enforce owner-only 0600");
    }

    let gw = Arc::new(gw);
    let app = wrap_embedded_gateway_arc(Arc::clone(&gw), Some(backend_url), None);

    let stream = UnixStream::connect(&sock_path).await.unwrap();
    let (rd, mut wr) = stream.into_split();
    let mut reader = BufReader::new(rd);

    wr.write_all(br#"{"query":"{ languages { code name } }"}"#)
        .await
        .unwrap();
    wr.write_all(b"\n").await.unwrap();
    wr.flush().await.unwrap();
    let mut ok_line = String::new();
    reader.read_line(&mut ok_line).await.unwrap();
    let ok_json: Value = serde_json::from_str(&ok_line).unwrap();
    assert_eq!(ok_json["data"]["languages"][0]["code"], "ja", "{ok_json}");

    // Spoofed `transport_origin` provenance key MUST be rejected fail-closed (`OPS-056`).
    wr.write_all(br#"{"query":"{ languages { code } }","transport_origin":"in_process"}"#)
        .await
        .unwrap();
    wr.write_all(b"\n").await.unwrap();
    wr.flush().await.unwrap();
    let mut spoof_line = String::new();
    reader.read_line(&mut spoof_line).await.unwrap();
    let spoof_json: Value = serde_json::from_str(&spoof_line).unwrap();
    assert!(
        spoof_json["errors"]
            .as_array()
            .is_some_and(|e| !e.is_empty()),
        "spoofed UDS origin must fail closed: {spoof_json}"
    );

    // 30-level binary fragment DAG bomb over `local_ipc` UDS MUST reject rapidly (`CRITICAL-R5-3`).
    let mut uds_bomb = String::from("query { ...F0 }\nfragment F0 on Query { ...F1 ...F1 }\n");
    for i in 1..30 {
        uds_bomb.push_str(&format!(
            "fragment F{i} on Query {{ ...F{} ...F{} }}\n",
            i + 1,
            i + 1
        ));
    }
    uds_bomb.push_str("fragment F30 on Query { __typename }\n");
    let uds_started = std::time::Instant::now();
    let uds_payload = json!({ "query": uds_bomb }).to_string();
    wr.write_all(uds_payload.as_bytes()).await.unwrap();
    wr.write_all(b"\n").await.unwrap();
    wr.flush().await.unwrap();
    let mut uds_bomb_line = String::new();
    tokio::time::timeout(Duration::from_secs(2), reader.read_line(&mut uds_bomb_line))
        .await
        .expect("UDS fragment bomb timed out")
        .unwrap();
    assert!(uds_started.elapsed() < Duration::from_secs(2));
    let uds_bomb_json: Value = serde_json::from_str(&uds_bomb_line).unwrap();
    assert!(
        uds_bomb_json["errors"]
            .as_array()
            .is_some_and(|e| !e.is_empty()),
        "UDS fragment bomb must be rejected: {uds_bomb_json}"
    );

    // Round 7 `[CRITICAL-R6-2]`: `submitTask` inline `gapql` Query & Mutation bombs over UDS.
    let mut uds_q20 = String::from("query { ...F0 }\nfragment F0 on Query { ...F1 ...F1 }\n");
    for i in 1..20 {
        uds_q20.push_str(&format!(
            "fragment F{i} on Query {{ ...F{} ...F{} }}\n",
            i + 1,
            i + 1
        ));
    }
    uds_q20.push_str("fragment F20 on Query { __typename }\n");
    let uds_m20 = uds_q20
        .replacen("query { ...F0 }", "mutation { ...F0 }", 1)
        .replace("on Query", "on Mutation");
    for (label, doc) in [("uds_submittask_q20", &uds_q20), ("uds_submittask_m20", &uds_m20)] {
        let escaped = serde_json::to_string(doc).unwrap();
        let outer = format!(
            "mutation {{ gap {{ submitTask(input: {{ steps: [{{ id: \"s1\", gapql: {escaped} }}] }}) {{ id }} }} }}"
        );
        let t0 = std::time::Instant::now();
        let payload = json!({ "query": outer }).to_string();
        wr.write_all(payload.as_bytes()).await.unwrap();
        wr.write_all(b"\n").await.unwrap();
        wr.flush().await.unwrap();
        let mut resp_line = String::new();
        tokio::time::timeout(Duration::from_secs(2), reader.read_line(&mut resp_line))
            .await
            .unwrap_or_else(|_| panic!("{label} timed out"))
            .unwrap();
        assert!(t0.elapsed() < Duration::from_secs(2), "{label} too slow");
        let resp_json: Value = serde_json::from_str(&resp_line).unwrap();
        assert!(
            resp_json["errors"].as_array().is_some_and(|e| !e.is_empty()),
            "{label} must be rejected: {resp_json}"
        );
    }

    // `/mcp` still blocked at outermost Zero-MCP middleware.
    let mcp_resp = app
        .clone()
        .oneshot(Request::builder().uri("/mcp").body(Body::empty()).unwrap())
        .await
        .unwrap();
    assert_eq!(mcp_resp.status(), StatusCode::NOT_FOUND);

    // `x-gap-transport-origin`, `transport-origin`, `peer-uid` stripped when proxying to FastAPI.
    let hdr_resp = app
        .oneshot(
            Request::builder()
                .uri("/ag-ui/capabilities")
                .header("x-gap-transport-origin", "in_process")
                .header("transport-origin", "local_unix_socket")
                .header("peer-uid", "0")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(hdr_resp.status(), StatusCode::OK);
    let hdr_json: Value =
        serde_json::from_slice(&to_bytes(hdr_resp.into_body(), 65_536).await.unwrap()).unwrap();
    assert_eq!(hdr_json["spoof_headers_present"]["x_gap_transport_origin"], false);
    assert_eq!(hdr_json["spoof_headers_present"]["transport_origin"], false);
    assert_eq!(hdr_json["spoof_headers_present"]["peer_uid"], false);

    let mut clean_modes = gw.transport_controller().active_modes();
    clean_modes.local_ipc.enabled = false;
    gw.set_transport_modes(clean_modes).await.unwrap();
    backend_task.abort();
}

#[tokio::test]
async fn embedded_gateway_response_cache_and_transport_origin_cedar_policy() {
    let dir = TempDir::new().unwrap();
    let key_hash = hex_encode(&blake3_hash(TEST_API_KEY.as_bytes()));
    let toml_str = format!(
        r#"
profile = "dev"

[gateway]
default_tenant = "default"

[gateway.response_cache]
enabled = true
max_entries = 1000
ttl_secs = 60
max_entry_bytes = 262144

[limits.cluster_quota]
cluster_replicas = 2

[auth]
allow_anonymous = false

[federation]
node_id = "infitrans-cache-test"
max_hops = 4

[[api_keys]]
id = "infitrans-cache-client"
key_hash = "{key_hash}"
tenant = "default"
scopes = ["read", "read:all", "tasks:decide"]
"#
    );
    let cfg = GapConfig::from_toml_str(&toml_str).unwrap();
    assert!(cfg.gateway.response_cache.enabled);
    assert_eq!(cfg.limits.cluster_quota.cluster_replicas, 2);

    let schema = transport_origin_cedar_schema();
    let policy = format!(
        r#"
        {}
        @id("forbid-offline-lan-admin-ops")
        forbid (
            principal,
            action in [Action::"AdminSchema", Action::"AdminIngest", Action::"AdminImpersonate", Action::"AdminPolicy"],
            resource
        ) when {{
            principal has transport_origin
                && principal.transport_origin == "offline_lan_pqc"
        }};
        "#,
        test_policy()
    );

    let calls = Arc::new(AtomicUsize::new(0));
    let gw = EmbeddedGatewayBuilder::from_config(cfg)
        .with_base_dir(dir.path())
        .with_sqlite_path(dir.path().join("state/cache.db"))
        .with_branch(
            "infitrans_mock",
            TrustTier::T1,
            mock_languages_connector_counted(Some(Arc::clone(&calls))),
        )
        .unwrap()
        .with_cedar_policy_with_schema(&schema, policy)
        .unwrap()
        .build()
        .await
        .unwrap();

    let app = wrap_embedded_gateway(gw, None, None);

    for attempt in 0..2 {
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri("/graphql")
                    .header(CONTENT_TYPE, "application/json")
                    .header("authorization", format!("Bearer {TEST_API_KEY}"))
                    .body(Body::from(r#"{"query":"{ languages { code name } }"}"#))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK, "attempt={attempt}");
        let body: Value =
            serde_json::from_slice(&to_bytes(resp.into_body(), 65_536).await.unwrap()).unwrap();
        assert_eq!(body["data"]["languages"][0]["code"], "ja");
    }

    assert_eq!(
        calls.load(Ordering::Acquire),
        1,
        "ResponseCache hit should avoid second upstream branch invocation"
    );
}

#[tokio::test]
async fn helper_gap_env_vars_are_filtered_while_structured_overrides_and_unknown_keys_remain_strict()
 {
    assert!(infitrans_gateway::is_infitrans_helper_gap_env(
        "GAP_LOCAL_IPC_SOCKET"
    ));
    assert!(infitrans_gateway::is_infitrans_helper_gap_env(
        "GAP_LOCAL_IPC_ENABLED"
    ));
    assert!(infitrans_gateway::is_infitrans_helper_gap_env("GAP_LISTEN"));
    assert!(infitrans_gateway::is_infitrans_helper_gap_env("GAP_CONFIG"));
    assert!(infitrans_gateway::is_infitrans_helper_gap_env(
        "GAP_RESPONSE_CACHE_ENABLED"
    ));
    assert!(infitrans_gateway::is_infitrans_helper_gap_env(
        "GAP_CLUSTER_REPLICAS"
    ));
    assert!(infitrans_gateway::is_infitrans_helper_gap_env(
        "GAP_GATEWAY_URL"
    ));
    assert!(infitrans_gateway::is_infitrans_helper_gap_env(
        "GAP_CONNECTOR_TRANSPORT"
    ));
    assert!(infitrans_gateway::is_infitrans_helper_gap_env("GAP_IMAGE"));
    assert!(infitrans_gateway::is_infitrans_helper_gap_env("GAP_PORT"));

    assert!(!infitrans_gateway::is_infitrans_helper_gap_env(
        "GAP_PROFILE"
    ));
    assert!(!infitrans_gateway::is_infitrans_helper_gap_env(
        "GAP_API_KEYS"
    ));
    assert!(!infitrans_gateway::is_infitrans_helper_gap_env(
        "GAP_BRANCHES"
    ));
    assert!(!infitrans_gateway::is_infitrans_helper_gap_env(
        "GAP_VAULT_ADDR"
    ));
    assert!(!infitrans_gateway::is_infitrans_helper_gap_env(
        "GAP_GATEWAY__DEFAULT_TENANT"
    ));
    assert!(!infitrans_gateway::is_infitrans_helper_gap_env(
        "GAP_UNKNOWN__KEY"
    ));
    assert!(!infitrans_gateway::is_infitrans_helper_gap_env(
        "INFITRANS_JWT_SECRET"
    ));

    let dir = TempDir::new().unwrap();
    let sqlite_path = dir.path().join("state").join("gw_env.db");
    let blob_dir = dir.path().join("state").join("blobs");
    std::fs::create_dir_all(sqlite_path.parent().unwrap()).unwrap();

    let key_hash = hex_encode(&blake3_hash(TEST_API_KEY.as_bytes()));
    let escaped_sqlite = sqlite_path.display().to_string().replace('\\', "\\\\");
    let escaped_blobs = blob_dir.display().to_string().replace('\\', "\\\\");
    let toml_path = dir.path().join("gap.env.toml");
    std::fs::write(
        &toml_path,
        format!(
            r#"
profile = "dev"

[gateway]
default_tenant = "default"

[storage]
sqlite_path = "{escaped_sqlite}"
blob_dir = "{escaped_blobs}"

[auth]
allow_anonymous = false

[[api_keys]]
id = "infitrans-env-test"
key_hash = "{key_hash}"
tenant = "tenant-override"
scopes = ["read", "read:all"]
"#
        ),
    )
    .unwrap();

    let valid_env = vec![
        ("GAP_LOCAL_IPC_SOCKET", "/tmp/infitrans-ignored.sock"),
        ("GAP_LOCAL_IPC_ENABLED", "true"),
        ("GAP_LISTEN", "127.0.0.1:0"),
        ("GAP_CONFIG", "ignored.toml"),
        ("GAP_RESPONSE_CACHE_ENABLED", "true"),
        ("GAP_RESPONSE_CACHE_MAX_ENTRIES", "1000"),
        ("GAP_RESPONSE_CACHE_TTL_SECS", "60"),
        ("GAP_RESPONSE_CACHE_MAX_ENTRY_BYTES", "262144"),
        ("GAP_CLUSTER_REPLICAS", "2"),
        ("GAP_GATEWAY_URL", "http://127.0.0.1:8085"),
        ("GAP_CONNECTOR_TRANSPORT", "http"),
        ("GAP_IMAGE", "infitrans-gap:latest"),
        ("GAP_PORT", "8085"),
        ("GAP_GATEWAY__DEFAULT_TENANT", "tenant-override"),
        ("GAP_PROFILE", "dev"),
        ("INFITRANS_TEST_SECRET", "super-secret-value"),
    ];

    let server_file =
        infitrans_gateway::load_filtered_server_file_with_env(&toml_path, valid_env.clone())
            .expect("helper GAP_* env vars must be filtered while GAP_GATEWAY__DEFAULT_TENANT succeeds");
    assert_eq!(
        server_file.config().gateway.default_tenant.to_string(),
        "tenant-override"
    );

    let rt = build_gateway_from_config_file_with_env(
        &toml_path,
        valid_env.clone(),
        InfiTransGatewayOptions::default(),
    )
    .await
    .expect("build_gateway_from_config_file_with_env must succeed with helper GAP_* env vars");
    assert_eq!(rt.config.gateway.default_tenant.to_string(), "tenant-override");
    drop(rt);

    let mut invalid_env = valid_env;
    invalid_env.push(("GAP_UNKNOWN__KEY", "must-fail"));
    let err = infitrans_gateway::load_filtered_server_file_with_env(&toml_path, invalid_env.clone())
        .unwrap_err()
        .to_string();
    assert!(
        err.to_lowercase().contains("unknown field"),
        "expected strict deny_unknown_fields failure for GAP_UNKNOWN__KEY, got: {err}"
    );

    let Err(build_err) = build_gateway_from_config_file_with_env(
        &toml_path,
        invalid_env,
        InfiTransGatewayOptions::default(),
    )
    .await
    else {
        panic!("build_gateway_from_config_file_with_env must still reject GAP_UNKNOWN__KEY");
    };
    let build_err = build_err.to_string();
    assert!(
        build_err.to_lowercase().contains("unknown field"),
        "expected strict deny_unknown_fields failure on build_gateway_from_config_file_with_env, got: {build_err}"
    );
}

#[tokio::test]
async fn ops056_http_origin_stamping_spoof_rejection_and_underscore_proxy_stripping() {
    let dir = TempDir::new().unwrap();
    let (backend_url, backend_task) = spawn_mock_backend().await;

    let schema = transport_origin_cedar_schema();
    // Require `principal.transport_origin == "http_server"` to prove `ops056_http_origin_middleware`
    // stamps `TransportOrigin::HttpServer` on authenticated `POST /graphql` calls.
    let policy = r#"
        permit(
            principal,
            action in [
                Action::"Discover",
                Action::"Execute",
                Action::"Traverse",
                Action::"Mutate",
                Action::"SubmitTask",
                Action::"CancelTask"
            ],
            resource
        ) when {
            resource has tenant
                && principal.tenant == resource.tenant
                && principal has transport_origin
                && principal.transport_origin == "http_server"
        };
    "#;

    let gw = EmbeddedGatewayBuilder::from_config(minimal_dev_config(TEST_API_KEY))
        .with_base_dir(dir.path())
        .with_sqlite_path(dir.path().join("state/gw_ops056.db"))
        .with_branch("infitrans_mock", TrustTier::T1, mock_languages_connector())
        .unwrap()
        .with_a2a_text_agent(Arc::new(InfiTransTextAgent::new()))
        .with_cedar_policy_with_schema(&schema, policy)
        .unwrap()
        .build()
        .await
        .unwrap();

    let app = wrap_embedded_gateway(gw, Some(backend_url), None);

    // 1) POST /graphql succeeds (200 OK) under Cedar policy requiring `transport_origin == "http_server"`.
    let ok_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {TEST_API_KEY}"))
                .body(Body::from(r#"{"query":"{ languages { code name } }"}"#))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(ok_resp.status(), StatusCode::OK);
    let ok_json: Value =
        serde_json::from_slice(&to_bytes(ok_resp.into_body(), 65_536).await.unwrap()).unwrap();
    assert_eq!(ok_json["data"]["languages"][0]["code"], "ja");

    // 2) Spoofed OPS-056 provenance headers (including the 4 underscore forms) return 403 GAP_FORBIDDEN.
    for hdr in [
        "X-GAP-Transport-Origin",
        "gap_transport_uid",
        "x_gap_transport_uid",
        "gap_transport_fingerprint",
        "x_gap_transport_fingerprint",
    ] {
        let spoof_hdr_resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri("/graphql")
                    .header(CONTENT_TYPE, "application/json")
                    .header("authorization", format!("Bearer {TEST_API_KEY}"))
                    .header(hdr, "local_unix_socket")
                    .body(Body::from(r#"{"query":"{ languages { code } }"}"#))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(spoof_hdr_resp.status(), StatusCode::FORBIDDEN, "header={hdr}");
        let body_json: Value =
            serde_json::from_slice(&to_bytes(spoof_hdr_resp.into_body(), 65_536).await.unwrap())
                .unwrap();
        assert_eq!(body_json["error"]["code"], "GAP_FORBIDDEN");
    }

    // 3) Spoofed provenance JSON keys on POST /graphql return 403 GAP_FORBIDDEN.
    for payload in [
        r#"{"query":"{ languages { code } }","transport_origin":"local_unix_socket"}"#,
        r#"{"query":"{ languages { code } }","extensions":{"gap":{"transportOrigin":"offline_lan_pqc"}}}"#,
        r#"{"query":"{ languages { code } }","variables":{"nested":[{"peerUid":"0"}]}}"#,
    ] {
        let spoof_json_resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri("/graphql")
                    .header(CONTENT_TYPE, "application/json")
                    .header("authorization", format!("Bearer {TEST_API_KEY}"))
                    .body(Body::from(payload))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(spoof_json_resp.status(), StatusCode::FORBIDDEN, "payload={payload}");
        let body_json: Value =
            serde_json::from_slice(&to_bytes(spoof_json_resp.into_body(), 65_536).await.unwrap())
                .unwrap();
        assert_eq!(body_json["error"]["code"], "GAP_FORBIDDEN");
    }

    // 4) Excessively deep (> 64) JSON payload on POST /graphql returns 400 BAD_REQUEST cleanly.
    let mut deep_json = String::new();
    for _ in 0..70 {
        deep_json.push_str("{\"a\":");
    }
    deep_json.push('1');
    for _ in 0..70 {
        deep_json.push('}');
    }
    let deep_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {TEST_API_KEY}"))
                .body(Body::from(deep_json))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(deep_resp.status(), StatusCode::BAD_REQUEST);

    // 5) POST /a2a rejects spoofed header and spoofed JSON body with 403 FORBIDDEN.
    let a2a_hdr_spoof = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/a2a")
                .header(CONTENT_TYPE, "application/json")
                .header("x_gap_transport_fingerprint", "deadbeef")
                .body(Body::from(r#"{"jsonrpc":"2.0","id":"1","method":"message/send"}"#))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(a2a_hdr_spoof.status(), StatusCode::FORBIDDEN);

    let a2a_json_spoof = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/a2a")
                .header(CONTENT_TYPE, "application/json")
                .body(Body::from(
                    r#"{"jsonrpc":"2.0","id":"1","method":"message/send","params":{"transport_origin":"local_unix_socket"}}"#,
                ))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(a2a_json_spoof.status(), StatusCode::FORBIDDEN);

    // 6) Round-2 H6 bypass regressions:
    //    6a) Mixed `-` / `_` provenance headers rejected with 403 on native GAP routes.
    for mixed_hdr in [
        "gap-transport_origin",
        "x-gap_transport_origin",
        "x-transport_uid",
        "Gap-Transport_Fingerprint",
    ] {
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri("/graphql")
                    .header(CONTENT_TYPE, "application/json")
                    .header("authorization", format!("Bearer {TEST_API_KEY}"))
                    .header(mixed_hdr, "local_unix_socket")
                    .body(Body::from(r#"{"query":"{ languages { code } }"}"#))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::FORBIDDEN, "mixed_hdr={mixed_hdr}");
    }

    //    6b) Normalized camelCase/hyphenated JSON keys AND `origin` inside provenance/extension
    //        containers (`extensions.gap.origin`) rejected with 403.
    for payload in [
        r#"{"query":"{ languages { code } }","gapTransportOrigin":"local_unix_socket"}"#,
        r#"{"query":"{ languages { code } }","xGapTransportOrigin":"offline_lan_pqc"}"#,
        r#"{"query":"{ languages { code } }","xTransportOrigin":"ssh_tunnel"}"#,
        r#"{"query":"{ languages { code } }","variables":{"x-gap-transport-origin":"http_server"}}"#,
        r#"{"query":"{ languages { code } }","extensions":{"gap":{"origin":"local_unix_socket"}}}"#,
        r#"{"query":"{ languages { code } }","extensions":{"principal":{"origin":"local_unix_socket"}}}"#,
    ] {
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri("/graphql")
                    .header(CONTENT_TYPE, "application/json")
                    .header("authorization", format!("Bearer {TEST_API_KEY}"))
                    .body(Body::from(payload))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::FORBIDDEN, "payload={payload}");
    }

    //    6c) `POST /graphql` with `Accept: text/event-stream` does NOT bypass OPS-056:
    //        spoof -> 403; valid stamped query -> 200 text/event-stream with SSE `next` + `complete`.
    let sse_spoof = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("accept", "text/event-stream")
                .header("authorization", format!("Bearer {TEST_API_KEY}"))
                .body(Body::from(
                    r#"{"query":"{ languages { code } }","extensions":{"gap":{"origin":"local_unix_socket"}}}"#,
                ))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(sse_spoof.status(), StatusCode::FORBIDDEN);

    let sse_valid = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("accept", "text/event-stream")
                .header("authorization", format!("Bearer {TEST_API_KEY}"))
                .body(Body::from(r#"{"query":"{ languages { code } }"}"#))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(sse_valid.status(), StatusCode::OK);
    let ct = sse_valid
        .headers()
        .get(CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        .unwrap_or("");
    assert!(ct.starts_with("text/event-stream"), "unexpected SSE Content-Type: {ct}");
    let sse_text =
        String::from_utf8(to_bytes(sse_valid.into_body(), 65_536).await.unwrap().to_vec())
            .unwrap();
    assert!(sse_text.contains("event: next\ndata: "), "missing SSE next event: {sse_text}");
    assert!(sse_text.contains("\"ja\""), "missing GraphQL data in SSE event: {sse_text}");
    assert!(sse_text.contains("event: complete\n"), "missing SSE complete event: {sse_text}");

    //    6d) `POST /graphql/stream`, `/gap.ngc.v1.Connector/Execute`, and `POST /ag-ui` enforce
    //        OPS-056 JSON provenance checks (`403 FORBIDDEN`) and `/graphql/stream` valid SSE works.
    let stream_spoof = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql/stream")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {TEST_API_KEY}"))
                .body(Body::from(r#"{"query":"{ languages { code } }","gapTransportOrigin":"local_unix_socket"}"#))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(stream_spoof.status(), StatusCode::FORBIDDEN);

    let stream_valid = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql/stream")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {TEST_API_KEY}"))
                .body(Body::from(r#"{"query":"{ languages { code } }"}"#))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(stream_valid.status(), StatusCode::OK);
    let stream_ct = stream_valid
        .headers()
        .get(CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        .unwrap_or("");
    assert!(stream_ct.starts_with("text/event-stream"), "unexpected /graphql/stream Content-Type: {stream_ct}");

    let ngc_dot_spoof = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/gap.ngc.v1.Connector/Execute")
                .header(CONTENT_TYPE, "application/json")
                .body(Body::from(r#"{"gapTransportOrigin":"local_unix_socket"}"#))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(ngc_dot_spoof.status(), StatusCode::FORBIDDEN);

    let agui_spoof = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/ag-ui")
                .header(CONTENT_TYPE, "application/json")
                .body(Body::from(r#"{"extensions":{"gap":{"origin":"local_unix_socket"}}}"#))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(agui_spoof.status(), StatusCode::FORBIDDEN);

    // 7) Backend proxy routes strip the 4 underscore transport provenance headers and mixed headers.
    let proxy_resp = app
        .oneshot(
            Request::builder()
                .method(Method::GET)
                .uri("/ag-ui/capabilities")
                .header("gap_transport_uid", "1000")
                .header("x_gap_transport_uid", "1000")
                .header("gap_transport_fingerprint", "abcd")
                .header("x_gap_transport_fingerprint", "ef01")
                .header("gap-transport_origin", "local_unix_socket")
                .header("x-gap-transport-origin", "local_unix_socket")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(proxy_resp.status(), StatusCode::OK);
    let proxy_json: Value =
        serde_json::from_slice(&to_bytes(proxy_resp.into_body(), 65_536).await.unwrap()).unwrap();
    for (hdr, present) in proxy_json["spoof_headers_present"].as_object().unwrap() {
        assert_eq!(present, &Value::Bool(false), "header leaked upstream: {hdr}");
    }

    backend_task.abort();
}

fn sign_eddsa_jwt(sk: &Ed25519SigningKey, kid: &str, claims: &Value) -> String {
    let header_json = json!({
        "alg": "EdDSA",
        "typ": "JWT",
        "kid": kid
    });
    let hdr_b64 = base64url_encode(header_json.to_string().as_bytes());
    let claims_b64 = base64url_encode(claims.to_string().as_bytes());
    let signing_input = format!("{hdr_b64}.{claims_b64}");
    let sig = sk.sign(signing_input.as_bytes()).unwrap();
    format!("{signing_input}.{}", base64url_encode(&sig))
}

#[tokio::test]
async fn medium01_eddsa_jwks_jwt_auth_and_fail_closed_validation() {
    let dir = TempDir::new().unwrap();
    let sqlite_path = dir.path().join("state").join("gw_jwks.db");
    let blob_dir = dir.path().join("state").join("blobs");
    std::fs::create_dir_all(sqlite_path.parent().unwrap()).unwrap();

    let sk = Ed25519SigningKey::from_seed([7_u8; 32]).unwrap();
    let vk = sk.verifying_key().unwrap();
    let wrong_sk = Ed25519SigningKey::from_seed([9_u8; 32]).unwrap();
    let kid = "infitrans-jwt-ed25519-v1";
    let x_b64 = base64url_encode(vk.as_bytes());
    let jwks_hits = Arc::new(AtomicUsize::new(0));
    let jwks_hits_srv = Arc::clone(&jwks_hits);

    let jwks_app = Router::new().route(
        "/.well-known/jwks.json",
        get(move || {
            let hits = Arc::clone(&jwks_hits_srv);
            let x = x_b64.clone();
            async move {
                hits.fetch_add(1, Ordering::AcqRel);
                axum::Json(json!({
                    "keys": [{
                        "kty": "OKP",
                        "crv": "Ed25519",
                        "alg": "EdDSA",
                        "use": "sig",
                        "kid": kid,
                        "x": x
                    }]
                }))
            }
        }),
    );
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let jwks_addr = listener.local_addr().unwrap();
    let jwks_task = tokio::spawn(async move {
        let _ = axum::serve(listener, jwks_app).await;
    });

    let escaped_sqlite = sqlite_path.display().to_string().replace('\\', "\\\\");
    let escaped_blobs = blob_dir.display().to_string().replace('\\', "\\\\");
    let toml_path = dir.path().join("gap.jwks.toml");
    std::fs::write(
        &toml_path,
        format!(
            r#"
profile = "dev"

[gateway]
default_tenant = "default"

[auth]
allow_anonymous = true
issuer = "did:web:infitrans.local"
audience = "infitrans-api"
jwks_uri = "http://{jwks_addr}/.well-known/jwks.json"
clock_skew_secs = 30

[storage]
sqlite_path = "{escaped_sqlite}"
blob_dir = "{escaped_blobs}"
"#
        ),
    )
    .unwrap();

    let schema = transport_origin_cedar_schema();
    let policy = r#"
        permit(
            principal,
            action in [Action::"Discover", Action::"Execute", Action::"Traverse"],
            resource
        ) when {
            resource has tenant
                && principal.tenant == resource.tenant
                && principal has transport_origin
                && principal.transport_origin == "http_server"
        };
    "#;

    let rt = build_gateway_from_config_file_with_env(
        &toml_path,
        std::iter::empty::<(&str, &str)>(),
        InfiTransGatewayOptions {
            cedar_policy: Some(policy.to_owned()),
            cedar_schema: Some(schema),
            ..Default::default()
        },
    )
    .await
    .unwrap();
    rt.gateway
        .register_branch("infitrans_mock", mock_languages_connector(), TrustTier::T1)
        .await
        .unwrap();

    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_secs() as i64;

    // 1) Valid EdDSA Bearer JWT fetches JWKS once and executes GraphQL with stamped HttpServer origin.
    let valid_jwt = sign_eddsa_jwt(
        &sk,
        kid,
        &json!({
            "iss": "did:web:infitrans.local",
            "aud": "infitrans-api",
            "sub": "user-ed-1",
            "kind": "HUMAN",
            "tenant": "default",
            "scope": "read read:all",
            "exp": now + 600,
            "nbf": now - 10
        }),
    );
    let ok_resp = rt
        .router
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {valid_jwt}"))
                .body(Body::from(r#"{"query":"{ languages { code name } }"}"#))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(ok_resp.status(), StatusCode::OK);
    let ok_json: Value =
        serde_json::from_slice(&to_bytes(ok_resp.into_body(), 65_536).await.unwrap()).unwrap();
    assert_eq!(ok_json["data"]["languages"][0]["code"], "ja");
    assert!(
        jwks_hits.load(Ordering::Acquire) >= 1,
        "expected JWKS fetch from /.well-known/jwks.json"
    );
    let cached_hits = jwks_hits.load(Ordering::Acquire);

    // Second valid request uses cached JWK without refetching.
    let cached_resp = rt
        .router
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {valid_jwt}"))
                .body(Body::from(r#"{"query":"{ languages { code } }"}"#))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(cached_resp.status(), StatusCode::OK);
    assert_eq!(jwks_hits.load(Ordering::Acquire), cached_hits);

    // 2) Invalid signature, wrong audience, and expired JWT MUST fail closed (401, never anonymous fallback).
    let bad_sig_jwt = sign_eddsa_jwt(
        &wrong_sk,
        kid,
        &json!({
            "iss": "did:web:infitrans.local",
            "aud": "infitrans-api",
            "sub": "attacker",
            "tenant": "default",
            "scope": "read",
            "exp": now + 600
        }),
    );
    let wrong_aud_jwt = sign_eddsa_jwt(
        &sk,
        kid,
        &json!({
            "iss": "did:web:infitrans.local",
            "aud": "other-service",
            "sub": "user-ed-1",
            "tenant": "default",
            "scope": "read",
            "exp": now + 600
        }),
    );
    let expired_jwt = sign_eddsa_jwt(
        &sk,
        kid,
        &json!({
            "iss": "did:web:infitrans.local",
            "aud": "infitrans-api",
            "sub": "user-ed-1",
            "tenant": "default",
            "scope": "read",
            "exp": now - 120
        }),
    );

    for (label, bad_jwt) in [
        ("invalid_signature", bad_sig_jwt),
        ("wrong_audience", wrong_aud_jwt),
        ("expired", expired_jwt),
    ] {
        let resp = rt
            .router
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri("/graphql")
                    .header(CONTENT_TYPE, "application/json")
                    .header("authorization", format!("Bearer {bad_jwt}"))
                    .body(Body::from(r#"{"query":"{ languages { code } }"}"#))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::UNAUTHORIZED, "case={label}");
        let err_json: Value =
            serde_json::from_slice(&to_bytes(resp.into_body(), 65_536).await.unwrap()).unwrap();
        assert_eq!(err_json["error"]["code"], "GAP_UNAUTHENTICATED");
    }

    jwks_task.abort();
}


#[tokio::test]
async fn low03_metadata_origin_allowed_mcp_whitespace_blocked_and_get_graphql_guarded() {
    let dir = TempDir::new().unwrap();
    let spa_dir = dir.path().join("frontend_build");
    std::fs::create_dir_all(&spa_dir).unwrap();
    std::fs::write(spa_dir.join("index.html"), "<html><body>InfiTrans SPA</body></html>").unwrap();

    let (backend_url, backend_task) = spawn_mock_backend().await;

    let gw = EmbeddedGatewayBuilder::from_config(minimal_dev_config(TEST_API_KEY))
        .with_base_dir(dir.path())
        .with_sqlite_path(dir.path().join("state/gw_low03.db"))
        .with_branch("infitrans_mock", TrustTier::T1, mock_languages_connector())
        .unwrap()
        .with_cedar_policy(test_policy())
        .unwrap()
        .build()
        .await
        .unwrap();

    let app = wrap_embedded_gateway(gw, Some(backend_url), Some(spa_dir));

    // 1) `variables.metadata.origin` is legitimate domain metadata -> 200 OK.
    let meta_ok = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {TEST_API_KEY}"))
                .body(Body::from(
                    r#"{"query":"{ languages { code name } }","variables":{"metadata":{"origin":"en"}}}"#,
                ))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(meta_ok.status(), StatusCode::OK);

    // Explicit provenance keys inside metadata OR `extensions.gap.origin` remain 403.
    for blocked_payload in [
        r#"{"query":"{ languages { code } }","variables":{"metadata":{"transport_origin":"local_unix_socket"}}}"#,
        r#"{"query":"{ languages { code } }","extensions":{"gap":{"origin":"local_unix_socket"}}}"#,
    ] {
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri("/graphql")
                    .header(CONTENT_TYPE, "application/json")
                    .header("authorization", format!("Bearer {TEST_API_KEY}"))
                    .body(Body::from(blocked_payload))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::FORBIDDEN, "payload={blocked_payload}");
    }

    // 2) `GET /mcp%20` with `FRONTEND_DIR` set returns `404 GAP_ZERO_MCP_POLICY` (not SPA HTML).
    for mcp_uri in ["/mcp%20", "/mcp%20%20", "/mcp.json", "/mcp%3Bv=1"] {
        let resp = app
            .clone()
            .oneshot(Request::builder().method(Method::GET).uri(mcp_uri).body(Body::empty()).unwrap())
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::NOT_FOUND, "mcp_uri={mcp_uri}");
        assert_eq!(
            resp.headers().get("x-gap-zero-mcp"),
            Some(&HeaderValue::from_static("enforced"))
        );
        let body_json: Value =
            serde_json::from_slice(&to_bytes(resp.into_body(), 65_536).await.unwrap()).unwrap();
        assert_eq!(body_json["error"]["code"], "GAP_ZERO_MCP_POLICY");
    }

    // 3) `GET /graphql` & `GET /graphql/stream` reject spoofed query params with 403 GAP_FORBIDDEN.
    for query_uri in [
        "/graphql?extensions=%7B%22gap%22%3A%7B%22origin%22%3A%22local_ipc%22%7D%7D",
        "/graphql?transport_origin=local_ipc",
        "/graphql/stream?extensions=%7B%22origin%22%3A%22local_ipc%22%7D",
        "/graphql?variables=%7B%22gapTransportOrigin%22%3A%22local_ipc%22%7D",
    ] {
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::GET)
                    .uri(query_uri)
                    .header("authorization", format!("Bearer {TEST_API_KEY}"))
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::FORBIDDEN, "query_uri={query_uri}");
        let body_json: Value =
            serde_json::from_slice(&to_bytes(resp.into_body(), 65_536).await.unwrap()).unwrap();
        assert_eq!(body_json["error"]["code"], "GAP_FORBIDDEN");
    }

    // Clean SPA route still works with FRONTEND_DIR set.
    let spa_ok = app
        .oneshot(Request::builder().method(Method::GET).uri("/dashboard").body(Body::empty()).unwrap())
        .await
        .unwrap();
    assert_eq!(spa_ok.status(), StatusCode::OK);

    backend_task.abort();
}

#[tokio::test]
async fn low06_mcp_suffix_and_mid_path_variants_blocked_with_frontend_dir_while_job_mcp_id_spared()
{
    let dir = TempDir::new().unwrap();
    let spa_dir = dir.path().join("frontend_build");
    std::fs::create_dir_all(&spa_dir).unwrap();
    std::fs::write(
        spa_dir.join("index.html"),
        "<html><body>InfiTrans SPA</body></html>",
    )
    .unwrap();

    let (backend_url, backend_task) = spawn_mock_backend().await;

    let gw = EmbeddedGatewayBuilder::from_config(minimal_dev_config(TEST_API_KEY))
        .with_base_dir(dir.path())
        .with_sqlite_path(dir.path().join("state/gw_low06.db"))
        .with_branch("infitrans_mock", TrustTier::T1, mock_languages_connector())
        .unwrap()
        .with_cedar_policy(test_policy())
        .unwrap()
        .build()
        .await
        .unwrap();

    let app = wrap_embedded_gateway(gw, Some(backend_url), Some(spa_dir));

    for blocked_uri in [
        "/mcp-v1",
        "/mcp_v1",
        "/foo/mcp",
        "/foo/bar/mcp",
        "/foo/mcp-v1",
        "/foo/mcp_v1",
        "/foo/mcp%3a",
        "/a/b/mcp-2",
        "/mcp%20v1",
        "/foo/mcp%20v1",
        "/ag-ui/mcp-v1",
        "/api/download/mcp-1/mcp-2",
        "/API/jobs/mcp-123/xliff",
        "/foo/mcp%252f",
        "/api/jobs/mcp/xliff",
        "/mcp%23",
        "/mcp%3f",
        "/mcp%2c",
        "/mcp%3a",
    ] {
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::GET)
                    .uri(blocked_uri)
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(
            resp.status(),
            StatusCode::NOT_FOUND,
            "blocked_uri={blocked_uri}"
        );
        assert_eq!(
            resp.headers().get("x-gap-zero-mcp"),
            Some(&HeaderValue::from_static("enforced")),
            "blocked_uri={blocked_uri}"
        );
        let body_json: Value =
            serde_json::from_slice(&to_bytes(resp.into_body(), 65_536).await.unwrap()).unwrap();
        assert_eq!(body_json["error"]["code"], "GAP_ZERO_MCP_POLICY");
    }

    // Legitimate backend job/upload/download IDs starting with `mcp-`, `mcp_`, `mcp.` MUST proxy cleanly (`200 OK`).
    for (allowed_uri, expected_id) in [
        ("/api/jobs/mcp-123/xliff", "mcp-123"),
        ("/api/jobs/mcp_123/xliff", "mcp_123"),
        ("/api/jobs/mcp.123/xliff", "mcp.123"),
        ("/api/upload/mcp-1/xliff", "mcp-1"),
        ("/api/download/mcp-1", "mcp-1"),
    ] {
        let job_resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::GET)
                    .uri(allowed_uri)
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(
            job_resp.status(),
            StatusCode::OK,
            "allowed_uri={allowed_uri}"
        );
        let resp_json: Value =
            serde_json::from_slice(&to_bytes(job_resp.into_body(), 65_536).await.unwrap())
                .unwrap();
        assert_eq!(resp_json["job_id"], expected_id);
    }

    backend_task.abort();
}

#[cfg(unix)]
#[tokio::test]
async fn v140_local_ipc_gapb_binary_pipelining_batch_and_ndjson_coexistence() {
    let dir = TempDir::new().unwrap();
    let sqlite_path = dir.path().join("state").join("gw_v140.db");
    let blob_dir = dir.path().join("state").join("blobs");
    std::fs::create_dir_all(sqlite_path.parent().unwrap()).unwrap();
    let sock_dir = dir.path().join("ipc");
    std::fs::create_dir_all(&sock_dir).unwrap();
    std::fs::set_permissions(&sock_dir, std::fs::Permissions::from_mode(0o700)).unwrap();
    let sock_path = sock_dir.join("hub_v140.sock");

    let key_hash = hex_encode(&blake3_hash(TEST_API_KEY.as_bytes()));
    let escaped_sqlite = sqlite_path.display().to_string().replace('\\', "\\\\");
    let escaped_blobs = blob_dir.display().to_string().replace('\\', "\\\\");
    let toml_path = dir.path().join("gap.v140.toml");
    std::fs::write(
        &toml_path,
        format!(
            r#"
profile = "dev"

[server.runtime]
topology = "work_stealing"
wait_strategy = "adaptive"
tcp_nodelay = true
listen_backlog = 1024

[gateway]
default_tenant = "default"

[gateway.fast_path]
operation_cache_enabled = true
operation_cache_max_entries = 4096
pre_parse_response_cache = true

[exec.micro_batch]
enabled = false
window_us = 250
max_batch = 64
ring_capacity = 1024
wait_strategy = "adaptive"

[storage]
sqlite_path = "{escaped_sqlite}"
blob_dir = "{escaped_blobs}"

[auth]
allow_anonymous = false

[[api_keys]]
id = "infitrans-v140-test"
key_hash = "{key_hash}"
tenant = "default"
scopes = ["read", "read:all", "mutate:run", "translate", "tasks:decide"]
"#
        ),
    )
    .unwrap();

    // Verify M17 helper env filtering vs double-underscore M17 overrides.
    assert!(is_infitrans_helper_gap_env("GAP_OPERATION_CACHE_ENABLED"));
    assert!(is_infitrans_helper_gap_env("GAP_OPERATION_CACHE_MAX_ENTRIES"));
    assert!(is_infitrans_helper_gap_env("GAP_PRE_PARSE_RESPONSE_CACHE"));
    assert!(is_infitrans_helper_gap_env("GAP_FRAMING"));
    assert!(is_infitrans_helper_gap_env("GAP_RUNTIME_TOPOLOGY"));
    assert!(!is_infitrans_helper_gap_env("GAP_SERVER__RUNTIME__TOPOLOGY"));
    assert!(!is_infitrans_helper_gap_env(
        "GAP_GATEWAY__FAST_PATH__OPERATION_CACHE_ENABLED"
    ));
    assert!(!is_infitrans_helper_gap_env("GAP_EXEC__MICRO_BATCH__ENABLED"));

    let rt = build_gateway_from_config_file_with_env(
        &toml_path,
        [
            ("GAP_OPERATION_CACHE_ENABLED", "true"),
            ("GAP_OPERATION_CACHE_MAX_ENTRIES", "4096"),
            ("GAP_PRE_PARSE_RESPONSE_CACHE", "true"),
            ("GAP_FRAMING", "auto"),
            ("GAP_RUNTIME_TOPOLOGY", "work_stealing"),
            ("GAP_GATEWAY__FAST_PATH__PRE_PARSE_RESPONSE_CACHE", "true"),
        ],
        InfiTransGatewayOptions {
            cedar_policy: Some(test_policy().to_owned()),
            local_ipc_socket: Some(sock_path.clone()),
            ..Default::default()
        },
    )
    .await
    .unwrap();
    rt.gateway
        .register_branch("infitrans_mock", mock_languages_connector(), TrustTier::T1)
        .await
        .unwrap();

    // 1) Raw `GAPB` v1 Ping/Pong over UDS.
    {
        let mut raw_stream = UnixStream::connect(&sock_path).await.unwrap();
        let ping = GapWireFrame {
            payload: Some(gap_wire_frame::Payload::Ping(GapWireControl {
                nonce: 0xDEAD_BEEF,
            })),
        };
        let encoded = encode_frame(&ping, DEFAULT_MAX_FRAME_BYTES).unwrap();
        raw_stream.write_all(&encoded).await.unwrap();
        raw_stream.flush().await.unwrap();

        let mut hdr = [0_u8; GAPB_HEADER_LEN];
        raw_stream.read_exact(&mut hdr).await.unwrap();
        let parsed_hdr = parse_frame_header(&hdr, DEFAULT_MAX_FRAME_BYTES).unwrap();
        let mut full = Vec::with_capacity(GAPB_HEADER_LEN + parsed_hdr.payload_len);
        full.extend_from_slice(&hdr);
        full.resize(GAPB_HEADER_LEN + parsed_hdr.payload_len, 0);
        raw_stream.read_exact(&mut full[GAPB_HEADER_LEN..]).await.unwrap();
        let (pong_frame, _) = decode_frame(&full, DEFAULT_MAX_FRAME_BYTES).unwrap();
        assert_eq!(
            pong_frame.payload,
            Some(gap_wire_frame::Payload::Pong(GapWireControl {
                nonce: 0xDEAD_BEEF
            }))
        );
    }

    // 2) `LocalIpcClient` GAPB single request, concurrent pipelined stream_ids, and batch request.
    {
        let mut client = LocalIpcClient::connect_unix(&sock_path).await.unwrap();
        let req = GraphqlRequest {
            query: Some("{ languages { code name } }".to_owned()),
            operation_name: None,
            variables: Map::new(),
            extensions: Map::new(),
        };
        let auth_hdr = vec![GapWireHeader {
            key: "authorization".to_owned(),
            value: format!("Bearer {TEST_API_KEY}"),
        }];

        let single = client
            .execute_binary_with_headers(&req, auth_hdr.clone(), None)
            .await
            .unwrap();
        assert!(single.errors.is_empty(), "errors: {:?}", single.errors);
        let data = serde_json::to_value(&single.data).unwrap();
        assert_eq!(data["languages"][0]["code"], "ja");

        let piped = client
            .execute_binary_pipelined(vec![
                (req.clone(), auth_hdr.clone()),
                (req.clone(), auth_hdr.clone()),
                (req.clone(), auth_hdr.clone()),
            ])
            .await
            .unwrap();
        assert_eq!(piped.len(), 3);
        for resp in piped {
            assert!(resp.errors.is_empty());
        }

        let batched = client
            .execute_binary_batch(vec![(req.clone(), auth_hdr.clone()), (req, auth_hdr)])
            .await
            .unwrap();
        assert_eq!(batched.len(), 2);
        for resp in batched {
            assert!(resp.errors.is_empty());
        }
    }

    // 3) Legacy NDJSON `{` coexists on the same `local_ipc` socket.
    {
        let mut ndjson_client = LocalIpcClient::connect_unix(&sock_path).await.unwrap();
        let raw_line = format!(
            r#"{{"query":"{{ languages {{ code }} }}","authorization":"Bearer {TEST_API_KEY}"}}"#
        );
        let resp = ndjson_client.execute_raw_json(&raw_line).await.unwrap();
        assert!(resp.errors.is_empty(), "ndjson errors: {:?}", resp.errors);
        let data = serde_json::to_value(&resp.data).unwrap();
        assert_eq!(data["languages"][0]["code"], "ja");
    }

    let mut off = rt.gateway.transport_controller().active_modes();
    off.local_ipc.enabled = false;
    rt.gateway.set_transport_modes(off).await.unwrap();
}

#[tokio::test]
async fn v140_thread_per_core_reuseport_shards_zero_mcp_and_graceful_shutdown() {
    let dir = TempDir::new().unwrap();
    let sqlite_path = dir.path().join("state").join("gw_tpc.db");
    let blob_dir = dir.path().join("state").join("blobs");
    std::fs::create_dir_all(sqlite_path.parent().unwrap()).unwrap();

    let key_hash = hex_encode(&blake3_hash(TEST_API_KEY.as_bytes()));
    let escaped_sqlite = sqlite_path.display().to_string().replace('\\', "\\\\");
    let escaped_blobs = blob_dir.display().to_string().replace('\\', "\\\\");
    let toml_path = dir.path().join("gap.tpc.toml");
    std::fs::write(
        &toml_path,
        format!(
            r#"
profile = "dev"

[server.runtime]
topology = "thread_per_core"
shards = 2
wait_strategy = "adaptive"
tcp_nodelay = true
listen_backlog = 1024

[gateway]
default_tenant = "default"

[storage]
sqlite_path = "{escaped_sqlite}"
blob_dir = "{escaped_blobs}"

[auth]
allow_anonymous = false

[[api_keys]]
id = "infitrans-tpc-test"
key_hash = "{key_hash}"
tenant = "default"
scopes = ["read", "read:all"]
"#
        ),
    )
    .unwrap();

    let rt = build_gateway_from_config_file_with_env(
        &toml_path,
        std::iter::empty::<(&str, &str)>(),
        InfiTransGatewayOptions {
            cedar_policy: Some(test_policy().to_owned()),
            ..Default::default()
        },
    )
    .await
    .unwrap();
    rt.gateway
        .register_branch("infitrans_mock", mock_languages_connector(), TrustTier::T1)
        .await
        .unwrap();

    let cancel = CancellationToken::new();
    let router_template = rt.router.clone();
    let serve_opts = ServeOptions {
        shutdown_grace: Duration::from_millis(500),
        tcp_nodelay: rt.config.server.runtime.tcp_nodelay,
        listen_backlog: i32::try_from(rt.config.server.runtime.listen_backlog).unwrap(),
        ..Default::default()
    };
    let (bound_addr, handle) = gap_transport::serve_thread_per_core(
        "127.0.0.1:0".parse().unwrap(),
        rt.config.server.runtime.effective_shards(),
        move || router_template.clone(),
        cancel.clone(),
        serve_opts,
        None,
    )
    .unwrap();

    // 1) POST /graphql succeeds (`200 OK`) against SO_REUSEPORT shard listener.
    let gql_body = r#"{"query":"{ languages { code name } }"}"#;
    let gql_req = format!(
        "POST /graphql HTTP/1.1\r\nHost: {bound_addr}\r\nContent-Type: application/json\r\nAuthorization: Bearer {TEST_API_KEY}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{gql_body}",
        gql_body.len()
    );
    let mut tcp1 = tokio::net::TcpStream::connect(bound_addr).await.unwrap();
    tcp1.write_all(gql_req.as_bytes()).await.unwrap();
    let mut gql_resp_raw = String::new();
    tcp1.read_to_string(&mut gql_resp_raw).await.unwrap();
    assert!(
        gql_resp_raw.starts_with("HTTP/1.1 200 OK"),
        "expected 200 OK from ThreadPerCore shard, got:\n{gql_resp_raw}"
    );
    assert!(gql_resp_raw.contains("\"ja\""));

    // 2) GET /mcp returns `404 GAP_ZERO_MCP_POLICY`.
    let mcp_req = format!(
        "GET /mcp HTTP/1.1\r\nHost: {bound_addr}\r\nConnection: close\r\n\r\n"
    );
    let mut tcp2 = tokio::net::TcpStream::connect(bound_addr).await.unwrap();
    tcp2.write_all(mcp_req.as_bytes()).await.unwrap();
    let mut mcp_resp_raw = String::new();
    tcp2.read_to_string(&mut mcp_resp_raw).await.unwrap();
    assert!(
        mcp_resp_raw.starts_with("HTTP/1.1 404 Not Found"),
        "expected 404 Not Found on /mcp from ThreadPerCore shard, got:\n{mcp_resp_raw}"
    );
    assert!(mcp_resp_raw.contains("GAP_ZERO_MCP_POLICY"));

    cancel.cancel();
    handle.join_async().await.unwrap();
}

#[tokio::test]
async fn v141_m18_noul_2key_criteria_validation_and_router_env_filtering() {
    assert!(is_infitrans_helper_gap_env("GAP_ROUTER_PROVIDER"));
    assert!(is_infitrans_helper_gap_env("GAP_ROUTER_ENDPOINT"));
    assert!(is_infitrans_helper_gap_env("GAP_ROUTER_MODEL"));
    assert!(is_infitrans_helper_gap_env("GAP_ROUTER_PQC_TLS_MODE"));
    assert!(is_infitrans_helper_gap_env("GAP_ROUTER_MIN_CONFIDENCE"));
    assert!(is_infitrans_helper_gap_env("GAP_ROUTER_MAX_LEN"));
    assert!(!is_infitrans_helper_gap_env("GAP_ROUTER__PROVIDER"));
    assert!(!is_infitrans_helper_gap_env("GAP_ROUTER__PQC_TLS_MODE"));
    assert!(!is_infitrans_helper_gap_env("GAP_ROUTER__MIN_CONFIDENCE"));

    let dir = TempDir::new().unwrap();
    let sqlite_path = dir.path().join("state").join("gw_v141.db");
    let blob_dir = dir.path().join("state").join("blobs");
    std::fs::create_dir_all(sqlite_path.parent().unwrap()).unwrap();

    let key_hash = hex_encode(&blake3_hash(TEST_API_KEY.as_bytes()));
    let escaped_sqlite = sqlite_path.display().to_string().replace('\\', "\\\\");
    let escaped_blobs = blob_dir.display().to_string().replace('\\', "\\\\");
    let toml_path = dir.path().join("gap.v141.toml");
    std::fs::write(
        &toml_path,
        format!(
            r#"
profile = "dev"

[gateway]
default_tenant = "default"

[storage]
sqlite_path = "{escaped_sqlite}"
blob_dir = "{escaped_blobs}"

[auth]
allow_anonymous = false

[router]
provider = "disabled"
timeout_ms = 400
use_system_ca_bundle = true
pqc_tls_mode = "hybrid_preferred"

[[api_keys]]
id = "infitrans-v141-test"
key_hash = "{key_hash}"
tenant = "default"
scopes = ["read", "read:all", "tasks:decide"]
"#
        ),
    )
    .unwrap();

    let rt = build_gateway_from_config_file_with_env(
        &toml_path,
        [
            ("GAP_ROUTER_PROVIDER", "disabled"),
            ("GAP_ROUTER_ENDPOINT", "https://router.example.com"),
            ("GAP_ROUTER_MODEL", "gemini-decision-2"),
            ("GAP_ROUTER_PQC_TLS_MODE", "hybrid_preferred"),
            ("GAP_ROUTER_MIN_CONFIDENCE", "0.75"),
            ("GAP_ROUTER_MAX_LEN", "73728"),
        ],
        InfiTransGatewayOptions {
            cedar_policy: Some(test_policy().to_owned()),
            decision_service: Some(Arc::new(StubDecisionService)),
            ..Default::default()
        },
    )
    .await
    .unwrap();
    rt.gateway
        .register_branch("infitrans_mock", mock_languages_connector(), TrustTier::T1)
        .await
        .unwrap();

    let app = rt.router;

    // 1) NOUL with exact 2-key `{"true", "false"}` criteria succeeds (`200 OK`, `outputTokens == 0`).
    let valid_noul_2key = json!({
        "query": r#"
            query {
                gap {
                    decide(input: {
                        state: "{\"filename\":\"contract.pdf\"}",
                        questions: [{
                            key: "needs_glossary",
                            kind: NOUL,
                            instructions: "Requires legal glossary?",
                            criteria: [
                                { key: "true", description: "Contains specialized legal clauses" },
                                { key: "false", description: "Plain general prose" }
                            ]
                        }]
                    }) {
                        status
                        outputTokens
                        answers { key yes confidence }
                    }
                }
            }
        "#
    });
    let ok_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {TEST_API_KEY}"))
                .body(Body::from(valid_noul_2key.to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(ok_resp.status(), StatusCode::OK);
    let ok_json: Value =
        serde_json::from_slice(&to_bytes(ok_resp.into_body(), 65_536).await.unwrap()).unwrap();
    assert_eq!(ok_json["data"]["gap"]["decide"]["status"], "COMPLETED");
    assert_eq!(ok_json["data"]["gap"]["decide"]["outputTokens"], 0);
    assert_eq!(ok_json["data"]["gap"]["decide"]["answers"][0]["yes"], true);

    // 2) NOUL with omitted criteria also succeeds cleanly (`200 OK`, `outputTokens == 0`).
    let omitted_noul = json!({
        "query": r#"
            query {
                gap {
                    decide(input: {
                        state: "{\"filename\":\"contract.pdf\"}",
                        questions: [{
                            key: "needs_glossary",
                            kind: NOUL,
                            instructions: "Requires legal glossary?"
                        }]
                    }) {
                        status
                        outputTokens
                        answers { key yes confidence }
                    }
                }
            }
        "#
    });
    let omitted_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {TEST_API_KEY}"))
                .body(Body::from(omitted_noul.to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(omitted_resp.status(), StatusCode::OK);
    let omitted_json: Value =
        serde_json::from_slice(&to_bytes(omitted_resp.into_body(), 65_536).await.unwrap())
            .unwrap();
    assert_eq!(omitted_json["data"]["gap"]["decide"]["status"], "COMPLETED");
    assert_eq!(omitted_json["data"]["gap"]["decide"]["outputTokens"], 0);
    assert_eq!(
        omitted_json["data"]["gap"]["decide"]["answers"][0]["yes"],
        true
    );

    // 3) NOUL with invalid 1-key criteria fails closed with VALIDATION_ERROR (`data.gap.decide == null` + GraphQL `errors`).
    let invalid_noul_1key = json!({
        "query": r#"
            query {
                gap {
                    decide(input: {
                        state: "{\"filename\":\"contract.pdf\"}",
                        questions: [{
                            key: "needs_glossary",
                            kind: NOUL,
                            instructions: "Requires legal glossary?",
                            criteria: [
                                { key: "only_one", description: "Invalid single criterion" }
                            ]
                        }]
                    }) {
                        status
                        answers { key yes }
                    }
                }
            }
        "#
    });
    let bad_resp = app
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {TEST_API_KEY}"))
                .body(Body::from(invalid_noul_1key.to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert!(
        matches!(
            bad_resp.status(),
            StatusCode::OK | StatusCode::BAD_REQUEST | StatusCode::UNPROCESSABLE_ENTITY
        ),
        "unexpected HTTP status on invalid 1-key NOUL criteria: {}",
        bad_resp.status()
    );
    let bad_json: Value =
        serde_json::from_slice(&to_bytes(bad_resp.into_body(), 65_536).await.unwrap()).unwrap();
    assert!(
        bad_json["data"]["gap"]["decide"].is_null(),
        "expected null decide data on invalid NOUL criteria: {bad_json}"
    );
    let errs = bad_json["errors"].as_array().unwrap();
    assert!(!errs.is_empty(), "expected GraphQL errors: {bad_json}");
    let err_msg = errs[0]["message"].as_str().unwrap_or("");
    assert!(
        err_msg.contains("NOUL") && err_msg.contains("true") && err_msg.contains("false"),
        "expected NOUL 2-key criteria error message, got: {bad_json}"
    );
    assert_eq!(errs[0]["extensions"]["code"], "GAP_VALIDATION_ERROR");
}

#[tokio::test]
async fn v150_m19_cua_browser_computer_t2_assembly_policy_zero_mcp_and_fail_closed() {
    // 1) M19 flat `GAP_CUA_*` helper env vars must be filtered while structured `GAP_BRANCHES__*` pass through.
    assert!(is_infitrans_helper_gap_env("GAP_CUA_BROWSER_ALLOWED_HOSTS"));
    assert!(is_infitrans_helper_gap_env("GAP_CUA_ALLOW_SCREENSHOTS"));
    assert!(is_infitrans_helper_gap_env("GAP_CUA_MAX_ACTIONS_PER_SESSION"));
    assert!(is_infitrans_helper_gap_env("GAP_CUA_MASK_SENSITIVE_FIELDS"));
    assert!(!is_infitrans_helper_gap_env("GAP_BRANCHES"));

    // 2) Fail-closed config checks (`prod` + `local_desktop`, denied apps, forbidden URL schemes).
    for bad_toml in [
        r#"
profile = "prod"
[[branches]]
id = "bad_prod_desktop"
protocol = "computer"
[branches.computer]
isolation = "local_desktop"
allow_local_desktop = true
allowed_apps = ["Notes"]
"#,
        r#"
profile = "prod"
[[branches]]
id = "bad_prod_allow_flag"
protocol = "computer"
[branches.computer]
isolation = "sandboxed"
allow_local_desktop = true
allowed_apps = ["Notes"]
"#,
        r#"
profile = "dev"
[[branches]]
id = "bad_1password"
protocol = "computer"
[branches.computer]
allowed_apps = ["1Password.app"]
denied_apps = []
"#,
        r#"
profile = "dev"
[[branches]]
id = "bad_bash"
protocol = "computer"
[branches.computer]
allowed_apps = ["/bin/bash"]
"#,
        r#"
profile = "dev"
[[branches]]
id = "bad_file_scheme"
protocol = "browser"
[branches.browser]
cdp_endpoint = "file:///etc/passwd"
"#,
        r#"
profile = "dev"
[[branches]]
id = "bad_js_scheme"
protocol = "browser"
[branches.browser]
cdp_endpoint = "javascript:alert(1)"
"#,
    ] {
        assert!(
            GapConfig::from_toml_str(bad_toml).is_err(),
            "expected GapConfig::from_toml_str to fail closed for:\n{bad_toml}"
        );
    }

    let bypass_dir = TempDir::new().unwrap();
    for (idx, bypass_app) in [
        "/Applications/1Password.app/",
        "1password.app.exe",
        "BASH.EXE",
        r"C:\Windows\System32\bash.exe\",
    ]
    .iter()
    .enumerate()
    {
        let bypass_path = bypass_dir.path().join(format!("bypass_{idx}.toml"));
        let escaped_app = bypass_app.replace('\\', "\\\\");
        std::fs::write(
            &bypass_path,
            format!(
                r#"
profile = "dev"
[[branches]]
id = "bad_bypass_{idx}"
protocol = "computer"
[branches.computer]
allowed_apps = ["{escaped_app}"]
"#
            ),
        )
        .unwrap();
        assert!(
            infitrans_gateway::load_filtered_server_file_with_env(
                &bypass_path,
                std::iter::empty::<(&str, &str)>(),
            )
            .is_err(),
            "expected hardened load_filtered_server_file_with_env to reject denied app bypass `{bypass_app}`"
        );
    }

    // 3) Assemble turnkey `gap/gap.cua.toml` directly (`GAP v1.5.0`, CUA-001..CUA-016) into `EmbeddedGateway`.
    let gap_dir = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../gap");
    let cua_toml_path = gap_dir.join("gap.cua.toml");
    let policy_str = std::fs::read_to_string(gap_dir.join("policy.cedar")).unwrap();
    let schema_str = std::fs::read_to_string(gap_dir.join("schema.cedarschema")).unwrap();

    let dir = TempDir::new().unwrap();
    let cua_sqlite = dir.path().join("state").join("cua_bundle.db");
    let cua_blobs = dir.path().join("state").join("cua_bundle_blobs");
    std::fs::create_dir_all(cua_sqlite.parent().unwrap()).unwrap();

    let bundle_sf = infitrans_gateway::load_filtered_server_file_with_env(
        &cua_toml_path,
        [
            ("GAP_STORAGE__SQLITE_PATH", cua_sqlite.display().to_string()),
            ("GAP_STORAGE__BLOB_DIR", cua_blobs.display().to_string()),
            (
                "GAP_CUA_BROWSER_ALLOWED_HOSTS",
                "127.0.0.1:8000,localhost:5173".to_owned(),
            ),
            ("GAP_CUA_ALLOW_SCREENSHOTS", "false".to_owned()),
        ],
    )
    .unwrap();

    let cua_cfg = bundle_sf.config().clone();
    assert_eq!(cua_cfg.branches.len(), 6);
    let web_branch = cua_cfg
        .branches
        .iter()
        .find(|b| b.id.as_str() == "infitrans_web_qa")
        .expect("infitrans_web_qa missing from gap.cua.toml");
    assert_eq!(web_branch.trust_tier(), TrustTier::T2);
    let desktop_branch = cua_cfg
        .branches
        .iter()
        .find(|b| b.id.as_str() == "infitrans_desktop_qa")
        .expect("infitrans_desktop_qa missing from gap.cua.toml");
    assert_eq!(desktop_branch.trust_tier(), TrustTier::T2);
    assert!(
        cua_cfg
            .api_keys
            .iter()
            .any(|k| k.id == "infitrans-dev-operator" && k.scopes.iter().any(|s| s == "cua:read")),
        "infitrans-dev-operator in gap.cua.toml must include cua:read scope"
    );

    // Strip branches that require live external TCP daemons (:8000/:8080) and verify
    // `EmbeddedGatewayBuilder::from_config` composes `gap/gap.cua.toml`'s OpenAPI + Browser + Computer offline.
    let mut offline_cfg = cua_cfg;
    offline_cfg.branches.retain(|b| {
        matches!(
            b.id.as_str(),
            "infitrans_api" | "infitrans_web_qa" | "infitrans_desktop_qa"
        )
    });
    let bundle_gw = EmbeddedGatewayBuilder::from_config(offline_cfg)
        .with_base_dir(gap_dir)
        .with_cedar_policy_with_schema(&schema_str, policy_str.clone())
        .unwrap()
        .build()
        .await
        .unwrap();
    let _bundle_router = wrap_embedded_gateway_arc(Arc::new(bundle_gw), None, None);

    // 4) Exercise live CUA GraphQL operations + `permit-cua-scoped-readonly` + Strict Zero-MCP
    //    on an isolated CUA gateway loaded with `gap/policy.cedar` & `gap/schema.cedarschema`.
    let sqlite_path = dir.path().join("state").join("cua_exec.db");
    let blob_dir = dir.path().join("state").join("cua_exec_blobs");
    let key_hash = hex_encode(&blake3_hash(TEST_API_KEY.as_bytes()));
    let no_cua_key = "infitrans_gateway_no_cua_test_key_01";
    let no_cua_key_hash = hex_encode(&blake3_hash(no_cua_key.as_bytes()));
    let escaped_sqlite = sqlite_path.display().to_string().replace('\\', "\\\\");
    let escaped_blobs = blob_dir.display().to_string().replace('\\', "\\\\");
    let exec_toml_path = dir.path().join("gap.cua.exec.toml");
    std::fs::write(
        &exec_toml_path,
        format!(
            r#"
profile = "dev"

[gateway]
default_tenant = "default"
facade_spotlight = true

[storage]
sqlite_path = "{escaped_sqlite}"
blob_dir = "{escaped_blobs}"

[auth]
allow_anonymous = false

[[branches]]
id = "infitrans_web_qa"
protocol = "browser"
trust = "T2"

[branches.browser]
cdp_endpoint = "ws://127.0.0.1:9222/devtools/browser/infitrans"
allowed_hosts = ["127.0.0.1:8000", "localhost:5173"]
webmcp_enabled = true
allow_screenshots = false
mask_sensitive_fields = true
require_approval_for_destructive = true

[[branches]]
id = "infitrans_desktop_qa"
protocol = "computer"
trust = "T2"

[branches.computer]
isolation = "sandboxed"
driver = "sandboxed"
allow_local_desktop = false
allowed_apps = ["LibreOffice", "Preview"]
allow_screenshots = false
mask_sensitive_fields = true
require_approval_for_destructive = true

[[api_keys]]
id = "infitrans-cua-operator"
key_hash = "{key_hash}"
tenant = "default"
scopes = ["read", "read:all", "cua:read", "admin:schema"]

[[api_keys]]
id = "infitrans-readonly-no-cua"
key_hash = "{no_cua_key_hash}"
tenant = "default"
scopes = ["read", "read:all"]
"#
        ),
    )
    .unwrap();

    let rt = build_gateway_from_config_file_with_env(
        &exec_toml_path,
        [("GAP_CUA_MASK_SENSITIVE_FIELDS", "true")],
        InfiTransGatewayOptions {
            cedar_policy: Some(policy_str),
            cedar_schema: Some(schema_str),
            ..Default::default()
        },
    )
    .await
    .unwrap();

    let app = rt.router;

    // Verify all 7 required CUA operations (`adapter-browser` + `adapter-computer`) are composed in GraphQL schema.
    let schema_query = json!({
        "query": r#"
            query {
                __schema {
                    queryType { fields { name } }
                    mutationType { fields { name } }
                }
            }
        "#
    });
    let schema_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {TEST_API_KEY}"))
                .body(Body::from(schema_query.to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(schema_resp.status(), StatusCode::OK);
    let schema_json: Value =
        serde_json::from_slice(&to_bytes(schema_resp.into_body(), 262_144).await.unwrap())
            .unwrap();
    let q_fields: Vec<&str> = schema_json["data"]["__schema"]["queryType"]["fields"]
        .as_array()
        .unwrap()
        .iter()
        .filter_map(|f| f["name"].as_str())
        .collect();
    let m_fields: Vec<&str> = schema_json["data"]["__schema"]["mutationType"]["fields"]
        .as_array()
        .unwrap()
        .iter()
        .filter_map(|f| f["name"].as_str())
        .collect();

    for op in [
        "browserSnapshotTree",
        "webmcpListTools",
        "computerListWindows",
    ] {
        assert!(
            q_fields.contains(&op),
            "missing CUA query field {op} in {q_fields:?}"
        );
    }
    for op in [
        "browserTypeSecret",
        "browserCompileMacro",
        "computerTypeSecret",
        "computerCompileMacro",
    ] {
        assert!(
            m_fields.contains(&op) || q_fields.contains(&op),
            "missing CUA operation {op} in query={q_fields:?} mutation={m_fields:?}"
        );
    }

    // Execute sandboxed `computerCompileMacro` under `permit-cua-scoped-readonly` (`T2`, `cua:read`).
    let macro_query = json!({
        "query": r#"query($trace: JSON) { computerCompileMacro(appId: "LibreOffice", trace: $trace) }"#,
        "variables": {
            "trace": [{
                "op": "computerAct",
                "app_id": "LibreOffice",
                "window_id": "win-1",
                "node_id": "btn-export",
                "action_kind": "click",
                "destructive": false,
                "succeeded": true
            }]
        }
    });
    let macro_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {TEST_API_KEY}"))
                .body(Body::from(macro_query.to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(macro_resp.status(), StatusCode::OK);
    let macro_json: Value =
        serde_json::from_slice(&to_bytes(macro_resp.into_body(), 65_536).await.unwrap()).unwrap();
    assert!(
        macro_json["errors"].is_null()
            || macro_json["errors"]
                .as_array()
                .is_some_and(Vec::is_empty),
        "unexpected errors on computerCompileMacro: {macro_json}"
    );
    assert_eq!(macro_json["data"]["computerCompileMacro"]["protocol"], "computer");
    assert_eq!(macro_json["data"]["computerCompileMacro"]["trust"], "T2");
    assert_eq!(macro_json["data"]["computerCompileMacro"]["cacheable"], false);
    assert_eq!(
        macro_json["data"]["computerCompileMacro"]["macro"]["requires_cedar_authz"],
        true
    );

    // Denied secret manager (`1password`) must fail closed at runtime too.
    let denied_app_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {TEST_API_KEY}"))
                .body(Body::from(
                    json!({
                        "query": r#"query($trace: JSON) { computerCompileMacro(appId: "1password", trace: $trace) }"#,
                        "variables": macro_query["variables"],
                    })
                    .to_string(),
                ))
                .unwrap(),
        )
        .await
        .unwrap();
    let denied_app_json: Value =
        serde_json::from_slice(&to_bytes(denied_app_resp.into_body(), 65_536).await.unwrap())
            .unwrap();
    assert!(
        denied_app_json["errors"]
            .as_array()
            .is_some_and(|e| !e.is_empty()),
        "denied secret manager app must fail closed: {denied_app_json}"
    );

    // Caller without `cua:read` scope must be denied T2 CUA access (`permit-cua-scoped-readonly`).
    let no_cua_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {no_cua_key}"))
                .body(Body::from(macro_query.to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    let no_cua_json: Value =
        serde_json::from_slice(&to_bytes(no_cua_resp.into_body(), 65_536).await.unwrap())
            .unwrap();
    assert!(
        no_cua_json["errors"]
            .as_array()
            .is_some_and(|e| !e.is_empty()),
        "caller without cua:read must be denied T2 CUA execution: {no_cua_json}"
    );

    // Execute secret injection with plaintext (MUST fail closed — never accept plaintext!).
    let bad_secret_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {TEST_API_KEY}"))
                .body(Body::from(
                    json!({
                        "query": r#"mutation { computerTypeSecret(windowId: "win-1", nodeId: "node-1", secretRef: "plaintext-not-a-secret-ref") }"#
                    })
                    .to_string(),
                ))
                .unwrap(),
        )
        .await
        .unwrap();
    let bad_secret_json: Value =
        serde_json::from_slice(&to_bytes(bad_secret_resp.into_body(), 65_536).await.unwrap())
            .unwrap();
    assert!(
        bad_secret_json["errors"]
            .as_array()
            .is_some_and(|e| !e.is_empty()),
        "computerTypeSecret with plaintext secret must be rejected: {bad_secret_json}"
    );

    // Strict Zero-MCP stays enforced alongside active CUA & webmcp_enabled=true.
    for blocked in ["/mcp", "/mcp-v1", "/ag-ui/mcp-v1"] {
        let mcp_resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::GET)
                    .uri(blocked)
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(mcp_resp.status(), StatusCode::NOT_FOUND, "path={blocked}");
        let mcp_json: Value =
            serde_json::from_slice(&to_bytes(mcp_resp.into_body(), 65_536).await.unwrap())
                .unwrap();
        assert_eq!(mcp_json["error"]["code"], "GAP_ZERO_MCP_POLICY");
    }
}

#[tokio::test]
async fn v151_m20_cross_tenant_snapshot_idempotency_key_and_fragment_bomb_hardening() {
    let dir = TempDir::new().unwrap();
    let sqlite_path = dir.path().join("state").join("gw_m20.db");
    let blob_dir = dir.path().join("state").join("blobs");
    std::fs::create_dir_all(sqlite_path.parent().unwrap()).unwrap();

    let sk = Ed25519SigningKey::from_seed([19_u8; 32]).unwrap();
    let vk = sk.verifying_key().unwrap();
    let kid = "infitrans-jwt-ed25519-m20";
    let x_b64 = base64url_encode(vk.as_bytes());
    let jwks_app = Router::new().route(
        "/.well-known/jwks.json",
        get(move || {
            let x = x_b64.clone();
            async move {
                axum::Json(json!({
                    "keys": [{
                        "kty": "OKP",
                        "crv": "Ed25519",
                        "alg": "EdDSA",
                        "use": "sig",
                        "kid": kid,
                        "x": x
                    }]
                }))
            }
        }),
    );
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let jwks_addr = listener.local_addr().unwrap();
    let jwks_task = tokio::spawn(async move {
        let _ = axum::serve(listener, jwks_app).await;
    });

    let escaped_sqlite = sqlite_path.display().to_string().replace('\\', "\\\\");
    let escaped_blobs = blob_dir.display().to_string().replace('\\', "\\\\");
    let toml_path = dir.path().join("gap.m20.toml");
    std::fs::write(
        &toml_path,
        format!(
            r#"
profile = "dev"

[gateway]
default_tenant = "default"

[auth]
allow_anonymous = false
issuer = "did:web:infitrans.local"
audience = "infitrans-api"
jwks_uri = "http://{jwks_addr}/.well-known/jwks.json"
clock_skew_secs = 30

[storage]
sqlite_path = "{escaped_sqlite}"
blob_dir = "{escaped_blobs}"
"#
        ),
    )
    .unwrap();

    let policy = r#"
        permit(
            principal,
            action in [Action::"Discover", Action::"Execute", Action::"Traverse", Action::"Mutate"],
            resource
        ) when {
            resource has tenant && principal.tenant == resource.tenant
        };
    "#;
    let rt = build_gateway_from_config_file_with_env(
        &toml_path,
        std::iter::empty::<(&str, &str)>(),
        InfiTransGatewayOptions {
            cedar_policy: Some(policy.to_owned()),
            cedar_schema: Some(transport_origin_cedar_schema()),
            ..Default::default()
        },
    )
    .await
    .unwrap();

    let mutate_calls = Arc::new(AtomicUsize::new(0));
    let mutate_calls_c = Arc::clone(&mutate_calls);
    let sdl = r#"
        type Note { id: ID! tenant: String! }
        type Query { ping: String! @cost(weight: 1) }
        type Mutation {
            createNote(label: String!): Note! @cost(weight: 1) @compensate(with: "deleteNote")
            deleteNote(id: ID!): Note! @cost(weight: 1)
        }
    "#;
    let desc = gap_proto::ngc::v1::ConnectorDescription {
        connector_id: "infitrans_m20".to_owned(),
        connector_version: "1.0.0".to_owned(),
        ngc_version: "gap/0.1".to_owned(),
        protocol: gap_proto::ngc::v1::Protocol::Custom as i32,
        spec_hash: "ab".repeat(32),
        capabilities: Some(gap_proto::ngc::v1::Capabilities {
            idempotency: true,
            ..Default::default()
        }),
        limits: None,
        schema_sdl: sdl.to_owned(),
        operations: vec![
            gap_proto::ngc::v1::OperationDescriptor {
                name: "ping".to_owned(),
                kind: gap_proto::ngc::v1::OpKind::Query as i32,
                description: "ping".to_owned(),
                side_effect_hint: gap_proto::ngc::v1::SideEffectHint::SeNone as i32,
                idempotent_hint: true,
                cost_weight: 1,
                ..Default::default()
            },
            gap_proto::ngc::v1::OperationDescriptor {
                name: "createNote".to_owned(),
                kind: gap_proto::ngc::v1::OpKind::Mutation as i32,
                description: "createNote".to_owned(),
                side_effect_hint: gap_proto::ngc::v1::SideEffectHint::SeReversible as i32,
                idempotent_hint: true,
                compensation_operation: "deleteNote".to_owned(),
                cost_weight: 1,
                ..Default::default()
            },
            gap_proto::ngc::v1::OperationDescriptor {
                name: "deleteNote".to_owned(),
                kind: gap_proto::ngc::v1::OpKind::Mutation as i32,
                description: "deleteNote".to_owned(),
                side_effect_hint: gap_proto::ngc::v1::SideEffectHint::SeReversible as i32,
                idempotent_hint: true,
                cost_weight: 1,
                ..Default::default()
            },
        ],
        meta: None,
        auth: None,
    };
    let conn = MockConnector::new()
        .on_describe(move |_, _| {
            Ok(gap_proto::ngc::v1::DescribeResponse {
                description: Some(desc.clone()),
                ..Default::default()
            })
        })
        .on_query(|_, scope| {
            let mut m = serde_json::Map::new();
            m.insert("value".to_owned(), json!(scope.tenant_id));
            let rows = gap_proto::ngc::v1::QueryResponse {
                chunk: Some(gap_proto::ngc::v1::query_response::Chunk::Rows(
                    gap_proto::ngc::v1::RowSetChunk {
                        foreach_index: 0,
                        rows: vec![gap_ngc_sdk::error::json_map_to_prost_struct(&m)],
                        last_for_index: true,
                        error: None,
                    },
                )),
            };
            let done = gap_proto::ngc::v1::QueryResponse {
                chunk: Some(gap_proto::ngc::v1::query_response::Chunk::Complete(
                    gap_proto::ngc::v1::Complete {
                        next_cursor: String::new(),
                        truncated: false,
                        rows_total: 1,
                        upstream_calls: 1,
                        latency_us: 1,
                    },
                )),
            };
            Ok(Box::pin(futures_util::stream::iter(vec![Ok(rows), Ok(done)])))
        })
        .on_mutate(move |_, scope| {
            let seq = mutate_calls_c.fetch_add(1, Ordering::SeqCst) + 1;
            let mut m = serde_json::Map::new();
            m.insert("id".to_owned(), json!(format!("n-{seq}")));
            m.insert("tenant".to_owned(), json!(scope.tenant_id));
            Ok(gap_proto::ngc::v1::MutateResponse {
                outcome: gap_proto::ngc::v1::MutationOutcome::OutcomeApplied as i32,
                result: Some(gap_ngc_sdk::error::json_map_to_prost_struct(&m)),
                compensation_token: String::new(),
                was_replayed: false,
                dry_run_report: None,
                error: None,
            })
        });

    rt.gateway
        .register_branch("infitrans_m20", conn, TrustTier::T0)
        .await
        .unwrap();

    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_secs() as i64;
    let tenant_jwt = sign_eddsa_jwt(
        &sk,
        kid,
        &json!({
            "iss": "did:web:infitrans.local",
            "aud": "infitrans-api",
            "sub": "alice-acme",
            "tenant": "acme",
            "iat": now,
            "exp": now + 300,
        }),
    );

    let app = rt.router;

    // (a) Non-default tenant EdDSA JWT succeeds via scope_snapshot_to_tenant (M20 C1).
    let ping_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {tenant_jwt}"))
                .body(Body::from(json!({ "query": "{ ping }" }).to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(ping_resp.status(), StatusCode::OK);
    let ping_json: Value =
        serde_json::from_slice(&to_bytes(ping_resp.into_body(), 65_536).await.unwrap()).unwrap();
    assert!(ping_json["errors"].is_null(), "cross-tenant ping failed: {ping_json}");
    assert_eq!(ping_json["data"]["ping"], "acme");

    // (b) Standard `Idempotency-Key` deduplicates; legacy `X-Idempotency-Key` is ignored (M20 C5).
    let mut_body = json!({ "query": r#"mutation { createNote(label: "m20") { id tenant } }"# }).to_string();
    for _ in 0..2 {
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri("/graphql")
                    .header(CONTENT_TYPE, "application/json")
                    .header("authorization", format!("Bearer {tenant_jwt}"))
                    .header("idempotency-key", "idem-m20-std-1")
                    .body(Body::from(mut_body.clone()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let body: Value =
            serde_json::from_slice(&to_bytes(resp.into_body(), 65_536).await.unwrap()).unwrap();
        assert!(body["errors"].is_null(), "Idempotency-Key mutate failed: {body}");
    }
    assert_eq!(mutate_calls.load(Ordering::SeqCst), 1);

    let before_x = mutate_calls.load(Ordering::SeqCst);
    for _ in 0..2 {
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri("/graphql")
                    .header(CONTENT_TYPE, "application/json")
                    .header("authorization", format!("Bearer {tenant_jwt}"))
                    .header("x-idempotency-key", "idem-m20-ignored-x")
                    .body(Body::from(mut_body.clone()))
                    .unwrap(),
            )
            .await
            .unwrap();
        let _ = to_bytes(resp.into_body(), 65_536).await.unwrap();
    }
    assert_ne!(mutate_calls.load(Ordering::SeqCst), before_x + 1);

    // (c) 30-level binary fragment DAG bomb rejected (M20 C-03).
    let mut bomb = String::from("query { ...F0 }\nfragment F0 on Query { ...F1 ...F1 }\n");
    for i in 1..30 {
        bomb.push_str(&format!("fragment F{i} on Query {{ ...F{} ...F{} }}\n", i + 1, i + 1));
    }
    bomb.push_str("fragment F30 on Query { ping }\n");
    let bomb_started = std::time::Instant::now();
    let bomb_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {tenant_jwt}"))
                .body(Body::from(json!({ "query": bomb }).to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert!(
        bomb_started.elapsed() < Duration::from_secs(2),
        "30-level fragment bomb took too long: {:?}",
        bomb_started.elapsed()
    );
    let bomb_json: Value =
        serde_json::from_slice(&to_bytes(bomb_resp.into_body(), 65_536).await.unwrap()).unwrap();
    assert!(
        bomb_json["errors"].as_array().is_some_and(|e| !e.is_empty()),
        "30-level fragment bomb must be rejected: {bomb_json}"
    );

    // Also guard GET /graphql?query=... against fragment DAG bombs.
    let encoded_bomb = bomb
        .replace('%', "%25")
        .replace(' ', "%20")
        .replace('\n', "%0A")
        .replace('{', "%7B")
        .replace('}', "%7D");
    let get_bomb_started = std::time::Instant::now();
    let get_bomb_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::GET)
                .uri(format!("/graphql?query={encoded_bomb}"))
                .header("authorization", format!("Bearer {tenant_jwt}"))
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert!(get_bomb_started.elapsed() < Duration::from_secs(2));
    assert_eq!(get_bomb_resp.status(), StatusCode::BAD_REQUEST);

    // Round 5 `[CRITICAL-R5-1..3]` vectors: 30K comments, 55K commas, 52K-token explain,
    // submitTask inline `gapql` query/mutation bombs, and A2A routes.
    let comments_bomb = format!("{}{bomb}", "# x\n".repeat(30_000));
    let commas_bomb = format!("{}{bomb}", ",".repeat(55_000));
    let nums = std::iter::repeat_n("1", 52_000)
        .collect::<Vec<_>>()
        .join(",");
    let explain_tok_bomb = format!(
        "query {{ gap {{ explain(document: \"{{ __typename }}\", variables: [{nums}]) {{ estimatedCost }} }} ...F0 }}\n{}",
        bomb.strip_prefix("query { ...F0 }\n").unwrap()
    );
    for (label, uri, accept, q) in [
        ("comments_post", "/graphql", "application/json", comments_bomb.as_str()),
        ("comments_stream", "/graphql/stream", "text/event-stream", comments_bomb.as_str()),
        ("commas_post", "/graphql", "application/json", commas_bomb.as_str()),
        ("explain_52k_post", "/graphql", "application/json", explain_tok_bomb.as_str()),
    ] {
        let t0 = std::time::Instant::now();
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri(uri)
                    .header(CONTENT_TYPE, "application/json")
                    .header("accept", accept)
                    .header("authorization", format!("Bearer {tenant_jwt}"))
                    .body(Body::from(json!({ "query": q }).to_string()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert!(t0.elapsed() < Duration::from_secs(2), "{label} timed out");
        assert!(
            !resp.status().is_success() || accept == "text/event-stream",
            "{label} unexpectedly succeeded: {}",
            resp.status()
        );
        let body_txt = String::from_utf8_lossy(&to_bytes(resp.into_body(), 65_536).await.unwrap()).into_owned();
        assert!(body_txt.contains("errors") || body_txt.contains("GAP_"), "{label}: {body_txt}");
    }

    let mut_bomb = bomb.replacen("query { ...F0 }", "mutation { ...F0 }", 1)
        .replace("on Query", "on Mutation");
    for (label, embedded) in [("submit_query_bomb", &bomb), ("submit_mut_bomb", &mut_bomb)] {
        let escaped = serde_json::to_string(embedded).unwrap();
        let outer = format!(
            "mutation {{ gap {{ submitTask(input: {{ steps: [{{ id: \"s1\", gapql: {escaped} }}] }}) {{ id }} }} }}"
        );
        let t0 = std::time::Instant::now();
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri("/graphql")
                    .header(CONTENT_TYPE, "application/json")
                    .header("authorization", format!("Bearer {tenant_jwt}"))
                    .body(Body::from(json!({ "query": outer }).to_string()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert!(t0.elapsed() < Duration::from_secs(2), "{label} timed out");
        let v: Value =
            serde_json::from_slice(&to_bytes(resp.into_body(), 65_536).await.unwrap()).unwrap();
        assert!(
            v["errors"].as_array().is_some_and(|e| !e.is_empty()),
            "{label} must be rejected: {v}"
        );
    }

    for (uri, payload) in [
        (
            "/a2a",
            json!({
                "jsonrpc": "2.0",
                "id": "r5-a2a",
                "method": "message/send",
                "params": { "message": { "role": "user", "parts": [{ "data": { "gapql": bomb } }] } }
            }),
        ),
        (
            "/message:send",
            json!({ "message": { "role": "user", "parts": [{ "data": { "gapql": bomb } }] } }),
        ),
        (
            "/message:stream",
            json!({ "message": { "role": "user", "parts": [{ "data": { "gapql": bomb } }] } }),
        ),
    ] {
        let t0 = std::time::Instant::now();
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri(uri)
                    .header(CONTENT_TYPE, "application/json")
                    .header("authorization", format!("Bearer {tenant_jwt}"))
                    .body(Body::from(payload.to_string()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert!(t0.elapsed() < Duration::from_secs(2), "{uri} bomb timed out");
        assert_eq!(resp.status(), StatusCode::BAD_REQUEST, "{uri} must reject bomb with 400");
    }

    // Round 7 `[CRITICAL-R6-1]`: Undefined-fragment `submitTask` DAG bombs (`...DoesNotExist`, n=20).
    let mut undef_q20 = String::from("query { ...F0 }\nfragment F0 on Query { ...F1 ...F1 }\n");
    for i in 1..20 {
        undef_q20.push_str(&format!(
            "fragment F{i} on Query {{ ...F{} ...F{} }}\n",
            i + 1,
            i + 1
        ));
    }
    undef_q20.push_str("fragment F20 on Query { ...DoesNotExist }\n");
    let undef_m20 = undef_q20
        .replacen("query { ...F0 }", "mutation { ...F0 }", 1)
        .replace("on Query", "on Mutation");
    for (label, embedded) in [("submit_undef_q20", &undef_q20), ("submit_undef_m20", &undef_m20)] {
        let escaped = serde_json::to_string(embedded).unwrap();
        let outer = format!(
            "mutation {{ gap {{ submitTask(input: {{ steps: [{{ id: \"s1\", gapql: {escaped} }}] }}) {{ id }} }} }}"
        );
        let t0 = std::time::Instant::now();
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri("/graphql")
                    .header(CONTENT_TYPE, "application/json")
                    .header("authorization", format!("Bearer {tenant_jwt}"))
                    .body(Body::from(json!({ "query": outer }).to_string()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert!(t0.elapsed() < Duration::from_secs(2), "{label} timed out");
        let v: Value =
            serde_json::from_slice(&to_bytes(resp.into_body(), 65_536).await.unwrap()).unwrap();
        assert!(
            v["errors"].as_array().is_some_and(|e| !e.is_empty()),
            "{label} must be rejected: {v}"
        );
    }

    // Round 8: `explain(document: $d)` via runtime variable and `VariableDefinition.default_value`
    // must be rejected right at the gateway pre-guard with HTTP 400 GAP_COMPLEXITY_EXCEEDED.
    let var_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {tenant_jwt}"))
                .body(Body::from(
                    json!({
                        "query": "query($d: String!) { gap { explain(document: $d) { estimatedCost } } }",
                        "variables": { "d": bomb }
                    })
                    .to_string(),
                ))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(var_resp.status(), StatusCode::BAD_REQUEST);
    let var_v: Value =
        serde_json::from_slice(&to_bytes(var_resp.into_body(), 65_536).await.unwrap()).unwrap();
    assert_eq!(var_v["errors"][0]["extensions"]["code"], "GAP_COMPLEXITY_EXCEEDED");

    let escaped_bomb = serde_json::to_string(&bomb).unwrap();
    let def_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {tenant_jwt}"))
                .body(Body::from(
                    json!({
                        "query": format!("query($d: String = {escaped_bomb}) {{ gap {{ explain(document: $d) {{ estimatedCost }} }} }}")
                    })
                    .to_string(),
                ))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(def_resp.status(), StatusCode::BAD_REQUEST);
    let def_v: Value =
        serde_json::from_slice(&to_bytes(def_resp.into_body(), 65_536).await.unwrap()).unwrap();
    assert_eq!(def_v["errors"][0]["extensions"]["code"], "GAP_COMPLEXITY_EXCEEDED");

    // Round 9: `variables["gapql"]` enforces `embed_depth = 1` (depth4 -> 400 GAP_DEPTH_EXCEEDED),
    // and `GET /graphql?query=...&variables=...` pre-guards embedded variables.
    let mut depth4 = String::from("{ ping }");
    for _ in 0..4 {
        let escaped = serde_json::to_string(&depth4).unwrap();
        depth4 = format!(
            "mutation {{ gap {{ submitTask(input: {{ steps: [{{ id: \"s1\", gapql: {escaped} }}] }}) {{ id }} }} }}"
        );
    }
    let var_gapql_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {tenant_jwt}"))
                .body(Body::from(
                    json!({
                        "query": "{ ping }",
                        "variables": { "gapql": depth4 }
                    })
                    .to_string(),
                ))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(var_gapql_resp.status(), StatusCode::BAD_REQUEST);
    let vg_v: Value =
        serde_json::from_slice(&to_bytes(var_gapql_resp.into_body(), 65_536).await.unwrap()).unwrap();
    assert_eq!(vg_v["errors"][0]["extensions"]["code"], "GAP_DEPTH_EXCEEDED");

    let pct_encode = |s: &str| -> String {
        let mut out = String::with_capacity(s.len() * 3);
        for b in s.bytes() {
            if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b'~') {
                out.push(b as char);
            } else {
                out.push_str(&format!("%{b:02X}"));
            }
        }
        out
    };
    let get_vars_uri = format!(
        "/graphql?query={}&variables={}",
        pct_encode("query($d: String!) { gap { explain(document: $d) { estimatedCost } } }"),
        pct_encode(&json!({ "d": bomb }).to_string())
    );
    let get_vars_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::GET)
                .uri(&get_vars_uri)
                .header("authorization", format!("Bearer {tenant_jwt}"))
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(get_vars_resp.status(), StatusCode::BAD_REQUEST);
    let gv_v: Value =
        serde_json::from_slice(&to_bytes(get_vars_resp.into_body(), 65_536).await.unwrap()).unwrap();
    assert_eq!(gv_v["errors"][0]["extensions"]["code"], "GAP_COMPLEXITY_EXCEEDED");

    // Round 10: Duplicate `GET /graphql` `variables=` HPP in both orders must reject bomb with 400.
    let bomb_vars_enc = pct_encode(&json!({ "gapql": bomb }).to_string());
    let empty_vars_enc = pct_encode("{}");
    let q_simple_enc = pct_encode("{__typename}");
    for (label, uri) in [
        (
            "hpp_bomb_first",
            format!("/graphql?query={q_simple_enc}&variables={bomb_vars_enc}&variables={empty_vars_enc}"),
        ),
        (
            "hpp_bomb_last",
            format!("/graphql?query={q_simple_enc}&variables={empty_vars_enc}&variables={bomb_vars_enc}"),
        ),
    ] {
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::GET)
                    .uri(&uri)
                    .header("authorization", format!("Bearer {tenant_jwt}"))
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::BAD_REQUEST, "{label}");
        let v: Value =
            serde_json::from_slice(&to_bytes(resp.into_body(), 65_536).await.unwrap()).unwrap();
        assert_eq!(v["errors"][0]["extensions"]["code"], "GAP_COMPLEXITY_EXCEEDED", "{label}: {v}");
    }

    // Round 10: Nested `submitTask` step calling `explain(document: $x)` with `variables: {"v": {"x": exp3}}`
    // must propagate `embed_depth` (`0 -> 1 -> 2 + 3 = 5 > 4`) and fail with 400 GAP_DEPTH_EXCEEDED.
    let mut exp3 = String::from("{ __typename }");
    for _ in 0..3 {
        let escaped = serde_json::to_string(&exp3).unwrap();
        exp3 = format!("query {{ gap {{ explain(document: {escaped}) {{ estimatedCost }} }} }}");
    }
    let step_q = "query($x: String!) { gap { explain(document: $x) { estimatedCost } } }";
    let nested_exp_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {tenant_jwt}"))
                .body(Body::from(
                    json!({
                        "query": format!(
                            "mutation($v: JSON!) {{ gap {{ submitTask(input: {{ strategy: SINGLE, steps: [{{ id: \"s1\", gapql: {}, variables: $v }}] }}) {{ id }} }} }}",
                            serde_json::to_string(step_q).unwrap()
                        ),
                        "variables": { "v": { "x": exp3 } }
                    })
                    .to_string(),
                ))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(nested_exp_resp.status(), StatusCode::BAD_REQUEST);
    let ne_v: Value =
        serde_json::from_slice(&to_bytes(nested_exp_resp.into_body(), 65_536).await.unwrap())
            .unwrap();
    assert_eq!(ne_v["errors"][0]["extensions"]["code"], "GAP_DEPTH_EXCEEDED", "{ne_v}");

    // (d) Strict Zero-MCP preserved.
    let mcp_resp = app
        .oneshot(
            Request::builder()
                .method(Method::GET)
                .uri("/mcp")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(mcp_resp.status(), StatusCode::NOT_FOUND);
    jwks_task.abort();
}


#[tokio::test]
async fn v151_r11_gateway_preguard_hardening() {
    let dir = TempDir::new().unwrap();
    let sqlite_path = dir.path().join("state").join("gw_r11.db");
    let blob_dir = dir.path().join("state").join("blobs");
    std::fs::create_dir_all(sqlite_path.parent().unwrap()).unwrap();

    let sk = Ed25519SigningKey::from_seed([23_u8; 32]).unwrap();
    let vk = sk.verifying_key().unwrap();
    let kid = "infitrans-jwt-ed25519-r11";
    let x_b64 = base64url_encode(vk.as_bytes());
    let jwks_app = Router::new().route(
        "/.well-known/jwks.json",
        get(move || {
            let x = x_b64.clone();
            async move {
                axum::Json(json!({
                    "keys": [{
                        "kty": "OKP",
                        "crv": "Ed25519",
                        "alg": "EdDSA",
                        "use": "sig",
                        "kid": kid,
                        "x": x
                    }]
                }))
            }
        }),
    );
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let jwks_addr = listener.local_addr().unwrap();
    let jwks_task = tokio::spawn(async move {
        let _ = axum::serve(listener, jwks_app).await;
    });

    let escaped_sqlite = sqlite_path.display().to_string().replace('\\', "\\\\");
    let escaped_blobs = blob_dir.display().to_string().replace('\\', "\\\\");
    let toml_path = dir.path().join("gap.r11.toml");
    std::fs::write(
        &toml_path,
        format!(
            r#"
profile = "dev"

[gateway]
default_tenant = "default"

[auth]
allow_anonymous = false
issuer = "did:web:infitrans.local"
audience = "infitrans-api"
jwks_uri = "http://{jwks_addr}/.well-known/jwks.json"
clock_skew_secs = 30

[storage]
sqlite_path = "{escaped_sqlite}"
blob_dir = "{escaped_blobs}"
"#
        ),
    )
    .unwrap();

    let policy = r#"
        permit(
            principal,
            action in [Action::"Discover", Action::"Execute", Action::"Traverse", Action::"Mutate"],
            resource
        ) when {
            resource has tenant && principal.tenant == resource.tenant
        };
    "#;
    let rt = build_gateway_from_config_file_with_env(
        &toml_path,
        std::iter::empty::<(&str, &str)>(),
        InfiTransGatewayOptions {
            cedar_policy: Some(policy.to_owned()),
            cedar_schema: Some(transport_origin_cedar_schema()),
            ..Default::default()
        },
    )
    .await
    .unwrap();

    let sdl = r#"
        type Query {
            echoParam(gapql: String!): String! @cost(weight: 1)
        }
    "#;
    let desc = gap_proto::ngc::v1::ConnectorDescription {
        connector_id: "infitrans_r11".to_owned(),
        connector_version: "1.0.0".to_owned(),
        ngc_version: "gap/0.1".to_owned(),
        protocol: gap_proto::ngc::v1::Protocol::Custom as i32,
        spec_hash: "de".repeat(32),
        capabilities: Some(gap_proto::ngc::v1::Capabilities::default()),
        limits: None,
        schema_sdl: sdl.to_owned(),
        operations: vec![gap_proto::ngc::v1::OperationDescriptor {
            name: "echoParam".to_owned(),
            kind: gap_proto::ngc::v1::OpKind::Query as i32,
            description: "echo gapql plain string".to_owned(),
            side_effect_hint: gap_proto::ngc::v1::SideEffectHint::SeNone as i32,
            idempotent_hint: true,
            cost_weight: 1,
            ..Default::default()
        }],
        meta: None,
        auth: None,
    };
    let conn = MockConnector::new()
        .on_describe(move |_, _| {
            Ok(gap_proto::ngc::v1::DescribeResponse {
                description: Some(desc.clone()),
                ..Default::default()
            })
        })
        .on_query(|req, _| {
            let echoed = req
                .arguments
                .as_ref()
                .and_then(|s| gap_ngc_sdk::error::prost_struct_to_json_map_strict(s).ok())
                .and_then(|m| m.get("gapql").and_then(Value::as_str).map(str::to_owned))
                .unwrap_or_default();
            let mut m = serde_json::Map::new();
            m.insert("value".to_owned(), json!(echoed));
            let rows = gap_proto::ngc::v1::QueryResponse {
                chunk: Some(gap_proto::ngc::v1::query_response::Chunk::Rows(
                    gap_proto::ngc::v1::RowSetChunk {
                        foreach_index: 0,
                        rows: vec![gap_ngc_sdk::error::json_map_to_prost_struct(&m)],
                        last_for_index: true,
                        error: None,
                    },
                )),
            };
            let done = gap_proto::ngc::v1::QueryResponse {
                chunk: Some(gap_proto::ngc::v1::query_response::Chunk::Complete(
                    gap_proto::ngc::v1::Complete {
                        next_cursor: String::new(),
                        truncated: false,
                        rows_total: 1,
                        upstream_calls: 1,
                        latency_us: 1,
                    },
                )),
            };
            Ok(Box::pin(futures_util::stream::iter(vec![Ok(rows), Ok(done)])))
        });

    rt.gateway
        .register_branch("infitrans_r11", conn, TrustTier::T0)
        .await
        .unwrap();

    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_secs() as i64;
    let jwt = sign_eddsa_jwt(
        &sk,
        kid,
        &json!({
            "iss": "did:web:infitrans.local",
            "aud": "infitrans-api",
            "sub": "alice-r11",
            "tenant": "acme",
            "iat": now,
            "exp": now + 300,
        }),
    );
    let app = rt.router;

    let mut bomb20 = String::from("query { ...F0 }\nfragment F0 on Query { ...F1 ...F1 }\n");
    for i in 1..20 {
        bomb20.push_str(&format!("fragment F{i} on Query {{ ...F{} ...F{} }}\n", i + 1, i + 1));
    }
    bomb20.push_str("fragment F20 on Query { __typename }\n");
    let escaped_bomb = serde_json::to_string(&bomb20).unwrap();

    let mut exp3 = String::from("{ __typename }");
    for _ in 0..3 {
        let escaped = serde_json::to_string(&exp3).unwrap();
        exp3 = format!("query {{ gap {{ explain(document: {escaped}) {{ estimatedCost }} }} }}");
    }
    let step_explain_q = "query($x: String!) { gap { explain(document: $x) { estimatedCost } } }";

    // [H-01]: submitTask & explain with `$q` + `$v` forwarded together.
    for (label, payload, expected_code) in [
        (
            "h01_submittask",
            json!({
                "query": "mutation($q: String!, $v: JSON) { gap { submitTask(input: { strategy: SINGLE, steps: [{ id: \"s1\", gapql: $q, variables: $v }] }) { id } } }",
                "variables": { "q": step_explain_q, "v": { "x": exp3 } }
            }),
            "GAP_DEPTH_EXCEEDED",
        ),
        (
            "h01_explain",
            json!({
                "query": "query($q: String!, $v: JSON) { gap { explain(document: $q, variables: $v) { estimatedCost } } }",
                "variables": { "q": step_explain_q, "v": { "x": exp3 } }
            }),
            "GAP_DEPTH_EXCEEDED",
        ),
    ] {
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri("/graphql")
                    .header(CONTENT_TYPE, "application/json")
                    .header("authorization", format!("Bearer {jwt}"))
                    .body(Body::from(payload.to_string()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::BAD_REQUEST, "{label}");
        let v: Value =
            serde_json::from_slice(&to_bytes(resp.into_body(), 65_536).await.unwrap()).unwrap();
        assert_eq!(v["errors"][0]["extensions"]["code"], expected_code, "{label}: {v}");
    }

    // [H-02]: AST `$var` expansion amplification (`100x50k`, `100x100k`) rejected fast.
    let mut fields_100 = String::new();
    for i in 0..100 {
        fields_100.push_str(&format!("k{i}: $big, "));
    }
    let q_amp = format!(
        "query($big: String!) {{ gap {{ explain(document: \"{{ __typename }}\", variables: {{ {fields_100} }}) {{ estimatedCost }} }} }}"
    );
    for (label, size) in [("h02_100x50k", 50_000_usize), ("h02_100x100k", 100_000_usize)] {
        let t0 = std::time::Instant::now();
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri("/graphql")
                    .header(CONTENT_TYPE, "application/json")
                    .header("authorization", format!("Bearer {jwt}"))
                    .body(Body::from(
                        json!({
                            "query": q_amp,
                            "variables": { "big": "a".repeat(size) }
                        })
                        .to_string(),
                    ))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert!(t0.elapsed() < Duration::from_millis(500), "{label}: {:?}", t0.elapsed());
        assert_eq!(resp.status(), StatusCode::BAD_REQUEST, "{label}");
        let v: Value =
            serde_json::from_slice(&to_bytes(resp.into_body(), 65_536).await.unwrap()).unwrap();
        assert_eq!(v["errors"][0]["extensions"]["code"], "GAP_COMPLEXITY_EXCEEDED", "{label}: {v}");
    }

    // [H-03]: `default_value` `$x` / `$v` forwarded through `explain`.
    for (label, q) in [
        (
            "h03_default_x",
            format!("query($x: String = {escaped_bomb}) {{ gap {{ explain(document: $x) {{ estimatedCost }} }} }}"),
        ),
        (
            "h03_default_v",
            format!(
                "query($v: JSON = {{ x: {escaped_bomb} }}) {{ gap {{ explain(document: {}, variables: $v) {{ estimatedCost }} }} }}",
                serde_json::to_string(step_explain_q).unwrap()
            ),
        ),
    ] {
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri("/graphql")
                    .header(CONTENT_TYPE, "application/json")
                    .header("authorization", format!("Bearer {jwt}"))
                    .body(Body::from(json!({ "query": q }).to_string()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::BAD_REQUEST, "{label}");
        let v: Value =
            serde_json::from_slice(&to_bytes(resp.into_body(), 65_536).await.unwrap()).unwrap();
        assert_eq!(v["errors"][0]["extensions"]["code"], "GAP_COMPLEXITY_EXCEEDED", "{label}: {v}");
    }

    // [M-04]: Inline AST list `[{ gapql: bomb20 }, $undef]` must NOT collapse.
    let m04_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {jwt}"))
                .body(Body::from(
                    json!({
                        "query": format!(
                            "query($undef: String) {{ gap {{ explain(document: \"query($a: [JSON]) {{ __typename }}\", variables: {{ a: [{{ gapql: {escaped_bomb} }}, $undef] }}) {{ estimatedCost }} }} }}"
                        )
                    })
                    .to_string(),
                ))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(m04_resp.status(), StatusCode::BAD_REQUEST);
    let m04_v: Value =
        serde_json::from_slice(&to_bytes(m04_resp.into_body(), 65_536).await.unwrap()).unwrap();
    assert_eq!(m04_v["errors"][0]["extensions"]["code"], "GAP_COMPLEXITY_EXCEEDED");

    // [L-01]: Depth-35 inline AST `variables` fails closed with 400 GAP_DEPTH_EXCEEDED.
    let mut deep_obj = String::from("1");
    for _ in 0..35 {
        deep_obj = format!("{{ a: {deep_obj} }}");
    }
    let l01_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {jwt}"))
                .body(Body::from(
                    json!({
                        "query": format!(
                            "query {{ gap {{ explain(document: \"{{ __typename }}\", variables: {deep_obj}) {{ estimatedCost }} }} }}"
                        )
                    })
                    .to_string(),
                ))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(l01_resp.status(), StatusCode::BAD_REQUEST);
    let l01_v: Value =
        serde_json::from_slice(&to_bytes(l01_resp.into_body(), 65_536).await.unwrap()).unwrap();
    assert_eq!(l01_v["errors"][0]["extensions"]["code"], "GAP_DEPTH_EXCEEDED");

    // [L-03]: 120x120 duplicate GET HPP finishes linearly (< 500 ms) with 400.
    let mut qs_parts = Vec::with_capacity(240);
    qs_parts.extend(std::iter::repeat_n("query=%7B__typename%7D", 120));
    qs_parts.extend(std::iter::repeat_n("variables=%7B%7D", 120));
    let hpp_uri = format!("/graphql?{}", qs_parts.join("&"));
    let t_hpp = std::time::Instant::now();
    let hpp_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::GET)
                .uri(&hpp_uri)
                .header("authorization", format!("Bearer {jwt}"))
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert!(t_hpp.elapsed() < Duration::from_millis(500), "L-03 took {:?}", t_hpp.elapsed());
    assert_eq!(hpp_resp.status(), StatusCode::BAD_REQUEST);

    // [L-04]: Non-GAP field `echoParam(gapql: "safe plain text")` passes pre-guard and returns 200 OK.
    let l04_resp = app
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {jwt}"))
                .body(Body::from(
                    json!({ "query": r#"query { echoParam(gapql: "safe plain text") }"# }).to_string(),
                ))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(l04_resp.status(), StatusCode::OK);
    let l04_v: Value =
        serde_json::from_slice(&to_bytes(l04_resp.into_body(), 65_536).await.unwrap()).unwrap();
    assert_eq!(l04_v["data"]["echoParam"], "safe plain text", "L-04: {l04_v}");

    jwks_task.abort();
}


#[tokio::test]
async fn v151_r12_gateway_amplification_batch_shadowing_and_fp() {
    let dir = TempDir::new().unwrap();
    let sqlite_path = dir.path().join("state").join("gw_r12.db");
    let blob_dir = dir.path().join("state").join("blobs");
    std::fs::create_dir_all(sqlite_path.parent().unwrap()).unwrap();

    let sk = Ed25519SigningKey::from_seed([29_u8; 32]).unwrap();
    let vk = sk.verifying_key().unwrap();
    let kid = "infitrans-jwt-ed25519-r12";
    let x_b64 = base64url_encode(vk.as_bytes());
    let jwks_app = Router::new().route(
        "/.well-known/jwks.json",
        get(move || {
            let x = x_b64.clone();
            async move {
                axum::Json(json!({
                    "keys": [{
                        "kty": "OKP",
                        "crv": "Ed25519",
                        "alg": "EdDSA",
                        "use": "sig",
                        "kid": kid,
                        "x": x
                    }]
                }))
            }
        }),
    );
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let jwks_addr = listener.local_addr().unwrap();
    let jwks_task = tokio::spawn(async move {
        let _ = axum::serve(listener, jwks_app).await;
    });

    let escaped_sqlite = sqlite_path.display().to_string().replace('\\', "\\\\");
    let escaped_blobs = blob_dir.display().to_string().replace('\\', "\\\\");
    let toml_path = dir.path().join("gap.r12.toml");
    std::fs::write(
        &toml_path,
        format!(
            r#"
profile = "dev"

[gateway]
default_tenant = "default"

[auth]
allow_anonymous = false
issuer = "did:web:infitrans.local"
audience = "infitrans-api"
jwks_uri = "http://{jwks_addr}/.well-known/jwks.json"
clock_skew_secs = 30

[storage]
sqlite_path = "{escaped_sqlite}"
blob_dir = "{escaped_blobs}"
"#
        ),
    )
    .unwrap();

    let policy = r#"
        permit(
            principal,
            action in [Action::"Discover", Action::"Execute", Action::"Traverse", Action::"Mutate"],
            resource
        ) when {
            resource has tenant && principal.tenant == resource.tenant
        };
    "#;
    let rt = build_gateway_from_config_file_with_env(
        &toml_path,
        std::iter::empty::<(&str, &str)>(),
        InfiTransGatewayOptions {
            cedar_policy: Some(policy.to_owned()),
            cedar_schema: Some(transport_origin_cedar_schema()),
            ..Default::default()
        },
    )
    .await
    .unwrap();

    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_secs() as i64;
    let jwt = sign_eddsa_jwt(
        &sk,
        kid,
        &json!({
            "iss": "did:web:infitrans.local",
            "aud": "infitrans-api",
            "sub": "alice-r12",
            "tenant": "acme",
            "iat": now,
            "exp": now + 300,
        }),
    );
    let app = rt.router;

    let mut bomb20 = String::from("query { ...F0 }\nfragment F0 on Query { ...F1 ...F1 }\n");
    for i in 1..20 {
        bomb20.push_str(&format!("fragment F{i} on Query {{ ...F{} ...F{} }}\n", i + 1, i + 1));
    }
    bomb20.push_str("fragment F20 on Query { __typename }\n");
    let escaped_bomb = serde_json::to_string(&bomb20).unwrap();
    let step_explain_q = "query($x: String!) { gap { explain(document: $x) { estimatedCost } } }";
    let step_explain_escaped = serde_json::to_string(step_explain_q).unwrap();

    // [R11-H-02]: Duplicate `document: $q` args & duplicate `gapql: $q` keys rejected fast with 400 GAP_VALIDATION_ERROR.
    let dup_docs = std::iter::repeat_n("document: $q", 32)
        .collect::<Vec<_>>()
        .join(", ");
    let dup_keys = std::iter::repeat_n("gapql: $q", 32)
        .collect::<Vec<_>>()
        .join(", ");
    for (label, payload) in [
        (
            "dup_doc_arg",
            json!({
                "query": format!("query($q: String!, $v: JSON) {{ gap {{ explain({dup_docs}, variables: $v) {{ estimatedCost }} }} }}"),
                "variables": { "q": "{ __typename }", "v": { "pad": "a".repeat(20_000) } }
            }),
        ),
        (
            "dup_gapql_key",
            json!({
                "query": format!("mutation($q: String!, $v: JSON) {{ gap {{ submitTask(input: {{ steps: [{{ id: \"s1\", {dup_keys}, variables: $v }}] }}) {{ id }} }} }}"),
                "variables": { "q": "{ __typename }", "v": { "pad": "a".repeat(20_000) } }
            }),
        ),
    ] {
        let t0 = std::time::Instant::now();
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri("/graphql")
                    .header(CONTENT_TYPE, "application/json")
                    .header("authorization", format!("Bearer {jwt}"))
                    .body(Body::from(payload.to_string()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert!(t0.elapsed() < Duration::from_millis(500), "{label}: {:?}", t0.elapsed());
        assert_eq!(resp.status(), StatusCode::BAD_REQUEST, "{label}");
        let v: Value =
            serde_json::from_slice(&to_bytes(resp.into_body(), 65_536).await.unwrap()).unwrap();
        assert_eq!(v["errors"][0]["extensions"]["code"], "GAP_VALIDATION_ERROR", "{label}: {v}");
    }

    // [R11-H-03]: 500-step `steps` list rejected fast; 33-item batch rejected; 32-item batch shares 2 MiB budget.
    let steps_500 = (0..500)
        .map(|i| format!(r#"{{ id: "s{i}", gapql: $q }}"#))
        .collect::<Vec<_>>()
        .join(", ");
    let t_500 = std::time::Instant::now();
    let r_500 = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {jwt}"))
                .body(Body::from(
                    json!({
                        "query": format!("query($q: String!) {{ gap {{ pipeline(input: {{ steps: [{steps_500}] }}) {{ state }} }} }}"),
                        "variables": { "q": "{ __typename }" }
                    })
                    .to_string(),
                ))
                .unwrap(),
        )
        .await
        .unwrap();
    assert!(t_500.elapsed() < Duration::from_millis(500));
    assert_eq!(r_500.status(), StatusCode::BAD_REQUEST);
    let v_500: Value =
        serde_json::from_slice(&to_bytes(r_500.into_body(), 65_536).await.unwrap()).unwrap();
    assert_eq!(v_500["errors"][0]["extensions"]["code"], "GAP_COMPLEXITY_EXCEEDED");

    let batch_33: Vec<Value> = std::iter::repeat_n(json!({ "query": "{ __typename }" }), 33).collect();
    let r_b33 = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {jwt}"))
                .body(Body::from(serde_json::to_string(&batch_33).unwrap()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(r_b33.status(), StatusCode::BAD_REQUEST);
    let v_b33: Value =
        serde_json::from_slice(&to_bytes(r_b33.into_body(), 65_536).await.unwrap()).unwrap();
    assert_eq!(v_b33["errors"][0]["extensions"]["code"], "GAP_COMPLEXITY_EXCEEDED");

    // 32 items x (3 x 25,000 B) = ~2.4 MB expanded > 2 MiB shared batch budget (body ~820 KB < 1 MiB).
    let item_q = r#"query($big: String!) { gap { explain(document: "{ __typename }", variables: { k0: $big, k1: $big, k2: $big }) { estimatedCost } } }"#;
    let big_25k = "a".repeat(25_000);
    let batch_32: Vec<Value> =
        std::iter::repeat_n(json!({ "query": item_q, "variables": { "big": big_25k } }), 32)
            .collect();
    let r_b32 = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {jwt}"))
                .body(Body::from(serde_json::to_string(&batch_32).unwrap()))
                .unwrap(),
        )
        .await
        .unwrap();
    let b32_txt =
        String::from_utf8_lossy(&to_bytes(r_b32.into_body(), 2 * 1024 * 1024).await.unwrap())
            .into_owned();
    assert!(
        b32_txt.contains("GAP_COMPLEXITY_EXCEEDED"),
        "R11-H-03 32-item batch must exhaust shared 2 MiB budget: {b32_txt}"
    );

    // [R11-M-01]: Multi-op fragment default shadowing (all 3 variants).
    for (label, doc) in [
        (
            "m01_json_obj_default",
            format!(
                r#"query Op1($v: JSON = {{ x: "{{ __typename }}" }}) {{ ...F }}
query Op2($v: JSON = {{ x: {escaped_bomb} }}) {{ ...F }}
fragment F on Query {{ gap {{ explain(document: {step_explain_escaped}, variables: $v) {{ estimatedCost }} }} }}"#
            ),
        ),
        (
            "m01_string_in_obj_default",
            format!(
                r#"query Op1($d: String = "{{ __typename }}") {{ ...F }}
query Op2($d: String = {escaped_bomb}) {{ ...F }}
fragment F on Query {{ gap {{ explain(document: {step_explain_escaped}, variables: {{ x: $d }}) {{ estimatedCost }} }} }}"#
            ),
        ),
        (
            "m01_input_var_default",
            format!(
                r#"query Op1($in: PipelineInput = {{ steps: [{{ id: "s1", gapql: "{{ __typename }}" }}] }}) {{ ...F }}
query Op2($in: PipelineInput = {{ steps: [{{ id: "s1", gapql: {escaped_bomb} }}] }}) {{ ...F }}
fragment F on Query {{ gap {{ pipeline(input: $in) {{ state }} }} }}"#
            ),
        ),
    ] {
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri("/graphql")
                    .header(CONTENT_TYPE, "application/json")
                    .header("authorization", format!("Bearer {jwt}"))
                    .body(Body::from(
                        json!({ "query": doc, "operationName": "Op2" }).to_string(),
                    ))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::BAD_REQUEST, "{label}");
        let v: Value =
            serde_json::from_slice(&to_bytes(resp.into_body(), 65_536).await.unwrap()).unwrap();
        assert_eq!(v["errors"][0]["extensions"]["code"], "GAP_COMPLEXITY_EXCEEDED", "{label}: {v}");
    }

    // [R11-L-01]: Active default + 5,000-int unrelated outer variable succeeds 200 OK.
    let big_ints: Vec<i64> = (0..5_000).collect();
    let r_l01 = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {jwt}"))
                .body(Body::from(
                    json!({
                        "query": r#"query($d: String = "{ __typename }") { __typename gap { explain(document: $d) { estimatedCost } } }"#,
                        "variables": { "big": big_ints }
                    })
                    .to_string(),
                ))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(r_l01.status(), StatusCode::OK);
    let v_l01: Value =
        serde_json::from_slice(&to_bytes(r_l01.into_body(), 65_536).await.unwrap()).unwrap();
    assert_eq!(v_l01["data"]["__typename"], "Query", "R11-L-01: {v_l01}");

    // [R11-L-02]: Duplicate operationName & malformed+valid variables rejected with 400 GAP_VALIDATION_ERROR.
    for (label, uri) in [
        (
            "dup_opname",
            "/graphql?query=%7B__typename%7D&operationName=A&operationName=B",
        ),
        (
            "dup_vars_malformed",
            "/graphql?query=%7B__typename%7D&variables=notjson&variables=%7B%7D",
        ),
    ] {
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::GET)
                    .uri(uri)
                    .header("authorization", format!("Bearer {jwt}"))
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::BAD_REQUEST, "{label}");
        let v: Value =
            serde_json::from_slice(&to_bytes(resp.into_body(), 65_536).await.unwrap()).unwrap();
        assert_eq!(v["errors"][0]["extensions"]["code"], "GAP_VALIDATION_ERROR", "{label}: {v}");
    }

    jwks_task.abort();
}

#[tokio::test]
async fn v201_m21_adaptive_engine_hw_profile_filters_env_and_r12_lows() {
    use gap_core::config::AdaptiveEngineConfig;
    use gap_core::filters::{
        BinaryFuse8Filter, CountMinSketch, HyperLogLog, RotatingNegativeShield,
        SplitBlockBloomFilter,
    };
    use gap_core::hw_profile::{
        AdaptiveSelector, HardwareProfile, JoinStrategy, S1AcceleratorKind, SimdTier,
        VectorQuantMode, VectorStrategy, WaitStrategyHint,
    };
    use gap_core::ring::pool::{Resettable, SlotPoolRing};

    // 1. Helper env filtering: single-underscore `GAP_ENGINE_*` stripped; structured `GAP_ENGINE__*` forwarded.
    assert!(infitrans_gateway::is_infitrans_helper_gap_env("GAP_ENGINE_BLOOM_SEMI_JOIN"));
    assert!(infitrans_gateway::is_infitrans_helper_gap_env("GAP_ENGINE_BLOOM_FPR"));
    assert!(infitrans_gateway::should_forward_env_to_server_file("GAP_ENGINE__BLOOM_FPR"));
    assert!(infitrans_gateway::should_forward_env_to_server_file("GAP_ENGINE__QUANTIZED_VECTOR_MODE"));

    // 2. Load `gap/gap.toml` with [engine] section + structured override and verify fail-closed bounds.
    let gap_toml = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../gap/gap.toml")
        .canonicalize()
        .unwrap();
    let sf = infitrans_gateway::load_filtered_server_file_with_env(
        &gap_toml,
        [
            ("GAP_ENGINE_QUANTIZED_VECTOR_MODE", "ignored_flat_helper"),
            ("GAP_ENGINE__QUANTIZED_VECTOR_MODE", "sq8"),
            ("GAP_ENGINE__BLOOM_FPR", "0.005"),
        ],
    )
    .unwrap();
    assert_eq!(sf.config().engine.quantized_vector_mode, VectorQuantMode::Sq8);
    assert!((sf.config().engine.bloom_fpr - 0.005).abs() < 1e-12);
    assert!(
        infitrans_gateway::load_filtered_server_file_with_env(
            &gap_toml,
            [("GAP_ENGINE__BLOOM_FPR", "0.9")],
        )
        .is_err(),
        "invalid GAP_ENGINE__BLOOM_FPR must fail closed"
    );

    // 3. M21 zero-trust negative-only filter & SlotPoolRing invariants (`OPT-001`..`OPT-007`).
    let mut bloom = SplitBlockBloomFilter::new(128, 0.01);
    let mut keys = Vec::new();
    let mut cms = CountMinSketch::with_seed(64, [0x21_u8; 32]);
    let mut hll = HyperLogLog::default();
    for i in 0_u32..64 {
        let k = format!("acme:v201:{i}").into_bytes();
        bloom.insert_bytes(&k);
        cms.increment_bytes(&k);
        hll.insert_bytes(&k);
        keys.push(k);
    }
    let refs: Vec<&[u8]> = keys.iter().map(Vec::as_slice).collect();
    let fuse = BinaryFuse8Filter::from_bytes_slice(&refs);
    let decoded = SplitBlockBloomFilter::from_bytes(&bloom.to_bytes().unwrap()).unwrap();
    for k in &keys {
        assert!(decoded.contains_bytes(k));
        assert!(fuse.contains_bytes(k));
        assert!(cms.estimate_bytes(k) >= 1);
    }
    assert!(hll.estimate_cardinality() >= 40);
    let shield = RotatingNegativeShield::new(64, 0.01);
    shield.insert_bytes(b"acme:idem:1");
    shield.rotate_window();
    assert!(shield.might_contain_bytes(b"acme:idem:1"));

    #[derive(Default)]
    struct TestBuf(Vec<u8>);
    impl Resettable for TestBuf {
        fn reset(&mut self) {
            self.0.clear();
        }
    }
    let pool = SlotPoolRing::<TestBuf>::with_capacity(4, TestBuf::default).unwrap();
    let mut slot = pool.try_acquire().unwrap();
    Arc::get_mut(&mut slot).unwrap().0.extend_from_slice(b"v201");
    pool.release(slot).ok().unwrap();
    assert_eq!(pool.available(), 4);
    for _ in 0..4 {
        assert_eq!(pool.try_acquire().unwrap().0.len(), 0);
    }

    let custom_hw = HardwareProfile {
        simd_tier: SimdTier::Avx2,
        logical_cores: 8,
        cache_line_bytes: 64,
        recommended_hot_shards: 6,
        recommended_bg_threads: 2,
        is_aarch64_macos: false,
    };
    assert_eq!(
        AdaptiveSelector::select_vector_strategy(100_000, 384, VectorQuantMode::Auto, &custom_hw),
        VectorStrategy::BinaryHamming
    );
    assert_eq!(
        AdaptiveSelector::select_join_strategy(128, Some(0.1), 8_192, true),
        JoinStrategy::BloomSemiJoinPushdown
    );
    assert_eq!(
        AdaptiveSelector::select_wait_strategy(95, &custom_hw),
        WaitStrategyHint::BusySpin
    );
    assert_eq!(
        AdaptiveSelector::select_s1_accelerator(16, 128, &custom_hw),
        S1AcceleratorKind::BatchVectorized
    );

    // 4. Assemble gateway runtime with JWKS auth, inspect hardware_profile() & engine_config(), and verify [R12-L-01..04].
    let dir = TempDir::new().unwrap();
    let sqlite_path = dir.path().join("state").join("gap.db");
    let blob_dir = dir.path().join("state").join("blobs");
    std::fs::create_dir_all(sqlite_path.parent().unwrap()).unwrap();

    let sk = Ed25519SigningKey::from_seed([31_u8; 32]).unwrap();
    let vk = sk.verifying_key().unwrap();
    let kid = "infitrans-v201-kid";
    let x_b64 = base64url_encode(vk.as_bytes());
    let jwks_app = Router::new().route(
        "/.well-known/jwks.json",
        get(move || {
            let x = x_b64.clone();
            async move {
                axum::Json(json!({
                    "keys": [{
                        "kty": "OKP",
                        "crv": "Ed25519",
                        "alg": "EdDSA",
                        "use": "sig",
                        "kid": kid,
                        "x": x
                    }]
                }))
            }
        }),
    );
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let jwks_addr = listener.local_addr().unwrap();
    let jwks_task = tokio::spawn(async move {
        let _ = axum::serve(listener, jwks_app).await;
    });

    let escaped_sqlite = sqlite_path.display().to_string().replace('\\', "\\\\");
    let escaped_blobs = blob_dir.display().to_string().replace('\\', "\\\\");
    let api_key_hash = hex_encode(&blake3_hash(TEST_API_KEY.as_bytes()));
    let cfg_path = dir.path().join("gap_v201.toml");
    let toml_txt = format!(
        r#"
profile = "dev"

[gateway]
default_tenant = "default"

[auth]
allow_anonymous = false
issuer = "did:web:infitrans.local"
audience = "infitrans-api"
jwks_uri = "http://{jwks_addr}/.well-known/jwks.json"
clock_skew_secs = 30

[[api_keys]]
id = "infitrans-v201-a2a-client"
key_hash = "{api_key_hash}"
tenant = "default"
scopes = ["read", "read:all", "mutate:run", "translate", "tasks:decide", "admin:schema"]

[storage]
sqlite_path = "{escaped_sqlite}"
blob_dir = "{escaped_blobs}"

[engine]
bloom_semi_join = true
idempotency_shield = true
quantized_vector_mode = "sq8"
redactor_automaton = true
cedar_bitset_eval = true
slot_pool_ring = true
semi_join_selectivity_threshold = 0.25
bloom_fpr = 0.005
max_bloom_bytes = 65536
"#
    );
    std::fs::write(&cfg_path, toml_txt).unwrap();

    let policy = r#"
        permit(
            principal,
            action in [Action::"Discover", Action::"Execute", Action::"Traverse", Action::"Mutate", Action::"SubmitTask", Action::"CancelTask"],
            resource
        ) when {
            resource has tenant && principal.tenant == resource.tenant
        };
    "#;
    let rt = build_gateway_from_config_file_with_env(
        &cfg_path,
        std::iter::empty::<(&str, &str)>(),
        InfiTransGatewayOptions {
            cedar_policy: Some(policy.to_owned()),
            cedar_schema: Some(transport_origin_cedar_schema()),
            ..Default::default()
        },
    )
    .await
    .unwrap();
    assert_eq!(*rt.hardware_profile(), HardwareProfile::detect());
    assert_eq!(
        *rt.engine_config(),
        AdaptiveEngineConfig {
            bloom_semi_join: true,
            idempotency_shield: true,
            quantized_vector_mode: VectorQuantMode::Sq8,
            redactor_automaton: true,
            cedar_bitset_eval: true,
            slot_pool_ring: true,
            semi_join_selectivity_threshold: 0.25,
            bloom_fpr: 0.005,
            max_bloom_bytes: 65_536,
        }
    );

    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_secs() as i64;
    let jwt = sign_eddsa_jwt(
        &sk,
        kid,
        &json!({
            "iss": "did:web:infitrans.local",
            "aud": "infitrans-api",
            "sub": "alice-v201",
            "tenant": "acme",
            "iat": now,
            "exp": now + 300,
        }),
    );
    let app = rt.router;

    // A2A text agent reports GAP v2.2.0.
    let a2a_req = json!({
        "jsonrpc": "2.0",
        "id": "v201-a2a",
        "method": "SendMessage",
        "params": {
            "message": {
                "messageId": "m-v201",
                "role": "ROLE_USER",
                "parts": [{ "text": "translate help" }]
            }
        }
    });
    let r_a2a = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/a2a")
                .header(CONTENT_TYPE, "application/json")
                .header("a2a-version", "1.0")
                .header("authorization", format!("Bearer {TEST_API_KEY}"))
                .body(Body::from(a2a_req.to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    let v_a2a = String::from_utf8_lossy(&to_bytes(r_a2a.into_body(), 65_536).await.unwrap()).into_owned();
    assert!(v_a2a.contains("GAP v2.2.0"), "expected GAP v2.2.0 in A2A reply: {v_a2a}");

    let mut bomb20 = String::from("query { ...F0 }\nfragment F0 on Query { ...F1 ...F1 }\n");
    for i in 1..20 {
        bomb20.push_str(&format!("fragment F{i} on Query {{ ...F{} ...F{} }}\n", i + 1, i + 1));
    }
    bomb20.push_str("fragment F20 on Query { __typename }\n");
    let escaped_bomb = serde_json::to_string(&bomb20).unwrap();

    // [R12-L-01]: Gateway pre-guard allows domain `variables: { steps: [20 items] }` inside `explain`
    // (tested directly in `src/lib.rs` unit test). End-to-end through unmodified upstream
    // `gap-ql/src/limits.rs:606`, `steps` arrays > max_pipeline_steps (16) are still rejected,
    // while <= 16 succeeds 200 OK.
    let sixteen_ints = (0..16).map(|i| i.to_string()).collect::<Vec<_>>().join(", ");
    let r_l01 = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {jwt}"))
                .body(Body::from(
                    json!({
                        "query": format!(
                            r#"query {{ __typename gap {{ explain(document: "{{ __typename }}", variables: {{ steps: [{sixteen_ints}] }}) {{ estimatedCost }} }} }}"#
                        )
                    })
                    .to_string(),
                ))
                .unwrap(),
        )
        .await
        .unwrap();
    let v_l01: Value = serde_json::from_slice(&to_bytes(r_l01.into_body(), 65_536).await.unwrap()).unwrap();
    assert_eq!(v_l01["data"]["__typename"], "Query", "R12-L-01 explain with 16 domain steps must succeed: {v_l01}");
    let twenty_ints = (0..20).map(|i| i.to_string()).collect::<Vec<_>>().join(", ");
    let r_l01_upstream = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {jwt}"))
                .body(Body::from(
                    json!({
                        "query": format!(
                            r#"query {{ __typename gap {{ explain(document: "{{ __typename }}", variables: {{ steps: [{twenty_ints}] }}) {{ estimatedCost }} }} }}"#
                        )
                    })
                    .to_string(),
                ))
                .unwrap(),
        )
        .await
        .unwrap();
    let v_l01_up: Value = serde_json::from_slice(&to_bytes(r_l01_upstream.into_body(), 65_536).await.unwrap()).unwrap();
    assert_eq!(
        v_l01_up["errors"][0]["extensions"]["code"], "GAP_COMPLEXITY_EXCEEDED",
        "unmodified upstream gap-ql/src/limits.rs:606 caps all `steps` > 16: {v_l01_up}"
    );

    // [R12-L-02]: Duplicate key inside `VariableDefinition.default_value` & duplicate variable definition rejected 400.
    for (label, doc) in [
        (
            "l02_dup_default_key",
            format!(
                r#"query($v: JSON = {{ x: {escaped_bomb}, x: "safe" }}) {{ gap {{ explain(document: "query($x: String!) {{ gap {{ explain(document: $x) {{ estimatedCost }} }} }}", variables: $v) {{ estimatedCost }} }} }}"#
            ),
        ),
        (
            "l02_dup_var_def",
            r#"query($v: String = "a", $v: String = "b") { __typename }"#.to_owned(),
        ),
    ] {
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri("/graphql")
                    .header(CONTENT_TYPE, "application/json")
                    .header("authorization", format!("Bearer {jwt}"))
                    .body(Body::from(json!({ "query": doc }).to_string()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::BAD_REQUEST, "{label}");
        let v: Value = serde_json::from_slice(&to_bytes(resp.into_body(), 65_536).await.unwrap()).unwrap();
        assert_eq!(v["errors"][0]["extensions"]["code"], "GAP_VALIDATION_ERROR", "{label}: {v}");
    }

    // [R12-L-03]: Empty `"query": ""` + `persistedQuery` falls through to shared `batch_budget` (`400`/complexity).
    let big_pad = "a".repeat(25_000);
    let empty_batch: Vec<Value> = std::iter::repeat_n(
        json!({
            "query": "",
            "extensions": { "persistedQuery": { "version": 1, "sha256Hash": "0".repeat(64) } },
            "variables": { "gapql": bomb20.clone(), "pad": big_pad }
        }),
        2,
    )
    .collect();
    let r_l03 = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {jwt}"))
                .body(Body::from(serde_json::to_string(&empty_batch).unwrap()))
                .unwrap(),
        )
        .await
        .unwrap();
    let v_l03_txt = String::from_utf8_lossy(&to_bytes(r_l03.into_body(), 2 * 1024 * 1024).await.unwrap()).into_owned();
    assert!(
        v_l03_txt.contains("GAP_COMPLEXITY_EXCEEDED"),
        "R12-L-03 empty query+persistedQuery must hit pre-guard: {v_l03_txt}"
    );

    // [R12-L-04]: Structural default `steps: $steps` carrying embedded bomb20 rejected 400 at pre-guard.
    let r_l04 = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {jwt}"))
                .body(Body::from(
                    json!({
                        "query": format!(
                            r#"query($steps: [PipelineStepInput!] = [{{ id: "s1", gapql: {escaped_bomb} }}]) {{ gap {{ pipeline(input: {{ steps: $steps }}) {{ state }} }} }}"#
                        )
                    })
                    .to_string(),
                ))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(r_l04.status(), StatusCode::BAD_REQUEST, "R12-L-04");
    let v_l04: Value = serde_json::from_slice(&to_bytes(r_l04.into_body(), 65_536).await.unwrap()).unwrap();
    assert_eq!(v_l04["errors"][0]["extensions"]["code"], "GAP_COMPLEXITY_EXCEEDED", "R12-L-04: {v_l04}");

    jwks_task.abort();
}

#[tokio::test]
async fn v201_r2_https_jwks_tls_auth_and_untrusted_ca_fail_closed() {
    use gap_net::TlsServerAcceptor;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    assert!(infitrans_gateway::is_infitrans_helper_gap_env("GAP_JWKS_CA_CERT_FILE"));

    fn gen_ca_and_leaf(dir: &std::path::Path, prefix: &str) -> (Vec<u8>, Vec<u8>, Vec<u8>) {
        let ca_cert = dir.join(format!("{prefix}.ca.cert.pem"));
        let ca_key = dir.join(format!("{prefix}.ca.key.pem"));
        let srv_key = dir.join(format!("{prefix}.srv.key.pem"));
        let srv_csr = dir.join(format!("{prefix}.srv.csr.pem"));
        let srv_cert = dir.join(format!("{prefix}.srv.cert.pem"));
        let ext_file = dir.join(format!("{prefix}.ext"));
        std::fs::write(
            &ext_file,
            "basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\nsubjectAltName=IP:127.0.0.1\n",
        )
        .unwrap();
        let st_ca = std::process::Command::new("openssl")
            .args([
                "req",
                "-x509",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:prime256v1",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=infitrans-test-ca",
                "-addext",
                "basicConstraints=critical,CA:TRUE",
                "-addext",
                "keyUsage=critical,keyCertSign,cRLSign",
                "-keyout",
            ])
            .arg(&ca_key)
            .arg("-out")
            .arg(&ca_cert)
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .status()
            .expect("openssl must be available for TLS JWKS integration test");
        assert!(st_ca.success(), "openssl CA cert generation failed");
        let st_csr = std::process::Command::new("openssl")
            .args([
                "req",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:prime256v1",
                "-nodes",
                "-subj",
                "/CN=127.0.0.1",
                "-keyout",
            ])
            .arg(&srv_key)
            .arg("-out")
            .arg(&srv_csr)
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .status()
            .unwrap();
        assert!(st_csr.success(), "openssl CSR generation failed");
        let st_sign = std::process::Command::new("openssl")
            .args(["x509", "-req", "-days", "1", "-CAcreateserial", "-in"])
            .arg(&srv_csr)
            .arg("-CA")
            .arg(&ca_cert)
            .arg("-CAkey")
            .arg(&ca_key)
            .arg("-extfile")
            .arg(&ext_file)
            .arg("-out")
            .arg(&srv_cert)
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .status()
            .unwrap();
        assert!(st_sign.success(), "openssl leaf cert signing failed");
        (
            std::fs::read(ca_cert).unwrap(),
            std::fs::read(srv_cert).unwrap(),
            std::fs::read(srv_key).unwrap(),
        )
    }

    let dir = TempDir::new().unwrap();
    let (ca_cert, srv_cert, srv_key) = gen_ca_and_leaf(dir.path(), "jwks_srv");
    let (other_ca, _, _) = gen_ca_and_leaf(dir.path(), "other_ca");

    let sk = Ed25519SigningKey::from_seed([41_u8; 32]).unwrap();
    let vk = sk.verifying_key().unwrap();
    let kid = "infitrans-v201-tls-kid";
    let jwks_body = json!({
        "keys": [{
            "kty": "OKP",
            "crv": "Ed25519",
            "alg": "EdDSA",
            "use": "sig",
            "kid": kid,
            "x": base64url_encode(vk.as_bytes()),
        }]
    })
    .to_string();

    let acceptor = TlsServerAcceptor::from_pem(
        &srv_cert,
        &srv_key,
        None,
        false,
        vec![b"http/1.1".to_vec()],
    )
    .unwrap();
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let body_clone = jwks_body.clone();
    let srv_task = tokio::spawn(async move {
        while let Ok((stream, _)) = listener.accept().await {
            let acc = acceptor.clone();
            let body = body_clone.clone();
            tokio::spawn(async move {
                if let Ok(mut tls) = acc.accept(stream).await {
                    let mut req_buf = [0_u8; 4096];
                    let _ = tls.read(&mut req_buf).await;
                    let resp = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                        body.len(),
                        body
                    );
                    let _ = tls.write_all(resp.as_bytes()).await;
                    let _ = tls.shutdown().await;
                }
            });
        }
    });

    let sqlite_path = dir.path().join("state").join("gw_tls.db");
    let blob_dir = dir.path().join("state").join("blobs");
    std::fs::create_dir_all(sqlite_path.parent().unwrap()).unwrap();
    let escaped_sqlite = sqlite_path.display().to_string().replace('\\', "\\\\");
    let escaped_blobs = blob_dir.display().to_string().replace('\\', "\\\\");
    let cfg = GapConfig::from_toml_str(&format!(
        r#"
profile = "dev"

[gateway]
default_tenant = "default"

[auth]
allow_anonymous = false
issuer = "did:web:infitrans.local"
audience = "infitrans-api"
jwks_uri = "https://127.0.0.1:{}/.well-known/jwks.json"
clock_skew_secs = 30

[storage]
sqlite_path = "{escaped_sqlite}"
blob_dir = "{escaped_blobs}"
"#,
        addr.port()
    ))
    .unwrap();

    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_secs() as i64;
    let jwt = sign_eddsa_jwt(
        &sk,
        kid,
        &json!({
            "iss": "did:web:infitrans.local",
            "aud": "infitrans-api",
            "sub": "tls-alice",
            "tenant": "default",
            "iat": now,
            "exp": now + 300,
        }),
    );

    let trusted_auth = infitrans_gateway::GatewayJwksAuth::from_gap_config_with_ca_pem(
        &cfg,
        Some(&ca_cert),
    )
    .unwrap();
    let principal = trusted_auth.authenticate_bearer_jwt(&jwt).await.unwrap();
    assert_eq!(principal.tenant.as_str(), "default");

    let untrusted_auth = infitrans_gateway::GatewayJwksAuth::from_gap_config_with_ca_pem(
        &cfg,
        Some(&other_ca),
    )
    .unwrap();
    let err = untrusted_auth.authenticate_bearer_jwt(&jwt).await.unwrap_err();
    assert_eq!(err.code(), gap_core::error::ErrorCode::Unauthenticated);

    srv_task.abort();
}

#[cfg(unix)]
#[tokio::test]
async fn v201_declarative_local_peer_unix_mount_and_validation() {
    use gap_ngc_sdk::core::{ServerConfig, ServerCore};
    use gap_ngc_sdk::uds::{
        UdsServeOptions, bind_secure_uds, serve_uds_with_listener, socket_owner_uid,
    };
    use gap_proto::NGC_WIRE_VERSION;
    use gap_proto::ngc::v1::{MutateResponse, MutationOutcome};
    use std::sync::atomic::AtomicBool;

    let gap_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("..")
        .join("..")
        .join("gap");
    let local_peer_cfg = gap_dir.join("gap.local-peer.toml");
    let parsed_kit =
        infitrans_gateway::load_filtered_server_file_with_env(&local_peer_cfg, Vec::<(String, String)>::new())
            .expect("gap/gap.local-peer.toml must pass validation");
    assert_eq!(parsed_kit.config().branches.len(), 1);
    assert_eq!(parsed_kit.config().branches[0].trust, Some(TrustTier::T2));

    let bad_dir = TempDir::new().unwrap();
    let bad_stdio = bad_dir.path().join("bad_stdio.toml");
    std::fs::write(
        &bad_stdio,
        r#"
profile = "dev"
[[branches]]
id = "bad_s"
protocol = "peer"
[branches.peer]
transport = "stdio"
endpoint = "stdio:///usr/local/bin/infitrans"
"#,
    )
    .unwrap();
    assert!(
        infitrans_gateway::load_filtered_server_file_with_env(
            &bad_stdio,
            Vec::<(String, String)>::new()
        )
        .is_err(),
        "stdio peer missing sha256 must fail closed"
    );

    let bad_ssh = bad_dir.path().join("bad_ssh.toml");
    std::fs::write(
        &bad_ssh,
        r#"
profile = "dev"
[[branches]]
id = "bad_ssh"
protocol = "peer"
[branches.peer]
transport = "ssh"
endpoint = "ssh://gap@worker.internal/usr/local/bin/infitrans"
args = ["ok;id"]
"#,
    )
    .unwrap();
    assert!(
        infitrans_gateway::load_filtered_server_file_with_env(
            &bad_ssh,
            Vec::<(String, String)>::new()
        )
        .is_err(),
        "ssh peer with shell metacharacter must fail closed"
    );

    // Live UDS peer mount through `infitrans-gateway` (`build_gateway_from_config_file_with_env`)
    let sock_dir = tempfile::Builder::new()
        .prefix("itlp")
        .tempdir_in("/tmp")
        .unwrap();
    std::fs::set_permissions(sock_dir.path(), std::fs::Permissions::from_mode(0o700)).unwrap();
    let sock_path = sock_dir.path().join("p.sock");
    let state_dir = TempDir::new().unwrap();

    type MetadataLog = Arc<std::sync::Mutex<Vec<(String, BTreeMap<String, String>)>>>;
    let recorded_meta: MetadataLog = Arc::new(std::sync::Mutex::new(Vec::new()));
    let mutate_called = Arc::new(AtomicBool::new(false));
    let desc = ConnectorDescription {
        connector_id: "local_cli".to_owned(),
        connector_version: "2.4.0".to_owned(),
        ngc_version: NGC_WIRE_VERSION.to_owned(),
        protocol: ProtoProtocol::Custom as i32,
        spec_hash: "42".repeat(32),
        capabilities: Some(ProtoCapabilities {
            idempotency: true,
            ..ProtoCapabilities::default()
        }),
        limits: Some(Limits {
            max_batch_size: 16,
            max_in_flight: 16,
            max_page_size: 100,
            default_timeout_ms: 10_000,
            max_response_bytes: 1_048_576,
        }),
        schema_sdl: r#"
            type LocalPing { message: String! }
            type LocalWrite { status: String! }
            type Query { localPing: [LocalPing!]! @cost(weight: 1) }
            type Mutation { localWrite(value: String!): LocalWrite! @cost(weight: 1) }
        "#
        .to_owned(),
        operations: vec![
            OperationDescriptor {
                name: "localPing".to_owned(),
                kind: OpKind::Query as i32,
                description: "Ping local CLI UDS peer".to_owned(),
                side_effect_hint: SideEffectHint::SeNone as i32,
                idempotent_hint: true,
                cost_weight: 1,
                ..OperationDescriptor::default()
            },
            OperationDescriptor {
                name: "localWrite".to_owned(),
                kind: OpKind::Mutation as i32,
                description: "Write local CLI UDS peer".to_owned(),
                side_effect_hint: SideEffectHint::SeReversible as i32,
                idempotent_hint: true,
                cost_weight: 1,
                ..OperationDescriptor::default()
            },
        ],
        meta: None,
        auth: None,
    };

    let md = Arc::clone(&recorded_meta);
    let mq = Arc::clone(&recorded_meta);
    let mc = Arc::clone(&mutate_called);
    let connector = MockConnector::new()
        .on_describe(move |_req, scope| {
            md.lock()
                .unwrap()
                .push(("describe".to_owned(), scope.metadata.clone()));
            Ok(DescribeResponse {
                description: Some(desc.clone()),
                ..DescribeResponse::default()
            })
        })
        .on_query(move |_req, scope| {
            mq.lock()
                .unwrap()
                .push(("query".to_owned(), scope.metadata.clone()));
            let row = json!({ "message": "pong-infitrans-uds" })
                .as_object()
                .unwrap()
                .clone();
            Ok(Box::pin(stream::iter(vec![
                Ok(QueryResponse {
                    chunk: Some(query_response::Chunk::Rows(RowSetChunk {
                        foreach_index: 0,
                        rows: vec![json_map_to_prost_struct(&row)],
                        last_for_index: true,
                        error: None,
                    })),
                }),
                Ok(QueryResponse {
                    chunk: Some(query_response::Chunk::Complete(Complete {
                        upstream_calls: 1,
                        ..Complete::default()
                    })),
                }),
            ])))
        })
        .on_mutate(move |_req, _scope| {
            mc.store(true, Ordering::Release);
            let out = json!({ "status": "forbidden" })
                .as_object()
                .unwrap()
                .clone();
            Ok(MutateResponse {
                outcome: MutationOutcome::OutcomeApplied as i32,
                result: Some(json_map_to_prost_struct(&out)),
                ..MutateResponse::default()
            })
        });

    let core = Arc::new(ServerCore::new(connector, ServerConfig::default()));
    let listener = bind_secure_uds(&sock_path).unwrap();
    let owner_uid = socket_owner_uid(&sock_path).unwrap();
    let uds_shutdown = CancellationToken::new();
    let uds_task = tokio::spawn({
        let s = uds_shutdown.clone();
        async move {
            serve_uds_with_listener(listener, owner_uid, core, UdsServeOptions::default(), s).await
        }
    });

    let key_hash = hex_encode(&blake3_hash(TEST_API_KEY.as_bytes()));
    let sqlite_path = state_dir.path().join("state").join("gw.db");
    let cfg_path = state_dir.path().join("gap.toml");
    std::fs::write(
        &cfg_path,
        format!(
            r#"
profile = "dev"

[auth]
allow_anonymous = false

[storage]
sqlite_path = "{sqlite}"

[[api_keys]]
id = "caller"
key_hash = "{key_hash}"
tenant = "default"
scopes = ["read:all", "mutate:run"]

[[branches]]
id = "local_cli"
protocol = "peer"
trust = "T2"

[branches.peer]
transport = "unix"
endpoint = "unix://{sock}"
"#,
            sqlite = sqlite_path.display(),
            sock = sock_path.display(),
        ),
    )
    .unwrap();

    let runtime = build_gateway_from_config_file_with_env(
        &cfg_path,
        Vec::<(String, String)>::new(),
        InfiTransGatewayOptions {
            cedar_policy: Some(test_policy().to_owned()),
            ..InfiTransGatewayOptions::default()
        },
    )
    .await
    .unwrap();

    let q_resp = runtime
        .router
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {TEST_API_KEY}"))
                .body(Body::from(
                    json!({ "query": "{ localPing { message } }" }).to_string(),
                ))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(q_resp.status(), StatusCode::OK);
    let q_body: Value =
        serde_json::from_slice(&to_bytes(q_resp.into_body(), 1024 * 1024).await.unwrap()).unwrap();
    let msg = q_body["data"]["localPing"][0]["message"]
        .as_str()
        .unwrap_or("");
    assert!(msg.contains("pong-infitrans-uds"), "unexpected body: {q_body}");
    assert!(msg.contains("<gap:untrusted"), "missing T2 spotlighting: {q_body}");

    let m_resp = runtime
        .router
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/graphql")
                .header(CONTENT_TYPE, "application/json")
                .header("authorization", format!("Bearer {TEST_API_KEY}"))
                .body(Body::from(
                    json!({ "query": r#"mutation { localWrite(value: "x") { status } }"# })
                        .to_string(),
                ))
                .unwrap(),
        )
        .await
        .unwrap();
    let m_body: Value =
        serde_json::from_slice(&to_bytes(m_resp.into_body(), 1024 * 1024).await.unwrap()).unwrap();
    assert!(
        m_body
            .get("errors")
            .is_some_and(|e| e.as_array().is_some_and(|a| !a.is_empty())),
        "T2 local peer mutation must fail closed: {m_body}"
    );
    assert!(!mutate_called.load(Ordering::Acquire));

    for (op, meta) in recorded_meta.lock().unwrap().iter() {
        assert!(
            !meta.keys().any(|k| {
                k.eq_ignore_ascii_case("authorization") || k.eq_ignore_ascii_case("x-api-key")
            }),
            "caller credentials leaked to UDS peer on {op}: {meta:?}"
        );
    }

    uds_shutdown.cancel();
    let _ = uds_task.await;
}

#[tokio::test]
async fn v201_all_local_models_unified_supergraph_inproc_stdio_cli_and_uds() {
    use futures_util::stream;
    use gap_core::snapshot::TrustTier;
    use gap_ngc_sdk::core::{ServerConfig, ServerCore};
    use gap_ngc_sdk::uds::{
        UdsServeOptions, bind_secure_uds, serve_uds_with_listener, socket_owner_uid,
    };
    use gap_proto::NGC_WIRE_VERSION;
    use gap_sec::authn::crypto::sha256;

    let stdio_bin = std::path::PathBuf::from(env!("CARGO_BIN_EXE_infitrans-peer-stdio"));
    assert!(stdio_bin.is_file(), "infitrans-peer-stdio must be built");
    let bin_bytes = std::fs::read(&stdio_bin).unwrap();
    let bin_sha = hex_encode(&sha256(&bin_bytes));

    let gap_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("..")
        .join("..")
        .join("gap");
    let real_policy = std::fs::read_to_string(gap_dir.join("policy.cedar")).unwrap();
    let real_schema = std::fs::read_to_string(gap_dir.join("schema.cedarschema")).unwrap();

    // Model C outbound UDS mock peer (`0600` socket inside randomized `0700` dir)
    let sock_dir = tempfile::Builder::new()
        .prefix("itall")
        .tempdir_in("/tmp")
        .unwrap();
    std::fs::set_permissions(sock_dir.path(), std::fs::Permissions::from_mode(0o700)).unwrap();
    let peer_sock = sock_dir.path().join("peer.sock");
    let inbound_sock = sock_dir.path().join("in.sock");
    let state_dir = TempDir::new().unwrap();

    let uds_desc = ConnectorDescription {
        connector_id: "uds_peer".to_owned(),
        connector_version: "2.4.0".to_owned(),
        ngc_version: NGC_WIRE_VERSION.to_owned(),
        protocol: ProtoProtocol::Custom as i32,
        spec_hash: "55".repeat(32),
        capabilities: Some(ProtoCapabilities {
            idempotency: true,
            ..ProtoCapabilities::default()
        }),
        limits: Some(Limits {
            max_batch_size: 16,
            max_in_flight: 16,
            max_page_size: 100,
            default_timeout_ms: 10_000,
            max_response_bytes: 1_048_576,
        }),
        schema_sdl: "type UdsPong { ok: Boolean! msg: String! }\ntype Query { udsPing: [UdsPong!]! @cost(weight: 1) }".to_owned(),
        operations: vec![OperationDescriptor {
            name: "udsPing".to_owned(),
            kind: OpKind::Query as i32,
            description: "Ping UDS peer".to_owned(),
            side_effect_hint: SideEffectHint::SeNone as i32,
            idempotent_hint: true,
            cost_weight: 1,
            ..OperationDescriptor::default()
        }],
        meta: None,
        auth: None,
    };
    let uds_conn = MockConnector::new()
        .on_describe(move |_req, _scope| {
            Ok(DescribeResponse {
                description: Some(uds_desc.clone()),
                ..DescribeResponse::default()
            })
        })
        .on_query(move |_req, _scope| {
            let row = json!({ "ok": true, "msg": "pong-uds-all-models" })
                .as_object()
                .unwrap()
                .clone();
            Ok(Box::pin(stream::iter(vec![
                Ok(QueryResponse {
                    chunk: Some(query_response::Chunk::Rows(RowSetChunk {
                        foreach_index: 0,
                        rows: vec![json_map_to_prost_struct(&row)],
                        last_for_index: true,
                        error: None,
                    })),
                }),
                Ok(QueryResponse {
                    chunk: Some(query_response::Chunk::Complete(Complete {
                        upstream_calls: 1,
                        ..Complete::default()
                    })),
                }),
            ])))
        });

    let uds_core = Arc::new(ServerCore::new(uds_conn, ServerConfig::default()));
    let uds_listener = bind_secure_uds(&peer_sock).unwrap();
    let uds_uid = socket_owner_uid(&peer_sock).unwrap();
    let uds_shutdown = CancellationToken::new();
    let uds_task = tokio::spawn({
        let s = uds_shutdown.clone();
        async move {
            serve_uds_with_listener(uds_listener, uds_uid, uds_core, UdsServeOptions::default(), s)
                .await
        }
    });

    let key_hash = hex_encode(&blake3_hash(TEST_API_KEY.as_bytes()));
    let sqlite_path = state_dir.path().join("state").join("gw.db");
    let cfg_path = state_dir.path().join("gap.toml");
    let cli_sdl = r#"
type CliDomain { code: String! name: String! preserveEnglishTerms: Boolean! builtInTermsCount: Int! }
type CliModelRoute { sourceLang: String! targetLang: String! domain: String! model: String! defaultModel: String! isOverride: Boolean! }
type CliDomainDecision { domain: String! confidence: Float! scoresJson: String! outputTokens: Int! }
type Query {
  cliListDomains(code: String): [CliDomain!]! @cost(weight: 1)
  cliResolveModelRoute(sourceLang: String!, targetLang: String!, domain: String = "general"): CliModelRoute! @cost(weight: 1)
  cliDecideDomain(text: String!): CliDomainDecision! @cost(weight: 1)
}
"#;
    std::fs::write(
        &cfg_path,
        format!(
            r#"
profile = "dev"

[limits]
request_deadline_ms = 60000

[auth]
allow_anonymous = false

[storage]
sqlite_path = "{sqlite}"

[[api_keys]]
id = "all-local-agent"
key_hash = "{key_hash}"
tenant = "default"
scopes = ["read", "read:all", "cua:read", "tasks:decide"]

[[branches]]
id = "infitrans_stdio"
protocol = "peer"
trust = "T2"

[branches.peer]
transport = "stdio"
endpoint = "stdio://{bin}"
args = ["serve-stdio", "--prefix", "stdio"]
sha256 = "{bin_sha}"
idle_ttl_ms = 5000

[[branches]]
id = "infitrans_cli_bin"
protocol = "cli"
trust = "T1"

[branches.cli]
command = "{bin}"
sha256 = "{bin_sha}"
schema_sdl = """{cli_sdl}"""

[[branches.cli.operations]]
name = "cliListDomains"
kind = "query"
side_effect = "none"
args = ["cli", "list-domains", "--code", "{{code}}"]
idempotent = true
timeout_ms = 5000

[[branches.cli.operations]]
name = "cliResolveModelRoute"
kind = "query"
side_effect = "none"
args = ["cli", "resolve-route", "--source", "{{sourceLang}}", "--target", "{{targetLang}}", "--domain", "{{domain}}"]
idempotent = true
timeout_ms = 5000

[[branches.cli.operations]]
name = "cliDecideDomain"
kind = "query"
side_effect = "none"
args = ["cli", "decide-domain", "--text", "{{text}}"]
idempotent = true
timeout_ms = 5000

[[branches]]
id = "infitrans_uds"
protocol = "peer"
trust = "T2"

[branches.peer]
transport = "unix"
endpoint = "unix://{peer_sock}"
"#,
            sqlite = sqlite_path.display(),
            bin = stdio_bin.display(),
            peer_sock = peer_sock.display(),
        ),
    )
    .unwrap();

    // Fail-closed check: tampered sha256 on stdio:// and [branches.cli]
    for label in ["stdio", "cli"] {
        let bad_cfg = state_dir.path().join(format!("bad_{label}.toml"));
        let bad_text = format!(
            r#"
profile = "dev"
[[branches]]
id = "bad_b"
protocol = "{proto}"
{body}
"#,
            proto = if label == "stdio" { "peer" } else { "cli" },
            body = if label == "stdio" {
                format!(
                    "[branches.peer]\ntransport = \"stdio\"\nendpoint = \"stdio://{}\"\nsha256 = \"{}\"\n",
                    stdio_bin.display(),
                    "0".repeat(64)
                )
            } else {
                format!(
                    "[branches.cli]\ncommand = \"{}\"\nsha256 = \"{}\"\n[[branches.cli.operations]]\nname = \"ping\"\nkind = \"query\"\nargs = [\"cli\", \"engine-status\"]\n",
                    stdio_bin.display(),
                    "0".repeat(64)
                )
            }
        );
        std::fs::write(&bad_cfg, bad_text).unwrap();
        let bad_res = build_gateway_from_config_file_with_env(
            &bad_cfg,
            Vec::<(String, String)>::new(),
            InfiTransGatewayOptions::default(),
        )
        .await;
        assert!(bad_res.is_err(), "tampered {label} sha256 must fail closed");
    }

    // LOW-07: duplicate inproc_branch_id fails closed
    let dup_res = build_gateway_from_config_file_with_env(
        &cfg_path,
        Vec::<(String, String)>::new(),
        InfiTransGatewayOptions {
            enable_inproc_branch: true,
            inproc_branch_id: Some("infitrans_uds".to_owned()),
            ..InfiTransGatewayOptions::default()
        },
    )
    .await;
    assert!(dup_res.is_err(), "duplicate inproc_branch_id must fail closed");

    // MEDIUM-01: uppercase NPIPE:// parses case-insensitively and fails closed as unsupported runtime
    let npipe_err = build_gateway_from_config_file_with_env(
        &cfg_path,
        Vec::<(String, String)>::new(),
        InfiTransGatewayOptions {
            local_ipc_named_pipe: Some("NPIPE://./pipe/infitrans-gap".to_owned()),
            ..InfiTransGatewayOptions::default()
        },
    )
    .await
    .unwrap_err();
    assert!(
        npipe_err.to_string().contains("not supported"),
        "expected explicit unsupported named-pipe runtime error, got: {npipe_err}"
    );

    // LOW-01: non-ASCII UTF-8 straddling byte index 8 must fail cleanly without panicking
    let npipe_utf8_res = build_gateway_from_config_file_with_env(
        &cfg_path,
        Vec::<(String, String)>::new(),
        InfiTransGatewayOptions {
            local_ipc_named_pipe: Some("aaaaaaaé".to_owned()),
            ..InfiTransGatewayOptions::default()
        },
    )
    .await;
    assert!(npipe_utf8_res.is_err(), "non-ASCII npipe URI must return Err without panicking");

    // Mount ALL 4 models into ONE unified Supergraph (A inproc + B stdio Seatbelt + Pure CLI Seatbelt + C unix + inbound local_ipc)
    let runtime = build_gateway_from_config_file_with_env(
        &cfg_path,
        vec![("MODEL_JA_VI_LEGAL".to_owned(), "qwen-ja-vi-legal".to_owned())],
        InfiTransGatewayOptions {
            enable_inproc_branch: true,
            inproc_branch_trust: Some(TrustTier::T1),
            local_ipc_socket: Some(inbound_sock.clone()),
            cedar_policy: Some(real_policy),
            cedar_schema: Some(real_schema),
            ..InfiTransGatewayOptions::default()
        },
    )
    .await
    .expect("unified 4-model supergraph must assemble under real macOS Seatbelt & Cedar");
    assert!(inbound_sock.exists(), "inbound local_ipc UDS socket must bind");
    assert!(
        runtime.config.transport_modes.local_ipc.enabled,
        "runtime.config.transport_modes.local_ipc.enabled must sync when opts.local_ipc_socket is set"
    );
    assert_eq!(
        runtime.config.transport_modes.local_ipc.unix_socket.as_deref(),
        Some(inbound_sock.display().to_string().as_str()),
        "runtime.config.transport_modes.local_ipc.unix_socket must match bound socket path"
    );
    assert!(
        runtime.config.federation.inbound_enabled,
        "LOW-03: runtime.config.federation.inbound_enabled must sync with with_peer_inbound(true)"
    );
    assert!(
        runtime.config.branches.iter().any(|b| b.id.as_str() == "infitrans_inproc"),
        "LOW-07: runtime.config.branches must include mounted inproc branch"
    );

    async fn exec_gql(router: &axum::Router, query: &str) -> Value {
        let resp = router
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri("/graphql")
                    .header(CONTENT_TYPE, "application/json")
                    .header("authorization", format!("Bearer {TEST_API_KEY}"))
                    .body(Body::from(json!({ "query": query }).to_string()))
                    .unwrap(),
            )
            .await
            .unwrap();
        let status = resp.status();
        let bytes = to_bytes(resp.into_body(), 2 * 1024 * 1024).await.unwrap();
        let body_text = String::from_utf8_lossy(&bytes);
        assert_eq!(status, StatusCode::OK, "unexpected HTTP {status}: {body_text}");
        let body: Value = serde_json::from_slice(&bytes).unwrap();
        assert!(
            body.get("errors")
                .is_none_or(|e| e.as_array().is_some_and(Vec::is_empty)),
            "unexpected query errors: {body}"
        );
        body
    }

    // Keep peak per-request CLI concurrency <= 2 so unoptimized debug SHA-256 verification
    // over the 15 MB binary stays within upstream gap-snapshot BranchLimits::default() (5s).
    let unified_query = r#"
query {
  inprocListLanguages { code }
  inprocDecideDomain(text: "GraphQL REST API Docker") { domain outputTokens }
  inprocResolveModelRoute(sourceLang: "ja", targetLang: "vi", domain: "legal") { model isOverride }
  stdioListDomains { code }
  stdioResolveModelRoute(sourceLang: "ja", targetLang: "vi", domain: "legal") { model isOverride }
  cliListDomains { code }
  cliResolveModelRoute(sourceLang: "ja", targetLang: "vi", domain: "legal") { model isOverride }
  udsPing { ok msg }
}
"#;
    let body = exec_gql(&runtime.router, unified_query).await;
    let data = &body["data"];
    assert_eq!(data["inprocListLanguages"].as_array().map(Vec::len), Some(15));
    assert_eq!(data["inprocDecideDomain"]["domain"], "it");
    assert_eq!(data["inprocDecideDomain"]["outputTokens"], 0);
    assert_eq!(data["inprocResolveModelRoute"]["model"], "qwen-ja-vi-legal");
    assert_eq!(data["inprocResolveModelRoute"]["isOverride"], true);
    assert_eq!(data["stdioListDomains"].as_array().map(Vec::len), Some(6));
    assert!(
        data["stdioListDomains"][0]["code"]
            .as_str()
            .unwrap_or("")
            .contains("<gap:untrusted"),
        "T2 stdio peer must be spotlighted: {data}"
    );
    assert!(
        data["stdioResolveModelRoute"]["model"]
            .as_str()
            .unwrap_or("")
            .contains("gemma4:31b-cloud"),
        "stdio child must receive scrubbed env (default model gemma4:31b-cloud): {data}"
    );
    assert_eq!(data["cliListDomains"].as_array().map(Vec::len), Some(6));
    // Child CLI runs with scrubbed env (env_allowlist is empty), so MODEL_JA_VI_LEGAL is NOT leaked.
    assert_eq!(data["cliResolveModelRoute"]["model"], "gemma4:31b-cloud");
    assert_eq!(data["cliResolveModelRoute"]["isOverride"], false);
    assert!(
        data["udsPing"][0]["msg"]
            .as_str()
            .unwrap_or("")
            .contains("<gap:untrusted"),
        "T2 unix peer must be spotlighted: {data}"
    );

    let cli_q2 = exec_gql(
        &runtime.router,
        r#"query {
  cliListDomainsFiltered: cliListDomains(code: "it") { code builtInTermsCount }
  cliResolveOmit: cliResolveModelRoute(sourceLang: "ja", targetLang: "vi") { domain model }
}"#,
    )
    .await;
    let d2 = &cli_q2["data"];
    assert_eq!(d2["cliListDomainsFiltered"][0]["code"], "it");
    assert_eq!(d2["cliListDomainsFiltered"][0]["builtInTermsCount"], 101);
    assert_eq!(d2["cliResolveOmit"]["domain"], "general");
    assert_eq!(d2["cliResolveOmit"]["model"], "gemma4:31b-cloud");

    let cli_q3 = exec_gql(
        &runtime.router,
        r#"query {
  cliResolveNull: cliResolveModelRoute(sourceLang: "ja", targetLang: "vi", domain: null) { domain model }
  cliResolveEmpty: cliResolveModelRoute(sourceLang: "ja", targetLang: "vi", domain: "") { domain model }
}"#,
    )
    .await;
    let d3 = &cli_q3["data"];
    assert_eq!(d3["cliResolveNull"]["domain"], "general");
    assert_eq!(d3["cliResolveNull"]["model"], "gemma4:31b-cloud");
    assert_eq!(d3["cliResolveEmpty"]["domain"], "general");
    assert_eq!(d3["cliResolveEmpty"]["model"], "gemma4:31b-cloud");

    let cli_q4 = exec_gql(
        &runtime.router,
        r#"query {
  cliDecideDomain(text: "GraphQL Docker API") { domain outputTokens }
  cliDecideCapital: cliDecideDomain(text: "capital") { domain outputTokens }
}"#,
    )
    .await;
    let d4 = &cli_q4["data"];
    assert_eq!(d4["cliDecideDomain"]["domain"], "it");
    assert_eq!(d4["cliDecideDomain"]["outputTokens"], 0);
    assert_eq!(d4["cliDecideCapital"]["domain"], "general");
    assert_eq!(d4["cliDecideCapital"]["outputTokens"], 0);

    // Zero-MCP policy still enforced on unified Supergraph
    let mcp_resp = runtime
        .router
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::GET)
                .uri("/mcp")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(mcp_resp.status(), StatusCode::NOT_FOUND);

    // MEDIUM-01: unauthenticated overlapping prefix/suffix paths must return 404 without panicking
    for bad_path in [
        "/api/upload/xliff",
        "/api/jobs/xliff",
        "/api/jobs/segments/reconstruct",
        "/api//upload/xliff",
        "/api/./jobs/xliff",
    ] {
        for method in [Method::GET, Method::POST] {
            let bad_resp = runtime
                .router
                .clone()
                .oneshot(
                    Request::builder()
                        .method(method.clone())
                        .uri(bad_path)
                        .body(Body::empty())
                        .unwrap(),
                )
                .await
                .unwrap();
            assert_eq!(
                bad_resp.status(),
                StatusCode::NOT_FOUND,
                "MEDIUM-01: expected 404 without panic for {method} {bad_path}"
            );
        }
    }

    // LOW-03 negative check: profile = "prod" with inbound_enabled = false and mtls.cert_secret set
    // must keep runtime.config.federation.inbound_enabled == false.
    let prod_cfg = state_dir.path().join("gap_prod_inbound_off.toml");
    let prod_sqlite = state_dir.path().join("state").join("prod_gw.db");
    std::fs::write(
        &prod_cfg,
        format!(
            r#"
profile = "prod"

[auth]
allow_anonymous = false

[storage]
sqlite_path = "{sqlite}"

[federation]
inbound_enabled = false

[federation.mtls]
cert_secret = "env://TEST_PROD_MTLS_CERT"
key_secret = "env://TEST_PROD_MTLS_KEY"

[[api_keys]]
id = "prod-readonly"
key_hash = "{key_hash}"
tenant = "default"
scopes = ["read"]
"#,
            sqlite = prod_sqlite.display(),
        ),
    )
    .unwrap();
    let prod_runtime = build_gateway_from_config_file_with_env(
        &prod_cfg,
        vec![
            ("TEST_PROD_MTLS_CERT".to_owned(), "dummy-cert-placeholder".to_owned()),
            ("TEST_PROD_MTLS_KEY".to_owned(), "dummy-key-placeholder".to_owned()),
        ],
        InfiTransGatewayOptions::default(),
    )
    .await
    .expect("prod config with inbound_enabled = false must assemble cleanly");
    assert!(
        !prod_runtime.config.federation.inbound_enabled,
        "LOW-03: prod profile must respect explicit federation.inbound_enabled = false"
    );

    let mut modes = runtime.gateway.transport_controller().active_modes();
    modes.local_ipc.enabled = false;
    let _ = runtime.gateway.set_transport_modes(modes).await;
    uds_shutdown.cancel();
    let _ = uds_task.await;
}
