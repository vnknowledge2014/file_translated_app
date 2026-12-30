"""Universal language detection and text utilities.

Provides:
- has_source_language(): Check if text contains a specific language's characters
- detect_language(): Auto-detect the dominant language of text
- analyze_segment(): Deep analysis of mixed-language segments (composition, English terms)
- chunk_text(): Language-aware sentence-boundary text splitting

Usage:
    from infitrans.utils.language_detect import has_source_language, detect_language, analyze_segment

    has_source_language("これはテスト", "ja")  # True
    detect_language("これはテスト")             # "ja"
    analyze_segment("APIキーを設定する")        # {"dominant": "ja", "has_english": True, ...}
"""

from __future__ import annotations

import re
from functools import lru_cache

from infitrans.languages import get_language, SUPPORTED_LANGUAGES
from infitrans.domains import get_domain

try:
    from fast_langdetect import detect as ft_detect

    _HAS_FAST_LANGDETECT = True
except ImportError:
    _HAS_FAST_LANGDETECT = False


_KANA_RE = re.compile(r"[\u3040-\u309F\u30A0-\u30FF\uFF66-\uFF9F]")
_JP_EXCLUSIVE_RE = re.compile(r"[\u3040-\u309F\u30A0-\u30FF\uFF66-\uFF9F々〆ヵヶ]")
_VI_EXCLUSIVE_RE = re.compile(r"[\u1EA0-\u1EF9\u01A0-\u01B4\u0110\u0111]")

# Standalone code/API identifiers (multi-hump PascalCase, camelCase, snake_case, dotted IDs, HTTP routes).
_CODE_IDENTIFIER_RE = re.compile(
    r"^(?:"
    r"_[A-Za-z0-9][A-Za-z0-9_]*"
    r"|[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+"
    r"|[a-z][a-z0-9]*[A-Z][A-Za-z0-9]*"
    r"|[A-Z][a-z0-9]+(?:[A-Z]+[a-z0-9]*)+"
    r"|[A-Z]{2,}(?!(?:s|es)$)[a-z][A-Za-z0-9]*"
    r"|[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+"
    r"|(?:(?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+)?/[A-Za-z0-9_./{}:*?=-]+"
    r")$"
)


@lru_cache(maxsize=4096)
def _classify_han_char(ch: str) -> tuple[bool, bool, bool]:
    """Classify a CJK ideograph against GB2312 (Simp), Big5 (Trad), and EUC-JP (JIS).

    Returns:
        (in_gb2312, in_big5, in_jis)
    """
    in_gb = True
    in_b5 = True
    in_jis = True
    try:
        ch.encode("gb2312")
    except UnicodeEncodeError:
        in_gb = False
    try:
        ch.encode("big5")
    except UnicodeEncodeError:
        in_b5 = False
    try:
        ch.encode("euc_jp")
    except UnicodeEncodeError:
        in_jis = False
    return in_gb, in_b5, in_jis


def count_cjk_variant_markers(text: str) -> tuple[int, int, int, int]:
    """Count Traditional-only, Simplified-only, non-JIS Simp, and non-JIS Trad Han chars.

    Returns:
        (trad_only, simp_only, non_jis_simp, non_jis_trad)
    """
    trad_only = 0
    simp_only = 0
    non_jis_simp = 0
    non_jis_trad = 0
    for ch in text:
        if "\u4e00" <= ch <= "\u9fff":
            in_gb, in_b5, in_jis = _classify_han_char(ch)
            if in_b5 and not in_gb:
                trad_only += 1
                if not in_jis:
                    non_jis_trad += 1
            elif in_gb and not in_b5:
                simp_only += 1
                if not in_jis:
                    non_jis_simp += 1
    return trad_only, simp_only, non_jis_simp, non_jis_trad


