"""Universal Pixel-Preserving Raster Grounding, Layout & DTP Rendering Engine.

Handles dark UI, light UI, linear/diagonal/curved gradients, posters, aged and
textured book scans, charts, diagrams, and slides with pure Python + NumPy +
Pillow (zero OpenCV / SciPy dependencies):
- ``is_text_bearing_diagram(img)``: deterministic gate for Option 1A hybrid
  PDFs and embedded Office/EPUB images so photographs/logos stay bit-exact.
- Integral-image dual-polarity Sauvola/Niblack adaptive thresholding (+ chroma
  contrast pass for colored headings on mid-tone backgrounds).
- Multi-line paragraph & column block clustering (respecting column gutters,
  leading rhythm, dividers, and background band transitions).
- Raster typography & effect detection per block (interior glyph color ignoring
  anti-alias fringes, symmetric outline/stroke halo, directional drop shadow,
  serif vs sans heuristic, bold stroke density, left/center/right alignment).
- Integration with ``ConstraintDAG``, ``DTPGrid``, ``evaluate_row_wrap``, and
  ``SeamRegistry`` for structured UI while strictly preserving fixed-canvas
  invariance on book scans, posters, slides, and photography.
- 2D harmonic gradient-aware inpainting with strict ``PIM == 100.0%`` outside
  the active text mask, 5-step progressive fitting, outline/shadow redraw, and
  sibling group font-scale harmonization.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
import io
import logging
import math
import os
from typing import Any, Callable

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from infitrans.engine import classify as _classify
from infitrans.engine import font_metrics as _font_metrics
from infitrans.engine.layout_preservation.compiler import (
    ConstraintDAG,
    ConstraintType,
    DTPGrid,
    evaluate_row_wrap,
    extract_dtp_grid,
)
from infitrans.engine.layout_preservation.elastic_seam import SeamRegistry
from infitrans.engine.layout_preservation.inpaint_2d import (
    _dilate_bool_2d,
    find_mask_components,
    inpaint_harmonic_2d,
)

logger = logging.getLogger(__name__)


# ── Public Data Model ────────────────────────────────────────────────────────


@dataclass
class UniversalTextBlock:
    """Grounded raster text block with local mask, typography, and effects."""

    id: int
    bbox: tuple[int, int, int, int]
    line_bboxes: list[tuple[int, int, int, int]] = field(default_factory=list)
    mask: np.ndarray | None = None
    mask_offset: tuple[int, int] = (0, 0)
    polarity: str = "dark_on_light"
    fg_color: tuple[int, int, int] = (20, 20, 20)
    bg_color: tuple[int, int, int] = (255, 255, 255)
    has_outline: bool = False
    outline_color: tuple[int, int, int] | None = None
    outline_width: int = 0
    has_shadow: bool = False
    shadow_offset: tuple[int, int] = (0, 0)
    shadow_color: tuple[int, int, int] | None = None
    is_serif: bool = False
    is_bold: bool = False
    alignment: str = "left"
    estimated_font_px: float = 14.0
    line_height_px: float = 18.0
    column_id: int = 0
    group_id: str = "g0"
    source_text: str = ""
    confidence: float = 1.0
    is_ui_control: bool = False
    glyph_count: int = 0
    bg_ring_std: float = 0.0


# ── Input Normalization & Pure-NumPy Morphological Helpers ──────────────────


def _to_rgb_and_alpha(
    image: np.ndarray | Image.Image,
) -> tuple[np.ndarray, np.ndarray | None, str]:
    """Convert PIL Image or NumPy array into ``(rgb_uint8, alpha_or_none, orig_mode)``."""
    if isinstance(image, Image.Image):
        orig_mode = image.mode
        if orig_mode in ("RGBA", "LA") or (
            orig_mode == "P" and "transparency" in image.info
        ):
            rgba = np.asarray(image.convert("RGBA"), dtype=np.uint8)
            return rgba[:, :, :3].copy(), rgba[:, :, 3].copy(), orig_mode
        rgb = np.asarray(image.convert("RGB"), dtype=np.uint8)
        return rgb.copy(), None, orig_mode

    arr = np.asarray(image)
    if arr.ndim == 2:
        g = np.clip(arr, 0, 255).astype(np.uint8)
        return np.stack([g, g, g], axis=-1), None, "L"
    if arr.ndim == 3 and arr.shape[2] == 1:
        g = np.clip(arr[:, :, 0], 0, 255).astype(np.uint8)
        return np.stack([g, g, g], axis=-1), None, "L"
    if arr.ndim == 3 and arr.shape[2] == 4:
        rgba = np.clip(arr, 0, 255).astype(np.uint8)
        return rgba[:, :, :3].copy(), rgba[:, :, 3].copy(), "RGBA"
    if arr.ndim == 3 and arr.shape[2] >= 3:
        return np.clip(arr[:, :, :3], 0, 255).astype(np.uint8).copy(), None, "RGB"
    raise ValueError(f"Unsupported image shape: {arr.shape}")


def _erode4_bool_2d(mask: np.ndarray) -> np.ndarray:
    """4-neighbor binary erosion using shifted slices."""
    if mask.shape[0] < 3 or mask.shape[1] < 3:
        return np.zeros_like(mask, dtype=bool)
    p = np.pad(mask, 1, mode="constant", constant_values=False)
    return (
        p[1:-1, 1:-1]
        & p[:-2, 1:-1]
        & p[2:, 1:-1]
        & p[1:-1, :-2]
        & p[1:-1, 2:]
    )


def _box_mean_std(
    arr: np.ndarray, win: int
) -> tuple[np.ndarray, np.ndarray]:
    """O(H*W) box mean and std via 2D float64 integral images."""
    h, w = arr.shape
    r = max(1, win // 2)
    eff_win = 2 * r + 1
    area = float(eff_win * eff_win)

    padded = np.pad(arr.astype(np.float64), r, mode="edge")
    # Prepend zero border for branchless integral lookup.
    ii = np.zeros((padded.shape[0] + 1, padded.shape[1] + 1), dtype=np.float64)
    ii[1:, 1:] = np.cumsum(np.cumsum(padded, axis=0), axis=1)
    ii2 = np.zeros_like(ii)
    ii2[1:, 1:] = np.cumsum(np.cumsum(padded * padded, axis=0), axis=1)

    s1 = (
        ii[eff_win:, eff_win:]
        - ii[:-eff_win, eff_win:]
        - ii[eff_win:, :-eff_win]
        + ii[:-eff_win, :-eff_win]
    )
    s2 = (
        ii2[eff_win:, eff_win:]
        - ii2[:-eff_win, eff_win:]
        - ii2[eff_win:, :-eff_win]
        + ii2[:-eff_win, :-eff_win]
    )
    mean = s1 / area
    var = np.maximum(0.0, (s2 / area) - mean * mean)
    return mean[:h, :w], np.sqrt(var[:h, :w])


def _box_mean_rgb(rgb: np.ndarray, win: int) -> np.ndarray:
    """O(H*W) RGB local box mean via integral images."""
    h, w, _ = rgb.shape
    r = max(1, win // 2)
    eff_win = 2 * r + 1
    area = float(eff_win * eff_win)
    out = np.empty((h, w, 3), dtype=np.float64)
    for c in range(3):
        padded = np.pad(rgb[:, :, c].astype(np.float64), r, mode="edge")
        ii = np.zeros((padded.shape[0] + 1, padded.shape[1] + 1), dtype=np.float64)
        ii[1:, 1:] = np.cumsum(np.cumsum(padded, axis=0), axis=1)
        s = (
            ii[eff_win:, eff_win:]
            - ii[:-eff_win, eff_win:]
            - ii[eff_win:, :-eff_win]
            + ii[:-eff_win, :-eff_win]
        )
        out[:, :, c] = s[:h, :w] / area
    return out


def _estimate_noise_sigma(gray: np.ndarray) -> float:
    """Robust high-frequency background noise std via MAD of adjacent differences."""
    if gray.shape[1] < 4 or gray.shape[0] < 4:
        return 0.0
    dx = np.abs(np.diff(gray, axis=1))
    dy = np.abs(np.diff(gray, axis=0))
    # Median ignores sparse text edges and measures pure background grain.
    med_x = float(np.median(dx))
    med_y = float(np.median(dy))
    med = 0.5 * (med_x + med_y)
    return (med * 1.4826) / 1.4142135623730951


def _has_rectilinear_axes_or_boxes(rgb: np.ndarray) -> bool:
    """Detect chart axes, table grid lines, or rectilinear diagram frames."""
    h, w = rgb.shape[:2]
    if h < 64 or w < 100:
        return False
    gray = 0.299 * rgb[:, :, 0] + 0.587 * rgb[:, :, 1] + 0.114 * rgb[:, :, 2]
    bg = float(np.median(gray))
    fg = np.abs(gray - bg) > 28.0
    min_hlen = max(48, w // 5)
    min_vlen = max(36, h // 5)
    h_runs = _classify._count_contiguous_line_runs(fg, min_hlen, axis=1)
    v_runs = _classify._count_contiguous_line_runs(fg, min_vlen, axis=0)
    return (h_runs >= 2 and v_runs >= 2) or (h_runs >= 4) or (v_runs >= 4)


# ── Adaptive Dual-Polarity Glyph Extraction ──────────────────────────────────


@dataclass
class _GlyphCC:
    y0: int
    x0: int
    y1: int
    x1: int
    runs: list[tuple[int, int, int]]
    area: int
    polarity: str
    is_punct: bool = False

    @property
    def h(self) -> int:
        return self.y1 - self.y0

    @property
    def w(self) -> int:
        return self.x1 - self.x0

    @property
    def cy(self) -> float:
        return 0.5 * (self.y0 + self.y1)


@dataclass
class _TextLine:
    y0: int
    x0: int
    y1: int
    x1: int
    glyphs: list[_GlyphCC]
    polarity: str
    mask: np.ndarray
    mask_offset: tuple[int, int]
    median_glyph_h: float
    fg_color: tuple[int, int, int]
    bg_color: tuple[int, int, int]
    bg_ring_std: float
    column_id: int = 0


def _extract_glyph_candidates(
    mask: np.ndarray,
    h: int,
    w: int,
    polarity: str,
) -> list[_GlyphCC]:
    """Filter raw connected components down to stroke-like glyph candidates."""
    max_gh = max(120, int(0.22 * h))
    max_gw = max(120, int(0.35 * w))
    comps = find_mask_components(mask)
    glyphs: list[_GlyphCC] = []
    for y0, x0, y1, x1, runs in comps:
        ch = y1 - y0
        cw = x1 - x0
        if ch < 2 or cw < 1:
            continue
        if ch > max_gh or cw > max_gw:
            continue
        area = sum(e - s for _, s, e in runs)
        if area < 4:
            continue
        bbox_area = ch * cw
        density = area / float(max(1, bbox_area))

        # Reject ultra-thin long horizontal/vertical rules and chart axes (keep short | / l / I stems).
        if cw > 18 * max(1, ch) and ch <= 5:
            continue
        if ch > 28 and ch > 14 * max(1, cw) and cw <= 5:
            continue
        # Reject huge hollow frames / diagram boxes.
        if ch >= 28 and cw >= 28 and density < 0.08:
            continue
        # Reject giant solid filled boxes / bars / photo patches.
        if ch >= 26 and cw >= 32 and density > 0.90:
            continue

        # Small dot/comma/colon/diacritic punctuation ceiling (strictly smaller than lowercase x-height ~11-13px).
        punct_max_d = 9 if min(h, w) >= 1200 else 7
        is_punct = (
            ch <= punct_max_d
            and cw <= punct_max_d - 1
            and area <= punct_max_d * (punct_max_d - 1)
            and density >= 0.22
        )
        if not is_punct:
            if ch < 5:
                continue
            # Narrow vertical stems (l, I, |, 1) validly fill ~100% of their thin bbox.
            if density < 0.05 or (density > 0.97 and cw >= 7 and ch >= 7):
                continue

        glyphs.append(
            _GlyphCC(
                y0=y0,
                x0=x0,
                y1=y1,
                x1=x1,
                runs=runs,
                area=area,
                polarity=polarity,
                is_punct=is_punct,
            )
        )
    return glyphs


def _compute_local_glyph_colors(
    rgb: np.ndarray,
    glyph_mask: np.ndarray,
    y0: int,
    x0: int,
) -> tuple[tuple[int, int, int], tuple[int, int, int], float]:
    """Compute core interior glyph RGB (ignoring AA fringe), outer bg RGB, and bg std."""
    h, w, _ = rgb.shape
    pad = 5
    py0 = max(0, y0 - pad)
    px0 = max(0, x0 - pad)
    py1 = min(h, y0 + glyph_mask.shape[0] + pad)
    px1 = min(w, x0 + glyph_mask.shape[1] + pad)

    crop = rgb[py0:py1, px0:px1]
    full_m = np.zeros((py1 - py0, px1 - px0), dtype=bool)
    oy = y0 - py0
    ox = x0 - px0
    full_m[oy : oy + glyph_mask.shape[0], ox : ox + glyph_mask.shape[1]] = glyph_mask

    # Outer ring excluding immediate 2px AA/outline fringe.
    inner_dil = _dilate_bool_2d(full_m, 2)
    outer_dil = _dilate_bool_2d(full_m, 5)
    ring = outer_dil & (~inner_dil)
    if not np.any(ring):
        ring = outer_dil & (~full_m)
    if not np.any(ring):
        ring = ~full_m

    if np.any(ring):
        ring_vals = crop[ring].astype(np.float64)
        bg_med = np.median(ring_vals, axis=0)
        bg_lum = ring_vals.mean(axis=-1)
        bg_std = float(np.std(bg_lum))
    else:
        bg_med = np.array([255.0, 255.0, 255.0])
        bg_std = 0.0

    # Erode 1px so anti-alias edges cannot dilute core glyph color.
    eroded = _erode4_bool_2d(full_m)
    if np.any(eroded):
        fg_med = np.median(crop[eroded].astype(np.float64), axis=0)
    else:
        fg_vals = crop[full_m].astype(np.float64)
        if fg_vals.shape[0] == 0:
            fg_med = np.array([20.0, 20.0, 20.0])
        else:
            dists = np.linalg.norm(fg_vals - bg_med[None, :], axis=-1)
            k = max(1, fg_vals.shape[0] // 3)
            top_idx = np.argpartition(dists, -k)[-k:]
            fg_med = np.median(fg_vals[top_idx], axis=0)

    fg_t = tuple(int(np.clip(round(v), 0, 255)) for v in fg_med)
    bg_t = tuple(int(np.clip(round(v), 0, 255)) for v in bg_med)
    return fg_t, bg_t, bg_std


def _build_line_mask(glyphs: list[_GlyphCC]) -> tuple[tuple[int, int, int, int], np.ndarray]:
    """Rasterize a list of glyphs into a tight local boolean crop mask."""
    y0 = min(g.y0 for g in glyphs)
    x0 = min(g.x0 for g in glyphs)
    y1 = max(g.y1 for g in glyphs)
    x1 = max(g.x1 for g in glyphs)
    mask = np.zeros((y1 - y0, x1 - x0), dtype=bool)
    for g in glyphs:
        for ry, rx0, rx1 in g.runs:
            mask[ry - y0, rx0 - x0 : rx1 - x0] = True
    return (x0, y0, x1, y1), mask


def _cluster_glyphs_into_lines(
    rgb: np.ndarray,
    glyphs: list[_GlyphCC],
    polarity: str,
) -> list[_TextLine]:
    """Group polarity-matched glyph CCs into horizontal text lines."""
    if not glyphs:
        return []
    h, w, _ = rgb.shape
    regular = sorted([g for g in glyphs if not g.is_punct], key=lambda g: (g.x0, g.cy))
    puncts = [g for g in glyphs if g.is_punct]
    if not regular:
        return []

    clusters: list[list[_GlyphCC]] = []
    # Track cluster metadata [y0, x0, y1, x1, sum_h] for O(1) checks.
    stats: list[list[float]] = []

    for g in regular:
        best_idx = -1
        best_score = 1e9
        for idx, st in enumerate(stats):
            cy0, cx0, cy1, cx1, sum_h = st
            n_g = len(clusters[idx])
            ref_h = sum_h / max(1, n_g)
            ratio = min(g.h, ref_h) / max(1.0, max(g.h, ref_h))
            min_ratio = 0.30 if g.w <= 0.65 * ref_h else 0.42
            if ratio < min_ratio:
                continue

            # Vertical alignment check (overlap or close centerline).
            v_ov = min(g.y1, cy1) - max(g.y0, cy0)
            min_h = min(g.h, cy1 - cy0)
            c_dist = abs(g.cy - 0.5 * (cy0 + cy1))
            if v_ov < 0.30 * min_h and c_dist > 0.48 * max(g.h, ref_h):
                continue

            # Horizontal word gap (allows double-spaced dash joins, never bridges column gutters).
            gap_x = max(0.0, g.x0 - cx1, cx0 - g.x1)
            max_gap = max(12.0, min(0.06 * w, 2.0 * ref_h))
            if gap_x > max_gap:
                continue

            score = gap_x + c_dist * 1.5
            if score < best_score:
                best_score = score
                best_idx = idx

        if best_idx >= 0:
            clusters[best_idx].append(g)
            st = stats[best_idx]
            st[0] = min(st[0], g.y0)
            st[1] = min(st[1], g.x0)
            st[2] = max(st[2], g.y1)
            st[3] = max(st[3], g.x1)
            st[4] += g.h
        else:
            clusters.append([g])
            stats.append([float(g.y0), float(g.x0), float(g.y1), float(g.x1), float(g.h)])

    # Attach tiny punctuation/dot/diacritic CCs scaled relative to each line's height.
    # Promote any unattached 'punct' larger than 5px back as a potential lowercase letter if skipped.
    unattached: list[_GlyphCC] = []
    for p in puncts:
        best_idx = -1
        best_dx = 1e9
        for idx, st in enumerate(stats):
            cy0, cx0, cy1, cx1, sum_h = st
            ref_h = sum_h / max(1, len(clusters[idx]))
            line_h = max(1.0, cy1 - cy0)
            in_edge_band = (
                p.y0 >= cy0 + 0.42 * line_h or p.y1 <= cy0 + 0.58 * line_h
            )
            slim_edge_punct = (
                in_edge_band
                and p.w <= max(6.0, 0.45 * ref_h)
                and p.h <= max(9.0, 0.65 * ref_h)
            )
            if not slim_edge_punct and (
                p.h > max(6.5, 0.48 * ref_h) or p.w > max(6.5, 0.52 * ref_h)
            ):
                continue
            v_pad = max(5.0, 0.45 * ref_h)
            if p.y0 < cy0 - v_pad or p.y1 > cy1 + v_pad:
                continue
            dx = max(0.0, p.x0 - cx1, cx0 - p.x1)
            if dx <= max(8.0, 0.90 * ref_h) and dx < best_dx:
                best_dx = dx
                best_idx = idx
        if best_idx >= 0:
            clusters[best_idx].append(p)
            st = stats[best_idx]
            st[0] = min(st[0], p.y0)
            st[1] = min(st[1], p.x0)
            st[2] = max(st[2], p.y1)
            st[3] = max(st[3], p.x1)
        elif p.h >= 6:
            unattached.append(p)
    _ = unattached

    # Estimate typical page glyph height to reject oversized decorative emblems relative to body text.
    body_hs = [
        float(np.median([g.h for g in cl if not g.is_punct]))
        for cl in clusters
        if sum(1 for g in cl if not g.is_punct) >= 4
    ]
    page_med_h = float(np.median(body_hs)) if body_hs else 18.0

    lines: list[_TextLine] = []
    for cl in clusters:
        reg_cl = [g for g in cl if not g.is_punct]
        if not reg_cl:
            continue
        bbox, lmask = _build_line_mask(cl)
        lx0, ly0, lx1, ly1 = bbox
        lw = lx1 - lx0
        lh = ly1 - ly0
        if lh < 5 or lw < 6:
            continue
        # Reject isolated single thin bar/shape noise unless it truly has multi-stem word rhythm
        # (prevents photo ripples, sun glints, letter 'O' holes, rounded card corners, and icons).
        if len(reg_cl) == 1:
            if lw < max(14, int(0.65 * lh)) or lh > 0.14 * h:
                continue
            # A single unbroken blob wider than 3.5x its height is a horizontal streak/ripple, not words.
            if lw > 3.5 * max(1, lh):
                continue
            if lw >= 24 and lh >= 24 and float(lmask.mean()) > 0.55:
                continue
            max_trans = 0
            for frac in (0.35, 0.50, 0.65):
                ry = min(lh - 1, max(0, int(lh * frac)))
                row_b = lmask[ry]
                max_trans = max(max_trans, int(np.count_nonzero(row_b[1:] != row_b[:-1])))
            if max_trans < 6:
                continue
        # Reject large square geometric icon badges / decorative circular emblems relative to body scale.
        if (
            len(reg_cl) <= 3
            and lw >= 40
            and 0.72 <= (lw / float(max(1, lh))) <= 1.38
            and (lh >= 0.10 * h or lh >= max(40, int(2.2 * page_med_h)))
        ):
            continue
        # Reject wild glyph-height variance typical of natural foliage/photo textures.
        hs = np.array([g.h for g in reg_cl], dtype=np.float64)
        med_h = float(np.percentile(hs, 80)) if hs.size >= 4 else float(np.median(hs))
        if len(reg_cl) >= 4:
            p25, p75 = float(np.percentile(hs, 25)), float(np.percentile(hs, 75))
            if med_h > 0 and (p75 - p25) / med_h > 0.95:
                continue

        # Ensure genuine contrast and horizontal ink rhythm (not a solid rectangle).
        if lmask.size == 0:
            continue
        ink_frac = float(lmask.mean())
        if ink_frac > 0.88 or ink_frac < 0.04:
            continue
        fg_rgb, bg_rgb, bg_std = _compute_local_glyph_colors(rgb, lmask, ly0, lx0)
        # Single-CC counter holes inside thick letters (e.g. 'O'/'D') show extreme outer-ring std.
        if len(reg_cl) == 1 and bg_std > 22.0:
            continue
        fg_lum = 0.299 * fg_rgb[0] + 0.587 * fg_rgb[1] + 0.114 * fg_rgb[2]
        bg_lum = 0.299 * bg_rgb[0] + 0.587 * bg_rgb[1] + 0.114 * bg_rgb[2]
        delta_rgb = math.sqrt(sum((a - b) ** 2 for a, b in zip(fg_rgb, bg_rgb)))
        delta_lum = abs(fg_lum - bg_lum)
        # Reject sparse low-contrast rounded card corners / border arc pairs.
        if len(reg_cl) <= 2 and ink_frac < 0.12 and delta_lum < 65.0:
            continue
        if delta_rgb < 34.0 and delta_lum < 28.0:
            continue
        if max(delta_lum, delta_rgb * 0.6) > 0 and (
            bg_std > 0.42 * max(delta_lum, delta_rgb * 0.6) and bg_std > 12.0
        ):
            continue

        # Resolve true polarity from actual foreground vs background luminance.
        eff_pol = polarity
        if delta_lum >= 12.0:
            eff_pol = "light_on_dark" if fg_lum > bg_lum else "dark_on_light"

        lines.append(
            _TextLine(
                y0=ly0,
                x0=lx0,
                y1=ly1,
                x1=lx1,
                glyphs=cl,
                polarity=eff_pol,
                mask=lmask,
                mask_offset=(lx0, ly0),
                median_glyph_h=med_h,
                fg_color=fg_rgb,
                bg_color=bg_rgb,
                bg_ring_std=bg_std,
            )
        )
    return lines


def _assign_columns(lines: list[_TextLine], canvas_w: int) -> None:
    """Assign ``column_id`` across text lines using persistent horizontal overlap."""
    if not lines:
        return
    # Merge lines whose x-intervals substantially overlap into column bands.
    spans = sorted([(ln.x0, ln.x1, i) for i, ln in enumerate(lines)])
    # Detect vertical whitespace gutters using coverage projection of body-like lines.
    occ = np.zeros(canvas_w, dtype=np.int32)
    med_h = float(np.median([ln.y1 - ln.y0 for ln in lines]))
    body_lines = [ln for ln in lines if (ln.y1 - ln.y0) <= max(28.0, 1.8 * med_h)]
    src = body_lines if len(body_lines) >= 2 else lines
    for ln in src:
        occ[max(0, ln.x0) : min(canvas_w, ln.x1)] += 1

    # Ignore outer margins; find internal zero-coverage gutters wide enough to separate columns.
    nz = np.flatnonzero(occ > 0)
    if nz.size == 0:
        return
    min_x, max_x = int(nz[0]), int(nz[-1]) + 1
    min_gutter = max(14, int(1.1 * med_h))
    col_ranges: list[tuple[int, int]] = []
    cur_start: int | None = None
    zero_run = 0
    for x in range(min_x, max_x):
        if occ[x] > 0:
            if cur_start is None:
                cur_start = x
            zero_run = 0
        else:
            if cur_start is not None:
                zero_run += 1
                if zero_run >= min_gutter:
                    col_ranges.append((cur_start, x - zero_run + 1))
                    cur_start = None
                    zero_run = 0
    if cur_start is not None:
        col_ranges.append((cur_start, max_x))

    if len(col_ranges) <= 1:
        for ln in lines:
            ln.column_id = 0
        return

    spanning_id = len(col_ranges)
    for ln in lines:
        hits = [
            ci
            for ci, (cx0, cx1) in enumerate(col_ranges)
            if min(ln.x1, cx1) - max(ln.x0, cx0) > 4
        ]
        if len(hits) == 1:
            ln.column_id = hits[0]
        elif len(hits) > 1:
            # Spanning headline across multiple columns gets its own bucket.
            ln.column_id = spanning_id
        else:
            lcx = 0.5 * (ln.x0 + ln.x1)
            ln.column_id = min(
                range(len(col_ranges)),
                key=lambda ci: abs(lcx - 0.5 * (col_ranges[ci][0] + col_ranges[ci][1])),
            )
    _ = spans


def _has_gap_divider_or_band_jump(
    rgb: np.ndarray,
    prev_ln: _TextLine,
    cur_ln: _TextLine,
) -> bool:
    """Detect a horizontal rule or abrupt background change between two lines."""
    if cur_ln.y0 <= prev_ln.y1 + 2:
        return False
    fg_dist = math.sqrt(sum((a - b) ** 2 for a, b in zip(prev_ln.fg_color, cur_ln.fg_color)))
    if fg_dist > 45.0:
        return True
    bg_dist = math.sqrt(sum((a - b) ** 2 for a, b in zip(prev_ln.bg_color, cur_ln.bg_color)))
    if bg_dist > 44.0:
        return True

    gx0 = max(0, min(prev_ln.x0, cur_ln.x0))
    gx1 = min(rgb.shape[1], max(prev_ln.x1, cur_ln.x1))
    gy0 = max(0, prev_ln.y1 + 1)
    gy1 = min(rgb.shape[0], cur_ln.y0 - 1)
    if gy1 <= gy0 or gx1 - gx0 < 20:
        return False
    strip = rgb[gy0:gy1, gx0:gx1].astype(np.float64)
    bg_arr = np.array(prev_ln.bg_color, dtype=np.float64)
    diff = np.linalg.norm(strip - bg_arr[None, None, :], axis=-1)
    # A solid horizontal divider line spans a large fraction of the block width.
    if float((diff > 40.0).mean(axis=1).max()) > 0.55:
        return True
    return False


def _cluster_lines_into_paragraphs(
    rgb: np.ndarray,
    lines: list[_TextLine],
) -> list[list[_TextLine]]:
    """Group consecutive lines sharing column, polarity, margin, and leading."""
    if not lines:
        return []
    ordered = sorted(lines, key=lambda ln: (ln.column_id, ln.y0, ln.x0))
    groups: list[list[_TextLine]] = []

    for ln in ordered:
        best_idx = -1
        best_gap = 1e9
        lh = float(ln.y1 - ln.y0)
        for gi in range(len(groups) - 1, -1, -1):
            grp = groups[gi]
            prev = grp[-1]
            if prev.column_id != ln.column_id or prev.polarity != ln.polarity:
                continue
            ph = float(prev.y1 - prev.y0)
            ref_h = 0.5 * (ph + lh)
            ratio = min(ph, lh) / max(1.0, max(ph, lh))
            if ratio < 0.65:
                continue

            gap_y = float(ln.y0 - prev.y1)
            if gap_y < -0.25 * ref_h or gap_y > 1.45 * ref_h:
                continue

            # Horizontal margin/center consistency (supports first-line indent).
            tol = max(12.0, 0.85 * ref_h)
            left_ok = abs(ln.x0 - prev.x0) <= tol
            right_ok = abs(ln.x1 - prev.x1) <= tol
            prev_cx = 0.5 * (prev.x0 + prev.x1)
            cur_cx = 0.5 * (ln.x0 + ln.x1)
            center_ok = abs(cur_cx - prev_cx) <= tol
            indent_ok = (
                len(grp) == 1
                and 0.0 < (prev.x0 - ln.x0) <= 2.8 * ref_h
                and abs(prev.x1 - ln.x1) <= max(24.0, 2.2 * ref_h)
            )
            if not (left_ok or right_ok or center_ok or indent_ok):
                continue

            # Do not merge lines whose horizontal spans are completely disjoint.
            if min(ln.x1, prev.x1) - max(ln.x0, prev.x0) < -0.5 * ref_h:
                continue

            if _has_gap_divider_or_band_jump(rgb, prev, ln):
                continue

            if gap_y < best_gap:
                best_gap = gap_y
                best_idx = gi
                break

        if best_idx >= 0:
            groups[best_idx].append(ln)
        else:
            groups.append([ln])

    # Split multi-paragraph editorial columns where an internal vertical gap jumps >1.35x median leading gap.
    split_groups: list[list[_TextLine]] = []
    for grp in groups:
        grp_s = sorted(grp, key=lambda ln: ln.y0)
        if len(grp_s) < 3:
            split_groups.append(grp_s)
            continue
        gaps = [float(grp_s[i + 1].y0 - grp_s[i].y1) for i in range(len(grp_s) - 1)]
        pos_gaps = [g for g in gaps if g > 0.0]
        if not pos_gaps:
            split_groups.append(grp_s)
            continue
        med_gap = float(np.median(pos_gaps))
        ref_h = float(np.median([ln.y1 - ln.y0 for ln in grp_s]))
        cur: list[_TextLine] = [grp_s[0]]
        for i, gap_val in enumerate(gaps):
            if med_gap >= 2.0 and gap_val >= max(0.55 * ref_h, 1.35 * med_gap) and gap_val >= med_gap + 5.0:
                split_groups.append(cur)
                cur = [grp_s[i + 1]]
            else:
                cur.append(grp_s[i + 1])
        if cur:
            split_groups.append(cur)
    return split_groups


# ── Raster Typography & Effect Detection ─────────────────────────────────────


def _detect_outline_and_shadow(
    rgb: np.ndarray,
    full_mask: np.ndarray,
    fg_color: tuple[int, int, int],
    bg_color: tuple[int, int, int],
    offset_x: int,
    offset_y: int,
) -> tuple[bool, tuple[int, int, int] | None, int, bool, tuple[int, int], tuple[int, int, int] | None, tuple[int, int, int]]:
    """Detect symmetric stroke outline, directional drop shadow, and true outer bg."""
    h, w, _ = rgb.shape
    pad = 8
    mh, mw = full_mask.shape
    py0 = max(0, offset_y - pad)
    px0 = max(0, offset_x - pad)
    py1 = min(h, offset_y + mh + pad)
    px1 = min(w, offset_x + mw + pad)
    crop = rgb[py0:py1, px0:px1].astype(np.float64)

    pm = np.zeros((py1 - py0, px1 - px0), dtype=bool)
    oy = offset_y - py0
    ox = offset_x - px0
    pm[oy : oy + mh, ox : ox + mw] = full_mask

    # Sample background further out so a 1-3px outline does not contaminate bg_color.
    d1 = _dilate_bool_2d(pm, 1)
    d2 = _dilate_bool_2d(pm, 2)
    d3 = _dilate_bool_2d(pm, 3)
    d5 = _dilate_bool_2d(pm, 5)
    d7 = _dilate_bool_2d(pm, 7)

    far_ring = d7 & (~d5)
    if not np.any(far_ring):
        far_ring = d5 & (~d3)
    eff_bg = np.median(crop[far_ring], axis=0) if np.any(far_ring) else np.array(bg_color, dtype=np.float64)
    fg_arr = np.array(fg_color, dtype=np.float64)

    has_outline = False
    outline_color: tuple[int, int, int] | None = None
    outline_width = 0

    ring1 = d1 & (~pm)
    if np.any(ring1) and int(ring1.sum()) >= 12:
        r1_vals = crop[ring1]
        dist_bg = np.linalg.norm(r1_vals - eff_bg[None, :], axis=-1)
        dist_fg = np.linalg.norm(r1_vals - fg_arr[None, :], axis=-1)
        out_cand = (dist_bg >= 40.0) & (dist_fg >= 40.0)
        frac1 = float(out_cand.mean())

        # Verify symmetry across all 4 directions (top/bottom/left/right) so drop shadows
        # are not misclassified as outlines.
        sh_up = np.zeros_like(pm)
        sh_dn = np.zeros_like(pm)
        sh_lt = np.zeros_like(pm)
        sh_rt = np.zeros_like(pm)
        sh_up[:-1, :] = pm[1:, :]
        sh_dn[1:, :] = pm[:-1, :]
        sh_lt[:, :-1] = pm[:, 1:]
        sh_rt[:, 1:] = pm[:, :-1]
        side_fracs = []
        for s_m in (sh_up & ~pm, sh_dn & ~pm, sh_lt & ~pm, sh_rt & ~pm):
            if np.any(s_m):
                sv = crop[s_m]
                db = np.linalg.norm(sv - eff_bg[None, :], axis=-1)
                df = np.linalg.norm(sv - fg_arr[None, :], axis=-1)
                side_fracs.append(float(((db >= 38.0) & (df >= 38.0)).mean()))
        if frac1 >= 0.45 and len(side_fracs) == 4 and min(side_fracs) >= 0.35:
            has_outline = True
            ol_med = np.median(r1_vals[out_cand], axis=0)
            outline_color = tuple(int(np.clip(round(v), 0, 255)) for v in ol_med)
            outline_width = 1
            for rad, ring_r in ((2, d2 & ~d1), (3, d3 & ~d2)):
                if np.any(ring_r):
                    rv = crop[ring_r]
                    d_ol = np.linalg.norm(rv - ol_med[None, :], axis=-1)
                    d_bg_r = np.linalg.norm(rv - eff_bg[None, :], axis=-1)
                    if float(((d_ol <= 36.0) & (d_bg_r >= 32.0)).mean()) >= 0.40:
                        outline_width = rad
                    else:
                        break

    # Directional drop-shadow check (only when not an outline, or check shifted past outline).
    has_shadow = False
    shadow_offset = (0, 0)
    shadow_color: tuple[int, int, int] | None = None
    eff_bg_lum = float(eff_bg.mean())
    base_m = _dilate_bool_2d(pm, outline_width) if has_outline else pm
    best_sh_score = 0.0
    ch, cw = pm.shape
    for dx, dy in ((2, 2), (3, 3), (2, 1), (1, 2), (1, 1), (3, 2), (2, 3), (0, 2), (2, 0)):
        # Positive shift mask inside crop.
        pos = np.zeros_like(base_m)
        neg = np.zeros_like(base_m)
        sy0, sy1 = max(0, dy), min(ch, ch + dy)
        sx0, sx1 = max(0, dx), min(cw, cw + dx)
        src_y0, src_y1 = sy0 - dy, sy1 - dy
        src_x0, src_x1 = sx0 - dx, sx1 - dx
        if sy1 > sy0 and sx1 > sx0:
            pos[sy0:sy1, sx0:sx1] = base_m[src_y0:src_y1, src_x0:src_x1]
        ny0, ny1 = max(0, -dy), min(ch, ch - dy)
        nx0, nx1 = max(0, -dx), min(cw, cw - dx)
        ns_y0, ns_y1 = ny0 + dy, ny1 + dy
        ns_x0, ns_x1 = nx0 + dx, nx1 + dx
        if ny1 > ny0 and nx1 > nx0:
            neg[ny0:ny1, nx0:nx1] = base_m[ns_y0:ns_y1, ns_x0:ns_x1]

        pos_only = pos & (~base_m)
        neg_only = neg & (~base_m)
        if int(pos_only.sum()) < 10 or int(neg_only.sum()) < 10:
            continue
        pos_vals = crop[pos_only]
        neg_vals = crop[neg_only]
        pos_lum = pos_vals.mean(axis=-1)
        neg_lum_med = float(np.median(neg_vals.mean(axis=-1)))
        darker_frac = float((pos_lum <= eff_bg_lum - 18.0).mean())
        asym = neg_lum_med - float(np.median(pos_lum))
        if darker_frac >= 0.42 and asym >= 16.0:
            score = darker_frac * asym
            if score > best_sh_score:
                best_sh_score = score
                has_shadow = True
                shadow_offset = (dx, dy)
                sh_med = np.median(pos_vals[pos_lum <= eff_bg_lum - 12.0], axis=0)
                shadow_color = tuple(int(np.clip(round(v), 0, 255)) for v in sh_med)

    eff_bg_t = tuple(int(np.clip(round(v), 0, 255)) for v in eff_bg)
    return (
        has_outline,
        outline_color,
        outline_width,
        has_shadow,
        shadow_offset,
        shadow_color,
        eff_bg_t,
    )


def _measure_bold_and_serif_stats(
    line_masks: list[np.ndarray],
    est_font_px: float,
) -> tuple[bool, bool, float, int]:
    """Estimate bold stroke density and vertical-stem serif bracket score."""
    stroke_ratios: list[float] = []
    hits = 0.0
    dbl_hits = 0
    total = 0
    for lm in line_masks:
        lh, lw = lm.shape
        if lh < 8 or lw < 10:
            continue
        area = int(lm.sum())
        if area < 12:
            continue
        eroded = _erode4_bool_2d(lm)
        perim = int((lm & (~eroded)).sum())
        if perim > 0:
            est_stroke = (2.0 * area) / float(perim)
            stroke_ratios.append(est_stroke / float(max(8, lh)))

        if lh < 10:
            continue
        col_any = lm.any(axis=0)
        d = np.diff(np.pad(col_any.astype(np.int8), (1, 1)))
        for s_raw, e_raw in zip(np.flatnonzero(d == 1), np.flatnonzero(d == -1)):
            g = lm[:, int(s_raw) : int(e_raw)]
            rows = np.flatnonzero(g.any(axis=1))
            if rows.size < 10:
                continue
            g = g[int(rows[0]) : int(rows[-1]) + 1]
            gh, gw = g.shape
            m0 = int(gh * 0.30)
            m1 = max(m0 + 1, int(gh * 0.70))
            mid = g[m0:m1]
            col_mid = mid.mean(axis=0)
            band = max(1, int(round(gh * 0.14)))
            bot_band = g[max(0, gh - band) : gh]
            top_band = g[0:band]
            sm = (col_mid >= 0.75).astype(np.int8)
            sd = np.diff(np.pad(sm, (1, 1)))
            pad_s = max(2, min(4, int(round(gh * 0.14))))
            for xs_r, xe_r in zip(np.flatnonzero(sd == 1), np.flatnonzero(sd == -1)):
                xs, xe = int(xs_r), int(xe_r)
                if (xe - xs) > max(4, int(gh * 0.34)):
                    continue
                lx0 = max(0, xs - pad_s)
                rx1 = min(gw, xe + pad_s)
                if xs - lx0 == 0 and rx1 - xe == 0:
                    continue
                l_mid = float(mid[:, lx0:xs].mean()) if xs > lx0 else 1.0
                r_mid = float(mid[:, xe:rx1].mean()) if rx1 > xe else 1.0
                if l_mid >= 0.20 and r_mid >= 0.20:
                    continue
                l_bot = float(bot_band[:, lx0:xs].max()) if xs > lx0 else 0.0
                r_bot = float(bot_band[:, xe:rx1].max()) if rx1 > xe else 0.0
                l_top = float(top_band[:, lx0:xs].max()) if xs > lx0 else 0.0
                r_top = float(top_band[:, xe:rx1].max()) if rx1 > xe else 0.0
                foot_l = l_mid < 0.20 and (l_bot > 0.5 or l_top > 0.5)
                foot_r = r_mid < 0.20 and (r_bot > 0.5 or r_top > 0.5)
                total += 1
                if foot_l and foot_r:
                    hits += 1.0
                    dbl_hits += 1
                elif foot_l or foot_r:
                    hits += 0.15

    med_sr = float(np.median(stroke_ratios)) if stroke_ratios else 0.0
    if est_font_px >= 24.0:
        is_bold = med_sr >= 0.144
    elif est_font_px >= 16.5:
        is_bold = med_sr >= 0.162
    else:
        is_bold = med_sr >= 0.180

    serif_ratio = hits / float(max(1, total))
    dbl_ratio = dbl_hits / float(max(1, total))
    is_serif = (total >= 4 and serif_ratio >= 0.36) or (total >= 2 and dbl_ratio >= 0.75)
    return is_bold, is_serif, serif_ratio, total


def _detect_bold_and_serif(
    line_masks: list[np.ndarray],
    est_font_px: float = 18.0,
) -> tuple[bool, bool]:
    """Estimate bold stroke density and serif terminal brackets from line glyph masks."""
    is_bold, is_serif, _, _ = _measure_bold_and_serif_stats(line_masks, est_font_px)
    return is_bold, is_serif


def _detect_alignment(
    line_bboxes: list[tuple[int, int, int, int]],
    canvas_w: int,
) -> str:
    """Infer ``left``, ``center``, or ``right`` alignment for a text block."""
    if len(line_bboxes) >= 2:
        ls = np.array([b[0] for b in line_bboxes], dtype=np.float64)
        rs = np.array([b[2] for b in line_bboxes], dtype=np.float64)
        cs = 0.5 * (ls + rs)
        std_l = float(np.std(ls))
        std_r = float(np.std(rs))
        std_c = float(np.std(cs))
        tol = max(8.0, 0.025 * canvas_w)
        if std_c <= tol and std_c < 0.60 * min(std_l, std_r):
            return "center"
        if std_r <= tol and std_r < 0.60 * std_l:
            return "right"
        return "left"

    x0, _, x1, _ = line_bboxes[0]
    bcx = 0.5 * (x0 + x1)
    if (
        abs(bcx - 0.5 * canvas_w) <= max(12.0, 0.04 * canvas_w)
        and x0 > 0.10 * canvas_w
        and (canvas_w - x1) > 0.10 * canvas_w
    ):
        return "center"
    if x0 > 0.55 * canvas_w and (canvas_w - x1) < 0.12 * canvas_w:
        return "right"
    return "left"


# ── Grounding Pipeline ───────────────────────────────────────────────────────


def _extract_raw_lines(rgb: np.ndarray) -> list[_TextLine]:
    """Run dual-polarity integral-image Sauvola + chromatic text extraction."""
    h, w, _ = rgb.shape
    if h < 12 or w < 12:
        return []

    gray = 0.299 * rgb[:, :, 0] + 0.587 * rgb[:, :, 1] + 0.114 * rgb[:, :, 2]
    win = max(15, min(61, (min(h, w) // 24) | 1))
    mean_g, std_g = _box_mean_std(gray, win)
    sigma_bg = _estimate_noise_sigma(gray)
    min_delta = max(16.0, min(58.0, 2.8 * sigma_bg))

    # Dual-polarity Sauvola thresholds.
    k = 0.20
    t_dark = mean_g * (1.0 + k * (std_g / 128.0 - 1.0))
    dark_mask = (gray < t_dark) & ((mean_g - gray) > min_delta)

    t_light = 255.0 - (255.0 - mean_g) * (1.0 + k * (std_g / 128.0 - 1.0))
    light_mask = (gray > t_light) & ((gray - mean_g) > min_delta)

    dark_glyphs = _extract_glyph_candidates(dark_mask, h, w, "dark_on_light")
    light_glyphs = _extract_glyph_candidates(light_mask, h, w, "light_on_dark")

    lines = _cluster_glyphs_into_lines(rgb, dark_glyphs, "dark_on_light")
    lines.extend(_cluster_glyphs_into_lines(rgb, light_glyphs, "light_on_dark"))

    # Chromatic text pass for colored headings/links with weak luminance contrast.
    mean_rgb = _box_mean_rgb(rgb, win)
    chroma_dist = np.sqrt(
        np.sum((rgb.astype(np.float64) - mean_rgb) ** 2, axis=-1)
    )
    chroma_thresh = max(48.0, 3.4 * sigma_bg)
    chroma_mask = (chroma_dist > chroma_thresh) & (~dark_mask) & (~light_mask)
    if np.any(chroma_mask):
        c_glyphs = _extract_glyph_candidates(chroma_mask, h, w, "dark_on_light")
        c_lines = _cluster_glyphs_into_lines(rgb, c_glyphs, "dark_on_light")
        for cl in c_lines:
            # Skip chromatic fragments already overlapping an existing line.
            overlapped = False
            for ex in lines:
                ix = max(0, min(cl.x1, ex.x1) - max(cl.x0, ex.x0))
                iy = max(0, min(cl.y1, ex.y1) - max(cl.y0, ex.y0))
                inter = ix * iy
                area = max(1, (cl.x1 - cl.x0) * (cl.y1 - cl.y0))
                if inter / float(area) >= 0.45:
                    overlapped = True
                    break
            if not overlapped:
                lines.append(cl)

    return lines


def _dedupe_overlapping_blocks(blocks: list[UniversalTextBlock]) -> list[UniversalTextBlock]:
    """Suppress hollow outline shells or duplicate opposite-polarity wraps."""
    if len(blocks) <= 1:
        return blocks
    ranked = sorted(
        blocks,
        key=lambda b: (
            1 if b.glyph_count >= 2 else 0,
            1 if (b.has_outline and b.glyph_count >= 2) else 0,
            b.glyph_count,
            (b.bbox[2] - b.bbox[0]) * (b.bbox[3] - b.bbox[1]),
        ),
        reverse=True,
    )
    kept: list[UniversalTextBlock] = []
    for cand in ranked:
        cx0, cy0, cx1, cy1 = cand.bbox
        c_area = max(1, (cx1 - cx0) * (cy1 - cy0))
        drop = False
        for ex in kept:
            ex0, ey0, ex1, ey1 = ex.bbox
            e_area = max(1, (ex1 - ex0) * (ey1 - ey0))
            ix = max(0, min(cx1, ex1) - max(cx0, ex0))
            iy = max(0, min(cy1, ey1) - max(cy0, ey0))
            inter = ix * iy
            if inter == 0:
                continue
            iou = inter / float(c_area + e_area - inter)
            cov = inter / float(min(c_area, e_area))
            if iou >= 0.50 or cov >= 0.72:
                drop = True
                break
        if not drop:
            kept.append(cand)
    return sorted(kept, key=lambda b: (b.column_id, b.bbox[1], b.bbox[0]))


def _assign_sibling_groups(blocks: list[UniversalTextBlock]) -> None:
    """Assign shared ``group_id`` to blocks sharing role, column, polarity, and scale."""
    gid = 0
    for b in blocks:
        b.group_id = ""
    for i, b in enumerate(blocks):
        if b.group_id:
            continue
        name = f"g{gid}"
        gid += 1
        b.group_id = name
        for j in range(i + 1, len(blocks)):
            o = blocks[j]
            if o.group_id:
                continue
            if (
                o.column_id != b.column_id
                or o.polarity != b.polarity
                or o.is_ui_control != b.is_ui_control
                or o.has_outline != b.has_outline
            ):
                continue
            ratio = min(b.estimated_font_px, o.estimated_font_px) / max(
                1.0, max(b.estimated_font_px, o.estimated_font_px)
            )
            if ratio >= 0.75:
                o.group_id = name


def is_text_bearing_diagram(img: np.ndarray | Image.Image) -> bool:
    """Deterministic gate for Option 1A hybrid PDFs and embedded Office/EPUB images.

    Returns ``True`` for text-bearing diagrams, charts, tables, screenshots,
    infographics, and scanned pages. Returns ``False`` for pure photographs,
    portraits, smooth/gradient-only backgrounds, noise patches, and tiny icons
    or logos so those assets remain bit-exact.
    """
    rgb, _, _ = _to_rgb_and_alpha(img)
    h, w = rgb.shape[:2]
    if w < 100 or h < 64 or (w * h) < 12000:
        return False

    # Downsample very large inputs purely for fast structural gating.
    max_side = max(h, w)
    if max_side > 1400:
        scale = 1400.0 / float(max_side)
        rgb_s = np.asarray(
            Image.fromarray(rgb).resize(
                (max(100, int(w * scale)), max(64, int(h * scale))),
                resample=Image.Resampling.BILINEAR,
            ),
            dtype=np.uint8,
        )
    else:
        rgb_s = rgb

    hs, ws = rgb_s.shape[:2]
    h_grad = np.abs(np.diff(rgb_s.astype(np.int16), axis=1)).max(axis=2)
    v_grad = np.abs(np.diff(rgb_s.astype(np.int16), axis=0)).max(axis=2)
    flat_frac = 0.5 * (float((h_grad <= 3).mean()) + float((v_grad <= 3).mean()))

    # Quantized palette concentration (12-bit color bins sampled on a coarse stride).
    stride = max(1, min(hs, ws) // 160)
    sampled = rgb_s[::stride, ::stride] >> 4
    packed = (
        (sampled[:, :, 0].astype(np.int32) << 8)
        | (sampled[:, :, 1].astype(np.int32) << 4)
        | sampled[:, :, 2].astype(np.int32)
    )
    _, counts = np.unique(packed, return_counts=True)
    if counts.size > 0:
        top_k = np.sort(counts)[-8:]
        top8_frac = float(top_k.sum()) / float(max(1, packed.size))
    else:
        top8_frac = 0.0

    # Check pure flat / pure smooth gradient with zero text edges early.
    if float(h_grad.max()) < 22 and float(v_grad.max()) < 22:
        return False

    lines = _extract_raw_lines(rgb_s)
    if not lines:
        return False

    # Validate line crispness relative to local background variance.
    crisp_lines: list[_TextLine] = []
    for ln in lines:
        fg_lum = 0.299 * ln.fg_color[0] + 0.587 * ln.fg_color[1] + 0.114 * ln.fg_color[2]
        bg_lum = 0.299 * ln.bg_color[0] + 0.587 * ln.bg_color[1] + 0.114 * ln.bg_color[2]
        delta_lum = abs(fg_lum - bg_lum)
        delta_rgb = math.sqrt(sum((a - b) ** 2 for a, b in zip(ln.fg_color, ln.bg_color)))
        if max(delta_lum, delta_rgb * 0.7) < 42.0:
            continue
        if ln.bg_ring_std > 0.35 * max(delta_lum, delta_rgb * 0.7):
            continue
        crisp_lines.append(ln)

    if not crisp_lines:
        return False

    has_axes = _has_rectilinear_axes_or_boxes(rgb_s)
    total_glyphs = sum(len([g for g in ln.glyphs if not g.is_punct]) for ln in crisp_lines)

    # Strongly photographic scenes (rich continuous palette + very low flat fraction)
    # require strict multi-line crisp graphic typography evidence.
    if flat_frac < 0.30 and top8_frac < 0.40 and not has_axes:
        if len(crisp_lines) < 2:
            return False
        avg_glyphs = total_glyphs / float(len(crisp_lines))
        strict_ok = all(
            ln.bg_ring_std
            <= 0.22
            * max(
                abs(
                    (0.299 * ln.fg_color[0] + 0.587 * ln.fg_color[1] + 0.114 * ln.fg_color[2])
                    - (0.299 * ln.bg_color[0] + 0.587 * ln.bg_color[1] + 0.114 * ln.bg_color[2])
                ),
                1.0,
            )
            for ln in crisp_lines
        )
        return avg_glyphs >= 3.5 and strict_ok

    if len(crisp_lines) >= 2:
        return True
    return len(crisp_lines) == 1 and has_axes and total_glyphs >= 4


def ground_universal_raster(
    image: np.ndarray | Image.Image,
    *,
    max_blocks: int = 200,
) -> list[UniversalTextBlock]:
    """Ground multi-line text blocks with polarity, typography, and effects."""
    rgb, _, _ = _to_rgb_and_alpha(image)
    h, w = rgb.shape[:2]
    lines = _extract_raw_lines(rgb)
    if not lines:
        return []

    _assign_columns(lines, w)
    para_groups = _cluster_lines_into_paragraphs(rgb, lines)

    is_ui_page = _classify._has_structured_ui_or_diagram(rgb)
    ui_control_boxes: list[tuple[int, int, int, int]] = []
    if is_ui_page:
        try:
            from infitrans.engine import facts as _facts  # noqa: PLC0415

            bg = _facts.page_background(rgb)
            bands = _facts.colour_bands(rgb, bg)
            for btn in _facts.solid_buttons(rgb, bg, bands):
                ui_control_boxes.append(
                    (int(btn["x0"]), int(btn["y0"]), int(btn["x1"]), int(btn["y1"]))
                )
        except Exception:
            pass

    blocks: list[UniversalTextBlock] = []
    serif_stats: dict[int, tuple[float, int]] = {}
    for idx, grp in enumerate(para_groups):
        grp_sorted = sorted(grp, key=lambda ln: ln.y0)
        bx0 = min(ln.x0 for ln in grp_sorted)
        by0 = min(ln.y0 for ln in grp_sorted)
        bx1 = max(ln.x1 for ln in grp_sorted)
        by1 = max(ln.y1 for ln in grp_sorted)

        block_mask = np.zeros((by1 - by0, bx1 - bx0), dtype=bool)
        line_bboxes: list[tuple[int, int, int, int]] = []
        line_masks: list[np.ndarray] = []
        for ln in grp_sorted:
            ox = ln.mask_offset[0] - bx0
            oy = ln.mask_offset[1] - by0
            lh_m, lw_m = ln.mask.shape
            block_mask[oy : oy + lh_m, ox : ox + lw_m] |= ln.mask
            line_bboxes.append((ln.x0, ln.y0, ln.x1, ln.y1))
            line_masks.append(ln.mask)

        # Use non-descender cap/ascender height (median_glyph_h = p80 regular glyph height)
        # so headings lacking p/g/y descenders never measure smaller than body prose.
        med_cap_h = float(np.median([ln.median_glyph_h for ln in grp_sorted]))
        med_line_h = float(np.median([b[3] - b[1] for b in line_bboxes]))
        if len(line_bboxes) >= 2:
            leadings = [
                float(line_bboxes[k + 1][1] - line_bboxes[k][1])
                for k in range(len(line_bboxes) - 1)
            ]
            line_height_px = max(med_line_h * 1.05, float(np.median(leadings)))
        else:
            line_height_px = med_line_h * 1.22

        fg_med = tuple(
            int(round(float(np.median([ln.fg_color[c] for ln in grp_sorted]))))
            for c in range(3)
        )
        bg_med = tuple(
            int(round(float(np.median([ln.bg_color[c] for ln in grp_sorted]))))
            for c in range(3)
        )
        (
            has_outline,
            outline_color,
            outline_width,
            has_shadow,
            shadow_offset,
            shadow_color,
            eff_bg,
        ) = _detect_outline_and_shadow(rgb, block_mask, fg_med, bg_med, bx0, by0)
        glyph_count = sum(
            len([g for g in ln.glyphs if not g.is_punct]) for ln in grp_sorted
        )
        bg_ring_std = float(np.mean([ln.bg_ring_std for ln in grp_sorted]))
        # Drop letter counter-holes (e.g. inside O/B/A/9/4/8): their interior matches the true
        # outer background beyond the glyph stroke, while their immediate ring is the glyph itself.
        fg_eff_bg_dist = math.sqrt(sum((a - b) ** 2 for a, b in zip(fg_med, eff_bg)))
        if has_outline and (
            fg_eff_bg_dist < 30.0 or (bg_ring_std > 25.0 and glyph_count <= 4)
        ):
            continue
        est_font_px = max(8.0, med_cap_h * 1.32)
        is_bold, is_serif, s_ratio, s_total = _measure_bold_and_serif_stats(
            line_masks, est_font_px
        )
        alignment = _detect_alignment(line_bboxes, w)

        cx = 0.5 * (bx0 + bx1)
        cy = 0.5 * (by0 + by1)
        is_ui_ctrl = any(
            ux0 <= cx <= ux1 and uy0 <= cy <= uy1
            for ux0, uy0, ux1, uy1 in ui_control_boxes
        )

        serif_stats[idx] = (s_ratio, s_total)
        blocks.append(
            UniversalTextBlock(
                id=idx,
                bbox=(bx0, by0, bx1, by1),
                line_bboxes=line_bboxes,
                mask=block_mask,
                mask_offset=(bx0, by0),
                polarity=grp_sorted[0].polarity,
                fg_color=fg_med,
                bg_color=eff_bg,
                has_outline=has_outline,
                outline_color=outline_color,
                outline_width=outline_width,
                has_shadow=has_shadow,
                shadow_offset=shadow_offset,
                shadow_color=shadow_color,
                is_serif=is_serif,
                is_bold=is_bold,
                alignment=alignment,
                estimated_font_px=est_font_px,
                line_height_px=line_height_px,
                column_id=grp_sorted[0].column_id,
                glyph_count=glyph_count,
                bg_ring_std=bg_ring_std,
                is_ui_control=is_ui_ctrl,
                confidence=min(1.0, 0.55 + 0.04 * min(glyph_count, 11)),
            )
        )

    blocks = _dedupe_overlapping_blocks(blocks)
    # On homogeneous serif pages (>=75% of substantive blocks vote serif), propagate serif
    # to small/italic sibling blocks on the same page whose stem ratio >= 0.48.
    major_blocks = [b for b in blocks if serif_stats.get(b.id, (0.0, 0))[1] >= 10]
    if len(major_blocks) >= 2:
        serif_votes = sum(1 for b in major_blocks if b.is_serif)
        if serif_votes / float(len(major_blocks)) >= 0.75:
            for b in blocks:
                sr_val, sr_tot = serif_stats.get(b.id, (0.0, 0))
                if not b.is_serif and (sr_tot == 0 or sr_val >= 0.25):
                    b.is_serif = True
    if len(blocks) > max_blocks:
        blocks = sorted(
            blocks,
            key=lambda b: (b.glyph_count, (b.bbox[2] - b.bbox[0]) * (b.bbox[3] - b.bbox[1])),
            reverse=True,
        )[:max_blocks]
        blocks.sort(key=lambda b: (b.column_id, b.bbox[1], b.bbox[0]))

    for new_id, b in enumerate(blocks):
        b.id = new_id
    _assign_sibling_groups(blocks)
    return blocks


# ── Font Loading & 5-Step Fitting ────────────────────────────────────────────


def _resolve_pil_font(
    size_px: int,
    *,
    lang: str = "vi",
    is_serif: bool = False,
    is_bold: bool = False,
    font_resolver: Callable[..., str] | None = None,
) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Resolve a TrueType font honoring caller resolver and script/style bucket."""
    sz = max(7, int(round(size_px)))
    norm_lang = (lang or "en").strip().lower()

    if font_resolver is not None:
        try:
            path = font_resolver(norm_lang, is_serif=is_serif, is_bold=is_bold)
        except TypeError:
            path = font_resolver(norm_lang)
        if path and os.path.isfile(path):
            try:
                return ImageFont.truetype(path, sz)
            except Exception:
                pass

    if norm_lang.startswith(("ja", "zh", "ko")):
        buckets = ("cjk", "sans")
    else:
        buckets = ("serif", "sans") if is_serif else ("sans", "serif")

    for bucket in buckets:
        candidates = _font_metrics._BUCKET_CANDIDATES.get((bucket, is_bold), ())
        for fdir in _font_metrics._FONT_DIRS:
            if not os.path.isdir(fdir):
                continue
            for fname in candidates:
                full = os.path.join(fdir, fname)
                if os.path.isfile(full):
                    try:
                        return ImageFont.truetype(full, sz)
                    except Exception:
                        continue
    return ImageFont.load_default()


