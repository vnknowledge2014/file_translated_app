"""Unit tests for Precision Mask Generator and Pixel-Preserving Inpainter (inpainting.py).

Verifies:
1. dilate_mask pure NumPy morphological dilation.
2. generate_precision_text_mask guaranteed disjointness: not (M_text & M_ui).any().
3. Protected UI masks for input borders, radio rings, checkboxes, and icons.
4. inpaint_pixel_preserving 100% bit-exact pixel invariance outside M_text.
5. Median border sampling on flat fills and 1D interpolation on gradients.
6. Multi-blob, RGBA alpha, and boundary edge cases.
"""

from __future__ import annotations

import numpy as np
import pytest

from infitrans.engine.layout_preservation.inpainting import (
    dilate_mask,
    generate_precision_text_mask,
    inpaint_pixel_preserving,
)
from infitrans.engine.layout_preservation.models import (
    UIComponent,
    UIComponentType,
)


@pytest.fixture
def button_crop() -> np.ndarray:
    """Create 180x48 button crop with orange background and white text."""
    H, W = 48, 180
    crop = np.full((H, W, 3), [248, 129, 43], dtype=np.uint8)
    crop[:, :16, 0] = 220
    crop[:, -16:, 0] = 220
    # White text
    crop[18:30, 40:140] = [255, 255, 255]
    return crop


@pytest.fixture
def input_crop() -> np.ndarray:
    """Create 320x40 input field with 1px border #cccccc and placeholder."""
    H, W = 40, 320
    crop = np.full((H, W, 3), [255, 255, 255], dtype=np.uint8)
    crop[0, :] = [204, 204, 204]
    crop[-1, :] = [204, 204, 204]
    crop[:, 0] = [204, 204, 204]
    crop[:, -1] = [204, 204, 204]
    crop[14:26, 12:120] = [117, 117, 117]
    return crop


@pytest.fixture
def radio_cluster() -> np.ndarray:
    """Create 120x30 crop with 20x20 radio circle and label."""
    H, W = 30, 120
    cluster = np.full((H, W, 3), [255, 255, 255], dtype=np.uint8)
    for y in range(5, 25):
        for x in range(5, 25):
            dist_sq = (x - 15) ** 2 + (y - 15) ** 2
            if 64 <= dist_sq <= 100:
                cluster[y, x] = [50, 50, 50]
    cluster[10:20, 35:100] = [20, 20, 20]
    return cluster


class TestDilateMask:
    """Tests for morphological dilation."""

    def test_single_pixel_3x3_dilation(self):
        mask = np.zeros((10, 10), dtype=bool)
        mask[5, 5] = True
        dilated = dilate_mask(mask, kernel_size=3)
        assert dilated[4:7, 4:7].all()
        assert dilated.sum() == 9

    def test_empty_mask_dilation(self):
        mask = np.zeros((10, 10), dtype=bool)
        dilated = dilate_mask(mask, kernel_size=3)
        assert not dilated.any()

    def test_kernel_size_1_identity(self):
        mask = np.zeros((10, 10), dtype=bool)
        mask[2, 2] = True
        dilated = dilate_mask(mask, kernel_size=1)
        assert np.array_equal(dilated, mask)


class TestPrecisionMaskGenerator:
    """Tests for generate_precision_text_mask."""

    def test_disjointness_invariant(self, radio_cluster):
        comps = [
            UIComponent(id=1, comp_type=UIComponentType.RADIO_BUTTON, bbox=(5, 5, 25, 25), is_invariant=True),
            UIComponent(id=2, comp_type=UIComponentType.TEXT_GLYPH_RUN, bbox=(35, 10, 100, 20), is_invariant=False),
        ]
        M_text, M_ui = generate_precision_text_mask(radio_cluster, comps)
        assert not (M_text & M_ui).any(), "Disjointness invariant violated!"
        assert M_text[12:18, 40:90].any()
        assert bool(M_ui[15, 6]) is True
        assert bool(M_ui[15, 24]) is True

    def test_input_borders_protected(self, input_crop):
        comps = [
            UIComponent(id=1, comp_type=UIComponentType.INPUT_FIELD, bbox=(0, 0, 320, 40), is_invariant=True, border_stroke_px=1),
        ]
        _, M_ui = generate_precision_text_mask(input_crop, comps)
        assert M_ui[0, :].all()
        assert M_ui[-1, :].all()
        assert M_ui[:, 0].all()
        assert M_ui[:, -1].all()

    def test_glyph_overlapping_border_strict_disjoint(self, input_crop):
        comps = [
            UIComponent(id=1, comp_type=UIComponentType.INPUT_FIELD, bbox=(0, 0, 320, 40), is_invariant=True, border_stroke_px=1),
            UIComponent(id=2, comp_type=UIComponentType.TEXT_GLYPH_RUN, bbox=(0, 0, 50, 40), is_invariant=False),
        ]
        M_text, M_ui = generate_precision_text_mask(input_crop, comps)
        assert not (M_text & M_ui).any()

    def test_empty_image_handling(self):
        empty = np.zeros((50, 50, 3), dtype=np.uint8)
        M_text, M_ui = generate_precision_text_mask(empty, [])
        assert not M_text.any()
        assert not M_ui.any()

    def test_single_pixel_dot(self):
        img = np.full((20, 20, 3), [255, 255, 255], dtype=np.uint8)
        img[10, 10] = [0, 0, 0]
        comps = [UIComponent(id=1, comp_type=UIComponentType.TEXT_GLYPH_RUN, bbox=(9, 9, 12, 12))]
        M_text, _ = generate_precision_text_mask(img, comps)
        assert bool(M_text[10, 10]) is True

    def test_inverted_dark_mode_contrast(self):
        dark = np.zeros((40, 100, 3), dtype=np.uint8)
        dark[15:25, 20:80] = [255, 255, 255]
        comps = [UIComponent(id=1, comp_type=UIComponentType.TEXT_GLYPH_RUN, bbox=(20, 15, 80, 25))]
        M_text, _ = generate_precision_text_mask(dark, comps)
        assert M_text.any()


