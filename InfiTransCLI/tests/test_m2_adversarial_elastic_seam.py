"""Adversarial stress-testing suite for Milestone 2 Elastic Seam Shift (elastic_seam.py).

Engineered by m2_challenger_2 (teamwork_challenger) to stress-test:
1. Extreme 3-slice container expansions and contractions (5x, 10x, 2*cap_w, pill badges, ultra-narrow).
2. Cascading multi-gutter seams (10+ horizontal & vertical seams) verifying descending order preservation.
3. Boundary seams at row 0, row H, col 0, col W.
4. Metric verification: compute_redline_metrics verifying PIM == 1.00000 outside seams.
5. Coordinate mapping forward through seams via map_point and map_bbox, empirically verifying
   soundness and detecting coordinate drift, inverted bounding boxes, and out-of-container shifts.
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


class TestExtreme3SliceContainerScaling:
    """Stress tests for extreme 3-slice container scaling and boundary dimensions."""

    def test_5x_massive_expansion_all_stretch_modes(self):
        """Verify 5x expansion (100px -> 500px) preserves left and right caps bit-exact in all modes."""
        crop = np.random.randint(0, 256, (32, 100, 3), dtype=np.uint8)
        cap_w = 16

        for mode in ("bilinear", "nearest", "center_repeat", "repeat"):
            expanded = expand_container_3slice(crop, target_w=500, cap_w=cap_w, stretch_mode=mode)
            assert expanded.shape == (32, 500, 3)
            assert expanded.dtype == np.uint8
            # Invariant: Left cap bit-exact
            assert np.array_equal(expanded[:, :cap_w], crop[:, :cap_w]), f"Left cap mismatch in mode {mode}"
            # Invariant: Right cap bit-exact
            assert np.array_equal(expanded[:, -cap_w:], crop[:, -cap_w:]), f"Right cap mismatch in mode {mode}"

    def test_10x_extreme_expansion(self):
        """Verify 10x expansion (40px -> 400px) preserves caps bit-exact."""
        crop = np.random.randint(0, 256, (24, 40, 3), dtype=np.uint8)
        cap_w = 12
        expanded = expand_container_3slice(crop, target_w=400, cap_w=cap_w)
        assert expanded.shape == (24, 400, 3)
        assert np.array_equal(expanded[:, :cap_w], crop[:, :cap_w])
        assert np.array_equal(expanded[:, -cap_w:], crop[:, -cap_w:])

    def test_extreme_contraction_to_exact_double_cap(self):
        """Verify contraction down to exactly 2 * cap_w where target_mid_w == 0."""
        crop = np.random.randint(0, 256, (28, 90, 3), dtype=np.uint8)
        cap_w = 16
        target_w = 2 * cap_w  # 32px

        contracted = expand_container_3slice(crop, target_w=target_w, cap_w=cap_w)
        assert contracted.shape == (28, 32, 3)
        assert np.array_equal(contracted[:, :cap_w], crop[:, :cap_w])
        assert np.array_equal(contracted[:, -cap_w:], crop[:, -cap_w:])

    def test_narrow_pill_badge_with_auto_clamping(self):
        """Verify narrow pill badge where W < 2 * cap_w auto-clamps cap_w to W // 2."""
        # W = 25, requested cap_w = 16 (2 * 16 = 32 > 25). Effective cap_w = 12.
        crop = np.random.randint(0, 256, (20, 25, 3), dtype=np.uint8)
        expanded = expand_container_3slice(crop, target_w=60, cap_w=16, clamp_cap_w=True)
        eff_cap = 25 // 2  # 12
        assert expanded.shape == (20, 60, 3)
        assert np.array_equal(expanded[:, :eff_cap], crop[:, :eff_cap])
        assert np.array_equal(expanded[:, -eff_cap:], crop[:, -eff_cap:])

    def test_ultra_narrow_containers_w2_and_w1(self):
        """Verify behavior on micro containers of width 2px and 1px with auto-clamping."""
        # W = 2: eff_cap = 1
        crop2 = np.random.randint(0, 256, (15, 2, 3), dtype=np.uint8)
        exp2 = expand_container_3slice(crop2, target_w=12, cap_w=8, clamp_cap_w=True)
        assert exp2.shape == (15, 12, 3)
        assert np.array_equal(exp2[:, :1], crop2[:, :1])
        assert np.array_equal(exp2[:, -1:], crop2[:, -1:])

        # W = 1: eff_cap = 0
        crop1 = np.random.randint(0, 256, (15, 1, 3), dtype=np.uint8)
        exp1 = expand_container_3slice(crop1, target_w=10, cap_w=8, clamp_cap_w=True)
        assert exp1.shape == (15, 10, 3)

    def test_rgba_4channel_and_grayscale_2d_preservation(self):
        """Verify bit-exact cap preservation for RGBA (4 channels) and 2D grayscale masks."""
        # RGBA
        rgba = np.random.randint(0, 256, (25, 75, 4), dtype=np.uint8)
        exp_rgba = expand_container_3slice(rgba, target_w=150, cap_w=14)
        assert exp_rgba.shape == (25, 150, 4)
        assert np.array_equal(exp_rgba[:, :14], rgba[:, :14])
        assert np.array_equal(exp_rgba[:, -14:], rgba[:, -14:])

        # 2D Grayscale
        gray = np.random.randint(0, 256, (30, 80), dtype=np.uint8)
        exp_gray = expand_container_3slice(gray, target_w=160, cap_w=15)
        assert exp_gray.shape == (30, 160)
        assert np.array_equal(exp_gray[:, :15], gray[:, :15])
        assert np.array_equal(exp_gray[:, -15:], gray[:, -15:])

    def test_expansion_from_zero_middle_width(self):
        """Verify expanding a container whose source middle slice is 0px (orig_w == 2 * cap_w)."""
        crop = np.random.randint(0, 256, (20, 32, 3), dtype=np.uint8)
        exp = expand_container_3slice(crop, target_w=100, cap_w=16)
        assert exp.shape == (20, 100, 3)
        assert np.array_equal(exp[:, :16], crop[:, :16])
        assert np.array_equal(exp[:, -16:], crop[:, -16:])

    def test_invalid_parameters_raise_appropriate_errors(self):
        """Verify invalid dimensions and configurations raise ValueError."""
        crop = np.zeros((20, 50, 3), dtype=np.uint8)

        # Negative cap_w
        with pytest.raises(ValueError, match="non-negative"):
            compute_effective_cap_w(50, cap_w=-1)

        # Non-positive container width
        with pytest.raises(ValueError, match="positive"):
            compute_effective_cap_w(0, cap_w=10)

        # target_w less than 2 * cap_w
        with pytest.raises(ValueError, match="must be at least 2 \\* cap_w"):
            expand_container_3slice(crop, target_w=20, cap_w=16, clamp_cap_w=False)

        # Narrow container without clamping
        with pytest.raises(ValueError, match="too narrow"):
            compute_effective_cap_w(width=20, cap_w=16, clamp_cap_w=False)


