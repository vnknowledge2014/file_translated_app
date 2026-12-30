"""Tests for the vision pipeline's deterministic stages.

Everything here runs without a model. The model's only job is to return text;
these are the stages that decide geometry and reject unsound output, so they are
the ones that must not regress.
"""

import pytest

pymupdf = pytest.importorskip("pymupdf", reason="vision pipeline needs PyMuPDF")

from infitrans.engine import vision  # noqa: E402


def _mk_page(spans):
    """Build a one-page PDF containing the given (text, x, y, size) spans."""
    doc = pymupdf.open()
    page = doc.new_page(width=400, height=300)
    for text, x, y, size in spans:
        fontname = "japan" if any(ord(c) > 127 for c in text) else "helv"
        page.insert_text((x, y), text, fontsize=size, fontname=fontname)
    # Round-trip so the spans come back through the same reader the app uses.
    return pymupdf.open("pdf", doc.tobytes())[0]


class TestParseTranslations:
    """The cloud models ignore Ollama's `format` option, so nothing is trusted."""

    def test_schema_shape(self):
        raw = '{"items":[{"id":0,"target":"A"},{"id":1,"target":"B"}]}'
        assert vision.parse_translations(raw) == {0: "A", 1: "B"}

    def test_flat_map_shape(self):
        assert vision.parse_translations('{"0":"A","1":"B"}') == {0: "A", 1: "B"}

    def test_hallucinated_key_is_salvaged(self):
        """gemma4:31b-cloud has emitted keys like "8 the-end)"."""
        assert vision.parse_translations('{"0":"A","1 the-end)":"B"}') == {
            0: "A",
            1: "B",
        }

    def test_markdown_fenced(self):
        raw = '```json\n{"items":[{"id":0,"target":"A"}]}\n```'
        assert vision.parse_translations(raw) == {0: "A"}

    def test_prose_fallback(self):
        assert vision.parse_translations('Here:\n[0] "A"\n[1] "B"') == {0: "A", 1: "B"}

    def test_unparseable_yields_nothing(self):
        """Better to place nothing than to place garbage."""
        assert vision.parse_translations("I cannot read this image.") == {}


class TestApplyTranslations:
    def _units(self, n=3):
        return [
            vision.Unit(id=i, text=f"src{i}", bbox=[0, 0, 10, 10], size=10)
            for i in range(n)
        ]

    def test_unknown_id_is_discarded(self):
        """A hallucinated id must never overwrite an unrelated box."""
        units = self._units()
        vision.apply_translations(units, {0: "ok", 99: "HALLUCINATED"})
        assert units[0].translated == "ok"
        assert all(u.translated != "HALLUCINATED" for u in units)

    def test_missing_unit_keeps_source_text(self):
        """An omission must degrade to untranslated, never to a blank box."""
        units = self._units()
        missing = vision.apply_translations(units, {0: "ok"})
        assert missing == [1, 2]
        assert units[1].translated == "src1"

    def test_blank_translation_counts_as_missing(self):
        units = self._units(1)
        assert vision.apply_translations(units, {0: "   "}) == [0]
        assert units[0].translated == "src0"

    def test_long_translation_is_not_treated_as_missing(self):
        """Character ratio measures the language pair, not a defect.

        An earlier version re-asked for anything 3x longer than the source. On
        the sample corpus that flagged nine units across two pages and every one
        was correct — 構成案 → "Đề xuất cấu hình" is 5.3x, because kanji are
        dense and Vietnamese is not. It cost a wasted request per page and
        marked clean pages for review. Whether text fits is measured for real by
        typeset_page, which shrinks to fit and counts what hits the floor.
        """
        units = self._units(1)
        assert vision.apply_translations(units, {0: "Đề xuất cấu hình " * 5}) == []
        assert units[0].translated.startswith("Đề xuất")


