"""Unit tests for Elastic Seam Shift Engine (elastic_seam.py).

Verifies:
1. expand_container_3slice bit-exact cap preservation and interpolation modes.
2. insert_1d_gutter_seam and insert_1d_vertical_seam bit-exact memory copy.
3. Seam registration and descriptor compatibility with redline.py:compute_redline_metrics.
4. Descending order multi-seam application.
5. Forward point and bounding box mapping.
"""

from __future__ import annotations

import numpy as np
import pytest

from infitrans.engine.layout_preservation.elastic_seam import (
    SeamRegistry,
    apply_container_3slice_seam,
    apply_seams,
    compute_effective_cap_w,
    expand_container_3slice,
    insert_1d_gutter_seam,
    insert_1d_vertical_seam,
    map_bbox,
    map_point,
)
from infitrans.engine.layout_preservation.models import SeamDescriptor
from infitrans.engine.layout_preservation.redline import compute_redline_metrics


@pytest.fixture
def test_canvas() -> np.ndarray:
    """Create a 200x200 RGB synthetic canvas with distinct background patterns."""
    canvas = np.full((200, 200, 3), 245, dtype=np.uint8)
    # Add card borders and colored regions
    canvas[10:190, 10:190] = [255, 255, 255]
    canvas[10, 10:190] = [200, 200, 200]
    canvas[189, 10:190] = [200, 200, 200]
    canvas[10:190, 10] = [200, 200, 200]
    canvas[10:190, 189] = [200, 200, 200]
    return canvas


@pytest.fixture
def button_crop() -> np.ndarray:
    """Create a 40x80 button crop with distinct left and right caps and gradient middle."""
    crop = np.zeros((40, 80, 3), dtype=np.uint8)
    crop[:, :] = [220, 230, 245]
    # Distinct left cap pattern
    crop[:, :16] = [10, 50, 120]
    # Distinct right cap pattern
    crop[:, -16:] = [30, 80, 160]
    # Subtle middle gradient
    for x in range(16, 64):
        crop[:, x, 0] = int(220 + (x - 16) * 0.5)
    return crop


class Test3SliceContainerExpansion:
    """Tests for expand_container_3slice."""

    def test_bit_exact_cap_preservation_rgb(self, button_crop):
        target_w = 120
        cap_w = 16
        expanded = expand_container_3slice(button_crop, target_w=target_w, cap_w=cap_w)

        assert expanded.shape == (40, 120, 3)
        assert expanded.dtype == np.uint8
        # Bit-exact left cap assertion
        assert np.array_equal(expanded[:, :cap_w], button_crop[:, :cap_w])
        # Bit-exact right cap assertion
        assert np.array_equal(expanded[:, -cap_w:], button_crop[:, -cap_w:])

    def test_bit_exact_cap_preservation_2d_mask(self):
        mask = np.zeros((30, 60), dtype=np.uint8)
        mask[:, :12] = 255  # Left cap
        mask[:, -12:] = 128  # Right cap
        mask[:, 12:-12] = 64  # Middle

        expanded = expand_container_3slice(mask, target_w=90, cap_w=12)
        assert expanded.shape == (30, 90)
        assert np.array_equal(expanded[:, :12], mask[:, :12])
        assert np.array_equal(expanded[:, -12:], mask[:, -12:])

    def test_identity_when_target_w_equals_orig_w(self, button_crop):
        result = expand_container_3slice(button_crop, target_w=80, cap_w=16)
        assert np.array_equal(result, button_crop)
        assert result is not button_crop  # Independent copy

    def test_stretch_modes_execute(self, button_crop):
        for mode in ("bilinear", "nearest", "center_repeat", "repeat"):
            expanded = expand_container_3slice(
                button_crop, target_w=110, cap_w=16, stretch_mode=mode
            )
            assert expanded.shape == (40, 110, 3)
            assert np.array_equal(expanded[:, :16], button_crop[:, :16])
            assert np.array_equal(expanded[:, -16:], button_crop[:, -16:])

    def test_contraction_when_target_w_less_than_orig_w(self, button_crop):
        # Original width 80 contracted to 50 with cap_w=16 (2*16=32 <= 50)
        contracted = expand_container_3slice(button_crop, target_w=50, cap_w=16)
        assert contracted.shape == (40, 50, 3)
        assert np.array_equal(contracted[:, :16], button_crop[:, :16])
        assert np.array_equal(contracted[:, -16:], button_crop[:, -16:])

    def test_adaptive_cap_clamping(self):
        # Container width 20 is too narrow for cap_w=16.
        # With clamp_cap_w=True, effective cap_w becomes 10.
        tiny_crop = np.full((20, 20, 3), 100, dtype=np.uint8)
        tiny_crop[:, :10] = [10, 20, 30]
        tiny_crop[:, -10:] = [40, 50, 60]

        expanded = expand_container_3slice(tiny_crop, target_w=35, cap_w=16, clamp_cap_w=True)
        assert expanded.shape == (20, 35, 3)
        assert np.array_equal(expanded[:, :10], tiny_crop[:, :10])
        assert np.array_equal(expanded[:, -10:], tiny_crop[:, -10:])

    def test_narrow_container_raises_without_clamping(self, button_crop):
        with pytest.raises(ValueError, match="too narrow"):
            compute_effective_cap_w(width=20, cap_w=16, clamp_cap_w=False)

    def test_target_w_too_small_raises(self, button_crop):
        with pytest.raises(ValueError, match="must be at least 2 \\* cap_w"):
            expand_container_3slice(button_crop, target_w=30, cap_w=16, clamp_cap_w=False)


