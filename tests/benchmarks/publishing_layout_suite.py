#!/usr/bin/env python3
"""Publishing-Grade Layout & Gemma-4 Parity Benchmark Suite for InfiTrans.

Creates reproducible synthetic fixtures across Complexity Tiers 1, 2, and 3
(complementing real documents in ``InfiTransCLI/samples/``), runs translations
under one or more models (e.g. ``gemma4:31b-cloud`` and ``gemma4:e4b``) or in
deterministic ``--offline-mock`` CI mode, computes 11 quantitative publishing
quality metrics, renders side-by-side comparison PNG panels (Original |
Model A | Model B | Redline Diff), and outputs ``scorecard.json`` +
``scorecard.md``.

Zero OpenCV / SciPy dependencies: pure Python + NumPy + Pillow + PyMuPDF +
lxml + python-docx + python-pptx + openpyxl.

Usage:
    # Generate all synthetic fixtures and run offline CI verification:
    python tests/benchmarks/publishing_layout_suite.py --offline-mock --tiers 1,2,3

    # Run live comparative benchmark on Gemma-4 models:
    python tests/benchmarks/publishing_layout_suite.py \
        --models gemma4:31b-cloud,gemma4:e4b --tiers 1,2,3 \
        --report-dir /path/to/benchmark_report
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont

REPO_ROOT = Path(__file__).resolve().parents[2]
CLI_DIR = REPO_ROOT / "InfiTransCLI"
SAMPLES_DIR = CLI_DIR / "samples"
if str(CLI_DIR) not in sys.path:
    sys.path.insert(0, str(CLI_DIR))

DEFAULT_REPORT_DIR = Path(
    "/Users/mike/.gemini/antigravity/brain/"
    "37fad681-4a56-48e9-b53a-77da71f8524e/scratch/benchmark_report"
)
DEFAULT_MODELS = ("gemma4:31b-cloud", "gemma4:e4b")
logger = logging.getLogger(__name__)

# ── Publishing Quality Gate Thresholds ───────────────────────────────────────

GATE_THRESHOLDS: dict[str, float] = {
    "text_overlap_pairs_max": 0,
    "new_text_vector_collisions_max": 0,
    "page_overflow_max": 0,
    "pim_min": 100.0,
    "entity_fidelity_min": 100.0,
    "style_fidelity_min": 90.0,
    "scale_harmony_min": 90.0,
    "residue_max": 1.0,
    "glossary_adherence_min": 100.0,
    "metadata_leak_max": 0,
    "pdf_bloat_floor_mb": 4.0,
    "pdf_bloat_max_ratio": 3.0,
}

# ── System Font Resolution for Deterministic Fixtures ────────────────────────

_SYSTEM_FONT_CANDIDATES: dict[str, tuple[str, ...]] = {
    "serif": (
        "/System/Library/Fonts/Supplemental/Georgia.ttf",
        "/System/Library/Fonts/Supplemental/Times New Roman.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSerif-Regular.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf",
    ),
    "serif_bold": (
        "/System/Library/Fonts/Supplemental/Georgia Bold.ttf",
        "/System/Library/Fonts/Supplemental/Times New Roman Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSerif-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",
    ),
    "serif_italic": (
        "/System/Library/Fonts/Supplemental/Georgia Italic.ttf",
        "/System/Library/Fonts/Supplemental/Times New Roman Italic.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSerif-Italic.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Italic.ttf",
    ),
    "sans": (
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ),
    "sans_bold": (
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ),
    "sans_italic": (
        "/System/Library/Fonts/Supplemental/Arial Italic.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Italic.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Italic.ttf",
    ),
    "mono": (
        "/System/Library/Fonts/Supplemental/Courier New.ttf",
        "/System/Library/Fonts/Supplemental/Andale Mono.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
    ),
    "mono_bold": (
        "/System/Library/Fonts/Supplemental/Courier New Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
    ),
}


def resolve_fixture_font(role: str) -> str | None:
    """Return an existing TTF path for ``role`` or None if unavailable."""
    for cand in _SYSTEM_FONT_CANDIDATES.get(role, ()):
        if os.path.isfile(cand):
            return cand
    return None


def _pil_font(role: str, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    fpath = resolve_fixture_font(role)
    if fpath:
        try:
            return ImageFont.truetype(fpath, size)
        except OSError as exc:
            logger.debug("Font load fallback for %s: %s", fpath, exc)
    return ImageFont.load_default()


# ── Data Models ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class FixtureSpec:
    """Definition of one benchmark document fixture."""

    id: str
    tier: int
    fmt: str
    path: Path
    source_lang: str
    target_lang: str = "vi"
    domain: str = "general"
    synthetic: bool = True
    description: str = ""
    expected_entities: tuple[str, ...] = ()
    ordered_entity_sequence: tuple[str, ...] = ()
    embedded_chart_entities: tuple[str, ...] = ()
    glossary: tuple[tuple[str, str], ...] = ()
    invariant_photo_boxes: tuple[tuple[int, int, int, int], ...] = ()
    invariant_pdf_photo_sha256: str | None = None
    embedded_text_chart_present: bool = False
    e4b_representative: bool = False
    e4b_pages: tuple[int, ...] | None = None
    translate_embedded_images: bool = False


@dataclass
class GateFailure:
    metric: str
    value: Any
    threshold: str
    owner: str
    detail: str


@dataclass
class FixtureMetrics:
    fixture_id: str
    tier: int
    fmt: str
    model: str
    source_path: str
    output_path: str | None
    status: str  # "pass" | "fail" | "error" | "skipped"
    page_scope: str = "full"
    source_size_mb: float = 0.0
    output_size_mb: float = 0.0
    wall_secs: float = 0.0
    text_overlap_pairs: int = 0
    new_text_vector_collisions: int = 0  # per-page worst at inset_y=0.06
    new_text_vector_collisions_total: int = 0
    page_overflow: int = 0
    pim_pct: float | None = None
    entity_fidelity_pct: float = 100.0
    style_fidelity_pct: float = 100.0
    scale_harmony_pct: float = 100.0
    residue_pct: float = 0.0
    cjk_residue_pct: float = 0.0
    latin_residue_pct: float = 0.0
    glossary_adherence_pct: float = 100.0
    metadata_leak_count: int = 0
    embedded_photo_bit_exact: bool | None = None
    embedded_chart_translated: bool | None = None
    verify_passed: bool | None = None
    verify_score: float | None = None
    gates_passed: bool = True
    failed_gates: list[GateFailure] = field(default_factory=list)
    diagnostics: list[str] = field(default_factory=list)
    panel_paths: list[str] = field(default_factory=list)
    error: str | None = None


# ── Owning Worker Routing for Diagnostics ────────────────────────────────────


def route_failure_owner(fmt: str, metric: str) -> str:
    """Map a failing fixture format + metric to its responsible swarm owner."""
    if metric in ("metadata_leak_count", "glossary_adherence_pct", "entity_fidelity_pct"):
        if fmt == "pdf":
            return "@core-parity / @pdf-typeset"
        return "@core-parity"
    if metric == "residue_pct":
        if fmt == "pdf":
            return "@pdf-typeset / @core-parity"
        if fmt == "png":
            return "@raster-dtp / @core-parity"
        return "@doc-formats / @core-parity"
    if fmt == "png":
        return "@raster-dtp"
    if fmt == "pdf":
        if metric == "pim_pct":
            return "@raster-dtp / @pdf-typeset"
        return "@pdf-typeset"
    return "@doc-formats"


# ── Synthetic Media Helpers (Pure NumPy + Pillow) ────────────────────────────


def generate_smooth_photo_array(width: int, height: int, seed: int = 7) -> np.ndarray:
    """Create a smooth, continuous-tone mountain-sunset photograph (ZERO text).

    Used inside ``t3_hybrid_nightmare.pdf`` and ``t3_magazine_poster.png`` to
    verify that ``is_text_bearing_diagram`` rejects smooth photography and keeps
    every pixel 100% bit-exact.
    """
    rng = np.random.default_rng(seed)
    yy, xx = np.mgrid[0:height, 0:width].astype(np.float32)
    yn = yy / max(1.0, float(height - 1))
    xn = xx / max(1.0, float(width - 1))

    # 3-stop smooth sunset sky (indigo zenith -> rose mid -> warm amber horizon)
    sky = np.zeros((height, width, 3), dtype=np.float32)
    horizon = 0.62
    t_sky = np.clip(yn / horizon, 0.0, 1.0)
    top_c = np.array([34.0, 48.0, 92.0], dtype=np.float32)
    mid_c = np.array([178.0, 92.0, 114.0], dtype=np.float32)
    bot_c = np.array([244.0, 178.0, 110.0], dtype=np.float32)

    low_half = t_sky >= 0.5
    s1 = np.clip(t_sky * 2.0, 0.0, 1.0)[..., None]
    s2 = np.clip((t_sky - 0.5) * 2.0, 0.0, 1.0)[..., None]
    sky = np.where(low_half[..., None], mid_c * (1.0 - s2) + bot_c * s2, top_c * (1.0 - s1) + mid_c * s1)

    # Soft radial sun bokeh glow
    sun_x, sun_y = 0.68, 0.44
    dist2 = ((xn - sun_x) * (width / max(1.0, float(height)))) ** 2 + (yn - sun_y) ** 2
    glow = np.exp(-dist2 / 0.055)[..., None]
    core = np.exp(-dist2 / 0.0045)[..., None]
    sky += glow * np.array([70.0, 48.0, 28.0], dtype=np.float32)
    sky += core * np.array([95.0, 88.0, 68.0], dtype=np.float32)

    # Calm reflective lake below horizon
    lake_t = np.clip((yn - horizon) / max(0.01, 1.0 - horizon), 0.0, 1.0)
    lake = (
        np.array([58.0, 56.0, 84.0], dtype=np.float32) * (1.0 - lake_t[..., None])
        + np.array([24.0, 32.0, 54.0], dtype=np.float32) * lake_t[..., None]
    )
    shimmer = np.exp(-((xn - sun_x) ** 2) / 0.028) * (0.55 + 0.45 * np.sin(yn * 85.0)) * (1.0 - lake_t)
    lake += shimmer[..., None] * np.array([150.0, 102.0, 62.0], dtype=np.float32)

    img = np.where((yn >= horizon)[..., None], lake, sky)

    # Three layered smooth misty mountain ridges
    ridges = [
        (0.56, 0.08, 2.3, 0.4, np.array([76.0, 62.0, 96.0], dtype=np.float32)),
        (0.60, 0.06, 3.8, 1.9, np.array([52.0, 46.0, 76.0], dtype=np.float32)),
        (0.64, 0.045, 5.2, 3.1, np.array([34.0, 34.0, 56.0], dtype=np.float32)),
    ]
    for base_y, amp, freq, phase, col in ridges:
        ridge_y = (
            base_y
            - amp * np.sin(xn * math.pi * freq + phase)
            - 0.45 * amp * np.cos(xn * math.pi * (freq * 1.7) - phase)
        )
        # Soft mist alpha transition (~4px) so edges are photographic, never vector-sharp
        alpha = np.clip((yn - ridge_y) / 0.018, 0.0, 1.0) * (yn < horizon + 0.02)
        mist = np.clip((yn - ridge_y) / 0.14, 0.0, 1.0)
        m_col = col * (1.0 - 0.28 * mist[..., None]) + np.array([28.0, 24.0, 40.0], dtype=np.float32) * (
            0.28 * mist[..., None]
        )
        img = img * (1.0 - alpha[..., None]) + m_col * alpha[..., None]

    # Subtle continuous photographic film grain
    grain = rng.normal(0.0, 1.8, size=(height, width, 1)).astype(np.float32)
    img = np.clip(img + grain, 0.0, 255.0).astype(np.uint8)
    return img


def generate_text_bearing_chart_png(width: int = 560, height: int = 340) -> bytes:
    """Create a crisp text-bearing raster bar chart PNG for hybrid PDF testing."""
    im = Image.new("RGB", (width, height), (255, 255, 255))
    draw = ImageDraw.Draw(im)
    f_title = _pil_font("sans_bold", 20)
    f_sub = _pil_font("sans", 13)
    f_lbl = _pil_font("sans_bold", 13)
    f_val = _pil_font("sans", 12)

    # Outer border
    draw.rectangle((4, 4, width - 5, height - 5), outline=(210, 216, 224), width=2)
    draw.text((22, 16), "Quarterly Revenue Growth", fill=(18, 32, 56), font=f_title)
    draw.text((22, 42), "FY2024 vs FY2025 Segment Breakdown ($M)", fill=(90, 102, 120), font=f_sub)

    # Plot axes & horizontal gridlines
    ax_l, ax_t, ax_r, ax_b = 70, 76, width - 28, height - 66
    for frac, tick in ((0.0, "$10M"), (0.5, "$5M"), (1.0, "$0M")):
        gy = int(ax_t + frac * (ax_b - ax_t))
        draw.line((ax_l, gy, ax_r, gy), fill=(228, 232, 238), width=1)
        draw.text((16, gy - 7), tick, fill=(80, 90, 104), font=f_val)
    draw.line((ax_l, ax_t, ax_l, ax_b), fill=(60, 72, 90), width=2)
    draw.line((ax_l, ax_b, ax_r, ax_b), fill=(60, 72, 90), width=2)

    # Grouped bars
    cats = [
        ("Operations", 4.2, 6.4, "$6.4M"),
        ("Licensing", 5.5, 7.8, "$7.8M"),
        ("Cloud", 6.1, 9.2, "$9.2M"),
    ]
    slot_w = (ax_r - ax_l) // len(cats)
    for idx, (label, v24, v25, v25_txt) in enumerate(cats):
        cx = ax_l + idx * slot_w + slot_w // 2
        h24 = int((v24 / 10.0) * (ax_b - ax_t))
        h25 = int((v25 / 10.0) * (ax_b - ax_t))
        draw.rectangle((cx - 42, ax_b - h24, cx - 6, ax_b - 1), fill=(116, 152, 198))
        draw.rectangle((cx + 4, ax_b - h25, cx + 40, ax_b - 1), fill=(26, 86, 168))
        draw.text((cx + 2, ax_b - h25 - 18), v25_txt, fill=(18, 32, 56), font=f_val)
        draw.text((cx - 38, ax_b + 10), label, fill=(24, 34, 48), font=f_lbl)

    # Legend
    lx, ly = width - 210, 18
    draw.rectangle((lx, ly, lx + 12, ly + 12), fill=(116, 152, 198))
    draw.text((lx + 18, ly - 2), "FY2024 Base", fill=(45, 55, 70), font=f_val)
    draw.rectangle((lx, ly + 20, lx + 12, ly + 32), fill=(26, 86, 168))
    draw.text((lx + 18, ly + 18), "FY2025 Target", fill=(45, 55, 70), font=f_val)

    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _draw_bezier_oval(shape: Any, rect: Any, *, color=(0.15, 0.2, 0.3), fill=None, width: float = 1.2) -> None:
    """Draw a smooth closed oval using 4 cubic Bézier segments (PyMuPDF ``draw_bezier``)."""
    import pymupdf

    x0, y0, x1, y1 = rect.x0, rect.y0, rect.x1, rect.y1
    cx = (x0 + x1) * 0.5
    cy = (y0 + y1) * 0.5
    rx = (x1 - x0) * 0.5
    ry = (y1 - y0) * 0.5
    k = 0.55228475
    kx, ky = rx * k, ry * k

    p_top = pymupdf.Point(cx, y0)
    p_right = pymupdf.Point(x1, cy)
    p_bot = pymupdf.Point(cx, y1)
    p_left = pymupdf.Point(x0, cy)

    shape.draw_bezier(p_top, pymupdf.Point(cx + kx, y0), pymupdf.Point(x1, cy - ky), p_right)
    shape.draw_bezier(p_right, pymupdf.Point(x1, cy + ky), pymupdf.Point(cx + kx, y1), p_bot)
    shape.draw_bezier(p_bot, pymupdf.Point(cx - kx, y1), pymupdf.Point(x0, cy + ky), p_left)
    shape.draw_bezier(p_left, pymupdf.Point(x0, cy - ky), pymupdf.Point(cx - kx, y0), p_top)
    shape.finish(color=color, fill=fill, width=width, closePath=True)


def _draw_curved_arrow(
    shape: Any,
    p0: tuple[float, float],
    c1: tuple[float, float],
    c2: tuple[float, float],
    p3: tuple[float, float],
    *,
    color=(0.1, 0.1, 0.15),
    width: float = 1.1,
) -> None:
    """Draw a cubic Bézier curve with a triangular arrowhead at ``p3``."""
    import pymupdf

    pt0, pt1, pt2, pt3 = (
        pymupdf.Point(*p0),
        pymupdf.Point(*c1),
        pymupdf.Point(*c2),
        pymupdf.Point(*p3),
    )
    shape.draw_bezier(pt0, pt1, pt2, pt3)
    shape.finish(color=color, width=width, closePath=False)

    dx = p3[0] - c2[0]
    dy = p3[1] - c2[1]
    norm = max(1e-6, math.hypot(dx, dy))
    ux, uy = dx / norm, dy / norm
    px, py = -uy, ux
    head_len, head_w = 6.5, 3.0
    a1 = pymupdf.Point(p3[0] - head_len * ux + head_w * px, p3[1] - head_len * uy + head_w * py)
    a2 = pymupdf.Point(p3[0] - head_len * ux - head_w * px, p3[1] - head_len * uy - head_w * py)
    shape.draw_polyline([pt3, a1, a2, pt3])
    shape.finish(color=color, fill=color, width=0.6, closePath=True)


def _register_pdf_fonts(page: Any) -> tuple[dict[str, str], dict[str, Any]]:
    """Register authentic TTF fonts on a PyMuPDF page and return ``(names, font_objs)``."""
    import pymupdf

    mapping = {
        "serif": ("FSerif", "serif", "tiro"),
        "serif_bold": ("FSerifB", "serif_bold", "tibo"),
        "serif_italic": ("FSerifI", "serif_italic", "tiit"),
        "sans": ("FSans", "sans", "helv"),
        "sans_bold": ("FSansB", "sans_bold", "hebo"),
        "sans_italic": ("FSansI", "sans_italic", "heit"),
        "mono": ("FMono", "mono", "cour"),
        "mono_bold": ("FMonoB", "mono_bold", "cobo"),
    }
    resolved: dict[str, str] = {}
    font_objs: dict[str, Any] = {}
    for key, (fname, role, fallback) in mapping.items():
        fpath = resolve_fixture_font(role)
        if fpath:
            page.insert_font(fontname=fname, fontfile=fpath)
            resolved[key] = fname
            font_objs[key] = pymupdf.Font(fontfile=fpath)
        else:
            resolved[key] = fallback
            font_objs[key] = pymupdf.Font(fallback)
    return resolved, font_objs


def _measure_font_w(font_objs: dict[str, Any], key: str, text: str, fontsize: float) -> float:
    return float(font_objs[key].text_length(text, fontsize=fontsize))


# ── Synthetic Fixture Builders ───────────────────────────────────────────────


def build_t1_single_col_book_pdf(out_path: Path) -> None:
    """Tier 1: Single-column book PDF page (serif body, italic, bold, footnote, page num)."""
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page(width=540, height=720)
    f, fobj = _register_pdf_fonts(page)

    # Running header + rule
    page.insert_text((72, 46), "Chapter 4  ·  Typography and Baseline Grids", fontname=f["sans"], fontsize=8.5, color=(0.35, 0.38, 0.44))
    shape = page.new_shape()
    shape.draw_line(pymupdf.Point(72, 54), pymupdf.Point(468, 54))
    shape.finish(color=(0.75, 0.78, 0.82), width=0.6)
    shape.commit()

    # Bold heading
    page.insert_text((72, 96), "1. Designing Readable Multilingual Books", fontname=f["serif_bold"], fontsize=17.5, color=(0.11, 0.22, 0.38))

    # Paragraph 1 (serif body + italic emphasis + bold term + superscript footnote marker)
    p1_lines = [
        ("Good ", "serif", (0.08, 0.08, 0.08)),
        ("Typography", "serif_bold", (0.08, 0.08, 0.08)),
        (" creates calm visual rhythm across every page of a book.", "serif", (0.08, 0.08, 0.08)),
    ]
    x = 72.0
    y = 132.0
    for txt, fkey, col in p1_lines:
        page.insert_text((x, y), txt, fontname=f[fkey], fontsize=10.5, color=col)
        x += _measure_font_w(fobj, fkey, txt, 10.5) + 0.5

    page.insert_textbox(
        pymupdf.Rect(72, 146, 468, 224),
        (
            "When translating technical literature in 2025, careful publishers preserve the "
            "author's tone, hierarchy, and Baseline alignment without crushing headings or "
            "dropping key figures such as $49.99 list prices or 14.5% expansion margins."
        ),
        fontname=f["serif"],
        fontsize=10.5,
        lineheight=1.38,
        color=(0.08, 0.08, 0.08),
    )

    # Paragraph 2 with italic emphasis + superscript callout 1
    p2_runs = [
        ("Readers immediately notice ", "serif", 10.5, 0.0, (0.08, 0.08, 0.08)),
        ("inconsistent font sizes", "serif_italic", 10.5, 0.0, (0.08, 0.08, 0.08)),
        (" between adjacent paragraphs.", "serif", 10.5, 0.0, (0.08, 0.08, 0.08)),
        ("1", "serif", 6.8, -5.0, (0.15, 0.25, 0.45)),
    ]
    x2 = 72.0
    for txt, fkey, sz, dy, col in p2_runs:
        page.insert_text((x2, 242.0 + dy), txt, fontname=f[fkey], fontsize=sz, color=col)
        x2 += _measure_font_w(fobj, fkey, txt, sz) + 0.5

    page.insert_textbox(
        pymupdf.Rect(72, 256, 468, 355),
        (
            "Maintaining uniform line leading across a single-column book page allows the "
            "eye to scan smoothly from left margin to right margin. Even when Vietnamese "
            "sentences grow twenty percent longer than English originals, balanced wrapping "
            "keeps paragraphs comfortable and legible."
        ),
        fontname=f["serif"],
        fontsize=10.5,
        lineheight=1.38,
        color=(0.08, 0.08, 0.08),
    )

    # Subheading + Paragraph 3
    page.insert_text((72, 384), "Why Micro-Typography Matters", fontname=f["serif_bold"], fontsize=13.0, color=(0.14, 0.24, 0.40))
    page.insert_textbox(
        pymupdf.Rect(72, 398, 468, 505),
        (
            "A well-crafted typesetting engine prioritizes whitespace borrowing and balanced "
            "line breaks before reducing font size. This discipline prevents jarring size "
            "jumps and preserves the authoritative feel of print editions across all chapters."
        ),
        fontname=f["serif"],
        fontsize=10.5,
        lineheight=1.38,
        color=(0.08, 0.08, 0.08),
    )

    # Footnote divider + footnote
    shape2 = page.new_shape()
    shape2.draw_line(pymupdf.Point(72, 610), pymupdf.Point(210, 610))
    shape2.finish(color=(0.45, 0.45, 0.48), width=0.6)
    shape2.commit()
    page.insert_text((72, 623), "1", fontname=f["serif"], fontsize=6.5, color=(0.25, 0.25, 0.28))
    page.insert_textbox(
        pymupdf.Rect(80, 616, 468, 654),
        "See Bringhurst, Elements of Typographic Style, 4th edition, for Baseline rhythm principles.",
        fontname=f["serif_italic"],
        fontsize=8.5,
        lineheight=1.3,
        color=(0.28, 0.28, 0.30),
    )

    # Centered page number
    page.insert_textbox(
        pymupdf.Rect(240, 676, 300, 694),
        "42",
        fontname=f["serif"],
        fontsize=9.5,
        align=1,
        color=(0.3, 0.3, 0.35),
    )

    doc.set_metadata({"title": "Typography and Baseline Grids", "subject": "Book Publishing"})
    doc.subset_fonts()
    doc.save(str(out_path), garbage=3, deflate=True)
    doc.close()


def build_t1_poster_card_png(out_path: Path) -> tuple[tuple[int, int, int, int], ...]:
    """Tier 1: Clean poster/card PNG with flat colors, centered title, subtitle, CTA button."""
    w, h = 1000, 640
    im = Image.new("RGB", (w, h), (27, 38, 59))
    draw = ImageDraw.Draw(im)

    # Outer crisp white card
    draw.rounded_rectangle((70, 56, w - 70, h - 56), radius=24, fill=(248, 250, 252), outline=(210, 220, 232), width=3)

    # Top invariant geometric emblem (MUST stay 100% bit-exact!)
    badge_box = (448, 92, 552, 196)
    draw.ellipse((456, 100, 544, 188), fill=(15, 118, 110))
    draw.polygon([(500, 116), (528, 168), (472, 168)], fill=(255, 255, 255))
    draw.ellipse((492, 140, 508, 156), fill=(245, 158, 11))

    f_title = _pil_font("sans_bold", 42)
    f_sub = _pil_font("sans", 22)
    f_cta = _pil_font("sans_bold", 22)
    f_foot = _pil_font("sans", 16)

    def _draw_centered(y: int, text: str, font: Any, fill: tuple[int, int, int]) -> None:
        bbox = draw.textbbox((0, 0), text, font=font)
        tw = bbox[2] - bbox[0]
        draw.text(((w - tw) // 2, y), text, fill=fill, font=font)

    _draw_centered(226, "Annual Design Summit 2025", f_title, (15, 23, 42))
    _draw_centered(292, "Publishing-Grade Layout and Multilingual Workflows", f_sub, (71, 85, 105))

    # CTA button
    btn_box = (310, 376, 690, 444)
    draw.rounded_rectangle(btn_box, radius=14, fill=(13, 148, 136))
    _draw_centered(396, "Register Today - $199", f_cta, (255, 255, 255))

    _draw_centered(492, "November 14, 2025  |  San Francisco, CA", f_foot, (100, 116, 139))

    im.save(str(out_path), format="PNG")
    return (badge_box,)


def _write_ocf_epub(out_path: Path, members: list[tuple[str, bytes | str]]) -> None:
    """Write a valid OCF 3.3 EPUB archive with uncompressed ``mimetype`` entry 0."""
    with zipfile.ZipFile(str(out_path), "w", compression=zipfile.ZIP_DEFLATED) as zf:
        mi = zipfile.ZipInfo("mimetype")
        mi.compress_type = zipfile.ZIP_STORED
        mi.extra = b""
        zf.writestr(mi, b"application/epub+zip")
        for name, data in members:
            raw = data.encode("utf-8") if isinstance(data, str) else data
            zf.writestr(name, raw, compress_type=zipfile.ZIP_DEFLATED)


def build_t1_simple_epub(out_path: Path) -> None:
    """Tier 1: Clean reflowable EPUB 3.0 with Japanese prose, inline formatting, code, cover PNG."""
    cover_arr = generate_smooth_photo_array(160, 220, seed=11)
    buf = io.BytesIO()
    Image.fromarray(cover_arr).save(buf, format="PNG")
    cover_bytes = buf.getvalue()

    container = """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="EPUB/package.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>"""
    opf = """<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" xmlns:dc="http://purl.org/dc/elements/1.1/"
         version="3.0" unique-identifier="pub-id">
  <metadata>
    <dc:identifier id="pub-id">urn:uuid:11111111-2222-3333-4444-555555555555</dc:identifier>
    <dc:title>クラウド設計の基本原則 2025</dc:title>
    <dc:language>ja</dc:language>
    <meta property="dcterms:modified">2025-11-01T00:00:00Z</meta>
  </metadata>
  <manifest>
    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
    <item id="css" href="styles/book.css" media-type="text/css"/>
    <item id="cover" href="images/cover.png" media-type="image/png" properties="cover-image"/>
    <item id="ch1" href="text/ch1.xhtml" media-type="application/xhtml+xml"/>
  </manifest>
  <spine>
    <itemref idref="ch1"/>
  </spine>
</package>"""
    nav = """<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="ja">
<head><title>目次</title></head>
<body>
  <nav epub:type="toc">
    <h1>目次</h1>
    <ol><li><a href="text/ch1.xhtml">第1章 システム構成の基礎</a></li></ol>
  </nav>
</body>
</html>"""
    css = """body { font-family: Georgia, serif; line-height: 1.6; margin: 1.5em; }
h1 { color: #1b365d; }
code { font-family: monospace; background: #f4f4f6; padding: 0.1em 0.3em; }
"""
    ch1 = """<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" lang="ja">
<head>
  <title>第1章 システム構成の基礎</title>
  <link rel="stylesheet" type="text/css" href="../styles/book.css"/>
</head>
<body>
  <h1>第1章 システム構成の基礎</h1>
  <p>高可用性サービスを構築するためには、<strong>耐障害性</strong>と<em>拡張性</em>を初期設計から組み込むことが重要です。</p>
  <p>稼働率 99.95% を維持しながら、月額運用コストを $0 から段階的に最適化する手順を解説します。</p>
  <p>メトリクス取得には <code>get_metrics()</code> 関数を呼び出します。</p>
  <pre><code>const RELEASE_YEAR = 2025;
export function healthCheck() { return "OK"; }</code></pre>
</body>
</html>"""
    _write_ocf_epub(
        out_path,
        [
            ("META-INF/container.xml", container),
            ("EPUB/package.opf", opf),
            ("EPUB/nav.xhtml", nav),
            ("EPUB/styles/book.css", css),
            ("EPUB/images/cover.png", cover_bytes),
            ("EPUB/text/ch1.xhtml", ch1),
        ],
    )


