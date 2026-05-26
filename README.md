# infitrans — High-Performance Document Translation CLI

Pure CLI tool for translating documents using local or cloud LLMs. Supports docx, xlsx, pptx, pdf, md, txt, and csv formats with batch translation, confidence scoring, XLIFF export, and glossary support.

## Features

- **7 document formats**: docx, xlsx, pptx, pdf, md, txt, csv
- **6 LLM backends**: Ollama (local), OpenRouter, OpenAI, Google Gemini, Anthropic Claude
- **15+ languages**: ja, en, vi, zh, ko, de, fr, es, pt, ru, ar, th, hi, id, zh-TW
- **7 translation domains**: general, it, it_software, legal, medical, finance, marketing
- **XLIFF 1.2/2.1**: Export bilingual XLIFF for CAT tool review (Trados, memoQ, OmegaT)
- **Confidence scoring**: Automatic translation quality assessment per segment
- **Glossary support**: CSV/JSON glossary files for strict term translation
- **Auto language detection**: Automatically detect source language
- **Batch translation**: Concurrent batch processing with semaphore-based parallelism
- **RALPH retry**: Automatic retry with escalating warnings for failed segments

## Installation

```bash
# Install from source
pip install -e .

# With development tools
pip install -e ".[dev]"
```

## Quick Start

```bash
# Translate a document from Japanese to English
infitrans translate -f document.docx -t en

# With domain and glossary
infitrans translate -f 設計書.xlsx -s ja -t vi --domain it --glossary terms.csv

# JSON output for scripting
infitrans translate -f report.pptx -t en --json

# Export XLIFF for human review
infitrans translate -f manual.docx -t vi --export-xliff --xliff-version 2.1

# List languages and domains
infitrans languages
infitrans domains
```

## CLI Reference

### `infitrans translate`

| Option | Short | Required | Default | Description |
|--------|-------|----------|---------|-------------|
| `--file` | `-f` | ✅ | — | Input document path |
| `--target` | `-t` | ✅ | — | Target language (ISO 639-1) |
| `--source` | `-s` | ❌ | auto | Source language |
| `--domain` | — | ❌ | general | Translation domain |
| `--output` | `-o` | ❌ | ./output | Output directory |
| `--glossary` | — | ❌ | — | Glossary file (CSV/JSON) |
| `--json` | — | ❌ | — | JSON output to stdout |
| `--export-xliff` | — | ❌ | — | Also export XLIFF |
| `--xliff-version` | — | ❌ | 1.2 | XLIFF version |
| `--no-translate` | — | ❌ | — | Export blank XLIFF only |

### `infitrans languages`

List all supported languages with codes and native names.

### `infitrans domains`

List all supported translation domains.

### `infitrans config show`

Show current configuration settings.

### `infitrans config set KEY VALUE`

Set a configuration value in the `.env` file.

## Configuration

Configure via `.env` file or environment variables:

```bash
# LLM Backend (ollama, openrouter, openai, google, anthropic)
LLM_BACKEND=ollama
MODEL=gemma4:31b-cloud

# Ollama (local)
OLLAMA_URL=http://localhost:11434
OLLAMA_TIMEOUT=1800

# Cloud API Keys (set the one matching your LLM_BACKEND)
OPENROUTER_API_KEY=sk-or-...
OPENAI_API_KEY=sk-...
GOOGLE_API_KEY=AIza...
ANTHROPIC_API_KEY=sk-ant-...

# Translation
TRANSLATION_TEMPERATURE=0.3
TRANSLATION_NUM_CTX=4096
TRANSLATION_MAX_RETRIES=3
MAX_CONCURRENT_BATCHES=5

# Language defaults
SOURCE_LANG=auto
TARGET_LANG=en
DEFAULT_DOMAIN=general
```

## LLM Backend Setup

### Ollama (Local — Default)

```bash
# Install Ollama: https://ollama.ai
ollama pull gemma4:e4b
infitrans translate -f doc.docx -t en
```

### OpenRouter

```bash
export LLM_BACKEND=openrouter
export OPENROUTER_API_KEY=sk-or-...
export MODEL=google/gemma-3-27b-it
infitrans translate -f doc.docx -t en
```

### OpenAI

```bash
export LLM_BACKEND=openai
export OPENAI_API_KEY=sk-...
export MODEL=gpt-4o
infitrans translate -f doc.docx -t en
```

## Glossary Format

### CSV
```csv
source,target
データベース,Cơ sở dữ liệu
サーバー,Máy chủ
```

### JSON
```json
[
  {"source": "データベース", "target": "Cơ sở dữ liệu"},
  {"source": "サーバー", "target": "Máy chủ"}
]
```

## Kit Integration

infitrans is designed for process-based integration with [OmniUltraAgent_Kit](https://github.com/...). See `omni_integration/` for:

- `SKILL.md` — Tool description for Kit agent discovery
- `tool.toml` — Structured tool definition with args and output parsing

See also `CACHE_INTEGRATION_NOTES.md` for future shared SurrealDB cache integration.

## Development

```bash
# Run tests
pytest tests/ -v

# Run specific test
pytest tests/test_translator.py -v

# Lint
ruff check infitrans/
```

## License

MIT
