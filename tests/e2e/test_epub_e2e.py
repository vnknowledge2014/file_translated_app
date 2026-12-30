"""End-to-end tests for EPUB translation via Orchestrator, CLI, XLIFF round-trip, and `verify_epub`."""

from __future__ import annotations

import hashlib
import json
import os
import re
import zipfile

import pytest
from infitrans.cli import cli
from infitrans.engine.orchestrator import Orchestrator
from infitrans.engine.reconstructor.epub import EPUB_MIMETYPE_BYTES
from infitrans.engine.translator import Translator
from infitrans.engine.verify import verify_epub
from infitrans.ollama.model_manager import ModelManager

E2E_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82"
)
E2E_FONT_BYTES = b"wOF2\x00\x01\x00\x00" + b"\x42" * 64


def _translate_preserving_paired_tags(src_segment: str, idx: int) -> str:
    """Synthesize clean target text while keeping balanced `<tagN>...</tagN>` pairs valid."""
    tag_re = re.compile(r"<(tag\d+)>(.*?)</\1>", re.DOTALL)
    out_parts: list[str] = []
    pos = 0
    for m in tag_re.finditer(src_segment):
        if m.start() > pos:
            out_parts.append("Bản dịch đoạn văn ")
        tname, inner = m.group(1), m.group(2)
        if not inner.strip():
            out_parts.append(f"<{tname}></{tname}>")
        else:
            out_parts.append(f"<{tname}>cụm từ nhấn mạnh {idx}</{tname}>")
        pos = m.end()
    if pos == 0:
        return f"Bản dịch tiếng Việt hoàn chỉnh số {idx} ({abs(hash(src_segment)) % 997})"
    if pos < len(src_segment):
        out_parts.append(f" phần kết {idx}.")
    return "".join(out_parts)


def _create_rich_epub3(path: str) -> str:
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
    <dc:identifier id="pub-id">urn:uuid:aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee</dc:identifier>
    <dc:title>クラウド基盤アーキテクチャ実践</dc:title>
    <dc:description>分散システムの設計と運用を解説する実践ガイド。</dc:description>
    <dc:language>ja</dc:language>
  </metadata>
  <manifest>
    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
    <item id="style" href="styles/book.css" media-type="text/css"/>
    <item id="cover" href="images/cover.png" media-type="image/png" properties="cover-image"/>
    <item id="font1" href="fonts/body.woff2" media-type="font/woff2"/>
    <item id="ch1" href="text/ch1.xhtml" media-type="application/xhtml+xml"/>
    <item id="ch2" href="text/ch2.xhtml" media-type="application/xhtml+xml"/>
  </manifest>
  <spine page-progression-direction="rtl">
    <itemref idref="ch1"/>
    <itemref idref="ch2"/>
  </spine>
</package>"""
    nav = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="ja" dir="rtl">
<head><title>目次</title></head>
<body>
  <nav epub:type="toc">
    <h1>目次</h1>
    <ol>
      <li>
        <a href="text/ch1.xhtml">第1章 設計の基礎</a>
        <ol>
          <li><a href="text/ch1.xhtml#sec1">1.1 可用性と耐障害性</a></li>
        </ol>
      </li>
      <li><a href="text/ch2.xhtml">第2章 運用監視</a></li>
    </ol>
  </nav>
</body>
</html>"""
    css = "html, body { -epub-writing-mode: vertical-rl; writing-mode: vertical-rl; }\n"
    ch1 = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="ja" dir="rtl">
<head><title>ch1.xhtml</title></head>
<body>
  <section epub:type="chapter">
    <h1>第1章 設計の基礎</h1>
    <p><a id="p1"/>システムでは<ruby>冗長構成<rt>じょうちょうこうせい</rt></ruby>と<strong>自動復旧</strong>が<em>不可欠</em>です<a href="notes.xhtml#n1"><sup>[1]</sup></a>。</p>
    <h2 id="sec1">1.1 可用性と耐障害性</h2>
    <p>1行目の説明です。<br/>2行目の説明です。</p>
    <h3>まとめ</h3>
    <pre><code>kubectl apply -f cluster-日本語そのまま.yaml</code></pre>
  </section>
</body>
</html>"""
    ch2 = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" lang="ja">
<head><title>第2章 運用監視</title></head>
<body>
  <h1>第2章 運用監視</h1>
  <p>メトリクス収集により異常を早期に検知します。</p>
  <h3>まとめ</h3>
</body>
</html>"""
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        mi = zipfile.ZipInfo("mimetype")
        mi.compress_type = zipfile.ZIP_STORED
        mi.extra = b""
        zf.writestr(mi, EPUB_MIMETYPE_BYTES)
        zf.writestr("META-INF/container.xml", container)
        zf.writestr("EPUB/package.opf", opf)
        zf.writestr("EPUB/nav.xhtml", nav)
        zf.writestr("EPUB/styles/book.css", css)
        zf.writestr("EPUB/images/cover.png", E2E_PNG_BYTES)
        zf.writestr("EPUB/fonts/body.woff2", E2E_FONT_BYTES)
        zf.writestr("EPUB/text/ch1.xhtml", ch1)
        zf.writestr("EPUB/text/ch2.xhtml", ch2)
    return path