_SYMBOL_FALLBACK_MAP: dict[str, str] = {
    "\u203b": "*",   # ※
    "\u25cf": "\u2022",  # ● -> •
    "\u25cb": "o",   # ○
    "\u25c6": "*",   # ◆
    "\u25c7": "*",   # ◇
    "\u25a0": "-",   # ■
    "\u25a1": "-",   # □
    "\u25b2": "^",   # ▲
    "\u25b3": "^",   # △
    "\u2605": "*",   # ★
    "\u2606": "*",   # ☆
    **{chr(0x2460 + i): f"({i + 1})" for i in range(20)},  # ①..⑳
}

_EXTRA_SYMBOL_FONT_CANDIDATES: tuple[str, ...] = (
    "Arial Unicode.ttf",
    "Apple Symbols.ttf",
    "DejaVuSans.ttf",
    "NotoSansSymbols2-Regular.ttf",
    "NotoSansSymbols-Regular.ttf",
    "LiberationSans-Regular.ttf",
    "seguisym.ttf",
)


@lru_cache(maxsize=32)
def _cached_pymupdf_font(path: str) -> Any | None:
    try:
        import pymupdf  # noqa: PLC0415

        return pymupdf.Font(fontfile=path)
    except Exception:
        return None


@lru_cache(maxsize=64)
def _cached_pil_font(path: str, size_px: int) -> ImageFont.FreeTypeFont | None:
    try:
        return ImageFont.truetype(path, max(7, int(round(size_px))))
    except Exception:
        return None


