# InfiTransCLI System Architecture

This document provides a comprehensive technical breakdown of the architecture, design patterns, and engineering mechanisms powering `InfiTransCLI`.

---

## 1. Executive Architecture Overview

`InfiTransCLI` is an air-gapped, local-first document localization engine designed to translate structured enterprise documents and ebooks across **13 file formats** while guaranteeing **zero layout corruption, byte-level file integrity, and immune XML security** (operating 100% via CLI and Skills).

```mermaid
graph TD
    subgraph "CLI Ingestion & Routing"
        Input[Document: docx, xlsx, pptx, epub, pdf, png, jpg, md, txt, csv] --> CLI[infitrans/cli.py]
        CLI --> Config[infitrans/config.py: Pure .env & Settings]
        CLI --> Log[infitrans/logging_config.py: Dev / JSON]
        CLI --> Orch[infitrans/engine/orchestrator.py]
    end

    subgraph "Processing Decision Gate"
        Orch --> FileDetect[infitrans/utils/file_detect.py]
        FileDetect -->|Office / EPUB / Text| DeterministicFlow[Deterministic OOXML / EPUB OCF / Plaintext Engine]
        FileDetect -->|PDF / Image| VisionFlow[Dual-Lane Vision Engine]
    end

    subgraph "Deterministic Pipeline"
        DeterministicFlow --> Ext[infitrans/engine/extractor.py]
        Ext --> SafeXMLIn[infitrans/utils/safe_xml.py: DTD Guard & 64MB Limit]
        Ext --> Trans[infitrans/engine/translator.py: Batching & RALPH Loop]
        Trans --> Recon[infitrans/engine/reconstructor/: docx, xlsx, pptx, epub, plaintext]
        Recon --> SafeXMLOut[infitrans/utils/safe_xml.py]
        Recon --> OOXMLUtils[infitrans/engine/reconstructor/_ooxml.py]
    end

    subgraph "Dual-Lane Vision Pipeline"
        VisionFlow --> Classify[infitrans/engine/classify.py: choose_lane]
        Classify -->|Born-Digital Vector PDF| MeasureLane[infitrans/engine/vision.py: Measure Lane]
        Classify -->|Raster Scan / Flat Image| RegenLane[infitrans/engine/regenerate.py: Regenerate Lane]
        RegenLane --> Facts[infitrans/engine/facts.py: NumPy Facts]
        RegenLane --> FlatAssets[infitrans/engine/flatassets.py: Connected Components]
        RegenLane --> Chromium[Headless Chromium: CLI Spawn]
    end

    subgraph "Intelligence & Persistence Layer"
        Trans --> Router[infitrans/llm/model_router.py: Cascading Priority]
        Trans --> PRouter[infitrans/engine/prompt_router.py: Super-Prompt Assembler]
        Trans --> Cache[(Local SQLite WAL: ~/.infitrans/cache.db)]
        Trans --> LLMFact[infitrans/llm/factory.py]
        LLMFact --> Ollama[Local Ollama: /api/generate]
        LLMFact --> Cloud[OpenAI / OpenRouter / Gemini / Claude]
    end

    subgraph "Quality Verification Gate"
        Recon --> Verify[infitrans/engine/verify.py: 5 Model-Free Checks]
        MeasureLane --> Verify
        Chromium --> Verify
        Verify --> Metric[infitrans/engine/layout_metric.py: Visual Similarity]
        Orch --> Conf[infitrans/engine/confidence.py: Heuristic Scorer]
        Orch --> XLF[infitrans/engine/xliff.py: XLIFF 1.2 / 2.1 CAT Sync]
    end
```

---

## 2. Deterministic OOXML & EPUB OCF Pipeline

### 2.1. The Anti-Pattern of High-Level Office Libraries
Standard Python document processing tools such as `python-docx` and `openpyxl` are built for programmatic document *generation*, not lossless round-trip *translation*. When loaded into these libraries and resaved, documents suffer severe structural degradation:
- **`python-docx`**: Completely drops alternate content choices (`<mc:AlternateContent>`), legacy VML vector shapes, SmartArt layouts, canvas containers, and customized relationship IDs.
- **`openpyxl`**: Drops embedded macro code (`vbaProject.bin`), chart formatting subtrees, drawingML coordinate spaces, and Japanese phonetic guides (`<rPh>`). Output spreadsheets frequently experience a 30% to 50% drop in file size, stripping critical corporate branding and formatting.

