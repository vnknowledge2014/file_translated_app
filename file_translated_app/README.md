<p align="center">
  <img src="frontend/src/lib/assets/favicon.svg" width="64" alt="InfiTrans Logo" />
</p>

<h1 align="center">InfiTrans Web Application</h1>

<p align="center">
  <strong>Enterprise Document Translation Web Platform</strong><br>
  <em>Distributed Architecture · Multi-Model LLM Routing · SurrealDB v3 Vector TM · MinIO S3 SSE-C · Solana Web3</em>
</p>

<p align="center">
  <a href="docs/architecture.md"><img src="https://img.shields.io/badge/Architecture-Deep--Dive-blue.svg" alt="Architecture" /></a>
  <a href="docs/api_reference.md"><img src="https://img.shields.io/badge/API_Reference-45_Endpoints-green.svg" alt="API Reference" /></a>
  <a href="docs/backend_modules.md"><img src="https://img.shields.io/badge/Backend_Modules-74_Modules-orange.svg" alt="Backend Modules" /></a>
  <a href="docs/testing_runbook.md"><img src="https://img.shields.io/badge/Tests-1222_Passed_|_2_Skipped-emerald.svg" alt="Tests" /></a>
  <a href="docs/storage_schemas.md"><img src="https://img.shields.io/badge/Storage-SurrealDB_v3_+_MinIO-purple.svg" alt="Storage" /></a>
</p>

---

## 📚 Documentation Suite Navigation

Explore the comprehensive documentation suite for the web platform:

| Document | Primary Focus & Coverage |
|:---|:---|
| 🏛️ **[System Architecture](docs/architecture.md)** | End-to-end data flow, dual translation pipelines (OOXML vs Visual), background worker queue, Translation Memory vector search, and Mermaid diagrams. |
| 🔌 **[API Reference](docs/api_reference.md)** | Exhaustive reference of all 11 routers and 45 endpoints (32 core + 13 admin), request/response schemas, auth scopes, rate limiting, and real-time SSE stream protocol (`/api/jobs/stream`). |
| 📦 **[Backend Module Catalog](docs/backend_modules.md)** | 100% catalog of all 74 Python modules in `backend/app/` across all 9 architectural tiers with classes, exports, and responsibilities. |
| 🎨 **[Frontend Architecture](docs/frontend_architecture.md)** | SvelteKit 2 SPA architecture, routing layout, all 16 route surfaces, 8 components, 25 bespoke SVG icons, Svelte stores, Paraglide compiler i18n, and Solana Phantom wallet login. |
| 💾 **[Storage & Database Schemas](docs/storage_schemas.md)** | SurrealDB v3 schemas (all 9 tables, fields, unique indexes, vector similarity search) and MinIO S3 object storage with SSE-C customer key encryption and retention rules. |
| 🧪 **[Testing & Onboarding Runbook](docs/testing_runbook.md)** | Developer onboarding runbook, services setup (SurrealDB, MinIO, uv venv, frontend pnpm), exact test commands, empirical test metrics (**1,222 passed, 2 skipped**), and troubleshooting. |

---

## Overview

**InfiTrans** is an enterprise-grade document translation platform engineered for security, high throughput, and layout preservation. It operates in both air-gapped zero-trust environments (via local Ollama inference) and multi-cloud environments (via OpenRouter, OpenAI, Anthropic Claude, and Google Gemini).

### Platform Highlights

- **Dual Translation Pipelines (13 Formats)**:
  - **Lane A (Deterministic OOXML, EPUB OCF & Plaintext)**: Pure Python non-destructive XML/XHTML surgery for DOCX, XLSX, PPTX, EPUB (EPUB 2 & EPUB 3), TXT, MD, and CSV preserving 100% of formatting, charts, formulas, ebook chapters/TOC, cover art, `<ruby>` furigana stripping, and vertical→horizontal layout adaptation.
  - **Lane B (Visual Document Pipeline)**: In-place text replacement for born-digital PDFs via PyMuPDF typesetting, and pixel-accurate visual synthesis for scanned forms and images (`PNG`, `JPG`, `JPEG`, `WEBP`, `TIFF`) via headless Chromium.
