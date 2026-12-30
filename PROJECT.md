# Project: InfiTrans Production Audit Remediation & Hardening

## Architecture
InfiTrans is an enterprise multi-modal document translation platform operating in two parallel runtime modes:
1. **InfiTransCLI (`InfiTransCLI/infitrans/`)**: Standalone CLI tool powered by Click, with an engine architecture consisting of extractors, segmenters, LLM translator, format reconstructors, and an 11-step verification suite. Integrates with the Omni ecosystem via declarative tools (`tool.toml`), harness substrate (`harness2_substrate.py`), and external skill (`SKILL.md`) with strictly zero MCP dependencies.
2. **Web Application (`file_translated_app/`)**: Full-stack application featuring a FastAPI backend (`backend/app/`), SurrealDB v3.2.4 database, MinIO object storage, Celery/worker pool execution, Web3 Solana wallet authentication + API key dual-auth, and SvelteKit frontend (`frontend/`).
3. **Engine-Backend Symmetry**: Strict 1:1 code parity between `InfiTransCLI/infitrans/engine/*` and `file_translated_app/backend/app/agent/*` (including byte-identical `gap_crypto.py` and 1:1 mirrored `gap_protocol.py`), plus 1:1 byte parity across all 41 prompt rule/skill files.
4. **Native GraphProtocol (GAP v2.0.1, 1A + 2B + 3 Strict Zero-MCP, Milestone M17 + M18 + M19 + M20 r7-r12 + M21)**: Both CLI (`infitrans gap`, `gap_cli_connector.py`) and Backend (`/graphql`, `/graphql/stream`, `/a2a`, `/ag-ui*`, `/gap/ngc/v1/*`, `/api/gap/*`, `/.well-known/jwks.json`, `/.well-known/agent-card.json`, plus streaming binary `/api/*`) operate on GraphProtocol v2.0.1 with EdDSA JWKS auth, W3C VC v2.0 `eddsa-jcs-2022` receipts, M21 Adaptive Hardware-Symbiotic Engine (`OPT-001`..`OPT-016`, `ADR-057`..`ADR-059`: `[engine]` config, `HardwareProfile`, `AdaptiveSelector`, wire-compatible `GSBF` `SplitBlockBloomFilter`, dual-window `RotatingNegativeShield`, `Query.gap.engineStatus`, `infitrans gap engine-status`, `engine.adaptive` doctor check), M20 r7-r12 zero-`unsafe` hardening (`gap-approval-v2` tenant/branch/TTL-bound proofs, standard `Idempotency-Key`, cross-tenant snapshot isolation, O(N) memoized billion-laughs fragment DAG guard, bounded URL/JSON-escaped `GapRedactor`, gateway `R12-L-01..04` pre-guard fixes), System-1 Decision v2 `Query.gap.decide`, M19 Sandboxed Computer-Use (`CUA-001`..`CUA-016`), LMAX Disruptor `[server.runtime]`, `[gateway.fast_path]`, `[exec.micro_batch]`, `GAPB` v1 binary Protobuf UDS framing, warm BLAKE3 `SnapshotCache`, `[limits.cluster_quota]`, 9-scheme `EndpointUri`, `TransportOrigin` provenance verification, and Zero MCP (`/mcp*` blocked with `404`). Gateway federation is provided both by the thin offline-vendored Rust crate `file_translated_app/gateway/` (`gap-server` `embed-minimal` + `embed-ipc` + `adapter-browser` + `adapter-computer`) and the default-on Docker `gap` service using `gap/`.

---

