"""Deterministic native HTML/HTM extraction and reconstruction (pure lxml).

Preserves full DOM structure, CSS, scripts, styles, and element attributes.
Skips `<script>`, `<style>`, `<code>`, `<pre>`, `<noscript>`, `<template>`, and
`<math>` subtrees while also extracting and auto-fitting inline `<svg><text>`
labels. Injects target-script safe fallback font stacks and scoped overflow
guards for fixed-width containers.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any

from lxml import etree, html as lxml_html

from infitrans.config import settings
from infitrans.utils.safe_xml import (
    MAX_XML_BYTES,
    UnsafeXMLError,
    _detect_multibyte_xml_encoding,
)

from .epub import _append_safe_font_fallbacks, _is_cjk_lang
from .svg import (
    _autofit_svg_text_element,
    _extract_svg_css_rules,
    _has_translatable_svg_text,
    _plan_svg_text_slots,
)
from ._common import build_translation_map

logger = logging.getLogger(__name__)

_SKIP_HTML_TAGS: frozenset[str] = frozenset(
    {
        "script",
        "style",
        "code",
        "pre",
        "noscript",
        "template",
        "math",
        "svg",
        "textarea",
    }
)
_BLOCK_HTML_TAGS: frozenset[str] = frozenset(
    {
        "html",
        "head",
        "body",
        "div",
        "section",
        "article",
        "aside",
        "header",
        "footer",
        "nav",
        "main",
        "p",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "ul",
        "ol",
        "li",
        "dl",
        "dt",
        "dd",
        "table",
        "thead",
        "tbody",
        "tfoot",
        "tr",
        "td",
        "th",
        "caption",
        "blockquote",
        "figcaption",
        "figure",
        "form",
        "fieldset",
        "legend",
        "button",
        "label",
        "option",
        "summary",
        "details",
        "address",
    }
)
_DANGEROUS_DOCTYPE_RE = re.compile(r"\[|\b(?:SYSTEM|PUBLIC)\b", re.IGNORECASE)
_META_CHARSET_RE = re.compile(
    r'<meta\b[^>]*\bcharset\s*=\s*["\']?\s*([A-Za-z0-9._-]+)',
    re.IGNORECASE,
)
_META_HTTP_EQUIV_CHARSET_RE = re.compile(
    r'<meta\b[^>]*http-equiv\s*=\s*["\']?content-type["\']?[^>]*\bcontent\s*=\s*["\'][^"\']*charset\s*=\s*([A-Za-z0-9._-]+)',
    re.IGNORECASE,
)
_FIXED_WIDTH_PX_RE = re.compile(r"\b(?:max-)?width\s*:\s*\d+(?:\.\d+)?px\b", re.IGNORECASE)
_GUARD_STYLE_ID = "infitrans-html-layout-guard"
_INLINE_HTML_TAGS: frozenset[str] = frozenset(
    {
        "a",
        "abbr",
        "b",
        "bdi",
        "bdo",
        "cite",
        "code",
        "del",
        "dfn",
        "em",
        "font",
        "i",
        "ins",
        "kbd",
        "label",
        "mark",
        "q",
        "s",
        "samp",
        "small",
        "span",
        "strong",
        "sub",
        "sup",
        "time",
        "u",
        "var",
    }
)
_CLOSING_PUNCT = frozenset(".,;:!?)]}»”’\"'")
_OPENING_PUNCT = frozenset("([{«“‘\"'/$¥€£")


def _read_bounded_bytes(file_path: str, origin: str = "html") -> bytes:
    with open(file_path, "rb") as f:
        raw = f.read(MAX_XML_BYTES + 1)
    if len(raw) > MAX_XML_BYTES:
        raise UnsafeXMLError(
            f"{origin}: HTML payload exceeds {MAX_XML_BYTES} byte limit"
        )
    return raw


def _normalize_charset(name: str) -> str:
    low = name.strip().lower().replace("_", "-")
    if low in ("shift-jis", "sjis", "x-sjis", "ms932", "windows-31j", "cp932"):
        return "cp932"
    return low


def _decode_html_bytes(raw: bytes) -> str:
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8", errors="replace")
    mb_enc = _detect_multibyte_xml_encoding(raw)
    if mb_enc is not None:
        text = raw.decode(mb_enc, errors="replace")
        return text[1:] if text.startswith("\ufeff") else text
    head_ascii = raw[:4096].decode("ascii", errors="ignore")
    m_cs = _META_CHARSET_RE.search(head_ascii) or _META_HTTP_EQUIV_CHARSET_RE.search(head_ascii)
    if m_cs:
        codec = _normalize_charset(m_cs.group(1))
        try:
            return raw.decode(codec, errors="replace")
        except LookupError:
            pass
    try:
        return raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="replace")


def _local_name(tag: object) -> str:
    if not isinstance(tag, str):
        return ""
    if "}" in tag:
        return tag.rsplit("}", 1)[1].lower()
    return tag.lower()


def _strip_leading_doctype(text: str) -> tuple[str, bytes]:
    """Strip optional `<?xml ...?>` & leading `<!DOCTYPE ...>` (comment-, quote-, & bracket-aware).

    Preserves leading `<!-- ... -->` comments, strips XML declarations (so `lxml_html`
    never mis-parses Unicode `str` input), ignores quotes/brackets inside subset comments,
    and strips external `SYSTEM`/`PUBLIC` or internal-subset `[...]` declarations completely.
    """
    pos = 0
    n = len(text)
    removed_spans: list[tuple[int, int]] = []
    doctype_found = False
    safe_dt = b""

    while pos < n:
        while pos < n and text[pos].isspace():
            pos += 1
        if text.startswith("<!--", pos):
            end_c = text.find("-->", pos + 4)
            if end_c == -1:
                break
            pos = end_c + 3
            continue
        if text[pos : pos + 5].lower() == "<?xml":
            end_pi = text.find("?>", pos + 5)
            if end_pi == -1:
                removed_spans.append((pos, n))
                pos = n
                break
            removed_spans.append((pos, end_pi + 2))
            pos = end_pi + 2
            continue
        if text[pos : pos + 9].lower() == "<!doctype":
            start = pos
            pos += 9
            quote: str | None = None
            bracket_depth = 0
            closed = False
            while pos < n:
                if quote is None and text.startswith("<!--", pos):
                    end_sc = text.find("-->", pos + 4)
                    if end_sc == -1:
                        pos = n
                        break
                    pos = end_sc + 3
                    continue
                ch = text[pos]
                if quote is not None:
                    if ch == quote:
                        quote = None
                elif ch in ('"', "'"):
                    quote = ch
                elif ch == "[":
                    bracket_depth += 1
                elif ch == "]":
                    if bracket_depth > 0:
                        bracket_depth -= 1
                elif ch == ">" and bracket_depth == 0:
                    end = pos + 1
                    raw_dt = text[start:end]
                    removed_spans.append((start, end))
                    if not _DANGEROUS_DOCTYPE_RE.search(raw_dt):
                        safe_dt = b"<!DOCTYPE html>\n"
                    doctype_found = True
                    closed = True
                    break
                pos += 1
            if not closed:
                removed_spans.append((start, n))
            break
        break

    if not removed_spans:
        return text, b""

    parts: list[str] = []
    cursor = 0
    for rs, re_end in removed_spans:
        parts.append(text[cursor:rs])
        cursor = re_end
    parts.append(text[cursor:])
    return "".join(parts), (safe_dt if doctype_found else b"")


def _parse_html_bytes(raw: bytes, origin: str = "html") -> tuple[etree._Element, bytes]:
    if len(raw) > MAX_XML_BYTES:
        raise UnsafeXMLError(
            f"{origin}: HTML payload is {len(raw)} bytes, exceeding {MAX_XML_BYTES} limit"
        )
    text = _decode_html_bytes(raw)
    cleaned_text, doctype = _strip_leading_doctype(text)
    parser = lxml_html.HTMLParser(encoding="utf-8", remove_comments=False, remove_pis=False)
    root = lxml_html.document_fromstring(cleaned_text, parser=parser)
    return root, doctype


def _is_translatable_html_text(text: str) -> bool:
    s = (text or "").strip()
    if not s:
        return False
    return any(ch.isalpha() for ch in s)


def _plan_html_slots(root: etree._Element, origin: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Collect deterministic editable text slots for HTML prose + inline `<svg>` nodes."""
    text_slots: list[dict[str, Any]] = []
    svg_slots: list[dict[str, Any]] = []
    idx = 0

    def _emit_slot(el: etree._Element, attr: str, raw: str, seg_type: str) -> None:
        nonlocal idx
        if not raw or not raw.strip():
            return
        lead = raw[: len(raw) - len(raw.lstrip())]
        trail = raw[len(raw.rstrip()) :]
        core = raw.strip()
        text_slots.append(
            {
                "el": el,
                "attr": attr,
                "core": core,
                "lead": lead,
                "trail": trail,
                "location": f"{origin}:html[{idx}]",
                "type": seg_type,
            }
        )
        idx += 1

    def _walk(el: etree._Element, seg_type: str, svg_counter: list[int]) -> None:
        ln = _local_name(el.tag)
        if not ln:
            return
        if ln == "svg":
            s_idx = svg_counter[0]
            svg_counter[0] += 1
            s_origin = f"{origin}:svg[{s_idx}]"
            for s_slot in _plan_svg_text_slots(el, origin=s_origin):
                s_slot["svg_root"] = el
                svg_slots.append(s_slot)
            return
        if ln in _SKIP_HTML_TAGS:
            return

        cur_type = seg_type
        if ln == "title":
            cur_type = "metadata"
        elif ln in ("h1", "h2", "h3", "h4", "h5", "h6"):
            cur_type = "heading"
        elif ln in ("td", "th", "caption"):
            cur_type = "table_cell"

        if el.text:
            _emit_slot(el, "text", el.text, cur_type)
        for child in el:
            child_ln = _local_name(child.tag)
            if child_ln:
                _walk(child, cur_type, svg_counter)
            if child.tail:
                _emit_slot(child, "tail", child.tail, cur_type)

    svg_counter = [0]
    head = root.find("head")
    if head is not None:
        for child in head:
            if _local_name(child.tag) == "title":
                _walk(child, "metadata", svg_counter)
    body = root.find("body")
    if body is not None:
        _walk(body, "body", svg_counter)
    else:
        _walk(root, "body", svg_counter)

    return text_slots, svg_slots


