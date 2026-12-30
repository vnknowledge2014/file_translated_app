# InfiTransCLI Command Reference

This document provides an exhaustive, authoritative reference for the `infitrans` Click command-line interface.

The CLI entrypoint is defined in `pyproject.toml` as `infitrans = "infitrans.cli:main"`.

```
infitrans [--version] [--help]
├── translate [OPTIONS]
├── verify-pair [OPTIONS]
├── optimize-prompts [OPTIONS]
├── gap
│   ├── serve-ngc [OPTIONS]
│   ├── describe [--json | --sdl]
│   ├── emit-config [OPTIONS]
│   ├── verify-receipt RECEIPT_FILE --pubkey KEY [OPTIONS]
│   ├── keygen [OPTIONS]
│   └── query --query GQL [OPTIONS]
├── languages [--json]
├── domains [--json]
└── config
    ├── show [--json]
    └── set KEY VALUE
```

---

## 1. Global Command & Flags

### Root Command: `infitrans`
- **Implementation**: `@click.group()` in `infitrans/cli.py:165`
- **Help Description**:
  ```text
  infitrans — High-performance document translation CLI.
  Translate documents (docx, xlsx, pptx, epub, pdf, md, txt, csv) using local Ollama or cloud LLMs.
  ```

| Flag | Type | Default | Description | Exit Code |
| :--- | :--- | :--- | :--- | :--- |
| `--version` | Flag | — | Show the version and exit (`infitrans, version 2.2.0`). | 0 |
| `--help` | Flag | — | Show command usage and list subcommands. | 0 |

---

## 2. Command: `infitrans translate`

- **Implementation**: `@cli.command()` in `infitrans/cli.py:179`
- **Help Description**: `Translate a document file.`
- **Exit Codes**:
  - `0`: Translation succeeded.
  - `1`: Translation failed (unsupported file format, glossary parse error, pipeline runtime error).
  - `2`: Click option validation error (missing required parameter, file does not exist, invalid choice).
  - `130`: Interrupted by user (`Ctrl+C` / `SIGINT`).

### 2.1. Complete Options Matrix

| Short | Long Flag | Parameter Dest | Type / Constraint | Required | Default | Description & Runtime Validation |
| :---: | :--- | :--- | :--- | :---: | :--- | :--- |
| `-f` | `--file` | `file_path` | `click.Path(exists=True)` | **Yes** | — | Path to input document. Validated by Click for existence. Extension must match one of 13 supported types: `docx`, `xlsx`, `pptx`, `epub`, `pdf`, `png`, `jpg`, `jpeg`, `webp`, `tiff`, `md`, `txt`, `csv`. |
| `-t` | `--target` | `target_lang` | `str` (TEXT) | **Yes** | — | Target language ISO 639-1 code (e.g. `en`, `vi`, `ja`). Used in prompt generation and output filename formatting (`{name}_{target}.{ext}`). |
| `-s` | `--source` | `source_lang` | `str` (TEXT) | No | `"auto"` | Source language ISO 639-1 code or `"auto"`. When `"auto"`, the pipeline scans up to 10,000 characters across the full document to disambiguate CJK languages. |
| — | `--domain` | `domain` | `str` (TEXT) | No | `"general"` | Translation domain profile: `auto`, `general`, `it`, `legal`, `medical`, `finance`, `marketing`. Injects domain prompt rules and terminology whitelists. |
| `-o` | `--output` | `output_dir` | `click.Path()` | No | `./output` | Destination directory. Created automatically via `os.makedirs(output_dir, exist_ok=True)` if it does not exist. |
| — | `--export-xliff` | `export_xliff` | `bool` (flag) | No | `False` | Also export bilingual XLIFF (`.xlf`) file alongside translated document. |
| — | `--xliff-version` | `xliff_version` | `click.Choice(["1.2", "2.1"])` | No | `"2.1"` | XLIFF version format. Governs XML namespaces and inline tag mapping (`<bpt>/<ept>` vs `<pc>`). Default aligned to OASIS 2.1 standard. |
| — | `--no-translate` | `no_translate` | `bool` (flag) | No | `False` | Export blank XLIFF only (skips LLM translation). Useful for professional CAT tool workflows. |
| — | `--import-xliff` | `import_xliff` | `click.Path(exists=True)` | No | `None` | Reconstruct original document using translated segments imported from a reviewed XLIFF file (skips LLM). |
| — | `--glossary` | `glossary` | `click.Path(exists=True)` | No | `None` | Custom glossary file. Must be CSV (`.csv`), TSV (`.tsv`), Excel (`.xlsx`), or JSON (`.json`). |
| — | `--incremental` | `incremental` | `bool` (flag) | No | `False` | Incremental Markdown/text translation using `.i18n.yaml` section-hash sidecar. Reuses existing section translations for unchanged source hashes. |
| — | `--sidecar` | `sidecar_path` | `click.Path()` | No | `None` | Explicit path for the `.i18n.yaml` section-hash sidecar file (default: `<target_stem>.i18n.yaml`). |
| — | `--emit-receipt` | `emit_receipt` | `bool` (flag) | No | `False` | Emit a signed W3C VC v2.0 (`eddsa-jcs-2022`) GAP execution receipt (`receipt_path`, `receipt_id`, `receipt_pubkey_path` added to JSON result). |
| — | `--receipt-key` | `receipt_key_path` | `click.Path()` | No | `None` | Optional Ed25519 PKCS#8 PEM private key path for signing receipts (falls back to `GAP_SIGNING_KEY_PATH` or `~/.infitrans/gap-signing-key.pem`). |
| — | `--spill` | `spill` | `bool` (flag) | No | `False` | Spill oversized tool output fields (`_segments`, large dicts) to disk via SpillPointer. |
| — | `--json` | `json_output` | `bool` (flag) | No | `False` | Output structured JSON to stdout. Disables Rich progress bars; configures logging to stderr at `WARNING`. |