### 2.2. Native Zip Member Manipulation Model
`InfiTransCLI` operates directly on the ZIP archive container defined by ECMA-376:
1. **Unmodified Member Passthrough**: All non-textual files—including images (`word/media/*`), themes (`word/theme/*`), style dictionaries (`word/styles.xml`), content type maps (`[Content_Types].xml`), and relationship graphs (`word/_rels/*`)—are streamed byte-for-byte from the input ZIP to the output ZIP without decompression.
2. **Selective In-Memory Parsing**: Only XML members known to contain translatable text are extracted, parsed into in-memory ElementTree nodes, updated, and re-serialized.

```mermaid
sequenceDiagram
    autonumber
    participant ZIP as Source Document (ZIP)
    participant Ext as extractor.py
    participant SXML as safe_xml.py
    participant Trans as translator.py (LLM)
    participant Recon as reconstructor/*.py
    participant OutZIP as Translated Output (ZIP)

    ZIP->>Ext: Read archive member list
    loop For each member
        alt Non-text member (media, themes, styles)
            Ext-->>Ext: Skip extraction
        else Translatable member (document.xml, slides, sheets)
            Ext->>SXML: safe_read_zip_member(zf, name)
            SXML-->>Ext: Bounded XML bytes (<64MB)
            Ext->>Ext: Extract text runs & wrap with inline <tagN>
        end
    end

    Ext->>Trans: Batch translatable segments
    Trans->>Trans: LLM Translation + RALPH retry verification
    Trans-->>Recon: Translated segments with preserved <tagN>

    ZIP->>Recon: Stream members from source archive
    loop For each member
        alt Non-text member
            Recon->>OutZIP: Byte-for-byte copy (uncompressed passthrough)
        else Translatable member
            Recon->>SXML: safe_read_zip_member(zf, name)
            Recon->>Recon: register_document_namespaces(buffer)
            Recon->>Recon: replace_paragraph_runs(root, tmap)
            Recon->>Recon: _fix_run_boundaries() [Space injection]
            Recon->>Recon: preserve_xml_declaration(modified_root, original)
            Recon->>OutZIP: Write reconstructed XML member
        end
    end
```

### 2.3. Tag Serialization and Formatting Preservation
Inline rich text styling (bold, italic, colors, superscripts) is maintained within sentences using numbered semantic markers:
- The extractor walks paragraph runs (`<w:r>`). Runs exhibiting formatting differences (`<w:rPr>`) are encapsulated: `<tag1>formatted text</tag1>`.
- Plain runs remain untouched.
- If a segment contains more than 8 inline tags (`MAX_INLINE_TAGS = 8`), tags are stripped at extraction time and the text is chunked at sentence boundaries. This protects the LLM from hallucinating or misplacing formatting markers under excessive token complexity.
- During reconstruction, `deserialize_tags_to_xml` splits the LLM output along `(</?tag\d+>)`, instantiates clean XML run elements, and copies the original formatting properties (`rPr`) onto each translated sub-run.

### 2.4. XML Declaration & Namespace Defense (`_ooxml.py`)
Office applications (Microsoft Word, Excel, PowerPoint) reject documents or show corruption alerts if XML namespaces are altered into generic prefixes like `ns0:` or `ns1:`:
- `register_document_namespaces(buffer)`: Before invoking `xml.etree.ElementTree.fromstring`, the module scans the raw XML prolog for `xmlns:prefix="..."` declarations and dynamically registers all document prefixes.
- `preserve_xml_declaration(modified_root, original_buffer)`: ElementTree's `tostring` strips original XML declarations and prologs. InfiTrans serializes the ElementTree, extracts the exact original `<?xml ...?>` header and root opening tag from the source buffer, hoists newly introduced namespaces, and restores the original self-closing tag syntax (`/>` without leading spaces).

