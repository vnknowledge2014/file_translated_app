"""Shared glossary loader, normalizer, batch-scoped matcher, and compliance checker.

Pure standard-library module shared byte-for-byte between `InfiTransCLI`
(`infitrans/engine/glossary.py`) and `file_translated_app`
(`backend/app/agent/glossary.py`).

Capabilities:
1. Multi-format customer glossary ingestion (`.xlsx`, `.tsv`, `.csv`, `.json`)
   with UTF-8-SIG / Shift-JIS / CP932 decoding and native OOXML `.xlsx` parsing
   (zero runtime dependency on `openpyxl`).
2. Multilingual header auto-detection (`原文/日本語/Source` -> `訳語/Target` -> `備考/Context`).
3. Dual-schema normalization (`source`/`target` and `source_text`/`target_text`)
   with 3-tier `origin` precedence (`"user"` > `"auto"` > skill defaults).
4. Batch-scoped longest-first matching to prevent context overflow on 500–5,000 row glossaries.
5. Longest-match span-masked post-translation compliance verification for user glossaries.
6. Recurring document term candidate extraction for multi-batch auto-glossary seeding.
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import unicodedata
import xml.etree.ElementTree as ET
import xml.parsers.expat as expat
import zipfile
import zlib
from typing import Any


class GlossaryFormatError(ValueError):
    """Raised when a glossary file cannot be decoded or parsed."""


SUPPORTED_GLOSSARY_EXTENSIONS = frozenset({".csv", ".tsv", ".xlsx", ".json"})
MAX_GLOSSARY_ENTRIES = 10_000
_MAX_XLSX_XML_BYTES = 64 * 1024 * 1024

_DIRECTIONAL_SOURCE_ALIASES = frozenset(
    {
        "source",
        "src",
        "source_text",
        "source text",
        "original",
        "term",
        "source term",
        "原文",
        "原語",
        "用語",
        "ソース",
        "원문",
        "源文",
        "源语",
        "源詞",
        "nguồn",
        "từ gốc",
        "văn bản nguồn",
        "thuật ngữ gốc",
    }
)

_DIRECTIONAL_TARGET_ALIASES = frozenset(
    {
        "target",
        "tgt",
        "target_text",
        "target text",
        "translation",
        "translated",
        "target term",
        "訳語",
        "訳文",
        "翻訳",
        "対訳",
        "ターゲット",
        "역어",
        "번역",
        "译文",
        "译语",
        "目標語",
        "đích",
        "bản dịch",
        "từ đích",
        "văn bản đích",
    }
)

# Maps lowercased NFKC language header names/codes to canonical language codes (all 15 languages)
_LANGUAGE_HEADER_TO_CODE: dict[str, str] = {
    # Japanese
    "ja": "ja",
    "jp": "ja",
    "jpn": "ja",
    "japanese": "ja",
    "日本語": "ja",
    "tiếng nhật": "ja",
    "일본어": "ja",
    "日语": "ja",
    "日語": "ja",
    # Vietnamese
    "vi": "vi",
    "vn": "vi",
    "vie": "vi",
    "vietnamese": "vi",
    "tiếng việt": "vi",
    "ベトナム語": "vi",
    "베트남어": "vi",
    "越南语": "vi",
    "越南語": "vi",
    # English
    "en": "en",
    "eng": "en",
    "english": "en",
    "tiếng anh": "en",
    "英語": "en",
    "영어": "en",
    "英语": "en",
    # Chinese (Simplified)
    "zh": "zh",
    "zh-cn": "zh",
    "zh_cn": "zh",
    "cn": "zh",
    "chs": "zh",
    "chinese": "zh",
    "simplified chinese": "zh",
    "中文": "zh",
    "简体中文": "zh",
    "中国語": "zh",
    "중국어": "zh",
    "tiếng trung": "zh",
    # Chinese (Traditional)
    "zh-tw": "zh-TW",
    "zh_tw": "zh-TW",
    "tw": "zh-TW",
    "cht": "zh-TW",
    "traditional chinese": "zh-TW",
    "繁體中文": "zh-TW",
    "繁体中文": "zh-TW",
    "台灣華語": "zh-TW",
    # Korean
    "ko": "ko",
    "kr": "ko",
    "kor": "ko",
    "korean": "ko",
    "한국어": "ko",
    "韓国語": "ko",
    "韩语": "ko",
    "韓語": "ko",
    "tiếng hàn": "ko",
    # French
    "fr": "fr",
    "fra": "fr",
    "fre": "fr",
    "french": "fr",
    "français": "fr",
    "francais": "fr",
    "フランス語": "fr",
    "프랑스어": "fr",
    "tiếng pháp": "fr",
    # German
    "de": "de",
    "deu": "de",
    "ger": "de",
    "german": "de",
    "deutsch": "de",
    "ドイツ語": "de",
    "독일어": "de",
    "tiếng đức": "de",
    # Spanish
    "es": "es",
    "spa": "es",
    "spanish": "es",
    "español": "es",
    "espanol": "es",
    "スペイン語": "es",
    "스페인어": "es",
    "tiếng tây ban nha": "es",
    # Portuguese
    "pt": "pt",
    "por": "pt",
    "pt-br": "pt",
    "pt_br": "pt",
    "portuguese": "pt",
    "português": "pt",
    "portugues": "pt",
    "ポルトガル語": "pt",
    "포르투갈어": "pt",
    "tiếng bồ đào nha": "pt",
    # Russian
    "ru": "ru",
    "rus": "ru",
    "russian": "ru",
    "русский": "ru",
    "ロシア語": "ru",
    "러시아어": "ru",
    "tiếng nga": "ru",
    # Thai
    "th": "th",
    "tha": "th",
    "thai": "th",
    "ไทย": "th",
    "ภาษาไทย": "th",
    "タイ語": "th",
    "태국어": "th",
    "tiếng thái": "th",
    # Indonesian
    "id": "id",
    "ind": "id",
    "indonesian": "id",
    "bahasa indonesia": "id",
    "インドネシア語": "id",
    "인도네시아어": "id",
    "tiếng indonesia": "id",
    # Arabic
    "ar": "ar",
    "ara": "ar",
    "arabic": "ar",
    "العربية": "ar",
    "アラビア語": "ar",
    "아랍어": "ar",
    "tiếng ả rập": "ar",
    # Hindi
    "hi": "hi",
    "hin": "hi",
    "hindi": "hi",
    "हिन्दी": "hi",
    "हिंदी": "hi",
    "ヒンディー語": "hi",
    "힌디어": "hi",
    "tiếng hindi": "hi",
}

_INDEX_HEADER_ALIASES = frozenset(
    {"no", "no.", "#", "id", "index", "番号", "項番", "stt"}
)

_CONTEXT_HEADER_ALIASES = frozenset(
    {
        "context",
        "note",
        "notes",
        "remark",
        "remarks",
        "comment",
        "comments",
        "description",
        "usage",
        "domain",
        "備考",
        "注記",
        "説明",
        "コメント",
        "コンテキスト",
        "文脈",
        "비고",
        "설명",
        "备注",
        "說明",
        "ghi chú",
        "ngữ cảnh",
        "mô tả",
        "lưu ý",
    }
)

_INLINE_TAG_RE = re.compile(r"</?tag\d+>")
# Word-bounded scripts: ASCII alnum + Latin Extended + combining marks + Cyrillic + Arabic + Devanagari.
# Intentionally excludes CJK, Hiragana/Katakana, Hangul, and Thai so terms match inside unspaced text
# or adjacent to agglutinative particles (e.g., `API一覧`, `API를`, `テナントの`).
_WORD_BOUNDED_CHAR_CLASS = (
    r"A-Za-z0-9_"
    r"\u00C0-\u00D6\u00D8-\u00F6\u00F8-\u024F"
    r"\u1E00-\u1EFF\u0300-\u036F"
    r"\u0400-\u052F"
    r"\u0600-\u06FF\u0750-\u077F"
    r"\u0900-\u097F"
)
_WORD_BOUNDED_CHAR_RE = re.compile(f"^[{_WORD_BOUNDED_CHAR_CLASS}]$")
_CELL_REF_RE = re.compile(r"^([A-Za-z]+)\d+$")
_XML_ENC_ATTR_RE = re.compile(r'(\s+encoding\s*=\s*)(["\'])[^"\']*\2', re.IGNORECASE)
_XML_DTD_TEXT_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_TAG_MARKER_INJECTION_RE = re.compile(r"<(/?)tag(?=\d)", re.IGNORECASE)
_ANALYTIC_TARGET_LANGS = frozenset({"vi", "zh", "zh-TW", "th"})
_VI_OR_TH_SCRIPT_RE = re.compile(r"[ăâđêôơưĂÂĐÊÔƠƯ\u1EA0-\u1EF9\u0E00-\u0E7F]")
_CJK_IDEOGRAPH_RE = re.compile(r"[\u4E00-\u9FFF]")
_KANA_OR_HANGUL_RE = re.compile(r"[\u3040-\u30FF\uAC00-\uD7AF]")
_TARGET_WORD_TOKEN_RE = re.compile(r"[\w\u0600-\u06FF\u0900-\u097F]+")

# Multilingual recurring-term patterns for document-level auto-glossary extraction
_BILINGUAL_PAIR_RE = re.compile(
    r"\*\*([^*\n()（]{2,30}?)\s*[（(]([A-Za-z][A-Za-z0-9 _/-]{1,40})[)）]\*\*|"
    r"([^\s|#*`()（）「」『』、。]{2,24}?)\s*[（(]([A-Za-z][A-Za-z0-9 _/-]{1,40})[)）]"
)
_CJK_MIXED_COMPOUND_RE = re.compile(
    r"[一-龯々]{1,6}[ァ-ヶー]{2,14}|[ァ-ヶー]{2,14}[一-龯々]{1,6}"
)
_KATAKANA_TERM_RE = re.compile(r"[ァ-ヶー]{3,18}")
_KANJI_COMPOUND_RE = re.compile(r"[一-龯々]{2,8}")
_HANGUL_TERM_RE = re.compile(r"[가-힣]{2,12}")
_LATIN_TITLE_TERM_RE = re.compile(
    r"\b[A-ZÀ-Ý][A-Za-zÀ-ỹ0-9_-]{2,24}(?:\s+[A-ZÀ-Ý][A-Za-z0-9_-]{2,24}){0,2}\b"
)
_CYRILLIC_TERM_RE = re.compile(
    r"(?<![\u0400-\u052F])[\u0410-\u042F\u0401][\u0410-\u044F\u0401\u04510-9_-]{2,24}"
    r"(?:\s+[\u0410-\u044F\u0401\u04510-9_-]{2,24}){0,2}(?![\u0400-\u052F])"
)
_ARABIC_TERM_RE = re.compile(
    r"[\u0621-\u064A\u0671-\u06D3]{3,20}(?:\s+[\u0621-\u064A\u0671-\u06D3]{3,20}){0,2}"
)
_DEVANAGARI_TERM_RE = re.compile(
    r"[\u0904-\u0939\u093E-\u094D\u0958-\u0963]{3,20}"
    r"(?:\s+[\u0904-\u0939\u093E-\u094D\u0958-\u0963]{3,20}){0,2}"
)
_THAI_TERM_RE = re.compile(r"[\u0E01-\u0E3A\u0E40-\u0E4E]{4,24}")

_JA_STOP_KANJI = frozenset(
    {
        "場合",
        "対応",
        "機能",
        "管理",
        "設定",
        "一覧",
        "詳細",
        "概要",
        "説明",
        "対象",
        "項目",
        "内容",
        "作成",
        "更新",
        "削除",
        "登録",
        "確認",
        "表示",
        "取得",
        "変更",
        "追加",
        "利用",
        "使用",
        "実行",
        "処理",
        "定義",
        "情報",
        "複数",
        "可能",
        "必要",
        "将来",
        "全体",
        "外部",
        "内部",
    }
)


def _strip_tags(text: str) -> str:
    return _INLINE_TAG_RE.sub("", text or "")


def _nfkc(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "")


def _norm_source_key(source: str) -> str:
    return _nfkc(source).strip().casefold()


def _extract_field(entry: Any, keys: tuple[str, ...]) -> str:
    for key in keys:
        val = entry.get(key) if isinstance(entry, dict) else getattr(entry, key, None)
        if val is not None:
            s = str(val).strip()
            if s:
                return s
    return ""


def normalize_glossary_entries(
    glossary: list[Any] | None,
    default_origin: str = "user",
) -> list[dict[str, str]]:
    """Normalize glossary entries from CLI or Web DB schemas into a canonical format.

    Accepts both `{"source", "target"}` and `{"source_text", "target_text", "context"}`
    (as well as `GlossaryTerm` objects). Returns entries carrying both key pairs plus
    `context` and `origin` (`"user"` or `"auto"`).

    Precedence on duplicate normalized source terms:
    - `origin == "user"` ALWAYS overrides `origin == "auto"`.
    - Within the same `origin`, the first non-empty entry wins (preserving
      domain-specific -> general ordering).
    """
    if not glossary:
        return []

    by_key: dict[str, dict[str, str]] = {}
    order: list[str] = []

    for item in glossary:
        if item is None:
            continue
        src = _extract_field(item, ("source", "source_text", "src", "jp"))
        tgt = _extract_field(item, ("target", "target_text", "tgt", "vi"))
        if not src or not tgt:
            continue

        ctx = _extract_field(item, ("context", "note", "notes", "remark"))
        raw_origin = (
            item.get("origin")
            if isinstance(item, dict)
            else getattr(item, "origin", None)
        )
        origin = str(raw_origin).strip().lower() if raw_origin else default_origin
        if origin not in ("user", "auto"):
            origin = default_origin

        normalized_item = {
            "source": src,
            "target": tgt,
            "source_text": src,
            "target_text": tgt,
            "context": ctx,
            "origin": origin,
        }

        key = _norm_source_key(src)
        existing = by_key.get(key)
        if existing is None:
            by_key[key] = normalized_item
            order.append(key)
        elif existing["origin"] != "user" and origin == "user":
            # Mandatory user glossary overrides auto-extracted glossary
            by_key[key] = normalized_item
            if key in order:
                order.remove(key)
            order.append(key)

    return [by_key[k] for k in order]


def merge_user_and_auto_glossary(
    user_glossary: list[Any] | None,
    auto_glossary: list[Any] | None,
) -> list[dict[str, str]]:
    """Merge user-supplied glossary (Tier 1) and auto-extracted glossary (Tier 2).

    User glossary entries strictly override any colliding auto-glossary entries.
    """
    user_norm = normalize_glossary_entries(user_glossary, default_origin="user")
    auto_norm = normalize_glossary_entries(auto_glossary, default_origin="auto")
    return normalize_glossary_entries(user_norm + auto_norm, default_origin="user")


def _canon_lang_hint(code: str | None) -> str:
    if not code:
        return ""
    clean = _nfkc(str(code)).strip().lower()
    if clean in ("", "auto"):
        return ""
    return _LANGUAGE_HEADER_TO_CODE.get(clean, clean)


def _fold_umlaut_yo(text: str) -> str:
    return (
        text.replace("ё", "е")
        .replace("ä", "a")
        .replace("ö", "o")
        .replace("ü", "u")
        .replace("ß", "ss")
    )


def _find_term_spans(haystack_nfkc: str, needle_nfkc: str) -> list[tuple[int, int]]:
    """Find all boundary-safe match spans of `needle_nfkc` inside `haystack_nfkc`."""
    if not haystack_nfkc or not needle_nfkc:
        return []

    left_bounded = bool(_WORD_BOUNDED_CHAR_RE.match(needle_nfkc[0]))
    right_bounded = bool(_WORD_BOUNDED_CHAR_RE.match(needle_nfkc[-1]))

    escaped = re.escape(needle_nfkc)
    if left_bounded:
        escaped = rf"(?<![{_WORD_BOUNDED_CHAR_CLASS}])" + escaped
    if right_bounded:
        escaped = escaped + rf"(?![{_WORD_BOUNDED_CHAR_CLASS}])"

    return [m.span() for m in re.finditer(escaped, haystack_nfkc, flags=re.IGNORECASE)]


def filter_glossary_for_texts(
    glossary: list[Any] | None,
    texts: list[str] | None,
    max_fallback: int = 120,
) -> list[dict[str, str]]:
    """Filter glossary to terms appearing in `texts`, sorted longest-source-first.

    When `texts` is `None` (e.g., pure raster image before OCR), returns up to
    `max_fallback` entries prioritizing `origin="user"` first and longest phrases first.
    """
    entries = normalize_glossary_entries(glossary)
    if not entries:
        return []

    if texts is None:
        prioritized = sorted(
            entries,
            key=lambda e: (0 if e["origin"] == "user" else 1, -len(e["source"])),
        )[:max_fallback]
        return sorted(
            prioritized,
            key=lambda e: (-len(_nfkc(e["source"])), 0 if e["origin"] == "user" else 1),
        )

    if not texts:
        return []

    joined_nfkc = _nfkc("\n".join(_strip_tags(t) for t in texts if t))
    if not joined_nfkc.strip():
        return []

    matched = [
        entry
        for entry in entries
        if _find_term_spans(joined_nfkc, _nfkc(entry["source"]))
    ]
    return sorted(
        matched,
        key=lambda e: (-len(_nfkc(e["source"])), 0 if e["origin"] == "user" else 1),
    )


def scope_visual_glossary(
    glossary: list[Any] | None,
    texts: list[str] | None = None,
    has_raster: bool = False,
    max_fallback: int = 120,
    max_user_supplement: int = 40,
) -> list[dict[str, str]]:
    """Scope glossary for PDF/image visual prompts, preserving user entries on hybrid PDFs.

    - Pure raster pages (`texts` empty / `None`): returns up to `max_fallback` entries
      prioritizing `origin="user"` and longest source phrases.
    - Hybrid / digital PDFs (`texts` non-empty): starts with text-matched entries, then
      supplements remaining `origin="user"` entries up to `max_user_supplement` (`<= 40`)
      whenever the user glossary itself is compact (`<= max_user_supplement`) or the PDF
      embeds raster images (`has_raster=True`), keeping oversized glossaries bounded.
    """
    entries = normalize_glossary_entries(glossary)
    if not entries:
        return []

    has_text = bool(texts and any(str(t).strip() for t in texts))
    if not has_text:
        return filter_glossary_for_texts(entries, texts=None, max_fallback=max_fallback)

    scoped = filter_glossary_for_texts(entries, texts=texts, max_fallback=max_fallback)
    user_entries = [e for e in entries if e.get("origin") == "user"]
    if (
        max_user_supplement > 0
        and user_entries
        and (has_raster or len(user_entries) <= max_user_supplement)
    ):
        scoped_keys = {_norm_source_key(e["source"]) for e in scoped}
        matched_user_count = sum(1 for e in scoped if e.get("origin") == "user")
        budget = max(0, max_user_supplement - matched_user_count)
        if budget > 0:
            remaining_user = sorted(
                (
                    e
                    for e in user_entries
                    if _norm_source_key(e["source"]) not in scoped_keys
                ),
                key=lambda e: -len(_nfkc(e["source"])),
            )[:budget]
            if remaining_user:
                scoped = sorted(
                    scoped + remaining_user,
                    key=lambda e: (
                        -len(_nfkc(e["source"])),
                        0 if e["origin"] == "user" else 1,
                    ),
                )
    return scoped


_STUTTER_PAREN_RE = re.compile(r"[（(]\s*([^\(\)（）\[\]\r\n]{2,120}?)\s*[)）]")
_WS_COLLAPSE_RE = re.compile(r"\s+")
_ASCII_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$.]*$")
_INLINE_DECORATION_RE = re.compile(r"</?tag\d+>|\*\*|\*|`")
_QUOTE_CHARS = "\"'“”‘’"
_CLOSING_WRAPPER_RE = re.compile(
    r"(?:\*\*\*|\*\*|\*|`+|[\"'”’]|(?:</?tag\d+>)+)+$"
)


def _strip_stutter_decorations(text: str) -> str:
    return _INLINE_DECORATION_RE.sub("", text or "").strip(_QUOTE_CHARS + " \t\u3000")


def _has_balanced_inline_markdown(text: str) -> bool:
    if text.count("`") % 2 != 0:
        return False
    without_triple = text.replace("***", "")
    if without_triple.count("**") % 2 != 0:
        return False
    without_double = without_triple.replace("**", "")
    return without_double.count("*") % 2 == 0


def _norm_stutter_phrase(text: str) -> str:
    cleaned = _strip_stutter_decorations(text)
    return _WS_COLLAPSE_RE.sub(" ", _nfkc(cleaned).strip()).casefold()


def _collect_paren_inner_norms(text: str) -> set[str]:
    if not text or ("(" not in text and "（" not in text):
        return set()
    norms: set[str] = set()
    for m in _STUTTER_PAREN_RE.finditer(text):
        n = _norm_stutter_phrase(m.group(1))
        if n:
            norms.add(n)
    return norms


def _match_left_stutter_span(
    text: str,
    paren_match: re.Match[str],
    source_paren_norms: set[str] | None = None,
) -> tuple[int, str] | None:
    raw_inner = paren_match.group(1).strip()
    if not _has_balanced_inline_markdown(raw_inner):
        return None

    inner_clean = _strip_stutter_decorations(raw_inner)
    if len(inner_clean) < 2 or not any(ch.isalpha() for ch in inner_clean):
        return None

    inner_norm = _norm_stutter_phrase(raw_inner)
    if not inner_norm:
        return None

    ws_start = paren_match.start()
    while ws_start > 0 and text[ws_start - 1] in (" ", "\t", "\u3000"):
        ws_start -= 1

    # Protect zero-space ASCII code / spreadsheet formula calls (`init(init)`, `MAX(MAX)`,
    # `SUM(SUM)`, `GetUser(GetUser)`) unless the source text itself carried `(X)` as a gloss.
    if (
        ws_start == paren_match.start()
        and paren_match.group(0).startswith("(")
        and _ASCII_IDENT_RE.fullmatch(inner_clean)
        and (source_paren_norms is None or inner_norm not in source_paren_norms)
    ):
        return None

    # Exclude Markdown links `[label](url)` where `]` immediately precedes `(`
    if ws_start > 0 and text[ws_start - 1] == "]":
        return None

    candidates: list[int] = [ws_start]
    m_wrap = _CLOSING_WRAPPER_RE.search(text[:ws_start])
    if m_wrap:
        candidates.append(m_wrap.start())
        # Also allow stepping across trailing `<tagN>` while keeping inner closing wrapper
        only_tags = re.search(r"(?:</?tag\d+>)+$", text[:ws_start])
        if only_tags and only_tags.start() != m_wrap.start():
            candidates.append(only_tags.start())

    for cand_end in candidates:
        min_pos = max(0, cand_end - len(inner_clean) * 3 - 48)
        for pos in range(cand_end - 1, min_pos - 1, -1):
            if text[pos].isspace() or text[pos] in ("<", ">"):
                continue
            left_slice = text[pos:cand_end]
            if not _has_balanced_inline_markdown(left_slice):
                # Allow unclosed wrapper only when `cand_end < ws_start` closes it on both sides
                pass
            slice_norm = _norm_stutter_phrase(left_slice)
            if len(slice_norm) < len(inner_norm):
                continue
            if slice_norm != inner_norm:
                if len(slice_norm) > len(inner_norm) + 4:
                    break
                continue

            # Walk left across any matching opening wrapper (`**`, `*`, `` ` ``, quotes, `<tagN>`)
            bound_idx = pos
            while bound_idx > 0:
                m_open_tag = re.search(r"(?:<tag\d+>)+$", text[:bound_idx])
                if m_open_tag:
                    bound_idx = m_open_tag.start()
                    continue
                if text[:bound_idx].endswith(("***", "**")):
                    step = 3 if text[:bound_idx].endswith("***") else 2
                    bound_idx -= step
                    continue
                if text[bound_idx - 1] in ("*", "`", '"', "'", "“", "‘"):
                    bound_idx -= 1
                    continue
                break

            if bound_idx > 0:
                prev = text[bound_idx - 1]
                if unicodedata.category(prev)[0] in ("L", "N", "M") or prev in (
                    "_",
                    "-",
                    "/",
                    "[",
                ):
                    continue

            # Ensure removing `text[ws_start : paren_match.end()]` leaves balanced Markdown
            # around the left span (e.g. `**Tenant (Tenant)**` vs `**Tenant** (Tenant)`).
            kept_tags = "".join(
                _INLINE_TAG_RE.findall(text[ws_start : paren_match.end()])
            )
            preview = text[:ws_start] + kept_tags + text[paren_match.end() :]
            if not _has_balanced_inline_markdown(preview[bound_idx : ws_start + len(kept_tags) + 4]):
                if _has_balanced_inline_markdown(text[bound_idx : paren_match.end() + 4]):
                    continue

            return ws_start, inner_norm

    return None


def _collect_stutter_norms(text: str) -> set[str]:
    if not text or ("(" not in text and "（" not in text):
        return set()
    norms: set[str] = set()
    src_parens = _collect_paren_inner_norms(text)
    for variant in (text, _strip_tags(text)):
        for m in _STUTTER_PAREN_RE.finditer(variant):
            hit = _match_left_stutter_span(variant, m, source_paren_norms=src_parens)
            if hit is not None:
                norms.add(hit[1])
    return norms


def collapse_bilingual_stutter(
    source_text: str,
    translated_text: str,
    glossary: list[Any] | None = None,
) -> str:
    """Deterministically collapse accidental `X (X)` stuttering absent from `source_text`.

    Preserves legitimate bilingual pairs (`Tổ chức thuê bao (Tenant)`), hyphenated or
    prefixed terms (`Multi-Tenant (Tenant)`, `Subtenant (Tenant)`), Markdown links
    (`[API](API)`), zero-space code/formula calls (`init(init)`, `MAX(MAX)`, `GetUser(GetUser)`),
    all `<tagN>` inline tags, and any `X (X)` already present in `source_text`
    or explicitly mandated by a user glossary target.
    """
    if not translated_text or ("(" not in translated_text and "（" not in translated_text):
        return translated_text

    allowed_norms = _collect_stutter_norms(source_text or "")
    source_paren_norms = _collect_paren_inner_norms(source_text or "")
    if glossary:
        for entry in normalize_glossary_entries(glossary):
            if entry.get("origin") == "user":
                allowed_norms.update(_collect_stutter_norms(entry.get("target", "")))

    out = translated_text
    for _ in range(3):
        matches = list(_STUTTER_PAREN_RE.finditer(out))
        if not matches:
            break
        changed = False
        last_cut = len(out) + 1
        for m in reversed(matches):
            if m.end() > last_cut:
                continue
            hit = _match_left_stutter_span(
                out, m, source_paren_norms=source_paren_norms
            )
            if hit is None:
                continue
            remove_start, inner_norm = hit
            if inner_norm in allowed_norms:
                continue
            # Conserve 100% of OOXML `<tagN>` / `</tagN>` markers inside collapsed spans
            kept_tags = "".join(_INLINE_TAG_RE.findall(out[remove_start : m.end()]))
            out = out[:remove_start] + kept_tags + out[m.end() :]
            last_cut = remove_start
            changed = True
        if not changed:
            break
    return out


_MAX_PROMPT_TOKEN_CHARS = 300
_MAX_BRIEF_CHARS = 600


class _XlsxRootReached(Exception):
    """Internal sentinel terminating Expat prolog inspection at the root element."""


def _clean_prompt_token(
    val: str,
    sanitize_delimiter: bool = True,
    max_len: int = _MAX_PROMPT_TOKEN_CHARS,
) -> str:
    cleaned = (val or "").replace("\r", " ").replace("\n", " ").replace("\t", " ")
    cleaned = _CONTROL_CHAR_RE.sub("", cleaned)
    cleaned = cleaned.replace("`", "'")
    cleaned = _TAG_MARKER_INJECTION_RE.sub(r"‹\1tag", cleaned)
    cleaned = _WS_COLLAPSE_RE.sub(" ", cleaned).strip()
    if sanitize_delimiter:
        cleaned = cleaned.replace("|||", " / ")
    if max_len > 0 and len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip()
    return cleaned


def format_glossary_prompt_block(
    entries: list[dict[str, str]] | None,
    document_brief: str = "",
    sanitize_delimiter: bool = True,
) -> str:
    """Format 3-tier glossary and optional document context brief for system prompts."""
    blocks: list[str] = []

    brief_clean = _clean_prompt_token(
        document_brief or "",
        sanitize_delimiter=sanitize_delimiter,
        max_len=_MAX_BRIEF_CHARS,
    )
    if brief_clean:
        blocks.append(f"## DOCUMENT CONTEXT BRIEF\n{brief_clean}")

    norm_entries = normalize_glossary_entries(entries)
    if norm_entries:
        sorted_entries = sorted(
            norm_entries,
            key=lambda e: (-len(_nfkc(e["source"])), 0 if e["origin"] == "user" else 1),
        )
        user_entries = [e for e in sorted_entries if e["origin"] == "user"]
        auto_entries = [e for e in sorted_entries if e["origin"] == "auto"]

        if user_entries:
            lines = []
            for e in user_entries:
                src = _clean_prompt_token(e["source"], sanitize_delimiter)
                tgt = _clean_prompt_token(e["target"], sanitize_delimiter)
                ctx = _clean_prompt_token(e.get("context", ""), sanitize_delimiter)
                suffix = f" (Context: {ctx})" if ctx else ""
                lines.append(f"- `{src}` -> `{tgt}`{suffix}")
            blocks.append(
                "## USER GLOSSARY (MANDATORY OVERRIDE)\n"
                "Customer-supplied reference glossary. These translations have HIGHEST PRECEDENCE "
                "and MUST override any default domain or language skill suggestions. "
                "Match longest compound terms first:\n" + "\n".join(lines)
            )

        if auto_entries:
            lines = []
            for e in auto_entries:
                src = _clean_prompt_token(e["source"], sanitize_delimiter)
                tgt = _clean_prompt_token(e["target"], sanitize_delimiter)
                ctx = _clean_prompt_token(e.get("context", ""), sanitize_delimiter)
                suffix = f" ({ctx})" if ctx else ""
                lines.append(f"- `{src}` -> `{tgt}`{suffix}")
            blocks.append(
                "## DOCUMENT AUTO-GLOSSARY (SEED-GUIDED CONSISTENCY)\n"
                "Keep these recurring document terms strictly consistent across all sections and tables:\n"
                + "\n".join(lines)
            )

    return "\n\n".join(blocks)


def _matches_inflected_target(
    target_folded: str,
    trans_folded: str,
    target_lang: str | None = None,
) -> bool:
    """Check morphological inflections (plural/case/gender/article/conjugation) for non-analytic targets."""
    canon_tl = _canon_lang_hint(target_lang)
    if canon_tl in _ANALYTIC_TARGET_LANGS:
        return False

    if not canon_tl:
        if _VI_OR_TH_SCRIPT_RE.search(target_folded):
            return False
        if _CJK_IDEOGRAPH_RE.search(target_folded) and not _KANA_OR_HANGUL_RE.search(
            target_folded
        ):
            return False

    tgt_umlaut = _fold_umlaut_yo(target_folded)
    trans_umlaut = _fold_umlaut_yo(trans_folded)
    if tgt_umlaut and tgt_umlaut in trans_umlaut:
        return True

    tokens = _TARGET_WORD_TOKEN_RE.findall(target_folded)
    if not tokens:
        return False

    content_tokens = [t for t in tokens if len(t) >= 3] or tokens
    for tok in content_tokens:
        if re.search(r"[\u0600-\u06FF]", tok):
            ar_stem = tok[2:] if (tok.startswith("ال") and len(tok) >= 5) else tok
            if ar_stem.endswith("ة") and len(ar_stem) >= 4:
                ar_stem = ar_stem[:-1]
            if len(ar_stem) < 3:
                return False
            ar_pat = (
                rf"(?<![\u0600-\u06FF])(?:ال|[لبكفو]{{1,2}}(?:ال)?)?{re.escape(ar_stem)}"
            )
            if not re.search(ar_pat, trans_folded):
                return False
        elif re.search(r"[\uAC00-\uD7AF]", tok):
            if tok.endswith("하다") and len(tok) >= 4:
                ko_stem = tok[:-2]
            elif tok.endswith("다") and len(tok) >= 3:
                ko_stem = tok[:-1]
            else:
                ko_stem = tok
            if len(ko_stem) < 2 or ko_stem not in trans_folded:
                return False
        elif re.search(r"[\u3040-\u30FF]", tok):
            if tok.endswith("する") and len(tok) >= 4:
                ja_stem = tok[:-2]
            elif tok.endswith(("い", "る", "う", "く", "す", "つ", "ぬ", "ぶ", "む")) and len(tok) >= 4:
                ja_stem = tok[:-1]
            else:
                ja_stem = tok
            if len(ja_stem) < 2 or ja_stem not in trans_folded:
                return False
        else:
            tok_u = _fold_umlaut_yo(tok)
            if len(tok_u) <= 4:
                stem = tok_u
            elif len(tok_u) <= 6:
                stem = tok_u[: max(4, len(tok_u) - 2)]
            else:
                stem = tok_u[: max(5, len(tok_u) - 3)]
            pat = rf"(?<![{_WORD_BOUNDED_CHAR_CLASS}]){re.escape(stem)}"
            if not re.search(pat, trans_umlaut):
                return False

    return True


def find_missing_user_glossary_terms(
    source_text: str,
    translated_text: str,
    glossary: list[Any] | None,
    target_lang: str | None = None,
) -> list[dict[str, str]]:
    """Return mandatory `origin='user'` glossary entries violated in `translated_text`.

    Uses longest-source-first span masking across ALL glossary entries (including longer
    `origin='auto'` compounds) so a compound entry (e.g. `定期チケット`) masks its character
    span and prevents a shorter user sub-entry (`チケット`) from falsely flagging the
    compound's translation. Entries offering multiple `/` alternatives in `target` still
    mask their source span but skip strict literal check.
    """
    if not source_text or not glossary:
        return []

    all_entries = normalize_glossary_entries(glossary)
    if not any(e.get("origin", "user") == "user" for e in all_entries):
        return []

    all_entries.sort(
        key=lambda e: (
            -len(_nfkc(e["source"])),
            0 if e.get("origin", "user") == "user" else 1,
        )
    )
    src_nfkc = _nfkc(_strip_tags(source_text))
    trans_folded = _nfkc(_strip_tags(translated_text)).casefold()
    occupied = [False] * len(src_nfkc)

    missing: list[dict[str, str]] = []
    for entry in all_entries:
        needle_nfkc = _nfkc(entry["source"])
        spans = _find_term_spans(src_nfkc, needle_nfkc)
        unmasked_spans = [
            (s, e) for (s, e) in spans if not any(occupied[s:e])
        ]
        if not unmasked_spans:
            continue

        for s, e in unmasked_spans:
            for idx in range(s, e):
                occupied[idx] = True

        if entry.get("origin", "user") != "user":
            continue

        target_raw = entry["target"].strip()
        if "/" in target_raw:
            continue

        target_folded = _nfkc(target_raw).casefold()
        if (
            target_folded
            and target_folded not in trans_folded
            and not _matches_inflected_target(target_folded, trans_folded, target_lang)
        ):
            missing.append(entry)

    return missing


def extract_recurring_term_candidates(
    segments: list[dict[str, Any]],
    user_glossary: list[Any] | None = None,
    max_terms: int = 25,
    min_occurrences: int = 2,
) -> list[str]:
    """Extract top recurring domain/compound terms across `segments` not yet in `user_glossary`."""
    if not segments:
        return []

    user_keys = {
        _norm_source_key(e["source"])
        for e in normalize_glossary_entries(user_glossary)
    }

    cleaned_Per_Seg: list[str] = []
    candidate_pool: set[str] = set()

    for seg in segments:
        raw = _strip_tags(str(seg.get("text", "")))
        if not raw.strip():
            continue
        txt = _nfkc(raw)
        cleaned_Per_Seg.append(txt)

        for m in _BILINGUAL_PAIR_RE.finditer(txt):
            term = (m.group(1) or m.group(3) or "").strip(" *|-・:：")
            if 2 <= len(term) <= 24:
                candidate_pool.add(term)

        for rx in (
            _CJK_MIXED_COMPOUND_RE,
            _KATAKANA_TERM_RE,
            _KANJI_COMPOUND_RE,
            _HANGUL_TERM_RE,
            _LATIN_TITLE_TERM_RE,
            _CYRILLIC_TERM_RE,
            _ARABIC_TERM_RE,
            _DEVANAGARI_TERM_RE,
            _THAI_TERM_RE,
        ):
            for m in rx.finditer(txt):
                tok = m.group(0).strip()
                if tok in _JA_STOP_KANJI:
                    continue
                if tok.isascii() and len(tok) <= 3 and tok.isupper():
                    # Standalone uppercase acronyms (API, SLA, RAG) stay in English anyway
                    continue
                if 2 <= len(tok) <= 28:
                    candidate_pool.add(tok)

    if not candidate_pool or not cleaned_Per_Seg:
        return []

    scored: list[tuple[int, int, str]] = []
    for cand in candidate_pool:
        key = _norm_source_key(cand)
        if key in user_keys:
            continue
        seg_hits = sum(
            1 for seg_txt in cleaned_Per_Seg if bool(_find_term_spans(seg_txt, cand))
        )
        if seg_hits >= min_occurrences:
            scored.append((seg_hits, len(cand), cand))

    # Rank by frequency descending, then compound length descending, then lexical order
    scored.sort(key=lambda item: (-item[0], -item[1], item[2]))

    selected: list[str] = []
    for _, _, cand in scored:
        if len(selected) >= max_terms:
            break
        selected.append(cand)
    return selected


# ── Multi-Format Glossary File / Bytes Parsing (.csv, .tsv, .xlsx, .json) ──


def _decode_text_bytes(content: bytes) -> str:
    if content.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return content.decode("utf-16")
        except UnicodeDecodeError:
            pass
    elif b"\x00" in content[:4096]:
        for u16 in ("utf-16-le", "utf-16-be", "utf-16"):
            try:
                decoded = content.decode(u16)
                if "\x00" not in decoded:
                    return decoded
            except UnicodeDecodeError:
                continue

    for enc in ("utf-8-sig", "utf-8", "cp932", "shift_jis", "cp1252"):
        try:
            return content.decode(enc)
        except UnicodeDecodeError:
            continue
    raise GlossaryFormatError(
        "Glossary file must be encoded in UTF-8, UTF-16, Shift-JIS (CP932), or CP1252."
    )


def _col_letters_to_index(col_letters: str) -> int:
    idx = 0
    for ch in col_letters.upper():
        if "A" <= ch <= "Z":
            idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return max(idx - 1, 0)


def _collect_xlsx_text(el: ET.Element) -> str:
    """Extract `<t>` text from an XLSX string container while skipping `<rPh>` furigana subtrees."""
    parts: list[str] = []

    def _walk(node: ET.Element) -> None:
        if node.tag.endswith("}rPh") or node.tag == "rPh":
            return
        if (node.tag.endswith("}t") or node.tag == "t") and node.text:
            parts.append(node.text)
        for child in node:
            _walk(child)

    _walk(el)
    return "".join(parts)


def _detect_xlsx_multibyte_encoding(data: bytes) -> str | None:
    """Detect UTF-16/UTF-32 XML encodings with or without BOM and arbitrary leading whitespace."""
    if data.startswith(b"\xff\xfe\x00\x00") or data.startswith(b"\x00\x00\xfe\xff"):
        return "utf-32"
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "utf-16"

    lt_pos = data.find(b"<")
    if lt_pos != -1:
        if lt_pos + 3 < len(data) and data[lt_pos : lt_pos + 4] == b"<\x00\x00\x00" and lt_pos % 4 == 0:
            return "utf-32-le"
        if lt_pos >= 3 and data[lt_pos - 3 : lt_pos + 1] == b"\x00\x00\x00<" and (lt_pos - 3) % 4 == 0:
            return "utf-32-be"
        if lt_pos + 1 < len(data) and data[lt_pos : lt_pos + 2] == b"<\x00" and lt_pos % 2 == 0:
            return "utf-16-le"
        if lt_pos >= 1 and data[lt_pos - 1 : lt_pos + 1] == b"\x00<" and (lt_pos - 1) % 2 == 0:
            return "utf-16-be"

    window = data[: min(len(data), 65536)]
    if b"\x00" in window:
        for cand, align in (
            ("utf-32-le", 4),
            ("utf-32-be", 4),
            ("utf-16-le", 2),
            ("utf-16-be", 2),
        ):
            trimmed = window[: len(window) - (len(window) % align)]
            if not trimmed:
                continue
            try:
                sample = trimmed.decode(cand)
                if "\x00" not in sample and ("<" in sample or sample.strip() == ""):
                    return cand
            except UnicodeDecodeError:
                continue
    return None


def _normalize_xlsx_xml_probe(data: bytes) -> bytes:
    """Normalize UTF-16/UTF-32 XML streams to UTF-8 for universal DTD inspection."""
    enc = _detect_xlsx_multibyte_encoding(data)
    if enc is None:
        stripped_head = data.lstrip()
        if stripped_head.startswith(b"<?xml"):
            lead_ws = len(data) - len(stripped_head)
            end_decl = data.find(b"?>", lead_ws, lead_ws + 512)
            if end_decl != -1:
                decl = data[lead_ws : end_decl + 2].decode("ascii", errors="ignore")
                decl_fixed = _XML_ENC_ATTR_RE.sub(r'\1"UTF-8"', decl, count=1)
                if decl_fixed != decl:
                    return data[:lead_ws] + decl_fixed.encode("ascii") + data[end_decl + 2 :]
        return data

    txt = data.decode(enc, errors="replace")
    stripped_txt = txt.lstrip()
    if stripped_txt.startswith("<?xml"):
        lead_chars = len(txt) - len(stripped_txt)
        end_decl = txt.find("?>", lead_chars)
        if end_decl != -1:
            txt = (
                txt[:lead_chars]
                + _XML_ENC_ATTR_RE.sub(r'\1"UTF-8"', txt[lead_chars : end_decl + 2], count=1)
                + txt[end_decl + 2 :]
            )
    return txt.encode("utf-8")


def _reject_xlsx_dtd(raw: bytes) -> None:
    """Reject DTD or ENTITY declarations across UTF-8, UTF-16, and UTF-32 XML streams."""

    def _forbid(*_args) -> None:
        raise GlossaryFormatError(
            "XLSX XML contains forbidden DTD or ENTITY declarations."
        )

    def _on_root(*_args) -> None:
        raise _XlsxRootReached()

    probe = _normalize_xlsx_xml_probe(raw)
    ep = expat.ParserCreate()
    ep.StartDoctypeDeclHandler = _forbid
    ep.EntityDeclHandler = _forbid
    ep.UnparsedEntityDeclHandler = _forbid
    ep.NotationDeclHandler = _forbid
    ep.ExternalEntityRefHandler = _forbid
    ep.StartElementHandler = _on_root

    chunk_bytes = 64 * 1024
    try:
        offset = 0
        while offset < len(probe):
            chunk = probe[offset : offset + chunk_bytes]
            offset += chunk_bytes
            ep.Parse(chunk, offset >= len(probe))
    except _XlsxRootReached:
        return
    except GlossaryFormatError:
        raise
    except (expat.ExpatError, UnicodeError):
        full_txt = probe.decode("utf-8", errors="ignore").replace("\x00", "")
        stripped = re.sub(r"<!--.*?-->", "", full_txt, flags=re.DOTALL)
        stripped = re.sub(r"<!\[CDATA\[.*?\]\]>", "", stripped, flags=re.DOTALL)
        if _XML_DTD_TEXT_RE.search(stripped):
            _forbid()


def _safe_xlsx_xml(zf: zipfile.ZipFile, member: str) -> ET.Element:
    """Read and parse an XML member from `.xlsx` with cumulative 64MB zip-bomb and DTD/entity protection."""
    try:
        info = zf.getinfo(member)
    except KeyError as exc:
        raise GlossaryFormatError(f"Missing XML member in .xlsx glossary: {member}") from exc

    cumulative = int(getattr(zf, "_xlsx_cumulative_bytes", 0))
    if (
        info.file_size > _MAX_XLSX_XML_BYTES
        or cumulative + info.file_size > _MAX_XLSX_XML_BYTES
    ):
        raise GlossaryFormatError("XLSX XML stream exceeds maximum safe uncompressed size.")

    remaining_budget = _MAX_XLSX_XML_BYTES - cumulative
    try:
        with zf.open(info) as fp:
            raw = fp.read(remaining_budget + 1)
    except (zipfile.BadZipFile, RuntimeError, zlib.error, EOFError) as exc:
        raise GlossaryFormatError(f"Corrupted ZIP stream in .xlsx glossary ({member}).") from exc

    if len(raw) > remaining_budget:
        raise GlossaryFormatError("XLSX XML stream exceeds maximum safe uncompressed size.")

    try:
        setattr(zf, "_xlsx_cumulative_bytes", cumulative + len(raw))
    except Exception:
        pass

    _reject_xlsx_dtd(raw)

    try:
        return ET.fromstring(raw)
    except ET.ParseError as exc:
        raise GlossaryFormatError(
            f"Malformed XML in .xlsx glossary ({member}): {exc}"
        ) from exc


def _read_xlsx_sheets(content: bytes) -> list[list[list[str]]]:
    """Parse all non-empty `.xlsx` worksheets in workbook order using safe XML parsing."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(content))
    except zipfile.BadZipFile as exc:
        raise GlossaryFormatError("Invalid .xlsx file (corrupted ZIP archive).") from exc

    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_GLOSSARY_ENTRIES:
            raise GlossaryFormatError(
                f"XLSX glossary archive exceeds maximum allowed ZIP entries ({MAX_GLOSSARY_ENTRIES})."
            )
        if sum(max(0, info.file_size) for info in infos) > _MAX_XLSX_XML_BYTES:
            raise GlossaryFormatError(
                "XLSX XML stream exceeds maximum safe uncompressed size."
            )
        names = {info.filename for info in infos}
        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in names:
            ss_root = _safe_xlsx_xml(zf, "xl/sharedStrings.xml")
            for si in ss_root:
                if si.tag.endswith("}si") or si.tag == "si":
                    shared_strings.append(_collect_xlsx_text(si))

        # Resolve worksheets in workbook order (fallback to xl/worksheets/sheet*.xml)
        sheet_paths: list[str] = []
        if "xl/workbook.xml" in names and "xl/_rels/workbook.xml.rels" in names:
            rels_root = _safe_xlsx_xml(zf, "xl/_rels/workbook.xml.rels")
            rid_to_target: dict[str, str] = {}
            for rel in rels_root.iter():
                if rel.tag.endswith("}Relationship") or rel.tag == "Relationship":
                    rid = rel.attrib.get("Id", "")
                    target = rel.attrib.get("Target", "").lstrip("/")
                    if rid and target:
                        if not target.startswith("xl/"):
                            target = f"xl/{target}"
                        rid_to_target[rid] = target

            wb_root = _safe_xlsx_xml(zf, "xl/workbook.xml")
            for sh in wb_root.iter():
                if sh.tag.endswith("}sheet") or sh.tag == "sheet":
                    rid = ""
                    for k, v in sh.attrib.items():
                        if k.endswith("}id") or k == "r:id":
                            rid = v
                            break
                    target = rid_to_target.get(rid, "")
                    if target in names:
                        sheet_paths.append(target)

        if not sheet_paths:
            sheet_paths = sorted(
                n for n in names if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")
            )

        if not sheet_paths:
            raise GlossaryFormatError("Invalid .xlsx file: no worksheet XML found.")

        sheets: list[list[list[str]]] = []
        for spath in sheet_paths:
            ws_root = _safe_xlsx_xml(zf, spath)
            sheet_rows: list[list[str]] = []
            for row_el in ws_root.iter():
                if not (row_el.tag.endswith("}row") or row_el.tag == "row"):
                    continue
                cells_by_col: dict[int, str] = {}
                next_col = 0
                for c_el in row_el:
                    if not (c_el.tag.endswith("}c") or c_el.tag == "c"):
                        continue
                    ref = c_el.attrib.get("r", "")
                    m_ref = _CELL_REF_RE.match(ref)
                    col_idx = _col_letters_to_index(m_ref.group(1)) if m_ref else next_col
                    next_col = col_idx + 1

                    c_type = c_el.attrib.get("t", "")
                    val_text = ""
                    if c_type in ("e", "b"):
                        # Skip Excel formula error (#REF!, #N/A) and boolean (0/1) cells
                        val_text = ""
                    elif c_type == "inlineStr":
                        val_text = _collect_xlsx_text(c_el)
                    else:
                        v_el = next(
                            (
                                ch
                                for ch in c_el
                                if ch.tag.endswith("}v") or ch.tag == "v"
                            ),
                            None,
                        )
                        raw_v = v_el.text if (v_el is not None and v_el.text is not None) else ""
                        if c_type == "s" and raw_v.isdigit():
                            s_idx = int(raw_v)
                            if 0 <= s_idx < len(shared_strings):
                                val_text = shared_strings[s_idx]
                        else:
                            val_text = raw_v

                    cells_by_col[col_idx] = val_text.strip()

                if cells_by_col:
                    max_col = max(cells_by_col.keys())
                    row_vals = [cells_by_col.get(i, "") for i in range(max_col + 1)]
                    if any(row_vals):
                        sheet_rows.append(row_vals)
            if sheet_rows:
                sheets.append(sheet_rows)

        return sheets


