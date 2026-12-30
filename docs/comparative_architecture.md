# Comparative Architecture: InfiTransCLI vs file_translated_app

## 1. Executive Overview & Lineage

The **InfiTrans** repository houses two distinct, production-grade document translation systems sharing a common algorithmic lineage:

1. **`InfiTransCLI`**: A local-first, developer-centric Python command-line utility and [Omni Agent Kit](https://github.com/omni-ai) tool integration. It runs completely standalone with zero external database or cloud storage dependencies, utilizing deterministic XML-safe extraction/reconstruction, local SQLite Write-Ahead Logging (WAL) caching, dual-lane vision translation, and flexible LLM routing.
2. **`file_translated_app`**: A distributed, multi-tenant enterprise web platform. It features an asynchronous FastAPI backend, a SvelteKit 2 SPA frontend, SurrealDB multi-model storage (with vector-similarity Translation Memory), MinIO S3 object storage with Server-Side Encryption (SSE-C), Solana Web3 wallet Ed25519 authentication, and real-time job progress streaming via Server-Sent Events (SSE).

### Architectural Lineage & Evolution

Historically, `InfiTransCLI` originated as a stripped-down fork of `file_translated_app` (commit `7d1f7ac feat: Strip to pure CLI tool for Kit integration`). While the web application was built around client-server boundaries, multi-user isolation, database transactions, and Web3 crypto billing, the CLI was optimized for minimal dependencies, execution speed, local filesystem manipulation, and tool agent execution.

Over time, both sub-projects independently evolved parallel capabilities—most notably the **OCR-free Dual-Lane Vision Pipeline** (`vision.py`, `regenerate.py`, `classify.py`, `verify.py`, `flatassets.py`). Consequently, approximately **70% of the core document translation logic** is shared or duplicated across the two projects, accompanied by significant divergence in caching, storage, concurrency, and error handling.

---

## 2. High-Level Architectural Comparison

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
            RouterCLI --> LLMFactoryCLI[LLM Factory: Ollama / OpenAI / OpenRouter / Google / Anthropic]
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

### Comprehensive Comparative Matrix

| Architectural Dimension | `InfiTransCLI` | `file_translated_app` | Design Rationale & Impact |
|:---|:---|:---|:---|
| **Target User** | Developers, automation scripts, autonomous AI agents (Omni Kit) | Enterprise teams, document translators, non-technical end users | CLI emphasizes scriptability and minimal setup; Web App provides GUI, auth, and billing. |
| **Deployment Model** | Single Python package (`pip install -e .`), local binary | Multi-container microservices (Docker Compose, Caddy, FastAPI, SvelteKit, SurrealDB, MinIO, Redis) | CLI runs anywhere with Python; Web App requires container orchestration. |
| **Storage & Persistence** | Local filesystem (`-o` flag) | MinIO S3 (SSE-C AES-256 encryption, 14-day automated lifecycle) | Web App handles secure multi-tenant isolation and cloud retention. |
| **Database & Metadata** | SQLite (`~/.infitrans/cache.db`) | SurrealDB v3.2.4 (9 tables, graph relations, vector search) | CLI uses SQLite purely for translation caching; Web App tracks users, jobs, payments, logs, and TM. |
| **Authentication & RBAC** | None (OS user permissions) | Solana Web3 (Ed25519 signature challenge) + JWT + Role-based access (`user < admin < superadmin`) | Web App secures resources per user; CLI operates with local user privileges. |
| **Billing Model** | Free, open-source local tool | On-chain Solana USDC payments (SPL token verification, credits) | Web App monetizes GPU compute and API translation units. |
| **Translation Memory (TM)** | SQLite SHA-256 exact key lookup | SurrealDB vector similarity search (1024-dim embeddings, cosine distance > 0.8) | CLI eliminates duplicate identical sentences; Web App retrieves semantically similar fuzzy matches. |
| **Vision Translation** | 3-Pillar DTP + Regenerate dual-lane visual pipeline + **PDF plaintext fallback** | 3-Pillar DTP + Regenerate dual-lane visual pipeline (born-digital PDFs, scanned/raster PDFs & PNG/JPG/WEBP/TIFF) | Both run pure NumPy/Pillow + PyMuPDF + Headless Chromium; CLI degrades gracefully to `.txt` when `[vision]` extras are omitted, whereas the Web Docker image bundles PyMuPDF + Chromium + Noto fonts out of the box. |
| **Prompt Routing** | Complete: System + Domain + Format + Source & **15 Target Language Styles** | Complete: System + Domain + Format + Source & **15 Target Language Styles** | Both standalone codebases maintain synchronized `languages/source/` and `languages/target/` style guides without coupled cross-repo symlinks. |
| **Task Concurrency** | In-process `asyncio.Semaphore` (per-batch throttle) | Distributed `WorkerPool` with bounded async queue and worker tasks | CLI handles one document at a time; Web App manages multi-tenant job concurrency. |
| **Progress Reporting** | Rich terminal progress bars or JSON stdout streaming | Server-Sent Events (`/api/jobs/stream`) pushing to Svelte reactive stores | CLI provides developer feedback in shell; Web App drives reactive browser UI. |
| **Human-in-the-Loop** | CLI XLIFF import (`--import-xliff`) | Interactive Web Review Editor (segment-by-segment visual editing) + XLIFF | Web App enables post-editing before final document reconstruction. |

---

## 3. Deterministic OOXML Extraction & Reconstruction Pipelines

Both projects prioritize structural fidelity over AST transformation:
- **Common Industry Failure**: Tools like `python-docx` or `openpyxl` re-serialize XML documents using high-level object models, which strips custom XML namespaces, VML drawings, SmartArt, equations, macros, and embedded ActiveX controls—often resulting in 30% to 50% data loss.
- **InfiTrans Strategy**: Both `InfiTransCLI` and `file_translated_app` treat Office Open XML (OOXML) files (`.docx`, `.xlsx`, `.pptx`) strictly as ZIP archives containing XML documents, performing targeted DOM text mutation while leaving 100% of the surrounding markup untouched.

### 3.1 Extraction Workflow

```mermaid
sequenceDiagram
    participant Input as Input Document (.docx/.xlsx/.pptx)
    participant SafeXML as safe_xml.py
    participant Extractor as extractor.py
    participant Filter as Filter & Language Detect
    participant Batcher as chunk_segments()

    Input->>SafeXML: Read ZIP entries & parse XML
    SafeXML->>SafeXML: Validate entity safety (Block <!DOCTYPE)
    SafeXML->>Extractor: Safe XML ElementTree DOM
    Extractor->>Extractor: Traverse specific text nodes (w:t, a:t, sharedStrings)
    Extractor->>Filter: Extracted text segments + location metadata
    Filter->>Filter: Filter untranslatable (URLs, formulas, pure numbers)
    Filter->>Filter: Detect source language (fast-langdetect & script heuristics)
    Filter->>Batcher: Translatable segments
    Batcher->>Batcher: Chunk by BATCH_MAX_CHARS (3000) & BATCH_MAX_SEGMENTS (50)
```

1. **Entity Safety (`safe_xml.py`)**:
   - Protects against Billion Laughs and XML External Entity (XXE) attacks by scanning the first 64KB prolog of every XML part for `<!DOCTYPE` or `<!ENTITY`.
   - Rejects malicious payloads with `ValueError: XML contains forbidden DOCTYPE declaration`.
   - Enforces a 64MB uncompressed entry limit to prevent zip bombs.
2. **Deterministic Extraction (`extractor.py`)**:
   - **DOCX**: Traverses `word/document.xml`, `word/header*.xml`, `word/footer*.xml`, and `word/footnotes.xml`. Extracts text from `<w:t>` elements while recording `<w:p>` (paragraph) and `<w:r>` (run) indices.
   - **XLSX**: Reads `xl/sharedStrings.xml` for shared string tables, alongside individual sheet XML files (`xl/worksheets/sheet*.xml`) for inline strings (`<c t="inlineStr">`). Preserves formulas (`<f>`) untouched.
   - **PPTX**: Iterates through `ppt/slides/slide*.xml`, `ppt/notesSlides/notesSlide*.xml`, and slide masters, extracting text from `<a:t>` inside `<a:r>` runs.
   - **EPUB 2 & EPUB 3 (`reconstructor/epub.py`)**: Parses `META-INF/container.xml`, `.opf` metadata (including HTML inside `<dc:description>`), NCX/HTML5 navigation TOC, and spine XHTML chapters (`<tagN>` inline elements), skipping `<pre>` and CSS `font-family: monospace` code blocks/SQL table cells while stripping `<ruby>` furigana and adapting vertical `rtl` progression to horizontal `ltr`.
   - **Plaintext (`txt`, `md`, `csv`)**: Line-by-line streaming extraction preserving newline delimiters and CSV column structures.
3. **Filtering & Language Detection**:
   - `_is_translatable(text)`: Skips whitespace-only lines, URLs (`^https?://`), email addresses, numeric sequences, and Excel formulas (`^=\w+\(`).
   - `has_source_language(text, source_lang)`: Performs character-set fast checks (e.g. Japanese Kanji/Hiragana/Katakana `[\u3040-\u309F\u30A0-\u30FF\u4E00-\u9FFF]`, Korean Hangul `[\uAC00-\uD7AF]`).
   - `detect_document_language(segments)`: Uses `fast-langdetect` across an aggregate sample of document segments to verify source language and avoid misclassifying Kanji headings.
4. **Delimited Prompt Protocol & RALPH Quality Loop**:
   - Segments within a batch are concatenated using `|||` delimiters (`seg1|||seg2|||seg3`).
   - Model outputs are split by `|||`.
   - **RALPH Loop (Robust Adaptive Language Processing Heuristic)**:
     - Checks if response count matches input segment count (`len(translated) == len(batch)`).
     - Validates XML tag preservation (`<tag0>`, `</tag0>`).
     - Detects untranslated source character leakage in target text.
     - On failure, initiates 1-by-1 segment retry with corrective instructions up to `TRANSLATION_MAX_RETRIES` (default: 3).

### 3.2 Reconstruction Workflow

1. The original ZIP file is cloned.
2. For each XML part containing text:
   - The XML DOM is parsed via `safe_xml.py`.
   - The translated text replaces the original text inside the exact `<w:t>`, `<a:t>`, or `<si><t>` elements using segment location mappings.
   - Run formatting (`<w:rPr>`, fonts, bold, italic, colors), paragraph alignment, table layouts, and drawings are 100% retained.
3. The modified XML parts are written back into the new ZIP archive with standard DEFLATE compression.

---

## 4. Dual-Lane Vision Pipelines: Measure vs Regenerate

Both `InfiTransCLI` and `file_translated_app` incorporate an **OCR-free, layout-preserving visual translation engine** designed for unstructured documents: PDFs, scanned documents, and images (`.png`, `.jpg`, `.jpeg`, `.webp`, `.tiff`).

Rather than relying on noisy optical character recognition (OCR) or asking LLMs to guess bounding box coordinates, the system divides visual document translation into two complementary lanes:

```mermaid
flowchart TD
    InputDoc[Visual Document: PDF / Image] --> Classifier{classify.py: choose_lane}
    
    Classifier -->|High Text Density / Complex Overlap / Expansion Risk| RegenerateLane[Regenerate Lane: regenerate.py]
    Classifier -->|Fixed Geometry / Low Expansion / Form-like| MeasureLane[Measure & Place Lane: vision.py]
    
    subgraph "Measure-and-Place Lane"
        MeasureLane --> ExtractGeo[Extract Geometry: PyMuPDF or Morphology]
        ExtractGeo --> ReadPage[Single VLM Call: unit_id -> translated_text]
        ReadPage --> Redact[Redact Original Glyphs]
        Redact --> Typeset[Typeset into Bounding Boxes + Dynamic Font Scaling]
    end
    
    subgraph "Regenerate Lane"
        RegenerateLane --> AssetExtract[flatassets.py: Extract Logos, Icons, Figures]
        RegenerateLane --> HTMLGen[VLM Call: Generate Responsive Semantic HTML/CSS]
        RegenerateLane --> HeadlessChrome[Headless Chromium: Render HTML to High-Res PDF/Image]
    end
    
    Typeset --> QualityVerify[verify.py: Measure Residual Text, Layout Drift & Coverage]
    HeadlessChrome --> QualityVerify
    
    QualityVerify --> FinalOutput[Final Translated Document]
```

### 4.1 Measure-and-Place Lane (`vision.py` — 3-Pillar DTP Engine)
- **When used**: Born-digital vector PDFs, structured single-page forms, invoices, and diagrams where exact vector coordinate geometry must remain strictly identical to the source (while scanned/raster PDFs and standalone images automatically route to the Regenerate lane via `classify.py`).
- **Workflow**:
  1. **Geometry Extraction (Zero OpenCV Dependency)**:
     - *Path A (Born-Digital Vector PDF)*: Uses PyMuPDF (`fitz`) to extract exact text block bounding boxes, baseline coordinates, font families, colors, and font sizes.
     - *Path B (Diagram / Embedded Callout Boxes)*: Combines VLM normalized `[0..1000]` `box_2d` detections with pure NumPy + Pillow background sampling and contrast measurement (no `cv2` / OpenCV dependencies).
  2. **Translation**: Sends high-resolution page rendering to a Vision-Language Model (VLM) with an instruction to return a JSON map: `{"unit_0": "translated text", ...}`.
  3. **Typesetting & Redaction**: The original text region is cleanly redacted (preserving underlying artwork/gradients where possible), and translated text is typeset into the bounding box using script-aware Noto fonts with dynamic shrink-to-fit scaling.

### 4.2 Regenerate Lane (`regenerate.py`)
- **When used**: Text-dense documents, presentations, marketing collateral, or cross-language pairs with high expansion factors (e.g. Japanese -> Vietnamese, which expands 3x to 5x in character length).
- **Workflow**:
  1. **Asset Harvesting (`flatassets.py`)**: Crops visual assets (corporate logos, photographs, infographics) from the page image and saves them as isolated image files.
  2. **HTML/CSS Generation**: The VLM inspects the source page and produces responsive, semantic HTML5 and CSS. Text is translated directly into the markup, and harvested assets are referenced via relative image tags.
  3. **Browser Synthesis**: Headless Chromium (`google-chrome`, `chromium`, or `msedge`) renders the HTML/CSS back to a pixel-perfect, print-quality PDF or PNG at 2x layout scale (`_MAX_LAYOUT`).

### 4.3 Synchronized PDF Plaintext Fallback (`v2.1.0` Parity)
Both projects share 1:1 parity in `extractor.py` (`extract_pdf`) and `reconstructor/pdf_text.py`:
- **`InfiTransCLI`**: If optional `[vision]` dependencies (`pymupdf` or headless Chromium) are absent on the host machine, the CLI degrades gracefully via `extract_pdf()` (`pdfplumber`) and `reconstructor/pdf_text.py` to produce a clean `.txt` translation instead of crashing.
- **`file_translated_app`**: Bundles `pymupdf`, Chromium, and Noto fonts in its production Docker image so PDFs and images run through the full Dual-Lane Vision Pipeline by default, while still maintaining 1:1 code parity with `extract_pdf()` and `reconstructor/pdf_text.py`.

---

## 5. Translation Memory & Caching Architecture

| Dimension | `InfiTransCLI` Local Cache | `file_translated_app` Vector TM |
|:---|:---|:---|
| **Underlying Engine** | Embedded SQLite 3 (`~/.infitrans/cache.db`) | SurrealDB v3.2.4 (Distributed Multi-Model DB) |
| **Storage Mechanism** | Key-Value table (`translation_cache`) with WAL mode | Relational & Document table (`translation_memory`) |
| **Lookup Algorithm** | Exact match via SHA-256 hash | Vector similarity search (HNSW index, cosine distance > 0.8) |
| **Lookup Key Formula** | `SHA-256(source_text + ":" + target_lang + ":" + domain)` | `vector::similarity::cosine(embedding, $query_embedding)` |
| **Embedding Model** | None (Zero ML compute for caching) | 1024-dimensional dense vectors (via Ollama or OpenAI embeddings) |
| **Concurrency Model** | In-process thread-safe connection pooling | Async client serialized via `SafeSurrealDB._lock` (WebSocket) |
| **Fuzzy Matching** | ❌ No (Exact string match only) | ✅ Yes (Matches paraphrased or minor variations) |
| **Scope & Multi-tenancy** | Local to current machine / OS user | Multi-tenant: Global system TM + per-user private TM |

### Detailed Implementation Mechanics

#### InfiTransCLI SQLite Cache (`cache.py`)
```python
# Exact key generation
key = hashlib.sha256(f"{source_text}:{target_lang}:{domain}".encode("utf-8")).hexdigest()
# Fast atomic lookup in SQLite
cursor.execute("SELECT target_text, confidence FROM translation_cache WHERE key = ?", (key,))
```
- Operates with `PRAGMA journal_mode=WAL` and `PRAGMA synchronous=NORMAL`, enabling concurrent reads without locking during CLI batch writes.
- Instantaneous (<0.1ms) lookups; zero GPU/embedding overhead.

#### file_translated_app Vector TM (`translation_memory.py`)
```sql
-- SurrealQL Vector Search
SELECT source_text, target_text, domain,
       vector::similarity::cosine(embedding, $embedding) AS similarity
FROM translation_memory
WHERE target_lang = $target_lang
  AND (owner_id = $owner_id OR is_global = true)
  AND vector::similarity::cosine(embedding, $embedding) > 0.80
ORDER BY similarity DESC
LIMIT 1;
```
- Generates 1024-dimensional embeddings for incoming source segments.
- Queries SurrealDB's HNSW vector index. If similarity exceeds 0.80, the stored translation is reused or injected into the prompt as few-shot context, saving LLM generation tokens.

---

## 6. Prompt Strategy & Disparity Analysis

Both systems utilize a layered prompt composition architecture managed by `PromptRouter`:

```mermaid
graph TD
    SystemPrompt[System Prompt: prompts/system/translator.md] --> Router[PromptRouter.build_prompt]
    FormatRule[Format Rules: prompts/rules/formats/*.md] --> Router
    DomainRule[Domain Rules: prompts/rules/domains/*.md] --> Router
    SourceGuide[Source Language Guides: prompts/skills/languages/source/*.md] --> Router
    TargetGuide[Target Language Style Guides: prompts/skills/languages/target/*.md] --> Router
    
    Router --> CompositePrompt[Composite Instruction Set for LLM Batch]
```

### Synchronized Target Language Prompt Parity

Both standalone codebases ship the complete, self-contained prompt skill hierarchy with zero cross-project symlinks:

- **`InfiTransCLI` & `file_translated_app` (Full Parity)**:
  - Both contain all **15 target language style guides** located in `infitrans/prompts/skills/languages/target/` and `file_translated_app/backend/app/prompts/skills/languages/target/`:
    `ar.md`, `de.md`, `en.md`, `es.md`, `fr.md`, `hi.md`, `id.md`, `ja.md`, `ko.md`, `pt.md`, `ru.md`, `th.md`, `vi.md`, `zh-TW.md`, `zh.md`.
  - These guides enforce target-language typographical and stylistic conventions (e.g. Vietnamese pronoun hierarchy, Japanese honorific registers, German noun capitalization, French non-breaking spaces, Arabic RTL punctuation).
  - `PromptRouter` resolves case-sensitive regional codes such as `zh-TW` seamlessly across both engines.

---

## 7. Concurrency, Task Processing & State Management

```mermaid
sequenceDiagram
    autonumber
    participant Client as User / Browser
    participant API as InfiTrans Interface
    participant Queue as Concurrency Controller
    participant Engine as Translation Orchestrator
    participant State as State / Event Bus

    alt InfiTransCLI (In-Process Concurrency)
        Client->>API: infitrans translate document.docx
        API->>Queue: asyncio.Semaphore(concurrency=2)
        Queue->>Engine: Run chunk batches sequentially / throttled
        Engine->>State: Write to cache.db & update Rich Progress
        State-->>Client: Terminal Progress Bar / Exit 0
    else file_translated_app (Distributed Worker Pool)
        Client->>API: POST /api/jobs/ (upload file)
        API->>State: Insert SurrealDB job (status="queued")
        API->>Queue: WorkerPool.enqueue(job_id)
        API-->>Client: HTTP 201 Created {"job_id": "..."}
        Client->>State: GET /api/jobs/stream (SSE Connection)
        Queue->>Engine: Worker task picks up job
        Engine->>State: Emit event_bus.publish(user_id, job_update)
        State-->>Client: SSE event: {"status": "translating", "progress": 0.45}
        Engine->>State: Upload result to MinIO & update DB (status="completed")
        State-->>Client: SSE event: {"status": "completed", "progress": 1.0}
    end
```

### Comparison of Execution Models

1. **InfiTransCLI**:
   - Single-process, CLI-scoped execution.
   - Concurrency is managed via `asyncio.Semaphore` (configured via `--concurrency` flag, default: 2), which restricts the number of simultaneous batch completion requests sent to the LLM backend.
   - Progress is rendered synchronously to `stderr` using Rich live display tables or emitted as raw JSON lines when running in machine-readable mode.
2. **file_translated_app**:
   - Decoupled, multi-tenant architecture.
   - HTTP requests upload files directly to MinIO S3 and register a job record in SurrealDB with status `"queued"`.
   - `WorkerPool` maintains a bounded `asyncio.Queue(maxsize=100)` consumed by persistent worker tasks.
   - Workers download input files to a sandboxed `/tmp` directory, execute translation, upload final artifacts to MinIO S3 (`outputs/` bucket), and update the database.
   - Real-time progress is published through an in-memory `EventBus` and pushed to connected browser clients over Server-Sent Events (`/api/jobs/stream`).

---

## 8. Codebase Lineage & Duplication Analysis

Exhaustive file-by-file comparison confirms that approximately 70% of the core translation engine in `file_translated_app/backend/app/agent/` and `InfiTransCLI/infitrans/engine/` is identical or near-identical:

| Component Category | Module Path (Backend) | Module Path (CLI) | Status | Key Differences / Divergence |
|:---|:---|:---|:---:|:---|
| **Text Extractor** | `app/agent/extractor.py` | `infitrans/engine/extractor.py` | **Parity** | Both register `docx, xlsx, pptx, epub, pdf, txt, md, csv` in `EXTRACTORS`. |
| **Pipeline Orchestrator**| `app/agent/orchestrator.py` | `infitrans/engine/orchestrator.py`| **Parity** | 1:1 pipeline logic; Backend integrates SurrealDB vector TM and worker event bus, CLI integrates `.i18n.yaml` sidecar & SQLite cache. |
| **Batch Translator** | `app/agent/translator.py` | `infitrans/engine/translator.py` | **Parity** | Synchronized RALPH loop, `<think>` stripping, and TM snippet sanitization; Backend uses SurrealDB vector TM, CLI uses SQLite. |
| **Prompt Router** | `app/agent/prompt_router.py` | `infitrans/engine/prompt_router.py`| **Identical** | Synchronized logic and all 41 prompt/skill files (`ooxml.md`, `epub.md`, `plaintext.md`, 7 domains, 15 source + 15 target languages). |
| **Vision Lane** | `app/agent/vision.py` | `infitrans/engine/vision.py` | **Identical** | 3-Pillar DTP engine (pure NumPy/Pillow + PyMuPDF, zero OpenCV). |
| **Regenerate Lane** | `app/agent/regenerate.py` | `infitrans/engine/regenerate.py` | **Identical** | VLM semantic HTML/CSS + Headless Chromium rendering for scans/images/high-expansion pages. |
| **Lane Classifier** | `app/agent/classify.py` | `infitrans/engine/classify.py` | **Identical** | Routes scanned/raster PDFs & images to Regenerate and born-digital PDFs to Measure. |
| **Quality Verifier** | `app/agent/verify.py` | `infitrans/engine/verify.py` | **Identical** | 11-step visual verification suite + `verify_epub` OCF container & XHTML checks. |
| **Confidence Scorer** | `app/agent/confidence.py` | `infitrans/engine/confidence.py` | **Identical** | Heuristic + calibrated System-1 scoring. |
| **XLIFF Handler** | `app/agent/xliff.py` | `infitrans/engine/xliff.py` | **Identical** | Dual XLIFF 1.2 & 2.1 round-trip support with FIFO duplicate source matching. |
| **OOXML & EPUB Reconstructors**| `app/agent/reconstructor/*.py`| `infitrans/engine/reconstructor/*.py`| **Identical** | 1:1 parity across `docx.py`, `xlsx.py`, `pptx.py`, `epub.py`, `plaintext.py`, and `pdf_text.py`. |
| **Model Router** | `app/llm/model_router.py` | `infitrans/llm/model_router.py` | **Identical** | Synchronized pair + domain model resolution. |
| **OpenAI Compat Client**| `app/llm/openai_compat.py`| `infitrans/llm/openai_compat.py` | **Identical** | Synchronized HTTP + streaming error handling. |
| **LLM Factory** | `app/llm/factory.py` | `infitrans/llm/factory.py` | **Parity** | Both wire `api_key` and cloud/local provider routing cleanly. |
| **Ollama Client** | `app/ollama/client.py` | `infitrans/ollama/client.py` | **Parity** | Both support Bearer token auth for Ollama Cloud / remote endpoints. |
| **Safe XML Utilities** | `app/utils/safe_xml.py` | `infitrans/utils/safe_xml.py` | **Identical** | Duplicated verbatim. |

### Strategic Recommendation for Unification
To eliminate technical debt and prevent divergence bugs, the core translation engine (`extractor`, `safe_xml`, `reconstructor`, `vision`, `regenerate`, `classify`, `verify`, `prompt_router`, `prompts/`) should be extracted into a shared library package (e.g. `infitrans-core`). Both `InfiTransCLI` and `file_translated_app` would consume `infitrans-core` as a standard dependency, ensuring unified bug fixes and synchronized prompt enhancements.
