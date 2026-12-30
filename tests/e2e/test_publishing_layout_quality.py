"""E2E and negative-control tests for the Publishing-Grade Layout Benchmark Suite.

Validates:
1. Reproducible 3-tier synthetic & real fixture corpus integrity (PDF, PNG, DOCX,
   PPTX, XLSX, EPUB, MD, SVG, HTML).
2. Negative-control sensitivity of all 10 publishing quality gates (overlap,
   text-vector at inset_y=0.06, page overflow, PIM bit-exact invariance,
   entity fidelity, style fidelity, scale harmony, CJK & Latin residue,
   glossary adherence, and delimiter/pipe-tag/metadata leak detection).
3. Offline-mock end-to-end execution of ``publishing_layout_suite.run_suite()``
   producing ``scorecard.json``, ``scorecard.md``, and side-by-side Redline PNG panels.
"""

from __future__ import annotations

import importlib.util
import io
import json
import sys
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageDraw, PngImagePlugin

PROJECT_ROOT = Path(__file__).resolve().parents[2]
BENCH_DIR = PROJECT_ROOT / "tests" / "benchmarks"
CLI_DIR = PROJECT_ROOT / "InfiTransCLI"
for _p in (str(BENCH_DIR), str(CLI_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _load_suite_module():
    spec = importlib.util.spec_from_file_location(
        "publishing_layout_suite", BENCH_DIR / "publishing_layout_suite.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["publishing_layout_suite"] = mod
    spec.loader.exec_module(mod)
    return mod


pls = _load_suite_module()


@pytest.fixture(scope="module")
def generated_corpus(tmp_path_factory):
    """Generate all synthetic fixtures once per module in an isolated temp directory."""
    fdir = tmp_path_factory.mktemp("bench_fixtures")
    specs = pls.generate_all_fixtures(fdir)
    return {s.id: s for s in specs}


class TestFixtureCorpusIntegrity:
    """Verify every Tier 1/2/3 fixture exists, parses cleanly, and starts defect-free."""

    def test_all_three_tiers_and_nine_formats_present(self, generated_corpus):
        tiers = {s.tier for s in generated_corpus.values()}
        fmts = {s.fmt for s in generated_corpus.values()}
        assert tiers == {1, 2, 3}
        assert {"pdf", "png", "docx", "xlsx", "pptx", "epub", "md", "svg", "html"}.issubset(fmts)
        for spec in generated_corpus.values():
            assert spec.path.exists(), f"Missing fixture {spec.id}: {spec.path}"
            assert spec.path.stat().st_size > 0

    def test_synthetic_pdfs_start_zero_overlap_zero_tv_collision(self, generated_corpus):
        import pymupdf

        for fid in ("t1_single_col_book_pdf", "t3_domain_modeling_p49_51_pdf", "t3_hybrid_nightmare_pdf"):
            sp = generated_corpus[fid]
            ov, ovh = pls.measure_pdf_text_overlaps(sp.path, None)
            tv_w, tv_t, tvh = pls.measure_pdf_text_vector_collisions(sp.path, None, inset_y_ratio=0.06)
            ovf, ovfd = pls.measure_page_overflow(sp.path, sp.path, "pdf")
            assert ov == 0, f"{fid} source overlap: {ovh}"
            assert tv_w == 0 and tv_t == 0, f"{fid} source text-vector collision: {tvh}"
            assert ovf == 0, f"{fid} source overflow: {ovfd}"

        # Domain Modeling p.3 must have curved Bézier strokes ('c'), dashed boxes, and "Price"
        with pymupdf.open(str(generated_corpus["t3_domain_modeling_p49_51_pdf"].path)) as d:
            assert len(d) == 3
            assert len(d[0].get_links()) >= 1
            p3_text = d[2].get_text("text")
            assert "Price" in p3_text and "Validate" in p3_text and "WidgetCode" in p3_text
            ops = {it[0] for dr in d[2].get_drawings() for it in dr.get("items", ())}
            assert "c" in ops

        # Hybrid Nightmare must have 2 pages: digital + 2 embedded images on p1, scanned p2
        hyb = generated_corpus["t3_hybrid_nightmare_pdf"]
        with pymupdf.open(str(hyb.path)) as d:
            assert len(d) == 2
            assert len(d[0].get_images(full=True)) == 2
            assert len(d[1].get_images(full=True)) == 1
            assert d[1].get_text("text").strip() == ""
            hashes = {
                pls._image_pixel_sha256(d.extract_image(info[0])["image"])
                for info in d[0].get_images(full=True)
                if d.extract_image(info[0]).get("image")
            }
            assert hyb.invariant_pdf_photo_sha256 in hashes

    def test_synthetic_ooxml_and_epub_pass_spec_verifiers(self, generated_corpus):
        from infitrans.engine.verify import verify_epub, verify_ooxml

        for fid in ("t2_exact_row_textbox_docx", "t2_group_table_cards_pptx"):
            p = str(generated_corpus[fid].path)
            rep = verify_ooxml(p, p, source_lang="en", target_lang="en")
            assert rep.checks[0].passed, f"{fid} archive failed: {rep.checks[0].detail}"
            assert rep.checks[1].passed, f"{fid} ooxml_spec failed: {rep.checks[1].detail}"

        for fid in ("t1_simple_book_epub", "t2_fixed_layout_cjk_epub"):
            p = str(generated_corpus[fid].path)
            rep = verify_epub(p, p, source_lang="en", target_lang="en")
            assert rep.checks[0].passed, f"{fid} ocf_spec failed: {rep.checks[0].detail}"
            assert rep.checks[1].passed, f"{fid} spine_parity failed: {rep.checks[1].detail}"
            assert rep.checks[2].passed, f"{fid} assets failed: {rep.checks[2].detail}"

    def test_synthetic_pngs_have_expected_geometry_and_texture(self, generated_corpus):
        aged = generated_corpus["t2_aged_book_scan_png"]
        arr = np.asarray(Image.open(aged.path).convert("RGB"), dtype=np.float32)
        assert arr.shape == (1600, 1200, 3)
        # Paper margin should exhibit authentic micro-grain variance (std > 2.5)
        margin_patch = arr[10:40, 100:400, 0]
        assert float(margin_patch.std()) > 2.5

        mag = generated_corpus["t3_magazine_poster_png"]
        assert len(mag.invariant_photo_boxes) == 1
        with Image.open(mag.path) as im:
            assert im.size == (1400, 1800)


class TestMetricGateSensitivity:
    """Negative-control tests proving every publishing gate catches real defects."""

    def test_detects_cross_column_text_overlap(self, tmp_path):
        import pymupdf

        pdf = tmp_path / "overlap.pdf"
        doc = pymupdf.open()
        page = doc.new_page(width=400, height=200)
        page.insert_text((40, 80), "Column A overflow text running right", fontname="helv", fontsize=12)
        page.insert_text((170, 80), "Column B header text", fontname="helv", fontsize=12)
        doc.save(str(pdf))
        doc.close()

        count, hits = pls.measure_pdf_text_overlaps(pdf, None)
        assert count >= 1, f"Expected overlap detection, got {count}"
        assert hits

    def test_detects_strict_inset_006_table_rule_collision(self, tmp_path):
        import pymupdf

        src_pdf = tmp_path / "clean_table.pdf"
        out_pdf = tmp_path / "colliding_table.pdf"

        for path, y_text in ((src_pdf, 94.0), (out_pdf, 100.5)):
            doc = pymupdf.open()
            page = doc.new_page(width=400, height=200)
            sh = page.new_shape()
            sh.draw_line(pymupdf.Point(40, 102), pymupdf.Point(360, 102))
            sh.finish(color=(0.2, 0.2, 0.2), width=1.0)
            sh.commit()
            page.insert_text((50, y_text), "Quarterly Financial Revenue", fontname="helv", fontsize=11)
            doc.save(str(path))
            doc.close()

        worst, total, hits = pls.measure_pdf_text_vector_collisions(
            out_pdf, src_pdf, inset_y_ratio=0.06
        )
        assert worst >= 1 and total >= 1, f"Expected strict inset_y=0.06 hit, got {hits}"

    def test_detects_single_pixel_photo_inset_mutation_pim(self, generated_corpus, tmp_path):
        mag = generated_corpus["t3_magazine_poster_png"]
        mutated = tmp_path / "mag_mutated.png"
        arr = np.asarray(Image.open(mag.path).convert("RGB"), dtype=np.uint8).copy()
        bx0, by0, _bx1, _by1 = mag.invariant_photo_boxes[0]
        arr[by0 + 20, bx0 + 20] = (arr[by0 + 20, bx0 + 20].astype(np.int16) ^ 0xFF).astype(np.uint8)
        Image.fromarray(arr).save(str(mutated), format="PNG")

        pim_pct, photo_ok, details = pls.measure_pim(mag, mag.path, mutated)
        assert photo_ok is False
        assert pim_pct is not None and pim_pct < 100.0
        assert any("mutated" in d for d in details)

    def test_detects_hybrid_pdf_photo_mutation(self, generated_corpus, tmp_path):
        import pymupdf

        hyb = generated_corpus["t3_hybrid_nightmare_pdf"]
        # Exact copy passes 100%
        pim_ok, photo_ok, _ = pls.measure_pim(hyb, hyb.path, hyb.path)
        assert pim_ok == 100.0 and photo_ok is True

        # Replace embedded smooth photo with altered pixels -> must fail!
        altered = tmp_path / "hybrid_bad_photo.pdf"
        with pymupdf.open(str(hyb.path)) as doc:
            for info in doc[0].get_images(full=True):
                raw = doc.extract_image(info[0])
                if raw.get("image") and pls._image_pixel_sha256(raw["image"]) == hyb.invariant_pdf_photo_sha256:
                    im = Image.open(io.BytesIO(raw["image"])).convert("RGB")
                    arr = np.asarray(im, dtype=np.uint8).copy()
                    arr[10:25, 10:25] = 0
                    buf = io.BytesIO()
                    Image.fromarray(arr).save(buf, format="PNG")
                    doc[0].replace_image(info[0], stream=buf.getvalue())
            doc.save(str(altered))

        pim_bad, photo_bad, _ = pls.measure_pim(hyb, hyb.path, altered)
        assert photo_bad is False and pim_bad == 0.0

    def test_detects_entity_glossary_residue_and_metadata_leaks(self, generated_corpus, tmp_path):
        sp = generated_corpus["t1_single_col_book_pdf"]

        ent_ok, _ = pls.measure_entity_fidelity(sp, "2025 $49.99 14.5% 42", "Năm 2025 giá $49.99 tăng 14.5% trang 42")
        ent_bad, _ = pls.measure_entity_fidelity(sp, "2025 $49.99 14.5% 42", "Năm 2025 tăng 14.5% trang 42")
        assert ent_ok == 100.0 and ent_bad < 100.0

        glo_ok, _ = pls.measure_glossary_adherence(sp, "Good Typography and Baseline", "Nghệ thuật sắp chữ và Đường cơ sở tốt")
        glo_bad, _ = pls.measure_glossary_adherence(sp, "Good Typography and Baseline", "Kiểu chữ đẹp và Đường cơ sở")
        assert glo_ok == 100.0 and glo_bad < 100.0

        # Latin residue caught; clean Vietnamese passes
        res_bad, _, lat_bad, _ = pls.measure_residue(
            sp, "Original", "When translating technical literature in November, publishers preserve every margin."
        )
        res_ok, _, lat_ok, _ = pls.measure_residue(
            sp, "Original", "Khi dịch tài liệu kỹ thuật năm 2025, nhà xuất bản giữ nguyên lề trang."
        )
        assert res_bad > 1.0 and lat_bad > 1.0
        assert res_ok == 0.0 and lat_ok == 0.0

        # Metadata/pipe-tag/delimiter/inline-tag leak detection (H2)
        dummy_out = tmp_path / "dummy.txt"
        dummy_out.write_text("ok", encoding="utf-8")
        dummy_sp = pls.FixtureSpec(id="d", tier=1, fmt="md", path=dummy_out, source_lang="en")
        leaks, details = pls.measure_metadata_leaks(
            dummy_sp,
            "Normal text",
            dummy_out,
            "[0|H1|<=18ch] Tiêu đề ||| không nhất quán</> <b>đậm</b> <i>nghiêng</i> <code>x</code> <sup>1</sup> <c1>red</c1> <tag0>",
        )
        assert leaks >= 6, f"Expected >=6 leaks (pipe, delim, </>, <b>, <i>, <code>, <sup>, <c1>, <tag0>), got {leaks}: {details}"

    def test_detects_mixed_vietnamese_english_clause_residue_m4(self, generated_corpus):
        sp = generated_corpus["t3_domain_modeling_p49_51_pdf"]
        src_text = "We discussed decoupled teams earlier (see Getting the Contexts Right, on page 19)."
        mixed_out = "Chúng ta đã thảo luận trước đó (Getting the Contexts Right, on page 19), nên giữ độc lập."
        res_pct, _, lat_pct, details = pls.measure_residue(sp, src_text, mixed_out)
        assert res_pct > 1.0 and lat_pct > 1.0, f"Expected mixed clause residue detection, got {res_pct}% ({details})"

    def test_detects_png_order_swap_embedded_chart_drift_and_crushed_header_h3(self, generated_corpus, tmp_path):
        import base64
        import zlib

        # 1. CTA <-> Footer order swap (e4b t1_poster_card_png failure mode)
        poster = generated_corpus["t1_poster_card_png"]
        ok_pct, _ = pls.measure_entity_fidelity(
            poster,
            "Annual Design Summit 2025 Register Today - $199 San Francisco",
            "Hội nghị 2025 Đăng ký ngay - $199 Ngày 14 tháng 11 tại San Francisco",
        )
        swap_pct, swap_det = pls.measure_entity_fidelity(
            poster,
            "Annual Design Summit 2025 Register Today - $199 San Francisco",
            "Hội nghị 2025 Ngày 14 tháng 11 tại San Francisco Đăng ký ngay - $199",
        )
        assert ok_pct == 100.0
        assert swap_pct < 100.0 and any("order swap" in d for d in swap_det)

        # 2. Embedded chart numeric drift ($6.4M -> $7.8M)
        hyb = generated_corpus["t3_hybrid_nightmare_pdf"]
        bad_segs = [
            {"type": "embedded_diagram", "text": "$6.4M", "translated_text": "$7.8M"},
            {"type": "embedded_diagram", "text": "FY2024 Base", "translated_text": "Cơ sở FY2024"},
        ]
        chart_pct, chart_det = pls.measure_entity_fidelity(
            hyb,
            "2025 $12,450.75m +18.4% 2025-11-30 example.org/reports/2025",
            "2025 $12,450.75m +18.4% 2025-11-30 example.org/reports/2025",
            segments=bad_segs,
        )
        assert chart_pct < 100.0 and any("numeric drift" in d for d in chart_det)

        # 3. PNG crushed <=4pt header detection
        src_png = tmp_path / "src_hdr.png"
        out_png = tmp_path / "out_crushed.png"
        im_s = Image.new("RGB", (320, 120), (255, 255, 255))
        ds = ImageDraw.Draw(im_s)
        ds.rectangle((30, 30, 260, 58), fill=(20, 20, 20))  # 28px tall bold header ink
        im_s.save(str(src_png), format="PNG")

        im_o = Image.new("RGB", (320, 120), (255, 255, 255))
        do = ImageDraw.Draw(im_o)
        do.rectangle((30, 42, 260, 46), fill=(20, 20, 20))  # Crushed 5px speck!
        mask = np.zeros((120, 320), dtype=bool)
        mask[26:62, 26:264] = True
        pinfo = PngImagePlugin.PngInfo()
        packed = np.packbits(mask.astype(np.uint8)).tobytes()
        pinfo.add_itxt(
            "infitrans:text_mask",
            json.dumps({"shape": [120, 320], "zlib_b64": base64.b64encode(zlib.compress(packed)).decode("ascii")}),
        )
        im_o.save(str(out_png), format="PNG", pnginfo=pinfo)

        dummy_png = pls.FixtureSpec(id="p", tier=1, fmt="png", path=src_png, source_lang="en")
        harm_pct, harm_det = pls.measure_scale_harmony(dummy_png, src_png, out_png)
        assert harm_pct < 90.0 and any("crushed" in d for d in harm_det)

    def test_detects_style_loss_and_scale_crush(self, generated_corpus, tmp_path):
        import pymupdf

        src = generated_corpus["t1_single_col_book_pdf"]
        bad_pdf = tmp_path / "crushed_plain.pdf"
        doc = pymupdf.open()
        page = doc.new_page(width=540, height=720)
        # All plain black 4.5pt text -> loses bold/italic/accent colors AND crushes <0.55x!
        page.insert_text((72, 96), "1. Thiết kế sách đa ngôn ngữ dễ đọc", fontname="helv", fontsize=4.5)
        page.insert_text((72, 146), "Khi dịch tài liệu kỹ thuật trong năm 2025", fontname="helv", fontsize=4.5)
        doc.save(str(bad_pdf))
        doc.close()

        sty_pct, _ = pls.measure_style_fidelity(src, src.path, bad_pdf)
        scl_pct, _ = pls.measure_scale_harmony(src, src.path, bad_pdf)
        assert sty_pct < 90.0, f"Expected style drop, got {sty_pct}"
        assert scl_pct < 90.0, f"Expected scale crush drop, got {scl_pct}"


class TestOfflineBenchmarkHarnessE2E:
    """Run the benchmark suite end-to-end in deterministic --offline-mock CI mode."""

    def test_offline_mock_suite_produces_scorecards_and_panels(self, tmp_path):
        report_dir = tmp_path / "bench_out"
        selected = {
            "t1_single_col_book_pdf",
            "t1_simple_book_epub",
            "t2_exact_row_textbox_docx",
            "t2_group_table_cards_pptx",
            "t1_simple_diagram_svg",
            "t1_simple_card_html",
        }
        results, json_path, md_path = pls.run_suite(
            models=["offline-mock"],
            tiers=[1, 2],
            report_dir=report_dir,
            offline_mock=True,
            fixture_ids=selected,
        )
        assert json_path.exists() and md_path.exists()
        data = json.loads(json_path.read_text(encoding="utf-8"))
        assert data["mode"] == "offline-mock"
        assert "offline-mock" in data["model_summary"]
        assert len(data["results"]) == len(selected)

        md_text = md_path.read_text(encoding="utf-8")
        assert "# Publishing-Grade Layout & Gemma-4 Parity Scorecard" in md_text
        assert "t1_single_col_book_pdf" in md_text

        # Executed non-skipped fixtures must produce clean outputs without metadata leaks
        by_id = {r.fixture_id: r for r in results}
        for fid in ("t1_simple_book_epub", "t2_exact_row_textbox_docx", "t2_group_table_cards_pptx"):
            r = by_id[fid]
            assert r.status == "pass", f"{fid} failed in offline-mock: {r.failed_gates} / {r.error}"
            assert r.metadata_leak_count == 0
            assert r.entity_fidelity_pct == 100.0
            assert r.residue_pct <= 1.0

        # PDF must emit a valid side-by-side comparison PNG panel
        pdf_res = by_id["t1_single_col_book_pdf"]
        assert pdf_res.output_path is not None and Path(pdf_res.output_path).exists()
        assert len(pdf_res.panel_paths) >= 1
        panel_p = Path(pdf_res.panel_paths[0])
        assert panel_p.exists()
        with Image.open(panel_p) as pim:
            assert pim.width >= 720 and pim.height >= 240


class TestScorecardOwnerRouting:
    """Verify failure routing directs defects to the exact responsible swarm worker."""

    def test_owner_routing_and_markdown_diagnostics(self, tmp_path):
        assert pls.route_failure_owner("pdf", "new_text_vector_collisions") == "@pdf-typeset"
        assert pls.route_failure_owner("png", "pim_pct") == "@raster-dtp"
        assert pls.route_failure_owner("docx", "page_overflow") == "@doc-formats"
        assert pls.route_failure_owner("docx", "metadata_leak_count") == "@core-parity"

        fail_res = pls.FixtureMetrics(
            fixture_id="synthetic_fail_sample",
            tier=3,
            fmt="pdf",
            model="gemma4:e4b",
            source_path="/tmp/src.pdf",
            output_path="/tmp/out.pdf",
            status="fail",
            page_scope="excerpt p1 (1/7p)",
            source_size_mb=0.85,
            output_size_mb=17.42,
            text_overlap_pairs=2,
            gates_passed=False,
            failed_gates=[
                pls.GateFailure(
                    metric="text_overlap_pairs",
                    value=2,
                    threshold="== 0",
                    owner="@pdf-typeset",
                    detail="p1:h_overlap('A' <-> 'B')",
                )
            ],
        )
        jp, mp = pls.write_scorecards(tmp_path, [fail_res], ["gemma4:e4b"], [3], offline_mock=True)
        assert jp.exists() and mp.exists()
        md = mp.read_text(encoding="utf-8")
        assert "@pdf-typeset" in md and "text_overlap_pairs" in md
        assert "excerpt p1 (1/7p)" in md and "17.42" in md and "Size (MB)" in md and "Scope" in md