@lru_cache(maxsize=2)
def _symbol_fallback_paths(is_bold: bool) -> tuple[str, ...]:
    names = list(_font_metrics._BUCKET_CANDIDATES.get(("cjk", is_bold), ()))
    for extra in _EXTRA_SYMBOL_FONT_CANDIDATES:
        if extra not in names:
            names.append(extra)
    found: list[str] = []
    seen: set[str] = set()
    for fname in names:
        for fdir in _font_metrics._FONT_DIRS:
            if not os.path.isdir(fdir):
                continue
            full = os.path.join(fdir, fname)
            if full not in seen and os.path.isfile(full):
                seen.add(full)
                found.append(full)
    return tuple(found)


def _font_has_glyph(font_path: str | None, ch: str) -> bool:
    if not font_path or ch.isspace() or ord(ch) < 32:
        return True
    pf = _cached_pymupdf_font(font_path)
    if pf is None:
        return True
    try:
        return bool(pf.has_glyph(ord(ch)))
    except Exception:
        return True


def _split_font_runs(
    text: str,
    primary_font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    *,
    is_bold: bool = False,
) -> list[tuple[str, ImageFont.FreeTypeFont | ImageFont.ImageFont]]:
    """Split text into font runs using fallback fonts (or safe ASCII) for missing glyphs."""
    if not text:
        return [("", primary_font)]
    prim_path = getattr(primary_font, "path", None)
    if not prim_path or not isinstance(prim_path, str):
        return [(text, primary_font)]
    if all(_font_has_glyph(prim_path, ch) for ch in text):
        return [(text, primary_font)]

    sz = max(7, int(round(float(getattr(primary_font, "size", 16)))))
    fb_paths = _symbol_fallback_paths(is_bold)
    runs: list[tuple[str, ImageFont.FreeTypeFont | ImageFont.ImageFont]] = []

    def _push(piece: str, fnt: ImageFont.FreeTypeFont | ImageFont.ImageFont) -> None:
        if not piece:
            return
        if runs and runs[-1][1] is fnt:
            runs[-1] = (runs[-1][0] + piece, fnt)
        else:
            runs.append((piece, fnt))

    for ch in text:
        if _font_has_glyph(prim_path, ch):
            _push(ch, primary_font)
            continue
        chosen_font: ImageFont.FreeTypeFont | None = None
        for fpath in fb_paths:
            if fpath == prim_path:
                continue
            if _font_has_glyph(fpath, ch):
                cand = _cached_pil_font(fpath, sz)
                if cand is not None:
                    chosen_font = cand
                    break
        if chosen_font is not None:
            _push(ch, chosen_font)
        else:
            repl = _SYMBOL_FALLBACK_MAP.get(ch, ch)
            _push(repl, primary_font)
    return runs or [(text, primary_font)]


