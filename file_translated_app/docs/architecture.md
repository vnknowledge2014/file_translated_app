# System Architecture Deep-Dive: InfiTrans Web Application

**Target Sub-Project**: `file_translated_app`  
**Platform**: Enterprise Distributed Document Translation Platform  
**Core Technologies**: FastAPI (`0.115.0`), SvelteKit 2 SPA, SurrealDB v3.2.4, MinIO S3 (SSE-C), Solana Web3 Auth

---

## 1. System Top-Level Architecture

InfiTrans is an enterprise document translation platform designed for zero-trust air-gapped deployments or multi-model cloud routing. The web application couples an asynchronous FastAPI backend with a reactive SvelteKit 2 SPA frontend, backed by SurrealDB for multi-model persistence and vector Translation Memory, and MinIO for encrypted object storage.

```mermaid
graph TB
    subgraph Client ["Client Layer: Browser SPA"]
        UI["SvelteKit 2 SPA<br/>Paraglide i18n · Svelte Stores"]
        Phantom["Phantom Wallet<br/>Solana Web3 Ed25519"]
        UI <--> Phantom
    end

    subgraph DC ["Docker Infrastructure / Backend"]
        subgraph FastAPI ["FastAPI Application :8000"]
            AUTH["EdDSA JWT Auth + JWKS<br/>Solana Nonce/Sig + API Keys"]
            ROUTES["Hard Cutover 2B Routers<br/>Binary Upload/Download/XLIFF + /api/health"]
            GAP["Native GAP v2.0.1 (Zero-MCP)<br/>/graphql* · /a2a · /ag-ui* · /gap/ngc/v1/*"]
            BUS["EventBus<br/>In-Process SSE Pub/Sub"]
            WORKER["WorkerPool (app/worker.py)<br/>Bounded Async Queue + VC Receipts"]
        end

        subgraph Pipelines ["Dual Translation Pipelines"]
            ORCH["Pipeline Orchestrator<br/>(app/agent/orchestrator.py)"]
            OOXML["Lane A: Deterministic OOXML<br/>DOCX, XLSX, PPTX, Plaintext"]
            VISION["Lane B: Visual Document Pipeline<br/>PDF, Scans, Images"]
            TM_ENG["Translation Memory Engine<br/>Exact SHA-256 + Vector Cosine"]
            ROUTER["Model Router<br/>Tiered Multi-Model Fallback"]
        end

        subgraph StorageTier ["Storage & Persistence"]
            SURREAL[("SurrealDB v3.2.4<br/>Jobs · Users · Glossary · Vector TM<br/>execution_receipts · ngc_idempotency")]
            MINIO[("MinIO S3 Storage<br/>uploads · outputs<br/>SSE-C AES-256 Encryption")]
        end
    end

    subgraph GAPGateway ["Optional Rust GAP Gateway (--profile gap)"]
        GW["gap serve (Cedar + PQC TLS)"]
    end

    subgraph LLM ["LLM Inference Engine"]
        OLLAMA["Local Ollama<br/>gemma4:31b-cloud"]
        CLOUD["Cloud Providers<br/>OpenRouter, OpenAI, Claude, Gemini"]
    end

    UI -->|HTTPS + JWT / API Key| ROUTES
    UI -->|AG-UI v1.0 SSE & Receipts| GAP
    UI -->|SSE Stream: /api/jobs/stream| BUS
    GW -->|Peer NGC / OpenAPI| GAP
    GW -->|SurrealQL RO| SURREAL
    GAP --> AUTH
    GAP --> SURREAL
    ROUTES --> AUTH
    ROUTES --> WORKER
    ROUTES -->|CRUD & Auth Queries| SURREAL
    ROUTES -->|Staging Uploads| MINIO

    WORKER --> ORCH
    ORCH -->|Office Documents| OOXML
    ORCH -->|PDFs & Images| VISION
    OOXML --> TM_ENG
    VISION --> TM_ENG
    TM_ENG <-->|Vector Cosine Sim| SURREAL
    OOXML --> ROUTER
    VISION --> ROUTER
    ROUTER -->|Local REST| OLLAMA
    ROUTER -->|OpenAI-Compat API| CLOUD

    ORCH -->|Read Uploads / Write Outputs| MINIO
    WORKER -->|State Updates| SURREAL
    WORKER -->|Job Events| BUS
```

---

## 2. Dual Translation Pipelines

A core architectural strength of InfiTrans is its dual translation pipeline across **13 supported formats**: **Deterministic OOXML, EPUB OCF & Text Pipeline (Lane A)** for Microsoft Office, EPUB 2/3 ebooks, and text documents, and the **Visual Document Pipeline (Lane B)** for born-digital PDFs, scanned forms, and images.

