"""PPTX (PowerPoint) deterministic reconstruction.

Strategy: Read original ZIP → replace JP text in all ppt/*.xml → write new ZIP.
Processes: slides, slideLayouts, slideMasters, notesSlides, presentation.xml
All formatting (runs, styles, layouts, slide masters, tables, shapes) are preserved.
"""

from __future__ import annotations

import copy
import logging
import math
import os
import posixpath
import shutil
from typing import Any, Callable
import xml.etree.ElementTree as ET
import zipfile

from infitrans.config import settings
from infitrans.utils.safe_xml import safe_fromstring, safe_read_zip_member

from ..font_metrics import (
    ICON_TYPEFACES,
    has_vietnamese_ext,
    measure_text_width_pt,
    resolve_jp_font,
    resolve_non_vi_display_font,
)
from ._common import build_translation_map, replace_in_text
from ._ooxml import (
    NS,
    is_pptx_icon_run,
    patch_docprops_entry,
    preserve_xml_declaration,
    register_document_namespaces,
    replace_chart_string_values,
    replace_paragraph_runs,
    resolve_effective_target_lang,
)
from .epub import _EMBEDDED_IMAGE_EXTS, _maybe_translate_embedded_image

logger = logging.getLogger(__name__)

_EMU_PER_PT = 12700.0
_DEFAULT_LR_INS_EMU = 91440  # 7.2pt
_DEFAULT_TB_INS_EMU = 45720  # 3.6pt
_MIN_PPTX_SZ = 650           # 6.5pt floor in hundredths of a pt
_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"

# PPTX text-bearing XML file patterns (DrawingML <a:p>/<a:r>/<a:t>)
_PPTX_XML_PATTERNS = [
    "ppt/slides/",
    "ppt/slideLayouts/",
    "ppt/slideMasters/",
    "ppt/notesSlides/",
    "ppt/presentation.xml",
    "ppt/handoutMasters/",
    "ppt/notesMasters/",
    "ppt/diagrams/",
    "ppt/charts/",
]

_RPR_AFTER_LATIN_LOCAL = frozenset(
    {"ea", "cs", "sym", "hlinkClick", "hlinkMouseOver", "rtl", "extLst"}
)


def _is_cjk_lang(lang_code: str) -> bool:
    base = (lang_code or "").strip().lower().split("-")[0].split("_")[0]
    return base in {"ja", "jp", "zh", "ko"}


def _is_pptx_xml(filename: str) -> bool:
    """Check if filename is a PPTX XML file that may contain DrawingML translatable text."""
    if not filename.endswith(".xml"):
        return False
    return any(filename.startswith(pattern) for pattern in _PPTX_XML_PATTERNS)


def _parse_signed_int(val: str | None) -> int | None:
    if not val:
        return None
    s = val.strip()
    if s.startswith(("+", "-")):
        return int(s) if s[1:].isdigit() else None
    return int(s) if s.isdigit() else None


def _insert_a_latin(rpr: ET.Element, typeface: str) -> ET.Element:
    """Insert <a:latin typeface='...'/> at its schema-valid position inside <a:rPr>."""
    a_ns = f"{{{NS['a']}}}"
    latin_el = ET.Element(f"{a_ns}latin", {"typeface": typeface})
    for idx, child in enumerate(list(rpr)):
        local = child.tag.split("}", 1)[-1] if "}" in child.tag else child.tag
        if local in _RPR_AFTER_LATIN_LOCAL:
            rpr.insert(idx, latin_el)
            return latin_el
    rpr.append(latin_el)
    return latin_el


def _read_theme_fonts(zin: zipfile.ZipFile, eff_target_lang: str) -> dict[str, str]:
    """Read major/minor Latin theme fonts from ppt/theme/theme1.xml."""
    fonts = {"+mj-lt": "Arial", "+mn-lt": "Arial"}
    if "ppt/theme/theme1.xml" not in zin.namelist():
        return fonts
    try:
        buf = safe_read_zip_member(zin, "ppt/theme/theme1.xml")
        root = safe_fromstring(buf, "ppt/theme/theme1.xml")
        a_ns = f"{{{NS['a']}}}"
        scheme = root.find(f".//{a_ns}fontScheme")
        if scheme is not None:
            for key, tag in (("+mj-lt", "majorFont"), ("+mn-lt", "minorFont")):
                lat = scheme.find(f"{a_ns}{tag}/{a_ns}latin")
                if lat is not None and lat.get("typeface"):
                    tf = lat.get("typeface", "Arial").strip()
                    if not _is_cjk_lang(eff_target_lang):
                        tf = resolve_jp_font(tf) or tf
                    fonts[key] = tf
    except Exception:
        pass
    return fonts


def _patch_pptx_fonts(
    root: ET.Element,
    eff_target_lang: str,
    theme_fonts: dict[str, str] | None = None,
    slide_ph_fonts: dict[tuple[str, str], str] | None = None,
) -> int:
    """Sanitize CJK fonts, non-standard <a:rFonts>, and non-Vietnamese display fonts."""
    if _is_cjk_lang(eff_target_lang):
        return 0

    a_ns = f"{{{NS['a']}}}"
    w_ns = f"{{{NS['w']}}}"
    p_ns = f"{{{NS['p']}}}"
    changed = 0
    tf_map = theme_fonts or {"+mj-lt": "Arial", "+mn-lt": "Arial"}
    ph_fmap = slide_ph_fonts or {}

    # 1. Strip non-standard <a:rFonts>/<w:rFonts> inside DrawingML character properties
    for rpr_tag in (f"{a_ns}rPr", f"{a_ns}defRPr", f"{a_ns}endParaRPr"):
        for rpr in root.iter(rpr_tag):
            for rf_tag in (f"{a_ns}rFonts", f"{w_ns}rFonts"):
                for rf in list(rpr.findall(rf_tag)):
                    cand = (
                        rf.get("ascii")
                        or rf.get(f"{w_ns}ascii")
                        or rf.get(f"{a_ns}ascii")
                        or rf.get("hAnsi")
                        or rf.get(f"{w_ns}hAnsi")
                        or rf.get("eastAsia")
                        or rf.get(f"{w_ns}eastAsia")
                        or ""
                    ).strip()
                    rpr.remove(rf)
                    changed += 1
                    if (
                        cand
                        and cand.lower() not in ICON_TYPEFACES
                        and rpr.find(f"{a_ns}latin") is None
                    ):
                        _insert_a_latin(rpr, resolve_jp_font(cand) or cand)

    # 2. Map Japanese fonts on <a:latin>, <a:ea>, <a:cs>, and <a:font script="Jpan">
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

    # 3. Conditionally replace display fonts lacking Vietnamese diacritics on VI runs only
    if eff_target_lang.strip().lower().startswith("vi"):
        para_fallback_tf: dict[int, str] = {}

        def _extract_lststyle_fonts(tx_body: ET.Element) -> dict[int, str]:
            by_lvl: dict[int, str] = {}
            lst = tx_body.find(f"{a_ns}lstStyle")
            if lst is None:
                return by_lvl
            def_lat = lst.find(f"{a_ns}defPPr/{a_ns}defRPr/{a_ns}latin")
            if def_lat is not None and def_lat.get("typeface"):
                by_lvl[-1] = def_lat.get("typeface", "").strip()
            for lvl_num in range(1, 10):
                lv_lat = lst.find(f"{a_ns}lvl{lvl_num}pPr/{a_ns}defRPr/{a_ns}latin")
                if lv_lat is not None and lv_lat.get("typeface"):
                    by_lvl[lvl_num - 1] = lv_lat.get("typeface", "").strip()
            return by_lvl

        for sp in root.iter(f"{p_ns}sp"):
            ph = sp.find(f"{p_ns}nvSpPr/{p_ns}nvPr/{p_ns}ph")
            base_tf = ph_fmap.get(("default", "other"), "+mn-lt")
            if ph is not None:
                ph_idx = ph.get("idx")
                ph_type = ph.get("type") or "body"
                if ph_idx is not None and ("idx", ph_idx) in ph_fmap:
                    base_tf = ph_fmap[("idx", ph_idx)]
                elif ("type", ph_type) in ph_fmap:
                    base_tf = ph_fmap[("type", ph_type)]
                else:
                    base_tf = "+mj-lt" if ph_type in ("title", "ctrTitle") else "+mn-lt"
            tx_body = sp.find(f"{p_ns}txBody")
            if tx_body is None:
                tx_body = sp.find(f"{a_ns}txBody")
            if tx_body is not None:
                lst_f = _extract_lststyle_fonts(tx_body)
                for p in tx_body.findall(f"{a_ns}p"):
                    ppr = p.find(f"{a_ns}pPr")
                    lvl = (
                        int(ppr.get("lvl", "0"))
                        if (ppr is not None and (ppr.get("lvl") or "").isdigit())
                        else 0
                    )
                    para_fallback_tf[id(p)] = (
                        lst_f.get(lvl) or lst_f.get(0) or lst_f.get(-1) or base_tf
                    )

        for p in root.iter(f"{a_ns}p"):
            def_tf = para_fallback_tf.get(
                id(p), ph_fmap.get(("default", "other"), "+mn-lt")
            )
            def_lat = p.find(f"{a_ns}pPr/{a_ns}defRPr/{a_ns}latin")
            if def_lat is not None and def_lat.get("typeface"):
                def_tf = (def_lat.get("typeface") or "").strip()

            for r in p.findall(f"{a_ns}r"):
                if is_pptx_icon_run(r):
                    continue
                t_el = r.find(f"{a_ns}t")
                txt = (t_el.text or "") if t_el is not None else ""
                if not has_vietnamese_ext(txt):
                    continue

                rpr = r.find(f"{a_ns}rPr")
                lat_el = rpr.find(f"{a_ns}latin") if rpr is not None else None
                if lat_el is not None:
                    tf = (lat_el.get("typeface") or "").strip()
                    resolved_tf = _resolve_typeface_name(tf, tf_map)
                    vi_safe = resolve_non_vi_display_font(resolved_tf)
                    if vi_safe and vi_safe != tf:
                        lat_el.set("typeface", vi_safe)
                        changed += 1
                        for sib_tag in (f"{a_ns}ea", f"{a_ns}cs"):
                            sib = rpr.find(sib_tag) if rpr is not None else None
                            if sib is not None:
                                sib_tf = _resolve_typeface_name(
                                    sib.get("typeface") or "", tf_map
                                )
                                if resolve_non_vi_display_font(sib_tf):
                                    sib.set("typeface", vi_safe)
                else:
                    resolved_def = _resolve_typeface_name(def_tf, tf_map)
                    vi_safe = resolve_non_vi_display_font(resolved_def)
                    if vi_safe:
                        if rpr is None:
                            rpr = ET.Element(f"{a_ns}rPr")
                            r.insert(0, rpr)
                        _insert_a_latin(rpr, vi_safe)
                        changed += 1

    return changed


