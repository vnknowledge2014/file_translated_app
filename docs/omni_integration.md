# InfiTransCLI Omni Server Integration Specification

This document details the integration between `InfiTransCLI` and the **Omni Server** / **OmniUltraAgent** ecosystem. It covers the declarative tool schema (`tool.toml`), agent skill guidance (`SKILL.md`), runtime calling protocol, CAT tool exchange runbooks, and versioning analysis.

The integration files are located in:
```
InfiTransCLI/omni_integration/
├── tool.toml              # Declarative tool schema, arguments, output contract, capabilities
├── SKILL.md               # Agent instructions, heuristics, CAT runbook, and anti-patterns
├── harness2_substrate.py  # Google Harness² Propose-Probe-Compose prompt optimization substrate
├── spill.py               # Tool output spill guard for oversized payloads via SpillPointer
└── dsh_plugin/            # DeepSeek-Harness Cordis plugin integration
    ├── cordis.patch.yml
    └── index.ts
```

---

## 1. System Integration Architecture

InfiTrans operates strictly with **zero embedded MCP servers**:
1. **CLI & Skill Surface (`infitrans translate` / `SKILL.md` / `tool.toml` / `dsh_plugin`)**: Omni runtime executes `infitrans translate` as a managed subprocess with Click CLI flags (including `--emit-receipt` and `--receipt-key`) and parses structured `stdout` JSON (which also reports `receipt_path` and `receipt_id` when receipt emission is enabled).
2. **Native GraphProtocol NGC Connector (`infitrans gap`, Zero-MCP)**: For direct GraphProtocol orchestration, `infitrans gap serve-connector` exposes all 11 `gap.ngc.v1` RPC methods and 13 typed CLI operations over stdio JSON-RPC 2.0, HTTP (:8091), or hardened `0600` UDS. Supergraph federation runs externally with Strict Zero-MCP via the Rust `gap serve` or `infitrans-gateway` runtime (`../../gap/gap.cli.toml`).

```mermaid
sequenceDiagram
    autonumber
    participant Agent as Autonomous Agent (Omni)
    participant Runtime as Omni Tool Runtime
    participant InfiTrans as InfiTrans CLI Subprocess
    participant Engine as InfiTrans Translation Pipeline
    participant Disk as Local Filesystem

    Agent->>Runtime: call_tool("infitrans", {file, target, domain, ...})
    Runtime->>Runtime: Validate arguments against tool.toml [tool.args]
    Runtime->>InfiTrans: Execute: infitrans translate -f <path> -t <target> --json
    InfiTrans->>Engine: Run 4-phase translation pipeline
    Engine->>Disk: Write translated document and/or XLIFF
    Engine-->>InfiTrans: Return completion metadata & confidence stats
    InfiTrans->>Runtime: Emit JSON object on stdout (exit 0)
    Runtime->>Runtime: Validate [tool.output]: require_nonzero(["segments_count"])
    Runtime-->>Agent: Return structured result {status, output_path, confidence_stats, ...}
```

---

## 2. Declarative Tool Specification (`tool.toml`)

The `InfiTransCLI/omni_integration/tool.toml` file declares tool metadata, CLI argument mappings, output validation contracts, and runtime capabilities.

### 2.1. Tool Metadata (`[tool]`)

```toml
[tool]
name = "infitrans"
command = "infitrans translate"
description = "Translate documents (docx, xlsx, pptx, epub, md, txt, csv) plus PDF and images with the page layout preserved (OCR-free, via model vision), using local or cloud LLMs"
parse_output = "json"
timeout = 3600
version = "2.4.0"
```

- **`name`**: Unique identifier for agent tool registry.
- **`command`**: Executable command invoked by the runtime.
- **`parse_output`**: Instructs the runtime to parse `stdout` as JSON.
- **`timeout`**: Subprocess execution timeout in seconds (1 hour for large visual documents).
- **`version`**: Integration contract version (`2.4.0`).

### 2.2. Argument Schema (`[tool.args]`)

