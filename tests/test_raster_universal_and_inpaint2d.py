"""Unit tests for 2D harmonic inpainting, universal raster DTP, classify, and regenerate fixes."""

from __future__ import annotations

import io
import os
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFont

from infitrans.engine import classify, regenerate
from infitrans.engine.layout_preservation.inpaint_2d import inpaint_harmonic_2d
from infitrans.engine.layout_preservation.inpainting import inpaint_pixel_preserving
from infitrans.engine.raster_universal import (
    ground_universal_raster,
    is_text_bearing_diagram,
    render_universal_raster,
    translate_raster_bytes,
)
from infitrans.engine.translator import Translator

_FONT_CANDIDATES = {
    "sans": "/System/Library/Fonts/Supplemental/Arial.ttf",
    "sans_bold": "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "serif": "/System/Library/Fonts/Supplemental/Times New Roman.ttf",
    "serif_bold": "/System/Library/Fonts/Supplemental/Times New Roman Bold.ttf",
}


def _load_font(style: str, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    path = _FONT_CANDIDATES.get(style, "")
    if path and os.path.isfile(path):
        return ImageFont.truetype(path, size)
    for fallback in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ):
        if os.path.isfile(fallback):
            return ImageFont.truetype(fallback, size)
    return ImageFont.load_default()


def _inpaint_1d_baseline(img: np.ndarray, mask: np.ndarray) -> np.ndarray:
    """Reference 1D horizontal linear interpolation for RMS comparison."""
    out = img.copy()
    h, w = mask.shape
    ys, xs = np.nonzero(mask)
    for y in np.unique(ys):
        row_xs = xs[ys == y]
        for x in row_xs:
            xl = x - 1
            while xl >= 0 and mask[y, xl]:
                xl -= 1
            xr = x + 1
            while xr < w and mask[y, xr]:
                xr += 1
            if xl >= 0 and xr < w:
                t = (x - xl) / float(xr - xl)
                out[y, x] = np.clip(
                    np.rint((1.0 - t) * img[y, xl].astype(float) + t * img[y, xr].astype(float)),
                    0,
                    255,
                ).astype(img.dtype)
            elif xl >= 0:
                out[y, x] = img[y, xl]
            elif xr < w:
                out[y, x] = img[y, xr]
    return out