def _has_fixed_width_layout(root: etree._Element) -> bool:
    for el in root.iter():
        ln = _local_name(el.tag)
        if ln == "style" and el.text and _FIXED_WIDTH_PX_RE.search(el.text):
            return True
        style_attr = el.get("style")
        if style_attr and _FIXED_WIDTH_PX_RE.search(style_attr):
            return True
    return False


def _inject_html_guards(root: etree._Element, eff_target_lang: str) -> None:
    """Append safe fallback font stacks and scoped overflow guards for fixed-width containers."""
    if not _is_cjk_lang(eff_target_lang):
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

    if not _has_fixed_width_layout(root):
        return

    # Guard inline fixed-width containers directly and add a single scoped <style> rule.
    for el in root.iter():
        if _local_name(el.tag) in _SKIP_HTML_TAGS:
            continue
        style_attr = el.get("style") or ""
        if _FIXED_WIDTH_PX_RE.search(style_attr):
            lower = style_attr.lower()
            extras: list[str] = []
            if "overflow-wrap" not in lower:
                extras.append("overflow-wrap: break-word")
            if "word-wrap" not in lower:
                extras.append("word-wrap: break-word")
            if extras:
                sep = "" if (not style_attr.strip() or style_attr.rstrip().endswith(";")) else "; "
                el.set("style", f"{style_attr.rstrip()}{sep}{'; '.join(extras)};")

    head = root.find("head")
    if head is None:
        return
    if any(el.get("id") == _GUARD_STYLE_ID for el in head.findall("style")):
        return
    guard_el = etree.SubElement(head, "style", {"id": _GUARD_STYLE_ID})
    guard_el.text = (
        "[data-infitrans-guard], body, main, article, section, div, p, td, th, li "
        "{ overflow-wrap: break-word; min-width: 0; }"
    )


