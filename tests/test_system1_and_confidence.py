"""Tests for System-1 Calibrated Decision Engine (`system1.py`), Auto-Domain, and Blended Confidence QE."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from infitrans.engine.confidence import classify_segments, score_segment
from infitrans.engine.prompt_router import PromptRouter
from infitrans.engine.system1 import (
    System1Engine,
    confidence_level,
    normalized_entropy_confidence,
)


def test_normalized_entropy_confidence_properties():
    # Uniform distribution -> 0.0 confidence
    assert normalized_entropy_confidence([0.25, 0.25, 0.25, 0.25]) == 0.0
    assert normalized_entropy_confidence({"a": 0.5, "b": 0.5}) == 0.0

    # Point-mass distribution -> 1.0 confidence
    assert normalized_entropy_confidence([1.0, 0.0, 0.0]) == 1.0
    assert normalized_entropy_confidence({"yes": 1.0, "no": 0.0}) == 1.0

    # Skewed distribution -> intermediate high confidence
    c = normalized_entropy_confidence({"it": 0.90, "general": 0.05, "legal": 0.05})
    assert 0.60 < c < 1.0
    assert confidence_level(c) in ("medium", "high")


def test_openjev_backend_mock_systemone_protocol():
    fake_response = {
        "answers": {
            "semantic_fidelity": {
                "score": 2.7,
                "distribution": {
                    "mistranslated": 0.0,
                    "partial": 0.1,
                    "accurate": 0.2,
                    "exact": 0.7,
                },
            },
            "fluency": {
                "score": 1.9,
                "distribution": {"broken": 0.0, "awkward": 0.1, "natural": 0.9},
            },
            "terminology_ok": {"true": 0.95, "false": 0.05},
        },
        "answer_confidence": {
            "semantic_fidelity": 0.88,
            "fluency": 0.91,
            "terminology_ok": 0.85,
        },
    }

    class _DummyResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self):
            return json.dumps(fake_response).encode("utf-8")

    engine = System1Engine(backend_mode="openjev", url="http://localhost:8090")
    with patch("urllib.request.urlopen", return_value=_DummyResp()) as mock_open:
        qe = engine.evaluate_translation_pair(
            source="サーバーの設計書を更新しました。",
            target="Đã cập nhật tài liệu thiết kế máy chủ.",
            domain_code="it_software",
            source_lang="ja",
        )
        assert mock_open.called
        assert 0.85 <= qe["semantic_score"] <= 1.0
        assert qe["answer_confidence"] == pytest.approx(0.88, abs=0.02)
        assert qe["confidence_level"] == "high"


def test_blended_confidence_scoring_and_structural_guardrails():
    seg_good = {
        "text": "<tag1>重要</tag1>な契約条項です。",
        "translated_text": "Đây là điều khoản hợp đồng <tag1>quan trọng</tag1>.",
    }
    seg_mistranslated = {
        "text": "本契約は直ちに解除される。",
        "translated_text": "Hợp đồng này được gia hạn mãi mãi.",
    }
    seg_broken_tags = {
        "text": "<tag1>重要</tag1>な契約条項です。",
        "translated_text": "Đây là điều khoản hợp đồng quan trọng.",
    }

    with patch(
        "infitrans.engine.system1.system1_engine.evaluate_translation_pair"
    ) as mock_qe:
        # 1. Good translation -> high surface (1.0) + high semantic (0.95)
        mock_qe.return_value = {"semantic_score": 0.95, "answer_confidence": 0.92}
        s1 = score_segment(seg_good, domain_code="legal", source_lang="ja", use_system1=True)
        assert s1 == pytest.approx(0.97, abs=0.02)
        assert seg_good["semantic_confidence"] == 0.95

        # 2. Semantically mistranslated (surface=1.0, but System-1 catches mistranslation=0.15)
        mock_qe.return_value = {"semantic_score": 0.15, "answer_confidence": 0.90}
        s2 = score_segment(
            seg_mistranslated, domain_code="legal", source_lang="ja", use_system1=True
        )
        # 0.4 * 1.0 + 0.6 * 0.15 = 0.49 (flagged as LOW confidence!)
        assert s2 == pytest.approx(0.49, abs=0.02)

        # 3. Broken inline tags -> hard structural cap prevents System-1 from inflating score
        mock_qe.return_value = {"semantic_score": 0.98, "answer_confidence": 0.95}
        s3 = score_segment(
            seg_broken_tags, domain_code="legal", source_lang="ja", use_system1=True
        )
        assert s3 <= 0.60

    buckets = classify_segments(
        [seg_good, seg_mistranslated],
        domain_code="legal",
        source_lang="ja",
        use_system1=False,
    )
    assert buckets["stats"]["total"] == 2


def test_auto_domain_detection_offline_and_router():
    router = PromptRouter()
    it_segments = [
        {"text": "Kubernetes API server endpoint latency and OAuth token payload schema."},
        {"text": "データベースのスキーマとマイクロサービスのデプロイ設計書。"},
    ]
    domain, conf = router.detect_domain(it_segments)
    assert domain == "it_software"
    assert conf > 0.0

    legal_segments = [
        {"text": "This confidentiality agreement and arbitration clause shall be governed by law."},
        {"text": "第1条 甲および乙は損害賠償および合意管轄について合意する。"},
    ]
    domain_leg, _ = router.detect_domain(legal_segments)
    assert domain_leg == "legal"


def test_multimodal_visual_qa_evaluation():
    fake_vqa = {
        "answers": {
            "layout_preserved": {"true": 0.92, "false": 0.08},
            "visual_quality": {"score": 2.8, "distribution": {"corrupted": 0.0, "degraded": 0.05, "good": 0.1, "pixel_faithful": 0.85}},
        },
        "answer_confidence": {"layout_preserved": 0.84, "visual_quality": 0.89},
    }

    class _DummyResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self):
            return json.dumps(fake_vqa).encode("utf-8")

    engine = System1Engine(backend_mode="openjev", url="http://localhost:8090")
    with patch("urllib.request.urlopen", return_value=_DummyResp()):
        res = engine.evaluate_visual_qa(b"fake_png_src", b"fake_png_out")
        assert res["passed"] is True
        assert res["score"] >= 0.85


def test_laya_onnx_backend_masked_mean_pooling_no_layernorm_collapse():
    import numpy as np
    from infitrans.engine.system1 import LayaOnnxBackend

    backend = LayaOnnxBackend("dummy.onnx")

    class _FakeEnc:
        ids = [101, 202, 303, 404]

    class _FakeTokenizer:
        def encode(self, text: str):
            enc = _FakeEnc()
            enc.ids = [ord(c) for c in (text[:8] or "a")]
            return enc

    class _FakeSession:
        def run(self, _, feed):
            ids = feed["input_ids"]  # shape [1, seq_len]
            seq_len = ids.shape[1]
            # Construct a LayerNorm-like hidden state [1, seq_len, 4] where mean over axis=-1 is 0.0!
            base_vec = np.array([1.0, -1.0, 2.0, -2.0], dtype=np.float32)
            if int(ids[0, 0]) % 2 == 0:
                base_vec = np.array([2.0, -2.0, 1.0, -1.0], dtype=np.float32)
            hidden = np.tile(base_vec, (1, seq_len, 1))
            return [hidden]

    backend._tokenizer = _FakeTokenizer()
    backend._session = _FakeSession()

    is_scalar, vec = backend._encode_representation("Hello world")
    assert is_scalar is False
    assert vec.shape == (4,)
    # Must NOT collapse to zero vector even though sum(vec) == 0 along hidden_dim
    assert np.linalg.norm(vec) == pytest.approx(1.0, abs=1e-5)

    out = backend.evaluate(
        prompt="Source text\nTarget text",
        questions={
            "q1": {
                "type": "noul",
                "question": "Is it accurate?",
            }
        },
    )
    assert "q1" in out
    assert 0.0 <= out["q1"].value <= 1.0


def test_classify_segments_batched_system1_skips_cache_hits_and_hard_caps():
    segments = [
        {"text": f"サーバー設定項目 {i} です。", "translated_text": f"Mục cấu hình máy chủ {i}."}
        for i in range(18)
    ]
    # Mark 1 segment as cache_hit and 1 segment with broken tags (hard_cap=0.60)
    segments[0]["cache_hit"] = True
    segments[1]["text"] = "<tag1>重要</tag1>な項目です。"
    segments[1]["translated_text"] = "Mục bị mất thẻ."

    fake_batch_resp = {
        "answers": {
            **{
                f"s{i}_sem": {
                    "score": 2.7,
                    "distribution": {
                        "mistranslated": 0.0,
                        "partial": 0.1,
                        "accurate": 0.2,
                        "exact": 0.7,
                    },
                }
                for i in range(2, 18)
            },
            **{
                f"s{i}_term": {"true": 0.95, "false": 0.05}
                for i in range(2, 18)
            },
        },
    }

    class _DummyBatchResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self):
            return json.dumps(fake_batch_resp).encode("utf-8")

    engine = System1Engine(backend_mode="openjev", url="http://localhost:8090")
    with (
        patch("infitrans.engine.system1.system1_engine", engine),
        patch("urllib.request.urlopen", return_value=_DummyBatchResp()) as mock_http,
    ):
        res = classify_segments(
            segments, domain_code="general", source_lang="ja", use_system1=True
        )
        # 18 total - 1 cache_hit - 1 hard_cap = 16 eligible segments -> packed into 1 HTTP request!
        assert mock_http.call_count == 1
        assert res["stats"]["total"] == 18
        assert segments[0]["confidence"] == 1.0
        assert segments[1]["confidence"] <= 0.60
        assert segments[2]["semantic_confidence"] > 0.85


def test_parse_systemone_response_numeric_index_keys_and_score_range():
    from infitrans.engine.system1 import _parse_systemone_response

    questions = {
        "q_idx": {
            "type": "score",
            "question": "Rate quality",
            "scale": ["bad", "ok", "good", "great"],
        },
        "q_unit": {
            "type": "score",
            "question": "Rate unit score",
            "scale": ["bad", "ok", "good", "great"],
        },
    }
    raw = {
        "answers": {
            "q_idx": {
                # String-indexed keys "0".."3" without explicit "score"
                "distribution": {"0": 0.0, "1": 0.0, "2": 0.2, "3": 0.8},
            },
            "q_unit": {
                # Score already in [0, 1] without distribution
                "score": 0.85,
            },
        },
        "answer_confidence": {},
    }
    parsed = _parse_systemone_response(questions, raw)
    # Expected value: (2 * 0.2 + 3 * 0.8) / 3 = 2.8 / 3 = 0.9333
    assert parsed["q_idx"].normalized_score == pytest.approx(2.8 / 3.0, abs=1e-3)
    assert parsed["q_idx"].confidence > 0.5
    assert parsed["q_unit"].normalized_score == pytest.approx(0.85, abs=1e-3)


def test_m18_laya_serve_vega_u_conformal_and_legend():
    from infitrans.engine.system1 import (
        LAYA_SERVE_VEGA_HEAD_MAX_LEN,
        LayaServeBackend,
    )

    with pytest.raises(ValueError):
        LayaServeBackend("https://laya.example.com", min_confidence=1.5)
    with pytest.raises(ValueError):
        LayaServeBackend("https://laya.example.com", max_len=32)

    backend = LayaServeBackend(
        "https://laya.example.com",
        api_key="laya-secret",
        model="vega",
        min_confidence=0.7,
        max_len=73_728,
    )
    assert backend.head_max_len == LAYA_SERVE_VEGA_HEAD_MAX_LEN
    assert backend.endpoint == "https://laya.example.com/v1/systemone"

    fake_resp_body = {
        "model": "vega",
        "routing": {"model": "laya-serve:vega"},
        "usage": {
            "total_input_tokens": 512,
            "total_output_tokens": 0,
            "truncated": True,
            "state_tokens_dropped": 24,
        },
        "answers": {
            "route_choice": {
                "type": "choice",
                "choice": "legal",
                "probabilities": {"legal": 0.62, "general": 0.38},
                "confidence": 0.50,
                "answer_confidence": 0.62,
                "prediction_set": ["legal", "general"],
                "abstain": False,
                "route": "review",
                "route_reason": "multi_label_set",
                "unbound": False,
            },
            "rubric_obj": {
                "type": "score",
                "score": 2.6,
                "distribution": {"0": 0.0, "1": 0.1, "2": 0.2, "3": 0.7},
                "legend": {"3": "publication ready"},
                "answer_confidence": 0.89,
            },
            "rubric_str": {
                "type": "score",
                "score": 2.0,
                "distribution": {"0": 0.0, "1": 0.0, "2": 1.0, "3": 0.0},
                "legend": "good alignment",
                "unbound": True,
            },
        },
    }
    captured: list[tuple[str, dict[str, str], dict[str, object]]] = []

    class _DummyResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self):
            return json.dumps(fake_resp_body).encode("utf-8")

    def _fake_urlopen(req, timeout=5.0):
        hdrs = {k.lower(): v for k, v in req.header_items()}
        captured.append((req.full_url, hdrs, json.loads(req.data.decode("utf-8"))))
        return _DummyResp()

    with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
        ans = backend.evaluate(
            '{"doc":"contract"}',
            {
                "route_choice": {"type": "choice", "criteria": {"legal": "Legal", "general": "Gen"}},
                "rubric_obj": {"type": "score", "scale": ["0", "1", "2", "3"]},
                "rubric_str": {"type": "score", "scale": ["0", "1", "2", "3"]},
            },
        )

    assert len(captured) == 1
    url, hdrs, body = captured[0]
    assert url == "https://laya.example.com/v1/systemone"
    assert hdrs["authorization"] == "Bearer laya-secret"
    assert body["model"] == "vega"
    assert body["state"] == {"doc": "contract"}
    assert body["min_confidence"] == 0.7
    assert body["max_len"] == 73_728

    assert ans["route_choice"].confidence == 0.62
    assert ans["route_choice"].prediction_set == ["legal", "general"]
    assert ans["route_choice"].abstain is False
    assert ans["route_choice"].route == "review"
    assert ans["route_choice"].route_reason == "multi_label_set"
    assert ans["rubric_obj"].legend == {"3": "publication ready"}
    assert ans["rubric_str"].legend == {"selected": "good alignment"}
    assert ans["rubric_str"].unbound is True
    assert backend.last_batch_meta["routing_model"] == "laya-serve:vega"
    assert backend.last_batch_meta["input_tokens"] == 512
    assert backend.last_batch_meta["truncated"] is True
    assert backend.last_batch_meta["state_tokens_dropped"] == 24


def test_m18_gemini_decisions_v2_x_goog_api_key_and_jev_lts():
    from infitrans.engine.system1 import GeminiDecisionsBackend, JevLtsBackend

    gemini = GeminiDecisionsBackend(
        "https://generativelanguage.googleapis.com",
        api_key="AIzaTestKey",
    )
    assert gemini.endpoint == "https://generativelanguage.googleapis.com/v1beta/decisions"
    assert gemini.model == "gemini-decision-2"

    too_many = {f"q{i}": {"type": "noul", "question": "ok?"} for i in range(1001)}
    with pytest.raises(ValueError):
        gemini.evaluate("state", too_many)

    captured: list[tuple[str, dict[str, str], dict[str, object]]] = []

    class _DummyResp:
        def __init__(self, payload: dict[str, object]) -> None:
            self._payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self):
            return json.dumps(self._payload).encode("utf-8")

    responses = [
        {
            "model": "gemini-decision-2",
            "usage": {"total_input_tokens": 144, "total_output_tokens": 0},
            "answers": {
                "safe_ok": {"type": "noul", "noul": 0.91, "answer_confidence": 0.91},
            },
        },
        {
            "model": "jev-1.16.0",
            "usage": {"input_tokens": 88, "output_tokens": 0},
            "answers": {
                "safe_ok": {"true": 0.88, "abstain": False, "route": "auto"},
            },
        },
    ]

    def _fake_urlopen(req, timeout=5.0):
        hdrs = {k.lower(): v for k, v in req.header_items()}
        captured.append((req.full_url, hdrs, json.loads(req.data.decode("utf-8"))))
        return _DummyResp(responses.pop(0))

    jev = JevLtsBackend("https://api.typesafe.ai", api_key="jev-key")
    assert jev.model == "jev-1.16.0"
    assert jev.endpoint == "https://api.typesafe.ai/v1/systemone"

    with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
        g_out = gemini.evaluate(
            "Verify release readiness",
            {"safe_ok": {"type": "noul", "question": "Is release ready?"}},
        )
        j_out = jev.evaluate(
            "Verify release readiness",
            {"safe_ok": {"type": "noul", "question": "Is release ready?"}},
        )

    assert len(captured) == 2
    g_url, g_hdrs, g_body = captured[0]
    assert g_url == "https://generativelanguage.googleapis.com/v1beta/decisions"
    assert g_hdrs["x-goog-api-key"] == "AIzaTestKey"
    assert "authorization" not in g_hdrs
    assert g_body["input"] == "Verify release readiness"
    assert g_body["model"] == "gemini-decision-2"
    assert g_out["safe_ok"].value == 0.91
    assert gemini.last_batch_meta["input_tokens"] == 144

    j_url, j_hdrs, j_body = captured[1]
    assert j_url == "https://api.typesafe.ai/v1/systemone"
    assert j_hdrs["authorization"] == "Bearer jev-key"
    assert j_body["model"] == "jev-1.16.0"
    assert j_body["state"] == "Verify release readiness"
    assert j_out["safe_ok"].route == "auto"


def test_m18_wave_r1_wire_helpers_defaults_and_offline_onnx_criteria():
    from infitrans.engine.system1 import (
        LayaOnnxBackend,
        OfflineHeuristicBackend,
        _encode_wire_input,
        _encode_wire_questions,
        _parse_systemone_response,
    )

    assert _encode_wire_input('{"a": 1}') == {"a": 1}
    assert _encode_wire_input("[1, 2]") == [1, 2]
    assert _encode_wire_input("{not valid json") == "{not valid json"
    assert _encode_wire_input("plain text") == "plain text"

    wire_qs = _encode_wire_questions(
        {
            "c": {"type": "choice", "question": "Pick", "criteria": {"a": "A"}},
            "s": {"type": "score", "instructions": "Rate", "criteria": ["low", "high"]},
            "n": {
                "type": "noul",
                "instructions": "Ok?",
                "criteria": {"true": "Yes", "false": "No"},
            },
        }
    )
    assert wire_qs["c"] == {"type": "choice", "instructions": "Pick", "criteria": {"a": "A"}}
    assert wire_qs["s"] == {"type": "score", "instructions": "Rate", "criteria": ["low", "high"]}
    assert wire_qs["n"] == {
        "type": "noul",
        "instructions": "Ok?",
        "criteria": {"true": "Yes", "false": "No"},
    }

    assert System1Engine(backend_mode="laya_serve")._resolve_effective_model() == (
        "convaiinnovations/laya"
    )
    assert System1Engine(backend_mode="jev_lts")._resolve_effective_model() == "jev-1.16.0"
    assert (
        System1Engine(backend_mode="gemini_decision_1")._resolve_effective_model()
        == "gemini-decision-1"
    )
    assert (
        System1Engine(backend_mode="gemini_decisions")._resolve_effective_model()
        == "gemini-decision-2"
    )
    assert (
        System1Engine(backend_mode="laya_serve", model="vega")._resolve_effective_model()
        == "vega"
    )

    meta_out: dict[str, object] = {}
    parsed = _parse_systemone_response(
        {"s": {"type": "score", "criteria": ["bad", "ok", "good"]}},
        {
            "model": "custom-echo",
            "answers": {"s": {"score": 1.6, "distribution": {"0": 0.1, "1": 0.2, "2": 0.7}}},
        },
        meta_out=meta_out,
    )
    assert parsed["s"].value == 1.6
    assert parsed["s"].normalized_score == pytest.approx(0.8, abs=1e-3)
    assert meta_out["model"] == "custom-echo"

    # LOW-3: OfflineHeuristicBackend respects score criteria list and noul criteria dict
    offline = OfflineHeuristicBackend()
    off_ans = offline.evaluate(
        "critical leak detected unsafe export violation",
        {
            "sc": {"type": "score", "instructions": "Rate", "criteria": ["low", "mid", "high"]},
            "no": {
                "type": "noul",
                "instructions": "Safe?",
                "criteria": {
                    "true": "approved compliant clean",
                    "false": "critical leak unsafe violation",
                },
            },
        },
    )
    assert set(off_ans["sc"].probabilities.keys()) == {"low", "mid", "high"}
    assert off_ans["no"].value < 0.5

    # LOW-3: LayaOnnxBackend accepts score criteria list and noul criteria dict
    onnx = LayaOnnxBackend("dummy.onnx")
    onnx._ensure_loaded = lambda: True  # type: ignore[method-assign]
    onnx._session = object()
    onnx._tokenizer = object()
    seen_candidates: list[str] = []

    def _fake_logit(anchor: str, candidate: str) -> float:
        seen_candidates.append(candidate)
        return 1.2 if "Yes (true)" in candidate else 0.3

    onnx._pair_logit = _fake_logit  # type: ignore[method-assign]
    onnx_ans = onnx.evaluate(
        "doc",
        {
            "sc": {"type": "score", "instructions": "Rate", "criteria": ["bad", "good"]},
            "no": {
                "type": "noul",
                "instructions": "Safe?",
                "criteria": {"true": "Safe route", "false": "Unsafe route"},
            },
        },
    )
    assert set(onnx_ans["sc"].probabilities.keys()) == {"bad", "good"}
    assert any("Yes (true): Safe route" in c for c in seen_candidates)
    assert any("No (false): Unsafe route" in c for c in seen_candidates)


def test_m18_wave_r3_strict_parse_and_all_mode_effective_models(tmp_path):
    from infitrans.engine.system1 import OpenJevBackend, _parse_systemone_response

    # MEDIUM-R2-2: strict=True fails closed on missing/malformed bodies and answers
    for bad_body in (
        {"status": "ok"},
        {"answers": {}},
        {"answers": {"q1": None}},
        {"answers": {"q1": {}}},
        {"answers": {"q1": {"type": "noul", "noul": "bad"}}},
    ):
        with pytest.raises(ValueError):
            _parse_systemone_response(
                {"q1": {"type": "noul", "instructions": "Ok?"}},
                bad_body,
                strict=True,
            )

    with pytest.raises(ValueError):
        _parse_systemone_response(
            {"c1": {"type": "choice", "criteria": {"a": "A", "b": "B"}}},
            {"answers": {"c1": {}}},
            strict=True,
        )
    with pytest.raises(ValueError):
        _parse_systemone_response(
            {"s1": {"type": "score", "criteria": ["1", "2"]}},
            {"answers": {"s1": {"unexpected": 1}}},
            strict=True,
        )

    class _BadResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self):
            return b'{"status":"ok"}'

    client = OpenJevBackend("https://laya.local")
    with patch("urllib.request.urlopen", return_value=_BadResp()):
        with pytest.raises(ValueError):
            client.evaluate("hello", {"q1": {"type": "noul", "instructions": "Ok?"}})

    # LOW-R2-2b: _resolve_effective_model and receptron_laya routing
    assert (
        System1Engine(backend_mode="receptron_laya")._resolve_effective_model()
        == "convaiinnovations/laya"
    )
    assert System1Engine(backend_mode="jev")._resolve_effective_model() == "jev-latest"
    assert System1Engine(backend_mode="off")._resolve_effective_model() == "offline-heuristic"
    assert System1Engine(backend_mode="onnx")._resolve_effective_model() == "laya-onnx"
    assert (
        System1Engine(backend_mode="auto", url="", onnx_path="")._resolve_effective_model()
        == "offline-heuristic"
    )
    assert (
        System1Engine(
            backend_mode="auto", url="https://openjev.local", onnx_path=""
        )._resolve_effective_model()
        == "openjev-latest"
    )
    onnx_file = tmp_path / "laya.onnx"
    onnx_file.write_bytes(b"fake-onnx")
    assert (
        System1Engine(
            backend_mode="auto", url="", onnx_path=str(onnx_file)
        )._resolve_effective_model()
        == "laya-onnx"
    )

    class _OkResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self):
            return json.dumps(
                {
                    "answers": {
                        "q1": {"type": "noul", "noul": 0.85, "answer_confidence": 0.85}
                    }
                }
            ).encode("utf-8")

    eng_rec = System1Engine(backend_mode="receptron_laya", url="https://laya.local")
    assert eng_rec.is_calibrated_model_active() is True
    assert eng_rec.is_multimodal_active() is True
    with patch("urllib.request.urlopen", return_value=_OkResp()) as mock_url:
        out = eng_rec.evaluate("state", {"q1": {"type": "noul", "instructions": "Ok?"}})
        assert mock_url.called
        assert out["q1"].value == 0.85
        assert eng_rec.last_batch_meta["model"] == "convaiinnovations/laya"


