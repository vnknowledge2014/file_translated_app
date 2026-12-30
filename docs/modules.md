# InfiTransCLI 100% Python Module Catalog

This document provides an exhaustive, authoritative catalog of **all 49 Python modules** in `InfiTransCLI/infitrans/` across 6 architectural tiers. Every module is documented with its exact relative and absolute file path, primary responsibility, key classes and dataclasses, exported and primary functions, constants, dependencies, error handling behavior, and security mechanisms.

---

## Architecture Summary by Tiers

| Tier | Directory Path | Module Count | Responsibilities |
| :--- | :--- | :---: | :--- |
| **1. Root Package** | `infitrans/` | 7 | Package root, CLI command tree, configuration loader, domain profiles, language profiles, SQLite WAL cache, structured logging |
| **2. Engine Core** | `infitrans/engine/` | 19 | Pipeline orchestration, text extraction (OOXML, EPUB 2/3, Plaintext, PDF), batch translation, RALPH recovery loop, confidence scoring, vision classifying, facts extraction, asset harvesting, layout metric, typesetting, verification (`verify_document` + `verify_epub`), XLIFF exchange, pairing, System-1 decision engine, layout preservation, font metrics, glossary engine |
| **3. Reconstructor** | `infitrans/engine/reconstructor/` | 9 | Format-specific document reconstruction (DOCX, XLSX, PPTX, EPUB 2/3, plaintext/MD/CSV, PDF text), OOXML namespace preservation, run boundary space repair, ASCII diagram resizing |
| **4. LLM Abstraction** | `infitrans/llm/` | 5 | Abstract base client, factory dispatcher, cascading model router (`MODEL_*`), OpenAI-compatible HTTP client |
| **5. Ollama Backend** | `infitrans/ollama/` | 4 | Local Ollama REST client (`/api/generate`), exception hierarchy, memory manager with warm-up generation |
| **6. Utilities** | `infitrans/utils/` | 5 | Charset auto-detection, file format detection (13 formats), multilingual Unicode language detection, security-hardened DTD-rejecting XML parsing |
| **Total** | | **49** | **100% System Coverage** |

```mermaid
graph TD
    subgraph "Tier 1: Root & Configuration"
        CLI[cli.py]
        Cfg[config.py]
        Cache[cache.py]
        Lang[languages.py]
        Dom[domains.py]
        Log[logging_config.py]
    end

    subgraph "Tier 2: Translation Engine Core"
        Orch[engine/orchestrator.py]
        Ext[engine/extractor.py]
        Trans[engine/translator.py]
        PRouter[engine/prompt_router.py]
        Conf[engine/confidence.py]
        XLF[engine/xliff.py]
        Classify[engine/classify.py]
        Vision[engine/vision.py]
        Regen[engine/regenerate.py]
        Facts[engine/facts.py]
        Assets[engine/flatassets.py]
        LayoutM[engine/layout_metric.py]
        Verify[engine/verify.py]
        Pair[engine/pairing.py]
        Sys1[engine/system1.py]
        LayoutPres[engine/layout_preservation/]
        FontM[engine/font_metrics.py]
        Gloss[engine/glossary.py]
    end

    subgraph "Tier 3: Reconstructor Subsystem"
        ReconInit[reconstructor/__init__.py]
        DocxR[reconstructor/docx.py]
        XlsxR[reconstructor/xlsx.py]
        PptxR[reconstructor/pptx.py]
        EpubR[reconstructor/epub.py]
        TxtR[reconstructor/plaintext.py]
        PdfTxtR[reconstructor/pdf_text.py]
        OOXML[reconstructor/_ooxml.py]
        CommonR[reconstructor/_common.py]
    end

    subgraph "Tier 4 & 5: LLM & Ollama Backends"
        LLMFact[llm/factory.py]
        MRouter[llm/model_router.py]
        OpenAIClient[llm/openai_compat.py]
        OllamaClient[ollama/client.py]
        ModelMgr[ollama/model_manager.py]
    end

    subgraph "Tier 6: Utilities & Safety"
        SafeXML[utils/safe_xml.py]
        LangDet[utils/language_detect.py]
        FileDet[utils/file_detect.py]
        Encoding[utils/encoding.py]
    end

    CLI --> Orch
    Orch --> Ext & Trans & ReconInit & XLF
    Ext & ReconInit --> SafeXML
    Trans --> LLMFact & MRouter & PRouter & Cache
    LLMFact --> OllamaClient & OpenAIClient
    Orch --> Classify
    Classify --> Vision & Regen
    Regen --> Facts & Assets
    Vision & Regen --> Verify --> LayoutM
    ReconInit --> DocxR & XlsxR & PptxR & EpubR & TxtR & PdfTxtR
    DocxR & XlsxR & PptxR --> OOXML --> CommonR
```

---

## 1. Root Package Tier (`infitrans/` — 7 Modules)

### 1.1. `infitrans/__init__.py`
- **File Path**: `infitrans/__init__.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/__init__.py`)
- **Primary Responsibility**: Package root marker; declares public semantic version identifier.
- **Key Classes / Dataclasses**: None.
- **Exported / Primary Functions**: None.
- **Constants / Variables**: `__version__ = "2.2.0"`.
- **Dependencies**: None (pure module marker).
- **Error Handling**: Zero side effects on import.
- **Security Measures**: Minimal attack surface; does not execute code upon package import.

### 1.2. `infitrans/cache.py`
- **File Path**: `infitrans/cache.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/cache.py`)
- **Primary Responsibility**: Thread-safe, persistent SQLite exact-match translation cache (`~/.infitrans/cache.db`). Eliminates duplicate LLM calls by storing SHA-256 segment keys.
- **Key Classes / Dataclasses**:
  - `TranslationCache`: SQLite-backed key-value store using WAL mode. Methods: `init_db()`, `close()`, `get(source, source_lang, target_lang, domain, model)`, `set(source, target, source_lang, target_lang, domain, model)`, `stats()`, `_get_conn()`.
- **Exported / Primary Functions**:
  - `_make_key(source: str, source_lang: str, target_lang: str, model: str, domain: str) -> str`: Generates deterministic SHA-256 digest of null-byte separated parameters.
  - `get_cache(db_path: str | Path | None = None) -> TranslationCache`: Process-level singleton getter.
- **Dependencies**:
  - *Standard*: `sqlite3`, `hashlib`, `threading`, `pathlib`, `logging`, `datetime`.
- **Error Handling**: Graceful degradation: all database errors during `init_db()`, `get()`, `set()`, or `stats()` log warnings or debug entries without raising exceptions to prevent cache storage faults from halting document translations.
- **Security Measures**:
  - Parameterized SQL queries (`?` place-holders) preventing SQL injection.
  - Per-thread connection instances via `threading.local()`, preventing memory corruption and C-level `SIGSEGV` crashes under concurrent async executor threads.
  - Explicit WAL mode (`PRAGMA journal_mode=WAL`) and `PRAGMA synchronous=NORMAL` for write isolation and database corruption protection.

### 1.3. `infitrans/cli.py`
- **File Path**: `infitrans/cli.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/cli.py`)
- **Primary Responsibility**: Click command-line interface, user parameter validation, rich terminal output formatting, asynchronous pipeline bootstrapping, and `.env` configuration persistence.
- **Key Classes / Dataclasses**: None (Click command tree).
- **Exported / Primary Functions**:
  - `_load_glossary(path: str) -> list[dict]`: Parses user glossaries from CSV (header-tolerant) or JSON files.
  - `_run_translate(...) -> dict`: Asynchronous runtime bridge constructing client, model manager, translator, and orchestrator.
  - `cli()`: Click command root group exposing `--version`.
  - `translate(...)`: CLI command for document translation, supporting 11 flags (`--file`, `--source`, `--target`, `--domain`, `--output`, `--export-xliff`, `--xliff-version`, `--no-translate`, `--import-xliff`, `--glossary`, `--json`).
  - `languages(json_output)`: CLI command listing supported ISO-639-1 language profiles.
  - `domains(json_output)`: CLI command displaying domain profiles and style rules.
  - `config()`: Command group containing `config_show(json_output)` and `config_set(key, value)`.
  - `main()`: Entry point referenced by `pyproject.toml` script hook `infitrans = "infitrans.cli:main"`.
- **Dependencies**:
  - *Internal*: `infitrans.__version__`, `infitrans.config.settings`, `infitrans.llm.factory.create_llm_client`, `infitrans.llm.model_router.model_router`, `infitrans.ollama.model_manager.ModelManager`, `infitrans.engine.translator.Translator`, `infitrans.engine.orchestrator.Orchestrator`, `infitrans.utils.file_detect.detect_file_type`, `infitrans.languages.SUPPORTED_LANGUAGES`, `infitrans.domains.SUPPORTED_DOMAINS`.
  - *External*: `click`, `rich` (`Console`, `Panel`, `Progress`, `Table`), `asyncio`, `csv`, `json`, `uuid`, `logging`, `sys`, `os`.
- **Error Handling**: Catches `KeyboardInterrupt` with exit code 130; formats pipeline errors via Rich panels or JSON responses; validates file existence via Click `Path(exists=True)`.
- **Security Measures**:
  - Strips internal private tracking keys (e.g., `_segments`) before writing output JSON to stdout.
  - Restricts configuration modifications (`config set`) strictly to key-value updates within the discovered `.env` file without executing code.

### 1.4. `infitrans/config.py`
- **File Path**: `infitrans/config.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/config.py`)
- **Primary Responsibility**: Central application configuration loaded from environment variables and `.env` files with zero third-party dependencies.
- **Key Classes / Dataclasses**:
  - `Settings`: Central configuration singleton encapsulating connection strings, model identifiers, LLM parameters, vision options, extraction limits, and directory paths.
- **Exported / Primary Functions**:
  - `_load_dotenv() -> None`: Ascends directory tree up to 5 levels to locate and parse `.env` key-value pairs without overriding existing OS environment variables.
  - `_env(key, default)`, `_env_int(key, default)`, `_env_float(key, default)`: Type-coercing environment parsers.
- **Constants / Variables**: `settings = Settings()`.
- **Dependencies**:
  - *Standard*: `os`, `pathlib.Path`.
- **Error Handling**: Graceful fallback to default values for missing or unparseable environment keys; skips missing `.env` files safely.
- **Security Measures**:
  - `MAX_FILE_SIZE` enforced default (50MB) guarding against unbounded input files.
  - Strict directory anchoring via `_resolve_path` keeping relative output directories anchored to the project root.

### 1.5. `infitrans/domains.py`
- **File Path**: `infitrans/domains.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/domains.py`)
- **Primary Responsibility**: Defines specialized translation domain profiles (General, IT, Medical, Legal, Finance, Marketing) with industry persona prompts, style guidelines, and built-in terminology whitelists.
- **Key Classes / Dataclasses**:
  - `DomainProfile(code, name, persona_prompt, style_rules, preserve_english_terms, built_in_terms)`: Frozen dataclass specifying linguistic behavior per domain.
