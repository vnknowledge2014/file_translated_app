"""Deterministic text extraction for all supported document formats.

Walks every text-bearing node in the document tree exhaustively.
No LLM involved — pure library traversal + source language detection.

Supported: DOCX, XLSX, PPTX, EPUB, TXT, MD, CSV
"""

import logging
import os
import re
import xml.etree.ElementTree as ET
import zipfile

from infitrans.config import settings
from infitrans.utils.language_detect import (
    detect_language,
    disambiguate_chinese_variant,
    has_source_language,
)
from infitrans.utils.safe_xml import safe_fromstring, safe_read_zip_member


logger = logging.getLogger(__name__)

# ── Patterns to skip ──

_TAG_WRAPPER_RE = re.compile(r"</?tag\d+>")
_NON_LATIN_SOURCE_LANGS = frozenset(
    {"ja", "zh", "zh-TW", "ko", "th", "ar", "ru", "hi"}
)
_SHORT_UPPER_BADGE_RE = re.compile(r"^(?:[A-Z]{2,3}|FREE\s+BSD)$")
_PASCAL_IDENTIFIER_RE = re.compile(
    r"^(?:[A-Z][a-z0-9]+(?:[A-Z]+[a-z0-9]*)+|[A-Z]{2,}(?!(?:s|es)$)[a-z][A-Za-z0-9]*)$"
)

_SKIP_PATTERNS = [
    re.compile(r"^https?://"),  # URLs
    re.compile(r"^[a-zA-Z0-9._%+-]+@"),  # Emails and user@host:# shell prompts
    re.compile(r"^\$\s+[a-zA-Z0-9_./-]+"),  # Shell command blocks ($ uname -a ...)
    re.compile(r"^=\w+\("),  # Excel formulas
    re.compile(r"^[\d\s.,:%/+\-×÷()]+$"),  # Pure numbers/math
    re.compile(r"^>\s*[A-Z][A-Z0-9_.]*(?:\s+[A-Z0-9_.]*)*\s*:"),  # Terminal status prompts
    re.compile(r"^(?:FREE\s*BSD|OPEN\s*BSD|NET\s*BSD)$", re.IGNORECASE),  # OS brand logos
    re.compile(r"^`[A-Za-z0-9_./:@#$+-]+`$"),  # Standalone ASCII inline-code tokens/filenames
    re.compile(r"^_[A-Za-z0-9][A-Za-z0-9_]*$"),  # Leading-underscore program symbols (_user_id)
    re.compile(r"^[a-z][a-z0-9]*(?:[A-Z][a-z0-9]*)+$"),  # Standalone camelCase identifiers
    re.compile(r"^[A-Za-z_][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+$"),  # snake_case / SCREAMING_SNAKE_CASE
    re.compile(r"^[a-z_][a-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+$"),  # Dotted code identifiers
    re.compile(
        r"^(?:(?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+)?/[A-Za-z0-9_./{}:*?=-]+$"
    ),  # HTTP routes / API paths
]

_DOC_KANA_RE = re.compile(r"[\u3040-\u309f\u30a0-\u30ff\uff65-\uff9f]")
_DOC_HANGUL_RE = re.compile(r"[\uac00-\ud7af]")
_DOC_HAN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
_DOC_THAI_RE = re.compile(r"[\u0e00-\u0e7f]")
_DOC_ARABIC_RE = re.compile(r"[\u0600-\u06ff]")
_DOC_CYRILLIC_RE = re.compile(r"[\u0400-\u04ff]")
_DOC_DEVANAGARI_RE = re.compile(r"[\u0900-\u097f\ua8e0-\ua8ff]")


def _normalize_lang_code(lang: str | None) -> str:
    raw = (lang or "auto").strip()
    if raw.lower() in ("zh-tw", "zh_tw", "zh-hant", "zh-hk", "zh_hk"):
        return "zh-TW"
    if raw.lower() in ("zh-cn", "zh_cn", "zh-hans"):
        return "zh"
    return raw.lower()


def _is_translatable(
    text: str,
    source_lang: str | None = None,
    *,
    seg_type: str | None = None,
) -> bool:
    """Check if text should be translated.

    A segment is translatable if:
    1. It contains meaningful visible text after stripping inline <tagN> wrappers.
    2. It is not a standalone URL, formula, shell prompt, or ASCII API/code identifier.
    3. It contains source language characters OR is detected as a
       non-target language. This allows cross-language translation
       (e.g., DE→VI, AR→VI) without requiring SOURCE_LANG to match
       every input file's actual language.
    """
    if not text:
        return False

    stripped = _TAG_WRAPPER_RE.sub("", text).strip()
    if not stripped:
        return False

    # Skip known non-translatable patterns
    for pattern in _SKIP_PATTERNS:
        if pattern.match(stripped):
            return False

    # Skip standalone PascalCase code/API identifiers (e.g. GetFAQCategories, UserInfo)
    # except on Excel sheet tab names where space-free PascalCase titles (EnglishSheet) are common.
    if seg_type != "sheet_name" and _PASCAL_IDENTIFIER_RE.match(stripped):
        return False

    src_lang = _normalize_lang_code(
        source_lang if source_lang is not None else settings.SOURCE_LANG
    )

    # Standalone 2-3 letter uppercase ASCII badges/acronyms (e.g. PS, FW, API, AI, FREE BSD)
    # inside non-Latin documents are technical identifiers, not prose words.
    if (
        src_lang in _NON_LATIN_SOURCE_LANGS
        and _SHORT_UPPER_BADGE_RE.match(stripped)
    ):
        return False

    # Fast path: if text contains configured source language chars, accept
    if has_source_language(stripped, src_lang):
        return True

    # Slow path: auto-detect language. Accept if it's NOT the target language
    # (i.e., it still needs translation). This handles cross-language inputs
    # where SOURCE_LANG doesn't match the file's actual language.
    target_norm = _normalize_lang_code(settings.TARGET_LANG)
    detected = detect_language(stripped)
    if detected and _normalize_lang_code(detected) != target_norm:
        return True

    # For Latin-script languages that detect_language may return None for,
    # accept any text that has enough alphabetic characters (not pure symbols/numbers)
    alpha_count = sum(1 for c in stripped if c.isalpha())
    if alpha_count >= 2:
        return True

    return False


