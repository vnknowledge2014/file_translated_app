"""Model-free layout metric: how much of the source's visual structure survived.

Replaces the 8x12 mean-colour grid, which was measured blind: across six
successive fixes to the regenerate lane it read 0.725 before the visible
defects were fixed and 0.718 after, wandering with run-to-run text reflow
instead of tracking quality. This composite ranks the same nine outputs the
way the eye does (old grid inverted the two starred pairs):

    reference render        0.873   best
    current pipeline        0.518 * (missing footer bar - flagged by name)
    clipped right edge      0.439 *
    erased-header wreck     0.243   worst real output
    untranslated copy       0.987   high BY DESIGN - layout survival only;
                                    the divergence check owns that failure

Four sub-signals, weighted: full-width colour-band recovery (0.30, each miss
reported in `missing_bands` with exact position and colour), horizontal-extent
percentiles (0.25, reflow moves nothing here but clipping does), column ink
profile with shift search (0.30), and deficit-only saturated-hue mass (0.15).
Signals tried and dropped during calibration: DTW row profiles (tracked reflow
variance, ranked the wreck above real fixes) and edge-ink counting (zero
separation on the actual clipped output).

Calibrated on one document family (a 1440x2755 UI screenshot, nine outputs);
weights are honest for ranking, absolute values are their own scale.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
from PIL import Image

# ---------------------------------------------------------------- constants

WEIGHTS = {"bands": 0.30, "xext": 0.25, "cols": 0.30, "hue": 0.15}

INK_DIST = 45.0          # colour distance from row-mode colour that counts as ink
BAND_COVERAGE = 0.85     # fraction of row that must share the mode colour
BAND_MIN_H = 8           # minimum band height, px
BAND_GAP_TOL = 2         # rows of interruption tolerated inside a band
BAND_COLOUR_TOL = 60.0   # euclidean RGB tolerance when growing / matching bands
BAND_SHIFT_TOL = 0.20    # max vertical centre shift for a band match, x page height
BG_MAX_MIN = 235         # mode colours brighter than this ...
BG_MAX_SAT = 25          # ... and less saturated than this are page background
HUE_BINS = 18
HUE_SAT_THR = 40         # (max-min) channel spread that makes a pixel "saturated"
XEXT_FIRST_PCTS = (3.0, 10.0, 25.0)
XEXT_LAST_PCTS = (75.0, 90.0, 97.0)
XEXT_GAIN = 1.5          # penalty gain on mean |percentile shift| / width
COL_SHIFT = 16           # max horizontal shift searched, px
COL_SHIFT_STEP = 4

# ---------------------------------------------------------------- data types


@dataclass(frozen=True)
class Band:
    """A full-width colour band (e.g. a header or footer bar)."""

    y0: int
    y1: int  # exclusive
    colour: tuple[float, float, float]

    @property
    def height(self) -> int:
        return self.y1 - self.y0

    def __str__(self) -> str:
        r, g, b = (round(c) for c in self.colour)
        return f"band y{self.y0}..{self.y1} (h={self.height}, rgb=({r},{g},{b}))"


@dataclass(frozen=True)
class BandMatch:
    src: Band
    out: Band | None      # None = missing from output
    quality: float        # 0..1 (0 when missing)


@dataclass
class PageAnalysis:
    """Everything the metric needs to know about one page image."""

    img: np.ndarray            # HxWx3 float32
    ink: np.ndarray            # HxW bool, pixel far from its row's mode colour
    bands: list[Band]
    band_mask: np.ndarray      # H bool, rows belonging to a band
    hue_mass: np.ndarray       # HUE_BINS, saturated-colour mass per page area
    col_ink: np.ndarray        # W, per-column ink fraction (band rows excluded)
    col_colour: np.ndarray     # Wx3, per-column mean ink colour (255 where none)
    first_pcts: np.ndarray | None  # percentiles of first-ink column, None if no ink
    last_pcts: np.ndarray | None


@dataclass
class LayoutReport:
    score: float
    bands_score: float
    xext_score: float
    cols_score: float
    hue_score: float
    matches: list[BandMatch] = field(default_factory=list)
    extra_bands: list[Band] = field(default_factory=list)

    @property
    def missing_bands(self) -> list[Band]:
        return [m.src for m in self.matches if m.out is None]

    def summary(self) -> str:
        lines = [
            f"layout score : {self.score:.3f}",
            f"  bands      : {self.bands_score:.3f} (w={WEIGHTS['bands']})",
            f"  xext       : {self.xext_score:.3f} (w={WEIGHTS['xext']})",
            f"  cols       : {self.cols_score:.3f} (w={WEIGHTS['cols']})",
            f"  hue        : {self.hue_score:.3f} (w={WEIGHTS['hue']})",
        ]
        for b in self.missing_bands:
            lines.append(f"  MISSING    : source {b} has no match in output")
        for b in self.extra_bands:
            lines.append(f"  extra      : output {b} not present in source")
        return "\n".join(lines)


# ---------------------------------------------------------------- loading


def load_image(path: str, size: tuple[int, int] | None = None) -> np.ndarray:
    """Load as float32 RGB, alpha composited over white, optionally resized."""
    with Image.open(path) as raw_im:
        if raw_im.mode == "RGBA":
            bg = Image.new("RGB", raw_im.size, (255, 255, 255))
            bg.paste(raw_im, mask=raw_im.split()[3])
            im = bg
        else:
            im = raw_im.convert("RGB")
        if size is not None and im.size != size:
            im = im.resize(size, Image.LANCZOS)
        return np.asarray(im, dtype=np.float32)


# ---------------------------------------------------------------- analysis


def _row_mode_stats(img: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Per-row dominant colour (16-level quantised mode) and its coverage."""
    h, w, _ = img.shape
    q = img.astype(np.uint16) // 16
    codes = q[:, :, 0] * 256 + q[:, :, 1] * 16 + q[:, :, 2]
    mode_colour = np.zeros((h, 3), np.float32)
    coverage = np.zeros(h, np.float32)
    for y in range(h):
        counts = np.bincount(codes[y], minlength=4096)
        mode = counts.argmax()
        sel = codes[y] == mode
        coverage[y] = sel.mean()
        mode_colour[y] = img[y][sel].mean(axis=0)
    return mode_colour, coverage