def _estimate_pptx_line_width_pt(
    text: str,
    font_pt: float,
    bold: bool = False,
    typeface: str = "Arial",
    spc_pt: float = 0.0,
) -> float:
    """Measure rendered width in points for a single line of DrawingML text."""
    if not text or font_pt <= 0:
        return 0.0
    glyph_w = measure_text_width_pt(
        text, font_name=typeface or "Arial", font_pt=font_pt, bold=bold
    )
    extra_spc = spc_pt * max(0, len(text) - 1) if spc_pt else 0.0
    return max(0.0, glyph_w + extra_spc)


def _set_norm_autofit(body_pr: ET.Element, font_scale_pct: int | None = None) -> None:
    """Attach <a:normAutofit/> in ECMA-376 valid child position inside <a:bodyPr>."""
    a_ns = f"{{{NS['a']}}}"
    autofit_tags = {f"{a_ns}noAutofit", f"{a_ns}normAutofit", f"{a_ns}spAutoFit"}
    for child in list(body_pr):
        if child.tag in autofit_tags:
            body_pr.remove(child)

    norm_el = ET.Element(f"{a_ns}normAutofit")
    if font_scale_pct is not None and 15 <= font_scale_pct < 100:
        norm_el.set("fontScale", str(font_scale_pct * 1000))

    insert_at = 0
    children = list(body_pr)
    if children and children[0].tag == f"{a_ns}prstTxWarp":
        insert_at = 1
    body_pr.insert(insert_at, norm_el)


def _scale_txbody_runs(tx_body: ET.Element, scale: float, floor_sz: int = _MIN_PPTX_SZ) -> int:
    """Scale explicit run sizes and fixed point line/paragraph spacing in tx_body."""
    a_ns = f"{{{NS['a']}}}"
    scaled = 0
    for tag in (f"{a_ns}rPr", f"{a_ns}endParaRPr"):
        for rpr in tx_body.iter(tag):
            sz_str = rpr.get("sz")
            if sz_str and sz_str.isdigit():
                orig_sz = int(sz_str)
                new_sz = max(floor_sz, int(round(orig_sz * scale)))
                rpr.set("sz", str(new_sz))
                scaled += 1

    # Proportionally scale fixed <a:lnSpc><a:spcPts> and <a:spcBef>/<a:spcAft>
    # so large display callouts (e.g. 48pt with 52pt fixed line spacing) do not
    # stay 52pt apart per line after shrinking the glyphs.
    for ln_spc in tx_body.iter(f"{a_ns}lnSpc"):
        spc_pts = ln_spc.find(f"{a_ns}spcPts")
        if spc_pts is not None:
            val_str = spc_pts.get("val", "")
            if val_str.isdigit():
                orig_spc = int(val_str)
                min_spc = int(round(floor_sz * 1.15))
                spc_pts.set("val", str(max(min_spc, int(round(orig_spc * scale)))))

    for spc_tag in (f"{a_ns}spcBef", f"{a_ns}spcAft"):
        for spc_el in tx_body.iter(spc_tag):
            spc_pts = spc_el.find(f"{a_ns}spcPts")
            if spc_pts is not None:
                val_str = spc_pts.get("val", "")
                if val_str.isdigit():
                    orig_spc = int(val_str)
                    spc_pts.set("val", str(max(0, int(round(orig_spc * scale)))))

    return scaled


def _wrap_line_count(words_w: list[float], space_w: float, avail_w_pt: float) -> int:
    """Simulate greedy word-wrap + mid-word wrap for overlong tokens."""
    if not words_w:
        return 1
    cap = max(8.0, avail_w_pt)
    lines = 1
    cur_w = 0.0
    for w in words_w:
        if cur_w == 0.0:
            if w <= cap:
                cur_w = w
            else:
                extra = max(1, math.ceil(w / cap)) - 1
                lines += extra
                cur_w = max(0.01, w - extra * cap)
        elif cur_w + space_w + w <= cap:
            cur_w += space_w + w
        else:
            lines += 1
            if w <= cap:
                cur_w = w
            else:
                extra = max(1, math.ceil(w / cap)) - 1
                lines += extra
                cur_w = max(0.01, w - extra * cap)
    return lines


def _resolve_typeface_name(raw_tf: str, theme_fonts: dict[str, str]) -> str:
    clean = (raw_tf or "").strip()
    if not clean:
        return theme_fonts.get("+mn-lt", "Arial")
    if clean.startswith("+mj"):
        return theme_fonts.get("+mj-lt", "Arial")
    if clean.startswith("+mn"):
        return theme_fonts.get("+mn-lt", "Arial")
    return clean