### 2.5. Word Boundary Space Repair (`_fix_run_boundaries`)
When translating from scripts that do not use inter-word spaces (such as Japanese, Chinese, or Thai) into Latin-based languages (English, Vietnamese, Spanish), text split across multiple formatting runs frequently suffers from "word joining" defects (e.g. `System` and `Architecture` joining into `SystemArchitecture`).
- `_fix_run_boundaries` inspects adjacent text runs. If the preceding run ends with an alphanumeric character and the subsequent run starts with an alphanumeric character, a space character is injected and the run is marked with `xml:space="preserve"`.

### 2.6. Format-Specific Reconstructor Innovations

| Format | Module | Critical Mechanisms |
| :--- | :--- | :--- |
| **DOCX** | `docx.py` | Modifies `document.xml`, headers, footers, footnotes, endnotes, and comments. Explicitly ignores hyperlink citation noise (`id(r) in hyperlink_run_ids`) and footnote citation numbers (`[1]`, `[2]`). Injects boundary spaces between runs (`_fix_run_boundaries`) for Latin/Vietnamese text. |
| **XLSX** | `xlsx.py` | 1. Pre-pass builds old→new sheet name map, enforcing Excel's 31-character limit and sanitizing forbidden characters (`\/?*[]:`).<br>2. Updates formula sheet references in cell formulas and chart drawings, adding single quotes where needed (`'New Sheet'!A1`).<br>3. Strips Japanese phonetic annotations (`<rPh>`, `<phoneticPr>`) from `sharedStrings.xml`.<br>4. Recomputes `<sst>` `count` and `uniqueCount` attributes.<br>5. Patches Japanese fonts to Latin fonts in styles.<br>6. Deletes `xl/calcChain.xml` to force Excel to recalculate all formula cells cleanly upon loading. |
| **PPTX** | `pptx.py` | Modifies slides (`ppt/slides/slide*.xml`), slide layouts, slide masters, and presentation XML. Preserves table cells, text boxes, and SmartArt containers. |
| **EPUB 2 & 3** | `epub.py` | 1. Parses `META-INF/container.xml` and OPF 2.0/3.0 package manifests (`extract_epub` / `reconstruct_epub`).<br>2. Translates spine XHTML chapters, OPF `dc:title`, NCX `navLabel/text`, and EPUB 3 `<nav epub:type="toc">` while preserving inline formatting (`<em>`, `<strong>`, `<span>`, `<a>`, `<sub>`, `<sup>`, `<code>`) via `<tagN>`.<br>3. Strips Japanese `<ruby>`/`<rt>`/`<rp>` furigana annotations cleanly while keeping base `<rb>` characters.<br>4. Adapts Japanese vertical `rtl` layout (`page-progression-direction="rtl"`, `writing-mode: vertical-rl` / `-epub-writing-mode`) to horizontal `ltr` when translating into horizontal target scripts, updating `dc:language` and `xml:lang`.<br>5. Rebuilds OCF-compliant `.epub` archives with `mimetype` (`application/epub+zip`) written as the uncompressed first ZIP entry (`ZIP_STORED`, zero extra field) and byte-for-byte media/font/cover passthrough. |
| **Plaintext / MD / CSV** | `plaintext.py` | 1. Markdown table cells extracted individually (`table_cell`) so table pipes (`\|`) are never exposed to LLM corruption.<br>2. 4-pass algorithmic ASCII box reshape: measures visual width using `wcwidth`, resizes inner boxes, realigns vertical connectors (`▲`, `▼`, `┬`, `┴`), and expands outer container borders without altering diagram structure. |
| **PDF Text** | `pdf_text.py` | Fallback writer grouping translated segments by `page[N]:line[M]`. Generates structured UTF-8 text with page breaks, avoiding mojibake or binary pass-through. |

---

## 3. XML Safety Mechanisms (`safe_xml.py`)

