"""OCR-free, layout-preserving translation for PDFs and images.

The model reads the page and translates it. It never decides where text goes.

That split is not stylistic. Asked for bounding boxes on a 2000x1125 page,
gemma4:31b-cloud declared the page to be 938x658 and then placed 22 of 48 boxes
outside its own declared bounds — output no single affine correction recovers.
Reading and translating the same page was excellent. So geometry is measured
from the document, and the model is only ever asked for text.

    Stage 0  classify   does the page carry a usable text layer?
    Stage 1  ground     measure every text unit's box, size and colour
    Stage 2  read       one vision call per page: {unit id -> translation}
    Stage 3  validate   coverage, unknown ids, expansion ratio
    Stage 4  typeset    redact the source glyphs, draw into the measured box

Path A (PDF with a text layer) takes geometry from the PDF itself. Path B
(scanned PDF, PNG/JPEG) measures ink with morphology and connected components —
that locates *where* text sits without recognising a single character, so the
no-OCR property holds; all reading is still done by the model.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import inspect
import io
import json
import logging
import os
import re
from dataclasses import dataclass, field

from infitrans.config import settings
from infitrans.engine.font_resolver import (
    FontFamilyBundle,
    compute_page_body_weight,
    detect_page_stroke_bold_bboxes,
    extract_compatible_embedded_font,
    is_bold_span as _fr_is_bold_span,
    is_italic_span as _fr_is_italic_span,
    is_medium_span as _fr_is_medium_span,
    is_monospace_span as _fr_is_monospace_span,
    is_serif_span as _fr_is_serif_span,
    load_clean_ttf_buffer,
    resolve_font_bundle,
    resolve_font_path,
)
from infitrans.engine.pdf_rich_spans import (
    StyledRun,
    encode_inline_tags,
    has_inline_tags,
    render_rich_unit_htmlbox,
    repair_inline_tags,
    strip_inline_tags,
)
from infitrans.engine.pdf_typeset_layout import (
    URL_TOKEN_RE,
    collect_overflow_rephrase_candidates,
    compute_tier1_borrowed_x,
    detect_reflowing_link_underlines,
    dp_balanced_wrap,
    harmonize_peer_plans,
    infer_unit_alignment,
    obstacle_safe_x_for_band,
    pad_skip_rects,
    rect_hits_vector_obstacle,
    resolve_layout_policy,
    subtract_skip_rects,
    verify_post_redaction_integrity,
    verify_rephrase_entities,
)

logger = logging.getLogger(__name__)

IMAGE_TYPES = {"png", "jpg", "jpeg", "webp", "tiff"}

# Baseline-band height, in points, used to group spans into lines. Wide enough
# to absorb the sub-point baseline jitter between mixed Latin/CJK runs.
_BAND = 4

# Spans consisting only of punctuation. These must never stand alone as units:
# translated in isolation they contribute nothing and strand a bracket.
_PUNCT_ONLY = re.compile(r"[（）()\[\]{}【】「」『』・:：;；,、.。…\-–—/／|｜]+")

# Standalone list markers. Vertical clustering exists to rejoin wrapped text and
# vertical CJK; a bullet is neither. Merging two of them from consecutive lines
# produced one tall "○○" unit, and the second sub-bullet lost its marker.
_LIST_MARKER = re.compile(
    r"^[○●◯◦・･·▪▫■□◆◇※→>\-*•\u2460-\u2473\u24ea\u24f5-\u24fe\u2776-\u2793]+$"
)
_CALLOUT_DINGBAT_RE = re.compile(
    r"^[\u2460-\u2473\u24ea\u24f5-\u24fe\u2776-\u2793]+$"
)
_TOC_DOT_LEADER_RE = re.compile(r"^\s*(?:\.\s*){3,}\s*$")
_TOC_PAGE_NUM_RE = re.compile(r"^[0-9ivxlcdmIVXLCDM]{1,6}$")
_MONOSPACE_FONT_RE = re.compile(
    r"(?:mono|menlo|consolas|courier|fira\s*code|jetbrains|source\s*code|"
    r"inconsolata|mplus\d*mn|ubuntu\s*mono|liberation\s*mono|sf\s*mono|"
    r"lucida\s*console|andale\s*mono)",
    re.IGNORECASE,
)
_SANS_FONT_RE = re.compile(
    r"(?:sans|myriad|arial|helvetica|gothic|calibri|verdana|tahoma|segoe|"
    r"inter\b|roboto|kittype|avenir|futura|gill|trebuchet|lato|montserrat)",
    re.IGNORECASE,
)
_SERIF_FONT_RE = re.compile(
    r"(?:serif|bookman|times|georgia|palatino|garamond|minion|cambria|charter|"
    r"century|baskerville|caslon|sabon|merriweather|lora\b|utopia|crimson|tinos)",
    re.IGNORECASE,
)
_ICON_FONT_RE = re.compile(
    r"(?:fontawesome|glyphicons|ionicons|material\s*icons|wingdings|webdings|zapfdingbats)",
    re.IGNORECASE,
)

# Katakana, including the prolonged-sound mark. The script whose mid-word line
# wrapping produced the "コン/テナ" fragments on diagram pages.
_KATAKANA = re.compile(r"[\u30a0-\u30ff]")

# Inline superscript/citation tokens (e.g. "(1)", "(i)(ii)", "[2]", "®", "SM", "TM")
# rendered at 40-80% of parent line font size on financial/scientific PDFs.
_SUPERSCRIPT_RE = re.compile(
    r"^(?:\([0-9ivxlcdmIVXLCDM,\s]+\)|\[[0-9ivxlcdmIVXLCDM,\s]+\]|[0-9,]+|[*†‡§™®]+|SM|TM)+$"
)

# Leading markers that start a new list item, footnote, numbered point, quote, or attribution.
_PROSE_BLOCK_START_RE = re.compile(
    r"^\s*(?:[○●◯◦・･·▪▫■□◆◇※→>\-*•\u2460-\u2473\u24ea\u24f5-\u24fe\u2776-\u2793]|\([0-9ivxlcdmIVXLCDM]+\)|\[[0-9]+\]|[0-9]+[.)]\s|[“\"']\s*[A-Z\u00C0-\u00DE0-9])"
)

_PROSE_CONT_END_WORDS = frozenset(
    {
        "and", "or", "of", "to", "in", "for", "with", "by", "from", "as", "at",
        "on", "the", "a", "an", "our", "its", "their", "is", "are", "was", "were",
        "that", "which", "including", "excluding", "between", "into", "over",
        "under", "through", "per", "vs", "v", "&",
    }
)
_CJK_CHAR_RE = re.compile(r"[\u3000-\u9fff\uff00-\uffef\uac00-\ud7af]")
_NUMBERED_MARKER_ONLY_RE = re.compile(
    r"^(?:[0-9]{1,2}[.)]|\([0-9a-zA-Z]{1,4}\)|\[[0-9]{1,3}\])$"
)
_FOOTNOTE_LEAD_MARKER_RE = re.compile(r"^\([0-9ivxlcdmIVXLCDM]{1,4}\)$")
_LEADING_FN_PREFIX_RE = re.compile(r"^(\([0-9ivxlcdmIVXLCDM]{1,4}\))\s+(.+)$", re.DOTALL)

# Control / line-break codepoints that crash Pillow's single-line libraqm shaper.
_PIL_CTRL_RE = re.compile(r"[\r\n\t\x00-\x1f\x7f\u2028\u2029]+")


def _pil_clean_line(s: str) -> str:
    """Sanitize a string for single-line Pillow FreeType calls (prevents raqm_layout crash)."""
    if not s:
        return ""
    return _PIL_CTRL_RE.sub(" ", s)


def _safe_pil_getbbox(pil_font, s: str) -> tuple[float, float, float, float] | None:
    """raqm-safe wrapper around PIL FreeTypeFont.getbbox supporting newlines & control chars."""
    if not s:
        return None
    if "\n" in s or "\r" in s or "\u2028" in s or "\u2029" in s:
        lines = [_pil_clean_line(part) for part in s.splitlines()]
        lines = [ln for ln in lines if ln]
        if not lines:
            return None
        bbs = [_safe_pil_getbbox(pil_font, ln) for ln in lines]
        bbs = [b for b in bbs if b is not None]
        if not bbs:
            return None
        min_x0 = min(float(b[0]) for b in bbs)
        min_y0 = min(float(b[1]) for b in bbs)
        max_x1 = max(float(b[2]) for b in bbs)
        total_h = sum(max(1.0, float(b[3] - b[1])) for b in bbs)
        return (min_x0, min_y0, max_x1, min_y0 + total_h)

    clean = _pil_clean_line(s)
    if not clean:
        return None
    try:
        bb = pil_font.getbbox(clean)
        return (float(bb[0]), float(bb[1]), float(bb[2]), float(bb[3])) if bb else None
    except RuntimeError:
        sz = float(getattr(pil_font, "size", 12) or 12)
        total_w = 0.0
        for ch in clean:
            try:
                cbb = pil_font.getbbox(ch)
                total_w += float(cbb[2] - cbb[0]) if cbb else sz * 0.55
            except RuntimeError:
                total_w += sz * 0.55
        return (0.0, 0.0, total_w, sz)


_PAREN_NUMERIC_RE = re.compile(
    r"^[（(\[]\s*(?:[$€£¥+\-]?\s*\d[\d,.\s]*(?:%|bps|bp|pts|pt|x|m|bn|k)?|[$€£¥][A-Za-z]{1,3})\s*[）)\]]$",
    re.IGNORECASE,
)
_TABLE_NUMERIC_CELL_RE = re.compile(
    r"^[（(\[]?\s*(?:[$€£¥+\-]?\s*\d[\d,.\s]*(?:%|bps|bp|pts|pt|x|m|bn|k)?|[-–—])\s*[）)\]]?$",
    re.IGNORECASE,
)


def _is_continuation(upper: str, lower: str) -> bool:
    """True when two vertically stacked fragments read as one interrupted run.

    Merging every tight stack retypes genuinely separate list rows as one box,
    so a stack only merges when the upper fragment visibly does NOT end at a
    natural word boundary in the source script (or the pair shares a drawn
    node box — see _same_node_box). The signals, each measured on the sample
    diagram corpus:

    * a single-glyph fragment is vertical writing (the stacked A/P/I columns);
    * a lower fragment opening with a bracket is a parenthetical caption of
      the line above it — コンテナ + (POD) (excluding accounting negatives like "(0.2)" or "(60 bps)");
    * a trailing hyphen is explicit hyphenation;
    * lowercase Latin butting lowercase Latin is one word split — Con|tainer;
    * two short katakana fragments are one word split — コン|テナ. Capped at
      two characters each because a 3+ katakana fragment (カメラ, テレビ) is
      usually a complete word, i.e. a real list row.
    """
    a, b = upper.strip(), lower.strip()
    if not a or not b:
        return True
    if (a.isdigit() and len(b) > 1) or (b.isdigit() and len(a) > 1):
        return False
    if (
        _TABLE_NUMERIC_CELL_RE.fullmatch(a)
        and _TABLE_NUMERIC_CELL_RE.fullmatch(b)
        and (len(a) > 1 or len(b) > 1)
    ):
        return False
    if len(a) <= 1 or len(b) <= 1:
        return True
    if b[0] in "（([「【":
        if _PAREN_NUMERIC_RE.match(b):
            return False
        return True
    if a[-1] in "-‐–":
        return True
    if a[-1].isascii() and a[-1].islower() and b[0].isascii() and b[0].islower():
        return True
    if (
        len(a) <= 2
        and len(b) <= 2
        and _KATAKANA.match(a[-1])
        and _KATAKANA.match(b[0])
    ):
        return True
    return False


def _node_boxes(page) -> list[tuple[float, float, float, float]]:
    """Drawn rectangles that look like diagram node boxes.

    On diagram pages a label and its wrapped continuation sit inside one drawn
    shape (a VM box, a database cylinder); the shape is the strongest grouping
    hint there is. Only moderate-sized shapes qualify — the page frame and the
    background sheet contain everything and would group across nodes.
    """
    boxes = []
    for d in page.get_drawings():
        r = d["rect"]
        if 10 <= r.width <= 300 and 10 <= r.height <= 200:
            boxes.append((r.x0, r.y0, r.x1, r.y1))
    return boxes


def _same_node_box(ab, bb, boxes) -> bool:
    """True when both bboxes sit inside one drawn box that tightly wraps them.

    The 8x area cap keeps a mid-sized frame around a whole column of separate
    rows from acting as a grouping hint: a node box wraps its own label
    closely, a frame does not.
    """
    if not boxes:
        return False
    ux0, uy0 = min(ab[0], bb[0]), min(ab[1], bb[1])
    ux1, uy1 = max(ab[2], bb[2]), max(ab[3], bb[3])
    uarea = max((ux1 - ux0) * (uy1 - uy0), 1.0)
    for x0, y0, x1, y1 in boxes:
        if (
            x0 - 1.5 <= ux0
            and y0 - 1.5 <= uy0
            and x1 + 1.5 >= ux1
            and y1 + 1.5 >= uy1
            and (x1 - x0) * (y1 - y0) <= 8 * uarea
        ):
            return True
    return False


def _hidden_span_rects(page) -> list[tuple[float, float, float, float]]:
    """Bboxes of text spans that are invisible on the rendered page.

    A span painted before an opaque filled shape that covers it contributes
    nothing to what the reader sees — the sample diagram carries a stray テナ
    entirely behind a database cylinder. Redacting and retyping it painted
    text onto blank artwork, adding a fragment that exists nowhere in the
    source render. Sequence numbers give exact z-order: a filled drawing with
    a higher seqno than the span was painted later, i.e. on top of it.
    """
    covers = [
        (d["rect"], d["seqno"])
        for d in page.get_drawings()
        if d.get("fill") is not None
        and (d["fill_opacity"] if d.get("fill_opacity") is not None else 1.0) >= 0.99
        and "f" in (d.get("type") or "")
    ]
    if not covers:
        return []
    hidden = []
    for s in page.get_texttrace():
        r = s["bbox"]
        area = max((r[2] - r[0]) * (r[3] - r[1]), 1e-6)
        for cr, seq in covers:
            if seq <= s["seqno"]:
                continue
            ix = min(cr.x1, r[2]) - max(cr.x0, r[0])
            iy = min(cr.y1, r[3]) - max(cr.y0, r[1])
            if ix > 0 and iy > 0 and ix * iy >= 0.95 * area:
                hidden.append(tuple(r))
                break
    return hidden


def _vjoin(upper: str, lower: str) -> str:
    """Join stacked fragments in reading order.

    Restores a space between two multi-character ASCII word/phrase runs that do
    not already carry boundary whitespace or explicit hyphenation (e.g.
    ``Order-taking`` + ``context``, ``Domain`` + ``Boundary``), while keeping
    CJK sub-word wraps (``コン`` + ``テナ``), hyphenated splits (``Con-`` +
    ``tainer``), and single-glyph vertical columns (``A`` / ``P`` / ``I``)
    concatenated directly.
    """
    a, b = upper.strip(), lower.strip()
    if not a or not b:
        return upper + lower
    if upper[-1].isspace() or lower[0].isspace():
        return upper + lower
    if a[-1] in "-‐–":
        return upper + lower
    if (
        len(a) >= 2
        and len(b) >= 2
        and a[-1].isascii()
        and (a[-1].isalnum() or a[-1] in ",:;)?!']")
        and b[0].isascii()
        and (b[0].isalnum() or b[0] in "(\"'")
    ):
        return upper + " " + lower
    return upper + lower


class VisionUnavailableError(RuntimeError):
    """Raised when the optional vision dependencies or fonts are missing."""


def _require_pymupdf():
    try:
        import pymupdf  # noqa: PLC0415

        return pymupdf
    except ImportError as exc:  # pragma: no cover - import guard
        raise VisionUnavailableError(
            "PDF/image translation needs PyMuPDF. Install with: pip install pymupdf"
        ) from exc


def resolve_font(target_lang: str = "") -> str:
    """Locate a coherent primary font covering the target scripts, or explain what is missing.

    Delegates to `font_resolver.resolve_font_path` so Latin/Vietnamese/European
    targets select a coherent matched family (e.g. `Noto Sans` / `Arial`) rather
    than mixing `Arial Unicode.ttf` Regular with `Arial Bold.ttf` Bold.
    """
    custom_font = getattr(settings, "VISION_FONT_PATH", "")
    resolved = resolve_font_path(
        target_lang,
        custom_font_path=custom_font,
        exists_fn=os.path.exists,
    )
    if resolved:
        return resolved
    raise VisionUnavailableError(
        "No Unicode font found for typesetting. Set VISION_FONT_PATH, or install "
        "fonts-noto-core and fonts-noto-cjk in the image."
    )


def _resolve_font_compat(target_lang: str = "") -> str:
    """Invoke `resolve_font(target_lang)` while tolerating 0-arg test monkeypatches."""
    try:
        return resolve_font(target_lang)
    except TypeError:
        return resolve_font()


# ── Units ────────────────────────────────────────────────────────────────────


@dataclass
class Unit:
    """One spatially coherent run of text, with geometry measured from source."""

    id: int
    text: str
    bbox: list[float]
    size: float
    color: int = 0
    page: int = 0
    translated: str | None = None
    clipped: bool = False
    # Path B only: this unit is text found INSIDE a filled band or button, so
    # its erase cover must be the band's own fill, not the page background.
    on_band: bool = False
    # Path A only: a column of stacked single glyphs (vertical writing). The
    # typesetter runs the replacement down the column instead of wrapping it.
    vertical: bool = False
    # Path A only: native PDF text rotation in degrees (0, 90, 270) and box alignment.
    rotate: int = 0
    text_align: int = 0
    # Path B only: the model read this unit and its source contains no
    # source-script characters — a logo wordmark, a bare number, an ID.
    # Nothing to translate: the unit is never erased and never typeset,
    # so the original pixels survive untouched.
    skipped: bool = False
    # Path B only: the model's verbatim transcription of the crop, kept for
    # audit (it is also what decides `skipped`).
    source_read: str = ""
    # Native DTP layout preservation metadata (pixel-canvas pipeline).
    dtp_role: str = ""
    dtp_align: str = "left"
    dtp_bold: bool = False
    dtp_italic: bool = False
    dtp_serif: bool = False
    dtp_mono: bool = False
    dtp_container: tuple[int, int, int, int] | None = None
    dtp_anchor_cx: float | None = None
    badge_color: tuple[int, int, int] | None = None
    badge_side: str = ""
    src_baseline_y: float = 0.0
    hanging_indent: float = 0.0
    styled_runs: list = field(default_factory=list)
    accent_palette: dict[str, int] = field(default_factory=dict)
    tagged_source: str = ""

    @property
    def rgb(self) -> tuple[float, float, float]:
        c = self.color
        return ((c >> 16 & 255) / 255, (c >> 8 & 255) / 255, (c & 255) / 255)


@dataclass
class PageReport:
    page: int
    units: int = 0
    clipped: int = 0
    missing: list[int] = field(default_factory=list)
    seams: list = field(default_factory=list)
    text_mask: object = None
    ui_components: list = field(default_factory=list)
    peer_baseline_groups: list[list[float]] = field(default_factory=list)

    @property
    def needs_review(self) -> bool:
        return bool(self.missing) or self.clipped > 0.05 * max(self.units, 1)


# ── Stage 0/1: grounding ─────────────────────────────────────────────────────


def has_text_layer(page, min_spans: int = 8) -> bool:
    """True when the page carries enough real spans to ground Path A.

    A scan wrapped in a PDF reports none; a scan with a stamped page number
    reports one or two, which must not qualify.
    """
    n = sum(
        1
        for b in page.get_text("dict")["blocks"]
        if b.get("type") == 0
        for line in b["lines"]
        for s in line["spans"]
        if s["text"].strip()
    )
    return n >= min_spans


_BARE_SUP_DIGITS_RE = re.compile(r"\d{1,2}(?:[,\-]\d{1,2})*")
_SI_UNIT_SUFFIX_RE = re.compile(
    r"(?:^|\b)(?:mm|cm|dm|km|mg|kg|ug|ml|dl|ft|yd|mi|hz|khz|mhz|ghz|kb|mb|gb|tb)$",
    re.IGNORECASE,
)
_WORD_TAIL_RE = re.compile(r"[A-Za-z\u00C0-\u024F]{2,}$")


_ITALIC_FONT_SUFFIX_RE = re.compile(r"[-_,\s]*(?:italic|oblique|it)\b", re.IGNORECASE)


def _is_bold_span(
    font_name: str,
    flags: int = 0,
    *,
    body_weight_rank: int | None = None,
    stroke_bold: bool = False,
) -> bool:
    """True when PDF span metadata marks Medium/Demi/SemiBold/Bold/Black or synthetic bold."""
    return _fr_is_bold_span(
        font_name,
        flags,
        body_weight_rank=body_weight_rank,
        stroke_bold=stroke_bold,
    )


def _is_italic_span(font_name: str, flags: int = 0) -> bool:
    """True when PDF span metadata marks an italic or oblique typeface."""
    return _fr_is_italic_span(font_name, flags)


def _is_monospace_span(font_name: str, flags: int = 0) -> bool:
    """True when PDF span uses a fixed-pitch / programming code typeface."""
    return _fr_is_monospace_span(font_name, flags)


def _is_serif_span(font_name: str, flags: int = 0) -> bool:
    """True when PDF span explicitly names a proportional serif typeface."""
    return _fr_is_serif_span(font_name, flags)


def _is_icon_or_pua_span(font_name: str, text: str) -> bool:
    """True for icon fonts (FontAwesome/Dingbats), Private Use Area glyphs, or single ornamental Drop-Cap/Beta glyphs."""
    stripped = (text or "").strip()
    if not stripped:
        return False
    fn = (font_name or "").split("+")[-1].strip().lower()
    if _ICON_FONT_RE.search(fn):
        return True
    if all(
        (0xE000 <= ord(ch) <= 0xF8FF) or (0xF0000 <= ord(ch) <= 0x10FFFF)
        for ch in stripped
        if not ch.isspace()
    ):
        return True
    if "apple-chancery" in fn and len(stripped) <= 2:
        return True
    return False


def _font_style_key(item: dict) -> tuple[str, bool]:
    """Normalize `(base_family, is_bold)` ignoring inline italic citation toggles."""
    raw_font = (item.get("font") or "").split("+")[-1].strip().lower()
    base_font = _ITALIC_FONT_SUFFIX_RE.sub("", raw_font)
    is_bold = bool(item.get("bold")) or _is_bold_span(raw_font, int(item.get("flags", 0)))
    return (base_font, is_bold)


def _item_runs(item: dict) -> list[StyledRun]:
    """Return a shallow-copied `StyledRun` list for a span/cluster dict."""
    existing = item.get("runs")
    if isinstance(existing, list) and existing:
        return [
            StyledRun(
                text=r.text,
                bold=r.bold,
                italic=r.italic,
                medium=r.medium,
                serif=r.serif,
                mono=r.mono,
                color=r.color,
                superscript=r.superscript,
                subscript=r.subscript,
                underline=r.underline,
                link_uri=r.link_uri,
                size=r.size,
            )
            for r in existing
        ]
    txt = str(item.get("text") or "")
    if not txt:
        return []
    fn = str(item.get("font") or "")
    fl = int(item.get("flags", 0) or 0)
    return [
        StyledRun(
            text=txt,
            bold=bool(item.get("bold", False)),
            italic=bool(item.get("italic", _is_italic_span(fn, fl))),
            medium=bool(item.get("medium", _fr_is_medium_span(fn, fl))),
            serif=bool(item.get("serif", False)),
            mono=bool(item.get("mono", _is_monospace_span(fn, fl))),
            color=int(item.get("color", 0) or 0),
            superscript=bool(item.get("superscript", bool(fl & 1))),
            size=float(item.get("size", 0.0) or 0.0),
        )
    ]


def _merge(a: dict, b: dict) -> None:
    ab, bb = a["bbox"], b["bbox"]
    a_dom_w = float(a.get("_dom_w", max(0.0, ab[2] - ab[0])))
    b_dom_w = float(b.get("_dom_w", max(0.0, bb[2] - bb[0])))
    b_raw = b["text"]
    b_strip = b_raw.strip()
    a_rstrip = a["text"].rstrip()
    a_strip = a["text"].strip()
    a_runs = _item_runs(a)
    b_runs = _item_runs(b)
    if (
        _FOOTNOTE_LEAD_MARKER_RE.fullmatch(a_strip) is not None
        and bb[0] > ab[0] + 2.0
        and abs(b["size"] - a["size"]) <= 2.2
        and bool(b_strip)
        and (
            b_strip[0].isalnum()
            or (len(b_strip) > 1 and b_strip[0] in "“\"'‘" and b_strip[1].isalnum())
        )
        and float(a.get("hanging_indent", 0.0)) <= 0.0
    ):
        a["hanging_indent"] = round(float(bb[0] - ab[0]), 2)
        a["text"] = f"{a_strip} {b_raw.lstrip()}"
        if a_runs:
            a_runs[-1].text = a_runs[-1].text.rstrip()
        if b_runs:
            b_runs[0].text = b_runs[0].text.lstrip()
        a["runs"] = a_runs + [StyledRun(text=" ", color=int(a.get("color", 0) or 0))] + b_runs
    elif (
        b["size"] > a["size"] + 0.5
        and _SUPERSCRIPT_RE.fullmatch(a_strip)
        and not a["text"].endswith(" ")
        and not b_raw.startswith(" ")
        and b_strip not in ".,;:!?)]}"
    ):
        a["text"] = a["text"] + " " + b_raw
        a["runs"] = a_runs + [StyledRun(text=" ", color=int(b.get("color", 0) or 0))] + b_runs
    elif (
        0.35 * a["size"] <= b["size"] <= 0.82 * a["size"]
        and ab[3] - bb[3] >= 0.18 * a["size"]
        and _BARE_SUP_DIGITS_RE.fullmatch(b_strip) is not None
        and _WORD_TAIL_RE.search(a_rstrip) is not None
        and _SI_UNIT_SUFFIX_RE.search(a_rstrip) is None
        and not a["text"].endswith((" ", "(", "[", "/"))
    ):
        trail_ws = b_raw[len(b_raw.rstrip()) :]
        a["text"] = f"{a_rstrip}({b_strip}){trail_ws}"
        if a_runs:
            a_runs[-1].text = a_runs[-1].text.rstrip()
        sup_run = StyledRun(
            text=f"({b_strip})",
            bold=bool(b.get("bold", False)),
            italic=bool(b.get("italic", False)),
            serif=bool(b.get("serif", False)),
            color=int(b.get("color", a.get("color", 0)) or 0),
            superscript=True,
            size=float(b.get("size", 0.0) or 0.0),
        )
        new_runs = a_runs + [sup_run]
        if trail_ws:
            new_runs.append(StyledRun(text=trail_ws, color=int(a.get("color", 0) or 0)))
        a["runs"] = new_runs
    elif (
        abs(a["size"] - b["size"]) < 2.0
        and bb[0] - ab[2] >= 0.18 * max(a["size"], b["size"])
        and a["text"]
        and b_raw
        and not a["text"][-1].isspace()
        and not b_raw[0].isspace()
        and a["text"][-1] not in "([{-–—/¥$€£"
        and b_raw[0] not in ")]}.,:;!?%/-–—"
        and not _CJK_CHAR_RE.search(a["text"][-1] + b_raw[0])
    ):
        a["text"] = a["text"] + " " + b_raw
        a["runs"] = a_runs + [StyledRun(text=" ", color=int(a.get("color", 0) or 0))] + b_runs
    else:
        a["text"] += b_raw
        a["runs"] = a_runs + b_runs
    b_is_url = "http://" in b_strip.lower() or "https://" in b_strip.lower()
    a_is_url = "http://" in a_rstrip.lower() or "https://" in a_rstrip.lower()
    a_is_mono = _is_monospace_span(a.get("font", ""), int(a.get("flags", 0)))
    b_is_mono = _is_monospace_span(b.get("font", ""), int(b.get("flags", 0)))
    take_b_style = False
    if a_is_mono and not b_is_mono:
        take_b_style = True
    elif b_is_mono and not a_is_mono:
        take_b_style = False
    elif b["size"] > a["size"] + 0.5 or (
        abs(b["size"] - a["size"]) <= 0.5 and b_dom_w > a_dom_w
    ):
        take_b_style = True

    if take_b_style:
        if "font" in b:
            a["font"] = b["font"]
        if "flags" in b:
            a["flags"] = b["flags"]
        if "bold" in b:
            a["bold"] = b["bold"]
        if "italic" in b:
            a["italic"] = b["italic"]
        if "serif" in b:
            a["serif"] = b["serif"]
        if "mono" in b:
            a["mono"] = b["mono"]
        if "origin_y" in b:
            a["origin_y"] = b["origin_y"]
        if not b_is_url:
            a["color"] = b.get("color", a.get("color", 0))
    elif a_is_url and not b_is_url and abs(b["size"] - a["size"]) <= 0.5:
        a["color"] = b.get("color", a.get("color", 0))
    if not (b_is_mono and not a_is_mono):
        a["_dom_w"] = b_dom_w if (a_is_mono and not b_is_mono) else max(a_dom_w, b_dom_w)
    a["bbox"] = [
        min(ab[0], bb[0]),
        min(ab[1], bb[1]),
        max(ab[2], bb[2]),
        max(ab[3], bb[3]),
    ]
    if a_is_mono and not b_is_mono:
        a["size"] = b["size"]
    elif not (b_is_mono and not a_is_mono):
        a["size"] = max(a["size"], b["size"])


def _reading_order(spans: list[dict]) -> list[dict]:
    """Order spans top-to-bottom, then left-to-right within each line.

    Lines are found by actual vertical overlap rather than by rounding the top
    edge or bucketing the centre into fixed bands. Both of those break on mixed
    Latin/CJK runs, where the two fonts sit ~1pt apart:

      * ``round(bbox[1])`` put ``専用`` ahead of the ``SSO(`` it belongs to, so
        the left-to-right scan saw a negative gap and split the label;
      * bucketing the centre merely moved the problem to band boundaries — in
        ``初期構築費用：800,000円(税別)`` the Gothic and Arial spans landed in
        adjacent buckets and the line came apart as ``800,000(``.

    Overlap has no such edge: two spans on one line always overlap, wherever
    that line happens to fall. Normal-sized spans establish baselines first so
    small inline superscripts attach to their own horizontally adjacent word
    instead of an unrelated column across the page.
    """
    lines: list[dict] = []
    normal_spans: list[dict] = []
    sup_spans: list[dict] = []
    for s in sorted(spans, key=lambda s: (s["bbox"][1] + s["bbox"][3]) / 2):
        st = s["text"].strip()
        is_sup = (
            len(st) <= 12
            and bool(_SUPERSCRIPT_RE.fullmatch(st))
            and any(
                s["size"] <= 0.84 * o["size"]
                for o in spans
                if o is not s and abs(o["bbox"][1] - s["bbox"][1]) <= o["size"]
            )
        )
        if is_sup:
            sup_spans.append(s)
        else:
            normal_spans.append(s)

    for s in normal_spans:
        sx0, y0, sx1, y1 = s["bbox"]
        for line in lines:
            overlap = min(y1, line["y1"]) - max(y0, line["y0"])
            if overlap > 0.55 * min(y1 - y0, line["y1"] - line["y0"]):
                if any(
                    min(sx1, it["bbox"][2]) - max(sx0, it["bbox"][0]) > 1.0
                    and min(y1, it["bbox"][3]) - max(y0, it["bbox"][1])
                    <= 0.25 * min(max(0.5, y1 - y0), max(0.5, it["bbox"][3] - it["bbox"][1]))
                    for it in line["items"]
                ):
                    continue
                line["items"].append(s)
                line["y0"] = min(line["y0"], y0)
                line["y1"] = max(line["y1"], y1)
                break
        else:
            lines.append({"y0": y0, "y1": y1, "items": [s]})

    for s in sup_spans:
        sx0, y0, sx1, y1 = s["bbox"]
        sh = max(0.5, y1 - y0)
        best_line = None
        best_key = None
        for line in lines:
            item_scores = []
            for it in line["items"]:
                ib = it["bbox"]
                ov_it = min(y1, ib[3]) - max(y0, ib[1])
                if ov_it <= 0.30 * min(sh, max(0.5, ib[3] - ib[1])):
                    continue
                dx_it = max(0.0, sx0 - ib[2], ib[0] - sx1)
                max_em = max(s["size"], it["size"])
                adj_it = 1 if dx_it <= 2.2 * max_em else 0
                item_scores.append((adj_it, -dx_it if adj_it else ov_it))
            if not item_scores:
                continue
            cand_key = max(item_scores)
            if best_key is None or cand_key > best_key:
                best_key = cand_key
                best_line = line
        if best_line is not None:
            best_line["items"].append(s)
            best_line["y0"] = min(best_line["y0"], y0)
            best_line["y1"] = max(best_line["y1"], y1)
        else:
            lines.append({"y0": y0, "y1": y1, "items": [s]})

    ordered: list[dict] = []
    for line in sorted(lines, key=lambda ln: ln["y0"]):
        ordered.extend(sorted(line["items"], key=lambda s: s["bbox"][0]))
    return ordered


def _cluster_horizontal(spans: list[dict]) -> list[dict]:
    """Join spans sharing a baseline into words and lines.

    All three conditions must hold: >55% vertical overlap of the shorter span, a
    gap within 1.2 em, and sizes within 2.5 pt (or adjacent inline superscripts).
    The size guard stops a heading absorbing the body line beside it.
    """
    spans = _reading_order(spans)
    out: list[dict] = []
    cur: dict | None = None
    for s in spans:
        x0, y0, x1, y1 = s["bbox"]
        if cur is not None:
            cb = cur["bbox"]
            overlap = min(y1, cb[3]) - max(y0, cb[1])
            gap = x0 - cb[2]
            em = max(s["size"], cur["size"])
            # Punctuation that stands alone — an orphan bracket, colon or
            # ellipsis — belongs to whatever it abuts, whatever its metrics say.
            # Left on its own it becomes a "unit" the model translates in
            # isolation, and the label loses a bracket.
            s_txt = s["text"].strip()
            cur_txt = cur["text"].strip()
            punctuation = _PUNCT_ONLY.fullmatch(s_txt) is not None or _PUNCT_ONLY.fullmatch(cur_txt) is not None
            trailing_sup = (
                len(s_txt) <= 12
                and _SUPERSCRIPT_RE.fullmatch(s_txt) is not None
                and 0.35 * cur["size"] <= s["size"] <= 0.82 * cur["size"]
                and -2.5 <= gap <= 0.70 * cur["size"]
                and y0 >= cb[1] - 3.0
                and y1 <= cb[3] + 1.5
            )
            leading_sup = (
                len(cur_txt) <= 12
                and _SUPERSCRIPT_RE.fullmatch(cur_txt) is not None
                and 0.35 * s["size"] <= cur["size"] <= 0.82 * s["size"]
                and -2.5 <= gap <= 2.0 * s["size"]
                and cb[1] >= y0 - 3.0
                and cb[3] <= y1 + 1.5
            )
            is_sup = trailing_sup or leading_sup
            is_footnote_hang_marker = (
                _FOOTNOTE_LEAD_MARKER_RE.fullmatch(cur_txt) is not None
                and cur["size"] <= 9.5
                and (cb[0] <= 95.0 or (" " in s_txt and len(s_txt) >= 12))
                and bool(s_txt)
                and (
                    s_txt[0].isalpha()
                    or (len(s_txt) > 1 and s_txt[0] in "“\"'‘" and s_txt[1].isalpha())
                )
                and -1.5 <= gap <= 2.6 * em
                and abs(s["size"] - cur["size"]) <= 2.5
            )
            is_callout_badge = (
                _CALLOUT_DINGBAT_RE.fullmatch(cur_txt) is not None
                or _CALLOUT_DINGBAT_RE.fullmatch(s_txt) is not None
            )
            is_tab_list_marker = is_callout_badge or (
                not is_sup
                and not is_footnote_hang_marker
                and (
                    _LIST_MARKER.fullmatch(cur_txt) is not None
                    or _NUMBERED_MARKER_ONLY_RE.fullmatch(cur_txt) is not None
                )
                and gap > 0.45 * em
            )
            style_transition = (
                bool(cur.get("bold")) != bool(s.get("bold"))
                or bool(cur.get("italic")) != bool(s.get("italic"))
                or bool(cur.get("mono")) != bool(s.get("mono"))
                or int(cur.get("color", 0) or 0) != int(s.get("color", 0) or 0)
            )
            is_inline_style_cont = (
                not is_tab_list_marker
                and not is_footnote_hang_marker
                and style_transition
                and abs(s["size"] - cur["size"]) < 2.5
                and (
                    (bool(s_txt) and s_txt[0].islower())
                    or bool(cur.get("mono"))
                    or bool(s.get("mono"))
                    or cur["text"].endswith((" ", "\xa0", ":", ",", "(", "[", "—", "-"))
                    or s["text"].startswith((" ", "\xa0"))
                )
            )
            eff_gap = (
                gap
                + (0.26 * em if cur["text"].endswith(" ") else 0.0)
                + (0.26 * em if s["text"].startswith(" ") else 0.0)
            )
            max_gap = (
                2.6 * em
                if is_footnote_hang_marker
                else (
                    1.2 * em
                    if (
                        punctuation
                        or is_sup
                        or _CJK_CHAR_RE.search(cur_txt)
                        or _CJK_CHAR_RE.search(s_txt)
                    )
                    else 0.65 * em
                )
            )
            gap_ceil = 2.6 * em if is_footnote_hang_marker else 1.2 * em
            gap_ok = -2.5 <= gap <= gap_ceil and (
                max_gap >= 1.19 * em
                or eff_gap <= max_gap
                or (is_inline_style_cont and gap <= 0.95 * em)
            )
            size_ok = punctuation or is_sup or abs(s["size"] - cur["size"]) < 2.5
            ov_need = 0.30 if is_sup else 0.55
            if (
                not is_tab_list_marker
                and overlap > ov_need * min(y1 - y0, cb[3] - cb[1])
                and gap_ok
                and size_ok
            ):
                _merge(cur, s)
                continue
        cur = dict(s)
        out.append(cur)
    return out


def _absorb_orphan_punctuation(units: list[dict]) -> list[dict]:
    """Fold an isolated punctuation unit into the unit it abuts on its own line.

    Strictly same-line and strictly adjacent. An earlier version chose the
    nearest neighbour in two dimensions, which pulled brackets onto the line
    above or below — a price like ``初期構築費用：800,000円(税別)`` came apart
    into ``800,000()`` and ``円税別)``. Vertical proximity means nothing here;
    only horizontal adjacency on a shared baseline does.
    """
    if len(units) < 2:
        return units

    keep: list[dict] = []
    for u in units:
        if _PUNCT_ONLY.fullmatch(u["text"].strip()) is None:
            keep.append(u)
            continue

        ux0, uy0, ux1, uy1 = u["bbox"]
        best, best_gap, on_right = None, None, True
        u_text = u["text"].strip()
        prefers_left = bool(re.search(r"[)\]\}>.,;:!?」』】〕'\"”’»›〉》]$", u_text))
        prefers_right = bool(re.search(r"^[(\[{\<「『【〔'\"“‘«‹〈《]", u_text))

        for cand in units:
            if cand is u or _PUNCT_ONLY.fullmatch(cand["text"].strip()):
                continue
            cx0, cy0, cx1, cy1 = cand["bbox"]
            overlap = min(uy1, cy1) - max(uy0, cy0)
            if overlap <= 0.55 * min(uy1 - uy0, cy1 - cy0):
                continue  # different line
            limit = 1.5 * max(u["size"], 1)
            gap_left = ux0 - cx1  # candidate sits to our left
            gap_right = cx0 - ux1  # candidate sits to our right
            for gap, right in ((gap_left, True), (gap_right, False)):
                if not (-2 <= gap <= limit):
                    continue
                is_better = False
                if best_gap is None or gap < best_gap:
                    is_better = True
                elif gap == best_gap:
                    if prefers_left and right and not on_right:
                        is_better = True
                    elif prefers_right and not right and on_right:
                        is_better = True
                    elif best is not None:
                        bcx0, bcy0 = best["bbox"][0], best["bbox"][1]
                        if (cx0, cy0) < (bcx0, bcy0):
                            is_better = True
                if is_better:
                    best, best_gap, on_right = cand, gap, right

        if best is None:
            keep.append(u)  # genuinely standalone — a diagram ellipsis, say
            continue

        if on_right:
            _merge(best, u)  # closing bracket trails its label
        else:
            text = u["text"] + best["text"]  # opening bracket leads it
            _merge(best, u)
            best["text"] = text
    return keep


def _cluster_vertical(items: list[dict], boxes=None) -> list[dict]:
    """Join fragments stacked in a narrow column.

    Vertical CJK labels and wrapped diagram captions arrive as one span per
    character. The <6 em width guard is what keeps real paragraphs from
    collapsing into a single unit.

    Growth is bidirectional. The old loop only absorbed candidates BELOW the
    growing cluster, and the seeds are ordered by rounded x0 — so whenever a
    middle fragment's x0 rounded lower than the top fragment's (テナ at 149.1
    seeds before コン at 150.0), the top line was stranded and translated
    alone: "Con" over "tainer". Whether two fragments belong together is
    symmetric; reachability must be too.

    Each absorption must also read as one interrupted run (_is_continuation)
    or share one tightly wrapping drawn node box (_same_node_box). Geometry
    alone merged genuinely separate list rows: two same-width rows of a tight
    list are exactly as adjacent as two halves of a wrapped label.
    """
    def _box_separates(ab, bb) -> bool:
        if not boxes:
            return False
        for x0, y0, x1, y1 in boxes:
            if (x1 - x0) > 260.0 or (y1 - y0) > 180.0:
                continue
            a_in = (
                x0 - 4.0 <= ab[0]
                and ab[2] <= x1 + 6.0
                and y0 - 2.0 <= ab[1]
                and ab[3] <= y1 + 2.0
            )
            b_in = (
                x0 - 4.0 <= bb[0]
                and bb[2] <= x1 + 6.0
                and y0 - 2.0 <= bb[1]
                and bb[3] <= y1 + 2.0
            )
            if a_in != b_in:
                out_r = bb if a_in else ab
                if (
                    out_r[3] <= y0 + 2.5
                    or out_r[1] >= y1 - 2.5
                    or out_r[2] <= x0 + 2.5
                    or out_r[0] >= x1 - 2.5
                ):
                    return True
        return False

    def _has_intervening_line(upper_bb, lower_bb, seed_idx: int, cand_idx: int) -> bool:
        uy_mid = (upper_bb[1] + upper_bb[3]) * 0.5
        ly_mid = (lower_bb[1] + lower_bb[3]) * 0.5
        ux0, ux1 = min(upper_bb[0], lower_bb[0]), max(upper_bb[2], lower_bb[2])
        for k, other in enumerate(items):
            if k == seed_idx or k == cand_idx or k in used:
                continue
            kb = other["bbox"]
            ky_mid = (kb[1] + kb[3]) * 0.5
            if not (uy_mid + 2.0 < ky_mid < ly_mid - 2.0):
                continue
            if min(ux1, kb[2]) - max(ux0, kb[0]) > 2.0:
                return True
        return False

    items = sorted(items, key=lambda s: (round(s["bbox"][0]), s["bbox"][1]))
    used: set[int] = set()
    out: list[dict] = []
    for i, seed in enumerate(items):
        if i in used:
            continue
        if _LIST_MARKER.match(seed["text"].strip()):
            # A bullet belongs to its own line. Stacking two makes one tall box
            # and silently drops a marker from the list.
            out.append(dict(seed))
            used.add(i)
            continue
        cur = dict(seed)
        used.add(i)
        frags, chars_only = 1, len(seed["text"].strip()) <= 1
        grew = True
        while grew:
            grew = False
            for j, cand in enumerate(items):
                if j in used or _LIST_MARKER.match(cand["text"].strip()):
                    continue
                cb, bb = cur["bbox"], cand["bbox"]
                cw, bw = cb[2] - cb[0], bb[2] - bb[0]
                em = max(cur["size"], cand["size"])
                gap = max(bb[1] - cb[3], cb[1] - bb[3])
                cand_above = (bb[1] + bb[3]) < (cb[1] + cb[3])
                upper, lower = (cand, cur) if cand_above else (cur, cand)
                ub, lb = upper["bbox"], lower["bbox"]
                step_y = (lb[1] - ub[1]) if cand_above else (lb[3] - ub[3])
                same_face = (
                    _font_style_key(cur) == _font_style_key(cand)
                    and cur.get("color") == cand.get("color")
                    and abs(cur["size"] - cand["size"]) <= 0.8
                )
                cx_cb = (cb[0] + cb[2]) * 0.5
                cx_bb = (bb[0] + bb[2]) * 0.5
                tight_diagram_stack = (
                    same_face
                    and min(-1.0, -0.45 * em) <= gap < -0.5
                    and 0.42 * em <= step_y <= 1.08 * em
                    and max(cw, bw) < 8.8 * em
                    and (
                        abs(cb[0] - bb[0]) <= 0.65 * em
                        or abs(cx_cb - cx_bb) <= 0.65 * em
                    )
                )
                u_s, l_s = upper["text"].strip(), lower["text"].strip()
                axis_aligned = (
                    len(u_s) <= 1
                    or len(l_s) <= 1
                    or abs(cb[0] - bb[0]) <= 1.25 * em
                    or abs(cx_cb - cx_bb) <= 1.05 * em
                    or abs(cb[2] - bb[2]) <= 1.05 * em
                )
                w_cap = 8.8 * em if tight_diagram_stack else 6.0 * em
                min_gap = min(-1.0, -0.45 * em) if tight_diagram_stack else -1.0
                if not (
                    axis_aligned
                    and max(cw, bw) < w_cap
                    and min(cb[2], bb[2]) - max(cb[0], bb[0]) > 0.5 * min(cw, bw)
                    and min_gap <= gap <= 0.6 * em
                    and abs(cur["size"] - cand["size"]) < 2.0
                ):
                    continue
                if _box_separates(cb, bb) or _has_intervening_line(ub, lb, i, j):
                    continue
                if (
                    _TABLE_NUMERIC_CELL_RE.fullmatch(u_s)
                    and _TABLE_NUMERIC_CELL_RE.fullmatch(l_s)
                    and (len(u_s) > 1 or len(l_s) > 1)
                ):
                    continue
                if not (
                    tight_diagram_stack
                    or _is_continuation(upper["text"], lower["text"])
                    or _same_node_box(cb, bb, boxes)
                ):
                    continue
                centered_pair = (
                    tight_diagram_stack
                    and abs(cx_cb - cx_bb) <= 0.45 * em
                    and abs(cb[0] - bb[0]) > 2.5
                )
                top_origin_y = upper.get("origin_y", cur.get("origin_y", 0.0))
                u_runs_v = _item_runs(upper)
                l_runs_v = _item_runs(lower)
                text = _vjoin(upper["text"], lower["text"])
                need_sp_v = (
                    text == (upper["text"].rstrip() + " " + lower["text"].lstrip())
                    and upper["text"].rstrip() != ""
                    and lower["text"].lstrip() != ""
                )
                _merge(cur, cand)
                cur["text"] = text
                if u_runs_v and l_runs_v:
                    if need_sp_v:
                        u_runs_v[-1].text = u_runs_v[-1].text.rstrip()
                        l_runs_v[0].text = l_runs_v[0].text.lstrip()
                        cur["runs"] = u_runs_v + [StyledRun(text=" ", color=int(cur.get("color", 0) or 0))] + l_runs_v
                    else:
                        cur["runs"] = u_runs_v + l_runs_v
                if centered_pair:
                    cur["text_align"] = 1
                if top_origin_y:
                    cur["origin_y"] = top_origin_y
                frags += 1
                chars_only = chars_only and len(cand["text"].strip()) <= 1
                used.add(j)
                grew = True
        w = cur["bbox"][2] - cur["bbox"][0]
        h = cur["bbox"][3] - cur["bbox"][1]
        # A column of stacked single glyphs is vertical writing; remember it so
        # the typesetter can run the replacement down the column instead of
        # wrapping "API" into "A" / "PI".
        cur["vertical"] = chars_only and frags >= 2 and h > 1.5 * w
        out.append(cur)
    return out


def _span_rotation_from_dir(direction) -> int:
    """Map PyMuPDF line direction `(dx, dy)` to `insert_textbox(rotate=...)` degrees.

    PyMuPDF rotates counter-clockwise: `dir=(0, 1)` (top-to-bottom clockwise, e.g.
    right-margin sidebar tabs) corresponds to `rotate=270`, while `dir=(0, -1)`
    (bottom-to-top counter-clockwise, e.g. y-axis chart titles) corresponds to `rotate=90`.
    """
    if not isinstance(direction, (tuple, list)) or len(direction) < 2:
        return 0
    dx, dy = float(direction[0]), float(direction[1])
    if abs(dx) < 0.25 and dy > 0.75:
        return 270
    if abs(dx) < 0.25 and dy < -0.75:
        return 90
    return 0


def _cluster_rotated_spans(rot_spans: list[dict]) -> list[dict]:
    """Cluster 90°/270° rotated PDF spans along their vertical baselines and multi-line tabs."""
    if not rot_spans:
        return []

    by_rot: dict[int, list[dict]] = {}
    for s in rot_spans:
        by_rot.setdefault(int(s.get("rotate", 0)), []).append(dict(s))

    clustered_all: list[dict] = []
    for rot, group in by_rot.items():
        # Step 1: group co-linear spans sharing the same vertical column baseline.
        cols: list[dict] = []
        for s in sorted(group, key=lambda item: (item["bbox"][0] + item["bbox"][2]) * 0.5):
            x0, x1 = s["bbox"][0], s["bbox"][2]
            for col in cols:
                ov_x = min(x1, col["x1"]) - max(x0, col["x0"])
                if ov_x > 0.55 * min(max(0.5, x1 - x0), max(0.5, col["x1"] - col["x0"])):
                    col["items"].append(s)
                    col["x0"] = min(col["x0"], x0)
                    col["x1"] = max(col["x1"], x1)
                    break
            else:
                cols.append({"x0": x0, "x1": x1, "items": [s]})

        rot_lines: list[dict] = []
        for col in cols:
            ordered = sorted(
                col["items"],
                key=lambda item: item["bbox"][1] if rot == 270 else -item["bbox"][3],
            )
            cur: dict | None = None
            for s in ordered:
                if cur is not None:
                    cb, sb = cur["bbox"], s["bbox"]
                    em = max(cur["size"], s["size"])
                    gap_y = (sb[1] - cb[3]) if rot == 270 else (cb[1] - sb[3])
                    if -2.5 <= gap_y <= 1.2 * em and abs(cur["size"] - s["size"]) < 2.5:
                        _merge(cur, s)
                        continue
                cur = dict(s)
                rot_lines.append(cur)

        # Step 2: merge adjacent parallel rotated lines inside one tab/label box
        # (for rotate=270, line 1 is on the right and line 2 sits immediately left;
        # for rotate=90, line 1 is on the left and line 2 sits immediately right).
        rot_lines.sort(key=lambda item: -item["bbox"][0] if rot == 270 else item["bbox"][0])
        merged_rot: list[dict] = []
        for ln in rot_lines:
            if merged_rot:
                prev = merged_rot[-1]
                pb, lb = prev["bbox"], ln["bbox"]
                em = max(prev["size"], ln["size"])
                gap_x = (pb[0] - lb[2]) if rot == 270 else (lb[0] - pb[2])
                ph, lh_cur = pb[3] - pb[1], lb[3] - lb[1]
                ov_y = min(pb[3], lb[3]) - max(pb[1], lb[1])
                if (
                    -0.5 * em <= gap_x <= 0.85 * em
                    and abs(prev["size"] - ln["size"]) < 2.0
                    and prev.get("color") == ln.get("color")
                    and ov_y > 0.35 * min(max(1.0, ph), max(1.0, lh_cur))
                ):
                    mid_prev = (pb[1] + pb[3]) * 0.5
                    mid_cur = (lb[1] + lb[3]) * 0.5
                    if abs(mid_prev - mid_cur) <= 4.5 and abs(ph - lh_cur) >= 4.0:
                        prev["text_align"] = 1
                    prev["text"] = prev["text"].rstrip() + " " + ln["text"].lstrip()
                    pb_new = [
                        min(pb[0], lb[0]),
                        min(pb[1], lb[1]),
                        max(pb[2], lb[2]),
                        max(pb[3], lb[3]),
                    ]
                    prev["bbox"] = pb_new
                    prev["size"] = max(prev["size"], ln["size"])
                    prev["bold"] = bool(prev.get("bold") or ln.get("bold"))
                    continue
            merged_rot.append(dict(ln))
        clustered_all.extend(merged_rot)

    return clustered_all


def _horizontal_divider_segments(page) -> list[tuple[float, float, float]]:
    """Return `(y, x0, x1)` of horizontal divider lines / stroked rect borders on `page`."""
    segs: list[tuple[float, float, float]] = []
    try:
        drawings = page.get_drawings()
    except Exception:
        return segs
    for d in drawings:
        if d.get("color") is None and d.get("fill") is None:
            continue
        for item in d.get("items", ()):
            op = item[0]
            if op == "l":
                p1, p2 = item[1], item[2]
                if abs(p1.y - p2.y) <= 1.5 and abs(p2.x - p1.x) >= 24.0:
                    segs.append(((p1.y + p2.y) * 0.5, min(p1.x, p2.x), max(p1.x, p2.x)))
            elif op == "re" and d.get("color") is not None:
                r = item[1]
                if r.width >= 24.0 and r.height >= 4.0:
                    segs.append((r.y0, r.x0, r.x1))
                    segs.append((r.y1, r.x0, r.x1))
    if len(segs) < 2:
        return segs
    # Merge collinear per-column rule segments along shared table header/footer rows
    segs.sort(key=lambda t: (t[0], t[1], t[2]))
    merged: list[tuple[float, float, float]] = []
    idx = 0
    while idx < len(segs):
        y_seed = segs[idx][0]
        band: list[tuple[float, float, float]] = [segs[idx]]
        idx += 1
        while idx < len(segs) and abs(segs[idx][0] - y_seed) <= 1.0:
            band.append(segs[idx])
            idx += 1
        band.sort(key=lambda t: (t[1], t[2]))
        cy, cx0, cx1 = band[0]
        for ny, nx0, nx1 in band[1:]:
            if nx0 <= cx1 + 6.0:
                cy = (cy + ny) * 0.5
                cx1 = max(cx1, nx1)
            else:
                merged.append((cy, cx0, cx1))
                cy, cx0, cx1 = ny, nx0, nx1
        merged.append((cy, cx0, cx1))
    return merged


def _cluster_prose_lines(items: list[dict], page) -> list[dict]:
    """Join multi-line wrapped prose paragraphs, footnotes, and wrapped cell phrases.

    Strict typographic invariants prevent merging distinct table rows, list items,
    numbered lines, separate paragraphs, or bold-heading + regular-subtitle pairs:
    1. Identical font family, font flags (weight/italic), colour, and font size (±0.35pt).
    2. Tight single-line leading (`gap <= 0.40 * em + 0.5` and `dy_top <= 1.62 * em`) with no
       intervening horizontal rule or distinct table-row peer cells.
    3. Shared left margin (or hanging indent beneath a bullet / footnote / numbered marker,
       or centered/right-aligned narrow chart/header labels), never absorbing a line that
       starts a new bullet, footnote, number, or quote.
    4. Grammatical continuation signal (lowercase start, trailing continuation word /
       comma / hyphen / ampersand, or full-measure prose paragraph lines).
    """
    if len(items) < 2:
        return items

    h_rules = _horizontal_divider_segments(page)
    panels = _collect_filled_panels(page)
    ordered = sorted(items, key=lambda u: (round(u["bbox"][1], 1), round(u["bbox"][0], 1)))

    def _panel_sig(bb: list[float]) -> tuple[int, ...]:
        return tuple(
            idx_pr
            for idx_pr, pr in enumerate(panels)
            if pr.x0 - 2.0 <= bb[0]
            and bb[2] <= pr.x1 + 2.0
            and pr.y0 - 2.0 <= bb[1]
            and bb[3] <= pr.y1 + 2.0
        )

    panel_sigs = [_panel_sig(u["bbox"]) for u in ordered]

    def _row_peers(idx_t: int, target: dict) -> list[int]:
        tb = target["bbox"]
        th = max(1.0, tb[3] - tb[1])
        tsig = panel_sigs[idx_t]
        peers: list[int] = []
        for idx_p, other in enumerate(ordered):
            if idx_p == idx_t or other.get("rotate", 0):
                continue
            if panel_sigs[idx_p] != tsig:
                continue
            ob = other["bbox"]
            oh = max(1.0, ob[3] - ob[1])
            ov_y = min(tb[3], ob[3]) - max(tb[1], ob[1])
            gap_x = max(ob[0] - tb[2], tb[0] - ob[2])
            if ov_y > 0.50 * min(th, oh) and gap_x > 6.0:
                peers.append(idx_p)
        return peers

    peer_map = {idx: _row_peers(idx, u) for idx, u in enumerate(ordered)}
    has_left_marker: set[int] = set()
    for idx_t, target in enumerate(ordered):
        if target.get("rotate", 0) or target.get("vertical"):
            continue
        tb = target["bbox"]
        th = max(1.0, tb[3] - tb[1])
        tsig = panel_sigs[idx_t]
        for idx_m, m_item in enumerate(ordered):
            if idx_m == idx_t or m_item.get("rotate", 0) or panel_sigs[idx_m] != tsig:
                continue
            mt = m_item["text"].strip()
            if not (
                _LIST_MARKER.fullmatch(mt)
                or _NUMBERED_MARKER_ONLY_RE.fullmatch(mt)
                or _FOOTNOTE_LEAD_MARKER_RE.fullmatch(mt)
            ):
                continue
            mb = m_item["bbox"]
            mh = max(1.0, mb[3] - mb[1])
            ov_y = min(tb[3], mb[3]) - max(tb[1], mb[1])
            max_m_gap = max(30.0, 3.2 * max(target["size"], m_item["size"]))
            if ov_y > 0.45 * min(th, mh) and -2.0 <= tb[0] - mb[2] <= max_m_gap and mb[0] < tb[0]:
                has_left_marker.add(idx_t)
                break
    used: set[int] = set()
    out: list[dict] = []

    for i, seed in enumerate(ordered):
        if i in used:
            continue
        used.add(i)
        seed_txt = seed["text"].strip()
        if (
            seed.get("rotate", 0)
            or seed.get("vertical")
            or not seed.get("font")
            or _LIST_MARKER.fullmatch(seed_txt)
            or _NUMBERED_MARKER_ONLY_RE.fullmatch(seed_txt)
        ):
            out.append(dict(seed))
            continue

        cur = dict(seed)
        anchor_x0 = cur["bbox"][0]
        last_line_bb = list(cur["bbox"])
        last_line_txt = seed_txt
        last_peers = peer_map[i]
        starts_hanging = bool(
            re.match(
                r"^\s*(?:\([0-9ivxlcdmIVXLCDM]+\)|\[[0-9]+\]|[○●◯◦・･·▪▫■□◆◇※→>\-*•]|[0-9]{1,2}[.)]\s)",
                last_line_txt,
            )
        )
        max_line_w = last_line_bb[2] - last_line_bb[0]
        prev_dy_top: float | None = None

        while True:
            em = cur["size"]
            best_j: int | None = None
            best_align_hint: int | None = None
            for j in range(i + 1, len(ordered)):
                if j in used:
                    continue
                cand = ordered[j]
                if cand.get("rotate", 0) or cand.get("vertical") or not cand.get("font"):
                    continue
                if panel_sigs[j] != panel_sigs[i]:
                    continue
                cb = cand["bbox"]
                gap_y = cb[1] - last_line_bb[3]
                in_card_panel = bool(
                    panel_sigs[i]
                    and min(float(panels[pidx].width) for pidx in panel_sigs[i]) <= 260.0
                )
                max_gap_y = 0.72 * em if in_card_panel else (0.40 * em + 0.5)
                if gap_y > max_gap_y:
                    if cb[1] > last_line_bb[3] + 1.2 * em:
                        break
                    continue
                dy_top = cb[1] - last_line_bb[1]
                prev_clean = re.sub(
                    r"(?:\([0-9ivxlcdmIVXLCDM]+\))+\s*$", "", last_line_txt
                ).rstrip()
                prev_words = prev_clean.split()
                last_wd = (
                    re.sub(r"^[^A-Za-z]+|[^A-Za-z]+$", "", prev_words[-1]).lower()
                    if prev_words
                    else ""
                )
                ends_cont = bool(
                    prev_clean.endswith((",", ";", "-", "–", "&"))
                    or last_wd in _PROSE_CONT_END_WORDS
                )
                max_dy = (
                    1.90 * em
                    if (ends_cont or in_card_panel)
                    else 1.62 * em
                )
                if gap_y < -2.5 or dy_top < 0.70 * em or dy_top > max_dy:
                    continue
                if prev_dy_top is not None and dy_top > prev_dy_top + max(1.6, 0.22 * em):
                    continue
                if (
                    _font_style_key(cand) != _font_style_key(cur)
                    or cand.get("color") != cur.get("color")
                    or abs(cand["size"] - em) > 0.35
                ):
                    continue
                cand_txt = cand["text"].strip()
                cand_starts_block = bool(_PROSE_BLOCK_START_RE.match(cand_txt))
                if (
                    cand_starts_block
                    and cand_txt[:1] in "“\"'"
                    and (prev_clean.endswith((",", ";", ":")) or last_wd in _PROSE_CONT_END_WORDS)
                ):
                    cand_starts_block = False
                if (
                    not cand_txt
                    or j in has_left_marker
                    or _LIST_MARKER.fullmatch(cand_txt)
                    or _NUMBERED_MARKER_ONLY_RE.fullmatch(cand_txt)
                    or cand_starts_block
                ):
                    continue

                # Margin / column-axis alignment
                dx0 = cb[0] - anchor_x0
                last_w = last_line_bb[2] - last_line_bb[0]
                cand_w = cb[2] - cb[0]
                last_cx = (last_line_bb[0] + last_line_bb[2]) * 0.5
                cand_cx = (cb[0] + cb[2]) * 0.5
                left_ok = abs(dx0) <= 1.2 * em or (
                    starts_hanging and -0.5 <= dx0 <= 2.8 * em
                )
                card_center_ok = (
                    in_card_panel
                    and max(max_line_w, cand_w) <= 12.0 * em
                    and abs(cand_cx - last_cx) <= 0.25 * em
                )
                center_ok = (
                    max(max_line_w, cand_w) <= 8.5 * em
                    and abs(cand_cx - last_cx) <= 0.50 * em
                ) or card_center_ok
                right_ok = (
                    max(max_line_w, cand_w) <= 6.5 * em
                    and abs(cb[2] - last_line_bb[2]) <= 1.5
                )
                if not (left_ok or center_ok or right_ok):
                    continue

                # Horizontal overlap & no intervening divider rule
                ux0 = min(cur["bbox"][0], cb[0])
                ux1 = max(cur["bbox"][2], cb[2])
                if any(
                    last_line_bb[3] - 1.5 <= ry <= cb[1] + 1.5
                    and min(ux1, rx1) - max(ux0, rx0) > 8.0
                    for ry, rx0, rx1 in h_rules
                ):
                    continue

                starts_lower = bool(cand_txt and cand_txt[0].isascii() and cand_txt[0].islower())
                explicit_bridge = bool(
                    prev_clean.endswith(("&", "-"))
                    or last_wd in ("v", "vs", "and", "or", "of", "to", "in", "for", "with", "by", "from")
                )

                # Never merge across distinct rows of a multi-column table unless this is
                # a wide prose paragraph continuing mid-sentence or an explicit phrase bridge
                cand_peers = peer_map[j]
                wide_sentence_cont = last_w >= 13.5 * em and (starts_lower or ends_cont)
                narrow_header_bridge = (center_ok or right_ok) and explicit_bridge
                is_card_caption_cont = (
                    card_center_ok
                    and not cand_txt[0].isdigit()
                    and not prev_clean.endswith((".", ":", "%", "!", "?"))
                    and (
                        starts_lower
                        or ends_cont
                        or any(w[:1].islower() for w in cand_txt.split()[1:])
                    )
                )
                ref_x1 = max(last_line_bb[2], cb[2])
                shared_row_cell = False
                left_row_bridge = False
                if left_ok and abs(dx0) <= 0.35 * em and max(last_w, cand_w) <= 13.5 * em:
                    np_last = min(
                        (
                            p_idx
                            for p_idx in last_peers
                            if 4.0 <= ordered[p_idx]["bbox"][0] - ref_x1 <= 145.0
                        ),
                        key=lambda p_idx: ordered[p_idx]["bbox"][0],
                        default=None,
                    )
                    np_cand = min(
                        (
                            q_idx
                            for q_idx in cand_peers
                            if 4.0 <= ordered[q_idx]["bbox"][0] - ref_x1 <= 145.0
                        ),
                        key=lambda q_idx: ordered[q_idx]["bbox"][0],
                        default=None,
                    )
                    if np_last is not None and np_last == np_cand:
                        np_bb = ordered[np_last]["bbox"]
                        if (np_bb[3] - np_bb[1]) <= 1.65 * max(4.0, ordered[np_last]["size"]):
                            shared_row_cell = True
                    if shared_row_cell:
                        left_row_bridge = True
                    elif explicit_bridge:
                        near_last = {
                            p_idx
                            for p_idx in last_peers
                            if 4.0 <= ordered[p_idx]["bbox"][0] - ref_x1 <= 135.0
                        }
                        near_cand = {
                            q_idx
                            for q_idx in cand_peers
                            if 4.0 <= ordered[q_idx]["bbox"][0] - ref_x1 <= 135.0
                        }
                        left_row_bridge = not (near_last and near_cand and near_last != near_cand)
                if (
                    not wide_sentence_cont
                    and not narrow_header_bridge
                    and not left_row_bridge
                    and not is_card_caption_cont
                    and last_peers
                    and cand_peers
                    and set(last_peers) != set(cand_peers)
                ):
                    has_col_pair = False
                    for p_idx in last_peers:
                        pb = ordered[p_idx]["bbox"]
                        for q_idx in cand_peers:
                            if p_idx == q_idx:
                                continue
                            qb = ordered[q_idx]["bbox"]
                            if min(pb[2], qb[2]) - max(pb[0], qb[0]) > 0.3 * min(
                                max(1.0, pb[2] - pb[0]), max(1.0, qb[2] - qb[0])
                            ):
                                has_col_pair = True
                                break
                        if has_col_pair:
                            break
                    if has_col_pair:
                        continue

                # Grammatical wrap check
                is_wide_prose = (
                    " " in last_line_txt
                    and max(last_w, cand_w) >= 11.5 * em
                    and last_w >= 9.5 * em
                    and not prev_clean.endswith(":")
                    and (
                        starts_lower
                        or ends_cont
                        or last_w >= 0.85 * max(max_line_w, cand_w)
                    )
                    and (
                        not prev_clean.endswith((".", "?", "!"))
                        or last_w >= 0.80 * max(max_line_w, cand_w)
                    )
                )
                is_narrow_label_cont = (center_ok or right_ok) and (
                    starts_lower
                    or ends_cont
                    or cand_txt.startswith("&")
                    or cand_txt in ("FX", "%", "$m", "($m)")
                )
                if not (
                    starts_lower
                    or ends_cont
                    or is_wide_prose
                    or is_narrow_label_cont
                    or is_card_caption_cont
                    or shared_row_cell
                ):
                    continue

                best_j = j
                if (
                    center_ok
                    and abs(cand_cx - last_cx) <= 0.40 * em
                    and (
                        card_center_ok
                        or abs(dx0) > 0.35 * em
                        or abs(cand_cx - last_cx) < abs(dx0) - 0.15
                        or explicit_bridge
                    )
                ):
                    best_align_hint = 1
                elif right_ok and abs(cb[2] - last_line_bb[2]) <= 1.2 and (
                    abs(dx0) > 1.2 or explicit_bridge
                ):
                    best_align_hint = 2
                break

            if best_j is None:
                break

            cand = ordered[best_j]
            used.add(best_j)
            cb = cand["bbox"]
            prev_dy_top = cb[1] - last_line_bb[1]
            if (
                starts_hanging
                and 2.0 <= cb[0] - anchor_x0 <= 3.0 * cur["size"]
                and float(cur.get("hanging_indent", 0.0)) <= 0.0
                and _LEADING_FN_PREFIX_RE.match(cur["text"].lstrip()) is not None
            ):
                cur["hanging_indent"] = round(float(cb[0] - anchor_x0), 2)
            cur_runs_p = _item_runs(cur)
            cand_runs_p = _item_runs(cand)
            if cur["text"].rstrip().endswith("-") and cand["text"].lstrip()[:1].islower():
                cur["text"] = cur["text"].rstrip() + cand["text"].lstrip()
                if cur_runs_p:
                    cur_runs_p[-1].text = cur_runs_p[-1].text.rstrip()
                if cand_runs_p:
                    cand_runs_p[0].text = cand_runs_p[0].text.lstrip()
                cur["runs"] = cur_runs_p + cand_runs_p
            else:
                cur["text"] = cur["text"].rstrip() + " " + cand["text"].lstrip()
                if cur_runs_p:
                    cur_runs_p[-1].text = cur_runs_p[-1].text.rstrip()
                if cand_runs_p:
                    cand_runs_p[0].text = cand_runs_p[0].text.lstrip()
                cur["runs"] = (
                    cur_runs_p
                    + [StyledRun(text=" ", color=int(cur.get("color", 0) or 0))]
                    + cand_runs_p
                )
            cur["bbox"] = [
                min(cur["bbox"][0], cb[0]),
                min(cur["bbox"][1], cb[1]),
                max(cur["bbox"][2], cb[2]),
                max(cur["bbox"][3], cb[3]),
            ]
            if best_align_hint is not None and not cur.get("text_align"):
                cur["text_align"] = best_align_hint
            last_line_bb = list(cb)
            last_line_txt = cand["text"].strip()
            last_peers = peer_map[best_j]
            max_line_w = max(max_line_w, cb[2] - cb[0])

        out.append(cur)

    return out


_INTERNAL_DIAGRAM_GAP_RE = re.compile(r"\S[ \t\xa0]{3,}\S")
_CODE_SYNTAX_TOKENS = (
    "=",
    "->",
    "=>",
    "::",
    "{",
    "}",
    "| ",
    "//",
    "--",
    "();",
    "def ",
    "fn ",
    "let ",
    "type ",
    "import ",
    "module ",
    "class ",
)


def _split_internal_multi_space_chars(chars: list[dict], font_size: float) -> list[tuple[str, list[float]]]:
    """Split a PDF span's rawdict chars across internal >=3-space diagram gaps."""
    groups: list[list[dict]] = []
    cur_non_ws: list[dict] = []
    ws_run = 0
    seen_non_ws = False
    for ch_d in chars:
        c = ch_d.get("c", "")
        if not c:
            continue
        if c in (" ", "\t", "\xa0"):
            if seen_non_ws:
                ws_run += 1
        else:
            if seen_non_ws and ws_run >= 3 and cur_non_ws:
                groups.append(cur_non_ws)
                cur_non_ws = [ch_d]
            else:
                if seen_non_ws and ws_run > 0 and cur_non_ws:
                    # Preserve internal single/double spaces inside normal phrases
                    cur_non_ws.append({"c": " " * ws_run, "bbox": None})
                cur_non_ws.append(ch_d)
            seen_non_ws = True
            ws_run = 0
    if cur_non_ws:
        groups.append(cur_non_ws)
    if len(groups) < 2:
        return []

    chunks: list[tuple[str, list[float]]] = []
    min_gap_pt = 1.2 * max(4.0, float(font_size))
    for grp in groups:
        real_bbs = [d["bbox"] for d in grp if d.get("bbox") is not None]
        if not real_bbs:
            continue
        txt = "".join(d["c"] for d in grp).strip()
        if not txt:
            continue
        g_bb = [
            float(min(bb[0] for bb in real_bbs)),
            float(min(bb[1] for bb in real_bbs)),
            float(max(bb[2] for bb in real_bbs)),
            float(max(bb[3] for bb in real_bbs)),
        ]
        if chunks and (g_bb[0] - chunks[-1][1][2]) < min_gap_pt:
            prev_txt, prev_bb = chunks[-1]
            chunks[-1] = (
                f"{prev_txt} {txt}",
                [
                    min(prev_bb[0], g_bb[0]),
                    min(prev_bb[1], g_bb[1]),
                    max(prev_bb[2], g_bb[2]),
                    max(prev_bb[3], g_bb[3]),
                ],
            )
        else:
            chunks.append((txt, g_bb))
    return chunks if len(chunks) >= 2 else []


def _partition_code_and_toc_lines(horiz_spans: list[dict]) -> tuple[list[dict], list[dict]]:
    """Separate standalone monospace code lines and TOC dot-leader tokens before clustering."""
    if not horiz_spans:
        return [], []

    v_lines: list[dict] = []
    for s in sorted(horiz_spans, key=lambda it: (it["bbox"][1] + it["bbox"][3]) * 0.5):
        sx0, y0, sx1, y1 = s["bbox"]
        sh = max(0.5, y1 - y0)
        for ln in v_lines:
            ov = min(y1, ln["y1"]) - max(y0, ln["y0"])
            if ov > 0.50 * min(sh, max(0.5, ln["y1"] - ln["y0"])):
                if any(
                    min(sx1, prev["bbox"][2]) - max(sx0, prev["bbox"][0]) > 1.0
                    and min(y1, prev["bbox"][3]) - max(y0, prev["bbox"][1])
                    <= 0.25 * min(sh, max(0.5, prev["bbox"][3] - prev["bbox"][1]))
                    for prev in ln["items"]
                ):
                    continue
                ln["items"].append(s)
                ln["y0"] = min(ln["y0"], y0)
                ln["y1"] = max(ln["y1"], y1)
                break
        else:
            v_lines.append({"y0": y0, "y1": y1, "items": [s]})

    prose_spans: list[dict] = []
    skipped_items: list[dict] = []

    for ln in sorted(v_lines, key=lambda item: item["y0"]):
        ln_items = sorted(ln["items"], key=lambda it: it["bbox"][0])
        non_empty = [it for it in ln_items if it["text"].strip()]
        if not non_empty:
            continue

        # 1. Standalone programming code line (DejaVuSansMono, Menlo, Consolas, etc.)
        has_cjk = any(_CJK_CHAR_RE.search(it["text"]) for it in non_empty)
        mono_items = [
            it
            for it in non_empty
            if _is_monospace_span(it.get("font", ""), int(it.get("flags", 0)))
        ]
        all_code_compatible = (
            not has_cjk
            and bool(mono_items)
            and all(
                _is_monospace_span(it.get("font", ""), int(it.get("flags", 0)))
                or _CALLOUT_DINGBAT_RE.fullmatch(it["text"].strip()) is not None
                or _PUNCT_ONLY.fullmatch(it["text"].strip()) is not None
                for it in non_empty
            )
        )
        if all_code_compatible:
            only_generic_courier = all(
                (it.get("font") or "").split("+")[-1].strip().lower().startswith("cour")
                for it in mono_items
            )
            joined_code = " ".join(it["text"].strip() for it in non_empty)
            is_code_line = True
            if only_generic_courier:
                is_code_line = (
                    any(tok in joined_code for tok in _CODE_SYNTAX_TOKENS)
                    or len({it.get("color", 0) for it in non_empty}) >= 2
                    or len(joined_code.split()) <= 2
                )
            if is_code_line:
                base_it = dict(mono_items[0])
                base_it["bbox"] = [
                    min(it["bbox"][0] for it in non_empty),
                    min(it["bbox"][1] for it in non_empty),
                    max(it["bbox"][2] for it in non_empty),
                    max(it["bbox"][3] for it in non_empty),
                ]
                base_it["text"] = joined_code
                base_it["size"] = max(float(it["size"]) for it in non_empty)
                base_it["skipped"] = True
                base_it["dtp_role"] = "code_line"
                skipped_items.append(base_it)
                continue

        # 2. TOC dot leaders: either explicit ". . . ." span(s) or >= 3 spaced "." spans
        dot_indices: set[int] = set()
        for idx_it, it in enumerate(ln_items):
            if _TOC_DOT_LEADER_RE.fullmatch(it["text"]) is not None:
                dot_indices.add(idx_it)
        if not dot_indices:
            run_start = None
            run_len = 0
            for idx_it, it in enumerate(ln_items):
                if it["text"].strip() == ".":
                    if run_start is None:
                        run_start = idx_it
                        run_len = 1
                    else:
                        run_len += 1
                else:
                    if run_start is not None and run_len >= 3:
                        dot_indices.update(range(run_start, run_start + run_len))
                    run_start = None
                    run_len = 0
            if run_start is not None and run_len >= 3:
                dot_indices.update(range(run_start, run_start + run_len))

        if dot_indices:
            dot_spans = [ln_items[idx_d] for idx_d in sorted(dot_indices)]
            dots_x0 = min(ds["bbox"][0] for ds in dot_spans)
            dots_y0 = min(ds["bbox"][1] for ds in dot_spans)
            dots_x1 = max(ds["bbox"][2] for ds in dot_spans)
            dots_y1 = max(ds["bbox"][3] for ds in dot_spans)
            dots_item = dict(dot_spans[0])
            dots_item["bbox"] = [dots_x0, dots_y0, dots_x1, dots_y1]
            dots_item["text"] = "..."
            dots_item["skipped"] = True
            dots_item["dtp_role"] = "toc_dots"
            skipped_items.append(dots_item)

            for idx_it, it in enumerate(ln_items):
                if idx_it in dot_indices:
                    continue
                st = it["text"].strip()
                if (
                    it["bbox"][0] >= dots_x1 - 2.5
                    and _TOC_PAGE_NUM_RE.fullmatch(st) is not None
                ):
                    pnum_item = dict(it)
                    pnum_item["skipped"] = True
                    pnum_item["dtp_role"] = "toc_page_num"
                    skipped_items.append(pnum_item)
                else:
                    prose_spans.append(it)
            continue

        prose_spans.extend(ln_items)

    return prose_spans, skipped_items


def ground_pdf_page(page, page_no: int = 0) -> list[Unit]:
    """Path A. Geometry, size and colour all come from the PDF itself."""
    hidden = _hidden_span_rects(page)

    def _is_hidden(bb) -> bool:
        area = max((bb[2] - bb[0]) * (bb[3] - bb[1]), 1e-6)
        for r in hidden:
            ix = min(r[2], bb[2]) - max(r[0], bb[0])
            iy = min(r[3], bb[3]) - max(r[1], bb[1])
            if ix > 0 and iy > 0 and ix * iy >= 0.9 * area:
                return True
        return False

    horiz_spans: list[dict] = []
    rot_spans: list[dict] = []
    pre_skipped_items: list[dict] = []
    raw_blocks: list[dict] | None = None
    dict_blocks = page.get_text("dict")["blocks"]
    page_body_weight = compute_page_body_weight(dict_blocks)
    stroke_bold_boxes = detect_page_stroke_bold_bboxes(page)

    def _has_stroke_bold(bb) -> bool:
        if not stroke_bold_boxes:
            return False
        sx0, sy0, sx1, sy1 = float(bb[0]), float(bb[1]), float(bb[2]), float(bb[3])
        for tx0, ty0, tx1, ty1 in stroke_bold_boxes:
            if min(sx1, tx1) > max(sx0, tx0) and min(sy1, ty1) > max(sy0, ty0):
                return True
        return False

    for b_idx, b in enumerate(dict_blocks):
        if b.get("type") != 0:
            continue
        for l_idx, line in enumerate(b["lines"]):
            rot = _span_rotation_from_dir(line.get("dir", (1.0, 0.0)))
            for s_idx, s in enumerate(line["spans"]):
                if not s["text"].strip() or _is_hidden(s["bbox"]):
                    continue
                s_font = s.get("font", "")
                s_flags = int(s.get("flags", 0))
                s_orig = s.get("origin")
                orig_y = (
                    float(s_orig[1])
                    if isinstance(s_orig, (tuple, list)) and len(s_orig) >= 2
                    else float(s["bbox"][3])
                )
                is_bold = _is_bold_span(
                    s_font,
                    s_flags,
                    body_weight_rank=page_body_weight,
                    stroke_bold=_has_stroke_bold(s["bbox"]),
                )
                is_italic = _is_italic_span(s_font, s_flags)
                is_mono = _is_monospace_span(s_font, s_flags)
                is_serif = _is_serif_span(s_font, s_flags)
                is_medium = _fr_is_medium_span(s_font, s_flags)
                is_sup = bool(s_flags & 1)
                if _is_icon_or_pua_span(s_font, s["text"]):
                    pre_skipped_items.append(
                        {
                            "bbox": list(s["bbox"]),
                            "size": s["size"],
                            "color": s["color"],
                            "text": s["text"],
                            "font": s_font,
                            "flags": s_flags,
                            "bold": is_bold,
                            "italic": is_italic,
                            "serif": False,
                            "mono": False,
                            "rotate": rot,
                            "origin_y": orig_y,
                            "skipped": True,
                            "dtp_role": "icon",
                        }
                    )
                    continue

                if (
                    not rot
                    and not is_mono
                    and _TOC_DOT_LEADER_RE.fullmatch(s["text"]) is None
                    and _INTERNAL_DIAGRAM_GAP_RE.search(s["text"]) is not None
                ):
                    if raw_blocks is None:
                        try:
                            raw_blocks = page.get_text("rawdict")["blocks"]
                        except Exception:
                            raw_blocks = []
                    raw_chars: list[dict] = []
                    if b_idx < len(raw_blocks):
                        rb = raw_blocks[b_idx]
                        rlines = rb.get("lines", ()) if rb.get("type") == 0 else ()
                        if l_idx < len(rlines):
                            rspans = rlines[l_idx].get("spans", ())
                            if s_idx < len(rspans):
                                raw_chars = rspans[s_idx].get("chars", [])
                    split_chunks = (
                        _split_internal_multi_space_chars(raw_chars, float(s["size"]))
                        if raw_chars
                        else []
                    )
                    if split_chunks:
                        for chunk_txt, chunk_bb in split_chunks:
                            horiz_spans.append(
                                {
                                    "bbox": chunk_bb,
                                    "size": s["size"],
                                    "color": s["color"],
                                    "text": chunk_txt,
                                    "font": s_font,
                                    "flags": s_flags,
                                    "bold": is_bold,
                                    "italic": is_italic,
                                    "serif": is_serif,
                                    "mono": is_mono,
                                    "rotate": 0,
                                    "origin_y": orig_y,
                                    "runs": [
                                        StyledRun(
                                            text=chunk_txt,
                                            bold=is_bold,
                                            italic=is_italic,
                                            medium=is_medium,
                                            serif=is_serif,
                                            mono=is_mono,
                                            color=int(s["color"] or 0),
                                            superscript=is_sup,
                                            size=float(s["size"]),
                                        )
                                    ],
                                }
                            )
                        continue

                item = {
                    "bbox": list(s["bbox"]),
                    "size": s["size"],
                    "color": s["color"],
                    "text": s["text"],
                    "font": s_font,
                    "flags": s_flags,
                    "bold": is_bold,
                    "italic": is_italic,
                    "serif": is_serif,
                    "mono": is_mono,
                    "rotate": rot,
                    "origin_y": orig_y,
                    "runs": [
                        StyledRun(
                            text=s["text"],
                            bold=is_bold,
                            italic=is_italic,
                            medium=is_medium,
                            serif=is_serif,
                            mono=is_mono,
                            color=int(s["color"] or 0),
                            superscript=is_sup,
                            size=float(s["size"]),
                        )
                    ],
                }
                if rot:
                    rot_spans.append(item)
                else:
                    horiz_spans.append(item)

    prose_horiz_spans, line_skipped = _partition_code_and_toc_lines(horiz_spans)
    pre_skipped_items.extend(line_skipped)

    merged_horiz = (
        _cluster_prose_lines(
            _absorb_orphan_punctuation(
                _cluster_vertical(
                    _cluster_horizontal(prose_horiz_spans), boxes=_node_boxes(page)
                )
            ),
            page,
        )
        if prose_horiz_spans
        else []
    )
    for u in merged_horiz:
        if u.get("rotate", 0) or u.get("vertical"):
            continue
        raw_t = u["text"]
        lstripped = raw_t.lstrip(" \t\xa0")
        n_lead = len(raw_t) - len(lstripped)
        if n_lead >= 2 and lstripped:
            uw = max(0.0, u["bbox"][2] - u["bbox"][0])
            shift_x = min(0.45 * uw, n_lead * 0.27 * float(u["size"]))
            if shift_x >= 1.5:
                u["bbox"] = [
                    u["bbox"][0] + shift_x,
                    u["bbox"][1],
                    u["bbox"][2],
                    u["bbox"][3],
                ]
                u["text"] = lstripped

    merged_rot = _cluster_rotated_spans(rot_spans)
    merged = merged_horiz + pre_skipped_items + merged_rot
    _compact_fiscal_code_re = re.compile(
        r"^(?:FY|CY|HY|[12]H|Q[1-4])\s*['’]?\d{2,4}$", re.IGNORECASE
    )
    for u in merged:
        txt_u = (u.get("text") or "").strip()
        if not u.get("skipped") and (
            not any(ch.isalpha() for ch in txt_u)
            or _compact_fiscal_code_re.fullmatch(txt_u) is not None
        ):
            u["skipped"] = True
    merged.sort(key=lambda u: (round(u["bbox"][1] / 8), u["bbox"][0]))
    built_units: list[Unit] = []
    for i, u in enumerate(merged):
        u_bold = bool(u.get("bold", False))
        u_italic = bool(u.get("italic", False))
        u_serif = bool(u.get("serif", False))
        u_mono = bool(u.get("mono", False))
        u_color = int(u.get("color", 0) or 0)
        u_runs: list[StyledRun] = []
        tagged_src = ""
        palette: dict[str, int] = {}
        raw_runs = u.get("runs")
        if (
            not u.get("skipped", False)
            and not u.get("rotate", 0)
            and not u.get("vertical", False)
            and isinstance(raw_runs, list)
            and len(raw_runs) >= 2
        ):
            joined_plain = "".join(r.text for r in raw_runs).strip()
            if joined_plain == (u.get("text") or "").strip():
                non_sup_runs = [
                    rr for rr in raw_runs if not rr.superscript and rr.text.strip()
                ]
                total_non_ws = sum(
                    len(rr.text.replace("\xa0", "").replace(" ", ""))
                    for rr in non_sup_runs
                )
                if total_non_ws > 0:
                    bold_chars = sum(
                        len(rr.text.replace("\xa0", "").replace(" ", ""))
                        for rr in non_sup_runs
                        if rr.bold
                    )
                    italic_chars = sum(
                        len(rr.text.replace("\xa0", "").replace(" ", ""))
                        for rr in non_sup_runs
                        if rr.italic
                    )
                    mono_chars = sum(
                        len(rr.text.replace("\xa0", "").replace(" ", ""))
                        for rr in non_sup_runs
                        if rr.mono
                    )
                    col_weights: dict[int, int] = {}
                    non_url_runs = [
                        rr for rr in non_sup_runs if URL_TOKEN_RE.search(rr.text) is None
                    ]
                    for rr in (non_url_runs or non_sup_runs):
                        cw = len(rr.text.replace("\xa0", "").replace(" ", ""))
                        col_weights[rr.color] = col_weights.get(rr.color, 0) + cw
                    # Only promote unit base style when a clear majority (>65%) carries it;
                    # minority styled runs stay explicit inline tags (`<b>`, `<i>`, `<code>`, `<c1>`).
                    u_bold = (bold_chars / total_non_ws) > 0.65
                    u_italic = (italic_chars / total_non_ws) > 0.65
                    u_mono = (mono_chars / total_non_ws) > 0.65
                    if col_weights:
                        u_color = max(col_weights.items(), key=lambda kv: kv[1])[0]
                cand_tagged, cand_pal = encode_inline_tags(
                    raw_runs,
                    base_bold=u_bold,
                    base_italic=u_italic,
                    base_mono=u_mono,
                    base_color=u_color,
                )
                if has_inline_tags(cand_tagged):
                    u_runs = raw_runs
                    tagged_src = cand_tagged.strip()
                    palette = cand_pal
        built_units.append(
            Unit(
                id=i,
                text=u["text"],
                bbox=u["bbox"],
                size=u["size"],
                color=u_color,
                page=page_no,
                skipped=bool(u.get("skipped", False)),
                dtp_role=str(u.get("dtp_role", "")),
                vertical=u.get("vertical", False),
                rotate=int(u.get("rotate", 0)),
                text_align=int(u.get("text_align", 0)),
                dtp_bold=u_bold,
                dtp_italic=u_italic,
                dtp_serif=u_serif,
                dtp_mono=u_mono,
                src_baseline_y=float(u.get("origin_y", 0.0)),
                hanging_indent=float(u.get("hanging_indent", 0.0)),
                styled_runs=u_runs,
                accent_palette=palette,
                tagged_source=tagged_src,
            )
        )
    return built_units


# Thresholds for the model-free region classifier below. Calibrated on a
# 1440x2755 HR-portal screenshot rasterised at VISION_DPI: filled bands and
# buttons show ink fractions 0.77..0.97 inside their bbox, real text runs
# 0.03..0.43, and box outlines 0.02..0.03 at 6..8x the median region height.
_INK_THRESH = 160       # a pixel darker than this is ink (unchanged behaviour)
_FILLED_INK_MIN = 0.55  # a text run never fills more than ~half its bbox
_FILLED_H_RATIO = 1.5   # vs median region height; excludes small dense runs
_FILLED_GRAY_MAX = 190  # dominant tone must actually be a dark/coloured fill
_FRAME_INK_MAX = 0.08   # an outline box is almost entirely background
_FRAME_H_RATIO = 2.0
_GLYPH_DELTA = 45       # |gray - band tone| above this is a glyph pixel
# A sub-blob filling more than this much of its tight bbox is artwork, not a
# text run: measured inside the sample's bands, text runs fill 0.11..0.27,
# icon glyphs 0.53..0.57 and a logo plate 0.81 — 0.5 splits them with margin.
_SOLID_SUBBLOB = 0.5
# Second pass for pale placeholder text inside form fields. The main pass
# binarises at _INK_THRESH, but placeholder hints (例）12345 in an empty
# input) render at gray ~155-230: only a scatter of their pixels crosses the
# threshold, so whole glyphs vanish while a few dark fragments survive as
# bogus part-regions. A FRAME whose interior is near-white is a form field;
# its interior is re-thresholded at _PALE_MAX so the pale glyphs bind into
# components. Measured on the sample: placeholder glyph runs have median
# glyph tone 159..184 and fill 0.21..0.33 of their tight bbox; field border
# lines are near-solid rows/columns and are removed before grouping.
_PALE_MAX = 235        # pale-glyph ink: darker than paper, lighter than this
_FIELD_TONE_MIN = 245  # a FRAME interior at least this light is a form field
_FIELD_BORDER = 8      # px shaved off each field edge before the pale pass
_BORDER_RUN = 0.8      # a pale row/col filling this much of the field = border


def _dilate(m, k, axis):
    out = m.copy()
    for s in range(1, k + 1):
        if axis == 1:
            out[:, s:] |= m[:, :-s]
            out[:, :-s] |= m[:, s:]
        else:
            out[s:, :] |= m[:-s, :]
            out[:-s, :] |= m[s:, :]
    return out


def _components(mask):
    """Connected-component bboxes of a binary mask (union-find over row runs)."""
    import numpy as np  # noqa: PLC0415

    blob = _dilate(_dilate(mask, 18, 1), 3, 0)

    parent: dict = {}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    prev: list[tuple] = []
    comps: dict = {}
    for y in range(blob.shape[0]):
        edges = np.flatnonzero(np.diff(np.concatenate(([0], blob[y], [0]))))
        runs = [(int(edges[i]), int(edges[i + 1]) - 1) for i in range(0, len(edges), 2)]
        labels = []
        for x0, x1 in runs:
            key = (y, x0)
            parent[key] = key
            labels.append(key)
            for py0, py1, plab in prev:
                if x0 <= py1 and py0 <= x1:
                    union(plab, key)
        for idx, (x0, x1) in enumerate(runs):
            comps.setdefault(labels[idx], []).append((y, x0, x1))
        prev = [(runs[i][0], runs[i][1], labels[i]) for i in range(len(runs))]

    boxes: dict = {}
    for key, cells in comps.items():
        root = find(key)
        for y, x0, x1 in cells:
            b = boxes.get(root)
            boxes[root] = (
                [x0, y, x1, y]
                if b is None
                else [min(b[0], x0), min(b[1], y), max(b[2], x1), max(b[3], y)]
            )
    return list(boxes.values())


def ground_raster(gray, page_no: int = 0, scale: float = 1.0) -> list[Unit]:
    """Path B. Locate text regions in a page with no text layer.

    Morphology plus connected components — this measures where ink sits and
    never identifies a character. Reading remains the model's job.

    A classification pass then decides, per region and entirely model-free,
    whether it is a text run on a flat light background (erase + retype, the
    original behaviour) or a filled band, button or outline frame. Without it,
    a teal page-header bar became one page-wide "text region": the erase step
    painted the white sampled outside the bar straight across it, and its
    caption was typeset at 0.8x the bar height. Signals, all measured from the
    grayscale raster alone:

      ink fraction   fraction of bbox pixels darker than the ink threshold —
                     a filled bar is nearly solid, a text run never is
      height ratio   bbox height vs the median region height on the page
      dominant tone  the region's median gray — a fill is dark, paper is not

    FILLED regions are re-grounded: the glyphs are the pixels that differ from
    the band's median tone, the same morphology finds tight runs inside, solid
    sub-blobs (logo plates, icons) are dropped, and each run becomes a unit
    flagged ``on_band`` with its text colour measured (light-on-dark -> white).
    FRAME regions (an outline whose bbox is almost empty — a drop zone, a big
    input box) are artwork: dropped entirely; any text inside them was already
    found as its own component. Everything else behaves exactly as before.

    Near-white FRAMEs get one more look: a form field's placeholder hint
    (例）12345) renders at gray >= _INK_THRESH, so the main pass sees only a
    scatter of its darkest pixels — six 例） glyphs survived every run. Each
    such field's interior is re-thresholded at _PALE_MAX, border lines are
    removed as near-solid pale rows/columns, and the resulting runs replace
    whatever fragments the first pass caught inside the field.
    """
    import numpy as np  # noqa: PLC0415

    ink = (gray < _INK_THRESH).astype(np.uint8)
    h = gray.shape[0]

    raw = [
        b
        for b in _components(ink)
        if (b[2] - b[0]) > 25
        and 8 < (b[3] - b[1]) < 0.25 * h
        and (b[2] - b[0]) * (b[3] - b[1]) > 400
    ]
    if not raw:
        return []

    med_h = float(np.median([b[3] - b[1] for b in raw])) or 1.0

    final: list[tuple[list, bool, int]] = []  # (bbox, on_band, color)
    fields: list[list] = []  # near-white FRAMEs: form inputs, re-swept below
    for b in raw:
        x0, y0, x1, y1 = b
        sub = gray[y0 : y1 + 1, x0 : x1 + 1]
        bh = y1 - y0
        ink_frac = float((sub < _INK_THRESH).mean())
        band_tone = float(np.median(sub))

        if (
            ink_frac >= _FILLED_INK_MIN
            and bh >= _FILLED_H_RATIO * med_h
            and band_tone < _FILLED_GRAY_MAX
        ):
            # A filled band or button. Its text is whatever differs from the
            # band tone; find tight runs and keep the fill everywhere else.
            glyph = (np.abs(sub.astype(np.int16) - band_tone) > _GLYPH_DELTA).astype(
                np.uint8
            )
            for s in _components(glyph):
                sx0, sy0, sx1, sy1 = s
                sw, sh = sx1 - sx0, sy1 - sy0
                if not (sw > 25 and 8 < sh < 0.9 * bh and sw * sh > 400):
                    continue
                gsub = glyph[sy0 : sy1 + 1, sx0 : sx1 + 1]
                if float(gsub.mean()) > _SOLID_SUBBLOB:
                    continue  # solid block: a logo plate or artwork, not text
                gpx = sub[sy0 : sy1 + 1, sx0 : sx1 + 1][gsub.astype(bool)]
                light = float(gpx.mean()) > band_tone
                final.append(
                    (
                        [x0 + sx0, y0 + sy0, x0 + sx1, y0 + sy1],
                        True,
                        0xFFFFFF if light else 0x000000,
                    )
                )
            continue

        if ink_frac < _FRAME_INK_MAX and bh > _FRAME_H_RATIO * med_h:
            # An outline/frame whose bbox is almost empty: artwork. Text inside
            # it (a drop-zone caption, say) was already found as its own
            # component, so dropping the frame drops no words. A near-white
            # frame, though, is a form field: its placeholder hint may render
            # too pale for _INK_THRESH, so it is remembered for the pale sweep.
            if band_tone >= _FIELD_TONE_MIN:
                fields.append(b)
            continue

        final.append((b, False, 0))

    # Pale sweep. Re-threshold each form field's interior at _PALE_MAX so
    # sub-threshold placeholder glyphs (gray >= _INK_THRESH on white) become
    # components. Field border lines are near-solid pale rows/columns — zeroed
    # before grouping. First-pass regions inside a field are fragments of the
    # same pale text (the scatter of pixels that did cross _INK_THRESH); the
    # re-ground finds the full runs, so those fragments are dropped first.
    for f in fields:
        fx0, fy0 = f[0] + _FIELD_BORDER, f[1] + _FIELD_BORDER
        fx1, fy1 = f[2] - _FIELD_BORDER, f[3] - _FIELD_BORDER
        if fx1 - fx0 < 26 or fy1 - fy0 < 9:
            continue
        final = [
            t
            for t in final
            if not (
                f[0] <= (t[0][0] + t[0][2]) / 2 <= f[2]
                and f[1] <= (t[0][1] + t[0][3]) / 2 <= f[3]
            )
        ]
        fsub = gray[fy0 : fy1 + 1, fx0 : fx1 + 1]
        pale = (fsub < _PALE_MAX).astype(np.uint8)
        fh, fw = pale.shape
        pale[:, pale.sum(axis=0) > _BORDER_RUN * fh] = 0
        pale[pale.sum(axis=1) > _BORDER_RUN * fw, :] = 0
        for s in _components(pale):
            sx0, sy0, sx1, sy1 = s
            sw, sh = sx1 - sx0, sy1 - sy0
            if not (sw > 25 and 8 < sh < 0.25 * h and sw * sh > 400):
                continue
            psub = pale[sy0 : sy1 + 1, sx0 : sx1 + 1]
            if float(psub.mean()) > _SOLID_SUBBLOB:
                continue  # a solid pale block is a fill, not glyphs
            gpx = fsub[sy0 : sy1 + 1, sx0 : sx1 + 1][psub.astype(bool)]
            tone = int(np.median(gpx))
            # Retype in the placeholder's own gray, not in black: the hint
            # text is deliberately faint and must stay so.
            final.append(
                (
                    [fx0 + sx0, fy0 + sy0, fx0 + sx1, fy0 + sy1],
                    False,
                    tone << 16 | tone << 8 | tone,
                )
            )

    final.sort(key=lambda t: (t[0][1] // 10, t[0][0]))
    units = []
    for i, (b, on_band, color) in enumerate(final):
        units.append(
            Unit(
                id=i,
                text="",
                bbox=[v * scale for v in b],
                size=(b[3] - b[1]) * scale * 0.8,
                color=color,
                page=page_no,
                on_band=on_band,
            )
        )
    return units


# ── Stage 2/3: read and validate ─────────────────────────────────────────────

_SYSTEM = """Translate each text unit from this document page into {target}.
Return one entry per given id. Never invent ids.
Use the page image for context — many units are diagram labels.
Keep unchanged: numbers, URLs, product names, author names, programming code syntax, type/function/variable identifiers, and any unit
that is already not {source}.
Preserve currency symbols verbatim: never turn bare '$' into 'USD' unless the source writes 'US$' or 'USD'; localize CJK currency counters (e.g. 円/万円/元/원) into {target} currency words.
Translations must be CONCISE — each is redrawn into the original box.
Reply with JSON only: {{"items":[{{"id":0,"target":"..."}}]}}"""


_SALVAGE_ITEM_RE = re.compile(
    r'\{\s*"id"\s*:\s*"?(\d+)"?'
    r'(?:\s*,\s*"source"\s*:\s*"(?:\\.|[^"\\])*")?'
    r'\s*,\s*"target"\s*:\s*"((?:\\.|[^"\\])*)"\s*\}'
)


def parse_translations(raw: str) -> dict[int, str]:
    """Recover {id: text} from whatever the model actually returned.

    Never trust the envelope. Ollama's `format` option is honoured by local
    models but ignored by the :cloud ones, which have returned prose — and even
    when returning JSON, keys such as "8 the-end)". When a dense page truncates
    the JSON stream mid-item, salvage all completed ``{"id":N,"target":"..."}``
    entries rather than discarding the entire batch.
    """
    text = raw.strip()
    if "```" in text:
        text = max(text.split("```"), key=len)
        text = text[4:] if text.startswith("json") else text

    i, j = text.find("{"), text.rfind("}")
    if i >= 0 and j > i:
        try:
            obj = json.loads(text[i : j + 1])
            if isinstance(obj, dict):
                items = obj.get("items")
                if isinstance(items, list):
                    out = {}
                    for e in items:
                        if not isinstance(e, dict):
                            continue
                        m = re.match(r"\s*(\d+)", str(e.get("id", "")))
                        if m and isinstance(e.get("target"), str):
                            out[int(m.group(1))] = e["target"]
                    if out:
                        return out
                out = {}
                for k, v in obj.items():
                    m = re.match(r"\s*(\d+)", str(k))
                    if m and isinstance(v, str):
                        out[int(m.group(1))] = v
                if out:
                    return out
        except (json.JSONDecodeError, TypeError, ValueError):
            pass

    salvaged: dict[int, str] = {
        int(m.group(1)): m.group(2).strip()
        for m in re.finditer(r'\[(\d+)\]\s*[:=\-]?\s*"?([^"\n]+)"?', raw)
    }
    for m in _SALVAGE_ITEM_RE.finditer(text):
        uid = int(m.group(1))
        raw_val = m.group(2)
        try:
            salvaged[uid] = json.loads(f'"{raw_val}"')
        except json.JSONDecodeError:
            salvaged[uid] = raw_val
    return salvaged


def _language_names(source_lang: str, target_lang: str) -> tuple[str, str]:
    """Resolve full English language names for vision system prompts."""
    from infitrans.languages import get_language  # noqa: PLC0415

    src_spec = (
        get_language(source_lang)
        if source_lang and source_lang != "auto"
        else None
    )
    tgt_spec = get_language(target_lang)
    src_name = (
        src_spec.name
        if src_spec
        else (
            "the source language"
            if source_lang == "auto"
            else (source_lang or "the source language")
        )
    )
    tgt_name = tgt_spec.name if tgt_spec else (target_lang or "Vietnamese")
    return src_name, tgt_name


_CJK_ORNAMENTAL_BRACKET_MAP = str.maketrans(
    {
        "\u300c": "\u201c",  # 「 -> “
        "\u300d": "\u201d",  # 」 -> ”
        "\u300e": "\u2018",  # 『 -> ‘
        "\u300f": "\u2019",  # 』 -> ’
        "\u300a": "\u201c",  # 《 -> “
        "\u300b": "\u201d",  # 》 -> ”
        "\u3008": "\u2018",  # 〈 -> ‘
        "\u3009": "\u2019",  # 〉 -> ’
        "\u3010": "[",       # 【 -> [
        "\u3011": "]",       # 】 -> ]
        "\u3014": "[",       # 〔 -> [
        "\u3015": "]",       # 〕 -> ]
        "\u3016": "[",       # 〖 -> [
        "\u3017": "]",       # 〗 -> ]
        "\u3018": "[",       # 〘 -> [
        "\u3019": "]",       # 〙 -> ]
        "\u301a": "[",       # 〚 -> [
        "\u301b": "]",       # 〛 -> ]
        "\uff62": "\u201c",  # ｢ -> “
        "\uff63": "\u201d",  # ｣ -> ”
    }
)
_CJK_ORNAMENTAL_BRACKET_CHARS = frozenset(
    "\u300c\u300d\u300e\u300f\u300a\u300b\u3008\u3009"
    "\u3010\u3011\u3014\u3015\u3016\u3017\u3018\u3019\u301a\u301b\uff62\uff63"
)


def _is_non_cjk_target(target_lang: str) -> bool:
    """Return True when `target_lang` names a non-CJK target language."""
    clean = (target_lang or "").strip().lower()
    if not clean or clean == "auto":
        return False
    base = clean.replace("_", "-").split("-")[0]
    return base not in {"ja", "jp", "jpn", "zh", "zho", "ko", "kor", "yue"}


def _looks_like_cjk_text(text: str) -> bool:
    """Return True when `text` contains CJK ideographs, Japanese Kana, or Hangul."""
    for ch in text:
        cp = ord(ch)
        if (
            0x3040 <= cp <= 0x30FF
            or 0x3400 <= cp <= 0x9FFF
            or 0xAC00 <= cp <= 0xD7AF
            or 0xF900 <= cp <= 0xFAFF
        ):
            return True
    return False


def _normalize_cjk_ornamental_brackets(
    text: str,
    target_lang: str = "",
    glossary: list | None = None,
) -> str:
    """Normalize CJK ornamental brackets (`《…》`, `「…」`, `【…】`, etc.) for non-CJK targets."""
    if (
        not text
        or not _is_non_cjk_target(target_lang)
        or not any(ch in text for ch in _CJK_ORNAMENTAL_BRACKET_CHARS)
    ):
        return text
    out = text
    protected: list[tuple[str, str]] = []
    if glossary:
        from infitrans.engine.glossary import normalize_glossary_entries  # noqa: PLC0415

        seen_tgts: set[str] = set()
        candidates: list[str] = []
        for entry in normalize_glossary_entries(glossary):
            if entry.get("origin") != "user":
                continue
            tgt = (entry.get("target") or "").strip()
            if (
                tgt
                and tgt not in seen_tgts
                and any(ch in tgt for ch in _CJK_ORNAMENTAL_BRACKET_CHARS)
            ):
                seen_tgts.add(tgt)
                candidates.append(tgt)
        candidates.sort(key=len, reverse=True)
        tag = "\x00GLOSS_BRK"
        while tag in out:
            tag += "_"
        for idx, tgt in enumerate(candidates):
            if tgt in out:
                tok = f"{tag}_{idx}\x00"
                out = out.replace(tgt, tok)
                protected.append((tok, tgt))
    out = out.translate(_CJK_ORNAMENTAL_BRACKET_MAP)
    for tok, tgt in reversed(protected):
        out = out.replace(tok, tgt)
    return out


_COMPACT_CURR_MAG_RE = re.compile(
    r"(?<![A-Za-z0-9])([$€£])(\d[\d,]*(?:\.\d+)?)(m|bn|k|M|B|K)\b"
)
_ISO_DATE_EXACT_RE = re.compile(
    r"\b(19\d{2}|20\d{2})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])\b"
)


def _restore_pdf_exact_entities(source_text: str, translated_text: str) -> str:
    """Deterministically preserve compact currency magnitude tokens (`$4,820.00m`) and ISO dates (`2025-11-30`)."""
    src = source_text or ""
    out = translated_text or ""
    if not src or not out:
        return out

    # 1. Compact currency magnitude tokens (e.g. `$4,820.00m` rewritten to `$4,820.00 triệu` or `$4,820.00triệu`)
    for m in _COMPACT_CURR_MAG_RE.finditer(src):
        full_tok = m.group(0)
        if full_tok in out:
            continue
        sym, num_raw, suf = m.group(1), m.group(2), m.group(3)
        num_esc = re.escape(num_raw)
        num_alt = re.escape(num_raw.replace(",", "."))
        num_pat = f"(?:{num_esc}|{num_alt})" if num_alt != num_esc else num_esc
        suf_low = suf.lower()
        word_alt = (
            r"(?:triệu|tr|million|M|m)"
            if suf_low == "m"
            else (r"(?:tỷ|tỉ|billion|bn|B)" if suf_low in ("bn", "b") else r"(?:nghìn|ngàn|thousand|k|K)")
        )
        sym_esc = re.escape(sym)
        # Match `<sym><num> <word>`, `<num> <word> <sym>`, `<num> <word> USD`, or `US$<num> <word>`
        drift_pat = re.compile(
            rf"(?:(?:US)?{sym_esc}\s*{num_pat}\s*{word_alt}(?:\s*(?:USD|US\$))?|"
            rf"{num_pat}\s*{word_alt}\s*(?:{sym_esc}|USD|US\$))",
            re.IGNORECASE,
        )
        out = drift_pat.sub(full_tok, out, count=1)

    # 2. Exact ISO YYYY-MM-DD dates rewritten to DD-MM-YYYY / DD/MM/YYYY / `ngày DD tháng MM năm YYYY`
    for m in _ISO_DATE_EXACT_RE.finditer(src):
        iso_tok = m.group(0)
        if iso_tok in out:
            continue
        yyyy, mm, dd = m.group(1), m.group(2), m.group(3)
        mm_i = str(int(mm))
        dd_i = str(int(dd))
        alt_pats = [
            re.compile(rf"\b0?{dd_i}[-/.]0?{mm_i}[-/.]{yyyy}\b"),
            re.compile(rf"\b{yyyy}[-/.]0?{mm_i}[-/.]0?{dd_i}\b"),
            re.compile(
                rf"(?:ngày\s+)?0?{dd_i}\s+tháng\s+0?{mm_i}\s+năm\s+{yyyy}\b",
                re.IGNORECASE,
            ),
        ]
        for pat in alt_pats:
            if pat.search(out):
                out = pat.sub(iso_tok, out, count=1)
                break

    return out


def apply_translations(
    units: list[Unit],
    tmap: dict[int, str],
    glossary: list[dict] | None = None,
    target_lang: str | None = None,
) -> list[int]:
    """Bind translations to units, rejecting anything unsound.

    Returns the ids the model did not translate at all. Those keep their source
    text, so an omission degrades to untranslated rather than to a blank box.

    An unknown id is discarded rather than placed — otherwise a hallucinated id
    overwrites an unrelated box.

    There is deliberately no character-ratio check. An earlier version treated
    any translation more than 3x the source length as suspect and queued it for
    a second model call. Measured on the sample corpus that flagged nine units
    across two pages, every one of them correct: 構成案 → "Đề xuất cấu hình" is
    5.3x by character count because kanji are dense and Vietnamese is not. The
    ratio measured the language pair, not a defect — and it drove a wasted
    request per page while marking clean pages for review. Whether text actually
    fits is measured for real by typeset_page, which shrinks to fit and reports
    what hit the floor.
    """
    valid = {u.id for u in units}
    unknown = [k for k in tmap if k not in valid]
    if unknown:
        logger.warning("Discarding %d unknown unit id(s): %s", len(unknown), unknown[:8])

    from infitrans.engine.glossary import collapse_bilingual_stutter  # noqa: PLC0415

    missing: list[int] = []
    for u in units:
        if u.skipped:
            u.translated = u.text
            continue
        t = tmap.get(u.id)
        if not t or not t.strip():
            u.translated = u.text
            missing.append(u.id)
            continue
        raw_t = t.strip()
        if "\n" not in (u.text or "") and "\r" not in (u.text or ""):
            raw_t = re.sub(r"\s*[\r\n\u2028\u2029]+\s*", " ", raw_t).strip()
        else:
            raw_t = raw_t.replace("\r\n", "\n").replace("\r", "\n")
        raw_t = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+", "", raw_t)
        cleaned = collapse_bilingual_stutter(
            u.text or u.source_read, raw_t, glossary=glossary
        )
        cleaned = _restore_pdf_exact_entities(u.text or u.source_read, cleaned)
        eff_target_lang = (
            ("" if _looks_like_cjk_text(cleaned) else "vi")
            if target_lang is None
            else target_lang
        )
        u.translated = _normalize_cjk_ornamental_brackets(
            cleaned, eff_target_lang, glossary=glossary
        )
        if getattr(u, "tagged_source", "") and u.translated:
            u.translated = repair_inline_tags(
                u.translated,
                source_tagged=u.tagged_source,
                palette=getattr(u, "accent_palette", None) or None,
            )
        elif u.translated and "<" in u.translated:
            # Unconditionally strip stray internal/HTML tags (`</>`, `</ >`, `</</i>>`,
            # `<b>`, `<i>`, `<code>`, `<sup>`, `<sub>`, `<c1..4>`, `<span>`) on plain units
            # while preserving legitimate `<` math/generic text like `x < 5` or `List<Order>`.
            u.translated = strip_inline_tags(u.translated)
        m_lead_fn = _LEADING_FN_PREFIX_RE.match((u.text or "").lstrip())
        if (
            m_lead_fn
            and u.translated
            and not u.translated.lstrip().startswith(m_lead_fn.group(1))
        ):
            u.translated = f"{m_lead_fn.group(1)} {u.translated.lstrip()}"
        # Strip VLM-hallucinated trailing running-header page numbers (e.g. " • 69")
        # when the adjacent page-number unit was already kept unchanged on page.
        if (
            u.translated
            and not re.search(r"[•·|]\s*\d+\s*$", (u.text or "").strip())
            and re.search(r"\s+[•·|]\s*\d+\s*$", u.translated)
        ):
            u.translated = re.sub(r"\s+[•·|]\s*\d+\s*$", "", u.translated).rstrip()

    # Propagate exact-match translations across identical source tokens on the same page
    # so multi-batch dense tables never leave one cell untranslated (e.g. "large" vs "lớn").
    page_tm: dict[str, str] = {}
    for u in units:
        if u.skipped:
            continue
        src_clean = (u.text or "").strip()
        tgt_clean = (u.translated or "").strip()
        if (
            2 <= len(src_clean) <= 90
            and tgt_clean
            and tgt_clean.lower() != src_clean.lower()
            and any(ch.isalpha() for ch in src_clean)
        ):
            page_tm.setdefault(src_clean, tgt_clean)
    if page_tm:
        missing_set = set(missing)
        for u in units:
            if u.skipped:
                continue
            src_clean = (u.text or "").strip()
            cand_tgt = page_tm.get(src_clean)
            if not cand_tgt:
                continue
            cur_tgt = (u.translated or "").strip()
            if u.id in missing_set or cur_tgt.lower() == src_clean.lower():
                u.translated = cand_tgt
                missing_set.discard(u.id)
        missing = [uid for uid in missing if uid in missing_set]
    return missing


def _chunk_units_for_vision(
    units: list[Unit],
    max_units: int = 28,
    max_chars: int = 2200,
) -> list[list[Unit]]:
    """Partition dense page units into context-safe batches while keeping normal pages atomic."""
    if len(units) <= max_units and sum(len(u.text or "") for u in units) <= max_chars:
        return [units]
    batches: list[list[Unit]] = []
    cur: list[Unit] = []
    cur_chars = 0
    for u in units:
        ulen = len(u.text or "")
        if cur and (len(cur) >= max_units or cur_chars + ulen > max_chars):
            batches.append(cur)
            cur = [u]
            cur_chars = ulen
        else:
            cur.append(u)
            cur_chars += ulen
    if cur:
        batches.append(cur)
    return batches


_VISION_CACHE_SINGLETON: object | None = None
_VISION_CACHE_UNAVAILABLE = object()


def _get_vision_cache(client):
    """Return initialized SQLite TranslationCache for real LLM clients, else None."""
    global _VISION_CACHE_SINGLETON  # noqa: PLW0603
    if not getattr(settings, "CACHE_ENABLED", True):
        return None
    mod_name = getattr(client, "__module__", "") or ""
    if not mod_name.startswith(("infitrans.", "app.")):
        return None
    if _VISION_CACHE_SINGLETON is _VISION_CACHE_UNAVAILABLE:
        return None
    if _VISION_CACHE_SINGLETON is None:
        try:
            from infitrans.cache import TranslationCache  # noqa: PLC0415

            cache_inst = TranslationCache()
            cache_inst.init_db()
            _VISION_CACHE_SINGLETON = cache_inst
        except Exception:
            _VISION_CACHE_SINGLETON = _VISION_CACHE_UNAVAILABLE
            return None
    return _VISION_CACHE_SINGLETON


_GEN_SIG_CACHE: dict[type, tuple[bool, frozenset[str]]] = {}


async def _generate_with_profile(
    client,
    *,
    model: str,
    prompt: str,
    system: str,
    images: list[str] | None,
    num_ctx: int,
    unit_count: int = 1,
    total_src_chars: int = 200,
    is_vision: bool = False,
) -> str:
    """Invoke `client.generate()` with ModelProfile deterministic decoding & safe stub compat."""
    from infitrans.llm.model_profile import (  # noqa: PLC0415
        estimate_num_predict,
        resolve_model_profile,
    )

    profile = resolve_model_profile(model, is_vision=is_vision)
    num_predict = estimate_num_predict(unit_count, total_src_chars, tier=profile.tier)
    full_kwargs: dict = {
        "model": model,
        "prompt": prompt,
        "system": system,
        "images": images,
        "temperature": profile.temperature,
        "top_k": profile.top_k,
        "top_p": profile.top_p,
        "repeat_penalty": profile.repeat_penalty,
        "num_ctx": num_ctx,
        "num_predict": num_predict,
        "think": profile.think,
        "fmt": profile.json_format,
    }

    gen_fn = getattr(client, "generate")
    cls_key = type(client)
    sig_info = _GEN_SIG_CACHE.get(cls_key)
    if sig_info is None:
        try:
            sig = inspect.signature(gen_fn)
            has_var_kw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
            sig_info = (has_var_kw, frozenset(sig.parameters.keys()))
        except (TypeError, ValueError):
            sig_info = (True, frozenset())
        _GEN_SIG_CACHE[cls_key] = sig_info

    has_var_kw, accepted = sig_info
    if has_var_kw:
        call_kw = full_kwargs
    else:
        call_kw = {k: v for k, v in full_kwargs.items() if k in accepted}

    try:
        return await gen_fn(**call_kw)
    except TypeError:
        minimal = {
            k: full_kwargs[k]
            for k in ("model", "prompt", "system", "images", "temperature", "num_ctx", "think")
            if has_var_kw or k in accepted
        }
        return await gen_fn(**minimal)


def _infer_unit_prompt_role(u: Unit) -> str:
    role = (getattr(u, "dtp_role", "") or "").strip().lower()
    if role:
        return role
    w = max(0.0, float(u.bbox[2]) - float(u.bbox[0])) if len(u.bbox) >= 4 else 0.0
    h = max(0.0, float(u.bbox[3]) - float(u.bbox[1])) if len(u.bbox) >= 4 else 0.0
    if u.size >= 15.0:
        return "title"
    if u.size >= 11.5 and (getattr(u, "dtp_bold", False) or h <= 2.4 * max(1.0, u.size)):
        return "heading"
    if w >= 140.0 and (h > 1.7 * max(1.0, u.size) or len(u.text or "") >= 55):
        return "body"
    return "label"


def _ralph_find_repair_units(
    units: list[Unit],
    *,
    source_lang: str,
    target_lang: str,
    glossary: list[dict] | None = None,
) -> list[tuple[Unit, str]]:
    """Deterministic post-batch RALPH audit for residue, dropped entities, glossary, and inline tags."""
    from infitrans.engine.pdf_rich_spans import validate_inline_tags  # noqa: PLC0415
    from infitrans.engine.pdf_typeset_layout import extract_critical_entities  # noqa: PLC0415
    from infitrans.engine.verify import (  # noqa: PLC0415
        _EN_UNTRANSLATED_HEADINGS_RE,
        _LATIN_MONTHS_BY_LANG,
        _LATIN_SOURCE_LANGS,
        _count_source_residue,
    )
    from infitrans.utils.language_detect import (  # noqa: PLC0415
        _VI_EXCLUSIVE_RE,
        _fasttext_detect,
    )

    src_base = (source_lang or "").strip().lower().split("-")[0]
    tgt_base = (target_lang or "").strip().lower().split("-")[0]
    month_pat = _LATIN_MONTHS_BY_LANG.get(src_base)

    flagged: list[tuple[Unit, str]] = []
    for u in units:
        if getattr(u, "skipped", False):
            continue
        src = (u.text or "").strip()
        if not src or not any(ch.isalpha() for ch in src):
            continue
        raw_tgt = (u.translated or "").strip()
        plain_tgt = strip_inline_tags(raw_tgt).strip()
        if not plain_tgt:
            flagged.append((u, "empty translation"))
            continue

        # 1. Source-script residue (CJK / Cyrillic / Arabic / Thai / Devanagari)
        res_cnt, has_prof = _count_source_residue(plain_tgt, source_lang, target_lang)
        if has_prof and res_cnt > 0:
            ratio = res_cnt / max(1, len(plain_tgt))
            if ratio >= 0.15 or res_cnt >= 4:
                flagged.append((u, f"source-script residue ({res_cnt} chars)"))
                continue

        # 2. Cross-Latin untranslated prose / month / heading / mixed-clause residue
        if src_base in _LATIN_SOURCE_LANGS and tgt_base and src_base != tgt_base:
            words = re.findall(r"[A-Za-z\u00C0-\u024F\u1E00-\u1EFF]+", plain_tgt)
            if (
                len(words) >= 3
                and plain_tgt.lower() == src.lower()
                and URL_TOKEN_RE.fullmatch(src) is None
            ):
                flagged.append((u, "verbatim untranslated Latin unit"))
                continue
            if month_pat is not None and month_pat.search(plain_tgt):
                flagged.append((u, "untranslated date/month name"))
                continue
            if src_base == "en" and _EN_UNTRANSLATED_HEADINGS_RE.search(plain_tgt):
                flagged.append((u, "untranslated English heading"))
                continue
            has_vi_diac = bool(tgt_base == "vi" and _VI_EXCLUSIVE_RE.search(plain_tgt))
            if len(words) >= 6 and not has_vi_diac:
                det_l, det_c = _fasttext_detect(plain_tgt)
                if det_l and det_l.split("-")[0] == src_base and det_c >= 0.78:
                    flagged.append((u, f"untranslated {src_base} prose"))
                    continue
            elif has_vi_diac and src_base == "en":
                _en_fn = frozenset(
                    {
                        "the", "of", "on", "in", "to", "for", "with", "and", "from", "by", "at",
                        "is", "are", "was", "were", "be", "this", "that", "these", "those",
                        "which", "when", "where", "how", "why", "what", "who", "page", "chapter",
                        "section", "see", "must", "can", "will", "should", "have", "has", "not",
                        "but", "or", "if", "into", "over", "under", "between", "about", "each",
                        "every", "way",
                    }
                )
                _vi_ascii_lead = frozenset({"xem", "trang", "cho", "trong", "hay", "nhu", "voi", "cua"})
                mixed_en_hit = ""
                for m_cl in re.finditer(
                    r"(?<![A-Za-z\u00C0-\u024F\u1E00-\u1EFF])"
                    r"[A-Za-z]+(?:[\s,:\-']+[A-Za-z0-9]+){3,}"
                    r"(?![A-Za-z\u00C0-\u024F\u1E00-\u1EFF])",
                    plain_tgt,
                ):
                    cl_txt = m_cl.group(0).strip()
                    parts_c = cl_txt.split()
                    while len(parts_c) >= 5 and parts_c[0].lower() in _vi_ascii_lead:
                        parts_c = parts_c[1:]
                    cl_txt = " ".join(parts_c)
                    cl_w = re.findall(r"[A-Za-z]+", cl_txt)
                    n_en_fn = sum(1 for w in cl_w if w in _en_fn)
                    if len(cl_w) >= 4 and n_en_fn >= 1:
                        det_l, det_c = _fasttext_detect(cl_txt)
                        min_c = 0.52 if n_en_fn >= 2 else 0.65
                        if det_l and det_l.split("-")[0] == "en" and det_c >= min_c:
                            mixed_en_hit = cl_txt[:32]
                            break
                if mixed_en_hit:
                    flagged.append((u, f"untranslated English clause '{mixed_en_hit}'"))
                    continue

        # 3. Critical numbers / currencies / magnitude suffixes / ISO dates / URLs preserved
        src_ents = extract_critical_entities(src)
        if src_ents:
            tgt_ents = extract_critical_entities(plain_tgt)
            tgt_compact = re.sub(r"[\s,]+", "", plain_tgt.lower())
            missing_ents = [e for e in src_ents if e not in tgt_ents and e not in tgt_compact]
            if missing_ents:
                flagged.append((u, f"missing entities: {', '.join(sorted(missing_ents)[:3])}"))
                continue
        missing_exact: list[str] = []
        for m_cm in _COMPACT_CURR_MAG_RE.finditer(src):
            if m_cm.group(0) not in plain_tgt:
                missing_exact.append(m_cm.group(0))
        for m_iso in _ISO_DATE_EXACT_RE.finditer(src):
            if m_iso.group(0) not in plain_tgt:
                missing_exact.append(m_iso.group(0))
        if missing_exact:
            flagged.append((u, f"mutated currency/ISO date: {', '.join(missing_exact[:3])}"))
            continue

        # 4. Glossary adherence check (for active user/auto terms present in source)
        if glossary:
            src_low = src.lower()
            tgt_low = plain_tgt.lower()
            miss_g = None
            for g in glossary:
                gs = str(g.get("source") or "").strip()
                gt = str(g.get("target") or "").strip()
                if gs and gt and len(gs) >= 2 and gs.lower() in src_low and gt.lower() not in tgt_low:
                    miss_g = f"{gs}->{gt}"
                    break
            if miss_g:
                flagged.append((u, f"missing glossary term ({miss_g})"))
                continue

        # 5. Inline style tag integrity
        if getattr(u, "tagged_source", "") and not validate_inline_tags(raw_tgt):
            flagged.append((u, "malformed inline style tags"))

    return flagged


def _compact_system_extra_rules(extra_rules: str) -> str:
    """Keep system prompt ultra-lean for compact/structured unit calls.

    Drops verbose multi-section DTP/HTML visual skill prompts (which `build_compact_unit_prompt`
    already replaces with lean role-grouped rules) while preserving short targeted retry or
    RALPH repair directives.
    """
    raw = (extra_rules or "").strip()
    if not raw:
        return ""
    is_verbose_skill = (
        len(raw) > 500
        or "## LOCALIZATION & VISUAL FIT" in raw
        or "DESIGNER VISION" in raw.upper()
        or "\n# " in raw
        or "\n## " in raw
    )
    if not is_verbose_skill:
        return raw
    # Preserve only short targeted retry/RALPH repair paragraphs appended to extra_rules.
    kept: list[str] = []
    for para in re.split(r"\n{2,}", raw):
        p = para.strip()
        if not p or len(p) > 420 or p.startswith("#"):
            continue
        if p.startswith(
            (
                "These were skipped",
                "Translate every remaining",
                "Fix these specific defects",
            )
        ):
            kept.append(p)
    return "\n\n".join(kept)


async def read_units(
    client,
    model: str,
    units: list[Unit],
    page_png: bytes | None,
    source_lang: str,
    target_lang: str,
    extra_rules: str = "",
    max_units: int = 28,
    max_chars: int = 2200,
    *,
    domain: str = "general",
    glossary_block: str = "",
    doc_brief: str = "",
    use_compact_prompt: bool = True,
) -> dict[int, str]:
    """Structured translation for Path A units with ModelProfile & compact role-grouped prompts."""
    active_units = [u for u in units if not getattr(u, "skipped", False)]
    if not active_units:
        return {}

    from infitrans.engine.prompt_router import PromptRouter  # noqa: PLC0415
    from infitrans.llm.model_profile import resolve_model_profile  # noqa: PLC0415

    profile = resolve_model_profile(model, is_vision=bool(page_png))
    is_real_client = (getattr(client, "__module__", "") or "").startswith(("infitrans.", "app."))
    eff_max_units = (
        profile.batch_units if (max_units == 28 and is_real_client) else max_units
    )
    eff_max_chars = (
        profile.batch_max_chars if (max_chars == 2200 and is_real_client) else max_chars
    )

    source_name, target_name = _language_names(source_lang, target_lang)
    system = _SYSTEM.format(source=source_name, target=target_name)
    eff_extra = (
        _compact_system_extra_rules(extra_rules)
        if (use_compact_prompt and profile.prompt_profile in ("compact", "micro"))
        else extra_rules
    )
    if eff_extra:
        system += "\n\n" + eff_extra

    vcache = _get_vision_cache(client)
    rules_hash = (
        hashlib.sha256(
            f"{extra_rules}|{glossary_block}|{doc_brief}".encode("utf-8")
        ).hexdigest()[:12]
        if vcache is not None
        else ""
    )
    domain_tag = f"vision_v3:{rules_hash}"

    merged: dict[int, str] = {}
    remaining_units: list[Unit] = []
    if vcache is not None:
        for u in active_units:
            src_key_raw = getattr(u, "tagged_source", "") or (u.text or "")
            norm_src = " ".join(src_key_raw.split())
            if len(norm_src) >= 18 and any(ch.isalpha() for ch in norm_src):
                hit = vcache.get(
                    f"u:{norm_src}",
                    source_lang=source_lang,
                    target_lang=target_lang,
                    model=model,
                    domain=domain_tag,
                )
                if hit and hit.strip():
                    merged[u.id] = hit
                    continue
            remaining_units.append(u)
    else:
        remaining_units = active_units

    if not remaining_units:
        return merged

    batches = _chunk_units_for_vision(
        remaining_units, max_units=eff_max_units, max_chars=eff_max_chars
    )
    total_chars = sum(len(getattr(u, "tagged_source", "") or (u.text or "")) for u in remaining_units)
    eff_num_ctx = (
        max(int(settings.TRANSLATION_NUM_CTX), 16384)
        if (len(batches) > 1 or total_chars > 1800)
        else settings.TRANSLATION_NUM_CTX
    )
    # Option 3A text-only fast path: skip attaching full-page PNG on born-digital text units
    # when the resolved ModelProfile sets `attach_page_image_born_digital=False`.
    attach_img = bool(page_png) and bool(profile.attach_page_image_born_digital)
    img_b64 = base64.b64encode(page_png).decode() if attach_img else ""

    for batch in batches:
        batch_key = ""
        if vcache is not None:
            batch_key = "b:" + "\x1f".join(
                (getattr(u, "tagged_source", "") or (u.text or "")) for u in batch
            )
            b_hit = vcache.get(
                batch_key,
                source_lang=source_lang,
                target_lang=target_lang,
                model=model,
                domain=domain_tag,
            )
            if b_hit:
                try:
                    arr = json.loads(b_hit)
                    if isinstance(arr, list) and len(arr) == len(batch) and all(
                        isinstance(x, str) and x.strip() for x in arr
                    ):
                        for u_b, val_b in zip(batch, arr):
                            merged[u_b.id] = val_b
                        continue
                except (json.JSONDecodeError, TypeError, ValueError):
                    pass

        if use_compact_prompt:
            unit_dicts = [
                {
                    "id": u.id,
                    "text": getattr(u, "tagged_source", "") or u.text,
                    "role": _infer_unit_prompt_role(u),
                }
                for u in batch
            ]
            prompt_str = PromptRouter.build_compact_unit_prompt(
                unit_dicts,
                source_lang,
                target_lang,
                domain=domain,
                glossary_block=glossary_block,
                doc_brief=doc_brief,
                profile=profile.prompt_profile,
            )
        else:
            ids_str = ", ".join(str(u.id) for u in batch)
            inventory = "\n".join(
                f"[{u.id}] {json.dumps(getattr(u, 'tagged_source', '') or u.text, ensure_ascii=False)}"
                for u in batch
            )
            prompt_str = (
                f"Translate ALL {len(batch)} {source_name} items below into {target_name}.\n"
                f"You MUST return every id [{ids_str}] in JSON: "
                '{"items":[{"id":<int>,"target":"<translated text>"}, ...]}\n'
                "Preserve numbers, dates, currencies, URLs, code tokens, and inline tags verbatim.\n\n"
                f"Units:\n{inventory}"
            )

        batch_chars = sum(len(getattr(u, "tagged_source", "") or (u.text or "")) for u in batch)
        raw = await _generate_with_profile(
            client,
            model=model,
            prompt=prompt_str,
            system=system,
            images=[img_b64] if img_b64 else None,
            num_ctx=eff_num_ctx,
            unit_count=len(batch),
            total_src_chars=batch_chars,
            is_vision=bool(img_b64),
        )
        parsed = parse_translations(raw)
        merged.update(parsed)
        if vcache is not None and parsed:
            for u_b in batch:
                val_b = (parsed.get(u_b.id) or "").strip()
                src_key_b = getattr(u_b, "tagged_source", "") or (u_b.text or "")
                norm_src = " ".join(src_key_b.split())
                if val_b and len(norm_src) >= 18 and any(ch.isalpha() for ch in norm_src):
                    try:
                        vcache.set(
                            f"u:{norm_src}",
                            val_b,
                            source_lang=source_lang,
                            target_lang=target_lang,
                            model=model,
                            domain=domain_tag,
                        )
                    except Exception:
                        pass
            if batch_key and all((parsed.get(u_b.id) or "").strip() for u_b in batch):
                try:
                    vcache.set(
                        batch_key,
                        json.dumps(
                            [parsed[u_b.id].strip() for u_b in batch],
                            ensure_ascii=False,
                        ),
                        source_lang=source_lang,
                        target_lang=target_lang,
                        model=model,
                        domain=domain_tag,
                    )
                except Exception:
                    pass
    return merged


_REGION_SYSTEM = """Every image except the LAST is one text region cropped from
a document page, given in order: image 1 is id 0, image 2 is id 1, and so on.
The LAST image is that full page, downscaled. It is context only: use it to see
where a crop sits and resolve short or ambiguous crops (button labels, headers,
fragments). Never return an entry for the page image itself.

For each crop return BOTH:
  "source": the crop's text exactly as written — transcribe it, do not fix it;
  "target": that text translated into {target}.
Keep unchanged in "target": numbers, URLs, product names, code identifiers,
and any text that is already not {source}.
Preserve currency symbols verbatim: never turn bare '$' into 'USD' unless the source writes 'US$' or 'USD'; localize CJK currency counters (e.g. 円/万円/元/원) into {target} currency words.
If a crop contains no readable text — a bullet glyph, a rule, an icon — return
empty strings for it.
Translations must be CONCISE: each is redrawn into the region it came from.
Reply with JSON only: {{"items":[{{"id":0,"source":"...","target":"..."}}]}}"""


def _parse_region_items(raw: str) -> dict[int, tuple[str, str]]:
    """Recover {id: (source, target)} from a region-read reply.

    Falls back to parse_translations() when the model dropped the "source"
    field, so a malformed reply degrades to target-only reading instead of
    losing the whole batch.
    """
    text = raw.strip()
    if "```" in text:
        text = max(text.split("```"), key=len)
        text = text[4:] if text.startswith("json") else text
    i, j = text.find("{"), text.rfind("}")
    if i >= 0 and j > i:
        try:
            obj = json.loads(text[i : j + 1])
            items = obj.get("items") if isinstance(obj, dict) else None
            if isinstance(items, list):
                out = {}
                for e in items:
                    m = re.match(r"\s*(\d+)", str(e.get("id", "")))
                    if m and isinstance(e.get("target"), str):
                        src = e.get("source")
                        out[int(m.group(1))] = (
                            src if isinstance(src, str) else "",
                            e["target"],
                        )
                if out:
                    return out
        except (json.JSONDecodeError, TypeError, ValueError):
            pass
    return {k: ("", v) for k, v in parse_translations(raw).items()}


_CONTROL_MARKERS = "○◯●◉□■☐☑▢◻•◦▪‣▶▷"


async def read_regions(
    client,
    model: str,
    units: list[Unit],
    page_png: bytes,
    dpi: int,
    source_lang: str,
    target_lang: str,
    extra_rules: str = "",
    batch: int = 12,
) -> dict[int, str]:
    """Read and translate regions that carry no source text (Path B).

    A scanned page has no text layer, so `ground_raster` locates *where* ink
    sits but knows nothing of what it says. Handing those units to read_units()
    asks the model to translate empty strings — which is exactly what shipped
    first and produced an untouched, still-Japanese page.

    Each region is cropped and the crops are sent in small batches, positionally
    mapped to ids. Cropping is what makes the read reliable: the model is shown
    one line at a time instead of being asked to find region 17 on a full page,
    which is the spatial grounding it cannot do.

    A downscaled full-page thumbnail rides along as the LAST image of every
    batch, context only. A two-character button crop carries no context at all,
    and context-free reads mistranslated exactly those: 引戻 became "Giới
    thiệu", 登録 became "Đăng nhập". Appending the page (rather than
    prepending) keeps the crop->id mapping identical to the no-context layout,
    so a model that ignores the extra image degrades to the old behaviour
    instead of shifting every id by one.

    The model returns each crop's verbatim source text alongside the
    translation. A unit whose source contains no source-script characters — a
    stylized logo wordmark, a bare number, an ID — needs no translation:
    erasing and retyping it can only destroy pixels (the "HR one Portal" logo
    came back as plain text). Such units are marked ``skipped`` and get an
    empty translation, which the typesetter already treats as leave-alone.

    One retry pass at the end: a crop whose "translation" still contains
    source-script characters was misread, not translated — a two-character
    button label echoed back mutated, say. Those few crops are re-asked once
    with a sterner instruction, and a retry only wins if it actually reduces
    the source-script residue. Empty results are NOT retried: empty is the
    legitimate "this crop is artwork" signal.
    """
    from PIL import Image  # noqa: PLC0415

    from infitrans.llm.model_profile import resolve_model_profile  # noqa: PLC0415

    is_real_client = (getattr(client, "__module__", "") or "").startswith(("infitrans.", "app."))
    r_profile = resolve_model_profile(model, is_vision=True)
    if batch == 12 and is_real_client:
        batch = max(1, min(batch, r_profile.crop_batch_size))

    page = Image.open(io.BytesIO(page_png))
    scale = dpi / 72.0  # unit bboxes are in PDF points; the render is in pixels
    source_name, target_name = _language_names(source_lang, target_lang)
    system = _REGION_SYSTEM.format(source=source_name, target=target_name)
    eff_region_extra = (
        _compact_system_extra_rules(extra_rules)
        if r_profile.prompt_profile in ("compact", "micro")
        else extra_rules
    )
    if eff_region_extra:
        system += "\n\n" + eff_region_extra

    single_crop_mode = batch == 1
    thumb_b64 = ""
    if not single_crop_mode:
        thumb = page.convert("RGB")
        thumb.thumbnail((1024, 1024))
        tbuf = io.BytesIO()
        thumb.save(tbuf, "PNG")
        thumb_b64 = base64.b64encode(tbuf.getvalue()).decode()

    def crop_b64(u):
        x0, y0, x1, y1 = (v * scale for v in u.bbox)
        pad = 4
        crop = page.crop(
            (
                max(0, int(x0) - pad),
                max(0, int(y0) - pad),
                min(page.width, int(x1) + pad),
                min(page.height, int(y1) + pad),
            )
        )
        buf = io.BytesIO()
        crop.save(buf, "PNG")
        return base64.b64encode(buf.getvalue()).decode()

    async def ask(chunk, extra=""):
        crops = [crop_b64(u) for u in chunk]
        if single_crop_mode and len(crops) == 1:
            # Compact local VLMs (e.g. gemma4:e4b, crop_batch_size=1): omit full-page
            # thumbnail so it neither hallucinates full-page header text onto small crops
            # nor doubles CPU CLIP encoding overhead.
            req_images = crops
            req_prompt = (
                "Transcribe and translate ONLY the text visible inside this single image crop (id 0). "
                "Copy every number, currency symbol, percentage, date, and URL verbatim; "
                "never invent text from outside this crop." + extra
            )
        else:
            req_images = [*crops, thumb_b64] if thumb_b64 else crops
            req_prompt = (
                f"There are {len(crops)} crops, ids 0..{len(crops) - 1}, "
                "then the full page for context." + extra
            )
        raw = await _generate_with_profile(
            client,
            model=model,
            prompt=req_prompt,
            system=system,
            images=req_images,
            num_ctx=settings.TRANSLATION_NUM_CTX,
            unit_count=len(crops),
            total_src_chars=len(crops) * 40,
            is_vision=True,
        )
        got = {}
        # Ids come back positional within the batch; map them back to unit ids.
        for local_id, pair in _parse_region_items(raw).items():
            if 0 <= local_id < len(chunk):
                got[chunk[local_id].id] = pair
        return got

    from infitrans.engine.verify import _count_source_residue  # noqa: PLC0415
    from infitrans.utils.language_detect import (  # noqa: PLC0415
        _fasttext_detect,
        has_source_language,
    )

    src_norm = (source_lang or "auto").strip().lower()
    tgt_norm = (target_lang or "").strip().lower()
    src_base = src_norm.split("-")[0]
    tgt_base = tgt_norm.split("-")[0]
    _latin_langs = {"en", "fr", "de", "es", "pt", "it", "id", "vi"}
    _non_latin_source = src_base not in _latin_langs and src_base not in ("", "auto")
    _pure_kpi_num_re = re.compile(
        r"[\s$€£¥₫+\-−]?\d[\d.,]*(?:\s*(?:%|bps|cps|m|bn|k|M|B|K|x|X))?[\s.,;:!?]*"
    )

    def _source_needs_translation(src_txt: str) -> bool:
        cleaned = (src_txt or "").strip()
        if not cleaned or not any(ch.isalpha() for ch in cleaned):
            return False
        # Pure KPI / chart numeric labels like `$6.4M`, `$7.8M`, `+28.4%`, `99.98%`
        # need zero translation — leaving them untouched prevents VLM digit mutations.
        if _pure_kpi_num_re.fullmatch(cleaned):
            return False
        if src_norm in ("", "auto"):
            return True
        if _non_latin_source:
            return has_source_language(cleaned, source_lang)
        # Latin-script source (en/fr/de/es/pt/it/id/vi): keep alphabetic text unless
        # it is already exclusively target-script (e.g. non-Latin target) or a bare URL/code.
        if URL_TOKEN_RE.fullmatch(cleaned):
            return False
        if tgt_base and tgt_base not in _latin_langs and has_source_language(cleaned, target_lang):
            if not any("A" <= ch <= "Z" or "a" <= ch <= "z" for ch in cleaned):
                return False
        return True

    def _residue_metric(text: str, src_read: str = "") -> int:
        cleaned = (text or "").strip()
        if not cleaned:
            return 0
        if src_norm not in ("", "auto") and _non_latin_source:
            cnt, has_prof = _count_source_residue(cleaned, source_lang, target_lang)
            if has_prof:
                return cnt
        if (
            src_base in _latin_langs
            and tgt_base
            and src_base != tgt_base
            and any(ch.isalpha() for ch in cleaned)
        ):
            words = re.findall(r"[A-Za-z\u00C0-\u024F\u1E00-\u1EFF]+", cleaned)
            if len(words) >= 4:
                det_lang, conf = _fasttext_detect(cleaned)
                if det_lang and det_lang.split("-")[0] == src_base and conf >= 0.72:
                    return len(cleaned)
            if (
                src_read
                and len(words) >= 2
                and cleaned.lower() == src_read.strip().lower()
                and not URL_TOKEN_RE.fullmatch(cleaned)
            ):
                return len(cleaned)
        return 0

    by_id = {u.id: u for u in units}
    out: dict[int, str] = {}
    for start in range(0, len(units), batch):
        for uid, (src_text, target) in (await ask(units[start : start + batch])).items():
            u = by_id[uid]
            u.source_read = src_text.strip()
            if u.source_read and not _source_needs_translation(u.source_read):
                # Nothing here is in the source script/language: translation would only
                # retype what must stay as pixels. Empty means leave alone.
                u.skipped = True
                out[uid] = ""
                continue
            # A control glyph the model transcribed at the head of the crop
            # (a radio ring, a checkbox, a bullet) is part of the pixels this
            # unit's erase cover will remove. The translation comes back
            # without it - "Co" for a crop it read as "( ) Ari" - so the ring
            # vanished from the page. Carry the marker over so it is redrawn.
            if u.source_read and target:
                lead = u.source_read[0]
                if lead in _CONTROL_MARKERS and not target.lstrip().startswith(lead):
                    target = f"{lead} {target.lstrip()}"
            out[uid] = target

    stubborn = [
        u
        for u in units
        if not u.skipped and _residue_metric(out.get(u.id) or "", u.source_read) > 0
    ]
    if stubborn:
        logger.info(
            "[vision] retrying %d region(s) whose translation kept %s text",
            len(stubborn), source_lang,
        )
        retry = await ask(
            stubborn[:batch],
            f" Their previous translations wrongly kept {source_name} text."
            f" Translate each fully into {target_name}; output no {source_name}.",
        )
        for uid, (_, text) in retry.items():
            old = out.get(uid) or ""
            u_r = by_id.get(uid)
            sr = u_r.source_read if u_r is not None else ""
            if text.strip() and _residue_metric(text, sr) < _residue_metric(old, sr):
                out[uid] = text

    return out


# ── Stage 4: typeset ─────────────────────────────────────────────────────────


def _background_at(page_png: bytes, bbox, dpi: int) -> tuple[float, float, float]:
    """Sample the page colour just outside a region, for covering it.

    Reads the pixels immediately around the box rather than inside it, so the
    sample is the background rather than the glyphs being replaced. Median over
    a ring of samples, not a mean of the four corners: one corner landing on a
    neighbouring glyph or a rule must not tint the cover colour — and for a
    unit found inside a filled band, the ring IS the band fill, which is what
    lets the band survive its own retype.
    """
    from PIL import Image  # noqa: PLC0415

    try:
        img = Image.open(io.BytesIO(page_png)).convert("RGB")
    except Exception:
        return (1.0, 1.0, 1.0)
    scale = dpi / 72.0
    x0, y0, x1, y1 = (v * scale for v in bbox)
    pad = 3
    samples = []
    step = max(4, int(min(x1 - x0, y1 - y0) / 4) or 4)
    xs = list(range(int(x0), int(x1) + 1, step)) or [int(x0)]
    ys = list(range(int(y0), int(y1) + 1, step)) or [int(y0)]
    for x in xs:
        for y in (y0 - pad, y1 + pad):
            xi, yi = int(x), int(y)
            if 0 <= xi < img.width and 0 <= yi < img.height:
                samples.append(img.getpixel((xi, yi)))
    for y in ys:
        for x in (x0 - pad, x1 + pad):
            xi, yi = int(x), int(y)
            if 0 <= xi < img.width and 0 <= yi < img.height:
                samples.append(img.getpixel((xi, yi)))
    if not samples:
        return (1.0, 1.0, 1.0)
    samples.sort(key=lambda s: s[0] * 299 + s[1] * 587 + s[2] * 114)
    r, g, b = samples[len(samples) // 2]
    return (r / 255, g / 255, b / 255)


# Collision handling for typeset_page. Units are fitted one by one, but they
# are drawn onto one shared page: a long Vietnamese label happily ran through
# its neighbour ("Mã chi nhánh (4 chữ số)(Bắt buộc)" printed into the field
# beside it). So after per-unit fitting, every unit's final rendered text
# extent is measured (PIL font.getbbox) and pairwise intersections between
# extents of DIFFERENT units are resolved deterministically:
#   shrink  the overflowing unit until it clears the neighbour, floor 7 pt;
#   wrap    within its own box when the box height allows another line;
#   clamp   the extent at the neighbour's edge, truncating with an ellipsis,
#           only when neither works (counted in `clipped`).
# A unit is never nudged off its measured anchor.

_COLLIDE_EPS = 0.25       # pt: thinner overlaps are anti-alias halo, ignored
_COLLIDE_GAP = 0.8        # pt vertical clearance enforced between resolved extents
_H_COLLIDE_GAP = 2.2      # pt horizontal column gutter enforced between side-by-side units
_SIZE_FLOOR = 7.0         # pt: never draw text below this (legibility floor)
_SIZE_STEP = 0.25         # pt search step when shrinking
_VECTOR_PAD = 2.5         # pt clearance kept from stroked vector walls/arrows
_PANEL_EXT_PAD = 3.5      # pt clearance kept outside non-enclosing shaded panels/tabs
_BULLET_PREFIXES = (
    "●", "•", "·", "◦", "○", "▪", "▫", "▸", "■", "□", "◆", "◇", "・", "･",
    *(
        chr(c)
        for c in (
            *range(0x2460, 0x2474),
            0x24EA,
            *range(0x24F5, 0x24FF),
            *range(0x2776, 0x2794),
        )
    ),
)

#: telemetry from the last typeset_page call (per-page collision census)
LAST_TYPESET_STATS: dict = {}


def _text_measurer(font_path: str):
    """String width in points via PIL: measurer(text, fontsize) -> pt."""
    from PIL import ImageFont  # noqa: PLC0415

    pil = ImageFont.truetype(font_path, 100)
    cache: dict[str, float] = {}

    def width(s: str, size: float) -> float:
        if not s:
            return 0.0
        v = cache.get(s)
        if v is None:
            bb = _safe_pil_getbbox(pil, s)
            v = float(bb[2]) if bb else 0.0
            cache[s] = v
        return v / 100.0 * size

    return width


def _wrap_text(text: str, avail: float, size: float, width) -> list[str]:
    """Greedy word wrap mirroring insert_textbox; char-splits overlong words."""
    if "\n" in text or "\r" in text or "\u2028" in text or "\u2029" in text:
        out_lines: list[str] = []
        for para in text.splitlines():
            p_clean = _pil_clean_line(para).strip()
            if p_clean:
                out_lines.extend(_wrap_text(p_clean, avail, size, width))
        return out_lines or [_pil_clean_line(text)]
    text = _pil_clean_line(text)
    if width(text, size) <= avail:
        return [text]
    lines: list[str] = []
    cur = ""
    for wd in text.split(" "):
        cand = wd if not cur else cur + " " + wd
        if width(cand, size) <= avail:
            cur = cand
            continue
        if cur:
            lines.append(cur)
            cur = ""
        if width(wd, size) <= avail:
            cur = wd
            continue
        piece = ""
        for ch in wd:
            if width(piece + ch, size) <= avail or not piece:
                piece += ch
            else:
                lines.append(piece)
                piece = ch
        cur = piece
    if cur:
        lines.append(cur)
    return lines or [text]


def _overlap1d(a0: float, a1: float, b0: float, b1: float) -> float:
    return min(a1, b1) - max(a0, b0)


@dataclass
class _TypesetPlan:
    """One unit's draw decision: anchor, box, size, and resolved lines."""

    u: Unit
    text: str
    r: object          # measured bbox (anchor; never moves)
    box: object        # draw box; x1/y1 may be clamped inward
    size: float
    lines: list[str] | None = None  # None => plain insert_textbox draw
    manual: bool = False
    truncated: bool = False
    fitted: bool = True
    baseline_drawn: bool = True
    rotate: int = 0             # 90/270 for vertical columns; immovable in collisions
    align: int = 0              # 0=left, 1=center, 2=right
    stacked_acronym: bool = False
    bold: bool = False
    italic: bool = False
    serif: bool = False
    mono: bool = False
    condensed: bool = False
    rich_tagged: str = ""
    y_min_bound: float = 0.0
    y_max_bound: float = 0.0
    asc: float = 0.8
    desc: float = -0.2
    span_h: float = 1.15
    tb_lh: float = 1.25
    lh_step: float = 1.35
    hang_dx: float = 0.0
    hang_marker: str = ""


def _is_unchanged_unit(u: Unit, raster: bool) -> bool:
    """True on Path A when a text-layer unit is unchanged and needs no redraw."""
    if raster:
        return False
    if getattr(u, "skipped", False):
        return True
    if not u.text:
        return False
    return u.translated is None or u.translated.strip() == u.text.strip()


def _bezier_point(p0, p1, p2, p3, t: float) -> tuple[float, float]:
    """Evaluate a cubic Bézier curve at parameter t in [0, 1]."""
    u = 1.0 - t
    x = (
        (u * u * u) * p0.x
        + 3.0 * (u * u) * t * p1.x
        + 3.0 * u * (t * t) * p2.x
        + (t * t * t) * p3.x
    )
    y = (
        (u * u * u) * p0.y
        + 3.0 * (u * u) * t * p1.y
        + 3.0 * u * (t * t) * p2.y
        + (t * t * t) * p3.y
    )
    return x, y


def _collect_vector_obstacles(page) -> list:
    """Extract stroked vector edges/chords on a PDF page as PyMuPDF Rects.

    Fill-only background panels (``color is None``) and full-page frames are
    ignored. Stroked rectangles and quads are decomposed into their 4 border
    edges rather than a solid box so text *inside* a container frame sees the
    container's right/bottom border walls without false interior collisions.
    """
    pymupdf = _require_pymupdf()
    try:
        drawings = page.get_drawings()
    except Exception:
        return []

    pw, ph = page.rect.width, page.rect.height
    obstacles = []
    for d in drawings:
        dr = d.get("rect")
        if d.get("color") is None:
            fill = d.get("fill")
            fill_op = d.get("fill_opacity")
            if (
                dr is not None
                and fill is not None
                and (fill_op is None or float(fill_op) > 0.05)
                and 2.5 <= dr.width <= 16.0
                and 2.5 <= dr.height <= 16.0
                and (not isinstance(fill, (tuple, list)) or min(fill[:3]) < 0.92)
            ):
                obstacles.append(pymupdf.Rect(dr))
            continue
        stroke_op = d.get("stroke_opacity")
        if stroke_op is not None and float(stroke_op) <= 0.02:
            continue
        if dr is not None and dr.width >= 0.95 * pw and dr.height >= 0.95 * ph:
            continue
        hw = max(0.5, float(d.get("width") or 1.0) * 0.5)
        for item in d.get("items", ()):
            op = item[0]
            if op == "l":
                p1, p2 = item[1], item[2]
                if abs(p2.x - p1.x) + abs(p2.y - p1.y) < 1.5:
                    continue
                obstacles.append(
                    pymupdf.Rect(
                        min(p1.x, p2.x) - hw,
                        min(p1.y, p2.y) - hw,
                        max(p1.x, p2.x) + hw,
                        max(p1.y, p2.y) + hw,
                    )
                )
            elif op == "re":
                r = item[1]
                if r.width < 2.0 or r.height < 2.0:
                    continue
                obstacles.extend(
                    (
                        pymupdf.Rect(r.x0, r.y0 - hw, r.x1, r.y0 + hw),
                        pymupdf.Rect(r.x0, r.y1 - hw, r.x1, r.y1 + hw),
                        pymupdf.Rect(r.x0 - hw, r.y0, r.x0 + hw, r.y1),
                        pymupdf.Rect(r.x1 - hw, r.y0, r.x1 + hw, r.y1),
                    )
                )
            elif op == "qu":
                q = item[1]
                for p1, p2 in (
                    (q.ul, q.ur),
                    (q.ur, q.lr),
                    (q.lr, q.ll),
                    (q.ll, q.ul),
                ):
                    obstacles.append(
                        pymupdf.Rect(
                            min(p1.x, p2.x) - hw,
                            min(p1.y, p2.y) - hw,
                            max(p1.x, p2.x) + hw,
                            max(p1.y, p2.y) + hw,
                        )
                    )
            elif op == "c":
                p0, p1, p2, p3 = item[1], item[2], item[3], item[4]
                pts = [_bezier_point(p0, p1, p2, p3, k / 6.0) for k in range(7)]
                for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
                    if abs(x1 - x0) + abs(y1 - y0) < 0.8:
                        continue
                    obstacles.append(
                        pymupdf.Rect(
                            min(x0, x1) - hw,
                            min(y0, y1) - hw,
                            max(x0, x1) + hw,
                            max(y0, y1) + hw,
                        )
                    )
    return obstacles


def _clamp_x1_to_obstacles(
    x1: float, anchor_r, y0: float, y1: float, obstacles: list, pad: float
) -> float:
    """Clamp rightward expansion before any obstacle to the right of anchor_r."""
    clamped = x1
    min_box_w = min(anchor_r.width, 12.0)
    for obs in obstacles:
        if _overlap1d(y0, y1, obs.y0, obs.y1) > 1.0 and obs.x0 >= anchor_r.x1 - 1.5:
            wall = max(anchor_r.x0 + min_box_w, obs.x0 - pad)
            if wall > obs.x0 - 0.5:
                wall = max(anchor_r.x0 + 4.0, obs.x0 - 0.5)
            clamped = min(clamped, wall)
    return clamped


def _clamp_x0_to_obstacles(
    x0: float, anchor_r, y0: float, y1: float, obstacles: list, pad: float
) -> float:
    """Clamp leftward expansion after any obstacle to the left of anchor_r."""
    clamped = x0
    min_box_w = min(anchor_r.width, 12.0)
    for obs in obstacles:
        if _overlap1d(y0, y1, obs.y0, obs.y1) > 1.0 and obs.x1 <= anchor_r.x0 + 1.5:
            wall = min(anchor_r.x1 - min_box_w, obs.x1 + pad)
            if wall < obs.x1 + 0.5:
                wall = min(anchor_r.x1 - 4.0, obs.x1 + 0.5)
            clamped = max(clamped, wall)
    return clamped


def _srgb_int_to_rgb(c: int) -> tuple[float, float, float]:
    return (((c >> 16) & 255) / 255.0, ((c >> 8) & 255) / 255.0, (c & 255) / 255.0)


def _find_url_line_slices(
    full_text: str, drawn_lines: list[str], url_re: re.Pattern
) -> list[tuple[str, list[tuple[int, int, int]]]]:
    """Locate single-line or wrapped URL character slices (line_idx, c0, c1) in drawn_lines."""
    results: list[tuple[str, list[tuple[int, int, int]]]] = []
    cur_k, cur_col = 0, 0
    for m in url_re.finditer(full_text):
        u_str = m.group(0)
        matched_slices: list[tuple[int, int, int]] = []
        for k in range(cur_k, len(drawn_lines)):
            ln = drawn_lines[k]
            start_col = cur_col if k == cur_k else 0
            pos = ln.find(u_str, start_col)
            if pos >= 0:
                matched_slices = [(k, pos, pos + len(u_str))]
                cur_k, cur_col = k, pos + len(u_str)
                break
            # Check if u_str wraps starting near the end of drawn_lines[k]
            for p_pos in range(start_col, len(ln)):
                prefix = ln[p_pos:]
                if len(prefix) >= 4 and u_str.startswith(prefix):
                    rem = u_str[len(prefix) :]
                    cand = [(k, p_pos, len(ln))]
                    nk = k + 1
                    while rem and nk < len(drawn_lines):
                        nln = drawn_lines[nk]
                        take = min(len(rem), len(nln))
                        if take > 0 and nln.startswith(rem[:take]):
                            cand.append((nk, 0, take))
                            rem = rem[take:]
                            nk += 1
                        else:
                            break
                    if not rem:
                        matched_slices = cand
                        cur_k, cur_col = cand[-1][0], cand[-1][2]
                        break
            if matched_slices:
                break
        if matched_slices:
            results.append((u_str, matched_slices))
    return results


def _vertical_bounds_from_obstacles(
    anchor_r, x0: float, x1: float, obstacles: list, page_rect, pad: float
) -> tuple[float, float]:
    """Return (y_min, y_max) unobstructed vertical bounds around anchor_r."""
    y_min, y_max = page_rect.y0, page_rect.y1
    for obs in obstacles:
        if _overlap1d(x0, x1, obs.x0, obs.x1) <= 1.0:
            continue
        if obs.y1 <= anchor_r.y0 + 1.5:
            y_min = max(y_min, min(anchor_r.y0, obs.y1 + pad))
        elif obs.y0 >= anchor_r.y1 - 1.5:
            y_max = min(y_max, max(anchor_r.y1, obs.y0 - pad))
    return y_min, y_max


def _vertical_text_bounds(
    anchor_r, x0: float, x1: float, text_rects: list, page_rect, nom_size: float
) -> tuple[float, float]:
    """Return (y_min, y_max) against neighbour text rects preserving paragraph gaps."""
    y_min, y_max = page_rect.y0, page_rect.y1
    for obs in text_rects:
        if _overlap1d(x0, x1, obs.x0, obs.x1) <= 1.0:
            continue
        if obs.y1 <= anchor_r.y0 + 1.5:
            src_gap = max(0.0, float(anchor_r.y0 - obs.y1))
            pad = (
                max(_COLLIDE_GAP * 0.5, min(src_gap * 0.55, 0.44 * nom_size))
                if src_gap >= 1.8
                else _COLLIDE_GAP * 0.5
            )
            y_min = max(y_min, min(anchor_r.y0, obs.y1 + pad))
        elif obs.y0 >= anchor_r.y1 - 1.5:
            src_gap = max(0.0, float(obs.y0 - anchor_r.y1))
            pad = (
                max(_COLLIDE_GAP * 0.5, min(src_gap * 0.55, 0.44 * nom_size))
                if src_gap >= 1.8
                else _COLLIDE_GAP * 0.5
            )
            y_max = min(y_max, max(anchor_r.y1, obs.y0 - pad))
    return y_min, y_max


def _find_left_bullet_marker(u: Unit, all_units: list[Unit]) -> Unit | None:
    """Return standalone bullet/list-number marker Unit immediately left of Line 0, if any."""
    ux0, uy0, _, uy1 = u.bbox
    uh = max(1.0, uy1 - uy0)
    ucy = (uy0 + uy1) * 0.5
    ubase = getattr(u, "src_baseline_y", 0.0) or 0.0
    max_gap = max(30.0, u.size * 2.5)
    tol_y = max(4.0, u.size * 0.55)
    single_line_u = uh <= 1.8 * max(4.0, u.size)
    best_m: Unit | None = None
    best_key: tuple[float, float] | None = None
    for m in all_units:
        if m is u:
            continue
        mt = (m.text or "").strip()
        if not mt:
            continue
        is_marker = (
            (len(mt) <= 2 and mt.startswith(_BULLET_PREFIXES))
            or _NUMBERED_MARKER_ONLY_RE.fullmatch(mt) is not None
        )
        if not is_marker:
            continue
        mx0, my0, mx1, my1 = m.bbox
        mcy = (my0 + my1) * 0.5
        mbase = getattr(m, "src_baseline_y", 0.0) or 0.0
        same_line0 = (
            (single_line_u and abs(mcy - ucy) <= tol_y)
            or abs(my0 - uy0) <= tol_y
            or (
                ubase > 0.0
                and mbase > 0.0
                and abs(mbase - ubase) <= max(2.5, u.size * 0.35)
            )
        )
        if same_line0 and -0.5 <= ux0 - mx1 <= max_gap and mx0 < ux0:
            dy_k = (
                abs(mbase - ubase)
                if (ubase > 0.0 and mbase > 0.0)
                else abs(my0 - uy0)
            )
            cand_k = (dy_k, max(0.0, ux0 - mx1))
            if best_key is None or cand_k < best_key:
                best_key = cand_k
                best_m = m
    return best_m


def _has_left_bullet_marker(u: Unit, all_units: list[Unit]) -> bool:
    """True when a standalone bullet or list-number marker sits immediately left of Line 0."""
    return _find_left_bullet_marker(u, all_units) is not None


def _sibling_column_limits(
    active_units: list[Unit],
    bleed: float,
    page_width: float,
    all_units: list[Unit] | None = None,
) -> dict[int, float]:
    """Give left-aligned list/prose siblings shared unobstructed column width."""
    ref_units = all_units if all_units is not None else active_units
    groups: dict[tuple[int, int], list[Unit]] = {}
    for u in active_units:
        w = u.bbox[2] - u.bbox[0]
        h = u.bbox[3] - u.bbox[1]
        if u.vertical and h > 1.5 * w:
            continue
        key = (round(u.bbox[0] / 3.0), round(u.size))
        groups.setdefault(key, []).append(u)

    limits: dict[int, float] = {}
    for members in groups.values():
        if len(members) < 2:
            continue
        has_bullet = any(
            (u.translated or u.text).lstrip().startswith(_BULLET_PREFIXES)
            or u.text.lstrip().startswith(_BULLET_PREFIXES)
            or _has_left_bullet_marker(u, ref_units)
            for u in members
        )
        widths = [u.bbox[2] - u.bbox[0] for u in members]
        if not has_bullet and ( len(members) < 3 or max(widths) - min(widths) < 25.0 ):
            continue
        max_x1 = max(u.bbox[2] for u in members)
        col_x1 = min(
            page_width - 20.0,
            max(
                max_x1 + bleed * max(widths),
                page_width * 0.85 if has_bullet else max_x1,
            ),
        )
        for u in members:
            limits[id(u)] = col_x1
    return limits



def _leading_marker_split(page_png: bytes, bbox: list, dpi: int):
    """Find a control glyph (radio ring, checkbox outline) at the head of a
    raster region and return the pt x-coordinate just past it, else None.

    The erase cover removes everything inside the region box, and a radio ring
    merged into the same region as its label vanishes with the text - the
    circles next to Co/Khong disappeared while their labels translated
    perfectly. Excluding the marker's pixels from the cover keeps the ORIGINAL
    control on the page, which no redrawing can match.

    Guards, in order, each measured on this document family:
    - aspect 0.70..1.40: markers are round-ish; a text run is wide
    - centre 30% empty: a ring is hollow; every CJK glyph crosses its centre
    - component ink fraction < 0.28: outlines are thin, glyphs are dense
    - trailing gap >= 0.30 x height: UI controls sit clear of their label,
      while the hollow-centred character 口 (as in 口座番号) is kerned tight
      to its neighbour and is rejected here
    """
    import io as _io  # noqa: PLC0415

    import numpy as np  # noqa: PLC0415
    from PIL import Image  # noqa: PLC0415

    scale = dpi / 72.0
    x0, y0, x1, y1 = (int(round(v * scale)) for v in bbox)
    try:
        with Image.open(_io.BytesIO(page_png)) as im:
            crop = np.asarray(im.convert("RGB").crop((x0, y0, x1, y1)), int)
    except Exception:  # a marker rescue must never cost the page
        return None
    if crop.size == 0 or crop.shape[1] < 8:
        return None
    border = np.concatenate([crop[0], crop[-1], crop[:, 0], crop[:, -1]])
    bg = np.median(border, axis=0)
    ink = np.abs(crop - bg).max(axis=2) > 60
    cols = ink.any(axis=0)
    if not cols.any():
        return None
    # first connected column-run of ink
    first = int(np.argmax(cols))
    end = first
    while end < len(cols) and cols[end]:
        end += 1
    comp = ink[:, first:end]
    rows = comp.any(axis=1)
    if not rows.any():
        return None
    r0, r1 = int(np.argmax(rows)), len(rows) - int(np.argmax(rows[::-1]))
    w, h = end - first, r1 - r0
    if h < 6 or not (0.70 <= w / h <= 1.40):
        return None
    tight = comp[r0:r1]
    if tight.mean() >= 0.28:  # dense = a glyph, not an outline
        return None
    ch0, ch1 = r0 + int(h * 0.35), r0 + int(h * 0.65)
    cw0, cw1 = int(w * 0.35), int(w * 0.65)
    if comp[ch0:ch1, cw0:cw1].mean() > 0.05:  # centre carries ink
        return None
    gap = 0
    j = end
    while j < len(cols) and not cols[j]:
        gap += 1
        j += 1
    if j >= len(cols) or gap < 0.30 * h:  # tight kerning or nothing after
        return None
    return bbox[0] + (end + gap / 2.0) / scale


def _collect_image_obstacles(page, units: list[Unit]) -> list:
    """Collect non-background embedded raster image/icon rects on Path A pages.

    Protects standalone icons, logos, and chart graphics (e.g. 17pt strategic
    matrix icons) from horizontal/vertical text expansion while ignoring
    decorative background banners/watermarks that already sit behind text units.
    """
    pymupdf = _require_pymupdf()
    try:
        blocks = page.get_text("dict").get("blocks", [])
    except Exception:
        return []
    pw, ph = float(page.rect.width), float(page.rect.height)
    page_area = max(1.0, pw * ph)
    unit_rects = [pymupdf.Rect(u.bbox) for u in units]
    obstacles = []
    for b in blocks:
        if b.get("type") != 1:
            continue
        bb = b.get("bbox")
        if not bb:
            continue
        ir = pymupdf.Rect(bb)
        if ir.is_empty or ir.width < 3.0 or ir.height < 3.0:
            continue
        if ir.width > 0.65 * pw or ir.height > 0.65 * ph:
            continue
        if (ir.width * ir.height) > 0.18 * page_area:
            continue
        overlaps_text = False
        for ur in unit_rects:
            inter = ir & ur
            if not inter.is_empty:
                u_area = max(1.0, ur.width * ur.height)
                if (inter.width * inter.height) >= 0.15 * u_area:
                    overlaps_text = True
                    break
        if not overlaps_text:
            obstacles.append(ir)
    return obstacles


def _collect_filled_panels(page) -> list:
    """Collect non-white, non-full-page rectangular/rounded-rect filled container panels.

    Used to keep text that originates *inside* a tinted card, callout box, KPI
    tile, or margin tab strictly bounded inside that panel's edges without
    blocking external elements.
    """
    pymupdf = _require_pymupdf()
    try:
        drawings = page.get_drawings()
    except Exception:
        return []
    pw, ph = float(page.rect.width), float(page.rect.height)
    panels = []
    for d in drawings:
        fill = d.get("fill")
        if fill is None:
            continue
        fill_op = d.get("fill_opacity")
        if fill_op is not None and float(fill_op) <= 0.05:
            continue
        if isinstance(fill, (tuple, list)) and len(fill) >= 3:
            if min(float(fill[0]), float(fill[1]), float(fill[2])) >= 0.985:
                continue
        dr_raw = d.get("rect")
        if dr_raw is None:
            continue
        dr = pymupdf.Rect(dr_raw)
        if dr.width < 18.0 or dr.height < 9.5:
            continue
        if dr.width >= 0.90 * pw and dr.height >= 0.85 * ph:
            continue
        if dr.x0 < -5.0 or dr.y0 < -5.0:
            continue
        items = d.get("items", ())
        if not items or len(items) > 16:
            continue
        if not all(it[0] in ("re", "l", "c", "qu") for it in items):
            continue
        panels.append(dr)
    return panels


def _enclosing_panel_bounds(r, panels: list, page_rect, pad: float = 4.0):
    """Return Tightest (x0, y0, x1, y1) clamp from filled panels enclosing anchor `r`."""
    x0_min, y0_min = float(page_rect.x0), float(page_rect.y0)
    x1_max, y1_max = float(page_rect.x1), float(page_rect.y1)
    matched = False
    for pr in panels:
        if (
            pr.x0 - 2.0 <= r.x0
            and r.x1 <= pr.x1 + 2.0
            and pr.y0 - 2.0 <= r.y0
            and r.y1 <= pr.y1 + 2.0
        ):
            matched = True
            px0 = max(float(page_rect.x0), float(pr.x0) + pad)
            py0 = max(float(page_rect.y0), float(pr.y0) + pad)
            px1 = min(float(page_rect.x1), float(pr.x1) - min(pad, max(1.0, pr.x1 - r.x1)))
            py1 = min(float(page_rect.y1), float(pr.y1) - pad)
            x0_min = max(x0_min, min(float(r.x0), px0))
            y0_min = max(y0_min, min(float(r.y0), py0))
            x1_max = min(x1_max, max(float(r.x1), px1))
            y1_max = min(y1_max, max(float(r.y1), py1))
    return (x0_min, y0_min, x1_max, y1_max) if matched else None


def _external_panel_obstacles(r, panels: list) -> list:
    """Return filled panels strictly external to anchor `r` (shaded columns, tabs, cards)."""
    if not panels:
        return []
    r_area = max(1.0, float(r.width) * float(r.height))
    out = []
    for pr in panels:
        if (
            pr.x0 - 2.0 <= r.x0
            and r.x1 <= pr.x1 + 2.0
            and pr.y0 - 2.0 <= r.y0
            and r.y1 <= pr.y1 + 2.0
        ):
            continue
        inter = pr & r
        if not inter.is_empty and (float(inter.width) * float(inter.height)) >= 0.15 * r_area:
            continue
        out.append(pr)
    return out


def _table_rule_x_bounds(r, h_rules: list[tuple[float, float, float]]) -> tuple[float, float] | None:
    """Return `(rx0, rx1)` of nearby spanning table divider rules above/below `r`."""
    best: tuple[float, float] | None = None
    best_dy = 999.0
    for ry, rx0, rx1 in h_rules:
        if rx1 - rx0 < 80.0:
            continue
        if not (rx0 - 6.0 <= r.x0 and r.x1 <= rx1 + 6.0):
            continue
        dy = min(abs(ry - r.y0), abs(ry - r.y1))
        if dy <= 42.0 and dy < best_dy:
            best_dy = dy
            best = (rx0, rx1)
    return best


def typeset_page(
    page, units: list[Unit], font_path: str, min_scale: float = 0.45,
    bleed: float = 0.30, page_png: bytes | None = None, dpi: int = 200,
    enable_layout_preservation: bool = True,
    layout_mode: str = "publish",
    target_lang: str = "",
    font_bundle: FontFamilyBundle | None = None,
    doc: object | None = None,
) -> int:
    """Erase source glyphs and draw translations into the measured boxes.

    Two erasure modes, because the source text is a different kind of object in
    each path:

    * Text layer (Path A): redaction removes the glyphs, and
      PDF_REDACT_IMAGE_NONE leaves logos, vector art and photos untouched.
    * Raster (Path B): there are no glyph objects — the text *is* pixels inside
      an image. Redaction cannot touch it (and must not, or the whole image
      would go), so each region is covered with the colour sampled just outside
      it. Without this the translation is drawn on top of the original and both
      are legible at once, which is what shipped first.

    Sizes are fitted per unit exactly as before (dry-run on a scratch page, so
    nothing is drawn until every collision is resolved), then the collision
    pass described above guarantees no two units' text extents intersect.

    Every unit is drawn. The original forced floor draw relied on
    insert_textbox, which draws NOTHING when the text does not fit — whole
    units silently vanished. Constrained units are now drawn line by line at
    the same anchor; at worst a tail is truncated with an ellipsis inside the
    unit's own box, and such units are marked clipped for review.
    """
    global LAST_TYPESET_STATS
    pymupdf = _require_pymupdf()

    raster = page_png is not None
    # Collect vector and standalone icon/image obstacles BEFORE redaction so
    # original diagram strokes and embedded icons are captured intact; on Path A
    # also keep unchanged spans untouched on page.
    vector_obs = (
        []
        if raster
        else (_collect_vector_obstacles(page) + _collect_image_obstacles(page, units))
    )
    filled_panels = [] if raster else _collect_filled_panels(page)
    h_rules = [] if raster else _horizontal_divider_segments(page)
    unchanged_units = [u for u in units if _is_unchanged_unit(u, raster)]
    active_units = [u for u in units if not _is_unchanged_unit(u, raster)]
    toc_dot_units = (
        []
        if raster
        else [u for u in unchanged_units if getattr(u, "dtp_role", "") == "toc_dots"]
    )
    static_text_obs = [
        pymupdf.Rect(u.bbox)
        for u in unchanged_units
        if getattr(u, "dtp_role", "") != "toc_dots"
    ]

    def _toc_dots_right_of(u_item: Unit) -> Unit | None:
        if not toc_dot_units:
            return None
        ux0, uy0, ux1, uy1 = u_item.bbox
        uh = max(1.0, uy1 - uy0)
        best_du: Unit | None = None
        best_dx = 1e9
        for du in toc_dot_units:
            dx0, dy0, dx1, dy1 = du.bbox
            dh = max(1.0, dy1 - dy0)
            if _overlap1d(uy0, uy1, dy0, dy1) < 0.45 * min(uh, dh):
                continue
            dx = dx0 - ux1
            if -3.0 <= dx <= 60.0 and dx1 > ux1 + 4.0 and dx < best_dx:
                best_dx = dx
                best_du = du
        return best_du

    saved_links: list[tuple[dict, Unit, tuple | None, bool, tuple | None]] = []
    unlinked_url_styles: dict[int, tuple[tuple | None, bool, tuple | None]] = {}
    if raster:
        preserved_canvas = None
        expanded_patches: list[tuple[tuple[int, int, int, int], object]] = []
        u_scale = dpi / 72.0
        for u in active_units:
            if not (u.translated or "").strip():
                continue
            split_x = _leading_marker_split(page_png, list(u.bbox), dpi)
            if split_x is not None and split_x < u.bbox[2] - 2:
                u.bbox = (split_x, u.bbox[1], u.bbox[2], u.bbox[3])
                t = (u.translated or "").lstrip()
                if t[:1] in _CONTROL_MARKERS:
                    u.translated = t[1:].lstrip()

        if enable_layout_preservation and page_png:
            try:
                import numpy as np  # noqa: PLC0415
                from PIL import Image  # noqa: PLC0415

                from infitrans.engine.layout_preservation import (
                    UIComponentType,
                    apply_container_3slice_seam,
                    classify_components,
                    generate_precision_text_mask,
                    inpaint_pixel_preserving,
                    solve_layout_expansion,
                )

                page_arr = np.array(Image.open(io.BytesIO(page_png)).convert("RGB"))
                ph, pw = page_arr.shape[:2]
                comps = classify_components(page_arr)
                m_text_all, m_ui = generate_precision_text_mask(page_arr, comps)
                active_mask = np.zeros((ph, pw), dtype=bool)
                for u in active_units:
                    if not (u.translated or "").strip() or u.skipped:
                        continue
                    ux0, uy0, ux1, uy1 = [int(round(coord * u_scale)) for coord in u.bbox]
                    pad_px = 2
                    ax0 = max(0, ux0 - pad_px)
                    ay0 = max(0, uy0 - pad_px)
                    ax1 = min(pw, ux1 + pad_px)
                    ay1 = min(ph, uy1 + pad_px)
                    if ax1 > ax0 and ay1 > ay0:
                        active_mask[ay0:ay1, ax0:ax1] = True
                active_m_text = (m_text_all & active_mask) & (~m_ui)
                preserved_canvas = inpaint_pixel_preserving(page_arr, active_m_text)

                obstacles = [
                    c.bbox
                    for c in comps
                    if c.is_invariant
                    and c.comp_type not in (UIComponentType.WHITE_CARD, UIComponentType.CARD)
                ]
                for u in active_units:
                    if not (u.translated or "").strip() or u.skipped:
                        continue
                    ux0, uy0, ux1, uy1 = [int(round(coord * u_scale)) for coord in u.bbox]
                    for c in comps:
                        if c.comp_type in (
                            UIComponentType.BUTTON_CONTAINER,
                            UIComponentType.BUTTON,
                        ):
                            cx0, cy0, cx1, cy1 = c.bbox
                            if cx0 <= ux0 and ux1 <= cx1 and cy0 <= uy0 and uy1 <= cy1:
                                sol = solve_layout_expansion(
                                    original_text=u.text or u.source_read or "",
                                    translated_text=u.translated or "",
                                    container_bbox=[cx0, cy0, cx1, cy1],
                                    font_size_pt=getattr(u, "size", 12.0) or 12.0,
                                )
                                if sol.delta_w > 0 and cx1 + sol.delta_w <= pw:
                                    try:
                                        preserved_canvas, _ = apply_container_3slice_seam(
                                            preserved_canvas,
                                            c.bbox,
                                            delta_w=sol.delta_w,
                                            cap_w=min(16, max(1, (cx1 - cx0) // 3)),
                                            stretch_mode="nearest",
                                            obstacles=obstacles,
                                        )
                                        exp_bbox = (cx0, cy0, cx1 + sol.delta_w, cy1)
                                        expanded_patches.append(
                                            (
                                                exp_bbox,
                                                preserved_canvas[cy0:cy1, cx0 : cx1 + sol.delta_w],
                                            )
                                        )
                                        u.bbox = [
                                            (cx0 + 8) / u_scale,
                                            u.bbox[1],
                                            (cx1 + sol.delta_w - 8) / u_scale,
                                            u.bbox[3],
                                        ]
                                    except ValueError:
                                        pass
                                break
            except Exception as lp_err:
                logger.debug(f"[vision] layout preservation raster hook: {lp_err}")
                preserved_canvas = None

        if preserved_canvas is not None:
            from PIL import Image  # noqa: PLC0415

            ph, pw = preserved_canvas.shape[:2]
            for (ex0, ey0, ex1, ey1), patch_arr in expanded_patches:
                pbuf = io.BytesIO()
                Image.fromarray(patch_arr).save(pbuf, format="PNG")
                prect = pymupdf.Rect(
                    ex0 / u_scale, ey0 / u_scale, ex1 / u_scale, ey1 / u_scale
                )
                page.insert_image(prect, stream=pbuf.getvalue(), overlay=True)

            for u in active_units:
                if not (u.translated or "").strip() or u.skipped:
                    continue
                r = pymupdf.Rect(u.bbox)
                if getattr(u, "on_band", False):
                    r = pymupdf.Rect(r.x0 - 1, r.y0 - 1, r.x1 + 1, r.y1 + 1)
                px0 = max(0, int(r.x0 * u_scale) - 2)
                py0 = max(0, int(r.y0 * u_scale) - 2)
                px1 = min(pw, int(round(r.x1 * u_scale)) + 2)
                py1 = min(ph, int(round(r.y1 * u_scale)) + 2)
                if px1 > px0 and py1 > py0:
                    pbuf = io.BytesIO()
                    Image.fromarray(preserved_canvas[py0:py1, px0:px1]).save(
                        pbuf, format="PNG"
                    )
                    prect = pymupdf.Rect(
                        px0 / u_scale, py0 / u_scale, px1 / u_scale, py1 / u_scale
                    )
                    page.insert_image(prect, stream=pbuf.getvalue(), overlay=True)
        else:
            for u in active_units:
                if not (u.translated or "").strip():
                    continue
                r = pymupdf.Rect(u.bbox)
                if getattr(u, "on_band", False):
                    r = pymupdf.Rect(r.x0 - 1, r.y0 - 1, r.x1 + 1, r.y1 + 1)
                page.draw_rect(
                    r,
                    color=None,
                    fill=_background_at(page_png, list(r), dpi),
                    overlay=True,
                )
    else:
        redaction_missing: list[str] = []
        if active_units:
            page_links = page.get_links()
            has_http_unit = any(
                URL_TOKEN_RE.search(u.text or "") is not None
                for u in active_units
            )
            orig_spans_rgb: list[tuple] = []
            orig_drawings: list[dict] = []
            if page_links or has_http_unit:
                orig_spans_rgb = [
                    (
                        pymupdf.Rect(s["bbox"]),
                        _srgb_int_to_rgb(int(s.get("color", 0))),
                        str(s.get("text") or ""),
                    )
                    for b in page.get_text("dict").get("blocks", [])
                    if b.get("type") == 0
                    for ln in b.get("lines", [])
                    for s in ln.get("spans", [])
                    if (s.get("text") or "").strip()
                ]
                orig_drawings = page.get_drawings()

            def _find_underline_under(target_r) -> tuple[bool, tuple | None]:
                for d in orig_drawings:
                    dr_raw = d.get("rect")
                    if dr_raw is None:
                        continue
                    dr = pymupdf.Rect(dr_raw)
                    if (
                        dr.height <= 2.8
                        and _overlap1d(target_r.x0, target_r.x1, dr.x0, dr.x1)
                        >= 0.4 * max(1.0, target_r.width)
                        and target_r.y1 - 4.0 <= dr.y0 <= target_r.y1 + 4.0
                    ):
                        c_cand = d.get("fill") or d.get("color")
                        if isinstance(c_cand, (tuple, list)) and len(c_cand) >= 3:
                            return True, (
                                float(c_cand[0]),
                                float(c_cand[1]),
                                float(c_cand[2]),
                            )
                        return True, None
                return False, None

            reflowing_link_rects: list = []
            for lnk in page_links:
                lrect = lnk.get("from")
                if lrect is None:
                    continue
                lr = pymupdf.Rect(lrect)
                best_u: Unit | None = None
                best_area = 0.0
                for u in active_units:
                    inter = lr & pymupdf.Rect(u.bbox)
                    if not inter.is_empty:
                        area = max(0.0, inter.width) * max(0.0, inter.height)
                        if area > best_area:
                            best_area = area
                            best_u = u
                if best_u is not None:
                    link_rgb: tuple | None = None
                    best_sp_area = 0.0
                    for sr, srgb, _stxt in orig_spans_rgb:
                        s_inter = lr & sr
                        if not s_inter.is_empty:
                            s_area = max(0.0, s_inter.width) * max(0.0, s_inter.height)
                            if s_area > best_sp_area:
                                best_sp_area = s_area
                                link_rgb = srgb
                    had_underline, ul_rgb = _find_underline_under(lr)
                    if had_underline:
                        reflowing_link_rects.append(lr)
                    saved_links.append(
                        (dict(lnk), best_u, link_rgb, had_underline, ul_rgb)
                    )
            if has_http_unit:
                linked_uids = {id(owner_u) for _, owner_u, _, _, _ in saved_links}
                for u in active_units:
                    if id(u) in linked_uids or URL_TOKEN_RE.search(u.text or "") is None:
                        continue
                    ur = pymupdf.Rect(u.bbox)
                    for sr, srgb, stxt in orig_spans_rgb:
                        if URL_TOKEN_RE.search(stxt) is None:
                            continue
                        if (ur & sr).is_empty:
                            continue
                        had_ul, ul_c = _find_underline_under(sr)
                        has_cdiff = sum(abs(a - b) for a, b in zip(srgb, u.rgb)) > 0.08
                        if has_cdiff or had_ul:
                            if had_ul:
                                reflowing_link_rects.append(sr)
                            unlinked_url_styles[id(u)] = (srgb, had_ul, ul_c)
                            break

            # Surgical non-destructive redaction: subtract padded skipped/unchanged
            # text bboxes from every active unit rect, disable white fill (`fill=False`),
            # and keep images AND vector line-art untouched.
            skip_rects_padded = pad_skip_rects(
                [
                    u.bbox
                    for u in unchanged_units
                    if getattr(u, "dtp_role", "") != "toc_dots"
                ],
                pad_x=0.5,
                pad_y=0.5,
            )
            redact_pieces = subtract_skip_rects(
                [u.bbox for u in active_units],
                skip_rects_padded,
                min_dim=0.5,
            )
            for rp in redact_pieces:
                page.add_redact_annot(pymupdf.Rect(rp), fill=False)
            if redact_pieces:
                page.apply_redactions(
                    images=pymupdf.PDF_REDACT_IMAGE_NONE,
                    graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
                )

            # Surgically erase only thin vector underlines sitting directly beneath
            # reflowing hyperlinks so translated links get crisp redrawn underlines.
            if reflowing_link_rects and orig_drawings:
                ul_strips = detect_reflowing_link_underlines(
                    orig_drawings,
                    reflowing_link_rects,
                    page_width=float(page.rect.width),
                )
                ul_safe = subtract_skip_rects(ul_strips, skip_rects_padded, min_dim=0.4)
                if ul_safe:
                    for ulr in ul_safe:
                        page.add_redact_annot(pymupdf.Rect(ulr), fill=False)
                    page.apply_redactions(
                        images=pymupdf.PDF_REDACT_IMAGE_NONE,
                        graphics=getattr(
                            pymupdf,
                            "PDF_REDACT_LINE_ART_REMOVE_IF_TOUCHED",
                            2,
                        ),
                    )

            # Post-redaction integrity assertion on all skipped/unchanged units.
            redaction_missing = verify_post_redaction_integrity(page, unchanged_units)
            if redaction_missing:
                logger.warning(
                    "[vision] post-redaction integrity: %d skipped unit(s) affected on p%d: %s",
                    len(redaction_missing),
                    page.number,
                    "; ".join(redaction_missing[:4]),
                )
    if raster:
        redaction_missing = []

    policy = resolve_layout_policy(layout_mode)

    # Resolve coherent FontFamilyBundle (never mixes Arial Unicode Regular with Arial Bold).
    custom_override = getattr(settings, "VISION_FONT_PATH", "")
    active_bundle = font_bundle
    if active_bundle is None:
        try:
            page_sample = " ".join(
                strip_inline_tags(u.translated or u.text or "")
                for u in active_units[:24]
            )
            emb_bytes = None
            emb_name = None
            if doc is not None and not raster and not custom_override and page_sample.strip():
                emb_hit = extract_compatible_embedded_font(
                    doc, page, page_sample, lang=target_lang
                )
                if emb_hit is not None:
                    emb_bytes, emb_name = emb_hit
            active_bundle = resolve_font_bundle(
                target_lang,
                embedded_font_bytes=emb_bytes,
                embedded_font_name=emb_name,
                sample_text=page_sample,
                custom_font_path=custom_override,
                exists_fn=os.path.exists,
            )
        except Exception:
            active_bundle = FontFamilyBundle(
                family_name="Primary",
                regular=font_path,
                fallback=font_path,
            )

    # Register coherent font faces on demand (regular, bold, italic, bold-italic,
    # condensed, condensed-bold, serif*, mono, and universal fallback).
    _reg_fonts: dict[str, tuple[str, object, object, float, float, float, float, float]] = {}

    # Lazy font insertion sets: keep `pymupdf.Font(fontfile=...)` for measurement
    # and call `target_page.insert_font(...)` ONLY on first actual draw use so huge
    # unused fallback fonts (e.g. 23 MB Arial Unicode.ttf) are never embedded in PDFs!
    _inserted_page_fonts: set[str] = set()
    _inserted_scratch_fonts: set[str] = set()

    def _insert_clean_font(target_page, alias: str, fpath: str) -> None:
        buf = load_clean_ttf_buffer(fpath)
        if buf is not None:
            target_page.insert_font(fontname=alias, fontbuffer=buf)
        else:
            target_page.insert_font(fontname=alias, fontfile=fpath)

    def _ensure_font_inserted(target_page, alias: str, inserted_set: set[str]) -> str:
        if alias in inserted_set:
            return alias
        entry = _reg_fonts.get(alias)
        if entry is not None and entry[0] and os.path.exists(entry[0]):
            try:
                _insert_clean_font(target_page, alias, entry[0])
                inserted_set.add(alias)
                return alias
            except Exception:
                pass
        if "tgt" not in inserted_set:
            tgt_entry = _reg_fonts.get("tgt")
            if tgt_entry is not None and tgt_entry[0] and os.path.exists(tgt_entry[0]):
                _insert_clean_font(target_page, "tgt", tgt_entry[0])
                inserted_set.add("tgt")
        return "tgt"

    def _register_face(
        target_page,
        alias: str,
        fpath: str | None,
        *,
        lh_base: float = 1.38,
        lh_compact: float = 1.18,
    ) -> bool:
        _ = target_page
        if not fpath or not os.path.exists(fpath):
            return False
        try:
            fm = pymupdf.Font(fontfile=fpath)
            w_fn = _text_measurer(fpath)
            f_asc, f_desc = float(fm.ascender), float(fm.descender)
            f_span = max(f_asc - f_desc, 1.12)
            t_min = max(policy.tight_leading_min, f_span + 0.02)
            t_norm = max(lh_base, f_span + 0.06)
            tb_norm = round(t_norm / max(f_asc, 0.70), 4)
            tb_comp = round(min(t_norm, max(lh_compact, t_min)) / max(f_asc, 0.70), 4)
            _reg_fonts[alias] = (fpath, fm, w_fn, f_asc, f_desc, f_span, tb_norm, tb_comp)
            return True
        except Exception:
            return False

    metrics = None
    try:
        metrics = pymupdf.Font(fontfile=font_path)
    except Exception as exc:  # pragma: no cover - depends on the font file
        logger.warning(f"Font metrics unavailable ({exc}); sizes stay approximate")

    try:
        _fm = pymupdf.Font(fontfile=font_path)
        asc, desc = _fm.ascender, _fm.descender
    except Exception:  # pragma: no cover - depends on the font file
        asc, desc = 0.8, -0.2
    span_h = max(asc - desc, 1.15)
    tb_lh = round(max(1.40, span_h + 0.06) / max(asc, 0.70), 4)
    tb_lh_compact = round(
        max(policy.tight_leading_min, min(1.34, span_h + 0.02)) / max(asc, 0.70), 4
    )
    width = _text_measurer(font_path)
    _reg_fonts["tgt"] = (font_path, metrics, width, asc, desc, span_h, tb_lh, tb_lh_compact)

    if active_bundle.bold and active_bundle.bold != font_path:
        _register_face(page, "tgtb", active_bundle.bold, lh_base=1.40, lh_compact=1.18)
    if active_bundle.italic and active_bundle.italic != font_path:
        _register_face(page, "tgti", active_bundle.italic, lh_base=1.38, lh_compact=1.18)
    if active_bundle.bold_italic and active_bundle.bold_italic != font_path:
        _register_face(page, "tgtbi", active_bundle.bold_italic, lh_base=1.40, lh_compact=1.18)
    if policy.allow_condensed and active_bundle.condensed and active_bundle.condensed != font_path:
        _register_face(page, "tgtc", active_bundle.condensed, lh_base=1.36, lh_compact=1.16)
    if (
        policy.allow_condensed
        and active_bundle.condensed_bold
        and active_bundle.condensed_bold != font_path
    ):
        _register_face(page, "tgtcb", active_bundle.condensed_bold, lh_base=1.38, lh_compact=1.16)
    if not raster and not custom_override:
        if active_bundle.serif_regular and active_bundle.serif_regular != font_path:
            _register_face(page, "tgts", active_bundle.serif_regular, lh_base=1.36, lh_compact=1.18)
        if active_bundle.serif_bold and active_bundle.serif_bold != font_path:
            _register_face(page, "tgtsb", active_bundle.serif_bold, lh_base=1.38, lh_compact=1.18)
        if active_bundle.serif_italic and active_bundle.serif_italic != font_path:
            _register_face(page, "tgtsi", active_bundle.serif_italic, lh_base=1.36, lh_compact=1.18)
        if active_bundle.mono and active_bundle.mono != font_path:
            _register_face(page, "tgtm", active_bundle.mono, lh_base=1.32, lh_compact=1.16)
    if active_bundle.fallback and active_bundle.fallback != font_path:
        _register_face(page, "tgtfb", active_bundle.fallback, lh_base=1.40, lh_compact=1.22)

    def _alias_covers(alias: str, txt: str) -> bool:
        entry = _reg_fonts.get(alias)
        if entry is None:
            return False
        fm_a = entry[1]
        if fm_a is None:
            return True
        return all(ch.isspace() or ord(ch) < 32 or fm_a.has_glyph(ord(ch)) for ch in txt)

    def _pick_alias(
        use_b: bool,
        use_s: bool = False,
        use_i: bool = False,
        use_m: bool = False,
        use_c: bool = False,
        txt: str = "",
    ) -> str:
        cands: list[str] = []
        if use_m:
            cands.append("tgtm")
        elif use_s:
            if use_b:
                cands.extend(["tgtsb", "tgts"])
            elif use_i:
                cands.extend(["tgtsi", "tgts"])
            else:
                cands.append("tgts")
        elif use_c:
            if use_b:
                cands.extend(["tgtcb", "tgtc", "tgtb"])
            else:
                cands.append("tgtc")
        else:
            if use_b and use_i:
                cands.extend(["tgtbi", "tgtb", "tgti"])
            elif use_b:
                cands.append("tgtb")
            elif use_i:
                cands.append("tgti")
        cands.extend(["tgt", "tgtfb"])
        for al in cands:
            if al in _reg_fonts and (not txt or _alias_covers(al, txt)):
                return al
        return "tgtfb" if "tgtfb" in _reg_fonts else "tgt"

    def _face_objs(
        use_b: bool,
        use_s: bool = False,
        use_i: bool = False,
        use_m: bool = False,
        use_c: bool = False,
        txt: str = "",
    ):
        al = _pick_alias(use_b, use_s, use_i, use_m, use_c, txt)
        entry = _reg_fonts[al]
        return (al, entry[1], entry[2])

    def _face_metrics(
        use_b: bool,
        compact: bool = False,
        use_s: bool = False,
        use_i: bool = False,
        use_m: bool = False,
        use_c: bool = False,
        txt: str = "",
    ) -> tuple[float, float, float, float, float]:
        al = _pick_alias(use_b, use_s, use_i, use_m, use_c, txt)
        entry = _reg_fonts[al]
        f_asc, f_desc, f_sh, f_tb_n, f_tb_c = entry[3], entry[4], entry[5], entry[6], entry[7]
        f_tb = f_tb_c if compact else f_tb_n
        return (f_asc, f_desc, f_sh, f_tb, round(f_tb * f_asc, 4))

    def _lineheight_for(
        box,
        text_s: str,
        size_s: float,
        rot_s: int = 0,
        bold_s: bool = False,
        tb_lh_override: float | None = None,
        serif_s: bool = False,
        italic_s: bool = False,
        mono_s: bool = False,
        cond_s: bool = False,
    ) -> float:
        eff_tb = (
            tb_lh_override
            if tb_lh_override is not None
            else _face_metrics(bold_s, False, serif_s, italic_s, mono_s, cond_s, text_s)[3]
        )
        if "\n" in text_s:
            return eff_tb
        run_w = box.height if rot_s in (90, 270) else box.width
        _, m_face, w_fn = _face_objs(bold_s, serif_s, italic_s, mono_s, cond_s, text_s)
        est_w = (
            m_face.text_length(text_s, fontsize=size_s)
            if m_face is not None
            else w_fn(text_s, size_s)
        )
        return 1.0 if est_w <= run_w - 1.5 else eff_tb

    # Scratch page: fitting is dry-run here so collisions can be resolved before any ink lands.
    scratch = pymupdf.open()
    try:
        sp = scratch.new_page(width=page.rect.width, height=page.rect.height)

        def dry_fits(
            box,
            text,
            size,
            rotate=0,
            align=0,
            bold=False,
            tb_lh_override=None,
            serif=False,
            italic=False,
            mono=False,
            condensed=False,
        ):
            fn_use, _, _ = _face_objs(bold, serif, italic, mono, condensed, text)
            fn_use = _ensure_font_inserted(sp, fn_use, _inserted_scratch_fonts)
            return sp.insert_textbox(
                box,
                text,
                fontname=fn_use,
                fontsize=size,
                align=align,
                rotate=rotate,
                lineheight=_lineheight_for(
                    box,
                    text,
                    size,
                    rotate,
                    bold,
                    tb_lh_override=tb_lh_override,
                    serif_s=serif,
                    italic_s=italic,
                    mono_s=mono,
                    cond_s=condensed,
                ),
            ) >= 0

        col_limits = (
            {}
            if raster
            else _sibling_column_limits(active_units, bleed, page.rect.width, all_units=units)
        )
        active_rects = [(u, pymupdf.Rect(u.bbox)) for u in active_units]

        # ── fit sizes per unit ───────────────────────────────────────────────
        plans: list[_TypesetPlan] = []
        for u in active_units:
            raw_candidate = (u.translated or u.text).strip()
            if not raw_candidate:
                continue
            rich_tagged = ""
            if (
                not raster
                and getattr(u, "tagged_source", "")
                and has_inline_tags(raw_candidate)
            ):
                rich_tagged = repair_inline_tags(
                    raw_candidate,
                    source_tagged=u.tagged_source,
                    palette=getattr(u, "accent_palette", None) or None,
                )
                raw_text = strip_inline_tags(rich_tagged).replace("\xa0", " ").strip()
            else:
                raw_text = strip_inline_tags(raw_candidate).replace("\xa0", " ").strip()
            if not raw_text:
                continue
            r = pymupdf.Rect(u.bbox)
            explicit_rot = int(getattr(u, "rotate", 0) or 0)
            is_vert_col = bool(u.vertical and r.height > 1.5 * r.width)
            is_stacked_acronym = False
            align = int(getattr(u, "text_align", 0) or 0) if not raster else 0
            text = raw_text
            u_serif = bool(
                getattr(u, "dtp_serif", False)
                and "tgts" in _reg_fonts
                and _alias_covers("tgts", text)
            )
            u_mono = bool(
                getattr(u, "dtp_mono", False)
                and not u_serif
                and "tgtm" in _reg_fonts
                and _alias_covers("tgtm", text)
            )
            u_italic = bool(getattr(u, "dtp_italic", False))
            if u_serif:
                u_bold = bool(
                    getattr(u, "dtp_bold", False)
                    and "tgtsb" in _reg_fonts
                    and _alias_covers("tgtsb", text)
                )
            else:
                u_bold = bool(
                    getattr(u, "dtp_bold", False)
                    and "tgtb" in _reg_fonts
                    and _alias_covers("tgtb", text)
                )
            u_condensed = False
            _, u_metrics, u_width = _face_objs(u_bold, u_serif, u_italic, u_mono, False, text)
            u_asc, u_desc, u_span_h, u_tb_lh, u_lh = _face_metrics(
                u_bold, False, u_serif, u_italic, u_mono, False, text
            )
            _, _, _, u_tb_lh_c, u_lh_c = _face_metrics(
                u_bold, True, u_serif, u_italic, u_mono, False, text
            )

            panel_clamp = (
                None
                if raster
                else _enclosing_panel_bounds(r, filled_panels, page.rect, pad=4.5)
            )
            ext_panels = [] if raster else _external_panel_obstacles(r, filled_panels)
            rule_x_bounds = None if raster else _table_rule_x_bounds(r, h_rules)
            # Do not let a distant half-width table/chart rule from an unrelated section
            # clamp a standalone single-line section heading that has open space to its right
            # (e.g. NAB p2 `Asset quality FY25 v FY24` sitting below a previous chart rule).
            if (
                rule_x_bounds is not None
                and not raster
                and not explicit_rot
                and u.size >= 10.5
                and r.height <= 1.85 * u.size
            ):
                has_row_peer = any(
                    _overlap1d(r.y0, r.y1, ar.y0, ar.y1) > 0.0
                    for au, ar in active_rects
                    if au is not u
                ) or any(
                    _overlap1d(r.y0, r.y1, st.y0, st.y1) > 0.0 for st in static_text_obs
                )
                has_tight_rule = any(
                    (rx0 - 6.0 <= r.x0 and r.x1 <= rx1 + 6.0)
                    and min(abs(ry - r.y0), abs(ry - r.y1)) <= 10.0
                    for ry, rx0, rx1 in h_rules
                    if rx1 - rx0 >= 80.0
                )
                if not has_row_peer and not has_tight_rule:
                    rule_x_bounds = None
            rx0_rot, rx1_rot = r.x0, r.x1

            if explicit_rot in (90, 270):
                rotate = explicit_rot
                align = int(getattr(u, "text_align", 0) or 0)
                other_rects_rot = static_text_obs + [
                    ar for au, ar in active_rects if au is not u
                ]
                y_min_v, y_max_v = _vertical_bounds_from_obstacles(
                    r, r.x0, r.x1, vector_obs, page.rect, _VECTOR_PAD
                )
                y_min_p, y_max_p = _vertical_bounds_from_obstacles(
                    r, r.x0, r.x1, ext_panels, page.rect, _PANEL_EXT_PAD
                )
                y_min_t, y_max_t = _vertical_bounds_from_obstacles(
                    r, r.x0, r.x1, other_rects_rot, page.rect, _COLLIDE_GAP
                )
                extra_y = max(24.0, 0.25 * r.height)
                rot_ymin = max(page.rect.y0 + 4.0, y_min_v, y_min_p, y_min_t, r.y0 - extra_y)
                rot_ymax = min(page.rect.y1 - 4.0, y_max_v, y_max_p, y_max_t, r.y1 + extra_y)
                if panel_clamp is not None:
                    rot_ymin = max(rot_ymin, panel_clamp[1])
                    rot_ymax = min(rot_ymax, panel_clamp[3])
                if align == 1:
                    cy = (r.y0 + r.y1) * 0.5
                    half_h = min(cy - rot_ymin, rot_ymax - cy)
                    if half_h >= r.height * 0.5:
                        rot_ymin, rot_ymax = cy - half_h, cy + half_h
                enc_tab_x0: float | None = None
                enc_tab_x1: float | None = None
                for pr in filled_panels:
                    if (
                        pr.x0 - 2.0 <= r.x0
                        and r.x1 <= pr.x1 + 2.0
                        and pr.y0 - 2.0 <= r.y0
                        and r.y1 <= pr.y1 + 2.0
                    ):
                        vis_pr = pr & page.rect
                        if not vis_pr.is_empty and vis_pr.width >= 8.0:
                            if enc_tab_x0 is None or vis_pr.width < (enc_tab_x1 - enc_tab_x0):
                                enc_tab_x0, enc_tab_x1 = float(vis_pr.x0), float(vis_pr.x1)
                rx0_rot = max(
                    page.rect.x0 + 2.0,
                    (enc_tab_x0 + 1.8) if enc_tab_x0 is not None else (r.x0 - 2.0),
                )
                rx1_rot = min(
                    page.rect.x1 - 2.0,
                    (enc_tab_x1 - 1.8) if enc_tab_x1 is not None else (r.x1 + 2.0),
                )
                if rx1_rot <= rx0_rot + 4.0:
                    rx0_rot = max(page.rect.x0 + 1.0, r.x0 - 1.5)
                    rx1_rot = min(page.rect.x1 - 1.0, r.x1 + 1.5)
                if (
                    r.width >= 1.75 * u.size
                    and "\n" not in text
                    and " " in text
                    and u_width(text, u.size) > r.height * 0.95
                ):
                    rot_words = text.split()
                    if len(rot_words) >= 2:
                        best_k = min(
                            range(1, len(rot_words)),
                            key=lambda k: max(
                                u_width(" ".join(rot_words[:k]), 1.0),
                                u_width(" ".join(rot_words[k:]), 1.0),
                            ),
                        )
                        text = " ".join(rot_words[:best_k]) + "\n" + " ".join(rot_words[best_k:])
                box = pymupdf.Rect(
                    rx0_rot,
                    rot_ymin,
                    rx1_rot,
                    max(rot_ymin + 4.0, rot_ymax),
                )
            # Short uppercase ASCII acronyms in vertical slots (e.g. "API", "SSO",
            # "VM") read naturally stacked upright ("A\nP\nI") rather than rotated
            # 270° sideways inside a 6pt column.
            elif (
                is_vert_col
                and 2 <= len(raw_text) <= 3
                and raw_text.isascii()
                and raw_text.isupper()
            ):
                n_chars = len(raw_text)
                text = "\n".join(raw_text)
                rotate = 0
                align = 1
                is_stacked_acronym = True
                cx = (r.x0 + r.x1) * 0.5
                est_size = min(u.size, (r.height * (1.0 + bleed)) / max(1.0, n_chars * u_lh))
                half_w = max(r.width * 0.5 + 1.0, est_size * 0.55 + 1.5)
                box = pymupdf.Rect(
                    max(page.rect.x0, cx - half_w),
                    max(page.rect.y0, r.y0 - 1.5),
                    min(page.rect.x1, cx + half_w),
                    min(r.y1 + bleed * r.height, page.rect.y1),
                )
            elif is_vert_col:
                rotate = 270
                box = pymupdf.Rect(
                    r.x0 - 1,
                    r.y0 - 1,
                    r.x1 + 1,
                    min(r.y1 + bleed * r.height, page.rect.y1),
                )
            else:
                rotate = 0
                other_active = [ar for au, ar in active_rects if au is not u]
                if not raster and align == 1 and r.width <= 80.0:
                    cx = (r.x0 + r.x1) * 0.5
                    half_des = max(r.width * (1.0 + bleed) * 0.5, r.width * 0.5 + 5.0)
                    right_ceil = panel_clamp[2] if panel_clamp is not None else page.rect.x1 - 12.0
                    left_floor = panel_clamp[0] if panel_clamp is not None else page.rect.x0 + 12.0
                    if rule_x_bounds is not None:
                        left_floor = max(left_floor, rule_x_bounds[0])
                        right_ceil = min(right_ceil, rule_x_bounds[1])
                    cand_x1 = min(cx + half_des, right_ceil)
                    cand_x1 = _clamp_x1_to_obstacles(
                        cand_x1, r, r.y0 - 1, r.y1 + 1, vector_obs, _VECTOR_PAD
                    )
                    cand_x1 = _clamp_x1_to_obstacles(
                        cand_x1, r, r.y0 - 1, r.y1 + 1, ext_panels, _PANEL_EXT_PAD
                    )
                    cand_x1 = _clamp_x1_to_obstacles(
                        cand_x1, r, r.y0 - 1, r.y1 + 1, static_text_obs, _H_COLLIDE_GAP
                    )
                    cand_x1 = _clamp_x1_to_obstacles(
                        cand_x1, r, r.y0 - 1, r.y1 + 1, other_active, _H_COLLIDE_GAP
                    )
                    cand_x0 = max(cx - half_des, left_floor)
                    cand_x0 = _clamp_x0_to_obstacles(
                        cand_x0, r, r.y0 - 1, r.y1 + 1, vector_obs, _VECTOR_PAD
                    )
                    cand_x0 = _clamp_x0_to_obstacles(
                        cand_x0, r, r.y0 - 1, r.y1 + 1, ext_panels, _PANEL_EXT_PAD
                    )
                    cand_x0 = _clamp_x0_to_obstacles(
                        cand_x0, r, r.y0 - 1, r.y1 + 1, static_text_obs, _H_COLLIDE_GAP
                    )
                    cand_x0 = _clamp_x0_to_obstacles(
                        cand_x0, r, r.y0 - 1, r.y1 + 1, other_active, _H_COLLIDE_GAP
                    )
                    half_sym = min(cand_x1 - cx, cx - cand_x0)
                    if half_sym >= r.width * 0.45:
                        cand_x0, cand_x1 = cx - half_sym, cx + half_sym
                else:
                    toc_du = _toc_dots_right_of(u)
                    raw_right = max(r.x1 + bleed * r.width, col_limits.get(id(u), r.x1))
                    if toc_du is not None:
                        raw_right = max(raw_right, toc_du.bbox[2] - 3.5)
                    elif (
                        not raster
                        and getattr(u, "hanging_indent", 0.0) > 0.0
                        and r.x0 <= 95.0
                        and id(u) not in col_limits
                        and r.x1 <= page.rect.x1 - 20.0
                    ):
                        raw_right = max(raw_right, page.rect.x1 - 20.0)
                    cand_x1 = min(
                        raw_right,
                        panel_clamp[2] if panel_clamp is not None else page.rect.x1,
                    )
                    if toc_du is not None:
                        cand_x1 = min(cand_x1, page.rect.x1 - 20.0)
                    elif not raster and align == 2 and r.width <= 80.0:
                        cand_x1 = min(cand_x1, r.x1 + 3.0)
                    elif (
                        not raster
                        and r.height > 1.8 * u.size
                        and r.width > 160.0
                        and r.x1 <= page.rect.x1 - 20.0
                    ):
                        cand_x1 = min(cand_x1, r.x1 + 8.0, page.rect.x1 - 20.0)
                    elif (
                        not raster
                        and r.height > 1.8 * u.size
                        and r.width > 120.0
                        and r.x1 <= page.rect.x1 - 20.0
                    ):
                        cand_x1 = min(cand_x1, r.x1 + 18.0, page.rect.x1 - 20.0)
                    elif not raster and r.x1 <= page.rect.x1 - 20.0:
                        cand_x1 = min(cand_x1, page.rect.x1 - 20.0)
                    if rule_x_bounds is not None and r.x1 <= rule_x_bounds[1] + 2.0:
                        cand_x1 = min(cand_x1, rule_x_bounds[1])
                    cand_x1 = _clamp_x1_to_obstacles(
                        cand_x1, r, r.y0 - 1, r.y1 + 1, vector_obs, _VECTOR_PAD
                    )
                    cand_x1 = _clamp_x1_to_obstacles(
                        cand_x1, r, r.y0 - 1, r.y1 + 1, ext_panels, _PANEL_EXT_PAD
                    )
                    cand_x1 = _clamp_x1_to_obstacles(
                        cand_x1, r, r.y0 - 1, r.y1 + 1, static_text_obs, _H_COLLIDE_GAP
                    )
                    cand_x1 = _clamp_x1_to_obstacles(
                        cand_x1, r, r.y0 - 1, r.y1 + 1, other_active, _H_COLLIDE_GAP
                    )
                    cand_x0 = r.x0
                    desired_w = r.width * (1.0 + bleed)
                    shortfall_w = desired_w - (cand_x1 - r.x0)
                    is_right_running_hdr = (
                        not raster
                        and r.y1 <= 0.085 * page.rect.height
                        and r.x0 >= 0.42 * page.rect.width
                        and r.height <= 1.75 * u.size
                        and u_width(text, u.size) > (cand_x1 - r.x0 - 1.5)
                    )
                    if is_right_running_hdr:
                        left_floor_h = (
                            panel_clamp[0]
                            if panel_clamp is not None
                            else page.rect.x0 + 36.0
                        )
                        need_hdr_w = u_width(text, u.size) + 4.0
                        try_hx0 = max(
                            left_floor_h,
                            cand_x1 - need_hdr_w,
                            r.x0 - 180.0,
                        )
                        try_hx0 = _clamp_x0_to_obstacles(
                            try_hx0, r, r.y0 - 1, r.y1 + 1, vector_obs, _VECTOR_PAD
                        )
                        try_hx0 = _clamp_x0_to_obstacles(
                            try_hx0, r, r.y0 - 1, r.y1 + 1, ext_panels, _PANEL_EXT_PAD
                        )
                        try_hx0 = _clamp_x0_to_obstacles(
                            try_hx0, r, r.y0 - 1, r.y1 + 1, static_text_obs, 8.0
                        )
                        try_hx0 = _clamp_x0_to_obstacles(
                            try_hx0, r, r.y0 - 1, r.y1 + 1, other_active, 8.0
                        )
                        if try_hx0 < cand_x0 - 1.0:
                            cand_x0 = try_hx0
                            align = 2
                    elif (
                        not raster
                        and r.width <= 95.0
                        and (
                            align == 2
                            or (
                                shortfall_w > 0.5
                                and u_width(text, u.size) > (cand_x1 - r.x0 - 1.5)
                            )
                        )
                        and id(u) not in col_limits
                        and not text.lstrip().startswith(_BULLET_PREFIXES)
                        and not _has_left_bullet_marker(u, units)
                    ):
                        left_floor = panel_clamp[0] if panel_clamp is not None else page.rect.x0
                        if rule_x_bounds is not None and r.x0 >= rule_x_bounds[0] - 2.0:
                            left_floor = max(left_floor, rule_x_bounds[0])
                        borrow_w = max(shortfall_w, 0.35 * r.width if align == 2 else 0.0)
                        try_x0 = max(left_floor, r.x0 - min(borrow_w, 42.0))
                        try_x0 = _clamp_x0_to_obstacles(
                            try_x0, r, r.y0 - 1, r.y1 + 1, vector_obs, _VECTOR_PAD
                        )
                        try_x0 = _clamp_x0_to_obstacles(
                            try_x0, r, r.y0 - 1, r.y1 + 1, ext_panels, _PANEL_EXT_PAD
                        )
                        try_x0 = _clamp_x0_to_obstacles(
                            try_x0, r, r.y0 - 1, r.y1 + 1, static_text_obs, _H_COLLIDE_GAP
                        )
                        try_x0 = _clamp_x0_to_obstacles(
                            try_x0, r, r.y0 - 1, r.y1 + 1, other_active, _H_COLLIDE_GAP
                        )
                        if try_x0 < cand_x0:
                            cand_x0 = try_x0
                # Tier 1: Alignment-Aware Whitespace Borrowing in publish/reflow modes
                # lets short headings/diagram titles (e.g. `構成案` 14pt) borrow open
                # unobstructed whitespace before shrinking or wrapping prematurely.
                if (
                    not raster
                    and policy.allow_whitespace_borrow
                    and not is_right_running_hdr
                    and toc_du is None
                    and getattr(u, "hanging_indent", 0.0) <= 0.0
                ):
                    inferred_align = infer_unit_alignment(
                        r,
                        panel_clamp,
                        page.rect,
                        existing_align=align,
                        is_single_line=(r.height <= 1.75 * u.size),
                        sibling_rects=other_active + static_text_obs,
                    )
                    t1_x0, t1_x1 = compute_tier1_borrowed_x(
                        r,
                        align=inferred_align,
                        text_width_at_src=u_width(text, u.size),
                        bleed=bleed,
                        page_rect=page.rect,
                        panel_clamp=panel_clamp,
                        rule_x_bounds=rule_x_bounds,
                        col_limit=col_limits.get(id(u)),
                        vector_obs=vector_obs,
                        ext_panels=ext_panels,
                        static_text_obs=static_text_obs,
                        other_active=other_active,
                        layout_mode=layout_mode,
                        vec_pad=_VECTOR_PAD,
                        panel_pad=_PANEL_EXT_PAD,
                        h_gap=_H_COLLIDE_GAP,
                        is_multiline_prose=(r.height > 1.8 * u.size and r.width > 140.0),
                    )
                    if inferred_align == 0:
                        if t1_x1 > cand_x1 + 0.5:
                            cand_x1 = t1_x1
                        elif t1_x1 < cand_x1 - 0.5 and t1_x1 >= r.x1:
                            cand_x1 = t1_x1
                        if t1_x0 < cand_x0 - 0.5:
                            cand_x0 = t1_x0
                    elif inferred_align == 1 and (t1_x1 - t1_x0) > (cand_x1 - cand_x0) + 1.0:
                        cand_x0, cand_x1 = t1_x0, t1_x1
                        align = 1
                    elif inferred_align == 2 and t1_x0 < cand_x0 - 0.5:
                        cand_x0 = t1_x0
                        align = 2
                box = pymupdf.Rect(cand_x0, r.y0 - 1, cand_x1, r.y1 + 1)

            hang_marker = ""
            hang_body = ""
            if (
                not raster
                and not rotate
                and not is_stacked_acronym
                and align == 0
                and getattr(u, "hanging_indent", 0.0) > 0.0
            ):
                m_fn = _LEADING_FN_PREFIX_RE.match(text)
                if m_fn is not None and m_fn.group(2).strip():
                    hang_marker = m_fn.group(1)
                    hang_body = m_fn.group(2).strip()

            size = u.size
            word_max_size: float | None = None
            if u_metrics is not None and raster:
                width_at_1pt = u_metrics.text_length(text, fontsize=1) or 1
                # Without this a 156pt-tall drop-zone box rendered its caption at
                # 125pt, straight across the page.
                size = max(4.0, min(size, box.width / width_at_1pt))
            elif u_metrics is not None and (not is_stacked_acronym or rotate in (90, 270)):
                # Path A: never let a single word exceed its line - insert_textbox
                # splits it mid-token instead of failing, which no shrink loop can
                # detect after the fact.
                words = (hang_body if hang_marker else text).split()
                if words:
                    longest = max(u_metrics.text_length(w, fontsize=1) for w in words)
                    eff_run = (
                        box.height
                        if rotate
                        else max(
                            8.0,
                            box.width - (float(u.hanging_indent) if hang_marker else 0.0),
                        )
                    )
                    if longest > 0:
                        word_max_size = max(3.8, eff_run / longest)
                        if size > word_max_size:
                            size = word_max_size

            # Ensure box height covers at least one line's ascender+descender for
            # horizontal non-stacked units (clamped to vertical obstacles so tightly
            # stacked lines do not intrude into neighbours).
            other_rects = static_text_obs + [
                ar for au, ar in active_rects if au is not u
            ]
            y_min_vec, y_max_vec = _vertical_bounds_from_obstacles(
                r, box.x0, box.x1, vector_obs, page.rect, _VECTOR_PAD
            )
            y_min_pan, y_max_pan = _vertical_bounds_from_obstacles(
                r, box.x0, box.x1, ext_panels, page.rect, _PANEL_EXT_PAD
            )
            y_min_txt, y_max_txt = (
                _vertical_bounds_from_obstacles(
                    r, box.x0, box.x1, other_rects, page.rect, _COLLIDE_GAP * 0.5
                )
                if raster
                else _vertical_text_bounds(
                    r, box.x0, box.x1, other_rects, page.rect, u.size
                )
            )
            y_min_bound = max(y_min_vec, y_min_pan, y_min_txt)
            y_max_bound = min(y_max_vec, y_max_pan, y_max_txt)
            if panel_clamp is not None:
                y_min_bound = max(y_min_bound, panel_clamp[1])
                y_max_bound = min(y_max_bound, panel_clamp[3])

            has_tight_static_below = False
            has_top_rule_nudge = False
            if not raster and not rotate and not is_stacked_acronym:
                # Guard 1: Skipped static text immediately below whose top intrudes into
                # this unit's source descender bbox (e.g. NAB p1 skipped '2025' under title).
                for st in static_text_obs:
                    if _overlap1d(box.x0, box.x1, st.x0, st.x1) <= 2.0:
                        continue
                    if (
                        r.y0 + 0.45 * r.height <= st.y0 < r.y1 - 0.5
                        and st.y1 > r.y1 + 2.0
                    ):
                        tight_ceil = st.y0 - 0.6
                        if tight_ceil > y_min_bound + max(6.0, size * 0.75):
                            y_max_bound = min(y_max_bound, tight_ceil)
                            has_tight_static_below = True
                # Guard 2: Thin horizontal table/divider rules grazing the top/bottom
                # ascender/descender fringe (e.g. NAB p6 rule y=399.4 grazing row y0=398.6).
                need_min_h_rule = size * u_span_h + 0.4
                for obs in vector_obs:
                    if obs.height > 2.2 or obs.width < 30.0:
                        continue
                    if _overlap1d(box.x0, box.x1, obs.x0, obs.x1) <= 4.0:
                        continue
                    if r.y0 - 1.5 <= obs.y1 <= r.y0 + 0.25 * r.height:
                        rule_floor_y = obs.y1 + 0.8
                        if rule_floor_y + need_min_h_rule <= y_max_bound + 0.8:
                            if rule_floor_y > y_min_bound:
                                y_min_bound = rule_floor_y
                                has_top_rule_nudge = True
                    elif r.y1 - 0.25 * r.height <= obs.y0 <= r.y1 + 1.5:
                        rule_ceil_y = obs.y0 - 0.8
                        if rule_ceil_y - need_min_h_rule >= y_min_bound - 0.8:
                            y_max_bound = min(y_max_bound, rule_ceil_y)

            if not rotate and not is_stacked_acronym:
                if not raster and getattr(u, "src_baseline_y", 0.0) > 0.0:
                    new_y0 = max(
                        y_min_bound,
                        min(u.src_baseline_y - u_asc * size, y_max_bound - 1.0),
                    )
                    est_src_lines = max(1, round(r.height / max(4.0, u.size * 1.18)))
                    lead_y1 = (
                        new_y0
                        + ((est_src_lines - 1) * u_lh + u_span_h) * size
                        + 1.0
                    )
                    clamped_y1 = (
                        min(box.y1, y_max_bound)
                        if has_tight_static_below
                        else min(box.y1, max(r.y1, y_max_bound))
                    )
                    new_y1 = min(
                        y_max_bound,
                        max(clamped_y1, min(lead_y1, r.y1 + 1.0 + 1.35 * u.size)),
                    )
                    min_h = size * u_span_h + 0.5
                    rem = min_h - (new_y1 - new_y0)
                    if rem > 0:
                        new_y1 = min(y_max_bound, new_y1 + rem)
                    rem = min_h - (new_y1 - new_y0)
                    if rem > 0:
                        new_y0 = max(y_min_bound, new_y0 - rem)
                    box = pymupdf.Rect(box.x0, new_y0, box.x1, max(new_y0 + 1.0, new_y1))
                else:
                    clamped_y0 = (
                        max(box.y0, y_min_bound)
                        if has_top_rule_nudge
                        else max(box.y0, min(r.y0, y_min_bound))
                    )
                    clamped_y1 = (
                        min(box.y1, y_max_bound)
                        if has_tight_static_below
                        else min(box.y1, max(r.y1, y_max_bound))
                    )
                    if clamped_y1 > clamped_y0 + 1.0:
                        box = pymupdf.Rect(box.x0, clamped_y0, box.x1, clamped_y1)
                    min_h = size * u_span_h + 0.5
                    if box.height < min_h:
                        half_extra = (min_h - box.height) * 0.5
                        new_y0 = max(y_min_bound, box.y0 - half_extra)
                        new_y1 = min(y_max_bound, box.y1 + half_extra)
                        # If clamped on one side, borrow remaining room on the other
                        rem = min_h - (new_y1 - new_y0)
                        if rem > 0:
                            new_y1 = min(y_max_bound, new_y1 + rem)
                        rem = min_h - (new_y1 - new_y0)
                        if rem > 0:
                            new_y0 = max(y_min_bound, new_y0 - rem)
                        box = pymupdf.Rect(
                            box.x0, new_y0, box.x1, max(new_y0 + 1.0, new_y1)
                        )

            def _fits_unit_at(
                b_rect, s_try: float, tb_ov: float, lh_val: float
            ) -> tuple[bool, list[str] | None, float]:
                if hang_marker:
                    hdx_u = max(
                        float(getattr(u, "hanging_indent", 0.0) or 0.0),
                        u_width(hang_marker + " ", s_try),
                    )
                    bw_u = b_rect.width - hdx_u
                    if bw_u < max(10.0, 2.0 * s_try):
                        return (False, None, 0.0)
                    if u_metrics is not None:
                        b_words = hang_body.split()
                        if b_words and max(
                            u_metrics.text_length(w, fontsize=s_try) for w in b_words
                        ) > bw_u:
                            return (False, None, 0.0)
                    b_lns = _wrap_text(hang_body, bw_u, s_try, u_width)
                    if max((u_width(ln, s_try) for ln in b_lns), default=0.0) > bw_u + 0.3:
                        return (False, None, 0.0)
                    nh_u = (
                        u_span_h
                        if len(b_lns) <= 1
                        else ((len(b_lns) - 1) * lh_val + u_span_h)
                    ) * s_try
                    if nh_u > b_rect.height + 0.6:
                        return (False, None, 0.0)
                    return (True, b_lns, hdx_u)
                return (
                    dry_fits(
                        b_rect,
                        text,
                        s_try,
                        rotate,
                        align,
                        u_bold,
                        tb_lh_override=tb_ov,
                        serif=u_serif,
                    ),
                    None,
                    0.0,
                )

            floor = (
                min(min_scale * size, max(3.8, u.size * 0.35))
                if rotate in (90, 270)
                else min_scale * size
            )
            active_tb_lh = u_tb_lh
            active_lh = u_lh
            cand_size = size
            fitted = False
            fit_lines: list[str] | None = None
            fit_hdx = 0.0
            while cand_size > floor:
                ok_f, flns, fhdx = _fits_unit_at(box, cand_size, u_tb_lh, u_lh)
                if ok_f:
                    fitted = True
                    fit_lines, fit_hdx = flns, fhdx
                    break
                cand_size -= 0.4
            if not fitted:
                ok_f, flns, fhdx = _fits_unit_at(box, floor, u_tb_lh, u_lh)
                if ok_f:
                    cand_size = floor
                    fitted = True
                    fit_lines, fit_hdx = flns, fhdx

            comfort_thresh = max(floor, min(_SIZE_FLOOR, u.size * 0.88))
            if (
                not rotate
                and u_tb_lh_c < u_tb_lh
                and (not fitted or cand_size < comfort_thresh)
            ):
                c_try = size
                c_stop = (cand_size + 0.25) if fitted else floor
                while c_try > c_stop:
                    ok_c, flns_c, fhdx_c = _fits_unit_at(box, c_try, u_tb_lh_c, u_lh_c)
                    if ok_c:
                        cand_size = c_try
                        fitted = True
                        fit_lines, fit_hdx = flns_c, fhdx_c
                        active_tb_lh = u_tb_lh_c
                        active_lh = u_lh_c
                        break
                    c_try -= 0.4
                if not fitted:
                    ok_c, flns_c, fhdx_c = _fits_unit_at(box, floor, u_tb_lh_c, u_lh_c)
                    if ok_c:
                        cand_size = floor
                        fitted = True
                        fit_lines, fit_hdx = flns_c, fhdx_c
                        active_tb_lh = u_tb_lh_c
                        active_lh = u_lh_c

            if fitted and explicit_rot in (90, 270) and rx1_rot > rx0_rot + 4.0:
                rot_lines_drawn = _wrap_text(text, box.height, cand_size, u_width)
                n_rl = max(1, len(rot_lines_drawn))
                used_x_w = (
                    (u_span_h * cand_size)
                    if n_rl <= 1
                    else (((n_rl - 1) * active_lh + u_span_h) * cand_size)
                )
                if used_x_w + 1.5 < (rx1_rot - rx0_rot):
                    tab_cx = 0.5 * (rx0_rot + rx1_rot)
                    if rotate == 270:
                        x1_c = min(rx1_rot, max(rx0_rot + used_x_w, tab_cx + 0.5 * used_x_w))
                        x0_c = max(rx0_rot, x1_c - used_x_w - 2.4)
                    else:
                        x0_c = max(rx0_rot, min(rx1_rot - used_x_w, tab_cx - 0.5 * used_x_w))
                        x1_c = min(rx1_rot, x0_c + used_x_w + 2.4)
                    centered_box = pymupdf.Rect(x0_c, box.y0, x1_c, box.y1)
                    if dry_fits(
                        centered_box,
                        text,
                        cand_size,
                        rotate,
                        align,
                        u_bold,
                        tb_lh_override=active_tb_lh,
                        serif=u_serif,
                    ):
                        box = centered_box

            # Tier 3a: Micro-Typography Adaptation — try matched Condensed/Narrow face
            # when text expands <= condensed_max_expansion before shrinking below 0.88x.
            if (
                not rotate
                and not is_stacked_acronym
                and not u_serif
                and not u_mono
                and not rich_tagged
                and policy.allow_condensed
                and (not fitted or cand_size < u.size * 0.88)
            ):
                c_alias = "tgtcb" if (u_bold and "tgtcb" in _reg_fonts) else "tgtc"
                if c_alias in _reg_fonts and _alias_covers(c_alias, text):
                    _, c_met, c_wfn = _face_objs(u_bold, False, False, False, True, text)
                    if c_wfn(text, size) <= box.width * policy.condensed_max_expansion:
                        c_asc_m, c_desc_m, c_sh_m, c_tb_m, c_lh_m = _face_metrics(
                            u_bold, False, False, False, False, True, text
                        )
                        cs_try = size
                        cs_stop = (cand_size + 0.35) if fitted else floor
                        while cs_try > cs_stop:
                            if dry_fits(
                                box,
                                text,
                                cs_try,
                                rotate,
                                align,
                                u_bold,
                                tb_lh_override=c_tb_m,
                                serif=False,
                                italic=False,
                                mono=False,
                                condensed=True,
                            ):
                                cand_size = cs_try
                                fitted = True
                                u_condensed = True
                                u_metrics, u_width = c_met, c_wfn
                                u_asc, u_desc, u_span_h = c_asc_m, c_desc_m, c_sh_m
                                active_tb_lh, active_lh = c_tb_m, c_lh_m
                                break
                            cs_try -= 0.4

            # Tier 2: Obstacle-Aware Balanced DP Wrapping — when a 1-line label expands
            # into multi-word target text and would shrink below the publishing floor
            # (`0.75x` headings/body, `0.65x` dense labels in publish mode), wrap onto
            # 2-3 balanced lines FIRST while re-checking curved Bézier ovals, rounded
            # boxes, dashed frames, arrows & table rules at the ACTUAL wrapped height!
            unit_legibility_floor = min(_SIZE_FLOOR, u.size)
            _est_pub_ratio = (
                policy.heading_floor_ratio
                if u.size >= 12.0
                else (policy.body_floor_ratio if r.width >= 140.0 else policy.label_floor_ratio)
            )
            pub_wrap_trigger = (
                max(unit_legibility_floor, u.size * _est_pub_ratio)
                if policy.allow_whitespace_borrow
                else unit_legibility_floor
            )
            wrap_floor = max(floor, min(5.5, u.size * 0.85))
            if (
                not rotate
                and not is_stacked_acronym
                and (not fitted or cand_size < pub_wrap_trigger)
                and " " in text
                and y_max_bound - y_min_bound >= 2.0 * wrap_floor * u_lh + 0.5
            ):
                wrap_x0 = box.x0
                if (
                    not raster
                    and r.width <= 95.0
                    and box.x0 > page.rect.x0 + 4.0
                    and id(u) not in col_limits
                    and not text.lstrip().startswith(_BULLET_PREFIXES)
                    and not _has_left_bullet_marker(u, units)
                ):
                    lf_wrap = panel_clamp[0] if panel_clamp is not None else page.rect.x0 + 3.0
                    if rule_x_bounds is not None and r.x0 >= rule_x_bounds[0] - 2.0:
                        lf_wrap = max(lf_wrap, rule_x_bounds[0])
                    tx0 = max(lf_wrap, r.x0 - min(0.5 * r.width, 18.0))
                    tx0 = _clamp_x0_to_obstacles(
                        tx0, r, r.y0 - 1, r.y1 + 1, vector_obs, _VECTOR_PAD
                    )
                    tx0 = _clamp_x0_to_obstacles(
                        tx0, r, r.y0 - 1, r.y1 + 1, ext_panels, _PANEL_EXT_PAD
                    )
                    tx0 = _clamp_x0_to_obstacles(
                        tx0, r, r.y0 - 1, r.y1 + 1, static_text_obs, _H_COLLIDE_GAP
                    )
                    tx0 = _clamp_x0_to_obstacles(
                        tx0,
                        r,
                        r.y0 - 1,
                        r.y1 + 1,
                        [ar for au, ar in active_rects if au is not u],
                        _H_COLLIDE_GAP,
                    )
                    if tx0 < wrap_x0 - 0.5:
                        wrap_x0 = tx0
                        if u_metrics is not None:
                            w_words = (hang_body if hang_marker else text).split()
                            if w_words:
                                w_longest = max(
                                    u_metrics.text_length(w, fontsize=1) for w in w_words
                                )
                                if w_longest > 0:
                                    eff_wr = max(
                                        8.0,
                                        (box.x1 - wrap_x0)
                                        - (float(u.hanging_indent) if hang_marker else 0.0),
                                    )
                                    word_max_size = max(3.8, eff_wr / w_longest)
                wrap_start = min(
                    max(size, unit_legibility_floor),
                    max(wrap_floor, u.size * (0.95 if policy.allow_whitespace_borrow else 0.90)),
                )
                if word_max_size is not None:
                    wrap_start = min(wrap_start, word_max_size)
                prefer_two_lines = r.height <= 1.6 * u.size
                two_line_floor = max(wrap_floor, u.size * 0.68)
                src_already_hit_vec = (
                    (not raster) and rect_hits_vector_obstacle(r, vector_obs, inset_y=0.06)
                )
                mult_passes = (
                    [((2.30,), two_line_floor), ((2.30, 3.35), wrap_floor)]
                    if prefer_two_lines
                    else [((2.30, 3.35), wrap_floor)]
                )
                wrap_improved = False
                min_gain = (cand_size + 0.5) if fitted else 0.0
                for mults, pass_floor in mult_passes:
                    wrap_try = wrap_start
                    stop_floor = max(pass_floor, min_gain)
                    while wrap_try >= stop_floor - 1e-9:
                        for line_mult in mults:
                            need_h = line_mult * wrap_try * u_lh + 0.8
                            if need_h > (y_max_bound - y_min_bound) + 0.5:
                                continue
                            cand_y0 = box.y0
                            cand_y1 = min(y_max_bound, cand_y0 + need_h)
                            shortfall = need_h - (cand_y1 - cand_y0)
                            if shortfall > 0:
                                cand_y0 = max(y_min_bound, cand_y0 - shortfall)
                            # Re-check curved ovals, rounded rects, arrows & table rules
                            # across the ACTUAL wrapped vertical height [cand_y0, cand_y1]!
                            if not raster:
                                safe_wx0, safe_wx1 = obstacle_safe_x_for_band(
                                    r,
                                    wrap_x0,
                                    box.x1,
                                    cand_y0,
                                    cand_y1,
                                    vector_obs,
                                    ext_panels,
                                    other_rects,
                                    vec_pad=_VECTOR_PAD,
                                    panel_pad=_PANEL_EXT_PAD,
                                    txt_pad=_H_COLLIDE_GAP,
                                )
                            else:
                                safe_wx0, safe_wx1 = wrap_x0, box.x1
                            cand_box = pymupdf.Rect(
                                safe_wx0, cand_y0, safe_wx1, max(cand_y0 + 1.0, cand_y1)
                            )
                            if (
                                not raster
                                and not src_already_hit_vec
                                and rect_hits_vector_obstacle(cand_box, vector_obs, inset_y=0.06)
                            ):
                                continue
                            if policy.allow_dp_wrap and not hang_marker:
                                # Never split a single word mid-token when wrapping!
                                dp_words = text.split()
                                if dp_words and max(
                                    u_width(w_tok, wrap_try) for w_tok in dp_words
                                ) > cand_box.width - 0.15:
                                    continue
                                dp_lns = dp_balanced_wrap(text, cand_box.width, wrap_try, u_width)
                                dp_h = (
                                    u_span_h
                                    if len(dp_lns) <= 1
                                    else ((len(dp_lns) - 1) * u_lh + u_span_h)
                                ) * wrap_try
                                dp_max_w = max((u_width(ln, wrap_try) for ln in dp_lns), default=0.0)
                                ok_w = (
                                    dp_max_w <= cand_box.width + 0.3
                                    and dp_h <= cand_box.height + 0.6
                                )
                                if ok_w and not raster and not src_already_hit_vec:
                                    actual_draw_r = pymupdf.Rect(
                                        cand_box.x0,
                                        cand_box.y0,
                                        min(cand_box.x1, cand_box.x0 + dp_max_w),
                                        cand_box.y0 + dp_h,
                                    )
                                    if rect_hits_vector_obstacle(actual_draw_r, vector_obs, inset_y=0.06):
                                        ok_w = False
                                flns_w, fhdx_w = (dp_lns, 0.0) if ok_w else (None, 0.0)
                            else:
                                ok_w, flns_w, fhdx_w = _fits_unit_at(
                                    cand_box, wrap_try, u_tb_lh, u_lh
                                )
                            if ok_w:
                                box = cand_box
                                cand_size = wrap_try
                                fitted = True
                                wrap_improved = True
                                fit_lines, fit_hdx = flns_w, fhdx_w
                                active_tb_lh = u_tb_lh
                                active_lh = u_lh
                                break
                        if wrap_improved:
                            break
                        wrap_try -= 0.4
                    if wrap_improved:
                        break

            # Lock Line-0 baseline to exact source baseline after cand_size is finalized
            # so shrunk 1-line table labels, chart ticks, and bullets never float upward.
            if (
                fitted
                and not raster
                and not rotate
                and not is_stacked_acronym
                and getattr(u, "src_baseline_y", 0.0) > 0.0
            ):
                snap_slack = 0.0 if has_tight_static_below else 0.8
                snap_y0 = max(
                    y_min_bound if has_top_rule_nudge else (r.y0 - 0.8),
                    u.src_baseline_y - u_asc * cand_size,
                )
                if snap_y0 >= y_min_bound - (0.0 if has_top_rule_nudge else 0.5):
                    if fit_lines is not None:
                        nh_s = (
                            u_span_h
                            if len(fit_lines) <= 1
                            else ((len(fit_lines) - 1) * active_lh + u_span_h)
                        ) * cand_size + 0.6
                        if snap_y0 + nh_s <= y_max_bound + snap_slack:
                            box = pymupdf.Rect(
                                box.x0,
                                snap_y0,
                                box.x1,
                                max(snap_y0 + nh_s, min(y_max_bound + snap_slack, snap_y0 + box.height)),
                            )
                    elif (
                        "\n" not in text
                        and _lineheight_for(
                            box,
                            text,
                            cand_size,
                            0,
                            u_bold,
                            tb_lh_override=active_tb_lh,
                            serif_s=u_serif,
                        )
                        == 1.0
                        and snap_y0 + u_span_h * cand_size <= y_max_bound + snap_slack
                    ):
                        snap_h = max(u_span_h * cand_size + 0.8, box.height)
                        snap_box = pymupdf.Rect(
                            box.x0,
                            snap_y0,
                            box.x1,
                            max(
                                snap_y0 + u_span_h * cand_size + 0.8,
                                min(y_max_bound + snap_slack, snap_y0 + snap_h),
                            ),
                        )
                        if dry_fits(
                            snap_box,
                            text,
                            cand_size,
                            0,
                            align,
                            u_bold,
                            tb_lh_override=active_tb_lh,
                            serif=u_serif,
                        ):
                            box = snap_box

            plan = _TypesetPlan(
                u,
                text,
                r,
                pymupdf.Rect(box),
                cand_size if fitted else floor,
                align=align,
                stacked_acronym=is_stacked_acronym,
                bold=u_bold,
                italic=u_italic,
                serif=u_serif,
                mono=u_mono,
                condensed=u_condensed,
                rich_tagged=rich_tagged,
                y_min_bound=y_min_bound,
                y_max_bound=y_max_bound,
                asc=u_asc,
                desc=u_desc,
                span_h=u_span_h,
                tb_lh=active_tb_lh,
                lh_step=active_lh,
                hang_dx=fit_hdx,
                hang_marker=hang_marker,
            )
            if fit_lines is not None and (hang_marker or (policy.allow_dp_wrap and len(fit_lines) > 1)):
                plan.lines = fit_lines
                plan.manual = True
            plan.fitted = fitted
            plan.rotate = rotate
            if not fitted:
                plan.baseline_drawn = _fits_unit_at(
                    box, floor, active_tb_lh, active_lh
                )[0]
            plans.append(plan)

        def _w_for(p: _TypesetPlan):
            return _face_objs(p.bold, p.serif, p.italic, p.mono, p.condensed, p.text)[2]

        def _fn_for(p: _TypesetPlan) -> str:
            return _face_objs(p.bold, p.serif, p.italic, p.mono, p.condensed, p.text)[0]

        def _wrap_plan_lines(
            p: _TypesetPlan, avail_w: float, s_val: float, pw_fn=None
        ) -> tuple[list[str], float]:
            pw_use = _w_for(p) if pw_fn is None else pw_fn
            wrap_fn = dp_balanced_wrap if policy.allow_dp_wrap else _wrap_text
            if p.hang_marker:
                m_hp = _LEADING_FN_PREFIX_RE.match(p.text)
                body_txt = m_hp.group(2).strip() if m_hp else p.text
                hdx = max(
                    float(getattr(p.u, "hanging_indent", 0.0) or 0.0),
                    pw_use(p.hang_marker + " ", s_val),
                )
                body_w = max(6.0, avail_w - hdx)
                return wrap_fn(body_txt, body_w, s_val, pw_use), hdx
            return wrap_fn(p.text, avail_w, s_val, pw_use), 0.0

        def _plan_lines_height(p: _TypesetPlan, n_lines: int, s_val: float) -> float:
            if n_lines <= 1:
                return p.span_h * s_val
            return ((n_lines - 1) * p.lh_step + p.span_h) * s_val

        # ── extents and collision census ─────────────────────────────────────
        def extent(p: _TypesetPlan):
            if p.rotate or p.stacked_acronym:
                return pymupdf.Rect(p.box)  # immovable: vertical/stacked column
            pw = _w_for(p)
            if p.lines is not None:
                lines = p.lines
                hdx = p.hang_dx if p.hang_marker else 0.0
            else:
                lines, hdx = _wrap_plan_lines(p, p.box.width, p.size, pw)
            wmax = min(
                hdx + max((pw(ln, p.size) for ln in lines), default=0.0),
                p.box.width,
            )
            if len(lines) <= 1:
                h = p.span_h * p.size
            elif p.manual:
                h = ((len(lines) - 1) * p.lh_step + p.span_h) * p.size
            else:
                h = (len(lines) * p.lh_step - p.desc) * p.size
            if not p.manual:
                h = min(h, p.box.height)  # insert_textbox never overflows its box
            if p.align == 1:
                x_left = p.box.x0 + max(0.0, (p.box.width - wmax) * 0.5)
                return pymupdf.Rect(x_left, p.box.y0, x_left + wmax, p.box.y0 + h)
            if p.align == 2:
                x_right = p.box.x1
                return pymupdf.Rect(max(p.box.x0, x_right - wmax), p.box.y0, x_right, p.box.y0 + h)
            return pymupdf.Rect(p.box.x0, p.box.y0, p.box.x0 + wmax, p.box.y0 + h)

        def _side_by_side_pad(pa: _TypesetPlan, pb: _TypesetPlan) -> float:
            if raster or pa.rotate or pb.rotate or pa.stacked_acronym or pb.stacked_acronym:
                return 0.0
            if _overlap1d(pa.r.x0, pa.r.x1, pb.r.x0, pb.r.x1) > 0.0:
                return 0.0
            if _overlap1d(pa.r.y0, pa.r.y1, pb.r.y0, pb.r.y1) <= 0.35 * min(
                max(1.0, pa.r.height), max(1.0, pb.r.height)
            ):
                return 0.0
            src_gap = max(pa.r.x0 - pb.r.x1, pb.r.x0 - pa.r.x1)
            return min(1.8, max(0.0, src_gap * 0.5))

        def collisions(only_baseline_drawn=False):
            sel = [p for p in plans if p.baseline_drawn or not only_baseline_drawn]
            exts = [extent(p) for p in sel]
            pairs = []
            for i in range(len(exts)):
                for j in range(i + 1, len(exts)):
                    h_pad = 0.0 if only_baseline_drawn else _side_by_side_pad(sel[i], sel[j])
                    if exts[i].x0 <= exts[j].x0:
                        dx = _overlap1d(exts[i].x0, exts[i].x1 + h_pad, exts[j].x0, exts[j].x1)
                    else:
                        dx = _overlap1d(exts[j].x0, exts[j].x1 + h_pad, exts[i].x0, exts[i].x1)
                    dy = _overlap1d(exts[i].y0, exts[i].y1, exts[j].y0, exts[j].y1)
                    if dx > _COLLIDE_EPS and dy > _COLLIDE_EPS:
                        pairs.append((sel[i], sel[j], dx, dy))
            return pairs

        before_pairs = collisions(only_baseline_drawn=True)

        # deterministic processing order: top-to-bottom, left-to-right, id
        order = {id(p): k for k, p in enumerate(
            sorted(plans, key=lambda p: (round(p.r.y0, 1), round(p.r.x0, 1),
                                         p.u.id)))}

        def solve_h(
            m: _TypesetPlan, xlimit: float, floor_size: float | None = None
        ) -> bool:
            """Constrain m's extent to end before xlimit; True on success."""
            if m.rotate or m.stacked_acronym:
                return False  # a vertical column never reflows sideways
            avail = xlimit - _H_COLLIDE_GAP - m.box.x0
            if avail < 3.0:
                return False
            mw = _w_for(m)
            eff_floor = (
                min(_SIZE_FLOOR, m.u.size)
                if floor_size is None
                else min(floor_size, m.u.size)
            )
            soft_floor = max(3.6, min(eff_floor, m.u.size * 0.56))
            s = max(m.size, eff_floor)
            while s >= soft_floor - 1e-9:
                lines, hdx = _wrap_plan_lines(m, avail, s, mw)
                body_avail = max(3.0, avail - hdx)
                if (
                    max((mw(ln, s) for ln in lines), default=0.0) <= body_avail
                    and _plan_lines_height(m, len(lines), s) <= m.box.height + 0.5
                ):
                    m.size, m.lines, m.hang_dx, m.manual = s, lines, hdx, True
                    m.box.x1 = m.box.x0 + avail
                    return True
                s -= _SIZE_STEP
            # clamp at the neighbour's edge: floor size, truncate past box height
            s = eff_floor
            if m.span_h * s > m.box.height + 0.5:
                s = max(soft_floor, (m.box.height + 0.4) / max(1.0, m.span_h))
            lines, hdx = _wrap_plan_lines(m, avail, s, mw)
            body_avail = max(3.0, avail - hdx)
            maxlines = 1
            if m.box.height + 0.5 >= m.span_h * s:
                maxlines = 1 + max(
                    0,
                    int((m.box.height + 0.5 - m.span_h * s) // max(0.5, m.lh_step * s)),
                )
            if len(lines) > maxlines:
                kept = lines[:maxlines]
                tail = kept[-1]
                while tail and mw(tail + "…", s) > body_avail:
                    tail = tail[:-1]
                kept[-1] = (tail + "…") if tail else "…"
                lines = kept
                m.truncated = True
            m.size, m.lines, m.hang_dx, m.manual = s, lines, hdx, True
            m.box.x1 = m.box.x0 + avail
            return True

        def solve_v(m: _TypesetPlan, ylimit: float) -> bool:
            """Constrain m's extent to end above ylimit; True on success."""
            if m.rotate or m.stacked_acronym:
                return False
            availh = ylimit - _COLLIDE_GAP - m.box.y0
            mw = _w_for(m)
            eff_floor = min(_SIZE_FLOOR, m.u.size)
            soft_floor = max(3.4, min(eff_floor, m.u.size * 0.45))
            if availh < soft_floor * m.span_h - 1e-9:
                return False
            s = max(m.size, eff_floor)
            while s >= soft_floor - 1e-9:
                lines, hdx = _wrap_plan_lines(m, m.box.width, s, mw)
                body_avail = max(3.0, m.box.width - hdx)
                if (
                    _plan_lines_height(m, len(lines), s) <= availh
                    and max((mw(ln, s) for ln in lines), default=0.0) <= body_avail
                ):
                    m.size, m.lines, m.hang_dx, m.manual = s, lines, hdx, True
                    m.box.y1 = m.box.y0 + availh
                    return True
                s -= _SIZE_STEP
            s = (
                eff_floor
                if availh >= eff_floor * m.span_h - 1e-9
                else max(soft_floor, availh / max(1.0, m.span_h))
            )
            maxlines = 1
            if availh >= m.span_h * s:
                maxlines = 1 + max(
                    0, int((availh - m.span_h * s) // max(0.5, m.lh_step * s))
                )
            lines, hdx = _wrap_plan_lines(m, m.box.width, s, mw)
            body_avail = max(3.0, m.box.width - hdx)
            if len(lines) > maxlines:
                kept = lines[:maxlines]
                tail = kept[-1]
                while tail and mw(tail + "…", s) > body_avail:
                    tail = tail[:-1]
                kept[-1] = (tail + "…") if tail else "…"
                lines = kept
                m.truncated = True
            m.size, m.lines, m.hang_dx, m.manual = s, lines, hdx, True
            m.box.y1 = m.box.y0 + availh
            return True

        # ── legibility floor ─────────────────────────────────────────────────
        # A unit fitted below its source-capped _SIZE_FLOOR (or still unfitted)
        # is raised toward min(_SIZE_FLOOR, u.size) and given unobstructed
        # horizontal + vertical room before wrapping. Small fine-print units
        # (e.g. 4.7pt/6.0pt financial footnotes) are never enlarged above u.size.
        base_exts = {id(p): extent(p) for p in plans}
        for p in plans:
            unit_floor = min(_SIZE_FLOOR, p.u.size)
            if p.rotate or p.stacked_acronym or (p.fitted and p.size >= unit_floor - 1e-9):
                continue
            was_fitted = p.fitted and not p.truncated
            orig_size = p.size
            ytop = p.box.y0
            ybot = max(p.box.y1, p.box.y0 + p.span_h * unit_floor)
            p_panel = (
                None
                if raster
                else _enclosing_panel_bounds(p.r, filled_panels, page.rect, pad=4.5)
            )
            p_ext_panels = [] if raster else _external_panel_obstacles(p.r, filled_panels)
            p_rule_bounds = None if raster else _table_rule_x_bounds(p.r, h_rules)
            toc_du_p = None if raster else _toc_dots_right_of(p.u)
            limit = p_panel[2] if p_panel is not None else page.rect.x1 - 16.0
            if toc_du_p is not None:
                limit = min(limit, max(p.box.x1, toc_du_p.bbox[2] - 3.5))
            elif not raster and p.align == 2 and p.r.width <= 80.0:
                limit = min(limit, p.r.x1 + 3.0)
            elif (
                not raster
                and p.hang_marker
                and p.r.x0 <= 95.0
                and id(p.u) not in col_limits
                and p.r.x1 <= page.rect.x1 - 20.0
            ):
                limit = min(limit, page.rect.x1 - 20.0)
            elif (
                not raster
                and p.r.height > 1.8 * p.u.size
                and p.r.width > 160.0
                and p.r.x1 <= page.rect.x1 - 20.0
            ):
                limit = min(limit, p.r.x1 + 8.0, page.rect.x1 - 20.0)
            elif (
                not raster
                and p.r.height > 1.8 * p.u.size
                and p.r.width > 120.0
                and p.r.x1 <= page.rect.x1 - 20.0
            ):
                limit = min(limit, p.r.x1 + 18.0, page.rect.x1 - 20.0)
            elif not raster and id(p.u) not in col_limits:
                limit = min(limit, max(p.box.x1, p.r.x1 + max(28.0, 0.65 * p.r.width)))
            if p_rule_bounds is not None and p.r.x1 <= p_rule_bounds[1] + 2.0:
                limit = min(limit, p_rule_bounds[1])
            for q in plans:
                if q is p:
                    continue
                eq = base_exts[id(q)]
                if eq.y1 <= ytop + _COLLIDE_EPS or eq.y0 >= ybot - _COLLIDE_EPS:
                    continue
                if eq.x0 >= p.r.x1 - 1.5:
                    limit = min(limit, eq.x0 - _H_COLLIDE_GAP)
            for st_rect in static_text_obs:
                if st_rect.y1 <= ytop + _COLLIDE_EPS or st_rect.y0 >= ybot - _COLLIDE_EPS:
                    continue
                if st_rect.x0 >= p.r.x1 - 1.5:
                    limit = min(limit, st_rect.x0 - _H_COLLIDE_GAP)
            vec_limit = _clamp_x1_to_obstacles(
                limit, p.r, ytop, ybot, vector_obs, _VECTOR_PAD
            )
            pan_limit = _clamp_x1_to_obstacles(
                vec_limit, p.r, ytop, ybot, p_ext_panels, _PANEL_EXT_PAD
            )
            new_x1 = max(p.box.x1, min(pan_limit, limit))
            new_x0 = p.box.x0
            pw = _w_for(p)
            p_check_txt = (
                _LEADING_FN_PREFIX_RE.match(p.text).group(2).strip()
                if (p.hang_marker and _LEADING_FN_PREFIX_RE.match(p.text))
                else p.text
            )
            max_word_at_floor = max(
                (pw(w, unit_floor) for w in p_check_txt.split()), default=0.0
            )
            if (
                not raster
                and p.r.width <= 95.0
                and id(p.u) not in col_limits
                and not p.hang_marker
                and not p.text.lstrip().startswith(_BULLET_PREFIXES)
                and not _has_left_bullet_marker(p.u, units)
                and pw(p.text, unit_floor) > (new_x1 - new_x0)
                and (
                    (p.y_max_bound - p.y_min_bound) < 2.0 * p.lh_step * unit_floor
                    or max_word_at_floor > (new_x1 - new_x0)
                    or p.align == 2
                )
            ):
                left_limit = p_panel[0] if p_panel is not None else page.rect.x0
                if p_rule_bounds is not None and p.r.x0 >= p_rule_bounds[0] - 2.0:
                    left_limit = max(left_limit, p_rule_bounds[0])
                for q in plans:
                    if q is p:
                        continue
                    eq = base_exts[id(q)]
                    if eq.y1 <= ytop + _COLLIDE_EPS or eq.y0 >= ybot - _COLLIDE_EPS:
                        continue
                    if eq.x1 <= p.r.x0 + 1.5:
                        left_limit = max(left_limit, eq.x1 + _H_COLLIDE_GAP)
                for st_rect in static_text_obs:
                    if st_rect.y1 <= ytop + _COLLIDE_EPS or st_rect.y0 >= ybot - _COLLIDE_EPS:
                        continue
                    if st_rect.x1 <= p.r.x0 + 1.5:
                        left_limit = max(left_limit, st_rect.x1 + _H_COLLIDE_GAP)
                vec_left = _clamp_x0_to_obstacles(
                    left_limit, p.r, ytop, ybot, vector_obs, _VECTOR_PAD
                )
                pan_left = _clamp_x0_to_obstacles(
                    vec_left, p.r, ytop, ybot, p_ext_panels, _PANEL_EXT_PAD
                )
                min_x0 = max(
                    left_limit,
                    pan_left,
                    p.r.x0 - min(0.75 * p.r.width, 42.0),
                )
                need_w = (
                    (max_word_at_floor + 1.5)
                    if (p.y_max_bound - p.y_min_bound) >= 2.0 * p.lh_step * unit_floor
                    else (pw(p.text, unit_floor) + 1.5)
                )
                cand_x0 = max(min_x0, new_x1 - need_w)
                if cand_x0 < new_x0 - 0.5:
                    new_x0 = cand_x0
                    yv0, yv1 = _vertical_bounds_from_obstacles(
                        p.r, new_x0, new_x1, vector_obs, page.rect, _VECTOR_PAD
                    )
                    yp0, yp1 = _vertical_bounds_from_obstacles(
                        p.r, new_x0, new_x1, p_ext_panels, page.rect, _PANEL_EXT_PAD
                    )
                    other_p_rects = static_text_obs + [
                        ar for au, ar in active_rects if au is not p.u
                    ]
                    yt0, yt1 = (
                        _vertical_bounds_from_obstacles(
                            p.r, new_x0, new_x1, other_p_rects, page.rect, _COLLIDE_GAP * 0.5
                        )
                        if raster
                        else _vertical_text_bounds(
                            p.r, new_x0, new_x1, other_p_rects, page.rect, p.u.size
                        )
                    )
                    p.y_min_bound = max(yv0, yp0, yt0)
                    p.y_max_bound = min(yv1, yp1, yt1)

            avail_w = max(3.0, new_x1 - new_x0)
            eff_avail_w = max(
                3.0,
                avail_w - (float(getattr(p.u, "hanging_indent", 0.0) or 0.0) if p.hang_marker else 0.0),
            )
            words = p_check_txt.split()
            word_cap = unit_floor
            if words:
                longest_1pt = max(pw(w, 1.0) for w in words)
                if longest_1pt > 0:
                    word_cap = max(min(4.5, unit_floor), (eff_avail_w / longest_1pt) * 0.99)
            target_floor = min(unit_floor, word_cap)
            if (
                p.fitted
                and p.size >= target_floor - 1e-6
                and new_x1 <= p.box.x1 + 0.5
                and new_x0 >= p.box.x0 - 0.5
            ):
                continue
            p.box.x0 = new_x0
            p.box.x1 = new_x1
            if p.y_max_bound > p.y_min_bound + p.span_h * target_floor:
                need_lines = len(_wrap_plan_lines(p, avail_w, target_floor, pw)[0])
                need_h = min(
                    p.y_max_bound - p.y_min_bound,
                    max(p.box.height, _plan_lines_height(p, need_lines, target_floor) + 0.8),
                )
                cand_y0 = p.box.y0
                cand_y1 = min(p.y_max_bound, cand_y0 + need_h)
                shortfall = need_h - (cand_y1 - cand_y0)
                if shortfall > 0:
                    cand_y0 = max(p.y_min_bound, cand_y0 - shortfall)
                p.box.y0 = cand_y0
                p.box.y1 = max(cand_y0 + 1.0, cand_y1)
            min_non_trunc_floor = min(
                target_floor,
                orig_size if was_fitted else max(3.8, min_scale * p.u.size),
            )
            p.size = max(p.size, target_floor)
            solve_h(p, p.box.x1 + _H_COLLIDE_GAP, floor_size=min_non_trunc_floor)
            if not p.truncated:
                p.fitted = True
            base_exts[id(p)] = extent(p)

        relocated_markers: list[tuple[_TypesetPlan, Unit]] = []
        # ── column rhythm pass (Path A) ──────────────────────────────────────
        # Step A: Harmonize bullet sibling groups to uniform width + uniform font
        # size, keeping exact source pitch for single-line lists and sequentially
        # reflowing multi-line lists together with their paired bullet markers so
        # inter-bullet spacing stays uniform even when line counts change.
        # Step B: Sequentially reflow contiguous prose & footnote stacks with
        # unified column width, uniform font size, and uniform inter-paragraph gaps.
        if not raster and len(plans) >= 2:
            def _is_bullet_plan(bp: _TypesetPlan) -> bool:
                return (
                    not bp.rotate
                    and not bp.stacked_acronym
                    and bp.align == 0
                    and bp.fitted
                    and not bp.truncated
                    and not bp.hang_marker
                    and (
                        bp.text.lstrip().startswith(_BULLET_PREFIXES)
                        or _has_left_bullet_marker(bp.u, units)
                    )
                )

            bullet_buckets: dict[tuple[int, float, bool, bool], list[_TypesetPlan]] = {}
            for p in plans:
                if _is_bullet_plan(p):
                    bkey = (
                        round(p.r.x0 / 3.0),
                        round(p.u.size * 2.0) / 2.0,
                        p.bold,
                        p.serif,
                    )
                    bullet_buckets.setdefault(bkey, []).append(p)

            all_bullet_chains: list[list[_TypesetPlan]] = []
            for bgrp in bullet_buckets.values():
                bgrp.sort(key=lambda bp: bp.r.y0)
                sub_chains: list[list[_TypesetPlan]] = []
                for bp in bgrp:
                    if not sub_chains:
                        sub_chains.append([bp])
                        continue
                    prev_bp = sub_chains[-1][-1]
                    gap_b = bp.r.y0 - prev_bp.r.y1
                    max_bgap = max(48.0, 4.5 * prev_bp.u.size)
                    has_rule_between = any(
                        prev_bp.r.y1 - 1.0 <= hr[1] <= bp.r.y0 + 1.0
                        and _overlap1d(
                            prev_bp.r.x0, max(prev_bp.r.x1, bp.r.x1), hr[0], hr[2]
                        )
                        > 8.0
                        for hr in h_rules
                    )
                    has_intervening = any(
                        q is not prev_bp
                        and q is not bp
                        and (
                            not _is_bullet_plan(q)
                            or abs(q.r.x0 - prev_bp.r.x0) > 8.0
                        )
                        and prev_bp.r.y1 + 0.5 < q.r.y0
                        and q.r.y1 < bp.r.y0 - 0.5
                        and _overlap1d(
                            prev_bp.r.x0, prev_bp.r.x0 + 80.0, q.r.x0, q.r.x1
                        )
                        > 2.0
                        for q in plans
                    )
                    if gap_b > max_bgap or has_rule_between or has_intervening:
                        sub_chains.append([bp])
                    else:
                        sub_chains[-1].append(bp)
                for sc in sub_chains:
                    if len(sc) >= 2:
                        all_bullet_chains.append(sc)

            all_bullet_chains.sort(key=lambda sc: (sc[0].r.y0, sc[0].r.x0))
            peer_bullet_clusters: list[list[list[_TypesetPlan]]] = []
            for sc in all_bullet_chains:
                placed_peer = False
                for pcl in peer_bullet_clusters:
                    ref_sc = pcl[0]
                    if (
                        sc[0].bold == ref_sc[0].bold
                        and sc[0].serif == ref_sc[0].serif
                        and abs(sc[0].u.size - ref_sc[0].u.size) <= 0.35
                        and abs(sc[0].r.y0 - ref_sc[0].r.y0) <= 3.5
                        and _overlap1d(
                            sc[0].r.x0, sc[0].r.x1, ref_sc[0].r.x0, ref_sc[0].r.x1
                        )
                        <= 0.0
                    ):
                        pcl.append(sc)
                        placed_peer = True
                        break
                if not placed_peer:
                    peer_bullet_clusters.append([sc])

            all_marker_unit_ids = {
                id(u)
                for u in unchanged_units
                if len((u.text or "").strip()) <= 4
                and (
                    (u.text or "").strip().startswith(_BULLET_PREFIXES)
                    or _NUMBERED_MARKER_ONLY_RE.fullmatch((u.text or "").strip()) is not None
                )
            }
            for pcl in peer_bullet_clusters:
                sc_bounds_map: dict[int, tuple[float, float]] = {}
                sc_chain_env: dict[int, tuple[float, float]] = {}
                bp_marker_map: dict[int, Unit | None] = {}
                for sc in pcl:
                    for bp in sc:
                        m_cand = _find_left_bullet_marker(bp.u, units)
                        bp_marker_map[id(bp)] = (
                            m_cand
                            if (m_cand is not None and _is_unchanged_unit(m_cand, False))
                            else None
                        )
                for sc_idx, sc in enumerate(pcl):
                    sc_set = {id(bp) for bp in sc}
                    sc_unit_ids = {id(bp.u) for bp in sc}
                    sc_marker_ids = {
                        id(m_u)
                        for bp in sc
                        if (m_u := bp_marker_map.get(id(bp))) is not None
                    }
                    raw_pan0 = _enclosing_panel_bounds(
                        sc[0].r, filled_panels, page.rect, pad=0.0
                    )
                    m_first = bp_marker_map.get(id(sc[0]))
                    left_anchor_x = (
                        m_first.bbox[0] if m_first is not None else sc[0].r.x0
                    )
                    if raw_pan0 is not None:
                        in_pad_x = max(5.5, min(14.0, left_anchor_x - raw_pan0[0]))
                        pan_x1 = raw_pan0[2] - in_pad_x
                        pan_y0 = raw_pan0[1] + 4.5
                        pan_y1 = raw_pan0[3] - max(4.5, min(10.0, in_pad_x * 0.7))
                    else:
                        pan_x1 = page.rect.x1 - 16.0
                        pan_y0 = page.rect.y0 + 4.0
                        pan_y1 = page.rect.y1 - 10.0
                    des_bx1 = max(bp.box.x1 for bp in sc)
                    if raw_pan0 is not None:
                        des_bx1 = max(des_bx1, pan_x1)
                    other_static_regular = [
                        pymupdf.Rect(u.bbox)
                        for u in unchanged_units
                        if id(u) not in sc_marker_ids
                        and id(u) not in all_marker_unit_ids
                        and getattr(u, "dtp_role", "") != "toc_dots"
                    ]
                    other_static_markers = [
                        pymupdf.Rect(u.bbox)
                        for u in unchanged_units
                        if id(u) not in sc_marker_ids and id(u) in all_marker_unit_ids
                    ]
                    non_sc_active = (
                        other_static_regular
                        + other_static_markers
                        + [
                            ar
                            for au, ar in active_rects
                            if id(au) not in sc_unit_ids
                        ]
                    )
                    per_bp_cx1: list[float] = []
                    for bp in sc:
                        bp_pan = _enclosing_panel_bounds(
                            bp.r, filled_panels, page.rect, pad=0.0
                        )
                        bp_ext = _external_panel_obstacles(bp.r, filled_panels)
                        bp_rule = _table_rule_x_bounds(bp.r, h_rules)
                        cx1 = min(
                            des_bx1,
                            pan_x1 if bp_pan is not None else page.rect.x1 - 16.0,
                        )
                        if bp_rule is not None and bp.r.x1 <= bp_rule[1] + 2.0:
                            cx1 = min(cx1, bp_rule[1])
                        cx1 = _clamp_x1_to_obstacles(
                            cx1, bp.r, bp.r.y0 - 1, bp.r.y1 + 1, vector_obs, _VECTOR_PAD
                        )
                        cx1 = _clamp_x1_to_obstacles(
                            cx1, bp.r, bp.r.y0 - 1, bp.r.y1 + 1, bp_ext, _PANEL_EXT_PAD
                        )
                        cx1 = _clamp_x1_to_obstacles(
                            cx1,
                            bp.r,
                            bp.r.y0 - 1,
                            bp.r.y1 + 1,
                            other_static_regular,
                            _H_COLLIDE_GAP,
                        )
                        cx1 = _clamp_x1_to_obstacles(
                            cx1,
                            bp.r,
                            bp.r.y0 - 1,
                            bp.r.y1 + 1,
                            other_static_markers,
                            6.0,
                        )
                        cx1 = _clamp_x1_to_obstacles(
                            cx1,
                            bp.r,
                            bp.r.y0 - 1,
                            bp.r.y1 + 1,
                            [q.r for q in plans if id(q) not in sc_set],
                            _H_COLLIDE_GAP,
                        )
                        per_bp_cx1.append(cx1)
                    uni_cx1 = min(per_bp_cx1) if per_bp_cx1 else sc[0].box.x1
                    for bp, bp_cx1 in zip(sc, per_bp_cx1):
                        use_cx1 = (
                            uni_cx1
                            if uni_cx1 > bp.box.x0 + 40.0
                            else bp_cx1
                        )
                        if use_cx1 > bp.box.x1 + 0.2 or (
                            raw_pan0 is not None and use_cx1 > bp.r.x1 - 2.0
                        ):
                            bp.box.x1 = max(bp.box.x0 + 20.0, use_cx1)
                        bp_pan = _enclosing_panel_bounds(
                            bp.r, filled_panels, page.rect, pad=4.5
                        )
                        bp_ext = _external_panel_obstacles(bp.r, filled_panels)
                        yv0, yv1 = _vertical_bounds_from_obstacles(
                            bp.r, bp.box.x0, bp.box.x1, vector_obs, page.rect, _VECTOR_PAD
                        )
                        yp0, yp1 = _vertical_bounds_from_obstacles(
                            bp.r, bp.box.x0, bp.box.x1, bp_ext, page.rect, _PANEL_EXT_PAD
                        )
                        yt0, yt1 = _vertical_text_bounds(
                            bp.r, bp.box.x0, bp.box.x1, non_sc_active, page.rect, bp.u.size
                        )
                        ymn = max(
                            yv0, yp0, yt0, bp_pan[1] if bp_pan is not None else page.rect.y0
                        )
                        ymx = min(
                            yv1, yp1, yt1, bp_pan[3] if bp_pan is not None else page.rect.y1
                        )
                        sc_bounds_map[id(bp)] = (ymn, ymx)

                    col_x0_sc = sc[0].box.x0
                    col_x1_sc = max(bp.box.x1 for bp in sc)
                    top_r_sc = sc[0].r
                    bot_r_sc = sc[-1].r
                    sc_ext_pan = _external_panel_obstacles(top_r_sc, filled_panels)
                    yv_t, _ = _vertical_bounds_from_obstacles(
                        top_r_sc, col_x0_sc, col_x1_sc, vector_obs, page.rect, _VECTOR_PAD
                    )
                    yp_t, _ = _vertical_bounds_from_obstacles(
                        top_r_sc, col_x0_sc, col_x1_sc, sc_ext_pan, page.rect, _PANEL_EXT_PAD
                    )
                    yt_t, _ = _vertical_text_bounds(
                        top_r_sc, col_x0_sc, col_x1_sc, non_sc_active, page.rect, sc[0].u.size
                    )
                    chain_ymin = max(yv_t, yp_t, yt_t, pan_y0)

                    _, yv_b = _vertical_bounds_from_obstacles(
                        bot_r_sc, col_x0_sc, col_x1_sc, vector_obs, page.rect, _VECTOR_PAD
                    )
                    _, yp_b = _vertical_bounds_from_obstacles(
                        bot_r_sc, col_x0_sc, col_x1_sc, sc_ext_pan, page.rect, _PANEL_EXT_PAD
                    )
                    _, yt_b = _vertical_text_bounds(
                        bot_r_sc, col_x0_sc, col_x1_sc, non_sc_active, page.rect, sc[-1].u.size
                    )
                    yr_b = page.rect.y1
                    for hr in h_rules:
                        if (
                            hr[1] >= bot_r_sc.y1 - 1.0
                            and _overlap1d(col_x0_sc, col_x1_sc, hr[0], hr[2]) > 8.0
                        ):
                            yr_b = min(yr_b, hr[1] - 3.0)
                    chain_ymax = min(yv_b, yp_b, yt_b, yr_b, pan_y1)
                    if raw_pan0 is None:
                        chain_ymax = min(
                            chain_ymax,
                            bot_r_sc.y1 + max(18.0, 2.6 * sc[-1].u.size),
                        )
                    sc_chain_env[sc_idx] = (chain_ymin, chain_ymax)

                all_bps = [bp for sc in pcl for bp in sc]
                can_reflow_markers = all(
                    bp.text.lstrip().startswith(_BULLET_PREFIXES)
                    or bp_marker_map.get(id(bp)) is not None
                    for bp in all_bps
                )
                s_hi_b = min(bp.u.size for bp in all_bps)
                s_lo_b = max(
                    3.8,
                    min(
                        min(bp.size for bp in all_bps) - 0.8,
                        s_hi_b * 0.62,
                    ),
                )
                best_b_fit = None
                for use_compact_b in (False, True):
                    f_asc_b, f_desc_b, f_sh_b, f_tb_b, f_lh_b = _face_metrics(
                        all_bps[0].bold, use_compact_b, all_bps[0].serif
                    )
                    s_try_b = s_hi_b
                    floor_pass_b = (s_hi_b * 0.86) if not use_compact_b else s_lo_b
                    while s_try_b >= max(s_lo_b, floor_pass_b) - 1e-9:
                        wrapped_per_sc: list[list[list[str]]] = []
                        ok_all_b = True
                        for sc in pcl:
                            sc_lns_list: list[list[str]] = []
                            for bp in sc:
                                pw_b = _w_for(bp)
                                bw_b = bp.box.width
                                b_words = bp.text.split()
                                if (
                                    b_words
                                    and max(pw_b(w, s_try_b) for w in b_words)
                                    > bw_b - 0.3
                                ):
                                    ok_all_b = False
                                    break
                                b_lns = _wrap_text(bp.text, bw_b, s_try_b, pw_b)
                                if (
                                    max(
                                        (pw_b(ln, s_try_b) for ln in b_lns),
                                        default=0.0,
                                    )
                                    > bw_b + 0.3
                                ):
                                    ok_all_b = False
                                    break
                                sc_lns_list.append(b_lns)
                            if not ok_all_b:
                                break
                            wrapped_per_sc.append(sc_lns_list)

                        cand_items_b = []
                        if ok_all_b:
                            all_single_line = all(
                                bp.r.height <= 1.75 * bp.u.size and len(b_lns) == 1
                                for sc, sc_lns in zip(pcl, wrapped_per_sc)
                                for bp, b_lns in zip(sc, sc_lns)
                            )
                            if not all_single_line and can_reflow_markers:
                                ideal_extra = 0.35 * s_try_b
                                min_extra = 0.24 * s_try_b
                                per_sc_max_extra: list[float] = []
                                per_sc_base0: list[float] = []
                                for sc_idx, (sc, sc_lns) in enumerate(
                                    zip(pcl, wrapped_per_sc)
                                ):
                                    c_ymn, c_ymx = sc_chain_env[sc_idx]
                                    bp0 = sc[0]
                                    if getattr(bp0.u, "src_baseline_y", 0.0) > 0.0:
                                        base0 = bp0.u.src_baseline_y
                                    else:
                                        base0 = max(c_ymn - 0.5, bp0.r.y0) + f_asc_b * s_try_b
                                    if base0 - f_asc_b * s_try_b < c_ymn - 1.2:
                                        ok_all_b = False
                                        break
                                    n_gaps = max(1, len(sc) - 1)
                                    intra_steps = sum(len(lns) - 1 for lns in sc_lns)
                                    tail_below_base = (f_sh_b - f_asc_b) * s_try_b
                                    avail_extra = (
                                        (c_ymx + 0.8 - tail_below_base)
                                        - base0
                                        - (intra_steps + n_gaps) * f_lh_b * s_try_b
                                    ) / n_gaps
                                    if avail_extra < min_extra - 1e-6:
                                        ok_all_b = False
                                        break
                                    per_sc_max_extra.append(min(ideal_extra, avail_extra))
                                    per_sc_base0.append(base0)
                                if ok_all_b:
                                    use_extra = min(per_sc_max_extra)
                                    for sc_idx, (sc, sc_lns, base0) in enumerate(
                                        zip(pcl, wrapped_per_sc, per_sc_base0)
                                    ):
                                        c_ymn, c_ymx = sc_chain_env[sc_idx]
                                        cur_base = base0
                                        for bp, b_lns in zip(sc, sc_lns):
                                            nh_b = (
                                                f_sh_b
                                                if len(b_lns) <= 1
                                                else ((len(b_lns) - 1) * f_lh_b + f_sh_b)
                                            ) * s_try_b
                                            y0_b = cur_base - f_asc_b * s_try_b
                                            cand_items_b.append(
                                                (bp, y0_b, cur_base, nh_b, b_lns, c_ymn, c_ymx)
                                            )
                                            cur_base = (
                                                cur_base
                                                + len(b_lns) * f_lh_b * s_try_b
                                                + use_extra
                                            )
                            else:
                                for sc, sc_lns in zip(pcl, wrapped_per_sc):
                                    for idx_b, (bp, b_lns) in enumerate(zip(sc, sc_lns)):
                                        nh_b = (
                                            f_sh_b
                                            if len(b_lns) <= 1
                                            else ((len(b_lns) - 1) * f_lh_b + f_sh_b)
                                        ) * s_try_b
                                        b_ymn, b_ymx = sc_bounds_map[id(bp)]
                                        if getattr(bp.u, "src_baseline_y", 0.0) > 0.0:
                                            cur_base = bp.u.src_baseline_y
                                            y0_b = cur_base - f_asc_b * s_try_b
                                        else:
                                            y0_b = max(b_ymn - 0.5, bp.r.y0)
                                            cur_base = y0_b + f_asc_b * s_try_b
                                        if y0_b < b_ymn - 1.2:
                                            ok_all_b = False
                                            break
                                        if idx_b + 1 < len(sc):
                                            nxt_bp = sc[idx_b + 1]
                                            nxt_y0 = (
                                                (nxt_bp.u.src_baseline_y - f_asc_b * s_try_b)
                                                if getattr(nxt_bp.u, "src_baseline_y", 0.0)
                                                > 0.0
                                                else nxt_bp.r.y0
                                            )
                                            req_g = min(1.8, max(0.6, 0.12 * s_try_b))
                                            if y0_b + nh_b + req_g > nxt_y0 + 0.45:
                                                ok_all_b = False
                                                break
                                        if y0_b + nh_b > b_ymx + 1.0:
                                            ok_all_b = False
                                            break
                                        cand_items_b.append(
                                            (bp, y0_b, cur_base, nh_b, b_lns, b_ymn, b_ymx)
                                        )
                                    if not ok_all_b:
                                        break
                        if ok_all_b:
                            best_b_fit = (
                                s_try_b,
                                f_asc_b,
                                f_desc_b,
                                f_sh_b,
                                f_tb_b,
                                f_lh_b,
                                cand_items_b,
                            )
                            break
                        s_try_b = round(s_try_b - 0.15, 4)
                    if best_b_fit is not None:
                        break
                if best_b_fit is not None:
                    bs, b_a, b_d, b_sh, b_tb, b_lh_s, b_items = best_b_fit
                    any_marker_shifted = False
                    for bp, y0_b, cur_base, nh_b, b_lns, b_ymn, b_ymx in b_items:
                        bp.size = bs
                        bp.asc, bp.desc, bp.span_h = b_a, b_d, b_sh
                        bp.tb_lh, bp.lh_step = b_tb, b_lh_s
                        bp.lines = b_lns
                        bp.manual = True
                        bp.fitted = True
                        bp.truncated = False
                        bp.y_min_bound = min(bp.y_min_bound, b_ymn, y0_b)
                        bp.y_max_bound = max(bp.y_max_bound, b_ymx, y0_b + nh_b + 0.5)
                        bp.box = pymupdf.Rect(
                            bp.box.x0,
                            y0_b,
                            bp.box.x1,
                            y0_b + nh_b + 0.4,
                        )
                        m_u = bp_marker_map.get(id(bp))
                        if m_u is not None:
                            orig_mb = (
                                getattr(m_u, "src_baseline_y", 0.0)
                                or (m_u.bbox[1] + 0.8 * m_u.size)
                            )
                            if abs(cur_base - orig_mb) > 0.20:
                                any_marker_shifted = True
                    if any_marker_shifted:
                        moved_old_rects: dict[int, tuple[pymupdf.Rect, float]] = {}
                        for bp, _y0_b, cur_base, _nh_b, _b_lns, _b_ymn, _b_ymx in b_items:
                            m_u = bp_marker_map.get(id(bp))
                            if m_u is not None:
                                relocated_markers.append((bp, m_u))
                                orig_mb = (
                                    getattr(m_u, "src_baseline_y", 0.0)
                                    or (m_u.bbox[1] + 0.8 * m_u.size)
                                )
                                moved_old_rects[id(m_u)] = (
                                    pymupdf.Rect(m_u.bbox),
                                    cur_base - orig_mb,
                                )
                        if moved_old_rects:
                            new_static: list[pymupdf.Rect] = []
                            for st_r in static_text_obs:
                                matched_dy = None
                                for old_r, dy_shift in moved_old_rects.values():
                                    if (
                                        abs(st_r.x0 - old_r.x0) < 0.05
                                        and abs(st_r.y0 - old_r.y0) < 0.05
                                    ):
                                        matched_dy = dy_shift
                                        break
                                if matched_dy is not None:
                                    new_static.append(
                                        pymupdf.Rect(
                                            st_r.x0,
                                            st_r.y0 + matched_dy,
                                            st_r.x1,
                                            st_r.y1 + matched_dy,
                                        )
                                    )
                                else:
                                    new_static.append(st_r)
                            static_text_obs = new_static

            # Step B: Sequential stacked prose & footnote column reflow.
            def _is_stack_cand(sp_plan: _TypesetPlan) -> bool:
                if (
                    sp_plan.rotate
                    or sp_plan.stacked_acronym
                    or sp_plan.align != 0
                    or not sp_plan.fitted
                    or sp_plan.truncated
                    or _is_bullet_plan(sp_plan)
                    or _toc_dots_right_of(sp_plan.u) is not None
                ):
                    return False
                if sp_plan.hang_marker:
                    return True
                if sp_plan.r.width < 135.0:
                    # Exception: short attribution/byline immediately follows a prose block
                    # (starts with dash/em-dash/soft-hyphen and shares x0 with the group)
                    text_stripped = sp_plan.text.lstrip()
                    is_attribution = (
                        text_stripped.startswith(('- ', '– ', '\xad ', '— '))
                        or sp_plan.text.startswith('\xad')
                    )
                    if not (is_attribution and not sp_plan.hang_marker):
                        return False
                # Exclude single-line table rows that have a side-by-side cell on the same row.
                if sp_plan.r.height <= 1.8 * sp_plan.u.size and any(
                    q is not sp_plan
                    and not q.rotate
                    and q.r.height <= 1.8 * q.u.size
                    and 0.0 <= q.r.x0 - sp_plan.r.x1 <= 140.0
                    and _overlap1d(sp_plan.r.y0, sp_plan.r.y1, q.r.y0, q.r.y1)
                    >= 0.5 * min(max(1.0, sp_plan.r.height), max(1.0, q.r.height))
                    for q in plans
                ):
                    return False
                return True

            stack_buckets: dict[tuple[int, bool, bool, bool], list[_TypesetPlan]] = {}
            for p in plans:
                if _is_stack_cand(p):
                    skey = (round(p.r.x0 / 4.0), bool(p.hang_marker), p.bold, p.serif)
                    stack_buckets.setdefault(skey, []).append(p)

            for sbucket in stack_buckets.values():
                sbucket.sort(key=lambda sp_p: sp_p.r.y0)
                stack_groups: list[list[_TypesetPlan]] = []
                for sp_p in sbucket:
                    if not stack_groups:
                        stack_groups.append([sp_p])
                        continue
                    prev_sp = stack_groups[-1][-1]
                    src_gap_s = sp_p.r.y0 - prev_sp.r.y1
                    p_pan_prev = _enclosing_panel_bounds(
                        prev_sp.r, filled_panels, page.rect, pad=4.5
                    )
                    p_pan_cur = _enclosing_panel_bounds(
                        sp_p.r, filled_panels, page.rect, pad=4.5
                    )
                    same_pan = (p_pan_prev is None and p_pan_cur is None) or (
                        p_pan_prev is not None
                        and p_pan_cur is not None
                        and all(abs(a - b) <= 1.5 for a, b in zip(p_pan_prev, p_pan_cur))
                    )
                    span_x0 = min(prev_sp.r.x0, sp_p.r.x0)
                    span_x1 = max(prev_sp.r.x1, sp_p.r.x1)
                    rule_sep = any(
                        prev_sp.r.y1 - 1.0 <= hr[1] <= sp_p.r.y0 + 1.0
                        and _overlap1d(span_x0, span_x1, hr[0], hr[2]) > 8.0
                        for hr in h_rules
                    )
                    vec_sep = any(
                        prev_sp.r.y1 - 0.5 <= vo.y0
                        and vo.y1 <= sp_p.r.y0 + 0.5
                        and _overlap1d(span_x0, span_x1, vo.x0, vo.x1) > 4.0
                        for vo in vector_obs
                    )
                    unit_sep = any(
                        q is not prev_sp
                        and q is not sp_p
                        and not q.rotate
                        and prev_sp.r.y1 - 0.5 < q.r.y0
                        and q.r.y1 < sp_p.r.y0 + 0.5
                        and _overlap1d(span_x0, span_x1, q.r.x0, q.r.x1) > 2.0
                        for q in plans
                    )
                    if (
                        abs(sp_p.r.x0 - prev_sp.r.x0) <= 3.5
                        and abs(sp_p.u.size - prev_sp.u.size) <= 0.35
                        and sp_p.u.color == prev_sp.u.color
                        and same_pan
                        and -1.5 <= src_gap_s <= max(16.0, 2.2 * prev_sp.u.size)
                        and not rule_sep
                        and not vec_sep
                        and not unit_sep
                    ):
                        stack_groups[-1].append(sp_p)
                    else:
                        stack_groups.append([sp_p])

                for g_stack in stack_groups:
                    if len(g_stack) < 2:
                        continue
                    is_fn_stack = bool(g_stack[0].hang_marker)
                    if not is_fn_stack and not any(
                        gp.r.height > 1.75 * gp.u.size for gp in g_stack
                    ):
                        continue
                    g_set = {id(gp) for gp in g_stack}
                    col_x0 = g_stack[0].r.x0
                    g_panel = _enclosing_panel_bounds(
                        g_stack[0].r, filled_panels, page.rect, pad=4.5
                    )
                    g_ext_panels = _external_panel_obstacles(g_stack[0].r, filled_panels)
                    if is_fn_stack and col_x0 <= 95.0:
                        des_gx1 = max(
                            max(gp.box.x1 for gp in g_stack),
                            min(
                                page.rect.x1 - 20.0,
                                max(gp.r.x1 for gp in g_stack) + 18.0,
                            ),
                        )
                    else:
                        des_gx1 = max(gp.box.x1 for gp in g_stack)
                    des_gx1 = min(
                        des_gx1,
                        g_panel[2] if g_panel is not None else page.rect.x1 - 16.0,
                    )
                    non_g_rects = static_text_obs + [
                        q.r for q in plans if id(q) not in g_set
                    ]
                    per_item_x1 = []
                    for gp in g_stack:
                        gx1 = des_gx1
                        g_rule = _table_rule_x_bounds(gp.r, h_rules)
                        if g_rule is not None and gp.r.x1 <= g_rule[1] + 2.0:
                            gx1 = min(gx1, g_rule[1])
                        gx1 = _clamp_x1_to_obstacles(
                            gx1, gp.r, gp.r.y0 - 1, gp.r.y1 + 1, vector_obs, _VECTOR_PAD
                        )
                        gx1 = _clamp_x1_to_obstacles(
                            gx1, gp.r, gp.r.y0 - 1, gp.r.y1 + 1, g_ext_panels, _PANEL_EXT_PAD
                        )
                        gx1 = _clamp_x1_to_obstacles(
                            gx1, gp.r, gp.r.y0 - 1, gp.r.y1 + 1, non_g_rects, _H_COLLIDE_GAP
                        )
                        per_item_x1.append(gx1)
                    col_x1 = min(per_item_x1)
                    if col_x1 <= col_x0 + 40.0:
                        continue
                    col_w = col_x1 - col_x0

                    top_r = g_stack[0].r
                    bot_r = g_stack[-1].r
                    yv_top, _ = _vertical_bounds_from_obstacles(
                        top_r, col_x0, col_x1, vector_obs, page.rect, _VECTOR_PAD
                    )
                    yp_top, _ = _vertical_bounds_from_obstacles(
                        top_r, col_x0, col_x1, g_ext_panels, page.rect, _PANEL_EXT_PAD
                    )
                    yt_top, _ = _vertical_text_bounds(
                        top_r, col_x0, col_x1, non_g_rects, page.rect, g_stack[0].u.size
                    )
                    stack_ymin = max(
                        yv_top,
                        yp_top,
                        yt_top,
                        g_panel[1] if g_panel is not None else page.rect.y0 + 4.0,
                    )

                    _, yv_bot = _vertical_bounds_from_obstacles(
                        bot_r, col_x0, col_x1, vector_obs, page.rect, _VECTOR_PAD
                    )
                    _, yp_bot = _vertical_bounds_from_obstacles(
                        bot_r, col_x0, col_x1, g_ext_panels, page.rect, _PANEL_EXT_PAD
                    )
                    _, yt_bot = _vertical_text_bounds(
                        bot_r, col_x0, col_x1, non_g_rects, page.rect, g_stack[-1].u.size
                    )
                    env_y1 = min(
                        yv_bot,
                        yp_bot,
                        yt_bot,
                        g_panel[3] if g_panel is not None else page.rect.y1 - 10.0,
                        bot_r.y1 + max(18.0, 2.8 * g_stack[-1].u.size),
                    )
                    for hr in h_rules:
                        if (
                            hr[1] >= bot_r.y1 - 1.5
                            and _overlap1d(col_x0, col_x1, hr[0], hr[2]) > 8.0
                        ):
                            env_y1 = min(env_y1, max(bot_r.y1, hr[1] - _VECTOR_PAD))

                    s_hi_g = min(gp.u.size for gp in g_stack)
                    s_lo_g = max(4.2, min(s_hi_g * 0.76, min(gp.size for gp in g_stack)))
                    para_extra = 0.16 if is_fn_stack else 0.42
                    best_g_layout = None
                    for use_compact_g in (False, True):
                        f_asc_g, f_desc_g, f_sh_g, f_tb_g, f_lh_g = _face_metrics(
                            g_stack[0].bold, use_compact_g, g_stack[0].serif
                        )
                        s_try_g = s_hi_g
                        pass_floor_g = (s_hi_g * 0.90) if not use_compact_g else s_lo_g
                        while s_try_g >= max(s_lo_g, pass_floor_g) - 1e-9:
                            if getattr(g_stack[0].u, "src_baseline_y", 0.0) > 0.0:
                                first_y0 = max(
                                    stack_ymin - 0.4,
                                    g_stack[0].u.src_baseline_y - f_asc_g * s_try_g,
                                )
                            else:
                                first_y0 = max(stack_ymin - 0.4, g_stack[0].r.y0)
                            cur_base_y = first_y0 + f_asc_g * s_try_g
                            g_items = []
                            ok_g = True
                            for gp in g_stack:
                                pw_g = _w_for(gp)
                                if gp.hang_marker:
                                    m_g = _LEADING_FN_PREFIX_RE.match(gp.text)
                                    b_txt_g = m_g.group(2).strip() if m_g else gp.text
                                    hdx_g = max(
                                        float(getattr(gp.u, "hanging_indent", 0.0) or 0.0),
                                        pw_g(gp.hang_marker + " ", s_try_g),
                                    )
                                    w_av_g = col_w - hdx_g
                                else:
                                    b_txt_g = gp.text
                                    hdx_g = 0.0
                                    w_av_g = col_w
                                if w_av_g < max(12.0, 2.0 * s_try_g):
                                    ok_g = False
                                    break
                                g_words = b_txt_g.split()
                                if g_words and max(
                                    pw_g(w, s_try_g) for w in g_words
                                ) > w_av_g - 0.2:
                                    ok_g = False
                                    break
                                g_lns = _wrap_text(b_txt_g, w_av_g, s_try_g, pw_g)
                                if max((pw_g(ln, s_try_g) for ln in g_lns), default=0.0) > w_av_g + 0.3:
                                    ok_g = False
                                    break
                                n_g = max(1, len(g_lns))
                                py0_g = cur_base_y - f_asc_g * s_try_g
                                py1_g = py0_g + ((n_g - 1) * f_lh_g + f_sh_g) * s_try_g
                                if py1_g > env_y1 + 0.5:
                                    ok_g = False
                                    break
                                g_items.append((gp, py0_g, py1_g, g_lns, hdx_g))
                                last_base_g = cur_base_y + (n_g - 1) * f_lh_g * s_try_g
                                cur_base_y = last_base_g + (f_lh_g + para_extra) * s_try_g
                            if ok_g:
                                best_g_layout = (
                                    s_try_g,
                                    f_asc_g,
                                    f_desc_g,
                                    f_sh_g,
                                    f_tb_g,
                                    f_lh_g,
                                    g_items,
                                )
                                break
                            s_try_g = round(s_try_g - 0.15, 4)
                        if best_g_layout is not None:
                            break
                    if best_g_layout is not None:
                        gs, g_a, g_d, g_sh, g_tb, g_lh_s, g_items = best_g_layout
                        for gp, py0_g, py1_g, g_lns, hdx_g in g_items:
                            gp.size = gs
                            gp.asc, gp.desc, gp.span_h = g_a, g_d, g_sh
                            gp.tb_lh, gp.lh_step = g_tb, g_lh_s
                            gp.hang_dx = hdx_g
                            gp.lines = g_lns
                            gp.manual = True
                            gp.fitted = True
                            gp.truncated = False
                            gp.box = pymupdf.Rect(
                                col_x0, py0_g, col_x1, max(py0_g + 1.0, py1_g + 0.3)
                            )
                            gp.y_min_bound = min(gp.y_min_bound, py0_g)
                            gp.y_max_bound = max(gp.y_max_bound, py1_g + 0.5)

        def _can_solve_h(lhs: _TypesetPlan, rhs: _TypesetPlan, x_lim: float) -> bool:
            if lhs.rotate or lhs.stacked_acronym:
                return False
            avail = x_lim - _H_COLLIDE_GAP - lhs.box.x0
            if avail < max(14.0, min(26.0, 0.40 * lhs.r.width)):
                return False
            # Vertically stacked rows whose lower/upper peer has a hanging indent
            # are NOT side-by-side columns; clamping horizontally crushes full-width
            # footnotes/paragraphs into a 10pt "(…" sliver.
            if (
                _overlap1d(lhs.r.y0, lhs.r.y1, rhs.r.y0, rhs.r.y1) <= 1.0
                and avail < 0.55 * lhs.r.width
            ):
                return False
            return True

        def _nudge_lower_down(upper_p: _TypesetPlan, lower_p: _TypesetPlan) -> bool:
            if lower_p.rotate or lower_p.stacked_acronym:
                return False
            if not raster and _has_left_bullet_marker(lower_p.u, units):
                return False
            eu_cur = extent(upper_p)
            el_cur = extent(lower_p)
            need_y0 = eu_cur.y1 + _COLLIDE_GAP
            shift = need_y0 - lower_p.box.y0
            if shift <= 0.0 or shift > max(10.0, lower_p.u.size * 1.6):
                return False
            if el_cur.y1 + shift <= lower_p.y_max_bound + 2.5:
                lower_p.box.y0 += shift
                lower_p.box.y1 += shift
                return True
            if (
                not upper_p.rotate
                and not upper_p.stacked_acronym
                and (raster or not _has_left_bullet_marker(upper_p.u, units))
            ):
                up_room = max(0.0, eu_cur.y0 - (upper_p.y_min_bound - 1.5))
                dn_room = max(0.0, (lower_p.y_max_bound + 2.5) - el_cur.y1)
                if up_room + dn_room >= shift:
                    up_shift = min(up_room, shift - dn_room * 0.5)
                    dn_shift = shift - up_shift
                    if up_shift > 0.0:
                        upper_p.box.y0 -= up_shift
                        upper_p.box.y1 -= up_shift
                    if dn_shift > 0.0:
                        lower_p.box.y0 += dn_shift
                        lower_p.box.y1 += dn_shift
                    return True
            return False

        # ── Step C (Tier 4): Comprehensive Peer Harmonization ────────────────
        # Harmonizes vertical sibling body paragraphs & dialogues in the same
        # column, 2+ column headers & table cells, sibling headings, list items,
        # and chart axis ticks so peers render at one consistent size.
        def _harm_dry_fit(hp: _TypesetPlan, sz: float) -> bool:
            hw = _w_for(hp)
            if not hp.rotate and not hp.stacked_acronym:
                h_words = (
                    _LEADING_FN_PREFIX_RE.match(hp.text).group(2).strip().split()
                    if (hp.hang_marker and _LEADING_FN_PREFIX_RE.match(hp.text))
                    else hp.text.split()
                )
                eff_hw = max(
                    4.0,
                    hp.box.width - (hp.hang_dx if hp.hang_marker else 0.0),
                )
                if h_words and max(hw(w_t, sz) for w_t in h_words) > eff_hw - 0.15:
                    return False
            if hp.manual and hp.lines is not None:
                hlns, hhdx = _wrap_plan_lines(hp, hp.box.width, sz, hw)
                body_av = max(3.0, hp.box.width - hhdx)
                if max((hw(ln, sz) for ln in hlns), default=0.0) > body_av + 0.3:
                    return False
                return _plan_lines_height(hp, len(hlns), sz) <= hp.box.height + 0.8
            return dry_fits(
                hp.box,
                hp.text,
                sz,
                rotate=hp.rotate if isinstance(hp.rotate, int) else 0,
                align=hp.align,
                bold=hp.bold,
                tb_lh_override=hp.tb_lh,
                serif=hp.serif,
                italic=hp.italic,
                mono=hp.mono,
                condensed=hp.condensed,
            )

        def _harm_apply_size(hp: _TypesetPlan, sz: float) -> None:
            hp.size = sz
            if hp.manual and hp.lines is not None:
                hlns, hhdx = _wrap_plan_lines(hp, hp.box.width, sz, _w_for(hp))
                hp.lines = hlns
                hp.hang_dx = hhdx

        n_harmonized = harmonize_peer_plans(
            plans,
            dry_fit_fn=_harm_dry_fit,
            apply_size_fn=_harm_apply_size,
            layout_mode=layout_mode,
        )

        # ── resolve pairwise intersections ───────────────────────────────────
        for _pass in range(8):
            pairs = collisions()
            if not pairs:
                break
            pairs.sort(key=lambda t: (order[id(t[0])], order[id(t[1])]))
            progressed = False
            for a, b, _, _ in pairs:
                ea, eb = extent(a), extent(b)
                h_pad = _side_by_side_pad(a, b)
                if ea.x0 <= eb.x0:
                    dx = _overlap1d(ea.x0, ea.x1 + h_pad, eb.x0, eb.x1)
                else:
                    dx = _overlap1d(eb.x0, eb.x1 + h_pad, ea.x0, ea.x1)
                dy = _overlap1d(ea.y0, ea.y1, eb.y0, eb.y1)
                if dx <= _COLLIDE_EPS or dy <= _COLLIDE_EPS:
                    continue  # resolved earlier this pass
                left, right = (a, b) if ea.x0 <= eb.x0 else (b, a)
                upper, lower = (a, b) if ea.y0 <= eb.y0 else (b, a)
                er, ev = extent(right), extent(lower)
                eu = extent(upper)
                allow_h = _can_solve_h(left, right, er.x0)
                # Prefer the axis with the smaller intrusion; horizontal overruns
                # (long labels) are the dominant defect when boxes sit side-by-side.
                if allow_h and (dx <= dy or ev.y0 - _COLLIDE_GAP <= eu.y0):
                    did = solve_h(left, er.x0) or solve_v(upper, ev.y0)
                else:
                    did = (
                        solve_v(upper, ev.y0)
                        or _nudge_lower_down(upper, lower)
                        or (allow_h and solve_h(left, er.x0))
                    )
                if not did:
                    m = right if order[id(right)] > order[id(left)] else left
                    other = left if m is right else right
                    if _can_solve_h(m, other, extent(other).x0):
                        did = solve_h(m, extent(other).x0)
                    if not did:
                        did = _nudge_lower_down(upper, lower) or solve_v(lower, extent(upper).y0)
                if did:
                    progressed = True
            if not progressed:
                break

        after_pairs = collisions()
        if after_pairs:  # pragma: no cover - safety net, must not happen
            logger.warning(
                "[vision] %d text collision(s) unresolved on page %d",
                len(after_pairs), page.number,
            )

        # ── draw ─────────────────────────────────────────────────────────────
        toc_redact_rects: list = []
        if not raster and toc_dot_units:
            for p_td in plans:
                toc_du_r = _toc_dots_right_of(p_td.u)
                if toc_du_r is None:
                    continue
                ext_td = extent(p_td)
                rx0_td = float(toc_du_r.bbox[0]) - 0.5
                rx1_td = min(float(toc_du_r.bbox[2]) + 0.5, float(ext_td.x1) + 5.5)
                if rx1_td > rx0_td + 0.5:
                    ry0_td = min(float(toc_du_r.bbox[1]), float(p_td.box.y0)) - 0.5
                    ry1_td = max(
                        float(toc_du_r.bbox[3]),
                        float(p_td.box.y0) + float(p_td.span_h) * float(p_td.size),
                    ) + 0.5
                    toc_redact_rects.append(pymupdf.Rect(rx0_td, ry0_td, rx1_td, ry1_td))

        if (relocated_markers or toc_redact_rects) and not raster:
            seen_reloc_uids: set[int] = set()
            for _bp_m, m_u in relocated_markers:
                if id(m_u) not in seen_reloc_uids:
                    seen_reloc_uids.add(id(m_u))
                    page.add_redact_annot(pymupdf.Rect(m_u.bbox), fill=False)
            for td_rect in toc_redact_rects:
                page.add_redact_annot(td_rect, fill=False)
            if seen_reloc_uids or toc_redact_rects:
                page.apply_redactions(
                    images=pymupdf.PDF_REDACT_IMAGE_NONE,
                    graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
                )
                # Redactions invalidate page resource refs; clear lazy insertion cache so
                # only fonts actually drawn below are inserted into the page.
                _inserted_page_fonts.clear()

        url_token_re = URL_TOKEN_RE
        styled_url_meta_by_uid: dict[int, tuple[tuple | None, bool, tuple | None]] = dict(
            unlinked_url_styles
        )
        for _orig_lnk, owner_u, link_rgb, had_underline, ul_rgb in saved_links:
            has_color_diff = (
                link_rgb is not None
                and sum(abs(a - b) for a, b in zip(link_rgb, owner_u.rgb)) > 0.08
            )
            if has_color_diff or had_underline:
                styled_url_meta_by_uid[id(owner_u)] = (link_rgb, had_underline, ul_rgb)

        clipped = 0
        rich_drawn = 0
        min_size = None
        for p in plans:
            unit_floor = min(_SIZE_FLOOR, p.u.size)
            if unit_floor - 1e-6 < p.size < unit_floor:
                p.size = unit_floor  # snap float dust from the 0.4pt fit steps
            if (
                not p.rotate
                and not p.stacked_acronym
                and not p.fitted
                and not p.manual
            ):
                solve_h(p, p.box.x1 + _H_COLLIDE_GAP, floor_size=max(3.8, min(unit_floor, p.size)))
            min_size = p.size if min_size is None else min(min_size, p.size)
            if p.truncated or not p.fitted:
                p.u.clipped = True
                clipped += 1

            # Render mixed inline-style units (e.g. NAB red lead-ins, inline bold/italic/code/sup,
            # or styled hyperlink display text) via PyMuPDF `insert_htmlbox()`. Only defer to the
            # manual URL painter when the text contains a literal URL token that needs underline slicing.
            if (
                not raster
                and p.rich_tagged
                and not p.rotate
                and not p.stacked_acronym
                and not p.hang_marker
                and not (
                    styled_url_meta_by_uid.get(id(p.u)) is not None
                    and url_token_re.search(p.text)
                )
            ):
                rich_box = pymupdf.Rect(
                    p.box.x0,
                    p.box.y0,
                    p.box.x1,
                    max(
                        p.box.y1 + 2.0,
                        min(
                            p.y_max_bound + 2.0 if p.y_max_bound > p.box.y0 else p.box.y1 + 4.0,
                            p.box.y0 + max(p.box.height, p.span_h * p.size + 2.5),
                        ),
                    ),
                )
                if render_rich_unit_htmlbox(
                    page,
                    rich_box,
                    p.rich_tagged,
                    active_bundle,
                    p.size,
                    p.u.rgb,
                    align=p.align,
                    line_height=max(1.14, min(1.38, p.lh_step)),
                    scale_low=0.72,
                    base_bold=p.bold,
                    base_italic=p.italic,
                    base_serif=p.serif,
                    base_mono=p.mono,
                    palette=getattr(p.u, "accent_palette", None) or None,
                ):
                    rich_drawn += 1
                    continue

            pw = _w_for(p)
            p_fn = _ensure_font_inserted(page, _fn_for(p), _inserted_page_fonts)
            line_url_slices: dict[int, list[tuple[int, int]]] = {}
            styled_meta = styled_url_meta_by_uid.get(id(p.u)) if not p.rotate else None
            if styled_meta is not None and url_token_re.search(p.text):
                if p.hang_marker:
                    cand_lines, p_hdx = (
                        (p.lines, p.hang_dx)
                        if (p.manual and p.lines)
                        else _wrap_plan_lines(p, p.box.width, p.size, pw)
                    )
                    m_url = _LEADING_FN_PREFIX_RE.match(p.text)
                    search_txt = m_url.group(2).strip() if m_url else p.text
                else:
                    p_hdx = 0.0
                    search_txt = p.text
                    cand_lines = (
                        p.lines
                        if p.manual and p.lines
                        else (
                            p.text.split("\n")
                            if p.stacked_acronym and "\n" in p.text
                            else _wrap_text(p.text, p.box.width, p.size, pw)
                        )
                    )
                url_entries = _find_url_line_slices(search_txt, cand_lines, url_token_re)
                if url_entries:
                    p.lines = cand_lines
                    if p.hang_marker:
                        p.hang_dx = p_hdx
                    p.manual = True
                    for _u_str, slices in url_entries:
                        for k_ln, c0, c1 in slices:
                            line_url_slices.setdefault(k_ln, []).append((c0, c1))

            if not p.manual:
                if page.insert_textbox(
                    p.box,
                    p.text,
                    fontname=p_fn,
                    fontsize=p.size,
                    color=p.u.rgb,
                    align=p.align,
                    rotate=p.rotate,
                    lineheight=_lineheight_for(
                        p.box,
                        p.text,
                        p.size,
                        p.rotate,
                        p.bold,
                        tb_lh_override=p.tb_lh,
                        serif_s=p.serif,
                    ),
                ) < 0:
                    # Metric rounding edge case: try slight shrink via insert_textbox first
                    drew_via_shrink = False
                    shrink_floor = max(3.6, p.size * 0.72)
                    cand_s = p.size - 0.25
                    while cand_s >= shrink_floor - 1e-9:
                        if page.insert_textbox(
                            p.box,
                            p.text,
                            fontname=p_fn,
                            fontsize=cand_s,
                            color=p.u.rgb,
                            align=p.align,
                            rotate=p.rotate,
                            lineheight=_lineheight_for(
                                p.box,
                                p.text,
                                cand_s,
                                p.rotate,
                                p.bold,
                                tb_lh_override=p.tb_lh,
                                serif_s=p.serif,
                            ),
                        ) >= 0:
                            p.size = cand_s
                            min_size = min(min_size, p.size)
                            drew_via_shrink = True
                            break
                        cand_s -= 0.25
                    if not drew_via_shrink and not p.rotate:
                        # insert_textbox draws nothing on overflow: draw manually
                        # capped strictly to box height so lines never spill onto rows below.
                        if p.stacked_acronym and "\n" in p.text:
                            raw_lines, raw_hdx = p.text.split("\n"), 0.0
                        else:
                            raw_lines, raw_hdx = _wrap_plan_lines(p, p.box.width, p.size, pw)
                        body_w_ov = max(3.0, p.box.width - raw_hdx)
                        maxlines = 1
                        if p.box.height + 1.2 >= p.span_h * p.size:
                            maxlines = 1 + max(
                                0,
                                int(
                                    (p.box.height + 1.2 - p.span_h * p.size)
                                    // max(0.5, p.lh_step * p.size)
                                ),
                            )
                        if len(raw_lines) > maxlines:
                            kept = raw_lines[:maxlines]
                            tail = kept[-1]
                            while tail and pw(tail + "…", p.size) > body_w_ov:
                                tail = tail[:-1]
                            kept[-1] = (tail + "…") if tail else "…"
                            raw_lines = kept
                            if not p.u.clipped:
                                p.u.clipped = True
                                clipped += 1
                        p.lines = raw_lines
                        p.hang_dx = raw_hdx
                        p.manual = True
            if p.manual:
                for k, ln in enumerate(p.lines):
                    ln_w = pw(ln, p.size)
                    base_y = p.box.y0 + (p.asc + k * p.lh_step) * p.size
                    if p.hang_marker and p.hang_dx > 0.0:
                        if k == 0:
                            page.insert_text(
                                (p.box.x0, base_y),
                                p.hang_marker,
                                fontname=p_fn,
                                fontsize=p.size,
                                color=p.u.rgb,
                            )
                        x_draw = p.box.x0 + p.hang_dx
                    elif p.align == 1:
                        x_draw = p.box.x0 + max(0.0, (p.box.width - ln_w) * 0.5)
                    elif p.align == 2:
                        x_draw = max(p.box.x0, p.box.x1 - ln_w)
                    else:
                        x_draw = p.box.x0
                    if k in line_url_slices and styled_meta is not None:
                        link_rgb, had_underline, ul_rgb = styled_meta
                        eff_link_rgb = link_rgb or p.u.rgb
                        eff_ul_rgb = ul_rgb or eff_link_rgb
                        cur = 0
                        for c0, c1 in sorted(line_url_slices[k]):
                            if c0 > cur:
                                page.insert_text(
                                    (x_draw + pw(ln[:cur], p.size), base_y),
                                    ln[cur:c0],
                                    fontname=p_fn,
                                    fontsize=p.size,
                                    color=p.u.rgb,
                                )
                            ux0 = x_draw + pw(ln[:c0], p.size)
                            ux1 = ux0 + pw(ln[c0:c1], p.size)
                            page.insert_text(
                                (ux0, base_y),
                                ln[c0:c1],
                                fontname=p_fn,
                                fontsize=p.size,
                                color=eff_link_rgb,
                            )
                            if had_underline and ux1 > ux0:
                                ul_w = max(0.65, p.size * 0.065)
                                span_y1 = base_y + abs(p.desc) * p.size
                                ul_y = base_y + max(
                                    abs(p.desc) * p.size + ul_w * 0.5 + 0.55,
                                    p.size * 0.28 + 0.5,
                                )
                                # Clamp redrawn underline strictly above any lower text block
                                # horizontally overlapping [ux0, ux1] so it stays cleanly in
                                # the inter-line corridor and never clips the next line's top.
                                next_top = None
                                for q in plans:
                                    if q is p:
                                        continue
                                    q_ext = extent(q)
                                    if (
                                        _overlap1d(ux0, ux1, q_ext.x0, q_ext.x1) > 0.5
                                        and q_ext.y0 >= base_y - 1.0
                                    ):
                                        q_safe_top = (
                                            q_ext.y0
                                            + max(0.0, q_ext.height * 0.05)
                                            - ul_w * 0.5
                                            - 0.15
                                        )
                                        if next_top is None or q_safe_top < next_top:
                                            next_top = q_safe_top
                                for st in static_text_obs:
                                    if (
                                        _overlap1d(ux0, ux1, st.x0, st.x1) > 0.5
                                        and st.y0 >= base_y - 1.0
                                    ):
                                        st_safe_top = (
                                            st.y0
                                            + max(0.0, st.height * 0.05)
                                            - ul_w * 0.5
                                            - 0.15
                                        )
                                        if next_top is None or st_safe_top < next_top:
                                            next_top = st_safe_top
                                if next_top is not None and ul_y > next_top:
                                    min_safe_y = (
                                        span_y1
                                        - p.span_h * p.size * 0.04
                                        + ul_w * 0.5
                                    )
                                    if next_top >= min_safe_y:
                                        ul_y = min(ul_y, next_top)
                                    else:
                                        ul_y = 0.5 * (
                                            (span_y1 - p.span_h * p.size * 0.055)
                                            + (next_top + ul_w * 0.5 + 0.15)
                                        )
                                page.draw_line(
                                    (ux0, ul_y),
                                    (ux1, ul_y),
                                    color=eff_ul_rgb,
                                    width=ul_w,
                                    overlay=True,
                                )
                            cur = c1
                        if cur < len(ln):
                            page.insert_text(
                                (x_draw + pw(ln[:cur], p.size), base_y),
                                ln[cur:],
                                fontname=p_fn,
                                fontsize=p.size,
                                color=p.u.rgb,
                            )
                    else:
                        page.insert_text(
                            (x_draw, base_y),
                            ln,
                            fontname=p_fn,
                            fontsize=p.size,
                            color=p.u.rgb,
                        )

        if relocated_markers and not raster:
            _reloc_fn = _ensure_font_inserted(page, "tgt", _inserted_page_fonts)
            drawn_reloc_uids: set[int] = set()
            for bp_m, m_u in relocated_markers:
                if id(m_u) in drawn_reloc_uids:
                    continue
                drawn_reloc_uids.add(id(m_u))
                m_raw = (m_u.text or "").strip()
                m_glyph = {"·": "•", "･": "・"}.get(m_raw, m_raw)
                m_base_y = bp_m.box.y0 + bp_m.asc * bp_m.size
                scale_ratio = bp_m.size / max(1.0, bp_m.u.size)
                glyph_scale = 0.76 if m_glyph == "•" else 1.0
                m_draw_sz = max(3.6, round(m_u.size * scale_ratio * glyph_scale, 2))
                page.insert_text(
                    (m_u.bbox[0], m_base_y),
                    m_glyph,
                    fontname=_reloc_fn,
                    fontsize=m_draw_sz,
                    color=m_u.rgb,
                )

        # Restore hyperlinks removed when apply_redactions erased overlapping source spans.
        if saved_links:
            existing_link_sigs = {
                (
                    round(lnk["from"].x0, 1),
                    round(lnk["from"].y0, 1),
                    lnk.get("uri", ""),
                    lnk.get("page", -1),
                )
                for lnk in page.get_links()
                if lnk.get("from") is not None
            }
            plan_by_uid = {id(p.u): p for p in plans}
            used_url_idx_by_uid: dict[int, set[int]] = {}
            for orig_lnk, owner_u, _link_rgb, _had_ul, _ul_rgb in saved_links:
                lrect = orig_lnk.get("from")
                if lrect is None:
                    continue
                sig = (
                    round(lrect.x0, 1),
                    round(lrect.y0, 1),
                    orig_lnk.get("uri", ""),
                    orig_lnk.get("page", -1),
                )
                if sig in existing_link_sigs:
                    continue
                p = plan_by_uid.get(id(owner_u))
                target_rects: list = []
                matched_url: str | None = None
                if p is not None and not p.rotate:
                    pw_l = _w_for(p)
                    if p.hang_marker:
                        drawn_lines, l_hdx = (
                            (p.lines, p.hang_dx)
                            if (p.manual and p.lines)
                            else _wrap_plan_lines(p, p.box.width, p.size, pw_l)
                        )
                        m_ul = _LEADING_FN_PREFIX_RE.match(p.text)
                        search_l_txt = m_ul.group(2).strip() if m_ul else p.text
                    else:
                        l_hdx = 0.0
                        search_l_txt = p.text
                        drawn_lines = (
                            p.lines
                            if p.manual and p.lines
                            else _wrap_text(p.text, p.box.width, p.size, pw_l)
                        )
                    url_entries = _find_url_line_slices(
                        search_l_txt, drawn_lines, url_token_re
                    )
                    if url_entries:
                        used_set = used_url_idx_by_uid.setdefault(id(owner_u), set())
                        orig_uri = orig_lnk.get("uri", "")
                        chosen_idx = next(
                            (
                                idx
                                for idx, (u_str, _) in enumerate(url_entries)
                                if idx not in used_set
                                and orig_uri
                                and (orig_uri.startswith(u_str) or u_str.startswith(orig_uri))
                            ),
                            next(
                                (
                                    idx
                                    for idx in range(len(url_entries))
                                    if idx not in used_set
                                ),
                                0,
                            ),
                        )
                        used_set.add(chosen_idx)
                        matched_url, slices = url_entries[chosen_idx]
                        for k, c0, c1 in slices:
                            ln = drawn_lines[k]
                            lx0 = (
                                p.box.x0 + max(0.0, (p.box.width - pw_l(ln, p.size)) * 0.5)
                                if p.align == 1
                                else (p.box.x0 + l_hdx)
                            )
                            ux0 = lx0 + pw_l(ln[:c0], p.size)
                            ux1 = ux0 + pw_l(ln[c0:c1], p.size)
                            uy0 = p.box.y0 + k * p.lh_step * p.size
                            uy1 = uy0 + p.lh_step * p.size
                            tr = pymupdf.Rect(ux0, uy0, ux1, uy1) & page.rect
                            if not tr.is_empty:
                                target_rects.append(tr)
                    if not target_rects:
                        tr = extent(p) & page.rect
                        if not tr.is_empty:
                            target_rects.append(tr)
                else:
                    tr = pymupdf.Rect(lrect) & page.rect
                    if not tr.is_empty:
                        target_rects.append(tr)
                if not target_rects:
                    continue
                kind = orig_lnk.get("kind")
                for target_rect in target_rects:
                    new_lnk: dict = {"kind": kind, "from": target_rect}
                    if kind == pymupdf.LINK_URI:
                        uri = orig_lnk.get("uri", "")
                        if matched_url and (
                            orig_lnk.get("xref", 0) == 0
                            or (
                                uri.startswith(matched_url)
                                and uri[len(matched_url) :]
                                .upper()
                                .startswith(("%EF%BC%89", "%E3%80%81", "%E3%80%82"))
                            )
                        ):
                            uri = matched_url
                        if not uri:
                            continue
                        new_lnk["uri"] = uri
                    elif kind == pymupdf.LINK_GOTO:
                        new_lnk["page"] = orig_lnk.get("page", 0)
                        if orig_lnk.get("to") is not None:
                            new_lnk["to"] = orig_lnk["to"]
                    elif kind == pymupdf.LINK_NAMED:
                        if orig_lnk.get("name"):
                            new_lnk["name"] = orig_lnk["name"]
                    else:
                        continue
                    try:
                        page.insert_link(new_lnk)
                    except Exception as exc:  # pragma: no cover
                        logger.debug("Link restore skipped: %s", exc)

    finally:
        scratch.close()
    LAST_TYPESET_STATS = {
        "page": page.number,
        "units_drawn": len(plans),
        "collisions_before": len(before_pairs),
        "collisions_after": len(after_pairs),
        "truncated": sum(1 for p in plans if p.truncated),
        "min_size": min_size,
        "layout_mode": layout_mode,
        "harmonized": n_harmonized,
        "rich_units_drawn": rich_drawn,
        "redaction_missing_skipped": len(redaction_missing),
        "overflow_candidates": collect_overflow_rephrase_candidates(
            plans, layout_mode=layout_mode
        ),
    }
    if before_pairs:
        logger.info(
            "[vision] page %d: resolved %d text collision(s), min size %.1fpt",
            page.number, len(before_pairs), min_size or 0.0,
        )
    return clipped


# ── PDF Metadata & TOC Hygiene ───────────────────────────────────────────────

_METADATA_SRC_SCRIPTS: dict[str, re.Pattern[str]] = {
    "ja": re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uff66-\uff9f]"),
    "zh": re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]"),
    "ko": re.compile(r"[\uac00-\ud7af\u1100-\u11ff]"),
    "th": re.compile(r"[\u0e00-\u0e7f]"),
    "ru": re.compile(r"[\u0400-\u04ff]"),
    "ar": re.compile(r"[\u0600-\u06ff]"),
}
_DECORATIVE_BRACKETS_RE = re.compile(r"[\u3010\u3011]")


def _has_metadata_source_script(text: str, source_lang: str) -> bool:
    """Return True when ``text`` contains source-script characters (excluding 【】)."""
    cleaned = _DECORATIVE_BRACKETS_RE.sub("", text or "")
    if not cleaned.strip():
        return False
    if source_lang == "auto":
        return any(p.search(cleaned) for p in _METADATA_SRC_SCRIPTS.values())
    pat = _METADATA_SRC_SCRIPTS.get(source_lang)
    return bool(pat and pat.search(cleaned))


def _strip_metadata_source_script(text: str, source_lang: str) -> str:
    """Remove remaining source-script characters while preserving ASCII/target text."""
    out = text
    pats = (
        list(_METADATA_SRC_SCRIPTS.values())
        if source_lang == "auto"
        else ([_METADATA_SRC_SCRIPTS[source_lang]] if source_lang in _METADATA_SRC_SCRIPTS else [])
    )
    for pat in pats:
        out = pat.sub(" ", out)
    return " ".join(out.split()).strip(" -_:/|")


def clean_pdf_metadata_and_toc(
    doc,
    segments: list[dict] | None,
    source_lang: str,
    out_path: str = "",
    src_doc=None,
) -> None:
    """Clean source-language residue from PDF ``/Info`` metadata and TOC bookmarks.

    Preserves ``author``, ``creator``, and ``producer`` untouched; translates or
    clears ``title``, ``subject``, and ``keywords`` as well as ``doc.get_toc()``
    entries so translated PDFs never display untranslated window titles/bookmarks.
    """
    from infitrans.engine.reconstructor._common import (  # noqa: PLC0415
        build_translation_map,
        replace_in_text,
    )

    segs = segments or []
    tmap = build_translation_map(segs)

    first_clean_heading = ""
    for seg in segs:
        cand = (seg.get("translated_text") or "").strip()
        if 2 <= len(cand) <= 120 and not _has_metadata_source_script(cand, source_lang):
            first_clean_heading = cand
            break

    clean_stem = ""
    if out_path:
        stem = os.path.splitext(os.path.basename(out_path))[0].strip()
        if stem and not _has_metadata_source_script(stem, source_lang):
            clean_stem = stem

    meta = dict(doc.metadata or {})
    if src_doc is not None:
        src_meta = dict(src_doc.metadata or {})
        for keep_key in ("author", "creator", "producer"):
            if not meta.get(keep_key) and src_meta.get(keep_key):
                meta[keep_key] = src_meta[keep_key]
        for text_key in ("title", "subject", "keywords"):
            if not meta.get(text_key) and src_meta.get(text_key):
                meta[text_key] = src_meta[text_key]

    meta_changed = False
    for key in ("title", "subject", "keywords"):
        raw_val = (meta.get(key) or "").strip()
        if not raw_val:
            continue
        replaced = (
            (replace_in_text(raw_val, tmap) or raw_val).strip() if tmap else raw_val
        )
        if replaced != raw_val and not _has_metadata_source_script(replaced, source_lang):
            meta[key] = replaced
            meta_changed = True
        elif _has_metadata_source_script(replaced, source_lang):
            if key == "title":
                fallback = first_clean_heading or clean_stem or _strip_metadata_source_script(
                    replaced, source_lang
                )
                meta[key] = fallback
            else:
                meta[key] = _strip_metadata_source_script(replaced, source_lang)
            meta_changed = True

    if meta_changed:
        try:
            doc.set_metadata(meta)
        except Exception as exc:  # pragma: no cover
            logger.debug("PDF set_metadata skipped: %s", exc)

    try:
        toc = doc.get_toc()
        if not toc and src_doc is not None:
            src_toc = src_doc.get_toc()
            if src_toc:
                max_page = max(1, len(doc))
                toc = [
                    [lvl, title, min(max(1, int(pno)), max_page)]
                    for lvl, title, pno in src_toc
                ]
        if toc:
            toc_changed = src_doc is not None and not doc.get_toc()
            for entry in toc:
                if len(entry) < 3 or not isinstance(entry[1], str):
                    continue
                orig_title = entry[1].strip()
                if not orig_title:
                    continue
                new_title = (
                    (replace_in_text(orig_title, tmap) or orig_title).strip()
                    if tmap
                    else orig_title
                )
                if _has_metadata_source_script(new_title, source_lang):
                    stripped = _strip_metadata_source_script(new_title, source_lang)
                    new_title = stripped if stripped else f"Page {entry[2]}"
                if new_title != entry[1]:
                    entry[1] = new_title
                    toc_changed = True
            if toc_changed:
                doc.set_toc(toc)
    except Exception as exc:  # pragma: no cover
        logger.debug("PDF TOC hygiene skipped: %s", exc)


# ── Native Pixel-Preserving Raster DTP Engine ───────────────────────────────

_PIL_FONT_CACHE: dict[tuple[str, int], object] = {}
_FONT_FACE_CACHE: dict[str, object] = {}
_INLINE_BADGE_PREFIX_RE = re.compile(r"^\s*([(\[（【][^)\]）】]{1,28}[)\]）】])\s*(.*)$")
_INLINE_BADGE_SUFFIX_RE = re.compile(r"^(.*?)\s*([(\[（【][^)\]）】]{1,28}[)\]）】])\s*$")


def _select_font_file_for_text(
    base_font_path: str, bold: bool, text: str, serif: bool = False
) -> str:
    """Choose a crisp Regular/Bold TTF when it covers 100% of `text`, else `base_font_path`."""
    if not text:
        return base_font_path
    pymupdf = _require_pymupdf()
    serif_candidates = (
        [
            "/usr/share/fonts/truetype/noto/NotoSerif-Bold.ttf",
            "/System/Library/Fonts/Supplemental/Georgia Bold.ttf",
            "/Library/Fonts/Georgia Bold.ttf",
            "/System/Library/Fonts/Supplemental/Times New Roman Bold.ttf",
            "/Library/Fonts/Times New Roman Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",
        ]
        if bold
        else [
            "/usr/share/fonts/truetype/noto/NotoSerif-Regular.ttf",
            "/System/Library/Fonts/Supplemental/Georgia.ttf",
            "/Library/Fonts/Georgia.ttf",
            "/System/Library/Fonts/Supplemental/Times New Roman.ttf",
            "/Library/Fonts/Times New Roman.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf",
        ]
    )
    sans_candidates = (
        [
            "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
            "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
            "/Library/Fonts/Arial Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
            "/usr/share/fonts/truetype/noto/NotoSansArabic-Bold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansThai-Bold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansDevanagari-Bold.ttf",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        ]
        if bold
        else [
            "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
            "/System/Library/Fonts/Supplemental/Arial.ttf",
            "/Library/Fonts/Arial.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/truetype/noto/NotoSansArabic-Regular.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansThai-Regular.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansDevanagari-Regular.ttf",
        ]
    )
    preferred = (serif_candidates + sans_candidates) if serif else sans_candidates
    for cand in preferred:
        if not cand or not os.path.exists(cand):
            continue
        face = _FONT_FACE_CACHE.get(cand)
        if face is None:
            try:
                face = pymupdf.Font(fontfile=cand)
                _FONT_FACE_CACHE[cand] = face
            except Exception:
                continue
        if all( ch.isspace() or face.has_glyph(ord(ch)) for ch in text ):
            return cand
    return base_font_path


def _get_pil_font(font_file: str, size_px: int):
    from PIL import ImageFont  # noqa: PLC0415

    sz = max(8, int(round(size_px)))
    key = (font_file, sz)
    cached = _PIL_FONT_CACHE.get(key)
    if cached is None:
        cached = ImageFont.truetype(font_file, sz)
        _PIL_FONT_CACHE[key] = cached
    return cached


def _build_ui_protection_mask(orig_rgb, ui_components: list) -> object:
    """Build boolean mask `m_ui` protecting all invariant UI chrome, icons, and rules."""
    import numpy as np  # noqa: PLC0415

    from infitrans.engine.layout_preservation.models import UIComponentType  # noqa: PLC0415

    h, w = orig_rgb.shape[:2]
    m_ui = np.zeros((h, w), dtype=bool)

    for c in ui_components:
        x0, y0, x1, y1 = (
            max(0, min(w, int(c.bbox[0]))),
            max(0, min(h, int(c.bbox[1]))),
            max(0, min(w, int(c.bbox[2]))),
            max(0, min(h, int(c.bbox[3]))),
        )
        if x1 <= x0 or y1 <= y0:
            continue
        ct = c.comp_type
        if ct in (
            UIComponentType.ICON,
            UIComponentType.RADIO_BUTTON,
            UIComponentType.CHECKBOX,
        ):
            m_ui[y0:y1, x0:x1] = True
        elif ct == UIComponentType.INPUT_FIELD:
            bw = 3
            m_ui[y0 : min(y1, y0 + bw), x0:x1] = True
            m_ui[max(y0, y1 - bw) : y1, x0:x1] = True
            m_ui[y0:y1, x0 : min(x1, x0 + bw)] = True
            m_ui[y0:y1, max(x0, x1 - bw) : x1] = True
        elif ct == UIComponentType.SHADED_DROPZONE:
            bw = 6
            m_ui[y0 : min(y1, y0 + bw), x0:x1] = True
            m_ui[max(y0, y1 - bw) : y1, x0:x1] = True
            m_ui[y0:y1, x0 : min(x1, x0 + bw)] = True
            m_ui[y0:y1, max(x0, x1 - bw) : x1] = True
        elif ct in (UIComponentType.WHITE_CARD, UIComponentType.CARD):
            bw = 4
            m_ui[y0 : min(y1, y0 + bw), x0:x1] = True
            m_ui[max(y0, y1 - bw) : y1, x0:x1] = True
            m_ui[y0:y1, x0 : min(x1, x0 + bw)] = True
            m_ui[y0:y1, max(x0, x1 - bw) : x1] = True
        elif ct in (UIComponentType.BUTTON_CONTAINER, UIComponentType.BUTTON):
            cap = min(6, max(2, (x1 - x0) // 6))
            m_ui[y0 : min(y1, y0 + 3), x0:x1] = True
            m_ui[max(y0, y1 - 3) : y1, x0:x1] = True
            m_ui[y0:y1, x0 : min(x1, x0 + cap)] = True
            m_ui[y0:y1, max(x0, x1 - cap) : x1] = True

    # Protect thin structural horizontal (>=64px) and vertical (>=48px) rules/box walls
    row_med = np.median(orig_rgb, axis=1)
    h_contrast = np.max(np.abs(orig_rgb.astype(np.int16) - row_med[:, None, :].astype(np.int16)), axis=2) > 20
    for y in range(2, h - 2):
        if int(h_contrast[y].sum()) < 64:
            continue
        edges = np.flatnonzero(np.diff(np.concatenate(([0], h_contrast[y].view(np.uint8), [0]))))
        for idx in range(0, len(edges), 2):
            rx0, rx1 = int(edges[idx]), int(edges[idx + 1])
            if rx1 - rx0 >= 64:
                above = float(h_contrast[max(0, y - 3) : y - 1, rx0:rx1].mean()) if y >= 3 else 0.0
                below = float(h_contrast[y + 2 : min(h, y + 4), rx0:rx1].mean()) if y + 3 < h else 0.0
                if above < 0.15 and below < 0.15:
                    m_ui[max(0, y - 1) : min(h, y + 2), rx0:rx1] = True

    col_med = np.median(orig_rgb, axis=0)
    v_contrast = np.max(np.abs(orig_rgb.astype(np.int16) - col_med[None, :, :].astype(np.int16)), axis=2) > 20
    for x in range(2, w - 2):
        if int(v_contrast[:, x].sum()) < 48:
            continue
        edges = np.flatnonzero(np.diff(np.concatenate(([0], v_contrast[:, x].view(np.uint8), [0]))))
        for idx in range(0, len(edges), 2):
            ry0, ry1 = int(edges[idx]), int(edges[idx + 1])
            if ry1 - ry0 >= 48:
                left = float(v_contrast[ry0:ry1, max(0, x - 3) : x - 1].mean()) if x >= 3 else 0.0
                right = float(v_contrast[ry0:ry1, x + 2 : min(w, x + 4)].mean()) if x + 3 < w else 0.0
                if left < 0.15 and right < 0.15:
                    m_ui[ry0:ry1, max(0, x - 1) : min(w, x + 2)] = True

    return m_ui


def _measure_unit_colors(
    crop_rgb,
    local_bg,
    ui_submask=None,
) -> tuple[tuple[int, int, int], tuple[int, int, int] | None, str]:
    """Measure crisp foreground RGB and optional inline `#d52727` badge RGB + side."""
    import numpy as np  # noqa: PLC0415

    bg_arr = np.asarray(local_bg, dtype=np.int16).reshape(1, 1, 3)
    diff = np.max(np.abs(crop_rgb.astype(np.int16) - bg_arr), axis=2)
    valid = diff > 22
    if ui_submask is not None and ui_submask.shape == valid.shape:
        valid &= ~ui_submask
    if not np.any(valid):
        valid = diff > 10
        if ui_submask is not None and ui_submask.shape == valid.shape:
            valid &= ~ui_submask
    if not np.any(valid):
        return (51, 51, 51), None, ""

    rgb_i16 = crop_rgb.astype(np.int16)
    redness = rgb_i16[:, :, 0] - np.maximum(rgb_i16[:, :, 1], rgb_i16[:, :, 2])
    red_mask = valid & (redness >= 70) & (rgb_i16[:, :, 1] < 110) & (rgb_i16[:, :, 2] < 110)
    non_red_mask = valid & (redness < 45)

    # Check if local_bg itself is NOT red/orange so orange notice text isn't misread as dual-color
    if int(red_mask.sum()) >= 12 and int(non_red_mask.sum()) >= 12:
        nr_diffs = diff[non_red_mask]
        nr_q = 80 if nr_diffs.size >= 16 else 65
        nr_thresh = float(np.percentile(nr_diffs, nr_q))
        nr_core = non_red_mask & (diff >= nr_thresh)
        main_px = crop_rgb[nr_core] if np.any(nr_core) else crop_rgb[non_red_mask]
        main_rgb = tuple(int(round(v)) for v in np.median(main_px, axis=0))

        r_scores = redness[red_mask]
        r_q = 75 if r_scores.size >= 16 else 55
        r_thresh = float(np.percentile(r_scores, r_q))
        r_core = red_mask & (redness >= r_thresh)
        badge_px = crop_rgb[r_core] if np.any(r_core) else crop_rgb[red_mask]
        badge_rgb = tuple(int(round(v)) for v in np.median(badge_px, axis=0))

        _, red_xs = np.where(red_mask)
        _, nr_xs = np.where(non_red_mask)
        side = "prefix" if float(red_xs.mean()) < float(nr_xs.mean()) else "suffix"
        return main_rgb, badge_rgb, side

    v_diffs = diff[valid]
    core_q = 85 if v_diffs.size >= 20 else 70
    core_thresh = float(np.percentile(v_diffs, core_q))
    core = valid & (diff >= core_thresh)
    px = crop_rgb[core] if np.any(core) else crop_rgb[valid]
    main_rgb = tuple(int(round(v)) for v in np.median(px, axis=0))
    return main_rgb, None, ""


def _measure_fwhm_stroke_width(
    crop_rgb, local_bg, ui_submask=None, min_px: int = 20
) -> float:
    """Measure adaptive-FWHM Cauchy-Crofton stroke width (`2 * area / perimeter`) in pixels."""
    import numpy as np  # noqa: PLC0415

    if crop_rgb.shape[0] < 6 or crop_rgb.shape[1] < 6:
        return 0.0
    bg_arr = np.asarray(local_bg, dtype=np.int16).reshape(1, 1, 3)
    diff = np.max(np.abs(crop_rgb.astype(np.int16) - bg_arr), axis=2)
    if ui_submask is not None and ui_submask.shape == diff.shape:
        diff = np.where(ui_submask, 0, diff)
    valid = diff > 35
    if int(valid.sum()) < min_px:
        return 0.0
    peak = float(np.percentile(diff[valid], 90))
    fg = diff >= max(55.0, peak * 0.45)
    area = float(fg.sum())
    if area < min_px:
        return 0.0
    pad = np.pad(fg, 1, constant_values=False)
    perim = float(
        np.sum(pad[:, 1:] != pad[:, :-1]) + np.sum(pad[1:, :] != pad[:-1, :])
    )
    return (2.0 * area / perim) if perim > 0.0 else 0.0


def _is_bold_stroke_crop(
    crop_rgb, local_bg, ui_submask=None, dpi_scale: float = 1.0
) -> bool:
    """Detect bold stroke weight via 1x 2x2 core fraction or HiDPI FWHM stroke width."""
    import numpy as np  # noqa: PLC0415

    if crop_rgb.shape[0] < 4 or crop_rgb.shape[1] < 4:
        return False
    if dpi_scale > 1.15 and crop_rgb.shape[0] >= 8 and crop_rgb.shape[1] >= 8:
        min_px = int(round(24 * max(1.0, dpi_scale)))
        sw = _measure_fwhm_stroke_width(
            crop_rgb, local_bg, ui_submask=ui_submask, min_px=min_px
        )
        return (sw / dpi_scale) >= 1.28

    bg_arr = np.asarray(local_bg, dtype=np.int16).reshape(1, 1, 3)
    fg = np.max(np.abs(crop_rgb.astype(np.int16) - bg_arr), axis=2) > 55
    if ui_submask is not None and ui_submask.shape == fg.shape:
        fg &= ~ui_submask
    fg_sum = int(fg.sum())
    if fg_sum < 24:
        return False
    core22 = fg[:-1, :-1] & fg[1:, :-1] & fg[:-1, 1:] & fg[1:, 1:]
    return (float(core22.sum()) / float(fg_sum)) >= 0.44


def _estimate_raster_dpi_scale(
    units: list[Unit], orig_rgb=None, m_ui=None
) -> tuple[float, float]:
    """Return `(dpi_scale, ref_h)` from grounded body heights & regular stroke widths."""
    import numpy as np  # noqa: PLC0415

    body_u = [
        u
        for u in units
        if u.dtp_role
        in ("card_text", "page_text", "placeholder", "dropzone_caption", "banner_center")
        and (u.bbox[3] - u.bbox[1]) >= 10
    ]
    if not body_u:
        btn_ths = [
            float(u.bbox[3] - u.bbox[1])
            for u in units
            if u.dtp_role == "button" and (u.bbox[3] - u.bbox[1]) >= 10
        ]
        if btn_ths and float(np.median(btn_ths)) >= 25.0:
            ref_h = float(np.median(btn_ths))
            return ref_h / 15.5, ref_h
        return 1.0, 17.0

    body_ths = sorted(float(u.bbox[3] - u.bbox[1]) for u in body_u)
    if len(body_ths) == 1:
        h0 = body_ths[0]
        if h0 < 23.0:
            return 1.0, 17.0
        if orig_rgb is not None:
            h_img, w_img = orig_rgb.shape[:2]
            bx0, by0, bx1, by1 = [int(round(v)) for v in body_u[0].bbox]
            sub = orig_rgb[
                max(0, by0 - 2) : min(h_img, by1 + 2),
                max(0, bx0 - 2) : min(w_img, bx1 + 2),
            ]
            if sub.size:
                bpx = np.concatenate([sub[0], sub[-1], sub[:, 0], sub[:, -1]], axis=0)
                lbg = np.median(bpx, axis=0)
                ui_sub = None if m_ui is None else m_ui[by0:by1, bx0:bx1]
                sw0 = _measure_fwhm_stroke_width(orig_rgb[by0:by1, bx0:bx1], lbg, ui_sub)
                if 0.0 < (sw0 / h0) <= 0.092:
                    return max(sw0, h0 / 15.5), h0
                if sw0 >= 3.4 or h0 >= 36.0:
                    return max(1.5, h0 / 19.0), h0
            return 1.0, 17.0
        return (h0 / 15.0, h0) if h0 >= 26.0 else (1.0, 17.0)

    # Group non-heading body lines within [p_low, p_low * 1.34] so mixed ASCII cap-height
    # (~0.76 * em) and CJK em-height resolve to full body em_h while excluding headings.
    p_low = body_ths[0] if len(body_ths) <= 3 else float(np.percentile(body_ths, 35))
    body_band = [h for h in body_ths if h <= p_low * 1.34]
    em_h = float(np.percentile(body_band, 80)) if body_band else p_low
    if em_h <= 19.0:
        return 1.0, 17.0

    h_scale = em_h / 15.0
    if orig_rgb is not None:
        h_img, w_img = orig_rgb.shape[:2]
        sws: list[tuple[float, float]] = []
        for u in body_u:
            uh = float(u.bbox[3] - u.bbox[1])
            if uh <= p_low * 1.34:
                bx0, by0, bx1, by1 = [int(round(v)) for v in u.bbox]
                sub = orig_rgb[
                    max(0, by0 - 2) : min(h_img, by1 + 2),
                    max(0, bx0 - 2) : min(w_img, bx1 + 2),
                ]
                if sub.size:
                    bpx = np.concatenate([sub[0], sub[-1], sub[:, 0], sub[:, -1]], axis=0)
                    lbg = np.median(bpx, axis=0)
                    ui_sub = None if m_ui is None else m_ui[by0:by1, bx0:bx1]
                    sw = _measure_fwhm_stroke_width(
                        orig_rgb[by0:by1, bx0:bx1], lbg, ui_sub
                    )
                    if sw > 0.0:
                        sws.append((sw, uh))
        if sws:
            reg_sws = [sw for sw, uh in sws if (sw / uh) <= 0.112]
            if reg_sws:
                sw_ref = float(np.median(reg_sws))
                dpi_scale = (
                    (h_scale + sw_ref) * 0.5
                    if abs(sw_ref - h_scale) <= 0.35
                    else max(h_scale * 0.85, min(h_scale * 1.45, sw_ref))
                )
                return dpi_scale, em_h
    return em_h / 14.5, em_h


def _rgb_to_int(rgb: tuple[int, int, int]) -> int:
    return (int(rgb[0]) & 255) << 16 | (int(rgb[1]) & 255) << 8 | (int(rgb[2]) & 255)


def _merge_same_line_boxes(
    boxes: list[tuple[int, int, int, int]],
    max_gap_x: int = 24,
    blocked_x_spans_fn=None,
) -> list[tuple[int, int, int, int]]:
    """Merge boxes sharing >=50% vertical overlap within `max_gap_x` unless blocked."""
    if len(boxes) <= 1:
        return boxes
    ordered = sorted(boxes, key=lambda b: ((b[1] + b[3]) / 2.0, b[0]))
    lines: list[list[tuple[int, int, int, int]]] = []
    for b in ordered:
        placed = False
        for ln in lines:
            ly0 = min(x[1] for x in ln)
            ly1 = max(x[3] for x in ln)
            ov = min(b[3], ly1) - max(b[1], ly0)
            if ov >= 0.45 * min(max(1, b[3] - b[1]), max(1, ly1 - ly0)):
                ln.append(b)
                placed = True
                break
        if not placed:
            lines.append([b])

    merged: list[tuple[int, int, int, int]] = []
    for ln in lines:
        ln.sort(key=lambda b: b[0])
        cur = list(ln[0])
        for nxt in ln[1:]:
            gap = nxt[0] - cur[2]
            blocked = (
                blocked_x_spans_fn(cur[2], nxt[0], min(cur[1], nxt[1]), max(cur[3], nxt[3]))
                if blocked_x_spans_fn is not None
                else False
            )
            if gap <= max_gap_x and not blocked:
                cur = [
                    min(cur[0], nxt[0]),
                    min(cur[1], nxt[1]),
                    max(cur[2], nxt[2]),
                    max(cur[3], nxt[3]),
                ]
            else:
                merged.append((cur[0], cur[1], cur[2], cur[3]))
                cur = list(nxt)
        merged.append((cur[0], cur[1], cur[2], cur[3]))
    return merged


def _extract_tight_ink_boxes(
    ink_mask,
    offset_x: int,
    offset_y: int,
    dilate_x: int,
    dilate_y: int,
    barrier_submask=None,
    min_w: int = 6,
    min_h: int = 6,
    min_area: int = 32,
) -> list[tuple[int, int, int, int]]:
    """Find tight ink bboxes from `ink_mask` without bridging across `barrier_submask`."""
    import numpy as np  # noqa: PLC0415

    from infitrans.engine.layout_preservation.classifier import (  # noqa: PLC0415
        _get_connected_components,
    )

    if not np.any(ink_mask):
        return []
    blob = _dilate(_dilate(ink_mask.astype(np.uint8), dilate_x, 1), dilate_y, 0) > 0
    if barrier_submask is not None and barrier_submask.shape == blob.shape:
        blob &= ~barrier_submask
    out: list[tuple[int, int, int, int]] = []
    for bx0, by0, bx1, by1, comp_mask in _get_connected_components(blob):
        patch = ink_mask[by0:by1, bx0:bx1] & comp_mask
        if not np.any(patch):
            continue
        ys, xs = np.where(patch)
        tx0 = int(xs.min()) + bx0 + offset_x
        ty0 = int(ys.min()) + by0 + offset_y
        tx1 = int(xs.max()) + bx0 + offset_x + 1
        ty1 = int(ys.max()) + by0 + offset_y + 1
        if (tx1 - tx0) < min_w or (ty1 - ty0) < min_h or (tx1 - tx0) * (ty1 - ty0) < min_area:
            continue
        out.append((tx0, ty0, tx1, ty1))
    return out


def _ground_raster_dtp(
    orig_rgb,
    ui_components: list,
    m_ui,
    page_no: int = 0,
) -> tuple[list[Unit], list[dict]]:
    """Ground text units in native pixel coordinates while respecting UI components."""
    import numpy as np  # noqa: PLC0415

    from infitrans.engine import facts  # noqa: PLC0415
    from infitrans.engine.layout_preservation.models import UIComponentType  # noqa: PLC0415

    h, w = orig_rgb.shape[:2]
    bg = facts.page_background(orig_rgb)
    bands = facts.colour_bands(orig_rgb, bg)
    claimed = m_ui.copy()

    # Also build a control barrier mask covering entire interiors of discrete controls
    # so horizontal dilation inside cards NEVER jumps across a radio, checkbox, input, or icon.
    ctrl_barrier = m_ui.copy()
    for c in ui_components:
        if c.comp_type in (
            UIComponentType.ICON,
            UIComponentType.RADIO_BUTTON,
            UIComponentType.CHECKBOX,
            UIComponentType.INPUT_FIELD,
            UIComponentType.BUTTON_CONTAINER,
            UIComponentType.BUTTON,
            UIComponentType.SHADED_DROPZONE,
        ):
            cx0, cy0, cx1, cy1 = (
                max(0, min(w, int(c.bbox[0]))),
                max(0, min(h, int(c.bbox[1]))),
                max(0, min(w, int(c.bbox[2]))),
                max(0, min(h, int(c.bbox[3]))),
            )
            ctrl_barrier[cy0:cy1, cx0:cx1] = True

    def _is_blocked_between(xa: int, xb: int, ya: int, yb: int) -> bool:
        if xb <= xa:
            return False
        return bool(np.any(ctrl_barrier[max(0, ya) : min(h, yb), max(0, xa) : min(w, xb)]))

    raw_units: list[Unit] = []

    def _add_unit(
        tbbox: tuple[int, int, int, int],
        local_bg_rgb,
        role: str,
        align: str = "left",
        bold: bool = False,
        on_band: bool = False,
        container: tuple[int, int, int, int] | None = None,
        anchor_cx: float | None = None,
    ) -> None:
        tx0, ty0, tx1, ty1 = tbbox
        crop = orig_rgb[ty0:ty1, tx0:tx1]
        ui_sub = m_ui[ty0:ty1, tx0:tx1]
        main_rgb, badge_rgb, badge_side = _measure_unit_colors(crop, local_bg_rgb, ui_sub)
        raw_units.append(
            Unit(
                id=0,
                text="",
                bbox=[float(tx0), float(ty0), float(tx1), float(ty1)],
                size=max(10.0, (ty1 - ty0) * 0.85),
                color=_rgb_to_int(main_rgb),
                page=page_no,
                on_band=on_band,
                dtp_role=role,
                dtp_align=align,
                dtp_bold=bold,
                dtp_container=container,
                dtp_anchor_cx=anchor_cx,
                badge_color=badge_rgb,
                badge_side=badge_side,
            )
        )

    # Pass 1: Buttons
    for c in ui_components:
        if c.comp_type not in (UIComponentType.BUTTON_CONTAINER, UIComponentType.BUTTON):
            continue
        bx0, by0, bx1, by1 = [int(v) for v in c.bbox]
        ix0, iy0, ix1, iy1 = max(0, bx0 + 6), max(0, by0 + 3), min(w, bx1 - 6), min(h, by1 - 3)
        if ix1 - ix0 >= 8 and iy1 - iy0 >= 6:
            sub = orig_rgb[iy0:iy1, ix0:ix1]
            border = np.concatenate([sub[0], sub[-1], sub[:, 0], sub[:, -1]], axis=0)
            btn_bg = np.median(border, axis=0)
            ink = (
                np.max(np.abs(sub.astype(np.int16) - btn_bg.astype(np.int16)), axis=2) > 35
            ) & (~claimed[iy0:iy1, ix0:ix1])
            if np.any(ink):
                ys, xs = np.where(ink)
                tx0, ty0 = int(xs.min()) + ix0, int(ys.min()) + iy0
                tx1, ty1 = int(xs.max()) + ix0 + 1, int(ys.max()) + iy0 + 1
                if (tx1 - tx0) >= 6 and (ty1 - ty0) >= 6:
                    _add_unit(
                        (tx0, ty0, tx1, ty1),
                        btn_bg,
                        role="button",
                        align="center",
                        bold=True,
                        on_band=True,
                        container=(bx0, by0, bx1, by1),
                        anchor_cx=(bx0 + bx1) / 2.0,
                    )
        claimed[max(0, by0 - 3) : min(h, by1 + 3), max(0, bx0 - 3) : min(w, bx1 + 3)] = True

    # Pass 2: Input fields (pale placeholder hints)
    for c in ui_components:
        if c.comp_type != UIComponentType.INPUT_FIELD:
            continue
        fx0, fy0, fx1, fy1 = [int(v) for v in c.bbox]
        ix0, iy0, ix1, iy1 = max(0, fx0 + 4), max(0, fy0 + 4), min(w, fx1 - 4), min(h, fy1 - 4)
        if ix1 - ix0 >= 16 and iy1 - iy0 >= 8:
            sub = orig_rgb[iy0:iy1, ix0:ix1]
            border = np.concatenate([sub[0], sub[-1], sub[:, 0], sub[:, -1]], axis=0)
            inp_bg = np.median(border, axis=0)
            ink = (
                np.max(np.abs(sub.astype(np.int16) - inp_bg.astype(np.int16)), axis=2) > 18
            ) & (~claimed[iy0:iy1, ix0:ix1])
            sh, sw = ink.shape
            ink[:, ink.sum(axis=0) > 0.85 * sh] = False
            ink[ink.sum(axis=1) > 0.85 * sw, :] = False
            boxes = _extract_tight_ink_boxes(
                ink, ix0, iy0, dilate_x=12, dilate_y=2, min_w=10, min_h=7, min_area=90
            )
            for tb in _merge_same_line_boxes(boxes, max_gap_x=28):
                _add_unit(
                    tb,
                    inp_bg,
                    role="placeholder",
                    align="left",
                    bold=False,
                    on_band=False,
                    container=(fx0, fy0, fx1, fy1),
                )
        claimed[max(0, fy0 - 2) : min(h, fy1 + 2), max(0, fx0 - 2) : min(w, fx1 + 2)] = True

    # Pass 3: Shaded dropzones
    for c in ui_components:
        if c.comp_type != UIComponentType.SHADED_DROPZONE:
            continue
        dx0, dy0, dx1, dy1 = [int(v) for v in c.bbox]
        ix0, iy0, ix1, iy1 = max(0, dx0 + 6), max(0, dy0 + 6), min(w, dx1 - 6), min(h, dy1 - 6)
        if ix1 - ix0 >= 24 and iy1 - iy0 >= 16:
            sub = orig_rgb[iy0:iy1, ix0:ix1]
            dz_bg = np.median(sub.reshape(-1, 3), axis=0)
            ink = (
                np.max(np.abs(sub.astype(np.int16) - dz_bg.astype(np.int16)), axis=2) > 28
            ) & (~claimed[iy0:iy1, ix0:ix1])
            boxes = _extract_tight_ink_boxes(
                ink,
                ix0,
                iy0,
                dilate_x=14,
                dilate_y=2,
                barrier_submask=claimed[iy0:iy1, ix0:ix1],
                min_w=10,
                min_h=7,
                min_area=90,
            )
            for tb in _merge_same_line_boxes(boxes, max_gap_x=28):
                _add_unit(
                    tb,
                    dz_bg,
                    role="dropzone_caption",
                    align="center",
                    bold=False,
                    on_band=False,
                    container=(dx0, dy0, dx1, dy1),
                    anchor_cx=(tb[0] + tb[2]) / 2.0,
                )
        claimed[max(0, dy0 - 2) : min(h, dy1 + 2), max(0, dx0 - 2) : min(w, dx1 + 2)] = True

    # Pass 4: Narrow single-row banner CARDs (e.g. split notice box)
    for c in ui_components:
        if c.comp_type != UIComponentType.CARD:
            continue
        cx0, cy0, cx1, cy1 = [int(v) for v in c.bbox]
        if (cy1 - cy0) > 80:
            continue
        ix0, iy0, ix1, iy1 = max(0, cx0 + 4), max(0, cy0 + 4), min(w, cx1 - 4), min(h, cy1 - 4)
        if ix1 - ix0 >= 24 and iy1 - iy0 >= 10:
            sub = orig_rgb[iy0:iy1, ix0:ix1]
            card_bg = np.median(sub.reshape(-1, 3), axis=0)
            ink = (
                np.max(np.abs(sub.astype(np.int16) - card_bg.astype(np.int16)), axis=2) > 28
            ) & (~claimed[iy0:iy1, ix0:ix1])
            boxes = _extract_tight_ink_boxes(
                ink,
                ix0,
                iy0,
                dilate_x=18,
                dilate_y=2,
                barrier_submask=ctrl_barrier[iy0:iy1, ix0:ix1],
                min_w=8,
                min_h=7,
                min_area=64,
            )
            for tb in _merge_same_line_boxes(boxes, max_gap_x=36, blocked_x_spans_fn=_is_blocked_between):
                lm, rm = tb[0] - cx0, cx1 - tb[2]
                is_centered = (
                    lm >= 40
                    and rm >= 40
                    and abs(lm - rm) <= 0.18 * max(1, cx1 - cx0)
                )
                _add_unit(
                    tb,
                    card_bg,
                    role="banner_center" if is_centered else "card_text",
                    align="center" if is_centered else "left",
                    bold=is_centered,
                    on_band=False,
                    container=(cx0, cy0, cx1, cy1),
                    anchor_cx=(cx0 + cx1) / 2.0 if is_centered else None,
                )
        claimed[max(0, cy0 - 3) : min(h, cy1 + 3), max(0, cx0 - 3) : min(w, cx1 + 3)] = True

    # Pass 5: Full-width colour bands (header / footer)
    band_icons = [
        c.bbox for c in ui_components if c.comp_type == UIComponentType.ICON
    ]
    for b in bands:
        by0, by1 = max(0, int(b["y0"])), min(h, int(b["y1"]))
        if by1 <= by0:
            continue
        band_bg = np.asarray(b["colour"], dtype=np.float32)
        sub = orig_rgb[by0:by1, 0:w]
        ink = (
            np.max(np.abs(sub.astype(np.int16) - band_bg.astype(np.int16)), axis=2) > 35
        ) & (~claimed[by0:by1, 0:w])

        local_icons = sorted(
            [ic for ic in band_icons if ic[1] >= by0 - 4 and ic[3] <= by1 + 4 and (ic[2] - ic[0]) <= 96],
            key=lambda ic: ic[0],
        )
        # Carve vertical 1px split lines at midpoints between adjacent nav icons so adjacent captions never merge
        local_barrier = claimed[by0:by1, 0:w].copy()
        for idx in range(len(local_icons) - 1):
            c_left = (local_icons[idx][0] + local_icons[idx][2]) / 2.0
            c_right = (local_icons[idx + 1][0] + local_icons[idx + 1][2]) / 2.0
            if 36.0 <= (c_right - c_left) <= 160.0:
                mid_x = int(round((c_left + c_right) / 2.0))
                if 0 <= mid_x < w:
                    local_barrier[:, mid_x] = True

        boxes = _extract_tight_ink_boxes(
            ink,
            0,
            by0,
            dilate_x=5 if local_icons else 12,
            dilate_y=2,
            barrier_submask=local_barrier,
            min_w=8,
            min_h=6,
            min_area=48,
        )
        for tb in boxes:
            tcx = (tb[0] + tb[2]) / 2.0
            matched_icon = None
            for ic in local_icons:
                icx = (ic[0] + ic[2]) / 2.0
                if abs(tcx - icx) <= 40.0 and tb[1] >= ic[3] - 3:
                    matched_icon = ic
                    break
            if matched_icon is not None:
                _add_unit(
                    tb,
                    band_bg,
                    role="nav_caption",
                    align="center",
                    bold=False,
                    on_band=True,
                    container=(0, by0, w, by1),
                    anchor_cx=(matched_icon[0] + matched_icon[2]) / 2.0,
                )
            else:
                lm, rm = tb[0], w - tb[2]
                is_centered = lm >= 120 and rm >= 120 and abs(lm - rm) <= 0.15 * w
                _add_unit(
                    tb,
                    band_bg,
                    role="band_center" if is_centered else "band_text",
                    align="center" if is_centered else "left",
                    bold=False,
                    on_band=True,
                    container=(0, by0, w, by1),
                    anchor_cx=(w / 2.0) if is_centered else None,
                )
        claimed[by0:by1, 0:w] = True

    # Pass 6: White cards & large container cards
    cards = sorted(
        [
            c
            for c in ui_components
            if c.comp_type in (UIComponentType.WHITE_CARD, UIComponentType.CARD)
        ],
        key=lambda c: (c.bbox[1], c.bbox[0]),
    )
    for card in cards:
        cx0, cy0, cx1, cy1 = [int(v) for v in card.bbox]
        ix0, iy0, ix1, iy1 = max(0, cx0 + 5), max(0, cy0 + 5), min(w, cx1 - 5), min(h, cy1 - 5)
        if ix1 - ix0 < 20 or iy1 - iy0 < 12:
            continue
        if np.all(claimed[iy0:iy1, ix0:ix1]):
            continue
        sub = orig_rgb[iy0:iy1, ix0:ix1]
        card_bg = np.median(sub.reshape(-1, 3), axis=0)
        ink = (
            np.max(np.abs(sub.astype(np.int16) - card_bg.astype(np.int16)), axis=2) > 32
        ) & (~claimed[iy0:iy1, ix0:ix1])
        boxes = _extract_tight_ink_boxes(
            ink,
            ix0,
            iy0,
            dilate_x=11,
            dilate_y=1,
            barrier_submask=ctrl_barrier[iy0:iy1, ix0:ix1],
            min_w=6,
            min_h=6,
            min_area=36,
        )
        for tb in _merge_same_line_boxes(boxes, max_gap_x=20, blocked_x_spans_fn=_is_blocked_between):
            th = tb[3] - tb[1]
            is_bold = (th >= 21) or _is_bold_stroke_crop(
                orig_rgb[tb[1] : tb[3], tb[0] : tb[2]],
                card_bg,
                m_ui[tb[1] : tb[3], tb[0] : tb[2]],
            )
            _add_unit(
                tb,
                card_bg,
                role="card_text",
                align="left",
                bold=is_bold,
                on_band=False,
                container=(cx0, cy0, cx1, cy1),
            )
        claimed[max(0, cy0 - 3) : min(h, cy1 + 3), max(0, cx0 - 3) : min(w, cx1 + 3)] = True

    # Pass 7: Remaining unclaimed canvas (page H1 header area, breadcrumbs, or unboxed diagram labels)
    rem_ink = (
        np.max(np.abs(orig_rgb.astype(np.int16) - bg.astype(np.int16)), axis=2) > 32
    ) & (~claimed)
    if np.any(rem_ink):
        boxes = _extract_tight_ink_boxes(
            rem_ink,
            0,
            0,
            dilate_x=12,
            dilate_y=2,
            barrier_submask=ctrl_barrier,
            min_w=8,
            min_h=6,
            min_area=48,
        )
        for tb in _merge_same_line_boxes(boxes, max_gap_x=22, blocked_x_spans_fn=_is_blocked_between):
            claimed_sub = claimed[tb[1] : tb[3], tb[0] : tb[2]]
            if float(claimed_sub.mean()) > 0.20:
                continue
            sub = orig_rgb[tb[1] : tb[3], tb[0] : tb[2]]
            # Check if this blob is actually a filled pill/badge not in ui_components
            bg_diff = np.max(np.abs(sub.astype(np.int16) - bg.astype(np.int16)), axis=2) > 32
            if float(bg_diff.mean()) >= 0.62 and (tb[2] - tb[0]) >= 36 and (tb[3] - tb[1]) >= 18:
                pill_bg = np.median(sub.reshape(-1, 3), axis=0)
                p_ink = (
                    np.max(np.abs(sub.astype(np.int16) - pill_bg.astype(np.int16)), axis=2) > 35
                ) & (~claimed_sub)
                p_boxes = _extract_tight_ink_boxes(
                    p_ink, tb[0], tb[1], dilate_x=8, dilate_y=2, min_w=6, min_h=6, min_area=30
                )
                if p_boxes:
                    # Protect pill border in m_ui only when contrasting label text exists inside
                    m_ui[tb[1] : min(h, tb[1] + 2), tb[0] : tb[2]] = True
                    m_ui[max(0, tb[3] - 2) : tb[3], tb[0] : tb[2]] = True
                    m_ui[tb[1] : tb[3], tb[0] : min(w, tb[0] + 3)] = True
                    m_ui[tb[1] : tb[3], max(0, tb[2] - 3) : tb[2]] = True
                    for pb in _merge_same_line_boxes(p_boxes, max_gap_x=16):
                        _add_unit(
                            pb,
                            pill_bg,
                            role="button",
                            align="center",
                            bold=True,
                            on_band=True,
                            container=tb,
                            anchor_cx=(tb[0] + tb[2]) / 2.0,
                        )
                    continue
                if (
                    float(pill_bg.max() - pill_bg.min()) > 20.0
                    or float(pill_bg.mean()) >= 100.0
                    or (tb[3] - tb[1]) > 36
                ):
                    continue

            th = tb[3] - tb[1]
            is_bold_page = (th >= 22) or _is_bold_stroke_crop(
                sub, bg, m_ui[tb[1] : tb[3], tb[0] : tb[2]]
            )
            _add_unit(
                tb,
                bg,
                role="page_text",
                align="left",
                bold=is_bold_page,
                on_band=False,
                container=(0, 0, w, h),
            )

    dpi_scale, ref_h = _estimate_raster_dpi_scale(
        raw_units, orig_rgb=orig_rgb, m_ui=m_ui
    )
    if dpi_scale > 1.15:
        base_em = max(ref_h, dpi_scale * 13.5)
        card_head_h = int(round(base_em * 1.34))
        page_head_h = int(round(base_em * 1.38))
        card_bg_cache: dict[tuple[int, int, int, int], object] = {}
        for u in raw_units:
            if u.dtp_role not in ("card_text", "page_text"):
                continue
            bx0, by0, bx1, by1 = [int(round(v)) for v in u.bbox]
            th = by1 - by0
            sub_crop = orig_rgb[by0:by1, bx0:bx1]
            if sub_crop.size == 0:
                continue
            if u.dtp_role == "card_text" and u.dtp_container is not None:
                ckey = tuple(int(v) for v in u.dtp_container)
                loc_bg = card_bg_cache.get(ckey)
                if loc_bg is None:
                    cx0, cy0, cx1, cy1 = ckey
                    csub = orig_rgb[
                        max(0, cy0 + 5) : min(h, cy1 - 5),
                        max(0, cx0 + 5) : min(w, cx1 - 5),
                    ]
                    loc_bg = (
                        np.median(csub.reshape(-1, 3), axis=0)
                        if csub.size
                        else bg
                    )
                    card_bg_cache[ckey] = loc_bg
                head_thresh = card_head_h
            else:
                loc_bg = bg
                head_thresh = page_head_h
            u.dtp_bold = (th >= head_thresh) or _is_bold_stroke_crop(
                sub_crop,
                loc_bg,
                m_ui[by0:by1, bx0:bx1],
                dpi_scale=dpi_scale,
            )

    raw_units.sort(key=lambda u: (int(round(u.bbox[1] / 12.0)), u.bbox[0]))
    for idx, u in enumerate(raw_units):
        u.id = idx
    return raw_units, bands


def _split_styled_segments(
    text: str,
    main_rgb: tuple[int, int, int],
    badge_rgb: tuple[int, int, int] | None,
    badge_side: str,
) -> list[tuple[str, tuple[int, int, int], bool]]:
    """Split translated text into `[(segment_str, rgb, atomic_badge), ...]`."""
    clean = (text or "").strip()
    if not clean or badge_rgb is None:
        return [(clean, main_rgb, False)] if clean else []

    if badge_side == "prefix":
        m = _INLINE_BADGE_PREFIX_RE.match(clean)
        if m:
            b_txt, rest = m.group(1).strip(), m.group(2).strip()
            out = [(b_txt, badge_rgb, True)]
            if rest:
                out.append((" " + rest, main_rgb, False))
            return out
    else:
        m = _INLINE_BADGE_SUFFIX_RE.match(clean)
        if m:
            head, b_txt = m.group(1).strip(), m.group(2).strip()
            out = []
            if head:
                out.append((head + " ", main_rgb, False))
            out.append((b_txt, badge_rgb, True))
            return out

    return [(clean, main_rgb, False)]


def _wrap_styled_tokens(
    segments: list[tuple[str, tuple[int, int, int], bool]],
    pil_font,
    avail_w: float,
) -> list[list[tuple[str, tuple[int, int, int]]]]:
    """Word-wrap colored text segments while keeping inline badge phrases atomic when possible."""
    tokens: list[tuple[str, tuple[int, int, int]]] = []
    for seg_txt, rgb, is_atomic in segments:
        if not seg_txt:
            continue
        if is_atomic:
            tokens.append((seg_txt.strip(), rgb))
        else:
            for wd in seg_txt.split():
                if wd:
                    tokens.append((wd, rgb))

    if not tokens:
        return []

    w_cache: dict[str, float] = {}

    def _tw(s: str) -> float:
        if not s:
            return 0.0
        v = w_cache.get(s)
        if v is None:
            bb = _safe_pil_getbbox(pil_font, s)
            v = float(bb[2] - bb[0]) if bb else 0.0
            w_cache[s] = v
        return v

    lines: list[list[tuple[str, tuple[int, int, int]]]] = []
    cur: list[tuple[str, tuple[int, int, int]]] = []

    def _line_str(toks: list[tuple[str, tuple[int, int, int]]]) -> str:
        return " ".join(t[0] for t in toks)

    for wd, rgb in tokens:
        cand = [*cur, (wd, rgb)]
        if _tw(_line_str(cand)) <= avail_w:
            cur = cand
            continue
        if cur:
            lines.append(cur)
            cur = []
        if _tw(wd) <= avail_w:
            cur = [(wd, rgb)]
            continue
        # Character-level fallback only if a single unbroken token exceeds avail_w
        piece = ""
        for ch in wd:
            if not piece or _tw(piece + ch) <= avail_w:
                piece += ch
            else:
                lines.append([(piece, rgb)])
                piece = ch
        if piece:
            cur = [(piece, rgb)]
    if cur:
        lines.append(cur)

    # Coalesce adjacent tokens of the same color on each line
    compact_lines: list[list[tuple[str, tuple[int, int, int]]]] = []
    for ln in lines:
        merged_ln: list[tuple[str, tuple[int, int, int]]] = []
        for wd, rgb in ln:
            if merged_ln and merged_ln[-1][1] == rgb:
                merged_ln[-1] = (merged_ln[-1][0] + " " + wd, rgb)
            elif merged_ln:
                merged_ln.append((" " + wd, rgb))
            else:
                merged_ln.append((wd, rgb))
        compact_lines.append(merged_ln)
    return compact_lines


def _measure_wrapped_block(
    compact_lines: list[list[tuple[str, tuple[int, int, int]]]],
    pil_font,
    font_px: int,
    line_gap_ratio: float = 1.20,
) -> tuple[float, float, int]:
    """Return `(max_line_w, total_block_h, line_step_px)` measured from font ascender origin."""
    if not compact_lines:
        return 0.0, 0.0, max(10, font_px)
    asc, _ = pil_font.getmetrics()
    max_w = 0.0
    last_bottom = float(max(font_px, asc))
    for idx_ln, ln in enumerate(compact_lines):
        full_s = "".join(t[0] for t in ln)
        bb = _safe_pil_getbbox(pil_font, full_s)
        lw = float(bb[2] - bb[0]) if bb else 0.0
        if lw > max_w:
            max_w = lw
        if idx_ln + 1 == len(compact_lines) and bb:
            last_bottom = max(float(asc), float(bb[3]))
    step = max(int(round(font_px * line_gap_ratio)), font_px + 2)
    total_h = float((len(compact_lines) - 1) * step + last_bottom)
    return max_w, total_h, step


async def _translate_raster_array_dtp(
    client,
    model: str,
    orig_rgb,
    page_no: int,
    source_lang: str,
    target_lang: str,
    extra_rules: str,
    font_path: str,
    glossary: list[dict] | None = None,
) -> tuple[object, list[dict], PageReport, list[tuple[tuple[float, float, float, float], str]]]:
    """Translate a raster RGB canvas (`H x W x 3`) via the 3-pillar DTP engine."""
    import numpy as np  # noqa: PLC0415
    from PIL import Image, ImageDraw  # noqa: PLC0415

    from infitrans.engine import facts  # noqa: PLC0415
    from infitrans.engine.layout_preservation import (  # noqa: PLC0415
        SeamRegistry,
        UIComponentType,
        classify_components,
        find_control_safe_seam_y,
        inpaint_pixel_preserving,
        quantize_to_baseline,
    )

    h0, w0 = orig_rgb.shape[:2]
    ui_components = classify_components(orig_rgb)
    m_ui = _build_ui_protection_mask(orig_rgb, ui_components)
    units, bands = _ground_raster_dtp(orig_rgb, ui_components, m_ui, page_no=page_no)

    report = PageReport(
        page=page_no,
        units=len(units),
        ui_components=ui_components,
    )
    if not units:
        report.text_mask = np.zeros((h0, w0), dtype=bool)
        return orig_rgb.copy(), [], report, []

    # Encode lossless source PNG once so read_regions crops at exact 1:1 pixel coordinates (dpi=72)
    src_buf = io.BytesIO()
    Image.fromarray(orig_rgb).save(src_buf, format="PNG")
    orig_png_bytes = src_buf.getvalue()

    tmap = await read_regions(
        client,
        model,
        units,
        orig_png_bytes,
        72,
        source_lang,
        target_lang,
        extra_rules,
    )
    missing = apply_translations(
        units, tmap, glossary=glossary, target_lang=target_lang
    )
    report.missing = missing
    missing_set = set(missing)

    dpi_scale, _ = _estimate_raster_dpi_scale(
        units, orig_rgb=orig_rgb, m_ui=m_ui
    )
    ceil_scale = max(1.0, dpi_scale) if dpi_scale > 1.15 else 1.0

    def _ceil_px(px_1x: int) -> int:
        return int(round(px_1x * ceil_scale)) if ceil_scale > 1.0 else px_1x

    # Strip any echoed leading control symbol when an invariant radio/checkbox sits immediately left
    discrete_ctrls = [
        c.bbox
        for c in ui_components
        if c.comp_type in (UIComponentType.RADIO_BUTTON, UIComponentType.CHECKBOX)
    ]
    discrete_left_ctrls = [
        c.bbox
        for c in ui_components
        if c.comp_type
        in (
            UIComponentType.RADIO_BUTTON,
            UIComponentType.CHECKBOX,
            UIComponentType.ICON,
        )
        and (c.bbox[2] - c.bbox[0]) <= _ceil_px(36)
        and (c.bbox[3] - c.bbox[1]) <= _ceil_px(36)
    ]
    for u in units:
        if u.skipped or not (u.translated or "").strip():
            continue
        ux0, uy0, _, uy1 = u.bbox
        for cx0, cy0, cx1, cy1 in discrete_ctrls:
            if min(uy1, cy1) - max(uy0, cy0) >= 4 and -4 <= (ux0 - cx1) <= _ceil_px(28):
                t = (u.translated or "").lstrip()
                if t[:1] in _CONTROL_MARKERS:
                    u.translated = t[1:].lstrip()
                break
        if u.id not in missing_set and u.translated:
            u.translated = _normalize_cjk_ornamental_brackets(
                u.translated, target_lang, glossary=glossary
            )

    active_units = [
        u
        for u in units
        if not u.skipped
        and u.id not in missing_set
        and bool((u.translated or "").strip())
    ]
    untouched_units = [u for u in units if u not in active_units]

    # Protect untouched/skipped units (e.g. R231200024, 1234567, © Copyright) from erasure & overwrite
    untouched_mask = np.zeros((h0, w0), dtype=bool)
    for u in untouched_units:
        ux0, uy0, ux1, uy1 = [int(round(v)) for v in u.bbox]
        untouched_mask[max(0, uy0 - 1) : min(h0, uy1 + 1), max(0, ux0 - 1) : min(w0, ux1 + 1)] = True

    # Build precision M_text strictly around active units' actual ink + 2px AA halo, never touching M_ui
    page_bg = facts.page_background(orig_rgb)
    m_text_erased = np.zeros((h0, w0), dtype=bool)
    for u in active_units:
        ux0, uy0, ux1, uy1 = [int(round(v)) for v in u.bbox]
        px0, py0 = max(0, ux0 - 2), max(0, uy0 - 2)
        px1, py1 = min(w0, ux1 + 2), min(h0, uy1 + 2)
        if px1 <= px0 or py1 <= py0:
            continue
        sub = orig_rgb[py0:py1, px0:px1]
        ring_px = []
        if py0 > 0:
            ring_px.append(orig_rgb[py0 - 1, px0:px1])
        if py1 < h0:
            ring_px.append(orig_rgb[py1, px0:px1])
        if px0 > 0:
            ring_px.append(orig_rgb[py0:py1, px0 - 1])
        if px1 < w0:
            ring_px.append(orig_rgb[py0:py1, px1])
        loc_bg = (
            np.median(np.concatenate(ring_px, axis=0), axis=0)
            if ring_px
            else page_bg
        )
        ink_sub = np.max(np.abs(sub.astype(np.int16) - loc_bg.astype(np.int16)), axis=2) > 10
        dil_sub = _dilate(_dilate(ink_sub.astype(np.uint8), 2, 1), 2, 0) > 0
        m_text_erased[py0:py1, px0:px1] |= dil_sub

    m_text_erased &= (~m_ui) & (~untouched_mask)
    canvas = inpaint_pixel_preserving(orig_rgb, m_text_erased)

    # Build obstacle list for horizontal & vertical DTP slot sizing
    ui_obstacles = [
        c.bbox
        for c in ui_components
        if c.comp_type
        in (
            UIComponentType.ICON,
            UIComponentType.RADIO_BUTTON,
            UIComponentType.CHECKBOX,
            UIComponentType.INPUT_FIELD,
            UIComponentType.BUTTON_CONTAINER,
            UIComponentType.BUTTON,
            UIComponentType.SHADED_DROPZONE,
        )
    ]
    nav_icons = sorted(
        [
            c.bbox
            for c in ui_components
            if c.comp_type == UIComponentType.ICON
            and (c.bbox[2] - c.bbox[0]) <= _ceil_px(96)
            and any(
                c.bbox[1] >= int(b["y0"]) - 4 and c.bbox[3] <= int(b["y1"]) + 4
                for b in bands
            )
        ],
        key=lambda b: b[0],
    )

    seam_registry = SeamRegistry()

    card_x0s = [
        int(c.bbox[0])
        for c in ui_components
        if c.comp_type == UIComponentType.WHITE_CARD
    ]
    card_x1s = [
        int(c.bbox[2])
        for c in ui_components
        if c.comp_type == UIComponentType.WHITE_CARD
    ]
    content_col_x0 = min(card_x0s) if card_x0s else 24
    content_col_x1 = max(card_x1s) if card_x1s else (w0 - 24)

    # Optional Pillar-2 3-slice horizontal expansion for isolated single buttons when needed
    btn_units = [u for u in active_units if u.dtp_role == "button" and u.dtp_container is not None]
    for u in btn_units:
        bx0, by0, bx1, by1 = u.dtp_container
        peers = [
            o
            for o in btn_units
            if o is not u
            and o.dtp_container is not None
            and abs(o.dtp_container[1] - by0) <= 6
        ]
        if peers:
            continue
        t_str = (u.translated or "").strip()
        f_file = _select_font_file_for_text(font_path, True, t_str)
        desired_px = max(
            12,
            min(
                _ceil_px(20),
                int(round(min((u.bbox[3] - u.bbox[1]) * 0.94, (by1 - by0) * 0.42))),
            ),
        )
        pf = _get_pil_font(f_file, desired_px)
        bb = _safe_pil_getbbox(pf, t_str)
        tw = float(bb[2] - bb[0]) if bb else 0.0
        avail_w = float((bx1 - bx0) - 20)
        if tw > avail_w:
            right_limit = content_col_x1
            for c in ui_components:
                if c.comp_type in (UIComponentType.WHITE_CARD, UIComponentType.CARD):
                    if c.bbox[0] <= bx0 and bx1 <= c.bbox[2] and c.bbox[1] <= by0 and by1 <= c.bbox[3]:
                        right_limit = min(right_limit, int(c.bbox[2]) - 24)
                        break
            for ox0, oy0, ox1, oy1 in ui_obstacles:
                if (ox0, oy0, ox1, oy1) == (bx0, by0, bx1, by1):
                    continue
                if min(by1, oy1) - max(by0, oy0) > 2 and ox0 >= bx1:
                    right_limit = min(right_limit, ox0 - 12)
            max_btn_expand = max(48, int((bx1 - bx0) * 1.15))
            max_delta = max(0, min(int(right_limit - bx1), max_btn_expand))
            req_delta = quantize_to_baseline(int(tw - avail_w + 8), 4)
            delta_w = (min(req_delta, max_delta) // 4) * 4
            if delta_w >= 4:
                cap_w = min(16, max(2, (bx1 - bx0) // 3))
                seam_registry.register_container_3slice((bx0, by0, bx1, by1), delta=delta_w, cap_w=cap_w)
                u.dtp_container = (bx0, by0, bx1 + delta_w, by1)
                u.dtp_anchor_cx = (bx0 + bx1 + delta_w) / 2.0

    # Compute horizontal slot `[slot_x0, slot_x1]`, vertical anchor, max_lines, and target_px per active unit
    plans: dict[int, dict] = {}
    for u in active_units:
        ux0, uy0, ux1, uy1 = u.bbox
        uh = max(8.0, uy1 - uy0)
        role = u.dtp_role
        cont = u.dtp_container or (0, 0, w0, h0)
        cx0, cy0, cx1, cy1 = cont

        if role == "button":
            sx0, sx1 = float(cx0 + 10), float(cx1 - 10)
            sy0, sy1 = float(cy0 + 3), float(cy1 - 3)
            max_lines = 1
            target_px = max(
                11,
                min(
                    _ceil_px(21),
                    int(round(min(uh * 0.94, max(12.0, (cy1 - cy0) * 0.44)))),
                ),
            )
            floor_px = 10
            v_mode = "middle"
        elif role == "banner_center":
            sx0, sx1 = float(cx0 + 16), float(cx1 - 16)
            sy0, sy1 = float(cy0 + 4), float(cy1 - 4)
            max_lines = 2
            target_px = max(12, min(_ceil_px(18), int(round(uh * 0.92))))
            floor_px = 11
            v_mode = "middle"
        elif role == "dropzone_caption":
            acx = u.dtp_anchor_cx if u.dtp_anchor_cx is not None else (ux0 + ux1) / 2.0
            half_w = max(60.0, min(acx - (cx0 + 18), (cx1 - 18) - acx))
            sx0, sx1 = acx - half_w, acx + half_w
            icon_bottom = cy0 + 6
            for ox0, oy0, ox1, oy1 in ui_obstacles:
                if (ox0, oy0, ox1, oy1) == cont:
                    continue
                if cx0 <= ox0 and ox1 <= cx1 and oy1 <= uy0 + 4:
                    icon_bottom = max(icon_bottom, oy1 + 5)
            sy0, sy1 = float(max(icon_bottom, uy0 - 2)), float(cy1 - 6)
            max_lines = 2
            target_px = max(11, min(_ceil_px(16), int(round(uh * 0.88))))
            floor_px = 10
            v_mode = "top"
        elif role == "nav_caption":
            acx = u.dtp_anchor_cx if u.dtp_anchor_cx is not None else (ux0 + ux1) / 2.0
            band_nav_icons = [
                ic for ic in nav_icons if ic[1] >= cy0 - 4 and ic[3] <= cy1 + 4
            ]
            left_b = (
                float(content_col_x0)
                if (cx0 == 0 and acx >= content_col_x0 and ux0 >= content_col_x0 - 2)
                else (6.0 if cx0 == 0 else float(cx0 + 6))
            )
            right_b = (
                float(content_col_x1)
                if (cx1 >= w0 and acx <= content_col_x1 and ux1 <= content_col_x1 + 2)
                else (float(w0 - 6) if cx1 >= w0 else float(cx1 - 6))
            )
            icon_bottom = float(uy0)
            for idx, ic in enumerate(band_nav_icons):
                icx = (ic[0] + ic[2]) / 2.0
                if abs(icx - acx) <= 6.0:
                    icon_bottom = float(max(ic[3] + 4, uy0))
                    if idx > 0:
                        prev_cx = (band_nav_icons[idx - 1][0] + band_nav_icons[idx - 1][2]) / 2.0
                        left_b = max(left_b, (prev_cx + acx) / 2.0 + 1.5)
                    if idx + 1 < len(band_nav_icons):
                        next_cx = (band_nav_icons[idx + 1][0] + band_nav_icons[idx + 1][2]) / 2.0
                        right_b = min(right_b, (acx + next_cx) / 2.0 - 1.5)
                    if idx == 0:
                        sym_half = (right_b - acx) if len(band_nav_icons) > 1 else 42.0
                        left_b = max(left_b, acx - max(36.0, sym_half))
                    if idx + 1 == len(band_nav_icons):
                        sym_half = (acx - left_b) if len(band_nav_icons) > 1 else 42.0
                        right_b = min(right_b, acx + max(36.0, sym_half))
                    break
            for other in units:
                if other is u or other.dtp_role == "nav_caption":
                    continue
                bx0, by0, bx1, by1 = other.bbox
                if min(cy1 - 2, by1) - max(icon_bottom - 2, by0) > 2:
                    if bx1 <= acx - 8:
                        left_b = max(left_b, float(bx1 + 6))
                    elif bx0 >= acx + 8:
                        right_b = min(right_b, float(bx0 - 6))
            sym_half_w = min(acx - left_b, right_b - acx)
            if sym_half_w >= 20.0:
                sx0, sx1 = acx - sym_half_w, acx + sym_half_w
            elif right_b - left_b >= 40.0:
                sx0, sx1 = left_b, right_b
            else:
                half_w = max(20.0, sym_half_w)
                sx0, sx1 = acx - half_w, acx + half_w
            sy0, sy1 = icon_bottom, float(cy1 - 2)
            max_lines = 2
            target_px = max(10, min(_ceil_px(13), int(round(uh * 0.80))))
            floor_px = 9
            v_mode = "top"
        elif role == "band_center":
            half_band = min(float(w0) * 0.34, max(160.0, float(ux1 - ux0) * 1.8))
            acx_b = u.dtp_anchor_cx if u.dtp_anchor_cx is not None else float(w0) / 2.0
            sx0, sx1 = max(24.0, acx_b - half_band), min(float(w0 - 24), acx_b + half_band)
            sy0, sy1 = float(cy0 + 3), float(cy1 - 3)
            max_lines = 1
            target_px = max(10, min(_ceil_px(16), int(round(uh * 0.88))))
            floor_px = 9
            v_mode = "middle"
        elif role == "band_text":
            sx0 = float(ux0)
            max_band_span = max(220.0, (ux1 - ux0) * 3.4, float(w0) * 0.48)
            sx1 = min(
                float(content_col_x1) if ux0 < content_col_x1 - 32 else float(w0 - 12),
                sx0 + max_band_span,
            )
            for ox0, oy0, ox1, oy1 in ui_obstacles:
                if min(cy1, oy1) - max(cy0, oy0) > 4 and ox0 > ux0 + 2:
                    sx1 = min(sx1, float(ox0 - 10))
            sy0, sy1 = float(uy0), float(uy1)
            max_lines = 1
            target_px = max(11, min(_ceil_px(16), int(round(uh * 0.88))))
            floor_px = 10
            v_mode = "middle"
        elif role == "placeholder":
            sx0 = float(max(ux0, cx0 + 8))
            sx1 = float(max(sx0 + 24.0, cx1 - 8))
            sy0, sy1 = float(cy0 + 3), float(cy1 - 3)
            max_lines = 1
            target_px = max(11, min(_ceil_px(15), int(round(uh * 0.86))))
            floor_px = 10
            v_mode = "middle"
        else:
            # Card or page text: anchor left at ux0, expand right across unobstructed whitespace
            sx0 = float(ux0)
            for ox0, oy0, ox1, oy1 in discrete_left_ctrls:
                if (
                    min(uy1, oy1) - max(uy0, oy0) >= 4
                    and ox1 <= ux0 + 3
                    and (ux0 - ox1) <= _ceil_px(24)
                ):
                    sx0 = max(sx0, float(ox1 + 8))
            if cx1 < w0:
                sx1 = float(cx1 - 32.0)
            elif sx0 < content_col_x1 - 40:
                sx1 = float(content_col_x1)
            else:
                sx1 = float(w0 - 40.0)
            for ox0, oy0, ox1, oy1 in ui_obstacles:
                if (ox0, oy0, ox1, oy1) == cont:
                    continue
                if min(uy1 + 3, oy1) - max(uy0 - 3, oy0) > 2 and ox0 > sx0 + 6:
                    sx1 = min(sx1, float(ox0 - 12))
            for other in units:
                if other is u:
                    continue
                bx0, by0, bx1, by1 = other.bbox
                if min(uy1 + 2, by1) - max(uy0 - 2, by0) > 4 and bx0 > sx0 + 8:
                    sx1 = min(sx1, float(bx0 - 14))
            sx1 = max(sx0 + 28.0, sx1)
            sy0 = float(uy0)
            sy1 = float(cy1 - 10) if cy1 < h0 else float(h0 - 10)
            max_lines = 3 if (sx1 - sx0) < 320 else 2
            scale_k = 0.94 if uh <= (18.5 * ceil_scale) else 0.85
            target_px = max(11, min(_ceil_px(30), int(round(uh * scale_k))))
            floor_px = 10
            v_mode = "top"

        plans[u.id] = {
            "u": u,
            "sx0": sx0,
            "sx1": sx1,
            "sy0": sy0,
            "sy1": sy1,
            "max_lines": max_lines,
            "target_px": target_px,
            "floor_px": floor_px,
            "v_mode": v_mode,
            "line_gap": 1.08 if role == "nav_caption" else 1.20,
        }

    def _fit_unit_plan(
        p: dict,
        cap_px: int | None = None,
        avail_h_cap: float | None = None,
        override_target_px: int | None = None,
    ) -> None:
        u: Unit = p["u"]
        main_rgb = ((u.color >> 16) & 255, (u.color >> 8) & 255, u.color & 255)
        segs = _split_styled_segments(
            u.translated or "", main_rgb, u.badge_color, u.badge_side
        )
        full_txt = "".join(s[0] for s in segs)
        f_file = _select_font_file_for_text(font_path, u.dtp_bold, full_txt)
        p["font_file"] = f_file
        avail_w = max(16.0, p["sx1"] - p["sx0"])
        base_target = override_target_px if override_target_px is not None else p["target_px"]
        start_px = min(base_target, cap_px) if cap_px is not None else base_target
        floor_px = p["floor_px"]

        chosen_px = floor_px
        chosen_lines: list[list[tuple[str, tuple[int, int, int]]]] = []
        if u.dtp_role == "nav_caption":
            single_floor = max(floor_px, 10)
            for sz in range(start_px, single_floor - 1, -1):
                pf = _get_pil_font(f_file, sz)
                wrapped = _wrap_styled_tokens(segs, pf, avail_w)
                mw, bh, _ = _measure_wrapped_block(wrapped, pf, sz, p["line_gap"])
                h_ok = True if avail_h_cap is None else (bh <= avail_h_cap + 1.0)
                if len(wrapped) == 1 and mw <= avail_w + 0.5 and h_ok:
                    chosen_px = sz
                    chosen_lines = wrapped
                    break
        if not chosen_lines:
            for sz in range(start_px, floor_px - 1, -1):
                pf = _get_pil_font(f_file, sz)
                wrapped = _wrap_styled_tokens(segs, pf, avail_w)
                mw, bh, _ = _measure_wrapped_block(wrapped, pf, sz, p["line_gap"])
                h_ok = True if avail_h_cap is None else (bh <= avail_h_cap + 1.0)
                if len(wrapped) <= p["max_lines"] and mw <= avail_w + 1.5 and h_ok:
                    chosen_px = sz
                    chosen_lines = wrapped
                    break
        if not chosen_lines:
            pf = _get_pil_font(f_file, floor_px)
            wrapped = _wrap_styled_tokens(segs, pf, avail_w)
            if len(wrapped) > p["max_lines"]:
                wrapped = wrapped[: p["max_lines"]]
                last = wrapped[-1]
                if last:
                    txt_last, col_last = last[-1]
                    while len(txt_last) > 1:
                        cand_ln = [*last[:-1], (txt_last + "…", col_last)]
                        lw, _, _ = _measure_wrapped_block([cand_ln], pf, floor_px, p["line_gap"])
                        if lw <= avail_w + 1.5:
                            break
                        txt_last = txt_last[:-1]
                    wrapped[-1] = [*last[:-1], (txt_last.rstrip() + "…", col_last)]
                u.clipped = True
            chosen_px = floor_px
            chosen_lines = wrapped

        pf = _get_pil_font(f_file, chosen_px)
        mw, bh, step = _measure_wrapped_block(chosen_lines, pf, chosen_px, p["line_gap"])
        p["font_px"] = chosen_px
        p["lines"] = chosen_lines
        p["block_w"] = mw
        p["block_h"] = bh
        p["step"] = step

    for p in plans.values():
        _fit_unit_plan(p)

    # Peer font & anchor synchronization:
    # 1. Peer buttons on the same horizontal row
    by_btn_row: dict[int, list[dict]] = {}
    for p in plans.values():
        u = p["u"]
        if u.dtp_role == "button" and u.dtp_container is not None:
            rk = int(round(u.dtp_container[1] / 6.0))
            by_btn_row.setdefault(rk, []).append(p)
    for group in by_btn_row.values():
        if len(group) >= 2:
            sync_px = min(g["font_px"] for g in group)
            if max(g["sy0"] for g in group) - min(g["sy0"] for g in group) <= 4.0:
                med_sy0 = float(np.median([g["sy0"] for g in group]))
                med_sy1 = float(np.median([g["sy1"] for g in group]))
                for g in group:
                    g["sy0"] = med_sy0
                    g["sy1"] = med_sy1
            for g in group:
                if g["font_px"] != sync_px:
                    _fit_unit_plan(g, cap_px=sync_px)

    # 2. Peer nav captions per header/footer band
    by_nav_band: dict[int, list[dict]] = {}
    for p in plans.values():
        if p["u"].dtp_role == "nav_caption":
            bk = int(round(p["sy0"] / 32.0))
            by_nav_band.setdefault(bk, []).append(p)
    for group in by_nav_band.values():
        if len(group) >= 2:
            sync_px = min(g["font_px"] for g in group)
            sync_sy0 = float(int(round(max(g["sy0"] for g in group))))
            for g in group:
                g["sy0"] = sync_sy0
                if g["font_px"] != sync_px:
                    _fit_unit_plan(g, cap_px=sync_px)

    # 3. Sibling left-aligned regular field labels sharing a card and column guide
    by_card_col: dict[tuple, list[dict]] = {}
    for p in plans.values():
        u = p["u"]
        if u.dtp_role == "card_text" and not u.dtp_bold and u.dtp_container is not None:
            ck = (u.dtp_container, int(round(p["sx0"] / 8.0)))
            by_card_col.setdefault(ck, []).append(p)
    for group in by_card_col.values():
        if len(group) >= 2:
            med_px = int(round(float(np.median([g["font_px"] for g in group]))))
            for g in group:
                if g["font_px"] != med_px:
                    _fit_unit_plan(g, cap_px=med_px, override_target_px=med_px)
            sync_px = min(g["font_px"] for g in group)
            if max(g["font_px"] for g in group) - sync_px >= 1 and sync_px >= 13:
                for g in group:
                    if g["font_px"] != sync_px:
                        _fit_unit_plan(g, cap_px=sync_px)

    # 4. Peer horizontal row labels inside the same card (e.g. side-by-side radio options)
    by_card_row: dict[tuple, list[dict]] = {}
    for p in plans.values():
        u = p["u"]
        if u.dtp_role == "card_text" and not u.dtp_bold and u.dtp_container is not None:
            rk = (u.dtp_container, int(round(u.bbox[1] / 6.0)))
            by_card_row.setdefault(rk, []).append(p)
    for group in by_card_row.values():
        if len(group) >= 2:
            sync_px = min(g["font_px"] for g in group)
            if max(g["sy0"] for g in group) - min(g["sy0"] for g in group) <= 4.0:
                med_row_sy0 = float(int(round(float(np.median([g["sy0"] for g in group])))))
                for g in group:
                    g["sy0"] = med_row_sy0
            for g in group:
                if g["font_px"] != sync_px:
                    _fit_unit_plan(g, cap_px=sync_px)

    # Control-safe vertical elastic seam insertion when multi-line wrapped text overflows vertical clearance
    all_unit_y_spans = [
        (int(u.bbox[1]) - 2, int(u.bbox[3]) + 2) for u in units
    ]
    used_seam_intervals: list[tuple[int, int]] = []
    for p in sorted(plans.values(), key=lambda x: (x["sy0"], x["sx0"])):
        u: Unit = p["u"]
        if u.dtp_role not in ("card_text", "page_text") or len(p["lines"]) <= 1:
            continue
        draw_y0 = p["sy0"]
        req_bottom = draw_y0 + p["block_h"]
        # Find nearest downstream obstacle (unit or UI control) overlapping horizontally or below in same card
        cont = u.dtp_container or (0, 0, w0, h0)
        next_y0 = float(cont[3] - 10)
        for other in units:
            if other is u or other.bbox[1] <= u.bbox[3] + 1:
                continue
            if min(p["sx1"], other.bbox[2] + 40) - max(p["sx0"], other.bbox[0] - 40) > 0:
                next_y0 = min(next_y0, float(other.bbox[1]))
        for ox0, oy0, ox1, oy1 in ui_obstacles:
            if (ox0, oy0, ox1, oy1) == cont or oy0 <= u.bbox[3] + 1:
                continue
            if min(p["sx1"], ox1) - max(p["sx0"], ox0) > 0:
                next_y0 = min(next_y0, float(oy0))

        orig_gap = max(0.0, next_y0 - float(u.bbox[3]))
        orig_h = float(u.bbox[3] - u.bbox[1])
        min_clear = (
            min(14.0, max(6.0, orig_gap * 0.65)) if orig_h <= 26.0 else 6.0
        )
        already_expanded = sum(
            s.delta
            for s in seam_registry.seams
            if (
                s.seam_type in ("horizontal_gutter", "1d_gutter")
                or (s.axis == "y" and s.seam_type != "container_3slice")
            )
            and u.bbox[3] <= s.coord < next_y0
        )
        overflow = (req_bottom + min_clear) - (next_y0 + float(already_expanded))
        if overflow <= 1.0:
            continue

        y_search_min = int(round(u.bbox[3])) + 2
        y_search_max = int(round(next_y0)) - 2
        seam_y = find_control_safe_seam_y(
            orig_rgb,
            y_min=y_search_min,
            y_max=y_search_max,
            ui_components=ui_components,
            x_span=(cont[0], cont[2]),
            extra_blocked_spans=all_unit_y_spans + used_seam_intervals,
        )
        if seam_y is not None:
            delta_y = quantize_to_baseline(int(np.ceil(overflow)) + 2, 4)
            seam_registry.register_horizontal_gutter(seam_y, delta_y)
            used_seam_intervals.append((seam_y - 2, seam_y + 2))
            p["extra_h_from_seam"] = delta_y
        elif already_expanded == 0:
            # No control-safe seam available: fit strictly inside available vertical height
            avail_h = max(12.0, next_y0 - draw_y0 - 3.0)
            _fit_unit_plan(p, avail_h_cap=avail_h)

    seams = seam_registry.seams
    if seams:
        canvas = seam_registry.apply(canvas, bg_color="replicate", stretch_mode="nearest")
        m_ui_rgb = np.repeat(m_ui.astype(np.uint8)[:, :, None] * 255, 3, axis=2)
        m_ui_out = seam_registry.apply(m_ui_rgb, bg_color=(0, 0, 0), stretch_mode="nearest")[:, :, 0] > 127
    else:
        m_ui_out = m_ui

    h1, w1 = canvas.shape[:2]
    out_rendered_glyph_mask = np.zeros((h1, w1), dtype=bool)
    placed_spans: list[tuple[tuple[float, float, float, float], str]] = []

    # Precompute font-metric baseline coordinates and enforce exact horizontal peer baseline lock
    for p in plans.values():
        lines = p["lines"]
        if not lines:
            continue
        pf = _get_pil_font(p["font_file"], p["font_px"])
        asc, desc = pf.getmetrics()
        bb_cap = _safe_pil_getbbox(pf, "H")
        cap_top = float(bb_cap[1]) if bb_cap else float(asc) * 0.22
        h_shift_y = sum(
            s.delta
            for s in seams
            if (
                s.seam_type in ("horizontal_gutter", "1d_gutter")
                or (s.axis == "y" and s.seam_type != "container_3slice")
            )
            and p["sy0"] >= s.coord
        )
        extra_below = sum(
            s.delta
            for s in seams
            if (
                s.seam_type in ("horizontal_gutter", "1d_gutter")
                or (s.axis == "y" and s.seam_type != "container_3slice")
            )
            and p["sy0"] < s.coord <= p["sy1"]
        )
        sy0_out = p["sy0"] + h_shift_y
        sy1_out = p["sy1"] + h_shift_y + float(extra_below)
        if p["v_mode"] == "middle":
            origin_y0 = (
                sy0_out + sy1_out - ((len(lines) - 1) * p["step"] + float(asc) + cap_top)
            ) / 2.0
        else:
            origin_y0 = sy0_out
        p["asc"] = int(asc)
        p["desc"] = int(desc)
        p["baseline_y0"] = int(round(origin_y0)) + int(asc)

    peer_plan_groups: list[list[dict]] = []
    for group in by_btn_row.values():
        active_grp = [g for g in group if "baseline_y0" in g]
        if len(active_grp) >= 2:
            if max(g["baseline_y0"] for g in active_grp) - min(g["baseline_y0"] for g in active_grp) <= 4:
                shared_by = int(round(float(np.median([g["baseline_y0"] for g in active_grp]))))
                for g in active_grp:
                    g["baseline_y0"] = shared_by
            peer_plan_groups.append(active_grp)
    for group in by_nav_band.values():
        active_grp = [g for g in group if "baseline_y0" in g]
        if len(active_grp) >= 2:
            shared_by = max(g["baseline_y0"] for g in active_grp)
            for g in active_grp:
                g["baseline_y0"] = shared_by
            peer_plan_groups.append(active_grp)
    for group in by_card_row.values():
        active_grp = [g for g in group if "baseline_y0" in g]
        if len(active_grp) >= 2:
            if max(g["baseline_y0"] for g in active_grp) - min(g["baseline_y0"] for g in active_grp) <= 4:
                shared_by = int(round(float(np.median([g["baseline_y0"] for g in active_grp]))))
                for g in active_grp:
                    g["baseline_y0"] = shared_by
                peer_plan_groups.append(active_grp)

    # Direct FreeType RGBA alpha-compositing onto `canvas` using font-metric baseline anchoring
    from infitrans.engine.raster_universal import (  # noqa: PLC0415
        _draw_text_runs,
        _split_font_runs,
        _text_run_width,
    )

    clipped_count = 0
    for p in plans.values():
        u: Unit = p["u"]
        if u.clipped:
            clipped_count += 1
        lines = p["lines"]
        if not lines or "baseline_y0" not in p:
            continue
        font_px = p["font_px"]
        pf = _get_pil_font(p["font_file"], font_px)
        u_is_bold = bool(getattr(u, "dtp_bold", False))
        step = p["step"]
        asc = int(p["asc"])
        desc = int(p["desc"])
        base_origin_y0 = int(p["baseline_y0"]) - asc

        sx0 = p["sx0"]
        sx1 = p["sx1"]

        span_x0 = float(w1)
        span_y0 = float(h1)
        span_x1 = 0.0
        span_y1 = 0.0

        for line_idx, ln in enumerate(lines):
            full_s = _pil_clean_line("".join(t[0] for t in ln))
            bb = _safe_pil_getbbox(pf, full_s)
            if not bb:
                continue
            run_lw = _text_run_width(full_s, pf, is_bold=u_is_bold)
            lw = max(float(bb[2] - bb[0]), float(run_lw))
            lh = float(bb[3] - bb[1])
            if lw <= 0 or lh <= 0:
                continue

            if u.dtp_align == "center":
                acx = (
                    u.dtp_anchor_cx
                    if (u.dtp_role == "nav_caption" and u.dtp_anchor_cx is not None)
                    else (sx0 + sx1) / 2.0
                )
                draw_x = acx - lw / 2.0
                if lw <= sx1 - sx0:
                    draw_x = max(sx0, min(sx1 - lw, draw_x))
                else:
                    draw_x = (sx0 + sx1 - lw) / 2.0
            else:
                draw_x = sx0
            origin_y_int = base_origin_y0 + line_idx * int(step)
            if line_idx == 0:
                p["rendered_baseline_y"] = float(origin_y_int + asc)

            span_x0 = min(span_x0, draw_x)
            span_y0 = min(span_y0, float(origin_y_int + bb[1]))
            span_x1 = max(span_x1, draw_x + lw)
            span_y1 = max(span_y1, float(origin_y_int + bb[3]))

            pad_x = 4
            pad_y = 6
            pw_patch = int(np.ceil(lw)) + pad_x * 2 + 8
            ph_patch = int(asc + desc) + pad_y * 2 + 8
            scratch = Image.new("RGBA", (pw_patch, ph_patch), (0, 0, 0, 0))
            sdraw = ImageDraw.Draw(scratch)

            cur_x = float(pad_x) - float(bb[0])
            cur_y = float(pad_y)
            for seg_s, rgb in ln:
                seg_clean = _pil_clean_line(seg_s)
                if not seg_clean:
                    continue
                try:
                    seg_runs = _split_font_runs(seg_clean, pf, is_bold=u_is_bold)
                    _draw_text_runs(
                        sdraw,
                        cur_x,
                        cur_y,
                        seg_runs,
                        primary_font=pf,
                        fill=(rgb[0], rgb[1], rgb[2], 255),
                    )
                    adv = sum(float(rf.getlength(rt)) for rt, rf in seg_runs)
                except RuntimeError:
                    bb_seg = _safe_pil_getbbox(pf, seg_clean)
                    adv = float(bb_seg[2] - bb_seg[0]) if bb_seg else float(font_px) * 0.55 * len(seg_clean)
                cur_x += float(adv)

            patch_arr = np.asarray(scratch)
            alpha = patch_arr[:, :, 3]
            if not np.any(alpha > 0):
                continue

            dst_x0 = int(round(draw_x)) - pad_x
            dst_y0 = origin_y_int - pad_y
            dst_x1 = dst_x0 + pw_patch
            dst_y1 = dst_y0 + ph_patch

            cx0_clip = max(0, dst_x0)
            cy0_clip = max(0, dst_y0)
            cx1_clip = min(w1, dst_x1)
            cy1_clip = min(h1, dst_y1)
            if cx1_clip <= cx0_clip or cy1_clip <= cy0_clip:
                continue

            sub_patch = patch_arr[
                cy0_clip - dst_y0 : cy1_clip - dst_y0,
                cx0_clip - dst_x0 : cx1_clip - dst_x0,
            ]
            sub_alpha = sub_patch[:, :, 3].astype(np.float32) / 255.0
            ui_guard = m_ui_out[cy0_clip:cy1_clip, cx0_clip:cx1_clip]
            eff_mask = (sub_alpha > 0.0) & (~ui_guard)
            if not np.any(eff_mask):
                continue

            a_col = sub_alpha[:, :, None]
            dst_slice = canvas[cy0_clip:cy1_clip, cx0_clip:cx1_clip].astype(np.float32)
            src_rgb_slice = sub_patch[:, :, :3].astype(np.float32)
            blended = np.clip(
                np.round(src_rgb_slice * a_col + dst_slice * (1.0 - a_col)), 0, 255
            ).astype(np.uint8)
            canvas[cy0_clip:cy1_clip, cx0_clip:cx1_clip] = np.where(
                eff_mask[:, :, None], blended, canvas[cy0_clip:cy1_clip, cx0_clip:cx1_clip]
            )
            out_rendered_glyph_mask[cy0_clip:cy1_clip, cx0_clip:cx1_clip] |= eff_mask

        if span_x1 > span_x0 and span_y1 > span_y0 and (u.translated or "").strip():
            placed_spans.append(
                ((span_x0, span_y0, span_x1, span_y1), (u.translated or "").strip())
            )

    # Map rendered glyph mask back to source (h0, w0) coordinates for exact redline evaluation
    Y_idx, X_idx = np.indices((h0, w0), dtype=np.int32)
    Y_map = Y_idx.copy()
    X_map = X_idx.copy()
    for s in seams:
        if s.seam_type in ("horizontal_gutter", "1d_gutter") or (
            s.axis == "y" and s.seam_type != "container_3slice"
        ):
            Y_map += np.where(Y_idx >= s.coord, s.delta, 0)
        elif s.seam_type in ("vertical_gutter", "1d_vertical") or (
            s.axis == "x" and s.seam_type != "container_3slice"
        ):
            X_map += np.where(X_idx >= s.coord, s.delta, 0)
        elif s.seam_type == "container_3slice" and s.bbox is not None:
            bx0, by0, bx1, by1 = s.bbox
            eff_cap = min(s.cap_w, max(0, (bx1 - bx0) // 2))
            in_rc = (Y_idx >= by0) & (Y_idx < by1) & (X_idx >= bx1 - eff_cap) & (X_idx < bx1)
            X_map += np.where(in_rc, s.delta, 0)

    valid_map = (Y_map >= 0) & (Y_map < h1) & (X_map >= 0) & (X_map < w1)
    src_rendered_mask = np.zeros((h0, w0), dtype=bool)
    src_rendered_mask[valid_map] = out_rendered_glyph_mask[Y_map[valid_map], X_map[valid_map]]

    report.clipped = clipped_count
    report.seams = seams
    report.text_mask = (m_text_erased | src_rendered_mask) & (~m_ui)
    report.peer_baseline_groups = [
        [float(g["rendered_baseline_y"]) for g in grp if "rendered_baseline_y" in g]
        for grp in peer_plan_groups
        if sum(1 for g in grp if "rendered_baseline_y" in g) >= 2
    ]

    segments: list[dict] = []
    for u in units:
        src_txt = u.text or u.source_read
        tgt_txt = u.translated or src_txt
        segments.append(
            {
                "text": src_txt,
                "translated_text": tgt_txt,
                "location": f"page[{page_no}]:unit[{u.id}]",
                "type": "vision_unit",
            }
        )

    logger.info(
        "[vision-dtp] page %d: %d units (%d active), %d clipped, %d missing, %d seams",
        page_no,
        report.units,
        len(active_units),
        report.clipped,
        len(report.missing),
        len(seams),
    )
    return canvas, segments, report, placed_spans


async def _audit_and_retry_raster_crops(
    *,
    client,
    model: str,
    units: list[Unit],
    page_png: bytes,
    source_lang: str,
    target_lang: str,
    extra_rules: str,
    glossary: list[dict] | None = None,
) -> None:
    """H3 deterministic sanity gate + single-crop (`batch=1`) retry for raster VLM reads.

    Catches numeric/currency hallucinations (e.g. `$6.4M -> $7.8M`, `$7.8M -> $10M`)
    and length-explosion hallucinations (multi-sentence blobs jammed into short headers),
    retrying each suspect crop individually without the full-page thumbnail.
    """
    from infitrans.engine.pdf_typeset_layout import extract_critical_entities  # noqa: PLC0415

    def _crop_defect(u_item: Unit) -> str:
        if u_item.skipped:
            return ""
        src_r = (u_item.source_read or u_item.text or "").strip()
        tgt_r = (u_item.translated or "").strip()
        if not src_r or not tgt_r:
            return ""
        src_ents = extract_critical_entities(src_r)
        tgt_ents = extract_critical_entities(tgt_r)
        tgt_compact = re.sub(r"[\s,]+", "", tgt_r.lower())
        if src_ents:
            missing_e = [e for e in src_ents if e not in tgt_ents and e not in tgt_compact]
            if missing_e:
                return f"missing/mutated numbers/currencies ({', '.join(sorted(missing_e)[:3])})"
            # Also catch hallucinated extra numeric values not in source (e.g. `$6.4M -> $7.8M`)
            extra_e = [e for e in tgt_ents if e not in src_ents and e not in re.sub(r"[\s,]+", "", src_r.lower())]
            if extra_e and len(src_r) <= 40:
                return f"hallucinated numbers ({', '.join(sorted(extra_e)[:3])})"
        if len(src_r) <= 35 and len(tgt_r) > max(95, int(len(src_r) * 4.5)):
            return f"hallucinated length explosion ({len(tgt_r)}ch vs {len(src_r)}ch source)"
        if len(src_r) <= 24 and len(re.findall(r"[.!?]+", tgt_r)) >= 2 and len(tgt_r) > 65:
            return "multi-sentence hallucination on short header"
        return ""

    suspects = [(u, d) for u in units if (d := _crop_defect(u))]
    if not suspects:
        return

    for u_bad, defect in suspects[:8]:
        orig_src = (u_bad.source_read or u_bad.text or "").strip()
        orig_tgt = (u_bad.translated or "").strip()
        try:
            retry_map = await read_regions(
                client,
                model,
                [u_bad],
                page_png,
                dpi=72,
                source_lang=source_lang,
                target_lang=target_lang,
                extra_rules=(
                    (extra_rules or "")
                    + f"\n\nFix defect ({defect}): transcribe and translate ONLY crop 0 concisely, "
                    "copying all numbers, currencies, and percentages verbatim."
                ).strip(),
                batch=1,
            )
            cand_val = (retry_map.get(u_bad.id) or "").strip()
            if cand_val:
                u_bad.translated = _restore_pdf_exact_entities(
                    u_bad.source_read or orig_src, cand_val
                )
            elif u_bad.skipped:
                # Retry confirmed crop is pure numeric/artwork (leave untouched)
                continue
        except Exception:
            pass
        # Final safety net: if a short header STILL explodes > 5x or mutates digits,
        # prefer the cleaner of retry/original or keep numeric source intact.
        post_defect = _crop_defect(u_bad)
        if post_defect and "length explosion" in post_defect and len(orig_tgt) < len(u_bad.translated or ""):
            u_bad.translated = orig_tgt
        elif post_defect and "numbers" in post_defect:
            # Never render mutated numbers onto a chart bar/KPI label
            if len(orig_src) <= 24 and any(ch.isdigit() for ch in orig_src):
                u_bad.skipped = True
                u_bad.translated = ""


async def _translate_image_universal_raster(
    *,
    client,
    model: str,
    orig_rgb,
    page_no: int,
    source_lang: str,
    target_lang: str,
    extra_rules: str,
    font_path: str,
    layout_mode: str = "publish",
    glossary: list[dict] | None = None,
):
    """Translate a raster image via `raster_universal` (2D harmonic inpaint + fixed canvas)."""
    import numpy as np  # noqa: PLC0415
    from PIL import Image  # noqa: PLC0415

    from infitrans.engine.raster_universal import (  # noqa: PLC0415
        ground_universal_raster,
        render_universal_raster,
    )

    pil_im = Image.fromarray(orig_rgb, mode="RGB")
    h0, w0 = orig_rgb.shape[:2]
    blocks = ground_universal_raster(pil_im)
    if not blocks:
        return None

    # Convert grounded UniversalTextBlocks into Units for `read_regions` crop translation.
    units = [
        Unit(
            id=b.id,
            text="",
            bbox=[float(b.bbox[0]), float(b.bbox[1]), float(b.bbox[2]), float(b.bbox[3])],
            size=float(b.estimated_font_px),
            page=page_no,
            dtp_bold=bool(b.is_bold),
            dtp_serif=bool(b.is_serif),
            dtp_align=str(b.alignment or "left"),
        )
        for b in blocks
    ]
    png_buf = io.BytesIO()
    pil_im.save(png_buf, format="PNG")
    png_bytes = png_buf.getvalue()
    tmap = await read_regions(
        client,
        model,
        units,
        png_bytes,
        dpi=72,
        source_lang=source_lang,
        target_lang=target_lang,
        extra_rules=extra_rules,
    )
    missing = apply_translations(units, tmap, glossary=glossary, target_lang=target_lang)
    await _audit_and_retry_raster_crops(
        client=client,
        model=model,
        units=units,
        page_png=png_bytes,
        source_lang=source_lang,
        target_lang=target_lang,
        extra_rules=extra_rules,
        glossary=glossary,
    )

    active_translations: dict[int, str] = {}
    for u in units:
        if not u.skipped and (u.translated or "").strip():
            active_translations[u.id] = u.translated.strip()

    try:
        bundle = resolve_font_bundle(
            target_lang,
            custom_font_path=getattr(settings, "VISION_FONT_PATH", ""),
            exists_fn=os.path.exists,
        )

        def _bundle_font_cb(lang_c: str = "", *, is_serif: bool = False, is_bold: bool = False) -> str:
            _ = lang_c
            return bundle.select_face(bold=is_bold, serif=is_serif)

    except Exception:
        def _bundle_font_cb(lang_c: str = "", *, is_serif: bool = False, is_bold: bool = False) -> str:
            _ = (lang_c, is_serif, is_bold)
            return font_path

    rendered_img, meta = render_universal_raster(
        pil_im,
        blocks,
        active_translations,
        lang=target_lang,
        layout_mode=layout_mode,
        font_resolver=_bundle_font_cb,
        allow_elastic_canvas=False,
    )
    out_rgb = np.array(rendered_img.convert("RGB"))
    # H4: consume true grounded `meta["text_mask"]` (erased ∪ rendered, preferred)
    # falling back to `meta["erase_mask"]`, & `meta["clipped"]` from raster_universal
    # (never tautological `np.any(out_rgb != orig_rgb, axis=-1)`!).
    raw_erase = (
        meta.get("text_mask")
        if (isinstance(meta, dict) and meta.get("text_mask") is not None)
        else (meta.get("erase_mask") if isinstance(meta, dict) else None)
    )
    if raw_erase is not None and getattr(raw_erase, "shape", None) == (h0, w0):
        true_text_mask = np.asarray(raw_erase, dtype=bool)
    else:
        true_text_mask = np.zeros((h0, w0), dtype=bool)
        for b in blocks:
            if b.id in active_translations:
                bx0, by0, bx1, by1 = (int(v) for v in b.bbox)
                true_text_mask[
                    max(0, by0) : min(h0, by1), max(0, bx0) : min(w0, bx1)
                ] = True
    clipped_cnt = int(meta.get("clipped", 0)) if isinstance(meta, dict) else 0

    report = PageReport(
        page=page_no,
        units=len(units),
        clipped=clipped_cnt,
        missing=missing,
        seams=[],
        text_mask=true_text_mask,
        ui_components=[],
    )
    segments: list[dict] = []
    placed_spans: list[tuple[tuple[float, float, float, float], str]] = []
    for u in units:
        src_txt = u.source_read or u.text
        tgt_txt = u.translated or src_txt
        segments.append(
            {
                "text": src_txt,
                "translated_text": tgt_txt,
                "location": f"page[{page_no}]:unit[{u.id}]",
                "type": "vision_unit",
            }
        )
        if tgt_txt and not u.skipped:
            placed_spans.append(((u.bbox[0], u.bbox[1], u.bbox[2], u.bbox[3]), tgt_txt))
    return out_rgb, segments, report, placed_spans, meta


async def _translate_embedded_pdf_images(
    doc,
    page,
    *,
    client,
    model: str,
    source_lang: str,
    target_lang: str,
    extra_rules: str,
    layout_mode: str,
    font_path: str,
    seen_xrefs: set[int],
    sem: asyncio.Semaphore,
    glossary: list[dict] | None = None,
) -> list[dict]:
    """Option 1A automatic hybrid-PDF embedded raster diagram translation.

    Inspects `page.get_images(full=True)`, skips full-page backgrounds, tiny icons,
    and smooth photographs/portraits via `raster_universal.is_text_bearing_diagram`
    so photos stay 100% bit-exact, and translates text-bearing diagrams/charts via
    `raster_universal` + `page.replace_image(xref, ...)`.
    """
    from PIL import Image  # noqa: PLC0415

    from infitrans.engine.raster_universal import (  # noqa: PLC0415
        ground_universal_raster,
        is_text_bearing_diagram,
        render_universal_raster,
    )

    extra_segs: list[dict] = []
    prect = page.rect
    parea = max(1.0, float(prect.width) * float(prect.height))
    try:
        imgs = page.get_images(full=True)
    except Exception:
        return extra_segs
    if not imgs:
        return extra_segs

    try:
        bundle = resolve_font_bundle(
            target_lang,
            custom_font_path=getattr(settings, "VISION_FONT_PATH", ""),
            exists_fn=os.path.exists,
        )

        def _emb_font_cb(lang_c: str = "", *, is_serif: bool = False, is_bold: bool = False) -> str:
            _ = lang_c
            return bundle.select_face(bold=is_bold, serif=is_serif)

    except Exception:
        def _emb_font_cb(lang_c: str = "", *, is_serif: bool = False, is_bold: bool = False) -> str:
            _ = (lang_c, is_serif, is_bold)
            return font_path

    for info in imgs:
        xref = int(info[0])
        smask = int(info[1]) if len(info) > 1 else 0
        if xref <= 0 or xref in seen_xrefs or smask > 0:
            continue
        seen_xrefs.add(xref)
        # Skip full-bleed background artwork (>85% of page)
        try:
            max_cov = 0.0
            for ir in page.get_image_rects(xref):
                inter = ir & prect
                if not inter.is_empty:
                    max_cov = max(max_cov, (float(inter.width) * float(inter.height)) / parea)
            if max_cov >= 0.85:
                continue
        except Exception:
            pass

        try:
            extracted = doc.extract_image(xref)
        except Exception:
            continue
        if not extracted or not extracted.get("image"):
            continue
        raw_bytes = extracted["image"]
        ext = str(extracted.get("ext") or "png").lower()
        try:
            with Image.open(io.BytesIO(raw_bytes)) as raw_im:
                pil_im = raw_im.copy()
        except Exception:
            continue
        if pil_im.width < 100 or pil_im.height < 64:
            continue

        # Deterministic photo vs diagram gate: smooth photos/portraits stay bit-exact!
        if not is_text_bearing_diagram(pil_im):
            continue

        blocks = ground_universal_raster(pil_im)
        if not blocks:
            continue

        emb_units = [
            Unit(
                id=b.id,
                text="",
                bbox=[float(b.bbox[0]), float(b.bbox[1]), float(b.bbox[2]), float(b.bbox[3])],
                size=float(b.estimated_font_px),
                page=page.number,
                dtp_bold=bool(b.is_bold),
                dtp_serif=bool(b.is_serif),
            )
            for b in blocks
        ]
        pbuf = io.BytesIO()
        pil_im.convert("RGB").save(pbuf, format="PNG")
        emb_png = pbuf.getvalue()
        async with sem:
            tmap = await read_regions(
                client,
                model,
                emb_units,
                emb_png,
                dpi=72,
                source_lang=source_lang,
                target_lang=target_lang,
                extra_rules=extra_rules,
            )
            apply_translations(emb_units, tmap, glossary=glossary, target_lang=target_lang)
            await _audit_and_retry_raster_crops(
                client=client,
                model=model,
                units=emb_units,
                page_png=emb_png,
                source_lang=source_lang,
                target_lang=target_lang,
                extra_rules=extra_rules,
                glossary=glossary,
            )
        trans_dict = {
            u.id: u.translated.strip()
            for u in emb_units
            if not u.skipped and (u.translated or "").strip()
        }
        if not trans_dict:
            continue

        rendered_im, meta = render_universal_raster(
            pil_im,
            blocks,
            trans_dict,
            lang=target_lang,
            layout_mode=layout_mode,
            font_resolver=_emb_font_cb,
            allow_elastic_canvas=False,
        )
        if meta.get("blocks_rendered", 0) <= 0:
            continue
        out_buf = io.BytesIO()
        if ext in ("jpg", "jpeg"):
            rendered_im.convert("RGB").save(out_buf, format="JPEG", quality=95, subsampling=0)
        else:
            rendered_im.save(out_buf, format="PNG")
        try:
            page.replace_image(xref, stream=out_buf.getvalue())
            logger.info(
                "[vision] hybrid-PDF p%d xref=%d: translated %d embedded diagram block(s) (PIM=%.1f%%)",
                page.number,
                xref,
                meta.get("blocks_rendered", 0),
                float(meta.get("pim_outside_text_mask", 100.0)),
            )
            for u in emb_units:
                if not u.skipped and (u.translated or "").strip():
                    extra_segs.append(
                        {
                            "text": u.source_read or u.text,
                            "translated_text": u.translated,
                            "location": f"page[{page.number}]:img[{xref}]:block[{u.id}]",
                            "type": "embedded_diagram",
                        }
                    )
        except Exception as exc:
            logger.debug("replace_image skipped on p%d xref=%d: %s", page.number, xref, exc)
    return extra_segs


def _is_structured_ui_screenshot(orig_rgb) -> bool:
    """Detect multi-card digital web/app UI forms that benefit from elastic-seam DTP.

    Single-card posters, dark infographics, and scanned document pages route through
    `raster_universal` (2D harmonic inpainting + fixed canvas).
    """
    import numpy as np  # noqa: PLC0415

    try:
        from infitrans.engine import facts as _ui_facts  # noqa: PLC0415

        h_grad = np.abs(np.diff(orig_rgb.astype(np.int16), axis=1)).max(axis=2)
        digital_flat_frac = float((h_grad <= 2).mean())
        if digital_flat_frac < 0.55:
            return False
        ui_bg = _ui_facts.page_background(orig_rgb)
        ui_bands = _ui_facts.colour_bands(orig_rgb, ui_bg)
        ui_cards = _ui_facts.white_cards(orig_rgb, ui_bg, ui_bands)
        ui_btns = _ui_facts.solid_buttons(orig_rgb, ui_bg, ui_bands)
        if len(ui_cards) >= 2 and bool(ui_btns or ui_bands):
            return True
        if len(ui_cards) == 1 and ui_bands:
            return True
        if len(ui_cards) == 1 and ui_btns:
            w_img = float(orig_rgb.shape[1])
            return any(
                abs(((float(b["x0"]) + float(b["x1"])) * 0.5) - 0.5 * w_img)
                > 0.10 * w_img
                for b in ui_btns
            )
        return False
    except Exception:
        return False


async def _translate_image_pixel_preserving(
    client,
    model: str,
    src_path: str,
    out_path: str,
    source_lang: str,
    target_lang: str,
    extra_rules: str,
    font_path: str,
    on_progress=None,
    glossary: list[dict] | None = None,
    layout_mode: str = "publish",
) -> tuple[str, list[dict], list[PageReport]]:
    """Translate a raster image directly on its native pixel array.

    Routes non-UI rasters (posters, cards, dark-mode gradients, book scans, photos
    with text) through `raster_universal` (2D harmonic inpainting + fixed canvas),
    and routes structured web/app UI screenshots with buttons/cards through the
    3-pillar elastic-seam DTP engine (which also runs 2D harmonic inpainting).
    """
    import numpy as np  # noqa: PLC0415
    from PIL import Image, PngImagePlugin  # noqa: PLC0415

    with Image.open(src_path) as src_im:
        orig_rgb = np.array(src_im.convert("RGB"))
    h0, w0 = orig_rgb.shape[:2]
    out_path = os.path.splitext(out_path)[0] + ".png"

    use_structured_ui_dtp = _is_structured_ui_screenshot(orig_rgb)

    univ_res = None
    if not use_structured_ui_dtp:
        try:
            univ_res = await _translate_image_universal_raster(
                client=client,
                model=model,
                orig_rgb=orig_rgb,
                page_no=0,
                source_lang=source_lang,
                target_lang=target_lang,
                extra_rules=extra_rules,
                font_path=font_path,
                layout_mode=layout_mode,
                glossary=glossary,
            )
        except Exception as univ_err:
            logger.debug("[vision] raster_universal fallback to DTP: %s", univ_err)
            univ_res = None

    if univ_res is not None:
        canvas, segments, report, _, _ = univ_res
    else:
        canvas, segments, report, _ = await _translate_raster_array_dtp(
            client=client,
            model=model,
            orig_rgb=orig_rgb,
            page_no=0,
            source_lang=source_lang,
            target_lang=target_lang,
            extra_rules=extra_rules,
            font_path=font_path,
            glossary=glossary,
        )

    vis_txt = " ".join(
        (s.get("translated_text") or "").strip() for s in segments
    ).strip()
    pinfo = PngImagePlugin.PngInfo()
    if vis_txt:
        pinfo.add_itxt("infitrans:text", vis_txt)
    if report.seams:
        seam_payload = [
            {
                "seam_type": s.seam_type,
                "axis": s.axis,
                "coord": s.coord,
                "delta": s.delta,
                "bbox": list(s.bbox) if s.bbox is not None else None,
                "cap_w": s.cap_w,
            }
            for s in report.seams
        ]
        pinfo.add_itxt("infitrans:seams", json.dumps(seam_payload, ensure_ascii=False))
    if report.text_mask is not None:
        import base64 as _b64  # noqa: PLC0415
        import zlib as _zlib  # noqa: PLC0415

        packed_bits = np.packbits(report.text_mask.astype(np.uint8)).tobytes()
        mask_payload = {
            "shape": [int(h0), int(w0)],
            "zlib_b64": _b64.b64encode(_zlib.compress(packed_bits, level=9)).decode(
                "ascii"
            ),
        }
        pinfo.add_itxt("infitrans:text_mask", json.dumps(mask_payload))
    if report.peer_baseline_groups:
        pinfo.add_itxt(
            "infitrans:peer_baselines",
            json.dumps(report.peer_baseline_groups),
        )
    pinfo.add_itxt("infitrans:clipped", str(int(report.clipped or 0)))

    Image.fromarray(canvas).save(out_path, pnginfo=pinfo)
    if on_progress:
        on_progress(1, 1)
    return out_path, segments, [report]


# ── Orchestration ────────────────────────────────────────────────────────────


async def translate_document(
    client,
    model: str,
    src_path: str,
    out_path: str,
    file_type: str,
    source_lang: str = "ja",
    target_lang: str = "vi",
    extra_rules: str = "",
    on_progress=None,
    glossary: list[dict] | None = None,
    enable_layout_preservation: bool = True,
    owner_id: str | None = None,
    **kwargs,
) -> tuple[str, list[dict], list[PageReport]]:
    """Translate a PDF or image, preserving layout.

    Returns (output_path, segments, page_reports). `segments` uses the same dict
    shape as the deterministic extractors, so confidence scoring, the review
    editor and XLIFF export keep working unchanged.
    """
    pymupdf = _require_pymupdf()
    font = _resolve_font_compat(target_lang)
    dpi = getattr(settings, "VISION_DPI", 200)
    layout_mode = str(
        kwargs.get("layout_mode")
        or getattr(settings, "LAYOUT_MODE", "publish")
        or "publish"
    ).strip().lower()
    domain = str(kwargs.get("domain") or "general").strip().lower()
    translate_embedded_images = bool(kwargs.get("translate_embedded_images", True))

    from infitrans.engine.glossary import format_glossary_prompt_block  # noqa: PLC0415
    from infitrans.engine.prompt_router import PromptRouter  # noqa: PLC0415
    from infitrans.llm.model_profile import resolve_model_profile  # noqa: PLC0415

    doc_profile = resolve_model_profile(model, is_vision=False)
    try:
        doc_font_bundle = resolve_font_bundle(
            target_lang,
            custom_font_path=getattr(settings, "VISION_FONT_PATH", ""),
            exists_fn=os.path.exists,
        )
    except Exception:
        doc_font_bundle = None

    if file_type in IMAGE_TYPES and enable_layout_preservation:
        return await _translate_image_pixel_preserving(
            client=client,
            model=model,
            src_path=src_path,
            out_path=out_path,
            source_lang=source_lang,
            target_lang=target_lang,
            extra_rules=extra_rules,
            font_path=font,
            on_progress=on_progress,
            glossary=glossary,
            layout_mode=layout_mode,
        )

    if file_type in IMAGE_TYPES:
        with pymupdf.open(src_path) as img_doc:
            pdf_bytes = img_doc.convert_to_pdf()
        doc = pymupdf.open("pdf", pdf_bytes)
    else:
        doc = pymupdf.open(src_path)

    try:

        segments: list[dict] = []
        reports: list[PageReport] = []
        pdf_page_seams: dict[str, list[dict]] = {}
        doc_tm: dict[str, str] = {}
        running_rot_tm: dict[tuple[int, str], str] = {}
        running_hf_tm: dict[str, str] = {}
        seen_embedded_xrefs: set[int] = set()

        total_pages = len(doc)

        def _page_span_and_img_stats(pg) -> tuple[int, int, float]:
            prect = pg.rect
            parea = max(1.0, float(prect.width) * float(prect.height))
            n_sp = 0
            n_alpha = 0
            for blk in pg.get_text("dict").get("blocks", []):
                if blk.get("type") != 0:
                    continue
                for ln in blk.get("lines", []):
                    for sp_d in ln.get("spans", []):
                        stxt = (sp_d.get("text") or "").strip()
                        if stxt:
                            n_sp += 1
                            if any(ch.isalpha() for ch in stxt):
                                n_alpha += 1
            mcov = 0.0
            for img_info in pg.get_images(full=True):
                try:
                    for ir in pg.get_image_rects(img_info[0]):
                        inter = ir & prect
                        if not inter.is_empty:
                            cov = (float(inter.width) * float(inter.height)) / parea
                            if cov > mcov:
                                mcov = cov
                except Exception:
                    pass
            return n_sp, n_alpha, mcov

        doc_mostly_digital = False
        if file_type == "pdf" and total_pages >= 3:
            if total_pages <= 40:
                sample_pnos = list(range(total_pages))
            else:
                step_s = (total_pages - 1) / 39.0
                sample_pnos = sorted({int(round(i * step_s)) for i in range(40)})
            digital_hits = sum(1 for sp_no in sample_pnos if has_text_layer(doc[sp_no]))
            doc_mostly_digital = (digital_hits / max(1, len(sample_pnos))) >= 0.55

        # Document Brief + Auto-Glossary Lock once per multi-page digital PDF (real LLM clients).
        doc_brief = str(kwargs.get("doc_brief") or "").strip()
        active_glossary: list[dict] | None = list(glossary) if glossary else None
        client_mod = getattr(client, "__module__", "") or ""
        if (
            file_type == "pdf"
            and total_pages >= 2
            and not doc_brief
            and client_mod.startswith(("infitrans.", "app."))
        ):
            try:
                from infitrans.engine.translator import Translator  # noqa: PLC0415

                sample_segs: list[dict] = []
                for spno in range(min(total_pages, 4)):
                    spg = doc[spno]
                    if not has_text_layer(spg):
                        continue
                    for su in ground_pdf_page(spg, spno):
                        if not su.skipped and (su.text or "").strip():
                            sample_segs.append({"text": su.text.strip()})
                        if len(sample_segs) >= 60:
                            break
                    if len(sample_segs) >= 60:
                        break
                if len(sample_segs) >= 6:
                    ctx_tr = Translator(client=client, model=model)
                    extracted_brief, merged_gloss = await ctx_tr.extract_document_context(
                        sample_segs,
                        source_lang=source_lang,
                        target_lang=target_lang,
                        domain_code=domain,
                        user_glossary=active_glossary,
                    )
                    if extracted_brief:
                        doc_brief = extracted_brief
                    if merged_gloss:
                        active_glossary = merged_gloss
            except Exception as ctx_err:
                logger.debug("[vision] document brief/auto-glossary skipped: %s", ctx_err)

        glossary_block = (
            format_glossary_prompt_block(active_glossary, sanitize_delimiter=True)
            if active_glossary
            else ""
        )

        eff_vision_dpi = (
            min(int(dpi), 144)
            if (file_type == "pdf" and doc_mostly_digital and total_pages >= 25)
            else int(dpi)
        )
        cfg_conc = max(1, int(getattr(settings, "MAX_CONCURRENT_BATCHES", 5) or 5))
        max_conc = max(1, min(cfg_conc, doc_profile.max_concurrent))
        sem = asyncio.Semaphore(max_conc)

        def _is_hf_margin_unit(u_item: Unit, page_h: float) -> bool:
            if page_h <= 0.0:
                return False
            return (
                u_item.bbox[3] <= 0.095 * page_h
                or u_item.bbox[1] >= 0.905 * page_h
            )

        async def _run_path_a_llm(
            pno_w: int,
            units_w: list[Unit],
            png_w: bytes | None,
            pre_tmap_w: dict[int, str],
        ) -> tuple[int, list[Unit], list[int]]:
            unresolved_u = [
                u
                for u in units_w
                if not getattr(u, "skipped", False) and u.id not in pre_tmap_w
            ]
            tmap_w: dict[int, str] = dict(pre_tmap_w)
            if unresolved_u:
                async with sem:
                    got_w = await read_units(
                        client,
                        model,
                        unresolved_u,
                        png_w,
                        source_lang,
                        target_lang,
                        extra_rules,
                        max_units=doc_profile.batch_units,
                        max_chars=doc_profile.batch_max_chars,
                        domain=domain,
                        glossary_block=glossary_block,
                        doc_brief=doc_brief,
                    )
                    tmap_w.update(got_w)
            missing_w = apply_translations(
                units_w, tmap_w, glossary=active_glossary, target_lang=target_lang
            )
            if missing_w:
                retry_u = [
                    u
                    for u in units_w
                    if u.id in set(missing_w) and not getattr(u, "skipped", False)
                ]
                if retry_u:
                    async with sem:
                        retry_got = await read_units(
                            client,
                            model,
                            retry_u,
                            png_w,
                            source_lang,
                            target_lang,
                            extra_rules + "\n\nThese were skipped. Translate every one.",
                            max_units=min(6, doc_profile.batch_units),
                            max_chars=min(1200, doc_profile.batch_max_chars),
                            domain=domain,
                            glossary_block=glossary_block,
                            doc_brief=doc_brief,
                            use_compact_prompt=False,
                        )
                    tmap_w = {**tmap_w, **retry_got}
                    missing_w = apply_translations(
                        units_w,
                        tmap_w,
                        glossary=active_glossary,
                        target_lang=target_lang,
                    )
                    if missing_w:
                        micro_u = [
                            u
                            for u in units_w
                            if u.id in set(missing_w) and not getattr(u, "skipped", False)
                        ]
                        if micro_u:
                            async with sem:
                                micro_got = await read_units(
                                    client,
                                    model,
                                    micro_u[:12],
                                    png_w,
                                    source_lang,
                                    target_lang,
                                    extra_rules
                                    + "\n\nTranslate every remaining unit concisely.",
                                    max_units=2 if len(micro_u) <= 8 else 4,
                                    max_chars=700,
                                    domain=domain,
                                    glossary_block=glossary_block,
                                    doc_brief=doc_brief,
                                    use_compact_prompt=False,
                                )
                            tmap_w = {**tmap_w, **micro_got}
                            missing_w = apply_translations(
                                units_w,
                                tmap_w,
                                glossary=active_glossary,
                                target_lang=target_lang,
                            )

            # Post-batch RALPH repair loop (residue, dropped numbers/URLs, glossary, inline tags).
            if client_mod.startswith(("infitrans.", "app.")) or kwargs.get("enable_ralph_repair"):
                flagged_ralph = _ralph_find_repair_units(
                    units_w,
                    source_lang=source_lang,
                    target_lang=target_lang,
                    glossary=active_glossary,
                )
                if flagged_ralph:
                    repair_units = [u for u, _reason in flagged_ralph[:12]]
                    reasons_hint = "; ".join(
                        f"[{u.id}]: {rsn}" for u, rsn in flagged_ralph[:8]
                    )
                    async with sem:
                        rep_got = await read_units(
                            client,
                            model,
                            repair_units,
                            png_w,
                            source_lang,
                            target_lang,
                            extra_rules
                            + f"\n\nFix these specific defects ({reasons_hint}). "
                            "Translate fully with zero source-language residue, exact numbers/URLs, "
                            "glossary terms, and intact inline tags.",
                            max_units=min(6, doc_profile.batch_units),
                            max_chars=min(1200, doc_profile.batch_max_chars),
                            domain=domain,
                            glossary_block=glossary_block,
                            doc_brief=doc_brief,
                            use_compact_prompt=False,
                        )
                    if rep_got:
                        tmap_w = {**tmap_w, **rep_got}
                        missing_w = apply_translations(
                            units_w,
                            tmap_w,
                            glossary=active_glossary,
                            target_lang=target_lang,
                        )

            return pno_w, units_w, missing_w

        async def _commit_path_a_page(
            pno_c: int, units_c: list[Unit], missing_c: list[int]
        ) -> None:
            page_c = doc[pno_c]
            page_h_c = float(page_c.rect.height)
            report_c = PageReport(page=pno_c, units=len(units_c))
            if not units_c:
                if translate_embedded_images and enable_layout_preservation:
                    emb_segs = await _translate_embedded_pdf_images(
                        doc,
                        page_c,
                        client=client,
                        model=model,
                        source_lang=source_lang,
                        target_lang=target_lang,
                        extra_rules=extra_rules,
                        layout_mode=layout_mode,
                        font_path=font,
                        seen_xrefs=seen_embedded_xrefs,
                        sem=sem,
                        glossary=active_glossary,
                    )
                    segments.extend(emb_segs)
                reports.append(report_c)
                if on_progress:
                    on_progress(pno_c + 1, total_pages)
                return

            missing_set = set(missing_c)
            for u in units_c:
                if getattr(u, "skipped", False):
                    missing_set.discard(u.id)
                    continue
                src_norm = " ".join((u.text or "").split())
                if not src_norm or not any(c.isalpha() for c in src_norm):
                    continue
                cur_tgt = (u.translated or "").strip()
                cur_norm = " ".join(cur_tgt.split())
                if u.rotate in (90, 270):
                    rot_key = (u.rotate, src_norm)
                    if rot_key in running_rot_tm:
                        u.translated = running_rot_tm[rot_key]
                        missing_set.discard(u.id)
                        cur_tgt = u.translated
                        cur_norm = " ".join(cur_tgt.split())
                    elif (
                        cur_tgt
                        and u.id not in missing_set
                        and cur_norm.lower() != src_norm.lower()
                    ):
                        running_rot_tm[rot_key] = cur_tgt
                if _is_hf_margin_unit(u, page_h_c) and 2 <= len(src_norm) <= 140:
                    if src_norm in running_hf_tm:
                        u.translated = running_hf_tm[src_norm]
                        missing_set.discard(u.id)
                        cur_tgt = u.translated
                        cur_norm = " ".join(cur_tgt.split())
                    elif (
                        cur_tgt
                        and u.id not in missing_set
                        and cur_norm.lower() != src_norm.lower()
                    ):
                        running_hf_tm[src_norm] = cur_tgt
                if 2 <= len(src_norm) <= 90:
                    if (
                        u.id in missing_set
                        or not cur_tgt
                        or cur_norm.lower() == src_norm.lower()
                    ) and src_norm in doc_tm:
                        u.translated = doc_tm[src_norm]
                        missing_set.discard(u.id)
                    elif (
                        cur_tgt
                        and u.id not in missing_set
                        and cur_norm.lower() != src_norm.lower()
                    ):
                        doc_tm.setdefault(src_norm, cur_tgt)

            report_c.missing = [uid for uid in missing_c if uid in missing_set]

            # Keep a lightweight 1-page pre-redaction snapshot if Tier 5 rephrase may run.
            allow_tier5 = (
                layout_mode in ("publish", "reflow")
                and (
                    client_mod.startswith(("infitrans.", "app."))
                    or bool(kwargs.get("enable_tier5_rephrase"))
                )
            )
            page_snap_bytes: bytes | None = None
            if allow_tier5:
                try:
                    snap_doc = pymupdf.open()
                    snap_doc.insert_pdf(doc, from_page=pno_c, to_page=pno_c)
                    page_snap_bytes = snap_doc.tobytes()
                    snap_doc.close()
                except Exception:
                    page_snap_bytes = None

            report_c.clipped = typeset_page(
                page_c,
                units_c,
                font,
                page_png=None,
                dpi=dpi,
                enable_layout_preservation=enable_layout_preservation,
                layout_mode=layout_mode,
                target_lang=target_lang,
                font_bundle=doc_font_bundle,
                doc=doc,
            )

            # Tier 5: Targeted Concise-Rephrase Hook for the rare 1-3 overflowing/crushed units.
            ov_cands = LAST_TYPESET_STATS.get("overflow_candidates") or []
            if allow_tier5 and ov_cands and page_snap_bytes is not None:
                try:
                    rephrase_prompt = PromptRouter.build_concise_rephrase_prompt(
                        ov_cands[:3],
                        target_lang,
                        glossary_block=glossary_block,
                    )
                    src_n, tgt_n = _language_names(source_lang, target_lang)
                    rep_sys = _SYSTEM.format(source=src_n, target=tgt_n)
                    async with sem:
                        rep_raw = await _generate_with_profile(
                            client,
                            model=model,
                            prompt=rephrase_prompt,
                            system=rep_sys,
                            images=None,
                            num_ctx=settings.TRANSLATION_NUM_CTX,
                            unit_count=len(ov_cands[:3]),
                            total_src_chars=sum(len(c["current"]) for c in ov_cands[:3]),
                            is_vision=False,
                        )
                    rep_map = parse_translations(rep_raw)
                    by_id_c = {u.id: u for u in units_c}
                    accepted_any = False
                    for cand_item in ov_cands[:3]:
                        uid_c = cand_item["id"]
                        new_txt = (rep_map.get(uid_c) or "").strip()
                        u_c = by_id_c.get(uid_c)
                        if (
                            u_c is not None
                            and new_txt
                            and len(strip_inline_tags(new_txt)) < len(strip_inline_tags(cand_item["current"]))
                            and verify_rephrase_entities(
                                cand_item["source"],
                                strip_inline_tags(new_txt),
                                glossary=active_glossary,
                                baseline_translated=strip_inline_tags(cand_item["current"]),
                            )
                        ):
                            if getattr(u_c, "tagged_source", ""):
                                new_txt = repair_inline_tags(
                                    new_txt, u_c.tagged_source, getattr(u_c, "accent_palette", None)
                                )
                            elif "<" in new_txt:
                                new_txt = strip_inline_tags(new_txt)
                            new_txt = _restore_pdf_exact_entities(
                                u_c.text or cand_item["source"], new_txt
                            )
                            u_c.translated = new_txt
                            u_c.clipped = False
                            accepted_any = True
                    if accepted_any:
                        snap_restore = pymupdf.open("pdf", page_snap_bytes)
                        try:
                            doc.delete_page(pno_c)
                            doc.insert_pdf(snap_restore, from_page=0, to_page=0, start_at=pno_c)
                        finally:
                            snap_restore.close()
                        page_c = doc[pno_c]
                        report_c.clipped = typeset_page(
                            page_c,
                            units_c,
                            font,
                            page_png=None,
                            dpi=dpi,
                            enable_layout_preservation=enable_layout_preservation,
                            layout_mode=layout_mode,
                            target_lang=target_lang,
                            font_bundle=doc_font_bundle,
                            doc=doc,
                        )
                except Exception as t5_err:
                    logger.debug("[vision] Tier 5 concise rephrase skipped on p%d: %s", pno_c, t5_err)

            # Option 1A automatic hybrid-PDF embedded raster diagram translation
            if translate_embedded_images and enable_layout_preservation:
                emb_segs = await _translate_embedded_pdf_images(
                    doc,
                    page_c,
                    client=client,
                    model=model,
                    source_lang=source_lang,
                    target_lang=target_lang,
                    extra_rules=extra_rules,
                    layout_mode=layout_mode,
                    font_path=font,
                    seen_xrefs=seen_embedded_xrefs,
                    sem=sem,
                    glossary=active_glossary,
                )
                segments.extend(emb_segs)

            reports.append(report_c)
            for u in units_c:
                src_txt = u.text or u.source_read
                segments.append(
                    {
                        "text": src_txt,
                        "translated_text": strip_inline_tags(u.translated or src_txt),
                        "location": f"page[{pno_c}]:unit[{u.id}]",
                        "type": "vision_unit",
                    }
                )
            if on_progress:
                on_progress(pno_c + 1, total_pages)
            logger.info(
                "[vision] page %d: %d units, %d clipped, %d missing",
                pno_c,
                report_c.units,
                report_c.clipped,
                len(report_c.missing),
            )

        vcache_doc = _get_vision_cache(client)
        vcache_domain = (
            "vision_v3:"
            + hashlib.sha256(
                f"{extra_rules}|{glossary_block}|{doc_brief}".encode("utf-8")
            ).hexdigest()[:12]
            if vcache_doc is not None
            else ""
        )

        async def _flush_path_a_wave(wave_pnos: list[int]) -> None:
            if not wave_pnos:
                return
            prepared: list[tuple[int, list[Unit], bytes | None, dict[int, str]]] = []
            for wpno in wave_pnos:
                wpage = doc[wpno]
                w_h = float(wpage.rect.height)
                wunits = ground_pdf_page(wpage, wpno)
                pre_tmap: dict[int, str] = {}
                needs_png = False
                for wu in wunits:
                    if getattr(wu, "skipped", False):
                        continue
                    sn = " ".join((wu.text or "").split())
                    if wu.rotate in (90, 270) and (wu.rotate, sn) in running_rot_tm:
                        pre_tmap[wu.id] = running_rot_tm[(wu.rotate, sn)]
                        continue
                    if _is_hf_margin_unit(wu, w_h) and sn in running_hf_tm:
                        pre_tmap[wu.id] = running_hf_tm[sn]
                        continue
                    if (
                        vcache_doc is not None
                        and len(sn) >= 18
                        and any(ch.isalpha() for ch in sn)
                    ):
                        c_key = " ".join((getattr(wu, "tagged_source", "") or (wu.text or "")).split())
                        c_hit = vcache_doc.get(
                            f"u:{c_key}",
                            source_lang=source_lang,
                            target_lang=target_lang,
                            model=model,
                            domain=vcache_domain,
                        )
                        if c_hit and c_hit.strip():
                            pre_tmap[wu.id] = c_hit
                            continue
                    needs_png = True
                # Option 3A text-only fast path: avoid rasterizing born-digital PDF pages
                # when ModelProfile does not attach full-page images on clean text pages.
                wpng = (
                    wpage.get_pixmap(dpi=eff_vision_dpi).tobytes("png")
                    if (needs_png and doc_profile.attach_page_image_born_digital)
                    else None
                )
                prepared.append((wpno, wunits, wpng, pre_tmap))

            results = await asyncio.gather(
                *(
                    _run_path_a_llm(wpno, wunits, wpng, pre_tmap)
                    for wpno, wunits, wpng, pre_tmap in prepared
                )
            )
            prepared.clear()
            for wpno, wunits, wmissing in sorted(results, key=lambda r: r[0]):
                await _commit_path_a_page(wpno, wunits, wmissing)

        pending_path_a: list[int] = []
        for pno in range(total_pages):
            page = doc[pno]
            from_text_layer = file_type == "pdf" and has_text_layer(page)
            if file_type == "pdf" and doc_mostly_digital and (
                pno == 0 or not from_text_layer
            ):
                n_sp_p, n_alpha_p, max_cov_p = _page_span_and_img_stats(page)
                if pno == 0 and max_cov_p >= 0.85 and n_alpha_p <= 1:
                    await _flush_path_a_wave(pending_path_a)
                    pending_path_a = []
                    reports.append(PageReport(page=0, units=0))
                    if on_progress:
                        on_progress(1, total_pages)
                    logger.info("[vision] page 0: full-bleed cover artwork preserved untouched")
                    continue
                if not from_text_layer and n_sp_p >= 1 and max_cov_p < 0.85:
                    from_text_layer = True

            if from_text_layer:
                pending_path_a.append(pno)
                if len(pending_path_a) >= max_conc:
                    await _flush_path_a_wave(pending_path_a)
                    pending_path_a = []
                continue

            await _flush_path_a_wave(pending_path_a)
            pending_path_a = []
            page = doc[pno]

            if not from_text_layer and enable_layout_preservation:
                import numpy as np  # noqa: PLC0415
                from PIL import Image  # noqa: PLC0415

                src_rect = page.rect
                pix = page.get_pixmap(dpi=dpi, alpha=False)
                orig_rgb = (
                    np.frombuffer(pix.samples, dtype=np.uint8)
                    .reshape(pix.height, pix.width, 3)
                    .copy()
                )
                sx = float(pix.width) / max(float(src_rect.width), 1.0)
                sy = float(pix.height) / max(float(src_rect.height), 1.0)

                univ_res = None
                if not _is_structured_ui_screenshot(orig_rgb):
                    try:
                        univ_res = await _translate_image_universal_raster(
                            client=client,
                            model=model,
                            orig_rgb=orig_rgb,
                            page_no=pno,
                            source_lang=source_lang,
                            target_lang=target_lang,
                            extra_rules=extra_rules,
                            font_path=font,
                            layout_mode=layout_mode,
                            glossary=glossary,
                        )
                    except Exception as univ_err:
                        logger.debug(
                            "[vision] scanned PDF p%d raster_universal fallback to DTP: %s",
                            pno,
                            univ_err,
                        )
                        univ_res = None

                if univ_res is not None:
                    canvas_rgb, page_segs, report, placed_spans, _ = univ_res
                else:
                    canvas_rgb, page_segs, report, placed_spans = (
                        await _translate_raster_array_dtp(
                            client=client,
                            model=model,
                            orig_rgb=orig_rgb,
                            page_no=pno,
                            source_lang=source_lang,
                            target_lang=target_lang,
                            extra_rules=extra_rules,
                            font_path=font,
                            glossary=glossary,
                        )
                    )
                new_w_pt = float(canvas_rgb.shape[1]) / sx
                new_h_pt = float(canvas_rgb.shape[0]) / sy
                pbuf = io.BytesIO()
                Image.fromarray(canvas_rgb).save(pbuf, format="PNG")

                new_page = doc.new_page(pno=pno, width=new_w_pt, height=new_h_pt)
                new_page.insert_image(new_page.rect, stream=pbuf.getvalue())
                try:
                    ocr_font = pymupdf.Font(fontfile=font)
                except Exception:
                    ocr_font = None
                ocr_font_inserted = False
                for (px0, py0, px1, py1), sp_txt in placed_spans:
                    clean_ocr = " ".join((sp_txt or "").replace("\xa0", " ").split())
                    if not clean_ocr:
                        continue
                    if not ocr_font_inserted:
                        ocr_buf = load_clean_ttf_buffer(font)
                        if ocr_buf is not None:
                            new_page.insert_font(fontname="infi", fontbuffer=ocr_buf)
                        else:
                            new_page.insert_font(fontname="infi", fontfile=font)
                        ocr_font_inserted = True
                    pt_x = max(2.0, min(float(px0) / sx, max(2.0, new_w_pt - 12.0)))
                    pt_y = max(6.0, min(float(py1) / sy, max(6.0, new_h_pt - 2.0)))
                    pt_sz = max(5.0, min(14.0, (float(py1 - py0) / sy) * 0.7))
                    # Clamp invisible searchable OCR text strictly inside both the block
                    # width and page right margin (`new_w_pt - 4.0`) so multi-line blocks
                    # flattened to 1 searchable line never trigger `page_overflow`.
                    max_x1 = min(float(px1) / sx, new_w_pt - 4.0)
                    avail_ocr_w = max(8.0, max_x1 - pt_x)
                    if ocr_font is not None:
                        w_at_1 = ocr_font.text_length(clean_ocr, fontsize=1.0)
                        if w_at_1 > 0.0 and w_at_1 * pt_sz > avail_ocr_w:
                            pt_sz = max(2.0, (avail_ocr_w - 0.5) / w_at_1)
                    else:
                        est_w = len(clean_ocr) * 0.55 * pt_sz
                        if est_w > avail_ocr_w:
                            pt_sz = max(2.0, (avail_ocr_w - 0.5) / max(1.0, len(clean_ocr) * 0.55))
                    new_page.insert_text(
                        (pt_x, pt_y),
                        clean_ocr,
                        fontsize=pt_sz,
                        fontname="infi",
                        render_mode=3,
                    )
                doc.delete_page(pno + 1)

                if report.seams:
                    pdf_page_seams[str(pno)] = [
                        {
                            "seam_type": s.seam_type,
                            "axis": s.axis,
                            "coord": s.coord,
                            "delta": s.delta,
                            "bbox": list(s.bbox) if s.bbox is not None else None,
                            "cap_w": s.cap_w,
                        }
                        for s in report.seams
                    ]
                reports.append(report)
                segments.extend(page_segs)
                if on_progress:
                    on_progress(pno + 1, total_pages)
                continue

            png = page.get_pixmap(dpi=dpi).tobytes("png")
            import numpy as np  # noqa: PLC0415
            from PIL import Image  # noqa: PLC0415

            gray = np.array(Image.open(io.BytesIO(png)).convert("L"))
            units = ground_raster(gray, pno, scale=72.0 / dpi)

            report = PageReport(page=pno, units=len(units))
            if not units:
                reports.append(report)
                if on_progress:
                    on_progress(pno + 1, total_pages)
                continue

            # No text layer: the units are positions, not words. They have to be
            # read from their own crops.
            tmap = await read_regions(
                client,
                model,
                units,
                png,
                dpi,
                source_lang,
                target_lang,
                extra_rules,
            )
            missing = apply_translations(
                units, tmap, glossary=glossary, target_lang=target_lang
            )

            report.missing = missing
            report.clipped = typeset_page(
                page,
                units,
                font,
                page_png=png,
                dpi=dpi,
                enable_layout_preservation=enable_layout_preservation,
            )
            reports.append(report)

            for u in units:
                src_txt = u.text or u.source_read
                segments.append(
                    {
                        "text": src_txt,
                        "translated_text": u.translated or src_txt,
                        "location": f"page[{pno}]:unit[{u.id}]",
                        "type": "vision_unit",
                    }
                )

            if on_progress:
                on_progress(pno + 1, total_pages)
            logger.info(
                "[vision] page %d: %d units, %d clipped, %d missing",
                pno,
                report.units,
                report.clipped,
                len(report.missing),
            )

        await _flush_path_a_wave(pending_path_a)
        pending_path_a = []

        if file_type in IMAGE_TYPES:
            out_path = os.path.splitext(out_path)[0] + ".png"
            # Render at the source image's own pixel size, not at VISION_DPI.
            # VISION_DPI governs the raster handed *to* the model; using it here
            # returned 2000x1126 for a 1440x2755 source — caught by the verifier's
            # geometry check, which the measure lane had never been run through.
            from PIL import Image, PngImagePlugin  # noqa: PLC0415

            with Image.open(src_path) as _src:
                src_w, src_h = _src.size
            rect = doc[0].rect
            matrix = pymupdf.Matrix(src_w / rect.width, src_h / rect.height)
            doc[0].get_pixmap(matrix=matrix).save(out_path)
            vis_txt = " ".join(
                (s.get("translated_text") or "").strip() for s in segments
            ).strip()
            if vis_txt:
                with Image.open(out_path) as im:
                    pinfo = PngImagePlugin.PngInfo()
                    pinfo.add_itxt("infitrans:text", vis_txt)
                    im.copy().save(out_path, pnginfo=pinfo)
        else:
            meta_segments = list(segments)
            try:
                toc_existing = doc.get_toc()
                meta_existing = dict(doc.metadata or {})
                exact_seg_keys = {
                    " ".join(str(s.get("text") or "").split()).lower()
                    for s in meta_segments
                    if (s.get("translated_text") or "").strip()
                    and " ".join(str(s.get("translated_text") or "").split()).lower()
                    != " ".join(str(s.get("text") or "").split()).lower()
                }
                unmatched_meta_strs: list[str] = []
                seen_meta_strs: set[str] = set()
                cand_meta_list = [
                    str(meta_existing.get("title") or "").strip(),
                    *[
                        entry[1].strip()
                        for entry in (toc_existing or [])
                        if len(entry) >= 2 and isinstance(entry[1], str)
                    ],
                ]
                for cm in cand_meta_list:
                    cm_norm = " ".join(cm.split())
                    if (
                        not cm_norm
                        or cm_norm.lower() in seen_meta_strs
                        or not any(ch.isalpha() for ch in cm_norm)
                    ):
                        continue
                    seen_meta_strs.add(cm_norm.lower())
                    if cm_norm.lower() not in exact_seg_keys:
                        unmatched_meta_strs.append(cm)

                if unmatched_meta_strs:
                    toc_units = [
                        Unit(id=idx_m, text=txt_m, bbox=[0.0, 0.0, 200.0, 12.0], size=11.0)
                        for idx_m, txt_m in enumerate(unmatched_meta_strs)
                    ]
                    toc_batches = _chunk_units_for_vision(
                        toc_units, max_units=36, max_chars=2600
                    )

                    async def _run_toc_batch(t_batch: list[Unit]) -> dict[int, str]:
                        async with sem:
                            return await read_units(
                                client,
                                model,
                                t_batch,
                                None,
                                source_lang,
                                target_lang,
                                extra_rules,
                                max_units=36,
                                max_chars=2600,
                            )

                    toc_res_list = await asyncio.gather(
                        *(_run_toc_batch(tb) for tb in toc_batches)
                    )
                    toc_tmap: dict[int, str] = {}
                    for tr_d in toc_res_list:
                        toc_tmap.update(tr_d)
                    apply_translations(
                        toc_units,
                        toc_tmap,
                        glossary=glossary,
                        target_lang=target_lang,
                    )
                    for tu in toc_units:
                        if tu.translated and tu.translated.strip() != tu.text.strip():
                            meta_segments.append(
                                {
                                    "text": tu.text,
                                    "translated_text": tu.translated,
                                    "location": f"toc:unit[{tu.id}]",
                                    "type": "pdf_toc",
                                }
                            )
            except Exception as toc_exc:  # pragma: no cover
                logger.debug("PDF TOC/metadata batch translation skipped: %s", toc_exc)

            clean_pdf_metadata_and_toc(doc, meta_segments, source_lang, out_path=out_path)
            if pdf_page_seams:
                import base64 as _b64  # noqa: PLC0415

                seam_doc_payload = {"dpi": int(dpi), "pages": pdf_page_seams}
                b64_seams = _b64.urlsafe_b64encode(
                    json.dumps(seam_doc_payload, separators=(",", ":")).encode("utf-8")
                ).decode("ascii")
                try:
                    doc.xref_set_key(doc.pdf_catalog(), "InfiTransSeams", f"({b64_seams})")
                except Exception as exc:  # pragma: no cover
                    logger.debug(f"Could not embed PDF seam metadata: {exc}")
            # Subset the embedded font before saving. insert_font() embeds the whole
            # file, and a CJK-capable face is enormous: a 107 KB source PDF came out
            # at 22.4 MB, 215x larger, because Arial Unicode is 22.2 MB on disk.
            # Subsetting plus a garbage pass brings the same document to 92 KB.
            try:
                prev_disp = None
                if hasattr(pymupdf, "TOOLS") and hasattr(
                    pymupdf.TOOLS, "mupdf_display_errors"
                ):
                    prev_disp = pymupdf.TOOLS.mupdf_display_errors()
                    pymupdf.TOOLS.mupdf_display_errors(False)
                try:
                    doc.subset_fonts()
                finally:
                    if prev_disp is not None:
                        pymupdf.TOOLS.mupdf_display_errors(prev_disp)
            except Exception as exc:  # pragma: no cover - depends on PyMuPDF build
                logger.warning(f"Font subsetting unavailable ({exc}); output will be large")
            doc.save(out_path, garbage=4, deflate=True)

    finally:
        doc.close()

    return out_path, segments, reports
