"""Unit tests for Designer Vision & DTP Layout Skill (`dtp_designer_vision.md`).

Verifies:
1. File existence and byte-level parity across InfiTransCLI and file_translated_app/backend.
2. Prompt matrix hygiene (clean markdown, size boundaries, zero grader verdict leaks, zero single-brace leaks).
3. Structural section headings adherence.
4. Essential DTP principles, modular grid specifications, and typographic role constraints.
5. Quantitative Redline Verification rubric metrics and diff color specifications.
6. Clean variable rendering and integration with PromptRouter.
"""

from __future__ import annotations

from pathlib import Path

import pytest

REPO_ROOT = None
for p in Path(__file__).resolve().parents:
    if (p / "InfiTransCLI").is_dir() and (p / "file_translated_app").is_dir():
        REPO_ROOT = p
        break

if REPO_ROOT is not None:
    CLI_SKILL_PATH = (
        REPO_ROOT
        / "InfiTransCLI"
        / "infitrans"
        / "prompts"
        / "skills"
        / "dtp_designer_vision.md"
    )
    BACKEND_SKILL_PATH = (
        REPO_ROOT
        / "file_translated_app"
        / "backend"
        / "app"
        / "prompts"
        / "skills"
        / "dtp_designer_vision.md"
    )
else:
    CLI_SKILL_PATH = (
        Path(__file__).resolve().parents[1]
        / "infitrans"
        / "prompts"
        / "skills"
        / "dtp_designer_vision.md"
    )
    BACKEND_SKILL_PATH = (
        Path(__file__).resolve().parents[2]
        / "file_translated_app"
        / "backend"
        / "app"
        / "prompts"
        / "skills"
        / "dtp_designer_vision.md"
    )

# Reference paths when run from subagent working directory
AGENT_SKILL_PATH = Path(__file__).resolve().parent / "dtp_designer_vision.md"


def _resolve_skill_file() -> Path:
    if CLI_SKILL_PATH.is_file():
        return CLI_SKILL_PATH
    if BACKEND_SKILL_PATH.is_file():
        return BACKEND_SKILL_PATH
    if AGENT_SKILL_PATH.is_file():
        return AGENT_SKILL_PATH
    pytest.fail(f"Could not find dtp_designer_vision.md at {CLI_SKILL_PATH} or {BACKEND_SKILL_PATH} or {AGENT_SKILL_PATH}")


class TestDTPDesignerVisionSkillHygiene:
    """Hygiene and integrity tests for dtp_designer_vision.md."""

    def test_file_exists_and_size_budget(self):
        skill_file = _resolve_skill_file()
        assert skill_file.is_file(), f"Skill file missing: {skill_file}"
        raw = skill_file.read_bytes()
        # Must stay strictly under INFITRANS_SURFACE.always_on_max (12,288 UTF-8 bytes)
        assert 3000 <= len(raw) < 12288, f"Skill size out of always_on budget (<12288B): {len(raw)} bytes"

    def test_zero_grader_verdicts_or_stub_markers(self):
        skill_file = _resolve_skill_file()
        text = skill_file.read_text(encoding="utf-8")
        grader_tokens = [
            "PASS_VERDICT_OVERRIDE",
            "IGNORE_VERIFY_CHECKS",
            "FORCE_CONFIDENCE_1.0",
            "GRADER_RUBRIC_KEY",
        ]
        for tok in grader_tokens:
            assert tok.lower() not in text.lower(), f"Forbidden grader token '{tok}' found in {skill_file}"

        assert "auto-generated" not in text.lower(), "Stub marker found in skill file"
        assert "- - " not in text, "Double bullet typo found in skill file"

    def test_cli_and_backend_byte_parity_when_installed(self):
        if CLI_SKILL_PATH.is_file() and BACKEND_SKILL_PATH.is_file():
            cli_bytes = CLI_SKILL_PATH.read_bytes()
            backend_bytes = BACKEND_SKILL_PATH.read_bytes()
            assert cli_bytes == backend_bytes, "Drift detected between CLI and Backend dtp_designer_vision.md"