### 2.2. Stream Separation Architecture

| Stream | Interactive Mode (Default) | Machine Mode (`--json`) |
| :--- | :--- | :--- |
| **stdout** | *Empty* (or final output path string) | **Single JSON object** containing execution summary |
| **stderr** | Rich header panel, animated progress bar, status spinner, green completion banner, INFO log messages | Suppressed progress bars; WARNING/ERROR logs only |

### 2.3. JSON Output Schemas

#### 1. Success Schema (`status: "completed"`)
```json
{
  "status": "completed",
  "output_path": "/path/to/output/document_vi.docx",
  "segments_count": 142,
  "duration_seconds": 12.4,
  "error": null,
  "xliff_path": "/path/to/output/document_vi.xlf",
  "confidence_stats": {
    "total": 142,
    "high_count": 135,
    "medium_count": 5,
    "low_count": 2,
    "high_pct": 95.1,
    "avg_confidence": 0.94
  }
}
```

#### 2. Blank XLIFF Export Schema (`--no-translate --export-xliff`)
```json
{
  "status": "completed",
  "output_path": null,
  "xliff_path": "/path/to/output/document_vi.xlf",
  "segments_count": 142,
  "duration_seconds": 0.05,
  "error": null
}
```

#### 3. Failure Schema (`status: "failed"`)
```json
{
  "status": "failed",
  "error": "Unsupported file type: manual.xyz",
  "output_path": null,
  "segments_count": 0,
  "duration_seconds": 0.01
}
```

### 2.4. Practical Usage Examples

```bash
# 1. Basic DOCX or EPUB 2/3 translation
infitrans translate -f manual.docx -t en
infitrans translate -f novel.epub -s ja -t vi --json

# 2. PDF translation preserving visual layout (requires [vision] extra)
infitrans translate -f architecture.pdf -s ja -t vi

# 3. IT domain translation with custom terminology glossary
infitrans translate -f spec.xlsx -s ja -t vi --domain it --glossary glossary.csv

# 4. JSON output for machine scripting and automation
infitrans translate -f slide.pptx -t en --json

# 5. Export blank bilingual XLIFF for professional CAT tool translation
infitrans translate -f agreement.docx -t vi --no-translate --export-xliff --xliff-version 2.1

# 6. Reconstruct document from reviewed XLIFF file (bypasses LLM)
infitrans translate -f agreement.docx -t vi --import-xliff output/agreement_vi.xlf
```