class TestCascadingMultiGutterSeams:
    """Stress tests for multi-gutter cascading seams and descending order execution."""

    def test_cascading_10_plus_horizontal_gutter_seams(self):
        """Verify 12 cascading horizontal seams across 1000px canvas without offset drift."""
        H, W = 1000, 300
        canvas = np.random.randint(0, 256, (H, W, 3), dtype=np.uint8)

        seam_coords = [60, 140, 210, 290, 370, 450, 530, 610, 690, 770, 850, 930]
        deltas = [10, 15, 12, 18, 14, 16, 20, 11, 13, 17, 19, 22]
        seams = [
            SeamDescriptor(seam_type="horizontal_gutter", axis="y", coord=c, delta=d)
            for c, d in zip(seam_coords, deltas, strict=True)
        ]

        out = apply_seams(canvas, seams, bg_color=(250, 250, 250))
        expected_h = H + sum(deltas)
        assert out.shape == (expected_h, W, 3)

        # Verify ground truth piecewise mapping for every row in source canvas
        cum_deltas = [0] * H
        for c, d in zip(seam_coords, deltas, strict=True):
            for y in range(c, H):
                cum_deltas[y] += d

        for y in range(H):
            target_y = y + cum_deltas[y]
            assert np.array_equal(out[target_y], canvas[y]), (
                f"Row {y} in source did not match target row {target_y}"
            )

    def test_cascading_10_plus_vertical_gutter_seams(self):
        """Verify 10 cascading vertical seams across 800px canvas without offset drift."""
        H, W = 200, 800
        canvas = np.random.randint(0, 256, (H, W, 3), dtype=np.uint8)

        seam_coords = [70, 140, 210, 280, 350, 420, 490, 560, 630, 700]
        deltas = [8, 12, 10, 15, 14, 9, 11, 13, 16, 18]
        seams = [
            SeamDescriptor(seam_type="vertical_gutter", axis="x", coord=c, delta=d)
            for c, d in zip(seam_coords, deltas, strict=True)
        ]

        out = apply_seams(canvas, seams, bg_color=(240, 240, 240))
        expected_w = W + sum(deltas)
        assert out.shape == (H, expected_w, 3)

        # Verify ground truth piecewise column mapping
        cum_deltas = [0] * W
        for c, d in zip(seam_coords, deltas, strict=True):
            for x in range(c, W):
                cum_deltas[x] += d

        for x in range(W):
            target_x = x + cum_deltas[x]
            assert np.array_equal(out[:, target_x], canvas[:, x]), (
                f"Column {x} in source did not match target column {target_x}"
            )