def build_t1_simple_svg(out_path: Path) -> None:
    """Tier 1: Clean SVG architecture diagram with gradient, arrows, text/tspan, entities."""
    svg = """<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 800 360" width="800" height="360">
  <defs>
    <linearGradient id="bgGrad" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="#f8fafc"/>
      <stop offset="100%" stop-color="#e2e8f0"/>
    </linearGradient>
    <marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
      <path d="M 0 0 L 10 5 L 0 10 z" fill="#334155"/>
    </marker>
  </defs>
  <rect x="0" y="0" width="800" height="360" fill="url(#bgGrad)"/>
  <text x="400" y="46" text-anchor="middle" font-family="Arial, sans-serif" font-size="22" font-weight="bold" fill="#0f172a">文書翻訳パイプライン構成 (2025)</text>
  <rect x="44" y="110" width="196" height="120" rx="12" fill="#ffffff" stroke="#0f766e" stroke-width="2.5"/>
  <text x="142" y="160" text-anchor="middle" font-family="Arial, sans-serif" font-size="16" font-weight="bold" fill="#0f766e">入力文書</text>
  <text x="142" y="188" text-anchor="middle" font-family="Arial, sans-serif" font-size="12" fill="#475569"><tspan>構造抽出と検証</tspan></text>
  <line x1="240" y1="170" x2="296" y2="170" stroke="#334155" stroke-width="2.2" marker-end="url(#arrow)"/>
  <rect x="302" y="110" width="196" height="120" rx="12" fill="#ffffff" stroke="#1d4ed8" stroke-width="2.5"/>
  <text x="400" y="160" text-anchor="middle" font-family="Arial, sans-serif" font-size="16" font-weight="bold" fill="#1d4ed8">翻訳エンジン</text>
  <text x="400" y="188" text-anchor="middle" font-family="Arial, sans-serif" font-size="12" fill="#475569"><tspan>用語集ロック 100%</tspan></text>
  <line x1="498" y1="170" x2="554" y2="170" stroke="#334155" stroke-width="2.2" marker-end="url(#arrow)"/>
  <rect x="560" y="110" width="196" height="120" rx="12" fill="#ffffff" stroke="#7c3aed" stroke-width="2.5"/>
  <text x="658" y="160" text-anchor="middle" font-family="Arial, sans-serif" font-size="16" font-weight="bold" fill="#7c3aed">組版出力</text>
  <text x="658" y="188" text-anchor="middle" font-family="Arial, sans-serif" font-size="12" fill="#475569"><tspan>品質基準 99.95%</tspan></text>
  <text x="400" y="308" text-anchor="middle" font-family="Arial, sans-serif" font-size="13" fill="#334155">全ての図形とグラデーションはそのまま保持されます。</text>
</svg>
"""
    out_path.write_text(svg, encoding="utf-8")


def build_t1_simple_html(out_path: Path) -> None:
    """Tier 1: Clean HTML5 card page with CSS, preserved script/code, Japanese content."""
    html = """<!DOCTYPE html>
<html lang="ja">
<head>
  <meta charset="UTF-8"/>
  <title>多言語ドキュメント翻訳カード 2025</title>
  <style>
    body { font-family: "Hiragino Sans", "Yu Gothic", sans-serif; background: #f1f5f9; padding: 32px; }
    .card { width: 420px; background: #ffffff; border-radius: 14px; padding: 24px; box-shadow: 0 8px 24px rgba(15,23,42,0.08); }
    .badge { display: inline-block; background: #0f766e; color: #fff; padding: 4px 10px; border-radius: 999px; font-size: 12px; }
    .cta { display: inline-block; margin-top: 16px; background: #1d4ed8; color: #fff; padding: 10px 18px; border-radius: 8px; text-decoration: none; }
    code { font-family: monospace; background: #e2e8f0; padding: 2px 6px; border-radius: 4px; }
  </style>
  <script>
    const BUILD_TAG = "INFITRANS_HTML_2025";
    function trackClick() { return BUILD_TAG; }
  </script>
</head>
<body>
  <article class="card">
    <span class="badge">リリース 2025</span>
    <h1>出版品質の自動レイアウト翻訳</h1>
    <p>既存のスタイルシートやスクリプトを壊さずに、<strong>自然な多言語ページ</strong>を生成します。月額コストは $0/mo から開始でき、精度は 100% の検証基準を満たします。</p>
    <p>コマンド例: <code>infitrans translate -f card.html -t vi</code></p>
    <a class="cta" href="#start">今すぐ始める</a>
  </article>
</body>
</html>
"""
    out_path.write_text(html, encoding="utf-8")


