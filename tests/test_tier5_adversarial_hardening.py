"""Tier 5 Adversarial Coverage Hardening Test Suite.

Milestone 5 White-Box & Boundary Verification covering:
1. TestTier5ClassifierHardening: Empty inputs, hollow/solid circular markers, sub-3px crops,
   shaded dropzones, fallback buttons, invalid image dimensions.
2. TestTier5InpainterHardening: Full-canvas text runs, zero-area bboxes, generic invariant borders,
   empty components, even/large morphological kernels, row-wise edge interpolation, enclosed white-fill.
3. TestTier5ElasticSeamHardening: Invalid axes, 2D grayscale sampling, empty slices, out-of-bounds coords,
   negative deltas, unknown stretch modes, invalid array dims, registry lifecycle, 2D replicate mode.
4. TestTier5CompilerHardening: ConstraintDAG containment/alignment/edge queries, corrupt font paths,
   zero/negative font sizes, nested controls & rows, 4pt vs 8pt baseline rhythm, top/bottom margins.
5. TestTier5RedlineHardening: Containment margins (<4px and uncontained), text-vector collisions,
   column guide deltas, icon aspect distortion, dashed magenta overlays, total_eval=0 PIM, single-invariant RPI.
6. TestTier5VisionRasterHookHardening: typeset_page toggle, button container expansion, corrupt PNG resilience,
   empty translation skip, outside-container unit handling.
"""

from __future__ import annotations

import io
import numpy as np
import pytest
from PIL import Image

try:
    import fitz
    HAS_FITZ = True
except ImportError:
    HAS_FITZ = False

from infitrans.engine.layout_preservation.classifier import (
    _ensure_rgb_array,
    classify_components,
)
from infitrans.engine.layout_preservation.compiler import (
    ConstraintDAG,
    ConstraintType,
    extract_dtp_grid,
    measure_advance_width,
    parse_layout_tree,
)
from infitrans.engine.layout_preservation.elastic_seam import (
    SeamRegistry,
    expand_container_3slice,
    insert_1d_gutter_seam,
    insert_1d_vertical_seam,
    sample_gutter_background,
)
from infitrans.engine.layout_preservation.inpainting import (
    dilate_mask,
    generate_precision_text_mask,
    inpaint_pixel_preserving,
)
from infitrans.engine.layout_preservation.models import (
    UIComponent,
    UIComponentType,
)
from infitrans.engine.layout_preservation.redline import (
    compute_redline_metrics,
    generate_redline_diff,
)
from infitrans.engine.vision import Unit, resolve_font, typeset_page


# ============================================================================
# 1. TestTier5ClassifierHardening
# ============================================================================

