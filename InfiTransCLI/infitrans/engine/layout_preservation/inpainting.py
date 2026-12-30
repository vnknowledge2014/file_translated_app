"""Precision Disjoint Mask Generator and Pixel-Preserving Inpainter.

Pure NumPy and Pillow implementation (zero OpenCV cv2 or scipy dependencies).
"""

from __future__ import annotations

import logging
import numpy as np

from infitrans.engine.layout_preservation.models import (
    UIComponent,
    UIComponentType,
)

logger = logging.getLogger(__name__)


def dilate_mask(mask: np.ndarray, kernel_size: int = 3) -> np.ndarray:
    """Pure NumPy binary morphological dilation with kxk square kernel."""
    if not isinstance(mask, np.ndarray):
        mask = np.asarray(mask, dtype=bool)
    if mask.ndim != 2:
        raise ValueError(f"mask must be a 2D array, got shape {mask.shape}")
    if kernel_size <= 1 or not np.any(mask):
        return mask.copy()
    r = kernel_size // 2
    h, w = mask.shape
    padded = np.pad(mask, r, mode="constant", constant_values=False)
    dilated = np.zeros_like(mask, dtype=bool)
    for dy in range(-r, r + 1):
        for dx in range(-r, r + 1):
            dilated |= padded[r + dy : r + dy + h, r + dx : r + dx + w]
    return dilated


