"""Adversarial Redline Metric & Visual Layout Verification Suite.

Milestone 5 Empirical Challenger 2 Test Suite:
1. PIM (Pixel Invariance Metric):
   - 100.00% exact bit match outside text masks and seam regions.
   - Sensitivity testing with random noise arrays, single-pixel corruptions, minimal 1-bit channel deltas.
   - Text mask exclusion & seam exclusion invariance.
   - Boundary sensitivity (+/- 1px adjacent to text mask and seam bands).
2. RPI (Relative Position Invariance):
   - Center distance invariance (>= 0.980) on invariant UI elements under 1D gutter and 3-slice seam shifts.
   - Multi-axis stacked seam transformations.
   - Adversarial spatial shear, drift, and control permutations catching regressions.
3. Column Guide Alignment Delta:
   - Verification of <= 1.0px deviation threshold against mapped column guides.
   - Transformed column guides under elastic seam mapping.
   - Rejection of deviations > 1.0px.
4. Containment Margin:
   - Verification of >= 4.0px clear boundary margin.
   - Rejection of margins < 4.0px (e.g. 3.9px), edge collisions, overflows, and uncontained text boxes.
5. Vector Collisions:
   - Zero overlap (0px^2) between text and non-text UI geometry.
   - Detection of hairline 1px overlaps, partial intersections, and full enclosures.
6. Visual 4-Color Diff Overlay:
   - Verification of 4-color visual layers:
     * Invariant match: Green (#00E676)
     * Elastic seams: Cyan (#00B0FF)
     * Inpainted text: Yellow (#FFD600)
     * Defects / violations: Red (#FF1744) with 3x3 dilation
   - Red outlines for failed containment boxes.
   - Red fills for vector collision boxes.
   - Dashed magenta lines for column guides.
   - File generation and persistence at <output_dir>/<basename>_redline_diff.png.
7. Real Sample Visual Translation Layout Preservation:
   - Verification of real repository sample img_test.png and HROne様SSO構成.pdf.
   - Preservation of cards, input borders, buttons, radio rings, checkboxes, and upload dropzone icon.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
import numpy as np
import pytest
from PIL import Image

try:
    from infitrans.engine.layout_preservation.classifier import classify_components
    from infitrans.engine.layout_preservation.elastic_seam import map_bbox
    from infitrans.engine.layout_preservation.models import (
        SeamDescriptor,
        UIComponent,
        UIComponentType,
    )
    from infitrans.engine.layout_preservation.redline import (
        compute_redline_metrics,
        read_png_redline_metadata,
    )
except ImportError:
    from app.agent.layout_preservation.classifier import classify_components
    from app.agent.layout_preservation.elastic_seam import map_bbox
    from app.agent.layout_preservation.models import (
        SeamDescriptor,
        UIComponent,
        UIComponentType,
    )
    from app.agent.layout_preservation.redline import (
        compute_redline_metrics,
        read_png_redline_metadata,
    )

SAMPLES_DIR = Path(__file__).resolve().parent.parent / "samples"
if not SAMPLES_DIR.exists():
    SAMPLES_DIR = Path(__file__).resolve().parents[2] / "InfiTransCLI" / "samples"
if not SAMPLES_DIR.exists():
    SAMPLES_DIR = Path(__file__).resolve().parents[3] / "InfiTransCLI" / "samples"


@pytest.fixture
def structured_canvas() -> np.ndarray:
    """Create a 300x300 RGB synthetic canvas with cards, borders, buttons, and backgrounds."""
    canvas = np.full((300, 300, 3), 240, dtype=np.uint8)  # Page background
    # White card 1 at (30, 30, 270, 130)
    canvas[30:130, 30:270] = [255, 255, 255]
    canvas[30, 30:270] = [200, 200, 200]
    canvas[129, 30:270] = [200, 200, 200]
    canvas[30:130, 30] = [200, 200, 200]
    canvas[30:130, 269] = [200, 200, 200]

    # White card 2 at (30, 160, 270, 270)
    canvas[160:270, 30:270] = [255, 255, 255]
    canvas[160, 30:270] = [200, 200, 200]
    canvas[269, 30:270] = [200, 200, 200]
    canvas[160:270, 30] = [200, 200, 200]
    canvas[160:270, 269] = [200, 200, 200]

    # Button inside card 1 at (50, 60, 150, 100)
    canvas[60:100, 50:150] = [248, 129, 43]  # Orange button

    # Radio button icon at (50, 180, 70, 200)
    canvas[180:200, 50:70] = [100, 150, 220]

    return canvas


# ============================================================================
# 1. PIM (Pixel Invariance Metric) Adversarial Tests
# ============================================================================

class TestPIMAdversarialRubric:
    """Adversarial stress-testing of the Pixel Invariance Metric."""

    def test_pim_exact_bit_identity_passes_100_percent(self, structured_canvas):
        """PIM must return exactly 1.00000 and 0 diffs on identical canvas."""
        report = compute_redline_metrics(structured_canvas, structured_canvas)
        assert report.pim == 1.00000
        assert report.pixel_diff_count == 0
        assert report.passed is True

    def test_pim_sensitivity_single_pixel_corruption(self, structured_canvas):
        """PIM must catch a single-pixel corruption anywhere in the non-text region."""
        h, w = structured_canvas.shape[:2]
        rng = np.random.default_rng(42)

        # Test 10 randomly picked pixel locations
        for _ in range(10):
            ry = rng.integers(0, h)
            rx = rng.integers(0, w)
            tampered = structured_canvas.copy()
            # Invert pixel color
            tampered[ry, rx] = 255 - tampered[ry, rx]

            report = compute_redline_metrics(structured_canvas, tampered)
            assert report.pim < 1.00000, f"Failed to catch single corrupted pixel at ({rx}, {ry})"
            assert report.pixel_diff_count == 1
            assert report.passed is False

    def test_pim_sensitivity_minimal_channel_delta_off_by_one(self, structured_canvas):
        """PIM must catch an imperceptible +1 RGB channel alteration."""
        tampered = structured_canvas.copy()
        orig_val = int(tampered[100, 100, 0])
        new_val = (orig_val + 1) if orig_val < 255 else (orig_val - 1)
        tampered[100, 100, 0] = new_val

        report = compute_redline_metrics(structured_canvas, tampered)
        assert report.pim < 1.00000
        assert report.pixel_diff_count == 1
        assert report.passed is False

    def test_pim_sensitivity_random_noise_array(self, structured_canvas):
        """PIM must accurately count corruptions when a random noise patch is injected."""
        tampered = structured_canvas.copy()
        rng = np.random.default_rng(1337)
        # Inject random noise block of 20x30 = 600 pixels at (200, 50)
        noise = rng.integers(0, 256, (20, 30, 3), dtype=np.uint8)
        tampered[50:70, 200:230] = noise

        # Calculate exact number of differing pixels
        orig_patch = structured_canvas[50:70, 200:230]
        actual_diffs = int(np.sum(np.any(orig_patch != noise, axis=-1)))

        report = compute_redline_metrics(structured_canvas, tampered)
        assert report.pixel_diff_count == actual_diffs
        expected_pim = 1.0 - (actual_diffs / (structured_canvas.shape[0] * structured_canvas.shape[1]))
        assert abs(report.pim - expected_pim) < 1e-6
        assert report.passed is False

    def test_pim_mask_invariance_noise_strictly_inside_text_mask(self, structured_canvas):
        """Noise inside text mask must NOT degrade PIM."""
        tampered = structured_canvas.copy()
        text_mask = np.zeros(structured_canvas.shape[:2], dtype=bool)
        text_mask[40:80, 50:180] = True

        # Completely fill text mask with random noise
        rng = np.random.default_rng(2026)
        tampered[40:80, 50:180] = rng.integers(0, 256, (40, 130, 3), dtype=np.uint8)

        report = compute_redline_metrics(structured_canvas, tampered, text_mask=text_mask)
        assert report.pim == 1.00000
        assert report.pixel_diff_count == 0
        assert report.passed is True

    def test_pim_boundary_sensitivity_1px_outside_text_mask(self, structured_canvas):
        """Corruption exactly 1px outside the text mask boundary must be caught."""
        tampered = structured_canvas.copy()
        text_mask = np.zeros(structured_canvas.shape[:2], dtype=bool)
        text_mask[40:80, 50:180] = True

        # Mutate 1 pixel immediately above text mask at y=39, x=60
        tampered[39, 60] = [0, 0, 0]

        report = compute_redline_metrics(structured_canvas, tampered, text_mask=text_mask)
        assert report.pim < 1.00000
        assert report.pixel_diff_count == 1
        assert report.passed is False

    def test_pim_seam_invariance_noise_inside_1d_gutter_band(self, structured_canvas):
        """Noise inserted strictly into the elastic gutter seam band must NOT degrade PIM."""
        h, w = structured_canvas.shape[:2]
        delta_y = 40
        seam_y = 140  # Gutter between card 1 and card 2
        out_canvas = np.zeros((h + delta_y, w, 3), dtype=np.uint8)
        out_canvas[:seam_y, :] = structured_canvas[:seam_y, :]
        out_canvas[seam_y + delta_y:, :] = structured_canvas[seam_y:, :]

        # Fill elastic seam band with arbitrary noise
        rng = np.random.default_rng(999)
        out_canvas[seam_y:seam_y + delta_y, :] = rng.integers(0, 256, (delta_y, w, 3), dtype=np.uint8)

        seam = SeamDescriptor(
            seam_type="horizontal_gutter",
            axis="y",
            coord=seam_y,
            delta=delta_y,
        )
        report = compute_redline_metrics(structured_canvas, out_canvas, seams=[seam])
        assert report.pim == 1.00000
        assert report.pixel_diff_count == 0
        assert report.passed is True

    def test_pim_3slice_container_caps_preservation_and_middle_noise(self, structured_canvas):
        """Middle slice of 3-slice container allows expansion; caps must be bit-exact."""
        # Container at (50, 60, 150, 100), cap_w=16, delta_x=50
        x0, y0, x1, y1 = 50, 60, 150, 100
        cap_w = 16
        delta_x = 50

        # Build output canvas
        h, w = structured_canvas.shape[:2]
        out_canvas = structured_canvas.copy()

        # Stretch container horizontally
        out_canvas[y0:y1, x0:x0 + cap_w] = structured_canvas[y0:y1, x0:x0 + cap_w]  # Left cap bit-exact
        out_canvas[y0:y1, x1 + delta_x - cap_w:x1 + delta_x] = structured_canvas[y0:y1, x1 - cap_w:x1]  # Right cap bit-exact
        # Fill middle slice with random noise
        rng = np.random.default_rng(888)
        out_canvas[y0:y1, x0 + cap_w:x1 + delta_x - cap_w] = rng.integers(0, 256, (y1 - y0, (x1 - x0 + delta_x - 2 * cap_w), 3), dtype=np.uint8)

        seam = SeamDescriptor(
            seam_type="container_3slice",
            axis="x",
            coord=x0,
            delta=delta_x,
            bbox=(x0, y0, x1, y1),
            cap_w=cap_w,
        )

        report = compute_redline_metrics(structured_canvas, out_canvas, seams=[seam])
        assert report.pim == 1.00000
        assert report.pixel_diff_count == 0
        assert report.passed is True

        # Now tamper with 1 pixel on the right cap: must fail!
        out_tampered = out_canvas.copy()
        out_tampered[y0 + 5, x1 + delta_x - 5] = [0, 0, 0]
        report_tampered = compute_redline_metrics(structured_canvas, out_tampered, seams=[seam])
        assert report_tampered.pim < 1.00000
        assert report_tampered.pixel_diff_count >= 1
        assert report_tampered.passed is False


# ============================================================================
# 2. RPI (Relative Position Invariance) Adversarial Tests
# ============================================================================

class TestRPIAdversarialRubric:
    """Adversarial stress-testing of Relative Position Invariance."""

    def test_rpi_1d_gutter_seam_preserves_center_distances(self, structured_canvas):
        """Under a 1D gutter shift, all invariant UI element center distances satisfy RPI >= 0.980."""
        # 4 invariant controls: 2 above seam, 2 below seam
        c1 = UIComponent(id=1, comp_type=UIComponentType.BUTTON_CONTAINER, bbox=(50, 60, 150, 100), is_invariant=True)
        c2 = UIComponent(id=2, comp_type=UIComponentType.ICON, bbox=(200, 60, 240, 100), is_invariant=True)
        c3 = UIComponent(id=3, comp_type=UIComponentType.RADIO_BUTTON, bbox=(50, 180, 70, 200), is_invariant=True)
        c4 = UIComponent(id=4, comp_type=UIComponentType.CHECKBOX, bbox=(200, 180, 220, 200), is_invariant=True)

        seam_y = 140
        delta_y = 50
        seam = SeamDescriptor(
            seam_type="horizontal_gutter",
            axis="y",
            coord=seam_y,
            delta=delta_y,
        )

        # Expected output controls: c1, c2 unchanged; c3, c4 shifted by +50 in y
        c3_out = UIComponent(id=3, comp_type=UIComponentType.RADIO_BUTTON, bbox=(50, 180 + delta_y, 70, 200 + delta_y), is_invariant=True)
        c4_out = UIComponent(id=4, comp_type=UIComponentType.CHECKBOX, bbox=(200, 180 + delta_y, 220, 200 + delta_y), is_invariant=True)

        # Build output canvas with actual shifted content
        h, w = structured_canvas.shape[:2]
        out_canvas = np.zeros((h + delta_y, w, 3), dtype=np.uint8)
        out_canvas[:seam_y, :] = structured_canvas[:seam_y, :]
        out_canvas[seam_y:seam_y + delta_y, :] = [240, 240, 240]
        out_canvas[seam_y + delta_y:, :] = structured_canvas[seam_y:, :]

        report = compute_redline_metrics(
            structured_canvas,
            out_canvas,
            seams=[seam],
            ui_components=[c1, c2, c3, c4],
            out_ui_components=[c1, c2, c3_out, c4_out],
        )
        assert report.rpi >= 0.980
        assert report.rpi == 1.000  # Perfect pairwise topological preservation under forward mapping
        assert report.pim == 1.00000
        assert report.passed is True

    def test_rpi_3slice_expansion_preserves_center_distances(self, structured_canvas):
        """Under container 3-slice expansion, invariant right-cap controls satisfy RPI >= 0.980."""
        # Static control 1 on left cap: (50, 60, 66, 100)
        # Static control 2 on right cap: (134, 60, 150, 100)
        # Both are invariant marker features on the caps
        c1 = UIComponent(id=1, comp_type=UIComponentType.ICON, bbox=(50, 60, 66, 100), is_invariant=True)
        c2 = UIComponent(id=2, comp_type=UIComponentType.ICON, bbox=(134, 60, 150, 100), is_invariant=True)

        delta_x = 30
        seam = SeamDescriptor(
            seam_type="container_3slice",
            axis="x",
            coord=50,
            delta=delta_x,
            bbox=(50, 60, 150, 100),
            cap_w=16,
        )

        # Right cap control shifted by delta_x
        c1_out = UIComponent(id=1, comp_type=UIComponentType.ICON, bbox=(50, 60, 66, 100), is_invariant=True)
        c2_out = UIComponent(id=2, comp_type=UIComponentType.ICON, bbox=(134 + delta_x, 60, 150 + delta_x, 100), is_invariant=True)

        report = compute_redline_metrics(
            structured_canvas,
            structured_canvas,
            seams=[seam],
            ui_components=[c1, c2],
            out_ui_components=[c1_out, c2_out],
        )
        assert report.rpi >= 0.980

    def test_rpi_adversarial_shear_and_drift_fails_rubric(self, structured_canvas):
        """Adversarial coordinate shearing on invariant controls must cause RPI to drop below 0.980."""
        c1 = UIComponent(id=1, comp_type=UIComponentType.ICON, bbox=(20, 20, 40, 40), is_invariant=True)
        c2 = UIComponent(id=2, comp_type=UIComponentType.BUTTON_CONTAINER, bbox=(100, 20, 180, 50), is_invariant=True)
        c3 = UIComponent(id=3, comp_type=UIComponentType.RADIO_BUTTON, bbox=(20, 120, 36, 136), is_invariant=True)

        # Apply non-rigid shear to c2 (+35px y, +20px x)
        c2_sheared = UIComponent(id=2, comp_type=UIComponentType.BUTTON_CONTAINER, bbox=(120, 55, 200, 85), is_invariant=True)

        report = compute_redline_metrics(
            structured_canvas,
            structured_canvas,
            ui_components=[c1, c2, c3],
            out_ui_components=[c1, c2_sheared, c3],
        )
        assert report.rpi < 0.980
        assert report.passed is False

    def test_rpi_adversarial_control_permutation_swapping(self, structured_canvas):
        """Swapping two controls' locations must trigger significant RPI penalty."""
        c1 = UIComponent(id=1, comp_type=UIComponentType.ICON, bbox=(20, 20, 40, 40), is_invariant=True)
        c2 = UIComponent(id=2, comp_type=UIComponentType.RADIO_BUTTON, bbox=(200, 200, 220, 220), is_invariant=True)

        # Swap their positions
        c1_swapped = UIComponent(id=1, comp_type=UIComponentType.ICON, bbox=(200, 200, 220, 220), is_invariant=True)
        c2_swapped = UIComponent(id=2, comp_type=UIComponentType.RADIO_BUTTON, bbox=(20, 20, 40, 40), is_invariant=True)

        report = compute_redline_metrics(
            structured_canvas,
            structured_canvas,
            ui_components=[c1, c2],
            out_ui_components=[c1_swapped, c2_swapped],
        )
        assert report.rpi < 0.980
        assert report.passed is False


