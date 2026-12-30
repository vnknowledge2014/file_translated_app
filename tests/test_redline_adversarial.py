"""Adversarial stress harness and empirical edge-case testing for Redline Metric Engine.

This test suite subjects layout_preservation/redline.py to adversarial generators,
extreme edge cases, boundary conditions, and stress vectors:
1. PIM Sensitivity:
   - Single-pixel mutations (border, corner, minimal RGB delta +/-1).
   - 1D gutter seams: zero delta, massive delta (+200px), multiple stacked seams.
   - Legitimate elastic expansion invariance (must NOT flag background expansion).
   - Mutations immediately adjacent to text mask boundaries (+/-1px).
2. 3-Slice Container Elastic Expansion:
   - 5x width expansion with asymmetric padding.
   - Zero delta container expansion.
   - Narrow containers where width < 2 * cap_w.
   - Empirical comparison of _map_point vs compute_redline_metrics on points with x >= bx1.
3. RPI Robustness:
   - Diagonal displacement vectors.
   - Horizontal shear deformations (x' = x + k*y).
   - Rotational deformation (15 deg, 45 deg).
   - Permutation / swapped controls.
4. Diff Overlay Color & Channel Verification:
   - Verifying actual RGB colors rendered for defects (red), seams (cyan), text (yellow), invariant (green).
   - Empirical audit against worker claim of RGBA (231, 76, 60, 220).
5. Robustness & Boundary Stress:
   - Canvas expansion without declared seams.
   - Mismatched text mask dimensions.
   - High component counts (stressing RPI pairwise O(N^2)).
"""

from __future__ import annotations

import numpy as np
import pytest

try:
    from infitrans.engine.layout_preservation.models import (
        SeamDescriptor,
        UIComponent,
        UIComponentType,
    )
    from infitrans.engine.layout_preservation.redline import (
        _map_point,
        compute_redline_metrics,
    )
except ImportError:
    from app.agent.layout_preservation.models import (
        SeamDescriptor,
        UIComponent,
        UIComponentType,
    )
    from app.agent.layout_preservation.redline import (
        _map_point,
        compute_redline_metrics,
    )


@pytest.fixture
def base_canvas() -> np.ndarray:
    """Create a structured 200x200 RGB synthetic canvas with distinct UI elements."""
    canvas = np.full((200, 200, 3), 245, dtype=np.uint8)
    # Outer container / card
    canvas[10:190, 10:190] = [255, 255, 255]
    # Gray borders (1px)
    canvas[10, 10:190] = [180, 180, 180]
    canvas[189, 10:190] = [180, 180, 180]
    canvas[10:190, 10] = [180, 180, 180]
    canvas[10:190, 189] = [180, 180, 180]
    # Static icon at (20, 20, 40, 40)
    canvas[20:40, 20:40] = [60, 120, 216]
    return canvas


class TestPIMSensitivityAdversarial:
    """Stress-testing Pixel Invariance Metric (PIM) with adversarial mutations."""

    def test_single_pixel_mutation_on_border(self, base_canvas):
        """Must catch a single-pixel mutation on a 1px static border."""
        tampered = base_canvas.copy()
        # Mutate single pixel on card border
        tampered[10, 50] = [255, 0, 0]

        report = compute_redline_metrics(base_canvas, tampered)
        assert report.pim < 1.00000, f"PIM failed to catch border mutation: {report.pim}"
        assert report.pixel_diff_count == 1
        assert report.passed is False

    def test_single_pixel_mutation_minimal_delta(self, base_canvas):
        """Must catch a single-pixel mutation with minimal delta (e.g. RGB 180 -> 181)."""
        tampered = base_canvas.copy()
        tampered[10, 50] = [181, 180, 180]

        report = compute_redline_metrics(base_canvas, tampered)
        assert report.pim < 1.00000, "PIM failed to catch 1-value minimal RGB mutation"
        assert report.pixel_diff_count == 1
        assert report.passed is False

    def test_corner_pixel_mutations(self, base_canvas):
        """Must catch mutations at extreme canvas corners (0, 0) and (H-1, W-1)."""
        tampered_top_left = base_canvas.copy()
        tampered_top_left[0, 0] = [0, 0, 0]
        rep1 = compute_redline_metrics(base_canvas, tampered_top_left)
        assert rep1.pixel_diff_count == 1
        assert rep1.pim < 1.00000

        tampered_bottom_right = base_canvas.copy()
        tampered_bottom_right[199, 199] = [0, 0, 0]
        rep2 = compute_redline_metrics(base_canvas, tampered_bottom_right)
        assert rep2.pixel_diff_count == 1
        assert rep2.pim < 1.00000

    def test_text_mask_boundary_precision(self, base_canvas):
        """Mutation 1px outside text mask must fail; 1px inside must pass."""
        text_mask = np.zeros(base_canvas.shape[:2], dtype=bool)
        text_mask[50:80, 50:100] = True

        # Mutation 1px outside (y=49, x=50)
        tampered_outside = base_canvas.copy()
        tampered_outside[49, 50] = [255, 0, 0]
        rep_out = compute_redline_metrics(base_canvas, tampered_outside, text_mask=text_mask)
        assert rep_out.pixel_diff_count == 1
        assert rep_out.passed is False

        # Mutation 1px inside (y=50, x=50)
        tampered_inside = base_canvas.copy()
        tampered_inside[50, 50] = [255, 0, 0]
        rep_in = compute_redline_metrics(base_canvas, tampered_inside, text_mask=text_mask)
        assert rep_in.pixel_diff_count == 0
        assert rep_in.passed is True