def _measure_txbody(
    tx_body: ET.Element,
    avail_w_pt: float,
    theme_fonts: dict[str, str] | None = None,
) -> tuple[float, float, float, float]:
    """Return (max_single_line_w_pt, wrapped_h_pt, max_font_pt, max_word_w_pt)."""
    a_ns = f"{{{NS['a']}}}"
    p_tag = f"{a_ns}p"
    ppr_tag = f"{a_ns}pPr"
    r_tag = f"{a_ns}r"
    rpr_tag = f"{a_ns}rPr"
    t_tag = f"{a_ns}t"
    br_tag = f"{a_ns}br"
    tf_map = theme_fonts or {"+mj-lt": "Arial", "+mn-lt": "Arial"}

    lst_def_tf = ""
    lst_def_spc = 0.0
    lst_def_rpr = tx_body.find(f"{a_ns}lstStyle/{a_ns}lvl1pPr/{a_ns}defRPr")
    if lst_def_rpr is not None:
        lst_lat = lst_def_rpr.find(f"{a_ns}latin")
        if lst_lat is not None and lst_lat.get("typeface"):
            lst_def_tf = lst_lat.get("typeface", "")
        spc_i = _parse_signed_int(lst_def_rpr.get("spc"))
        if spc_i is not None:
            lst_def_spc = spc_i / 100.0

    max_line_w = 0.0
    total_wrapped_h = 0.0
    max_font_pt = 12.0
    max_word_w = 0.0

    for p in tx_body.findall(p_tag):
        ppr = p.find(ppr_tag)
        fixed_lh_pt: float | None = None
        pct_lh: float | None = None
        extra_p_pt = 0.0
        p_def_tf = lst_def_tf
        p_def_spc = lst_def_spc
        p_def_sz: float | None = None
        if ppr is not None:
            ln_spc = ppr.find(f"{a_ns}lnSpc")
            if ln_spc is not None:
                spc_pts = ln_spc.find(f"{a_ns}spcPts")
                spc_pct = ln_spc.find(f"{a_ns}spcPct")
                if spc_pts is not None and (spc_pts.get("val") or "").isdigit():
                    fixed_lh_pt = int(spc_pts.get("val", "0")) / 100.0
                elif spc_pct is not None and (spc_pct.get("val") or "").isdigit():
                    pct_lh = int(spc_pct.get("val", "100000")) / 100000.0
            for spc_name in ("spcBef", "spcAft"):
                spc_el = ppr.find(f"{a_ns}{spc_name}/{a_ns}spcPts")
                if spc_el is not None and (spc_el.get("val") or "").isdigit():
                    extra_p_pt += int(spc_el.get("val", "0")) / 100.0
            def_rpr = ppr.find(f"{a_ns}defRPr")
            if def_rpr is not None:
                if (def_rpr.get("sz") or "").isdigit():
                    p_def_sz = int(def_rpr.get("sz", "1400")) / 100.0
                def_lat = def_rpr.find(f"{a_ns}latin")
                if def_lat is not None and def_lat.get("typeface"):
                    p_def_tf = def_lat.get("typeface", "")
                spc_i = _parse_signed_int(def_rpr.get("spc"))
                if spc_i is not None:
                    p_def_spc = spc_i / 100.0

        # Split paragraph into explicit lines separated by <a:br/>
        lines_runs: list[list[tuple[str, float, bool, str, float]]] = [[]]
        for child in p:
            if child.tag == br_tag:
                lines_runs.append([])
            elif child.tag == r_tag:
                if is_pptx_icon_run(child):
                    continue
                t_el = child.find(t_tag)
                txt = (t_el.text or "") if t_el is not None else ""
                if not txt:
                    continue
                rpr = child.find(rpr_tag)
                font_pt = p_def_sz if p_def_sz is not None else 14.0
                bold = False
                raw_tf = p_def_tf
                spc_pt = p_def_spc
                if rpr is not None:
                    if rpr.get("sz") and rpr.get("sz", "").isdigit():
                        font_pt = int(rpr.get("sz", "1400")) / 100.0
                    bold = rpr.get("b") in ("1", "true")
                    lat_el = rpr.find(f"{a_ns}latin")
                    if lat_el is not None and lat_el.get("typeface"):
                        raw_tf = lat_el.get("typeface", "")
                    spc_i = _parse_signed_int(rpr.get("spc"))
                    if spc_i is not None:
                        spc_pt = spc_i / 100.0
                resolved_tf = _resolve_typeface_name(raw_tf, tf_map)
                max_font_pt = max(max_font_pt, font_pt)
                lines_runs[-1].append((txt, font_pt, bold, resolved_tf, spc_pt))

        para_has_text = False
        for segs in lines_runs:
            if not segs:
                continue
            para_has_text = True
            line_w = sum(
                _estimate_pptx_line_width_pt(t, fp, b, typeface=tf, spc_pt=sp_pt)
                for t, fp, b, tf, sp_pt in segs
            )
            line_fp = max(fp for _, fp, _, _, _ in segs)
            line_bold = any(b for _, _, b, _, _ in segs)
            line_tf = segs[0][3]
            line_spc = max((sp_pt for _, _, _, _, sp_pt in segs), default=0.0)
            max_line_w = max(max_line_w, line_w)

            full_line = "".join(t for t, _, _, _, _ in segs)
            words = [w for w in full_line.split() if w]
            words_w = [
                _estimate_pptx_line_width_pt(
                    w, line_fp, line_bold, typeface=line_tf, spc_pt=line_spc
                )
                for w in words
            ]
            if words_w:
                max_word_w = max(max_word_w, max(words_w))
            space_w = _estimate_pptx_line_width_pt(
                " ", line_fp, line_bold, typeface=line_tf, spc_pt=line_spc
            )
            n_wrapped = _wrap_line_count(words_w, space_w, avail_w_pt)

            lh_pt = line_fp * (pct_lh * 1.20 if pct_lh is not None else 1.28)
            if fixed_lh_pt is not None:
                lh_pt = max(line_fp * 1.15, fixed_lh_pt)
            total_wrapped_h += n_wrapped * lh_pt

        if para_has_text:
            total_wrapped_h += extra_p_pt

    return max_line_w, total_wrapped_h, max_font_pt, max_word_w


def _extract_part_ph_bounds(root: ET.Element) -> dict[tuple[str, str], tuple[int, int]]:
    """Extract placeholder (cx, cy) bounds from a slideLayout or slideMaster XML root."""
    p_ns = f"{{{NS['p']}}}"
    a_ns = f"{{{NS['a']}}}"
    bounds: dict[tuple[str, str], tuple[int, int]] = {}
    for sp in root.iter(f"{p_ns}sp"):
        ph = sp.find(f"{p_ns}nvSpPr/{p_ns}nvPr/{p_ns}ph")
        ext = sp.find(f"{p_ns}spPr/{a_ns}xfrm/{a_ns}ext")
        if ph is None or ext is None:
            continue
        try:
            cx = int(ext.get("cx", "0"))
            cy = int(ext.get("cy", "0"))
        except ValueError:
            continue
        if cx <= 0 or cy <= 0:
            continue
        ph_idx = ph.get("idx")
        ph_type = ph.get("type")
        if ph_idx is not None:
            bounds.setdefault(("idx", ph_idx), (cx, cy))
        bounds.setdefault(("type", ph_type or "body"), (cx, cy))
    return bounds


def _resolve_rel_target(source_part: str, target: str, rel_type_suffix: str, zin: zipfile.ZipFile) -> str | None:
    """Resolve a relationship target path relative to source_part."""
    rels_path = posixpath.join(
        posixpath.dirname(source_part), "_rels", posixpath.basename(source_part) + ".rels"
    )
    if rels_path not in zin.namelist():
        return None
    try:
        rels_root = safe_fromstring(safe_read_zip_member(zin, rels_path), rels_path)
    except Exception:
        return None
    for rel in rels_root.findall(f"{{{_REL_NS}}}Relationship"):
        rtype = rel.get("Type", "")
        rtarget = rel.get("Target", "")
        if rtype.endswith(rel_type_suffix) and rtarget:
            if rtarget.startswith("/"):
                return posixpath.normpath(rtarget.lstrip("/"))
            return posixpath.normpath(posixpath.join(posixpath.dirname(source_part), rtarget))
    return None


