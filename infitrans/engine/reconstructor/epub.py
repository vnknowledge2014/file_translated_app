"""Deterministic EPUB (EPUB 2 & EPUB 3) extraction and reconstruction engine.

Both `extract_epub` and `reconstruct_epub` share the exact same deterministic
OCF/OPF/NCX/XHTML slot planner so extraction and reconstruction can never drift.
Uses Python stdlib only (`zipfile`, `xml.etree.ElementTree`, `html.entities`,
`posixpath`, `urllib.parse`).
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
import html.entities
import logging
import os
import posixpath
import re
from typing import Any, Callable
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile

from infitrans.config import settings
from infitrans.engine.extractor import (
    _CORE_GENERATOR_BOILERPLATE_RE,
    _dedup_segments,
    _filter_non_latin_badges,
    _is_translatable,
)
from infitrans.engine.reconstructor._common import build_translation_map
from infitrans.engine.font_metrics import JP_FONT_MAP, measure_text_width_pt
from infitrans.utils.safe_xml import (
    MAX_XML_BYTES,
    UnsafeXMLError,
    _detect_multibyte_xml_encoding,
    safe_fromstring,
    safe_read_zip_member,
)

logger = logging.getLogger(__name__)

# ── XML / EPUB Namespaces ──

XHTML_NS = "http://www.w3.org/1999/xhtml"
OPF_NS = "http://www.idpf.org/2007/opf"
DC_NS = "http://purl.org/dc/elements/1.1/"
DCTERMS_NS = "http://purl.org/dc/terms/"
NCX_NS = "http://www.daisy.org/z3986/2005/ncx/"
CONTAINER_NS = "urn:oasis:names:tc:opendocument:xmlns:container"
EPUB_OPS_NS = "http://www.idpf.org/2007/ops"
XML_NS = "http://www.w3.org/XML/1998/namespace"
SVG_NS = "http://www.w3.org/2000/svg"
MATHML_NS = "http://www.w3.org/1998/Math/MathML"
XLINK_NS = "http://www.w3.org/1999/xlink"

EPUB_MIMETYPE_BYTES = b"application/epub+zip"

# ── HTML Named Character Entities (excluding the 5 built-in XML entities) ──

_XML_BUILTIN_ENTITIES: frozenset[str] = frozenset({"amp", "lt", "gt", "quot", "apos"})


def _build_html_entity_map() -> dict[str, str]:
    mapping: dict[str, str] = {}
    for name, cp in html.entities.name2codepoint.items():
        if name not in _XML_BUILTIN_ENTITIES:
            mapping[name] = f"&#{cp};"
    for raw_key, chars in html.entities.html5.items():
        if not raw_key.endswith(";"):
            continue
        name = raw_key[:-1]
        if name in _XML_BUILTIN_ENTITIES or not name:
            continue
        mapping[name] = "".join(f"&#{ord(ch)};" for ch in chars)
    return mapping


_HTML_ENTITY_MAP: dict[str, str] = _build_html_entity_map()
_NAMED_ENTITY_RE = re.compile(r"&([A-Za-z][A-Za-z0-9]{1,31});")
_COMMENT_OR_CDATA_RE = re.compile(r"(<!--.*?-->|<!\[CDATA\[.*?\]\]>)", re.DOTALL)
_XML_DECL_ENC_RE = re.compile(
    r'(<\?xml\b[^?]*?\bencoding\s*=\s*)(["\'])([^"\']+)\2',
    re.IGNORECASE,
)

# Strict security gate regexes (inspected outside comments and CDATA)
_DANGEROUS_DECL_RE = re.compile(
    r"<!\s*(?:ENTITY|ATTLIST|NOTATION)\b",
    re.IGNORECASE,
)
_ANY_DOCTYPE_RE = re.compile(r"<!\s*DOCTYPE\b", re.IGNORECASE)
_INTERNAL_SUBSET_DOCTYPE_RE = re.compile(r"<!\s*DOCTYPE[^<>]*\[", re.IGNORECASE)
_BENIGN_PROLOG_DOCTYPE_RE = re.compile(
    r"^(\s*(?:<\?xml\b[^?]*\?>\s*)*(?:<!--.*?-->\s*|<\?(?!xml\b)[^?]*\?>\s*)*)"
    r"<!DOCTYPE\s+(?:html|ncx)"
    r"(?:\s+PUBLIC\s+(?:\"[^\"<\[\]]*\"|'[^'<\[\]]*')\s+(?:\"[^\"<\[\]]*\"|'[^'<\[\]]*'))?"
    r"\s*>",
    re.IGNORECASE | re.DOTALL,
)

# ── XHTML Traversal Sets ──

_SKIP_SUBTREE_TAGS: frozenset[str] = frozenset(
    {
        "script",
        "style",
        "pre",
        "svg",
        "math",
        "audio",
        "video",
        "canvas",
        "object",
        "iframe",
    }
)

_LEAF_BLOCK_TAGS: frozenset[str] = frozenset(
    {
        "p",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "li",
        "td",
        "th",
        "blockquote",
        "figcaption",
        "dt",
        "dd",
        "caption",
        "summary",
        "address",
    }
)

_CONTAINER_BLOCK_TAGS: frozenset[str] = frozenset(
    {
        "body",
        "div",
        "section",
        "article",
        "aside",
        "header",
        "footer",
        "nav",
        "main",
        "figure",
        "details",
        "ol",
        "ul",
        "dl",
        "table",
        "thead",
        "tbody",
        "tfoot",
        "tr",
    }
)

_ALL_BLOCK_TAGS: frozenset[str] = _LEAF_BLOCK_TAGS | _CONTAINER_BLOCK_TAGS

_UNWRAPPABLE_INLINE_TAGS: frozenset[str] = frozenset(
    {
        "em",
        "strong",
        "b",
        "i",
        "u",
        "s",
        "sup",
        "sub",
        "span",
        "a",
        "code",
        "small",
        "mark",
        "cite",
        "q",
        "abbr",
        "del",
        "ins",
        "kbd",
        "var",
        "samp",
        "dfn",
        "time",
        "label",
        "font",
    }
)

_FILENAME_TITLE_RE = re.compile(
    r"^[A-Za-z0-9_./-]+\.(?:xhtml|html|htm|xml|opf|ncx)$",
    re.IGNORECASE,
)

_VERTICAL_WRITING_MODE_RE = re.compile(
    r"((?:-epub-|-webkit-|-ms-)?writing-mode)\s*:\s*vertical-(?:rl|lr)\b",
    re.IGNORECASE,
)

_CSS_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_CSS_RULE_RE = re.compile(r"([^{}]+)\{([^{}]+)\}")
_CSS_FONT_FAMILY_RE = re.compile(
    r"(?:^|[;\s])font-family\s*:\s*([^;}]+)",
    re.IGNORECASE,
)
_MONOSPACE_FONT_RE = re.compile(
    r"\b(?:monospace|ui-monospace|courier(?:\s+new)?|consolas|menlo|monaco|"
    r"fira\s*(?:code|mono)|source\s+code(?:\s+pro)?|jetbrains\s+mono|"
    r"inconsolata|ubuntu\s+mono|roboto\s+mono|sfmono(?:-regular)?|"
    r"cascadia\s+(?:code|mono)|dejavu\s+sans\s+mono|liberation\s+mono|"
    r"lucida\s+console|andale\s+mono|noto\s+sans\s+mono)\b",
    re.IGNORECASE,
)
_CSS_COMBINATOR_SPLIT_RE = re.compile(r"(?:\s+|[>+~])+")
_CSS_CLASS_TOKEN_RE = re.compile(r"\.([A-Za-z_-][A-Za-z0-9_-]*)")
_MONOSPACE_SKIP_BLOCK_TAGS: frozenset[str] = frozenset(
    {"div", "p", "td", "th", "blockquote", "li"}
)
_EXPLICIT_CODE_BLOCK_CLASS_RE = re.compile(
    r"^(?:code[-_]?block|code[-_]?box|source[-_]?code|preformatted|programlisting)$",
    re.IGNORECASE,
)
_DC_HTML_TAG_RE = re.compile(
    r"<\s*(?:div|p|br|ul|ol|li|strong|em|b|i|u|span|blockquote|h[1-6])\b[^>]*>",
    re.IGNORECASE,
)
_DEFAULT_EPUB_MAX_INLINE_TAGS = 16

_INLINE_TOKEN_RE = re.compile(r"<(tag\d+)>(.*?)</\1>|<(tag\d+)\s*/>", re.DOTALL)
_STRAY_TAG_RE = re.compile(r"</?tag\d+\s*/?>")
_CJK_LINEBREAK_JOIN_RE = re.compile(
    r"(?<=[\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uff00-\uffef])"
    r"[ \t]*\r?\n[ \t]*"
    r"(?=[\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uff00-\uffef])"
)
_INDENTED_NEWLINE_RE = re.compile(r"[ \t]*\r?\n[ \t]+|[ \t]+\r?\n[ \t]*")


def _local_name(tag: object) -> str:
    if not isinstance(tag, str):
        return ""
    if "}" in tag:
        return tag.rsplit("}", 1)[1].lower()
    if ":" in tag:
        return tag.split(":", 1)[1].lower()
    return tag.lower()


def _namespace_uri(tag: object) -> str:
    if isinstance(tag, str) and tag.startswith("{") and "}" in tag:
        return tag[1 : tag.index("}")]
    return ""


# ── 1. Safe EPUB XML Preparation ──


def _decode_xml_bytes_to_utf8_str(raw: bytes) -> str:
    """Normalize UTF-8 / UTF-8-BOM / UTF-16 / UTF-32 / declared-encoding XML to str."""
    if raw.startswith(b"\xef\xbb\xbf"):
        raw_no_bom = raw[3:]
        text = raw_no_bom.decode("utf-8", errors="strict")
        return _XML_DECL_ENC_RE.sub(r'\1"UTF-8"', text, count=1)

    mb_enc = _detect_multibyte_xml_encoding(raw)
    if mb_enc is not None:
        text = raw.decode(mb_enc, errors="strict")
        if text.startswith("\ufeff"):
            text = text[1:]
        return _XML_DECL_ENC_RE.sub(r'\1"UTF-8"', text, count=1)

    head_ascii = raw[:512].decode("ascii", errors="ignore")
    m_enc = _XML_DECL_ENC_RE.search(head_ascii)
    if m_enc:
        declared = m_enc.group(3).strip()
        try:
            text = raw.decode(declared, errors="strict")
            return _XML_DECL_ENC_RE.sub(r'\1"UTF-8"', text, count=1)
        except (LookupError, UnicodeDecodeError):
            pass

    text = raw.decode("utf-8", errors="strict")
    return _XML_DECL_ENC_RE.sub(r'\1"UTF-8"', text, count=1)


def _replace_named_html_entities(chunk: str) -> str:
    def _sub(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in _XML_BUILTIN_ENTITIES:
            return match.group(0)
        if name in _HTML_ENTITY_MAP:
            return _HTML_ENTITY_MAP[name]
        low = name.lower()
        if low not in _XML_BUILTIN_ENTITIES and low in _HTML_ENTITY_MAP:
            return _HTML_ENTITY_MAP[low]
        return match.group(0)

    return _NAMED_ENTITY_RE.sub(_sub, chunk)


def prepare_epub_xml_bytes(raw: bytes, origin: str = "epub-xml") -> bytes:
    """Prepare EPUB XML/XHTML/OPF/NCX bytes safely before `safe_fromstring`.

    Enforces a strict security gate: any `<!ENTITY`, `<!ATTLIST`, `<!NOTATION`,
    internal DTD subset `[...]`, `SYSTEM` identifier, or non-html/ncx `<!DOCTYPE>`
    is passed unmodified so `safe_fromstring(raw, origin)` raises `UnsafeXMLError`
    immediately. Strips only a single benign parameterless `<!DOCTYPE html|ncx>`
    and resolves W3C HTML named character entities outside comments/CDATA.
    """
    if len(raw) > MAX_XML_BYTES:
        raise UnsafeXMLError(
            f"{origin}: XML payload is {len(raw)} bytes, "
            f"exceeding the {MAX_XML_BYTES} byte limit"
        )

    try:
        text = _decode_xml_bytes_to_utf8_str(raw)
    except UnicodeDecodeError:
        return raw

    parts = _COMMENT_OR_CDATA_RE.split(text)
    unmasked = "".join(parts[0::2])

    # Strict Security Gate: never strip if ENTITY/ATTLIST/NOTATION or internal DTD subset appears
    if _DANGEROUS_DECL_RE.search(unmasked) or _INTERNAL_SUBSET_DOCTYPE_RE.search(unmasked):
        return raw

    doctype_hits = list(_ANY_DOCTYPE_RE.finditer(unmasked))
    if len(doctype_hits) > 1:
        return raw

    if len(doctype_hits) == 1:
        m_benign = _BENIGN_PROLOG_DOCTYPE_RE.match(text)
        if m_benign is None:
            # e.g. <!DOCTYPE html SYSTEM "...">, unknown root name, or non-prolog DOCTYPE
            return raw
        # Also verify `SYSTEM` does not appear inside the matched DOCTYPE token
        matched_doctype = text[len(m_benign.group(1)) : m_benign.end()]
        if re.search(r"\bSYSTEM\b", matched_doctype, re.IGNORECASE):
            return raw
        text = m_benign.group(1) + text[m_benign.end() :]
        parts = _COMMENT_OR_CDATA_RE.split(text)

    # Resolve HTML named entities ONLY outside <!--...--> and <![CDATA[...]]>
    resolved_parts: list[str] = []
    for idx, piece in enumerate(parts):
        if idx % 2 == 0:
            resolved_parts.append(_replace_named_html_entities(piece))
        else:
            resolved_parts.append(piece)

    return "".join(resolved_parts).encode("utf-8")


def parse_epub_xml(raw: bytes, origin: str = "epub-xml") -> ET.Element:
    """Prepare EPUB XML bytes and parse through `safe_fromstring`."""
    prepared = prepare_epub_xml_bytes(raw, origin)
    return safe_fromstring(prepared, origin)


# ── 2. OCF Container & OPF Package Discovery ──


def _is_external_href(href: str) -> bool:
    low = href.strip().lower()
    return low.startswith(("http://", "https://", "mailto:", "tel:", "data:", "javascript:"))


def resolve_epub_href(base_dir: str, raw_href: str, origin: str = "epub") -> str:
    """Resolve a manifest or container relative href safely inside the EPUB archive."""
    if not raw_href or not raw_href.strip():
        raise ValueError(f"{origin}: empty archive path reference")
    cleaned = raw_href.strip().split("#", 1)[0].split("?", 1)[0]
    unquoted = urllib.parse.unquote(cleaned)
    if not unquoted:
        raise ValueError(f"{origin}: fragment-only path reference {raw_href!r}")
    if "\x00" in unquoted or "\\" in unquoted or unquoted.startswith("/"):
        raise UnsafeXMLError(f"{origin}: unsafe archive path {raw_href!r}")
    raw_segments = unquoted.split("/")
    if ".." in raw_segments and not base_dir:
        raise UnsafeXMLError(f"{origin}: path traversal rejected in {raw_href!r}")
    joined = posixpath.join(base_dir, unquoted) if base_dir else unquoted
    norm = posixpath.normpath(joined)
    if (
        norm in ("", ".")
        or norm.startswith("/")
        or norm == ".."
        or norm.startswith("../")
        or "/../" in f"/{norm}/"
    ):
        raise UnsafeXMLError(f"{origin}: path traversal escaped archive root: {raw_href!r}")
    return norm


def extract_monospace_css_classes(css_text: str) -> set[str]:
    """Extract CSS class names whose rule block sets a monospace `font-family`."""
    if not css_text:
        return set()
    cleaned = _CSS_COMMENT_RE.sub("", css_text)
    mono_classes: set[str] = set()
    for m in _CSS_RULE_RE.finditer(cleaned):
        raw_selectors = m.group(1).rsplit(";", 1)[-1].strip()
        decl_body = m.group(2)
        if not raw_selectors or raw_selectors.startswith("@"):
            continue
        ff_matches = list(_CSS_FONT_FAMILY_RE.finditer(decl_body))
        if not ff_matches:
            continue
        last_ff = ff_matches[-1].group(1)
        if not _MONOSPACE_FONT_RE.search(last_ff):
            continue
        for sel in raw_selectors.split(","):
            sel_clean = sel.strip()
            if not sel_clean:
                continue
            parts = [p for p in _CSS_COMBINATOR_SPLIT_RE.split(sel_clean) if p]
            if not parts:
                continue
            rightmost = parts[-1].split(":", 1)[0]
            for cls_name in _CSS_CLASS_TOKEN_RE.findall(rightmost):
                mono_classes.add(cls_name)
    return mono_classes


def _is_skipped_code_block(
    el: ET.Element,
    monospace_classes: set[str] | frozenset[str] = frozenset(),
) -> bool:
    """Return True if a block/table-cell element represents a code block via CSS or style."""
    ln = _local_name(el.tag)
    if ln not in _MONOSPACE_SKIP_BLOCK_TAGS:
        return False
    cls_attr = (el.get("class") or "").strip()
    if cls_attr:
        cls_tokens = set(cls_attr.split())
        if monospace_classes and (cls_tokens & monospace_classes):
            return True
        if any(_EXPLICIT_CODE_BLOCK_CLASS_RE.match(tok) for tok in cls_tokens):
            return True
    style_attr = el.get("style") or ""
    if style_attr:
        ff_matches = list(_CSS_FONT_FAMILY_RE.finditer(style_attr))
        if ff_matches and _MONOSPACE_FONT_RE.search(ff_matches[-1].group(1)):
            return True
    return False


def _is_filename_head_title(title_txt: str, xhtml_path: str) -> bool:
    """Return True if `<head><title>` is an archive filename or Calibre extensionless stem."""
    cleaned = title_txt.strip()
    if _FILENAME_TITLE_RE.match(cleaned):
        return True
    stem = posixpath.splitext(posixpath.basename(xhtml_path))[0].strip()
    return bool(stem and cleaned.lower() == stem.lower())


def _try_parse_dc_html_fragment(raw_html: str, origin: str) -> ET.Element | None:
    """Parse an HTML fragment inside `<dc:description>` into `<dc_html_root>`, or None."""
    if not raw_html or not _DC_HTML_TAG_RE.search(raw_html):
        return None
    wrapped = f"<dc_html_root>{raw_html}</dc_html_root>".encode("utf-8")
    try:
        return parse_epub_xml(wrapped, origin)
    except (ET.ParseError, UnsafeXMLError, ValueError):
        return None


def _serialize_dc_html_fragment(frag_root: ET.Element) -> str:
    """Serialize inner markup of `<dc_html_root>` back to an HTML string for `<dc:description>`."""
    saved_map = ET._namespace_map.copy()
    try:
        ET._namespace_map[XHTML_NS] = ""
        parts: list[str] = []
        if frag_root.text:
            parts.append(frag_root.text)
        for ch in frag_root:
            parts.append(ET.tostring(ch, encoding="unicode", short_empty_elements=True))
        return "".join(parts)
    finally:
        ET._namespace_map.clear()
        ET._namespace_map.update(saved_map)


@dataclass
class ManifestItem:
    item_id: str
    href: str
    archive_path: str
    media_type: str
    properties: set[str] = field(default_factory=set)


@dataclass
class DcHtmlDescriptionPlan:
    elem: ET.Element
    base_location: str
    frag_root: ET.Element
    slots: list[EpubXhtmlSlot]


@dataclass
class EpubPackagePlan:
    opf_path: str
    opf_dir: str
    opf_root: ET.Element
    metadata_slots: list[tuple[ET.Element, str, str]]  # (elem, location, stripped_text)
    manifest_items: list[ManifestItem]
    spine_itemrefs: list[str]
    xhtml_paths: list[str]
    nav_paths: set[str]
    ncx_paths: list[str]
    css_paths: set[str]
    monospace_classes: set[str] = field(default_factory=set)
    dc_html_descriptions: list[DcHtmlDescriptionPlan] = field(default_factory=list)
    is_fixed_layout: bool = False


def _effective_epub_max_inline_tags() -> int:
    return max(settings.MAX_INLINE_TAGS, _DEFAULT_EPUB_MAX_INLINE_TAGS)


def discover_epub_package(zf: zipfile.ZipFile) -> EpubPackagePlan:
    """Discover `META-INF/container.xml`, `.opf`, manifest, spine, XHTMLs, CSS, and NCX."""
    names_set = set(zf.namelist())
    if "META-INF/container.xml" not in names_set:
        raise ValueError("Invalid EPUB: missing META-INF/container.xml")

    container_raw = safe_read_zip_member(zf, "META-INF/container.xml")
    if not container_raw or not container_raw.strip():
        raise ValueError("Invalid EPUB: empty META-INF/container.xml")

    container_root = parse_epub_xml(container_raw, "META-INF/container.xml")
    opf_full_path = ""
    for el in container_root.iter():
        if _local_name(el.tag) == "rootfile":
            fp = (el.get("full-path") or "").strip()
            if fp:
                opf_full_path = fp
                break

    if not opf_full_path:
        raise ValueError("Invalid EPUB: META-INF/container.xml has no <rootfile full-path>")

    opf_path = resolve_epub_href("", opf_full_path, "META-INF/container.xml")
    if opf_path not in names_set:
        raise ValueError(f"Invalid EPUB: OPF package not found at {opf_path!r}")

    opf_raw = safe_read_zip_member(zf, opf_path)
    opf_root = parse_epub_xml(opf_raw, opf_path)
    opf_dir = posixpath.dirname(opf_path)

    # Manifest
    manifest_items: list[ManifestItem] = []
    manifest_by_id: dict[str, ManifestItem] = {}
    for section in opf_root:
        if _local_name(section.tag) != "manifest":
            continue
        for item_el in section:
            if _local_name(item_el.tag) != "item":
                continue
            item_id = (item_el.get("id") or "").strip()
            raw_href = (item_el.get("href") or "").strip()
            media_type = (item_el.get("media-type") or "").strip().lower()
            props = set((item_el.get("properties") or "").split())
            if not raw_href or _is_external_href(raw_href):
                continue
            arc_path = resolve_epub_href(opf_dir, raw_href, opf_path)
            m_item = ManifestItem(
                item_id=item_id,
                href=raw_href,
                archive_path=arc_path,
                media_type=media_type,
                properties=props,
            )
            manifest_items.append(m_item)
            if item_id:
                manifest_by_id[item_id] = m_item

    # Spine reading order
    spine_itemrefs: list[str] = []
    spine_toc_id = ""
    is_fixed_layout = False
    for section in opf_root:
        if _local_name(section.tag) != "spine":
            continue
        spine_toc_id = (section.get("toc") or "").strip()
        for iref in section:
            if _local_name(iref.tag) == "itemref":
                idref = (iref.get("idref") or "").strip()
                if idref:
                    spine_itemrefs.append(idref)
                iref_props = (iref.get("properties") or "").lower().split()
                if "rendition:layout-pre-paginated" in iref_props:
                    is_fixed_layout = True

    def _is_xhtml_item(m: ManifestItem) -> bool:
        if m.media_type in {"application/xhtml+xml", "text/html"}:
            return True
        return not m.media_type and m.archive_path.lower().endswith(
            (".xhtml", ".html", ".htm")
        )

    xhtml_paths: list[str] = []
    seen_xhtml: set[str] = set()
    nav_paths: set[str] = set()
    css_paths: set[str] = set()
    ncx_paths: list[str] = []
    seen_ncx: set[str] = set()

    for m in manifest_items:
        if "nav" in m.properties and m.archive_path in names_set:
            nav_paths.add(m.archive_path)
        if (
            m.media_type == "text/css" or m.archive_path.lower().endswith(".css")
        ) and m.archive_path in names_set:
            css_paths.add(m.archive_path)

    # Collect monospace CSS classes across package stylesheets (for Calibre/KDP code blocks)
    monospace_classes: set[str] = set()
    for css_path in sorted(css_paths):
        try:
            raw_css = safe_read_zip_member(zf, css_path)
            css_txt = raw_css.decode("utf-8-sig", errors="replace")
            monospace_classes.update(extract_monospace_css_classes(css_txt))
        except Exception:
            pass

    # Extract OPF Dublin Core translatable metadata slots (including HTML `<dc:description>`)
    metadata_slots: list[tuple[ET.Element, str, str]] = []
    dc_html_descriptions: list[DcHtmlDescriptionPlan] = []
    dc_counts: dict[str, int] = {"title": 0, "subject": 0, "description": 0}
    eff_max_tags = _effective_epub_max_inline_tags()
    for section in opf_root:
        if _local_name(section.tag) != "metadata":
            continue
        for child in section:
            ln = _local_name(child.tag)
            ns = _namespace_uri(child.tag)
            if ln == "meta":
                prop = (child.get("property") or "").strip().lower()
                if prop == "rendition:layout" and (child.text or "").strip().lower() == "pre-paginated":
                    is_fixed_layout = True
                m_name = (child.get("name") or "").strip().lower()
                m_content = (child.get("content") or "").strip().lower()
                if m_name == "fixed-layout" and m_content == "true":
                    is_fixed_layout = True
            if ln in dc_counts and (ns == DC_NS or ns == ""):
                idx = dc_counts[ln]
                dc_counts[ln] += 1
                val = (child.text or "").strip()
                if not val or _CORE_GENERATOR_BOILERPLATE_RE.match(val):
                    continue
                base_loc = f"{opf_path}:dc:{ln}[{idx}]"
                if ln == "description":
                    frag_root = _try_parse_dc_html_fragment(val, base_loc)
                    if frag_root is not None:
                        frag_slots = plan_xhtml_slots(
                            frag_root,
                            base_loc,
                            max_inline_tags=eff_max_tags,
                            monospace_classes=monospace_classes,
                            seg_type_override="metadata",
                        )
                        if frag_slots:
                            dc_html_descriptions.append(
                                DcHtmlDescriptionPlan(
                                    elem=child,
                                    base_location=base_loc,
                                    frag_root=frag_root,
                                    slots=frag_slots,
                                )
                            )
                            continue
                metadata_slots.append((child, base_loc, val))

    # 1) Spine XHTML documents in reading order
    for idref in spine_itemrefs:
        m = manifest_by_id.get(idref)
        if (
            m is not None
            and _is_xhtml_item(m)
            and m.archive_path in names_set
            and m.archive_path not in seen_xhtml
        ):
            seen_xhtml.add(m.archive_path)
            xhtml_paths.append(m.archive_path)

    # 2) Non-spine XHTML documents in manifest (e.g. EPUB 3 nav.xhtml)
    for m in manifest_items:
        if (
            _is_xhtml_item(m)
            and m.archive_path in names_set
            and m.archive_path not in seen_xhtml
        ):
            seen_xhtml.add(m.archive_path)
            xhtml_paths.append(m.archive_path)

    # 3) EPUB 2 NCX (spine toc attribute first, then any manifest ncx)
    if spine_toc_id and spine_toc_id in manifest_by_id:
        toc_item = manifest_by_id[spine_toc_id]
        if toc_item.archive_path in names_set:
            seen_ncx.add(toc_item.archive_path)
            ncx_paths.append(toc_item.archive_path)
    for m in manifest_items:
        if (
            m.media_type == "application/x-dtbncx+xml"
            or m.archive_path.lower().endswith(".ncx")
        ) and m.archive_path in names_set:
            if m.archive_path not in seen_ncx:
                seen_ncx.add(m.archive_path)
                ncx_paths.append(m.archive_path)

    return EpubPackagePlan(
        opf_path=opf_path,
        opf_dir=opf_dir,
        opf_root=opf_root,
        metadata_slots=metadata_slots,
        manifest_items=manifest_items,
        spine_itemrefs=spine_itemrefs,
        xhtml_paths=xhtml_paths,
        nav_paths=nav_paths,
        ncx_paths=ncx_paths,
        css_paths=css_paths,
        monospace_classes=monospace_classes,
        dc_html_descriptions=dc_html_descriptions,
        is_fixed_layout=is_fixed_layout,
    )


# ── 3. NCX Planner ──


def plan_ncx_slots(
    ncx_root: ET.Element, ncx_path: str
) -> list[tuple[ET.Element, str, str]]:
    """Collect `(text_el, location, stripped_text)` in reading order from `toc.ncx`."""
    parent_map = {child: parent for parent in ncx_root.iter() for child in parent}
    slots: list[tuple[ET.Element, str, str]] = []
    idx = 0
    for el in ncx_root.iter():
        if _local_name(el.tag) != "text":
            continue
        parent = parent_map.get(el)
        if parent is None or _local_name(parent.tag) not in {
            "doctitle",
            "docauthor",
            "navlabel",
        }:
            continue
        val = (el.text or "").strip()
        loc = f"{ncx_path}:text[{idx}]"
        idx += 1
        if val:
            slots.append((el, loc, val))
    return slots


# ── 4. XHTML DOM Traversal, <ruby> Handling & <tagN> Serialization ──


@dataclass
class TagSpec:
    """Metadata needed to reconstruct a `<tagN>` span back into valid XHTML."""

    # Chain of `(orig_elem_id, shallow_cloned_template_elem)` from outermost to innermost
    chain: list[tuple[int, ET.Element]]
    is_void: bool = False
    full_elem: ET.Element | None = None


@dataclass
class EpubXhtmlSlot:
    location: str
    seg_type: str
    source_text: str
    container: ET.Element
    left_bound: ET.Element | None
    right_bound: ET.Element | None
    lead_ws: str
    trail_ws: str
    tag_map: dict[str, TagSpec]
    has_ruby: bool = False
    is_head_title: bool = False


def _normalize_inline_ws(text: str) -> str:
    if not text or "\n" not in text and "\r" not in text:
        return text
    collapsed = _CJK_LINEBREAK_JOIN_RE.sub("", text)
    return _INDENTED_NEWLINE_RE.sub(" ", collapsed)


def _extract_ruby_base_text(ruby_el: ET.Element) -> str:
    """Extract only base text from `<ruby>`, dropping `<rt>`/`<rp>`/`<rtc>` while keeping `.tail`."""
    parts: list[str] = []
    if ruby_el.text:
        parts.append(ruby_el.text)
    for child in ruby_el:
        ln = _local_name(child.tag)
        if ln in ("rt", "rp", "rtc"):
            if child.tail:
                parts.append(child.tail)
        else:
            parts.append(_extract_ruby_base_text(child))
            if child.tail:
                parts.append(child.tail)
    return "".join(parts)


def _extract_visible_inline_text(el: ET.Element) -> str:
    """Return visible base text inside an inline element (ignoring furigana & skipped subtrees)."""
    ln = _local_name(el.tag)
    if not ln or ln in _SKIP_SUBTREE_TAGS or ln in ("rt", "rp", "rtc"):
        return ""
    if ln == "ruby":
        return _extract_ruby_base_text(el)
    parts: list[str] = []
    if el.text:
        parts.append(el.text)
    for child in el:
        parts.append(_extract_visible_inline_text(child))
        if child.tail:
            parts.append(child.tail)
    return "".join(parts)


def _has_visible_text(el: ET.Element) -> bool:
    return bool(_extract_visible_inline_text(el).strip())


def _contains_ruby(el: ET.Element) -> bool:
    if _local_name(el.tag) == "ruby":
        return True
    return any(_contains_ruby(ch) for ch in el)


def _shallow_clone(el: ET.Element) -> ET.Element:
    cloned = ET.Element(el.tag, dict(el.attrib))
    return cloned


def _slice_bounds_indices(
    children: list[ET.Element],
    left_bound: ET.Element | None,
    right_bound: ET.Element | None,
) -> tuple[int, int]:
    start_idx = 0 if left_bound is None else children.index(left_bound) + 1
    end_idx = len(children) if right_bound is None else children.index(right_bound)
    return start_idx, end_idx


def _get_slice_leading_text(
    container: ET.Element, left_bound: ET.Element | None
) -> str:
    if left_bound is None:
        return container.text or ""
    return left_bound.tail or ""


def _serialize_inline_slice(
    container: ET.Element,
    left_bound: ET.Element | None,
    right_bound: ET.Element | None,
    max_inline_tags: int,
) -> tuple[str, str, str, dict[str, TagSpec], bool]:
    """Serialize a pinned inline slice into `(lead_ws, core_text, trail_ws, tag_map, has_ruby)`."""
    children = list(container)
    start_idx, end_idx = _slice_bounds_indices(children, left_bound, right_bound)
    slice_children = children[start_idx:end_idx]

    tag_map: dict[str, TagSpec] = {}
    tag_counter = 1
    has_ruby = False
    pieces: list[str] = []

    def _emit_styled_run(
        chain: list[tuple[int, ET.Element]], text_piece: str
    ) -> None:
        nonlocal tag_counter
        norm_piece = _normalize_inline_ws(text_piece)
        if not norm_piece:
            return
        if not chain or tag_counter > max_inline_tags:
            pieces.append(norm_piece)
            return
        tname = f"tag{tag_counter}"
        tag_counter += 1
        tag_map[tname] = TagSpec(
            chain=[(oid, _shallow_clone(tmpl)) for oid, tmpl in chain],
            is_void=False,
        )
        pieces.append(f"<{tname}>{norm_piece}</{tname}>")

    def _emit_void_element(
        chain: list[tuple[int, ET.Element]], leaf_el: ET.Element
    ) -> None:
        nonlocal tag_counter
        tname = f"tag{tag_counter}"
        tag_counter += 1
        full_copy = copy.deepcopy(leaf_el)
        full_copy.tail = None
        if tag_counter - 1 <= max_inline_tags:
            tag_map[tname] = TagSpec(
                chain=[(oid, _shallow_clone(tmpl)) for oid, tmpl in chain],
                is_void=True,
                full_elem=full_copy,
            )
            pieces.append(f"<{tname}></{tname}>")
        else:
            # Overflow safety: still record void element so reconstruction re-attaches anchors/imgs
            tag_map[tname] = TagSpec(
                chain=[(oid, _shallow_clone(tmpl)) for oid, tmpl in chain],
                is_void=True,
                full_elem=full_copy,
            )

    def _walk_inline_element(
        el: ET.Element, parent_chain: list[tuple[int, ET.Element]]
    ) -> None:
        nonlocal has_ruby
        ln = _local_name(el.tag)
        if not ln:
            return
        if ln == "ruby":
            has_ruby = True
            base_txt = _extract_ruby_base_text(el)
            if parent_chain:
                _emit_styled_run(parent_chain, base_txt)
            else:
                pieces.append(_normalize_inline_ws(base_txt))
            return

        if not _has_visible_text(el):
            _emit_void_element(parent_chain, el)
            return

        cur_chain = [*parent_chain, (id(el), el)]
        # Fast path: element contains only plain text and/or <ruby> (no nested non-ruby tags)
        non_ruby_children = [ch for ch in el if _local_name(ch.tag) != "ruby"]
        if not non_ruby_children:
            if any(_local_name(ch.tag) == "ruby" for ch in el):
                has_ruby = True
            combined = _extract_visible_inline_text(el)
            _emit_styled_run(cur_chain, combined)
            return

        # Fast path: single nested inline chain `<a href="#fn1"><sup>[1]</sup></a>`
        if (
            not (el.text or "").strip()
            and len(el) == 1
            and not (el[0].tail or "").strip()
            and _local_name(el[0].tag) not in ("ruby", "rt", "rp", "rtc")
            and _has_visible_text(el[0])
        ):
            lead_in = el.text or ""
            trail_in = el[0].tail or ""
            if lead_in:
                _emit_styled_run(cur_chain, lead_in)
            _walk_inline_element(el[0], cur_chain)
            if trail_in:
                _emit_styled_run(cur_chain, trail_in)
            return

        if el.text:
            _emit_styled_run(cur_chain, el.text)
        for ch in el:
            _walk_inline_element(ch, cur_chain)
            if ch.tail:
                _emit_styled_run(cur_chain, ch.tail)

    lead_txt = _get_slice_leading_text(container, left_bound)
    if lead_txt:
        pieces.append(_normalize_inline_ws(lead_txt))

    for child in slice_children:
        _walk_inline_element(child, [])
        if child.tail:
            pieces.append(_normalize_inline_ws(child.tail))

    raw_joined = "".join(pieces)
    if not raw_joined.strip():
        return raw_joined, "", "", tag_map, has_ruby

    l_stripped = raw_joined.lstrip()
    lead_ws = raw_joined[: len(raw_joined) - len(l_stripped)]
    core_text = l_stripped.rstrip()
    trail_ws = l_stripped[len(core_text) :]
    return lead_ws, core_text, trail_ws, tag_map, has_ruby


def _seg_type_for_context(block_tag: str, in_nav: bool) -> str:
    if in_nav:
        return "toc"
    if block_tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
        return "heading"
    if block_tag in {"td", "th", "caption"}:
        return "table_cell"
    return "body"


def plan_xhtml_slots(
    xhtml_root: ET.Element,
    xhtml_path: str,
    *,
    is_nav_doc: bool = False,
    max_inline_tags: int | None = None,
    monospace_classes: set[str] | frozenset[str] | None = None,
    seg_type_override: str | None = None,
) -> list[EpubXhtmlSlot]:
    """Build deterministic ordered `EpubXhtmlSlot` list for an XHTML document."""
    max_tags = (
        _effective_epub_max_inline_tags()
        if max_inline_tags is None
        else max_inline_tags
    )
    active_mono_classes: set[str] = (
        set(monospace_classes) if monospace_classes else set()
    )
    for st_el in xhtml_root.iter():
        if _local_name(st_el.tag) == "style" and st_el.text:
            active_mono_classes.update(extract_monospace_css_classes(st_el.text))

    slots: list[EpubXhtmlSlot] = []
    slot_counter = 0

    # 1) <head><title>
    for child in xhtml_root:
        if _local_name(child.tag) == "head":
            for hchild in child:
                if _local_name(hchild.tag) == "title":
                    # Only simple text <title> in <head>
                    title_txt = (hchild.text or "").strip()
                    if (
                        len(hchild) == 0
                        and title_txt
                        and not _is_filename_head_title(title_txt, xhtml_path)
                    ):
                        raw_t = hchild.text or ""
                        ls = raw_t.lstrip()
                        lead_ws = raw_t[: len(raw_t) - len(ls)]
                        core = ls.rstrip()
                        trail_ws = ls[len(core) :]
                        slots.append(
                            EpubXhtmlSlot(
                                location=f"{xhtml_path}:head:title[0]",
                                seg_type=seg_type_override or "metadata",
                                source_text=core,
                                container=hchild,
                                left_bound=None,
                                right_bound=None,
                                lead_ws=lead_ws,
                                trail_ws=trail_ws,
                                tag_map={},
                                has_ruby=False,
                                is_head_title=True,
                            )
                        )
                    break
            break

    def _process_inline_range(
        container: ET.Element,
        left_bound: ET.Element | None,
        right_bound: ET.Element | None,
        block_tag: str,
        in_nav: bool,
    ) -> None:
        nonlocal slot_counter
        children = list(container)
        start_idx, end_idx = _slice_bounds_indices(children, left_bound, right_bound)
        sub_children = children[start_idx:end_idx]

        # Split at any nested block element, <br>, or skipped subtree element
        split_points: list[ET.Element] = [
            ch
            for ch in sub_children
            if _local_name(ch.tag) in _ALL_BLOCK_TAGS
            or _local_name(ch.tag) in _SKIP_SUBTREE_TAGS
            or _local_name(ch.tag) == "br"
        ]
        if split_points:
            cur_left = left_bound
            for sp in split_points:
                _process_inline_range(container, cur_left, sp, block_tag, in_nav)
                sp_ln = _local_name(sp.tag)
                if (
                    sp_ln in _ALL_BLOCK_TAGS
                    and sp_ln not in _SKIP_SUBTREE_TAGS
                    and not _is_skipped_code_block(sp, active_mono_classes)
                ):
                    _traverse_block(sp, in_nav or sp_ln == "nav")
                cur_left = sp
            _process_inline_range(container, cur_left, right_bound, block_tag, in_nav)
            return

        # Pin leading textless inline anchors/media outside the left edge
        cur_left = left_bound
        cur_right = right_bound
        while True:
            s_i, e_i = _slice_bounds_indices(children, cur_left, cur_right)
            if s_i >= e_i:
                break
            first_el = children[s_i]
            lead_txt = _get_slice_leading_text(container, cur_left)
            if not lead_txt.strip() and not _has_visible_text(first_el):
                cur_left = first_el
            else:
                break

        # Pin trailing textless inline anchors/media outside the right edge
        while True:
            s_i, e_i = _slice_bounds_indices(children, cur_left, cur_right)
            if s_i >= e_i:
                break
            last_el = children[e_i - 1]
            if not _has_visible_text(last_el) and not (last_el.tail or "").strip():
                cur_right = last_el
            else:
                break

        # Single-wrapper optimization: unwrap `<li><a href="...">Text</a></li>` or `<h2><strong>Text</strong></h2>`
        s_i, e_i = _slice_bounds_indices(children, cur_left, cur_right)
        lead_txt = _get_slice_leading_text(container, cur_left)
        if (
            e_i - s_i == 1
            and not lead_txt.strip()
            and not (children[s_i].tail or "").strip()
        ):
            only_el = children[s_i]
            only_ln = _local_name(only_el.tag)
            if (
                only_ln in _UNWRAPPABLE_INLINE_TAGS
                and only_ln not in _SKIP_SUBTREE_TAGS
                and _has_visible_text(only_el)
            ):
                _process_inline_range(only_el, None, None, block_tag, in_nav)
                return

        lead_ws, core_text, trail_ws, tag_map, has_ruby = _serialize_inline_slice(
            container, cur_left, cur_right, max_tags
        )
        if not core_text:
            return

        loc = f"{xhtml_path}:slot[{slot_counter}]"
        slot_counter += 1
        slots.append(
            EpubXhtmlSlot(
                location=loc,
                seg_type=seg_type_override or _seg_type_for_context(block_tag, in_nav),
                source_text=core_text,
                container=container,
                left_bound=cur_left,
                right_bound=cur_right,
                lead_ws=lead_ws,
                trail_ws=trail_ws,
                tag_map=tag_map,
                has_ruby=has_ruby,
            )
        )

    def _traverse_block(block_el: ET.Element, in_nav: bool) -> None:
        ln = _local_name(block_el.tag)
        if (
            not ln
            or ln in _SKIP_SUBTREE_TAGS
            or _is_skipped_code_block(block_el, active_mono_classes)
        ):
            return
        _process_inline_range(
            block_el, None, None, ln, in_nav or ln == "nav"
        )

    # 2) Traverse <body> (or fallback root if fragment XHTML)
    body_found = False
    for child in xhtml_root:
        if _local_name(child.tag) == "body":
            body_found = True
            _traverse_block(child, is_nav_doc)
    if not body_found and _local_name(xhtml_root.tag) != "html":
        _traverse_block(xhtml_root, is_nav_doc)

    return slots


# ── 5. Inline <tagN> Reconstruction into Valid XHTML Elements ──


def _collect_existing_ids(root: ET.Element) -> set[str]:
    ids: set[str] = set()
    for el in root.iter():
        for attr_name in ("id", f"{{{XML_NS}}}id"):
            val = el.get(attr_name)
            if val:
                ids.add(val)
    return ids


def _strip_duplicate_ids(el: ET.Element, used_ids: set[str]) -> None:
    for node in el.iter():
        for attr_name in ("id", f"{{{XML_NS}}}id"):
            val = node.get(attr_name)
            if val is not None:
                if val in used_ids:
                    del node.attrib[attr_name]
                else:
                    used_ids.add(val)


def _apply_slot_translation(
    slot: EpubXhtmlSlot,
    translated_text: str,
    used_ids: set[str],
) -> None:
    """Replace an `EpubXhtmlSlot`'s inline slice with reconstructed XML nodes."""
    if slot.is_head_title:
        slot.container.text = f"{slot.lead_ws}{translated_text}{slot.trail_ws}"
        return

    children = list(slot.container)
    start_idx, end_idx = _slice_bounds_indices(
        children, slot.left_bound, slot.right_bound
    )
    # Free IDs owned by old slice children so their reconstructed clones keep their original IDs
    for old_ch in children[start_idx:end_idx]:
        for sub in old_ch.iter():
            for attr_name in ("id", f"{{{XML_NS}}}id"):
                val = sub.get(attr_name)
                if val:
                    used_ids.discard(val)

    leading_text = ""
    elements: list[ET.Element] = []
    element_outer_orig_ids: list[int | None] = []
    seen_tags: set[str] = set()

    def _append_plain(txt: str) -> None:
        nonlocal leading_text
        if not txt:
            return
        clean = _STRAY_TAG_RE.sub("", txt)
        if not clean:
            return
        if not elements:
            leading_text += clean
        else:
            elements[-1].tail = (elements[-1].tail or "") + clean

    def _build_chain_subtree(
        chain: list[tuple[int, ET.Element]],
        inner_txt: str,
        is_void: bool,
        full_elem: ET.Element | None,
    ) -> ET.Element:
        if is_void and full_elem is not None:
            leaf_node = copy.deepcopy(full_elem)
            leaf_node.tail = None
            _strip_duplicate_ids(leaf_node, used_ids)
            if not chain:
                return leaf_node
            outer = _shallow_clone(chain[0][1])
            _strip_duplicate_ids(outer, used_ids)
            curr = outer
            for _, tmpl in chain[1:]:
                nxt = _shallow_clone(tmpl)
                _strip_duplicate_ids(nxt, used_ids)
                curr.append(nxt)
                curr = nxt
            curr.append(leaf_node)
            return outer

        outer = _shallow_clone(chain[0][1])
        _strip_duplicate_ids(outer, used_ids)
        curr = outer
        for _, tmpl in chain[1:]:
            nxt = _shallow_clone(tmpl)
            _strip_duplicate_ids(nxt, used_ids)
            curr.append(nxt)
            curr = nxt
        curr.text = inner_txt
        return outer

    pos = 0
    for m in _INLINE_TOKEN_RE.finditer(translated_text):
        if m.start() > pos:
            _append_plain(translated_text[pos : m.start()])
        pos = m.end()

        tname = m.group(1) or m.group(3)
        inner_raw = m.group(2) if m.group(1) else ""
        inner_clean = _STRAY_TAG_RE.sub("", inner_raw)
        seen_tags.add(tname)

        spec = slot.tag_map.get(tname)
        if spec is None:
            _append_plain(inner_clean)
            continue

        if spec.is_void:
            node = _build_chain_subtree(
                spec.chain, "", True, spec.full_elem
            )
            elements.append(node)
            element_outer_orig_ids.append(spec.chain[0][0] if spec.chain else None)
            if inner_clean:
                _append_plain(inner_clean)
            continue

        if not spec.chain:
            _append_plain(inner_clean)
            continue

        outer_orig_id = spec.chain[0][0]
        # Safe adjacent outer-wrapper merge (e.g. `<a href="...">Part 1 <em>Part 2</em></a>`)
        if (
            elements
            and not elements[-1].tail
            and element_outer_orig_ids[-1] == outer_orig_id
            and len(spec.chain) >= 1
        ):
            prev_outer = elements[-1]
            if len(spec.chain) == 1:
                if len(prev_outer) == 0:
                    prev_outer.text = (prev_outer.text or "") + inner_clean
                else:
                    prev_outer[-1].tail = (prev_outer[-1].tail or "") + inner_clean
            else:
                sub_node = _build_chain_subtree(
                    spec.chain[1:], inner_clean, False, None
                )
                prev_outer.append(sub_node)
            continue

        node = _build_chain_subtree(spec.chain, inner_clean, False, None)
        elements.append(node)
        element_outer_orig_ids.append(outer_orig_id)

    if pos < len(translated_text):
        _append_plain(translated_text[pos:])

    # Re-attach any mid-sentence textless anchors / gaiji images omitted by the LLM
    for tname, spec in slot.tag_map.items():
        if spec.is_void and tname not in seen_tags and spec.full_elem is not None:
            node = _build_chain_subtree(spec.chain, "", True, spec.full_elem)
            elements.append(node)
            element_outer_orig_ids.append(spec.chain[0][0] if spec.chain else None)

    # Splice back into container between left_bound and right_bound
    del slot.container[start_idx:end_idx]
    if elements:
        full_lead = f"{slot.lead_ws}{leading_text}"
        if slot.left_bound is None:
            slot.container.text = full_lead
        else:
            slot.left_bound.tail = full_lead
        elements[-1].tail = f"{elements[-1].tail or ''}{slot.trail_ws}"
        for offset, el in enumerate(elements):
            slot.container.insert(start_idx + offset, el)
    else:
        combined_text = f"{slot.lead_ws}{leading_text}{slot.trail_ws}"
        if slot.left_bound is None:
            slot.container.text = combined_text
        else:
            slot.left_bound.tail = combined_text


