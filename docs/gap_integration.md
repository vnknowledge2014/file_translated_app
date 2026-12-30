# InfiTrans Native GraphProtocol (GAP v2.2.0, Milestone M22+M23) Integration Guide

> **Architecture Posture — Mode `1A` Embedded Gateway (`embed-minimal` + `embed-ipc` + `adapter-docs` + `ThreadPerCore` + `offline_lan`) + `2B` Hard Cutover + `3` Strict Zero-MCP + `M18`..`M23` (`ArtifactRef`/`CostBudgetCap`, Vectorless Docs/PDF `needs_ocr`/Office + Live LibreOffice UNO `.oxt`, Dual-Tier `[a2a]` Profiles, Adaptive Engine `OPT-001`..`016`, Zero-`unsafe` Hardening, CUA `CUA-001`..`016`):** Neither `InfiTransCLI` nor `file_translated_app` nor [`file_translated_app/gateway/`](../file_translated_app/gateway/) nor [`Caddyfile`](../file_translated_app/Caddyfile) exposes any MCP endpoint (`/mcp` variants return `404 GAP_ZERO_MCP_POLICY`). All control, CRUD, auth, job, segment, billing, admin, CUA, engine diagnostics (`Query.gap.engineStatus`), A2A profiles (`a2aProfile`), docs status (`docsStatus`), ArtifactRef (`artifactRef`), CostBudgetCap (`checkCostBudget`), and agent workflows run natively over **GraphQL**, **GAP `gap.ngc.v1`**, **A2A v1.0**, **AG-UI v1.0**, and **W3C VC v2.0 (`eddsa-jcs-2022` + `REC-011` PQC metadata)** receipts, while file/XLIFF uploads and artifact downloads stay on streaming binary `/api/*` routes.

---

## 1. Architecture Overview (Dual-Mode 1A + Hard Cutover 2B + Milestones M19–M23)

InfiTrans combines a Python FastAPI domain/NGC/GraphQL engine with a thin embedded Rust GAP gateway crate (`infitrans-gateway`) compiled offline against `gap-server` (`embed-minimal` + `embed-ipc` + `adapter-browser` + `adapter-computer`) + `gap-transport` (`serve` / `serve_thread_per_core`):

```mermaid
flowchart LR
    Host["External Client / Browser / A2A Peer"]
    Caddy["Caddy TLS Edge (Caddyfile)<br/>@blocked_mcp 404"]

    subgraph GW ["Embedded Rust Gateway (`file_translated_app/gateway`) or `gap serve` (:8080/:8085)"]
        Guard["zero_mcp_and_proxy_middleware (404 GAP_ZERO_MCP_POLICY)<br/>Cedar 20-Rule Policy · EdDSA JWKS (TLS) · ResponseCache · SnapshotCache"]
        GQL["/graphql & /graphql/stream · local_ipc unix://<br/>Query.gap.decide · @format(as: COLUMNAR)"]
        A2A["/a2a · /message:send · /tasks* · /.well-known/agent-card.json"]
        Proxy["hyper_util Streaming Proxy -> INFITRANS_BACKEND_URL<br/>Binary /api/* · /api/health · /.well-known/jwks.json · /ag-ui*"]
    end

    subgraph WEB ["file_translated_app (FastAPI :8000)"]
        JWKS["EdDSA JWT Auth + GET /.well-known/jwks.json<br/>Ed25519 + opt-in AUTH_ACCEPT_LEGACY_HS256=false"]
        WebGQL["POST /graphql & /graphql/stream + /a2a"]
        WebNGC["POST /gap/ngc/v1/* + /api/gap/* + /ag-ui*"]
        Binary["Streaming Binary /api/* (upload, download, xliff, reconstruct, glossary)<br/>+ minimal GET /api/health (W-H6)"]
        Worker["Translation Worker + SurrealDB v3.2.4"]
    end

    subgraph CLI ["InfiTransCLI (`infitrans gap`)"]
        CLIConn["gap_cli_connector.py (stdio / HTTP :8091)"]
        CLICrypto["infitrans.engine.gap_crypto & gap_protocol"]
    end

    Host --> Caddy
    Caddy -- "/gap-gateway/* (strip prefix)" --> Guard
    Caddy -- "/graphql*, /a2a, /message:*, /tasks*, /ag-ui*, /.well-known/*, binary /api/*" --> WEB
    Guard --> GQL & A2A & Proxy
    Proxy --> Binary & JWKS & WebNGC
    GW -- "Peer NGC + OpenAPI + Surreal RO" --> WEB
    GW -- "gap.cli.toml Peer HTTP :8091" --> CLIConn
    CLIConn --> CLICrypto
    WebGQL & WebNGC & WebGQL --> Worker
```

