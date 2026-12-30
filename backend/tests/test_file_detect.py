"""Tests for app.utils.file_detect — detect_file_type()."""

from app.utils.file_detect import detect_file_type, get_supported_types


class TestDetectFileType:
    """Feature: Detect supported document file types."""

    def test_docx(self):
        assert detect_file_type("report.docx") == "docx"

    def test_xlsx(self):
        assert detect_file_type("data.xlsx") == "xlsx"

    def test_pptx(self):
        assert detect_file_type("slides.pptx") == "pptx"

    def test_pdf(self):
        """PDF is handled by the vision pipeline (agent/vision.py).

        It was briefly rejected here: the type was advertised while no extractor
        existed, so uploads were billed and queued only to fail mid-pipeline.
        """
        assert detect_file_type("manual.pdf") == "pdf"

    def test_images(self):
        for name, expected in [
            ("scan.png", "png"),
            ("photo.jpg", "jpg"),
            ("photo.jpeg", "jpeg"),
            ("shot.webp", "webp"),
            ("fax.tiff", "tiff"),
        ]:
            assert detect_file_type(name) == expected

    def test_md(self):
        assert detect_file_type("README.md") == "md"

    def test_txt(self):
        assert detect_file_type("notes.txt") == "txt"

    def test_csv(self):
        assert detect_file_type("data.csv") == "csv"

    def test_svg_and_html(self):
        assert detect_file_type("diagram.svg") == "svg"
        assert detect_file_type("page.html") == "html"
        assert detect_file_type("legacy.htm") == "htm"

    def test_truly_unsupported_extension(self):
        """Scenario: Unknown extension → None"""
        assert detect_file_type("archive.zip") is None

    def test_unsupported_exe(self):
        assert detect_file_type("virus.exe") is None

    def test_case_insensitive_upper(self):
        """Scenario: .DOCX → 'docx'"""
        assert detect_file_type("FILE.DOCX") == "docx"

    def test_case_insensitive_mixed(self):
        assert detect_file_type("data.XlSx") == "xlsx"

    def test_path_with_dirs(self):
        """Scenario: Full path → only extension matters"""
        assert detect_file_type("/data/uploads/2026/report.docx") == "docx"

    def test_empty_string(self):
        assert detect_file_type("") is None

    def test_none(self):
        assert detect_file_type(None) is None

    def test_no_extension(self):
        assert detect_file_type("Makefile") is None


class TestGetSupportedTypes:
    """Feature: List all supported file types."""

    def test_returns_set(self):
        types = get_supported_types()
        assert isinstance(types, set)

    def test_contains_every_processable_type(self):
        types = get_supported_types()
        for t in ("docx", "xlsx", "pptx", "epub", "svg", "html", "htm", "md", "txt", "csv"):
            assert t in types, f"deterministic type {t} missing"
        for t in ("pdf", "png", "jpg", "jpeg", "webp", "tiff"):
            assert t in types, f"vision type {t} missing"
        assert len(types) == 16

    def test_advertised_types_all_have_a_handler(self):
        """The advertised set must match what the pipeline can actually process.

        This invariant is the one that broke before: "pdf" was advertised with
        no extractor behind it, so every PDF upload was billed and then failed.
        """
        from app.agent.extractor import EXTRACTORS
        from app.utils.file_detect import VISION_TYPES

        for t in get_supported_types():
            assert t in EXTRACTORS or t in VISION_TYPES, f"{t} has no handler"

    def test_returns_copy(self):
        """Scenario: Modifying returned set doesn't affect original"""
        types = get_supported_types()
        types.add("zip")
        assert "zip" not in get_supported_types()
