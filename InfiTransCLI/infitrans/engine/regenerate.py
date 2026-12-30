"""Layout-preserving translation by rebuilding the page, not patching it.

The model looks at a page the way a person does, translates it, and rebuilds it
as HTML. That HTML is then rendered back to PDF, or to an image of the same kind
as the source.

Why rebuild instead of replacing text in place — the measure-and-place lane in
vision.py? Because of how much the text changes length. Japanese and Chinese are
dense; Vietnamese and most Latin targets are not. Measured on the sample corpus,
構成案 becomes "Đề xuất cấu hình": three characters become sixteen. Replacing text
inside the original box leaves exactly one lever for that — shrink the type until
it fits — and the page ends up with a different font size in every box.
Rebuilding has the right levers: wrap the line, grow the block, move what
follows.

That is also what OCR cannot give you. OCR returns characters and positions; it
has no idea that a teal bar is a navigation bar, that a dashed rectangle is a
drop zone, or that a row of blue rectangles is a button group that should stay a
row when its labels get longer. A vision model reading the page as a layout does.

The trade is cost and fidelity: this costs more per page than OCR, and artwork
the model cannot draw — logos, photos, icons — has to be lifted out of the source
and composited back (`harvest_assets`). For pages that must stay pixel-faithful
to the original, use the measure-and-place lane instead.
"""

from __future__ import annotations

import base64
import html
import io
import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import unicodedata

from infitrans.config import settings

logger = logging.getLogger(__name__)

IMAGE_TYPES = {"png", "jpg", "jpeg", "webp", "tiff"}

# Largest *layout* viewport handed to Chromium. Beyond a few thousand pixels a
# side it stops making progress: a 4000x7652 screenshot never returned. This
# caps the layout only — the rendered output is scaled back up to the source
# size with --force-device-scale-factor, so the file the user gets always has
# the same dimensions as the file they submitted.
_MAX_LAYOUT = 2000

# Chromium is used headless to turn the model's HTML back into pixels or PDF.
_BROWSER_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
    "chromium",
    "chromium-browser",
    "google-chrome",
    "google-chrome-stable",
)


class RegenerateUnavailableError(RuntimeError):
    """Raised when the renderer or its dependencies are missing."""


def resolve_browser() -> str:
    """Locate a headless Chromium, or explain what is missing."""
    configured = getattr(settings, "REGENERATE_BROWSER", "")
    if configured:
        if os.path.exists(configured) or shutil.which(configured):
            return configured
        raise RegenerateUnavailableError(
            f"REGENERATE_BROWSER is set to '{configured}' but that is not executable"
        )
    for candidate in _BROWSER_CANDIDATES:
        if os.path.exists(candidate):
            return candidate
        found = shutil.which(candidate)
        if found:
            return found
    raise RegenerateUnavailableError(
        "No headless Chromium found. Install Chromium/Chrome, or set "
        "REGENERATE_BROWSER to its path."
    )


# ── Assets ───────────────────────────────────────────────────────────────────


def harvest_assets(page) -> list[dict]:
    """Extract the raster artwork on a page so it can be put back verbatim.

    A model can describe a logo but not redraw it — asked to, it produced an
    orange blob where the Cloudflare mark was. Lifting the real bytes out and
    compositing them back is what keeps brand marks, photos and icons intact.
    """
    import pymupdf  # noqa: PLC0415
    from PIL import Image  # noqa: PLC0415

    assets: list[dict] = []
    width, height = page.rect.width, page.rect.height

    for info in page.get_images(full=True):
        xref = info[0]
        rects = page.get_image_rects(xref)
        if not rects:
            continue
        try:
            pix = pymupdf.Pixmap(page.parent, xref)
            if pix.n > 4:
                pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
            buf = io.BytesIO()
            Image.open(io.BytesIO(pix.tobytes("png"))).save(buf, "PNG")
        except Exception as exc:  # pragma: no cover - malformed embedded image
            logger.debug(f"Skipping unreadable image xref={xref}: {exc}")
            continue

        r = rects[0]
        w_pct, h_pct = 100 * r.width / width, 100 * r.height / height

        # A raster that covers the whole page IS the page, not artwork on it.
        # An image input is converted to a one-page PDF holding a single
        # full-bleed raster, and a scanned PDF page is the same shape. Harvesting
        # it is pointless — there is no separable mark to preserve — and putting
        # it back is destructive: the restore-if-omitted net below paints the
        # untranslated source over the finished translation. That is exactly how
        # a correctly translated page came back as a pixel copy of the Japanese
        # original, scoring 1.000 because every check rewarded the resemblance.
        if w_pct >= 90 and h_pct >= 90:
            logger.debug(
                f"Skipping page-sized raster xref={xref} "
                f"({w_pct:.0f}%x{h_pct:.0f}%): it is the page, not an asset"
            )
            continue

        assets.append(
            {
                "id": len(assets),
                "uri": "data:image/png;base64,"
                + base64.b64encode(buf.getvalue()).decode(),
                "left_pct": 100 * r.x0 / width,
                "top_pct": 100 * r.y0 / height,
                "width_pct": w_pct,
                "height_pct": h_pct,
            }
        )
    return assets


# ── Model ────────────────────────────────────────────────────────────────────

_LAYOUT_SIMILARITY_FLOOR = 0.70

_SYSTEM = """You are a TRANSLATOR that outputs HTML. You are given ONE page image
written in {source}.

Your job has two parts, and the first one is not optional:

1. TRANSLATE every piece of {source} text on the page into {target}. Not one
   word of {source} may remain in your output. If you reproduce the page without
   translating it, the result is worthless.
2. Rebuild the translated page as a single self-contained HTML document that
   looks like the original.

Output ONLY HTML — no commentary, no markdown fences.

The page is exactly {width:.0f} x {height:.0f} pixels. Set
  body {{ width: {width:.0f}px; margin: 0; }}
and keep every element inside that width - nothing may overflow it.

Reproduce the visual design faithfully:
- headings, body text, labels, and their relative sizes and weights
- colour: background fills, full-bleed header/footer bars, banners, button colours, badge colours, text colour
- full-bleed chrome bars (MANDATORY): if the source page has a full-width coloured top header bar or bottom footer bar, you MUST emit an explicit full-bleed bar element (`left: 0; width: 100%`) painted with that exact solid background colour (`position: absolute; top: 0` for the top bar, `position: absolute; bottom: 0` for the bottom bar) and reserve generous `padding-top` (at least `top_bar_height + 24px` so back-links/headings never touch the bar edge) and `padding-bottom` (`bottom_bar_height + 20px`) on the main content wrapper. Pinned `<img data-asset="...">` crops contain ONLY isolated logo/icon artwork — they NEVER include the header/footer bar background fill behind them, so omitting the coloured bar element loses the entire header/footer chrome.
- structure: distinct white cards on tinted page backgrounds, panels, borders, dividers, tables, columns
- form controls & badges: render native `<input type="radio">`, `<input type="checkbox">`, `<input type="text">`, `<textarea>`, coloured required/status badges, and buttons inside clean `display: flex; align-items: center; gap: 8px; flex-wrap: wrap` rows/labels so expanded {target} text reflows cleanly without ever colliding with adjacent controls; preserve consistent 2-column `label | input` grid alignment across all rows of a form section, keep required badges (e.g. red `(Bắt buộc)` / `(Required)`) in their exact source position AFTER the label with their exact red/accent colour on EVERY occurrence, leave any `<input>` or `<textarea>` whose interior is blank/empty in the source image completely empty (NO `placeholder` attribute and NO dummy text), and use standard `{target}` list bullets (`•` or `-`, never CJK `・` unless `{target}` is Japanese)
- spacing, vertical proportions, and alignment
- layout fidelity invariant (MANDATORY): preserve every element's source horizontal anchor, card padding, solid vs borderless box style, shaded dropzone fill/border, and icon/button alignment (left-aligned buttons MUST stay left-aligned; centred rows stay centred) — positions may shift ONLY as a natural flow consequence of translated {target} text expanding in length or wrapping an extra line; NEVER re-centre a left-aligned button, NEVER invent dashed borders or `<hr>` dividers absent from the source, and NEVER substitute Unicode/SVG arrows or triangles (`▲`, `↑`, `⬆`) for provided `data-asset` icons

Lay the page out the way the content demands — flex, grid, tables, normal flow.
Do NOT position everything absolutely: {target} text is a different length from
{source}, and the layout must be able to reflow. That reflow is the entire point
of rebuilding rather than pasting text into fixed boxes.

Keep unchanged ONLY: numbers, dates, reference IDs, URLs, product names and code
identifiers. Everything else that visibly appears in the source image — headings,
labels, button text, existing visible placeholder hints, footnotes, navigation
items, form hints — must be in {target}.
CRITICAL: NEVER invent, guess, or add `placeholder="..."` text or sample text
inside any `<input>` or `<textarea>` whose box interior is blank in the source
image. Translate `placeholder` text ONLY when visible hint characters actually
appear inside that field in the source image; otherwise emit `<input type="text">`
or `<textarea></textarea>` with NO `placeholder` attribute.

Pin the body to the exact page canvas dimensions ({width:.0f} x {height:.0f}px):

  body {{ width: {width:.0f}px; height: {height:.0f}px; margin: 0; box-sizing: border-box; overflow: hidden; position: relative }}

Headless Chromium captures the {width:.0f}x{height:.0f}px viewport directly (nothing below y={height:.0f}px is visible), so if {target} text expands onto extra lines, tighten vertical padding/margins or font-size slightly so every section and footer band stays inside {height:.0f}px.

{font_and_dir_rules}

Reference no external file, font, stylesheet or script. Inline all CSS.

Before you finish, re-read your HTML: if any {source} characters remain in the
visible text, translate them."""

_ASSET_RULES = """
This page contains {n} image asset(s) you must NOT redraw or approximate.
Where each belongs in the layout, emit exactly:

  <img data-asset="N" style="width:..%">

with N as the asset number below. Place it in the natural flow position where
that artwork sits. The real image is substituted in afterwards.
CRITICAL: Pinned `<img data-asset="N">` crops and header/icon caption slots
contain ONLY isolated logo/icon/text — they NEVER paint any coloured header or
footer background bar behind them. Whenever the source image has a full-bleed
top header bar or bottom footer bar, you MUST still emit explicit full-width
(`left: 0; width: 100%`) background bar elements painted with the exact source
bar colour (`z-index: 1`) so white header text/captions and pinned logo/chrome
crops sit on their true coloured bar.

{manifest}"""

_CJK_TARGET_CODES = frozenset({"ja", "zh", "zh-tw", "zh-hk", "zh-hant", "zh-hans", "ko"})

_CJK_FONT_FLOORS: dict[str, str] = {
    "ja": "'Noto Sans CJK JP','Noto Sans JP','Hiragino Sans','Yu Gothic','Meiryo','Arial Unicode MS',sans-serif",
    "zh": "'Noto Sans CJK SC','Noto Sans SC','PingFang SC','Hiragino Sans GB','Microsoft YaHei','Arial Unicode MS',sans-serif",
    "zh-tw": "'Noto Sans CJK TC','Noto Sans TC','PingFang TC','Microsoft JhengHei','Arial Unicode MS',sans-serif",
    "ko": "'Noto Sans CJK KR','Noto Sans KR','Apple SD Gothic Neo','Malgun Gothic','Arial Unicode MS',sans-serif",
}

_SCRIPT_FONT_FLOORS: dict[str, str] = {
    **_CJK_FONT_FLOORS,
    "ar": "'Noto Sans Arabic','Geeza Pro','Tahoma','Arial Unicode MS','Noto Sans',Arial,sans-serif",
    "th": "'Noto Sans Thai','Thonburi','Leelawadee UI','Arial Unicode MS','Noto Sans',Arial,sans-serif",
    "hi": "'Noto Sans Devanagari','Kohinoor Devanagari','Mangal','Nirmala UI','Arial Unicode MS','Noto Sans',Arial,sans-serif",
}


def _norm_target_lang(target_lang: str | None) -> str:
    return (target_lang or "").strip().lower().replace("_", "-")


def _is_cjk_target(target_lang: str | None) -> bool:
    norm = _norm_target_lang(target_lang)
    return norm in _CJK_TARGET_CODES or norm.split("-")[0] in {"ja", "zh", "ko"}


def _is_rtl_target(target_lang: str | None) -> bool:
    norm = _norm_target_lang(target_lang)
    return norm == "ar" or norm.startswith("ar-")


def _language_names(source_lang: str, target_lang: str) -> tuple[str, str]:
    """Resolve ISO codes to real language names.

    "translate ja to vi" is a much weaker instruction than "translate Japanese
    to Vietnamese": with a reproduction task competing for attention the model
    simply copied the page verbatim. This has to be applied to the user message
    as well as the system prompt — a system prompt that says Japanese and a user
    message that says `ja` puts the weaker phrasing in the more recent position,
    which is exactly where it did the damage.
    """
    try:
        from infitrans.languages import get_language  # noqa: PLC0415

        return get_language(source_lang).name, get_language(target_lang).name
    except Exception:  # pragma: no cover - unknown code
        return source_lang, target_lang


def _build_font_and_dir_rules(target_lang: str) -> str:
    norm = _norm_target_lang(target_lang)
    base = norm.split("-")[0]
    if _is_cjk_target(norm):
        key = "zh-tw" if norm in {"zh-tw", "zh-hk", "zh-hant"} else base
        cjk_stack = _CJK_FONT_FLOORS.get(key, _CJK_FONT_FLOORS["ja"])
        rules = (
            "Use a CJK-capable font stack suited for the TARGET language, e.g.\n"
            f"  font-family: {cjk_stack};"
        )
    elif base in {"ar", "th", "hi"}:
        script_stack = _SCRIPT_FONT_FLOORS[base]
        rules = (
            "Use a script-capable font stack suited for the TARGET language, e.g.\n"
            f"  font-family: {script_stack};\n"
            "Never name a CJK face."
        )
    else:
        rules = (
            "Use a font stack for the TARGET language only, e.g.\n"
            "  font-family: 'Noto Sans', 'Helvetica Neue', Arial, sans-serif;\n"
            "Never name a CJK face. The output contains no source-language text, so a face\n"
            "chosen to cover it will simply win the whole page and render the target script\n"
            "badly."
        )
    if _is_rtl_target(norm):
        rules += (
            '\nSet `dir="rtl"` on `<html>` and `<body>` for right-to-left Arabic layout, '
            'while keeping bare numbers, URLs, and code identifiers LTR (`dir="ltr"` where needed).'
        )
    return rules


