"""Tier 1: Comprehensive Feature Coverage for Core CLI Translation.

Exercises the primary behavior (happy paths) for all core CLI capabilities:
- Document formats (md, txt, csv, docx, xlsx, pptx)
- XLIFF export and versioning (1.2 and 2.1)
- XLIFF import and document reconstruction
- Incremental translation and section-hash sidecars
- Oversized tool output spilling with SpillPointer
- Multiformat glossary injection (csv, tsv, json, xlsx)
- Domain specialization (auto, general, it, it_software, legal, medical, finance, marketing)
"""

from __future__ import annotations

import json
import os
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
from infitrans.cli import cli


class TestTier1DocumentFormats:
    """Feature 1: Multi-format document translation through opaque CLI execution."""

    def test_cli_translate_markdown_success(self, cli_runner, mock_llm_translate, make_md_file, tmp_path):
        md_file = make_md_file("guide.md")
        out_dir = tmp_path / "out"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "vi",
            "-t", "en",
            "-o", str(out_dir),
            "--json",
        ])

        assert result.exit_code == 0, f"CLI failed: {result.output}"
        data = json.loads(result.output)
        assert data["status"] == "completed"
        assert data["segments_count"] > 0
        assert os.path.exists(data["output_path"])
        assert data["output_path"].endswith("guide_en.md")

        out_content = Path(data["output_path"]).read_text(encoding="utf-8")
        assert "Valid English translation" in out_content

    def test_cli_translate_plaintext_success(self, cli_runner, mock_llm_translate, make_txt_file, tmp_path):
        txt_file = make_txt_file("memo.txt")
        out_dir = tmp_path / "out_txt"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(txt_file),
            "-s", "vi",
            "-t", "en",
            "-o", str(out_dir),
            "--json",
        ])

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "completed"
        assert os.path.exists(data["output_path"])
        assert "Valid English translation" in Path(data["output_path"]).read_text(encoding="utf-8")

    def test_cli_translate_csv_success(self, cli_runner, mock_llm_translate, make_csv_file, tmp_path):
        csv_file = make_csv_file("inventory.csv")
        out_dir = tmp_path / "out_csv"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(csv_file),
            "-s", "vi",
            "-t", "en",
            "-o", str(out_dir),
            "--json",
        ])

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "completed"
        assert os.path.exists(data["output_path"])
        content = Path(data["output_path"]).read_text(encoding="utf-8")
        assert "Valid English translation" in content

    def test_cli_translate_docx_success(self, cli_runner, mock_llm_translate, make_docx_file, tmp_path):
        docx_file = make_docx_file("contract.docx")
        out_dir = tmp_path / "out_docx"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(docx_file),
            "-s", "vi",
            "-t", "en",
            "-o", str(out_dir),
            "--json",
        ])

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "completed"
        out_path = data["output_path"]
        assert os.path.exists(out_path)

        # Validate that the output DOCX is a valid OOXML zip package
        with zipfile.ZipFile(out_path, "r") as z:
            namelist = z.namelist()
            assert "word/document.xml" in namelist
            assert "[Content_Types].xml" in namelist

    def test_cli_translate_xlsx_success(self, cli_runner, mock_llm_translate, make_xlsx_file, tmp_path):
        xlsx_file = make_xlsx_file("sheet.xlsx")
        out_dir = tmp_path / "out_xlsx"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(xlsx_file),
            "-s", "vi",
            "-t", "en",
            "-o", str(out_dir),
            "--json",
        ])

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "completed"
        out_path = data["output_path"]
        assert os.path.exists(out_path)

        with zipfile.ZipFile(out_path, "r") as z:
            namelist = z.namelist()
            assert "xl/workbook.xml" in namelist
            assert "[Content_Types].xml" in namelist

    def test_cli_translate_pptx_success(self, cli_runner, mock_llm_translate, make_pptx_file, tmp_path):
        pptx_file = make_pptx_file("slides.pptx")
        out_dir = tmp_path / "out_pptx"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(pptx_file),
            "-s", "vi",
            "-t", "en",
            "-o", str(out_dir),
            "--json",
        ])

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "completed"
        out_path = data["output_path"]
        assert os.path.exists(out_path)

        with zipfile.ZipFile(out_path, "r") as z:
            namelist = z.namelist()
            assert "ppt/presentation.xml" in namelist


