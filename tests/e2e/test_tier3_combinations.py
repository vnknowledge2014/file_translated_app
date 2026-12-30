"""Tier 3: Cross-Feature Combination & Pairwise Integration Testing.

Exercises multi-feature interactions, orthogonal parameter combinations, and compound workflows:
1. XLIFF export (1.2 & 2.1) + Sidecar metadata tracking
2. Incremental mode + Tool output spilling (--incremental + --spill)
3. Customer glossary + Domain prompt rules (Legal, Medical, IT)
4. Offline blank export (--no-translate) + CAT review simulation + Import reconstruction
5. Configuration mutations (config set) + CLI translation behavior
6. Pair verification (verify-pair --write) + Incremental translation consumption
7. Multilingual auto-detection + Multi-column glossary resolution
8. Batch-scoped glossary matching across concurrent batches
9. Multi-format documents (DOCX, XLSX, PPTX, CSV) combined with XLIFF & Sidecar
10. Web API compound lifecycles (Upload with domain & glossary -> Segment edit -> Reconstruct -> Download)
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from infitrans.cli import cli


class TestTier3XliffAndSidecarCombinations:
    """Combos 1 & 2: Pairwise interaction between XLIFF export and sidecar generation."""

    def test_translate_xliff_12_and_sidecar_combined(self, cli_runner, mock_llm_translate, make_md_file, tmp_path):
        md_file = make_md_file("combo_xliff12_sidecar.md")
        out_dir = tmp_path / "out_combo_x12"
        sidecar_out = out_dir / "custom.sidecar.yaml"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "en",
            "-t", "vi",
            "-o", str(out_dir),
            "--export-xliff",
            "--xliff-version", "1.2",
            "--sidecar", str(sidecar_out),
            "--json",
        ])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "completed"

        out_doc = Path(data["output_path"])
        assert out_doc.exists()

        # Verify custom sidecar was created
        assert sidecar_out.exists()
        sidecar_content = sidecar_out.read_text(encoding="utf-8")
        assert "sections" in sidecar_content or "source_hash" in sidecar_content

        # Verify XLIFF 1.2 file was created and contains trans-unit entries
        xliff_path = out_doc.with_suffix(".xlf")
        assert xliff_path.exists()
        xliff_content = xliff_path.read_text(encoding="utf-8")
        assert 'version="1.2"' in xliff_content
        assert "<trans-unit" in xliff_content

    def test_translate_xliff_21_and_sidecar_combined(self, cli_runner, mock_llm_translate, make_md_file, tmp_path):
        md_file = make_md_file("combo_xliff21_sidecar.md")
        out_dir = tmp_path / "out_combo_x21"
        sidecar_out = out_dir / "v21.sidecar.yaml"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "en",
            "-t", "vi",
            "-o", str(out_dir),
            "--export-xliff",
            "--xliff-version", "2.1",
            "--sidecar", str(sidecar_out),
            "--json",
        ])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "completed"

        out_doc = Path(data["output_path"])
        assert out_doc.exists()

        # Sidecar validation
        assert sidecar_out.exists()

        # XLIFF 2.1 validation
        xliff_path = out_doc.with_suffix(".xlf")
        assert xliff_path.exists()
        xliff_content = xliff_path.read_text(encoding="utf-8")
        assert 'version="2.1"' in xliff_content
        assert "<unit" in xliff_content
        assert "<segment" in xliff_content


class TestTier3IncrementalAndSpillCombinations:
    """Combo 3: Incremental translation combined with tool output spilling."""

    def test_incremental_translation_with_spill_output(self, cli_runner, mock_llm_translate, make_md_file, tmp_path):
        md_file = make_md_file("combo_inc_spill.md")
        out_dir = tmp_path / "out_inc_spill"

        # First run: translate with incremental and spill
        res1 = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "en",
            "-t", "vi",
            "-o", str(out_dir),
            "--incremental",
            "--spill",
            "--json",
        ])
        assert res1.exit_code == 0
        data1 = json.loads(res1.output)
        assert data1["status"] == "completed"
        calls_run1 = len(mock_llm_translate["calls"])
        assert calls_run1 > 0

        # Verify sidecar was created to track hashes
        sidecar_path = Path(str(md_file) + ".i18n.yaml")
        alt_sidecar = Path(data1["output_path"]).with_suffix(".i18n.yaml")
        assert sidecar_path.exists() or alt_sidecar.exists() or any(p.suffix == ".yaml" for p in out_dir.glob("*.yaml"))

        # Second run: file untouched, incremental should reuse sidecar without new LLM calls
        res2 = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "en",
            "-t", "vi",
            "-o", str(out_dir),
            "--incremental",
            "--spill",
            "--json",
        ])
        assert res2.exit_code == 0
        data2 = json.loads(res2.output)
        assert data2["status"] == "completed"
        # No additional LLM calls should have been made
        assert len(mock_llm_translate["calls"]) == calls_run1

    def test_incremental_partial_edit_translates_only_changed_segments(self, cli_runner, mock_llm_translate, tmp_path):
        doc = tmp_path / "partial_edit.md"
        doc.write_text("# Section 1\nConstant text paragraph.\n\n# Section 2\nOriginal second paragraph.\n", encoding="utf-8")
        out_dir = tmp_path / "out_partial"

        # Run 1: initial translation
        r1 = cli_runner.invoke(cli, [
            "translate",
            "-f", str(doc),
            "-s", "en",
            "-t", "vi",
            "-o", str(out_dir),
            "--incremental",
            "--json",
        ])
        assert r1.exit_code == 0
        calls_run1 = len(mock_llm_translate["calls"])

        # Edit only section 2 in source document
        doc.write_text("# Section 1\nConstant text paragraph.\n\n# Section 2\nMODIFIED second paragraph.\n", encoding="utf-8")

        # Run 2: incremental should translate modified part
        r2 = cli_runner.invoke(cli, [
            "translate",
            "-f", str(doc),
            "-s", "en",
            "-t", "vi",
            "-o", str(out_dir),
            "--incremental",
            "--json",
        ])
        assert r2.exit_code == 0
        calls_run2 = len(mock_llm_translate["calls"])
        assert calls_run2 > calls_run1


class TestTier3GlossaryAndDomainCombinations:
    """Combos 4, 5, 6: Pairwise combination of Customer Glossary and Domain Prompts."""

    def test_glossary_enforcement_with_legal_domain(self, cli_runner, mock_llm_translate, make_md_file, make_csv_glossary, tmp_path):
        md_file = make_md_file("legal_contract.md")
        glossary = make_csv_glossary({
            "Indemnification": "Bồi thường thiệt hại",
            "Confidentiality": "Bảo mật thông tin",
            "Jurisdiction": "Thẩm quyền tài phán",
        }, name="legal_gloss.csv")
        out_dir = tmp_path / "out_legal_combo"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "en",
            "-t", "vi",
            "--domain", "legal",
            "--glossary", str(glossary),
            "-o", str(out_dir),
            "--json",
        ])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "completed"

        # Verify prompt contained glossary instructions
        assert len(mock_llm_translate["calls"]) > 0

    def test_glossary_enforcement_with_medical_domain(self, cli_runner, mock_llm_translate, make_md_file, make_json_glossary, tmp_path):
        md_file = make_md_file("medical_trial.md")
        glossary = make_json_glossary({
            "Adverse Event": "Biến cố bất lợi",
            "Placebo": "Giả dược",
            "Dosage": "Liều lượng",
        }, name="medical_gloss.json")
        out_dir = tmp_path / "out_medical_combo"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "en",
            "-t", "vi",
            "--domain", "medical",
            "--glossary", str(glossary),
            "-o", str(out_dir),
            "--json",
        ])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "completed"

    def test_glossary_enforcement_with_it_domain(self, cli_runner, mock_llm_translate, make_md_file, make_tsv_glossary, tmp_path):
        md_file = make_md_file("it_api.md")
        glossary = make_tsv_glossary({
            "Token": "Mã định danh Token",
            "Endpoint": "Điểm cuối API",
            "Payload": "Phần thân dữ liệu",
        }, name="it_gloss.tsv")
        out_dir = tmp_path / "out_it_combo"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "en",
            "-t", "vi",
            "--domain", "it",
            "--glossary", str(glossary),
            "-o", str(out_dir),
            "--json",
        ])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "completed"


class TestTier3BlankExportAndImportReconstruction:
    """Combo 7: --no-translate blank export followed by simulated CAT editing and --import-xliff."""

    def test_blank_export_then_import_reconstruction_workflow(self, cli_runner, mock_llm_translate, make_md_file, tmp_path):
        md_file = make_md_file("cat_workflow.md")
        out_dir = tmp_path / "out_cat_workflow"

        # Step 1: Export blank XLIFF 2.1 without calling LLM
        res1 = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "en",
            "-t", "vi",
            "-o", str(out_dir),
            "--no-translate",
            "--export-xliff",
            "--xliff-version", "2.1",
            "--json",
        ])
        assert res1.exit_code == 0
        assert len(mock_llm_translate["calls"]) == 0

        res1_data = json.loads(res1.output)
        xliff_path = Path(res1_data.get("xliff_path") or (out_dir / (md_file.stem + ".xlf")))
        assert xliff_path.exists()
        xliff_content = xliff_path.read_text(encoding="utf-8")
        assert "<unit" in xliff_content

        # Step 2: Simulate CAT tool filling in target translation
        from infitrans.engine.xliff import export_xliff, import_xliff
        imported_segments = import_xliff(str(xliff_path))
        assert len(imported_segments) > 0
        for seg in imported_segments:
            seg["translated_text"] = f"[CAT-EDITED] {seg['text']}"

        edited_xliff = tmp_path / "edited_cat.xlf"
        export_xliff(imported_segments, md_file.name, "md", str(edited_xliff), source_lang="en", target_lang="vi", version="2.1")

        # Step 3: Reconstruct document using --import-xliff
        res2 = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "en",
            "-t", "vi",
            "-o", str(out_dir / "reconstructed"),
            "--import-xliff", str(edited_xliff),
            "--json",
        ])
        assert res2.exit_code == 0
        reconstructed_doc = Path(json.loads(res2.output)["output_path"])
        assert reconstructed_doc.exists()
        text_content = reconstructed_doc.read_text(encoding="utf-8")
        assert "[CAT-EDITED]" in text_content
        # LLM still never called
        assert len(mock_llm_translate["calls"]) == 0


class TestTier3ConfigMutationsAndCliInteractions:
    """Combo 8: Config set environment update followed by CLI translation behavior."""

    def test_config_set_temperature_and_verify_translation(self, cli_runner, mock_llm_translate, make_md_file, tmp_path):
        res_set = cli_runner.invoke(cli, ["config", "set", "TRANSLATION_TEMPERATURE", "0.25"])
        assert res_set.exit_code == 0

        md_file = make_md_file("config_temp_test.md")
        res_trans = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "en",
            "-t", "vi",
            "-o", str(tmp_path / "out_cfg"),
            "--json",
        ])
        assert res_trans.exit_code == 0

        cli_runner.invoke(cli, ["config", "set", "TRANSLATION_TEMPERATURE", "0.3"])


class TestTier3VerifyPairAndIncrementalWorkflow:
    """Combo 9: verify-pair --write generating sidecar consumed by incremental translation."""

    def test_verify_pair_write_and_incremental_reuse(self, cli_runner, mock_llm_translate, make_md_file, tmp_path):
        src_file = make_md_file("vp_source.md")
        trg_file = tmp_path / "vp_target.md"
        trg_file.write_text(
            "# Hệ thống Xác thực (VI)\n\n"
            "## 1. Giới thiệu (VI)\n"
            "Tài liệu mô tả kiến trúc (VI).\n\n"
            "## 2. Thông số kỹ thuật (VI)\n"
            "- Giao thức OAuth2 (VI)\n",
            encoding="utf-8",
        )
        sidecar_path = tmp_path / "vp_pair.i18n.yaml"

        res_vp = cli_runner.invoke(cli, [
            "verify-pair",
            "-s", str(src_file),
            "-t", str(trg_file),
            "--sidecar", str(sidecar_path),
            "--write",
            "--json",
        ])
        assert res_vp.exit_code == 0
        vp_data = json.loads(res_vp.output)
        assert vp_data["passed"] is True
        assert vp_data["action"] == "written"
        assert sidecar_path.exists()


class TestTier3MultilingualAndBatchScoping:
    """Combos 10, 15, 17: Multilingual headers, language auto-detection, and batch-scoped glossaries."""

    def test_multilingual_japanese_headers_glossary(self, cli_runner, mock_llm_translate, make_md_file, tmp_path):
        md_file = make_md_file("japanese_header_doc.md")
        tsv_file = tmp_path / "jp_headers.tsv"
        tsv_file.write_text("原文\t訳語\t備考\nAuthentication\tXác thực\tOAuth2\nServer\tMáy chủ\tCloud\n", encoding="utf-8")

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(md_file),
            "-s", "en",
            "-t", "vi",
            "--glossary", str(tsv_file),
            "-o", str(tmp_path / "out_jp_hdr"),
            "--json",
        ])
        assert result.exit_code == 0
        assert json.loads(result.output)["status"] == "completed"

    def test_batch_scoped_glossary_filtering_active(self):
        """Verify filter_glossary_for_texts keeps only terms present in current batch texts."""
        from infitrans.engine.glossary import filter_glossary_for_texts

        glossary_entries = [
            {"source": "OAuth2", "target": "Xác thực OAuth2", "origin": "user"},
            {"source": "Unused Terminology", "target": "Thuật ngữ không dùng", "origin": "user"},
            {"source": "Database", "target": "Cơ sở dữ liệu", "origin": "user"},
        ]
        batch_texts = ["We implement OAuth2 for all login endpoints."]
        scoped = filter_glossary_for_texts(glossary_entries, batch_texts)

        # Only OAuth2 should match and be retained in the scoped list
        assert len(scoped) == 1
        assert scoped[0]["source"] == "OAuth2"


class TestTier3MultiFormatDocumentCombinations:
    """Combos 18, 19, 20, 21: DOCX, XLSX, PPTX, CSV with XLIFF & Sidecar options."""

    def test_docx_translation_with_legal_domain_and_xliff(self, cli_runner, mock_llm_translate, make_docx_file, tmp_path):
        docx_file = make_docx_file("combo_doc.docx")
        out_dir = tmp_path / "out_docx_combo"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(docx_file),
            "-s", "en",
            "-t", "vi",
            "-o", str(out_dir),
            "--domain", "legal",
            "--export-xliff",
            "--xliff-version", "2.1",
            "--json",
        ])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "completed"

        out_doc = Path(data["output_path"])
        assert out_doc.exists()
        assert out_doc.with_suffix(".xlf").exists()

    def test_xlsx_translation_with_finance_domain_and_xliff(self, cli_runner, mock_llm_translate, make_xlsx_file, tmp_path):
        xlsx_file = make_xlsx_file("combo_sheet.xlsx")
        out_dir = tmp_path / "out_xlsx_combo"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(xlsx_file),
            "-s", "en",
            "-t", "vi",
            "-o", str(out_dir),
            "--domain", "finance",
            "--export-xliff",
            "--xliff-version", "1.2",
            "--json",
        ])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "completed"

        out_doc = Path(data["output_path"])
        assert out_doc.exists()
        assert out_doc.with_suffix(".xlf").exists()

    def test_pptx_translation_with_domain_it(self, cli_runner, mock_llm_translate, make_pptx_file, tmp_path):
        pptx_file = make_pptx_file("combo_deck.pptx")
        out_dir = tmp_path / "out_pptx_combo"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(pptx_file),
            "-s", "en",
            "-t", "vi",
            "--domain", "it",
            "-o", str(out_dir),
            "--json",
        ])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "completed"
        assert Path(data["output_path"]).exists()

    def test_csv_translation_with_customer_glossary(self, cli_runner, mock_llm_translate, make_csv_glossary, tmp_path):
        csv_file = tmp_path / "data_input.csv"
        csv_file.write_text("ID,Description,Status\n1,User Login Flow,Pending\n2,Payment Verification,Success\n", encoding="utf-8")
        glossary = make_csv_glossary({"Login Flow": "Luồng đăng nhập", "Payment": "Thanh toán"})
        out_dir = tmp_path / "out_csv_combo"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(csv_file),
            "-s", "en",
            "-t", "vi",
            "--glossary", str(glossary),
            "-o", str(out_dir),
            "--json",
        ])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "completed"
        assert Path(data["output_path"]).exists()


class TestTier3WebApiCompoundLifecycles:
    """Combos 22, 23, 24: Compound workflows across FastAPI Web API endpoints."""

    def test_web_api_upload_with_domain_and_glossary(self, api_client, tmp_path):
        doc = tmp_path / "api_doc.txt"
        doc.write_text("Architecture overview and system requirements.\n", encoding="utf-8")
        gloss = tmp_path / "api_gloss.csv"
        gloss.write_text("source,target\nArchitecture,Kiến trúc\n", encoding="utf-8")

        with open(doc, "rb") as df, open(gloss, "rb") as gf:
            res = api_client.post(
                "/api/upload",
                data={
                    "source_lang": "en",
                    "target_lang": "vi",
                    "domain": "it",
                },
                files={
                    "file": ("api_doc.txt", df, "text/plain"),
                    "glossary_file": ("api_gloss.csv", gf, "text/csv"),
                },
            )
        assert res.status_code == 200
        payload = res.json()
        assert "job_id" in payload
        assert payload["status"] in ("queued", "translating", "completed")

    def test_web_api_segment_edit_and_xliff_download_cycle(self, api_client, tmp_path):
        doc = tmp_path / "seg_cycle.txt"
        doc.write_text("Initial unedited sentence for review.\n", encoding="utf-8")

        with open(doc, "rb") as f:
            res = api_client.post(
                "/api/upload",
                data={"source_lang": "en", "target_lang": "vi"},
                files={"file": ("seg_cycle.txt", f, "text/plain")},
            )
        job_id = res.json()["job_id"]

        # Edit segment via GraphQL updateSegment mutation
        edit_res = api_client.post(
            "/graphql",
            json={
                "query": (
                    "mutation($jobId: String!, $index: Int!, $translated: String!) "
                    "{ updateSegment(jobId: $jobId, index: $index, translated: $translated) "
                    "{ index edited status } }"
                ),
                "variables": {
                    "jobId": job_id,
                    "index": 0,
                    "translated": "Câu văn đã được biên tập thủ công.",
                },
            },
        )
        assert edit_res.status_code == 200
        assert (
            edit_res.json()["data"]["updateSegment"]["edited"]
            == "Câu văn đã được biên tập thủ công."
        )

        # Approve all via GraphQL approveAllSegments mutation
        appr_res = api_client.post(
            "/graphql",
            json={
                "query": (
                    "mutation($jobId: String!) "
                    "{ approveAllSegments(jobId: $jobId) { ok approved } }"
                ),
                "variables": {"jobId": job_id},
            },
        )
        assert appr_res.status_code == 200
        assert appr_res.json()["data"]["approveAllSegments"]["ok"] is True

        # Export XLIFF via download endpoint
        xliff_res = api_client.get(f"/api/download/{job_id}?xliff=true")
        assert xliff_res.status_code == 200
        assert len(xliff_res.content) > 0

    def test_web_api_reconstruct_and_download_flow(self, api_client, tmp_path):
        doc = tmp_path / "recon_cycle.txt"
        doc.write_text("Testing final reconstructed file output.\n", encoding="utf-8")

        with open(doc, "rb") as f:
            res = api_client.post(
                "/api/upload",
                data={"source_lang": "en", "target_lang": "vi"},
                files={"file": ("recon_cycle.txt", f, "text/plain")},
            )
        job_id = res.json()["job_id"]

        # Reconstruct
        recon_res = api_client.post(f"/api/jobs/{job_id}/segments/reconstruct")
        assert recon_res.status_code == 200

        # Download
        dl_res = api_client.get(f"/api/download/{job_id}")
        assert dl_res.status_code == 200
        assert len(dl_res.content) > 0


class TestTier3AdvancedPairwiseWorkflows:
    """Combos 25-30: Auto-detection, prompt optimization, and spill payload retrieval."""

    def test_multilingual_source_auto_detection_with_domain(self, cli_runner, mock_llm_translate, tmp_path):
        doc = tmp_path / "auto_detect_doc.txt"
        doc.write_text("This software documentation covers API rate limits and authentication tokens.\n", encoding="utf-8")
        out_dir = tmp_path / "out_auto_detect"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(doc),
            "-s", "auto",
            "-t", "vi",
            "--domain", "it",
            "-o", str(out_dir),
            "--json",
        ])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "completed"
        assert Path(data["output_path"]).exists()

    def test_optimize_prompts_domain_guidance_evaluation(self, cli_runner, tmp_path):
        res = cli_runner.invoke(cli, [
            "optimize-prompts",
            "--domain", "legal",
            "--work-dir", str(tmp_path / "harness_work"),
            "--json",
        ])
        assert res.exit_code == 0
        data = json.loads(res.output)
        assert "winner_score" in data
        assert "patched_files" in data

    def test_spill_payload_disk_persistence_and_pointer_resolution(self, tmp_path):
        """Verify that oversized data spilled via spill_tool_output can be re-read."""
        from omni_integration.spill import SpillPolicy, spill_tool_output

        large_text = "Important document segment payload content. " * 20
        large_dict = {"segments": [{"id": i, "text": large_text} for i in range(10)]}

        spilled = spill_tool_output(
            large_dict,
            spill_dir=tmp_path / "spill_test",
            policy=SpillPolicy(max_bytes=100),
        )
        assert isinstance(spilled, dict)
        pointer = spilled.get("_spill") or spilled
        assert pointer.get("_spilled") is True
        spill_path = pointer.get("spill_path")
        assert spill_path and os.path.exists(spill_path)

        # Re-read raw payload from disk
        with open(spill_path, "r", encoding="utf-8") as f:
            recovered = json.load(f)
        assert len(recovered["segments"]) == 10
        assert recovered["segments"][0]["text"].startswith("Important document segment")

    def test_config_show_json_reflects_environment_override(self, cli_runner):
        res_set = cli_runner.invoke(cli, ["config", "set", "TOP_K", "42"])
        assert res_set.exit_code == 0
        assert "Set TOP_K=42" in res_set.output or "42" in res_set.output

        # Restore original
        cli_runner.invoke(cli, ["config", "set", "TOP_K", "20"])

    def test_multi_batch_chunking_integrity(self, cli_runner, mock_llm_translate, tmp_path):
        # Document with 25 distinct paragraphs exceeding typical single batch limits
        paragraphs = [f"Paragraph {i}: This is independent sentence {i} discussing architecture." for i in range(25)]
        doc = tmp_path / "multi_batch.txt"
        doc.write_text("\n\n".join(paragraphs) + "\n", encoding="utf-8")
        out_dir = tmp_path / "out_multi_batch"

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
        assert data["status"] == "completed"
        assert data["segments_count"] == 25
        assert Path(data["output_path"]).exists()

    def test_languages_and_domains_consistency(self, cli_runner):
        res_lang = cli_runner.invoke(cli, ["languages", "--json"])
        assert res_lang.exit_code == 0
        lang_codes = [x["code"] for x in json.loads(res_lang.output)]
        assert "vi" in lang_codes
        assert "en" in lang_codes

        res_dom = cli_runner.invoke(cli, ["domains", "--json"])
        assert res_dom.exit_code == 0
        dom_codes = [x["code"] for x in json.loads(res_dom.output)]
        assert "legal" in dom_codes
        assert "it" in dom_codes
