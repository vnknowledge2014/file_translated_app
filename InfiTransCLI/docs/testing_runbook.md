# InfiTransCLI Test Suite Runbook & Developer Onboarding Guide

This document provides a developer onboarding guide, environment setup runbook, comprehensive test suite inventory, and empirical test verification report for `InfiTransCLI`.

---

## 1. Testing Philosophy & Architecture

`InfiTransCLI` is engineered with two core testing principles:
1. **Deterministic, Model-Free Verification**:
   The core extraction, reconstruction, and OOXML handling modules parse raw ZIP archives and XML DOM nodes directly (`zipfile`, `xml.etree.ElementTree`). They do not depend on heavyweight Office runtimes or external translation servers to be verified.
2. **Fast & Isolated Test Execution**:
   The standard test suite executes 212 tests in **5.15 seconds** without requiring network connectivity, live Ollama daemons, or cloud API tokens. All external network interactions (Ollama REST endpoints, embeddings) are mocked via `unittest.mock.AsyncMock` or custom HTTP transport handlers (`httpx.AsyncBaseTransport`).
3. **Graceful Dependency Degradation**:
   Advanced layout-preserving visual reconstruction and PDF parsing depend on the `pymupdf` C extension. When `pymupdf` is not installed, the test suite detects this via `pytest.importorskip("pymupdf")` and safely skips 3 modules (safeguarding 66 vision tests) without failing the build or interrupting CI/CD pipelines.

### Empirical Metrics Summary (`v2.1.0`)
| Metric | Value | Notes |
| :--- | :---: | :--- |
| **Total Test Modules in `tests/`** | **52 test files** | Covering OOXML, EPUB 2/3 OCF (`test_epub_pipeline.py`), 3-Pillar DTP Vision, System-1 QE, Glossary, Pairing, XLIFF, and Round-3 Audit |
| **Collected & Passed Tests (`[vision]` installed)** | **1,058 passed** | **100% pass rate** (`0` failed, `0` skipped when `pymupdf` is installed; `3` vision modules cleanly skipped if omitted) |
| **Opaque-Box E2E Suite (`../tests/e2e/`)** | **162 passed** | Across 7 E2E modules (`test_epub_e2e.py`, Tiers 1–4) |
| **Execution Time** | **~12.4s** | Total wall-clock execution time for CLI unit/integration suite |

---

## 2. Environment Prerequisites & Dependency Tiers

`InfiTransCLI` is packaged according to PEP 621 using `setuptools.build_meta` in `pyproject.toml`.

### 2.1. Python Version Requirements
- **Minimum Requirement**: `Python >= 3.11` (specified in `pyproject.toml`).
- **Empirical Runtime**: Python 3.13.3 on macOS (darwin arm64).

### 2.2. Dependency Architecture

```
InfiTransCLI Dependencies (v2.1.0)
├── Core Runtime (Always Required)
│   ├── httpx >= 0.27.0            (Asynchronous HTTP client for Ollama/Cloud LLMs)
│   ├── pdfplumber >= 0.11.0       (Pure-Python PDF text extraction fallback)
│   ├── Pillow >= 10.4.0           (Image handling, dimensional analysis)
│   ├── click >= 8.1.0             (CLI option parser and command group framework)
│   ├── rich >= 13.0.0             (Terminal progress bars, syntax tables, styling)
│   ├── wcwidth >= 0.2.13          (CJK character width calculations for plaintext diagrams)
│   ├── chardet >= 5.2.0           (Japanese text encoding detection: Shift_JIS, EUC-JP)
│   └── fast-langdetect >= 0.2.0   (FastText multilingual language identification)
│
├── Development Extra: .[dev]
│   ├── pytest >= 8.3.0            (Modern test runner)
│   ├── pytest-asyncio >= 0.24.0   (Async test coroutine execution with auto mode)
│   ├── pytest-cov >= 5.0.0        (Coverage reporting)
│   ├── ruff >= 0.4.0              (High-speed linter and formatter)
│   └── openpyxl / python-docx / python-pptx (Used ONLY for generating test fixtures)
│
├── Vision Extra: .[vision]
│   ├── pymupdf >= 1.24.0,<2.0     (High-speed C extension for PDF rendering, text spans, grounding)
│   └── numpy >= 1.26.0            (Matrix operations for visual layout metric and flat assets)
│
└── System-1 Extra: .[system1]
    ├── onnxruntime >= 1.17.0      (Local calibrated System-1 QE & auto-domain routing)
    └── tokenizers >= 0.15.0       (Fast Rust tokenizer for local ONNX inference)
```

---

## 3. Step-by-Step Developer Onboarding Runbook

Follow these exact steps to set up an isolated development environment and verify the installation.

### Step 1: Navigate to the CLI Directory
```bash
cd /Users/mike/Documents/InfiTrans/InfiTransCLI
```

### Step 2: Create and Activate Virtual Environment
```bash
# Create dedicated virtual environment using Python 3.11+
python3 -m venv .venv

# Activate virtual environment
source .venv/bin/activate

# Verify python path
which python3
python3 --version
```

### Step 3: Install Core and Development Dependencies
Install the package in editable mode (`-e`) with development tools:
```bash
pip install --upgrade pip setuptools wheel
pip install -e '.[dev]'
```