- **SurrealDB v3 Vector Translation Memory**: Exact SHA-256 caching combined with 1024-dimensional semantic vector similarity search (`snowflake-arctic-embed2:568m`) to eliminate redundant LLM calls.
- **Enterprise Storage Security**: MinIO S3 object storage with AES-256 Customer-Provided Key encryption (SSE-C) enforced over HTTPS, and automated 14-day data retention lifecycles.
- **Solana Web3 Authentication & USDC Billing**: Passwordless Phantom wallet authentication using Ed25519 signature challenges, and on-chain SPL USDC payment settlement with replay protection.
- **Real-Time Job Streaming**: W3C Server-Sent Events (`/api/jobs/stream`) providing instant browser progress updates across 5 lifecycle phases.
- **Bilingual Review Editor & XLIFF Round-Trip**: In-app side-by-side Web Segment Editor (`BilingualEditor.svelte`) with confidence scoring, plus bidirectional XLIFF 1.2 and 2.1 CAT tool import/export across DOCX, XLSX, PPTX, EPUB, TXT, MD, and CSV.

---

## System Architecture

```mermaid
graph TB
    subgraph Client ["Client (Browser SPA)"]
        UI["SvelteKit 2 SPA<br/>Paraglide i18n · Svelte Stores"]
        Phantom["Phantom Wallet<br/>Solana Web3 Ed25519"]
        UI <--> Phantom
    end

    subgraph DC ["Docker Infrastructure / Backend"]
        subgraph FastAPI ["FastAPI Application :8000"]
            AUTH["Dual Auth Module<br/>Solana Challenge/Verify + API Keys"]
            ROUTES["11 REST Routers / 45 Endpoints<br/>Upload, Jobs, Review, Billing, Admin"]
            BUS["EventBus (app/event_bus.py)<br/>In-Process SSE Pub/Sub"]
            WORKER["WorkerPool (app/worker.py)<br/>Bounded Async Queue"]
        end

        subgraph Pipelines ["Dual Translation Pipelines"]
            ORCH["Pipeline Orchestrator<br/>(app/agent/orchestrator.py)"]
            OOXML["Lane A: Deterministic OOXML<br/>DOCX, XLSX, PPTX, Plaintext"]
            VISION["Lane B: Visual Document Pipeline<br/>PDF, Scans, Images"]
            TM_ENG["Translation Memory Engine<br/>Exact SHA-256 + Vector Cosine"]
            ROUTER["Model Router<br/>Tiered Multi-Model Fallback"]
        end

        subgraph StorageTier ["Storage & Persistence"]
            SURREAL[("SurrealDB v3.2.4<br/>Jobs · Users · Glossary<br/>Vector TM · Reviews · Billing")]
            MINIO[("MinIO S3 Storage<br/>uploads · outputs<br/>SSE-C AES-256 Encryption")]
        end
    end

    subgraph LLM ["LLM Inference Engine"]
        OLLAMA["Local Ollama<br/>gemma4:31b-cloud"]
        CLOUD["Cloud Providers<br/>OpenRouter, OpenAI, Claude, Gemini"]
    end

    UI -->|HTTPS + JWT / API Key| ROUTES
    UI -->|SSE Stream: /api/jobs/stream| BUS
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

## Translation Lifecycle (5 Phases)

```mermaid
graph LR
    A[📄 Upload] --> B[Extract]
    B --> C[Translate]
    C --> D[Score]
    D --> E[Review]
    E --> F[Reconstruct]
    F --> G[📥 Download]
    
    B -- "safe_xml + zipfile<br/>Inline <tagN> Tokens" --> C
    C -- "Multi-Model Router<br/>Vector TM Cache" --> D
    D -- "5-Signal Heuristics<br/>HIGH / MED / LOW" --> E
    E -- "Web Bilingual Editor<br/>or CAT XLIFF Roundtrip" --> F
    F -- "Stream ZIP Clone<br/>Tag & Layout Restore" --> G