### Core v2.2.0 Architectural Guarantees (Milestones M17–M23)

1. **Dual-Mode 1A (`file_translated_app/gateway/`, `embed-minimal` + `embed-ipc` + `CUA` + `OPS-060`)**:
   - Compiled offline via [`.cargo/config.toml`](../file_translated_app/gateway/.cargo/config.toml) pointing to `/Users/mike/Documents/GraphProtocol/.local/vendor` with `gap-server` features `["embed-minimal", "embed-ipc", "s1", "adapter-peer", "adapter-openapi", "adapter-surreal", "adapter-browser", "adapter-computer"]`.
   - `main.rs` dispatches `gap_transport::serve` (`RuntimeTopology::WorkStealing`) and `gap_transport::serve_thread_per_core` (`RuntimeTopology::ThreadPerCore` with `SO_REUSEPORT` shards, `TCP_NODELAY`, `listen_backlog`, and `CancellationToken` drain), and `build_gateway_from_config_file(...) -> InfiTransGatewayRuntime` mounts `.with_cedar_policy_with_schema`, `.with_peer_inbound(true)`, `.with_a2a_text_agent(Arc::new(InfiTransTextAgent))`, optional hardened `local_ipc` UDS (`unix://`, `0600` perms, `GAPB` v1 binary + NDJSON `{` auto-negotiation) and `offline_lan` (`enable_offline_lan` on `[transport_modes.offline_lan]`), `GatewayJwksAuth` (`EdDSA` JWKS verification), and `wrap_embedded_gateway_arc` (never invoking `enable_http_server`).
   - Enforces `zero_mcp_and_proxy_middleware` BEFORE routes hit `gap-server`: normalizes paths (single-pass `%xx` decode, collapses `//` and `/./`, strips `;...` matrix parameters), rejects traversal/control sequences (`..`, `%2e`, `\`, `%5c`, `< 0x20`, `0x7f`), blocks `/mcp*` variants (`LOW-06` + `LOW-1` hardened via `is_safe_binary_id_proxy_path`: blocks standalone `"mcp"` and `mcp `*/`mcp%`/`mcp;`/`mcp#`/`mcp?`/`mcp,`/`mcp:` prefixes unconditionally and blocks `mcp.`/`mcp-`/`mcp_` everywhere except exact case-sensitive lowercase single-segment `[A-Za-z0-9._-]+` binary routes `/api/jobs/<id>/xliff`, `/api/jobs/<id>/segments/reconstruct`, `/api/upload/<id>/xliff`, `/api/download/<id>`, rejecting `/mcp%20v1`, `/ag-ui/mcp-v1`, `/api/download/mcp-1/mcp-2`, `/API/jobs/mcp-123/xliff`, and `/foo/mcp%252f` with `404 GAP_ZERO_MCP_POLICY` even with `FRONTEND_DIR` set), proxies `/ag-ui*`, `/.well-known/jwks.json`, `GET /api/health`, and streaming binary `/api/*` routes to FastAPI (stripping `Connection`-nominated, forwarding, `x-gap-connector-auth`/`x-gap-tenant-id`, and all normalized transport provenance headers), while enforcing `60 MiB` upload / `1 MiB` non-upload body limits and `ops056_http_origin_middleware` across GraphQL HTTP/SSE, `GET /graphql*` queries, A2A, NGC, and `/ag-ui*`.
   - Warm BLAKE3 `SnapshotCache` (`OPS-054`), LMAX `[server.runtime]` (`work_stealing` / `thread_per_core`, `WaitStrategy`), `[gateway.fast_path]` Cedar-isolated `OperationCache` (`RUN-107`) + pre-parse `ResponseCache` (`RUN-108`) alongside mutation branch epoch fencing (`capture_branch_epochs`), `[exec.micro_batch]` (`RUN-105`), **M18 System-1 Decision v2** (`[router]` with `gemini_decisions` / `jev_lts` / `laya_serve` (`0.6.0` / `Vega-U`), `use_system_ca_bundle = true`, `pqc_tls_mode = "hybrid_preferred"`, `min_confidence`, `max_len`, strict 2-key `NOUL` criteria `{"true","false"}`, and conformal warnings `GAP_DECISION_ABSTAIN` / `GAP_DECISION_REVIEW` / `GAP_DECISION_TRUNCATED`), **M19 Sandboxed Computer-Use (`CUA-001`..`CUA-016`)** (`[branches.browser]` & `[branches.computer]`, default `T2`, secret masking & `typeSecret`, destructive approval gates, normalized coordinates `[0..1000]`, uncacheable snapshots, semantic AX diffs, macro compilation, and 5-tier execution priority), `[limits.cluster_quota]`, 9-scheme `EndpointUri` validation, and `TransportOrigin` provenance stamps (`OPS-056`) run across Rust & Python.
2. **2B Hard Cutover Surface**:
   - Legacy JSON REST CRUD endpoints (`/api/jobs`, `/api/auth/me`, `/api/admin/*`, `/api/billing/*`, `/api/keys`, etc.) are retired in [`gap/infitrans.openapi.json`](../gap/infitrans.openapi.json) (`v2.5.1`), returning `404` while keeping only streaming binary/XLIFF `/api/*` routes, minimal `GET /api/health` (`W-H6`), native `/graphql` + `/graphql/stream`, A2A (`/a2a`, `/message:*`, `/tasks*`), `/ag-ui*`, `/gap/ngc/v1/*`, and `/api/gap/receipts/{job_id}`.
   - Unified GraphQL supergraph ([`gap/schema.graphql`](../gap/schema.graphql)) exposes 50+ domain operations alongside GAP built-in `Query.gap.decide` (GQL-025), M22/M23 `a2aProfile`, `docsStatus`, `artifactRef`, `checkCostBudget`, M21 `Query.gap.engineStatus` (`OPT-001`..`OPT-016`), M19 CUA operations (`cuaStatus`, `executionTier`, `spotlightAxTree`, `compileCuaMacro`, `evaluateCuaActionGate`), and `@format(as: COLUMNAR)` (GQL-073).
3. **Three Auth Surfaces (`app:8000` vs `infitrans-gateway` vs stock `gap-upstream`)**:
   - **`app:8000` (FastAPI backend)** verifies caller EdDSA JWTs locally (`Ed25519` JWKS at `/.well-known/jwks.json`, `issuer = "did:web:infitrans.local"`, `audience = "infitrans-api"`, `AUTH_ACCEPT_LEGACY_HS256=false`).
   - **Embedded Rust [`infitrans-gateway`](../file_translated_app/gateway/)** (`GatewayJwksAuth`, wired automatically when `[auth]` provides `jwks_uri`, `issuer`, and `audience`) verifies compact JWS `Authorization: Bearer <jwt>` tokens via `gap_sec::authn::JwtValidator` + `JwksCache` (fetching `/.well-known/jwks.json` with a 5 s timeout, 256 KiB cap, and 15 s refresh cooldown, failing closed with `401 GAP_UNAUTHENTICATED` on invalid/expired/wrong-`aud` tokens) alongside BLAKE3 `[[api_keys]]`.
   - **Stock upstream `gap serve` (`ghcr.io/graphprotocol/gap:v2.2.0`, Docker `gap-upstream`)** authenticates HTTP callers **solely via static BLAKE3 `[[api_keys]]`**; consequently `/gap-gateway/*` fails closed (`401`) on `gap-upstream` in production until an operator mounts a live config via `GAP_PROD_CONFIG` containing real `[[api_keys]]` hashes (or deploys `infitrans-gateway`). Never pass `GAP_API_KEYS` in env (`gap-core` does not parse arrays from env).
4. **Cedar 20-Rule Default-Deny Policy ([`gap/policy.cedar`](../gap/policy.cedar))**:
   - Validates against [`gap/schema.cedarschema`](../gap/schema.cedarschema) (which declares `transport_origin?: String`, `transport_uid?: Long`, `transport_fingerprint?: String` on `entity Principal`), requiring `tasks:decide` scope for `Query.gap.decide` (`Action::"Execute"`), `cua:read` for `T2` CUA read/execute (`permit-cua-scoped-readonly`), explicit `Group::"schema-admins"` / `Group::"admins"` separation on `AdminSchema` / `AdminPolicy`, tenant boundary enforcement, `T2` / tainted-dataflow / high-risk blocks (`forbid-cua-unapproved-rule-of-two-execute`), four-eyes `context.approved && context.approverIsDifferent` on `Mutate`, and blocks against `offline_lan_pqc` admin ops and unapproved `offline_lan_pqc`/`ssh_tunnel` mutations.
5. **Cryptographic Parity, Hybrid PQC (`REC-011`), SAS Pairing & Snapshot Hygiene**:
   - `InfiTransCLI/infitrans/engine/gap_crypto.py` and `file_translated_app/backend/app/agent/gap_crypto.py` maintain byte parity across RFC 8785 JCS, BLAKE3, `GapRedactor`, `eddsa-jcs-2022` W3C VC v2.0 receipts (`REC-011` PQC metadata & fail-closed verification), `ApprovalProof` (`gap.approval.v1`), Audit Anchor v2 (`gap.anchor.v2`), RFC 10073 BLAKE3 Short Authentication Strings (`compute_lan_sas_code`, `derive_lan_sas`, `gap-pair://v1/...` TOFU URIs for `lan+pqc://`), and BLAKE3 `SnapshotCache` integrity verification (`OPS-054`).

---

## 2. Default-On Docker Compose & Caddy Production Topology

In [`file_translated_app/docker-compose.yml`](../file_translated_app/docker-compose.yml):
- The Zero-MCP gateway pod splits into **`gap`** (`caddy:2-alpine` running [`Caddyfile.gap`](../file_translated_app/Caddyfile.gap) on `:8080`, published at `127.0.0.1:${GAP_PORT:-8085}`) and **`gap-upstream`** (`${GAP_IMAGE:-ghcr.io/graphprotocol/gap:v2.2.0}` running `network_mode: "service:gap"`). `gap-upstream` mounts [`../gap`](../gap/) read-only at `/etc/gap`, loads `/etc/gap/gap.docker.toml`, and binds **only** `127.0.0.1:18080` inside the shared pod network namespace so upstream `/mcp` is physically unreachable from host and internal Docker network alike (`Caddyfile.gap` responds `404 GAP_ZERO_MCP_POLICY` on `/mcp*` including literal `:` / `%3a`, enforces the strict `@allowed_gap` allow-list including `/tasks?limit=10`/`/ag-ui?x=1`, and strips all spoofed `OPS-056` + internal headers).
- The `app` service configures `GAP_GATEWAY_URL=http://gap:8080`, `AUTH_ED25519_PRIVATE_KEY`, `AUTH_ACCEPT_LEGACY_HS256=false`, `GAP_DISABLE_INTROSPECTION`, `GAP_RESPONSE_CACHE_ENABLED`, `GAP_CLUSTER_REPLICAS`, `GAP_OPERATION_CACHE_ENABLED`, `GAP_PRE_PARSE_RESPONSE_CACHE`, `GAP_CUA_*` (`app` only — never pass flat `GAP_CUA_*` to `gap-upstream`), and optional `GAP_LOCAL_IPC_ENABLED`/`GAP_LOCAL_IPC_SOCKET`.

In [`file_translated_app/docker-compose.prod.yml`](../file_translated_app/docker-compose.prod.yml), [`file_translated_app/Caddyfile`](../file_translated_app/Caddyfile), and [`file_translated_app/Caddyfile.gap`](../file_translated_app/Caddyfile.gap):
- Production binds `gap-upstream` (`network_mode: "service:gap"`) to [`gap/gap.prod.toml`](../gap/gap.prod.toml) (or an operator override via `${GAP_PROD_CONFIG:-../gap/gap.prod.toml}`, with `profile = "prod"`, `operation_mode = "hybrid"`, `[server.runtime] topology = "thread_per_core"`, `shards = 2`, `listen_backlog = 2048`, `[gateway.fast_path]` `operation_cache_max_entries = 8192`, `[exec.micro_batch] enabled = true`, `listen = "127.0.0.1:18080"`, `graphql_disable_introspection = true`, `graphql_field_suggestions = false`, `allow_anonymous = false`, `SURREALDB_USER`/`SURREALDB_PASS`/`INFITRANS_API_KEY` env secrets, plus zero-privilege `infitrans-prod-sentinel` `scopes = []` for `gap doctor` `fail_count: 0`; remember stock `gap serve` requires static `[[api_keys]]` hashes mounted via `GAP_PROD_CONFIG` for `/gap-gateway/*` HTTP callers, whereas `app:8000` and `infitrans-gateway` verify EdDSA JWKS JWTs). `docker-compose.prod.yml` enforces all 13 `:?`-required environment variables (`DOMAIN`, `ACME_EMAIL`, `SECRET_KEY`, `CORS_ORIGINS`, `SURREALDB_USER`, `SURREALDB_PASS`, `MINIO_ACCESS_KEY`, `MINIO_SECRET_KEY`, `INFITRANS_API_KEY`, `AUTH_ED25519_PRIVATE_KEY`, `GAP_CONNECTOR_AUTH_SECRET`, `GAP_APPROVAL_PUBKEY`, `GAP_RECEIPT_SIGNING_KEY`), locks down `GAP_DISABLE_INTROSPECTION=true`, and suppresses public host ports on `app`, `gap`, `surrealdb`, and `minio`.
- `Caddyfile` wraps routing in an explicit `route` block checking `{http.request.orig_uri}`, `{http.request.orig_uri.path}`, and normalized `{http.request.uri.path}`:
  - `@blocked_mcp` (`/mcp*`, `/foo/mcp-v1`, `/foo/mcp%3a`, `/a/b/mcp-2`, `/gap-gateway/mcp*`, `/api/jobs/mcp/xliff`, including `/mcp/..`, `%2e`, `%00-%1f`, `%7f`, `%20`, `;`, `%23`, `%3f`, `%2c`, `%3a`, `:` while excluding valid `[A-Za-z0-9._-]+` binary/XLIFF ID routes like `/api/jobs/mcp-123/xliff`) → `404 GAP_ZERO_MCP_POLICY` and `@blocked_traversal` → `404 GAP_INVALID_PATH` BEFORE any proxy or fallback handler runs
  - `/gap-gateway/*` (`uri strip_prefix /gap-gateway`) → federated Cedar-governed `gap:8080` (`Caddyfile.gap` default-deny GAP route allow-list -> `127.0.0.1:18080`), importing `(strip_ops056)` across `/gap-gateway/*`, `@sse_backend`, and fallback `app:8000` (stripping `X-GAP-Connector-Auth`, `X-GAP-Tenant-Id`, `Forwarded`, and all 26 OPS-056 headers)
  - `/graphql/stream`, `/message:stream`, `/tasks/*:subscribe`, `/tasks/*/subscribe`, `/ag-ui*` → `app:8000` with `flush_interval -1` (SSE unbuffered)
  - `/graphql`, `/a2a`, `/message:*`, `/tasks*`, `/.well-known/*` (`jwks.json` & `agent-card.json`), binary `/api/*` streaming, `GET /api/health`, `/api/gap/*`, and SvelteKit SPA → `app:8000` (with CSP `connect-src` allowing Solana RPC endpoints)

---

## 3. Native NGC Connector (`gap.ngc.v1`) & CLI Toolchain

`file_translated_app` (`/gap/ngc/v1/{Method}`) and `InfiTransCLI` (`infitrans gap serve-ngc`) implement all 11 `gap.ngc.v1` RPC methods (`Describe`, `Query`, `Mutate`, `Subscribe`, `StartTask`, `GetTask`, `CancelTask`, `WatchTask`, `Sketch`, `Health`, `Explain`):
- `POST`-only with `Content-Type: application/json` (`405`/`415` otherwise), `ApprovalProof` enforcement before idempotency replay (`NGC-032`), and `Health` bypassing `InFlightLimiter` (`NGC-070`).
- CLI commands: `infitrans gap keygen`, `infitrans translate ... --emit-receipt`, `infitrans gap verify-receipt`, `infitrans gap serve-connector` (retaining `serve-ngc` alias), `infitrans gap describe`, `infitrans gap emit-config`, `infitrans gap query`, `infitrans gap decide`, `infitrans gap a2a`, and `infitrans gap stream` (plus Rust GAP CLI workflows `gap hub`, `gap exec`, `gap ls`, `gap search`, `gap schema`, `gap decide`).

---

## 4. Turnkey Gateway Bundle (`gap/`) & Verification Commands

See [`gap/README.md`](../gap/README.md) for full quickstart steps. Core validation commands:

```bash
GAP_BIN=/Users/mike/Documents/GraphProtocol/target/debug/gap

$GAP_BIN policy check --dir /Users/mike/Documents/InfiTrans/gap
$GAP_BIN config check /Users/mike/Documents/InfiTrans/gap/gap.toml
$GAP_BIN config check /Users/mike/Documents/InfiTrans/gap/gap.cua.toml
$GAP_BIN config check /Users/mike/Documents/InfiTrans/gap/gap.docker.toml
$GAP_BIN config check /Users/mike/Documents/InfiTrans/gap/gap.prod.toml
$GAP_BIN config check /Users/mike/Documents/InfiTrans/gap/gap.cli.toml
$GAP_BIN doctor --json --config /Users/mike/Documents/InfiTrans/gap/gap.toml
INFITRANS_API_KEY=itk_prod_demo SURREALDB_USER=root SURREALDB_PASS=strongpass $GAP_BIN doctor --json --config /Users/mike/Documents/InfiTrans/gap/gap.prod.toml
$GAP_BIN snapshot show --config /Users/mike/Documents/InfiTrans/gap/gap.toml --json

cd /Users/mike/Documents/InfiTrans/file_translated_app/gateway
cargo test --offline
cargo clippy --offline --all-targets -- -D warnings
cargo build --offline --bin infitrans-gateway
```

---

## 5. Configuration Environment Variables

### Gateway & Auth Variables (Docker / Web Backend)

| Variable | Default (Dev / Prod) | Description |
|---|---|---|
| `GAP_ENABLED` | `true` | Enable/disable `/gap/ngc/v1/*`, `/api/gap/*`, `/.well-known/agent-card.json`, and receipt emission |
| `GAP_GATEWAY_URL` | `http://gap:8080` (Docker) | Internal/base URL of the Rust GAP gateway |
| `AUTH_ED25519_PRIVATE_KEY` | `""` / required in prod | Ed25519 PKCS#8 key used by `app` to sign EdDSA JWTs (`/.well-known/jwks.json`) |
| `AUTH_ACCEPT_LEGACY_HS256` | `false` | Opt-in legacy HS256 JWT validation fallback (must stay `false` in production) |
| `GAP_DISABLE_INTROSPECTION` | `false` / `true` in prod | Gate GraphQL schema introspection when enabled |
| `GAP_CONNECTOR_ID` | `infitrans-web` | Connector identifier reported in `Describe`, status, and receipts |
| `GAP_APPROVAL_PUBKEY` | `""` | Ed25519 SPKI PEM / OKP JWK / hex/base64 public key for `ApprovalProof` verification |
| `GAP_RECEIPT_SIGNING_KEY` | `""` | Ed25519 private key for signing W3C VC v2.0 receipts & A2A AgentCards |
| `GAP_RECEIPT_KEY_ID` | `infitrans-ed25519-v1` | `kid` embedded in JWK and `verificationMethod` |
| `GAP_RECEIPT_ISSUER` | `did:web:infitrans.local` | Issuer DID in emitted receipts, AgentCards, and GAP `[auth]` |
| `GAP_REQUIRE_APPROVAL` | `false` / `true` in prod | Require `ApprovalProof` + `GAP_APPROVAL_PUBKEY` for destructive mutations |
| `INFITRANS_BACKEND_URL` | `http://127.0.0.1:8000` | Upstream FastAPI base URL used by `file_translated_app/gateway/` |
| `GAP_CONFIG` / `GAP_LISTEN` / `FRONTEND_DIR` / `GAP_LOCAL_IPC_SOCKET` | optional | Config path, override bind address, built SvelteKit static dir, and optional UDS socket for `infitrans-gateway` |
| `GAP_RESPONSE_CACHE_ENABLED` / `GAP_CLUSTER_REPLICAS` | `false`/`1` (dev), `true`/`2` (prod) | Cedar-scoped response cache toggle and cluster quota divisor |
| `GAP_OPERATION_CACHE_ENABLED` / `GAP_OPERATION_CACHE_MAX_ENTRIES` | `true` / `4096` (`8192` prod) | Cedar-isolated validated AST/operation cache toggle & capacity (`RUN-107`) |
| `GAP_PRE_PARSE_RESPONSE_CACHE` | `true` | Pre-parse `ResponseCache` fast-path before GraphQL parsing (`RUN-108`) |
| `GAP_ROUTER_PROVIDER` / `GAP_ROUTER_PQC_TLS_MODE` | `disabled` / `hybrid_preferred` | System-1 Decision v2 router (`gemini_decisions`, `jev_lts`, `laya_serve`) & native PQC TLS mode |
| `SYSTEM1_MIN_CONFIDENCE` / `SYSTEM1_MAX_LEN` | unset | Optional conformal abstention confidence (`0.0..=1.0`) & token limit (`64..=131_072`, e.g. `Vega-U` `73728`) |
| `GAP_CUA_ALLOWED_HOSTS` / `GAP_CUA_ALLOW_SCREENSHOTS` | `127.0.0.1:8000,localhost:5173` / `false` | Browser CUA host allowlist and opt-in non-cacheable screenshot toggle (`app` only; keep off `gap-upstream`) |
| `GAP_CUA_MAX_ACTIONS_PER_SESSION` / `GAP_CUA_MASK_SENSITIVE_FIELDS` | `100` / `true` | CUA session action ceiling and mandatory secret/password field masking (`app` only) |

### CLI (`InfiTransCLI/infitrans/config.py`)

| Variable | Default | Description |
|---|---|---|
| `GAP_ENABLED` | `true` | Enable/disable `infitrans gap` NGC connector serving |
| `GAP_GATEWAY_URL` | `""` | Default gateway URL for `infitrans gap query` & `emit-config` |
| `GAP_GATEWAY_TOKEN` | `""` | Default Bearer token used by `infitrans gap query` |
| `GAP_FRAMING` | `auto` | CLI UDS framing mode (`auto` \| `json` \| `binary`) |
| `GAP_RUNTIME_TOPOLOGY` | `work_stealing` | Default runtime topology emitted by `emit-config` (`work_stealing` \| `thread_per_core`) |
| `GAP_ROUTER_PROVIDER` / `GAP_ROUTER_PQC_TLS_MODE` | `disabled` / `hybrid_preferred` | System-1 Decision v2 `[router]` provider & PQC TLS mode for `emit-config` |
| `SYSTEM1_MIN_CONFIDENCE` / `SYSTEM1_MAX_LEN` | unset | Optional conformal abstention confidence (`0.0..=1.0`) & token limit (`64..=131_072`) |
| `GAP_CONNECTOR_ID` | `infitrans-cli` | Connector identifier emitted in `Describe` & receipts |
| `GAP_MAX_IN_FLIGHT` | `8` | Concurrency cap for `serve-ngc` |
| `GAP_MAX_HOPS` | `4` | Anti-loop hop budget checked on incoming NGC requests |
| `GAP_RECEIPT_ENABLED` | `false` | Automatically emit W3C VC v2.0 receipts on every `infitrans translate` run |
| `GAP_SIGNING_KEY_PATH` | `""` | Default Ed25519 private key path (falls back to `~/.infitrans/gap-signing-key.pem`) |
