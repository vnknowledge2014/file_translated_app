"""Tests for the output verifier.

The verifier is the ruler used to decide whether a pipeline change helped, so it
has to be trustworthy before any score it produces means anything. Each case
below pins a failure that was actually observed in a run.
"""

import pytest

pymupdf = pytest.importorskip("pymupdf", reason="verifier needs PyMuPDF")
pytest.importorskip("numpy", reason="layout check needs numpy")

from infitrans.engine import verify  # noqa: E402


def _pdf(path, pages, text="hello", colour=None):
    """Build a PDF from a list of (width, height) pages."""
    doc = pymupdf.open()
    for w, h in pages:
        p = doc.new_page(width=w, height=h)
        if colour:
            p.draw_rect(pymupdf.Rect(0, 0, w, h), color=None, fill=colour)
        p.insert_text((20, 40), text, fontsize=14)
    doc.save(str(path))
    return str(path)


def _png(path, size, colour=(255, 255, 255)):
    from PIL import Image

    Image.new("RGB", size, colour).save(path)
    return str(path)


class TestGeometry:
    def test_identical_pages_pass(self, tmp_path):
        a = _pdf(tmp_path / "a.pdf", [(595, 842), (842, 595)])
        b = _pdf(tmp_path / "b.pdf", [(595, 842), (842, 595)])
        c = verify.check_geometry(a, b)
        assert c.passed and c.score == 1.0

    def test_extra_page_fails(self, tmp_path):
        """A stray CSS page-break added a third sheet to a 2-page source."""
        a = _pdf(tmp_path / "a.pdf", [(595, 842), (595, 842)])
        b = _pdf(tmp_path / "b.pdf", [(595, 842), (595, 842), (595, 842)])
        c = verify.check_geometry(a, b)
        assert not c.passed and c.score == 0.0
        assert "page count" in c.detail

    def test_letter_instead_of_source_size_fails(self, tmp_path):
        """print-to-pdf emits US Letter unless an @page rule says otherwise."""
        a = _pdf(tmp_path / "a.pdf", [(720, 405)])
        b = _pdf(tmp_path / "b.pdf", [(612, 792)])
        c = verify.check_geometry(a, b)
        assert not c.passed
        assert "612x792" in c.detail

    def test_mixed_orientation_is_compared_per_page(self, tmp_path):
        a = _pdf(tmp_path / "a.pdf", [(595, 842), (842, 595), (720, 405)])
        b = _pdf(tmp_path / "b.pdf", [(595, 842), (595, 842), (720, 405)])
        c = verify.check_geometry(a, b)
        assert not c.passed, "a rotated middle page must be caught"
        assert "p1" in c.detail

    def test_image_dimensions_are_compared(self, tmp_path):
        """The measure lane returned 2000x1126 for a 1440x2755 source."""
        a = _png(tmp_path / "a.png", (1440, 2755))
        b = _png(tmp_path / "b.png", (2000, 1126))
        assert not verify.check_geometry(a, b).passed


class TestResidue:
    def test_translated_output_passes(self):
        c = verify.check_residue("Thủ tục bắt đầu trợ cấp cho người cao tuổi", "ja")
        assert c.passed and c.score == 1.0

    def test_untranslated_output_fails(self):
        """The model reproduced the page perfectly and translated nothing."""
        c = verify.check_residue("高年齢雇用継続給付金の開始手続", "ja")
        assert not c.passed
        assert c.score < 1.0

    def test_a_few_retained_terms_are_tolerated(self):
        latin = "Ma so nhan vien la 1234567 va ten cong ty duoc giu nguyen " * 4
        c = verify.check_residue(latin + "株式", "ja")
        assert c.passed, "a product name left in source script must not fail the page"

    def test_empty_output_fails(self):
        assert not verify.check_residue("", "ja").passed

    def test_unknown_language_is_not_scored(self):
        c = verify.check_residue("anything", "xx")
        assert c.passed and "no script profile" in c.detail


class TestAssets:
    def test_no_assets_in_source(self):
        assert verify.check_assets(0, 0).passed

    def test_all_placed(self):
        assert verify.check_assets(3, 3).passed

    def test_missing_asset_fails_proportionally(self):
        """A logo the model redrew instead of reusing is a missing asset."""
        c = verify.check_assets(4, 3)
        assert not c.passed
        assert c.score == pytest.approx(0.75)


class TestLayout:
    def test_identical_pages_score_perfectly(self, tmp_path):
        a = _pdf(tmp_path / "a.pdf", [(400, 400)], colour=(0, 0.5, 0.6))
        b = _pdf(tmp_path / "b.pdf", [(400, 400)], colour=(0, 0.5, 0.6))
        c = verify.check_layout(a, b)
        assert c.passed and c.score > 0.99

    def test_lost_background_fill_is_caught(self, tmp_path):
        """A teal navigation bar covered with white."""
        a = _pdf(tmp_path / "a.pdf", [(400, 400)], colour=(0, 0.5, 0.6))
        b = _pdf(tmp_path / "b.pdf", [(400, 400)], colour=(1, 1, 1))
        c = verify.check_layout(a, b)
        assert not c.passed
        # The defect is named, not indexed: which band, where, what colour.
        assert "band" in c.detail and "rgb=(0,127,153)" in c.detail

    def test_reflowed_text_is_not_reported_as_a_difference(self, tmp_path):
        """Reflow is the point of the regenerate lane, not a defect."""
        a = _pdf(tmp_path / "a.pdf", [(400, 400)], text="short")
        b = _pdf(tmp_path / "b.pdf", [(400, 400)], text="a somewhat longer line")
        assert verify.check_layout(a, b).passed

    def test_page_count_mismatch_is_not_comparable(self, tmp_path):
        a = _pdf(tmp_path / "a.pdf", [(400, 400)])
        b = _pdf(tmp_path / "b.pdf", [(400, 400), (400, 400)])
        c = verify.check_layout(a, b)
        assert not c.passed and c.score == 0.0