- **Exported / Primary Functions**:
  - `get_domain(code: str | None) -> DomainProfile`: Case-insensitive resolver returning matching profile or defaulting to `general`.
  - `list_supported_domains() -> dict`: Returns structured domain listing with visual UI icons.
- **Dependencies**:
  - *Standard*: `dataclasses`.
- **Error Handling**: Default fallback to `general` profile on unknown or `None` domain codes.
- **Security Measures**: Read-only immutable definitions (`frozen=True`) preventing runtime mutation of terminology and prompt guidelines.

### 1.6. `infitrans/languages.py`
- **File Path**: `infitrans/languages.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/languages.py`)
- **Primary Responsibility**: Linguistic registry defining Unicode codepoint boundaries, script types, spacing properties, and sentence delimiters for 15 supported languages.
- **Key Classes / Dataclasses**:
  - `LanguageProfile(code, name, native_name, script, has_spaces, char_ranges, encodings, sentence_enders, example_terms, flag_emoji)`: Frozen dataclass modeling language characteristics.
- **Exported / Primary Functions**:
  - `_register(*profiles)`: Helper populating language registry dictionary.
  - `get_language(code: str) -> LanguageProfile`: Resolves ISO 639-1 code; raises `ValueError` if unsupported.
  - `get_language_name(code: str) -> str`: Returns human-readable English name.
  - `list_languages() -> dict`: Formatted language map for UI/CLI consumption.
- **Dependencies**:
  - *Standard*: `dataclasses`.
- **Error Handling**: Explicit `ValueError` on unregistered language codes.
- **Security Measures**: Frozen dataclass structures protecting regex character boundaries from runtime alteration.

### 1.7. `infitrans/logging_config.py`
- **File Path**: `infitrans/logging_config.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/logging_config.py`)
- **Primary Responsibility**: Provides dual logging formatters: structured single-line JSON for automation/production and ANSI-colored formatting for human terminal sessions.
- **Key Classes / Dataclasses**:
  - `JSONFormatter(logging.Formatter)`: Formats log records into ISO-8601 UTC JSON objects including timestamp, level, logger name, message, stack trace, and arbitrary metadata extras.
  - `DevFormatter(logging.Formatter)`: Emits colorized console log lines (`DEBUG` cyan, `INFO` green, `WARNING` yellow, `ERROR` red, `CRITICAL` magenta).
- **Exported / Primary Functions**:
  - `setup_logging(json_mode: bool | None = None) -> None`: Configures root logger handler, formats, log levels, and suppresses noisy third-party libraries (`httpx`, `httpcore`).
- **Dependencies**:
  - *Standard*: `logging`, `json`, `os`, `sys`, `datetime`.
- **Error Handling**: Serializes unknown metadata attributes with `default=str` in `json.dumps()` to prevent logging crashes.
- **Security Measures**: Filters out internal Python logging record private attributes (keys starting with `_` or standard introspection fields) to avoid memory address leaking.

---

## 2. Engine Core Tier (`infitrans/engine/` — 14 Modules)

### 2.1. `infitrans/engine/__init__.py`
- **File Path**: `infitrans/engine/__init__.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/engine/__init__.py`)
- **Primary Responsibility**: Engine package initialization marker.
- **Key Classes / Dataclasses**: None.
- **Exported / Primary Functions**: None.
- **Dependencies**: None.
- **Error Handling**: None.
- **Security Measures**: Zero side effects on import.

### 2.2. `infitrans/engine/classify.py`
- **File Path**: `infitrans/engine/classify.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/engine/classify.py`)
- **Primary Responsibility**: Deterministic vision lane selector. Analyzes document geometry and text layer presence to assign documents to either the `measure` lane or the `regenerate` lane before invoking any LLM.
- **Key Classes / Dataclasses**: None.
- **Exported / Primary Functions**:
  - `_page_is_scan(page) -> bool`: Evaluates if a page lacks a text layer and is dominated (>= 90% area) by a full-bleed raster image.
  - `choose_lane(src_path: str, file_type: str) -> tuple[str, str]`: Returns `("regenerate" | "measure", reason)`. Flat images and scanned PDFs route to `regenerate`; born-digital vector PDFs route to `measure`.
- **Dependencies**:
  - *Internal*: `infitrans.engine.vision.has_text_layer`.
  - *External*: `pymupdf` (imported lazily inside functions), `logging`.
- **Error Handling**: Catches all file read / PDF parsing exceptions and gracefully falls back to `("regenerate", reason)` without raising, ensuring unreadable geometry never breaks processing.
- **Security Measures**: Lazy import guard for optional `pymupdf` dependency; bounded evaluation inspecting only metadata headers and bounding boxes without decompressing pixel streams.

### 2.3. `infitrans/engine/confidence.py`
- **File Path**: `infitrans/engine/confidence.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/engine/confidence.py`)
- **Primary Responsibility**: Heuristic, model-free confidence scorer evaluating quality of translated segments based on 5 deterministic signals.
- **Key Classes / Dataclasses**: None.
- **Exported / Primary Functions**:
  - `score_segment(seg: dict, domain_code: str = "general", source_lang: str = "ja") -> float`: Scores segment from 0.0 to 1.0 based on:
    1. Source language residue leak (-0.5 penalty, smart filter ignoring preserved technical terms).
    2. Tag mismatch (-0.4 penalty for lost or hallucinated `<tagN>` markers).
    3. Length ratio anomalies (-0.3 penalty if target/source length < 0.3 or > 3.0).
    4. Retry penalty (-0.1 per retry attempt in RALPH loop).
    5. Cache boost (+0.2 bonus for exact-match validated cache hits).
  - When the System-1 calibrated decision engine (`OpenJev` or `Laya` ONNX) is enabled via `SYSTEM1_URL` or `SYSTEM1_ONNX_PATH`, scores blend surface structural heuristics (weight `0.40`) with calibrated semantic fidelity/fluency scores (weight `0.60`).
  - `classify_segments(segments, high_threshold=0.85, low_threshold=0.60, domain_code="general", source_lang="ja") -> dict`: Partitions segments into `high`, `medium`, and `low` confidence buckets and computes statistical summaries.
- **Dependencies**:
  - *Internal*: `infitrans.utils.language_detect.has_source_language`, `infitrans.utils.language_detect.analyze_segment`.
  - *Standard*: `re`.
- **Error Handling**: Assigns `0.0` score to empty or whitespace-only target text; clamps all results to `[0.0, 1.0]`.
- **Security Measures**: Pure mathematical heuristics running completely in memory with zero external API calls or subprocess spawns.

### 2.4. `infitrans/engine/extractor.py`
- **File Path**: `infitrans/engine/extractor.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/engine/extractor.py`)
- **Primary Responsibility**: Deterministic text extraction across DOCX, XLSX, PPTX, EPUB (EPUB 2 & 3), TXT, MD, CSV, and PDF documents. Walks text nodes exhaustively while preserving inline formatting tags (`<tag1>...<tag1>`).
- **Key Classes / Dataclasses**: None.
- **Exported / Primary Functions**:
  - `_is_translatable(text: str) -> bool`: Fast filter skipping URLs, emails, formulas, and pure numbers, accepting text containing source script characters or alphabetic content.
  - `_dedup_segments(segments: list[dict]) -> list[dict]`: Preserves first occurrence of text segments.
  - `_split_long_segment(text, location, seg_type) -> list[dict]`: Splits long text (> 500 chars) at punctuation boundaries (`。！？`).
  - `extract_docx(file_path: str) -> list[dict]`: Zip XML extraction over `word/document.xml`, headers, footers, footnotes, endnotes, comments; strips hyperlink citation noise and enforces `<tag>` count caps (stripping tags if > 8 to prevent LLM failure).
  - `extract_xlsx(file_path: str) -> list[dict]`: Zip XML extraction over `xl/workbook.xml` (sheet names), `xl/sharedStrings.xml` (`<si>`), `xl/worksheets/*.xml` (`inlineStr`), `xl/drawings/`, and `xl/comments*.xml`.
  - `extract_pptx(file_path: str) -> list[dict]`: Zip XML extraction over `ppt/slides/*.xml`, layouts, and slide masters.
  - `extract_epub(file_path: str) -> list[dict]`: OCF ZIP XML/XHTML extraction over `META-INF/container.xml`, OPF 2.0/3.0 package metadata (`dc:title`), spine XHTML chapters (`p`, `h1..h6`, `li`, `td`, `th`, `blockquote`, `dt`, `dd`, `figcaption`, `caption`, `<title>`), NCX `navLabel/text`, and HTML5 `<nav epub:type="toc">`; preserves inline `<tagN>` markers while stripping `<ruby>`/`<rt>`/`<rp>` furigana annotations.
  - `_is_diagram_block(lines, start, end) -> bool`: Identifies ASCII diagram blocks containing box-drawing characters (`┌┐└┘│─`).
  - `_extract_diagram_tokens(line, line_idx) -> list[dict]`: Extracts Japanese tokens from inside ASCII diagrams without extracting box borders.
  - `extract_plaintext(file_path: str) -> list[dict]`: Line-based extraction for TXT, MD, and CSV; parses Markdown table rows into discrete cell segments to prevent table delimiter breakage.
  - `extract_pdf(file_path: str) -> list[dict]`: Page/line index extraction via `pdfplumber`.
  - `extract_document(file_type: str, file_path: str) -> list[dict]`: Public dispatcher function.
- **Dependencies**:
  - *Internal*: `infitrans.config.settings`, `infitrans.utils.language_detect.has_source_language`, `infitrans.utils.language_detect.detect_language`, `infitrans.utils.safe_xml.safe_fromstring`, `infitrans.utils.safe_xml.safe_read_zip_member`.
  - *Standard & External*: `zipfile`, `xml.etree.ElementTree`, `re`, `logging`, `os`, `pdfplumber` (lazy optional).
- **Error Handling**: Ignores malformed XML with `ET.ParseError` pass-through; raises `FileNotFoundError` if input file is missing and `ValueError` for unsupported extensions.
- **Security Measures**:
  - All zip members are read through `safe_read_zip_member` and parsed via `safe_fromstring`, neutralizing XML bombs and DTD entity expansions.
  - Hyperlink runs are explicitly filtered out to avoid extracting malicious or noisy citation anchors.