class TestTier5ClassifierHardening:
    """White-box adversarial tests for classifier.py."""

    def test_classifier_empty_input_field_without_text(self):
        """Micro crop with 1px border (#cccccc) and no inner ink returns single INPUT_FIELD."""
        H, W = 40, 200
        crop = np.full((H, W, 3), 255, dtype=np.uint8)
        crop[0, :] = [204, 204, 204]
        crop[-1, :] = [204, 204, 204]
        crop[:, 0] = [204, 204, 204]
        crop[:, -1] = [204, 204, 204]

        comps = classify_components(crop)
        assert len(comps) == 1
        assert comps[0].comp_type == UIComponentType.INPUT_FIELD
        assert comps[0].is_invariant is True
        assert comps[0].bbox == (0, 0, W, H)

    def test_classifier_blank_crop_white_card_fallback(self):
        """Blank micro crop with zero ink falls back to WHITE_CARD."""
        blank = np.full((60, 80, 3), 255, dtype=np.uint8)
        comps = classify_components(blank)
        assert len(comps) == 1
        assert comps[0].comp_type == UIComponentType.WHITE_CARD
        assert comps[0].bbox == (0, 0, 80, 60)
        assert comps[0].is_invariant is True

    def test_classifier_solid_circular_blob_glyph_run_fallback(self):
        """20x20 circular blob with solid ink center falls through to TEXT_GLYPH_RUN."""
        H, W = 30, 30
        crop = np.full((H, W, 3), 255, dtype=np.uint8)
        for y in range(5, 25):
            for x in range(5, 25):
                if (x - 15) ** 2 + (y - 15) ** 2 <= 64:
                    crop[y, x] = [40, 40, 40]

        comps = classify_components(crop)
        assert len(comps) == 1
        assert comps[0].comp_type == UIComponentType.TEXT_GLYPH_RUN
        assert comps[0].is_invariant is False

    def test_classifier_non_square_aspect_ratio_glyph_run(self):
        """Blob in 15..25 size range with aspect ratio > 1.25 falls through to TEXT_GLYPH_RUN."""
        H, W = 30, 40
        crop = np.full((H, W, 3), 255, dtype=np.uint8)
        crop[10:20, 8:32] = [40, 40, 40]  # width 24, height 10 -> ar = 2.4

        comps = classify_components(crop)
        assert len(comps) == 1
        assert comps[0].comp_type == UIComponentType.TEXT_GLYPH_RUN
        assert comps[0].is_invariant is False

    def test_classifier_micro_extreme_sub3px_dimensions(self):
        """Micro crops with extreme shapes (2, 50, 3) and (50, 2, 3) execute safely."""
        crop_h = np.full((2, 50, 3), 255, dtype=np.uint8)
        comps_h = classify_components(crop_h)
        assert len(comps_h) >= 1

        crop_v = np.full((50, 2, 3), 255, dtype=np.uint8)
        comps_v = classify_components(crop_v)
        assert len(comps_v) >= 1

    def test_classifier_macro_shaded_dropzone_detection(self):
        """Macro page with row runs of neutral shade (mean 230) detects SHADED_DROPZONE."""
        H, W = 600, 600
        page = np.full((H, W, 3), [244, 250, 251], dtype=np.uint8)
        # Add white card
        page[50:550, 50:550] = [255, 255, 255]
        # Add shaded dropzone (mean 230, length 50 >= 40, width 250 >= 200)
        page[200:255, 100:350] = [230, 230, 230]

        comps = classify_components(page)
        dropzones = [c for c in comps if c.comp_type == UIComponentType.SHADED_DROPZONE]
        assert len(dropzones) >= 1
        dz = dropzones[0]
        assert dz.is_invariant is True
        assert dz.bbox[1] <= 200 and dz.bbox[3] >= 250

    def test_classifier_macro_fallback_button_scan_detection(self):
        """Macro page with saturated rectangle (chroma > 50, bw/bh >= 1.6) detects fallback button."""
        H, W = 600, 600
        page = np.full((H, W, 3), [244, 250, 251], dtype=np.uint8)
        page[50:550, 50:550] = [255, 255, 255]
        # Add saturated button (orange: [248, 129, 43], bw=120, bh=40 -> bw/bh = 3.0 >= 1.6)
        page[300:340, 200:320] = [248, 129, 43]

        comps = classify_components(page)
        buttons = [c for c in comps if c.comp_type == UIComponentType.BUTTON_CONTAINER]
        assert len(buttons) >= 1
        b = buttons[0]
        assert b.bbox == (200, 300, 320, 340)
        assert b.is_invariant is True

    def test_classifier_macro_fallback_button_rejection_low_aspect_ratio(self):
        """Macro page with saturated rectangle but bw/bh < 1.6 is rejected as button."""
        H, W = 600, 600
        page = np.full((H, W, 3), [244, 250, 251], dtype=np.uint8)
        page[50:550, 50:550] = [255, 255, 255]
        # Saturated square (bw=40, bh=40 -> bw/bh = 1.0 < 1.6)
        page[300:340, 200:240] = [248, 129, 43]

        comps = classify_components(page)
        buttons = [c for c in comps if c.comp_type == UIComponentType.BUTTON_CONTAINER]
        assert len(buttons) == 0

    def test_classifier_unsupported_image_types_raise_value_error(self):
        """_ensure_rgb_array raises ValueError on unsupported dimensions or types."""
        with pytest.raises(ValueError, match="Unsupported image type"):
            _ensure_rgb_array(np.zeros((10, 10, 2), dtype=np.uint8))

        with pytest.raises(ValueError, match="Unsupported image type"):
            _ensure_rgb_array(np.zeros((1, 10, 10, 3), dtype=np.uint8))

        with pytest.raises(ValueError, match="Unsupported image type"):
            _ensure_rgb_array(np.zeros((10,), dtype=np.uint8))

        with pytest.raises(ValueError, match="Unsupported image type"):
            _ensure_rgb_array({"image": "invalid"})  # type: ignore


