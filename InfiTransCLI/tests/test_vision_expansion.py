"""Tests for JA->VI expansion fixes in vision.py, facts.py, layout_metric.py, and verify.py."""

from __future__ import annotations

import numpy as np
import pymupdf
import pytest

from infitrans.engine import facts, layout_metric, verify, vision


def _require_font() -> str:
    try:
        return vision.resolve_font()
    except vision.VisionUnavailableError as exc:
        pytest.skip(str(exc))


class TestTypesetExpansionFixes:
    def test_tight_single_line_bbox_does_not_false_shrink(self):
        """A 10pt span in a tight 10pt-tall bbox fits near full size via lineheight=1.0 + min_h."""
        font = _require_font()
        doc = pymupdf.open()
        page = doc.new_page(width=400, height=200)
        page.insert_text((30, 50), "構成案", fontsize=10)
        u = vision.Unit(id=0, text="構成案", bbox=[30.0, 40.0, 180.0, 50.0], size=10.0)
        u.translated = "Phương án cấu thành"

        clipped = vision.typeset_page(page, [u], font)
        assert clipped == 0
        assert vision.LAST_TYPESET_STATS["min_size"] >= 9.2
        assert "Phương án cấu thành" in " ".join(page.get_text().split())

    def test_unchanged_spans_are_not_redacted_and_block_neighbour_bleed(self):
        """Unchanged ASCII tokens ('VM', 'API') keep original glyphs and act as obstacles."""
        font = _require_font()
        doc = pymupdf.open()
        page = doc.new_page(width=400, height=200)
        page.insert_text((30, 60), "フロント", fontsize=10, fontname="helv")
        page.insert_text((115, 60), "VM", fontsize=10, fontname="cour")

        u_left = vision.Unit(
            id=0, text="フロント", bbox=[30.0, 50.0, 95.0, 62.0], size=10.0
        )
        u_left.translated = "Môi trường Frontend dùng chung"
        u_vm = vision.Unit(
            id=1, text="VM", bbox=[115.0, 50.0, 132.0, 62.0], size=10.0
        )
        u_vm.translated = "VM"  # unchanged!

        vision.typeset_page(page, [u_left, u_vm], font)
        assert vision.LAST_TYPESET_STATS["units_drawn"] == 1

        spans = [
            s
            for b in page.get_text("dict")["blocks"]
            for ln in b.get("lines", ())
            for s in ln.get("spans", ())
            if s["text"].strip()
        ]
        vm_spans = [s for s in spans if s["text"].strip() == "VM"]
        assert len(vm_spans) == 1
        # Original Courier font survived untouched because VM was never redacted
        assert "Cour" in vm_spans[0]["font"] or "cour" in vm_spans[0]["font"].lower()
        # Translated left neighbour stopped before VM's x0 (115.0)
        other_max_x1 = max(
            s["bbox"][2] for s in spans if s["text"].strip() != "VM"
        )
        assert other_max_x1 <= 115.5

    def test_stroked_rect_border_clamps_bleed_while_fill_only_is_ignored(self, tmp_path):
        """Text inside a stroked container box stops before its right border wall."""
        font = _require_font()
        doc = pymupdf.open()
        page = doc.new_page(width=400, height=200)
        # Fill-only background panel should be ignored as obstacle
        page.draw_rect(
            pymupdf.Rect(10, 10, 390, 190), color=None, fill=(0.95, 0.95, 0.95)
        )
        # Stroked container box (right wall at x=160)
        page.draw_rect(
            pymupdf.Rect(20, 30, 160, 120), color=(1.0, 0.0, 0.0), width=1.5
        )
        page.insert_text((95, 50), "見積範囲", fontsize=9)

        u = vision.Unit(
            id=0, text="見積範囲", bbox=[95.0, 41.0, 152.0, 51.0], size=9.0
        )
        u.translated = "Phạm vi báo giá lần này"

        vision.typeset_page(page, [u], font)
        out_pdf = str(tmp_path / "boxed.pdf")
        doc.save(out_pdf)

        spans = [
            s
            for b in page.get_text("dict")["blocks"]
            for ln in b.get("lines", ())
            for s in ln.get("spans", ())
            if s["text"].strip()
        ]
        assert spans, "translated text must be drawn"
        assert max(s["bbox"][2] for s in spans) <= 160.0
        chk = verify.check_text_vector_collision(out_pdf)
        assert chk.passed is True

    def test_quad_and_bezier_vector_obstacles_collected_safely(self):
        """Quad ('qu') and cubic Bézier ('c') strokes decompose into edge rects."""
        doc = pymupdf.open()
        page = doc.new_page(width=300, height=200)
        shape = page.new_shape()
        shape.draw_quad(
            pymupdf.Quad(
                pymupdf.Point(40, 40),
                pymupdf.Point(140, 40),
                pymupdf.Point(40, 100),
                pymupdf.Point(140, 100),
            )
        )
        shape.draw_bezier(
            pymupdf.Point(160, 40),
            pymupdf.Point(190, 20),
            pymupdf.Point(210, 80),
            pymupdf.Point(240, 60),
        )
        shape.finish(color=(0.2, 0.2, 0.2), width=1.0)
        shape.commit()

        obs = vision._collect_vector_obstacles(page)
        assert len(obs) >= 8  # 4 quad edges + >=4 bezier chords

    def test_vertical_short_uppercase_acronym_stacks_upright(self):
        """Short uppercase vertical acronyms ('API', 'SSO') stack upright with rotate=0."""
        font = _require_font()
        doc = pymupdf.open()
        page = doc.new_page(width=200, height=200)
        page.insert_text((60, 60), "縦書", fontsize=9)

        u = vision.Unit(
            id=0,
            text="縦書き",
            bbox=[60.0, 50.0, 66.0, 86.0],
            size=9.0,
            vertical=True,
        )
        u.translated = "SSO"

        clipped = vision.typeset_page(page, [u], font)
        assert clipped == 0
        lines = [
            ln
            for b in page.get_text("dict")["blocks"]
            for ln in b.get("lines", ())
        ]
        # Upright lines have horizontal direction (1, 0), not vertical (0, 1)
        assert lines
        for ln in lines:
            assert abs(ln["dir"][0] - 1.0) < 0.05
        extracted_letters = [
            s["text"].strip()
            for ln in lines
            for s in ln.get("spans", ())
            if s["text"].strip()
        ]
        assert "".join(extracted_letters) == "SSO"

    def test_sibling_bullets_harmonize_font_size(self):
        """Short Japanese bullets expand across empty slide width and match sibling size."""
        font = _require_font()
        doc = pymupdf.open()
        page = doc.new_page(width=720, height=405)
        u1 = vision.Unit(
            id=0,
            text="●APIアクセス数：利用者1人1日あたり30APIアクセス",
            bbox=[38.4, 119.0, 456.0, 138.5],
            size=18.0,
        )
        u1.translated = "● Số lượt truy cập API: 30 lượt truy cập API mỗi người dùng mỗi ngày"
        u2 = vision.Unit(
            id=1,
            text="●稼働：月20日",
            bbox=[38.4, 160.0, 168.3, 179.5],
            size=18.0,
        )
        u2.translated = "● Thời gian hoạt động: 20 ngày/tháng"

        vision.typeset_page(page, [u1, u2], font)
        spans = [
            s
            for b in page.get_text("dict")["blocks"]
            for ln in b.get("lines", ())
            for s in ln.get("spans", ())
            if s["text"].strip()
        ]
        sizes = {round(s["size"], 1) for s in spans}
        assert len(sizes) == 1, f"expected uniform bullet font size, got {sizes}"
        assert next(iter(sizes)) >= 14.0


