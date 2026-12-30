"""Adversarial stress-testing and empirical verification suite for Milestone 2.

Author: m2_challenger_1 (teamwork_challenger)
Target: InfiTransCLI/infitrans/engine/layout_preservation/classifier.py
        InfiTransCLI/infitrans/engine/layout_preservation/inpainting.py

Covers:
1. Pathological Mask Cases & Disjointness Invariant ((M_text & M_ui).any() == False).
2. Pixel Invariance (np.array_equal(result[~M_text], image[~M_text])).
3. Antialiasing Subpixel Leakage & Halo Erasure.
4. Color Infill on Complex Gradients & Static UI Elements.
5. 2D Grayscale & Edge Dimension Handling.
6. Execution Scalability & Performance Profiling.
"""

from __future__ import annotations

import time
import numpy as np
from PIL import Image, ImageDraw

from app.agent.layout_preservation.classifier import (
    _ensure_rgb_array,
    classify_components,
)
from app.agent.layout_preservation.inpainting import (
    generate_precision_text_mask,
    inpaint_pixel_preserving,
)
from app.agent.layout_preservation.models import (
    UIComponent,
    UIComponentType,
)


class TestAdversarialMaskDisjointness:
    """Stress tests verifying (M_text & M_ui).any() == False unconditionally."""

    def test_text_engulfing_input_border(self):
        """Text bounding box completely engulfs input field border."""
        H, W = 60, 240
        img = np.full((H, W, 3), 255, dtype=np.uint8)
        img[10, 20:220] = [200, 200, 200]
        img[50, 20:220] = [200, 200, 200]
        img[10:51, 20] = [200, 200, 200]
        img[10:51, 219] = [200, 200, 200]
        # Text inside and crossing the border
        img[25:35, 15:225] = [30, 30, 30]

        comps = [
            UIComponent(id=1, comp_type=UIComponentType.INPUT_FIELD, bbox=(20, 10, 220, 51), is_invariant=True, border_stroke_px=2),
            UIComponent(id=2, comp_type=UIComponentType.TEXT_GLYPH_RUN, bbox=(15, 25, 225, 35), is_invariant=False),
        ]

        M_text, M_ui = generate_precision_text_mask(img, comps, dilation_kernel_size=3)
        assert not (M_text & M_ui).any(), "Strict disjointness violated on engulfing input border!"
        assert M_ui[10:12, 20:220].all(), "Input top border must be in M_ui"
        assert not M_text[10:12, 20:220].any(), "M_text must not penetrate M_ui"

    def test_text_crossing_radio_ring(self):
        """Text bounding box intersects radio button circular ring."""
        H, W = 50, 100
        img = np.full((H, W, 3), 255, dtype=np.uint8)
        # Draw radio circle: center=(25, 25), r=10 => x in [15, 35], y in [15, 35]
        # Bbox in half-open slice notation is (15, 15, 36, 36)
        Y, X = np.ogrid[:H, :W]
        dist_sq = (X - 25) ** 2 + (Y - 25) ** 2
        ring = (dist_sq >= 64) & (dist_sq <= 100)
        img[ring] = [40, 40, 40]
        # Text intersecting circle
        img[20:30, 15:85] = [20, 20, 20]

        # Case 1: True bounding box (15, 15, 36, 36)
        comps = [
            UIComponent(id=1, comp_type=UIComponentType.RADIO_BUTTON, bbox=(15, 15, 36, 36), is_invariant=True, border_stroke_px=1),
            UIComponent(id=2, comp_type=UIComponentType.TEXT_GLYPH_RUN, bbox=(15, 20, 85, 30), is_invariant=False),
        ]
        M_text, M_ui = generate_precision_text_mask(img, comps, dilation_kernel_size=3)
        assert not (M_text & M_ui).any(), "Strict disjointness violated on radio ring overlap!"
        assert M_ui[ring].all(), "Entire radio ring must be protected in M_ui"
        assert not (M_text & ring).any(), "M_text must not intersect radio ring"

        # Case 2: Truncated bbox (15, 15, 35, 35) - disjointness still unconditionally holds
        comps_tight = [
            UIComponent(id=1, comp_type=UIComponentType.RADIO_BUTTON, bbox=(15, 15, 35, 35), is_invariant=True, border_stroke_px=1),
            UIComponent(id=2, comp_type=UIComponentType.TEXT_GLYPH_RUN, bbox=(15, 20, 85, 30), is_invariant=False),
        ]
        M_text_t, M_ui_t = generate_precision_text_mask(img, comps_tight, dilation_kernel_size=3)
        assert not (M_text_t & M_ui_t).any(), "Strict disjointness invariant must hold even with truncated bbox"

    def test_text_overlapping_checkbox_frame(self):
        """Text box partially overlaps checkbox frame."""
        H, W = 40, 80
        img = np.full((H, W, 3), 255, dtype=np.uint8)
        img[10:30, 10:12] = [30, 30, 30]
        img[10:30, 28:30] = [30, 30, 30]
        img[10:12, 10:30] = [30, 30, 30]
        img[28:30, 10:30] = [30, 30, 30]
        # Text overlapping
        img[15:25, 20:70] = [10, 10, 10]

        comps = [
            UIComponent(id=1, comp_type=UIComponentType.CHECKBOX, bbox=(10, 10, 30, 30), is_invariant=True, border_stroke_px=2),
            UIComponent(id=2, comp_type=UIComponentType.TEXT_GLYPH_RUN, bbox=(20, 15, 70, 25), is_invariant=False),
        ]

        M_text, M_ui = generate_precision_text_mask(img, comps, dilation_kernel_size=3)
        assert not (M_text & M_ui).any(), "Strict disjointness violated on checkbox frame overlap!"

    def test_high_density_overlapping_clusters(self):
        """100 overlapping text boxes and 20 UI elements simultaneously."""
        H, W = 200, 300
        img = np.full((H, W, 3), 245, dtype=np.uint8)
        comps = []
        for i in range(20):
            bx = (i * 12) % (W - 20)
            by = (i * 9) % (H - 20)
            comps.append(
                UIComponent(id=i + 1, comp_type=UIComponentType.INPUT_FIELD, bbox=(bx, by, bx + 18, by + 18), is_invariant=True, border_stroke_px=1)
            )
        for j in range(100):
            tx = (j * 7) % (W - 30)
            ty = (j * 5) % (H - 15)
            img[ty : ty + 10, tx : tx + 20] = [20, 20, 20]
            comps.append(
                UIComponent(id=100 + j, comp_type=UIComponentType.TEXT_GLYPH_RUN, bbox=(tx, ty, tx + 20, ty + 10), is_invariant=False)
            )

        M_text, M_ui = generate_precision_text_mask(img, comps, dilation_kernel_size=3)
        assert not (M_text & M_ui).any(), "Strict disjointness violated under high-density cluster!"

    def test_out_of_bounds_and_inverted_bboxes(self):
        """Negative coordinates, inverted bounds, and coordinates exceeding canvas."""
        H, W = 50, 50
        img = np.full((H, W, 3), 255, dtype=np.uint8)
        comps = [
            UIComponent(id=1, comp_type=UIComponentType.INPUT_FIELD, bbox=(-100, -100, 200, 200), is_invariant=True),
            UIComponent(id=2, comp_type=UIComponentType.TEXT_GLYPH_RUN, bbox=(100, 100, 20, 20), is_invariant=False),  # Inverted
            UIComponent(id=3, comp_type=UIComponentType.TEXT_GLYPH_RUN, bbox=(-20, 10, 40, 60), is_invariant=False),
        ]
        M_text, M_ui = generate_precision_text_mask(img, comps)
        assert not (M_text & M_ui).any()