def _infer_doc_source_lang(segments: list[dict]) -> str:
    """Resolve effective document source language when settings.SOURCE_LANG is 'auto'."""
    cfg = _normalize_lang_code(settings.SOURCE_LANG)
    if cfg != "auto" and any(
        has_source_language(_TAG_WRAPPER_RE.sub("", s.get("text", "")), cfg)
        for s in segments
    ):
        return cfg
    kana = hangul = han = thai = arabic = cyrillic = devanagari = 0
    han_samples: list[str] = []
    for seg in segments:
        txt = _TAG_WRAPPER_RE.sub("", seg.get("text", ""))
        if _DOC_KANA_RE.search(txt):
            kana += 1
        if _DOC_HANGUL_RE.search(txt):
            hangul += 1
        if _DOC_HAN_RE.search(txt):
            han += 1
            if len(han_samples) < 40:
                han_samples.append(txt)
        if _DOC_THAI_RE.search(txt):
            thai += 1
        if _DOC_ARABIC_RE.search(txt):
            arabic += 1
        if _DOC_CYRILLIC_RE.search(txt):
            cyrillic += 1
        if _DOC_DEVANAGARI_RE.search(txt):
            devanagari += 1
    if kana >= 1:
        return "ja"
    if hangul >= 2:
        return "ko"
    if han >= 2 or (han == 1 and len(segments) <= 4):
        return disambiguate_chinese_variant("\n".join(han_samples))
    if devanagari >= 2 or (devanagari == 1 and len(segments) <= 4):
        return "hi"
    if thai >= 2:
        return "th"
    if arabic >= 2:
        return "ar"
    if cyrillic >= 2:
        return "ru"
    return "auto"


def _filter_non_latin_badges(segments: list[dict]) -> list[dict]:
    """Filter standalone uppercase ASCII badges and Latin-only metadata/chrome in non-Latin docs."""
    doc_lang = _infer_doc_source_lang(segments)
    if doc_lang not in _NON_LATIN_SOURCE_LANGS:
        return segments
    filtered: list[dict] = []
    for s in segments:
        if s.get("type") in ("header_footer", "metadata", "data_validation"):
            if not has_source_language(s["text"], doc_lang):
                continue
        if _is_translatable(
            s["text"], source_lang=doc_lang, seg_type=s.get("type")
        ):
            filtered.append(s)
    return filtered


def _dedup_segments(segments: list[dict]) -> list[dict]:
    """Remove duplicate segments (same text), keeping first occurrence.

    Args:
        segments: List of segment dicts with 'text' field.

    Returns:
        Deduplicated list preserving order.
    """
    seen: set[str] = set()
    result: list[dict] = []
    for seg in segments:
        key = seg["text"].strip()
        if key not in seen:
            seen.add(key)
            result.append(seg)
    return result


# ── DOCX Extractor ──


# Namespaces map
NS = {
    "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "p": "http://schemas.openxmlformats.org/presentationml/2006/main",
    "main": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "c": "http://schemas.openxmlformats.org/drawingml/2006/chart",
    "x14": "http://schemas.microsoft.com/office/spreadsheetml/2009/9/main",
    "xm": "http://schemas.microsoft.com/office/excel/2006/main",
    "dc": "http://purl.org/dc/elements/1.1/",
    "cp": "http://schemas.openxmlformats.org/package/2006/metadata/core-properties",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
}


_CORE_GENERATOR_BOILERPLATE_RE = re.compile(
    r"^generated\s+(?:by|using)\s+python-(?:docx|pptx|xlsx)\b", re.IGNORECASE
)


def _extract_ooxml_core_metadata(z: zipfile.ZipFile) -> list[dict]:
    """Extract translatable dc:title/subject/description and cp:keywords/category from docProps/core.xml."""
    if "docProps/core.xml" not in z.namelist():
        return []
    out: list[dict] = []
    try:
        root = safe_fromstring(
            safe_read_zip_member(z, "docProps/core.xml"), "docProps/core.xml"
        )
        for qname, label in (
            (f"{{{NS['dc']}}}title", "title"),
            (f"{{{NS['dc']}}}subject", "subject"),
            (f"{{{NS['dc']}}}description", "description"),
            (f"{{{NS['cp']}}}keywords", "keywords"),
            (f"{{{NS['cp']}}}category", "category"),
        ):
            el = root.find(qname)
            if el is not None and el.text and el.text.strip():
                val = el.text.strip()
                if _CORE_GENERATOR_BOILERPLATE_RE.match(val):
                    continue
                if _is_translatable(val):
                    out.append(
                        {
                            "text": val,
                            "location": f"docProps/core.xml:{label}",
                            "type": "metadata",
                        }
                    )
    except ET.ParseError:
        pass
    return out

_MAX_INLINE_TAGS = settings.MAX_INLINE_TAGS
_MAX_SEG_CHARS = settings.MAX_SEGMENT_CHARS
_SENTENCE_END_SPLIT_RE = re.compile(
    r"(?:(?<=[。！？।])\s*|(?<!\b[A-Z])(?<=[.!?])\s+)"
)


def _split_long_segment(text: str, location: str, seg_type: str) -> list[dict]:
    """Split a long text segment at multilingual sentence boundaries."""
    if len(text) <= _MAX_SEG_CHARS:
        return [{"text": text, "location": location, "type": seg_type}]

    parts: list[str] = []
    pos = 0
    for m in _SENTENCE_END_SPLIT_RE.finditer(text):
        parts.append(text[pos : m.end()])
        pos = m.end()
    if pos < len(text):
        parts.append(text[pos:])

    chunks: list[dict] = []
    current = ""
    for part in parts:
        if not part:
            continue
        if current and len(current) + len(part) > _MAX_SEG_CHARS:
            chunks.append(
                {
                    "text": current.strip(),
                    "location": f"{location}[p{len(chunks)}]",
                    "type": seg_type,
                }
            )
            current = part
        else:
            current += part
    if current.strip():
        chunks.append(
            {
                "text": current.strip(),
                "location": f"{location}[p{len(chunks)}]",
                "type": seg_type,
            }
        )

    return (
        chunks if chunks else [{"text": text, "location": location, "type": seg_type}]
    )