class TestFactsAndVerifyFixes:
    def test_facts_block_groups_button_rows_without_duplication_or_pixel_pinning(self):
        m = {
            "size": (1440, 2755),
            "bg": np.array([242, 244, 247]),
            "bands": [{"y0": 0, "y1": 64, "colour": np.array([0, 127, 153])}],
            "column": (180, 1260),
            "cards": [(100, 600), (640, 1200)],
            "buttons": [
                {
                    "x0": 260,
                    "y0": 800,
                    "x1": 420,
                    "y1": 844,
                    "fill": np.array([0, 127, 153]),
                    "text": np.array([255, 255, 255]),
                },
                {
                    "x0": 440,
                    "y0": 804,
                    "x1": 610,
                    "y1": 844,
                    "fill": np.array([245, 114, 21]),
                    "text": np.array([255, 255, 255]),
                },
                {
                    "x0": 620,
                    "y0": 2400,
                    "x1": 820,
                    "y1": 2450,
                    "fill": np.array([0, 127, 153]),
                    "text": np.array([255, 255, 255]),
                },
            ],
        }
        txt = facts.facts_block(m)
        assert "Button #1" in txt
        assert "Button #2" in txt
        assert "Button #3" in txt
        assert txt.count("Button #1") == 1
        assert txt.count("Button #2") == 1
        assert txt.count("Button #3") == 1
        assert "flex-wrap:wrap" in txt
        assert "do NOT use position:absolute on buttons" in txt
        assert "from x=260px to x=420px" not in txt
        assert "min-width:260px" in txt

    def test_layout_metric_weights_rebalanced(self):
        assert layout_metric.WEIGHTS == {
            "bands": 0.30,
            "xext": 0.25,
            "cols": 0.30,
            "hue": 0.15,
        }
        assert abs(sum(layout_metric.WEIGHTS.values()) - 1.0) < 1e-9

    def test_check_text_vector_collision_flags_crossing_and_skips_non_pdf(
        self, tmp_path
    ):
        non_pdf = tmp_path / "img.png"
        non_pdf.write_bytes(b"")
        assert verify.check_text_vector_collision(str(non_pdf)).passed is True

        # Build a PDF where text explicitly crosses a vertical vector line
        bad_pdf = str(tmp_path / "collide.pdf")
        doc = pymupdf.open()
        page = doc.new_page(width=300, height=200)
        page.draw_line(
            pymupdf.Point(80, 20), pymupdf.Point(80, 120), color=(0, 0, 0), width=1.5
        )
        page.insert_text((40, 60), "This text crosses x=80 wall", fontsize=12)
        doc.save(bad_pdf)

        chk = verify.check_text_vector_collision(bad_pdf)
        assert chk.passed is False
        assert "1/1 spans" in chk.detail

    def test_narrow_diagram_box_never_splits_single_word_in_legibility_floor(self):
        """Reproduces HROne u[38]: 'コンテナ(Pod)' -> 'Container (Pod)' in a 24.5pt-wide boxed node."""
        font = _require_font()
        doc = pymupdf.open()
        page = doc.new_page(width=300, height=200)
        # Right border wall at x=77.5 gives ~24.5pt usable box width from x=50.5
        page.draw_rect(
            pymupdf.Rect(48.0, 40.0, 77.5, 110.0), color=(0.2, 0.2, 0.2), width=1.0
        )
        u = vision.Unit(
            id=0, text="コンテナ(Pod)", bbox=[50.5, 55.0, 74.5, 66.0], size=9.0
        )
        u.translated = "Container (Pod)"

        clipped = vision.typeset_page(page, [u], font)
        assert clipped == 0
        line_texts = [
            "".join(s["text"] for s in ln.get("spans", ())).strip()
            for b in page.get_text("dict")["blocks"]
            for ln in b.get("lines", ())
        ]
        line_texts = [t for t in line_texts if t]
        assert "Container" in line_texts, f"Container was split mid-word: {line_texts}"
        assert "Contain" not in line_texts

    def test_standalone_left_bullet_glyph_enables_column_width_and_uniform_size(self):
        """Reproduces HROne p1 sub-bullets where '○' is a separate span left of its text."""
        font = _require_font()
        doc = pymupdf.open()
        page = doc.new_page(width=720, height=405)
        b1 = vision.Unit(id=0, text="○", bbox=[76.8, 224.2, 90.8, 238.2], size=14.0)
        b1.translated = "○"
        t1 = vision.Unit(
            id=1,
            text="SSO基盤からHROneへSAMLで認証連携",
            bbox=[103.3, 224.2, 344.2, 238.2],
            size=14.0,
        )
        t1.translated = "Liên kết xác thực qua SAML từ nền tảng SSO sang HROne"
        b2 = vision.Unit(id=2, text="○", bbox=[76.8, 248.2, 90.8, 262.2], size=14.0)
        b2.translated = "○"
        t2 = vision.Unit(
            id=3,
            text="初期費用：800,000円",
            bbox=[103.3, 248.2, 230.0, 262.2],
            size=14.0,
        )
        t2.translated = "Chi phí ban đầu: 800,000 yên"

        page.insert_text((76.8, 236.0), "o", fontsize=14)
        page.insert_text((76.8, 260.0), "o", fontsize=14)
        clipped = vision.typeset_page(page, [b1, t1, b2, t2], font)
        assert clipped == 0
        tgt_spans = [
            s
            for b in page.get_text("dict")["blocks"]
            for ln in b.get("lines", ())
            for s in ln.get("spans", ())
            if s["text"].strip() not in ("", "o", "○")
        ]
        sizes = {round(s["size"], 1) for s in tgt_spans}
        assert sizes == {14.0}

    def test_wrap_fallback_borrows_upward_room_when_arrow_sits_below(self):
        """Reproduces HROne u[11]/u[34]: horizontal arrow just below label, open space above."""
        font = _require_font()
        doc = pymupdf.open()
        page = doc.new_page(width=300, height=200)
        # Right border at x=120, bottom arrow at y=90, open whitespace above up to y=40
        page.draw_line(
            pymupdf.Point(120, 35), pymupdf.Point(120, 120), color=(0, 0, 0), width=1.0
        )
        page.draw_line(
            pymupdf.Point(40, 90), pymupdf.Point(120, 90), color=(0, 0, 0), width=1.0
        )
        u = vision.Unit(
            id=0, text="認証情報取得", bbox=[55.0, 74.0, 114.0, 84.0], size=9.0
        )
        u.translated = "Lấy thông tin xác thực"

        clipped = vision.typeset_page(page, [u], font)
        assert clipped == 0
        rendered = " ".join(page.get_text().split())
        assert "…" not in rendered
        assert "Lấy thông tin xác thực" in rendered

    def test_right_anchored_corridor_label_borrows_left_room_without_ellipsis(self):
        """Reproduces HROne u[11]/u[34]: boxed above+below+right, open whitespace on the left."""
        font = _require_font()
        doc = pymupdf.open()
        page = doc.new_page(width=750, height=200)
        # Top dashed border at y=99, bottom inner box at y=115, right border at x=700
        page.draw_line(
            pymupdf.Point(416, 99), pymupdf.Point(700, 99), color=(0, 0, 0), width=1.0
        )
        page.draw_line(
            pymupdf.Point(583, 114.5), pymupdf.Point(650, 114.5), color=(0, 0, 0), width=1.0
        )
        page.draw_line(
            pymupdf.Point(700, 99), pymupdf.Point(700, 180), color=(0, 0, 0), width=1.0
        )
        u = vision.Unit(
            id=0, text="今回見積範囲", bbox=[637.8, 101.7, 691.8, 110.7], size=9.0
        )
        u.translated = "Phạm vi báo giá lần này"

        clipped = vision.typeset_page(page, [u], font)
        assert clipped == 0
        rendered = " ".join(page.get_text().split())
        assert "…" not in rendered
        assert "Phạm vi báo giá lần này" in rendered

    def test_check_text_vector_collision_baselines_preexisting_source_icon_overlaps(
        self, tmp_path
    ):
        src_pdf = str(tmp_path / "src_icon.pdf")
        clean_out = str(tmp_path / "clean_out.pdf")
        bad_out = str(tmp_path / "bad_out.pdf")

        # Source has short text over a 70pt icon stroke; translated output expands wider
        # over that exact same icon stroke without hitting the clean x=180 border wall.
        for path, icon_txt, extra_crossing in (
            (src_pdf, "DB", False),
            (clean_out, "MongoDB Data", False),
            (bad_out, "MongoDB Data", True),
        ):
            doc = pymupdf.open()
            page = doc.new_page(width=300, height=300)
            page.draw_line(
                pymupdf.Point(25, 48), pymupdf.Point(95, 48), color=(0, 0, 0), width=1.0
            )
            page.draw_line(
                pymupdf.Point(180, 20), pymupdf.Point(180, 280), color=(0, 0, 0), width=1.5
            )
            page.insert_text((30, 52), icon_txt, fontsize=10)
            for i in range(9):
                txt = (
                    "Overflows right across x=180 border wall"
                    if (extra_crossing and i == 0)
                    else f"Clean label {i}"
                )
                page.insert_text((100, 80 + i * 20), txt, fontsize=10)
            doc.save(path)

        assert verify.check_text_vector_collision(clean_out, src_path=src_pdf).passed is True
        assert verify.check_text_vector_collision(bad_out, src_path=src_pdf).passed is False

    def test_right_clamped_diagram_node_borrows_left_bleed_to_match_siblings(self):
        """A centered diagram label blocked on the right by an arrow borrows left bleed so all 3 pods match size."""
        font = _require_font()
        doc = pymupdf.open()
        page = doc.new_page(width=500, height=400)
        # Pod 3 container [294.8, 275.1, 357.3, 341.2] and right arrow starting at x=339.9
        page.draw_rect(pymupdf.Rect(294.8, 275.1, 357.3, 341.2), color=(0.3, 0.3, 0.3), width=0.75)
        page.draw_rect(pymupdf.Rect(339.9, 284.4, 377.0, 306.8), color=(0.3, 0.3, 0.3), fill=(0.85, 0.82, 0.91), width=0.75)

        u1 = vision.Unit(id=1, text="コンテナ(Pod)", bbox=[145.8, 291.1, 170.3, 326.0], size=10.0)
        u2 = vision.Unit(id=2, text="コンテナ(Pod)", bbox=[229.8, 291.1, 254.3, 326.0], size=10.0)
        u3 = vision.Unit(id=3, text="コンテナ(Pod)", bbox=[313.8, 291.1, 338.3, 326.0], size=10.0)
        for u in (u1, u2, u3):
            u.translated = "Container (Pod)"
            page.insert_text((u.bbox[0], u.bbox[1] + 10), "コンテナ", fontsize=10)

        clipped = vision.typeset_page(page, [u1, u2, u3], font)
        assert clipped == 0
        pod_sizes = [
            round(s["size"], 2)
            for b in page.get_text("dict")["blocks"]
            for ln in b.get("lines", [])
            for s in ln.get("spans", [])
            if "Container" in s["text"]
        ]
        assert len(pod_sizes) == 3
        assert max(pod_sizes) - min(pod_sizes) <= 0.1
        assert min(pod_sizes) >= 7.2

    def test_typeset_page_preserves_uri_links_across_redaction(self):
        """URI hyperlinks overlapping redacted text spans are re-anchored onto the translated URL."""
        font = _require_font()
        doc = pymupdf.open()
        page = doc.new_page(width=600, height=200)
        page.insert_text((100, 110), "KEYCLOAK（https://www.keycloak.org/）を利用予定", fontsize=12)
        page.insert_link(
            {
                "kind": pymupdf.LINK_URI,
                "from": pymupdf.Rect(185.0, 97.0, 343.0, 113.0),
                "uri": "https://www.keycloak.org/%EF%BC%89%E3%82%92%E5%88%A9%E7%94%A8%E4%BA%88%E5%AE%9A",
            }
        )
        page = doc.reload_page(page)
        u = vision.Unit(
            id=0,
            text="KEYCLOAK（https://www.keycloak.org/）を利用予定",
            bbox=[100.0, 97.0, 420.0, 114.0],
            size=12.0,
        )
        u.translated = "Dự kiến sử dụng KEYCLOAK (https://www.keycloak.org/)"

        vision.typeset_page(page, [u], font)
        with pymupdf.open("pdf", doc.tobytes()) as saved_doc:
            links = saved_doc[0].get_links()
        assert len(links) == 1
        assert links[0]["uri"] == "https://www.keycloak.org/"
        assert links[0]["from"].width > 80.0

    def test_white_cards_merges_internal_grey_dropzone_and_separates_split_bar(
        self, tmp_path
    ):
        """Partial-width notice+button row stays outside Card #1, and internal grey sub-panel does not split a card."""
        from PIL import Image

        arr = np.full((900, 1440, 3), [244, 250, 251], dtype=np.uint8)
        # Top teal header bar y=0..100
        arr[0:100, :] = [0, 127, 153]
        # Unboxed page heading ink on #f4fafb at y=150..176
        arr[150:176, 160:520] = [40, 50, 60]
        # Partial-width white notice bar (x=140..1080) + orange Button #1 (x=1120..1300) at y=244..292
        arr[244:292, 140:1080] = [255, 255, 255]
        arr[244:292, 1120:1300] = [245, 114, 21]
        arr[262:274, 1165:1255] = [255, 255, 255]
        # Single full-width white card y=320..760 with an internal #eaeaea dropzone at y=460..580
        arr[320:760, 140:1300] = [255, 255, 255]
        arr[460:580, 240:1200] = [234, 234, 234]

        img_path = str(tmp_path / "form_layout.png")
        Image.fromarray(arr).save(img_path)

        m = facts.measure(img_path)
        assert m["unboxed_top"] == (100, 244)
        assert len(m["split_bars"]) == 1
        assert m["split_bars"][0]["button_idx"] == 1
        assert m["cards"] == [(320, 760)]

        block = facts.facts_block(m)
        assert "NEVER place the page title inside Card #1" in block
        assert "NEVER merge this notice box or Button #1 into Card #1" in block
        assert "1 distinct full-width white (#ffffff) card blocks" in block

    def test_populated_borderless_split_notice_bar_facts_and_html_repair(self, tmp_path):
        """Populated borderless split notice bar measures orange ink + teal H1 and repairs misplaced VLM input/notice HTML."""
        from PIL import Image
        from infitrans.engine import regenerate

        arr = np.full((900, 1440, 3), [244, 250, 251], dtype=np.uint8)
        arr[0:100, :] = [0, 127, 153]
        # Teal H1 ink in unboxed_top (y=190..226)
        arr[190:226, 140:580] = [0, 127, 153]
        # Borderless white notice box (x=120..1090, y=244..292) with centered #f8812b text ink
        arr[244:292, 120:1090] = [255, 255, 255]
        arr[260:276, 440:770] = [248, 129, 43]
        # Orange Button #1 on right (x=1120..1320, y=244..292)
        arr[244:292, 1120:1320] = [248, 129, 43]
        arr[262:274, 1180:1260] = [255, 255, 255]
        # Card #1 (read-only plain text) and Card #2 (contains #cccccc-bordered input box)
        arr[320:540, 120:1320] = [255, 255, 255]
        arr[570:840, 120:1320] = [255, 255, 255]
        arr[620:622, 340:560] = [204, 204, 204]
        arr[656:658, 340:560] = [204, 204, 204]

        img_path = str(tmp_path / "split_notice_populated.png")
        Image.fromarray(arr).save(img_path)

        m = facts.measure(img_path)
        sb = m["split_bars"][0]
        assert sb["has_ink"] is True
        assert sb["has_border"] is False
        assert sb["ink_align"] == "center"
        assert facts.hexc(sb["ink_colour"]) == "#f8812b"
        assert facts.hexc(m["unboxed_heading_colour"]) == "#007f99"
        assert m["cards_without_textboxes"] == [1]

        block = facts.facts_block(m)
        assert "BORDERLESS static banner `<div>`" in block
        assert "#f8812b" in block
        assert "#007f99" in block
        assert "Card(s) #1 contain NO rectangular text `<input>`" in block

        # HTML repair safety net when VLM pulls notice above row and invents an empty <input>
        misplaced_html = (
            '<div><h1>Thủ tục</h1>'
            '<p style="color:#e53935">Vui lòng xử lý trước ngày 30/10/2023 (Thứ Hai).</p>'
            '<div style="display:flex;gap:24px">'
            '<input type="text" style="flex:1">'
            '<button style="background:#f8812b">Tạo mới</button>'
            "</div></div>"
        )
        repaired, _ = regenerate._postprocess_page_html(
            misplaced_html, [], target_lang="vi", facts_data=m
        )
        assert "<input" not in repaired
        assert repaired.count("Vui lòng xử lý trước ngày 30/10/2023 (Thứ Hai).") == 1
        assert "background:#ffffff" in repaired
        assert "color:#f8812b" in repaired

        # Genuine search input with visible placeholder must NOT be overwritten
        search_html = (
            '<div><p>Gợi ý</p><div style="display:flex">'
            '<input type="text" placeholder="Tìm kiếm...">'
            "<button>Tạo mới</button></div></div>"
        )
        untouched, _ = regenerate._postprocess_page_html(
            search_html, [], target_lang="vi", facts_data=m
        )
        assert 'placeholder="Tìm kiếm..."' in untouched

    def test_flatassets_detects_right_anchored_header_label_slot(self, tmp_path):
        """Top-bar username ink left of circular nav icons produces a right-anchored header-label slot."""
        from PIL import Image
        from infitrans.engine import flatassets

        arr = np.full((300, 1440, 3), [244, 250, 251], dtype=np.uint8)
        arr[0:100, :] = [0, 127, 153]
        # Draw crisp circular nav icon (white disc + saturated orange/cyan badge symbol) at x=930..968, y=24..62
        yy, xx = np.ogrid[0:300, 0:1440]
        disc = (xx - 949) ** 2 + (yy - 43) ** 2 <= 18**2
        inner_glyph = (xx - 949) ** 2 + (yy - 43) ** 2 <= 9**2
        arr[disc] = [255, 255, 255]
        arr[inner_glyph] = [245, 114, 21]
        # Draw 4 CJK-like white glyph blocks at x=808..883, y=43..59 (rejected as text run, captured as header_label)
        for gx in (808, 828, 850, 870):
            arr[43:59, gx : gx + 13] = [255, 255, 255]

        img_path = str(tmp_path / "header_icons.png")
        Image.fromarray(arr).save(img_path)

        assets = flatassets.detect_flat_assets(img_path)
        assert assets
        assert "header_label" in assets[0]
        assert assets[0]["header_label"]["right_px"] == 1440 - 883

        rules = flatassets.placement_rules(assets)
        assert 'data-slot="header-label"' in rules
        assert "text-align:right" in rules

    def test_regenerate_ensure_input_widths_and_strip_slicing(self):
        """Narrow text <input> styles expand to fit translated placeholders; tall images slice cleanly."""
        from infitrans.engine import regenerate

        raw_html = (
            '<div><input type="text" style="width:90px;max-width:100px" '
            'placeholder="Ví dụ: 12345678">'
            '<input type="checkbox" style="width:16px"></div>'
        )
        patched = regenerate._ensure_input_widths(raw_html)
        assert "width:170px" in patched
        assert "max-width:170px" in patched
        assert "min-width:170px" in patched
        # Checkbox keeps its 16px width untouched
        assert 'type="checkbox" style="width:16px"' in patched

        strips = regenerate._slice_raster_strips(2755, strip_h=720, overlap_px=64)
        assert len(strips) >= 4
        assert strips[0][0] == 0
        assert strips[-1][1] == 2755
        assert all((y1 - y0) <= 720 + 180 for y0, y1 in strips)

    def test_hyperlink_preserves_color_underline_and_multiline_wrapped_links(self):
        """Typeset PDF preserves teal hyperlink color, thin underline, and multi-line wrapped URL annotations."""
        font = _require_font()
        doc = pymupdf.open()
        page = doc.new_page(width=600, height=300)

        teal = (0.0, 0.59, 0.65)
        grey = (0.35, 0.35, 0.35)

        # 1) Single-line inline hyperlink with teal text + thin teal underline rect
        page.insert_text((40, 80), "KEYCLOAKを利用予定（", fontsize=12, color=grey)
        page.insert_text((170, 80), "https://www.keycloak.org/", fontsize=12, color=teal)
        page.insert_text((315, 80), "）", fontsize=12, color=grey)
        page.draw_rect(
            pymupdf.Rect(170, 81.2, 314, 82.2), color=None, fill=teal
        )
        page.insert_link(
            {
                "kind": pymupdf.LINK_URI,
                "from": pymupdf.Rect(170, 68, 314, 83),
                "uri": "https://www.keycloak.org/",
            }
        )

        # 2) Narrow bordered box forcing a long URL to wrap across 2 lines
        long_url = "https://idp.example.org/realms/enterprise/protocol/openid-connect/auth/callback"
        page.draw_rect(pymupdf.Rect(38, 145, 175, 215), color=grey, width=1.0)
        page.insert_text((42, 160), "URL:", fontsize=10, color=grey)
        page.insert_text((68, 160), long_url[:22], fontsize=10, color=teal)
        page.draw_rect(pymupdf.Rect(68, 161.2, 170, 162.2), color=None, fill=teal)
        page.insert_link(
            {
                "kind": pymupdf.LINK_URI,
                "from": pymupdf.Rect(68, 149, 170, 163),
                "uri": long_url,
            }
        )

        # Round-trip so PyMuPDF materializes /Annots links in page.get_links()
        doc = pymupdf.open("pdf", doc.tobytes())
        page = doc[0]

        u1 = vision.Unit(
            id=0,
            text="KEYCLOAKを利用予定（https://www.keycloak.org/）",
            bbox=[40.0, 68.0, 325.0, 83.0],
            size=12.0,
            color=0x595959,
        )
        u1.translated = "Dự kiến sử dụng KEYCLOAK (https://www.keycloak.org/)"

        u2 = vision.Unit(
            id=1,
            text=f"参照URL: {long_url}",
            bbox=[42.0, 149.0, 170.0, 208.0],
            size=10.0,
            color=0x595959,
        )
        u2.translated = f"URL tham chiếu: {long_url}"

        vision.typeset_page(page, [u1, u2], font)
        doc_out = pymupdf.open("pdf", doc.tobytes())
        page_out = doc_out[0]

        # Verify teal color on URL span and grey color on surrounding prefix
        spans = [
            s
            for b in page_out.get_text("dict")["blocks"]
            if b.get("type") == 0
            for ln in b.get("lines", ())
            for s in ln.get("spans", ())
            if s["text"].strip()
        ]
        kc_spans = [s for s in spans if "keycloak.org" in s["text"]]
        assert kc_spans, "Expected rendered keycloak URL span"
        kc_rgb = vision._srgb_int_to_rgb(kc_spans[0]["color"])
        assert kc_rgb[2] > kc_rgb[0] + 0.35, f"Expected teal/blue URL color, got {kc_rgb}"

        prefix_spans = [s for s in spans if "Dự kiến" in s["text"]]
        assert prefix_spans
        pref_rgb = vision._srgb_int_to_rgb(prefix_spans[0]["color"])
        assert abs(pref_rgb[0] - pref_rgb[2]) < 0.05

        # Verify thin underline drawing was restored under the URL
        underlines = [
            d
            for d in page_out.get_drawings()
            if d.get("rect") is not None and pymupdf.Rect(d["rect"]).height <= 3.0
        ]
        assert len(underlines) >= 2

        # Verify single-line link + multi-line wrapped link (>=2 link annotations for wrapped URL)
        links = page_out.get_links()
        kc_links = [lnk for lnk in links if lnk.get("uri") == "https://www.keycloak.org/"]
        long_links = [lnk for lnk in links if lnk.get("uri") == long_url]
        assert len(kc_links) == 1
        assert len(long_links) >= 2

    def test_obstacle_within_pad_shifts_box_left_and_preserves_sibling_font_size(self):
        """When an arrow sits 1.2pt from anchor_r.x1 inside a wider node box, text shifts left with full _VECTOR_PAD clearance and keeps sibling font size."""
        font = _require_font()
        doc = pymupdf.open()
        page = doc.new_page(width=500, height=400)

        # Sibling node 1 (unobstructed on right inside [126.8..189.3])
        page.draw_rect(
            pymupdf.Rect(126.8, 275.1, 189.3, 341.2), color=(0.35, 0.35, 0.35), width=0.75
        )
        # Sibling node 2 ([294.8..357.3]) with an arrow tip starting at x=339.9 (stroke hw=0.375 -> 339.525)
        page.draw_rect(
            pymupdf.Rect(294.8, 275.1, 357.3, 341.2), color=(0.35, 0.35, 0.35), width=0.75
        )
        page.draw_rect(
            pymupdf.Rect(339.9, 284.4, 377.0, 306.8), color=(0.35, 0.35, 0.35), width=0.75
        )

        u_free = vision.Unit(
            id=0,
            text="コンテナ(Pod)",
            bbox=[145.8, 291.1, 170.3, 326.0],
            size=10.0,
        )
        u_free.translated = "Container (Pod)"

        u_arrow = vision.Unit(
            id=1,
            text="コンテナ(Pod)",
            bbox=[313.8, 291.1, 338.3, 326.0],
            size=10.0,
        )
        u_arrow.translated = "Container (Pod)"

        vision.typeset_page(page, [u_free, u_arrow], font)

        spans = [
            s
            for b in page.get_text("dict")["blocks"]
            if b.get("type") == 0
            for ln in b.get("lines", ())
            for s in ln.get("spans", ())
            if s["text"].strip() == "Container"
        ]
        assert len(spans) == 2
        sp_free, sp_arrow = sorted(spans, key=lambda s: s["bbox"][0])
        assert abs(sp_free["size"] - sp_arrow["size"]) < 0.1
        # Must leave >= 2.2pt clearance before arrow left stroke at 339.525
        assert sp_arrow["bbox"][2] <= 337.3

    def test_monochrome_flow_upload_icon_shaded_panel_and_left_card_button(
        self, tmp_path
    ):
        """Monochrome upload arrow+tray inside shaded dropzone is harvested as flow RGBA asset and card button stays left-aligned."""
        from PIL import Image
        from infitrans.engine import flatassets, regenerate

        arr = np.full((760, 1440, 3), [244, 250, 251], dtype=np.uint8)
        arr[0:80, :] = [0, 127, 153]
        arr[700:760, :] = [0, 127, 153]
        # White card x=120..1320, y=130..640
        arr[130:640, 120:1320] = [255, 255, 255]
        # Shaded dropzone x=270..1244, y=260..420 with solid #999999 border and #eeeeee fill
        arr[260:420, 270:1244] = [153, 153, 153]
        arr[261:419, 271:1243] = [238, 238, 238]
        # Filled monochrome upload arrow + tray bar at x=580..628, y=290..346
        arr[290:332, 588:620] = [138, 138, 138]
        arr[298:316, 580:628] = [138, 138, 138]
        arr[338:346, 580:628] = [138, 138, 138]
        # Left-aligned blue button below dropzone inside Card #1 (x=270..560, y=445..483)
        arr[445:483, 270:560] = [25, 118, 210]
        arr[458:470, 310:520] = [255, 255, 255]

        img_path = str(tmp_path / "upload_card.png")
        Image.fromarray(arr).save(img_path)

        assets = flatassets.detect_flat_assets(img_path)
        flow_assets = [a for a in assets if a.get("flow")]
        assert len(flow_assets) == 1
        fa = flow_assets[0]
        assert 575 <= fa["bbox_px"][0] <= 582
        assert 286 <= fa["bbox_px"][1] <= 292

        prules = flatassets.placement_rules(assets)
        assert "FLOW ICON ASSETS" in prules
        assert "display:block" in prules

        m = facts.measure(img_path)
        assert len(m["shaded_panels"]) == 1
        assert m["shaded_panels"][0]["border_solid"] is True
        assert m["cards_have_dividers"] is False
        assert m["card_padding"] is not None and m["card_padding"][0] >= 140

        fblock = facts.facts_block(m)
        assert "inside Card #1, left-aligned" in fblock
        assert "align-self:flex-start; margin-left:0; margin-right:auto;" in fblock
        assert "NEVER `dashed`!" in fblock

        raw_html = (
            '<!doctype html><html><body><div class="card">'
            '<div style="border:1px dashed #ccc;background:#fafafa">'
            "<div>▲</div>"
            f'<img data-asset="{fa["id"]}">'
            "<p>Kéo thả tệp vào đây để tải lên</p></div>"
            "<button>Chọn tệp để tải lên</button></div></body></html>"
        )
        processed, placed = regenerate._postprocess_page_html(
            raw_html, assets, target_lang="vi", facts_data=m
        )
        assert placed == len(assets)
        assert "▲" not in processed
        assert "dashed" not in processed
        assert "position:absolute" not in processed
        assert "padding-right:32" in processed