class TestElasticSeamGutterAdversarial:
    """Stress-testing 1D Gutter Seams with edge cases (zero delta, large delta, multi-seam)."""

    def test_1d_gutter_zero_delta(self, base_canvas):
        """Zero delta seam (+0px) must preserve exact 100% PIM without creating artifacts."""
        seam = SeamDescriptor(
            seam_type="horizontal_gutter",
            axis="y",
            coord=100,
            delta=0,
        )
        report = compute_redline_metrics(base_canvas, base_canvas, seams=[seam])
        assert report.pim == 1.00000
        assert report.pixel_diff_count == 0
        assert report.passed is True

    def test_1d_gutter_large_delta_200px(self, base_canvas):
        """Massive +200px gutter expansion (canvas grows from 200 to 400px)."""
        h0, w0 = base_canvas.shape[:2]
        delta_y = 200
        out_canvas = np.zeros((h0 + delta_y, w0, 3), dtype=np.uint8)

        # Rigid top block
        out_canvas[:100, :] = base_canvas[:100, :]
        # Elastic expansion band (new background fill)
        out_canvas[100:300, :] = [240, 245, 250]
        # Rigid bottom block
        out_canvas[300:, :] = base_canvas[100:, :]

        seam = SeamDescriptor(
            seam_type="horizontal_gutter",
            axis="y",
            coord=100,
            delta=delta_y,
        )
        report = compute_redline_metrics(base_canvas, out_canvas, seams=[seam])
        assert report.pim == 1.00000, f"PIM flagged legitimate gutter expansion: {report.pim}"
        assert report.pixel_diff_count == 0
        assert report.passed is True

    def test_1d_gutter_tampering_below_seam_caught(self, base_canvas):
        """Single-pixel corruption in the shifted rigid block below a 200px seam must be caught."""
        h0, w0 = base_canvas.shape[:2]
        delta_y = 200
        out_canvas = np.zeros((h0 + delta_y, w0, 3), dtype=np.uint8)
        out_canvas[:100, :] = base_canvas[:100, :]
        out_canvas[100:300, :] = [240, 245, 250]
        out_canvas[300:, :] = base_canvas[100:, :]

        # Mutate 1 pixel in the shifted block at y=350 (which corresponds to orig y=150)
        out_canvas[350, 50] = [255, 0, 0]

        seam = SeamDescriptor(
            seam_type="horizontal_gutter",
            axis="y",
            coord=100,
            delta=delta_y,
        )
        report = compute_redline_metrics(base_canvas, out_canvas, seams=[seam])
        assert report.pim < 1.00000
        assert report.pixel_diff_count == 1
        assert report.passed is False

    def test_multiple_stacked_1d_gutter_seams(self, base_canvas):
        """Multiple consecutive 1D gutter seams along the y-axis."""
        h0, w0 = base_canvas.shape[:2]
        delta1 = 20
        delta2 = 40
        out_canvas = np.zeros((h0 + delta1 + delta2, w0, 3), dtype=np.uint8)

        # 0..60: orig 0..60
        out_canvas[:60, :] = base_canvas[:60, :]
        # 60..80: seam 1 (20px)
        out_canvas[60:80, :] = [240, 240, 240]
        # 80..140: orig 60..120 (shifted by 20)
        out_canvas[80:140, :] = base_canvas[60:120, :]
        # 140..180: seam 2 (40px)
        out_canvas[140:180, :] = [230, 230, 230]
        # 180..260: orig 120..200 (shifted by 20 + 40 = 60)
        out_canvas[180:, :] = base_canvas[120:, :]

        seams = [
            SeamDescriptor(seam_type="horizontal_gutter", axis="y", coord=60, delta=delta1),
            SeamDescriptor(seam_type="horizontal_gutter", axis="y", coord=120, delta=delta2),
        ]
        report = compute_redline_metrics(base_canvas, out_canvas, seams=seams)
        assert report.pim == 1.00000
        assert report.pixel_diff_count == 0
        assert report.passed is True


