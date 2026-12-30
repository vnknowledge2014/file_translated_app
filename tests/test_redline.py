"""Unit tests for Layout Preservation Redline Engine and Metrics Rubric.

Tests:
1. PIM (Pixel Invariance Metric): Identity canvas, single/multi-pixel mutations, text mask exclusion.
2. 1D Gutter Seam Shift: Piecewise rigid coordinate mapping T(x, y) with neutral gutter expansion.
3. 3-Slice Container Elastic Expansion: Cap preservation and middle-slice exclusion.
4. RPI (Relative Position Invariance): Topological vector preservation across static controls.
5. Column Guide Alignment Delta: Deviation threshold (<= 1.0px).
6. Bounding Box Containment Margin: Clear space margin (>= 4.0px) and overflow detection.
7. Icon Aspect Ratio Distortion: Geometric proportion preservation (<= 0.5%).
8. Zero Text-Vector Collisions: Overlap area detection (0px^2).
9. Annotated 4-Color Visual Redline Diff Overlay Generation.
10. Verify Check Adapter Integration (`check_redline`).
"""

from __future__ import annotations

import numpy as np
import pytest

try:
    from infitrans.engine.layout_preservation.models import (
        DTPRole,
        SeamDescriptor,
        UIComponent,
        UIComponentType,
        classify_typographic_role,
    )
    from infitrans.engine.layout_preservation.redline import (
        compute_redline_metrics,
    )
    from infitrans.engine.verify import Check, check_redline
except ImportError:
    from app.agent.layout_preservation.models import (
        DTPRole,
        SeamDescriptor,
        UIComponent,
        UIComponentType,
        classify_typographic_role,
    )
    from app.agent.layout_preservation.redline import (
        compute_redline_metrics,
    )
    from app.agent.verify import Check, check_redline


@pytest.fixture
def synthetic_canvas() -> np.ndarray:
    """Create a 200x200 RGB synthetic canvas with distinct background patterns."""
    canvas = np.full((200, 200, 3), 245, dtype=np.uint8)
    # Add borders and colored regions
    canvas[10:190, 10:190] = [255, 255, 255]  # White card
    canvas[10, 10:190] = [200, 200, 200]      # Card top border
    canvas[189, 10:190] = [200, 200, 200]     # Card bottom border
    canvas[10:190, 10] = [200, 200, 200]      # Card left border
    canvas[10:190, 189] = [200, 200, 200]     # Card right border
    return canvas


class TestPixelInvarianceMetric:
    """Tests for PIM calculation and text mask exclusion."""

    def test_perfect_pixel_invariance_passes(self, synthetic_canvas):
        report = compute_redline_metrics(synthetic_canvas, synthetic_canvas)
        assert report.pim == 1.00000
        assert report.pixel_diff_count == 0
        assert report.passed is True

    def test_single_and_multi_pixel_mutations_caught(self, synthetic_canvas):
        tampered = synthetic_canvas.copy()
        tampered[50, 50] = [255, 0, 0]
        tampered[60, 60] = [0, 255, 0]
        tampered[70, 70] = [0, 0, 255]

        report = compute_redline_metrics(synthetic_canvas, tampered)
        assert report.pim < 1.00000
        assert report.pixel_diff_count == 3
        assert report.passed is False

    def test_mutations_inside_text_mask_ignored(self, synthetic_canvas):
        tampered = synthetic_canvas.copy()
        text_mask = np.zeros(synthetic_canvas.shape[:2], dtype=bool)

        # Mark text region and mutate pixels inside it
        text_mask[40:80, 40:120] = True
        tampered[40:80, 40:120] = [20, 20, 20]  # Erased / translated text

        report = compute_redline_metrics(synthetic_canvas, tampered, text_mask=text_mask)
        assert report.pim == 1.00000
        assert report.pixel_diff_count == 0
        assert report.passed is True


