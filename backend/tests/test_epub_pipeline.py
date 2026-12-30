"""Comprehensive unit & API route tests for the deterministic EPUB pipeline (Backend)."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import io
import os
from unittest.mock import AsyncMock, MagicMock, patch
import xml.etree.ElementTree as ET
import zipfile

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.agent.extractor import extract_document, extract_epub
from app.agent.prompt_router import PromptRouter
from app.agent.reconstructor import reconstruct_document, reconstruct_epub
from app.agent.reconstructor.epub import (
    EPUB_MIMETYPE_BYTES,
    parse_epub_xml,
    prepare_epub_xml_bytes,
)
from app.agent.verify import verify_epub
from app.agent.xliff import (
    export_xliff,
    import_xliff,
    merge_xliff_into_segments,
)
from app.models import Job, SegmentReview
from app.utils.file_detect import (
    VISION_TYPES,
    detect_file_type,
    get_supported_types,
    verify_file_signature,
)
from app.utils.safe_xml import UnsafeXMLError, safe_fromstring

FAKE_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82"
)
FAKE_WOFF2_BYTES = b"wOF2\x00\x01\x00\x00" + os.urandom(64)


def _write_ocf_zip(path: str, members: list[tuple[str, bytes | str]]) -> str:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        mi = zipfile.ZipInfo("mimetype")
        mi.compress_type = zipfile.ZIP_STORED
        mi.extra = b""
        zf.writestr(mi, EPUB_MIMETYPE_BYTES)
        for name, data in members:
            raw = data.encode("utf-8") if isinstance(data, str) else data
            zf.writestr(name, raw, compress_type=zipfile.ZIP_DEFLATED)
    return path


def _build_epub2_sample(path: str) -> str:
    container = """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>"""
    opf = """<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" xmlns:dc="http://purl.org/dc/elements/1.1/"
         xmlns:opf="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="BookId">
  <metadata>
    <dc:title>銀河鉄道の旅</dc:title>
    <dc:creator opf:role="aut">宮沢賢治</dc:creator>
    <dc:subject>幻想文学</dc:subject>
    <dc:description>星空を巡る少年の物語。</dc:description>
    <dc:language>ja</dc:language>
    <dc:identifier id="BookId" opf:scheme="ISBN">978-4-00-000000-0</dc:identifier>
  </metadata>
  <manifest>
    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>
    <item id="css" href="styles/main.css" media-type="text/css"/>
    <item id="cover-img" href="images/cover.png" media-type="image/png"/>
    <item id="body-font" href="fonts/serif.woff2" media-type="font/woff2"/>
    <item id="ch1" href="text/ch1.xhtml" media-type="application/xhtml+xml"/>
    <item id="ch2" href="text/ch2.xhtml" media-type="application/xhtml+xml"/>
  </manifest>
  <spine toc="ncx" page-progression-direction="rtl">
    <itemref idref="ch1"/>
    <itemref idref="ch2"/>
  </spine>
</package>"""
    ncx = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE ncx PUBLIC "-//NISO//DTD ncx 2005-1//EN" "http://www.daisy.org/z3986/2005/ncx-2005-1.dtd">
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <docTitle><text>銀河鉄道の旅</text></docTitle>
  <docAuthor><text>宮沢賢治</text></docAuthor>
  <navMap>
    <navPoint id="np-1" playOrder="1">
      <navLabel><text>第1章 午後の授業</text></navLabel>
      <content src="text/ch1.xhtml"/>
    </navPoint>
    <navPoint id="np-2" playOrder="2">
      <navLabel><text>第2章 北十字とプリオシン海岸</text></navLabel>
      <content src="text/ch2.xhtml"/>
    </navPoint>
  </navMap>
</ncx>"""
    css = """body {
  -epub-writing-mode: vertical-rl;
  -webkit-writing-mode: vertical-lr;
  writing-mode: vertical-rl;
  font-family: serif;
}
"""
    ch1 = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" "http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">