### 2.5. `infitrans/engine/facts.py`
- **File Path**: `infitrans/engine/facts.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/engine/facts.py`)
- **Primary Responsibility**: Model-free layout fact extractor using NumPy. Discovers visual constraints (modal edge background, full-width colored header/footer bars, content margins, white card count, buttons) directly from pixel arrays to guide the Regenerate Lane.
- **Key Classes / Dataclasses**: None.
- **Exported / Primary Functions**:
  - `hexc(c) -> str`: Converts RGB tuple to hex color string.
  - `load_page(path: str, page_index: int = 0) -> np.ndarray`: Loads raster image or renders PDF page at 96 DPI (CSS pixels) into `(H, W, 3)` uint8 array.
  - `page_background(a: np.ndarray) -> np.ndarray`: Quantized modal analysis of 12px page frame perimeter to find true background color.
  - `colour_bands(a: np.ndarray, bg: np.ndarray) -> list[dict]`: Identifies continuous full-width horizontal bars whose median row color differs from background and white, validating 4% edge strip coverage.
  - `content_column(a, bg, bands) -> dict`: Computes left/right margins of content column by analyzing vertical ink projections.
  - `white_cards(a, bg, bands) -> list[dict]`: Detects elevated white card containers against tinted page backgrounds.
  - `solid_buttons(a, bg, bands) -> list[dict]`: Detects colored rectangular CTA buttons.
  - `measure(path: str, page_index: int = 0) -> dict`: Orchestrates geometric fact measurement.
  - `facts_block(m: dict) -> str`: Formats measured facts into structured prompt rules for the vision LLM.
- **Dependencies**:
  - *External*: `numpy`, `PIL.Image`, `pymupdf` (lazy optional).
- **Error Handling**: Stays silent (returns empty lists) if features are not present rather than hallucinating constraints; handles missing PyMuPDF gracefully.
- **Security Measures**: Operates purely in-memory on raster arrays without filesystem writes or dynamic code evaluation.

### 2.6. `infitrans/engine/flatassets.py`
- **File Path**: `infitrans/engine/flatassets.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/engine/flatassets.py`)
- **Primary Responsibility**: Model-free connected-component analysis identifying compact, color-saturated icon and logo regions in flat raster images (PNG, JPG) where vector assets cannot be extracted from a PDF container.
- **Key Classes / Dataclasses**: None.
- **Exported / Primary Functions**:
  - `_label_runs(mask: np.ndarray) -> list[dict]`: 8-connectivity run-length labeling algorithm written in pure NumPy.
  - `_merge_groups(comps, pad)`: Merges neighboring bounding boxes.
  - `_is_text_run(blobs)`: Analyzes aspect ratios to reject horizontal text lines.
  - `_cjk_like(blobs)`: Detects square-pitched CJK glyph runs to reject buttons with CJK text.
  - `_is_text_on_fill(a, bbox)`: Differentiates icon marks from buttons.
  - `_tighten(a, bbox, pad)`: Shrinks candidate bounding boxes tightly around ink.
  - `detect_flat_assets(src_path: str, debug: bool = False) -> list[dict]`: Main entry point returning base64 URI crops and relative percentage coordinates matching the `harvest_assets` interface.
  - `placement_rules(assets: list[dict]) -> str`: Formats markdown placement rules for LLM prompting.
  - `pin_flat_assets(page_html: str, assets: list[dict]) -> str`: Injects harvested image assets as absolute-positioned `<img>` tags into the generated HTML.
- **Dependencies**:
  - *Standard & External*: `numpy`, `PIL.Image`, `base64`, `io`.
- **Error Handling**: Filters out candidates larger than 4% of total page area or exceeding aspect ratio 4.5; caps total harvested assets at 10 to avoid payload bloat.
- **Security Measures**: In-memory crop generation using safe base64 encoding; bounds asset sizes to prevent memory denial-of-service.

### 2.7. `infitrans/engine/layout_metric.py`
- **File Path**: `infitrans/engine/layout_metric.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/engine/layout_metric.py`)
- **Primary Responsibility**: Model-free visual similarity metric comparing source and translated page renders across 4 weighted sub-signals: full-width color-band recovery (0.40), horizontal extents (0.25), column ink profiles (0.20), and saturated hue mass (0.15).
- **Key Classes / Dataclasses**:
  - `Band(y0, y1, colour)`: Dataclass for horizontal color bars.
  - `BandMatch(src, out, quality)`: Pairing of source and output bands.
  - `PageAnalysis`: Image statistics container (bands, ink mask, hue mass, column profiles).
  - `LayoutReport`: Scored evaluation report detailing aggregate score and sub-scores.
- **Exported / Primary Functions**:
  - `load_image(path: str, size: tuple[int, int] | None = None) -> np.ndarray`: Loads and normalizes image arrays.
  - `analyze_page(img: np.ndarray) -> PageAnalysis`: Computes ink, color bands, and hue histograms.
  - `compare(src: PageAnalysis, out: PageAnalysis) -> LayoutReport`: Computes weighted visual fidelity score.
  - `layout_score(src_path: str, out_path: str) -> float`: High-level comparator returning floating score (0.0 to 1.0).
  - `compare_pils(src_im: Image.Image, out_im: Image.Image) -> LayoutReport`: In-memory PIL comparator.
- **Dependencies**:
  - *External*: `numpy`, `PIL.Image`, `dataclasses`.
- **Error Handling**: Handles zero-ink pages safely; normalizes channel variance to avoid division-by-zero errors.
- **Security Measures**: Read-only pixel calculations with bounded execution time; no external process calls.

### 2.8. `infitrans/engine/orchestrator.py`
- **File Path**: `infitrans/engine/orchestrator.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/engine/orchestrator.py`)
- **Primary Responsibility**: Central pipeline coordinator managing the 4-phase translation workflow:
  1. **EXTRACTING**: Deterministic extraction using native `zipfile` + `safe_xml` (`xml.etree.ElementTree`). Deliberately operates directly on raw ZIP containers and XML DOM trees without mutating third-party libraries (`python-docx`, `openpyxl`, `python-pptx`), ensuring 100% preservation of non-textual XML structures (VML shapes, drawingML, SmartArt, relationships).
  2. **TRANSLATING**: LLM batch translation with delimiter-safe chunking (`|||`), retry loops, and optional System-1 semantic QE.
  3. **RECONSTRUCTING**: Lossless document reconstruction cloning original ZIP packages and replacing text nodes.
  4. **VERIFYING**: Comprehensive 11-step verification gate (geometry, script residue, layout, assets, rhythm, divergence, etc.).
- **Key Classes / Dataclasses**:
  - `Orchestrator`: Master workflow engine. Methods: `__init__(model_manager, translator, model, on_progress)`, `_emit(phase, progress, message)`, `_translate_visual(...)`, `translate_file(...)`.
- **Exported / Primary Functions**: None (encapsulated in `Orchestrator`).
- **Dependencies**:
  - *Internal*: `infitrans.config.settings`, `infitrans.engine.confidence.classify_segments`, `infitrans.engine.extractor.extract_document`, `infitrans.engine.reconstructor.reconstruct_document`, `infitrans.engine.reconstructor.reconstruct_pdf_text`, `infitrans.engine.reconstructor.reconstruct_plaintext`, `infitrans.engine.translator.Translator`, `infitrans.engine.translator.chunk_segments`, `infitrans.engine.xliff.export_xliff`, `infitrans.engine.xliff.import_xliff`, `infitrans.engine.xliff.merge_xliff_into_segments`, `infitrans.ollama.model_manager.ModelManager`, `infitrans.utils.file_detect.VISION_TYPES`, `infitrans.utils.language_detect.detect_document_language`, `infitrans.engine.classify`, `infitrans.engine.regenerate`, `infitrans.engine.vision`, `infitrans.engine.verify`.
  - *Standard*: `logging`, `os`, `time`, `typing.Callable`.
- **Error Handling**: Emits failure events via `_emit("failed", ...)`; wraps overall execution in try-except returning structured `{status: "failed", error: ...}` dictionaries; verifies output existence on disk.
- **Security Measures**: Verifies output file path existence and integrity before returning success status. Auto-language detection samples up to 10,000 characters across the full document to avoid misclassifying CJK documents based on ambiguous headings.

### 2.9. `infitrans/engine/prompt_router.py`
- **File Path**: `infitrans/engine/prompt_router.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/engine/prompt_router.py`)
- **Primary Responsibility**: Dynamic context engineering engine assembling the modular "Super-Prompt" for LLM inference from **41 discrete Markdown prompt/skill templates** (including `prompts/rules/formats/{ooxml,epub,plaintext}.md`, domain profiles, and 15 source/target language skills).
- **Key Classes / Dataclasses**:
  - `PromptRouter`: Prompt assembler. Methods: `__init__(prompts_dir)`, `_load_prompt(base_category, category, name)`, `build_prompt(source_lang, target_lang, domain, file_type, mixed_languages)`.
- **Exported / Primary Functions**: None.
- **Dependencies**:
  - *Internal*: `infitrans.languages.get_language`.
  - *Standard*: `os`.
- **Error Handling**: Gracefully falls back to `general` domain prompts if specific domain markdown file does not exist on disk; returns empty string if language skills are absent.
- **Security Measures**: Reads local prompt templates using static path joins rooted at the package directory, preventing path traversal attacks.

### 2.10. `infitrans/engine/regenerate.py`
- **File Path**: `infitrans/engine/regenerate.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/engine/regenerate.py`)
- **Primary Responsibility**: Vision lane for scanned PDFs and flat raster images. Prompts vision LLMs to recreate document layouts in clean HTML/CSS, composites harvested image assets, and renders final documents via headless Chromium.
- **Key Classes / Dataclasses**:
  - `RegenerateUnavailableError(RuntimeError)`: Raised when headless Chromium or rendering dependencies are absent.
