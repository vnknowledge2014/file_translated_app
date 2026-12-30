---
name: infitrans
version: 2.4.0
description: "Translates enterprise docs (docx, xlsx, pptx, epub, svg, html, htm, md, txt, csv, pdf, images) with layout preservation via local/cloud LLMs, and serves native GAP v2.2.0 (M22+M23) NGC connectors (stdio, HTTP, 0600 UDS, GAPB v1), ArtifactRef/CostBudgetCap, vectorless docs/PDF/Office + UNO bridge, dual-tier A2A profiles, M21 adaptive engine, M20 zero-unsafe hardening, CUA policy/spotlight/macro tools, System-1 v2, A2A/SSE, Cedar policies, SAS pairing, and W3C VC v2.0 receipts. Use when translating documents/PDFs/images, round-tripping XLIFF, serving GAP connectors, checking engine/artifact/cost status, validating CUA/URIs, or verifying receipts."
install_check: infitrans --version
install_hint: "pip install -e '~/Documents/InfiTrans/InfiTransCLI[vision]'"
tags: [translation, localization, document, epub, ooxml, pdf, vision, xliff, llm, infitrans, gap-protocol, graphql, cedar, vc-receipt]
---

# infitrans — Document Translation Tool

Translates 16 document and visual formats (`docx`, `xlsx`, `pptx`, `epub`, `svg`, `html`, `htm`, `md`, `txt`, `csv`, `pdf`, `png`, `jpg`, `jpeg`, `webp`, `tiff`) from one language to another using local Ollama models or cloud LLM providers (OpenRouter, OpenAI, Google Gemini, Anthropic Claude).

**EPUB 2 & EPUB 3 ebooks (`.epub`) are translated with full OCF layout preserved** — chapters, NCX/HTML5 navigation TOC, OPF metadata (including embedded HTML `<dc:description>` blurbs), inline formatting, cover art, and embedded illustrations remain intact. Preformatted `<pre>` blocks and Calibre/KDP CSS monospace code blocks/SQL table cells (`font-family: monospace`) are preserved untouched while inline code spans remain wrapped as `<tagN>` tokens; Japanese `<ruby>` furigana annotations are cleanly stripped and vertical `rtl` page progression (`writing-mode: vertical-rl`) is adapted to horizontal `ltr` for horizontal target scripts, gated by `verify_epub` structural and OCF container checks.

**PDF and images are translated with the page layout preserved** — no OCR. The
page is read by the vision capability of a Gemma 4 model, geometry is measured
from the document itself, and only the glyphs are replaced. Vector art, logos,
photos, colours and diagram structure survive untouched.

| Input | Output | Requires |
|-------|--------|----------|
| pdf | **.pdf** (layout preserved) | `pip install 'infitrans[vision]'` |
| pdf | .txt (fallback) | plain install — no PyMuPDF |
| png, jpg, jpeg, webp, tiff | **.png** (layout preserved) | `pip install 'infitrans[vision]'` |

> **Breaking change in 2.0.0.** A `.pdf` input used to produce `.txt`. It now
> produces `.pdf` when the vision extra is installed. **Never construct
> `output_path` from the input extension — read it from the JSON result.**
> Without the extra, PDFs still fall back to `.txt` and images are rejected.

## Commands

InfiTrans exposes four primary CLI commands:
1. `infitrans translate`: Main document and visual translation pipeline (supports `--emit-receipt` for W3C VC v2.0 GAP audit proofs).
2. `infitrans verify-pair`: Section-hash alignment and sidecar verification for Markdown/text.
3. `infitrans optimize-prompts`: Google Harness² propose-probe-compose recursive prompt optimizer.
4. `infitrans gap`: Native GAP v2.2.0 (`M22+M23`, `unix`/`stdio`/`ssh` local peers, pure native) connector (`serve-connector`/`serve-ngc` over `stdio`/`http`/`0600` `uds`, NDJSON & `GAPB` v1), `artifact-ref` / `cost-check` (`ArtifactRef` BLAKE3 + `CostBudgetCap`), vectorless `docs`/PDF/Office + UNO config, `[a2a]` dual-tier profiles, `engine-status`, `gap-approval-v2`, CUA (`cua-validate`, `cua-tier`, `cua-compile-macro`, `cua-spotlight`), System-1 v2 `decide` (`laya_serve`, `jev_lts`, `gemini_decisions`, 2-key `NOUL`), `a2a`, SSE `stream`, config/Cedar emitter (`--peer-*`, `--local-ipc-socket`, `--response-cache`, `--topology`, `--shards`, `--wait-strategy`, `--micro-batch`, `--router-*`, `--browser-*`, `--computer-*`, `--profile`, `--embeddings-provider`, `--enricher-provider`), `validate-uri`, `sas`, EdDSA JWKS/keygen, receipt verifier, and gateway client (`--framing auto|json|binary`).

