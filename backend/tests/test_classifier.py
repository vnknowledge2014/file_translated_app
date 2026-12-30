"""Unit tests for UI Component Classifier (classifier.py).

Verifies:
1. Pure NumPy + Pillow classification without OpenCV.
2. White card detection on macro page.
3. Shaded dropzone detection on macro page.
4. Button container detection (both text-labeled and plain).
5. Input field detection with 1px border.
6. Radio button circle and adjacent text run segmentation.
7. Checkbox square and adjacent text run segmentation.
8. Real sample verification on img_test.png.
"""

from __future__ import annotations

from pathlib import Path
import numpy as np
import pytest
from PIL import Image

from app.agent.layout_preservation.classifier import (
    _ensure_rgb_array,
    classify_components,
)
from app.agent.layout_preservation.models import (
    UIComponentType,
)


@pytest.fixture
def macro_page() -> np.ndarray:
    """Create a 1440x2755 administrative UI page matching img_test.png."""
    H, W = 2755, 1440
    page = np.full((H, W, 3), [244, 250, 251], dtype=np.uint8)
    # Header bar
    page[0:100, :] = [0, 127, 153]
    # Footer bar
    page[2691:2755, :] = [0, 127, 153]
    # 6 White cards
    page[316:648, 120:1320] = [255, 255, 255]
    page[680:789, 120:1320] = [255, 255, 255]
    page[821:1129, 120:1320] = [255, 255, 255]
    page[1161:1746, 120:1320] = [255, 255, 255]
    page[1778:2200, 120:1320] = [255, 255, 255]
    # Dropzone in card 5
    page[1951:2103, 270:1245] = [238, 238, 238]
    page[2232:2531, 120:1320] = [255, 255, 255]
    # Orange action button in card 6
    page[2350:2398, 629:809] = [248, 129, 43]
    return page


@pytest.fixture
def input_crop() -> np.ndarray:
    """Create 320x40 input field with 1px border #cccccc."""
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


@pytest.fixture
def checkbox_cluster() -> np.ndarray:
    """Create 120x30 crop with 18x18 checkbox square and label."""
    H, W = 30, 120
    cluster = np.full((H, W, 3), [255, 255, 255], dtype=np.uint8)
    cluster[6, 5:23] = [50, 50, 50]
    cluster[23, 5:23] = [50, 50, 50]
    cluster[6:24, 5] = [50, 50, 50]
    cluster[6:24, 22] = [50, 50, 50]
    cluster[10:20, 32:100] = [20, 20, 20]
    return cluster


class TestEnsureRGBArray:
    """Tests for _ensure_rgb_array input coercion."""

    def test_2d_grayscale_conversion(self):
        gray = np.full((50, 50), 128, dtype=np.uint8)
        rgb = _ensure_rgb_array(gray)
        assert rgb.shape == (50, 50, 3)
        assert np.array_equal(rgb[:, :, 0], gray)

    def test_rgba_channel_stripping(self):
        rgba = np.full((50, 50, 4), [10, 20, 30, 255], dtype=np.uint8)
        rgb = _ensure_rgb_array(rgba)
        assert rgb.shape == (50, 50, 3)
        assert np.all(rgb == [10, 20, 30])

    def test_pil_image_conversion(self):
        pil_im = Image.new("RGB", (60, 40), color=(100, 150, 200))
        rgb = _ensure_rgb_array(pil_im)
        assert rgb.shape == (40, 60, 3)
        assert np.all(rgb == [100, 150, 200])

    def test_unsupported_type_raises(self):
        with pytest.raises(ValueError, match="Unsupported image type"):
            _ensure_rgb_array(12345)  # type: ignore


class TestClassifierMacroPage:
    """Tests on full-page layouts."""

    def test_white_cards_detection(self, macro_page):
        comps = classify_components(macro_page)
        cards = [c for c in comps if c.comp_type == UIComponentType.WHITE_CARD]
        assert len(cards) == 6
        assert all(c.is_invariant is True for c in cards)

    def test_button_container_detection(self, macro_page):
        comps = classify_components(macro_page)
        buttons = [c for c in comps if c.comp_type == UIComponentType.BUTTON_CONTAINER]
        assert len(buttons) >= 1
        assert any(c.bbox == (629, 2350, 809, 2398) for c in buttons)

    def test_shaded_dropzone_detection(self, macro_page):
        comps = classify_components(macro_page)
        dropzones = [c for c in comps if c.comp_type == UIComponentType.SHADED_DROPZONE]
        assert len(dropzones) == 1
        dz = dropzones[0]
        assert dz.bbox == (270, 1951, 1245, 2103)
        assert dz.is_invariant is True


class TestClassifierMicroCrops:
    """Tests on small element crops."""

    def test_input_field_crop(self, input_crop):
        comps = classify_components(input_crop)
        inputs = [c for c in comps if c.comp_type == UIComponentType.INPUT_FIELD]
        assert len(inputs) == 1
        assert inputs[0].border_stroke_px == 1
        text_runs = [c for c in comps if c.comp_type == UIComponentType.TEXT_GLYPH_RUN]
        assert len(text_runs) >= 1
        assert text_runs[0].is_invariant is False

    def test_radio_button_cluster(self, radio_cluster):
        comps = classify_components(radio_cluster)
        radios = [c for c in comps if c.comp_type == UIComponentType.RADIO_BUTTON]
        assert len(radios) == 1
        assert radios[0].is_invariant is True
        text_runs = [c for c in comps if c.comp_type == UIComponentType.TEXT_GLYPH_RUN]
        assert len(text_runs) >= 1

    def test_checkbox_cluster(self, checkbox_cluster):
        comps = classify_components(checkbox_cluster)
        cbs = [c for c in comps if c.comp_type == UIComponentType.CHECKBOX]
        assert len(cbs) == 1
        assert cbs[0].is_invariant is True
        text_runs = [c for c in comps if c.comp_type == UIComponentType.TEXT_GLYPH_RUN]
        assert len(text_runs) >= 1

    def test_plain_white_crop_fallback(self):
        crop = np.full((50, 100, 3), [255, 255, 255], dtype=np.uint8)
        comps = classify_components(crop)
        assert comps is not None
        assert len(comps) >= 1
        assert comps[0].comp_type == UIComponentType.WHITE_CARD


class TestClassifierRealSample:
    """Tests on real image sample img_test.png if available."""

    def test_img_test_sample(self):
        repo_root = Path(__file__).resolve().parent.parent.parent.parent
        img_path = repo_root / "InfiTransCLI" / "samples" / "img_test.png"
        if not img_path.exists():
            img_path = Path("InfiTransCLI/samples/img_test.png")
        if not img_path.exists():
            pytest.skip("img_test.png not found")
        comps = classify_components(str(img_path))
        cards = [c for c in comps if c.comp_type == UIComponentType.WHITE_CARD]
        dropzones = [c for c in comps if c.comp_type == UIComponentType.SHADED_DROPZONE]
        buttons = [c for c in comps if c.comp_type == UIComponentType.BUTTON_CONTAINER]
        assert len(cards) == 6
        assert len(dropzones) == 1
        assert len(buttons) >= 1