def _build_slide_placeholder_bounds(
    zin: zipfile.ZipFile,
) -> dict[str, dict[tuple[str, str], tuple[int, int]]]:
    """Map slide filename -> inherited placeholder (cx, cy) bounds from layout/master."""
    names = set(zin.namelist())
    part_bounds_cache: dict[str, dict[tuple[str, str], tuple[int, int]]] = {}

    def get_part_bounds(part_name: str) -> dict[tuple[str, str], tuple[int, int]]:
        if part_name in part_bounds_cache:
            return part_bounds_cache[part_name]
        if part_name not in names:
            part_bounds_cache[part_name] = {}
            return {}
        try:
            buf = safe_read_zip_member(zin, part_name)
            parsed = _extract_part_ph_bounds(safe_fromstring(buf, part_name))
        except Exception:
            parsed = {}
        part_bounds_cache[part_name] = parsed
        return parsed

    slide_map: dict[str, dict[tuple[str, str], tuple[int, int]]] = {}
    for fn in names:
        if not (fn.startswith("ppt/slides/") and fn.endswith(".xml")):
            continue
        layout_part = _resolve_rel_target(fn, "", "/slideLayout", zin)
        if not layout_part:
            continue
        merged: dict[tuple[str, str], tuple[int, int]] = {}
        master_part = _resolve_rel_target(layout_part, "", "/slideMaster", zin)
        if master_part:
            merged.update(get_part_bounds(master_part))
        merged.update(get_part_bounds(layout_part))
        if merged:
            slide_map[fn] = merged
    return slide_map


def _lookup_placeholder_ext(
    sp: ET.Element, ph_bounds: dict[tuple[str, str], tuple[int, int]]
) -> tuple[int, int] | None:
    """Resolve inherited (cx, cy) for a placeholder <p:sp> lacking local <a:ext>."""
    if not ph_bounds:
        return None
    p_ns = f"{{{NS['p']}}}"
    ph = sp.find(f"{p_ns}nvSpPr/{p_ns}nvPr/{p_ns}ph")
    if ph is None:
        return None
    ph_idx = ph.get("idx")
    if ph_idx is not None and ("idx", ph_idx) in ph_bounds:
        return ph_bounds[("idx", ph_idx)]
    ph_type = ph.get("type") or "body"
    return ph_bounds.get(("type", ph_type))


def _find_fitting_wrap_scale(
    tx_body: ET.Element,
    avail_w: float,
    avail_h: float,
    min_scale: float,
    start_scale: float = 0.96,
    theme_fonts: dict[str, str] | None = None,
) -> float | None:
    """Find largest scale in [min_scale, start_scale] where wrapped text fits bounds."""
    s = min(1.0, start_scale)
    best_height_only: float | None = None
    while s >= min_scale - 1e-6:
        eff_s = max(min_scale, s)
        probe = copy.deepcopy(tx_body)
        _scale_txbody_runs(probe, eff_s)
        _, h_s, _, word_w_s = _measure_txbody(probe, avail_w, theme_fonts=theme_fonts)
        if h_s <= avail_h * 0.97:
            if best_height_only is None:
                best_height_only = eff_s
            if word_w_s <= avail_w * 0.98:
                return eff_s
        if eff_s <= min_scale + 1e-6:
            break
        s *= 0.93
    return best_height_only


def _read_slide_width_emu(zin: zipfile.ZipFile) -> int:
    """Read presentation slide width in EMUs from ppt/presentation.xml (default 9144000)."""
    if "ppt/presentation.xml" not in zin.namelist():
        return 9144000
    try:
        buf = safe_read_zip_member(zin, "ppt/presentation.xml")
        pres = safe_fromstring(buf, "ppt/presentation.xml")
        sld_sz = pres.find(f"{{{NS['p']}}}sldSz")
        if sld_sz is not None:
            cx = int(sld_sz.get("cx", "0"))
            if cx > 0:
                return cx
    except Exception:
        pass
    return 9144000


def _collect_slide_shape_boxes(root: ET.Element) -> list[tuple[int, int, int, int, int]]:
    """Collect (id(el), x, y, cx, cy) in EMUs for top-level positioned slide shapes."""
    p_ns = f"{{{NS['p']}}}"
    a_ns = f"{{{NS['a']}}}"
    boxes: list[tuple[int, int, int, int, int]] = []
    sp_tree = root.find(f"{p_ns}cSld/{p_ns}spTree")
    candidates = list(sp_tree) if sp_tree is not None else list(root.iter(f"{p_ns}sp"))
    for el in candidates:
        xfrm = el.find(f"{p_ns}spPr/{a_ns}xfrm")
        if xfrm is None:
            xfrm = el.find(f"{p_ns}xfrm")
        if xfrm is None:
            continue
        off = xfrm.find(f"{a_ns}off")
        ext = xfrm.find(f"{a_ns}ext")
        if off is None or ext is None:
            continue
        try:
            x = int(off.get("x", "0"))
            y = int(off.get("y", "0"))
            cx = int(ext.get("cx", "0"))
            cy = int(ext.get("cy", "0"))
        except ValueError:
            continue
        if cx > 0 and cy > 0:
            boxes.append((id(el), x, y, cx, cy))
    return boxes


def _can_expand_auto_textbox_right(
    sp: ET.Element, tx_body: ET.Element, body_pr: ET.Element
) -> bool:
    """True for borderless, unfilled, left-aligned txBox=1 shapes with <a:spAutoFit/>."""
    p_ns = f"{{{NS['p']}}}"
    a_ns = f"{{{NS['a']}}}"
    c_nv_sp_pr = sp.find(f"{p_ns}nvSpPr/{p_ns}cNvSpPr")
    if c_nv_sp_pr is None or c_nv_sp_pr.get("txBox") != "1":
        return False
    if sp.find(f"{p_ns}nvSpPr/{p_ns}nvPr/{p_ns}ph") is not None:
        return False
    if body_pr.find(f"{a_ns}spAutoFit") is None:
        return False
    sp_pr = sp.find(f"{p_ns}spPr")
    if sp_pr is not None:
        for fill_tag in ("solidFill", "gradFill", "blipFill", "pattFill"):
            if sp_pr.find(f"{a_ns}{fill_tag}") is not None:
                return False
        ln = sp_pr.find(f"{a_ns}ln")
        if ln is not None and ln.find(f"{a_ns}noFill") is None:
            return False
    for p in tx_body.findall(f"{a_ns}p"):
        p_pr = p.find(f"{a_ns}pPr")
        if p_pr is not None and p_pr.get("algn") not in (None, "l"):
            return False
    return True


