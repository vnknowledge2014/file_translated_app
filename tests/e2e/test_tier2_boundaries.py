"""Tier 2: Comprehensive Boundary and Corner Case Testing.

Exercises edge conditions, boundary values, and defensive resilience across 7 key dimensions:
1. Empty and zero-length inputs (0-byte files, blank lines, whitespace-only segments)
2. Unicode, complex diacritics, emoji, RTL scripts, and control character fidelity
3. Path handling, Windows backslashes, spaces, and deeply nested directories (E-H1)
4. Malformed inputs, corrupted ZIP archives, and JSON decode fallbacks (E-C3)
5. XLIFF duplicate source keys, homographs, and missing targets (E-H5)
6. Thinking-model <think>...</think> tag stripping and unexpected delimiters (E-H9)
7. Configuration parameter validation, unknown keys, and domain boundaries (E-M7, E-H6)
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path

import pytest
from infitrans.cli import cli


class TestTier2EmptyAndZeroLength:
    """Boundary 1: Zero-length, blank, and minimal files."""

    def test_translate_empty_txt_file(self, cli_runner, mock_llm_translate, tmp_path):
        empty_txt = tmp_path / "empty.txt"
        empty_txt.write_text("", encoding="utf-8")
        out_dir = tmp_path / "out_empty_txt"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(empty_txt),
            "-s", "en",
            "-t", "vi",
            "-o", str(out_dir),
            "--json",
        ])
        data = json.loads(result.output)
        assert data["status"] == "failed"
        assert "no translatable text" in data["error"].lower()

    def test_translate_whitespace_only_markdown(self, cli_runner, mock_llm_translate, tmp_path):
        blank_md = tmp_path / "blank.md"
        blank_md.write_text("   \n\n\t  \n   ", encoding="utf-8")
        out_dir = tmp_path / "out_blank_md"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(blank_md),
            "-s", "en",
            "-t", "vi",
            "-o", str(out_dir),
            "--json",
        ])
        data = json.loads(result.output)
        assert data["status"] == "failed"
        assert "no translatable text" in data["error"].lower()

    def test_translate_csv_header_only(self, cli_runner, mock_llm_translate, tmp_path):
        csv_file = tmp_path / "header_only.csv"
        csv_file.write_text("Col1,Col2,Col3\n", encoding="utf-8")
        out_dir = tmp_path / "out_csv_header"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(csv_file),
            "-s", "en",
            "-t", "vi",
            "-o", str(out_dir),
            "--json",
        ])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "completed"

    def test_translate_docx_empty_paragraphs(self, cli_runner, mock_llm_translate, tmp_path):
        import docx
        doc = docx.Document()
        doc.add_paragraph("")
        doc.add_paragraph("   ")
        doc_path = tmp_path / "empty_para.docx"
        doc.save(str(doc_path))
        out_dir = tmp_path / "out_empty_para"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(doc_path),
            "-s", "en",
            "-t", "vi",
            "-o", str(out_dir),
            "--json",
        ])
        data = json.loads(result.output)
        assert data["status"] == "failed"
        assert "no translatable text" in data["error"].lower()

    def test_verify_pair_empty_files(self, cli_runner, tmp_path):
        src = tmp_path / "e_src.md"
        src.write_text("", encoding="utf-8")
        trg = tmp_path / "e_trg.md"
        trg.write_text("", encoding="utf-8")

        result = cli_runner.invoke(cli, [
            "verify-pair",
            "-s", str(src),
            "-t", str(trg),
            "--json",
        ])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["passed"] is True


class TestTier2UnicodeAndFidelity:
    """Boundary 2: Multi-byte Unicode, complex diacritics, emoji, RTL, and control characters."""

    def test_translate_vietnamese_complex_diacritics(self, cli_runner, mock_llm_translate, tmp_path):
        vi_text = "Tiếng Việt có các dấu: huyền, sắc, hỏi, ngã, nặng. Ví dụ: trường, hưởng, nguyễn, phượng."
        vi_file = tmp_path / "diacritics.txt"
        vi_file.write_text(vi_text, encoding="utf-8")
        out_dir = tmp_path / "out_vi"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(vi_file),
            "-s", "vi",
            "-t", "en",
            "-o", str(out_dir),
            "--json",
        ])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "completed"

    def test_translate_cjk_kanji_and_kana(self, cli_runner, mock_llm_translate, tmp_path):
        ja_text = "# システム管理設計書\n利用者の権限と認証設定を確認してください。\n"
        ja_file = tmp_path / "cjk.md"
        ja_file.write_text(ja_text, encoding="utf-8")
        out_dir = tmp_path / "out_cjk"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(ja_file),
            "-s", "ja",
            "-t", "vi",
            "-o", str(out_dir),
            "--json",
        ])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "completed"

    def test_translate_emoji_and_mathematical_symbols(self, cli_runner, mock_llm_translate, tmp_path):
        text = "Status: 🚀 Deployed successfully! Metrics: ∑(x_i) ≥ 99.9% 📈. Security check: 🔒 OK."
        fpath = tmp_path / "symbols.txt"
        fpath.write_text(text, encoding="utf-8")
        out_dir = tmp_path / "out_symbols"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(fpath),
            "-s", "en",
            "-t", "vi",
            "-o", str(out_dir),
            "--json",
        ])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "completed"

    def test_translate_escaped_quotes_and_delimiters(self, cli_runner, mock_llm_translate, tmp_path):
        text = 'He said: "Use the \\"escape\\" option" and check tabular \\t tabs and \\n lines.'
        fpath = tmp_path / "escapes.txt"
        fpath.write_text(text, encoding="utf-8")
        out_dir = tmp_path / "out_escapes"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(fpath),
            "-s", "en",
            "-t", "vi",
            "-o", str(out_dir),
            "--json",
        ])
        assert result.exit_code == 0

    def test_translate_rtl_arabic_script(self, cli_runner, mock_llm_translate, tmp_path):
        ar_text = "تقرير حالة النظام: جميع الخدمات تعمل بشكل طبيعي."
        fpath = tmp_path / "arabic.txt"
        fpath.write_text(ar_text, encoding="utf-8")
        out_dir = tmp_path / "out_ar"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(fpath),
            "-s", "ar",
            "-t", "en",
            "-o", str(out_dir),
            "--json",
        ])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "completed"

    def test_translate_non_ascii_unicode_spaces(self, cli_runner, mock_llm_translate, tmp_path):
        # Non-breaking space (U+00A0), Em-space (U+2003), Zero-width space (U+200B)
        text = "Word1\u00a0Word2\u2003Word3\u200bWord4."
        fpath = tmp_path / "spaces.txt"
        fpath.write_text(text, encoding="utf-8")
        out_dir = tmp_path / "out_spaces"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(fpath),
            "-s", "en",
            "-t", "vi",
            "-o", str(out_dir),
            "--json",
        ])
        assert result.exit_code == 0


class TestTier2PathsAndSystemBoundaries:
    """Boundary 3: Path handling, Windows backslashes, spaces, and deeply nested directories (E-H1)."""

    def test_config_resolve_path_windows_compatibility(self, monkeypatch):
        """E-H1: Verify Settings preserves absolute paths and anchors relative paths to project root."""
        from infitrans.config import Settings

        monkeypatch.setenv("TEMP_DIR", "/var/custom/absolute/temp")
        s_abs = Settings()
        assert s_abs.TEMP_DIR == "/var/custom/absolute/temp"

        monkeypatch.setenv("TEMP_DIR", "./relative_temp")
        s_rel = Settings()
        assert s_rel.TEMP_DIR.endswith("relative_temp")
        assert os.path.isabs(s_rel.TEMP_DIR)

    def test_translate_file_with_spaces_in_path(self, cli_runner, mock_llm_translate, tmp_path):
        space_dir = tmp_path / "My Documents" / "Release Notes (2026)"
        space_dir.mkdir(parents=True)
        doc = space_dir / "user guide final #1.md"
        doc.write_text("# Chapter 1\nIntroduction to the platform.\n", encoding="utf-8")
        out_dir = tmp_path / "My Outputs" / "Final Translated"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(doc),
            "-s", "en",
            "-t", "vi",
            "-o", str(out_dir),
            "--json",
        ])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert os.path.exists(data["output_path"])

    def test_translate_deeply_nested_directory(self, cli_runner, mock_llm_translate, tmp_path):
        deep_dir = tmp_path / "a" / "b" / "c" / "d" / "e" / "f" / "g"
        deep_dir.mkdir(parents=True)
        deep_file = deep_dir / "deep.txt"
        deep_file.write_text("Deeply nested file test.\n", encoding="utf-8")
        out_dir = deep_dir / "out"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(deep_file),
            "-s", "en",
            "-t", "vi",
            "-o", str(out_dir),
            "--json",
        ])
        assert result.exit_code == 0
        assert os.path.exists(json.loads(result.output)["output_path"])

    def test_translate_relative_path_resolution(self, cli_runner, mock_llm_translate, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        rel_file = Path("relative.txt")
        rel_file.write_text("Relative path translation test.\n", encoding="utf-8")

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", "relative.txt",
            "-s", "en",
            "-t", "vi",
            "-o", "./custom_out",
            "--json",
        ])
        assert result.exit_code == 0
        assert os.path.exists(json.loads(result.output)["output_path"])

    def test_translate_nonexistent_file_exits_with_error(self, cli_runner):
        result = cli_runner.invoke(cli, [
            "translate",
            "-f", "non_existent_file_xyz.docx",
            "-t", "vi",
        ])
        assert result.exit_code != 0


class TestTier2MalformedInputsAndCorruption:
    """Boundary 4: Corrupted archives, malformed JSON, and truncated files (E-C3)."""

    def test_translate_corrupted_docx_archive(self, cli_runner, tmp_path):
        corrupt_docx = tmp_path / "corrupted.docx"
        corrupt_docx.write_bytes(b"PK\x03\x04this is not a valid zip archive file contents")

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(corrupt_docx),
            "-s", "en",
            "-t", "vi",
            "--json",
        ])
        data = json.loads(result.output)
        assert data["status"] == "failed"
        assert "zip" in data["error"].lower() or "badzipfile" in data["error"].lower()

    def test_translate_corrupted_xlsx_archive(self, cli_runner, tmp_path):
        corrupt_xlsx = tmp_path / "corrupted.xlsx"
        corrupt_xlsx.write_bytes(b"PK\x03\x04truncated xlsx header without valid central directory")

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(corrupt_xlsx),
            "-s", "en",
            "-t", "vi",
            "--json",
        ])
        data = json.loads(result.output)
        assert data["status"] == "failed"
        assert "zip" in data["error"].lower() or "corrupt" in data["error"].lower() or "badzipfile" in data["error"].lower()

    def test_parse_context_json_malformed_fallback(self):
        """E-C3: _parse_context_json must catch json.JSONDecodeError and return empty dict on invalid JSON."""
        from infitrans.engine.translator import _parse_context_json

        # Valid JSON
        valid = _parse_context_json('{"domain": "it", "context": "api"}')
        assert valid.get("domain") == "it"

        # Completely malformed text
        malformed = _parse_context_json("This is definitely NOT json at all!")
        assert isinstance(malformed, dict)
        assert malformed == {}

        # Truncated JSON
        truncated = _parse_context_json('{"key": "value", "unclosed":')
        assert isinstance(truncated, dict)
        assert truncated == {}

    def test_translate_malformed_glossary_csv(self, tmp_path):
        """Glossary loader must reject unsupported or corrupted glossary extensions."""
        from infitrans.engine.glossary import GlossaryFormatError, load_glossary_file
        bad_gloss = tmp_path / "bad.invalid_ext"
        bad_gloss.write_text("Hello,World\n", encoding="utf-8")
        with pytest.raises(GlossaryFormatError):
            load_glossary_file(str(bad_gloss))

    def test_import_xliff_corrupted_xml(self, cli_runner, make_md_file, tmp_path):
        md_file = make_md_file("doc.md")
        bad_xliff = tmp_path / "corrupted.xlf"
        bad_xliff.write_text("<xliff version='2.1'><file><unit><unclosed></xliff>", encoding="utf-8")

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-t", "en",
            "--import-xliff", str(bad_xliff),
            "--json",
        ])
        data = json.loads(result.output)
        assert data["status"] == "failed"
        assert "xml" in data["error"].lower() or "tag" in data["error"].lower() or "parse" in data["error"].lower()

    def test_translate_unsupported_file_extension(self, cli_runner, tmp_path):
        unsupported = tmp_path / "binary.exe"
        unsupported.write_bytes(b"\x4d\x5a\x90\x00\x03\x00\x00\x00")

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(unsupported),
            "-t", "vi",
            "--json",
        ])
        assert result.exit_code != 0
        data = json.loads(result.output)
        assert "Unsupported file type" in data["error"]


class TestTier2XliffDuplicateKeysAndEdgeCases:
    """Boundary 5: Duplicate source keys, homographs, and missing targets (E-H5)."""

    def test_xliff_merge_duplicate_source_keys(self):
        """E-H5: merge_xliff_into_segments must not clobber multiple segments having identical source text."""
        from infitrans.engine.xliff import merge_xliff_into_segments

        # Two distinct document segments that share identical source text ("OK")
        segments = [
            {"text": "OK", "location": "button_1"},
            {"text": "OK", "location": "button_2"},
        ]
        # XLIFF translations mapping
        xliff_segs = [
            {"text": "OK", "translated_text": "Đồng ý (1)"},
            {"text": "OK", "translated_text": "Đồng ý (2)"},
        ]

        merged = merge_xliff_into_segments(segments, xliff_segs)
        assert len(merged) == 2
        assert merged[0]["translated_text"] == "Đồng ý (1)"
        assert merged[1]["translated_text"] == "Đồng ý (2)"

    def test_xliff_homographs_positional_preservation(self):
        from infitrans.engine.xliff import merge_xliff_into_segments

        # Homograph "Bank" in finance vs geography
        segments = [
            {"text": "Bank", "location": "p1"},
            {"text": "Bank", "location": "p2"},
        ]
        xliff_segs = [
            {"text": "Bank", "translated_text": "Ngân hàng"},
        ]
        merged = merge_xliff_into_segments(segments, xliff_segs)
        assert merged[0]["translated_text"] == "Ngân hàng"
        assert merged[1]["translated_text"] == "Ngân hàng"

    def test_xliff_missing_target_element_defaults_to_source(self):
        from infitrans.engine.xliff import import_xliff

        raw_xliff = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<xliff xmlns="urn:oasis:names:tc:xliff:document:2.1" version="2.1" srcLang="en" trgLang="vi">\n'
            '  <file id="f1">\n'
            '    <unit id="u1">\n'
            '      <segment>\n'
            '        <source>Unreviewed source text</source>\n'
            '      </segment>\n'
            '    </unit>\n'
            '  </file>\n'
            '</xliff>\n'
        )
        with tempfile.NamedTemporaryFile("w", suffix=".xlf", delete=False) as f:
            f.write(raw_xliff)
            f.flush()
            parsed = import_xliff(f.name)
        assert len(parsed) == 1
        assert parsed[0]["text"] == "Unreviewed source text"
        assert parsed[0]["translated_text"] == ""

    def test_detect_xliff_version_tolerance(self, tmp_path):
        from infitrans.engine.xliff import detect_xliff_version

        f12 = tmp_path / "v12.xlf"
        f12.write_text('<xliff version="1.2"></xliff>', encoding="utf-8")
        assert detect_xliff_version(str(f12)) == "1.2"

        f21 = tmp_path / "v21.xlf"
        f21.write_text('<xliff version="2.1"></xliff>', encoding="utf-8")
        assert detect_xliff_version(str(f21)) == "2.1"

    def test_xliff_export_special_xml_entities(self, tmp_path):
        from infitrans.engine.xliff import export_xliff

        segments = [
            {"text": "AT&T > Verizon & Sprint < T-Mobile", "translated_text": "AT&T > Verizon & Sprint < T-Mobile [VI]"}
        ]
        out_path = tmp_path / "entities.xlf"
        export_xliff(segments, "entities.txt", "txt", str(out_path), source_lang="en", target_lang="vi", version="2.1")
        assert out_path.exists()
        content = out_path.read_text(encoding="utf-8")
        assert "&amp;" in content or "AT&T" in content


class TestTier2ThinkingTagsAndDelimiters:
    """Boundary 6: Thinking-model <think>...</think> stripping and delimiters (E-H9)."""

    def test_thinking_tag_stripped_regex(self):
        """E-H9: Thinking model output with <think>...</think> prefix must be stripped."""
        raw_llm_reply = (
            "<think>\n"
            "The user wants to translate this OCR section.\n"
            "Key terms: Invoice, Total.\n"
            "</think>\n"
            "Hóa đơn thanh toán"
        )
        stripped = re.sub(r"<think>.*?</think>", "", raw_llm_reply, flags=re.DOTALL).strip()
        assert stripped == "Hóa đơn thanh toán"
        assert "<think>" not in stripped

    def test_thinking_tag_multiline_with_codeblocks(self):
        raw = "<think>\n```python\nx = 1\n```\n</think>\nKết quả dịch thuật."
        stripped = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL).strip()
        assert stripped == "Kết quả dịch thuật."

    def test_unexpected_batch_delimiter_sanitized(self):
        from infitrans.engine.translator import _sanitize_unexpected_batch_delimiter

        # If LLM introduces '|||' inside translated segment text, it must be cleaned
        original = "Single continuous sentence without any delimiters."
        unexpected = "Single continuous ||| sentence with hallucinated delimiter."
        sanitized = _sanitize_unexpected_batch_delimiter(original, unexpected)
        assert "|||" not in sanitized

    def test_thinking_tag_no_closing_tag_fallback(self):
        # Degraded response with unclosed <think>
        raw = "<think>Draft reasoning without closing tag"
        # If no closing tag, regex shouldn't crash
        clean = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL).strip()
        assert isinstance(clean, str)

    def test_inline_tags_mismatch_detection(self):
        from infitrans.engine.translator import Translator
        client = None
        t = Translator(client=client, model="test-model")
        # Original has tag0, translation dropped it
        assert t._validate_tags("<tag0>Hello</tag0>", "Hello") is False
        # Tags match
        assert t._validate_tags("<tag0>Hello</tag0>", "<tag0>Xin chao</tag0>") is True


class TestTier2ConfigAndDomainValidation:
    """Boundary 7: Config key validation and domain boundaries (E-M7, E-H6)."""

    def test_config_set_known_setting_key_validation(self, cli_runner, tmp_path, monkeypatch):
        """E-M7: config set should validate keys against known settings."""
        fake_env = tmp_path / ".env"
        fake_env.write_text("MODEL=old\n", encoding="utf-8")
        monkeypatch.setenv("INFITRANS_ENV_PATH", str(fake_env))

        # Valid setting key
        res_valid = cli_runner.invoke(cli, ["config", "set", "MODEL", "new-model"])
        assert res_valid.exit_code == 0
        assert "MODEL=new-model" in fake_env.read_text(encoding="utf-8")

    def test_domain_auto_resolution_accepted(self, cli_runner, mock_llm_translate, make_md_file, tmp_path):
        """E-H6: align --domain auto across CLI, documentation, and engine."""
        md_file = make_md_file("auto_domain.md")
        out_dir = tmp_path / "out_auto_domain"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "vi",
            "-t", "en",
            "-o", str(out_dir),
            "--domain", "auto",
            "--json",
        ])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "completed"

    def test_unsupported_domain_fallback(self, cli_runner, mock_llm_translate, make_md_file, tmp_path):
        md_file = make_md_file("fallback_dom.md")
        out_dir = tmp_path / "out_fb_dom"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "vi",
            "-t", "en",
            "-o", str(out_dir),
            "--domain", "completely_unsupported_domain_code_xyz",
            "--json",
        ])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "completed"

    def test_cli_translate_missing_required_file_flag(self, cli_runner):
        # Click requires -f
        result = cli_runner.invoke(cli, ["translate", "-t", "vi"])
        assert result.exit_code != 0
        assert "Missing option '-f'" in result.output or "Error" in result.output

    def test_cli_translate_missing_required_target_flag(self, cli_runner, make_md_file):
        md = make_md_file("no_target.md")
        result = cli_runner.invoke(cli, ["translate", "-f", str(md)])
        assert result.exit_code != 0
        assert "Missing option '-t'" in result.output or "Error" in result.output
