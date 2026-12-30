# InfiTransCLI — High-Performance Document Translation CLI

> **High-performance, document-native localization suite.**  
> Translate enterprise documents (`.docx`, `.xlsx`, `.pptx`, `.epub`, `.md`, `.txt`, `.csv`) and visual documents (`.pdf`, `.png`, `.jpg`, `.jpeg`, `.webp`, `.tiff`) with **zero layout corruption**, deterministic XML/OCF handling, and OCR-free multimodal vision. Operates 100% local-first via Ollama or with major cloud LLMs through CLI and Skills.

---

## Documentation Navigation

Comprehensive technical documentation is maintained in the [`docs/`](docs/) directory:

| Document | Focus & Contents |
| :--- | :--- |
| **[Architecture Deep Dive](docs/architecture.md)** | End-to-end translation pipelines, native ZIP/XML & OCF EPUB deterministic manipulation, XML safety mechanisms (`safe_xml.py`), Dual-Lane Vision Pipeline (Measure vs. Regenerate), cascading model routing, and Mermaid sequence diagrams. |
| **[100% Python Module Catalog](docs/modules.md)** | Exhaustive documentation of **all 55 Python modules** across 6 tiers (`root`, `engine`, `reconstructor`, `llm`, `ollama`, `utils`) plus `omni_integration` with classes, functions, dependencies, error handling, and security measures. |
| **[CLI Command Reference](docs/cli_reference.md)** | Full specification of all Click commands (`translate`, `verify-pair`, `optimize-prompts`, `gap`, `languages`, `domains`, `config show`, `config set`), argument/option constraints, exit codes, stream separation, and JSON output schemas. |
| **[Omni & GAP Integration](docs/omni_integration.md)** | Specification of Omni UltraAgent integration (`tool.toml`, `SKILL.md`, `dsh_plugin`), native GraphProtocol (GAP v2.0.1, **Zero-MCP**), confidence thresholds, CAT tool exchange runbooks, and `v2.4.0` tool contract (`v2.2.0` CLI package). |
| **[Repo GAP v2.0.1 Integration Guide](../docs/gap_integration.md)** | End-to-end GAP architecture across CLI, Web, & embedded Rust gateway (`1A + 2B + 3`, Milestones M16–M21), `gap.ngc.v1` connector ops, GraphQL/A2A/AG-UI, W3C VC v2.0 receipts, and turnkey [`gap/`](../gap/README.md) bundle. |
| **[Testing & Onboarding Runbook](docs/testing_runbook.md)** | Developer environment setup, dependency tiers, complete 52-file test catalog, empirical test metrics (**1,058 passed** CLI + **162 passed** E2E), and deep analysis of optional `pymupdf` dependencies. |

---

## Key Capabilities

- **13 Document Formats**: Full round-trip support for Office Open XML (`.docx`, `.xlsx`, `.pptx`), EPUB 2 & EPUB 3 ebooks (`.epub`), plaintext formats (`.md`, `.txt`, `.csv`), and visual media (`.pdf`, `.png`, `.jpg`, `.jpeg`, `.webp`, `.tiff`).
- **Deterministic & Zero-Office Architecture**: Operates directly on raw ZIP/OCF containers and XML/XHTML DOM trees without requiring Microsoft Office, LibreOffice, Calibre, COM automation, or mutating third-party libraries (`python-docx`, `openpyxl`). All non-textual XML structures (VML shapes, drawingML, SmartArt, relationships) and EPUB assets (cover art, fonts, CSS, NCX/HTML5 TOC, uncompressed `mimetype` Store header) remain intact, while stripping `<ruby>` furigana and adapting Japanese vertical `rtl` layout to horizontal `ltr`.
- **Dual-Lane Vision Pipeline (OCR-Free)**:
  - *Measure Lane* (`vision.py`): For born-digital vector PDFs. Measures exact glyph geometry from PDF streams, queries vision LLMs solely for text, erases source glyphs, and typesets translated text directly into original coordinate boxes.
  - *Regenerate Lane* (`regenerate.py`): For scanned PDFs and flat raster images. Discovers geometric facts via NumPy, prompts vision models to synthesize clean HTML/CSS, composites harvested logos/icons, and renders output via headless Chromium.