## Feature Inventory
| # | Feature | Description | Milestone | Source |
|---|---------|-------------|-----------|--------|
| 1 | E-C1 | `_translate_visual` exception chaining (`raise ... from run_exc`) | M1 | full_audit_report §Group1 |
| 2 | E-C2 | Progress counter accumulates batch size (`len(batch)`) to prevent >100% overflow | M1 | full_audit_report §Group1 |
| 3 | E-C3 | `_parse_context_json` catches `(json.JSONDecodeError, ValueError)` on fallback | M1 | full_audit_report §Group1 |
| 4 | E-H1 | Windows path compatibility using `pathlib.Path(p).is_absolute()` in config | M1 | full_audit_report §Group1 |
| 5 | E-H2 | `MODEL_VISION` cloud warning when `LLM_BACKEND=ollama` | M1 | full_audit_report §Group1 |
| 6 | E-H3 | Align default `xliff_version` to `"2.1"` across CLI, Backend, tool.toml, SKILL.md, and docs | M1 | full_audit_report §Group1 |
| 7 | E-H4 | Fix model routing logic condition using `and` (`self.model == pre_model and new_model != settings.MODEL`) | M1 | full_audit_report §Group1 |
| 8 | E-H5 | XLIFF duplicate source text handling using `setdefault` or positional matching | M1 | full_audit_report §Group1 |
| 9 | E-H6 | Align `--domain auto` support across `cli.py`, `domains` command, `tool.toml`, and `SKILL.md` | M1 | full_audit_report §Group1 |
| 10 | E-H7 | PDF `needs_review` accounting for DOM audit overflow/overlap | M1 | full_audit_report §Group1 |
| 11 | E-H8 | PDF per-page layout similarity gate and retry loop in `translate_pdf` | M1 | full_audit_report §Group1 |
| 12 | E-H9 | Strip thinking-model `<think>...</think>` tags before OCR validation | M1 | full_audit_report §Group1 |
| 13 | E-H10 | Correct comment on `fallback_pool` `reversed()` comprehension in `pairing.py` | M1 | full_audit_report §Group1 |
| 14 | E-M1 | Shared cache for PDF page rasterization in verify suite | M1 | full_audit_report §Group1 |
| 15 | E-M2 | Extract `_is_poisoned_cache` helper in `translator.py` | M1 | full_audit_report §Group1 |
| 16 | E-M3 | `_load_dotenv` loop variable cleanup in `config.py` | M1 | full_audit_report §Group1 |
| 17 | E-M4 | Track `ensured_model` in `_translate_markdown_incremental` to minimize model load calls | M1 | full_audit_report §Group1 |
| 18 | E-M5 | Deterministic equal-gap tie-break in punctuation absorption | M1 | full_audit_report §Group1 |
| 19 | E-M6 | Preserve user override key position in glossary order list | M1 | full_audit_report §Group1 |
| 20 | E-M7 | Validate `config set` keys against known settings | M1 | full_audit_report §Group1 |
| 21 | E-M8 | Configurable `DOM_AUDIT_TIMEOUT_SECS` in `regenerate.py` | M1 | full_audit_report §Group1 |
| 22 | E-M9 | Flag `needs_review` on non-PDF image size mismatch resampling | M1 | full_audit_report §Group1 |
| 23 | E-M10 | Display vision model in CLI status header when running vision pipeline | M1 | full_audit_report §Group1 |
| 24 | E-L1 | Verify OOXML comment/extended parts in DOCX residue scan | M1 | full_audit_report §Group1 |
| 25 | P2 | Mirror TM snippet injection sanitization to CLI `translator.py` | M1 | full_audit_report §Parity |
| 26 | P3 | Align `needs_review` computation structure between CLI and backend `orchestrator.py` | M1 | full_audit_report §Parity |
| 27 | OPT-PROMPT | Target `rules/formats/ooxml.md` for XML tag invariants in `optimize-prompts` | M1 | full_audit_report §Group1 |
| 28 | PARITY-CODE | Strict 1:1 code parity between `infitrans/engine/*` and `backend/app/agent/*` | M1 | ORIGINAL_REQUEST §R1 |
| 29 | PARITY-PROMPT | Strict 1:1 byte-identical parity across all 41 prompt files | M1 | ORIGINAL_REQUEST §R1 |
| 30 | W-C1 | Remove recipient-only fallback in billing SPL verification; require sender verification | M2 | full_audit_report §Group2 |
| 31 | W-C2 | Atomic API key quota check and increment in SurrealDB to prevent TOCTOU race | M2 | full_audit_report §Group2 |
| 32 | W-C3 | JWT revocation support with `jti` claim check and invalidation on logout/disable | M2 | full_audit_report §Group2 |
| 33 | W-H1 | Parameterize RELATE queries with `type::record` in `database.py` | M2 | full_audit_report §Group2 |
| 34 | W-H2 | Safely handle SDK v2 `create` returning list before indexing `['id']` | M2 | full_audit_report §Group2 |
| 35 | W-H3 | Enforce column allowlists for profile and user update SET clauses | M2 | full_audit_report §Group2 |
| 36 | W-H4 | Add public `pool.is_active(job_id)` method in `worker.py` | M2 | full_audit_report §Group2 |
| 37 | W-H5 | Clarify and enforce `REGISTRATION_ENABLED` semantics for wallet auth | M2 | full_audit_report §Group2 |
| 38 | W-H6 | Strip internal topology from public `/api/health` and update `(marketing)/api-docs/+page.svelte` | M2 | full_audit_report §Group2 |
| 39 | W-H7 | Require authentication for `/api/model-routes` | M2 | full_audit_report §Group2 |
| 40 | W-H8 | Sanitize client-facing SSE error messages in `orchestrator.py` | M1 | full_audit_report §Group2 |
| 41 | W-M1 | Prevent concurrent redundant reconnect storms in database `_safe_call` | M2 | full_audit_report §Group2 |
| 42 | W-M2 | Atomic drop-oldest and put in event bus overflow | M2 | full_audit_report §Group2 |
| 43 | W-M3 | Block default SurrealDB credentials `root/root` in production | M2 | full_audit_report §Group2 |
| 44 | W-M4 | Robust ISO datetime parsing with timezone offset | M2 | full_audit_report §Group2 |
| 45 | W-M5 | Safely guard `infitrans.config` import in `spill.py` | M2 | full_audit_report §Group2 |
| 46 | W-M6 | Align `omni run` invocation syntax in `harness2_substrate.py` | M2 | full_audit_report §Group2 |
| 47 | W-M7 | Initialize `temp_output_path: str | None = None` before try in `segments.py` | M2 | full_audit_report §Group2 |
| 48 | W-L1 | Transition SSE streaming to fetch with `Authorization: Bearer` header | M2 | full_audit_report §Group2 |
| 49 | W-L2 | Stable username display in frontend auth store | M2 | full_audit_report §Group2 |
| 50 | W-L3 | Ensure container HEALTHCHECK dependencies exist in production Dockerfile | M2 | full_audit_report §Group2 |
| 51 | W-L4 | Synchronize CLI + External Skill + Declarative Tool in omni_integration with no MCP | M2 | full_audit_report §Group2 |
| 52 | D-H1 | Document `--incremental`, `--sidecar`, `--spill` flags in CLI reference, README, SKILL.md | M3 | full_audit_report §Group3 |
| 53 | D-H2 | Document `verify-pair` and `optimize-prompts` commands | M3 | full_audit_report §Group3 |
| 54 | D-H3 | Update verification suite documentation (5 mandatory + up to 6 conditional checks) | M3 | full_audit_report §Group3 |
| 55 | D-H4 | Update `SKILL.md` frontmatter, autotrigger, commands, parameters; pass `omni skill validate` | M3 | full_audit_report §Group3 |
| 56 | D-H5 | Correct `DEFAULT_MODEL` to `MODEL` in unified runbook | M3 | full_audit_report §Group3 |
| 57 | D-H6 | Replace generic SvelteKit scaffold README with comprehensive InfiTrans frontend docs | M3 | full_audit_report §Group3 |
| 58 | D-H7 | Update SurrealDB version documentation to v3.2.4 | M3 | full_audit_report §Group3 |
| 59 | D-M1 | Fix stale line-number references in CLI reference | M3 | full_audit_report §Group3 |
| 60 | D-M2 | Update displayed settings count to 22 in CLI reference | M3 | full_audit_report §Group3 |
| 61 | D-M3 | Add required `-f` flag to all CLI examples in unified runbook and README | M3 | full_audit_report §Group3 |
| 62 | D-M4 | Update `BATCH_MAX_SEGMENTS` default documentation to 12 | M3 | full_audit_report §Group3 |
| 63 | D-M5 | Correct orchestrator docstring regarding native zipfile/XML vs python-docx/openpyxl | M3 | full_audit_report §Group3 |
| 64 | D-M6 | Update auth architecture documentation to reflect wallet and JWT auth | M3 | full_audit_report §Group3 |
| 65 | D-M7 | Align segment and XLIFF endpoint paths with FastAPI routes in PROJECT_MAP.md | M3 | full_audit_report §Group3 |
| 66 | D-M8 | Update module catalog in modules.md | M3 | full_audit_report §Group3 |
| 67 | D-M9 | Remove unsupported Groq from architecture diagrams and docs | M3 | full_audit_report §Group3 |
| 68 | D-L1 | Reconcile BUG-1 Anthropic remediation description | M3 | full_audit_report §Group3 |
| 69 | D-L2 | Correct SKILL.md anti-pattern note regarding verification coverage | M3 | full_audit_report §Group3 |
| 70 | D-L3 | Document `.tsv` and `.xlsx` support in glossary documentation | M3 | full_audit_report §Group3 |
| 71 | E2E-TESTS | 4-Tier opaque-box test suite publishing `TEST_READY.md` | E2E Track | ORIGINAL_REQUEST §R4 |
| 72 | E2E-PASS | 100% full pass on CLI tests (1,058+) and Backend tests (1,222+) | M4 | ORIGINAL_REQUEST §R4 |
| 73 | QUALITY-GATE | 0 ruff errors, 0 svelte-check errors, Grade A omni skill validate | M4 | ORIGINAL_REQUEST §R4 |
| 74 | ADVERSARIAL | Tier 5 adversarial coverage hardening & forensic integrity audit | M4 | ORIGINAL_REQUEST §R4 |
| 75 | EPUB-2.1 | Full EPUB 2 & EPUB 3 OCF ebook translation (`reconstructor/epub.py`, `verify_epub`, `rules/formats/epub.md`, Calibre CSS monospace code skipping, HTML `<dc:description>`, XLIFF round-trip, v2.1.0 release) | v2.1.0 | EPUB Expansion |
| 76 | GAP-CORE | Native `gap_crypto.py` (BLAKE3, RFC 8785 JCS, `eddsa-jcs-2022` W3C VC v2.0 + fail-closed `REC-011` PQC verification, EdDSA JWTs, `ApprovalProof` v1/`gap-approval-v2`, `AuditAnchorV2`, bounded URL/JSON-escaped `GapRedactor`, RFC 10073 SAS / `gap-pair://`, `SnapshotCache` integrity), `gap_protocol.py` (`gap.ngc.v1`, AG-UI v1.0, A2A v1.0, M21 `AdaptiveEngineConfig`/`HardwareProfile`/`AdaptiveSelector`/`SplitBlockBloomFilter`/`RotatingNegativeShield`/`run_adaptive_engine_self_test`, `TraceExtension` `INV-20`, `PersistedQueryRegistry`, `TransportOrigin`, `EndpointUri`, `RuntimeProfileConfig`, `FastPathConfig`, `MicroBatchConfig`, `RouterSectionConfig`, CUA primitives, `SnapshotCacheEnvelope`, `TenantMicroBatchCoalescer`, `GAPB` v1 binary codec, `GapOperationCache`, pre-parse `GapResponseCache`, `scale_cluster_quota`, `GapGatewayClient` & `NgcStdioServer`), & `system1.py` mirrored 1:1 between CLI & Backend | GAP-2.0.1 | GAP v2.0.1 M21 Integration |
| 77 | GAP-WEB-CLI | Web `/graphql`, `/graphql/stream`, `/a2a`, `/message:*`, `/tasks*`, `/.well-known/jwks.json`, `/ag-ui*`, `/gap/ngc/v1/*`, `/api/gap/*` facade (`2B` Hard Cutover, `v2.5.1`), M21 `Query.gap.engineStatus` + warmed `RotatingNegativeShield` fronting `ngc_idempotency`, `X-GAP-Operation-Cache` + `X-GAP-Fast-Path: pre-parse`, 2-key `NOUL` validation & conformal `Query.gap.decide`, M19 CUA, M20 `gap-approval-v2` + `Idempotency-Key`, SurrealDB `execution_receipts`/`ngc_idempotency`/`a2a_tasks`, worker receipt emission, SvelteKit UI (`getEngineStatus`, `validateAdaptiveEngineConfig`), `infitrans gap` CLI commands (`engine-status`, `[engine]` emit flags), and `--emit-receipt` | GAP-2.0.1 | GAP v2.0.1 M21 Integration |
| 78 | GAP-GATEWAY | Turnkey `gap/` Rust gateway kit (`gap.toml`, `gap.cua.toml`, `gap.docker.toml`, `gap.prod.toml`, `gap.cli.toml` all carrying `[engine]`, `[server.runtime]`/`[gateway.fast_path]`/`[exec.micro_batch]`/`[router]`/`[branches.browser]`/`[branches.computer]`, 20-rule `policy.cedar`, `schema.cedarschema`, `infitrans.openapi.json`, `schema.graphql` w/ `engineStatus`), default-on Compose (`ghcr.io/graphprotocol/gap:v2.0.1`) + Caddy CEL edge routing, thin Rust embedded gateway `file_translated_app/gateway/` (`runtime.hardware_profile()`, `runtime.engine_config()`, `GAP_ENGINE_*` filtering, `R12-L-01..04` pre-guard fixes), and `docs/gap_integration.md` | GAP-2.0.1 | GAP v2.0.1 M21 Integration |