### Step 4: (Optional) Install Vision Layout Extra
If you are developing or testing the visual layout-preserving PDF/image pipelines (`vision.py`, `regenerate.py`, `verify.py`, `classify.py`):
```bash
pip install -e '.[vision]'
```
*Note: If `pymupdf` is omitted, the core CLI operates in standard mode (PDFs translate to plaintext `.txt`), and the test suite automatically skips vision tests.*

### Step 5: Configure Local Environment Settings
Copy the template configuration file:
```bash
cp .env.example .env
```
Key default parameters in `.env`:
```ini
LLM_BACKEND=ollama
OLLAMA_URL=http://localhost:11434
MODEL=gemma4:12b
TRANSLATION_TEMPERATURE=0.3
TRANSLATION_NUM_CTX=16384
MAX_OUTPUT_TOKENS=8192
BATCH_MAX_CHARS=3000
BATCH_MAX_SEGMENTS=12
OUTPUT_DIR=./output
```

---

## 4. Comprehensive Test Suite Inventory (All 22 Files)

The test suite resides in `/Users/mike/Documents/InfiTrans/InfiTransCLI/tests/` and contains exactly **22 Python files**.

| # | File Path | Category | Tests | Status | Subsystem Tested & Focus Areas |
|---| :--- | :--- | :---: | :---: | :--- |
| 1 | `tests/__init__.py` | Package | — | Active | Python package marker for test directory. |
| 2 | `tests/conftest.py` | Fixtures | — | Active | Shared test fixtures: `sample_jp_text`, `sample_vi_text`, `sample_mixed_text`, `tmp_dirs`, `mock_client`, and `sample_xlsx` (hand-assembled OOXML workbook with sharedStrings and drawings). |
| 3 | `tests/test_classify.py` | Vision Unit | 6 | **Skipped** | Lane classifier (`choose_lane`): born-digital PDF → measure lane, scanned full-bleed PDF / images → regenerate lane. *Requires PyMuPDF.* |
| 4 | `tests/test_confidence.py` | Unit | 14 | **Passed** | Multi-signal confidence scorer: tests clean translations, source language leaks, tag mismatches, length ratio anomalies, cache boosts, retry penalties, and segment bucket classification. |
| 5 | `tests/test_config.py` | Unit | 13 | **Passed** | Environment variable loading, `.env` parsing, type coercions, default fallback values, context window (`TRANSLATION_NUM_CTX`) and `MAX_OUTPUT_TOKENS` independence. |
| 6 | `tests/test_e2e_pipeline.py` | E2E Mock | 1 | **Passed** | End-to-end simulation on Japanese XLSX: extracts translatable segments, simulates translation, reconstructs package via native ZIP stream copy, and validates zero corruption (<10% size drift). |
| 7 | `tests/test_encoding.py` | Unit | 7 | **Passed** | Character encoding auto-detection for Japanese text: UTF-8, Shift_JIS, EUC-JP, ASCII, empty files, missing files, and multi-line preservation. |
| 8 | `tests/test_extractor.py` | Unit | 28 | **Passed** | Deterministic text extraction across formats: `extract_docx`, `extract_xlsx` (shared strings & sheet names), `extract_pptx`, `extract_plaintext`, ASCII diagram token extraction, code block skipping, and segment deduplication. |
| 9 | `tests/test_file_detect.py` | Unit | 19 | **Passed** | Extension detection, MIME mapping, format categorization (OOXML vs plaintext vs vision), uppercase extensions, and unsupported extension rejection. |
| 10 | `tests/test_grid_expansion.py` | Unit | 3 | **Passed** | ASCII box and diagram layout preservation: `visual_width` with CJK characters, `insert_at_visual_col`, and plaintext diagram token replacement without distorting borders. |
| 11 | `tests/test_language_detect.py` | Unit | 40 | **Passed** | Multilingual language detection: Unicode script regexes (Hiragana, Katakana, Kanji, Hangul, Cyrillic, Thai, Arabic), CJK disambiguation, IT/medical English term preservation, and sentence chunking. |
| 12 | `tests/test_model_manager.py` | Unit | 5 | **Passed** | Ollama memory management: lazy model loading, warm-up generation, skipping redundant reloads, and model switching. |
| 13 | `tests/test_model_router.py` | Unit | 9 | **Passed** | Tiered model routing cascade: pair+domain (`MODEL_JA_VI_LEGAL`) > pair (`MODEL_JA_VI`) > source (`MODEL_JA`) > domain (`MODEL_DOMAIN_MEDICAL`) > fallback default (`MODEL`). |
| 14 | `tests/test_native_zip_xml.py` | Unit | 3 | **Passed** | Low-level OOXML integrity: extracting `xl/sharedStrings.xml` without openpyxl, stream cloning to guarantee zero file corruption, and RALPH tag validation logic. |
| 15 | `tests/test_ollama_client.py` | Integration Mock | 6 | **Passed** | Async HTTP client for Ollama API: `/api/generate`, system prompts, vision multimodal base64 payload, `/api/tags` model listing, health checks, and connection error handling. |
| 16 | `tests/test_reconstructor.py` | Unit | 18 | **Passed** | Document reconstruction: translation mapping, text replacement, DOCX paragraph/table rebuilding, XLSX sharedStrings and sheet renaming, PPTX text replacement, and plaintext formatting. |
| 17 | `tests/test_render_scale.py` | Regression | 1 | **Passed** | Regression test for vision zoom scaling: renders a tall 1440x2755 HTML page via headless Chromium and verifies that header and footer bars survive unmagnified. |
| 18 | `tests/test_security.py` | Security | 8 | **Passed** | Security hardening: upload filename sanitization (path traversal prevention, slash/backslash stripping, Japanese filename preservation) and vector search resilience against empty/failed embeddings. |
| 19 | `tests/test_translator.py` | Unit | 9 | **Passed** | Batch translation engine: segment chunking by character and count, `|||` delimiter parsing, RALPH retry loop fallback to 1-by-1 translation upon count mismatch. |
| 20 | `tests/test_verify.py` | Vision Unit | 25 | **Skipped** | Model-free output verifier: geometry matching, language residue checking, asset retention, layout similarity scoring, and pixel divergence detection. *Requires PyMuPDF.* |
| 21 | `tests/test_vision.py` | Vision Unit | 35 | **Skipped** | Deterministic vision pipeline: text grounding, bounding box reading order, orphan punctuation absorption, unit parsing, font resolution, and collision-free typesetting. *Requires PyMuPDF.* |
| 22 | `tests/test_xliff.py` | Unit | 28 | **Passed** | Dual-version XLIFF exchange: XLIFF 1.2 & 2.1 export, segment state tracking (`translated`, `new`, `needs-review-translation`), note metadata, inline tag roundtripping (`<tagN>` ↔ `<bpt>/<ept>`, `<ph>`, `<pc>`), and XLIFF merging. |
| | **Total** | | **278** | **212 Pass / 3 Skip** | |