- **Immune XML Safety (`safe_xml.py`)**: Strict protection against XML Billion Laughs entity expansion attacks and zip decompression bombs via 64KB prolog DTD rejection (while permitting benign XHTML DOCTYPE prologs in EPUB chapters without internal entities) and 64MB uncompressed member limits.
- **6 LLM Backends**: Local Ollama (default), Ollama Cloud, OpenRouter, OpenAI, Google Gemini, and Anthropic Claude.
- **Tiered Model Routing (`ModelRouter`)**: Dynamically resolves optimal LLM models based on exact language pair and domain overrides (e.g. `MODEL_JA_VI_LEGAL=gemma4:31b-legal`).
- **Round-Trip CAT Exchange (XLIFF 1.2 & 2.1)**: Export bilingual XLIFF files with inline `<tagN>` preservation for professional review in Trados, memoQ, or OmegaT across `.docx`, `.xlsx`, `.pptx`, `.epub`, `.md`, `.txt`, and `.csv`, and reconstruct translated documents directly from reviewed XLIFF files.
- **Thread-Safe WAL Caching**: Persistent SQLite cache (`~/.infitrans/cache.db`) using write-ahead logging (WAL) and `threading.local()` connection pooling to eliminate duplicate LLM calls.
- **RALPH Recovery Loop**: Retry with Augmented LLM Prompt Heuristics automatically recovers from batch delimiter mismatches, tag corruption, or source language residue leaks.
- **Verification Gate (`verify.py`)**: 11-step visual verification gate (`geometry`, `residue`, `assets`, `layout`, `divergence`, `pdf_metadata`, `dom_audit`, `text_vector_collision`, `text_overlap`, `pdf_rhythm`, `visual_qa`) plus `verify_epub` OCF container and XHTML structure checks.

---

## Installation

`InfiTransCLI` requires **Python >= 3.11** (verified on Python 3.13.3).

```bash
# 1. Base Installation (Deterministic OOXML & Plaintext translation)
pip install -e .

# 2. Vision Extra (Enables layout-preserving PDF and raster image translation)
pip install -e '.[vision]'

# 3. Development Extra (Pytest, asyncio, coverage, ruff linter)
pip install -e '.[dev]'

# 4. Full Installation (All extras)
pip install -e '.[dev,vision]'
```

---

## Quick Start

### 1. Basic Document & EPUB Translation
```bash
# Translate a Word document from Japanese to English
infitrans translate -f manual.docx -t en

# Translate an EPUB 2 or EPUB 3 ebook preserving OCF layout, TOC, and illustrations
infitrans translate -f novel.epub -s ja -t vi --json

# Translate an Excel workbook with IT domain prompt rules
infitrans translate -f spec.xlsx -s ja -t vi --domain it
```

### 2. Layout-Preserving PDF & Image Translation (Requires `[vision]`)
```bash
# Vector PDF: measures geometry, typesets translated text in-place (keeps vector graphics)
infitrans translate -f architecture.pdf -s ja -t vi     # -> output/architecture_vi.pdf

# Flat raster image: rebuilds layout via HTML/CSS and Chromium rendering
infitrans translate -f scan.png -s ja -t vi             # -> output/scan_vi.png
```

### 3. Using Terminology Glossaries
Enforce exact terminology mappings using CSV, TSV, Excel (.xlsx), or JSON files:
```bash
infitrans translate -f document.docx -t vi --glossary terms.csv
```

### 4. Incremental Markdown Translation & Sidecar Pairing
Reuse translations for unchanged sections via `.i18n.yaml` section hashes and spill large outputs to disk:
```bash
# Incremental translation with sidecar and tool output spilling
infitrans translate -f README.md -t vi --incremental --spill --json

# Verify translation pairing and section alignment in CI
infitrans verify-pair -s README.md -t output/README_vi.md

# Update/write confirmed section hashes to sidecar
infitrans verify-pair -s README.md -t output/README_vi.md --write
```

