"""Redline Layout and Pixel Verification Engine.

Performs:
- Pixel Invariance Metric (PIM): Bit-exact comparison outside text masks and seams.
- Relative Position Invariance (RPI): Pairwise displacement vectors across static controls.
- Column guide alignment deviation (delta <= 1.0px).
- Bounding box containment margin (>= 4.0px).
- Icon aspect ratio distortion (<= 0.5%).
- Text-vector collision detection (0px^2).
- Annotated 4-color diff overlay generator (redline_diff.png):
    Green: Invariant zone
    Cyan: Elastic seams
    Yellow: Inpainted text
    Red: Defect / violation
"""

from __future__ import annotations

import base64
import json
import logging
import zlib
from pathlib import Path

import numpy as np
from PIL import Image

from infitrans.engine.layout_preservation.models import (
    RedlineReport,
    SeamDescriptor,
    UIComponent,
    UIComponentType,
)

logger = logging.getLogger(__name__)


def read_png_redline_metadata(
    png_path: str | Path,
) -> tuple[list[SeamDescriptor], np.ndarray | None]:
    """Read embedded elastic seam descriptors and packed text mask from an output PNG."""
    seams: list[SeamDescriptor] = []
    text_mask: np.ndarray | None = None
    with Image.open(png_path) as im:
        raw_seams = im.info.get("infitrans:seams")
        if raw_seams:
            parsed_seams = json.loads(str(raw_seams))
            if isinstance(parsed_seams, list):
                for item in parsed_seams:
                    if not isinstance(item, dict):
                        continue
                    bbox_raw = item.get("bbox")
                    bbox_tup = (
                        (
                            int(bbox_raw[0]),
                            int(bbox_raw[1]),
                            int(bbox_raw[2]),
                            int(bbox_raw[3]),
                        )
                        if isinstance(bbox_raw, (list, tuple)) and len(bbox_raw) == 4
                        else None
                    )
                    raw_coord = item.get("coord")
                    raw_delta = item.get("delta")
                    raw_cap_w = item.get("cap_w")
                    seams.append(
                        SeamDescriptor(
                            seam_type=str(item.get("seam_type") or "horizontal_gutter"),
                            axis=str(item.get("axis") or "y"),
                            coord=int(0 if raw_coord is None else raw_coord),
                            delta=int(0 if raw_delta is None else raw_delta),
                            bbox=bbox_tup,
                            cap_w=int(16 if raw_cap_w is None else raw_cap_w),
                        )
                    )
        raw_mask = im.info.get("infitrans:text_mask")
        if raw_mask:
            parsed_mask = json.loads(str(raw_mask))
            if isinstance(parsed_mask, dict):
                shape = parsed_mask.get("shape")
                zb64 = parsed_mask.get("zlib_b64")
                if (
                    isinstance(shape, list)
                    and len(shape) == 2
                    and isinstance(zb64, str)
                ):
                    mh, mw = int(shape[0]), int(shape[1])
                    raw_bits = zlib.decompress(base64.b64decode(zb64.encode("ascii")))
                    unpacked = np.unpackbits(np.frombuffer(raw_bits, dtype=np.uint8))
                    if unpacked.size >= mh * mw:
                        text_mask = unpacked[: mh * mw].reshape((mh, mw)).astype(bool)
    return seams, text_mask


def read_png_peer_baselines(png_path: str | Path) -> list[list[float]]:
    """Read embedded horizontal peer baseline groups (`infitrans:peer_baselines`) from an output PNG."""
    groups: list[list[float]] = []
    try:
        with Image.open(png_path) as im:
            raw_groups = im.info.get("infitrans:peer_baselines")
            if raw_groups:
                parsed = json.loads(str(raw_groups))
                if isinstance(parsed, list):
                    for g in parsed:
                        if isinstance(g, list):
                            vals = [
                                float(v)
                                for v in g
                                if isinstance(v, (int, float))
                            ]
                            if len(vals) >= 2:
                                groups.append(vals)
    except Exception:
        return []
    return groups


