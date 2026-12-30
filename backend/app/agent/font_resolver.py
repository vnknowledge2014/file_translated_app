"""Coherent cross-OS font family resolution and PDF span typography detection.

Provides matched font family bundles (`regular`, `bold`, `italic`, `bold_italic`,
`condensed`, `serif_*`, `mono`, `mono_bold`) per target language and OS, never
mixing `Arial Unicode.ttf` Regular with `Arial Bold.ttf` Bold. Checks embedded
PDF font glyph coverage first so compatible original PDF fonts can be reused
directly, and keeps `Arial Unicode.ttf` / `NotoSansCJK` strictly as last-resort
glyph fallback.
"""

from __future__ import annotations

import logging
import os
import re
import struct
from dataclasses import dataclass
from functools import lru_cache
from typing import Callable

logger = logging.getLogger(__name__)

# ── Typography Classification Regexes ────────────────────────────────────────

_MONOSPACE_FONT_RE = re.compile(
    r"(?:mono|menlo|consolas|courier|fira\s*code|jetbrains|source\s*code|"
    r"inconsolata|mplus\d*mn|ubuntu\s*mono|liberation\s*mono|sf\s*mono|"
    r"lucida\s*console|andale\s*mono|dejavu\s*sans\s*mono|pt\s*mono|"
    r"roboto\s*mono|ibm\s*plex\s*mono|hack\b)",
    re.IGNORECASE,
)
_SANS_FONT_RE = re.compile(
    r"(?:sans|myriad|arial|helvetica|gothic|calibri|verdana|tahoma|segoe|"
    r"inter\b|roboto|kittype|avenir|futura|gill|trebuchet|lato|montserrat|"
    r"epilogue|corpid|carlito|liberation\s*sans|dejavu\s*sans|noto\s*sans|"
    r"source\s*sans|open\s*sans|proxima|poppins|nunito|work\s*sans)",
    re.IGNORECASE,
)
_SERIF_FONT_RE = re.compile(
    r"(?:serif|bookman|times|georgia|palatino|garamond|minion|cambria|charter|"
    r"century|baskerville|caslon|sabon|merriweather|lora\b|utopia|crimson|tinos|"
    r"caladea|liberation\s*serif|dejavu\s*serif|noto\s*serif|source\s*serif|"
    r"pt\s*serif|playfair|libre\s*baskerville|eb\s*garamond|new\s*york)",
    re.IGNORECASE,
)
_ITALIC_FONT_RE = re.compile(
    r"(?:italic|oblique|slanted|slant|kursiv|cursive|[-_,]it(?:alic|mt|\b))",
    re.IGNORECASE,
)

# Language glyph probe samples used to verify font coverage when no explicit
# sample text is available.
_LANG_GLYPH_PROBES: dict[str, str] = {
    "vi": "Tiếng Việt ăâđêôơưĂÂĐÊÔƠƯ ệồừữỳỹ",
    "en": "The quick brown fox 0123456789",
    "fr": "Français éèêëàâçîïôùûüœæ",
    "de": "Deutsch äöüßÄÖÜ",
    "es": "Español áéíóúñü¿¡",
    "pt": "Português ãõáéíóúâêôç",
    "it": "Italiano àèéìòù",
    "id": "Bahasa Indonesia 0123456789",
    "ru": "Русский язык ёЁйЙ",
    "ja": "日本語テスト構成案",
    "zh": "简体中文测试架构",
    "zh-tw": "繁體中文測試架構",
    "ko": "한국어 테스트 구성안",
    "ar": "العربية اختبار",
    "th": "ภาษาไทยทดสอบ",
    "hi": "हिन्दी परीक्षण",
}

_FONT_FACE_CACHE: dict[str, object] = {}


def _require_pymupdf():
    import pymupdf  # noqa: PLC0415

    return pymupdf


def _load_pymupdf_font(font_path: str):
    """Load and cache a `pymupdf.Font` from disk; returns None on error."""
    if not font_path:
        return None
    cached = _FONT_FACE_CACHE.get(font_path)
    if cached is not None:
        return cached
    try:
        pymupdf = _require_pymupdf()
        face = pymupdf.Font(fontfile=font_path)
        _FONT_FACE_CACHE[font_path] = face
        return face
    except Exception:
        return None


def font_covers_text(font_path: str, text: str) -> bool:
    """Return True when the font at `font_path` has glyphs for all non-space chars in `text`."""
    if not text:
        return bool(font_path)
    face = _load_pymupdf_font(font_path)
    if face is None:
        return False
    for ch in text:
        if ch.isspace() or ord(ch) < 32:
            continue
        if not face.has_glyph(ord(ch)):
            return False
    return True


def font_buffer_covers_text(font_bytes: bytes, text: str) -> bool:
    """Return True when raw TTF/OTF/CFF font bytes cover all non-space chars in `text`."""
    if not font_bytes:
        return False
    try:
        pymupdf = _require_pymupdf()
        face = pymupdf.Font(fontbuffer=font_bytes)
    except Exception:
        return False
    probe = text or "ABCabc0123"
    for ch in probe:
        if ch.isspace() or ord(ch) < 32:
            continue
        if not face.has_glyph(ord(ch)):
            return False
    return True


def _probe_for_lang(lang: str) -> str:
    code = (lang or "").strip().lower()
    if code in _LANG_GLYPH_PROBES:
        return _LANG_GLYPH_PROBES[code]
    base = code.split("-")[0]
    return _LANG_GLYPH_PROBES.get(base, "")


# ── Font Weight & Span Style Detection ───────────────────────────────────────

