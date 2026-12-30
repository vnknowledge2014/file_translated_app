"""Tier 1: Comprehensive Feature Coverage for CLI Utilities.

Exercises the primary behavior for:
- Feature 8: `infitrans verify-pair` (DeepSeek-Harness section-hash pairing & verification)
- Feature 9: `infitrans optimize-prompts` (Google Harness² propose-probe-compose prompt optimization)
- Feature 10: `infitrans config` (`config show`, `config set`, environment persistence)
- Feature 11: `infitrans languages` & `infitrans domains` (CLI catalog and metadata inspection)
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

import pytest
from infitrans.cli import cli


class TestTier1VerifyPair:
    """Feature 8: infitrans verify-pair structural alignment and SHA-256 verification."""

    def test_verify_pair_identical_success(self, cli_runner, tmp_path):
        src = tmp_path / "src.md"
        src.write_text("# Tiêu đề\nĐoạn văn 1.\n\n## Mục nhỏ\nĐoạn văn 2.\n", encoding="utf-8")
        trg = tmp_path / "trg.md"
        trg.write_text("# Title\nParagraph 1.\n\n## Sub-item\nParagraph 2.\n", encoding="utf-8")

        # First write sidecar
        res_w = cli_runner.invoke(cli, [
            "verify-pair",
            "-s", str(src),
            "-t", str(trg),
            "--write",
            "--json",
        ])
        assert res_w.exit_code == 0
        w_data = json.loads(res_w.output)
        assert w_data["passed"] is True
        assert os.path.exists(w_data["sidecar_path"])

        # Then verify against that sidecar
        res_v = cli_runner.invoke(cli, [
            "verify-pair",
            "-s", str(src),
            "-t", str(trg),
            "--json",
        ])
        assert res_v.exit_code == 0
        v_data = json.loads(res_v.output)
        assert v_data["passed"] is True
        assert len(v_data["unchanged_indices"]) > 0
        assert len(v_data["modified_indices"]) == 0
        assert len(v_data["target_drifted_indices"]) == 0

    def test_verify_pair_write_sidecar_file_created(self, cli_runner, tmp_path):
        src = tmp_path / "doc.md"
        src.write_text("# Header\nText.\n", encoding="utf-8")
        trg = tmp_path / "doc_trg.md"
        trg.write_text("# Header\nTranslated text.\n", encoding="utf-8")
        sidecar = tmp_path / "explicit.i18n.yaml"

        result = cli_runner.invoke(cli, [
            "verify-pair",
            "-s", str(src),
            "-t", str(trg),
            "--sidecar", str(sidecar),
            "--write",
        ])
        assert result.exit_code == 0
        assert sidecar.exists()
        content = sidecar.read_text(encoding="utf-8")
        assert "structure_signature" in content
        assert "sections" in content

    def test_verify_pair_structural_mismatch_fails(self, cli_runner, tmp_path):
        src = tmp_path / "src_h3.md"
        src.write_text("# Header 1\n### Subheader 3\nText.\n", encoding="utf-8")
        trg = tmp_path / "trg_h2.md"
        trg.write_text("# Header 1\n## Mismatched Header 2\nText.\n", encoding="utf-8")

        result = cli_runner.invoke(cli, [
            "verify-pair",
            "-s", str(src),
            "-t", str(trg),
            "--json",
        ])
        # Structural mismatch must return non-zero exit code
        assert result.exit_code != 0
        data = json.loads(result.output)
        assert data["passed"] is False

    def test_verify_pair_drift_detection(self, cli_runner, tmp_path):
        src = tmp_path / "drift_src.md"
        src.write_text("# Sec 1\nAlpha.\n\n# Sec 2\nBeta.\n", encoding="utf-8")
        trg = tmp_path / "drift_trg.md"
        trg.write_text("# Sec 1\nAlpha trans.\n\n# Sec 2\nBeta trans.\n", encoding="utf-8")

        # Write sidecar
        cli_runner.invoke(cli, ["verify-pair", "-s", str(src), "-t", str(trg), "--write"])

        # Tamper with target section 2
        trg.write_text("# Sec 1\nAlpha trans.\n\n# Sec 2\nMODIFIED_TEXT.\n", encoding="utf-8")

        res = cli_runner.invoke(cli, ["verify-pair", "-s", str(src), "-t", str(trg), "--json"])
        data = json.loads(res.output)
        assert 1 in data["target_drifted_indices"]

    def test_verify_pair_console_output(self, cli_runner, tmp_path):
        src = tmp_path / "c_src.md"
        src.write_text("# Header\nContent.\n", encoding="utf-8")
        trg = tmp_path / "c_trg.md"
        trg.write_text("# Header\nTranslated.\n", encoding="utf-8")

        cli_runner.invoke(cli, ["verify-pair", "-s", str(src), "-t", str(trg), "--write"])
        res = cli_runner.invoke(cli, ["verify-pair", "-s", str(src), "-t", str(trg)])
        assert res.exit_code == 0
        assert "PASS" in res.output

    def test_verify_pair_missing_source_fails(self, cli_runner, tmp_path):
        trg = tmp_path / "only_trg.md"
        trg.write_text("# Hello\n", encoding="utf-8")
        res = cli_runner.invoke(cli, ["verify-pair", "-s", "nonexistent.md", "-t", str(trg)])
        assert res.exit_code != 0


class TestTier1OptimizePrompts:
    """Feature 9: infitrans optimize-prompts Google Harness² Propose-Probe-Compose."""

    def test_optimize_prompts_general_domain_json(self, cli_runner):
        result = cli_runner.invoke(cli, [
            "optimize-prompts",
            "--domain", "general",
            "--json",
        ])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "completed"
        assert "winner_candidate" in data
        assert "winner_score" in data
        assert data["winner_score"] > 0.80
        assert data["editable_files_count"] == 41

    def test_optimize_prompts_it_domain(self, cli_runner):
        result = cli_runner.invoke(cli, [
            "optimize-prompts",
            "--domain", "it",
            "--json",
        ])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "completed"

    def test_optimize_prompts_custom_workdir(self, cli_runner, tmp_path):
        probe_dir = tmp_path / "probes"
        result = cli_runner.invoke(cli, [
            "optimize-prompts",
            "--domain", "legal",
            "--work-dir", str(probe_dir),
            "--json",
        ])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["work_dir"] == str(probe_dir)
        # Ensure ledger.jsonl was written to the custom work directory
        ledger_path = probe_dir / "ledger.jsonl"
        assert ledger_path.exists()
        assert len(ledger_path.read_text(encoding="utf-8")) > 0

    def test_optimize_prompts_temp_dir_cleanup(self, cli_runner):
        tmp_root = Path(tempfile.gettempdir())
        before = {p.name for p in tmp_root.glob("harness2_probe_*")}
        result = cli_runner.invoke(cli, [
            "optimize-prompts",
            "--domain", "medical",
            "--json",
        ])
        assert result.exit_code == 0
        after = {p.name for p in tmp_root.glob("harness2_probe_*")}
        # Verify no orphan temporary directories remain
        assert after - before == set()

    def test_optimize_prompts_console_panel(self, cli_runner):
        result = cli_runner.invoke(cli, [
            "optimize-prompts",
            "--domain", "finance",
        ])
        assert result.exit_code == 0
        assert "Harness² Optimization Complete" in result.output

    @pytest.mark.parametrize("domain_code", ["marketing", "it_software"])
    def test_optimize_prompts_additional_domains(self, cli_runner, domain_code):
        result = cli_runner.invoke(cli, [
            "optimize-prompts",
            "--domain", domain_code,
            "--json",
        ])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "completed"


class TestTier1ConfigManagement:
    """Feature 10: infitrans config (show, set, and validation)."""

    def test_config_show_table(self, cli_runner):
        result = cli_runner.invoke(cli, ["config", "show"])
        assert result.exit_code == 0
        assert "Current Configuration" in result.output
        assert "LLM_BACKEND" in result.output
        assert "MODEL" in result.output

    def test_config_show_json_schema(self, cli_runner):
        result = cli_runner.invoke(cli, ["config", "show", "--json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        expected_keys = {
            "LLM_BACKEND",
            "MODEL",
            "OLLAMA_URL",
            "OLLAMA_TIMEOUT",
            "OLLAMA_THINK",
            "SOURCE_LANG",
            "TARGET_LANG",
            "DEFAULT_DOMAIN",
            "TRANSLATION_TEMPERATURE",
            "TRANSLATION_NUM_CTX",
            "TRANSLATION_MAX_RETRIES",
            "MAX_CONCURRENT_BATCHES",
            "TOP_K",
            "TOP_P",
            "REPETITION_PENALTY",
            "MAX_INLINE_TAGS",
            "MAX_SEGMENT_CHARS",
            "BATCH_MAX_CHARS",
            "BATCH_MAX_SEGMENTS",
            "TEMP_DIR",
            "OUTPUT_DIR",
            "MAX_FILE_SIZE",
        }
        assert expected_keys.issubset(set(data.keys()))
        assert len(data) >= 22

    def test_config_set_updates_env_file(self, cli_runner, tmp_path, monkeypatch):
        fake_env = tmp_path / ".env"
        fake_env.write_text("LLM_BACKEND=ollama\nMODEL=initial-model\n", encoding="utf-8")
        monkeypatch.setenv("INFITRANS_ENV_PATH", str(fake_env))

        result = cli_runner.invoke(cli, ["config", "set", "MODEL", "updated-model-v2"])
        assert result.exit_code == 0
        assert "Set MODEL=updated-model-v2" in result.output
        assert "MODEL=updated-model-v2" in fake_env.read_text(encoding="utf-8")

    def test_config_set_appends_new_key(self, cli_runner, tmp_path, monkeypatch):
        fake_env = tmp_path / ".env"
        fake_env.write_text("EXISTING=1\n", encoding="utf-8")
        monkeypatch.setenv("INFITRANS_ENV_PATH", str(fake_env))

        result = cli_runner.invoke(cli, ["config", "set", "TRANSLATION_TEMPERATURE", "0.3"])
        assert result.exit_code == 0
        assert "TRANSLATION_TEMPERATURE=0.3" in fake_env.read_text(encoding="utf-8")

    def test_config_show_values_types(self, cli_runner):
        result = cli_runner.invoke(cli, ["config", "show", "--json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert isinstance(data["BATCH_MAX_SEGMENTS"], int)
        assert isinstance(data["TRANSLATION_TEMPERATURE"], (float, int))
        assert isinstance(data["OLLAMA_TIMEOUT"], (int, float))

    def test_config_help_subcommand(self, cli_runner):
        result = cli_runner.invoke(cli, ["config", "--help"])
        assert result.exit_code == 0
        assert "show" in result.output
        assert "set" in result.output


class TestTier1LanguagesAndDomains:
    """Feature 11: infitrans languages & infitrans domains commands."""

    def test_languages_console_table(self, cli_runner):
        result = cli_runner.invoke(cli, ["languages"])
        assert result.exit_code == 0
        assert "Supported Languages" in result.output
        assert "Code" in result.output
        assert "Native Name" in result.output

    def test_languages_json_output(self, cli_runner):
        result = cli_runner.invoke(cli, ["languages", "--json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert isinstance(data, list)
        assert len(data) >= 10
        codes = {entry["code"] for entry in data}
        for expected in ("ja", "en", "vi", "de", "fr", "es", "zh-TW", "ko"):
            assert expected in codes, f"Missing language code {expected}"

    def test_languages_entry_structure(self, cli_runner):
        result = cli_runner.invoke(cli, ["languages", "--json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        ja_entry = next((e for e in data if e["code"] == "ja"), None)
        assert ja_entry is not None
        assert ja_entry["name"] == "Japanese"
        assert ja_entry["native"] == "日本語"

    def test_domains_console_table(self, cli_runner):
        result = cli_runner.invoke(cli, ["domains"])
        assert result.exit_code == 0
        assert "Supported Domains" in result.output
        assert "Code" in result.output
        assert "Style" in result.output

    def test_domains_json_output(self, cli_runner):
        result = cli_runner.invoke(cli, ["domains", "--json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert isinstance(data, list)
        domain_codes = {entry["code"] for entry in data}
        expected_canonical = {
            "general",
            "it",
            "legal",
            "medical",
            "finance",
            "marketing",
        }
        assert expected_canonical.issubset(domain_codes)

    def test_domains_style_rules_preview(self, cli_runner):
        result = cli_runner.invoke(cli, ["domains", "--json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        for d in data:
            assert len(d["style"]) > 0, f"Domain {d['code']} has empty style rules"