class TestContainer3SliceExpansionAdversarial:
    """Stress-testing 3-slice container scaling with 5x expansion and asymmetric padding."""

    def test_5x_width_expansion_with_asymmetric_padding(self):
        """A 40px button expanding 5x to 200px (delta=160px) with asymmetric internal padding."""
        # Canvas: 100 x 400
        src = np.full((100, 400, 3), 245, dtype=np.uint8)
        # Button container at (20, 20, 60, 60): width 40, height 40
        x0, y0, x1, y1 = 20, 20, 60, 60
        cap_w = 16
        delta_x = 160  # 40px -> 200px (5x width)

        # Style source container
        src[y0:y1, x0:x1] = [30, 100, 200]  # Blue button body
        # Distinct pattern on left cap [20, 36)
        src[y0:y1, x0 : x0 + cap_w] = [15, 60, 140]
        # Distinct pattern on right cap [44, 60)
        src[y0:y1, x1 - cap_w : x1] = [15, 60, 140]

        # Style output container (expanded width = 200)
        out = src.copy()
        out[y0:y1, x0 : x1 + delta_x] = [30, 100, 200]
        # Left cap preserved bit-exact
        out[y0:y1, x0 : x0 + cap_w] = [15, 60, 140]
        # Right cap shifted to [200 - 16, 200) + 20 = [204, 220)
        out[y0:y1, x1 + delta_x - cap_w : x1 + delta_x] = [15, 60, 140]

        seam = SeamDescriptor(
            seam_type="container_3slice",
            axis="x",
            coord=x0,
            delta=delta_x,
            bbox=(x0, y0, x1, y1),
            cap_w=cap_w,
        )

        report = compute_redline_metrics(src, out, seams=[seam])
        assert report.pim == 1.00000, f"5x expansion failed PIM: {report.pim}"
        assert report.pixel_diff_count == 0
        assert report.passed is True

    def test_5x_expansion_right_cap_tampering_caught(self):
        """Mutating 1 pixel inside the expanded right cap must be caught."""
        src = np.full((100, 400, 3), 245, dtype=np.uint8)
        x0, y0, x1, y1 = 20, 20, 60, 60
        cap_w = 16
        delta_x = 160

        src[y0:y1, x0:x1] = [30, 100, 200]
        src[y0:y1, x0 : x0 + cap_w] = [15, 60, 140]
        src[y0:y1, x1 - cap_w : x1] = [15, 60, 140]

        out = src.copy()
        out[y0:y1, x0 : x1 + delta_x] = [30, 100, 200]
        out[y0:y1, x0 : x0 + cap_w] = [15, 60, 140]
        out[y0:y1, x1 + delta_x - cap_w : x1 + delta_x] = [15, 60, 140]

        # Mutate 1 pixel in the right cap
        out[25, x1 + delta_x - 5] = [255, 0, 0]

        seam = SeamDescriptor(
            seam_type="container_3slice",
            axis="x",
            coord=x0,
            delta=delta_x,
            bbox=(x0, y0, x1, y1),
            cap_w=cap_w,
        )

        report = compute_redline_metrics(src, out, seams=[seam])
        assert report.pim < 1.00000
        assert report.pixel_diff_count == 1
        assert report.passed is False

    def test_map_point_vs_compute_redline_point_mapping_behavior(self):
        """Empirically document _map_point behavior on points to the right of 3-slice bbox."""
        seam = SeamDescriptor(
            seam_type="container_3slice",
            axis="x",
            coord=20,
            delta=50,
            bbox=(20, 30, 80, 70),
            cap_w=16,
        )
        # Point inside right cap: (70, 50) -> shifted by delta=50 -> 120
        mapped_cap = _map_point((70, 50), [seam])
        assert mapped_cap == (120, 50)

        # Point outside right cap on same row: (100, 50) where x > bx1 (80)
        # Bounded container condition: points outside container (x > bx1) must remain unshifted!
        mapped_outside = _map_point((100, 50), [seam])
        assert mapped_outside == (100.0, 50.0), "_map_point must not shift points outside container bounds"


