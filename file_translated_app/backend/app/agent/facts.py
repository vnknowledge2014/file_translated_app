"""Measure indisputable layout facts from a page and state them as rules.

The model reproduces what it notices and drops what it does not: across every
run on a 1440x2755 screenshot it wrote the footer bar into normal flow, where
it floated at y~2120-2260 instead of the bottom 64px - or vanished entirely
once the render clipped it. Telling it "reproduce faithfully" is a soft
instruction; telling it "there IS a full-width #007f99 bar from y=2691 to
y=2755, position:absolute bottom:0, do NOT omit it" is a checkable one.

Everything here is measured with plain numpy - no model, no OCR: page
background (modal edge colour), full-width colour bands (row-median colour
with an edge-coverage test so a wide button cannot pass as full-width),
content-column margins, and white-card count. Measured A/B on the screenshot,
two runs per side with the corrected renderer:

    with facts     layout 0.906 / 0.908   footer at exactly y=2691..2755
    without facts  layout 0.740 / 0.749   footer written but floating mid-page

On pages with none of these features the extractor stays silent rather than
inventing constraints: both pages of a vector-diagram PDF correctly yield
"no full-width bars".
"""

from __future__ import annotations

import numpy as np
from PIL import Image

TOL_ROW = 14        # px channel tolerance: "this pixel is the row's colour"
TOL_MERGE = 20      # merge adjacent band rows whose medians differ less than this
TOL_BG = 10         # px channel tolerance: "this pixel is the page background"
MIN_BAND_H = 12     # a colour band must be at least this tall
MIN_COLOUR_DIST = 40  # band colour must differ this much from bg AND from white
MIN_CARD_H = 40     # a major card must be at least this tall
CARD_GAP = 8        # white runs closer than this merge into one card
COL_FRAC = 0.30     # column belongs to the content column above this ink frac


def hexc(c) -> str:
    return "#{:02x}{:02x}{:02x}".format(*(int(v) for v in c))


def load_page(path: str, page_index: int = 0) -> np.ndarray:
    """Return HxWx3 uint8. PDFs are rasterised at the same pixel size the
    regenerate pipeline quotes to the model (CSS px = pt * 96/72)."""
    if path.lower().endswith(".pdf"):
        import pymupdf

        with pymupdf.open(path) as doc:
            page = doc[page_index]
            pix = page.get_pixmap(dpi=96)  # 96 dpi == CSS pixels
            im = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    else:
        with Image.open(path) as raw_im:
            im = raw_im.convert("RGB")
    return np.asarray(im)