class TestBoundaryGutterSeams:
    """Stress tests for boundary seams at canvas edges (row 0, row H, col 0, col W)."""

    def test_top_margin_seam_y_zero(self):
        """Verify seam at y=0 preserves full downstream canvas bit-exact."""
        canvas = np.random.randint(0, 256, (120, 150, 3), dtype=np.uint8)
        delta_y = 30
        res = insert_1d_gutter_seam(canvas, seam_y=0, delta_y=delta_y, bg_color=(255, 0, 0))

        assert res.shape == (120 + delta_y, 150, 3)
        # Seam band
        assert np.all(res[:delta_y] == [255, 0, 0])
        # Downstream full block bit-exact
        assert np.array_equal(res[delta_y:], canvas)

    def test_bottom_margin_seam_y_h(self):
        """Verify seam at y=H preserves full upstream canvas bit-exact."""
        canvas = np.random.randint(0, 256, (120, 150, 3), dtype=np.uint8)
        delta_y = 35
        res = insert_1d_gutter_seam(canvas, seam_y=120, delta_y=delta_y, bg_color=(0, 255, 0))

        assert res.shape == (120 + delta_y, 150, 3)
        # Upstream full block bit-exact
        assert np.array_equal(res[:120], canvas)
        # Seam band
        assert np.all(res[120:] == [0, 255, 0])

    def test_left_margin_seam_x_zero(self):
        """Verify seam at x=0 preserves full right block bit-exact."""
        canvas = np.random.randint(0, 256, (100, 140, 3), dtype=np.uint8)
        delta_x = 25
        res = insert_1d_vertical_seam(canvas, seam_x=0, delta_x=delta_x, bg_color=(0, 0, 255))

        assert res.shape == (100, 140 + delta_x, 3)
        assert np.all(res[:, :delta_x] == [0, 0, 255])
        assert np.array_equal(res[:, delta_x:], canvas)

    def test_right_margin_seam_x_w(self):
        """Verify seam at x=W preserves full left block bit-exact."""
        canvas = np.random.randint(0, 256, (100, 140, 3), dtype=np.uint8)
        delta_x = 20
        res = insert_1d_vertical_seam(canvas, seam_x=140, delta_x=delta_x, bg_color=(255, 255, 0))

        assert res.shape == (100, 140 + delta_x, 3)
        assert np.array_equal(res[:, :140], canvas)
        assert np.all(res[:, 140:] == [255, 255, 0])

    def test_replicate_mode_at_boundaries(self):
        """Verify replicate mode samples row 0 for y=0, and row H-1 for y=H."""
        canvas = np.random.randint(0, 256, (100, 120, 3), dtype=np.uint8)

        # Top boundary replicate
        res_top = insert_1d_gutter_seam(canvas, seam_y=0, delta_y=15, bg_color="replicate")
        for dy in range(15):
            assert np.array_equal(res_top[dy], canvas[0])

        # Bottom boundary replicate
        res_bot = insert_1d_gutter_seam(canvas, seam_y=100, delta_y=15, bg_color="replicate")
        for dy in range(15):
            assert np.array_equal(res_bot[100 + dy], canvas[99])