<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="ja" lang="ja" dir="rtl">
<head>
  <title>ch1.xhtml</title>
  <style type="text/css">p.vert { writing-mode: vertical-rl; }</style>
</head>
<body style="-epub-writing-mode: vertical-rl; margin: 0;">
  <h1><strong>第1章 午後の授業</strong></h1>
  <p><a id="p42"/>「ではみなさんは、<ruby>天の川<rt>あまのがわ</rt></ruby>を知っていますか。」&mdash;&nbsp;先生は<em>静かに</em>黒板を指した<a href="notes.xhtml#fn1"><sup>[1]</sup></a>。</p>
  <p>最初の行です。<br/>次の行です。</p>
  <h2>注釈</h2>
  <pre><code>const 銀河 = "コードブロックは翻訳しない";</code></pre>
</body>
</html>"""
    ch2 = """<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="ja" lang="ja">
<head>
  <title>第2章のタイトル</title>
</head>
<body>
  <h1>第2章 北十字とプリオシン海岸</h1>
  <p><ruby>東<rt>とう</rt>京<rt>きょう</rt></ruby>から<img class="gaiji" src="../images/cover.png" alt=""/>列車は進んだ。</p>
  <h2>注釈</h2>
  <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 20"><text x="0" y="15">SVG内テキスト未変更</text></svg>
  <math xmlns="http://www.w3.org/1998/Math/MathML"><mrow><mi>x</mi><mo>=</mo><mn>2</mn></mrow></math>
</body>
</html>"""
    return _write_ocf_zip(
        path,
        [
            ("META-INF/container.xml", container),
            ("OEBPS/content.opf", opf),
            ("OEBPS/toc.ncx", ncx),
            ("OEBPS/styles/main.css", css),
            ("OEBPS/images/cover.png", FAKE_PNG_BYTES),
            ("OEBPS/fonts/serif.woff2", FAKE_WOFF2_BYTES),
            ("OEBPS/text/ch1.xhtml", ch1),
            ("OEBPS/text/ch2.xhtml", ch2),
        ],
    )


def _build_epub3_sample(path: str) -> str:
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
    <dc:identifier id="pub-id">urn:uuid:12345678-1234-5678-1234-567812345678</dc:identifier>
    <dc:title>現代システム設計入門</dc:title>
    <dc:language>ja</dc:language>
  </metadata>
  <manifest>
    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
    <item id="c1" href="chapters/%E7%AC%AC1%E7%AB%A0.xhtml" media-type="application/xhtml+xml"/>
    <item id="cover" href="images/cover.png" media-type="image/png" properties="cover-image"/>
  </manifest>
  <spine>
    <itemref idref="c1"/>
  </spine>
</package>"""
    nav = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="ja">
<head><title>目次</title></head>
<body>
  <nav epub:type="toc" id="toc">
    <h1>目次</h1>
    <ol>
      <li>
        <a href="chapters/%E7%AC%AC1%E7%AB%A0.xhtml">第1章 はじめに</a>
        <ol>
          <li><a href="chapters/%E7%AC%AC1%E7%AB%A0.xhtml#s1">1.1 背景と目的</a></li>
        </ol>
      </li>
    </ol>
  </nav>
</body>
</html>"""
    c1 = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="ja">
<head><title>第1章 はじめに</title></head>
<body>
  <section epub:type="chapter">
    <h1>第1章 はじめに</h1>
    <p><span epub:type="pagebreak" id="pg1"/>本書の<span class="kw">設計原則</span>は<em id="em1">単純明快</em>です。</p>
    <h2 id="s1">1.1 背景と目的</h2>
    <p><ruby><rb>分散処理</rb><rp>（</rp><rt>ぶんさんしょり</rt><rp>）</rp></ruby>の基礎を学びます。</p>
  </section>
</body>
</html>"""
    return _write_ocf_zip(
        path,
        [
            ("META-INF/container.xml", container),
            ("EPUB/package.opf", opf),
            ("EPUB/nav.xhtml", nav),
            ("EPUB/chapters/第1章.xhtml", c1),
            ("EPUB/images/cover.png", FAKE_PNG_BYTES),
        ],
    )


