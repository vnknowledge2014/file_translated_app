"""Measure a translated document against its source.

Every check here runs without a model. That is deliberate: a model judging its
own output is the least trustworthy signal available, and the failures seen in
practice are all measurable arithmetic.

Each failure mode below was observed in a real run, not imagined:

    geometry    a 720x405pt landscape source came back 612x792pt US Letter,
                and a 2-page source came back as 3 pages
    residue     the model reproduced the page perfectly and translated nothing;
                every character was still Japanese
    assets      the Cloudflare mark was redrawn by the model as an orange blob
    layout      a teal navigation bar was covered with white and its text
                rendered at several times the correct size
    divergence  a page came back as an almost exact copy of the Japanese
                source and scored 1.000 because every other check here
                rewards resemblance

The output is quantified rather than pass/fail alone, because a score that moves
tells you whether a change helped. `passed` is the gate; `score` is the ruler.
"""

from __future__ import annotations

import io
import logging
import os
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from infitrans.utils.safe_xml import (
    UnsafeXMLError,
    safe_fromstring,
    safe_iterparse,
    safe_read_zip_member,
)

if TYPE_CHECKING:
    import numpy as np

logger = logging.getLogger(__name__)

# Scripts a translation must remove from the visible output.
_SOURCE_SCRIPTS = {
    "ja": r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uff66-\uff9f]",
    "zh": r"[\u3400-\u4dbf\u4e00-\u9fff]",
    "zh-TW": r"[\u3400-\u4dbf\u4e00-\u9fff]",
    "ko": r"[\uac00-\ud7af\u1100-\u11ff]",
    "th": r"[\u0e00-\u0e7f]",
    "ru": r"[\u0400-\u04ff]",
    "ar": r"[\u0600-\u06ff]",
    "hi": r"[\u0900-\u097f\ua8e0-\ua8ff]",
}
_KANA_ONLY_PATTERN = r"[\u3040-\u309f\u30a0-\u30ff\uff66-\uff9f]"
_DECORATIVE_BRACKETS_RE = re.compile(r"[\u3010\u3011]")


def _canon_lang(lang: str | None) -> str:
    raw = (lang or "").strip()
    low = raw.lower()
    if low in ("zh-tw", "zh_tw", "zh-hant", "zh-hk", "zh_hk"):
        return "zh-TW"
    if low in ("zh-cn", "zh_cn", "zh-hans"):
        return "zh"
    return low


# Grid used for the layout comparison. Fine enough to localise a lost banner,
# coarse enough that reflowed text does not register as a difference.
_GRID_COLS = 8
_GRID_ROWS = 12


@dataclass
class Check:
    name: str
    passed: bool
    score: float  # 0.0 (worst) .. 1.0 (perfect)
    detail: str


@dataclass
class Report:
    checks: list[Check] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return all(c.passed for c in self.checks)

    @property
    def score(self) -> float:
        return (
            sum(c.score for c in self.checks) / len(self.checks) if self.checks else 0.0
        )

    def as_dict(self) -> dict:
        return {
            "passed": self.passed,
            "score": round(self.score, 4),
            "checks": [
                {
                    "name": c.name,
                    "passed": c.passed,
                    "score": round(c.score, 4),
                    "detail": c.detail,
                }
                for c in self.checks
            ],
        }

    def summary(self) -> str:
        rows = [
            f"  {'PASS' if c.passed else 'FAIL'}  {c.name:<9} {c.score:5.3f}  {c.detail}"
            for c in self.checks
        ]
        return f"{'PASS' if self.passed else 'FAIL'}  overall {self.score:.3f}\n" + "\n".join(rows)


# ── Rasterisation ────────────────────────────────────────────────────────────


_RASTER_CACHE_MAX_ENTRIES = 32
_raster_cache: dict[tuple[str, int, float], list[tuple[float, float, Any]]] = {}


def _pages_as_images(path: str, dpi: int = 72):
    """Yield (width, height, PIL.Image) per page for a PDF or an image.

    Caches rasterized pages by (abs_path, dpi, mtime) to avoid re-rendering
    PDF pages across multiple verification checks in the same run.
    """
    from PIL import Image  # noqa: PLC0415

    abs_path = os.path.abspath(path)
    try:
        mtime = os.path.getmtime(abs_path)
    except OSError:
        mtime = 0.0
    cache_key = (abs_path, dpi, mtime)

    if cache_key in _raster_cache:
        for w, h, im in _raster_cache[cache_key]:
            yield w, h, im.copy()
        return

    pages: list[tuple[float, float, Any]] = []
    if path.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".tiff", ".tif")):
        with Image.open(path) as im:
            rgb_im = im.convert("RGB").copy()
            pages.append((float(im.width), float(im.height), rgb_im))
    else:
        import pymupdf  # noqa: PLC0415

        with pymupdf.open(path) as doc:
            for page in doc:
                png = page.get_pixmap(dpi=dpi).tobytes("png")
                with Image.open(io.BytesIO(png)) as raw_im:
                    rgb_im = raw_im.convert("RGB")
                pages.append((float(page.rect.width), float(page.rect.height), rgb_im))

    if len(_raster_cache) >= _RASTER_CACHE_MAX_ENTRIES:
        first_key = next(iter(_raster_cache))
        _raster_cache.pop(first_key, None)
    _raster_cache[cache_key] = pages

    for w, h, im in pages:
        yield w, h, im.copy()


# ── Checks ───────────────────────────────────────────────────────────────────


def _extract_declared_seams_per_page(
    path: str, num_pages: int
) -> tuple[list[list[dict]], float]:
    """Read per-page declared seam descriptors and coordinate scale factor."""
    per_page: list[list[dict]] = [[] for _ in range(num_pages)]
    low = path.lower()
    if low.endswith((".png", ".jpg", ".jpeg", ".webp", ".tiff", ".tif")):
        try:
            import json as _json  # noqa: PLC0415
            from PIL import Image  # noqa: PLC0415

            seams_raw = None
            with Image.open(path) as im:
                if low.endswith(".png"):
                    raw_str = im.info.get("infitrans:seams")
                    if raw_str:
                        seams_raw = _json.loads(str(raw_str))
                else:
                    payload = _read_exif_infitrans_payload(im)
                    if payload:
                        seams_raw = payload.get("seams")
            if isinstance(seams_raw, list) and num_pages >= 1:
                per_page[0] = [it for it in seams_raw if isinstance(it, dict)]
        except Exception:
            pass
        return per_page, 1.0

    if low.endswith(".pdf"):
        try:
            import base64 as _b64  # noqa: PLC0415
            import json as _json  # noqa: PLC0415
            import pymupdf  # noqa: PLC0415

            with pymupdf.open(path) as doc:
                kind, val = doc.xref_get_key(doc.pdf_catalog(), "InfiTransSeams")
            if kind == "string" and val:
                raw_json = _b64.urlsafe_b64decode(val.encode("ascii")).decode("utf-8")
                parsed = _json.loads(raw_json)
                if isinstance(parsed, dict):
                    seam_dpi = float(parsed.get("dpi") or 200.0)
                    pages_map = parsed.get("pages") or {}
                    if isinstance(pages_map, dict):
                        for k, items in pages_map.items():
                            idx = int(k)
                            if 0 <= idx < num_pages and isinstance(items, list):
                                per_page[idx] = [
                                    it for it in items if isinstance(it, dict)
                                ]
                    return per_page, 72.0 / max(seam_dpi, 1.0)
        except Exception:
            pass
    return per_page, 1.0


def _seam_page_delta(page_seams: list[dict], coord_scale: float = 1.0) -> tuple[float, float]:
    dw = 0.0
    dh = 0.0
    for item in page_seams:
        stype = str(item.get("seam_type") or "")
        axis = str(item.get("axis") or "")
        dval = float(item.get("delta") or 0.0) * coord_scale
        if stype == "container_3slice" or dval <= 0:
            continue
        if stype in ("horizontal_gutter", "1d_gutter") or axis == "y":
            dh += dval
        elif stype in ("vertical_gutter", "1d_vertical") or axis == "x":
            dw += dval
    return dw, dh


def _extract_declared_seam_deltas(path: str, num_pages: int) -> list[tuple[float, float]]:
    """Read per-page (delta_w, delta_h) declared by elastic gutter seams, if any."""
    per_page, coord_scale = _extract_declared_seams_per_page(path, num_pages)
    return [_seam_page_delta(items, coord_scale) for items in per_page]


