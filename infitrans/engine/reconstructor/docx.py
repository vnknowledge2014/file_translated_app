"""DOCX (Word) deterministic reconstruction.

Strategy: Read original ZIP → replace JP text in all word/*.xml → write new ZIP.
Processes: document.xml, headers, footers, footnotes, endnotes.
All formatting (runs, styles, headers, footers, tables, textboxes) are preserved.
"""

from __future__ import annotations

import copy
import functools
import logging
import math
import os
import re
import shutil
import struct
from typing import Any, Callable
import xml.etree.ElementTree as ET
import zipfile

from infitrans.config import settings
from infitrans.utils.safe_xml import safe_fromstring, safe_read_zip_member

from ..font_metrics import (
    ICON_TYPEFACES,
    _FONT_DIRS,
    classify_font_bucket,
    has_vietnamese_ext,
    measure_text_width_pt,
    resolve_jp_font,
    resolve_non_vi_display_font,
)
from ._common import build_translation_map
from ._ooxml import (
    NS,
    _local_name,
    iter_own_paragraph_runs,
    patch_docprops_entry,
    preserve_xml_declaration,
    register_document_namespaces,
    replace_chart_string_values,
    replace_paragraph_runs,
    resolve_effective_target_lang,
)
from .epub import _EMBEDDED_IMAGE_EXTS, _maybe_translate_embedded_image

logger = logging.getLogger(__name__)

# DOCX text-bearing XML file patterns
_DOCX_XML_PATTERNS = [
    "word/document.xml",
    "word/header",
    "word/footer",
    "word/footnotes.xml",
    "word/endnotes.xml",
    "word/comments.xml",
    "word/commentsExtended.xml",
    "word/diagrams/",
    "word/charts/",
]

_DOCX_STYLE_XML_FILES = frozenset(
    {
        "word/styles.xml",
        "word/numbering.xml",
        "word/fontTable.xml",
    }
)

_OTHER_CJK_FONTS = frozenset(
    {
        "simsun",
        "nsimsun",
        "simhei",
        "kaiti",
        "fangsong",
        "pmingliu",
        "mingliu",
        "microsoft yahei",
        "microsoft jhenghei",
        "malgun gothic",
        "batang",
        "gulim",
        "dotum",
    }
)


_EMU_PER_PT = 12700.0
_DEFAULT_LR_INS_EMU = 91440  # 7.2pt
_DEFAULT_TB_INS_EMU = 45720  # 3.6pt
_WPS_NS = "http://schemas.microsoft.com/office/word/2010/wordprocessingShape"
_WP_NS = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
_VML_NS = "urn:schemas-microsoft-com:vml"
_MIN_DOCX_FONT_PT = 6.5
_MIN_FIXED_TABLE_SCALE = 0.72
_RPR_AFTER_SZ_LOCAL = frozenset(
    {
        "highlight",
        "u",
        "effect",
        "bdr",
        "shd",
        "fitText",
        "vertAlign",
        "rtl",
        "cs",
        "em",
        "lang",
        "eastAsianLayout",
        "specVanish",
        "oMath",
    }
)
_CSS_DIM_RE = re.compile(r"(?:^|;)\s*(width|height)\s*:\s*([0-9]+(?:\.[0-9]+)?)\s*(pt|in|cm|mm|px)?", re.I)


def _is_cjk_lang(lang_code: str) -> bool:
    base = (lang_code or "").strip().lower().split("-")[0].split("_")[0]
    return base in {"ja", "jp", "zh", "ko"}


# ── Pure-Python Glyph Coverage Check (optional font_resolver + TTF cmap reader) ──


def _parse_ttf_cmap_codepoints(font_path: str) -> frozenset[int] | None:
    """Read supported Unicode codepoints from a TTF/OTF/TTC font file's `cmap` table."""
    try:
        with open(font_path, "rb") as f:
            data = f.read()
        if len(data) < 12:
            return None
        tag = data[:4]
        offset_table = 0
        if tag == b"ttcf":
            if len(data) < 16:
                return None
            num_fonts = struct.unpack_from(">I", data, 8)[0]
            if num_fonts <= 0:
                return None
            offset_table = struct.unpack_from(">I", data, 12)[0]
        if offset_table + 12 > len(data):
            return None
        num_tables = struct.unpack_from(">H", data, offset_table + 4)[0]
        cmap_off = 0
        cmap_len = 0
        pos = offset_table + 12
        for _ in range(num_tables):
            if pos + 16 > len(data):
                break
            t_tag = data[pos : pos + 4]
            t_off, t_len = struct.unpack_from(">II", data, pos + 8)
            if t_tag == b"cmap":
                cmap_off, cmap_len = t_off, t_len
                break
            pos += 16
        if not cmap_off or cmap_off + 4 > len(data):
            return None
        num_sub = struct.unpack_from(">H", data, cmap_off + 2)[0]
        best_fmt4: int | None = None
        best_fmt12: int | None = None
        for i in range(num_sub):
            rec = cmap_off + 4 + i * 8
            if rec + 8 > len(data):
                break
            pid, eid, sub_rel = struct.unpack_from(">HHI", data, rec)
            sub_off = cmap_off + sub_rel
            if sub_off + 2 > len(data) or (cmap_len and sub_rel + 2 > cmap_len):
                continue
            fmt = struct.unpack_from(">H", data, sub_off)[0]
            if fmt == 12 and (pid == 3 and eid == 10 or pid == 0):
                best_fmt12 = sub_off
            elif fmt == 4 and (pid == 3 and eid == 1 or pid == 0):
                if best_fmt4 is None:
                    best_fmt4 = sub_off

        if best_fmt12 is not None and best_fmt12 + 16 <= len(data):
            n_groups = struct.unpack_from(">I", data, best_fmt12 + 12)[0]
            cps: set[int] = set()
            gpos = best_fmt12 + 16
            for _ in range(min(n_groups, 100000)):
                if gpos + 12 > len(data):
                    break
                start_cp, end_cp, start_gid = struct.unpack_from(">III", data, gpos)
                gpos += 12
                if start_gid == 0 and end_cp == start_cp:
                    continue
                if end_cp - start_cp <= 8192:
                    for cp in range(start_cp, end_cp + 1):
                        if start_gid + (cp - start_cp) > 0:
                            cps.add(cp)
            return frozenset(cps)

        if best_fmt4 is not None and best_fmt4 + 14 <= len(data):
            seg_count = struct.unpack_from(">H", data, best_fmt4 + 6)[0] // 2
            end_pos = best_fmt4 + 14
            start_pos = end_pos + seg_count * 2 + 2
            delta_pos = start_pos + seg_count * 2
            range_pos = delta_pos + seg_count * 2
            if range_pos + seg_count * 2 > len(data):
                return None
            cps = set()
            for idx in range(seg_count):
                end_cp = struct.unpack_from(">H", data, end_pos + idx * 2)[0]
                start_cp = struct.unpack_from(">H", data, start_pos + idx * 2)[0]
                id_delta = struct.unpack_from(">h", data, delta_pos + idx * 2)[0]
                id_range_off = struct.unpack_from(">H", data, range_pos + idx * 2)[0]
                if start_cp == 0xFFFF and end_cp == 0xFFFF:
                    break
                for cp in range(start_cp, min(end_cp, 0xFFFE) + 1):
                    if id_range_off == 0:
                        gid = (cp + id_delta) & 0xFFFF
                    else:
                        g_idx_off = (
                            range_pos + idx * 2 + id_range_off + (cp - start_cp) * 2
                        )
                        if g_idx_off + 2 > len(data):
                            gid = 0
                        else:
                            gid = struct.unpack_from(">H", data, g_idx_off)[0]
                            if gid != 0:
                                gid = (gid + id_delta) & 0xFFFF
                    if gid > 0:
                        cps.add(cp)
            return frozenset(cps)
    except Exception:
        return None
    return None