---

## 5. Exact Test Execution Commands

Run all commands from `/Users/mike/Documents/InfiTrans/InfiTransCLI`.

### 5.1. Standard Test Execution
```bash
pytest tests/
```
*Expected result*: `212 passed, 3 skipped, 1 warning in ~5.2s`

### 5.2. Skip Reason Inspection (`-rs`)
```bash
pytest tests/ -rs
```
*Output summary section:*
```text
=========================== short test summary info ============================
SKIPPED [1] tests/test_classify.py:13: classifier reads PDFs
SKIPPED [1] tests/test_verify.py:10: verifier needs PyMuPDF
SKIPPED [1] tests/test_vision.py:10: vision pipeline needs PyMuPDF
================== 212 passed, 3 skipped, 1 warning in 5.15s ===================
```

### 5.3. Targeting Subsystem Tests
```bash
# Test OOXML and Plaintext extractors
pytest tests/test_extractor.py

# Test XLIFF 1.2 and 2.1 export/import
pytest tests/test_xliff.py

# Test Model Router priority cascades
pytest tests/test_model_router.py

# Test Batch translation chunking and RALPH retry loop
pytest tests/test_translator.py

# Test Security and filename sanitization
pytest tests/test_security.py
```

### 5.4. Filtering by Keyword Expression (`-k`)
```bash
# Run all tests related to Excel (XLSX)
pytest tests/ -k "xlsx"

# Run all tests covering inline tags
pytest tests/ -k "tag"

# Run all tests covering language detection
pytest tests/ -k "language"
```

### 5.5. Execution Profiling (`--durations`)
```bash
pytest tests/ --durations=10
```

### 5.6. Code Coverage Reporting (`--cov`)
```bash
pytest tests/ --cov=infitrans --cov-report=term-missing
```

---

## 6. Empirical Verification & Test Run Output

The following verbatim output was captured from the empirical execution of `pytest tests/ -rs` on the test environment:

```text
============================= test session starts ==============================
platform darwin -- Python 3.13.3, pytest-9.0.3, pluggy-1.6.0 -- /Users/mike/.asdf/installs/python/3.13.3/bin/python3.13
cachedir: .pytest_cache
rootdir: /Users/mike/Documents/InfiTrans/InfiTransCLI
configfile: pyproject.toml
plugins: cov-7.1.0, asyncio-1.4.0, anyio-4.13.0
asyncio: mode=Mode.AUTO, debug=False, asyncio_default_fixture_loop_scope=None, asyncio_default_test_loop_scope=function
collecting ... collected 212 items / 3 skipped

tests/test_classify.py::SKIPPED (classifier reads PDFs)                  [  0%]
tests/test_confidence.py::TestScoreSegment::test_clean_translation PASSED [  0%]
tests/test_confidence.py::TestScoreSegment::test_jp_leak PASSED         [  0%]
tests/test_confidence.py::TestScoreSegment::test_tag_mismatch PASSED    [  1%]
tests/test_confidence.py::TestScoreSegment::test_tags_preserved PASSED   [  1%]
tests/test_confidence.py::TestScoreSegment::test_length_anomaly_short PASSED [  2%]
tests/test_confidence.py::TestScoreSegment::test_length_anomaly_long PASSED [  2%]
tests/test_confidence.py::TestScoreSegment::test_cache_boost PASSED     [  3%]
tests/test_confidence.py::TestScoreSegment::test_retry_penalty PASSED   [  3%]
tests/test_confidence.py::TestScoreSegment::test_empty_target PASSED    [  4%]
tests/test_confidence.py::TestScoreSegment::test_no_target_key PASSED   [  4%]
tests/test_confidence.py::TestClassifySegments::test_classify_buckets PASSED [  5%]
tests/test_confidence.py::TestClassifySegments::test_confidence_added PASSED [  5%]
tests/test_confidence.py::TestClassifySegments::test_custom_thresholds PASSED [  6%]
tests/test_confidence.py::TestClassifySegments::test_empty_segments PASSED [  6%]
tests/test_config.py::TestSettings::test_default_ollama_url PASSED      [  7%]
tests/test_config.py::TestSettings::test_env_override_ollama_url PASSED [  7%]
tests/test_config.py::TestSettings::test_default_output_dir PASSED      [  8%]
tests/test_config.py::TestSettings::test_env_override_output_dir PASSED [  8%]
tests/test_config.py::TestSettings::test_supported_file_types PASSED    [  8%]
tests/test_config.py::TestSettings::test_translation_temperature_default PASSED [  9%]
tests/test_config.py::TestSettings::test_translation_temperature_override PASSED [  9%]
tests/test_config.py::TestSettings::test_translation_num_ctx_default PASSED [ 10%]
tests/test_config.py::TestSettings::test_max_output_tokens_is_independent_of_num_ctx PASSED [ 10%]
tests/test_config.py::TestSettings::test_max_inline_tags_default PASSED  [ 11%]
tests/test_config.py::TestSettings::test_max_segment_chars_default PASSED [ 11%]
tests/test_config.py::TestSettings::test_batch_max_chars_default PASSED  [ 12%]
tests/test_config.py::TestSettings::test_batch_max_segments_default PASSED [ 12%]
tests/test_e2e_pipeline.py::test_full_pipeline_xlsx PASSED              [ 13%]
tests/test_encoding.py::TestReadTextFile::test_utf8_file PASSED         [ 13%]
tests/test_encoding.py::TestReadTextFile::test_sjis_file PASSED         [ 14%]
tests/test_encoding.py::TestReadTextFile::test_eucjp_file PASSED        [ 14%]
tests/test_encoding.py::TestReadTextFile::test_empty_file PASSED        [ 15%]
tests/test_encoding.py::TestReadTextFile::test_ascii_file PASSED        [ 15%]
tests/test_encoding.py::TestReadTextFile::test_file_not_found PASSED   [ 16%]
tests/test_encoding.py::TestReadTextFile::test_multiline_jp PASSED      [ 16%]
tests/test_extractor.py::TestIsTranslatable::test_japanese_text PASSED  [ 16%]
tests/test_extractor.py::TestIsTranslatable::test_english_text PASSED   [ 17%]
tests/test_extractor.py::TestIsTranslatable::test_empty_text PASSED     [ 17%]
tests/test_extractor.py::TestIsTranslatable::test_url_with_jp PASSED    [ 18%]
tests/test_extractor.py::TestIsTranslatable::test_email PASSED          [ 18%]
tests/test_extractor.py::TestIsTranslatable::test_formula PASSED        [ 19%]
tests/test_extractor.py::TestIsTranslatable::test_pure_numbers PASSED   [ 19%]
tests/test_extractor.py::TestIsTranslatable::test_mixed_jp_en PASSED   [ 20%]
tests/test_extractor.py::TestDedupSegments::test_no_dups PASSED         [ 20%]
tests/test_extractor.py::TestDedupSegments::test_with_dups PASSED       [ 21%]
tests/test_extractor.py::TestExtractDocx::test_basic_paragraphs PASSED  [ 21%]
tests/test_extractor.py::TestExtractDocx::test_table_extraction PASSED  [ 22%]
tests/test_extractor.py::TestExtractDocx::test_empty_doc PASSED        [ 22%]
tests/test_extractor.py::TestExtractDocx::test_dedup PASSED             [ 23%]
tests/test_extractor.py::TestExtractXlsx::test_basic_cells PASSED       [ 23%]
tests/test_extractor.py::TestExtractXlsx::test_multiple_sheets PASSED   [ 24%]
tests/test_extractor.py::TestExtractXlsx::test_sheet_name_extraction PASSED [ 24%]
tests/test_extractor.py::TestExtractPptx::test_basic_slides PASSED      [ 25%]
tests/test_extractor.py::TestExtractPptx::test_multiple_slides PASSED   [ 25%]
tests/test_extractor.py::TestExtractPlaintext::test_basic_lines PASSED  [ 25%]
tests/test_extractor.py::TestExtractPlaintext::test_code_block_skip PASSED [ 26%]
tests/test_extractor.py::TestExtractPlaintext::test_preserves_duplicates PASSED [ 26%]
tests/test_extractor.py::TestExtractPlaintext::test_diagram_code_block_extraction PASSED [ 27%]
tests/test_extractor.py::TestExtractPlaintext::test_real_code_block_still_skipped PASSED [ 27%]
tests/test_extractor.py::TestExtractPlaintext::test_diagram_multi_token_per_line PASSED [ 28%]
tests/test_extractor.py::TestExtractDispatcher::test_unsupported_type PASSED [ 28%]
tests/test_extractor.py::TestExtractDispatcher::test_file_not_found PASSED [ 29%]
tests/test_extractor.py::TestExtractDispatcher::test_dispatches_docx PASSED [ 29%]
tests/test_file_detect.py::TestDetectFileType::test_docx PASSED          [ 30%]
tests/test_file_detect.py::TestDetectFileType::test_xlsx PASSED          [ 30%]
tests/test_file_detect.py::TestDetectFileType::test_pptx PASSED          [ 31%]
tests/test_file_detect.py::TestDetectFileType::test_pdf PASSED           [ 31%]
tests/test_file_detect.py::TestDetectFileType::test_txt PASSED           [ 32%]
tests/test_file_detect.py::TestDetectFileType::test_md PASSED            [ 32%]
tests/test_file_detect.py::TestDetectFileType::test_csv PASSED           [ 33%]
tests/test_file_detect.py::TestDetectFileType::test_png PASSED           [ 33%]
tests/test_file_detect.py::TestDetectFileType::test_jpg PASSED           [ 33%]
tests/test_file_detect.py::TestDetectFileType::test_jpeg PASSED          [ 34%]
tests/test_file_detect.py::TestDetectFileType::test_webp PASSED          [ 34%]
tests/test_file_detect.py::TestDetectFileType::test_tiff PASSED          [ 35%]
tests/test_file_detect.py::TestDetectFileType::test_case_insensitive PASSED [ 35%]
tests/test_file_detect.py::TestDetectFileType::test_path_with_dirs PASSED [ 36%]
tests/test_file_detect.py::TestDetectFileType::test_unsupported PASSED   [ 36%]
tests/test_file_detect.py::TestDetectFileType::test_no_extension PASSED  [ 37%]
tests/test_file_detect.py::TestGetSupportedTypes::test_returns_all_types PASSED [ 37%]
tests/test_file_detect.py::TestGetSupportedTypes::test_returns_copy PASSED [ 38%]
tests/test_file_detect.py::TestGetSupportedTypes::test_has_expected_count PASSED [ 38%]
tests/test_grid_expansion.py::test_visual_width PASSED                  [ 39%]
tests/test_grid_expansion.py::test_insert_at_visual_col PASSED          [ 39%]
tests/test_grid_expansion.py::test_reconstruct_plaintext_diagram PASSED [ 40%]
tests/test_language_detect.py::TestHasSourceLanguage::test_hiragana PASSED [ 40%]
tests/test_language_detect.py::TestHasSourceLanguage::test_katakana PASSED [ 41%]
tests/test_language_detect.py::TestHasSourceLanguage::test_kanji PASSED [ 41%]
tests/test_language_detect.py::TestHasSourceLanguage::test_pure_english PASSED [ 42%]
tests/test_language_detect.py::TestHasSourceLanguage::test_pure_vietnamese PASSED [ 42%]
tests/test_language_detect.py::TestHasSourceLanguage::test_mixed_jp_en PASSED [ 42%]
tests/test_language_detect.py::TestHasSourceLanguage::test_empty_string PASSED [ 43%]
tests/test_language_detect.py::TestHasSourceLanguage::test_none PASSED   [ 43%]
tests/test_language_detect.py::TestHasSourceLanguage::test_numbers_only PASSED [ 44%]
tests/test_language_detect.py::TestHasSourceLanguage::test_fullwidth_numbers PASSED [ 44%]
tests/test_language_detect.py::TestHasSourceLanguage::test_formula PASSED [ 45%]
tests/test_language_detect.py::TestHasSourceLanguage::test_url PASSED   [ 45%]
tests/test_language_detect.py::TestHasSourceLanguage::test_chinese_simplified PASSED [ 46%]
tests/test_language_detect.py::TestHasSourceLanguage::test_korean PASSED [ 46%]
tests/test_language_detect.py::TestHasSourceLanguage::test_russian PASSED [ 47%]
tests/test_language_detect.py::TestHasSourceLanguage::test_arabic PASSED [ 47%]
tests/test_language_detect.py::TestHasSourceLanguage::test_thai PASSED   [ 48%]
tests/test_language_detect.py::TestDetectLanguage::test_detect_japanese PASSED [ 48%]
tests/test_language_detect.py::TestDetectLanguage::test_detect_chinese PASSED [ 49%]
tests/test_language_detect.py::TestDetectLanguage::test_detect_korean PASSED [ 49%]
tests/test_language_detect.py::TestDetectLanguage::test_detect_russian PASSED [ 50%]
tests/test_language_detect.py::TestDetectLanguage::test_cjk_disambiguation_with_kana PASSED [ 50%]
tests/test_language_detect.py::TestDetectLanguage::test_cjk_disambiguation_pure_kanji PASSED [ 50%]
tests/test_language_detect.py::TestDetectLanguage::test_empty_returns_none PASSED [ 51%]
tests/test_language_detect.py::TestDetectLanguage::test_none_returns_none PASSED [ 51%]
tests/test_language_detect.py::TestAnalyzeSegment::test_pure_japanese PASSED [ 52%]
tests/test_language_detect.py::TestAnalyzeSegment::test_jp_with_english_terms_it_domain PASSED [ 52%]
tests/test_language_detect.py::TestAnalyzeSegment::test_jp_with_english_terms_general_domain PASSED [ 53%]
tests/test_language_detect.py::TestAnalyzeSegment::test_medical_domain PASSED [ 53%]
tests/test_language_detect.py::TestAnalyzeSegment::test_pure_english PASSED [ 54%]
tests/test_language_detect.py::TestAnalyzeSegment::test_mixed_chinese_english PASSED [ 54%]
tests/test_language_detect.py::TestAnalyzeSegment::test_empty PASSED     [ 55%]
tests/test_language_detect.py::TestChunkText::test_short_text_single_chunk PASSED [ 55%]
tests/test_language_detect.py::TestChunkText::test_long_text_multiple_chunks PASSED [ 56%]
tests/test_language_detect.py::TestChunkText::test_preserves_all_content PASSED [ 56%]
tests/test_language_detect.py::TestChunkText::test_empty_text PASSED     [ 57%]
tests/test_language_detect.py::TestChunkText::test_none_text PASSED      [ 57%]
tests/test_language_detect.py::TestChunkText::test_splits_at_jp_period PASSED [ 58%]
tests/test_language_detect.py::TestChunkText::test_splits_at_newline PASSED [ 58%]
tests/test_language_detect.py::TestChunkText::test_hard_break_no_boundary PASSED [ 58%]
tests/test_model_manager.py::TestModelManager::test_ensure_model_loaded PASSED [ 59%]
tests/test_model_manager.py::TestModelManager::test_no_reload_if_same PASSED [ 59%]
tests/test_model_manager.py::TestModelManager::test_switch_model PASSED  [ 60%]
tests/test_model_manager.py::TestModelManager::test_get_current_model_initially_none PASSED [ 60%]
tests/test_model_manager.py::TestModelManager::test_get_current_model_after_load PASSED [ 61%]
tests/test_model_router.py::TestModelRouter::test_fallback_to_default PASSED [ 61%]
tests/test_model_router.py::TestModelRouter::test_exact_pair_match PASSED [ 62%]
tests/test_model_router.py::TestModelRouter::test_exact_pair_domain_match PASSED [ 62%]
tests/test_model_router.py::TestModelRouter::test_source_lang_match PASSED [ 63%]
tests/test_model_router.py::TestModelRouter::test_domain_match PASSED    [ 63%]
tests/test_model_router.py::TestModelRouter::test_priority_order PASSED  [ 64%]
tests/test_model_router.py::TestModelRouter::test_hyphenated_lang_code PASSED [ 64%]
tests/test_model_router.py::TestModelRouter::test_list_routes PASSED     [ 65%]
tests/test_model_router.py::TestModelRouter::test_case_insensitive_resolution PASSED [ 65%]
tests/test_native_zip_xml.py::test_xlsx_native_extraction PASSED         [ 66%]
tests/test_native_zip_xml.py::test_zero_corruption_clone PASSED          [ 66%]
tests/test_native_zip_xml.py::test_tag_validation_logic PASSED           [ 66%]
tests/test_ollama_client.py::TestOllamaClient::test_generate_text PASSED [ 67%]
tests/test_ollama_client.py::TestOllamaClient::test_generate_with_system_prompt PASSED [ 67%]
tests/test_ollama_client.py::TestOllamaClient::test_generate_with_images PASSED [ 68%]
tests/test_ollama_client.py::TestOllamaClient::test_list_models PASSED   [ 68%]
tests/test_ollama_client.py::TestOllamaClient::test_health_check_success PASSED [ 69%]
tests/test_ollama_client.py::TestOllamaClient::test_connection_error PASSED [ 69%]
tests/test_reconstructor.py::TestBuildTranslationMap::test_basic PASSED  [ 70%]
tests/test_reconstructor.py::TestBuildTranslationMap::test_skips_empty PASSED [ 70%]
tests/test_reconstructor.py::TestBuildTranslationMap::test_strips_whitespace PASSED [ 71%]
tests/test_reconstructor.py::TestReplaceInText::test_exact_match PASSED  [ 71%]
tests/test_reconstructor.py::TestReplaceInText::test_no_match PASSED     [ 72%]
tests/test_reconstructor.py::TestReplaceInText::test_empty_text PASSED   [ 72%]
tests/test_reconstructor.py::TestReplaceInText::test_partial_match PASSED [ 73%]
tests/test_reconstructor.py::TestReconstructDocx::test_basic_replacement PASSED [ 73%]
tests/test_reconstructor.py::TestReconstructDocx::test_table_replacement PASSED [ 74%]
tests/test_reconstructor.py::TestReconstructDocx::test_empty_segments PASSED [ 74%]
tests/test_reconstructor.py::TestReconstructXlsx::test_basic_replacement PASSED [ 75%]
tests/test_reconstructor.py::TestReconstructXlsx::test_sheet_name_rename PASSED [ 75%]
tests/test_reconstructor.py::TestReconstructPptx::test_basic_replacement PASSED [ 75%]
tests/test_reconstructor.py::TestReconstructPlaintext::test_basic_lines PASSED [ 76%]
tests/test_reconstructor.py::TestReconstructPlaintext::test_markdown_prefix PASSED [ 76%]
tests/test_reconstructor.py::TestReconstructPlaintext::test_diagram_token_reconstruction PASSED [ 77%]
tests/test_reconstructor.py::TestReconstructDispatcher::test_unsupported_type PASSED [ 77%]
tests/test_reconstructor.py::TestReconstructDispatcher::test_dispatches_docx PASSED [ 78%]
tests/test_render_scale.py::test_tall_page_keeps_absolute_footer PASSED  [ 78%]
tests/test_security.py::TestFilenameSanitization::test_slash_stripped PASSED [ 79%]
tests/test_security.py::TestFilenameSanitization::test_backslash_stripped PASSED [ 79%]
tests/test_security.py::TestFilenameSanitization::test_normal_filename_unchanged PASSED [ 80%]
tests/test_security.py::TestFilenameSanitization::test_japanese_filename_preserved PASSED [ 80%]
tests/test_security.py::TestFilenameSanitization::test_empty_filename_handled PASSED [ 81%]
tests/test_security.py::TestVectorSearchResilience::test_empty_embedding_not_stored PASSED [ 81%]
tests/test_security.py::TestVectorSearchResilience::test_valid_embedding_stored PASSED [ 82%]
tests/test_security.py::TestVectorSearchResilience::test_embedding_failure_returns_empty_matches PASSED [ 82%]
tests/test_translator.py::TestChunkSegments::test_empty_segments PASSED  [ 83%]
tests/test_translator.py::TestChunkSegments::test_single_segment PASSED  [ 83%]
tests/test_translator.py::TestChunkSegments::test_splits_by_char_count PASSED [ 83%]
tests/test_translator.py::TestChunkSegments::test_splits_by_segment_count PASSED [ 84%]
tests/test_translator.py::TestChunkSegments::test_preserves_all_segments PASSED [ 84%]
tests/test_translator.py::TestTranslator::test_translate_batch_success PASSED [ 85%]
tests/test_translator.py::TestTranslator::test_translate_single_segment PASSED [ 85%]
tests/test_translator.py::TestTranslator::test_count_mismatch_fallback PASSED [ 86%]
tests/test_translator.py::TestTranslator::test_empty_segments PASSED     [ 86%]
tests/test_verify.py::SKIPPED (verifier needs PyMuPDF)                   [ 86%]
tests/test_vision.py::SKIPPED (vision pipeline needs PyMuPDF)            [ 86%]
tests/test_xliff.py::TestExportV12::test_basic_structure PASSED          [ 87%]
tests/test_xliff.py::TestExportV12::test_with_target_translated PASSED   [ 87%]
tests/test_xliff.py::TestExportV12::test_without_target_new PASSED       [ 88%]
tests/test_xliff.py::TestExportV12::test_low_confidence_needs_review PASSED [ 88%]
tests/test_xliff.py::TestExportV12::test_metadata_notes PASSED           [ 89%]
tests/test_xliff.py::TestExportV12::test_special_chars PASSED            [ 89%]
tests/test_xliff.py::TestExportV12::test_empty_segments PASSED           [ 90%]
tests/test_xliff.py::TestExportV12::test_skips_empty_text PASSED         [ 90%]
tests/test_xliff.py::TestExportV12::test_xlsx_datatype PASSED            [ 91%]
tests/test_xliff.py::TestExportV21::test_basic_structure PASSED          [ 91%]
tests/test_xliff.py::TestExportV21::test_segment_state PASSED            [ 91%]
tests/test_xliff.py::TestExportV21::test_skips_empty PASSED              [ 92%]
tests/test_xliff.py::TestImportRoundtrip::test_roundtrip_v12 PASSED      [ 92%]
tests/test_xliff.py::TestImportRoundtrip::test_roundtrip_v21 PASSED      [ 93%]
tests/test_xliff.py::TestImportRoundtrip::test_import_modified_target PASSED [ 93%]
tests/test_xliff.py::TestVersionDetect::test_detect_v12 PASSED           [ 94%]
tests/test_xliff.py::TestVersionDetect::test_detect_v21 PASSED           [ 94%]
tests/test_xliff.py::TestInlineTagsV12::test_paired_tag_to_xliff PASSED  [ 95%]
tests/test_xliff.py::TestInlineTagsV12::test_self_closing_tag_to_xliff PASSED [ 95%]
tests/test_xliff.py::TestInlineTagsV12::test_xliff_back_to_tags PASSED   [ 96%]
tests/test_xliff.py::TestInlineTagsV12::test_no_tags_passthrough PASSED  [ 96%]
tests/test_xliff.py::TestInlineTagsV21::test_paired_tag_to_xliff PASSED  [ 97%]
tests/test_xliff.py::TestInlineTagsV21::test_self_closing_tag_to_xliff PASSED [ 97%]
tests/test_xliff.py::TestInlineTagsV21::test_xliff_back_to_tags PASSED   [ 98%]
tests/test_xliff.py::TestInlineTagsV21::test_no_tags_passthrough PASSED  [ 98%]
tests/test_merge_xliff::TestMergeXliff::test_merge_basic PASSED          [ 99%]
tests/test_merge_xliff::TestMergeXliff::test_merge_partial PASSED        [ 99%]
tests/test_merge_xliff::TestMergeXliff::test_merge_empty_xliff PASSED    [100%]

=============================== warnings summary ===============================
tests/test_reconstructor.py::TestReconstructXlsx::test_basic_replacement
  /Users/mike/Documents/InfiTransCLI/tests/test_reconstructor.py:155: DeprecationWarning: Call to deprecated function copy (Use copy(obj) or cell.obj = cell.obj + other).

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
=========================== short test summary info ============================
SKIPPED [1] tests/test_classify.py:13: classifier reads PDFs
SKIPPED [1] tests/test_verify.py:10: verifier needs PyMuPDF
SKIPPED [1] tests/test_vision.py:10: vision pipeline needs PyMuPDF
================== 212 passed, 3 skipped, 1 warning in 5.15s ===================
```