def _ensure_rgb_array(img: str | Path | Image.Image | np.ndarray) -> np.ndarray:
    """Normalize input image to uint8 HxWx3 RGB array."""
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


def _map_point(pt: tuple[float, float], seams: list[SeamDescriptor]) -> tuple[float, float]:
    """Apply forward seam transformation T to a single 2D point (x, y)."""
    x0, y0 = pt
    shift_x = 0.0
    shift_y = 0.0

    for s in seams:
        if s.seam_type in ("horizontal_gutter", "1d_gutter") or (
            s.axis == "y" and s.seam_type != "container_3slice"
        ):
            if y0 >= s.coord:
                shift_y += s.delta
        elif s.seam_type in ("vertical_gutter", "1d_vertical") or (
            s.axis == "x" and s.seam_type != "container_3slice"
        ):
            if x0 >= s.coord:
                shift_x += s.delta
        elif s.seam_type == "container_3slice" and s.bbox is not None:
            bx0, by0, bx1, by1 = s.bbox
            eff_cap = min(s.cap_w, max(0, (bx1 - bx0) // 2))
            if by0 <= y0 <= by1 and (bx1 - eff_cap) <= x0 <= bx1:
                shift_x += s.delta

    return (x0 + shift_x, y0 + shift_y)


def _locate_observed_centroid(
    orig: np.ndarray,
    out: np.ndarray,
    comp: UIComponent,
    exp: tuple[float, float],
    seams: list[SeamDescriptor],
    out_diff_mask: np.ndarray,
    comp_idx: int,
) -> tuple[float, float]:
    """Estimate observed centroid of an invariant component when out_ui_components is None."""
    h0, w0 = orig.shape[:2]
    h1, w1 = out.shape[:2]
    x0, y0, x1, y1 = comp.bbox
    x0c, y0c = max(0, min(w0, x0)), max(0, min(h0, y0))
    x1c, y1c = max(x0c, min(w0, x1)), max(y0c, min(h0, y1))
    cw, ch = x1c - x0c, y1c - y0c
    if cw <= 0 or ch <= 0:
        return exp

    mx0, my0 = _map_point((float(x0c), float(y0c)), seams)
    mx1, my1 = _map_point((float(x1c), float(y1c)), seams)
    ix0, iy0 = max(0, min(w1, int(round(mx0)))), max(0, min(h1, int(round(my0))))
    ix1, iy1 = max(ix0, min(w1, int(round(mx1)))), max(iy0, min(h1, int(round(my1))))

    sub_diff = out_diff_mask[iy0:iy1, ix0:ix1]
    if sub_diff.size == 0 or not np.any(sub_diff):
        return exp

    # Local translational template search around expected bbox for small/medium controls
    if cw <= 120 and ch <= 120 and ix0 + cw <= w1 and iy0 + ch <= h1:
        tpl = orig[y0c:y1c, x0c:x1c, :3].astype(np.int16)
        best_sad = float("inf")
        best_dx, best_dy = 0, 0
        radius = 24
        for dy in range(-radius, radius + 1, 4):
            ty = iy0 + dy
            if ty < 0 or ty + ch > h1:
                continue
            for dx in range(-radius, radius + 1, 4):
                tx = ix0 + dx
                if tx < 0 or tx + cw > w1:
                    continue
                sad = float(np.abs(out[ty : ty + ch, tx : tx + cw, :3].astype(np.int16) - tpl).mean())
                if sad < best_sad:
                    best_sad = sad
                    best_dx, best_dy = dx, dy
        # Refine 1px around coarse optimum
        c_dx, c_dy = best_dx, best_dy
        for dy in range(c_dy - 3, c_dy + 4):
            ty = iy0 + dy
            if ty < 0 or ty + ch > h1:
                continue
            for dx in range(c_dx - 3, c_dx + 4):
                tx = ix0 + dx
                if tx < 0 or tx + cw > w1:
                    continue
                sad = float(np.abs(out[ty : ty + ch, tx : tx + cw, :3].astype(np.int16) - tpl).mean())
                if sad < best_sad:
                    best_sad = sad
                    best_dx, best_dy = dx, dy
        if best_sad <= 6.0 and (best_dx != 0 or best_dy != 0):
            return (exp[0] + float(best_dx), exp[1] + float(best_dy))

    # Component pixels were corrupted/erased in-place: compute directional non-canceling penalty
    corrupt_frac = float(sub_diff.mean())
    mag = min(32.0, max(2.0, corrupt_frac * max(float(cw), float(ch))))
    angle_step = (comp_idx + 1) * 1.91986  # ~110 deg golden-like separation so pairs never cancel
    return (
        exp[0] + mag * float(np.cos(angle_step)),
        exp[1] + mag * float(np.sin(angle_step)),
    )


def generate_redline_diff(
    out_img: np.ndarray,
    out_match_mask: np.ndarray,
    out_diff_mask: np.ndarray,
    seams: list[SeamDescriptor] | None = None,
    out_text_mask: np.ndarray | None = None,
    failed_containment_boxes: list[tuple[int, int, int, int]] | None = None,
    collision_boxes: list[tuple[int, int, int, int]] | None = None,
    column_guides: list[int] | None = None,
) -> np.ndarray:
    """Generate annotated 4-color visual redline inspection overlay."""
    h, w = out_img.shape[:2]
    # 1. Base faded layer: 70% original, 30% white wash
    base = (0.7 * out_img[:, :, :3].astype(np.float32) + 0.3 * 255.0).astype(np.uint8)
    overlay = base.copy()

    # 2. Green layer: Verified invariant match (#00E676 = [0, 230, 118])
    if np.any(out_match_mask):
        green_tint = np.array([0, 230, 118], dtype=np.float32)
        match_slice = overlay[out_match_mask].astype(np.float32)
        overlay[out_match_mask] = (0.70 * match_slice + 0.30 * green_tint).astype(np.uint8)

    # 3. Cyan layer: Elastic expansion seams (#00B0FF = [0, 176, 255])
    seams_list = seams or []
    seam_mask = np.zeros((h, w), dtype=bool)
    h_seams = sorted(
        [
            s
            for s in seams_list
            if s.seam_type in ("horizontal_gutter", "1d_gutter")
            or (s.axis == "y" and s.seam_type != "container_3slice")
        ],
        key=lambda s: s.coord,
    )
    cum_y = 0
    for s in h_seams:
        if s.delta > 0:
            y0 = max(0, min(h, s.coord + cum_y))
            y1 = max(0, min(h, s.coord + cum_y + s.delta))
            seam_mask[y0:y1, :] = True
        cum_y += s.delta

    v_seams = sorted(
        [
            s
            for s in seams_list
            if s.seam_type in ("vertical_gutter", "1d_vertical")
            or (s.axis == "x" and s.seam_type != "container_3slice")
        ],
        key=lambda s: s.coord,
    )
    cum_x = 0
    for s in v_seams:
        if s.delta > 0:
            x0 = max(0, min(w, s.coord + cum_x))
            x1 = max(0, min(w, s.coord + cum_x + s.delta))
            seam_mask[:, x0:x1] = True
        cum_x += s.delta

    for s in seams_list:
        if s.seam_type == "container_3slice" and s.bbox is not None and s.delta > 0:
            bx0, by0, bx1, by1 = s.bbox
            eff_cap = min(s.cap_w, max(0, (bx1 - bx0) // 2))
            y_shift = sum(hs.delta for hs in h_seams if by0 >= hs.coord)
            x_shift = sum(vs.delta for vs in v_seams if bx0 >= vs.coord)
            out_bx0 = bx0 + x_shift
            out_bx1 = bx1 + x_shift + s.delta
            mid_x0 = max(0, min(w, out_bx0 + eff_cap))
            mid_x1 = max(mid_x0, min(w, out_bx1 - eff_cap))
            seam_mask[max(0, by0 + y_shift) : min(h, by1 + y_shift), mid_x0:mid_x1] = True

    if np.any(seam_mask):
        cyan_tint = np.array([0, 176, 255], dtype=np.float32)
        seam_slice = overlay[seam_mask].astype(np.float32)
        overlay[seam_mask] = (0.60 * seam_slice + 0.40 * cyan_tint).astype(np.uint8)

    # 4. Yellow layer: Precision inpainted text zones (#FFD600 = [255, 214, 0])
    if out_text_mask is not None and np.any(out_text_mask):
        yellow_tint = np.array([255, 214, 0], dtype=np.float32)
        t_mask = out_text_mask & (~seam_mask)
        if np.any(t_mask):
            text_slice = overlay[t_mask].astype(np.float32)
            overlay[t_mask] = (0.60 * text_slice + 0.40 * yellow_tint).astype(np.uint8)

    # 5. Red layer: Defect violations (#FF1744 = [255, 23, 68]) — non-wrapping 3x3 dilation
    if np.any(out_diff_mask):
        dilated_diff = out_diff_mask.copy()
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                if dy == 0 and dx == 0:
                    continue
                sy_src = slice(max(0, -dy), h - max(0, dy))
                sy_dst = slice(max(0, dy), h - max(0, -dy))
                sx_src = slice(max(0, -dx), w - max(0, dx))
                sx_dst = slice(max(0, dx), w - max(0, -dx))
                dilated_diff[sy_dst, sx_dst] |= out_diff_mask[sy_src, sx_src]
        overlay[dilated_diff] = np.array([255, 23, 68], dtype=np.uint8)

    # Highlight containment failures and collisions in red borders
    if failed_containment_boxes:
        for bx0, by0, bx1, by1 in failed_containment_boxes:
            x_min = max(0, min(w - 1, bx0))
            x_max = max(0, min(w - 1, bx1))
            y_min = max(0, min(h - 1, by0))
            y_max = max(0, min(h - 1, by1))
            overlay[y_min : y_min + 2, x_min:x_max] = [255, 23, 68]
            overlay[max(0, y_max - 2) : y_max, x_min:x_max] = [255, 23, 68]
            overlay[y_min:y_max, x_min : x_min + 2] = [255, 23, 68]
            overlay[y_min:y_max, max(0, x_max - 2) : x_max] = [255, 23, 68]

    if collision_boxes:
        for cx0, cy0, cx1, cy1 in collision_boxes:
            overlay[max(0, cy0) : min(h, cy1), max(0, cx0) : min(w, cx1)] = [255, 23, 68]

    # Draw column guides if present (1px dashed line)
    if column_guides:
        for g in column_guides:
            gx = int(_map_point((g, 0), seams_list)[0])
            if 0 <= gx < w:
                overlay[::4, gx] = [255, 0, 255]  # Dashed magenta
                overlay[1::4, gx] = [255, 0, 255]

    return overlay


def compute_redline_metrics(
    orig_img: str | Path | Image.Image | np.ndarray,
    out_img: str | Path | Image.Image | np.ndarray,
    seams: list[SeamDescriptor] | None = None,
    text_mask: np.ndarray | None = None,
    ui_components: list[UIComponent] | None = None,
    out_ui_components: list[UIComponent] | None = None,
    text_boxes: list[tuple[int, int, int, int]] | None = None,
    container_boxes: list[tuple[int, int, int, int]] | None = None,
    column_guides: list[int] | None = None,
    vector_graphics: list[tuple[int, int, int, int]] | None = None,
    peer_baseline_groups: list[list[float]] | None = None,
) -> RedlineReport:
    """Compute quantified redline metrics and generate diff overlay."""
    orig = _ensure_rgb_array(orig_img)
    out = _ensure_rgb_array(out_img)
    h0, w0 = orig.shape[:2]
    h1, w1 = out.shape[:2]
    seams_list = seams or []

    # 1. Forward coordinate mapping T(x, y)
    Y, X = np.indices((h0, w0), dtype=np.int32)
    Y_mapped = Y.copy()
    X_mapped = X.copy()

    for s in seams_list:
        if s.seam_type in ("horizontal_gutter", "1d_gutter") or (
            s.axis == "y" and s.seam_type != "container_3slice"
        ):
            Y_mapped += np.where(Y >= s.coord, s.delta, 0)
        elif s.seam_type in ("vertical_gutter", "1d_vertical") or (
            s.axis == "x" and s.seam_type != "container_3slice"
        ):
            X_mapped += np.where(X >= s.coord, s.delta, 0)
        elif s.seam_type == "container_3slice" and s.bbox is not None:
            bx0, by0, bx1, by1 = s.bbox
            eff_cap = min(s.cap_w, max(0, (bx1 - bx0) // 2))
            in_right_cap = (Y >= by0) & (Y < by1) & (X >= bx1 - eff_cap) & (X < bx1)
            X_mapped += np.where(in_right_cap, s.delta, 0)

    # 2. Construct evaluation mask M_eval on source canvas
    eval_mask = np.ones((h0, w0), dtype=bool)
    if text_mask is not None:
        t_mask = text_mask.astype(bool)
        if t_mask.shape[:2] == (h0, w0):
            eval_mask &= ~t_mask

    for s in seams_list:
        if s.seam_type == "container_3slice" and s.bbox is not None:
            bx0, by0, bx1, by1 = s.bbox
            eff_cap = min(s.cap_w, max(0, (bx1 - bx0) // 2))
            mid_x0 = bx0 + eff_cap
            mid_x1 = max(mid_x0, bx1 - eff_cap)
            eval_mask[max(0, by0) : min(h0, by1), max(0, mid_x0) : min(w0, mid_x1)] = False
            if s.delta > 0 and bx1 + s.delta <= w0:
                eval_mask[max(0, by0) : min(h0, by1), max(0, bx1) : bx1 + s.delta] = False
                # Never forgive clobbering a sibling invariant UI control inside [bx1, bx1 + s.delta)
                if ui_components:
                    for uc in ui_components:
                        if (
                            uc.is_invariant
                            and uc.bbox != s.bbox
                            and uc.comp_type not in (UIComponentType.WHITE_CARD, UIComponentType.CARD)
                        ):
                            ux0 = max(0, max(bx1, uc.bbox[0]))
                            ux1 = min(w0, min(bx1 + s.delta, uc.bbox[2]))
                            uy0 = max(0, max(by0, uc.bbox[1]))
                            uy1 = min(h0, min(by1, uc.bbox[3]))
                            if ux1 > ux0 and uy1 > uy0:
                                eval_mask[uy0:uy1, ux0:ux1] = True

    # 3. Compute PIM
    y_orig, x_orig = np.where(eval_mask)
    total_eval = len(y_orig)

    out_diff_mask = np.zeros((h1, w1), dtype=bool)
    out_match_mask = np.zeros((h1, w1), dtype=bool)
    out_text_mask = np.zeros((h1, w1), dtype=bool)

    if text_mask is not None and np.any(text_mask):
        t_src = text_mask.astype(bool)
        if t_src.shape[:2] == (h0, w0):
            yt, xt = np.where(t_src)
            yt_out = Y_mapped[yt, xt]
            xt_out = X_mapped[yt, xt]
            in_b = (yt_out >= 0) & (yt_out < h1) & (xt_out >= 0) & (xt_out < w1)
            out_text_mask[yt_out[in_b], xt_out[in_b]] = True
        elif t_src.shape[:2] == (h1, w1):
            out_text_mask = t_src.copy()

    if total_eval == 0:
        pim = 1.00000
        diff_count = 0
    else:
        y_out = Y_mapped[eval_mask]
        x_out = X_mapped[eval_mask]
        in_bounds = (y_out >= 0) & (y_out < h1) & (x_out >= 0) & (x_out < w1)

        pixel_match = np.zeros(total_eval, dtype=bool)
        if np.any(in_bounds):
            orig_vals = orig[y_orig[in_bounds], x_orig[in_bounds], :3]
            out_vals = out[y_out[in_bounds], x_out[in_bounds], :3]
            matches = np.all(orig_vals == out_vals, axis=-1)
            pixel_match[in_bounds] = matches

            # Mark matching pixels on output canvas
            out_match_mask[y_out[in_bounds][matches], x_out[in_bounds][matches]] = True

            # Mark failing pixels on output canvas
            failing = in_bounds & (~pixel_match)
            if np.any(failing):
                out_diff_mask[y_out[failing], x_out[failing]] = True

        match_count = int(np.sum(pixel_match))
        diff_count = total_eval - match_count
        pim = float(match_count / total_eval)

    # 4. Compute Relative Position Invariance (RPI)
    invariants = [c for c in (ui_components or []) if c.is_invariant]
    if len(invariants) < 2:
        rpi = 1.000
    else:
        pts_orig = [
            ((c.bbox[0] + c.bbox[2]) / 2.0, (c.bbox[1] + c.bbox[3]) / 2.0)
            for c in invariants
        ]
        pts_expected = [_map_point(pt, seams_list) for pt in pts_orig]

        if out_ui_components is not None:
            out_map = {c.id: c for c in out_ui_components}
            pts_observed = []
            for c, exp in zip(invariants, pts_expected):
                if c.id in out_map:
                    oc = out_map[c.id]
                    pts_observed.append(
                        ((oc.bbox[0] + oc.bbox[2]) / 2.0, (oc.bbox[1] + oc.bbox[3]) / 2.0)
                    )
                else:
                    pts_observed.append(exp)
        else:
            if diff_count == 0:
                pts_observed = pts_expected
            else:
                pts_observed = [
                    _locate_observed_centroid(
                        orig, out, c, exp, seams_list, out_diff_mask, idx
                    )
                    for idx, (c, exp) in enumerate(zip(invariants, pts_expected))
                ]

        N = len(invariants)
        total_pairs = N * (N - 1) // 2
        sum_distortion = 0.0
        for i in range(N):
            for j in range(i + 1, N):
                vec_orig = np.array(pts_orig[j]) - np.array(pts_orig[i])
                dist_orig = max(1.0, float(np.linalg.norm(vec_orig)))
                vec_exp = np.array(pts_expected[j]) - np.array(pts_expected[i])
                vec_obs = np.array(pts_observed[j]) - np.array(pts_observed[i])
                err = float(np.linalg.norm(vec_obs - vec_exp))
                sum_distortion += err / dist_orig
        rpi = max(0.0, min(1.0, 1.0 - (sum_distortion / total_pairs)))

    # 5. Column Guide Alignment Delta
    column_alignment_delta = 0.0
    if column_guides:
        for g in column_guides:
            g_mapped = _map_point((g, 0), seams_list)[0]
            if text_boxes:
                for tb in text_boxes:
                    if abs(tb[0] - g_mapped) <= 40.0:
                        column_alignment_delta = max(
                            column_alignment_delta, abs(float(tb[0] - g_mapped))
                        )
            if ui_components and out_ui_components:
                for orig_c, out_c in zip(ui_components, out_ui_components):
                    if abs(orig_c.bbox[0] - g) <= 1.0:
                        column_alignment_delta = max(
                            column_alignment_delta, abs(float(out_c.bbox[0] - g_mapped))
                        )

    # 6. Bounding Box Containment Margin
    containment_passed = True
    failed_containment_boxes: list[tuple[int, int, int, int]] = []
    if text_boxes and container_boxes:
        for tb in text_boxes:
            tx0, ty0, tx1, ty1 = tb
            overlapping_containers = [
                cb
                for cb in container_boxes
                if not (cb[2] <= tx0 or cb[0] >= tx1 or cb[3] <= ty0 or cb[1] >= ty1)
            ]
            if overlapping_containers:
                best_cb = min(
                    overlapping_containers, key=lambda c: (c[2] - c[0]) * (c[3] - c[1])
                )
                cx0, cy0, cx1, cy1 = best_cb
                margin = min(tx0 - cx0, cx1 - tx1, ty0 - cy0, cy1 - ty1)
                if margin < 4.0:
                    containment_passed = False
                    failed_containment_boxes.append(tb)
            else:
                containment_passed = False
                failed_containment_boxes.append(tb)

    # 7. Icon Aspect Ratio Distortion
    aspect_ratio_distortion = 0.0
    if ui_components and out_ui_components:
        out_map = {c.id: c for c in out_ui_components}
        target_types = (
            UIComponentType.ICON,
            UIComponentType.RADIO_BUTTON,
            UIComponentType.CHECKBOX,
            UIComponentType.RADIO,
        )
        for c in ui_components:
            if c.comp_type in target_types and c.id in out_map:
                oc = out_map[c.id]
                orig_w = max(1, c.bbox[2] - c.bbox[0])
                orig_h = max(1, c.bbox[3] - c.bbox[1])
                out_w = max(1, oc.bbox[2] - oc.bbox[0])
                out_h = max(1, oc.bbox[3] - oc.bbox[1])
                ar_orig = orig_w / orig_h
                ar_out = out_w / out_h
                distortion = abs(ar_out - ar_orig) / ar_orig
                aspect_ratio_distortion = max(aspect_ratio_distortion, distortion)

    # 8. Zero Text-Vector Collisions
    collision_area = 0
    collision_boxes: list[tuple[int, int, int, int]] = []
    if text_boxes and vector_graphics:
        for tb in text_boxes:
            for vb in vector_graphics:
                ix0 = max(tb[0], vb[0])
                iy0 = max(tb[1], vb[1])
                ix1 = min(tb[2], vb[2])
                iy1 = min(tb[3], vb[3])
                if ix1 > ix0 and iy1 > iy0:
                    area = (ix1 - ix0) * (iy1 - iy0)
                    collision_area += area
                    collision_boxes.append((ix0, iy0, ix1, iy1))

    # 9. Horizontal Peer Baseline Alignment Delta
    eff_peer_groups = peer_baseline_groups
    if eff_peer_groups is None and isinstance(out_img, (str, Path)):
        eff_peer_groups = read_png_peer_baselines(out_img)
    peer_baseline_delta = 0.0
    if eff_peer_groups:
        for grp in eff_peer_groups:
            if len(grp) >= 2:
                peer_baseline_delta = max(
                    peer_baseline_delta, float(max(grp) - min(grp))
                )

    # 10. Generate Annotated Diff Overlay
    diff_overlay = generate_redline_diff(
        out_img=out,
        out_match_mask=out_match_mask,
        out_diff_mask=out_diff_mask,
        seams=seams_list,
        out_text_mask=out_text_mask,
        failed_containment_boxes=failed_containment_boxes,
        collision_boxes=collision_boxes,
        column_guides=column_guides,
    )

    details = {
        "total_eval_pixels": total_eval,
        "pixel_diff_count": diff_count,
        "pim": pim,
        "rpi": rpi,
        "column_alignment_delta": column_alignment_delta,
        "peer_baseline_delta": peer_baseline_delta,
        "containment_passed": containment_passed,
        "aspect_ratio_distortion": aspect_ratio_distortion,
        "collision_area": collision_area,
    }

    return RedlineReport(
        pim=pim,
        rpi=rpi,
        column_alignment_delta=column_alignment_delta,
        containment_passed=containment_passed,
        diff_overlay=diff_overlay,
        pixel_diff_count=diff_count,
        aspect_ratio_distortion=aspect_ratio_distortion,
        collision_area=collision_area,
        peer_baseline_delta=peer_baseline_delta,
        details=details,
    )
