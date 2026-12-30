"""Tests for automatic lane selection.

All raster images and scanned PDFs default to Universal Pixel-Preserving
Measure/DTP (``"measure"``) so original artwork, gradients, dark/light UI, and
paper textures survive untouched outside text masks. ``"regenerate"`` is
selected only when explicitly requested via ``vision_lane="regenerate"`` (or
when a PDF cannot be parsed for geometry).
"""

import io

import pytest

pymupdf = pytest.importorskip("pymupdf", reason="classifier reads PDFs")
pytest.importorskip("PIL", reason="fixtures build raster pages")

from infitrans.engine import classify  # noqa: E402


def _born_digital(path, pages=1):
    """A PDF with a real text layer: 10 spans per page, above the scan floor."""
    doc = pymupdf.open()
    for _ in range(pages):
        p = doc.new_page(width=595, height=842)
        for i in range(10):
            p.insert_text((40, 60 + 24 * i), f"line {i}", fontsize=12)
    doc.save(str(path))
    return str(path)


def _scan(path, pages=1):
    """A scan wrapped in PDF syntax: one full-bleed raster, no text layer."""
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (100, 140), (200, 210, 220)).save(buf, "PNG")
    doc = pymupdf.open()
    for _ in range(pages):
        p = doc.new_page(width=595, height=842)
        p.insert_image(p.rect, stream=buf.getvalue())
    doc.save(str(path))
    return str(path)


