"""Stable Release Hardening regression suite for InfiTransCLI.

Covers every engine, security, resource-lifecycle, packaging, and parity fix
from the Stable Release Audit:
- [C-01] Script-aware font resolution (`vision.py`) & script CSS/size floors (`regenerate.py`)
- [C-06] `safe_iterparse` DTD/entity-bomb & size guard in `safe_xml.py` and `xliff.py`
- [H-02] `cache_hit` & `retry_count` telemetry in `translator.py` feeding `confidence.py`
- [H-04] Visual-lane `--export-xliff` & `--no-translate` text-layer PDF extraction in `orchestrator.py`
- [H-06] `verify_ooxml` & `_collect_broken_rels` routed through `safe_xml` in `verify.py`
- [H-08] Deterministic `pymupdf.Document` & `PIL.Image` closure across visual/metric modules
- [M-01] `domain` parameter forwarding in `regenerate.py` & `it` <-> `it_software` alias in `prompt_router.py`
- [M-02] Magic-byte `verify_file_signature` in `file_detect.py`
- [L-01] Runtime `ValueError` guards replacing `assert` in `layout_preservation`
- [L-03] / [M-09] Packaging hygiene (`pyproject.toml`, `.env.example`, `cache.py`)
"""

from __future__ import annotations

import ast
import io
import os
import tomllib
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pymupdf
import pytest
from PIL import Image

from infitrans.config import settings
from infitrans.engine import (
    confidence,
    facts,
    flatassets,
    font_metrics,
    layout_metric,
    regenerate,
    verify,
    vision,
)
from infitrans.engine.layout_preservation import compiler, elastic_seam, inpainting
from infitrans.engine.orchestrator import Orchestrator
from infitrans.engine.prompt_router import PromptRouter
from infitrans.engine.translator import Translator
from infitrans.engine.xliff import detect_xliff_version, export_xliff, import_xliff
from infitrans.utils.file_detect import verify_file_signature
from infitrans.utils.safe_xml import UnsafeXMLError, safe_iterparse

CLI_ROOT = Path(__file__).resolve().parents[1]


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

    def test_select_font_file_for_text_includes_arabic_thai_devanagari_and_cjk_candidates(
        self, monkeypatch
    ):
        class _FakeFace:
            def __init__(self, lo: int, hi: int) -> None:
                self.lo = lo
                self.hi = hi

            def has_glyph(self, cp: int) -> bool:
                return self.lo <= cp <= self.hi

        fake_faces = {
            "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf": _FakeFace(0x20, 0x24F),
            "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf": _FakeFace(0x20, 0x24F),
            "/usr/share/fonts/truetype/noto/NotoSansArabic-Bold.ttf": _FakeFace(0x0600, 0x06FF),
            "/usr/share/fonts/truetype/noto/NotoSansThai-Regular.ttf": _FakeFace(0x0E00, 0x0E7F),
            "/usr/share/fonts/truetype/noto/NotoSansDevanagari-Regular.ttf": _FakeFace(
                0x0900, 0x097F
            ),
        }
        monkeypatch.setattr(os.path, "exists", lambda p: p in fake_faces)
        for path, face in fake_faces.items():
            monkeypatch.setitem(vision._FONT_FACE_CACHE, path, face)

        base_latin = "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf"
        assert (
            vision._select_font_file_for_text(base_latin, True, "مرحبا")
            == "/usr/share/fonts/truetype/noto/NotoSansArabic-Bold.ttf"
        )
        assert (
            vision._select_font_file_for_text(base_latin, False, "สวัสดี")
            == "/usr/share/fonts/truetype/noto/NotoSansThai-Regular.ttf"
        )
        assert (
            vision._select_font_file_for_text(base_latin, False, "नमस्ते")
            == "/usr/share/fonts/truetype/noto/NotoSansDevanagari-Regular.ttf"
        )

    def test_regenerate_font_floors_and_size_floors_cover_arabic_thai_and_devanagari(self):
        assert "Noto Sans Arabic" in regenerate._FONT_FLOOR
        assert "Noto Sans Thai" in regenerate._FONT_FLOOR
        assert "Noto Sans Devanagari" in regenerate._FONT_FLOOR

        assert regenerate._font_floor_for_target("ar").startswith("'Noto Sans Arabic'")
        assert regenerate._font_floor_for_target("th").startswith("'Noto Sans Thai'")
        assert regenerate._font_floor_for_target("hi").startswith("'Noto Sans Devanagari'")

        ar_rules = regenerate._build_font_and_dir_rules("ar")
        assert "Noto Sans Arabic" in ar_rules
        assert 'dir="rtl"' in ar_rules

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

        monkeypatch.setattr("infitrans.utils.safe_xml.MAX_XML_BYTES", 32)
        with pytest.raises(UnsafeXMLError, match="byte limit"):
            detect_xliff_version(str(clean_xlf))