---

## 3. Command: `infitrans languages`

- **Implementation**: `@cli.command()` in `infitrans/cli.py:342`
- **Help Description**: `List all supported languages.`
- **Options**:
  - `--json`: `bool` (flag, default `False`) — Emit output as a JSON array.

### 3.1. Human Terminal Output
Displays a formatted Rich table with columns: `Code` (width 8, bold cyan), `Name` (width 20), `Native Name` (width 20).

### 3.2. JSON Output Schema & Supported Languages (15 Profiles)
```json
[
  {"code": "ar", "name": "Arabic", "native": "العربية"},
  {"code": "de", "name": "German", "native": "Deutsch"},
  {"code": "en", "name": "English", "native": "English"},
  {"code": "es", "name": "Spanish", "native": "Español"},
  {"code": "fr", "name": "French", "native": "Français"},
  {"code": "hi", "name": "Hindi", "native": "हिन्दी"},
  {"code": "id", "name": "Indonesian", "native": "Bahasa Indonesia"},
  {"code": "ja", "name": "Japanese", "native": "日本語"},
  {"code": "ko", "name": "Korean", "native": "한국어"},
  {"code": "pt", "name": "Portuguese", "native": "Português"},
  {"code": "ru", "name": "Russian", "native": "Русский"},
  {"code": "th", "name": "Thai", "native": "ภาษาไทย"},
  {"code": "vi", "name": "Vietnamese", "native": "Tiếng Việt"},
  {"code": "zh", "name": "Chinese (Simplified)", "native": "简体中文"},
  {"code": "zh-TW", "name": "Chinese (Traditional)", "native": "繁體中文"}
]
```

---

## 4. Command: `infitrans domains`

- **Implementation**: `@cli.command()` in `infitrans/cli.py:368`
- **Help Description**: `List all supported translation domains.`
- **Options**:
  - `--json`: `bool` (flag, default `False`) — Emit output as a JSON array.

### 4.1. Human Terminal Output
Displays a formatted Rich table with columns: `Code` (width 14, bold cyan), `Name` (width 18), `Style` (width 50, truncated if length > 60 chars).

### 4.2. JSON Output Schema & Domain Profiles
```json
[
  {
    "code": "finance",
    "name": "Finance & Business",
    "style": "- Use standard financial and accounting terminology\n- Ensure precise translation of numbers, currencies, and percentages\n- Maintain a professional, business-oriented tone"
  },
  {
    "code": "general",
    "name": "General",
    "style": "- Translate naturally and fluently\n- Use common vocabulary suitable for a general audience\n- Avoid overly complex terminology unless present in the source"
  },
  {
    "code": "it",
    "name": "IT & Software",
    "style": "- Use precise software engineering terminology\n- NEVER translate variable names, code snippets, or configuration keys\n- Keep technical abbreviations and system architecture terms in English"
  },
  {
    "code": "legal",
    "name": "Legal",
    "style": "- Maintain formal, authoritative legal phrasing\n- Preserve complex, long sentence structures if necessary for legal precision\n- Translate all terminology to proper legal equivalents in the target language"
  },
  {
    "code": "marketing",
    "name": "Marketing",
    "style": "- Prioritize tone, emotional impact, and natural flow over strict literal translation\n- Adapt cultural references so they resonate with the target audience\n- Keep brand names and taglines as-is unless specific translation instructions exist"
  },
  {
    "code": "medical",
    "name": "Medical & Healthcare",
    "style": "- Use strict, precise medical terminology\n- Do not creatively rephrase clinical findings or diagnoses\n- Preserve standardized Latin/English anatomical acronyms where appropriate"
  }
]
```

> **Discrepancy Note**: In `domains.py`, `SUPPORTED_DOMAINS` defines 6 domains. Omni server configurations (`tool.toml` and `SKILL.md`) list 7 domains including `it_software`. A dedicated prompt file exists at `infitrans/prompts/skills/domains/it_software.md`. When `it_software` is passed to the CLI, `domains.py:get_domain()` falls back to `general` metadata, but `PromptRouter` loads `it_software.md` successfully.

