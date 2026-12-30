"""Non-Text UI Component Classifier (Pure NumPy and Pillow).

Detects and segments static UI elements without OpenCV dependencies:
- White cards (WHITE_CARD)
- Shaded dropzones (SHADED_DROPZONE)
- Solid action buttons (BUTTON_CONTAINER)
- Hairline input fields (INPUT_FIELD)
- Radio button rings (RADIO_BUTTON)
- Checkbox boxes (CHECKBOX)
- Chrome and flow icons (ICON)
- Translatable text glyph runs (TEXT_GLYPH_RUN)
"""

from __future__ import annotations

import logging
from pathlib import Path
import numpy as np
from PIL import Image

from infitrans.engine.layout_preservation.models import (
    UIComponent,
    UIComponentType,
)
from infitrans.engine import facts

logger = logging.getLogger(__name__)


def _ensure_rgb_array(img: str | Path | Image.Image | np.ndarray) -> np.ndarray:
    """Convert input into uint8 HxWx3 NumPy array."""
    if isinstance(img, (str, Path)):
        with Image.open(img) as pil_img:
            return np.asarray(pil_img.convert("RGB"), dtype=np.uint8)
    if isinstance(img, Image.Image):
        return np.asarray(img.convert("RGB"), dtype=np.uint8)
    if isinstance(img, np.ndarray):
        arr = img
        if arr.dtype != np.uint8:
            arr = np.clip(arr, 0, 255).astype(np.uint8)
        if arr.ndim == 2:
            return np.stack([arr] * 3, axis=-1)
        if arr.ndim == 3:
            if arr.shape[2] == 4:
                return arr[:, :, :3]
            if arr.shape[2] == 3:
                return arr
            if arr.shape[2] == 1:
                return np.repeat(arr, 3, axis=-1)
    raise ValueError(f"Unsupported image type: {type(img)}")


def _get_connected_components(ink: np.ndarray) -> list[tuple[int, int, int, int, np.ndarray]]:
    """O(H*W) 8-connected component analysis on a 2D boolean mask using Row-Run DSU.

    Returns list of (x0, y0, x1, y1, sub_mask).
    """
    H, W = ink.shape
    if H == 0 or W == 0 or not ink.any():
        return []

    run_y: list[int] = []
    run_x0: list[int] = []
    run_x1: list[int] = []
    row_run_ranges: list[tuple[int, int]] = []

    padded = np.empty(W + 2, dtype=bool)
    padded[0] = False
    padded[-1] = False

    for y in range(H):
        row = ink[y]
        if not row.any():
            row_run_ranges.append((len(run_y), len(run_y)))
            continue
        padded[1:-1] = row
        diffs = np.flatnonzero(padded[1:] != padded[:-1])
        starts = diffs[0::2]
        ends = diffs[1::2]
        r_start = len(run_y)
        for s, e in zip(starts.tolist(), ends.tolist()):
            run_y.append(y)
            run_x0.append(s)
            run_x1.append(e)
        row_run_ranges.append((r_start, len(run_y)))

    num_runs = len(run_y)
    if num_runs == 0:
        return []

    parent = list(range(num_runs))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for y in range(1, H):
        p_start, p_end = row_run_ranges[y - 1]
        c_start, c_end = row_run_ranges[y]
        if p_start == p_end or c_start == c_end:
            continue
        pi = p_start
        ci = c_start
        while pi < p_end and ci < c_end:
            px0, px1 = run_x0[pi], run_x1[pi]
            cx0, cx1 = run_x0[ci], run_x1[ci]
            # 8-connectivity between half-open spans [px0, px1) and [cx0, cx1)
            if px0 <= cx1 and cx0 <= px1:
                ra = find(pi)
                rb = find(ci)
                if ra != rb:
                    if ra < rb:
                        parent[rb] = ra
                    else:
                        parent[ra] = rb
            if px1 < cx1:
                pi += 1
            else:
                ci += 1

    groups: dict[int, list[int]] = {}
    for idx in range(num_runs):
        root = find(idx)
        groups.setdefault(root, []).append(idx)

    comps: list[tuple[int, int, int, int, np.ndarray]] = []
    for run_indices in groups.values():
        x0 = min(run_x0[i] for i in run_indices)
        x1 = max(run_x1[i] for i in run_indices)
        y0 = min(run_y[i] for i in run_indices)
        y1 = max(run_y[i] for i in run_indices) + 1
        sub = np.zeros((y1 - y0, x1 - x0), dtype=bool)
        for i in run_indices:
            ry = run_y[i] - y0
            sub[ry, run_x0[i] - x0 : run_x1[i] - x0] = True
        comps.append((x0, y0, x1, y1, sub))
    return comps