def _is_background_like(colour: np.ndarray) -> np.ndarray:
    mx = colour.max(axis=-1)
    sat = mx - colour.min(axis=-1)
    return (mx > BG_MAX_MIN) & (sat < BG_MAX_SAT)


def _detect_bands(mode_colour: np.ndarray, coverage: np.ndarray) -> list[Band]:
    h = len(coverage)
    band_row = (coverage >= BAND_COVERAGE) & ~_is_background_like(mode_colour)
    bands: list[Band] = []
    y = 0
    while y < h:
        if not band_row[y]:
            y += 1
            continue
        y0 = y
        csum = mode_colour[y].copy()
        n = 1
        end = y
        gap = 0
        y += 1
        while y < h:
            same = band_row[y] and float(
                np.sqrt(((mode_colour[y] - csum / n) ** 2).sum())
            ) < BAND_COLOUR_TOL
            if same:
                csum += mode_colour[y]
                n += 1
                end = y
                gap = 0
                y += 1
            elif gap < BAND_GAP_TOL:
                gap += 1
                y += 1
            else:
                break
        if end - y0 + 1 >= BAND_MIN_H:
            bands.append(Band(y0, end + 1, tuple((csum / n).tolist())))
        y = end + 1
    return bands


def _hue_mass(img: np.ndarray, band_mask: np.ndarray) -> np.ndarray:
    """Soft-binned hue histogram of saturated pixels, band rows excluded.

    Mass is measured relative to the number of non-band pixels, so a page that
    simply lacks a coloured element shows a deficit in the matching bins.
    """
    keep = img[~band_mask].reshape(-1, 3)
    total = max(len(keep), 1)
    mx = keep.max(axis=1)
    mn = keep.min(axis=1)
    sel = (mx - mn) > HUE_SAT_THR
    hist = np.zeros(HUE_BINS, np.float64)
    if not sel.any():
        return hist
    px = keep[sel]
    mxs, mns = mx[sel], mn[sel]
    d = np.maximum(mxs - mns, 1e-6)
    r, g, b = px[:, 0], px[:, 1], px[:, 2]
    hue = np.zeros(len(px), np.float32)
    m = mxs == r
    hue[m] = ((g - b)[m] / d[m]) % 6
    m = (mxs == g) & (mxs != r)
    hue[m] = (b - r)[m] / d[m] + 2
    m = (mxs == b) & (mxs != r) & (mxs != g)
    hue[m] = (r - g)[m] / d[m] + 4
    hue = (hue * 60.0) % 360.0
    # soft binning: split each pixel between the two nearest bin centres
    pos = hue / 360.0 * HUE_BINS - 0.5
    i0 = np.floor(pos).astype(int) % HUE_BINS
    frac = (pos - np.floor(pos)).astype(np.float64)
    np.add.at(hist, i0, 1.0 - frac)
    np.add.at(hist, (i0 + 1) % HUE_BINS, frac)
    return hist / total