@functools.lru_cache(maxsize=128)
def _find_system_font_path(font_name: str) -> str | None:
    """Locate an installed TTF/OTF/TTC file matching `font_name` (best-effort)."""
    norm = re.sub(r"[\s_-]+", "", (font_name or "").lower())
    if not norm:
        return None
    for font_dir in _FONT_DIRS:
        if not os.path.isdir(font_dir):
            continue
        try:
            for entry in os.listdir(font_dir):
                low = entry.lower()
                if not low.endswith((".ttf", ".otf", ".ttc")):
                    continue
                stem = re.sub(r"[\s_-]+", "", os.path.splitext(low)[0])
                if stem == norm or stem == f"{norm}regular" or stem == f"{norm}bold":
                    return os.path.join(font_dir, entry)
        except OSError:
            continue
    return None


@functools.lru_cache(maxsize=128)
def _cached_font_codepoints(font_name: str) -> frozenset[int] | None:
    path = _find_system_font_path(font_name)
    if not path:
        return None
    return _parse_ttf_cmap_codepoints(path)


def _safe_bucket_fallback(font_name: str) -> str:
    bucket = classify_font_bucket(font_name)
    if bucket == "mono":
        return "Courier New"
    if bucket == "serif":
        return "Times New Roman"
    return "Arial"


def _resolve_font_for_text(font_name: str, text: str, eff_target_lang: str) -> str | None:
    """Return safe fallback font if `font_name` lacks glyphs for `text` (or None if OK).

    Reuses `font_resolver` if installed, then checks real TrueType/OpenType `cmap`
    glyph coverage when the font file is available locally, and falls back
    gracefully to `NON_VI_DISPLAY_FONT_MAP` for Vietnamese targets.
    """
    clean = (font_name or "").strip()
    if not clean or clean.lower() in ICON_TYPEFACES or not text:
        return None

    # 1. Optional external/shared font_resolver hook
    try:
        from .. import font_resolver as _fr  # type: ignore[import-not-found]  # noqa: PLC0415

        resolver_fn = getattr(_fr, "resolve_font_with_glyph_check", None) or getattr(
            _fr, "resolve_safe_font", None
        )
        if callable(resolver_fn):
            res = resolver_fn(clean, text, eff_target_lang)
            if isinstance(res, str) and res.strip() and res.strip().lower() != clean.lower():
                return res.strip()
    except Exception:
        pass

    # 2. Live TTF/OTF cmap glyph-coverage check (any non-ASCII script!)
    non_ascii_chars = {ord(ch) for ch in text if ord(ch) > 127 and ch.isalpha()}
    if non_ascii_chars:
        cps = _cached_font_codepoints(clean)
        if cps is not None:
            if not non_ascii_chars.issubset(cps):
                return _safe_bucket_fallback(clean)
            return None

    # 3. Graceful static fallback map for known non-Vietnamese display fonts
    if eff_target_lang.strip().lower().startswith("vi") and has_vietnamese_ext(text):
        return resolve_non_vi_display_font(clean)
    return None


def _is_docx_xml(filename: str) -> bool:
    """Check if filename is a DOCX XML file that may contain translatable text."""
    if not filename.endswith(".xml"):
        return False
    return any(
        filename.startswith(pattern) or filename == pattern
        for pattern in _DOCX_XML_PATTERNS
    )