```mermaid
graph TD
    Upload[Incoming Document] --> Detect{File Type Categorization}
    
    Detect -->|DOCX, XLSX, PPTX, EPUB, TXT, MD, CSV| LaneA[Lane A: Deterministic OOXML & EPUB OCF Pipeline]
    Detect -->|PDF, PNG, JPG, JPEG, WEBP, TIFF| LaneB[Lane B: Visual Document Pipeline]

    subgraph Lane A: Deterministic OOXML & EPUB
        A1[1. Extractor: zipfile + safe_xml] --> A2[Serialize inline runs to &lt;tagN&gt;]
        A2 --> A3[2. TM Query: Exact Cache & Vector Search]
        A3 --> A4[3. Batch Translator: Delimiter ||| Packing]
        A4 --> A5[4. Confidence Scorer: 5-Signal + System-1 QE]
        A5 --> A6[5. Deterministic Reconstructor: ZIP / OCF Surgery + verify_epub]
    end

    subgraph Lane B: Dual-Lane Visual Pipeline
        B1[1. Classify: Scanned vs Born-Digital] --> B2{Lane Selector}
        B2 -->|Born-Digital PDF| B3[Measure Lane: PyMuPDF Typesetting]
        B2 -->|Scanned / Complex UI| B4[Regenerate Lane: HTML/CSS Synthesis]
        B3 --> B5[Draw translated glyphs on PDF canvas]
        B4 --> B6[Playwright Headless Chromium Render]
        B5 --> B7[2. Visual Verifier: 5 Model-Free Checks]
        B6 --> B7
    end

    A6 --> StorageUpload[Upload Output to MinIO outputs/ bucket]
    B7 --> StorageUpload
```

### 2.1 Lane A: Deterministic OOXML, EPUB OCF & Text Pipeline

1. **Extraction (`app/agent/extractor.py`)**:
   - Opens document archives as read-only streams via Python standard library `zipfile`.
   - Parses XML/XHTML trees using hardened `safe_xml.py` (rejecting DTD entity expansion and billion-laughs attacks).
   - Walks paragraph `<w:p>` and slide `<a:p>` structures, grouping formatted runs into normalized segments with `<tag1>...</tag1>` inline tags.
   - For Excel (`xlsx`), traverses `xl/sharedStrings.xml` and individual worksheet cells, preserving formula references and sheet names.
   - For EPUB 2 & EPUB 3 (`epub`, `extract_epub`), parses `META-INF/container.xml`, OPF manifest/spine, spine XHTML chapters, NCX `toc.ncx`, and HTML5 `<nav epub:type="toc">`, preserving inline formatting (`<tagN>`) while stripping `<ruby>`/`<rt>`/`<rp>` furigana annotations.
   - For plaintext and Markdown, preserves ASCII art box borders and table alignment.

2. **Translation & Context Engineering (`app/agent/translator.py` & `prompt_router.py`)**:
   - Packs segments into batches (`BATCH_MAX_CHARS=3000`, `BATCH_MAX_SEGMENTS=12`) separated by `|||` delimiters.
   - Checks SurrealDB `translation_cache` for exact SHA-256 matches and vector cosine similarities (score > 0.8).
   - Assembles a translation super-prompt from **41 prompt and skill files** incorporating:
     - Base instruction
     - Source language nuances (`prompts/skills/languages/source/{lang}.md`)
     - Target language style rules (`prompts/skills/languages/target/{lang}.md`)
     - Domain guidelines (`prompts/skills/domains/{domain}.md`)
     - Format rules (`prompts/rules/formats/{ooxml,epub,plaintext}.md`)
     - Mandatory user glossary terms
   - Dispatches prompt to the model resolved by `ModelRouter`.
   - Splits LLM response on `|||`. If delimiter counts mismatch, triggers single-segment fallback retries.
   - **RALPH Loop** (Retry After Lost Prompt Hallucination): Validates `<tagN>` integrity with regex; retries failed segments with progressive warnings.

3. **Confidence Scoring (`app/agent/confidence.py`)**:
   - Scores each translated segment using 5 heuristic quality signals:
     - Untranslated source language leak penalty (-0.50)
     - Tag count / ordering mismatch penalty (-0.40)
     - Length anomaly penalty (ratio < 0.3 or > 3.0: -0.30)
     - RALPH retry penalty (-0.10 per retry)
     - Translation cache hit boost (+0.20)
   - Triages segments into: `HIGH` (≥0.85), `MEDIUM` (0.60–0.84), `LOW` (<0.60).