def _iter_slide_shapes_with_group_scale(
    root: ET.Element,
) -> list[tuple[ET.Element, ET.Element | None, int, int, int, int, bool]]:
    """Walk `spTree` and nested `<p:grpSp>` propagating `ext / chExt` transform scale factors.

    Returns list of `(sp, parent_el, eff_x, eff_y, eff_cx, eff_cy, has_local_ext)` in EMUs.
    """
    p_ns = f"{{{NS['p']}}}"
    a_ns = f"{{{NS['a']}}}"
    results: list[tuple[ET.Element, ET.Element | None, int, int, int, int, bool]] = []

    def _walk(container: ET.Element, sx: float, sy: float, ox_base: float, oy_base: float) -> None:
        for child in container:
            if child.tag == f"{p_ns}grpSp":
                g_xfrm = child.find(f"{p_ns}grpSpPr/{a_ns}xfrm")
                child_sx, child_sy = sx, sy
                child_ox, child_oy = ox_base, oy_base
                if g_xfrm is not None:
                    off = g_xfrm.find(f"{a_ns}off")
                    ext = g_xfrm.find(f"{a_ns}ext")
                    ch_off = g_xfrm.find(f"{a_ns}chOff")
                    ch_ext = g_xfrm.find(f"{a_ns}chExt")
                    gx = int(off.get("x", "0")) if (off is not None and (off.get("x") or "").lstrip("-").isdigit()) else 0
                    gy = int(off.get("y", "0")) if (off is not None and (off.get("y") or "").lstrip("-").isdigit()) else 0
                    gcx = int(ext.get("cx", "0")) if (ext is not None and (ext.get("cx") or "").isdigit()) else 0
                    gcy = int(ext.get("cy", "0")) if (ext is not None and (ext.get("cy") or "").isdigit()) else 0
                    chx = int(ch_off.get("x", "0")) if (ch_off is not None and (ch_off.get("x") or "").lstrip("-").isdigit()) else 0
                    chy = int(ch_off.get("y", "0")) if (ch_off is not None and (ch_off.get("y") or "").lstrip("-").isdigit()) else 0
                    chcx = int(ch_ext.get("cx", "0")) if (ch_ext is not None and (ch_ext.get("cx") or "").isdigit()) else 0
                    chcy = int(ch_ext.get("cy", "0")) if (ch_ext is not None and (ch_ext.get("cy") or "").isdigit()) else 0
                    rel_sx = (gcx / chcx) if (gcx > 0 and chcx > 0) else 1.0
                    rel_sy = (gcy / chcy) if (gcy > 0 and chcy > 0) else 1.0
                    child_ox = ox_base + sx * (gx - rel_sx * chx)
                    child_oy = oy_base + sy * (gy - rel_sy * chy)
                    child_sx = sx * rel_sx
                    child_sy = sy * rel_sy
                _walk(child, child_sx, child_sy, child_ox, child_oy)
            elif child.tag == f"{p_ns}sp":
                xfrm = child.find(f"{p_ns}spPr/{a_ns}xfrm")
                off = xfrm.find(f"{a_ns}off") if xfrm is not None else None
                ext = xfrm.find(f"{a_ns}ext") if xfrm is not None else None
                lx = ly = lcx = lcy = 0
                has_local = False
                if off is not None:
                    try:
                        lx = int(off.get("x", "0"))
                        ly = int(off.get("y", "0"))
                    except ValueError:
                        lx = ly = 0
                if ext is not None:
                    try:
                        lcx = int(ext.get("cx", "0"))
                        lcy = int(ext.get("cy", "0"))
                        has_local = lcx > 0 and lcy > 0
                    except ValueError:
                        lcx = lcy = 0
                        has_local = False
                eff_x = int(round(ox_base + sx * lx))
                eff_y = int(round(oy_base + sy * ly))
                eff_cx = int(round(sx * lcx)) if has_local else 0
                eff_cy = int(round(sy * lcy)) if has_local else 0
                results.append((child, container, eff_x, eff_y, eff_cx, eff_cy, has_local))

    sp_tree = root.find(f"{p_ns}cSld/{p_ns}spTree")
    if sp_tree is not None:
        _walk(sp_tree, 1.0, 1.0, 0.0, 0.0)
    else:
        for sp in root.iter(f"{p_ns}sp"):
            xfrm = sp.find(f"{p_ns}spPr/{a_ns}xfrm")
            off = xfrm.find(f"{a_ns}off") if xfrm is not None else None
            ext = xfrm.find(f"{a_ns}ext") if xfrm is not None else None
            lx = int(off.get("x", "0")) if (off is not None and (off.get("x") or "").lstrip("-").isdigit()) else 0
            ly = int(off.get("y", "0")) if (off is not None and (off.get("y") or "").lstrip("-").isdigit()) else 0
            lcx = int(ext.get("cx", "0")) if (ext is not None and (ext.get("cx") or "").isdigit()) else 0
            lcy = int(ext.get("cy", "0")) if (ext is not None and (ext.get("cy") or "").isdigit()) else 0
            results.append((sp, None, lx, ly, lcx, lcy, lcx > 0 and lcy > 0))
    return results