### 3.1. Threat Model & Vulnerabilities
Document translation systems process untrusted files from external users. XML-based packages (`.docx`, `.xlsx`, `.pptx`, `.epub`, `.xlf`) are vulnerable to severe denial-of-service (DoS) and memory exhaustion vectors:
1. **Billion Laughs Attack (Exponential Entity Expansion)**: A tiny 1KB XML document defines nested entities expanding exponentially in memory (e.g. `&lol9;` expanding to gigabytes), causing instantaneous out-of-memory crashes.
2. **Zip Bomb Attack (Decompression Bomb)**: A multi-kilobyte zip file containing gigabytes of repeated zeroes or recursive compression, freezing disk and RAM upon inflation.
3. **External Entity Disclosure (XXE)**: While Python's standard `xml.etree.ElementTree` does not resolve external entities (SSRF/file disclosure are not reachable), internal entity expansion is fully resolved by default.

### 3.2. Defense-in-Depth Implementation

```python
MAX_XML_BYTES = 64 * 1024 * 1024  # 64 MB uncompressed member limit
_PROLOG_SCAN_BYTES = 64 * 1024    # 64 KB prolog scan window
_DOCTYPE_RE = re.compile(rb"<!DOCTYPE", re.IGNORECASE)
```

1. **Zero-Cost DTD Rejection**: Entity expansion requires a `<!DOCTYPE ... [ <!ENTITY ... > ]>` declaration. Conforming ECMA-376 OOXML documents and OASIS XLIFF (1.2/2.1) documents never use or permit DTDs. Scanning the first 64KB prolog for `<!DOCTYPE` costs sub-millisecond execution time and completely eliminates the attack surface.
2. **Comment and CDATA Tolerance**: If `<!DOCTYPE` bytes appear inside an XML comment (`<!-- ... -->`) or a CDATA block (`<![CDATA[ ... ]]>`), they are recognized as harmless textual content and allowed.
3. **Dual-Gate Zip Decompression Protection (`safe_read_zip_member`)**:
   - *Gate 1 (Central Directory Check)*: Inspects `info.file_size` declared in the zip header. If declared uncompressed size exceeds 64 MB, it is rejected immediately before allocating memory.
   - *Gate 2 (Bounded Stream Inflation)*: An attacker can forge the zip directory to declare a small size while packing a massive stream. The function reads at most `MAX_XML_BYTES + 1` bytes from the stream. If more than 64 MB is returned, decompression is aborted immediately with an `UnsafeXMLError`.

---

## 4. Dual-Lane Vision Pipeline Architecture

### 4.1. Lane Decision Rationale (`classify.py`)
Document translation cannot treat all visual documents identically:
- **Measure Lane (`vision.py`)**: For born-digital vector PDFs. Extracts exact glyph positions, font sizes, and bounding boxes from the PDF stream. The LLM is queried *only* for translated text; original vector artwork, logos, and layout boxes survive byte-for-byte.
- **Regenerate Lane (`regenerate.py`)**: For raster images (PNG, JPG) and scanned PDFs without a text layer. The LLM rebuilds the page as HTML/CSS, guided by model-free measured geometric facts and harvested visual assets.

```mermaid
graph TD
    Input[Input Document: PDF or Image] --> Classify{classify.py: choose_lane}
    Classify -->|Image or Scanned PDF| RegLane[Regenerate Lane: regenerate.py]
    Classify -->|Born-Digital PDF with Text Layer| MeasLane[Measure Lane: vision.py]

    subgraph "Measure Lane Pipeline"
        MeasLane --> GroundPDF[Grounding: ground_pdf_page]
        GroundPDF --> Cluster[Reading Order & Clustering]
        Cluster --> VPrompt[Vision LLM: Prompt with IDs only]
        VPrompt --> Typeset[Typesetting & Collision Resolution]
        Typeset --> Redact[Redact Original Glyphs & Draw New Text]
    end

    subgraph "Regenerate Lane Pipeline"
        RegLane --> Harvest[harvest_assets / flatassets.py]
        RegLane --> Facts[facts.py: Measure NumPy Layout Facts]
        Facts --> HTMLPrompt[Vision LLM: Generate Clean HTML/CSS]
        HTMLPrompt --> Pin[pin_flat_assets / composite_assets]
        Pin --> Chrome[Headless Chromium: Render to PDF/PNG]
    end

    Redact --> Verify[verify.py: 5 Model-Free Checks]
    Chrome --> Verify
```