class TestInpaintHarmonic2D:
    def test_linear_and_diagonal_gradients_exact_and_pim_100(self):
        h, w = 80, 140
        yy, xx = np.mgrid[:h, :w]

        # Horizontal linear gradient
        r_lin = np.linspace(40, 220, w, dtype=np.float64)[None, :]
        grad_lin = np.stack(
            [
                np.broadcast_to(r_lin, (h, w)),
                np.broadcast_to(np.linspace(180, 60, w)[None, :], (h, w)),
                np.broadcast_to(np.linspace(90, 210, w)[None, :], (h, w)),
            ],
            axis=-1,
        ).astype(np.uint8)
        m = np.zeros((h, w), dtype=bool)
        m[25:55, 45:95] = True

        out_lin = inpaint_pixel_preserving(grad_lin, m)
        assert np.array_equal(out_lin[~m], grad_lin[~m])
        err_lin = np.abs(out_lin[m].astype(float) - grad_lin[m].astype(float))
        assert float(err_lin.max()) <= 1.0

        # Diagonal gradient with distinct RGB slopes
        diag = np.stack(
            [
                np.clip(30 + 0.9 * xx + 1.1 * yy, 0, 255),
                np.clip(220 - 0.7 * xx - 0.8 * yy, 0, 255),
                np.clip(60 + 0.5 * xx + 0.6 * yy, 0, 255),
            ],
            axis=-1,
        ).astype(np.uint8)
        out_diag = inpaint_harmonic_2d(diag, m)
        assert np.array_equal(out_diag[~m], diag[~m])
        err_diag = np.abs(out_diag[m].astype(float) - diag[m].astype(float))
        assert float(err_diag.max()) <= 1.0

    def test_radial_vignette_beats_1d_horizontal_lerp(self):
        h, w = 120, 160
        yy, xx = np.mgrid[:h, :w]
        dist = np.sqrt(((xx - 80.0) / 70.0) ** 2 + ((yy - 60.0) / 55.0) ** 2)
        lum = np.clip(240.0 - 150.0 * (dist**1.8), 20.0, 245.0)
        bg = np.stack([lum, lum * 0.92, lum * 0.82], axis=-1).astype(np.uint8)

        # Tall rectangular hole near top of radial highlight where vertical curvature matters.
        m = np.zeros((h, w), dtype=bool)
        m[22:48, 52:108] = True

        out_2d = inpaint_harmonic_2d(bg, m, enable_grain=False)
        out_1d = _inpaint_1d_baseline(bg, m)
        assert np.array_equal(out_2d[~m], bg[~m])

        rms_2d = float(np.sqrt(np.mean((out_2d[m].astype(float) - bg[m].astype(float)) ** 2)))
        rms_1d = float(np.sqrt(np.mean((out_1d[m].astype(float) - bg[m].astype(float)) ** 2)))
        assert rms_2d < rms_1d

    def test_textured_book_scan_adds_deterministic_micro_grain(self):
        rng = np.random.default_rng(123)
        h, w = 100, 180
        base = np.full((h, w, 3), [236, 226, 204], dtype=np.float64)
        grain = rng.normal(0.0, 7.0, size=(h, w, 1))
        paper = np.clip(np.rint(base + grain), 0, 255).astype(np.uint8)
        corrupted = paper.copy()
        m = np.zeros((h, w), dtype=bool)
        m[35:65, 50:130] = True
        corrupted[m] = [25, 22, 18]

        out1 = inpaint_harmonic_2d(corrupted, m)
        out2 = inpaint_harmonic_2d(corrupted, m)
        assert np.array_equal(out1, out2), "Micro-grain must be deterministic"
        assert np.array_equal(out1[~m], corrupted[~m])
        inner_std = float(out1[m].astype(float).mean(axis=-1).std())
        assert inner_std >= 2.5, f"Expected synthesized paper grain, got std={inner_std}"
        mean_diff = np.abs(out1[m].astype(float).mean(axis=0) - np.array([236, 226, 204])).max()
        assert mean_diff < 6.0

    def test_flat_dark_ui_exact_fill_no_grain(self):
        bg = np.full((80, 160, 3), [24, 28, 36], dtype=np.uint8)
        img = bg.copy()
        img[30:48, 40:120] = [240, 244, 250]
        m = np.zeros((80, 160), dtype=bool)
        m[30:48, 40:120] = True

        out = inpaint_pixel_preserving(img, m)
        assert np.array_equal(out[~m], img[~m])
        assert np.array_equal(out, bg)

    def test_4k_multi_blob_inpaint_fast(self):
        h, w = 2160, 3840
        img = np.full((h, w, 3), [245, 248, 252], dtype=np.uint8)
        m = np.zeros((h, w), dtype=bool)
        for i in range(12):
            y = 120 + i * 160
            m[y : y + 28, 200:760] = True
            img[y : y + 28, 200:760] = [30, 30, 30]

        t0 = time.perf_counter()
        out = inpaint_harmonic_2d(img, m)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert np.array_equal(out[~m], img[~m])
        assert elapsed_ms < 800.0, f"4K inpaint took {elapsed_ms:.1f}ms"

    def test_flat_fill_rounds_median_instead_of_truncating(self):
        # Border with exact half 101 and half 102 yields float median 101.5:
        # np.rint(101.5) == 102 (banker's round-to-even), whereas truncation yields 101.
        img = np.full((24, 48, 3), 101, dtype=np.uint8)
        img[:, 24:] = 102
        m = np.zeros((24, 48), dtype=bool)
        m[10:14, 22:26] = True
        out = inpaint_harmonic_2d(img, m)
        assert np.array_equal(out[~m], img[~m])
        assert int(out[12, 24, 0]) == 102
        assert out.dtype == np.uint8


