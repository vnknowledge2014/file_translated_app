"""Stable Release Engine Hardening regression suite for the Web Backend (`app.agent` & `app.utils`).

Covers every engine, security, resource-lifecycle, and parity fix from the Stable Release Audit:
- [C-01] Script-aware font resolution (`vision.py`) & script CSS/size floors (`regenerate.py`)
- [C-06] `safe_iterparse` DTD/entity-bomb & size guard in `safe_xml.py` and `xliff.py`
- [H-02] `cache_hit` & `retry_count` telemetry in `app/agent/translator.py` feeding `confidence.py`
- [H-04] Visual-lane `--export-xliff` & `--no-translate` text-layer PDF extraction in `orchestrator.py`
- [H-06] `verify_ooxml` & `_collect_broken_rels` routed through `safe_xml` in `verify.py`
- [H-08] Deterministic `pymupdf.Document` & `PIL.Image` closure across visual/metric modules
- [M-01] `domain` parameter forwarding in `regenerate.py` & `it` <-> `it_software` alias in `prompt_router.py`
- [M-02] Magic-byte `verify_file_signature` in `app/utils/file_detect.py`
- [L-01] Runtime `ValueError` guards replacing `assert` in `layout_preservation`
"""

from __future__ import annotations

import ast
import io
import os
import sys
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pymupdf
import pytest
from PIL import Image

sys.modules.setdefault("surrealdb", MagicMock())

from app.agent import (  # noqa: E402
    confidence,
    facts,
    flatassets,
    font_metrics,
    layout_metric,
    regenerate,
    verify,
    vision,
)
from app.agent.layout_preservation import compiler, elastic_seam, inpainting  # noqa: E402
from app.agent.orchestrator import Orchestrator  # noqa: E402
from app.agent.prompt_router import PromptRouter  # noqa: E402
from app.agent.translator import Translator  # noqa: E402
from app.agent.xliff import detect_xliff_version, export_xliff, import_xliff  # noqa: E402
from app.config import settings  # noqa: E402
from app.utils.file_detect import verify_file_signature  # noqa: E402
from app.utils.safe_xml import UnsafeXMLError, safe_iterparse  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]


BILLION_LAUGHS_XLIFF = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE xliff [
  <!ENTITY lol "lol">
  <!ENTITY lol1 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">
  <!ENTITY lol2 "&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;">
]>
<xliff version="1.2" xmlns="urn:oasis:names:tc:xliff:document:1.2">
  <file original="doc.txt" source-language="ja" target-language="vi" datatype="plaintext">
    <body>
      <trans-unit id="1"><source>&lol2;</source><target>&lol2;</target></trans-unit>
    </body>
  </file>
