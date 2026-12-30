# TEST_INFRA.md — InfiTrans E2E Test Infrastructure & Methodology

## 1. Executive Summary
This document defines the comprehensive opaque-box End-to-End (E2E) test infrastructure for InfiTrans, implemented in accordance with the Project Pattern Dual Track methodology. The test suite exercises the system exclusively via public user-facing surfaces (CLI commands and FastAPI HTTP endpoints), treating internal implementations as black boxes.

## 2. Test Architecture & 4-Tier Taxonomy

The test suite is structured into 4 distinct tiers satisfying the target volume equation:
$$\text{Min Targets} \ge 11 \times N + \max(5, \lfloor N/2 \rfloor) = 11 \times 12 + 6 = 138 \text{ tests}$$
The current suite executes **162 tests** (100% passing).

```
tests/e2e/
├── conftest.py                   # Shared opaque-box fixtures, test document factories & mocks
├── test_epub_e2e.py              # EPUB 2 & 3 OCF CLI + Web API end-to-end verification
├── test_tier1_cli_core.py        # Tier 1: CLI Features 1–7 (Formats, XLIFF, Sidecar, Spill, Glossary, Domains)
├── test_tier1_cli_tools.py       # Tier 1: CLI Features 8–11 (verify-pair, optimize-prompts, config, languages/domains)
├── test_tier1_api_features.py    # Tier 1: Web API Feature 12 (Health, Auth, Upload, Jobs, Segments, Reconstruct)
├── test_tier2_boundaries.py      # Tier 2: 7 Boundary Dimensions (Empty, Unicode, Paths, Malformed, XML, Think, Config)
├── test_tier3_combinations.py    # Tier 3: Pairwise Cross-Feature Interactions & Compound Workflows
└── test_tier4_scenarios.py       # Tier 4: Real-World Enterprise Multi-Format End-to-End User Journeys
```

### Tier Definitions
1. **Tier 1: Feature Coverage (83 Tests)**
   - Strict functional baseline for each of the 12 feature areas specified in `PROJECT.md` and `ORIGINAL_REQUEST.md`.
   - Verifies the primary happy path, parameter validation, and standard outputs for CLI commands and HTTP endpoints.
2. **Tier 2: Boundary & Corner Cases (37 Tests)**
   - Stresses system boundaries across 7 adversarial dimensions:
     - 0-byte and whitespace-only files.
     - Unicode diacritics (Vietnamese tone marks, CJK kanji/kana, RTL Arabic, surrogate emojis, non-breaking spaces).
     - Cross-platform paths (Windows backslashes, directory paths with spaces, deep hierarchies).
     - Corrupted archives (non-ZIP docx/xlsx, malformed JSON, unclosed XML).
     - Duplicate source keys and positional homograph preservation (E-H5).
     - Thinking-model `<think>...</think>` tag stripping and prompt delimiters (E-H9).
     - Configuration parameter limits and domain validation fallbacks (E-H6).
3. **Tier 3: Cross-Feature Combinations (25 Tests)**
   - Validates pairwise interactions and orthogonal parameter combinations:
     - XLIFF export (1.2/2.1) + section-hash sidecar generation.
     - Incremental translation + tool output spilling (`--incremental` + `--spill`).
     - Customer glossary + domain-specific system prompts (Legal, Medical, IT).
     - Blank XLIFF export (`--no-translate`) + simulated CAT review + `--import-xliff` reconstruction.
     - Configuration mutation via `config set` interacting with CLI execution.
     - `verify-pair --write` sidecar generation feeding directly into incremental translations.
     - Batch-scoped glossary matching across concurrent worker batches.
4. **Tier 4: Real-World Production Scenarios (15 Tests)**
   - Realistic end-to-end simulations of enterprise user workflows:
     - Multi-chapter technical manual (`.md`) with code blocks and tables.
     - Corporate NDA (`.docx`) in legal domain with terminology locks and XLIFF 2.1 audit trail.
     - Clinical trial report (`.txt`) in medical domain with strict contraindication terminology.
     - Global financial statements (`.xlsx`) with multiple sheets and XLIFF 1.2 auditing.
     - Cloud architecture presentation (`.pptx`) with shapes and IT domain optimization.
     - Customer support catalog (`.csv`) with multiline cells and quotes.
     - Full Web API collaborative review and reconstruction lifecycles.

## 3. Environment Prerequisites & Execution

### Python Environment
- Python Version: Python 3.13+ (or 3.10+)
- Virtual Environment: `/Users/mike/Documents/InfiTrans/InfiTransCLI/.venv`
- Core Dependencies Installed: `pytest`, `fastapi`, `starlette`, `httpx`, `python-docx`, `openpyxl`, `python-pptx`, `surrealdb`, `minio`, `pyjwt`, `python-multipart`, `bcrypt`, `passlib`.

### Runner Command
From project root (`/Users/mike/Documents/InfiTrans`):
```bash
/Users/mike/Documents/InfiTrans/InfiTransCLI/.venv/bin/python3 -m pytest tests/e2e -v
```

To run a specific tier:
```bash
# Tier 1
/Users/mike/Documents/InfiTrans/InfiTransCLI/.venv/bin/python3 -m pytest tests/e2e/test_tier1_cli_core.py tests/e2e/test_tier1_cli_tools.py tests/e2e/test_tier1_api_features.py -v

# Tier 2
/Users/mike/Documents/InfiTrans/InfiTransCLI/.venv/bin/python3 -m pytest tests/e2e/test_tier2_boundaries.py -v

# Tier 3
/Users/mike/Documents/InfiTrans/InfiTransCLI/.venv/bin/python3 -m pytest tests/e2e/test_tier3_combinations.py -v

# Tier 4
/Users/mike/Documents/InfiTrans/InfiTransCLI/.venv/bin/python3 -m pytest tests/e2e/test_tier4_scenarios.py -v
```

## 4. Opaque-Box Isolation & Mocking Strategy

1. **CLI Execution**: Uses Click's `CliRunner` invoking `infitrans.cli:cli`. All inputs are passed via standard command-line flags (`-f`, `-s`, `-t`, `--domain`, `--export-xliff`, `--json`), and outputs are parsed from stdout/stderr.
2. **Web API Execution**: Uses Starlette/FastAPI `TestClient` invoking public HTTP routes (`/api/health`, `/api/upload`, `/api/jobs/{id}`, `/api/download/{id}`).
3. **LLM Inference Isolation**: An opaque test double intercepts the LLM client call in `mock_llm_translate`. It synthesizes valid target language translations that preserve all document tags (`<tag1>`, `<tag2/>`) and respects glossary terminology locks without requiring live Ollama cloud GPU connectivity during automated CI runs.
4. **Storage & DB Isolation**: Web API tests patch backend SurrealDB queries and MinIO storage handlers with memory/mock doubles, isolating tests from external network daemons and avoiding macOS read-only filesystem restrictions on `/data`.