4. **Deterministic Reconstruction (`app/agent/reconstructor/`) & Verification (`app/agent/verify.py`)**:
   - Clones original source archive stream byte-for-byte (supporting Web Segment Editor re-saves and XLIFF 1.2/2.1 round-trip imports across DOCX, XLSX, PPTX, EPUB, TXT, MD, CSV).
   - For modified OOXML members:
     - Replaces text nodes while deserializing `<tagN>` back into native XML `<w:r>` runs via `_ooxml.py`.
     - Preserves all original XML namespaces and declarations.
     - Adjusts Vietnamese/Asian word boundary spacing.
   - For EPUB 2 & EPUB 3 (`reconstructor/epub.py` — `reconstruct_epub`):
     - Writes `mimetype` (`application/epub+zip`) as the uncompressed first ZIP entry (`ZIP_STORED` with zero extra fields) per OCF 3.3.
     - Deserializes `<tagN>` into valid XHTML elements, updates `dc:language` and `xml:lang`, adapts Japanese vertical `rtl` layout (`page-progression-direction="rtl"`, `writing-mode: vertical-rl`) to horizontal `ltr`, and runs `verify_epub` OCF container and XHTML well-formedness checks.
   - Reconstructs plaintext tables using `wcwidth` to adjust character columns for full-width CJK glyphs.

---

### 2.2 Lane B: Visual Document Pipeline (PDF & Graphic Ingestion)

1. **Classification (`app/agent/classify.py`)**:
   - Inspects PDF pages using PyMuPDF (`fitz`).
   - If selectable text coverage exceeds threshold, routes to the **Measure Lane**.
   - If page is purely raster image or scanned form, routes to the **Regenerate Lane**.

2. **Measure Lane (PyMuPDF Typesetting, `app/agent/vision.py`)**:
   - Extracts bounding boxes, font sizes, text colors, and reading order for text spans.
   - Translates text via `Translator`.
   - Measures translated text dimensions, dynamically recalculates font size to fit bounding box, and draws translated text in-place onto PDF layers.

3. **Regenerate Lane (HTML/CSS Synthesis, `app/agent/regenerate.py`)**:
   - Extracts visual layout geometry facts (`facts.py`): color bands, content columns, cards, solid buttons, background colors.
   - Harvesters brand logos, icons, and illustrations as raster assets (`flatassets.py`).
   - Requests LLM to generate single-page HTML/CSS matching layout facts with translated text.
   - Embeds harvested assets via CSS absolute positioning pins.
   - Renders pixel-accurate PDF using headless Playwright Chromium.

4. **Model-Free Visual Verification (`app/agent/verify.py`)**:
   - Runs 5 automated checks:
     1. `check_geometry`: Page dimensions and aspect ratio parity.
     2. `check_residue`: Untranslated source glyph detection.
     3. `check_assets`: Presence and coordinate alignment of harvested brand assets.
     4. `check_layout`: Structural visual similarity comparison against source page.
     5. `check_divergence`: Layout drift scoring.

---

## 3. Background Concurrency & Worker Queue Lifecycle

Translation tasks are processed asynchronously via `WorkerPool` in `app/worker.py` to prevent server memory exhaustion.

```mermaid
sequenceDiagram
    autonumber
    actor User as Client
    participant Upload as routes/upload.py
    participant DB as SurrealDB v3
    participant S3 as MinIO S3
    participant Pool as worker.py: WorkerPool
    participant Bus as event_bus.py: EventBus
    participant Pipe as agent/orchestrator.py
    participant Webhook as Customer Webhook

    User->>Upload: POST /api/upload (file, pair, domain)
    Upload->>Upload: Rate limit & quota check
    Upload->>S3: Upload raw file (uploads bucket)
    Upload->>DB: create_job() status='pending'
    Upload->>Pool: pool.submit(JobItem) [non-blocking]
    Upload-->>User: HTTP 200 {"status": "queued", "queue_depth": N}

    Pool->>DB: update_job_status('extracting')
    Pool->>Bus: publish(JobEvent: status='extracting')
    Bus-->>User: SSE event: progress (0.1, "Extracting text...")

    Pool->>S3: Download source file to /tmp
    Pool->>Pipe: translate_file()
    
    loop Batch Translation
        Pipe->>DB: Query translation_cache (Exact & Vector)
        Pipe->>Pipe: PromptRouter + LLM Generate
        Pipe->>Bus: publish(JobEvent: progress=0.2..0.85)
        Bus-->>User: SSE event: progress
    end

    Pipe->>Pipe: classify_segments() (Confidence scoring)
    Pipe->>Pipe: Reconstruct OOXML / Typeset PDF
    Pipe->>Pipe: verify_document() (Model-free checks)
    Pipe-->>Pool: Pipeline completed result

    Pool->>S3: Upload translated document & XLIFF (outputs bucket)
    Pool->>DB: update_job_status('completed', output_path, progress=1.0)
    Pool->>DB: save_segments() (for Bilingual Review Editor)
    Pool->>DB: Increment user pages_used_month
    Pool->>Bus: publish(JobEvent: event_type='completed')
    Bus-->>User: SSE event: completed

    opt Webhook configured
        Pool->>Webhook: Signed POST (HMAC-SHA256, pinned IP)
    end
```