---

## Milestones
| # | Name | Scope | Dependencies | Status |
|---|------|-------|-------------|--------|
| M1 | Engine & CLI Parity Fixes | Items 1–29, 40 (Group 1 issues, P2, P3, prompt fix, W-H8 path sanitization, 1:1 code & prompt parity) | None | DONE |
| M2 | Web App, Security & Omni Fixes | Items 30–39, 41–51 (Group 2 issues: SPL billing, quota, JWT revocation, SurrealQL, public endpoints, frontend) | None | DONE |
| M3 | Documentation & External Skills | Items 52–70 (Group 3 issues: CLI reference, READMEs, runbooks, SKILL.md, tool.toml, PROJECT_MAP) | None | DONE |
| E2E | E2E Testing Track | Item 71 (Design 4-tier requirement-driven opaque-box test suite, publish TEST_READY.md) | None | DONE |
| M4 | Final Integration, Test Pass & Hardening | Items 72–74 (100% E2E tests, full regression pass, Tier 5 adversarial hardening, forensic integrity audit) | M1, M2, M3, E2E | DONE |
| GAP-2.0.1 | Native GraphProtocol M17+M18+M19+M20+M21 Integration (1A + 2B + 3 Zero-MCP) | Items 76–78 (`gap.ngc.v1` HTTP/stdio/UDS, `GAPB` v1 binary Protobuf framing, GraphQL 45+ op 2B Hard Cutover, System-1 Decision v2 `Query.gap.decide` + `gemini_decisions`/`jev_lts`/`laya_serve` (`Vega-U`) + 2-key `NOUL` criteria + conformal warnings + PQC `[router]`, M19 Sandboxed Computer-Use (`[branches.browser]`, `[branches.computer]`, `CUA-001`..`CUA-016`, `SnapshotCacheEnvelope`, `TenantMicroBatchCoalescer`), M20 `gap-approval-v2` + `Idempotency-Key` + fragment-DAG pre-guard + cross-tenant snapshot scoping + `[R12-L-01..04]`, M21 Adaptive Hardware-Symbiotic Engine (`[engine]`, `OPT-001`..`OPT-016`, `ADR-057`..`ADR-059`, `GSBF` v1 `SplitBlockBloomFilter`, warmed single-worker `RotatingNegativeShield`, `HardwareProfile`, `engineStatus`), `@format(as: COLUMNAR)`, EdDSA JWKS (TLS via `gap-net`), A2A v1.0, AG-UI v1.0, W3C VC v2.0 receipts, `embed-ipc`, LMAX `[server.runtime]`/`[gateway.fast_path]`/`[exec.micro_batch]`, `ThreadPerCore` `SO_REUSEPORT`, `offline_lan`, `OperationCache`, pre-parse `ResponseCache`, `SnapshotCache`, `cluster_quota`, `EndpointUri`, `TransportOrigin`, `file_translated_app/gateway/`, default-on `gap` Compose/Caddy) | M4 | IN_PROGRESS |