def _detect_header_columns(
    non_empty: list[list[str]],
    source_lang: str | None = None,
    target_lang: str | None = None,
) -> tuple[int, int, int | None, int] | None:
    """Detect `(src_col, tgt_col, ctx_col, start_idx)` from up to the first 10 rows."""
    canon_src = _canon_lang_hint(source_lang)
    canon_tgt = _canon_lang_hint(target_lang)

    for r_idx, row in enumerate(non_empty[:10]):
        lowered = [_nfkc(c).strip().lower() for c in row]
        dir_src = next(
            (i for i, h in enumerate(lowered) if h in _DIRECTIONAL_SOURCE_ALIASES),
            None,
        )
        dir_tgt = next(
            (
                i
                for i, h in enumerate(lowered)
                if i != dir_src and h in _DIRECTIONAL_TARGET_ALIASES
            ),
            None,
        )
        lang_cols = [
            (i, _LANGUAGE_HEADER_TO_CODE[h])
            for i, h in enumerate(lowered)
            if h in _LANGUAGE_HEADER_TO_CODE
        ]

        src_col: int | None = None
        tgt_col: int | None = None

        if dir_src is not None and dir_tgt is not None:
            src_col, tgt_col = dir_src, dir_tgt
        elif dir_src is not None and dir_tgt is None:
            src_col = dir_src
            other_langs = [(i, code) for i, code in lang_cols if i != dir_src]
            if other_langs:
                tgt_col = next(
                    (i for i, code in other_langs if canon_tgt and code == canon_tgt),
                    other_langs[0][0],
                )
            elif len(row) >= 2:
                tgt_col = next(
                    (
                        i
                        for i, h in enumerate(lowered)
                        if i != dir_src
                        and h not in _CONTEXT_HEADER_ALIASES
                        and h not in _INDEX_HEADER_ALIASES
                        and bool(h)
                    ),
                    None,
                )
        elif dir_tgt is not None and dir_src is None:
            tgt_col = dir_tgt
            other_langs = [(i, code) for i, code in lang_cols if i != dir_tgt]
            if other_langs:
                if canon_src:
                    src_col = next(
                        (i for i, code in other_langs if code == canon_src),
                        other_langs[0][0],
                    )
                else:
                    src_col = next(
                        (i for i, code in other_langs if code != "en"),
                        other_langs[0][0],
                    )
            elif len(row) >= 2:
                src_col = next(
                    (
                        i
                        for i, h in enumerate(lowered)
                        if i != dir_tgt
                        and h not in _CONTEXT_HEADER_ALIASES
                        and h not in _INDEX_HEADER_ALIASES
                        and bool(h)
                    ),
                    None,
                )
        elif len(lang_cols) >= 2:
            matched_src = (
                next((i for i, code in lang_cols if code == canon_src), None)
                if canon_src
                else None
            )
            matched_tgt = (
                next(
                    (
                        i
                        for i, code in lang_cols
                        if code == canon_tgt and i != matched_src
                    ),
                    None,
                )
                if canon_tgt
                else None
            )
            if matched_src is not None and matched_tgt is not None:
                src_col, tgt_col = matched_src, matched_tgt
            elif matched_src is not None:
                src_col = matched_src
                tgt_col = next(i for i, _ in lang_cols if i != matched_src)
            elif matched_tgt is not None:
                tgt_col = matched_tgt
                other_cols = [(i, code) for i, code in lang_cols if i != matched_tgt]
                # On 3+ language glossaries (e.g. EN, JA, VI) when source_lang is 'auto',
                # prefer a non-English source column rather than defaulting to the EN gloss column.
                src_col = next(
                    (i for i, code in other_cols if code != "en"),
                    other_cols[0][0],
                )
            else:
                src_col, tgt_col = lang_cols[0][0], lang_cols[1][0]

        if src_col is not None and tgt_col is not None:
            ctx_col = next(
                (
                    i
                    for i, h in enumerate(lowered)
                    if i not in (src_col, tgt_col) and h in _CONTEXT_HEADER_ALIASES
                ),
                None,
            )
            return src_col, tgt_col, ctx_col, r_idx + 1

    return None


