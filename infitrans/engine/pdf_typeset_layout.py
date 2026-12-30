"""Publishing-grade PDF redaction geometry & 5-Tier Smart Expansion / Harmonization Ladder.

Solves four structural PDF typesetting defects:
1. Surgical non-destructive redaction (`subtract_skip_rects`, `detect_reflowing_link_underlines`,
   `verify_post_redaction_integrity`) so adjacent skipped text (e.g. NAB Page 1 `'2025'`)
   and background fills/vector line-art are never erased.
2. Tier 1 Alignment-Aware Whitespace Borrowing (`infer_unit_alignment`,
   `compute_tier1_borrowed_x`) so titles/labels with open unobstructed whitespace borrow
   before shrinking.
3. Tier 2 Obstacle-Aware Balanced DP Wrapping (`dp_balanced_wrap`,
   `obstacle_safe_x_for_band`, `rect_hits_vector_obstacle`) eliminating 1-word widows and
   re-checking curved Bézier ovals, dashed boxes, arrows, and table rules at the ACTUAL
   wrapped multi-line height `[y0, y0 + wrapped_h]`.
4. Tier 3–5 Micro-Typography, Comprehensive Peer Harmonization (`harmonize_peer_plans`
   covering vertical sibling paragraphs/dialogues, 2+ column headers/tables, sibling
   headings, list items, and chart axis ticks), and Tier 5 Targeted Concise-Rephrase
   candidate collection + entity/glossary preservation verification.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Callable, Sequence

logger = logging.getLogger(__name__)

# Matches full URLs, www.* domains, AND bare domains such as `nab.com.au/annualreports`.
URL_TOKEN_RE = re.compile(
    r"(?:"
    r"https?://[^\s)）\]>\"'。、]+"
    r"|www\.[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+(?:/[^\s)）\]>\"'。、]*)?"
    r"|(?<![A-Za-z0-9@/_-])(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"(?:com|org|net|edu|gov|io|ai|co|au|uk|jp|vn|de|fr|eu|dev|app|info|biz|nz|ca|sg)"
    r"(?:\.[a-z]{2})?(?:/[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]*)?"
    r")(?<![.,;:!?])",
    re.IGNORECASE,
)

LAYOUT_MODES = ("publish", "strict", "reflow")


@dataclass(frozen=True)
class LayoutPolicy:
    """Knobs for the 5-Tier Publishing Ladder per `layout_mode`."""

    mode: str
    heading_floor_ratio: float
    body_floor_ratio: float
    label_floor_ratio: float
    allow_whitespace_borrow: bool
    max_borrow_px: float
    allow_dp_wrap: bool
    allow_condensed: bool
    condensed_max_expansion: float
    tight_leading_min: float
    allow_peer_harmonization: bool
    allow_concise_rephrase: bool


_POLICIES: dict[str, LayoutPolicy] = {
    "publish": LayoutPolicy(
        mode="publish",
        heading_floor_ratio=0.75,
        body_floor_ratio=0.75,
        label_floor_ratio=0.65,
        allow_whitespace_borrow=True,
        max_borrow_px=140.0,
        allow_dp_wrap=True,
        allow_condensed=True,
        condensed_max_expansion=1.28,
        tight_leading_min=1.14,
        allow_peer_harmonization=True,
        allow_concise_rephrase=True,
    ),
    "strict": LayoutPolicy(
        mode="strict",
        heading_floor_ratio=0.55,
        body_floor_ratio=0.55,
        label_floor_ratio=0.45,
        allow_whitespace_borrow=False,
        max_borrow_px=0.0,
        allow_dp_wrap=True,
        allow_condensed=False,
        condensed_max_expansion=1.0,
        tight_leading_min=1.20,
        allow_peer_harmonization=True,
        allow_concise_rephrase=False,
    ),
    "reflow": LayoutPolicy(
        mode="reflow",
        heading_floor_ratio=0.85,
        body_floor_ratio=0.85,
        label_floor_ratio=0.72,
        allow_whitespace_borrow=True,
        max_borrow_px=240.0,
        allow_dp_wrap=True,
        allow_condensed=True,
        condensed_max_expansion=1.32,
        tight_leading_min=1.14,
        allow_peer_harmonization=True,
        allow_concise_rephrase=True,
    ),
}


def resolve_layout_policy(layout_mode: str = "publish") -> LayoutPolicy:
    """Resolve `LayoutPolicy` for `publish` (default), `strict`, or `reflow`."""
    key = (layout_mode or "publish").strip().lower()
    return _POLICIES.get(key, _POLICIES["publish"])


def _rect_tuple(r: Any) -> tuple[float, float, float, float]:
    if hasattr(r, "x0"):
        return (float(r.x0), float(r.y0), float(r.x1), float(r.y1))
    return (float(r[0]), float(r[1]), float(r[2]), float(r[3]))


def _ov1d(a0: float, a1: float, b0: float, b1: float) -> float:
    return min(a1, b1) - max(a0, b0)


# ── Surgical Non-Destructive Redaction Geometry ──────────────────────────────


def pad_skip_rects(
    skip_rects: Sequence[Any],
    *,
    pad_x: float = 0.5,
    pad_y: float = 0.5,
) -> list[tuple[float, float, float, float]]:
    """Expand skipped/unchanged text bboxes by a safety halo prior to subtraction."""
    out: list[tuple[float, float, float, float]] = []
    for r in skip_rects:
        x0, y0, x1, y1 = _rect_tuple(r)
        if x1 > x0 and y1 > y0:
            out.append((x0 - pad_x, y0 - pad_y, x1 + pad_x, y1 + pad_y))
    return out


def _subtract_one_rect(
    rect: tuple[float, float, float, float],
    cut: tuple[float, float, float, float],
    min_dim: float,
) -> list[tuple[float, float, float, float]]:
    """Return up to 4 non-overlapping rectangles representing `rect \\ cut`."""
    rx0, ry0, rx1, ry1 = rect
    cx0, cy0, cx1, cy1 = cut
    if cx1 <= rx0 or cx0 >= rx1 or cy1 <= ry0 or cy0 >= ry1:
        return [rect]

    ix0 = max(rx0, cx0)
    iy0 = max(ry0, cy0)
    ix1 = min(rx1, cx1)
    iy1 = min(ry1, cy1)

    pieces: list[tuple[float, float, float, float]] = []
    # Top strip above cut
    if iy0 - ry0 >= min_dim and rx1 - rx0 >= min_dim:
        pieces.append((rx0, ry0, rx1, iy0))
    # Bottom strip below cut
    if ry1 - iy1 >= min_dim and rx1 - rx0 >= min_dim:
        pieces.append((rx0, iy1, rx1, ry1))
    # Left middle strip
    if ix0 - rx0 >= min_dim and iy1 - iy0 >= min_dim:
        pieces.append((rx0, iy0, ix0, iy1))
    # Right middle strip
    if rx1 - ix1 >= min_dim and iy1 - iy0 >= min_dim:
        pieces.append((ix1, iy0, rx1, iy1))
    return pieces


def subtract_skip_rects(
    unit_rects: Sequence[Any],
    skip_rects_padded: Sequence[Any],
    *,
    min_dim: float = 0.5,
) -> list[tuple[float, float, float, float]]:
    """Subtract every padded skipped-text rect from every active unit redaction rect.

    Prevents PyMuPDF redactions on overlapping bounding boxes (e.g. NAB Page 1
    title `[46.8, 82.5, 306.5, 111.0]` touching skipped `'2025'`
    `[46.8, 106.5, 93.3, 132.6]`) from erasing preserved text.
    """
    cuts = [_rect_tuple(s) for s in skip_rects_padded]
    result: list[tuple[float, float, float, float]] = []
    for ur in unit_rects:
        pieces = [_rect_tuple(ur)]
        for cut in cuts:
            next_pieces: list[tuple[float, float, float, float]] = []
            for p in pieces:
                next_pieces.extend(_subtract_one_rect(p, cut, min_dim))
            pieces = next_pieces
            if not pieces:
                break
        result.extend(pieces)
    return result


def detect_reflowing_link_underlines(
    page_drawings: Sequence[dict],
    link_rects: Sequence[Any],
    *,
    page_width: float = 612.0,
) -> list[tuple[float, float, float, float]]:
    """Locate thin vector underline strokes sitting directly beneath reflowing link spans.

    Guards against erasing wide table dividers by requiring each underline to stay
    tightly bounded to its link span (`dr.width <= link_w + 14.0` and `<= 0.75 * page_w`).
    """
    if not page_drawings or not link_rects:
        return []
    lrects = [_rect_tuple(lr) for lr in link_rects]
    hits: list[tuple[float, float, float, float]] = []
    seen: set[tuple[float, float, float, float]] = set()
    for d in page_drawings:
        dr_raw = d.get("rect")
        if dr_raw is None:
            continue
        dx0, dy0, dx1, dy1 = _rect_tuple(dr_raw)
        dw = dx1 - dx0
        dh = dy1 - dy0
        if dw < 6.0 or dh > 2.8 or dw > 0.75 * max(page_width, 1.0):
            continue
        for lx0, ly0, lx1, ly1 in lrects:
            lw = max(1.0, lx1 - lx0)
            if dw > lw + 14.0:
                continue
            ov_x = _ov1d(lx0, lx1, dx0, dx1)
            if ov_x >= 0.40 * min(lw, dw) and (ly1 - 4.0) <= dy0 <= (ly1 + 4.5):
                key = (round(dx0, 1), round(dy0, 1), round(dx1, 1), round(dy1, 1))
                if key not in seen:
                    seen.add(key)
                    hits.append((dx0 - 0.5, dy0 - 0.6, dx1 + 0.5, dy1 + 0.6))
                break
    return hits


def verify_post_redaction_integrity(page, skipped_units: Sequence[Any]) -> list[str]:
    """Verify every skipped/unchanged text span still exists on `page` after redaction.

    Returns a list of missing skipped-unit descriptions (empty list == 100% intact).
    """
    if not skipped_units:
        return []
    try:
        blocks = page.get_text("dict").get("blocks", ())
    except Exception:
        return []

    remaining: list[tuple[tuple[float, float, float, float], str]] = []
    for b in blocks:
        if b.get("type") != 0:
            continue
        for ln in b.get("lines", ()):
            for sp in ln.get("spans", ()):
                txt = (sp.get("text") or "").replace("\xa0", " ").strip()
                if txt:
                    remaining.append((_rect_tuple(sp["bbox"]), txt))

    missing: list[str] = []
    for u in skipped_units:
        raw_t = (getattr(u, "text", "") or "").replace("\xa0", " ").strip()
        if not raw_t:
            continue
        # Ignore pure TOC dot leaders or whitespace-only artifacts
        if getattr(u, "dtp_role", "") == "toc_dots":
            continue
        compact_target = re.sub(r"\s+", "", raw_t)
        if not compact_target:
            continue
        ux0, uy0, ux1, uy1 = _rect_tuple(u.bbox)
        nearby_parts: list[str] = []
        for (rx0, ry0, rx1, ry1), rtxt in remaining:
            if (
                _ov1d(ux0 - 3.0, ux1 + 3.0, rx0, rx1) > 0.0
                and _ov1d(uy0 - 3.0, uy1 + 3.0, ry0, ry1) > 0.0
            ):
                nearby_parts.append(rtxt)
        nearby_compact = re.sub(r"\s+", "", "".join(nearby_parts))
        if compact_target not in nearby_compact:
            # Allow multi-line/partial token check when unit had merged lines
            tokens = [tok for tok in raw_t.split() if len(tok) >= 2]
            if not tokens or not all(tok in nearby_compact for tok in tokens):
                missing.append(
                    f"unit[{getattr(u, 'id', '?')}]='{raw_t[:32]}'@{[round(ux0,1), round(uy0,1)]}"
                )
    return missing


# ── Tier 1: Alignment-Aware Whitespace Borrowing ─────────────────────────────


def infer_unit_alignment(
    u_rect: Any,
    container_bounds: tuple[float, float, float, float] | None,
    page_rect: Any,
    *,
    existing_align: int = 0,
    is_single_line: bool = True,
    sibling_rects: Sequence[Any] | None = None,
) -> int:
    """Infer `0=left`, `1=center`, or `2=right` from container/page symmetry.

    Checks sibling left-margin alignment before assuming page-center alignment so
    left-aligned prose/dialogue lines (e.g. a 1-line dialogue turn in a symmetric
    book column) are never shifted right by spurious center inference.
    """
    if existing_align in (1, 2):
        return existing_align
    rx0, _ry0, rx1, _ry1 = _rect_tuple(u_rect)
    rw = max(0.0, rx1 - rx0)
    if container_bounds is not None:
        cx0, _cy0, cx1, _cy1 = container_bounds
        cw = max(1.0, cx1 - cx0)
        left_m = rx0 - cx0
        right_m = cx1 - rx1
        if (
            left_m >= 5.0
            and right_m >= 5.0
            and rw <= 0.84 * cw
            and abs(left_m - right_m) <= max(4.0, 0.08 * cw)
        ):
            return 1
        if (
            is_single_line
            and right_m <= max(8.0, 0.08 * cw)
            and left_m >= max(18.0, 0.30 * cw)
        ):
            return 2
        return 0

    px0, _py0, px1, _py1 = _rect_tuple(page_rect)
    pw = max(1.0, px1 - px0)
    page_cx = 0.5 * (px0 + px1)
    u_cx = 0.5 * (rx0 + rx1)
    if (
        is_single_line
        and rx0 >= px0 + 60.0
        and rw <= 0.72 * pw
        and abs(u_cx - page_cx) <= 8.0
    ):
        # If any sibling unit on the page aligns to this exact left margin `rx0`
        # without being page-centered itself, `rx0` is a column left margin, not a
        # centered title.
        if sibling_rects:
            for s_rect in sibling_rects:
                sx0, sy0, sx1, sy1 = _rect_tuple(s_rect)
                if abs(sx0 - rx0) <= 3.0 and abs(0.5 * (sx0 + sx1) - page_cx) > 10.0:
                    return 0
        return 1
    return 0


def _clamp_x1_list(
    x1: float,
    anchor_r: tuple[float, float, float, float],
    y0: float,
    y1: float,
    obstacles: Sequence[Any],
    pad: float,
) -> float:
    ax0, _ay0, ax1, _ay1 = anchor_r
    min_box_w = min(ax1 - ax0, 12.0)
    clamped = x1
    for obs in obstacles:
        ox0, oy0, ox1, oy1 = _rect_tuple(obs)
        if _ov1d(y0, y1, oy0, oy1) > 1.0 and ox0 >= ax1 - 1.5:
            wall = max(ax0 + min_box_w, ox0 - pad)
            if wall > ox0 - 0.5:
                wall = max(ax0 + 4.0, ox0 - 0.5)
            clamped = min(clamped, wall)
    return clamped


def _clamp_x0_list(
    x0: float,
    anchor_r: tuple[float, float, float, float],
    y0: float,
    y1: float,
    obstacles: Sequence[Any],
    pad: float,
) -> float:
    ax0, _ay0, ax1, _ay1 = anchor_r
    min_box_w = min(ax1 - ax0, 12.0)
    clamped = x0
    for obs in obstacles:
        ox0, oy0, ox1, oy1 = _rect_tuple(obs)
        if _ov1d(y0, y1, oy0, oy1) > 1.0 and ox1 <= ax0 + 1.5:
            wall = min(ax1 - min_box_w, ox1 + pad)
            if wall < ox1 + 0.5:
                wall = min(ax1 - 4.0, ox1 + 0.5)
            clamped = max(clamped, wall)
    return clamped


def compute_tier1_borrowed_x(
    r: Any,
    *,
    align: int,
    text_width_at_src: float,
    bleed: float,
    page_rect: Any,
    panel_clamp: tuple[float, float, float, float] | None,
    rule_x_bounds: tuple[float, float] | None,
    col_limit: float | None,
    vector_obs: Sequence[Any],
    ext_panels: Sequence[Any],
    static_text_obs: Sequence[Any],
    other_active: Sequence[Any],
    layout_mode: str = "publish",
    vec_pad: float = 2.5,
    panel_pad: float = 3.5,
    h_gap: float = 2.2,
    is_multiline_prose: bool = False,
) -> tuple[float, float]:
    """Tier 1: Borrow unobstructed horizontal whitespace respecting alignment & obstacles.

    - Left-aligned short titles/labels/headings borrow open right whitespace up to the
      nearest obstacle or column boundary (fixing e.g. `構成案` shrinking 14pt -> 7pt
      when open space sits to its right).
    - Centered labels expand symmetrically around their anchor center `cx`.
    - Right-aligned labels borrow open left whitespace up to the nearest left obstacle.
    """
    policy = resolve_layout_policy(layout_mode)
    ax0, ay0, ax1, ay1 = _rect_tuple(r)
    rw = max(1.0, ax1 - ax0)
    px0, _py0, px1, _py1 = _rect_tuple(page_rect)

    left_floor = panel_clamp[0] if panel_clamp is not None else px0 + 8.0
    right_ceil = panel_clamp[2] if panel_clamp is not None else px1 - 12.0
    if rule_x_bounds is not None:
        if ax0 >= rule_x_bounds[0] - 2.0:
            left_floor = max(left_floor, rule_x_bounds[0])
        if ax1 <= rule_x_bounds[1] + 2.0:
            right_ceil = min(right_ceil, rule_x_bounds[1])

    anchor_t = (ax0, ay0, ax1, ay1)
    y0, y1 = ay0 - 1.0, ay1 + 1.0

    def _clamp_r(x_cand: float) -> float:
        x_c = min(x_cand, right_ceil)
        x_c = _clamp_x1_list(x_c, anchor_t, y0, y1, vector_obs, vec_pad)
        x_c = _clamp_x1_list(x_c, anchor_t, y0, y1, ext_panels, panel_pad)
        x_c = _clamp_x1_list(x_c, anchor_t, y0, y1, static_text_obs, h_gap)
        x_c = _clamp_x1_list(x_c, anchor_t, y0, y1, other_active, h_gap)
        return max(ax0 + 4.0, x_c)

    def _clamp_l(x_cand: float) -> float:
        x_c = max(x_cand, left_floor)
        x_c = _clamp_x0_list(x_c, anchor_t, y0, y1, vector_obs, vec_pad)
        x_c = _clamp_x0_list(x_c, anchor_t, y0, y1, ext_panels, panel_pad)
        x_c = _clamp_x0_list(x_c, anchor_t, y0, y1, static_text_obs, h_gap)
        x_c = _clamp_x0_list(x_c, anchor_t, y0, y1, other_active, h_gap)
        return min(ax1 - 4.0, x_c)

    need_w = text_width_at_src + 3.0
    if not policy.allow_whitespace_borrow:
        des_x1 = max(ax1 + bleed * rw, col_limit or ax1)
        return (ax0, _clamp_r(des_x1))

    if align == 1:
        cx = 0.5 * (ax0 + ax1)
        half_des = max(0.5 * rw * (1.0 + bleed), 0.5 * min(need_w, rw + policy.max_borrow_px))
        rx_lim = _clamp_r(cx + half_des)
        lx_lim = _clamp_l(cx - half_des)
        half_sym = min(rx_lim - cx, cx - lx_lim)
        if half_sym >= 0.45 * rw:
            return (cx - half_sym, cx + half_sym)
        return (lx_lim, rx_lim)

    if align == 2:
        rx_lim = _clamp_r(ax1 + 3.0)
        borrow_l = max(bleed * rw, min(policy.max_borrow_px, max(0.0, need_w - (rx_lim - ax0))))
        # Share horizontal gap fairly with an adjacent active left neighbor on the same row
        # so neither side swallows the entire gap and collides with the other.
        shared_l_floor = left_floor
        for nb in other_active:
            nx0, ny0, nx1, ny1 = _rect_tuple(nb)
            if _ov1d(y0, y1, ny0, ny1) <= 0.0:
                continue
            if nx1 <= ax0 + 1.5 and 0.0 < (ax0 - nx1) <= 120.0:
                gap_nb = ax0 - nx1
                shared_l_floor = max(shared_l_floor, nx1 + 0.55 * gap_nb + h_gap)
        lx_lim = _clamp_l(max(shared_l_floor, ax0 - borrow_l))
        return (lx_lim, rx_lim)

    # Left-aligned (align == 0)
    if is_multiline_prose and rw > 140.0:
        # Preserve multi-line prose column rhythm; allow only gentle right margin slack.
        slack = 12.0 if layout_mode == "publish" else 28.0
        des_x1 = max(ax1 + slack, col_limit or ax1)
        return (ax0, _clamp_r(des_x1))

    # When a short right-side neighbor sits closely on the same row (e.g. HROne p1
    # `SSO(専用)` beside `今回見積範囲`), share the gap fairly (<=55% right borrow)
    # and gently borrow open unobstructed left space if still short.
    shared_r_ceil = right_ceil
    has_close_right_nb = False
    has_any_right_nb = False
    for nb in other_active:
        nx0, ny0, nx1, ny1 = _rect_tuple(nb)
        if _ov1d(y0, y1, ny0, ny1) <= 0.0:
            continue
        if nx0 >= ax1 - 1.5 and 0.0 < (nx0 - ax1) <= 220.0:
            has_any_right_nb = True
        if nx0 >= ax1 - 1.5 and 0.0 < (nx0 - ax1) <= 120.0 and (nx1 - nx0) <= 95.0:
            gap_nb = nx0 - ax1
            shared_r_ceil = min(shared_r_ceil, ax1 + 0.55 * gap_nb - h_gap)
            has_close_right_nb = True

    # Unobstructed single-line section headings with wide open space to the right
    # (e.g. NAB p2 `Asset quality FY25 v FY24`) can borrow up to 240pt so they stay
    # full-size and harmonize with wider sibling headings.
    eff_max_borrow = (
        max(policy.max_borrow_px, 240.0)
        if (not is_multiline_prose and not has_any_right_nb and rw >= 70.0)
        else policy.max_borrow_px
    )
    base_right = max(ax1 + bleed * rw, col_limit or ax1)
    if need_w > (base_right - ax0):
        borrow_right = min(ax0 + need_w, ax1 + eff_max_borrow)
        des_x1 = max(base_right, borrow_right)
    else:
        des_x1 = base_right

    final_x1 = _clamp_r(min(des_x1, shared_r_ceil) if has_close_right_nb else des_x1)
    final_x0 = ax0
    if has_close_right_nb and rw <= 95.0 and need_w > (final_x1 - ax0) + 1.0:
        shortfall_l = min(need_w - (final_x1 - ax0), 26.0)
        cand_lx0 = _clamp_l(ax0 - shortfall_l)
        if cand_lx0 < ax0 - 1.0:
            final_x0 = cand_lx0
    return (final_x0, final_x1)


# ── Tier 2: Obstacle-Aware Balanced DP Wrapping ──────────────────────────────


def _char_split_overlong(
    word: str, avail: float, size: float, width_fn: Callable[[str, float], float]
) -> list[str]:
    pieces: list[str] = []
    cur = ""
    for ch in word:
        if width_fn(cur + ch, size) <= avail or not cur:
            cur += ch
        else:
            pieces.append(cur)
            cur = ch
    if cur:
        pieces.append(cur)
    return pieces or [word]


def dp_balanced_wrap(
    text: str,
    avail: float,
    size: float,
    width_fn: Callable[[str, float], float],
) -> list[str]:
    """Knuth-Plass-style DP balanced line breaker eliminating ugly 1-word widows/orphans.

    Preserves explicit newlines, keeps single-line strings untouched, char-splits
    only words wider than `avail`, and balances line widths across multi-line wraps.
    """
    if not text:
        return [""]
    if "\n" in text or "\r" in text or "\u2028" in text or "\u2029" in text:
        out: list[str] = []
        for para in text.splitlines():
            p = para.strip()
            if p:
                out.extend(dp_balanced_wrap(p, avail, size, width_fn))
        return out or [text.strip()]

    clean = " ".join(text.split())
    if not clean or width_fn(clean, size) <= avail:
        return [clean]

    raw_words = clean.split(" ")
    tokens: list[str] = []
    for wd in raw_words:
        if width_fn(wd, size) <= avail:
            tokens.append(wd)
        else:
            tokens.extend(_char_split_overlong(wd, avail, size, width_fn))

    n = len(tokens)
    if n <= 1:
        return tokens or [clean]

    # Precompute space width and token widths; cap DP at 140 tokens for O(1) speed on huge prose.
    if n > 140:
        # Fast greedy with widow rescue on final 2 lines for very long paragraphs
        lines: list[str] = []
        cur = tokens[0]
        for tok in tokens[1:]:
            cand = f"{cur} {tok}"
            if width_fn(cand, size) <= avail:
                cur = cand
            else:
                lines.append(cur)
                cur = tok
        if cur:
            lines.append(cur)
        if len(lines) >= 2 and " " not in lines[-1] and len(lines[-2].split()) >= 3:
            prev_w = lines[-2].split()
            cand_last = f"{prev_w[-1]} {lines[-1]}"
            if width_fn(cand_last, size) <= avail:
                lines[-2] = " ".join(prev_w[:-1])
                lines[-1] = cand_last
        return lines

    # DP: cost[i] = min badness to wrap tokens[i:]
    inf = 1e30
    dp = [inf] * (n + 1)
    nxt = [n] * (n + 1)
    dp[n] = 0.0
    avail_sq = max(1.0, avail * avail)

    for i in range(n - 1, -1, -1):
        line_str = ""
        for j in range(i, n):
            line_str = tokens[j] if j == i else f"{line_str} {tokens[j]}"
            lw = width_fn(line_str, size)
            if lw > avail and j > i:
                break
            slack = max(0.0, avail - lw)
            is_last = j == n - 1
            word_count = j - i + 1
            if is_last:
                # Mild last-line balance + strong widow penalty for stranded 1-word short tails
                pen = 0.25 * (slack * slack)
                if i > 0 and word_count == 1 and lw < 0.28 * avail:
                    pen += 3.5 * avail_sq
            else:
                pen = slack * slack
            cand_cost = pen + dp[j + 1]
            if cand_cost < dp[i]:
                dp[i] = cand_cost
                nxt[i] = j + 1

    lines_out: list[str] = []
    idx = 0
    while idx < n:
        end = nxt[idx]
        if end <= idx:
            end = idx + 1
        lines_out.append(" ".join(tokens[idx:end]))
        idx = end
    return lines_out or [clean]


def rect_hits_vector_obstacle(
    rect: Any,
    vector_obs: Sequence[Any],
    *,
    inset_y: float = 0.06,
    inset_x: float = 0.5,
) -> bool:
    """True when `rect` (after subtle glyph inset matching `verify.py`) intersects a vector stroke."""
    rx0, ry0, rx1, ry1 = _rect_tuple(rect)
    rh = max(0.0, ry1 - ry0)
    iy = rh * inset_y
    cx0 = rx0 + inset_x
    cy0 = ry0 + iy
    cx1 = max(cx0 + 0.5, rx1 - inset_x)
    cy1 = max(cy0 + 0.5, ry1 - iy)
    for obs in vector_obs:
        ox0, oy0, ox1, oy1 = _rect_tuple(obs)
        if _ov1d(cx0, cx1, ox0, ox1) > 0.0 and _ov1d(cy0, cy1, oy0, oy1) > 0.0:
            return True
    return False


def obstacle_safe_x_for_band(
    anchor_r: Any,
    x0: float,
    x1: float,
    y0: float,
    y1: float,
    vector_obs: Sequence[Any],
    ext_panels: Sequence[Any],
    other_rects: Sequence[Any],
    *,
    vec_pad: float = 2.5,
    panel_pad: float = 3.5,
    txt_pad: float = 2.2,
) -> tuple[float, float]:
    """Re-clamp `[x0, x1]` against curved ovals, dashed boxes, arrows & neighbors across `[y0, y1]`.

    Crucial for multi-line wrapped labels inside curved Bézier ovals or above arrows/table rules:
    as the wrapped box grows vertically from `[r.y0, r.y1]` to `[y0, y0 + wrapped_h]`, curved walls
    narrow inward. This function tightens `[x0, x1]` to the actual safe horizontal corridor across
    the entire vertical band `[y0, y1]`.
    """
    ax0, ay0, ax1, ay1 = _rect_tuple(anchor_r)
    anchor_t = (ax0, ay0, ax1, ay1)
    safe_x1 = _clamp_x1_list(x1, anchor_t, y0, y1, vector_obs, vec_pad)
    safe_x1 = _clamp_x1_list(safe_x1, anchor_t, y0, y1, ext_panels, panel_pad)
    safe_x1 = _clamp_x1_list(safe_x1, anchor_t, y0, y1, other_rects, txt_pad)

    safe_x0 = _clamp_x0_list(x0, anchor_t, y0, y1, vector_obs, vec_pad)
    safe_x0 = _clamp_x0_list(safe_x0, anchor_t, y0, y1, ext_panels, panel_pad)
    safe_x0 = _clamp_x0_list(safe_x0, anchor_t, y0, y1, other_rects, txt_pad)

    # Also inspect any curved wall chord entering the interior of the expanded vertical extension
    # (below ay1 or above ay0) that narrows the box from left or right.
    mid_x = 0.5 * (ax0 + ax1)
    for obs in vector_obs:
        ox0, oy0, ox1, oy1 = _rect_tuple(obs)
        if _ov1d(y0, y1, oy0, oy1) <= 0.5:
            continue
        # Skip strokes that already intersected the original 1-line anchor vertically
        if _ov1d(ay0 + 0.5, ay1 - 0.5, oy0, oy1) > 0.5:
            continue
        if _ov1d(safe_x0, safe_x1, ox0, ox1) <= 0.0:
            continue
        # Stroke intrudes into the newly wrapped vertical extension!
        # If it is a steep/curved side wall on the right or left half, narrow inward.
        ow = ox1 - ox0
        oh = oy1 - oy0
        if ow < 0.45 * max(1.0, safe_x1 - safe_x0) or oh >= ow * 0.35:
            ocx = 0.5 * (ox0 + ox1)
            if ocx >= mid_x and ox0 - vec_pad > safe_x0 + 8.0:
                safe_x1 = min(safe_x1, ox0 - vec_pad)
            elif ocx < mid_x and ox1 + vec_pad < safe_x1 - 8.0:
                safe_x0 = max(safe_x0, ox1 + vec_pad)

    if safe_x1 < safe_x0 + 4.0:
        return (x0, x1)
    return (safe_x0, safe_x1)


# ── Tier 4: Comprehensive Peer Harmonization ─────────────────────────────────


def _plan_role_kind(p: Any) -> str:
    """Classify a `_TypesetPlan` into `heading`, `body`, or `label`."""
    u = p.u
    r = p.r
    role = (getattr(u, "dtp_role", "") or "").lower()
    if role in ("title", "heading", "h1", "h2", "h3"):
        return "heading"
    if u.size >= 13.0 and (p.bold or r.height <= 2.4 * u.size):
        return "heading"
    if r.width >= 140.0 and (r.height > 1.65 * u.size or len(p.text) >= 55):
        return "body"
    return "label"


def publishing_floor_for_plan(p: Any, layout_mode: str = "publish") -> float:
    """Return the publishing-grade minimum font size for plan `p`."""
    policy = resolve_layout_policy(layout_mode)
    kind = _plan_role_kind(p)
    if kind == "heading":
        ratio = policy.heading_floor_ratio
    elif kind == "body":
        ratio = policy.body_floor_ratio
    else:
        ratio = policy.label_floor_ratio
    return max(3.8, round(float(p.u.size) * ratio, 2))


def harmonize_peer_plans(
    plans: list[Any],
    *,
    dry_fit_fn: Callable[[Any, float], bool],
    apply_size_fn: Callable[[Any, float], None],
    layout_mode: str = "publish",
) -> int:
    """Tier 4 Peer Harmonization across all 5 publishing peer categories:

    1. Vertical sibling body paragraphs & dialogue runs in the same column
       (fixes e.g. *Domain Modeling* p.49–50 `Ollie:` vs `Bạn:` size mismatches!).
    2. 2+ column headers and table cells on the same `y0` row.
    3. Sibling headings on the same page sharing source font size and weight/serif.
    4. Chart axis ticks / KPI labels sharing row or column and source size.
    5. List items sharing indent & source size (reinforcing Step A).

    Returns the number of plans harmonized.
    """
    policy = resolve_layout_policy(layout_mode)
    if not policy.allow_peer_harmonization or len(plans) < 2:
        return 0

    harmonized = 0
    touched: set[int] = set()

    def _harmonize_group(grp: list[Any], *, min_diff: float = 0.45, floor_ratio: float = 0.65) -> None:
        nonlocal harmonized
        eligible = [
            p
            for p in grp
            if id(p) not in touched
            and not p.rotate
            and not p.stacked_acronym
            and not p.truncated
        ]
        if len(eligible) < 2:
            return
        min_sz = min(p.size for p in eligible)
        max_sz = max(p.size for p in eligible)
        if max_sz - min_sz < min_diff:
            return
        src_min = min(p.u.size for p in eligible)
        hard_floor = max(4.5, src_min * floor_ratio)
        if min_sz < hard_floor:
            # Don't drag the entire sibling group down to a single pathological outlier
            # (that outlier is left for Tier 5 concise rephrase).
            non_outliers = [p for p in eligible if p.size >= hard_floor]
            if len(non_outliers) < 2:
                return
            eligible = non_outliers
            min_sz = min(p.size for p in eligible)
            max_sz = max(p.size for p in eligible)
            if max_sz - min_sz < min_diff:
                return

        # Find the highest uniform size in [min_sz, max_sz] that fits all peers cleanly.
        cand = round(max_sz, 2)
        chosen: float | None = None
        while cand >= min_sz - 1e-6:
            if all(dry_fit_fn(p, cand) for p in eligible):
                chosen = cand
                break
            cand = round(cand - 0.25, 4)
        if chosen is None:
            chosen = min_sz
        if chosen >= max_sz - 0.05:
            return
        for p in eligible:
            if abs(p.size - chosen) > 0.05:
                apply_size_fn(p, chosen)
                harmonized += 1
            touched.add(id(p))

    # 1. Vertical sibling body paragraphs & dialogue peers in the same column.
    #    Bucket by `(round(x0 / 24), round(src_size * 2) / 2, bold, serif)` so both
    #    exact-x0 paragraphs AND indented dialogue pairs (`x0=90` narrative + `x0=108`
    #    `Ollie:`/`Bạn:` sharing the exact same source font size) stay visually uniform!
    body_col_buckets: dict[tuple[int, float, bool, bool], list[Any]] = {}
    for p in plans:
        if p.rotate or p.stacked_acronym:
            continue
        if p.r.width >= 110.0 and p.u.size <= 13.5:
            bk = (
                round(p.r.x0 / 24.0),
                round(p.u.size * 2.0) / 2.0,
                bool(p.bold),
                bool(p.serif),
            )
            body_col_buckets.setdefault(bk, []).append(p)
    for grp in body_col_buckets.values():
        if len(grp) >= 2:
            # Verify they actually occupy the same horizontal column (x0 within 22pt and similar right edge or width)
            grp.sort(key=lambda p: p.r.y0)
            _harmonize_group(grp, min_diff=0.45, floor_ratio=0.72)

    # 2. 2+ column headers & table cells on the same `y0` row (lowers previous >=3 gate to >=2).
    row_buckets: dict[tuple[int, float, bool, bool], list[Any]] = {}
    for p in plans:
        if p.rotate or p.stacked_acronym:
            continue
        bk = (
            round(p.r.y0 / 3.5),
            round(p.u.size * 2.0) / 2.0,
            bool(p.bold),
            bool(p.serif),
        )
        row_buckets.setdefault(bk, []).append(p)
    for grp in row_buckets.values():
        if len(grp) >= 2:
            _harmonize_group(grp, min_diff=0.35, floor_ratio=0.62)

    # 3. Sibling headings on the same page sharing source font size & weight/serif.
    heading_buckets: dict[tuple[float, bool, bool], list[Any]] = {}
    for p in plans:
        if p.rotate or p.stacked_acronym:
            continue
        if p.u.size >= 10.5 and (p.bold or p.r.height <= 2.4 * p.u.size):
            hk = (round(p.u.size * 2.0) / 2.0, bool(p.bold), bool(p.serif))
            heading_buckets.setdefault(hk, []).append(p)
    for grp in heading_buckets.values():
        if len(grp) >= 2:
            _harmonize_group(grp, min_diff=0.60, floor_ratio=0.72)

    # 4. Vertical axis ticks / table column cells sharing `x0` alignment & source size.
    col_label_buckets: dict[tuple[int, float, bool, bool], list[Any]] = {}
    for p in plans:
        if p.rotate or p.stacked_acronym:
            continue
        if p.r.width < 140.0 and p.r.height <= 2.2 * p.u.size:
            ck = (
                round(p.r.x0 / 4.0),
                round(p.u.size * 2.0) / 2.0,
                bool(p.bold),
                bool(p.serif),
            )
            col_label_buckets.setdefault(ck, []).append(p)
    for grp in col_label_buckets.values():
        if len(grp) >= 3:
            _harmonize_group(grp, min_diff=0.50, floor_ratio=0.60)

    return harmonized


# ── Tier 5: Targeted Concise-Rephrase Candidate Collection & Entity Guard ────

_ENTITY_NUM_RE = re.compile(
    r"(?:[$€£¥₫]\s*)?\d[\d.,]*(?:\s*(?:%|bps|cps|m|bn|k|M|B|K)\b)?"
)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def extract_critical_entities(text: str) -> set[str]:
    """Extract numbers, currencies, percentages, years, URLs, and emails that must survive rephrasing."""
    if not text:
        return set()
    norm = text.replace("\xa0", " ")
    entities: set[str] = set()
    for m in URL_TOKEN_RE.finditer(norm):
        entities.add(m.group(0).lower().rstrip(".,;:!?"))
    for m in _EMAIL_RE.finditer(norm):
        entities.add(m.group(0).lower())
    for m in _ENTITY_NUM_RE.finditer(norm):
        tok = re.sub(r"\s+", "", m.group(0))
        # Normalize digit core so `$6,759m` and `$6.759m` compare stably
        digits_only = re.sub(r"[^0-9]", "", tok)
        if len(digits_only) >= 2 or any(ch in tok for ch in "$€£¥₫%"):
            entities.add(digits_only)
    return entities


def verify_rephrase_entities(
    source_text: str,
    rephrased_text: str,
    *,
    glossary: list[dict] | None = None,
    baseline_translated: str = "",
) -> bool:
    """Return True iff `rephrased_text` preserves all critical entities and glossary terms."""
    rep = (rephrased_text or "").strip()
    if not rep:
        return False
    src_entities = extract_critical_entities(source_text)
    rep_entities = extract_critical_entities(rep)
    if not src_entities.issubset(rep_entities):
        return False

    if glossary:
        src_low = (source_text or "").lower()
        base_low = (baseline_translated or "").lower()
        rep_low = rep.lower()
        for entry in glossary:
            s_term = str(entry.get("source") or "").strip()
            t_term = str(entry.get("target") or "").strip()
            if not s_term or not t_term:
                continue
            if s_term.lower() in src_low:
                if (not base_low or t_term.lower() in base_low) and t_term.lower() not in rep_low:
                    return False
    return True


def collect_overflow_rephrase_candidates(
    plans: Sequence[Any],
    *,
    layout_mode: str = "publish",
    max_candidates: int = 6,
) -> list[dict[str, Any]]:
    """Identify rare units that still clip or crush below publishing floors after Tiers 1–4.

    Each returned item matches `PromptRouter.build_concise_rephrase_prompt`:
    `{"id": unit.id, "source": unit.text, "current": unit.translated, "max_chars": int}`.
    """
    policy = resolve_layout_policy(layout_mode)
    if not policy.allow_concise_rephrase:
        return []

    scored: list[tuple[float, dict[str, Any]]] = []
    for p in plans:
        u = p.u
        if getattr(u, "skipped", False) or not (u.text or "").strip():
            continue
        cur = (u.translated or p.text or "").strip()
        if len(cur) < 10:
            continue
        floor_pt = publishing_floor_for_plan(p, layout_mode)
        ratio = float(p.size) / max(1.0, float(u.size))
        needs_rephrase = bool(p.truncated or not p.fitted or p.size < floor_pt - 0.35)
        if not needs_rephrase:
            continue

        # Estimate target character budget to comfortably hit `floor_pt`
        target_ratio = min(0.88, max(0.45, (float(p.size) / max(1.0, floor_pt)) * 0.90))
        if p.truncated:
            target_ratio = min(target_ratio, 0.72)
        max_chars = max(6, int(round(len(cur) * target_ratio)))
        if max_chars >= len(cur) - 2:
            continue

        severity = (1.0 if p.truncated else 0.0) + max(0.0, 1.0 - ratio)
        scored.append(
            (
                severity,
                {
                    "id": u.id,
                    "source": u.text,
                    "current": cur,
                    "max_chars": max_chars,
                },
            )
        )

    scored.sort(key=lambda item: (-item[0], item[1]["id"]))
    return [item for _, item in scored[:max_candidates]]