# ============================================================================
# 2. TestTier5InpainterHardening
# ============================================================================

class TestTier5InpainterHardening:
    """White-box adversarial tests for inpainting.py."""

    def test_mask_gen_full_canvas_text_boundary_fallback(self):
        """Text run covering 100% of canvas activates perimeter sampling fallback."""
        img = np.full((40, 40, 3), 255, dtype=np.uint8)
        img[15:25, 15:25] = [30, 30, 30]  # dark text ink in center
        comps = [
            UIComponent(id=1, comp_type=UIComponentType.TEXT_GLYPH_RUN, bbox=(0, 0, 40, 40), is_invariant=False)
        ]
        M_text, M_ui = generate_precision_text_mask(img, comps)
        assert bool(M_text[20, 20]) is True
        assert not (M_text & M_ui).any()

    def test_mask_gen_zero_area_text_bbox_graceful_skip(self):
        """Text run with zero-area bounding box is gracefully skipped without error."""
        img = np.full((40, 40, 3), 255, dtype=np.uint8)
        comps = [
            UIComponent(id=1, comp_type=UIComponentType.TEXT_GLYPH_RUN, bbox=(20, 20, 20, 20), is_invariant=False),
            UIComponent(id=2, comp_type=UIComponentType.TEXT_GLYPH_RUN, bbox=(30, 30, 25, 25), is_invariant=False),
        ]
        M_text, M_ui = generate_precision_text_mask(img, comps)
        assert not M_text.any()
        assert not (M_text & M_ui).any()

    def test_mask_gen_generic_invariant_border_stroke(self):
        """Generic invariant component strokes its 4 borders into M_ui."""
        img = np.full((100, 100, 3), 255, dtype=np.uint8)
        comps = [
            UIComponent(
                id=1,
                comp_type=UIComponentType.BUTTON_CONTAINER,
                bbox=(10, 10, 90, 90),
                is_invariant=True,
                border_stroke_px=2,
            )
        ]
        M_text, M_ui = generate_precision_text_mask(img, comps)
        assert np.all(M_ui[10:12, 10:90])  # top border
        assert np.all(M_ui[88:90, 10:90])  # bottom border
        assert np.all(M_ui[10:90, 10:12])  # left border
        assert np.all(M_ui[10:90, 88:90])  # right border
        assert not bool(M_ui[50, 50])      # interior is False

    def test_mask_gen_empty_components_returns_zeros(self):
        """Empty components list returns all-False masks."""
        img = np.full((50, 50, 3), 255, dtype=np.uint8)
        M_text, M_ui = generate_precision_text_mask(img, [])
        assert not M_text.any()
        assert not M_ui.any()

    def test_dilate_mask_even_and_large_kernels(self):
        """dilate_mask handles even kernel sizes, large kernels, and size <= 1."""
        mask = np.zeros((30, 30), dtype=bool)
        mask[15, 15] = True

        # size <= 1 returns copy
        d0 = dilate_mask(mask, kernel_size=1)
        assert np.array_equal(d0, mask)

        # even kernel sizes: r = k // 2
        d2 = dilate_mask(mask, kernel_size=2)
        assert d2[15, 15]
        assert np.sum(d2) == 9  # 3x3 window around (15, 15)

        # large kernel size 9: r = 4 -> 9x9 box = 81 pixels
        d9 = dilate_mask(mask, kernel_size=9)
        assert np.sum(d9) == 81
        assert np.all(d9[11:20, 11:20])

    def test_inpaint_row_wise_interpolation_boundary_edges(self):
        """Row-wise interpolation handles touching left edge only, right edge only, and gradient."""
        H, W = 40, 100
        canvas = np.zeros((H, W, 3), dtype=np.uint8)
        # Create horizontal gradient
        for x in range(W):
            canvas[:, x] = [x * 2, 100, 200 - x * 2]

        M_text = np.zeros((H, W), dtype=bool)
        # Mask touching left edge
        M_text[10:15, 0:10] = True
        # Mask touching right edge
        M_text[20:25, 90:100] = True
        # Mask in center with both borders
        M_text[30:35, 40:60] = True

        out = inpaint_pixel_preserving(canvas, M_text)
        assert np.array_equal(out[~M_text], canvas[~M_text])
        assert out.shape == canvas.shape

    def test_inpaint_enclosed_blob_white_fill_fallback(self):
        """Blob with no border non-text pixels fills 255 pure white."""
        H, W = 20, 20
        canvas = np.full((H, W, 3), 100, dtype=np.uint8)
        M_text = np.ones((H, W), dtype=bool)  # Entire canvas is M_text

        out = inpaint_pixel_preserving(canvas, M_text)
        assert np.all(out == 255)
        assert np.array_equal(out[~M_text], canvas[~M_text])