```

1. **Extract**: Pure library traversal (`zipfile`, `xml.etree`). Aggregates paragraph runs into translatable segments wrapped with `<tag1>...</tag1>` inline tags.
2. **Translate**: Checks SurrealDB Translation Memory (exact match + cosine similarity > 0.8). Routes batches to the resolved model with domain and language prompts.
3. **Score**: Evaluates 5 heuristic quality signals (source language leak, tag mismatch, length ratio anomalies, retry counts, cache hits) to categorize confidence.
4. **Review**: Fullscreen web bilingual editor (`BilingualEditor.svelte`) or XLIFF 1.2/2.1 export for offline CAT tools.
5. **Reconstruct**: Deterministic XML surgery deserializing tags into native runs without namespace or declaration corruption.

---

## Supported Formats & Languages

### Document Formats (13 Supported Types)
| Format | Pipeline Lane | Extraction Strategy | Reconstruction Strategy |
|:---|:---|:---|:---|
| **DOCX** | Lane A (OOXML) | `word/document.xml` + headers/footers/notes | Stream clone + XML run substitution |
| **XLSX** | Lane A (OOXML) | `xl/sharedStrings.xml` + sheets + drawings | Shared string surgery, formula ref preservation |
| **PPTX** | Lane A (OOXML) | `ppt/slides/slide*.xml` | Shape paragraph run substitution |
| **EPUB (2 & 3)** | Lane A (EPUB OCF) | `extract_epub`: OPF + spine XHTML + NCX/HTML5 TOC (`<ruby>` stripped) | `reconstruct_epub`: OCF `mimetype` Store + XHTML `<tagN>` + `rtl`→`ltr` + `verify_epub` |
| **TXT / MD** | Lane A (Plaintext) | Line-by-line + diagram token extraction | Line replacement + ASCII art grid expansion |
| **CSV** | Lane A (Plaintext) | Cell-by-cell scan | Cell replacement |
| **PDF (Digital)** | Lane B (Measure) | PyMuPDF text span extraction | In-place glyph typesetting & font resizing |
| **PDF (Scan) & Images** | Lane B (Regenerate) | Visual geometry fact extraction (`PNG`, `JPG`, `JPEG`, `WEBP`, `TIFF`) | LLM HTML/CSS synthesis + Headless Chromium render |

### Languages & Domains
- **15+ Languages**: Japanese (`ja`), Vietnamese (`vi`), Chinese (`zh`, `zh-TW`), Korean (`ko`), English (`en`), French (`fr`), German (`de`), Spanish (`es`), Thai (`th`), Indonesian (`id`), Russian (`ru`), Portuguese (`pt`), Arabic (`ar`), Hindi (`hi`).
- **Auto-Detection**: Built-in Unicode script analyzer (Hiragana, Katakana, CJK, Hangul, Arabic, Devanagari, Thai, Cyrillic) + optional FastText classifier.
- **6 Translation Domains**: `general`, `it`, `medical`, `legal`, `finance`, `marketing`.

---

## Quick Start

### 1. Start Services via Docker Compose
Run SurrealDB and MinIO in the background:
```bash
docker compose up -d surrealdb minio
```

### 2. Configure Environment
```bash
cp .env.example .env
# Defaults work out-of-the-box for local development
```

### 3. Run Backend & Frontend

#### Backend:
```bash
cd backend
uv venv .venv && source .venv/bin/activate
uv pip install -r requirements.txt
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

#### Frontend:
```bash
cd frontend
npm install
npx @inlang/paraglide-js compile --project project.inlang --outdir src/lib/paraglide
npm run dev
```

Open `http://localhost:5173` (or `http://localhost:8000` under Docker).

---

## Empirical Test Verification

The backend test suite runs hermetically with pre-import mocking of SurrealDB in `conftest.py`:

```bash
cd backend
uv run --with-requirements requirements.txt pytest -q
```

**Empirical Result (`v2.1.0`)**:
```text
================= 1222 passed, 2 skipped in 16.82s ==================
```
- **1,222 Passed**: 100% pass rate across all 61 unit, integration, EPUB OCF, and E2E test modules.
- **2 Skipped**: Optional `surrealdb[embedded]` C-extension `mem://` engine tests cleanly skipped when not installed.

For full details, see the **[Developer Testing Runbook](docs/testing_runbook.md)**.