def extract_docx(file_path: str) -> list[dict]:
    """Extract all translatable text from a DOCX file using Native Zip XML parsing."""
    from infitrans.engine.reconstructor._ooxml import (
        build_docx_paragraph_plan,
        is_pptx_icon_run,
        iter_chart_string_values,
        iter_docx_run_spans,
    )

    segments = []
    with zipfile.ZipFile(file_path, "r") as z:
        for filename in [
            n for n in z.namelist() if n.startswith("word/") and n.endswith(".xml")
        ]:
            if "/_rels/" in filename:
                continue
            try:
                root = safe_fromstring(safe_read_zip_member(z, filename), filename)

                if filename.startswith("word/charts/"):
                    for rich_idx, rich in enumerate(root.iter(f"{{{NS['c']}}}rich")):
                        for p_idx, p in enumerate(rich.iter(f"{{{NS['a']}}}p")):
                            full_text = _extract_drawingml_para(p, is_pptx_icon_run)
                            if full_text and _is_translatable(full_text):
                                segments.append(
                                    {
                                        "text": full_text,
                                        "location": f"{filename}:rich[{rich_idx}]:p[{p_idx}]",
                                        "type": "chart",
                                    }
                                )
                    for loc_sfx, v_el in iter_chart_string_values(root):
                        val = (v_el.text or "").strip()
                        if val and _is_translatable(val):
                            segments.append(
                                {
                                    "text": val,
                                    "location": f"{filename}:{loc_sfx}",
                                    "type": "chart",
                                }
                            )
                    continue

                if filename.startswith("word/diagrams/"):
                    for p_idx, p in enumerate(root.iter(f"{{{NS['a']}}}p")):
                        full_text = _extract_drawingml_para(p, is_pptx_icon_run)
                        if full_text and _is_translatable(full_text):
                            segments.append(
                                {
                                    "text": full_text,
                                    "location": f"{filename}:p[{p_idx}]",
                                    "type": "drawing",
                                }
                            )
                    continue

                for p_idx, (p, allowed_ids) in enumerate(iter_docx_run_spans(root)):
                    plan = build_docx_paragraph_plan(
                        p,
                        max_inline_tags=settings.MAX_INLINE_TAGS,
                        max_seg_chars=settings.MAX_SEGMENT_CHARS,
                        allowed_child_ids=allowed_ids,
                    )
                    if not plan.chunks:
                        continue
                    location = f"{filename}:p[{p_idx}]"
                    if len(plan.chunks) == 1:
                        chunk_txt = plan.chunks[0].text
                        if chunk_txt and _is_translatable(chunk_txt):
                            segments.append(
                                {
                                    "text": chunk_txt,
                                    "location": location,
                                    "type": "body",
                                }
                            )
                    else:
                        for c_idx, chunk in enumerate(plan.chunks):
                            if chunk.text and _is_translatable(chunk.text):
                                segments.append(
                                    {
                                        "text": chunk.text,
                                        "location": f"{location}[p{c_idx}]",
                                        "type": "body",
                                    }
                                )
            except ET.ParseError:
                pass

        segments.extend(_extract_ooxml_core_metadata(z))

    result = _dedup_segments(_filter_non_latin_badges(segments))
    logger.info(f"DOCX Native extraction: {len(result)} segments from {file_path}")
    return result


# ── XLSX Extractor ──

_XLSX_DV_TEXT_ATTRS = ("promptTitle", "prompt", "errorTitle", "error")
_XLSX_HF_CHILDREN = (
    "oddHeader",
    "oddFooter",
    "evenHeader",
    "evenFooter",
    "firstHeader",
    "firstFooter",
)


def _extract_drawingml_para(p: ET.Element, icon_filter_fn) -> str:
    """Serialize a DrawingML <a:p> paragraph with inline <tagN> wrappers."""
    from infitrans.engine.reconstructor._ooxml import _CITATION_PAT

    runs: list[str] = []
    tag_idx = 1
    for r in p.findall("a:r", NS):
        if icon_filter_fn(r):
            continue
        t = r.find("a:t", NS)
        if t is not None and t.text:
            if r.find("a:rPr", NS) is not None or _CITATION_PAT.match(t.text.strip()):
                runs.append(f"<tag{tag_idx}>{t.text}</tag{tag_idx}>")
                tag_idx += 1
            else:
                runs.append(t.text)
    return "".join(runs).strip()