class TestEpubDetectionAndSignatures:
    def test_detect_epub_extension_and_non_vision(self):
        assert detect_file_type("book.epub") == "epub"
        assert detect_file_type("/library/NOVEL.EPUB") == "epub"
        assert "epub" in get_supported_types()
        assert "epub" not in VISION_TYPES

    def test_verify_signature_accepts_valid_ocf_and_rejects_masquerades(self, tmp_path):
        epub_path = _build_epub2_sample(str(tmp_path / "valid.epub"))
        with open(epub_path, "rb") as fh:
            header = fh.read(512)
        assert verify_file_signature(header, "epub") is True

        assert verify_file_signature(b"%PDF-1.7\n...", "epub") is False
        assert verify_file_signature(FAKE_PNG_BYTES, "epub") is False
        assert verify_file_signature(b"Plain text masquerading", "epub") is False
        assert verify_file_signature(b"", "epub") is False

        empty_zip = io.BytesIO()
        with zipfile.ZipFile(empty_zip, "w"):
            pass
        assert verify_file_signature(empty_zip.getvalue(), "epub") is False

        bad_mime = io.BytesIO()
        with zipfile.ZipFile(bad_mime, "w") as zf:
            mi = zipfile.ZipInfo("mimetype")
            mi.compress_type = zipfile.ZIP_STORED
            zf.writestr(mi, b"application/not-epub")
        assert verify_file_signature(bad_mime.getvalue(), "epub") is False

        fake_docx = io.BytesIO()
        with zipfile.ZipFile(fake_docx, "w") as zf:
            zf.writestr("[Content_Types].xml", b"<Types/>")
            zf.writestr("word/document.xml", b"<w:document/>")
        assert verify_file_signature(fake_docx.getvalue(), "epub") is False


class TestEpubXmlSecurityGate:
    def test_rejects_xxe_billion_laughs_system_dtd_and_traversal(self, tmp_path):
        billion_laughs = (
            b'<?xml version="1.0"?>\n'
            b'<!DOCTYPE html [\n  <!ENTITY lol "lol">\n  <!ENTITY lol2 "&lol;&lol;">\n]>\n'
            b'<html xmlns="http://www.w3.org/1999/xhtml"><body><p>&lol2;</p></body></html>'
        )
        with pytest.raises(UnsafeXMLError):
            parse_epub_xml(billion_laughs, "evil.xhtml")
        with pytest.raises(UnsafeXMLError):
            safe_fromstring(
                prepare_epub_xml_bytes(billion_laughs, "evil.xhtml"), "evil.xhtml"
            )

        bad_epub = str(tmp_path / "traversal.epub")
        _write_ocf_zip(
            bad_epub,
            [
                (
                    "META-INF/container.xml",
                    '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                    '<rootfiles><rootfile full-path="../secret.opf"/></rootfiles></container>',
                )
            ],
        )
        with pytest.raises(UnsafeXMLError):
            extract_epub(bad_epub)

    def test_parses_benign_doctypes_and_named_html_entities(self):
        xhtml = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" '
            '"http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">\n'
            '<html xmlns="http://www.w3.org/1999/xhtml"><body>'
            "<p>&ldquo;Hello&rdquo;&nbsp;&mdash;&nbsp;&copy; 2026 &amp; &lt;ok&gt;</p>"
            "</body></html>"
        ).encode("utf-8")
        root = parse_epub_xml(xhtml, "chap.xhtml")
        p_el = root.find(".//{http://www.w3.org/1999/xhtml}p")
        assert p_el is not None
        assert "\u201cHello\u201d\u00a0\u2014\u00a0\u00a9 2026 & <ok>" == p_el.text