def _rewrite_meta_charset_utf8(root: etree._Element) -> None:
    head = root.find("head")
    if head is None:
        return
    for el in head.iter():
        if _local_name(el.tag) != "meta":
            continue
        if el.get("charset") is not None:
            el.set("charset", "utf-8")
        http_eq = (el.get("http-equiv") or "").strip().lower()
        content = el.get("content") or ""
        if http_eq == "content-type" and "charset=" in content.lower():
            el.set(
                "content",
                re.sub(r"charset\s*=\s*[A-Za-z0-9._-]+", "charset=utf-8", content, flags=re.I),
            )


def _needs_inline_space_before_child(left_text: str, child: etree._Element) -> bool:
    if _local_name(child.tag) not in _INLINE_HTML_TAGS:
        return False
    if not left_text or left_text[-1].isspace() or left_text[-1] in _OPENING_PUNCT:
        return False
    right_txt = "".join(child.itertext()).lstrip()
    if not right_txt:
        return False
    return right_txt[0].isalnum() or right_txt[0] in _OPENING_PUNCT


def _needs_inline_space_after_child(child: etree._Element, right_text: str) -> bool:
    if _local_name(child.tag) not in _INLINE_HTML_TAGS:
        return False
    if not right_text or right_text[0].isspace() or right_text[0] in _CLOSING_PUNCT:
        return False
    left_txt = "".join(child.itertext()).rstrip()
    if not left_txt:
        return False
    return left_txt[-1].isalnum() or left_txt[-1] in _CLOSING_PUNCT