---

## 5. Command Group: `infitrans config`

- **Implementation**: `@cli.group()` in `infitrans/cli.py:457`
- **Help Description**: `View or modify configuration settings.`

### 5.1. Subcommand: `infitrans config show`
- **Implementation**: `@config.command("show")` in `infitrans/cli.py:466`
- **Help Description**: `Show current configuration.`
- **Options**:
  - `--json`: `bool` (flag, default `False`) — Emit output as a JSON object.
- **Security Credential Masking**:
  All API keys (`OLLAMA_API_KEY`, `OPENROUTER_API_KEY`, `OPENAI_API_KEY`, `GOOGLE_API_KEY`, `ANTHROPIC_API_KEY`) are deliberately omitted from `config show`, and `GAP_GATEWAY_TOKEN` is masked as `"***"` when set, to prevent accidental credential leakage in terminal recordings or logs.
- **Displayed Settings (33 Total — 22 Core + 11 GAP)**:
  - *Core (22)*: `LLM_BACKEND`, `MODEL`, `OLLAMA_URL`, `OLLAMA_TIMEOUT`, `OLLAMA_THINK`, `SOURCE_LANG`, `TARGET_LANG`, `DEFAULT_DOMAIN`, `TRANSLATION_TEMPERATURE`, `TRANSLATION_NUM_CTX`, `TRANSLATION_MAX_RETRIES`, `MAX_CONCURRENT_BATCHES`, `TOP_K`, `TOP_P`, `REPETITION_PENALTY`, `MAX_INLINE_TAGS`, `MAX_SEGMENT_CHARS`, `BATCH_MAX_CHARS`, `BATCH_MAX_SEGMENTS`, `TEMP_DIR`, `OUTPUT_DIR`, `MAX_FILE_SIZE`.
  - *GAP v2.0.1 (11+)*: `GAP_ENABLED`, `GAP_GATEWAY_URL`, `GAP_GATEWAY_TOKEN` (masked), `GAP_CONNECTOR_ID`, `GAP_MAX_IN_FLIGHT`, `GAP_MAX_HOPS`, `GAP_RECEIPT_ENABLED`, `GAP_SIGNING_KEY_PATH`, `GAP_RECEIPT_ISSUER`, `GAP_RECEIPT_KEY_ID`, `GAP_SPOTLIGHT_UNTRUSTED` (plus optional `GAP_ENGINE_*`, `GAP_RESPONSE_CACHE_ENABLED`, `GAP_CLUSTER_REPLICAS`, `GAP_LOCAL_IPC_SOCKET`).

### 5.2. Subcommand: `infitrans config set KEY VALUE`
- **Implementation**: `@config.command("set")` in `infitrans/cli.py:522`
- **Help Description**: `Set a configuration value in the .env file.`
- **Arguments**:
  - `KEY`: `str` (required)
  - `VALUE`: `str` (required)
- **Resolution & Update Algorithm**:
  1. Checks `INFITRANS_ENV_PATH` first if set; otherwise checks `./.env` in the current working directory.
  2. Searches upward from the `InfiTransCLI` package root up to 5 levels to locate an existing `.env` file.
  3. If not found, defaults to `<InfiTransCLI>/.env`.
  4. Validates `KEY` against known `Settings` attributes, parses `.env` line by line, and updates `KEY=VALUE\n` in-place (or appends it if absent).
  5. Writes the file in UTF-8 and prints confirmation to stderr: `✓ Set KEY=VALUE in /path/to/.env`.

---

## 6. Command: `infitrans verify-pair`

- **Implementation**: `@cli.command("verify-pair")` in `infitrans/cli.py:496`
- **Help Description**: `Verify structural alignment and per-section SHA-256 hashes (.i18n.yaml).`
- **Exit Codes**:
  - `0`: Verification passed (all section hashes match sidecar) or sidecar written successfully (`--write`).
  - `1`: Verification failed (structure mismatch, modified section hashes, or drifted target content) or file read error.

### 6.1. Options Matrix

