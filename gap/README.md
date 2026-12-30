# InfiTrans GraphProtocol (GAP v2.2.0, Milestone M22+M23) Turnkey Gateway Kit

This directory contains the turnkey **GraphProtocol (GAP v2.2.0, Milestone M22+M23)** gateway deployment kit for **InfiTrans**, implementing **Mode 1A (Embedded Gateway Library + `embed-ipc` UDS / `GAPB` v1 binary framing & ThreadPerCore `SO_REUSEPORT` + `offline_lan` PQC runtime)** + **2B (Hard Cutover to GraphQL/A2A/AG-UI + streaming binary `/api/*`)** + **3 (Strict Zero-MCP)** + **M18 System-1 Decision v2** + **M19 Sandboxed Computer-Use (`browser`, `computer`, `CUA-001`..`CUA-016`)** + **M20 r7-r12 Zero-`unsafe` Hardening (`gap-approval-v2`, `Idempotency-Key`, cross-tenant snapshot isolation, billion-laughs guard)** + **M21 Adaptive Hardware-Symbiotic Engine (`[engine]`, `OPT-001`..`OPT-016`)** + **M22/M23 Upgrades (`[a2a]` dual-tier runtime profiles `lite`/`enterprise`, `gap-ngc-docs` vectorless Obsidian/Docs/PDF `needs_ocr`/Office + optional Live LibreOffice `.oxt` UNO bridge, and `gap_core::artifact::{ArtifactRef, CostBudgetCap}` — see [`gap.docs.toml`](gap.docs.toml))**.

> **Zero-MCP Architecture inside InfiTrans**: `InfiTransCLI`, `file_translated_app`, the embedded Rust gateway ([`../file_translated_app/gateway/`](../file_translated_app/gateway/)), and the Caddy TLS edge ([`../file_translated_app/Caddyfile`](../file_translated_app/Caddyfile)) operate strictly with **Zero MCP** (`0` Python/Node MCP packages, `404 GAP_ZERO_MCP_POLICY` / `respond /mcp* 404` on `/mcp` and `/mcp/*`). All control/data operations run natively over GraphQL (`/graphql`, `/graphql/stream`), `gap.ngc.v1`, **A2A v1.0**, **AG-UI v1.0**, and **W3C VC v2.0 (`eddsa-jcs-2022`)** receipts.

---

## Bundle Inventory