class TestEpub2AndEpub3Pipeline:
    def test_epub2_and_epub3_full_pipeline_and_verify(self, tmp_path):
        src_epub2 = _build_epub2_sample(str(tmp_path / "src_epub2.epub"))
        ns_before = ET._namespace_map.copy()

        segments = extract_document("epub", src_epub2)
        for seg in segments:
            src_t = seg["text"]
            if "天の川" in src_t:
                seg["translated_text"] = (
                    '"Do you know the Milky Way?" — The teacher pointed<tag2>[1]</tag2> '
                    "<tag1>quietly</tag1>."
                )
            elif "列車は進んだ" in src_t:
                seg["translated_text"] = "The train moved onward from Tokyo."
            elif src_t == "注釈":
                seg["translated_text"] = "Notes"
            else:
                seg["translated_text"] = f"Translated item {abs(hash(src_t)) % 997}"

        out_epub2 = str(tmp_path / "out_epub2.epub")
        reconstruct_document("epub", src_epub2, segments, out_epub2, target_lang="en")
        assert ET._namespace_map == ns_before

        with zipfile.ZipFile(out_epub2, "r") as zf:
            assert zf.namelist()[0] == "mimetype"
            assert zf.getinfo("mimetype").compress_type == zipfile.ZIP_STORED
            css_txt = zf.read("OEBPS/styles/main.css").decode("utf-8")
            assert "vertical-rl" not in css_txt
            assert "writing-mode: horizontal-tb" in css_txt
            ch1_txt = zf.read("OEBPS/text/ch1.xhtml").decode("utf-8")
            assert 'id="p42"' in ch1_txt
            assert "あまのがわ" not in ch1_txt
            assert "<br" in ch1_txt
            assert 'const 銀河 = "コードブロックは翻訳しない";' in ch1_txt
            ch2_txt = zf.read("OEBPS/text/ch2.xhtml").decode("utf-8")
            assert "Notes" in ch2_txt and "注釈" not in ch2_txt
            assert 'class="gaiji"' in ch2_txt
            assert (
                hashlib.sha256(zf.read("OEBPS/images/cover.png")).digest()
                == hashlib.sha256(FAKE_PNG_BYTES).digest()
            )
            assert (
                hashlib.sha256(zf.read("OEBPS/fonts/serif.woff2")).digest()
                == hashlib.sha256(FAKE_WOFF2_BYTES).digest()
            )

        rep2 = verify_epub(src_epub2, out_epub2, source_lang="ja", target_lang="en")
        assert rep2.passed is True and rep2.score == 1.0

        # EPUB 3 + Arabic RTL
        src_epub3 = _build_epub3_sample(str(tmp_path / "src_epub3.epub"))
        segs3 = extract_epub(src_epub3)
        for idx, s in enumerate(segs3):
            if "<tag1>" in s["text"]:
                s["translated_text"] = (
                    "<tag1>مبادئ التصميم</tag1> <tag2>بسيطة</tag2>."
                )
            else:
                s["translated_text"] = f"ترجمة عربية {idx}"
        out_ar = str(tmp_path / "out_ar.epub")
        reconstruct_epub(src_epub3, segs3, out_ar, target_lang="ar")
        rep3 = verify_epub(src_epub3, out_ar, source_lang="ja", target_lang="ar")
        assert rep3.passed is True

    def test_verify_epub_failure_modes_and_prompt_router(self, tmp_path):
        src_epub = _build_epub3_sample(str(tmp_path / "src.epub"))
        untrans = str(tmp_path / "untrans.epub")
        reconstruct_epub(src_epub, [], untrans, target_lang="vi")
        rep_untrans = verify_epub(src_epub, untrans, source_lang="ja", target_lang="vi")
        assert not rep_untrans.passed
        assert not {c.name: c for c in rep_untrans.checks}["residue"].passed

        prompt = PromptRouter().build_prompt("ja", "vi", "general", "epub")
        assert "EPUB Inline Tag & E-Book Localization Rules" in prompt
        assert "{SOURCE_LANG}" not in prompt and "{TARGET_LANG}" not in prompt

    @pytest.mark.parametrize("xliff_ver", ["1.2", "2.1"])
    def test_backend_xliff_12_and_21_roundtrip_on_epub(self, tmp_path, xliff_ver):
        src_epub = _build_epub3_sample(str(tmp_path / f"b_{xliff_ver}.epub"))
        segs = extract_epub(src_epub)
        for idx, s in enumerate(segs):
            if "<tag1>" in s["text"]:
                s["translated_text"] = (
                    f"The <tag1>design rules</tag1> are <tag2>clear {idx}</tag2>."
                )
            else:
                s["translated_text"] = f"Translated line {idx}"
        xlf_path = str(tmp_path / f"b_{xliff_ver}.xlf")
        export_xliff(
            segs,
            "b.epub",
            "epub",
            xlf_path,
            source_lang="ja",
            target_lang="en",
            version=xliff_ver,
        )
        merged = merge_xliff_into_segments(extract_epub(src_epub), import_xliff(xlf_path))
        out_epub = str(tmp_path / f"b_out_{xliff_ver}.epub")
        reconstruct_epub(src_epub, merged, out_epub, target_lang="en")
        rep = verify_epub(src_epub, out_epub, source_lang="ja", target_lang="en")
        assert rep.passed is True and rep.score == 1.0