| Omni Argument | Type | Required | Default | CLI Flag Mapping | Description |
| :--- | :--- | :---: | :--- | :---: | :--- |
| `file` | `path` | **true** | — | `-f` | Path to the input document. |
| `target` | `string` | **true** | — | `-t` | Target language ISO 639-1 code. |
| `source` | `string` | false | `"auto"` | `-s` | Source language (auto-detected if omitted). |
| `domain` | `string` | false | `"auto"` | `--domain` | Domain profile selector (`auto`, `general`, `it`, `it_software`, `legal`, `medical`, `finance`, `marketing`). |
| `glossary` | `path` | false | — | `--glossary` | Path to CSV, TSV, XLSX, or JSON glossary file. |
| `output` | `path` | false | — | `-o` | Custom output directory path. |
| `incremental` | `flag` | false | `false` | `--incremental` | Reuse unchanged sections via `.i18n.yaml` section-hash sidecar. |
| `sidecar` | `path` | false | — | `--sidecar` | Explicit path to `.i18n.yaml` section-hash sidecar. |
| `spill` | `flag` | false | `false` | `--spill` | Spill oversized tool output fields (`_segments`, large dicts) to disk via SpillPointer. |
| `json` | `flag` | false | `true` | `--json` | Forces structured JSON output to stdout. |
| `export_xliff` | `flag` | false | `false` | `--export-xliff` | Also export bilingual XLIFF. |
| `xliff_version` | `string` | false | `"2.1"` | `--xliff-version` | XLIFF version format (`"1.2"` or `"2.1"`). |
| `no_translate` | `flag` | false | `false` | `--no-translate` | Export blank XLIFF only (skips LLM). |
| `import_xliff` | `path` | false | — | `--import-xliff` | Import reviewed XLIFF to reconstruct document (skips LLM). |
| `emit_receipt` | `flag` | false | `false` | `--emit-receipt` | Emit a signed W3C VC v2.0 GAP execution receipt beside the translated output. |
| `receipt_key` | `path` | false | — | `--receipt-key` | Optional Ed25519 PKCS#8 PEM private key path for GAP receipt signing. |

### 2.3. Output Contract (`[tool.output]`)

```toml
[tool.output]
format = "json"
success_field = "status"
success_value = "completed"
require_nonzero = ["segments_count"]
path_field = "output_path"
error_field = "error"
segments_field = "segments_count"
duration_field = "duration_seconds"
xliff_path_field = "xliff_path"
sidecar_path_field = "sidecar_path"
confidence_field = "confidence_stats"
receipt_path_field = "receipt_path"
receipt_id_field = "receipt_id"
```

#### The `require_nonzero` Integrity Guard
The tool specification declares `require_nonzero = ["segments_count"]`.
- **Rationale**: An input file might be valid and uncorrupted, but contain zero extractable text (e.g. an empty Word document or an unsupported internal object structure). In such cases, the CLI might report `status: "completed"` and create an empty file.
- **Enforcement**: Omni verifies that `segments_count > 0` before treating the translation task as successful. If `segments_count == 0`, the agent flags the result for remediation.

### 2.4. Declared Capabilities (`[tool.capabilities]`)

- **`file_types`** (13 Formats): `["docx", "xlsx", "pptx", "epub", "pdf", "png", "jpg", "jpeg", "webp", "tiff", "md", "txt", "csv"]`
- **`vision_types`** (6 Formats): `["pdf", "png", "jpg", "jpeg", "webp", "tiff"]` (requires `pip install 'infitrans[vision]'`)
- **`output_extension_differs`**: `["pdf", "png", "jpg", "jpeg", "webp", "tiff"]`
  - `.pdf` input can yield `.pdf` (with vision) or `.txt` (fallback without vision).
  - Raster images (`png`, `jpg`, `jpeg`, `webp`, `tiff`) always yield `.png`.
  - `.epub` (EPUB 2 & EPUB 3) always yields `.epub` with full OCF layout preserved (`extract_epub` → `reconstruct_epub` → `verify_epub`).
  - **Rule**: Calling agents must read `output_path` from the JSON payload rather than predicting the destination file path.
- **`languages`** (15 Profiles): `["ar", "de", "en", "es", "fr", "hi", "id", "ja", "ko", "pt", "ru", "th", "vi", "zh", "zh-TW"]`
- **`domains`** (8 Selectors): `["auto", "general", "it", "it_software", "legal", "medical", "finance", "marketing"]`

---

## 3. Agent Skill Specification (`SKILL.md`)

`SKILL.md` is loaded by autonomous agents to discover capabilities, evaluate translation quality, orchestrate CAT tool workflows, and avoid failure anti-patterns.