def build_t2_aged_book_scan_png(out_path: Path) -> tuple[tuple[int, int, int, int], ...]:
    """Tier 2: Aged/textured 2-column book-scan PNG with paper grain & medallion."""
    w, h = 1200, 1600
    rng = np.random.default_rng(4201)
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    yn = yy / float(h - 1)
    xn = xx / float(w - 1)

    # Warm parchment vignette background
    dist_c = np.sqrt((xn - 0.5) ** 2 + (yn - 0.5) ** 2)
    base_r = 240.0 - 24.0 * dist_c - 6.0 * yn
    base_g = 230.0 - 28.0 * dist_c - 8.0 * yn
    base_b = 204.0 - 34.0 * dist_c - 10.0 * yn

    # Deterministic paper grain + subtle horizontal paper-fiber streaks
    fine_grain = rng.normal(0.0, 5.2, size=(h, w)).astype(np.float32)
    fiber = rng.normal(0.0, 2.2, size=(h, 1)).astype(np.float32)
    arr = np.stack(
        [
            np.clip(base_r + fine_grain + fiber, 0, 255),
            np.clip(base_g + fine_grain + fiber, 0, 255),
            np.clip(base_b + fine_grain * 0.9 + fiber, 0, 255),
        ],
        axis=-1,
    ).astype(np.uint8)

    im = Image.fromarray(arr)
    draw = ImageDraw.Draw(im)
    sepia = (44, 34, 24)
    rule_col = (128, 108, 84)

    # Ornamental double page border
    draw.rectangle((48, 48, w - 48, h - 48), outline=rule_col, width=3)
    draw.rectangle((58, 58, w - 58, h - 58), outline=rule_col, width=1)

    # Decorative vintage geometric medallion at top center (MUST stay bit-exact)
    medallion_box = (552, 74, 648, 170)
    draw.ellipse((562, 84, 638, 160), outline=sepia, width=3)
    draw.ellipse((574, 96, 626, 148), outline=(140, 82, 48), width=2)
    draw.polygon([(600, 92), (612, 122), (600, 152), (588, 122)], fill=(140, 82, 48))

    f_title = _pil_font("serif_bold", 34)
    f_sub = _pil_font("serif_italic", 20)
    f_h2 = _pil_font("serif_bold", 22)
    f_body = _pil_font("serif", 20)
    f_foot = _pil_font("serif_italic", 16)

    title = "THE ART OF MECHANICAL TYPESETTING"
    tb = draw.textbbox((0, 0), title, font=f_title)
    draw.text(((w - (tb[2] - tb[0])) // 2, 192), title, fill=sepia, font=f_title)
    sub = "Archival Edition  -  Volume IV, 1894"
    sb = draw.textbbox((0, 0), sub, font=f_sub)
    draw.text(((w - (sb[2] - sb[0])) // 2, 240), sub, fill=(84, 66, 48), font=f_sub)
    draw.line((92, 278, w - 92, 278), fill=rule_col, width=2)

    # Center vertical column divider rule
    draw.line((600, 306, 600, 1410), fill=(172, 154, 128), width=1)

    def _draw_wrapped_col(x0: int, y0: int, max_w: int, paragraphs: list[tuple[str, Any, int]]) -> None:
        y = y0
        for text, font, spacing in paragraphs:
            words = text.split()
            line = ""
            for wd in words:
                cand = f"{line} {wd}".strip()
                bb = draw.textbbox((0, 0), cand, font=font)
                if bb[2] - bb[0] <= max_w or not line:
                    line = cand
                else:
                    draw.text((x0, y), line, fill=sepia, font=font)
                    y += spacing
                    line = wd
            if line:
                draw.text((x0, y), line, fill=sepia, font=font)
                y += spacing
            y += 22

    left_col = [
        ("I. Historical Foundations", f_h2, 32),
        (
            (
                "In early nineteenth-century print houses, master compositors assembled "
                "each line of movable lead type by hand. Their craft demanded exact spacing "
                "between letters, consistent margins, and balanced line breaks across twin columns."
            ),
            f_body,
            30,
        ),
        (
            (
                "By 1894, automated casting machines could produce twenty-four lines per minute "
                "at 24.5pt display height while keeping the retail cost of a bound treatise "
                "near $3.50 for libraries and independent scholars."
            ),
            f_body,
            30,
        ),
        (
            (
                "Every surviving archival sheet carries subtle variations in paper fiber, "
                "ink density, and aged parchment tone that modern restoration pipelines must "
                "preserve faithfully during translation."
            ),
            f_body,
            30,
        ),
    ]
    right_col = [
        ("II. Columnar Balance", f_h2, 32),
        (
            (
                "Two-column layouts reduce horizontal eye travel and allow dense reference "
                "works to fit comfortably within standard folio dimensions. Preserving the "
                "central gutter prevents readers from losing their place."
            ),
            f_body,
            30,
        ),
        (
            (
                "When replacing historic text on scanned pages, harmonic background "
                "reconstruction avoids artificial flat patches by matching both local tonal "
                "gradients and subtle paper grain."
            ),
            f_body,
            30,
        ),
        (
            (
                "Careful typographic alignment guarantees that translated editions retain "
                "the calm dignity and visual authority of the original printed artifact."
            ),
            f_body,
            30,
        ),
    ]
    _draw_wrapped_col(96, 314, 468, left_col)
    _draw_wrapped_col(636, 314, 468, right_col)

    draw.line((92, 1444, w - 92, 1444), fill=rule_col, width=1)
    draw.text((96, 1464), "Archival Facsimile Series - Preserved Texture Benchmark", fill=(90, 74, 56), font=f_foot)
    draw.text((1062, 1464), "118", fill=sepia, font=f_body)

    im.save(str(out_path), format="PNG")
    return (medallion_box,)


def build_t2_dark_infographic_png(out_path: Path) -> tuple[tuple[int, int, int, int], ...]:
    """Tier 2: Dark-mode diagonal gradient infographic PNG with KPI cards & emblem."""
    w, h = 1200, 900
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    t = np.clip((xx / float(w - 1)) * 0.55 + (yy / float(h - 1)) * 0.45, 0.0, 1.0)
    c0 = np.array([13.0, 27.0, 42.0], dtype=np.float32)
    c1 = np.array([19.0, 64.0, 92.0], dtype=np.float32)
    arr = np.clip(c0 * (1.0 - t[..., None]) + c1 * t[..., None], 0, 255).astype(np.uint8)

    im = Image.fromarray(arr)
    draw = ImageDraw.Draw(im)

    # Invariant glowing geometric emblem top-right
    emblem_box = (980, 64, 1136, 220)
    draw.ellipse((996, 80, 1120, 204), fill=(22, 78, 110), outline=(56, 189, 248), width=4)
    draw.ellipse((1024, 108, 1092, 176), fill=(14, 165, 233))
    draw.polygon([(1058, 118), (1080, 162), (1036, 162)], fill=(255, 255, 255))

    f_title = _pil_font("sans_bold", 44)
    f_sub = _pil_font("sans", 22)
    f_num = _pil_font("sans_bold", 48)
    f_card_t = _pil_font("sans_bold", 22)
    f_card_b = _pil_font("sans", 17)
    f_foot = _pil_font("sans", 16)

    draw.text((70, 74), "GLOBAL CLOUD INFRASTRUCTURE 2025", fill=(248, 250, 252), font=f_title)
    draw.text((70, 134), "Quarterly Reliability and Cost Performance Report", fill=(125, 211, 252), font=f_sub)
    draw.line((70, 186, 920, 186), fill=(56, 189, 248), width=2)

    cards = [
        (70, "$4.8B", "Annual Revenue", "Enterprise cloud volume", (56, 189, 248)),
        (430, "+28.4%", "Year-over-Year Growth", "Fastest tier expansion", (52, 211, 153)),
        (790, "99.99%", "Platform Availability", "Zero unplanned outages", (251, 191, 36)),
    ]
    for cx0, big_num, heading, caption, accent in cards:
        draw.rounded_rectangle((cx0, 250, cx0 + 340, 560), radius=18, fill=(20, 41, 64), outline=(45, 92, 128), width=2)
        draw.rectangle((cx0 + 28, 280, cx0 + 96, 288), fill=accent)
        draw.text((cx0 + 28, 314), big_num, fill=accent, font=f_num)
        draw.text((cx0 + 28, 404), heading, fill=(241, 245, 249), font=f_card_t)
        draw.text((cx0 + 28, 444), caption, fill=(148, 163, 184), font=f_card_b)

    # Bottom insight panel
    draw.rounded_rectangle((70, 620, 1130, 810), radius=16, fill=(15, 34, 54), outline=(45, 92, 128), width=2)
    draw.text((104, 654), "Key Operational Highlights", fill=(248, 250, 252), font=f_card_t)
    draw.text((104, 696), "Regional edge caching reduced average inference latency across 14 deployment zones.", fill=(203, 213, 225), font=f_sub)
    draw.text((104, 742), "Source: FY2025 Cloud Operations Audit  |  Confidential Summary", fill=(125, 211, 252), font=f_foot)

    im.save(str(out_path), format="PNG")
    return (emblem_box,)


def build_t2_exact_row_textbox_docx(out_path: Path) -> None:
    """Tier 2: Synthetic DOCX with exact-trHeight fixed-layout table + DrawingML textbox."""
    import docx
    from docx.oxml import OxmlElement, parse_xml
    from docx.oxml.ns import nsdecls, qn

    doc = docx.Document()
    doc.add_heading("システム要件定義と画面仕様書 (2025)", level=1)
    doc.add_paragraph(
        "本書は申請画面における入力制御および固定幅テーブルのレイアウト要件を定義します。"
    )

    # Fixed-layout narrow table with exact trHeight rows
    table = doc.add_table(rows=4, cols=3)
    tblPr = table._tbl.tblPr
    tblLayout = OxmlElement("w:tblLayout")
    tblLayout.set(qn("w:type"), "fixed")
    tblPr.append(tblLayout)

    rows_data = [
        ("項目ID", "仕様説明", "金額/基準"),
        ("REQ-01", "申請者氏名および口座番号の形式検証を即時実行する", "¥120,000"),
        ("REQ-02", "添付書類のウイルス検査完了後に承認経路へ自動連携する", "99.9%"),
        ("REQ-03", "障害発生時は監査ログへ記録し管理者へ通知を送信する", "2025-10-01"),
    ]
    col_widths = (1600, 4200, 1800)
    for r_idx, row_vals in enumerate(rows_data):
        tr = table.rows[r_idx]._tr
        trPr = tr.get_or_add_trPr()
        trHeight = OxmlElement("w:trHeight")
        trHeight.set(qn("w:val"), "340")
        trHeight.set(qn("w:hRule"), "exact")
        trPr.append(trHeight)
        for c_idx, val in enumerate(row_vals):
            cell = table.rows[r_idx].cells[c_idx]
            tcPr = cell._tc.get_or_add_tcPr()
            tcW = OxmlElement("w:tcW")
            tcW.set(qn("w:w"), str(col_widths[c_idx]))
            tcW.set(qn("w:type"), "dxa")
            tcPr.append(tcW)
            cell.text = val

    # DrawingML textbox (<wps:txbx>) inside a paragraph run
    p_tb = doc.add_paragraph()
    run = p_tb.add_run()
    drawing_xml = f"""
    <w:drawing {nsdecls("w", "wp", "a")}
               xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape">
      <wp:inline distT="0" distB="0" distL="0" distR="0">
        <wp:extent cx="3400000" cy="1150000"/>
        <wp:docPr id="101" name="CalloutBox1"/>
        <a:graphic>
          <a:graphicData uri="http://schemas.microsoft.com/office/word/2010/wordprocessingShape">
            <wps:wsp>
              <wps:cNvSpPr txBox="1"/>
              <wps:spPr>
                <a:xfrm><a:off x="0" y="0"/><a:ext cx="3400000" cy="1150000"/></a:xfrm>
                <a:prstGeom prst="rect"><a:avLst/></a:prstGeom>
                <a:solidFill><a:srgbClr val="F1F5F9"/></a:solidFill>
              </wps:spPr>
              <wps:txbx>
                <w:txbxContent>
                  <w:p>
                    <w:r>
                      <w:rPr><w:b/><w:sz w:val="22"/></w:rPr>
                      <w:t>重要注記: 2025-10-01 以降の提出データには電子署名および承認番号の付与が必須となります。</w:t>
                    </w:r>
                  </w:p>
                </w:txbxContent>
              </wps:txbx>
              <wps:bodyPr wrap="square" lIns="91440" tIns="45720" rIns="91440" bIns="45720"/>
            </wps:wsp>
          </a:graphicData>
        </a:graphic>
      </wp:inline>
    </w:drawing>
    """
    run._r.append(parse_xml(drawing_xml))
    doc.save(str(out_path))


def build_t2_group_table_cards_pptx(out_path: Path) -> None:
    """Tier 2: Synthetic PPTX with <a:tbl>, <p:grpSp> scaled group, and 3 sibling card-row shapes."""
    import pptx
    from lxml import etree
    from pptx.dml.color import RGBColor
    from pptx.util import Inches, Pt

    prs = pptx.Presentation()
    prs.slide_width = Inches(10)
    prs.slide_height = Inches(5.625)
    blank = prs.slide_layouts[6]

    # Slide 1: Financial Table (<a:tbl>)
    s1 = prs.slides.add_slide(blank)
    tbox1 = s1.shapes.add_textbox(Inches(0.5), Inches(0.3), Inches(9.0), Inches(0.6))
    tf1 = tbox1.text_frame
    p1 = tf1.paragraphs[0]
    p1.text = "2025年度 四半期業績サマリー"
    p1.font.size = Pt(24)
    p1.font.bold = True

    tbl_shape = s1.shapes.add_table(4, 4, Inches(0.5), Inches(1.2), Inches(9.0), Inches(3.2))
    tbl = tbl_shape.table
    table_data = [
        ("事業部門", "売上高", "前年比", "達成率"),
        ("クラウド基盤サービス", "¥4,250M", "+14.2%", "98.5%"),
        ("法人向け業務アプリケーション", "¥3,180M", "+9.8%", "101.2%"),
        ("セキュリティ運用監視", "¥1,640M", "+22.4%", "104.0%"),
    ]
    for r, row in enumerate(table_data):
        for c, val in enumerate(row):
            cell = tbl.cell(r, c)
            cell.text = val
            for para in cell.text_frame.paragraphs:
                para.font.size = Pt(14)
                if r == 0:
                    para.font.bold = True

    # Slide 2: 3 Aligned Sibling Card-Row Shapes + Scaled <p:grpSp>
    s2 = prs.slides.add_slide(blank)
    tbox2 = s2.shapes.add_textbox(Inches(0.5), Inches(0.25), Inches(9.0), Inches(0.55))
    p2 = tbox2.text_frame.paragraphs[0]
    p2.text = "プラットフォームアーキテクチャ構成"
    p2.font.size = Pt(22)
    p2.font.bold = True

    card_texts = [
        "認証基盤: 企業ディレクトリとSAML連携し単一サインオンを実現します。",
        "処理基盤: 分散キューにより大量文書の並列変換と自動再試行を安全に制御します。",
        "監査基盤: 全操作履歴と整合性証明を改ざん耐性ストレージへ長期保存します。",
    ]
    for idx, txt in enumerate(card_texts):
        left = Inches(0.5 + idx * 3.1)
        box = s2.shapes.add_shape(1, left, Inches(1.0), Inches(2.85), Inches(1.65))
        box.fill.solid()
        box.fill.fore_color.rgb = RGBColor(241, 245, 249)
        box.line.color.rgb = RGBColor(30, 64, 175)
        tf = box.text_frame
        tf.word_wrap = True
        cp = tf.paragraphs[0]
        cp.text = txt
        cp.font.size = Pt(14)
        cp.font.color.rgb = RGBColor(15, 23, 42)

    # Scaled <p:grpSp> where ext != chExt (1.35x X, 1.20x Y)
    grp_xml = """
    <p:grpSp xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"
             xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">
      <p:nvGrpSpPr>
        <p:cNvPr id="900" name="ArchGroup"/>
        <p:cNvGrpSpPr/>
        <p:nvPr/>
      </p:nvGrpSpPr>
      <p:grpSpPr>
        <a:xfrm>
          <a:off x="457200" y="2850000"/>
          <a:ext cx="8100000" cy="1800000"/>
          <a:chOff x="0" y="0"/>
          <a:chExt cx="6000000" cy="1500000"/>
        </a:xfrm>
      </p:grpSpPr>
      <p:sp>
        <p:nvSpPr>
          <p:cNvPr id="901" name="GrpNodeA"/>
          <p:cNvSpPr/>
          <p:nvPr/>
        </p:nvSpPr>
        <p:spPr>
          <a:xfrm><a:off x="0" y="150000"/><a:ext cx="2700000" cy="1100000"/></a:xfrm>
          <a:prstGeom prst="roundRect"><a:avLst/></a:prstGeom>
          <a:solidFill><a:srgbClr val="DBEAFE"/></a:solidFill>
        </p:spPr>
        <p:txBody>
          <a:bodyPr wrap="square"/>
          <a:lstStyle/>
          <a:p><a:r><a:rPr lang="ja-JP" sz="1300"/><a:t>入力ゲートウェイ (TLS 1.3)</a:t></a:r></a:p>
        </p:txBody>
      </p:sp>
      <p:sp>
        <p:nvSpPr>
          <p:cNvPr id="902" name="GrpNodeB"/>
          <p:cNvSpPr/>
          <p:nvPr/>
        </p:nvSpPr>
        <p:spPr>
          <a:xfrm><a:off x="3100000" y="150000"/><a:ext cx="2700000" cy="1100000"/></a:xfrm>
          <a:prstGeom prst="roundRect"><a:avLst/></a:prstGeom>
          <a:solidFill><a:srgbClr val="DCFCE7"/></a:solidFill>
        </p:spPr>
        <p:txBody>
          <a:bodyPr wrap="square"/>
          <a:lstStyle/>
          <a:p><a:r><a:rPr lang="ja-JP" sz="1300"/><a:t>品質検証エンジン (SLA 99.9%)</a:t></a:r></a:p>
        </p:txBody>
      </p:sp>
    </p:grpSp>
    """
    s2.shapes._spTree.append(etree.fromstring(grp_xml))
    prs.save(str(out_path))


def build_t2_fixed_layout_cjk_epub(out_path: Path) -> None:
    """Tier 2: Fixed-layout EPUB 3.0 with CJK-only CSS font stack + inline <svg> diagram."""
    container = """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="EPUB/package.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>"""
    opf = """<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" xmlns:dc="http://purl.org/dc/elements/1.1/"
         prefix="rendition: http://www.idpf.org/vocab/rendition/#"
         version="3.0" unique-identifier="fxl-id">
  <metadata>
    <dc:identifier id="fxl-id">urn:uuid:aaaa1111-bbbb-2222-cccc-333333333333</dc:identifier>
    <dc:title>固定レイアウト技術資料 2025</dc:title>
    <dc:language>ja</dc:language>
    <meta property="dcterms:modified">2025-11-15T00:00:00Z</meta>
    <meta property="rendition:layout">pre-paginated</meta>
    <meta property="rendition:orientation">portrait</meta>
  </metadata>
  <manifest>
    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
    <item id="css" href="styles/fxl.css" media-type="text/css"/>
    <item id="p1" href="text/page1.xhtml" media-type="application/xhtml+xml" properties="svg"/>
  </manifest>
  <spine>
    <itemref idref="p1"/>
  </spine>
</package>"""
    nav = """<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="ja">
<head><title>目次</title></head>
<body>
  <nav epub:type="toc">
    <ol><li><a href="text/page1.xhtml">第1頁 構成図と仕様</a></li></ol>
  </nav>
</body>
</html>"""
    css = """html, body {
  width: 800px;
  height: 1100px;
  margin: 0;
  padding: 24px;
  font-family: "Hiragino Mincho ProN", "Yu Mincho", "MS Mincho";
  box-sizing: border-box;
}
.panel { width: 720px; border: 1px solid #cbd5e1; padding: 16px; }
"""
    p1 = """<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" lang="ja">
<head>
  <title>第1頁 構成図と仕様</title>
  <meta name="viewport" content="width=800, height=1100"/>
  <link rel="stylesheet" type="text/css" href="../styles/fxl.css"/>
</head>
<body>
  <div class="panel">
    <h1>固定レイアウト電子書籍の組版検証</h1>
    <p>本ページは <strong>800x1100</strong> の固定ビューポート上で CJK フォント指定とインライン図表の翻訳品質を評価します。</p>
    <p>検証コマンドは <code>pipeline.run("fxl_2025")</code> を使用し、稼働率 99.9% を達成します。</p>
    <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 640 180" width="640" height="180">
      <rect x="20" y="40" width="170" height="80" rx="8" fill="#e0f2fe" stroke="#0369a1" stroke-width="2"/>
      <text x="105" y="85" text-anchor="middle" font-size="14" fill="#0c4a6e">原本解析</text>
      <line x1="190" y1="80" x2="235" y2="80" stroke="#334155" stroke-width="2"/>
      <rect x="235" y="40" width="170" height="80" rx="8" fill="#fef3c7" stroke="#b45309" stroke-width="2"/>
      <text x="320" y="85" text-anchor="middle" font-size="14" fill="#78350f">並列翻訳</text>
      <line x1="405" y1="80" x2="450" y2="80" stroke="#334155" stroke-width="2"/>
      <rect x="450" y="40" width="170" height="80" rx="8" fill="#dcfce7" stroke="#15803d" stroke-width="2"/>
      <text x="535" y="85" text-anchor="middle" font-size="14" fill="#14532d">組版検査</text>
    </svg>
    <math xmlns="http://www.w3.org/1998/Math/MathML"><mrow><mi>E</mi><mo>=</mo><mi>m</mi><msup><mi>c</mi><mn>2</mn></msup></mrow></math>
  </div>
</body>
</html>"""
    _write_ocf_epub(
        out_path,
        [
            ("META-INF/container.xml", container),
            ("EPUB/package.opf", opf),
            ("EPUB/nav.xhtml", nav),
            ("EPUB/styles/fxl.css", css),
            ("EPUB/text/page1.xhtml", p1),
        ],
    )


def build_t3_domain_modeling_p49_51_pdf(out_path: Path) -> None:
    """Tier 3: 3-page faithful synthetic English equivalent of Domain Modeling Made Functional pp. 49-51.

    Covers:
    - Indented sibling dialogue paragraphs (`You:` / `Ollie:`) for vertical sibling harmonization
    - Inline monospace code (`WidgetCode`, `GizmoCode`)
    - Dotted hyperlink underlines + link annotations
    - Curved Bézier ovals & dashed arrow boxes workflow diagram on page 3
    """
    import pymupdf

    doc = pymupdf.open()

    # ── Page 1 (p.49) ────────────────────────────────────────────────────────
    p1 = doc.new_page(width=540, height=648)
    f1, fobj1 = _register_pdf_fonts(p1)
    p1.insert_text((248, 36), "Digging Deeper into the Order-Taking Workflow  •  37", fontname=f1["sans"], fontsize=8.0, color=(0.20, 0.20, 0.26))

    p1.insert_textbox(
        pymupdf.Rect(108, 56, 456, 98),
        'First, Ollie checks the format of the code - does it start with a "W" or a "G", and so on. From a programming point of view, this is purely a syntactic check.',
        fontname=f1["serif"],
        fontsize=9.5,
        lineheight=1.32,
        color=(0.0, 0.0, 0.0),
    )
    p1.insert_textbox(
        pymupdf.Rect(108, 102, 456, 144),
        "Next, Ollie checks whether the code actually exists in the product catalog. In Ollie's case, this is done by looking up the code in a printed catalog book.",
        fontname=f1["serif"],
        fontsize=9.5,
        lineheight=1.32,
        color=(0.0, 0.0, 0.0),
    )

    # Sibling dialogue paragraphs (identical font size 9.0pt, x=108pt)
    dialogues_p1 = [
        (152, 190, 'You: "I have a slightly silly question. Suppose someone in the product team could answer all your catalog questions immediately over the phone. Would you still want your own copy?"'),
        (196, 246, 'Ollie: "What if they are busy? Or what if the phone line goes down? The issue is not really about speed, it is about autonomy and owning our own workflow."'),
    ]
    for y0, y1, txt in dialogues_p1:
        p1.insert_textbox(pymupdf.Rect(108, y0, 456, y1), txt, fontname=f1["serif"], fontsize=9.0, lineheight=1.3, color=(0.0, 0.0, 0.0))

    # Narrative paragraph with dotted hyperlink underline
    p1.insert_textbox(
        pymupdf.Rect(90, 256, 456, 286),
        "So this is really about dependency management rather than performance. We discussed the importance of decoupled teams earlier (see",
        fontname=f1["serif"],
        fontsize=9.5,
        lineheight=1.3,
        color=(0.0, 0.0, 0.0),
    )
    link_txt = "Getting the Contexts Right, on page 19"
    p1.insert_text((90, 294), link_txt, fontname=f1["serif_italic"], fontsize=9.5, color=(0.12, 0.22, 0.56))
    link_w = _measure_font_w(fobj1, "serif_italic", link_txt, 9.5)
    # Dotted vector underline directly beneath hyperlink span
    sh1 = p1.new_shape()
    sh1.draw_line(pymupdf.Point(90, 297.0), pymupdf.Point(90 + link_w, 297.0))
    sh1.finish(color=(0.12, 0.22, 0.56), width=0.7, dashes="[1.5 1.5]")
    sh1.commit()
    p1.insert_link({"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(90, 284, 90 + link_w, 298), "uri": "https://pragprog.com/titles/swdddf#contexts"})
    p1.insert_text((90 + link_w + 2.0, 294), "). Either way, teams must stay independent.", fontname=f1["serif"], fontsize=9.5, color=(0.0, 0.0, 0.0))

    # More short sibling dialogue turns (must stay harmonized!)
    short_turns = [
        (316, 'You: "Okay, assuming all product codes are valid - what comes next?"'),
        (336, 'Ollie: "I check the order quantities."'),
        (356, 'You: "Are quantities integers or floating-point numbers?"'),
        (376, 'Ollie: "Floating-point? Like floating on water?"'),
        (396, 'You: "Sorry, let me rephrase: can someone order 2.5 units, or only whole numbers?"'),
    ]
    for y0, txt in short_turns:
        p1.insert_textbox(pymupdf.Rect(108, y0, 456, y0 + 28), txt, fontname=f1["serif"], fontsize=9.0, lineheight=1.28, color=(0.0, 0.0, 0.0))

    # Inline monospace code reference
    code_runs = [
        ("Each product code maps cleanly to ", "serif", 9.5, (0.0, 0.0, 0.0)),
        ("WidgetCode", "mono", 8.8, (0.1, 0.1, 0.1)),
        (" or ", "serif", 9.5, (0.0, 0.0, 0.0)),
        ("GizmoCode", "mono", 8.8, (0.1, 0.1, 0.1)),
        (" identifiers.", "serif", 9.5, (0.0, 0.0, 0.0)),
    ]
    cx_p1 = 90.0
    for txt, fkey, sz, col in code_runs:
        p1.insert_text((cx_p1, 444), txt, fontname=f1[fkey], fontsize=sz, color=col)
        cx_p1 += _measure_font_w(fobj1, fkey, txt, sz) + 0.5

    # ── Page 2 (p.50) ────────────────────────────────────────────────────────
    p2 = doc.new_page(width=540, height=648)
    f2, _ = _register_pdf_fonts(p2)
    p2.insert_text((290, 36), "Chapter 2. Understanding the Domain  •  38", fontname=f2["sans"], fontsize=8.0, color=(0.20, 0.20, 0.26))

    p2_blocks = [
        (108, 56, 86, 9.0, 'Ollie: "It depends on the product. Widgets are sold by the unit, whereas Gizmos are sold by the kilogram."'),
        (90, 96, 114, 9.5, "You quickly jot down a few notes in your notebook."),
        (108, 122, 152, 9.0, 'You: "All right, suppose the product codes and order quantities are valid - what happens next?"'),
        (108, 160, 212, 9.0, 'Ollie: "Next, I write the price for each order line and sum them to calculate the total invoice amount. Once priced, I send an acknowledgment letter to the customer and forward the form to shipping."'),
        (108, 220, 260, 9.0, 'You: "One final question. With all these order forms on your desk, do you ever mix up unvalidated forms with priced ones?"'),
        (108, 268, 308, 9.0, 'Ollie: "Never. Every time I complete a step, I stamp the form clearly so each workflow state is immediately unmistakable."'),
    ]
    for x0, y0, y1, sz, txt in p2_blocks:
        p2.insert_textbox(pymupdf.Rect(x0, y0, 456, y1), txt, fontname=f2["serif"], fontsize=sz, lineheight=1.3, color=(0.0, 0.0, 0.0))

    # Bold blue section heading
    p2.insert_text((90, 344), "Representing Complexity in Our Domain Model", fontname=f2["sans_bold"], fontsize=14.5, color=(0.16, 0.16, 0.55))
    p2.insert_textbox(
        pymupdf.Rect(90, 358, 456, 444),
        (
            "As we dig deeper into this workflow, our domain model becomes richer and more precise. "
            "Spending time clarifying constraints up front prevents subtle billing bugs later. "
            "Complete source examples are published at https://pragprog.com/titles/swdddf for review."
        ),
        fontname=f2["serif"],
        fontsize=9.5,
        lineheight=1.35,
        color=(0.0, 0.0, 0.0),
    )

    # ── Page 3 (p.51) — Curved Bézier Ovals & Dashed Arrow Boxes Diagram ─────
    p3 = doc.new_page(width=540, height=648)
    f3, _ = _register_pdf_fonts(p3)
    p3.insert_text((242, 36), "Representing Complexity in Our Domain Model  •  39", fontname=f3["sans"], fontsize=8.0, color=(0.20, 0.20, 0.26))

    sh3 = p3.new_shape()
    # Curved Bézier ovals (generous vertical clearance so source labels have 0 collisions)
    ov_mail = pymupdf.Rect(150, 50, 270, 96)
    ov_addr = pymupdf.Rect(262, 120, 412, 168)
    ov_cat = pymupdf.Rect(262, 182, 412, 228)
    ov_ack = pymupdf.Rect(62, 294, 212, 340)
    for ov in (ov_mail, ov_addr, ov_cat, ov_ack):
        _draw_bezier_oval(sh3, ov, color=(0.15, 0.18, 0.25), fill=(0.96, 0.97, 0.99), width=1.2)

    # Document boxes (solid thin border)
    doc_unval = pymupdf.Rect(78, 102, 196, 134)
    doc_val = pymupdf.Rect(78, 192, 196, 222)
    doc_priced = pymupdf.Rect(78, 250, 196, 280)
    for r in (doc_unval, doc_val, doc_priced):
        sh3.draw_rect(r)
        sh3.finish(color=(0.15, 0.18, 0.25), fill=(1.0, 1.0, 1.0), width=1.0)

    # Dashed process arrow boxes (grey fill + dashed outline, like Page 51)
    bx_val = pymupdf.Rect(88, 148, 186, 178)
    bx_price = pymupdf.Rect(88, 224, 186, 246)
    bx_ship = pymupdf.Rect(232, 264, 388, 304)
    for r in (bx_val, bx_price, bx_ship):
        sh3.draw_rect(r)
        sh3.finish(color=(0.1, 0.1, 0.1), fill=(0.86, 0.86, 0.88), width=1.0, dashes="[5 2]")

    # Curved Bézier arrows connecting diagram nodes
    _draw_curved_arrow(sh3, (152, 74), (140, 78), (138, 88), (138, 101))
    _draw_curved_arrow(sh3, (137, 134), (137, 139), (137, 143), (137, 148))
    _draw_curved_arrow(sh3, (262, 144), (236, 146), (214, 158), (187, 162))
    _draw_curved_arrow(sh3, (262, 202), (232, 196), (208, 180), (187, 170))
    _draw_curved_arrow(sh3, (137, 178), (137, 183), (137, 187), (137, 192))
    _draw_curved_arrow(sh3, (137, 222), (137, 223), (137, 223), (137, 224))
    _draw_curved_arrow(sh3, (137, 246), (137, 247), (137, 248), (137, 250))
    _draw_curved_arrow(sh3, (196, 268), (210, 272), (220, 278), (231, 282))
    _draw_curved_arrow(sh3, (137, 280), (137, 285), (137, 289), (137, 294))
    sh3.commit()

    # Labels inside diagram shapes (ovals get extra inset to clear cubic Bézier curvature)
    diagram_labels = [
        (ov_mail, "Unsorted Mail", 8.5, True),
        (doc_unval, "Unvalidated Order Form", 8.3, False),
        (bx_val, "Validate", 8.5, False),
        (ov_addr, "Address Verification\nService", 8.0, True),
        (ov_cat, "Product Catalog", 8.3, True),
        (doc_val, "Validated Order", 8.3, False),
        (bx_price, "Price", 8.2, False),
        (doc_priced, "Priced Order", 8.3, False),
        (bx_ship, "Send to Shipping / Billing", 8.2, False),
        (ov_ack, "Send\nAcknowledgment", 8.0, True),
    ]
    for rect, label, sz, is_oval in diagram_labels:
        pad_x = 18 if is_oval else 6
        pad_y = 12 if is_oval else 3
        pad_r = pymupdf.Rect(rect.x0 + pad_x, rect.y0 + pad_y, rect.x1 - pad_x, rect.y1 - pad_y)
        p3.insert_textbox(pad_r, label, fontname=f3["sans"], fontsize=sz, align=1, lineheight=1.15, color=(0.08, 0.08, 0.12))

    # Prose + Bold Subheading + Monospace Code Block
    p3.insert_textbox(
        pymupdf.Rect(90, 344, 456, 372),
        "This diagram captures the high-level pipeline, but let us refine our design to encode domain constraints explicitly.",
        fontname=f3["serif"],
        fontsize=9.5,
        lineheight=1.3,
        color=(0.0, 0.0, 0.0),
    )
    p3.insert_text((90, 392), "Representing Constraints", fontname=f3["sans_bold"], fontsize=12.5, color=(0.16, 0.16, 0.55))
    p3.insert_textbox(
        pymupdf.Rect(90, 402, 456, 434),
        "We start with the most primitive values first: product codes and quantities, which carry strict validation rules.",
        fontname=f3["serif"],
        fontsize=9.5,
        lineheight=1.3,
        color=(0.0, 0.0, 0.0),
    )

    code_lines = [
        "context: Order-Taking",
        'data WidgetCode = string starting with "W" then 4 digits',
        'data GizmoCode = string starting with "G" then 3 digits',
        "data ProductCode = WidgetCode OR GizmoCode",
    ]
    cy = 450.0
    for cl in code_lines:
        p3.insert_text((90, cy), cl, fontname=f3["mono"], fontsize=8.0, color=(0.05, 0.05, 0.08))
        cy += 12.5

    p3.insert_textbox(
        pymupdf.Rect(90, 506, 456, 566),
        (
            "In the definition above, the terms Ollie uses in daily conversation (such as "
            "WidgetCode and GizmoCode) become first-class types in our ubiquitous language "
            "so business rules remain transparent to both engineers and stakeholders."
        ),
        fontname=f3["serif"],
        fontsize=9.5,
        lineheight=1.32,
        color=(0.0, 0.0, 0.0),
    )

    doc.set_metadata({"title": "Domain Modeling Made Functional - Excerpt", "subject": "Software Architecture"})
    doc.subset_fonts()
    doc.save(str(out_path), garbage=3, deflate=True)
    doc.close()


def _image_pixel_sha256(img_bytes: bytes) -> str:
    """Compute SHA-256 over decoded RGB pixel array + shape (compression-agnostic, bit-exact on pixels)."""
    arr = np.asarray(Image.open(io.BytesIO(img_bytes)).convert("RGB"), dtype=np.uint8)
    h = hashlib.sha256()
    h.update(f"{arr.shape[0]}x{arr.shape[1]}x{arr.shape[2]}:".encode("ascii"))
    h.update(arr.tobytes())
    return h.hexdigest()


def build_t3_hybrid_nightmare_pdf(out_path: Path) -> str:
    """Tier 3: 2-page Hybrid Nightmare PDF.

    Page 1 combines:
    - Rotated 90-deg margin tab
    - 2-column rich prose with bold, italic, mono, superscript, red accents (`Why`/`Who`/`What`/`Where`)
    - Bare URL (`example.org/reports/2025`) & exact currency/dates (`$12,450.75m`, `+18.4%`, `2025-11-30`)
    - Dense 4-column financial table with stroked rules
    - Curved Bézier oval diagram
    - Embedded text-bearing raster bar chart PNG (MUST be translated!)
    - Embedded smooth photographic panel PNG (MUST stay 100% bit-exact!)

    Page 2:
    - Full-page scanned document image (zero text layer)

    Returns:
        SHA-256 hex digest of the embedded smooth photographic panel stream.
    """
    import pymupdf

    doc = pymupdf.open()

    # ── Page 1: Hybrid Digital + Diagram + Raster Chart + Smooth Photo ───────
    p1 = doc.new_page(width=612, height=792)
    f, _fobj = _register_pdf_fonts(p1)

    # Left rotated 90-degree margin tab
    sh = p1.new_shape()
    sh.draw_rect(pymupdf.Rect(0, 0, 34, 792))
    sh.finish(color=None, fill=(0.48, 0.08, 0.16))
    sh.commit()
    p1.insert_text((22, 540), "CONFIDENTIAL - FY2025 ANNUAL REVIEW", fontname=f["sans_bold"], fontsize=9.5, rotate=90, color=(1.0, 1.0, 1.0))

    # Header Banner
    p1.insert_text((52, 48), "2025", fontname=f["sans_bold"], fontsize=24.0, color=(0.76, 0.0, 0.0))
    p1.insert_text((118, 48), "Integrated Financial & Technical Outlook", fontname=f["sans_bold"], fontsize=18.0, color=(0.08, 0.14, 0.26))
    sh_hr = p1.new_shape()
    sh_hr.draw_line(pymupdf.Point(52, 58), pymupdf.Point(576, 58))
    sh_hr.finish(color=(0.76, 0.0, 0.0), width=1.4)
    sh_hr.commit()

    # 2-column rich prose with inline red accents, bold, italic, mono, superscript
    # Left column (x=52..304)
    p1.insert_text((52, 80), "Why", fontname=f["sans_bold"], fontsize=10.0, color=(0.76, 0.0, 0.0))
    p1.insert_text((76, 80), " resilient publishing matters in 2025:", fontname=f["sans_bold"], fontsize=10.0, color=(0.1, 0.1, 0.14))
    p1.insert_textbox(
        pymupdf.Rect(52, 86, 304, 148),
        (
            "Operating revenue reached $12,450.75m as of 2025-11-30, marking a +18.4% "
            "expansion across global digital editions."
        ),
        fontname=f["serif"],
        fontsize=9.5,
        lineheight=1.32,
        color=(0.1, 0.1, 0.12),
    )
    p1.insert_text((52, 158), "Who", fontname=f["sans_bold"], fontsize=10.0, color=(0.76, 0.0, 0.0))
    p1.insert_text((78, 158), " benefits: ", fontname=f["sans"], fontsize=9.5, color=(0.1, 0.1, 0.12))
    p1.insert_text((124, 158), "editorial teams", fontname=f["serif_italic"], fontsize=9.5, color=(0.1, 0.1, 0.12))
    p1.insert_text((196, 158), " using ", fontname=f["serif"], fontsize=9.5, color=(0.1, 0.1, 0.12))
    p1.insert_text((228, 158), "publish_v2", fontname=f["mono"], fontsize=8.5, color=(0.15, 0.25, 0.45))
    p1.insert_text((284, 153), "1", fontname=f["sans"], fontsize=6.5, color=(0.76, 0.0, 0.0))

    # Right column (x=324..576)
    p1.insert_text((324, 80), "What", fontname=f["sans_bold"], fontsize=10.0, color=(0.76, 0.0, 0.0))
    p1.insert_text((352, 80), " changed in our architecture:", fontname=f["sans_bold"], fontsize=10.0, color=(0.1, 0.1, 0.14))
    p1.insert_textbox(
        pymupdf.Rect(324, 86, 576, 148),
        (
            "Unified typography, zero vector collisions, and strict photographic preservation "
            "keep annual disclosures crisp across every language."
        ),
        fontname=f["serif"],
        fontsize=9.5,
        lineheight=1.32,
        color=(0.1, 0.1, 0.12),
    )
    p1.insert_text((324, 158), "Where", fontname=f["sans_bold"], fontsize=10.0, color=(0.76, 0.0, 0.0))
    p1.insert_text((358, 158), " to verify: example.org/reports/2025", fontname=f["sans"], fontsize=9.2, color=(0.1, 0.24, 0.56))

    # Dense 4-column financial table (y=186..308) with stroked grid lines
    tbl_x = [52.0, 224.0, 342.0, 460.0, 576.0]
    tbl_y = [186.0, 212.0, 244.0, 276.0, 308.0]
    sh_t = p1.new_shape()
    sh_t.draw_rect(pymupdf.Rect(tbl_x[0], tbl_y[0], tbl_x[-1], tbl_y[1]))
    sh_t.finish(color=None, fill=(0.92, 0.94, 0.97))
    for yv in tbl_y:
        sh_t.draw_line(pymupdf.Point(tbl_x[0], yv), pymupdf.Point(tbl_x[-1], yv))
    for xv in tbl_x:
        sh_t.draw_line(pymupdf.Point(xv, tbl_y[0]), pymupdf.Point(xv, tbl_y[-1]))
    sh_t.finish(color=(0.45, 0.50, 0.58), width=0.8)
    sh_t.commit()

    fin_rows = [
        ("Business Segment", "FY2024 ($m)", "FY2025 ($m)", "YoY Delta"),
        ("Enterprise Publishing", "$4,820.00m", "$5,710.25m", "+18.5%"),
        ("Cloud Localization", "$3,940.50m", "$4,690.50m", "+19.0%"),
        ("Managed Compliance", "$1,745.00m", "$2,050.00m", "+17.5%"),
    ]
    for r_i, row in enumerate(fin_rows):
        fn_use = f["sans_bold"] if r_i == 0 else f["sans"]
        for c_i, val in enumerate(row):
            cell_r = pymupdf.Rect(tbl_x[c_i] + 5, tbl_y[r_i] + 6, tbl_x[c_i + 1] - 5, tbl_y[r_i + 1] - 4)
            p1.insert_textbox(cell_r, val, fontname=fn_use, fontsize=8.8, align=0 if c_i == 0 else 2, color=(0.08, 0.10, 0.14))

    # Left mid-panel: Curved Bézier oval diagram (x=52..294, y=334..512)
    sh_d = p1.new_shape()
    ov1 = pymupdf.Rect(60, 354, 174, 412)
    ov2 = pymupdf.Rect(172, 438, 288, 496)
    _draw_bezier_oval(sh_d, ov1, color=(0.12, 0.30, 0.55), fill=(0.93, 0.96, 1.0), width=1.2)
    _draw_bezier_oval(sh_d, ov2, color=(0.12, 0.45, 0.32), fill=(0.92, 0.99, 0.95), width=1.2)
    _draw_curved_arrow(sh_d, (174, 384), (218, 384), (230, 412), (230, 436), color=(0.2, 0.24, 0.3))
    sh_d.commit()
    p1.insert_textbox(pymupdf.Rect(ov1.x0 + 8, ov1.y0 + 14, ov1.x1 - 8, ov1.y1 - 8), "Data Ingestion", fontname=f["sans_bold"], fontsize=9.0, align=1, color=(0.10, 0.22, 0.42))
    p1.insert_textbox(pymupdf.Rect(ov2.x0 + 8, ov2.y0 + 14, ov2.x1 - 8, ov2.y1 - 8), "Risk Engine", fontname=f["sans_bold"], fontsize=9.0, align=1, color=(0.08, 0.34, 0.22))

    # Right mid-panel: Embedded text-bearing raster bar chart PNG (x=312..576, y=334..512)
    chart_bytes = generate_text_bearing_chart_png(560, 340)
    p1.insert_image(pymupdf.Rect(312, 334, 576, 512), stream=chart_bytes)

    # Bottom panel: Embedded smooth photographic panel (MUST STAY BIT-EXACT!)
    photo_arr = generate_smooth_photo_array(640, 210, seed=77)
    photo_buf = io.BytesIO()
    Image.fromarray(photo_arr).save(photo_buf, format="PNG")
    photo_bytes = photo_buf.getvalue()
    photo_sha256 = _image_pixel_sha256(photo_bytes)
    p1.insert_image(pymupdf.Rect(52, 540, 576, 712), stream=photo_bytes)
    p1.insert_text((52, 728), "Figure 2. Regional datacenter sunset vista (photographic plate - invariant asset).", fontname=f["serif_italic"], fontsize=8.2, color=(0.35, 0.38, 0.42))

    # ── Page 2: Full-Page Scanned Image (ZERO PDF text layer) ────────────────
    scan_w, scan_h = 1224, 1584
    rng = np.random.default_rng(9001)
    paper = np.full((scan_h, scan_w, 3), [245, 241, 232], dtype=np.float32)
    paper += rng.normal(0.0, 3.8, size=(scan_h, scan_w, 1))
    scan_im = Image.fromarray(np.clip(paper, 0, 255).astype(np.uint8))
    sdraw = ImageDraw.Draw(scan_im)
    sf_h1 = _pil_font("serif_bold", 40)
    sf_body = _pil_font("serif", 26)
    sf_bold = _pil_font("serif_bold", 26)
    sdraw.rectangle((72, 72, scan_w - 72, scan_h - 72), outline=(140, 130, 118), width=3)
    sdraw.text((120, 140), "APPENDIX A: AUDIT CERTIFICATION 2025", fill=(28, 28, 34), font=sf_h1)
    sdraw.line((120, 200, scan_w - 120, 200), fill=(120, 40, 40), width=3)
    scan_lines = [
        "This scanned certification confirms that consolidated revenue figures",
        "totaling $12,450.75m for the period ended 2025-11-30 have been",
        "independently verified without material discrepancy.",
        "",
        "All photographic exhibits and archived charts remain preserved in",
        "compliance with international publishing governance standards.",
    ]
    sy = 260
    for ln in scan_lines:
        if ln:
            sdraw.text((120, sy), ln, fill=(32, 32, 38), font=sf_body)
        sy += 44
    sdraw.rounded_rectangle((120, 620, 1104, 760), radius=12, fill=(235, 230, 218), outline=(110, 96, 84), width=2)
    sdraw.text((156, 668), "Certified Total: $12,450.75m  |  Growth: +18.4%", fill=(22, 36, 58), font=sf_bold)

    scan_buf = io.BytesIO()
    scan_im.save(scan_buf, format="PNG")
    p2 = doc.new_page(width=612, height=792)
    p2.insert_image(p2.rect, stream=scan_buf.getvalue())

    doc.set_metadata({"title": "Hybrid Nightmare Financial Report 2025", "subject": "Annual Review"})
    doc.subset_fonts()
    doc.save(str(out_path), garbage=3, deflate=True)
    doc.close()
    return photo_sha256


def build_t3_magazine_poster_png(out_path: Path) -> tuple[tuple[int, int, int, int], ...]:
    """Tier 3: Ultra-complex Magazine/Poster PNG (diagonal gradient + photo inset + outlined/shadowed title + 2-col body + bordered callout table)."""
    w, h = 1400, 1800
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    t = np.clip((xx / float(w - 1)) * 0.45 + (yy / float(h - 1)) * 0.55, 0.0, 1.0)
    c0 = np.array([62.0, 16.0, 34.0], dtype=np.float32)
    c1 = np.array([27.0, 42.0, 72.0], dtype=np.float32)
    c2 = np.array([30.0, 34.0, 42.0], dtype=np.float32)
    half = t >= 0.5
    s1 = np.clip(t * 2.0, 0.0, 1.0)[..., None]
    s2 = np.clip((t - 0.5) * 2.0, 0.0, 1.0)[..., None]
    bg = np.where(half[..., None], c1 * (1.0 - s2) + c2 * s2, c0 * (1.0 - s1) + c1 * s1)
    im = Image.fromarray(np.clip(bg, 0, 255).astype(np.uint8))

    # Framed photographic inset on upper-right (MUST stay 100% bit-exact!)
    px0, py0, px1, py1 = 748, 290, 1316, 686
    photo_box = (px0, py0, px1, py1)
    draw = ImageDraw.Draw(im)
    draw.rectangle((px0 - 8, py0 - 8, px1 + 8, py1 + 8), fill=(248, 250, 252))
    photo_arr = generate_smooth_photo_array(px1 - px0, py1 - py0, seed=303)
    im.paste(Image.fromarray(photo_arr), (px0, py0))

    f_disp = _pil_font("sans_bold", 70)
    f_deck = _pil_font("serif_bold", 34)
    f_lead = _pil_font("serif_italic", 23)
    f_body = _pil_font("serif", 22)
    f_h2 = _pil_font("sans_bold", 24)
    f_tbl_h = _pil_font("sans_bold", 21)
    f_tbl_c = _pil_font("sans", 20)

    # Outlined & drop-shadowed display title
    title = "FUTURE ARCHITECTURE 2025"
    tx, ty = 78, 86
    draw.text((tx + 5, ty + 6), title, fill=(10, 8, 14), font=f_disp)
    draw.text(
        (tx, ty),
        title,
        fill=(255, 250, 240),
        font=f_disp,
        stroke_width=3,
        stroke_fill=(217, 169, 64),
    )
    draw.line((78, 198, 1320, 198), fill=(217, 169, 64), width=3)

    # Left lead deck beside photographic inset
    draw.text((78, 286), "Publishing Systems", fill=(253, 224, 71), font=f_deck)
    draw.text((78, 332), "for Global Editions", fill=(253, 224, 71), font=f_deck)
    lead_lines = [
        "How modern layout engines",
        "preserve photographic plates,",
        "gradients, and typographic",
        "harmony across languages.",
    ]
    ly = 408
    for ln in lead_lines:
        draw.text((78, ly), ln, fill=(226, 232, 240), font=f_lead)
        ly += 38

    # 2-column dense editorial body (y=748..1260)
    draw.line((78, 728, 1320, 728), fill=(100, 116, 139), width=1)
    draw.line((700, 756, 700, 1254), fill=(100, 116, 139), width=1)

    def _draw_col(x0: int, y0: int, max_w: int, items: list[tuple[str, Any, int, tuple[int, int, int]]]) -> None:
        y = y0
        for txt, font, step, col in items:
            words = txt.split()
            cur = ""
            for wd in words:
                cand = f"{cur} {wd}".strip()
                bb = draw.textbbox((0, 0), cand, font=font)
                if bb[2] - bb[0] <= max_w or not cur:
                    cur = cand
                else:
                    draw.text((x0, y), cur, fill=col, font=font)
                    y += step
                    cur = wd
            if cur:
                draw.text((x0, y), cur, fill=col, font=font)
                y += step
            y += 18

    col1 = [
        ("PRECISION INPAINTING", f_h2, 34, (251, 191, 36)),
        (
            (
                "Traditional image translation often flattens diagonal gradients and blurs "
                "photographic insets. Harmonic 2D reconstruction solves the Laplace equation "
                "directly inside each text mask so surrounding pixels stay bit-exact."
            ),
            f_body,
            32,
            (241, 245, 249),
        ),
        (
            (
                "Magazine covers combine shadowed display typography with dense columns "
                "of editorial commentary, demanding adaptive contrast grounding for every region."
            ),
            f_body,
            32,
            (226, 232, 240),
        ),
    ]
    col2 = [
        ("MEASURABLE PARITY", f_h2, 34, (125, 211, 252)),
        (
            (
                "Compact local language models can match flagship cloud fidelity when given "
                "role-grouped prompts, deterministic sampling, and strict terminology locks."
            ),
            f_body,
            32,
            (241, 245, 249),
        ),
        (
            (
                "By verifying overlap, vector collisions, and pixel invariance automatically, "
                "teams ship zero-defect multilingual layouts at scale in Q4 2025."
            ),
            f_body,
            32,
            (226, 232, 240),
        ),
    ]
    _draw_col(78, 760, 586, col1)
    _draw_col(734, 760, 586, col2)

    # Bordered 3-row callout table (y=1320..1690)
    tx0, ty0, tx1, ty1 = 78, 1320, 1322, 1684
    draw.rounded_rectangle((tx0, ty0, tx1, ty1), radius=12, fill=(22, 30, 46), outline=(217, 169, 64), width=3)
    row_ys = [1320, 1404, 1496, 1590, 1684]
    col_xs = [78, 560, 940, 1322]
    draw.rectangle((tx0 + 2, ty0 + 2, tx1 - 2, row_ys[1]), fill=(46, 58, 84))
    for ry in row_ys[1:-1]:
        draw.line((tx0, ry, tx1, ry), fill=(100, 116, 139), width=2)
    for cx in col_xs[1:-1]:
        draw.line((cx, ty0, cx, ty1), fill=(100, 116, 139), width=2)

    tbl_rows = [
        ("Performance Metric", "Baseline Budget", "Target Q4 2025"),
        ("Annual Localization Savings", "$2.4M", "100%"),
        ("Cycle Time Reduction", "42.5%", "Verified"),
        ("Invariant Pixel Fidelity", "99.0%", "100%"),
    ]
    for ri, row in enumerate(tbl_rows):
        fn = f_tbl_h if ri == 0 else f_tbl_c
        col = (253, 224, 71) if ri == 0 else (241, 245, 249)
        for ci, val in enumerate(row):
            draw.text((col_xs[ci] + 28, row_ys[ri] + 28), val, fill=col, font=fn)

    draw.text((78, 1726), "Special Issue 2025  |  Global Editorial Engineering Review", fill=(148, 163, 184), font=f_tbl_c)
    im.save(str(out_path), format="PNG")
    return (photo_box,)


# ── Complete Fixture Registry & Generator ────────────────────────────────────


def generate_all_fixtures(fixtures_dir: Path) -> list[FixtureSpec]:
    """Generate all deterministic synthetic fixtures and return the complete 3-tier manifest."""
    fixtures_dir.mkdir(parents=True, exist_ok=True)
    meta_path = fixtures_dir / "synthetic_meta.json"

    t1_book = fixtures_dir / "t1_single_col_book.pdf"
    t1_poster = fixtures_dir / "t1_poster_card.png"
    t1_epub = fixtures_dir / "t1_simple_book.epub"
    t1_svg = fixtures_dir / "t1_simple_diagram.svg"
    t1_html = fixtures_dir / "t1_simple_card.html"

    t2_aged = fixtures_dir / "t2_aged_book_scan.png"
    t2_dark = fixtures_dir / "t2_dark_infographic.png"
    t2_docx = fixtures_dir / "t2_exact_row_textbox.docx"
    t2_pptx = fixtures_dir / "t2_group_table_cards.pptx"
    t2_epub = fixtures_dir / "t2_fixed_layout_cjk.epub"

    t3_dom = fixtures_dir / "t3_domain_modeling_p49_51.pdf"
    t3_hybrid = fixtures_dir / "t3_hybrid_nightmare.pdf"
    t3_mag = fixtures_dir / "t3_magazine_poster.png"

    build_t1_single_col_book_pdf(t1_book)
    t1_poster_boxes = build_t1_poster_card_png(t1_poster)
    build_t1_simple_epub(t1_epub)
    build_t1_simple_svg(t1_svg)
    build_t1_simple_html(t1_html)

    t2_aged_boxes = build_t2_aged_book_scan_png(t2_aged)
    t2_dark_boxes = build_t2_dark_infographic_png(t2_dark)
    build_t2_exact_row_textbox_docx(t2_docx)
    build_t2_group_table_cards_pptx(t2_pptx)
    build_t2_fixed_layout_cjk_epub(t2_epub)

    build_t3_domain_modeling_p49_51_pdf(t3_dom)
    hybrid_photo_sha = build_t3_hybrid_nightmare_pdf(t3_hybrid)
    t3_mag_boxes = build_t3_magazine_poster_png(t3_mag)

    meta = {
        "generated_at": datetime.now(UTC).isoformat(),
        "t1_poster_boxes": [list(b) for b in t1_poster_boxes],
        "t2_aged_boxes": [list(b) for b in t2_aged_boxes],
        "t2_dark_boxes": [list(b) for b in t2_dark_boxes],
        "t3_mag_boxes": [list(b) for b in t3_mag_boxes],
        "t3_hybrid_photo_sha256": hybrid_photo_sha,
    }
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")

    specs: list[FixtureSpec] = [
        # ── Tier 1 (Simple) ──
        FixtureSpec(
            id="t1_single_col_book_pdf",
            tier=1,
            fmt="pdf",
            path=t1_book,
            source_lang="en",
            target_lang="vi",
            domain="general",
            synthetic=True,
            description="Single-column book PDF (serif, italic, bold, footnote, page num)",
            expected_entities=("2025", "$49.99", "14.5%", "42"),
            glossary=(("Typography", "Nghệ thuật sắp chữ"), ("Baseline", "Đường cơ sở")),
            e4b_representative=True,
        ),
        FixtureSpec(
            id="t1_poster_card_png",
            tier=1,
            fmt="png",
            path=t1_poster,
            source_lang="en",
            target_lang="vi",
            domain="general",
            synthetic=True,
            description="Clean flat-color poster/card PNG (centered title, subtitle, CTA)",
            expected_entities=("2025", "$199"),
            ordered_entity_sequence=("2025", "$199", "San Francisco"),
            invariant_photo_boxes=t1_poster_boxes,
            e4b_representative=True,
        ),
        FixtureSpec(
            id="t1_real_japanese_docx",
            tier=1,
            fmt="docx",
            path=SAMPLES_DIR / "japanese-ja.docx",
            source_lang="ja",
            target_lang="vi",
            domain="general",
            synthetic=False,
            description="Real japanese-ja.docx",
            e4b_representative=False,
        ),
        FixtureSpec(
            id="t1_real_api_xlsx",
            tier=1,
            fmt="xlsx",
            path=SAMPLES_DIR / "API一覧.xlsx",
            source_lang="ja",
            target_lang="vi",
            domain="it",
            synthetic=False,
            description="Real API一覧.xlsx",
        ),
        FixtureSpec(
            id="t1_real_requirements_md",
            tier=1,
            fmt="md",
            path=SAMPLES_DIR / "01_requirements.md",
            source_lang="ja",
            target_lang="vi",
            domain="it",
            synthetic=False,
            description="Real 01_requirements.md (with Markdown pipe tables)",
        ),
        FixtureSpec(
            id="t1_simple_book_epub",
            tier=1,
            fmt="epub",
            path=t1_epub,
            source_lang="ja",
            target_lang="vi",
            domain="it",
            synthetic=True,
            description="Synthetic simple OCF 3.3 reflowable EPUB",
            expected_entities=("2025", "99.95%", "$0", "get_metrics()"),
            e4b_representative=True,
        ),
        FixtureSpec(
            id="t1_simple_diagram_svg",
            tier=1,
            fmt="svg",
            path=t1_svg,
            source_lang="ja",
            target_lang="vi",
            domain="it",
            synthetic=True,
            description="Synthetic simple SVG architecture diagram",
            expected_entities=("2025", "100%", "99.95%"),
            e4b_representative=True,
        ),
        FixtureSpec(
            id="t1_simple_card_html",
            tier=1,
            fmt="html",
            path=t1_html,
            source_lang="ja",
            target_lang="vi",
            domain="it",
            synthetic=True,
            description="Synthetic simple HTML5 card page",
            expected_entities=("2025", "$0", "100%", "infitrans translate"),
            e4b_representative=True,
        ),
        # ── Tier 2 (Complex) ──
        FixtureSpec(
            id="t2_real_nab_fy_summary_pdf",
            tier=2,
            fmt="pdf",
            path=SAMPLES_DIR / "translated/nab_2025/nab_2025_fy_summary.pdf",
            source_lang="en",
            target_lang="vi",
            domain="finance",
            synthetic=False,
            description="Real 7-page NAB 2025 FY Summary PDF (cover '2025', red accents, tables, bare URLs)",
            expected_entities=("2025", "$6,759m", "nab.com.au/annualreports"),
            e4b_representative=True,
            e4b_pages=(0,),
        ),
        FixtureSpec(
            id="t2_real_nab_investor_2slides_pdf",
            tier=2,
            fmt="pdf",
            path=SAMPLES_DIR / "translated/nab_2025/nab_investor_2slides.pdf",
            source_lang="en",
            target_lang="vi",
            domain="finance",
            synthetic=False,
            description="Real NAB Investor 2-slides PDF (Epilogue-Medium bold + waterfall charts)",
            expected_entities=("2025",),
            e4b_representative=False,
        ),
        FixtureSpec(
            id="t2_real_hrone_sso_pdf",
            tier=2,
            fmt="pdf",
            path=SAMPLES_DIR / "HROne様SSO構成.pdf",
            source_lang="ja",
            target_lang="vi",
            domain="it",
            synthetic=False,
            description="Real HROne様SSO構成.pdf (vector architecture diagram + 構成案 whitespace borrow)",
            expected_entities=("SSO",),
            e4b_representative=True,
        ),
        FixtureSpec(
            id="t2_real_img_test_png",
            tier=2,
            fmt="png",
            path=SAMPLES_DIR / "img_test.png",
            source_lang="ja",
            target_lang="vi",
            domain="it",
            synthetic=False,
            description="Real img_test.png (1440x2755 dense structured UI screenshot)",
            e4b_representative=False,
        ),
        FixtureSpec(
            id="t2_aged_book_scan_png",
            tier=2,
            fmt="png",
            path=t2_aged,
            source_lang="en",
            target_lang="vi",
            domain="general",
            synthetic=True,
            description="Synthetic aged/textured 2-column book-scan PNG (paper grain + medallion)",
            expected_entities=("1894", "24.5pt", "$3.50", "118"),
            ordered_entity_sequence=("1894", "24.5pt", "$3.50", "118"),
            invariant_photo_boxes=t2_aged_boxes,
            e4b_representative=False,
        ),
        FixtureSpec(
            id="t2_dark_infographic_png",
            tier=2,
            fmt="png",
            path=t2_dark,
            source_lang="en",
            target_lang="vi",
            domain="it",
            synthetic=True,
            description="Synthetic dark-mode diagonal gradient infographic PNG",
            expected_entities=("2025", "$4.8B", "+28.4%", "99.99%"),
            ordered_entity_sequence=("2025", "$4.8B", "+28.4%", "99.99%", "FY2025"),
            invariant_photo_boxes=t2_dark_boxes,
            e4b_representative=True,
        ),
        FixtureSpec(
            id="t2_exact_row_textbox_docx",
            tier=2,
            fmt="docx",
            path=t2_docx,
            source_lang="ja",
            target_lang="vi",
            domain="it",
            synthetic=True,
            description="Synthetic exact-trHeight fixed-table + DrawingML textbox DOCX",
            expected_entities=("REQ-01", "REQ-02", "REQ-03", "¥120,000", "2025-10-01"),
            e4b_representative=True,
        ),
        FixtureSpec(
            id="t2_group_table_cards_pptx",
            tier=2,
            fmt="pptx",
            path=t2_pptx,
            source_lang="ja",
            target_lang="vi",
            domain="finance",
            synthetic=True,
            description="Synthetic table + scaled <p:grpSp> + sibling card-row PPTX",
            expected_entities=("¥4,250M", "+14.2%", "98.5%", "TLS 1.3", "99.9%"),
            e4b_representative=True,
        ),
        FixtureSpec(
            id="t2_real_freebsd_pptx",
            tier=2,
            fmt="pptx",
            path=SAMPLES_DIR / "FreeBSD AI Hack Report (Japanese).pptx",
            source_lang="ja",
            target_lang="vi",
            domain="it",
            synthetic=False,
            description="Real FreeBSD AI Hack Report (Japanese).pptx",
        ),
        FixtureSpec(
            id="t2_real_screen_design_xlsx",
            tier=2,
            fmt="xlsx",
            path=SAMPLES_DIR / "【基本設計書】依頼届出_雇保給付金申請_高年齢_画面設計_202510.xlsx",
            source_lang="ja",
            target_lang="vi",
            domain="it",
            synthetic=False,
            description="Real 【基本設計書】...画面設計_202510.xlsx (complex merged cells & DrawingML)",
        ),
        FixtureSpec(
            id="t2_fixed_layout_cjk_epub",
            tier=2,
            fmt="epub",
            path=t2_epub,
            source_lang="ja",
            target_lang="vi",
            domain="it",
            synthetic=True,
            description="Synthetic fixed-layout EPUB 3.0 with CJK font CSS + inline <svg>",
            expected_entities=("800x1100", "99.9%", "pipeline.run"),
            e4b_representative=True,
        ),
        # ── Tier 3 (Ultra-Complex) ──
        FixtureSpec(
            id="t3_domain_modeling_p49_51_pdf",
            tier=3,
            fmt="pdf",
            path=t3_dom,
            source_lang="en",
            target_lang="vi",
            domain="it",
            synthetic=True,
            description="Synthetic Domain Modeling Made Functional pp. 49-51 (dialogue siblings, mono code, dotted links, Bézier ovals & dashed boxes)",
            expected_entities=("WidgetCode", "GizmoCode", "ProductCode", "Order-Taking", "https://pragprog.com/titles/swdddf"),
            e4b_representative=True,
            e4b_pages=(0, 2),
        ),
        FixtureSpec(
            id="t3_hybrid_nightmare_pdf",
            tier=3,
            fmt="pdf",
            path=t3_hybrid,
            source_lang="en",
            target_lang="vi",
            domain="finance",
            synthetic=True,
            description="Synthetic Hybrid Nightmare PDF (2-col rich prose, red accents, table, Bézier ovals, embedded text chart, bit-exact smooth photo, rotated tab, scanned page 2)",
            expected_entities=("2025", "$12,450.75m", "+18.4%", "2025-11-30", "example.org/reports/2025"),
            embedded_chart_entities=("$6.4M", "$7.8M", "$9.2M", "$10M", "$5M", "$0M", "FY2024", "FY2025"),
            invariant_pdf_photo_sha256=hybrid_photo_sha,
            embedded_text_chart_present=True,
            translate_embedded_images=True,
            e4b_representative=True,
        ),
        FixtureSpec(
            id="t3_magazine_poster_png",
            tier=3,
            fmt="png",
            path=t3_mag,
            source_lang="en",
            target_lang="vi",
            domain="general",
            synthetic=True,
            description="Ultra-complex Magazine/Poster PNG (diagonal gradient + bit-exact photo inset + outlined/shadowed title + 2-col body + bordered callout table)",
            expected_entities=("2025", "$2.4M", "42.5%", "100%"),
            ordered_entity_sequence=("2025", "$2.4M", "42.5%", "99.0%"),
            invariant_photo_boxes=t3_mag_boxes,
            e4b_representative=True,
        ),
    ]
    return specs


# ── Quantitative Publishing Metrics Engine ───────────────────────────────────

_PIPE_TAG_LEAK_RE = re.compile(r"\[\d+\|[A-Za-z0-9_]+\|[^\]]*\]")
_INTERNAL_TAG_LEAK_RE = re.compile(
    r"</\s*>|"
    r"</?(?:tag\d*|c\d*|b|i|code|sup|sub|strong|em)(?:\s+[^>]*)?/?>",
    re.IGNORECASE,
)
_STRICT_ALWAYS_LEAK_RE = re.compile(r"</\s*>|</?(?:tag\d+|c\d+)(?:\s+[^>]*)?/?>", re.IGNORECASE)
_PROMPT_LEAK_SUBSTRS = (
    "Return ONLY valid JSON",
    "TERMINOLOGY LOCK TASK",
    "<untrusted>",
    "<<PROMPT>>",
    "Do not translate code",
)
_EN_MONTH_RE = re.compile(
    r"\b(?:January|February|March|April|May|June|July|August|September|October|November|December)\b"
)
_VI_DIACRITIC_RE = re.compile(
    r"[àáạảãâầấậẩẫăằắặẳẵèéẹẻẽêềếệểễìíịỉĩòóọỏõôồốộổỗơờớợởỡùúụủũưừứựửữỳýỵỷỹđ"
    r"ÀÁẠẢÃÂẦẤẬẨẪĂẰẮẶẲẴÈÉẸẺẼÊỀẾỆỂỄÌÍỊỈĨÒÓỌỎÕÔỒỐỘỔỖƠỜỚỢỞỠÙÚỤỦŨƯỪỨỰỬỮỲÝỴỶỸĐ]"
)
_EN_STOPWORDS = frozenset(
    {
        "the", "and", "that", "this", "with", "from", "have", "they", "their",
        "which", "when", "where", "what", "into", "about", "because", "through",
        "between", "before", "after", "while", "should", "would", "could",
        "whether", "across", "every", "without", "within", "during", "must",
    }
)
_AUTO_ENTITY_RE = re.compile(
    r"(?:https?://[^\s)\"'>]+|"
    r"(?:www\.|[a-zA-Z0-9-]+\.(?:com|org|net|gov|edu|io|au|jp|vn))/[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=-]+|"
    r"[$¥€£]\s?\d[\d,]*(?:\.\d+)?[kKmMbBtT]?|"
    r"[+-]?\d+(?:\.\d+)?%|"
    r"\b20\d{2}-\d{2}-\d{2}\b|"
    r"[①②③④⑤⑥⑦⑧⑨⑩])"
)


def _norm_text(s: str) -> str:
    return " ".join((s or "").replace("\xa0", " ").replace("\xad", "-").split())


def _extract_document_text(path: Path, fmt: str) -> str:
    """Extract normalized visible text from any supported document format."""
    low = fmt.lower()
    if low == "pdf":
        import pymupdf

        parts: list[str] = []
        with pymupdf.open(str(path)) as doc:
            for page in doc:
                parts.append(page.get_text("text").replace("\xa0", " "))
        return "\n".join(parts)
    if low == "png":
        with Image.open(path) as im:
            return str(im.info.get("infitrans:text") or "").replace("\xa0", " ")
    if low in ("md", "txt", "csv"):
        return path.read_text(encoding="utf-8", errors="replace").replace("\xa0", " ")
    if low in ("svg", "html", "htm"):
        raw = path.read_text(encoding="utf-8", errors="replace")
        try:
            from lxml import etree
            from lxml import html as lxml_html

            if low == "svg":
                root = etree.fromstring(raw.encode("utf-8"))
                return " ".join(
                    t.strip()
                    for el in root.iter()
                    if etree.QName(el).localname in ("text", "tspan", "title", "desc")
                    for t in (el.text, el.tail)
                    if t and t.strip()
                )
            root = lxml_html.fromstring(raw)
            chunks: list[str] = []
            for el in root.iter():
                tag = el.tag if isinstance(el.tag, str) else ""
                if tag.lower() in ("script", "style", "noscript"):
                    continue
                if el.text and el.text.strip():
                    chunks.append(el.text.strip())
                if el.tail and el.tail.strip():
                    chunks.append(el.tail.strip())
            return " ".join(chunks)
        except (ValueError, OSError, etree.XMLSyntaxError):
            return re.sub(r"<[^>]+>", " ", raw)
    if low == "docx":
        import docx

        d = docx.Document(str(path))
        chunks = [p.text for p in d.paragraphs if p.text.strip()]
        for tbl in d.tables:
            for row in tbl.rows:
                for cell in row.cells:
                    if cell.text.strip():
                        chunks.append(cell.text.strip())
        # Also pull DrawingML textbox text
        with zipfile.ZipFile(str(path), "r") as zf:
            if "word/document.xml" in zf.namelist():
                root = ET.fromstring(zf.read("word/document.xml"))
                for el in root.iter():
                    if el.tag.endswith("}txbxContent"):
                        txt = "".join(t.text for t in el.iter() if t.tag.endswith("}t") and t.text)
                        if txt.strip():
                            chunks.append(txt.strip())
        return "\n".join(chunks)
    if low == "pptx":
        with zipfile.ZipFile(str(path), "r") as zf:
            chunks = []
            for name in sorted(zf.namelist()):
                if name.startswith("ppt/slides/slide") and name.endswith(".xml"):
                    root = ET.fromstring(zf.read(name))
                    chunks.extend(el.text for el in root.iter() if el.tag.endswith("}t") and el.text)
            return "\n".join(chunks)
    if low == "xlsx":
        import openpyxl

        wb = openpyxl.load_workbook(str(path), data_only=True)
        chunks = []
        for ws in wb.worksheets:
            chunks.append(ws.title)
            for row in ws.iter_rows(values_only=True):
                for val in row:
                    if isinstance(val, str) and val.strip():
                        chunks.append(val.strip())
        return "\n".join(chunks)
    if low == "epub":
        with zipfile.ZipFile(str(path), "r") as zf:
            chunks = []
            for name in sorted(zf.namelist()):
                if name.lower().endswith((".xhtml", ".html", ".opf", ".ncx")):
                    raw = zf.read(name).decode("utf-8", errors="replace")
                    chunks.append(re.sub(r"<[^>]+>", " ", raw))
            return "\n".join(chunks)
    return ""


def measure_pdf_text_overlaps(
    out_path: Path, src_path: Path | None = None
) -> tuple[int, list[tuple[int, tuple[float, float, float, float], str]]]:
    """Count horizontal/vertical text overlap pairs on PDF without cross-column merging.

    Returns ``(pair_count, [(page_idx, union_bbox, desc), ...])``.
    """
    import pymupdf
    from infitrans.engine.verify import (
        _INLINE_SUP_TOKEN_RE,
        _find_page_run_collisions,
        _source_text_overlap_zones,
    )

    src_zones = _source_text_overlap_zones(str(src_path)) if src_path else {}

    def _unmerged_runs(page: Any) -> list[dict[str, Any]]:
        runs: list[dict[str, Any]] = []
        for b_idx, block in enumerate(page.get_text("dict").get("blocks", ())):
            if block.get("type") != 0:
                continue
            for l_idx, line in enumerate(block.get("lines", ())):
                dx, dy = line.get("dir", (1.0, 0.0))
                if not (abs(dx) > 0.75 and abs(dy) < 0.25):
                    continue
                line_runs: list[dict[str, Any]] = []
                for span in line.get("spans", ()):
                    raw = span.get("text", "").replace("\xa0", " ")
                    txt = raw.strip()
                    if not txt:
                        continue
                    size = float(span.get("size", 0.0) or 0.0)
                    if size <= 0.0:
                        continue
                    x0, y0, x1, y1 = (float(v) for v in span["bbox"])
                    if x1 <= x0 or y1 <= y0:
                        continue
                    lead_sp = len(raw) - len(raw.lstrip(" "))
                    trail_sp = len(raw) - len(raw.rstrip(" "))
                    if lead_sp:
                        x0 = min(x1 - 0.5, x0 + min(0.45 * (x1 - x0), lead_sp * 0.24 * size))
                    if trail_sp:
                        x1 = max(x0 + 0.5, x1 - min(0.45 * (x1 - x0), trail_sp * 0.24 * size))
                    origin = span.get("origin") or (x0, y1)
                    sp_d = {
                        "x0": x0, "y0": y0, "x1": x1, "y1": y1,
                        "origin_y": float(origin[1]),
                        "size": size,
                        "text": txt,
                        "block_id": b_idx,
                        "line_id": l_idx,
                    }
                    # Merge ONLY non-overlapping adjacent spans within the SAME PyMuPDF line
                    if line_runs:
                        prev = line_runs[-1]
                        min_sz = min(prev["size"], size)
                        max_sz = max(prev["size"], size)
                        gap_x = x0 - prev["x1"]
                        if (
                            abs(prev["origin_y"] - sp_d["origin_y"]) <= 1.2
                            and min_sz / max(max_sz, 1e-6) >= 0.80
                            and -0.5 <= gap_x <= 0.45 * max_sz
                        ):
                            prev["x0"] = min(prev["x0"], x0)
                            prev["y0"] = min(prev["y0"], y0)
                            prev["x1"] = max(prev["x1"], x1)
                            prev["y1"] = max(prev["y1"], y1)
                            prev["size"] = max_sz
                            prev["text"] = f"{prev['text']} {txt}".strip()
                            continue
                    line_runs.append(sp_d)
                runs.extend(line_runs)
        return runs

    hits: list[tuple[int, tuple[float, float, float, float], str]] = []
    with pymupdf.open(str(out_path)) as doc:
        for pno, page in enumerate(doc):
            runs = _unmerged_runs(page)
            p_zones = src_zones.get(pno, ())
            for i, j, kind in _find_page_run_collisions(runs):
                ra, rb = runs[i], runs[j]
                if p_zones:
                    ur = pymupdf.Rect(
                        min(ra["x0"], rb["x0"]),
                        min(ra["y0"], rb["y0"]),
                        max(ra["x1"], rb["x1"]),
                        max(ra["y1"], rb["y1"]),
                    )
                    if any(
                        ur.x0 >= z.x0 and ur.y0 >= z.y0 and ur.x1 <= z.x1 and ur.y1 <= z.y1
                        for z in p_zones
                    ):
                        continue
                # Double-check superscript exemption
                min_sz = min(ra["size"], rb["size"])
                max_sz = max(ra["size"], rb["size"])
                if min_sz < 0.82 * max_sz:
                    smaller = ra if ra["size"] <= rb["size"] else rb
                    if len(smaller["text"]) <= 8 and _INLINE_SUP_TOKEN_RE.match(smaller["text"]):
                        continue
                bbox = (
                    min(ra["x0"], rb["x0"]),
                    min(ra["y0"], rb["y0"]),
                    max(ra["x1"], rb["x1"]),
                    max(ra["y1"], rb["y1"]),
                )
                hits.append((pno, bbox, f"p{pno + 1}:{kind}('{ra['text'][:18]}' <-> '{rb['text'][:18]}')"))
    return len(hits), hits


def measure_pdf_text_vector_collisions(
    out_path: Path, src_path: Path | None = None, *, inset_y_ratio: float = 0.06
) -> tuple[int, int, list[tuple[int, tuple[float, float, float, float], str]]]:
    """Measure NEW text-vs-vector-stroke collisions at strict ``inset_y=0.06``.

    Returns ``(worst_page_new, total_new, [(page_idx, span_bbox, desc), ...])``.
    """
    import pymupdf
    from infitrans.engine.verify import _extract_stroke_segments, _seg_key

    # Build source baseline at the SAME inset_y_ratio=0.06
    src_zones: dict[int, list[Any]] = {}
    src_exempt: dict[int, set[tuple[float, float, float, float]]] = {}
    if src_path and src_path.exists():
        with pymupdf.open(str(src_path)) as sdoc:
            for pno, page in enumerate(sdoc):
                segs = _extract_stroke_segments(page)
                if not segs:
                    continue
                pz: list[Any] = []
                pe: set[tuple[float, float, float, float]] = set()
                for blk in page.get_text("dict").get("blocks", ()):
                    for ln in blk.get("lines", ()):
                        for sp in ln.get("spans", ()):
                            if not sp.get("text", "").replace("\xa0", " ").strip():
                                continue
                            sr = pymupdf.Rect(sp["bbox"])
                            iy = sr.height * inset_y_ratio
                            core = pymupdf.Rect(
                                sr.x0 + 0.5, sr.y0 + iy,
                                max(sr.x0 + 1.0, sr.x1 - 0.5),
                                max(sr.y0 + 1.0, sr.y1 - iy),
                            )
                            hits = [seg for seg in segs if core.intersects(seg)]
                            if not hits:
                                continue
                            for seg in hits:
                                if max(seg.width, seg.height) <= 90.0:
                                    pe.add(_seg_key(seg))
                            cand = pymupdf.Rect(sr.x0 - 4.0, sr.y0 - 4.0, sr.x1 + 8.0, sr.y1 + 6.0)
                            pz.append(cand)
                if pz:
                    src_zones[pno] = pz
                if pe:
                    src_exempt[pno] = pe

    per_page_counts: list[int] = []
    all_hits: list[tuple[int, tuple[float, float, float, float], str]] = []
    with pymupdf.open(str(out_path)) as doc:
        for pno, page in enumerate(doc):
            segs = _extract_stroke_segments(page)
            if not segs:
                per_page_counts.append(0)
                continue
            pz = src_zones.get(pno, ())
            pe = src_exempt.get(pno, set())
            page_new = 0
            for blk in page.get_text("dict").get("blocks", ()):
                for ln in blk.get("lines", ()):
                    for sp in ln.get("spans", ()):
                        txt = sp.get("text", "").replace("\xa0", " ").strip()
                        if not txt:
                            continue
                        sr = pymupdf.Rect(sp["bbox"])
                        iy = sr.height * inset_y_ratio
                        core = pymupdf.Rect(
                            sr.x0 + 0.5, sr.y0 + iy,
                            max(sr.x0 + 1.0, sr.x1 - 0.5),
                            max(sr.y0 + 1.0, sr.y1 - iy),
                        )
                        hit_segs = [seg for seg in segs if core.intersects(seg) and _seg_key(seg) not in pe]
                        if not hit_segs:
                            continue
                        if pz and any(
                            sr.x0 >= z.x0 and sr.y0 >= z.y0 and sr.x1 <= z.x1 and sr.y1 <= z.y1
                            for z in pz
                        ):
                            continue
                        page_new += 1
                        all_hits.append((pno, (sr.x0, sr.y0, sr.x1, sr.y1), f"p{pno + 1}:'{txt[:22]}'"))
            per_page_counts.append(page_new)

    worst_page = max(per_page_counts) if per_page_counts else 0
    return worst_page, len(all_hits), all_hits


def measure_page_overflow(src_path: Path, out_path: Path, fmt: str) -> tuple[int, list[str]]:
    """Return ``(overflow_count, details)`` for page/canvas/boundary overflows."""
    details: list[str] = []
    low = fmt.lower()
    if low == "pdf":
        import pymupdf
        from infitrans.engine.verify import check_geometry

        geo = check_geometry(str(src_path), str(out_path))
        count = 0
        if not geo.passed:
            count += 1
            details.append(f"geometry: {geo.detail}")
        with pymupdf.open(str(out_path)) as doc:
            for pno, page in enumerate(doc):
                pw, ph = page.rect.width, page.rect.height
                for blk in page.get_text("dict").get("blocks", ()):
                    if blk.get("type") != 0:
                        continue
                    for ln in blk.get("lines", ()):
                        for sp in ln.get("spans", ()):
                            txt = sp.get("text", "").replace("\xa0", " ").strip()
                            if not txt:
                                continue
                            x0, y0, x1, y1 = sp["bbox"]
                            if x0 < -2.0 or y0 < -2.0 or x1 > pw + 2.0 or y1 > ph + 2.0:
                                count += 1
                                if len(details) < 5:
                                    details.append(f"p{pno + 1} span '{txt[:18]}' outside page rect ({x0:.1f},{y0:.1f},{x1:.1f},{y1:.1f}) vs {pw:.0f}x{ph:.0f}")
        return count, details

    if low == "png":
        from infitrans.engine.verify import check_geometry

        geo = check_geometry(str(src_path), str(out_path))
        if not geo.passed:
            return 1, [f"png geometry: {geo.detail}"]
        return 0, []

    return 0, []


def measure_pim(
    fixture: FixtureSpec, src_path: Path, out_path: Path
) -> tuple[float | None, bool | None, list[str]]:
    """Measure Pixel Invariance Metric (PIM %) outside text mask & on invariant photo plates.

    Returns ``(pim_pct, embedded_photo_bit_exact, details)``.
    """
    details: list[str] = []
    low = fixture.fmt.lower()

    if low == "png":
        from infitrans.engine.layout_preservation.redline import (
            compute_redline_metrics,
            read_png_redline_metadata,
        )

        seams, text_mask = read_png_redline_metadata(out_path)
        rep = compute_redline_metrics(
            orig_img=src_path,
            out_img=out_path,
            seams=seams,
            text_mask=text_mask,
        )
        pim_pct = round(rep.pim * 100.0, 4)

        # Also strictly verify fixture-declared invariant photo/emblem boxes
        photo_ok: bool | None = None
        if fixture.invariant_photo_boxes:
            src_arr = np.asarray(Image.open(src_path).convert("RGB"), dtype=np.uint8)
            out_arr = np.asarray(Image.open(out_path).convert("RGB"), dtype=np.uint8)
            photo_ok = True
            for bx0, by0, bx1, by1 in fixture.invariant_photo_boxes:
                if out_arr.shape[0] < by1 or out_arr.shape[1] < bx1:
                    photo_ok = False
                    details.append(f"invariant box {(bx0, by0, bx1, by1)} out of bounds")
                    continue
                if not np.array_equal(src_arr[by0:by1, bx0:bx1], out_arr[by0:by1, bx0:bx1]):
                    diff_px = int(np.any(src_arr[by0:by1, bx0:bx1] != out_arr[by0:by1, bx0:bx1], axis=-1).sum())
                    photo_ok = False
                    details.append(f"invariant photo/emblem box {(bx0, by0, bx1, by1)} mutated ({diff_px} px)")
                    pim_pct = min(pim_pct, 99.0)
        if text_mask is None:
            details.append("no infitrans:text_mask embedded in output PNG")
        elif pim_pct < 100.0:
            details.append(f"PIM={pim_pct:.3f}% ({rep.pixel_diff_count} mutated pixels outside text mask)")
        return pim_pct, photo_ok, details

    if low == "pdf" and fixture.invariant_pdf_photo_sha256:
        import pymupdf

        found_exact = False
        with pymupdf.open(str(out_path)) as doc:
            for page in doc:
                for info in page.get_images(full=True):
                    xref = info[0]
                    raw_img = doc.extract_image(xref)
                    img_bytes = raw_img.get("image") or b""
                    if not img_bytes:
                        continue
                    try:
                        if _image_pixel_sha256(img_bytes) == fixture.invariant_pdf_photo_sha256:
                            found_exact = True
                            break
                    except (OSError, ValueError) as exc:
                        logger.debug("Skipping non-image stream xref=%s: %s", xref, exc)
                        continue
                if found_exact:
                    break
        if found_exact:
            return 100.0, True, []
        details.append("embedded smooth photographic panel in hybrid PDF was altered or dropped")
        return 0.0, False, details

    if low == "epub":
        from infitrans.engine.verify import verify_epub

        rep = verify_epub(str(src_path), str(out_path), fixture.source_lang, target_lang=fixture.target_lang)
        asset_chk = next((c for c in rep.checks if c.name == "assets"), None)
        if asset_chk is not None:
            return round(asset_chk.score * 100.0, 2), asset_chk.passed, ([] if asset_chk.passed else [asset_chk.detail])

    return None, None, []


def _extract_numeric_tokens(text: str) -> list[str]:
    """Extract currency/percentage/numeric tokens for strict embedded-diagram verification."""
    return [
        m.group(0).rstrip(".,;:")
        for m in re.finditer(r"[$¥€£]\s?\d[\d,]*(?:\.\d+)?[kKmMbBtT]?|[+-]?\d+(?:\.\d+)?%", text or "")
    ]


def _load_segments_sidecar(out_path: Path) -> list[dict[str, Any]] | None:
    sidecar = Path(f"{out_path}.segments.json")
    if not sidecar.is_file():
        return None
    try:
        parsed = json.loads(sidecar.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, list) else None
    except (OSError, ValueError):
        return None


def measure_entity_fidelity(
    fixture: FixtureSpec,
    src_text: str,
    out_text: str,
    *,
    segments: list[dict[str, Any]] | None = None,
) -> tuple[float, list[str]]:
    """Measure % survival of critical entities, order-sensitive block sequence, and embedded-chart numbers."""
    src_n = _norm_text(src_text)
    out_n = _norm_text(out_text)

    entities: list[str] = [e for e in fixture.expected_entities if _norm_text(e) in src_n]
    if not entities:
        # Auto-harvest invariant entities present in source
        seen: set[str] = set()
        for m in _AUTO_ENTITY_RE.finditer(src_n):
            tok = m.group(0).rstrip(".,;:")
            if tok and tok not in seen:
                seen.add(tok)
                entities.append(tok)
            if len(entities) >= 25:
                break

    missing: list[str] = []
    details: list[str] = []
    out_compact = out_n.replace(" ", "")
    for ent in entities:
        ent_n = _norm_text(ent)
        if ent_n in out_n or ent_n.replace(" ", "") in out_compact:
            continue
        # Tolerate localized decimal comma <-> dot on pure numeric/percentage/currency numbers
        # while strictly preserving digits AND exact currency symbols ($ stays $, never USD).
        if re.search(r"\d\.\d", ent_n):
            alt_comma = re.sub(r"(?<=\d)\.(?=\d)", ",", ent_n)
            if alt_comma in out_n or alt_comma.replace(" ", "") in out_compact:
                continue
        # Tolerate ISO YYYY-MM-DD <-> localized DD-MM-YYYY or DD/MM/YYYY date formatting
        m_iso = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", ent_n)
        if m_iso:
            yy, mm, dd = m_iso.groups()
            if any(alt in out_n for alt in (f"{dd}-{mm}-{yy}", f"{dd}/{mm}/{yy}", f"{int(dd)}/{int(mm)}/{yy}")):
                continue
        missing.append(ent)

    if missing:
        details.append(f"missing entities: {', '.join(missing[:6])}")

    # H3: Order-sensitive block entity matching (catches CTA <-> Footer swaps!)
    order_swaps = 0
    if fixture.ordered_entity_sequence and out_n:
        seq_positions: list[tuple[str, int]] = []
        for token in fixture.ordered_entity_sequence:
            t_n = _norm_text(token)
            pos = out_n.lower().find(t_n.lower())
            if pos < 0 and re.search(r"\d\.\d", t_n):
                pos = out_n.lower().find(re.sub(r"(?<=\d)\.(?=\d)", ",", t_n).lower())
            if pos >= 0:
                seq_positions.append((token, pos))
        for idx in range(len(seq_positions) - 1):
            t_prev, p_prev = seq_positions[idx]
            t_next, p_next = seq_positions[idx + 1]
            if p_next < p_prev:
                order_swaps += 1
                details.append(f"order swap: '{t_next}' (pos {p_next}) appeared before '{t_prev}' (pos {p_prev})")

    # H3: Embedded-chart numeric/entity verification (catches $6.4M -> $7.8M, $7.8M -> $10M, hallucinations)
    chart_defects = 0
    if segments:
        emb_segs = [s for s in segments if isinstance(s, dict) and s.get("type") == "embedded_diagram"]
        for seg in emb_segs:
            s_src = _norm_text(str(seg.get("text") or ""))
            s_tgt = _norm_text(str(seg.get("translated_text") or ""))
            if not s_src or not s_tgt:
                continue
            src_nums = _extract_numeric_tokens(s_src)
            for num_tok in src_nums:
                alt_num = re.sub(r"(?<=\d)\.(?=\d)", ",", num_tok)
                if num_tok not in s_tgt and alt_num not in s_tgt:
                    chart_defects += 1
                    details.append(f"embedded chart numeric drift: '{s_src[:30]}' -> '{s_tgt[:30]}' (lost {num_tok})")
            if len(s_src) <= 24 and len(s_tgt) > max(90, len(s_src) * 4):
                chart_defects += 1
                details.append(f"embedded chart hallucination blowup: '{s_src}' -> {len(s_tgt)} chars")
        if fixture.embedded_chart_entities and emb_segs:
            emb_joined = " ".join(_norm_text(str(s.get("translated_text") or "")) for s in emb_segs)
            emb_src_joined = " ".join(_norm_text(str(s.get("text") or "")) for s in emb_segs)
            for ce in fixture.embedded_chart_entities:
                if ce in emb_src_joined:
                    alt_ce = re.sub(r"(?<=\d)\.(?=\d)", ",", ce)
                    if ce not in emb_joined and alt_ce not in emb_joined:
                        chart_defects += 1
                        details.append(f"embedded chart missing entity: '{ce}'")

    total_checks = max(1, len(entities) + max(0, len(fixture.ordered_entity_sequence) - 1))
    total_failures = len(missing) + order_swaps + chart_defects
    if not entities and total_failures == 0:
        return 100.0, []
    pct = round(max(0.0, 100.0 * (total_checks - total_failures) / total_checks), 2)
    return pct, details


def measure_style_fidelity(
    fixture: FixtureSpec, src_path: Path, out_path: Path
) -> tuple[float, list[str]]:
    """Measure formatting / typographic style survival (bold, italic, mono, sup, accent colors)."""
    details: list[str] = []
    low = fixture.fmt.lower()

    if low == "pdf":
        import pymupdf

        # Also invoke verify.check_style_fidelity if @pdf-typeset has landed it
        try:
            from infitrans.engine import verify as vmod

            if hasattr(vmod, "check_style_fidelity"):
                chk = vmod.check_style_fidelity(str(src_path), str(out_path))
                if not chk.passed:
                    details.append(f"verify.style_fidelity: {chk.detail}")
        except (ImportError, RuntimeError, ValueError, OSError) as exc:
            logger.debug("verify.check_style_fidelity skipped: %s", exc)

        def _inv(pdf_p: Path) -> dict[str, Any]:
            counts = {"bold": 0, "italic": 0, "mono": 0, "sup": 0}
            accents: list[tuple[int, int, int]] = []
            with pymupdf.open(str(pdf_p)) as doc:
                for page in doc:
                    for blk in page.get_text("dict").get("blocks", ()):
                        if blk.get("type") != 0:
                            continue
                        for ln in blk.get("lines", ()):
                            for sp in ln.get("spans", ()):
                                txt = sp.get("text", "").replace("\xa0", " ").strip()
                                if not txt or not any(ch.isalnum() for ch in txt):
                                    continue
                                fn = str(sp.get("font") or "").lower()
                                fl = int(sp.get("flags") or 0)
                                sz = float(sp.get("size") or 0.0)
                                if (fl & 16) or any(k in fn for k in ("bold", "black", "heavy", "demi", "semibold", "medium")):
                                    counts["bold"] += 1
                                if (fl & 2) or any(k in fn for k in ("italic", "oblique")):
                                    counts["italic"] += 1
                                if (fl & 8) or any(k in fn for k in ("mono", "courier", "consolas", "menlo", "code")):
                                    counts["mono"] += 1
                                if (fl & 1) or (sz <= 7.2 and len(txt) <= 3 and txt.isdigit()):
                                    counts["sup"] += 1
                                c_int = int(sp.get("color") or 0)
                                r, g, b = (c_int >> 16) & 255, (c_int >> 8) & 255, c_int & 255
                                if max(r, g, b) - min(r, g, b) >= 45:
                                    # Cluster accent colors coarsely (step 24)
                                    q = ((r // 24) * 24, (g // 24) * 24, (b // 24) * 24)
                                    if q not in accents:
                                        accents.append(q)
            return {"counts": counts, "accents": accents}

        si = _inv(src_path)
        oi = _inv(out_path)
        scores: list[float] = []
        for cat in ("bold", "italic", "mono", "sup"):
            sc = si["counts"][cat]
            if sc > 0:
                oc = oi["counts"][cat]
                ratio = min(1.0, oc / max(1.0, sc * 0.6))
                scores.append(ratio)
                if ratio < 0.9:
                    details.append(f"style '{cat}': out={oc} vs src={sc}")
        if si["accents"]:
            matched_acc = 0
            for sr, sg, sb in si["accents"]:
                if any(
                    math.sqrt((sr - o_r) ** 2 + (sg - o_g) ** 2 + (sb - o_b) ** 2) <= 55.0
                    for o_r, o_g, o_b in oi["accents"]
                ):
                    matched_acc += 1
                else:
                    details.append(f"accent color rgb({sr},{sg},{sb}) missing in output")
            scores.append(matched_acc / len(si["accents"]))
        if not scores:
            return 100.0, []
        return round(100.0 * sum(scores) / len(scores), 2), details

    if low == "png":
        from infitrans.engine.layout_metric import layout_score

        rep = layout_score(str(src_path), str(out_path))
        # Structural survival: bands + hue + xext + cols
        pct = round(min(100.0, rep.score * 100.0 / 0.85), 2) if rep.score >= 0.78 else round(rep.score * 100.0, 2)
        if rep.missing_bands:
            pct = min(pct, 60.0)
            details.append("missing color bands: " + "; ".join(str(b) for b in rep.missing_bands[:3]))
        return pct, details

    if low == "html":
        src_raw = src_path.read_text(encoding="utf-8", errors="replace")
        out_raw = out_path.read_text(encoding="utf-8", errors="replace")
        checks = []
        for tag in ("<style", "<script", "<code", "<strong"):
            if tag in src_raw.lower():
                ok = tag in out_raw.lower()
                checks.append(1.0 if ok else 0.0)
                if not ok:
                    details.append(f"HTML lost {tag}> tag")
        return (round(100.0 * sum(checks) / len(checks), 2) if checks else 100.0), details

    if low == "svg":
        src_raw = src_path.read_text(encoding="utf-8", errors="replace")
        out_raw = out_path.read_text(encoding="utf-8", errors="replace")
        checks = []
        for tag in ("linearGradient", "marker", "<rect", "<line"):
            if tag in src_raw:
                ok = tag in out_raw
                checks.append(1.0 if ok else 0.0)
                if not ok:
                    details.append(f"SVG lost {tag} geometry")
        return (round(100.0 * sum(checks) / len(checks), 2) if checks else 100.0), details

    return 100.0, []


def _measure_png_line_heights(patch: np.ndarray, bg: np.ndarray, thr: float = 36.0) -> list[int]:
    """Return heights (px) of contiguous horizontal foreground-ink line bands in ``patch``."""
    diff = np.abs(patch.astype(np.int16) - bg.astype(np.int16)).max(axis=-1)
    row_counts = (diff > thr).sum(axis=1)
    active = row_counts >= 2
    heights: list[int] = []
    run = 0
    for flag in active:
        if flag:
            run += 1
        elif run > 0:
            if run >= 3:
                heights.append(run)
            run = 0
    if run >= 3:
        heights.append(run)
    return heights


def measure_scale_harmony(
    fixture: FixtureSpec,
    src_path: Path,
    out_path: Path,
    *,
    segments: list[dict[str, Any]] | None = None,
) -> tuple[float, list[str]]:
    """Measure font-scale floors (no <0.55x crush), PNG crushed headers, verify.scale_harmony & rhythm, and sibling uniformity."""
    details: list[str] = []
    low = fixture.fmt.lower()

    if low == "pdf":
        import pymupdf

        verify_cap = 1.0
        try:
            from infitrans.engine import verify as vmod

            if hasattr(vmod, "check_scale_harmony"):
                chk = vmod.check_scale_harmony(str(src_path), str(out_path))
                if not chk.passed:
                    details.append(f"verify.scale_harmony: {chk.detail}")
                    verify_cap = min(verify_cap, min(float(chk.score), 0.85))
            if hasattr(vmod, "check_pdf_rhythm"):
                rchk = vmod.check_pdf_rhythm(str(out_path), src_path=str(src_path))
                if not rchk.passed:
                    details.append(f"verify.rhythm: {rchk.detail}")
                    verify_cap = min(verify_cap, min(float(rchk.score), 0.85))
        except (ImportError, RuntimeError, ValueError, OSError) as exc:
            logger.debug("verify.scale_harmony/rhythm skipped: %s", exc)

        crushed = 0
        matched_total = 0
        sibling_penalties = 0.0

        with pymupdf.open(str(src_path)) as sdoc, pymupdf.open(str(out_path)) as odoc:
            for pno in range(min(len(sdoc), len(odoc))):
                spage, opage = sdoc[pno], odoc[pno]

                def _line_sizes(pg: Any) -> list[tuple[pymupdf.Rect, float, str, bool, bool]]:
                    items = []
                    for blk in pg.get_text("dict").get("blocks", ()):
                        if blk.get("type") != 0:
                            continue
                        valid_lns = [
                            ln for ln in blk.get("lines", ())
                            if any(s.get("text", "").replace("\xa0", " ").strip() for s in ln.get("spans", ()))
                        ]
                        is_multi = len(valid_lns) >= 2
                        for ln in valid_lns:
                            spans = [s for s in ln.get("spans", ()) if s.get("text", "").replace("\xa0", " ").strip()]
                            # Dominant size by character weight
                            dom = max(spans, key=lambda s: len(s.get("text", "").strip()))
                            fn_l = str(dom.get("font") or "").lower()
                            fl_i = int(dom.get("flags") or 0)
                            is_b = bool((fl_i & 16) or any(k in fn_l for k in ("bold", "black", "heavy", "demi", "semibold")))
                            txt = "".join(s.get("text", "") for s in spans).replace("\xa0", " ").strip()
                            items.append((pymupdf.Rect(ln["bbox"]), float(dom["size"]), txt, is_b, is_multi))
                    return items

                s_lines = _line_sizes(spage)
                o_lines = _line_sizes(opage)
                if not s_lines or not o_lines:
                    continue

                # Check extreme crush (<0.55x source line size)
                x_groups: dict[tuple[int, int, bool, bool], list[float]] = {}
                for o_rect, o_sz, o_txt, _o_b, _o_m in o_lines:
                    best_s = None
                    best_d = 1e9
                    for s_rect, s_sz, _, s_b, s_m in s_lines:
                        if s_rect.intersects(o_rect):
                            d = abs(s_rect.y0 - o_rect.y0) + abs(s_rect.x0 - o_rect.x0) * 0.5
                            if d < best_d:
                                best_d = d
                                best_s = (s_rect, s_sz, s_b, s_m)
                    if best_s is None:
                        continue
                    s_rect, s_sz, s_b, s_m = best_s
                    if s_sz >= 7.5:
                        matched_total += 1
                        if o_sz / s_sz < 0.55:
                            crushed += 1
                            if len(details) < 5:
                                details.append(f"p{pno + 1} crushed '{o_txt[:20]}' ({o_sz:.1f}pt vs src {s_sz:.1f}pt = {o_sz/s_sz:.2f}x)")
                    # Group sibling prose paragraphs by (x0 bucket, src_size bucket, is_bold, is_multiline)
                    if len(o_txt) >= 18 and 8.0 <= s_sz <= 11.5:
                        gk = (round(s_rect.x0 / 6.0), round(s_sz * 2.0), s_b, s_m)
                        x_groups.setdefault(gk, []).append(o_sz)

                for gk, szs in x_groups.items():
                    if len(szs) >= 3:
                        ratio = max(szs) / max(0.1, min(szs))
                        if ratio > 1.15:
                            sibling_penalties += min(0.35, (ratio - 1.15) * 0.8)
                            details.append(f"p{pno + 1} sibling column variance {min(szs):.1f}pt..{max(szs):.1f}pt ({ratio:.2f}x)")

        crush_ratio = crushed / max(1, matched_total)
        score = min(verify_cap, max(0.0, 1.0 - crush_ratio * 3.0 - sibling_penalties))
        return round(score * 100.0, 2), details

    if low == "png":
        from infitrans.engine.layout_preservation.inpaint_2d import find_mask_components
        from infitrans.engine.layout_preservation.redline import (
            read_png_peer_baselines,
            read_png_redline_metadata,
        )

        penalty = 0.0
        src_arr = np.asarray(Image.open(src_path).convert("RGB"), dtype=np.uint8)
        out_arr = np.asarray(Image.open(out_path).convert("RGB"), dtype=np.uint8)
        _seams, text_mask = read_png_redline_metadata(out_path)

        # Check explicit clipped metadata if embedded by vision.py
        with Image.open(out_path) as pim:
            clipped_raw = pim.info.get("infitrans:clipped")
            if clipped_raw and str(clipped_raw).isdigit() and int(clipped_raw) > 0:
                clipped_n = int(clipped_raw)
                penalty += min(0.40, 0.15 * clipped_n)
                details.append(f"png clipped blocks={clipped_n}")

        # Peer baseline alignment check
        peer_groups = read_png_peer_baselines(out_path)
        for grp in peer_groups:
            if len(grp) >= 2 and (max(grp) - min(grp)) > 4.0:
                delta_px = max(grp) - min(grp)
                penalty += min(0.25, (delta_px - 4.0) * 0.03)
                details.append(f"png peer baseline drift {delta_px:.1f}px")

        # Block-level font-scale crush & vertical-shift check (catches <=7px / <0.48x crushed headers
        # and large vertical drops like title colliding with rules without word-gap false positives!)
        if src_arr.shape == out_arr.shape:
            from infitrans.engine.raster_universal import ground_universal_raster

            crushed_blocks = 0
            evaluated_blocks = 0
            src_blks = ground_universal_raster(src_arr)
            if src_blks:
                out_blks = ground_universal_raster(out_arr)
                for sb in src_blks:
                    if sb.estimated_font_px < 12.0:
                        continue
                    sx0, sy0, sx1, sy1 = sb.bbox
                    evaluated_blocks += 1
                    matches = [
                        ob
                        for ob in out_blks
                        if min(sx1, ob.bbox[2]) > max(sx0, ob.bbox[0]) - 20
                        and min(sy1, ob.bbox[3]) > max(sy0, ob.bbox[1]) - 10
                    ]
                    if not matches:
                        crushed_blocks += 1
                        details.append(
                            f"png block {sb.bbox} missing/shifted or crushed (src font_px={sb.estimated_font_px:.1f}px)"
                        )
                        continue
                    best = max(matches, key=lambda ob: ob.estimated_font_px)
                    ratio = best.estimated_font_px / max(1.0, sb.estimated_font_px)
                    if (sb.estimated_font_px >= 14.0 and best.estimated_font_px <= 7.0) or ratio < 0.48:
                        crushed_blocks += 1
                        details.append(
                            f"png crushed text {sb.bbox}: out_font_px={best.estimated_font_px:.1f}px "
                            f"vs src={sb.estimated_font_px:.1f}px ({ratio:.2f}x)"
                        )
            elif text_mask is not None and text_mask.shape[:2] == src_arr.shape[:2]:
                # Fallback for ultra-minimal synthetic images where universal grounding returns empty
                h_img, w_img = src_arr.shape[:2]
                comps = find_mask_components(text_mask)
                for by0, bx0, by1, bx1, _runs in comps:
                    bw, bh = bx1 - bx0, by1 - by0
                    if bw < 24 or bh < 14:
                        continue
                    rx0, ry0 = max(0, bx0 - 3), max(0, by0 - 3)
                    rx1, ry1 = min(w_img, bx1 + 3), min(h_img, by1 + 3)
                    ring_px = np.concatenate(
                        [
                            src_arr[ry0 : max(ry0 + 1, by0), rx0:rx1].reshape(-1, 3),
                            src_arr[min(h_img - 1, by1) : ry1, rx0:rx1].reshape(-1, 3),
                            src_arr[ry0:ry1, rx0 : max(rx0 + 1, bx0)].reshape(-1, 3),
                            src_arr[ry0:ry1, min(w_img - 1, bx1) : rx1].reshape(-1, 3),
                        ],
                        axis=0,
                    )
                    bg = np.median(ring_px, axis=0).astype(np.uint8)
                    src_lhs = _measure_png_line_heights(src_arr[by0:by1, bx0:bx1], bg)
                    out_lhs = _measure_png_line_heights(out_arr[by0:by1, bx0:bx1], bg)
                    if not src_lhs:
                        continue
                    src_med = float(np.median(src_lhs))
                    if src_med < 12.0:
                        continue
                    evaluated_blocks += 1
                    if not out_lhs:
                        crushed_blocks += 1
                        details.append(f"png block {(bx0, by0, bx1, by1)} rendered empty (src line_h={src_med:.1f}px)")
                        continue
                    out_med = float(np.median(out_lhs))
                    if (src_med >= 14.0 and out_med <= 6.0) or (out_med / src_med < 0.45):
                        crushed_blocks += 1
                        details.append(
                            f"png crushed text {(bx0, by0, bx1, by1)}: out_line_h={out_med:.1f}px vs src={src_med:.1f}px ({out_med/src_med:.2f}x)"
                        )
            if evaluated_blocks > 0 and crushed_blocks > 0:
                penalty += min(0.50, 0.20 * crushed_blocks)

        # Hallucination length-blowup guard on raster segments
        if segments:
            for seg in segments:
                if not isinstance(seg, dict):
                    continue
                s_src = _norm_text(str(seg.get("text") or ""))
                s_tgt = _norm_text(str(seg.get("translated_text") or ""))
                if 2 <= len(s_src) <= 24 and len(s_tgt) > max(90, len(s_src) * 4):
                    penalty += 0.20
                    details.append(f"png header hallucination blowup: '{s_src}' -> {len(s_tgt)} chars")

        return round(max(0.0, 1.0 - penalty) * 100.0, 2), details

    if low == "pptx":
        # Check aligned sibling shapes on same slide don't diverge wildly
        with zipfile.ZipFile(str(out_path), "r") as zf:
            for name in sorted(zf.namelist()):
                if not (name.startswith("ppt/slides/slide") and name.endswith(".xml")):
                    continue
                root = ET.fromstring(zf.read(name))
                # Collect card font sizes grouped by y-off + width
                row_groups: dict[tuple[int, int], list[int]] = {}
                for sp in root.iter():
                    if not sp.tag.endswith("}sp"):
                        continue
                    off = None
                    ext = None
                    for el in sp.iter():
                        if el.tag.endswith("}off") and el.get("y"):
                            off = int(el.get("y", "0"))
                        elif el.tag.endswith("}ext") and el.get("cx"):
                            ext = int(el.get("cx", "0"))
                    if off is None or ext is None:
                        continue
                    sizes = [int(el.get("sz")) for el in sp.iter() if el.tag.endswith("}rPr") and (el.get("sz") or "").isdigit()]
                    if sizes:
                        row_groups.setdefault((round(off / 100000), round(ext / 100000)), []).append(min(sizes))
                for sizes in row_groups.values():
                    if len(sizes) >= 2 and max(sizes) / max(1, min(sizes)) > 1.15:
                        details.append(f"{name} sibling cards diverged: {min(sizes)}..{max(sizes)}")
                        return 80.0, details
        return 100.0, []

    return 100.0, []


def measure_residue(
    fixture: FixtureSpec, src_text: str, out_text: str
) -> tuple[float, float, float, list[str]]:
    """Measure CJK & Latin source-language residue (%).

    Returns ``(max_residue_pct, cjk_residue_pct, latin_residue_pct, details)``.
    """
    from infitrans.engine.verify import _count_source_residue

    details: list[str] = []
    out_n = _norm_text(out_text)
    if not out_n:
        return 100.0, 100.0, 100.0, ["output has no extractable text"]

    # 1. CJK / non-Latin script residue
    cjk_count, has_profile = _count_source_residue(out_n, fixture.source_lang, fixture.target_lang)
    cjk_pct = round(100.0 * cjk_count / max(1, len(out_n)), 3) if has_profile else 0.0
    if cjk_pct > 1.0:
        details.append(f"CJK residue {cjk_pct:.2f}% ({cjk_count} chars)")

    # 2. Latin-to-Vietnamese residue (for en -> vi), including mixed Vietnamese + untranslated English clauses (M4)
    latin_pct = 0.0
    if fixture.source_lang.lower() == "en" and fixture.target_lang.lower().startswith("vi"):
        # Exclude URLs, code tokens, expected entities
        cleaned = _AUTO_ENTITY_RE.sub(" ", out_text.replace("\xa0", " ").replace("\xad", "-"))
        src_clean_l = _norm_text(src_text).lower()
        for ent in fixture.expected_entities:
            cleaned = cleaned.replace(ent, " ")
        # Exclude pure monospace/code-like lines (e.g. `data WidgetCode = ...`)
        lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
        total_prose_chars = 0
        en_residue_chars = 0
        bad_samples: list[str] = []

        for ln in lines:
            if ln.startswith(("data ", "context:", "const ", "export ", "function ", "infitrans ")):
                continue
            words = re.findall(r"[A-Za-zÀ-ỹ]+", ln)
            if len(words) < 4:
                continue
            total_prose_chars += len(ln)
            has_vi = bool(_VI_DIACRITIC_RE.search(ln))
            en_sw = sum(1 for w in words if w.lower() in _EN_STOPWORDS)
            has_en_month = bool(_EN_MONTH_RE.search(ln))
            if (not has_vi and en_sw >= 2 and (en_sw / len(words)) >= 0.14) or (not has_vi and has_en_month):
                en_residue_chars += len(ln)
                if len(bad_samples) < 4:
                    bad_samples.append(ln[:48])
                continue

            # M4: Clause-level scan inside mixed Vietnamese+English lines (e.g. "Getting the Contexts Right, trang 19")
            clauses = [c.strip() for c in re.split(r"[,;:()\[\]–—|/]+", ln) if c.strip()]
            for cl in clauses:
                if _VI_DIACRITIC_RE.search(cl):
                    continue
                cwords = re.findall(r"[A-Za-z]+", cl)
                if len(cwords) < 4:
                    continue
                cl_sw = sum(1 for w in cwords if w.lower() in _EN_STOPWORDS)
                cl_month = bool(_EN_MONTH_RE.search(cl))
                cl_phrase = " ".join(cwords).lower()
                verbatim_src_phrase = len(cwords) >= 4 and cl_phrase in src_clean_l
                if (cl_sw >= 2 and (cl_sw / len(cwords)) >= 0.14) or cl_month or (verbatim_src_phrase and cl_sw >= 1):
                    en_residue_chars += len(cl)
                    if len(bad_samples) < 4:
                        bad_samples.append(cl[:48])

        if total_prose_chars > 0:
            latin_pct = round(100.0 * en_residue_chars / total_prose_chars, 3)

        # Also cross-check verify.check_latin_residue when available
        try:
            from infitrans.engine import verify as vmod

            if hasattr(vmod, "check_latin_residue"):
                lchk = vmod.check_latin_residue(out_n, fixture.source_lang, target_lang=fixture.target_lang)
                if not lchk.passed:
                    latin_pct = max(latin_pct, round((1.0 - float(lchk.score)) * 100.0, 2), 1.5)
                    details.append(f"verify.latin_residue: {lchk.detail}")
        except (ImportError, RuntimeError, ValueError, TypeError) as exc:
            logger.debug("verify.check_latin_residue skipped: %s", exc)

        if latin_pct > 1.0 and not any("Latin residue" in d for d in details):
            details.append(f"Latin residue {latin_pct:.2f}% ({'; '.join(bad_samples)})")

    return max(cjk_pct, latin_pct), cjk_pct, latin_pct, details


def measure_glossary_adherence(
    fixture: FixtureSpec, src_text: str, out_text: str
) -> tuple[float, list[str]]:
    """Measure % of applicable glossary terms present in output."""
    if not fixture.glossary:
        return 100.0, []
    src_l = _norm_text(src_text).lower()
    out_l = _norm_text(out_text).lower()
    applicable = [(s, t) for s, t in fixture.glossary if s.lower() in src_l]
    if not applicable:
        return 100.0, []
    missed = [f"{s} -> {t}" for s, t in applicable if t.lower() not in out_l]
    pct = round(100.0 * (len(applicable) - len(missed)) / len(applicable), 2)
    details = [f"missed glossary: {', '.join(missed[:5])}"] if missed else []
    return pct, details


def measure_metadata_leaks(
    fixture: FixtureSpec, src_text: str, out_path: Path, out_text: str
) -> tuple[int, list[str]]:
    """Count delimiter, pipe-tag, prompt instruction, internal tag, and PDF metadata leaks."""
    leaks: list[str] = []
    out_n = out_text.replace("\xa0", " ")

    if "|||" in out_n and "|||" not in src_text:
        leaks.append("batch delimiter '|||' leaked into output text")
    for m in _PIPE_TAG_LEAK_RE.finditer(out_n):
        leaks.append(f"pipe-tag leak: '{m.group(0)}'")
        if len(leaks) >= 6:
            break
    for m in _INTERNAL_TAG_LEAK_RE.finditer(out_n):
        tok = m.group(0)
        if _STRICT_ALWAYS_LEAK_RE.fullmatch(tok) or tok not in src_text:
            leaks.append(f"internal inline tag leak: '{tok}'")
            if len(leaks) >= 8:
                break
    for s in _PROMPT_LEAK_SUBSTRS:
        if s in out_n and s not in src_text:
            leaks.append(f"prompt instruction leak: '{s}'")

    if fixture.fmt.lower() == "pdf":
        from infitrans.engine.verify import check_pdf_metadata

        mchk = check_pdf_metadata(str(out_path), fixture.source_lang, target_lang=fixture.target_lang)
        if not mchk.passed:
            leaks.append(mchk.detail)

    return len(leaks), leaks


def evaluate_fixture_output(
    fixture: FixtureSpec,
    src_path: Path,
    out_path: Path,
    model: str,
    wall_secs: float,
    *,
    page_scope: str = "full",
    segments: list[dict[str, Any]] | None = None,
) -> FixtureMetrics:
    """Compute all quantitative publishing metrics and gate decisions for one output."""
    src_mb = round(src_path.stat().st_size / (1024 * 1024), 2) if src_path.exists() else 0.0
    out_mb = round(out_path.stat().st_size / (1024 * 1024), 2) if out_path.exists() else 0.0
    eff_segments = segments if segments is not None else _load_segments_sidecar(out_path)

    fm = FixtureMetrics(
        fixture_id=fixture.id,
        tier=fixture.tier,
        fmt=fixture.fmt,
        model=model,
        source_path=str(src_path),
        output_path=str(out_path),
        status="pass",
        page_scope=page_scope,
        source_size_mb=src_mb,
        output_size_mb=out_mb,
        wall_secs=round(wall_secs, 2),
    )

    src_text = _extract_document_text(src_path, fixture.fmt)
    out_text = _extract_document_text(out_path, fixture.fmt)

    # 1. Text overlaps & 2. Text-vector collisions (inset_y=0.06, per-page worst)
    if fixture.fmt == "pdf":
        ov_count, ov_hits = measure_pdf_text_overlaps(out_path, src_path)
        fm.text_overlap_pairs = ov_count
        if ov_hits:
            fm.diagnostics.extend(h[2] for h in ov_hits[:5])

        tv_worst, tv_total, tv_hits = measure_pdf_text_vector_collisions(
            out_path, src_path, inset_y_ratio=0.06
        )
        fm.new_text_vector_collisions = tv_worst
        fm.new_text_vector_collisions_total = tv_total
        if tv_hits:
            fm.diagnostics.extend(f"tv:{h[2]}" for h in tv_hits[:5])

    # 3. Page / canvas overflow
    ovf_count, ovf_details = measure_page_overflow(src_path, out_path, fixture.fmt)
    fm.page_overflow = ovf_count
    fm.diagnostics.extend(ovf_details)

    # 4. PIM (pixel invariance outside text mask / bit-exact embedded photo)
    pim_pct, photo_ok, pim_details = measure_pim(fixture, src_path, out_path)
    fm.pim_pct = pim_pct
    fm.embedded_photo_bit_exact = photo_ok
    fm.diagnostics.extend(pim_details)

    # 5. Entity fidelity (including order-sensitive sequence & embedded chart checks)
    ent_pct, ent_details = measure_entity_fidelity(fixture, src_text, out_text, segments=eff_segments)
    fm.entity_fidelity_pct = ent_pct
    fm.diagnostics.extend(ent_details)

    # 6. Style fidelity
    sty_pct, sty_details = measure_style_fidelity(fixture, src_path, out_path)
    fm.style_fidelity_pct = sty_pct
    fm.diagnostics.extend(sty_details)

    # 7. Scale harmony (PDF + PNG crushed headers + verify.scale_harmony/rhythm)
    scl_pct, scl_details = measure_scale_harmony(fixture, src_path, out_path, segments=eff_segments)
    fm.scale_harmony_pct = scl_pct
    fm.diagnostics.extend(scl_details)

    # 8. Residue (CJK & Latin)
    res_max, res_cjk, res_lat, res_details = measure_residue(fixture, src_text, out_text)
    fm.residue_pct = res_max
    fm.cjk_residue_pct = res_cjk
    fm.latin_residue_pct = res_lat
    fm.diagnostics.extend(res_details)

    # 9. Glossary adherence
    glo_pct, glo_details = measure_glossary_adherence(fixture, src_text, out_text)
    fm.glossary_adherence_pct = glo_pct
    fm.diagnostics.extend(glo_details)

    # 10. Metadata / delimiter / pipe-tag leaks
    leak_cnt, leak_details = measure_metadata_leaks(fixture, src_text, out_path, out_text)
    fm.metadata_leak_count = leak_cnt
    fm.diagnostics.extend(leak_details)

    # Also run native InfiTrans verifier for cross-check
    try:
        from infitrans.engine.verify import (
            verify_document,
            verify_epub,
            verify_ooxml,
            verify_plaintext,
        )

        vrep = None
        if fixture.fmt in ("pdf", "png"):
            vrep = verify_document(
                str(src_path), str(out_path), fixture.source_lang, target_lang=fixture.target_lang
            )
        elif fixture.fmt in ("docx", "xlsx", "pptx"):
            vrep = verify_ooxml(
                str(src_path), str(out_path), fixture.source_lang, target_lang=fixture.target_lang
            )
        elif fixture.fmt == "epub":
            vrep = verify_epub(
                str(src_path), str(out_path), fixture.source_lang, target_lang=fixture.target_lang
            )
        elif fixture.fmt in ("md", "txt", "csv"):
            vrep = verify_plaintext(
                str(src_path), str(out_path), fixture.source_lang, target_lang=fixture.target_lang
            )
        if vrep is not None:
            fm.verify_passed = vrep.passed
            fm.verify_score = round(vrep.score, 4)
            for chk in vrep.checks:
                if not chk.passed:
                    fm.diagnostics.append(f"verify.{chk.name}: {chk.detail}")
    except Exception as exc:  # noqa: BLE001
        fm.diagnostics.append(f"verify hook error: {exc}")

    # Hybrid PDF embedded text-bearing chart check
    if fixture.fmt == "pdf" and fixture.embedded_text_chart_present:
        import pymupdf

        try:
            with pymupdf.open(str(src_path)) as sdoc, pymupdf.open(str(out_path)) as odoc:
                s_hashes = {
                    _image_pixel_sha256(sdoc.extract_image(info[0])["image"])
                    for info in sdoc[0].get_images(full=True)
                    if sdoc.extract_image(info[0]).get("image")
                }
                o_hashes = {
                    _image_pixel_sha256(odoc.extract_image(info[0])["image"])
                    for info in odoc[0].get_images(full=True)
                    if odoc.extract_image(info[0]).get("image")
                }
                # Chart pixels should differ from source (translated), while photo pixels stay identical
                non_photo_src = s_hashes - ({fixture.invariant_pdf_photo_sha256} if fixture.invariant_pdf_photo_sha256 else set())
                fm.embedded_chart_translated = bool(non_photo_src and not non_photo_src.issubset(o_hashes))
        except (OSError, RuntimeError, ValueError):
            fm.embedded_chart_translated = None

    # ── Gate Checks ──────────────────────────────────────────────────────────
    def _fail(metric: str, val: Any, thresh: str, detail: str) -> None:
        fm.failed_gates.append(
            GateFailure(
                metric=metric,
                value=val,
                threshold=thresh,
                owner=route_failure_owner(fixture.fmt, metric),
                detail=detail,
            )
        )

    if fm.text_overlap_pairs > GATE_THRESHOLDS["text_overlap_pairs_max"]:
        _fail("text_overlap_pairs", fm.text_overlap_pairs, "== 0", f"{fm.text_overlap_pairs} overlapping text pairs")
    if fm.new_text_vector_collisions > GATE_THRESHOLDS["new_text_vector_collisions_max"]:
        _fail("new_text_vector_collisions", fm.new_text_vector_collisions, "== 0", f"worst page has {fm.new_text_vector_collisions} new text-vector collisions (total {fm.new_text_vector_collisions_total})")
    if fm.page_overflow > GATE_THRESHOLDS["page_overflow_max"]:
        _fail("page_overflow", fm.page_overflow, "== 0", "; ".join(ovf_details[:2]) or "page/canvas overflow")
    if fm.pim_pct is not None and fm.pim_pct < GATE_THRESHOLDS["pim_min"]:
        _fail("pim_pct", fm.pim_pct, "== 100.0%", "; ".join(pim_details[:2]) or f"PIM={fm.pim_pct}%")
    if fm.entity_fidelity_pct < GATE_THRESHOLDS["entity_fidelity_min"]:
        _fail("entity_fidelity_pct", fm.entity_fidelity_pct, "== 100.0%", "; ".join(ent_details[:2]))
    if fm.style_fidelity_pct < GATE_THRESHOLDS["style_fidelity_min"]:
        _fail("style_fidelity_pct", fm.style_fidelity_pct, ">= 90.0%", "; ".join(sty_details[:2]))
    if fm.scale_harmony_pct < GATE_THRESHOLDS["scale_harmony_min"]:
        _fail("scale_harmony_pct", fm.scale_harmony_pct, ">= 90.0%", "; ".join(scl_details[:2]))
    if fm.residue_pct > GATE_THRESHOLDS["residue_max"]:
        _fail("residue_pct", fm.residue_pct, "<= 1.0%", "; ".join(res_details[:2]))
    if fm.glossary_adherence_pct < GATE_THRESHOLDS["glossary_adherence_min"]:
        _fail("glossary_adherence_pct", fm.glossary_adherence_pct, "== 100.0%", "; ".join(glo_details[:2]))
    if fm.metadata_leak_count > GATE_THRESHOLDS["metadata_leak_max"]:
        _fail("metadata_leak_count", fm.metadata_leak_count, "== 0", "; ".join(leak_details[:2]))
    # M5/H7: PDF file-size bloat guard (catches eager 17-19 MB font embedding bloat)
    if fixture.fmt == "pdf" and fm.output_size_mb > 0.0:
        max_allowed_mb = max(
            GATE_THRESHOLDS["pdf_bloat_floor_mb"],
            round(fm.source_size_mb * GATE_THRESHOLDS["pdf_bloat_max_ratio"], 2),
        )
        if fm.output_size_mb > max_allowed_mb:
            _fail(
                "output_size_mb",
                fm.output_size_mb,
                f"<= {max_allowed_mb:.2f} MB",
                f"PDF bloated to {fm.output_size_mb:.2f} MB vs source {fm.source_size_mb:.2f} MB",
            )

    fm.gates_passed = len(fm.failed_gates) == 0
    fm.status = "pass" if fm.gates_passed else "fail"
    return fm


# ── Side-by-Side Visual Comparison Panel Renderer ────────────────────────────


def _render_pdf_redline_overlay(
    src_pdf: Path, out_pdf: Path, page_idx: int, dpi: int = 150
) -> Image.Image:
    """Render an annotated Redline Diff overlay for one PDF page (Green/Yellow/Red)."""
    import pymupdf

    with pymupdf.open(str(src_pdf)) as sdoc, pymupdf.open(str(out_pdf)) as odoc:
        sp = sdoc[page_idx]
        op = odoc[page_idx]
        s_im = Image.open(io.BytesIO(sp.get_pixmap(dpi=dpi).tobytes("png"))).convert("RGB")
        o_im = Image.open(io.BytesIO(op.get_pixmap(dpi=dpi).tobytes("png"))).convert("RGB")
        if o_im.size != s_im.size:
            o_im = o_im.resize(s_im.size, Image.LANCZOS)
        s_arr = np.asarray(s_im, dtype=np.int16)
        o_arr = np.asarray(o_im, dtype=np.int16)

        diff = np.abs(s_arr - o_arr).max(axis=-1) > 12
        base = (0.72 * o_arr.astype(np.float32) + 0.28 * 255.0).astype(np.uint8)
        overlay = base.copy()
        # Green tint for invariant pixels
        inv = ~diff
        overlay[inv] = (0.82 * overlay[inv].astype(np.float32) + 0.18 * np.array([0, 230, 118])).astype(np.uint8)
        # Yellow tint for modified text pixels
        overlay[diff] = (0.60 * overlay[diff].astype(np.float32) + 0.40 * np.array([255, 214, 0])).astype(np.uint8)

        im_out = Image.fromarray(overlay)
        draw = ImageDraw.Draw(im_out)
        scale = dpi / 72.0

        # Draw bright red boxes around any overlap or text-vector collision defects
        _, ov_hits = measure_pdf_text_overlaps(out_pdf, src_pdf)
        _, _, tv_hits = measure_pdf_text_vector_collisions(out_pdf, src_pdf, inset_y_ratio=0.06)
        for pno, (x0, y0, x1, y1), _ in ov_hits + tv_hits:
            if pno == page_idx:
                draw.rectangle(
                    (x0 * scale - 2, y0 * scale - 2, x1 * scale + 2, y1 * scale + 2),
                    outline=(255, 23, 68),
                    width=3,
                )
        return im_out


def render_comparison_panels(
    fixture: FixtureSpec,
    src_path: Path,
    model_outputs: dict[str, tuple[Path | None, FixtureMetrics]],
    panels_dir: Path,
    *,
    dpi: int = 130,
    max_pages: int = 4,
    flagged_dir: Path | None = None,
    model_page_maps: dict[str, dict[int, int]] | None = None,
) -> list[str]:
    """Render side-by-side PNG panels: ``Original | model_1 | model_2 | Redline Diff``."""
    if fixture.fmt not in ("pdf", "png"):
        return []
    panels_dir.mkdir(parents=True, exist_ok=True)
    saved: list[str] = []
    models = list(model_outputs.keys())
    header_h = 44
    f_hdr = _pil_font("sans_bold", 16)

    def _compose_row(tiles: list[tuple[str, Image.Image]], out_png: Path) -> None:
        # Normalize height to match Original tile (cap width per tile at 760px)
        orig_w, orig_h = tiles[0][1].size
        scale = min(1.0, 720.0 / max(1, orig_w))
        tw = max(240, round(orig_w * scale))
        th = max(240, round(orig_h * scale))
        pad = 12
        total_w = len(tiles) * tw + (len(tiles) + 1) * pad
        total_h = header_h + th + pad * 2
        canvas = Image.new("RGB", (total_w, total_h), (24, 28, 36))
        draw = ImageDraw.Draw(canvas)

        for idx, (label, img) in enumerate(tiles):
            x = pad + idx * (tw + pad)
            resized = img.convert("RGB").resize((tw, th), Image.LANCZOS)
            hdr_bg = (30, 64, 175) if idx == 0 else ((21, 128, 61) if "PASS" in label else ((185, 28, 28) if "FAIL" in label else (51, 65, 85)))
            draw.rectangle((x, pad, x + tw, pad + header_h - 4), fill=hdr_bg)
            draw.text((x + 10, pad + 10), label[:64], fill=(255, 255, 255), font=f_hdr)
            canvas.paste(resized, (x, pad + header_h))
        canvas.save(str(out_png), format="PNG")

    any_failed = any(not m.gates_passed for _, m in model_outputs.values())

    if fixture.fmt == "png":
        src_im = Image.open(src_path).convert("RGB")
        tiles: list[tuple[str, Image.Image]] = [("Original", src_im)]
        diff_im: Image.Image | None = None
        diff_label = "Redline Diff"

        for mname in models:
            opath, fm = model_outputs[mname]
            if opath and opath.exists():
                oim = Image.open(opath).convert("RGB")
                tag = "PASS" if fm.gates_passed else "FAIL"
                tiles.append((f"{mname} [{tag}] {fm.wall_secs:.1f}s", oim))
                if diff_im is None or not fm.gates_passed:
                    from infitrans.engine.layout_preservation.redline import (
                        compute_redline_metrics,
                        read_png_redline_metadata,
                    )

                    seams, tmask = read_png_redline_metadata(opath)
                    rep = compute_redline_metrics(src_path, opath, seams=seams, text_mask=tmask)
                    diff_im = Image.fromarray(rep.diff_overlay)
                    diff_label = f"Redline ({mname}) PIM={rep.pim * 100:.1f}%"
            else:
                tiles.append((f"{mname} [ERR]", Image.new("RGB", src_im.size, (60, 20, 20))))
        if diff_im is not None:
            tiles.append((diff_label, diff_im))

        panel_path = panels_dir / f"{fixture.id}_p1.png"
        _compose_row(tiles, panel_path)
        saved.append(str(panel_path))
        if any_failed and flagged_dir is not None:
            flagged_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(panel_path, flagged_dir / panel_path.name)
        return saved

    # PDF page-by-page panels
    import pymupdf

    with pymupdf.open(str(src_path)) as sdoc:
        n_pages = len(sdoc)
    if fixture.e4b_pages:
        page_indices = [p for p in fixture.e4b_pages if 0 <= p < n_pages][:max_pages]
    else:
        page_indices = list(range(min(n_pages, max_pages)))
        if n_pages > max_pages and (n_pages - 1) not in page_indices:
            page_indices[-1] = n_pages - 1

    for pno in page_indices:
        with pymupdf.open(str(src_path)) as sdoc:
            src_im = Image.open(io.BytesIO(sdoc[pno].get_pixmap(dpi=dpi).tobytes("png"))).convert("RGB")
        tiles = [(f"Original p{pno + 1}/{n_pages}", src_im)]
        diff_im = None
        diff_label = f"Redline Diff p{pno + 1}"

        for mname in models:
            opath, fm = model_outputs[mname]
            pmap = (model_page_maps or {}).get(mname)
            mapped_pno = pmap.get(pno, -1) if pmap is not None else pno
            if opath and opath.exists() and mapped_pno >= 0:
                with pymupdf.open(str(opath)) as odoc:
                    if mapped_pno < len(odoc):
                        oim = Image.open(io.BytesIO(odoc[mapped_pno].get_pixmap(dpi=dpi).tobytes("png"))).convert("RGB")
                        odoc_len = len(odoc)
                    else:
                        oim = Image.new("RGB", src_im.size, (80, 20, 20))
                        odoc_len = 0
                tag = "PASS" if fm.gates_passed else "FAIL"
                tiles.append((f"{mname} [{tag}] {fm.wall_secs:.1f}s", oim))
                if (diff_im is None or not fm.gates_passed) and pmap is None and pno < odoc_len:
                    diff_im = _render_pdf_redline_overlay(src_path, opath, pno, dpi=dpi)
                    diff_label = f"Redline ({mname}) ov={fm.text_overlap_pairs} tv={fm.new_text_vector_collisions}"
            else:
                tiles.append((f"{mname} [ERR]", Image.new("RGB", src_im.size, (60, 20, 20))))
        if diff_im is not None:
            tiles.append((diff_label, diff_im))

        panel_path = panels_dir / f"{fixture.id}_p{pno + 1}.png"
        _compose_row(tiles, panel_path)
        saved.append(str(panel_path))
        if any_failed and flagged_dir is not None:
            flagged_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(panel_path, flagged_dir / panel_path.name)
    return saved


# ── Deterministic Offline Mock Translator (for CI & Harness Verification) ────


def _mock_translate_line(text: str, target_lang: str, glossary: dict[str, str]) -> str:
    """Produce deterministic, natural Vietnamese text preserving inline tags, entities, and glossary."""
    if not text or not text.strip():
        return text

    # Preserve code-like lines verbatim
    stripped = text.strip()
    if stripped.startswith(("data ", "context:", "const ", "export ", "function ", "infitrans ")):
        return text

    # Preserve exact tags (<tag0>, <b>, <i>, <code>, <sup>, <c1>, etc.)
    tag_tokens: list[str] = []

    def _stash(m: re.Match[str]) -> str:
        idx = len(tag_tokens)
        tag_tokens.append(m.group(0))
        return f"__TAG_{idx}__"

    work = re.sub(r"</?(?:tag\d+|b|i|code|sup|sub|c\d+|strong|em)/?>", _stash, text)

    # Extract invariant entities (numbers, currencies, URLs, codes) to guarantee 100% fidelity
    kept_entities: list[str] = []
    for m in _AUTO_ENTITY_RE.finditer(work):
        tok = m.group(0).rstrip(".,;:")
        if tok and tok not in kept_entities:
            kept_entities.append(tok)
    for ident in ("WidgetCode", "GizmoCode", "ProductCode", "Order-Taking", "SSO", "SAML", "TLS 1.3", "REQ-01", "REQ-02", "REQ-03", "800x1100", "get_metrics()", "pipeline.run", "infitrans translate", "2025", "1894", "24.5pt", "118", "42", "Q4 2025", "FY2024", "FY2025"):
        if ident in work and ident not in kept_entities:
            kept_entities.append(ident)

    # Apply glossary terms deterministically
    gloss_hits: list[str] = []
    for src_t, tgt_t in glossary.items():
        if src_t.lower() in work.lower() and tgt_t not in gloss_hits:
            gloss_hits.append(tgt_t)

    # Pure numeric/entity line? Return verbatim
    alpha_only = re.sub(r"__TAG_\d+__", "", work)
    alpha_only = _AUTO_ENTITY_RE.sub("", alpha_only)
    if not re.search(r"[A-Za-z\u3040-\u9fff]", alpha_only):
        out = work
    else:
        # Build realistic Vietnamese translation proportional to source length
        vi_bank = [
            "Nội dung trình bày chuẩn xuất bản",
            "Hệ thống xử lý tài liệu đa ngôn ngữ",
            "Bản dịch tiếng Việt đảm bảo bố cục",
            "Kiến trúc thiết kế rõ ràng và nhất quán",
            "Báo cáo tổng hợp số liệu tài chính định kỳ",
            "Quy trình kiểm định chất lượng tự động",
        ]
        h = int(hashlib.sha256(stripped.encode("utf-8")).hexdigest()[:8], 16)
        base = vi_bank[h % len(vi_bank)]
        # Scale phrase length gently to match short labels vs paragraphs
        src_len = max(4, len(stripped))
        if src_len <= 18:
            body = " ".join(base.split()[:2])
        elif src_len <= 45:
            body = base
        else:
            body = f"{base} giúp duy trì cấu trúc trang và độ rõ nét."

        parts = []
        if gloss_hits:
            parts.append(" ".join(gloss_hits))
        parts.append(body)
        if kept_entities:
            parts.append(" ".join(kept_entities))
        out = " ".join(parts)

    # Re-inject preserved tags cleanly
    if tag_tokens:
        # Wrap opening/closing pairs cleanly if present
        opens = [t for t in tag_tokens if not t.startswith("</") and not t.endswith("/>")]
        closes = [t for t in tag_tokens if t.startswith("</")]
        self_c = [t for t in tag_tokens if t.endswith("/>")]
        if opens and closes and len(opens) == len(closes):
            out = f"{''.join(opens)}{out}{''.join(closes)}"
        elif self_c:
            out = f"{''.join(self_c)} {out}"
    return out


async def _run_fixture_inprocess(
    fixture: FixtureSpec,
    src_path: Path,
    out_dir: Path,
    model: str,
    *,
    offline_mock: bool = False,
    layout_mode: str = "publish",
) -> tuple[Path | None, float, str | None]:
    """Execute one fixture through ``Orchestrator.translate_file``."""
    from infitrans.cache import TranslationCache
    from infitrans.config import settings
    from infitrans.engine.orchestrator import Orchestrator
    from infitrans.engine.translator import Translator
    from infitrans.llm.factory import create_llm_client
    from infitrans.ollama.model_manager import ModelManager
    from infitrans.utils.file_detect import detect_file_type

    ftype = detect_file_type(str(src_path))
    if not ftype:
        return None, 0.0, f"UNSUPPORTED_FILE_TYPE:{fixture.fmt}"

    out_dir.mkdir(parents=True, exist_ok=True)
    ext = ".png" if fixture.fmt == "png" else src_path.suffix
    out_path = out_dir / f"{fixture.id}_{fixture.target_lang}{ext}"

    # Always isolate cache per run so comparative benchmarks measure true model output
    tmp_cache_dir = tempfile.mkdtemp(prefix=f"infitrans_bench_{fixture.id}_")
    iso_cache = TranslationCache(Path(tmp_cache_dir) / "cache.db")
    iso_cache.init_db()

    import infitrans.cache as cache_mod
    import infitrans.engine.translator as tr_mod

    orig_get_cache = tr_mod.get_cache
    orig_cache_get = cache_mod.get_cache
    tr_mod.get_cache = lambda _p=None: iso_cache
    cache_mod.get_cache = lambda _p=None: iso_cache

    glossary_list = [{"source": s, "target": t} for s, t in fixture.glossary] if fixture.glossary else None
    glossary_map = dict(fixture.glossary)

    # Ensure Ollama URL points to local host when not running in Docker
    if settings.OLLAMA_URL == "http://ollama:11434":
        settings.OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")

    settings.MODEL = model
    settings.MODEL_VISION = model
    settings.SOURCE_LANG = fixture.source_lang
    settings.TARGET_LANG = fixture.target_lang

    try:
        if offline_mock:
            from unittest.mock import AsyncMock, MagicMock

            async def _fake_generate(prompt: str, **kwargs: Any) -> str:
                system = str(kwargs.get("system") or "")
                combined = system + "\n" + prompt
                if "TERMINOLOGY LOCK TASK" in combined or "document_brief" in combined:
                    return json.dumps(
                        {
                            "document_brief": "Technical & financial publishing document.",
                            "auto_glossary": [{"source": s, "target": t} for s, t in fixture.glossary],
                        },
                        ensure_ascii=False,
                    )
                if "concise" in combined.lower() and "max_chars" in combined.lower():
                    # Concise rephrase response
                    ids = re.findall(r'"id"\s*:\s*(\d+)', prompt) or re.findall(r"\[(\d+)\]", prompt)
                    return json.dumps({i: "Bản dịch gọn" for i in ids}, ensure_ascii=False)
                # Structured unit prompt: [0] "text"
                unit_matches = re.findall(r'^\s*\[(\d+)\]\s*"(.*)"\s*$', prompt, flags=re.MULTILINE)
                if unit_matches:
                    out_obj = {}
                    for uid, raw_txt in unit_matches:
                        unesc = raw_txt.replace('\\"', '"')
                        out_obj[uid] = _mock_translate_line(unesc, fixture.target_lang, glossary_map)
                    return json.dumps(out_obj, ensure_ascii=False)
                # JSON-only context/classification call
                if "JSON" in system and "|||" not in prompt and not unit_matches:
                    return json.dumps({"domain": fixture.domain, "style": "formal"})
                # Batch delimiter '|||'
                if "|||" in prompt:
                    parts = prompt.split("|||")
                    return "|||".join(_mock_translate_line(p, fixture.target_lang, glossary_map) for p in parts)
                return _mock_translate_line(prompt, fixture.target_lang, glossary_map)

            client = MagicMock()
            client.generate = AsyncMock(side_effect=_fake_generate)
            client.health_check = AsyncMock(return_value=True)
            client.list_models = AsyncMock(return_value=[model])
            model_manager = MagicMock()
            model_manager.ensure_model = AsyncMock()
        else:
            client = create_llm_client()
            model_manager = ModelManager(client)

        translator = Translator(
            client=client,
            model=model,
            max_concurrent=settings.MAX_CONCURRENT_BATCHES,
        )
        orchestrator = Orchestrator(
            model_manager=model_manager,
            translator=translator,
            model=model,
        )

        # Pass new kwargs conditionally so Phase A works before @core-parity lands them!
        import inspect

        sig = inspect.signature(orchestrator.translate_file)
        extra_kw: dict[str, Any] = {}
        if "model" in sig.parameters:
            extra_kw["model"] = model
        if "layout_mode" in sig.parameters:
            extra_kw["layout_mode"] = layout_mode
        if "translate_embedded_images" in sig.parameters and fixture.translate_embedded_images:
            extra_kw["translate_embedded_images"] = True
        if "vision_model" in sig.parameters:
            extra_kw["vision_model"] = model
        if "vision_lane" in sig.parameters:
            extra_kw["vision_lane"] = "measure"

        t0 = time.perf_counter()
        result = await orchestrator.translate_file(
            file_path=str(src_path),
            file_type=ftype,
            job_id=f"bench-{fixture.id}",
            output_path=str(out_path),
            glossary=glossary_list,
            domain_code=fixture.domain,
            source_lang=fixture.source_lang,
            target_lang=fixture.target_lang,
            **extra_kw,
        )
        wall = time.perf_counter() - t0
        actual_out = result.get("output_path") if isinstance(result, dict) else str(out_path)
        if not actual_out or not os.path.isfile(actual_out):
            return None, wall, f"No output produced: {result}"
        # Save segment metadata sidecar for H3 embedded-diagram & raster sanity verification
        if isinstance(result, dict):
            segs = result.get("segments") or result.get("_segments")
            if isinstance(segs, list):
                slim_segs = [
                    {
                        "text": s.get("text", ""),
                        "translated_text": s.get("translated_text", ""),
                        "type": s.get("type", ""),
                        "location": s.get("location", ""),
                    }
                    for s in segs
                    if isinstance(s, dict)
                ]
                Path(f"{actual_out}.segments.json").write_text(
                    json.dumps(slim_segs, ensure_ascii=False), encoding="utf-8"
                )
        return Path(actual_out), wall, None
    except Exception as exc:  # noqa: BLE001
        return None, 0.0, f"{type(exc).__name__}: {exc}"
    finally:
        tr_mod.get_cache = orig_get_cache
        cache_mod.get_cache = orig_cache_get
        iso_cache.close()
        shutil.rmtree(tmp_cache_dir, ignore_errors=True)


def _slice_pdf_pages(src_pdf: Path, pages: tuple[int, ...], dest_pdf: Path) -> Path:
    """Create a temporary PDF excerpt containing only 0-indexed ``pages``."""
    import pymupdf

    with pymupdf.open(str(src_pdf)) as src_doc:
        out_doc = pymupdf.open()
        for pno in pages:
            if 0 <= pno < len(src_doc):
                out_doc.insert_pdf(src_doc, from_page=pno, to_page=pno)
        out_doc.save(str(dest_pdf))
        out_doc.close()
    return dest_pdf


# ── Scorecard Generators (JSON + Markdown) ───────────────────────────────────


def write_scorecards(
    report_dir: Path,
    results: list[FixtureMetrics],
    models: list[str],
    tiers: list[int],
    offline_mock: bool,
) -> tuple[Path, Path]:
    """Write ``scorecard.json`` and ``scorecard.md`` to ``report_dir``."""
    report_dir.mkdir(parents=True, exist_ok=True)
    json_path = report_dir / "scorecard.json"
    md_path = report_dir / "scorecard.md"

    # Aggregate per-model & per-tier stats
    model_summary: dict[str, dict[str, Any]] = {}
    for m in models:
        rows = [r for r in results if r.model == m and r.status != "skipped"]
        passed = sum(1 for r in rows if r.status == "pass")
        failed = sum(1 for r in rows if r.status in ("fail", "error"))
        model_summary[m] = {
            "total": len(rows),
            "passed": passed,
            "failed": failed,
            "pass_rate_pct": round(100.0 * passed / max(1, len(rows)), 1),
            "total_wall_secs": round(sum(r.wall_secs for r in rows), 2),
            "total_overlaps": sum(r.text_overlap_pairs for r in rows),
            "worst_tv_collisions": max((r.new_text_vector_collisions for r in rows), default=0),
            "max_residue_pct": max((r.residue_pct for r in rows), default=0.0),
            "min_entity_fidelity_pct": min((r.entity_fidelity_pct for r in rows), default=100.0),
            "min_style_fidelity_pct": min((r.style_fidelity_pct for r in rows), default=100.0),
            "total_metadata_leaks": sum(r.metadata_leak_count for r in rows),
        }

    payload = {
        "generated_at": datetime.now(UTC).isoformat(),
        "mode": "offline-mock" if offline_mock else "live-ollama",
        "models": models,
        "tiers": tiers,
        "gate_thresholds": GATE_THRESHOLDS,
        "model_summary": model_summary,
        "results": [asdict(r) for r in results],
    }
    json_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    # Build Markdown Scorecard
    excerpt_notes = sorted(
        {
            f"`{r.fixture_id}` (`{r.model}`: {r.page_scope})"
            for r in results
            if r.page_scope.startswith("excerpt")
        }
    )
    lines: list[str] = [
        "# Publishing-Grade Layout & Gemma-4 Parity Scorecard",
        "",
        f"- **Generated:** `{payload['generated_at']}`",
        f"- **Mode:** `{payload['mode']}`",
        f"- **Models:** `{', '.join(models)}`",
        f"- **Tiers:** `{', '.join(str(t) for t in tiers)}`",
        f"- **Excerpted Scopes:** {', '.join(excerpt_notes) if excerpt_notes else 'None (all full documents)'}",
        "",
        "## Executive Summary by Model",
        "",
        "| Model | Pass / Total | Pass Rate | Wall (s) | Overlaps | Worst TV (`0.06`) | Max PDF MB | Min Entity | Min Style | Max Residue | Meta Leaks |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for m in models:
        s = model_summary[m]
        max_pdf_mb = max((r.output_size_mb for r in results if r.model == m and r.fmt == "pdf"), default=0.0)
        lines.append(
            f"| `{m}` | {s['passed']}/{s['total']} | {s['pass_rate_pct']}% | {s['total_wall_secs']}s | "
            f"{s['total_overlaps']} | {s['worst_tv_collisions']} | {max_pdf_mb:.2f} | {s['min_entity_fidelity_pct']}% | "
            f"{s['min_style_fidelity_pct']}% | {s['max_residue_pct']}% | {s['total_metadata_leaks']} |"
        )

    for tier in sorted(set(tiers)):
        tier_rows = [r for r in results if r.tier == tier]
        if not tier_rows:
            continue
        lines.extend(
            [
                "",
                f"## Tier {tier} Results",
                "",
                "| Fixture | Fmt | Model | Scope | Size (MB) | Status | Overlap | TV (`0.06`) | Ovf | PIM | Entity | Style | Harmony | Residue | Glossary | Leaks | Wall |",
                "|---|---|---|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for r in tier_rows:
            pim_s = f"{r.pim_pct:.1f}%" if r.pim_pct is not None else "n/a"
            st = {"pass": "PASS", "fail": "FAIL", "error": "ERR", "skipped": "SKIP"}.get(r.status, r.status)
            lines.append(
                f"| `{r.fixture_id}` | {r.fmt} | `{r.model}` | {r.page_scope} | {r.output_size_mb:.2f} | **{st}** | {r.text_overlap_pairs} | "
                f"{r.new_text_vector_collisions} | {r.page_overflow} | {pim_s} | "
                f"{r.entity_fidelity_pct:.1f}% | {r.style_fidelity_pct:.1f}% | {r.scale_harmony_pct:.1f}% | "
                f"{r.residue_pct:.2f}% | {r.glossary_adherence_pct:.1f}% | {r.metadata_leak_count} | {r.wall_secs:.1f}s |"
            )

    # Actionable Failure Diagnostics routed to Owning Workers
    failures = [r for r in results if r.status in ("fail", "error")]
    lines.extend(["", "## Failure Diagnostics & Owner Routing", ""])
    if not failures:
        lines.append("All executed fixtures passed 100% of publishing quality gates.")
    else:
        for r in failures:
            lines.append(f"### `{r.fixture_id}` on `{r.model}` ({r.status.upper()})")
            if r.error:
                lines.append(f"- **Error:** `{r.error}`")
            for gf in r.failed_gates:
                lines.append(
                    f"- **{gf.owner}** — `{gf.metric}` = `{gf.value}` (gate `{gf.threshold}`): {gf.detail}"
                )
            if r.panel_paths:
                lines.append(f"- **Panels:** {', '.join(f'`{p}`' for p in r.panel_paths)}")
            lines.append("")

    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return json_path, md_path


# ── Main Suite Orchestrator & CLI ────────────────────────────────────────────


def run_suite(
    *,
    models: list[str],
    tiers: list[int],
    report_dir: Path,
    offline_mock: bool = False,
    fixture_ids: set[str] | None = None,
    e4b_subset: bool = False,
    layout_mode: str = "publish",
    flagged_dir: Path | None = None,
    subprocess_isolation: bool = False,
    timeout_secs: int = 600,
) -> tuple[list[FixtureMetrics], Path, Path]:
    """Run the publishing layout benchmark suite and emit scorecards + visual panels."""
    fixtures_dir = report_dir / "fixtures"
    outputs_dir = report_dir / "outputs"
    panels_dir = report_dir / "panels"
    all_specs = generate_all_fixtures(fixtures_dir)

    selected = [
        sp for sp in all_specs
        if sp.tier in tiers and (fixture_ids is None or sp.id in fixture_ids)
    ]

    # M5: Purge stale panels for selected fixtures (or entire panels_dir on full run) so no [ERR]/[FAIL] panels linger
    if panels_dir.exists():
        if fixture_ids is None and set(tiers) == {1, 2, 3}:
            for stale_png in panels_dir.glob("*.png"):
                stale_png.unlink(missing_ok=True)
        else:
            for sp in selected:
                for stale_png in panels_dir.glob(f"{sp.id}_p*.png"):
                    stale_png.unlink(missing_ok=True)

    all_results: list[FixtureMetrics] = []
    by_fixture: dict[str, dict[str, tuple[Path | None, FixtureMetrics]]] = {}

    for sp in selected:
        if not sp.path.exists():
            for m in models:
                fm = FixtureMetrics(
                    fixture_id=sp.id, tier=sp.tier, fmt=sp.fmt, model=m,
                    source_path=str(sp.path), output_path=None, status="error",
                    gates_passed=False, error=f"Missing fixture file: {sp.path}",
                )
                all_results.append(fm)
            continue

        total_src_pages: int | None = None
        if sp.fmt == "pdf":
            import pymupdf

            with pymupdf.open(str(sp.path)) as sdoc_cnt:
                total_src_pages = len(sdoc_cnt)

        by_fixture[sp.id] = {}
        for m in models:
            is_compact = "e4b" in m.lower() or "e2b" in m.lower()
            if e4b_subset and is_compact and not sp.e4b_representative:
                continue

            src_for_run = sp.path
            page_scope = f"full ({total_src_pages}p)" if total_src_pages is not None else "full"
            tmp_excerpt_dir = None
            if e4b_subset and is_compact and sp.e4b_pages and sp.fmt == "pdf":
                tmp_excerpt_dir = tempfile.mkdtemp(prefix=f"bench_excerpt_{sp.id}_")
                src_for_run = _slice_pdf_pages(
                    sp.path, sp.e4b_pages, Path(tmp_excerpt_dir) / f"{sp.id}_excerpt.pdf"
                )
                p_list = ",".join(f"p{p + 1}" for p in sp.e4b_pages)
                page_scope = f"excerpt {p_list} ({len(sp.e4b_pages)}/{total_src_pages or '?'}p)"

            safe_m = re.sub(r"[^a-zA-Z0-9._-]+", "_", m)
            m_out_dir = outputs_dir / safe_m

            try:
                if subprocess_isolation and not offline_mock:
                    out_p, wall, err = _run_worker_subprocess(
                        sp, src_for_run, m_out_dir, m, layout_mode=layout_mode, timeout_secs=timeout_secs
                    )
                else:
                    out_p, wall, err = asyncio.run(
                        _run_fixture_inprocess(
                            sp, src_for_run, m_out_dir, m,
                            offline_mock=offline_mock, layout_mode=layout_mode,
                        )
                    )

                if err and err.startswith("UNSUPPORTED_FILE_TYPE:"):
                    fm = FixtureMetrics(
                        fixture_id=sp.id, tier=sp.tier, fmt=sp.fmt, model=m,
                        source_path=str(src_for_run), output_path=None, status="skipped",
                        page_scope=page_scope, wall_secs=round(wall, 2), gates_passed=True, error=err,
                    )
                elif err or out_p is None:
                    fm = FixtureMetrics(
                        fixture_id=sp.id, tier=sp.tier, fmt=sp.fmt, model=m,
                        source_path=str(src_for_run), output_path=None, status="error",
                        page_scope=page_scope, wall_secs=round(wall, 2), gates_passed=False, error=err or "no output",
                    )
                else:
                    fm = evaluate_fixture_output(sp, src_for_run, out_p, m, wall, page_scope=page_scope)
            finally:
                if tmp_excerpt_dir:
                    shutil.rmtree(tmp_excerpt_dir, ignore_errors=True)

            all_results.append(fm)
            by_fixture[sp.id][m] = (out_p if fm.status != "error" else None, fm)
            pim_str = f"{fm.pim_pct:.1f}%" if fm.pim_pct is not None else "n/a"
            print(
                f"  [T{sp.tier}] {sp.id:34s} | {m:16s} | {fm.status.upper():4s} | "
                f"ov={fm.text_overlap_pairs} tv={fm.new_text_vector_collisions} ovf={fm.page_overflow} "
                f"pim={pim_str} ent={fm.entity_fidelity_pct:.0f}% sty={fm.style_fidelity_pct:.0f}% "
                f"harm={fm.scale_harmony_pct:.0f}% res={fm.residue_pct:.2f}% leaks={fm.metadata_leak_count} "
                f"({fm.wall_secs:.1f}s)",
                flush=True,
            )
            if fm.failed_gates:
                for gf in fm.failed_gates:
                    print(f"      -> FAIL [{gf.owner}] {gf.metric}={gf.value} ({gf.threshold}): {gf.detail}", flush=True)
            elif fm.error:
                print(f"      -> ERR: {fm.error}", flush=True)

        # Render side-by-side comparison panels across executed models for this fixture
        if sp.fmt in ("pdf", "png") and any(p is not None for p, _ in by_fixture[sp.id].values()):
            pmaps: dict[str, dict[int, int]] = {}
            for m_k in by_fixture[sp.id]:
                if e4b_subset and ("e4b" in m_k.lower() or "e2b" in m_k.lower()) and sp.e4b_pages:
                    pmaps[m_k] = {orig_p: idx for idx, orig_p in enumerate(sp.e4b_pages)}
            panels = render_comparison_panels(
                sp, sp.path, by_fixture[sp.id], panels_dir,
                flagged_dir=flagged_dir, model_page_maps=pmaps or None,
            )
            for _, fm in by_fixture[sp.id].values():
                fm.panel_paths = panels

    json_path, md_path = write_scorecards(report_dir, all_results, models, tiers, offline_mock)
    return all_results, json_path, md_path


def _run_worker_subprocess(
    fixture: FixtureSpec,
    src_path: Path,
    out_dir: Path,
    model: str,
    *,
    layout_mode: str = "publish",
    timeout_secs: int = 600,
) -> tuple[Path | None, float, str | None]:
    """Run one fixture in an isolated Python subprocess to prevent env/cache bleed."""
    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--_worker",
        "--_worker-fixture", fixture.id,
        "--_worker-src", str(src_path),
        "--_worker-outdir", str(out_dir),
        "--_worker-model", model,
        "--layout-mode", layout_mode,
        "--report-dir", str(out_dir.parent.parent),
    ]
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout_secs, check=False
        )
        wall = time.perf_counter() - t0
        # Parse last JSON line printed by worker
        for line in reversed(proc.stdout.splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                data = json.loads(line)
                op = Path(data["output_path"]) if data.get("output_path") else None
                return op, float(data.get("wall_secs", wall)), data.get("error")
        return None, wall, f"Worker exited {proc.returncode}: {proc.stderr[-400:]}"
    except subprocess.TimeoutExpired:
        return None, float(timeout_secs), f"Timeout after {timeout_secs}s"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="InfiTrans Publishing-Grade Layout & Gemma-4 Parity Benchmark Suite"
    )
    parser.add_argument(
        "--models",
        default=",".join(DEFAULT_MODELS),
        help="Comma-separated Ollama model list (default: gemma4:31b-cloud,gemma4:e4b)",
    )
    parser.add_argument(
        "--tiers",
        default="1,2,3",
        help="Comma-separated complexity tiers to execute (1, 2, 3)",
    )
    parser.add_argument(
        "--fixtures",
        default="",
        help="Optional comma-separated fixture IDs to filter",
    )
    parser.add_argument(
        "--report-dir",
        default=str(DEFAULT_REPORT_DIR),
        help="Directory for fixtures/, outputs/, panels/, scorecard.json, scorecard.md",
    )
    parser.add_argument(
        "--flagged-dir",
        default="",
        help="Optional directory to mirror flagged FAIL visual comparison PNGs",
    )
    parser.add_argument(
        "--offline-mock",
        action="store_true",
        help="Run with deterministic offline mock LLM for CI verification",
    )
    parser.add_argument(
        "--generate-only",
        action="store_true",
        help="Only generate synthetic fixtures into <report-dir>/fixtures/ and exit",
    )
    parser.add_argument(
        "--e4b-subset",
        action="store_true",
        help="Use concise representative Tier 1/2/3 fixtures & key PDF excerpts for compact local e4b models",
    )
    parser.add_argument(
        "--layout-mode",
        default="publish",
        choices=("publish", "strict", "reflow"),
        help="Layout mode passed to Orchestrator (default: publish)",
    )
    parser.add_argument(
        "--isolate-subprocesses",
        action="store_true",
        help="Run each (fixture, model) pair in an isolated Python subprocess",
    )
    parser.add_argument(
        "--timeout-secs",
        type=int,
        default=600,
        help="Per-fixture timeout in seconds when --isolate-subprocesses is enabled",
    )
    # Internal worker flags
    parser.add_argument("--_worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--_worker-fixture", default="", help=argparse.SUPPRESS)
    parser.add_argument("--_worker-src", default="", help=argparse.SUPPRESS)
    parser.add_argument("--_worker-outdir", default="", help=argparse.SUPPRESS)
    parser.add_argument("--_worker-model", default="", help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    report_dir = Path(args.report_dir)

    if args._worker:
        specs = {s.id: s for s in generate_all_fixtures(report_dir / "fixtures")}
        sp = specs[args._worker_fixture]
        out_p, wall, err = asyncio.run(
            _run_fixture_inprocess(
                sp,
                Path(args._worker_src),
                Path(args._worker_outdir),
                args._worker_model,
                offline_mock=False,
                layout_mode=args.layout_mode,
            )
        )
        print(
            json.dumps(
                {
                    "output_path": str(out_p) if out_p else None,
                    "wall_secs": wall,
                    "error": err,
                }
            )
        )
        return 0 if not err else 1

    if args.generate_only:
        specs = generate_all_fixtures(report_dir / "fixtures")
        print(f"Generated {sum(1 for s in specs if s.synthetic)} synthetic fixtures ({len(specs)} total) in {report_dir / 'fixtures'}")
        return 0

    models = [m.strip() for m in args.models.split(",") if m.strip()]
    if args.offline_mock and not models:
        models = ["offline-mock"]
    tiers = [int(t.strip()) for t in args.tiers.split(",") if t.strip()]
    fixture_ids = {f.strip() for f in args.fixtures.split(",") if f.strip()} or None
    flagged_dir = Path(args.flagged_dir) if args.flagged_dir else None

    results, json_path, md_path = run_suite(
        models=models,
        tiers=tiers,
        report_dir=report_dir,
        offline_mock=args.offline_mock,
        fixture_ids=fixture_ids,
        e4b_subset=args.e4b_subset,
        layout_mode=args.layout_mode,
        flagged_dir=flagged_dir,
        subprocess_isolation=args.isolate_subprocesses,
        timeout_secs=args.timeout_secs,
    )
    passed = sum(1 for r in results if r.status == "pass")
    failed = sum(1 for r in results if r.status in ("fail", "error"))
    skipped = sum(1 for r in results if r.status == "skipped")
    print(f"Benchmark complete: {passed} PASS, {failed} FAIL/ERR, {skipped} SKIP")
    print(f"Scorecard JSON: {json_path}")
    print(f"Scorecard MD  : {md_path}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
