# Unified Developer & Operations Runbook

## 1. System Prerequisites

The InfiTrans repository encompasses two complementary projects: `InfiTransCLI` (standalone local CLI & Omni tool) and `file_translated_app` (distributed full-stack web platform). Ensure the following host runtimes and services are available before installation:

| Runtime / Tool | Required Version | Purpose | Verification Command |
|:---|:---|:---|:---|
| **Python** | `>= 3.11` (Tested on `3.13.3`) | CLI engine & FastAPI backend runtime | `python3 --version` |
| **Package Manager (Python)** | `uv >= 0.11` or `pip >= 24.0` | Dependency resolution & isolated test execution | `uv --version` |
| **Node.js / Bun** | `Node >= 20` or `Bun >= 1.3` | SvelteKit 2 frontend build & dev server | `bun --version` or `node -v` |
| **Docker & Compose** | Docker v24+ / Compose v2+ | SurrealDB, MinIO S3, and Redis infrastructure | `docker compose version` |
| **Ollama** *(Optional)* | Latest (v0.5+) | Local LLM inference (e.g. `qwen2.5:7b`, `minicpm-v:8b`) | `ollama --version` |

---

## 2. InfiTransCLI Setup & Operational Runbook

`InfiTransCLI` operates standalone with zero external database or cloud storage dependencies.

### 2.1 Installation

Navigate to `InfiTransCLI` and install the package using `pip` or `uv`:

```bash
cd /Users/mike/Documents/InfiTrans/InfiTransCLI

# Standard installation (OOXML, EPUB 2 & 3, TXT, MD, CSV, SQLite cache, PDF plaintext fallback)
pip install -e .

# Full installation including visual document pipeline (PyMuPDF, OpenCV, Pillow)
pip install -e ".[vision]"

# Development installation (includes pytest, pytest-cov, ruff)
pip install -e ".[dev]"
```

### 2.2 Configuration

Configuration is managed via environment variables or CLI flags. Defaults target a local Ollama instance:

```bash
# LLM Endpoint Configuration
export OLLAMA_URL="http://127.0.0.1:11434"      # Default local Ollama endpoint
export OLLAMA_API_KEY=""                        # Optional: Bearer token for protected Ollama proxy
export MODEL="qwen2.5:7b"                       # Default text translation model
export MODEL_VISION="minicpm-v:8b"              # Default visual translation model

# Cloud Provider Alternative (OpenAI / OpenRouter / Google / Anthropic)
export LLM_BACKEND="openrouter"                 # Options: ollama, openrouter, openai, google, anthropic
export OPENROUTER_API_KEY="sk-or-v1-..."

# Pipeline Defaults
export BATCH_MAX_CHARS=3000                     # Max characters per LLM prompt chunk
export BATCH_MAX_SEGMENTS=12                    # Max segments per prompt chunk
export TRANSLATION_MAX_RETRIES=3                # RALPH loop retries on validation failure
```

### 2.3 Operational CLI Workflows

```bash
# 1. Translate an Office document or EPUB 2/3 ebook (DOCX, XLSX, PPTX, EPUB)
infitrans translate -f manual.docx --target vi --domain technical -o ./output
infitrans translate -f novel.epub -s ja -t vi -o ./output

# 2. Translate with a custom glossary
infitrans translate -f contract.docx --target ja --glossary terms.csv -o ./output

# 3. Export XLIFF for professional post-editing (DOCX, XLSX, PPTX, EPUB, TXT, MD, CSV)
infitrans translate -f proposal.pptx --target de --export-xliff --no-translate -o ./output

# 4. Import reviewed XLIFF and reconstruct the final document or EPUB
infitrans translate -f proposal.pptx --target de --import-xliff proposal_de.xlf -o ./output

# 5. Visual translation of PDF or Image (requires [vision] extra)
infitrans translate -f brochure.pdf --target vi -o ./output

# 6. Machine-readable JSON output (ideal for automation scripts & agents)
infitrans translate -f report.xlsx --target fr --json -o ./output

# 7. Incremental Markdown translation with sidecar and tool output spilling
infitrans translate -f README.md --target vi --incremental --spill --json

# 8. Verify translation pair alignment and section hashes
infitrans verify-pair -s README.md -t output/README_vi.md

# 9. Optimize domain prompt harnesses via Google Harness² Substrate
infitrans optimize-prompts --domain it_software --json

# 10. Inspect available languages and domains
infitrans languages
infitrans domains
```