class TestTechnicalBookDtpFeatures:
    """Tests for code-block preservation, callout badges, TOC dot leaders, and serif faces."""

    def test_code_lines_skipped_while_inline_code_merges_with_prose(self):
        doc = pymupdf.open()
        page = doc.new_page(width=540, height=400)
        # Standalone code line in Courier with F# syntax
        page.insert_text(
            (60, 80),
            "type PlaceOrder = UnvalidatedOrder -> Result<OrderPlaced, PlaceOrderError>",
            fontsize=9.5,
            fontname="cour",
        )
        # Prose line containing an inline Courier identifier
        page.insert_text((60, 130), "The workflow", fontsize=10.5, fontname="tiro")
        page.insert_text((125, 130), "PlaceOrder", fontsize=10.0, fontname="cour")
        page.insert_text((185, 130), "validates input.", fontsize=10.5, fontname="tiro")

        units = vision.ground_pdf_page(page)
        code_units = [u for u in units if u.dtp_role == "code_line"]
        prose_units = [u for u in units if not u.skipped]

        assert len(code_units) == 1
        assert code_units[0].skipped is True
        assert "type PlaceOrder" in code_units[0].text

        assert len(prose_units) == 1
        assert "PlaceOrder" in prose_units[0].text
        assert prose_units[0].dtp_serif is True

    def test_callout_badge_stays_separate_at_tight_gap(self):
        spans = [
            {
                "text": "❶",
                "bbox": [38.62, 412.0, 49.12, 424.0],
                "size": 10.5,
                "color": 0x880000,
                "font": "mplus1mn-regular",
                "flags": 4,
            },
            {
                "text": "Here we create a new function using partial application.",
                "bbox": [51.75, 412.0, 340.0, 424.0],
                "size": 10.5,
                "color": 0x000000,
                "font": "NotoSerif",
                "flags": 4,
            },
        ]
        merged = vision._cluster_horizontal(spans)
        assert len(merged) == 2
        assert merged[0]["text"].strip() == "❶"
        assert "Here we create" in merged[1]["text"]

    def test_toc_dot_leaders_allow_single_line_title_expansion_and_keep_page_num(self):
        font = _require_font()
        doc = pymupdf.open()
        page = doc.new_page(width=612, height=200)
        page.insert_text((72, 80), "3.1.3. User Types", fontsize=10.5, fontname="tiro")
        page.insert_text(
            (160, 80),
            ". . . . . . . . . . . . . . . . . . . . . . . . . . . . . .",
            fontsize=10.5,
            fontname="tiro",
        )
        page.insert_text((545, 80), "57", fontsize=10.5, fontname="tiro")

        units = vision.ground_pdf_page(page)
        title_u = [u for u in units if not u.skipped]
        dots_u = [u for u in units if u.dtp_role == "toc_dots"]
        pnum_u = [u for u in units if u.dtp_role == "toc_page_num"]

        assert len(title_u) == 1
        assert len(dots_u) == 1
        assert len(pnum_u) == 1

        title_u[0].translated = "3.1.3. Các kiểu dữ liệu do người dùng tự định nghĩa"
        clipped = vision.typeset_page(page, units, font)
        assert clipped == 0
        out_text = " ".join(page.get_text().split())
        assert "3.1.3. Các kiểu dữ liệu do người dùng tự định nghĩa" in out_text
        assert "57" in out_text

    def test_serif_font_selection_for_vietnamese_diacritics(self):
        font = _require_font()
        chosen = vision._select_font_file_for_text(
            font,
            bold=False,
            text="Mô hình hóa miền nghiệp vụ bằng lập trình hàm",
            serif=True,
        )
        assert chosen

    def test_multiline_display_diagram_labels_merge_without_interleaving(self):
        spans = [
            {
                "bbox": [155.8, 408.3, 231.4, 421.1],
                "size": 12.8,
                "color": 0x000000,
                "font": "kitType",
                "flags": 0,
                "text": "Order-taking team",
            },
            {
                "bbox": [131.8, 425.9, 184.3, 439.5],
                "size": 13.6,
                "color": 0x000000,
                "font": "kitType",
                "flags": 0,
                "text": "order form ",
            },
            {
                "bbox": [131.8, 436.7, 164.6, 450.3],
                "size": 13.6,
                "color": 0x000000,
                "font": "kitType",
                "flags": 0,
                "text": "received",
            },
            {
                "bbox": [193.0, 150.5, 273.0, 170.8],
                "size": 20.3,
                "color": 0x000000,
                "font": "kitType",
                "flags": 0,
                "text": "Order-taking",
            },
            {
                "bbox": [210.7, 164.7, 255.3, 185.0],
                "size": 20.3,
                "color": 0x000000,
                "font": "kitType",
                "flags": 0,
                "text": "context",
            },
        ]
        boxes = [(130.0, 424.0, 182.0, 452.0)]
        out = vision._cluster_vertical(spans, boxes=boxes)
        texts = {u["text"].strip(): u for u in out}
        assert "Order-taking team" in texts
        assert "order form received" in texts
        assert "Order-taking context" in texts
        assert texts["Order-taking context"].get("text_align") == 1