def disambiguate_chinese_variant(text: str, default: str = "zh") -> str:
    """Distinguish Simplified ('zh') vs Traditional ('zh-TW') Chinese."""
    trad_only, simp_only, _, _ = count_cjk_variant_markers(text)
    if trad_only > simp_only:
        return "zh-TW"
    if simp_only > trad_only:
        return "zh"
    return default


def _fasttext_detect(text: str) -> tuple[str | None, float]:
    """Detect language using fast-langdetect (compatible with v1.x and v0.x).

    Returns:
        Tuple of (lang_code, confidence). lang_code is None if unavailable.
    """
    if not _HAS_FAST_LANGDETECT or not text:
        return None, 0.0
    clean = " ".join(text.split())
    if len(clean) < 3:
        return None, 0.0
    try:
        try:
            result = ft_detect(clean, model="lite")
        except TypeError:
            try:
                result = ft_detect(clean, low_memory=True)
            except TypeError:
                result = ft_detect(clean)

        if isinstance(result, list):
            if not result:
                return None, 0.0
            item = result[0]
        elif isinstance(result, dict):
            item = result
        else:
            return None, 0.0

        lang = item.get("lang")
        score = float(item.get("score", 0.0) or 0.0)
        if not isinstance(lang, str) or not lang:
            return None, 0.0

        lang_norm = lang.strip().lower()
        if lang_norm in ("zh", "zh-cn", "zh-hans", "wuu", "yue"):
            if _KANA_RE.search(clean):
                return "ja", score
            return disambiguate_chinese_variant(clean, default="zh"), score
        if lang_norm in ("zh-tw", "zh-hk", "zh-hant"):
            if _KANA_RE.search(clean):
                return "ja", score
            return "zh-TW", score
        if lang_norm in ("id", "ms"):
            return "id", score
        if lang_norm in SUPPORTED_LANGUAGES:
            return lang_norm, score
        return lang_norm, score
    except Exception:
        return None, 0.0


# Symbols that are commonly retained as visual markers and should NOT
# trigger source-language detection when they appear alone.
_SHARED_SYMBOLS = set("・ー〇△×◯●■□▲▼★☆◆※　【】")

# ── English technical term detection ──
# Matches sequences of ASCII letters/identifiers (2+ chars) that look like English words/terms.
# Includes snake_case, camelCase, PascalCase, UPPERCASE, and dotted terms (e.g. "api.v2").
_ENGLISH_TOKEN_RE = re.compile(
    r"""
    (?<![A-Za-z0-9_])                              # Not preceded by ASCII identifier char
    (
        _[A-Za-z0-9][A-Za-z0-9_]*                  # Leading-underscore symbol: _user_id
        | [A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+   # snake_case / SCREAMING_SNAKE_CASE
        | [a-z][a-z0-9]*[A-Z][A-Za-z0-9]*          # camelCase: getUserById
        | [A-Z][a-z0-9]+(?:[A-Z]+[a-z0-9]*)+       # PascalCase: GetFAQCategories, UserInfo
        | [A-Z]{2,}(?!(?:s|es)$)[a-z][A-Za-z0-9]*  # Acronym-prefixed PascalCase: FAQId, OAuthToken
        | [A-Z]{2,}                                # ACRONYMS: API, HTTP, SQL, AWS
        | [A-Z][a-z]+                              # Capitalized words: Docker, Python
        | [a-z]{2,}                                # lowercase words: docker, api, config
    )
    (?:\.[A-Za-z0-9_]+)*                           # Optional dotted suffix: api.v2, node.js
    (?![A-Za-z0-9_])                               # Not followed by ASCII identifier char
    """,
    re.VERBOSE,
)