class TestReport:
    def test_an_untranslated_copy_has_perfect_layout_but_fails(self, tmp_path):
        """The case that justifies checking all four dimensions.

        A page copied verbatim scores perfectly on geometry, assets and layout.
        Only the residue check knows nothing was translated — so similarity
        alone would rank the untranslated copy as the best possible output.
        """
        a = _pdf(tmp_path / "a.pdf", [(400, 400)])
        # The text is supplied rather than read back: PyMuPDF's base-14 fonts
        # carry no CJK glyphs, so a fixture PDF cannot hold Japanese. This is
        # also how the pipeline calls it for image output, which has no text
        # layer to read at all.
        r = verify.verify_document(
            a, a, "ja", output_text="高年齢雇用継続給付金の開始手続"
        )
        names = {c.name: c for c in r.checks}
        assert names["geometry"].passed
        assert names["layout"].score > 0.99
        assert not names["residue"].passed
        assert not r.passed, "a verbatim copy must never pass"

    def test_report_serialises_for_the_job_record(self, tmp_path):
        a = _pdf(tmp_path / "a.pdf", [(400, 400)])
        d = verify.verify_document(a, a, "vi", output_text="xin chao").as_dict()
        assert set(d) == {"passed", "score", "checks"}
        assert {c["name"] for c in d["checks"]} == {
            "geometry",
            "residue",
            "assets",
            "layout",
            "divergence",
            "rhythm",
        }
        assert all(0.0 <= c["score"] <= 1.0 for c in d["checks"])

    def test_summary_is_readable(self, tmp_path):
        a = _pdf(tmp_path / "a.pdf", [(400, 400)])
        text = verify.verify_document(a, a, "vi", output_text="xin chao").summary()
        assert "overall" in text and "geometry" in text


class TestDivergence:
    """The output must differ from the source, or nothing was translated.

    Every other check rewards resemblance, so without this one a verbatim copy
    is the highest-scoring output the verifier can produce.
    """

    def test_verbatim_copy_fails(self, tmp_path):
        a = _pdf(tmp_path / "a.pdf", [(400, 400)], text="unchanged")
        c = verify.check_divergence(a, a)
        assert not c.passed and c.score == 0.0
        assert "reproduced" in c.detail

    def test_genuinely_translated_page_passes(self, tmp_path):
        a = _pdf(tmp_path / "a.pdf", [(400, 400)], colour=(1, 1, 1), text="x")
        b = _pdf(tmp_path / "b.pdf", [(400, 400)], colour=(0, 0.4, 0.7), text="y")
        assert verify.check_divergence(a, b).passed

    def test_the_worst_page_decides(self, tmp_path):
        """One reproduced page inside a translated document is still a failure."""
        a = _pdf(tmp_path / "a.pdf", [(400, 400), (400, 400)], colour=(1, 1, 1))
        doc = pymupdf.open()
        p0 = doc.new_page(width=400, height=400)
        p0.draw_rect(pymupdf.Rect(0, 0, 400, 400), color=None, fill=(0, 0.4, 0.7))
        p1 = doc.new_page(width=400, height=400)  # page 1: a verbatim copy
        p1.draw_rect(pymupdf.Rect(0, 0, 400, 400), color=None, fill=(1, 1, 1))
        p1.insert_text((20, 40), "hello", fontsize=14)
        doc.save(str(tmp_path / "b.pdf"))
        c = verify.check_divergence(a, str(tmp_path / "b.pdf"))
        assert not c.passed
        assert "p1" in c.detail, "must name the page that was not translated"

    def test_page_count_mismatch_is_not_comparable(self, tmp_path):
        a = _pdf(tmp_path / "a.pdf", [(400, 400)])
        b = _pdf(tmp_path / "b.pdf", [(400, 400), (400, 400)])
        assert not verify.check_divergence(a, b).passed

    def test_a_copy_is_caught_even_when_the_text_looks_translated(self, tmp_path):
        """The regression this check exists for.

        A regenerate run returned the Japanese page essentially pixel for pixel
        (mean difference 0.0024) while the caller passed perfectly good
        Vietnamese as `output_text`. Residue read the text and passed it;
        geometry, assets and layout all rewarded the resemblance; the report
        scored 1.000 and ranked it the best of four outputs.

        Text alone cannot catch this, because an image output has no text layer
        and the caller supplies whatever it believes it produced.
        """
        a = _pdf(tmp_path / "a.pdf", [(400, 400)])
        r = verify.verify_document(
            a, a, "ja", output_text="Thu tuc bat dau tro cap cho nguoi cao tuoi"
        )
        names = {c.name: c for c in r.checks}
        assert names["residue"].passed, "text alone gives this output a clean bill"
        assert names["geometry"].passed and names["layout"].score > 0.99
        assert not names["divergence"].passed, "only the pixels reveal the copy"
        assert not r.passed