def _ensure_inline_spacing(translated_els: set[int], root: etree._Element, eff_target_lang: str) -> None:
    """Restore clean spaces around translated inline tags when source had none (e.g. JP->VI)."""
    if _is_cjk_lang(eff_target_lang) or not translated_els:
        return

    subtree_memo: dict[int, bool] = {}

    def _has_translated(node: etree._Element) -> bool:
        nid = id(node)
        if nid in subtree_memo:
            return subtree_memo[nid]
        res = nid in translated_els or any(_has_translated(c) for c in node)
        subtree_memo[nid] = res
        return res

    for el in root.iter():
        if _local_name(el.tag) in _SKIP_HTML_TAGS:
            continue
        children = list(el)
        if not children:
            continue
        first_ch = children[0]
        if (
            (id(el) in translated_els or _has_translated(first_ch))
            and el.text
            and _needs_inline_space_before_child(el.text, first_ch)
        ):
            el.text = el.text + " "
        for idx, ch in enumerate(children):
            ch_tail = ch.tail or ""
            ch_changed = _has_translated(ch)
            nxt = children[idx + 1] if idx + 1 < len(children) else None
            nxt_changed = nxt is not None and _has_translated(nxt)
            if not (ch_changed or nxt_changed):
                continue
            if ch_tail:
                if _needs_inline_space_after_child(ch, ch_tail):
                    ch_tail = " " + ch_tail
                if nxt is not None and _needs_inline_space_before_child(ch_tail, nxt):
                    ch_tail = ch_tail + " "
                ch.tail = ch_tail
            elif nxt is not None and _local_name(ch.tag) in _INLINE_HTML_TAGS and _local_name(nxt.tag) in _INLINE_HTML_TAGS:
                raw_left = "".join(ch.itertext())
                if raw_left and not raw_left[-1].isspace():
                    left_end = raw_left.rstrip()
                    if left_end and _needs_inline_space_before_child(left_end, nxt):
                        ch.tail = " "