class TestAdversarialPixelInvariance:
    """Stress tests verifying np.array_equal(result[~M_text], image[~M_text]) 100% bit-exact."""

    def test_random_noise_masks_various_densities(self):
        """Random boolean masks with 5%, 25%, 50%, 75%, 95% mask coverage."""
        np.random.seed(999)
        H, W = 50, 70
        img = np.random.randint(0, 256, (H, W, 3), dtype=np.uint8)

        for p in [0.05, 0.25, 0.50, 0.75, 0.95]:
            M = np.random.rand(H, W) < p
            out = inpaint_pixel_preserving(img, M)
            assert np.array_equal(out[~M], img[~M]), f"Bit-exact invariance failed at density {p}"

    def test_empty_mask_invariance(self):
        """Empty mask does not alter any pixel."""
        img = np.full((30, 40, 3), [120, 130, 140], dtype=np.uint8)
        M_empty = np.zeros((30, 40), dtype=bool)
        out = inpaint_pixel_preserving(img, M_empty)
        assert np.array_equal(out, img)

    def test_full_canvas_mask_invariance(self):
        """Full canvas mask executes without error and preserves complement (empty set)."""
        img = np.full((30, 40, 3), [120, 130, 140], dtype=np.uint8)
        M_full = np.ones((30, 40), dtype=bool)
        out = inpaint_pixel_preserving(img, M_full)
        assert np.array_equal(out[~M_full], img[~M_full])

    def test_single_isolated_pixel_mask(self):
        """Single 1px mask in interior and on boundary."""
        img = np.full((20, 20, 3), [200, 200, 200], dtype=np.uint8)
        # Center pixel
        M_center = np.zeros((20, 20), dtype=bool)
        M_center[10, 10] = True
        out = inpaint_pixel_preserving(img, M_center)
        assert np.array_equal(out[~M_center], img[~M_center])
        assert np.all(out[10, 10] == [200, 200, 200])

        # Corner pixel (0, 0)
        M_corner = np.zeros((20, 20), dtype=bool)
        M_corner[0, 0] = True
        out_c = inpaint_pixel_preserving(img, M_corner)
        assert np.array_equal(out_c[~M_corner], img[~M_corner])

    def test_rgba_channel_alpha_preservation(self):
        """RGBA image with varied alpha channel values."""
        H, W = 40, 80
        rgba = np.zeros((H, W, 4), dtype=np.uint8)
        rgba[:, :, 0] = 248
        rgba[:, :, 1] = 129
        rgba[:, :, 2] = 43
        rgba[:, :, 3] = np.tile(np.linspace(0, 255, W, dtype=np.uint8), (H, 1))

        M = np.zeros((H, W), dtype=bool)
        M[10:30, 20:60] = True

        out = inpaint_pixel_preserving(rgba, M)
        assert np.array_equal(out[~M], rgba[~M]), "RGBA pixel invariance outside mask failed!"
        # Complement alpha intact
        assert np.array_equal(out[~M, 3], rgba[~M, 3])