def _read_xlsx_rows(
    content: bytes,
    source_lang: str | None = None,
    target_lang: str | None = None,
) -> list[list[str]]:
    """Select the primary glossary worksheet from `.xlsx`, skipping cover/metadata tabs."""
    sheets = _read_xlsx_sheets(content)
    if not sheets:
        return []

    first_header_sheet: list[list[str]] | None = None
    for sheet_rows in sheets:
        non_empty = [
            [str(cell or "").strip() for cell in row]
            for row in sheet_rows
            if row and any(str(cell or "").strip() for cell in row)
        ]
        if _detect_header_columns(non_empty, source_lang, target_lang) is not None:
            if first_header_sheet is None:
                first_header_sheet = sheet_rows
            if _extract_entries_from_rows(sheet_rows, source_lang, target_lang):
                return sheet_rows

    if first_header_sheet is not None:
        return first_header_sheet

    # Headerless fallback: pick the first sheet with at least 2 non-empty cells in a row
    for sheet_rows in sheets:
        if any(sum(1 for c in r if str(c or "").strip()) >= 2 for r in sheet_rows):
            return sheet_rows

    return sheets[0]


def _extract_entries_from_rows(
    rows: list[list[str]],
    source_lang: str | None = None,
    target_lang: str | None = None,
) -> list[dict[str, str]]:
    """Map tabular rows (`CSV` / `TSV` / `XLSX`) into normalized user glossary entries."""
    non_empty = [
        [str(cell or "").strip() for cell in row]
        for row in rows
        if row and any(str(cell or "").strip() for cell in row)
    ]
    if not non_empty:
        return []

    detected = _detect_header_columns(non_empty, source_lang, target_lang)
    if detected is not None:
        src_col, tgt_col, ctx_col, start_idx = detected
    else:
        src_col = 0
        tgt_col = 1
        ctx_col = 2
        start_idx = 0

    raw_items: list[dict[str, str]] = []
    for row in non_empty[start_idx:]:
        src = row[src_col].strip() if src_col < len(row) else ""
        tgt = row[tgt_col].strip() if tgt_col < len(row) else ""
        ctx = (
            row[ctx_col].strip()
            if (ctx_col is not None and ctx_col < len(row))
            else ""
        )
        if src and tgt:
            raw_items.append(
                {
                    "source": src,
                    "target": tgt,
                    "context": ctx,
                    "origin": "user",
                }
            )

    normalized = normalize_glossary_entries(raw_items, default_origin="user")
    if len(normalized) > MAX_GLOSSARY_ENTRIES:
        raise GlossaryFormatError(
            f"Glossary exceeds maximum limit of {MAX_GLOSSARY_ENTRIES} entries."
        )
    return normalized