# ── 6. Clean XML / XHTML Serialization (Zero Global Namespace Side Effects) ──


def _serialize_xml_with_scoped_namespaces(
    root: ET.Element,
    ns_bindings: dict[str, str],
    *,
    doctype_line: str = "",
) -> bytes:
    """Serialize `root` with scoped namespace prefixes, restoring `ET._namespace_map`."""
    saved_map = ET._namespace_map.copy()
    try:
        for uri, prefix in ns_bindings.items():
            ET._namespace_map[uri] = prefix
        body = ET.tostring(root, encoding="unicode", short_empty_elements=True)
    finally:
        ET._namespace_map.clear()
        ET._namespace_map.update(saved_map)

    # Note: in EPUB 2 OPF, attributes like `opf:scheme="ISBN"` share OPF_NS with default
    # element namespace `xmlns="http://www.idpf.org/2007/opf"`, causing ElementTree to
    # emit `xmlns:ns0="http://www.idpf.org/2007/opf" ... ns0:scheme="..."`. Rename `ns0`
    # cleanly to `opf` when it binds to OPF_NS.
    if f'xmlns:ns0="{OPF_NS}"' in body:
        body = body.replace(f'xmlns:ns0="{OPF_NS}"', f'xmlns:opf="{OPF_NS}"').replace(
            "ns0:", "opf:"
        )

    header = '<?xml version="1.0" encoding="utf-8"?>\n'
    if doctype_line:
        header += f"{doctype_line}\n"
    return (header + body).encode("utf-8")