| File | Purpose |
| :--- | :--- |
| [`gap.toml`](gap.toml) | **Local Dev Gateway** — binds `127.0.0.1:8085` (avoiding SurrealDB on `:8080`), verifies EdDSA JWTs against `http://127.0.0.1:8000/.well-known/jwks.json` (`issuer = "did:web:infitrans.local"`, `audience = "infitrans-api"`), enables M17 `[server.runtime]` (`work_stealing`, `tcp_nodelay = true`, `listen_backlog = 1024`), `[gateway.fast_path]` (`operation_cache_enabled = true`, `operation_cache_max_entries = 4096`, `pre_parse_response_cache = true`), `[exec.micro_batch]` (`enabled = false`, `ring_capacity = 1024`), M18 `[router]` (`provider = "disabled"`, `use_system_ca_bundle = true`, `pqc_tls_mode = "hybrid_preferred"`), `[transport_modes.http_server] enabled = true`, `[gateway.response_cache] enabled = false`, `[limits.cluster_quota] cluster_replicas = 1`, and unifies `infitrans_api`, `infitrans_ngc`, `infitrans_surreal`, and `infitrans_a2a`. |
| [`gap.docker.toml`](gap.docker.toml) | **Docker Compose Dev Gateway** — listens on pod loopback `127.0.0.1:18080` behind [`../file_translated_app/Caddyfile.gap`](../file_translated_app/Caddyfile.gap) (`network_mode: "service:gap"` pod), configures `[auth].jwks_uri = "http://app:8000/.well-known/jwks.json"` (used by `infitrans-gateway`, plus dev `[[api_keys]]` for stock `gap serve`), enables M17 `[server.runtime]`, `[gateway.fast_path]`, `[exec.micro_batch]` (`enabled = false`), and `[gateway.response_cache]`, M18 `[router]` (`use_system_ca_bundle = true`, `pqc_tls_mode = "hybrid_preferred"`), configures `[branches.openapi.auth]` (`env://INFITRANS_API_KEY`) & `[branches.surreal.auth]` (`username_secret = "env://SURREALDB_USER"`, `secret = "env://SURREALDB_PASS"`), and targets container DNS (`http://app:8000`, `http://surrealdb:8000`). |
| [`gap.prod.toml`](gap.prod.toml) | **Docker Compose Production Gateway** — `profile = "prod"`, `operation_mode = "hybrid"`, listens on pod loopback `127.0.0.1:18080` behind `Caddyfile.gap`, sets M17 `[server.runtime]` (`topology = "thread_per_core"`, `shards = 2`, `wait_strategy = "adaptive"`, `tcp_nodelay = true`, `listen_backlog = 2048`), `[gateway.fast_path]` (`operation_cache_max_entries = 8192`, `pre_parse_response_cache = true`), `[exec.micro_batch]` (`enabled = true`, `window_us = 250`, `max_batch = 64`, `ring_capacity = 1024`), M18 `[router]` (`use_system_ca_bundle = true`, `pqc_tls_mode = "hybrid_preferred"`), `graphql_disable_introspection = true`, `graphql_field_suggestions = false`, `allow_anonymous = false`, `[gateway.response_cache] enabled = true`, `[limits.cluster_quota] cluster_replicas = 2`, plus zero-privilege `infitrans-prod-sentinel` (`scopes = []`) so `gap doctor` passes (`fail_count: 0`, `runtime.lmax_profile = "ok"`, `s1.router = "ok"`, `branches.cua = "ok"`). **Three auth surfaces**: `app:8000` and `infitrans-gateway` verify EdDSA JWKS JWTs via `[auth].jwks_uri`, whereas stock `gap serve` (`gap-upstream`) authenticates HTTP callers solely via static BLAKE3 `[[api_keys]]` — `/gap-gateway/*` fails closed (`401`) on `gap-upstream` until an operator mounts a config with live `[[api_keys]]` hashes via `GAP_PROD_CONFIG` (or deploys `infitrans-gateway`). Never set `GAP_API_KEYS` in env. |
| [`gap.cua.toml`](gap.cua.toml) | **Computer-Use (CUA) Dev Gateway** — `profile = "dev"` kit extending `gap.toml` with active M19 `T2` branches `infitrans_web_qa` (`protocol = "browser"`, pinned CDP `ws://127.0.0.1:9222/devtools/browser/infitrans`, `allowed_hosts = ["127.0.0.1:8000", "localhost:5173"]`, `webmcp_enabled = true`) and `infitrans_desktop_qa` (`protocol = "computer"`, `isolation = "sandboxed"`, `driver = "sandboxed"`, `allowed_apps = ["LibreOffice", "Preview"]`), with `allow_screenshots = false`, `mask_sensitive_fields = true`, `require_approval_for_destructive = true`, and `cua:read` scope on dev operator/agent keys. |
| [`gap.cli.toml`](gap.cli.toml) | **Local CLI-Only Gateway** — binds `127.0.0.1:8080`, applies M17 `[server.runtime]` (`work_stealing`), `[gateway.fast_path]`, `[exec.micro_batch]`, and M18 `[router]` (`use_system_ca_bundle = true`, `pqc_tls_mode = "hybrid_preferred"`), and routes `infitrans_cli` Peer HTTP (`http://127.0.0.1:8091`) to `infitrans gap serve-connector --transport http --port 8091` (plus optional declarative `unix://`, `stdio://`, or `ssh://` peers). |
| [`gap.local-peer.toml`](gap.local-peer.toml) | **Declarative Local/IPC/SSH Peer Gateway (`GraphProtocol d39280a`, `FED-020`..`FED-022`)** — mounts `infitrans_cli` directly via `transport = "unix"` (`unix:///Users/you/.infitrans/run/cli.sock` inside a user-owned `0700` directory via `mkdir -p -m 0700 ~/.infitrans/run`, `trust = "T2"` default quarantine with `<gap:untrusted>` spotlighting, `cua:read` T2 read scope, and zero bearer passthrough), plus commented SHA-256-pinned `stdio://` and fixed-argv `ssh://` templates. On macOS, Seatbelt confines `stdio://` children to the binary, `work_dir`, and OS libraries — use self-contained binaries for `stdio://` and `transport = "unix"` for virtualenv Python CLI peers. |
| [`infitrans.openapi.json`](infitrans.openapi.json) | OpenAPI 3.0.3 (`v2.5.1`) contract for the **2B Hard Cutover** surface: binary/XLIFF streaming endpoints (`/api/upload`, `/api/download/{job_id}`, `/api/import-xliff`, `/api/upload/{job_id}/xliff`, `/api/jobs/{job_id}/xliff`, `/api/jobs/{job_id}/segments/reconstruct`, `/api/glossary/upload`, `/api/glossary/export`), minimal `GET /api/health` (`W-H6`), `/.well-known/jwks.json`, `/.well-known/agent-card.json`, `/graphql`, `/graphql/stream`, `/a2a`, `/ag-ui`, and `/api/gap/receipts/{job_id}`. Retired JSON CRUD paths are removed. |
| [`schema.graphql`](schema.graphql) | Canonical InfiTrans GraphQL supergraph SDL covering built-in `Query.gap.decide` (GQL-025, 2-key `NOUL` criteria `{"true","false"}`, conformal warnings `GAP_DECISION_ABSTAIN` / `GAP_DECISION_REVIEW` / `GAP_DECISION_TRUNCATED`), M19 CUA primitives (`cuaStatus`, `executionTier`, `spotlightAxTree`, `compileCuaMacro`, `evaluateCuaActionGate`), `@format(as: COLUMNAR)` (GQL-073), and all 45+ domain operations across `Query`, `Mutation`, and `Subscription`. |
| [`schema.cedarschema`](schema.cedarschema) | Canonical GraphProtocol v1.3.0+ (v2.2.0 compatible) Cedar entity & action schema including `transport_origin?: String`, `transport_uid?: Long`, `transport_fingerprint?: String` on `entity Principal`, loaded automatically alongside `policy.cedar` via `policy_dir = "."`. |
| [`policy.cedar`](policy.cedar) | Default-deny Cedar authorization policy (`20` rules covering `[[api_keys]]` scopes including `tasks:decide` & `cua:read`, `Group::` roles, admin separation for `AdminSchema`/`AdminPolicy`, tenant isolation, `resource has status` / `T2` / Rule-of-Two taint guards, four-eyes `context.approved && context.approverIsDifferent`, and `v1.3.0+` `offline_lan_pqc` / `ssh_tunnel` `TransportOrigin` restrictions). |

