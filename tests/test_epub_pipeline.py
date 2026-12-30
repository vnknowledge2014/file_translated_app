"""Comprehensive unit & integration tests for the deterministic EPUB pipeline (CLI)."""

from __future__ import annotations

import hashlib
import io
import os
import xml.etree.ElementTree as ET
import zipfile

import pytest

from infitrans.engine.extractor import extract_document, extract_epub
from infitrans.engine.prompt_router import PromptRouter
from infitrans.engine.reconstructor import reconstruct_document, reconstruct_epub
from infitrans.engine.reconstructor.epub import (
    EPUB_MIMETYPE_BYTES,
    parse_epub_xml,
    prepare_epub_xml_bytes,
)
from infitrans.engine.verify import verify_epub
from infitrans.engine.xliff import (
    export_xliff,
    import_xliff,
    merge_xliff_into_segments,
)
from infitrans.utils.file_detect import (
    VISION_TYPES,
    detect_file_type,
    get_supported_types,
    verify_file_signature,
)
from infitrans.utils.safe_xml import UnsafeXMLError, safe_fromstring

FAKE_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82"
)
FAKE_WOFF2_BYTES = b"wOF2\x00\x01\x00\x00" + os.urandom(64)


def _write_ocf_zip(path: str, members: list[tuple[str, bytes | str]]) -> str:
    """Write a valid OCF EPUB zip with uncompressed `mimetype` as entry 0."""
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
        assert verify_file_signature(header, ".epub") is True

        # Reject PDF, PNG, plaintext, and empty ZIP (PK\x05\x06)
        assert verify_file_signature(b"%PDF-1.7\n...", "epub") is False
        assert verify_file_signature(FAKE_PNG_BYTES, "epub") is False
        assert verify_file_signature(b"Plain text masquerading", "epub") is False
        assert verify_file_signature(b"", "epub") is False

        empty_zip = io.BytesIO()
        with zipfile.ZipFile(empty_zip, "w"):
            pass
        assert verify_file_signature(empty_zip.getvalue(), "epub") is False

        # Reject fake mimetype payload
        bad_mime = io.BytesIO()
        with zipfile.ZipFile(bad_mime, "w") as zf:
            mi = zipfile.ZipInfo("mimetype")
            mi.compress_type = zipfile.ZIP_STORED
            zf.writestr(mi, b"application/not-epub")
        assert verify_file_signature(bad_mime.getvalue(), "epub") is False

        # Reject OOXML (.docx) renamed to .epub
        fake_docx = io.BytesIO()
        with zipfile.ZipFile(fake_docx, "w") as zf:
            zf.writestr("[Content_Types].xml", b"<Types/>")
            zf.writestr("word/document.xml", b"<w:document/>")
        assert verify_file_signature(fake_docx.getvalue(), "epub") is False

        fake_word_first = io.BytesIO()
        with zipfile.ZipFile(fake_word_first, "w") as zf:
            zf.writestr("word/document.xml", b"<w:document/>")
        assert verify_file_signature(fake_word_first.getvalue(), "epub") is False