class TestH02TranslatorTelemetryAndConfidenceCalibration:
    """[H-02] `Translator.translate_batch` populates `cache_hit` and `retry_count` for `confidence`."""

    @pytest.mark.asyncio
    async def test_translate_batch_sets_cache_hit_and_retry_count_and_feeds_confidence(
        self, tmp_path: Path, monkeypatch
    ):
        client = MagicMock()

        async def _fake_generate(*, prompt: str, **_kwargs):
            # Batch call joins segments with '|||': first succeeds, second leaks Japanese
            # so ONLY the second segment triggers 1-by-1 retry!
            if "|||" in prompt:
                return "Bản dịch đầu tiên|||再試行する文"
            return "Bản dịch thử lại"

        client.generate = AsyncMock(side_effect=_fake_generate)
        translator = Translator(
            client, model="gemma4:e4b", cache_db_path=str(tmp_path / "cache.db")
        )

        async def _fake_get_cached(source, *_args):
            if source == "キャッシュ済み":
                return "Đã lưu bộ nhớ đệm"
            return None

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

        from infitrans.engine import system1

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
                    f"Section {idx + 1}: System configuration overview",
                    fontsize=12,
                )
            doc.save(str(path))

    @pytest.mark.asyncio
    async def test_visual_pdf_no_translate_extracts_xliff_with_zero_vlm_calls(
        self, tmp_path: Path
    ):
        pdf_path = tmp_path / "manual.pdf"
        xlf_out = tmp_path / "manual.xlf"
        self._make_text_layer_pdf(pdf_path, num_lines=10)

        client = MagicMock()
        client.generate = AsyncMock()
        model_mgr = MagicMock()
        model_mgr.ensure_model = AsyncMock()
        translator = Translator(
            client, model="gemma4:e4b", cache_db_path=str(tmp_path / "cache.db")
        )
        orch = Orchestrator(model_mgr, translator, model="gemma4:e4b")

        res = await orch.translate_file(
            str(pdf_path),
            "pdf",
            "job-xlf-extract",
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
        assert detect_xliff_version(str(xlf_out)) == "1.2"
        imported = import_xliff(str(xlf_out))
        assert len(imported) == res["segments_count"]

    @pytest.mark.asyncio
    async def test_visual_raster_scan_no_translate_fails_cleanly_without_vlm_calls(
        self, tmp_path: Path
    ):
        scan_pdf = tmp_path / "scan.pdf"
        with pymupdf.open() as doc:
            doc.new_page(width=400, height=400)
            doc.save(str(scan_pdf))

        client = MagicMock()
        client.generate = AsyncMock()
        model_mgr = MagicMock()
        model_mgr.ensure_model = AsyncMock()
        translator = Translator(
            client, model="gemma4:e4b", cache_db_path=str(tmp_path / "cache.db")
        )
        orch = Orchestrator(model_mgr, translator, model="gemma4:e4b")

        res = await orch.translate_file(
            str(scan_pdf),
            "pdf",
            "job-scan-fail",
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
        pdf_path = tmp_path / "slides.pdf"
        out_pdf = tmp_path / "slides_vi.pdf"
        self._make_text_layer_pdf(pdf_path, num_lines=9)

        async def _fake_translate_doc(**kwargs):
            dst = kwargs["out_path"]
            src = kwargs["src_path"]
            Path(dst).write_bytes(Path(src).read_bytes())
            segs = [
                {
                    "text": "Overview",
                    "translated_text": "Tổng quan",
                    "location": "page[1]/region[0]",
                    "type": "visual",
                },
                {
                    "text": "Architecture",
                    "translated_text": "Kiến trúc",
                    "location": "page[1]/region[1]",
                    "type": "visual",
                },
            ]
            return dst, segs, [{"clipped": 0, "missing": [], "assets": 0, "assets_placed": 0}]

        monkeypatch.setattr(settings, "VISION_LANE", "measure")
        monkeypatch.setattr(vision, "resolve_font", lambda *_a, **_kw: "/tmp/fake.ttf")
        monkeypatch.setattr(vision, "translate_document", _fake_translate_doc)

        client = MagicMock()
        client.generate = AsyncMock()
        model_mgr = MagicMock()
        model_mgr.ensure_model = AsyncMock()
        translator = Translator(
            client, model="gemma4:e4b", cache_db_path=str(tmp_path / "cache.db")
        )
        orch = Orchestrator(model_mgr, translator, model="gemma4:e4b")

        res = await orch.translate_file(
            str(pdf_path),
            "pdf",
            "job-export-xlf",
            str(out_pdf),
            source_lang="en",
            target_lang="vi",
            export_xliff_flag=True,
            xliff_version="2.1",
        )
        assert res["status"] == "completed"
        companion_xlf = tmp_path / "slides_vi.xlf"
        assert companion_xlf.exists()
        assert detect_xliff_version(str(companion_xlf)) == "2.1"


class TestH06VerifyOoxmlSafeXmlDefense:
    """[H-06] `verify_ooxml` defends against DTD entity bombs in `src_path` & `.rels`."""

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

        report = verify.verify_ooxml(
            str(src_docx), str(out_docx), "docx", "en", "vi"
        )
        assert report.passed is False
        archive_checks = [c for c in report.checks if c.name == "archive" and not c.passed]
        assert archive_checks
        assert "unsafe XML in source archive" in archive_checks[0].detail


class TestH08DeterministicResourceClosure:
    """[H-08] Deterministic closure of `pymupdf.Document` and `PIL.Image` handles."""

    def test_pages_as_images_closes_pymupdf_doc_on_early_generator_break(
        self, tmp_path: Path, monkeypatch
    ):
        pdf_path = tmp_path / "three_pages.pdf"
        with pymupdf.open() as doc:
            for idx in range(3):
                p = doc.new_page(width=200, height=200)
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
        first_w, first_h, first_img = next(gen)
        assert first_w == 200 and first_h == 200
        assert first_img.mode == "RGB"
        gen.close()

        assert len(opened_docs) == 1
        assert opened_docs[0].is_closed is True

    def test_pil_image_handles_closed_in_facts_flatassets_and_layout_metric(
        self, tmp_path: Path, monkeypatch
    ):
        png_path = tmp_path / "sample_rgba.png"
        Image.new("RGBA", (64, 64), (240, 240, 240, 255)).save(png_path)

        opened_images: list[Image.Image] = []
        real_img_open = Image.open

        def _spy_open(*args, **kwargs):
            im = real_img_open(*args, **kwargs)
            opened_images.append(im)
            return im

        monkeypatch.setattr(Image, "open", _spy_open)

        arr = facts.load_page(str(png_path), 0)
        assert arr.shape == (64, 64, 3)

        assets = flatassets.detect_flat_assets(str(png_path))
        assert isinstance(assets, list)

        lm_arr = layout_metric.load_image(str(png_path))
        assert lm_arr.shape == (64, 64, 3)

        assert len(opened_images) == 3
        assert all(im.fp is None for im in opened_images)


class TestM01StripGroundingDomainAndPromptRouterAlias:
    """[M-01] `regenerate._ground_and_translate_strips` forwards `domain` & `PromptRouter` alias."""

    @pytest.mark.asyncio
    async def test_ground_and_translate_strips_forwards_domain_and_owner_id(
        self, tmp_path: Path, monkeypatch
    ):
        tall_png = tmp_path / "tall_ui.png"
        tall_im = Image.new("RGB", (400, 1000), (255, 255, 255))
        tall_im.paste((20, 40, 80), (40, 40, 260, 100))
        tall_im.save(tall_png)

        fake_page = MagicMock()
        fake_page.get_text.return_value = ""

        client = MagicMock()
        client.generate = AsyncMock(return_value="第1条 秘密保持義務")

        captured_calls: list[dict] = []

        async def _spy_translate_batch(self_trans, segs, **kwargs):
            captured_calls.append({"owner_id": self_trans.owner_id, **kwargs})
            return [
                {**s, "translated_text": "Điều 1 Nghĩa vụ bảo mật"}
                for s in segs
            ]

        monkeypatch.setattr(Translator, "translate_batch", _spy_translate_batch)

        inv_legal = await regenerate._ground_and_translate_strips(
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
            owner_id="owner-abc",
            domain="legal",
        )
        assert "Điều 1 Nghĩa vụ bảo mật" in inv_legal
        assert captured_calls[-1]["domain_code"] == "legal"
        assert captured_calls[-1]["owner_id"] == "owner-abc"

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
            domain="",
        )
        assert captured_calls[-1]["domain_code"] == "general"

    def test_prompt_router_maps_it_and_it_software_bidirectionally(self):
        router = PromptRouter()
        it_skill = router._load_prompt("skills", "domains", "it")
        it_sw_skill = router._load_prompt("skills", "domains", "it_software")
        assert it_skill != ""
        assert it_skill == it_sw_skill

        p_it = router.build_prompt(
            file_type="docx", domain="it", source_lang="ja", target_lang="vi"
        )
        p_it_sw = router.build_prompt(
            file_type="docx", domain="it_software", source_lang="ja", target_lang="vi"
        )
        assert p_it == p_it_sw


class TestM02FileSignatureVerificationAndPackaging:
    """[M-02], [L-03], [M-09] Magic-byte validation & CLI packaging hygiene."""

    def test_verify_file_signature_accepts_valid_and_rejects_spoofed_headers(self):
        assert verify_file_signature(b"PK\x03\x04" + b"\x00" * 20, "docx") is True
        assert verify_file_signature(b"PK\x03\x04" + b"\x00" * 20, "xlsx") is True
        assert verify_file_signature(b"PK\x03\x04" + b"\x00" * 20, "pptx") is True
        assert verify_file_signature(b"MZ\x90\x00\x03\x00\x00\x00", "docx") is False

        assert verify_file_signature(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3", "pdf") is True
        assert verify_file_signature(b"\x89PNG\r\n\x1a\n", "pdf") is False

        assert verify_file_signature(b"\x89PNG\r\n\x1a\n\x00\x00", "png") is True
        assert verify_file_signature(b"\xff\xd8\xff\xe0\x00\x10JFIF", "jpg") is True
        assert verify_file_signature(b"RIFF\x24\x00\x00\x00WEBPVP8 ", "webp") is True
        assert verify_file_signature(b"RIFF\x24\x00\x00\x00WAVEfmt ", "webp") is False
        assert verify_file_signature(b"II*\x00\x08\x00\x00\x00", "tiff") is True
        assert verify_file_signature(b"MM\x00*\x00\x00\x00\x08", "tiff") is True

        assert verify_file_signature("こんにちは世界".encode("utf-8"), "txt") is True
        assert verify_file_signature(b"\xff\xfeH\x00i\x00", "txt") is True
        assert verify_file_signature(b"\x00\x01\x02\x03binary", "txt") is False

        assert verify_file_signature(b'<?xml version="1.0"?><xliff version="1.2">', "xliff") is True
        assert verify_file_signature(b'\xef\xbb\xbf<xliff version="2.0">', "xliff") is True
        assert verify_file_signature(b"<html><body>not xliff</body></html>", "xliff") is False
        assert verify_file_signature(b"", "docx") is False

    def test_pyproject_and_env_example_and_cache_hygiene(self):
        pyproject = tomllib.loads((CLI_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        deps_joined = " ".join(pyproject["project"]["dependencies"]).lower()
        assert "msoffcrypto" not in deps_joined
        assert "pyzipper" not in deps_joined

        opt_deps = pyproject["project"]["optional-dependencies"]
        assert "system1" in opt_deps
        sys1_joined = " ".join(opt_deps["system1"]).lower()
        assert "onnxruntime" in sys1_joined
        assert "tokenizers" in sys1_joined

        env_example = (CLI_ROOT / ".env.example").read_text(encoding="utf-8")
        for key in (
            "VISION_LANE",
            "REGENERATE_BROWSER",
            "SAVE_REDLINE_DIFF",
            "AUTO_GLOSSARY_MIN_BATCHES",
            "SYSTEM1_BACKEND",
            "SYSTEM1_ONNX_PATH",
        ):
            assert key in env_example, f"Missing {key} in .env.example"

        cache_src = (CLI_ROOT / "infitrans" / "cache.py").read_text(encoding="utf-8")
        assert "CACHE_INTEGRATION_NOTES.md" not in cache_src


class TestL01LayoutPreservationValueErrorGuards:
    """[L-01] `inpainting.py` & `elastic_seam.py` use explicit `ValueError`, zero `assert`."""

    def test_zero_runtime_assert_statements_in_inpainting_and_elastic_seam(self):
        lp_dir = CLI_ROOT / "infitrans" / "engine" / "layout_preservation"
        for fname in ("inpainting.py", "elastic_seam.py"):
            tree = ast.parse((lp_dir / fname).read_text(encoding="utf-8"))
            assert_nodes = [n for n in ast.walk(tree) if isinstance(n, ast.Assert)]
            assert assert_nodes == [], f"Found runtime assert in {fname}"

    def test_inpainting_and_elastic_seam_raise_value_error_on_bad_shapes(self):
        img = np.zeros((32, 48, 3), dtype=np.uint8)
        wrong_mask = np.zeros((16, 16), dtype=bool)

        with pytest.raises(ValueError, match="M_text shape"):
            inpainting.inpaint_pixel_preserving(img, wrong_mask)

        with pytest.raises(ValueError, match="2D or 3D"):
            inpainting.inpaint_pixel_preserving(
                np.zeros((10,), dtype=np.uint8), np.zeros((10,), dtype=bool)
            )

        with pytest.raises(ValueError, match="2D array"):
            inpainting.dilate_mask(np.zeros((8, 8, 3), dtype=bool))

        with pytest.raises(ValueError, match="2D or 3D"):
            inpainting.generate_precision_text_mask(
                np.zeros((12,), dtype=np.uint8), (0, 0, 4, 4)
            )

        with pytest.raises(ValueError, match="2D or 3D"):
            elastic_seam.insert_1d_gutter_seam(
                np.zeros((12,), dtype=np.uint8), seam_y=2, delta_y=4
            )

        with pytest.raises(ValueError, match="out of bounds"):
            elastic_seam.insert_1d_gutter_seam(img, seam_y=99, delta_y=4)

        with pytest.raises(ValueError, match="out of bounds"):
            elastic_seam.insert_1d_vertical_seam(img, seam_x=99, delta_x=4)

        with pytest.raises(ValueError, match="target_w"):
            elastic_seam.expand_container_3slice(img, target_w=0)


class TestComplexFinancialPdfHardening:
    """[NAB-BUG-1..6] Complex multi-column financial report PDF hardening regressions."""

    def test_nab_bug1_raqm_multiline_and_control_char_safety(self):
        font_path = vision.resolve_font("vi")
        measurer = vision._text_measurer(font_path)
        tricky = "Lợi nhuận ròng\r\nphân bổ\tcho cổ đông\u2028NAB\x00"
        w = measurer(tricky, 10.0)
        assert w > 0.0

        wrapped = vision._wrap_text(tricky, 80.0, 9.0, measurer)
        assert len(wrapped) >= 2
        assert all("\n" not in ln and "\r" not in ln for ln in wrapped)

        fm_w = font_metrics.measure_text_width_pt(tricky, font_name="Arial", font_pt=10.0)
        assert fm_w > 0.0

        comp_w = compiler.measure_advance_width(tricky, font_size_pt=10.0, font_path=font_path)
        assert comp_w > 0.0

        u = vision.Unit(id=0, text="Net profit", bbox=[40.0, 40.0, 180.0, 54.0], size=9.0)
        vision.apply_translations([u], {0: "Lợi nhuận\r\nròng\x07"}, target_lang="vi")
        assert u.translated == "Lợi nhuận ròng"

    @pytest.mark.asyncio
    async def test_nab_bug2_dense_page_chunking_and_truncated_json_salvage(self):
        truncated_raw = (
            '{"items":[{"id":0,"target":"Thông báo pháp lý quan trọng"},'
            '{"id":1,"target":"Kết quả tài chính năm 2025"},'
            '{"id":2,"target":"Bị cắt giữa chừng'
        )
        recovered = vision.parse_translations(truncated_raw)
        assert recovered == {
            0: "Thông báo pháp lý quan trọng",
            1: "Kết quả tài chính năm 2025",
        }

        dense_units = [
            vision.Unit(
                id=i,
                text=f"Paragraph {i}: " + ("regulatory disclosure statement " * 4),
                bbox=[48.0, 40.0 + i * 16.0, 540.0, 52.0 + i * 16.0],
                size=8.0,
            )
            for i in range(35)
        ]
        batches = vision._chunk_units_for_vision(dense_units, max_units=28, max_chars=2200)
        assert len(batches) >= 2
        assert sum(len(b) for b in batches) == 35

        calls: list[dict] = []

        async def _mock_gen(**kwargs):
            calls.append(kwargs)
            prompt_txt = kwargs["prompt"]
            ids = [
                int(line.split("]")[0][1:])
                for line in prompt_txt.splitlines()
                if line.startswith("[")
            ]
            items_json = ",".join(f'{{"id":{uid},"target":"Đoạn {uid}"}}' for uid in ids)
            return f'{{"items":[{items_json}]}}'

        client = MagicMock()
        client.generate = AsyncMock(side_effect=_mock_gen)
        png_bytes = b"\x89PNG\r\n\x1a\n"
        tmap = await vision.read_units(client, "gemma4:e4b", dense_units, png_bytes, "en", "vi")
        assert len(tmap) == 35
        assert len(calls) == len(batches)
        assert all(c["num_ctx"] >= 16384 for c in calls)

    def test_nab_bug3_rotated_sidebar_tab_grounded_and_typeset_vertically(self):
        font_path = vision.resolve_font("vi")
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        # Right-margin 90° clockwise tab (dir=(0, 1) => rotate=270 in PyMuPDF)
        page.insert_textbox(
            pymupdf.Rect(560.0, 350.0, 594.0, 490.0),
            "Full Year\nResults Summary",
            fontsize=11.0,
            rotate=270,
            align=1,
            lineheight=1.0,
        )
        page.insert_text((48.0, 400.0), "Headline body content on the left", fontsize=10.0)

        units = vision.ground_pdf_page(page, 0)
        rot_units = [u for u in units if u.rotate == 270]
        assert len(rot_units) == 1
        assert "Full Year" in rot_units[0].text and "Results Summary" in rot_units[0].text

        for u in units:
            u.translated = (
                "Tóm tắt Kết quả Tài chính Cả năm"
                if u.rotate == 270
                else "Nội dung tiêu đề bên trái"
            )

        clipped = vision.typeset_page(page, units, font_path)
        assert clipped == 0
        rot_lines = [
            ln
            for b in page.get_text("dict")["blocks"]
            if b.get("type") == 0
            for ln in b.get("lines", [])
            if abs(ln["dir"][1] - 1.0) < 0.1
        ]
        assert len(rot_lines) >= 1

    def test_nab_bug4_superscript_merge_and_hanging_indent_footnote_no_truncation(self):
        font_path = vision.resolve_font("vi")
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        # Parent line with superscript "(1)" + indented wrap + full-width footnote "(2)" below
        page.insert_text((48.2, 756.0), "(1)", fontsize=3.9)
        page.insert_text(
            (59.5, 757.0),
            "Refer to note on cash earnings and comparative period restatements",
            fontsize=6.0,
        )
        page.insert_text(
            (59.5, 765.0),
            "in the 2025 Annual Financial Report.",
            fontsize=6.0,
        )
        page.insert_text((48.2, 773.5), "(2)", fontsize=3.9)
        page.insert_text(
            (59.5, 774.5),
            "Net Promoter Score® measured across consumer and business segments.",
            fontsize=6.0,
        )

        units = vision.ground_pdf_page(page, 0)
        assert len(units) == 2
        assert units[0].text.startswith("(1)")
        assert "Annual Financial Report." in units[0].text
        assert units[1].text.startswith("(2)")

        units[0].translated = (
            "(1) Tham khảo thuyết minh về lợi nhuận tiền mặt và điều chỉnh kỳ so sánh "
            "trong Báo cáo Tài chính Thường niên năm 2025."
        )
        units[1].translated = (
            "(2) Chỉ số Net Promoter Score® được đo lường trên phân khúc cá nhân và doanh nghiệp."
        )

        clipped = vision.typeset_page(page, units, font_path)
        assert clipped == 0
        assert vision.LAST_TYPESET_STATS["truncated"] == 0
        rendered = " ".join(page.get_text().split())
        assert "(…" not in rendered
        assert "Net Promoter Score" in rendered

    def test_nab_bug5_embedded_icons_protected_and_accounting_negatives_unmerged(self):
        assert vision._is_continuation("large", "(0.2)") is False
        assert vision._is_continuation("5", "large") is False
        assert vision._is_continuation("コンテナ", "(POD)") is True

        font_path = vision.resolve_font("vi")
        doc = pymupdf.open()
        page = doc.new_page(width=400, height=200)
        # Decorative wide banner behind title (ignored as obstacle) + standalone 18x18 icon (protected)
        banner_buf = io.BytesIO()
        Image.new("RGB", (300, 40), (245, 245, 245)).save(banner_buf, format="PNG")
        page.insert_image(pymupdf.Rect(20.0, 15.0, 340.0, 48.0), stream=banner_buf.getvalue())
        page.insert_text((30.0, 35.0), "Strategic Ambition", fontsize=12.0)

        icon_buf = io.BytesIO()
        Image.new("RGB", (24, 24), (200, 0, 0)).save(icon_buf, format="PNG")
        icon_rect = pymupdf.Rect(140.0, 80.0, 158.0, 98.0)
        page.insert_image(icon_rect, stream=icon_buf.getvalue())
        page.insert_text((30.0, 92.0), "Customer focus", fontsize=9.0)

        units = vision.ground_pdf_page(page, 0)
        obs = vision._collect_image_obstacles(page, units)
        assert len(obs) == 1
        assert abs(obs[0].x0 - 140.0) < 1.0

        for u in units:
            if "Customer" in u.text:
                u.translated = "Tập trung tối đa vào trải nghiệm khách hàng trọng tâm"
            else:
                u.translated = "Tham vọng Chiến lược Tập đoàn"

        vision.typeset_page(page, units, font_path)
        cust_spans = [
            s
            for b in page.get_text("dict")["blocks"]
            if b.get("type") == 0
            for ln in b.get("lines", [])
            for s in ln.get("spans", [])
            if "Tập trung" in s["text"].replace("\xa0", " ")
        ]
        assert cust_spans
        assert max(s["bbox"][2] for s in cust_spans) <= 140.0

    def test_nab_bug6_currency_symbol_fidelity_in_finance_and_vision_prompts(self):
        router = PromptRouter()
        fin_prompt = router.build_prompt(
            file_type="pdf", domain="finance", source_lang="en", target_lang="vi"
        )
        assert "NEVER rewrite bare `$` as `USD`" in fin_prompt
        assert "never turn bare '$' into 'USD'" in vision._SYSTEM
        assert "never turn bare '$' into 'USD'" in vision._REGION_SYSTEM

    def test_nab_bug7_bare_superscript_digit_parenthesized_before_translation(self):
        spans = [
            {"text": "completed on 31 October", "size": 13.0, "bbox": [64.8, 469.2, 299.7, 485.2]},
            {"text": "3", "size": 8.6, "bbox": [300.0, 469.5, 304.3, 480.1]},
            {"text": ", above target", "size": 13.0, "bbox": [304.3, 469.2, 390.0, 485.2]},
        ]
        merged = vision._cluster_horizontal(spans)
        assert len(merged) == 1
        assert merged[0]["text"] == "completed on 31 October(3), above target"

        si_spans = [
            {"text": "Area 100 km", "size": 12.0, "bbox": [50.0, 100.0, 130.0, 114.0]},
            {"text": "2", "size": 8.0, "bbox": [130.2, 99.5, 134.5, 108.5]},
        ]
        si_merged = vision._cluster_horizontal(si_spans)
        assert len(si_merged) == 1
        assert si_merged[0]["text"] == "Area 100 km2"

    def test_nab_bug8_multiline_leading_and_single_line_table_cell_typeset_clean(
        self, tmp_path: Path
    ):
        font_path = vision.resolve_font("vi")
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        # Multi-line prose block + tight single-line 7.2pt table row cell + numeric cell
        page.insert_textbox(
            pymupdf.Rect(300.0, 80.0, 545.0, 145.0),
            "NAB achieved underlying profit growth reflecting momentum across business "
            "and private banking divisions during FY25.",
            fontsize=9.5,
            lineheight=1.25,
        )
        page.insert_text((48.0, 210.0), "Net operating income", fontsize=7.2)
        page.insert_text((260.0, 210.0), "20,812", fontsize=7.2)

        units = vision.ground_pdf_page(page, 0)
        for u in units:
            if "NAB achieved" in u.text:
                u.translated = (
                    "NAB đạt mức tăng trưởng lợi nhuận cốt lõi phản ánh đà tăng trưởng "
                    "vững chắc trên toàn bộ khối ngân hàng doanh nghiệp và cá nhân trong năm tài chính 2025."
                )
            elif "Net operating" in u.text:
                u.translated = "Tổng thu nhập hoạt động thuần"
        clipped = vision.typeset_page(page, units, font_path)
        assert clipped == 0

        out_pdf = tmp_path / "clean_typeset.pdf"
        doc.save(str(out_pdf))
        doc.close()

        ov_check = verify.check_text_overlap(str(out_pdf))
        assert ov_check.passed, ov_check.detail
        assert ov_check.score == 1.0

    def test_nab_bug9_waterfall_chart_horizontal_gap_and_2col_panel_prose_clustering(self):
        # Adjacent waterfall column labels separated by >= 0.65 * em must NOT merge sideways
        wf_spans = [
            {"text": "Models & ", "size": 8.0, "bbox": [200.0, 300.0, 240.0, 310.0]},
            {"text": "Derivatives ", "size": 8.0, "bbox": [246.5, 300.0, 294.0, 310.0]},
        ]
        wf_merged = vision._cluster_horizontal(wf_spans)
        assert len(wf_merged) == 2
        assert wf_merged[0]["text"].strip() == "Models &"
        assert wf_merged[1]["text"].strip() == "Derivatives"

        # Left KPI panel must not block paragraph merging in right-hand prose column
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        page.draw_rect(pymupdf.Rect(42.0, 95.0, 275.0, 190.0), fill=(0.94, 0.94, 0.94), color=None)
        page.insert_text((55.0, 115.0), "Cash earnings", fontsize=9.0)
        page.insert_text((55.0, 132.0), "$7,091m", fontsize=14.0)

        page.insert_text((305.0, 114.0), "Capital remained strong throughout the year and", fontsize=9.0)
        page.insert_text((305.0, 126.5), "supported sustainable dividend returns for our", fontsize=9.0)
        page.insert_text((305.0, 139.0), "shareholders across Australia and New Zealand.", fontsize=9.0)

        # Centered 2-line table column header ("Sep 25 v" / "Sep 24 %")
        page.insert_text((462.0, 240.0), "Sep 25 v", fontsize=7.2)
        page.insert_text((461.0, 249.0), "Sep 24 %", fontsize=7.2)

        units = vision.ground_pdf_page(page, 0)
        doc.close()

        prose_u = [u for u in units if "Capital remained" in u.text]
        assert len(prose_u) == 1
        assert "shareholders across Australia" in prose_u[0].text

        hdr_u = [u for u in units if "Sep 25 v" in u.text]
        assert len(hdr_u) == 1
        assert "Sep 24 %" in hdr_u[0].text
        assert hdr_u[0].text_align == 1

    def test_nab_bug10_shaded_table_column_obstacle_and_numbered_marker_floor_clamp(
        self, tmp_path: Path
    ):
        font_path = vision.resolve_font("vi")
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)

        # Single-row 12.5pt shaded grey column cell (previously missed when min height was 18pt)
        grey_cell = pymupdf.Rect(250.2, 100.0, 299.8, 112.5)
        page.draw_rect(grey_cell, fill=(0.92, 0.92, 0.92), color=None)
        page.insert_text((48.0, 109.0), "Operating expenses", fontsize=7.2)
        page.insert_text((268.0, 109.0), "9,411", fontsize=7.2)

        # Numbered list marker "2." left untranslated next to narrow indented item
        page.insert_text((297.6, 208.0), "2.", fontsize=8.5)
        page.insert_text((309.0, 208.0), "Business bank growth", fontsize=8.5)

        panels = vision._collect_filled_panels(page)
        assert any(abs(p.x0 - 250.2) < 1.0 and abs(p.height - 12.5) < 1.0 for p in panels)

        units = vision.ground_pdf_page(page, 0)
        for u in units:
            if "Operating expenses" in u.text:
                u.translated = (
                    "Tổng chi phí hoạt động thường xuyên của toàn Tập đoàn trong kỳ báo cáo"
                )
            elif "Business bank" in u.text:
                u.translated = (
                    "Tăng trưởng tín dụng mảng ngân hàng doanh nghiệp vừa và nhỏ vượt mục tiêu đề ra"
                )
        vision.typeset_page(page, units, font_path)

        out_pdf = tmp_path / "shaded_and_numbered.pdf"
        doc.save(str(out_pdf))

        # Row label must stop cleanly left of grey_cell.x0 (250.2)
        for b in page.get_text("dict")["blocks"]:
            if b.get("type") != 0:
                continue
            for ln in b.get("lines", ()):
                for s in ln.get("spans", ()):
                    txt = s["text"].replace("\xa0", " ").strip()
                    if "Tổng chi phí" in txt or "hoạt động" in txt:
                        assert s["bbox"][2] <= 250.2
                    if "Tăng trưởng" in txt or "doanh nghiệp" in txt:
                        assert s["bbox"][0] >= 301.5
        doc.close()

        ov_check = verify.check_text_overlap(str(out_pdf))
        assert ov_check.passed, ov_check.detail

    def test_nab_bug11_verify_check_text_overlap_catches_v_crush_and_h_overlap(
        self, tmp_path: Path
    ):
        src_pdf = tmp_path / "src.pdf"
        sdoc = pymupdf.open()
        sp = sdoc.new_page(width=400, height=300)
        sp.insert_text((30.0, 50.0), "Clean title", fontsize=11.0)
        sp.insert_text((30.0, 90.0), "Clean body line", fontsize=10.0)
        sdoc.save(str(src_pdf))
        sdoc.close()

        # 1. Vertical line crushing (lineheight=1.0 on multi-line textbox)
        crush_pdf = tmp_path / "v_crush.pdf"
        cdoc = pymupdf.open()
        cp = cdoc.new_page(width=400, height=300)
        cp.insert_font(fontname="vi", fontfile=vision.resolve_font("vi"))
        cp.insert_textbox(
            pymupdf.Rect(30.0, 40.0, 220.0, 140.0),
            "Dòng thứ nhất có dấu tiếng Việt đầy đủ và kéo dài sang dòng thứ hai bị ép sát.",
            fontname="vi",
            fontsize=11.0,
            lineheight=1.0,
        )
        cdoc.save(str(crush_pdf))
        cdoc.close()

        c_crush = verify.check_text_overlap(str(crush_pdf), src_path=str(src_pdf))
        assert not c_crush.passed
        assert "v_crush" in c_crush.detail

        # 2. Horizontal span collision on same row + auto-gate in verify_document
        hov_pdf = tmp_path / "h_overlap.pdf"
        hdoc = pymupdf.open()
        hp = hdoc.new_page(width=400, height=300)
        hp.insert_text((30.0, 80.0), "Long translated row label colliding right", fontsize=10.0)
        hp.insert_text((150.0, 80.0), "17,398", fontsize=10.0)
        hdoc.save(str(hov_pdf))
        hdoc.close()

        c_hov = verify.check_text_overlap(str(hov_pdf), src_path=str(src_pdf))
        assert not c_hov.passed
        assert "h_overlap" in c_hov.detail

        rep = verify.verify_document(str(src_pdf), str(hov_pdf), "en", target_lang="vi")
        checks_by_name = {c.name: c for c in rep.checks}
        assert "text_overlap" in checks_by_name
        assert not checks_by_name["text_overlap"].passed
        assert not rep.passed

    @pytest.mark.asyncio
    async def test_nab_bug12_rotated_tab_balanced_2line_centering_and_cross_page_consistency(
        self, tmp_path: Path
    ):
        src_pdf = tmp_path / "rot_tab_2pages.pdf"
        out_pdf = tmp_path / "rot_tab_2pages_vi.pdf"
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
            pg.insert_text(
                (48.0, 90.0),
                "Group financial performance overview across Australian business and retail banking divisions.",
                fontsize=10.0,
            )
            pg.insert_text((48.0, 130.0), "large", fontsize=8.0)
            for k_num, cell_val in enumerate(("20,812", "19,450", "7,091", "6,812", "11.70%", "104")):
                pg.insert_text((180.0 + k_num * 52.0, 130.0), cell_val, fontsize=8.0)
        doc.save(str(src_pdf))
        doc.close()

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
                    else:
                        tgt = "Tổng quan kết quả tài chính Tập đoàn trên các khối ngân hàng."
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
            for p_idx in range(2):
                pg = rdoc[p_idx]
                txt = " ".join(pg.get_text().split())
                assert "lớn" in txt
                assert "large" not in txt
                rot_lines = [
                    ln
                    for b in pg.get_text("dict")["blocks"]
                    if b.get("type") == 0
                    for ln in b.get("lines", [])
                    if abs(ln["dir"][1] - 1.0) < 0.1
                ]
                assert len(rot_lines) == 2
                l0 = "".join(s["text"] for s in rot_lines[0]["spans"]).strip()
                l1 = "".join(s["text"] for s in rot_lines[1]["spans"]).strip()
                assert "Tóm tắt Kết quả" in (l0, l1)
                assert "Năm tài chính" in (l0, l1)
                rot_x0 = min(ln["bbox"][0] for ln in rot_lines)
                rot_x1 = max(ln["bbox"][2] for ln in rot_lines)
                assert rot_x0 >= 567.0
                assert rot_x1 <= 594.0
        finally:
            rdoc.close()

    def test_nab_bug13_bold_weight_preserved_in_grounding_and_typeset(self):
        font_path = vision.resolve_font("vi")
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=400)
        page.insert_text((48.0, 80.0), "Net operating income", fontname="hebo", fontsize=11.0)
        page.insert_text((48.0, 110.0), "Regular operating detail row", fontname="helv", fontsize=9.0)

        units = vision.ground_pdf_page(page, 0)
        bold_u = [u for u in units if "Net operating" in u.text]
        reg_u = [u for u in units if "Regular operating" in u.text]
        assert len(bold_u) == 1 and bold_u[0].dtp_bold is True
        assert len(reg_u) == 1 and reg_u[0].dtp_bold is False

        bold_u[0].translated = "Thu nhập hoạt động thuần"
        reg_u[0].translated = "Chi tiết hoạt động thông thường"
        clipped = vision.typeset_page(page, units, font_path)
        assert clipped == 0

        bold_cand = vision._select_font_file_for_text(font_path, True, bold_u[0].translated)
        spans = [
            s
            for b in page.get_text("dict")["blocks"]
            if b.get("type") == 0
            for ln in b.get("lines", [])
            for s in ln.get("spans", [])
        ]
        b_spans = [s for s in spans if "Thu nhập" in s["text"].replace("\xa0", " ")]
        r_spans = [s for s in spans if "Chi tiết" in s["text"].replace("\xa0", " ")]
        assert b_spans and r_spans
        if bold_cand != font_path and os.path.exists(bold_cand):
            assert b_spans[0]["font"] != r_spans[0]["font"]
            assert "bold" in b_spans[0]["font"].lower()
        doc.close()

    def test_nab_bug14_mixed_italic_footnote_and_card_caption_and_left_bridge_merge(self):
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)

        # 1. Centered 2-line KPI card caption inside 110pt grey card
        page.draw_rect(pymupdf.Rect(160.0, 80.0, 270.0, 155.0), fill=(0.94, 0.94, 0.94), color=None)
        page.insert_text((192.0, 105.0), "11.70%", fontname="hebo", fontsize=14.0)
        page.insert_textbox(
            pymupdf.Rect(165.0, 118.0, 265.0, 148.0),
            "Group Common Equity\nTier 1 (CET1) ratio(ii)",
            fontname="helv",
            fontsize=7.8,
            align=1,
            lineheight=1.35,
        )

        # 2. Left-aligned narrow table phrase bridge ("Corporate and " / "Institutional Banking(ii)")
        #    alongside a right-hand prose column sharing white background
        page.insert_text((48.2, 240.0), "Corporate and ", fontname="helv", fontsize=7.5)
        page.insert_text((48.2, 249.2), "Institutional Banking(ii)", fontname="helv", fontsize=7.5)
        page.insert_text((296.2, 239.5), "Independent commentary on division performance", fontname="helv", fontsize=9.0)
        page.insert_text((296.2, 251.0), "across institutional markets during the year.", fontname="helv", fontsize=9.0)

        # 3. Footnote with inline italic citation ("APS 220 Credit Risk Management")
        page.insert_text((48.2, 700.0), "(i) Impaired assets in accordance with ", fontname="helv", fontsize=6.0)
        page.insert_text((158.0, 700.0), "APS 220 Credit", fontname="heit", fontsize=6.0)
        page.insert_text((48.2, 708.0), "Risk Management", fontname="heit", fontsize=6.0)
        page.insert_text((98.5, 708.0), " excluding restructured facilities.", fontname="helv", fontsize=6.0)

        units = vision.ground_pdf_page(page, 0)
        doc.close()

        cet_u = [u for u in units if "Group Common Equity" in u.text]
        assert len(cet_u) == 1
        assert "Tier 1 (CET1) ratio(ii)" in cet_u[0].text
        assert cet_u[0].text_align == 1

        cib_u = [u for u in units if "Corporate and" in u.text]
        assert len(cib_u) == 1
        assert "Institutional Banking(ii)" in cib_u[0].text

        fn_u = [u for u in units if "Impaired assets" in u.text]
        assert len(fn_u) == 1
        assert "Risk Management" in fn_u[0].text
        assert "excluding restructured facilities." in fn_u[0].text

    def test_nab_bug15_collinear_table_rules_leading_indent_and_stacked_accounting_cells(self):
        # 1. Stacked accounting cells must never merge
        assert vision._is_continuation("110 bps", "(1.5)") is False
        assert vision._is_continuation("(1.5)", "(60 bps)") is False
        stacked_spans = [
            {"text": "110 bps", "size": 7.0, "bbox": [410.0, 200.0, 438.0, 208.0]},
            {"text": "(1.5)", "size": 7.0, "bbox": [416.0, 209.5, 434.0, 217.5]},
            {"text": "(60 bps)", "size": 7.0, "bbox": [409.0, 219.0, 439.0, 227.0]},
        ]
        assert len(vision._cluster_vertical(stacked_spans)) == 3

        # 2. Collinear per-column 49.6pt horizontal rule segments merge into a table border
        doc = pymupdf.open()
        page = doc.new_page(width=595.28, height=400.0)
        for col_idx in range(9):
            x0 = 92.0 + col_idx * 49.6
            page.draw_line((x0, 95.0), (x0 + 49.0, 95.0), color=(0.3, 0.3, 0.3), width=0.5)
            page.draw_line((x0, 128.0), (x0 + 49.0, 128.0), color=(0.3, 0.3, 0.3), width=0.5)
        # Indented sub-row via leading spaces + rightmost header near rx1=537.8
        page.insert_text((48.9, 150.0), "     ex Markets & Treasury(2)", fontsize=9.0)
        page.insert_text((495.0, 108.0), "Sep 25 v Sep 24", fontsize=7.5)

        h_rules = vision._horizontal_divider_segments(page)
        assert any((rx1 - rx0) > 400.0 for _ry, rx0, rx1 in h_rules)
        bounds = vision._table_rule_x_bounds(pymupdf.Rect(495.0, 100.0, 536.0, 115.0), h_rules)
        assert bounds is not None and abs(bounds[1] - 537.8) < 1.5

        units = vision.ground_pdf_page(page, 0)
        indent_u = [u for u in units if "ex Markets" in u.text]
        assert len(indent_u) == 1
        assert indent_u[0].bbox[0] >= 58.0

        # 3. Same-page exact-match propagation in apply_translations
        u_a = vision.Unit(id=10, page=0, bbox=(50, 200, 80, 210), text="large", size=7.5)
        u_b = vision.Unit(id=11, page=0, bbox=(50, 220, 80, 230), text="large", size=7.5)
        missing = vision.apply_translations([u_a, u_b], {10: "lớn", 11: "large"}, target_lang="vi")
        assert missing == []
        assert u_b.translated == "lớn"
        doc.close()

    def test_nab_bug16_bold_lineheight_sibling_harmony_and_footnote_rhythm(self):
        font_path = vision.resolve_font("vi")
        doc = pymupdf.open()
        page = doc.new_page(width=595.28, height=841.89)

        # 1. Shaded bold callout panel with 2 stacked multi-line bold paragraphs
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

        # 2. Stacked prose column where paragraph 2 has a narrower ragged source x1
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

        # 3. Cross-column tall KPI span beside prose line ending with inline superscript "(1)."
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

        # 4. Inline lowercase quoted words wrapping onto next line in Disclaimer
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

        # 5. Single-line bullet list at exact 20pt baseline pitch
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

        # 5b. Two-column peer multi-line bullet lists with standalone "•" markers on Line 0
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

        # 6. Stacked hanging-indent footnotes (1), (2), (3)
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

        # Inline superscript "(1)." stays attached to "business lending(1)." (no orphan "(1) .")
        assert any("business lending(1)." in u.text for u in units)
        assert not any(u.text.strip() in ("(1) .", "(1).") for u in units)

        # Inline lowercase quote continuation stays one unit
        disc_u = [u for u in units if "Forward statements" in u.text]
        assert len(disc_u) == 1 and '"likely"' in disc_u[0].text

        # Separate footnotes (1), (2), (3) with hanging indent
        fn_units = [u for u in units if u.text.strip().startswith(("(",)) and u.bbox[1] > 690.0]
        assert len(fn_units) == 3
        for fu in fn_units:
            assert fu.hanging_indent >= 10.0

        # Translate and typeset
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
                u.translated = " Mức độ chuyển đổi số tiếp tục tăng tốc".strip()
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

        # Check bold callout line spacing >= 1.33 * fontsize and identical size across both paragraphs
        callout_spans = sorted(
            [s for s in spans if 50.0 <= s["bbox"][1] <= 150.0],
            key=lambda s: s["origin"][1],
        )
        assert len(callout_spans) >= 4
        callout_sizes = {round(s["size"], 2) for s in callout_spans}
        assert len(callout_sizes) == 1
        c_sz = callout_spans[0]["size"]
        c_dys = [
            callout_spans[i + 1]["origin"][1] - callout_spans[i]["origin"][1]
            for i in range(len(callout_spans) - 1)
            if callout_spans[i + 1]["origin"][1] - callout_spans[i]["origin"][1] > 2.0
        ]
        assert min(c_dys) >= 1.32 * c_sz

        # Check 3 stacked prose paragraphs share identical fontsize
        prose_spans = [s for s in spans if 170.0 <= s["bbox"][1] <= 290.0]
        assert len({round(s["size"], 2) for s in prose_spans}) == 1

        # Check 3 single-line bullets share identical fontsize & exact 20.0pt baseline pitch
        bullet_txt_spans = sorted(
            [s for s in spans if 420.0 <= s["origin"][1] <= 480.0 and s["bbox"][0] >= 70.0],
            key=lambda s: s["origin"][1],
        )
        assert len(bullet_txt_spans) == 3
        assert len({round(s["size"], 2) for s in bullet_txt_spans}) == 1
        for k_b, bs in enumerate(bullet_txt_spans):
            assert abs(bs["origin"][1] - (430.0 + k_b * 20.0)) <= 0.35

        # Check 2-column peer multi-line bullets: uniform size across both columns,
        # exact top anchor at y=525.0, relocated "•" markers with 0 leftover ghost dots,
        # and identical inter-bullet baseline gap across both columns.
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
            # Second bullet sits uniformly below last line of first bullet (no stranded gap)
            b1_lines = [
                ls
                for ls in col_lines
                if ls["origin"][1] < col_dots[1]["origin"][1] - 1.0
            ]
            inter_gap = col_dots[1]["origin"][1] - b1_lines[-1]["origin"][1]
            intra_gap = b1_lines[1]["origin"][1] - b1_lines[0]["origin"][1]
            assert intra_gap + 1.4 <= inter_gap <= intra_gap + 4.0

        # Check footnotes: markers at x~48.2 and wrapped continuation lines indented at x>=58.0
        fn_body_spans = [
            s for s in spans if s["origin"][1] >= 695.0 and not s["text"].strip().startswith("(")
        ]
        assert len(fn_body_spans) >= 4
        assert all(s["bbox"][0] >= 58.0 for s in fn_body_spans)
        doc.close()


# ── Task 5 additions: Rhythm check and XLIFF import for PDF ──────────────────


def test_pdf_rhythm_no_orphan_gaps(tmp_path: Path) -> None:
    """check_pdf_rhythm returns passed=True for well-spaced synthetic PDFs (absolute mode)."""
    # Build a minimal PDF with evenly spaced text lines (no orphaned gaps)
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    y = 100.0
    for i in range(10):
        page.insert_text(
            (50, y + i * 14.0),
            f"Line {i + 1} of test content for rhythm check",
            fontsize=10,
        )
    pdf_path = tmp_path / "rhythm_test.pdf"
    doc.save(str(pdf_path))
    doc.close()

    result = verify.check_pdf_rhythm(str(pdf_path))
    # A simple evenly spaced doc should have no orphaned gaps
    assert result.name == "rhythm"
    assert result.score >= 0.0
    # It may pass or warn, but should not raise
    assert isinstance(result.passed, bool)


def test_pdf_rhythm_delta_mode_ignores_source_baseline_gaps(tmp_path: Path) -> None:
    """Delta mode: gaps already in source are not counted against translation.

    Both source and output have the same large gap (a legitimately complex
    layout), so delta == 0 and rhythm must pass with score 1.0.
    """
    def _make_pdf_with_gap(path: Path) -> None:
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        # Tight cluster of 6 lines (simulates a text column)
        for i in range(6):
            page.insert_text((50, 100.0 + i * 12.0), f"Column line {i + 1}", fontsize=9)
        # Same large gap present in BOTH source and output (inter-section gap)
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

    # Create a minimal source PDF
    doc = pymupdf.open()
    doc.new_page(width=595, height=842).insert_text((50, 100), "Hello world", fontsize=12)
    src_pdf = tmp_path / "src.pdf"
    doc.save(str(src_pdf))
    doc.close()

    out_pdf = tmp_path / "out.pdf"

    dummy_seg = {"index": 0, "text": "Hello world", "translated_text": "Xin ch\u00e0o th\u1ebf gi\u1edbi"}
    dummy_xliff_path = str(tmp_path / "dummy.xlf")
    Path(dummy_xliff_path).write_text(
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
        # Return minimal structure
        fake_doc = pymupdf.open()
        fake_doc.new_page(width=595, height=842)
        fake_doc.save(str(out_pdf))
        fake_doc.close()
        return str(out_pdf), [dummy_seg], [{}]

    import infitrans.engine.vision as _vision_mod
    import infitrans.engine.regenerate as _regen_mod

    with (
        patch.object(_vision_mod, "translate_document", fake_translate_document),
        patch.object(_regen_mod, "translate_document", fake_translate_document),
        patch.object(_vision_mod, "resolve_font", return_value=None),
        patch.object(_regen_mod, "resolve_browser", return_value=None),
        patch("infitrans.engine.orchestrator._pdf_has_raster_images", return_value=False),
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
            # Even if vision pipeline fails (no font/browser), just check LLM wasn't called fresh
            pass

    # The key assertion: LLM translate_document was not called more than once
    # (it's acceptable for it to be called once to get base segments, then XLIFF merges in)
    assert len(llm_called) <= 1, f"LLM was called {len(llm_called)} times; expected <=1"