def _read_docx_inherited_fonts(zin: zipfile.ZipFile) -> dict[str, str]:
    """Build lookup of theme/default/style Latin fonts from word/theme/theme1.xml and word/styles.xml."""
    w_ns = f"{{{NS['w']}}}"
    a_ns = f"{{{NS['a']}}}"
    font_map: dict[str, str] = {}
    names = set(zin.namelist())

    if "word/theme/theme1.xml" in names:
        try:
            t_root = safe_fromstring(
                safe_read_zip_member(zin, "word/theme/theme1.xml"),
                "word/theme/theme1.xml",
            )
            scheme = t_root.find(f".//{a_ns}fontScheme")
            if scheme is not None:
                for key_prefix, tag in (("major", "majorFont"), ("minor", "minorFont")):
                    lat = scheme.find(f"{a_ns}{tag}/{a_ns}latin")
                    if lat is not None and lat.get("typeface"):
                        tf = lat.get("typeface", "").strip()
                        font_map[f"theme:{key_prefix}Ascii"] = tf
                        font_map[f"theme:{key_prefix}HAnsi"] = tf
                if "theme:minorAscii" in font_map:
                    font_map["__default__"] = font_map["theme:minorAscii"]
        except Exception:
            pass

    if "word/styles.xml" in names:
        try:
            s_root = safe_fromstring(
                safe_read_zip_member(zin, "word/styles.xml"), "word/styles.xml"
            )
            def_rf = s_root.find(
                f"{w_ns}docDefaults/{w_ns}rPrDefault/{w_ns}rPr/{w_ns}rFonts"
            )
            if def_rf is not None:
                asc = (
                    def_rf.get(f"{w_ns}ascii")
                    or def_rf.get("ascii")
                    or font_map.get(
                        f"theme:{def_rf.get(f'{w_ns}asciiTheme') or def_rf.get('asciiTheme') or ''}",
                        "",
                    )
                ).strip()
                if asc:
                    font_map["__default__"] = asc

            raw_styles: dict[str, tuple[str, str]] = {}
            default_para_style = ""
            for st in s_root.findall(f"{w_ns}style"):
                sid = (st.get(f"{w_ns}styleId") or st.get("styleId") or "").strip()
                if not sid:
                    continue
                stype = (st.get(f"{w_ns}type") or st.get("type") or "").strip()
                is_def = (st.get(f"{w_ns}default") or st.get("default") or "") in (
                    "1",
                    "true",
                )
                if stype == "paragraph" and is_def:
                    default_para_style = sid
                based = st.find(f"{w_ns}basedOn")
                base_id = (
                    (based.get(f"{w_ns}val") or based.get("val") or "").strip()
                    if based is not None
                    else ""
                )
                rf = st.find(f"{w_ns}rPr/{w_ns}rFonts")
                s_font = ""
                if rf is not None:
                    s_font = (
                        rf.get(f"{w_ns}ascii")
                        or rf.get("ascii")
                        or rf.get(f"{w_ns}hAnsi")
                        or rf.get("hAnsi")
                        or font_map.get(
                            f"theme:{rf.get(f'{w_ns}asciiTheme') or rf.get('asciiTheme') or ''}",
                            "",
                        )
                    ).strip()
                raw_styles[sid] = (s_font, base_id)

            def _resolve_style(sid: str, depth: int = 0) -> str:
                if not sid or depth > 12 or sid not in raw_styles:
                    return font_map.get("__default__", "")
                own_f, parent_id = raw_styles[sid]
                return own_f if own_f else _resolve_style(parent_id, depth + 1)

            for sid in raw_styles:
                resolved = _resolve_style(sid)
                if resolved:
                    font_map[f"style:{sid}"] = resolved
            if default_para_style and f"style:{default_para_style}" in font_map:
                font_map["__default_para__"] = font_map[f"style:{default_para_style}"]
        except Exception:
            pass

    return font_map


def _insert_w_rfonts(rpr: ET.Element, rf: ET.Element) -> None:
    """Insert `<w:rFonts>` immediately after `<w:rStyle>` per ECMA-376 CT_RPr sequence."""
    insert_idx = 0
    for idx, child in enumerate(rpr):
        if _local_name(child.tag) == "rStyle":
            insert_idx = idx + 1
    rpr.insert(insert_idx, rf)