## Parameters: `infitrans translate`

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `file` | path | ✅ | — | Path to the input document (`-f`) |
| `target` | string | ✅ | — | Target language code (`-t`, ISO 639-1) |
| `source` | string | ❌ | auto | Source language code (`-s`, auto-detected if omitted) |
| `domain` | string | ❌ | general | Translation domain: auto, general, it, it_software, legal, medical, finance, marketing |
| `model` | string | ❌ | — | Override text LLM (`--model`) |
| `vision_model` | string | ❌ | — | Override vision LLM (`--vision-model`) |
| `vision_lane` | string | ❌ | auto | Vision lane: `auto`, `measure`, `regenerate` (`--vision-lane`) |
| `layout_mode` | string | ❌ | publish | Layout mode: `publish`, `strict`, `reflow` (`--layout-mode`) |
| `translate_embedded_images` | flag | ❌ | auto | `--translate-embedded-images`/`--no-translate-embedded-images` (hybrid PDF on; OOXML/EPUB off) |
| `glossary` | path | ❌ | — | CSV, TSV, XLSX, or JSON glossary file for strict term translation |
| `output` | path | ❌ | ./output | Output directory (`-o`) |
| `incremental` | flag | ❌ | false | Reuse unchanged sections via `.i18n.yaml` section-hash sidecar |
| `sidecar` | path | ❌ | — | Explicit path for the `.i18n.yaml` section-hash sidecar file |
| `spill` | flag | ❌ | false | Spill oversized tool output fields (`_segments`, large dicts) to disk via SpillPointer |
| `export_xliff` | flag | ❌ | false | Also export bilingual XLIFF for CAT tool review |
| `xliff_version` | string | ❌ | 2.1 | XLIFF version format (`1.2` or `2.1`) |
| `no_translate` | flag | ❌ | false | Export blank XLIFF only (skips LLM translation) |
| `import_xliff` | path | ❌ | — | Import reviewed XLIFF file to reconstruct document (skips LLM) |
| `emit_receipt` | flag | ❌ | false | Emit signed W3C VC v2.0 GAP execution receipt (`<output_stem>.receipt.vc.json`) |
| `receipt_key` | path | ❌ | — | Optional Ed25519 PKCS#8 PEM private key path for GAP receipt signing |
| `json` | flag | ❌ | false | Output structured JSON to stdout |

## Parameters: `infitrans verify-pair`

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `source` | path | ✅ | — | Path to the source Markdown/text document (`-s`) |
| `target` | path | ✅ | — | Path to the translated Markdown/text document (`-t`) |
| `sidecar` | path | ❌ | `<target>.i18n.yaml` | Path to `.i18n.yaml` section-hash sidecar file |
| `write` | flag | ❌ | false | Write/update `.i18n.yaml` sidecar with current confirmed section hashes |
| `json` | flag | ❌ | false | Output structured JSON to stdout |

## Parameters: `infitrans optimize-prompts`

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `domain` | string | ❌ | general | Domain skill to inspect/optimize |
| `work_dir` | path | ❌ | temp dir | Directory for isolated Harness² probe runs |
| `json` | flag | ❌ | false | Output structured JSON to stdout |

## Usage Examples

### Basic translation
```bash
infitrans translate -f document.docx -t en
```

### Japanese → Vietnamese with IT domain and glossary
```bash
infitrans translate -f 設計書.xlsx -s ja -t vi --domain it --glossary terms.csv --json
```

### EPUB 2 & EPUB 3 ebook translation (OCF layout preserved)
```bash
infitrans translate -f novel.epub -s ja -t vi --json
# Output: novel_vi.epub — preserves chapters, TOC, inline formatting, and cover/illustrations;
# strips <ruby> furigana and adapts Japanese vertical rtl layout to horizontal ltr
```

### Export XLIFF for human review (no translation)
```bash
infitrans translate -f report.pptx -t vi --no-translate --export-xliff
```

