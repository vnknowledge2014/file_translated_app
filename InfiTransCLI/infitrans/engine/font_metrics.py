"""TrueType glyph advance metrics and shared font hygiene tables.

Replaces static per-character width heuristics in XLSX and PPTX auto-fit with
actual FreeType glyph advances via Pillow (`PIL.ImageFont.truetype`) backed by
LRU caching, and centralizes CJK / non-Vietnamese display font mappings.
"""

from __future__ import annotations

import functools
import os
import re
import unicodedata

from PIL import ImageFont

# ── Shared Font Hygiene Maps ─────────────────────────────────────────────────

JP_FONT_MAP: dict[str, str] = {
    # Sans-serif / Gothic -> Arial
    "ＭＳ Ｐゴシック": "Arial",
    "MS PGothic": "Arial",
    "ＭＳ ゴシック": "Arial",
    "MS Gothic": "Arial",
    "MS UI Gothic": "Arial",
    "メイリオ": "Arial",
    "Meiryo": "Arial",
    "Meiryo UI": "Arial",
    "游ゴシック Medium": "Arial",
    "游ゴシック Light": "Arial",
    "游ゴシック": "Arial",
    "Yu Gothic Medium": "Arial",
    "Yu Gothic Light": "Arial",
    "Yu Gothic UI": "Arial",
    "Yu Gothic": "Arial",
    "ヒラギノ角ゴ ProN W3": "Arial",
    "ヒラギノ角ゴ ProN W6": "Arial",
    "ヒラギノ角ゴ ProN": "Arial",
    "ヒラギノ角ゴシック": "Arial",
    "Hiragino Kaku Gothic ProN": "Arial",
    "Hiragino Kaku Gothic Pro": "Arial",
    "Hiragino Sans": "Arial",
    "Hiragino Sans GB": "Arial",
    "BIZ UDPゴシック": "Arial",
    "BIZ UDPGothic": "Arial",
    "BIZ UDゴシック": "Arial",
    "BIZ UDGothic": "Arial",
    "Noto Sans CJK JP": "Arial",
    "Noto Sans JP": "Arial",
    "Source Han Sans JP": "Arial",
    "源ノ角ゴシック": "Arial",
    "IPAexゴシック": "Arial",
    "IPAexGothic": "Arial",
    "IPAGothic": "Arial",
    "IPAゴシック": "Arial",
    # Serif / Mincho -> Times New Roman
    "ＭＳ Ｐ明朝": "Times New Roman",
    "MS PMincho": "Times New Roman",
    "ＭＳ 明朝": "Times New Roman",
    "MS Mincho": "Times New Roman",
    "游明朝 Demibold": "Times New Roman",
    "游明朝 Light": "Times New Roman",
    "游明朝": "Times New Roman",
    "Yu Mincho Demibold": "Times New Roman",
    "Yu Mincho Light": "Times New Roman",
    "Yu Mincho": "Times New Roman",
    "ヒラギノ明朝 ProN W3": "Times New Roman",
    "ヒラギノ明朝 ProN": "Times New Roman",
    "Hiragino Mincho ProN": "Times New Roman",
    "BIZ UDP明朝": "Times New Roman",
    "BIZ UDPMincho": "Times New Roman",
    "BIZ UD明朝": "Times New Roman",
    "BIZ UDMincho": "Times New Roman",
    "Noto Serif CJK JP": "Times New Roman",
    "Noto Serif JP": "Times New Roman",
    "Source Han Serif JP": "Times New Roman",
    "源ノ明朝": "Times New Roman",
    "IPAex明朝": "Times New Roman",
    "IPAexMincho": "Times New Roman",
    "IPAMincho": "Times New Roman",
}

_JP_FONT_MAP_LOWER: dict[str, str] = {k.lower(): v for k, v in JP_FONT_MAP.items()}