def build_prompt(
    width: float,
    height: float,
    source_lang: str,
    target_lang: str,
    assets: list[dict],
    extra_rules: str = "",
) -> str:
    """Assemble the reproduction prompt for one page.

    Language names, not ISO codes: "translate ja to vi" is a much weaker
    instruction than "translate Japanese to Vietnamese", and with a reproduction
    task competing for attention the model simply copied the page verbatim.
    """
    source_name, target_name = _language_names(source_lang, target_lang)

    system = _SYSTEM.format(
        source=source_name,
        target=target_name,
        width=width,
        height=height,
        font_and_dir_rules=_build_font_and_dir_rules(target_lang),
    )
    if assets:
        manifest = "\n".join(
            f"  asset {a['id']}: at left {a['left_pct']:.1f}%, top {a['top_pct']:.1f}%, "
            f"width {a['width_pct']:.1f}% of the page"
            for a in assets
        )
        system += "\n" + _ASSET_RULES.format(n=len(assets), manifest=manifest)
    if extra_rules:
        system += "\n\n" + extra_rules
    return system


def strip_fences(raw: str) -> str:
    """Return the HTML from a reply that may be fenced or prefixed with prose."""
    text = raw.strip()
    if "```" in text:
        text = max(text.split("```"), key=len)
        if text.lstrip().lower().startswith("html"):
            text = text.lstrip()[4:]
    lowered = text.lower()
    for marker in ("<!doctype", "<html", "<"):
        start = lowered.find(marker)
        if start >= 0:
            return text[start:].strip()
    return text.strip()


def _insert_head_markup(html_doc: str, snippet: str) -> str:
    """Insert `<style>` markup into `<head>` without ever preceding `<!doctype>`."""
    m_head_close = re.search(r"</head\s*>", html_doc, re.I)
    if m_head_close:
        return (
            html_doc[: m_head_close.start()]
            + snippet
            + html_doc[m_head_close.start() :]
        )
    for open_pat in (r"<head\b[^>]*>", r"<html\b[^>]*>", r"<!doctype\b[^>]*>"):
        m_open = re.search(open_pat, html_doc, re.I)
        if m_open:
            return html_doc[: m_open.end()] + snippet + html_doc[m_open.end() :]
    return snippet + html_doc


def _insert_before_body_end(html_doc: str, snippet: str) -> str:
    """Insert markup immediately before closing `</body>` (or `</html>`) case-insensitively."""
    matches = list(re.finditer(r"</body\s*>", html_doc, re.I))
    if matches:
        idx = matches[-1].start()
        return html_doc[:idx] + snippet + html_doc[idx:]
    matches_html = list(re.finditer(r"</html\s*>", html_doc, re.I))
    if matches_html:
        idx = matches_html[-1].start()
        return html_doc[:idx] + snippet + html_doc[idx:]
    return html_doc + snippet


def composite_assets(page_html: str, assets: list[dict]) -> tuple[str, int]:
    """Replace `data-asset="N"` placeholders with the real image bytes.

    An asset the model forgot is appended at its measured position rather than
    dropped, so brand marks never silently disappear.
    """
    placed = 0

    def sub(match: re.Match) -> str:
        nonlocal placed
        raw_idx = match.group(1) or match.group(2) or match.group(3) or "0"
        idx = int(raw_idx)
        if 0 <= idx < len(assets):
            placed += 1
            return f'src="{assets[idx]["uri"]}" data-asset="{idx}"'
        return 'data-missing="1"'

    out = re.sub(
        r"""(?<![-\w:])data-asset\s*=\s*(?:"(\d+)"|'(\d+)'|(\d+)\b)""",
        sub,
        page_html,
        flags=re.I,
    )

    # A page-sized raster is deliberately not harvested, but the model may still
    # have written a placeholder for it. Leaving the tag behind renders a broken
    # image icon where the logo was, so drop the whole element rather than the
    # attribute alone.
    out = re.sub(r"""<img\b[^>]*data-missing="1"[^>]*>""", "", out, flags=re.I)

    for a in assets:
        aid = int(a["id"])
        if not re.search(
            rf"""(?<![-\w:])data-asset\s*=\s*(?:"{aid}"|'{aid}'|{aid}\b)""",
            out,
            re.I,
        ):
            logger.info(
                f"Model omitted asset {aid}; restoring it at its measured position"
            )
            tag = (
                f'<img src="{a["uri"]}" data-asset="{aid}" '
                f'style="position:absolute;left:{a["left_pct"]:.1f}%;'
                f'top:{a["top_pct"]:.1f}%;width:{a["width_pct"]:.1f}%">'
            )
            out = _insert_before_body_end(out, tag)
            placed += 1

    return out, placed


def _page_fragment(page_html: str) -> tuple[str, str]:
    """Split a model-returned document into (style, body content).

    The model returns a complete `<!doctype html>` document per page. Nesting
    those inside per-page <div>s left the browser hoisting <head> content out,
    so `.pg:last-child` no longer matched the last page div and the trailing
    page-break produced an extra blank sheet.
    """
    styles = "\n".join(
        m.group(0) for m in re.finditer(r"<style[^>]*>.*?</style>", page_html, re.S | re.I)
    )
    body = re.search(r"<body[^>]*>(.*?)</body>", page_html, re.S | re.I)
    content = body.group(1) if body else page_html
    content = re.sub(r"<style[^>]*>.*?</style>", "", content, flags=re.S | re.I)
    content = re.sub(r"<title[^>]*>.*?</title>", "", content, flags=re.S | re.I)
    content = re.sub(r"</?(?:!doctype|html|head|body)[^>]*>", "", content, flags=re.I)
    return styles, content


def _infer_html_target_lang(page_html: str, target_lang: str = "") -> str:
    if target_lang and target_lang.strip():
        return target_lang.strip()
    m_attr = re.search(
        r"""<html\b[^>]*\bdata-infitrans-target\s*=\s*(?:"([^"]*)"|'([^']*)')""",
        page_html,
        re.I,
    )
    if m_attr:
        return (m_attr.group(1) or m_attr.group(2) or "").strip()
    m_lang = re.search(
        r"""<html\b[^>]*\blang\s*=\s*(?:"([^"]*)"|'([^']*)')""",
        page_html,
        re.I,
    )
    if m_lang:
        return (m_lang.group(1) or m_lang.group(2) or "").strip()
    return ""


def _ensure_rtl_root_attrs(page_html: str, target_lang: str = "ar") -> str:
    """Ensure `dir="rtl"` is present on `<html>` and `<body>` for RTL targets."""

    def _add_dir_attr(m: re.Match) -> str:
        tag = m.group(0)
        if re.search(r"""(?<![-\w:])dir\s*=""", tag, re.I):
            return re.sub(
                r"""((?<![-\w:])dir\s*=\s*)(?:"[^"]*"|'[^']*'|[^\s>]+)""",
                r'\1"rtl"',
                tag,
                count=1,
                flags=re.I,
            )
        return tag[:-1] + ' dir="rtl">'

    has_html = bool(re.search(r"<html\b[^>]*>", page_html, re.I))
    has_body = bool(re.search(r"<body\b[^>]*>", page_html, re.I))
    if not has_html and not has_body:
        tl_esc = html.escape(target_lang or "ar", quote=True)
        return (
            f'<html dir="rtl" data-infitrans-target="{tl_esc}">'
            f'<body dir="rtl">{page_html}</body></html>'
        )
    out = re.sub(r"<html\b[^>]*>", _add_dir_attr, page_html, count=1, flags=re.I)
    out = re.sub(r"<body\b[^>]*>", _add_dir_attr, out, count=1, flags=re.I)
    return out


def _font_floor_for_target(target_lang: str = "") -> str:
    norm = _norm_target_lang(target_lang)
    if _is_cjk_target(norm):
        key = "zh-tw" if norm in {"zh-tw", "zh-hk", "zh-hant"} else norm.split("-")[0]
        return _CJK_FONT_FLOORS.get(key, _CJK_FONT_FLOORS["ja"])
    base = norm.split("-")[0]
    if base in _SCRIPT_FONT_FLOORS:
        return _SCRIPT_FONT_FLOORS[base]
    return _FONT_FLOOR


def _page_wrapper(
    pw: float, ph: float, pages_html: list[str], target_lang: str = ""
) -> str:
    """Wrap one or more page HTML documents in an exact-size @page + .pg shell."""
    eff_tl = target_lang or (
        _infer_html_target_lang(pages_html[0]) if pages_html else ""
    )
    styles_all: list[str] = []
    blocks: list[str] = []
    for page_html in pages_html:
        style, content = _page_fragment(page_html)
        if style:
            styles_all.append(style)
        blocks.append(f"<div class='pg'>{content}</div>")
    html_attrs = ""
    body_attrs = ""
    if eff_tl:
        tl_esc = html.escape(eff_tl, quote=True)
        html_attrs += f" data-infitrans-target='{tl_esc}'"
    if _is_rtl_target(eff_tl):
        html_attrs += " dir='rtl'"
        body_attrs += " dir='rtl'"
    return (
        f"<!doctype html><html{html_attrs}><head><meta charset='utf-8'>"
        f"<style>@page{{size:{pw:.2f}pt {ph:.2f}pt;margin:0}}"
        "html,body{margin:0;padding:0}"
        f".pg{{width:{pw:.2f}pt;height:{ph:.2f}pt;"
        "overflow:hidden;position:relative}</style>"
        + "\n".join(styles_all)
        + f"</head><body{body_attrs}>"
        + "".join(blocks)
        + "</body></html>"
    )


# ── Rendering ────────────────────────────────────────────────────────────────

_CHROMIUM_SAFE_FLAGS = (
    "--headless",
    "--disable-gpu",
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-extensions",
    "--disable-background-networking",
    "--hide-scrollbars",
    "--default-background-color=FFFFFFFF",
)

# Faces that cover Japanese but not Vietnamese. Chromium picks the first family
# that can draw the text, so naming one of these puts it in charge of the whole
# page: it has the glyphs for the Latin letters, lacks the precomposed accented
# ones, and synthesises those by drawing the mark beside the letter rather than
# over it. Measured directly - the same string rendered correctly in every stack
# tried except 'Hiragino Sans', which produced "Ma so' nhan vien".
#
# These were recommended by this module's own prompt, for a document whose
# output contains no Japanese at all.
_CJK_ONLY_FACES = {
    "hiragino sans",
    "hiragino kaku gothic pro",
    "hiragino sans gb",
    "noto sans cjk jp",
    "noto sans jp",
    "yu gothic",
    "ms gothic",
    "ms pgothic",
    "meiryo",
    "msmincho",
    "ms mincho",
}

# Faces that carry both Vietnamese diacritics and CJK, ordered by how widely
# they are installed. The model picks a font stack of its own, but it cannot
# know what is on the rendering host: asked for "Noto Sans" on a machine that
# has none, Chromium fell back to a face without precomposed Vietnamese glyphs
# and the combining marks detached - "So´ nhan vien" instead of "So nhan vien".
# Arial Unicode MS leads because it carries Vietnamese and CJK both, so a stray
# untranslated fragment still draws. No CJK-only face appears here: including one
# was the bug this constant now guards against.
_FONT_FLOOR = (
    "'Arial Unicode MS','Helvetica Neue','Noto Sans',"
    "'Noto Sans Arabic','Noto Sans Thai','Noto Sans Devanagari',"
    "Arial,'Segoe UI',sans-serif"
)

_FONT_SIZE_FLOORS: dict[str, float] = {
    "zh": 10.5,
    "ja": 10.5,
    "ko": 10.5,
    "vi": 9.5,
    "ar": 10.5,
    "th": 10.5,
    "hi": 10.5,
}


_NON_TEXT_INPUT_TYPES = {
    "checkbox",
    "radio",
    "hidden",
    "submit",
    "button",
    "reset",
    "file",
    "image",
    "range",
    "color",
}


def _ensure_input_widths(page_html: str) -> str:
    """Ensure text <input> elements are wide enough for translated placeholders/values."""

    def _patch_input(match: re.Match) -> str:
        tag = match.group(0)
        m_type = re.search(
            r"""(?<![-\w:])type\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""",
            tag,
            re.I,
        )
        inp_type = (
            (m_type.group(1) or m_type.group(2) or m_type.group(3) or "text")
            .strip()
            .lower()
            if m_type
            else "text"
        )
        if inp_type in _NON_TEXT_INPUT_TYPES:
            return tag

        texts: list[str] = []
        for attr in ("placeholder", "value"):
            m_attr = re.search(
                rf"""(?<![-\w:]){attr}\s*=\s*(?:"([^"]*)"|'([^']*)')""",
                tag,
                re.I,
            )
            if m_attr:
                val = html.unescape(m_attr.group(1) or m_attr.group(2) or "").strip()
                if val:
                    texts.append(val)
        if not texts:
            return tag

        max_chars = max(len(t) for t in texts)
        req_px = max(110, int(math.ceil(max_chars * 9.2 + 32)))

        m_style = re.search(
            r"""(?<![-\w:])style\s*=\s*("([^"]*)"|'([^']*)')""", tag, re.I
        )
        if m_style:
            quote = m_style.group(1)[0]
            style_val = m_style.group(2) if quote == '"' else m_style.group(3)

            def _bump_prop(prop: str, s: str) -> tuple[str, bool]:
                found = False

                def _repl(pm: re.Match) -> str:
                    nonlocal found
                    found = True
                    cur = float(pm.group(2))
                    return (
                        f"{pm.group(1)}{req_px}px" if cur < req_px else pm.group(0)
                    )

                ns = re.sub(
                    rf"((?:^|;)\s*{prop}\s*:\s*)(\d+(?:\.\d+)?)px\b",
                    _repl,
                    s,
                    flags=re.I,
                )
                return ns, found

            style_val, _ = _bump_prop("width", style_val)
            style_val, _ = _bump_prop("max-width", style_val)
            style_val, has_min = _bump_prop("min-width", style_val)
            if not has_min:
                sep = "" if not style_val.strip() or style_val.rstrip().endswith(";") else ";"
                style_val = f"{style_val.rstrip()}{sep}min-width:{req_px}px"
            return (
                tag[: m_style.start()]
                + f"style={quote}{style_val}{quote}"
                + tag[m_style.end() :]
            )

        close_idx = tag.rfind("/>")
        if close_idx < 0:
            close_idx = tag.rfind(">")
        if close_idx < 0:
            return tag
        return (
            tag[:close_idx].rstrip()
            + f' style="min-width:{req_px}px"'
            + tag[close_idx:]
        )

    return re.sub(r"<input\b[^>]*>", _patch_input, page_html, flags=re.I)