def _serialize_xhtml_document(root: ET.Element) -> bytes:
    return _serialize_xml_with_scoped_namespaces(
        root,
        {
            XHTML_NS: "",
            EPUB_OPS_NS: "epub",
            SVG_NS: "svg",
            MATHML_NS: "math",
            XLINK_NS: "xlink",
        },
        doctype_line="<!DOCTYPE html>",
    )


def _serialize_opf_document(root: ET.Element) -> bytes:
    return _serialize_xml_with_scoped_namespaces(
        root,
        {
            OPF_NS: "",
            DC_NS: "dc",
            DCTERMS_NS: "dcterms",
        },
    )


def _serialize_ncx_document(root: ET.Element) -> bytes:
    return _serialize_xml_with_scoped_namespaces(
        root,
        {
            NCX_NS: "",
        },
    )


# ── 7. CSS & Metadata Direction / Vertical Writing-Mode Adaptation ──


_CJK_FONT_STACK_RE = re.compile(
    r"(?:hiragino|yu\s*gothic|yu\s*mincho|meiryo|ms\s*p?gothic|ms\s*p?mincho|ms\s*ui\s*gothic|"
    r"biz\s*udp?|noto\s+(?:sans|serif)\s+(?:cjk|jp|sc|tc|kr)|source\s+han|"
    r"simsun|nsimsun|simhei|kaiti|fangsong|pmingliu|mingliu|"
    r"microsoft\s+(?:yahei|jhenghei)|malgun|batang|gulim|dotum|ipa(?:ex)?|"
    r"游ゴシック|游明朝|ヒラギノ|メイリオ|源ノ|ＭＳ)",
    re.IGNORECASE,
)
_CJK_SERIF_FONT_RE = re.compile(r"(?:mincho|明朝|(?<!sans-)serif|simsun|mingliu|kaiti|batang)", re.IGNORECASE)
_SAFE_LATIN_FALLBACK_RE = re.compile(
    r"(?:['\"]?(?:noto\s+(?:sans|serif)|arial|georgia|times\s+new\s+roman|helvetica|inter|roboto|liberation\s+(?:sans|serif))['\"]?)(?![\s-]*(?:cjk|jp|sc|tc|kr))",
    re.IGNORECASE,
)
_CSS_FF_DECL_RE = re.compile(
    r"(font-family\s*:\s*)([^;}]+)",
    re.IGNORECASE,
)
_EMBEDDED_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".tiff", ".tif")
_SVG_SKIP_SUBTREE_TAGS = frozenset({"script", "style", "math", "metadata", "desc", "title"})