- **Exported / Primary Functions**:
  - `resolve_browser() -> str`: Searches standard paths (`/Applications/...`, `/usr/bin/...`) or `REGENERATE_BROWSER` setting for executable Chromium.
  - `harvest_assets(page) -> list[dict]`: Extracts embedded raster artwork from PDF pages, filtering out full-bleed (>90%) background scans.
  - `_language_names(source_lang, target_lang) -> tuple[str, str]`: Resolves display names.
  - `build_prompt(source_lang, target_lang, width_px, height_px, assets, facts, extra_rules) -> str`: Compiles HTML generation prompt with strict layout rules.
  - `strip_fences(raw: str) -> str`: Strips markdown fences (````html`) and extracts pure HTML.
  - `composite_assets(page_html: str, assets: list[dict]) -> str`: Reinserts harvested raster marks as absolute-positioned tags.
  - `_page_fragment(page_html: str) -> str`: Extracts body contents.
  - `_with_font_floor(page_html: str) -> str`: Enforces minimum readable font floor CSS rules.
  - `render(page_html: str, out_path: str, width_px: int, height_px: int, as_pdf: bool = True)`: Spawns headless Chromium via `subprocess.run` to output PDF or PNG with `--force-device-scale-factor`.
  - `translate_document(...)`: Full document translation orchestrator for the regenerate lane.
- **Dependencies**:
  - *Internal*: `infitrans.config.settings`, `infitrans.languages.get_language`.
  - *Standard & External*: `base64`, `html`, `io`, `logging`, `os`, `re`, `shutil`, `subprocess`, `tempfile`, `unicodedata`, `pymupdf` (lazy), `PIL.Image` (lazy).
- **Error Handling**: Caps viewport sizes to 2000px (`_MAX_LAYOUT`) to prevent Chromium rendering timeouts on oversized inputs; cleans up temporary files in `finally` blocks.
- **Security Measures**: Runs headless Chromium with `--no-sandbox`, `--disable-gpu`, and local temporary HTML files without network exposure. HTML content sanitized and rendered locally in isolated ephemeral directories.

### 2.11. `infitrans/engine/translator.py`
- **File Path**: `infitrans/engine/translator.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/engine/translator.py`)
- **Primary Responsibility**: Batch translation manager executing concurrent LLM calls with `|||` delimiter, inline tag validation, and the RALPH (Retry with Augmented LLM Prompt Heuristics) recovery loop.
- **Key Classes / Dataclasses**:
  - `Translator`: Concurrent translation manager. Methods: `__init__(client, model, max_concurrent, cache_db_path)`, `_init_cache()`, `_get_cached_translation(...)`, `_set_cached_translation(...)`, `_validate_tags(original, translated)`, `_has_source_leak(translated, source_lang, target_lang)`, `translate_batch(...)`, `translate_all(...)`.
- **Exported / Primary Functions**:
  - `chunk_segments(segments, max_chars, max_segs) -> list[list[dict]]`: Groups segments into size-bounded batches matching model context limits.
- **Dependencies**:
  - *Internal*: `infitrans.cache.get_cache`, `infitrans.config.settings`, `infitrans.languages.get_language`, `infitrans.llm.base.LLMClient`, `infitrans.ollama.exceptions.OllamaTimeoutError`, `infitrans.engine.prompt_router.PromptRouter`, `infitrans.utils.language_detect.has_source_language`, `infitrans.utils.language_detect.extract_english_terms`, `infitrans.utils.language_detect.is_technical_term`.
  - *Standard*: `asyncio`, `logging`, `re`.
- **Error Handling**: Catches `OllamaTimeoutError` and gracefully falls back to source text. On delimiter count mismatch, tag corruption, or source residue leak, falls back to 1-by-1 retry (up to 3 attempts) with escalating warning prompts. Never writes broken or leaky translations to the cache.
- **Security Measures**: Concurrency limited via `asyncio.Semaphore(max_concurrent)` preventing local GPU/CPU exhaustion or Ollama connection timeouts. Validates `<tagN>` markers to prevent tag hallucination or XML injection.

### 2.12. `infitrans/engine/verify.py`
- **File Path**: `infitrans/engine/verify.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/engine/verify.py`)
- **Primary Responsibility**: Comprehensive 11-step quality verification gate combining 5 mandatory baseline model-free checks with up to 6 conditional checks (measuring physical geometry, residue, layout, assets, rhythm, divergence, DOM audits, and multimodal visual QA).
- **Key Classes / Dataclasses**:
  - `Check(name, passed, score, detail)`: Dataclass recording individual check results.
  - `Report(checks)`: Aggregate report providing overall `passed` boolean, numerical score, and summary output.
- **Exported / Primary Functions**:
  - `_pages_as_images(path, dpi=72)`: Generator yielding PIL images for PDF or raster files with shared page rasterization caching.
  - *5 Mandatory Baseline Checks*:
    1. `check_geometry(src_path: str, out_path: str) -> Check`: Asserts matching page counts and dimensions within a 2pt tolerance.
    2. `check_residue(text: str, source_lang: str, max_ratio: float = 0.02) -> Check`: Asserts that source script characters do not exceed 2% of visible text.
    3. `check_assets(expected: int, placed: int) -> Check`: Verifies that harvested image assets were properly reinserted.
    4. `check_layout(src_path: str, out_path: str, tolerance: float = 0.70) -> Check`: Uses `layout_metric.py` to assert visual structure survival.
    5. `check_divergence(src_path: str, out_path: str, min_changed: float = 0.05) -> Check`: Guards against false positives where an untranslated copy passes layout checks.
  - *Up to 6 Conditional Checks*:
    6. `check_pdf_metadata(src_path: str, out_path: str) -> Check`: Verifies metadata preservation and outline bookmarks.
    7. `check_dom_audit(dom_audit: dict) -> Check`: Evaluates CSS DOM layout overflow (`overflow_y_px`) and element overlaps (`overlap_pairs`).
    8. `check_text_vector_collision(page, units) -> Check`: Detects collisions between vector line strokes and typeset text boxes.
    9. `check_text_overlap(units) -> Check`: Evaluates multi-line text blocks in PDF to identify overlapping bounding boxes.
    10. `check_pdf_rhythm(src_path: str, out_path: str) -> Check`: Verifies vertical rhythm, line-height consistency, and baseline cadence harmony between source and target PDF pages.
    11. `check_visual_qa(src_path: str, out_path: str) -> Check`: Evaluates source vs translated page images via System-1 multimodal engine (`OpenJev`/`Laya`) in a single forward pass.
  - `verify_document(...) -> Report`: Master evaluator orchestrating all mandatory and conditional visual checks.
  - `verify_epub(src_path: str, out_path: str, source_lang: str = "ja") -> Report`: OCF EPUB verifier checking uncompressed `mimetype` (`ZIP_STORED` first-entry rule), `META-INF/container.xml`, OPF spine/manifest item existence, XHTML chapter well-formedness, and target script residue.
- **Dependencies**:
  - *Internal*: `infitrans.engine.layout_metric.layout_score`, `infitrans.engine.system1`.
  - *External*: `pymupdf` (lazy), `PIL.Image`, `re`, `io`, `logging`, `dataclasses`.
- **Error Handling**: Advisory execution; exceptions during verification are logged as warnings and do not fail the overall translation job.
- **Security Measures**: Fully deterministic arithmetic checks running entirely without LLM involvement for baseline checks; sandboxed image forwarding for visual QA.

### 2.13. `infitrans/engine/vision.py`
- **File Path**: `infitrans/engine/vision.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/engine/vision.py`)
- **Primary Responsibility**: OCR-free, layout-preserving measure-and-typeset vision pipeline (Measure Lane). Extracts vector coordinates, queries vision model solely for text translations, erases original glyphs, and typesets translated strings with collision resolution.
- **Key Classes / Dataclasses**:
  - `VisionUnavailableError(RuntimeError)`: Raised when PyMuPDF or Unicode typesetting fonts are missing.
  - `Unit`: Dataclass modeling a measured text unit (id, bbox, size, color, page, vertical, clipped, etc.).
  - `PageReport`: Dataclass tracking unit counts, clipped boxes, and missing translations.
  - `_TypesetPlan`: Internal typesetting geometry calculation container.
- **Exported / Primary Functions**:
  - `resolve_font() -> str`: Locates appropriate Unicode font (e.g. Noto Sans, Arial Unicode) covering target scripts.
  - `has_text_layer(page, min_spans=8) -> bool`: Verifies existence of true vector text layers.
  - `_reading_order(spans) -> list[dict]`: Sorts text spans top-to-bottom and left-to-right based on actual vertical overlap rather than rigid bounding box bands.
  - `_cluster_horizontal(spans)`, `_cluster_vertical(lines)`: Aggregates adjacent glyphs into semantic lines and words.
  - `ground_pdf_page(page, page_no) -> list[Unit]`: Measures coordinates, font sizes, and colors directly from vector PDF streams.
  - `ground_raster(img_path, page_no) -> list[Unit]`: Morphological ink detection for raster images without character recognition.
  - `typeset_page(page, units, font_path)`: Redacts original text by drawing background-colored rects, wraps translated text, scales font sizes down if needed to prevent overflow, and renders text.
  - `translate_document(...)`: Full workflow executor for the Measure Lane.
- **Dependencies**:
  - *Internal*: `infitrans.config.settings`.
  - *External*: `pymupdf`, `PIL.Image`, `numpy`, `base64`, `json`, `re`, `io`, `logging`, `dataclasses`.
- **Error Handling**: Raises `VisionUnavailableError` when dependencies or Unicode fonts are missing; catches hidden spans behind opaque shapes to prevent hallucinated redraws.
- **Security Measures**: Prevents OCR hallucination by treating bounding boxes as rigid immutable constraints; models are never allowed to define coordinate boundaries.

### 2.14. `infitrans/engine/xliff.py`
- **File Path**: `infitrans/engine/xliff.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/engine/xliff.py`)
- **Primary Responsibility**: Dual-version XLIFF (1.2 and 2.1) export and import engine. Enables round-trip translation workflows with professional CAT tools (Trados, memoQ, OmegaT) and converts between inline `<tagN>` markup and standardized XLIFF inline elements.
- **Key Classes / Dataclasses**: None.
- **Exported / Primary Functions**:
  - `_tags_to_xliff_v12(text: str) -> str`: Maps `<tagN>text</tagN>` to `<bpt id="N">`/`<ept id="N">` and `<tagN/>` to `<x id="N"/>`.
  - `_xliff_v12_to_tags(text: str) -> str`: Converts XLIFF 1.2 inline elements back to `<tagN>` format.
  - `_tags_to_xliff_v21(text: str) -> str`: Maps paired tags to `<pc id="N">` and self-closing tags to `<ph id="N"/>`.
  - `_xliff_v21_to_tags(text: str) -> str`: Converts XLIFF 2.1 elements back to `<tagN>` format.
  - `detect_xliff_version(path: str) -> str`: Reads root attribute to detect `"1.2"` vs `"2.1"`.
  - `export_xliff(segments, source_file, file_type, output_path, source_lang, target_lang, version="1.2") -> str`: Writes bilingual XLIFF document.
  - `import_xliff(path: str) -> list[dict]`: Parses reviewed XLIFF file and extracts approved translations.
  - `merge_xliff_into_segments(extracted_segments, xliff_segments) -> list[dict]`: Recombines imported translations into original document extraction trees.
- **Dependencies**:
  - *Internal*: `infitrans.utils.safe_xml.UnsafeXMLError`, `infitrans.utils.safe_xml.safe_fromstring`, `infitrans.utils.safe_xml.safe_parse`.
  - *Standard*: `xml.etree.ElementTree`, `re`, `logging`.
- **Error Handling**: Validates version strings (`"1.2"` or `"2.1"`); rejects unparseable or DTD-bearing XLIFF files via `safe_xml`.
- **Security Measures**: Employs `safe_parse` and `safe_fromstring` to parse untrusted user-uploaded `.xlf` files, strictly neutralizing Billion Laughs entity expansion attacks.

### 2.15. `infitrans/engine/pairing.py`
- **File Path**: `infitrans/engine/pairing.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/engine/pairing.py`)
- **Primary Responsibility**: Section-level SHA-256 hash pairing and incremental Markdown translation engine (pure functional core). Tracks structural alignment and section hashes between source and target documents via `.i18n.yaml` sidecars.
- **Key Classes / Dataclasses**:
  - `MarkdownSection(index, level, heading, raw_text, content_hash)`: Immutable section record.
  - `SectionPairEntry(index, level, source_heading, target_heading, source_hash, target_hash)`: Immutable recorded hash pair.
  - `PairingRecord(format_version, source_file, target_file, structure_signature, sections)`: Immutable sidecar state.
  - `PairingDiff(passed, source_signature, target_signature, unchanged_indices, modified_indices, target_drifted_indices, details)`: Verification diff report.
- **Exported / Primary Functions**:
  - `split_markdown_sections(text: str) -> list[MarkdownSection]`: Pure functional section splitter by markdown headings.
  - `compute_pairing_record(source_text, target_text, source_file, target_file) -> PairingRecord`: Computes aligned hashes.
  - `render_pairing_yaml(record: PairingRecord) -> str`: Serializes pairing record to YAML sidecar format.
  - `parse_pairing_yaml(yaml_str: str) -> PairingRecord`: Deserializes `.i18n.yaml` sidecars.
  - `verify_pairing(source_text, target_text, sidecar=None) -> PairingDiff`: Verifies section hash alignment and detects target content drift.
  - `default_sidecar_path(target_path: str) -> str`: Returns `<target_stem>.i18n.yaml`.
- **Dependencies**: `hashlib`, `re`, `dataclasses`, `functools`.
- **Error Handling**: Pure functional error propagation; invalid YAML raises structured parse errors.
- **Security Measures**: Immutable dataclasses (`frozen=True`) preventing state corruption; pure string hashing in memory.

### 2.16. `infitrans/engine/system1.py`
- **File Path**: `infitrans/engine/system1.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/engine/system1.py`)
- **Primary Responsibility**: System-1 calibrated decision engine providing non-generative, single-pass probability readout over typed questions (`noul`, `choice`, `score`) with entropy-normalized confidence scores ($1 - H(p)/\ln K$).
- **Key Classes / Dataclasses**:
  - `NoulResult(p_true, confidence)`: Binary Yes/No probability readout.
  - `ChoiceResult(choice, probabilities, confidence)`: Categorical distribution over K criteria.
  - `ScoreResult(score, normalized_score, probabilities, confidence)`: Ordinal rubric distribution.
  - `System1Engine`: Abstract engine interface.
  - `OpenJevEngine(System1Engine)`: HTTP client for `/v1/systemone` supporting text and multimodal images.
  - `LayaOnnxEngine(System1Engine)`: Local ONNX Runtime inference for Laya multilingual encoders with masked mean-pooling.
  - `HeuristicSystem1Engine(System1Engine)`: Zero-dependency offline fallback.
- **Exported / Primary Functions**:
  - `normalized_entropy_confidence(probs) -> float`: Calculates entropy-normalized confidence.
  - `create_system1_engine() -> System1Engine`: Factory resolving OpenJev HTTP, Laya ONNX, or heuristic fallback.
  - `classify_domain(text: str) -> ChoiceResult`: Classifies document text into canonical translation domains.
  - `score_qe(source: str, target: str, domain: str) -> ScoreResult`: Calibrated semantic translation quality scoring.
  - `evaluate_visual_qa(src_img_b64: str, tgt_img_b64: str) -> NoulResult`: Multimodal visual fidelity evaluation.
- **Dependencies**: `infitrans.config.settings`, `math`, `json`, `urllib.request`, `base64`, `onnxruntime` (lazy optional).
- **Error Handling**: Graceful fallback cascade: OpenJev -> Laya ONNX -> Heuristic fallback on network or ONNX failure.
- **Security Measures**: In-memory score bounding in `[0.0, 1.0]`; sanitized base64 image forwarding without disk leakage.

### 2.17. `infitrans/engine/layout_preservation/`
- **File Path**: `infitrans/engine/layout_preservation/` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/engine/layout_preservation/`)
- **Primary Responsibility**: Elastic layout preservation subsystem for raster and visual translation. Implements DTP typographic role classification, 1D/2D elastic seam solving, container expansion, pixel-preserving inpainting, and redline difference reporting.
- **Key Classes / Dataclasses**:
  - `UIComponent`: Detected UI/document component with bounding box, typographic role, and text content.
  - `DTPRole`: Typographic role enum (heading, button, label, body, header, footer, card).
  - `SeamDescriptor`: 1D/2D seam descriptor with gutter coordinates and expansion budgets.
  - `ConstraintDAG`: Directed acyclic graph modeling relative layout constraints between containers.
  - `RedlineReport`: Pixel-level redline difference report tracking component drift and expansion.