def _text_run_width(
    text: str,
    primary_font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    *,
    is_bold: bool = False,
) -> float:
    runs = _split_font_runs(text, primary_font, is_bold=is_bold)
    return sum(float(rf.getlength(rtxt)) for rtxt, rf in runs)


def _draw_text_runs(
    draw: ImageDraw.ImageDraw,
    x: float,
    y: float,
    runs: list[tuple[str, ImageFont.FreeTypeFont | ImageFont.ImageFont]],
    *,
    primary_font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    fill: tuple[int, int, int, int],
    stroke_width: int = 0,
    stroke_fill: tuple[int, int, int, int] | None = None,
) -> None:
    """Draw multi-font runs baseline-aligned to ``primary_font``."""
    try:
        prim_ascent = float(primary_font.getmetrics()[0])
    except Exception:
        prim_ascent = 0.0
    cur_x = x
    for rtxt, rf in runs:
        if not rtxt:
            continue
        dy = 0.0
        if rf is not primary_font and prim_ascent > 0.0:
            try:
                dy = prim_ascent - float(rf.getmetrics()[0])
            except Exception:
                dy = 0.0
        kwargs: dict[str, Any] = {"font": rf, "fill": fill}
        if stroke_width > 0 and stroke_fill is not None:
            kwargs["stroke_width"] = stroke_width
            kwargs["stroke_fill"] = stroke_fill
        draw.text((cur_x, y + dy), rtxt, **kwargs)
        cur_x += float(rf.getlength(rtxt))