def _is_cjk_lang(lang_code: str | None) -> bool:
    if not lang_code:
        return False
    base = lang_code.strip().lower().split("-")[0].split("_")[0]
    return base in {"ja", "jp", "zh", "ko"}


def _append_safe_font_fallbacks(css_text: str, target_lang: str | None) -> str:
    """Append target-script safe fallback families to CJK-only `font-family` declarations."""
    if not css_text or _is_cjk_lang(target_lang):
        return css_text

    def _patch_ff(m: re.Match[str]) -> str:
        prefix = m.group(1)
        raw_val = m.group(2)
        imp_m = re.search(r"(\s*!important\s*)$", raw_val, re.IGNORECASE)
        imp_suffix = imp_m.group(1) if imp_m else ""
        body = raw_val[: imp_m.start()] if imp_m else raw_val
        if _MONOSPACE_FONT_RE.search(body):
            return m.group(0)
        tokens = [t.strip() for t in body.split(",") if t.strip()]
        if not tokens:
            return m.group(0)
        has_cjk = any(
            (_CJK_FONT_STACK_RE.search(tok) or tok.strip("'\"").strip() in JP_FONT_MAP)
            for tok in tokens
        )
        if not has_cjk:
            return m.group(0)
        # Skip if stack already contains a non-CJK Latin fallback family
        if any(_SAFE_LATIN_FALLBACK_RE.search(tok) for tok in tokens):
            return m.group(0)

        is_serif = any(_CJK_SERIF_FONT_RE.search(tok) for tok in tokens)
        if is_serif:
            fb_families = ["'Georgia'", "'Noto Serif'"]
            generic = "serif"
        else:
            fb_families = ["'Noto Sans'", "'Arial'"]
            generic = "sans-serif"

        generic_idx = next(
            (i for i, tok in enumerate(tokens) if tok.lower() in ("sans-serif", "serif")),
            None,
        )
        if generic_idx is not None:
            new_tokens = tokens[:generic_idx] + fb_families + tokens[generic_idx:]
        else:
            new_tokens = tokens + fb_families + [generic]
        return f"{prefix}{', '.join(new_tokens)}{imp_suffix}"

    return _CSS_FF_DECL_RE.sub(_patch_ff, css_text)