- **Exported / Primary Functions**:
  - `classify_components(...) -> list[UIComponent]`: Classifies visual bounding boxes into semantic DTP roles.
  - `solve_layout_expansion(...) -> LayoutSolution`: Solves non-overlapping container expansions via constraint DAG.
  - `apply_seams(...) -> np.ndarray`: Expands container backgrounds along elastic seam lines.
  - `generate_precision_text_mask(...) -> np.ndarray`: Dilates morphological text mask for pixel-preserving inpainting.
  - `compute_redline_metrics(...) -> RedlineReport`: Computes before/after visual redline metrics.
- **Dependencies**: `numpy`, `PIL.Image`, `infitrans.engine.font_metrics`.
- **Error Handling**: Bounds coordinate shifts to page viewports; falls back to font scaling down to minimum floor.
- **Security Measures**: Bounded NumPy array operations in memory; zero external execution dependencies.

### 2.18. `infitrans/engine/font_metrics.py`
- **File Path**: `infitrans/engine/font_metrics.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/engine/font_metrics.py`)
- **Primary Responsibility**: TrueType glyph advance metrics, FreeType measurement via Pillow with LRU caching, and shared CJK / multilingual display font hygiene tables.
- **Key Classes / Dataclasses**: None.
- **Exported / Primary Functions**:
  - `measure_text_advance(text: str, font_name: str, font_size_pt: float) -> float`: Measures exact text advance width in points using FreeType/Pillow with `@functools.lru_cache`.
  - `measure_text_bbox(text: str, font_name: str, font_size_pt: float) -> tuple[float, float, float, float]`: Measures ink bounding box `(x0, y0, x1, y1)`.
  - `sanitize_font_name(font_name: str, target_lang: str) -> str`: Normalizes legacy Japanese/CJK fonts (e.g. `ＭＳ Ｐゴシック`, `Meiryo`) to modern cross-platform Unicode fonts (`Arial`, `Noto Sans`).
  - `estimate_expansion_ratio(source_text: str, target_lang: str) -> float`: Predicts linguistic text expansion ratio (e.g. JA -> VI expansion ~1.3-1.6x).
- **Dependencies**: `PIL.ImageFont`, `unicodedata`, `functools`.
- **Error Handling**: Graceful fallback to character-count heuristics if requested TTF font is not available on host.
- **Security Measures**: LRU cache bounded to 4096 entries preventing memory leaks; sanitizes font names against directory traversal.

### 2.19. `infitrans/engine/glossary.py`
- **File Path**: `infitrans/engine/glossary.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/engine/glossary.py`)
- **Primary Responsibility**: Multi-format customer glossary loader, dual-schema normalizer, batch-scoped longest-first term matcher, and post-translation compliance validator. Shared byte-for-byte between CLI and Backend.
- **Key Classes / Dataclasses**:
  - `GlossaryFormatError(ValueError)`: Raised when a glossary file cannot be decoded or parsed.
- **Exported / Primary Functions**:
  - `load_glossary(path: str) -> list[dict]`: Parses customer glossary files supporting `.xlsx`, `.tsv`, `.csv`, and `.json` with UTF-8-SIG / Shift-JIS / CP932 decoding and native OOXML XML parsing (zero dependency on `openpyxl`).
  - `normalize_glossary(entries: list[dict]) -> list[dict]`: Normalizes entries to canonical `{source, target, origin}` schema with 3-tier precedence (`"user"` > `"auto"` > skill defaults).
  - `match_glossary_terms(segments: list[dict], glossary: list[dict]) -> list[dict]`: Filters glossary to batch-scoped matching terms using word-boundary regexes, sorted longest-first to prevent context overflow.
  - `verify_glossary_compliance(segments: list[dict], glossary: list[dict]) -> dict`: Scans translated output to verify required user terms were faithfully used.
  - `extract_term_candidates(segments: list[dict], source_lang: str) -> list[dict]`: Seeds dynamic auto-glossaries from repeated document terms.
- **Dependencies**:
  - *Standard*: `csv`, `json`, `xml.etree.ElementTree`, `zipfile`, `zlib`, `unicodedata`.
- **Error Handling**: Catches encoding and schema errors, raising descriptive `GlossaryFormatError` with line numbers.
- **Security Measures**: Native XML parser uses entity expansion bounds (`_MAX_XLSX_XML_BYTES = 64MB`); sanitizes terms to prevent prompt injection.

---

## 3. Reconstructor Subpackage (`infitrans/engine/reconstructor/` — 9 Modules)

### 3.1. `infitrans/engine/reconstructor/__init__.py`
- **File Path**: `infitrans/engine/reconstructor/__init__.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/engine/reconstructor/__init__.py`)
- **Primary Responsibility**: Reconstructor dispatcher routing document types to their format-specific reconstructor module.
- **Key Classes / Dataclasses**: None.
- **Exported / Primary Functions**:
  - `reconstruct_document(file_type, file_path, segments, output_path, target_lang="en") -> str`: Public dispatcher.
  - Re-exports `reconstruct_docx`, `reconstruct_xlsx`, `reconstruct_pptx`, `reconstruct_epub`, `reconstruct_plaintext`, `reconstruct_pdf_text`, `_build_translation_map`, `_replace_in_text`.
- **Dependencies**:
  - *Internal*: Sub-modules `_common`, `docx`, `xlsx`, `pptx`, `epub`, `plaintext`, `pdf_text`.
- **Error Handling**: Raises `ValueError` for unsupported reconstructor formats.
- **Security Measures**: Strict routing barrier preventing arbitrary file type execution.

### 3.2. `infitrans/engine/reconstructor/_common.py`
- **File Path**: `infitrans/engine/reconstructor/_common.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/engine/reconstructor/_common.py`)
- **Primary Responsibility**: Shared pure helper functions for building translation lookup tables and performing exact text substitution.
- **Key Classes / Dataclasses**: None.
- **Exported / Primary Functions**:
  - `build_translation_map(segments: list[dict]) -> dict[str, str]`: Builds `{source_text: translated_text}` lookup dictionary from segment lists.
  - `replace_in_text(text: str, tmap: dict[str, str]) -> str | None`: Looks up exact match or whitespace-stripped match in translation map.
- **Dependencies**: None (pure Python).
- **Error Handling**: Safe returns on empty maps or non-matching strings.
- **Security Measures**: Pure deterministic string operations with zero side effects.