### 4.2. Measure Lane Architecture (`vision.py`)
1. **Grounding Without OCR**: For born-digital PDFs, PyMuPDF extracts text spans with bounding boxes, font sizes, and RGB colors. For raster scans, morphology and connected components locate ink blocks without recognizing characters.
2. **Text Reading via Vision LLM**: The vision model (e.g. `gemma4:31b-cloud`) receives the page crop and a numbered unit list (`{1: "...", 2: "..."}`). The model returns a strictly formatted JSON mapping unit IDs to translated text.
3. **Typesetting & Collision Prevention (`typeset_page`)**:
   - Measures target text width against bounding box bounds.
   - Dynamically scales down font size (down to 70%) if the translated target language expands.
   - Typesets replacement text directly into the measured box using the resolved Unicode font (`resolve_font()`).
   - Erases source glyphs by drawing background-matching rectangles over original coordinates.

### 4.3. Regenerate Lane Architecture (`regenerate.py`)
1. **Asset Harvesting (`harvest_assets` & `flatassets.py`)**: Embedded raster images (logos, photos) are extracted and converted to base64 data URIs. Full-bleed background scans (>90% page coverage) are deliberately ignored to avoid repainting untranslated text.
2. **Model-Free Fact Extraction (`facts.py`)**: Uses plain NumPy to measure:
   - Page background color from the 12px perimeter frame.
   - Full-width horizontal color bands (headers, footers) with edge-coverage checks.
   - Content column left/right margins.
   - White card container counts and coordinates.
3. **HTML Synthesis & Chromium Rendering**:
   - LLM receives page facts and generates self-contained HTML/CSS.
   - Harvested assets are composited via absolute positioning.
   - Headless Chromium (`resolve_browser()`) renders the HTML to PDF or PNG using `--force-device-scale-factor` to guarantee output dimensions match the input file exactly.

### 4.4. Verification & Scorer Suite (`verify.py`, `layout_metric.py`)
Post-translation verification operates as a comprehensive 11-check gate combining 5 mandatory model-free baseline checks with up to 6 conditional format/engine checks:

#### Mandatory Baseline Checks (Always Executed)
1. `check_geometry`: Page count and width/height dimensions must match within 2pt tolerance.
2. `check_residue`: Source language script residue must not exceed 2% threshold.
3. `check_assets`: Asserts that all harvested logos, diagrams, and raster marks were re-placed in the output.
4. `check_layout`: Scores visual structural similarity using 4 sub-signals via `layout_metric.py`:
   - Full-width color-band recovery (weight 0.40).
   - Horizontal-extent percentiles (weight 0.25).
   - Column ink profiles (weight 0.20).
   - Deficit-only saturated hue mass (weight 0.15).
5. `check_divergence`: Asserts that the translated output has diverged from the source (>2% changed), catching untranslated copies that would otherwise pass layout checks.

#### Conditional Checks (Dynamically Triggered)
6. `check_pdf_metadata`: Verified if source/target PDF contains metadata properties or table of contents bookmarks.
7. `check_dom_audit`: Verified if DOM audit metrics are present (flags CSS layout overflow `overflow_y_px > 0` or overlap pairs `overlap_pairs > 0`).
8. `check_text_vector_collision`: Verified if vector stroke geometry intersects text bounding boxes.
9. `check_text_overlap`: Verified if multi-line text blocks exist in PDF outputs to detect overlapping bounding boxes.
10. `check_pdf_rhythm`: Verified for all PDF documents (`.pdf`), measuring vertical cadence, line-height consistency, and baseline spacing harmony against the source.
11. `check_visual_qa`: Verified when the multimodal System-1 engine (`OpenJev` or `Laya`) is active, comparing source and translated page images in a single forward pass for semantic and visual fidelity.