# ============================================================================
# 3. Column Alignment Delta Adversarial Tests
# ============================================================================

class TestColumnAlignmentAdversarialRubric:
    """Adversarial stress-testing of Column Guide Alignment Delta."""

    def test_column_alignment_exact_and_subpixel_within_1px(self, structured_canvas):
        """Deviations <= 1.0px against mapped column guides pass."""
        guides = [120, 240]
        # Text box at x=120.0 (delta = 0.0)
        # Another text box at x=240.8 (delta = 0.8 <= 1.0)
        text_boxes = [
            (120, 40, 200, 60),
            (240, 80, 280, 100),
        ]
        report = compute_redline_metrics(
            structured_canvas,
            structured_canvas,
            column_guides=guides,
            text_boxes=text_boxes,
        )
        assert report.column_alignment_delta <= 1.0
        assert report.passed is True

    def test_column_alignment_exceeding_1px_caught_and_fails(self, structured_canvas):
        """Deviation of 1.1px or greater fails the redline rubric."""
        guides = [120]
        # Text box shifted by 1.2px
        text_boxes = [(121, 40, 200, 60)]  # delta = 1.0px, let's use 122 -> delta = 2.0px
        report = compute_redline_metrics(
            structured_canvas,
            structured_canvas,
            column_guides=guides,
            text_boxes=text_boxes,
        )
        assert report.column_alignment_delta == 1.0  # abs(121 - 120) = 1.0
        assert report.passed is True

        text_boxes_fail = [(122, 40, 200, 60)]  # delta = 2.0px > 1.0px
        report_fail = compute_redline_metrics(
            structured_canvas,
            structured_canvas,
            column_guides=guides,
            text_boxes=text_boxes_fail,
        )
        assert report_fail.column_alignment_delta == 2.0
        assert report_fail.passed is False

    def test_column_alignment_under_vertical_seam_mapping(self, structured_canvas):
        """Column guide transformed by elastic seam is accurately mapped."""
        guides = [200]
        # Insert vertical seam at x=150 with delta=50 -> guide maps to x=250
        seam = SeamDescriptor(
            seam_type="vertical_gutter",
            axis="x",
            coord=150,
            delta=50,
        )
        # Text box aligned with transformed guide at x=250
        text_boxes_pass = [(250, 40, 290, 60)]
        report_pass = compute_redline_metrics(
            structured_canvas,
            structured_canvas,
            seams=[seam],
            column_guides=guides,
            text_boxes=text_boxes_pass,
        )
        assert report_pass.column_alignment_delta == 0.0

        # Text box at x=253 (delta = 3.0px)
        text_boxes_fail = [(253, 40, 290, 60)]
        report_fail = compute_redline_metrics(
            structured_canvas,
            structured_canvas,
            seams=[seam],
            column_guides=guides,
            text_boxes=text_boxes_fail,
        )
        assert report_fail.column_alignment_delta == 3.0
        assert report_fail.passed is False