def _wrap_text_to_width(
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
    *,
    is_bold: bool = False,
) -> list[str]:
    """Word-wrap text cleanly to fit within ``max_width`` pixels (handles CJK & Latin)."""
    def _w(s: str) -> float:
        return _text_run_width(s, font, is_bold=is_bold)

    paragraphs = (text or "").splitlines() or [""]
    lines: list[str] = []
    for para in paragraphs:
        stripped = para.strip()
        if not stripped:
            lines.append("")
            continue
        words = stripped.split()
        if len(words) == 1 and _w(stripped) > max_width:
            # Hard-break ultra-long tokens/CJK strings by character.
            cur = ""
            for ch in stripped:
                cand = cur + ch
                if cur and _w(cand) > max_width:
                    lines.append(cur)
                    cur = ch
                else:
                    cur = cand
            if cur:
                lines.append(cur)
            continue
        cur = words[0]
        for w_tok in words[1:]:
            cand = f"{cur} {w_tok}"
            if _w(cand) <= max_width:
                cur = cand
            else:
                lines.append(cur)
                if _w(w_tok) <= max_width:
                    cur = w_tok
                else:
                    frag = ""
                    for ch in w_tok:
                        fc = frag + ch
                        if frag and _w(fc) > max_width:
                            lines.append(frag)
                            frag = ch
                        else:
                            frag = fc
                    cur = frag
        if cur:
            lines.append(cur)
    return lines or [text]