def _dilate_bool_box(mask: np.ndarray, radius: int) -> np.ndarray:
    """Fast separable 2D boolean box dilation without OpenCV/SciPy."""
    if radius <= 0 or not mask.any():
        return mask.copy()
    H, W = mask.shape
    horiz = mask.copy()
    for d in range(1, radius + 1):
        if d < W:
            horiz[:, d:] |= mask[:, :-d]
            horiz[:, :-d] |= mask[:, d:]
    out = horiz.copy()
    for d in range(1, radius + 1):
        if d < H:
            out[d:, :] |= horiz[:-d, :]
            out[:-d, :] |= horiz[d:, :]
    return out


def _measure_card_x_span(
    arr: np.ndarray,
    cy0: int,
    cy1: int,
    default_span: tuple[int, int],
) -> tuple[int, int]:
    """Measure the true horizontal span [x0, x1) of a white card band [cy0, cy1)."""
    H, W = arr.shape[:2]
    y0 = max(0, min(H, cy0))
    y1 = max(y0, min(H, cy1))
    if y1 - y0 < 8:
        return default_span
    sub = arr[y0:y1]
    white_cols = (sub.min(axis=2) >= 250).mean(axis=0) >= 0.45
    if int(white_cols.sum()) < max(80, int(W * 0.25)):
        return default_span
    xs = np.flatnonzero(white_cols)
    return int(xs[0]), int(xs[-1]) + 1