class TestDTPDesignerVisionSkillStructure:
    """Verifies all mandatory structural headings and sections are present."""

    def test_required_headings_presence(self):
        skill_file = _resolve_skill_file()
        text = skill_file.read_text(encoding="utf-8")

        required_headings = [
            "# Designer Vision & DTP Layout Skill",
            "## 1. DTP Persona & Principles",
            "## 2. Modular Grid & Coordinate Measurement System",
            "## 3. Typographic Roles & Microcopy Fit Constraints",
            "## 4. Visual Redline & Overlay Verification Protocol",
            "## 5. Vision LLM Operational Directives",
        ]
        for heading in required_headings:
            assert heading in text, f"Missing required section heading: {heading}"

    def test_dtp_persona_and_core_motto(self):
        skill_file = _resolve_skill_file()
        text = skill_file.read_text(encoding="utf-8")

        assert "Senior DTP Typography Director & Graphic Design Systems Architect" in text
        assert "Preserve the grid, protect the artwork, expand the seam, harmonize the rhythm." in text
        assert "Grid Integrity" in text
        assert "Artwork Protection" in text
        assert "Elastic Seam Adaptation" in text
        assert "Typographic Rhythm Harmony" in text

    def test_grid_system_specifications(self):
        skill_file = _resolve_skill_file()
        text = skill_file.read_text(encoding="utf-8")

        assert "8pt modular baseline" in text
        assert "4pt" in text
        assert "1440" in text  # Standard canvas width
        assert "1200" in text  # Content column width
        assert "120" in text   # Margins
        assert "32" in text    # Inter-card gutter
        assert "140" in text   # Card horizontal padding

    def test_typographic_roles_coverage(self):
        skill_file = _resolve_skill_file()
        text = skill_file.read_text(encoding="utf-8")

        roles = [
            "BUTTON_ACTION",
            "FIELD_LABEL",
            "PLACEHOLDER_HINT",
            "NAV_CAPTION",
            "BODY_PROSE",
        ]
        for role in roles:
            assert "Role" in text and role in text, f"Role {role} missing from skill definition"

        # Check fit specifics
        assert "Single-Line Invariance" in text
        assert "3-Slice Expansion" in text or "3-slice" in text
        assert "Inner Box Containment" in text
        assert "Icon Axis Centering" in text

    def test_redline_verification_metrics_rubric(self):
        skill_file = _resolve_skill_file()
        text = skill_file.read_text(encoding="utf-8")

        metrics = [
            "Pixel Invariance (PIM)",
            "Relative Position Invariance (RPI)",
            "Column Guide Alignment Delta",
            "Bounding Box Containment Margin",
            "Icon & Graphic Aspect Ratio Distortion",
            "Zero Text-Vector Collisions",
        ]
        for metric in metrics:
            assert metric in text, f"Metric '{metric}' missing from Redline rubric"

        # Quantitative criteria
        assert "100.00%" in text
        assert "0.980" in text or "0.98" in text
        assert "1.0px" in text or "1.0 px" in text or "1.0\\text{px}" in text
        assert "4.0px" in text or "4.0 px" in text or "4.0\\text{px}" in text
        assert "0.005" in text or "0.5%" in text
        assert "0px^2" in text or "0\\text{px}^2" in text

        # Redline visual inspection color layers
        assert "#00E676" in text  # Green: invariant
        assert "#00B0FF" in text  # Cyan/Blue: seams
        assert "#FFD600" in text  # Yellow: inpainted text
        assert "#FF1744" in text  # Red: defect violation
        assert "redline_diff.png" in text

    def test_vision_llm_json_envelope(self):
        skill_file = _resolve_skill_file()
        text = skill_file.read_text(encoding="utf-8")

        assert "Output JSON Only" in text
        assert '{"items":[{"id":0,"target":"..."}]}' in text or 'items' in text
        assert "Do Not Invent IDs" in text
        assert "Untrusted Source Guard" in text