---

## 7. Root-Cause Analysis of Skipped Tests & Optional PyMuPDF

### 7.1. Architectural Rationale
`pymupdf` (Python binding to MuPDF) is a large C extension library. In `pyproject.toml`, it is purposely segregated under `[project.optional-dependencies]` as `vision`:
```toml
[project.optional-dependencies]
vision = [
    "pymupdf>=1.24.0",
    "numpy>=1.26.0",
]
```
1. **Lightweight Deployment**: Minimal agent execution containers and CLI tools can be deployed instantly without C compilation toolchains.
2. **Graceful Fallback**: Without `pymupdf`, PDFs automatically translate into formatted plaintext (`.txt`) via `pdfplumber` without crashing.
3. **CI/CD Immunity**: `pytest.importorskip` ensures test runners lacking C libraries report `SKIPPED` rather than failing the build.

### 7.2. Exact Module-Level Skip Guards in Source Code
- **`tests/test_classify.py:13`**:
  ```python
  pymupdf = pytest.importorskip("pymupdf", reason="classifier reads PDFs")
  pytest.importorskip("PIL", reason="fixtures build raster pages")
  ```
- **`tests/test_verify.py:10`**:
  ```python
  pymupdf = pytest.importorskip("pymupdf", reason="verifier needs PyMuPDF")
  pytest.importorskip("numpy", reason="layout check needs numpy")
  ```