def _column_profile(
    img: np.ndarray, ink: np.ndarray, band_mask: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    keep = ~band_mask
    ink_k = ink[keep]
    img_k = img[keep]
    frac = ink_k.mean(axis=0) if len(ink_k) else np.zeros(img.shape[1])
    counts = ink_k.sum(axis=0)
    colour = np.full((img.shape[1], 3), 255.0, np.float32)
    nz = counts > 0
    for c in range(3):
        s = (img_k[:, :, c] * ink_k).sum(axis=0)
        colour[nz, c] = s[nz] / counts[nz]
    return frac.astype(np.float64), colour


def _extent_percentiles(
    ink: np.ndarray, band_mask: np.ndarray
) -> tuple[np.ndarray | None, np.ndarray | None]:
    rows = ink[~band_mask]
    rows = rows[rows.any(axis=1)]
    if len(rows) == 0:
        return None, None
    w = rows.shape[1]
    idx = np.arange(w)
    big = np.where(rows, idx, w)
    first = big.min(axis=1)
    small = np.where(rows, idx, -1)
    last = small.max(axis=1)
    return (
        np.percentile(first, XEXT_FIRST_PCTS),
        np.percentile(last, XEXT_LAST_PCTS),
    )


def analyze_page(img: np.ndarray) -> PageAnalysis:
    mode_colour, coverage = _row_mode_stats(img)
    dist = np.sqrt(((img - mode_colour[:, None, :]) ** 2).sum(axis=2))
    ink = dist > INK_DIST
    bands = _detect_bands(mode_colour, coverage)
    band_mask = np.zeros(img.shape[0], bool)
    for b in bands:
        band_mask[b.y0 : b.y1] = True
    col_ink, col_colour = _column_profile(img, ink, band_mask)
    first_pcts, last_pcts = _extent_percentiles(ink, band_mask)
    return PageAnalysis(
        img=img,
        ink=ink,
        bands=bands,
        band_mask=band_mask,
        hue_mass=_hue_mass(img, band_mask),
        col_ink=col_ink,
        col_colour=col_colour,
        first_pcts=first_pcts,
        last_pcts=last_pcts,
    )


# ---------------------------------------------------------------- sub-scores


def _score_bands(src: PageAnalysis, out: PageAnalysis) -> tuple[float, list[BandMatch], list[Band]]:
    h = src.img.shape[0]
    matches: list[BandMatch] = []
    used: set[int] = set()
    for sb in src.bands:
        sc = np.asarray(sb.colour)
        best: tuple[float, int] | None = None
        for i, ob in enumerate(out.bands):
            cd = float(np.sqrt(((sc - np.asarray(ob.colour)) ** 2).sum()))
            shift = abs((sb.y0 + sb.y1) - (ob.y0 + ob.y1)) / 2.0 / h
            if cd >= BAND_COLOUR_TOL or shift >= BAND_SHIFT_TOL:
                continue
            q = (1.0 - cd / BAND_COLOUR_TOL) ** 0.3 * min(1.0, ob.height / sb.height)
            if best is None or q > best[0]:
                best = (q, i)
        if best is None:
            matches.append(BandMatch(sb, None, 0.0))
        else:
            matches.append(BandMatch(sb, out.bands[best[1]], best[0]))
            used.add(best[1])
    total = sum(m.src.height for m in matches)
    if total == 0:
        return 1.0, matches, list(out.bands)
    got = sum(m.quality * m.src.height for m in matches)
    extra = [b for i, b in enumerate(out.bands) if i not in used]
    return got / total, matches, extra


def _score_xext(src: PageAnalysis, out: PageAnalysis) -> float:
    if src.first_pcts is None and out.first_pcts is None:
        return 1.0
    if src.first_pcts is None or out.first_pcts is None:
        return 0.0
    w = src.img.shape[1]
    d_first = np.abs(out.first_pcts - src.first_pcts).mean() / w
    d_last = np.abs(out.last_pcts - src.last_pcts).mean() / w
    return max(0.0, 1.0 - min(1.0, XEXT_GAIN * (d_first + d_last)))


def _score_cols(src: PageAnalysis, out: PageAnalysis) -> float:
    fa, ca = src.col_ink, src.col_colour
    fb, cb = out.col_ink, out.col_colour
    best = 0.0
    for s in range(-COL_SHIFT, COL_SHIFT + 1, COL_SHIFT_STEP):
        if s >= 0:
            af, bf = fa[s:], fb[: len(fb) - s] if s else fb
            ac, bc = ca[s:], cb[: len(cb) - s] if s else cb
        else:
            af, bf = fa[:s], fb[-s:]
            ac, bc = ca[:s], cb[-s:]
        denom = fa.mean() + fb.mean() + 1e-6
        l1 = np.abs(af - bf).mean() / denom
        inked = (af + bf) > 0.01
        cd = (np.abs(ac - bc).mean() / 255.0) * inked.mean()
        sim = 1.0 - min(1.0, 0.5 * l1 + 2.0 * cd)
        best = max(best, sim)
    return best


def _score_hue(src: PageAnalysis, out: PageAnalysis) -> float:
    s_total = src.hue_mass.sum()
    if s_total <= 0:
        return 1.0
    return float(np.minimum(src.hue_mass, out.hue_mass).sum() / s_total)


# ---------------------------------------------------------------- public API


def compare(src: PageAnalysis, out: PageAnalysis) -> LayoutReport:
    bands_score, matches, extra = _score_bands(src, out)
    xext_score = _score_xext(src, out)
    cols_score = _score_cols(src, out)
    hue_score = _score_hue(src, out)
    score = (
        WEIGHTS["bands"] * bands_score
        + WEIGHTS["xext"] * xext_score
        + WEIGHTS["cols"] * cols_score
        + WEIGHTS["hue"] * hue_score
    )
    return LayoutReport(
        score=float(score),
        bands_score=float(bands_score),
        xext_score=float(xext_score),
        cols_score=float(cols_score),
        hue_score=float(hue_score),
        matches=matches,
        extra_bands=extra,
    )


def layout_score(src_path: str, out_path: str) -> LayoutReport:
    """Score how well `out_path` preserves the layout of `src_path`.

    The output is resized to the source's pixel size first (the pipeline
    renders at the exact source size; a few pixels of drift are harmless).
    """
    src_img = load_image(src_path)
    h, w, _ = src_img.shape
    out_img = load_image(out_path, size=(w, h))
    return compare(analyze_page(src_img), analyze_page(out_img))


def page_layout_similarity(src_path: str, out_path: str) -> float:
    """Return scalar [0.0, 1.0] layout similarity between `src_path` and `out_path`."""
    return float(layout_score(src_path, out_path).score)


def compare_pils(src_im, out_im) -> LayoutReport:
    """Compare two PIL images (the verifier's per-page loop hands us these).

    The output is resized to the source size first: the pipeline's contract is
    exact-size output, and a resampled few pixels of drift are harmless.
    """
    import numpy as np  # noqa: PLC0415

    src = np.asarray(src_im.convert("RGB"), dtype=np.float32)
    if out_im.size != src_im.size:
        out_im = out_im.resize(src_im.size)
    out = np.asarray(out_im.convert("RGB"), dtype=np.float32)
    return compare(analyze_page(src), analyze_page(out))