def _autofit_pptx_shapes(
    root: ET.Element,
    orig_shape_texts: dict[int, str],
    ph_bounds: dict[tuple[str, str], tuple[int, int]] | None = None,
    slide_width_emu: int = 9144000,
    theme_fonts: dict[str, str] | None = None,
) -> None:
    """Auto-fit translated PPTX shapes (<p:sp>) with group-scale propagation & peer card harmonization."""
    p_ns = f"{{{NS['p']}}}"
    a_ns = f"{{{NS['a']}}}"
    t_tag = f"{a_ns}t"
    shape_boxes = _collect_slide_shape_boxes(root)
    peer_records: list[dict] = []

    for sp, parent_el, eff_x, eff_y, eff_cx, eff_cy, has_local_ext in _iter_slide_shapes_with_group_scale(root):
        cur_txt = "".join(t.text or "" for t in sp.iter(t_tag))
        if not cur_txt.strip() or cur_txt == orig_shape_texts.get(id(sp), ""):
            continue

        tx_body = sp.find(f"{p_ns}txBody")
        if tx_body is None:
            continue

        ext = sp.find(f"{p_ns}spPr/{a_ns}xfrm/{a_ns}ext")
        cx, cy = eff_cx, eff_cy
        if (cx <= 0 or cy <= 0) and ph_bounds:
            inherited = _lookup_placeholder_ext(sp, ph_bounds)
            if inherited is not None:
                cx, cy = inherited
        if cx <= 0 or cy <= 0:
            continue

        body_pr = tx_body.find(f"{a_ns}bodyPr")
        if body_pr is None:
            continue

        def _ins_emu(attr: str, default: int) -> int:
            val = body_pr.get(attr)
            if val is not None:
                try:
                    return int(val)
                except ValueError:
                    pass
            return default

        l_ins = _ins_emu("lIns", _DEFAULT_LR_INS_EMU)
        r_ins = _ins_emu("rIns", _DEFAULT_LR_INS_EMU)
        t_ins = _ins_emu("tIns", _DEFAULT_TB_INS_EMU)
        b_ins = _ins_emu("bIns", _DEFAULT_TB_INS_EMU)

        avail_w = max(8.0, (cx - l_ins - r_ins) / _EMU_PER_PT)
        avail_h = max(8.0, (cy - t_ins - b_ins) / _EMU_PER_PT)

        max_line_w, wrapped_h, max_font_pt, max_word_w = _measure_txbody(
            tx_body, avail_w, theme_fonts=theme_fonts
        )
        min_scale = min(1.0, (_MIN_PPTX_SZ / 100.0) / max(6.5, max_font_pt))
        wrap_mode = body_pr.get("wrap", "square")
        is_ph = sp.find(f"{p_ns}nvSpPr/{p_ns}nvPr/{p_ns}ph") is not None
        orig_snapshot = copy.deepcopy(tx_body)
        applied_scale = 1.0
        n_scaled_last = 0

        if wrap_mode == "none":
            if max_line_w > avail_w:
                single_scale = max(min_scale, (avail_w / max_line_w) * 0.96)
                wrap_scale: float | None = None
                if " " in cur_txt.strip() and single_scale < 0.68:
                    word_cap = (avail_w / max_word_w) * 0.96 if max_word_w > 0 else 0.85
                    cand_start = min(0.85, word_cap)
                    if cand_start >= max(min_scale, single_scale * 1.12):
                        wrap_scale = _find_fitting_wrap_scale(
                            tx_body,
                            avail_w,
                            avail_h,
                            min_scale,
                            start_scale=cand_start,
                            theme_fonts=theme_fonts,
                        )
                        if wrap_scale is not None:
                            probe = copy.deepcopy(tx_body)
                            _scale_txbody_runs(probe, wrap_scale)
                            _, h_w, _, word_w = _measure_txbody(
                                probe, avail_w, theme_fonts=theme_fonts
                            )
                            if word_w > avail_w * 0.99 or h_w > avail_h * 0.99:
                                wrap_scale = None

                if (
                    wrap_scale is not None
                    and wrap_scale >= single_scale * 1.12
                    and wrap_scale * max_font_pt >= 8.5
                ):
                    body_pr.set("wrap", "square")
                    n_scaled_last = _scale_txbody_runs(tx_body, wrap_scale)
                    applied_scale = wrap_scale
                    _set_norm_autofit(
                        body_pr,
                        max(15, min(95, int(round(wrap_scale * 100)))) if n_scaled_last == 0 else None,
                    )
                else:
                    can_expand = ext is not None and has_local_ext and _can_expand_auto_textbox_right(
                        sp, tx_body, body_pr
                    )
                    n_scaled_last = _scale_txbody_runs(tx_body, single_scale)
                    applied_scale = single_scale
                    if n_scaled_last == 0 and not can_expand:
                        _set_norm_autofit(
                            body_pr, max(15, min(95, int(round(single_scale * 100))))
                        )
                    if can_expand:
                        scaled_w, _, _, _ = _measure_txbody(
                            tx_body, avail_w, theme_fonts=theme_fonts
                        )
                        if scaled_w > avail_w:
                            off = sp.find(f"{p_ns}spPr/{a_ns}xfrm/{a_ns}off")
                            if off is not None:
                                try:
                                    sx = int(off.get("x", "0"))
                                    sy = int(off.get("y", "0"))
                                except ValueError:
                                    sx = sy = -1
                                if sx >= 0 and sy >= 0:
                                    eff_w = max(
                                        slide_width_emu,
                                        max((bx + bcx for _, bx, _, bcx, _ in shape_boxes), default=0),
                                    )
                                    right_lim = eff_w - int(12 * _EMU_PER_PT)
                                    min_ov_y = int(2 * _EMU_PER_PT)
                                    for oid, ox, oy, ocx, ocy in shape_boxes:
                                        if (
                                            oid != id(sp)
                                            and min(sy + cy, oy + ocy) - max(sy, oy) > min_ov_y
                                            and ox >= sx + cx - min_ov_y
                                        ):
                                            right_lim = min(right_lim, ox - int(6 * _EMU_PER_PT))
                                    needed_cx = (
                                        int(math.ceil(scaled_w * 1.05 * _EMU_PER_PT))
                                        + l_ins
                                        + r_ins
                                    )
                                    new_cx = min(needed_cx, right_lim - sx)
                                    if new_cx > cx:
                                        ext.set("cx", str(new_cx))
                                        shape_boxes = [
                                            (oid, ox, oy, new_cx if oid == id(sp) else ocx, ocy)
                                            for oid, ox, oy, ocx, ocy in shape_boxes
                                        ]
        else:
            if wrapped_h > avail_h or max_word_w > avail_w:
                word_cap = (avail_w / max_word_w) * 0.96 if max_word_w > avail_w else 0.96
                start_s = min(
                    word_cap,
                    math.sqrt(avail_h / wrapped_h) * 0.98 if wrapped_h > avail_h else word_cap,
                )
                scale = _find_fitting_wrap_scale(
                    tx_body,
                    avail_w,
                    avail_h,
                    min_scale,
                    start_scale=max(min_scale, start_s),
                    theme_fonts=theme_fonts,
                )
                if scale is None:
                    scale = max(min_scale, min(start_s, (avail_h / max(1.0, wrapped_h)) * 0.95))
                n_scaled_last = _scale_txbody_runs(tx_body, scale)
                applied_scale = scale
                _set_norm_autofit(
                    body_pr,
                    max(15, min(95, int(round(scale * 100)))) if n_scaled_last == 0 else None,
                )

        if not is_ph and parent_el is not None and cx > 0:
            peer_records.append(
                {
                    "parent_id": id(parent_el),
                    "x": eff_x,
                    "y": eff_y,
                    "cx": cx,
                    "orig_font_pt": max_font_pt,
                    "applied_scale": applied_scale,
                    "tx_body": tx_body,
                    "orig_snapshot": orig_snapshot,
                    "body_pr": body_pr,
                    "n_scaled": n_scaled_last,
                }
            )

    # Slide-level peer card harmonization across aligned sibling <p:sp> cards
    # sharing original font size (within 0.5pt) and width (within 10%).
    used: set[int] = set()
    y_tol = int(15 * _EMU_PER_PT)
    x_tol = int(15 * _EMU_PER_PT)
    for i, rec_i in enumerate(peer_records):
        if i in used:
            continue
        group = [rec_i]
        used.add(i)
        for j in range(i + 1, len(peer_records)):
            if j in used:
                continue
            rec_j = peer_records[j]
            if rec_j["parent_id"] != rec_i["parent_id"]:
                continue
            if abs(rec_j["orig_font_pt"] - rec_i["orig_font_pt"]) > 0.5:
                continue
            w_ratio = abs(rec_j["cx"] - rec_i["cx"]) / max(1.0, float(rec_i["cx"]))
            if w_ratio > 0.10:
                continue
            aligned = (abs(rec_j["y"] - rec_i["y"]) <= y_tol) or (
                abs(rec_j["x"] - rec_i["x"]) <= x_tol
            )
            if aligned:
                group.append(rec_j)
                used.add(j)

        if len(group) < 2:
            continue
        min_scale_grp = min(m["applied_scale"] for m in group)
        max_scale_grp = max(m["applied_scale"] for m in group)
        if min_scale_grp >= 0.99 or max_scale_grp - min_scale_grp < 0.04:
            continue
        for member in group:
            if member["applied_scale"] <= min_scale_grp + 0.01:
                continue
            rel_ratio = min_scale_grp / max(0.01, member["applied_scale"])
            n_sc = _scale_txbody_runs(member["tx_body"], rel_ratio)
            _set_norm_autofit(
                member["body_pr"],
                max(15, min(95, int(round(min_scale_grp * 100)))) if n_sc == 0 else None,
            )