class TestGrounding:
    def test_has_text_layer_true_for_real_text(self):
        page = _mk_page([(f"word{i}", 20, 30 + i * 20, 11) for i in range(10)])
        assert vision.has_text_layer(page) is True

    def test_has_text_layer_false_for_a_stamped_scan(self):
        """One stray span (a page number over a scan) must not qualify."""
        page = _mk_page([("12", 20, 30, 11)])
        assert vision.has_text_layer(page) is False

    def test_ground_pdf_page_measures_geometry(self):
        page = _mk_page([("Hello", 20, 40, 12), ("World", 20, 80, 12)])
        units = vision.ground_pdf_page(page)
        assert len(units) == 2
        for u in units:
            x0, y0, x1, y1 = u.bbox
            assert x1 > x0 and y1 > y0, "bbox must be non-degenerate"
            assert u.size > 0

    def test_adjacent_spans_on_one_line_merge(self):
        """Words on a shared baseline become one unit, not several."""
        page = _mk_page([("Hello", 20, 40, 12), ("World", 55, 40, 12)])
        units = vision.ground_pdf_page(page)
        assert len(units) == 1
        assert "Hello" in units[0].text and "World" in units[0].text

    def test_distant_spans_stay_separate(self):
        """Separate diagram cells must not collapse into one wide box.

        Letting the model group spans produced exactly this failure: merged
        bounding boxes unioned across cells and the text ran over the artwork.
        """
        page = _mk_page([("Left", 20, 40, 12), ("Right", 320, 40, 12)])
        units = vision.ground_pdf_page(page)
        assert len(units) == 2

    def test_headings_do_not_absorb_body_text(self):
        page = _mk_page([("Title", 20, 40, 24), ("body", 90, 40, 9)])
        assert len(vision.ground_pdf_page(page)) == 2


class TestReadingOrder:
    """Mixed Latin/CJK runs sit ~1pt apart; ordering must survive that."""

    def _spans(self, items):
        return [
            {"bbox": list(b), "size": sz, "color": 0, "text": t} for t, b, sz in items
        ]

    def test_baseline_jitter_does_not_reorder_a_line(self):
        """The "SSO(専用)" bug: sorting on the raw top edge split the label.

        The CJK span sits 1pt higher than the Latin around it, so it sorted
        first, the left-to-right scan saw a negative gap, and the parenthetical
        was stranded in a box of its own.
        """
        spans = self._spans(
            [
                ("SSO(", (526, 102, 555, 114), 12),
                ("専用", (555, 101, 579, 113), 12),
                (")", (579, 102, 583, 114), 12),
            ]
        )
        assert [s["text"] for s in vision._reading_order(spans)] == [
            "SSO(",
            "専用",
            ")",
        ]

    def test_alternating_fonts_stay_on_one_line(self):
        """The "800,000(" bug: bucketing centres split at band boundaries.

        Real spans from 初期構築費用：800,000円(税別), where the Gothic and Arial
        runs differ by 1.1pt and straddled adjacent buckets.
        """
        spans = self._spans(
            [
                ("初期構築費用：", (103.3, 334.3, 194.3, 348.3), 14),
                ("800,000", (195.9, 335.4, 246.5, 349.4), 14),
                ("円", (246.5, 334.3, 260.5, 348.3), 14),
                ("(", (260.7, 335.4, 265.4, 349.4), 14),
                ("税別", (265.4, 334.3, 293.4, 348.3), 14),
                (")", (293.9, 335.4, 298.6, 349.4), 14),
            ]
        )
        merged = vision._cluster_horizontal(spans)
        assert len(merged) == 1, [m["text"] for m in merged]
        assert merged[0]["text"] == "初期構築費用：800,000円(税別)"

    def test_separate_lines_stay_separate(self):
        spans = self._spans(
            [
                ("second", (20, 60, 60, 74), 12),
                ("first", (20, 40, 60, 54), 12),
            ]
        )
        assert [s["text"] for s in vision._reading_order(spans)] == ["first", "second"]