def extract_xlsx(file_path: str) -> list[dict]:
    """Extract all translatable text from an XLSX file using Native Zip XML parsing."""
    from infitrans.engine.reconstructor._ooxml import (
        HF_VERSION_RE,
        is_pptx_icon_run,
        iter_chart_string_values,
        parse_dv_list_literal,
        read_xlsx_dv_spills,
        tokenize_excel_header_footer,
    )

    segments = []
    with zipfile.ZipFile(file_path, "r") as z:
        dv_spill_map = dict(read_xlsx_dv_spills(z))
        internal_dv_sheets: set[str] = set()
        rid_targets: dict[str, str] = {}
        import posixpath

        if "xl/_rels/workbook.xml.rels" in z.namelist():
            try:
                rels_root = safe_fromstring(
                    safe_read_zip_member(z, "xl/_rels/workbook.xml.rels"),
                    "xl/_rels/workbook.xml.rels",
                )
                for rel in rels_root:
                    rid = rel.get("Id") or ""
                    raw_tgt = (rel.get("Target") or "").strip()
                    if rid and raw_tgt:
                        rid_targets[rid] = (
                            posixpath.normpath(raw_tgt.lstrip("/"))
                            if raw_tgt.startswith("/")
                            else posixpath.normpath(posixpath.join("xl", raw_tgt))
                        )
            except ET.ParseError:
                pass

        # --- 1. Extract sheet names from workbook.xml ---
        if "xl/workbook.xml" in z.namelist():
            try:
                root = safe_fromstring(
                    safe_read_zip_member(z, "xl/workbook.xml"), "xl/workbook.xml"
                )
                for idx, sheet in enumerate(root.iter(f"{{{NS['main']}}}sheet")):
                    name = sheet.get("name", "")
                    if name == "_InfiTrans_DV" or re.match(r"^_InfiTrans_DV\d+$", name):
                        rid = sheet.get(f"{{{NS['r']}}}id") or ""
                        if rid in rid_targets:
                            internal_dv_sheets.add(rid_targets[rid])
                        continue
                    if name and _is_translatable(name, seg_type="sheet_name"):
                        segments.append(
                            {
                                "text": name,
                                "location": f"xl/workbook.xml:sheet[{idx}]",
                                "type": "sheet_name",
                            }
                        )
            except ET.ParseError:
                pass

        # --- 2. Extract text from sharedStrings + worksheets + drawings/diagrams + charts + comments ---
        target_files = [
            n
            for n in z.namelist()
            if n not in internal_dv_sheets
            and (
                n == "xl/sharedStrings.xml"
                or (n.startswith(("xl/drawings/", "xl/diagrams/")) and n.endswith(".xml"))
                or (n.startswith("xl/charts/") and n.endswith(".xml"))
                or (n.startswith("xl/comments") and n.endswith(".xml"))
                or (n.startswith("xl/worksheets/") and n.endswith(".xml"))
            )
        ]
        for filename in target_files:
            try:
                root = safe_fromstring(safe_read_zip_member(z, filename), filename)

                if filename == "xl/sharedStrings.xml":
                    for idx, si in enumerate(root.findall("main:si", NS)):
                        runs = []
                        t = si.find("main:t", NS)
                        if t is not None and t.text:
                            runs.append(t.text)

                        tag_idx = 1
                        for r in si.findall("main:r", NS):
                            rt = r.find("main:t", NS)
                            if rt is not None and rt.text:
                                # In xlsx, rich text wraps <r><t>text</t></r>
                                if r.find("main:rPr", NS) is not None:
                                    runs.append(
                                        f"<tag{tag_idx}>{rt.text}</tag{tag_idx}>"
                                    )
                                    tag_idx += 1
                                else:
                                    runs.append(rt.text)

                        full_text = "".join(runs).strip()
                        if full_text and _is_translatable(full_text):
                            segments.append(
                                {
                                    "text": full_text,
                                    "location": f"{filename}:si[{idx}]",
                                    "type": "body",
                                }
                            )

                elif filename.startswith("xl/worksheets/") and filename.endswith(
                    ".xml"
                ):
                    for idx, c in enumerate(root.iter(f"{{{NS['main']}}}c")):
                        if c.get("t") == "inlineStr":
                            is_node = c.find("main:is", NS)
                            if is_node is not None:
                                runs = []
                                t = is_node.find("main:t", NS)
                                if t is not None and t.text:
                                    runs.append(t.text)

                                tag_idx = 1
                                for r in is_node.findall("main:r", NS):
                                    rt = r.find("main:t", NS)
                                    if rt is not None and rt.text:
                                        if r.find("main:rPr", NS) is not None:
                                            runs.append(
                                                f"<tag{tag_idx}>{rt.text}</tag{tag_idx}>"
                                            )
                                            tag_idx += 1
                                        else:
                                            runs.append(rt.text)

                                full_text = "".join(runs).strip()
                                if full_text and _is_translatable(full_text):
                                    segments.append(
                                        {
                                            "text": full_text,
                                            "location": f"{filename}:is[{idx}]",
                                            "type": "body",
                                        }
                                    )

                    # Data validations (standard + x14 extension)
                    for dv_idx, dv in enumerate(
                        root.iter(f"{{{NS['main']}}}dataValidation")
                    ):
                        for attr in _XLSX_DV_TEXT_ATTRS:
                            aval = (dv.get(attr) or "").strip()
                            if aval and _is_translatable(aval):
                                segments.append(
                                    {
                                        "text": aval,
                                        "location": f"{filename}:dv[{dv_idx}]:@{attr}",
                                        "type": "data_validation",
                                    }
                                )
                        if (dv.get("type") or "") == "list":
                            f1 = dv.find("main:formula1", NS)
                            raw_f1 = f1.text if f1 is not None else None
                            items = parse_dv_list_literal(raw_f1)
                            if items is None and raw_f1:
                                dv_key = raw_f1.strip().lstrip("=")
                                items = dv_spill_map.get(dv_key)
                            if items:
                                for i_idx, item in enumerate(items):
                                    clean = item.strip()
                                    if clean and _is_translatable(clean):
                                        segments.append(
                                            {
                                                "text": clean,
                                                "location": f"{filename}:dv[{dv_idx}]:item[{i_idx}]",
                                                "type": "data_validation",
                                            }
                                        )

                    for dv_idx, dv in enumerate(
                        root.iter(f"{{{NS['x14']}}}dataValidation")
                    ):
                        for attr in _XLSX_DV_TEXT_ATTRS:
                            aval = (dv.get(attr) or "").strip()
                            if aval and _is_translatable(aval):
                                segments.append(
                                    {
                                        "text": aval,
                                        "location": f"{filename}:x14dv[{dv_idx}]:@{attr}",
                                        "type": "data_validation",
                                    }
                                )
                            ch_el = dv.find(f"x14:{attr}", NS)
                            if ch_el is not None:
                                xm_f = ch_el.find("xm:f", NS)
                                if xm_f is not None:
                                    raw_v = (xm_f.text or "").strip()
                                    if (
                                        len(raw_v) >= 2
                                        and raw_v.startswith('"')
                                        and raw_v.endswith('"')
                                    ):
                                        cval = raw_v[1:-1].replace('""', '"').strip()
                                    else:
                                        cval = ""
                                else:
                                    cval = (ch_el.text or "").strip()
                                if cval and _is_translatable(cval):
                                    segments.append(
                                        {
                                            "text": cval,
                                            "location": f"{filename}:x14dv[{dv_idx}]:{attr}",
                                            "type": "data_validation",
                                        }
                                    )
                        if (dv.get("type") or "") == "list":
                            f1_xm = dv.find("x14:formula1/xm:f", NS)
                            raw_f1 = (
                                f1_xm.text
                                if f1_xm is not None
                                else (
                                    f1_el.text
                                    if (f1_el := dv.find("x14:formula1", NS))
                                    is not None
                                    else None
                                )
                            )
                            items = parse_dv_list_literal(raw_f1)
                            if items is None and raw_f1:
                                dv_key = raw_f1.strip().lstrip("=")
                                items = dv_spill_map.get(dv_key)
                            if items:
                                for i_idx, item in enumerate(items):
                                    clean = item.strip()
                                    if clean and _is_translatable(clean):
                                        segments.append(
                                            {
                                                "text": clean,
                                                "location": f"{filename}:x14dv[{dv_idx}]:item[{i_idx}]",
                                                "type": "data_validation",
                                            }
                                        )

                    # Print header / footer strings
                    for hf in root.iter(f"{{{NS['main']}}}headerFooter"):
                        for child_name in _XLSX_HF_CHILDREN:
                            child = hf.find(f"main:{child_name}", NS)
                            if child is not None and child.text:
                                for t_idx, (is_ctrl, piece) in enumerate(
                                    tokenize_excel_header_footer(child.text)
                                ):
                                    if is_ctrl:
                                        continue
                                    core = piece.strip()
                                    if (
                                        not core
                                        or HF_VERSION_RE.match(core)
                                        or not _is_translatable(core)
                                    ):
                                        continue
                                    segments.append(
                                        {
                                            "text": core,
                                            "location": f"{filename}:{child_name}[{t_idx}]",
                                            "type": "header_footer",
                                        }
                                    )

                elif filename.startswith(("xl/drawings/", "xl/diagrams/")):
                    for p_idx, p in enumerate(root.iter(f"{{{NS['a']}}}p")):
                        full_text = _extract_drawingml_para(p, is_pptx_icon_run)
                        if full_text and _is_translatable(full_text):
                            segments.append(
                                {
                                    "text": full_text,
                                    "location": f"{filename}:p[{p_idx}]",
                                    "type": "drawing",
                                }
                            )

                elif filename.startswith("xl/charts/"):
                    for rich_idx, rich in enumerate(root.iter(f"{{{NS['c']}}}rich")):
                        for p_idx, p in enumerate(rich.iter(f"{{{NS['a']}}}p")):
                            full_text = _extract_drawingml_para(p, is_pptx_icon_run)
                            if full_text and _is_translatable(full_text):
                                segments.append(
                                    {
                                        "text": full_text,
                                        "location": f"{filename}:rich[{rich_idx}]:p[{p_idx}]",
                                        "type": "chart",
                                    }
                                )
                    for loc_sfx, v_el in iter_chart_string_values(root):
                        val = (v_el.text or "").strip()
                        if val and _is_translatable(val):
                            segments.append(
                                {
                                    "text": val,
                                    "location": f"{filename}:{loc_sfx}",
                                    "type": "chart",
                                }
                            )

                # --- XLSX Comments (xl/comments*.xml) ---
                elif filename.startswith("xl/comments"):
                    # Comments use <text> elements with <r><t> runs
                    text_tag = f"{{{NS['main']}}}text"
                    for t_idx, text_elem in enumerate(root.iter(text_tag)):
                        runs = []
                        # Direct <t> child
                        t = text_elem.find("main:t", NS)
                        if t is not None and t.text:
                            runs.append(t.text)
                        # Rich text <r><t> children
                        tag_idx = 1
                        for r in text_elem.findall("main:r", NS):
                            rt = r.find("main:t", NS)
                            if rt is not None and rt.text:
                                if r.find("main:rPr", NS) is not None:
                                    runs.append(
                                        f"<tag{tag_idx}>{rt.text}</tag{tag_idx}>"
                                    )
                                    tag_idx += 1
                                else:
                                    runs.append(rt.text)
                        full_text = "".join(runs).strip()
                        if full_text and _is_translatable(full_text):
                            segments.append(
                                {
                                    "text": full_text,
                                    "location": f"{filename}:text[{t_idx}]",
                                    "type": "comment",
                                }
                            )

            except ET.ParseError:
                pass

        if "xl/styles.xml" in z.namelist():
            try:
                from infitrans.engine.reconstructor.xlsx import (
                    extract_custom_numfmt_literals,
                )

                st_root = safe_fromstring(
                    safe_read_zip_member(z, "xl/styles.xml"), "xl/styles.xml"
                )
                for nf_idx, nf in enumerate(
                    st_root.iter(f"{{{NS['main']}}}numFmt")
                ):
                    fc = nf.get("formatCode") or ""
                    for lit_idx, lit in enumerate(
                        extract_custom_numfmt_literals(fc)
                    ):
                        if _is_translatable(lit):
                            segments.append(
                                {
                                    "text": lit,
                                    "location": f"xl/styles.xml:numFmt[{nf_idx}]:lit[{lit_idx}]",
                                    "type": "numfmt",
                                }
                            )
            except ET.ParseError:
                pass

        segments.extend(_extract_ooxml_core_metadata(z))

    result = _dedup_segments(_filter_non_latin_badges(segments))
    logger.info(f"XLSX Native extraction: {len(result)} segments from {file_path}")
    return result


