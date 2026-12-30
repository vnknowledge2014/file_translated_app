"""Tests for Section-Hash Pairing (`*.i18n.yaml`) and Incremental Markdown Translation."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from click.testing import CliRunner

from infitrans.cli import cli
from infitrans.engine.orchestrator import Orchestrator
from infitrans.engine.pairing import (
    compute_pairing_record,
    default_sidecar_path,
    parse_markdown_sections,
    parse_pairing_yaml,
    plan_incremental_sections,
    render_pairing_yaml,
    verify_pairing,
)
from infitrans.engine.prompt_router import PromptRouter


SAMPLE_SRC_MD = """# Introduction
Welcome to the system architecture guide.

```python
# This comment inside a code fence is NOT a Markdown heading!
def hello():
    return True
```

## Storage Layer
Data is persisted in SQLite WAL mode.

## Network Layer
All traffic uses TLS 1.3.
"""

SAMPLE_TGT_MD = """# Giới thiệu
Chào mừng bạn đến với hướng dẫn kiến trúc hệ thống.

```python
# This comment inside a code fence is NOT a Markdown heading!
def hello():
    return True
```

## Tầng lưu trữ
Dữ liệu được lưu bền vững ở chế độ SQLite WAL.

## Tầng mạng
Toàn bộ lưu lượng sử dụng TLS 1.3.
"""


def test_parse_markdown_sections_ignores_code_fences_and_roundtrips():
    sections = parse_markdown_sections(SAMPLE_SRC_MD)
    assert len(sections) == 3
    assert [s.level for s in sections] == [1, 2, 2]
    assert sections[0].heading == "Introduction"
    assert sections[1].heading == "Storage Layer"
    assert sections[2].heading == "Network Layer"
    # Exact byte-for-byte concatenation roundtrip
    assert "".join(s.raw_text for s in sections) == SAMPLE_SRC_MD


def test_pairing_yaml_roundtrip_and_verification():
    rec = compute_pairing_record(
        SAMPLE_SRC_MD, SAMPLE_TGT_MD, "guide.md", "guide_vi.md"
    )
    assert rec.structure_signature == "L1.L2.L2"
    assert len(rec.sections) == 3

    yaml_text = render_pairing_yaml(rec)
    parsed = parse_pairing_yaml(yaml_text)
    assert parsed.version == 1
    assert parsed.source == "guide.md"
    assert parsed.target == "guide_vi.md"
    assert parsed.structure_signature == "L1.L2.L2"
    assert len(parsed.sections) == 3

    # 1. Clean verify -> PASS
    diff_ok = verify_pairing(SAMPLE_SRC_MD, SAMPLE_TGT_MD, sidecar=parsed)
    assert diff_ok.passed is True
    assert diff_ok.unchanged_indices == [0, 1, 2]
    assert diff_ok.modified_indices == []

    # 2. Modify only section 1 ("Storage Layer") in source -> detects exact stale section
    modified_src = SAMPLE_SRC_MD.replace(
        "Data is persisted in SQLite WAL mode.",
        "Data is persisted in PostgreSQL and Redis.",
    )
    diff_mod = verify_pairing(modified_src, SAMPLE_TGT_MD, sidecar=parsed)
    assert diff_mod.passed is False
    assert diff_mod.structure_match is True
    assert diff_mod.unchanged_indices == [0, 2]
    assert diff_mod.modified_indices == [1]

    # 3. Plan incremental sections -> reuses sections 0 and 2, marks section 1 for translation
    src_secs, reusable = plan_incremental_sections(
        modified_src, SAMPLE_TGT_MD, parsed
    )
    assert len(src_secs) == 3
    assert set(reusable.keys()) == {0, 2}
    assert "Chào mừng bạn" in reusable[0]
    assert "TLS 1.3" in reusable[2]


@pytest.mark.asyncio
async def test_orchestrator_incremental_markdown_translation(tmp_path: Path):
    src_file = tmp_path / "doc.md"
    out_file = tmp_path / "doc_vi.md"
    sidecar_file = Path(default_sidecar_path(str(out_file)))

    src_file.write_text(SAMPLE_SRC_MD, encoding="utf-8")
    out_file.write_text(SAMPLE_TGT_MD, encoding="utf-8")
    rec = compute_pairing_record(
        SAMPLE_SRC_MD, SAMPLE_TGT_MD, str(src_file), str(out_file)
    )
    sidecar_file.write_text(render_pairing_yaml(rec), encoding="utf-8")

    # Modify ONLY Section 1 ("Storage Layer") in src_file
    updated_src = SAMPLE_SRC_MD.replace(
        "Data is persisted in SQLite WAL mode.",
        "Data is replicated across three regions.",
    )
    src_file.write_text(updated_src, encoding="utf-8")

    model_manager = MagicMock()
    model_manager.ensure_model = AsyncMock()

    translator = MagicMock()
    translator.router = PromptRouter()

    async def _fake_translate_all(batches, *args, **kwargs):
        count = 0
        for batch in batches:
            for seg in batch:
                seg["translated_text"] = f"[VI] {seg['text']}"
                count += 1
        return count

    translator.translate_all = AsyncMock(side_effect=_fake_translate_all)

    orch = Orchestrator(
        model_manager=model_manager,
        translator=translator,
        model="gemma4:12b",
    )
    result = await orch.translate_file(
        file_path=str(src_file),
        file_type="md",
        job_id="inc01",
        output_path=str(out_file),
        source_lang="en",
        target_lang="vi",
        incremental=True,
    )

    assert result["status"] == "completed"
    assert result["incremental_reused_sections"] == 2
    assert result["incremental_total_sections"] == 3
    # Translator was only invoked once (for the 1 modified section!)
    assert translator.translate_all.call_count == 1

    final_md = out_file.read_text(encoding="utf-8")
    # Unchanged sections 0 and 2 were preserved verbatim
    assert "Chào mừng bạn đến với hướng dẫn kiến trúc hệ thống." in final_md
    assert "Toàn bộ lưu lượng sử dụng TLS 1.3." in final_md
    # Modified section 1 was newly translated
    assert "[VI] Data is replicated across three regions." in final_md

    # Updated sidecar should now pass verification
    new_sidecar = parse_pairing_yaml(sidecar_file.read_text(encoding="utf-8"))
    verify_res = verify_pairing(updated_src, final_md, sidecar=new_sidecar)
    assert verify_res.passed is True


def test_cli_verify_pair_command(tmp_path: Path):
    src_file = tmp_path / "readme.md"
    tgt_file = tmp_path / "readme_vi.md"
    src_file.write_text(SAMPLE_SRC_MD, encoding="utf-8")
    tgt_file.write_text(SAMPLE_TGT_MD, encoding="utf-8")

    runner = CliRunner()
    # 1. Write sidecar
    res_write = runner.invoke(
        cli,
        ["verify-pair", "-s", str(src_file), "-t", str(tgt_file), "--write", "--json"],
    )
    assert res_write.exit_code == 0
    data_w = json.loads(res_write.output)
    assert data_w["passed"] is True
    assert data_w["sections_count"] == 3

    # 2. Verify clean pair
    res_check = runner.invoke(
        cli,
        ["verify-pair", "-s", str(src_file), "-t", str(tgt_file), "--json"],
    )
    assert res_check.exit_code == 0
    data_c = json.loads(res_check.output)
    assert data_c["passed"] is True
    assert data_c["unchanged_count"] == 3


def test_commonmark_nested_code_fence_and_duplicate_subsection_exact_index():
    # Fix #5.2: 4-backtick outer fence containing 3-backtick inner line with info string and ~~~
    complex_md = (
        "# Outer Section\n"
        "````markdown\n"
        "```python\n"
        "# Inside inner code block — must NOT split section!\n"
        "~~~\n"
        "# Still inside outer 4-backtick fence!\n"
        "````\n"
        "## Real Second Section\n"
        "Body text.\n"
    )
    secs = parse_markdown_sections(complex_md)
    assert len(secs) == 2
    assert secs[0].heading == "Outer Section"
    assert secs[1].heading == "Real Second Section"

    # Fix #5.3: Duplicate sub-sections at different indices keep their distinct target translations
    dup_src = (
        "## API A\n### Notes\nRequires auth token.\n"
        "## API B\n### Notes\nRequires auth token.\n"
    )
    dup_tgt = (
        "## API A\n### Lưu ý (API A)\nCần mã xác thực cho A.\n"
        "## API B\n### Lưu ý (API B)\nCần mã xác thực cho B.\n"
    )
    rec = compute_pairing_record(dup_src, dup_tgt, "dup.md", "dup_vi.md")
    _, reusable = plan_incremental_sections(dup_src, dup_tgt, rec)
    assert "API A" in reusable[1]
    assert "API B" in reusable[3]
    assert reusable[1] != reusable[3]


@pytest.mark.asyncio
async def test_incremental_100_percent_cache_hit_and_heading_restoration(tmp_path: Path):
    src_file = tmp_path / "full.md"
    out_file = tmp_path / "full_vi.md"
    sidecar_file = Path(default_sidecar_path(str(out_file)))

    src_file.write_text(SAMPLE_SRC_MD, encoding="utf-8")
    out_file.write_text(SAMPLE_TGT_MD, encoding="utf-8")
    rec = compute_pairing_record(
        SAMPLE_SRC_MD, SAMPLE_TGT_MD, str(src_file), str(out_file)
    )
    sidecar_file.write_text(render_pairing_yaml(rec), encoding="utf-8")

    model_manager = MagicMock()
    model_manager.ensure_model = AsyncMock()
    translator = MagicMock()
    translator.translate_all = AsyncMock()

    orch = Orchestrator(
        model_manager=model_manager,
        translator=translator,
        model="gemma4:e4b",
    )
    # 1. 100% cache hit -> avg_confidence must be 1.0 (not 0.0) and 0 LLM calls
    res_100 = await orch.translate_file(
        file_path=str(src_file),
        file_type="md",
        job_id="inc100",
        output_path=str(out_file),
        source_lang="en",
        target_lang="vi",
        incremental=True,
    )
    assert res_100["status"] == "completed"
    assert res_100["incremental_reused_sections"] == 3
    assert res_100["confidence_stats"]["avg_confidence"] == 1.0
    assert res_100["confidence_stats"]["high_pct"] == 100.0
    assert translator.translate_all.call_count == 0

    # 2. Modify Section 1 and simulate an LLM that drops the leading "## " marker on the heading
    updated_src = SAMPLE_SRC_MD.replace(
        "Data is persisted in SQLite WAL mode.",
        "Data is persisted in ClickHouse.",
    )
    src_file.write_text(updated_src, encoding="utf-8")

    async def _drop_hash_translate(batches, *args, **kwargs):
        for batch in batches:
            for seg in batch:
                # Deliberately strip leading '#' to test Fix #5.1 heading restoration
                clean = seg["text"].lstrip("#").strip()
                seg["translated_text"] = f"Đã dịch: {clean}"
        return 1

    translator.translate_all = AsyncMock(side_effect=_drop_hash_translate)
    res_drop = await orch.translate_file(
        file_path=str(src_file),
        file_type="md",
        job_id="inc_drop",
        output_path=str(out_file),
        source_lang="en",
        target_lang="vi",
        incremental=True,
    )
    assert res_drop["status"] == "completed"
    new_sidecar = parse_pairing_yaml(sidecar_file.read_text(encoding="utf-8"))
    verify_res = verify_pairing(
        updated_src, out_file.read_text(encoding="utf-8"), sidecar=new_sidecar
    )
    assert verify_res.passed is True
    assert verify_res.structure_match is True


@pytest.mark.asyncio
async def test_orchestrator_reresolves_model_router_after_auto_source_and_domain(tmp_path: Path):
    from infitrans.config import settings
    from infitrans.engine.prompt_router import PromptRouter
    from infitrans.llm.model_router import model_router

    src_file = tmp_path / "k8s.md"
    out_file = tmp_path / "k8s_vi.md"
    src_file.write_text(
        "# Kubernetes Architecture\n"
        "The API server endpoint validates OAuth token payload schemas and microservice latency.\n",
        encoding="utf-8",
    )

    model_manager = MagicMock()
    model_manager.ensure_model = AsyncMock()
    translator = MagicMock()
    translator.router = PromptRouter()

    async def _noop_translate(batches, *args, **kwargs):
        for b in batches:
            for s in b:
                s["translated_text"] = "Kiến trúc Kubernetes và máy chủ API."
        return 1

    translator.translate_all = AsyncMock(side_effect=_noop_translate)

    old_routes = dict(model_router._routes)
    try:
        model_router._routes["en_vi_it_software"] = "qwen3-coder:30b"
        initial_model = model_router.resolve("auto", "vi", "auto")
        assert initial_model == settings.MODEL

        translator.model = initial_model
        orch = Orchestrator(
            model_manager=model_manager,
            translator=translator,
            model=initial_model,
        )
        res = await orch.translate_file(
            file_path=str(src_file),
            file_type="md",
            job_id="auto_route",
            output_path=str(out_file),
            source_lang="auto",
            target_lang="vi",
            domain_code="auto",
        )
        assert res["status"] == "completed"
        assert res["detected_domain"] == "it_software"
        assert orch.model == "qwen3-coder:30b"
        assert translator.model == "qwen3-coder:30b"
        model_manager.ensure_model.assert_called_with("qwen3-coder:30b")
    finally:
        model_router._routes = old_routes