def _measure_lines_block(
    lines: list[str],
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    leading_ratio: float,
    size_px: float,
) -> tuple[float, float]:
    """Return ``(max_line_width, total_height)`` for wrapped lines."""
    max_w = max((float(font.getlength(ln)) for ln in lines), default=0.0)
    line_step = size_px * leading_ratio
    total_h = size_px + max(0, len(lines) - 1) * line_step
    return max_w, total_h


def _available_horizontal_slack(
    block: UniversalTextBlock,
    all_blocks: list[UniversalTextBlock],
    canvas_w: int,
    *,
    rgb: np.ndarray | None = None,
) -> tuple[int, int]:
    """Compute non-colliding ``(left_slack_px, right_slack_px)`` around a block.

    When ``rgb`` is provided, also scans horizontally across the block's vertical
    band for coherent non-background graphic obstacles (emblems, icons, chart bars,
    vertical borders, photo insets) while remaining resilient to smooth gradients
    and aged-paper grain.
    """
    x0, y0, x1, y1 = block.bbox
    max_left = max(0, x0 - 6)
    max_right = max(0, canvas_w - 6 - x1)
    for other in all_blocks:
        if other.id == block.id:
            continue
        ox0, oy0, ox1, oy1 = other.bbox
        if oy1 <= y0 or oy0 >= y1:
            continue
        if ox1 <= x0:
            max_left = min(max_left, max(0, x0 - ox1 - 6))
        elif ox0 >= x1:
            max_right = min(max_right, max(0, ox0 - x1 - 6))

    if rgb is not None and block.bg_ring_std <= 22.0:
        h, w, _ = rgb.shape
        bh = max(1, y1 - y0)
        sy0 = max(0, y0 - min(6, max(2, int(round(bh * 0.18)))))
        sy1 = min(h, y1 + min(6, max(2, int(round(bh * 0.18)))))
        if sy1 - sy0 >= 4:
            bg_arr = np.array(block.bg_color, dtype=np.float64)
            dist_thr = max(36.0, 3.8 * block.bg_ring_std)
            min_obs = max(3, int(round(bh * 0.09)))
            obs_gap = max(10, min(24, int(round(block.estimated_font_px * 0.45))))

            # Right scan.
            if max_right > 0:
                rx_start = min(w, x1 + 5)
                rx_end = min(w, x1 + max_right + 1)
                if rx_end > rx_start:
                    ref_col = np.broadcast_to(bg_arr, (sy1 - sy0, 3)).copy()
                    seeded = False
                    for x in range(rx_start, rx_end):
                        col = rgb[sy0:sy1, x].astype(np.float64)
                        if not seeded:
                            d0 = np.linalg.norm(col - bg_arr[None, :], axis=-1)
                            if int((d0 > dist_thr).sum()) < min_obs:
                                ref_col = col
                                seeded = True
                                continue
                            max_right = min(max_right, max(0, x - obs_gap - x1))
                            break
                        d = np.linalg.norm(col - ref_col, axis=-1)
                        if int((d > dist_thr).sum()) >= min_obs:
                            max_right = min(max_right, max(0, x - obs_gap - x1))
                            break
                        if float(np.median(d)) < 18.0:
                            ref_col = 0.90 * ref_col + 0.10 * col

            # Left scan.
            if max_left > 0:
                lx_start = max(-1, x0 - 6)
                lx_end = max(-1, x0 - max_left - 2)
                if lx_start > lx_end:
                    ref_col = np.broadcast_to(bg_arr, (sy1 - sy0, 3)).copy()
                    seeded = False
                    for x in range(lx_start, lx_end, -1):
                        col = rgb[sy0:sy1, x].astype(np.float64)
                        if not seeded:
                            d0 = np.linalg.norm(col - bg_arr[None, :], axis=-1)
                            if int((d0 > dist_thr).sum()) < min_obs:
                                ref_col = col
                                seeded = True
                                continue
                            max_left = min(max_left, max(0, x0 - (x + 1 + obs_gap)))
                            break
                        d = np.linalg.norm(col - ref_col, axis=-1)
                        if int((d > dist_thr).sum()) >= min_obs:
                            max_left = min(max_left, max(0, x0 - (x + 1 + obs_gap)))
                            break
                        if float(np.median(d)) < 18.0:
                            ref_col = 0.90 * ref_col + 0.10 * col

    return max_left, max_right


def _available_vertical_slack(
    block: UniversalTextBlock,
    all_blocks: list[UniversalTextBlock],
    canvas_h: int,
    *,
    rgb: np.ndarray | None = None,
) -> int:
    """Compute safe extra downward height before hitting another block, rule, or edge."""
    x0, y0, x1, y1 = block.bbox
    slack = max(0, canvas_h - 6 - y1)
    for other in all_blocks:
        if other.id == block.id:
            continue
        ox0, oy0, ox1, oy1 = other.bbox
        if ox1 <= x0 or ox0 >= x1:
            continue
        if oy0 >= y1:
            slack = min(slack, max(0, oy0 - y1 - 4))

    if rgb is not None and block.bg_ring_std <= 22.0 and (x1 - x0) >= 24 and slack > 4:
        h, w, _ = rgb.shape
        sx0, sx1 = max(0, x0), min(w, x1)
        bg_arr = np.array(block.bg_color, dtype=np.float64)
        dist_thr = max(36.0, 3.8 * block.bg_ring_std)
        ry_start = min(h, y1 + 4)
        ry_end = min(h, y1 + slack + 1)
        if sx1 > sx0 and ry_end > ry_start:
            ref_row = np.broadcast_to(bg_arr, (sx1 - sx0, 3)).copy()
            seeded = False
            for y in range(ry_start, ry_end):
                row = rgb[y, sx0:sx1].astype(np.float64)
                if not seeded:
                    d0 = np.linalg.norm(row - bg_arr[None, :], axis=-1)
                    if float((d0 > dist_thr).mean()) < 0.50:
                        ref_row = row
                        seeded = True
                        continue
                    slack = min(slack, max(0, y - 6 - y1))
                    break
                d = np.linalg.norm(row - ref_row, axis=-1)
                if float((d > dist_thr).mean()) >= 0.50:
                    slack = min(slack, max(0, y - 6 - y1))
                    break
                if float(np.median(d)) < 18.0:
                    ref_row = 0.90 * ref_row + 0.10 * row

    return slack


def _detect_container_bounds(
    rgb: np.ndarray,
    block: UniversalTextBlock,
) -> tuple[int, int, int, int] | None:
    """Detect enclosing filled button/pill/bordered box interior bounds around a block."""
    h, w, _ = rgb.shape
    x0, y0, x1, y1 = block.bbox
    bh = max(1, y1 - y0)
    bw = max(1, x1 - x0)
    bg_arr = np.array(block.bg_color, dtype=np.float64)
    # Only enforce tight container clamping when background differs cleanly (button/card/box).
    if block.bg_ring_std > 18.0:
        return None

    def _is_edge_row(y: int, sx0: int, sx1: int) -> bool:
        row = rgb[y, sx0:sx1].astype(np.float64)
        return float((np.linalg.norm(row - bg_arr[None, :], axis=-1) > 36.0).mean()) >= 0.65

    def _is_edge_col(x: int, sy0: int, sy1: int) -> bool:
        col = rgb[sy0:sy1, x].astype(np.float64)
        return float((np.linalg.norm(col - bg_arr[None, :], axis=-1) > 36.0).mean()) >= 0.65

    sx0, sx1 = max(0, x0), min(w, x1)
    sy0, sy1 = max(0, y0), min(h, y1)
    max_vy = max(24, min(140, int(bh * 3.0)))
    max_vx = max(32, min(220, int(bw * 1.2)))

    top = None
    for y in range(max(0, y0 - 2), max(-1, y0 - max_vy), -1):
        if _is_edge_row(y, sx0, sx1):
            top = y + 1
            break
    bot = None
    for y in range(min(h - 1, y1 + 2), min(h, y1 + max_vy)):
        if _is_edge_row(y, sx0, sx1):
            bot = y
            break
    left = None
    for x in range(max(0, x0 - 2), max(-1, x0 - max_vx), -1):
        if _is_edge_col(x, sy0, sy1):
            left = x + 1
            break
    right = None
    for x in range(min(w - 1, x1 + 2), min(w, x1 + max_vx)):
        if _is_edge_col(x, sy0, sy1):
            right = x
            break

    # Require at least top+bottom or left+right enclosure to avoid clipping open canvas prose.
    if top is None and bot is None and left is None and right is None:
        return None
    if (top is None or bot is None) and (left is None or right is None):
        return None
    return (
        left if left is not None else 0,
        top if top is not None else 0,
        right if right is not None else w,
        bot if bot is not None else h,
    )


@dataclass
class _FittedLayout:
    block_id: int
    box: tuple[int, int, int, int]
    lines: list[str]
    font_px: int
    leading_ratio: float
    fit_step: int
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont
    clipped: bool = False