---

## 1. Validate Configuration & Cedar Policies

Every `gap/*.toml` file strictly conforms to GAP v2.2.0 `#[serde(deny_unknown_fields)]`, M22 `[a2a]` dual-tier runtime profile (`lite` default, fail-closed fleet introspection), M22/M23 `[branches.docs]` + optional `[branches.docs.uno_bridge]` (`gap.docs.toml`), M21 `[engine]` (`AdaptiveEngineConfig`, negative-only `SplitBlockBloomFilter` / `BinaryFuse8Filter` / `RotatingNegativeShield`, `engine.adaptive` doctor self-test), M17 `[server.runtime]` / `[gateway.fast_path]` / `[exec.micro_batch]` LMAX-inspired runtime controls, M18 `[router]` System-1 v2 + PQC HTTPS TLS (`use_system_ca_bundle`, `pqc_tls_mode`, `min_confidence`, `max_len`), M19 `[branches.browser]` / `[branches.computer]` CUA posture (`branches.cua`), `[auth]` HTTPS JWKS rules (`SEC-001`), `[limits]` + `[limits.cluster_quota]`, `[gateway.response_cache]`, `[transport_modes.*]`, and BLAKE3 API key hashing:

```bash
GAP_BIN=/Users/mike/Documents/GraphProtocol/target/debug/gap

$GAP_BIN policy check --dir /Users/mike/Documents/InfiTrans/gap
$GAP_BIN config check /Users/mike/Documents/InfiTrans/gap/gap.toml
$GAP_BIN config check /Users/mike/Documents/InfiTrans/gap/gap.cua.toml
$GAP_BIN config check /Users/mike/Documents/InfiTrans/gap/gap.docker.toml
$GAP_BIN config check /Users/mike/Documents/InfiTrans/gap/gap.prod.toml
$GAP_BIN config check /Users/mike/Documents/InfiTrans/gap/gap.cli.toml
$GAP_BIN config check /Users/mike/Documents/InfiTrans/gap/gap.local-peer.toml
```