### 3.3. `infitrans/engine/reconstructor/_ooxml.py`
- **File Path**: `infitrans/engine/reconstructor/_ooxml.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/engine/reconstructor/_ooxml.py`)
- **Primary Responsibility**: Low-level Office Open XML (OOXML) utilities: namespace preservation, run tag deserialization, run boundary space correction for Vietnamese/Latin words, and raw XML declaration preservation.
- **Key Classes / Dataclasses**: None.
- **Exported / Primary Functions**:
  - `register_namespaces()`: Pre-registers standard OOXML namespace prefixes (`w`, `a`, `main`, `r`, `p`, `xdr`, `mc`, `a14`, `a16`) with `xml.etree.ElementTree`.
  - `register_document_namespaces(buffer: bytes) -> None`: Scans raw XML buffer for arbitrary `xmlns:prefix="..."` declarations and dynamically registers them before parsing to eliminate `ns0:`/`ns1:` prefix corruption.
  - `deserialize_tags_to_xml(translated_text, original_runs, namespace_prefix) -> list[ET.Element]`: Rebuilds `<w:r>`/`<a:r>` run elements from `<tagN>` strings, copying original `rPr` run formatting.
  - `replace_paragraph_runs(root, tmap, para_tag, r_tag, t_tag, ns_key, strip_phonetic_fn=None) -> int`: Universal paragraph replacement algorithm shared across DOCX, PPTX, and XLSX.
  - `_needs_space_between(left: str, right: str) -> bool`: Checks if two adjacent runs end and begin with alphabetic characters (indicating missing spaces between joined runs).
  - `_fix_run_boundaries(runs: list[ET.Element], t_tag: str) -> None`: Injects trailing spaces and sets `xml:space="preserve"` between runs to fix Vietnamese word-joining defects.
  - `preserve_xml_declaration(modified_root: ET.Element, original_buffer: bytes) -> bytes`: Serializes modified XML while preserving the exact original `<?xml ...?>` declaration, whitespace prolog, and original root opening tag.
- **Dependencies**:
  - *Internal*: `infitrans.engine.reconstructor._common.replace_in_text`.
  - *Standard*: `xml.etree.ElementTree`, `re`, `logging`.
- **Error Handling**: Gracefully ignores invalid XML namespace URIs; handles runs without formatting safely.
- **Security Measures**: Prevents XML namespace stripping and XML declaration mutation, ensuring produced files conform to ECMA-376 specifications without Office corruption warnings.

### 3.4. `infitrans/engine/reconstructor/docx.py`
- **File Path**: `infitrans/engine/reconstructor/docx.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/engine/reconstructor/docx.py`)
- **Primary Responsibility**: Deterministic Word (`.docx`) document reconstruction. Reads original ZIP container, updates all text-bearing XML members (`word/document.xml`, headers, footers, footnotes, endnotes, comments), and writes back a clean ZIP.
- **Key Classes / Dataclasses**: None.
- **Exported / Primary Functions**:
  - `_is_docx_xml(filename: str) -> bool`: Filters zip member paths.
  - `reconstruct_docx(file_path: str, segments: list[dict], output_path: str) -> str`: Replaces translatable text in-place across all document parts while copying uncompressed media, themes, and styles byte-for-byte.
- **Dependencies**:
  - *Internal*: `infitrans.utils.safe_xml.safe_fromstring`, `infitrans.utils.safe_xml.safe_read_zip_member`, `infitrans.engine.reconstructor._common.build_translation_map`, `infitrans.engine.reconstructor._ooxml.*`.
  - *Standard*: `zipfile`, `shutil`, `os`, `logging`, `xml.etree.ElementTree`.
- **Error Handling**: Falls back to copying original file via `shutil.copy2` if translation map is empty; logs XML parse warnings per zip member without aborting entire reconstruction.
- **Security Measures**:
  - Zip member decompression bounded by `safe_read_zip_member` (64 MB limit).
  - Employs `safe_fromstring` to reject entity expansion attacks.

### 3.5. `infitrans/engine/reconstructor/pdf_text.py`
- **File Path**: `infitrans/engine/reconstructor/pdf_text.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/engine/reconstructor/pdf_text.py`)
- **Primary Responsibility**: Plaintext reconstruction for PDF inputs when the vision pipeline is absent. Groups translated segments by page and line index, outputting structured UTF-8 text with blank lines between pages.
- **Key Classes / Dataclasses**: None.
- **Exported / Primary Functions**:
  - `reconstruct_pdf_text(segments: list[dict], output_path: str) -> str`: Formats translated segments into ordered page-structured text.
- **Dependencies**: None.
- **Standard**: `os`, `re`, `logging`.
- **Error Handling**: Raises `ValueError` if segments contain no translatable content or lack `page[N]:line[M]` locations; falls back to source text for untranslated segments.
- **Security Measures**: Prevents mojibake security bugs by forbidding direct binary file write-through of PDF binaries into `.txt` extensions.

### 3.6. `infitrans/engine/reconstructor/plaintext.py`
- **File Path**: `infitrans/engine/reconstructor/plaintext.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/engine/reconstructor/plaintext.py`)
- **Primary Responsibility**: Plaintext (`.txt`, `.md`, `.csv`) reconstruction. Handles line-by-line substitution, Markdown table column cell alignment, and a 4-pass algorithmic ASCII box reshape preserving box-drawing artwork.
- **Key Classes / Dataclasses**: None.
- **Exported / Primary Functions**:
  - `_box_top_re()`, `_box_bottom_re()`: Compiled regexes for ASCII borders (`┌─+┐`, `└─+┘`).
  - `_split_cells(line, num_boxes) -> list[str]`: Extracts cell text between `│` delimiters by order rather than rigid character column.
  - `_rebuild_border(line, matches, new_widths, left_ch, right_ch) -> str`: Rebuilds borders preserving branch characters (`┬`, `┴`, `┼`).
  - `_rebuild_cell_line(line, num_boxes, new_widths) -> str`: Pads content lines to matching box widths.
  - `_expand_containers(lines) -> None`: Expands outer containers (`┌...┐`) to enclose resized inner boxes.
  - `_expand_one_container(lines, top, bottom)`: Resizes individual outer container.
  - `_expand_wide_inner_boxes(...)`: First pass resizing inner boxes to fit longer translated text.
  - `_align_connectors_below(...)`: Second pass adjusting vertical connectors (`▲`, `▼`, `│`).
  - `_algorithmic_reshape(lines) -> list[str]`: Master 4-pass algorithmic box expansion pipeline.
  - `visual_width(text: str) -> int`: Computes true display width using `wcwidth` (counting CJK fullwidth characters as 2 visual columns).
  - `reconstruct_plaintext(file_path: str, segments: list[dict], output_path: str) -> str`: Public reconstruction entry point.
- **Dependencies**:
  - *External*: `wcwidth`.
  - *Standard*: `re`, `os`, `logging`.
- **Error Handling**: Replaces unparseable lines with original text; falls back gracefully if diagram boxes cannot be parsed.
- **Security Measures**: Bounded line iteration preventing infinite loops during container expansion; in-memory text buffer manipulation.

### 3.7. `infitrans/engine/reconstructor/pptx.py`
- **File Path**: `infitrans/engine/reconstructor/pptx.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/engine/reconstructor/pptx.py`)
- **Primary Responsibility**: Deterministic PowerPoint (`.pptx`) document reconstruction. Updates slides, slideLayouts, slideMasters, notesSlides, and presentation XML while preserving all shapes, tables, and SmartArt.
- **Key Classes / Dataclasses**: None.
- **Exported / Primary Functions**:
  - `_is_pptx_xml(filename: str) -> bool`: Filters PPTX XML members.
  - `reconstruct_pptx(file_path: str, segments: list[dict], output_path: str) -> str`: Clones original PPTX zip package, modifies text in `<a:p>` paragraphs, and writes updated ZIP.
- **Dependencies**:
  - *Internal*: `infitrans.utils.safe_xml.safe_fromstring`, `infitrans.utils.safe_xml.safe_read_zip_member`, `infitrans.engine.reconstructor._common.build_translation_map`, `infitrans.engine.reconstructor._ooxml.*`.
  - *Standard*: `zipfile`, `shutil`, `os`, `logging`, `xml.etree.ElementTree`.
- **Error Handling**: Copies original file if translation map is empty; logs per-slide XML parse errors without terminating overall presentation reconstruction.
- **Security Measures**: Bounded 64 MB zip member inflation checks; safe XML string parsing rejecting DTD attacks.

### 3.8. `infitrans/engine/reconstructor/xlsx.py`
- **File Path**: `infitrans/engine/reconstructor/xlsx.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/engine/reconstructor/xlsx.py`)
- **Primary Responsibility**: Deterministic Excel (`.xlsx`) document reconstruction. Implements sheet name sanitization, formula sheet reference updating, `sharedStrings.xml` replacement, Japanese font patching, phonetic annotation stripping, and `calcChain.xml` removal.
- **Key Classes / Dataclasses**: None.
- **Exported / Primary Functions**:
  - `_sanitize_sheet_name(name: str) -> str`: Replaces forbidden Excel characters (`\/?*[]:`) with underscores and enforces the 31-character limit.
  - `_build_sheet_name_map(file_path, tmap) -> dict[str, str]`: Pre-pass reading `xl/workbook.xml` to construct collision-free old-to-new sheet name maps.
  - `_safe_replace(t, search, replacement) -> str`: Replaces sheet names while preserving external workbook references (`[N]Sheet!`).
  - `_needs_quoting(name: str) -> bool`: Detects spaces, special symbols, and Unicode diacritics requiring single quotes in formulas (`'Sheet Name'!A1`).
  - `_fix_sheet_refs_in_text(text, name_map) -> str`: Updates sheet names in formula strings.
  - `_fix_formula_sheet_refs(root, name_map) -> int`: Rewrites formula nodes in worksheets.
  - `_strip_phonetic(elem)`: Strips `<rPh>` and `<phoneticPr>` Japanese furigana annotations from text runs.
  - `_strip_all_phonetics(root)`: Purges all phonetic nodes from shared strings.
  - `_patch_japanese_fonts(buffer: bytes) -> bytes`: Replaces Japanese fonts (MS Gothic, Meiryo) with standard Latin fonts (Arial, Times New Roman) in styles and themes.
  - `_patch_workbook_xml(buffer, sheet_name_map) -> bytes`: Updates `<sheet name="...">` attributes.
  - `_process_worksheet(buffer, tmap, sheet_name_map) -> bytes`: Processes worksheet cell formulas and inline strings.
  - `_process_drawing(buffer, sheet_name_map) -> bytes`: Updates drawing XML sheet references.
  - `_process_drawing_text(buffer, tmap) -> bytes`: Replaces text in drawing shapes.
  - `reconstruct_xlsx(file_path: str, segments: list[dict], output_path: str) -> str`: Master Excel reconstructor.
- **Dependencies**:
  - *Internal*: `infitrans.utils.safe_xml.safe_fromstring`, `infitrans.utils.safe_xml.safe_read_zip_member`, `infitrans.engine.reconstructor._common.*`, `infitrans.engine.reconstructor._ooxml.*`.
  - *Standard*: `zipfile`, `shutil`, `html`, `re`, `os`, `logging`, `xml.etree.ElementTree`.
