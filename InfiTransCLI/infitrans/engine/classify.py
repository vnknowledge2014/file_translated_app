"""Choose which vision lane a document should take.

The two lanes fail in opposite directions, and neither dominates - measured on
real runs, not assumed:

    UI screenshot   regenerate wins on coherence: the model reads the page as
                    a layout, so a bar stays a bar and labels reflow when the
                    Vietnamese runs longer. (The measure lane's region
                    classifier now also passes here with higher pixel fidelity
                    - 0.989 vs 0.932 on one sample - but its unit-by-unit
                    typesetting can overlap long labels and mistranslate
                    context-free button text; the image routing is worth
                    revisiting once more raster pages are measured.)
    vector diagram  regenerate 0.928 (labels collide, content spills the page)
                    measure 0.956 wins: only the glyphs are replaced, the
                    original artwork survives byte-for-byte

Both signals that decide it are free from the document before any token is
spent: whether pages carry a real text layer, and how much of each page is one
full-bleed raster. An image input, and a scanned PDF (which is the same thing
wrapped in PDF syntax), have no separable artwork to preserve - regenerate. A
born-digital PDF has exact geometry worth keeping - measure.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

IMAGE_TYPES = {"png", "jpg", "jpeg", "webp", "tiff"}

# A raster covering nearly the whole page IS the page. Same threshold the
# regenerate lane uses to refuse to harvest it as an "asset".
_FULL_BLEED = 0.90


def _page_is_scan(page) -> bool:
    """A page with no real text layer, dominated by one page-sized raster."""
    from infitrans.engine.vision import has_text_layer  # noqa: PLC0415

    if has_text_layer(page):
        return False
    area = abs(page.rect)
    if not area:
        return True
    covered = 0.0
    for info in page.get_images(full=True):
        for r in page.get_image_rects(info[0]):
            covered += abs(r)
    return covered / area >= _FULL_BLEED


def _count_contiguous_line_runs(fg, min_len: int, axis: int) -> int:
    """Count rows (axis=1) or columns (axis=0) containing a contiguous True run >= min_len."""
    import numpy as np  # noqa: PLC0415

    mat = fg if axis == 1 else fg.T
    cand = np.flatnonzero(mat.sum(axis=1) >= min_len)
    if cand.size == 0:
        return 0
    hits = 0
    pad = np.empty(mat.shape[1] + 2, dtype=np.bool_)
    pad[0] = False
    pad[-1] = False
    for idx in cand:
        pad[1:-1] = mat[idx]
        edges = np.flatnonzero(pad[1:] != pad[:-1])
        if edges.size >= 2 and int((edges[1::2] - edges[0::2]).max()) >= min_len:
            hits += 1
    return hits


def _has_structured_ui_or_diagram(arr) -> bool:
    """Detect structured UI cards, buttons, colour bands, or rectilinear diagram boxes."""
    import numpy as np  # noqa: PLC0415
    from infitrans.engine import facts  # noqa: PLC0415

    if arr is None or arr.ndim != 3 or arr.shape[2] < 3:
        return False
    rgb = arr[:, :, :3]
    h, w = rgb.shape[:2]
    if h < 80 or w < 80:
        return False
    gray = rgb.mean(axis=2)
    if float(gray.std()) < 4.0:
        return False

    h_grad = np.abs(np.diff(rgb.astype(np.int16), axis=1)).max(axis=2)
    digital_flat_frac = float((h_grad <= 2).mean())

    bg = facts.page_background(rgb)
    bands = facts.colour_bands(rgb, bg)
    cards = facts.white_cards(rgb, bg, bands)
    buttons = facts.solid_buttons(rgb, bg, bands)
    if (cards or buttons) and digital_flat_frac >= 0.55:
        return True
    if bands and h >= 200 and w >= 200 and digital_flat_frac >= 0.65:
        band_cov = sum(int(b["y1"] - b["y0"]) for b in bands)
        if band_cov <= int(0.45 * h):
            return True

    # Rectilinear technical diagram / boxed form on a clean flat background
    if h >= 180 and w >= 180 and digital_flat_frac >= 0.65 and float(np.percentile(h_grad, 75)) <= 2.0:
        fg = np.abs(rgb.astype(np.int16) - bg.astype(np.int16)).max(axis=2) > 28
        min_hlen = max(60, w // 10)
        min_vlen = max(40, h // 14)
        h_runs = _count_contiguous_line_runs(fg, min_hlen, axis=1)
        v_runs = _count_contiguous_line_runs(fg, min_vlen, axis=0)
        if h_runs >= 4 and v_runs >= 4:
            return True
    return False


def choose_lane(
    src_path: str,
    file_type: str,
    *,
    vision_lane: str | None = None,
) -> tuple[str, str]:
    """Return ``(lane, reason)``.

    Defaults to Universal Pixel-Preserving Measure/DTP (``"measure"``) for all
    raster images and scanned PDFs so original artwork, gradients, dark/light
    UI chrome, and paper textures survive untouched outside text masks.
    ``"regenerate"`` is selected only when explicitly requested via
    ``vision_lane="regenerate"`` (or when a PDF cannot be parsed for geometry).
    """
    explicit = (vision_lane or "").strip().lower()
    if explicit in ("regenerate", "measure"):
        return (
            explicit,
            f"explicit vision_lane={explicit!r} requested",
        )

    if file_type in IMAGE_TYPES:
        import os  # noqa: PLC0415

        if os.path.isfile(src_path):
            try:
                import numpy as np  # noqa: PLC0415
                from PIL import Image  # noqa: PLC0415

                with Image.open(src_path) as pil_im:
                    arr = np.asarray(pil_im.convert("RGB"), dtype=np.uint8)
                if _has_structured_ui_or_diagram(arr):
                    return (
                        "measure",
                        "structured UI/diagram image: universal pixel-preserving measure/DTP",
                    )
            except Exception as exc:
                logger.debug(f"Image structure check skipped for {src_path}: {exc}")
        return (
            "measure",
            "raster image: universal pixel-preserving measure/DTP",
        )

    try:
        import numpy as np  # noqa: PLC0415
        import pymupdf  # noqa: PLC0415

        with pymupdf.open(src_path) as doc:
            pages = len(doc)
            scans = 0
            structured_scans = 0
            for p in doc:
                if _page_is_scan(p):
                    scans += 1
                    try:
                        pix = p.get_pixmap(dpi=96, alpha=False)
                        arr_p = np.frombuffer(pix.samples, dtype=np.uint8).reshape(
                            pix.height, pix.width, 3
                        )
                        if _has_structured_ui_or_diagram(arr_p):
                            structured_scans += 1
                    except Exception:
                        pass
    except Exception as exc:
        logger.warning(f"Lane classification could not read {src_path}: {exc}")
        return "regenerate", f"unreadable as PDF ({exc}); measure needs geometry"

    if pages and scans == pages:
        if structured_scans > 0:
            return (
                "measure",
                f"{structured_scans}/{pages} scanned page(s) have structured UI/diagram geometry: universal pixel-preserving measure/DTP",
            )
        return (
            "measure",
            f"all {pages} page(s) are scans: universal pixel-preserving measure/DTP",
        )
    return (
        "measure",
        f"{pages - scans}/{pages} page(s) born-digital: preserve exact geometry",
    )
