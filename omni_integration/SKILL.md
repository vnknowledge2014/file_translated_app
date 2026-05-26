---
name: infitrans
description: High-performance document translation using local or cloud LLMs
version: 1.0.0
---

# infitrans — Document Translation Tool

Translates documents (docx, xlsx, pptx, pdf, md, txt, csv) from one language to another using local Ollama models or cloud LLM providers (OpenRouter, OpenAI, Google Gemini, Anthropic Claude).

## Parameters

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `file` | path | ✅ | — | Path to the input document |
| `target` | string | ✅ | — | Target language (ISO 639-1: en, vi, ja, ko, zh, de, fr, etc.) |
| `source` | string | ❌ | auto | Source language (auto-detected if omitted) |
| `domain` | string | ❌ | general | Translation domain: general, it, it_software, legal, medical, finance, marketing |
| `glossary` | path | ❌ | — | CSV or JSON glossary file for strict term translation |
| `output` | path | ❌ | ./output | Output directory |
| `export_xliff` | flag | ❌ | false | Also export bilingual XLIFF for CAT tool review |
| `xliff_version` | string | ❌ | 1.2 | XLIFF version (1.2 or 2.1) |
| `no_translate` | flag | ❌ | false | Export blank XLIFF only (skip LLM) |

## Usage Examples

### Basic translation
```bash
infitrans translate -f document.docx -t en
```

### Japanese → Vietnamese with IT domain and glossary
```bash
infitrans translate -f 設計書.xlsx -s ja -t vi --domain it --glossary terms.csv --json
```

### Export XLIFF for human review (no translation)
```bash
infitrans translate -f report.pptx -t vi --no-translate --export-xliff
```

### Translate and export XLIFF simultaneously
```bash
infitrans translate -f manual.docx -s ja -t en --domain medical --export-xliff --xliff-version 2.1 --json
```

## JSON Output Schema

When `--json` is used, stdout contains:
```json
{
  "status": "completed",
  "output_path": "/path/to/output/document_en.docx",
  "segments_count": 142,
  "duration_seconds": 45.3,
  "error": null,
  "confidence_stats": {
    "high_count": 130,
    "medium_count": 10,
    "low_count": 2,
    "avg_confidence": 0.89
  }
}
```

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
- ❌ Do NOT use `--no-translate` with `--glossary` — they are mutually exclusive
- ❌ Do NOT expect 100% accuracy — always review critical translations

## Error Codes

| Exit Code | Meaning |
|-----------|---------|
| 0 | Success |
| 1 | Translation failed (check stderr or JSON error field) |
| 130 | Interrupted (Ctrl+C) |

## Supported File Types

docx, xlsx, pptx, pdf, md, txt, csv

## Supported Languages

ar, de, en, es, fr, hi, id, ja, ko, pt, ru, th, vi, zh, zh-TW