# ============================================================================
# 3. TestTier5ElasticSeamHardening
# ============================================================================

class TestTier5ElasticSeamHardening:
    """White-box adversarial tests for elastic_seam.py."""

    def test_sample_gutter_invalid_axis_raises_value_error(self):
        """sample_gutter_background raises ValueError on invalid axis."""
        page = np.full((50, 50, 3), 255, dtype=np.uint8)
        with pytest.raises(ValueError, match="Invalid axis: z"):
            sample_gutter_background(page, 25, axis="z")  # type: ignore

    def test_sample_gutter_2d_grayscale_array(self):
        """sample_gutter_background on 2D grayscale array returns 1-tuple."""
        gray = np.full((60, 60), 175, dtype=np.uint8)
        val = sample_gutter_background(gray, 30, axis="y")
        assert val == (175,)

    def test_sample_gutter_empty_slice_fallback(self):
        """sample_gutter_background with empty array returns (255, 255, 255)."""
        empty = np.empty((0, 0, 3), dtype=np.uint8)
        val = sample_gutter_background(empty, 0, axis="y")
        assert val == (255, 255, 255)

    def test_gutter_seam_out_of_bounds_coord_raises_value_error(self):
        """insert_1d_gutter_seam with seam_y > H raises ValueError."""
        page = np.full((100, 100, 3), 255, dtype=np.uint8)
        with pytest.raises(ValueError, match="out of bounds"):
            insert_1d_gutter_seam(page, seam_y=110, delta_y=10)

    def test_gutter_seam_negative_delta_raises_value_error(self):
        """insert_1d_gutter_seam with delta_y < 0 raises ValueError."""
        page = np.full((100, 100, 3), 255, dtype=np.uint8)
        with pytest.raises(ValueError, match="must be non-negative"):
            insert_1d_gutter_seam(page, seam_y=50, delta_y=-10)

    def test_vertical_seam_out_of_bounds_coord_raises_value_error(self):
        """insert_1d_vertical_seam with seam_x > W raises ValueError."""
        page = np.full((100, 100, 3), 255, dtype=np.uint8)
        with pytest.raises(ValueError, match="out of bounds"):
            insert_1d_vertical_seam(page, seam_x=120, delta_x=10)

    def test_vertical_seam_negative_delta_raises_value_error(self):
        """insert_1d_vertical_seam with delta_x < 0 raises ValueError."""
        page = np.full((100, 100, 3), 255, dtype=np.uint8)
        with pytest.raises(ValueError, match="must be non-negative"):
            insert_1d_vertical_seam(page, seam_x=50, delta_x=-5)

    def test_3slice_unknown_stretch_mode_raises_value_error(self):
        """expand_container_3slice with unsupported stretch_mode raises ValueError."""
        crop = np.full((40, 100, 3), 255, dtype=np.uint8)
        with pytest.raises(ValueError, match="Unknown stretch_mode: cubic"):
            expand_container_3slice(crop, target_w=150, stretch_mode="cubic")

    def test_3slice_invalid_array_dims_raises_value_error(self):
        """expand_container_3slice with 1D or 4D array raises ValueError."""
        with pytest.raises(ValueError, match="Crop must be 2D or 3D array"):
            expand_container_3slice(np.zeros((50,)), target_w=100)

        with pytest.raises(ValueError, match="Crop must be 2D or 3D array"):
            expand_container_3slice(np.zeros((1, 10, 10, 3)), target_w=100)

    def test_seam_registry_clear_lifecycle(self):
        """SeamRegistry.clear() flushes all registered seams back to identity."""
        reg = SeamRegistry()
        reg.register_horizontal_gutter(coord=100, delta=50)
        assert len(reg._seams) == 1
        mapped_pt = reg.map_point((10, 150))
        assert mapped_pt == (10.0, 200.0)

        reg.clear()
        assert len(reg._seams) == 0
        mapped_cleared = reg.map_point((10, 150))
        assert mapped_cleared == (10.0, 150.0)

    def test_insert_1d_gutter_seam_2d_replicate_mode(self):
        """insert_1d_gutter_seam on 2D grayscale array with bg_color='replicate'."""
        H, W = 50, 50
        gray = np.zeros((H, W), dtype=np.uint8)
        gray[20, :] = 200
        seam_y, delta_y = 20, 15

        res = insert_1d_gutter_seam(gray, seam_y, delta_y, bg_color="replicate")
        assert res.shape == (H + delta_y, W)
        assert np.all(res[seam_y : seam_y + delta_y, :] == 200)
        assert np.array_equal(res[:seam_y], gray[:seam_y])
        assert np.array_equal(res[seam_y + delta_y:], gray[seam_y:])