### 3.1. Frontmatter Metadata
```yaml
---
name: infitrans
version: 2.2.0
description: "Translates enterprise documents (docx, xlsx, pptx, epub, md, txt, csv, pdf, images) with layout preservation using local or cloud LLMs. Use when translating documents, EPUB ebooks, spreadsheets, slides, PDFs, or images, round-tripping bilingual XLIFF, verifying section-hash pairs, or optimizing prompt harnesses."
install_check: infitrans --version
install_hint: "pip install -e '~/Documents/InfiTrans/InfiTransCLI[vision]'"
tags: [translation, localization, document, epub, ooxml, pdf, vision, xliff, llm, infitrans]
---
```

### 3.2. Confidence Statistics Evaluation Heuristics
When `--json` is enabled, the CLI emits a `confidence_stats` summary object:
```json
"confidence_stats": {
  "total": 142,
  "high_count": 135,
  "medium_count": 5,
  "low_count": 2,
  "high_pct": 95.1,
  "avg_confidence": 0.94
}
```

#### Threshold Definitions
- **`high_count`** ($\text{score} \ge 0.85$): Highly reliable translation; no human intervention needed.
- **`medium_count`** ($0.60 \le \text{score} < 0.85$): Acceptable translation; stylistic review recommended for publication.
- **`low_count`** ($\text{score} < 0.60$): Questionable translation (source leak residue, length anomaly, or tag mismatch); flagged for human review.
- **`avg_confidence`**: Mean score across all document segments ($0.0 \dots 1.0$).

> **Autonomous Agent Action Rule**: If `low_count > 5` or `avg_confidence < 0.70`, the calling agent MUST recommend human review before committing the translation to production repositories or publication pipelines.

### 3.3. Round-Trip CAT Tool Integration Runbook
Omni agents can orchestrate computer-assisted translation (CAT) workflows between machine translation and human linguists:

```
[Original DOCX/XLSX/PPTX/EPUB/TXT/MD/CSV]
       │
       ▼ (Step 1: --no-translate --export-xliff)
[Bilingual XLIFF File (.xlf)]
       │
       ▼ (Step 2: Human review in Trados / memoQ / OmegaT)
[Reviewed XLIFF File (.xlf)]
       │
       ▼ (Step 3: --import-xliff)
[Translated Document / EPUB with Zero Loss]
```

1. **Step 1: Extract Blank XLIFF (Bypasses LLM)**
   ```bash
   infitrans translate -f manual.docx -t vi --no-translate --export-xliff --xliff-version 2.1 --json
   ```
   *Result*: Produces `output/manual_vi.xlf` with source segments and empty target elements in 0.05 seconds.
2. **Step 2: Linguist Edits in CAT Software**
   Linguists review and edit translations in standard CAT software (Trados, memoQ, OmegaT) with full tag protection.
3. **Step 3: Document Reconstruction (Bypasses LLM)**
   ```bash
   infitrans translate -f manual.docx -t vi --import-xliff output/manual_vi.xlf --json
   ```
   *Result*: InfiTrans reconstitutes the original Word package, formatting runs, and styles using the approved translations from the reviewed XLIFF file.

### 3.4. Mandatory Agent Anti-Patterns

| Anti-Pattern | Correct Pattern | Reason / Hazard |
| :--- | :--- | :--- |
| ❌ Passing directories to `-f` / `--file` | Pass individual file paths | InfiTrans operates as a single-document processor; directory walking must be handled by the caller. |
| ❌ Using for real-time text streaming | Use batch document translation | InfiTrans initializes full document extractors and reconstructors. |
| ❌ Omitting `-t` / `--target` | Always supply target language code | Target language is strictly required by Click and the translation engine. |
| ❌ Combining `--no-translate` and `--import-xliff` | Use sequentially | `--no-translate` exports empty XLIFF; `--import-xliff` reads reviewed XLIFF. They are mutually exclusive. |
| ❌ Predicting output extension from input | Read `output_path` from JSON | `.pdf` can yield `.pdf` or `.txt`; raster images (`.png`, `.jpg`, `.webp`) always yield `.png`. |
| ❌ Trusting `status: "completed"` alone | Verify `segments_count > 0` | Empty documents can yield zero segments with status `completed`. |
| ❌ Skipping language parameter on known text | Pass `-s <code >` explicitly | Passing `-s ja` avoids whole-document auto-detection overhead and eliminates kanji/hanzi ambiguities. |