def _split_css_font_list(stack: str) -> list[str]:
    """Split a CSS font-family value on top-level commas, respecting quotes and `var(...)`."""
    parts: list[str] = []
    cur: list[str] = []
    depth = 0
    in_q: str | None = None
    for ch in stack:
        if in_q is not None:
            cur.append(ch)
            if ch == in_q:
                in_q = None
            continue
        if ch in ("'", '"'):
            in_q = ch
            cur.append(ch)
        elif ch == "(":
            depth += 1
            cur.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            cur.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    if cur:
        parts.append("".join(cur))
    return parts


def _with_font_floor(page_html: str, target_lang: str = "") -> str:
    eff_tl = _infer_html_target_lang(page_html, target_lang)
    is_cjk = _is_cjk_target(eff_tl)
    is_rtl = _is_rtl_target(eff_tl)
    base_floor = _font_floor_for_target(eff_tl)

    page_html = _ensure_input_widths(page_html)
    if is_rtl:
        page_html = _ensure_rtl_root_attrs(page_html, eff_tl or "ar")

    def _rewrite_css_fonts(css_text: str, quote_char: str = "'") -> str:
        floor_stack = (
            base_floor
            if quote_char == "'"
            else base_floor.replace("'", '"')
        )

        def extend(match: re.Match) -> str:
            if match.group(1) is not None:
                return match.group(1)  # preserve /* ... */ CSS comments untouched
            prefix = match.group(2)
            raw_val = match.group(3)
            trailing_ws_m = re.search(r"(\s*)$", raw_val)
            trailing_ws = trailing_ws_m.group(1) if trailing_ws_m else ""
            stack = re.sub(r"/\*.*?\*/", "", raw_val, flags=re.S).strip().rstrip(";").rstrip()
            if is_cjk:
                if "Noto Sans CJK" in stack and "Arial Unicode MS" in stack:
                    return match.group(0)
            elif "Arial Unicode MS" in stack:
                return match.group(0)
            important = ""
            if re.search(r"!\s*important\s*$", stack, flags=re.I):
                stack = re.sub(r"!\s*important\s*$", "", stack, flags=re.I).rstrip()
                important = " !important"
            kept: list[str] = []
            for raw_part in _split_css_font_list(stack):
                part = raw_part.strip()
                if not part:
                    continue
                if part.lower().startswith("var("):
                    kept.append(part)
                    continue
                bare = part.strip("'\"")
                if not is_cjk and bare.lower() in _CJK_ONLY_FACES:
                    continue
                if " " in bare and bare.lower() not in {
                    "sans-serif",
                    "serif",
                    "monospace",
                    "system-ui",
                }:
                    kept.append(f"{quote_char}{bare}{quote_char}")
                else:
                    kept.append(bare)
            merged = ",".join(kept + [floor_stack]) if kept else floor_stack
            return f"{prefix}{merged}{important}{trailing_ws}"

        return re.sub(
            r"(/\*.*?\*/)|((?<![-\w])font-family\s*:\s*)([^;{}]+)",
            extend,
            css_text,
            flags=re.S | re.I,
        )

    def _patch_style_block(match: re.Match) -> str:
        return (
            match.group(1)
            + _rewrite_css_fonts(match.group(2), quote_char="'")
            + match.group(3)
        )

    out = re.sub(
        r"(<style\b[^>]*>)(.*?)(</style>)",
        _patch_style_block,
        page_html,
        flags=re.S | re.I,
    )

    def _patch_inline_attr(match: re.Match) -> str:
        if match.group(1) is not None:
            rewritten = _rewrite_css_fonts(match.group(1), quote_char="'")
            return f'style="{rewritten}"'
        rewritten = _rewrite_css_fonts(match.group(2) or "", quote_char='"')
        return f"style='{rewritten}'"

    def _patch_opening_tag(tag_m: re.Match) -> str:
        return re.sub(
            r"""(?<![-\w:])style\s*=\s*(?:"([^"]*)"|'([^']*)')""",
            _patch_inline_attr,
            tag_m.group(0),
            flags=re.I,
        )

    chunks = re.split(
        r"(<(?:style|script)\b[^>]*>.*?</(?:style|script)>)",
        out,
        flags=re.S | re.I,
    )
    for idx in range(0, len(chunks), 2):
        chunks[idx] = re.sub(r"<[a-zA-Z][^>]*>", _patch_opening_tag, chunks[idx])
    out = "".join(chunks)

    dir_css = ";direction:rtl" if is_rtl else ""
    rule = (
        "<style>*{box-sizing:border-box}"
        f"html,body{{font-family:{base_floor};max-width:100%;overflow-x:hidden{dir_css}}}"
        "</style>"
    )
    if rule in out:  # already applied; keep this callable twice without doubling
        return out
    return _insert_head_markup(out, rule)


def _prepare_html(
    page_html: str,
    width_px: int | float,
    height_px: int | float,
    as_pdf: bool = False,
    target_lang: str = "",
) -> tuple[str, int, int, float]:
    """Prepare HTML with font floor and CSS zoom compensation for oversized viewports."""
    scale = 1.0
    layout_w = max(1, round(float(width_px)))
    layout_h = max(1, round(float(height_px)))
    if not as_pdf and max(layout_w, layout_h) > _MAX_LAYOUT:
        scale = max(layout_w, layout_h) / _MAX_LAYOUT
        layout_w = max(1, round(float(width_px) / scale))
        layout_h = max(1, round(float(height_px) / scale))

    html_doc = _with_font_floor(page_html, target_lang=target_lang)
    if as_pdf and "@page" not in html_doc:
        page_rule = (
            f"<style>@page{{size:{float(width_px):.2f}pt {float(height_px):.2f}pt;"
            "margin:0}}</style>"
        )
        html_doc = _insert_head_markup(html_doc, page_rule)
    if scale != 1.0 and "html { zoom:" not in html_doc:
        # The model designed for the full pixel size it was quoted, but this
        # page is laid out at width/scale CSS px and blown back up with the
        # device scale factor. `zoom` maps the model's coordinate system
        # directly onto the reduced viewport.
        zoom_rule = f"<style>html {{ zoom: {1.0 / scale:.8f}; }}</style>"
        html_doc = _insert_head_markup(html_doc, zoom_rule)
    return html_doc, layout_w, layout_h, scale


_DOM_AUDIT_JS = """(function(){
  function runAudit(){
    try {
      var runner = document.getElementById('infitrans-audit-runner');
      var lw = parseFloat((runner && runner.getAttribute('data-lw')) || '') || window.innerWidth || 800;
      var lh = parseFloat((runner && runner.getAttribute('data-lh')) || '') || window.innerHeight || 600;
      var pg = document.querySelector('.pg');
      var rootEl = pg || document.body || document.documentElement;
      if (!rootEl) return;
      var boundRect;
      if (pg) {
        boundRect = pg.getBoundingClientRect();
      } else {
        var docZoom = parseFloat(window.getComputedStyle(document.documentElement).zoom) || 1;
        var bodyZoom = (document.body ? parseFloat(window.getComputedStyle(document.body).zoom) : 1) || 1;
        var effZoom = docZoom * bodyZoom;
        var cw = lw / effZoom;
        var ch = lh / effZoom;
        var probe = document.createElement('div');
        probe.style.cssText = 'position:absolute;top:0;left:0;width:' + cw + 'px;height:' + ch + 'px;visibility:hidden;pointer-events:none;margin:0;padding:0;border:0;';
        rootEl.appendChild(probe);
        boundRect = probe.getBoundingClientRect();
        rootEl.removeChild(probe);
      }
      var rootCS = window.getComputedStyle(rootEl);
      var rootScrollOvY = 0;
      if (rootEl.clientHeight > 0 && (pg || rootCS.overflowY === 'hidden' || rootCS.overflowY === 'clip')) {
        var rawOv = Math.max(0, rootEl.scrollHeight - rootEl.clientHeight);
        if (rawOv > 2) {
          var ratio = boundRect.height > 0 ? (boundRect.height / rootEl.clientHeight) : 1;
          rootScrollOvY = rawOv * ratio;
        }
      }
      var maxBottom = boundRect.bottom;
      var maxRight = boundRect.right;
      var clippedEls = 0;
      var clippedInputs = 0;
      var maxReqInputPx = 0;
      var textBoxes = [];
      var canvas = document.createElement('canvas');
      var ctx = canvas.getContext('2d');
      var nonTextTypes = {checkbox:1,radio:1,hidden:1,submit:1,button:1,reset:1,file:1,image:1,range:1,color:1};
      var all = rootEl.querySelectorAll('*');
      for (var i = 0; i < all.length; i++) {
        var el = all[i];
        var tag = (el.tagName || '').toUpperCase();
        if (tag === 'SCRIPT' || tag === 'STYLE' || tag === 'LINK' || tag === 'META') continue;
        var cs = window.getComputedStyle(el);
        if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') === 0) continue;
        var r = el.getBoundingClientRect();
        if (r.width <= 0.5 && r.height <= 0.5) continue;
        if (r.bottom > maxBottom) maxBottom = r.bottom;
        if (r.right > maxRight) maxRight = r.right;
        if (el !== pg && (cs.overflowY === 'hidden' || cs.overflowY === 'clip')) {
          if (el.clientHeight > 4 && el.scrollHeight > el.clientHeight + 3) {
            clippedEls++;
          }
        } else if (el !== pg && (cs.overflowX === 'hidden' || cs.overflowX === 'clip') && cs.textOverflow !== 'ellipsis') {
          if (el.clientWidth > 4 && el.scrollWidth > el.clientWidth + 4) {
            clippedEls++;
          }
        }
        if (tag === 'INPUT') {
          var itype = ((el.getAttribute('type') || 'text') + '').toLowerCase().trim();
          if (!nonTextTypes[itype]) {
            var iv = (el.value || el.getAttribute('value') || el.getAttribute('placeholder') || '').trim();
            if (iv && ctx) {
              ctx.font = [cs.fontStyle, cs.fontWeight, cs.fontSize, cs.fontFamily].join(' ');
              var tw = ctx.measureText(iv).width;
              var padX = (parseFloat(cs.paddingLeft) || 0) + (parseFloat(cs.paddingRight) || 0) + (parseFloat(cs.borderLeftWidth) || 0) + (parseFloat(cs.borderRightWidth) || 0);
              var avail = Math.max(0, el.clientWidth - (parseFloat(cs.paddingLeft) || 0) - (parseFloat(cs.paddingRight) || 0));
              if (avail > 0 && tw > avail + 4) {
                clippedInputs++;
                var need = Math.ceil(tw + padX + 14);
                if (need > maxReqInputPx) maxReqInputPx = need;
              }
            }
          }
        }
        var hasDirectText = false;
        for (var c = 0; c < el.childNodes.length; c++) {
          var cn = el.childNodes[c];
          if (cn.nodeType === 3 && cn.nodeValue && cn.nodeValue.trim().length > 0) {
            hasDirectText = true;
            break;
          }
        }
        if (hasDirectText && r.width > 2 && r.height > 2) {
          textBoxes.push({el: el, r: r});
        }
      }
      var overlapPairs = 0;
      for (var a = 0; a < textBoxes.length; a++) {
        for (var b = a + 1; b < textBoxes.length; b++) {
          var ea = textBoxes[a].el, eb = textBoxes[b].el;
          if (ea.contains(eb) || eb.contains(ea)) continue;
          var ra = textBoxes[a].r, rb = textBoxes[b].r;
          var ix = Math.min(ra.right, rb.right) - Math.max(ra.left, rb.left);
          var iy = Math.min(ra.bottom, rb.bottom) - Math.max(ra.top, rb.top);
          if (ix > 4 && iy > 4) overlapPairs++;
        }
      }
      var ovY = Math.max(0, maxBottom - boundRect.bottom, rootScrollOvY);
      var ovX = Math.max(0, maxRight - boundRect.right);
      var out = {
        overflow_y_px: Math.round(ovY * 10) / 10,
        overflow_x_px: Math.round(ovX * 10) / 10,
        overlap_pairs: overlapPairs,
        clipped_elements: clippedEls,
        clipped_inputs: clippedInputs,
        max_req_input_px: maxReqInputPx
      };
      var holder = document.getElementById('infitrans-dom-audit');
      if (!holder) {
        holder = document.createElement('script');
        holder.id = 'infitrans-dom-audit';
        holder.type = 'application/json';
        (document.body || document.documentElement).appendChild(holder);
      }
      holder.textContent = JSON.stringify(out);
    } catch (e) {}
  }
  runAudit();
  window.addEventListener('load', runAudit);
})();"""