| Short | Long Flag | Parameter Dest | Type / Constraint | Required | Default | Description & Runtime Validation |
| :---: | :--- | :--- | :--- | :---: | :--- | :--- |
| `-s` | `--source` | `source_path` | `click.Path(exists=True)` | **Yes** | — | Path to the source Markdown/text document. Must exist on disk. |
| `-t` | `--target` | `target_path` | `click.Path(exists=True)` | **Yes** | — | Path to the translated Markdown/text document. Must exist on disk. |
| — | `--sidecar` | `sidecar_path` | `click.Path()` | No | `None` | Path to `.i18n.yaml` sidecar file. Defaults to `<target_stem>.i18n.yaml` in the target directory if omitted. |
| — | `--write` | `write` | `bool` (flag) | No | `False` | Computes structural section hashes and writes/updates the `.i18n.yaml` sidecar with current confirmed state. |
| — | `--json` | `json_output` | `bool` (flag) | No | `False` | Output structured JSON to stdout. Disables Rich terminal formatting. |

### 6.2. JSON Output Schemas

#### Verification Output Schema (`infitrans verify-pair -s README.md -t README_vi.md --json`)
```json
{
  "passed": true,
  "source_signature": "h1:1,h2:4,p:12,code:3",
  "target_signature": "h1:1,h2:4,p:12,code:3",
  "unchanged_indices": [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19],
  "modified_indices": [],
  "target_drifted_indices": [],
  "details": [
    "All 20 section(s) match sidecar hashes exactly."
  ],
  "sidecar_path": "/path/to/README_vi.i18n.yaml"
}
```

#### Sidecar Write Schema (`infitrans verify-pair -s README.md -t README_vi.md --write --json`)
```json
{
  "passed": true,
  "action": "written",
  "sidecar_path": "/path/to/README_vi.i18n.yaml",
  "sections_count": 20,
  "structure_signature": "h1:1,h2:4,p:12,code:3"
}
```

### 6.3. Practical Usage Examples

```bash
# 1. Verify alignment between English original and Vietnamese translation in CI
infitrans verify-pair -s README.md -t output/README_vi.md

# 2. Record/update confirmed section hashes into sidecar file
infitrans verify-pair -s docs/spec.md -t output/spec_ja.md --write

# 3. Explicit sidecar path with machine-readable JSON evaluation
infitrans verify-pair -s manual.md -t manual_de.md --sidecar .sidecars/manual_de.i18n.yaml --json
```

---

## 7. Command: `infitrans optimize-prompts`

- **Implementation**: `@cli.command("optimize-prompts")` in `infitrans/cli.py:577`
- **Help Description**: `Validate and optimize prompt/skill harnesses using Google Harness² Substrate.`
- **Exit Codes**:
  - `0`: Prompt evaluation and optimization succeeded.
  - `1`: Harness preflight check failed or optimization error occurred.

### 7.1. Options Matrix

| Short | Long Flag | Parameter Dest | Type / Constraint | Required | Default | Description & Runtime Validation |
| :---: | :--- | :--- | :--- | :---: | :--- | :--- |
| — | `--domain` | `domain` | `str` (TEXT) | No | `"general"` | Translation domain skill harness to inspect and optimize (e.g. `it_software`, `legal`, `medical`). |
| — | `--work-dir` | `work_dir` | `click.Path()` | No | `None` | Directory for isolated Harness² probe runs. If omitted, a secure temporary directory is created and cleaned up. |
| — | `--json` | `json_output` | `bool` (flag) | No | `False` | Output structured JSON report to stdout. |

### 7.2. JSON Output Schema

```json
{
  "status": "completed",
  "domain": "it_software",
  "baseline_score": 0.80,
  "winning_score": 0.98,
  "winner_id": "probe_candidate_02",
  "proposals_evaluated": 2,
  "audit_trail": [
    "Evaluated probe_candidate_01: 0.88",
    "Evaluated probe_candidate_02: 0.98"
  ]
}
```

### 7.3. Practical Usage Examples

```bash
# 1. Validate and optimize IT domain prompts using Harness²
infitrans optimize-prompts --domain it_software

# 2. Output structured JSON report for automated agent workflows
infitrans optimize-prompts --domain legal --json

# 3. Specify explicit working directory for audit inspection
infitrans optimize-prompts --domain finance --work-dir ./tmp/harness_audit
```