class TestTier1XliffExportAndVersions:
    """Feature 2: XLIFF export and versioning compliance (OASIS 1.2 and 2.1)."""

    def test_cli_translate_export_xliff_default_flag(self, cli_runner, mock_llm_translate, make_md_file, tmp_path):
        md_file = make_md_file("spec.md")
        out_dir = tmp_path / "out_xliff"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "vi",
            "-t", "en",
            "-o", str(out_dir),
            "--export-xliff",
            "--json",
        ])

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert "xliff_path" in data
        assert data["xliff_path"] is not None
        assert os.path.exists(data["xliff_path"])

    def test_cli_translate_export_xliff_v12(self, cli_runner, mock_llm_translate, make_md_file, tmp_path):
        md_file = make_md_file("spec12.md")
        out_dir = tmp_path / "out_xlf12"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "vi",
            "-t", "en",
            "-o", str(out_dir),
            "--export-xliff",
            "--xliff-version", "1.2",
            "--json",
        ])

        assert result.exit_code == 0
        data = json.loads(result.output)
        xliff_path = data["xliff_path"]
        root = ET.parse(xliff_path).getroot()
        assert root.attrib.get("version") == "1.2"

    def test_cli_translate_export_xliff_v21(self, cli_runner, mock_llm_translate, make_md_file, tmp_path):
        md_file = make_md_file("spec21.md")
        out_dir = tmp_path / "out_xlf21"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "vi",
            "-t", "en",
            "-o", str(out_dir),
            "--export-xliff",
            "--xliff-version", "2.1",
            "--json",
        ])

        assert result.exit_code == 0
        data = json.loads(result.output)
        xliff_path = data["xliff_path"]
        root = ET.parse(xliff_path).getroot()
        assert root.attrib.get("version") == "2.1"

    def test_cli_translate_no_translate_mode(self, cli_runner, mock_llm_translate, make_md_file, tmp_path):
        md_file = make_md_file("blank.md")
        out_dir = tmp_path / "out_blank"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "vi",
            "-t", "en",
            "-o", str(out_dir),
            "--export-xliff",
            "--no-translate",
            "--json",
        ])

        assert result.exit_code == 0
        # When --no-translate is set, LLM generation must not be called
        assert len(mock_llm_translate["calls"]) == 0
        data = json.loads(result.output)
        assert os.path.exists(data["xliff_path"])

    def test_cli_translate_xliff_xml_units_populated(self, cli_runner, mock_llm_translate, make_md_file, tmp_path):
        md_file = make_md_file("units.md")
        out_dir = tmp_path / "out_units"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "vi",
            "-t", "en",
            "-o", str(out_dir),
            "--export-xliff",
            "--xliff-version", "2.1",
            "--json",
        ])

        assert result.exit_code == 0
        xliff_path = json.loads(result.output)["xliff_path"]
        root = ET.parse(xliff_path).getroot()
        units = root.findall(".//{urn:oasis:names:tc:xliff:document:2.1}unit")
        assert len(units) > 0
        for unit in units:
            src = unit.find(".//{urn:oasis:names:tc:xliff:document:2.1}source")
            trg = unit.find(".//{urn:oasis:names:tc:xliff:document:2.1}target")
            assert src is not None and src.text
            assert trg is not None and trg.text

    def test_cli_translate_xliff_language_attributes(self, cli_runner, mock_llm_translate, make_md_file, tmp_path):
        md_file = make_md_file("lang_attr.md")
        out_dir = tmp_path / "out_lang_attr"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "ja",
            "-t", "de",
            "-o", str(out_dir),
            "--export-xliff",
            "--xliff-version", "2.1",
            "--json",
        ])

        assert result.exit_code == 0
        xliff_path = json.loads(result.output)["xliff_path"]
        root = ET.parse(xliff_path).getroot()
        assert root.attrib.get("srcLang") == "ja"
        assert root.attrib.get("trgLang") == "de"