### Import reviewed XLIFF to reconstruct document (round-trip)
```bash
# Step 1: export blank XLIFF
infitrans translate -f manual.docx -t vi --no-translate --export-xliff

# Step 2: reviewer edits manual_vi.xlf in a CAT tool (Trados, OmegaT, etc.)

# Step 3: import reviewed XLIFF to produce translated document
infitrans translate -f manual.docx -t vi --import-xliff manual_vi.xlf --json
```

### Translate and export XLIFF simultaneously
```bash
infitrans translate -f manual.docx -s ja -t en --domain medical --export-xliff --xliff-version 2.1 --json
```

### PDF and image translation (layout preserved)
```bash
pip install 'infitrans[vision]'
infitrans translate -f 構成図.pdf -s ja -t vi --json
# Output: 構成図_vi.pdf — same artwork, translated text

infitrans translate -f scan.png -s ja -t vi --json
# Output: scan_vi.png
```

Read `output_path` from the JSON; do not assume the extension.

## JSON Output Schema

When `--json` is used, stdout contains:
```json
{
  "status": "completed",
  "output_path": "/path/to/output/document_en.docx",
  "segments_count": 142,
  "duration_seconds": 45.3,
  "error": null,
  "xliff_path": "/path/to/output/document_en.xlf",
  "confidence_stats": {
    "total": 142,
    "high_count": 130,
    "medium_count": 10,
    "low_count": 2,
    "high_pct": 91.5,
    "avg_confidence": 0.89
  }
}
```

### `confidence_stats` fields

| Field | Type | Description |
|-------|------|-------------|
| `total` | int | Total number of segments translated |
| `high_count` | int | Segments with confidence ≥ 0.85 (reliable) |
| `medium_count` | int | Segments with confidence 0.60–0.84 (review recommended) |
| `low_count` | int | Segments with confidence < 0.60 (flag for human review) |
| `high_pct` | float | Percentage of high-confidence segments |
| `avg_confidence` | float | Average confidence across all segments (0.0–1.0) |

> **Agent guidance:** If `low_count > 5` or `avg_confidence < 0.70`, recommend human review before using the translation in production.

On failure:
```json
{
  "status": "failed",
  "error": "No translatable text found in document",
  "output_path": null,
  "segments_count": 0,
  "duration_seconds": 0.5
}
```

## Anti-Patterns

- ❌ Do NOT pass directories as `--file` — only single files
- ❌ Do NOT use for real-time translation — this is a batch tool
- ❌ Do NOT skip `--target` — it is required
- ❌ Do NOT use `--no-translate` with `--import-xliff` — they are mutually exclusive
- ❌ Do NOT derive the output path from the input extension — an image input (e.g. `.jpg`, `.webp`) yields `.png`, and a `.pdf` yields `.pdf` (or `.txt` only when `[vision]` is not installed)
- ❌ Do NOT trust `status: "completed"` alone — verify `output_path` matches the expected format, and check `segments_count > 0` for text-bearing documents (`0` is valid for image-only OOXML/EPUB when `--translate-embedded-images` is enabled)
- ❌ Do NOT expose `infitrans gap serve-ngc --transport http` on non-loopback hosts without `--auth-token-env`, `--allowed-root` workspace confinement, and `--approval-pubkey` + `--require-approval`
- ❌ Do NOT expect 100% accuracy — always review critical translations

## Error Codes

| Exit Code | Meaning |
|-----------|---------|
| 0 | Success |
| 1 | Translation failed (check stderr or JSON error field) |
| 130 | Interrupted (Ctrl+C) |

## Supported File Types (16 Formats)

Supported extensions: `docx, xlsx, pptx, epub, svg, html, htm, md, txt, csv, pdf, png, jpg, jpeg, webp, tiff`.

| Format | Output | Notes |
|--------|--------|-------|
| docx | .docx | Full layout preserved |
| xlsx | .xlsx | Full layout preserved |
| pptx | .pptx | Full layout preserved |
| epub | .epub | Full OCF layout preserved (EPUB 2 & 3, fixed-layout guard, inline SVG) |
| svg | .svg | Artwork preserved; `<text>`/`<tspan>` auto-fit |
| html, htm | .html/.htm | DOM/CSS/scripts preserved; fallback fonts + wrap guard |
| md | .md | Structure preserved |
| txt | .txt | Structure preserved |
| csv | .csv | Structure preserved |
| pdf | .pdf | **Layout preserved** (vision extra) · .txt fallback without it |
| png, jpg, jpeg, webp, tiff | .png | **Layout preserved** — requires the vision extra |