def _autofit_pptx_tables(
    root: ET.Element,
    orig_table_texts: dict[int, str],
    theme_fonts: dict[str, str] | None = None,
) -> int:
    """Auto-fit PPTX `<a:tbl>` tables with uniform scale floor >= 0.65x + row height relaxation."""
    a_ns = f"{{{NS['a']}}}"
    t_tag = f"{a_ns}t"
    changed = 0
    table_floor = 0.65

    for tbl in root.iter(f"{a_ns}tbl"):
        cur_tbl_txt = "".join(t.text or "" for t in tbl.iter(t_tag))
        if not cur_tbl_txt.strip() or cur_tbl_txt == orig_table_texts.get(id(tbl), ""):
            continue

        grid_cols = tbl.findall(f"{a_ns}tblGrid/{a_ns}gridCol")
        col_widths_emu: list[int] = []
        for gc in grid_cols:
            raw_w = (gc.get("w") or "").strip()
            col_widths_emu.append(int(raw_w) if raw_w.isdigit() else 914400)
        if not col_widths_emu:
            continue

        rows = tbl.findall(f"{a_ns}tr")
        if not rows:
            continue
        row_heights_emu = [
            int(tr.get("h", "0")) if (tr.get("h") or "").isdigit() else 0
            for tr in rows
        ]

        # Collect cell geometry (supporting gridSpan/rowSpan/hMerge/vMerge)
        cells_info: list[tuple[ET.Element, int, int, float, float]] = []
        for r_idx, tr in enumerate(rows):
            c_idx = 0
            for tc in tr.findall(f"{a_ns}tc"):
                if tc.get("hMerge") in ("1", "true") or tc.get("vMerge") in ("1", "true"):
                    c_idx += 1
                    continue
                gspan = int(tc.get("gridSpan", "1")) if (tc.get("gridSpan") or "").isdigit() else 1
                rspan = int(tc.get("rowSpan", "1")) if (tc.get("rowSpan") or "").isdigit() else 1
                tx_body = tc.find(f"{a_ns}txBody")
                if tx_body is None:
                    c_idx += gspan
                    continue
                tc_pr = tc.find(f"{a_ns}tcPr")
                def _tc_mar(attr: str, default: int) -> int:
                    if tc_pr is not None and (tc_pr.get(attr) or "").isdigit():
                        return int(tc_pr.get(attr, str(default)))
                    return default
                ml = _tc_mar("marL", _DEFAULT_LR_INS_EMU)
                mr = _tc_mar("marR", _DEFAULT_LR_INS_EMU)
                mt = _tc_mar("marT", _DEFAULT_TB_INS_EMU)
                mb = _tc_mar("marB", _DEFAULT_TB_INS_EMU)
                cw_emu = sum(col_widths_emu[c_idx : c_idx + gspan])
                rh_emu = sum(row_heights_emu[r_idx : r_idx + rspan])
                avail_w_pt = max(8.0, (cw_emu - ml - mr) / _EMU_PER_PT)
                avail_h_pt = max(8.0, (rh_emu - mt - mb) / _EMU_PER_PT) if rh_emu > 0 else 9999.0
                cells_info.append((tx_body, r_idx, rspan, avail_w_pt, avail_h_pt))
                c_idx += gspan

        # Determine uniform scale across table (floor >= 0.65x)
        needed_scale = 1.0
        for tx_body, _r_idx, _rspan, avail_w_pt, avail_h_pt in cells_info:
            if not any((t.text or "").strip() for t in tx_body.iter(t_tag)):
                continue
            _, wrapped_h, max_font_pt, max_word_w = _measure_txbody(
                tx_body, avail_w_pt, theme_fonts=theme_fonts
            )
            min_sc = max(table_floor, (_MIN_PPTX_SZ / 100.0) / max(6.5, max_font_pt))
            if max_word_w > avail_w_pt * 1.01:
                needed_scale = min(needed_scale, max(min_sc, (avail_w_pt / max_word_w) * 0.96))
            if avail_h_pt < 9000.0 and wrapped_h > avail_h_pt * 1.01:
                cand = _find_fitting_wrap_scale(
                    tx_body,
                    avail_w_pt,
                    avail_h_pt,
                    min_sc,
                    start_scale=min(0.96, math.sqrt(avail_h_pt / wrapped_h) * 0.98),
                    theme_fonts=theme_fonts,
                )
                needed_scale = min(needed_scale, cand if cand is not None else min_sc)

        if needed_scale < 0.99:
            eff_scale = max(table_floor, needed_scale)
            for tx_body, _r_idx, _rspan, _aw, _ah in cells_info:
                _scale_txbody_runs(tx_body, eff_scale)
                changed += 1

        # Relax row heights upward if text still overflows vertically after floor scale
        for tx_body, r_idx, rspan, avail_w_pt, _avail_h_pt in cells_info:
            if rspan != 1 or row_heights_emu[r_idx] <= 0:
                continue
            if not any((t.text or "").strip() for t in tx_body.iter(t_tag)):
                continue
            _, wrapped_h, _, _ = _measure_txbody(tx_body, avail_w_pt, theme_fonts=theme_fonts)
            needed_emu = int(math.ceil((wrapped_h + 7.2) * _EMU_PER_PT))
            if needed_emu > row_heights_emu[r_idx] + int(2 * _EMU_PER_PT):
                rows[r_idx].set("h", str(needed_emu))
                row_heights_emu[r_idx] = needed_emu
                changed += 1

    return changed


def _guard_pptx_smartart_and_chart(
    root: ET.Element,
    fn: str,
    orig_para_texts: dict[int, str],
) -> int:
    """Apply conservative overflow scale guards to expanded SmartArt and Chart labels."""
    a_ns = f"{{{NS['a']}}}"
    changed = 0

    if fn.startswith("ppt/diagrams/"):
        for tx_body in root.iter(f"{a_ns}txBody"):
            cur_len = sum(len(t.text or "") for t in tx_body.iter(f"{a_ns}t"))
            orig_len = sum(
                len(orig_para_texts.get(id(p), "")) for p in tx_body.findall(f"{a_ns}p")
            )
            if orig_len > 0 and cur_len / orig_len > 1.35:
                scale = max(0.70, min(0.95, 1.20 / (cur_len / orig_len)))
                _scale_txbody_runs(tx_body, scale)
                body_pr = tx_body.find(f"{a_ns}bodyPr")
                if body_pr is not None:
                    _set_norm_autofit(body_pr, max(70, int(round(scale * 100))))
                changed += 1
    elif fn.startswith("ppt/charts/"):
        c_ns = "http://schemas.openxmlformats.org/drawingml/2006/chart"
        for tag_name, threshold in (
            ("title", 1.35),
            ("dLbls", 1.45),
            ("catAx", 1.45),
            ("valAx", 1.45),
            ("legend", 1.45),
        ):
            for el in root.iter(f"{{{c_ns}}}{tag_name}"):
                cur_len = sum(len(t.text or "") for t in el.iter(f"{a_ns}t"))
                orig_len = sum(
                    len(orig_para_texts.get(id(p), "")) for p in el.iter(f"{a_ns}p")
                )
                if orig_len > 0 and cur_len / orig_len > threshold:
                    scale = max(0.72, min(0.95, 1.15 / (cur_len / orig_len)))
                    for rpr_tag in (f"{a_ns}defRPr", f"{a_ns}rPr"):
                        for rpr in el.iter(rpr_tag):
                            sz_str = rpr.get("sz")
                            if sz_str and sz_str.isdigit():
                                new_sz = max(700, int(round(int(sz_str) * scale)))
                                rpr.set("sz", str(new_sz))
                                changed += 1
    return changed


def _process_pptx_comments(buffer: bytes, fn: str, tmap: dict[str, str]) -> tuple[bytes, int]:
    """Translate <p:text> elements inside ppt/comments/comment*.xml."""
    if not tmap:
        return buffer, 0
    changed = 0
    try:
        register_document_namespaces(buffer)
        root = safe_fromstring(buffer, fn)
        p_text_tag = f"{{{NS['p']}}}text"
        for text_el in root.iter(p_text_tag):
            raw = text_el.text or ""
            clean = raw.strip()
            if not clean:
                continue
            trans = replace_in_text(clean, tmap)
            if trans and trans != clean:
                lead = raw[: len(raw) - len(raw.lstrip())]
                trail = raw[len(raw.rstrip()) :]
                text_el.text = f"{lead}{trans}{trail}"
                changed += 1
        if changed > 0:
            return preserve_xml_declaration(root, buffer), changed
    except Exception as exc:
        logger.warning("Error processing PPTX comment %s: %s", fn, exc)
    finally:
        ET.register_namespace("", NS["main"])
    return buffer, 0