class TestTier1XliffImportReconstruction:
    """Feature 3: XLIFF import and document reconstruction without calling LLM."""

    def test_cli_translate_import_xliff_reconstruction_md(self, cli_runner, mock_llm_translate, make_md_file, tmp_path):
        md_file = make_md_file("orig.md")
        out_dir = tmp_path / "out_imp"

        # Step 1: Export blank XLIFF
        res_exp = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "vi",
            "-t", "en",
            "-o", str(out_dir),
            "--export-xliff",
            "--xliff-version", "2.1",
            "--no-translate",
            "--json",
        ])
        assert res_exp.exit_code == 0
        xliff_path = json.loads(res_exp.output)["xliff_path"]

        # Step 2: Simulate human post-editing of XLIFF targets
        tree = ET.parse(xliff_path)
        ns = {"x": "urn:oasis:names:tc:xliff:document:2.1"}
        for target in tree.getroot().findall(".//x:target", ns):
            target.text = "HUMAN_APPROVED_TRANSLATION"
        tree.write(xliff_path, encoding="utf-8", xml_declaration=True)

        # Step 3: Import reviewed XLIFF
        mock_llm_translate["calls"].clear()
        res_imp = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-t", "en",
            "-o", str(out_dir),
            "--import-xliff", str(xliff_path),
            "--json",
        ])

        assert res_imp.exit_code == 0
        # Reconstruct must skip LLM entirely
        assert len(mock_llm_translate["calls"]) == 0
        data = json.loads(res_imp.output)
        reconstructed = Path(data["output_path"]).read_text(encoding="utf-8")
        assert "HUMAN_APPROVED_TRANSLATION" in reconstructed

    def test_cli_translate_import_xliff_target_detection(self, cli_runner, mock_llm_translate, make_md_file, tmp_path):
        md_file = make_md_file("detect_trg.md")
        out_dir = tmp_path / "out_det"

        # Export with target "fr"
        res_exp = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "vi",
            "-t", "fr",
            "-o", str(out_dir),
            "--export-xliff",
            "--no-translate",
            "--json",
        ])
        xliff_path = json.loads(res_exp.output)["xliff_path"]

        # Import without -t option specified (or dummy)
        res_imp = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-t", "auto",
            "-o", str(out_dir),
            "--import-xliff", str(xliff_path),
            "--json",
        ])
        assert res_imp.exit_code == 0
        data = json.loads(res_imp.output)
        assert data["output_path"].endswith("_fr.md")

    def test_cli_translate_import_xliff_docx(self, cli_runner, mock_llm_translate, make_docx_file, tmp_path):
        docx_file = make_docx_file("orig.docx")
        out_dir = tmp_path / "out_docx_imp"

        res_exp = cli_runner.invoke(cli, [
            "translate",
            "-f", str(docx_file),
            "-s", "vi",
            "-t", "en",
            "-o", str(out_dir),
            "--export-xliff",
            "--no-translate",
            "--json",
        ])
        assert res_exp.exit_code == 0
        xliff_path = json.loads(res_exp.output)["xliff_path"]

        res_imp = cli_runner.invoke(cli, [
            "translate",
            "-f", str(docx_file),
            "-t", "en",
            "-o", str(out_dir),
            "--import-xliff", str(xliff_path),
            "--json",
        ])
        assert res_imp.exit_code == 0
        out_path = json.loads(res_imp.output)["output_path"]
        assert zipfile.is_zipfile(out_path)

    def test_cli_translate_import_xliff_xlsx(self, cli_runner, mock_llm_translate, make_xlsx_file, tmp_path):
        xlsx_file = make_xlsx_file("orig.xlsx")
        out_dir = tmp_path / "out_xlsx_imp"

        res_exp = cli_runner.invoke(cli, [
            "translate",
            "-f", str(xlsx_file),
            "-s", "vi",
            "-t", "en",
            "-o", str(out_dir),
            "--export-xliff",
            "--no-translate",
            "--json",
        ])
        assert res_exp.exit_code == 0
        xliff_path = json.loads(res_exp.output)["xliff_path"]

        res_imp = cli_runner.invoke(cli, [
            "translate",
            "-f", str(xlsx_file),
            "-t", "en",
            "-o", str(out_dir),
            "--import-xliff", str(xliff_path),
            "--json",
        ])
        assert res_imp.exit_code == 0
        out_path = json.loads(res_imp.output)["output_path"]
        assert zipfile.is_zipfile(out_path)

    def test_cli_translate_import_xliff_missing_file_fails(self, cli_runner, make_md_file):
        md_file = make_md_file("dummy.md")
        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-t", "en",
            "--import-xliff", "/path/to/missing_xliff.xlf",
        ])
        assert result.exit_code != 0


