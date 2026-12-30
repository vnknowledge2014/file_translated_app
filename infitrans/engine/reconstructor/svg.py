"""Deterministic native SVG extraction and reconstruction (pure lxml, zero new deps).

Preserves all paths, shapes, groups, transforms, gradients, filters, styles,
and scripts bit-exact. Extracts and translates visible `<text>` / `<tspan>`
labels and applies container-aware `font-size` scaling, `textLength` /
`lengthAdjust="spacingAndGlyphs"`, or optional `<tspan>` wrapping when
translated labels expand past their original/container bounds.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any

from lxml import etree

from infitrans.config import settings
from infitrans.utils.safe_xml import (
    MAX_XML_BYTES,
    UnsafeXMLError,
    _detect_multibyte_xml_encoding,
)

from .epub import _append_safe_font_fallbacks, _is_cjk_lang
from ._common import build_translation_map
from ..font_metrics import measure_text_width_pt

logger = logging.getLogger(__name__)

SVG_NS = "http://www.w3.org/2000/svg"
_SKIP_TAGS: frozenset[str] = frozenset({"script", "style", "metadata", "desc", "title"})
_DANGEROUS_DECL_RE = re.compile(
    r"<!\s*(?:ENTITY|ATTLIST|NOTATION)\b|<!\s*DOCTYPE[^<>]*\[",
    re.IGNORECASE,
)
_FONT_SIZE_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*(px|pt|em|rem|%)?\s*$", re.I)
_CSS_DECL_RE = re.compile(r"([a-zA-Z-]+)\s*:\s*([^;]+)")
_CSS_RULE_RE = re.compile(r"([^{}]+)\{([^{}]+)\}")
_SVG_XML_DECL_RE = re.compile(r"^\s*<\?xml\b", re.IGNORECASE)
_SVG_XML_ENC_RE = re.compile(
    r'<\?xml\b[^?]*?\bencoding\s*=\s*["\']([^"\']+)["\']', re.IGNORECASE
)
_SVG_DOCTYPE_RE = re.compile(r"<!DOCTYPE\s+svg\b[^>]*>", re.IGNORECASE)
_SVG_EXTERNAL_DTD_RE = re.compile(r"\b(?:SYSTEM|PUBLIC)\b", re.IGNORECASE)


def _read_bounded_bytes(file_path: str, origin: str = "svg") -> bytes:
    with open(file_path, "rb") as f:
        raw = f.read(MAX_XML_BYTES + 1)
    if len(raw) > MAX_XML_BYTES:
        raise UnsafeXMLError(
            f"{origin}: SVG payload exceeds {MAX_XML_BYTES} byte limit"
        )
    return raw


def _decode_svg_for_inspection(raw: bytes) -> str:
    """Decode XML bytes using BOM, multibyte sniffing, or XML declaration."""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8", errors="replace")
    mb_enc = _detect_multibyte_xml_encoding(raw)
    if mb_enc is not None:
        text = raw.decode(mb_enc, errors="replace")
        return text[1:] if text.startswith("\ufeff") else text
    head_ascii = raw[:512].decode("ascii", errors="ignore")
    m_enc = _SVG_XML_ENC_RE.search(head_ascii)
    if m_enc:
        declared = m_enc.group(1).strip()
        try:
            return raw.decode(declared, errors="replace")
        except LookupError:
            pass
    return raw.decode("utf-8", errors="replace")


def _local_name(tag: object) -> str:
    if not isinstance(tag, str):
        return ""
    if "}" in tag:
        return tag.rsplit("}", 1)[1].lower()
    return tag.lower()


def _safe_parse_svg(raw: bytes, origin: str = "svg") -> etree._Element:
    if len(raw) > MAX_XML_BYTES:
        raise UnsafeXMLError(
            f"{origin}: SVG payload is {len(raw)} bytes, exceeding {MAX_XML_BYTES} limit"
        )
    sample = _decode_svg_for_inspection(raw)
    if _DANGEROUS_DECL_RE.search(sample):
        raise UnsafeXMLError(f"{origin}: forbidden DTD/ENTITY declaration detected")
    parser = etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        dtd_validation=False,
        load_dtd=False,
        huge_tree=False,
        remove_comments=False,
        remove_pis=False,
    )
    return etree.fromstring(raw, parser=parser)


def _parse_style_map(style_str: str | None) -> dict[str, str]:
    out: dict[str, str] = {}
    if not style_str:
        return out
    for m in _CSS_DECL_RE.finditer(style_str):
        out[m.group(1).strip().lower()] = m.group(2).strip()
    return out


def _serialize_style_map(style_map: dict[str, str]) -> str:
    return "; ".join(f"{k}: {v}" for k, v in style_map.items())


def _extract_svg_css_rules(root: etree._Element) -> dict[str, dict[str, str]]:
    """Collect simple class/tag/id style declarations from `<style>` blocks."""
    rules: dict[str, dict[str, str]] = {}
    for el in root.iter():
        if _local_name(el.tag) != "style" or not el.text:
            continue
        cleaned = re.sub(r"/\*.*?\*/", "", el.text, flags=re.DOTALL)
        for m in _CSS_RULE_RE.finditer(cleaned):
            selectors = m.group(1).strip()
            decls = _parse_style_map(m.group(2))
            for sel in selectors.split(","):
                s = sel.strip()
                if s:
                    rules.setdefault(s, {}).update(decls)
    return rules


def _parse_float(val: str | None) -> float | None:
    if not val:
        return None
    m = _FONT_SIZE_RE.match(val.strip().split()[0])
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def _get_effective_text_props(
    el: etree._Element,
    css_rules: dict[str, dict[str, str]],
) -> tuple[float, str, bool]:
    """Return `(font_size_user_units, font_family, is_bold)` walking ancestors."""
    chain: list[etree._Element] = []
    cur: etree._Element | None = el
    while cur is not None:
        chain.append(cur)
        cur = cur.getparent()
    chain.reverse()

    font_size = 16.0
    font_family = "Arial"
    bold = False

    def _apply_decls(d: dict[str, str]) -> None:
        nonlocal font_size, font_family, bold
        fs = d.get("font-size")
        if fs:
            m = _FONT_SIZE_RE.match(fs)
            if m:
                num = float(m.group(1))
                unit = (m.group(2) or "px").lower()
                if unit == "pt":
                    font_size = num * (96.0 / 72.0)
                elif unit in ("em", "rem"):
                    font_size = font_size * num
                elif unit == "%":
                    font_size = font_size * (num / 100.0)
                else:
                    font_size = num
        ff = d.get("font-family")
        if ff:
            font_family = ff.split(",")[0].strip().strip("'\"") or font_family
        fw = (d.get("font-weight") or "").strip().lower()
        if fw in ("bold", "bolder", "600", "700", "800", "900"):
            bold = True
        elif fw in ("normal", "lighter", "400", "300"):
            bold = False

    for node in chain:
        ln = _local_name(node.tag)
        if ln in css_rules:
            _apply_decls(css_rules[ln])
        cls_attr = (node.get("class") or "").strip()
        if cls_attr:
            for cls in cls_attr.split():
                if f".{cls}" in css_rules:
                    _apply_decls(css_rules[f".{cls}"])
        el_id = (node.get("id") or "").strip()
        if el_id and f"#{el_id}" in css_rules:
            _apply_decls(css_rules[f"#{el_id}"])
        attr_decls: dict[str, str] = {}
        for k in ("font-size", "font-family", "font-weight"):
            v = node.get(k)
            if v:
                attr_decls[k] = v
        _apply_decls(attr_decls)
        _apply_decls(_parse_style_map(node.get("style")))

    return max(1.0, font_size), font_family, bold


def _set_font_size(el: etree._Element, new_size: float) -> None:
    size_str = f"{round(new_size, 2):g}"
    style_map = _parse_style_map(el.get("style"))
    if "font-size" in style_map:
        m = _FONT_SIZE_RE.match(style_map["font-size"])
        unit = (m.group(2) or "px") if m else ""
        style_map["font-size"] = f"{size_str}{unit}"
        el.set("style", _serialize_style_map(style_map))
    else:
        el.set("font-size", size_str)


def _measure_svg_text_width(text: str, font_size: float, font_family: str, bold: bool) -> float:
    # Convert SVG px user units (96 dpi) to pt (72 dpi) for FreeType advance, then back.
    pt_size = font_size * (72.0 / 96.0)
    w_pt = measure_text_width_pt(text, font_name=font_family, font_pt=pt_size, bold=bold)
    return w_pt * (96.0 / 72.0)


def _estimate_container_bounds(
    text_el: etree._Element,
    root: etree._Element,
) -> tuple[float | None, float | None]:
    """Infer `(max_width, max_height)` in user units from sibling `<rect>` or root `viewBox`."""
    parent = text_el.getparent()
    tx = _parse_float(text_el.get("x"))
    ty = _parse_float(text_el.get("y"))
    anchor = (text_el.get("text-anchor") or "start").strip().lower()

    if parent is not None and tx is not None and ty is not None:
        best_area: float | None = None
        best_bounds: tuple[float | None, float | None] = (None, None)
        for sib in parent:
            if _local_name(sib.tag) != "rect":
                continue
            rx = _parse_float(sib.get("x")) or 0.0
            ry = _parse_float(sib.get("y")) or 0.0
            rw = _parse_float(sib.get("width")) or 0.0
            rh = _parse_float(sib.get("height")) or 0.0
            if rw <= 0 or rh <= 0:
                continue
            if rx - 2.0 <= tx <= rx + rw + 2.0 and ry - 2.0 <= ty <= ry + rh + 2.0:
                area = rw * rh
                if best_area is None or area < best_area:
                    best_area = area
                    if anchor == "middle":
                        half_space = min(tx - rx, (rx + rw) - tx)
                        avail_w = max(8.0, 2.0 * half_space - 6.0)
                    elif anchor == "end":
                        avail_w = max(8.0, (tx - rx) - 6.0)
                    else:
                        avail_w = max(8.0, (rx + rw - tx) - 6.0)
                    best_bounds = (avail_w, max(8.0, rh - 4.0))
        if best_bounds[0] is not None:
            return best_bounds

    # Fall back to root viewBox (case-insensitive for lxml_html inline SVGs) / width
    vb = (root.get("viewBox") or root.get("viewbox") or "").strip()
    vb_parts = re.split(r"[\s,]+", vb) if vb else []
    root_w: float | None = None
    root_x = 0.0
    if len(vb_parts) == 4:
        try:
            root_x = float(vb_parts[0])
            root_w = float(vb_parts[2])
        except ValueError:
            root_w = None
    if root_w is None:
        root_w = _parse_float(root.get("width"))
    if root_w is not None and root_w > 0:
        if tx is not None:
            if anchor == "middle":
                avail = 2.0 * min(tx - root_x, root_x + root_w - tx) - 8.0
            elif anchor == "end":
                avail = (tx - root_x) - 8.0
            else:
                avail = (root_x + root_w - tx) - 8.0
            return (max(8.0, avail), None)
        return (max(8.0, root_w - 8.0), None)
    return (None, None)


def _has_translatable_svg_text(text: str) -> bool:
    s = (text or "").strip()
    if not s:
        return False
    return any(ch.isalpha() for ch in s)


def _is_inside_skipped_svg_subtree(el: etree._Element) -> bool:
    cur: etree._Element | None = el
    while cur is not None:
        if _local_name(cur.tag) in _SKIP_TAGS:
            return True
        cur = cur.getparent()
    return False


def _wrap_text_lines(
    text: str,
    max_w: float,
    font_size: float,
    font_family: str,
    bold: bool,
) -> list[str]:
    words = text.split()
    if len(words) <= 1:
        return [text]
    lines: list[str] = []
    cur = words[0]
    for word in words[1:]:
        cand = f"{cur} {word}"
        if _measure_svg_text_width(cand, font_size, font_family, bold) <= max_w:
            cur = cand
        else:
            lines.append(cur)
            cur = word
    lines.append(cur)
    return lines


def _autofit_svg_text_element(
    el: etree._Element,
    old_text: str,
    new_text: str,
    root: etree._Element,
    css_rules: dict[str, dict[str, str]],
    *,
    is_tspan: bool = False,
) -> None:
    """Scale `font-size`, attach `textLength`/`lengthAdjust`, or wrap `<tspan>` when expanded."""
    if not new_text.strip() or new_text.strip() == old_text.strip():
        return
    font_size, font_family, bold = _get_effective_text_props(el, css_rules)
    orig_w = _measure_svg_text_width(old_text.strip(), font_size, font_family, bold)
    new_w = _measure_svg_text_width(new_text.strip(), font_size, font_family, bold)
    if new_w <= orig_w * 1.08 or new_w <= 0:
        return

    container_w, container_h = _estimate_container_bounds(
        el.getparent() if is_tspan and el.getparent() is not None else el,
        root,
    )
    target_w = orig_w
    if container_w is not None:
        if new_w <= container_w:
            # Plenty of container headroom — keep natural spacing untouched.
            return
        target_w = max(orig_w, container_w)

    ratio = new_w / max(1.0, target_w)
    if ratio <= 1.02:
        return

    # Optional container-aware wrapping for plain `<text>` with spare vertical height.
    if (
        not is_tspan
        and len(el) == 0
        and container_w is not None
        and container_h is not None
        and " " in new_text.strip()
        and ratio > 1.42
        and container_h >= font_size * 2.5
    ):
        wrapped = _wrap_text_lines(new_text.strip(), container_w, font_size, font_family, bold)
        max_lines = max(1, int(container_h // (font_size * 1.25)))
        if 1 < len(wrapped) <= max_lines:
            x_attr = el.get("x") or "0"
            el.text = None
            ns_prefix = f"{{{SVG_NS}}}" if el.tag.startswith("{") else ""
            for idx, line in enumerate(wrapped):
                ts = etree.SubElement(el, f"{ns_prefix}tspan")
                ts.set("x", x_attr)
                if idx > 0:
                    ts.set("dy", f"{round(font_size * 1.2, 2):g}")
                ts.text = line
            return

    if ratio <= 1.35:
        el.set("textLength", f"{target_w:.1f}")
        el.set("lengthAdjust", "spacingAndGlyphs")
    else:
        scale = max(0.62, 1.0 / ratio)
        new_fs = max(6.0, font_size * scale)
        _set_font_size(el, new_fs)
        scaled_w = _measure_svg_text_width(new_text.strip(), new_fs, font_family, bold)
        if scaled_w > target_w * 1.03:
            el.set("textLength", f"{target_w:.1f}")
            el.set("lengthAdjust", "spacingAndGlyphs")


def _plan_svg_text_slots(root: etree._Element, origin: str = "svg") -> list[dict[str, Any]]:
    """Collect deterministic editable text slots from `<text>` and `<tspan>` nodes.

    Handles both direct `.text` and mixed-content `.tail` runs inside `<text>` while
    skipping `<script>`, `<style>`, `<metadata>`, `<desc>`, and `<title>`.
    """
    slots: list[dict[str, Any]] = []
    idx = 0
    for el in root.iter():
        ln = _local_name(el.tag)
        if ln not in ("text", "tspan"):
            continue
        if _is_inside_skipped_svg_subtree(el):
            continue
        if el.text and el.text.strip():
            raw = el.text
            lead = raw[: len(raw) - len(raw.lstrip())]
            trail = raw[len(raw.rstrip()) :]
            core = raw.strip()
            slots.append(
                {
                    "el": el,
                    "attr": "text",
                    "core": core,
                    "lead": lead,
                    "trail": trail,
                    "location": f"{origin}:svg_text[{idx}]",
                    "is_tspan": ln == "tspan",
                }
            )
            idx += 1
        if ln == "tspan" and el.tail and el.tail.strip():
            raw = el.tail
            lead = raw[: len(raw) - len(raw.lstrip())]
            trail = raw[len(raw.rstrip()) :]
            core = raw.strip()
            slots.append(
                {
                    "el": el,
                    "attr": "tail",
                    "core": core,
                    "lead": lead,
                    "trail": trail,
                    "location": f"{origin}:svg_text[{idx}]",
                    "is_tspan": True,
                }
            )
            idx += 1
    return slots


def _patch_svg_font_fallbacks(root: etree._Element, eff_target_lang: str) -> None:
    if _is_cjk_lang(eff_target_lang):
        return
    for el in root.iter():
        ln = _local_name(el.tag)
        if ln == "style" and el.text:
            updated = _append_safe_font_fallbacks(el.text, eff_target_lang)
            if updated != el.text:
                el.text = updated
        style_attr = el.get("style")
        if style_attr and "font-family" in style_attr.lower():
            updated = _append_safe_font_fallbacks(style_attr, eff_target_lang)
            if updated != style_attr:
                el.set("style", updated)
        ff = el.get("font-family")
        if ff:
            wrapped = f"font-family: {ff}"
            updated = _append_safe_font_fallbacks(wrapped, eff_target_lang)
            if updated != wrapped:
                el.set("font-family", updated.split(":", 1)[1].strip())


def extract_svg(file_path: str) -> list[dict]:
    """Extract translatable `<text>`/`<tspan>` segments from a standalone `.svg` file."""
    raw = _read_bounded_bytes(file_path, file_path)
    root = _safe_parse_svg(raw, file_path)
    segments: list[dict] = []
    for slot in _plan_svg_text_slots(root, origin=os.path.basename(file_path)):
        if _has_translatable_svg_text(slot["core"]):
            segments.append(
                {
                    "text": slot["core"],
                    "location": slot["location"],
                    "type": "svg_text",
                }
            )
    logger.info(f"SVG extraction: {len(segments)} segments from {file_path}")
    return segments


def reconstruct_svg(
    file_path: str,
    segments: list[dict],
    output_path: str,
    target_lang: str | None = None,
) -> str:
    """Reconstruct a standalone `.svg` file preserving all vector artwork bit-exact."""
    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    raw = _read_bounded_bytes(file_path, file_path)

    decoded_head = _decode_svg_for_inspection(raw[:2048])
    has_xml_decl = bool(_SVG_XML_DECL_RE.match(decoded_head))
    m_doctype = _SVG_DOCTYPE_RE.search(decoded_head)
    doctype_bytes = b""
    if m_doctype and not _SVG_EXTERNAL_DTD_RE.search(m_doctype.group(0)):
        doctype_bytes = (m_doctype.group(0) + "\n").encode("utf-8")

    root = _safe_parse_svg(raw, file_path)
    css_rules = _extract_svg_css_rules(root)
    eff_target_lang = target_lang or getattr(settings, "TARGET_LANG", "vi")

    loc_map: dict[str, str] = {}
    for seg in segments:
        loc = (seg.get("location") or "").strip()
        trans = (seg.get("translated_text") or "").strip()
        if loc and trans:
            loc_map[loc] = trans
    tmap = build_translation_map(segments)

    slots = _plan_svg_text_slots(root, origin=os.path.basename(file_path))
    replaced = 0
    for slot in slots:
        old_core = slot["core"]
        new_core = loc_map.get(slot["location"]) or tmap.get(old_core)
        if not new_core or new_core == old_core:
            continue
        el = slot["el"]
        if slot["attr"] == "text":
            el.text = f"{slot['lead']}{new_core}{slot['trail']}"
            _autofit_svg_text_element(
                el, old_core, new_core, root, css_rules, is_tspan=slot["is_tspan"]
            )
        else:
            el.tail = f"{slot['lead']}{new_core}{slot['trail']}"
        replaced += 1

    _patch_svg_font_fallbacks(root, eff_target_lang)

    if target_lang and "lang" in root.attrib:
        root.set("lang", target_lang.strip())

    serialized = etree.tostring(
        root,
        encoding="utf-8",
        xml_declaration=False,
        pretty_print=False,
    )
    prefix = b'<?xml version="1.0" encoding="UTF-8"?>\n' if has_xml_decl else b""
    with open(output_path, "wb") as f:
        f.write(prefix + doctype_bytes + serialized)

    logger.info(f"SVG reconstruction: {replaced} replacements → {output_path}")
    return output_path