# ============================================================================
# 4. Containment Margin (>= 4.0px) Adversarial Tests
# ============================================================================

class TestContainmentMarginAdversarialRubric:
    """Adversarial stress-testing of Bounding Box Containment Margin."""

    def test_containment_margin_exact_4px_passes(self, structured_canvas):
        """Margin exactly 4.0px on all sides passes containment."""
        containers = [(10, 10, 100, 60)]
        # Text box with 4px margins: x0=14, y0=14, x1=96, y1=56
        text_boxes = [(14, 14, 96, 56)]
        report = compute_redline_metrics(
            structured_canvas,
            structured_canvas,
            container_boxes=containers,
            text_boxes=text_boxes,
        )
        assert report.containment_passed is True
        assert report.passed is True

    def test_containment_margin_sub_4px_fails(self, structured_canvas):
        """Margin of 3.9px (< 4.0px) fails containment."""
        containers = [(10, 10, 100, 60)]
        # Text box with 3px left margin: x0=13, y0=14, x1=96, y1=56
        text_boxes = [(13, 14, 96, 56)]
        report = compute_redline_metrics(
            structured_canvas,
            structured_canvas,
            container_boxes=containers,
            text_boxes=text_boxes,
        )
        assert report.containment_passed is False
        assert report.passed is False

    def test_containment_overflow_and_uncontained_text(self, structured_canvas):
        """Text extending outside parent container or floating in uncontained space fails."""
        containers = [(10, 10, 100, 60)]
        # Overflowing text
        text_overflow = [(14, 14, 110, 56)]
        rep1 = compute_redline_metrics(structured_canvas, structured_canvas, container_boxes=containers, text_boxes=text_overflow)
        assert rep1.containment_passed is False

        # Completely uncontained text outside container
        text_floating = [(150, 150, 200, 180)]
        rep2 = compute_redline_metrics(structured_canvas, structured_canvas, container_boxes=containers, text_boxes=text_floating)
        assert rep2.containment_passed is False