def generate_precision_text_mask(
    image: np.ndarray,
    components: list[UIComponent],
    dilation_kernel_size: int = 3,
) -> tuple[np.ndarray, np.ndarray]:
    """Generate precision text mask M_text and protected UI mask M_ui.

    Guarantees:
    - not (M_text & M_ui).any() (strictly disjoint)
    - M_ui protects borders of input fields, radio rings, checkboxes, and icons.
    - M_text swallows anti-aliasing halos while clipped against M_ui.
    """
    if not isinstance(image, np.ndarray):
        image = np.asarray(image)
    if image.ndim not in (2, 3):
        raise ValueError(f"image must be 2D or 3D array, got shape {image.shape}")
    h, w = image.shape[:2]
    M_ui = np.zeros((h, w), dtype=bool)
    M_text_raw = np.zeros((h, w), dtype=bool)

    if h == 0 or w == 0 or not components:
        return M_text_raw, M_ui

    if image.ndim == 2:
        image = np.stack([image] * 3, axis=-1)
    elif image.ndim == 3 and image.shape[2] == 1:
        image = np.repeat(image, 3, axis=-1)

    # 1. Rasterize protected UI elements into M_ui
    for c in components:
        is_text = c.comp_type in (UIComponentType.TEXT_GLYPH_RUN, UIComponentType.TEXT) or (not c.is_invariant)
        if is_text:
            continue
        if c.comp_type in (UIComponentType.WHITE_CARD, UIComponentType.CARD):
            continue

        x0, y0, x1, y1 = c.bbox
        x0, x1 = max(0, min(w, x0)), max(0, min(w, x1))
        y0, y1 = max(0, min(h, y0)), max(0, min(h, y1))
        if x1 <= x0 or y1 <= y0:
            continue

        stroke = max(1, getattr(c, "border_stroke_px", 1))

        if c.comp_type in (UIComponentType.INPUT_FIELD, UIComponentType.INPUT):
            M_ui[y0 : min(h, y0 + stroke), x0:x1] = True
            M_ui[max(0, y1 - stroke) : y1, x0:x1] = True
            M_ui[y0:y1, x0 : min(w, x0 + stroke)] = True
            M_ui[y0:y1, max(0, x1 - stroke) : x1] = True

        elif c.comp_type in (UIComponentType.RADIO_BUTTON, UIComponentType.RADIO):
            cx = (x0 + x1) / 2.0
            cy = (y0 + y1) / 2.0
            outer_r = min(x1 - x0, y1 - y0) / 2.0
            inner_r = max(0.0, outer_r - max(2.0, float(stroke)))
            Y, X = np.ogrid[y0:y1, x0:x1]
            dist_sq = (X - cx) ** 2 + (Y - cy) ** 2
            ring = (dist_sq >= (inner_r - 0.5) ** 2) & (dist_sq <= (outer_r + 0.5) ** 2)
            M_ui[y0:y1, x0:x1] |= ring
            crop = image[y0:y1, x0:x1]
            if crop.size > 0:
                corners = np.concatenate([crop[0, :2], crop[-1, :2], crop[0, -2:], crop[-1, -2:]], axis=0)
                bg_color = np.median(corners, axis=0)
                ink = np.max(np.abs(crop.astype(int) - bg_color.astype(int)), axis=-1) > 20
                M_ui[y0:y1, x0:x1] |= ink

        elif c.comp_type == UIComponentType.CHECKBOX:
            M_ui[y0 : min(h, y0 + stroke), x0:x1] = True
            M_ui[max(0, y1 - stroke) : y1, x0:x1] = True
            M_ui[y0:y1, x0 : min(w, x0 + stroke)] = True
            M_ui[y0:y1, max(0, x1 - stroke) : x1] = True
            crop = image[y0:y1, x0:x1]
            if crop.size > 0:
                corners = np.concatenate([crop[0, :2], crop[-1, :2], crop[0, -2:], crop[-1, -2:]], axis=0)
                bg_color = np.median(corners, axis=0)
                ink = np.max(np.abs(crop.astype(int) - bg_color.astype(int)), axis=-1) > 20
                M_ui[y0:y1, x0:x1] |= ink

        elif c.comp_type == UIComponentType.ICON:
            crop = image[y0:y1, x0:x1]
            if crop.size > 0:
                corners = np.concatenate([crop[0, :2], crop[-1, :2], crop[0, -2:], crop[-1, -2:]], axis=0)
                bg_color = np.median(corners, axis=0)
                ink = np.max(np.abs(crop.astype(int) - bg_color.astype(int)), axis=-1) > 20
                M_ui[y0:y1, x0:x1] |= ink

        elif c.is_invariant:
            M_ui[y0 : min(h, y0 + stroke), x0:x1] = True
            M_ui[max(0, y1 - stroke) : y1, x0:x1] = True
            M_ui[y0:y1, x0 : min(w, x0 + stroke)] = True
            M_ui[y0:y1, max(0, x1 - stroke) : x1] = True

    # 2. Extract precision text glyphs
    for c in components:
        is_text = c.comp_type in (UIComponentType.TEXT_GLYPH_RUN, UIComponentType.TEXT) or (not c.is_invariant)
        if not is_text:
            continue

        x0, y0, x1, y1 = c.bbox
        x0, x1 = max(0, min(w, x0)), max(0, min(w, x1))
        y0, y1 = max(0, min(h, y0)), max(0, min(h, y1))
        if x1 <= x0 or y1 <= y0:
            continue

        crop = image[y0:y1, x0:x1]
        if crop.size == 0:
            continue

        pad = 2
        samples = []
        if y0 > 0:
            samples.append(image[max(0, y0 - pad) : y0, max(0, x0 - pad) : min(w, x1 + pad)])
        if y1 < h:
            samples.append(image[y1 : min(h, y1 + pad), max(0, x0 - pad) : min(w, x1 + pad)])
        if x0 > 0:
            samples.append(image[y0:y1, max(0, x0 - pad) : x0])
        if x1 < w:
            samples.append(image[y0:y1, x1 : min(w, x1 + pad)])

        valid_samples = [s.reshape(-1, s.shape[-1]) for s in samples if s.size > 0]
        if valid_samples:
            ring_pixels = np.concatenate(valid_samples, axis=0)
            bg = np.median(ring_pixels, axis=0)
        else:
            top = crop[0, :]
            bot = crop[-1, :]
            left = crop[:, 0]
            right = crop[:, -1]
            perim = np.concatenate([top, bot, left, right], axis=0)
            bg = np.median(perim, axis=0)

        diff = np.max(np.abs(crop.astype(int) - bg.astype(int)), axis=-1)
        max_d = np.max(diff) if diff.size > 0 else 0
        thresh = max(18.0, 0.20 * max_d) if max_d > 10 else 18.0
        glyph_mask = diff >= thresh

        M_text_raw[y0:y1, x0:x1] |= glyph_mask

    # 3. Morphological dilation for anti-aliasing
    if dilation_kernel_size > 1 and np.any(M_text_raw):
        M_text_dilated = dilate_mask(M_text_raw, dilation_kernel_size)
    else:
        M_text_dilated = M_text_raw.copy()

    # 4. Strict disjointness guarantee
    M_text = M_text_dilated & (~M_ui)
    if (M_text & M_ui).any():
        raise ValueError("Strict disjointness invariant violated: M_text & M_ui not disjoint!")
    return M_text, M_ui


def inpaint_pixel_preserving(image: np.ndarray, M_text: np.ndarray) -> np.ndarray:
    """Inpaint text glyph regions while guaranteeing 100% bit-exact pixel match outside M_text.

    Delegates to the vectorized 2D harmonic gradient-aware inpainter
    (:func:`inpaint_2d.inpaint_harmonic_2d`), preserving exact pixels outside
    ``M_text`` across flat UI fills, linear/diagonal/curved gradients, and
    textured/aged paper scans.

    Guarantees:
    - np.array_equal(result[~M_text], image[~M_text]) == True
    """
    from infitrans.engine.layout_preservation.inpaint_2d import (  # noqa: PLC0415
        inpaint_harmonic_2d,
    )

    return inpaint_harmonic_2d(image, M_text)
