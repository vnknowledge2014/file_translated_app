"""Model-free detection of icon/logo-like regions in a FLAT page image.

The regenerate lane's harvest_assets() only lifts rasters embedded in a PDF;
a flat PNG has none, so brand marks and nav icons get invented by the model.
This module finds compact, colour-saturated, non-text regions in the source
pixels and returns them in the exact dict shape harvest_assets() produces, so
the existing data-asset protocol (composite_assets + restore net) can put the
original crops back.

Filters, per the probe brief:
  (i)  candidate ink must contain saturated colour (chroma) - grey form
       controls, grey arrows and plain dark text never qualify;
  (ii) each region under ~4% of the page area, compact aspect;
  (iii) NOT dominated by source-script text: a bare glyph run is rejected, and
       a "ring + inner glyph run" (a button: CJK text on a colour fill) is
       rejected when the inner blobs are square-pitched CJK-like. A logo may
       contain stylised Latin (narrow, variable-width blobs) and survives.
"""

from __future__ import annotations

import base64
import io

import numpy as np
from PIL import Image

# Tunables (fractions of page size where possible, so they scale).
_TILE = 32            # local-background estimation tile, px
_OBJ_THRESH = 90      # sum |RGB - local bg| above this = "object" pixel
_MERGE_PAD = 2        # blob bboxes closer than 2*pad merge into one group
_MIN_SIDE = 14        # candidate must be at least this many px each side
_MAX_AREA_FRAC = 0.04 # candidate bbox must stay under 4% of page area
_MAX_ASPECT = 4.5     # wider/taller than this = banner, heading or field, not icon
_CHROMA_SAT = 60      # chroma above this counts as "saturated"
_MIN_SAT_PX = 30      # at least this many saturated ink px
_MIN_SAT_FRAC = 0.04  # ... and at least this fraction of the ink
_MARGIN = 2           # crop margin around the tightened bbox
_MAX_ASSETS = 10


# ── connected components (pure numpy/python, 8-connectivity, run-length) ─────

def _label_runs(mask: np.ndarray):
    """Label a boolean mask; return list of components [{'bbox','area','runs'}]."""
    H, W = mask.shape
    parent: list[int] = []

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    runs = []          # (y, x0, x1, run_id)
    prev_row: list[tuple[int, int, int]] = []  # (x0, x1, run_id)
    for y in range(H):
        row = mask[y]
        if not row.any():
            prev_row = []
            continue
        d = np.diff(row.astype(np.int8))
        starts = list(np.where(d == 1)[0] + 1)
        ends = list(np.where(d == -1)[0] + 1)
        if row[0]:
            starts = [0] + starts
        if row[-1]:
            ends = ends + [W]
        cur_row = []
        for x0, x1 in zip(starts, ends):
            rid = len(parent)
            parent.append(rid)
            runs.append((y, x0, x1, rid))
            # 8-connectivity: overlap with prev-row runs expanded by 1
            for px0, px1, pid in prev_row:
                if px0 < x1 + 1 and px1 > x0 - 1:
                    union(pid, rid)
            cur_row.append((x0, x1, rid))
        prev_row = cur_row

    comps: dict[int, dict] = {}
    for y, x0, x1, rid in runs:
        root = find(rid)
        c = comps.get(root)
        if c is None:
            comps[root] = {"bbox": [x0, y, x1, y + 1], "area": x1 - x0,
                           "runs": [(y, x0, x1)]}
        else:
            b = c["bbox"]
            b[0] = min(b[0], x0)
            b[1] = min(b[1], y)
            b[2] = max(b[2], x1)
            b[3] = max(b[3], y + 1)
            c["area"] += x1 - x0
            c["runs"].append((y, x0, x1))
    return list(comps.values())


# ── grouping ─────────────────────────────────────────────────────────────────

