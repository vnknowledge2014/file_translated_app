"""Tests for System-1 engine, Blended Confidence QE, Auto-Domain, and Section-Hash Pairing in file_translated_app."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from app.agent.confidence import score_segment
from app.agent.pairing import (
    compute_pairing_record,
    parse_markdown_sections,
    parse_pairing_yaml,
    render_pairing_yaml,
    verify_pairing,
)
from app.agent.prompt_router import PromptRouter
from app.agent.system1 import normalized_entropy_confidence


def test_app_system1_and_confidence_blending():
    assert normalized_entropy_confidence([1.0, 0.0]) == 1.0
    assert normalized_entropy_confidence([0.5, 0.5]) == 0.0

    seg = {
        "text": "<tag1>重要</tag1>な契約条項です。",
        "translated_text": "Đây là điều khoản hợp đồng <tag1>quan trọng</tag1>.",
    }
    with patch("app.agent.system1.system1_engine.evaluate_translation_pair") as mock_qe:
        mock_qe.return_value = {"semantic_score": 0.90, "answer_confidence": 0.85}
        s = score_segment(seg, domain_code="legal", source_lang="ja", use_system1=True)
        assert s == pytest.approx(0.94, abs=0.02)

    router = PromptRouter()
    domain, conf = router.detect_domain(
        [{"text": "Kubernetes API server endpoint and database schema."}]
    )
    assert domain == "it_software"
    assert conf > 0.0


def test_app_pairing_roundtrip():
    src = "# Title\nHello world.\n\n## Details\nMore text.\n"
    tgt = "# Tiêu đề\nXin chào thế giới.\n\n## Chi tiết\nThêm văn bản.\n"
    secs = parse_markdown_sections(src)
    assert len(secs) == 2

    rec = compute_pairing_record(src, tgt, "doc.md", "doc_vi.md")
    yaml_str = render_pairing_yaml(rec)
    parsed = parse_pairing_yaml(yaml_str)
    diff = verify_pairing(src, tgt, sidecar=parsed)
    assert diff.passed is True
    assert diff.unchanged_indices == [0, 1]


def test_app_commonmark_fence_and_duplicate_subsection_exact_index():
    from app.agent.pairing import plan_incremental_sections

    md = (
        "# Section 1\n"
        "````markdown\n"
        "```python\n"
        "# Inner comment not a heading\n"
        "````\n"
        "## Section 2\n"
        "Text.\n"
    )
    secs = parse_markdown_sections(md)
    assert len(secs) == 2

    dup_src = "## A\n### Notes\nSame.\n## B\n### Notes\nSame.\n"
    dup_tgt = "## A\n### Ghi chú A\nKhác A.\n## B\n### Ghi chú B\nKhác B.\n"
    rec = compute_pairing_record(dup_src, dup_tgt)
    _, reusable = plan_incremental_sections(dup_src, dup_tgt, rec)
    assert "Ghi chú A" in reusable[1]
    assert "Ghi chú B" in reusable[3]