### 5. Google Harness² Prompt Optimization
Validate and optimize prompt/skill harnesses using recursive propose-probe-compose:
```bash
infitrans optimize-prompts --domain it_software --json
```

### 6. Structured JSON Output for Automation & Agents
```bash
infitrans translate -f presentation.pptx -t en --json
```
*Output JSON schema:*
```json
{
  "status": "completed",
  "output_path": "/path/to/output/presentation_en.pptx",
  "segments_count": 84,
  "duration_seconds": 8.12,
  "error": null,
  "xliff_path": null,
  "confidence_stats": {
    "total": 84,
    "high_count": 82,
    "medium_count": 2,
    "low_count": 0,
    "high_pct": 97.6,
    "avg_confidence": 0.96
  }
}
```

### 7. Round-Trip CAT Tool Workflow
```bash
# Step 1: Export blank bilingual XLIFF without calling the LLM
infitrans translate -f manual.docx -t vi --no-translate --export-xliff --xliff-version 2.1

# Step 2: Human linguist edits output/manual_vi.xlf in Trados / memoQ / OmegaT

# Step 3: Reconstruct translated Word document from reviewed XLIFF (skips LLM)
infitrans translate -f manual.docx -t vi --import-xliff output/manual_vi.xlf
```

---

## CLI Commands Summary

```
infitrans [--version] [--help]
├── translate [OPTIONS]        Translate a document file
├── verify-pair [OPTIONS]     Verify Markdown/text structural alignment and section hashes
├── optimize-prompts [OPTIONS] Validate and optimize prompt harnesses via Google Harness²
├── gap                          Native GraphProtocol (GAP v2.0.1, Zero-MCP) toolchain
│   ├── serve-connector / serve-ngc  Serve `gap.ngc.v1` connector (13 ops) over stdio, HTTP (:8091), or UDS
│   ├── describe [--json|--sdl]  Print CLI connector Describe catalog or raw GraphQL SDL
│   ├── emit-config [OPTIONS]    Generate `gap.toml` + Cedar `policy.cedar` (`gap config check` compliant)
│   ├── verify-receipt FILE      Verify a W3C VC v2.0 `eddsa-jcs-2022` receipt offline
│   ├── keygen [OPTIONS]         Generate Ed25519 PKCS#8/SPKI PEM + optional JWK keypair
│   ├── decide [OPTIONS]         Zero-token System-1 decision evaluation (`Query.gap.decide` / local)
│   ├── a2a <subcmd>             A2A v1.0 discovery, `SendMessage`, `GetTask`, `ListTasks`, `CancelTask`
│   ├── stream [OPTIONS]         Stream GraphQL SSE subscriptions (`POST /graphql/stream`)
│   └── query [OPTIONS]          Execute native GraphQL (`--persisted`, `--columnar`) via GAP Gateway
├── languages [--json]         List supported language profiles
├── domains [--json]           List supported translation domains
└── config
    ├── show [--json]          Show active configuration settings (33 keys; masks tokens/keys)
    └── set KEY VALUE          Persist a configuration key-value pair to .env
```

### Key Options for `infitrans translate`