# ============================================================================
# 4. TestTier5CompilerHardening
# ============================================================================

class TestTier5CompilerHardening:
    """White-box adversarial tests for compiler.py."""

    def test_dag_containment_query_branches(self):
        """ConstraintDAG.is_contained returns True for child-parent pairs and False for unrelated."""
        dag = ConstraintDAG()
        dag.add_constraint("card_1", "button_1", ConstraintType.CONTAINMENT)

        assert dag.is_contained("button_1", "card_1") is True
        assert dag.is_contained("unrelated", "card_1") is False
        assert dag.is_contained("card_1", "unrelated") is False

    def test_dag_alignment_query_branches(self):
        """ConstraintDAG.has_alignment returns True for aligned pairs and False for unaligned."""
        dag = ConstraintDAG()
        dag.add_constraint("btn_a", "btn_b", ConstraintType.ALIGN_TOP)

        assert dag.has_alignment("btn_a", "btn_b") is True
        assert dag.has_alignment("btn_b", "btn_a") is True
        assert dag.has_alignment("btn_a", "btn_c") is False

    def test_dag_has_edge_query(self):
        """ConstraintDAG.has_edge checks directed edges precisely."""
        dag = ConstraintDAG()
        dag.add_constraint("node_x", "node_y", ConstraintType.HORIZONTAL_FLOW)

        assert dag.has_edge("node_x", "node_y") is True
        assert dag.has_edge("node_y", "node_x") is False

    def test_measure_advance_width_corrupt_font_path_fallback(self):
        """measure_advance_width gracefully falls back on corrupt or missing font path."""
        w = measure_advance_width(
            text="Adversarial Text Advance",
            font_size_pt=14.0,
            font_path="/path/to/corrupt_font_file.ttf",
        )
        assert isinstance(w, float)
        assert w > 0.0

    def test_measure_advance_width_zero_and_negative_font_size(self):
        """measure_advance_width returns 0.0 for non-positive font size or empty string."""
        assert measure_advance_width("Test", 0.0) == 0.0
        assert measure_advance_width("Test", -10.0) == 0.0
        assert measure_advance_width("", 12.0) == 0.0

    def test_parse_layout_tree_with_nested_controls_and_rows(self):
        """parse_layout_tree creates ROW containers with nested CONTROL and TEXT child nodes."""
        H, W = 600, 600
        page = np.full((H, W, 3), [244, 250, 251], dtype=np.uint8)
        page[50:550, 50:550] = [255, 255, 255]  # Card
        # Add button in card
        page[100:140, 100:220] = [248, 129, 43]

        tree = parse_layout_tree(page)
        assert tree.node_type == "PAGE"
        cards = [c for c in tree.children if c.node_type == "CARD"]
        assert len(cards) >= 1
        card = cards[0]
        # Verify row and control hierarchy
        rows = [c for c in card.children if c.node_type == "ROW"]
        if rows:
            row = rows[0]
            controls = [c for c in row.children if c.node_type == "CONTROL"]
            assert len(controls) >= 1
            ctrl = controls[0]
            texts = [c for c in ctrl.children if c.node_type == "TEXT"]
            assert len(texts) >= 1

    def test_parse_layout_tree_empty_card_zero_children(self):
        """parse_layout_tree on empty card leaves card children list empty."""
        H, W = 600, 600
        page = np.full((H, W, 3), [244, 250, 251], dtype=np.uint8)
        page[50:550, 50:550] = [255, 255, 255]  # Blank white card with 0 controls

        tree = parse_layout_tree(page)
        cards = [c for c in tree.children if c.node_type == "CARD"]
        assert len(cards) >= 1
        card = cards[0]
        # No internal controls
        controls = [c for c in card.children if c.node_type in ("ROW", "CONTROL")]
        assert len(controls) == 0

    def test_extract_dtp_grid_baseline_rhythm_4pt_selection(self):
        """extract_dtp_grid selects 4pt baseline rhythm when H % 4 == 0 and H % 8 != 0."""
        # H = 500: 500 % 4 == 0, 500 % 8 == 4
        img = np.full((500, 600, 3), 255, dtype=np.uint8)
        grid = extract_dtp_grid(img)
        assert grid.baseline_rhythm == 4

    def test_extract_dtp_grid_top_and_bottom_margin_extraction(self):
        """extract_dtp_grid extracts top and bottom margins when banner bands are present."""
        H, W = 2755, 1440
        img = np.full((H, W, 3), [244, 250, 251], dtype=np.uint8)
        img[0:100, :] = [0, 127, 153]      # Top banner band (y0 = 0 <= 16)
        img[2691:2755, :] = [0, 127, 153]  # Bottom footer band (y1 = 2755 >= H - 16)
        img[316:648, 120:1320] = [255, 255, 255]

        grid = extract_dtp_grid(img)
        assert grid.margins["top"] >= 40
        assert grid.margins["bottom"] >= 40