def page_background(a: np.ndarray) -> np.ndarray:
    """Modal quantised colour of the 12px frame around the page edges."""
    e = 12
    frame = np.concatenate([
        a[:, :e].reshape(-1, 3), a[:, -e:].reshape(-1, 3),
        a[:e, :].reshape(-1, 3), a[-e:, :].reshape(-1, 3),
    ])
    q = (frame // 8) * 8
    colours, counts = np.unique(q.reshape(-1, 3), axis=0, return_counts=True)
    mode_q = colours[counts.argmax()]
    # refine: mean of frame pixels within the modal bucket's neighbourhood
    close = np.abs(frame.astype(int) - mode_q.astype(int)).max(axis=1) <= 8
    return frame[close].mean(axis=0)


def colour_bands(a: np.ndarray, bg: np.ndarray) -> list[dict]:
    """Full-width horizontal bands whose colour is neither background nor
    white. Returns [{y0, y1, colour}] with y1 exclusive."""
    H, W = a.shape[:2]
    med = np.median(a, axis=1)                                   # H x 3
    close = (np.abs(a.astype(int) - med[:, None, :].astype(int))
             .max(axis=2) <= TOL_ROW)                            # H x W
    cover = close.mean(axis=1)
    # A *full-width* band must reach both page edges: a wide button or panel
    # can win the row median without touching x=0 or x=W. Demand the row's
    # colour dominates the outer 4% strips on both sides.
    e = max(4, W // 25)
    edge_ok = (close[:, :e].mean(axis=1) >= 0.7) & \
              (close[:, -e:].mean(axis=1) >= 0.7)
    is_band_row = (cover >= 0.55) & edge_ok

    groups: list[dict] = []
    cur = None
    for y in range(H):
        if is_band_row[y]:
            if cur is not None and np.abs(med[y] - cur["med"]).max() <= TOL_MERGE:
                cur["y1"] = y + 1
                cur["rows"].append(y)
            else:
                if cur is not None:
                    groups.append(cur)
                cur = {"y0": y, "y1": y + 1, "med": med[y], "rows": [y]}
        else:
            if cur is not None:
                groups.append(cur)
                cur = None
    if cur is not None:
        groups.append(cur)

    bands = []
    white = np.array([255, 255, 255])
    for g in groups:
        if g["y1"] - g["y0"] < MIN_BAND_H:
            continue
        colour = np.median(med[g["rows"]], axis=0)
        if np.abs(colour - bg).max() <= MIN_COLOUR_DIST:
            continue
        if np.abs(colour - white).max() <= MIN_COLOUR_DIST:
            continue
        bands.append({"y0": g["y0"], "y1": g["y1"], "colour": colour})
    return bands


def content_column(a: np.ndarray, bg: np.ndarray, bands: list[dict]):
    """Left/right x of the column holding non-background content, measured on
    the rows outside any full-width colour band."""
    H, W = a.shape[:2]
    keep = np.ones(H, bool)
    for b in bands:
        keep[b["y0"]:b["y1"]] = False
    body = a[keep]
    if body.size == 0:
        return None
    nonbg = np.abs(body.astype(int) - bg.astype(int)).max(axis=2) > TOL_BG
    colfrac = nonbg.mean(axis=0)
    hit = np.where(colfrac > COL_FRAC)[0]
    if hit.size == 0:
        return None
    return int(hit.min()), int(hit.max()) + 1


def white_cards(a: np.ndarray, bg: np.ndarray, bands: list[dict]) -> list[tuple]:
    """Vertical runs of mostly-white rows (the white content cards). Only
    meaningful when the page background itself is not near-white."""
    if np.abs(bg - 255).max() <= 10:
        return []  # background is white itself: cards are indistinguishable
    H = a.shape[0]
    banded = np.zeros(H, bool)
    for b in bands:
        banded[b["y0"]:b["y1"]] = True
    whitefrac = (np.abs(a.astype(int) - 255).max(axis=2) <= 8).mean(axis=1)
    rowis = (whitefrac > 0.5) & ~banded
    runs, start = [], None
    for y in range(H):
        if rowis[y] and start is None:
            start = y
        elif not rowis[y] and start is not None:
            runs.append([start, y])
            start = None
    if start is not None:
        runs.append([start, H])
    merged: list[list] = []
    for r in runs:
        if merged and r[0] - merged[-1][1] <= CARD_GAP:
            merged[-1][1] = r[1]
        elif (
            merged
            and r[0] - merged[-1][1] <= 260
            and not banded[merged[-1][1] : r[0]].any()
        ):
            gap = a[merged[-1][1] : r[0]]
            bg_row_max = (
                np.abs(gap.astype(int) - bg.astype(int)).max(axis=2) <= TOL_BG
            ).mean(axis=1).max()
            white_mean = (np.abs(gap.astype(int) - 255).max(axis=2) <= 8).mean()
            if bg_row_max < 0.45 and white_mean >= 0.06:
                merged[-1][1] = r[1]
            else:
                merged.append(r)
        else:
            merged.append(r)
    return [(r[0], r[1]) for r in merged if r[1] - r[0] >= MIN_CARD_H]



def solid_buttons(a: np.ndarray, bg: np.ndarray, bands: list[dict]) -> list[dict]:
    """Compact solid-fill rectangles carrying light text - the page's buttons.

    The model matched the page background and the full-width bars once those
    were stated as facts, but it kept guessing button colours from the
    downscaled page image: a #f57215 button came back pale orange with tan
    text. A button's fill is as measurable as a band's, so measure it.

    Filters, in order: chroma above 50 separates painted fills from white
    inputs and grey controls; band rows are excluded (the header is not a
    button); 40..700 x 22..90 px with aspect >= 1.6 rejects icons and dots;
    fill covering >= 0.55 of its own bbox rejects thin link text and arrows;
    width under 60% of the page rejects anything banner-like. Validated: the
    screenshot yields its seven buttons and no field, icon or radio; both
    diagram PDF pages yield none (pale panel fills sit below the chroma bar).
    """
    H, W = a.shape[:2]
    banded = np.zeros(H, bool)
    for b in bands:
        banded[b["y0"]:b["y1"]] = True
    ai = a.astype(int)
    chroma = ai.max(axis=2) - ai.min(axis=2)
    mask = (chroma > 50) & ~banded[:, None]

    # connected components on a 2x-downsampled mask (pure numpy union-find)
    m = mask[::2, ::2]
    h2, w2 = m.shape
    labels = np.zeros((h2, w2), np.int32)
    parent = [0]

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    nxt = 1
    for y in range(h2):
        row = m[y]
        x = 0
        while x < w2:
            if not row[x]:
                x += 1
                continue
            x1 = x
            while x1 < w2 and row[x1]:
                x1 += 1
            up = labels[y - 1, x:x1] if y else np.zeros(0, np.int32)
            ids = {find(v) for v in np.unique(up) if v}
            if ids:
                root = min(ids)
                for other in ids:
                    parent[find(other)] = find(root)
            else:
                parent.append(nxt)
                root = nxt
                nxt += 1
            labels[y, x:x1] = root
            x = x1
    flat = labels.ravel()
    roots = np.array([find(v) if v else 0 for v in range(nxt)], np.int32)
    flat = roots[flat]
    labels = flat.reshape(h2, w2)

    out = []
    for lab in np.unique(labels):
        if not lab:
            continue
        ys, xs = np.nonzero(labels == lab)
        y0, y1 = ys.min() * 2, (ys.max() + 1) * 2
        x0, x1 = xs.min() * 2, (xs.max() + 1) * 2
        w, h = x1 - x0, y1 - y0
        if not (40 <= w <= 700 and 22 <= h <= 90):
            continue
        if w / h < 1.6 or w >= 0.60 * W:
            continue
        boxmask = mask[y0:y1, x0:x1]
        if boxmask.mean() < 0.55:
            continue
        # A button is a rectangle: its fill spans a near-constant width on
        # every middle row, edge to edge. The Cloudflare cloud mark passed
        # every other filter (orange, 48x22, aspect 2.2) and would have told
        # the model to draw a button over a logo; its row widths breathe with
        # the cloud's lobes, which is what this rejects.
        rows = boxmask[int(h * 0.12): max(int(h * 0.12) + 1, int(h * 0.88))]
        ext = []
        for rr in rows:
            nz = np.nonzero(rr)[0]
            ext.append(nz[-1] - nz[0] + 1 if nz.size else 0)
        ext = np.asarray(ext)
        # Extent, not count: the white label punches holes in the fill mask,
        # but a rectangle still reaches edge to edge on every row. The cloud's
        # upper lobe only spans half the box, which is what fails here.
        if ext.min() < 0.85 * w or ext.max() - ext.min() > 0.15 * w:
            continue
        box = ai[y0:y1, x0:x1]
        fill = np.median(box[boxmask], axis=0)
        inner = np.abs(box - fill).max(axis=2) > 60
        if inner.mean() < 0.01:  # a plain swatch with no text is not a button
            continue
        text = np.median(box[inner], axis=0)
        out.append({"x0": int(x0), "y0": int(y0), "x1": int(x1), "y1": int(y1),
                    "fill": fill, "text": text})
    out.sort(key=lambda d: (d["y0"], d["x0"]))
    return out


def _inspect_split_notice_box(
    a: np.ndarray, wy0: int, wy1: int, wx0: int, wx1: int
) -> dict:
    """Measure border presence and interior text ink of a split-row white box."""
    box = a[wy0:wy1, wx0:wx1].astype(int)
    bh, bw = box.shape[:2]
    has_border = False
    if bh >= 8 and bw > 40:
        top_e = box[:2, 16:-16].reshape(-1, 3)
        bot_e = box[-2:, 16:-16].reshape(-1, 3)
        edge_dist = max(
            float(np.abs(np.median(top_e, axis=0) - 255).max()),
            float(np.abs(np.median(bot_e, axis=0) - 255).max()),
        )
        has_border = edge_dist > 15.0

    ypad = min(3, max(1, bh // 6))
    xpad = min(8, max(2, bw // 10))
    inner = box[ypad : max(ypad + 1, bh - ypad), xpad : max(xpad + 1, bw - xpad)]
    strong = np.abs(inner - 255).max(axis=2) > 80
    has_ink = int(strong.sum()) >= 50
    ink_colour = None
    ink_align = "left"
    if has_ink:
        ink_colour = np.median(inner[strong], axis=0)
        xs = np.nonzero(strong)[1]
        iw = max(1, inner.shape[1])
        left_pad = int(xs.min())
        right_pad = int(iw - 1 - xs.max())
        if left_pad >= 0.08 * iw and abs(left_pad - right_pad) <= 0.16 * iw:
            ink_align = "center"
    return {
        "has_border": has_border,
        "has_ink": has_ink,
        "ink_colour": ink_colour,
        "ink_align": ink_align,
    }


def _extract_split_bars_and_top_zone(
    a: np.ndarray,
    bg: np.ndarray,
    bands: list[dict],
    col: tuple[int, int] | None,
    raw_cards: list[tuple],
    buttons: list[dict],
) -> tuple[list[tuple], list[dict], tuple[int, int] | None, np.ndarray | None]:
    """Separate partial-width white notice+button rows from full-width cards
    and detect unboxed heading regions above the first card/bar."""
    col_w = (col[1] - col[0]) if col else a.shape[1]
    cards: list[tuple] = []
    split_bars: list[dict] = []

    for wy0, wy1 in raw_cards:
        wh = wy1 - wy0
        w_cols = np.where(
            (np.abs(a[wy0:wy1].astype(int) - 255).max(axis=2) <= 8).mean(axis=0) > 0.5
        )[0]
        matched_sb = None
        if wh <= 90 and w_cols.size > 0:
            wx0, wx1 = int(w_cols.min()), int(w_cols.max()) + 1
            if (wx1 - wx0) < 0.88 * col_w:
                for b_idx, b in enumerate(buttons, start=1):
                    ov = min(wy1, b["y1"]) - max(wy0, b["y0"])
                    if ov >= 0.6 * min(wh, b["y1"] - b["y0"]) and (
                        b["x0"] >= wx1 - 8 or b["x1"] <= wx0 + 8
                    ):
                        box_info = _inspect_split_notice_box(a, wy0, wy1, wx0, wx1)
                        matched_sb = {
                            "y0": wy0,
                            "y1": wy1,
                            "wx0": wx0,
                            "wx1": wx1,
                            "button_idx": b_idx,
                            "button_side": "right" if b["x0"] >= wx1 - 8 else "left",
                            **box_info,
                        }
                        break
        if matched_sb is not None:
            split_bars.append(matched_sb)
        else:
            cards.append((wy0, wy1))

    unboxed_top: tuple[int, int] | None = None
    unboxed_heading_colour: np.ndarray | None = None
    top_y0 = max((b["y1"] for b in bands if b["y0"] <= 10), default=0)
    first_box_y0 = min(
        [c[0] for c in cards] + [sb["y0"] for sb in split_bars], default=0
    )
    if first_box_y0 - top_y0 >= 45:
        zone = a[top_y0:first_box_y0].astype(int)
        ink_mask = np.abs(zone - bg.astype(int)).max(axis=2) > 25
        if int(ink_mask.sum()) >= 150:
            unboxed_top = (int(top_y0), int(first_box_y0))
            sat_mask = (np.abs(zone - bg.astype(int)).max(axis=2) > 80) & (
                (zone.max(axis=2) - zone.min(axis=2)) > 35
            )
            if int(sat_mask.sum()) >= 150:
                unboxed_heading_colour = np.median(zone[sat_mask], axis=0)

    return cards, split_bars, unboxed_top, unboxed_heading_colour


def _card_has_textbox_borders(
    a: np.ndarray, y0: int, y1: int, cx0: int, cx1: int
) -> bool:
    """Detect whether a white card contains rectangular grey-bordered sub-boxes."""
    if y1 - y0 < 28 or cx1 - cx0 < 140:
        return False
    sub = a[y0 + 8 : y1 - 8, cx0 + 20 : cx1 - 20]
    if sub.shape[0] < 12 or sub.shape[1] < 100:
        return False
    mx = sub.max(axis=2).astype(int)
    mn = sub.min(axis=2).astype(int)
    mean = sub.mean(axis=2)
    grey = (mx - mn <= 15) & (mean >= 120) & (mean <= 238)
    cs = np.cumsum(np.pad(grey.astype(int), ((0, 0), (1, 0))), axis=1)
    win = cs[:, 90:] - cs[:, :-90]
    return int((win >= 86).any(axis=1).sum()) >= 2


def _measure_card_details(
    a: np.ndarray,
    cards: list[tuple[int, int]],
    cx0: int,
    cx1: int,
    buttons: list[dict] | None = None,
) -> tuple[tuple[int, int] | None, bool, list[dict], np.ndarray | None]:
    """Measure inner card horizontal padding, divider presence, shaded panels, and red badge ink."""
    cw = cx1 - cx0
    if not cards or cw < 200:
        return None, False, [], None
    left_pads: list[int] = []
    right_pads: list[int] = []
    has_dividers = False
    shaded_panels: list[dict] = []
    red_samples: list[np.ndarray] = []
    btn_mask = np.zeros(a.shape[:2], dtype=bool)
    for b in buttons or []:
        btn_mask[
            max(0, b["y0"] - 2) : min(a.shape[0], b["y1"] + 2),
            max(0, b["x0"] - 2) : min(a.shape[1], b["x1"] + 2),
        ] = True

    for c_idx, (cy0, cy1) in enumerate(cards, start=1):
        if cy1 - cy0 < 40:
            continue
        sub = a[cy0 + 8 : cy1 - 8, cx0 + 8 : cx1 - 8]
        if sub.shape[0] < 16 or sub.shape[1] < 100:
            continue
        sub_btn = btn_mask[cy0 + 8 : cy1 - 8, cx0 + 8 : cx1 - 8]
        rmask = (
            ~sub_btn
            & (
                sub[:, :, 0].astype(int)
                - np.maximum(sub[:, :, 1], sub[:, :, 2]).astype(int)
                > 100
            )
            & (sub[:, :, 1] < 95)
            & (sub[:, :, 2] < 95)
        )
        if int(rmask.sum()) >= 25:
            red_samples.append(sub[rmask])
        nw = np.abs(sub.astype(int) - 255).max(axis=2) > 14
        if nw.any():
            xs = np.where(nw.any(axis=0))[0]
            lp = int(xs[0]) + 8
            rp = cw - (int(xs[-1]) + 8)
            left_pads.append(lp)
            right_pads.append(rp)
            inner_span = max(1, int(xs[-1]) - int(xs[0]))
            if inner_span >= 200:
                mx = sub[:, xs[0] : xs[-1] + 1].max(axis=2).astype(int)
                mn = sub[:, xs[0] : xs[-1] + 1].min(axis=2).astype(int)
                mean = sub[:, xs[0] : xs[-1] + 1].mean(axis=2)
                rule_px = (mx - mn <= 12) & (mean >= 180) & (mean <= 246)
                rule_rows = np.where(rule_px.mean(axis=1) >= 0.80)[0]
                # A standalone 1-2px divider line (not top/bottom of a shaded panel)
                if 1 <= len(rule_rows) <= 4:
                    # Check interior between rule rows isn't shaded grey
                    if len(rule_rows) == 1 or (rule_rows[-1] - rule_rows[0] <= 2):
                        has_dividers = True

        # Detect shaded inner panels / upload dropzones (uniform light grey 218..246)
        smx = sub.max(axis=2).astype(int)
        smn = sub.min(axis=2).astype(int)
        smean = sub.mean(axis=2)
        shaded_px = (smx - smn <= 12) & (smean >= 218) & (smean <= 246)
        row_shaded = shaded_px.sum(axis=1) >= max(240, int(0.35 * cw))
        if int(row_shaded.sum()) >= 70:
            ry = np.where(row_shaded)[0]
            py0_rel, py1_rel = int(ry[0]), int(ry[-1]) + 1
            if py1_rel - py0_rel >= 70:
                band_mask = shaded_px[py0_rel:py1_rel]
                col_shaded = band_mask.mean(axis=0) >= 0.55
                if col_shaded.any():
                    pxs = np.where(col_shaded)[0]
                    px0 = cx0 + 8 + int(pxs[0])
                    px1 = cx0 + 8 + int(pxs[-1]) + 1
                    py0 = cy0 + 8 + py0_rel
                    py1 = cy0 + 8 + py1_rel
                    if px1 - px0 >= 260:
                        p_fill = np.median(
                            a[py0 + 6 : py1 - 6, px0 + 6 : px1 - 6].reshape(-1, 3),
                            axis=0,
                        )
                        # Sample 1-2px perimeter just outside shaded interior for solid border
                        top_b = a[max(0, py0 - 2) : py0 + 1, px0 + 12 : px1 - 12]
                        b_mx = top_b.max(axis=2).astype(int)
                        b_mn = top_b.min(axis=2).astype(int)
                        b_mean = top_b.mean(axis=2)
                        b_mask = (b_mx - b_mn <= 15) & (b_mean >= 110) & (b_mean <= 215)
                        border_solid = bool(
                            top_b.size and float(b_mask.any(axis=0).mean()) >= 0.80
                        )
                        border_col = (
                            np.median(top_b[b_mask], axis=0)
                            if int(b_mask.sum()) >= 20
                            else np.array([153.0, 153.0, 153.0])
                        )
                        # Measure horizontal center of interior ink (icon + caption)
                        p_in = a[py0 + 6 : py1 - 6, px0 + 6 : px1 - 6].astype(int)
                        p_ink = np.abs(p_in - p_fill.astype(int)).max(axis=2) > 22
                        content_cx = (px0 + px1) // 2
                        if int(p_ink.sum()) >= 60:
                            ixs = np.where(p_ink.any(axis=0))[0]
                            content_cx = px0 + 6 + (int(ixs[0]) + int(ixs[-1])) // 2
                        shaded_panels.append(
                            {
                                "card_idx": c_idx,
                                "x0": int(px0),
                                "y0": int(py0),
                                "x1": int(px1),
                                "y1": int(py1),
                                "fill": p_fill,
                                "border_colour": border_col,
                                "border_solid": border_solid,
                                "content_cx": int(content_cx),
                            }
                        )

    card_padding: tuple[int, int] | None = None
    if left_pads and right_pads:
        med_lp = int(round(float(np.median(left_pads))))
        min_rp = max(24, int(min(right_pads)))
        if med_lp >= 48 and (cw - med_lp - min_rp) >= int(0.55 * cw):
            card_padding = (med_lp, min_rp)

    red_accent: np.ndarray | None = None
    if red_samples:
        all_red = np.concatenate(red_samples, axis=0)
        if len(all_red) >= 80:
            red_accent = np.median(all_red, axis=0)

    return card_padding, has_dividers, shaded_panels, red_accent


def measure(path: str, page_index: int = 0) -> dict:
    a = load_page(path, page_index)
    H = a.shape[0]
    bg = page_background(a)
    bands = colour_bands(a, bg)
    col = content_column(a, bg, bands)
    raw_cards = white_cards(a, bg, bands)
    buttons = solid_buttons(a, bg, bands)
    cards, split_bars, unboxed_top, unboxed_heading_colour = (
        _extract_split_bars_and_top_zone(a, bg, bands, col, raw_cards, buttons)
    )
    cards_borderless = False
    cards_without_textboxes: list[int] = []
    card_padding: tuple[int, int] | None = None
    cards_have_dividers = False
    shaded_panels: list[dict] = []
    card_red_accent: np.ndarray | None = None
    card_gap: int | None = None
    card_min_heights: list[int] = []
    if cards and col and (col[1] - col[0]) > 60:
        cy0, cy1 = cards[0]
        cx0, cx1 = col
        if cy1 - cy0 >= MIN_CARD_H:
            top_edge = a[cy0 : cy0 + 2, cx0 + 24 : cx1 - 24].reshape(-1, 3).astype(int)
            if top_edge.size and float(np.abs(np.median(top_edge, axis=0) - 255).max()) <= 12.0:
                cards_borderless = True
        if len(cards) >= 2:
            box_flags = [
                _card_has_textbox_borders(a, y0, y1, cx0, cx1) for y0, y1 in cards
            ]
            if any(box_flags) and not all(box_flags):
                cards_without_textboxes = [
                    idx for idx, flag in enumerate(box_flags, start=1) if not flag
                ]
            gaps = [
                cards[i][0] - cards[i - 1][1]
                for i in range(1, len(cards))
                if 4 <= cards[i][0] - cards[i - 1][1] <= 120
            ]
            card_gap = int(round(float(np.median(gaps)))) if gaps else 24
            raw_hs = [y1 - y0 for y0, y1 in cards]
            bot_bands = [b["y0"] for b in bands if b["y1"] >= H - 8]
            limit_y = (min(bot_bands) - 16) if bot_bands else (H - 16)
            body_btn_y1 = [b["y1"] for b in buttons if b["y1"] <= limit_y + 16]
            lowest_y1 = max([cards[-1][1]] + body_btn_y1)
            slack = max(0, limit_y - lowest_y1)
            target_headroom = min(110, max(48, 16 * len(cards)))
            total_h = sum(raw_hs)
            shave = max(0, target_headroom - slack)
            scale = max(0.85, (total_h - shave) / max(1, total_h))
            card_min_heights = [max(48, int(round(h * scale))) for h in raw_hs]
        card_padding, cards_have_dividers, shaded_panels, card_red_accent = (
            _measure_card_details(a, cards, cx0, cx1, buttons=buttons)
        )
    return {
        "size": (a.shape[1], a.shape[0]),
        "bg": bg,
        "bands": bands,
        "column": col,
        "cards": cards,
        "cards_borderless": cards_borderless,
        "cards_without_textboxes": cards_without_textboxes,
        "card_padding": card_padding,
        "cards_have_dividers": cards_have_dividers,
        "shaded_panels": shaded_panels,
        "card_red_accent": card_red_accent,
        "card_gap": card_gap,
        "card_min_heights": card_min_heights,
        "split_bars": split_bars,
        "unboxed_top": unboxed_top,
        "unboxed_heading_colour": unboxed_heading_colour,
        "buttons": buttons,
    }


def _button_zone(b: dict, W: int, H: int) -> tuple[str, str]:
    """Classify a button's coarse vertical section and horizontal alignment."""
    cy = (b["y0"] + b["y1"]) * 0.5
    cx = (b["x0"] + b["x1"]) * 0.5
    vzone = "top" if cy < H * 0.25 else ("bottom" if cy > H * 0.75 else "middle")
    hzone = (
        "left-aligned"
        if cx < W * 0.38
        else ("right-aligned" if cx > W * 0.62 else "horizontally centred")
    )
    return vzone, hzone


def _group_button_rows(
    buttons: list[dict], y_tol: int = 16
) -> list[list[tuple[int, dict]]]:
    """Partition reading-ordered buttons into distinct horizontal rows."""
    rows: list[list[tuple[int, dict]]] = []
    for idx, b in enumerate(buttons, start=1):
        if rows and abs(b["y0"] - rows[-1][0][1]["y0"]) <= y_tol:
            rows[-1].append((idx, b))
        else:
            rows.append([(idx, b)])
    return [sorted(row, key=lambda pair: pair[1]["x0"]) for row in rows]


def facts_block(m: dict) -> str:
    """Render measurements as English MUST rules for the prompt."""
    W, H = m["size"]
    lines = [
        "MEASURED LAYOUT FACTS (extracted programmatically from the source "
        "page - these are indisputable ground truth and every one MUST appear "
        "in your HTML):",
        f"- The page background colour MUST be {hexc(m['bg'])} "
        f"(page is {W}x{H}px).",
        f"- The body MUST be exactly {W}x{H}px with overflow:hidden and "
        f"position:relative. The screenshot is taken at exactly {W}x{H}px: "
        f"anything your flow pushes below y={H}px is cut off and lost.",
    ]
    for b in m["bands"]:
        y0, y1, c = b["y0"], b["y1"], hexc(b["colour"])
        where = ""
        if y0 <= 5:
            where = (
                " (the top header bar - use position:absolute; top:0; "
                f"left:0; width:100%; height:{y1 - y0}px)"
            )
        elif y1 >= H - 5:
            where = (
                " (the footer bar at the very bottom - normal flow WILL "
                "misplace it, so it MUST be position:absolute; bottom:0; "
                f"left:0; width:100%; height:{y1 - y0}px on the "
                f"{W}x{H}px body; do NOT omit it)"
            )
        lines.append(
            f"- There MUST be a full-width solid {c} horizontal bar spanning "
            f"x=0..{W}px, from y={y0}px to y={y1}px{where}."
        )
    if not m["bands"]:
        lines.append(
            "- The page has no full-width solid colour bars; do not invent any."
        )
    if m["column"]:
        x0, x1 = m["column"]
        lines.append(
            f"- The main content column runs from x={x0}px to x={x1}px: "
            f"left margin {x0}px, right margin {W - x1}px (exact column width "
            f"`width:{x1 - x0}px; margin-left:{x0}px` — NEVER combine `width:100%` "
            f"with `margin-left:{x0}px`). Content MUST NOT extend past x={x1}px."
        )
    unboxed_top = m.get("unboxed_top")
    if unboxed_top:
        uy0, uy1 = unboxed_top
        hc = m.get("unboxed_heading_colour")
        hc_clause = (
            f" Render the main page title in bold {hexc(hc)} (`color:{hexc(hc)}; font-weight:700`)."
            if hc is not None
            else ""
        )
        lines.append(
            f"- Unboxed page heading zone (y={uy0}..{uy1}px, ABOVE all white "
            f"cards): any back-link, reference code, and main page title in "
            f"this zone sit DIRECTLY on the {hexc(m['bg'])} page background "
            "with NO white card behind them. NEVER place the page title inside "
            f"Card #1.{hc_clause}"
        )
    split_bars = m.get("split_bars", [])
    split_btn_map = {sb["button_idx"]: sb for sb in split_bars}
    for sb in split_bars:
        notice_side = "left" if sb["button_side"] == "right" else "right"
        has_ink = bool(sb.get("has_ink"))
        has_border = bool(sb.get("has_border"))
        ink_c = sb.get("ink_colour")
        ink_align = sb.get("ink_align") or "center"
        justify = "center" if ink_align == "center" else "flex-start"
        border_css = "border:none; box-shadow:none; " if not has_border else ""
        extra_notice_rule = ""
        if has_ink and not has_border:
            ink_hex = hexc(ink_c) if ink_c is not None else "#f8812b"
            extra_notice_rule = (
                f" CRITICAL: This white (#ffffff) notice box is a BORDERLESS static "
                f"banner `<div>` (NOT a text `<input>` or search bar!) and IT CONTAINS "
                f"the bold {ink_hex} notice/deadline text inside it (`color:{ink_hex}; "
                f"font-weight:700; text-align:{ink_align}`). Place that translated notice "
                f"text INSIDE this white (#ffffff) `<div>` — NEVER place that notice text "
                f"outside/above the split row on the {hexc(m['bg'])} background, and NEVER "
                f"emit an empty `<input>` inside this split row!"
            )
        btns_all = m.get("buttons") or []
        b_idx = int(sb.get("button_idx", 0))
        sb_btn = btns_all[b_idx - 1] if 1 <= b_idx <= len(btns_all) else None
        if sb_btn is not None:
            if sb["button_side"] == "right":
                split_gap_px = max(8, int(sb_btn["x0"] - sb["wx1"]))
            else:
                split_gap_px = max(8, int(sb["wx0"] - sb_btn["x1"]))
        else:
            split_gap_px = 24
        lines.append(
            f"- Split notice+action row at y={sb['y0']}..{sb['y1']}px (ABOVE "
            f"Card #1, separated from Card #1 by {hexc(m['bg'])} background): "
            "MUST be a separate horizontal flex row (display:flex; "
            f"align-items:stretch; gap:{split_gap_px}px; margin-bottom:24px) containing a "
            f"white (#ffffff) notice box on the {notice_side} (flex:1; "
            f"background:#ffffff; {border_css}display:flex; align-items:center; "
            f"justify-content:{justify}; min-height:{sb['y1'] - sb['y0']}px; padding:0 16px) and "
            f"Button #{sb['button_idx']} on the {sb['button_side']} "
            "(flex:0 0 auto). NEVER merge this notice box or Button "
            f"#{sb['button_idx']} into Card #1.{extra_notice_rule}"
        )
    cards_list = m.get("cards") or []

    def _card_owner(b_dict: dict) -> int | None:
        b_cy = (b_dict["y0"] + b_dict["y1"]) * 0.5
        for c_i, (cy0, cy1) in enumerate(cards_list, start=1):
            if cy0 <= b_cy <= cy1:
                return c_i
        return None

    buttons = m.get("buttons", [])
    for row in _group_button_rows(buttons):
        vzone, hzone = _button_zone(row[0][1], W, H)
        if len(row) == 1:
            idx, b = row[0]
            bw, bh = b["x1"] - b["x0"], b["y1"] - b["y0"]
            tc = b["text"]
            tname = "white" if min(tc) > 200 else hexc(tc)
            sb_ref = split_btn_map.get(idx)
            owner_c = _card_owner(b)
            zone_label = f"inside Card #{owner_c}" if owner_c else f"{vzone} section"
            align_css = ""
            align_note = ""
            if not sb_ref and hzone == "left-aligned":
                align_css = " display:inline-flex; align-items:center; justify-content:center; align-self:flex-start; margin-left:0; margin-right:auto;"
                align_note = " Keep strictly LEFT-ALIGNED flush with the card/section inner left edge — NEVER centre this button horizontally!"
            elif not sb_ref and hzone == "right-aligned":
                align_css = " display:inline-flex; align-items:center; justify-content:center; align-self:flex-end; margin-left:auto; margin-right:0;"
            if sb_ref:
                placement_hint = (
                    f"Place on the {sb_ref['button_side']} side of the "
                    f"y={sb_ref['y0']}..{sb_ref['y1']}px split flex row ABOVE "
                    "Card #1 (NOT inside Card #1; do NOT use position:absolute)."
                )
            elif owner_c:
                placement_hint = (
                    f"Place inside Card #{owner_c} normal flow (do NOT use "
                    "position:absolute on buttons) so expanded translated labels "
                    f"never overlap.{align_note}"
                )
            else:
                placement_hint = (
                    "Place inside normal card/section flow (do NOT use "
                    "position:absolute on buttons) so expanded translated labels "
                    f"never overlap.{align_note}"
                )
            lines.append(
                f"- Button #{idx} ({zone_label}, {hzone}): solid "
                f"{hexc(b['fill'])} fill with {tname} bold centred text, "
                f"min-width:{bw}px; min-height:{bh}px; padding:8px 16px; "
                f"border-radius:4px; white-space:normal;{align_css} {placement_hint}"
            )
        else:
            specs = "; ".join(
                f"Button #{idx} (solid {hexc(b['fill'])} fill, "
                f"{'white' if min(b['text']) > 200 else hexc(b['text'])} bold "
                f"centred text, min-width:{b['x1'] - b['x0']}px, "
                f"min-height:{b['y1'] - b['y0']}px, padding:8px 16px)"
                for idx, b in row
            )
            row_mid_x = (row[0][1]["x0"] + row[-1][1]["x1"]) * 0.5
            justify_css = (
                " justify-content:center;"
                if abs(row_mid_x - W * 0.5) <= W * 0.08
                else ""
            )
            outside_note = ""
            if cards_list and row[0][1]["y0"] > cards_list[-1][1]:
                outside_note = (
                    f" BELOW Card #{len(cards_list)} directly on the "
                    f"{hexc(m['bg'])} background"
                )
            lines.append(
                f"- Horizontal button group ({vzone} section{outside_note}, {len(row)} "
                "buttons side-by-side) MUST use a flex row container "
                f"(display:flex; flex-direction:row; flex-wrap:wrap; gap:20px;{justify_css} "
                "align-items:center; do NOT use position:absolute on buttons) "
                f"containing in left-to-right order: {specs}."
            )
    if buttons:
        lines.append(
            f"- These {len(buttons)} buttons (#1..#{len(buttons)}) are ALL "
            "the solid buttons on the page. Render each source button once in "
            "its logical card/section flow — do not add or duplicate buttons."
        )
    if m["cards"]:
        border_hint = (
            " (flat borderless cards: `background:#ffffff; border:none; border-radius:4px`)"
            if m.get("cards_borderless")
            else ""
        )
        lines.append(
            f"- The content column contains {len(m['cards'])} distinct "
            f"full-width white (#ffffff) card blocks stacked vertically{border_hint}, "
            f"separated by the {hexc(m['bg'])} background. Reproduce all "
            f"{len(m['cards'])}."
        )
        cpad = m.get("card_padding")
        if cpad:
            lp, rp = cpad
            lines.append(
                f"- Every white card block MUST preserve source inner horizontal "
                f"padding (`padding:32px {rp}px 32px {lp}px; box-sizing:border-box`) "
                "so headings, labels, dropzones, textareas, and card buttons start at "
                "their exact source horizontal anchor (flexing only where translated "
                "text grows longer)."
            )
        if not m.get("cards_have_dividers", True):
            lines.append(
                "- Cards contain NO horizontal divider lines (`<hr>` or row "
                "`border-bottom`) in the source image — do NOT invent grey horizontal "
                "borders under card headings or between key/value rows."
            )
        mhs = m.get("card_min_heights") or []
        if len(m["cards"]) >= 2 and len(mhs) == len(m["cards"]):
            gap_px = m.get("card_gap") or 24
            mh_specs = ", ".join(
                f"Card #{i} `min-height:{mh}px`"
                for i, mh in enumerate(mhs, start=1)
            )
            lines.append(
                f"- Preserve source vertical card rhythm (`margin-bottom:{gap_px}px` "
                "between cards; use `min-height` with `height:auto` and "
                "`box-sizing:border-box` — NEVER fixed `height` — so cards stay at "
                "their source vertical positions and only expand if translated text "
                f"wraps onto extra lines): {mh_specs}. Space form rows proportionally "
                "(`gap:20px`..`24px`) inside each card."
            )
        red_acc = m.get("card_red_accent")
        if red_acc is not None:
            r_hex = hexc(red_acc)
            lines.append(
                f"- Inline required/warning markers inside cards use red {r_hex} text "
                f"(`color:{r_hex}`) — preserve this red colour rather than recolouring "
                "required badges to orange."
            )
        no_tb = m.get("cards_without_textboxes") or []
        if no_tb:
            card_refs = ", ".join(f"#{idx}" for idx in no_tb)
            lines.append(
                f"- Card(s) {card_refs} contain NO rectangular text `<input>` or "
                "`<textarea>` boxes in the source image — render key/value rows in "
                f"Card(s) {card_refs} as plain borderless read-only text (plus "
                "radio/checkbox controls where visible), NEVER wrapped inside "
                "`<input type=\"text\">` boxes!"
            )
        for sp in m.get("shaded_panels") or []:
            sp_w = sp["x1"] - sp["x0"]
            sp_h = sp["y1"] - sp["y0"]
            fill_h = hexc(sp["fill"])
            bcol_h = hexc(sp["border_colour"])
            bstyle = "solid" if sp.get("border_solid", True) else "dashed"
            anti_bstyle = "NEVER `dashed`!" if bstyle == "solid" else ""
            panel_cx = (sp["x0"] + sp["x1"]) // 2
            ccx = sp.get("content_cx", panel_cx)
            pl, pr = 16, 16
            asym_note = ""
            if abs(ccx - panel_cx) > 40 and sp_w >= 260:
                max_pad = int(0.45 * sp_w)
                if ccx < panel_cx:
                    pr = min(max_pad, 16 + int(2 * (panel_cx - ccx)))
                else:
                    pl = min(max_pad, 16 + int(2 * (ccx - panel_cx)))
                asym_note = (
                    f" Keep `padding:16px {pr}px 16px {pl}px` so the flow upload icon "
                    f"`<img data-asset=\"...\">` and translated caption stay centred "
                    f"around x={ccx}px (their exact source horizontal position) while "
                    "still having wide room for translated text expansion."
                )
            lines.append(
                f"- Shaded inner panel / upload dropzone inside Card #{sp['card_idx']} "
                f"(y={sp['y0']}..{sp['y1']}px, width ~{sp_w}px, min-height:{sp_h}px): "
                f"MUST use solid {fill_h} background with a `1px {bstyle} {bcol_h}` "
                f"border (`background:{fill_h}; border:1px {bstyle} {bcol_h}; "
                f"border-radius:4px; min-height:{sp_h}px; box-sizing:border-box; "
                f"display:flex; flex-direction:column; align-items:center; "
                f"justify-content:center; gap:10px; text-align:center; "
                f"padding:16px {pr}px 16px {pl}px` {anti_bstyle}).{asym_note}"
            )
    if m.get("cards") or buttons:
        lines.append(
            "- Text <input> and <select> fields inside form cards MUST preserve "
            "their relative source widths (compact min-width:180px for short "
            "3-8 digit/paired code fields, min-width:260px up to ~480px for "
            "single full-name fields; box-sizing:border-box) so translated "
            "placeholder text is never clipped. Render grey example/placeholder "
            'hints INSIDE each `<input placeholder="...">` attribute itself — '
            "NEVER emit placeholder hints as separate text outside/beside the `<input>` box!"
        )
    return "\n".join(lines)