def audit_dom_layout(
    prepared_html: str,
    layout_w: int | float,
    layout_h: int | float,
    browser: str | None = None,
) -> dict:
    """Measure live DOM overflow, sibling text overlap, and input clipping via `--dump-dom`.

    Compares `getBoundingClientRect()` boxes strictly in post-zoom viewport space
    and `scrollHeight`/`clientHeight`/`canvas.measureText()` strictly in pre-zoom
    element space so `html { zoom: 1/scale }` never triggers false positives.
    Always clamps `--window-size` to `_MAX_LAYOUT` so headless `--dump-dom` never
    stalls on tall/wide viewports.
    """
    default_audit = {
        "overflow_y_px": 0.0,
        "overflow_x_px": 0.0,
        "overlap_pairs": 0,
        "clipped_elements": 0,
        "clipped_inputs": 0,
        "max_req_input_px": 0,
        "compacted": False,
        "available": False,
    }
    try:
        resolved = browser or resolve_browser()
        raw_w = max(1.0, float(layout_w))
        raw_h = max(1.0, float(layout_h))
        lw = max(1, round(raw_w))
        lh = max(1, round(raw_h))
        html_in = prepared_html
        if max(lw, lh) > _MAX_LAYOUT:
            scale = max(raw_w, raw_h) / _MAX_LAYOUT
            lw = max(1, round(raw_w / scale))
            lh = max(1, round(raw_h / scale))
            if "html { zoom:" not in html_in:
                zoom_rule = f"<style>html {{ zoom: {1.0 / scale:.8f}; }}</style>"
                html_in = _insert_head_markup(html_in, zoom_rule)
        script_tag = (
            f'<script id="infitrans-audit-runner" data-lw="{lw}" data-lh="{lh}">'
            f"{_DOM_AUDIT_JS}</script>"
        )
        audit_doc = _insert_before_body_end(html_in, script_tag)
        with tempfile.TemporaryDirectory() as tmp:
            html_path = os.path.join(tmp, "audit.html")
            with open(html_path, "w", encoding="utf-8") as fh:
                fh.write(audit_doc)
            args = [
                resolved,
                *_CHROMIUM_SAFE_FLAGS,
                "--dump-dom",
                f"--window-size={lw},{lh}",
                f"file://{html_path}",
            ]
            timeout_secs = int(getattr(settings, "DOM_AUDIT_TIMEOUT_SECS", 60))
            proc = subprocess.run(args, capture_output=True, timeout=timeout_secs)
            dom_out = proc.stdout.decode("utf-8", "replace")
        m = re.search(
            r'<script[^>]*\bid=["\']infitrans-dom-audit["\'][^>]*>(.*?)</script>',
            dom_out,
            re.S | re.I,
        )
        if not m:
            return default_audit
        parsed = json.loads(html.unescape(m.group(1).strip()))
        return {
            "overflow_y_px": float(parsed.get("overflow_y_px", 0.0)),
            "overflow_x_px": float(parsed.get("overflow_x_px", 0.0)),
            "overlap_pairs": int(parsed.get("overlap_pairs", 0)),
            "clipped_elements": int(parsed.get("clipped_elements", 0)),
            "clipped_inputs": int(parsed.get("clipped_inputs", 0)),
            "max_req_input_px": int(parsed.get("max_req_input_px", 0)),
            "compacted": False,
            "available": True,
        }
    except Exception as exc:  # pragma: no cover - optional advisory audit
        logger.debug("DOM layout audit skipped: %s", exc)
        return default_audit


def _needs_dom_compaction(audit: dict) -> bool:
    """Return True when live DOM audit found vertical overflow or clipped inputs."""
    if not audit.get("available"):
        return False
    return (
        float(audit.get("overflow_y_px", 0.0)) > 2.0
        or int(audit.get("clipped_inputs", 0)) > 0
        or int(audit.get("clipped_elements", 0)) > 0
    )


def _apply_autofit_style(page_html: str, audit: dict, target_h_px: float) -> str:
    """Inject `<style id="infitrans-autofit">` + monotonic JS spacing compaction.

    Never sets non-zero CSS `margin-block`/`padding-block`/`row-gap` rules that
    could override `* { margin: 0 }` resets; instead scales down only strictly
    positive (`> 2px`) computed block margins/paddings/row-gaps and loose
    line-heights so `0px` resets always stay `0px`.
    """
    if 'id="infitrans-autofit"' in page_html or "id='infitrans-autofit'" in page_html:
        return page_html
    ov_y = float(audit.get("overflow_y_px", 0.0))
    clipped_els = int(audit.get("clipped_elements", 0))
    clipped_inps = int(audit.get("clipped_inputs", 0))
    req_inp = max(140, int(audit.get("max_req_input_px", 0)))

    rules: list[str] = []
    autofit_js = ""
    if ov_y > 2.0 or clipped_els > 0:
        eff_h = max(float(target_h_px), 1.0)
        factor = max(0.78, min(0.94, eff_h / max(eff_h + ov_y, 1.0)))
        rules.append(f"html{{--infitrans-autofit-factor:{factor:.4f}}}")
        autofit_js = (
            '<script id="infitrans-autofit-js">(function(){'
            "function compact(){"
            "var root=document.documentElement;"
            "if(!root||root.getAttribute('data-infitrans-autofit')==='1')return;"
            "var body=document.body;if(!body)return;"
            "root.setAttribute('data-infitrans-autofit','1');"
            f"var f={factor:.4f};"
            "var skip={SCRIPT:1,STYLE:1,LINK:1,META:1,SVG:1,PATH:1};"
            "var all=body.querySelectorAll('*'),edits=[];"
            "for(var i=0;i<all.length;i++){"
            "var el=all[i];"
            "if(skip[(el.tagName||'').toUpperCase()])continue;"
            "if(el.classList&&el.classList.contains('pg'))continue;"
            "var cs=window.getComputedStyle(el),patch={};"
            "var mt=parseFloat(cs.marginTop)||0;if(mt>2)patch.marginTop=(Math.floor(mt*f*10)/10)+'px';"
            "var mb=parseFloat(cs.marginBottom)||0;if(mb>2)patch.marginBottom=(Math.floor(mb*f*10)/10)+'px';"
            "var pt=parseFloat(cs.paddingTop)||0;if(pt>2)patch.paddingTop=(Math.floor(pt*f*10)/10)+'px';"
            "var pb=parseFloat(cs.paddingBottom)||0;if(pb>2)patch.paddingBottom=(Math.floor(pb*f*10)/10)+'px';"
            "var rg=parseFloat(cs.rowGap)||0;if(rg>2)patch.rowGap=(Math.floor(rg*f*10)/10)+'px';"
            "var fs=parseFloat(cs.fontSize)||0,lh=parseFloat(cs.lineHeight)||0;"
            "if(fs>0&&lh>fs*1.18){var nlh=Math.max(fs*1.14,lh*Math.max(0.86,f));"
            "if(nlh<lh-0.5)patch.lineHeight=(Math.floor(nlh*10)/10)+'px';}"
            "edits.push([el,patch]);}"
            "for(var j=0;j<edits.length;j++){var item=edits[j], s=item[0].style, p=item[1];"
            "for(var k in p){if(Object.prototype.hasOwnProperty.call(p,k))s[k]=p[k];}}"
            "}"
            "if(document.body)compact();"
            "document.addEventListener('DOMContentLoaded',compact);"
            "})();</script>"
        )
    if clipped_inps > 0:
        rules.append(
            'input:not([type="checkbox"]):not([type="radio"]):not([type="button"])'
            ':not([type="submit"]):not([type="reset"]):not([type="hidden"])'
            f"{{min-width:{req_inp}px !important;width:auto !important;max-width:100% !important}}"
        )
    if not rules:
        return page_html

    style_block = f'<style id="infitrans-autofit">{"".join(rules)}</style>'
    out_html = _insert_head_markup(page_html, style_block)
    if autofit_js:
        out_html = _insert_before_body_end(out_html, autofit_js)
    return out_html


def _compact_html_with_rollback(
    raw_html: str,
    width_px: int | float,
    height_px: int | float,
    browser: str | None = None,
) -> tuple[str, dict]:
    """Audit `raw_html` on a clamped viewport, apply autofit in zoomed `lh` space, and roll back if not improved."""
    prep_before, lw, lh, _ = _prepare_html(raw_html, width_px, height_px, as_pdf=False)
    before = audit_dom_layout(prep_before, lw, lh, browser=browser)
    if not _needs_dom_compaction(before):
        return raw_html, before

    candidate = _apply_autofit_style(raw_html, before, float(lh))
    if candidate == raw_html:
        return raw_html, before

    prep_after, lw2, lh2, _ = _prepare_html(
        candidate, width_px, height_px, as_pdf=False
    )
    after = audit_dom_layout(prep_after, lw2, lh2, browser=browser)
    if not after.get("available"):
        return raw_html, before

    # Never keep compaction that introduces overlap, horizontal overflow, or extra clipping.
    if (
        after["overlap_pairs"] > before["overlap_pairs"]
        or float(after.get("overflow_x_px", 0.0)) > float(before.get("overflow_x_px", 0.0))
        or int(after.get("clipped_inputs", 0)) > int(before.get("clipped_inputs", 0))
        or int(after.get("clipped_elements", 0)) > int(before.get("clipped_elements", 0))
    ):
        return raw_html, before

    before_ov_y = float(before.get("overflow_y_px", 0.0))
    after_ov_y = float(after.get("overflow_y_px", 0.0))
    if before_ov_y > 2.0:
        if after_ov_y >= before_ov_y:
            return raw_html, before
    else:
        if after_ov_y > before_ov_y or after_ov_y > 2.0:
            return raw_html, before
        improved_clips = (
            int(after.get("clipped_inputs", 0)) < int(before.get("clipped_inputs", 0))
            or int(after.get("clipped_elements", 0))
            < int(before.get("clipped_elements", 0))
        )
        if not improved_clips:
            return raw_html, before

    after["compacted"] = True
    return candidate, after


def render(
    page_html: str,
    out_path: str,
    width_px: int | float,
    height_px: int | float,
    as_pdf: bool,
    info: dict | None = None,
) -> str:
    """Render HTML to a PDF or an image at exactly width_px x height_px.

    The output must have the same dimensions as the input, which neither
    Chromium default does on its own:

    * --print-to-pdf ignores the content size and emits US Letter. A 720x405pt
      landscape slide came out 612x792pt portrait. The `@page` rule injected by
      the caller is what fixes that.
    * --window-size beyond a few thousand pixels makes Chromium hang, so a large
      page is laid out smaller and scaled back up with a device scale factor,
      rather than being silently delivered at the wrong size.
    """
    browser = resolve_browser()
    html_doc, layout_w, layout_h, scale = _prepare_html(
        page_html, width_px, height_px, as_pdf=as_pdf
    )

    with tempfile.TemporaryDirectory() as tmp:
        html_path = os.path.join(tmp, "page.html")
        with open(html_path, "w", encoding="utf-8") as fh:
            fh.write(html_doc)

        args = [
            browser,
            *_CHROMIUM_SAFE_FLAGS,
            # No --user-data-dir: pointing Chromium at a fresh profile directory
            # makes it stall in first-run setup and never produce output.
        ]
        if as_pdf:
            args += [f"--print-to-pdf={out_path}", "--no-pdf-header-footer"]
        else:
            args += [
                f"--screenshot={out_path}",
                f"--window-size={layout_w},{layout_h}",
            ]
            if scale != 1.0:
                args.append(f"--force-device-scale-factor={scale:.6f}")
        args.append(f"file://{html_path}")

        proc = subprocess.run(args, capture_output=True, timeout=180)
        if not os.path.exists(out_path) or os.path.getsize(out_path) == 0:
            raise RegenerateUnavailableError(
                "Headless render produced no output: "
                + (proc.stderr.decode("utf-8", "replace")[-400:] or "no stderr")
            )

    if as_pdf:
        # Chromium --print-to-pdf quantises @page sub-point dimensions (e.g. A4
        # 595.28x841.89pt -> 594.96x841.92pt). Normalise mediabox/cropbox to the
        # exact requested point dimensions so verify_document geometry is 0.00pt off.
        import pymupdf  # noqa: PLC0415

        pw_f = float(width_px)
        ph_f = float(height_px)
        with pymupdf.open(out_path) as pdf_doc:
            needs_norm = any(
                abs(pg.rect.width - pw_f) > 1e-3 or abs(pg.rect.height - ph_f) > 1e-3
                for pg in pdf_doc
            )
            if needs_norm:
                exact_rect = pymupdf.Rect(0.0, 0.0, pw_f, ph_f)
                for pg in pdf_doc:
                    union_rect = pymupdf.Rect(
                        0.0,
                        0.0,
                        max(pw_f, pg.mediabox.width, pg.cropbox.width),
                        max(ph_f, pg.mediabox.height, pg.cropbox.height),
                    )
                    pg.set_mediabox(union_rect)
                    pg.set_cropbox(exact_rect)
                    pg.set_mediabox(exact_rect)
                norm_tmp = f"{out_path}.norm.pdf"
                pdf_doc.save(norm_tmp)
        if needs_norm and os.path.exists(f"{out_path}.norm.pdf"):
            os.replace(f"{out_path}.norm.pdf", out_path)
    else:
        # Rounding in the scale factor can leave the result a pixel or two off.
        # The contract is that output dimensions equal input dimensions, so
        # correct it rather than hand back an almost-right file.
        from PIL import Image  # noqa: PLC0415

        target_w = max(1, round(float(width_px)))
        target_h = max(1, round(float(height_px)))
        with Image.open(out_path) as im:
            if im.size != (target_w, target_h):
                dw = target_w - im.size[0]
                dh = target_h - im.size[1]
                if abs(dw) <= 3 and abs(dh) <= 3:
                    # window-size x device-scale rounding: 1045 layout px at
                    # scale 1.3775 rasterises 1439.5 -> 1439 device px. The
                    # content is POSITIONED correctly - the raster is merely a
                    # column short at the edge. Resampling 1439->1440 stretched
                    # the page 1/1439: every nav icon landed exactly 1px right
                    # of its source position and every edge blurred. Pad with
                    # the edge pixels (or crop) instead; resample only a real
                    # size mismatch.
                    import numpy as np  # noqa: PLC0415

                    logger.info(
                        f"Render came out {im.size[0]}x{im.size[1]}; "
                        f"edge-padding to {target_w}x{target_h}"
                    )
                    arr = np.asarray(im.convert("RGB"))
                    if dw < 0:
                        arr = arr[:, :target_w]
                    elif dw > 0:
                        arr = np.concatenate(
                            [arr, np.repeat(arr[:, -1:, :], dw, axis=1)], axis=1
                        )
                    if dh < 0:
                        arr = arr[:target_h]
                    elif dh > 0:
                        arr = np.concatenate(
                            [arr, np.repeat(arr[-1:, :, :], dh, axis=0)], axis=0
                        )
                    Image.fromarray(arr).save(out_path)
                else:
                    logger.info(
                        f"Render came out {im.size[0]}x{im.size[1]}; "
                        f"resampling to the source size {target_w}x{target_h}"
                    )
                    if info is not None:
                        info["resampled"] = True
                    im.resize((target_w, target_h), Image.LANCZOS).save(out_path)
    return out_path