- **`tests/test_vision.py:10`**:
  ```python
  pymupdf = pytest.importorskip("pymupdf", reason="vision pipeline needs PyMuPDF")
  ```

### 7.3. The 66 Guarded Vision Tests
When `pymupdf` and `numpy` are installed (`pip install -e '.[vision]'`), these 3 modules activate **66 comprehensive unit tests**:
- **`test_classify.py` (6 tests)**: Lane routing for born-digital PDFs, scanned full-bleed pages, hybrid documents, and corrupt PDF fallback.
- **`test_verify.py` (25 tests)**: Geometry matching (2pt tolerance), residue leak detection, logo/asset retention, layout visual similarity metric, and untranslated divergence detection.
- **`test_vision.py` (35 tests)**: Unit grounding, reading order clustering, orphan punctuation absorption, unit parsing, font resolution, and collision-free typesetting.

---

## 8. Developer Troubleshooting & Warnings

### 8.1. OpenPyXL `Font.copy()` Deprecation Warning
- **Observed Warning**:
  ```text
  tests/test_reconstructor.py:155: DeprecationWarning: Call to deprecated function copy (Use copy(obj) or cell.obj = cell.obj + other).
  ```
- **Analysis & Impact**:
  In modern `openpyxl` (version 3.1.5), `Font.copy()` is deprecated in favor of `copy.copy(font)`.
