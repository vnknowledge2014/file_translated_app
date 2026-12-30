"""Regression test for the render scale path.

Pages taller than _MAX_LAYOUT are laid out at a reduced size and blown back up
with a device scale factor. Before the zoom compensation, every CSS length was
magnified by the scale and the bottom (1 - 1/scale) of the design was silently
cut off - on a 1440x2755 page the footer bar vanished from every single run,
and no prompt change could bring it back because the model's HTML was correct.
"""

import shutil

import pytest

pytest.importorskip("PIL", reason="render check reads pixels")
np = pytest.importorskip("numpy", reason="render check compares pixels")

from infitrans.engine import regenerate  # noqa: E402

_has_browser = any(
    shutil.which(c) for c in ("chromium", "chromium-browser", "google-chrome")
) or bool(regenerate.__dict__.get("_BROWSER_CANDIDATES"))

try:
    regenerate.resolve_browser()
    _has_browser = True
except Exception:
    _has_browser = False


@pytest.mark.skipif(not _has_browser, reason="no headless Chromium on this host")
def test_tall_page_keeps_absolute_footer(tmp_path):
    """A design for the full quoted pixel size must render unmagnified."""
    from PIL import Image

    html = (
        "<html><head><meta charset='utf-8'><style>"
        "*{margin:0;box-sizing:border-box}"
        "body{width:1440px;height:2755px;position:relative;background:#f4fafb}"
        ".h{position:absolute;top:0;left:0;width:100%;height:100px;background:#007f99}"
        ".f{position:absolute;bottom:0;left:0;width:100%;height:64px;background:#007f99}"
        "</style></head><body><div class=h></div><div class=f></div></body></html>"
    )
    out = str(tmp_path / "page.png")
    regenerate.render(html, out, 1440, 2755, as_pdf=False)

    a = np.asarray(Image.open(out).convert("RGB")).astype(int)
    assert a.shape[:2] == (2755, 1440)

    def teal(y0, y1):
        return float((np.abs(a[y0:y1] - [0, 127, 153]).max(axis=2) <= 12).mean())

    assert teal(0, 100) > 0.99, "header band must fill exactly y=0..100"
    assert teal(105, 145) < 0.01, "a magnified header would still be teal here"
    assert teal(2691, 2755) > 0.99, "the footer bar must survive at the bottom"