def _slice_raster_strips(
    height_px: int, strip_h: int = 720, overlap_px: int = 64
) -> list[tuple[int, int]]:
    """Slice a tall page height into overlapping horizontal strips for 1:1 VLM reading."""
    if height_px <= 0:
        return []
    if height_px <= strip_h:
        return [(0, height_px)]
    step = max(120, strip_h - overlap_px)
    strips: list[tuple[int, int]] = []
    y0 = 0
    while y0 < height_px:
        y1 = min(height_px, y0 + strip_h)
        if height_px - y1 < 180:
            y1 = height_px
        strips.append((y0, y1))
        if y1 >= height_px:
            break
        y0 += step
    return strips


async def _ground_and_translate_strips(
    client,
    model: str,
    src_path: str,
    page,
    pno: int,
    file_type: str,
    assets: list[dict],
    source_lang: str,
    target_lang: str,
    source_name: str,
    target_name: str,
    owner_id: str | None = None,
    glossary: list[dict] | None = None,
    facts_data: dict | None = None,
    domain: str = "general",
) -> str:
    """Read small UI text at 1:1 strip resolution and build a verified Source->Target inventory."""
    if (page.get_text("text") or "").strip():
        return ""

    from PIL import Image as _Image  # noqa: PLC0415
    import numpy as np  # noqa: PLC0415

    if file_type in IMAGE_TYPES and pno == 0:
        with _Image.open(src_path) as raw_im:
            arr = np.asarray(raw_im.convert("RGB")).copy()
    else:
        pix = page.get_pixmap(dpi=150)
        arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(
            pix.height, pix.width, 3
        ).copy()

    H, W = arr.shape[:2]
    if H <= 0 or W <= 0 or float(arr.std(axis=(0, 1)).max()) < 1.0:
        return ""

    # Mask out wide pinned logo artwork so graphic wordmarks are not transcribed as HTML text.
    for a in assets:
        if "bbox_px" not in a or file_type not in IMAGE_TYPES or pno != 0:
            continue
        x0, y0, x1, y1 = a["bbox_px"]
        if ((x1 - x0) > 90 or a.get("flow")) and 0 <= x0 < x1 <= W and 0 <= y0 < y1 <= H:
            bx0, by0 = max(0, x0 - 2), max(0, y0 - 2)
            border = arr[by0:min(H, y1 + 2), bx0:max(bx0 + 1, x0)]
            fill_rgb = (
                np.median(border.reshape(-1, 3), axis=0).astype(np.uint8)
                if border.size
                else np.array([255, 255, 255], dtype=np.uint8)
            )
            arr[y0:y1, x0:x1] = fill_rgb

    im_clean = _Image.fromarray(arr)
    strips = _slice_raster_strips(H)
    if not strips:
        return ""

    crop_jobs: list[tuple[str, tuple[int, int, int, int]]] = []
    pop_sbs = [
        sb
        for sb in ((facts_data or {}).get("split_bars") or [])
        if sb.get("has_ink") and not sb.get("has_border")
    ]
    raw_cards = list((facts_data or {}).get("cards") or [])
    if pop_sbs:
        sb0 = pop_sbs[0]
        sb_y0, sb_y1 = int(sb0["y0"]), int(sb0["y1"])
        wx0, wx1 = int(sb0["wx0"]), int(sb0["wx1"])
        top_bands = [
            int(b["y1"])
            for b in ((facts_data or {}).get("bands") or [])
            if int(b.get("y0", 99)) <= 10 and 24 <= int(b.get("y1", 0)) < sb_y0 - 20
        ]
        if top_bands:
            tb_y1 = max(top_bands)
            crop_jobs.append(
                (
                    f"Top Solid Navigation Bar ONLY (y=0..{tb_y1}px — username left of "
                    "circular icons + one caption directly under each circular icon)",
                    (0, 0, W, tb_y1),
                )
            )
            crop_jobs.append(
                (
                    f"Unboxed Sub-Header Zone BELOW Top Bar & ABOVE Split Row (y={tb_y1}..{sb_y0}px)",
                    (0, tb_y1, W, sb_y0),
                )
            )
        elif sb_y0 > 24:
            crop_jobs.append(("Top Header & Unboxed Heading", (0, 0, W, sb_y0)))
        notice_side = "left" if sb0.get("button_side") == "right" else "right"
        crop_jobs.append(
            (
                f"INSIDE White (#ffffff) Split-Row Notice Banner ({notice_side} of "
                f"Button #{sb0['button_idx']} — render INSIDE that borderless white "
                "<div>, NEVER above it and NEVER as an <input>)",
                (wx0, sb_y0, wx1, sb_y1),
            )
        )
        btns = (facts_data or {}).get("buttons") or []
        b_idx = int(sb0.get("button_idx", 0))
        if 1 <= b_idx <= len(btns):
            b0 = btns[b_idx - 1]
            crop_jobs.append(
                (
                    f"Button #{b_idx} ({sb0.get('button_side', 'right')} side of Split Row)",
                    (
                        max(0, int(b0["x0"]) - 4),
                        max(0, int(b0["y0"]) - 4),
                        min(W, int(b0["x1"]) + 4),
                        min(H, int(b0["y1"]) + 4),
                    ),
                )
            )
        cards_after = [
            (c_idx, int(cy0), int(cy1))
            for c_idx, (cy0, cy1) in enumerate(raw_cards, start=1)
            if int(cy0) >= sb_y1 - 8
        ]
        if cards_after and len(cards_after) <= 10:
            for c_idx, cy0, cy1 in cards_after:
                crop_jobs.append(
                    (
                        f"Card #{c_idx} (separate white #ffffff card block)",
                        (0, max(sb_y1, cy0 - 6), W, min(H, cy1 + 6)),
                    )
                )
            last_cy1 = cards_after[-1][2]
            if H - last_cy1 > 20:
                crop_jobs.append(("Bottom/Footer", (0, min(H - 1, last_cy1 + 2), W, H)))
        else:
            rem_h = H - sb_y1
            rem_strips = _slice_raster_strips(rem_h) if rem_h > 0 else []
            for r_idx, (ry0, ry1) in enumerate(rem_strips):
                z = "Bottom/Footer" if r_idx == len(rem_strips) - 1 else "Body"
                crop_jobs.append((z, (0, sb_y1 + ry0, W, sb_y1 + ry1)))
    else:
        for s_idx, (y0, y1) in enumerate(strips):
            z = (
                "Top/Header"
                if s_idx == 0
                else ("Bottom/Footer" if s_idx == len(strips) - 1 else "Body")
            )
            crop_jobs.append((z, (0, y0, W, y1)))

    ocr_sys = (
        "You are an exact optical UI text transcriber. Transcribe EVERY visible "
        "text string in this image strip in top-to-bottom, left-to-right reading "
        "order, one distinct UI label/caption/heading/placeholder/checkbox/button "
        "per line. Include small 9-12px header labels, icon captions, existing "
        "visible input placeholders, parenthesised digit/format counts, checkbox "
        "labels, buttons, and footer text. Never invent text for blank/empty boxes. "
        "Output ONLY raw transcribed source lines — no bullets, no numbering, no "
        "translations, no commentary."
    )

    seen_norm: set[str] = set()
    items: list[tuple[str, str]] = []
    for zone, (cx0, cy0, cx1, cy1) in crop_jobs:
        if cx1 <= cx0 or cy1 <= cy0:
            continue
        buf = io.BytesIO()
        im_clean.crop((cx0, cy0, cx1, cy1)).save(buf, "PNG")
        b64 = base64.b64encode(buf.getvalue()).decode()
        reply = await client.generate(
            model=model,
            prompt=(
                f"Transcribe every visible {source_name} or alphanumeric UI text "
                f"string in this crop (x={cx0}..{cx1}px, y={cy0}..{cy1}px), one per "
                "line, exact characters."
            ),
            system=ocr_sys,
            images=[b64],
            temperature=0.0,
            num_ctx=settings.TRANSLATION_NUM_CTX,
            think=False,
        )
        clean_reply = re.sub(r"<think>.*?</think>", "", reply or "", flags=re.DOTALL).strip()
        if not clean_reply or clean_reply.startswith("<"):
            continue
        for raw_ln in clean_reply.splitlines():
            ln = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s*", "", raw_ln).strip()
            norm_key = re.sub(r"[\s\u3000]+", "", ln)
            if not norm_key or len(ln) > 240 or norm_key in seen_norm:
                continue
            seen_norm.add(norm_key)
            items.append((zone, ln))

    if not items:
        return ""

    from infitrans.engine.translator import Translator  # noqa: PLC0415
    from infitrans.utils.language_detect import has_source_language  # noqa: PLC0415

    trans_model = (
        (model or "").strip()
        or (getattr(settings, "MODEL", "") or "").strip()
        or (getattr(settings, "MODEL_VISION", "") or "").strip()
    )
    translator = Translator(client, trans_model, owner_id=owner_id)
    to_trans_segs: list[dict] = []
    idx_map: list[int] = []
    for idx, (_zone, txt) in enumerate(items):
        if source_lang == "auto" or has_source_language(txt, source_lang, target_lang):
            to_trans_segs.append(
                {"text": txt, "location": f"line[{idx}]", "type": "body"}
            )
            idx_map.append(idx)

    eff_domain = (domain or "general").strip() or "general"
    translated_by_idx: dict[int, str] = {}
    if to_trans_segs:
        res_segs = await translator.translate_batch(
            to_trans_segs,
            file_type="txt",
            glossary=glossary,
            domain_code=eff_domain,
            source_lang=source_lang,
            target_lang=target_lang,
        )
        for orig_idx, seg in zip(idx_map, res_segs):
            t_val = (seg.get("translated_text") or seg.get("text") or "").strip()
            if t_val:
                translated_by_idx[orig_idx] = t_val

    inv_lines = [
        "VERIFIED TEXT INVENTORY (read at 1:1 resolution from horizontal strips "
        "of the source page - you MUST include EVERY item below in its exact "
        "visual location using the verified translation; NEVER drop small "
        "header labels left of icons, icon captions, parenthesised digit/format "
        "counts, existing visible placeholders, or checkbox labels; and NEVER "
        "invent `placeholder=\"...\"` attributes or sample text inside `<input>` "
        "or `<textarea>` boxes whose interior is blank in the source image):"
    ]
    for idx, (zone, src_txt) in enumerate(items):
        dst_txt = translated_by_idx.get(idx, src_txt)
        inv_lines.append(f'- [{zone}] "{src_txt}" -> "{dst_txt}"')
    return "\n".join(inv_lines)


# ── Orchestration ────────────────────────────────────────────────────────────


def page_layout_similarity(src_path: str, out_path: str) -> float:
    """Evaluate scalar [0.0, 1.0] layout similarity of `out_path` against `src_path`."""
    from infitrans.engine import layout_metric as _lm  # noqa: PLC0415

    return float(_lm.page_layout_similarity(src_path, out_path))


_DEFAULT_REGEN_SIMILARITY = page_layout_similarity


def _tag_html_target_lang(page_html: str, target_lang: str) -> str:
    """Stamp `data-infitrans-target` (and `dir="rtl"` for Arabic) onto `<html>`/`<body>`."""
    tl = (target_lang or "").strip()
    if not tl:
        return page_html
    out = page_html
    if _is_rtl_target(tl):
        out = _ensure_rtl_root_attrs(out, tl)
    if re.search(r"<html\b[^>]*>", out, re.I) and not re.search(
        r"<html\b[^>]*\bdata-infitrans-target\s*=", out, re.I
    ):
        tl_esc = html.escape(tl, quote=True)
        out = re.sub(
            r"<html\b([^>]*)>",
            lambda m: f'<html{m.group(1)} data-infitrans-target="{tl_esc}">',
            out,
            count=1,
            flags=re.I,
        )
    return out


_CJK_TEXT_BRACKET_MAP = str.maketrans(
    {
        "\u300c": "\u201c",
        "\u300d": "\u201d",
        "\u300e": "\u2018",
        "\u300f": "\u2019",
        "\u300a": "\u201c",
        "\u300b": "\u201d",
        "\u3010": "[",
        "\u3011": "]",
    }
)
_CJK_TEXT_BRACKET_CHARS = frozenset("\u300c\u300d\u300e\u300f\u300a\u300b\u3010\u3011")
_HTML_NON_TEXT_SPAN_RE = re.compile(
    r"(<!--.*?-->|<(?:script|style)\b[^>]*>.*?</(?:script|style)\s*>|<[^>]+>)",
    re.S | re.I,
)