### WorkerPool Architecture
- **Consumer Tasks**: Bounded number of persistent consumer tasks (`worker-0`, `worker-1`, ...) governed by `settings.MAX_WORKERS` (default `1`, dynamically resizable via Superadmin API).
- **Asynchronous Queue**: Non-blocking `asyncio.Queue[JobItem | None]`.
- **Active Job Tracking**: In-memory `_active_jobs: set[str]` enables idempotency, duplicate prevention, and race-free job retries.
- **Graceful Teardown**: Injects poison pills (`None`) on shutdown and awaits active job task completion.

---

## 4. Translation Memory (TM) & Vector Search Integration

InfiTrans features a two-tiered Translation Memory architecture:

```mermaid
graph LR
    Segment[Input Source Segment] --> HASH[Compute SHA-256 Hash]
    HASH --> ExactCheck{Exact Cache Hit?}
    ExactCheck -->|Yes| Hit[Return Cached Target Text]
    
    ExactCheck -->|No & ENABLE_FUZZY_CACHE| Embed[Generate 1024-dim Vector<br/>snowflake-arctic-embed2:568m]
    Embed --> CosineQuery[SurrealQL Cosine Similarity Query]
    CosineQuery --> SimCheck{Similarity > 0.8?}
    SimCheck -->|Yes| TMHit[Return Most Similar Match]
    SimCheck -->|No| LLMCall[Dispatch to LLM]
    
    LLMCall --> SaveExact[Cache Exact Result in SurrealDB]
    LLMCall --> SaveVector[Upsert Embedding in SurrealDB]
```

- **Exact Matching**: Segment hash `sha256(source + source_lang + target_lang + model + domain)` checked in `translation_cache`.
- **Semantic Vector Matching**: 1024-dimensional embeddings generated via `snowflake-arctic-embed2:568m`.
- **SurrealQL Vector Function**:
  ```surrealql
  SELECT source, target, vector::similarity::cosine(embedding, $query_embedding) AS sim
  FROM translation_cache
  WHERE source_lang = $source_lang
    AND target_lang = $target_lang
    AND domain = $domain
    AND sim > 0.8
  ORDER BY sim DESC
  LIMIT 3;
  ```

---

## 5. Security & Isolation Architecture

1. **Dual Authentication & Role Enforcement**:
   - Web UI: Solana Ed25519 cryptographic challenge signing without passwords. 7-day signed JWT tokens carrying immutable record ID `uid`.
   - Headless: SHA-256 hashed API keys (`itk_<scope>_<hex>`).
   - Hierarchies: Roles (`user` < `admin` < `superadmin`), Scopes (`read` < `translate` < `admin`).
2. **SSRF Guard with IP Pinning**:
   - Webhook URLs validated against private IPs, loopback, link-local metadata (`169.254.169.254`), and CGNAT.
   - Outbound HTTP sockets dial the validated `pinned_ip` directly to block DNS rebinding.
3. **Storage Encryption & Auto-Retention**:
   - MinIO SSE-C AES-256 Customer-Key encryption enforced over HTTPS.
   - Automatic 14-day bucket lifecycle retention rule prunes stale files.
4. **XML & Archive Hardening**:
   - DTD parsing blocked to prevent billion-laughs expansion.
   - Archive extraction limits size to 64MB per member to prevent zip bombs.
5. **Minimal Public Health Surface (`W-H6`)**:
   - `GET /api/health` returns only `{"status": "ok" | "degraded"}` with internal worker/LLM/DB topology stripped.

---

## 6. Native GraphProtocol (GAP v2.0.1, Zero-MCP) Architecture