Run full preflight diagnostics (`gap doctor`) and compiled branch snapshot inspection:

```bash
$GAP_BIN doctor --json --config /Users/mike/Documents/InfiTrans/gap/gap.toml
$GAP_BIN doctor --json --config /Users/mike/Documents/InfiTrans/gap/gap.cua.toml
$GAP_BIN doctor --json --config /Users/mike/Documents/InfiTrans/gap/gap.cli.toml
$GAP_BIN doctor --json --config /Users/mike/Documents/InfiTrans/gap/gap.local-peer.toml
INFITRANS_API_KEY=itk_read_demo SURREALDB_USER=root SURREALDB_PASS=root \
  $GAP_BIN doctor --json --config /Users/mike/Documents/InfiTrans/gap/gap.docker.toml
INFITRANS_API_KEY=itk_prod_demo SURREALDB_USER=root SURREALDB_PASS=strongpass \
  $GAP_BIN doctor --json --config /Users/mike/Documents/InfiTrans/gap/gap.prod.toml
$GAP_BIN snapshot show --config /Users/mike/Documents/InfiTrans/gap/gap.toml --json
```

---

## 2. Run the Gateway (Dual-Mode 1A + Default-On Docker)

### Option A: Thin Embedded Rust Gateway Crate (`file_translated_app/gateway/`)

InfiTrans ships an offline-vendored Rust binary crate ([`../file_translated_app/gateway/`](../file_translated_app/gateway/)) embedding `gap-server` (`embed-minimal`, `embed-ipc`, `s1`, `adapter-peer`, `adapter-openapi`, `adapter-surreal`, `adapter-browser`, `adapter-computer`) + `gap-transport` (`serve`, `serve_thread_per_core`, `ServeOptions`) + `gap-sec` with:
- `zero_mcp_and_proxy_middleware` (`LOW-06` + `LOW-1` hardened): inspects every trimmed normalized segment (`is_safe_binary_id_proxy_path` sparing case-sensitive lowercase `[A-Za-z0-9._-]+` ID routes `/api/jobs/<id>/xliff`, `/api/jobs/<id>/segments/reconstruct`, `/api/upload/<id>/xliff`, `/api/download/<id>` while blocking standalone `mcp`, `mcp `*/`mcp%`/`mcp;`/`mcp#`/`mcp?`/`mcp,`/`mcp:` unconditionally and blocking `mcp.`/`mcp-`/`mcp_` everywhere else including `/mcp%20v1`, `/ag-ui/mcp-v1`, `/api/download/mcp-1/mcp-2`, `/API/jobs/mcp-123/xliff`, `/foo/mcp%252f` -> `404 GAP_ZERO_MCP_POLICY`, even with `FRONTEND_DIR` set) and stripping untrusted forwarding, `X-GAP-*`, and transport provenance headers;
- `ops056_http_origin_middleware` (`403 GAP_FORBIDDEN` on spoofed provenance headers/JSON/GET-GraphQL queries + server-stamped `TransportOrigin::HttpServer` on `POST /graphql` & `/graphql/stream` SSE + async `EdDSA`/PQC JWKS validation via `GatewayJwksAuth` whenever `[auth]` sets `jwks_uri`/`issuer`/`audience`);
- **GAP v2.2.0 (M17..M23) Runtime, Docs/UNO, ArtifactRef/CostBudgetCap, A2A Profiles, Adaptive Engine, S1 v2, CUA & IPC**: `RuntimeTopology::WorkStealing` (`gap_transport::serve`) or `RuntimeTopology::ThreadPerCore` (`gap_transport::serve_thread_per_core` with `SO_REUSEPORT` shards + `CancellationToken` drain) via `[server.runtime]`, `enable_offline_lan` (`[transport_modes.offline_lan]`), warm BLAKE3 `SnapshotCache`, compiled operation fast-path & response-cache pre-parse flags (`[gateway.fast_path]`, single-underscore M17+M18 `GAP_ROUTER_*` + M19 `GAP_CUA_*` helper env filtering in `is_infitrans_helper_gap_env`), M18 `[router]` + 2-key `NOUL` criteria `{"true","false"}` validation on `Query.gap.decide`, M19 sandboxed `browser` & `computer` (`T2`, `CUA-001`..`CUA-016`), M20 cross-tenant `scope_snapshot_to_tenant` + standard `Idempotency-Key` enforcement, M22/M23 `adapter-docs` (`gap-ngc-docs` + UNO bridge), `ArtifactRef`/`CostBudgetCap`, `[a2a]` dual-tier profiles, optional hardened `local_ipc` UDS (`unix://` via `GAP_LOCAL_IPC_SOCKET`) speaking both JSON NDJSON (`{`) and **`GAPB` v1 binary framing** (pipelined `stream_id` & bounded `GapWireBatchRequest`), streaming `hyper_util` binary/JWKS/AG-UI proxying to FastAPI, and optional SPA static serving:

```bash
cd /Users/mike/Documents/InfiTrans/file_translated_app/gateway
cargo test --offline
cargo clippy --offline --all-targets -- -D warnings

# Run locally against gap/gap.toml -> backend on :8000 (plus optional UDS socket)
INFITRANS_BACKEND_URL=http://127.0.0.1:8000 \
  cargo run --offline -- --config /Users/mike/Documents/InfiTrans/gap/gap.toml
```

### Option B: Standalone Rust `gap` Binary (`gap.toml`, `gap.cli.toml`, or `gap hub`)

```bash
# Local full-stack dev gateway on http://127.0.0.1:8085
$GAP_BIN serve --config /Users/mike/Documents/InfiTrans/gap/gap.toml

# OR GAP v2.2.0 hub/exec/ls/search/schema/decide/cua/artifact-ref/cost-check CLI workflows
$GAP_BIN hub start --config /Users/mike/Documents/InfiTrans/gap/gap.toml
$GAP_BIN schema --config /Users/mike/Documents/InfiTrans/gap/gap.toml

# OR Local CLI-only mode (Terminal 1: CLI NGC HTTP or UDS, Terminal 2: GAP gateway)
infitrans gap serve-connector --transport http --port 8091
$GAP_BIN serve --config /Users/mike/Documents/InfiTrans/gap/gap.cli.toml
```

### Option C: Default-On Docker Compose Pod (`gap` + `gap-upstream`)

Inside `file_translated_app/`, the Zero-MCP GAP pod is **enabled by default** alongside `app`, `surrealdb`, and `minio` (no `--profile gap` flag required):
- **`gap`** runs `caddy:2-alpine` with [`../file_translated_app/Caddyfile.gap`](../file_translated_app/Caddyfile.gap) on `:8080` (exposed on `127.0.0.1:${GAP_PORT:-8085}` in dev), blocking all normalized/percent-encoded `/mcp*` and traversal requests with `404 GAP_ZERO_MCP_POLICY` and stripping spoofed `OPS-056` headers before proxying to `127.0.0.1:18080` (`flush_interval -1`).
- **`gap-upstream`** runs `${GAP_IMAGE:-ghcr.io/graphprotocol/gap:v2.2.0}` inside `network_mode: "service:gap"` (sharing pod loopback ONLY; zero bridge DNS alias and zero published ports), mounting `../gap:/etc/gap:ro` and listening strictly on `127.0.0.1:18080`.

```bash
cd /Users/mike/Documents/InfiTrans/file_translated_app
export SURREALDB_PASS=root
export INFITRANS_API_KEY=itk_read_...
export AUTH_ED25519_PRIVATE_KEY="$(cat ed25519-pkcs8.pem)"
docker compose up -d
```