def _is_vertical_target_lang(target_lang: str | None) -> bool:
    if not target_lang:
        return True
    return target_lang.strip().lower() in {"ja", "zh-tw"}


def _rewrite_vertical_css(css_text: str) -> str:
    return _VERTICAL_WRITING_MODE_RE.sub(r"\1: horizontal-tb", css_text)


def _inject_fxl_guard(
    xhtml_root: ET.Element,
    is_fixed_layout: bool,
    expansion_ratio: float,
) -> None:
    """Inject a scoped CSS guard for fixed-layout (`pre-paginated`) EPUB pages."""
    if not is_fixed_layout:
        return
    head = next((ch for ch in xhtml_root if _local_name(ch.tag) == "head"), None)
    if head is None:
        return
    if any(el.get("id") == "infitrans-fxl-guard" for el in head.iter() if _local_name(el.tag) == "style"):
        return
    rules = [
        "body, p, div, span, h1, h2, h3, h4, h5, h6, li, td, th "
        "{ overflow-wrap: break-word; word-wrap: break-word; }"
    ]
    if expansion_ratio > 1.25:
        scale = max(0.72, min(0.96, round(1.15 / expansion_ratio, 3)))
        rules.append(f"body {{ font-size: {scale}em !important; }}")
    ns_prefix = f"{{{XHTML_NS}}}" if xhtml_root.tag.startswith(f"{{{XHTML_NS}}}") else ""
    style_el = ET.SubElement(head, f"{ns_prefix}style", {"id": "infitrans-fxl-guard", "type": "text/css"})
    style_el.text = " ".join(rules)


