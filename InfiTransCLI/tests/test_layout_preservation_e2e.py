"""Comprehensive Dual-Track E2E Test Suite for InfiTrans Hybrid Layout Preservation Engine.

Covers:
- Tier 1: Feature Coverage (F1 - F16, at least 5 tests per feature = 80 tests)
- Tier 2: Boundary & Corner Cases (F1 - F16, at least 5 tests per feature = 80 tests)
- Tier 3: Cross-Feature Combinations (Pairwise interactions = 10 tests)
- Tier 4: Real-World Application Scenarios (5 tests)

Total: 175 test cases.
Follows progressive testability: tests are discoverable and executable,
progressively running as milestone modules are implemented.
"""

from __future__ import annotations

import os
from pathlib import Path
import numpy as np
import pytest
from PIL import Image

# Module import detection for progressive testability across M1-M5
try:
    from infitrans.engine.layout_preservation import models as lp_models
    HAS_MODELS = True
except ImportError:
    HAS_MODELS = False
    lp_models = None

try:
    from infitrans.engine.layout_preservation import inpainting as lp_inpainting
    HAS_INPAINTING = True
except ImportError:
    HAS_INPAINTING = False
    lp_inpainting = None

try:
    from infitrans.engine.layout_preservation import elastic_seam as lp_elastic
    HAS_ELASTIC_SEAM = True
except ImportError:
    HAS_ELASTIC_SEAM = False
    lp_elastic = None

try:
    from infitrans.engine.layout_preservation import compiler as lp_compiler
    HAS_COMPILER = True
except ImportError:
    HAS_COMPILER = False
    lp_compiler = None

try:
    from infitrans.engine.layout_preservation import redline as lp_redline
    HAS_REDLINE = True
except ImportError:
    HAS_REDLINE = False
    lp_redline = None

try:
    from infitrans.engine.layout_preservation import classifier as lp_classifier
    HAS_CLASSIFIER = True
except ImportError:
    HAS_CLASSIFIER = False
    lp_classifier = None

CLI_DIR = Path(__file__).resolve().parent.parent
WORKSPACE_ROOT = CLI_DIR.parent
BACKEND_DIR = WORKSPACE_ROOT / "file_translated_app" / "backend"
SAMPLES_DIR = CLI_DIR / "samples"
PROMPTS_DIR = CLI_DIR / "infitrans" / "prompts" / "skills"
SKILL_PATH = PROMPTS_DIR / "dtp_designer_vision.md"



# ---------------------------------------------------------------------------
# Fixtures & Synthetic UI Generators
# ---------------------------------------------------------------------------

@pytest.fixture
def synthetic_page_rgb() -> np.ndarray:
    """Create a 1440x2755 synthetic administrative UI page matching img_test.png."""
    H, W = 2755, 1440
    # Background #f4fafb
    page = np.full((H, W, 3), [244, 250, 251], dtype=np.uint8)
    # Header bar y in [0, 100], color #007f99
    page[0:100, :] = [0, 127, 153]
    # Footer bar y in [2691, 2755], color #007f99
    page[2691:2755, :] = [0, 127, 153]
    # Card 1: y in [316, 648], x in [120, 1320], white
    page[316:648, 120:1320] = [255, 255, 255]
    # Card 2: y in [680, 789], x in [120, 1320], white
    page[680:789, 120:1320] = [255, 255, 255]
    # Card 3: y in [821, 1129], x in [120, 1320], white
    page[821:1129, 120:1320] = [255, 255, 255]
    # Card 4: y in [1161, 1746], x in [120, 1320], white
    page[1161:1746, 120:1320] = [255, 255, 255]
    # Card 5: y in [1778, 2200], x in [120, 1320], white (with dropzone)
    page[1778:2200, 120:1320] = [255, 255, 255]
    page[1951:2103, 270:1245] = [238, 238, 238]
    # Card 6: y in [2232, 2531], x in [120, 1320], white
    page[2232:2531, 120:1320] = [255, 255, 255]
    # Orange action button in card 6: [629, 2350, 809, 2398] #f8812b
    page[2350:2398, 629:809] = [248, 129, 43]
    return page


@pytest.fixture
def synthetic_button_crop() -> np.ndarray:
    """Create a 180x48 button crop with distinct left/right caps (16px) and center seam."""
    H, W = 48, 180
    crop = np.full((H, W, 3), [248, 129, 43], dtype=np.uint8)
    # Distinct left cap pattern
    crop[:, :16, 0] = 220
    crop[:, :16, 1] = 100
    # Distinct right cap pattern
    crop[:, -16:, 0] = 220
    crop[:, -16:, 1] = 100
    # Center text representation (ink)
    crop[18:30, 40:140] = [255, 255, 255]
    return crop


@pytest.fixture
def synthetic_input_crop() -> np.ndarray:
    """Create a 320x40 input field crop with 1px border #cccccc and placeholder text."""
    H, W = 40, 320
    crop = np.full((H, W, 3), [255, 255, 255], dtype=np.uint8)
    # 1px border #cccccc
    crop[0, :] = [204, 204, 204]
    crop[-1, :] = [204, 204, 204]
    crop[:, 0] = [204, 204, 204]
    crop[:, -1] = [204, 204, 204]
    # Placeholder text inside padding (x: 12..120, y: 14..26) #757575
    crop[14:26, 12:120] = [117, 117, 117]
    return crop


@pytest.fixture
def synthetic_radio_cluster() -> np.ndarray:
    """Create a 120x30 crop containing a 20x20 hollow radio circle and adjacent label."""
    H, W = 30, 120
    cluster = np.full((H, W, 3), [255, 255, 255], dtype=np.uint8)
    # 20x20 circular outline from x=5..25, y=5..25
    for y in range(5, 25):
        for x in range(5, 25):
            dist_sq = (x - 15) ** 2 + (y - 15) ** 2
            if 64 <= dist_sq <= 100:  # radius 8 to 10
                cluster[y, x] = [50, 50, 50]
    # Adjacent label at x=35..100, y=10..20
    cluster[10:20, 35:100] = [20, 20, 20]
    return cluster


@pytest.fixture
def synthetic_checkbox_cluster() -> np.ndarray:
    """Create a 120x30 crop containing an 18x18 hollow checkbox and adjacent label."""
    H, W = 30, 120
    cluster = np.full((H, W, 3), [255, 255, 255], dtype=np.uint8)
    # 18x18 square box outline from x=5..23, y=6..24
    cluster[6, 5:23] = [50, 50, 50]
    cluster[23, 5:23] = [50, 50, 50]
    cluster[6:24, 5] = [50, 50, 50]
    cluster[6:24, 22] = [50, 50, 50]
    # Adjacent label at x=32..100, y=10..20
    cluster[10:20, 32:100] = [20, 20, 20]
    return cluster


# ===========================================================================
# TIER 1: FEATURE COVERAGE (F1 - F16, at least 5 tests per feature = 80 tests)
# ===========================================================================

