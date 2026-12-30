"""Shared test fixtures for the infitrans translation tool."""

import pytest
from unittest.mock import MagicMock, AsyncMock


@pytest.fixture
def sample_jp_text():
    """Sample Japanese text for testing."""
    return "これはテスト文です。翻訳されるべきテキストです。"


@pytest.fixture
def sample_vi_text():
    """Sample Vietnamese text for testing."""
    return "Xin chào thế giới. Đây là văn bản thử nghiệm."


@pytest.fixture
def sample_mixed_text():
    """Sample mixed JP/EN text."""
    return "Hello こんにちは World 世界"


@pytest.fixture
def tmp_dirs(tmp_path):
    """Create temp directory and patch settings."""
    temp = tmp_path / "temp"
    temp.mkdir()

    from infitrans.config import settings

    orig_temp = settings.TEMP_DIR

    settings.TEMP_DIR = str(temp)

    yield {"temp": str(temp)}

    settings.TEMP_DIR = orig_temp


@pytest.fixture
def mock_client():
    """Mock LLM client for unit tests."""
    client = MagicMock()
    client.generate = AsyncMock(return_value="translated text")
    client.list_models = AsyncMock(return_value=[])
    client.pull_model = AsyncMock()
    return client


_SHARED_STRINGS = [
    "作成者", "項目名", "説明",
    "山田太郎", "ログイン画面", "利用者が認証を行う画面",
    "鈴木花子", "検索画面", "条件を指定してデータを検索する",
    "備考", "本機能は認証基盤と連携します。",
]


def _build_sample_xlsx(path):
    """Build a minimal .xlsx that stores its text in xl/sharedStrings.xml.

    Hand-assembled rather than produced with openpyxl, which writes
    ``t="inlineStr"`` and emits no sharedStrings part at all — the very thing
    the extractor and these tests exercise. The sample workbook that used to
    back them lives in the InfiTransCLI checkout, so they skipped everywhere
    else: permanently green by absence, which is the same as no coverage.
    """
    import zipfile

    def si(text):
        return f"<si><t>{text}</t></si>"

    shared = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        f'count="{len(_SHARED_STRINGS)}" uniqueCount="{len(_SHARED_STRINGS)}">'
        + "".join(si(t) for t in _SHARED_STRINGS)
        + "</sst>"
    )

    # Three rows referencing shared-string indices via t="s".
    rows = []
    for r, idx in enumerate([(0, 1, 2), (3, 4, 5), (6, 7, 8)], start=1):
        cells = "".join(
            f'<c r="{chr(65 + c)}{r}" t="s"><v>{i}</v></c>' for c, i in enumerate(idx)
        )
        rows.append(f'<row r="{r}">{cells}</row>')
    sheet = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheetData>" + "".join(rows) + "</sheetData></worksheet>"
    )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="設計書" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    wb_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/'
        '2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/'
        '2006/relationships/sharedStrings" Target="sharedStrings.xml"/></Relationships>'
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/'
        '2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>'
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.'
        'relationships+xml"/><Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-'
        'officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.'
        'openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.'
        'openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/></Types>'
    )

    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", content_types)
        z.writestr("_rels/.rels", root_rels)
        z.writestr("xl/workbook.xml", workbook)
        z.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        z.writestr("xl/worksheets/sheet1.xml", sheet)
        z.writestr("xl/sharedStrings.xml", shared)
        # A drawing part with its own text. The clone test exists because
        # openpyxl silently drops drawings on round-trip, shrinking the file by
        # 20-40%; without one here that regression could not be detected.
        z.writestr(
            "xl/drawings/drawing1.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/'
            '2006/spreadsheetDrawing" xmlns:a="http://schemas.openxmlformats.org/'
            'drawingml/2006/main"><xdr:twoCellAnchor><xdr:sp><xdr:txBody>'
            "<a:p><a:r><a:t>構成図</a:t></a:r></a:p>"
            "</xdr:txBody></xdr:sp></xdr:twoCellAnchor></xdr:wsDr>",
        )
        # Padding so the "clone must not shrink" assertion has a real baseline.
        z.writestr("xl/theme/theme1.xml", "<theme>" + "x" * 4096 + "</theme>")
    return path


@pytest.fixture(scope="session")
def sample_xlsx(tmp_path_factory):
    """A Japanese .xlsx fixture using shared strings, generated not committed."""
    return str(_build_sample_xlsx(tmp_path_factory.mktemp("xlsx") / "sample.xlsx"))