class TestOrphanPunctuation:
    def _units(self, items):
        return [
            {"bbox": list(b), "size": sz, "color": 0, "text": t} for t, b, sz in items
        ]

    def test_bracket_joins_its_label_on_the_same_line(self):
        units = self._units(
            [("Hexabase", (35, 295, 88, 307), 12), (")", (89, 295, 95, 307), 12)]
        )
        out = vision._absorb_orphan_punctuation(units)
        assert len(out) == 1
        assert out[0]["text"] == "Hexabase)"

    def test_opening_bracket_leads_its_label(self):
        units = self._units(
            [("（", (27, 295, 33, 307), 12), ("Hexabase", (35, 295, 88, 307), 12)]
        )
        out = vision._absorb_orphan_punctuation(units)
        assert len(out) == 1
        assert out[0]["text"] == "（Hexabase"

    def test_bracket_never_crosses_to_another_line(self):
        """An earlier version chose the nearest neighbour in 2-D.

        That pulled brackets onto the line above or below and tore
        初期構築費用：800,000円(税別) into "800,000()" and "円税別)".
        """
        units = self._units(
            [
                ("上の行", (100, 330, 200, 344), 14),
                (")", (100, 350, 106, 364), 14),  # directly below, different line
            ]
        )
        out = vision._absorb_orphan_punctuation(units)
        assert len(out) == 2, "punctuation must not jump lines"

    def test_distant_ellipsis_is_left_alone(self):
        """A standalone diagram placeholder has no owner to join."""
        units = self._units(
            [("Box", (20, 40, 60, 54), 12), ("・・・", (300, 40, 340, 54), 12)]
        )
        assert len(vision._absorb_orphan_punctuation(units)) == 2


class TestUnit:
    def test_packed_colour_unpacks_to_rgb(self):
        u = vision.Unit(id=0, text="x", bbox=[0, 0, 1, 1], size=10, color=0xFF8000)
        r, g, b = u.rgb
        assert (round(r, 2), round(g, 2), round(b, 2)) == (1.0, 0.5, 0.0)


class TestPageReport:
    def test_missing_units_force_review(self):
        assert vision.PageReport(page=0, units=100, missing=[1]).needs_review

    def test_heavy_clipping_forces_review(self):
        assert vision.PageReport(page=0, units=100, clipped=10).needs_review

    def test_clean_page_does_not(self):
        assert not vision.PageReport(page=0, units=100, clipped=1).needs_review


class TestFontResolution:
    def test_missing_font_raises_rather_than_rendering_blanks(self, monkeypatch):
        """A Latin-only fallback would silently blank CJK and Vietnamese."""
        from infitrans.config import settings

        monkeypatch.setattr(settings, "VISION_FONT_PATH", "/nonexistent.ttf")
        monkeypatch.setattr(vision.os.path, "exists", lambda p: False)
        with pytest.raises(vision.VisionUnavailableError, match="No Unicode font"):
            vision.resolve_font()


class TestTypeset:
    def test_translation_replaces_source_and_keeps_position(self):
        page = _mk_page([("こんにちは", 20, 40, 12)])
        units = vision.ground_pdf_page(page)
        if not units:
            pytest.skip("no CJK-capable base font in this PDF backend")
        original_bbox = list(units[0].bbox)
        units[0].translated = "Xin chao"

        try:
            font = vision.resolve_font()
        except vision.VisionUnavailableError as exc:
            pytest.skip(str(exc))

        vision.typeset_page(page, units, font)
        # insert_textbox wraps inside the measured box, so compare on words
        # rather than the exact string.
        words = page.get_text().split()
        assert words == ["Xin", "chao"], f"unexpected page text: {words}"

        rebuilt = vision.ground_pdf_page(page)
        assert rebuilt, "page must still contain text"
        # Placed within the measured box, not relocated.
        assert abs(rebuilt[0].bbox[0] - original_bbox[0]) < 5
        assert abs(rebuilt[0].bbox[1] - original_bbox[1]) < 5


class TestListMarkers:
    """Bullets belong to their own line."""

    def _units(self, items):
        return [
            {"bbox": list(b), "size": sz, "color": 0, "text": t} for t, b, sz in items
        ]

    def test_stacked_bullets_do_not_merge(self):
        """Two markers on consecutive lines became one tall "○○" box, and the
        second sub-bullet lost its marker."""
        units = self._units(
            [("○", (77, 247, 85, 261), 14), ("○", (77, 262, 85, 276), 14)]
        )
        out = vision._cluster_vertical(units)
        assert len(out) == 2
        assert all(u["text"].strip() == "○" for u in out)

    def test_wrapped_text_still_merges_vertically(self):
        """The guard must not disable vertical clustering for real text."""
        units = self._units(
            [("コン", (200, 175, 253, 195), 14), ("テナ", (200, 196, 253, 216), 14)]
        )
        out = vision._cluster_vertical(units)
        assert len(out) == 1
        assert out[0]["text"] == "コンテナ"