def _patch_docx_fonts(
    root: ET.Element,
    eff_target_lang: str,
    inherited_fonts: dict[str, str] | None = None,
) -> int:
    """Map Japanese fonts, populate missing w:ascii/w:hAnsi, strip w:hint='eastAsia', and fix VI display fonts."""
    if _is_cjk_lang(eff_target_lang):
        return 0

    w_ns = f"{{{NS['w']}}}"
    a_ns = f"{{{NS['a']}}}"
    changed = 0
    inh_map = inherited_fonts or {}

    # word/fontTable.xml (<w:fonts><w:font w:name="...">)
    if _local_name(root.tag) == "fonts":
        existing_lower: set[str] = set()
        for f_el in root.findall(f"{w_ns}font"):
            fn_val = (f_el.get(f"{w_ns}name") or f_el.get("name") or "").strip()
            if fn_val and resolve_jp_font(fn_val) is None:
                existing_lower.add(fn_val.lower())

        for f_el in list(root.findall(f"{w_ns}font")):
            name_attr = f"{w_ns}name" if f"{w_ns}name" in f_el.attrib else "name"
            fn_val = (f_el.get(name_attr) or "").strip()
            mapped = resolve_jp_font(fn_val)
            if mapped and mapped != fn_val:
                if mapped.lower() in existing_lower:
                    root.remove(f_el)
                    changed += 1
                    continue
                f_el.set(name_attr, mapped)
                existing_lower.add(mapped.lower())
                for ch in list(f_el):
                    if _local_name(ch.tag).startswith("embed") or _local_name(ch.tag) == "altName":
                        f_el.remove(ch)
                cs_el = f_el.find(f"{w_ns}charset")
                if cs_el is not None:
                    cs_attr = (
                        f"{w_ns}val" if f"{w_ns}val" in cs_el.attrib else "val"
                    )
                    if (cs_el.get(cs_attr) or "").upper() == "80":
                        cs_el.set(cs_attr, "00")
                changed += 1
            else:
                for alt in list(f_el.findall(f"{w_ns}altName")):
                    alt_val = (
                        alt.get(f"{w_ns}val") or alt.get("val") or ""
                    ).strip()
                    if alt_val and (
                        resolve_jp_font(alt_val) is not None
                        or any(ord(ch) >= 0x3000 for ch in alt_val)
                    ):
                        f_el.remove(alt)
                        changed += 1
        return changed

    for rf in root.iter(f"{w_ns}rFonts"):
        for hint_attr in (f"{w_ns}hint", "hint"):
            if rf.get(hint_attr) == "eastAsia":
                del rf.attrib[hint_attr]
                changed += 1
        for theme_attr in (f"{w_ns}eastAsiaTheme", "eastAsiaTheme"):
            if theme_attr in rf.attrib:
                del rf.attrib[theme_attr]
                changed += 1

        for attr in ("ascii", "hAnsi", "eastAsia", "cs"):
            for q_attr in (f"{w_ns}{attr}", attr):
                val = rf.get(q_attr)
                if val:
                    mapped = resolve_jp_font(val)
                    if mapped and mapped != val:
                        rf.set(q_attr, mapped)
                        changed += 1

        ea_val = (rf.get(f"{w_ns}eastAsia") or rf.get("eastAsia") or "").strip()
        if ea_val and ea_val.lower() not in ICON_TYPEFACES:
            fill_font = resolve_jp_font(ea_val) or ea_val
            if any(ord(ch) >= 0x3000 for ch in fill_font) or fill_font.lower() in _OTHER_CJK_FONTS:
                fill_font = "Arial"
            if (
                rf.get(f"{w_ns}ascii") is None
                and rf.get("ascii") is None
                and rf.get(f"{w_ns}asciiTheme") is None
            ):
                rf.set(f"{w_ns}ascii", fill_font)
                changed += 1
            if (
                rf.get(f"{w_ns}hAnsi") is None
                and rf.get("hAnsi") is None
                and rf.get(f"{w_ns}hAnsiTheme") is None
            ):
                rf.set(f"{w_ns}hAnsi", fill_font)
                changed += 1

    # DrawingML fonts inside word/theme/theme*.xml or embedded shapes
    for f_tag in (f"{a_ns}latin", f"{a_ns}ea", f"{a_ns}cs"):
        for el in root.iter(f_tag):
            tf = (el.get("typeface") or "").strip()
            if not tf or tf.startswith("+") or tf.lower() in ICON_TYPEFACES:
                continue
            mapped = resolve_jp_font(tf)
            if mapped and mapped != tf:
                el.set("typeface", mapped)
                changed += 1

    for font_el in root.iter(f"{a_ns}font"):
        if (font_el.get("script") or "") == "Jpan":
            tf = (font_el.get("typeface") or "").strip()
            mapped = resolve_jp_font(tf)
            if mapped and mapped != tf:
                font_el.set("typeface", mapped)
                changed += 1

    if not _is_cjk_lang(eff_target_lang):
        default_doc_font = inh_map.get(
            "__default_para__", inh_map.get("__default__", "")
        )
        for p in root.iter(f"{w_ns}p"):
            p_inh_font = default_doc_font
            ppr = p.find(f"{w_ns}pPr")
            if ppr is not None:
                pstyle = ppr.find(f"{w_ns}pStyle")
                if pstyle is not None:
                    ps_id = (
                        pstyle.get(f"{w_ns}val") or pstyle.get("val") or ""
                    ).strip()
                    if f"style:{ps_id}" in inh_map:
                        p_inh_font = inh_map[f"style:{ps_id}"]
                p_rf = ppr.find(f"{w_ns}rPr/{w_ns}rFonts")
                if p_rf is not None:
                    p_theme_key = (
                        p_rf.get(f"{w_ns}asciiTheme")
                        or p_rf.get("asciiTheme")
                        or p_rf.get(f"{w_ns}hAnsiTheme")
                        or p_rf.get("hAnsiTheme")
                        or ""
                    ).strip()
                    p_asc = (
                        inh_map.get(f"theme:{p_theme_key}", "")
                        or p_rf.get(f"{w_ns}ascii")
                        or p_rf.get("ascii")
                        or p_rf.get(f"{w_ns}hAnsi")
                        or p_rf.get("hAnsi")
                        or ""
                    ).strip()
                    if p_asc:
                        p_inh_font = p_asc

            for r in iter_own_paragraph_runs(p):
                txt = "".join((t.text or "") for t in r.findall(f"{w_ns}t"))
                if not txt or not any(ord(ch) > 127 and ch.isalpha() for ch in txt):
                    continue
                rpr = r.find(f"{w_ns}rPr")
                rf = rpr.find(f"{w_ns}rFonts") if rpr is not None else None
                eff_r_font = p_inh_font
                if rpr is not None:
                    rstyle = rpr.find(f"{w_ns}rStyle")
                    if rstyle is not None:
                        rs_id = (
                            rstyle.get(f"{w_ns}val") or rstyle.get("val") or ""
                        ).strip()
                        if f"style:{rs_id}" in inh_map:
                            eff_r_font = inh_map[f"style:{rs_id}"]

                explicit_ascii = ""
                if rf is not None:
                    for attr in ("ascii", "hAnsi", "eastAsia", "cs"):
                        for q_attr in (f"{w_ns}{attr}", attr):
                            val = (rf.get(q_attr) or "").strip()
                            if attr in ("ascii", "hAnsi") and val and not explicit_ascii:
                                explicit_ascii = val
                            safe_f = _resolve_font_for_text(val, txt, eff_target_lang)
                            if safe_f and safe_f != val:
                                rf.set(q_attr, safe_f)
                                changed += 1
                    for t_attr in ("asciiTheme", "hAnsiTheme"):
                        for q_tattr in (f"{w_ns}{t_attr}", t_attr):
                            t_val = (rf.get(q_tattr) or "").strip()
                            if t_val:
                                th_font = inh_map.get(f"theme:{t_val}", "")
                                safe_f = _resolve_font_for_text(
                                    th_font, txt, eff_target_lang
                                )
                                if safe_f:
                                    del rf.attrib[q_tattr]
                                    rf.set(f"{w_ns}ascii", safe_f)
                                    rf.set(f"{w_ns}hAnsi", safe_f)
                                    explicit_ascii = safe_f
                                    changed += 1

                if not explicit_ascii and eff_r_font:
                    safe_f = _resolve_font_for_text(eff_r_font, txt, eff_target_lang)
                    if safe_f:
                        if rpr is None:
                            rpr = ET.Element(f"{w_ns}rPr")
                            r.insert(0, rpr)
                        if rf is None:
                            rf = ET.Element(f"{w_ns}rFonts")
                            _insert_w_rfonts(rpr, rf)
                        rf.set(f"{w_ns}ascii", safe_f)
                        rf.set(f"{w_ns}hAnsi", safe_f)
                        changed += 1

    return changed


# ── DOCX Layout Auto-Fit Helpers (Exact Rows, Textboxes, Fixed Tables) ──


def _w_attr(el: ET.Element, name: str) -> str | None:
    return el.get(f"{{{NS['w']}}}{name}") or el.get(name)


def _set_w_attr(el: ET.Element, name: str, value: str) -> None:
    w_key = f"{{{NS['w']}}}{name}"
    if w_key in el.attrib or name not in el.attrib:
        el.set(w_key, value)
    else:
        el.set(name, value)


def _insert_w_sz(rpr: ET.Element, half_pts: int) -> None:
    """Insert/update `<w:sz>` and `<w:szCs>` in ECMA-376 CT_RPr order."""
    w_ns = f"{{{NS['w']}}}"
    val_str = str(max(13, int(round(half_pts))))
    sz_el = rpr.find(f"{w_ns}sz")
    if sz_el is None:
        sz_el = ET.Element(f"{w_ns}sz")
        insert_at = len(rpr)
        for idx, child in enumerate(rpr):
            if _local_name(child.tag) in _RPR_AFTER_SZ_LOCAL:
                insert_at = idx
                break
        rpr.insert(insert_at, sz_el)
    _set_w_attr(sz_el, "val", val_str)
    szcs_el = rpr.find(f"{w_ns}szCs")
    if szcs_el is None:
        szcs_el = ET.Element(f"{w_ns}szCs")
        sz_pos = list(rpr).index(sz_el)
        rpr.insert(sz_pos + 1, szcs_el)
    _set_w_attr(szcs_el, "val", val_str)