# Common English stop-words that should NOT be treated as "technical terms to preserve".
# These are functional words that are normally translated.
_ENGLISH_STOP_WORDS = frozenset(
    {
        "a",
        "an",
        "the",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "being",
        "have",
        "has",
        "had",
        "do",
        "does",
        "did",
        "will",
        "would",
        "shall",
        "should",
        "may",
        "might",
        "must",
        "can",
        "could",
        "and",
        "or",
        "but",
        "if",
        "then",
        "else",
        "when",
        "where",
        "how",
        "what",
        "which",
        "who",
        "whom",
        "this",
        "that",
        "these",
        "those",
        "it",
        "its",
        "he",
        "she",
        "we",
        "they",
        "you",
        "me",
        "him",
        "her",
        "us",
        "them",
        "my",
        "your",
        "his",
        "our",
        "their",
        "in",
        "on",
        "at",
        "to",
        "for",
        "of",
        "with",
        "by",
        "from",
        "as",
        "into",
        "about",
        "between",
        "through",
        "after",
        "before",
        "not",
        "no",
        "yes",
        "so",
        "than",
        "too",
        "very",
        "just",
        "also",
        "up",
        "out",
        "off",
        "over",
        "under",
    }
)


@lru_cache(maxsize=32)
def _build_char_regex(lang_code: str) -> re.Pattern:
    """Build a compiled regex for detecting characters of a specific language.

    Args:
        lang_code: ISO 639-1 language code.

    Returns:
        Compiled regex pattern matching any character in the language's ranges.
    """
    profile = get_language(lang_code)
    if not profile.char_ranges:
        return re.compile(r"(?!)")  # Never matches

    parts = []
    for start, end in profile.char_ranges:
        if end <= 0xFFFF:
            parts.append(f"\\u{start:04X}-\\u{end:04X}")
        else:
            # Supplementary Unicode plane — use surrogate-safe pattern
            parts.append(f"\\U{start:08X}-\\U{end:08X}")
    pattern = f"[{''.join(parts)}]"
    return re.compile(pattern)


def _strip_shared_symbols(text: str) -> str:
    """Remove shared visual symbols from text for detection purposes."""
    return "".join(c for c in text if c not in _SHARED_SYMBOLS)


def has_source_language(
    text: str | None, lang_code: str, target_lang: str | None = None
) -> bool:
    """Return True if text contains untranslated text/characters from the source language.

    Args:
        text: Input string, may be None.
        lang_code: ISO 639-1 / BCP-47 code of the source language to detect.
                   If 'auto', returns False since we cannot reliably detect an unknown language.
        target_lang: Optional target language code to prevent false positives when scripts overlap.

    Returns:
        True if source-language text/characters are detected.
    """
    if not text or lang_code == "auto":
        return False

    try:
        source_profile = get_language(lang_code)
    except ValueError:
        return False

    target_profile = None
    if target_lang and target_lang != "auto":
        try:
            target_profile = get_language(target_lang)
        except ValueError:
            target_profile = None

    stripped = _strip_shared_symbols(text.strip())
    if not stripped:
        return False

    src_code = source_profile.code
    tgt_code = target_profile.code if target_profile else None

    # Same-language check is not a cross-language leak
    if tgt_code == src_code:
        return False

    # ── CJK Cross-Pair Disambiguation (ja, zh, zh-TW) ──
    if src_code == "ja" and tgt_code in ("zh", "zh-TW"):
        # Shared Kanji/Han is valid in Chinese; only Kana / kokuji indicates Japanese residue.
        return bool(_JP_EXCLUSIVE_RE.search(stripped))

    if src_code == "zh" and tgt_code == "zh-TW":
        _, simp_only, _, _ = count_cjk_variant_markers(stripped)
        return simp_only > 0

    if src_code == "zh-TW" and tgt_code == "zh":
        trad_only, _, _, _ = count_cjk_variant_markers(stripped)
        return trad_only > 0

    if src_code == "zh" and tgt_code == "ja":
        _, _, non_jis_simp, _ = count_cjk_variant_markers(stripped)
        if non_jis_simp > 0:
            return True
        if _KANA_RE.search(stripped):
            return False
        lang, conf = _fasttext_detect(stripped)
        return bool(lang == "zh" and conf > 0.65)

    if src_code == "zh-TW" and tgt_code == "ja":
        _, _, _, non_jis_trad = count_cjk_variant_markers(stripped)
        if non_jis_trad > 0:
            return True
        if _KANA_RE.search(stripped):
            return False
        lang, conf = _fasttext_detect(stripped)
        return bool(lang in ("zh-TW", "zh") and conf > 0.65)

    if src_code in ("zh", "zh-TW") and tgt_code is None:
        regex = _build_char_regex(src_code)
        if not regex.search(stripped):
            return False
        trad_only, simp_only, _, _ = count_cjk_variant_markers(stripped)
        if src_code == "zh" and trad_only > simp_only:
            return False
        if src_code == "zh-TW" and simp_only > trad_only:
            return False
        return True

    # ── Latin-Script Source Languages (en, fr, de, es, pt, id, vi) ──
    if source_profile.script == "latin":
        if _CODE_IDENTIFIER_RE.match(stripped):
            return False
        if src_code == "vi" and tgt_code != "vi" and _VI_EXCLUSIVE_RE.search(stripped):
            return True
        if _HAS_FAST_LANGDETECT:
            lang, conf = _fasttext_detect(stripped)
            return bool(lang == src_code and conf > 0.55)
        if target_profile and target_profile.script == "latin":
            return False
        regex = _build_char_regex(src_code)
        return bool(regex.search(stripped))

    # ── Non-Latin Scripts (ko, ru, ar, th, hi, ja->non-CJK, zh->non-CJK) ──
    if target_profile and source_profile.script == target_profile.script:
        lang, conf = _fasttext_detect(stripped)
        return bool(lang == src_code and conf > 0.6)

    regex = _build_char_regex(src_code)
    return bool(regex.search(stripped))