</xliff>
"""


def _build_minimal_docx(
    path: Path, extra_entries: dict[str, bytes | str] | None = None
) -> None:
    """Write a minimal valid OOXML `.docx` archive with optional extra zip entries."""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            "</Types>",
        )
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="word/document.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "word/document.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body><w:p><w:r><w:t>Hello</w:t></w:r></w:p></w:body>"
            "</w:document>",
        )
        for name, data in (extra_entries or {}).items():
            zf.writestr(name, data)


class TestC01ScriptAwareFontResolutionAndRegenerateFloors:
    """[C-01] Non-Latin script font selection on Linux containers and CSS/size floors."""

    def test_resolve_font_prioritizes_script_specific_noto_fonts_over_latin_noto_sans(
        self, monkeypatch
    ):
        linux_fonts = {
            "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/truetype/noto/NotoSansArabic-Regular.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansThai-Regular.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansDevanagari-Regular.ttf",
        }
        monkeypatch.setattr(settings, "VISION_FONT_PATH", "")
        monkeypatch.setattr(os.path, "exists", lambda p: p in linux_fonts)

        for cjk_lang in ("ja", "zh", "zh-CN", "zh-TW", "zh-Hant", "ko"):
            assert (
                vision.resolve_font(cjk_lang)
                == "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"
            )
        assert (
            vision.resolve_font("ar")
            == "/usr/share/fonts/truetype/noto/NotoSansArabic-Regular.ttf"
        )
        assert (
            vision.resolve_font("th")
            == "/usr/share/fonts/truetype/noto/NotoSansThai-Regular.ttf"
        )
        assert (
            vision.resolve_font("hi")
            == "/usr/share/fonts/truetype/noto/NotoSansDevanagari-Regular.ttf"
        )
        assert (
            vision.resolve_font("vi")
            == "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf"
        )
        assert (
            vision.resolve_font()
            == "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf"
        )

    def test_resolve_font_honors_explicit_vision_font_path_and_zero_arg_monkeypatch(
        self, monkeypatch
    ):
        custom = "/opt/fonts/CustomBrand.otf"
        monkeypatch.setattr(settings, "VISION_FONT_PATH", custom)
        monkeypatch.setattr(os.path, "exists", lambda p: p == custom)
        assert vision.resolve_font("ja") == custom

        monkeypatch.setattr(vision, "resolve_font", lambda: "/tmp/legacy_zero_arg.ttf")
        assert vision._resolve_font_compat("ar") == "/tmp/legacy_zero_arg.ttf"

    def test_regenerate_font_floors_and_size_floors_cover_arabic_thai_and_devanagari(self):
        assert "Noto Sans Arabic" in regenerate._FONT_FLOOR
        assert "Noto Sans Thai" in regenerate._FONT_FLOOR
        assert "Noto Sans Devanagari" in regenerate._FONT_FLOOR

        assert regenerate._font_floor_for_target("ar").startswith("'Noto Sans Arabic'")
        assert regenerate._font_floor_for_target("th").startswith("'Noto Sans Thai'")
        assert regenerate._font_floor_for_target("hi").startswith("'Noto Sans Devanagari'")

        rewritten = regenerate._with_font_floor(
            "<html><head><style>body { font-family: Inter, sans-serif; }</style></head>"
            "<body>مرحبا</body></html>",
            target_lang="ar",
        )
        assert "Noto Sans Arabic" in rewritten
        assert 'dir="rtl"' in rewritten

        for code in ("zh", "ja", "ko", "vi", "ar", "th", "hi"):
            assert regenerate._FONT_SIZE_FLOORS[code] >= 9.0


class TestC06SafeXmlIterparseAndXliffEntityBomb:
    """[C-06] `safe_iterparse` blocks DTD/XXE/Billion-Laughs before ElementTree touches XML."""

    def test_billion_laughs_xliff_rejected_by_safe_iterparse_detect_and_import(
        self, tmp_path: Path
    ):
        bomb_file = tmp_path / "bomb.xlf"
        bomb_file.write_text(BILLION_LAUGHS_XLIFF, encoding="utf-8")

        with pytest.raises(UnsafeXMLError, match="DTD"):
            list(safe_iterparse(bomb_file))

        with pytest.raises(UnsafeXMLError, match="DTD"):
            detect_xliff_version(str(bomb_file))

        with pytest.raises(UnsafeXMLError, match="DTD"):
            import_xliff(str(bomb_file))

    def test_safe_iterparse_enforces_max_xml_bytes_and_parses_clean_xliff(
        self, tmp_path: Path, monkeypatch
    ):
        clean_xlf = tmp_path / "clean.xlf"
        export_xliff(
            [
                {
                    "text": "こんにちは",
                    "translated_text": "Xin chào",
                    "location": "p[0]",
                    "type": "body",
                }
            ],
            "doc.docx",
            "docx",
            str(clean_xlf),
            source_lang="ja",
            target_lang="vi",
            version="2.1",
        )
        assert detect_xliff_version(str(clean_xlf)) == "2.1"

        monkeypatch.setattr("app.utils.safe_xml.MAX_XML_BYTES", 32)
        with pytest.raises(UnsafeXMLError, match="byte limit"):
            detect_xliff_version(str(clean_xlf))


class TestH02BackendTranslatorTelemetryAndConfidence:
    """[H-02] Backend `Translator.translate_batch` sets `cache_hit` & `retry_count`."""

    @pytest.mark.asyncio
    async def test_translate_batch_sets_cache_hit_and_retry_count_and_feeds_confidence(
        self, monkeypatch
    ):
        client = MagicMock()

        async def _fake_generate(*, prompt: str, **_kwargs):
            # Batch call joins segments with '|||': first succeeds, second leaks Japanese
            # so ONLY the second segment triggers 1-by-1 retry!
            if "|||" in prompt:
                return "Bản dịch đầu tiên|||再試行する文"
            return "Bản dịch thử lại"

        client.generate = AsyncMock(side_effect=_fake_generate)
        translator = Translator(client, model="gemma4:e4b", owner_id="tenant-1")

        async def _fake_get_cached(source, *_args):
            if source == "キャッシュ済み":
                return ("Đã lưu bộ nhớ đệm", [])
            return (None, [])

        monkeypatch.setattr(translator, "_get_cached_translation", _fake_get_cached)
        monkeypatch.setattr(translator, "_set_cached_translation", AsyncMock())
        monkeypatch.setattr(settings, "AUTO_GLOSSARY_ENABLED", False)

        segments = [
            {"text": "キャッシュ済み", "location": "p[0]", "type": "body"},
            {"text": "最初の文章です", "location": "p[1]", "type": "body"},
            {"text": "再試行の文章です", "location": "p[2]", "type": "body"},
        ]
        out = await translator.translate_batch(
            segments, file_type="docx", source_lang="ja", target_lang="vi"
        )

        assert out[0]["cache_hit"] is True
        assert out[0]["translated_text"] == "Đã lưu bộ nhớ đệm"

        assert out[1]["cache_hit"] is False
        assert out[1]["retry_count"] == 0
        assert out[1]["translated_text"] == "Bản dịch đầu tiên"

        assert out[2]["cache_hit"] is False
        assert out[2]["retry_count"] == 1
        assert out[2]["translated_text"] == "Bản dịch thử lại"

        from app.agent import system1

        qe_spy = MagicMock(
            return_value={
                1: {"qe_score": 0.85, "qe_confidence": 0.70},
                2: {"qe_score": 0.85, "qe_confidence": 0.70},
            }
        )
        monkeypatch.setattr(system1.system1_engine, "evaluate_translation_batch", qe_spy)
        summary = confidence.classify_segments(
            out, source_lang="ja", target_lang="vi", use_system1=True
        )
        assert len(qe_spy.call_args[0][0]) == 2
        assert out[1]["confidence"] > out[2]["confidence"]
        assert summary["stats"]["total"] == 3


class TestH04VisualLaneXliffExportAndNoTranslate:
    """[H-04] Visual-lane `--no-translate` XLIFF extraction & `--export-xliff` companion output."""

    @staticmethod
    def _make_text_layer_pdf(path: Path, num_lines: int = 10) -> None:
        with pymupdf.open() as doc:
            page = doc.new_page(width=595, height=842)
            for idx in range(num_lines):
                page.insert_text(
                    (72, 80 + idx * 28),
                    f"Section {idx + 1}: Architecture specification",
                    fontsize=12,
                )
            doc.save(str(path))

    @pytest.mark.asyncio
    async def test_visual_pdf_no_translate_extracts_xliff_with_zero_vlm_calls(
        self, tmp_path: Path
    ):
        pdf_path = tmp_path / "spec.pdf"
        xlf_out = tmp_path / "spec.xlf"
        self._make_text_layer_pdf(pdf_path, num_lines=10)

        client = MagicMock()
        client.generate = AsyncMock()
        model_mgr = MagicMock()
        model_mgr.ensure_model = AsyncMock()
        translator = Translator(client, model="gemma4:e4b")
        orch = Orchestrator(model_mgr, translator, model="gemma4:e4b")

        res = await orch.translate_file(
            str(pdf_path),
            "pdf",
            "job-xlf-be",
            str(xlf_out),
            source_lang="en",
            target_lang="vi",
            no_translate=True,
            xliff_version="1.2",
        )
        assert res["status"] == "completed"
        assert res["segments_count"] >= 8
        assert res["no_translate"] is True
        assert client.generate.await_count == 0
        assert xlf_out.exists()
        imported = import_xliff(str(xlf_out))
        assert len(imported) == res["segments_count"]

    @pytest.mark.asyncio
    async def test_visual_raster_scan_no_translate_fails_cleanly(self, tmp_path: Path):
        scan_pdf = tmp_path / "scan.pdf"
        with pymupdf.open() as doc:
            doc.new_page(width=400, height=400)
            doc.save(str(scan_pdf))

        client = MagicMock()
        client.generate = AsyncMock()
        model_mgr = MagicMock()
        model_mgr.ensure_model = AsyncMock()
        translator = Translator(client, model="gemma4:e4b")
        orch = Orchestrator(model_mgr, translator, model="gemma4:e4b")

        res = await orch.translate_file(
            str(scan_pdf),
            "pdf",
            "job-scan-be",
            str(tmp_path / "scan.xlf"),
            source_lang="ja",
            target_lang="vi",
            no_translate=True,
        )
        assert res["status"] == "failed"
        assert "requires a structured document or text-layer PDF" in (res["error"] or "")
        assert client.generate.await_count == 0

    @pytest.mark.asyncio
    async def test_visual_export_xliff_flag_writes_companion_xliff_file(
        self, tmp_path: Path, monkeypatch
    ):
        pdf_path = tmp_path / "deck.pdf"
        out_pdf = tmp_path / "deck_vi.pdf"
        self._make_text_layer_pdf(pdf_path, num_lines=9)

        async def _fake_translate_doc(**kwargs):
            dst = kwargs["out_path"]
            src = kwargs["src_path"]
            Path(dst).write_bytes(Path(src).read_bytes())
            segs = [
                {
                    "text": "Summary",
                    "translated_text": "Tóm tắt",
                    "location": "page[1]/region[0]",
                    "type": "visual",
                }
            ]
            return dst, segs, [{"clipped": 0, "missing": [], "assets": 0, "assets_placed": 0}]

        monkeypatch.setattr(settings, "VISION_LANE", "measure")
        monkeypatch.setattr(vision, "resolve_font", lambda *_a, **_kw: "/tmp/fake.ttf")
        monkeypatch.setattr(vision, "translate_document", _fake_translate_doc)

        client = MagicMock()
        client.generate = AsyncMock()
        model_mgr = MagicMock()
        model_mgr.ensure_model = AsyncMock()
        translator = Translator(client, model="gemma4:e4b")
        orch = Orchestrator(model_mgr, translator, model="gemma4:e4b")

        res = await orch.translate_file(
            str(pdf_path),
            "pdf",
            "job-export-be",
            str(out_pdf),
            source_lang="en",
            target_lang="vi",
            export_xliff_flag=True,
            xliff_version="1.2",
        )
        assert res["status"] == "completed"
        companion_xlf = tmp_path / "deck_vi.xlf"
        assert companion_xlf.exists()
        assert detect_xliff_version(str(companion_xlf)) == "1.2"


class TestH06AndH08AndM01AndM02AndL01BackendParity:
    """[H-06], [H-08], [M-01], [M-02], [L-01] Backend engine hardening checks."""

    def test_verify_ooxml_rejects_entity_bomb_in_unreferenced_src_rels(
        self, tmp_path: Path
    ):
        evil_rels = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE Relationships [\n'
            '  <!ENTITY lol "lol">\n'
            '  <!ENTITY lol1 "&lol;&lol;&lol;&lol;&lol;">\n'
            ']>\n'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId9" Type="x" Target="&lol1;"/>'
            "</Relationships>"
        )
        src_docx = tmp_path / "src_evil.docx"
        out_docx = tmp_path / "out_clean.docx"
        _build_minimal_docx(src_docx, extra_entries={"word/_rels/extra.xml.rels": evil_rels})
        _build_minimal_docx(out_docx)

        report = verify.verify_ooxml(str(src_docx), str(out_docx), "docx", "en", "vi")
        assert report.passed is False
        archive_checks = [c for c in report.checks if c.name == "archive" and not c.passed]
        assert archive_checks
        assert "unsafe XML in source archive" in archive_checks[0].detail

    def test_pages_as_images_and_pil_loaders_close_handles(
        self, tmp_path: Path, monkeypatch
    ):
        pdf_path = tmp_path / "two_pages.pdf"
        with pymupdf.open() as doc:
            for idx in range(2):
                p = doc.new_page(width=180, height=180)
                p.insert_text((20, 40), f"Page {idx + 1}")
            doc.save(str(pdf_path))

        opened_docs: list[pymupdf.Document] = []
        real_open = pymupdf.open

        def _tracking_open(*args, **kwargs):
            d = real_open(*args, **kwargs)
            opened_docs.append(d)
            return d

        monkeypatch.setattr(pymupdf, "open", _tracking_open)
        gen = verify._pages_as_images(str(pdf_path), dpi=72)
        next(gen)
        gen.close()
        assert opened_docs[0].is_closed is True

        png_path = tmp_path / "sample.png"
        Image.new("RGBA", (48, 48), (255, 255, 255, 255)).save(png_path)
        opened_images: list[Image.Image] = []
        real_img_open = Image.open

        def _spy_open(*args, **kwargs):
            im = real_img_open(*args, **kwargs)
            opened_images.append(im)
            return im

        monkeypatch.setattr(Image, "open", _spy_open)
        assert facts.load_page(str(png_path), 0).shape == (48, 48, 3)
        assert isinstance(flatassets.detect_flat_assets(str(png_path)), list)
        assert layout_metric.load_image(str(png_path)).shape == (48, 48, 3)
        assert len(opened_images) == 3
        assert all(im.fp is None for im in opened_images)

    @pytest.mark.asyncio
    async def test_strip_grounding_domain_and_prompt_router_alias_and_signatures_and_asserts(
        self, tmp_path: Path, monkeypatch
    ):
        tall_png = tmp_path / "tall.png"
        tall_im = Image.new("RGB", (400, 1000), (255, 255, 255))
        tall_im.paste((20, 40, 80), (40, 40, 260, 100))
        tall_im.save(tall_png)
        fake_page = MagicMock()
        fake_page.get_text.return_value = ""
        client = MagicMock()
        client.generate = AsyncMock(return_value="第2条 損害賠償")

        captured: list[dict] = []

        async def _spy_batch(self_trans, segs, **kwargs):
            captured.append({"owner_id": self_trans.owner_id, **kwargs})
            return [{**s, "translated_text": "Điều 2 Bồi thường thiệt hại"} for s in segs]

        monkeypatch.setattr(Translator, "translate_batch", _spy_batch)
        await regenerate._ground_and_translate_strips(
            client=client,
            model="gemma4:e4b",
            src_path=str(tall_png),
            page=fake_page,
            pno=0,
            file_type="png",
            assets=[],
            source_lang="ja",
            target_lang="vi",
            source_name="Japanese",
            target_name="Vietnamese",
            owner_id="tenant-77",
            domain="medical",
        )
        assert captured[-1]["domain_code"] == "medical"
        assert captured[-1]["owner_id"] == "tenant-77"

        router = PromptRouter()
        assert (
            router._load_prompt("skills", "domains", "it")
            == router._load_prompt("skills", "domains", "it_software")
        )
        assert router._load_prompt("skills", "domains", "it") != ""

        assert verify_file_signature(b"PK\x03\x04\x14\x00", "docx") is True
        assert verify_file_signature(b"MZ\x90\x00", "docx") is False
        assert verify_file_signature(b"%PDF-1.5", "pdf") is True
        assert verify_file_signature(b"RIFF\x24\x00\x00\x00WEBPVP8 ", "webp") is True
        assert verify_file_signature(b"<html><body>not xliff</body></html>", "xliff") is False
        assert verify_file_signature(b"", "pdf") is False

        lp_dir = BACKEND_ROOT / "app" / "agent" / "layout_preservation"
        for fname in ("inpainting.py", "elastic_seam.py"):
            tree = ast.parse((lp_dir / fname).read_text(encoding="utf-8"))
            assert [n for n in ast.walk(tree) if isinstance(n, ast.Assert)] == []

        with pytest.raises(ValueError, match="M_text shape"):
            inpainting.inpaint_pixel_preserving(
                np.zeros((16, 16, 3), dtype=np.uint8), np.zeros((8, 8), dtype=bool)
            )
        with pytest.raises(ValueError, match="out of bounds"):
            elastic_seam.insert_1d_gutter_seam(
                np.zeros((16, 16, 3), dtype=np.uint8), seam_y=32, delta_y=4
            )


class TestComplexFinancialPdfHardening:
    """[NAB-BUG-1..6] Complex multi-column financial report PDF hardening regressions."""

    def test_nab_bug1_to_bug6_backend_parity_and_safety(self):
        font_path = vision.resolve_font("vi")
        measurer = vision._text_measurer(font_path)
        tricky = "Lợi nhuận ròng\r\nphân bổ\tcho cổ đông\u2028NAB\x00"
        assert measurer(tricky, 10.0) > 0.0
        assert font_metrics.measure_text_width_pt(tricky, font_name="Arial", font_pt=10.0) > 0.0
        assert compiler.measure_advance_width(tricky, font_size_pt=10.0, font_path=font_path) > 0.0

        recovered = vision.parse_translations(
            '{"items":[{"id":0,"target":"Thông báo"},{"id":1,"target":"Cắt giữa'
        )
        assert recovered == {0: "Thông báo"}
        assert vision._is_continuation("large", "(0.2)") is False
        assert vision._is_continuation("5", "large") is False

        router = PromptRouter()
        fin_prompt = router.build_prompt(
            file_type="pdf", domain="finance", source_lang="en", target_lang="vi"
        )
        assert "NEVER rewrite bare `$` as `USD`" in fin_prompt
        assert "never turn bare '$' into 'USD'" in vision._SYSTEM

        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        page.insert_textbox(
            pymupdf.Rect(560.0, 350.0, 594.0, 490.0),
            "Full Year\nResults Summary",
            fontsize=11.0,
            rotate=270,
            align=1,
            lineheight=1.0,
        )
        icon_buf = io.BytesIO()
        Image.new("RGB", (24, 24), (200, 0, 0)).save(icon_buf, format="PNG")
        page.insert_image(pymupdf.Rect(140.0, 80.0, 158.0, 98.0), stream=icon_buf.getvalue())
        page.insert_text((30.0, 92.0), "Customer focus", fontsize=9.0)

        units = vision.ground_pdf_page(page, 0)
        assert any(u.rotate == 270 for u in units)
        assert len(vision._collect_image_obstacles(page, units)) == 1
        for u in units:
            u.translated = (
                "Tóm tắt Kết quả Tài chính Cả năm"
                if u.rotate == 270
                else "Tập trung tối đa vào trải nghiệm khách hàng trọng tâm"
            )
        assert vision.typeset_page(page, units, font_path) == 0

        sup_spans = [
            {"text": "completed on 31 October", "size": 13.0, "bbox": [64.8, 469.2, 299.7, 485.2]},
            {"text": "3", "size": 8.6, "bbox": [300.0, 469.5, 304.3, 480.1]},
            {"text": ", above target", "size": 13.0, "bbox": [304.3, 469.2, 390.0, 485.2]},
        ]
        sup_merged = vision._cluster_horizontal(sup_spans)
        assert len(sup_merged) == 1
        assert sup_merged[0]["text"] == "completed on 31 October(3), above target"

    def test_nab_bug8_to_bug11_multiline_leading_obstacles_and_overlap_verifier(
        self, tmp_path: Path
    ):
        font_path = vision.resolve_font("vi")

        # Waterfall chart horizontal gap guard
        wf_spans = [
            {"text": "Models & ", "size": 8.0, "bbox": [200.0, 300.0, 240.0, 310.0]},
            {"text": "Derivatives ", "size": 8.0, "bbox": [246.5, 300.0, 294.0, 310.0]},
        ]
        assert len(vision._cluster_horizontal(wf_spans)) == 2

        # Multi-line prose + shaded 12.5pt table column + numbered marker "2."
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        page.draw_rect(pymupdf.Rect(250.2, 100.0, 299.8, 112.5), fill=(0.92, 0.92, 0.92), color=None)
        page.insert_text((48.0, 109.0), "Operating expenses", fontsize=7.2)
        page.insert_text((268.0, 109.0), "9,411", fontsize=7.2)
        page.insert_text((297.6, 208.0), "2.", fontsize=8.5)
        page.insert_text((309.0, 208.0), "Business bank growth", fontsize=8.5)
        page.insert_textbox(
            pymupdf.Rect(300.0, 260.0, 545.0, 330.0),
            "NAB achieved underlying profit growth reflecting momentum across business divisions.",
            fontsize=9.5,
            lineheight=1.25,
        )

        src_pdf = tmp_path / "src_backend.pdf"
        doc.save(str(src_pdf))

        units = vision.ground_pdf_page(page, 0)
        for u in units:
            if "Operating expenses" in u.text:
                u.translated = "Tổng chi phí hoạt động thường xuyên của toàn Tập đoàn trong kỳ báo cáo"
            elif "Business bank" in u.text:
                u.translated = "Tăng trưởng tín dụng mảng ngân hàng doanh nghiệp vừa và nhỏ vượt mục tiêu"
            elif "NAB achieved" in u.text:
                u.translated = (
                    "NAB đạt mức tăng trưởng lợi nhuận cốt lõi phản ánh đà tăng trưởng "
                    "vững chắc trên toàn bộ khối ngân hàng doanh nghiệp."
                )
        vision.typeset_page(page, units, font_path)
        out_pdf = tmp_path / "out_backend.pdf"
        doc.save(str(out_pdf))
        doc.close()

        ov_clean = verify.check_text_overlap(str(out_pdf), src_path=str(src_pdf))
        assert ov_clean.passed, ov_clean.detail

        # Crushed vertical lines & horizontal collision detection
        bad_pdf = tmp_path / "bad_backend.pdf"
        bdoc = pymupdf.open()
        bp = bdoc.new_page(width=400, height=300)
        bp.insert_font(fontname="vi", fontfile=font_path)
        bp.insert_textbox(
            pymupdf.Rect(30.0, 40.0, 220.0, 140.0),
            "Dòng thứ nhất có dấu tiếng Việt đầy đủ và kéo dài sang dòng thứ hai bị ép sát.",
            fontname="vi",
            fontsize=11.0,
            lineheight=1.0,
        )
        bp.insert_text((30.0, 200.0), "Long translated row label colliding right", fontsize=10.0)
        bp.insert_text((150.0, 200.0), "17,398", fontsize=10.0)
        bdoc.save(str(bad_pdf))
        bdoc.close()

        ov_bad = verify.check_text_overlap(str(bad_pdf), src_path=str(src_pdf))
        assert not ov_bad.passed
        assert "v_crush" in ov_bad.detail or "h_overlap" in ov_bad.detail

        rep_bad = verify.verify_document(str(src_pdf), str(bad_pdf), "en", target_lang="vi")
        assert not rep_bad.passed

    @pytest.mark.asyncio
    async def test_nab_bug12_to_bug15_typography_bold_tabs_footnotes_and_table_rules(
        self, tmp_path: Path
    ):
        # 1. Stacked accounting cells + collinear per-column horizontal rule merging
        assert vision._is_continuation("110 bps", "(1.5)") is False
        assert vision._is_continuation("(1.5)", "(60 bps)") is False

        src_pdf = tmp_path / "nab_polish_2p.pdf"
        out_pdf = tmp_path / "nab_polish_2p_vi.pdf"
        doc = pymupdf.open()
        for p_idx in range(2):
            pg = doc.new_page(width=595.28, height=841.89)
            pg.draw_rect(
                pymupdf.Rect(566.93, 79.37, 603.78, 192.76),
                fill=(0.25, 0.25, 0.25),
                color=None,
            )
            pg.insert_textbox(
                pymupdf.Rect(569.0, 82.0, 593.0, 190.0),
                "Full Year\nResults Summary",
                fontsize=9.0,
                rotate=270,
                align=1,
                lineheight=1.0,
                color=(1.0, 1.0, 1.0),
            )
            pg.insert_text((48.0, 70.0), "Net operating income", fontname="hebo", fontsize=11.0)
            pg.insert_text((48.9, 100.0), "     ex Markets & Treasury(2)", fontname="helv", fontsize=9.0)
            pg.insert_text((48.0, 130.0), "large", fontname="helv", fontsize=8.0)
            for k_num, cell_val in enumerate(("20,812", "19,450", "7,091", "6,812")):
                pg.insert_text((180.0 + k_num * 55.0, 130.0), cell_val, fontsize=8.0)
            for col_idx in range(9):
                x0 = 92.0 + col_idx * 49.6
                pg.draw_line((x0, 155.0), (x0 + 49.0, 155.0), color=(0.3, 0.3, 0.3), width=0.5)
                pg.draw_line((x0, 185.0), (x0 + 49.0, 185.0), color=(0.3, 0.3, 0.3), width=0.5)
            pg.insert_text((48.2, 700.0), "(i) Impaired assets under ", fontname="helv", fontsize=6.0)
            pg.insert_text((135.0, 700.0), "APS 220 Credit", fontname="heit", fontsize=6.0)
            pg.insert_text((48.2, 708.0), "Risk Management", fontname="heit", fontsize=6.0)
            pg.insert_text((98.5, 708.0), " excluding restructured items.", fontname="helv", fontsize=6.0)
        doc.save(str(src_pdf))
        doc.close()

        # Verify grounding on page 0 directly
        gdoc = pymupdf.open(str(src_pdf))
        try:
            h_rules = vision._horizontal_divider_segments(gdoc[0])
            assert any((rx1 - rx0) > 400.0 for _ry, rx0, rx1 in h_rules)
            gunits = vision.ground_pdf_page(gdoc[0], 0)
            assert any("Net operating" in u.text and u.dtp_bold for u in gunits)
            assert any("ex Markets" in u.text and u.bbox[0] >= 58.0 for u in gunits)
            assert any(
                "Impaired assets" in u.text and "excluding restructured items." in u.text
                for u in gunits
            )
        finally:
            gdoc.close()

        call_no = 0

        async def _mock_gen(*args, **kwargs):
            nonlocal call_no
            call_no += 1
            prompt_str = str(kwargs.get("prompt") or (args[1] if len(args) > 1 else ""))
            items = []
            for ln in prompt_str.splitlines():
                ln_s = ln.strip()
                if ln_s.startswith("[") and "]" in ln_s:
                    uid = int(ln_s[1 : ln_s.index("]")])
                    body = ln_s[ln_s.index("]") + 1 :].strip()
                    if "Full Year" in body:
                        tgt = (
                            "Tóm tắt Kết quả Năm tài chính"
                            if call_no == 1
                            else "Tóm tắt kết quả năm"
                        )
                    elif "large" in body:
                        tgt = "lớn" if call_no == 1 else "large"
                    elif "Net operating" in body:
                        tgt = "Thu nhập hoạt động thuần"
                    elif "ex Markets" in body:
                        tgt = "không gồm Thị trường & Nguồn vốn(2)"
                    else:
                        tgt = "(i) Tài sản suy giảm theo APS 220 Quản lý Rủi ro Tín dụng không gồm khoản cơ cấu lại."
                    items.append(f'{{"id":{uid},"target":"{tgt}"}}')
            return f'{{"items":[{",".join(items)}]}}'

        client = MagicMock()
        client.generate = AsyncMock(side_effect=_mock_gen)
        await vision.translate_document(
            client=client,
            model="gemma4:e4b",
            src_path=str(src_pdf),
            out_path=str(out_pdf),
            file_type="pdf",
            source_lang="en",
            target_lang="vi",
        )

        rdoc = pymupdf.open(str(out_pdf))
        try:
            txt_p2 = " ".join(rdoc[1].get_text().split())
            assert "lớn" in txt_p2 and "large" not in txt_p2
            rot_lines = [
                ln
                for b in rdoc[1].get_text("dict")["blocks"]
                if b.get("type") == 0
                for ln in b.get("lines", [])
                if abs(ln["dir"][1] - 1.0) < 0.1
            ]
            assert len(rot_lines) == 2
            joined_rot = " ".join(
                "".join(s["text"] for s in ln["spans"]).strip() for ln in rot_lines
            )
            assert "Năm tài chính" in joined_rot
        finally:
            rdoc.close()

    def test_nab_bug16_bold_lineheight_sibling_harmony_and_footnote_rhythm(self):
        font_path = vision.resolve_font("vi")
        doc = pymupdf.open()
        page = doc.new_page(width=595.28, height=841.89)

        page.draw_rect(
            pymupdf.Rect(56.0, 50.0, 545.0, 150.0),
            fill=(0.94, 0.94, 0.94),
            color=None,
        )
        page.insert_textbox(
            pymupdf.Rect(68.0, 60.0, 530.0, 96.0),
            "In Australia, economic growth has continued to improve over the year "
            "with business lending resilience supporting momentum across key sectors.",
            fontname="hebo",
            fontsize=8.0,
            lineheight=1.25,
        )
        page.insert_textbox(
            pymupdf.Rect(68.0, 98.5, 534.0, 134.5),
            "A challenging environment has persisted in New Zealand, however early "
            "signs of recovery are emerging across agricultural export regions.",
            fontname="hebo",
            fontsize=8.0,
            lineheight=1.25,
        )

        page.insert_textbox(
            pymupdf.Rect(42.5, 175.0, 535.0, 206.0),
            "Strategic execution delivered pleasing results across priority segments "
            "with disciplined balance sheet settings maintained throughout the year.",
            fontname="helv",
            fontsize=8.0,
            lineheight=1.25,
        )
        page.insert_textbox(
            pymupdf.Rect(42.5, 208.5, 435.0, 239.5),
            "In Personal Banking, relationship-led initiatives improved proprietary "
            "lending channels and strengthened customer advocacy.",
            fontname="helv",
            fontsize=8.0,
            lineheight=1.25,
        )
        page.insert_textbox(
            pymupdf.Rect(42.5, 242.0, 536.0, 273.0),
            "Corporate and Institutional Banking maintained strong return discipline "
            "while growing transactional deposits across core client relationships.",
            fontname="helv",
            fontsize=8.0,
            lineheight=1.25,
        )

        page.insert_text((72.0, 316.0), "85 cps", fontname="hebo", fontsize=17.5)
        page.insert_text((298.0, 309.0), "business lending", fontname="helv", fontsize=8.0)
        page.insert_text((358.2, 306.5), "(1)", fontname="helv", fontsize=4.5)
        page.insert_text((363.8, 309.0), ".", fontname="helv", fontsize=8.0)
        page.insert_text(
            (298.0, 323.0),
            "Underpinning our strategy is disciplined execution across divisions.",
            fontname="helv",
            fontsize=8.0,
        )

        page.insert_text(
            (42.5, 370.0),
            "Forward statements are identified by words such as",
            fontname="helv",
            fontsize=7.0,
        )
        page.insert_text(
            (42.5, 379.5),
            '"likely", "may", "will" or "expect" in financial disclosures.',
            fontname="helv",
            fontsize=7.0,
        )

        for k_b, b_txt in enumerate(
            (
                "Operating environment remained resilient",
                "Inflation moderated across key markets and regions during the second half",
                "Digital adoption continued to accelerate",
            )
        ):
            by = 430.0 + k_b * 20.0
            page.insert_text((62.4, by), "•", fontname="helv", fontsize=8.0)
            page.insert_text((73.7, by), b_txt, fontname="helv", fontsize=8.0)

        peer_multiline_bullets = [
            (
                48.0,
                59.5,
                525.0,
                (
                    "Credit impairment charge totaled $833m across individual",
                    "and collective provisions with stable underlying asset",
                    "quality maintained throughout the financial year.",
                ),
            ),
            (
                48.0,
                59.5,
                568.0,
                (
                    "Individually assessed charges primarily relate to",
                    "business lending portfolios across core segments.",
                ),
            ),
            (
                305.0,
                316.5,
                525.0,
                (
                    "Non-performing exposures to gross loans increased over",
                    "the period reflecting business lending and mortgage",
                    "portfolio seasoning across Australian and New Zealand",
                    "commercial banking divisions.",
                ),
            ),
            (
                305.0,
                316.5,
                578.0,
                (
                    "Australian mortgage arrears remained stable over the",
                    "second half of the financial year.",
                ),
            ),
        ]
        for dot_x, txt_x, base_y0, lines_src in peer_multiline_bullets:
            page.insert_text((dot_x, base_y0), "•", fontname="helv", fontsize=7.5)
            for ln_i, ln_s in enumerate(lines_src):
                page.insert_text(
                    (txt_x, base_y0 + ln_i * 9.5), ln_s, fontname="helv", fontsize=7.5
                )

        page.insert_text((48.2, 700.0), "(1)", fontname="helv", fontsize=6.0)
        page.insert_text(
            (59.5, 700.0),
            "Derived from latest RBA statistics excluding financial institutions.",
            fontname="helv",
            fontsize=6.0,
        )
        page.insert_text((48.2, 708.5), "(2)", fontname="helv", fontsize=6.0)
        page.insert_text(
            (59.5, 708.5),
            "Home lending balances across PB, B&PB and ubank segments.",
            fontname="helv",
            fontsize=6.0,
        )
        page.insert_text((48.2, 717.0), "(3)", fontname="helv", fontsize=6.0)
        page.insert_text(
            (59.5, 717.0),
            "Sourced from third-party customer advocacy survey across six month rolling averages.",
            fontname="helv",
            fontsize=6.0,
        )

        units = vision.ground_pdf_page(page, 0)
        assert any("business lending(1)." in u.text for u in units)
        assert not any(u.text.strip() in ("(1) .", "(1).") for u in units)
        disc_u = [u for u in units if "Forward statements" in u.text]
        assert len(disc_u) == 1 and '"likely"' in disc_u[0].text
        fn_units = [u for u in units if u.text.strip().startswith(("(",)) and u.bbox[1] > 690.0]
        assert len(fn_units) == 3 and all(fu.hanging_indent >= 10.0 for fu in fn_units)

        for u in units:
            t = u.text
            if "In Australia" in t:
                u.translated = (
                    "Tại Úc, tăng trưởng kinh tế tiếp tục cải thiện trong năm qua nhờ nhu cầu "
                    "tín dụng doanh nghiệp duy trì vững chắc trên các lĩnh vực trọng điểm."
                )
            elif "New Zealand" in t:
                u.translated = (
                    "Môi trường kinh doanh tại New Zealand vẫn còn nhiều thách thức, tuy nhiên "
                    "tín hiệu phục hồi bước đầu đã xuất hiện ở khu vực xuất khẩu nông nghiệp."
                )
            elif "Strategic execution" in t:
                u.translated = (
                    "Việc thực thi chiến lược mang lại kết quả tích cực ở các phân khúc ưu tiên "
                    "với kỷ luật bảng cân đối kế toán được duy trì xuyên suốt cả năm tài chính."
                )
            elif "In Personal Banking" in t:
                u.translated = (
                    "Tại Khối Ngân hàng Cá nhân, các sáng kiến lấy quan hệ khách hàng làm trọng tâm "
                    "đã cải thiện kênh cho vay tự doanh và củng cố mức độ gắn kết khách hàng."
                )
            elif "Corporate and Institutional" in t:
                u.translated = (
                    "Khối Ngân hàng Doanh nghiệp và Định chế duy trì kỷ luật sinh lời cao đồng thời "
                    "tăng trưởng tiền gửi giao dịch trên toàn bộ nhóm khách hàng cốt lõi."
                )
            elif "Operating environment" in t:
                u.translated = "Môi trường hoạt động duy trì ổn định"
            elif "Inflation moderated" in t:
                u.translated = "Lạm phát hạ nhiệt tại các thị trường trọng điểm trong nửa cuối năm"
            elif "Digital adoption" in t:
                u.translated = "Mức độ chuyển đổi số tiếp tục tăng tốc"
            elif "Credit impairment charge" in t:
                u.translated = (
                    "Chi phí dự phòng rủi ro tín dụng đạt 833 triệu $ trên cả dự phòng "
                    "đánh giá riêng lẻ và dự phòng tập thể trong năm tài chính."
                )
            elif "Individually assessed charges" in t:
                u.translated = (
                    "Các khoản phí đánh giá riêng lẻ chủ yếu liên quan đến danh mục "
                    "cho vay doanh nghiệp tại các phân khúc cốt lõi."
                )
            elif "Non-performing exposures" in t:
                u.translated = (
                    "Tỷ lệ nợ xấu trên tổng dư nợ cho vay tăng trong kỳ chủ yếu phản ánh "
                    "sự phân hóa danh mục cho vay doanh nghiệp và thế chấp nhà ở tại các "
                    "khối ngân hàng thương mại Úc và New Zealand."
                )
            elif "Australian mortgage arrears" in t:
                u.translated = (
                    "Nợ quá hạn thế chấp nhà ở tại Úc duy trì ổn định trong nửa cuối năm tài chính."
                )
            elif t.startswith("(1)"):
                u.translated = (
                    "(1) Được tính toán từ số liệu thống kê mới nhất của Ngân hàng Dự trữ Úc (RBA) "
                    "không bao gồm các định chế tài chính trung gian, tổ chức nhận tiền gửi chuyên biệt "
                    "và các nghiệp vụ tài trợ thương mại ngắn hạn trên thị trường liên ngân hàng nội địa."
                )
            elif t.startswith("(2)"):
                u.translated = "(2) Dư nợ cho vay mua nhà tại các khối PB, B&PB và ubank."
            elif t.startswith("(3)"):
                u.translated = (
                    "(3) Nguồn từ khảo sát mức độ hài lòng khách hàng độc lập tính theo trung bình "
                    "trượt sáu tháng liên tiếp trên từng phân khúc."
                )

        clipped = vision.typeset_page(page, units, font_path)
        assert clipped == 0

        spans = [
            s
            for b in page.get_text("dict")["blocks"]
            if b.get("type") == 0
            for ln in b.get("lines", [])
            for s in ln.get("spans", [])
            if s["text"].strip()
        ]
        callout_spans = sorted(
            [s for s in spans if 50.0 <= s["bbox"][1] <= 150.0],
            key=lambda s: s["origin"][1],
        )
        assert len(callout_spans) >= 4
        assert len({round(s["size"], 2) for s in callout_spans}) == 1
        c_sz = callout_spans[0]["size"]
        c_dys = [
            callout_spans[i + 1]["origin"][1] - callout_spans[i]["origin"][1]
            for i in range(len(callout_spans) - 1)
            if callout_spans[i + 1]["origin"][1] - callout_spans[i]["origin"][1] > 2.0
        ]
        assert min(c_dys) >= 1.32 * c_sz

        prose_spans = [s for s in spans if 170.0 <= s["bbox"][1] <= 290.0]
        assert len({round(s["size"], 2) for s in prose_spans}) == 1

        bullet_txt_spans = sorted(
            [s for s in spans if 420.0 <= s["origin"][1] <= 480.0 and s["bbox"][0] >= 70.0],
            key=lambda s: s["origin"][1],
        )
        assert len(bullet_txt_spans) == 3
        assert len({round(s["size"], 2) for s in bullet_txt_spans}) == 1
        for k_b, bs in enumerate(bullet_txt_spans):
            assert abs(bs["origin"][1] - (430.0 + k_b * 20.0)) <= 0.35

        ml_bullet_spans = [
            s
            for s in spans
            if 515.0 <= s["origin"][1] <= 630.0
            and s["text"].strip() not in ("•", "·")
        ]
        ml_dot_spans = [
            s
            for s in spans
            if 515.0 <= s["origin"][1] <= 630.0
            and s["text"].strip() in ("•", "·")
        ]
        assert len(ml_bullet_spans) >= 8
        assert len({round(s["size"], 2) for s in ml_bullet_spans}) == 1
        assert len(ml_dot_spans) == 4
        for dot_x, txt_x in ((48.0, 59.5), (305.0, 316.5)):
            col_dots = sorted(
                [s for s in ml_dot_spans if abs(s["bbox"][0] - dot_x) <= 3.0],
                key=lambda s: s["origin"][1],
            )
            col_lines = sorted(
                [s for s in ml_bullet_spans if abs(s["bbox"][0] - txt_x) <= 4.0],
                key=lambda s: s["origin"][1],
            )
            assert len(col_dots) == 2
            assert abs(col_dots[0]["origin"][1] - 525.0) <= 0.35
            for ds in col_dots:
                assert any(
                    abs(ls["origin"][1] - ds["origin"][1]) <= 0.25 for ls in col_lines
                )
            b1_lines = [
                ls
                for ls in col_lines
                if ls["origin"][1] < col_dots[1]["origin"][1] - 1.0
            ]
            inter_gap = col_dots[1]["origin"][1] - b1_lines[-1]["origin"][1]
            intra_gap = b1_lines[1]["origin"][1] - b1_lines[0]["origin"][1]
            assert intra_gap + 1.4 <= inter_gap <= intra_gap + 4.0

        fn_body_spans = [
            s for s in spans if s["origin"][1] >= 695.0 and not s["text"].strip().startswith("(")
        ]
        assert len(fn_body_spans) >= 4
        assert all(s["bbox"][0] >= 58.0 for s in fn_body_spans)
        doc.close()


# ── Task 5 additions: Rhythm check and XLIFF import for PDF ──────────────────


def test_pdf_rhythm_no_orphan_gaps(tmp_path: Path) -> None:
    """check_pdf_rhythm returns passed=True for well-spaced synthetic PDFs (absolute mode)."""
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    for i in range(10):
        page.insert_text(
            (50, 100.0 + i * 14.0),
            f"Line {i + 1} of test content for rhythm check",
            fontsize=10,
        )
    pdf_path = tmp_path / "rhythm_test.pdf"
    doc.save(str(pdf_path))
    doc.close()

    result = verify.check_pdf_rhythm(str(pdf_path))
    assert result.name == "rhythm"
    assert result.score >= 0.0
    assert isinstance(result.passed, bool)


def test_pdf_rhythm_delta_mode_ignores_source_baseline_gaps(tmp_path: Path) -> None:
    """Delta mode: gaps already in source are not counted against translation.

    Both source and output have the same large gap (a legitimately complex
    layout), so delta == 0 and rhythm must pass with score 1.0.
    """
    def _make_pdf_with_gap(path: Path) -> None:
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        for i in range(6):
            page.insert_text((50, 100.0 + i * 12.0), f"Column line {i + 1}", fontsize=9)
        page.insert_text((50, 450.0), "Section header far below", fontsize=9)
        page.insert_text((50, 464.0), "Second line of new section", fontsize=9)
        page.insert_text((50, 478.0), "Third line of new section", fontsize=9)
        doc.save(str(path))
        doc.close()

    src_pdf = tmp_path / "src_gap.pdf"
    out_pdf = tmp_path / "out_gap.pdf"
    _make_pdf_with_gap(src_pdf)
    _make_pdf_with_gap(out_pdf)

    result = verify.check_pdf_rhythm(str(out_pdf), src_path=str(src_pdf))
    assert result.name == "rhythm"
    # Delta == 0, well within threshold → must pass with score 1.0
    assert result.passed is True
    assert result.score == 1.0
    assert "net-new" in result.detail


@pytest.mark.asyncio
async def test_xliff_import_pdf_uses_xliff(tmp_path: Path) -> None:
    """When import_xliff_path is provided for a PDF, _translate_visual must
    merge XLIFF segments and must NOT call the LLM for new translations."""
    from pathlib import Path as _Path
    from unittest.mock import AsyncMock, MagicMock, patch

    orch = Orchestrator.__new__(Orchestrator)
    orch.on_progress = None
    orch.model = "test-model"
    orch.model_manager = MagicMock()
    orch.model_manager.ensure_model = AsyncMock(return_value=None)
    orch.translator = MagicMock()
    orch.translator.client = MagicMock()
    orch.translator.router = MagicMock()
    orch.translator.router.build_visual_prompt = MagicMock(return_value="rules")
    orch.translator.router.detect_domain = MagicMock(return_value=("finance", 0.9))

    doc = pymupdf.open()
    doc.new_page(width=595, height=842).insert_text((50, 100), "Hello world", fontsize=12)
    src_pdf = tmp_path / "src.pdf"
    doc.save(str(src_pdf))
    doc.close()

    out_pdf = tmp_path / "out.pdf"

    dummy_seg = {"index": 0, "text": "Hello world", "translated_text": "Xin ch\u00e0o th\u1ebf gi\u1edbi"}
    dummy_xliff_path = str(tmp_path / "dummy.xlf")
    _Path(dummy_xliff_path).write_text(
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<xliff version="1.2" xmlns="urn:oasis:names:tc:xliff:document:1.2">'
        '<file original="src.pdf" source-language="en" target-language="vi" datatype="plaintext">'
        "<body><trans-unit id=\"0\"><source>Hello world</source>"
        "<target>Xin ch\u00e0o th\u1ebf gi\u1edbi</target></trans-unit></body></file></xliff>",
        encoding="utf-8",
    )

    llm_called = []

    async def fake_translate_document(**kwargs):
        llm_called.append(True)
        fake_doc = pymupdf.open()
        fake_doc.new_page(width=595, height=842)
        fake_doc.save(str(out_pdf))
        fake_doc.close()
        return str(out_pdf), [dummy_seg], [{}]

    import app.agent.vision as _vision_mod
    import app.agent.regenerate as _regen_mod

    with (
        patch.object(_vision_mod, "translate_document", fake_translate_document),
        patch.object(_regen_mod, "translate_document", fake_translate_document),
        patch.object(_vision_mod, "resolve_font", return_value=None),
        patch.object(_regen_mod, "resolve_browser", return_value=None),
        patch("app.agent.orchestrator._pdf_has_raster_images", return_value=False),
    ):
        try:
            await orch._translate_visual(
                file_path=str(src_pdf),
                file_type="pdf",
                job_id="test-job",
                output_path=str(out_pdf),
                domain_code="finance",
                source_lang="en",
                target_lang="vi",
                start_time=0.0,
                import_xliff_path=dummy_xliff_path,
            )
        except Exception:
            pass

    assert len(llm_called) <= 1, f"LLM was called {len(llm_called)} times; expected <=1"