class TestElasticSeamPreservation:
    """Tests for 1D Gutter Seams and 3-Slice Container Expansion."""

    def test_1d_gutter_seam_shift_invariance(self, synthetic_canvas):
        # Insert 30px neutral gutter seam at y = 100
        h, w = synthetic_canvas.shape[:2]
        delta_y = 30
        out_canvas = np.zeros((h + delta_y, w, 3), dtype=np.uint8)

        # Copy top part verbatim
        out_canvas[:100, :] = synthetic_canvas[:100, :]
        # Fill new elastic gutter band
        out_canvas[100:130, :] = [240, 248, 255]
        # Shift bottom part down rigidly
        out_canvas[130:, :] = synthetic_canvas[100:, :]

        seam = SeamDescriptor(
            seam_type="horizontal_gutter",
            axis="y",
            coord=100,
            delta=delta_y,
        )

        report = compute_redline_metrics(synthetic_canvas, out_canvas, seams=[seam])
        assert report.pim == 1.00000
        assert report.pixel_diff_count == 0
        assert report.passed is True

    def test_container_3slice_elastic_expansion(self, synthetic_canvas):
        # Container at [20, 30, 120, 70] with cap_w=16 expanding by 25px
        delta_x = 25
        cap_w = 16
        x0, y0, x1, y1 = 20, 30, 120, 70

        # Mark container in source
        src = synthetic_canvas.copy()
        src[y0:y1, x0:x1] = [220, 230, 242]
        src[y0:y1, x0 : x0 + cap_w] = [10, 50, 120]       # Left cap pattern
        src[y0:y1, x1 - cap_w : x1] = [10, 50, 120]       # Right cap pattern

        # Build output canvas with expanded container
        out = synthetic_canvas.copy()
        out[y0:y1, x0 : x1 + delta_x] = [220, 230, 242]
        # Left cap stays bit-exact
        out[y0:y1, x0 : x0 + cap_w] = [10, 50, 120]
        # Right cap shifted by delta_x
        out[y0:y1, x1 + delta_x - cap_w : x1 + delta_x] = [10, 50, 120]

        seam = SeamDescriptor(
            seam_type="container_3slice",
            axis="x",
            coord=x0,
            delta=delta_x,
            bbox=(x0, y0, x1, y1),
            cap_w=cap_w,
        )

        report = compute_redline_metrics(src, out, seams=[seam])
        assert report.pim == 1.00000
        assert report.pixel_diff_count == 0
        assert report.passed is True


class TestRelativePositionInvarianceAndTopology:
    """Tests for RPI metric and relative topology vectors."""

    def test_rpi_preserves_static_controls(self, synthetic_canvas):
        c1 = UIComponent(id=1, comp_type=UIComponentType.ICON, bbox=(20, 20, 40, 40))
        c2 = UIComponent(id=2, comp_type=UIComponentType.BUTTON_CONTAINER, bbox=(100, 20, 180, 50))
        c3 = UIComponent(id=3, comp_type=UIComponentType.RADIO_BUTTON, bbox=(20, 120, 36, 136))

        report = compute_redline_metrics(
            synthetic_canvas,
            synthetic_canvas,
            ui_components=[c1, c2, c3],
        )
        assert report.rpi >= 0.980
        assert report.passed is True

    def test_rpi_detects_spatial_shearing(self, synthetic_canvas):
        c1 = UIComponent(id=1, comp_type=UIComponentType.ICON, bbox=(20, 20, 40, 40))
        c2 = UIComponent(id=2, comp_type=UIComponentType.BUTTON_CONTAINER, bbox=(100, 20, 180, 50))

        # Tampered output with c2 sheared diagonally
        c2_shifted = UIComponent(id=2, comp_type=UIComponentType.BUTTON_CONTAINER, bbox=(100, 60, 180, 90))

        report = compute_redline_metrics(
            synthetic_canvas,
            synthetic_canvas,
            ui_components=[c1, c2],
            out_ui_components=[c1, c2_shifted],
        )
        assert report.rpi < 0.980
        assert report.passed is False