class TestTier1IncrementalAndSidecars:
    """Feature 4: Incremental translation using .i18n.yaml section-hash sidecars."""

    def test_cli_translate_incremental_generates_sidecar(self, cli_runner, mock_llm_translate, make_md_file, tmp_path):
        md_file = make_md_file("incremental.md")
        out_dir = tmp_path / "out_inc"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "vi",
            "-t", "en",
            "-o", str(out_dir),
            "--incremental",
            "--json",
        ])

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "completed"
        # Sidecar file <target_stem>.i18n.yaml must be created
        sidecar_path = Path(out_dir) / "incremental_en.i18n.yaml"
        assert sidecar_path.exists()
        content = sidecar_path.read_text(encoding="utf-8")
        assert "structure_signature" in content
        assert "sections" in content

    def test_cli_translate_incremental_reuses_hashes(self, cli_runner, mock_llm_translate, make_md_file, tmp_path):
        md_file = make_md_file("cached.md")
        out_dir = tmp_path / "out_cache"

        # Pass 1: Initial translation
        res1 = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "vi",
            "-t", "en",
            "-o", str(out_dir),
            "--incremental",
            "--json",
        ])
        assert res1.exit_code == 0
        initial_calls = len(mock_llm_translate["calls"])
        assert initial_calls > 0

        # Pass 2: Re-run with zero edits on source file
        mock_llm_translate["calls"].clear()
        res2 = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "vi",
            "-t", "en",
            "-o", str(out_dir),
            "--incremental",
            "--json",
        ])
        assert res2.exit_code == 0
        # No new LLM translations should have been executed because hashes matched
        assert len(mock_llm_translate["calls"]) == 0

    def test_cli_translate_incremental_partial_drift(self, cli_runner, mock_llm_translate, make_md_file, tmp_path):
        md_file = make_md_file("drift.md", content="# Phần 1\nNội dung một.\n\n# Phần 2\nNội dung hai.\n")
        out_dir = tmp_path / "out_drift"

        # Pass 1
        cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "vi",
            "-t", "en",
            "-o", str(out_dir),
            "--incremental",
        ])

        # Pass 2: Edit only section 2
        md_file.write_text("# Phần 1\nNội dung một.\n\n# Phần 2\nNội dung hai đã được chỉnh sửa.\n", encoding="utf-8")
        mock_llm_translate["calls"].clear()

        res2 = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "vi",
            "-t", "en",
            "-o", str(out_dir),
            "--incremental",
            "--json",
        ])
        assert res2.exit_code == 0
        # Only the drifted section is translated
        assert len(mock_llm_translate["calls"]) == 1

    def test_cli_translate_explicit_sidecar_path(self, cli_runner, mock_llm_translate, make_md_file, tmp_path):
        md_file = make_md_file("explicit.md")
        out_dir = tmp_path / "out_exp"
        custom_sidecar = tmp_path / "custom_hashes.yaml"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "vi",
            "-t", "en",
            "-o", str(out_dir),
            "--incremental",
            "--sidecar", str(custom_sidecar),
            "--json",
        ])

        assert result.exit_code == 0
        assert custom_sidecar.exists()

    def test_cli_translate_incremental_text_format(self, cli_runner, mock_llm_translate, make_txt_file, tmp_path):
        txt_file = make_txt_file("plain_inc.txt")
        out_dir = tmp_path / "out_txt_inc"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(txt_file),
            "-s", "vi",
            "-t", "en",
            "-o", str(out_dir),
            "--incremental",
            "--json",
        ])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "completed"