class TestEpubEndToEnd:
    @pytest.mark.asyncio
    async def test_orchestrator_epub_full_pipeline_and_verification(
        self, mock_llm_translate, tmp_path
    ):
        # Upgrade fake_generate on the mock client to preserve multi-tag <tag1>..<tag2> pairs cleanly
        fake_client = mock_llm_translate["client"]

        async def _tag_safe_generate(prompt: str, **kwargs):
            system = kwargs.get("system", "")
            if "TERMINOLOGY LOCK TASK" in system:
                return '{"document_brief": "Cloud architecture guide", "auto_glossary": []}'
            if "JSON" in system and "|||" not in prompt:
                return '{"domain": "it_software", "style": "technical"}'
            if "|||" in prompt:
                parts = prompt.split("|||")
                return "|||".join(
                    _translate_preserving_paired_tags(p, i)
                    for i, p in enumerate(parts)
                )
            return _translate_preserving_paired_tags(prompt, 0)

        fake_client.generate.side_effect = _tag_safe_generate

        src_epub = _create_rich_epub3(str(tmp_path / "cloud_guide.epub"))
        out_epub = str(tmp_path / "cloud_guide_vi.epub")

        mm = ModelManager(fake_client)
        translator = Translator(client=fake_client, model="gemma4:12b", max_concurrent=2)
        orch = Orchestrator(model_manager=mm, translator=translator, model="gemma4:12b")

        result = await orch.translate_file(
            file_path=src_epub,
            file_type="epub",
            job_id="e2e-epub-001",
            output_path=out_epub,
            domain_code="it",
            export_xliff_flag=True,
            xliff_version="2.1",
            source_lang="ja",
            target_lang="vi",
        )

        assert result["status"] == "completed", result
        assert os.path.isfile(out_epub)
        assert result.get("xliff_path") and os.path.isfile(result["xliff_path"])
        assert result["verify"] is not None
        assert result["verify"]["passed"] is True
        assert result["verify"]["score"] == 1.0

        with zipfile.ZipFile(out_epub, "r") as zf:
            assert zf.namelist()[0] == "mimetype"
            assert zf.getinfo("mimetype").compress_type == zipfile.ZIP_STORED
            assert (
                hashlib.sha256(zf.read("EPUB/images/cover.png")).digest()
                == hashlib.sha256(E2E_PNG_BYTES).digest()
            )
            assert (
                hashlib.sha256(zf.read("EPUB/fonts/body.woff2")).digest()
                == hashlib.sha256(E2E_FONT_BYTES).digest()
            )
            css_out = zf.read("EPUB/styles/book.css").decode("utf-8")
            assert "vertical-rl" not in css_out
            assert "writing-mode: horizontal-tb" in css_out
            ch1_out = zf.read("EPUB/text/ch1.xhtml").decode("utf-8")
            assert "じょうちょうこうせい" not in ch1_out
            assert "cluster-日本語そのまま.yaml" in ch1_out

    def test_cli_epub_translate_export_and_import_xliff_roundtrip(
        self, cli_runner, mock_llm_translate, tmp_path
    ):
        fake_client = mock_llm_translate["client"]

        async def _tag_safe_generate(prompt: str, **kwargs):
            system = kwargs.get("system", "")
            if "TERMINOLOGY LOCK TASK" in system:
                return '{"document_brief": "Book", "auto_glossary": []}'
            if "|||" in prompt:
                parts = prompt.split("|||")
                return "|||".join(
                    _translate_preserving_paired_tags(p, i)
                    for i, p in enumerate(parts)
                )
            return _translate_preserving_paired_tags(prompt, 0)

        fake_client.generate.side_effect = _tag_safe_generate

        src_epub = _create_rich_epub3(str(tmp_path / "cli_book.epub"))
        out_dir_1 = tmp_path / "out1"
        res1 = cli_runner.invoke(
            cli,
            [
                "translate",
                "-f",
                src_epub,
                "-s",
                "ja",
                "-t",
                "vi",
                "-o",
                str(out_dir_1),
                "--export-xliff",
                "--xliff-version",
                "2.1",
                "--json",
            ],
        )
        assert res1.exit_code == 0, res1.output
        payload1 = json.loads(res1.output)
        assert payload1["status"] == "completed"
        assert payload1["verify"]["passed"] is True
        xlf_path = payload1["xliff_path"]
        assert os.path.isfile(xlf_path)

        # Modify a translation in the exported XLIFF and re-import via `--import-xliff`
        with open(xlf_path, "r", encoding="utf-8") as fh:
            xlf_content = fh.read()
        edited_xlf = str(tmp_path / "edited.xlf")
        with open(edited_xlf, "w", encoding="utf-8") as fh:
            fh.write(xlf_content)

        out_dir_2 = tmp_path / "out2"
        res2 = cli_runner.invoke(
            cli,
            [
                "translate",
                "-f",
                src_epub,
                "-s",
                "ja",
                "-t",
                "vi",
                "-o",
                str(out_dir_2),
                "--import-xliff",
                edited_xlf,
                "--json",
            ],
        )
        assert res2.exit_code == 0, res2.output
        payload2 = json.loads(res2.output)
        assert payload2["status"] == "completed"
        assert payload2["verify"]["passed"] is True

        rep = verify_epub(
            src_epub, payload2["output_path"], source_lang="ja", target_lang="vi"
        )
        assert rep.passed is True
        assert rep.score == 1.0