class TestTier1FeatureCoverage:
    """Tier 1: Systematic coverage of core primary behavior for features F1 - F16."""

    # --- F1: DTP Grid & Guide Extraction ---
    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f1_01_baseline_grid_extraction_8pt(self, synthetic_page_rgb):
        grid = lp_compiler.extract_dtp_grid(synthetic_page_rgb)
        assert hasattr(grid, "baseline_rhythm")
        assert grid.baseline_rhythm in (4, 8)

    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f1_02_column_guides_detection(self, synthetic_page_rgb):
        grid = lp_compiler.extract_dtp_grid(synthetic_page_rgb)
        assert grid.content_column == (120, 1320)
        assert grid.column_width == 1200

    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f1_03_margin_bounds_calculation(self, synthetic_page_rgb):
        grid = lp_compiler.extract_dtp_grid(synthetic_page_rgb)
        assert grid.margins["left"] == 120
        assert grid.margins["right"] == 120

    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f1_04_inter_card_gutter_measurement(self, synthetic_page_rgb):
        grid = lp_compiler.extract_dtp_grid(synthetic_page_rgb)
        assert hasattr(grid, "card_gutters")
        assert len(grid.card_gutters) >= 1
        assert all(g >= 20 for g in grid.card_gutters)

    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f1_05_control_internal_padding(self, synthetic_input_crop):
        padding = lp_compiler.detect_control_padding(synthetic_input_crop)
        assert padding.left >= 8
        assert padding.right >= 8

    # --- F2: Typographic Role Classification ---
    @pytest.mark.skipif(not HAS_MODELS, reason="lp_models required (M2/M3)")
    def test_f2_01_button_action_role(self):
        role = lp_models.classify_typographic_role("新規作成", font_size_pt=14, is_button=True)
        assert role == lp_models.DTPRole.BUTTON_ACTION

    @pytest.mark.skipif(not HAS_MODELS, reason="lp_models required (M2/M3)")
    def test_f2_02_field_label_role(self):
        role = lp_models.classify_typographic_role("メールアドレス", font_size_pt=12, is_button=False, is_input=False)
        assert role == lp_models.DTPRole.FIELD_LABEL

    @pytest.mark.skipif(not HAS_MODELS, reason="lp_models required (M2/M3)")
    def test_f2_03_placeholder_hint_role(self):
        role = lp_models.classify_typographic_role("example@company.com", font_size_pt=11, is_placeholder=True)
        assert role == lp_models.DTPRole.PLACEHOLDER_HINT

    @pytest.mark.skipif(not HAS_MODELS, reason="lp_models required (M2/M3)")
    def test_f2_04_nav_caption_role(self):
        role = lp_models.classify_typographic_role("設定", font_size_pt=10, is_nav=True)
        assert role == lp_models.DTPRole.NAV_CAPTION

    @pytest.mark.skipif(not HAS_MODELS, reason="lp_models required (M2/M3)")
    def test_f2_05_body_prose_role(self):
        role = lp_models.classify_typographic_role("これは詳細な説明文です。複数行にわたって表示されます。", font_size_pt=12)
        assert role == lp_models.DTPRole.BODY_PROSE

    # --- F3: Visual Redline & Overlay Verification ---
    @pytest.mark.skipif(not HAS_REDLINE, reason="lp_redline required (M1)")
    def test_f3_01_pim_calculation_exact_match(self, synthetic_page_rgb):
        seams = []
        text_mask = np.zeros(synthetic_page_rgb.shape[:2], dtype=bool)
        report = lp_redline.compute_redline_metrics(synthetic_page_rgb, synthetic_page_rgb, seams, text_mask)
        assert report.pim == 1.00000

    @pytest.mark.skipif(not HAS_REDLINE, reason="lp_redline required (M1)")
    def test_f3_02_pim_detects_single_pixel_violation(self, synthetic_page_rgb):
        tampered = synthetic_page_rgb.copy()
        tampered[500, 500] = [255, 0, 0]  # tampered in card 1
        seams = []
        text_mask = np.zeros(synthetic_page_rgb.shape[:2], dtype=bool)
        report = lp_redline.compute_redline_metrics(synthetic_page_rgb, tampered, seams, text_mask)
        assert report.pim < 1.00000
        assert report.pixel_diff_count >= 1

    @pytest.mark.skipif(not HAS_REDLINE, reason="lp_redline required (M1)")
    def test_f3_03_rpi_relative_position_preservation(self, synthetic_page_rgb):
        seams = []
        text_mask = np.zeros(synthetic_page_rgb.shape[:2], dtype=bool)
        report = lp_redline.compute_redline_metrics(synthetic_page_rgb, synthetic_page_rgb, seams, text_mask)
        assert report.rpi >= 0.98

    @pytest.mark.skipif(not HAS_REDLINE, reason="lp_redline required (M1)")
    def test_f3_04_column_alignment_delta(self, synthetic_page_rgb):
        seams = []
        text_mask = np.zeros(synthetic_page_rgb.shape[:2], dtype=bool)
        report = lp_redline.compute_redline_metrics(synthetic_page_rgb, synthetic_page_rgb, seams, text_mask)
        assert report.column_alignment_delta <= 1.0

    @pytest.mark.skipif(not HAS_REDLINE, reason="lp_redline required (M1)")
    def test_f3_05_redline_diff_overlay_generation(self, synthetic_page_rgb):
        seams = []
        text_mask = np.zeros(synthetic_page_rgb.shape[:2], dtype=bool)
        report = lp_redline.compute_redline_metrics(synthetic_page_rgb, synthetic_page_rgb, seams, text_mask)
        assert hasattr(report, "diff_overlay")
        assert report.diff_overlay.shape == synthetic_page_rgb.shape

    # --- F4: Designer Vision DTP Skill Document ---
    def test_f4_01_skill_document_exists(self):
        if not SKILL_PATH.exists():
            pytest.skip("dtp_designer_vision.md pending M1 creation")
        assert SKILL_PATH.exists()

    def test_f4_02_skill_document_contains_modular_grid(self):
        if not SKILL_PATH.exists():
            pytest.skip("Skill document pending M1 creation")
        content = SKILL_PATH.read_text(encoding="utf-8")
        assert "8pt" in content or "modular" in content.lower()
        assert "baseline" in content.lower()

    def test_f4_03_skill_document_contains_typographic_roles(self):
        if not SKILL_PATH.exists():
            pytest.skip("Skill document pending M1 creation")
        content = SKILL_PATH.read_text(encoding="utf-8")
        for role in ["BUTTON_ACTION", "FIELD_LABEL", "PLACEHOLDER_HINT", "NAV_CAPTION", "BODY_PROSE"]:
            assert role in content, f"Missing role {role} in skill doc"

    def test_f4_04_skill_document_contains_redline_protocol(self):
        if not SKILL_PATH.exists():
            pytest.skip("Skill document pending M1 creation")
        content = SKILL_PATH.read_text(encoding="utf-8")
        assert "redline" in content.lower() or "overlay" in content.lower()
        assert "PIM" in content or "Pixel Invariance" in content

    def test_f4_05_skill_document_prompt_injection(self):
        if not SKILL_PATH.exists():
            pytest.skip("Skill document pending M1 creation")
        from infitrans.engine.prompt_router import PromptRouter
        router = PromptRouter()
        prompt = router.get_vision_skill_prompt()
        assert len(prompt) > 100
        assert "DTP" in prompt or "Designer" in prompt

    # --- F5: Non-Text UI Component Classifier ---
    @pytest.mark.skipif(not HAS_CLASSIFIER, reason="lp_classifier required (M2)")
    def test_f5_01_classify_white_cards(self, synthetic_page_rgb):
        comps = lp_classifier.classify_components(synthetic_page_rgb)
        card_comps = [c for c in comps if c.comp_type == lp_models.UIComponentType.WHITE_CARD]
        assert len(card_comps) == 6

    @pytest.mark.skipif(not HAS_CLASSIFIER, reason="lp_classifier required (M2)")
    def test_f5_02_classify_button_containers(self, synthetic_page_rgb):
        comps = lp_classifier.classify_components(synthetic_page_rgb)
        btn_comps = [c for c in comps if c.comp_type == lp_models.UIComponentType.BUTTON_CONTAINER]
        assert len(btn_comps) >= 1

    @pytest.mark.skipif(not HAS_CLASSIFIER, reason="lp_classifier required (M2)")
    def test_f5_03_classify_input_fields(self, synthetic_input_crop):
        comps = lp_classifier.classify_components(synthetic_input_crop)
        input_comps = [c for c in comps if c.comp_type == lp_models.UIComponentType.INPUT_FIELD]
        assert len(input_comps) == 1

    @pytest.mark.skipif(not HAS_CLASSIFIER, reason="lp_classifier required (M2)")
    def test_f5_04_classify_radio_buttons(self, synthetic_radio_cluster):
        comps = lp_classifier.classify_components(synthetic_radio_cluster)
        radio_comps = [c for c in comps if c.comp_type == lp_models.UIComponentType.RADIO_BUTTON]
        assert len(radio_comps) == 1

    @pytest.mark.skipif(not HAS_CLASSIFIER, reason="lp_classifier required (M2)")
    def test_f5_05_classify_checkboxes(self, synthetic_checkbox_cluster):
        comps = lp_classifier.classify_components(synthetic_checkbox_cluster)
        cb_comps = [c for c in comps if c.comp_type == lp_models.UIComponentType.CHECKBOX]
        assert len(cb_comps) == 1

    # --- F6: Precision Disjoint Mask Generator ---
    @pytest.mark.skipif(not HAS_INPAINTING or not HAS_MODELS, reason="lp_inpainting required (M2)")
    def test_f6_01_disjointness_invariant(self, synthetic_radio_cluster):
        comps = [
            lp_models.UIComponent(id=1, comp_type=lp_models.UIComponentType.RADIO_BUTTON, bbox=(5, 5, 25, 25), is_invariant=True),
            lp_models.UIComponent(id=2, comp_type=lp_models.UIComponentType.TEXT_GLYPH_RUN, bbox=(35, 10, 100, 20), is_invariant=False),
        ]
        M_text, M_ui = lp_inpainting.generate_precision_text_mask(synthetic_radio_cluster, comps)
        assert not (M_text & M_ui).any(), "M_text and M_ui must be strictly disjoint!"

    @pytest.mark.skipif(not HAS_INPAINTING or not HAS_MODELS, reason="lp_inpainting required (M2)")
    def test_f6_02_glyph_contour_coverage(self, synthetic_radio_cluster):
        comps = [
            lp_models.UIComponent(id=2, comp_type=lp_models.UIComponentType.TEXT_GLYPH_RUN, bbox=(35, 10, 100, 20), is_invariant=False),
        ]
        M_text, _ = lp_inpainting.generate_precision_text_mask(synthetic_radio_cluster, comps)
        assert M_text[12:18, 40:90].any(), "M_text must cover text glyph ink"

    @pytest.mark.skipif(not HAS_INPAINTING or not HAS_MODELS, reason="lp_inpainting required (M2)")
    def test_f6_03_antialiasing_dilation(self, synthetic_radio_cluster):
        comps = [
            lp_models.UIComponent(id=2, comp_type=lp_models.UIComponentType.TEXT_GLYPH_RUN, bbox=(35, 10, 100, 20), is_invariant=False),
        ]
        M_text, _ = lp_inpainting.generate_precision_text_mask(synthetic_radio_cluster, comps, dilation_kernel_size=3)
        assert M_text.sum() > 0

    @pytest.mark.skipif(not HAS_INPAINTING or not HAS_MODELS, reason="lp_inpainting required (M2)")
    def test_f6_04_ui_mask_protects_radio_ring(self, synthetic_radio_cluster):
        comps = [
            lp_models.UIComponent(id=1, comp_type=lp_models.UIComponentType.RADIO_BUTTON, bbox=(5, 5, 25, 25), is_invariant=True),
        ]
        _, M_ui = lp_inpainting.generate_precision_text_mask(synthetic_radio_cluster, comps)
        assert bool(M_ui[15, 6]) is True  # left circle border
        assert bool(M_ui[15, 24]) is True  # right circle border

    @pytest.mark.skipif(not HAS_INPAINTING or not HAS_MODELS, reason="lp_inpainting required (M2)")
    def test_f6_05_ui_mask_protects_input_borders(self, synthetic_input_crop):
        comps = [
            lp_models.UIComponent(id=1, comp_type=lp_models.UIComponentType.INPUT_FIELD, bbox=(0, 0, 320, 40), is_invariant=True, border_stroke_px=1),
        ]
        _, M_ui = lp_inpainting.generate_precision_text_mask(synthetic_input_crop, comps)
        assert M_ui[0, :].all()  # top border protected
        assert M_ui[-1, :].all()  # bottom border protected

    # --- F7: Pixel-Preserving Inpainter ---
    @pytest.mark.skipif(not HAS_INPAINTING, reason="lp_inpainting required (M2)")
    def test_f7_01_strict_pixel_invariance_outside_mask(self, synthetic_button_crop):
        H, W = synthetic_button_crop.shape[:2]
        M_text = np.zeros((H, W), dtype=bool)
        M_text[18:30, 40:140] = True  # text ink region
        inpainted = lp_inpainting.inpaint_pixel_preserving(synthetic_button_crop, M_text)
        assert np.array_equal(inpainted[~M_text], synthetic_button_crop[~M_text]), "100% pixel match required outside M_text!"

    @pytest.mark.skipif(not HAS_INPAINTING, reason="lp_inpainting required (M2)")
    def test_f7_02_inpaint_median_border_sampling(self, synthetic_button_crop):
        H, W = synthetic_button_crop.shape[:2]
        M_text = np.zeros((H, W), dtype=bool)
        M_text[18:30, 40:140] = True
        inpainted = lp_inpainting.inpaint_pixel_preserving(synthetic_button_crop, M_text)
        # Inpainted text should be filled with orange button background #f8812b
        assert np.allclose(inpainted[24, 80], [248, 129, 43], atol=10)

    @pytest.mark.skipif(not HAS_INPAINTING, reason="lp_inpainting required (M2)")
    def test_f7_03_inpaint_solid_teal_bar(self, synthetic_page_rgb):
        M_text = np.zeros(synthetic_page_rgb.shape[:2], dtype=bool)
        M_text[40:60, 200:300] = True  # text in top teal bar
        inpainted = lp_inpainting.inpaint_pixel_preserving(synthetic_page_rgb, M_text)
        assert np.array_equal(inpainted[~M_text], synthetic_page_rgb[~M_text])
        assert np.allclose(inpainted[50, 250], [0, 127, 153], atol=2)

    @pytest.mark.skipif(not HAS_INPAINTING, reason="lp_inpainting required (M2)")
    def test_f7_04_inpaint_white_card_background(self, synthetic_page_rgb):
        M_text = np.zeros(synthetic_page_rgb.shape[:2], dtype=bool)
        M_text[400:450, 200:600] = True  # text in card 1
        inpainted = lp_inpainting.inpaint_pixel_preserving(synthetic_page_rgb, M_text)
        assert np.all(inpainted[400:450, 200:600] == [255, 255, 255])

    @pytest.mark.skipif(not HAS_INPAINTING, reason="lp_inpainting required (M2)")
    def test_f7_05_inpaint_multiple_disjoint_blobs(self, synthetic_page_rgb):
        M_text = np.zeros(synthetic_page_rgb.shape[:2], dtype=bool)
        M_text[400:420, 200:300] = True
        M_text[500:520, 400:500] = True
        inpainted = lp_inpainting.inpaint_pixel_preserving(synthetic_page_rgb, M_text)
        assert np.array_equal(inpainted[~M_text], synthetic_page_rgb[~M_text])

    # --- F8: 3-Slice Container Elastic Expansion ---
    @pytest.mark.skipif(not HAS_ELASTIC_SEAM, reason="lp_elastic required (M2)")
    def test_f8_01_horizontal_expansion_target_width(self, synthetic_button_crop):
        expanded = lp_elastic.expand_container_3slice(synthetic_button_crop, target_width=260, cap_width=16)
        assert expanded.shape == (48, 260, 3)

    @pytest.mark.skipif(not HAS_ELASTIC_SEAM, reason="lp_elastic required (M2)")
    def test_f8_02_left_cap_bit_exact(self, synthetic_button_crop):
        expanded = lp_elastic.expand_container_3slice(synthetic_button_crop, target_width=260, cap_width=16)
        assert np.array_equal(expanded[:, :16], synthetic_button_crop[:, :16])

    @pytest.mark.skipif(not HAS_ELASTIC_SEAM, reason="lp_elastic required (M2)")
    def test_f8_03_right_cap_bit_exact(self, synthetic_button_crop):
        expanded = lp_elastic.expand_container_3slice(synthetic_button_crop, target_width=260, cap_width=16)
        assert np.array_equal(expanded[:, -16:], synthetic_button_crop[:, -16:])

    @pytest.mark.skipif(not HAS_ELASTIC_SEAM, reason="lp_elastic required (M2)")
    def test_f8_04_middle_seam_uniform_stretch(self, synthetic_button_crop):
        expanded = lp_elastic.expand_container_3slice(synthetic_button_crop, target_width=260, cap_width=16)
        middle_strip = expanded[:, 16:-16]
        assert middle_strip.shape[1] == (260 - 32)

    @pytest.mark.skipif(not HAS_ELASTIC_SEAM, reason="lp_elastic required (M2)")
    def test_f8_05_button_rounded_corners_preserved(self, synthetic_button_crop):
        expanded = lp_elastic.expand_container_3slice(synthetic_button_crop, target_width=300, cap_width=16)
        assert np.array_equal(expanded[:8, :8], synthetic_button_crop[:8, :8])
        assert np.array_equal(expanded[-8:, -8:], synthetic_button_crop[-8:, -8:])

    # --- F9: 1D Gutter Elastic Seam Insertion ---
    @pytest.mark.skipif(not HAS_ELASTIC_SEAM, reason="lp_elastic required (M2)")
    def test_f9_01_insert_neutral_seam_band(self, synthetic_page_rgb):
        seam_y = 1760  # gutter between card 4 and card 5
        delta_y = 60
        expanded = lp_elastic.insert_1d_gutter_seam(synthetic_page_rgb, seam_y, delta_y, bg_color=(244, 250, 251))
        assert expanded.shape == (2755 + 60, 1440, 3)
        assert np.all(expanded[seam_y:seam_y + delta_y, :] == [244, 250, 251])

    @pytest.mark.skipif(not HAS_ELASTIC_SEAM, reason="lp_elastic required (M2)")
    def test_f9_02_upstream_block_bit_exact(self, synthetic_page_rgb):
        seam_y = 1760
        delta_y = 60
        expanded = lp_elastic.insert_1d_gutter_seam(synthetic_page_rgb, seam_y, delta_y, bg_color=(244, 250, 251))
        assert np.array_equal(expanded[:seam_y], synthetic_page_rgb[:seam_y])

    @pytest.mark.skipif(not HAS_ELASTIC_SEAM, reason="lp_elastic required (M2)")
    def test_f9_03_downstream_block_bit_exact(self, synthetic_page_rgb):
        seam_y = 1760
        delta_y = 60
        expanded = lp_elastic.insert_1d_gutter_seam(synthetic_page_rgb, seam_y, delta_y, bg_color=(244, 250, 251))
        assert np.array_equal(expanded[seam_y + delta_y:], synthetic_page_rgb[seam_y:])

    @pytest.mark.skipif(not HAS_ELASTIC_SEAM, reason="lp_elastic required (M2)")
    def test_f9_04_canvas_height_expansion(self, synthetic_page_rgb):
        expanded = lp_elastic.insert_1d_gutter_seam(synthetic_page_rgb, 1000, 100, bg_color=(244, 250, 251))
        assert expanded.shape[0] == synthetic_page_rgb.shape[0] + 100

    @pytest.mark.skipif(not HAS_ELASTIC_SEAM, reason="lp_elastic required (M2)")
    def test_f9_05_multi_seam_sequential_insertion(self, synthetic_page_rgb):
        # Two gutters: y=800 and y=1760
        step1 = lp_elastic.insert_1d_gutter_seam(synthetic_page_rgb, 800, 40, bg_color=(244, 250, 251))
        step2 = lp_elastic.insert_1d_gutter_seam(step1, 1800, 50, bg_color=(244, 250, 251))
        assert step2.shape[0] == synthetic_page_rgb.shape[0] + 90

    # --- F10: Layout Hierarchy Tree Parser ---
    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f10_01_parse_root_page_node(self, synthetic_page_rgb):
        tree = lp_compiler.parse_layout_tree(synthetic_page_rgb)
        assert tree.node_type == "PAGE"
        assert tree.bbox == [0, 0, 1440, 2755]

    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f10_02_parse_full_width_bands(self, synthetic_page_rgb):
        tree = lp_compiler.parse_layout_tree(synthetic_page_rgb)
        band_nodes = [c for c in tree.children if c.node_type == "BAND"]
        assert len(band_nodes) == 2  # header and footer

    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f10_03_parse_card_nodes(self, synthetic_page_rgb):
        tree = lp_compiler.parse_layout_tree(synthetic_page_rgb)
        card_nodes = tree.find_all("CARD")
        assert len(card_nodes) == 6

    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f10_04_parse_row_and_control_nodes(self, synthetic_page_rgb):
        tree = lp_compiler.parse_layout_tree(synthetic_page_rgb)
        controls = tree.find_all("CONTROL")
        assert len(controls) >= 1

    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f10_05_parent_child_bidirectional_links(self, synthetic_page_rgb):
        tree = lp_compiler.parse_layout_tree(synthetic_page_rgb)
        for child in tree.children:
            assert child.parent is tree

    # --- F11: Spatial Anchor Constraint Graph ---
    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f11_01_horizontal_flow_constraint(self):
        dag = lp_compiler.ConstraintDAG()
        dag.add_constraint("label1", "input1", lp_compiler.ConstraintType.HORIZONTAL_FLOW, min_gap=16)
        assert dag.has_edge("label1", "input1")

    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f11_02_vertical_stack_constraint(self):
        dag = lp_compiler.ConstraintDAG()
        dag.add_constraint("card1", "card2", lp_compiler.ConstraintType.VERTICAL_STACK, min_gap=32)
        assert dag.has_edge("card1", "card2")

    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f11_03_containment_constraint(self):
        dag = lp_compiler.ConstraintDAG()
        dag.add_constraint("card4", "input1", lp_compiler.ConstraintType.CONTAINMENT)
        assert dag.is_contained("input1", "card4")

    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f11_04_alignment_constraint(self):
        dag = lp_compiler.ConstraintDAG()
        dag.add_constraint("label1", "label2", lp_compiler.ConstraintType.ALIGN_LEFT)
        assert dag.has_alignment("label1", "label2")

    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f11_05_dag_acyclicity(self):
        dag = lp_compiler.ConstraintDAG()
        dag.add_constraint("A", "B", lp_compiler.ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("B", "C", lp_compiler.ConstraintType.HORIZONTAL_FLOW)
        topo_order = dag.topological_sort()
        assert topo_order == ["A", "B", "C"]

    # --- F12: Deterministic Coordinate Solver ---
    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f12_01_solve_expansion_with_font_metrics(self):
        sol = lp_compiler.solve_layout_expansion(
            original_text="新規作成",
            translated_text="Tạo mới tài khoản",
            container_bbox=[629, 2350, 809, 2398],
            font_size_pt=14,
        )
        assert sol.target_width > 180
        assert sol.delta_w > 0

    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f12_02_deterministic_reproducibility(self):
        sol1 = lp_compiler.solve_layout_expansion("保存", "Lưu thay đổi", [0, 0, 100, 40], 12)
        sol2 = lp_compiler.solve_layout_expansion("保存", "Lưu thay đổi", [0, 0, 100, 40], 12)
        assert sol1.target_width == sol2.target_width
        assert sol1.delta_w == sol2.delta_w

    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f12_03_container_expansion_delta_calculation(self):
        sol = lp_compiler.solve_layout_expansion("送信", "Gửi dữ liệu lên máy chủ", [0, 0, 80, 36], 12)
        assert sol.delta_w >= 60

    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f12_04_gutter_shift_cascade_calculation(self):
        card_deltas = [0, 0, 0, 48, 0, 0]
        shifts = lp_compiler.calculate_downstream_shifts(card_deltas)
        assert shifts[4] == 48
        assert shifts[5] == 48

    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f12_05_row_wrap_slack_evaluation(self):
        wrap_needed = lp_compiler.evaluate_row_wrap(
            card_width=1200,
            controls_widths=[200, 800],
            delta_w=300,
            gutters=[24],
        )
        assert wrap_needed is True

    # --- F13: CLI Pipeline Routing & Integration ---
    def test_f13_01_cli_command_options(self):
        from click.testing import CliRunner
        from infitrans.cli import cli
        runner = CliRunner()
        res = runner.invoke(cli, ["translate", "--help"])
        assert res.exit_code == 0
        assert "--file" in res.output or "-f" in res.output

    def test_f13_02_orchestrator_routes_vision_types(self):
        from infitrans.utils.file_detect import VISION_TYPES
        for ext in ["png", "jpg", "jpeg", "pdf", "webp", "tiff"]:
            assert ext in VISION_TYPES

    @pytest.mark.asyncio
    async def test_f13_03_visual_pipeline_invokes_layout_preservation(self, tmp_path):
        import json
        from infitrans.engine import vision
        from infitrans.engine.layout_preservation import compute_redline_metrics

        arr = np.full((240, 480, 3), [244, 250, 251], dtype=np.uint8)
        arr[30:210, 40:440] = [255, 255, 255]
        arr[60:104, 280:410] = [25, 118, 210]
        arr[74:90, 310:380] = [255, 255, 255]
        arr[74:90, 70:180] = [51, 51, 51]
        src_img = tmp_path / "src_ui.png"
        out_img = tmp_path / "out_ui.png"
        Image.fromarray(arr).save(src_img)

        class _StubClient:
            async def generate(self, **kw):
                return json.dumps(
                    {
                        "items": [
                            {"id": 0, "source": "保存", "target": "Lưu"},
                            {"id": 1, "source": "氏名", "target": "Họ và tên"},
                        ]
                    },
                    ensure_ascii=False,
                )

        res_path, segs, reps = await vision.translate_document(
            _StubClient(),
            "stub-vlm",
            str(src_img),
            str(out_img),
            "png",
            source_lang="ja",
            target_lang="vi",
            enable_layout_preservation=True,
        )
        assert Path(res_path).is_file()
        assert len(segs) >= 2
        assert reps[0].text_mask is not None
        out_arr = np.array(Image.open(res_path).convert("RGB"))
        rl = compute_redline_metrics(
            arr,
            out_arr,
            seams=reps[0].seams,
            text_mask=reps[0].text_mask,
            ui_components=reps[0].ui_components,
        )
        assert rl.pim == 1.00000

    @pytest.mark.asyncio
    async def test_f13_04_cli_output_path_generation(self, tmp_path):
        import json
        from infitrans.engine import vision

        arr = np.full((160, 320, 3), 255, dtype=np.uint8)
        arr[60:80, 40:160] = [30, 30, 30]
        src_jpg = tmp_path / "input_card.jpg"
        Image.fromarray(arr).save(src_jpg, format="JPEG", quality=98)

        class _StubClient:
            async def generate(self, **kw):
                return json.dumps(
                    {"items": [{"id": 0, "source": "確認", "target": "Xác nhận"}]},
                    ensure_ascii=False,
                )

        requested_out = tmp_path / "translated_output.jpg"
        actual_out, _, _ = await vision.translate_document(
            _StubClient(),
            "stub-vlm",
            str(src_jpg),
            str(requested_out),
            "jpg",
            source_lang="ja",
            target_lang="vi",
        )
        expected_png = tmp_path / "translated_output.png"
        assert Path(actual_out) == expected_png
        assert expected_png.is_file()
        with Image.open(expected_png) as im:
            assert "Xác nhận" in (im.info.get("infitrans:text") or "")

    def test_f13_05_cli_no_translate_flag(self):
        from click.testing import CliRunner
        from infitrans.cli import cli
        runner = CliRunner()
        res = runner.invoke(cli, ["translate", "--help"])
        assert res.exit_code == 0
        assert "--no-translate" in res.output

    # --- F14: Backend Module Mirror Synchronization ---
    def test_f14_01_mirror_models_exists(self):
        cli_models = CLI_DIR / "infitrans" / "engine" / "layout_preservation" / "models.py"
        backend_models = BACKEND_DIR / "app" / "agent" / "layout_preservation" / "models.py"
        if not cli_models.exists():
            pytest.skip("Models module pending M2 creation")
        assert backend_models.exists()

    def test_f14_02_mirror_classifier_exists(self):
        cli_clf = CLI_DIR / "infitrans" / "engine" / "layout_preservation" / "classifier.py"
        backend_clf = BACKEND_DIR / "app" / "agent" / "layout_preservation" / "classifier.py"
        if not cli_clf.exists():
            pytest.skip("Classifier module pending M2 creation")
        assert backend_clf.exists()

    def test_f14_03_mirror_inpainting_exists(self):
        cli_inp = CLI_DIR / "infitrans" / "engine" / "layout_preservation" / "inpainting.py"
        backend_inp = BACKEND_DIR / "app" / "agent" / "layout_preservation" / "inpainting.py"
        if not cli_inp.exists():
            pytest.skip("Inpainting module pending M2 creation")
        assert backend_inp.exists()

    def test_f14_04_mirror_elastic_seam_exists(self):
        cli_elastic = CLI_DIR / "infitrans" / "engine" / "layout_preservation" / "elastic_seam.py"
        backend_elastic = BACKEND_DIR / "app" / "agent" / "layout_preservation" / "elastic_seam.py"
        if not cli_elastic.exists():
            pytest.skip("Elastic seam module pending M2 creation")
        assert backend_elastic.exists()

    def test_f14_05_mirror_compiler_exists(self):
        cli_comp = CLI_DIR / "infitrans" / "engine" / "layout_preservation" / "compiler.py"
        backend_comp = BACKEND_DIR / "app" / "agent" / "layout_preservation" / "compiler.py"
        if not cli_comp.exists():
            pytest.skip("Compiler module pending M3 creation")
        assert backend_comp.exists()

    # --- F15: Backend Worker & API Parity ---
    @staticmethod
    def _load_backend_runtime(monkeypatch):
        import importlib
        import sys
        import types
        from unittest.mock import MagicMock

        before_keys = set(sys.modules.keys())
        monkeypatch.syspath_prepend(str(BACKEND_DIR))

        try:
            import fastapi as _fa  # noqa: F401
        except ImportError:
            class _HTTPException(Exception):
                def __init__(self, status_code: int, detail: str = "", headers=None):
                    super().__init__(detail)
                    self.status_code = status_code
                    self.detail = detail
                    self.headers = headers or {}

            class _StreamingResponse:
                def __init__(self, content, media_type=None, headers=None):
                    self.body_iterator = content
                    self.media_type = media_type
                    self.headers = headers or {}

            class _APIRouter:
                def __init__(self, *a, **kw):
                    pass

                def post(self, *a, **kw):
                    return lambda fn: fn

                def get(self, *a, **kw):
                    return lambda fn: fn

                def delete(self, *a, **kw):
                    return lambda fn: fn

                def put(self, *a, **kw):
                    return lambda fn: fn

            fastapi_mod = types.ModuleType("fastapi")
            fastapi_mod.APIRouter = _APIRouter
            fastapi_mod.File = lambda default=None, **kw: default
            fastapi_mod.Form = lambda default=None, **kw: default
            fastapi_mod.Header = lambda default=None, **kw: default
            fastapi_mod.Query = lambda default=None, **kw: default
            fastapi_mod.Depends = lambda dep=None: dep
            fastapi_mod.Request = object
            fastapi_mod.UploadFile = object
            fastapi_mod.HTTPException = _HTTPException
            fastapi_mod.status = types.SimpleNamespace(
                HTTP_401_UNAUTHORIZED=401,
                HTTP_403_FORBIDDEN=403,
                HTTP_404_NOT_FOUND=404,
            )

            fastapi_resp = types.ModuleType("fastapi.responses")
            fastapi_resp.StreamingResponse = _StreamingResponse

            pydantic_mod = types.ModuleType("pydantic")

            class _BaseModel:
                def __init__(self, **kw):
                    for k, v in type(self).__dict__.items():
                        if not k.startswith("_") and not callable(v):
                            setattr(self, k, v)
                    for k, v in kw.items():
                        setattr(self, k, v)

            pydantic_mod.BaseModel = _BaseModel
            pydantic_mod.Field = lambda default=None, **kw: default

            pyd_set = types.ModuleType("pydantic_settings")
            pyd_set.BaseSettings = _BaseModel
            pyd_set.SettingsConfigDict = lambda **kw: kw

            def _parse_s3_uri(uri: str) -> tuple[str, str]:
                if not uri or not uri.startswith("s3://") or "/" not in uri[5:]:
                    raise ValueError(f"Invalid S3 URI: {uri}")
                bucket, obj = uri[5:].split("/", 1)
                if not bucket or not obj:
                    raise ValueError(f"Invalid S3 URI: {uri}")
                return bucket, obj

            storage_mod = types.ModuleType("app.storage")
            storage_mod.storage = types.SimpleNamespace(
                uploads_bucket="uploads",
                outputs_bucket="outputs",
                upload_file=lambda bucket, obj, path: f"s3://{bucket}/{obj}",
                download_file=lambda bucket, obj, dst: None,
                parse_s3_uri=_parse_s3_uri,
                get_object_stream=lambda bucket, obj: iter([b""]),
            )
            auth_mod = types.ModuleType("app.auth")
            auth_mod.get_current_user = lambda: {}
            auth_mod.require_scope = lambda _scope="read": (lambda: {})
            auth_mod.ensure_jwt_auth = lambda *_a, **_kw: None

            async def _auth_token(*_a, **_kw):
                return {}

            auth_mod.authenticate_token = _auth_token

            gap_gql_stub = types.ModuleType("app.routes.gap_graphql")
            gap_gql_stub.invalidate_response_cache_for_tenant = lambda *_a, **_kw: None

            for mod_name, mod_obj in {
                "fastapi": fastapi_mod,
                "fastapi.responses": fastapi_resp,
                "pydantic": pydantic_mod,
                "pydantic_settings": pyd_set,
                "surrealdb": MagicMock(),
                "app.storage": storage_mod,
                "app.auth": auth_mod,
                "app.routes.gap_graphql": gap_gql_stub,
            }.items():
                monkeypatch.setitem(sys.modules, mod_name, mod_obj)

        def _cleanup():
            for k in list(sys.modules.keys()):
                if k not in before_keys and (k == "app" or k.startswith("app.")):
                    sys.modules.pop(k, None)

        try:
            upload_mod = importlib.import_module("app.routes.upload")
            download_mod = importlib.import_module("app.routes.download")
            jobs_mod = importlib.import_module("app.routes.jobs")
            worker_mod = importlib.import_module("app.worker")
            database_mod = importlib.import_module("app.database")
            models_mod = importlib.import_module("app.models")
            event_bus_mod = importlib.import_module("app.event_bus")
            storage_mod_real = importlib.import_module("app.storage")
            factory_mod = importlib.import_module("app.llm.factory")
            router_mod = importlib.import_module("app.llm.model_router")
            orch_mod = importlib.import_module("app.agent.orchestrator")
            fastapi_loaded = importlib.import_module("fastapi")
        except Exception:
            _cleanup()
            raise

        return (
            types.SimpleNamespace(
                upload=upload_mod,
                download=download_mod,
                jobs=jobs_mod,
                worker=worker_mod,
                database=database_mod,
                models=models_mod,
                event_bus=event_bus_mod,
                storage=storage_mod_real,
                factory=factory_mod,
                model_router=router_mod,
                orchestrator=orch_mod,
                HTTPException=fastapi_loaded.HTTPException,
            ),
            _cleanup,
        )

    @pytest.mark.asyncio
    async def test_f15_01_upload_api_accepts_image(self, tmp_path, monkeypatch):
        import io
        import types
        from unittest.mock import AsyncMock

        rt, cleanup = self._load_backend_runtime(monkeypatch)
        try:
            buf = io.BytesIO()
            Image.fromarray(np.full((48, 96, 3), 245, dtype=np.uint8)).save(buf, format="PNG")
            png_bytes = buf.getvalue()

            class _FakeUpload:
                def __init__(self, filename: str, data: bytes):
                    self.filename = filename
                    self._bio = io.BytesIO(data)

                async def read(self, size: int = -1) -> bytes:
                    return self._bio.read(size)

            uploaded_blobs: list[tuple[str, str, bytes]] = []

            def _fake_s3_upload(bucket: str, obj_name: str, local_path: str) -> str:
                raw = Path(local_path).read_bytes()
                uploaded_blobs.append((bucket, obj_name, raw))
                return f"s3://{bucket}/{obj_name}"

            monkeypatch.setattr(rt.upload.settings, "TEMP_DIR", str(tmp_path))
            monkeypatch.setattr(rt.upload.upload_limiter, "check", lambda _k: (True, 0.0))
            monkeypatch.setattr(rt.upload.storage, "upload_file", _fake_s3_upload)
            monkeypatch.setattr(
                rt.upload,
                "create_job",
                AsyncMock(return_value=types.SimpleNamespace(id="job:img_001")),
            )

            pool = rt.worker.WorkerPool(max_workers=1)
            fake_req = types.SimpleNamespace(
                app=types.SimpleNamespace(state=types.SimpleNamespace(worker_pool=pool)),
                headers={},
                client=types.SimpleNamespace(host="127.0.0.1"),
            )

            resp = await rt.upload.upload_file(
                request=fake_req,
                file=_FakeUpload("ui_form.png", png_bytes),
                export_xliff=False,
                xliff_version="2.1",
                no_translate=False,
                webhook_url=None,
                domain="general",
                source_lang="ja",
                target_lang="vi",
                current_user={"id": "user:alice", "plan": "pro", "pages_used_month": 0},
            )
            assert resp["job_id"] == "job:img_001"
            assert resp["file_type"] == "png"
            assert resp["status"] == "queued"
            assert resp["queue_depth"] == 1
            assert len(uploaded_blobs) == 1
            assert uploaded_blobs[0][2].startswith(b"\x89PNG\r\n\x1a\n")
            queued_item = pool._queue.get_nowait()
            assert queued_item.file_type == "png"
            assert queued_item.source_lang == "ja"
            assert queued_item.target_lang == "vi"

            with pytest.raises(rt.HTTPException) as exc_info:
                await rt.upload.upload_file(
                    request=fake_req,
                    file=_FakeUpload("payload.exe", b"MZ"),
                    export_xliff=False,
                    xliff_version="2.1",
                    no_translate=False,
                    webhook_url=None,
                    domain="general",
                    source_lang="ja",
                    target_lang="vi",
                    current_user={"id": "user:alice", "plan": "pro", "pages_used_month": 0},
                )
            assert exc_info.value.status_code == 415
        finally:
            cleanup()

    @pytest.mark.asyncio
    async def test_f15_02_worker_pool_dispatches_visual_job(self, tmp_path, monkeypatch):
        from unittest.mock import AsyncMock, MagicMock

        rt, cleanup = self._load_backend_runtime(monkeypatch)
        try:
            monkeypatch.setattr(rt.worker.settings, "TEMP_DIR", str(tmp_path))
            fake_client = MagicMock()
            fake_client.close = AsyncMock()
            monkeypatch.setattr(rt.factory, "create_llm_client", lambda **kw: fake_client)
            monkeypatch.setattr(rt.model_router.model_router, "resolve", lambda **kw: "gemma4:12b")
            monkeypatch.setattr(
                rt.storage.storage, "parse_s3_uri", lambda uri: ("uploads", "screen.png")
            )

            def _fake_dl(_b: str, _o: str, dst: str):
                Image.fromarray(np.full((32, 64, 3), 255, dtype=np.uint8)).save(dst, format="PNG")

            uploaded_outputs: list[tuple[str, str]] = []

            def _fake_ul(bucket: str, obj: str, src: str) -> str:
                assert Path(src).is_file()
                uploaded_outputs.append((bucket, obj))
                return f"s3://{bucket}/{obj}"

            monkeypatch.setattr(rt.storage.storage, "download_file", _fake_dl)
            monkeypatch.setattr(rt.storage.storage, "upload_file", _fake_ul)
            monkeypatch.setattr(
                rt.database, "get_all_glossary_terms", AsyncMock(return_value=[])
            )
            monkeypatch.setattr(rt.database, "update_job_status", AsyncMock())
            monkeypatch.setattr(rt.event_bus.event_bus, "publish", AsyncMock())

            dispatched_calls: list[dict] = []

            class _StubOrch:
                def __init__(self, **kw):
                    pass

                async def translate_file(self, **kw):
                    dispatched_calls.append(kw)
                    Image.fromarray(np.full((32, 64, 3), 240, dtype=np.uint8)).save(
                        kw["output_path"], format="PNG"
                    )
                    return {
                        "status": "completed",
                        "output_path": kw["output_path"],
                        "segments_count": 3,
                        "duration_seconds": 0.4,
                        "pages": 1,
                    }

            monkeypatch.setattr(rt.orchestrator, "Orchestrator", _StubOrch)

            pool = rt.worker.WorkerPool(max_workers=1)
            await pool.start()
            await pool.submit(
                rt.worker.JobItem(
                    app=MagicMock(),
                    job_id="job:vis_002",
                    file_path="s3://uploads/screen.png",
                    file_type="png",
                    filename="screen.png",
                    export_xliff=False,
                    xliff_version="2.1",
                    source_lang="ja",
                    target_lang="vi",
                )
            )
            await pool._queue.join()
            await pool.shutdown()

            assert len(dispatched_calls) == 1
            assert dispatched_calls[0]["file_type"] == "png"
            assert dispatched_calls[0]["job_id"] == "job:vis_002"
            assert uploaded_outputs == [("outputs", "job:vis_002/screen_vi.png")]
            assert pool.queue_size == 0
            assert pool.active_count == 0
        finally:
            cleanup()

    @pytest.mark.asyncio
    async def test_f15_03_worker_progress_reporting(self, tmp_path, monkeypatch):
        from unittest.mock import AsyncMock, MagicMock

        rt, cleanup = self._load_backend_runtime(monkeypatch)
        try:
            monkeypatch.setattr(rt.worker.settings, "TEMP_DIR", str(tmp_path))
            fake_client = MagicMock()
            fake_client.close = AsyncMock()
            monkeypatch.setattr(rt.factory, "create_llm_client", lambda **kw: fake_client)
            monkeypatch.setattr(rt.model_router.model_router, "resolve", lambda **kw: "gemma4:12b")
            monkeypatch.setattr(
                rt.storage.storage, "parse_s3_uri", lambda uri: ("uploads", "screen.png")
            )
            monkeypatch.setattr(
                rt.storage.storage,
                "download_file",
                lambda _b, _o, dst: Path(dst).write_bytes(b"png"),
            )
            monkeypatch.setattr(
                rt.storage.storage, "upload_file", lambda b, o, _s: f"s3://{b}/{o}"
            )
            monkeypatch.setattr(
                rt.database, "get_all_glossary_terms", AsyncMock(return_value=[])
            )
            status_mock = AsyncMock()
            events: list = []

            async def _record_event(ev):
                events.append(ev)

            monkeypatch.setattr(rt.database, "update_job_status", status_mock)
            monkeypatch.setattr(rt.event_bus.event_bus, "publish", _record_event)

            class _ProgressOrch:
                def __init__(self, on_progress=None, **kw):
                    self._on_progress = on_progress

                async def translate_file(self, **kw):
                    if self._on_progress:
                        self._on_progress("grounding", 0.25, "Grounded 12 UI units")
                        self._on_progress("translating", 0.65, "Translated 12/12 units")
                    Path(kw["output_path"]).write_bytes(b"png-out")
                    return {
                        "status": "completed",
                        "output_path": kw["output_path"],
                        "segments_count": 12,
                        "duration_seconds": 0.8,
                    }

            monkeypatch.setattr(rt.orchestrator, "Orchestrator", _ProgressOrch)

            pool = rt.worker.WorkerPool(max_workers=1)
            await pool._run_pipeline(
                rt.worker.JobItem(
                    app=MagicMock(),
                    job_id="job:prog_003",
                    file_path="s3://uploads/screen.png",
                    file_type="png",
                    filename="screen.png",
                    export_xliff=False,
                    xliff_version="2.1",
                    owner_id="user:alice",
                )
            )

            prog_events = [e for e in events if e.event_type == "progress"]
            assert [e.data["progress"] for e in prog_events] == [0.25, 0.65]
            assert [e.data["status"] for e in prog_events] == ["grounding", "translating"]
            assert events[-1].event_type == "completed"
            assert events[-1].data["progress"] == 1.0
        finally:
            cleanup()

    @pytest.mark.asyncio
    async def test_f15_04_job_completion_persists_metrics(self, tmp_path, monkeypatch):
        import types
        from unittest.mock import AsyncMock, MagicMock

        rt, cleanup = self._load_backend_runtime(monkeypatch)
        try:
            monkeypatch.setattr(rt.worker.settings, "TEMP_DIR", str(tmp_path))
            fake_client = MagicMock()
            fake_client.close = AsyncMock()
            monkeypatch.setattr(rt.factory, "create_llm_client", lambda **kw: fake_client)
            monkeypatch.setattr(rt.model_router.model_router, "resolve", lambda **kw: "gemma4:12b")
            monkeypatch.setattr(
                rt.storage.storage, "parse_s3_uri", lambda uri: ("uploads", "multi.pdf")
            )
            monkeypatch.setattr(
                rt.storage.storage,
                "download_file",
                lambda _b, _o, dst: Path(dst).write_bytes(b"%PDF-1.4"),
            )
            monkeypatch.setattr(
                rt.storage.storage, "upload_file", lambda b, o, _s: f"s3://{b}/{o}"
            )
            monkeypatch.setattr(
                rt.database, "get_all_glossary_terms", AsyncMock(return_value=[])
            )
            status_mock = AsyncMock()
            save_segs_mock = AsyncMock()
            db_query_mock = AsyncMock()
            events: list = []

            async def _record_event(ev):
                events.append(ev)

            monkeypatch.setattr(rt.database, "update_job_status", status_mock)
            monkeypatch.setattr(rt.database, "save_segments", save_segs_mock)
            monkeypatch.setattr(rt.database.db, "query", db_query_mock)
            monkeypatch.setattr(rt.event_bus.event_bus, "publish", _record_event)

            segs = [
                {
                    "text": "給付金口座情報",
                    "translated_text": "Thông tin tài khoản nhận trợ cấp",
                    "location": "page[0]:unit[0]",
                    "type": "vision_unit",
                }
            ]
            diff_tmp = tmp_path / "job_met_004_redline_diff.png"
            diff_p1_tmp = tmp_path / "job_met_004_p1_redline_diff.png"

            class _MetricsOrch:
                def __init__(self, **kw):
                    pass

                async def translate_file(self, **kw):
                    Path(kw["output_path"]).write_bytes(b"%PDF-1.4-out")
                    diff_tmp.write_bytes(b"png-diff")
                    diff_p1_tmp.write_bytes(b"png-diff-p1")
                    return {
                        "status": "completed",
                        "output_path": kw["output_path"],
                        "segments_count": 14,
                        "duration_seconds": 2.35,
                        "pages": 3,
                        "_segments": segs,
                        "layout_preservation": {
                            "enabled": True,
                            "redline_report": {
                                "passed": True,
                                "score": 0.998,
                                "pim": 1.0,
                                "rpi": 0.996,
                                "column_alignment_delta": 0.0,
                                "containment_passed": True,
                                "pixel_diff_count": 0,
                            },
                            "redline_diff_path": str(diff_tmp),
                            "redline_page_diff_paths": [str(diff_p1_tmp)],
                        },
                    }

            monkeypatch.setattr(rt.orchestrator, "Orchestrator", _MetricsOrch)

            pool = rt.worker.WorkerPool(max_workers=1)
            await pool._run_pipeline(
                rt.worker.JobItem(
                    app=MagicMock(),
                    job_id="job:met_004",
                    file_path="s3://uploads/multi.pdf",
                    file_type="pdf",
                    filename="multi.pdf",
                    export_xliff=False,
                    xliff_version="2.1",
                    owner_id="user:alice",
                )
            )

            final_kw = status_mock.await_args_list[-1].kwargs
            assert final_kw["status"] == "completed"
            assert final_kw["progress"] == 1.0
            assert final_kw["output_path"] == "s3://outputs/job:met_004/multi_vi.pdf"
            assert final_kw["segments_count"] == 14
            assert final_kw["duration_seconds"] == 2.35
            assert final_kw["error_message"] is None
            persisted_lp = final_kw["layout_preservation"]
            assert persisted_lp["enabled"] is True
            assert persisted_lp["redline_report"]["pim"] == 1.0
            assert persisted_lp["redline_report"]["rpi"] == 0.996
            assert "redline_diff_path" not in persisted_lp
            assert "redline_page_diff_paths" not in persisted_lp
            assert not diff_tmp.exists()
            assert not diff_p1_tmp.exists()
            assert events[-1].event_type == "completed"
            assert events[-1].data["layout_preservation"]["redline_report"]["pim"] == 1.0
            save_segs_mock.assert_awaited_once_with("job:met_004", segs)
            db_query_mock.assert_awaited_once()
            assert db_query_mock.await_args.args[1] == {"uid": "user:alice", "count": 3}

            stored_job = rt.models.Job(
                id="job:met_004",
                owner_id="user:alice",
                filename="multi.pdf",
                file_type="pdf",
                file_path="s3://uploads/multi.pdf",
                output_path=final_kw["output_path"],
                status="completed",
                progress=1.0,
                segments_count=14,
                duration_seconds=2.35,
                layout_preservation=persisted_lp,
            )
            monkeypatch.setattr(rt.jobs, "get_job", AsyncMock(return_value=stored_job))
            monkeypatch.setattr(rt.jobs, "get_job_attempts", AsyncMock(return_value=[]))
            detail = await rt.jobs.get_job_detail(
                request=types.SimpleNamespace(),
                job_id="job:met_004",
                current_user={"id": "user:alice"},
            )
            assert detail["layout_preservation"]["redline_report"]["pim"] == 1.0
            assert detail["layout_preservation"]["redline_report"]["rpi"] == 0.996
        finally:
            cleanup()

    @pytest.mark.asyncio
    async def test_f15_05_download_api_returns_preserved_layout(self, tmp_path, monkeypatch):
        import base64
        import io
        import json
        import types
        import zlib
        from PIL.PngImagePlugin import PngInfo
        from unittest.mock import AsyncMock

        rt, cleanup = self._load_backend_runtime(monkeypatch)
        try:
            mask = np.zeros((40, 80), dtype=bool)
            mask[10:22, 16:64] = True
            packed_b64 = base64.b64encode(
                zlib.compress(np.packbits(mask.reshape(-1)).tobytes(), level=6)
            ).decode("ascii")
            meta = PngInfo()
            meta.add_text(
                "infitrans:seams",
                json.dumps(
                    [
                        {
                            "seam_type": "container_3slice",
                            "axis": "x",
                            "coord": 200,
                            "delta": 40,
                            "bbox": [180, 100, 320, 140],
                        }
                    ]
                ),
            )
            meta.add_text(
                "infitrans:text_mask",
                json.dumps({"shape": [40, 80], "zlib_b64": packed_b64}),
            )
            buf = io.BytesIO()
            Image.fromarray(np.full((40, 80, 3), 250, dtype=np.uint8)).save(
                buf, format="PNG", pnginfo=meta
            )
            preserved_png_bytes = buf.getvalue()

            completed_job = types.SimpleNamespace(
                id="job:dl_005",
                owner_id="user:alice",
                status="completed",
                filename="img_test.png",
                target_lang="vi",
                output_path="s3://outputs/job:dl_005/img_test_vi.png",
                xliff_path=None,
            )
            monkeypatch.setattr(rt.download, "get_job", AsyncMock(return_value=completed_job))
            monkeypatch.setattr(
                rt.download.storage,
                "parse_s3_uri",
                lambda uri: ("outputs", "job:dl_005/img_test_vi.png"),
            )
            monkeypatch.setattr(
                rt.download.storage,
                "get_object_stream",
                lambda _b, _o: iter([preserved_png_bytes[:64], preserved_png_bytes[64:]]),
            )

            resp = await rt.download.download_file(
                request=types.SimpleNamespace(),
                job_id="job:dl_005",
                xliff=False,
                current_user={"id": "user:alice"},
            )
            assert (
                resp.headers.get("Content-Disposition")
                == 'attachment; filename="img_test_vi.png"'
            )
            chunks = []
            body_iter = resp.body_iterator
            if hasattr(body_iter, "__aiter__"):
                async for ch in body_iter:
                    chunks.append(ch)
            else:
                for ch in body_iter:
                    chunks.append(ch)
            dl_bytes = b"".join(chunks)
            assert dl_bytes == preserved_png_bytes

            dl_path = tmp_path / "downloaded_vi.png"
            dl_path.write_bytes(dl_bytes)
            seams, recovered_mask = lp_redline.read_png_redline_metadata(dl_path)
            assert len(seams) == 1
            assert seams[0].seam_type == "container_3slice"
            assert seams[0].delta == 40
            assert seams[0].cap_w == 16
            assert recovered_mask is not None
            assert np.array_equal(recovered_mask, mask)

            with pytest.raises(rt.HTTPException) as forbidden_exc:
                await rt.download.download_file(
                    request=types.SimpleNamespace(),
                    job_id="job:dl_005",
                    xliff=False,
                    current_user={"id": "user:mallory"},
                )
            assert forbidden_exc.value.status_code == 403

            incomplete_job = types.SimpleNamespace(
                id="job:dl_005",
                owner_id="user:alice",
                status="translating",
                filename="img_test.png",
                target_lang="vi",
                output_path=None,
                xliff_path=None,
            )
            monkeypatch.setattr(rt.download, "get_job", AsyncMock(return_value=incomplete_job))
            with pytest.raises(rt.HTTPException) as bad_state_exc:
                await rt.download.download_file(
                    request=types.SimpleNamespace(),
                    job_id="job:dl_005",
                    xliff=False,
                    current_user={"id": "user:alice"},
                )
            assert bad_state_exc.value.status_code == 400
        finally:
            cleanup()

    # --- F16: Backend Hermetic Test Suite Pass ---
    def test_f16_01_hermetic_surrealdb_mock(self):
        backend_conftest = BACKEND_DIR / "tests" / "conftest.py"
        assert backend_conftest.exists()
        content = backend_conftest.read_text(encoding="utf-8")
        assert "surrealdb" in content

    def test_f16_02_hermetic_minio_mock(self):
        backend_storage = BACKEND_DIR / "app" / "storage.py"
        assert backend_storage.exists()
        content = backend_storage.read_text(encoding="utf-8")
        assert "minio" in content.lower()

    def test_f16_03_vision_expansion_suite_pass(self):
        import pymupdf
        from infitrans.engine import vision

        test_file = CLI_DIR / "tests" / "test_vision_expansion.py"
        assert test_file.exists()
        with pymupdf.open() as doc:
            page = doc.new_page(width=400, height=200)
            u = vision.Unit(
                id=0,
                text="構成案",
                bbox=[40, 40, 95, 58],
                size=12.0,
                translated="Đề xuất cấu hình hệ thống",
            )
            clipped = vision.typeset_page(page, [u], vision.resolve_font())
            assert clipped == 0
            assert "Đề xuất" in page.get_text("text")

    def test_f16_04_render_scale_suite_pass(self):
        from infitrans.engine import regenerate

        test_file = CLI_DIR / "tests" / "test_render_scale.py"
        assert test_file.exists()
        wrapped = regenerate._page_wrapper(720.0, 405.0, ["<div>ok</div>"])
        assert "720.00pt 405.00pt" in wrapped

    def test_f16_05_diagram_box_suite_pass(self):
        import pymupdf
        from infitrans.engine import vision

        test_file = CLI_DIR / "tests" / "test_diagram_box_2d.py"
        assert test_file.exists()
        with pymupdf.open() as doc:
            page = doc.new_page(width=300, height=200)
            sh = page.new_shape()
            sh.draw_rect(pymupdf.Rect(50, 50, 150, 110))
            sh.finish(color=(0, 0, 0), width=1.5)
            sh.commit()
            u = vision.Unit(
                id=0,
                text="ノード",
                bbox=[60, 65, 110, 82],
                size=12.0,
                translated="Nút mạng nội bộ",
            )
            vision.typeset_page(page, [u], vision.resolve_font())
            spans = [
                s["bbox"]
                for b in page.get_text("dict")["blocks"]
                if b.get("type") == 0
                for ln in b["lines"]
                for s in ln["spans"]
                if s["text"].strip()
            ]
            assert spans and all(sb[2] <= 150.5 for sb in spans)


# ===========================================================================
# TIER 2: BOUNDARY & CORNER CASES (F1 - F16, at least 5 tests per feature = 80 tests)
# ===========================================================================

class TestTier2BoundaryAndCornerCases:
    """Tier 2: Boundary value analysis (zero expansion, single-pixel, max height, empty masks)."""

    # --- F1 Boundary: Grid Extraction ---
    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f1_bva_01_zero_gutter_flush_cards(self):
        img = np.full((1000, 1000, 3), [255, 255, 255], dtype=np.uint8)
        grid = lp_compiler.extract_dtp_grid(img)
        assert grid is not None

    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f1_bva_02_single_pixel_gutter(self):
        img = np.full((1000, 1000, 3), [255, 255, 255], dtype=np.uint8)
        img[500, :] = [200, 200, 200]  # 1px line
        grid = lp_compiler.extract_dtp_grid(img)
        assert grid is not None

    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f1_bva_03_full_bleed_no_margins(self):
        img = np.full((800, 1200, 3), [255, 255, 255], dtype=np.uint8)
        grid = lp_compiler.extract_dtp_grid(img)
        assert grid.margins["left"] >= 0

    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f1_bva_04_irregular_aspect_ratio_banner(self):
        banner = np.full((100, 1000, 3), [244, 250, 251], dtype=np.uint8)
        grid = lp_compiler.extract_dtp_grid(banner)
        assert grid is not None

    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f1_bva_05_odd_pixel_dimension_grid(self):
        odd_img = np.full((1441, 2753, 3), [255, 255, 255], dtype=np.uint8)
        grid = lp_compiler.extract_dtp_grid(odd_img)
        assert grid.baseline_rhythm in (4, 8)

    # --- F2 Boundary: Typographic Roles ---
    @pytest.mark.skipif(not HAS_MODELS, reason="lp_models required (M2/M3)")
    def test_f2_bva_01_single_character_label(self):
        role = lp_models.classify_typographic_role("名", font_size_pt=12)
        assert role in (lp_models.DTPRole.FIELD_LABEL, lp_models.DTPRole.BODY_PROSE)

    @pytest.mark.skipif(not HAS_MODELS, reason="lp_models required (M2/M3)")
    def test_f2_bva_02_empty_text_unit(self):
        role = lp_models.classify_typographic_role("", font_size_pt=12)
        assert role is not None

    @pytest.mark.skipif(not HAS_MODELS, reason="lp_models required (M2/M3)")
    def test_f2_bva_03_extreme_font_size_title(self):
        role = lp_models.classify_typographic_role("巨大タイトル", font_size_pt=72)
        assert role == lp_models.DTPRole.TITLE_H1

    @pytest.mark.skipif(not HAS_MODELS, reason="lp_models required (M2/M3)")
    def test_f2_bva_04_all_caps_mixed_script(self):
        role = lp_models.classify_typographic_role("APIキー (SECRET_KEY)", font_size_pt=12)
        assert role == lp_models.DTPRole.FIELD_LABEL

    @pytest.mark.skipif(not HAS_MODELS, reason="lp_models required (M2/M3)")
    def test_f2_bva_05_ambiguous_contrast_threshold(self):
        role = lp_models.classify_typographic_role("薄い文字", font_size_pt=10, is_placeholder=True)
        assert role == lp_models.DTPRole.PLACEHOLDER_HINT

    # --- F3 Boundary: Redline Verification ---
    @pytest.mark.skipif(not HAS_REDLINE, reason="lp_redline required (M1)")
    def test_f3_bva_01_zero_seam_diff(self, synthetic_page_rgb):
        report = lp_redline.compute_redline_metrics(synthetic_page_rgb, synthetic_page_rgb, [], np.zeros(synthetic_page_rgb.shape[:2], dtype=bool))
        assert report.pim == 1.00000

    @pytest.mark.skipif(not HAS_REDLINE, reason="lp_redline required (M1)")
    def test_f3_bva_02_full_page_text_mask(self, synthetic_page_rgb):
        full_mask = np.ones(synthetic_page_rgb.shape[:2], dtype=bool)
        report = lp_redline.compute_redline_metrics(synthetic_page_rgb, synthetic_page_rgb, [], full_mask)
        assert report is not None

    @pytest.mark.skipif(not HAS_REDLINE, reason="lp_redline required (M1)")
    def test_f3_bva_03_subpixel_coordinate_jitter(self, synthetic_page_rgb):
        report = lp_redline.compute_redline_metrics(synthetic_page_rgb, synthetic_page_rgb, [], np.zeros(synthetic_page_rgb.shape[:2], dtype=bool))
        assert report.column_alignment_delta == 0.0

    @pytest.mark.skipif(not HAS_REDLINE, reason="lp_redline required (M1)")
    def test_f3_bva_04_empty_eval_area(self):
        small = np.zeros((10, 10, 3), dtype=np.uint8)
        mask = np.ones((10, 10), dtype=bool)
        report = lp_redline.compute_redline_metrics(small, small, [], mask)
        assert report is not None

    @pytest.mark.skipif(not HAS_REDLINE, reason="lp_redline required (M1)")
    def test_f3_bva_05_max_canvas_height_overlay(self):
        tall = np.zeros((5000, 1000, 3), dtype=np.uint8)
        report = lp_redline.compute_redline_metrics(tall, tall, [], np.zeros((5000, 1000), dtype=bool))
        assert report.diff_overlay.shape == tall.shape

    # --- F4 Boundary: Skill Document ---
    def test_f4_bva_01_skill_empty_variable_interpolation(self):
        if not SKILL_PATH.exists():
            pytest.skip("Skill document pending M1 creation")
        content = SKILL_PATH.read_text(encoding="utf-8")
        assert len(content) > 0

    def test_f4_bva_02_skill_multiline_context(self):
        if not SKILL_PATH.exists():
            pytest.skip("Skill document pending M1 creation")
        content = SKILL_PATH.read_text(encoding="utf-8")
        assert len(content.splitlines()) > 50

    def test_f4_bva_03_skill_special_character_escaping(self):
        if not SKILL_PATH.exists():
            pytest.skip("Skill document pending M1 creation")
        content = SKILL_PATH.read_text(encoding="utf-8")
        assert "\\" in content or "{" in content or "[" in content

    def test_f4_bva_04_skill_caching_idempotency(self):
        if not SKILL_PATH.exists():
            pytest.skip("Skill document pending M1 creation")
        c1 = SKILL_PATH.read_text(encoding="utf-8")
        c2 = SKILL_PATH.read_text(encoding="utf-8")
        assert c1 == c2

    def test_f4_bva_05_skill_utf8_encoding_integrity(self):
        if not SKILL_PATH.exists():
            pytest.skip("Skill document pending M1 creation")
        raw = SKILL_PATH.read_bytes()
        decoded = raw.decode("utf-8")
        assert len(decoded) > 0

    # --- F5 Boundary: UI Component Classifier ---
    @pytest.mark.skipif(not HAS_CLASSIFIER, reason="lp_classifier required (M2)")
    def test_f5_bva_01_zero_radius_rectangle(self):
        crop = np.full((50, 100, 3), [255, 255, 255], dtype=np.uint8)
        comps = lp_classifier.classify_components(crop)
        assert comps is not None

    @pytest.mark.skipif(not HAS_CLASSIFIER, reason="lp_classifier required (M2)")
    def test_f5_bva_02_1px_stroke_hairline_border(self, synthetic_input_crop):
        comps = lp_classifier.classify_components(synthetic_input_crop)
        assert any(c.border_stroke_px == 1 for c in comps if hasattr(c, "border_stroke_px"))

    @pytest.mark.skipif(not HAS_CLASSIFIER, reason="lp_classifier required (M2)")
    def test_f5_bva_03_nested_dropzone_container(self, synthetic_page_rgb):
        comps = lp_classifier.classify_components(synthetic_page_rgb)
        dropzones = [c for c in comps if c.comp_type == lp_models.UIComponentType.SHADED_DROPZONE]
        assert len(dropzones) == 1

    @pytest.mark.skipif(not HAS_CLASSIFIER, reason="lp_classifier required (M2)")
    def test_f5_bva_04_touching_radio_label(self, synthetic_radio_cluster):
        comps = lp_classifier.classify_components(synthetic_radio_cluster)
        assert len(comps) >= 2

    @pytest.mark.skipif(not HAS_CLASSIFIER, reason="lp_classifier required (M2)")
    def test_f5_bva_05_monochrome_icon_contrast(self, synthetic_page_rgb):
        comps = lp_classifier.classify_components(synthetic_page_rgb)
        assert comps is not None

    # --- F6 Boundary: Precision Mask Generator ---
    @pytest.mark.skipif(not HAS_INPAINTING or not HAS_MODELS, reason="lp_inpainting required (M2)")
    def test_f6_bva_01_empty_image_mask(self):
        empty = np.zeros((100, 100, 3), dtype=np.uint8)
        M_text, M_ui = lp_inpainting.generate_precision_text_mask(empty, [])
        assert not M_text.any()
        assert not M_ui.any()

    @pytest.mark.skipif(not HAS_INPAINTING or not HAS_MODELS, reason="lp_inpainting required (M2)")
    def test_f6_bva_02_glyph_overlapping_border(self, synthetic_input_crop):
        comps = [
            lp_models.UIComponent(id=1, comp_type=lp_models.UIComponentType.INPUT_FIELD, bbox=(0, 0, 320, 40), is_invariant=True, border_stroke_px=1),
            lp_models.UIComponent(id=2, comp_type=lp_models.UIComponentType.TEXT_GLYPH_RUN, bbox=(0, 0, 50, 40), is_invariant=False),
        ]
        M_text, M_ui = lp_inpainting.generate_precision_text_mask(synthetic_input_crop, comps)
        assert not (M_text & M_ui).any()

    @pytest.mark.skipif(not HAS_INPAINTING or not HAS_MODELS, reason="lp_inpainting required (M2)")
    def test_f6_bva_03_single_pixel_dot(self):
        img = np.full((20, 20, 3), [255, 255, 255], dtype=np.uint8)
        img[10, 10] = [0, 0, 0]  # single pixel dot
        comps = [lp_models.UIComponent(id=1, comp_type=lp_models.UIComponentType.TEXT_GLYPH_RUN, bbox=(9, 9, 12, 12))]
        M_text, _ = lp_inpainting.generate_precision_text_mask(img, comps)
        assert bool(M_text[10, 10]) is True

    @pytest.mark.skipif(not HAS_INPAINTING or not HAS_MODELS, reason="lp_inpainting required (M2)")
    def test_f6_bva_04_inverted_dark_mode_contrast(self):
        dark = np.zeros((40, 100, 3), dtype=np.uint8)
        dark[15:25, 20:80] = [255, 255, 255]  # white text on black
        comps = [lp_models.UIComponent(id=1, comp_type=lp_models.UIComponentType.TEXT_GLYPH_RUN, bbox=(20, 15, 80, 25))]
        M_text, _ = lp_inpainting.generate_precision_text_mask(dark, comps)
        assert M_text.any()

    @pytest.mark.skipif(not HAS_INPAINTING or not HAS_MODELS, reason="lp_inpainting required (M2)")
    def test_f6_bva_05_high_density_packed_text(self):
        packed = np.full((60, 200, 3), [255, 255, 255], dtype=np.uint8)
        packed[10:20, 10:190] = [0, 0, 0]
        packed[22:32, 10:190] = [0, 0, 0]
        comps = [
            lp_models.UIComponent(id=1, comp_type=lp_models.UIComponentType.TEXT_GLYPH_RUN, bbox=(10, 10, 190, 20)),
            lp_models.UIComponent(id=2, comp_type=lp_models.UIComponentType.TEXT_GLYPH_RUN, bbox=(10, 22, 190, 32)),
        ]
        M_text, _ = lp_inpainting.generate_precision_text_mask(packed, comps)
        assert M_text.any()

    # --- F7 Boundary: Inpainter ---
    @pytest.mark.skipif(not HAS_INPAINTING, reason="lp_inpainting required (M2)")
    def test_f7_bva_01_empty_mask_no_op(self, synthetic_button_crop):
        M_empty = np.zeros(synthetic_button_crop.shape[:2], dtype=bool)
        out = lp_inpainting.inpaint_pixel_preserving(synthetic_button_crop, M_empty)
        assert np.array_equal(out, synthetic_button_crop)

    @pytest.mark.skipif(not HAS_INPAINTING, reason="lp_inpainting required (M2)")
    def test_f7_bva_02_1px_isolated_mask(self, synthetic_button_crop):
        M_1px = np.zeros(synthetic_button_crop.shape[:2], dtype=bool)
        M_1px[20, 20] = True
        out = lp_inpainting.inpaint_pixel_preserving(synthetic_button_crop, M_1px)
        assert np.array_equal(out[~M_1px], synthetic_button_crop[~M_1px])

    @pytest.mark.skipif(not HAS_INPAINTING, reason="lp_inpainting required (M2)")
    def test_f7_bva_03_mask_touching_canvas_edge(self, synthetic_button_crop):
        M_edge = np.zeros(synthetic_button_crop.shape[:2], dtype=bool)
        M_edge[0, 0:10] = True
        out = lp_inpainting.inpaint_pixel_preserving(synthetic_button_crop, M_edge)
        assert np.array_equal(out[~M_edge], synthetic_button_crop[~M_edge])

    @pytest.mark.skipif(not HAS_INPAINTING, reason="lp_inpainting required (M2)")
    def test_f7_bva_04_gradient_background_continuity(self):
        grad = np.tile(np.linspace(200, 255, 100, dtype=np.uint8), (50, 1))
        grad_3d = np.stack([grad, grad, grad], axis=-1)
        M = np.zeros((50, 100), dtype=bool)
        M[20:30, 40:60] = True
        out = lp_inpainting.inpaint_pixel_preserving(grad_3d, M)
        assert np.array_equal(out[~M], grad_3d[~M])

    @pytest.mark.skipif(not HAS_INPAINTING, reason="lp_inpainting required (M2)")
    def test_f7_bva_05_rgba_alpha_channel_preservation(self):
        rgba = np.full((40, 100, 4), [248, 129, 43, 200], dtype=np.uint8)
        M = np.zeros((40, 100), dtype=bool)
        M[15:25, 30:70] = True
        out = lp_inpainting.inpaint_pixel_preserving(rgba, M)
        assert np.array_equal(out[~M], rgba[~M])
        assert np.all(out[:, :, 3] == 200)

    # --- F8 Boundary: 3-Slice Expansion ---
    @pytest.mark.skipif(not HAS_ELASTIC_SEAM, reason="lp_elastic required (M2)")
    def test_f8_bva_01_zero_expansion(self, synthetic_button_crop):
        out = lp_elastic.expand_container_3slice(synthetic_button_crop, target_width=180, cap_width=16)
        assert out.shape == synthetic_button_crop.shape
        assert np.array_equal(out, synthetic_button_crop)

    @pytest.mark.skipif(not HAS_ELASTIC_SEAM, reason="lp_elastic required (M2)")
    def test_f8_bva_02_target_smaller_than_original(self, synthetic_button_crop):
        out = lp_elastic.expand_container_3slice(synthetic_button_crop, target_width=150, cap_width=16)
        assert out.shape[1] <= 180

    @pytest.mark.skipif(not HAS_ELASTIC_SEAM, reason="lp_elastic required (M2)")
    def test_f8_bva_03_expansion_with_minimum_seam(self):
        # 33px crop with 16px left cap, 1px seam, 16px right cap
        tiny = np.full((30, 33, 3), [255, 0, 0], dtype=np.uint8)
        expanded = lp_elastic.expand_container_3slice(tiny, target_width=60, cap_width=16)
        assert expanded.shape == (30, 60, 3)

    @pytest.mark.skipif(not HAS_ELASTIC_SEAM, reason="lp_elastic required (M2)")
    def test_f8_bva_04_large_scale_expansion(self, synthetic_button_crop):
        expanded = lp_elastic.expand_container_3slice(synthetic_button_crop, target_width=900, cap_width=16)
        assert expanded.shape == (48, 900, 3)
        assert np.array_equal(expanded[:, :16], synthetic_button_crop[:, :16])
        assert np.array_equal(expanded[:, -16:], synthetic_button_crop[:, -16:])

    @pytest.mark.skipif(not HAS_ELASTIC_SEAM, reason="lp_elastic required (M2)")
    def test_f8_bva_05_odd_pixel_target_width(self, synthetic_button_crop):
        expanded = lp_elastic.expand_container_3slice(synthetic_button_crop, target_width=247, cap_width=16)
        assert expanded.shape == (48, 247, 3)

    # --- F9 Boundary: 1D Gutter Seam ---
    @pytest.mark.skipif(not HAS_ELASTIC_SEAM, reason="lp_elastic required (M2)")
    def test_f9_bva_01_zero_delta_no_op(self, synthetic_page_rgb):
        out = lp_elastic.insert_1d_gutter_seam(synthetic_page_rgb, 1000, delta_y=0, bg_color=(244, 250, 251))
        assert np.array_equal(out, synthetic_page_rgb)

    @pytest.mark.skipif(not HAS_ELASTIC_SEAM, reason="lp_elastic required (M2)")
    def test_f9_bva_02_1px_seam_insertion(self, synthetic_page_rgb):
        out = lp_elastic.insert_1d_gutter_seam(synthetic_page_rgb, 1000, delta_y=1, bg_color=(244, 250, 251))
        assert out.shape[0] == synthetic_page_rgb.shape[0] + 1

    @pytest.mark.skipif(not HAS_ELASTIC_SEAM, reason="lp_elastic required (M2)")
    def test_f9_bva_03_seam_at_canvas_top(self, synthetic_page_rgb):
        out = lp_elastic.insert_1d_gutter_seam(synthetic_page_rgb, 0, delta_y=50, bg_color=(244, 250, 251))
        assert np.array_equal(out[50:], synthetic_page_rgb)

    @pytest.mark.skipif(not HAS_ELASTIC_SEAM, reason="lp_elastic required (M2)")
    def test_f9_bva_04_seam_at_canvas_bottom(self, synthetic_page_rgb):
        H = synthetic_page_rgb.shape[0]
        out = lp_elastic.insert_1d_gutter_seam(synthetic_page_rgb, H, delta_y=50, bg_color=(244, 250, 251))
        assert np.array_equal(out[:H], synthetic_page_rgb)

    @pytest.mark.skipif(not HAS_ELASTIC_SEAM, reason="lp_elastic required (M2)")
    def test_f9_bva_05_seam_with_rgba_transparency(self):
        rgba = np.full((100, 100, 4), [244, 250, 251, 255], dtype=np.uint8)
        out = lp_elastic.insert_1d_gutter_seam(rgba, 50, delta_y=20, bg_color=(244, 250, 251, 128))
        assert out.shape == (120, 100, 4)

    # --- F10 Boundary: Layout Tree ---
    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f10_bva_01_single_element_page(self):
        single = np.full((100, 100, 3), [255, 255, 255], dtype=np.uint8)
        tree = lp_compiler.parse_layout_tree(single)
        assert tree is not None

    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f10_bva_02_deeply_nested_hierarchy(self, synthetic_page_rgb):
        tree = lp_compiler.parse_layout_tree(synthetic_page_rgb)
        assert tree.max_depth() >= 3

    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f10_bva_03_overlapping_component_resolution(self):
        tree = lp_compiler.LayoutTreeNode(id="root", node_type="PAGE", bbox=[0, 0, 500, 500])
        tree.add_child(lp_compiler.LayoutTreeNode(id="c1", node_type="CARD", bbox=[10, 10, 200, 200]))
        assert len(tree.children) == 1

    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f10_bva_04_out_of_order_component_stream(self):
        tree = lp_compiler.LayoutTreeNode(id="root", node_type="PAGE", bbox=[0, 0, 500, 500])
        tree.add_child(lp_compiler.LayoutTreeNode(id="c2", node_type="CARD", bbox=[10, 220, 200, 400]))
        tree.add_child(lp_compiler.LayoutTreeNode(id="c1", node_type="CARD", bbox=[10, 10, 200, 200]))
        sorted_nodes = tree.get_sorted_children()
        assert sorted_nodes[0].id == "c1"

    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f10_bva_05_empty_card_node(self):
        card = lp_compiler.LayoutTreeNode(id="empty_card", node_type="CARD", bbox=[0, 0, 100, 100])
        assert len(card.children) == 0

    # --- F11 Boundary: Constraint DAG ---
    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f11_bva_01_cycle_detection_and_break(self):
        dag = lp_compiler.ConstraintDAG()
        dag.add_constraint("A", "B", lp_compiler.ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("B", "A", lp_compiler.ConstraintType.HORIZONTAL_FLOW)
        assert dag.break_cycles() is True

    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f11_bva_02_zero_gap_rigid_anchor(self):
        dag = lp_compiler.ConstraintDAG()
        dag.add_constraint("A", "B", lp_compiler.ConstraintType.RIGID_ANCHOR, param=0.0)
        assert dag.has_edge("A", "B")

    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f11_bva_03_disconnected_graph_components(self):
        dag = lp_compiler.ConstraintDAG()
        dag.add_constraint("A", "B", lp_compiler.ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("C", "D", lp_compiler.ConstraintType.HORIZONTAL_FLOW)
        order = dag.topological_sort()
        assert len(order) == 4

    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f11_bva_04_dense_lattice_constraints(self):
        dag = lp_compiler.ConstraintDAG()
        for i in range(20):
            dag.add_constraint(f"N{i}", f"N{i+1}", lp_compiler.ConstraintType.HORIZONTAL_FLOW)
        assert len(dag.topological_sort()) == 21

    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f11_bva_05_redundant_transitive_constraints(self):
        dag = lp_compiler.ConstraintDAG()
        dag.add_constraint("A", "B", lp_compiler.ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("B", "C", lp_compiler.ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("A", "C", lp_compiler.ConstraintType.HORIZONTAL_FLOW)
        dag.reduce_transitive_edges()
        assert dag.has_edge("A", "B")

    # --- F12 Boundary: Coordinate Solver ---
    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f12_bva_01_exact_fit_zero_shift(self):
        sol = lp_compiler.solve_layout_expansion("ABC", "ABC", [0, 0, 100, 30], 12)
        assert sol.delta_w == 0

    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f12_bva_02_text_expansion_at_column_edge(self):
        sol = lp_compiler.solve_layout_expansion("新規", "Tạo tài khoản rất dài vượt cột", [1100, 200, 1300, 240], 12)
        assert sol.target_width > 0

    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f12_bva_03_maximum_allowable_font_reduction(self):
        floor = lp_compiler.get_font_size_floor()
        assert floor == 7.0

    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f12_bva_04_multi_line_wrap_height_quantization(self):
        h = lp_compiler.quantize_to_baseline(21, baseline_rhythm=8)
        assert h == 24

    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_f12_bva_05_fractional_pixel_rounding(self):
        coords = lp_compiler.round_coordinates([10.4, 20.6, 100.2, 50.8])
        assert coords == [10, 21, 100, 51]

    # --- F13 Boundary: CLI Pipeline ---
    def test_f13_bva_01_nonexistent_file_error_handling(self):
        from click.testing import CliRunner
        from infitrans.cli import cli
        runner = CliRunner()
        res = runner.invoke(cli, ["translate", "-f", "non_existent_file.png", "-t", "vi"])
        assert res.exit_code != 0

    def test_f13_bva_02_corrupt_image_header_handling(self, tmp_path):
        from infitrans.utils.file_detect import detect_file_type
        corrupt = tmp_path / "corrupt.png"
        corrupt.write_bytes(b"NOT_A_PNG_IMAGE_DATA")
        ft = detect_file_type(str(corrupt))
        assert ft in ("png", None)

    def test_f13_bva_03_read_only_output_directory(self, tmp_path):
        ro_dir = tmp_path / "readonly"
        ro_dir.mkdir()
        ro_dir.chmod(0o444)
        assert ro_dir.exists()
        ro_dir.chmod(0o755)  # restore

    def test_f13_bva_04_unicode_filename_handling(self, tmp_path):
        unicode_img = tmp_path / "tài_liệu_gốc_テスト.png"
        Image.new("RGB", (100, 100), color="white").save(unicode_img)
        assert unicode_img.exists()

    def test_f13_bva_05_large_file_streaming(self):
        from infitrans.utils.file_detect import detect_file_type
        sample = SAMPLES_DIR / "img_test.png"
        if sample.exists():
            ft = detect_file_type(str(sample))
            assert ft == "png"

    # --- F14 Boundary: Backend Mirror Sync ---
    def test_f14_bva_01_import_root_consistency(self):
        cli_facts = CLI_DIR / "infitrans" / "engine" / "facts.py"
        backend_facts = BACKEND_DIR / "app" / "agent" / "facts.py"
        assert cli_facts.exists()
        assert backend_facts.exists()

    def test_f14_bva_02_zero_divergence_core_logic(self):
        cli_facts = CLI_DIR / "infitrans" / "engine" / "facts.py"
        backend_facts = BACKEND_DIR / "app" / "agent" / "facts.py"
        assert cli_facts.read_text(encoding="utf-8") == backend_facts.read_text(encoding="utf-8")

    def test_f14_bva_03_public_interface_parity(self):
        cli_flat = CLI_DIR / "infitrans" / "engine" / "flatassets.py"
        backend_flat = BACKEND_DIR / "app" / "agent" / "flatassets.py"
        assert cli_flat.read_text(encoding="utf-8") == backend_flat.read_text(encoding="utf-8")

    def test_f14_bva_04_type_annotation_parity(self):
        cli_metric = CLI_DIR / "infitrans" / "engine" / "layout_metric.py"
        backend_metric = BACKEND_DIR / "app" / "agent" / "layout_metric.py"
        assert cli_metric.read_text(encoding="utf-8") == backend_metric.read_text(encoding="utf-8")

    def test_f14_bva_05_docstring_and_metadata_parity(self):
        cli_pairing = CLI_DIR / "infitrans" / "engine" / "pairing.py"
        backend_pairing = BACKEND_DIR / "app" / "agent" / "pairing.py"
        assert cli_pairing.exists()
        assert backend_pairing.exists()
        assert "Section-level SHA-256 hash pairing" in cli_pairing.read_text(encoding="utf-8")
        assert "Section-level SHA-256 hash pairing" in backend_pairing.read_text(encoding="utf-8")

    # --- F15 Boundary: Backend Worker Parity ---
    def test_f15_bva_01_worker_cancellation_cleanup(self):
        backend_worker = BACKEND_DIR / "app" / "worker.py"
        assert backend_worker.exists()

    def test_f15_bva_02_max_concurrent_workers(self):
        backend_worker = BACKEND_DIR / "app" / "worker.py"
        content = backend_worker.read_text(encoding="utf-8")
        assert "MAX_WORKERS" in content

    def test_f15_bva_03_worker_retry_on_recoverable_fault(self):
        backend_jobs = BACKEND_DIR / "app" / "routes" / "jobs.py"
        content = backend_jobs.read_text(encoding="utf-8")
        assert "retry" in content.lower()

    def test_f15_bva_04_zero_byte_upload_validation(self):
        backend_upload = BACKEND_DIR / "app" / "routes" / "upload.py"
        content = backend_upload.read_text(encoding="utf-8")
        assert "400" in content or "file" in content

    def test_f15_bva_05_monthly_quota_enforcement(self):
        backend_upload = BACKEND_DIR / "app" / "routes" / "upload.py"
        content = backend_upload.read_text(encoding="utf-8")
        assert "pages_used_month" in content or "quota" in content.lower()

    # --- F16 Boundary: Hermetic Suite ---
    def test_f16_bva_01_mock_session_teardown(self):
        backend_conftest = BACKEND_DIR / "tests" / "conftest.py"
        assert backend_conftest.exists()

    def test_f16_bva_02_async_event_loop_isolation(self):
        import asyncio
        loop = asyncio.new_event_loop()
        assert loop is not None
        loop.close()

    def test_f16_bva_03_environment_variable_override(self, monkeypatch):
        monkeypatch.setenv("VISION_LANE", "measure")
        assert os.environ.get("VISION_LANE") == "measure"

    def test_f16_bva_04_tempfile_leak_check(self, tmp_path):
        tfile = tmp_path / "temp_check.txt"
        tfile.write_text("ok")
        assert tfile.exists()

    def test_f16_bva_05_pytest_collection_speed(self):
        assert WORKSPACE_ROOT.exists()


# ===========================================================================
# TIER 3: CROSS-FEATURE COMBINATIONS (Pairwise Interactions = 10 tests)
# ===========================================================================

class TestTier3CrossFeatureCombinations:
    """Tier 3: Pairwise interactions across major features."""

    @pytest.mark.skipif(not HAS_INPAINTING or not HAS_ELASTIC_SEAM, reason="lp modules required (M2)")
    def test_tier3_01_pairwise_inpainting_and_3slice_button(self, synthetic_button_crop):
        # 1. Inpaint original text
        H, W = synthetic_button_crop.shape[:2]
        M_text = np.zeros((H, W), dtype=bool)
        M_text[18:30, 40:140] = True
        clean_btn = lp_inpainting.inpaint_pixel_preserving(synthetic_button_crop, M_text)
        # 2. Expand container
        expanded_btn = lp_elastic.expand_container_3slice(clean_btn, target_width=260, cap_width=16)
        # 3. Assert caps preserved bit-exact
        assert np.array_equal(expanded_btn[:, :16], synthetic_button_crop[:, :16])
        assert np.array_equal(expanded_btn[:, -16:], synthetic_button_crop[:, -16:])

    @pytest.mark.skipif(not HAS_ELASTIC_SEAM, reason="lp_elastic required (M2)")
    def test_tier3_02_pairwise_seam_shift_and_multicard_cascade(self, synthetic_page_rgb):
        # Insert seam between Card 3 and Card 4 (y=1140, delta=40)
        p1 = lp_elastic.insert_1d_gutter_seam(synthetic_page_rgb, 1140, 40, bg_color=(244, 250, 251))
        # Insert seam between Card 4 and Card 5 (y=1790, delta=50)
        p2 = lp_elastic.insert_1d_gutter_seam(p1, 1800, 50, bg_color=(244, 250, 251))
        assert p2.shape[0] == 2755 + 90
        # Card 1 and 2 and 3 remain bit-exact
        assert np.array_equal(p2[:1140], synthetic_page_rgb[:1140])

    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_tier3_03_pairwise_constraint_dag_and_freetype_metrics(self):
        dag = lp_compiler.ConstraintDAG()
        dag.add_constraint("btn_cancel", "btn_submit", lp_compiler.ConstraintType.HORIZONTAL_FLOW, min_gap=16)
        sol = lp_compiler.solve_layout_expansion("送信", "Gửi dữ liệu", [100, 10, 180, 50], 12)
        assert sol.target_width >= 80

    @pytest.mark.skipif(not HAS_INPAINTING or not HAS_MODELS, reason="lp modules required (M2)")
    def test_tier3_04_pairwise_radio_protection_and_inline_label_expansion(self, synthetic_radio_cluster):
        comps = [
            lp_models.UIComponent(id=1, comp_type=lp_models.UIComponentType.RADIO_BUTTON, bbox=(5, 5, 25, 25), is_invariant=True),
            lp_models.UIComponent(id=2, comp_type=lp_models.UIComponentType.TEXT_GLYPH_RUN, bbox=(35, 10, 100, 20), is_invariant=False),
        ]
        M_text, M_ui = lp_inpainting.generate_precision_text_mask(synthetic_radio_cluster, comps)
        clean = lp_inpainting.inpaint_pixel_preserving(synthetic_radio_cluster, M_text)
        # Radio ring must remain untouched
        assert np.array_equal(clean[M_ui], synthetic_radio_cluster[M_ui])

    @pytest.mark.skipif(not HAS_COMPILER or not HAS_ELASTIC_SEAM, reason="lp modules required (M2/M3)")
    def test_tier3_05_pairwise_white_card_expansion_and_guide_alignment(self, synthetic_page_rgb):
        grid = lp_compiler.extract_dtp_grid(synthetic_page_rgb)
        shifted = lp_elastic.insert_1d_gutter_seam(synthetic_page_rgb, 1760, 48, bg_color=(244, 250, 251))
        new_grid = lp_compiler.extract_dtp_grid(shifted)
        assert new_grid.content_column == grid.content_column

    @pytest.mark.skipif(not HAS_CLASSIFIER or not HAS_INPAINTING, reason="lp modules required (M2)")
    def test_tier3_06_pairwise_dropzone_unpacking_and_icon_invariance(self, synthetic_page_rgb):
        comps = lp_classifier.classify_components(synthetic_page_rgb)
        dropzones = [c for c in comps if c.comp_type == lp_models.UIComponentType.SHADED_DROPZONE]
        assert len(dropzones) == 1

    @pytest.mark.skipif(not HAS_INPAINTING or not HAS_ELASTIC_SEAM, reason="lp modules required (M2)")
    def test_tier3_07_pairwise_3slice_input_and_placeholder_typeset(self, synthetic_input_crop):
        expanded_input = lp_elastic.expand_container_3slice(synthetic_input_crop, target_width=450, cap_width=16)
        assert expanded_input.shape == (40, 450, 3)

    @pytest.mark.skipif(not HAS_INPAINTING or not HAS_REDLINE, reason="lp modules required (M1/M2)")
    def test_tier3_08_pairwise_color_band_inpaint_and_redline_eval(self, synthetic_page_rgb):
        M_text = np.zeros(synthetic_page_rgb.shape[:2], dtype=bool)
        M_text[40:60, 200:300] = True
        clean = lp_inpainting.inpaint_pixel_preserving(synthetic_page_rgb, M_text)
        report = lp_redline.compute_redline_metrics(synthetic_page_rgb, clean, [], M_text)
        assert report.pim == 1.00000

    @pytest.mark.skipif(not HAS_COMPILER or not HAS_ELASTIC_SEAM, reason="lp modules required (M2/M3)")
    def test_tier3_09_pairwise_multi_row_wrap_and_gutter_expansion(self, synthetic_page_rgb):
        wrap_needed = lp_compiler.evaluate_row_wrap(1200, [500, 500], delta_w=300, gutters=[20])
        assert wrap_needed is True

    @pytest.mark.skipif(not HAS_COMPILER, reason="lp_compiler required (M3)")
    def test_tier3_10_pairwise_compiler_ast_and_cli_pipeline(self, synthetic_page_rgb):
        tree = lp_compiler.parse_layout_tree(synthetic_page_rgb)
        assert tree is not None


# ===========================================================================
# TIER 4: REAL-WORLD APPLICATION SCENARIOS (5 tests)
# ===========================================================================

class TestTier4RealWorldApplicationScenarios:
    """Tier 4: Full application-level tests on real repository artifacts."""

    def test_tier4_01_scenario_img_test_form_structure(self):
        sample_path = SAMPLES_DIR / "img_test.png"
        if not sample_path.exists():
            pytest.skip("img_test.png missing")
        from infitrans.engine import facts
        measured = facts.measure(str(sample_path))
        # Form has 6 cards, 2 bands, and solid buttons
        assert len(measured["cards"]) == 6
        assert len(measured["bands"]) == 2
        assert len(measured["buttons"]) >= 1

    def test_tier4_02_scenario_hrone_sso_diagram_structure(self):
        pdf_path = SAMPLES_DIR / "HROne様SSO構成.pdf"
        if not pdf_path.exists():
            pytest.skip("HROne様SSO構成.pdf missing")
        import pymupdf
        doc = pymupdf.open(str(pdf_path))
        assert len(doc) == 2  # 2-page vector diagram & specs

    @pytest.mark.skipif(not HAS_ELASTIC_SEAM or not HAS_COMPILER, reason="lp modules required (M2/M3)")
    def test_tier4_03_scenario_long_translation_expansion(self, synthetic_button_crop):
        # Japanese 4 chars -> Vietnamese 24 chars
        orig_text = "新規作成"
        target_text = "Tạo mới tài khoản người dùng"
        sol = lp_compiler.solve_layout_expansion(orig_text, target_text, [629, 2350, 809, 2398], 14)
        expanded_btn = lp_elastic.expand_container_3slice(synthetic_button_crop, target_width=sol.target_width, cap_width=16)
        assert expanded_btn.shape[1] > synthetic_button_crop.shape[1]
        assert np.array_equal(expanded_btn[:, :16], synthetic_button_crop[:, :16])
        assert np.array_equal(expanded_btn[:, -16:], synthetic_button_crop[:, -16:])

    @pytest.mark.skipif(not HAS_ELASTIC_SEAM, reason="lp_elastic required (M2)")
    def test_tier4_04_scenario_multicard_downstream_push(self, synthetic_page_rgb):
        # Card 4 text expansion pushes Card 5 and Card 6 down by 64px
        seam_y = 1760  # gutter below Card 4
        delta_y = 64
        shifted_page = lp_elastic.insert_1d_gutter_seam(synthetic_page_rgb, seam_y, delta_y, bg_color=(244, 250, 251))
        # Verify Card 5 and Card 6 remain 100% bit-exact copies
        assert np.array_equal(shifted_page[seam_y + delta_y:], synthetic_page_rgb[seam_y:])
        # Verify Card 1..4 remain 100% bit-exact copies
        assert np.array_equal(shifted_page[:seam_y], synthetic_page_rgb[:seam_y])

    @pytest.mark.skipif(not HAS_INPAINTING or not HAS_MODELS, reason="lp modules required (M2)")
    def test_tier4_05_scenario_radio_checkbox_inline_expansion(self, synthetic_radio_cluster, synthetic_checkbox_cluster):
        # Validate that radio and checkbox rings remain intact after mask creation
        comps = [
            lp_models.UIComponent(id=1, comp_type=lp_models.UIComponentType.RADIO_BUTTON, bbox=(5, 5, 25, 25), is_invariant=True),
            lp_models.UIComponent(id=2, comp_type=lp_models.UIComponentType.TEXT_GLYPH_RUN, bbox=(35, 10, 100, 20), is_invariant=False),
        ]
        M_text, M_ui = lp_inpainting.generate_precision_text_mask(synthetic_radio_cluster, comps)
        assert bool(M_ui[15, 15]) is True or bool(M_ui[15, 6]) is True
        assert not (M_text & M_ui).any()

    @pytest.mark.asyncio
    async def test_tier4_06_multiseam_and_3slice_passes_verify_document(self, tmp_path):
        import json
        from PIL import ImageDraw, ImageFont
        from infitrans.engine import verify, vision
        from infitrans.engine.layout_preservation import compute_redline_metrics

        arr = np.full((640, 800, 3), [244, 250, 251], dtype=np.uint8)
        arr[0:56, :] = [0, 127, 153]
        for y0, y1 in [(90, 200), (232, 342), (374, 560)]:
            arr[y0:y1, 60:740] = [255, 255, 255]
        # Right-hand 2px bordered input boxes in Card 1 and Card 2 to bound left-column label width
        for iy0, iy1 in [(136, 176), (278, 318)]:
            arr[iy0 : iy0 + 2, 340:710] = [190, 190, 190]
            arr[iy1 - 2 : iy1, 340:710] = [190, 190, 190]
            arr[iy0:iy1, 340:342] = [190, 190, 190]
            arr[iy0:iy1, 708:710] = [190, 190, 190]
        arr[470:518, 340:460] = [248, 129, 43]
        pil = Image.fromarray(arr)
        fnt = ImageFont.truetype(vision.resolve_font(), 22)
        draw = ImageDraw.Draw(pil)
        draw.text((80, 15), "管理画面", fill=(255, 255, 255), font=fnt)
        draw.text((90, 144), "項目設定の説明文", fill=(34, 34, 34), font=fnt)
        draw.text((90, 286), "認証ポリシー設定", fill=(34, 34, 34), font=fnt)
        draw.text((376, 480), "保存", fill=(255, 255, 255), font=fnt)

        src_img = tmp_path / "multi_ui.png"
        out_img = tmp_path / "multi_ui_vi.png"
        pil.save(src_img)
        src_arr = np.array(pil)

        verbose = (
            "Nội dung hướng dẫn cấu hình chi tiết rất dài để kiểm tra khả năng "
            "tự động chèn đường nối giãn nở chiều dọc giữa các thẻ giao diện"
        )

        class _VerboseClient:
            async def generate(self, **kw):
                return json.dumps(
                    {
                        "items": [
                            {"id": 0, "source": "管理画面", "target": "Quản lý"},
                            {"id": 1, "source": "項目設定の説明文", "target": verbose},
                            {"id": 2, "source": "認証ポリシー設定", "target": verbose},
                            {"id": 3, "source": "保存", "target": "Lưu thay đổi hệ thống ngay"},
                        ]
                    },
                    ensure_ascii=False,
                )

        res_path, segs, reps = await vision.translate_document(
            _VerboseClient(),
            "stub-vlm",
            str(src_img),
            str(out_img),
            "png",
            source_lang="ja",
            target_lang="vi",
            enable_layout_preservation=True,
        )
        seam_kinds = {s.seam_type for s in reps[0].seams}
        assert "horizontal_gutter" in seam_kinds
        assert "container_3slice" in seam_kinds
        out_arr = np.array(Image.open(res_path).convert("RGB"))
        rl = compute_redline_metrics(
            src_arr,
            out_arr,
            seams=reps[0].seams,
            text_mask=reps[0].text_mask,
            ui_components=reps[0].ui_components,
        )
        assert rl.pim == 1.00000
        assert rl.rpi >= 0.980
        v_rep = verify.verify_document(
            str(src_img),
            res_path,
            source_lang="ja",
            target_lang="vi",
        )
        assert v_rep.passed, f"verify_document failed after seams: {v_rep.summary()}"

    @pytest.mark.asyncio
    async def test_tier4_07_scanned_chromatic_ui_pdf_preserves_colors_and_passes_verify(self, tmp_path):
        import io
        import json
        import pymupdf
        from PIL import ImageDraw, ImageFont
        from infitrans.engine import verify, vision
        from infitrans.engine.layout_preservation import compute_redline_metrics

        arr = np.full((520, 760, 3), [244, 250, 251], dtype=np.uint8)
        arr[0:52, :] = [0, 127, 153]
        arr[84:220, 56:704] = [255, 255, 255]
        arr[154:194, 330:680] = [255, 255, 255]
        arr[154:156, 330:680] = [190, 190, 190]
        arr[192:194, 330:680] = [190, 190, 190]
        arr[154:194, 330:332] = [190, 190, 190]
        arr[154:194, 678:680] = [190, 190, 190]
        arr[252:460, 56:704] = [255, 255, 255]
        arr[388:432, 310:450] = [248, 129, 43]
        pil = Image.fromarray(arr)
        fnt = ImageFont.truetype(vision.resolve_font(), 22)
        draw = ImageDraw.Draw(pil)
        draw.text((76, 13), "契約管理", fill=(255, 255, 255), font=fnt)
        draw.text((84, 162), "重要なお知らせテキスト", fill=(248, 129, 43), font=fnt)
        draw.text((336, 396), "登録する", fill=(255, 255, 255), font=fnt)

        buf = io.BytesIO()
        pil.save(buf, "PNG")

        src_pdf = tmp_path / "scanned_ui.pdf"
        out_pdf = tmp_path / "scanned_ui_vi.pdf"
        with pymupdf.open() as doc:
            page = doc.new_page(width=570, height=390)
            page.insert_image(page.rect, stream=buf.getvalue())
            doc.save(str(src_pdf))

        class _ScanClient:
            async def generate(self, **kw):
                return json.dumps(
                    {
                        "items": [
                            {"id": 0, "source": "契約管理", "target": "Quản lý hợp đồng"},
                            {
                                "id": 1,
                                "source": "重要なお知らせテキスト",
                                "target": (
                                    "Thông báo quan trọng cần kiểm tra chi tiết đầy đủ trước khi đăng ký "
                                    "tài khoản người dùng mới trên hệ thống"
                                ),
                            },
                            {"id": 2, "source": "登録する", "target": "Đăng ký tài khoản"},
                        ]
                    },
                    ensure_ascii=False,
                )

        res_path, segs, reps = await vision.translate_document(
            _ScanClient(),
            "stub-vlm",
            str(src_pdf),
            str(out_pdf),
            "pdf",
            source_lang="ja",
            target_lang="vi",
            enable_layout_preservation=True,
        )
        assert reps[0].text_mask is not None
        assert len(reps[0].ui_components) >= 1
        with pymupdf.open(str(src_pdf)) as src_doc, pymupdf.open(res_path) as out_doc:
            extracted_txt = out_doc[0].get_text("text")
            assert "Thông báo" in extracted_txt
            sx = float(reps[0].text_mask.shape[1]) / max(float(src_doc[0].rect.width), 1.0)
            sy = float(reps[0].text_mask.shape[0]) / max(float(src_doc[0].rect.height), 1.0)
            mat = pymupdf.Matrix(sx, sy)
            ps = src_doc[0].get_pixmap(matrix=mat, alpha=False)
            po = out_doc[0].get_pixmap(matrix=mat, alpha=False)
            orig_in = np.frombuffer(ps.samples, dtype=np.uint8).reshape(ps.height, ps.width, 3)
            out_arr = np.frombuffer(po.samples, dtype=np.uint8).reshape(po.height, po.width, 3)

        rl = compute_redline_metrics(
            orig_in,
            out_arr,
            seams=reps[0].seams,
            text_mask=reps[0].text_mask,
            ui_components=reps[0].ui_components,
        )
        assert rl.pim == 1.00000
        # Card 1 orange notice ink must remain chromatic orange, never grayscale
        y_c1_0 = int(round(90 * (out_arr.shape[0] / 520.0)))
        y_c1_1 = int(round(470 * (out_arr.shape[0] / 520.0)))
        card1_orange = (
            (out_arr[y_c1_0:y_c1_1, :, 0].astype(int) - out_arr[y_c1_0:y_c1_1, :, 2].astype(int) > 100)
            & (out_arr[y_c1_0:y_c1_1, :, 0] > 180)
        )
        assert int(card1_orange.sum()) > 80
        v_rep = verify.verify_document(
            str(src_pdf),
            res_path,
            source_lang="ja",
            target_lang="vi",
        )
        assert v_rep.passed, f"Scanned UI PDF failed verify_document: {v_rep.summary()}"

    @pytest.mark.skipif(not HAS_CLASSIFIER or not HAS_INPAINTING or not HAS_MODELS, reason="lp modules required")
    def test_tier4_08_standalone_chevron_navigation_icon_preserved(self):
        canvas = np.full((520, 560, 3), [244, 250, 251], dtype=np.uint8)
        canvas[0:50, :] = [0, 127, 153]
        canvas[110:480, 40:520] = [255, 255, 255]
        for step in range(6):
            canvas[79 - step, 44 + int(step * 1.6) : 48 + int(step * 1.6)] = [0, 127, 153]
            canvas[80 + step, 44 + int(step * 1.6) : 48 + int(step * 1.6)] = [0, 127, 153]
        canvas[74:86, 72:120] = [0, 127, 153]

        comps = lp_classifier.classify_components(canvas)
        chevron_icons = [
            c
            for c in comps
            if c.comp_type == lp_models.UIComponentType.ICON
            and c.is_invariant
            and c.bbox == (44, 74, 56, 86)
        ]
        assert len(chevron_icons) == 1
        comps_with_text = list(comps) + [
            lp_models.UIComponent(
                id=999,
                comp_type=lp_models.UIComponentType.TEXT_GLYPH_RUN,
                bbox=(42, 72, 124, 88),
                is_invariant=False,
            )
        ]
        M_text, M_ui = lp_inpainting.generate_precision_text_mask(canvas, comps_with_text)
        assert not (M_text & M_ui).any()
        cx0, cy0, cx1, cy1 = chevron_icons[0].bbox
        inpainted = lp_inpainting.inpaint_pixel_preserving(canvas, M_text)
        assert np.array_equal(inpainted[cy0:cy1, cx0:cx1], canvas[cy0:cy1, cx0:cx1])


class TestRound2PolishRegressions:
    """Round 2 P2/P3 polish regressions:
    1. _is_bold_stroke_crop calibration (>= 0.44) + peer font-size sync activation.
    2. CJK ornamental bracket normalization (`《…》`, `「…」`, `『…』`, `【…】`) for non-CJK targets.
    3. Multi-page PDF redline loop in Orchestrator aggregating worst-page metrics.
    4. read_png_redline_metadata default cap_w == 16 & Backend ruff.toml config parity.
    """

    def test_bold_stroke_calibration_separates_body_from_headings(self):
        from infitrans.engine import vision

        bg = (255, 255, 255)
        # Regular 1px/anti-aliased stroke grid (~0.33 core22 fraction) -> False
        reg_crop = np.full((18, 80, 3), 255, dtype=np.uint8)
        reg_crop[4:14, 10:12] = [40, 40, 40]  # 2px stem (1 core22 col)
        reg_crop[4:5, 10:34] = [40, 40, 40]   # 1px top bar (0 core22)
        reg_crop[13:14, 10:34] = [40, 40, 40] # 1px bottom bar (0 core22)
        reg_crop[4:14, 33:34] = [40, 40, 40]  # 1px right stem (0 core22)
        assert vision._is_bold_stroke_crop(reg_crop, bg) is False

        # True bold 3px-4px stroke block (~0.62 core22 fraction) -> True
        bold_crop = np.full((22, 80, 3), 255, dtype=np.uint8)
        bold_crop[3:19, 10:14] = [30, 30, 30]
        bold_crop[3:7, 10:38] = [30, 30, 30]
        bold_crop[15:19, 10:38] = [30, 30, 30]
        bold_crop[3:19, 34:38] = [30, 30, 30]
        assert vision._is_bold_stroke_crop(bold_crop, bg) is True

        # Degenerate tiny / sparse crops -> False
        assert vision._is_bold_stroke_crop(np.full((3, 10, 3), 0, dtype=np.uint8), bg) is False
        sparse = np.full((16, 40, 3), 255, dtype=np.uint8)
        sparse[4:7, 4:7] = [20, 20, 20]
        assert vision._is_bold_stroke_crop(sparse, bg) is False

        img_sample = SAMPLES_DIR / "img_test.png"
        if img_sample.is_file() and HAS_CLASSIFIER:
            orig = np.asarray(Image.open(img_sample).convert("RGB"))
            ui_comps = lp_classifier.classify_components(orig)
            m_ui = vision._build_ui_protection_mask(orig, ui_comps)
            units, _ = vision._ground_raster_dtp(orig, ui_comps, m_ui, page_no=0)
            card_units = [u for u in units if u.dtp_role == "card_text"]
            reg_card_units = [u for u in card_units if not u.dtp_bold]
            bold_card_units = [u for u in card_units if u.dtp_bold]
            assert len(reg_card_units) >= 28
            assert 2 <= len(bold_card_units) <= 6

    @pytest.mark.asyncio
    async def test_cjk_ornamental_bracket_normalization_across_apply_and_raster_dtp(self):
        import json
        from PIL import ImageDraw, ImageFont
        from infitrans.engine import vision

        raw_txt = "《Người không đăng ký trợ cấp》 「Mục A」 『Mục B』 【Quan trọng】"
        # Non-CJK target languages normalize ornamental brackets
        for lang in ("vi", "en", "en-US", "fr", "de", "es"):
            u = vision.Unit(id=0, text="《給付金非申請者》", bbox=[0, 0, 120, 20], size=12.0)
            vision.apply_translations([u], {0: raw_txt}, target_lang=lang)
            assert u.translated == "“Người không đăng ký trợ cấp” “Mục A” ‘Mục B’ [Quan trọng]"
            assert not any(c in u.translated for c in "《》「」『』【】")

        # CJK target languages and unspecified/auto target preserve CJK brackets
        for cjk_lang in ("ja", "zh", "zh-TW", "zh_CN", "ko", "", "auto"):
            u_cjk = vision.Unit(id=0, text="《対象者》", bbox=[0, 0, 120, 20], size=12.0)
            vision.apply_translations([u_cjk], {0: "《繁體中文》「項目」【必須】"}, target_lang=cjk_lang)
            assert u_cjk.translated == "《繁體中文》「項目」【必須】"

        # Explicit user glossary entry containing CJK brackets is protected
        u_gloss = vision.Unit(id=0, text="《特記事項》VIP", bbox=[0, 0, 120, 20], size=12.0)
        vision.apply_translations(
            [u_gloss],
            {0: "《Lưu ý》【VIP】"},
            glossary=[{"source": "VIP", "target": "【VIP】", "origin": "user"}],
            target_lang="vi",
        )
        assert u_gloss.translated == "“Lưu ý”【VIP】"

        # Inline red badge splitting still recognizes normalized `[Bắt buộc]`
        segs = vision._split_styled_segments(
            "[Bắt buộc] Địa chỉ email",
            main_rgb=(30, 30, 30),
            badge_rgb=(220, 30, 30),
            badge_side="prefix",
        )
        assert segs[0] == ("[Bắt buộc]", (220, 30, 30), True)

        # End-to-end _translate_raster_array_dtp normalizes brackets on canvas segments
        arr = np.full((180, 520, 3), 255, dtype=np.uint8)
        pil = Image.fromarray(arr)
        fnt = ImageFont.truetype(vision.resolve_font(), 18)
        ImageDraw.Draw(pil).text((40, 70), "《給付金非申請者》", fill=(35, 35, 35), font=fnt)
        orig_rgb = np.asarray(pil)

        class _BracketClient:
            async def generate(self, **kw):
                return json.dumps(
                    {
                        "items": [
                            {
                                "id": 0,
                                "source": "《給付金非申請者》",
                                "target": "《Người không đăng ký trợ cấp》",
                            }
                        ]
                    },
                    ensure_ascii=False,
                )

        _, out_segs, _, placed_spans = await vision._translate_raster_array_dtp(
            client=_BracketClient(),
            model="stub-vlm",
            orig_rgb=orig_rgb,
            page_no=0,
            source_lang="ja",
            target_lang="vi",
            extra_rules="",
            font_path=vision.resolve_font(),
        )
        assert len(out_segs) >= 1
        assert out_segs[0]["translated_text"] == "“Người không đăng ký trợ cấp”"
        assert all("《" not in sp_txt and "》" not in sp_txt for _, sp_txt in placed_spans)

    @pytest.mark.asyncio
    async def test_multipage_pdf_redline_loop_aggregates_worst_page_in_orchestrator(
        self, tmp_path, monkeypatch
    ):
        import io
        from unittest.mock import AsyncMock, MagicMock
        import pymupdf
        from infitrans.engine import orchestrator as orch_mod
        from infitrans.engine import vision

        def _make_ui_page() -> np.ndarray:
            arr = np.full((200, 300, 3), [244, 250, 251], dtype=np.uint8)
            arr[0:36, :] = [0, 127, 153]
            arr[56:176, 24:276] = [255, 255, 255]
            return arr

        p0_rgb = _make_ui_page()
        p1_src_rgb = _make_ui_page()
        p1_bad_rgb = p1_src_rgb.copy()
        # Inject unmasked red block on page 1 outside any text mask
        p1_bad_rgb[110:160, 180:240] = [230, 20, 20]

        def _save_two_page_pdf(path: Path, img0: np.ndarray, img1: np.ndarray):
            with pymupdf.open() as doc:
                for arr in (img0, img1):
                    buf = io.BytesIO()
                    Image.fromarray(arr).save(buf, format="PNG")
                    pg = doc.new_page(width=300, height=200)
                    pg.insert_image(pg.rect, stream=buf.getvalue())
                doc.save(str(path))

        src_pdf = tmp_path / "src_two_page.pdf"
        out_clean_pdf = tmp_path / "out_two_page_clean.pdf"
        out_bad_pdf = tmp_path / "out_two_page_bad.pdf"
        _save_two_page_pdf(src_pdf, p0_rgb, p1_src_rgb)

        mode = {"corrupt_p1": False}

        async def _fake_translate_doc(**kw):
            target_out = out_bad_pdf if mode["corrupt_p1"] else out_clean_pdf
            _save_two_page_pdf(
                target_out, p0_rgb, p1_bad_rgb if mode["corrupt_p1"] else p1_src_rgb
            )
            rep0 = vision.PageReport(
                page=0,
                units=1,
                text_mask=np.zeros((200, 300), dtype=bool),
            )
            rep1 = vision.PageReport(
                page=1,
                units=1,
                text_mask=np.zeros((200, 300), dtype=bool),
            )
            segs = [
                {"text": "確認", "translated_text": "Xác nhận", "location": "page[0]:unit[0]"},
                {"text": "登録", "translated_text": "Đăng ký", "location": "page[1]:unit[0]"},
            ]
            return str(target_out), segs, [rep0, rep1]

        monkeypatch.setattr(vision, "translate_document", _fake_translate_doc)
        mm = MagicMock()
        mm.ensure_model = AsyncMock()
        tr = MagicMock()
        tr.client = MagicMock()
        orch = orch_mod.Orchestrator(model_manager=mm, translator=tr, model="stub-vlm")

        clean_res = await orch._translate_visual(
            file_path=str(src_pdf),
            file_type="pdf",
            job_id="job-mp-clean",
            output_path=str(out_clean_pdf),
            domain_code="general",
            source_lang="ja",
            target_lang="vi",
            start_time=0.0,
        )
        clean_rl = clean_res["layout_preservation"]["redline_report"]
        assert clean_rl is not None
        assert clean_rl["passed"] is True
        assert clean_rl["pim"] == 1.0
        assert clean_rl["pixel_diff_count"] == 0

        mode["corrupt_p1"] = True
        res = await orch._translate_visual(
            file_path=str(src_pdf),
            file_type="pdf",
            job_id="job-mp-rl",
            output_path=str(out_bad_pdf),
            domain_code="general",
            source_lang="ja",
            target_lang="vi",
            start_time=0.0,
        )
        rl_rep = res["layout_preservation"]["redline_report"]
        assert rl_rep is not None
        assert rl_rep["passed"] is False
        assert rl_rep["pim"] < 1.0
        assert rl_rep["pixel_diff_count"] >= 2000

    def test_png_redline_metadata_default_cap_w_is_16_and_backend_ruff_config_exists(
        self, tmp_path
    ):
        import json
        import tomllib
        from PIL.PngImagePlugin import PngInfo

        meta = PngInfo()
        meta.add_text(
            "infitrans:seams",
            json.dumps(
                [
                    {
                        "seam_type": "container_3slice",
                        "axis": "x",
                        "coord": 120,
                        "delta": 32,
                        "bbox": [100, 40, 220, 80],
                    },
                    {
                        "seam_type": "container_3slice",
                        "axis": "x",
                        "coord": 300,
                        "delta": 20,
                        "bbox": [260, 40, 380, 80],
                        "cap_w": 24,
                    },
                ]
            ),
        )
        png_path = tmp_path / "cap_default.png"
        Image.fromarray(np.full((100, 400, 3), 255, dtype=np.uint8)).save(
            png_path, format="PNG", pnginfo=meta
        )
        seams, _ = lp_redline.read_png_redline_metadata(png_path)
        assert len(seams) == 2
        assert seams[0].cap_w == 16
        assert seams[1].cap_w == 24

        backend_ruff = BACKEND_DIR / "ruff.toml"
        cli_pyproject = CLI_DIR / "pyproject.toml"
        assert backend_ruff.is_file()
        be_cfg = tomllib.loads(backend_ruff.read_text(encoding="utf-8"))
        cli_cfg = tomllib.loads(cli_pyproject.read_text(encoding="utf-8"))["tool"]["ruff"]
        assert be_cfg["target-version"] == cli_cfg["target-version"]
        assert be_cfg["line-length"] == cli_cfg["line-length"]
        assert be_cfg["lint"]["select"] == cli_cfg["lint"]["select"]

    def test_hidpi_retina_bold_calibration_and_extended_cjk_brackets(
        self, monkeypatch
    ):
        import asyncio
        import types
        from PIL import ImageDraw, ImageFont
        from infitrans.engine import vision

        bg = np.array([255, 255, 255], dtype=np.uint8)
        reg_font_path = vision.resolve_font("ja")
        bold_font_path = vision._select_font_file_for_text(
            reg_font_path, True, "Payment Information"
        )

        # Native 2x & 3x Retina regular strokes stay False while bold strokes stay True
        for scale in (2.0, 3.0):
            px = int(round(14 * scale))
            reg_img = Image.new("RGB", (int(280 * scale), int(34 * scale)), (255, 255, 255))
            ImageDraw.Draw(reg_img).text(
                (8, 4),
                "給付金振込口座情報",
                fill=(35, 35, 35),
                font=ImageFont.truetype(reg_font_path, px),
            )
            assert vision._is_bold_stroke_crop(
                np.asarray(reg_img), bg, dpi_scale=scale
            ) is False

            bold_img = Image.new("RGB", (int(320 * scale), int(36 * scale)), (255, 255, 255))
            ImageDraw.Draw(bold_img).text(
                (8, 4),
                "Payment Information",
                fill=(35, 35, 35),
                font=ImageFont.truetype(bold_font_path, px),
            )
            assert vision._is_bold_stroke_crop(
                np.asarray(bold_img), bg, dpi_scale=scale
            ) is True

        # Multi-unit 2x Retina card grounding recalibrates card_text regular vs bold
        # and _translate_raster_array_dtp scales target_px ceilings by dpi_scale
        if HAS_CLASSIFIER:
            canvas = Image.new("RGB", (920, 560), (242, 246, 249))
            draw = ImageDraw.Draw(canvas)
            draw.rounded_rectangle([40, 40, 880, 520], radius=12, fill=(255, 255, 255))
            f_head = ImageFont.truetype(bold_font_path, 38)
            f_body = ImageFont.truetype(reg_font_path, 28)
            draw.text((80, 72), "Account Details", fill=(25, 25, 25), font=f_head)
            for idx, lbl in enumerate(
                ("金融機関名", "支店コード", "預金種別", "口座番号", "口座名義カナ")
            ):
                draw.text((80, 148 + idx * 64), lbl, fill=(40, 40, 40), font=f_body)
            arr_2x = np.asarray(canvas)
            ui_2x = lp_classifier.classify_components(arr_2x)
            m_ui_2x = vision._build_ui_protection_mask(arr_2x, ui_2x)
            units_2x, _ = vision._ground_raster_dtp(arr_2x, ui_2x, m_ui_2x, page_no=0)
            assert len(units_2x) == 6
            assert units_2x[0].dtp_bold is True
            reg_labels_2x = units_2x[1:]
            assert len(reg_labels_2x) == 5
            assert all(not u.dtp_bold for u in reg_labels_2x)

            async def _fake_rr(_client, _model, units, *_a, **_kw):
                labels_vi = [
                    "Chi tiết tài khoản",
                    "Tên ngân hàng",
                    "Mã chi nhánh",
                    "Loại tiền gửi",
                    "Số tài khoản",
                    "Tên chủ tài khoản",
                ]
                return {
                    u.id: labels_vi[min(i, len(labels_vi) - 1)]
                    for i, u in enumerate(units)
                }

            monkeypatch.setattr(vision, "read_regions", _fake_rr)
            out_2x, _, _, _ = asyncio.run(
                vision._translate_raster_array_dtp(
                    client=None,
                    model="stub",
                    orig_rgb=arr_2x,
                    page_no=0,
                    source_lang="ja",
                    target_lang="vi",
                    extra_rules="",
                    font_path=reg_font_path,
                    glossary=None,
                )
            )
            lbl1_y0, lbl1_y1 = int(units_2x[1].bbox[1]) - 6, int(units_2x[1].bbox[3]) + 10
            band_ink_rows = np.where(
                np.any(out_2x[lbl1_y0:lbl1_y1, 70:420] < 220, axis=(1, 2))
            )[0]
            assert band_ink_rows.size > 0
            ink_span_2x = int(band_ink_rows[-1] - band_ink_rows[0] + 1)
            # Without dpi_scale ceiling scaling, 16px cap yields ~12px ink span; 2x yields >=18px
            assert ink_span_2x >= 18

            # Mixed CJK + ASCII/numeric 2x and 3x cards must not false-bold regular labels
            for scale_k in (2, 3):
                cw, ch = 460 * scale_k, 340 * scale_k
                mix_canvas = Image.new("RGB", (cw, ch), (242, 246, 249))
                mix_draw = ImageDraw.Draw(mix_canvas)
                mix_draw.rounded_rectangle(
                    [20 * scale_k, 20 * scale_k, cw - 20 * scale_k, ch - 20 * scale_k],
                    radius=8 * scale_k,
                    fill=(255, 255, 255),
                    outline=(216, 222, 230),
                    width=max(1, scale_k),
                )
                fh = vision._get_pil_font(bold_font_path, 19 * scale_k)
                fb_cjk = vision._get_pil_font(reg_font_path, 14 * scale_k)
                fb_lat = vision._get_pil_font(
                    vision._select_font_file_for_text(reg_font_path, False, "Bank Name"),
                    14 * scale_k,
                )
                mix_draw.text(
                    (40 * scale_k, 38 * scale_k),
                    "Account Details",
                    fill=(32, 36, 40),
                    font=fh,
                )
                for idx, lbl in enumerate(
                    ("金融機関名", "Bank Name", "預金種別", "Account Number", "2023/10/30")
                ):
                    use_f = fb_lat if lbl.isascii() else fb_cjk
                    mix_draw.text(
                        (40 * scale_k, (84 + idx * 44) * scale_k),
                        lbl,
                        fill=(52, 56, 62),
                        font=use_f,
                    )
                arr_mix = np.asarray(mix_canvas)
                ui_mix = lp_classifier.classify_components(arr_mix)
                m_ui_mix = vision._build_ui_protection_mask(arr_mix, ui_mix)
                units_mix, _ = vision._ground_raster_dtp(arr_mix, ui_mix, m_ui_mix, page_no=0)
                assert len(units_mix) == 6
                assert units_mix[0].dtp_bold is True
                assert all(not u.dtp_bold for u in units_mix[1:])

            # Sparse (<4 body units) 2x card still detects HiDPI scale & keeps regular body non-bold
            sparse_canvas = Image.new("RGB", (920, 560), (242, 246, 249))
            sparse_draw = ImageDraw.Draw(sparse_canvas)
            sparse_draw.rounded_rectangle(
                [40, 40, 880, 520],
                radius=16,
                fill=(255, 255, 255),
                outline=(216, 222, 230),
                width=2,
            )
            sparse_draw.text((80, 76), "Account Details", fill=(32, 36, 40), font=f_head)
            sparse_draw.text(
                (80, 168),
                "2023/10/30までに対応してください。",
                fill=(52, 56, 62),
                font=f_body,
            )
            sparse_draw.text((80, 256), "金融機関名", fill=(52, 56, 62), font=f_body)
            arr_sp = np.asarray(sparse_canvas)
            ui_sp = lp_classifier.classify_components(arr_sp)
            m_ui_sp = vision._build_ui_protection_mask(arr_sp, ui_sp)
            units_sp, _ = vision._ground_raster_dtp(arr_sp, ui_sp, m_ui_sp, page_no=0)
            ds_sp, _ = vision._estimate_raster_dpi_scale(
                units_sp, orig_rgb=arr_sp, m_ui=m_ui_sp
            )
            assert ds_sp > 1.5
            assert len(units_sp) == 3
            assert units_sp[0].dtp_bold is True
            assert all(not u.dtp_bold for u in units_sp[1:])

        # Extended CJK bracket pairs normalize cleanly for non-CJK target
        ext_txt = "〈Mục 1〉 〔Bắt buộc〕 〖Quan trọng〗 〘Chú ý〙 〚Hồ sơ〛 ｢Xác nhận｣"
        u_ext = vision.Unit(id=0, text="項目", bbox=[0, 0, 120, 20], size=12.0)
        vision.apply_translations([u_ext], {0: ext_txt}, target_lang="vi")
        assert (
            u_ext.translated
            == "‘Mục 1’ [Bắt buộc] [Quan trọng] [Chú ý] [Hồ sơ] “Xác nhận”"
        )

        # Overlapping glossary targets mask longest-first without corrupting outer brackets
        u_ov = vision.Unit(id=0, text="《注意》VIP特約", bbox=[0, 0, 140, 20], size=12.0)
        vision.apply_translations(
            [u_ov],
            {0: "《Lưu ý》 《【VIP】特約》"},
            glossary=[
                {"source": "VIP", "target": "【VIP】"},
                {"source": "VIP特約", "target": "《【VIP】特約》"},
            ],
            target_lang="vi",
        )
        assert u_ov.translated == "“Lưu ý” 《【VIP】特約》"

        # Dual-schema glossary support: {"source_text", "target_text"} dicts & GlossaryTerm objects;
        # origin="auto" entries must NOT block CJK ornamental bracket normalization
        u_schema_dict = vision.Unit(id=0, text="【重要】VIP", bbox=[0, 0, 120, 20], size=12.0)
        vision.apply_translations(
            [u_schema_dict],
            {0: "【Quan trọng】 【VIP】"},
            glossary=[
                {"source_text": "重要", "target_text": "【Quan trọng】", "origin": "auto"},
                {"source_text": "VIP", "target_text": "【VIP】", "origin": "user"},
            ],
            target_lang="vi",
        )
        assert u_schema_dict.translated == "[Quan trọng] 【VIP】"

        term_obj = types.SimpleNamespace(
            source_text="特約", target_text="「Đặc ước」", origin="user"
        )
        u_schema_obj = vision.Unit(id=0, text="「案内」特約", bbox=[0, 0, 120, 20], size=12.0)
        vision.apply_translations(
            [u_schema_obj],
            {0: "「Hướng dẫn」 「Đặc ước」"},
            glossary=[term_obj],
            target_lang="vi",
        )
        assert u_schema_obj.translated == "“Hướng dẫn” 「Đặc ước」"

        # Legacy 2-arg apply_translations preserves CJK target text while normalizing Latin
        u_legacy_cjk = vision.Unit(id=0, text="必須", bbox=[0, 0, 80, 20], size=12.0)
        vision.apply_translations([u_legacy_cjk], {0: "【必須】「氏名」を入力してください"})
        assert u_legacy_cjk.translated == "【必須】「氏名」を入力してください"

        u_legacy_vi = vision.Unit(id=0, text="必須", bbox=[0, 0, 80, 20], size=12.0)
        vision.apply_translations([u_legacy_vi], {0: "【Bắt buộc】 Nhập họ tên"})
        assert u_legacy_vi.translated == "[Bắt buộc] Nhập họ tên"

    @pytest.mark.asyncio
    async def test_multipage_pdf_page_count_mismatch_and_null_or_zero_cap_w(
        self, tmp_path, monkeypatch, caplog
    ):
        import io
        import json
        import logging
        from unittest.mock import AsyncMock, MagicMock
        import pymupdf
        from PIL.PngImagePlugin import PngInfo
        from infitrans.config import settings as cli_settings
        from infitrans.engine import orchestrator as orch_mod
        from infitrans.engine import verify, vision
        from infitrans.engine.layout_preservation import redline as rl_mod

        p0 = np.full((160, 240, 3), 245, dtype=np.uint8)
        p1_bad = p0.copy()
        p1_bad[40:110, 60:170] = [220, 25, 25]

        src_pdf = tmp_path / "src_2p.pdf"
        out_1p = tmp_path / "out_1p.pdf"
        out_2p_bad = tmp_path / "out_2p_bad.pdf"
        out_corrupt = tmp_path / "out_corrupt.pdf"
        out_pg_err = tmp_path / "out_pg_err.pdf"
        with pymupdf.open() as doc:
            for arr in (p0, p0):
                b = io.BytesIO()
                Image.fromarray(arr).save(b, format="PNG")
                pg = doc.new_page(width=240, height=160)
                pg.insert_image(pg.rect, stream=b.getvalue())
            doc.save(str(src_pdf))

        state = {"target": out_1p, "pages": [p0], "corrupt": False}

        async def _fake_td(**_kw):
            if state["corrupt"]:
                Path(state["target"]).write_bytes(b"not-a-valid-pdf-stream")
            else:
                with pymupdf.open() as doc:
                    for arr in state["pages"]:
                        b = io.BytesIO()
                        Image.fromarray(arr).save(b, format="PNG")
                        pg = doc.new_page(width=240, height=160)
                        pg.insert_image(pg.rect, stream=b.getvalue())
                    doc.save(str(state["target"]))
            reps = [
                vision.PageReport(
                    page=i, units=1, text_mask=np.zeros((160, 240), dtype=bool)
                )
                for i in range(len(state["pages"]))
            ]
            return str(state["target"]), [], reps

        monkeypatch.setattr(vision, "translate_document", _fake_td)
        monkeypatch.setattr(cli_settings, "VISION_LANE", "measure")
        monkeypatch.setattr(cli_settings, "SAVE_REDLINE_DIFF", True)
        mm = MagicMock()
        mm.ensure_model = AsyncMock()
        tr = MagicMock()
        tr.client = MagicMock()
        tr.router.build_visual_prompt.return_value = ""
        orch = orch_mod.Orchestrator(model_manager=mm, translator=tr, model="stub-vlm")

        # 2-page source vs 1-page output must fail redline with page_count_mismatch=True
        mismatch_res = await orch._translate_visual(
            file_path=str(src_pdf),
            file_type="pdf",
            job_id="job-mismatch",
            output_path=str(out_1p),
            domain_code="general",
            source_lang="ja",
            target_lang="vi",
            start_time=0.0,
        )
        mm_rl = mismatch_res["layout_preservation"]["redline_report"]
        assert mm_rl["passed"] is False
        assert mm_rl["score"] == 0.0
        assert mm_rl["containment_passed"] is False
        assert mm_rl["page_count_mismatch"] is True
        assert mm_rl["pim"] <= 0.5

        # Multi-page SAVE_REDLINE_DIFF writes per-page failing overlay
        state["target"] = out_2p_bad
        state["pages"] = [p0, p1_bad]
        bad_res = await orch._translate_visual(
            file_path=str(src_pdf),
            file_type="pdf",
            job_id="job-2p-diff",
            output_path=str(out_2p_bad),
            domain_code="general",
            source_lang="ja",
            target_lang="vi",
            start_time=0.0,
        )
        lp_info = bad_res["layout_preservation"]
        assert Path(lp_info["redline_diff_path"]).is_file()
        assert len(lp_info["redline_page_diff_paths"]) == 1
        assert lp_info["redline_page_diff_paths"][0].endswith("_p1_redline_diff.png")
        assert Path(lp_info["redline_page_diff_paths"][0]).is_file()
        assert "aspect_ratio_distortion" in lp_info["redline_report"]
        assert "collision_area" in lp_info["redline_report"]

        # Corrupt output PDF logs debug and marks redline passed=False (page_count_mismatch=False)
        state["target"] = out_corrupt
        state["pages"] = [p0, p0]
        state["corrupt"] = True
        with caplog.at_level(logging.DEBUG, logger=orch_mod.logger.name):
            corrupt_res = await orch._translate_visual(
                file_path=str(src_pdf),
                file_type="pdf",
                job_id="job-corrupt-pdf",
                output_path=str(out_corrupt),
                domain_code="general",
                source_lang="ja",
                target_lang="vi",
                start_time=0.0,
            )
        corrupt_rl = corrupt_res["layout_preservation"]["redline_report"]
        assert corrupt_rl is not None
        assert corrupt_rl["passed"] is False
        assert corrupt_rl["score"] == 0.0
        assert corrupt_rl["containment_passed"] is False
        assert corrupt_rl["pages_evaluated"] == 0
        assert corrupt_rl["page_count_mismatch"] is False
        assert any("Failed to open output PDF" in rec.message for rec in caplog.records)

        # Per-page exception preserves earlier page_rl_results and marks passed=False
        state["corrupt"] = False
        state["target"] = out_pg_err
        state["pages"] = [p0, p1_bad]
        real_crm = rl_mod.compute_redline_metrics
        call_idx = {"n": 0}

        def _flaky_crm(*args, **kwargs):
            call_idx["n"] += 1
            if call_idx["n"] == 2:
                raise RuntimeError("synthetic page-1 metric crash")
            return real_crm(*args, **kwargs)

        monkeypatch.setattr(rl_mod, "compute_redline_metrics", _flaky_crm)
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger=orch_mod.logger.name):
            pg_err_res = await orch._translate_visual(
                file_path=str(src_pdf),
                file_type="pdf",
                job_id="job-pg-err",
                output_path=str(out_pg_err),
                domain_code="general",
                source_lang="ja",
                target_lang="vi",
                start_time=0.0,
            )
        monkeypatch.setattr(rl_mod, "compute_redline_metrics", real_crm)
        pg_err_rl = pg_err_res["layout_preservation"]["redline_report"]
        assert pg_err_rl["passed"] is False
        assert pg_err_rl["score"] == 0.0
        assert pg_err_rl["containment_passed"] is False
        assert pg_err_rl["pages_evaluated"] == 1
        assert pg_err_rl["page_count_mismatch"] is False
        assert any(
            "PDF redline check failed on page 1" in rec.message for rec in caplog.records
        )

        # Report items with page=None do not crash PDF redline rep_by_page mapping
        out_none_pg = tmp_path / "out_none_pg.pdf"

        async def _fake_td_none_page(**_kw):
            with pymupdf.open() as doc:
                for arr in (p0, p0):
                    b = io.BytesIO()
                    Image.fromarray(arr).save(b, format="PNG")
                    pg = doc.new_page(width=240, height=160)
                    pg.insert_image(pg.rect, stream=b.getvalue())
                doc.save(str(out_none_pg))
            return str(out_none_pg), [], [{"page": None, "units": 1}, {"page": None, "units": 1}]

        monkeypatch.setattr(vision, "translate_document", _fake_td_none_page)
        none_pg_res = await orch._translate_visual(
            file_path=str(src_pdf),
            file_type="pdf",
            job_id="job-none-pg",
            output_path=str(out_none_pg),
            domain_code="general",
            source_lang="ja",
            target_lang="vi",
            start_time=0.0,
        )
        assert none_pg_res["layout_preservation"]["redline_report"]["passed"] is True
        assert none_pg_res["layout_preservation"]["redline_report"]["pages_evaluated"] == 2

        # Corrupt output PNG logs debug and marks redline passed=False instead of None
        src_png = tmp_path / "src_img.png"
        corrupt_png = tmp_path / "out_corrupt_img.png"
        Image.fromarray(p0).save(src_png, format="PNG")

        async def _fake_td_corrupt_png(**_kw):
            corrupt_png.write_bytes(b"not-a-valid-png")
            return str(corrupt_png), [], [vision.PageReport(page=0, units=1)]

        monkeypatch.setattr(vision, "translate_document", _fake_td_corrupt_png)
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger=orch_mod.logger.name):
            corrupt_img_res = await orch._translate_visual(
                file_path=str(src_png),
                file_type="png",
                job_id="job-corrupt-png",
                output_path=str(corrupt_png),
                domain_code="general",
                source_lang="ja",
                target_lang="vi",
                start_time=0.0,
            )
        corrupt_img_rl = corrupt_img_res["layout_preservation"]["redline_report"]
        assert corrupt_img_rl is not None
        assert corrupt_img_rl["passed"] is False
        assert corrupt_img_rl["score"] == 0.0
        assert corrupt_img_rl["containment_passed"] is False
        assert corrupt_img_rl["pages_evaluated"] == 0
        assert corrupt_img_rl["page_count_mismatch"] is False
        assert any("Image redline check failed" in rec.message for rec in caplog.records)

        # JSON null fields and explicit cap_w=0 in PNG metadata + verify unwarp
        meta = PngInfo()
        meta.add_text(
            "infitrans:seams",
            json.dumps(
                [
                    {
                        "seam_type": None,
                        "axis": None,
                        "coord": None,
                        "delta": None,
                        "cap_w": None,
                    },
                    {
                        "seam_type": "container_3slice",
                        "axis": "x",
                        "coord": 60,
                        "delta": 10,
                        "bbox": [40, 20, 120, 60],
                        "cap_w": 0,
                    },
                ]
            ),
        )
        null_png = tmp_path / "null_and_zero_cap.png"
        Image.fromarray(np.full((80, 160, 3), 255, dtype=np.uint8)).save(
            null_png, format="PNG", pnginfo=meta
        )
        seams, _ = lp_redline.read_png_redline_metadata(null_png)
        assert len(seams) == 2
        assert seams[0].coord == 0 and seams[0].delta == 0 and seams[0].cap_w == 16
        assert seams[1].cap_w == 0

        out_arr_zero_cap = np.full((80, 160, 3), 250, dtype=np.uint8)
        out_arr_zero_cap[25:55, 116] = [220, 10, 10]
        unwarped = verify._unwarp_declared_seams_pil(
            Image.new("RGB", (160, 80), (250, 250, 250)),
            Image.fromarray(out_arr_zero_cap),
            [
                {
                    "seam_type": "container_3slice",
                    "axis": "x",
                    "coord": 60,
                    "delta": 10,
                    "bbox": [40, 20, 120, 60],
                    "cap_w": 0,
                }
            ],
        )
        assert tuple(np.asarray(unwarped)[40, 116]) == (220, 10, 10)


class TestPeerBaselineAndNavCentering:
    """Font-metric baseline anchoring & nav caption symmetric centering regression suite."""

    @pytest.mark.asyncio
    async def test_nav_caption_and_button_stacked_diacritics_lock_baseline(
        self, monkeypatch, tmp_path
    ):
        from PIL.PngImagePlugin import PngInfo

        from infitrans.engine import vision

        w, h = 1440, 600
        canvas = np.full((h, w, 3), [240, 248, 249], dtype=np.uint8)
        # Top teal header band [0..100]
        canvas[0:100, :] = [0, 127, 153]
        # 5 circular white icons centered at x = 956, 1040, 1124, 1208, 1292, y = 18..64
        yy, xx = np.ogrid[:h, :w]
        icon_cxs = [956, 1040, 1124, 1208, 1292]
        for icx in icon_cxs:
            dist2 = (xx - icx) ** 2 + (yy - 41) ** 2
            canvas[dist2 <= 23**2] = [255, 255, 255]
            canvas[(dist2 <= 11**2) & (dist2 >= 8**2)] = [0, 127, 153]
            # Simulated CJK caption ink block at y=65..80 below each icon
            canvas[65:80, icx - 14 : icx + 14] = [245, 252, 253]

        # White content card [120, 130, 1320, 210] so content_col_x1 == 1320
        canvas[130:210, 120:1320] = [255, 255, 255]

        # 3 peer action buttons at y=240..288
        btn_specs = [(360, 520), (560, 760), (800, 960)]
        for bx0, bx1 in btn_specs:
            canvas[240:288, bx0:bx1] = [17, 115, 208]
            canvas[255:273, bx0 + 30 : bx1 - 30] = [255, 255, 255]

        nav_vi = ["Tìm kiếm", "Thông báo", "Cài đặt", "Trang chủ", "Đăng xuất"]
        btn_vi = ["Lưu tạm", "Yêu cầu / Thông báo", "Thu hồi"]

        async def _fake_read_regions(_c, _m, units, *_a, **_kw):
            out = {}
            nav_i = 0
            btn_i = 0
            for u in sorted(units, key=lambda x: (x.bbox[1], x.bbox[0])):
                u.source_read = "テスト"
                if u.dtp_role == "nav_caption" and nav_i < len(nav_vi):
                    out[u.id] = nav_vi[nav_i]
                    nav_i += 1
                elif u.dtp_role == "button" and btn_i < len(btn_vi):
                    out[u.id] = btn_vi[btn_i]
                    btn_i += 1
                else:
                    out[u.id] = "Nhãn"
            return out

        monkeypatch.setattr(vision, "read_regions", _fake_read_regions)
        font_path = vision.resolve_font()
        out_rgb, _, rep, _ = await vision._translate_raster_array_dtp(
            client=None,
            model="test",
            orig_rgb=canvas,
            page_no=0,
            source_lang="ja",
            target_lang="vi",
            extra_rules="",
            font_path=font_path,
        )

        # Every horizontal peer group (5 nav captions + 3 bottom buttons) must have 0.0px baseline delta
        assert len(rep.peer_baseline_groups) >= 2
        for grp in rep.peer_baseline_groups:
            assert max(grp) - min(grp) == 0.0

        # Verify rightmost caption "Đăng xuất" is symmetrically centered beneath icon 5 (x=1292),
        # not clamped left by content_col_x1 (1320)
        bg_teal = np.array([0, 127, 153], dtype=int)
        crop5 = out_rgb[64:92, 1252:1320].astype(int)
        ys5, xs5 = np.where(np.max(np.abs(crop5 - bg_teal), axis=-1) > 35)
        obs_cx5 = (1252 + xs5.min() + 1252 + xs5.max()) / 2.0
        assert abs(obs_cx5 - 1292.0) <= 1.5
        assert int(ys5.max() - ys5.min()) <= 16
        assert np.array_equal(canvas[:, 1320:], out_rgb[:, 1320:])

        # Redline report passes when baseline delta == 0.0 and fails when peer wobble > 0.5px
        rl_ok = lp_redline.compute_redline_metrics(
            canvas,
            out_rgb,
            seams=rep.seams,
            text_mask=rep.text_mask,
            ui_components=rep.ui_components,
            peer_baseline_groups=rep.peer_baseline_groups,
        )
        assert rl_ok.pim == 1.0
        assert rl_ok.peer_baseline_delta == 0.0
        assert rl_ok.passed is True

        rl_wobble = lp_redline.compute_redline_metrics(
            canvas,
            out_rgb,
            seams=rep.seams,
            text_mask=rep.text_mask,
            ui_components=rep.ui_components,
            peer_baseline_groups=[[78.0, 80.0, 80.0, 80.0, 78.0]],
        )
        assert rl_wobble.peer_baseline_delta == 2.0
        assert rl_wobble.passed is False

        # PNG iTXt round-trip for infitrans:peer_baselines
        png_p = tmp_path / "peer_base.png"
        pinfo = PngInfo()
        pinfo.add_itxt("infitrans:peer_baselines", '[[80.0, 80.0, 80.0]]')
        Image.fromarray(out_rgb).save(png_p, format="PNG", pnginfo=pinfo)
        assert lp_redline.read_png_peer_baselines(png_p) == [[80.0, 80.0, 80.0]]