class TestTier1SpillOversizedOutput:
    """Feature 5: Spill oversized tool output fields (_segments, large dicts) with SpillPointer."""

    def test_cli_translate_spill_flag(self, cli_runner, mock_llm_translate, make_md_file, tmp_path):
        md_file = make_md_file("spill.md")
        out_dir = tmp_path / "out_spill"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "vi",
            "-t", "en",
            "-o", str(out_dir),
            "--spill",
            "--json",
        ])

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "completed"

    def test_cli_translate_spill_env_var(self, cli_runner, mock_llm_translate, make_md_file, tmp_path, monkeypatch):
        monkeypatch.setenv("INFITRANS_SPILL_OUTPUT", "1")
        md_file = make_md_file("spill_env.md")
        out_dir = tmp_path / "out_spill_env"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "vi",
            "-t", "en",
            "-o", str(out_dir),
            "--json",
        ])

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "completed"

    def test_cli_translate_no_spill_default_omits_internal_segments(self, cli_runner, mock_llm_translate, make_md_file, tmp_path):
        md_file = make_md_file("no_spill.md")
        out_dir = tmp_path / "out_nospill"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "vi",
            "-t", "en",
            "-o", str(out_dir),
            "--json",
        ])

        assert result.exit_code == 0
        data = json.loads(result.output)
        # Internal fields starting with '_' must be excluded from public JSON unless spilled
        assert "_segments" not in data

    def test_cli_translate_spill_preserves_standard_meta(self, cli_runner, mock_llm_translate, make_md_file, tmp_path):
        md_file = make_md_file("spill_meta.md")
        out_dir = tmp_path / "out_meta"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "vi",
            "-t", "en",
            "-o", str(out_dir),
            "--spill",
            "--json",
        ])

        assert result.exit_code == 0
        data = json.loads(result.output)
        for key in ("status", "output_path", "segments_count", "duration_seconds"):
            assert key in data, f"Missing standard key: {key}"

    def test_cli_translate_spill_pointer_schema(self, tmp_path):
        from omni_integration.spill import SpillPolicy, spill_tool_output

        large_payload = {
            "status": "completed",
            "_segments": [{"id": i, "content": "x" * 100} for i in range(100)],
        }
        spilled = spill_tool_output(
            large_payload,
            spill_dir=tmp_path / "spills",
            policy=SpillPolicy(max_list_items=10),
        )
        assert isinstance(spilled, dict)
        assert "_segments" in spilled
        pointer_dict = spilled["_segments"]
        assert pointer_dict["_spilled"] is True
        assert os.path.exists(pointer_dict["spill_path"])
        assert pointer_dict["total_items"] == 100