def detect_document_language(
    segments: list[dict], max_chars: int = 20_000
) -> str | None:
    """Detect the source language of a whole document.

    Per-segment detection cannot separate Japanese from Chinese when a segment
    is pure kanji — and Japanese business documents are full of kanji-only
    headings ("作成者", "項目名", "説明"). Sampling only the first few segments
    therefore misclassified entire Japanese documents as Chinese, which then
    selected the wrong source-language prompt rules and the wrong character set
    for source-leak detection.

    Kana is decisive and only needs to appear once, so scan the whole document
    for it before falling back to aggregate FastText / Unicode scoring.

    Args:
        segments: Extracted segments, each a dict with a 'text' key.
        max_chars: Cap on characters accumulated for the fallback sample.

    Returns:
        ISO 639-1 / BCP-47 code, or None if undetectable.
    """
    sample: list[str] = []
    total = 0

    for seg in segments:
        text = seg.get("text") or ""
        if not text:
            continue
        # A single kana character anywhere settles ja-vs-zh for the document.
        if _KANA_RE.search(text):
            return "ja"
        if total < max_chars:
            sample.append(text)
            total += len(text)

    if not sample:
        return None
    joined = " ".join(sample)
    detected = detect_language(joined)
    if detected in ("zh", "zh-TW"):
        return disambiguate_chinese_variant(joined, default=detected)
    return detected


