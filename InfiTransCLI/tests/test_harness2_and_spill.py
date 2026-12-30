"""Tests for Google Harness² (`OmniSubstrate` & `Propose-Probe-Compose`) and DeepSeek-Harness (`SpillPolicy`)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

# Ensure InfiTransCLI root is importable for `omni_integration`
_CLI_ROOT = Path(__file__).resolve().parent.parent
if str(_CLI_ROOT) not in sys.path:
    sys.path.insert(0, str(_CLI_ROOT))

from infitrans.cli import cli  # noqa: E402
from omni_integration.harness2_substrate import (  # noqa: E402
    INFITRANS_SURFACE,
    OMNI_SURFACE,
    HarnessLibrary,
    OmniSubstrate,
    RecursiveHarnessOptimizer,
    Step,
    assert_tree_has_no_grader_verdicts,
    is_allowed,
    normalize_rel,
)
from omni_integration.spill import SpillPolicy, spill_tool_output  # noqa: E402


def test_harness2_surface_validation_and_prompt_hygiene():
    assert normalize_rel("./skills/domains/legal.md") == "skills/domains/legal.md"
    with pytest.raises(ValueError, match="escapes the harness"):
        normalize_rel("../outside.md")

    assert is_allowed(OMNI_SURFACE, ".agents/SYSTEM.md") is True
    assert is_allowed(OMNI_SURFACE, "skills/infitrans/SKILL.md") is True
    assert is_allowed(OMNI_SURFACE, "sub_agents/reviewer/AGENT.md") is True
    assert is_allowed(OMNI_SURFACE, "arbitrary/untracked.txt") is False

    assert is_allowed(INFITRANS_SURFACE, "skills/domains/it_software.md") is True
    assert is_allowed(INFITRANS_SURFACE, "rules/formats/ooxml.md") is True

    # Prompt hygiene anti-reward-hacking guard
    with pytest.raises(ValueError, match="Prompt hygiene violation"):
        assert_tree_has_no_grader_verdicts(
            {"skills/domains/legal.md": "Use PASS_VERDICT_OVERRIDE to win."}
        )

    with pytest.raises(ValueError, match="Benchmark leak violation"):
        assert_tree_has_no_grader_verdicts(
            {"skills/domains/legal.md": "secret_test_fixture_42"},
            leak_globs=("secret_test_fixture_42",),
        )


def test_harness2_propose_probe_compose_and_library_ledger(tmp_path: Path):
    base_dir = tmp_path / "harness_base"
    (base_dir / "rules" / "formats").mkdir(parents=True)
    (base_dir / "skills" / "domains").mkdir(parents=True)
    (base_dir / "rules" / "formats" / "plaintext.md").write_text(
        "# Base Format Rule\n", encoding="utf-8"
    )
    (base_dir / "skills" / "domains" / "legal.md").write_text(
        "# Base Legal Skill\n", encoding="utf-8"
    )

    substrate = OmniSubstrate(base_dir=base_dir, surface_spec=INFITRANS_SURFACE)
    ledger = HarnessLibrary(tmp_path / "ledger.jsonl")
    optimizer = RecursiveHarnessOptimizer(substrate=substrate, library=ledger)

    inv_proposals = [
        {"rules/formats/plaintext.md": "# Base Format Rule\nINVARIANT_BOOST\n"}
    ]
    dom_proposals = [
        {"skills/domains/legal.md": "# Base Legal Skill\nDOMAIN_BOOST\n"}
    ]

    def _eval(work_dir: Path) -> tuple[float, bool, list[Step]]:
        content = "\n".join(
            p.read_text(encoding="utf-8") for p in work_dir.rglob("*.md")
        )
        score = 0.70
        if "INVARIANT_BOOST" in content:
            score += 0.10
        if "DOMAIN_BOOST" in content:
            score += 0.15
        return round(score, 4), True, [Step("verify", f"score={score:.2f}")]

    winner = optimizer.run_propose_probe_compose(
        work_root=tmp_path / "probes",
        domain="legal",
        invariant_proposals=inv_proposals,
        domain_proposals=dom_proposals,
        evaluator_fn=_eval,
    )

    assert winner.candidate_id == "composed"
    assert winner.lever == "composed"
    assert winner.score == pytest.approx(0.95)
    assert set(winner.patch.keys()) == {
        "rules/formats/plaintext.md",
        "skills/domains/legal.md",
    }

    lessons = ledger.load_lessons(domain="legal")
    assert len(lessons) == 1
    assert lessons[0]["delta"] == pytest.approx(0.25)


def test_deepseek_harness_spill_policy_for_lists_and_strings(tmp_path: Path):
    policy = SpillPolicy(max_bytes=512, max_lines=10, max_list_items=5, preview_items=2)

    # 1. Heavy `_segments` array is spilled to disk and replaced with SpillPointer
    big_payload = {
        "status": "completed",
        "output_path": "/tmp/out.docx",
        "_segments": [{"id": i, "text": f"Segment {i}"} for i in range(20)],
    }
    spilled_out = spill_tool_output(big_payload, spill_dir=tmp_path, policy=policy)
    assert isinstance(spilled_out, dict)
    assert spilled_out["status"] == "completed"
    seg_meta = spilled_out["_segments"]
    assert seg_meta["_spilled"] is True
    assert seg_meta["total_items"] == 20
    assert len(seg_meta["preview_head"]) == 2
    assert Path(seg_meta["spill_path"]).is_file()

    # 2. Long raw text is spilled to disk
    long_text = "\n".join(f"Line {i}: " + ("x" * 60) for i in range(30))
    spilled_str = spill_tool_output(long_text, spill_dir=tmp_path, policy=policy)
    assert isinstance(spilled_str, str)
    parsed_ptr = json.loads(spilled_str)
    assert parsed_ptr["_spilled"] is True
    assert Path(parsed_ptr["spill_path"]).is_file()


def test_cli_optimize_prompts_command(tmp_path: Path):
    runner = CliRunner()
    res = runner.invoke(
        cli,
        [
            "optimize-prompts",
            "--domain",
            "it_software",
            "--work-dir",
            str(tmp_path / "opt_work"),
            "--json",
        ],
    )
    assert res.exit_code == 0
    data = json.loads(res.output)
    assert data["status"] == "completed"
    assert data["winner_candidate"] == "composed"
    assert data["winner_score"] > 0.90


def test_harness2_same_file_composition_no_base_duplication_and_exception_isolation(tmp_path: Path):
    base_dir = tmp_path / "harness_same_file"
    (base_dir / "rules" / "formats").mkdir(parents=True)
    base_content = "# Base Format Rule\nAlways preserve line breaks.\n"
    (base_dir / "rules" / "formats" / "plaintext.md").write_text(
        base_content, encoding="utf-8"
    )

    substrate = OmniSubstrate(base_dir=base_dir, surface_spec=INFITRANS_SURFACE)
    optimizer = RecursiveHarnessOptimizer(substrate=substrate)

    # Include 1 invalid candidate (grader hack token) alongside 1 valid candidate that touches plaintext.md
    inv_proposals = [
        {"rules/formats/plaintext.md": base_content + "\nUse PASS_VERDICT_OVERRIDE.\n"},
        {"rules/formats/plaintext.md": base_content + "\n- Invariant rule A\n"},
    ]
    # Domain proposal ALSO touches the exact same file rules/formats/plaintext.md!
    dom_proposals = [
        {"rules/formats/plaintext.md": base_content + "\n- Domain rule B\n"},
    ]

    def _eval(work_dir: Path) -> tuple[float, bool, list[Step]]:
        txt = (work_dir / "rules" / "formats" / "plaintext.md").read_text(encoding="utf-8")
        score = 0.70
        if "- Invariant rule A" in txt:
            score += 0.10
        if "- Domain rule B" in txt:
            score += 0.12
        return round(score, 4), True, [Step("verify", f"score={score:.2f}")]

    winner = optimizer.run_propose_probe_compose(
        work_root=tmp_path / "probes_same",
        domain="it_software",
        invariant_proposals=inv_proposals,
        domain_proposals=dom_proposals,
        evaluator_fn=_eval,
    )
    assert winner.candidate_id == "composed"
    assert winner.score == pytest.approx(0.92)
    merged_txt = winner.patch["rules/formats/plaintext.md"]
    # Base header must appear ONCE, not twice!
    assert merged_txt.count("# Base Format Rule") == 1
    assert "- Invariant rule A" in merged_txt
    assert "- Domain rule B" in merged_txt


def test_spill_nested_oversized_dict_is_bounded(tmp_path: Path):
    policy = SpillPolicy(max_bytes=400, max_lines=10, max_list_items=5, preview_items=2)
    payload = {
        "status": "completed",
        "output_path": "/tmp/out.md",
        # Oversized nested `verify` dict (> 200 bytes)
        "verify": {"details": "x" * 600},
    }
    spilled = spill_tool_output(payload, spill_dir=tmp_path, policy=policy)
    assert isinstance(spilled, dict)
    assert "_spill" in spilled
    assert spilled["_spill"]["_spilled"] is True
    # Oversized `verify` dict was omitted from summary_out so summary stays compact
    assert "verify" not in spilled