class TestChooseLane:
    def test_image_input_defaults_to_measure(self):
        lane, why = classify.choose_lane("whatever.png", "png")
        assert lane == "measure"
        assert "measure" in why

    def test_explicit_regenerate_override(self):
        lane, why = classify.choose_lane(
            "whatever.png", "png", vision_lane="regenerate"
        )
        assert lane == "regenerate"
        assert "explicit" in why

    def test_born_digital_pdf_goes_to_measure(self, tmp_path):
        lane, why = classify.choose_lane(_born_digital(tmp_path / "a.pdf"), "pdf")
        assert lane == "measure"
        assert "born-digital" in why

    def test_scanned_pdf_defaults_to_measure(self, tmp_path):
        lane, why = classify.choose_lane(_scan(tmp_path / "a.pdf"), "pdf")
        assert lane == "measure"
        assert "scan" in why

    def test_one_real_page_outweighs_scanned_ones(self, tmp_path):
        """Mixed documents keep exact geometry where it exists.

        The measure lane grounds scan pages with its raster path, but the
        regenerate lane would throw away the born-digital page's geometry -
        so a single real page decides the document.
        """
        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGB", (100, 140), (255, 255, 255)).save(buf, "PNG")
        doc = pymupdf.open()
        p0 = doc.new_page(width=595, height=842)
        p0.insert_image(p0.rect, stream=buf.getvalue())
        p1 = doc.new_page(width=595, height=842)
        for i in range(10):
            p1.insert_text((40, 60 + 24 * i), f"line {i}", fontsize=12)
        doc.save(str(tmp_path / "mix.pdf"))
        lane, _ = classify.choose_lane(str(tmp_path / "mix.pdf"), "pdf")
        assert lane == "measure"

    def test_stamped_page_number_does_not_make_a_scan_born_digital(self, tmp_path):
        """A scan with one OCR'd stamp must still classify as a scan."""
        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGB", (100, 140), (230, 230, 230)).save(buf, "PNG")
        doc = pymupdf.open()
        p = doc.new_page(width=595, height=842)
        p.insert_image(p.rect, stream=buf.getvalue())
        p.insert_text((550, 820), "3", fontsize=9)
        doc.save(str(tmp_path / "s.pdf"))
        lane, why = classify.choose_lane(str(tmp_path / "s.pdf"), "pdf")
        assert lane == "measure"
        assert "scan" in why

    def test_unreadable_input_never_raises(self, tmp_path):
        bad = tmp_path / "bad.pdf"
        bad.write_bytes(b"not a pdf at all")
        lane, why = classify.choose_lane(str(bad), "pdf")
        assert lane == "regenerate"
        assert "unreadable" in why

    def test_structured_ui_image_goes_to_measure(self, tmp_path):
        import numpy as np
        from PIL import Image

        arr = np.full((600, 800, 3), [244, 250, 251], dtype=np.uint8)
        arr[0:64, :] = [0, 127, 153]
        arr[100:280, 60:740] = [255, 255, 255]
        arr[310:520, 60:740] = [255, 255, 255]
        arr[440:484, 320:480] = [248, 129, 43]
        p = tmp_path / "ui.png"
        Image.fromarray(arr).save(p)
        lane, why = classify.choose_lane(str(p), "png")
        assert lane == "measure"
        assert "structured" in why

    def test_rectilinear_diagram_image_goes_to_measure(self, tmp_path):
        import numpy as np
        from PIL import Image

        arr = np.full((400, 600, 3), 255, dtype=np.uint8)
        for x0, y0, x1, y1 in [(60, 120, 220, 220), (360, 120, 520, 220)]:
            arr[y0:y0 + 2, x0:x1] = [30, 30, 30]
            arr[y1 - 2:y1, x0:x1] = [30, 30, 30]
            arr[y0:y1, x0:x0 + 2] = [30, 30, 30]
            arr[y0:y1, x1 - 2:x1] = [30, 30, 30]
        arr[170:172, 220:360] = [30, 30, 30]
        p = tmp_path / "diagram.png"
        Image.fromarray(arr).save(p)
        lane, why = classify.choose_lane(str(p), "png")
        assert lane == "measure"
        assert "structured" in why

    def test_unstructured_prose_image_defaults_to_measure(self, tmp_path):
        import numpy as np
        from PIL import Image

        rng = np.random.default_rng(7)
        arr = np.full((600, 500, 3), 255, dtype=np.uint8)
        for row_idx in range(12):
            y = 60 + row_idx * 36
            x = 50
            while x < 430:
                word_w = int(rng.integers(14, 34))
                gap_w = int(rng.integers(7, 14))
                if x + word_w < 440:
                    arr[y:y + 10, x:x + word_w] = [25, 25, 25]
                x += word_w + gap_w
        p = tmp_path / "prose.png"
        Image.fromarray(arr).save(p)
        lane, _ = classify.choose_lane(str(p), "png")
        assert lane == "measure"
        lane_exp, _ = classify.choose_lane(str(p), "png", vision_lane="regenerate")
        assert lane_exp == "regenerate"

    def test_noisy_two_tone_photo_defaults_to_measure(self, tmp_path):
        import numpy as np
        from PIL import Image

        rng = np.random.default_rng(42)
        sky = np.clip(np.array([135, 190, 235]) + rng.normal(0, 12, (200, 600, 3)), 0, 255)
        field = np.clip(np.array([70, 130, 60]) + rng.normal(0, 14, (200, 600, 3)), 0, 255)
        photo = np.concatenate([sky, field], axis=0).astype(np.uint8)
        p = tmp_path / "photo.png"
        Image.fromarray(photo).save(p)
        lane, _ = classify.choose_lane(str(p), "png")
        assert lane == "measure"

    def test_scanned_structured_ui_pdf_goes_to_measure(self, tmp_path):
        import numpy as np
        from PIL import Image

        arr = np.full((600, 800, 3), [244, 250, 251], dtype=np.uint8)
        arr[0:64, :] = [0, 127, 153]
        arr[100:280, 60:740] = [255, 255, 255]
        arr[310:520, 60:740] = [255, 255, 255]
        buf = io.BytesIO()
        Image.fromarray(arr).save(buf, "PNG")
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=446)
        page.insert_image(page.rect, stream=buf.getvalue())
        pdf_p = tmp_path / "scanned_ui.pdf"
        doc.save(str(pdf_p))
        lane, why = classify.choose_lane(str(pdf_p), "pdf")
        assert lane == "measure"
        assert "structured" in why