---

## Interface Contracts

### M1 (Engine & CLI) ↔ M2 (Backend App & Omni)
- **`orchestrator.py`**: Exclusively owned by M1. M1 implements exception chaining (E-C1), XLIFF defaults (E-H3), model routing (E-H4), and SSE error message sanitization (W-H8) in both `InfiTransCLI/infitrans/engine/orchestrator.py` and `file_translated_app/backend/app/agent/orchestrator.py`.
- **`translator.py`**: Exclusively owned by M1. Implements progress counter (E-C2), parse resilience (E-C3), TM snippet sanitization (P2), and `_is_poisoned_cache` (E-M2) across CLI and backend.
- **`spill.py`**: Owned by M2. Safely guards `infitrans.config` import so it functions in both standalone CLI and backend/worker environments.
- **`harness2_substrate.py`**: Owned by M2. Fixes CLI invocation syntax to pass `<task>` positionally rather than `--prompt`.
- **`auth.py` / `database.py`**: Owned by M2. Provides atomic quota increments, `type::record` parameterized RELATE queries, and `jti` JWT revocation.
- **`worker.py`**: Owned by M2. Exposes public `pool.is_active(job_id) -> bool`.

### M2 (Backend App) ↔ M3 (Docs & External Skills)
- **Endpoints & Schemas**: M3 documents actual routes verified by M2: `GET /api/jobs/{id}/segments`, `PUT /api/jobs/{id}/segments/{idx}`, `POST /api/jobs/{id}/segments/approve-all`, `POST /api/jobs/{id}/segments/reconstruct`, `POST /api/import-xliff`, `POST /api/jobs/{id}/xliff`.
- **Public `/api/health` Payload**: M2 strips internal topology (`model`, `llm_backend`, `workers`); M2/M3 update `(marketing)/api-docs/+page.svelte` and documentation accordingly.