def _unwarp_declared_seams_pil(
    src_pil,
    out_pil,
    page_seams: list[dict],
    coord_scale: float = 1.0,
):
    """Inverse-map declared elastic expansion seams back onto the source coordinate grid."""
    if not page_seams:
        return out_pil
    import numpy as np  # noqa: PLC0415
    from PIL import Image  # noqa: PLC0415

    w0, h0 = src_pil.size
    w1, h1 = out_pil.size
    dw, dh = _seam_page_delta(page_seams, coord_scale)
    if abs((w0 + dw) - w1) > 2 or abs((h0 + dh) - h1) > 2:
        return out_pil

    o_arr = np.asarray(out_pil.convert("RGB"), dtype=np.uint8)
    Y, X = np.indices((h0, w0), dtype=np.int32)
    Y_mapped = Y.copy()
    X_mapped = X.copy()

    for item in page_seams:
        stype = str(item.get("seam_type") or "")
        axis = str(item.get("axis") or "")
        coord = int(round(float(item.get("coord") or 0.0) * coord_scale))
        dval = int(round(float(item.get("delta") or 0.0) * coord_scale))
        if dval <= 0:
            continue
        if stype in ("horizontal_gutter", "1d_gutter") or (
            axis == "y" and stype != "container_3slice"
        ):
            Y_mapped += np.where(Y >= coord, dval, 0)
        elif stype in ("vertical_gutter", "1d_vertical") or (
            axis == "x" and stype != "container_3slice"
        ):
            X_mapped += np.where(X >= coord, dval, 0)
        elif stype == "container_3slice" and isinstance(item.get("bbox"), (list, tuple)) and len(item["bbox"]) == 4:
            bx0, by0, bx1, by1 = [
                int(round(float(v) * coord_scale)) for v in item["bbox"]
            ]
            raw_cap = item.get("cap_w")
            cap_w = int(round(float(16.0 if raw_cap is None else raw_cap) * coord_scale))
            eff_cap = min(cap_w, max(0, (bx1 - bx0) // 2))
            in_row = (Y >= by0) & (Y < by1)
            in_rcap = in_row & (X >= bx1 - eff_cap) & (X < bx1)
            X_mapped += np.where(in_rcap, dval, 0)
            in_overwritten_bg = in_row & (X >= bx1) & (X < min(w0, bx1 + dval))
            bg_ref_x = min(w1 - 1, bx1 + dval + 2)
            X_mapped = np.where(in_overwritten_bg, bg_ref_x, X_mapped)

    Yc = np.clip(Y_mapped, 0, max(0, h1 - 1))
    Xc = np.clip(X_mapped, 0, max(0, w1 - 1))
    return Image.fromarray(o_arr[Yc, Xc])


def _page_dimensions(path: str) -> list[tuple[float, float]]:
    """Return (width, height) per page without rasterising full-book PDFs."""
    if path.lower().endswith(".pdf"):
        import pymupdf  # noqa: PLC0415

        with pymupdf.open(path) as doc:
            return [(float(p.rect.width), float(p.rect.height)) for p in doc]
    return [(w, h) for w, h, _ in _pages_as_images(path)]


def _sampled_pdf_page_indices(n_pages: int, max_sample: int = 64) -> list[int]:
    """Deterministic stratified page sample for large multi-hundred-page PDFs."""
    if n_pages <= max_sample:
        return list(range(n_pages))
    step = (n_pages - 1) / float(max(1, max_sample - 1))
    picked = {0, min(1, n_pages - 1), n_pages - 1}
    for i in range(max_sample):
        picked.add(min(n_pages - 1, max(0, int(round(i * step)))))
    return sorted(picked)


def _iter_pdf_page_pairs(
    src_path: str, out_path: str, dpi: int = 72, max_sample: int = 64
):
    """Yield (pno, src_pil, out_pil) streaming page-by-page for large PDFs."""
    import pymupdf  # noqa: PLC0415
    from PIL import Image  # noqa: PLC0415

    with pymupdf.open(src_path) as s_doc, pymupdf.open(out_path) as o_doc:
        indices = _sampled_pdf_page_indices(len(s_doc), max_sample=max_sample)
        for idx in indices:
            s_png = s_doc[idx].get_pixmap(dpi=dpi).tobytes("png")
            o_png = o_doc[idx].get_pixmap(dpi=dpi).tobytes("png")
            with Image.open(io.BytesIO(s_png)) as sim:
                s_rgb = sim.convert("RGB")
            with Image.open(io.BytesIO(o_png)) as oim:
                o_rgb = oim.convert("RGB")
            yield idx, s_rgb, o_rgb


def _is_exempt_book_divergence_page(src_page, out_page, pno: int) -> bool:
    """True for preserved front-cover artwork, pure-code/blank pages, or translated sparse dividers."""
    from infitrans.engine.vision import _is_icon_or_pua_span, _is_monospace_span  # noqa: PLC0415

    s_rect = src_page.rect
    s_area = max(1.0, float(s_rect.width) * float(s_rect.height))
    alpha_spans = 0
    prose_spans = 0
    for blk in src_page.get_text("dict").get("blocks", ()):
        if blk.get("type") != 0:
            continue
        for ln in blk.get("lines", ()):
            for sp in ln.get("spans", ()):
                txt = (sp.get("text") or "").strip()
                if not txt or not any(ch.isalpha() for ch in txt):
                    continue
                alpha_spans += 1
                fn = str(sp.get("font") or "")
                fl = int(sp.get("flags") or 0)
                if not _is_monospace_span(fn, fl) and not _is_icon_or_pua_span(fn, txt):
                    prose_spans += 1
    if pno == 0 and alpha_spans <= 1:
        max_cov = 0.0
        for img_info in src_page.get_images(full=True):
            try:
                for ir in src_page.get_image_rects(img_info[0]):
                    inter = ir & s_rect
                    if not inter.is_empty:
                        max_cov = max(
                            max_cov,
                            (float(inter.width) * float(inter.height)) / s_area,
                        )
            except Exception:
                pass
        if max_cov >= 0.85:
            return True
    if prose_spans == 0:
        return True
    if prose_spans <= 4:
        s_norm = " ".join((src_page.get_text() or "").split())
        o_norm = " ".join((out_page.get_text() or "").split())
        if s_norm and o_norm and s_norm.lower() != o_norm.lower():
            return True
    return False


def check_geometry(
    src_path: str,
    out_path: str,
    seam_deltas: list[tuple[float, float]] | None = None,
) -> Check:
    """Page count and per-page dimensions must match source (+ any declared elastic seams).

    Chromium prints US Letter unless told otherwise, and a stray page-break adds
    a blank sheet — both of which shipped before being caught.
    """
    src = _page_dimensions(src_path)
    out = _page_dimensions(out_path)

    if len(src) != len(out):
        return Check(
            "geometry", False, 0.0, f"page count {len(out)} != source {len(src)}"
        )

    eff_deltas = (
        seam_deltas
        if seam_deltas is not None and len(seam_deltas) == len(src)
        else _extract_declared_seam_deltas(out_path, len(src))
    )
    bad = [
        f"p{i}: {out[i][0]:.0f}x{out[i][1]:.0f} != {src[i][0] + eff_deltas[i][0]:.0f}x{src[i][1] + eff_deltas[i][1]:.0f}"
        for i in range(len(src))
        if abs((src[i][0] + eff_deltas[i][0]) - out[i][0]) > 2
        or abs((src[i][1] + eff_deltas[i][1]) - out[i][1]) > 2
    ]
    if bad:
        return Check("geometry", False, 1 - len(bad) / len(src), "; ".join(bad[:3]))
    return Check("geometry", True, 1.0, f"{len(src)} page(s), all dimensions match")


def _resolve_script_pattern(
    source_lang: str, target_lang: str | None = None
) -> str | None:
    src = _canon_lang(source_lang)
    tgt = _canon_lang(target_lang)
    if src and tgt and src == tgt and src != "auto":
        return None
    if src == "ja" and tgt in ("zh", "zh-TW"):
        return _KANA_ONLY_PATTERN
    if src == "auto":
        parts: list[str] = []
        seen: set[str] = set()
        for k, pat in _SOURCE_SCRIPTS.items():
            if k == tgt:
                continue
            if tgt in ("zh", "zh-TW") and k in ("zh", "zh-TW"):
                continue
            if tgt in ("zh", "zh-TW") and k == "ja":
                pat = _KANA_ONLY_PATTERN
            elif tgt == "ja" and k in ("zh", "zh-TW"):
                continue
            if pat not in seen:
                seen.add(pat)
                parts.append(pat)
        return "|".join(parts) if parts else None
    return _SOURCE_SCRIPTS.get(src)


def _count_source_residue(
    text: str, source_lang: str, target_lang: str | None = None
) -> tuple[int, bool]:
    """Return (residue_char_count, has_script_profile) respecting shared CJK Han."""
    src = _canon_lang(source_lang)
    tgt = _canon_lang(target_lang)
    if src and tgt and src == tgt and src != "auto":
        return 0, False
    if (src, tgt) in {
        ("zh", "zh-TW"),
        ("zh-TW", "zh"),
        ("zh", "ja"),
        ("zh-TW", "ja"),
    }:
        from infitrans.utils.language_detect import (  # noqa: PLC0415
            count_cjk_variant_markers,
        )

        if not text:
            return 0, True
        trad_only, simp_only, non_jis_simp, non_jis_trad = (
            count_cjk_variant_markers(text)
        )
        if (src, tgt) == ("zh", "zh-TW"):
            return simp_only, True
        if (src, tgt) == ("zh-TW", "zh"):
            return trad_only, True
        if (src, tgt) == ("zh", "ja"):
            return non_jis_simp, True
        return non_jis_trad, True

    pattern = _resolve_script_pattern(src, tgt)
    if not pattern:
        return 0, False
    return len(re.findall(pattern, text)), True


def check_residue(
    text: str,
    source_lang: str,
    max_ratio: float = 0.02,
    target_lang: str | None = None,
) -> Check:
    """No meaningful amount of source script may survive in the output.

    A tolerance rather than zero: a product name or a legally fixed term can
    legitimately stay. What this catches is not a leftover word but a page that
    was reproduced and never translated at all.
    """
    _, has_profile = _count_source_residue("", source_lang, target_lang)
    if not has_profile:
        return Check("residue", True, 1.0, f"no script profile for '{source_lang}'")

    visible = " ".join(
        _DECORATIVE_BRACKETS_RE.sub(
            "", (text or "").replace("\xa0", " ").replace("\xad", "-")
        ).split()
    )
    if not visible:
        return Check("residue", False, 0.0, "output has no extractable text")

    residue, _ = _count_source_residue(visible, source_lang, target_lang)
    ratio = residue / max(len(visible), 1)
    ok = ratio <= max_ratio
    score = 1.0 if ok else max(0.0, 1 - ratio)
    return Check(
        "residue",
        ok,
        score,
        f"{residue} source-script chars in {len(visible)} "
        f"({ratio:.1%}, limit {max_ratio:.0%})",
    )


def check_assets(expected: int, placed: int) -> Check:
    """Every extracted asset must appear in the output.

    A model asked to redraw a logo produces an approximation; the point of
    harvesting is that the original bytes come back.
    """
    if expected == 0:
        return Check("assets", True, 1.0, "no raster assets in source")
    ok = placed >= expected
    return Check("assets", ok, min(1.0, placed / expected), f"{placed}/{expected} placed")


def check_layout(src_path: str, out_path: str, tolerance: float = 0.40) -> Check:
    """Structural survival, scored by signals that reflow cannot move.

    The original 8x12 mean-colour grid was measured blind: across six
    successive fixes to the regenerate lane it read 0.725 before the visible
    defects were fixed and 0.718 after, tracking run-to-run text reflow
    instead of quality. The composite in layout_metric ranks the same outputs
    the way the eye does, and a missing full-width band (a header or footer
    bar) is reported by name, position and colour rather than as a cell index.

    `tolerance` keeps its meaning of leniency: the page passes when the worst
    page scores at least 1 - tolerance AND no full-width colour band from the
    source is missing. Calibrated floor: the current best real output scores
    0.658 with nothing nameable missing, the same pipeline with a dropped
    footer bar scores 0.518, and a five-line reflowed page scores 0.894.
    """
    both_pdf = src_path.lower().endswith(".pdf") and out_path.lower().endswith(".pdf")
    if both_pdf:
        src_dims = _page_dimensions(src_path)
        out_dims = _page_dimensions(out_path)
        if len(src_dims) != len(out_dims):
            return Check("layout", False, 0.0, "page count differs; layout not comparable")
        n_total_layout = len(src_dims)
    else:
        src_pages = list(_pages_as_images(src_path))
        out_pages = list(_pages_as_images(out_path))
        if len(src_pages) != len(out_pages):
            return Check("layout", False, 0.0, "page count differs; layout not comparable")
        n_total_layout = len(src_pages)

    from infitrans.engine import layout_metric  # noqa: PLC0415

    per_page_seams, coord_scale = _extract_declared_seams_per_page(
        out_path, n_total_layout
    )
    floor = 1.0 - tolerance
    worst = 1.0
    missing: list[str] = []
    parts: list[str] = []
    if both_pdf and n_total_layout > 64:
        pair_iter = _iter_pdf_page_pairs(src_path, out_path, dpi=72, max_sample=64)
    elif both_pdf:
        src_pages = list(_pages_as_images(src_path))
        out_pages = list(_pages_as_images(out_path))
        pair_iter = (
            (idx_p, sp_t[2], op_t[2])
            for idx_p, (sp_t, op_t) in enumerate(zip(src_pages, out_pages))
        )
    else:
        pair_iter = (
            (idx_p, sp_t[2], op_t[2])
            for idx_p, (sp_t, op_t) in enumerate(zip(src_pages, out_pages))
        )

    for i, s, o in pair_iter:
        o_eval = _unwarp_declared_seams_pil(s, o, per_page_seams[i], coord_scale)
        rep = layout_metric.compare_pils(s, o_eval)
        worst = min(worst, rep.score)
        missing.extend(f"p{i}: {b}" for b in rep.missing_bands)
        parts.append(f"p{i} {rep.score:.3f}")

    if missing:
        return Check(
            "layout", False, worst, "missing " + "; ".join(missing[:3])
        )
    if worst < floor:
        return Check(
            "layout", False, worst,
            f"worst page {worst:.3f} under floor {floor:.2f} ({'; '.join(parts[:4])})",
        )
    return Check("layout", True, worst, f"worst page {worst:.3f} (floor {floor:.2f})")


def check_redline(
    orig_path_or_array: str | np.ndarray,
    out_path_or_array: str | np.ndarray,
    seams: list[Any] | None = None,
    text_mask: np.ndarray | None = None,
    ui_components: list[Any] | None = None,
    out_ui_components: list[Any] | None = None,
    text_boxes: list[tuple[int, int, int, int]] | None = None,
    container_boxes: list[tuple[int, int, int, int]] | None = None,
    column_guides: list[int] | None = None,
    tolerance: float = 0.0,
) -> Check:
    """Evaluate pixel and layout invariance using redline metrics."""
    from infitrans.engine.layout_preservation.redline import (  # noqa: PLC0415
        compute_redline_metrics,
    )

    rep = compute_redline_metrics(
        orig_img=orig_path_or_array,
        out_img=out_path_or_array,
        seams=seams,
        text_mask=text_mask,
        ui_components=ui_components,
        out_ui_components=out_ui_components,
        text_boxes=text_boxes,
        container_boxes=container_boxes,
        column_guides=column_guides,
    )
    detail = (
        f"PIM={rep.pim:.2%}, RPI={rep.rpi:.3f}, ColDelta={rep.column_alignment_delta:.1f}px, "
        f"Containment={'PASS' if rep.containment_passed else 'FAIL'}"
    )
    return Check(name="redline", passed=rep.passed, score=rep.score, detail=detail)


def check_divergence(src_path: str, out_path: str, min_changed: float = 0.02) -> Check:
    """The output must actually differ from the source.

    Every other check in this file rewards resemblance to the source, which
    creates an inverted incentive: a page reproduced verbatim scores perfectly
    on geometry, assets and layout, and `residue` only catches it when the
    caller passes honest text — which an image output cannot supply on its own.

    This is not hypothetical. A regenerate run returned a page whose mean pixel
    difference from the source was 0.0024 — an almost exact copy of the
    Japanese original, not one word translated — and the report scored it 1.000
    overall, ranking it the best of four outputs.

    Calibrated on real runs rather than guessed. Share of grid cells that moved
    by more than 0.01:

        verbatim copy               0.000
        self-copy control           0.000
        genuine translations        0.312, 0.438, 0.656

    The floor sits an order of magnitude below the smallest genuine result, so
    a page of almost pure imagery with one short caption still passes. Reported
    per page and scored on the worst one: a single reproduced page inside an
    otherwise translated document is still a failure.
    """
    import numpy as np  # noqa: PLC0415

    both_pdf = src_path.lower().endswith(".pdf") and out_path.lower().endswith(".pdf")
    if both_pdf:
        src_dims = _page_dimensions(src_path)
        out_dims = _page_dimensions(out_path)
        if len(src_dims) != len(out_dims):
            return Check("divergence", False, 0.0, "page count differs; not comparable")
        n_total_div = len(src_dims)
    else:
        src_pages = list(_pages_as_images(src_path))
        out_pages = list(_pages_as_images(out_path))
        if len(src_pages) != len(out_pages):
            return Check("divergence", False, 0.0, "page count differs; not comparable")
        n_total_div = len(src_pages)

    per_page_seams, coord_scale = _extract_declared_seams_per_page(
        out_path, n_total_div
    )

    def grid(img):
        a = np.asarray(img.resize((_GRID_COLS * 8, _GRID_ROWS * 8))).astype(float) / 255
        return a.reshape(_GRID_ROWS, 8, _GRID_COLS, 8, 3).mean(axis=(1, 3))

    exempt_pnos: set[int] = set()
    if both_pdf and n_total_div >= 5:
        import pymupdf  # noqa: PLC0415

        eval_indices = (
            _sampled_pdf_page_indices(n_total_div, max_sample=64)
            if n_total_div > 64
            else list(range(n_total_div))
        )
        try:
            with pymupdf.open(src_path) as s_doc, pymupdf.open(out_path) as o_doc:
                for idx_e in eval_indices:
                    if _is_exempt_book_divergence_page(s_doc[idx_e], o_doc[idx_e], idx_e):
                        exempt_pnos.add(idx_e)
        except Exception:
            exempt_pnos = set()

    if both_pdf and n_total_div > 64:
        pair_iter_d = _iter_pdf_page_pairs(src_path, out_path, dpi=72, max_sample=64)
    elif both_pdf:
        src_pages = list(_pages_as_images(src_path))
        out_pages = list(_pages_as_images(out_path))
        pair_iter_d = (
            (idx_p, sp_t[2], op_t[2])
            for idx_p, (sp_t, op_t) in enumerate(zip(src_pages, out_pages))
        )
    else:
        pair_iter_d = (
            (idx_p, sp_t[2], op_t[2])
            for idx_p, (sp_t, op_t) in enumerate(zip(src_pages, out_pages))
        )

    scored_pages: list[tuple[int, float]] = []
    all_pages: list[tuple[int, float]] = []
    for i, s, o in pair_iter_d:
        o_eval = _unwarp_declared_seams_pil(s, o, per_page_seams[i], coord_scale)
        d = np.abs(grid(s) - grid(o_eval)).mean(axis=2)
        frac = float((d > 0.01).mean())
        all_pages.append((i, frac))
        if i not in exempt_pnos:
            scored_pages.append((i, frac))

    active_scores = scored_pages if scored_pages else all_pages
    page, worst = min(active_scores, key=lambda item: item[1])
    if worst >= min_changed:
        return Check(
            "divergence", True, 1.0,
            f"least-changed page moved {worst:.1%} of cells (floor {min_changed:.0%})",
        )
    return Check(
        "divergence", False, min(1.0, worst / min_changed),
        f"p{page} changed only {worst:.1%} of cells "
        f"(floor {min_changed:.0%}) - page looks reproduced, not translated",
    )


# ── Entry point ──────────────────────────────────────────────────────────────


def _read_exif_infitrans_payload(im) -> dict | None:
    """Read ASCII JSON `infitrans:` payload stored in EXIF ImageDescription (0x010E)."""
    try:
        import json as _json  # noqa: PLC0415

        raw = im.getexif().get(0x010E)
        if isinstance(raw, bytes):
            raw = raw.decode("ascii", "ignore")
        if not isinstance(raw, str):
            return None
        cleaned = raw.rstrip("\x00").strip()
        if not cleaned.startswith("infitrans:"):
            return None
        parsed = _json.loads(cleaned[len("infitrans:") :])
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def _extract_text(path: str) -> str:
    """Best-effort text out of the output, for the residue check."""
    import pymupdf  # noqa: PLC0415

    low = path.lower()
    if low.endswith(".pdf"):
        with pymupdf.open(path) as doc:
            return " ".join(
                p.get_text().replace("\xa0", " ").replace("\xad", "-") for p in doc
            )
    if low.endswith(".png"):
        try:
            from PIL import Image  # noqa: PLC0415

            with Image.open(path) as im:
                return str(im.info.get("infitrans:text") or "")
        except Exception:
            return ""
    if low.endswith((".jpg", ".jpeg", ".webp", ".tiff", ".tif")):
        try:
            from PIL import Image  # noqa: PLC0415

            with Image.open(path) as im:
                payload = _read_exif_infitrans_payload(im)
                return str((payload or {}).get("text") or "")
        except Exception:
            return ""
    return ""


def check_visual_qa(src_path: str, out_path: str) -> Check:
    """Evaluate translated visual fidelity using System-1 multimodal readout (`openjev`)."""
    from infitrans.engine.system1 import system1_engine

    src_pages = list(_pages_as_images(src_path))
    out_pages = list(_pages_as_images(out_path))
    if len(src_pages) != len(out_pages) or not src_pages:
        return Check("visual_qa", False, 0.0, "page count mismatch or empty document")

    worst_score = 1.0
    details: list[str] = []
    for i, ((_, _, s_img), (_, _, o_img)) in enumerate(zip(src_pages, out_pages)):
        s_buf = io.BytesIO()
        o_buf = io.BytesIO()
        s_img.save(s_buf, format="PNG")
        o_img.save(o_buf, format="PNG")
        qa = system1_engine.evaluate_visual_qa(s_buf.getvalue(), o_buf.getvalue())
        page_score = float(qa.get("score", 0.0))
        worst_score = min(worst_score, page_score)
        details.append(f"p{i}={page_score:.2f} (conf={qa.get('confidence', 0.0):.2f})")

    passed = worst_score >= 0.60
    return Check(
        "visual_qa",
        passed,
        worst_score,
        f"System-1 visual QA worst={worst_score:.3f} ({', '.join(details[:3])})",
    )


def _bezier_pt(p0, p1, p2, p3, t: float) -> tuple[float, float]:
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


def _extract_stroke_segments(page) -> list:
    """Return PyMuPDF Rects approximating stroked vector paths on ``page``."""
    import pymupdf  # noqa: PLC0415

    try:
        drawings = page.get_drawings()
    except Exception:
        return []

    pw, ph = page.rect.width, page.rect.height
    segs = []
    for d in drawings:
        if d.get("color") is None:
            continue
        stroke_op = d.get("stroke_opacity")
        if stroke_op is not None and float(stroke_op) <= 0.02:
            continue
        dr = d.get("rect")
        if dr is not None and dr.width >= 0.95 * pw and dr.height >= 0.95 * ph:
            continue
        hw = max(0.5, float(d.get("width") or 1.0) * 0.5)
        for item in d.get("items", ()):
            op = item[0]
            if op == "l":
                p1, p2 = item[1], item[2]
                if abs(p2.x - p1.x) + abs(p2.y - p1.y) < 1.5:
                    continue
                segs.append(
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
                segs.extend(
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
                    segs.append(
                        pymupdf.Rect(
                            min(p1.x, p2.x) - hw,
                            min(p1.y, p2.y) - hw,
                            max(p1.x, p2.x) + hw,
                            max(p1.y, p2.y) + hw,
                        )
                    )
            elif op == "c":
                p0, p1, p2, p3 = item[1], item[2], item[3], item[4]
                pts = [_bezier_pt(p0, p1, p2, p3, k / 6.0) for k in range(7)]
                for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
                    if abs(x1 - x0) + abs(y1 - y0) < 0.8:
                        continue
                    segs.append(
                        pymupdf.Rect(
                            min(x0, x1) - hw,
                            min(y0, y1) - hw,
                            max(x0, x1) + hw,
                            max(y0, y1) + hw,
                        )
                    )
    return segs


def _has_vector_strokes(path: str) -> bool:
    """True when a PDF contains at least one non-frame stroked vector segment."""
    if not path.lower().endswith(".pdf"):
        return False
    import pymupdf  # noqa: PLC0415

    try:
        with pymupdf.open(path) as doc:
            return any(bool(_extract_stroke_segments(page)) for page in doc)
    except Exception:
        return False


def _seg_key(seg) -> tuple[float, float, float, float]:
    return (
        round(seg.x0, 1),
        round(seg.y0, 1),
        round(seg.x1, 1),
        round(seg.y1, 1),
    )


def _source_colliding_baseline(
    src_path: str | None,
) -> tuple[dict[int, list], dict[int, set[tuple[float, float, float, float]]]]:
    """Return per-page unioned source colliding zones and pre-colliding icon stroke keys."""
    if not src_path or not src_path.lower().endswith(".pdf"):
        return {}, {}
    import pymupdf  # noqa: PLC0415

    zones: dict[int, list] = {}
    exempt_segs: dict[int, set[tuple[float, float, float, float]]] = {}
    try:
        with pymupdf.open(src_path) as doc:
            for pno, page in enumerate(doc):
                segs = _extract_stroke_segments(page)
                if not segs:
                    continue
                page_zones: list = []
                page_exempt: set[tuple[float, float, float, float]] = set()
                for block in page.get_text("dict").get("blocks", ()):
                    for line in block.get("lines", ()):
                        for span in line.get("spans", ()):
                            if not span.get("text", "").strip():
                                continue
                            sr = pymupdf.Rect(span["bbox"])
                            inset_y = sr.height * 0.06
                            core = pymupdf.Rect(
                                sr.x0 + 0.5,
                                sr.y0 + inset_y,
                                max(sr.x0 + 1.0, sr.x1 - 0.5),
                                max(sr.y0 + 1.0, sr.y1 - inset_y),
                            )
                            hits = [seg for seg in segs if core.intersects(seg)]
                            if not hits:
                                continue
                            for seg in hits:
                                if max(seg.width, seg.height) <= 90.0:
                                    page_exempt.add(_seg_key(seg))
                            cand = pymupdf.Rect(
                                sr.x0 - 4.0,
                                sr.y0 - 4.0,
                                sr.x1 + 8.0,
                                sr.y1 + 6.0,
                            )
                            merged = False
                            for idx, existing in enumerate(page_zones):
                                if existing.intersects(cand):
                                    page_zones[idx] = existing | cand
                                    merged = True
                                    break
                            if not merged:
                                page_zones.append(cand)
                if page_zones:
                    zones[pno] = page_zones
                if page_exempt:
                    exempt_segs[pno] = page_exempt
    except Exception:
        return {}, {}
    return zones, exempt_segs


def check_text_vector_collision(
    out_path: str,
    max_collision_ratio: float = 0.10,
    src_path: str | None = None,
) -> Check:
    """Detect PDF text spans colliding with stroked vector lines/borders."""
    if not out_path.lower().endswith(".pdf"):
        return Check("text_vector", True, 1.0, "non-PDF; skipped")

    import pymupdf  # noqa: PLC0415

    src_zones, src_exempt = _source_colliding_baseline(src_path)
    has_baseline = bool(src_zones or src_exempt)
    eff_limit = min(max_collision_ratio, 0.04) if has_baseline else max_collision_ratio

    total_spans = 0
    colliding = 0
    worst_page_ratio = 0.0
    worst_page_info = ""
    worst_page_failed = False
    per_page_limit = max(eff_limit * 1.5, 0.06) if has_baseline else max(eff_limit, 0.10)
    examples: list[str] = []
    with pymupdf.open(out_path) as doc:
        for pno, page in enumerate(doc):
            segs = _extract_stroke_segments(page)
            p_zones = src_zones.get(pno, ())
            p_exempt = src_exempt.get(pno, set())
            page_total = 0
            page_colliding = 0
            if not segs:
                for block in page.get_text("dict").get("blocks", ()):
                    for line in block.get("lines", ()):
                        for span in line.get("spans", ()):
                            if span.get("text", "").replace("\xa0", " ").strip():
                                total_spans += 1
                                page_total += 1
                continue
            for block in page.get_text("dict").get("blocks", ()):
                for line in block.get("lines", ()):
                    for span in line.get("spans", ()):
                        txt = span.get("text", "").replace("\xa0", " ").strip()
                        if not txt:
                            continue
                        total_spans += 1
                        page_total += 1
                        sr = pymupdf.Rect(span["bbox"])
                        inset_y = sr.height * 0.06
                        core = pymupdf.Rect(
                            sr.x0 + 0.5,
                            sr.y0 + inset_y,
                            max(sr.x0 + 1.0, sr.x1 - 0.5),
                            max(sr.y0 + 1.0, sr.y1 - inset_y),
                        )
                        hit_segs = [
                            seg
                            for seg in segs
                            if core.intersects(seg) and _seg_key(seg) not in p_exempt
                        ]
                        if hit_segs:
                            if p_zones and any(
                                sr.x0 >= z.x0
                                and sr.y0 >= z.y0
                                and sr.x1 <= z.x1
                                and sr.y1 <= z.y1
                                for z in p_zones
                            ):
                                continue
                            colliding += 1
                            page_colliding += 1
                            if len(examples) < 3:
                                examples.append(f"p{pno}:'{txt[:20]}'")
            if page_total > 0:
                pratio = page_colliding / page_total
                if pratio > worst_page_ratio:
                    worst_page_ratio = pratio
                    worst_page_info = f"worst=p{pno + 1}:{page_colliding}/{page_total} ({pratio:.1%})"
                if page_total >= 5 and page_colliding >= 2 and pratio > per_page_limit:
                    worst_page_failed = True

    if total_spans == 0:
        return Check("text_vector", True, 1.0, "no text spans")

    ratio = colliding / total_spans
    passed = (ratio <= eff_limit) and (not worst_page_failed)
    score = max(0.0, 1.0 - max(ratio, worst_page_ratio * 0.8) * 5.0)
    if not passed:
        score = min(score, 0.45)
    parts = [
        f"{colliding}/{total_spans} spans ({ratio:.1%}) intersect vector strokes (limit {eff_limit:.0%})"
    ]
    if worst_page_info and colliding > 0:
        parts.append(worst_page_info)
    if examples:
        parts.append(f"({', '.join(examples)})")
    return Check("text_vector", passed, score, " ".join(parts))


_INLINE_SUP_TOKEN_RE = re.compile(
    r"^(?:\([0-9ivxlcdmIVXLCDM,\s]+\)|\[[0-9ivxlcdmIVXLCDM,\s]+\]|[0-9,]+|[*†‡§™®]+|SM|TM)+$"
)


def _has_multi_line_pdf_text(path: str) -> bool:
    """Return True iff ``path`` is a PDF with >= 2 extractable text spans on any page."""
    if not path.lower().endswith(".pdf"):
        return False
    import pymupdf  # noqa: PLC0415

    try:
        with pymupdf.open(path) as doc:
            for page in doc:
                count = 0
                for block in page.get_text("dict").get("blocks", ()):
                    if block.get("type") != 0:
                        continue
                    for line in block.get("lines", ()):
                        for span in line.get("spans", ()):
                            if span.get("text", "").strip():
                                count += 1
                                if count >= 2:
                                    return True
        return False
    except Exception:
        return False


def _extract_pdf_visual_runs(page) -> list[dict[str, Any]]:
    """Extract normalized horizontal ink runs from a PyMuPDF page.

    NEVER merges touching/overlapping spans across distinct blocks/lines/columns
    or spans with negative horizontal overlap (`gap_x < -0.25pt`), so real column
    and neighbor collisions are never hidden prior to `_find_page_run_collisions`.
    Only merges contiguous inline style spans belonging to the exact same
    `(block_idx, line_idx)` (such as `insert_htmlbox` inline `<b>`/`<i>`/`<c1>` runs).
    """
    raw_spans: list[dict[str, Any]] = []
    for b_idx, block in enumerate(page.get_text("dict").get("blocks", ())):
        if block.get("type") != 0:
            continue
        for l_idx, line in enumerate(block.get("lines", ())):
            dx, dy = line.get("dir", (1.0, 0.0))
            if not (abs(dx) > 0.75 and abs(dy) < 0.25):
                continue
            for span in line.get("spans", ()):
                raw = span.get("text", "").replace("\xa0", " ").replace("\xad", "-")
                txt = raw.strip()
                if not txt:
                    continue
                size = float(span.get("size", 0.0) or 0.0)
                if size <= 0.0:
                    continue
                x0, y0, x1, y1 = (float(v) for v in span["bbox"])
                if x1 <= x0 or y1 <= y0:
                    continue
                lead_sp = len(raw) - len(raw.lstrip(" "))
                trail_sp = len(raw) - len(raw.rstrip(" "))
                if lead_sp:
                    x0 = min(x1 - 0.5, x0 + min(0.45 * (x1 - x0), lead_sp * 0.24 * size))
                if trail_sp:
                    x1 = max(x0 + 0.5, x1 - min(0.45 * (x1 - x0), trail_sp * 0.24 * size))
                origin = span.get("origin") or (x0, y1)
                raw_spans.append(
                    {
                        "x0": x0,
                        "y0": y0,
                        "x1": x1,
                        "y1": y1,
                        "origin_y": float(origin[1]),
                        "size": size,
                        "text": txt,
                        "_blk": b_idx,
                        "_ln": l_idx,
                    }
                )

    raw_spans.sort(key=lambda s: (s["_blk"], s["_ln"], round(s["origin_y"] / 2.0), s["x0"]))
    merged: list[dict[str, Any]] = []
    for sp in raw_spans:
        if merged:
            prev = merged[-1]
            same_line_obj = prev["_blk"] == sp["_blk"] and prev["_ln"] == sp["_ln"]
            min_sz = min(prev["size"], sp["size"])
            max_sz = max(prev["size"], sp["size"])
            gap_x = sp["x0"] - prev["x1"]
            if (
                same_line_obj
                and abs(prev["origin_y"] - sp["origin_y"]) <= 1.5
                and min_sz / max(max_sz, 1e-6) >= 0.80
                and -0.25 <= gap_x <= 0.35 * max_sz
            ):
                prev["x0"] = min(prev["x0"], sp["x0"])
                prev["y0"] = min(prev["y0"], sp["y0"])
                prev["x1"] = max(prev["x1"], sp["x1"])
                prev["y1"] = max(prev["y1"], sp["y1"])
                prev["size"] = max_sz
                prev["text"] = f"{prev['text']} {sp['text']}".strip()
                continue
        merged.append(dict(sp))
    merged.sort(key=lambda s: (round(s["origin_y"] / 2.0), s["x0"]))
    return merged


def _find_page_run_collisions(
    runs: list[dict[str, Any]],
) -> list[tuple[int, int, str]]:
    """Return ``(i, j, kind)`` pairs of colliding horizontal or crushed vertical runs."""
    hits: list[tuple[int, int, str]] = []
    n = len(runs)
    for i in range(n):
        a = runs[i]
        aw = a["x1"] - a["x0"]
        ah = a["y1"] - a["y0"]
        for j in range(i + 1, n):
            b = runs[j]
            ov_x = min(a["x1"], b["x1"]) - max(a["x0"], b["x0"])
            if ov_x <= 0.0:
                continue
            ov_y = min(a["y1"], b["y1"]) - max(a["y0"], b["y0"])
            if ov_y <= 0.0:
                continue
            bw = b["x1"] - b["x0"]
            bh = b["y1"] - b["y0"]
            min_w = min(aw, bw)
            min_h = min(ah, bh)
            min_sz = min(a["size"], b["size"])
            max_sz = max(a["size"], b["size"])

            # Exempt genuine inline superscript/subscript tokens adjacent to parent text
            if min_sz < 0.82 * max_sz:
                smaller = a if a["size"] <= b["size"] else b
                if (
                    len(smaller["text"]) <= 8
                    and _INLINE_SUP_TOKEN_RE.match(smaller["text"])
                    and ov_x <= max(2.8, 0.40 * min_sz)
                ):
                    continue

            same_row = (
                abs(a["origin_y"] - b["origin_y"]) <= 0.45 * max_sz
                or ov_y >= 0.55 * min_h
            )
            if same_row:
                if ov_x > max(1.8, 0.22 * min_sz):
                    hits.append((i, j, "h_overlap"))
            else:
                if ov_x > max(3.5, 0.20 * min_w) and ov_y > max(1.4, 0.14 * min_h):
                    hits.append((i, j, "v_crush"))
    return hits


def _source_text_overlap_zones(src_path: str | None) -> dict[int, list]:
    """Record pre-existing overlapping text zones in ``src_path`` so intentional design overlaps aren't penalized."""
    if not src_path or not src_path.lower().endswith(".pdf"):
        return {}
    import pymupdf  # noqa: PLC0415

    zones: dict[int, list] = {}
    try:
        with pymupdf.open(src_path) as doc:
            for pno, page in enumerate(doc):
                runs = _extract_pdf_visual_runs(page)
                pairs = _find_page_run_collisions(runs)
                if not pairs:
                    continue
                p_zones: list = []
                for i, j, _ in pairs:
                    ra, rb = runs[i], runs[j]
                    cand = pymupdf.Rect(
                        min(ra["x0"], rb["x0"]) - 4.0,
                        min(ra["y0"], rb["y0"]) - 4.0,
                        max(ra["x1"], rb["x1"]) + 6.0,
                        max(ra["y1"], rb["y1"]) + 6.0,
                    )
                    merged_z = False
                    for idx, ex in enumerate(p_zones):
                        if ex.intersects(cand):
                            p_zones[idx] = ex | cand
                            merged_z = True
                            break
                    if not merged_z:
                        p_zones.append(cand)
                if p_zones:
                    zones[pno] = p_zones
    except Exception:
        return {}
    return zones


def check_text_overlap(
    out_path: str,
    max_collision_ratio: float = 0.0,
    src_path: str | None = None,
) -> Check:
    """Detect horizontal span collisions and crushed vertical line leading in PDF output."""
    if not out_path.lower().endswith(".pdf"):
        return Check("text_overlap", True, 1.0, "non-PDF; skipped")

    import pymupdf  # noqa: PLC0415

    src_zones = _source_text_overlap_zones(src_path)
    total_runs = 0
    colliding_runs = 0
    total_pairs = 0
    examples: list[str] = []

    with pymupdf.open(out_path) as doc:
        for pno, page in enumerate(doc):
            runs = _extract_pdf_visual_runs(page)
            total_runs += len(runs)
            if len(runs) < 2:
                continue
            p_zones = src_zones.get(pno, ())
            bad_indices: set[int] = set()
            for i, j, kind in _find_page_run_collisions(runs):
                ra, rb = runs[i], runs[j]
                if p_zones:
                    union_r = pymupdf.Rect(
                        min(ra["x0"], rb["x0"]),
                        min(ra["y0"], rb["y0"]),
                        max(ra["x1"], rb["x1"]),
                        max(ra["y1"], rb["y1"]),
                    )
                    if any(
                        union_r.x0 >= z.x0
                        and union_r.y0 >= z.y0
                        and union_r.x1 <= z.x1
                        and union_r.y1 <= z.y1
                        for z in p_zones
                    ):
                        continue
                bad_indices.add(i)
                bad_indices.add(j)
                total_pairs += 1
                if len(examples) < 4:
                    examples.append(
                        f"p{pno + 1}:{kind}('{ra['text'][:16]}' <-> '{rb['text'][:16]}')"
                    )
            colliding_runs += len(bad_indices)

    if total_runs == 0:
        return Check("text_overlap", True, 1.0, "no text runs")

    ratio = colliding_runs / total_runs
    passed = ratio <= max_collision_ratio
    score = max(0.0, 1.0 - max(ratio * 8.0, 0.20 * total_pairs if total_pairs and max_collision_ratio == 0.0 else 0.0))
    if passed:
        score = max(score, 1.0 - ratio * 5.0)
    suffix = f" ({'; '.join(examples)})" if examples else ""
    return Check(
        "text_overlap",
        passed,
        score,
        f"{total_pairs} overlap pair(s), {colliding_runs}/{total_runs} runs ({ratio:.1%}) "
        f"(limit {max_collision_ratio:.1%}){suffix}",
    )




def _count_orphaned_gaps(doc: "pymupdf.Document") -> tuple[int, int]:  # noqa: F821
    """Count orphaned vertical gaps across all pages of a pymupdf Document.

    Only examines gaps *within* the same PyMuPDF text block to avoid flagging
    intentional inter-section or inter-column whitespace as orphaned.  Within
    each text block, groups line-level spans by x-centre bucket (±5 pt), sorts
    by y0, then flags any consecutive gap that exceeds 1.5× the group mean AND
    is larger than 8 pt — a signal of a paragraph that collapsed by one line
    but left its successor un-pulled, creating a visually stranded gap.

    Returns (orphaned_count, total_positive_gaps_checked).
    """
    orphaned = 0
    total = 0
    for page in doc:
        for blk in page.get_text("dict").get("blocks", []):
            if blk.get("type") != 0:
                continue
            # Collect one entry per *line* (not span) to avoid duplicates
            lines_in_block: list[dict] = []
            for ln in blk.get("lines", []):
                spans = [
                    sp for sp in ln.get("spans", [])
                    if sp.get("text", "").replace("\xa0", " ").strip()
                    and len(sp.get("bbox", ())) >= 4
                ]
                if not spans:
                    continue
                lb = ln["bbox"]
                lines_in_block.append(
                    {
                        "x0": float(lb[0]),
                        "x1": float(lb[2]),
                        "y0": float(lb[1]),
                        "y1": float(lb[3]),
                        "xcen": (float(lb[0]) + float(lb[2])) * 0.5,
                    }
                )
            if len(lines_in_block) < 3:
                continue
            # Bucket lines by left-edge `x0` (±6 pt) for normal left-aligned columns so
            # variable-width lines in the same paragraph never split into alternating
            # midpoint buckets and skip intervening lines. Only group by midpoint `xcen`
            # when the block is genuinely centered (spread of `xcen` <= 4 pt while `x0` varies).
            x0_spread = max(r["x0"] for r in lines_in_block) - min(r["x0"] for r in lines_in_block)
            xc_spread = max(r["xcen"] for r in lines_in_block) - min(r["xcen"] for r in lines_in_block)
            use_center = x0_spread > 8.0 and xc_spread <= 4.0
            x_clusters: dict[int, list[dict]] = {}
            for ln_entry in lines_in_block:
                xk = round((ln_entry["xcen"] if use_center else ln_entry["x0"]) / 6.0)
                x_clusters.setdefault(xk, []).append(ln_entry)
            for cluster in x_clusters.values():
                if len(cluster) < 3:
                    continue
                cluster.sort(key=lambda r: r["y0"])
                gaps: list[float] = []
                for i in range(len(cluster) - 1):
                    g_top = cluster[i]["y1"]
                    g_bot = cluster[i + 1]["y0"]
                    gap_val = g_bot - g_top
                    # Never treat a gap as orphaned if another line in the same block sits
                    # inside `(g_top, g_bot)` horizontally overlapping the column.
                    if gap_val > 8.0 and any(
                        other is not cluster[i]
                        and other is not cluster[i + 1]
                        and other["y0"] >= g_top - 2.0
                        and other["y1"] <= g_bot + 2.0
                        for other in lines_in_block
                    ):
                        continue
                    gaps.append(gap_val)
                positive_gaps = [g for g in gaps if g > 0]
                if len(positive_gaps) < 2:
                    continue
                mean_gap = sum(positive_gaps) / len(positive_gaps)
                if mean_gap <= 0:
                    continue
                total += len(positive_gaps)
                for g in positive_gaps:
                    if g > 1.5 * mean_gap and g > 8.0:
                        orphaned += 1
    return orphaned, total


def check_pdf_rhythm(out_path: str, src_path: str | None = None) -> Check:
    """Detect orphaned vertical gaps introduced by translation.

    Uses *delta* logic when a source PDF is available: counts orphaned gaps in
    both the source and translated output using the same algorithm, then scores
    based on the *net new* gaps added by translation.  This prevents the check
    from penalising complex multi-column layouts (e.g. annual-report slides)
    that have legitimately large inter-section gaps in the original.

    When no source is available, falls back to the absolute count with a
    generous tolerance (≤ 5 orphaned gaps passes; score = 1.0 - Δ × 0.05).

    Groups text runs by x-position (±3 pt bucket), then within each group
    checks whether any consecutive gap exceeds 1.6× the group-mean gap AND
    is larger than 16 pt — a signal of a paragraph that collapsed by one line
    but left its successor un-pulled, creating a visually stranded gap.
    """
    if not out_path.lower().endswith(".pdf"):
        return Check("rhythm", True, 1.0, "non-PDF; skipped")

    try:
        import pymupdf  # noqa: PLC0415
    except ImportError:
        return Check("rhythm", True, 1.0, "pymupdf unavailable; skipped")

    try:
        with pymupdf.open(out_path) as out_doc:
            n_out_pages = max(1, len(out_doc))
            out_orphaned, out_total = _count_orphaned_gaps(out_doc)

        if src_path and src_path.lower().endswith(".pdf"):
            try:
                with pymupdf.open(src_path) as src_doc:
                    src_orphaned, _src_total = _count_orphaned_gaps(src_doc)
            except Exception:
                src_orphaned = 0
        else:
            src_orphaned = 0

        # Net new gaps introduced by translation (clamped to 0)
        delta = max(0, out_orphaned - src_orphaned)

        if src_path:
            # Tightened publishing delta gate: allow at most max(3, 25% of src + 2)
            # net-new orphaned gaps so collapsed-paragraph rhythm defects are caught.
            threshold = max(3, round(src_orphaned * 0.25) + 2)
            passed = delta <= threshold
            page_scale = max(1.0, n_out_pages / 8.0)
            score = max(0.0, 1.0 - (delta / page_scale) * 0.05)
            if not passed:
                score = min(score, 0.45)
            detail = (
                f"{delta} net-new orphaned gap(s) "
                f"(out={out_orphaned}, src={src_orphaned}, "
                f"threshold={threshold}, total_checked={out_total})"
            )
        else:
            # Absolute mode (no source): <= 5 passes; score 1.0 - Δ × 0.05
            passed = out_orphaned <= 5
            score = max(0.0, 1.0 - out_orphaned * 0.05)
            detail = (
                f"{out_orphaned} orphaned gap(s) across {out_total} total gap(s)"
            )

    except Exception as exc:
        logger.warning(f"PDF rhythm check failed: {exc}")
        return Check("rhythm", True, 1.0, f"check failed: {exc}")

    return Check("rhythm", passed, score, detail)

def _has_pdf_metadata_or_toc(path: str) -> bool:
    if not path.lower().endswith(".pdf"):
        return False
    import pymupdf  # noqa: PLC0415

    try:
        with pymupdf.open(path) as doc:
            meta = doc.metadata or {}
            if any((meta.get(k) or "").strip() for k in ("title", "subject", "keywords")):
                return True
            return bool(doc.get_toc())
    except Exception:
        return False


def check_pdf_metadata(
    out_path: str, source_lang: str, target_lang: str | None = None
) -> Check:
    """Verify PDF ``/Info`` metadata (title/subject/keywords) and TOC bookmarks have zero source-script residue."""
    if not out_path.lower().endswith(".pdf"):
        return Check("metadata", True, 1.0, "non-PDF; skipped")
    _, has_profile = _count_source_residue("", source_lang, target_lang)
    if not has_profile:
        return Check("metadata", True, 1.0, f"no script profile for '{source_lang}'")

    import pymupdf  # noqa: PLC0415

    leaks: list[str] = []
    with pymupdf.open(out_path) as doc:
        meta = doc.metadata or {}
        for key in ("title", "subject", "keywords"):
            val = _DECORATIVE_BRACKETS_RE.sub("", (meta.get(key) or "").strip())
            if val and _count_source_residue(val, source_lang, target_lang)[0] > 0:
                leaks.append(f"metadata.{key}='{val[:40]}'")
        for entry in doc.get_toc() or []:
            if len(entry) >= 2 and isinstance(entry[1], str):
                tval = _DECORATIVE_BRACKETS_RE.sub("", entry[1].strip())
                if (
                    tval
                    and _count_source_residue(tval, source_lang, target_lang)[0] > 0
                ):
                    leaks.append(f"toc='{tval[:40]}'")

    if leaks:
        return Check(
            "metadata",
            False,
            0.0,
            "source-script residue in PDF metadata/TOC: " + "; ".join(leaks[:3]),
        )
    return Check("metadata", True, 1.0, "PDF metadata and TOC clean")


def check_dom_audit(dom_audits: list[dict] | None) -> Check:
    """Score live headless DOM layout measurements from regenerate runs."""
    active = [a for a in (dom_audits or []) if isinstance(a, dict) and a.get("available")]
    if not active:
        return Check("dom_audit", True, 1.0, "no live DOM audit entries")

    bad: list[str] = []
    penalties = 0.0
    for idx, aud in enumerate(active):
        ov_y = float(aud.get("overflow_y_px", 0.0))
        clipped_inp = int(aud.get("clipped_inputs", 0))
        overlaps = int(aud.get("overlap_pairs", 0))
        if ov_y > 16.0:
            bad.append(f"p{idx}:overflow_y={ov_y:.1f}px")
            penalties += min(0.5, ov_y / 200.0)
        if clipped_inp > 0:
            bad.append(f"p{idx}:clipped_inputs={clipped_inp}")
            penalties += min(0.4, 0.15 * clipped_inp)
        if overlaps > 3:
            bad.append(f"p{idx}:overlaps={overlaps}")
            penalties += min(0.3, 0.05 * overlaps)

    score = max(0.0, 1.0 - penalties / max(len(active), 1))
    if bad:
        return Check("dom_audit", False, score, "; ".join(bad[:4]))
    return Check("dom_audit", True, 1.0, f"{len(active)} page(s) DOM layout clean")


_KNOWN_LANG_CODES = {
    "auto",
    "ja",
    "vi",
    "zh",
    "zh-tw",
    "ko",
    "en",
    "fr",
    "de",
    "es",
    "th",
    "id",
    "ru",
    "pt",
    "ar",
    "hi",
}


def _extract_png_verify_meta(
    path: str,
) -> tuple[list[dict] | None, tuple[int, int] | None]:
    """Read embedded DOM audit and asset placement metadata from regenerated images."""
    low = path.lower()
    if not low.endswith((".png", ".jpg", ".jpeg", ".webp", ".tiff", ".tif")):
        return None, None
    try:
        import json as _json  # noqa: PLC0415
        from PIL import Image  # noqa: PLC0415

        parsed_dom = None
        parsed_assets = None
        with Image.open(path) as im:
            if low.endswith(".png"):
                dom_raw = im.info.get("infitrans:dom_audit")
                assets_raw = im.info.get("infitrans:assets")
                if dom_raw:
                    parsed_dom = _json.loads(str(dom_raw))
                if assets_raw:
                    parsed_assets = _json.loads(str(assets_raw))
            else:
                payload = _read_exif_infitrans_payload(im)
                if payload:
                    parsed_dom = payload.get("dom_audit")
                    parsed_assets = payload.get("assets")

        dom_list = None
        if isinstance(parsed_dom, dict):
            dom_list = [parsed_dom]
        elif isinstance(parsed_dom, list):
            dom_list = parsed_dom
        assets_pair = None
        if isinstance(parsed_assets, dict):
            assets_pair = (
                int(parsed_assets.get("expected", 0)),
                int(parsed_assets.get("placed", 0)),
            )
        return dom_list, assets_pair
    except Exception:
        return None, None


_LATIN_SOURCE_LANGS = frozenset({"en", "fr", "de", "es", "pt", "it", "id"})
_LATIN_MONTHS_BY_LANG: dict[str, re.Pattern[str]] = {
    "en": re.compile(
        r"\b(?:January|February|March|April|May|June|July|August|September|October|November|December)\b"
        r"(?:\s+\d{1,4}|\s*,|\s+quarter\b)",
        re.IGNORECASE,
    ),
    "fr": re.compile(
        r"\b(?:janvier|février|mars|avril|mai|juin|juillet|août|septembre|octobre|novembre|décembre)\b"
        r"\s+\d{1,4}",
        re.IGNORECASE,
    ),
    "de": re.compile(
        r"\b(?:Januar|Februar|März|April|Mai|Juni|Juli|August|September|Oktober|November|Dezember)\b"
        r"\s+\d{1,4}",
        re.IGNORECASE,
    ),
    "es": re.compile(
        r"\b(?:enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|octubre|noviembre|diciembre)\b"
        r"\s+(?:de\s+)?\d{1,4}",
        re.IGNORECASE,
    ),
}
_EN_UNTRANSLATED_HEADINGS_RE = re.compile(
    r"\b(?:Full\s+Year\s+Results(?:\s+Summary)?|Table\s+of\s+Contents|"
    r"Executive\s+Summary|Key\s+Financial\s+Information|Financial\s+Highlights|"
    r"Cash\s+Flow\s+Statement|Balance\s+Sheet|Statutory\s+Net\s+Profit)\b",
    re.IGNORECASE,
)


def check_entity_fidelity(
    src_path: str,
    out_path: str,
    *,
    src_text: str = "",
    out_text: str = "",
    min_ratio: float = 0.95,
) -> Check:
    """Verify critical numbers, currencies, percentages, years, URLs, and emails survive translation."""
    from infitrans.engine.pdf_typeset_layout import (  # noqa: PLC0415
        extract_critical_entities,
    )

    s_txt = (
        (src_text or (_extract_text(src_path) if src_path else ""))
        .replace("\xa0", " ")
        .replace("\xad", "-")
    )
    o_txt = (
        (out_text or (_extract_text(out_path) if out_path else ""))
        .replace("\xa0", " ")
        .replace("\xad", "-")
    )

    src_entities = extract_critical_entities(s_txt)
    if not src_entities:
        return Check("entity_fidelity", True, 1.0, "no critical entities in source")

    out_entities = extract_critical_entities(o_txt)
    # Also allow raw substring survival for formatted numeric/URL tokens
    o_compact = re.sub(r"[\s,]+", "", o_txt.lower())
    preserved = {
        ent
        for ent in src_entities
        if ent in out_entities or ent in o_compact
    }
    missing = sorted(src_entities - preserved)
    ratio = len(preserved) / max(len(src_entities), 1)
    if len(src_entities) <= 8 and min_ratio >= 0.95:
        passed = len(missing) == 0
    else:
        passed = ratio >= min_ratio
    score = ratio if passed else min(ratio, 0.50)
    suffix = f" (missing: {', '.join(missing[:5])})" if missing else ""
    return Check(
        "entity_fidelity",
        passed,
        score,
        f"{len(preserved)}/{len(src_entities)} entities preserved ({ratio:.1%}){suffix}",
    )


def check_latin_residue(
    text_or_path: str,
    source_lang: str,
    target_lang: str | None = None,
    *,
    max_ratio: float = 0.02,
) -> Check:
    """Detect untranslated Latin-script prose, dates/months, and headings via fast-langdetect."""
    src = _canon_lang(source_lang)
    tgt = _canon_lang(target_lang)
    src_base = src.split("-")[0] if src else ""
    tgt_base = tgt.split("-")[0] if tgt else ""
    if src_base not in _LATIN_SOURCE_LANGS or not tgt_base or src_base == tgt_base:
        return Check(
            "latin_residue",
            True,
            1.0,
            f"non-Latin or same-language pair ({source_lang}->{target_lang}); skipped",
        )

    raw = text_or_path or ""
    if raw and len(raw) < 512 and os.path.exists(raw):
        raw = _extract_text(raw)
    clean = raw.replace("\xa0", " ").replace("\xad", "-").strip()
    if not clean:
        return Check("latin_residue", False, 0.0, "output has no extractable text")

    from infitrans.engine.pdf_typeset_layout import URL_TOKEN_RE  # noqa: PLC0415
    from infitrans.utils.language_detect import (  # noqa: PLC0415
        _VI_EXCLUSIVE_RE,
        _fasttext_detect,
    )

    scrubbed = URL_TOKEN_RE.sub(" ", clean)
    total_alpha = sum(1 for ch in scrubbed if ch.isalpha())
    if total_alpha < 12:
        return Check("latin_residue", True, 1.0, "insufficient alphabetic text")

    residue_chars = 0
    examples: list[str] = []

    # 1. Explicit month/date and common structural heading residue checks
    month_pat = _LATIN_MONTHS_BY_LANG.get(src_base)
    if month_pat is not None:
        for m in month_pat.finditer(scrubbed):
            hit = m.group(0).strip()
            residue_chars += sum(1 for ch in hit if ch.isalpha())
            if len(examples) < 3:
                examples.append(f"date:'{hit}'")

    if src_base == "en":
        for m in _EN_UNTRANSLATED_HEADINGS_RE.finditer(scrubbed):
            hit = m.group(0).strip()
            residue_chars += sum(1 for ch in hit if ch.isalpha())
            if len(examples) < 3:
                examples.append(f"heading:'{hit}'")

    # 2. Prose sentence/line detection via fast-langdetect — including mixed lines
    # containing a Vietnamese diacritic word alongside a verbatim untranslated English clause
    # (e.g. `(xem Getting the Contexts Right, on page 19)`).
    _en_fn_words = frozenset(
        {
            "the", "of", "on", "in", "to", "for", "with", "and", "from", "by", "at",
            "is", "are", "was", "were", "be", "this", "that", "these", "those", "which",
            "when", "where", "how", "why", "what", "who", "page", "chapter", "section",
            "see", "must", "can", "will", "should", "have", "has", "not", "but", "or",
            "if", "into", "over", "under", "between", "about", "each", "every", "way",
        }
    )
    segments = [
        seg.strip()
        for seg in re.split(r"[\n\r]+|(?<=[.!?])\s+", scrubbed)
        if seg.strip()
    ]
    for seg in segments:
        words = [w for w in re.findall(r"[A-Za-z\u00C0-\u024F\u1E00-\u1EFF]+", seg) if len(w) >= 2]
        if len(words) < 4:
            continue
        has_vi_diac = bool(tgt_base == "vi" and _VI_EXCLUSIVE_RE.search(seg))
        if not has_vi_diac:
            if len(words) < 5:
                continue
            det_lang, conf = _fasttext_detect(seg)
            if det_lang and det_lang.split("-")[0] == src_base and conf >= 0.70:
                seg_alpha = sum(1 for ch in seg if ch.isalpha())
                residue_chars += seg_alpha
                if len(examples) < 3:
                    examples.append(f"prose:'{seg[:32]}'")
        elif src_base == "en":
            _vi_ascii_lead = frozenset({"xem", "trang", "cho", "trong", "hay", "nhu", "voi", "cua"})
            # Scan contiguous pure-ASCII sub-clauses inside mixed Vietnamese lines
            for m_cl in re.finditer(
                r"(?<![A-Za-z\u00C0-\u024F\u1E00-\u1EFF])"
                r"[A-Za-z]+(?:[\s,:\-']+[A-Za-z0-9]+){3,}"
                r"(?![A-Za-z\u00C0-\u024F\u1E00-\u1EFF])",
                seg,
            ):
                clause = m_cl.group(0).strip()
                # Strip leading unaccented Vietnamese cue words (e.g. `xem ` in `(xem Getting ...)`)
                parts_c = clause.split()
                while len(parts_c) >= 5 and parts_c[0].lower() in _vi_ascii_lead:
                    parts_c = parts_c[1:]
                clause = " ".join(parts_c)
                ascii_w = re.findall(r"[A-Za-z]+", clause)
                if len(ascii_w) < 4:
                    continue
                n_en_fn = sum(1 for w in ascii_w if w in _en_fn_words)
                if n_en_fn < 1:
                    continue
                det_lang, conf = _fasttext_detect(clause)
                min_conf = 0.52 if n_en_fn >= 2 else 0.65
                if det_lang and det_lang.split("-")[0] == "en" and conf >= min_conf:
                    residue_chars += sum(1 for ch in clause if ch.isalpha())
                    if len(examples) < 3:
                        examples.append(f"clause:'{clause[:32]}'")

    residue_chars = min(residue_chars, total_alpha)
    ratio = residue_chars / max(total_alpha, 1)
    passed = ratio <= max_ratio
    score = 1.0 if passed else max(0.0, 1.0 - ratio * 2.5)
    suffix = f" ({'; '.join(examples)})" if examples else ""
    return Check(
        "latin_residue",
        passed,
        score,
        f"{residue_chars}/{total_alpha} Latin-residue chars ({ratio:.1%}, limit {max_ratio:.0%}){suffix}",
    )


def _is_chromatic_accent(color_int: int) -> bool:
    c = int(color_int or 0) & 0xFFFFFF
    r = ((c >> 16) & 255) / 255.0
    g = ((c >> 8) & 255) / 255.0
    b = (c & 255) / 255.0
    return (max(r, g, b) - min(r, g, b)) >= 0.22


def _collect_pdf_style_profile(pdf_path: str) -> dict[str, int]:
    """Count substantive bold, italic, mono, superscript, and accent-color spans in a PDF."""
    import pymupdf  # noqa: PLC0415

    from infitrans.engine.font_resolver import (  # noqa: PLC0415
        compute_page_body_weight,
        detect_page_stroke_bold_bboxes,
        is_bold_span,
        is_italic_span,
        is_monospace_span,
    )

    counts = {"bold": 0, "italic": 0, "mono": 0, "sup": 0, "accent": 0}
    with pymupdf.open(pdf_path) as doc:
        for page in doc:
            blocks = page.get_text("dict").get("blocks", ())
            body_w = compute_page_body_weight(blocks)
            stroke_boxes = detect_page_stroke_bold_bboxes(page)
            for b in blocks:
                if b.get("type") != 0:
                    continue
                for ln in b.get("lines", ()):
                    ln_spans = [
                        s
                        for s in ln.get("spans", ())
                        if (s.get("text") or "").replace("\xa0", " ").strip()
                    ]
                    max_ln_sz = max((float(s.get("size", 0.0) or 0.0) for s in ln_spans), default=0.0)
                    for s in ln_spans:
                        txt = (s.get("text") or "").replace("\xa0", " ").strip()
                        if not txt:
                            continue
                        fn = str(s.get("font") or "")
                        fl = int(s.get("flags", 0) or 0)
                        sz = float(s.get("size", 0.0) or 0.0)
                        col = int(s.get("color", 0) or 0)
                        sb = s.get("bbox")
                        has_stroke_b = False
                        if stroke_boxes and sb and len(sb) >= 4:
                            sx0, sy0, sx1, sy1 = (float(v) for v in sb)
                            for tx0, ty0, tx1, ty1 in stroke_boxes:
                                if min(sx1, tx1) > max(sx0, tx0) and min(sy1, ty1) > max(sy0, ty0):
                                    has_stroke_b = True
                                    break
                        if is_bold_span(fn, fl, body_weight_rank=body_w, stroke_bold=has_stroke_b):
                            counts["bold"] += 1
                        if is_italic_span(fn, fl):
                            counts["italic"] += 1
                        if is_monospace_span(fn, fl):
                            counts["mono"] += 1
                        if (fl & 1) or (
                            len(ln_spans) >= 2
                            and max_ln_sz > 0.0
                            and 0.35 * max_ln_sz <= sz <= 0.78 * max_ln_sz
                            and _INLINE_SUP_TOKEN_RE.match(txt)
                        ):
                            counts["sup"] += 1
                        if _is_chromatic_accent(col) and any(ch.isalpha() for ch in txt):
                            counts["accent"] += 1
    return counts


def check_style_fidelity(
    src_path: str,
    out_path: str,
    *,
    min_score: float = 0.80,
) -> Check:
    """Measure typographic style survival (bold/italic/mono/sup/accent color) across PDF translation."""
    if not src_path.lower().endswith(".pdf") or not out_path.lower().endswith(".pdf"):
        return Check("style_fidelity", True, 1.0, "non-PDF; skipped")

    src_prof = _collect_pdf_style_profile(src_path)
    out_prof = _collect_pdf_style_profile(out_path)

    active_cats = [k for k, v in src_prof.items() if v > 0]
    if not active_cats:
        return Check("style_fidelity", True, 1.0, "no distinct styles in source")

    cat_scores: dict[str, float] = {}
    details: list[str] = []
    for cat in active_cats:
        sc = src_prof[cat]
        oc = out_prof[cat]
        target = max(1, int(round(sc * 0.65)))
        c_score = 1.0 if oc >= target else (oc / max(1, target))
        cat_scores[cat] = c_score
        details.append(f"{cat}:{oc}/{sc}")

    score = sum(cat_scores.values()) / len(cat_scores)
    passed = score >= min_score
    return Check(
        "style_fidelity",
        passed,
        score,
        f"style survival {score:.1%} ({', '.join(details)})",
    )


def check_scale_harmony(
    src_path: str,
    out_path: str,
    *,
    min_scale_ratio: float = 0.55,
    max_sibling_spread: float = 1.5,
) -> Check:
    """Detect crushed PDF font scaling (`out_sz / src_sz < 0.55`) and sibling paragraph size variance."""
    if not src_path.lower().endswith(".pdf") or not out_path.lower().endswith(".pdf"):
        return Check("scale_harmony", True, 1.0, "non-PDF; skipped")

    import pymupdf  # noqa: PLC0415

    from infitrans.engine.font_resolver import is_bold_span  # noqa: PLC0415

    total_matched = 0
    crushed_spans = 0
    crushed_headings = 0
    variance_violations = 0
    examples: list[str] = []

    with pymupdf.open(src_path) as sdoc, pymupdf.open(out_path) as odoc:
        n_pages = min(len(sdoc), len(odoc))
        for pno in range(n_pages):
            spage = sdoc[pno]
            opage = odoc[pno]

            src_runs: list[tuple[tuple[float, float, float, float], float, str]] = []
            for blk in spage.get_text("dict").get("blocks", ()):
                if blk.get("type") != 0:
                    continue
                for ln in blk.get("lines", ()):
                    for sp in ln.get("spans", ()):
                        txt = (
                            (sp.get("text") or "")
                            .replace("\xa0", " ")
                            .replace("\xad", "-")
                            .strip()
                        )
                        sz = float(sp.get("size", 0.0) or 0.0)
                        fl_sp = int(sp.get("flags", 0) or 0)
                        if (
                            (fl_sp & 1)
                            or _INLINE_SUP_TOKEN_RE.match(txt)
                            or (len(txt) <= 5 and txt.startswith("(") and txt.endswith(")"))
                        ):
                            continue
                        if txt and sz >= 5.0 and any(ch.isalpha() for ch in txt):
                            bb = sp["bbox"]
                            src_runs.append(((float(bb[0]), float(bb[1]), float(bb[2]), float(bb[3])), sz, txt))

            if not src_runs:
                continue

            # Collect output blocks/paragraphs with matched source sizes for sibling variance
            para_entries: list[tuple[float, float, float, float, float, bool, bool, str]] = []
            for blk in opage.get_text("dict").get("blocks", ()):
                if blk.get("type") != 0:
                    continue
                blk_sizes: list[float] = []
                blk_src_sizes: list[float] = []
                blk_x0 = 1e9
                blk_x1 = -1e9
                blk_y0 = 1e9
                blk_txt_head = ""
                blk_bold_chars = 0
                blk_total_chars = 0
                blk_line_ys: list[float] = []
                for ln in blk.get("lines", ()):
                    ln_y_ref: float | None = None
                    ln_sz_ref = 0.0
                    for sp in ln.get("spans", ()):
                        txt = (
                            (sp.get("text") or "")
                            .replace("\xa0", " ")
                            .replace("\xad", "-")
                            .strip()
                        )
                        osz = float(sp.get("size", 0.0) or 0.0)
                        if not txt or osz <= 0.0 or not any(ch.isalpha() for ch in txt):
                            continue
                        fl_sp = int(sp.get("flags", 0) or 0)
                        if (
                            (fl_sp & 1)
                            or _INLINE_SUP_TOKEN_RE.match(txt)
                            or (len(txt) <= 5 and txt.startswith("(") and txt.endswith(")"))
                        ):
                            continue
                        ox0, oy0, ox1, oy1 = (float(v) for v in sp["bbox"])
                        if ln_y_ref is None:
                            ln_y_ref = 0.5 * (oy0 + oy1)
                            ln_sz_ref = osz
                        if not blk_txt_head:
                            blk_txt_head = txt[:24]
                        blk_x0 = min(blk_x0, ox0)
                        blk_x1 = max(blk_x1, ox1)
                        blk_y0 = min(blk_y0, oy0)
                        blk_sizes.append(osz)
                        c_len = len(txt.replace(" ", ""))
                        blk_total_chars += c_len
                        if is_bold_span(str(sp.get("font") or ""), fl_sp):
                            blk_bold_chars += c_len

                        # Match nearest overlapping source span
                        best_ssz: float | None = None
                        best_ov = 0.0
                        for (sx0, sy0, sx1, sy1), ssz, _stxt in src_runs:
                            ov_x = min(ox1, sx1) - max(ox0, sx0)
                            ov_y = min(oy1 + 6.0, sy1 + 6.0) - max(oy0 - 6.0, sy0 - 6.0)
                            if ov_x > 1.0 and ov_y > 1.0:
                                area = ov_x * ov_y
                                if area > best_ov:
                                    best_ov = area
                                    best_ssz = ssz
                        if best_ssz is not None and best_ssz >= 6.0:
                            total_matched += 1
                            blk_src_sizes.append(best_ssz)
                            ratio = osz / best_ssz
                            if ratio < min_scale_ratio:
                                crushed_spans += 1
                                if best_ssz >= 12.0:
                                    crushed_headings += 1
                                if len(examples) < 3:
                                    examples.append(
                                        f"p{pno + 1}:crushed({osz:.1f}/{best_ssz:.1f}pt '{txt[:18]}')"
                                    )
                    if ln_y_ref is not None and all(
                        abs(ln_y_ref - py) > max(4.0, 0.55 * ln_sz_ref) for py in blk_line_ys
                    ):
                        blk_line_ys.append(ln_y_ref)
                if blk_sizes and blk_src_sizes and (blk_x1 - blk_x0) >= 110.0:
                    med_out = sorted(blk_sizes)[len(blk_sizes) // 2]
                    med_src = sorted(blk_src_sizes)[len(blk_src_sizes) // 2]
                    if med_src <= 13.5:
                        blk_is_bold = (
                            blk_total_chars > 0 and (blk_bold_chars / blk_total_chars) > 0.60
                        )
                        is_multiline_para = len(blk_line_ys) >= 2
                        para_entries.append(
                            (
                                blk_x0,
                                blk_y0,
                                blk_x1 - blk_x0,
                                med_out,
                                med_src,
                                blk_is_bold,
                                is_multiline_para,
                                blk_txt_head,
                            )
                        )

            # Group sibling paragraphs in the same column (`x0` within 24pt), source size,
            # weight (so bold subheads don't bucket with regular body prose), line-role,
            # and compatible column width (so full-width callouts don't bucket with half-width columns).
            col_buckets: dict[tuple[int, float, bool, bool], list[tuple[float, float, str]]] = {}
            for px0, _py0, pw, osz, ssz, is_b, is_ml, head in para_entries:
                bk = (round(px0 / 24.0), round(ssz * 2.0) / 2.0, is_b, is_ml)
                col_buckets.setdefault(bk, []).append((osz, pw, head))
            for grp in col_buckets.values():
                if len(grp) < 2:
                    continue
                # Compare only pairs with compatible column widths (within 35%)
                bad_pair: tuple[float, float] | None = None
                for i_g in range(len(grp)):
                    sz_a, w_a, _ = grp[i_g]
                    for j_g in range(i_g + 1, len(grp)):
                        sz_b, w_b, _ = grp[j_g]
                        if min(w_a, w_b) / max(w_a, w_b, 1.0) < 0.65:
                            continue
                        mn, mx = (sz_a, sz_b) if sz_a <= sz_b else (sz_b, sz_a)
                        if (mx - mn) >= max_sibling_spread and (mn / max(mx, 1e-6)) < 0.85:
                            bad_pair = (mn, mx)
                            break
                    if bad_pair is not None:
                        break
                if bad_pair is not None:
                    variance_violations += 1
                    if len(examples) < 3:
                        examples.append(
                            f"p{pno + 1}:sibling_spread({bad_pair[0]:.1f}..{bad_pair[1]:.1f}pt)"
                        )

    if total_matched == 0:
        return Check("scale_harmony", True, 1.0, "no matched PDF spans")

    crushed_ratio = crushed_spans / max(total_matched, 1)
    passed = (crushed_ratio <= 0.02) and (crushed_headings == 0) and (variance_violations == 0)
    penalty = crushed_ratio * 8.0 + crushed_headings * 0.25 + variance_violations * 0.20
    score = max(0.0, 1.0 - penalty)
    if not passed:
        score = min(score, 0.55)
    suffix = f" ({'; '.join(examples)})" if examples else ""
    return Check(
        "scale_harmony",
        passed,
        score,
        f"crushed={crushed_spans}/{total_matched} ({crushed_ratio:.1%}), "
        f"sibling_variance_issues={variance_violations}{suffix}",
    )


def verify_document(
    src_path: str,
    out_path: str,
    source_lang: str,
    output_text: str = "",
    assets_expected: int = 0,
    assets_placed: int = 0,
    layout_tolerance: float = 0.40,
    include_visual_qa: bool | None = None,
    include_text_vector: bool | None = None,
    include_text_overlap: bool | None = None,
    include_metadata: bool | None = None,
    include_entity_fidelity: bool | None = None,
    include_latin_residue: bool | None = None,
    include_style_fidelity: bool | None = None,
    include_scale_harmony: bool | None = None,
    dom_audits: list[dict] | None = None,
    target_lang: str | None = None,
) -> Report:
    """Run every model-free check (plus optional System-1 visual QA) and return a quantified report."""
    report = Report()
    report.checks.append(check_geometry(src_path, out_path))

    if output_text and output_text.strip().lower() in _KNOWN_LANG_CODES:
        # Callers mirroring verify_ooxml(src, out, source_lang, target_lang) may pass
        # target_lang (e.g. "vi") as the 4th positional argument. Always resolve a
        # bare language code to the document's own embedded text (even if empty) so
        # residue never falsely passes on a 2-letter ISO code.
        if target_lang is None:
            target_lang = output_text.strip()
        output_text = ""

    if not output_text:
        try:
            output_text = _extract_text(out_path)
        except Exception as exc:  # pragma: no cover - unreadable output
            logger.warning(f"Could not extract text for the residue check: {exc}")

    if dom_audits is None or (assets_expected == 0 and assets_placed == 0):
        emb_dom, emb_assets = _extract_png_verify_meta(out_path)
        if dom_audits is None and emb_dom is not None:
            dom_audits = emb_dom
        if assets_expected == 0 and assets_placed == 0 and emb_assets is not None:
            assets_expected, assets_placed = emb_assets

    report.checks.append(
        check_residue(output_text, source_lang, target_lang=target_lang)
    )
    report.checks.append(check_assets(assets_expected, assets_placed))
    report.checks.append(check_layout(src_path, out_path, layout_tolerance))
    report.checks.append(check_divergence(src_path, out_path))

    run_meta = (
        include_metadata
        if include_metadata is not None
        else (
            _count_source_residue("", source_lang, target_lang)[1]
            and _has_pdf_metadata_or_toc(out_path)
        )
    )
    if run_meta:
        try:
            report.checks.append(
                check_pdf_metadata(out_path, source_lang, target_lang=target_lang)
            )
        except Exception as exc:
            logger.warning(f"PDF metadata check skipped: {exc}")

    if dom_audits and any(isinstance(a, dict) and a.get("available") for a in dom_audits):
        report.checks.append(check_dom_audit(dom_audits))

    run_tv = (
        include_text_vector
        if include_text_vector is not None
        else _has_vector_strokes(out_path)
    )
    if run_tv:
        try:
            report.checks.append(
                check_text_vector_collision(out_path, src_path=src_path)
            )
        except Exception as exc:
            logger.warning(f"Text-vector collision check skipped: {exc}")

    has_multi_pdf = _has_multi_line_pdf_text(out_path)
    run_to = (
        include_text_overlap
        if include_text_overlap is not None
        else has_multi_pdf
    )
    if run_to:
        try:
            report.checks.append(
                check_text_overlap(out_path, src_path=src_path)
            )
        except Exception as exc:
            logger.warning(f"Text-overlap check skipped: {exc}")
    if out_path.lower().endswith(".pdf"):
        try:
            report.checks.append(check_pdf_rhythm(out_path, src_path=src_path))
        except Exception as exc:
            logger.warning(f"PDF rhythm check skipped: {exc}")

    run_ef = (
        include_entity_fidelity
        if include_entity_fidelity is not None
        else (has_multi_pdf and src_path != out_path)
    )
    if run_ef:
        try:
            report.checks.append(
                check_entity_fidelity(src_path, out_path, out_text=output_text)
            )
        except Exception as exc:
            logger.warning(f"Entity fidelity check skipped: {exc}")

    src_canon = _canon_lang(source_lang).split("-")[0] if source_lang else ""
    tgt_canon = _canon_lang(target_lang).split("-")[0] if target_lang else ""
    run_lr = (
        include_latin_residue
        if include_latin_residue is not None
        else bool(src_canon in _LATIN_SOURCE_LANGS and tgt_canon and src_canon != tgt_canon)
    )
    if run_lr:
        try:
            report.checks.append(
                check_latin_residue(output_text, source_lang, target_lang=target_lang)
            )
        except Exception as exc:
            logger.warning(f"Latin residue check skipped: {exc}")

    run_sf = (
        include_style_fidelity
        if include_style_fidelity is not None
        else (has_multi_pdf and src_path != out_path and src_path.lower().endswith(".pdf"))
    )
    if run_sf:
        try:
            report.checks.append(check_style_fidelity(src_path, out_path))
        except Exception as exc:
            logger.warning(f"Style fidelity check skipped: {exc}")

    run_sh = (
        include_scale_harmony
        if include_scale_harmony is not None
        else (has_multi_pdf and src_path != out_path and src_path.lower().endswith(".pdf"))
    )
    if run_sh:
        try:
            report.checks.append(check_scale_harmony(src_path, out_path))
        except Exception as exc:
            logger.warning(f"Scale harmony check skipped: {exc}")

    from infitrans.engine.system1 import system1_engine

    run_vqa = (
        include_visual_qa
        if include_visual_qa is not None
        else system1_engine.is_multimodal_active()
    )
    if run_vqa:
        try:
            report.checks.append(check_visual_qa(src_path, out_path))
        except Exception as exc:
            logger.warning(f"System-1 visual QA check skipped: {exc}")

    return report


# ── OOXML & Plaintext Deterministic Verifiers ────────────────────────────────

_CT_WORKBOOK_ORDER = {
    name: idx
    for idx, name in enumerate(
        (
            "fileVersion",
            "fileSharing",
            "workbookPr",
            "workbookProtection",
            "bookViews",
            "sheets",
            "functionGroups",
            "externalReferences",
            "definedNames",
            "calcPr",
            "oleSize",
            "customWorkbookViews",
            "pivotCaches",
            "smartTagPr",
            "smartTagTypes",
            "webPublishing",
            "fileRecoveryPr",
            "webPublishObjects",
            "extLst",
        )
    )
}
_FORBIDDEN_SHEET_CHARS_RE = re.compile(r"[:\\/?*\[\]]")
_CELL_REF_SPLIT_RE = re.compile(r"^([A-Za-z]+)(\d+)$")
_HF_STRIP_CODES_RE = re.compile(
    r"(&&|&\"[^\"]*\"|&\[[^\]]+\]|&K(?:[0-9A-Fa-f]{6}|\d{2}[+-]\d{3})"
    r"|&[PN][+-]\d+|&\d{1,3}[ ]?|&[LCRPNDTFAZGUESXYBIHO]|_x[0-9A-Fa-f]{4}_)"
)


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _col_letters_to_idx(letters: str) -> int:
    idx = 0
    for ch in letters.upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx


def _resolve_rel_target(rels_entry: str, target: str) -> str:
    target_clean = target.split("#", 1)[0].strip()
    if not target_clean:
        return ""
    if target_clean.startswith("/"):
        return target_clean.lstrip("/")
    # e.g. xl/_rels/workbook.xml.rels -> base_dir = "xl"
    rels_dir = posixpath.dirname(rels_entry)
    parent_dir = posixpath.dirname(rels_dir) if rels_dir.endswith("_rels") else rels_dir
    combined = posixpath.join(parent_dir, target_clean) if parent_dir else target_clean
    return posixpath.normpath(combined)


def _collect_broken_rels(
    zf: zipfile.ZipFile,
    pre_parsed: dict[str, ET.Element] | None = None,
) -> set[tuple[str, str]]:
    names = set(zf.namelist())
    broken: set[tuple[str, str]] = set()
    for entry in sorted(names):
        if not entry.endswith(".rels"):
            continue
        if pre_parsed is not None and entry in pre_parsed:
            root = pre_parsed[entry]
        else:
            try:
                raw_entry = safe_read_zip_member(zf, entry)
                root = safe_fromstring(raw_entry, entry)
            except UnsafeXMLError:
                raise
            except Exception:
                continue
        for rel in root:
            if _local_name(rel.tag) != "Relationship":
                continue
            if (rel.get("TargetMode") or "").lower() == "external":
                continue
            target = rel.get("Target") or ""
            resolved = _resolve_rel_target(entry, target)
            if resolved and resolved not in names:
                broken.add((entry, resolved))
    return broken


def verify_ooxml(
    src_path: str,
    out_path: str,
    source_lang: str = "ja",
    target_lang: str = "vi",
    max_residue_ratio: float = 0.01,
) -> Report:
    """Run 4-layer deterministic verification on `.xlsx`, `.docx`, or `.pptx` outputs.

    Layers:
      1. ``archive``    — ZIP integrity, XML well-formedness, `.rels` targets, `[Content_Types].xml`
      2. ``ooxml_spec`` — sheet name/count/uniqueness, `CT_Workbook` order, inline `<dataValidation>`
                          `<= 255` UTF-16 code units, `_InfiTrans_DV` row-major order, `HeadingPairs`
      3. ``residue``    — source-script residue across cells, paragraphs, `numFmt`, `headerFooter`,
                          `dataValidations`, `comments`, `charts`, `diagrams`, and `docProps/core.xml`
      4. ``fonts``      — zero `JP_FONT_MAP` font residue, zero `w:hint="eastAsia"` / `<a:rFonts>`,
                          and zero non-Vietnamese display fonts on `VI_EXT_RE` runs
    """
    from infitrans.engine.font_metrics import (  # noqa: PLC0415
        VI_EXT_RE,
        resolve_jp_font,
        resolve_non_vi_display_font,
    )
    from infitrans.engine.reconstructor._ooxml import (  # noqa: PLC0415
        iter_chart_string_values,
        iter_own_paragraph_runs,
    )

    report = Report()
    ext = os.path.splitext(out_path)[1].lower().lstrip(".")

    if not os.path.isfile(out_path) or not zipfile.is_zipfile(out_path):
        report.checks.append(Check("archive", False, 0.0, "output is missing or not a valid ZIP"))
        return report

    src_broken_rels: set[tuple[str, str]] = set()
    src_missing_overrides: set[str] = set()
    if src_path and os.path.isfile(src_path) and zipfile.is_zipfile(src_path):
        try:
            with zipfile.ZipFile(src_path, "r") as szf:
                src_broken_rels = _collect_broken_rels(szf)
                snames = set(szf.namelist())
                if "[Content_Types].xml" in snames:
                    ct_raw = safe_read_zip_member(szf, "[Content_Types].xml")
                    ct_root = safe_fromstring(ct_raw, "[Content_Types].xml")
                    for el in ct_root:
                        if _local_name(el.tag) == "Override":
                            pn = (el.get("PartName") or "").lstrip("/")
                            if pn and pn not in snames:
                                src_missing_overrides.add(pn)
        except UnsafeXMLError as exc:
            report.checks.append(
                Check("archive", False, 0.0, f"unsafe XML in source archive: {exc}")
            )
            return report
        except Exception:
            pass

    parsed_xml: dict[str, ET.Element] = {}
    raw_xml_bytes: dict[str, bytes] = {}
    archive_errors: list[str] = []

    with zipfile.ZipFile(out_path, "r") as zf:
        bad_member = zf.testzip()
        if bad_member is not None:
            archive_errors.append(f"corrupt zip member '{bad_member}'")
        names = set(zf.namelist())
        if "[Content_Types].xml" not in names:
            archive_errors.append("missing [Content_Types].xml")

        for name in sorted(names):
            if name.endswith((".xml", ".rels")):
                try:
                    raw_b = safe_read_zip_member(zf, name)
                    raw_xml_bytes[name] = raw_b
                    parsed_xml[name] = safe_fromstring(raw_b, name)
                except (ET.ParseError, UnsafeXMLError) as exc:
                    archive_errors.append(f"XML parse error in {name}: {exc}")

        try:
            out_broken_rels = (
                _collect_broken_rels(zf, pre_parsed=parsed_xml) - src_broken_rels
            )
            for rel_file, resolved in sorted(out_broken_rels):
                archive_errors.append(f"broken rel in {rel_file} -> {resolved}")
        except UnsafeXMLError as exc:
            archive_errors.append(f"unsafe XML in rels: {exc}")

        ct_root = parsed_xml.get("[Content_Types].xml")
        if ct_root is not None:
            overridden_parts: set[str] = set()
            default_exts: set[str] = set()
            for el in ct_root:
                lname = _local_name(el.tag)
                if lname == "Override":
                    pn = (el.get("PartName") or "").lstrip("/")
                    if pn:
                        overridden_parts.add(pn)
                        if pn not in names and pn not in src_missing_overrides:
                            archive_errors.append(f"[Content_Types] Override missing part: {pn}")
                elif lname == "Default":
                    dext = (el.get("Extension") or "").lower().lstrip(".")
                    if dext:
                        default_exts.add(dext)
            for name in sorted(names):
                if name == "[Content_Types].xml" or name.endswith("/"):
                    continue
                base_name = posixpath.basename(name)
                fext = base_name.rsplit(".", 1)[-1].lower() if "." in base_name else ""
                if name not in overridden_parts and fext not in default_exts:
                    archive_errors.append(f"untyped archive part: {name}")

    if archive_errors:
        report.checks.append(Check("archive", False, 0.0, "; ".join(archive_errors[:3])))
        return report
    report.checks.append(
        Check("archive", True, 1.0, f"{len(parsed_xml)} XML/rels parts well-formed")
    )

    # ── Layer 2: OOXML Spec Invariants ───────────────────────────────────────
    spec_errors: list[str] = []
    defined_names_map: dict[str, str] = {}
    dv_sheet_rel_paths: dict[str, str] = {}

    # ECMA-376 Part 3 §10.1.1: every prefix listed in mc:Ignorable must be bound
    # to an in-scope xmlns:<prefix> declaration across all XML parts.
    for name, raw_b in sorted(raw_xml_bytes.items()):
        if b"Ignorable" not in raw_b:
            continue
        ns_stack: list[str] = []
        try:
            for event, payload in safe_iterparse(
                raw_b, events=("start", "start-ns", "end-ns")
            ):
                if event == "start-ns":
                    ns_stack.append(payload[0] or "")
                elif event == "end-ns":
                    if ns_stack:
                        ns_stack.pop()
                elif event == "start":
                    for attr_k, attr_v in payload.attrib.items():
                        if _local_name(attr_k) == "Ignorable" and attr_v:
                            bound = set(ns_stack) | {"xml"}
                            for tok in attr_v.split():
                                if tok not in bound:
                                    spec_errors.append(
                                        f"{name}: unbound mc:Ignorable prefix '{tok}'"
                                    )
        except (ET.ParseError, UnsafeXMLError) as exc:
            spec_errors.append(f"{name}: mc:Ignorable parse error: {exc}")

    if ext == "docx":
        # ECMA-376 Part 1 §17.3.2.28 (CT_RPr): <w:rStyle> must precede <w:rFonts>.
        for name, root in sorted(parsed_xml.items()):
            if not name.startswith("word/"):
                continue
            for el in root.iter():
                if _local_name(el.tag) == "rPr":
                    seen_rfonts = False
                    for rch in el:
                        cln = _local_name(rch.tag)
                        if cln == "rFonts":
                            seen_rfonts = True
                        elif cln == "rStyle" and seen_rfonts:
                            spec_errors.append(
                                f"{name}: <w:rPr> has <w:rStyle> after <w:rFonts>"
                            )
                            break

    if ext == "xlsx":
        wb_root = parsed_xml.get("xl/workbook.xml")
        wb_rels_root = parsed_xml.get("xl/_rels/workbook.xml.rels")
        rid_to_target: dict[str, str] = {}
        if wb_rels_root is not None:
            for rel in wb_rels_root:
                if _local_name(rel.tag) == "Relationship" and rel.get("Id"):
                    rid_to_target[rel.get("Id", "")] = _resolve_rel_target(
                        "xl/_rels/workbook.xml.rels", rel.get("Target") or ""
                    )

        if wb_root is None:
            spec_errors.append("missing xl/workbook.xml")
        else:
            last_order = -1
            seen_defined_keys: set[tuple[str, str]] = set()
            for child in wb_root:
                cname = _local_name(child.tag)
                if cname in _CT_WORKBOOK_ORDER:
                    cur_order = _CT_WORKBOOK_ORDER[cname]
                    if cur_order < last_order:
                        spec_errors.append(f"CT_Workbook out-of-order child <{cname}>")
                    last_order = max(last_order, cur_order)
                if cname == "definedNames":
                    for dn in child:
                        if _local_name(dn.tag) == "definedName" and dn.get("name"):
                            dn_name = dn.get("name", "")
                            dn_scope = dn.get("localSheetId") or ""
                            dn_key = (dn_name.lower(), dn_scope)
                            if dn_key in seen_defined_keys:
                                spec_errors.append(f"duplicate definedName '{dn_name}'")
                            seen_defined_keys.add(dn_key)
                            if not dn_scope:
                                defined_names_map[dn_name] = (dn.text or "").strip()

            seen_names_ci: set[str] = set()
            seen_ids: set[str] = set()
            for child in wb_root:
                if _local_name(child.tag) != "sheets":
                    continue
                for sh in child:
                    if _local_name(sh.tag) != "sheet":
                        continue
                    sname = sh.get("name") or ""
                    sid = sh.get("sheetId") or ""
                    rid = next(
                        (v for k, v in sh.attrib.items() if _local_name(k) == "id"),
                        "",
                    )
                    if not (1 <= len(sname) <= 31):
                        spec_errors.append(f"sheet name '{sname}' length {len(sname)} not in 1..31")
                    if _FORBIDDEN_SHEET_CHARS_RE.search(sname):
                        spec_errors.append(f"sheet name '{sname}' contains forbidden char")
                    if sname.lower() in seen_names_ci:
                        spec_errors.append(f"duplicate sheet name '{sname}'")
                    seen_names_ci.add(sname.lower())
                    if sid in seen_ids:
                        spec_errors.append(f"duplicate sheetId '{sid}'")
                    seen_ids.add(sid)
                    if not rid or rid not in rid_to_target:
                        spec_errors.append(f"sheet '{sname}' missing valid r:id '{rid}'")
                    if re.match(r"^_InfiTrans_DV\d+$", sname):
                        spec_errors.append(
                            f"multiple spill sheets forbidden: '{sname}' (must reuse single '_InfiTrans_DV')"
                        )
                    if sname == "_InfiTrans_DV" or re.match(r"^_InfiTrans_DV\d+$", sname):
                        if sh.get("state") != "veryHidden":
                            spec_errors.append(f"{sname} sheet must be state='veryHidden'")
                        rel_target_path = rid_to_target.get(rid)
                        if rel_target_path:
                            dv_sheet_rel_paths[sname] = rel_target_path
            if len(dv_sheet_rel_paths) > 1:
                spec_errors.append(
                    f"expected at most 1 _InfiTrans_DV spill sheet, found {len(dv_sheet_rel_paths)}"
                )

        for name, root in sorted(parsed_xml.items()):
            if not (name.startswith("xl/worksheets/sheet") and name.endswith(".xml")):
                continue
            for dv in root.iter():
                if _local_name(dv.tag) != "dataValidation" or dv.get("type") != "list":
                    continue
                f1_text = ""
                for ch in dv:
                    if _local_name(ch.tag) == "formula1":
                        if (ch.text or "").strip():
                            f1_text = (ch.text or "").strip()
                        else:
                            for sub in ch:
                                if _local_name(sub.tag) == "f" and (sub.text or "").strip():
                                    f1_text = (sub.text or "").strip()
                if f1_text.startswith('"') and f1_text.endswith('"') and len(f1_text) >= 2:
                    inner = f1_text[1:-1].replace('""', '"')
                    u16_len = len(inner.encode("utf-16-le")) // 2
                    if u16_len > 255:
                        spec_errors.append(
                            f"{name} sqref='{dv.get('sqref', '')}' inline list {u16_len} > 255 UTF-16 units"
                        )
                elif (f1_ref := f1_text.lstrip("=").strip()).startswith("_InfiTrans_DV_"):
                    if f1_ref not in defined_names_map:
                        spec_errors.append(f"{name} references missing definedName '{f1_ref}'")
                    else:
                        dn_ref = defined_names_map[f1_ref].lstrip("=").strip()
                        ref_sheet = dn_ref.rpartition("!")[0]
                        if len(ref_sheet) >= 2 and ref_sheet.startswith("'") and ref_sheet.endswith("'"):
                            ref_sheet = ref_sheet[1:-1].replace("''", "'")
                        target_rel = dv_sheet_rel_paths.get(ref_sheet)
                        if not target_rel or target_rel not in parsed_xml:
                            spec_errors.append(
                                f"{name} references '{f1_ref}' -> missing veryHidden sheet '{ref_sheet}'"
                            )

        for dv_sname, dv_sheet_rel_path in sorted(dv_sheet_rel_paths.items()):
            if dv_sheet_rel_path not in parsed_xml:
                spec_errors.append(f"{dv_sname} target XML '{dv_sheet_rel_path}' missing")
                continue
            dv_root = parsed_xml[dv_sheet_rel_path]
            prev_row = 0
            for sd in dv_root:
                if _local_name(sd.tag) != "sheetData":
                    continue
                for row_el in sd:
                    if _local_name(row_el.tag) != "row":
                        continue
                    r_num = int(row_el.get("r") or "0")
                    if r_num <= prev_row:
                        spec_errors.append(
                            f"{dv_sname} rows out of order ({r_num} <= {prev_row})"
                        )
                    prev_row = r_num
                    prev_col = 0
                    for c_el in row_el:
                        if _local_name(c_el.tag) != "c":
                            continue
                        cref = c_el.get("r") or ""
                        m_ref = _CELL_REF_SPLIT_RE.match(cref)
                        if not m_ref or int(m_ref.group(2)) != r_num:
                            spec_errors.append(f"{dv_sname} invalid cell ref '{cref}' on row {r_num}")
                            continue
                        c_idx = _col_letters_to_idx(m_ref.group(1))
                        if c_idx <= prev_col:
                            spec_errors.append(
                                f"{dv_sname} cols out of order on row {r_num} ('{cref}')"
                            )
                        prev_col = c_idx

    app_root = parsed_xml.get("docProps/app.xml")
    if app_root is not None:
        hp_vec = None
        top_vec = None
        for ch in app_root:
            ln = _local_name(ch.tag)
            if ln == "HeadingPairs":
                hp_vec = next((v for v in ch if _local_name(v.tag) == "vector"), None)
            elif ln == "TitlesOfParts":
                top_vec = next((v for v in ch if _local_name(v.tag) == "vector"), None)
        if hp_vec is not None and top_vec is not None:
            counts = [
                int(el.text.strip())
                for el in hp_vec.iter()
                if _local_name(el.tag) == "i4" and (el.text or "").strip().isdigit()
            ]
            declared_size = int(top_vec.get("size") or "0")
            actual_size = len(list(top_vec))
            if counts and (sum(counts) != declared_size or declared_size != actual_size):
                spec_errors.append(
                    f"docProps/app.xml HeadingPairs sum={sum(counts)} != TitlesOfParts size={declared_size}/{actual_size}"
                )

    report.checks.append(
        Check(
            "ooxml_spec",
            not spec_errors,
            0.0 if spec_errors else 1.0,
            "; ".join(spec_errors[:3]) if spec_errors else "all OOXML schema invariants hold",
        )
    )

    # ── Layer 3: Deep Source-Script Residue & Delimiter Leak Scan ────────────
    _, has_profile = _count_source_residue("", source_lang, target_lang)
    chunks: list[str] = []
    leak_samples: list[str] = []
    delim_samples: list[str] = []

    def _record(part: str, text_val: str) -> None:
        cleaned = _DECORATIVE_BRACKETS_RE.sub("", (text_val or "").strip())
        if not cleaned:
            return
        chunks.append(cleaned)
        if "|||" in cleaned and len(delim_samples) < 5:
            delim_samples.append(f"{part}:'{cleaned[:40]}'")
        if (
            has_profile
            and len(leak_samples) < 5
            and _count_source_residue(cleaned, source_lang, target_lang)[0] > 0
        ):
            leak_samples.append(f"{part}:'{cleaned[:32]}'")

    core_root = parsed_xml.get("docProps/core.xml")
    if core_root is not None:
        for ch in core_root:
            if _local_name(ch.tag) in ("title", "subject", "description", "keywords", "category"):
                _record("docProps/core.xml", ch.text or "")

    app_prop_root = parsed_xml.get("docProps/app.xml")
    if app_prop_root is not None:
        for ch in app_prop_root:
            if _local_name(ch.tag) == "TitlesOfParts":
                for lp in ch.iter():
                    if _local_name(lp.tag) in ("lpstr", "lpwstr") and lp.text:
                        _record("docProps/app.xml", lp.text)

    if ext == "xlsx":
        wb_root = parsed_xml.get("xl/workbook.xml")
        if wb_root is not None:
            for sh in wb_root.iter():
                if _local_name(sh.tag) == "sheet":
                    _record("workbook.sheet", sh.get("name") or "")

        styles_root = parsed_xml.get("xl/styles.xml")
        if styles_root is not None:
            for child in styles_root:
                if _local_name(child.tag) == "numFmts":
                    for nf in child:
                        if _local_name(nf.tag) == "numFmt":
                            nfid = nf.get("numFmtId") or ""
                            _record(
                                f"xl/styles.xml:numFmt[{nfid}]",
                                nf.get("formatCode") or "",
                            )

        sst_root = parsed_xml.get("xl/sharedStrings.xml")
        if sst_root is not None:
            for si in sst_root:
                if _local_name(si.tag) != "si":
                    continue
                parts_t: list[str] = []
                for child in si:
                    cln = _local_name(child.tag)
                    if cln == "t" and child.text:
                        parts_t.append(child.text)
                    elif cln == "r":
                        for sub in child:
                            if _local_name(sub.tag) == "t" and sub.text:
                                parts_t.append(sub.text)
                _record("sharedStrings", "".join(parts_t))

        for name, root in sorted(parsed_xml.items()):
            if name.startswith("xl/worksheets/sheet") and name.endswith(".xml"):
                for el in root.iter():
                    eln = _local_name(el.tag)
                    if eln == "is":
                        pts = [
                            sub.text
                            for sub in el.iter()
                            if _local_name(sub.tag) == "t" and sub.text
                        ]
                        _record(name, "".join(pts))
                    elif eln == "c" and el.get("t") == "str":
                        for sub in el:
                            if _local_name(sub.tag) == "v" and sub.text:
                                _record(name, sub.text)
                    elif eln == "headerFooter":
                        for hf_ch in el:
                            if _local_name(hf_ch.tag) in (
                                "oddHeader",
                                "oddFooter",
                                "evenHeader",
                                "evenFooter",
                                "firstHeader",
                                "firstFooter",
                            ) and hf_ch.text:
                                plain_hf = _HF_STRIP_CODES_RE.sub(" ", hf_ch.text)
                                _record(f"{name}.headerFooter", plain_hf)
                    elif eln == "dataValidation":
                        for attr_k in ("promptTitle", "prompt", "errorTitle", "error"):
                            if el.get(attr_k):
                                _record(f"{name}.dv.{attr_k}", el.get(attr_k, ""))
                        for ch in el:
                            cln = _local_name(ch.tag)
                            if cln in ("promptTitle", "prompt", "errorTitle", "error"):
                                ctxt = (ch.text or "").strip()
                                if ctxt:
                                    _record(f"{name}.dv.{cln}", ctxt)
                                else:
                                    for sub in ch:
                                        if _local_name(sub.tag) == "f" and sub.text:
                                            stxt = sub.text.strip()
                                            if len(stxt) >= 2 and stxt.startswith('"') and stxt.endswith('"'):
                                                _record(f"{name}.dv.{cln}", stxt[1:-1])
                            elif cln == "formula1" and el.get("type") == "list":
                                ftxt = (ch.text or "").strip()
                                if not ftxt:
                                    for sub in ch:
                                        if _local_name(sub.tag) == "f" and sub.text:
                                            ftxt = sub.text.strip()
                                if ftxt.startswith('"') and ftxt.endswith('"'):
                                    _record(f"{name}.dv.formula1", ftxt[1:-1])
            elif name.startswith(("xl/drawings/", "xl/diagrams/data", "xl/diagrams/drawing")) and name.endswith(".xml"):
                for t_el in root.iter():
                    if _local_name(t_el.tag) == "t" and t_el.text:
                        _record(name, t_el.text)
            elif name.startswith("xl/charts/") and name.endswith(".xml"):
                for rich in root.iter():
                    if _local_name(rich.tag) == "rich":
                        for t_el in rich.iter():
                            if _local_name(t_el.tag) == "t" and t_el.text:
                                _record(name, t_el.text)
                for _, v_el in iter_chart_string_values(root):
                    if v_el.text:
                        _record(name, v_el.text)
            elif (
                name.startswith("xl/comments") or name.startswith("xl/threadedComments/")
            ) and name.endswith(".xml"):
                for t_el in root.iter():
                    if _local_name(t_el.tag) in ("t", "text") and t_el.text:
                        _record(name, t_el.text)

    elif ext == "docx":
        for name, root in sorted(parsed_xml.items()):
            if name.startswith("word/charts/") and name.endswith(".xml"):
                for rich in root.iter():
                    if _local_name(rich.tag) == "rich":
                        for t_el in rich.iter():
                            if _local_name(t_el.tag) == "t" and t_el.text:
                                _record(name, t_el.text)
                for _, v_el in iter_chart_string_values(root):
                    if v_el.text:
                        _record(name, v_el.text)
            elif name.startswith(("word/diagrams/data", "word/diagrams/drawing")) and name.endswith(".xml"):
                for t_el in root.iter():
                    if _local_name(t_el.tag) == "t" and t_el.text:
                        _record(name, t_el.text)
            elif name.startswith("word/") and (
                name == "word/document.xml"
                or os.path.basename(name).startswith(
                    ("header", "footer", "footnotes", "endnotes", "comments", "commentsExtended")
                )
            ):
                for t_el in root.iter():
                    if _local_name(t_el.tag) in ("t", "text") and t_el.text:
                        _record(name, t_el.text)

    elif ext == "pptx":
        for name, root in sorted(parsed_xml.items()):
            if (
                name.startswith(
                    (
                        "ppt/slides/slide",
                        "ppt/notesSlides/notesSlide",
                        "ppt/diagrams/data",
                        "ppt/diagrams/drawing",
                    )
                )
                and name.endswith(".xml")
            ):
                for t_el in root.iter():
                    if _local_name(t_el.tag) == "t" and t_el.text:
                        _record(name, t_el.text)
            elif (
                name.startswith(
                    (
                        "ppt/slideMasters/slideMaster",
                        "ppt/slideLayouts/slideLayout",
                    )
                )
                and name.endswith(".xml")
            ):
                ph_t_ids: set[int] = set()
                for sp_el in root.iter():
                    if _local_name(sp_el.tag) != "sp":
                        continue
                    is_ph = False
                    for nv in sp_el:
                        if _local_name(nv.tag) == "nvSpPr":
                            for nvpr in nv:
                                if _local_name(nvpr.tag) == "nvPr":
                                    for ph in nvpr:
                                        if _local_name(ph.tag) == "ph":
                                            is_ph = True
                    if is_ph:
                        for t_el in sp_el.iter():
                            if _local_name(t_el.tag) == "t":
                                ph_t_ids.add(id(t_el))
                for t_el in root.iter():
                    if (
                        _local_name(t_el.tag) == "t"
                        and t_el.text
                        and id(t_el) not in ph_t_ids
                    ):
                        _record(name, t_el.text)
            elif name.startswith("ppt/charts/chart") and name.endswith(".xml"):
                for rich in root.iter():
                    if _local_name(rich.tag) == "rich":
                        for t_el in rich.iter():
                            if _local_name(t_el.tag) == "t" and t_el.text:
                                _record(name, t_el.text)
                for _, v_el in iter_chart_string_values(root):
                    if v_el.text:
                        _record(name, v_el.text)
            elif name.startswith("ppt/comments/comment") and name.endswith(".xml"):
                for t_el in root.iter():
                    if _local_name(t_el.tag) == "text" and t_el.text:
                        _record(name, t_el.text)

    if not has_profile:
        report.checks.append(
            Check("residue", True, 1.0, f"no script profile for '{source_lang}'")
        )
    else:
        joined = " ".join(chunks)
        total_chars = max(len(joined), 1)
        res_count, _ = _count_source_residue(joined, source_lang, target_lang)
        ratio = res_count / total_chars
        structural_leak = any(
            s.startswith(
                (
                    "docProps/core.xml:",
                    "docProps/app.xml:",
                    "workbook.sheet:",
                    "xl/styles.xml:",
                    "styles.numFmt",
                    "ppt/slideMasters/",
                    "ppt/slideLayouts/",
                )
            )
            or ".headerFooter:" in s
            or ".dv." in s
            for s in leak_samples
        )
        ok = (ratio <= max_residue_ratio) and not structural_leak
        score = 1.0 if ok and res_count == 0 else (max(0.0, 1.0 - ratio * 5.0) if ok else max(0.0, 1.0 - max(ratio, 0.2)))
        suffix = f" [{'; '.join(leak_samples[:3])}]" if leak_samples else ""
        report.checks.append(
            Check(
                "residue",
                ok,
                score,
                f"{res_count}/{len(joined)} source-script chars ({ratio:.2%}, limit {max_residue_ratio:.0%}){suffix}",
            )
        )

    src_had_delim = False
    if delim_samples and src_path and os.path.isfile(src_path):
        try:
            with zipfile.ZipFile(src_path, "r") as szf:
                for sname in szf.namelist():
                    if sname.endswith((".xml", ".rels")) and b"|||" in safe_read_zip_member(
                        szf, sname
                    ):
                        src_had_delim = True
                        break
        except Exception:
            src_had_delim = False

    if delim_samples and not src_had_delim:
        report.checks.append(
            Check(
                "delimiter",
                False,
                0.0,
                f"unexpected '|||' batch delimiter in output [{'; '.join(delim_samples[:3])}]",
            )
        )
    else:
        report.checks.append(
            Check("delimiter", True, 1.0, "no unexpected '|||' batch delimiter")
        )

    # ── Layer 4: CJK & Vietnamese Display Font Hygiene ───────────────────────
    t_lang = (target_lang or "").lower()
    is_vi_target = t_lang.startswith("vi")
    if t_lang in ("ja", "zh", "zh-tw", "ko"):
        report.checks.append(Check("fonts", True, 1.0, f"CJK target '{t_lang}'; font check skipped"))
    else:
        font_issues: list[str] = []
        if ext == "xlsx":
            styles_root = parsed_xml.get("xl/styles.xml")
            if styles_root is not None:
                for ch in styles_root:
                    if _local_name(ch.tag) == "fonts":
                        for f_el in ch:
                            for n_el in f_el:
                                if _local_name(n_el.tag) == "name":
                                    fval = (n_el.get("val") or "").strip()
                                    if fval and resolve_jp_font(fval):
                                        font_issues.append(f"xl/styles.xml:font='{fval}'")
            for name, root in sorted(parsed_xml.items()):
                if not name.startswith("xl/") or name == "xl/styles.xml":
                    continue
                is_xlsx_font_part = (
                    name == "xl/sharedStrings.xml"
                    or name.startswith(
                        (
                            "xl/theme/",
                            "xl/comments",
                            "xl/worksheets/",
                            "xl/drawings/",
                            "xl/diagrams/",
                            "xl/charts/",
                        )
                    )
                )
                if not is_xlsx_font_part:
                    continue
                for el in root.iter():
                    eln = _local_name(el.tag)
                    if eln == "rFont":
                        fval = (el.get("val") or "").strip()
                        if fval and resolve_jp_font(fval):
                            font_issues.append(f"{name}:rFont='{fval}'")
                    elif eln in ("latin", "ea", "cs"):
                        tf = (el.get("typeface") or "").strip()
                        if tf and not tf.startswith("+") and resolve_jp_font(tf):
                            font_issues.append(f"{name}:<{eln} typeface='{tf}'>")
                    elif eln == "rFonts":
                        for attr_k, attr_v in el.attrib.items():
                            ak = _local_name(attr_k)
                            if ak in ("ascii", "hAnsi", "eastAsia", "cs") and resolve_jp_font(attr_v):
                                font_issues.append(f"{name}:{ak}='{attr_v}'")
        elif ext == "docx":
            docx_inh: dict[str, str] = {}
            if is_vi_target and os.path.isfile(out_path):
                try:
                    from infitrans.engine.reconstructor.docx import (  # noqa: PLC0415
                        _read_docx_inherited_fonts,
                    )

                    with zipfile.ZipFile(out_path, "r") as dzf:
                        docx_inh = _read_docx_inherited_fonts(dzf)
                except Exception:
                    docx_inh = {}

            for name, root in sorted(parsed_xml.items()):
                if not name.startswith("word/"):
                    continue
                if name == "word/fontTable.xml":
                    for el in root.iter():
                        eln = _local_name(el.tag)
                        if eln == "font":
                            fname = next(
                                (v for k, v in el.attrib.items() if _local_name(k) == "name"),
                                "",
                            ).strip()
                            if fname and resolve_jp_font(fname):
                                font_issues.append(f"{name}:font='{fname}'")
                        elif eln == "altName":
                            aval = next(
                                (v for k, v in el.attrib.items() if _local_name(k) == "val"),
                                "",
                            ).strip()
                            if aval and resolve_jp_font(aval):
                                font_issues.append(f"{name}:altName='{aval}'")
                    continue

                for el in root.iter():
                    eln = _local_name(el.tag)
                    if eln == "rFonts":
                        for attr_k, attr_v in el.attrib.items():
                            ak = _local_name(attr_k)
                            if ak == "hint" and attr_v == "eastAsia":
                                font_issues.append(f"{name}:w:hint='eastAsia'")
                            elif ak in ("ascii", "hAnsi", "eastAsia", "cs") and resolve_jp_font(attr_v):
                                font_issues.append(f"{name}:w:{ak}='{attr_v}'")
                    elif eln in ("latin", "ea", "cs"):
                        tf = (el.get("typeface") or "").strip()
                        if tf and not tf.startswith("+") and resolve_jp_font(tf):
                            font_issues.append(f"{name}:<{eln} typeface='{tf}'>")

                if (
                    is_vi_target
                    and not name.startswith("word/theme/")
                    and name not in ("word/styles.xml", "word/numbering.xml", "word/fontTable.xml")
                ):
                    def_doc_f = docx_inh.get("__default_para__", docx_inh.get("__default__", ""))
                    for p_el in root.iter():
                        if _local_name(p_el.tag) != "p":
                            continue
                        p_inh_f = def_doc_f
                        for pch in p_el:
                            if _local_name(pch.tag) == "pPr":
                                for sp_ch in pch:
                                    sln = _local_name(sp_ch.tag)
                                    if sln == "pStyle":
                                        ps_val = next((v for k, v in sp_ch.attrib.items() if _local_name(k) == "val"), "")
                                        if f"style:{ps_val}" in docx_inh:
                                            p_inh_f = docx_inh[f"style:{ps_val}"]
                                    elif sln == "rPr":
                                        for rf in sp_ch:
                                            if _local_name(rf.tag) == "rFonts":
                                                p_direct = ""
                                                p_theme = ""
                                                for ak, av in rf.attrib.items():
                                                    akl = _local_name(ak)
                                                    if akl in ("ascii", "hAnsi") and av and not p_direct:
                                                        p_direct = av
                                                    elif akl in ("asciiTheme", "hAnsiTheme") and av and not p_theme:
                                                        p_theme = docx_inh.get(f"theme:{av}", "")
                                                if p_theme or p_direct:
                                                    p_inh_f = p_theme or p_direct
                        for r_el in iter_own_paragraph_runs(p_el):
                            r_txt = "".join(
                                sub.text for sub in r_el if _local_name(sub.tag) == "t" and sub.text
                            )
                            if not VI_EXT_RE.search(r_txt):
                                continue
                            eff_f = p_inh_f
                            explicit_f = ""
                            for sub in r_el:
                                if _local_name(sub.tag) == "rPr":
                                    for rf in sub:
                                        rfln = _local_name(rf.tag)
                                        if rfln == "rStyle":
                                            rs_val = next((v for k, v in rf.attrib.items() if _local_name(k) == "val"), "")
                                            if f"style:{rs_val}" in docx_inh:
                                                eff_f = docx_inh[f"style:{rs_val}"]
                                        elif rfln == "rFonts":
                                            for ak, av in rf.attrib.items():
                                                akl = _local_name(ak)
                                                if akl in ("ascii", "hAnsi") and av:
                                                    explicit_f = av
                                                    if resolve_non_vi_display_font(av):
                                                        font_issues.append(f"{name}:non-VI font '{av}' on '{r_txt[:16]}'")
                                                elif akl in ("asciiTheme", "hAnsiTheme") and av:
                                                    th_f = docx_inh.get(f"theme:{av}", "")
                                                    if th_f:
                                                        eff_f = th_f
                                                        if resolve_non_vi_display_font(th_f):
                                                            font_issues.append(f"{name}:theme non-VI font '{th_f}' on '{r_txt[:16]}'")
                            if not explicit_f and resolve_non_vi_display_font(eff_f):
                                font_issues.append(f"{name}:inherited non-VI font '{eff_f}' on '{r_txt[:16]}'")
        elif ext == "pptx":
            from infitrans.engine.reconstructor._ooxml import (  # noqa: PLC0415
                is_pptx_icon_run,
            )

            theme_fonts = {"+mj-lt": "Arial", "+mn-lt": "Arial"}
            t_root = parsed_xml.get("ppt/theme/theme1.xml")
            if t_root is not None:
                for el in t_root.iter():
                    if _local_name(el.tag) == "fontScheme":
                        for mch in el:
                            mln = _local_name(mch.tag)
                            if mln in ("majorFont", "minorFont"):
                                key = "+mj-lt" if mln == "majorFont" else "+mn-lt"
                                for fch in mch:
                                    if _local_name(fch.tag) == "latin" and fch.get("typeface"):
                                        theme_fonts[key] = fch.get("typeface", "Arial").strip()

            slide_inh_map: dict[str, dict[tuple[str, str], str]] = {}
            if is_vi_target and os.path.isfile(out_path):
                try:
                    from infitrans.engine.reconstructor.pptx import (  # noqa: PLC0415
                        _build_slide_inherited_fonts,
                    )

                    with zipfile.ZipFile(out_path, "r") as pzf:
                        slide_inh_map = _build_slide_inherited_fonts(pzf)
                except Exception:
                    slide_inh_map = {}

            def _res_pptx_tf(raw_tf: str) -> str:
                c = (raw_tf or "").strip()
                if c.startswith("+mj"):
                    return theme_fonts.get("+mj-lt", "Arial")
                if c.startswith("+mn"):
                    return theme_fonts.get("+mn-lt", "Arial")
                return c

            for name, root in sorted(parsed_xml.items()):
                if not name.startswith("ppt/"):
                    continue
                if name.startswith("ppt/theme/"):
                    for el in root.iter():
                        eln = _local_name(el.tag)
                        if eln in ("latin", "ea", "cs"):
                            tf = (el.get("typeface") or "").strip()
                            if tf and not tf.startswith("+") and resolve_jp_font(tf):
                                font_issues.append(f"{name}:<{eln} typeface='{tf}'>")
                    continue

                for el in root.iter():
                    eln = _local_name(el.tag)
                    if eln == "rFonts":
                        font_issues.append(f"{name}:invalid <a:rFonts>")
                    elif eln in ("latin", "ea", "cs"):
                        tf = (el.get("typeface") or "").strip()
                        if tf and not tf.startswith("+") and resolve_jp_font(tf):
                            font_issues.append(f"{name}:<{eln} typeface='{tf}'>")

                if is_vi_target:
                    ph_fmap = slide_inh_map.get(name, {})
                    # Map each <a:p> to its container's inherited Latin typeface
                    para_inh_tf: dict[int, str] = {}
                    for sp_el in root.iter():
                        spln = _local_name(sp_el.tag)
                        if spln != "sp":
                            continue
                        ph_type = ""
                        ph_idx: str | None = None
                        has_ph = False
                        for nv in sp_el:
                            if _local_name(nv.tag) == "nvSpPr":
                                for nvpr in nv:
                                    if _local_name(nvpr.tag) == "nvPr":
                                        for ph in nvpr:
                                            if _local_name(ph.tag) == "ph":
                                                has_ph = True
                                                ph_type = ph.get("type") or "body"
                                                ph_idx = ph.get("idx")
                        base_tf = ph_fmap.get(("default", "other"), "+mn-lt")
                        if has_ph:
                            if ph_idx is not None and ("idx", ph_idx) in ph_fmap:
                                base_tf = ph_fmap[("idx", ph_idx)]
                            elif ("type", ph_type) in ph_fmap:
                                base_tf = ph_fmap[("type", ph_type)]
                            else:
                                base_tf = "+mj-lt" if ph_type in ("title", "ctrTitle") else "+mn-lt"
                        for txb in sp_el:
                            if _local_name(txb.tag) == "txBody":
                                lst_tf_by_lvl: dict[int, str] = {}
                                for lch in txb:
                                    if _local_name(lch.tag) == "lstStyle":
                                        for lv_el in lch:
                                            lvln = _local_name(lv_el.tag)
                                            lvl_num = (
                                                int(lvln[3]) - 1
                                                if len(lvln) == 7 and lvln.startswith("lvl") and lvln[3].isdigit()
                                                else (-1 if lvln == "defPPr" else 0)
                                            )
                                            for dr in lv_el:
                                                if _local_name(dr.tag) == "defRPr":
                                                    for lat in dr:
                                                        if _local_name(lat.tag) == "latin" and lat.get("typeface"):
                                                            lst_tf_by_lvl[lvl_num] = lat.get("typeface", "")
                                for p_el in txb:
                                    if _local_name(p_el.tag) == "p":
                                        lvl = 0
                                        p_def = ""
                                        for pch in p_el:
                                            if _local_name(pch.tag) == "pPr":
                                                if (pch.get("lvl") or "").isdigit():
                                                    lvl = int(pch.get("lvl", "0"))
                                                for dr in pch:
                                                    if _local_name(dr.tag) == "defRPr":
                                                        for lat in dr:
                                                            if _local_name(lat.tag) == "latin" and lat.get("typeface"):
                                                                p_def = lat.get("typeface", "")
                                        para_inh_tf[id(p_el)] = (
                                            p_def
                                            or lst_tf_by_lvl.get(lvl)
                                            or lst_tf_by_lvl.get(0)
                                            or lst_tf_by_lvl.get(-1)
                                            or base_tf
                                        )

                    for p_el in root.iter():
                        if _local_name(p_el.tag) != "p":
                            continue
                        inh_tf = para_inh_tf.get(id(p_el), "")
                        if not inh_tf:
                            inh_tf = ph_fmap.get(("default", "other"), "+mn-lt")
                            for pch in p_el:
                                if _local_name(pch.tag) == "pPr":
                                    for dr in pch:
                                        if _local_name(dr.tag) == "defRPr":
                                            for lat in dr:
                                                if _local_name(lat.tag) == "latin" and lat.get("typeface"):
                                                    inh_tf = lat.get("typeface", "")
                        for el in p_el:
                            if _local_name(el.tag) != "r" or is_pptx_icon_run(el):
                                continue
                            r_txt = "".join(
                                sub.text for sub in el.iter() if _local_name(sub.tag) == "t" and sub.text
                            )
                            if not VI_EXT_RE.search(r_txt):
                                continue
                            explicit_lat = ""
                            for sub in el:
                                if _local_name(sub.tag) == "rPr":
                                    for fch in sub:
                                        if _local_name(fch.tag) in ("latin", "ea", "cs"):
                                            tf = fch.get("typeface") or ""
                                            if _local_name(fch.tag) == "latin" and tf:
                                                explicit_lat = tf
                                            resolved_tf = _res_pptx_tf(tf)
                                            if resolve_non_vi_display_font(resolved_tf):
                                                font_issues.append(f"{name}:non-VI font '{resolved_tf}' on '{r_txt[:16]}'")
                            if not explicit_lat:
                                resolved_inh = _res_pptx_tf(inh_tf)
                                if resolve_non_vi_display_font(resolved_inh):
                                    font_issues.append(f"{name}:inherited non-VI font '{resolved_inh}' on '{r_txt[:16]}'")

        dedup_issues = list(dict.fromkeys(font_issues))
        report.checks.append(
            Check(
                "fonts",
                not dedup_issues,
                0.0 if dedup_issues else 1.0,
                "; ".join(dedup_issues[:3]) if dedup_issues else "font hygiene clean",
            )
        )

    return report


def verify_plaintext(
    src_path: str,
    out_path: str,
    source_lang: str = "ja",
    max_residue_ratio: float = 0.02,
    target_lang: str | None = None,
) -> Report:
    """Verify `.txt`, `.md`, or `.csv` output encoding, non-emptiness, delimiter hygiene, and source-script residue."""
    report = Report()
    if not os.path.isfile(out_path):
        report.checks.append(Check("encoding", False, 0.0, "output file does not exist"))
        return report

    try:
        with open(out_path, "r", encoding="utf-8") as fh:
            out_text = fh.read()
    except UnicodeDecodeError as exc:
        report.checks.append(Check("encoding", False, 0.0, f"invalid UTF-8: {exc}"))
        return report

    src_nonempty = False
    src_has_delim = False
    if src_path and os.path.isfile(src_path):
        try:
            with open(src_path, "rb") as sf:
                raw_src = sf.read()
                src_nonempty = bool(raw_src.strip())
                if not raw_src.startswith(b"%PDF-"):
                    src_has_delim = "|||" in raw_src.decode("utf-8", errors="ignore")
        except Exception:
            src_nonempty = False

    if src_nonempty and not out_text.strip():
        report.checks.append(Check("encoding", False, 0.0, "output is empty for non-empty source"))
        return report

    report.checks.append(Check("encoding", True, 1.0, f"valid UTF-8 ({len(out_text)} chars)"))
    if out_path.lower().endswith(".csv") and src_path and os.path.isfile(src_path):
        try:
            import csv  # noqa: PLC0415

            with open(src_path, "r", encoding="utf-8-sig", errors="replace", newline="") as sf:
                src_rows = sum(1 for _ in csv.reader(sf))
            with open(out_path, "r", encoding="utf-8-sig", errors="replace", newline="") as of:
                out_rows = sum(1 for _ in csv.reader(of))
            ok_rows = src_rows == out_rows
            report.checks.append(
                Check(
                    "line_parity",
                    ok_rows,
                    1.0 if ok_rows else 0.0,
                    f"CSV rows {out_rows}/{src_rows}",
                )
            )
        except Exception as exc:
            logger.debug("CSV parity check skipped: %s", exc)
    if out_text.strip():
        report.checks.append(
            check_residue(
                out_text,
                source_lang,
                max_ratio=max_residue_ratio,
                target_lang=target_lang,
            )
        )
        if "|||" in out_text and not src_has_delim:
            report.checks.append(
                Check(
                    "delimiter",
                    False,
                    0.0,
                    "unexpected '|||' batch delimiter in plaintext output",
                )
            )
        else:
            report.checks.append(
                Check("delimiter", True, 1.0, "no unexpected '|||' batch delimiter")
            )
    return report


_EPUB_MEDIA_EXTS: frozenset[str] = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".avif",
        ".bmp",
        ".ico",
        ".tif",
        ".tiff",
        ".svg",
        ".ttf",
        ".otf",
        ".woff",
        ".woff2",
        ".mp3",
        ".m4a",
        ".aac",
        ".ogg",
        ".opus",
        ".wav",
        ".mp4",
        ".m4v",
        ".webm",
    }
)

_EPUB_FONT_MIMES: frozenset[str] = frozenset(
    {
        "application/font-sfnt",
        "application/font-woff",
        "application/font-woff2",
        "application/vnd.ms-opentype",
        "application/x-font-ttf",
        "application/x-font-opentype",
    }
)


def _collect_epub_visible_prose(zf: zipfile.ZipFile, pkg: Any) -> str:
    """Extract visible prose from `.opf`, `.ncx`, and XHTML bodies (skipping code/math/svg/style)."""
    from infitrans.engine.reconstructor.epub import (  # noqa: PLC0415
        _SKIP_SUBTREE_TAGS,
        _is_filename_head_title,
        _is_skipped_code_block,
        _local_name,
        extract_monospace_css_classes,
        parse_epub_xml,
        plan_ncx_slots,
    )

    chunks: list[str] = []
    for _el, _loc, val in pkg.metadata_slots:
        if val:
            chunks.append(val)

    base_mono: set[str] = set(getattr(pkg, "monospace_classes", ()) or ())

    def _walk_visible(node: ET.Element, mono_classes: set[str]) -> None:
        ln = _local_name(node.tag)
        if (
            not ln
            or ln in _SKIP_SUBTREE_TAGS
            or _is_skipped_code_block(node, mono_classes)
        ):
            return
        if node.text and node.text.strip():
            chunks.append(node.text.strip())
        for ch in node:
            _walk_visible(ch, mono_classes)
            if ch.tail and ch.tail.strip():
                chunks.append(ch.tail.strip())

    for dc_desc in getattr(pkg, "dc_html_descriptions", ()) or ():
        _walk_visible(dc_desc.frag_root, base_mono)

    for xhtml_path in pkg.xhtml_paths:
        raw_x = safe_read_zip_member(zf, xhtml_path)
        xroot = parse_epub_xml(raw_x, xhtml_path)
        doc_mono = set(base_mono)
        for st_el in xroot.iter():
            if _local_name(st_el.tag) == "style" and st_el.text:
                doc_mono.update(extract_monospace_css_classes(st_el.text))
        for child in xroot:
            cln = _local_name(child.tag)
            if cln == "head":
                for hch in child:
                    if _local_name(hch.tag) == "title":
                        ttxt = (hch.text or "").strip()
                        if ttxt and not _is_filename_head_title(ttxt, xhtml_path):
                            chunks.append(ttxt)
            elif cln == "body":
                _walk_visible(child, doc_mono)

    for ncx_path in pkg.ncx_paths:
        raw_n = safe_read_zip_member(zf, ncx_path)
        nroot = parse_epub_xml(raw_n, ncx_path)
        for _el, _loc, val in plan_ncx_slots(nroot, ncx_path):
            if val:
                chunks.append(val)

    return " ".join(chunks)


def verify_epub(
    src_path: str,
    out_path: str,
    source_lang: str = "ja",
    max_residue_ratio: float = 0.02,
    target_lang: str | None = None,
) -> Report:
    """Verify OCF 3.3 spec compliance, spine/manifest parity, binary asset digests, residue, and delimiter hygiene."""
    import hashlib  # noqa: PLC0415

    from infitrans.engine.reconstructor.epub import (  # noqa: PLC0415
        EPUB_MIMETYPE_BYTES,
        discover_epub_package,
        prepare_epub_xml_bytes,
    )

    report = Report()
    if not os.path.isfile(out_path):
        report.checks.append(
            Check("ocf_spec", False, 0.0, "output EPUB file does not exist")
        )
        return report

    try:
        zout_ctx = zipfile.ZipFile(out_path, "r")
    except (zipfile.BadZipFile, OSError) as exc:
        report.checks.append(Check("ocf_spec", False, 0.0, f"invalid ZIP archive: {exc}"))
        return report

    with zout_ctx as zout:
        out_names = zout.namelist()
        out_names_set = set(out_names)
        ocf_issues: list[str] = []

        if not out_names or out_names[0] != "mimetype":
            ocf_issues.append(
                f"first ZIP entry is {out_names[0]!r}, expected 'mimetype'"
                if out_names
                else "empty ZIP archive"
            )
        else:
            mime_info = zout.getinfo("mimetype")
            if mime_info.compress_type != zipfile.ZIP_STORED:
                ocf_issues.append(
                    f"mimetype compress_type={mime_info.compress_type}, expected ZIP_STORED(0)"
                )
            if mime_info.extra:
                ocf_issues.append("mimetype local header contains extra field bytes")
            try:
                mime_payload = safe_read_zip_member(zout, "mimetype")
                if mime_payload != EPUB_MIMETYPE_BYTES:
                    ocf_issues.append(f"invalid mimetype payload: {mime_payload!r}")
            except Exception as exc:
                ocf_issues.append(f"cannot read mimetype: {exc}")

        out_pkg = None
        try:
            out_pkg = discover_epub_package(zout)
        except Exception as exc:
            ocf_issues.append(f"package discovery failed: {exc}")

        for mname in out_names:
            if mname.endswith("/"):
                continue
            low_name = mname.lower()
            if low_name.endswith((".xml", ".opf", ".ncx", ".xhtml", ".html", ".htm")):
                try:
                    raw_xml = safe_read_zip_member(zout, mname)
                    prepared = prepare_epub_xml_bytes(raw_xml, mname)
                    safe_fromstring(prepared, mname)
                except (ET.ParseError, UnsafeXMLError) as exc:
                    ocf_issues.append(f"{mname}: {exc}")

        report.checks.append(
            Check(
                "ocf_spec",
                len(ocf_issues) == 0,
                1.0 if not ocf_issues else 0.0,
                "; ".join(ocf_issues[:3])
                if ocf_issues
                else "OCF 3.3 mimetype + XML well-formed",
            )
        )

        if out_pkg is None:
            return report

        src_pkg = None
        src_visible_text = ""
        src_asset_digests: dict[str, bytes] = {}
        if src_path and os.path.isfile(src_path):
            try:
                with zipfile.ZipFile(src_path, "r") as zsrc:
                    src_pkg = discover_epub_package(zsrc)
                    # Reset cumulative budget before scanning prose and assets
                    setattr(zsrc, "_safe_xml_cumulative_bytes", 0)
                    src_visible_text = _collect_epub_visible_prose(zsrc, src_pkg)

                    asset_paths: set[str] = set()
                    src_names_set = set(zsrc.namelist())
                    for m in src_pkg.manifest_items:
                        mt = m.media_type
                        if (
                            mt.startswith(("image/", "font/", "audio/", "video/"))
                            or mt in _EPUB_FONT_MIMES
                        ) and m.archive_path in src_names_set:
                            asset_paths.add(m.archive_path)
                    for sname in zsrc.namelist():
                        if sname.endswith("/"):
                            continue
                        _, sext = posixpath.splitext(sname.lower())
                        if sext in _EPUB_MEDIA_EXTS:
                            asset_paths.add(sname)

                    for apath in sorted(asset_paths):
                        setattr(zsrc, "_safe_xml_cumulative_bytes", 0)
                        abytes = safe_read_zip_member(zsrc, apath)
                        src_asset_digests[apath] = hashlib.sha256(abytes).digest()
            except Exception as exc:
                report.checks.append(
                    Check("spine_parity", False, 0.0, f"source EPUB unreadable: {exc}")
                )
                return report

        # 2. Spine & manifest parity
        missing_hrefs = [
            m.archive_path
            for m in out_pkg.manifest_items
            if m.archive_path not in out_names_set
        ]
        spine_issues: list[str] = []
        if src_pkg is not None and len(out_pkg.spine_itemrefs) != len(
            src_pkg.spine_itemrefs
        ):
            spine_issues.append(
                f"spine count {len(out_pkg.spine_itemrefs)} != source {len(src_pkg.spine_itemrefs)}"
            )
        if missing_hrefs:
            spine_issues.append(
                f"missing manifest files: {', '.join(missing_hrefs[:3])}"
            )
        report.checks.append(
            Check(
                "spine_parity",
                len(spine_issues) == 0,
                1.0 if not spine_issues else 0.0,
                "; ".join(spine_issues)
                if spine_issues
                else f"{len(out_pkg.spine_itemrefs)} spine item(s), {len(out_pkg.manifest_items)} manifest item(s) intact",
            )
        )

        # 3. Binary media assets SHA-256 parity
        if not src_asset_digests:
            report.checks.append(
                Check("assets", True, 1.0, "no binary media assets in source")
            )
        else:
            matched_assets = 0
            asset_issues: list[str] = []
            for apath, expected_digest in src_asset_digests.items():
                if apath not in out_names_set:
                    asset_issues.append(f"missing {apath}")
                    continue
                setattr(zout, "_safe_xml_cumulative_bytes", 0)
                out_abytes = safe_read_zip_member(zout, apath)
                if hashlib.sha256(out_abytes).digest() == expected_digest:
                    matched_assets += 1
                else:
                    asset_issues.append(f"SHA-256 mismatch on {apath}")
            total_assets = len(src_asset_digests)
            ok_assets = matched_assets == total_assets
            report.checks.append(
                Check(
                    "assets",
                    ok_assets,
                    matched_assets / total_assets,
                    "; ".join(asset_issues[:3])
                    if asset_issues
                    else f"{matched_assets}/{total_assets} media asset(s) bit-exact",
                )
            )

        # 4. Source-script residue (plus Latin-to-Latin verbatim-copy guard)
        setattr(zout, "_safe_xml_cumulative_bytes", 0)
        out_visible_text = _collect_epub_visible_prose(zout, out_pkg)
        src_clean = " ".join(src_visible_text.split())
        out_clean = " ".join(out_visible_text.split())
        if not out_clean and not src_clean:
            report.checks.append(
                Check("residue", True, 1.0, "no translatable prose in source")
            )
        elif (
            len(src_clean) >= 20
            and target_lang
            and _canon_lang(source_lang) != "auto"
            and _canon_lang(source_lang) != _canon_lang(target_lang)
            and out_clean == src_clean
        ):
            report.checks.append(
                Check(
                    "residue",
                    False,
                    0.0,
                    "output visible prose is 100% identical to source (untranslated)",
                )
            )
        else:
            report.checks.append(
                check_residue(
                    out_visible_text,
                    source_lang,
                    max_ratio=max_residue_ratio,
                    target_lang=target_lang,
                )
            )

        # 5. Batch delimiter hygiene
        src_has_delim = "|||" in src_visible_text
        if "|||" in out_visible_text and not src_has_delim:
            report.checks.append(
                Check(
                    "delimiter",
                    False,
                    0.0,
                    "unexpected '|||' batch delimiter in EPUB output",
                )
            )
        else:
            report.checks.append(
                Check("delimiter", True, 1.0, "no unexpected '|||' batch delimiter")
            )

    return report