class Test1DGutterSeamInsertion:
    """Tests for insert_1d_gutter_seam and insert_1d_vertical_seam."""

    def test_horizontal_gutter_rigid_memory_copy(self, test_canvas):
        h, w = test_canvas.shape[:2]
        delta_y = 35
        seam_y = 90
        bg_color = (244, 250, 251)

        result = insert_1d_gutter_seam(test_canvas, seam_y=seam_y, delta_y=delta_y, bg_color=bg_color)

        assert result.shape == (h + delta_y, w, 3)
        # Upstream block bit-exact
        assert np.array_equal(result[:seam_y], test_canvas[:seam_y])
        # Downstream block bit-exact
        assert np.array_equal(result[seam_y + delta_y :], test_canvas[seam_y:])
        # Gutter seam fill
        assert np.all(result[seam_y : seam_y + delta_y] == bg_color)

    def test_vertical_gutter_rigid_memory_copy(self, test_canvas):
        h, w = test_canvas.shape[:2]
        delta_x = 25
        seam_x = 80
        bg_color = (240, 240, 240)

        result = insert_1d_vertical_seam(test_canvas, seam_x=seam_x, delta_x=delta_x, bg_color=bg_color)

        assert result.shape == (h, w + delta_x, 3)
        # Left block bit-exact
        assert np.array_equal(result[:, :seam_x], test_canvas[:, :seam_x])
        # Right block bit-exact
        assert np.array_equal(result[:, seam_x + delta_x :], test_canvas[:, seam_x:])
        # Gutter seam fill
        assert np.all(result[:, seam_x : seam_x + delta_x] == bg_color)

    def test_identity_when_delta_is_zero(self, test_canvas):
        result_h = insert_1d_gutter_seam(test_canvas, seam_y=50, delta_y=0)
        assert np.array_equal(result_h, test_canvas)
        assert result_h is not test_canvas

        result_v = insert_1d_vertical_seam(test_canvas, seam_x=50, delta_x=0)
        assert np.array_equal(result_v, test_canvas)
        assert result_v is not test_canvas

    def test_replicate_background_mode(self, test_canvas):
        # Put distinct pattern at row 70
        test_canvas[70, :, :] = np.arange(200)[:, None] % 255
        result = insert_1d_gutter_seam(test_canvas, seam_y=70, delta_y=15, bg_color="replicate")
        for dy in range(15):
            assert np.array_equal(result[70 + dy], test_canvas[70])

    def test_boundary_seam_insertion(self, test_canvas):
        h, w = test_canvas.shape[:2]
        # Top boundary seam (seam_y = 0)
        top_res = insert_1d_gutter_seam(test_canvas, seam_y=0, delta_y=20, bg_color=(255, 0, 0))
        assert top_res.shape == (h + 20, w, 3)
        assert np.array_equal(top_res[20:], test_canvas)

        # Bottom boundary seam (seam_y = h)
        bot_res = insert_1d_gutter_seam(test_canvas, seam_y=h, delta_y=20, bg_color=(0, 255, 0))
        assert bot_res.shape == (h + 20, w, 3)
        assert np.array_equal(bot_res[:h], test_canvas)

    def test_negative_delta_raises(self, test_canvas):
        with pytest.raises(ValueError, match="non-negative"):
            insert_1d_gutter_seam(test_canvas, seam_y=50, delta_y=-10)

    def test_out_of_bounds_seam_raises(self, test_canvas):
        h = test_canvas.shape[0]
        with pytest.raises(ValueError, match="out of bounds"):
            insert_1d_gutter_seam(test_canvas, seam_y=h + 10, delta_y=20)