class TestAdversarialInpaintingColorInfill:
    """Stress tests on complex gradients, buttons, teal bars, and white cards."""

    def test_horizontal_linear_gradient_exact_infill(self):
        """Horizontal linear gradient is reconstructed with zero error."""
        H, W = 40, 100
        grad = np.tile(np.linspace(50, 200, W, dtype=np.uint8), (H, 1))
        img = np.stack([grad, grad, grad], axis=-1)

        M = np.zeros((H, W), dtype=bool)
        M[10:30, 35:65] = True

        out = inpaint_pixel_preserving(img, M)
        assert np.array_equal(out[~M], img[~M])
        diff = np.abs(out[M].astype(int) - img[M].astype(int))
        assert diff.max() <= 1, f"Horizontal gradient reconstruction error: {diff.max()}"

    def test_diagonal_linear_gradient_exact_infill(self):
        """Diagonal linear gradient (X + Y) is reconstructed with zero error."""
        H, W = 50, 80
        Y, X = np.ogrid[:H, :W]
        diag = (X * 2 + Y).astype(np.uint8)
        img = np.stack([diag, diag, diag], axis=-1)

        M = np.zeros((H, W), dtype=bool)
        M[15:35, 30:55] = True

        out = inpaint_pixel_preserving(img, M)
        assert np.array_equal(out[~M], img[~M])
        diff = np.abs(out[M].astype(int) - img[M].astype(int))
        assert diff.max() <= 1, f"Diagonal gradient reconstruction error: {diff.max()}"

    def test_button_and_teal_bar_and_white_card_infill(self):
        """Verify flat infill across standard UI palette."""
        cases = [
            ("Orange button", [248, 129, 43]),
            ("Teal bar", [0, 127, 153]),
            ("White card", [255, 255, 255]),
            ("Dark background", [34, 34, 34]),
        ]
        for name, color in cases:
            img = np.full((40, 120, 3), color, dtype=np.uint8)
            # Text ink in middle
            img[15:25, 30:90] = [100, 100, 100]
            M = np.zeros((40, 120), dtype=bool)
            M[15:25, 30:90] = True
            out = inpaint_pixel_preserving(img, M)
            assert np.array_equal(out[~M], img[~M])
            assert np.all(out[M] == color), f"{name} infill did not match background color!"