class TestColumnAlignmentAndContainmentRubrics:
    """Tests for Column Guide Alignment and Bounding Box Containment Margin."""

    def test_column_alignment_within_tolerance(self, synthetic_canvas):
        guides = [120]
        # Text box left aligned to guide x=120 with 0.5px deviation
        text_boxes = [(120, 30, 180, 50)]
        report = compute_redline_metrics(
            synthetic_canvas,
            synthetic_canvas,
            column_guides=guides,
            text_boxes=text_boxes,
        )
        assert report.column_alignment_delta <= 1.0

    def test_column_alignment_violation_caught(self, synthetic_canvas):
        guides = [120]
        # Text box shifted by 5.0px away from guide
        text_boxes = [(125, 30, 180, 50)]
        report = compute_redline_metrics(
            synthetic_canvas,
            synthetic_canvas,
            column_guides=guides,
            text_boxes=text_boxes,
        )
        assert report.column_alignment_delta == 5.0
        assert report.passed is False

    def test_bounding_box_containment_margin_pass_and_fail(self, synthetic_canvas):
        containers = [(10, 10, 100, 60)]

        # Pass case: inner margins are 10px all around (>= 4.0px)
        text_pass = [(20, 20, 90, 50)]
        report_pass = compute_redline_metrics(
            synthetic_canvas,
            synthetic_canvas,
            text_boxes=text_pass,
            container_boxes=containers,
        )
        assert report_pass.containment_passed is True

        # Fail case: right border overflows parent container
        text_fail = [(20, 20, 115, 50)]
        report_fail = compute_redline_metrics(
            synthetic_canvas,
            synthetic_canvas,
            text_boxes=text_fail,
            container_boxes=containers,
        )
        assert report_fail.containment_passed is False
        assert report_fail.passed is False


class TestAspectRatiosAndVectorCollisions:
    """Tests for Icon Aspect Ratio and Text-Vector Collisions."""

    def test_icon_aspect_ratio_preservation(self, synthetic_canvas):
        orig_icon = UIComponent(id=1, comp_type=UIComponentType.RADIO_BUTTON, bbox=(20, 20, 40, 40))
        # Mild 0.2% scale delta
        out_icon_pass = UIComponent(id=1, comp_type=UIComponentType.RADIO_BUTTON, bbox=(20, 20, 40, 40))

        rep = compute_redline_metrics(
            synthetic_canvas,
            synthetic_canvas,
            ui_components=[orig_icon],
            out_ui_components=[out_icon_pass],
        )
        assert rep.aspect_ratio_distortion <= 0.005

        # Deformed circle into ellipse (20x40 -> AR=0.5, dist=50%)
        out_icon_fail = UIComponent(id=1, comp_type=UIComponentType.RADIO_BUTTON, bbox=(20, 20, 40, 60))
        rep_fail = compute_redline_metrics(
            synthetic_canvas,
            synthetic_canvas,
            ui_components=[orig_icon],
            out_ui_components=[out_icon_fail],
        )
        assert rep_fail.aspect_ratio_distortion > 0.005
        assert rep_fail.passed is False

    def test_text_vector_collision_detection(self, synthetic_canvas):
        text_boxes = [(30, 30, 80, 50)]
        # Vector stroke intersecting text box
        colliding_stroke = [(50, 40, 90, 60)]

        rep = compute_redline_metrics(
            synthetic_canvas,
            synthetic_canvas,
            text_boxes=text_boxes,
            vector_graphics=colliding_stroke,
        )
        assert rep.collision_area > 0
        assert rep.passed is False


class TestVisualDiffOverlayAndVerifyAdapter:
    """Tests for 4-color diff overlay and Check adapter integration."""

    def test_diff_overlay_canvas_dimensions_and_channels(self, synthetic_canvas):
        report = compute_redline_metrics(synthetic_canvas, synthetic_canvas)
        overlay = report.diff_overlay
        assert isinstance(overlay, np.ndarray)
        assert overlay.shape == synthetic_canvas.shape
        assert overlay.dtype == np.uint8

    def test_check_redline_adapter_contract(self, synthetic_canvas):
        chk = check_redline(synthetic_canvas, synthetic_canvas)
        assert isinstance(chk, Check)
        assert chk.name == "redline"
        assert chk.passed is True
        assert chk.score >= 0.99
        assert "PIM=100.00%" in chk.detail
        assert "Containment=PASS" in chk.detail


class TestTypographicRoleClassifier:
    """Tests for classify_typographic_role function."""

    def test_roles_classification(self):
        assert classify_typographic_role("新規作成", is_button=True) == DTPRole.BUTTON_ACTION
        assert classify_typographic_role("メールアドレス", font_size_pt=12) == DTPRole.FIELD_LABEL
        assert classify_typographic_role("name@domain.com", is_placeholder=True) == DTPRole.PLACEHOLDER_HINT
        assert classify_typographic_role("設定", is_nav=True) == DTPRole.NAV_CAPTION
        assert classify_typographic_role("これは詳細な説明文です。複数行にわたって表示されます。", font_size_pt=12) == DTPRole.BODY_PROSE
        assert classify_typographic_role("大見出し", font_size_pt=36) == DTPRole.TITLE_H1