def extract_html(file_path: str) -> list[dict]:
    """Extract translatable segments from `.html` / `.htm` preserving code/scripts untouched."""
    raw = _read_bounded_bytes(file_path, file_path)
    root, _ = _parse_html_bytes(raw, file_path)
    origin = os.path.basename(file_path)
    text_slots, svg_slots = _plan_html_slots(root, origin)
    segments: list[dict] = []
    for slot in text_slots:
        if _is_translatable_html_text(slot["core"]):
            segments.append(
                {
                    "text": slot["core"],
                    "location": slot["location"],
                    "type": slot["type"],
                }
            )
    for slot in svg_slots:
        if _has_translatable_svg_text(slot["core"]):
            segments.append(
                {
                    "text": slot["core"],
                    "location": slot["location"],
                    "type": "svg_text",
                }
            )
    logger.info(f"HTML extraction: {len(segments)} segments from {file_path}")
    return segments


def reconstruct_html(
    file_path: str,
    segments: list[dict],
    output_path: str,
    target_lang: str | None = None,
) -> str:
    """Reconstruct `.html`/`.htm` preserving DOM, CSS, scripts, styles, and attributes."""
    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    raw = _read_bounded_bytes(file_path, file_path)
    root, doctype = _parse_html_bytes(raw, file_path)
    origin = os.path.basename(file_path)
    eff_target_lang = target_lang or getattr(settings, "TARGET_LANG", "vi")

    loc_map: dict[str, str] = {}
    for seg in segments:
        loc = (seg.get("location") or "").strip()
        trans = (seg.get("translated_text") or "").strip()
        if loc and trans:
            loc_map[loc] = trans
    tmap = build_translation_map(segments)

    text_slots, svg_slots = _plan_html_slots(root, origin)
    replaced = 0
    translated_els: set[int] = set()

    for slot in text_slots:
        old_core = slot["core"]
        new_core = loc_map.get(slot["location"]) or tmap.get(old_core)
        if not new_core or new_core == old_core:
            continue
        el = slot["el"]
        val = f"{slot['lead']}{new_core}{slot['trail']}"
        if slot["attr"] == "text":
            el.text = val
        else:
            el.tail = val
        translated_els.add(id(el))
        replaced += 1

    _ensure_inline_spacing(translated_els, root, eff_target_lang)
    _rewrite_meta_charset_utf8(root)

    css_cache: dict[int, dict[str, dict[str, str]]] = {}
    for slot in svg_slots:
        old_core = slot["core"]
        new_core = loc_map.get(slot["location"]) or tmap.get(old_core)
        if not new_core or new_core == old_core:
            continue
        el = slot["el"]
        svg_root = slot["svg_root"]
        if id(svg_root) not in css_cache:
            css_cache[id(svg_root)] = _extract_svg_css_rules(svg_root)
        val = f"{slot['lead']}{new_core}{slot['trail']}"
        if slot["attr"] == "text":
            el.text = val
            _autofit_svg_text_element(
                el,
                old_core,
                new_core,
                svg_root,
                css_cache[id(svg_root)],
                is_tspan=slot["is_tspan"],
            )
        else:
            el.tail = val
        replaced += 1

    if target_lang and _local_name(root.tag) == "html":
        root.set("lang", target_lang.strip())

    _inject_html_guards(root, eff_target_lang)

    body_bytes = lxml_html.tostring(root, encoding="utf-8", method="html")
    with open(output_path, "wb") as f:
        f.write(doctype + body_bytes)

    logger.info(f"HTML reconstruction: {replaced} replacements → {output_path}")
    return output_path