class TestTier1GlossaryIntegration:
    """Feature 6: Multi-format glossary injection (.csv, .tsv, .xlsx, .json)."""

    def test_cli_translate_glossary_csv(self, cli_runner, mock_llm_translate, make_md_file, make_glossary_files, tmp_path):
        md_file = make_md_file("gloss_csv.md", content="# Database Management\nWe need to configure Authentication.\n")
        glossaries = make_glossary_files()
        out_dir = tmp_path / "out_gloss_csv"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "en",
            "-t", "vi",
            "-o", str(out_dir),
            "--glossary", str(glossaries["csv"]),
            "--json",
        ])

        assert result.exit_code == 0
        assert len(mock_llm_translate["calls"]) > 0
        sys_prompt = mock_llm_translate["calls"][0]["kwargs"].get("system", "")
        assert "`Database` -> `Cơ sở dữ liệu`" in sys_prompt

    def test_cli_translate_glossary_tsv(self, cli_runner, mock_llm_translate, make_md_file, make_glossary_files, tmp_path):
        md_file = make_md_file("gloss_tsv.md", content="Check the Latency and Authorization headers.")
        glossaries = make_glossary_files()
        out_dir = tmp_path / "out_gloss_tsv"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "en",
            "-t", "vi",
            "-o", str(out_dir),
            "--glossary", str(glossaries["tsv"]),
            "--json",
        ])

        assert result.exit_code == 0
        sys_prompt = mock_llm_translate["calls"][0]["kwargs"].get("system", "")
        assert "`Latency` -> `Độ trễ`" in sys_prompt

    def test_cli_translate_glossary_json(self, cli_runner, mock_llm_translate, make_md_file, make_glossary_files, tmp_path):
        md_file = make_md_file("gloss_json.md", content="The Firewall protects the Cluster.")
        glossaries = make_glossary_files()
        out_dir = tmp_path / "out_gloss_json"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "en",
            "-t", "vi",
            "-o", str(out_dir),
            "--glossary", str(glossaries["json"]),
            "--json",
        ])

        assert result.exit_code == 0
        sys_prompt = mock_llm_translate["calls"][0]["kwargs"].get("system", "")
        assert "`Firewall` -> `Tường lửa`" in sys_prompt

    def test_cli_translate_glossary_xlsx(self, cli_runner, mock_llm_translate, make_md_file, make_glossary_files, tmp_path):
        md_file = make_md_file("gloss_xlsx.md", content="High Throughput is required for this Microservice.")
        glossaries = make_glossary_files()
        out_dir = tmp_path / "out_gloss_xlsx"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "en",
            "-t", "vi",
            "-o", str(out_dir),
            "--glossary", str(glossaries["xlsx"]),
            "--json",
        ])

        assert result.exit_code == 0
        sys_prompt = mock_llm_translate["calls"][0]["kwargs"].get("system", "")
        assert "`Throughput` -> `Thông lượng`" in sys_prompt

    def test_cli_translate_glossary_auto_source_re_resolution(self, cli_runner, mock_llm_translate, tmp_path):
        # Multilingual CSV glossary with columns: en,ja,ko,vi
        gloss_csv = tmp_path / "multilang.csv"
        gloss_csv.write_text("en,ja,ko,vi\nTenant,テナント,테넌트,Tổ chức thuê bao\n", encoding="utf-8")
        ko_doc = tmp_path / "ko_doc.md"
        ko_doc.write_text("# 테넌트 관리\n테넌트 설정을 확인합니다.\n", encoding="utf-8")
        out_dir = tmp_path / "out_auto_gloss"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(ko_doc),
            "-s", "auto",
            "-t", "vi",
            "-o", str(out_dir),
            "--glossary", str(gloss_csv),
            "--json",
        ])

        assert result.exit_code == 0
        sys_prompt = mock_llm_translate["calls"][0]["kwargs"].get("system", "")
        assert "`테넌트` -> `Tổ chức thuê bao`" in sys_prompt

    def test_cli_translate_glossary_missing_file_fails(self, cli_runner, make_md_file):
        md_file = make_md_file("missing_gloss.md")
        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-t", "vi",
            "--glossary", "nonexistent_glossary.csv",
        ])
        assert result.exit_code != 0


class TestTier1DomainSpecialization:
    """Feature 7: Translation domains (auto, general, it, it_software, legal, medical, finance, marketing)."""

    @pytest.mark.parametrize("domain_code", [
        "auto",
        "general",
        "it",
        "it_software",
        "legal",
        "medical",
        "finance",
        "marketing",
    ])
    def test_cli_translate_supported_domains(self, cli_runner, mock_llm_translate, make_md_file, tmp_path, domain_code):
        md_file = make_md_file(f"domain_{domain_code}.md")
        out_dir = tmp_path / f"out_{domain_code}"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "vi",
            "-t", "en",
            "-o", str(out_dir),
            "--domain", domain_code,
            "--json",
        ])

        assert result.exit_code == 0, f"Domain {domain_code} failed: {result.output}"
        data = json.loads(result.output)
        assert data["status"] == "completed"