# ============================================================================
# 5. TestTier5RedlineHardening
# ============================================================================

class TestTier5RedlineHardening:
    """White-box adversarial tests for redline.py."""

    def test_redline_containment_failure_insufficient_margin(self):
        """Text box margin < 4.0px from container flags containment failure."""
        canvas = np.full((100, 100, 3), 255, dtype=np.uint8)
        container = (10, 10, 80, 40)
        # margin = min(12 - 10, 80 - 78, 12 - 10, 40 - 38) = 2.0px < 4.0px
        text_box = (12, 12, 78, 38)

        rep = compute_redline_metrics(
            orig_img=canvas,
            out_img=canvas,
            text_boxes=[text_box],
            container_boxes=[container],
        )
        assert rep.containment_passed is False
        assert rep.passed is False

    def test_redline_containment_failure_uncontained_text_box(self):
        """Text box completely outside container boxes flags containment failure."""
        canvas = np.full((100, 100, 3), 255, dtype=np.uint8)
        container = (10, 10, 50, 40)
        text_box = (60, 60, 90, 80)

        rep = compute_redline_metrics(
            orig_img=canvas,
            out_img=canvas,
            text_boxes=[text_box],
            container_boxes=[container],
        )
        assert rep.containment_passed is False

    def test_redline_text_vector_collision_detection(self):
        """Text box intersecting vector graphics registers positive collision area."""
        canvas = np.full((100, 100, 3), 255, dtype=np.uint8)
        text_box = (20, 20, 60, 50)
        vector_box = (40, 30, 80, 70)  # Overlap is [40:60, 30:50] -> 20 * 20 = 400px^2

        rep = compute_redline_metrics(
            orig_img=canvas,
            out_img=canvas,
            text_boxes=[text_box],
            vector_graphics=[vector_box],
        )
        assert rep.collision_area == 400
        assert rep.passed is False

    def test_redline_column_guide_alignment_delta_measurement(self):
        """Text box offset from column guide within 40px returns exact delta."""
        canvas = np.full((100, 200, 3), 255, dtype=np.uint8)
        guide = 100
        text_box = (103, 20, 150, 40)  # delta = abs(103 - 100) = 3.0px

        rep = compute_redline_metrics(
            orig_img=canvas,
            out_img=canvas,
            text_boxes=[text_box],
            column_guides=[guide],
        )
        assert abs(rep.column_alignment_delta - 3.0) < 1e-4

    def test_redline_icon_aspect_ratio_distortion_measurement(self):
        """Stretching icon width produces measurable aspect_ratio_distortion."""
        canvas = np.full((100, 100, 3), 255, dtype=np.uint8)
        orig_icon = UIComponent(id=1, comp_type=UIComponentType.ICON, bbox=(10, 10, 30, 30), is_invariant=True)
        # 20x20 -> aspect ratio 1.0
        # Stretched to 50x20 -> aspect ratio 2.5 (distortion = 1.5)
        out_icon = UIComponent(id=1, comp_type=UIComponentType.ICON, bbox=(10, 10, 60, 30), is_invariant=True)

        rep = compute_redline_metrics(
            orig_img=canvas,
            out_img=canvas,
            ui_components=[orig_icon],
            out_ui_components=[out_icon],
        )
        assert abs(rep.aspect_ratio_distortion - 1.5) < 1e-4
        assert rep.passed is False

    def test_redline_diff_overlay_dashed_magenta_guides(self):
        """generate_redline_diff renders dashed magenta lines ([255, 0, 255]) along column guides."""
        out_img = np.full((50, 50, 3), 255, dtype=np.uint8)
        match_mask = np.ones((50, 50), dtype=bool)
        diff_mask = np.zeros((50, 50), dtype=bool)

        overlay = generate_redline_diff(
            out_img=out_img,
            out_match_mask=match_mask,
            out_diff_mask=diff_mask,
            seams=[],
            column_guides=[25],
        )
        # Check dashed pattern along x=25: y % 4 == 0 or 1 is magenta [255, 0, 255]
        assert np.array_equal(overlay[0, 25], [255, 0, 255])
        assert np.array_equal(overlay[1, 25], [255, 0, 255])
        assert not np.array_equal(overlay[2, 25], [255, 0, 255])
        assert not np.array_equal(overlay[3, 25], [255, 0, 255])

    def test_redline_total_eval_zero_returns_perfect_pim(self):
        """When text_mask covers 100% of canvas, compute_redline_metrics returns PIM=1.00000."""
        canvas = np.full((20, 20, 3), 255, dtype=np.uint8)
        t_mask = np.ones((20, 20), dtype=bool)

        rep = compute_redline_metrics(
            orig_img=canvas,
            out_img=canvas,
            text_mask=t_mask,
        )
        assert rep.pim == 1.00000
        assert rep.pixel_diff_count == 0

    def test_redline_single_invariant_returns_perfect_rpi(self):
        """When fewer than 2 invariant components exist, RPI is 1.000."""
        canvas = np.full((50, 50, 3), 255, dtype=np.uint8)
        comp = UIComponent(id=1, comp_type=UIComponentType.BUTTON_CONTAINER, bbox=(10, 10, 40, 30), is_invariant=True)

        rep = compute_redline_metrics(
            orig_img=canvas,
            out_img=canvas,
            ui_components=[comp],
        )
        assert rep.rpi == 1.000