class TestEpubXmlSecurityGate:
    def test_rejects_xxe_billion_laughs_and_system_dtd(self):
        billion_laughs = (
            b'<?xml version="1.0"?>\n'
            b'<!DOCTYPE html [\n  <!ENTITY lol "lol">\n  <!ENTITY lol2 "&lol;&lol;">\n]>\n'
            b'<html xmlns="http://www.w3.org/1999/xhtml"><body><p>&lol2;</p></body></html>'
        )
        with pytest.raises(UnsafeXMLError):
            parse_epub_xml(billion_laughs, "evil.xhtml")
        with pytest.raises(UnsafeXMLError):
            safe_fromstring(prepare_epub_xml_bytes(billion_laughs, "evil.xhtml"), "evil.xhtml")

        xxe_system = (
            b'<?xml version="1.0"?>\n'
            b'<!DOCTYPE html SYSTEM "http://evil.example/xxe.dtd">\n'
            b'<html xmlns="http://www.w3.org/1999/xhtml"><body><p>hi</p></body></html>'
        )
        with pytest.raises(UnsafeXMLError):
            parse_epub_xml(xxe_system, "xxe.xhtml")

    def test_rejects_path_traversal_in_container_and_manifest(self, tmp_path):
        bad_epub = str(tmp_path / "traversal.epub")
        _write_ocf_zip(
            bad_epub,
            [
                (
                    "META-INF/container.xml",
                    '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                    '<rootfiles><rootfile full-path="../../etc/passwd"/></rootfiles></container>',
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
            "<script><![CDATA[var x = '&nbsp;<!ENTITY not_real>';]]></script>"
            "</body></html>"
        ).encode("utf-8")
        root = parse_epub_xml(xhtml, "chap.xhtml")
        p_el = root.find(".//{http://www.w3.org/1999/xhtml}p")
        assert p_el is not None
        assert "\u201cHello\u201d\u00a0\u2014\u00a0\u00a9 2026 & <ok>" == p_el.text
        script_el = root.find(".//{http://www.w3.org/1999/xhtml}script")
        assert script_el is not None and "&nbsp;" in (script_el.text or "")


class TestEpub2AndEpub3Pipeline:
    def test_epub2_extract_reconstruct_tag_reordering_ruby_and_vertical_adaptation(
        self, tmp_path
    ):
        src_epub = _build_epub2_sample(str(tmp_path / "src_epub2.epub"))
        ns_before = ET._namespace_map.copy()

        segments = extract_document("epub", src_epub)
        texts = [s["text"] for s in segments]

        # Metadata + NCX + single-wrapper unwrapped H1 + <ruby> furigana stripped + <br/> split
        assert "銀河鉄道の旅" in texts
        assert "宮沢賢治" in texts
        assert "第1章 午後の授業" in texts  # unwrapped from <h1><strong>...</strong></h1> without <tag1>
        assert "ch1.xhtml" not in texts  # filename <head><title> skipped
        assert "第2章のタイトル" in texts  # real <head><title> extracted
        assert "最初の行です。" in texts
        assert "次の行です。" in texts
        # Deduplicated heading appears once in segments, yet reconstructs in BOTH chapters!
        assert texts.count("注釈") == 1
        # Untouched subtrees never extracted; inline SVG <text> labels ARE extracted as diagram_token
        assert not any("コードブロック" in t for t in texts)
        assert any(s["text"] == "SVG内テキスト未変更" and s["type"] == "diagram_token" for s in segments)
        # Furigana readings never appear in extracted text
        assert not any("あまのがわ" in t or "とうきょう" in t for t in texts)
        # Boundary <a id="p42"/> pinned outside; nested <a href="..."><sup/></a> is <tag2>[1]</tag2>
        p_seg = next(t for t in texts if "天の川" in t)
        assert "<tag1>静かに</tag1>" in p_seg
        assert "<tag2>[1]</tag2>" in p_seg

        # Translate all segments, including syntactic reordering (<tag2> before <tag1>)
        # and omitting mid-sentence gaiji <tag1></tag1> in ch2 to verify safe re-attachment!
        translations = {
            "銀河鉄道の旅": "Hành trình Đường sắt Ngân Hà",
            "幻想文学": "Văn học kỳ ảo",
            "星空を巡る少年の物語。": "Câu chuyện về cậu bé du hành giữa bầu trời sao.",
            "宮沢賢治": "Miyazawa Kenji",
            "第1章 午後の授業": "Chương 1 Buổi học chiều",
            "第2章 北十字とプリオシン海岸": "Chương 2 Bắc Thập Tự và bờ biển Pliocene",
            "最初の行です。": "Dòng đầu tiên.",
            "次の行です。": "Dòng tiếp theo.",
            "注釈": "Chú thích",
            "第2章のタイトル": "Tiêu đề Chương 2",
            "SVG内テキスト未変更": "Nhãn SVG đã dịch",
        }
        for seg in segments:
            src_t = seg["text"]
            if "天の川" in src_t:
                # Reorder <tag2> before <tag1>!
                seg["translated_text"] = (
                    '"Các em có biết Dải Ngân Hà không?" — Thầy giáo chỉ bảng<tag2>[1]</tag2> '
                    "một cách <tag1>lặng lẽ</tag1>."
                )
            elif "列車は進んだ" in src_t:
                # Deliberately omit <tag1></tag1> (mid-sentence gaiji <img>) to test auto re-attachment
                seg["translated_text"] = "Đoàn tàu tiến về phía trước từ Tokyo."
            else:
                seg["translated_text"] = translations.get(src_t, f"Translated: {src_t}")

        out_epub = str(tmp_path / "out_vi.epub")
        reconstruct_document("epub", src_epub, segments, out_epub, target_lang="vi")

        # Global ElementTree namespace map must remain untouched
        assert ET._namespace_map == ns_before

        # Verify OCF structure, vertical->horizontal CSS, ruby removal, anchor/gaiji survival, and SHA-256 assets
        with zipfile.ZipFile(out_epub, "r") as zf:
            assert zf.namelist()[0] == "mimetype"
            mi = zf.getinfo("mimetype")
            assert mi.compress_type == zipfile.ZIP_STORED
            assert mi.extra == b""
            assert zf.read("mimetype") == EPUB_MIMETYPE_BYTES

            opf_txt = zf.read("OEBPS/content.opf").decode("utf-8")
            assert "<dc:language>vi</dc:language>" in opf_txt
            assert 'page-progression-direction="ltr"' in opf_txt
            assert "Hành trình Đường sắt Ngân Hà" in opf_txt
            assert "ns0:" not in opf_txt

            ncx_txt = zf.read("OEBPS/toc.ncx").decode("utf-8")
            assert "Chương 1 Buổi học chiều" in ncx_txt
            assert "Miyazawa Kenji" in ncx_txt

            css_txt = zf.read("OEBPS/styles/main.css").decode("utf-8")
            assert "vertical-rl" not in css_txt and "vertical-lr" not in css_txt
            assert "-epub-writing-mode: horizontal-tb" in css_txt
            assert "writing-mode: horizontal-tb" in css_txt

            ch1_txt = zf.read("OEBPS/text/ch1.xhtml").decode("utf-8")
            assert "ns0:" not in ch1_txt
            assert 'lang="vi"' in ch1_txt and 'xml:lang="vi"' in ch1_txt
            assert 'dir="ltr"' in ch1_txt
            assert "vertical-rl" not in ch1_txt
            assert "あまのがわ" not in ch1_txt and "<ruby" not in ch1_txt
            assert 'id="p42"' in ch1_txt
            assert 'href="notes.xhtml#fn1"' in ch1_txt
            assert "<sup>[1]</sup>" in ch1_txt
            assert "<em>lặng lẽ</em>" in ch1_txt
            assert "<br" in ch1_txt
            assert "Chú thích" in ch1_txt
            assert 'const 銀河 = "コードブロックは翻訳しない";' in ch1_txt

            ch2_txt = zf.read("OEBPS/text/ch2.xhtml").decode("utf-8")
            assert "とう" not in ch2_txt and "<ruby" not in ch2_txt
            # Deduplicated "注釈" in chapter 2 was ALSO translated via fallback tmap!
            assert "Chú thích" in ch2_txt and "注釈" not in ch2_txt
            # Omitted mid-sentence gaiji <img> was safely re-attached!
            assert 'class="gaiji"' in ch2_txt
            assert "Nhãn SVG đã dịch" in ch2_txt

            assert (
                hashlib.sha256(zf.read("OEBPS/images/cover.png")).digest()
                == hashlib.sha256(FAKE_PNG_BYTES).digest()
            )
            assert (
                hashlib.sha256(zf.read("OEBPS/fonts/serif.woff2")).digest()
                == hashlib.sha256(FAKE_WOFF2_BYTES).digest()
            )

        rep = verify_epub(src_epub, out_epub, source_lang="ja", target_lang="vi")
        assert rep.passed is True
        assert rep.score == 1.0

    def test_epub3_hierarchical_nav_and_arabic_rtl_direction(self, tmp_path):
        src_epub = _build_epub3_sample(str(tmp_path / "src_epub3.epub"))
        segments = extract_epub(src_epub)
        texts = [s["text"] for s in segments]

        assert "現代システム設計入門" in texts
        assert "第1章 はじめに" in texts
        assert "1.1 背景と目的" in texts
        assert any("<tag1>設計原則</tag1>" in t and "<tag2>単純明快</tag2>" in t for t in texts)
        assert "分散処理の基礎を学びます。" in texts

        ar_map = {
            "現代システム設計入門": "مدخل إلى تصميم الأنظمة الحديثة",
            "目次": "جدول المحتويات",
            "第1章 はじめに": "الفصل الأول مقدمة",
            "1.1 背景と目的": "1.1 الخلفية والأهداف",
            "分散処理の基礎を学びます。": "نتعلم أساسيات المعالجة الموزعة.",
        }
        for seg in segments:
            if "<tag1>" in seg["text"]:
                seg["translated_text"] = (
                    "<tag1>مبادئ التصميم</tag1> في هذا الكتاب <tag2>بسيطة وواضحة</tag2>."
                )
            else:
                seg["translated_text"] = ar_map.get(seg["text"], "نص مترجم")

        out_ar = str(tmp_path / "out_ar.epub")
        reconstruct_epub(src_epub, segments, out_ar, target_lang="ar")

        with zipfile.ZipFile(out_ar, "r") as zf:
            opf_txt = zf.read("EPUB/package.opf").decode("utf-8")
            assert 'page-progression-direction="rtl"' in opf_txt
            assert "<dc:language>ar</dc:language>" in opf_txt

            nav_root = parse_epub_xml(zf.read("EPUB/nav.xhtml"), "EPUB/nav.xhtml")
            assert nav_root.get("dir") == "rtl"
            assert nav_root.get("lang") == "ar"
            # Nested <ol><li><a>...</a><ol><li><a>...</a></li></ol></li></ol> preserved!
            nested_ol = nav_root.findall(
                ".//{http://www.w3.org/1999/xhtml}li/{http://www.w3.org/1999/xhtml}ol"
            )
            assert len(nested_ol) == 1
            links = nav_root.findall(".//{http://www.w3.org/1999/xhtml}a")
            assert len(links) == 2
            assert links[0].text == "الفصل الأول مقدمة"
            assert links[1].text == "1.1 الخلفية والأهداف"

            c1_txt = zf.read("EPUB/chapters/第1章.xhtml").decode("utf-8")
            assert 'id="pg1"' in c1_txt
            assert 'class="kw"' in c1_txt
            assert 'id="em1"' in c1_txt
            assert "ぶんさんしょり" not in c1_txt

        rep = verify_epub(src_epub, out_ar, source_lang="ja", target_lang="ar")
        assert rep.passed is True


class TestEpubXliffRoundTrip:
    @pytest.mark.parametrize("xliff_ver", ["1.2", "2.1"])
    def test_xliff_export_import_merge_and_reconstruct_epub(self, tmp_path, xliff_ver):
        src_epub = _build_epub3_sample(str(tmp_path / f"book_{xliff_ver}.epub"))
        segs = extract_epub(src_epub)
        for idx, s in enumerate(segs):
            if "<tag1>" in s["text"] and "<tag2>" in s["text"]:
                s["translated_text"] = (
                    f"The <tag1>design principles</tag1> are <tag2>clear {idx}</tag2>."
                )
            else:
                s["translated_text"] = f"English segment {idx}"

        xlf_path = str(tmp_path / f"book_{xliff_ver}.xlf")
        export_xliff(
            segs,
            "book.epub",
            "epub",
            xlf_path,
            source_lang="ja",
            target_lang="en",
            version=xliff_ver,
        )

        fresh_segs = extract_epub(src_epub)
        imported = import_xliff(xlf_path)
        merged = merge_xliff_into_segments(fresh_segs, imported)
        out_epub = str(tmp_path / f"reconstructed_{xliff_ver}.epub")
        reconstruct_epub(src_epub, merged, out_epub, target_lang="en")

        rep = verify_epub(src_epub, out_epub, source_lang="ja", target_lang="en")
        assert rep.passed is True
        assert rep.score == 1.0


class TestVerifyEpubFailureModesAndPromptSkill:
    def test_verify_epub_catches_ocf_asset_delimiter_and_residue_failures(
        self, tmp_path
    ):
        src_epub = _build_epub3_sample(str(tmp_path / "src.epub"))

        # 1) Untranslated Japanese residue fails `residue`
        untranslated_out = str(tmp_path / "untranslated.epub")
        reconstruct_epub(src_epub, [], untranslated_out, target_lang="en")
        rep_res = verify_epub(src_epub, untranslated_out, source_lang="ja", target_lang="en")
        checks_by_name = {c.name: c for c in rep_res.checks}
        assert checks_by_name["ocf_spec"].passed is True
        assert checks_by_name["residue"].passed is False
        assert rep_res.passed is False

        # Build a clean translated EPUB as baseline
        segs = extract_epub(src_epub)
        for i, s in enumerate(segs):
            s["translated_text"] = (
                "<tag1>Design</tag1> is <tag2>simple</tag2>."
                if "<tag1>" in s["text"]
                else f"Clean English {i}"
            )
        good_out = str(tmp_path / "good.epub")
        reconstruct_epub(src_epub, segs, good_out, target_lang="en")
        assert verify_epub(src_epub, good_out, source_lang="ja", target_lang="en").passed

        # 2) Compressed or displaced `mimetype` fails `ocf_spec`
        bad_mime_out = str(tmp_path / "bad_mime.epub")
        with zipfile.ZipFile(good_out, "r") as zin, zipfile.ZipFile(
            bad_mime_out, "w", compression=zipfile.ZIP_DEFLATED
        ) as zout:
            for name in reversed(zin.namelist()):
                zout.writestr(name, zin.read(name), compress_type=zipfile.ZIP_DEFLATED)
        rep_ocf = verify_epub(src_epub, bad_mime_out, source_lang="ja", target_lang="en")
        assert {c.name: c for c in rep_ocf.checks}["ocf_spec"].passed is False

        # 3) Missing binary image asset fails `assets` (and `spine_parity` manifest check)
        missing_img_out = str(tmp_path / "missing_img.epub")
        with zipfile.ZipFile(good_out, "r") as zin, zipfile.ZipFile(
            missing_img_out, "w"
        ) as zout:
            mi = zipfile.ZipInfo("mimetype")
            mi.compress_type = zipfile.ZIP_STORED
            zout.writestr(mi, EPUB_MIMETYPE_BYTES)
            for name in zin.namelist():
                if name in ("mimetype", "EPUB/images/cover.png"):
                    continue
                zout.writestr(name, zin.read(name), compress_type=zipfile.ZIP_DEFLATED)
        rep_asset = verify_epub(
            src_epub, missing_img_out, source_lang="ja", target_lang="en"
        )
        cmap_asset = {c.name: c for c in rep_asset.checks}
        assert cmap_asset["assets"].passed is False

        # 4) Leaked `|||` delimiter fails `delimiter`
        delim_segs = extract_epub(src_epub)
        for i, s in enumerate(delim_segs):
            s["translated_text"] = f"Clean {i} ||| leaked batch part"
        delim_out = str(tmp_path / "delim.epub")
        reconstruct_epub(src_epub, delim_segs, delim_out, target_lang="en")
        rep_delim = verify_epub(src_epub, delim_out, source_lang="ja", target_lang="en")
        assert {c.name: c for c in rep_delim.checks}["delimiter"].passed is False

    def test_prompt_router_loads_epub_format_skill(self):
        router = PromptRouter()
        prompt = router.build_prompt("ja", "vi", "general", "epub")
        assert "EPUB Inline Tag & E-Book Localization Rules" in prompt
        assert "{SOURCE_LANG}" not in prompt
        assert "{TARGET_LANG}" not in prompt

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

        # Untranslated EN->VI copy must fail residue check (verbatim copy guard)
        untrans_out = str(tmp_path / "untranslated_vi.epub")
        reconstruct_epub(src_epub, [], untrans_out, target_lang="vi")
        rep_untrans = verify_epub(
            src_epub, untrans_out, source_lang="en", target_lang="vi"
        )
        assert {c.name: c for c in rep_untrans.checks}["residue"].passed is False

        segs = extract_epub(src_epub)
        texts = [s["text"] for s in segs]

        # 1) Extensionless Calibre stem `<title>c13</title>` skipped
        assert "c13" not in texts
        # 2) CSS monospace code blocks (`div.class_s6B`, `td.class_s3R-2`) skipped
        assert not any("untouched code block" in t or "ORDER BY bm25" in t for t in texts)
        # 3) HTML `<dc:description>` parsed into clean inner `<p>` and `<li>` slots with `<tag1>`
        assert not any("<div>" in t or "<p>" in t for t in texts)
        assert "<tag1>You open Claude Code.</tag1> It reads your vault." in texts
        assert "A CLAUDE.md constitution." in texts
        # 4) All 11 inline `<span class="class_s21U">` badges preserved (`tag1`..`tag11`)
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