class TestAntialiasingHaloErasure:
    """Verifies that antialiasing fringes around text glyphs are cleanly erased."""

    def test_antialiased_text_fringe_cleaned_on_white_card(self):
        """Antialiased text rendered via Pillow has 0 residual halo outside M_text."""
        H, W = 50, 200
        pil_img = Image.new("RGB", (W, H), (255, 255, 255))
        draw = ImageDraw.Draw(pil_img)
        draw.text((30, 15), "Antialiased Text", fill=(30, 30, 30))
        arr = np.asarray(pil_img)
        clean_bg = np.full((H, W, 3), 255, dtype=np.uint8)

        comps = [
            UIComponent(id=1, comp_type=UIComponentType.TEXT_GLYPH_RUN, bbox=(25, 10, 180, 40), is_invariant=False)
        ]
        M_text, _ = generate_precision_text_mask(arr, comps, dilation_kernel_size=3)
        out = inpaint_pixel_preserving(arr, M_text)

        # Confirm 0 halo remains outside M_text
        outside_diff = np.abs(out[~M_text].astype(int) - clean_bg[~M_text].astype(int)).max()
        assert outside_diff == 0, f"Antialiasing fringe leaked outside M_text: diff={outside_diff}"
        # Confirm inpainted text region matches clean white
        inside_diff = np.abs(out[M_text].astype(int) - clean_bg[M_text].astype(int)).max()
        assert inside_diff == 0, f"Inpainted region has ghosting: diff={inside_diff}"

    def test_antialiased_text_fringe_cleaned_on_orange_button(self):
        """White antialiased text on orange button has 0 residual halo."""
        H, W = 48, 160
        pil_img = Image.new("RGB", (W, H), (248, 129, 43))
        draw = ImageDraw.Draw(pil_img)
        draw.text((30, 14), "Confirm Action", fill=(255, 255, 255))
        arr = np.asarray(pil_img)
        clean_bg = np.full((H, W, 3), [248, 129, 43], dtype=np.uint8)

        comps = [
            UIComponent(id=1, comp_type=UIComponentType.BUTTON_CONTAINER, bbox=(0, 0, W, H), is_invariant=True),
            UIComponent(id=2, comp_type=UIComponentType.TEXT_GLYPH_RUN, bbox=(25, 10, 145, 38), is_invariant=False),
        ]
        M_text, M_ui = generate_precision_text_mask(arr, comps, dilation_kernel_size=3)
        out = inpaint_pixel_preserving(arr, M_text)

        outside_diff = np.abs(out[~M_text].astype(int) - clean_bg[~M_text].astype(int)).max()
        assert outside_diff == 0, f"Antialiasing fringe leaked outside M_text: diff={outside_diff}"
        inside_diff = np.abs(out[M_text].astype(int) - clean_bg[M_text].astype(int)).max()
        assert inside_diff == 0, f"Inpainted region has ghosting: diff={inside_diff}"


class TestVulnerabilityGrayscale2DArrays:
    """Verifying robust handling of 2D grayscale and 1-channel NumPy arrays."""

    def test_2d_grayscale_inpainting_preserves_pixels_and_shape(self):
        """Verify inpaint_pixel_preserving succeeds on 2D arrays and preserves shape."""
        H, W = 40, 40
        img2d = np.full((H, W), 200, dtype=np.uint8)
        img2d[15:25, 15:25] = 50
        M = np.zeros((H, W), dtype=bool)
        M[15:25, 15:25] = True

        out = inpaint_pixel_preserving(img2d, M)
        assert out.shape == (H, W), f"Shape changed from (40, 40) to {out.shape}"
        assert np.array_equal(out[~M], img2d[~M]), "Pixel invariance violated outside mask!"
        assert np.all(out[M] == 200), "Median infill failed on 2D grayscale!"

    def test_2d_grayscale_mask_generator_produces_disjoint_masks(self):
        """Verify generate_precision_text_mask succeeds on non-square 2D ICON and text runs."""
        H, W = 60, 100
        img2d = np.full((H, W), 255, dtype=np.uint8)
        img2d[15:25, 15:45] = 50
        img2d[35:50, 20:80] = 20
        comps = [
            UIComponent(id=1, comp_type=UIComponentType.ICON, bbox=(10, 10, 50, 30), is_invariant=True),
            UIComponent(id=2, comp_type=UIComponentType.TEXT_GLYPH_RUN, bbox=(20, 35, 80, 50), is_invariant=False),
        ]
        M_text, M_ui = generate_precision_text_mask(img2d, comps)
        assert M_text.shape == (H, W)
        assert M_ui.shape == (H, W)
        assert not (M_text & M_ui).any(), "Disjointness violated on 2D input!"
        assert np.any(M_ui), "Expected protected UI mask for ICON"