### GAP v2.0.1 Native Integration Contracts (1A + 2B + 3 Zero-MCP, M17 + M18 + M19 + M20 + M21)
- **Crypto & Wire Symmetry**: `InfiTransCLI/infitrans/engine/gap_crypto.py` and `file_translated_app/backend/app/agent/gap_crypto.py` maintain byte-identical cryptographic output; `gap_protocol.py` and `system1.py` mirror 1:1 across CLI and Backend (`GAP_PROTOCOL_VERSION = "2.0.1"`, wire-compatible `GSBF` v1 `SplitBlockBloomFilter`, bounded `RotatingNegativeShield`).
- **Turnkey Gateway Bundle (`gap/`)**: `gap/gap.toml`, `gap/gap.cua.toml`, `gap/gap.docker.toml`, `gap/gap.prod.toml`, `gap/gap.cli.toml`, and 20-rule `gap/policy.cedar` (`gap/schema.cedarschema`) must remain 100% compliant with `gap config check` (`#[serde(deny_unknown_fields)]`) and `gap policy check` with M21 `[engine]`, `[server.runtime]`, `[gateway.fast_path]`, `[exec.micro_batch]`, `[router]` (`use_system_ca_bundle`, `pqc_tls_mode`, `min_confidence`, `max_len`), M19 `[branches.browser]`/`[branches.computer]` (`T2`, sandboxed `allow_local_desktop = false` in prod), `[auth]` EdDSA JWKS verification, `[transport_modes.*]`, `[gateway.response_cache]`, `[limits.cluster_quota]`, and Strict Zero-MCP (`/mcp*` -> `404`).
- **Thin Embedded Gateway (`file_translated_app/gateway/`)**: Compiles offline `--locked` via `.cargo/config.toml` + `gap-server` (`embed-minimal` + `embed-ipc` + `adapter-browser` + `adapter-computer`) + `gap-net` (`rustls` + `EgressGuard` TLS for `https://` `jwks_uri` in prod) + `gap-transport` (`serve` / `serve_thread_per_core` `SO_REUSEPORT`) + `gap-sec`, wires `enable_offline_lan` for `[transport_modes.offline_lan]`, normalizes paths (`%xx`/dot/matrix) rejecting traversal & `LOW-06` + `LOW-1` (`/mcp*`, `/mcp%20v1`, `/ag-ui/mcp-v1`, `/api/download/mcp-1/mcp-2`, `/API/jobs/mcp-123/xliff`, `/foo/mcp%252f` while sparing case-sensitive lowercase `[A-Za-z0-9._-]+` binary routes like `/api/jobs/mcp-123/xliff`) before SPA fallback, enforces `zero_mcp_and_proxy_middleware` (`404 GAP_ZERO_MCP_POLICY`) and `ops056_http_origin_middleware` (`403 GAP_FORBIDDEN` on normalized spoofed headers, JSON provenance keys/`extensions.gap.origin` with `variables.metadata.origin` permitted, `POST /graphql` SSE, `/graphql/stream`, `/gap.ngc.v1.*`, `/ag-ui*`, and `GET /graphql*` query params, plus `GatewayJwksAuth` EdDSA JWKS JWT validation over HTTP/HTTPS and `TransportOrigin::HttpServer` stamping), filters single-underscore `GAP_*` helper env vars (`is_infitrans_helper_gap_env`, including M17, M18 `GAP_ROUTER_*`, M19 `GAP_CUA_*`, M21 `GAP_ENGINE_*`, and `GAP_JWKS_CA_CERT_FILE`), strips `Connection`/forwarding/internal/all 26 transport provenance headers with `60 MiB` / `1 MiB` body limits, supports `local_ipc` UDS (`GAPB` v1 binary + NDJSON `{`) + warm `SnapshotCache` + Cedar `TransportOrigin` & CUA Rule-of-Two policies behind `InfiTransGatewayRuntime`, and proxies streaming binary `/api/*`, `/api/health`, `/.well-known/jwks.json`, and `/ag-ui*` to FastAPI.
- **Default-On Docker Pod & Caddy Edge**: `file_translated_app/docker-compose.yml` splits the Zero-MCP gateway pod into `gap` (`caddy:2-alpine` + `Caddyfile.gap` with explicit `route` CEL blocks checking `{http.request.orig_uri}`, `{http.request.orig_uri.path}`, `{http.request.uri.path}`, `LOW-2` literal `:` in `@blocked_mcp` while keeping `/message:send` & `/message:stream` working, default-deny `@allowed_gap` allow-list, and `(strip_ops056)`) and `gap-upstream` (`ghcr.io/graphprotocol/gap:v2.0.1`, `network_mode: "service:gap"`, listening strictly on `127.0.0.1:18080`, `docker-compose.prod.yml` enforcing all 13 required env vars + `${GAP_PROD_CONFIG:-../gap/gap.prod.toml}` with `infitrans-prod-sentinel` (`scopes = []`) for `gap doctor`, `GAP_RESPONSE_CACHE_ENABLED=true`, `GAP_CLUSTER_REPLICAS=2`, `GAP_OPERATION_CACHE_ENABLED=true`, `GAP_PRE_PARSE_RESPONSE_CACHE=true`, with `GAP_CUA_*` and all 9 `GAP_ENGINE_*` scoped to `app`; stock `gap serve` authenticates callers solely via static `[[api_keys]]` while `app:8000` and `infitrans-gateway` verify EdDSA JWKS JWTs), while `Caddyfile` blocks `/mcp*`, `/foo/mcp-v1`, `/foo/mcp%3a`, `/a/b/mcp-2`, `/gap-gateway/mcp*`, control chars, and traversal variants inside explicit `route` CEL blocks (`404`, sparing exact `[A-Za-z0-9._-]+` binary/XLIFF ID routes like `/api/jobs/mcp-123/xliff`), routes `/gap-gateway/*` to `gap:8080`, strips headers via `(strip_ops056)` across all upstream proxies, and routes `/graphql*`, `/a2a`, `/message:*`, `/tasks*`, `/ag-ui*`, `/.well-known/*`, binary `/api/*`, `/api/health`, `/api/gap/*`, and the SPA to `app:8000`.