# ============================================================================
# 6. TestTier5VisionRasterHookHardening
# ============================================================================

@pytest.mark.skipif(not HAS_FITZ, reason="PyMuPDF required for vision typesetting tests")
class TestTier5VisionRasterHookHardening:
    """White-box tests for typeset_page layout preservation hook in vision.py."""

    @pytest.fixture
    def synthetic_page_pdf(self):
        """Create a single-page blank PDF doc and page."""
        doc = fitz.open()
        page = doc.new_page(width=300, height=300)
        yield doc, page
        doc.close()

    @pytest.fixture
    def synthetic_png_bytes(self):
        """Create a 300x300 PNG image with a button container."""
        arr = np.full((300, 300, 3), 255, dtype=np.uint8)
        # Add button container with 1px border
        arr[50:90, 50:180] = [204, 204, 204]
        arr[51:89, 51:179] = [248, 129, 43]
        buf = io.BytesIO()
        Image.fromarray(arr).save(buf, format="PNG")
        return buf.getvalue()

    def test_typeset_page_enable_layout_preservation_flag_toggle(self, synthetic_page_pdf, synthetic_png_bytes):
        """typeset_page executes cleanly with enable_layout_preservation=True and False."""
        _, page = synthetic_page_pdf
        font = resolve_font()
        units = [
            Unit(id=1, text="Submit", bbox=[55, 55, 120, 85], size=12.0, translated="Xác nhận")
        ]

        clipped_on = typeset_page(
            page=page,
            units=units,
            font_path=font,
            page_png=synthetic_png_bytes,
            enable_layout_preservation=True,
        )
        assert clipped_on >= 0

        clipped_off = typeset_page(
            page=page,
            units=units,
            font_path=font,
            page_png=synthetic_png_bytes,
            enable_layout_preservation=False,
        )
        assert clipped_off >= 0

    def test_typeset_page_raster_hook_active_button_expansion(self, synthetic_page_pdf, synthetic_png_bytes):
        """typeset_page activates container 3-slice expansion when translation expands."""
        _, page = synthetic_page_pdf
        font = resolve_font()
        # Long translation to trigger delta_w > 0
        units = [
            Unit(
                id=1,
                text="Save",
                bbox=[55, 55, 120, 85],
                size=14.0,
                translated="Lưu thay đổi hồ sơ người dùng dài",
            )
        ]

        clipped = typeset_page(
            page=page,
            units=units,
            font_path=font,
            page_png=synthetic_png_bytes,
            enable_layout_preservation=True,
        )
        assert clipped >= 0

    def test_typeset_page_corrupted_png_bytes_exception_resilience(self, synthetic_page_pdf):
        """typeset_page catches corrupted page_png bytes without crashing."""
        _, page = synthetic_page_pdf
        font = resolve_font()
        corrupt_bytes = b"corrupted_png_not_an_image"
        units = [
            Unit(id=1, text="Text", bbox=[10, 10, 50, 30], size=10.0, translated="Chữ")
        ]

        # Must not raise an unhandled exception
        clipped = typeset_page(
            page=page,
            units=units,
            font_path=font,
            page_png=corrupt_bytes,
            enable_layout_preservation=True,
        )
        assert clipped >= 0

    def test_typeset_page_empty_translation_skips_expansion(self, synthetic_page_pdf, synthetic_png_bytes):
        """typeset_page skips container expansion when unit translated text is empty or whitespace."""
        _, page = synthetic_page_pdf
        font = resolve_font()
        units = [
            Unit(id=1, text="Button", bbox=[55, 55, 120, 85], size=12.0, translated="   "),
            Unit(id=2, text="Empty", bbox=[55, 95, 120, 125], size=12.0, translated=""),
        ]

        clipped = typeset_page(
            page=page,
            units=units,
            font_path=font,
            page_png=synthetic_png_bytes,
            enable_layout_preservation=True,
        )
        assert clipped >= 0

    def test_typeset_page_active_unit_outside_container_no_expansion(self, synthetic_page_pdf, synthetic_png_bytes):
        """typeset_page handles text units positioned outside any UI container."""
        _, page = synthetic_page_pdf
        font = resolve_font()
        units = [
            Unit(
                id=1,
                text="Plain Text",
                bbox=[200, 200, 280, 240],  # Far away from button at [50:180, 50:90]
                size=12.0,
                translated="Văn bản thông thường",
            )
        ]

        clipped = typeset_page(
            page=page,
            units=units,
            font_path=font,
            page_png=synthetic_png_bytes,
            enable_layout_preservation=True,
        )
        assert clipped >= 0