- **Error Handling**: Strips `xl/calcChain.xml` from the output zip package, forcing Excel to recalculate all formula cells cleanly upon opening; catches drawing XML errors safely.
- **Security Measures**:
  - Recomputes and updates `count` and `uniqueCount` attributes on `<sst>` after phonetic stripping to prevent Excel XML corruption alerts.
  - Bounded 64 MB zip member reading and DTD rejection.

### 3.9. `infitrans/engine/reconstructor/epub.py`
- **File Path**: `infitrans/engine/reconstructor/epub.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/engine/reconstructor/epub.py`)
- **Primary Responsibility**: Deterministic EPUB 2 & EPUB 3 (`.epub`) OCF ebook extraction and reconstruction. Clones source archive assets byte-for-byte while updating spine XHTML chapters, OPF metadata (`dc:title`, `dc:language`, and inner `<p>`/`<li>` prose inside HTML `<dc:description>` blurbs), NCX `toc.ncx` (including `xml:lang`), and EPUB 3 `<nav epub:type="toc">` navigation documents.
- **Key Classes / Dataclasses**: `BlockSlot`, `DcHtmlDescriptionPlan`, `EpubPackagePlan`.
- **Exported / Primary Functions**:
  - `extract_epub(file_path: str, source_lang: str = "auto") -> list[dict]`: Extracts deduplicated translatable blocks with `<tagN>` inline markup, skipping `<pre>` blocks, Calibre/KDP CSS `font-family: monospace` code blocks & SQL table cells (`extract_monospace_css_classes`), and extensionless filename `<head><title>` stems (`c0`, `nav`).
  - `reconstruct_epub(file_path: str, segments: list[dict], output_path: str, target_lang: str = "en") -> str`: Rebuilds OCF-compliant `.epub` archives with `mimetype` (`application/epub+zip`) written as the uncompressed first ZIP entry (`ZIP_STORED`, empty extra fields), deserializes inline `<tagN>` back into valid XHTML elements, strips `<ruby>`/`<rt>`/`<rp>` furigana, and adapts Japanese vertical `rtl` layout (`page-progression-direction="rtl"`, `writing-mode: vertical-rl`) to horizontal `ltr` when translating into horizontal target scripts.
- **Dependencies**:
  - *Internal*: `infitrans.utils.safe_xml.safe_fromstring`, `infitrans.utils.safe_xml.safe_read_zip_member`, `infitrans.engine.reconstructor._common.build_translation_map`.
  - *Standard*: `zipfile`, `shutil`, `re`, `os`, `logging`, `xml.etree.ElementTree`.
- **Error Handling**: Copies original file if translation map is empty; logs per-chapter XML parse issues cleanly while preserving archive integrity.
- **Security Measures**:
  - Enforces 64 MB zip member inflation limits via `safe_read_zip_member` and rejects internal DTD entity expansion attacks via `safe_fromstring`.
  - Strictly enforces OCF 3.3 `mimetype` uncompressed Store header compliance so e-readers (Apple Books, Kindle, Kobo, Calibre) never reject reconstructed archives.

---

## 4. LLM Abstraction Subpackage (`infitrans/llm/` — 5 Modules)

### 4.1. `infitrans/llm/__init__.py`
- **File Path**: `infitrans/llm/__init__.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/llm/__init__.py`)
- **Primary Responsibility**: Package root re-exporting core LLM interfaces and factory functions.
- **Key Classes / Dataclasses**: Re-exports `LLMClient`.
- **Exported / Primary Functions**: Re-exports `create_llm_client`.
- **Dependencies**:
  - *Internal*: `infitrans.llm.base.LLMClient`, `infitrans.llm.factory.create_llm_client`.
- **Error Handling**: None.
- **Security Measures**: Clean interface isolation.

### 4.2. `infitrans/llm/base.py`
- **File Path**: `infitrans/llm/base.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/llm/base.py`)
- **Primary Responsibility**: Abstract Base Class defining standard asynchronous interface for LLM client implementations.
- **Key Classes / Dataclasses**:
  - `LLMClient(ABC)`: Abstract client interface. Abstract methods: `generate(...)`, `generate_embedding(...)`, `list_models()`, `health_check()`, `close()`.
- **Exported / Primary Functions**: None.
- **Dependencies**:
  - *Standard*: `abc` (`ABC`, `abstractmethod`).
- **Error Handling**: Enforces implementation contracts across local and cloud backends.
- **Security Measures**: Pure abstract interface.

### 4.3. `infitrans/llm/factory.py`
- **File Path**: `infitrans/llm/factory.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/llm/factory.py`)
- **Primary Responsibility**: Client factory instantiating either local `OllamaClient` or cloud `OpenAICompatClient` based on the `LLM_BACKEND` configuration setting.
- **Key Classes / Dataclasses**: None.
- **Exported / Primary Functions**:
  - `create_llm_client(url: str | None = None, timeout: float | None = None) -> LLMClient`: Instantiates the configured client.
- **Constants / Variables**: `_PROVIDER_URLS` (mapping `ollama-cloud`, `openrouter`, `openai`, `google`, `anthropic` to their base endpoints).
- **Dependencies**:
  - *Internal*: `infitrans.config.settings`, `infitrans.llm.base.LLMClient`, `infitrans.ollama.client.OllamaClient` (lazy), `infitrans.llm.openai_compat.OpenAICompatClient` (lazy).
  - *Standard*: `logging`.
- **Error Handling**: Raises `ValueError` for unknown `LLM_BACKEND` values or missing API keys.
- **Security Measures**: API keys are passed directly to client constructor headers in memory; keys are never logged to console or persisted to disk.

### 4.4. `infitrans/llm/model_router.py`
- **File Path**: `infitrans/llm/model_router.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/llm/model_router.py`)
- **Primary Responsibility**: Tiered model routing cascade selecting optimal LLM models based on language pair, source language, and domain overrides.
- **Key Classes / Dataclasses**:
  - `ModelRouter`: Routing table evaluator. Methods: `_load_routes()`, `_normalize_code(code)`, `resolve(source_lang, target_lang, domain)`, `list_routes()`.
- **Exported / Primary Functions**: None.
- **Constants / Variables**: `model_router = ModelRouter()` (singleton instance).
- **Dependencies**:
  - *Internal*: `infitrans.config.settings`.
  - *Standard*: `os`, `logging`.
- **Error Handling**: Falls back to global `settings.MODEL` if no specific routing rules match.
- **Security Measures**: Sanitizes and normalizes language codes (`zh-TW` → `zh_tw`), preventing arbitrary environment lookup exploits.

### 4.5. `infitrans/llm/openai_compat.py`
- **File Path**: `infitrans/llm/openai_compat.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/llm/openai_compat.py`)
- **Primary Responsibility**: Standard asynchronous HTTP client implementing `/v1/chat/completions` protocol for OpenAI, OpenRouter, Gemini, Anthropic, and Ollama Cloud.
- **Key Classes / Dataclasses**:
  - `OpenAICompatClient(LLMClient)`: Async cloud client. Methods: `__init__(base_url, api_key, timeout, auth_header, extra_headers)`, `_build_headers()`, `_get_client()`, `generate(...)`, `generate_embedding(...)`, `list_models()`, `health_check()`, `close()`.
- **Exported / Primary Functions**: None.
- **Dependencies**:
  - *Internal*: `infitrans.llm.base.LLMClient`.
  - *External*: `httpx`.
  - *Standard*: `logging`, `typing.Any`.
- **Error Handling**: Raises `RuntimeError` on non-200 HTTP responses; handles network exceptions via `httpx`.
- **Security Measures**:
  - Custom header configuration supporting provider-specific auth headers (e.g. `x-api-key` for Anthropic).
  - Lazy initialization of `httpx.AsyncClient` with explicit timeouts.

---

## 5. Ollama Local Backend Subpackage (`infitrans/ollama/` — 4 Modules)

### 5.1. `infitrans/ollama/__init__.py`
- **File Path**: `infitrans/ollama/__init__.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/ollama/__init__.py`)
- **Primary Responsibility**: Package root exporting Ollama client, manager, and exceptions.
- **Key Classes / Dataclasses**: Re-exports `OllamaClient`, `ModelManager`, `OllamaError`, `OllamaConnectionError`, `OllamaTimeoutError`, `OllamaModelError`.
- **Dependencies**:
  - *Internal*: Sub-modules `client`, `model_manager`, `exceptions`.
- **Error Handling**: None.
- **Security Measures**: Clean module namespace.

### 5.2. `infitrans/ollama/client.py`
- **File Path**: `infitrans/ollama/client.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/ollama/client.py`)
- **Primary Responsibility**: High-performance asynchronous HTTP client for local Ollama REST endpoints (`/api/generate`, `/api/tags`, `/api/embeddings`).
- **Key Classes / Dataclasses**:
  - `OllamaClient(LLMClient)`: Native Ollama client. Methods: `__init__(base_url, timeout, api_key)`, `_get_client()`, `generate(...)`, `generate_embedding(...)`, `list_models()`, `health_check()`, `close()`.
- **Exported / Primary Functions**: None.
- **Dependencies**:
  - *Internal*: `infitrans.llm.base.LLMClient`, `infitrans.ollama.exceptions.*`.
  - *External*: `httpx`.
- **Error Handling**: Wraps `httpx.ConnectError` in `OllamaConnectionError`, `httpx.TimeoutException` in `OllamaTimeoutError`, and 404 responses in `OllamaModelError`.
- **Security Measures**: Supports optional `Authorization: Bearer <token>` for protected reverse-proxy Ollama deployments; strips trailing URL slashes.

### 5.3. `infitrans/ollama/exceptions.py`
- **File Path**: `infitrans/ollama/exceptions.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/ollama/exceptions.py`)
- **Primary Responsibility**: Exception class hierarchy for Ollama communication failures.
- **Key Classes / Dataclasses**:
  - `OllamaError(Exception)`: Base error.
  - `OllamaConnectionError(OllamaError)`: Unreachable daemon.
  - `OllamaTimeoutError(OllamaError)`: Inference timeout.
  - `OllamaModelError(OllamaError)`: Missing or unloaded model.
- **Dependencies**: None (pure Python).
- **Error Handling**: Clean exception typing for upper pipeline layers.
- **Security Measures**: None.

### 5.4. `infitrans/ollama/model_manager.py`
- **File Path**: `infitrans/ollama/model_manager.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/ollama/model_manager.py`)
- **Primary Responsibility**: Single-model memory manager tracking loaded Ollama models and executing minimal warm-up requests.
- **Key Classes / Dataclasses**:
  - `ModelManager`: Model lifecycle tracker. Methods: `__init__(client)`, `ensure_model(model_name)`, `get_current_model()`.
- **Exported / Primary Functions**: None.
- **Dependencies**:
  - *Internal*: `infitrans.llm.base.LLMClient`, `infitrans.llm.openai_compat.OpenAICompatClient`.
  - *Standard*: `logging`.