def _extract_part_ph_fonts(root: ET.Element) -> dict[tuple[str, str], str]:
    """Extract inherited Latin typefaces from slideMaster txStyles and master/layout placeholders."""
    p_ns = f"{{{NS['p']}}}"
    a_ns = f"{{{NS['a']}}}"
    out: dict[tuple[str, str], str] = {}

    tx_styles = root.find(f"{p_ns}txStyles")
    if tx_styles is not None:
        t_lat = tx_styles.find(f"{p_ns}titleStyle/{a_ns}lvl1pPr/{a_ns}defRPr/{a_ns}latin")
        if t_lat is not None and t_lat.get("typeface"):
            tf = t_lat.get("typeface", "").strip()
            out[("type", "title")] = tf
            out[("type", "ctrTitle")] = tf
        b_lat = tx_styles.find(f"{p_ns}bodyStyle/{a_ns}lvl1pPr/{a_ns}defRPr/{a_ns}latin")
        if b_lat is not None and b_lat.get("typeface"):
            tf = b_lat.get("typeface", "").strip()
            out[("type", "body")] = tf
            out[("type", "subTitle")] = tf
        o_lat = tx_styles.find(f"{p_ns}otherStyle/{a_ns}lvl1pPr/{a_ns}defRPr/{a_ns}latin")
        if o_lat is not None and o_lat.get("typeface"):
            out[("default", "other")] = o_lat.get("typeface", "").strip()

    for sp in root.iter(f"{p_ns}sp"):
        ph = sp.find(f"{p_ns}nvSpPr/{p_ns}nvPr/{p_ns}ph")
        if ph is None:
            continue
        txb = sp.find(f"{p_ns}txBody")
        if txb is None:
            txb = sp.find(f"{a_ns}txBody")
        if txb is None:
            continue
        lat = txb.find(f"{a_ns}lstStyle/{a_ns}lvl1pPr/{a_ns}defRPr/{a_ns}latin")
        if lat is None:
            lat = txb.find(f"{a_ns}p/{a_ns}pPr/{a_ns}defRPr/{a_ns}latin")
        if lat is not None and lat.get("typeface"):
            tf = lat.get("typeface", "").strip()
            ph_type = ph.get("type") or "body"
            out[("type", ph_type)] = tf
            if ph.get("idx") is not None:
                out[("idx", ph.get("idx", ""))] = tf
    return out


def _build_slide_inherited_fonts(
    zin: zipfile.ZipFile,
) -> dict[str, dict[tuple[str, str], str]]:
    """Map slide filename -> inherited placeholder/master Latin typefaces."""
    names = set(zin.namelist())
    part_cache: dict[str, dict[tuple[str, str], str]] = {}

    def _get_part_fonts(part_name: str) -> dict[tuple[str, str], str]:
        if part_name in part_cache:
            return part_cache[part_name]
        if part_name not in names:
            part_cache[part_name] = {}
            return {}
        try:
            buf = safe_read_zip_member(zin, part_name)
            parsed = _extract_part_ph_fonts(safe_fromstring(buf, part_name))
        except Exception:
            parsed = {}
        part_cache[part_name] = parsed
        return parsed

    slide_map: dict[str, dict[tuple[str, str], str]] = {}
    for fn in names:
        if fn.startswith("ppt/slideLayouts/") and fn.endswith(".xml"):
            master_part = _resolve_rel_target(fn, "", "/slideMaster", zin)
            merged_l: dict[tuple[str, str], str] = {}
            if master_part:
                merged_l.update(_get_part_fonts(master_part))
            merged_l.update(_get_part_fonts(fn))
            if merged_l:
                slide_map[fn] = merged_l
        elif fn.startswith("ppt/slides/") and fn.endswith(".xml"):
            layout_part = _resolve_rel_target(fn, "", "/slideLayout", zin)
            if not layout_part:
                continue
            merged: dict[tuple[str, str], str] = {}
            master_part = _resolve_rel_target(layout_part, "", "/slideMaster", zin)
            if master_part:
                merged.update(_get_part_fonts(master_part))
            merged.update(_get_part_fonts(layout_part))
            if merged:
                slide_map[fn] = merged
    return slide_map


def reconstruct_pptx(
    file_path: str,
    segments: list[dict],
    output_path: str,
    target_lang: str | None = None,
    translate_embedded_images: bool = False,
    source_lang: str = "auto",
    image_translate_fn: Callable[..., Any] | None = None,
) -> str:
    """Deterministic PPTX reconstruction.

    Processes all text-bearing XML files including:
    - Slides (ppt/slides/slide*.xml)
    - Slide layouts (ppt/slideLayouts/*.xml)
    - Slide masters (ppt/slideMasters/*.xml)
    - Notes slides (ppt/notesSlides/*.xml)
    - SmartArt diagrams (ppt/diagrams/*.xml) & charts (ppt/charts/*.xml)
    - Legacy comments (ppt/comments/comment*.xml)
    - Theme fonts (ppt/theme/theme*.xml) & docProps metadata

    Args:
        file_path: Path to original .pptx file.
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
        slide_ph_bounds = _build_slide_placeholder_bounds(zin)
        slide_width_emu = _read_slide_width_emu(zin)
        theme_fonts = _read_theme_fonts(zin, eff_target_lang)
        slide_inh_fonts = (
            _build_slide_inherited_fonts(zin)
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

            if fn.startswith("ppt/comments/") and fn.endswith(".xml"):
                buffer, cm_cnt = _process_pptx_comments(buffer, fn, tmap)
                replaced += cm_cnt
                zout.writestr(item, buffer)
                continue

            if fn.startswith("ppt/theme/") and fn.endswith(".xml"):
                if not _is_cjk_lang(eff_target_lang):
                    try:
                        register_document_namespaces(buffer)
                        root = safe_fromstring(buffer, fn)
                        if (
                            _patch_pptx_fonts(
                                root, eff_target_lang, theme_fonts=theme_fonts
                            )
                            > 0
                        ):
                            buffer = preserve_xml_declaration(root, buffer)
                    except Exception as e:
                        logger.warning(f"Error patching PPTX theme {fn}: {e}")
                    finally:
                        ET.register_namespace("", NS["main"])
                zout.writestr(item, buffer)
                continue

            if (
                translate_embedded_images
                and fn.startswith("ppt/media/")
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

            # Process all PPTX DrawingML XML files that may contain text/fonts
            if _is_pptx_xml(fn):
                try:
                    register_document_namespaces(buffer)
                    root = safe_fromstring(buffer, fn)

                    para_tag = f"{{{NS['a']}}}p"
                    r_tag = f"{{{NS['a']}}}r"
                    t_tag = f"{{{NS['a']}}}t"
                    sp_tag = f"{{{NS['p']}}}sp"
                    tbl_tag = f"{{{NS['a']}}}tbl"

                    orig_shape_texts = (
                        {
                            id(sp): "".join(t.text or "" for t in sp.iter(t_tag))
                            for sp in root.iter(sp_tag)
                        }
                        if fn.startswith("ppt/slides/")
                        else {}
                    )
                    orig_table_texts = (
                        {
                            id(tb): "".join(t.text or "" for t in tb.iter(t_tag))
                            for tb in root.iter(tbl_tag)
                        }
                        if fn.startswith("ppt/slides/")
                        else {}
                    )
                    orig_para_texts = (
                        {
                            id(p): "".join(t.text or "" for t in p.iter(t_tag))
                            for p in root.iter(para_tag)
                        }
                        if fn.startswith(("ppt/diagrams/", "ppt/charts/"))
                        else {}
                    )

                    count = (
                        replace_paragraph_runs(
                            root,
                            tmap,
                            para_tag,
                            r_tag,
                            t_tag,
                            "a",
                        )
                        if tmap
                        else 0
                    )
                    if tmap and fn.startswith("ppt/charts/"):
                        count += replace_chart_string_values(root, tmap)

                    font_changed = _patch_pptx_fonts(
                        root,
                        eff_target_lang,
                        theme_fonts=theme_fonts,
                        slide_ph_fonts=slide_inh_fonts.get(fn),
                    )

                    layout_changed = 0
                    if count > 0 and orig_shape_texts:
                        _autofit_pptx_shapes(
                            root,
                            orig_shape_texts,
                            slide_ph_bounds.get(fn),
                            slide_width_emu=slide_width_emu,
                            theme_fonts=theme_fonts,
                        )
                    if count > 0 and orig_table_texts:
                        layout_changed += _autofit_pptx_tables(
                            root,
                            orig_table_texts,
                            theme_fonts=theme_fonts,
                        )
                    if count > 0 and orig_para_texts:
                        layout_changed += _guard_pptx_smartart_and_chart(
                            root,
                            fn,
                            orig_para_texts,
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

    logger.info(f"PPTX reconstruction: {replaced} replacements → {output_path}")
    return output_path