class TestIsTextBearingDiagram:
    def test_accepts_synthetic_text_bearing_chart(self):
        im = Image.new("RGB", (640, 400), (255, 255, 255))
        draw = ImageDraw.Draw(im)
        f_title = _load_font("sans_bold", 24)
        f_lbl = _load_font("sans", 16)
        draw.text((40, 24), "Quarterly Revenue Growth", fill=(20, 32, 48), font=f_title)
        draw.line([(80, 320), (580, 320)], fill=(60, 60, 60), width=2)
        draw.line([(80, 90), (80, 320)], fill=(60, 60, 60), width=2)
        for idx, (lbl, bh) in enumerate([("Q1", 120), ("Q2", 165), ("Q3", 145), ("Q4", 200)]):
            x0 = 130 + idx * 110
            draw.rectangle([x0, 320 - bh, x0 + 60, 320], fill=(0, 127, 153))
            draw.text((x0 + 18, 332), lbl, fill=(30, 30, 30), font=f_lbl)
        assert is_text_bearing_diagram(im) is True

    def test_rejects_smooth_photo_noise_gradient_and_tiny_logo(self):
        # 1. Pure smooth gradient (no text)
        w, h = 400, 300
        yy, xx = np.mgrid[:h, :w]
        grad = np.stack(
            [
                np.clip(80 + 120 * xx / w, 0, 255),
                np.clip(110 + 90 * yy / h, 0, 255),
                np.clip(220 - 110 * yy / h, 0, 255),
            ],
            axis=-1,
        ).astype(np.uint8)
        assert is_text_bearing_diagram(grad) is False

        # 2. Synthetic natural-looking smooth photo with soft hills and sun
        photo = np.zeros((320, 480, 3), dtype=np.uint8)
        photo[:, :, 0] = np.clip(120 + 60 * np.sin(np.linspace(0, 3.14, 320))[:, None], 0, 255)
        photo[:, :, 1] = np.clip(165 + 40 * np.cos(np.linspace(0, 2.0, 480))[None, :], 0, 255)
        photo[:, :, 2] = np.clip(230 - 90 * np.linspace(0, 1.0, 320)[:, None], 0, 255)
        rng = np.random.default_rng(7)
        photo = np.clip(photo.astype(float) + rng.normal(0, 6.0, photo.shape), 0, 255).astype(np.uint8)
        assert is_text_bearing_diagram(photo) is False

        # 3. Pure random noise patch
        noise = rng.integers(0, 256, (280, 360, 3), dtype=np.uint8)
        assert is_text_bearing_diagram(noise) is False

        # 4. Tiny logo / icon
        logo = Image.new("RGB", (64, 64), (255, 255, 255))
        draw = ImageDraw.Draw(logo)
        draw.ellipse([8, 8, 56, 56], fill=(248, 129, 43))
        draw.text((22, 22), "A", fill=(255, 255, 255), font=_load_font("sans_bold", 20))
        assert is_text_bearing_diagram(logo) is False