#### EPUB OCF Verification (`verify_epub`)
For `.epub` outputs, `verify_epub` validates Open Container Format (OCF) and structural compliance:
1. Uncompressed `mimetype` first-entry `ZIP_STORED` header (`application/epub+zip`) with empty extra fields.
2. Valid `META-INF/container.xml` pointing to a parseable OPF package document.
3. OPF manifest and spine item integrity across all referenced chapters and assets.
4. XML/XHTML well-formedness of every spine chapter and TOC document, plus target script residue validation.

---

## 5. LLM Cascading Model Router & Caching

### 5.1. Model Routing Resolution Cascade
The `ModelRouter` scans environment variables for dynamic model overrides. Variables are case-insensitive and hyphens in language codes are normalized to underscores (e.g. `zh-TW` $\rightarrow$ `ZH_TW`).

```mermaid
graph TD
    Start[Request: source_lang, target_lang, domain] --> C1{MODEL_SRC_TGT_DOMAIN?}
    C1 -->|Found| Use1[Use Pair + Domain Override]
    C1 -->|Not Found| C2{MODEL_SRC_TGT?}
    C2 -->|Found| Use2[Use Language Pair Override]
    C2 -->|Not Found| C3{MODEL_SRC?}
    C3 -->|Found| Use3[Use Source Language Override]
    C3 -->|Not Found| C4{MODEL_DOMAIN_xxx?}
    C4 -->|Found| Use4[Use Domain Profile Override]
    C4 -->|Not Found| Fallback[Fallback to global MODEL]
```

**Resolution Priority Hierarchy**:
1. `MODEL_{SOURCE}_{TARGET}_{DOMAIN}` (e.g. `MODEL_JA_VI_LEGAL=gemma4:31b-legal`)
2. `MODEL_{SOURCE}_{TARGET}` (e.g. `MODEL_JA_VI=gemma4:e4b-ja-vi`)
3. `MODEL_{SOURCE}` (e.g. `MODEL_JA=gemma4:ja-generic`)
4. `MODEL_DOMAIN_{DOMAIN}` (e.g. `MODEL_DOMAIN_MEDICAL=med-gemma:v2`)
5. Global `MODEL` (default: `gemma4:12b` or defined in `.env`)

### 5.2. Context Assembly: The PromptRouter Super-Prompt
`PromptRouter` synthesizes system prompts dynamically from **41 discrete Markdown prompt and skill files** residing in `infitrans/prompts/`:
- **Domain Prompts** (`skills/domains/*.md`): Industry-specific personas, forbidden translations, style guidelines.
- **Source Language Quirks** (`skills/languages/source/*.md`): Addressing script-specific nuances (e.g. Japanese polite keigo forms, particle ambiguities).
- **Target Language Style Guides** (`skills/languages/target/*.md`): Punctuation conventions, spacing rules, capitalization guidelines across all 15 target languages.
- **Format Directives** (`rules/formats/{ooxml,epub,plaintext}.md`): Enforces preservation of inline `<tagN>` markers, EPUB XHTML/TOC semantics (`epub.md`), and strict `|||` batch delimiter output.

### 5.3. RALPH Recovery Loop
When translating batches using the `|||` delimiter, LLMs occasionally merge segments, hallucinate tags, or leak source language residue:
1. `_validate_tags`: Asserts that every `<tagN>` present in the source segment appears exactly in the translation.
2. `_has_source_leak`: Verifies that source script characters do not contaminate the target segment (ignoring whitelisted technical terms).
3. If validation fails or segment count does not match, the RALPH loop falls back to **1-by-1 translation retry** (up to 3 attempts) with escalating warning prompts. Only verified segments are committed to the translation cache.

### 5.4. Thread-Safe WAL SQLite Caching (`cache.py`)
- **Location**: `~/.infitrans/cache.db`
- **Key Generation**: Deterministic SHA-256 hash of null-byte separated arguments:
  $$\text{Key} = \text{SHA256}(\text{source\_text} \parallel \text{source\_lang} \parallel \text{target\_lang} \parallel \text{model} \parallel \text{domain})$$
- **Concurrency & WAL Mode**: SQLite is configured with `PRAGMA journal_mode=WAL` and `PRAGMA synchronous=NORMAL`. Database connections are pooled per thread via `threading.local()`, preventing memory corruption under multi-threaded async batch execution.