def detect_language(text: str | None, prefer_cjk: str | None = None) -> str | None:
    """Auto-detect the dominant language of a text segment.

    Uses fast-langdetect (lite model) first, with CJK variant disambiguation
    (ja vs zh vs zh-TW) and Unicode block fallback.

    Args:
        text: Input text to analyze.
        prefer_cjk: Optional document-level CJK hint ('ja', 'zh', 'zh-TW') for pure Han text.

    Returns:
        Language code of detected language, or None if ambiguous.
    """
    if not text or not text.strip():
        return None

    stripped = _strip_shared_symbols(text.strip())
    if not stripped:
        return None

    # 1. Use fast-langdetect if available (highly accurate across Latin & non-Latin)
    lang, conf = _fasttext_detect(stripped)
    if lang and conf > 0.4 and lang in SUPPORTED_LANGUAGES:
        if lang in ("zh", "zh-TW") and not _KANA_RE.search(stripped):
            if prefer_cjk in ("ja", "zh", "zh-TW"):
                _, _, non_jis_simp, non_jis_trad = count_cjk_variant_markers(stripped)
                if prefer_cjk == "ja" and non_jis_simp == 0 and non_jis_trad == 0:
                    return "ja"
                if prefer_cjk in ("zh", "zh-TW"):
                    return disambiguate_chinese_variant(stripped, default=prefer_cjk)
            return disambiguate_chinese_variant(stripped, default=lang)
        return lang

    # 2. Fallback to Unicode block analysis
    scores: dict[str, int] = {}
    for lang_code, profile in SUPPORTED_LANGUAGES.items():
        if not profile.char_ranges:
            continue
        regex = _build_char_regex(lang_code)
        hits = len(regex.findall(stripped))
        if hits > 0:
            scores[lang_code] = hits

    if not scores:
        return None

    # Latin-script languages share [a-zA-Z\u00C0-\u024F] ranges, so Unicode block
    # counts cannot separate unsupported Latin languages (e.g. Italian, Dutch) from 'en'.
    if (
        lang
        and conf >= 0.65
        and lang not in SUPPORTED_LANGUAGES
        and all(SUPPORTED_LANGUAGES[k].script == "latin" for k in scores)
    ):
        return None

    # For CJK disambiguation (JA vs ZH vs ZH-TW share CJK Unified Ideographs):
    if "ja" in scores and ("zh" in scores or "zh-TW" in scores):
        if _KANA_RE.search(stripped):
            return "ja"
        if prefer_cjk in ("ja", "zh", "zh-TW"):
            if prefer_cjk == "ja":
                return "ja"
            return disambiguate_chinese_variant(stripped, default=prefer_cjk)
        return disambiguate_chinese_variant(stripped, default="zh")

    return max(scores, key=scores.get)


def extract_english_terms(text: str) -> list[str]:
    """Extract English technical terms from a mixed-language text segment.

    Identifies English words/terms embedded in non-English text (e.g., "API"
    in "APIキーを設定する"). Filters out common stop-words that should be
    translated normally.

    Args:
        text: Input text, possibly mixed-language.

    Returns:
        List of unique English terms found, ordered by position.
    """
    if not text:
        return []

    matches = _ENGLISH_TOKEN_RE.findall(text)
    seen: set[str] = set()
    result: list[str] = []
    for m in matches:
        # Skip stop words (case-insensitive)
        if m.lower() in _ENGLISH_STOP_WORDS:
            continue
        # Skip single-char matches (usually not meaningful terms)
        if len(m) < 2:
            continue
        if m not in seen:
            seen.add(m)
            result.append(m)
    return result


def is_technical_term(term: str, domain_code: str | None = None) -> bool:
    """Check if an English term is a known technical term or code identifier to preserve.

    Checks compound code identifier shapes (PascalCase, camelCase, snake_case, dotted IDs)
    as well as the built-in dictionary for the specified Domain.

    Args:
        term: English term to check.
        domain_code: The active Domain code (e.g., 'it', 'medical').

    Returns:
        True if the term should be preserved as-is in translation.
    """
    if not term:
        return False

    # Compound code/API identifiers (GetFAQCategories, getUserById, user_id, api.v2)
    # are structural program symbols and should always be preserved verbatim.
    if _CODE_IDENTIFIER_RE.match(term):
        return True

    domain = get_domain(domain_code)

    # If the domain doesn't preserve English terms generally, ONLY check explicit dictionary
    if not domain.preserve_english_terms:
        if term in domain.built_in_terms:
            return True
        term_lower = term.lower()
        if any(t.lower() == term_lower for t in domain.built_in_terms):
            return True
        return False

    # Domain aggressively preserves English terms (like IT)
    if term in domain.built_in_terms:
        return True
    term_lower = term.lower()
    if any(t.lower() == term_lower for t in domain.built_in_terms):
        return True
    if term.isupper() and 2 <= len(term) <= 5:
        return True
    return False