| Flag | Parameter | Type | Default | Description |
| :---: | :--- | :--- | :---: | :--- |
| `-f` | `--file` | `Path(exists=True)` | **Required** | Input document path (`.docx`, `.xlsx`, `.pptx`, `.epub`, `.pdf`, `.png`, `.jpg`, `.jpeg`, `.webp`, `.tiff`, `.md`, `.txt`, `.csv`). |
| `-t` | `--target` | `TEXT` | **Required** | Target language ISO 639-1 code (e.g. `en`, `vi`, `ja`). |
| `-s` | `--source` | `TEXT` | `"auto"` | Source language code. When `"auto"`, scans whole document for CJK disambiguation. |
| — | `--domain` | `TEXT` | `"general"` | Domain profile: `auto`, `general`, `it`, `legal`, `medical`, `finance`, `marketing`. |
| `-o` | `--output` | `Path` | `./output` | Destination output directory. |
| — | `--glossary` | `Path(exists=True)` | `None` | Path to CSV, TSV, Excel (.xlsx), or JSON glossary file. |
| — | `--incremental` | `Flag` | `False` | Incremental translation reusing section hashes via `.i18n.yaml` sidecar. |
| — | `--sidecar` | `Path` | `None` | Explicit path to `.i18n.yaml` section-hash sidecar file. |
| — | `--spill` | `Flag` | `False` | Spill oversized tool output fields (`_segments`, large dicts) to disk via SpillPointer. |
| — | `--export-xliff` | `Flag` | `False` | Also export bilingual XLIFF file. |
| — | `--xliff-version`| `Choice(["1.2", "2.1"])` | `"2.1"` | XLIFF version format (default aligned to OASIS 2.1). |
| — | `--no-translate` | `Flag` | `False` | Export blank XLIFF only (skips LLM). |
| — | `--import-xliff` | `Path(exists=True)` | `None` | Reconstruct document from reviewed XLIFF (skips LLM). |
| — | `--emit-receipt` | `Flag` | `False` | Emit a signed W3C VC v2.0 GAP execution receipt (`eddsa-jcs-2022`) beside output. |
| — | `--receipt-key` | `Path` | `None` | Optional Ed25519 PKCS#8 PEM private key path for signing receipts. |
| — | `--json` | `Flag` | `False` | Emit pure JSON summary to stdout (suppresses progress bars). |

*For complete option validation rules, error exit codes, and JSON schemas, see [CLI Reference](docs/cli_reference.md).*

---

## Configuration Matrix

Configuration values are resolved with the following precedence:
$$\text{Environment Variables} > \text{.env File} > \text{In-Code Defaults}$$

### Core Configuration Parameters

| Environment Variable | Type | Default | Purpose / Notes |
| :--- | :---: | :---: | :--- |
| `LLM_BACKEND` | `str` | `"ollama"` | Active backend: `ollama`, `ollama-cloud`, `openrouter`, `openai`, `google`, `anthropic`. |
| `MODEL` | `str` | `"gemma4:12b"` | Default global model identifier. |
| `OLLAMA_URL` | `str` | `"http://ollama:11434"` | Base URL for Ollama daemon (**strictly `OLLAMA_URL`, not `OLLAMA_HOST`**). |
| `OLLAMA_TIMEOUT` | `float` | `1800.0` | Timeout in seconds for HTTP generation requests. |
| `TRANSLATION_TEMPERATURE`| `float` | `0.3` | Sampling temperature for translation inference. |
| `TRANSLATION_NUM_CTX` | `int` | `16384` | Context window size in tokens. |
| `MAX_OUTPUT_TOKENS` | `int` | `8192` | Maximum output completion tokens (decoupled from context window). |
| `TRANSLATION_MAX_RETRIES`| `int` | `3` | Maximum retry attempts on batch delimiter/tag failures. |
| `MAX_CONCURRENT_BATCHES` | `int` | `5` | Maximum concurrent async translation batches. |
| `MODEL_VISION` | `str` | `"gemma4:31b-cloud"` | Multimodal vision model for visual layout pipelines. |
| `VISION_LANE` | `str` | `"auto"` | Vision pipeline lane: `"auto"`, `"measure"`, `"regenerate"`. |
| `OUTPUT_DIR` | `str` | `"./output"` | Default directory for completed translations. |

### Tiered Model Routing Variables
Override models per language pair or domain by setting environment variables (evaluated top-to-bottom):
1. `MODEL_{SOURCE}_{TARGET}_{DOMAIN}` (e.g. `MODEL_JA_VI_LEGAL=gemma4:31b-legal`)
2. `MODEL_{SOURCE}_{TARGET}` (e.g. `MODEL_JA_VI=gemma4:e4b-ja-vi`)
3. `MODEL_{SOURCE}` (e.g. `MODEL_JA=gemma4:ja-generic`)
4. `MODEL_DOMAIN_{DOMAIN}` (e.g. `MODEL_DOMAIN_MEDICAL=med-gemma:v2`)
5. `MODEL` (Global default)

---

## Supported Formats, Languages & Domains