def _get_w_run_font_info(r: ET.Element, default_pt: float = 11.0, default_font: str = "Arial") -> tuple[float, str, bool]:
    w_ns = f"{{{NS['w']}}}"
    rpr = r.find(f"{w_ns}rPr")
    font_pt = default_pt
    font_name = default_font
    bold = False
    if rpr is not None:
        sz_el = rpr.find(f"{w_ns}sz")
        if sz_el is not None:
            raw_sz = (_w_attr(sz_el, "val") or "").strip()
            if raw_sz.isdigit() and int(raw_sz) > 0:
                font_pt = int(raw_sz) / 2.0
        rf = rpr.find(f"{w_ns}rFonts")
        if rf is not None:
            fn = (_w_attr(rf, "ascii") or _w_attr(rf, "hAnsi") or "").strip()
            if fn:
                font_name = fn
        b_el = rpr.find(f"{w_ns}b")
        if b_el is not None:
            bv = (_w_attr(b_el, "val") or "1").lower()
            bold = bv not in ("0", "false", "off")
    return font_pt, font_name, bold


def _wrap_docx_words(words: list[str], font_name: str, font_pt: float, bold: bool, avail_w_pt: float) -> int:
    if not words:
        return 1
    cap = max(8.0, avail_w_pt)
    space_w = measure_text_width_pt(" ", font_name=font_name, font_pt=font_pt, bold=bold)
    lines = 1
    cur_w = 0.0
    for word in words:
        ww = measure_text_width_pt(word, font_name=font_name, font_pt=font_pt, bold=bold)
        if cur_w == 0.0:
            if ww <= cap:
                cur_w = ww
            else:
                extra = max(1, math.ceil(ww / cap)) - 1
                lines += extra
                cur_w = max(0.01, ww - extra * cap)
        elif cur_w + space_w + ww <= cap:
            cur_w += space_w + ww
        else:
            lines += 1
            if ww <= cap:
                cur_w = ww
            else:
                extra = max(1, math.ceil(ww / cap)) - 1
                lines += extra
                cur_w = max(0.01, ww - extra * cap)
    return lines


def _measure_w_container_height_pt(
    container: ET.Element,
    avail_w_pt: float,
    default_pt: float = 11.0,
    default_font: str = "Arial",
) -> tuple[float, float, float]:
    """Return `(wrapped_height_pt, max_word_width_pt, max_font_pt)` for `<w:tc>` or `<w:txbxContent>`."""
    w_ns = f"{{{NS['w']}}}"
    total_h = 0.0
    max_word_w = 0.0
    max_font_pt = default_pt

    for p in container.findall(f"{w_ns}p"):
        ppr = p.find(f"{w_ns}pPr")
        extra_pt = 0.0
        fixed_lh_pt: float | None = None
        mult_lh = 1.24
        if ppr is not None:
            sp = ppr.find(f"{w_ns}spacing")
            if sp is not None:
                bef = _w_attr(sp, "before") or ""
                aft = _w_attr(sp, "after") or ""
                if bef.isdigit():
                    extra_pt += int(bef) / 20.0
                if aft.isdigit():
                    extra_pt += int(aft) / 20.0
                line_val = _w_attr(sp, "line") or ""
                line_rule = (_w_attr(sp, "lineRule") or "auto").lower()
                if line_val.isdigit():
                    lv = int(line_val)
                    if line_rule in ("exact", "atleast"):
                        fixed_lh_pt = lv / 20.0
                    else:
                        mult_lh = max(1.0, (lv / 240.0) * 1.15)

        lines_segs: list[list[tuple[str, float, str, bool]]] = [[]]
        for child in p:
            ln = _local_name(child.tag)
            if ln == "r":
                if child.find(f"{w_ns}br") is not None:
                    lines_segs.append([])
                txt = "".join(t.text or "" for t in child.findall(f"{w_ns}t"))
                if txt:
                    fp, fn, b = _get_w_run_font_info(child, default_pt=default_pt, default_font=default_font)
                    max_font_pt = max(max_font_pt, fp)
                    lines_segs[-1].append((txt, fp, fn, b))
            elif ln == "hyperlink":
                for hr in child.findall(f"{w_ns}r"):
                    txt = "".join(t.text or "" for t in hr.findall(f"{w_ns}t"))
                    if txt:
                        fp, fn, b = _get_w_run_font_info(hr, default_pt=default_pt, default_font=default_font)
                        max_font_pt = max(max_font_pt, fp)
                        lines_segs[-1].append((txt, fp, fn, b))

        p_has_text = False
        for segs in lines_segs:
            if not segs:
                continue
            p_has_text = True
            full_line = "".join(t for t, _, _, _ in segs)
            line_fp = max(fp for _, fp, _, _ in segs)
            line_fn = segs[0][2]
            line_bold = any(b for _, _, _, b in segs)
            words = [w for w in full_line.split() if w]
            for w in words:
                max_word_w = max(
                    max_word_w,
                    measure_text_width_pt(w, font_name=line_fn, font_pt=line_fp, bold=line_bold),
                )
            n_lines = _wrap_docx_words(words, line_fn, line_fp, line_bold, avail_w_pt)
            lh_pt = max(line_fp * 1.15, fixed_lh_pt) if fixed_lh_pt is not None else line_fp * mult_lh
            total_h += n_lines * lh_pt

        if p_has_text:
            total_h += extra_pt

    return total_h, max_word_w, max_font_pt


def _scale_w_container_runs(
    container: ET.Element,
    scale: float,
    default_pt: float = 11.0,
    floor_pt: float = _MIN_DOCX_FONT_PT,
) -> int:
    w_ns = f"{{{NS['w']}}}"
    scaled = 0
    for r in container.iter(f"{w_ns}r"):
        if not any((t.text or "") for t in r.findall(f"{w_ns}t")):
            continue
        rpr = r.find(f"{w_ns}rPr")
        orig_pt = default_pt
        if rpr is not None:
            sz_el = rpr.find(f"{w_ns}sz")
            if sz_el is not None:
                raw_sz = (_w_attr(sz_el, "val") or "").strip()
                if raw_sz.isdigit() and int(raw_sz) > 0:
                    orig_pt = int(raw_sz) / 2.0
        new_pt = max(floor_pt, orig_pt * scale)
        if new_pt < orig_pt - 0.1:
            if rpr is None:
                rpr = ET.Element(f"{w_ns}rPr")
                r.insert(0, rpr)
            _insert_w_sz(rpr, round(new_pt * 2.0))
            scaled += 1
    return scaled


