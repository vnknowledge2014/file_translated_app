# InfiTrans: Document-Native Translation Ecosystem

[![InfiTransCLI Tests](https://img.shields.io/badge/InfiTransCLI%20Tests-212%20passed%20%7C%203%20skipped-success)](InfiTransCLI/docs/testing_runbook.md)
[![file_translated_app Tests](https://img.shields.io/badge/file__translated__app%20Tests-395%20passed%20%7C%203%20skipped-success)](file_translated_app/docs/testing_runbook.md)
[![Repository Status](https://img.shields.io/badge/Repository%20Total-607%20passed%20%7C%206%20skipped-blue)](docs/unified_runbook.md)
[![Python Version](https://img.shields.io/badge/Python-3.11%20%7C%203.12%20%7C%203.13-blue)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

**InfiTrans** is an enterprise-grade, document-native translation ecosystem engineered to deliver deterministic, layout-preserving translations across **13 document and visual formats** (`.docx`, `.xlsx`, `.pptx`, `.epub`, `.md`, `.txt`, `.csv`, `.pdf`, `.png`, `.jpg`, `.jpeg`, `.webp`, `.tiff`). Unlike conventional translation tools that flatten files into raw text, InfiTrans preserves 100% of document styling, OOXML & EPUB 2/3 OCF container structures, table cell formatting, drawings, SmartArt, chapters/TOC, and visual layout geometry — operating purely via CLI (`infitrans`), External Skills (`SKILL.md`, `tool.toml`, `dsh_plugin`), and 41 Internal Prompt/Skill files.

The repository houses two complementary, production-grade implementations unified under a native **GraphProtocol (GAP v2.0.1, Milestone M21, Zero-MCP)** architecture:
1. **[InfiTransCLI](InfiTransCLI/README.md)**: A developer-first, local-first Python CLI (`v2.2.0`) and [Omni Agent Kit](InfiTransCLI/docs/omni_integration.md) integration. Operates standalone with local SQLite WAL caching, zero external database requirements, dual-lane vision translation, plaintext PDF fallback, and native `infitrans gap` NGC connector (`stdio`/`http`/`unix://`) + `decide` + `a2a` + `stream` + W3C VC v2.0 execution receipts.
2. **[file_translated_app](file_translated_app/README.md)**: A distributed enterprise web platform featuring a FastAPI asynchronous backend (`2B` Hard Cutover to GraphQL `/graphql*`, A2A `/a2a`, `/.well-known/jwks.json`, `/ag-ui*`, plus binary streaming `/api/*` + minimal `/api/health`), SvelteKit 2 SPA frontend (`v2.2.0`), SurrealDB v3.2.4 multi-model database (with 1024-dimensional vector similarity Translation Memory and `execution_receipts` / `ngc_idempotency` / `a2a_tasks` tables), MinIO S3 object storage with SSE-C encryption, Solana Web3 wallet authentication, and native GAP v2.0.1 (`gap.ngc.v1`, M21 Adaptive Engine, Cedar-scoped `ResponseCache`, `SnapshotCache`, `cluster_quota`, `EndpointUri`, `TransportOrigin`, AG-UI v1.0, A2A v1.0 AgentCard, W3C VC v2.0 receipts).
3. **[gap/](gap/README.md) & [`file_translated_app/gateway/`](file_translated_app/gateway/)**: Turnkey Rust GAP gateway configuration kit (`gap.toml`, `gap.docker.toml`, `gap.prod.toml`, `gap.cli.toml`, Cedar `policy.cedar` & `schema.cedarschema`, OpenAPI spec `infitrans.openapi.json`, GraphQL SDL `schema.graphql`), default-on Docker Compose + Caddy edge routing, and thin offline-vendored embedded Rust gateway (`embed-minimal` + `embed-ipc`, `1A + 2B + 3`). Neither InfiTrans sub-project nor gateway embeds MCP (`/mcp*` returns `404`).

---

## Ecosystem Architecture

```mermaid
graph TD
    subgraph "InfiTrans Ecosystem"
        subgraph "InfiTransCLI (Local & Agent Environment)"
            UserCLI[Terminal User / Omni Agent] -->|CLI Commands & Flags| ClickCLI[infitrans/cli.py]
            ClickCLI --> OrchestratorCLI[infitrans/engine/orchestrator.py]
            OrchestratorCLI --> ExtractorCLI[infitrans/engine/extractor.py & safe_xml.py]
            OrchestratorCLI --> RouterCLI[infitrans/llm/model_router.py]
            OrchestratorCLI --> CacheCLI[(SQLite WAL Cache: ~/.infitrans/cache.db)]
            OrchestratorCLI --> ReconstructorCLI[infitrans/engine/reconstructor/]
            OrchestratorCLI --> VisionCLI[Dual-Lane Vision: vision.py & regenerate.py]
            OrchestratorCLI --> PDFFallback[PDF Plaintext Fallback: pdf_text.py]
            RouterCLI --> LLMFactoryCLI[LLM Factory: Ollama / OpenAI / OpenRouter]
        end

        subgraph "file_translated_app (Enterprise Web Platform)"
            Browser[SvelteKit 2 SPA / Phantom Wallet] <-->|REST API & SSE /api/jobs/stream| FastAPI[FastAPI Backend: app/main.py]
            FastAPI --> AuthEngine[Solana Ed25519 Auth & JWT]
            FastAPI --> UploadRouter[app/routes/upload.py]
            UploadRouter --> MinIOS3[(MinIO S3 with SSE-C: uploads/ & outputs/)]
            FastAPI --> JobQueue[WorkerPool Queue: app/worker.py]
            JobQueue --> WebOrchestrator[app/agent/orchestrator.py]
            WebOrchestrator --> WebExtractor[app/agent/extractor.py & safe_xml.py]
            WebOrchestrator --> WebVision[Dual-Lane Vision: vision.py & regenerate.py]
            WebOrchestrator --> SurrealDB[(SurrealDB v3: Jobs, Users, 1024-dim Vector TM)]
            WebOrchestrator --> WebReconstructor[app/agent/reconstructor/]
            WebOrchestrator --> LLMFactoryWeb[LLM Factory: Ollama / OpenAI / OpenRouter]
        end
    end
```

---

## InfiTransCLI vs file_translated_app: Comparative Matrix

| Feature Dimension | `InfiTransCLI` | `file_translated_app` | Architectural Notes |
|:---|:---|:---|:---|
| **Target Audience** | Developers, DevOps engineers, autonomous AI agents | Enterprise teams, localization managers, non-technical end users | CLI is optimized for scripting and tool-calling; Web App provides multi-user management. |
| **Deployment Model** | Single Python package (`pip install -e .`) | Multi-container microservices (Docker Compose: FastAPI, SvelteKit, SurrealDB, MinIO, Redis) | CLI runs anywhere without infrastructure; Web App is production-scale. |
| **Storage Layer** | Local filesystem (`-o` output directory) | MinIO S3 (SSE-C AES-256 encryption, automated 14-day object lifecycle) | Web App guarantees cryptographic multi-tenant file separation. |
| **Database & Metadata** | SQLite (`~/.infitrans/cache.db`) | SurrealDB v3.2.4 (9 tables, graph relations, vector search) | CLI caches translation hashes; Web App tracks users, jobs, payments, audit logs, and TM. |
| **Authentication & RBAC** | None (Inherits host OS user privileges) | Solana Web3 (Ed25519 challenge nonces) + JWT + Role-based access (`user < admin < superadmin`) | Web App secures endpoints; CLI is designed for local developer trust. |
| **Billing & Monetization** | Free, open-source local CLI | On-chain Solana USDC transfers (SPL token verification, credits) | Web App verifies transactions directly against the Solana blockchain. |
| **Translation Memory (TM)** | SQLite exact key lookup (`SHA-256`) | SurrealDB vector similarity search (1024-dim cosine distance > 0.8) | Web App matches semantic variations; CLI provides instantaneous exact-match retrieval. |
| **Supported Formats** | **13 Formats**: `.docx`, `.xlsx`, `.pptx`, `.epub` (EPUB 2 & 3), `.md`, `.txt`, `.csv`, `.pdf`, `.png`, `.jpg`, `.jpeg`, `.webp`, `.tiff` | **13 Formats**: `.docx`, `.xlsx`, `.pptx`, `.epub` (EPUB 2 & 3), `.md`, `.txt`, `.csv`, `.pdf`, `.png`, `.jpg`, `.jpeg`, `.webp`, `.tiff` | Deterministic ZIP/XML & OCF EPUB (`extract_epub`, `reconstruct_epub`, `verify_epub`) + Dual-Lane Vision. |
| **Vision Translation** | 3-Pillar DTP + Regenerate dual-lane visual pipeline + **PDF plaintext fallback** | 3-Pillar DTP + Regenerate dual-lane visual pipeline (born-digital PDFs, scanned/raster PDFs & PNG/JPG/WEBP/TIFF) | Both run pure NumPy/Pillow + PyMuPDF + Headless Chromium with zero OpenCV dependency; CLI additionally degrades to `.txt` if `[vision]` extras are not installed. |
| **Prompt Routing** | Complete (41 files): System + Domain + Format (`ooxml`, `epub`, `plaintext`) + Source & **15 Target Language Styles** | Complete (41 files): System + Domain + Format (`ooxml`, `epub`, `plaintext`) + Source & **15 Target Language Styles** | Both standalone projects maintain full parity across `prompts/rules/formats/` and `prompts/skills/` with zero cross-project symlinks. |
| **Concurrency Model** | In-process `asyncio.Semaphore` (batch throttle) | Distributed `WorkerPool` with bounded async queue and worker tasks | CLI throttles per LLM call; Web App isolates background document conversion jobs. |
| **Progress Streaming** | Rich terminal progress bars / JSON lines stdout | Server-Sent Events (`/api/jobs/stream`) pushing to Svelte reactive stores | Both provide real-time status updates tailored to their respective interfaces. |
| **Human-in-the-Loop** | CLI XLIFF round-trip (`--import-xliff` for DOCX, XLSX, PPTX, EPUB, TXT, MD, CSV) | Interactive Web Review Editor (segment-by-segment visual editing) + XLIFF round-trip (including `.epub`) | Web App enables in-browser corrections prior to document or EPUB reconstruction. |

---

## Quickstart Guides

### 1. InfiTransCLI (Local & Scripting)

Install and run InfiTransCLI directly on your machine:

```bash
# Navigate to the CLI directory
cd InfiTransCLI

# Install in editable mode with development dependencies
pip install -e ".[dev]"

# (Optional) Install vision extra for PDF and Image layout preservation
pip install -e ".[vision]"

# Run an Office document or EPUB 2/3 ebook translation (required -f / --file flag)
infitrans translate -f sample.docx --target vi --domain technical -o ./output
infitrans translate -f novel.epub -s ja -t vi --json -o ./output

# Translate with machine-readable JSON output
infitrans translate -f sample.pptx --target ja --json -o ./output

# Incremental Markdown translation with sidecar and tool output spilling
infitrans translate -f README.md --target vi --incremental --spill --json

# Verify translation pairing alignment and section hashes
infitrans verify-pair -s README.md -t output/README_vi.md

# Optimize domain prompt harnesses via Google Harness² Substrate
infitrans optimize-prompts --domain it_software --json

# Run empirical CLI test verification (1,058 passed, 0 failed)
pytest tests/ -rs
```

For complete CLI command options, flags, and Omni tool integration, see [InfiTransCLI README](InfiTransCLI/README.md) and [CLI Reference](InfiTransCLI/docs/cli_reference.md).

---

### 2. file_translated_app (Enterprise Web Platform)

Launch the full-stack web application using Docker Compose and local dev runners:

```bash
# 1. Start backing services (SurrealDB, MinIO S3)
cd file_translated_app
docker compose up -d surrealdb minio

# 2. Start the FastAPI backend
cd backend
uv run --with-requirements requirements.txt uvicorn app.main:app --port 8000 --reload

# 3. Start the SvelteKit 2 frontend
cd ../frontend
bun install
bun run dev

# 4. Run empirical backend test verification (1,222 passed, 2 skipped, 0 failed)
cd ../backend
uv run --with-requirements requirements.txt pytest -q
```

Open your browser to `http://127.0.0.1:5173` to access the web application, or visit `http://127.0.0.1:8000/docs` for the interactive Swagger API documentation.

---

### 3. Native GraphProtocol Gateway (`gap/` & `file_translated_app/gateway/` — Strict Zero-MCP)

InfiTrans speaks **GraphProtocol (GAP v2.0.1, Milestone M21)** natively via GraphQL (`/graphql`, `/graphql/stream`, `unix://` `local_ipc`), `gap.ngc.v1` (HTTP, stdio, & UDS), AG-UI v1.0 SSE, A2A v1.0, `Query.gap.engineStatus` (M21 adaptive hardware-symbiotic engine & zero-trust negative-only filters), and W3C VC v2.0 `eddsa-jcs-2022` execution receipts (`gap hub`, `gap exec`, `gap ls`, `gap search`, `gap schema`, `gap decide`, `infitrans gap engine-status`):

```bash
# Validate turnkey gateway configs & Cedar policy with Rust `gap`
gap policy check --dir gap
gap config check gap/gap.toml
gap config check gap/gap.docker.toml
gap config check gap/gap.prod.toml
gap config check gap/gap.cli.toml
gap doctor --json --config gap/gap.toml

# Start the unified local gateway (or run the default-on Docker Compose `gap` service)
gap serve --config gap/gap.toml

# Or expose InfiTransCLI directly over NGC stdio / HTTP (:8091) and verify receipts offline
infitrans gap serve-connector --transport http --port 8091
infitrans translate -f sample.docx -t vi --emit-receipt --json
infitrans gap verify-receipt output/sample_vi.receipt.vc.json --pubkey ~/.infitrans/gap-signing-key.pub.pem --json
```

For full protocol details, see the [GAP v2.0.1 Integration Guide](docs/gap_integration.md) and [`gap/README.md`](gap/README.md).

---

## Documentation Directory

The InfiTrans repository is exhaustively documented across root-level strategic guides and sub-project operational manuals:

```
/Users/mike/Documents/InfiTrans/
├── README.md                                   # Root landing page & ecosystem overview (This file)
├── docs/                                       # Cross-Project Architectural & Audit Documentation
│   ├── comparative_architecture.md             # In-depth architectural comparison & disparity analysis
│   ├── gap_integration.md                      # Native GraphProtocol (GAP v2.0.1, Milestone M21, Zero-MCP) integration guide
│   ├── technical_audit.md                      # Audit of 8 bugs (BUG-1..8) & 4 security/performance findings
│   └── unified_runbook.md                      # Unified developer onboarding, setup & test runbook
│
├── gap/                                        # Turnkey Rust GAP Gateway Deployment Kit
│   ├── gap.toml                                # Local dev unified supergraph (`[transport_modes.*]`, `[gateway.response_cache]`)
│   ├── gap.docker.toml                         # Docker Compose default dev network variant
│   ├── gap.prod.toml                           # Docker Compose production profile (`profile = "prod"`, `cluster_replicas = 2`)
│   ├── gap.cli.toml                            # Local InfiTransCLI Peer HTTP (:8091) variant
│   ├── policy.cedar                            # Default-deny Cedar policy (18 rules: tenant isolation, decide, four-eyes, TransportOrigin)
│   ├── infitrans.openapi.json                  # OpenAPI 3.0.3 Web API spec (2B Hard Cutover streaming/health/GAP routes)
│   ├── schema.graphql                          # Canonical InfiTrans GraphQL supergraph SDL (40+ ops + Query.gap.decide)
│   └── README.md                               # Quickstart for gap policy/config check, doctor, serve & receipt verify
│
├── InfiTransCLI/                               # Sub-Project 1: Python CLI & Omni Integration
│   ├── README.md                               # CLI overview, installation, flags, and quickstart
│   ├── docs/
│   │   ├── architecture.md                     # CLI deterministic OOXML, EPUB OCF, safe XML, and vision pipeline
│   │   ├── modules.md                          # 100% catalog of all 49 Python modules across 6 tiers
│   │   ├── cli_reference.md                    # Complete CLI commands, options, defaults, and schemas
│   │   ├── omni_integration.md                 # Omni Ultra Agent Kit tool schema and SKILL.md guide
│   │   └── testing_runbook.md                  # CLI test inventory, execution metrics, and PyMuPDF notes
│   └── omni_integration/
│       ├── tool.toml                           # Omni tool definition manifest (v2.2.0)
│       ├── SKILL.md                            # Omni agent operational skill specification (v2.2.0)
│       ├── harness2_substrate.py               # Google Harness² prompt/skill optimizer substrate
│       └── dsh_plugin/                         # DeepSeek-Harness Cordis plugin
│
└── file_translated_app/                        # Sub-Project 2: Enterprise Web Platform
    ├── README.md                               # Web platform overview, architecture, and capabilities
    ├── docs/
    │   ├── architecture.md                     # High-level web architecture, dual pipelines, and WorkerPool
    │   ├── backend_modules.md                  # 100% catalog of all 60 Python modules in backend/app/
    │   ├── api_reference.md                    # Exhaustive reference of all 11 routers and 45 API endpoints
    │   ├── frontend_architecture.md            # SvelteKit 2 SPA layout, 16 route surfaces, and components
    │   ├── storage_schemas.md                  # SurrealDB v3 schemas (9 tables) & MinIO S3 SSE-C encryption
    │   ├── testing_runbook.md                  # Backend test runbook, services setup, and hermetic mocking
    │   ├── PROJECT_MAP.md                      # Historical project layout and service map
    │   └── security-audit.md                   # Historical v0.3.0 hardening security audit
    └── frontend/
        └── README.md                           # Frontend development, dependencies, and build guide
```

### Quick Documentation Links

- **Cross-Project In-Depth Guides**:
  - [Native GraphProtocol (GAP v2.0.1) Integration Guide](docs/gap_integration.md)
  - [Turnkey GAP Gateway Kit (`gap/README.md`)](gap/README.md)
  - [Comparative Architecture & Disparity Analysis](docs/comparative_architecture.md)
  - [Technical Audit (8 Concrete Bugs & 4 Security/Performance Findings)](docs/technical_audit.md)
  - [Unified Developer Onboarding & Runbook](docs/unified_runbook.md)
- **InfiTransCLI Guides**:
  - [InfiTransCLI Landing Guide](InfiTransCLI/README.md)
  - [CLI Architecture & OOXML/EPUB Pipeline](InfiTransCLI/docs/architecture.md)
  - [Python Module Catalog (49 Modules)](InfiTransCLI/docs/modules.md)
  - [CLI Reference Manual](InfiTransCLI/docs/cli_reference.md)
  - [Omni Ultra Agent Integration](InfiTransCLI/docs/omni_integration.md)
  - [CLI Testing Runbook](InfiTransCLI/docs/testing_runbook.md)
- **file_translated_app Guides**:
  - [file_translated_app Landing Guide](file_translated_app/README.md)
  - [Platform Architecture & WorkerPool](file_translated_app/docs/architecture.md)
  - [Backend Python Module Catalog (60 Modules)](file_translated_app/docs/backend_modules.md)
  - [REST API & SSE Stream Reference (45 Endpoints)](file_translated_app/docs/api_reference.md)
  - [SvelteKit Frontend Architecture (16 Routes, 8 Components)](file_translated_app/docs/frontend_architecture.md)
  - [SurrealDB Schemas & MinIO S3 Storage](file_translated_app/docs/storage_schemas.md)
  - [Web Backend Testing Runbook](file_translated_app/docs/testing_runbook.md)