def plan_epub_svg_slots(
    xhtml_root: ET.Element,
    xhtml_path: str,
) -> list[tuple[ET.Element, str, str, str, str, str, bool]]:
    """Collect inline `<svg><text>`/`<tspan>` slots inside XHTML, skipping script/style/math."""
    slots: list[tuple[ET.Element, str, str, str, str, str, bool]] = []
    svg_idx = 0

    def _walk_svg(el: ET.Element, origin: str, t_counter: list[int]) -> None:
        ln = _local_name(el.tag)
        if not ln or ln in _SVG_SKIP_SUBTREE_TAGS:
            return
        if ln in ("text", "tspan"):
            if el.text and el.text.strip():
                raw = el.text
                lead = raw[: len(raw) - len(raw.lstrip())]
                trail = raw[len(raw.rstrip()) :]
                slots.append((el, "text", f"{origin}:text[{t_counter[0]}]", lead, raw.strip(), trail, ln == "tspan"))
                t_counter[0] += 1
        for child in el:
            _walk_svg(child, origin, t_counter)
            if ln in ("text", "tspan") and _local_name(child.tag) == "tspan" and child.tail and child.tail.strip():
                raw = child.tail
                lead = raw[: len(raw) - len(raw.lstrip())]
                trail = raw[len(raw.rstrip()) :]
                slots.append((child, "tail", f"{origin}:text[{t_counter[0]}]", lead, raw.strip(), trail, True))
                t_counter[0] += 1

    for el in xhtml_root.iter():
        if _local_name(el.tag) == "svg":
            _walk_svg(el, f"{xhtml_path}:svg[{svg_idx}]", [0])
            svg_idx += 1
    return slots