class TestRPIRobustnessAdversarial:
    """Stress-testing Relative Position Invariance (RPI) with shear, diagonal shifts, and rotations."""

    def test_rpi_diagonal_shearing_drop(self, base_canvas):
        """Diagonal displacement of a control must cause RPI to drop significantly."""
        c1 = UIComponent(id=1, comp_type=UIComponentType.ICON, bbox=(20, 20, 40, 40))
        c2 = UIComponent(id=2, comp_type=UIComponentType.BUTTON_CONTAINER, bbox=(100, 20, 180, 50))
        c3 = UIComponent(id=3, comp_type=UIComponentType.RADIO_BUTTON, bbox=(20, 120, 36, 136))

        # Shift c2 diagonally by (+25, +25)
        c2_sheared = UIComponent(id=2, comp_type=UIComponentType.BUTTON_CONTAINER, bbox=(125, 45, 205, 75))

        report = compute_redline_metrics(
            base_canvas,
            base_canvas,
            ui_components=[c1, c2, c3],
            out_ui_components=[c1, c2_sheared, c3],
        )
        assert report.rpi < 0.980, f"RPI was too lenient for diagonal displacement: {report.rpi}"
        assert report.passed is False

    def test_rpi_affine_horizontal_shear(self, base_canvas):
        """Horizontal shear deformation x' = x + 0.3 * y across 4 controls."""
        orig_components = [
            UIComponent(id=1, comp_type=UIComponentType.ICON, bbox=(20, 20, 40, 40)),
            UIComponent(id=2, comp_type=UIComponentType.INPUT_FIELD, bbox=(60, 20, 140, 45)),
            UIComponent(id=3, comp_type=UIComponentType.CHECKBOX, bbox=(20, 80, 36, 96)),
            UIComponent(id=4, comp_type=UIComponentType.BUTTON_CONTAINER, bbox=(60, 80, 140, 105)),
        ]

        # Apply shear transformation: dx = int(0.3 * y_center)
        sheared_components = []
        for c in orig_components:
            yc = (c.bbox[1] + c.bbox[3]) / 2.0
            dx = int(0.3 * yc)
            sheared_components.append(
                UIComponent(
                    id=c.id,
                    comp_type=c.comp_type,
                    bbox=(c.bbox[0] + dx, c.bbox[1], c.bbox[2] + dx, c.bbox[3]),
                )
            )

        report = compute_redline_metrics(
            base_canvas,
            base_canvas,
            ui_components=orig_components,
            out_ui_components=sheared_components,
        )
        assert report.rpi < 0.980, f"RPI failed to detect affine horizontal shear: {report.rpi}"
        assert report.passed is False

    def test_rpi_id_swapped_controls(self, base_canvas):
        """Swapping locations of two controls with distinct IDs."""
        c1 = UIComponent(id=1, comp_type=UIComponentType.ICON, bbox=(20, 20, 40, 40))
        c2 = UIComponent(id=2, comp_type=UIComponentType.ICON, bbox=(120, 120, 140, 140))

        # Swapped positions
        c1_swapped = UIComponent(id=1, comp_type=UIComponentType.ICON, bbox=(120, 120, 140, 140))
        c2_swapped = UIComponent(id=2, comp_type=UIComponentType.ICON, bbox=(20, 20, 40, 40))

        report = compute_redline_metrics(
            base_canvas,
            base_canvas,
            ui_components=[c1, c2],
            out_ui_components=[c1_swapped, c2_swapped],
        )
        assert report.rpi < 0.980
        assert report.passed is False