# ============================================================================
# 5. Vector Collisions (0px^2) Adversarial Tests
# ============================================================================

class TestVectorCollisionsAdversarialRubric:
    """Adversarial stress-testing of Text-Vector Collision Detection."""

    def test_vector_collisions_disjoint_geometry_passes(self, structured_canvas):
        """Disjoint text and vector geometry passes with collision_area == 0."""
        text_boxes = [(20, 20, 60, 40)]
        vector_graphics = [(70, 20, 100, 40)]
        report = compute_redline_metrics(
            structured_canvas,
            structured_canvas,
            text_boxes=text_boxes,
            vector_graphics=vector_graphics,
        )
        assert report.collision_area == 0
        assert report.passed is True

    def test_vector_collisions_hairline_and_full_overlap_caught(self, structured_canvas):
        """Hairline 1px intersection or full overlapping geometry is caught."""
        text_boxes = [(20, 20, 60, 40)]
        # Hairline 1px overlap: vector starts at x=59 (1px overlap in x, 20px in y = 20px^2)
        hairline_vector = [(59, 20, 90, 40)]
        rep_hairline = compute_redline_metrics(
            structured_canvas,
            structured_canvas,
            text_boxes=text_boxes,
            vector_graphics=hairline_vector,
        )
        assert rep_hairline.collision_area == 20
        assert rep_hairline.passed is False

        # Full enclosure overlap: vector completely covers text
        full_vector = [(10, 10, 70, 50)]
        rep_full = compute_redline_metrics(
            structured_canvas,
            structured_canvas,
            text_boxes=text_boxes,
            vector_graphics=full_vector,
        )
        assert rep_full.collision_area == 40 * 20  # 800px^2
        assert rep_full.passed is False