@pytest.fixture(autouse=True)
def _stub_background(monkeypatch):
    """_background_at reads real PNG bytes; the covering test passes none."""
    monkeypatch.setattr(vision, "_background_at", lambda *a, **k: (1.0, 1.0, 1.0))


class TestRasterPath:
    """Path B: a scanned page has no text layer, only pixels."""

    def test_raster_units_carry_no_source_text(self):
        """ground_raster locates ink; it does not read it.

        This is why read_regions exists. Handing these units to read_units()
        asks the model to translate empty strings, which shipped first and
        produced a page that came back entirely untranslated.
        """
        import numpy as np

        gray = np.full((200, 400), 255, dtype=np.uint8)
        gray[40:60, 30:200] = 0  # one dark band = one text region
        units = vision.ground_raster(gray, 0)
        assert units, "a clear ink band must be detected"
        assert all(u.text == "" for u in units)

    def test_textless_region_is_not_covered(self):
        """A region the model read as empty is a bullet, rule or icon.

        Covering it erases artwork and puts nothing back — which stripped every
        list marker off the page.
        """
        page = _mk_page([("x", 20, 40, 12)])
        translated = vision.Unit(id=0, text="", bbox=[20, 30, 80, 45], size=12)
        translated.translated = "Xin chao"
        empty = vision.Unit(id=1, text="", bbox=[20, 60, 30, 75], size=12)
        empty.translated = ""

        drawn = []
        page.draw_rect = lambda rect, **kw: drawn.append(rect)  # type: ignore[assignment]

        try:
            font = vision.resolve_font()
        except vision.VisionUnavailableError as exc:
            pytest.skip(str(exc))
        vision.typeset_page(
            page, [translated, empty], font, page_png=b"", dpi=200
        )
        assert len(drawn) == 1, "only the replaced region may be covered"


class TestOutputSizeContract:
    """The output must have the same page size as the input.

    Two Chromium defaults break this and both were shipped before being caught:
    --print-to-pdf ignores content size and emits US Letter, and an oversized
    --window-size hangs, which an earlier fix "solved" by silently delivering a
    smaller image.
    """

    def test_page_rule_carries_the_source_size(self):
        from infitrans.engine import regenerate as R

        html = R._page_wrapper(720.0, 405.0, ["<p>x</p>"])
        assert "@page" in html
        assert "720.00pt 405.00pt" in html
        assert "class='pg'" in html

    def test_large_page_is_laid_out_smaller_but_returned_full_size(self, tmp_path):
        """A big scan must come back at its own size, not the layout cap."""
        from PIL import Image

        from infitrans.engine import regenerate as R

        try:
            R.resolve_browser()
        except R.RegenerateUnavailableError:
            pytest.skip("no headless Chromium on this machine")

        w, h = 2480, 3508  # A4 at 300dpi — above the layout cap
        assert max(w, h) > R._MAX_LAYOUT, "fixture must exceed the cap to be meaningful"
        out = str(tmp_path / "big.png")
        R.render(
            "<html><body style='margin:0'><div style='background:#c00;"
            "width:100%;height:100%'></div></body></html>",
            out, w, h, as_pdf=False,
        )
        with Image.open(out) as im:
            assert im.size == (w, h), f"output {im.size} != source ({w}, {h})"

    def test_small_page_needs_no_scaling(self, tmp_path):
        from PIL import Image

        from infitrans.engine import regenerate as R

        try:
            R.resolve_browser()
        except R.RegenerateUnavailableError:
            pytest.skip("no headless Chromium on this machine")

        out = str(tmp_path / "small.png")
        R.render("<html><body>x</body></html>", out, 800, 600, as_pdf=False)
        with Image.open(out) as im:
            assert im.size == (800, 600)