class TestGroundAndRenderUniversalRaster:
    def test_dark_mode_and_gradient_grounding_and_render_pim_100(self):
        w, h = 640, 360
        yy, xx = np.mgrid[:h, :w]
        bg = np.stack(
            [
                np.clip(18 + 30 * xx / w, 0, 255),
                np.clip(24 + 45 * yy / h, 0, 255),
                np.clip(48 + 70 * (xx + yy) / (w + h), 0, 255),
            ],
            axis=-1,
        ).astype(np.uint8)
        im = Image.fromarray(bg, mode="RGB")
        draw = ImageDraw.Draw(im)
        f_h = _load_font("sans_bold", 28)
        f_b = _load_font("sans", 18)
        draw.text((190, 60), "Dark Mode Banner", fill=(248, 250, 252), font=f_h)
        draw.text((80, 160), "Fast local translation preserves art", fill=(226, 232, 240), font=f_b)
        draw.text((80, 200), "with zero background banding errors.", fill=(226, 232, 240), font=f_b)

        blocks = ground_universal_raster(im)
        assert len(blocks) >= 2
        assert all(b.polarity == "light_on_dark" for b in blocks)
        # Paragraph clustering should group the two body lines together.
        assert any(len(b.line_bboxes) >= 2 for b in blocks)

        translations = {
            blocks[0].id: "Biểu ngữ chế độ tối",
            **{b.id: "Dịch thuật nhanh bảo toàn nền chuyển sắc." for b in blocks[1:]},
        }
        out_im, meta = render_universal_raster(im, blocks, translations, lang="vi")
        assert out_im.size == im.size
        assert meta["fixed_canvas"] is True
        assert meta["pim_outside_erase_mask"] == 100.0
        assert meta["pim_outside_text_mask"] == 100.0
        assert isinstance(meta["erase_mask"], np.ndarray)
        assert meta["erase_mask"].dtype == bool
        assert meta["erase_mask"].shape == (h, w)
        assert isinstance(meta["text_mask"], np.ndarray)
        assert meta["text_mask"].dtype == bool
        assert meta["text_mask"].shape == (h, w)
        assert np.all(meta["text_mask"][meta["erase_mask"]])
        out_arr = np.asarray(out_im.convert("RGB"))
        orig_arr = np.asarray(im.convert("RGB"))
        assert np.array_equal(out_arr[~meta["text_mask"]], orig_arr[~meta["text_mask"]])
        assert isinstance(meta["clipped"], int)
        assert meta["blocks_rendered"] == len(blocks)

    def test_text_mask_emblem_obstacle_rule_anchor_and_comma_capture(self):
        # 1. Dark banner with adjacent circular emblem: long headline must stop before emblem.
        im = Image.new("RGB", (1020, 260), (14, 34, 52))
        dr = ImageDraw.Draw(im)
        f_hl = _load_font("sans_bold", 34)
        dr.text((40, 62), "CLOUD INFRASTRUCTURE 2025", fill=(248, 250, 252), font=f_hl)
        dr.ellipse([740, 36, 868, 164], fill=(14, 116, 178), outline=(125, 211, 252), width=3)
        raw_arr = np.asarray(im)
        blks = ground_universal_raster(im)
        assert len(blks) == 1
        out_im, meta = render_universal_raster(
            im,
            blks,
            {blks[0].id: "HẠ TẦNG ĐIỆN TOÁN ĐÁM MÂY TOÀN CẦU 2025"},
            lang="vi",
        )
        out_arr = np.asarray(out_im.convert("RGB"))
        assert np.array_equal(out_arr[36:164, 740:868], raw_arr[36:164, 740:868])
        assert meta["text_mask"].shape == (260, 1020)
        assert meta["text_mask"].dtype == bool
        assert np.all(meta["text_mask"][meta["erase_mask"]])
        assert np.array_equal(out_arr[~meta["text_mask"]], raw_arr[~meta["text_mask"]])

        # 2. Outlined display headline above a horizontal rule: stays strictly above the rule.
        poster = Image.new("RGB", (1100, 300), (46, 27, 51))
        pd = ImageDraw.Draw(poster)
        f_big = _load_font("sans_bold", 54)
        pd.text(
            (50, 56),
            "FUTURE SYSTEMS 2025",
            font=f_big,
            fill=(255, 250, 240),
            stroke_width=2,
            stroke_fill=(15, 10, 20),
        )
        pd.rectangle([50, 148, 1050, 151], fill=(217, 169, 64))
        p_arr = np.asarray(poster)
        p_blks = ground_universal_raster(poster)
        assert len(p_blks) == 1
        p_out, p_meta = render_universal_raster(
            poster,
            p_blks,
            {p_blks[0].id: "KIẾN TRÚC TƯƠNG LAI 2025"},
            lang="vi",
        )
        p_out_arr = np.asarray(p_out.convert("RGB"))
        assert np.array_equal(p_out_arr[146:154, 50:1050], p_arr[146:154, 50:1050])
        assert np.array_equal(p_out_arr[~p_meta["text_mask"]], p_arr[~p_meta["text_mask"]])

        # 3. Italic/serif pull-quote trailing commas (7x5 CCs) must be captured in erase_mask & text_mask.
        italic_path = "/System/Library/Fonts/Supplemental/Times New Roman Italic.ttf"
        f_it = ImageFont.truetype(italic_path, 22) if os.path.isfile(italic_path) else _load_font("serif", 22)
        pq = Image.new("RGB", (520, 180), (46, 27, 50))
        qd = ImageDraw.Draw(pq)
        lines_q = [
            "Modern layout engines,",
            "preserve print textures,",
            "with crisp typography.",
        ]
        for idx, txt in enumerate(lines_q):
            qd.text((36, 24 + idx * 36), txt, fill=(226, 232, 240), font=f_it)
        q_arr = np.asarray(pq)
        q_blks = ground_universal_raster(pq)
        assert len(q_blks) == 1
        _, q_meta = render_universal_raster(pq, q_blks, ["Các công cụ dàn trang hiện đại bảo toàn nền giấy."], lang="vi")
        bg_q = np.array([46, 27, 50], dtype=np.float32)
        fg_px = np.linalg.norm(q_arr.astype(np.float32) - bg_q[None, None, :], axis=2) > 45.0
        unmasked_fg = int((fg_px & (~q_meta["erase_mask"])).sum())
        assert unmasked_fg == 0, f"Trailing punctuation leaked outside erase_mask: {unmasked_fg} px"
        assert np.all(q_meta["text_mask"][q_meta["erase_mask"]])

    def test_rare_symbol_glyph_fallback_renders_non_tofu(self):
        from infitrans.engine.raster_universal import _split_font_runs

        im = Image.new("RGB", (680, 140), (255, 255, 255))
        dr = ImageDraw.Draw(im)
        f_body = _load_font("sans", 22)
        dr.text((30, 52), "Note: residence certificate required.", fill=(24, 24, 24), font=f_body)
        blks = ground_universal_raster(im)
        assert len(blks) == 1

        txt = "※ Trường hợp là Giấy xác nhận cư trú ◆ ①"
        runs = _split_font_runs(txt, f_body, is_bold=False)
        assert len(runs) >= 2 or "".join(r for r, _ in runs) != txt
        # Compare rendered leading symbol patch against primary font's tofu glyph box.
        out_im, meta = render_universal_raster(im, blks, {blks[0].id: txt}, lang="vi")
        out_arr = np.asarray(out_im.convert("RGB"))
        assert meta["pim_outside_text_mask"] == 100.0
        assert meta["clipped"] == 0

        tofu_im = Image.new("RGB", (48, 48), (255, 255, 255))
        ImageDraw.Draw(tofu_im).text((8, 8), "\u203b", fill=(24, 24, 24), font=f_body)
        tofu_crop = np.asarray(tofu_im.convert("L")) < 180
        ty, tx = np.where(tofu_crop)
        tofu_mask = tofu_crop[ty.min() : ty.max() + 1, tx.min() : tx.max() + 1]

        # Extract rendered first symbol cluster on the left side of the output text line.
        tb = meta["per_block"][0]["target_bbox"]
        band = np.asarray(out_im.convert("L"))[max(0, tb[1] - 10) : min(140, tb[3] + 10), tb[0] : tb[0] + 36] < 180
        by, bx = np.where(band)
        assert by.size > 0
        # Isolate the very first non-empty column run (the leading '※' glyph).
        cols = np.flatnonzero(band.any(axis=0))
        end_c = int(cols[0])
        for c in cols[1:]:
            if int(c) - end_c <= 2:
                end_c = int(c)
            else:
                break
        sym_patch = band[:, int(cols[0]) : end_c + 1]
        sy = np.flatnonzero(sym_patch.any(axis=1))
        sym_mask = sym_patch[int(sy[0]) : int(sy[-1]) + 1]

        # Compare normalized resized silhouettes: tofu '□' differs starkly from '※'/'*'.
        tofu_r = np.asarray(Image.fromarray(tofu_mask.astype(np.uint8) * 255).resize((16, 16)), dtype=float) / 255.0
        sym_r = np.asarray(Image.fromarray(sym_mask.astype(np.uint8) * 255).resize((16, 16)), dtype=float) / 255.0
        diff_mean = float(np.abs(tofu_r - sym_r).mean())
        assert diff_mean > 0.15, f"Rendered U+203B still resembles tofu box (diff={diff_mean:.3f})"
        assert np.array_equal(out_arr[~meta["text_mask"]], np.asarray(im)[~meta["text_mask"]])

    def test_h6_regressions_serif_bold_emblem_paragraphs_and_cta_clamp(self):
        # 1. Serif editorial page with decorative circular emblem, bold heading without descenders,
        #    two-paragraph column gap break, and 200-DPI punctuation dots.
        im = Image.new("RGB", (900, 700), (242, 234, 214))
        draw = ImageDraw.Draw(im)
        # Centered decorative circular emblem with inner diamond (must be rejected).
        draw.ellipse([412, 28, 488, 104], outline=(40, 32, 24), width=3)
        draw.polygon([(450, 40), (470, 66), (450, 92), (430, 66)], fill=(110, 56, 32))

        f_hdr = _load_font("serif_bold", 26)
        f_body = _load_font("serif", 22)
        draw.text((80, 140), "I. Historical Foundations", fill=(28, 22, 18), font=f_hdr)
        # Paragraph 1 (tight line spacing 28px)
        draw.text((80, 195), "Early printing houses kept steady,", fill=(32, 26, 22), font=f_body)
        draw.text((80, 223), "balanced spacing across every page.", fill=(32, 26, 22), font=f_body)
        draw.text((80, 251), "Every dot and comma stayed crisp.", fill=(32, 26, 22), font=f_body)
        # Paragraph break (gap 22px extra -> 50px step)
        draw.text((80, 303), "Second paragraph begins distinctly,", fill=(32, 26, 22), font=f_body)
        draw.text((80, 331), "never merging into the prior block.", fill=(32, 26, 22), font=f_body)
        draw.text((80, 359), "Serif stems stay faithfully marked.", fill=(32, 26, 22), font=f_body)

        blocks = ground_universal_raster(im)
        # Emblem rejected -> heading + 2 separate paragraphs = 3 blocks
        assert not any(b.bbox[1] < 110 for b in blocks), f"Emblem leaked: {[b.bbox for b in blocks]}"
        assert len(blocks) == 3, f"Expected heading + 2 paragraphs, got {len(blocks)}: {[b.bbox for b in blocks]}"
        assert blocks[0].is_bold is True
        assert blocks[0].estimated_font_px >= blocks[1].estimated_font_px
        assert all(b.is_serif for b in blocks), f"Expected serif detection: {[(b.bbox, b.is_serif) for b in blocks]}"
        assert len(blocks[1].line_bboxes) == 3 and len(blocks[2].line_bboxes) == 3

        # 2. Filled CTA pill button: wrapped/expanded text stays clamped inside pill bounds.
        card = Image.new("RGB", (760, 260), (255, 255, 255))
        cd = ImageDraw.Draw(card)
        cd.rounded_rectangle([240, 100, 520, 160], radius=12, fill=(13, 148, 136))
        cd.text((285, 118), "Register - $199", fill=(255, 255, 255), font=_load_font("sans_bold", 22))
        c_blocks = ground_universal_raster(card)
        assert len(c_blocks) == 1
        out_card, c_meta = render_universal_raster(
            card,
            c_blocks,
            ["Đăng ký ngay hôm nay - $199"],
            lang="vi",
        )
        assert c_meta["erase_mask"].shape == (260, 760)
        assert c_meta["clipped"] == 0
        tb = c_meta["per_block"][0]["target_bbox"]
        assert tb[0] >= 240 and tb[2] <= 520 and tb[1] >= 100 and tb[3] <= 160
        out_arr = np.asarray(out_card.convert("RGB"))
        # Below the green CTA pill (y>=162) stays pure untouched white (no text spill).
        assert np.all(out_arr[162:190, 240:520] == 255)

        # 3. ALL-CAPS sans headline must NOT trigger false serif=True; bold KPI detected.
        dk = Image.new("RGB", (920, 220), (14, 34, 52))
        dd = ImageDraw.Draw(dk)
        dd.text((40, 40), "GLOBAL CLOUD INFRASTRUCTURE 2025", fill=(248, 250, 252), font=_load_font("sans_bold", 38))
        dd.text((40, 120), "+28.4%", fill=(52, 211, 153), font=_load_font("sans_bold", 42))
        dk_blocks = ground_universal_raster(dk)
        assert len(dk_blocks) == 2
        assert all(b.is_bold for b in dk_blocks)
        assert all(not b.is_serif for b in dk_blocks)

    def test_multicolumn_aged_book_scan_clusters_separate_columns(self):
        rng = np.random.default_rng(42)
        w, h = 820, 420
        bg = np.clip(
            np.full((h, w, 3), [238, 229, 207], dtype=np.float64) + rng.normal(0, 5.0, (h, w, 1)),
            0,
            255,
        ).astype(np.uint8)
        im = Image.fromarray(bg, mode="RGB")
        draw = ImageDraw.Draw(im)
        f_body = _load_font("serif", 18)

        left_lines = [
            "First column line one reads",
            "smoothly across the aged page",
            "with steady baseline rhythm.",
        ]
        right_lines = [
            "Second column starts cleanly",
            "beyond a wide vertical gutter",
            "staying its own paragraph.",
        ]
        for i, txt in enumerate(left_lines):
            draw.text((40, 80 + i * 28), txt, fill=(28, 24, 20), font=f_body)
        for i, txt in enumerate(right_lines):
            draw.text((460, 80 + i * 28), txt, fill=(28, 24, 20), font=f_body)

        blocks = ground_universal_raster(im)
        assert len(blocks) == 2, f"Expected 2 column blocks, got {len(blocks)}: {[b.bbox for b in blocks]}"
        assert blocks[0].column_id != blocks[1].column_id
        assert all(len(b.line_bboxes) == 3 for b in blocks)
        assert all(b.polarity == "dark_on_light" for b in blocks)

        out_im, meta = render_universal_raster(
            im,
            blocks,
            ["Cột thứ nhất trên trang sách cũ được giữ nguyên nền giấy.", "Cột thứ hai nằm tách biệt sau rãnh giữa."],
            lang="vi",
            allow_elastic_canvas=False,
        )
        assert out_im.size == (w, h)
        assert meta["fixed_canvas"] is True
        assert meta["elastic_seams_applied"] == 0
        assert meta["pim_outside_text_mask"] == 100.0

    def test_outline_and_shadow_detection(self):
        # Outlined title (white fill + black stroke on blue backdrop)
        im_ol = Image.new("RGB", (520, 140), (35, 95, 175))
        d_ol = ImageDraw.Draw(im_ol)
        f_big = _load_font("sans_bold", 42)
        d_ol.text(
            (40, 42),
            "OUTLINED",
            font=f_big,
            fill=(255, 255, 255),
            stroke_width=3,
            stroke_fill=(10, 10, 10),
        )
        ol_blocks = ground_universal_raster(im_ol)
        assert ol_blocks
        assert any(b.has_outline for b in ol_blocks), f"Outline not detected: {ol_blocks}"

        # Drop-shadowed title (white text with dark offset shadow on blue poster)
        im_sh = Image.new("RGB", (520, 140), (75, 125, 190))
        d_sh = ImageDraw.Draw(im_sh)
        d_sh.text((43, 45), "SHADOWED", font=f_big, fill=(18, 28, 48))
        d_sh.text((40, 42), "SHADOWED", font=f_big, fill=(250, 252, 255))
        sh_blocks = ground_universal_raster(im_sh)
        assert sh_blocks
        assert any(b.has_shadow for b in sh_blocks), f"Shadow not detected: {sh_blocks}"

    def test_translate_raster_bytes_skips_embedded_photo_untouched(self):
        w, h = 360, 240
        rng = np.random.default_rng(99)
        photo = np.clip(
            np.linspace(60, 180, w)[None, :, None]
            + np.linspace(30, 120, h)[:, None, None] * np.array([[[0.5, 0.8, 1.0]]])
            + rng.normal(0, 9.0, (h, w, 3)),
            0,
            255,
        ).astype(np.uint8)
        buf = io.BytesIO()
        Image.fromarray(photo).save(buf, format="PNG")
        raw = buf.getvalue()

        called = False

        def _fail_translate(*_a, **_kw):
            nonlocal called
            called = True
            return []

        out_bytes, meta = translate_raster_bytes(
            raw,
            translate_fn=_fail_translate,
            source_lang="en",
            target_lang="vi",
            is_embedded=True,
        )
        assert out_bytes == raw
        assert called is False
        assert meta["skipped"] is True
        assert isinstance(meta["erase_mask"], np.ndarray)
        assert meta["erase_mask"].dtype == bool
        assert isinstance(meta["text_mask"], np.ndarray)
        assert meta["text_mask"].dtype == bool
        assert meta["text_mask"].shape == (h, w)
        assert meta["clipped"] == 0

        # Non-empty render path also returns grounded text_mask + erase_mask.
        diag = Image.new("RGB", (480, 140), (255, 255, 255))
        ImageDraw.Draw(diag).text((30, 48), "System Status OK", fill=(20, 30, 40), font=_load_font("sans_bold", 28))
        dbuf = io.BytesIO()
        diag.save(dbuf, format="PNG")
        out_d, d_meta = translate_raster_bytes(
            dbuf.getvalue(),
            translate_fn=lambda _im, blks, _s, _t: {b.id: "Trạng thái OK" for b in blks},
            source_lang="en",
            target_lang="vi",
            is_embedded=False,
        )
        assert d_meta["skipped"] is False
        assert isinstance(d_meta["text_mask"], np.ndarray)
        assert d_meta["text_mask"].shape == (140, 480)
        assert np.all(d_meta["text_mask"][d_meta["erase_mask"]])
        assert np.array_equal(
            np.asarray(Image.open(io.BytesIO(out_d)).convert("RGB"))[~d_meta["text_mask"]],
            np.asarray(diag)[~d_meta["text_mask"]],
        )