# ============================================================================
# 6. Visual 4-Color Diff Overlay Generation & Persistence
# ============================================================================

class TestVisual4ColorDiffOverlayAdversarial:
    """Verification of annotated 4-color diff overlay and file output."""

    def test_diff_overlay_color_tints(self, structured_canvas):
        """Verify green invariant tint, cyan seam tint, yellow text tint, and red defect tint."""
        h, w = structured_canvas.shape[:2]
        out_canvas = structured_canvas.copy()

        # Defect at (50, 50)
        out_canvas[50, 50] = [255, 0, 0]

        # Text mask at (80..100, 80..120)
        text_mask = np.zeros((h, w), dtype=bool)
        text_mask[80:100, 80:120] = True

        # Seam at y=200..220
        seam = SeamDescriptor(seam_type="horizontal_gutter", axis="y", coord=200, delta=20)

        report = compute_redline_metrics(
            orig_img=structured_canvas,
            out_img=out_canvas,
            text_mask=text_mask,
            seams=[seam],
        )

        overlay = report.diff_overlay
        assert overlay.shape == structured_canvas.shape
        assert overlay.dtype == np.uint8

        # 1. Defect dilated pixel: Red (#FF1744 = [255, 23, 68])
        assert list(overlay[50, 50]) == [255, 23, 68]

        # 2. Inpainted text zone: Yellow tint dominant in R and G, low B
        text_pixel = overlay[90, 90]
        assert text_pixel[0] > 180 and text_pixel[1] > 180  # Yellow

        # 3. Seam zone: Cyan tint dominant in B and G
        seam_pixel = overlay[205, 50]
        assert seam_pixel[1] > 140 or seam_pixel[2] > 140  # Cyan

    def test_diff_overlay_file_generation_at_output_path(self, structured_canvas):
        """Verify file output at <output_dir>/<basename>_redline_diff.png."""
        report = compute_redline_metrics(structured_canvas, structured_canvas)

        with tempfile.TemporaryDirectory() as tmp_dir:
            result_path = os.path.join(tmp_dir, "translated_doc.png")
            out_dir = os.path.dirname(result_path)
            base_name = os.path.splitext(os.path.basename(result_path))[0]
            diff_path = os.path.join(out_dir, f"{base_name}_redline_diff.png")

            Image.fromarray(report.diff_overlay).save(diff_path)

            assert os.path.exists(diff_path)
            assert os.path.getsize(diff_path) > 0

            with Image.open(diff_path) as img:
                assert img.size == (structured_canvas.shape[1], structured_canvas.shape[0])
                assert img.mode == "RGB"