_WEIGHT_TOKENS: tuple[tuple[re.Pattern[str], int], ...] = (
    (re.compile(r"(?:black|heavy|ultra\s*black|poster|[-_,]blk\b)", re.IGNORECASE), 900),
    (re.compile(r"(?:extra\s*bold|ultra\s*bold|[-_,]xbd\b|[-_,]eb\b)", re.IGNORECASE), 800),
    (re.compile(r"(?:semi\s*bold|demi\s*bold|demi|[-_,]sb\b|[-_,]smbd\b)", re.IGNORECASE), 600),
    (re.compile(r"(?:bold|[-_,]bd\b|[-_,]b\b)", re.IGNORECASE), 700),
    (re.compile(r"(?:medium|[-_,]med\b|[-_,]md\b)", re.IGNORECASE), 500),
    (re.compile(r"(?:extra\s*light|ultra\s*light|[-_,]xl\b)", re.IGNORECASE), 200),
    (re.compile(r"(?:thin|hairline)", re.IGNORECASE), 100),
    (re.compile(r"(?:light|book|[-_,]lt\b)", re.IGNORECASE), 300),
    (re.compile(r"(?:regular|normal|roman|[-_,]rg\b)", re.IGNORECASE), 400),
)


def font_weight_rank(font_name: str, flags: int = 0) -> int:
    """Estimate CSS-style numeric font weight (100..900) from PDF font name & flags."""
    fn = (font_name or "").split("+")[-1].strip()
    matched_rank: int | None = None
    for pat, rank in _WEIGHT_TOKENS:
        if pat.search(fn):
            matched_rank = rank
            break
    if matched_rank is not None:
        if (int(flags or 0) & 16) and matched_rank < 600:
            return 700
        return matched_rank
    if int(flags or 0) & 16:
        return 700
    return 400


def is_medium_span(font_name: str, flags: int = 0) -> bool:
    """True when span explicitly uses a Medium (500) weight typeface."""
    return font_weight_rank(font_name, flags) == 500