class TestBackendEpubApiRoutes:
    """Test FastAPI `/api/upload`, `/api/import-xliff`, and `/api/jobs/{id}/segments/reconstruct` for `.epub`."""

    @pytest.fixture
    def epub_api_env(self, tmp_dirs, user_a, auth_headers_a):
        import app.database as db_mod
        import app.storage as storage_mod
        from app.routes.segments import binary_router as segments_router
        from app.routes.upload import router as upload_router
        from app.routes.xliff import router as xliff_router

        bucket_store: dict[tuple[str, str], bytes] = {}

        mock_storage = MagicMock()
        mock_storage.uploads_bucket = "uploads"
        mock_storage.outputs_bucket = "outputs"

        def _upload_file(bucket: str, object_name: str, local_path: str) -> str:
            with open(local_path, "rb") as fh:
                bucket_store[(bucket, object_name)] = fh.read()
            return f"s3://{bucket}/{object_name}"

        def _download_file(bucket: str, object_name: str, dest_path: str) -> None:
            os.makedirs(os.path.dirname(os.path.abspath(dest_path)), exist_ok=True)
            with open(dest_path, "wb") as fh:
                fh.write(bucket_store[(bucket, object_name)])

        def _parse_s3_uri(uri: str) -> tuple[str, str]:
            stripped = uri.removeprefix("s3://")
            bkt, _, key = stripped.partition("/")
            return bkt, key

        def _get_object_stream(bucket: str, object_name: str):
            return iter([bucket_store[(bucket, object_name)]])

        mock_storage.upload_file = MagicMock(side_effect=_upload_file)
        mock_storage.download_file = MagicMock(side_effect=_download_file)
        mock_storage.parse_s3_uri = MagicMock(side_effect=_parse_s3_uri)
        mock_storage.get_object_stream = MagicMock(side_effect=_get_object_stream)

        mock_db = MagicMock()

        async def _mock_query(query_str, params=None):
            params = params or {}
            if "FROM user WHERE username" in query_str:
                if params.get("username") == "alice":
                    return [user_a]
                return []
            return []

        mock_db.query = AsyncMock(side_effect=_mock_query)
        mock_db.create = AsyncMock(
            side_effect=lambda _tbl, payload: [
                {
                    "id": "jobs:epub001",
                    **payload,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
            ]
        )
        mock_db.select = AsyncMock(return_value=None)
        mock_db.merge = AsyncMock()

        test_app = FastAPI()
        test_app.include_router(upload_router, prefix="/api")
        test_app.include_router(xliff_router, prefix="/api")
        test_app.include_router(segments_router, prefix="/api")
        pool = MagicMock()
        pool.queue_size = 0
        pool.active_count = 0
        pool.submit = AsyncMock()
        test_app.state.worker_pool = pool

        with (
            patch.object(db_mod, "db", mock_db),
            patch.object(storage_mod, "storage", mock_storage),
        ):
            client = TestClient(test_app, raise_server_exceptions=False)
            yield {
                "client": client,
                "headers": auth_headers_a,
                "bucket_store": bucket_store,
                "user": user_a,
            }

    def test_upload_accepts_valid_epub_and_rejects_masqueraded_docx(
        self, epub_api_env, tmp_path
    ):
        client = epub_api_env["client"]
        headers = epub_api_env["headers"]

        epub_path = _build_epub3_sample(str(tmp_path / "novel.epub"))
        with open(epub_path, "rb") as fh:
            resp = client.post(
                "/api/upload",
                headers=headers,
                files={"file": ("novel.epub", fh.read(), "application/epub+zip")},
                data={"source_lang": "ja", "target_lang": "vi"},
            )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["file_type"] == "epub"

        # Masqueraded OOXML (.docx renamed to .epub) must be rejected with 400
        fake_docx = io.BytesIO()
        with zipfile.ZipFile(fake_docx, "w") as zf:
            zf.writestr("[Content_Types].xml", b"<Types/>")
            zf.writestr("word/document.xml", b"<w:document/>")
        resp_bad = client.post(
            "/api/upload",
            headers=headers,
            files={"file": ("fake.epub", fake_docx.getvalue(), "application/epub+zip")},
        )
        assert resp_bad.status_code == 400

    def test_import_xliff_roundtrip_reconstructs_valid_epub(
        self, epub_api_env, tmp_path
    ):
        client = epub_api_env["client"]
        headers = epub_api_env["headers"]

        src_epub = _build_epub3_sample(str(tmp_path / "book.epub"))
        segs = extract_epub(src_epub)
        for idx, s in enumerate(segs):
            if "<tag1>" in s["text"]:
                s["translated_text"] = (
                    f"<tag1>Nguyên tắc thiết kế</tag1> rất <tag2>đơn giản {idx}</tag2>."
                )
            else:
                s["translated_text"] = f"Bản dịch chương mục {idx}"

        xlf_path = str(tmp_path / "book_reviewed.xlf")
        export_xliff(
            segs,
            "book.epub",
            "epub",
            xlf_path,
            source_lang="ja",
            target_lang="vi",
            version="2.1",
        )

        with open(src_epub, "rb") as f_epub, open(xlf_path, "rb") as f_xlf:
            resp = client.post(
                "/api/import-xliff",
                headers=headers,
                files={
                    "original_file": (
                        "book.epub",
                        f_epub.read(),
                        "application/epub+zip",
                    ),
                    "xliff_file": (
                        "book_reviewed.xlf",
                        f_xlf.read(),
                        "application/xliff+xml",
                    ),
                },
            )
        assert resp.status_code == 200, resp.text
        out_epub = str(tmp_path / "api_xliff_out.epub")
        with open(out_epub, "wb") as fh:
            fh.write(resp.content)

        rep = verify_epub(src_epub, out_epub, source_lang="ja", target_lang="vi")
        assert rep.passed is True
        assert rep.score == 1.0

    def test_web_editor_segments_reconstruct_endpoint_for_epub(
        self, epub_api_env, tmp_path
    ):
        client = epub_api_env["client"]
        headers = epub_api_env["headers"]
        bucket_store = epub_api_env["bucket_store"]
        user = epub_api_env["user"]

        src_epub = _build_epub3_sample(str(tmp_path / "editor_book.epub"))
        with open(src_epub, "rb") as fh:
            bucket_store[("uploads", "jobs/epub_edit_1/editor_book.epub")] = fh.read()

        orig_segs = extract_epub(src_epub)
        review_rows: list[SegmentReview] = []
        for idx, s in enumerate(orig_segs):
            edited_txt = (
                "<tag1>Nguyên lý</tag1> là <tag2>tối giản</tag2>."
                if "<tag1>" in s["text"]
                else f"Câu đã biên tập bởi con người {idx}"
            )
            review_rows.append(
                SegmentReview(
                    id=f"segments:{idx}",
                    job_id="jobs:epub_edit_1",
                    index=idx,
                    source=s["text"],
                    target=f"Bản nháp máy {idx}",
                    edited=edited_txt,
                    confidence=0.95,
                    status="edited",
                    location=s["location"],
                )
            )

        fake_job = Job(
            id="jobs:epub_edit_1",
            owner_id=user["id"],
            filename="editor_book.epub",
            file_type="epub",
            file_path="s3://uploads/jobs/epub_edit_1/editor_book.epub",
            status="completed",
            progress=1.0,
            segments_count=len(review_rows),
            source_lang="ja",
            target_lang="vi",
        )

        with (
            patch("app.routes.segments.get_job", new=AsyncMock(return_value=fake_job)),
            patch(
                "app.routes.segments.get_segments",
                new=AsyncMock(return_value=review_rows),
            ),
        ):
            resp = client.post(
                "/api/jobs/epub_edit_1/segments/reconstruct",
                headers=headers,
            )

        assert resp.status_code == 200, resp.text
        out_epub = str(tmp_path / "editor_reconstructed.epub")
        with open(out_epub, "wb") as fh:
            fh.write(resp.content)

        rep = verify_epub(src_epub, out_epub, source_lang="ja", target_lang="vi")
        assert rep.passed is True
        assert rep.score == 1.0
        with zipfile.ZipFile(out_epub, "r") as zf:
            c1_txt = zf.read("EPUB/chapters/第1章.xhtml").decode("utf-8")
            assert "Nguyên lý" in c1_txt and "tối giản" in c1_txt
            assert "Câu đã biên tập bởi con người" in c1_txt

    def test_calibre_css_monospace_blocks_html_dc_description_and_stem_titles(
        self, tmp_path
    ):
        container = """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>"""
        opf = """<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" xmlns:dc="http://purl.org/dc/elements/1.1/"
         version="3.0" unique-identifier="pub-id">
  <metadata>
    <dc:identifier id="pub-id">urn:uuid:calibre-test-1</dc:identifier>
    <dc:title>Build the Dreaming Loop</dc:title>
    <dc:language>en</dc:language>
    <dc:description>&lt;div&gt;
&lt;p&gt;&lt;strong&gt;You open Claude Code.&lt;/strong&gt; It reads your vault.&lt;/p&gt;
&lt;ol&gt;&lt;li&gt;A CLAUDE.md constitution.&lt;/li&gt;&lt;/ol&gt;
&lt;/div&gt;</dc:description>
  </metadata>
  <manifest>
    <item id="css" href="stylesheet.css" media-type="text/css"/>
    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>
    <item id="c13" href="c13.xhtml" media-type="application/xhtml+xml"/>
  </manifest>
  <spine toc="ncx">
    <itemref idref="c13"/>
  </spine>
</package>"""
        css = """@charset "utf-8";
.class_s6B { background: #f4efe4; font-family: Courier New, monospace; }
.class_s3R-2 { font-family: Courier New, monospace; }
.class_s21U { font-family: Courier New, monospace; }
"""
        ncx = """<?xml version="1.0" encoding="UTF-8"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1" xml:lang="en">
  <docTitle><text>Build the Dreaming Loop</text></docTitle>
  <navMap>
    <navPoint id="n1" playOrder="1">
      <navLabel><text>1: It Has Not Broken Yet</text></navLabel>
      <content src="c13.xhtml"/>
    </navPoint>
  </navMap>
</ncx>"""
        ten_badges = ", ".join(
            f'<span class="class_s21U">tok_{i}</span>' for i in range(1, 11)
        )
        c13 = f"""<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="en">
<head>
  <link rel="stylesheet" type="text/css" href="stylesheet.css"/>
  <title>c13</title>
</head>
<body>
  <h1>1: It Has Not Broken Yet</h1>
  <p>Run <span class="class_s21U">deploy.sh</span> with {ten_badges} tonight.</p>
  <div class="class_s6B">
    <p class="class_s69">#!/usr/bin/env bash<br/>git commit -m "untouched code block 日本語コメント"</p>
  </div>
  <table>
    <tr>
      <td class="class_s3R-2">ORDER BY bm25(ft) DESC</td>
      <td>Ranks best matches first</td>
    </tr>
  </table>
</body>
</html>"""
        src_epub = _write_ocf_zip(
            str(tmp_path / "calibre_book.epub"),
            [
                ("META-INF/container.xml", container),
                ("OEBPS/content.opf", opf),
                ("OEBPS/stylesheet.css", css),
                ("OEBPS/toc.ncx", ncx),
                ("OEBPS/c13.xhtml", c13),
            ],
        )

        untrans_out = str(tmp_path / "untranslated_vi.epub")
        reconstruct_epub(src_epub, [], untrans_out, target_lang="vi")
        rep_untrans = verify_epub(
            src_epub, untrans_out, source_lang="en", target_lang="vi"
        )
        assert {c.name: c for c in rep_untrans.checks}["residue"].passed is False

        segs = extract_epub(src_epub)
        texts = [s["text"] for s in segs]

        assert "c13" not in texts
        assert not any("untouched code block" in t or "ORDER BY bm25" in t for t in texts)
        assert not any("<div>" in t or "<p>" in t for t in texts)
        assert "<tag1>You open Claude Code.</tag1> It reads your vault." in texts
        assert "A CLAUDE.md constitution." in texts
        prose_seg = next(t for t in texts if "deploy.sh" in t)
        assert "<tag1>deploy.sh</tag1>" in prose_seg
        assert "<tag11>tok_10</tag11>" in prose_seg

        for s in segs:
            txt = s["text"]
            if txt == "<tag1>You open Claude Code.</tag1> It reads your vault.":
                s["translated_text"] = (
                    "<tag1>Bạn mở Claude Code.</tag1> Nó đọc kho ghi chú của bạn."
                )
            elif "deploy.sh" in txt:
                vi_badges = ", ".join(
                    f"<tag{i + 1}>tok_{i}</tag{i + 1}>" for i in range(1, 11)
                )
                s["translated_text"] = (
                    f"Chạy <tag1>deploy.sh</tag1> với {vi_badges} tối nay."
                )
            else:
                s["translated_text"] = f"Bản dịch: {txt}"

        out_epub = str(tmp_path / "calibre_vi.epub")
        reconstruct_epub(src_epub, segs, out_epub, target_lang="vi")

        rep = verify_epub(src_epub, out_epub, source_lang="en", target_lang="vi")
        assert rep.passed is True
        assert rep.score == 1.0

        with zipfile.ZipFile(out_epub, "r") as zf:
            opf_root = parse_epub_xml(zf.read("OEBPS/content.opf"), "OEBPS/content.opf")
            desc_el = opf_root.find(".//{http://purl.org/dc/elements/1.1/}description")
            assert desc_el is not None and desc_el.text is not None
            assert "<strong>Bạn mở Claude Code.</strong> Nó đọc kho ghi chú của bạn." in desc_el.text
            assert "<li>Bản dịch: A CLAUDE.md constitution.</li>" in desc_el.text

            ncx_root = parse_epub_xml(zf.read("OEBPS/toc.ncx"), "OEBPS/toc.ncx")
            assert ncx_root.get("{http://www.w3.org/XML/1998/namespace}lang") == "vi"

            c13_out = zf.read("OEBPS/c13.xhtml").decode("utf-8")
            assert 'git commit -m "untouched code block 日本語コメント"' in c13_out
            assert "ORDER BY bm25(ft) DESC" in c13_out
            assert '<span class="class_s21U">tok_10</span>' in c13_out