def _apply_epub_svg_autofit(el: ET.Element, old_text: str, new_text: str) -> None:
    """Apply `textLength`/`lengthAdjust` on expanded inline SVG labels in EPUB diagrams."""
    fs_raw = (el.get("font-size") or "14").strip()
    m = re.match(r"([0-9]+(?:\.[0-9]+)?)", fs_raw)
    font_px = float(m.group(1)) if m else 14.0
    font_pt = max(6.0, font_px * 0.75)
    ff = (el.get("font-family") or "Arial").split(",")[0].strip().strip("'\"") or "Arial"
    orig_w = measure_text_width_pt(old_text, font_name=ff, font_pt=font_pt) / 0.75
    new_w = measure_text_width_pt(new_text, font_name=ff, font_pt=font_pt) / 0.75
    if orig_w > 0 and new_w > orig_w * 1.08:
        el.set("textLength", f"{orig_w:.1f}")
        el.set("lengthAdjust", "spacingAndGlyphs")


def _maybe_translate_embedded_image(
    raw_bytes: bytes,
    filename: str,
    *,
    source_lang: str = "auto",
    target_lang: str | None = None,
    translate_fn: Callable[..., Any] | None = None,
    layout_mode: str = "publish",
) -> bytes:
    """Opt-in hook delegating embedded raster image bytes to raster_universal."""
    try:
        from infitrans.engine import raster_universal  # noqa: PLC0415
    except ImportError:
        logger.debug("raster_universal not available; keeping %s untouched", filename)
        return raw_bytes
    fn = getattr(raster_universal, "translate_raster_bytes", None)
    if not callable(fn):
        return raw_bytes
    if translate_fn is None:
        logger.debug("No image_translate_fn supplied; keeping %s untouched", filename)
        return raw_bytes
    try:
        result = fn(
            raw_bytes,
            translate_fn=translate_fn,
            source_lang=source_lang or "auto",
            target_lang=target_lang or "vi",
            layout_mode=layout_mode,
            is_embedded=True,
        )
        out_bytes = result[0] if isinstance(result, tuple) else result
        return out_bytes if isinstance(out_bytes, (bytes, bytearray)) and out_bytes else raw_bytes
    except Exception as exc:
        logger.warning("Embedded image translation failed for %s: %s", filename, exc)
        return raw_bytes


def _adapt_xhtml_language_and_direction(
    xhtml_root: ET.Element, target_lang: str | None
) -> None:
    if not target_lang:
        return
    tgt = target_lang.strip()
    tgt_low = tgt.lower()

    if _local_name(xhtml_root.tag) == "html":
        xhtml_root.set("lang", tgt)
        if f"{{{XML_NS}}}lang" in xhtml_root.attrib:
            xhtml_root.set(f"{{{XML_NS}}}lang", tgt)
        if tgt_low == "ar":
            xhtml_root.set("dir", "rtl")
        elif (xhtml_root.get("dir") or "").strip().lower() == "rtl":
            xhtml_root.set("dir", "ltr")

    for child in xhtml_root:
        if _local_name(child.tag) == "body":
            if tgt_low == "ar":
                child.set("dir", "rtl")
            elif (child.get("dir") or "").strip().lower() == "rtl":
                child.set("dir", "ltr")

    adapt_vert = not _is_vertical_target_lang(tgt)
    adapt_fonts = not _is_cjk_lang(tgt)
    for el in xhtml_root.iter():
        ln = _local_name(el.tag)
        if ln == "style" and el.text:
            updated = _rewrite_vertical_css(el.text) if adapt_vert else el.text
            if adapt_fonts:
                updated = _append_safe_font_fallbacks(updated, tgt)
            el.text = updated
        style_attr = el.get("style")
        if style_attr:
            new_style = _rewrite_vertical_css(style_attr) if adapt_vert else style_attr
            if adapt_fonts and "font-family" in new_style.lower():
                new_style = _append_safe_font_fallbacks(new_style, tgt)
            if new_style != style_attr:
                el.set("style", new_style)


def _adapt_opf_language_and_spine(
    opf_root: ET.Element, target_lang: str | None
) -> None:
    if not target_lang:
        return
    tgt = target_lang.strip()
    tgt_low = tgt.lower()

    for section in opf_root:
        sln = _local_name(section.tag)
        if sln == "metadata":
            lang_updated = False
            for child in section:
                if _local_name(child.tag) == "language" and (
                    _namespace_uri(child.tag) in (DC_NS, "")
                ):
                    child.text = tgt
                    lang_updated = True
            if not lang_updated:
                dc_lang = ET.SubElement(section, f"{{{DC_NS}}}language")
                dc_lang.text = tgt
        elif sln == "spine":
            if tgt_low == "ar":
                section.set("page-progression-direction", "rtl")
            elif (
                not _is_vertical_target_lang(tgt)
                and (section.get("page-progression-direction") or "").strip().lower()
                == "rtl"
            ):
                section.set("page-progression-direction", "ltr")


# ── 8. Public API: `extract_epub` & `reconstruct_epub` ──