## Supported Languages

ar, de, en, es, fr, hi, id, ja, ko, pt, ru, th, vi, zh, zh-TW

## Model Routing

The model is automatically selected per language-pair and domain via `ModelRouter`.
Override by setting environment variables:

```bash
# Use a specific model for Japanese → Vietnamese legal documents
MODEL_JA_VI_LEGAL=gemma4:31b-cloud infitrans translate -f contract.docx -s ja -t vi --domain legal

# Use a specific model for all Japanese → Vietnamese translations
MODEL_JA_VI=gemma4:31b-cloud infitrans translate -f doc.docx -s ja -t vi

# Default model fallback
MODEL=gemma4:e4b infitrans translate -f doc.docx -t vi
```

Resolution order (first match wins):
1. `MODEL_{SOURCE}_{TARGET}_{DOMAIN}` — e.g. `MODEL_JA_VI_LEGAL`
2. `MODEL_{SOURCE}_{TARGET}` — e.g. `MODEL_JA_VI`
3. `MODEL_{SOURCE}` — e.g. `MODEL_JA`
4. `MODEL_DOMAIN_{DOMAIN}` — e.g. `MODEL_DOMAIN_MEDICAL`
5. `MODEL` — global default

## Translation Cache

Translations are cached in `~/.infitrans/cache.db` (SQLite). On subsequent runs with the same source text, language pair, domain, and model, cached translations are returned instantly without calling the LLM.

## Language Detection

With `source` omitted (or `auto`), the source language is detected across the
**whole document**, not a leading sample. Japanese design documents open with
kanji-only headings ("作成者", "項目名", "説明") that are indistinguishable from
Chinese in isolation; sampling only the first few segments misclassified entire
Japanese documents as `zh`, which then loaded the wrong source-language prompt
rules and the wrong character set for source-leak detection.

Pass `-s ja` explicitly when you already know the language — it is both faster
and unambiguous.

## Output Token Limit

`MAX_OUTPUT_TOKENS` (default 8192) caps a single completion. It is deliberately
separate from `TRANSLATION_NUM_CTX`, which sizes the *input* context window.
Earlier versions derived one from the other, so raising `TRANSLATION_NUM_CTX`
silently capped completions at 4096 tokens and truncated long batches
mid-response — surfacing as a segment-count mismatch and a full-batch retry
rather than as an error.

## System-1 Calibrated QE & Auto-Domain Routing (`Laya` / `OpenJev`)

InfiTrans integrates a System-1 calibrated decision engine (`infitrans/engine/system1.py`):
- **Auto-Domain Detection (`--domain auto`)**: Automatically classifies documents into `general`, `it_software`, `legal`, `medical`, `finance`, or `marketing` with entropy-normalized confidence $1 - H(p)/\ln K$.
- **Calibrated Semantic QE**: When `SYSTEM1_URL` (OpenJev `/v1/systemone`) or `SYSTEM1_ONNX_PATH` (Laya multilingual ONNX) is configured, `confidence.py` blends surface structural heuristics (`0.4`) with calibrated semantic fidelity/fluency scores (`0.6`).
- **Multimodal Visual QA**: When an OpenJev multimodal endpoint is active, `verify.py` adds a `visual_qa` check comparing source and translated page images in a single forward pass.

## Incremental Section-Hash Pairing (`*.i18n.yaml`)

For Markdown and plaintext documents, `--incremental` tracks per-section SHA-256 hashes in a `<target>.i18n.yaml` sidecar (compatible with `deepseek-harness` translation pairing):
```bash
# Translate and emit <output>.i18n.yaml sidecar, reusing unchanged sections on subsequent runs
infitrans translate -f README.md -t vi --domain auto --incremental --json

# Verify structural alignment and section hashes in CI / git hooks
infitrans verify-pair -s README.md -t output/README_vi.md --json
```

### Native GraphProtocol (`infitrans gap`)