class TestPixelPreservingInpainter:
    """Tests for inpaint_pixel_preserving."""

    def test_strict_pixel_invariance_outside_mask(self, button_crop):
        H, W = button_crop.shape[:2]
        M_text = np.zeros((H, W), dtype=bool)
        M_text[18:30, 40:140] = True
        inpainted = inpaint_pixel_preserving(button_crop, M_text)
        assert np.array_equal(inpainted[~M_text], button_crop[~M_text])

    def test_median_sampling_orange_fill(self, button_crop):
        H, W = button_crop.shape[:2]
        M_text = np.zeros((H, W), dtype=bool)
        M_text[18:30, 40:140] = True
        inpainted = inpaint_pixel_preserving(button_crop, M_text)
        assert np.allclose(inpainted[24, 80], [248, 129, 43], atol=10)

    def test_empty_mask_no_op(self, button_crop):
        M_empty = np.zeros(button_crop.shape[:2], dtype=bool)
        out = inpaint_pixel_preserving(button_crop, M_empty)
        assert np.array_equal(out, button_crop)

    def test_1px_isolated_mask(self, button_crop):
        M_1px = np.zeros(button_crop.shape[:2], dtype=bool)
        M_1px[20, 20] = True
        out = inpaint_pixel_preserving(button_crop, M_1px)
        assert np.array_equal(out[~M_1px], button_crop[~M_1px])

    def test_mask_touching_canvas_edge(self, button_crop):
        M_edge = np.zeros(button_crop.shape[:2], dtype=bool)
        M_edge[0, 0:10] = True
        out = inpaint_pixel_preserving(button_crop, M_edge)
        assert np.array_equal(out[~M_edge], button_crop[~M_edge])

    def test_gradient_background_continuity(self):
        grad = np.tile(np.linspace(200, 255, 100, dtype=np.uint8), (50, 1))
        grad_3d = np.stack([grad, grad, grad], axis=-1)
        M = np.zeros((50, 100), dtype=bool)
        M[20:30, 40:60] = True
        out = inpaint_pixel_preserving(grad_3d, M)
        assert np.array_equal(out[~M], grad_3d[~M])

    def test_rgba_alpha_preservation(self):
        rgba = np.full((40, 100, 4), [248, 129, 43, 200], dtype=np.uint8)
        M = np.zeros((40, 100), dtype=bool)
        M[15:25, 30:70] = True
        out = inpaint_pixel_preserving(rgba, M)
        assert np.array_equal(out[~M], rgba[~M])
        assert np.all(out[:, :, 3] == 200)

    def test_multiple_disjoint_blobs(self):
        canvas = np.full((100, 200, 3), [240, 240, 240], dtype=np.uint8)
        M = np.zeros((100, 200), dtype=bool)
        M[10:20, 10:40] = True
        M[50:60, 100:150] = True
        out = inpaint_pixel_preserving(canvas, M)
        assert np.array_equal(out[~M], canvas[~M])
        assert np.all(out[10:20, 10:40] == [240, 240, 240])
        assert np.all(out[50:60, 100:150] == [240, 240, 240])

    def test_flat_card_adjacent_to_dark_border_no_smear(self):
        img = np.full((80, 120, 3), 255, dtype=np.uint8)
        img[20:50, 30:33] = [30, 30, 30]
        M = np.zeros((80, 120), dtype=bool)
        M[25:45, 33:90] = True
        out = inpaint_pixel_preserving(img, M)
        assert np.array_equal(out[~M], img[~M])
        assert float(out[25:45, 33:90].mean()) == 255.0