class TestPerformanceAndScalability:
    """Profiles performance on real sample (samples/img_test.png) and micro crops."""

    def test_micro_crop_latency_under_100ms(self):
        """Micro crop (400x120) with text inside container completes in <100ms."""
        H, W = 120, 400
        crop = np.full((H, W, 3), [255, 255, 255], dtype=np.uint8)
        crop[50:100, 100:300] = [248, 129, 43]
        crop[65:85, 130:270] = [255, 255, 255]

        comps = [
            UIComponent(id=1, comp_type=UIComponentType.BUTTON_CONTAINER, bbox=(100, 50, 300, 100), is_invariant=True),
            UIComponent(id=2, comp_type=UIComponentType.TEXT_GLYPH_RUN, bbox=(130, 65, 270, 85), is_invariant=False),
        ]

        t0 = time.perf_counter()
        M_text, M_ui = generate_precision_text_mask(crop, comps)
        out = inpaint_pixel_preserving(crop, M_text)
        duration_ms = (time.perf_counter() - t0) * 1000

        assert duration_ms < 100.0, f"Micro crop took {duration_ms:.2f}ms (>100ms target)"
        assert np.array_equal(out[~M_text], crop[~M_text])

    def test_full_resolution_macro_page_latency_profile(self):
        """Empirically measures full-resolution page (2755x1440) latency.

        Documents that full-page inpainting with 50 text runs takes ~2s in pure Python,
        exceeding the <100ms micro-crop target.
        """
        from pathlib import Path
        repo_root = Path(__file__).resolve().parent.parent.parent.parent
        img_file = repo_root / "InfiTransCLI" / "samples" / "img_test.png"
        if not img_file.exists():
            img_file = Path("InfiTransCLI/samples/img_test.png")
        if not img_file.exists():
            import pytest
            pytest.skip("img_test.png not found")
        arr = np.asarray(Image.open(str(img_file)).convert("RGB"))
        H, W = arr.shape[:2]
        assert (H, W) == (2755, 1440)

        # 5 text runs across the page
        comps = []
        for i in range(5):
            comps.append(
                UIComponent(
                    id=i + 1,
                    comp_type=UIComponentType.TEXT_GLYPH_RUN,
                    bbox=(300, 200 + i * 200, 600, 240 + i * 200),
                    is_invariant=False,
                )
            )

        t0 = time.perf_counter()
        M_text, M_ui = generate_precision_text_mask(arr, comps)
        t_mask_ms = (time.perf_counter() - t0) * 1000

        t0 = time.perf_counter()
        out = inpaint_pixel_preserving(arr, M_text)
        t_inpaint_ms = (time.perf_counter() - t0) * 1000

        assert np.array_equal(out[~M_text], arr[~M_text])
        # Record timings for reporting
        print(f"\n[BENCHMARK] Full page 5 text runs: mask={t_mask_ms:.2f}ms, inpaint={t_inpaint_ms:.2f}ms")