def _fit_block_5_steps(
    block: UniversalTextBlock,
    text: str,
    all_blocks: list[UniversalTextBlock],
    canvas_w: int,
    canvas_h: int,
    *,
    lang: str,
    font_resolver: Callable[..., str] | None,
    target_box: tuple[int, int, int, int] | None = None,
    forced_font_px: int | None = None,
    container_box: tuple[int, int, int, int] | None = None,
    rgb: np.ndarray | None = None,
) -> _FittedLayout:
    """5-step progressive fitting inside block box without truncating content."""
    bx0, by0, bx1, by1 = target_box if target_box is not None else block.bbox
    bw = max(12, bx1 - bx0)
    bh = max(10, by1 - by0)
    orig_px = max(9, int(round(forced_font_px if forced_font_px is not None else block.estimated_font_px)))
    base_leading = max(1.12, min(1.45, block.line_height_px / max(1.0, block.estimated_font_px)))
    orig_line_cnt = max(1, len(block.line_bboxes))

    def _has_diacritic_headroom(rise: float) -> bool:
        if rise <= 0.0:
            return True
        if container_box is not None:
            return (by0 - rise) >= container_box[1] + 2
        if (by0 - rise) < 2.0:
            return False
        for other in all_blocks:
            if other.id == block.id:
                continue
            ox0, oy0, ox1, oy1 = other.bbox
            if ox1 <= bx0 or ox0 >= bx1:
                continue
            if oy1 <= by0 and (by0 - oy1) < rise + 3.0:
                return False
        return True

    def _measure_ink_wh(
        wrapped: list[str],
        fnt: ImageFont.FreeTypeFont | ImageFont.ImageFont,
        leading: float,
        sz: float,
    ) -> tuple[float, float]:
        mw = max((_text_run_width(ln, fnt, is_bold=block.is_bold) for ln in wrapped), default=0.0)
        line_step = sz * leading
        try:
            fb0 = fnt.getbbox(wrapped[0])
            fb_last = fnt.getbbox(wrapped[-1])
            mh = float(fb_last[3] - fb0[1]) + max(0, len(wrapped) - 1) * line_step
        except Exception:
            mh = sz + max(0, len(wrapped) - 1) * line_step
        return mw, mh

    def _single_line_cap_fits(
        wrapped: list[str],
        fnt: ImageFont.FreeTypeFont | ImageFont.ImageFont,
        avail_h: int,
    ) -> bool:
        if orig_line_cnt != 1 or len(wrapped) != 1:
            return False
        try:
            fb = fnt.getbbox(wrapped[0])
            cap = fnt.getbbox("H")
            cap_h = float(max(fb[3], cap[3]) - cap[1])
            diacritic_rise = max(0.0, float(cap[1] - fb[1]))
            return (
                cap_h <= avail_h + 1.5
                and diacritic_rise <= max(4.0, 0.35 * max(1.0, float(cap[3] - cap[1])))
                and _has_diacritic_headroom(diacritic_rise)
            )
        except Exception:
            return False

    def _try_fit(sz: int, avail_w: int, avail_h: int, leading: float) -> tuple[bool, list[str]]:
        fnt = _resolve_pil_font(
            sz,
            lang=lang,
            is_serif=block.is_serif,
            is_bold=block.is_bold,
            font_resolver=font_resolver,
        )
        wrapped = _wrap_text_to_width(text, fnt, avail_w, is_bold=block.is_bold)
        mw, mh = _measure_ink_wh(wrapped, fnt, leading, float(sz))
        h_ok = (mh <= avail_h + 1.5) or _single_line_cap_fits(wrapped, fnt, avail_h)
        return (mw <= avail_w + 1.0 and h_ok), wrapped

    # Step 1: natural size inside original bbox.
    f0 = _resolve_pil_font(
        orig_px,
        lang=lang,
        is_serif=block.is_serif,
        is_bold=block.is_bold,
        font_resolver=font_resolver,
    )
    ok, lines1 = _try_fit(orig_px, bw, bh, base_leading)
    if ok and len(lines1) <= orig_line_cnt:
        return _FittedLayout(block.id, (bx0, by0, bx1, by1), lines1, orig_px, base_leading, 1, f0)

    # Step 2: borrow safe non-colliding horizontal slack clamped to enclosing button/card & graphic obstacles.
    l_slack, r_slack = _available_horizontal_slack(block, all_blocks, canvas_w, rgb=rgb)
    extra_cap = max(16, int(round(bw * 0.34)))
    if container_box is not None:
        cx0, cy0, cx1, cy1 = container_box
        pad_x = max(6, min(14, int(round((cx1 - cx0) * 0.04))))
        l_slack = min(l_slack, max(0, bx0 - (cx0 + pad_x)))
        r_slack = min(r_slack, max(0, (cx1 - pad_x) - bx1))
        if (cx1 - cx0) <= int(bw * 1.9):
            extra_cap = max(extra_cap, (cx1 - cx0) - bw)
    if block.alignment == "center":
        sym = min(l_slack, r_slack, extra_cap // 2)
        exp_box = (bx0 - sym, by0, bx1 + sym, by1)
    elif block.alignment == "right":
        dl = min(l_slack, extra_cap)
        exp_box = (bx0 - dl, by0, bx1, by1)
    else:
        dr = min(r_slack, extra_cap)
        exp_box = (bx0, by0, bx1 + dr, by1)

    ew = max(bw, exp_box[2] - exp_box[0])
    ok, lines2 = _try_fit(orig_px, ew, bh, base_leading)
    if ok and len(lines2) <= orig_line_cnt:
        return _FittedLayout(block.id, exp_box, lines2, orig_px, base_leading, 2, f0)

    # Step 3: wrap onto extra line(s) strictly clamped against neighbor blocks, horizontal rules, & container edges.
    v_slack = _available_vertical_slack(block, all_blocks, canvas_h, rgb=rgb)
    top_y = by0
    if container_box is not None:
        cx0, cy0, cx1, cy1 = container_box
        pad_y = max(4, min(10, int(round((cy1 - cy0) * 0.14))))
        v_slack = min(v_slack, max(0, (cy1 - pad_y) - by1))
        if block.alignment == "center" and (cy1 - cy0) <= int(bh * 3.0):
            top_y = max(cy0 + pad_y, by0 - min(max(0, by0 - (cy0 + pad_y)), int(round(bh * 0.45))))
    extra_h = min(v_slack, max(int(round(orig_px * 1.2)), int(round(bh * 0.55))))
    exp_box_v = (exp_box[0], top_y, exp_box[2], by1 + extra_h)
    eh = max(bh, exp_box_v[3] - exp_box_v[1])
    ok, lines3 = _try_fit(orig_px, ew, eh, base_leading)
    if ok:
        return _FittedLayout(block.id, exp_box_v, lines3, orig_px, base_leading, 3, f0)

    # Step 4: progressive font size reduction down to legibility floor.
    min_px = max(8, int(round(orig_px * 0.56)))
    cur_px = orig_px - 1
    while cur_px >= min_px:
        ok, lines4 = _try_fit(cur_px, ew, eh, base_leading)
        if ok:
            f4 = _resolve_pil_font(
                cur_px,
                lang=lang,
                is_serif=block.is_serif,
                is_bold=block.is_bold,
                font_resolver=font_resolver,
            )
            return _FittedLayout(block.id, exp_box_v, lines4, cur_px, base_leading, 4, f4)
        cur_px -= 1

    # Step 5: tighter leading + fallback floor (never drop text silently; flag clipped if still tight).
    tight_leading = 1.08
    floor_px = max(8, min_px)
    while floor_px >= 7:
        ok, lines5 = _try_fit(floor_px, ew, eh, tight_leading)
        if ok or floor_px == 7:
            f5 = _resolve_pil_font(
                floor_px,
                lang=lang,
                is_serif=block.is_serif,
                is_bold=block.is_bold,
                font_resolver=font_resolver,
            )
            return _FittedLayout(
                block.id,
                exp_box_v,
                lines5,
                floor_px,
                tight_leading,
                5,
                f5,
                clipped=(not ok),
            )
        floor_px -= 1

    return _FittedLayout(block.id, exp_box_v, [text], 7, tight_leading, 5, f0, clipped=True)


# ── Layout Graph Integration (Fixed-Canvas vs Optional Elastic UI) ───────────


def _build_layout_graph(
    rgb: np.ndarray,
    blocks: list[UniversalTextBlock],
) -> tuple[bool, DTPGrid | None, ConstraintDAG, int]:
    """Connect compiler.py's ``DTPGrid``, ``ConstraintDAG``, and ``evaluate_row_wrap``."""
    dag = ConstraintDAG()
    is_ui = _classify._has_structured_ui_or_diagram(rgb)
    grid: DTPGrid | None = None
    row_wrap_count = 0

    if is_ui:
        try:
            grid = extract_dtp_grid(rgb)
        except Exception:
            grid = None

    # Sort blocks top-to-bottom for stack constraints; group same-band siblings.
    by_col: dict[int, list[UniversalTextBlock]] = {}
    for b in blocks:
        by_col.setdefault(b.column_id, []).append(b)
        dag.nodes.add(f"block_{b.id}")
    for col_blocks in by_col.values():
        ordered = sorted(col_blocks, key=lambda b: b.bbox[1])
        for i in range(len(ordered) - 1):
            gap = ordered[i + 1].bbox[1] - ordered[i].bbox[3]
            dag.add_constraint(
                f"block_{ordered[i].id}",
                f"block_{ordered[i + 1].id}",
                ConstraintType.VERTICAL_STACK,
                min_gap=max(0, gap),
            )

    # Check horizontal row wrap for same-row sibling UI blocks.
    rows: list[list[UniversalTextBlock]] = []
    for b in sorted(blocks, key=lambda blk: (blk.bbox[1], blk.bbox[0])):
        placed = False
        bcy = 0.5 * (b.bbox[1] + b.bbox[3])
        for r in rows:
            rcy = 0.5 * (r[0].bbox[1] + r[0].bbox[3])
            if abs(bcy - rcy) <= max(10.0, 0.5 * max(b.bbox[3] - b.bbox[1], r[0].bbox[3] - r[0].bbox[1])):
                r.append(b)
                placed = True
                break
        if not placed:
            rows.append([b])

    card_w = grid.column_width if (grid and grid.column_width > 0) else rgb.shape[1]
    for r in rows:
        if len(r) < 2:
            continue
        r.sort(key=lambda blk: blk.bbox[0])
        for i in range(len(r) - 1):
            dag.add_constraint(
                f"block_{r[i].id}",
                f"block_{r[i + 1].id}",
                ConstraintType.HORIZONTAL_FLOW,
                min_gap=max(0, r[i + 1].bbox[0] - r[i].bbox[2]),
            )
        if is_ui and evaluate_row_wrap(
            card_w,
            [b.bbox[2] - b.bbox[0] for b in r],
            delta_w=0,
            gutters=12,
        ):
            row_wrap_count += 1

    return is_ui, grid, dag, row_wrap_count


# ── Universal Pixel-Preserving Renderer ──────────────────────────────────────


def _normalize_translations(
    blocks: list[UniversalTextBlock],
    translations: dict[int, str] | list[str],
) -> dict[int, str]:
    """Normalize dict/list translation inputs into ``{block_id: text}``."""
    out: dict[int, str] = {}
    if isinstance(translations, dict):
        for b in blocks:
            val = translations.get(b.id)
            if isinstance(val, str) and val.strip():
                out[b.id] = val.strip()
    else:
        for b, val in zip(blocks, translations):
            if isinstance(val, str) and val.strip():
                out[b.id] = val.strip()
    return out


def render_universal_raster(
    image: np.ndarray | Image.Image,
    blocks: list[UniversalTextBlock],
    translations: dict[int, str] | list[str],
    *,
    lang: str = "vi",
    layout_mode: str = "publish",
    font_resolver: Callable[..., str] | None = None,
    allow_elastic_canvas: bool = False,
) -> tuple[Image.Image, dict[str, Any]]:
    """Inpaint source glyphs with 2D harmonic fill and typeset translated text.

    Strictly guarantees:
    - 100.0% pixel invariance outside the active text erase mask (inpainted base)
      and outside the union of erase + render masks (final output).
    - Fixed-canvas dimensions whenever ``allow_elastic_canvas=False`` (default)
      or the input is not structured UI (book scans, posters, slides, photos).
    """
    rgb, alpha, orig_mode = _to_rgb_and_alpha(image)
    h, w = rgb.shape[:2]
    trans_map = _normalize_translations(blocks, translations)
    active_blocks = [b for b in blocks if b.id in trans_map]

    is_ui, grid, dag, row_wraps = _build_layout_graph(rgb, blocks)
    if not active_blocks:
        base_img = (
            Image.fromarray(np.dstack([rgb, alpha]), mode="RGBA")
            if alpha is not None
            else Image.fromarray(rgb, mode="RGB")
        )
        return (
            base_img if orig_mode in ("RGB", "RGBA") else base_img.convert("RGB"),
            {
                "blocks_total": len(blocks),
                "blocks_rendered": 0,
                "clipped": 0,
                "erase_mask": np.zeros((h, w), dtype=bool),
                "text_mask": np.zeros((h, w), dtype=bool),
                "inpaint_method": "harmonic_2d",
                "pim_outside_erase_mask": 100.0,
                "pim_outside_text_mask": 100.0,
                "fixed_canvas": True,
                "elastic_seams_applied": 0,
                "is_structured_ui": is_ui,
                "constraint_dag_edges": len(dag._edges),
                "row_wraps": row_wraps,
                "layout_mode": layout_mode,
                "per_block": [],
            },
        )

    # 1. Build union erase mask (expanding cleanly over AA fringes, outlines, and shadows).
    m_erase = np.zeros((h, w), dtype=bool)
    for b in active_blocks:
        bx0, by0, bx1, by1 = b.bbox
        if b.mask is not None:
            ox, oy = b.mask_offset
            mh, mw = b.mask.shape
            local = np.zeros((h, w), dtype=bool)
            cy0, cy1 = max(0, oy), min(h, oy + mh)
            cx0, cx1 = max(0, ox), min(w, ox + mw)
            if cy1 > cy0 and cx1 > cx0:
                local[cy0:cy1, cx0:cx1] = b.mask[
                    cy0 - oy : cy1 - oy, cx0 - ox : cx1 - ox
                ]
        else:
            local = np.zeros((h, w), dtype=bool)
            local[max(0, by0) : min(h, by1), max(0, bx0) : min(w, bx1)] = True

        # Only dilate inside a tight component patch for speed on 4K images.
        if b.has_outline:
            dil_r = max(3, b.outline_width + 3)
        elif b.has_shadow:
            dil_r = 3
        else:
            dil_r = 2
        pad = dil_r + (max(abs(b.shadow_offset[0]), abs(b.shadow_offset[1])) + 2 if b.has_shadow else 0)
        py0 = max(0, by0 - pad)
        px0 = max(0, bx0 - pad)
        py1 = min(h, by1 + pad)
        px1 = min(w, bx1 + pad)
        patch = local[py0:py1, px0:px1]
        dil_patch = _dilate_bool_2d(patch, dil_r)
        if b.has_shadow:
            dx, dy = b.shadow_offset
            sh_src = _dilate_bool_2d(patch, 2)
            sh_dst = np.zeros_like(sh_src)
            ph, pw = sh_src.shape
            sy0, sy1 = max(0, dy), min(ph, ph + dy)
            sx0, sx1 = max(0, dx), min(pw, pw + dx)
            if sy1 > sy0 and sx1 > sx0:
                sh_dst[sy0:sy1, sx0:sx1] = sh_src[sy0 - dy : sy1 - dy, sx0 - dx : sx1 - dx]
            dil_patch |= sh_dst
        m_erase[py0:py1, px0:px1] |= dil_patch

    # 2. 2D harmonic gradient-aware inpainting with strict invariance outside m_erase.
    inpainted = inpaint_harmonic_2d(rgb, m_erase)
    pim_erase = 100.0 if np.array_equal(inpainted[~m_erase], rgb[~m_erase]) else 0.0

    # 3. Initial 5-step fit per block (clamped to enclosing button/card bounds) + sibling harmonization.
    container_boxes: dict[int, tuple[int, int, int, int] | None] = {
        b.id: _detect_container_bounds(rgb, b) for b in active_blocks
    }
    initial_fits: dict[int, _FittedLayout] = {}
    for b in active_blocks:
        initial_fits[b.id] = _fit_block_5_steps(
            b,
            trans_map[b.id],
            blocks,
            w,
            h,
            lang=lang,
            font_resolver=font_resolver,
            container_box=container_boxes[b.id],
            rgb=rgb,
        )

    groups: dict[str, list[UniversalTextBlock]] = {}
    for b in active_blocks:
        groups.setdefault(b.group_id, []).append(b)

    final_fits: dict[int, _FittedLayout] = dict(initial_fits)
    for grp_blocks in groups.values():
        if len(grp_blocks) < 2:
            continue
        sizes = [initial_fits[b.id].font_px for b in grp_blocks]
        min_sz = min(sizes)
        max_sz = max(sizes)
        if max_sz > min_sz and min_sz >= int(math.floor(max_sz * 0.72)):
            for b in grp_blocks:
                if initial_fits[b.id].font_px != min_sz:
                    final_fits[b.id] = _fit_block_5_steps(
                        b,
                        trans_map[b.id],
                        blocks,
                        w,
                        h,
                        lang=lang,
                        font_resolver=font_resolver,
                        forced_font_px=min_sz,
                        container_box=container_boxes[b.id],
                        rgb=rgb,
                    )

    # 4. Optional elastic canvas seams strictly for structured UI when explicitly enabled.
    seam_registry = SeamRegistry()
    elastic_applied = 0
    work_rgb = inpainted
    work_alpha = alpha.copy() if alpha is not None else None
    canvas_fixed = True

    if allow_elastic_canvas and is_ui:
        # Register vertical gutter seam only when a block overflows below its original box.
        pending_seams: list[tuple[int, int]] = []
        for b in active_blocks:
            fit = final_fits[b.id]
            fnt = fit.font
            _, req_h = _measure_lines_block(fit.lines, fnt, fit.leading_ratio, float(fit.font_px))
            extra_y = int(math.ceil(req_h - (fit.box[3] - fit.box[1])))
            if extra_y > 4:
                seam_y = min(h - 1, b.bbox[3] + 2)
                pending_seams.append((seam_y, min(extra_y, 80)))
        if pending_seams:
            for sy, dy in pending_seams:
                seam_registry.register_horizontal_gutter(sy, dy)
            work_rgb = seam_registry.apply(work_rgb)
            if work_alpha is not None:
                work_alpha = seam_registry.apply(work_alpha, bg_color=(255,))
            elastic_applied = len(pending_seams)
            canvas_fixed = False

    # 5. Render text (with outline & drop shadow) onto transparent RGBA overlay.
    wh, ww = work_rgb.shape[:2]
    overlay = Image.new("RGBA", (ww, wh), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    per_block_meta: list[dict[str, Any]] = []

    for b in active_blocks:
        fit = final_fits[b.id]
        bx0, by0, bx1, by1 = (
            seam_registry.map_bbox(fit.box) if elastic_applied else fit.box
        )
        bw = max(1, bx1 - bx0)
        bh = max(1, by1 - by0)
        line_step = float(fit.font_px) * fit.leading_ratio
        # Compensate Pillow FreeType top ascender padding so drawn ink matches visual bbox.
        ink_top_pad = 0.0
        ink_h = float(fit.font_px)
        if fit.lines:
            try:
                fb = fit.font.getbbox(fit.lines[0])
                ink_top_pad = float(fb[1])
                fb_last = fit.font.getbbox(fit.lines[-1])
                ink_h = max(
                    float(fb_last[3] - fb[1])
                    if len(fit.lines) == 1
                    else (float(fb_last[3]) - ink_top_pad + max(0, len(fit.lines) - 1) * line_step),
                    float(fit.font_px) * 0.7,
                )
            except Exception:
                ink_top_pad = 0.0
                ink_h = float(fit.font_px) + max(0, len(fit.lines) - 1) * line_step
        start_y = float(by0) + max(0.0, 0.5 * (bh - ink_h)) - ink_top_pad
        if len(fit.lines) == 1 and fit.lines:
            orig_b = seam_registry.map_bbox(b.bbox) if elastic_applied else b.bbox
            orig_by0, orig_by1 = float(orig_b[1]), float(orig_b[3])
            orig_bh = max(1.0, orig_by1 - orig_by0)
            cbox = container_boxes.get(b.id)
            if cbox is None:
                try:
                    fb = fit.font.getbbox(fit.lines[0])
                    cap = fit.font.getbbox("H")
                    cap_top = float(cap[1])
                    cap_h = max(1.0, float(cap[3] - cap[1]))
                    sy_cap = orig_by0 + 0.5 * (orig_bh - cap_h) - cap_top
                    # Keep rendered bottom strictly inside target box (above any rule) and top inside canvas.
                    if sy_cap + float(fb[3]) > float(by1):
                        sy_cap = float(by1) - float(fb[3])
                    if sy_cap + float(fb[1]) < 2.0:
                        sy_cap = 2.0 - float(fb[1])
                    start_y = sy_cap
                except Exception:
                    start_y = orig_by0 + max(0.0, 0.5 * (orig_bh - ink_h)) - ink_top_pad
            elif b.alignment == "left":
                try:
                    fb = fit.font.getbbox(fit.lines[0])
                    if start_y + float(fb[3]) > float(by1):
                        start_y = float(by1) - float(fb[3])
                except Exception:
                    pass
        elif b.alignment == "left" and len(fit.lines) > 1:
            start_y = float(by0) - ink_top_pad

        for li, ln_txt in enumerate(fit.lines):
            runs = _split_font_runs(ln_txt, fit.font, is_bold=b.is_bold)
            lw_px = sum(float(rf.getlength(rtxt)) for rtxt, rf in runs)
            if b.alignment == "center":
                tx = float(bx0) + 0.5 * (bw - lw_px)
            elif b.alignment == "right":
                tx = float(bx1) - lw_px
            else:
                tx = float(bx0)
            ty = start_y + li * line_step

            if b.has_shadow and b.shadow_color is not None:
                sx, sy = b.shadow_offset
                _draw_text_runs(
                    draw,
                    tx + sx,
                    ty + sy,
                    runs,
                    primary_font=fit.font,
                    fill=(*b.shadow_color, 210),
                )

            if b.has_outline and b.outline_color is not None and b.outline_width > 0:
                _draw_text_runs(
                    draw,
                    tx,
                    ty,
                    runs,
                    primary_font=fit.font,
                    fill=(*b.fg_color, 255),
                    stroke_width=b.outline_width,
                    stroke_fill=(*b.outline_color, 255),
                )
            else:
                _draw_text_runs(
                    draw,
                    tx,
                    ty,
                    runs,
                    primary_font=fit.font,
                    fill=(*b.fg_color, 255),
                )

        per_block_meta.append(
            {
                "id": b.id,
                "bbox": list(b.bbox),
                "target_bbox": [bx0, by0, bx1, by1],
                "group_id": b.group_id,
                "polarity": b.polarity,
                "alignment": b.alignment,
                "has_outline": b.has_outline,
                "has_shadow": b.has_shadow,
                "is_serif": b.is_serif,
                "is_bold": b.is_bold,
                "font_px": fit.font_px,
                "fit_step": fit.fit_step,
                "lines": len(fit.lines),
            }
        )

    ov_arr = np.asarray(overlay, dtype=np.uint8)
    m_render = ov_arr[:, :, 3] > 0
    out_rgb = work_rgb.copy()
    if np.any(m_render):
        a_f = (ov_arr[:, :, 3:4].astype(np.float32) / 255.0)[m_render]
        src_f = work_rgb[m_render].astype(np.float32)
        ov_f = ov_arr[:, :, :3][m_render].astype(np.float32)
        out_rgb[m_render] = np.clip(
            np.rint(ov_f * a_f + src_f * (1.0 - a_f)), 0.0, 255.0
        ).astype(np.uint8)

    if canvas_fixed:
        m_union = m_erase | m_render
        out_rgb[~m_union] = rgb[~m_union]
        pim_total = 100.0 if np.array_equal(out_rgb[~m_union], rgb[~m_union]) else 0.0
        m_text = m_union
    else:
        pim_total = pim_erase
        m_text = m_erase

    if work_alpha is not None:
        out_alpha = work_alpha.copy()
        if np.any(m_render):
            out_alpha[m_render] = np.maximum(out_alpha[m_render], ov_arr[:, :, 3][m_render])
        out_img = Image.fromarray(np.dstack([out_rgb, out_alpha]), mode="RGBA")
    else:
        out_img = Image.fromarray(out_rgb, mode="RGB")

    clipped_count = sum(1 for f in final_fits.values() if f.clipped)
    meta: dict[str, Any] = {
        "blocks_total": len(blocks),
        "blocks_rendered": len(active_blocks),
        "clipped": int(clipped_count),
        "erase_mask": m_erase,
        "text_mask": m_text,
        "inpaint_method": "harmonic_2d",
        "pim_outside_erase_mask": pim_erase,
        "pim_outside_text_mask": pim_total,
        "fixed_canvas": canvas_fixed,
        "elastic_seams_applied": elastic_applied,
        "is_structured_ui": is_ui,
        "dtp_grid": (
            {
                "baseline_rhythm": grid.baseline_rhythm,
                "column_width": grid.column_width,
                "margins": dict(grid.margins),
            }
            if grid is not None
            else None
        ),
        "constraint_dag_edges": len(dag._edges),
        "row_wraps": row_wraps,
        "layout_mode": layout_mode,
        "per_block": per_block_meta,
    }
    return out_img, meta


# ── Byte-Level Embedded Image Wrapper ────────────────────────────────────────


def translate_raster_bytes(
    data: bytes,
    *,
    translate_fn: Callable[
        [Image.Image, list[UniversalTextBlock], str, str],
        dict[int, str] | list[str],
    ],
    source_lang: str,
    target_lang: str,
    layout_mode: str = "publish",
    is_embedded: bool = False,
) -> tuple[bytes, dict[str, Any]]:
    """Translate text-bearing raster image bytes while keeping photos untouched.

    When ``is_embedded=True`` and ``is_text_bearing_diagram(img)`` is ``False``,
    returns the original ``data`` bytes verbatim with ``skipped=True``.

    ``translate_fn(image, blocks, source_lang, target_lang)`` receives the PIL
    image and grounded ``UniversalTextBlock`` list, and returns either
    ``dict[int, str]`` (keyed by ``block.id``) or ``list[str]``.
    """
    try:
        with Image.open(io.BytesIO(data)) as raw_im:
            fmt = (raw_im.format or "PNG").upper()
            pil_im = raw_im.copy()
    except Exception as exc:
        logger.debug("translate_raster_bytes skipped unreadable image: %s", exc)
        return data, {
            "skipped": True,
            "reason": f"unreadable_image: {exc}",
            "clipped": 0,
            "erase_mask": None,
            "text_mask": None,
            "pim_outside_text_mask": 100.0,
        }

    if is_embedded and not is_text_bearing_diagram(pil_im):
        rw, rh = pil_im.size
        return data, {
            "skipped": True,
            "reason": "non_text_embedded_image",
            "clipped": 0,
            "erase_mask": np.zeros((rh, rw), dtype=bool),
            "text_mask": np.zeros((rh, rw), dtype=bool),
            "pim_outside_text_mask": 100.0,
        }

    blocks = ground_universal_raster(pil_im)
    if not blocks:
        rw, rh = pil_im.size
        return data, {
            "skipped": True,
            "reason": "no_text_blocks",
            "clipped": 0,
            "erase_mask": np.zeros((rh, rw), dtype=bool),
            "text_mask": np.zeros((rh, rw), dtype=bool),
            "pim_outside_text_mask": 100.0,
        }

    translations = translate_fn(pil_im, blocks, source_lang, target_lang)
    rendered, meta = render_universal_raster(
        pil_im,
        blocks,
        translations,
        lang=target_lang,
        layout_mode=layout_mode,
        allow_elastic_canvas=False,
    )
    if meta.get("blocks_rendered", 0) == 0:
        return data, {
            **meta,
            "skipped": True,
            "reason": "empty_translations",
        }

    buf = io.BytesIO()
    if fmt in ("JPEG", "JPG"):
        rendered.convert("RGB").save(buf, format="JPEG", quality=95, subsampling=0)
    elif fmt == "WEBP":
        rendered.save(buf, format="WEBP", lossless=True)
    elif fmt == "TIFF":
        rendered.save(buf, format="TIFF")
    else:
        rendered.save(buf, format="PNG")
    meta["skipped"] = False
    meta["format"] = fmt
    return buf.getvalue(), meta
