"""Shared test fixtures and conftest for the entire test suite.

Provides:
- Pre-import mocking of surrealdb to allow tests without the DB running
- Shared auth fixtures (tokens, users)
- Mock database fixtures
"""

import sys
from unittest.mock import MagicMock, AsyncMock

# ── Pre-import mock: prevent surrealdb ImportError ──
# This MUST happen before any app module is imported
_mock_surreal = MagicMock()
_mock_surreal_instance = MagicMock()
_mock_surreal_instance.connect = AsyncMock()
_mock_surreal_instance.signin = AsyncMock()
_mock_surreal_instance.use = AsyncMock()
_mock_surreal_instance.close = AsyncMock()
_mock_surreal_instance.create = AsyncMock(return_value=[{}])
_mock_surreal_instance.select = AsyncMock(return_value=None)
_mock_surreal_instance.merge = AsyncMock()
_mock_surreal_instance.query = AsyncMock(return_value=[])
_mock_surreal.Surreal = MagicMock(return_value=_mock_surreal_instance)
sys.modules.setdefault("surrealdb", _mock_surreal)

import pytest  # noqa: E402
from datetime import timedelta  # noqa: E402

from app.auth import create_access_token  # noqa: E402


# ── Test Users ──

TEST_USER_A = {
    "id": "user:userA_001",
    "username": "alice",
    "wallet_address": "ALicE111111111111111111111111111111111111111",
    "role": "user",
    "is_active": True,
}

TEST_USER_B = {
    "id": "user:userB_002",
    "username": "bob",
    "wallet_address": "B0Bxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
    "role": "user",
    "is_active": True,
}


@pytest.fixture
def user_a():
    return TEST_USER_A.copy()


@pytest.fixture
def user_b():
    return TEST_USER_B.copy()


@pytest.fixture
def token_a():
    """Valid JWT token for user A."""
    return create_access_token(data={"sub": "alice"}, expires_delta=timedelta(hours=1))


@pytest.fixture
def token_b():
    """Valid JWT token for user B."""
    return create_access_token(data={"sub": "bob"}, expires_delta=timedelta(hours=1))


@pytest.fixture
def expired_token():
    """Expired JWT token."""
    return create_access_token(
        data={"sub": "alice"}, expires_delta=timedelta(seconds=-10)
    )


@pytest.fixture
def auth_headers_a(token_a):
    """HTTP headers with auth for user A."""
    return {"Authorization": f"Bearer {token_a}"}


@pytest.fixture
def auth_headers_b(token_b):
    """HTTP headers with auth for user B."""
    return {"Authorization": f"Bearer {token_b}"}


@pytest.fixture
def tmp_dirs(tmp_path):
    """Create temp directory and patch settings."""
    temp = tmp_path / "temp"
    temp.mkdir()

    from app.config import settings

    orig_temp = settings.TEMP_DIR

    settings.TEMP_DIR = str(temp)

    yield {"temp": str(temp)}

    settings.TEMP_DIR = orig_temp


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