class TestRedlineMetricsIntegration:
    """Verifies that elastic_seam operations pass redline.py:compute_redline_metrics with 100% PIM."""

    def test_single_horizontal_gutter_pim_100(self, test_canvas):
        seam_y = 100
        delta_y = 30
        out_canvas = insert_1d_gutter_seam(
            test_canvas, seam_y=seam_y, delta_y=delta_y, bg_color=(240, 248, 255)
        )

        seam = SeamDescriptor(
            seam_type="horizontal_gutter",
            axis="y",
            coord=seam_y,
            delta=delta_y,
        )

        report = compute_redline_metrics(test_canvas, out_canvas, seams=[seam])
        assert report.pim == 1.00000
        assert report.pixel_diff_count == 0
        assert report.passed is True

    def test_single_container_3slice_pim_100(self, test_canvas):
        bx0, by0, bx1, by1 = 20, 30, 100, 70
        cap_w = 16
        delta_w = 25

        # Place container in test canvas
        src = test_canvas.copy()
        src[by0:by1, bx0:bx1] = [220, 230, 242]
        src[by0:by1, bx0 : bx0 + cap_w] = [10, 50, 120]
        src[by0:by1, bx1 - cap_w : bx1] = [40, 60, 140]

        out_canvas, seam = apply_container_3slice_seam(
            src, bbox=(bx0, by0, bx1, by1), delta_w=delta_w, cap_w=cap_w
        )

        report = compute_redline_metrics(src, out_canvas, seams=[seam])
        assert report.pim == 1.00000
        assert report.pixel_diff_count == 0
        assert report.passed is True

    def test_multiple_mixed_seams_pim_100(self, test_canvas):
        # 1 container expansion + 2 horizontal gutters applied together
        bx0, by0, bx1, by1 = 30, 40, 110, 80
        cap_w = 16
        delta_w = 20

        src = test_canvas.copy()
        src[by0:by1, bx0:bx1] = [210, 220, 230]
        src[by0:by1, bx0 : bx0 + cap_w] = [15, 45, 90]
        src[by0:by1, bx1 - cap_w : bx1] = [25, 55, 110]

        seams = [
            SeamDescriptor(
                seam_type="container_3slice",
                axis="x",
                coord=bx0,
                delta=delta_w,
                bbox=(bx0, by0, bx1, by1),
                cap_w=cap_w,
            ),
            SeamDescriptor(seam_type="horizontal_gutter", axis="y", coord=120, delta=25),
            SeamDescriptor(seam_type="horizontal_gutter", axis="y", coord=160, delta=15),
        ]

        out_canvas = apply_seams(src, seams, bg_color=(245, 245, 245))

        report = compute_redline_metrics(src, out_canvas, seams=seams)
        assert report.pim == 1.00000
        assert report.pixel_diff_count == 0
        assert report.passed is True

    def test_downstream_container_shifted_by_upstream_gutter(self, test_canvas):
        # Container at y in [140, 180] downstream of gutter at y=100 (+40px)
        bx0, by0, bx1, by1 = 20, 140, 100, 180
        cap_w = 16
        delta_w = 20

        src = test_canvas.copy()
        src[by0:by1, bx0:bx1] = [210, 220, 230]
        src[by0:by1, bx0 : bx0 + cap_w] = [15, 45, 90]
        src[by0:by1, bx1 - cap_w : bx1] = [25, 55, 110]

        seams = [
            SeamDescriptor(seam_type="horizontal_gutter", axis="y", coord=100, delta=40),
            SeamDescriptor(
                seam_type="container_3slice",
                axis="x",
                coord=bx0,
                delta=delta_w,
                bbox=(bx0, by0, bx1, by1),
                cap_w=cap_w,
            ),
        ]

        out_canvas = apply_seams(src, seams, bg_color=(245, 245, 245))

        report = compute_redline_metrics(src, out_canvas, seams=seams)
        assert report.pim == 1.00000
        assert report.pixel_diff_count == 0
        assert report.passed is True


class TestCoordinateMappingAndRegistry:
    """Tests for map_point, map_bbox, and SeamRegistry."""

    def test_point_and_bbox_mapping(self):
        seams = [
            SeamDescriptor(seam_type="horizontal_gutter", axis="y", coord=100, delta=50),
            SeamDescriptor(seam_type="vertical_gutter", axis="x", coord=80, delta=30),
        ]

        # Point upstream of both seams
        assert map_point((50.0, 50.0), seams) == (50.0, 50.0)
        # Point downstream of horizontal seam
        assert map_point((50.0, 120.0), seams) == (50.0, 170.0)
        # Point downstream of both seams
        assert map_point((90.0, 110.0), seams) == (120.0, 160.0)

        # Bbox downstream of both
        bbox = (90, 110, 140, 150)
        mapped = map_bbox(bbox, seams)
        assert mapped == (120, 160, 170, 200)

    def test_seam_registry_lifecycle(self, test_canvas):
        registry = SeamRegistry()
        s1 = registry.register_horizontal_gutter(coord=100, delta=30)
        s2 = registry.register_vertical_gutter(coord=80, delta=20)
        s3 = registry.register_container_3slice(bbox=(20, 30, 90, 70), delta=15, cap_w=16)

        assert len(registry.seams) == 3
        assert registry.seams[0] == s1
        assert registry.seams[1] == s2
        assert registry.seams[2] == s3

        # Apply through registry
        applied = registry.apply(test_canvas)
        assert applied.shape == (200 + 30, 200 + 20, 3)

        registry.clear()
        assert len(registry.seams) == 0