InfiTrans ships a full-native GraphProtocol (GAP v2.0.1, **Milestone M21 — Adaptive Hardware-Symbiotic Engine + M20 r7-r12 Zero-`unsafe` Hardening, `gap-approval-v2`, CUA Semantic-First & System-1 v2, pure native, zero legacy bridge**) connector, `engine-status` negative-only filter self-test, M19 `cua-*` safety/spotlight/macro CLI tools, dual `{` NDJSON & `GAPB` v1 binary UDS `local_ipc` transport, LMAX runtime & PQC HTTPS `[router]` / `[engine]` / CUA config generator, 20-rule Cedar policy emitter, and W3C VC v2.0 receipt toolchain:

```bash
# Serve the NGC connector (stdio, fail-closed HTTP/1.1, or hardened 0600 UDS; exposes 13 ops incl. decideDomain, decideQuality, cuaInspectPolicy, cuaSpotlightTree, cuaCompileMacro)
infitrans gap serve-connector --transport stdio --allowed-root /workspace
infitrans gap serve-connector --transport http --host 127.0.0.1 --port 8091 --auth-token-env GAP_CONNECTOR_TOKEN --allowed-root /workspace --approval-pubkey gap-approval.pub.pem --require-approval
infitrans gap serve-connector --transport uds --socket /run/user/1000/gap/hub.sock --allowed-root /workspace

# Inspect GraphQL SDL (13 operations) and deterministic specHash
infitrans gap describe --json
infitrans gap describe --sdl

# Emit GAP v2.0.1 gateway config ([engine], CUA [branches.browser]/[branches.computer], [embeddings], [ingest.enricher], [server.runtime], [gateway.fast_path], [exec.micro_batch], [router]) + 20-rule Cedar policy & schema.cedarschema
infitrans gap emit-config --mode hybrid --local-ipc-socket /run/user/1000/gap/hub.sock --response-cache --topology thread_per_core --shards 4 --wait-strategy yield --micro-batch --quantized-vector-mode auto --bloom-fpr 0.01 --max-bloom-bytes 262144 --router-provider laya_serve --router-endpoint https://laya.example.com --router-model vega --router-pqc-tls-mode hybrid_preferred --router-min-confidence 0.75 --router-max-len 73728 --browser-cdp ws://127.0.0.1:9222/devtools/browser/infitrans --browser-hosts 127.0.0.1:8000,localhost:5173 --computer-apps LibreOffice,Preview --out gap.toml --policy-out policy.cedar

# M21 Adaptive Engine hardware profile, deterministic selector hints & negative-only filter self-test
infitrans gap engine-status --json

# M19 CUA semantic-first CLI tools: policy validation, execution tiering (0..4), spotlighting + BLAKE3 SnapshotCacheEnvelope, macro compilation
infitrans gap cua-validate --browser-cdp ws://127.0.0.1:9222/devtools/browser/infitrans --computer-apps LibreOffice,Preview --profile dev --json
infitrans gap cua-tier --protocol browser --operation browserSnapshotTree --json
infitrans gap cua-spotlight --snapshot '{"title":"Login","nodes":[{"role":"axsecuretextfield","value":"pw"}]}' --set-of-mark --json
infitrans gap cua-compile-macro --kind browser --trace '[{"op":"browserTypeSecret","secretRef":"env://APP_PASS","verified":true}]' --json

# Generate Ed25519 keys (PEM + EdDSA JWK) and verify W3C VC v2.0 EdDSA-JCS-2022 receipts
infitrans gap keygen --out-priv gap-signing-key.pem --out-pub gap-signing-key.pub.pem --jwk
infitrans gap verify-receipt output/report_vi.receipt.vc.json --pubkey output/report_vi.pub.pem --json

# Execute GraphQL queries over HTTP/HTTPS or local unix:// IPC with APQ (--persisted), columnar Table decoding (--columnar), and UDS wire framing (--framing auto|json|binary)
infitrans gap query --gateway http://127.0.0.1:8080 --query '{ listDomains { code name } }' --persisted --columnar --receipt --json
infitrans gap query --gateway unix:///Users/you/.infitrans/run/gap-hub.sock --framing binary --query 'gap.ngc.Describe' --json

# Validate canonical 9-scheme GAP EndpointUri & compute RFC 10073 BLAKE3 LAN-PQC SAS codes
infitrans gap validate-uri unix:///Users/you/.infitrans/run/gap-hub.sock --json
infitrans gap sas <local_pubkey_hex_or_pem> <peer_pubkey_hex_or_pem> --json

# System-1 v2 zero-token decision queries (CHOICE, SCORE, or NOUL with optional 2-key {"true","false"} --criteria; conformal ABSTAIN/REVIEW/TRUNCATED warnings)
infitrans gap decide --question "Best domain for this API doc?" --kind choice --choices "it_software,legal,finance" --json
infitrans gap decide --question "Enforce strict glossary lock?" --kind noul --criteria '{"true":"strict lock","false":"standard"}' --json

# A2A agent messaging (card, send, get, list, cancel) & GraphQL SSE stream (POST /graphql/stream)
infitrans gap a2a card --gateway http://127.0.0.1:8080 --json
infitrans gap a2a send --gateway http://127.0.0.1:8080 --text "Translate release notes" --json
infitrans gap stream --gateway http://127.0.0.1:8080 --query 'subscription { watchTask(taskId: "t1") { state } }' --max-events 5 --json
```