def _detect_macro_input_fields(
    arr: np.ndarray,
    cards: list[tuple[int, int, int, int]],
    excluded_boxes: list[tuple[int, int, int, int]],
) -> list[tuple[int, int, int, int]]:
    """Detect closed 1-2px hairline rectangular input and textarea boxes inside cards."""
    H, W = arr.shape[:2]
    gray = arr.mean(axis=2)
    c_max = arr.max(axis=2).astype(int)
    c_min = arr.min(axis=2).astype(int)
    border_px = (c_max - c_min <= 22) & (gray >= 105) & (gray <= 236)

    found: list[tuple[int, int, int, int]] = []
    padded = np.empty(W + 2, dtype=bool)
    padded[0] = False
    padded[-1] = False

    for cx0, cy0, cx1, cy1 in cards:
        y_start = max(0, cy0 + 4)
        y_end = min(H, cy1 - 4)
        if y_end - y_start < 20:
            continue

        h_segs: list[tuple[int, int, int]] = []
        for y in range(y_start, y_end):
            row = border_px[y]
            if int(row[cx0:cx1].sum()) < 60:
                continue
            padded[1:-1] = False
            padded[1 + cx0 : 1 + cx1] = row[cx0:cx1]
            diffs = np.flatnonzero(padded[1:] != padded[:-1])
            for s, e in zip(diffs[0::2].tolist(), diffs[1::2].tolist()):
                if e - s >= 60 and (e - s) <= (cx1 - cx0 - 16):
                    h_segs.append((y, s, e))

        # Deduplicate adjacent rows belonging to 2px horizontal strokes
        dedup_segs: list[tuple[int, int, int]] = []
        for y, s, e in h_segs:
            if any(
                abs(y - py) <= 2 and abs(s - ps) <= 4 and abs(e - pe) <= 4
                for py, ps, pe in dedup_segs
            ):
                continue
            dedup_segs.append((y, s, e))

        used_idx: set[int] = set()
        for i in range(len(dedup_segs)):
            if i in used_idx:
                continue
            yt, st, et = dedup_segs[i]
            for j in range(i + 1, len(dedup_segs)):
                if j in used_idx:
                    continue
                yb, sb, eb = dedup_segs[j]
                bh = yb - yt
                if bh < 20:
                    continue
                if bh > 320:
                    break
                if abs(st - sb) > 5 or abs(et - eb) > 5:
                    continue

                x_left = min(st, sb)
                x_right = max(et, eb)
                # Verify left and right vertical border walls
                xl0 = max(0, x_left - 2)
                xl1 = min(W, x_left + 3)
                xr0 = max(0, x_right - 3)
                xr1 = min(W, x_right + 2)
                vy0 = yt + 2
                vy1 = max(vy0 + 1, yb - 1)

                left_wall = border_px[vy0:vy1, xl0:xl1].any(axis=1)
                right_wall = border_px[vy0:vy1, xr0:xr1].any(axis=1)
                if left_wall.mean() < 0.72 or right_wall.mean() < 0.72:
                    continue

                # True outer x0/x1 from vertical walls
                lx_cols = np.flatnonzero(border_px[vy0:vy1, xl0:xl1].mean(axis=0) >= 0.5)
                rx_cols = np.flatnonzero(border_px[vy0:vy1, xr0:xr1].mean(axis=0) >= 0.5)
                bx0 = xl0 + int(lx_cols[0]) if len(lx_cols) else x_left
                bx1 = xr0 + int(rx_cols[-1]) + 1 if len(rx_cols) else x_right
                by0 = yt - 1 if yt > 0 and border_px[yt - 1, st:et].mean() >= 0.4 else yt
                by1 = yb + 2 if yb + 1 < H and border_px[yb + 1, sb:eb].mean() >= 0.4 else yb + 1

                # Interior must be predominantly clean white input surface (excludes shaded dropzones)
                inner = arr[by0 + 3 : max(by0 + 4, by1 - 3), bx0 + 3 : max(bx0 + 4, bx1 - 3)]
                if inner.size == 0 or (inner.min(axis=2) >= 245).mean() < 0.65:
                    continue

                # Skip if overlapping an already excluded box (e.g. dropzone or button)
                overlaps_excl = False
                for ex0, ey0, ex1, ey1 in excluded_boxes:
                    ix0, iy0 = max(bx0, ex0), max(by0, ey0)
                    ix1, iy1 = min(bx1, ex1), min(by1, ey1)
                    if ix1 > ix0 and iy1 > iy0:
                        inter = (ix1 - ix0) * (iy1 - iy0)
                        if inter >= 0.5 * (bx1 - bx0) * (by1 - by0):
                            overlaps_excl = True
                            break
                if overlaps_excl:
                    continue

                found.append((bx0, by0, bx1, by1))
                used_idx.add(i)
                used_idx.add(j)
                break

    return found