def _set_dml_norm_autofit(body_pr: ET.Element, font_scale_pct: int | None = None) -> None:
    a_ns = f"{{{NS['a']}}}"
    autofit_tags = {f"{a_ns}noAutofit", f"{a_ns}normAutofit", f"{a_ns}spAutoFit"}
    for child in list(body_pr):
        if child.tag in autofit_tags:
            body_pr.remove(child)
    norm_el = ET.Element(f"{a_ns}normAutofit")
    if font_scale_pct is not None and 15 <= font_scale_pct < 100:
        norm_el.set("fontScale", str(font_scale_pct * 1000))
    insert_at = 1 if (len(body_pr) > 0 and body_pr[0].tag == f"{a_ns}prstTxWarp") else 0
    body_pr.insert(insert_at, norm_el)


def _get_table_col_widths_pt(tbl: ET.Element) -> list[float]:
    w_ns = f"{{{NS['w']}}}"
    widths: list[float] = []
    tbl_grid = tbl.find(f"{w_ns}tblGrid")
    if tbl_grid is not None:
        for gc in tbl_grid.findall(f"{w_ns}gridCol"):
            raw = (_w_attr(gc, "w") or "").strip()
            if raw.isdigit():
                widths.append(int(raw) / 20.0)
    return widths


def _get_cell_margins_pt(tbl: ET.Element, tc: ET.Element) -> tuple[float, float, float, float]:
    """Return `(left, right, top, bottom)` cell margins in points."""
    w_ns = f"{{{NS['w']}}}"
    lr_l, lr_r, tb_t, tb_b = 5.4, 5.4, 1.0, 1.0
    for mar_parent in (tbl.find(f"{w_ns}tblPr/{w_ns}tblCellMar"), tc.find(f"{w_ns}tcPr/{w_ns}tcMar")):
        if mar_parent is None:
            continue
        for key in ("left", "start"):
            el = mar_parent.find(f"{w_ns}{key}")
            if el is not None and (_w_attr(el, "w") or "").isdigit():
                lr_l = int(_w_attr(el, "w") or "0") / 20.0
        for key in ("right", "end"):
            el = mar_parent.find(f"{w_ns}{key}")
            if el is not None and (_w_attr(el, "w") or "").isdigit():
                lr_r = int(_w_attr(el, "w") or "0") / 20.0
        el_t = mar_parent.find(f"{w_ns}top")
        if el_t is not None and (_w_attr(el_t, "w") or "").isdigit():
            tb_t = int(_w_attr(el_t, "w") or "0") / 20.0
        el_b = mar_parent.find(f"{w_ns}bottom")
        if el_b is not None and (_w_attr(el_b, "w") or "").isdigit():
            tb_b = int(_w_attr(el_b, "w") or "0") / 20.0
    return lr_l, lr_r, tb_t, tb_b


def _get_cell_width_pt(tc: ET.Element, col_widths_pt: list[float], col_idx: int) -> tuple[float, int]:
    w_ns = f"{{{NS['w']}}}"
    tc_pr = tc.find(f"{w_ns}tcPr")
    span = 1
    if tc_pr is not None:
        gs = tc_pr.find(f"{w_ns}gridSpan")
        if gs is not None and (_w_attr(gs, "val") or "").isdigit():
            span = max(1, int(_w_attr(gs, "val") or "1"))
        tc_w = tc_pr.find(f"{w_ns}tcW")
        if tc_w is not None:
            w_type = (_w_attr(tc_w, "type") or "dxa").lower()
            raw_w = (_w_attr(tc_w, "w") or "").strip()
            if w_type == "dxa" and raw_w.isdigit() and int(raw_w) > 0:
                return int(raw_w) / 20.0, span
    if col_widths_pt and col_idx < len(col_widths_pt):
        return sum(col_widths_pt[col_idx : col_idx + span]), span
    return 100.0 * span, span


def _relax_docx_exact_row_heights_and_fixed_tables(
    root: ET.Element,
    orig_cell_texts: dict[int, str],
    *,
    strict_layout: bool = False,
) -> int:
    """Guard fixed-layout narrow cells against mid-word breaks and relax exact `<w:trHeight>`."""
    w_ns = f"{{{NS['w']}}}"
    changed = 0
    for tbl in root.iter(f"{w_ns}tbl"):
        col_widths_pt = _get_table_col_widths_pt(tbl)
        tbl_layout = tbl.find(f"{w_ns}tblPr/{w_ns}tblLayout")
        is_fixed_layout = tbl_layout is not None and (_w_attr(tbl_layout, "type") or "").lower() == "fixed"

        for tr in tbl.findall(f"{w_ns}tr"):
            tr_pr = tr.find(f"{w_ns}trPr")
            tr_height = tr_pr.find(f"{w_ns}trHeight") if tr_pr is not None else None
            is_exact = (
                tr_height is not None
                and (_w_attr(tr_height, "hRule") or "").lower() == "exact"
                and (_w_attr(tr_height, "val") or "").isdigit()
            )
            cur_val_twips = int(_w_attr(tr_height, "val") or "0") if is_exact else 0
            row_needed_pt = 0.0
            row_modified = False
            col_cursor = 0

            for tc in tr.findall(f"{w_ns}tc"):
                cell_w_pt, span = _get_cell_width_pt(tc, col_widths_pt, col_cursor)
                col_cursor += span
                ml, mr, mt, mb = _get_cell_margins_pt(tbl, tc)
                avail_w_pt = max(12.0, cell_w_pt - ml - mr)

                cur_txt = "".join(t.text or "" for t in tc.iter(f"{w_ns}t"))
                was_modified = cur_txt != orig_cell_texts.get(id(tc), "")
                if was_modified:
                    row_modified = True

                # Skip vertically merged continuation cells for height expansion
                vm = tc.find(f"{w_ns}tcPr/{w_ns}vMerge")
                is_vmerge_cont = vm is not None and (_w_attr(vm, "val") or "").lower() != "restart"

                wrapped_h, max_word_w, max_font_pt = _measure_w_container_height_pt(tc, avail_w_pt)

                # Fixed-layout narrow cell guard: prevent mid-word breaks (floor >= 0.72×)
                if is_fixed_layout and was_modified and max_word_w > avail_w_pt * 1.01:
                    scale = max(_MIN_FIXED_TABLE_SCALE, (avail_w_pt / max_word_w) * 0.96)
                    if scale < 0.98:
                        floor_pt = max(_MIN_DOCX_FONT_PT, max_font_pt * _MIN_FIXED_TABLE_SCALE)
                        if _scale_w_container_runs(tc, scale, floor_pt=floor_pt) > 0:
                            changed += 1
                            wrapped_h, _, _ = _measure_w_container_height_pt(tc, avail_w_pt)

                if not is_vmerge_cont:
                    row_needed_pt = max(row_needed_pt, wrapped_h + mt + mb)

            if is_exact and row_modified and tr_height is not None:
                needed_twips = math.ceil(row_needed_pt * 20.0)
                if needed_twips > cur_val_twips + 10:
                    if strict_layout:
                        _set_w_attr(tr_height, "val", str(needed_twips))
                    else:
                        _set_w_attr(tr_height, "hRule", "atLeast")
                    changed += 1

    return changed