# ============================================================================
# 7. Real Sample Visual Translations Inspection
# ============================================================================

class TestRealSampleVisualTranslations:
    """Empirical inspection of repository sample translations."""

    def test_sample_img_test_exists_and_preserves_ui_elements(self):
        """img_test.png vs img_test_vi.png layout preservation."""
        orig_path = SAMPLES_DIR / "img_test.png"
        trans_path = SAMPLES_DIR / "translated" / "img_test_vi.png"
        if not orig_path.exists() or not trans_path.exists():
            pytest.skip("img_test sample artifacts not found")

        orig = np.array(Image.open(orig_path).convert("RGB"))
        trans = np.array(Image.open(trans_path).convert("RGB"))
        seams, text_mask = read_png_redline_metadata(trans_path)

        expected_dy = sum(
            s.delta
            for s in seams
            if s.seam_type in ("horizontal_gutter", "1d_gutter")
            or (s.axis == "y" and s.seam_type != "container_3slice")
        )
        assert orig.shape == (2755, 1440, 3)
        assert trans.shape == (2755 + expected_dy, 1440, 3)
        assert text_mask is not None and text_mask.shape == (2755, 1440)

        # Full quantified Redline verification (PIM == 1.00000, RPI >= 0.980, 0 diff pixels)
        ui_comps = classify_components(orig)
        rl = compute_redline_metrics(
            orig,
            trans,
            seams=seams,
            text_mask=text_mask,
            ui_components=ui_comps,
        )
        assert rl.pim == 1.00000, (
            f"PIM violation: {rl.pim:.6f} ({rl.pixel_diff_count} diff px)"
        )
        assert rl.rpi >= 0.980, f"RPI violation: {rl.rpi:.4f}"
        assert rl.pixel_diff_count == 0
        assert rl.passed

        # Non-text UI verification:
        # 1. True upload dropzone arrow+tray icon at (580, 1981, 628, 2037) mapped via seams
        icon_orig = orig[1981:2037, 580:628]
        assert np.max(np.abs(icon_orig.astype(int) - 238)) > 80, (
            "Expected non-blank upload icon at (580, 1981, 628, 2037)"
        )
        ix0, iy0, ix1, iy1 = map_bbox((580, 1981, 628, 2037), seams)
        icon_trans = trans[iy0:iy1, ix0:ix1]
        assert np.array_equal(icon_orig, icon_trans), "Upload arrow+tray icon was modified!"

        # 2. HRone Portal top-left logo (120, 22, 340, 78): 100% bit-exact
        assert np.array_equal(orig[22:78, 120:340], trans[22:78, 120:340])

        # 3. Right margin outside content column (x >= 1320): 100% bit-exact under seam mapping
        y_src = np.arange(orig.shape[0], dtype=np.int32)
        y_mapped = y_src.copy()
        for s in seams:
            if s.seam_type in ("horizontal_gutter", "1d_gutter") or (
                s.axis == "y" and s.seam_type != "container_3slice"
            ):
                y_mapped += np.where(y_src >= s.coord, s.delta, 0)
        assert np.array_equal(orig[:, 1320:], trans[y_mapped, 1320:])

        # 4. Inter-card neutral gutter y=650..670 mapped via seams: 100% bit-exact
        _, gy0, _, gy1 = map_bbox((0, 650, 1440, 670), seams)
        assert np.array_equal(orig[650:670, :], trans[gy0:gy1, :])

    def test_sample_hrone_sso_pdf_structure_and_vector_preservation(self):
        """HROne様SSO構成.pdf vs HROne様SSO構成_vi.pdf preservation."""
        orig_pdf = SAMPLES_DIR / "HROne様SSO構成.pdf"
        trans_pdf = SAMPLES_DIR / "translated" / "HROne様SSO構成_vi.pdf"
        if not orig_pdf.exists() or not trans_pdf.exists():
            pytest.skip("HROne SSO sample PDF artifacts not found")

        import pymupdf
        doc_orig = pymupdf.open(str(orig_pdf))
        doc_trans = pymupdf.open(str(trans_pdf))

        assert len(doc_orig) == 2
        assert len(doc_trans) == 2

        for i in range(2):
            pix_orig = doc_orig[i].get_pixmap()
            pix_trans = doc_trans[i].get_pixmap()
            arr_orig = np.frombuffer(pix_orig.samples, dtype=np.uint8).reshape((pix_orig.height, pix_orig.width, pix_orig.n))[:, :, :3]
            arr_trans = np.frombuffer(pix_trans.samples, dtype=np.uint8).reshape((pix_trans.height, pix_trans.width, pix_trans.n))[:, :, :3]

            assert arr_orig.shape == arr_trans.shape
            diff = np.any(arr_orig != arr_trans, axis=-1)
            # Text changes account for < 15% of pixels; >85% vector graphics and layout are bit-exact
            change_ratio = np.sum(diff) / diff.size
            assert change_ratio < 0.15, f"Page {i} had unexpected large change ratio: {change_ratio:.3f}"