def _merge_groups(comps: list[dict], pad: int):
    """Transitively merge components whose padded bboxes intersect."""
    n = len(comps)
    parent = list(range(n))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    boxes = [c["bbox"] for c in comps]
    order = sorted(range(n), key=lambda i: boxes[i][0])
    for ii, i in enumerate(order):
        bi = boxes[i]
        for j in order[ii + 1:]:
            bj = boxes[j]
            if bj[0] - pad > bi[2] + pad:
                break
            if (bi[0] - pad < bj[2] + pad and bj[0] - pad < bi[2] + pad and
                    bi[1] - pad < bj[3] + pad and bj[1] - pad < bi[3] + pad):
                ri, rj = find(i), find(j)
                if ri != rj:
                    parent[rj] = ri
    groups: dict[int, dict] = {}
    for i in range(n):
        r = find(i)
        g = groups.setdefault(r, {"members": [], "bbox": list(comps[i]["bbox"])})
        g["members"].append(comps[i])
        b, c = g["bbox"], comps[i]["bbox"]
        b[0] = min(b[0], c[0])
        b[1] = min(b[1], c[1])
        b[2] = max(b[2], c[2])
        b[3] = max(b[3], c[3])
    return list(groups.values())


# ── text-run / CJK heuristics ────────────────────────────────────────────────