`file_translated_app` implements **GraphProtocol (GAP v2.0.1, `1A + 2B + 3`, Milestones M16–M21)** natively across FastAPI (`backend/`), SurrealDB v3.2.4 storage, worker execution, SvelteKit UI, Caddy TLS edge, and the thin embedded Rust gateway (`gateway/`) — with **strictly zero MCP servers** (`/mcp*` variants return `404`):

- **Shared Crypto & Wire Mirror (`app/agent/gap_crypto.py` & `app/agent/gap_protocol.py`)**: 1:1 mirrored with `InfiTransCLI/infitrans/engine/*` for RFC 8785 JCS, BLAKE3, `eddsa-jcs-2022` W3C VC v2.0 + fail-closed `REC-011` PQC verification, EdDSA JWTs, `ApprovalProof`, `GapRedactor`, `PersistedQueryRegistry`, `TraceExtension` (`INV-20`), `TransportOrigin` provenance validation, 9-scheme `EndpointUri`, `GapResponseCache`, `scale_cluster_quota`, RFC 10073 SAS pairing, and BLAKE3 `SnapshotCache` helpers.
- **Native GraphQL & A2A (`app/routes/gap_graphql.py`, `app/routes/gap_a2a.py`)**: Serves `/graphql` (40+ domain ops, APQ, `@format(as: COLUMNAR)`, `Query.gap.decide`, Cedar-scoped `ResponseCache`), `/graphql/stream` SSE, `/.well-known/jwks.json`, `/.well-known/agent.json`, `/a2a`, `/message:*`, and `/tasks*` after retiring JSON REST CRUD routers (`2B` Hard Cutover).
- **Native NGC Endpoint (`app/routes/gap_ngc.py`)**: Serves all 11 `/gap/ngc/v1/*` POST RPCs (`Describe`, `Query`, `Mutate`, `Subscribe`, `StartTask`, `GetTask`, `CancelTask`, `WatchTask`, `Sketch`, `Health`, `Explain`) across 19 operations (including `decideDomain`, `decideQuality`, `cuaInspectPolicy`, `cuaSpotlightTree`, `cuaCompileMacro`, `engineStatus`), enforcing `INV-09` tenant checks, `INV-18` `foreach` batching, idempotency via `ngc_idempotency` fronted by a bounded single-worker `RotatingNegativeShield`, and `ApprovalProof` (`NGC-032`).
- **GAP Facade (`app/routes/gap_facade.py`)**: Exposes AG-UI v1.0 SSE (`POST /ag-ui` & `/api/gap/ag-ui`, `GET /ag-ui/capabilities` & `/api/gap/ag-ui/capabilities`) with HITL interrupt/resume, signed A2A v1.0 AgentCard (`/.well-known/agent-card.json` and `/api/gap/agent-card.json`), canonical SDL (`/api/gap/schema.graphql`), `/api/gap/status`, and W3C VC v2.0 receipt retrieval & verification (`/api/gap/receipts/{job_id}`, `/api/gap/receipts/verify`).
- **Worker Receipt Issuance (`app/worker.py`) & SurrealDB v3.2.4 Persistence (`app/database.py`)**: On job completion when `GAP_ENABLED=true`, `WorkerPool` issues and persists a hash-chained `GapExecutionReceipt` into `execution_receipts` alongside `ngc_idempotency` and `a2a_tasks`.
- **Embedded Rust Gateway (`gateway/`) & Default-On Docker (`../gap/` + `docker-compose*.yml` + `Caddyfile`)**: `gateway/` wraps `gap-server` (`embed-minimal` + `embed-ipc`) + `gap-net` (`rustls` TLS JWKS) with normalized Zero-MCP `404` blocking, provenance header stripping, warm `SnapshotCache`, optional hardened `local_ipc` UDS (`unix://`), Cedar-scoped `ResponseCache`, streaming binary/JWKS/`/ag-ui*` proxying, and SPA serving; Docker Compose runs `gap` (`v2.0.1`) by default (using `gap.docker.toml` in dev and `gap.prod.toml` in prod), while `Caddyfile` blocks normalized `/mcp*` probes (`@blocked_mcp` `404`), proxies `/gap-gateway/*` to `gap:8080`, and routes `/graphql*`, `/a2a`, `/message:*`, `/tasks*`, `/ag-ui*`, `/.well-known/*`, binary `/api/*`, `/api/health`, `/api/gap/*`, and the SPA to `app:8000`.

*For complete GAP endpoint specs and configuration variables (`GAP_*`, `GAP_ENGINE_*`), see [API Reference](api_reference.md#5-native-graphprotocol-gap-v201-zero-mcp-endpoints) and [`../../docs/gap_integration.md`](../../docs/gap_integration.md).*