---

## 4. Unified `v2.2.0` Versioning Alignment

| Artifact | Version | Classification | Rationale |
| :--- | :---: | :--- | :--- |
| `infitrans/__init__.py` | `2.2.0` | Package Semantic Version | Unified PEP 621 package release version (`infitrans --version`). |
| `InfiTransCLI/pyproject.toml` | `2.2.0` | Distribution Version | Unified package build & editable install version. |
| `omni_integration/tool.toml` | `2.4.0` | Tool Integration Schema | Capability & GAP v2.0.1 (`[tool.gap]`, M21 Adaptive Engine) integration contract upgrade (`2.0.0` vision → `2.1.0` EPUB → `2.4.0` GAP v2.0.1). |
| `omni_integration/SKILL.md` | `2.4.0` | Agent Protocol Specification | Version matching `tool.toml`, `harness2_substrate.py`, and GAP v2.0.1 CLI commands (`decide`, `a2a`, `stream`, `serve-connector`, `engine-status`). |

### Technical Cause for Version Bumps (`2.0.0` → `2.1.0`)
In initial releases of InfiTrans, PDF files were extracted to plaintext and translated strictly into `.txt` files. With the introduction of the **Dual-Lane Vision Pipeline** (`2.0.0`), PDF documents translate into **layout-preserving `.pdf` documents** (when `[vision]` is installed) and images yield `.png` documents. Version **`2.1.0`** adds full **EPUB 2 & EPUB 3 (`.epub`)** OCF ebook translation (`extract_epub`, `reconstruct_epub`, `verify_epub`, XLIFF round-trip, and `INFITRANS_SURFACE.always_on` registration of `rules/formats/epub.md` across 13 supported formats).

This represents a **breaking contract change** for autonomous agent swarms: agents that previously constructed output filenames by replacing `.pdf` with `.txt` would fail to locate the generated `.pdf` file. Bumping the tool integration version to `2.0.0` alerts calling agents that `output_path` must be parsed dynamically from the execution JSON payload.

---

## 5. Runtime Calling Protocol & Execution

When the Omni server executes InfiTrans:

1. **Invocation**:
   ```bash
   infitrans translate -f /abs/path/input.docx -t vi --domain it --json
   ```
2. **Standard Output**: Guaranteed to be pure JSON:
   ```json
   {
     "status": "completed",
     "output_path": "/abs/path/output/input_vi.docx",
     "segments_count": 48,
     "duration_seconds": 4.21,
     "error": null,
     "xliff_path": null,
     "confidence_stats": {
       "total": 48,
       "high_count": 48,
       "medium_count": 0,
       "low_count": 0,
       "high_pct": 100.0,
       "avg_confidence": 0.98
     }
   }
   ```
3. **Standard Error**: Contains runtime diagnostic logs clamped to `WARNING` or `ERROR` levels in JSON mode.
4. **Timeout Handling**: The Omni runtime enforces a `3600` second (1 hour) timeout. If local Ollama inference stalls, the process is terminated and returns exit code 1.

---

## 6. Native GraphProtocol (`gap.ngc.v1`) Integration for Autonomous Agents

Instead of embedding any MCP server, `InfiTransCLI` exposes `infitrans gap` (backed by `infitrans/gap_cli_connector.py`) so GAP-aware runtimes and `gap serve` gateways can orchestrate translations natively:

- **Direct CLI Gateway Config (`../../gap/gap.cli.toml`)**: Start `infitrans gap serve-ngc --transport http --host 127.0.0.1 --port 8091` and run `gap serve --config ../../gap/gap.cli.toml`.
- **Verifiable Translation Proofs**: Pass `emit_receipt = true` via Omni `tool.toml` / `dsh_plugin` (or `--emit-receipt` on CLI) to produce `<output_stem>.receipt.vc.json` (`eddsa-jcs-2022`), then validate with `infitrans gap verify-receipt` or Rust `gap receipt verify`.
- **Reference Documentation**: See [`../../docs/gap_integration.md`](../../docs/gap_integration.md) and [`cli_reference.md`](cli_reference.md).