def _is_text_run(blobs: list[dict]) -> bool:
    """>=3 similar-height blobs on one horizontal line = a run of glyphs."""
    bs = [b for b in blobs if b["area"] >= 6]
    if len(bs) < 3:
        return False
    hs = sorted(b["bbox"][3] - b["bbox"][1] for b in bs)
    med_h = hs[len(hs) // 2]
    if med_h == 0 or hs[-1] > 1.7 * med_h:
        return False
    centers = [(b["bbox"][1] + b["bbox"][3]) / 2 for b in bs]
    mid = sorted(centers)[len(centers) // 2]
    if any(abs(c - mid) > 0.45 * med_h for c in centers):
        return False
    xs = [b["bbox"][0] for b in bs] + [b["bbox"][2] for b in bs]
    return (max(xs) - min(xs)) >= 1.8 * med_h


def _cjk_like(blobs: list[dict]) -> bool:
    """Square-ish, similar-size blobs = CJK glyphs (Latin runs are narrow/varied)."""
    bs = [b for b in blobs if b["area"] >= 6]
    if not bs:
        return False
    sq = 0
    for b in bs:
        w = b["bbox"][2] - b["bbox"][0]
        h = b["bbox"][3] - b["bbox"][1]
        if h > 0 and 0.7 <= w / h <= 1.45:
            sq += 1
    return sq / len(bs) >= 0.5


def _is_text_on_fill(a: np.ndarray, bbox) -> bool:
    """A saturated solid fill whose interior ink is a glyph run = a button.

    Independent of the object-mask connectivity: on a filled button the border
    and the glyphs can fuse into one component, hiding the text from the
    ring/inner test. Re-derive the interior against the dominant fill colour.
    """
    x0, y0, x1, y1 = bbox
    region = a[y0:y1, x0:x1]
    w, h = x1 - x0, y1 - y0
    q = (region // 24).reshape(-1, 3)
    colors, counts = np.unique(q, axis=0, return_counts=True)
    i = counts.argmax()
    frac = counts[i] / len(q)
    dom = colors[i] * 24 + 12
    if frac < 0.5 or (dom.max() - dom.min()) <= _CHROMA_SAT:
        return False  # not a saturated solid fill
    inner_mask = np.abs(region - dom).sum(axis=2) > 120
    blobs = [b for b in _label_runs(inner_mask)
             if b["area"] >= 6
             and not ((b["bbox"][2] - b["bbox"][0]) >= 0.85 * w
                      and (b["bbox"][3] - b["bbox"][1]) >= 0.85 * h)]
    return _is_text_run(blobs) or (len(blobs) >= 2 and _cjk_like(blobs))


# ── bbox tightening ──────────────────────────────────────────────────────────

def _tighten(a: np.ndarray, bbox, pad: int = 3):
    """Shrink a bbox to the pixels that differ from the surrounding frame colour."""
    H, W = a.shape[:2]
    for _ in range(2):
        x0, y0, x1, y1 = bbox
        fx0, fy0 = max(0, x0 - pad), max(0, y0 - pad)
        fx1, fy1 = min(W, x1 + pad), min(H, y1 + pad)
        frame_mask = np.zeros((fy1 - fy0, fx1 - fx0), bool)
        frame_mask[:, :] = True
        frame_mask[y0 - fy0:y1 - fy0, x0 - fx0:x1 - fx0] = False
        frame = a[fy0:fy1, fx0:fx1][frame_mask]
        if len(frame) == 0:
            return bbox
        dom = np.median(frame, axis=0)
        if (np.abs(frame - dom).sum(axis=1) < 60).mean() < 0.7:
            return bbox  # frame not uniform; keep as-is
        region = a[y0:y1, x0:x1]
        keep = np.abs(region - dom).sum(axis=2) > 60
        if not keep.any():
            return bbox
        ys, xs = np.where(keep)
        nb = (x0 + int(xs.min()), y0 + int(ys.min()),
              x0 + int(xs.max()) + 1, y0 + int(ys.max()) + 1)
        if (nb[2] - nb[0]) * (nb[3] - nb[1]) < 0.25 * (x1 - x0) * (y1 - y0):
            return bbox
        if nb == tuple(bbox):
            return nb
        bbox = nb
    return tuple(bbox)


# ── main entry ───────────────────────────────────────────────────────────────

def detect_flat_assets(src_path: str, debug: bool = False):
    """Find icon/logo-like crops in a flat image.

    Returns (assets, rejected) where assets match harvest_assets()'s schema
    plus a 'bbox_px' key, and rejected is a list of (bbox, reason) for audit.
    """
    with Image.open(src_path) as raw_im:
        im = raw_im.convert("RGB")
    a = np.asarray(im).astype(np.int16)
    H, W = a.shape[:2]

    # local background = per-tile per-channel median, expanded back to pixels
    ty, tx = -(-H // _TILE), -(-W // _TILE)
    pad_a = np.pad(a, ((0, ty * _TILE - H), (0, tx * _TILE - W), (0, 0)),
                   mode="edge")
    tiles = pad_a.reshape(ty, _TILE, tx, _TILE, 3).transpose(0, 2, 1, 3, 4)
    bg = np.median(tiles.reshape(ty, tx, -1, 3), axis=2)
    bg_full = np.repeat(np.repeat(bg, _TILE, axis=0), _TILE, axis=1)[:H, :W]
    obj = np.abs(a - bg_full).sum(axis=2) > _OBJ_THRESH

    comps = [c for c in _label_runs(obj) if c["area"] >= 4]
    groups = _merge_groups(comps, _MERGE_PAD)

    def _merge_vertical_icon_parts(grps: list[dict]) -> list[dict]:
        """Merge vertically-aligned icon sub-parts (e.g. upload arrow + tray bar)."""
        merged = list(grps)
        changed = True
        while changed:
            changed = False
            for i in range(len(merged)):
                ax0, ay0, ax1, ay1 = merged[i]["bbox"]
                aw = ax1 - ax0
                if aw < 24 or aw > 110:
                    continue
                for j in range(i + 1, len(merged)):
                    bx0, by0, bx1, by1 = merged[j]["bbox"]
                    bw = bx1 - bx0
                    ov_x = min(ax1, bx1) - max(ax0, bx0)
                    vgap = max(by0 - ay1, ay0 - by1, 0)
                    if (
                        ov_x >= 0.75 * max(aw, bw)
                        and vgap <= 8
                        and (max(ay1, by1) - min(ay0, by0)) <= 110
                    ):
                        merged[i] = {
                            "members": merged[i]["members"] + merged[j]["members"],
                            "bbox": [
                                min(ax0, bx0),
                                min(ay0, by0),
                                max(ax1, bx1),
                                max(ay1, by1),
                            ],
                        }
                        merged.pop(j)
                        changed = True
                        break
                if changed:
                    break
        return merged

    chroma = a.max(axis=2) - a.min(axis=2)
    accepted, rejected, textish = [], [], []
    queue = list(groups)
    while queue:
        g = queue.pop(0)
        x0, y0, x1, y1 = g["bbox"]
        w, h = x1 - x0, y1 - y0
        n_members = len([m for m in g["members"] if m["area"] >= 6])
        if w < _MIN_SIDE or h < _MIN_SIDE:
            continue  # too small to be an icon; not even worth logging
        # ring = a member blob spanning nearly the whole group bbox: the border
        # of a box/disc against a different-coloured background.
        ring = None
        inner = []
        for m in g["members"]:
            mb = m["bbox"]
            if (mb[2] - mb[0]) >= 0.85 * w and (mb[3] - mb[1]) >= 0.85 * h:
                if ring is None or m["area"] > ring["area"]:
                    if ring is not None:
                        inner.append(ring)
                    ring = m
                    continue
            inner.append(m)
        # If a neutral/unsaturated outer container border (e.g. a wide shaded
        # dropzone or card frame, NEVER a saturated coloured button) exceeds
        # icon area/aspect limits, unpack its inner components so icons inside
        # that container are still inspected!
        if ring is not None and inner and (
            w * h > 0.015 * W * H or max(w / h, h / w) > _MAX_ASPECT
        ):
            reg_med = np.median(a[y0:y1, x0:x1].reshape(-1, 3), axis=0)
            if float(reg_med.max() - reg_med.min()) <= 24.0:
                queue.extend(
                    _merge_vertical_icon_parts(_merge_groups(inner, _MERGE_PAD))
                )
                rejected.append((g["bbox"], "container ring unpacked"))
                continue
        if w * h > 2 * _MAX_AREA_FRAC * W * H:
            rejected.append((g["bbox"], "area>4%"))
            continue
        # Crop to the ring when there is one (a disc's caption sits outside the
        # ring), then tighten against the surrounding frame colour. Tightening
        # comes BEFORE the aspect test: bbox inflation from the tile-median
        # background estimate otherwise pushes a compact logo over the limit.
        base = tuple(ring["bbox"]) if ring is not None else (x0, y0, x1, y1)
        tb = _tighten(a, base)
        tx0, ty0, tx1, ty1 = tb
        tw, th = tx1 - tx0, ty1 - ty0
        if tw < _MIN_SIDE or th < _MIN_SIDE:
            continue
        if tw * th > _MAX_AREA_FRAC * W * H:
            rejected.append((tb, "area>4%"))
            continue
        if max(tw / th, th / tw) > _MAX_ASPECT:
            rejected.append((tb, f"aspect {max(tw/th,th/tw):.1f}"))
            if n_members >= 3:
                textish.append(tb)
            continue
        subobj = obj[ty0:ty1, tx0:tx1]
        subchroma = chroma[ty0:ty1, tx0:tx1]
        ink = int(subobj.sum())
        sat = int(((subchroma > _CHROMA_SAT) & subobj).sum())
        is_mono_graphic = False
        if sat < _MIN_SAT_PX or sat < _MIN_SAT_FRAC * max(ink, 1):
            # Allow large filled monochrome graphic icons (e.g. 48x56px upload
            # arrow+tray inside a dropzone) while rejecting 24x24 hollow radio /
            # checkbox controls and text runs.
            if (
                32 <= tw <= 96
                and 32 <= th <= 96
                and 0.65 <= (tw / th) <= 1.55
                and not _is_text_run(g["members"])
            ):
                fill_frac = ink / max(tw * th, 1)
                cy0_i, cy1_i = ty0 + th // 4, ty1 - th // 4
                cx0_i, cx1_i = tx0 + tw // 4, tx1 - tw // 4
                center_ink = (
                    float(subobj[cy0_i - ty0 : cy1_i - ty0, cx0_i - tx0 : cx1_i - tx0].mean())
                    if cy1_i > cy0_i and cx1_i > cx0_i
                    else 0.0
                )
                if fill_frac >= 0.40 and center_ink >= 0.45:
                    is_mono_graphic = True
            if not is_mono_graphic:
                rejected.append((tb, f"grey ink (sat={sat}/{ink})"))
                if n_members >= 2:
                    textish.append(tb)
                continue
        if ring is None and not is_mono_graphic:
            if _is_text_run(g["members"]):
                rejected.append((tb, "text run"))
                textish.append(tb)
                continue
            if n_members >= 2 and _cjk_like(g["members"]):
                rejected.append((tb, "CJK word"))
                textish.append(tb)
                continue
        elif ring is not None and not is_mono_graphic:
            if _is_text_run(inner) and _cjk_like(inner):
                rejected.append((tb, "button: CJK text on fill"))
                textish.append(tb)
                continue
        if _is_text_on_fill(a, tb):
            rejected.append((tb, "button: glyph run on colour fill"))
            textish.append(tb)
            continue
        accepted.append({"tb": tb, "mono": is_mono_graphic})

    # Second pass: a candidate sitting on the same baseline as known text, at
    # glyph-gap distance and glyph-ish height, is part of that text line
    # (e.g. a CJK fragment inside a longer sentence), not an icon.
    assets = []
    for c in accepted:
        tx0, ty0, tx1, ty1 = c["tb"]
        ch = ty1 - ty0
        cy = (ty0 + ty1) / 2
        is_line_text = False
        for (ux0, uy0, ux1, uy1) in textish:
            uh = uy1 - uy0
            uy = (uy0 + uy1) / 2
            gap = max(ux0 - tx1, tx0 - ux1, 0)
            if abs(cy - uy) <= 0.6 * uh and gap <= 1.2 * uh and ch <= 2.2 * uh:
                is_line_text = True
                break
        if is_line_text:
            rejected.append((c["tb"], "same line as text"))
            continue
        cx0 = max(0, tx0 - _MARGIN)
        cy0 = max(0, ty0 - _MARGIN)
        cx1 = min(W, tx1 + _MARGIN)
        cy1 = min(H, ty1 + _MARGIN)
        is_flow = bool(c.get("mono") and cy0 >= 120 and cy1 <= H - 100)
        assets.append(
            {"bbox_px": (int(cx0), int(cy0), int(cx1), int(cy1)), "flow": is_flow}
        )

    # drop candidates contained in a bigger candidate
    def contains(big, small):
        return (big[0] <= small[0] and big[1] <= small[1] and
                big[2] >= small[2] and big[3] >= small[3])
    keep = []
    for i, ai in enumerate(assets):
        if any(i != j and contains(aj["bbox_px"], ai["bbox_px"])
               for j, aj in enumerate(assets)):
            continue
        keep.append(ai)
    keep.sort(key=lambda d: (d["bbox_px"][1] // 50, d["bbox_px"][0]))
    keep = keep[:_MAX_ASSETS]

    out = []
    for i, d in enumerate(keep):
        cx0, cy0, cx1, cy1 = d["bbox_px"]
        is_flow = bool(d.get("flow"))
        buf = io.BytesIO()
        crop_im = im.crop((cx0, cy0, cx1, cy1))
        if is_flow:
            rgb_arr = np.asarray(crop_im).astype(np.float32)
            ch_h, ch_w = rgb_arr.shape[:2]
            bmask = np.zeros((ch_h, ch_w), dtype=bool)
            bmask[:2, :] = True
            bmask[-2:, :] = True
            bmask[:, :2] = True
            bmask[:, -2:] = True
            frame_rgb = np.median(rgb_arr[bmask], axis=0)
            mdiff = np.abs(rgb_arr - frame_rgb).max(axis=2)
            alpha = np.clip((mdiff - 8.0) / 34.0, 0.0, 1.0) * 255.0
            rgba = np.dstack([rgb_arr.astype(np.uint8), alpha.astype(np.uint8)])
            Image.fromarray(rgba, mode="RGBA").save(buf, "PNG")
        else:
            crop_im.save(buf, "PNG")
        entry = {
            "id": i,
            "uri": "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode(),
            "left_pct": 100 * cx0 / W,
            "top_pct": 100 * cy0 / H,
            "width_pct": 100 * (cx1 - cx0) / W,
            "height_pct": 100 * (cy1 - cy0) / H,
            "bbox_px": (cx0, cy0, cx1, cy1),
        }
        if is_flow:
            entry["flow"] = True
        out.append(entry)

    # Detect non-icon text label (e.g. username / role) sitting on a top bar
    # immediately to the left of a horizontal row of small header icons.
    small_top = [
        d for d in out
        if d["bbox_px"][1] < 120
        and (d["bbox_px"][2] - d["bbox_px"][0]) <= 90
        and (d["bbox_px"][3] - d["bbox_px"][1]) <= 90
    ]
    if small_top:
        first_icon = min(small_top, key=lambda d: d["bbox_px"][0])
        ix0 = first_icon["bbox_px"][0]
        band_y1 = min(H, max(d["bbox_px"][3] for d in small_top) + 32)
        left_bound = max(
            (
                d["bbox_px"][2] + 12
                for d in out
                if d["bbox_px"][1] < band_y1 and d["bbox_px"][2] < ix0
            ),
            default=16,
        )
        right_bound = max(left_bound, ix0 - 8)
        if right_bound - left_bound >= 40 and band_y1 >= 24:
            strip = a[:band_y1, left_bound:right_bound]
            bar_med = np.median(strip.reshape(-1, 3), axis=0)
            ink_mask = np.abs(strip - bar_med).max(axis=2) > 60
            if int(ink_mask.sum()) >= 40:
                ys, xs = np.where(ink_mask)
                lx0 = left_bound + int(xs.min())
                lx1 = left_bound + int(xs.max()) + 1
                ly0, ly1 = int(ys.min()), int(ys.max()) + 1
                if (lx1 - lx0) >= 20 and 8 <= (ly1 - ly0) <= 44:
                    ink_rgb = np.median(strip[ink_mask], axis=0)
                    ink_hex = "#{:02x}{:02x}{:02x}".format(
                        *(max(0, min(255, int(v))) for v in ink_rgb)
                    )
                    first_icon["header_label"] = {
                        "right_px": int(W - lx1),
                        "top_px": max(0, ly0 - 2),
                        "font_px": max(13, min(18, ly1 - ly0 - 2)),
                        "color": "#ffffff" if min(ink_rgb) > 200 else ink_hex,
                    }

    if debug:
        return out, rejected
    return out


# ── regenerate-lane integration ──────────────────────────────────────────────

_PLACEMENT_RULES = """IMAGE ASSET PLACEMENT (mandatory, exact):
The image assets listed above are pixel crops of the ORIGINAL page artwork
(logos and icon art). Do NOT draw, redraw, describe or approximate any logo
or icon artwork yourself - no fake logo text, no drawn circles or symbols
where the icons sit. Any text captions that appear BELOW or BESIDE the icons
in the original are NOT part of the assets: render those captions yourself,
translated - but NEVER inside a pinned box. The pinned images paint OVER
whatever you put underneath them, so any text you place inside those
rectangles is destroyed: keep every glyph you draw fully outside every box
listed above.
Immediately after the opening <body> tag, emit these lines exactly as
written, changing nothing:
{tags}
Directly after them, emit these text/caption slots exactly as written, replacing
only each ellipsis (`...`) with the translated text for that exact header label
or icon caption (never leave a visible header label or icon caption empty):
{slots}
These slots are the ONLY place any header label left of the icons or icon
caption below the icons may appear - do not render them anywhere else, in any
element of your own.
Do not wrap any of the lines above in another element and do not repeat
them elsewhere."""


def placement_rules(assets: list[dict]) -> str:
    """Prompt block telling the model where each flat asset goes, in page px.

    Caption slots ride along for the small square-ish assets (nav icons): the
    model kept placing its own captions at coordinates it guessed, which the
    pinned icons then painted over - fragments peeked out around every icon.
    A slot is an exact absolute-positioned div the model may only fill with
    the translated string, centred under the measured box, layered above the
    pins. Wide assets (a logo) get no slot: they carry no caption.
    Flow assets inside body cards/dropzones are emitted inline inside their
    owning container so they reflow vertically if translated text above wraps.
    """
    lines = []
    slots = []
    flow_lines = []
    for a in assets:
        x0, y0, x1, y1 = a["bbox_px"]
        w, h = x1 - x0, y1 - y0
        if a.get("flow"):
            flow_lines.append(
                f'  <img data-asset="{a["id"]}" style="width:{w}px;height:{h}px;'
                f'display:block;flex:0 0 auto">  '
                f"(source position x={x0}..{x1}px, y={y0}..{y1}px — place INLINE "
                "inside its corresponding card/dropzone box directly above its "
                "caption; NEVER draw a Unicode triangle/arrow or SVG in its place!)"
            )
            continue
        lines.append(
            f'<img data-asset="{a["id"]}" style="position:absolute;'
            f'left:{x0}px;top:{y0}px;width:{w}px;height:{h}px">'
        )
        hl = a.get("header_label")
        if hl:
            slots.append(
                f'<div data-slot="header-label" style="position:absolute;'
                f'right:{hl["right_px"]}px;top:{hl["top_px"]}px;'
                f'text-align:right;color:{hl["color"]};'
                f'font-size:{hl["font_px"]}px;white-space:nowrap;'
                f'z-index:2147483001">...</div>'
            )
        if w <= 90 and h <= 90:
            slots.append(
                f'<div style="position:absolute;left:{x0 - 16}px;'
                f'top:{y1 + 2}px;width:{w + 32}px;text-align:center;'
                f'color:#ffffff;font-size:12px;'
                f'z-index:2147483001">...</div>'
            )
    out = _PLACEMENT_RULES.format(
        tags="\n".join(lines) if lines else "(none - flow assets only)",
        slots="\n".join(slots) if slots else "(none - no captioned assets)",
    )
    if flow_lines:
        out += (
            "\n\nFLOW ICON ASSETS (mandatory inline placement inside flowing "
            "cards/panels — do NOT place these at top-level <body> and do NOT "
            "substitute drawn arrows/triangles/SVGs):\n" + "\n".join(flow_lines)
        )
    return out


def pin_flat_assets(page_html: str, assets: list[dict]) -> str:
    """Deterministically pin fixed-chrome flat assets at measured px positions.

    Fixed-chrome assets (logos, header-bar nav icons) are re-emitted as direct
    children of <body> with absolute px coordinates and a top z-index.
    Flow assets (`flow=True`, e.g. an upload icon inside a card dropzone) stay
    inline inside their flow container so vertical text expansion shifts them
    together with their owning box, while enforcing their exact source pixel
    width/height.
    """
    import re  # noqa: PLC0415

    for a in assets:
        if "bbox_px" not in a:
            continue  # a PDF-embedded asset; composite_assets handled it
        x0, y0, x1, y1 = a["bbox_px"]
        w, h = x1 - x0, y1 - y0
        aid = int(a["id"])
        pat = re.compile(
            rf"""<img\b[^>]*?(?<![-\w:])data-asset\s*=\s*(?:"{aid}"|'{aid}'|{aid}\b)[^>]*>""",
            re.I,
        )
        if a.get("flow"):
            # If composite_assets had to fall back to position:absolute % on body
            # because the model omitted the tag, keep it; otherwise enforce exact
            # source width/height inline inside the flow container!
            def _norm_flow_img(m: re.Match) -> str:
                raw_tag = m.group(0)
                if "position:absolute" in raw_tag.replace(" ", "").lower():
                    return (
                        f'<img src="{a["uri"]}" data-asset="{aid}" '
                        f'style="position:absolute;left:{x0}px;top:{y0}px;'
                        f'width:{w}px;height:{h}px;z-index:2147483000">'
                    )
                return (
                    f'<img src="{a["uri"]}" data-asset="{aid}" '
                    f'style="width:{w}px;height:{h}px;display:block;flex:0 0 auto">'
                )

            page_html = pat.sub(_norm_flow_img, page_html)
            continue
        page_html = pat.sub("", page_html)
        tag = (
            f'<img src="{a["uri"]}" data-asset="{aid}" '
            f'style="position:absolute;left:{x0}px;top:{y0}px;'
            f'width:{w}px;height:{h}px;z-index:2147483000">'
        )
        m_body = re.search(r"</body\s*>", page_html, re.I)
        if m_body:
            page_html = (
                page_html[: m_body.start()] + tag + page_html[m_body.start() :]
            )
        else:
            m_html = re.search(r"</html\s*>", page_html, re.I)
            if m_html:
                page_html = (
                    page_html[: m_html.start()] + tag + page_html[m_html.start() :]
                )
            else:
                page_html = page_html + tag
    return page_html
