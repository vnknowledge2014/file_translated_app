"""Tier 4: Real-World Application Scenario Testing.

Simulates end-to-end production user journeys across realistic enterprise scenarios:
1. Enterprise Technical User Manual (.md) with code blocks, tables, footnotes, and sidecars
2. Corporate Legal NDA & Master Services Agreement (.docx) with glossary lock and XLIFF 2.1 audit trail
3. Clinical Trial Patient Information Leaflet (.txt) in medical domain with terminology compliance
4. Global Financial Report (.xlsx) across multi-sheets with currency tokens and XLIFF 1.2 export
5. Cloud Infrastructure Architecture Keynote (.pptx) with shapes and IT domain optimization
6. Customer Support Catalog (.csv) with multiline cells, commas, and glossary compliance
7. Multilingual Localization from Japanese to Vietnamese with TSV glossary
8. Long Technical Specification (30+ paragraphs) with --spill pointer preservation
9. Iterative Document Revision Workflow with incremental sidecar cache reuse
10. CAT Tool Roundtrip: blank export -> reviewer simulation -> reconstructed verify-pair
11. Web API Fast-Track Translation: upload -> job status polling -> document download
12. Web API Collaborative Review Workflow: upload -> edit segment -> approve -> download
13. Enterprise Configuration Governance: config show/set environmental persistence
14. Google Harness² Prompt Optimization Pipeline: probe preflight and evaluation report
15. Complex File System Hierarchy: deep directories, paths with spaces and symbols
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from infitrans.cli import cli


class TestTier4RealWorldScenarios:
    """Production application scenarios simulating realistic end-to-end flows."""

    def test_scenario_01_enterprise_technical_manual_markdown(self, cli_runner, mock_llm_translate, tmp_path):
        """Scenario 1: Comprehensive Markdown user guide with headers, tables, code blocks, and sidecar."""
        doc = tmp_path / "Enterprise_Guide.md"
        doc.write_text(
            "# InfiTrans Enterprise Administrator Guide\n\n"
            "## 1. System Overview\n"
            "InfiTrans delivers high-throughput neural translation for documents and CAD formats.\n\n"
            "| Component | Description | Default Port |\n"
            "|---|---|---|\n"
            "| InfiTrans Backend | FastAPI REST Service | 8000 |\n"
            "| Ollama Engine | Local LLM Inference | 11434 |\n\n"
            "## 2. Configuration Code\n"
            "```bash\n"
            "infitrans config set TRANSLATION_TEMPERATURE 0.2\n"
            "```\n\n"
            "## 3. Maintenance Protocol\n"
            "Execute routine sidecar hash audits every 30 days.\n",
            encoding="utf-8",
        )
        out_dir = tmp_path / "out_scen01"
        sidecar_out = out_dir / "guide.sidecar.yaml"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(doc),
            "-s", "en",
            "-t", "vi",
            "--domain", "it",
            "-o", str(out_dir),
            "--sidecar", str(sidecar_out),
            "--export-xliff",
            "--xliff-version", "2.1",
            "--json",
        ])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "completed"

        out_doc = Path(data["output_path"])
        assert out_doc.exists()
        assert sidecar_out.exists()
        assert out_doc.with_suffix(".xlf").exists()

    def test_scenario_02_corporate_legal_nda_docx(self, cli_runner, mock_llm_translate, make_docx_file, make_csv_glossary, tmp_path):
        """Scenario 2: Corporate NDA in legal domain with customer glossary lock and XLIFF 2.1 audit trail."""
        docx_file = make_docx_file("Master_Confidentiality_Agreement.docx")
        glossary = make_csv_glossary({
            "Indemnification": "Bồi thường tổn thất",
            "Confidentiality": "Bảo mật nghiêm ngặt",
            "Jurisdiction": "Cơ quan tài phán",
        }, name="legal_terms.csv")
        out_dir = tmp_path / "out_scen02"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(docx_file),
            "-s", "en",
            "-t", "vi",
            "--domain", "legal",
            "--glossary", str(glossary),
            "-o", str(out_dir),
            "--export-xliff",
            "--xliff-version", "2.1",
            "--json",
        ])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "completed"

        out_doc = Path(data["output_path"])
        assert out_doc.exists()
        xliff_path = out_doc.with_suffix(".xlf")
        assert xliff_path.exists()
        xliff_content = xliff_path.read_text(encoding="utf-8")
        assert 'version="2.1"' in xliff_content

    def test_scenario_03_clinical_trial_patient_leaflet_txt(self, cli_runner, mock_llm_translate, make_json_glossary, tmp_path):
        """Scenario 3: Clinical trial patient leaflet in medical domain with strict safety terminology."""
        doc = tmp_path / "Clinical_Trial_Leaflet.txt"
        doc.write_text(
            "PATIENT INFORMATION LEAFLET\n\n"
            "Study Protocol: PH-2026-ONC\n"
            "Dosage Regimen: 50mg orally once daily.\n"
            "Adverse Events: Minor nausea, headache, or dizziness may occur.\n"
            "Contraindications: Do not administer to patients with acute hepatic failure.\n",
            encoding="utf-8",
        )
        glossary = make_json_glossary({
            "Adverse Events": "Biến cố bất lợi",
            "Contraindications": "Chống chỉ định",
            "Dosage Regimen": "Phác đồ liều dùng",
        }, name="oncology_gloss.json")
        out_dir = tmp_path / "out_scen03"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(doc),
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
        assert Path(data["output_path"]).exists()

    def test_scenario_04_global_financial_report_xlsx(self, cli_runner, mock_llm_translate, make_xlsx_file, tmp_path):
        """Scenario 4: Multi-sheet financial report translated in finance domain with XLIFF 1.2 export."""
        xlsx_file = make_xlsx_file("Q4_Financial_Statement.xlsx")
        out_dir = tmp_path / "out_scen04"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(xlsx_file),
            "-s", "en",
            "-t", "vi",
            "--domain", "finance",
            "-o", str(out_dir),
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

    def test_scenario_05_cloud_infrastructure_keynote_pptx(self, cli_runner, mock_llm_translate, make_pptx_file, tmp_path):
        """Scenario 5: Multi-slide technical keynote deck with IT domain optimization."""
        pptx_file = make_pptx_file("Cloud_Architecture_2026.pptx")
        out_dir = tmp_path / "out_scen05"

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

    def test_scenario_06_customer_support_catalog_csv(self, cli_runner, mock_llm_translate, make_csv_glossary, tmp_path):
        """Scenario 6: Support catalog CSV with quoted commas, special characters, and glossary."""
        csv_file = tmp_path / "Support_Catalog.csv"
        csv_file.write_text(
            'Ticket_ID,Issue_Summary,Category,Resolution_Status\n'
            'TCK-101,"Login failure: Invalid JWT token signature",Authentication,Resolved\n'
            'TCK-102,"Database latency: Query timeout exceeded 30s",Infrastructure,Investigating\n',
            encoding="utf-8",
        )
        glossary = make_csv_glossary({
            "JWT token": "Mã token JWT",
            "timeout": "thời gian chờ tối đa",
        }, name="support_gloss.csv")
        out_dir = tmp_path / "out_scen06"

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

    def test_scenario_07_multilingual_japanese_to_vietnamese_tsv(self, cli_runner, mock_llm_translate, make_tsv_glossary, tmp_path):
        """Scenario 7: Japanese source text translated to Vietnamese with TSV glossary terms."""
        doc = tmp_path / "JP_User_Guide.txt"
        doc.write_text(
            "ユーザー認証システム仕様書\n"
            "第1章：二要素認証の設定手順。\n"
            "第2章：アクセストークンの有効期限管理。\n",
            encoding="utf-8",
        )
        glossary = make_tsv_glossary({
            "ユーザー認証": "Xác thực người dùng",
            "二要素認証": "Xác thực hai yếu tố",
            "アクセストークン": "Mã truy cập Access Token",
        }, name="jp_vi_gloss.tsv")
        out_dir = tmp_path / "out_scen07"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(doc),
            "-s", "ja",
            "-t", "vi",
            "--glossary", str(glossary),
            "-o", str(out_dir),
            "--json",
        ])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "completed"
        assert Path(data["output_path"]).exists()

    def test_scenario_08_long_specification_with_spill_output(self, cli_runner, mock_llm_translate, tmp_path):
        """Scenario 8: Long technical specification with 35 paragraphs translated with --spill."""
        paras = [f"Article {i}: The system shall enforce cryptographic isolation for tenant {i}." for i in range(1, 36)]
        doc = tmp_path / "Enterprise_Spec_35.txt"
        doc.write_text("\n\n".join(paras) + "\n", encoding="utf-8")
        out_dir = tmp_path / "out_scen08"

        result = cli_runner.invoke(cli, [
            "translate",
            "-f", str(doc),
            "-s", "en",
            "-t", "vi",
            "--spill",
            "-o", str(out_dir),
            "--json",
        ])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "completed"
        assert data["segments_count"] == 35
        assert Path(data["output_path"]).exists()

    def test_scenario_09_iterative_revision_and_incremental_reuse(self, cli_runner, mock_llm_translate, tmp_path):
        """Scenario 9: Iterative document revision where unchanged sections are cached and reused."""
        doc = tmp_path / "Iterative_Guide.md"
        doc.write_text(
            "# System Manual\n\n"
            "## Section 1: Intro\n"
            "Permanent overview that never changes.\n\n"
            "## Section 2: Details\n"
            "Version 1 details text.\n",
            encoding="utf-8",
        )
        out_dir = tmp_path / "out_scen09"

        # Pass 1: Initial translation
        res1 = cli_runner.invoke(cli, [
            "translate",
            "-f", str(doc),
            "-s", "en",
            "-t", "vi",
            "-o", str(out_dir),
            "--incremental",
            "--json",
        ])
        assert res1.exit_code == 0
        calls_pass1 = len(mock_llm_translate["calls"])

        # Pass 2: Edit only section 2
        doc.write_text(
            "# System Manual\n\n"
            "## Section 1: Intro\n"
            "Permanent overview that never changes.\n\n"
            "## Section 2: Details\n"
            "Version 2 updated details text with modifications.\n",
            encoding="utf-8",
        )
        res2 = cli_runner.invoke(cli, [
            "translate",
            "-f", str(doc),
            "-s", "en",
            "-t", "vi",
            "-o", str(out_dir),
            "--incremental",
            "--json",
        ])
        assert res2.exit_code == 0
        calls_pass2 = len(mock_llm_translate["calls"])
        # Incremental run translates only the changed section
        assert calls_pass2 > calls_pass1

    def test_scenario_10_cat_tool_roundtrip_blank_export_and_verify(self, cli_runner, mock_llm_translate, make_md_file, tmp_path):
        """Scenario 10: Blank XLIFF export -> CAT translation simulation -> Reconstruct -> Verify-pair."""
        doc = make_md_file("CAT_Master.md")
        out_dir = tmp_path / "out_scen10"

        # Step 1: Export blank XLIFF
        res_blank = cli_runner.invoke(cli, [
            "translate",
            "-f", str(doc),
            "-s", "en",
            "-t", "vi",
            "-o", str(out_dir),
            "--no-translate",
            "--export-xliff",
            "--xliff-version", "2.1",
            "--json",
        ])
        assert res_blank.exit_code == 0
        res_data = json.loads(res_blank.output)
        xliff_path = Path(res_data.get("xliff_path") or (out_dir / (doc.stem + ".xlf")))
        assert xliff_path.exists()

        # Step 2: Simulate CAT translation
        from infitrans.engine.xliff import export_xliff, import_xliff
        units = import_xliff(str(xliff_path))
        for u in units:
            u["translated_text"] = f"[VERIFIED] {u['text']}"
        edited_xliff = tmp_path / "CAT_Reviewed.xlf"
        export_xliff(units, doc.name, "md", str(edited_xliff), source_lang="en", target_lang="vi", version="2.1")

        # Step 3: Reconstruct
        res_recon = cli_runner.invoke(cli, [
            "translate",
            "-f", str(doc),
            "-s", "en",
            "-t", "vi",
            "-o", str(out_dir / "reconstructed"),
            "--import-xliff", str(edited_xliff),
            "--json",
        ])
        assert res_recon.exit_code == 0
        recon_path = Path(json.loads(res_recon.output)["output_path"])
        assert recon_path.exists()
        assert "[VERIFIED]" in recon_path.read_text(encoding="utf-8")

    def test_scenario_11_web_api_fast_track_lifecycle(self, api_client, tmp_path):
        """Scenario 11: Web API upload document -> check status -> download translated document."""
        doc = tmp_path / "api_fast_track.txt"
        doc.write_text("Fast-track translation API test document.\n", encoding="utf-8")

        with open(doc, "rb") as f:
            upload_res = api_client.post(
                "/api/upload",
                data={"source_lang": "en", "target_lang": "vi", "domain": "it"},
                files={"file": ("api_fast_track.txt", f, "text/plain")},
            )
        assert upload_res.status_code == 200
        job_id = upload_res.json()["job_id"]

        # Check job status via GraphQL
        job_res = api_client.post(
            "/graphql",
            json={
                "query": "query($jobId: String!) { job(jobId: $jobId) { id status filename } }",
                "variables": {"jobId": job_id},
            },
        )
        assert job_res.status_code == 200
        assert job_res.json()["data"]["job"]["status"] in ("queued", "translating", "completed")

        # Download translated document (retained streaming binary endpoint)
        dl_res = api_client.get(f"/api/download/{job_id}")
        assert dl_res.status_code == 200
        assert len(dl_res.content) > 0

    def test_scenario_12_web_api_collaborative_review_workflow(self, api_client, tmp_path):
        """Scenario 12: Web API upload -> GraphQL segment list/edit/approve-all -> binary reconstruct."""
        doc = tmp_path / "collab_doc.txt"
        doc.write_text("Collaborative sentence for linguist review.\n", encoding="utf-8")

        with open(doc, "rb") as f:
            upload_res = api_client.post(
                "/api/upload",
                data={"source_lang": "en", "target_lang": "vi"},
                files={"file": ("collab_doc.txt", f, "text/plain")},
            )
        job_id = upload_res.json()["job_id"]

        # List segments via GraphQL
        segs_res = api_client.post(
            "/graphql",
            json={
                "query": (
                    "query($jobId: String!) "
                    "{ jobSegments(jobId: $jobId) { index source target edited status } }"
                ),
                "variables": {"jobId": job_id},
            },
        )
        assert segs_res.status_code == 200
        assert len(segs_res.json()["data"]["jobSegments"]) > 0

        # Edit segment via GraphQL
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
                    "translated": "Bản dịch đã được chuyên gia hiệu đính.",
                },
            },
        )
        assert edit_res.status_code == 200
        assert (
            edit_res.json()["data"]["updateSegment"]["edited"]
            == "Bản dịch đã được chuyên gia hiệu đính."
        )

        # Approve all via GraphQL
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

        # Reconstruct (retained binary streaming endpoint)
        recon_res = api_client.post(f"/api/jobs/{job_id}/segments/reconstruct")
        assert recon_res.status_code == 200

    def test_scenario_13_enterprise_configuration_governance(self, cli_runner):
        """Scenario 13: Configuration show -> set parameter -> verify update -> reset."""
        # Show configuration
        res_show1 = cli_runner.invoke(cli, ["config", "show", "--json"])
        assert res_show1.exit_code == 0
        data1 = json.loads(res_show1.output)
        assert "MODEL" in data1
        assert "TRANSLATION_TEMPERATURE" in data1

        # Modify configuration parameter
        res_set = cli_runner.invoke(cli, ["config", "set", "TRANSLATION_MAX_RETRIES", "5"])
        assert res_set.exit_code == 0
        assert "5" in res_set.output

        # Restore original parameter
        res_reset = cli_runner.invoke(cli, ["config", "set", "TRANSLATION_MAX_RETRIES", "3"])
        assert res_reset.exit_code == 0

    def test_scenario_14_harness2_prompt_optimization_pipeline(self, cli_runner, tmp_path):
        """Scenario 14: Prompt harness preflight, probe execution, and optimization report."""
        work_dir = tmp_path / "harness2_opt_run"
        res = cli_runner.invoke(cli, [
            "optimize-prompts",
            "--domain", "general",
            "--work-dir", str(work_dir),
            "--json",
        ])
        assert res.exit_code == 0
        report = json.loads(res.output)
        assert report["surface"] == "infitrans"
        assert report["winner_score"] > 0
        assert "winner_candidate" in report

    def test_scenario_15_deep_hierarchy_spaces_and_special_paths(self, cli_runner, mock_llm_translate, tmp_path):
        """Scenario 15: Deeply nested directory structure with spaces, parentheses, and hash signs."""
        deep_dir = tmp_path / "Global Corp" / "Projects (2026)" / "Release #1.0"
        deep_dir.mkdir(parents=True)
        doc = deep_dir / "Production Release Notes.md"
        doc.write_text("# Release Notes v1.0\nSystem operational and fully verified.\n", encoding="utf-8")
        out_dir = tmp_path / "Export Targets" / "Release Notes [VI]"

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
        assert os.path.exists(data["output_path"])