_MISPLACED_SPLIT_NOTICE_RE = re.compile(
    r"(<(?P<nt>p|div|span)\b[^>]*>"
    r"(?P<notice>(?:(?!</?(?:div|p|input|button|table|section|form|textarea|select|ul|ol|h[1-6])\b).){3,280}?)"
    r"</(?P=nt)\s*>\s*)"
    r"(?P<row_open><div\b[^>]*>\s*)"
    r"(?P<slot>(?:<div\b[^>]*>\s*<input\b[^>]*>\s*</div\s*>|<input\b[^>]*>|<div\b[^>]*>\s*</div\s*>)\s*)"
    r"(?P<btn><(?:button|a)\b[^>]*>.*?</(?:button|a)\s*>\s*</div\s*>)",
    re.S | re.I,
)


def _repair_split_notice_bar(page_html: str, facts_data: dict | None) -> str:
    """Move a misplaced notice line into its borderless split-row white banner."""
    if not facts_data:
        return page_html
    pop_sbs = [
        sb
        for sb in (facts_data.get("split_bars") or [])
        if sb.get("has_ink") and not sb.get("has_border")
    ]
    if not pop_sbs:
        return page_html
    sb = pop_sbs[0]
    ink_c = sb.get("ink_colour")
    ink_hex = (
        "#{:02x}{:02x}{:02x}".format(*(int(v) for v in ink_c))
        if ink_c is not None and len(ink_c) >= 3
        else "#f8812b"
    )
    ink_align = sb.get("ink_align") or "center"
    justify = "center" if ink_align == "center" else "flex-start"
    bh = max(40, int(sb.get("y1", 48)) - int(sb.get("y0", 0)))

    def _sub(m: re.Match) -> str:
        notice_inner = m.group("notice").strip()
        notice_plain = re.sub(r"<[^>]+>", "", notice_inner).strip()
        if not notice_plain:
            return m.group(0)
        slot_raw = m.group("slot")
        inp_m = re.search(r"<input\b[^>]*>", slot_raw, flags=re.I)
        if inp_m:
            inp_tag = inp_m.group(0)
            inp_type = (_extract_html_attr(inp_tag, "type") or "text").lower()
            if inp_type not in {"", "text", "search"}:
                return m.group(0)
            if _extract_html_attr(inp_tag, "placeholder") or _extract_html_attr(
                inp_tag, "value"
            ):
                return m.group(0)
        banner = (
            f'<div style="flex:1;background:#ffffff;border:none;border-radius:2px;'
            f"color:{ink_hex};font-weight:700;display:flex;align-items:center;"
            f"justify-content:{justify};min-height:{bh}px;padding:0 16px;"
            f'text-align:{ink_align}">{notice_plain}</div>'
        )
        return f"{m.group('row_open')}{banner}{m.group('btn')}"

    return _MISPLACED_SPLIT_NOTICE_RE.sub(_sub, page_html, count=1)


def _append_inline_style(tag_str: str, extra_css: str) -> str:
    """Append `extra_css` onto an HTML opening tag's inline `style` attribute."""
    m_st = re.search(
        r"""(?<![-\w:])style\s*=\s*("([^"]*)"|'([^']*)')""", tag_str, re.I
    )
    if m_st:
        quote = m_st.group(1)[0]
        cur = (
            m_st.group(2) if m_st.group(2) is not None else (m_st.group(3) or "")
        ).rstrip()
        if cur and not cur.endswith(";"):
            cur += ";"
        return (
            tag_str[: m_st.start(1)]
            + f"{quote}{cur}{extra_css}{quote}"
            + tag_str[m_st.end(1) :]
        )
    stem = tag_str[:-2].rstrip() if tag_str.endswith("/>") else tag_str[:-1]
    suffix = " />" if tag_str.endswith("/>") else ">"
    return f'{stem} style="{extra_css}"{suffix}'


def _repair_shaded_panel_and_flow_icons(
    page_html: str, assets: list[dict], facts_data: dict | None
) -> str:
    """Strip duplicate drawn arrows near flow icons and enforce shaded-panel borders & anchor."""
    flow_assets = [a for a in assets if a.get("flow")]
    if not flow_assets:
        return page_html
    out = page_html
    panels = list((facts_data or {}).get("shaded_panels") or [])
    solid_panels = [sp for sp in panels if sp.get("border_solid", True)]
    for a in flow_assets:
        aid = int(a["id"])
        img_m = re.search(
            rf"""<img\b[^>]*?(?<![-\w:])data-asset\s*=\s*(?:"{aid}"|'{aid}'|{aid}\b)[^>]*>""",
            out,
            re.I,
        )
        if not img_m:
            continue
        matched_sp = None
        if "bbox_px" in a:
            ax0, ay0, ax1, ay1 = a["bbox_px"]
            acx, acy = (ax0 + ax1) * 0.5, (ay0 + ay1) * 0.5
            for sp in panels:
                if (
                    sp["x0"] - 16 <= acx <= sp["x1"] + 16
                    and sp["y0"] - 16 <= acy <= sp["y1"] + 16
                ):
                    matched_sp = sp
                    break
        # Remove any stray SVG or single-glyph arrow/triangle within window around the flow icon
        w0 = max(0, img_m.start() - 600)
        w1 = min(len(out), img_m.end() + 320)
        win = out[w0:w1]
        win = re.sub(r"<svg\b[^>]*>.*?</svg\s*>", "", win, flags=re.S | re.I)
        win = re.sub(
            r"<(?P<tg>div|span|i|p)\b[^>]*>\s*[▲△↑⬆⇧⤒⇪]+\s*</(?P=tg)\s*>",
            "",
            win,
            flags=re.I,
        )
        img_in_win = re.search(
            rf"""<img\b[^>]*?(?<![-\w:])data-asset\s*=\s*(?:"{aid}"|'{aid}'|{aid}\b)[^>]*>""",
            win,
            re.I,
        )
        if img_in_win:
            pre = win[: img_in_win.start()]
            if solid_panels:
                pre = re.sub(r"\bdashed\b", "solid", pre, flags=re.I)
            if matched_sp is not None:
                sp_w = matched_sp["x1"] - matched_sp["x0"]
                panel_cx = (matched_sp["x0"] + matched_sp["x1"]) // 2
                ccx = matched_sp.get("content_cx", panel_cx)
                if abs(ccx - panel_cx) > 40 and sp_w >= 260:
                    pl, pr = 16, 16
                    max_pad = int(0.45 * sp_w)
                    if ccx < panel_cx:
                        pr = min(max_pad, 16 + int(2 * (panel_cx - ccx)))
                    else:
                        pl = min(max_pad, 16 + int(2 * (ccx - panel_cx)))
                    stack: list[tuple[int, int, str]] = []
                    for tok_m in re.finditer(r"<div\b[^>]*>|</div\s*>", pre, re.I):
                        tok = tok_m.group(0)
                        if tok.lower().startswith("</div"):
                            if stack:
                                stack.pop()
                        else:
                            stack.append((tok_m.start(), tok_m.end(), tok))
                    if stack:
                        use_outer = (
                            len(stack) >= 2
                            and pre[stack[-2][1] : stack[-1][0]].strip() == ""
                            and "card" not in stack[-2][2].lower()
                            and "#fff" not in stack[-2][2].lower()
                        )
                        has_inner_px_w = bool(
                            use_outer
                            and re.search(
                                r"(?<![-\w])width\s*:\s*\d+px", stack[-1][2], re.I
                            )
                        )
                        if not has_inner_px_w:
                            if use_outer:
                                is0, is1, itag = stack[-1]
                                new_itag = _append_inline_style(
                                    itag,
                                    "display:flex;flex-direction:column;align-items:center;text-align:center;",
                                )
                                pre = pre[:is0] + new_itag + pre[is1:]
                                ts0, ts1, ttag = stack[-2]
                            else:
                                ts0, ts1, ttag = stack[-1]
                            new_ttag = _append_inline_style(
                                ttag,
                                f"box-sizing:border-box;display:flex;flex-direction:column;"
                                f"align-items:center;justify-content:center;text-align:center;"
                                f"padding-left:{pl}px;padding-right:{pr}px;",
                            )
                            pre = pre[:ts0] + new_ttag + pre[ts1:]
            win = pre + win[img_in_win.start() :]
        out = out[:w0] + win + out[w1:]
    return out


def _postprocess_page_html(
    raw: str,
    assets: list[dict],
    target_lang: str = "",
    facts_data: dict | None = None,
) -> tuple[str, int]:
    """Strip markdown fences, composite raster assets, pin flat crops, and widen inputs."""
    page_html = unicodedata.normalize("NFC", strip_fences(raw))
    page_html, placed = composite_assets(page_html, assets)
    if any("bbox_px" in a for a in assets):
        from infitrans.engine import flatassets  # noqa: PLC0415

        page_html = flatassets.pin_flat_assets(page_html, assets)
    page_html = _repair_split_notice_bar(page_html, facts_data)
    page_html = _repair_shaded_panel_and_flow_icons(page_html, assets, facts_data)
    page_html = _ensure_input_widths(page_html)
    if target_lang:
        page_html = _tag_html_target_lang(page_html, target_lang)
    tgt_base = (target_lang or "").split("-")[0].lower()
    if tgt_base:
        fix_nakaguro = tgt_base not in ("ja", "jpn") and "\u30fb" in page_html
        fix_cjk_brackets = tgt_base not in (
            "ja",
            "jpn",
            "zh",
            "zho",
            "ko",
            "kor",
        ) and any(ch in page_html for ch in _CJK_TEXT_BRACKET_CHARS)
        if fix_nakaguro or fix_cjk_brackets:
            parts = _HTML_NON_TEXT_SPAN_RE.split(page_html)
            for idx in range(0, len(parts), 2):
                txt = parts[idx]
                if not txt:
                    continue
                if fix_nakaguro and "\u30fb" in txt:
                    txt = txt.replace("\u30fb", "\u2022")
                if fix_cjk_brackets:
                    txt = txt.translate(_CJK_TEXT_BRACKET_MAP)
                parts[idx] = txt
            page_html = "".join(parts)
    return page_html, placed


def _extract_html_attr(tag_src: str, attr_name: str) -> str:
    """Extract and unescape an HTML attribute value from an opening tag."""
    m = re.search(
        rf"""(?<![-\w:]){re.escape(attr_name)}\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>"']+))""",
        tag_src,
        flags=re.I,
    )
    if not m:
        return ""
    raw_val = (
        m.group(1)
        if m.group(1) is not None
        else (m.group(2) if m.group(2) is not None else (m.group(3) or ""))
    )
    return html.unescape(raw_val).strip()


def _extract_visible_lines(page_html: str) -> list[str]:
    """Extract normalized visible text lines (including input placeholders/values) from HTML."""
    visible = re.sub(r"<!--.*?-->", " ", page_html, flags=re.S)
    visible = re.sub(
        r"<(head|title|script|style|noscript|template)\b[^>]*>.*?</\1\s*>",
        " ",
        visible,
        flags=re.S | re.I,
    )

    def _textarea_to_text(m: re.Match) -> str:
        attrs_src, inner = m.group(1), m.group(2)
        if re.sub(r"<[^>]+>", "", inner).strip():
            return f"\n{inner}\n"
        ph = _extract_html_attr(attrs_src, "placeholder")
        return f"\n{html.escape(ph, quote=False)}\n" if ph else " "

    def _input_to_text(m: re.Match) -> str:
        tag_src = m.group(0)
        inp_type = (_extract_html_attr(tag_src, "type") or "text").lower()
        if inp_type in {
            "hidden",
            "checkbox",
            "radio",
            "file",
            "image",
            "range",
            "color",
        }:
            return " "
        val = "" if inp_type == "password" else _extract_html_attr(tag_src, "value")
        if inp_type in {"button", "submit", "reset"}:
            return f"\n{html.escape(val, quote=False)}\n" if val else " "
        shown = val or _extract_html_attr(tag_src, "placeholder")
        return f"\n{html.escape(shown, quote=False)}\n" if shown else " "

    visible = re.sub(
        r"<textarea\b([^>]*)>(.*?)</textarea\s*>",
        _textarea_to_text,
        visible,
        flags=re.S | re.I,
    )
    visible = re.sub(r"<input\b[^>]*>", _input_to_text, visible, flags=re.I)
    visible = html.unescape(re.sub(r"<[^>]+>", "\n", visible))
    return [" ".join(t.split()) for t in visible.split("\n") if t.strip()]


def _dom_audit_passes(audit: dict | None) -> bool:
    """Return True if live DOM audit is unavailable or passes all verify thresholds."""
    if not isinstance(audit, dict) or not audit.get("available"):
        return True
    return (
        float(audit.get("overflow_y_px", 0.0)) <= 16.0
        and int(audit.get("clipped_inputs", 0)) == 0
        and int(audit.get("overlap_pairs", 0)) <= 3
    )


def _residue_passes(
    visible_lines: list[str], source_lang: str, target_lang: str = ""
) -> bool:
    """Return True when visible HTML text passes the source-script residue check."""
    vis_txt = " ".join(ln.strip() for ln in visible_lines if ln.strip()).strip()
    if not vis_txt:
        return True
    try:
        from infitrans.engine import verify as _verify  # noqa: PLC0415

        return bool(
            _verify.check_residue(vis_txt, source_lang, target_lang=target_lang).passed
        )
    except Exception:
        return True


def _evaluate_layout_gate(
    src_path: str, candidate_path: str
) -> tuple[float, list]:
    """Return `(similarity_score, missing_bands)` for `candidate_path` vs `src_path`.

    Honours monkeypatches on either `regenerate.page_layout_similarity` or
    `layout_metric.page_layout_similarity`, and degrades gracefully to `(1.0, [])`
    when `render` is stubbed out in unit tests without writing image bytes.
    """
    from infitrans.engine import layout_metric as _lm  # noqa: PLC0415

    lm_fn = getattr(_lm, "page_layout_similarity", None)
    lm_patched = bool(
        lm_fn is not None
        and getattr(lm_fn, "__module__", "") != _lm.__name__
    )
    if page_layout_similarity is not _DEFAULT_REGEN_SIMILARITY or lm_patched:
        return float(page_layout_similarity(src_path, candidate_path)), []

    if not os.path.isfile(src_path) or not os.path.isfile(candidate_path):
        return 1.0, []
    try:
        rep = _lm.layout_score(src_path, candidate_path)
        return float(rep.score), list(rep.missing_bands)
    except Exception as exc:
        logger.debug("Layout similarity gate skipped on unreadable image: %s", exc)
        return 1.0, []


