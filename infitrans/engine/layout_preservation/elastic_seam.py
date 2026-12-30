"""Elastic Seam Shift Engine.

Authoritative implementation for M2:
1. 3-Slice Container Elastic Expansion (expand_container_3slice)
2. 1D Horizontal & Vertical Gutter Seam Insertion (insert_1d_gutter_seam, insert_1d_vertical_seam)
3. Background Sampling & Pattern Replication (sample_gutter_background)
4. Batch Multi-Seam Application with Descending Order Guarantee (apply_seams)
5. Forward Coordinate Mapping (map_point, map_bbox)
6. SeamRegistry Manager

Zero OpenCV (cv2) or scipy dependencies: Pure NumPy and Pillow (PIL).
"""

from __future__ import annotations

import logging
from typing import Literal
import numpy as np
from PIL import Image

from infitrans.engine.layout_preservation.models import SeamDescriptor

logger = logging.getLogger(__name__)


def compute_effective_cap_w(
    width: int,
    cap_w: int = 16,
    clamp_cap_w: bool = True,
) -> int:
    """Compute safe cap width ensuring caps do not exceed container bounds.

    Args:
        width: Total width of container in pixels.
        cap_w: Requested cap width in pixels (default: 16).
        clamp_cap_w: If True, clamp cap_w to width // 2 if too narrow.
                     If False, raise ValueError when width < 2 * cap_w.

    Returns:
        Effective integer cap width >= 0.
    """
    if width <= 0:
        raise ValueError(f"Container width must be positive, got {width}")
    if cap_w < 0:
        raise ValueError(f"cap_w must be non-negative, got {cap_w}")

    if 2 * cap_w > width:
        if clamp_cap_w:
            effective = max(0, width // 2)
            logger.debug(
                "Clamping requested cap_w=%d to %d for width=%d",
                cap_w,
                effective,
                width,
            )
            return effective
        raise ValueError(
            f"Container width {width} is too narrow for cap_w={cap_w} "
            f"(requires >= {2 * cap_w})"
        )
    return cap_w


def expand_container_3slice(
    crop: np.ndarray,
    target_w: int | None = None,
    cap_w: int | None = None,
    stretch_mode: Literal["bilinear", "nearest", "center_repeat", "repeat"] = "bilinear",
    clamp_cap_w: bool = True,
    *,
    target_width: int | None = None,
    cap_width: int | None = None,
) -> np.ndarray:
    """Expand or contract a container crop horizontally using 3-slice partitioning.

    Partitions container crop into:
    1. Left Cap: columns [0, cap_w) - preserved 100% bit-exact.
    2. Middle Seam: columns [cap_w, W - cap_w) - stretched to target_w - 2 * cap_w.
    3. Right Cap: columns [W - cap_w, W) - preserved 100% bit-exact.

    Assertions guaranteed:
        np.array_equal(result[:, :cap_w], crop[:, :cap_w]) == True
        np.array_equal(result[:, -cap_w:], crop[:, -cap_w:]) == True
        result.shape == (crop.shape[0], target_w, *crop.shape[2:])

    Args:
        crop: Input HxW or HxWxC uint8 array of container.
        target_w: Target width in pixels (must be >= 2 * cap_w). Also accepts target_width keyword.
        cap_w: Cap width in pixels for rounded corners / border walls (default: 16). Also accepts cap_width keyword.
        stretch_mode: Algorithm for expanding middle seam:
            - 'bilinear': Smooth linear interpolation via Pillow (best for gradients).
            - 'nearest': Nearest-neighbor sampling via NumPy (preserves exact palette).
            - 'center_repeat': Replicates the center column (best for flat borders/fills).
            - 'repeat': Periodically tiles the middle slice (best for textured dropzones).
        clamp_cap_w: If True, automatically clamp cap_w to W // 2 if crop is narrow.

    Returns:
        Expanded H x target_w [x C] uint8 array with bit-exact caps.
    """
    if target_w is None:
        target_w = target_width
    if target_w is None:
        raise ValueError("target_w or target_width is required")

    if cap_w is None:
        cap_w = cap_width if cap_width is not None else 16

    if not isinstance(crop, np.ndarray):
        crop = np.asarray(crop)

    if crop.ndim not in (2, 3):
        raise ValueError(f"Crop must be 2D or 3D array, got shape {crop.shape}")

    h, orig_w = crop.shape[:2]
    eff_cap_w = compute_effective_cap_w(orig_w, cap_w, clamp_cap_w=clamp_cap_w)

    if target_w < 2 * eff_cap_w:
        raise ValueError(
            f"target_w ({target_w}) must be at least 2 * cap_w ({2 * eff_cap_w})"
        )

    # Fast path: Identity
    if target_w == orig_w:
        return crop.copy()

    # Partition slices
    left_cap = crop[:, :eff_cap_w]
    right_cap = crop[:, orig_w - eff_cap_w :]
    mid_slice = crop[:, eff_cap_w : orig_w - eff_cap_w]

    orig_mid_w = orig_w - 2 * eff_cap_w
    target_mid_w = target_w - 2 * eff_cap_w

    # Handle zero-width middle seam in source
    if orig_mid_w == 0:
        if eff_cap_w > 0:
            fill_col = left_cap[:, -1:]
        else:
            fill_col = np.zeros((h, 1, *crop.shape[2:]), dtype=crop.dtype)
        resized_mid = np.repeat(fill_col, target_mid_w, axis=1)
    elif target_mid_w == 0:
        resized_mid = np.empty((h, 0, *crop.shape[2:]), dtype=crop.dtype)
    else:
        if stretch_mode == "bilinear":
            pil_mid = Image.fromarray(mid_slice)
            resized_pil = pil_mid.resize((target_mid_w, h), resample=Image.Resampling.BILINEAR)
            resized_mid = np.asarray(resized_pil, dtype=crop.dtype)
        elif stretch_mode == "nearest":
            indices = np.linspace(0, orig_mid_w - 1, target_mid_w).round().astype(np.intp)
            resized_mid = mid_slice[:, indices]
        elif stretch_mode == "center_repeat":
            center_idx = orig_mid_w // 2
            center_col = mid_slice[:, center_idx : center_idx + 1]
            resized_mid = np.repeat(center_col, target_mid_w, axis=1)
        elif stretch_mode == "repeat":
            indices = np.arange(target_mid_w) % orig_mid_w
            resized_mid = mid_slice[:, indices]
        else:
            raise ValueError(f"Unknown stretch_mode: {stretch_mode}")

    # Concatenate horizontal slices
    if eff_cap_w > 0:
        result = np.concatenate([left_cap, resized_mid, right_cap], axis=1)
    else:
        result = resized_mid

    # Invariant checks
    if eff_cap_w > 0:
        if not np.array_equal(result[:, :eff_cap_w], crop[:, :eff_cap_w]):
            raise ValueError("Left cap bit invariance violated")
        if not np.array_equal(result[:, -eff_cap_w:], crop[:, -eff_cap_w:]):
            raise ValueError("Right cap bit invariance violated")
    if result.shape[1] != target_w:
        raise ValueError(f"Output width mismatch: {result.shape[1]} != {target_w}")
    if result.shape[0] != h:
        raise ValueError(f"Output height mismatch: {result.shape[0]} != {h}")
    if result.dtype != crop.dtype:
        raise ValueError(f"Dtype mismatch: {result.dtype} != {crop.dtype}")

    return result


def sample_gutter_background(
    page: np.ndarray,
    coord: int,
    axis: Literal["y", "x"] = "y",
    window: int = 4,
) -> tuple[int, ...]:
    """Sample dominant neutral background color in the vicinity of a gutter seam.

    Args:
        page: HxWxC or HxW uint8 image array.
        coord: Seam coordinate along specified axis.
        axis: 'y' for horizontal gutter, 'x' for vertical gutter.
        window: Half-window size in pixels to sample around coord.

    Returns:
        RGB or RGBA tuple of sampled background color.
    """
    if not isinstance(page, np.ndarray):
        page = np.asarray(page)
    if page.ndim not in (2, 3):
        raise ValueError(f"Page must be 2D or 3D array, got shape {page.shape}")
    h, w = page.shape[:2]
    if axis == "y":
        y0 = max(0, coord - window)
        y1 = min(h, coord + window + 1)
        sample = page[y0:y1, :]
    elif axis == "x":
        x0 = max(0, coord - window)
        x1 = min(w, coord + window + 1)
        sample = page[:, x0:x1]
    else:
        raise ValueError(f"Invalid axis: {axis}")

    if sample.size == 0:
        return (255, 255, 255)

    if page.ndim == 2:
        median_val = int(np.median(sample))
        return (median_val,)

    spatial_flat = sample.reshape(-1, page.shape[-1])
    median_color = np.median(spatial_flat, axis=0).round().astype(np.uint8)
    return tuple(int(c) for c in median_color)


def insert_1d_gutter_seam(
    page: np.ndarray,
    seam_y: int,
    delta_y: int,
    bg_color: tuple[int, ...] | str | None = None,
) -> np.ndarray:
    """Insert a 1D horizontal elastic gutter band expanding vertically by delta_y.

    Partitions page into:
    1. Upstream Block (y < seam_y): Preserved 100% bit-exact at result[:seam_y].
    2. Elastic Seam Band (seam_y <= y < seam_y + delta_y): Neutral background fill.
    3. Downstream Block (y >= seam_y): Shifted rigidly by delta_y at result[seam_y + delta_y:].

    Assertions guaranteed:
        np.array_equal(result[:seam_y], page[:seam_y]) == True
        np.array_equal(result[seam_y + delta_y:], page[seam_y:]) == True
        result.shape == (page.shape[0] + delta_y, page.shape[1], *page.shape[2:])

    Args:
        page: Input HxW or HxWxC uint8 array.
        seam_y: Row coordinate where seam band is inserted (0 <= seam_y <= H).
        delta_y: Height in pixels of expansion band (delta_y >= 0).
        bg_color: Background fill color for seam band:
            - tuple (e.g. (244, 250, 251) for #f4fafb): solid broadcast.
            - "replicate": replicates seam row page[seam_y] across delta_y.
            - None: auto-sampled median color from gutter window.

    Returns:
        Expanded (H + delta_y) x W [x C] uint8 array with bit-exact blocks.
    """
    if not isinstance(page, np.ndarray):
        page = np.asarray(page)
    if page.ndim not in (2, 3):
        raise ValueError(f"Page must be 2D or 3D array, got shape {page.shape}")
    h, w = page.shape[:2]
    if delta_y < 0:
        raise ValueError(f"delta_y must be non-negative, got {delta_y}")
    if not (0 <= seam_y <= h):
        raise ValueError(f"seam_y ({seam_y}) out of bounds [0, {h}]")

    # Fast path: Identity
    if delta_y == 0:
        return page.copy()

    # Pre-allocate output buffer
    out_shape = (h + delta_y, w) if page.ndim == 2 else (h + delta_y, w, page.shape[2])
    result = np.empty(out_shape, dtype=page.dtype)

    # 1. Upstream rigid copy (bit-exact)
    if seam_y > 0:
        result[:seam_y] = page[:seam_y]

    # 2. Downstream rigid copy (bit-exact shifted by delta_y)
    if seam_y < h:
        result[seam_y + delta_y :] = page[seam_y:]

    # 3. Elastic gutter band fill
    if bg_color == "replicate":
        ref_row_idx = min(seam_y, h - 1)
        ref_row = page[ref_row_idx : ref_row_idx + 1, :]
        result[seam_y : seam_y + delta_y, :] = np.repeat(ref_row, delta_y, axis=0)
    else:
        if bg_color is None:
            color_tuple = sample_gutter_background(page, seam_y, axis="y")
        else:
            color_tuple = bg_color

        fill_val = np.asarray(color_tuple, dtype=page.dtype)
        result[seam_y : seam_y + delta_y, :] = fill_val

    # Bit-exact invariant checks
    if seam_y > 0 and not np.array_equal(result[:seam_y], page[:seam_y]):
        raise ValueError("Upstream bit invariance violated")
    if seam_y < h and not np.array_equal(result[seam_y + delta_y :], page[seam_y:]):
        raise ValueError("Downstream bit invariance violated")
    if result.shape[0] != h + delta_y:
        raise ValueError("Height expansion delta violated")
    if result.shape[1] != w:
        raise ValueError("Width preservation violated")
    if result.dtype != page.dtype:
        raise ValueError("Dtype preservation violated")

    return result


def insert_1d_vertical_seam(
    page: np.ndarray,
    seam_x: int,
    delta_x: int,
    bg_color: tuple[int, ...] | str | None = None,
) -> np.ndarray:
    """Insert a 1D vertical elastic gutter band expanding horizontally by delta_x.

    Partitions page into:
    1. Left Block (x < seam_x): Preserved 100% bit-exact at result[:, :seam_x].
    2. Elastic Seam Band (seam_x <= x < seam_x + delta_x): Neutral background fill.
    3. Right Block (x >= seam_x): Shifted rigidly by delta_x at result[:, seam_x + delta_x:].

    Assertions guaranteed:
        np.array_equal(result[:, :seam_x], page[:, :seam_x]) == True
        np.array_equal(result[:, seam_x + delta_x:], page[:, seam_x:]) == True
        result.shape == (page.shape[0], page.shape[1] + delta_x, *page.shape[2:])

    Args:
        page: Input HxW or HxWxC uint8 array.
        seam_x: Column coordinate where seam band is inserted (0 <= seam_x <= W).
        delta_x: Width in pixels of expansion band (delta_x >= 0).
        bg_color: Background fill color for seam band.

    Returns:
        Expanded H x (W + delta_x) [x C] uint8 array with bit-exact blocks.
    """
    if not isinstance(page, np.ndarray):
        page = np.asarray(page)
    if page.ndim not in (2, 3):
        raise ValueError(f"Page must be 2D or 3D array, got shape {page.shape}")
    h, w = page.shape[:2]
    if delta_x < 0:
        raise ValueError(f"delta_x must be non-negative, got {delta_x}")
    if not (0 <= seam_x <= w):
        raise ValueError(f"seam_x ({seam_x}) out of bounds [0, {w}]")

    # Fast path: Identity
    if delta_x == 0:
        return page.copy()

    # Pre-allocate output buffer
    out_shape = (h, w + delta_x) if page.ndim == 2 else (h, w + delta_x, page.shape[2])
    result = np.empty(out_shape, dtype=page.dtype)

    # 1. Left rigid copy (bit-exact)
    if seam_x > 0:
        result[:, :seam_x] = page[:, :seam_x]

    # 2. Right rigid copy (bit-exact shifted by delta_x)
    if seam_x < w:
        result[:, seam_x + delta_x :] = page[:, seam_x:]

    # 3. Elastic gutter band fill
    if bg_color == "replicate":
        ref_col_idx = min(seam_x, w - 1)
        ref_col = page[:, ref_col_idx : ref_col_idx + 1]
        result[:, seam_x : seam_x + delta_x] = np.repeat(ref_col, delta_x, axis=1)
    else:
        if bg_color is None:
            color_tuple = sample_gutter_background(page, seam_x, axis="x")
        else:
            color_tuple = bg_color

        fill_val = np.asarray(color_tuple, dtype=page.dtype)
        result[:, seam_x : seam_x + delta_x] = fill_val

    # Bit-exact invariant checks
    if seam_x > 0 and not np.array_equal(result[:, :seam_x], page[:, :seam_x]):
        raise ValueError("Left block bit invariance violated")
    if seam_x < w and not np.array_equal(result[:, seam_x + delta_x :], page[:, seam_x:]):
        raise ValueError("Right block bit invariance violated")
    if result.shape[1] != w + delta_x:
        raise ValueError("Width expansion delta violated")
    if result.shape[0] != h:
        raise ValueError("Height preservation violated")
    if result.dtype != page.dtype:
        raise ValueError("Dtype preservation violated")

    return result


def apply_container_3slice_seam(
    page: np.ndarray,
    bbox: tuple[int, int, int, int],
    delta_w: int,
    cap_w: int = 16,
    stretch_mode: Literal["bilinear", "nearest", "center_repeat", "repeat"] = "bilinear",
    obstacles: list[tuple[int, int, int, int]] | None = None,
) -> tuple[np.ndarray, SeamDescriptor]:
    """Expand a container within a page canvas using 3-slice scaling.

    Args:
        page: Input HxW or HxWxC uint8 array.
        bbox: (x0, y0, x1, y1) bounding box of container.
        delta_w: Width expansion delta in pixels.
        cap_w: Cap width in pixels.
        stretch_mode: Interpolation algorithm for middle slice.
        obstacles: Optional list of sibling control bboxes that must not be clobbered.

    Returns:
        Tuple of (modified_canvas, SeamDescriptor).
    """
    if not isinstance(page, np.ndarray):
        page = np.asarray(page)
    if page.ndim not in (2, 3):
        raise ValueError(f"Page must be 2D or 3D array, got shape {page.shape}")
    h, w = page.shape[:2]
    x0, y0, x1, y1 = bbox
    if x0 < 0 or y0 < 0 or x1 > w or y1 > h or x0 >= x1 or y0 >= y1:
        raise ValueError(f"Container bbox {bbox} out of canvas bounds (0, 0, {w}, {h})")
    orig_w = x1 - x0
    target_w = orig_w + delta_w
    if x0 + target_w > w:
        raise ValueError(
            f"3-slice expansion target right edge ({x0 + target_w}) exceeds canvas width ({w})"
        )
    if delta_w > 0 and obstacles:
        exp_x0, exp_x1 = x1, x0 + target_w
        for ox0, oy0, ox1, oy1 in obstacles:
            if (ox0, oy0, ox1, oy1) == bbox:
                continue
            if max(exp_x0, ox0) < min(exp_x1, ox1) and max(y0, oy0) < min(y1, oy1):
                raise ValueError(
                    f"3-slice expansion [{exp_x0}, {y0}, {exp_x1}, {y1}] collides with sibling {ox0, oy0, ox1, oy1}"
                )

    crop = page[y0:y1, x0:x1]
    expanded_crop = expand_container_3slice(
        crop=crop,
        target_w=target_w,
        cap_w=cap_w,
        stretch_mode=stretch_mode,
    )

    out_canvas = page.copy()
    out_canvas[y0:y1, x0 : x0 + target_w] = expanded_crop

    seam = SeamDescriptor(
        seam_type="container_3slice",
        axis="x",
        coord=x0,
        delta=delta_w,
        bbox=(x0, y0, x1, y1),
        cap_w=cap_w,
    )

    return out_canvas, seam


def apply_seams(
    page: np.ndarray,
    seams: list[SeamDescriptor],
    bg_color: tuple[int, ...] | str | None = None,
    stretch_mode: Literal["bilinear", "nearest", "center_repeat", "repeat"] = "bilinear",
    obstacles: list[tuple[int, int, int, int]] | None = None,
) -> np.ndarray:
    """Apply a list of SeamDescriptors to an image canvas.

    Execution order guarantee:
    1. Container 3-slice expansions are spliced on their source bounding boxes.
    2. Horizontal gutter seams are applied in DESCENDING ORDER of seam_y.
       Descending order guarantees that each seam coordinate in the source canvas
       matches its exact insertion index in the evolving canvas.
    3. Vertical gutter seams are applied in DESCENDING ORDER of seam_x.

    Args:
        page: Input HxW or HxWxC uint8 array.
        seams: List of SeamDescriptor objects.
        bg_color: Background color for gutter bands.
        stretch_mode: Interpolation mode for 3-slice containers.
        obstacles: Optional list of sibling control bboxes that must not be clobbered.

    Returns:
        Fully expanded canvas with 100% bit-exact invariance outside seams.
    """
    if not isinstance(page, np.ndarray):
        page = np.asarray(page)
    if page.ndim not in (2, 3):
        raise ValueError(f"Page must be 2D or 3D array, got shape {page.shape}")
    current = page.copy()
    ch, cw = current.shape[:2]

    # Phase 1: Apply container 3-slice expansions
    container_seams = [s for s in seams if s.seam_type == "container_3slice" and s.bbox is not None]
    sibling_boxes = list(obstacles or []) + [s.bbox for s in container_seams if s.bbox is not None]
    for s in container_seams:
        bx0, by0, bx1, by1 = s.bbox  # type: ignore
        if bx0 < 0 or by0 < 0 or bx1 > cw or by1 > ch or bx0 >= bx1 or by0 >= by1:
            raise ValueError(f"Container bbox {s.bbox} out of canvas bounds (0, 0, {cw}, {ch})")
        orig_w = bx1 - bx0
        target_w = orig_w + s.delta
        if bx0 + target_w > cw:
            raise ValueError(
                f"3-slice expansion target right edge ({bx0 + target_w}) exceeds canvas width ({cw})"
            )
        if s.delta > 0:
            exp_x0, exp_x1 = bx1, bx0 + target_w
            for ox0, oy0, ox1, oy1 in sibling_boxes:
                if (ox0, oy0, ox1, oy1) == s.bbox:
                    continue
                if max(exp_x0, ox0) < min(exp_x1, ox1) and max(by0, oy0) < min(by1, oy1):
                    raise ValueError(
                        f"3-slice expansion [{exp_x0}, {by0}, {exp_x1}, {by1}] collides with sibling {ox0, oy0, ox1, oy1}"
                    )
        crop = current[by0:by1, bx0:bx1]
        expanded_crop = expand_container_3slice(
            crop=crop,
            target_w=target_w,
            cap_w=s.cap_w,
            stretch_mode=stretch_mode,
        )
        current[by0:by1, bx0 : bx0 + target_w] = expanded_crop

    # Phase 2: Apply horizontal gutter seams (descending order of coord)
    h_seams = [
        s for s in seams
        if s.seam_type in ("horizontal_gutter", "1d_gutter") or (s.axis == "y" and s.seam_type != "container_3slice")
    ]
    h_seams_sorted = sorted(h_seams, key=lambda s: s.coord, reverse=True)
    for s in h_seams_sorted:
        current = insert_1d_gutter_seam(current, seam_y=s.coord, delta_y=s.delta, bg_color=bg_color)

    # Phase 3: Apply vertical gutter seams (descending order of coord)
    v_seams = [
        s for s in seams
        if s.seam_type in ("vertical_gutter", "1d_vertical") or (s.axis == "x" and s.seam_type != "container_3slice")
    ]
    v_seams_sorted = sorted(v_seams, key=lambda s: s.coord, reverse=True)
    for s in v_seams_sorted:
        current = insert_1d_vertical_seam(current, seam_x=s.coord, delta_x=s.delta, bg_color=bg_color)

    return current


def map_point(
    pt: tuple[float, float],
    seams: list[SeamDescriptor],
) -> tuple[float, float]:
    """Map a 2D source point (x, y) through a list of forward seam transformations.

    Exact mirror of redline.py:_map_point for 100% consistency with verification rubric.

    Args:
        pt: Source coordinates (x, y).
        seams: List of SeamDescriptors.

    Returns:
        Transformed coordinates (x', y').
    """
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


def map_bbox(
    bbox: tuple[int, int, int, int],
    seams: list[SeamDescriptor],
) -> tuple[int, int, int, int]:
    """Map a bounding box (x0, y0, x1, y1) through forward seam transformations.

    Args:
        bbox: Source bounding box (x0, y0, x1, y1).
        seams: List of SeamDescriptors.

    Returns:
        Transformed bounding box (x0', y0', x1', y1').
    """
    x0, y0, x1, y1 = bbox
    mx0, my0 = map_point((float(x0), float(y0)), seams)
    mx1, my1 = map_point((float(x1), float(y1)), seams)
    return (int(round(mx0)), int(round(my0)), int(round(mx1)), int(round(my1)))


class SeamRegistry:
    """Manager for recording, managing, and applying elastic seams."""

    def __init__(self) -> None:
        self._seams: list[SeamDescriptor] = []

    @property
    def seams(self) -> list[SeamDescriptor]:
        """Return shallow copy of registered seams."""
        return list(self._seams)

    def register_horizontal_gutter(self, coord: int, delta: int) -> SeamDescriptor:
        """Register a 1D horizontal gutter expansion band."""
        seam = SeamDescriptor(
            seam_type="horizontal_gutter",
            axis="y",
            coord=coord,
            delta=delta,
        )
        self._seams.append(seam)
        return seam

    def register_vertical_gutter(self, coord: int, delta: int) -> SeamDescriptor:
        """Register a 1D vertical gutter expansion band."""
        seam = SeamDescriptor(
            seam_type="vertical_gutter",
            axis="x",
            coord=coord,
            delta=delta,
        )
        self._seams.append(seam)
        return seam

    def register_container_3slice(
        self,
        bbox: tuple[int, int, int, int],
        delta: int,
        cap_w: int = 16,
    ) -> SeamDescriptor:
        """Register a 3-slice container horizontal expansion."""
        seam = SeamDescriptor(
            seam_type="container_3slice",
            axis="x",
            coord=bbox[0],
            delta=delta,
            bbox=bbox,
            cap_w=cap_w,
        )
        self._seams.append(seam)
        return seam

    def map_point(self, pt: tuple[float, float]) -> tuple[float, float]:
        """Forward map a point through all registered seams."""
        return map_point(pt, self._seams)

    def map_bbox(self, bbox: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
        """Forward map a bounding box through all registered seams."""
        return map_bbox(bbox, self._seams)

    def apply(
        self,
        page: np.ndarray,
        bg_color: tuple[int, ...] | str | None = None,
        stretch_mode: Literal["bilinear", "nearest", "center_repeat", "repeat"] = "bilinear",
        obstacles: list[tuple[int, int, int, int]] | None = None,
    ) -> np.ndarray:
        """Apply all registered seams to an image canvas."""
        return apply_seams(
            page,
            self._seams,
            bg_color=bg_color,
            stretch_mode=stretch_mode,
            obstacles=obstacles,
        )

    def clear(self) -> None:
        """Clear all registered seams."""
        self._seams.clear()