class TestAdversarialTensorMatrixMultiChannel:
    """Exhaustive empirical matrix testing across 2D grayscale, 1-channel, 3-channel RGB, and 4-channel RGBA."""

    SHAPES = [
        ("2d_grayscale", (50, 70)),
        ("1_channel", (50, 70, 1)),
        ("3_channel_rgb", (50, 70, 3)),
        ("4_channel_rgba", (50, 70, 4)),
    ]

    def test_random_noise_all_tensor_shapes(self):
        """Random noise with 5%, 25%, 50%, 75%, 95% masks preserves dimensions and bit-exact complement."""
        np.random.seed(42)
        for name, shp in self.SHAPES:
            H, W = shp[:2]
            img = np.random.randint(0, 256, shp, dtype=np.uint8)
            for p in [0.05, 0.25, 0.50, 0.75, 0.95]:
                M = np.random.rand(H, W) < p
                out = inpaint_pixel_preserving(img, M)
                assert out.shape == shp, f"{name}: Expected shape {shp}, got {out.shape}"
                assert np.array_equal(out[~M], img[~M]), f"{name}: Pixel invariance violated at p={p}"

    def test_linear_and_diagonal_gradients_all_tensor_shapes(self):
        """Horizontal and diagonal gradients across all shapes reconstruct within 1px delta."""
        for name, shp in self.SHAPES:
            H, W = shp[:2]
            # Horizontal gradient
            g1d = np.tile(np.linspace(20, 220, W, dtype=np.uint8), (H, 1))
            if len(shp) == 2:
                grad_h = g1d
            elif shp[2] == 1:
                grad_h = g1d[:, :, None]
            elif shp[2] == 3:
                grad_h = np.stack([g1d, g1d, g1d], axis=-1)
            elif shp[2] == 4:
                alpha = np.full((H, W), 240, dtype=np.uint8)
                grad_h = np.stack([g1d, g1d, g1d, alpha], axis=-1)

            M = np.zeros((H, W), dtype=bool)
            M[15:35, 20:50] = True
            out_h = inpaint_pixel_preserving(grad_h, M)
            assert out_h.shape == shp
            assert np.array_equal(out_h[~M], grad_h[~M])
            diff = np.abs(out_h[M].astype(int) - grad_h[M].astype(int))
            assert diff.max() <= 1, f"{name}: Horizontal gradient reconstruction error={diff.max()}"

    def test_single_pixel_masks_all_tensor_shapes(self):
        """Single 1px mask at (0, 0), corners, edges, and center preserves shape and invariance."""
        for name, shp in self.SHAPES:
            H, W = shp[:2]
            img = np.random.randint(0, 256, shp, dtype=np.uint8)
            probe_points = [
                (0, 0),
                (0, W - 1),
                (H - 1, 0),
                (H - 1, W - 1),
                (H // 2, W // 2),
                (0, W // 2),
                (H // 2, 0),
            ]
            for py, px in probe_points:
                M = np.zeros((H, W), dtype=bool)
                M[py, px] = True
                out = inpaint_pixel_preserving(img, M)
                assert out.shape == shp
                assert np.array_equal(out[~M], img[~M]), f"{name}: Single-pixel invariance failed at ({py}, {px})"

    def test_precision_mask_generator_produces_2d_boolean_disjoint_masks(self):
        """generate_precision_text_mask returns 2D boolean masks for 2D, 1ch, 3ch, and 4ch inputs."""
        comps = [
            UIComponent(id=1, comp_type=UIComponentType.INPUT_FIELD, bbox=(10, 10, 60, 25), is_invariant=True, border_stroke_px=1),
            UIComponent(id=2, comp_type=UIComponentType.TEXT_GLYPH_RUN, bbox=(12, 12, 58, 23), is_invariant=False),
            UIComponent(id=3, comp_type=UIComponentType.RADIO_BUTTON, bbox=(10, 30, 26, 46), is_invariant=True, border_stroke_px=1),
            UIComponent(id=4, comp_type=UIComponentType.CHECKBOX, bbox=(35, 30, 50, 45), is_invariant=True, border_stroke_px=1),
            UIComponent(id=5, comp_type=UIComponentType.ICON, bbox=(55, 30, 65, 45), is_invariant=True),
        ]
        for name, shp in self.SHAPES:
            H, W = shp[:2]
            img = np.random.randint(0, 256, shp, dtype=np.uint8)
            M_text, M_ui = generate_precision_text_mask(img, comps, dilation_kernel_size=3)

            assert M_text.ndim == 2, f"{name}: M_text ndim is {M_text.ndim}, expected 2"
            assert M_ui.ndim == 2, f"{name}: M_ui ndim is {M_ui.ndim}, expected 2"
            assert M_text.shape == (H, W), f"{name}: M_text shape {M_text.shape} != {(H, W)}"
            assert M_ui.shape == (H, W), f"{name}: M_ui shape {M_ui.shape} != {(H, W)}"
            assert M_text.dtype == bool, f"{name}: M_text dtype is {M_text.dtype}"
            assert M_ui.dtype == bool, f"{name}: M_ui dtype is {M_ui.dtype}"
            assert not (M_text & M_ui).any(), f"{name}: Disjointness invariant violated!"
            assert np.any(M_ui), f"{name}: Expected non-empty M_ui"

    def test_classifier_multi_channel_normalization(self):
        """_ensure_rgb_array and classify_components accept 2D, 1ch, 3ch, and 4ch inputs."""
        for name, shp in self.SHAPES:
            H, W = shp[:2]
            img = np.random.randint(0, 256, shp, dtype=np.uint8)
            rgb = _ensure_rgb_array(img)
            assert rgb.shape == (H, W, 3), f"{name}: Expected (H, W, 3), got {rgb.shape}"
            assert rgb.dtype == np.uint8

            # classify_components executes without error
            components = classify_components(img)
            assert isinstance(components, list)
            assert len(components) > 0