def classify_components(image: str | Path | Image.Image | np.ndarray) -> list[UIComponent]:
    """Classify all static UI components and translatable text runs in an image."""
    arr = _ensure_rgb_array(image)
    H, W = arr.shape[:2]
    comps: list[UIComponent] = []
    comp_id = 1

    is_macro_page = H > 500 and W > 500

    if not is_macro_page:
        # Check if crop represents an input field with 1px border
        top_diff = np.abs(arr[0].astype(int) - 255).max(axis=1) > 20
        bot_diff = np.abs(arr[-1].astype(int) - 255).max(axis=1) > 20
        left_diff = np.abs(arr[:, 0].astype(int) - 255).max(axis=1) > 20
        right_diff = np.abs(arr[:, -1].astype(int) - 255).max(axis=1) > 20
        if (
            top_diff.mean() > 0.8
            and bot_diff.mean() > 0.8
            and left_diff.mean() > 0.8
            and right_diff.mean() > 0.8
        ):
            comps.append(
                UIComponent(
                    id=comp_id,
                    comp_type=UIComponentType.INPUT_FIELD,
                    bbox=(0, 0, W, H),
                    is_invariant=True,
                    corner_radius=0,
                    border_stroke_px=1,
                )
            )
            comp_id += 1
            inner = arr[1:-1, 1:-1]
            ink_inner = (
                inner.max(axis=2).astype(int) - inner.min(axis=2).astype(int) < 20
            ) & (inner.mean(axis=2) < 220)
            if ink_inner.any():
                ys, xs = np.nonzero(ink_inner)
                comps.append(
                    UIComponent(
                        id=comp_id,
                        comp_type=UIComponentType.TEXT_GLYPH_RUN,
                        bbox=(
                            int(xs.min() + 1),
                            int(ys.min() + 1),
                            int(xs.max() + 2),
                            int(ys.max() + 2),
                        ),
                        is_invariant=False,
                    )
                )
                comp_id += 1
            return comps

        # Micro-controls analysis: dark ink segmentation
        gray = np.mean(arr, axis=2).astype(np.uint8)
        ink = gray < 220
        raw_blobs = _get_connected_components(ink)

        for x0, y0, x1, y1, sub in raw_blobs:
            w, h = x1 - x0, y1 - y0
            if 15 <= w <= 25 and 15 <= h <= 25 and 0.80 <= w / h <= 1.25:
                corners_ink = bool(sub[0, 0] or sub[0, -1] or sub[-1, 0] or sub[-1, -1])
                mid_y, mid_x = h // 2, w // 2
                center_hollow = not sub[mid_y, mid_x]
                if center_hollow and not corners_ink:
                    comps.append(
                        UIComponent(
                            id=comp_id,
                            comp_type=UIComponentType.RADIO_BUTTON,
                            bbox=(x0, y0, x1, y1),
                            is_invariant=True,
                            corner_radius=w // 2,
                            border_stroke_px=1,
                        )
                    )
                    comp_id += 1
                    continue
                elif center_hollow and corners_ink:
                    comps.append(
                        UIComponent(
                            id=comp_id,
                            comp_type=UIComponentType.CHECKBOX,
                            bbox=(x0, y0, x1, y1),
                            is_invariant=True,
                            corner_radius=0,
                            border_stroke_px=1,
                        )
                    )
                    comp_id += 1
                    continue

            comps.append(
                UIComponent(
                    id=comp_id,
                    comp_type=UIComponentType.TEXT_GLYPH_RUN,
                    bbox=(x0, y0, x1, y1),
                    is_invariant=False,
                )
            )
            comp_id += 1

        if not comps:
            comps.append(
                UIComponent(
                    id=comp_id,
                    comp_type=UIComponentType.WHITE_CARD,
                    bbox=(0, 0, W, H),
                    is_invariant=True,
                    corner_radius=0,
                    border_stroke_px=0,
                )
            )
        return comps

    # Macro page analysis
    bg = facts.page_background(arr)
    bands = facts.colour_bands(arr, bg)
    col = facts.content_column(arr, bg, bands)
    raw_cards = facts.white_cards(arr, bg, bands)
    buttons = facts.solid_buttons(arr, bg, bands)
    cards, split_bars, unboxed_top, unboxed_heading_colour = (
        facts._extract_split_bars_and_top_zone(arr, bg, bands, col, raw_cards, buttons)
    )

    cx0, cx1 = col if col else (0, W)
    card_bboxes: list[tuple[int, int, int, int]] = []
    for cy0, cy1 in cards:
        kx0, kx1 = _measure_card_x_span(arr, int(cy0), int(cy1), (cx0, cx1))
        cb = (kx0, int(cy0), kx1, int(cy1))
        card_bboxes.append(cb)
        comps.append(
            UIComponent(
                id=comp_id,
                comp_type=UIComponentType.WHITE_CARD,
                bbox=cb,
                is_invariant=True,
                corner_radius=0,
                border_stroke_px=0,
            )
        )
        comp_id += 1

    # Record split-bar white notice containers as UIComponentType.CARD
    for sb in split_bars:
        sb_box = (int(sb["wx0"]), int(sb["y0"]), int(sb["wx1"]), int(sb["y1"]))
        comps.append(
            UIComponent(
                id=comp_id,
                comp_type=UIComponentType.CARD,
                bbox=sb_box,
                is_invariant=True,
                corner_radius=0,
                border_stroke_px=1 if sb.get("has_border") else 0,
            )
        )
        comp_id += 1

    # Detect shaded dropzones
    c_max = arr.max(axis=2).astype(int)
    c_min = arr.min(axis=2).astype(int)
    c_mean = arr.mean(axis=2)
    shaded_px = (c_max - c_min <= 12) & (c_mean >= 218) & (c_mean <= 246)
    row_shaded = shaded_px.sum(axis=1) >= 200
    dropzone_bboxes: list[tuple[int, int, int, int]] = []
    if row_shaded.any():
        ry = np.where(row_shaded)[0]
        diffs = np.diff(ry)
        split_pts = np.where(diffs > 10)[0]
        runs = np.split(ry, split_pts + 1)
        for r in runs:
            if len(r) >= 40:
                ry0, ry1 = int(r[0]), int(r[-1]) + 1
                col_s = shaded_px[ry0:ry1].mean(axis=0) >= 0.40
                if col_s.sum() >= 200:
                    cx_s = np.where(col_s)[0]
                    sx0, sx1 = int(cx_s[0]), int(cx_s[-1]) + 1
                    dz_box = (sx0, ry0, sx1, ry1)
                    dropzone_bboxes.append(dz_box)
                    comps.append(
                        UIComponent(
                            id=comp_id,
                            comp_type=UIComponentType.SHADED_DROPZONE,
                            bbox=dz_box,
                            is_invariant=True,
                            corner_radius=4,
                            border_stroke_px=1,
                        )
                    )
                    comp_id += 1

    # Buttons from facts
    button_bboxes: list[tuple[int, int, int, int]] = []
    for b in buttons:
        bb = (int(b["x0"]), int(b["y0"]), int(b["x1"]), int(b["y1"]))
        button_bboxes.append(bb)
        comps.append(
            UIComponent(
                id=comp_id,
                comp_type=UIComponentType.BUTTON_CONTAINER,
                bbox=bb,
                is_invariant=True,
                corner_radius=4,
                border_stroke_px=0,
            )
        )
        comp_id += 1

    # Fallback button scan for solid-color buttons without text
    banded = np.zeros(H, bool)
    for b in bands:
        banded[b["y0"] : b["y1"]] = True
    chroma = c_max - c_min
    sat_rect = (chroma > 50) & ~banded[:, None]
    if not button_bboxes:
        ys, xs = np.nonzero(sat_rect)
        if len(xs) > 100:
            bx0, by0, bx1, by1 = (
                int(xs.min()),
                int(ys.min()),
                int(xs.max() + 1),
                int(ys.max() + 1),
            )
            bw, bh = bx1 - bx0, by1 - by0
            if 40 <= bw <= 700 and 22 <= bh <= 90 and bw / bh >= 1.6:
                bb = (bx0, by0, bx1, by1)
                button_bboxes.append(bb)
                comps.append(
                    UIComponent(
                        id=comp_id,
                        comp_type=UIComponentType.BUTTON_CONTAINER,
                        bbox=bb,
                        is_invariant=True,
                        corner_radius=4,
                        border_stroke_px=0,
                    )
                )
                comp_id += 1

    # Macro-page closed hairline input / textarea boxes inside cards
    input_bboxes = _detect_macro_input_fields(
        arr, card_bboxes, dropzone_bboxes + button_bboxes
    )
    for ib in input_bboxes:
        comps.append(
            UIComponent(
                id=comp_id,
                comp_type=UIComponentType.INPUT_FIELD,
                bbox=ib,
                is_invariant=True,
                corner_radius=2,
                border_stroke_px=2,
            )
        )
        comp_id += 1

    # Macro-page radio buttons & checkboxes inside cards
    if card_bboxes:
        excl_mask = np.zeros((H, W), dtype=bool)
        for ex0, ey0, ex1, ey1 in dropzone_bboxes + button_bboxes:
            excl_mask[max(0, ey0) : min(H, ey1), max(0, ex0) : min(W, ex1)] = True
        for ix0, iy0, ix1, iy1 in input_bboxes:
            # Exclude input borders so borders aren't segmented with adjacent glyphs
            excl_mask[max(0, iy0) : min(H, iy0 + 3), max(0, ix0) : min(W, ix1)] = True
            excl_mask[max(0, iy1 - 3) : min(H, iy1), max(0, ix0) : min(W, ix1)] = True
            excl_mask[max(0, iy0) : min(H, iy1), max(0, ix0) : min(W, ix0 + 3)] = True
            excl_mask[max(0, iy0) : min(H, iy1), max(0, ix1 - 3) : min(W, ix1)] = True

        for cx0, cy0, cx1, cy1 in card_bboxes:
            sub_gray = c_mean[cy0:cy1, cx0:cx1]
            sub_ink = (sub_gray < 236) & (~excl_mask[cy0:cy1, cx0:cx1])
            for bx0, by0, bx1, by1, sub in _get_connected_components(sub_ink):
                bw, bh = bx1 - bx0, by1 - by0
                if not (19 <= bw <= 30 and 19 <= bh <= 30 and 0.85 <= bw / bh <= 1.18):
                    continue
                corners = (
                    bool(sub[0, 0]),
                    bool(sub[0, -1]),
                    bool(sub[-1, 0]),
                    bool(sub[-1, -1]),
                )
                # Checkbox: 4 crisp perimeter walls + hollow core
                if sum(corners) >= 3:
                    top_w = sub[:2, 2:-2].mean()
                    bot_w = sub[-2:, 2:-2].mean()
                    left_w = sub[2:-2, :2].mean()
                    right_w = sub[2:-2, -2:].mean()
                    core = sub[bh // 4 : bh - bh // 4, bw // 4 : bw - bw // 4]
                    if (
                        min(top_w, bot_w, left_w, right_w) >= 0.80
                        and not core.any()
                    ):
                        comps.append(
                            UIComponent(
                                id=comp_id,
                                comp_type=UIComponentType.CHECKBOX,
                                bbox=(cx0 + bx0, cy0 + by0, cx0 + bx1, cy0 + by1),
                                is_invariant=True,
                                corner_radius=0,
                                border_stroke_px=2,
                            )
                        )
                        comp_id += 1
                elif sum(corners) == 0:
                    # Radio button: circular outer ring + hollow annular band
                    yy, xx = np.ogrid[:bh, :bw]
                    rcx = (bw - 1) / 2.0
                    rcy = (bh - 1) / 2.0
                    rad = np.sqrt((xx - rcx) ** 2 + (yy - rcy) ** 2)
                    r_outer = min(bw, bh) / 2.0
                    ring_mask = (rad >= r_outer - 3.2) & (rad <= r_outer + 0.8)
                    annulus_mask = (rad >= r_outer * 0.42) & (rad < r_outer - 3.4)
                    if ring_mask.any() and annulus_mask.any():
                        ring_cov = float(sub[ring_mask].mean())
                        ann_cov = float(sub[annulus_mask].mean())
                        q1 = sub[: bh // 2, : bw // 2].any()
                        q2 = sub[: bh // 2, bw // 2 :].any()
                        q3 = sub[bh // 2 :, : bw // 2].any()
                        q4 = sub[bh // 2 :, bw // 2 :].any()
                        if ring_cov >= 0.55 and ann_cov <= 0.05 and (q1 and q2 and q3 and q4):
                            comps.append(
                                UIComponent(
                                    id=comp_id,
                                    comp_type=UIComponentType.RADIO_BUTTON,
                                    bbox=(cx0 + bx0, cy0 + by0, cx0 + bx1, cy0 + by1),
                                    is_invariant=True,
                                    corner_radius=bw // 2,
                                    border_stroke_px=2,
                                )
                            )
                            comp_id += 1

    # Macro-page icons inside shaded dropzones (e.g. upload arrow + tray)
    for sx0, sy0, sx1, sy1 in dropzone_bboxes:
        dz_crop = arr[sy0 + 4 : max(sy0 + 5, sy1 - 4), sx0 + 4 : max(sx0 + 5, sx1 - 4)]
        if dz_crop.size == 0:
            continue
        dz_bg = np.median(dz_crop.reshape(-1, 3), axis=0)
        dz_fg = np.abs(dz_crop.astype(int) - dz_bg.astype(int)).max(axis=2) > 22
        dz_bridged = _dilate_bool_box(dz_fg, 3)
        for bx0, by0, bx1, by1, _ in _get_connected_components(dz_bridged):
            sub_fg = dz_fg[by0:by1, bx0:bx1]
            if not sub_fg.any():
                continue
            ys_f, xs_f = np.nonzero(sub_fg)
            ix0 = sx0 + 4 + bx0 + int(xs_f.min())
            iy0 = sy0 + 4 + by0 + int(ys_f.min())
            ix1 = sx0 + 4 + bx0 + int(xs_f.max()) + 1
            iy1 = sy0 + 4 + by0 + int(ys_f.max()) + 1
            iw, ih = ix1 - ix0, iy1 - iy0
            if ih >= 26 and 20 <= iw <= 160 and 0.35 <= iw / ih <= 2.6:
                comps.append(
                    UIComponent(
                        id=comp_id,
                        comp_type=UIComponentType.ICON,
                        bbox=(ix0, iy0, ix1, iy1),
                        is_invariant=True,
                        corner_radius=0,
                        border_stroke_px=0,
                    )
                )
                comp_id += 1

    # Macro-page chrome icons & brand logo containers inside colour bands
    for b in bands:
        by0, by1 = int(b["y0"]), int(b["y1"])
        bh_band = by1 - by0
        if bh_band < 36:
            continue
        b_crop = arr[by0:by1]
        b_col = np.asarray(b["colour"], dtype=int)
        b_fg = np.abs(b_crop.astype(int) - b_col).max(axis=2) > 28
        # 1) Upper-band circular/square chrome icons (e.g. 48x48 nav icons above captions)
        upper_h = max(24, int(round(bh_band * 0.64)))
        upper_bridged = _dilate_bool_box(b_fg[:upper_h], 2)
        for bx0, uy0, bx1, uy1, _ in _get_connected_components(upper_bridged):
            sub_fg = b_fg[uy0:uy1, bx0:bx1]
            if not sub_fg.any():
                continue
            ys_f, xs_f = np.nonzero(sub_fg)
            ix0 = bx0 + int(xs_f.min())
            iy0 = by0 + uy0 + int(ys_f.min())
            ix1 = bx0 + int(xs_f.max()) + 1
            iy1 = by0 + uy0 + int(ys_f.max()) + 1
            iw, ih = ix1 - ix0, iy1 - iy0
            # Square/circular nav icon vs wide logo badge
            if 28 <= iw <= 80 and 28 <= ih <= 80 and 0.72 <= iw / ih <= 1.38:
                comps.append(
                    UIComponent(
                        id=comp_id,
                        comp_type=UIComponentType.ICON,
                        bbox=(ix0, iy0, ix1, iy1),
                        is_invariant=True,
                        corner_radius=iw // 2,
                        border_stroke_px=0,
                    )
                )
                comp_id += 1
        # 2) Full-band solid brand logo badge (e.g. white rectangular logo box in header)
        full_bridged = _dilate_bool_box(b_fg, 2)
        for bx0, fy0, bx1, fy1, _ in _get_connected_components(full_bridged):
            sub_fg = b_fg[fy0:fy1, bx0:bx1]
            if not sub_fg.any():
                continue
            ys_f, xs_f = np.nonzero(sub_fg)
            ix0 = bx0 + int(xs_f.min())
            iy0 = by0 + fy0 + int(ys_f.min())
            ix1 = bx0 + int(xs_f.max()) + 1
            iy1 = by0 + fy0 + int(ys_f.max()) + 1
            iw, ih = ix1 - ix0, iy1 - iy0
            if iw >= 80 and ih >= 36:
                patch = arr[iy0:iy1, ix0:ix1]
                light_fill = float((patch.min(axis=2) >= 235).mean())
                if light_fill >= 0.45:
                    comps.append(
                        UIComponent(
                            id=comp_id,
                            comp_type=UIComponentType.ICON,
                            bbox=(ix0, iy0, ix1, iy1),
                            is_invariant=True,
                            corner_radius=4,
                            border_stroke_px=0,
                        )
                    )
                    comp_id += 1

    # Macro-page standalone navigation/breadcrumb chevron icons (< / >) adjacent to labels
    band_mask_y = np.zeros(H, dtype=bool)
    for b in bands:
        band_mask_y[int(b["y0"]) : int(b["y1"])] = True
    existing_icon_mask = np.zeros((H, W), dtype=bool)
    for c in comps:
        if c.comp_type in (
            UIComponentType.ICON,
            UIComponentType.CHECKBOX,
            UIComponentType.RADIO_BUTTON,
            UIComponentType.BUTTON_CONTAINER,
        ):
            cx0, cy0, cx1, cy1 = c.bbox
            existing_icon_mask[max(0, cy0) : min(H, cy1), max(0, cx0) : min(W, cx1)] = True

    nav_fg = (c_mean < 215) & (~band_mask_y[:, None]) & (~existing_icon_mask)
    for bx0, by0, bx1, by1, sub in _get_connected_components(nav_fg):
        bw, bh = bx1 - bx0, by1 - by0
        if not (8 <= bw <= 20 and 8 <= bh <= 22 and 0.60 <= bw / bh <= 1.20):
            continue
        half = bh // 2
        if half < 3:
            continue
        cxs: list[float] = []
        ok_rows = True
        max_stroke = max(6, int(bw * 0.6))
        for r_idx in range(bh):
            xs_r = np.flatnonzero(sub[r_idx])
            span_r = int(xs_r[-1] - xs_r[0] + 1) if xs_r.size else 0
            if xs_r.size == 0 or span_r > max_stroke or span_r != int(xs_r.size):
                ok_rows = False
                break
            cxs.append(0.5 * float(xs_r[0] + xs_r[-1]))
        if not ok_rows:
            continue
        cxs_arr = np.asarray(cxs, dtype=float)
        sym_err = float(np.abs(cxs_arr[:half] - cxs_arr[-1 : -half - 1 : -1]).mean())
        if sym_err > 1.5:
            continue
        apex = float(cxs_arr[half - 1 : half + 1].mean())
        ends = 0.5 * float(cxs_arr[0] + cxs_arr[-1])
        is_left = (ends - apex) >= bw * 0.45
        is_right = (apex - ends) >= bw * 0.45
        if not (is_left or is_right):
            continue
        py0, py1 = max(0, by0 - 4), min(H, by1 + 4)
        if is_left:
            outer_empty = not nav_fg[py0:py1, max(0, bx0 - 28) : bx0].any()
            inner_cols = nav_fg[py0:py1, bx1 : min(W, bx1 + 48)].any(axis=0)
            nz = np.flatnonzero(inner_cols)
            has_gap_label = nz.size > 0 and 10 <= int(nz[0]) <= 42
        else:
            outer_empty = not nav_fg[py0:py1, bx1 : min(W, bx1 + 28)].any()
            inner_cols = nav_fg[py0:py1, max(0, bx0 - 48) : bx0].any(axis=0)
            nz = np.flatnonzero(inner_cols)
            has_gap_label = (
                nz.size > 0 and 10 <= int(inner_cols.size - 1 - nz[-1]) <= 42
            )
        if outer_empty and has_gap_label:
            comps.append(
                UIComponent(
                    id=comp_id,
                    comp_type=UIComponentType.ICON,
                    bbox=(bx0, by0, bx1, by1),
                    is_invariant=True,
                    corner_radius=0,
                    border_stroke_px=0,
                )
            )
            comp_id += 1

    return comps