---

## Code Layout

### M1 Exclusive File Boundaries
- `InfiTransCLI/infitrans/engine/**` (all 35 engine modules)
- `file_translated_app/backend/app/agent/**` (all 35 mirrored agent modules)
- `InfiTransCLI/infitrans/prompts/**` (all 41 prompt files)
- `file_translated_app/backend/app/prompts/**` (all 41 mirrored prompt files)
- `InfiTransCLI/infitrans/cli.py`
- `InfiTransCLI/infitrans/config.py`
- `file_translated_app/backend/app/config.py`
- `InfiTransCLI/tests/**`

### M2 Exclusive File Boundaries
- `file_translated_app/backend/app/routes/**` (`billing.py`, `auth.py`, `admin.py`, `jobs.py`, `segments.py`, `wallet_auth.py`, etc.)
- `file_translated_app/backend/app/database.py`
- `file_translated_app/backend/app/auth.py`
- `file_translated_app/backend/app/worker.py`
- `file_translated_app/backend/app/event_bus.py`
- `file_translated_app/backend/app/main.py`
- `file_translated_app/backend/tests/**`
- `file_translated_app/frontend/src/**` (`api.ts`, `stores/auth.ts`, `routes/**`)
- `file_translated_app/Dockerfile`
- `InfiTransCLI/omni_integration/spill.py`
- `InfiTransCLI/omni_integration/harness2_substrate.py`
- `InfiTransCLI/omni_integration/dsh_plugin/**`