For production with TLS termination (`docker-compose.prod.yml` points `gap-upstream` at [`gap.prod.toml`](gap.prod.toml)), [`../file_translated_app/Caddyfile`](../file_translated_app/Caddyfile) enforces edge `@blocked_mcp` + traversal `404` blocking, routes `/gap-gateway/*` (prefix-stripped) to federated `gap:8080` (`Caddyfile.gap`), and routes `/graphql`, `/graphql/stream`, `/a2a`, `/message:*`, `/tasks*`, `/ag-ui*`, `/.well-known/*`, binary `/api/*`, `/api/health`, `/api/gap/*`, and the SPA fallback to `app:8000` (with `flush_interval -1` for SSE).

### Production Peer Authentication

Authenticate outbound Rust GAP `[[branches]]` (`protocol = "peer"`) with **mTLS** (`tls_ca_secret`, `tls_cert_secret`, `tls_key_secret`, `pinned_spiffe_id`) and **RFC 8693 OAuth Bearer token exchange** (`needs_end_user_delegation`, `resource_indicator`).

### All 4 Local Single-Supergraph Models

| Model | Mechanism | Usage |
| :--- | :--- | :--- |
| **A. In-Process Subgraph** (`FED-013`) | `InfiTransInprocConnector` (`0` process, `0` socket) | `infitrans-gateway --enable-inproc-branch` (or `INFITRANS_INPROC_BRANCH=1`) mounts `inprocListLanguages`, `inprocListDomains`, `inprocResolveModelRoute`, `inprocDecideDomain`, `inprocDecideQuality`, `inprocEngineStatus` directly into the Supergraph. |
| **B. Serverless `stdio://`** (`FED-021`, `SEC-062`) | Standalone Rust `infitrans-peer-stdio` (runs natively inside macOS Seatbelt / Linux `bwrap`) | `infitrans gap emit-config --peer-transport stdio --peer-endpoint auto --peer-sha256 auto --peer-idle-ttl-ms 60000` (auto-discovers & SHA-256-pins `infitrans-peer-stdio`, default `trust = "T2"`). |
| **C. Local IPC (`unix://` / `npipe://`)** (`FED-020`, `OPS-055`) | `UdsPeerTransport` (`0600` socket in `0700` dir); `npipe://` config-validated | `gap.local-peer.toml` + `infitrans gap serve-connector --transport uds`. `--local-ipc-named-pipe npipe://./pipe/infitrans-gap` validates and emits `gap.toml` `named_pipe`; runtime listener currently uses `unix://` pending upstream GraphProtocol Windows named-pipe backend (`localIpcNamedPipeRuntime: false`). |
| **Pure CLI Adapter (`protocol = "cli"`)** (`CMP-060`, `SEC-061`) | `gap-ngc-cli` invoking SHA-256-pinned `infitrans-peer-stdio cli <subcommand>` | `infitrans gap emit-config --cli-command auto --cli-sha256 auto` mounts `cliListLanguages`, `cliListDomains`, `cliResolveModelRoute`, `cliDecideDomain`. |

---

## 3. Verify W3C VC v2.0 Execution Receipts (`gap receipt verify`)

InfiTrans emits W3C Verifiable Credentials v2.0 (`GapExecutionReceipt`) signed with `eddsa-jcs-2022` (Ed25519 over RFC 8785 JCS) from both the CLI (`infitrans translate ... --emit-receipt`) and the web backend (`GET /api/gap/receipts/{job_id}`).

```bash
# Translate with receipt emission
infitrans translate -f sample.docx -t vi --emit-receipt --json

# Cross-verify offline using the Rust GAP binary
$GAP_BIN receipt verify \
  output/sample_vi.receipt.vc.json \
  --pubkey output/sample_vi.pub.pem \
  --json
```

---

## 4. API Key Hygiene (`[[api_keys]]`)

GAP configurations **never** store raw API keys (`INV-15`); only 64-character lowercase BLAKE3-256 digests (`key_hash`) appear in `gap*.toml`. Generate fresh tokens out-of-band (`python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`), compute their BLAKE3-256 hex digest (`b3sum` or `infitrans.engine.gap_crypto.blake3_hex`), and replace dev digests plus `SecretRef` (`env://`, `file:///`, `secret://`) upstream auth blocks before staging or production deployment.