# Display / geometric / retro monospace fonts that lack Vietnamese extended
# Latin glyphs (Đ, Ơ, Ư, Ạ..Ỵ), causing ransom-note fallback in Slides/Office.
NON_VI_DISPLAY_FONT_MAP: dict[str, str] = {
    "Rajdhani": "Arial",
    "Orbitron": "Arial",
    "Bebas Neue": "Arial",
    "Share Tech Mono": "Courier New",
    "VT323": "Courier New",
}

_NON_VI_FONT_MAP_LOWER: dict[str, str] = {
    k.lower(): v for k, v in NON_VI_DISPLAY_FONT_MAP.items()
}

# Symbol / ligature icon fonts that must never be treated as prose runs or remapped
ICON_TYPEFACES: frozenset[str] = frozenset(
    {
        "material icons",
        "material symbols outlined",
        "material symbols rounded",
        "material symbols sharp",
        "segoe mdl2 assets",
        "segoe fluent icons",
        "wingdings",
        "wingdings 2",
        "wingdings 3",
        "webdings",
        "symbol",
        "font awesome 5 free",
        "font awesome 6 free",
    }
)

VI_EXT_RE = re.compile(
    r"[\u0102\u0103\u0110\u0111\u0128\u0129\u0168\u0169\u01a0\u01a1\u01af\u01b0\u1ea0-\u1ef9]"
)


def has_vietnamese_ext(text: str) -> bool:
    """Return True when text contains Vietnamese extended diacritics (Ă, Đ, Ĩ, Ũ, Ơ, Ư, Ạ..Ỵ)."""
    if not text:
        return False
    return bool(VI_EXT_RE.search(unicodedata.normalize("NFC", text)))


def resolve_jp_font(font_name: str) -> str | None:
    """Map a Japanese CJK typeface name (case-insensitive) to its Latin equivalent."""
    if not font_name:
        return None
    clean = font_name.strip()
    return JP_FONT_MAP.get(clean) or _JP_FONT_MAP_LOWER.get(clean.lower())


def resolve_non_vi_display_font(font_name: str) -> str | None:
    """Map a display font lacking Vietnamese glyphs to a safe Vietnamese-capable font."""
    if not font_name:
        return None
    clean = font_name.strip()
    return NON_VI_DISPLAY_FONT_MAP.get(clean) or _NON_VI_FONT_MAP_LOWER.get(
        clean.lower()
    )


# ── System TrueType Face Discovery ───────────────────────────────────────────

_FONT_DIRS: tuple[str, ...] = (
    "/System/Library/Fonts/Supplemental",
    "/System/Library/Fonts",
    "/Library/Fonts",
    "/usr/share/fonts/truetype/crosextra",
    "/usr/share/fonts/truetype/liberation",
    "/usr/share/fonts/truetype/liberation2",
    "/usr/share/fonts/truetype/noto",
    "/usr/share/fonts/opentype/noto",
    "/usr/share/fonts/truetype/dejavu",
    "C:/Windows/Fonts",
)