- **Error Handling**: Skips warm-up requests when connected to cloud providers (`OpenAICompatClient`).
- **Security Measures**: Single-model discipline prevents host out-of-memory crashes on constrained 16GB RAM devices.

---

## 6. Utilities Subpackage (`infitrans/utils/` — 5 Modules)

### 6.1. `infitrans/utils/__init__.py`
- **File Path**: `infitrans/utils/__init__.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/utils/__init__.py`)
- **Primary Responsibility**: Package marker for utilities.
- **Key Classes / Dataclasses**: None.
- **Dependencies**: None.
- **Error Handling**: None.
- **Security Measures**: Minimal attack surface.

### 6.2. `infitrans/utils/encoding.py`
- **File Path**: `infitrans/utils/encoding.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/utils/encoding.py`)
- **Primary Responsibility**: Automatic text file encoding detector and reader supporting UTF-8, Shift_JIS, EUC-JP, and CP932.
- **Key Classes / Dataclasses**: None.
- **Exported / Primary Functions**:
  - `read_text_file(file_path: str) -> str`: Reads text files with chardet detection and Japanese-specific fallback decoding.
- **Dependencies**:
  - *External*: `chardet`.
- **Error Handling**: Catches decode failures and falls back through `["shift_jis", "euc-jp", "utf-8"]` using `errors="replace"` on final fallback; raises `FileNotFoundError` if file is missing.
- **Security Measures**: Replaces illegal byte sequences rather than crashing or executing unescaped bytes.

### 6.3. `infitrans/utils/file_detect.py`
- **File Path**: `infitrans/utils/file_detect.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/utils/file_detect.py`)
- **Primary Responsibility**: File extension detection and classification into deterministic vs vision document categories.
- **Key Classes / Dataclasses**: None.
- **Exported / Primary Functions**:
  - `detect_file_type(filename: str) -> str | None`: Case-insensitive extension mapping.
  - `get_supported_types() -> set[str]`: Returns copy of `SUPPORTED_TYPES`.
- **Constants / Variables**: `SUPPORTED_TYPES` (13 types: `docx`, `xlsx`, `pptx`, `epub`, `pdf`, `png`, `jpg`, `jpeg`, `webp`, `tiff`, `md`, `txt`, `csv`), `VISION_TYPES` (`pdf`, `png`, `jpg`, `jpeg`, `webp`, `tiff`).
- **Dependencies**:
  - *Standard*: `os`.
- **Error Handling**: Returns `None` for unsupported extensions.
- **Security Measures**: Strict extension whitelisting preventing processing of arbitrary file extensions.

### 6.4. `infitrans/utils/language_detect.py`
- **File Path**: `infitrans/utils/language_detect.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/utils/language_detect.py`)
- **Primary Responsibility**: Multilingual language detection using Unicode blocks and FastText; whole-document CJK disambiguation; English technical term extraction; sentence boundary chunking.
- **Key Classes / Dataclasses**: None.
- **Exported / Primary Functions**:
  - `_fasttext_detect(text: str) -> tuple[str | None, float]`: FastText language detection.
  - `_strip_shared_symbols(text: str) -> str`: Strips shared Asian markers (`・ー〇△×`) before character classification.
  - `_build_char_regex(lang_code: str) -> re.Pattern`: Cached compilation of character ranges from language profiles.
  - `has_source_language(text: str, lang_code: str, target_lang: str | None = None) -> bool`: Checks for source script characters.
  - `detect_document_language(segments: list[dict], max_chars: int = 10000) -> str | None`: Scans up to 10,000 characters across the full document to reliably disambiguate Japanese from Chinese.
  - `detect_language(text: str, prefer_cjk: bool = True) -> str | None`: Single-string language detection.
  - `extract_english_terms(text: str) -> list[str]`: Regex token extractor for technical terms.
  - `is_technical_term(term: str, domain_code: str = "general") -> bool`: Checks if term is in domain built-in whitelist.
  - `analyze_segment(text: str, domain_code: str = "general") -> dict`: Returns dominant language, script, and preserved terms.
  - `_build_sentence_end_regex(lang_code: str) -> re.Pattern`: Compiles language-specific sentence enders.
  - `chunk_text(text: str, lang_code: str, max_chars: int = 400) -> list[str]`: Splits long text at sentence boundaries.
- **Dependencies**:
  - *Internal*: `infitrans.languages.get_language`, `infitrans.languages.SUPPORTED_LANGUAGES`, `infitrans.domains.get_domain`.
  - *Standard & External*: `re`, `functools.lru_cache`, `fast_langdetect` (lazy optional).
- **Error Handling**: Graceful fallback to Unicode script heuristics when `fast-langdetect` is not installed; handles empty strings cleanly.
- **Security Measures**: In-memory compiled regular expressions with `lru_cache` to prevent ReDoS (regular expression denial of service).

### 6.5. `infitrans/utils/safe_xml.py`
- **File Path**: `infitrans/utils/safe_xml.py` (`/Users/mike/Documents/InfiTrans/InfiTransCLI/infitrans/utils/safe_xml.py`)
- **Primary Responsibility**: Security-hardened XML parser rejecting DTDs (preventing Billion Laughs entity expansion DoS) and enforcing 64MB uncompressed member limits on zip archives.
- **Key Classes / Dataclasses**:
  - `UnsafeXMLError(ValueError)`: Raised when an XML document violates security constraints.
- **Exported / Primary Functions**:
  - `_reject_dtd(data: bytes, origin: str) -> None`: Scans bounded 64KB prolog for `<!DOCTYPE` declarations, verifying they are not inside comments or CDATA sections.
  - `safe_fromstring(data: bytes | str, origin: str = "xml") -> ET.Element`: Parses XML from memory safely.
  - `safe_parse(path: str) -> ET.ElementTree`: Parses disk XML files safely.
  - `safe_read_zip_member(zf: zipfile.ZipFile, name: str) -> bytes`: Reads a zip member while checking declared header file size and enforcing bounded stream reading.
- **Constants / Variables**: `MAX_XML_BYTES = 64 * 1024 * 1024` (64 MB), `_PROLOG_SCAN_BYTES = 64 * 1024` (64 KB).
- **Dependencies**:
  - *Standard*: `xml.etree.ElementTree`, `re`, `zipfile`.
- **Error Handling**: Raises `UnsafeXMLError` on DTD detection, declared size violations, or inflated stream overages; passes `ET.ParseError` for malformed XML.
- **Security Measures**:
  - Eliminates Billion Laughs XML entity expansion DoS attacks.
  - Dual zip bomb defense: validates header declared size AND physically limits read bytes to `MAX_XML_BYTES + 1`.

---

## 7. Alphabetical Module Reference Index

1. [`infitrans/__init__.py`](#11-infitrans__init__py)
2. [`infitrans/cache.py`](#12-infitranscachepy)
3. [`infitrans/cli.py`](#13-infitransclipy)
4. [`infitrans/config.py`](#14-infitransconfigpy)
5. [`infitrans/domains.py`](#15-infitransdomainspy)
6. [`infitrans/engine/__init__.py`](#21-infitransengine__init__py)
7. [`infitrans/engine/classify.py`](#22-infitransengineclassifypy)
8. [`infitrans/engine/confidence.py`](#23-infitransengineconfidencepy)
9. [`infitrans/engine/extractor.py`](#24-infitransengineextractorpy)
10. [`infitrans/engine/facts.py`](#25-infitransenginefactspy)
11. [`infitrans/engine/flatassets.py`](#26-infitransengineflatassetspy)
12. [`infitrans/engine/font_metrics.py`](#218-infitransenginefont_metricspy)
13. [`infitrans/engine/glossary.py`](#219-infitransengineglossarypy)
14. [`infitrans/engine/layout_metric.py`](#27-infitransenginelayout_metricpy)
15. [`infitrans/engine/layout_preservation/`](#217-infitransenginelayout_preservation)
16. [`infitrans/engine/orchestrator.py`](#28-infitransengineorchestratorpy)
17. [`infitrans/engine/pairing.py`](#215-infitransenginepairingpy)
18. [`infitrans/engine/prompt_router.py`](#29-infitransengineprompt_routerpy)
19. [`infitrans/engine/reconstructor/__init__.py`](#31-infitransenginereconstructor__init__py)
20. [`infitrans/engine/reconstructor/_common.py`](#32-infitransenginereconstructor_commonpy)
21. [`infitrans/engine/reconstructor/_ooxml.py`](#33-infitransenginereconstructor_ooxmlpy)
22. [`infitrans/engine/reconstructor/docx.py`](#34-infitransenginereconstructordocxpy)
23. [`infitrans/engine/reconstructor/epub.py`](#39-infitransenginereconstructorepubpy)
24. [`infitrans/engine/reconstructor/pdf_text.py`](#35-infitransenginereconstructorpdf_textpy)
25. [`infitrans/engine/reconstructor/plaintext.py`](#36-infitransenginereconstructorplaintextpy)
26. [`infitrans/engine/reconstructor/pptx.py`](#37-infitransenginereconstructorpptxpy)
27. [`infitrans/engine/reconstructor/xlsx.py`](#38-infitransenginereconstructorxlsxpy)
28. [`infitrans/engine/regenerate.py`](#210-infitransengineregeneratepy)
29. [`infitrans/engine/system1.py`](#216-infitransenginesystem1py)
30. [`infitrans/engine/translator.py`](#211-infitransenginetranslatorpy)
31. [`infitrans/engine/verify.py`](#212-infitransengineverifypy)
32. [`infitrans/engine/vision.py`](#213-infitransenginevisionpy)
33. [`infitrans/engine/xliff.py`](#214-infitransenginexliffpy)
34. [`infitrans/languages.py`](#16-infitranslanguagespy)
35. [`infitrans/llm/__init__.py`](#41-infitransllm__init__py)
36. [`infitrans/llm/base.py`](#42-infitransllmbasepy)
37. [`infitrans/llm/factory.py`](#43-infitransllmfactorypy)
38. [`infitrans/llm/model_router.py`](#44-infitransllmmodel_routerpy)
39. [`infitrans/llm/openai_compat.py`](#45-infitransllmopenai_compatpy)
40. [`infitrans/logging_config.py`](#17-infitranslogging_configpy)
41. [`infitrans/ollama/__init__.py`](#51-infitransollama__init__py)
42. [`infitrans/ollama/client.py`](#52-infitransollamaclientpy)
43. [`infitrans/ollama/exceptions.py`](#53-infitransollamaexceptionspy)
44. [`infitrans/ollama/model_manager.py`](#54-infitransollamamodel_managerpy)
45. [`infitrans/utils/__init__.py`](#61-infitransutils__init__py)
46. [`infitrans/utils/encoding.py`](#62-infitransutilsencodingpy)
47. [`infitrans/utils/file_detect.py`](#63-infitransutilsfile_detectpy)
48. [`infitrans/utils/language_detect.py`](#64-infitransutilslanguage_detectpy)
49. [`infitrans/utils/safe_xml.py`](#65-infitransutilssafe_xmlpy)