For GraphProtocol v2.0.1 hub workflows (`[engine]`, `engine.adaptive`, `gap-approval-v2`, `Idempotency-Key`, CUA, System-1 v2, `GAPB` UDS, `OperationCache`, `ResponseCache`), pair with Rust `gap hub`/`exec`/`ls`/`search`/`schema`/`decide` and local models (`infitrans-gateway --enable-inproc-branch`, `emit-config --peer-transport stdio --peer-endpoint auto --peer-sha256 auto`, `--cli-command auto --cli-sha256 auto`, config-only `--local-ipc-named-pipe`).
When `--emit-receipt` (or `GAP_RECEIPT_ENABLED=true`) is passed to `infitrans translate`, JSON output also includes `receipt_path` and `receipt_id`.
Environment fallbacks: `GAP_ALLOWED_ROOT`, `GAP_APPROVAL_PUBKEY`, `GAP_REQUIRE_APPROVAL`, `GAP_LOCAL_IPC_SOCKET`, `GAP_RESPONSE_CACHE_ENABLED`, `GAP_CLUSTER_REPLICAS`, `GAP_FRAMING`, `GAP_RUNTIME_TOPOLOGY`, `GAP_OPERATION_CACHE_ENABLED`, `GAP_PRE_PARSE_RESPONSE_CACHE`, `GAP_ROUTER_PROVIDER`, `GAP_ROUTER_PQC_TLS_MODE`, `SYSTEM1_MIN_CONFIDENCE`, `SYSTEM1_MAX_LEN`, `GAP_ENGINE_BLOOM_SEMI_JOIN`, `GAP_ENGINE_IDEMPOTENCY_SHIELD`, `GAP_ENGINE_QUANTIZED_VECTOR_MODE`, `GAP_ENGINE_REDACTOR_AUTOMATON`, `GAP_ENGINE_CEDAR_BITSET_EVAL`, `GAP_ENGINE_SLOT_POOL_RING`, `GAP_ENGINE_SEMI_JOIN_SELECTIVITY_THRESHOLD`, `GAP_ENGINE_BLOOM_FPR`, `GAP_ENGINE_MAX_BLOOM_BYTES`, `GAP_CUA_BROWSER_ENABLED`, `GAP_CUA_BROWSER_CDP_ENDPOINT`, `GAP_CUA_BROWSER_ALLOWED_HOSTS`, `GAP_CUA_MODEL_CONTEXT_ENABLED`, `GAP_CUA_COMPUTER_ENABLED`, `GAP_CUA_COMPUTER_ISOLATION`, `GAP_CUA_COMPUTER_DRIVER`, `GAP_CUA_COMPUTER_ALLOW_LOCAL_DESKTOP`, `GAP_CUA_COMPUTER_ALLOWED_APPS`. (`--allow-unauthenticated` is allowed on loopback hosts only.)

## Google Harness² (`OmniSubstrate`) & DeepSeek-Harness (`dsh`) Integration

- **Harness² Prompt/Skill Optimizer (`omni_integration/harness2_substrate.py`)**:
  ```bash
  infitrans optimize-prompts --domain it_software --json
  ```
- **Tool Output Spill Guard (`omni_integration/spill.py`)**: Offloads oversized `_segments` arrays or trace logs to `TEMP_DIR/spill/` and returns a compact `SpillPointer`.
- **DeepSeek-Harness Cordis Plugin (`omni_integration/dsh_plugin/`)**: Mount with `dsh --patch ./omni_integration/dsh_plugin/cordis.patch.yml`.