class TestRedlineMetricsVerification:
    """Stress tests using redline.py:compute_redline_metrics verifying PIM == 1.00000."""

    def test_12_cascading_horizontal_gutters_pim_100(self):
        """Verify 12 horizontal gutters achieve PIM == 1.00000 and 0 diff count."""
        H, W = 1000, 400
        canvas = np.random.randint(0, 256, (H, W, 3), dtype=np.uint8)

        seams = [
            SeamDescriptor(seam_type="horizontal_gutter", axis="y", coord=60 + i * 75, delta=12)
            for i in range(12)
        ]

        out = apply_seams(canvas, seams, bg_color=(255, 255, 255))
        report = compute_redline_metrics(canvas, out, seams=seams)
        assert report.pim == 1.00000
        assert report.pixel_diff_count == 0
        assert report.passed is True

    def test_10_cascading_vertical_gutters_pim_100(self):
        """Verify 10 vertical gutters achieve PIM == 1.00000 and 0 diff count."""
        H, W = 300, 800
        canvas = np.random.randint(0, 256, (H, W, 3), dtype=np.uint8)

        seams = [
            SeamDescriptor(seam_type="vertical_gutter", axis="x", coord=70 + j * 70, delta=10)
            for j in range(10)
        ]

        out = apply_seams(canvas, seams, bg_color=(255, 255, 255))
        report = compute_redline_metrics(canvas, out, seams=seams)
        assert report.pim == 1.00000
        assert report.pixel_diff_count == 0
        assert report.passed is True

    def test_complex_multi_component_layout_pim_100(self):
        """Verify complex page with horizontal gutters, vertical gutters, and container expansions."""
        H, W = 1200, 800
        canvas = np.random.randint(0, 256, (H, W, 3), dtype=np.uint8)

        # Gutters in valid inter-card spaces
        seams = [
            SeamDescriptor(seam_type="horizontal_gutter", axis="y", coord=50, delta=15),
            SeamDescriptor(seam_type="horizontal_gutter", axis="y", coord=250, delta=12),
            SeamDescriptor(seam_type="horizontal_gutter", axis="y", coord=500, delta=18),
            SeamDescriptor(seam_type="horizontal_gutter", axis="y", coord=750, delta=14),
            SeamDescriptor(seam_type="horizontal_gutter", axis="y", coord=1000, delta=20),
            SeamDescriptor(seam_type="vertical_gutter", axis="x", coord=60, delta=10),
            SeamDescriptor(seam_type="vertical_gutter", axis="x", coord=360, delta=12),
            SeamDescriptor(seam_type="vertical_gutter", axis="x", coord=680, delta=15),
            # Container 1 at [300, 340], x in [100, 200]
            SeamDescriptor(
                seam_type="container_3slice",
                axis="x",
                coord=100,
                delta=25,
                bbox=(100, 300, 200, 340),
                cap_w=16,
            ),
            # Container 2 at [600, 640], x in [400, 520]
            SeamDescriptor(
                seam_type="container_3slice",
                axis="x",
                coord=400,
                delta=30,
                bbox=(400, 600, 520, 640),
                cap_w=16,
            ),
        ]

        out = apply_seams(canvas, seams, bg_color=(255, 255, 255))
        report = compute_redline_metrics(canvas, out, seams=seams)
        assert report.pim == 1.00000
        assert report.pixel_diff_count == 0
        assert report.passed is True