def compute_page_body_weight(dict_blocks: list[dict]) -> int:
    """Return the character-weighted dominant body prose weight rank on a PDF page.

    Samples spans around the median body font size so headings/titles do not skew
    the baseline weight. Returns 400 when insufficient text exists.
    """
    spans_meta: list[tuple[float, int, int]] = []
    for b in dict_blocks or ():
        if b.get("type") != 0:
            continue
        for ln in b.get("lines", ()):
            for s in ln.get("spans", ()):
                txt = (s.get("text") or "").strip()
                if not txt or not any(ch.isalpha() for ch in txt):
                    continue
                sz = float(s.get("size", 0.0) or 0.0)
                if sz <= 0.0:
                    continue
                rank = font_weight_rank(s.get("font", ""), int(s.get("flags", 0)))
                spans_meta.append((sz, rank, len(txt)))
    if not spans_meta:
        return 400

    # Char-weighted median size approximates body prose size.
    by_sz = sorted(spans_meta, key=lambda t: t[0])
    total_chars = sum(t[2] for t in by_sz)
    half = total_chars * 0.5
    acc = 0
    med_sz = by_sz[len(by_sz) // 2][0]
    for sz, _rk, n_ch in by_sz:
        acc += n_ch
        if acc >= half:
            med_sz = sz
            break

    weight_hist: dict[int, int] = {}
    for sz, rk, n_ch in spans_meta:
        if abs(sz - med_sz) <= max(1.5, 0.22 * med_sz):
            weight_hist[rk] = weight_hist.get(rk, 0) + n_ch
    if not weight_hist:
        return 400
    return max(weight_hist.items(), key=lambda kv: (kv[1], -kv[0]))[0]


def detect_page_stroke_bold_bboxes(page) -> list[tuple[float, float, float, float]]:
    """Detect synthetic PDF `Tr=2` (fill+stroke) bold glyphs via `page.get_texttrace()`."""
    try:
        traces = page.get_texttrace()
    except Exception:
        return []
    boxes: list[tuple[float, float, float, float]] = []
    for tr in traces or ():
        # MuPDF texttrace: type 0 = fill, type 1 = stroke, type 2 = fill + stroke (Tr=2)
        if int(tr.get("type", 0) or 0) == 2 and float(tr.get("linewidth", 0.0) or 0.0) > 0.0:
            bb = tr.get("bbox")
            if bb and len(bb) >= 4:
                boxes.append((float(bb[0]), float(bb[1]), float(bb[2]), float(bb[3])))
    return boxes


def is_bold_span(
    font_name: str,
    flags: int = 0,
    *,
    body_weight_rank: int | None = None,
    stroke_bold: bool = False,
) -> bool:
    """True when PDF span metadata marks Medium/Demi/SemiBold/Bold/Black or synthetic bold.

    When `body_weight_rank` is supplied (computed across the page's body prose),
    Medium (500) is treated as bold iff it contrasts above body weight
    (e.g., `Epilogue-Medium` headings over `SourceSansPro-Regular` or
    `Epilogue-Light` prose), avoiding false-bolding pages whose entire body prose
    is set in a Medium cut. Explicit SemiBold+ (>=600), PDF bold flag (16), and
    synthetic `Tr=2` stroke-bold always return True.
    """
    if stroke_bold or (int(flags or 0) & 16):
        return True
    rank = font_weight_rank(font_name, flags)
    if rank >= 600:
        return True
    if body_weight_rank is not None:
        if rank >= 500 and rank > body_weight_rank:
            return True
        if rank >= body_weight_rank + 200:
            return True
        return False
    # Backwards-compatible 2-arg call: Medium (500) and above are detected as bold/emphatic.
    return rank >= 500


def is_italic_span(font_name: str, flags: int = 0) -> bool:
    """True when PDF span metadata marks an italic or oblique typeface."""
    if int(flags or 0) & 2:
        return True
    fn = (font_name or "").split("+")[-1].strip()
    if not fn:
        return False
    return bool(_ITALIC_FONT_RE.search(fn))


def is_monospace_span(font_name: str, flags: int = 0) -> bool:
    """True when PDF span uses a fixed-pitch / programming code typeface."""
    fn = (font_name or "").split("+")[-1].strip()
    if not fn:
        return bool(int(flags or 0) & 8)
    if _MONOSPACE_FONT_RE.search(fn):
        return True
    if fn.lower() in ("cour", "courier"):
        return True
    return (
        bool(int(flags or 0) & 8)
        and not _SANS_FONT_RE.search(fn)
        and not _SERIF_FONT_RE.search(fn)
    )


def is_serif_span(font_name: str, flags: int = 0) -> bool:
    """True when PDF span explicitly names a proportional serif typeface."""
    fn = (font_name or "").split("+")[-1].strip()
    if not fn or is_monospace_span(fn, flags) or _SANS_FONT_RE.search(fn):
        return False
    return bool(_SERIF_FONT_RE.search(fn))


# ── Coherent Family Registry ─────────────────────────────────────────────────


@dataclass
class FontFamilyBundle:
    """Coherent matched font family bundle for publishing-grade PDF typesetting."""

    family_name: str
    regular: str
    bold: str | None = None
    italic: str | None = None
    bold_italic: str | None = None
    condensed: str | None = None
    condensed_bold: str | None = None
    serif_regular: str | None = None
    serif_bold: str | None = None
    serif_italic: str | None = None
    serif_bold_italic: str | None = None
    mono: str | None = None
    mono_bold: str | None = None
    fallback: str | None = None
    embedded_regular_bytes: bytes | None = None
    embedded_font_name: str | None = None

    def select_face(
        self,
        *,
        bold: bool = False,
        italic: bool = False,
        serif: bool = False,
        mono: bool = False,
        condensed: bool = False,
        text: str = "",
    ) -> str:
        """Pick the best matched face in this bundle covering 100% of `text`.

        Stepping order preserves family coherence first and falls back to the
        universal glyph fallback (`Arial Unicode.ttf` / `NotoSansCJK`) ONLY
        when no face in the matched family covers all glyphs in `text`.
        """
        candidates: list[str | None] = []
        if mono:
            if bold:
                candidates.extend([self.mono_bold, self.mono])
            else:
                candidates.append(self.mono)
        elif serif:
            if bold and italic:
                candidates.extend(
                    [self.serif_bold_italic, self.serif_bold, self.serif_italic, self.serif_regular]
                )
            elif bold:
                candidates.extend([self.serif_bold, self.serif_regular])
            elif italic:
                candidates.extend([self.serif_italic, self.serif_regular])
            else:
                candidates.append(self.serif_regular)
        elif condensed:
            if bold:
                candidates.extend([self.condensed_bold, self.condensed, self.bold, self.regular])
            else:
                candidates.extend([self.condensed, self.regular])
        else:
            if bold and italic:
                candidates.extend([self.bold_italic, self.bold, self.italic, self.regular])
            elif bold:
                candidates.extend([self.bold, self.regular])
            elif italic:
                candidates.extend([self.italic, self.regular])
            else:
                candidates.append(self.regular)

        # Always finish with bundle regular and last-resort universal fallback.
        candidates.extend([self.regular, self.fallback])

        seen: set[str] = set()
        for cand in candidates:
            if not cand or cand in seen:
                continue
            seen.add(cand)
            if not text or font_covers_text(cand, text):
                return cand
        return self.fallback or self.regular


# Ordered coherent Sans families per script group:
# Each entry: (family_name, {slot: [candidate paths]})
_LATIN_SANS_FAMILIES: tuple[tuple[str, dict[str, tuple[str, ...]]], ...] = (
    (
        "Noto Sans",
        {
            "regular": (
                "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
                "/usr/share/fonts/opentype/noto/NotoSans-Regular.ttf",
                "/Library/Fonts/NotoSans-Regular.ttf",
            ),
            "bold": (
                "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
                "/usr/share/fonts/opentype/noto/NotoSans-Bold.ttf",
                "/Library/Fonts/NotoSans-Bold.ttf",
            ),
            "italic": (
                "/usr/share/fonts/truetype/noto/NotoSans-Italic.ttf",
                "/usr/share/fonts/opentype/noto/NotoSans-Italic.ttf",
                "/Library/Fonts/NotoSans-Italic.ttf",
            ),
            "bold_italic": (
                "/usr/share/fonts/truetype/noto/NotoSans-BoldItalic.ttf",
                "/usr/share/fonts/opentype/noto/NotoSans-BoldItalic.ttf",
                "/Library/Fonts/NotoSans-BoldItalic.ttf",
            ),
            "condensed": (
                "/usr/share/fonts/truetype/noto/NotoSansCondensed-Regular.ttf",
                "/usr/share/fonts/truetype/noto/NotoSans-Condensed.ttf",
            ),
            "condensed_bold": (
                "/usr/share/fonts/truetype/noto/NotoSansCondensed-Bold.ttf",
                "/usr/share/fonts/truetype/noto/NotoSans-CondensedBold.ttf",
            ),
        },
    ),
    (
        "Liberation Sans",
        {
            "regular": ("/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",),
            "bold": ("/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",),
            "italic": ("/usr/share/fonts/truetype/liberation/LiberationSans-Italic.ttf",),
            "bold_italic": ("/usr/share/fonts/truetype/liberation/LiberationSans-BoldItalic.ttf",),
            "condensed": (
                "/usr/share/fonts/truetype/liberation/LiberationSansNarrow-Regular.ttf",
            ),
            "condensed_bold": (
                "/usr/share/fonts/truetype/liberation/LiberationSansNarrow-Bold.ttf",
            ),
        },
    ),
    (
        "Carlito",
        {
            "regular": ("/usr/share/fonts/truetype/crosextra/Carlito-Regular.ttf",),
            "bold": ("/usr/share/fonts/truetype/crosextra/Carlito-Bold.ttf",),
            "italic": ("/usr/share/fonts/truetype/crosextra/Carlito-Italic.ttf",),
            "bold_italic": ("/usr/share/fonts/truetype/crosextra/Carlito-BoldItalic.ttf",),
        },
    ),
    (
        "Arial",
        {
            "regular": (
                "/System/Library/Fonts/Supplemental/Arial.ttf",
                "/Library/Fonts/Arial.ttf",
                "C:/Windows/Fonts/arial.ttf",
            ),
            "bold": (
                "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
                "/Library/Fonts/Arial Bold.ttf",
                "C:/Windows/Fonts/arialbd.ttf",
            ),
            "italic": (
                "/System/Library/Fonts/Supplemental/Arial Italic.ttf",
                "/Library/Fonts/Arial Italic.ttf",
                "C:/Windows/Fonts/ariali.ttf",
            ),
            "bold_italic": (
                "/System/Library/Fonts/Supplemental/Arial Bold Italic.ttf",
                "/Library/Fonts/Arial Bold Italic.ttf",
                "C:/Windows/Fonts/arialbi.ttf",
            ),
            "condensed": (
                "/System/Library/Fonts/Supplemental/Arial Narrow.ttf",
                "/Library/Fonts/Arial Narrow.ttf",
                "C:/Windows/Fonts/ARIALN.TTF",
            ),
            "condensed_bold": (
                "/System/Library/Fonts/Supplemental/Arial Narrow Bold.ttf",
                "/Library/Fonts/Arial Narrow Bold.ttf",
                "C:/Windows/Fonts/ARIALNB.TTF",
            ),
        },
    ),
    (
        "Helvetica Neue",
        {
            "regular": (
                "/System/Library/Fonts/HelveticaNeue.ttc",
                "/System/Library/Fonts/Helvetica.ttc",
            ),
            "bold": (
                "/System/Library/Fonts/HelveticaNeue.ttc",
                "/System/Library/Fonts/Helvetica.ttc",
            ),
            "italic": (
                "/System/Library/Fonts/HelveticaNeue.ttc",
                "/System/Library/Fonts/Helvetica.ttc",
            ),
            "bold_italic": (
                "/System/Library/Fonts/HelveticaNeue.ttc",
                "/System/Library/Fonts/Helvetica.ttc",
            ),
        },
    ),
    (
        "DejaVu Sans",
        {
            "regular": ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",),
            "bold": ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",),
            "italic": ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Oblique.ttf",),
            "bold_italic": ("/usr/share/fonts/truetype/dejavu/DejaVuSans-BoldOblique.ttf",),
            "condensed": ("/usr/share/fonts/truetype/dejavu/DejaVuSansCondensed.ttf",),
            "condensed_bold": ("/usr/share/fonts/truetype/dejavu/DejaVuSansCondensed-Bold.ttf",),
        },
    ),
)

_CJK_SANS_FAMILIES: tuple[tuple[str, dict[str, tuple[str, ...]]], ...] = (
    (
        "Noto Sans CJK",
        {
            "regular": (
                "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
                "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
            ),
            "bold": (
                "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
                "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
            ),
        },
    ),
    (
        "Hiragino Sans",
        {
            "regular": (
                "/System/Library/Fonts/ヒラギノ角ゴシック W3.ttc",
                "/System/Library/Fonts/Hiragino Sans GB.ttc",
            ),
            "bold": (
                "/System/Library/Fonts/ヒラギノ角ゴシック W6.ttc",
                "/System/Library/Fonts/ヒラギノ角ゴシック W7.ttc",
            ),
        },
    ),
)

_KO_SANS_FAMILIES: tuple[tuple[str, dict[str, tuple[str, ...]]], ...] = (
    (
        "Noto Sans CJK",
        {
            "regular": (
                "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
                "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
            ),
            "bold": (
                "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
                "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
            ),
        },
    ),
    (
        "Apple SD Gothic Neo",
        {
            "regular": ("/System/Library/Fonts/AppleSDGothicNeo.ttc",),
            "bold": ("/System/Library/Fonts/AppleSDGothicNeo.ttc",),
        },
    ),
)

_SCRIPT_SPECIFIC_FAMILIES: dict[str, tuple[tuple[str, dict[str, tuple[str, ...]]], ...]] = {
    "ar": (
        (
            "Noto Sans Arabic",
            {
                "regular": ("/usr/share/fonts/truetype/noto/NotoSansArabic-Regular.ttf",),
                "bold": ("/usr/share/fonts/truetype/noto/NotoSansArabic-Bold.ttf",),
            },
        ),
        (
            "Geeza Pro",
            {
                "regular": ("/System/Library/Fonts/GeezaPro.ttc",),
                "bold": ("/System/Library/Fonts/GeezaPro.ttc",),
            },
        ),
    ),
    "th": (
        (
            "Noto Sans Thai",
            {
                "regular": ("/usr/share/fonts/truetype/noto/NotoSansThai-Regular.ttf",),
                "bold": ("/usr/share/fonts/truetype/noto/NotoSansThai-Bold.ttf",),
            },
        ),
        (
            "Tahoma",
            {
                "regular": ("/System/Library/Fonts/Supplemental/Tahoma.ttf",),
                "bold": ("/System/Library/Fonts/Supplemental/Tahoma Bold.ttf",),
            },
        ),
    ),
    "hi": (
        (
            "Noto Sans Devanagari",
            {
                "regular": ("/usr/share/fonts/truetype/noto/NotoSansDevanagari-Regular.ttf",),
                "bold": ("/usr/share/fonts/truetype/noto/NotoSansDevanagari-Bold.ttf",),
            },
        ),
        (
            "Kohinoor Devanagari",
            {
                "regular": ("/System/Library/Fonts/Kohinoor.ttc",),
                "bold": ("/System/Library/Fonts/Kohinoor.ttc",),
            },
        ),
    ),
}

_SERIF_FAMILIES: tuple[tuple[str, dict[str, tuple[str, ...]]], ...] = (
    (
        "Noto Serif",
        {
            "regular": ("/usr/share/fonts/truetype/noto/NotoSerif-Regular.ttf",),
            "bold": ("/usr/share/fonts/truetype/noto/NotoSerif-Bold.ttf",),
            "italic": ("/usr/share/fonts/truetype/noto/NotoSerif-Italic.ttf",),
            "bold_italic": ("/usr/share/fonts/truetype/noto/NotoSerif-BoldItalic.ttf",),
        },
    ),
    (
        "Georgia",
        {
            "regular": (
                "/System/Library/Fonts/Supplemental/Georgia.ttf",
                "/Library/Fonts/Georgia.ttf",
                "C:/Windows/Fonts/georgia.ttf",
            ),
            "bold": (
                "/System/Library/Fonts/Supplemental/Georgia Bold.ttf",
                "/Library/Fonts/Georgia Bold.ttf",
                "C:/Windows/Fonts/georgiab.ttf",
            ),
            "italic": (
                "/System/Library/Fonts/Supplemental/Georgia Italic.ttf",
                "/Library/Fonts/Georgia Italic.ttf",
                "C:/Windows/Fonts/georgiai.ttf",
            ),
            "bold_italic": (
                "/System/Library/Fonts/Supplemental/Georgia Bold Italic.ttf",
                "/Library/Fonts/Georgia Bold Italic.ttf",
                "C:/Windows/Fonts/georgiaz.ttf",
            ),
        },
    ),
    (
        "Liberation Serif",
        {
            "regular": ("/usr/share/fonts/truetype/liberation/LiberationSerif-Regular.ttf",),
            "bold": ("/usr/share/fonts/truetype/liberation/LiberationSerif-Bold.ttf",),
            "italic": ("/usr/share/fonts/truetype/liberation/LiberationSerif-Italic.ttf",),
            "bold_italic": ("/usr/share/fonts/truetype/liberation/LiberationSerif-BoldItalic.ttf",),
        },
    ),
    (
        "Times New Roman",
        {
            "regular": (
                "/System/Library/Fonts/Supplemental/Times New Roman.ttf",
                "/Library/Fonts/Times New Roman.ttf",
                "C:/Windows/Fonts/times.ttf",
            ),
            "bold": (
                "/System/Library/Fonts/Supplemental/Times New Roman Bold.ttf",
                "/Library/Fonts/Times New Roman Bold.ttf",
                "C:/Windows/Fonts/timesbd.ttf",
            ),
            "italic": (
                "/System/Library/Fonts/Supplemental/Times New Roman Italic.ttf",
                "/Library/Fonts/Times New Roman Italic.ttf",
                "C:/Windows/Fonts/timesi.ttf",
            ),
            "bold_italic": (
                "/System/Library/Fonts/Supplemental/Times New Roman Bold Italic.ttf",
                "/Library/Fonts/Times New Roman Bold Italic.ttf",
                "C:/Windows/Fonts/timesbi.ttf",
            ),
        },
    ),
    (
        "DejaVu Serif",
        {
            "regular": ("/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf",),
            "bold": ("/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",),
            "italic": ("/usr/share/fonts/truetype/dejavu/DejaVuSerif-Italic.ttf",),
            "bold_italic": ("/usr/share/fonts/truetype/dejavu/DejaVuSerif-BoldItalic.ttf",),
        },
    ),
)

_CJK_SERIF_FAMILIES: tuple[tuple[str, dict[str, tuple[str, ...]]], ...] = (
    (
        "Noto Serif CJK",
        {
            "regular": ("/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",),
            "bold": ("/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc",),
        },
    ),
    (
        "Hiragino Mincho",
        {
            "regular": ("/System/Library/Fonts/ヒラギノ明朝 ProN.ttc",),
            "bold": ("/System/Library/Fonts/ヒラギノ明朝 ProN.ttc",),
        },
    ),
)

_MONO_FAMILIES: tuple[tuple[str, dict[str, tuple[str, ...]]], ...] = (
    (
        "DejaVu Sans Mono",
        {
            "regular": ("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",),
            "bold": ("/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",),
        },
    ),
    (
        "Liberation Mono",
        {
            "regular": ("/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf",),
            "bold": ("/usr/share/fonts/truetype/liberation/LiberationMono-Bold.ttf",),
        },
    ),
    (
        "Courier New",
        {
            "regular": (
                "/System/Library/Fonts/Supplemental/Courier New.ttf",
                "/Library/Fonts/Courier New.ttf",
                "C:/Windows/Fonts/cour.ttf",
            ),
            "bold": (
                "/System/Library/Fonts/Supplemental/Courier New Bold.ttf",
                "/Library/Fonts/Courier New Bold.ttf",
                "C:/Windows/Fonts/courbd.ttf",
            ),
        },
    ),
    (
        "Andale Mono",
        {
            "regular": ("/System/Library/Fonts/Supplemental/Andale Mono.ttf",),
            "bold": ("/System/Library/Fonts/Supplemental/Andale Mono.ttf",),
        },
    ),
)

_UNIVERSAL_FALLBACKS: tuple[str, ...] = (
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    "/Library/Fonts/Arial Unicode.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
)


def _first_existing(
    paths: tuple[str, ...], exists_fn: Callable[[str], bool]
) -> str | None:
    for p in paths:
        if p and exists_fn(p):
            return p
    return None


def _pick_coherent_family(
    families: tuple[tuple[str, dict[str, tuple[str, ...]]], ...],
    exists_fn: Callable[[str], bool],
    probe: str = "",
) -> tuple[str, dict[str, str | None]] | None:
    """Return the first installed coherent family whose regular face covers `probe`."""
    fallback_hit: tuple[str, dict[str, str | None]] | None = None
    for fam_name, slots in families:
        reg = _first_existing(slots.get("regular", ()), exists_fn)
        if not reg:
            continue
        resolved = {
            slot: _first_existing(cands, exists_fn)
            for slot, cands in slots.items()
        }
        if not probe or font_covers_text(reg, probe):
            return fam_name, resolved
        if fallback_hit is None:
            fallback_hit = (fam_name, resolved)
    return fallback_hit


def extract_compatible_embedded_font(
    doc,
    page,
    sample_text: str,
    *,
    lang: str = "",
) -> tuple[bytes, str] | None:
    """Inspect embedded PDF fonts on `page` and return `(font_bytes, name)` if one covers `sample_text`.

    Only extracts complete/usable embedded TTF/OTF/CFF streams whose glyph table
    covers 100% of `sample_text` (or the language probe), so subsetted PDF fonts
    missing target diacritics are cleanly rejected in favor of a coherent OS family.
    """
    probe = sample_text.strip() if sample_text and sample_text.strip() else _probe_for_lang(lang)
    if not probe:
        return None
    try:
        fonts = page.get_fonts(full=True)
    except Exception:
        return None
    seen_xrefs: set[int] = set()
    for info in fonts or ():
        xref = int(info[0])
        if xref <= 0 or xref in seen_xrefs:
            continue
        seen_xrefs.add(xref)
        try:
            name, ext, _subtype, content = doc.extract_font(xref)
        except Exception:
            continue
        if not content or not ext or ext.lower() in ("n/a", "pfb", "pfa"):
            continue
        if font_buffer_covers_text(content, probe):
            return content, str(name or f"emb_{xref}")
    return None


def resolve_font_bundle(
    lang: str = "",
    *,
    role: str = "sans",
    embedded_font_bytes: bytes | None = None,
    embedded_font_name: str | None = None,
    sample_text: str = "",
    custom_font_path: str = "",
    exists_fn: Callable[[str], bool] | None = None,
) -> FontFamilyBundle:
    """Resolve a coherent `FontFamilyBundle` for `lang` and `role` (`sans`|`serif`|`mono`).

    Guarantees:
    - Never pairs `Arial Unicode.ttf` Regular with `Arial Bold.ttf` Bold.
    - Checks `embedded_font_bytes` first when supplied and attaches it to the bundle
      if it covers all required glyphs in `sample_text` (or target language probe).
    - Keeps `Arial Unicode.ttf` / `NotoSansCJK` strictly as `fallback` for
      last-resort glyph coverage unless CJK is the primary target script.
    """
    check_exists = exists_fn or os.path.exists
    code = (lang or "").strip().lower()
    base_lang = code.split("-")[0]
    probe = sample_text.strip() if sample_text and sample_text.strip() else _probe_for_lang(code)

    fallback = _first_existing(_UNIVERSAL_FALLBACKS, check_exists)

    if custom_font_path and check_exists(custom_font_path):
        # Honor explicit VISION_FONT_PATH override while still attaching serif/mono/fallback.
        serif_pick = _pick_coherent_family(_SERIF_FAMILIES, check_exists, probe)
        mono_pick = _pick_coherent_family(_MONO_FAMILIES, check_exists, probe)
        s_slots = serif_pick[1] if serif_pick else {}
        m_slots = mono_pick[1] if mono_pick else {}
        return FontFamilyBundle(
            family_name=os.path.splitext(os.path.basename(custom_font_path))[0],
            regular=custom_font_path,
            serif_regular=s_slots.get("regular"),
            serif_bold=s_slots.get("bold"),
            serif_italic=s_slots.get("italic"),
            serif_bold_italic=s_slots.get("bold_italic"),
            mono=m_slots.get("regular"),
            mono_bold=m_slots.get("bold"),
            fallback=fallback or custom_font_path,
        )

    if base_lang == "ko":
        sans_candidates = _KO_SANS_FAMILIES + _CJK_SANS_FAMILIES + _LATIN_SANS_FAMILIES
        serif_candidates = _CJK_SERIF_FAMILIES + _SERIF_FAMILIES
    elif base_lang in ("ja", "zh"):
        sans_candidates = _CJK_SANS_FAMILIES + _LATIN_SANS_FAMILIES
        serif_candidates = _CJK_SERIF_FAMILIES + _SERIF_FAMILIES
    elif base_lang in _SCRIPT_SPECIFIC_FAMILIES:
        sans_candidates = _SCRIPT_SPECIFIC_FAMILIES[base_lang] + _LATIN_SANS_FAMILIES
        serif_candidates = _SERIF_FAMILIES
    else:
        sans_candidates = _LATIN_SANS_FAMILIES
        serif_candidates = _SERIF_FAMILIES

    sans_pick = _pick_coherent_family(sans_candidates, check_exists, probe)
    serif_pick = _pick_coherent_family(serif_candidates, check_exists, probe)
    mono_pick = _pick_coherent_family(_MONO_FAMILIES, check_exists, probe)

    s_slots = serif_pick[1] if serif_pick else {}
    m_slots = mono_pick[1] if mono_pick else {}

    if sans_pick is not None:
        fam_name, slots = sans_pick
        regular_path = slots["regular"] or fallback
    elif fallback is not None:
        fam_name = os.path.splitext(os.path.basename(fallback))[0]
        slots = {}
        regular_path = fallback
    else:
        raise RuntimeError(
            "No Unicode font found for typesetting. Set VISION_FONT_PATH, or install "
            "fonts-noto-core and fonts-noto-cjk in the image."
        )

    assert regular_path is not None

    # Validate condensed face covers the target probe before advertising it as primary condensed.
    cond_reg = slots.get("condensed")
    if cond_reg and probe and not font_covers_text(cond_reg, probe):
        cond_reg = None
    cond_bold = slots.get("condensed_bold")
    if cond_bold and probe and not font_covers_text(cond_bold, probe):
        cond_bold = None

    use_emb_bytes: bytes | None = None
    use_emb_name: str | None = None
    if embedded_font_bytes and font_buffer_covers_text(embedded_font_bytes, probe):
        use_emb_bytes = embedded_font_bytes
        use_emb_name = embedded_font_name or "EmbeddedPDF"

    # If caller specifically requested role="serif" or role="mono", still expose
    # the full bundle with coherent slots and promote primary regular accordingly.
    if role == "serif" and s_slots.get("regular"):
        return FontFamilyBundle(
            family_name=serif_pick[0] if serif_pick else fam_name,
            regular=s_slots["regular"] or regular_path,
            bold=s_slots.get("bold"),
            italic=s_slots.get("italic"),
            bold_italic=s_slots.get("bold_italic"),
            condensed=cond_reg,
            condensed_bold=cond_bold,
            serif_regular=s_slots.get("regular"),
            serif_bold=s_slots.get("bold"),
            serif_italic=s_slots.get("italic"),
            serif_bold_italic=s_slots.get("bold_italic"),
            mono=m_slots.get("regular"),
            mono_bold=m_slots.get("bold"),
            fallback=fallback,
            embedded_regular_bytes=use_emb_bytes,
            embedded_font_name=use_emb_name,
        )
    if role == "mono" and m_slots.get("regular"):
        return FontFamilyBundle(
            family_name=mono_pick[0] if mono_pick else fam_name,
            regular=m_slots["regular"] or regular_path,
            bold=m_slots.get("bold"),
            serif_regular=s_slots.get("regular"),
            serif_bold=s_slots.get("bold"),
            serif_italic=s_slots.get("italic"),
            serif_bold_italic=s_slots.get("bold_italic"),
            mono=m_slots.get("regular"),
            mono_bold=m_slots.get("bold"),
            fallback=fallback,
            embedded_regular_bytes=use_emb_bytes,
            embedded_font_name=use_emb_name,
        )

    return FontFamilyBundle(
        family_name=fam_name,
        regular=regular_path,
        bold=slots.get("bold"),
        italic=slots.get("italic"),
        bold_italic=slots.get("bold_italic"),
        condensed=cond_reg,
        condensed_bold=cond_bold,
        serif_regular=s_slots.get("regular"),
        serif_bold=s_slots.get("bold"),
        serif_italic=s_slots.get("italic"),
        serif_bold_italic=s_slots.get("bold_italic"),
        mono=m_slots.get("regular"),
        mono_bold=m_slots.get("bold"),
        fallback=fallback,
        embedded_regular_bytes=use_emb_bytes,
        embedded_font_name=use_emb_name,
    )


def resolve_font_path(
    target_lang: str = "",
    *,
    custom_font_path: str = "",
    exists_fn: Callable[[str], bool] | None = None,
) -> str | None:
    """Resolve the primary Unicode font path for `target_lang`, or None if missing.

    When `target_lang` is empty/unspecified (0-arg callers needing pan-Unicode
    Latin + CJK coverage), prefers a universal CJK+Latin face before falling back
    to the primary Sans bundle. When `target_lang` is specified (e.g. `"vi"`,
    `"en"`, `"ja"`), returns the coherent family's regular face.
    """
    check_exists = exists_fn or os.path.exists
    if custom_font_path and check_exists(custom_font_path):
        return custom_font_path
    if not (target_lang or "").strip():
        pan = _first_existing(
            (
                "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
                "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
                "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
                "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
                "/Library/Fonts/Arial Unicode.ttf",
            ),
            check_exists,
        )
        if pan:
            return pan
    try:
        bundle = resolve_font_bundle(
            target_lang,
            custom_font_path=custom_font_path,
            exists_fn=check_exists,
        )
        return bundle.regular
    except RuntimeError:
        return None


def _sfnt_checksum(data: bytes | bytearray) -> int:
    pad = (-len(data)) & 3
    if pad:
        data = bytes(data) + b"\x00" * pad
    total = 0
    for i in range(0, len(data), 4):
        total = (total + struct.unpack(">I", data[i : i + 4])[0]) & 0xFFFFFFFF
    return total


def fix_ttf_nbsp_space_collision(ttf_bytes: bytes) -> bytes:
    """Fix TrueType cmap U+00A0 -> space GID collision (macOS Arial/Georgia/Courier).

    In Apple Supplemental TrueType fonts, U+0020 and U+00A0 both map to the same
    space glyph GID (typically GID 3), causing MuPDF's generated `/ToUnicode` CMap
    to decode regular ASCII spaces as U+00A0. Unmapping U+00A0 in cmap format 4/12
    and updating SFNT checksums preserves crisp `0x20` ASCII spaces in PDF streams.
    """
    if len(ttf_bytes) < 12 or ttf_bytes[:4] not in (b"\x00\x01\x00\x00", b"true"):
        return ttf_bytes
    num_tables = struct.unpack(">H", ttf_bytes[4:6])[0]
    if 12 + num_tables * 16 > len(ttf_bytes):
        return ttf_bytes
    buf = bytearray(ttf_bytes)
    cmap_rec = cmap_off = cmap_len = 0
    head_off = 0
    for i in range(num_tables):
        rec = 12 + i * 16
        tag = bytes(buf[rec : rec + 4])
        off, length = struct.unpack(">II", buf[rec + 8 : rec + 16])
        if tag == b"cmap":
            cmap_rec, cmap_off, cmap_len = rec, off, length
        elif tag == b"head":
            head_off = off
    if not cmap_off or cmap_off + cmap_len > len(buf):
        return ttf_bytes

    n_sub = struct.unpack(">H", buf[cmap_off + 2 : cmap_off + 4])[0]
    patched = False
    seen_subs: set[int] = set()
    for i in range(n_sub):
        sub_rec = cmap_off + 4 + i * 8
        if sub_rec + 8 > len(buf):
            break
        _pid, _eid, rel_off = struct.unpack(">HHI", buf[sub_rec : sub_rec + 8])
        abs_off = cmap_off + rel_off
        if abs_off in seen_subs or abs_off + 14 > len(buf):
            continue
        seen_subs.add(abs_off)
        fmt = struct.unpack(">H", buf[abs_off : abs_off + 2])[0]
        if fmt == 4:
            seg_count_x2 = struct.unpack(">H", buf[abs_off + 6 : abs_off + 8])[0]
            seg_count = seg_count_x2 // 2
            end_off = abs_off + 14
            start_off = end_off + seg_count_x2 + 2
            delta_off = start_off + seg_count_x2
            range_off = delta_off + seg_count_x2
            if range_off + seg_count_x2 > len(buf):
                continue
            for s in range(seg_count):
                ec = struct.unpack(">H", buf[end_off + 2 * s : end_off + 2 * s + 2])[0]
                sc = struct.unpack(">H", buf[start_off + 2 * s : start_off + 2 * s + 2])[0]
                if sc == 0x00A0 and ec == 0x00A0:
                    ro = struct.unpack(">H", buf[range_off + 2 * s : range_off + 2 * s + 2])[0]
                    if ro == 0:
                        struct.pack_into(">h", buf, delta_off + 2 * s, -0x00A0)
                        patched = True
                elif sc <= 0x00A0 <= ec:
                    ro = struct.unpack(">H", buf[range_off + 2 * s : range_off + 2 * s + 2])[0]
                    if ro != 0:
                        g_pos = range_off + 2 * s + ro + 2 * (0x00A0 - sc)
                        if g_pos + 2 <= len(buf):
                            struct.pack_into(">H", buf, g_pos, 0)
                            patched = True
        elif fmt == 12 and abs_off + 16 <= len(buf):
            n_groups = struct.unpack(">I", buf[abs_off + 12 : abs_off + 16])[0]
            for g in range(n_groups):
                go = abs_off + 16 + g * 12
                if go + 12 > len(buf):
                    break
                sc, ec, _sg = struct.unpack(">III", buf[go : go + 12])
                if sc == 0x00A0 and ec == 0x00A0:
                    struct.pack_into(">I", buf, go + 8, 0)
                    patched = True
    if not patched:
        return ttf_bytes

    new_cmap_csum = _sfnt_checksum(buf[cmap_off : cmap_off + cmap_len])
    struct.pack_into(">I", buf, cmap_rec + 4, new_cmap_csum)
    if head_off and head_off + 12 <= len(buf):
        struct.pack_into(">I", buf, head_off + 8, 0)
        adj = (0xB1B0AFBA - _sfnt_checksum(buf)) & 0xFFFFFFFF
        struct.pack_into(">I", buf, head_off + 8, adj)
    return bytes(buf)


@lru_cache(maxsize=32)
def load_clean_ttf_buffer(font_path: str) -> bytes | None:
    """Return a cached cmap-cleaned TTF buffer for `font_path`, or None if unchanged/non-TTF."""
    if not font_path or not font_path.lower().endswith(".ttf") or not os.path.exists(font_path):
        return None
    try:
        with open(font_path, "rb") as fh:
            raw = fh.read()
        fixed = fix_ttf_nbsp_space_collision(raw)
        return fixed if fixed is not raw else None
    except Exception:
        return None