# ── PPTX Extractor ──


_PPTX_MASTER_PREFIXES = (
    "ppt/slideMasters/",
    "ppt/slideLayouts/",
    "ppt/notesMasters/",
    "ppt/handoutMasters/",
)


def _is_icon_run_pptx(r_elem: ET.Element) -> bool:
    """Return True if a DrawingML <a:r> uses a symbol/ligature icon typeface."""
    from infitrans.engine.reconstructor._ooxml import is_pptx_icon_run

    return is_pptx_icon_run(r_elem)


def extract_pptx(file_path: str) -> list[dict]:
    """Extract all translatable text from a PPTX file using Native Zip XML parsing."""
    from infitrans.engine.reconstructor._ooxml import (
        is_pptx_icon_run,
        iter_chart_string_values,
    )

    segments = []
    with zipfile.ZipFile(file_path, "r") as z:
        for filename in [
            n for n in z.namelist() if n.startswith("ppt/") and n.endswith(".xml")
        ]:
            if "/_rels/" in filename:
                continue
            try:
                root = safe_fromstring(safe_read_zip_member(z, filename), filename)

                # Legacy PPTX comments (`ppt/comments/comment*.xml` use <p:cm><p:text>)
                if filename.startswith("ppt/comments/"):
                    for t_idx, txt_el in enumerate(root.iter(f"{{{NS['p']}}}text")):
                        if txt_el.text and txt_el.text.strip():
                            val = txt_el.text.strip()
                            if _is_translatable(val):
                                segments.append(
                                    {
                                        "text": val,
                                        "location": f"{filename}:text[{t_idx}]",
                                        "type": "comment",
                                    }
                                )
                    continue

                if filename.startswith("ppt/charts/"):
                    for rich_idx, rich in enumerate(root.iter(f"{{{NS['c']}}}rich")):
                        for p_idx, p in enumerate(rich.iter(f"{{{NS['a']}}}p")):
                            full_text = _extract_drawingml_para(p, is_pptx_icon_run)
                            if full_text and _is_translatable(full_text):
                                segments.append(
                                    {
                                        "text": full_text,
                                        "location": f"{filename}:rich[{rich_idx}]:p[{p_idx}]",
                                        "type": "chart",
                                    }
                                )
                    for loc_sfx, v_el in iter_chart_string_values(root):
                        val = (v_el.text or "").strip()
                        if val and _is_translatable(val):
                            segments.append(
                                {
                                    "text": val,
                                    "location": f"{filename}:{loc_sfx}",
                                    "type": "chart",
                                }
                            )
                    continue

                # Skip built-in PowerPoint template placeholder prompts in masters/layouts
                # (e.g. "Click to edit Master title style") while keeping custom master footers.
                template_ph_paras: set[int] = set()
                if filename.startswith(_PPTX_MASTER_PREFIXES):
                    for sp in root.iter(f"{{{NS['p']}}}sp"):
                        if sp.find("p:nvSpPr/p:nvPr/p:ph", NS) is not None:
                            for mp in sp.iter(f"{{{NS['a']}}}p"):
                                template_ph_paras.add(id(mp))

                for p_idx, p in enumerate(root.iter(f"{{{NS['a']}}}p")):
                    if id(p) in template_ph_paras:
                        continue
                    full_text = _extract_drawingml_para(p, is_pptx_icon_run)
                    if full_text and _is_translatable(full_text):
                        segments.append(
                            {
                                "text": full_text,
                                "location": f"{filename}:p[{p_idx}]",
                                "type": "body",
                            }
                        )
            except ET.ParseError:
                pass

        segments.extend(_extract_ooxml_core_metadata(z))

    result = _dedup_segments(_filter_non_latin_badges(segments))
    logger.info(f"PPTX Native extraction: {len(result)} segments from {file_path}")
    return result