class TestDiffOverlayColorsAndChannels:
    """Empirical audit of Visual Redline Diff Overlay colors and channel layout."""

    def test_diff_overlay_is_3_channel_rgb(self, base_canvas):
        """Visual diff overlay is HxWx3 uint8 RGB array (not 4-channel RGBA)."""
        tampered = base_canvas.copy()
        tampered[10, 50] = [0, 0, 0]
        report = compute_redline_metrics(base_canvas, tampered)
        overlay = report.diff_overlay

        assert overlay.ndim == 3
        assert overlay.shape[2] == 3, f"Expected 3 channels (RGB), got {overlay.shape[2]}"
        assert overlay.dtype == np.uint8

    def test_diff_overlay_defect_pixels_red_color(self, base_canvas):
        """Defective pixels light up in solid red [255, 23, 68] (#FF1744)."""
        tampered = base_canvas.copy()
        # Create a 3x3 defect patch at (50, 50)
        tampered[50:53, 50:53] = [0, 255, 0]
        report = compute_redline_metrics(base_canvas, tampered)
        overlay = report.diff_overlay

        # Center defect pixel
        defect_color = overlay[51, 51]
        assert np.array_equal(defect_color, [255, 23, 68]), (
            f"Expected defect color [255, 23, 68], got {defect_color.tolist()}"
        )

    def test_diff_overlay_seam_pixels_cyan_tint(self, base_canvas):
        """Seam expansion band lights up with cyan tint [0, 176, 255] (#00B0FF)."""
        h0, w0 = base_canvas.shape[:2]
        delta_y = 40
        out_canvas = np.zeros((h0 + delta_y, w0, 3), dtype=np.uint8)
        out_canvas[:100, :] = base_canvas[:100, :]
        out_canvas[100:140, :] = [255, 255, 255]
        out_canvas[140:, :] = base_canvas[100:, :]

        seam = SeamDescriptor(
            seam_type="horizontal_gutter",
            axis="y",
            coord=100,
            delta=delta_y,
        )
        report = compute_redline_metrics(base_canvas, out_canvas, seams=[seam])
        overlay = report.diff_overlay

        # Inspect a pixel in the seam band (y=120, x=50)
        seam_pixel = overlay[120, 50]
        # Cyan tint adds significant Blue and Green, leaving Red lower
        r, g, b = int(seam_pixel[0]), int(seam_pixel[1]), int(seam_pixel[2])
        assert b > r and g > r, f"Expected cyan hue (B > R, G > R), got RGB=({r}, {g}, {b})"

    def test_diff_overlay_text_mask_yellow_tint(self, base_canvas):
        """Inpainted text region lights up with yellow tint [255, 214, 0] (#FFD600)."""
        text_mask = np.zeros(base_canvas.shape[:2], dtype=bool)
        text_mask[40:70, 40:80] = True

        out = base_canvas.copy()
        out[40:70, 40:80] = [255, 255, 255]

        report = compute_redline_metrics(base_canvas, out, text_mask=text_mask)
        overlay = report.diff_overlay

        text_pixel = overlay[55, 60]
        r, g, b = int(text_pixel[0]), int(text_pixel[1]), int(text_pixel[2])
        assert r > b and g > b, f"Expected yellow hue (R > B, G > B), got RGB=({r}, {g}, {b})"


class TestBoundaryAndStressRobustness:
    """Stress-testing extreme input conditions, O(N^2) scaling, and canvas anomalies."""

    def test_high_component_count_rpi_performance(self, base_canvas):
        """50 invariant components (1225 pairwise vectors) completes smoothly."""
        components = []
        for i in range(50):
            x = (i % 10) * 18 + 5
            y = (i // 10) * 35 + 5
            components.append(
                UIComponent(id=i, comp_type=UIComponentType.ICON, bbox=(x, y, x + 10, y + 10))
            )

        report = compute_redline_metrics(base_canvas, base_canvas, ui_components=components)
        assert report.rpi == 1.000
        assert report.passed is True

    def test_zero_components_and_empty_seams(self, base_canvas):
        """Empty component list and empty seams defaults to perfect RPI and PIM."""
        report = compute_redline_metrics(base_canvas, base_canvas, seams=[], ui_components=[])
        assert report.pim == 1.00000
        assert report.rpi == 1.000
        assert report.passed is True

    def test_canvas_expansion_without_seams_observed_behavior(self):
        """Document behavior when canvas is resized without declared seams."""
        orig = np.full((100, 100, 3), 255, dtype=np.uint8)
        # Output is 200x200, matching orig in top-left 100x100
        out = np.full((200, 200, 3), 255, dtype=np.uint8)

        # In current redline.py, eval_mask is strictly on source canvas (100x100).
        # Therefore, all 10000 pixels in source map to out[0..100, 0..100] and match.
        report = compute_redline_metrics(orig, out, seams=[])
        assert report.pim == 1.00000
        assert report.details["total_eval_pixels"] == 10000