def parse_glossary_bytes(
    content: bytes,
    filename: str,
    source_lang: str | None = None,
    target_lang: str | None = None,
) -> list[dict[str, str]]:
    """Parse glossary bytes from `.csv`, `.tsv`, `.xlsx`, or `.json`."""
    ext = os.path.splitext(filename or "")[1].lower()
    if ext not in SUPPORTED_GLOSSARY_EXTENSIONS:
        raise GlossaryFormatError(
            f"Unsupported glossary file format '{ext or filename}'. "
            f"Supported formats: .csv, .tsv, .xlsx, .json"
        )

    if not content:
        raise GlossaryFormatError("Glossary file is empty.")

    if ext == ".json":
        text = _decode_text_bytes(content)
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise GlossaryFormatError(f"Invalid JSON glossary: {exc}") from exc

        if isinstance(data, dict) and isinstance(data.get("terms"), list):
            data = data["terms"]
        elif isinstance(data, dict):
            # Support flat mapping {"原文": "訳語"}
            if all(isinstance(k, str) and isinstance(v, str) for k, v in data.items()):
                data = [{"source": k, "target": v} for k, v in data.items()]
            else:
                raise GlossaryFormatError(
                    "JSON glossary must be an array of term objects."
                )

        if not isinstance(data, list):
            raise GlossaryFormatError("JSON glossary must be an array of term objects.")

        valid_items: list[dict[str, Any]] = []
        for item in data:
            if not isinstance(item, dict):
                raise GlossaryFormatError("Each JSON glossary entry must be an object.")
            if not item:
                # Skip completely empty object `{}` gracefully like blank CSV/XLSX rows
                continue
            has_src_key = any(k in item for k in ("source", "source_text", "src", "jp"))
            has_tgt_key = any(k in item for k in ("target", "target_text", "tgt", "vi"))
            if not (has_src_key and has_tgt_key):
                raise GlossaryFormatError(
                    "Each JSON glossary entry must include 'source'/'target' (or 'source_text'/'target_text')."
                )
            src_val = _extract_field(item, ("source", "source_text", "src", "jp"))
            tgt_val = _extract_field(item, ("target", "target_text", "tgt", "vi"))
            if not src_val or not tgt_val:
                # Skip partially blank rows gracefully (consistent with CSV/TSV/XLSX)
                continue
            valid_items.append(item)

        normalized = normalize_glossary_entries(valid_items, default_origin="user")
        if len(normalized) > MAX_GLOSSARY_ENTRIES:
            raise GlossaryFormatError(
                f"Glossary exceeds maximum limit of {MAX_GLOSSARY_ENTRIES} entries."
            )
        return normalized

    if ext == ".xlsx":
        rows = _read_xlsx_rows(content, source_lang=source_lang, target_lang=target_lang)
        return _extract_entries_from_rows(
            rows, source_lang=source_lang, target_lang=target_lang
        )

    text = _decode_text_bytes(content)
    delimiter = "\t" if ext == ".tsv" else ","
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    rows: list[list[str]] = []
    max_raw_rows = MAX_GLOSSARY_ENTRIES * 5 + 50
    for row in reader:
        rows.append(row)
        if len(rows) > max_raw_rows:
            raise GlossaryFormatError(
                f"Glossary exceeds maximum limit of {MAX_GLOSSARY_ENTRIES} entries."
            )
    return _extract_entries_from_rows(
        rows, source_lang=source_lang, target_lang=target_lang
    )


def load_glossary_file(
    path: str,
    source_lang: str | None = None,
    target_lang: str | None = None,
) -> list[dict[str, str]]:
    """Load and normalize a user glossary file from disk (`.csv`, `.tsv`, `.xlsx`, `.json`)."""
    with open(path, "rb") as f:
        content = f.read()
    return parse_glossary_bytes(
        content,
        os.path.basename(path),
        source_lang=source_lang,
        target_lang=target_lang,
    )