def analyze_segment(text: str | None, domain_code: str | None = None) -> dict:
    """Deep analysis of a text segment's language composition.

    This is the "smart mode" that understands mixed-language documents.
    It answers: What languages are in this segment? What English terms
    should be preserved? How much of the text is source language vs English?

    Args:
        text: Input text segment.
        domain_code: Active domain code for contextual term preservation.

    Returns:
        Dict with:
            - dominant: ISO 639-1 code of the dominant language, or None
            - languages: dict of {lang_code: char_count} for all detected languages
            - has_english: True if English text is present
            - english_terms: List of English terms found
            - english_ratio: Fraction of text that is English (0.0–1.0)
            - preserve_terms: English terms that should NOT be translated
            - translatable_ratio: Fraction of text that needs translation
    """
    if not text or not text.strip():
        return {
            "dominant": None,
            "languages": {},
            "has_english": False,
            "english_terms": [],
            "english_ratio": 0.0,
            "preserve_terms": [],
            "translatable_ratio": 0.0,
        }

    stripped = text.strip()
    total_chars = len(stripped)

    # Count characters per language
    lang_counts: dict[str, int] = {}
    for lang_code, profile in SUPPORTED_LANGUAGES.items():
        if not profile.char_ranges:
            continue
        regex = _build_char_regex(lang_code)
        hits = len(regex.findall(stripped))
        if hits > 0:
            lang_counts[lang_code] = hits

    # Count English ASCII characters (A-Z, a-z)
    en_chars = len(re.findall(r"[A-Za-z]", stripped))
    has_english = en_chars > 0

    # Extract English terms
    english_terms = extract_english_terms(stripped)
    preserve_terms = [t for t in english_terms if is_technical_term(t, domain_code)]

    # Calculate ratios
    english_ratio = en_chars / total_chars if total_chars > 0 else 0.0

    # Dominant language detection (excluding English from non-Latin source languages)
    dominant = detect_language(stripped)

    # Translatable ratio: characters belonging to the source language
    source_chars = sum(lang_counts.get(lc, 0) for lc in lang_counts if lc != "en")
    translatable_ratio = source_chars / total_chars if total_chars > 0 else 0.0

    return {
        "dominant": dominant,
        "languages": lang_counts,
        "has_english": has_english,
        "english_terms": english_terms,
        "english_ratio": round(english_ratio, 3),
        "preserve_terms": preserve_terms,
        "translatable_ratio": round(translatable_ratio, 3),
    }


@lru_cache(maxsize=32)
def _build_sentence_end_regex(lang_code: str) -> re.Pattern:
    """Build sentence-ending regex for a language."""
    profile = get_language(lang_code)
    enders = re.escape(profile.sentence_enders)
    return re.compile(f"([{enders}\\n\\n])")


def chunk_text(text: str, lang_code: str = "ja", max_chars: int = 3000) -> list[str]:
    """Split text into chunks at language-appropriate sentence boundaries.

    Args:
        text: Input text to chunk.
        lang_code: Source language code for sentence boundary detection.
        max_chars: Maximum characters per chunk.

    Returns:
        List of text chunks. Empty list if text is empty/None.

    Invariant:
        "".join(chunks) == text  (no text lost)
    """
    if not text:
        return []

    if len(text) <= max_chars:
        return [text]

    sentence_re = _build_sentence_end_regex(lang_code)
    chunks: list[str] = []
    remaining = text

    while remaining:
        if len(remaining) <= max_chars:
            chunks.append(remaining)
            break

        window = remaining[:max_chars]
        best_break = -1

        for match in sentence_re.finditer(window):
            best_break = match.end()

        if best_break > 0:
            chunks.append(remaining[:best_break])
            remaining = remaining[best_break:]
        else:
            chunks.append(remaining[:max_chars])
            remaining = remaining[max_chars:]

    return chunks