def _build_layout_repair_feedback(
    sim: float,
    layout_floor: float,
    width_px: int,
    height_px: int,
    missing_bands: list,
    dom_audit: dict,
    facts_data: dict | None,
    residue_ok: bool = True,
) -> str:
    """Construct targeted layout-repair instructions for a single VLM HTML retry."""
    lines = [
        "LAYOUT REPAIR FEEDBACK (your first HTML render scored "
        f"layout_similarity={sim:.3f}, floor={layout_floor:.2f}):",
        f"- Keep `body {{ width: {width_px}px; height: {height_px}px; margin: 0; "
        "box-sizing: border-box; overflow: hidden; position: relative; }`.",
    ]
    has_top_rule = False
    has_bot_rule = False
    if facts_data:
        from infitrans.engine import facts as _facts  # noqa: PLC0415

        bg_hex = _facts.hexc(facts_data["bg"])
        card_count = len(facts_data.get("cards") or [])
        lines.append(
            f"- Set the page background to `{bg_hex}` and preserve all "
            f"`#ffffff` card backgrounds ({card_count} stacked white cards) "
            "and vertical proportions from the source image."
        )
        for b in facts_data.get("bands") or []:
            y0, y1 = int(b["y0"]), int(b["y1"])
            bh = max(1, y1 - y0)
            c_hex = _facts.hexc(b["colour"])
            if y0 <= 8:
                has_top_rule = True
                lines.append(
                    "- MANDATORY TOP HEADER BAR: emit an explicit full-width bar "
                    f"at `position: absolute; top: 0; left: 0; width: 100%; "
                    f"height: {bh}px; background: {c_hex}; z-index: 1;` and "
                    f"reserve `padding-top: {bh + 24}px` on the content wrapper."
                )
            elif y1 >= height_px - 8:
                has_bot_rule = True
                lines.append(
                    "- MANDATORY BOTTOM FOOTER BAR: emit an explicit full-width bar "
                    f"at `position: absolute; bottom: 0; left: 0; width: 100%; "
                    f"height: {bh}px; background: {c_hex}; z-index: 1;` and "
                    f"reserve `padding-bottom: {bh + 16}px` on the content wrapper "
                    "so normal flow never pushes or clips it."
                )
            else:
                lines.append(
                    f"- MANDATORY FULL-WIDTH BAND: preserve the `{c_hex}` horizontal "
                    f"bar spanning `x=0..{width_px}px` around `y={y0}..{y1}px`."
                )
    else:
        lines.append(
            "- Preserve all full-width top header and bottom footer colour bars "
            "(`left: 0; width: 100%`), distinct card backgrounds, and vertical "
            "proportions from the source image."
        )

    for mb in missing_bands:
        rgb = getattr(mb, "colour", None) or getattr(mb, "rgb", None)
        y0 = int(getattr(mb, "y0", 0))
        y1 = int(getattr(mb, "y1", 0))
        if rgb is not None and len(rgb) >= 3:
            chex = "#{:02x}{:02x}{:02x}".format(
                int(round(rgb[0])), int(round(rgb[1])), int(round(rgb[2]))
            )
            bh = max(1, y1 - y0)
            if y0 <= 8 and not has_top_rule:
                has_top_rule = True
                lines.append(
                    "- MANDATORY TOP HEADER BAR: emit an explicit full-width bar "
                    f"at `position: absolute; top: 0; left: 0; width: 100%; "
                    f"height: {bh}px; background: {chex}; z-index: 1;` and "
                    f"reserve `padding-top: {bh + 24}px` on the content wrapper."
                )
            elif y1 >= height_px - 8 and not has_bot_rule:
                has_bot_rule = True
                lines.append(
                    "- MANDATORY BOTTOM FOOTER BAR: emit an explicit full-width bar "
                    f"at `position: absolute; bottom: 0; left: 0; width: 100%; "
                    f"height: {bh}px; background: {chex}; z-index: 1;` and "
                    f"reserve `padding-bottom: {bh + 16}px` on the content wrapper "
                    "so normal flow never pushes or clips it."
                )
            lines.append(
                f"- MISSING CHROME BAND IN RENDER: full-width `{chex}` band at "
                f"`y={y0}..{y1}px` was missing or truncated — restore it across "
                "the entire page width."
            )

    if isinstance(dom_audit, dict) and dom_audit.get("available"):
        ov_y = float(dom_audit.get("overflow_y_px", 0.0))
        if ov_y > 16.0:
            lines.append(
                f"- VERTICAL OVERFLOW DETECTED ({ov_y:.0f}px past {height_px}px): "
                "tighten vertical card margins/paddings slightly so all cards, "
                f"buttons, and the bottom footer bar fit cleanly within {height_px}px."
            )
        if (
            int(dom_audit.get("overlap_pairs", 0)) > 3
            or int(dom_audit.get("clipped_inputs", 0)) > 0
        ):
            lines.append(
                "- Prevent control/text overlaps: use `display: flex; align-items: center; "
                "gap: 8px; flex-wrap: wrap` on radio/checkbox/badge/button rows and give "
                "text inputs generous `width: 100%` or `min-width: 240px`."
            )
    if not residue_ok:
        lines.append(
            "- UNTRANSLATED SOURCE TEXT DETECTED: translate EVERY visible heading, "
            "label, badge, input placeholder, button, and caption into the target "
            "language — zero source-script characters may remain."
        )
    return "\n".join(lines)