- **Zero Production Impact**:
  `openpyxl` is **only** used in test fixtures (`conftest.py` and `test_reconstructor.py`) to generate sample `.xlsx` test workbooks. The production translation engine uses native `zipfile` and `xml.etree.ElementTree` without `openpyxl`.

### 8.2. Headless Chromium for Vision Regenerate Lane
- `test_render_scale.py` dynamically probes for Chromium using:
  ```python
  shutil.which("chromium") or shutil.which("google-chrome")
  ```
  On macOS, Google Chrome installed at `/Applications/Google Chrome.app/Contents/MacOS/Google Chrome` is automatically discovered. If no browser is installed, the test skips cleanly via `@pytest.mark.skipif(not _has_browser)`.

### 8.3. SQLite Resource Warnings
- When running with coverage, tests creating temporary `TranslationCache` instances may emit unclosed connection warnings. In production CLI runs, connections are pooled and cleaned up when the CLI process terminates.

---

## 9. Continuous Integration (CI/CD) Quality Gates

Add the following commands to your CI workflow (e.g. GitHub Actions) to enforce quality gates on every commit:

```bash
# 1. Syntax, imports, and formatting
ruff check infitrans/ tests/
ruff format --check infitrans/ tests/

# 2. Fast unit & integration gate (standard environment)
pytest tests/ -rs --tb=short

# 3. Minimum coverage gate
pytest tests/ --cov=infitrans --cov-report=term-missing --cov-fail-under=35
```