### M3 Exclusive File Boundaries
- `InfiTransCLI/docs/**` (`cli_reference.md`, `architecture.md`, `modules.md`, `omni_integration.md`)
- `InfiTransCLI/README.md`
- `README.md` (root project README)
- `docs/**` (`unified_runbook.md`, `comparative_architecture.md`, `technical_audit.md`)
- `file_translated_app/docs/**` (`PROJECT_MAP.md`)
- `file_translated_app/frontend/README.md`
- `InfiTransCLI/omni_integration/SKILL.md`
- `InfiTransCLI/omni_integration/tool.toml`

### E2E Testing Track File Boundaries
- `tests/e2e/**` (or dedicated test runner at project root)
- `TEST_INFRA.md`
- `TEST_READY.md`

### GAP v2.0.1 Files Overview
- `InfiTransCLI/infitrans/engine/{gap_crypto.py, gap_protocol.py, system1.py}`, `InfiTransCLI/infitrans/gap_cli_connector.py`
- `file_translated_app/backend/app/agent/{gap_crypto.py, gap_protocol.py, system1.py}`, `file_translated_app/backend/app/routes/{gap_ngc.py, gap_facade.py}`
- `file_translated_app/gateway/{Cargo.toml, .cargo/config.toml, src/lib.rs, src/main.rs, tests/gateway_integration.rs}`
- `file_translated_app/frontend/src/lib/gap.ts`
- `gap/{gap.toml, gap.cua.toml, gap.docker.toml, gap.prod.toml, gap.cli.toml, policy.cedar, schema.cedarschema, infitrans.openapi.json, schema.graphql, README.md}`
- `file_translated_app/{docker-compose.yml, docker-compose.prod.yml, Caddyfile, Caddyfile.gap}`
- `docs/gap_integration.md`