def _parse_css_pt(val_str: str, unit: str | None) -> float:
    num = float(val_str)
    u = (unit or "pt").lower()
    if u == "in":
        return num * 72.0
    if u == "cm":
        return num * (72.0 / 2.54)
    if u == "mm":
        return num * (72.0 / 25.4)
    if u == "px":
        return num * 0.75
    return num


def _autofit_docx_textboxes(
    root: ET.Element,
    orig_txbx_texts: dict[int, str],
) -> int:
    """Auto-fit DrawingML (`<wps:txbx>`) and VML (`<v:shape><v:textbox>`) textboxes."""
    w_ns = f"{{{NS['w']}}}"
    a_ns = f"{{{NS['a']}}}"
    wps_ns = f"{{{_WPS_NS}}}"
    wp_ns = f"{{{_WP_NS}}}"
    vml_ns = f"{{{_VML_NS}}}"
    changed = 0

    def _fit_content(
        txbx_content: ET.Element,
        avail_w_pt: float,
        avail_h_pt: float,
        body_pr: ET.Element | None = None,
    ) -> int:
        if avail_w_pt <= 4.0 or avail_h_pt <= 4.0:
            return 0
        wrapped_h, max_word_w, max_font_pt = _measure_w_container_height_pt(txbx_content, avail_w_pt)
        if wrapped_h <= avail_h_pt and max_word_w <= avail_w_pt:
            return 0
        min_scale = max(0.55, min(1.0, _MIN_DOCX_FONT_PT / max(_MIN_DOCX_FONT_PT, max_font_pt)))
        h_scale = math.sqrt(avail_h_pt / wrapped_h) * 0.96 if wrapped_h > avail_h_pt else 0.96
        w_scale = (avail_w_pt / max_word_w) * 0.96 if max_word_w > avail_w_pt else 0.96
        s = min(0.96, max(min_scale, min(h_scale, w_scale)))
        best_s: float | None = None
        while s >= min_scale - 1e-6:
            eff_s = max(min_scale, s)
            probe = copy.deepcopy(txbx_content)
            _scale_w_container_runs(probe, eff_s)
            wh_s, mw_s, _ = _measure_w_container_height_pt(probe, avail_w_pt)
            if wh_s <= avail_h_pt * 0.98:
                if best_s is None:
                    best_s = eff_s
                if mw_s <= avail_w_pt * 0.99:
                    best_s = eff_s
                    break
            if eff_s <= min_scale + 1e-6:
                break
            s *= 0.92
        final_scale = best_s if best_s is not None else min_scale
        n_scaled = _scale_w_container_runs(txbx_content, final_scale)
        if body_pr is not None:
            pct = max(15, min(95, int(round(final_scale * 100))))
            _set_dml_norm_autofit(body_pr, pct if n_scaled == 0 else None)
        return 1

    # 1. DrawingML textboxes inside <w:drawing>
    for drawing in root.iter(f"{w_ns}drawing"):
        wp_ext = drawing.find(f".//{wp_ns}extent")
        base_cx = base_cy = 0
        if wp_ext is not None:
            try:
                base_cx = int(wp_ext.get("cx", "0"))
                base_cy = int(wp_ext.get("cy", "0"))
            except ValueError:
                base_cx = base_cy = 0

        for wsp in drawing.iter(f"{wps_ns}wsp"):
            txbx_content = wsp.find(f"{wps_ns}txbx/{w_ns}txbxContent")
            if txbx_content is None:
                continue
            cur_txt = "".join(t.text or "" for t in txbx_content.iter(f"{w_ns}t"))
            if not cur_txt.strip() or cur_txt == orig_txbx_texts.get(id(txbx_content), ""):
                continue

            cx, cy = base_cx, base_cy
            sp_ext = wsp.find(f"{wps_ns}spPr/{a_ns}xfrm/{a_ns}ext")
            if sp_ext is not None:
                try:
                    scx = int(sp_ext.get("cx", "0"))
                    scy = int(sp_ext.get("cy", "0"))
                    if scx > 0 and scy > 0:
                        cx, cy = scx, scy
                except ValueError:
                    pass
            if cx <= 0 or cy <= 0:
                continue

            body_pr = wsp.find(f"{wps_ns}bodyPr")
            l_ins = r_ins = _DEFAULT_LR_INS_EMU
            t_ins = b_ins = _DEFAULT_TB_INS_EMU
            if body_pr is not None:
                for attr, setter in (("lIns", "l"), ("rIns", "r"), ("tIns", "t"), ("bIns", "b")):
                    raw_v = body_pr.get(attr)
                    if raw_v is not None and raw_v.lstrip("-").isdigit():
                        v = int(raw_v)
                        if setter == "l":
                            l_ins = v
                        elif setter == "r":
                            r_ins = v
                        elif setter == "t":
                            t_ins = v
                        else:
                            b_ins = v
            avail_w_pt = max(8.0, (cx - l_ins - r_ins) / _EMU_PER_PT)
            avail_h_pt = max(8.0, (cy - t_ins - b_ins) / _EMU_PER_PT)
            changed += _fit_content(txbx_content, avail_w_pt, avail_h_pt, body_pr=body_pr)

    # 2. Legacy VML textboxes (<v:shape><v:textbox><w:txbxContent>)
    for vshape in root.iter(f"{vml_ns}shape"):
        vtb = vshape.find(f"{vml_ns}textbox")
        if vtb is None:
            continue
        txbx_content = vtb.find(f"{w_ns}txbxContent")
        if txbx_content is None:
            continue
        cur_txt = "".join(t.text or "" for t in txbx_content.iter(f"{w_ns}t"))
        if not cur_txt.strip() or cur_txt == orig_txbx_texts.get(id(txbx_content), ""):
            continue
        style_str = vshape.get("style") or ""
        w_pt = h_pt = 0.0
        for dim_m in _CSS_DIM_RE.finditer(style_str):
            if dim_m.group(1).lower() == "width":
                w_pt = _parse_css_pt(dim_m.group(2), dim_m.group(3))
            else:
                h_pt = _parse_css_pt(dim_m.group(2), dim_m.group(3))
        if w_pt <= 0 or h_pt <= 0:
            continue
        changed += _fit_content(txbx_content, max(8.0, w_pt - 14.4), max(8.0, h_pt - 7.2))

    return changed