# ── ASCII Diagram Support ──

# Box-drawing characters used in ASCII diagrams
_BOX_CHARS = set("┌┐└┘│├┤─┬┴┼╔╗╚╝║╠╣═╦╩╬+|")
_DIAG_BOX_TOP_RE = re.compile(r"┌─+┐")
_DIAG_BOX_BOT_RE = re.compile(r"└[─┬┴┼]+┘")
_MAX_COMPACT_BOX_WIDTH = 24

_JP_CHAR_CLASS = (
    r"[\u3040-\u309F\u30A0-\u30FF\u4E00-\u9FFF"
    r"\uFF10-\uFF19\uFF21-\uFF5A\uFF65-\uFF9F]"
)

# Regex to extract Japanese text tokens from diagram lines.
# Allows an embedded ASCII identifier (e.g. '一部が Approver 兼任') ONLY when
# flanked on both sides by Japanese characters within <=2 spaces.
_JP_TOKEN_RE = re.compile(
    rf"({_JP_CHAR_CLASS}+"
    rf"(?:(?:[ \t\u3000]*{_JP_CHAR_CLASS}+)|(?:[ \u3000]{{0,2}}[A-Za-z0-9_.-]+[ \u3000]{{0,2}}{_JP_CHAR_CLASS}+))*)"
)
# Balanced parenthetical [ASCII modifier + JP head] phrase (e.g. '(Office OS 運営)')
_JP_PAREN_PHRASE_RE = re.compile(
    rf"(?<=[(\uff08])([A-Za-z0-9_.-]+(?: [A-Za-z0-9_.-]+){{0,2}} {_JP_CHAR_CLASS}+(?:[ \u3000]?{_JP_CHAR_CLASS}+)*)(?=[)\uff09])"
)


def _has_diagram_source_text(text: str) -> bool:
    """Return True if a diagram token/box contains translatable source-language text."""
    if has_source_language(text, settings.SOURCE_LANG):
        return True
    if settings.SOURCE_LANG == "auto":
        detected = detect_language(text)
        if detected and detected != settings.TARGET_LANG:
            return True
    return False


def _is_diagram_block(lines: list[str], start: int, end: int) -> bool:
    """Check if a code block contains ASCII diagram art."""
    for j in range(start + 1, end):
        if any(c in lines[j] for c in _BOX_CHARS):
            return True
    return False