class TestClassifyAndRegenerateFixes:
    def test_classify_defaults_to_measure_and_honors_explicit_regenerate(self, tmp_path):
        # Raster image (photo-like) defaults to measure
        rng = np.random.default_rng(1)
        photo = rng.integers(50, 200, (300, 400, 3), dtype=np.uint8)
        img_p = tmp_path / "photo.png"
        Image.fromarray(photo).save(img_p)

        lane, why = classify.choose_lane(str(img_p), "png")
        assert lane == "measure"
        assert "measure" in why

        lane_no_file, _ = classify.choose_lane("missing.jpg", "jpg")
        assert lane_no_file == "measure"

        # Scanned PDF defaults to measure (full-bleed portrait raster matching page aspect)
        import pymupdf

        scan_arr = rng.integers(50, 200, (424, 300, 3), dtype=np.uint8)
        buf = io.BytesIO()
        Image.fromarray(scan_arr).save(buf, format="PNG")
        doc = pymupdf.open()
        p = doc.new_page(width=595, height=842)
        p.insert_image(p.rect, stream=buf.getvalue())
        pdf_p = tmp_path / "scan.pdf"
        doc.save(str(pdf_p))
        doc.close()

        lane_pdf, why_pdf = classify.choose_lane(str(pdf_p), "pdf")
        assert lane_pdf == "measure"
        assert "scan" in why_pdf

        # Explicit override chooses regenerate
        lane_exp, why_exp = classify.choose_lane(str(img_p), "png", vision_lane="regenerate")
        assert lane_exp == "regenerate"
        assert "explicit" in why_exp

    @pytest.mark.asyncio
    async def test_regenerate_grounds_small_images_and_uses_passed_model(self, tmp_path, monkeypatch):
        small_png = tmp_path / "small_ui.png"
        small_im = Image.new("RGB", (1280, 720), (255, 255, 255))
        ImageDraw.Draw(small_im).rectangle([40, 40, 260, 100], fill=(20, 40, 80))
        small_im.save(small_png)

        fake_page = MagicMock()
        fake_page.get_text.return_value = ""
        client = MagicMock()
        client.generate = AsyncMock(return_value="保存する")

        seen_models: list[str] = []

        async def _spy_translate_batch(self_trans, segs, **_kwargs):
            seen_models.append(self_trans.model)
            return [{**s, "translated_text": "Lưu lại"} for s in segs]

        monkeypatch.setattr(Translator, "translate_batch", _spy_translate_batch)

        inv = await regenerate._ground_and_translate_strips(
            client=client,
            model="gemma4:e4b",
            src_path=str(small_png),
            page=fake_page,
            pno=0,
            file_type="png",
            assets=[],
            source_lang="ja",
            target_lang="vi",
            source_name="Japanese",
            target_name="Vietnamese",
            domain="general",
        )
        assert "Lưu lại" in inv
        assert seen_models == ["gemma4:e4b"]

    def test_cli_backend_mirror_parity_and_clean_tokens(self):
        here = Path(__file__).resolve()
        root = next(p for p in here.parents if (p / "InfiTransCLI").is_dir() and (p / "file_translated_app").is_dir())
        pairs = [
            (
                root / "InfiTransCLI/infitrans/engine/layout_preservation/inpaint_2d.py",
                root / "file_translated_app/backend/app/agent/layout_preservation/inpaint_2d.py",
            ),
            (
                root / "InfiTransCLI/infitrans/engine/layout_preservation/inpainting.py",
                root / "file_translated_app/backend/app/agent/layout_preservation/inpainting.py",
            ),
            (
                root / "InfiTransCLI/infitrans/engine/classify.py",
                root / "file_translated_app/backend/app/agent/classify.py",
            ),
            (
                root / "InfiTransCLI/infitrans/engine/raster_universal.py",
                root / "file_translated_app/backend/app/agent/raster_universal.py",
            ),
        ]
        forbidden = "m" + "c" + "p"
        for cli_p, be_p in pairs:
            c_txt = cli_p.read_text(encoding="utf-8")
            b_txt = be_p.read_text(encoding="utf-8")
            assert forbidden not in c_txt.lower(), f"Forbidden token in {cli_p}"
            assert forbidden not in b_txt.lower(), f"Forbidden token in {be_p}"
            norm_b = b_txt.replace("from " + "app.agent", "from " + "infitrans.engine").replace(
                "from " + "app.config", "from " + "infitrans.config"
            )
            assert c_txt == norm_b, f"Mirror drift between {cli_p} and {be_p}"