### Supported Formats (13 Types)
- **Office Documents**: `.docx`, `.xlsx`, `.pptx` (lossless OOXML zip rebuild)
- **Ebooks**: `.epub` (EPUB 2 & EPUB 3 lossless OCF rebuild preserving chapters, NCX/HTML5 TOC, inline tags, cover/media, `<ruby>` furigana stripping, and vertical→horizontal progression adaptation)
- **Plaintext & Data**: `.txt`, `.md` (Markdown tables preserved), `.csv`
- **Visual Documents**: `.pdf` (vector measure lane or plaintext fallback), `.png`, `.jpg`, `.jpeg`, `.webp`, `.tiff` (HTML regenerate lane)
- **Prompt & Skill Suite**: 41 modular Markdown prompt/skill files (`prompts/rules/formats/{ooxml,epub,plaintext}.md`, domain profiles, and 15 source/target language profiles)

### Supported Languages (15 Profiles)
`ar` (Arabic), `de` (German), `en` (English), `es` (Spanish), `fr` (French), `hi` (Hindi), `id` (Indonesian), `ja` (Japanese), `ko` (Korean), `pt` (Portuguese), `ru` (Russian), `th` (Thai), `vi` (Vietnamese), `zh` (Chinese Simplified), `zh-TW` (Chinese Traditional).

### Supported Domains (7 Profiles)
- `general`: Natural, fluent general audience translation.
- `it` / `it_software`: Software engineering terminology; preserves code keywords and configuration keys.
- `legal`: Authoritative legal phrasing and contract precision.
- `medical`: Strict clinical terminology and standardized Latin anatomical terms.
- `finance`: Standard financial/accounting terms; exact numerical and currency handling.
- `marketing`: Emotional resonance, cultural adaptation, and tagline preservation.

---

## Empirical Test Verification & Runbook

The test suite runs with **zero network dependencies** and executes in **5.15 seconds**:

```bash
# Run the test suite
pytest tests/ -rs
```

### Verified Empirical Status (`v2.1.0`)
- **1,058 passed** across 52 CLI test modules (100% pass rate with `[vision]` installed; plus **162 passed** opaque-box E2E tests in `../tests/e2e`)
- **0 failed** (`test_classify.py`, `test_verify.py`, and `test_vision.py` remain safely guarded via `pytest.importorskip` when optional `pymupdf` is omitted)

For complete developer onboarding and test inventory, see [Testing Runbook](docs/testing_runbook.md).

---

## Omni Server & Native GraphProtocol (Zero-MCP) Integration

InfiTrans integrates natively into **OmniUltraAgent** (`tool.toml`, `SKILL.md`, `dsh_plugin/`) and **GraphProtocol (GAP v2.0.1)** with **zero embedded MCP servers**:
- `omni_integration/tool.toml`: Declares `v2.4.0` tool schema, CLI argument mappings (including `--emit-receipt` / `--receipt-key`), and `require_nonzero: ["segments_count"]` integrity verification.
- `omni_integration/SKILL.md`: Autonomous agent discovery guide, `infitrans gap` command examples (`decide`, `a2a`, `stream`, `engine-status`, `query --persisted --columnar`), confidence scorer evaluation rules, and CAT tool round-trip runbooks.
- `infitrans gap`: Native `gap.ngc.v1` connector (`serve-connector` / `serve-ngc` over stdio JSON-RPC 2.0, HTTP/NDJSON/SSE on `:8091`, or hardened UDS), v2.0.1 config emitter (`emit-config` with `[engine]`), `engine-status`, Ed25519 `keygen`, offline W3C VC v2.0 verification (`verify-receipt`), `decide`, `a2a`, `stream`, and GraphQL client (`query` over HTTP or `unix://`). Optional external federation runs via [`../gap/`](../gap/README.md) or [`../file_translated_app/gateway/`](../file_translated_app/gateway/) (`embed-minimal` + `embed-ipc`).

*For complete details, see [Omni Integration](docs/omni_integration.md), [GAP Integration Guide](../docs/gap_integration.md), and [`../gap/README.md`](../gap/README.md).*

---

## License

MIT License. See repository root for details.