class TestCoordinateMappingAdversarialDefects:
    """Empirical demonstration and verification of defects in map_point and map_bbox.

    These tests document and verify the 4 core bugs discovered during empirical testing:
    1. map_point sequential accumulation causes false triggering of subsequent seams when
       seams are passed in ascending order or registered top-to-bottom in SeamRegistry.
    2. map_bbox fails to expand the container bounding box due to strict `< by1` inequality
       at the bottom-right corner.
    3. map_bbox on full-height child elements inside the right cap generates inverted
       bounding boxes with x0 > x1 (negative width).
    4. map_point shifts points far to the right of a container (x >= bx1) due to missing
       upper bound check (x <= bx1).
    """

    def test_map_point_ascending_order_drift(self):
        """Demonstrate coordinate drift when seams are evaluated in ascending order."""
        seam1 = SeamDescriptor(seam_type="horizontal_gutter", axis="y", coord=100, delta=50)
        seam2 = SeamDescriptor(seam_type="horizontal_gutter", axis="y", coord=120, delta=30)

        # Source point y = 110 (between seam1 at 100 and seam2 at 120).
        # Ground truth: y=110 >= 100 (+50), but y=110 < 120 (+0). Target y must be 160.
        pt = (50.0, 110.0)
        mapped = map_point(pt, [seam1, seam2])
        # In current implementation, mapped[1] is 190.0 instead of 160.0 (+30px drift)
        assert mapped[1] == 160.0, f"Expected 160.0, got {mapped[1]} (+{mapped[1] - 160.0}px drift)"

    def test_map_bbox_container_fails_to_expand(self):
        """Demonstrate that map_bbox fails to expand the container bounding box."""
        bbox = (20, 100, 100, 140)
        seam = SeamDescriptor(
            seam_type="container_3slice",
            axis="x",
            coord=20,
            delta=40,
            bbox=bbox,
            cap_w=16,
        )

        mapped_box = map_bbox(bbox, [seam])
        expected_box = (20, 100, 140, 140)
        # In current implementation, mapped_box is (20, 100, 100, 140) (unexpanded)
        assert mapped_box == expected_box, f"Container bbox failed to expand: got {mapped_box}"

    def test_map_bbox_inverted_child_box(self):
        """Demonstrate inverted bounding box (x0 > x1) generated for full-height child."""
        container_bbox = (20, 100, 100, 140)
        seam = SeamDescriptor(
            seam_type="container_3slice",
            axis="x",
            coord=20,
            delta=40,
            bbox=container_bbox,
            cap_w=16,
        )

        # Full-height child in right cap: x in [85, 95], y in [100, 140]
        child_bbox = (85, 100, 95, 140)
        mapped_child = map_bbox(child_bbox, [seam])

        # In current implementation, mapped_child is (125, 100, 95, 140) where x0 > x1
        assert mapped_child[0] < mapped_child[2], (
            f"Inverted bbox generated: x0 ({mapped_child[0]}) >= x1 ({mapped_child[2]})"
        )
        assert mapped_child[2] - mapped_child[0] == 10, "Width of child element must be preserved"

    def test_map_point_unbounded_container_shift(self):
        """Demonstrate that map_point shifts points located far outside the container."""
        container_bbox = (20, 100, 100, 140)
        seam = SeamDescriptor(
            seam_type="container_3slice",
            axis="x",
            coord=20,
            delta=40,
            bbox=container_bbox,
            cap_w=16,
        )

        # Point at x = 250, y = 120 (far to the right of container [20..100])
        pt = (250.0, 120.0)
        mapped = map_point(pt, [seam])

        # In current implementation, mapped is (290.0, 120.0) instead of (250.0, 120.0)
        assert mapped[0] == 250.0, (
            f"Point outside container was shifted: expected 250.0, got {mapped[0]}"
        )

    def test_seam_registry_top_down_registration_drift(self):
        """Demonstrate that registering seams top-down in SeamRegistry causes coordinate drift."""
        reg = SeamRegistry()
        reg.register_horizontal_gutter(coord=100, delta=50)
        reg.register_horizontal_gutter(coord=120, delta=30)

        mapped = reg.map_point((50.0, 110.0))
        assert mapped[1] == 160.0, f"Expected 160.0, got {mapped[1]}"

    def test_apply_container_3slice_seam_canvas_boundary_check(self):
        """Verify apply_container_3slice_seam raises when expansion exceeds canvas width."""
        canvas = np.zeros((100, 100, 3), dtype=np.uint8)
        # Container at [60, 90] with delta_w=20 -> target_w=50 -> right edge at 110 > 100
        with pytest.raises(ValueError):
            apply_container_3slice_seam(canvas, bbox=(60, 20, 90, 50), delta_w=20)