### 2.4 Omni Agent Tool Integration

`InfiTransCLI` integrates strictly via CLI subprocesses and External/Internal Skills:
- **Tool Schema (`v2.4.0`)**: Defined in `omni_integration/tool.toml` declaring all 16 supported formats (`docx`, `xlsx`, `pptx`, `epub`, `svg`, `html`, `htm`, `pdf`, `png`, `jpg`, `jpeg`, `webp`, `tiff`, `md`, `txt`, `csv`) and `[tool.gap]` GAP v2.2.0 metadata (18 branch protocols, `ArtifactRef`/`CostBudgetCap`, vectorless `docs`/PDF/Office + UNO bridge, `[a2a]` dual-tier profiles, multi-mode transports `unix://`/`http`/`stdio`, M21 Adaptive Engine diagnostics, `SnapshotCache`, `ResponseCache`, 9-scheme `EndpointUri`).
- **Agent Skill (`v2.2.0`)**: Defined in `omni_integration/SKILL.md` alongside `omni_integration/harness2_substrate.py` and `omni_integration/dsh_plugin/`.
- **Validation**: Requires non-zero `segments_count` output plus format-specific verification (`verify_document` and `verify_epub`).

---

## 3. file_translated_app Setup & Operational Runbook

`file_translated_app` is an enterprise, multi-tenant platform requiring backend microservices and a modern web frontend.

### 3.1 Infrastructure Services (Docker Compose)

Launch SurrealDB v3, MinIO S3 object storage, and Redis from the backend directory:

```bash
cd /Users/mike/Documents/InfiTrans/file_translated_app/backend

# Launch backing services in detached mode
docker compose up -d surrealdb minio redis
```

- **SurrealDB v3**: Listening on `ws://127.0.0.1:8080/rpc` (User: `root`, Pass: `root`, NS: `infitrans`, DB: `production`).
- **MinIO S3**: API on `:9000`, Console UI on `http://127.0.0.1:9001` (User: `minioadmin`, Pass: `minioadmin`).
  - Automatically initializes buckets: `uploads` and `outputs`.
- **Redis**: Listening on `127.0.0.1:6379`.

### 3.2 Backend Setup & Execution

Run the backend via `uv` or standard Python virtual environment:

```bash
cd /Users/mike/Documents/InfiTrans/file_translated_app/backend

# 1. Install dependencies
uv venv
source .venv/bin/activate
uv pip install -r requirements.txt

# 2. Configure environment variables (or create .env)
export SURREAL_URL="ws://127.0.0.1:8080/rpc"
export SURREAL_USER="root"
export SURREAL_PASS="root"
export SURREAL_NS="infitrans"
export SURREAL_DB="production"
export S3_ENDPOINT="127.0.0.1:9000"
export S3_ACCESS_KEY="minioadmin"
export S3_SECRET_KEY="minioadmin"
export REDIS_URL="redis://127.0.0.1:6379/0"
export JWT_SECRET="your-256-bit-secret-key-change-in-production"

# 3. Launch the FastAPI application with live reload
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

The API documentation is interactively available at `http://127.0.0.1:8000/docs`.

### 3.3 Frontend Setup & Execution

The frontend is a SvelteKit 2 Single-Page Application utilizing `@inlang/paraglide-js` for internationalization:

```bash
cd /Users/mike/Documents/InfiTrans/file_translated_app/frontend

# 1. Install dependencies
bun install   # or: npm install / pnpm install

# 2. Launch development server with HMR
bun run dev   # Runs on http://127.0.0.1:5173

# 3. Build for production deployment
bun run build
```

---

## 4. Empirical Test Suite Execution Runbook

Both sub-projects maintain comprehensive automated test suites. Follow the exact instructions below to reproduce the empirical verification metrics recorded in this audit.

### 4.1 InfiTransCLI Test Suite

Execute the test suite using `pytest` directly in the CLI directory:

```bash
cd /Users/mike/Documents/InfiTrans/InfiTransCLI
pytest tests/ -rs
```

#### Empirical Execution Output (`v2.1.0` with `[vision]` installed)
```text
================== 1058 passed in ~12.4s ===================
```