---

## 7A. Command Group: `infitrans gap` (Native GraphProtocol GAP v2.0.1, Zero-MCP)

- **Implementation**: `@cli.group()` in `infitrans/cli.py` backed by `infitrans/gap_cli_connector.py`
- **Zero-MCP Design**: Implements native `gap.ngc.v1` JSON-RPC 2.0 (stdio) and HTTP/1.1 + NDJSON + SSE, System-1 `decide`, A2A v1.0, and GraphQL SSE clients directly in Python without embedding any MCP server (`/mcp*` returns `404` on the Rust gateway and Caddy edge).

### 7A.1. Subcommand Reference

| Subcommand | Options / Arguments | Description |
|---|---|---|
| `infitrans gap serve-connector` (`serve-ngc` alias) | `--transport [stdio\|http\|uds]` (default `stdio`), `--host` (default `127.0.0.1`), `--port` (default `8091`), `--auth-token-env` | Serves all 11 NGC RPC methods and 13 CLI operations over stdio JSON-RPC 2.0, `POST /gap/ngc/v1/<Method>`, or `0600` UDS. Respects `GAP_ENABLED`. |
| `infitrans gap describe` | `--json`, `--sdl` | Prints deterministic `Describe` catalog (13 operations + BLAKE3 `specHash` + `gapVersion`) or raw GraphQL SDL (`CLI_SCHEMA_SDL`). |
| `infitrans gap emit-config` | `--mode [cli\|web\|hybrid]` (default `cli`), `--out` (default `gap.toml`), `--policy-out` (default `policy.cedar`), `--gateway-url`, `--json` | Generates GAP v2.0.1 `gap.toml` (`[engine]`, `[transport_modes.*]`, `[gateway.response_cache]`, `[limits.cluster_quota]`) and 20-rule Cedar `policy.cedar` compatible with Rust `gap config check`. |
| `infitrans gap verify-receipt` | `RECEIPT_FILE` (required), `--pubkey` (required SPKI PEM / OKP JWK path or inline string), `--expected-spec-hash`, `--expected-policy-version`, `--json` | Offline verification of W3C VC v2.0 `eddsa-jcs-2022` GAP execution receipts with fail-closed `REC-011` PQC inspection (exits `1` on invalid signature/structure). |
| `infitrans gap keygen` | `--out-priv` (default `gap-signing-key.pem`, mode `0600`), `--out-pub` (default `gap-signing-key.pub.pem`), `--jwk`, `--kid`, `--json` | Generates an Ed25519 signing keypair (PKCS#8 private PEM, SPKI public PEM, optional `.jwk.json`). |
| `infitrans gap query` | `--gateway` / `--endpoint` (or `GAP_GATEWAY_URL`), `--query` (required), `--variables` (JSON object), `--operation-name`, `--persisted`, `--columnar`, `--token-env` (or `GAP_GATEWAY_TOKEN`), `--receipt` (`X-GAP-Receipt: true`), `--json` | Executes native GraphQL queries/mutations directly against a running GAP Gateway via `GapGatewayClient` (with APQ `--persisted` & `@format(as: COLUMNAR)` decoding). |
| `infitrans gap decide` | `--question`, `--kind [choice\|score\|noul]`, `--choices`, `--context`, `--key`, `--gateway`, `--token-env`, `--json` | Executes zero-token System-1 decision evaluation (`outputTokens == 0`) against `Query.gap.decide` or local `system1_engine`. |
| `infitrans gap a2a` | `card\|send\|get\|list\|cancel` (`--text`, `--gapql`, `--variables`, `--task-id`, `--context-id`, `--page-size`) | Interacts with A2A v1.0 `/.well-known/agent-card.json`, `POST /a2a`, and `/tasks*` endpoints. |
| `infitrans gap stream` | `--query`, `--variables`, `--max-events` (`>= 0`), `--gateway`, `--token-env`, `--json` | Subscribes to `POST /graphql/stream` SSE events using Bearer header auth. |

### 7A.2. Usage Examples

```bash
# Serve CLI NGC connector over HTTP for ../gap/gap.cli.toml
infitrans gap serve-ngc --transport http --host 127.0.0.1 --port 8091

# Generate Ed25519 keys, translate with receipt, verify offline
infitrans gap keygen --out-priv gap-signing-key.pem --out-pub gap-signing-key.pub.pem --jwk
infitrans translate -f spec.docx -t vi --emit-receipt --receipt-key gap-signing-key.pem --json
infitrans gap verify-receipt output/spec_vi.receipt.vc.json --pubkey gap-signing-key.pub.pem --json
```

---

## 8. Complete Environment Variable Configuration Matrix

Configuration values are resolved with the following precedence:
$$\text{OS Environment Variables} > \text{.env File} > \text{In-Code Defaults}$$

### Core Application Settings (`infitrans/config.py`)

| # | Environment Variable | Type | Default Value | Description |
|---|----------------------|------|---------------|-------------|
| 1 | `OLLAMA_URL` | `str` | `"http://ollama:11434"` | Base URL for local Ollama daemon (**strictly `OLLAMA_URL`, not `OLLAMA_HOST`**). |
| 2 | `OLLAMA_TIMEOUT` | `float` | `1800.0` | HTTP request timeout in seconds (30 minutes). |
| 3 | `LLM_BACKEND` | `str` | `"ollama"` | Backend client: `ollama`, `ollama-cloud`, `openrouter`, `openai`, `google`, `anthropic`. |
| 4 | `OLLAMA_API_KEY` | `str` | `""` | Bearer token for protected Ollama instances. |
| 5 | `OPENROUTER_API_KEY` | `str` | `""` | API key for OpenRouter (`https://openrouter.ai/api/v1`). |
| 6 | `OPENAI_API_KEY` | `str` | `""` | API key for OpenAI (`https://api.openai.com/v1`). |
| 7 | `GOOGLE_API_KEY` | `str` | `""` | API key for Google Gemini OpenAI-compatible endpoint. |
| 8 | `ANTHROPIC_API_KEY` | `str` | `""` | API key for Anthropic Claude (`x-api-key` header). |
| 9 | `SOURCE_LANG` | `str` | `"auto"` | Default source language code. |
| 10 | `TARGET_LANG` | `str` | `"en"` | Default target language code. |
| 11 | `DEFAULT_DOMAIN` | `str` | `"general"` | Default translation domain profile. |
| 12 | `MODEL` | `str` | `"gemma4:12b"` | Default global model identifier. |
| 13 | `OLLAMA_THINK` | `bool` | `True` | Enable thinking/reasoning mode for supported models. |
| 14 | `TRANSLATION_TEMPERATURE` | `float` | `0.3` | LLM sampling temperature. |
| 15 | `TRANSLATION_NUM_CTX` | `int` | `16384` | Context window size in tokens. |
| 16 | `TRANSLATION_MAX_RETRIES` | `int` | `3` | Maximum retry attempts for batch tag/delimiter recovery. |
| 17 | `MAX_OUTPUT_TOKENS` | `int` | `8192` | Maximum output tokens per generation (decoupled from context window). |
| 18 | `MAX_CONCURRENT_BATCHES` | `int` | `5` | Semaphore limit for concurrent async translation tasks. |
| 19 | `TOP_K` | `int` | `20` | Top-K sampling parameter. |
| 20 | `TOP_P` | `float` | `0.7` | Top-P (nucleus) sampling parameter. |
| 21 | `REPETITION_PENALTY` | `float` | `1.05` | Repetition penalty factor. |
| 22 | `MODEL_VISION` | `str` | `"gemma4:31b-cloud"` | Multimodal vision model for layout inspection and OCR-free reading. |
| 23 | `VISION_DPI` | `int` | `200` | Rendering resolution in DPI for rasterizing document pages. |
| 24 | `VISION_FONT_PATH` | `str` | `""` | Path to custom TTF/OTF font file for target scripts. |
| 25 | `VISION_LANE` | `str` | `"auto"` | Vision lane selector: `"auto"`, `"measure"`, `"regenerate"`. |
| 26 | `REGENERATE_BROWSER` | `str` | `""` | Path to headless Chromium binary. Auto-detected if empty. |
| 27 | `MAX_INLINE_TAGS` | `int` | `8` | Maximum inline tags allowed before segment splitting. |
| 28 | `MAX_SEGMENT_CHARS` | `int` | `500` | Maximum character length of a segment before sentence chunking. |
| 29 | `BATCH_MAX_CHARS` | `int` | `3000` | Maximum combined characters in a single translation batch. |
| 30 | `BATCH_MAX_SEGMENTS` | `int` | `12` | Maximum segment count in a single translation batch. |
| 31 | `TEMP_DIR` | `str` | `"./temp"` | Temporary scratch directory for unzipping and rendering. |
| 32 | `OUTPUT_DIR` | `str` | `"./output"` | Default output directory for completed translations. |
| 33 | `MAX_FILE_SIZE` | `int` | `52428800` | Maximum allowed input document file size (50 MB in bytes). |

### Native GraphProtocol (GAP v2.0.1) Settings (`infitrans/config.py`)

| # | Environment Variable | Type | Default Value | Description |
|---|---|---|---|---|
| 34 | `GAP_ENABLED` | `bool` | `True` | Enable/disable `infitrans gap serve-ngc`. |
| 35 | `GAP_GATEWAY_URL` | `str` | `""` | Default GAP Gateway base URL for `gap query` & `gap emit-config`. |
| 36 | `GAP_GATEWAY_TOKEN` | `str` | `""` | Default Bearer token for `gap query` (masked in `config show`). |
| 37 | `GAP_CONNECTOR_ID` | `str` | `"infitrans-cli"` | Connector ID advertised in NGC `Describe` & emitted receipts. |
| 38 | `GAP_MAX_IN_FLIGHT` | `int` | `8` | `InFlightLimiter` concurrency cap in `serve-ngc`. |
| 39 | `GAP_MAX_HOPS` | `int` | `4` | Anti-loop `ctx.hopCount` budget. |
| 40 | `GAP_RECEIPT_ENABLED` | `bool` | `False` | Emit W3C VC v2.0 execution receipts on all completed `translate` runs. |
| 41 | `GAP_SIGNING_KEY_PATH` | `str` | `""` | Default Ed25519 PKCS#8 PEM private key path (falls back to `~/.infitrans/gap-signing-key.pem`). |
| 42 | `GAP_RECEIPT_ISSUER` | `str` | `"did:web:infitrans.local"` | Issuer DID recorded in emitted receipts. |
| 43 | `GAP_RECEIPT_KEY_ID` | `str` | `"infitrans-ed25519-v1"` | Verification method / JWK `kid`. |
| 44 | `GAP_SPOTLIGHT_UNTRUSTED` | `bool` | `False` | Wrap untrusted document samples in GAP spotlight envelopes. |

### Logging Environment Variables (`infitrans/logging_config.py`)

| Environment Variable | Default Value | Supported Values | Behavior |
| :--- | :--- | :--- | :--- |
| `LOG_FORMAT` | `"dev"` | `"dev"`, `"json"` | When `"json"`, logs are emitted as structured JSON objects. When `"dev"`, logs use colorized terminal formatting. |
| `LOG_LEVEL` | `"INFO"` | `"DEBUG"`, `"INFO"`, `"WARNING"`, `"ERROR"`, `"CRITICAL"` | Root logging level. HTTP loggers (`httpx`, `httpcore`) clamped to `WARNING`. |

### Critical Behavioral Notes
1. **`OLLAMA_URL` vs `OLLAMA_HOST`**: Setting `OLLAMA_HOST` has **no effect** on `InfiTransCLI`. The variable is strictly named `OLLAMA_URL`.
2. **Translation Cache Path**: The translation cache path is hardcoded in `infitrans/cache.py:37` to `~/.infitrans/cache.db`. No environment variable override is exposed.
3. **`MAX_OUTPUT_TOKENS` Independence**: `MAX_OUTPUT_TOKENS` is decoupled from `TRANSLATION_NUM_CTX`. Raising the context window to 128k does not truncate completions.