_BUCKET_CANDIDATES: dict[tuple[str, bool], tuple[str, ...]] = {
    ("sans", False): (
        "Arial.ttf",
        "arial.ttf",
        "LiberationSans-Regular.ttf",
        "Carlito-Regular.ttf",
        "NotoSans-Regular.ttf",
        "DejaVuSans.ttf",
        "ArialHB.ttc",
    ),
    ("sans", True): (
        "Arial Bold.ttf",
        "arialbd.ttf",
        "LiberationSans-Bold.ttf",
        "Carlito-Bold.ttf",
        "NotoSans-Bold.ttf",
        "DejaVuSans-Bold.ttf",
        "Arial.ttf",
        "LiberationSans-Regular.ttf",
        "NotoSans-Regular.ttf",
        "DejaVuSans.ttf",
    ),
    ("calibri", False): (
        "Calibri.ttf",
        "calibri.ttf",
        "Carlito-Regular.ttf",
    ),
    ("calibri", True): (
        "Calibri Bold.ttf",
        "calibrib.ttf",
        "Carlito-Bold.ttf",
        "Calibri.ttf",
        "Carlito-Regular.ttf",
    ),
    ("serif", False): (
        "Times New Roman.ttf",
        "times.ttf",
        "Times.ttc",
        "LiberationSerif-Regular.ttf",
        "NotoSerif-Regular.ttf",
        "DejaVuSerif.ttf",
    ),
    ("serif", True): (
        "Times New Roman Bold.ttf",
        "timesbd.ttf",
        "LiberationSerif-Bold.ttf",
        "NotoSerif-Bold.ttf",
        "DejaVuSerif-Bold.ttf",
        "Times New Roman.ttf",
        "Times.ttc",
        "LiberationSerif-Regular.ttf",
    ),
    ("mono", False): (
        "Courier New.ttf",
        "cour.ttf",
        "Courier.ttc",
        "LiberationMono-Regular.ttf",
        "NotoSansMono-Regular.ttf",
        "DejaVuSansMono.ttf",
    ),
    ("mono", True): (
        "Courier New Bold.ttf",
        "courbd.ttf",
        "LiberationMono-Bold.ttf",
        "NotoSansMono-Bold.ttf",
        "DejaVuSansMono-Bold.ttf",
        "Courier New.ttf",
        "Courier.ttc",
        "LiberationMono-Regular.ttf",
    ),
    ("cjk", False): (
        "Arial Unicode.ttf",
        "Hiragino Sans GB.ttc",
        "ヒラギノ角ゴシック W3.ttc",
        "NotoSansCJK-Regular.ttc",
        "NotoSansCJKjp-Regular.otf",
        "DroidSansFallbackFull.ttf",
    ),
    ("cjk", True): (
        "Arial Unicode.ttf",
        "Hiragino Sans GB.ttc",
        "ヒラギノ角ゴシック W6.ttc",
        "NotoSansCJK-Bold.ttc",
        "NotoSansCJK-Regular.ttc",
        "DroidSansFallbackFull.ttf",
    ),
}

_CALIBRI_LIKE_NAMES: frozenset[str] = frozenset(
    {
        "calibri",
        "carlito",
        "aptos",
        "aptos narrow",
        "yu gothic",
        "yu gothic medium",
        "yu gothic ui",
        "游ゴシック",
        "游ゴシック medium",
        "meiryo",
        "meiryo ui",
        "メイリオ",
    }
)


def classify_font_bucket(font_name: str) -> str:
    """Classify a font family name into 'calibri', 'mono', 'serif', or 'sans'."""
    low = (font_name or "").strip().lower()
    if not low:
        return "sans"
    mapped = _JP_FONT_MAP_LOWER.get(low)
    if mapped:
        low = mapped.lower()
    if low in ("calibri", "carlito", "aptos"):
        if _load_face_100pt("calibri", False) is not None:
            return "calibri"
        return "sans"
    if any(
        tok in low
        for tok in (
            "mono",
            "courier",
            "consolas",
            "menlo",
            "monaco",
            "inconsolata",
            "vt323",
            "code",
        )
    ):
        return "mono"
    if "sans" not in low and any(
        tok in low
        for tok in (
            "serif",
            "times",
            "georgia",
            "cambria",
            "garamond",
            "palatino",
            "mincho",
            "明朝",
        )
    ):
        return "serif"
    return "sans"


@functools.lru_cache(maxsize=32)
def _load_face_100pt(
    bucket: str, bold: bool = False
) -> ImageFont.FreeTypeFont | None:
    """Load and cache a 100pt FreeType face for the requested bucket."""
    candidates = _BUCKET_CANDIDATES.get((bucket, bold), ())
    for font_dir in _FONT_DIRS:
        if not os.path.isdir(font_dir):
            continue
        for fname in candidates:
            full = os.path.join(font_dir, fname)
            if os.path.isfile(full):
                try:
                    return ImageFont.truetype(full, 100)
                except Exception:
                    continue
    if bucket not in ("sans", "calibri"):
        return _load_face_100pt("sans", bold)
    return None