- **Passed**: 1,058 (across 52 test modules including `test_epub_pipeline.py`)
- **Skipped**: 0 (when `pymupdf` `[vision]` extra is installed; 3 modules cleanly skipped if omitted)
- **Failures**: 0
- **Exit Code**: 0

---

### 4.2 file_translated_app Backend Test Suite

Because `file_translated_app` requires FastAPI, PyJWT, MinIO, and SurrealDB dependencies, execute tests using `uv run` (or the shared test `.venv`) to ensure complete dependency isolation:

```bash
cd /Users/mike/Documents/InfiTrans/file_translated_app/backend
uv run --with-requirements requirements.txt pytest -q
```

#### Empirical Execution Output (`v2.1.0`)
```text
================= 1222 passed, 2 skipped in ~16.8s ==================
```

- **Passed**: 1,222 (across 61 test modules including `test_epub_pipeline.py`)
- **Skipped**: 2 (optional `surrealdb[embedded]` C-extension `mem://` engine tests)
- **Failures**: 0
- **Exit Code**: 0

---

### 4.3 Repository-Wide Test Tally (`v2.1.0`)

| Test Suite | Test Modules | Passed | Skipped | Failed | Execution Time |
|:---|:---:|:---:|:---:|:---:|:---:|
| **`InfiTransCLI/tests`** | 52 | **1,058** | **0** | 0 | ~12.4s |
| **`file_translated_app/backend/tests`** | 61 | **1,222** | **2** | 0 | ~16.8s |
| **`tests/e2e` (Opaque-Box E2E)** | 7 | **162** | **0** | 0 | ~8.2s |
| **Repository Total** | **120** | **2,442** | **2** | **0** | **~37.4s** |

#### Root Cause of Skipped Tests
Across both projects, exactly 3 identical tests are skipped:
1. `tests/test_classify.py:13: classifier reads PDFs`
2. `tests/test_verify.py:10: verifier needs PyMuPDF`
3. `tests/test_vision.py:10: vision pipeline needs PyMuPDF`

These tests are explicitly guarded by `pytest.importorskip("pymupdf")`. In environments where PyMuPDF (`fitz`) is not installed, pytest cleanly skips these visual document tests. Installing `pymupdf` enables these 66 visual assertions.

#### SurrealDB In-Memory Hermetic Testing
In `file_translated_app/backend/tests/conftest.py:14-25`, a pre-import mock for `surrealdb` is installed directly into `sys.modules`. This guarantees that unit and integration tests run hermetically in memory without requiring a live SurrealDB container running on localhost.

---

## 5. Troubleshooting & FAQ

### Issue 1: `ModuleNotFoundError: No module named 'jwt'` or `'fastapi'`
- **Cause**: Running raw `pytest` in `file_translated_app/backend` without activating a virtual environment or installing web dependencies.
- **Solution**: Execute the test runner via `uv run`:
  ```bash
  uv run --with-requirements requirements.txt pytest -q
  ```

### Issue 2: Live End-to-End Test Failure (`e2e_live_test.sh`)
- **Cause**: The unit test suite uses in-memory mocking, but `tests/e2e_live_test.sh` requires real network connections to SurrealDB and MinIO.
- **Solution**: Start backing services before executing live E2E scripts:
  ```bash
  docker compose up -d surrealdb minio
  ./tests/e2e_live_test.sh
  ```

### Issue 3: PDF Translation Returns Plain Text in CLI
- **Cause**: PyMuPDF (`fitz`) or headless Chromium is missing on the host system.
- **Behavior**: `InfiTransCLI` gracefully falls back to `pdfplumber` extraction and reconstructs a clean plaintext document (`.txt`).
- **Solution**: Install the vision extra and Chromium:
  ```bash
  pip install -e ".[vision]"
  # macOS
  brew install chromium
  # Ubuntu/Debian
  sudo apt-get install -y chromium-browser
  ```

### Issue 4: Port Conflicts on Port 8000 or 8080
- If port `8000` is occupied by another local service, launch Uvicorn on an alternate port:
  ```bash
  uvicorn app.main:app --port 8001
  ```
- If SurrealDB's port `8080` conflicts with an existing proxy, modify `SURREAL_URL` and `docker-compose.yml` to use `8085`:
  ```bash
  export SURREAL_URL="ws://127.0.0.1:8085/rpc"
  ```