def _split_diagram_cells(line: str, num_boxes: int) -> list[str]:
    """Split a diagram row on │ to extract inner cell strings by box order."""
    parts = line.split("│")
    n = len(parts) - 1
    if n >= 2 * num_boxes + 2:
        return [
            parts[2 + 2 * i] if 2 + 2 * i < len(parts) else ""
            for i in range(num_boxes)
        ]
    if n >= 2 * num_boxes:
        return [
            parts[1 + 2 * i] if 1 + 2 * i < len(parts) else ""
            for i in range(num_boxes)
        ]
    return [""] * num_boxes


def _mask_covered_diagram_cells(
    line: str, num_boxes: int, covered_boxes: set[int]
) -> str:
    """Blank out box cells already extracted as 2D diagram_box units."""
    parts = line.split("│")
    n = len(parts) - 1
    cell_start = 2 if n >= 2 * num_boxes + 2 else (1 if n >= 2 * num_boxes else -1)
    if cell_start < 0:
        return line
    for bi in covered_boxes:
        p_idx = cell_start + 2 * bi
        if p_idx < len(parts):
            parts[p_idx] = " " * len(parts[p_idx])
    return "│".join(parts)


def _join_box_lines(non_empty: list[str]) -> str:
    """Join multi-line text inside a compact box without breaking CJK compounds."""
    if not non_empty:
        return ""
    acc = non_empty[0]
    for nxt in non_empty[1:]:
        sep = " " if (acc[-1].isascii() and acc[-1].isalnum()) else ""
        acc = f"{acc}{sep}{nxt}"
    return acc


def _is_outer_diagram_container_top(
    lines: list[str], idx: int, end: int, top_matches: list[re.Match]
) -> bool:
    """True only when lines[idx] is a single outer container border wrapping nested boxes."""
    if len(top_matches) != 1:
        return False
    stripped = lines[idx].rstrip("\n").strip()
    if stripped != top_matches[0].group(0):
        return False
    for j in range(idx + 1, min(idx + 60, end)):
        s = lines[j].rstrip("\n").strip()
        if (
            s.startswith("└")
            and s.endswith("┘")
            and "│" not in s
            and len(_DIAG_BOX_BOT_RE.findall(s)) == 1
        ):
            return any("┌" in lines[k] for k in range(idx + 1, j))
    return False


def _detect_diagram_boxes_2d(
    lines: list[str], start: int, end: int
) -> tuple[dict[int, list[dict]], dict[int, tuple[int, set[int]]]]:
    """Detect compact multi-row ASCII boxes (┌──┐..└──┘) inside a diagram block.

    Returns:
        (boxes_by_first_row, covered_by_line) where:
        - boxes_by_first_row maps r1 -> list of 'diagram_box' segment dicts
        - covered_by_line maps line_idx -> (num_boxes, set_of_covered_box_indices)
    """
    boxes_by_r1: dict[int, list[dict]] = {}
    covered_by_line: dict[int, tuple[int, set[int]]] = {}

    idx = start + 1
    while idx < end:
        top_matches = list(_DIAG_BOX_TOP_RE.finditer(lines[idx]))
        if not top_matches:
            idx += 1
            continue

        if _is_outer_diagram_container_top(lines, idx, end, top_matches):
            idx += 1
            continue

        num_boxes = len(top_matches)
        orig_widths = [m.end() - m.start() - 2 for m in top_matches]

        bottom_idx = None
        for j in range(idx + 1, min(idx + 15, end)):
            if len(_DIAG_BOX_BOT_RE.findall(lines[j])) == num_boxes:
                bottom_idx = j
                break

        if bottom_idx is None:
            idx += 1
            continue

        content_rows = list(range(idx + 1, bottom_idx))
        if len(content_rows) < 2:
            idx = bottom_idx + 1
            continue

        rows_cells = [_split_diagram_cells(lines[r], num_boxes) for r in content_rows]
        r1, r2 = content_rows[0], content_rows[-1]

        for bi in range(num_boxes):
            if orig_widths[bi] > _MAX_COMPACT_BOX_WIDTH:
                continue
            non_empty = [
                rows_cells[ri][bi].strip()
                for ri in range(len(content_rows))
                if rows_cells[ri][bi].strip()
            ]
            if not non_empty:
                continue
            joined = _join_box_lines(non_empty)
            if not _has_diagram_source_text(joined):
                continue

            boxes_by_r1.setdefault(r1, []).append(
                {
                    "text": joined,
                    "location": f"box[{r1}:{r2}:{bi}:{num_boxes}]",
                    "type": "diagram_box",
                }
            )
            for r in content_rows:
                _, cov = covered_by_line.setdefault(r, (num_boxes, set()))
                cov.add(bi)

        idx = bottom_idx + 1

    return boxes_by_r1, covered_by_line


def _extract_diagram_tokens(line: str, line_idx: int) -> list[dict]:
    """Extract individual Japanese tokens from a diagram line."""
    found: list[tuple[int, str]] = []
    masked_chars = list(line)
    for m in _JP_PAREN_PHRASE_RE.finditer(line):
        found.append((m.start(1), m.group(1)))
        for idx in range(m.start(1), m.end(1)):
            masked_chars[idx] = " "
    masked_line = "".join(masked_chars)
    for m in _JP_TOKEN_RE.finditer(masked_line):
        found.append((m.start(0), m.group(0)))
    found.sort(key=lambda x: x[0])

    segments = []
    for _pos, token in found:
        token = token.strip()
        if not token:
            continue

        if _has_diagram_source_text(token):
            segments.append(
                {
                    "text": token,
                    "location": f"line[{line_idx}]",
                    "type": "diagram_token",
                }
            )
    return segments


# ── Plaintext Extractor (TXT, MD, CSV) ──