def _split_script_runs(text: str) -> list[tuple[bool, str]]:
    """Split NFC-normalized text into contiguous (is_wide_cjk, substring) runs."""
    norm = unicodedata.normalize("NFC", text)
    if not norm:
        return []
    runs: list[tuple[bool, str]] = []
    cur_chars: list[str] = []
    cur_wide: bool | None = None

    for ch in norm:
        if unicodedata.combining(ch) and cur_chars:
            cur_chars.append(ch)
            continue
        is_wide = unicodedata.east_asian_width(ch) in ("W", "F")
        if cur_wide is None:
            cur_wide = is_wide
            cur_chars.append(ch)
        elif is_wide == cur_wide:
            cur_chars.append(ch)
        else:
            runs.append((cur_wide, "".join(cur_chars)))
            cur_wide = is_wide
            cur_chars = [ch]

    if cur_chars and cur_wide is not None:
        runs.append((cur_wide, "".join(cur_chars)))
    return runs


@functools.lru_cache(maxsize=8192)
def _cached_run_width_100pt(
    bucket: str, bold: bool, is_wide: bool, run: str
) -> float:
    """Measure a single script run at 100pt with LRU memoization."""
    fallback_unit = 100.0 if is_wide else (60.0 if bucket == "mono" else 54.0)
    font = _load_face_100pt("cjk" if is_wide else bucket, bold=bold)
    if font is None:
        return len(run) * fallback_unit * (1.06 if bold else 1.0)
    try:
        return float(font.getlength(run))
    except RuntimeError:
        return len(run) * fallback_unit * (1.06 if bold else 1.0)


def measure_text_width_pt(
    text: str,
    font_name: str = "Arial",
    font_pt: float = 11.0,
    bold: bool = False,
) -> float:
    """Measure rendered horizontal advance in points (1/72 inch) for single-line text."""
    if not text or font_pt <= 0:
        return 0.0
    if "\n" in text or "\r" in text or "\u2028" in text or "\u2029" in text:
        parts = text.splitlines()
        if not parts:
            return 0.0
        return max(
            measure_text_width_pt(line, font_name=font_name, font_pt=font_pt, bold=bold)
            for line in parts
        )
    clean_text = "".join(
        " " if (ord(ch) < 32 or ord(ch) == 127) else ch for ch in text
    )
    if not clean_text:
        return 0.0
    bucket = classify_font_bucket(font_name)
    total_100 = sum(
        _cached_run_width_100pt(bucket, bold, is_wide, seg)
        for is_wide, seg in _split_script_runs(clean_text)
    )
    # When Calibri/Aptos is requested on a host lacking Calibri/Carlito, Arial is ~9% wider
    low = (font_name or "").strip().lower()
    if low in ("calibri", "aptos", "aptos narrow") and bucket != "calibri":
        total_100 *= 0.91
    return total_100 * (font_pt / 100.0)


@functools.lru_cache(maxsize=256)
def excel_max_digit_width_pt(
    font_name: str = "Calibri",
    font_pt: float = 11.0,
    bold: bool = False,
) -> float:
    """Compute Excel's Max Digit Width (MDW, max advance of '0'..'9') in points.

    Per ECMA-376 §18.3.1.13, Excel column widths are expressed in multiples of
    the Normal style font's MDW. On hosts without `Calibri.ttf` or metric-compatible
    `Carlito-Regular.ttf`, uses the empirical Excel GDI ratio `0.485 * font_pt`
    (`5.335pt` at `11pt`) rather than Arial's wider `6.117pt`.
    """
    if font_pt <= 0:
        return 5.335
    low = (font_name or "").strip().lower()
    if low in _CALIBRI_LIKE_NAMES:
        cal_face = _load_face_100pt("calibri", bold=bold)
        if cal_face is not None:
            mdw_100 = max(float(cal_face.getlength(str(d))) for d in range(10))
            return mdw_100 * (font_pt / 100.0)
        return 0.485 * font_pt * (1.05 if bold else 1.0)

    return max(
        measure_text_width_pt(str(d), font_name=font_name, font_pt=font_pt, bold=bold)
        for d in range(10)
    )


def cache_info():
    """Expose LRU cache statistics for diagnostics and unit tests."""
    return _cached_run_width_100pt.cache_info()