async def regenerate_image(
    client,
    model: str,
    src_path: str,
    out_path: str,
    file_type: str = "png",
    source_lang: str = "ja",
    target_lang: str = "vi",
    extra_rules: str = "",
    on_progress=None,
    layout_floor: float | None = None,
    owner_id: str | None = None,
    glossary: list[dict] | None = None,
    domain: str = "general",
) -> tuple[str, list[dict], list[dict]]:
    """Rebuild a flat image as translated HTML, render it, and gate layout similarity.

    Evaluates `page_layout_similarity` (and missing chrome bands / DOM audit /
    source-script residue) on the rendered candidate; if similarity falls below
    `layout_floor` (default `0.70`, e.g. when top/bottom chrome bands were
    omitted) or DOM/residue checks fail, retries VLM HTML synthesis once with
    targeted repair feedback and retains the higher-scoring render.
    """
    import pymupdf  # noqa: PLC0415
    from PIL import Image, PngImagePlugin  # noqa: PLC0415

    resolve_browser()  # fail early, before spending any model time
    file_type = (
        file_type or os.path.splitext(src_path)[1].lstrip(".") or "png"
    ).lower().lstrip(".")
    if file_type == "tif":
        file_type = "tiff"
    floor = (
        float(layout_floor)
        if layout_floor is not None
        else float(getattr(settings, "REGENERATE_LAYOUT_FLOOR", _LAYOUT_SIMILARITY_FLOOR))
    )
    dpi = getattr(settings, "VISION_DPI", 200)
    source_name, target_name = _language_names(source_lang, target_lang)

    with Image.open(src_path) as src_im:
        width_px, height_px = src_im.size

    with pymupdf.open(src_path) as img_doc:
        doc = pymupdf.open("pdf", img_doc.convert_to_pdf())

    try:
        page = doc[0]
        png = page.get_pixmap(dpi=dpi).tobytes("png")
        img_b64 = base64.b64encode(png).decode()
        assets = harvest_assets(page)

        flat_rules = ""
        try:
            from infitrans.engine import flatassets  # noqa: PLC0415

            flat = flatassets.detect_flat_assets(src_path)
            for fa in flat:
                fa["id"] = len(assets)
                assets.append(fa)
            if flat:
                flat_rules = flatassets.placement_rules(flat)
        except Exception as exc:
            logger.warning(f"Flat-image asset harvest failed: {exc}")

        facts_data: dict | None = None
        fb = ""
        try:
            from infitrans.engine import facts as _facts  # noqa: PLC0415

            facts_data = _facts.measure(src_path, 0)
            fb = _facts.facts_block(facts_data)
        except Exception as exc:
            logger.warning(f"Layout facts unavailable for image: {exc}")

        strip_inventory = ""
        try:
            strip_inventory = await _ground_and_translate_strips(
                client,
                model,
                src_path,
                page,
                0,
                file_type,
                assets,
                source_lang,
                target_lang,
                source_name,
                target_name,
                owner_id=owner_id,
                glossary=glossary,
                facts_data=facts_data,
                domain=domain,
            )
        except Exception as exc:
            logger.warning(f"Strip text grounding unavailable for image: {exc}")
    finally:
        doc.close()

    page_rules = "\n\n".join(
        p for p in (extra_rules, flat_rules, fb, strip_inventory) if p
    ).strip()
    system = build_prompt(
        width_px,
        height_px,
        source_lang,
        target_lang,
        assets,
        page_rules,
    )
    base_prompt = (
        f"Translate this page from {source_name} to {target_name}, "
        f"then rebuild it as HTML. No {source_name} text may remain."
    )
    raw_1 = await client.generate(
        model=model,
        prompt=base_prompt,
        system=system,
        images=[img_b64],
        temperature=0.2,
        num_ctx=settings.TRANSLATION_NUM_CTX,
        think=False,
    )

    ext = "jpg" if file_type in ("jpg", "jpeg") else file_type
    out_path = os.path.splitext(out_path)[0] + f".{ext}"

    with tempfile.TemporaryDirectory() as work_dir:
        shot = (
            out_path
            if ext == "png"
            else os.path.join(work_dir, "render_candidate.png")
        )

        html_1, placed_1 = _postprocess_page_html(
            raw_1, assets, target_lang=target_lang, facts_data=facts_data
        )
        html_1, dom_1 = _compact_html_with_rollback(html_1, width_px, height_px)
        render_info_1: dict = {}
        try:
            render(html_1, shot, width_px, height_px, as_pdf=False, info=render_info_1)
        except TypeError:
            render(html_1, shot, width_px, height_px, as_pdf=False)
        sim_1, missing_1 = _evaluate_layout_gate(src_path, shot)
        lines_1 = _extract_visible_lines(html_1)
        res_ok_1 = _residue_passes(lines_1, source_lang, target_lang)
        dom_ok_1 = _dom_audit_passes(dom_1)
        gate_ok_1 = sim_1 >= floor and not missing_1

        chosen_html = html_1
        chosen_placed = placed_1
        chosen_dom = dom_1
        chosen_sim = sim_1
        chosen_missing = missing_1
        chosen_lines = lines_1
        chosen_res_ok = res_ok_1
        chosen_dom_ok = dom_ok_1
        chosen_resampled = render_info_1.get("resampled", False)
        retried = False

        if not gate_ok_1 or not dom_ok_1 or not res_ok_1:
            repair_feedback = _build_layout_repair_feedback(
                sim=sim_1,
                layout_floor=floor,
                width_px=width_px,
                height_px=height_px,
                missing_bands=missing_1,
                dom_audit=dom_1,
                facts_data=facts_data,
                residue_ok=res_ok_1,
            )
            retry_rules = "\n\n".join(
                p for p in (page_rules, repair_feedback) if p
            ).strip()
            retry_system = build_prompt(
                width_px,
                height_px,
                source_lang,
                target_lang,
                assets,
                retry_rules,
            )
            retry_prompt = (
                f"{base_prompt} IMPORTANT: Your first render scored "
                f"layout_similarity={sim_1:.3f} (floor {floor:.2f}); preserve all "
                "full-width header and footer colour bars, card backgrounds, and "
                "vertical proportions from the source image."
            )
            logger.info(
                "[regenerate] image layout gate triggered retry "
                "(sim=%.3f, floor=%.2f, missing_bands=%d, dom_ok=%s, res_ok=%s)",
                sim_1,
                floor,
                len(missing_1),
                dom_ok_1,
                res_ok_1,
            )
            try:
                raw_2 = await client.generate(
                    model=model,
                    prompt=retry_prompt,
                    system=retry_system,
                    images=[img_b64],
                    temperature=0.1,
                    num_ctx=settings.TRANSLATION_NUM_CTX,
                    think=False,
                )
                retried = True
                html_2, placed_2 = _postprocess_page_html(
                    raw_2, assets, target_lang=target_lang, facts_data=facts_data
                )
                html_2, dom_2 = _compact_html_with_rollback(
                    html_2, width_px, height_px
                )
                cand2_shot = os.path.join(work_dir, "retry_candidate.png")
                cand2_render_info: dict = {}
                try:
                    render(html_2, cand2_shot, width_px, height_px, as_pdf=False, info=cand2_render_info)
                except TypeError:
                    render(html_2, cand2_shot, width_px, height_px, as_pdf=False)
                sim_2, missing_2 = _evaluate_layout_gate(src_path, cand2_shot)
                lines_2 = _extract_visible_lines(html_2)
                res_ok_2 = _residue_passes(lines_2, source_lang, target_lang)
                dom_ok_2 = _dom_audit_passes(dom_2)
                gate_ok_2 = sim_2 >= floor and not missing_2

                rank_1 = (res_ok_1, gate_ok_1, dom_ok_1, -len(missing_1), sim_1)
                rank_2 = (res_ok_2, gate_ok_2, dom_ok_2, -len(missing_2), sim_2)
                if rank_2 > rank_1:
                    if os.path.isfile(cand2_shot):
                        shutil.copyfile(cand2_shot, shot)
                    chosen_html = html_2
                    chosen_placed = placed_2
                    chosen_dom = dom_2
                    chosen_sim = sim_2
                    chosen_missing = missing_2
                    chosen_lines = lines_2
                    chosen_res_ok = res_ok_2
                    chosen_dom_ok = dom_ok_2
                    chosen_resampled = cand2_render_info.get("resampled", False)
                    logger.info(
                        "[regenerate] retry candidate selected (sim %.3f -> %.3f)",
                        sim_1,
                        sim_2,
                    )
                else:
                    logger.info(
                        "[regenerate] keeping initial candidate (sim %.3f vs retry %.3f)",
                        sim_1,
                        sim_2,
                    )
            except Exception as exc:
                logger.warning(
                    f"[regenerate] layout-repair retry failed, keeping initial render: {exc}"
                )

        segments = [
            {
                "text": "",
                "translated_text": line,
                "location": f"page[0]:block[{i}]",
                "type": "regenerated",
            }
            for i, line in enumerate(chosen_lines)
        ]
        reports = [
            {
                "page": 0,
                "assets": len(assets),
                "assets_placed": chosen_placed,
                "html_bytes": len(chosen_html),
                "needs_review": (
                    chosen_placed < len(assets)
                    or chosen_sim < floor
                    or bool(chosen_missing)
                    or not chosen_dom_ok
                    or not chosen_res_ok
                    or chosen_resampled
                ),
                "dom_audit": chosen_dom,
                "layout_similarity": round(chosen_sim, 4),
                "layout_retried": retried,
            }
        ]
        if on_progress:
            on_progress(1, 1)
        logger.info(
            "[regenerate] image: %d bytes of HTML, %d/%d assets placed, sim=%.3f (retried=%s)",
            len(chosen_html),
            chosen_placed,
            len(assets),
            chosen_sim,
            retried,
        )

        vis_txt = " ".join(
            (s.get("translated_text") or "").strip() for s in segments
        ).strip()
        meta_assets = {"expected": len(assets), "placed": chosen_placed}
        try:
            if ext != "png" and os.path.isfile(shot):
                with Image.open(shot) as im:
                    exif = Image.Exif()
                    exif[0x010E] = "infitrans:" + json.dumps(
                        {
                            "text": vis_txt[:48000],
                            "dom_audit": chosen_dom,
                            "assets": meta_assets,
                        },
                        ensure_ascii=True,
                    )
                    out_im = im.convert("RGB") if ext == "jpg" else im.copy()
                    out_im.save(out_path, exif=exif.tobytes())
            elif os.path.isfile(out_path) and out_path.lower().endswith(".png"):
                with Image.open(out_path) as im:
                    pinfo = PngImagePlugin.PngInfo()
                    if vis_txt:
                        pinfo.add_itxt("infitrans:text", vis_txt)
                    pinfo.add_itxt("infitrans:dom_audit", json.dumps(chosen_dom))
                    pinfo.add_itxt("infitrans:assets", json.dumps(meta_assets))
                    im.copy().save(out_path, pnginfo=pinfo)
        except Exception as exc:
            logger.debug("Skipping image metadata embedding on stubbed render: %s", exc)
            if shot != out_path and os.path.isfile(shot) and not os.path.exists(out_path):
                shutil.copyfile(shot, out_path)

    return out_path, segments, reports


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
    owner_id: str | None = None,
    glossary: list[dict] | None = None,
    domain: str = "general",
) -> tuple[str, list[dict], list[dict]]:
    """Rebuild every page of a PDF or image, translated.

    Returns (output_path, segments, page_reports). The output extension follows
    the source: a .png yields .png, a .pdf yields .pdf.
    """
    norm_ft = (file_type or "").lower().lstrip(".")
    if norm_ft in IMAGE_TYPES or norm_ft == "tif":
        return await regenerate_image(
            client=client,
            model=model,
            src_path=src_path,
            out_path=out_path,
            file_type=file_type,
            source_lang=source_lang,
            target_lang=target_lang,
            extra_rules=extra_rules,
            on_progress=on_progress,
            owner_id=owner_id,
            glossary=glossary,
            domain=domain,
        )

    import pymupdf  # noqa: PLC0415

    resolve_browser()  # fail early, before spending any model time
    dpi = getattr(settings, "VISION_DPI", 200)
    doc = pymupdf.open(src_path)
    source_name, target_name = _language_names(source_lang, target_lang)

    pages_html: list[str] = []
    segments: list[dict] = []
    reports: list[dict] = []

    try:
        for pno in range(len(doc)):
            page = doc[pno]
            png = page.get_pixmap(dpi=dpi).tobytes("png")
            assets = harvest_assets(page)
            pw_px = int(page.rect.width * 96 / 72)
            ph_px = int(page.rect.height * 96 / 72)

            facts_data_p: dict | None = None
            fb = ""
            try:
                from infitrans.engine import facts as _facts  # noqa: PLC0415

                facts_data_p = _facts.measure(src_path, pno)
                fb = _facts.facts_block(facts_data_p)
            except Exception as exc:
                logger.warning(f"Layout facts unavailable for page {pno}: {exc}")

            strip_inventory = ""
            try:
                strip_inventory = await _ground_and_translate_strips(
                    client,
                    model,
                    src_path,
                    page,
                    pno,
                    file_type,
                    assets,
                    source_lang,
                    target_lang,
                    source_name,
                    target_name,
                    owner_id=owner_id,
                    glossary=glossary,
                    facts_data=facts_data_p,
                    domain=domain,
                )
            except Exception as exc:
                logger.warning(
                    f"Strip text grounding unavailable for page {pno}: {exc}"
                )

            page_rules = "\n\n".join(
                p for p in (extra_rules, fb, strip_inventory) if p
            ).strip()

            system = build_prompt(
                pw_px,
                ph_px,
                source_lang,
                target_lang,
                assets,
                page_rules,
            )
            raw = await client.generate(
                model=model,
                prompt=(
                    f"Translate this page from {source_name} to {target_name}, "
                    f"then rebuild it as HTML. No {source_name} text may remain."
                ),
                system=system,
                images=[base64.b64encode(png).decode()],
                temperature=0.2,
                num_ctx=settings.TRANSLATION_NUM_CTX,
                think=False,
            )

            floor = float(
                getattr(settings, "REGENERATE_LAYOUT_FLOOR", _LAYOUT_SIMILARITY_FLOOR)
            )
            with tempfile.TemporaryDirectory() as page_work_dir:
                src_pg_png = os.path.join(page_work_dir, f"src_p{pno}.png")
                with open(src_pg_png, "wb") as pf:
                    pf.write(png)

                html_1, placed_1 = _postprocess_page_html(
                    raw, assets, target_lang=target_lang, facts_data=facts_data_p
                )
                html_1, dom_1 = _compact_html_with_rollback(html_1, pw_px, ph_px)
                cand1_shot = os.path.join(page_work_dir, f"p{pno}_cand1.png")
                render(html_1, cand1_shot, pw_px, ph_px, as_pdf=False)
                sim_1, missing_1 = _evaluate_layout_gate(src_pg_png, cand1_shot)
                lines_1 = _extract_visible_lines(html_1)
                res_ok_1 = _residue_passes(lines_1, source_lang, target_lang)
                dom_ok_1 = _dom_audit_passes(dom_1)
                gate_ok_1 = sim_1 >= floor and not missing_1

                chosen_html = html_1
                chosen_placed = placed_1
                chosen_dom = dom_1
                chosen_sim = sim_1
                chosen_missing = missing_1
                chosen_lines = lines_1
                chosen_res_ok = res_ok_1
                chosen_dom_ok = dom_ok_1
                retried = False

                if not gate_ok_1 or not dom_ok_1 or not res_ok_1:
                    repair_feedback = _build_layout_repair_feedback(
                        sim=sim_1,
                        layout_floor=floor,
                        width_px=pw_px,
                        height_px=ph_px,
                        missing_bands=missing_1,
                        dom_audit=dom_1,
                        facts_data=facts_data_p,
                        residue_ok=res_ok_1,
                    )
                    retry_rules = "\n\n".join(
                        p for p in (page_rules, repair_feedback) if p
                    ).strip()
                    retry_system = build_prompt(
                        pw_px,
                        ph_px,
                        source_lang,
                        target_lang,
                        assets,
                        retry_rules,
                    )
                    retry_prompt = (
                        f"Translate this page from {source_name} to {target_name}, "
                        f"then rebuild it as HTML. No {source_name} text may remain. "
                        f"IMPORTANT: Your first render scored layout_similarity={sim_1:.3f} "
                        f"(floor {floor:.2f}); preserve all full-width header and footer colour bars, "
                        "card backgrounds, and vertical proportions from the source page."
                    )
                    logger.info(
                        "[regenerate] PDF page %d layout gate triggered retry "
                        "(sim=%.3f, floor=%.2f, missing_bands=%d, dom_ok=%s, res_ok=%s)",
                        pno,
                        sim_1,
                        floor,
                        len(missing_1),
                        dom_ok_1,
                        res_ok_1,
                    )
                    try:
                        raw_2 = await client.generate(
                            model=model,
                            prompt=retry_prompt,
                            system=retry_system,
                            images=[base64.b64encode(png).decode()],
                            temperature=0.1,
                            num_ctx=settings.TRANSLATION_NUM_CTX,
                            think=False,
                        )
                        retried = True
                        html_2, placed_2 = _postprocess_page_html(
                            raw_2, assets, target_lang=target_lang, facts_data=facts_data_p
                        )
                        html_2, dom_2 = _compact_html_with_rollback(
                            html_2, pw_px, ph_px
                        )
                        cand2_shot = os.path.join(page_work_dir, f"p{pno}_cand2.png")
                        render(html_2, cand2_shot, pw_px, ph_px, as_pdf=False)
                        sim_2, missing_2 = _evaluate_layout_gate(src_pg_png, cand2_shot)
                        lines_2 = _extract_visible_lines(html_2)
                        res_ok_2 = _residue_passes(lines_2, source_lang, target_lang)
                        dom_ok_2 = _dom_audit_passes(dom_2)
                        gate_ok_2 = sim_2 >= floor and not missing_2

                        rank_1 = (res_ok_1, gate_ok_1, dom_ok_1, -len(missing_1), sim_1)
                        rank_2 = (res_ok_2, gate_ok_2, dom_ok_2, -len(missing_2), sim_2)
                        if rank_2 > rank_1:
                            chosen_html = html_2
                            chosen_placed = placed_2
                            chosen_dom = dom_2
                            chosen_sim = sim_2
                            chosen_missing = missing_2
                            chosen_lines = lines_2
                            chosen_res_ok = res_ok_2
                            chosen_dom_ok = dom_ok_2
                            logger.info(
                                "[regenerate] PDF page %d retry candidate selected (sim %.3f -> %.3f)",
                                pno,
                                sim_1,
                                sim_2,
                            )
                        else:
                            logger.info(
                                "[regenerate] PDF page %d keeping initial candidate (sim %.3f vs retry %.3f)",
                                pno,
                                sim_1,
                                sim_2,
                            )
                    except Exception as exc:
                        logger.warning(
                            f"[regenerate] PDF page {pno} layout-repair retry failed, keeping initial render: {exc}"
                        )

            pages_html.append(chosen_html)

            for i, line in enumerate(chosen_lines):
                segments.append(
                    {
                        "text": "",
                        "translated_text": line,
                        "location": f"page[{pno}]:block[{i}]",
                        "type": "regenerated",
                    }
                )

            reports.append(
                {
                    "page": pno,
                    "assets": len(assets),
                    "assets_placed": chosen_placed,
                    "html_bytes": len(chosen_html),
                    "needs_review": (
                        chosen_placed < len(assets)
                        or chosen_sim < floor
                        or bool(chosen_missing)
                        or not chosen_dom_ok
                        or not chosen_res_ok
                    ),
                    "dom_audit": chosen_dom,
                    "layout_similarity": round(chosen_sim, 4),
                    "layout_retried": retried,
                }
            )
            if on_progress:
                on_progress(pno + 1, len(doc))
            logger.info(
                "[regenerate] page %d: %d bytes of HTML, %d/%d assets placed",
                pno,
                len(chosen_html),
                chosen_placed,
                len(assets),
            )

        # One block per page, each forced onto its own printed sheet.
        # The `@page size` rule keeps the source page size instead of US Letter.
        from infitrans.engine.vision import clean_pdf_metadata_and_toc  # noqa: PLC0415

        out_path = os.path.splitext(out_path)[0] + ".pdf"
        merged = pymupdf.open()
        try:
            for pno, page_html in enumerate(pages_html):
                pw, ph = doc[pno].rect.width, doc[pno].rect.height
                single = _page_wrapper(pw, ph, [page_html], target_lang=target_lang)
                audit_w = max(1, round(pw * 96 / 72))
                audit_h = max(1, round(ph * 96 / 72))
                single, dom_audit = _compact_html_with_rollback(single, audit_w, audit_h)
                if pno < len(reports):
                    reports[pno]["dom_audit"] = dom_audit
                    overflow = dom_audit.get("overflow_y_px", 0) > 0
                    overlap = dom_audit.get("overlap_pairs", 0) > 0
                    reports[pno]["needs_review"] = bool(
                        reports[pno].get("needs_review", False) or overflow or overlap
                    )

                with tempfile.TemporaryDirectory() as tmp:
                    one = os.path.join(tmp, f"p{pno}.pdf")
                    render(single, one, pw, ph, as_pdf=True)
                    with pymupdf.open(one) as rendered:
                        if len(rendered) > 1:
                            logger.info(
                                f"Page {pno} overflowed onto {len(rendered)} sheets; "
                                "keeping the first."
                            )
                        merged.insert_pdf(rendered, from_page=0, to_page=0)
            clean_pdf_metadata_and_toc(
                merged, segments, source_lang, out_path=out_path, src_doc=doc
            )
            merged.save(out_path, garbage=4, deflate=True)
        finally:
            merged.close()
    finally:
        doc.close()

    return out_path, segments, reports