def extract_plaintext(file_path: str) -> list[dict]:
    """Extract translatable lines from a plaintext file."""
    with open(file_path, "r", encoding="utf-8", errors="replace") as f:
        lines = f.readlines()

    # Pre-scan: find all code block ranges and classify them
    code_blocks: list[tuple[int, int, bool]] = []  # (start, end, is_diagram)
    fence_stack: list[int] = []

    for i, line in enumerate(lines):
        s_fence = line.strip()
        if s_fence.startswith("```") or s_fence.startswith("~~~"):
            if fence_stack:
                start = fence_stack.pop()
                is_diag = _is_diagram_block(lines, start, i)
                code_blocks.append((start, i, is_diag))
            else:
                fence_stack.append(i)

    # Build lookup: line_index → (in_code, is_diagram) and pre-scan 2D diagram boxes
    line_state: dict[int, tuple[bool, bool]] = {}
    boxes_by_r1: dict[int, list[dict]] = {}
    covered_by_line: dict[int, tuple[int, set[int]]] = {}

    for start, end, is_diag in code_blocks:
        for j in range(start, end + 1):
            line_state[j] = (True, is_diag)
        if is_diag:
            b_map, c_map = _detect_diagram_boxes_2d(lines, start, end)
            boxes_by_r1.update(b_map)
            covered_by_line.update(c_map)

    segments: list[dict] = []

    for i, line in enumerate(lines):
        stripped = line.strip()

        if stripped.startswith("```") or stripped.startswith("~~~"):
            continue

        state = line_state.get(i)

        if state is not None:
            in_code, is_diagram = state

            if in_code and not is_diagram:
                continue

            if in_code and is_diagram:
                if i in boxes_by_r1:
                    segments.extend(boxes_by_r1[i])

                target_line = line
                if i in covered_by_line:
                    n_boxes, cov_set = covered_by_line[i]
                    target_line = _mask_covered_diagram_cells(line, n_boxes, cov_set)

                if _has_diagram_source_text(target_line.strip()):
                    tokens = _extract_diagram_tokens(target_line, i)
                    segments.extend(tokens)
                continue

        # Normal line (outside any code block)
        if not _is_translatable(stripped):
            continue

        # Markdown table row → extract individual cells instead of whole row
        if stripped.startswith("|") and stripped.endswith("|"):
            inner = stripped[1:-1]
            if re.match(r"^[\s\-:|]+$", inner):
                continue
            cells = inner.split("|")
            for cell_idx, cell in enumerate(cells):
                cell_text = cell.strip()
                if cell_text and _is_translatable(cell_text):
                    segments.append(
                        {
                            "text": cell_text,
                            "location": f"line[{i}]",
                            "type": "table_cell",
                            "cell_index": cell_idx,
                        }
                    )
            continue

        segments.append(
            {
                "text": stripped,
                "location": f"line[{i}]",
                "type": "body",
            }
        )

    segments = _filter_non_latin_badges(segments)
    logger.info(f"Plaintext extraction: {len(segments)} segments from {file_path}")
    return segments


# ── PDF Extractor ──


def extract_pdf(file_path: str) -> list[dict]:
    """Extract all translatable text from a PDF file using pdfplumber.

    PDF files cannot be reconstructed with formatting preserved, so the
    output document will be a plain .txt file with translated text.
    Location format: page[N]:line[M] (0-indexed page, 0-indexed line).

    Args:
        file_path: Path to the PDF file.

    Returns:
        List of segment dicts with 'text', 'location', 'type'.
    """
    try:
        import pdfplumber
    except ImportError:
        raise ImportError(
            "pdfplumber is required for PDF extraction. "
            "Install it with: pip install pdfplumber"
        )

    segments: list[dict] = []
    with pdfplumber.open(file_path) as pdf:
        for page_idx, page in enumerate(pdf.pages):
            text = page.extract_text()
            if not text:
                continue
            for line_idx, line in enumerate(text.splitlines()):
                stripped = line.strip()
                if not stripped:
                    continue
                if _is_translatable(stripped):
                    segments.append(
                        {
                            "text": stripped,
                            "location": f"page[{page_idx}]:line[{line_idx}]",
                            "type": "body",
                        }
                    )

    result = _dedup_segments(_filter_non_latin_badges(segments))
    logger.info(f"PDF extraction: {len(result)} segments from {file_path}")
    return result


# ── EPUB Extractor ──


def extract_epub(file_path: str) -> list[dict]:
    """Extract all translatable text from an EPUB 2 / EPUB 3 archive."""
    from infitrans.engine.reconstructor.epub import extract_epub as _extract_epub

    return _extract_epub(file_path)


def extract_svg(file_path: str) -> list[dict]:
    """Extract translatable `<text>`/`<tspan>` segments from a standalone SVG file."""
    from infitrans.engine.reconstructor.svg import extract_svg as _extract_svg

    return _extract_svg(file_path)


def extract_html(file_path: str) -> list[dict]:
    """Extract translatable DOM & inline SVG text from an HTML/HTM file."""
    from infitrans.engine.reconstructor.html import extract_html as _extract_html

    return _extract_html(file_path)


# ── Public dispatcher ──

EXTRACTORS = {
    "docx": extract_docx,
    "xlsx": extract_xlsx,
    "pptx": extract_pptx,
    "epub": extract_epub,
    "svg": extract_svg,
    "html": extract_html,
    "htm": extract_html,
    "pdf": extract_pdf,
    "txt": extract_plaintext,
    "md": extract_plaintext,
    "csv": extract_plaintext,
}


def extract_document(file_type: str, file_path: str) -> list[dict]:
    """Dispatch to the correct deterministic extractor.

    Args:
        file_type: File type string (docx, xlsx, pptx, epub, txt, md, csv).
        file_path: Path to the input file.

    Returns:
        List of extracted segments.

    Raises:
        ValueError: If file_type has no deterministic extractor.
        FileNotFoundError: If file_path doesn't exist.
    """
    func = EXTRACTORS.get(file_type)
    if func is None:
        raise ValueError(f"No deterministic extractor for: {file_type}")

    if not os.path.exists(file_path):
        raise FileNotFoundError(f"Input file not found: {file_path}")

    return func(file_path)