def extract_epub(file_path: str) -> list[dict]:
    """Extract all translatable text segments from an EPUB 2 / EPUB 3 archive."""
    segments: list[dict] = []
    eff_max_tags = _effective_epub_max_inline_tags()

    with zipfile.ZipFile(file_path, "r") as zf:
        pkg = discover_epub_package(zf)

        # 1) OPF Dublin Core metadata (plain text + structured HTML `<dc:description>`)
        for _el, loc, val in pkg.metadata_slots:
            if _is_translatable(val, seg_type="metadata"):
                segments.append(
                    {
                        "text": val,
                        "location": loc,
                        "type": "metadata",
                    }
                )
        for dc_desc in pkg.dc_html_descriptions:
            for slot in dc_desc.slots:
                if _is_translatable(slot.source_text, seg_type="metadata"):
                    segments.append(
                        {
                            "text": slot.source_text,
                            "location": slot.location,
                            "type": "metadata",
                        }
                    )

        # 2) Content XHTML documents (spine reading order first, then nav/non-spine XHTML)
        for xhtml_path in pkg.xhtml_paths:
            raw_xhtml = safe_read_zip_member(zf, xhtml_path)
            xhtml_root = parse_epub_xml(raw_xhtml, xhtml_path)
            slots = plan_xhtml_slots(
                xhtml_root,
                xhtml_path,
                is_nav_doc=(xhtml_path in pkg.nav_paths),
                max_inline_tags=eff_max_tags,
                monospace_classes=pkg.monospace_classes,
            )
            for slot in slots:
                if _is_translatable(slot.source_text, seg_type=slot.seg_type):
                    segments.append(
                        {
                            "text": slot.source_text,
                            "location": slot.location,
                            "type": slot.seg_type,
                        }
                    )
            for _el, _attr, svg_loc, _lead, svg_core, _trail, _is_ts in plan_epub_svg_slots(
                xhtml_root, xhtml_path
            ):
                if _is_translatable(svg_core, seg_type="diagram_token"):
                    segments.append(
                        {
                            "text": svg_core,
                            "location": svg_loc,
                            "type": "diagram_token",
                        }
                    )

        # 3) EPUB 2 NCX Table of Contents
        for ncx_path in pkg.ncx_paths:
            raw_ncx = safe_read_zip_member(zf, ncx_path)
            ncx_root = parse_epub_xml(raw_ncx, ncx_path)
            for _el, loc, val in plan_ncx_slots(ncx_root, ncx_path):
                if _is_translatable(val, seg_type="toc"):
                    segments.append(
                        {
                            "text": val,
                            "location": loc,
                            "type": "toc",
                        }
                    )

    result = _dedup_segments(_filter_non_latin_badges(segments))
    logger.info(f"EPUB extraction: {len(result)} segments from {file_path}")
    return result


def reconstruct_epub(
    file_path: str,
    segments: list[dict],
    output_path: str,
    target_lang: str | None = None,
    translate_embedded_images: bool = False,
    source_lang: str = "auto",
    image_translate_fn: Callable[..., Any] | None = None,
) -> str:
    """Reconstruct a valid OCF-compliant EPUB with translated prose, TOC, and metadata."""
    loc_map: dict[str, str] = {}
    for seg in segments:
        loc = (seg.get("location") or "").strip()
        trans = (seg.get("translated_text") or "").strip()
        if loc and trans:
            loc_map[loc] = trans
    tmap = build_translation_map(segments)
    eff_max_tags = _effective_epub_max_inline_tags()

    def _lookup(location: str, source_text: str) -> str | None:
        by_loc = loc_map.get(location)
        if by_loc is not None:
            return by_loc
        return tmap.get(source_text.strip())

    with zipfile.ZipFile(file_path, "r") as zin:
        pkg = discover_epub_package(zin)

        # 1) Update OPF metadata, HTML `<dc:description>`, dc:language, and spine direction
        for el, loc, src_val in pkg.metadata_slots:
            translated = _lookup(loc, src_val)
            if translated and translated != src_val:
                el.text = translated
        for dc_desc in pkg.dc_html_descriptions:
            desc_ids = _collect_existing_ids(dc_desc.frag_root)
            changed = False
            for slot in dc_desc.slots:
                translated = _lookup(slot.location, slot.source_text)
                if translated is not None and (
                    translated != slot.source_text or slot.has_ruby
                ):
                    _apply_slot_translation(slot, translated, desc_ids)
                    changed = True
            if changed:
                dc_desc.elem.text = _serialize_dc_html_fragment(dc_desc.frag_root)
        _adapt_opf_language_and_spine(pkg.opf_root, target_lang)
        rebuilt_members: dict[str, bytes] = {
            pkg.opf_path: _serialize_opf_document(pkg.opf_root)
        }

        # 2) Update XHTML content & navigation documents
        for xhtml_path in pkg.xhtml_paths:
            raw_xhtml = safe_read_zip_member(zin, xhtml_path)
            xhtml_root = parse_epub_xml(raw_xhtml, xhtml_path)
            slots = plan_xhtml_slots(
                xhtml_root,
                xhtml_path,
                is_nav_doc=(xhtml_path in pkg.nav_paths),
                max_inline_tags=eff_max_tags,
                monospace_classes=pkg.monospace_classes,
            )
            used_ids = _collect_existing_ids(xhtml_root)
            orig_chars = 0
            new_chars = 0
            for slot in slots:
                translated = _lookup(slot.location, slot.source_text)
                if translated is not None and (
                    translated != slot.source_text or slot.has_ruby
                ):
                    orig_chars += len(slot.source_text)
                    new_chars += len(translated)
                    _apply_slot_translation(slot, translated, used_ids)
            for svg_el, attr, svg_loc, lead, core, trail, _is_ts in plan_epub_svg_slots(
                xhtml_root, xhtml_path
            ):
                translated = _lookup(svg_loc, core)
                if translated and translated != core:
                    if attr == "text":
                        svg_el.text = f"{lead}{translated}{trail}"
                        _apply_epub_svg_autofit(svg_el, core, translated)
                    else:
                        svg_el.tail = f"{lead}{translated}{trail}"
            expansion_ratio = (new_chars / orig_chars) if orig_chars > 0 else 1.0
            _adapt_xhtml_language_and_direction(xhtml_root, target_lang)
            _inject_fxl_guard(xhtml_root, pkg.is_fixed_layout, expansion_ratio)
            rebuilt_members[xhtml_path] = _serialize_xhtml_document(xhtml_root)

        # 3) Update EPUB 2 NCX documents
        for ncx_path in pkg.ncx_paths:
            raw_ncx = safe_read_zip_member(zin, ncx_path)
            ncx_root = parse_epub_xml(raw_ncx, ncx_path)
            for el, loc, src_val in plan_ncx_slots(ncx_root, ncx_path):
                translated = _lookup(loc, src_val)
                if translated and translated != src_val:
                    el.text = translated
            if target_lang:
                tgt_clean = target_lang.strip()
                if f"{{{XML_NS}}}lang" in ncx_root.attrib:
                    ncx_root.set(f"{{{XML_NS}}}lang", tgt_clean)
                if "lang" in ncx_root.attrib:
                    ncx_root.set("lang", tgt_clean)
            rebuilt_members[ncx_path] = _serialize_ncx_document(ncx_root)

        # 4) Adapt vertical CSS & font-stack hygiene when translating to horizontal/non-CJK target languages
        adapt_vertical_css = bool(
            target_lang and not _is_vertical_target_lang(target_lang)
        )
        adapt_fonts = bool(target_lang and not _is_cjk_lang(target_lang))
        for info in zin.infolist():
            mname = info.filename
            if mname.endswith("/") or mname == "mimetype" or mname in rebuilt_members:
                continue
            if mname in pkg.css_paths or mname.lower().endswith(".css"):
                if adapt_vertical_css or adapt_fonts:
                    raw_css = safe_read_zip_member(zin, mname)
                    try:
                        css_txt = raw_css.decode("utf-8-sig")
                        updated_css = (
                            _rewrite_vertical_css(css_txt) if adapt_vertical_css else css_txt
                        )
                        if adapt_fonts:
                            updated_css = _append_safe_font_fallbacks(updated_css, target_lang)
                        rebuilt_members[mname] = (
                            updated_css.encode("utf-8")
                            if updated_css != css_txt
                            else raw_css
                        )
                    except UnicodeDecodeError:
                        rebuilt_members[mname] = raw_css
            elif translate_embedded_images and mname.lower().endswith(_EMBEDDED_IMAGE_EXTS):
                raw_img = safe_read_zip_member(zin, mname)
                new_img = _maybe_translate_embedded_image(
                    raw_img,
                    mname,
                    source_lang=source_lang,
                    target_lang=target_lang,
                    translate_fn=image_translate_fn,
                )
                if new_img != raw_img:
                    rebuilt_members[mname] = new_img

        # 5) Write OCF-compliant output ZIP (`mimetype` FIRST, uncompressed, zero extra bytes)
        out_dir = os.path.dirname(os.path.abspath(output_path))
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            mime_info = zipfile.ZipInfo("mimetype")
            mime_info.compress_type = zipfile.ZIP_STORED
            mime_info.extra = b""
            zout.writestr(mime_info, EPUB_MIMETYPE_BYTES)

            written: set[str] = {"mimetype"}
            for info in zin.infolist():
                mname = info.filename
                if mname in written or mname.endswith("/"):
                    continue
                written.add(mname)
                if mname in rebuilt_members:
                    zout.writestr(
                        mname,
                        rebuilt_members[mname],
                        compress_type=zipfile.ZIP_DEFLATED,
                    )
                else:
                    # Copy binary assets & untouched XMLs bit-for-bit verbatim
                    raw_bytes = safe_read_zip_member(zin, mname)
                    zout.writestr(
                        mname,
                        raw_bytes,
                        compress_type=zipfile.ZIP_DEFLATED,
                    )

    logger.info(f"EPUB reconstructed → {output_path}")
    return output_path