def reconstruct_docx(
    file_path: str,
    segments: list[dict],
    output_path: str,
    target_lang: str | None = None,
    strict_layout: bool = False,
    translate_embedded_images: bool = False,
    source_lang: str = "auto",
    image_translate_fn: Callable[..., Any] | None = None,
) -> str:
    """Deterministic DOCX reconstruction.

    Processes all text-bearing XML files including:
    - Main document (word/document.xml)
    - Headers (word/header*.xml), Footers (word/footer*.xml)
    - Footnotes, Endnotes, Comments, SmartArt Diagrams, Charts
    - Styles/themes font hygiene & docProps metadata

    Args:
        file_path: Path to original .docx file.
        segments: Translated segments with 'text' and 'translated_text'.
        output_path: Target output path.
        target_lang: Optional explicit target language code (defaults to settings.TARGET_LANG).

    Returns:
        Path to reconstructed file.
    """
    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    tmap = build_translation_map(segments)
    eff_target_lang = resolve_effective_target_lang(
        target_lang, tmap, default_lang=getattr(settings, "TARGET_LANG", "vi")
    )
    if not tmap and _is_cjk_lang(eff_target_lang) and not translate_embedded_images:
        shutil.copy2(file_path, output_path)
        return output_path

    replaced = 0

    with (
        zipfile.ZipFile(file_path, "r") as zin,
        zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as zout,
    ):
        inherited_fonts = (
            _read_docx_inherited_fonts(zin)
            if eff_target_lang.strip().lower().startswith("vi")
            else {}
        )

        for item in zin.infolist():
            buffer = safe_read_zip_member(zin, item.filename)
            fn = item.filename

            if fn in ("docProps/core.xml", "docProps/app.xml"):
                buffer, dp_cnt = patch_docprops_entry(
                    fn, buffer, tmap, target_lang=eff_target_lang
                )
                replaced += dp_cnt
                zout.writestr(item, buffer)
                continue

            is_style_or_theme = (
                fn in _DOCX_STYLE_XML_FILES
                or (fn.startswith("word/theme/") and fn.endswith(".xml"))
            )
            if is_style_or_theme:
                if not _is_cjk_lang(eff_target_lang):
                    try:
                        register_document_namespaces(buffer)
                        root = safe_fromstring(buffer, fn)
                        if _patch_docx_fonts(root, eff_target_lang) > 0:
                            buffer = preserve_xml_declaration(root, buffer)
                    except Exception as e:
                        logger.warning(f"Error patching DOCX style/theme {fn}: {e}")
                    finally:
                        ET.register_namespace("", NS["main"])
                zout.writestr(item, buffer)
                continue

            if (
                translate_embedded_images
                and fn.startswith("word/media/")
                and fn.lower().endswith(_EMBEDDED_IMAGE_EXTS)
            ):
                buffer = _maybe_translate_embedded_image(
                    buffer,
                    fn,
                    source_lang=source_lang,
                    target_lang=eff_target_lang,
                    translate_fn=image_translate_fn,
                )
                zout.writestr(item, buffer)
                continue

            # Process all DOCX XML files that may contain text
            if _is_docx_xml(fn):
                try:
                    register_document_namespaces(buffer)
                    root = safe_fromstring(buffer, fn)
                    is_dml_part = fn.startswith(("word/diagrams/", "word/charts/"))
                    if is_dml_part:
                        para_tag = f"{{{NS['a']}}}p"
                        r_tag = f"{{{NS['a']}}}r"
                        t_tag = f"{{{NS['a']}}}t"
                        ns_key = "a"
                        orig_cell_texts: dict[int, str] = {}
                        orig_txbx_texts: dict[int, str] = {}
                    else:
                        para_tag = f"{{{NS['w']}}}p"
                        r_tag = f"{{{NS['w']}}}r"
                        t_tag = f"{{{NS['w']}}}t"
                        ns_key = "w"
                        orig_cell_texts = {
                            id(tc): "".join(t.text or "" for t in tc.iter(t_tag))
                            for tc in root.iter(f"{{{NS['w']}}}tc")
                        }
                        orig_txbx_texts = {
                            id(tb): "".join(t.text or "" for t in tb.iter(t_tag))
                            for tb in root.iter(f"{{{NS['w']}}}txbxContent")
                        }

                    count = (
                        replace_paragraph_runs(
                            root,
                            tmap,
                            para_tag,
                            r_tag,
                            t_tag,
                            ns_key,
                        )
                        if tmap
                        else 0
                    )
                    if tmap and fn.startswith("word/charts/"):
                        count += replace_chart_string_values(root, tmap)

                    layout_changed = 0
                    if count > 0 and not is_dml_part:
                        layout_changed += _relax_docx_exact_row_heights_and_fixed_tables(
                            root, orig_cell_texts, strict_layout=strict_layout
                        )
                        layout_changed += _autofit_docx_textboxes(root, orig_txbx_texts)

                    font_changed = _patch_docx_fonts(
                        root, eff_target_lang, inherited_fonts=inherited_fonts
                    )
                    if count > 0 or font_changed > 0 or layout_changed > 0:
                        buffer = preserve_xml_declaration(root, buffer)
                        replaced += count

                except ET.ParseError as e:
                    logger.warning(f"XML parse error for {fn}: {e}")
                except Exception as e:
                    logger.error(f"Error processing {fn}: {e}")
                finally:
                    ET.register_namespace("", NS["main"])

            zout.writestr(item, buffer)

    logger.info(f"DOCX reconstruction: {replaced} replacements → {output_path}")
    return output_path
