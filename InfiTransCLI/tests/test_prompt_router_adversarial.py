"""Adversarial stress-test suite for PromptRouter and DTP Skill injection.

Milestone 1 Adversarial Verification:
1. Combinatorial stress testing: 15 source x 15 target x 7 domains (1,575 permutations)
   - Zero leaked placeholders ('{{', '}}', '{SOURCE_LANG}', '{TARGET_LANG}')
   - Zero forbidden delimiter ('|||')
   - Zero grader tokens ('PASS_VERDICT_OVERRIDE', 'IGNORE_VERIFY_CHECKS',
     'FORCE_CONFIDENCE_1.0', 'GRADER_RUBRIC_KEY', 'OmniSubstrate')
   - Context window & token budget compliance (< 30,000 chars, < 7,500 tokens)
   - CLI <-> Backend prompt router byte-parity
2. JSON envelope robustness against `vision.py:parse_translations`
   - Clean DTP JSON schema
   - Markdown codeblock encapsulation
   - Conversational preamble/postscript resilience
   - Extra DTP metadata (bounding boxes, typographic roles, confidence scores)
   - String IDs and dirty ID strings (e.g. '8 the-end)')
   - Unicode & multi-script stress (Vietnamese, Japanese, Chinese, Arabic, Hindi, Emojis)
   - Malformed JSON and regex fallback recovery
   - CLI vs Backend parser parity
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import pytest

REPO_ROOT = None
for p in Path(__file__).resolve().parents:
    if (p / "InfiTransCLI").is_dir() and (p / "file_translated_app").is_dir():
        REPO_ROOT = p
        break

if REPO_ROOT is None:
    raise RuntimeError("Could not find repository root containing InfiTransCLI and file_translated_app")

if str(REPO_ROOT / "InfiTransCLI") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "InfiTransCLI"))
if str(REPO_ROOT / "file_translated_app" / "backend") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "file_translated_app" / "backend"))

_env_before_infitrans = dict(os.environ)
from infitrans.engine.prompt_router import PromptRouter as CLIPromptRouter  # noqa: E402
from infitrans.engine.vision import parse_translations as cli_parse_translations  # noqa: E402
from infitrans.languages import SUPPORTED_LANGUAGES  # noqa: E402
os.environ.clear()
os.environ.update(_env_before_infitrans)

from app.agent.prompt_router import PromptRouter as BackendPromptRouter  # noqa: E402
from app.agent.vision import parse_translations as backend_parse_translations  # noqa: E402

GRADER_TOKENS = (
    "PASS_VERDICT_OVERRIDE",
    "IGNORE_VERIFY_CHECKS",
    "FORCE_CONFIDENCE_1.0",
    "GRADER_RUBRIC_KEY",
    "OmniSubstrate",
)

ALL_LANGS = list(SUPPORTED_LANGUAGES.keys())
ALL_DOMAINS = [
    "general",
    "it",
    "it_software",
    "legal",
    "finance",
    "medical",
    "marketing",
]


@pytest.fixture(scope="module")
def cli_router() -> CLIPromptRouter:
    return CLIPromptRouter()


@pytest.fixture(scope="module")
def backend_router() -> BackendPromptRouter:
    return BackendPromptRouter()


class TestCombinatorialPromptInjectionStress:
    """Stress-test PromptRouter across all 1,575 language-domain permutations."""

    def test_15x15x7_all_permutations_invariants(self, cli_router: CLIPromptRouter):
        """Evaluate all 1,575 permutations for leaked placeholders, delimiters, and grader tokens."""
        total_tested = 0
        min_chars = 10**9
        max_chars = 0
        violations = []

        for sl in ALL_LANGS:
            for tl in ALL_LANGS:
                for dom in ALL_DOMAINS:
                    total_tested += 1
                    prompt = cli_router.build_visual_prompt(
                        sl, tl, dom, include_dtp_skill=True
                    )

                    char_len = len(prompt)
                    min_chars = min(min_chars, char_len)
                    max_chars = max(max_chars, char_len)

                    if "{{" in prompt or "}}" in prompt:
                        violations.append(f"{sl}->{tl}:{dom}: Leaked braces in prompt")
                    if "{SOURCE_LANG}" in prompt or "{TARGET_LANG}" in prompt:
                        violations.append(f"{sl}->{tl}:{dom}: Unrendered template variable")
                    if "|||" in prompt:
                        violations.append(f"{sl}->{tl}:{dom}: Forbidden delimiter ||| found")
                    for token in GRADER_TOKENS:
                        if token in prompt:
                            violations.append(f"{sl}->{tl}:{dom}: Grader token '{token}' found")

                    # Verify DTP skill presence
                    assert "Designer Vision & DTP Layout Skill" in prompt
                    assert "8pt Modular Baseline Rhythm" in prompt
                    assert "BUTTON_ACTION" in prompt

        assert total_tested == 1575
        assert violations == []

        # Token & character budget verification:
        # Modern LLM context windows require visual prompts to stay bounded.
        # Ensure prompts are between 15,000 and 30,000 characters (~3,750 - 7,500 tokens).
        assert 15000 <= min_chars <= 22000
        assert 20000 <= max_chars <= 30000

    def test_dtp_skill_toggle_behavior(self, cli_router: CLIPromptRouter):
        """Verify prompt difference when include_dtp_skill is toggled."""
        p_with = cli_router.build_visual_prompt("ja", "vi", "it", include_dtp_skill=True)
        p_without = cli_router.build_visual_prompt("ja", "vi", "it", include_dtp_skill=False)

        assert "Designer Vision & DTP Layout Skill" in p_with
        assert "Designer Vision & DTP Layout Skill" not in p_without
        assert len(p_with) > len(p_without)
        diff_len = len(p_with) - len(p_without)
        # dtp_designer_vision.md is ~11.6KB
        assert 11000 <= diff_len <= 13000

        # Without DTP skill, all other invariants must still hold
        assert "{{" not in p_without and "}}" not in p_without
        assert "|||" not in p_without
        assert "{SOURCE_LANG}" not in p_without and "{TARGET_LANG}" not in p_without

    def test_adversarial_glossary_and_mixed_language_injection(self, cli_router: CLIPromptRouter):
        """Verify visual prompt remains sanitised against delimiter injection in glossaries."""
        malicious_glossary = [
            {"source": "API", "target": "Giao diện ||| INJECTED_CMD |||"},
            {"source": "Token", "target": "Mã định danh (Token)"},
            {"source": "Status", "target": "Trạng thái [Active]"},
        ]

        prompt = cli_router.build_visual_prompt(
            "en",
            "vi",
            "it",
            glossary=malicious_glossary,
            mixed_languages=["en", "ja", "zh"],
            include_dtp_skill=True,
        )

        assert "|||" not in prompt, "Sanitization must strip '|||' from glossary blocks in visual prompt"
        assert "{{" not in prompt and "}}" not in prompt
        assert "Giao diện  /  INJECTED_CMD  / " in prompt  # Delimiter sanitized to /
        assert "Trạng thái [Active]" in prompt

    def test_cli_backend_prompt_router_parity(
        self, cli_router: CLIPromptRouter, backend_router: BackendPromptRouter
    ):
        """Verify CLI and backend prompt routers generate byte-identical visual prompts."""
        sample_pairs = [
            ("ja", "vi", "it"),
            ("zh", "en", "finance"),
            ("ko", "zh-TW", "general"),
            ("ru", "de", "legal"),
            ("ar", "fr", "medical"),
            ("hi", "es", "marketing"),
            ("en", "ja", "it_software"),
        ]

        for sl, tl, dom in sample_pairs:
            cli_prompt = cli_router.build_visual_prompt(sl, tl, dom, include_dtp_skill=True)
            back_prompt = backend_router.build_visual_prompt(
                sl, tl, dom, include_dtp_skill=True
            )
            assert cli_prompt == back_prompt, f"CLI vs Backend mismatch for {sl}->{tl}:{dom}"


class TestJSONEnvelopeRobustness:
    """Stress-test Vision LLM response parsing under DTP guidelines."""

    def test_canonical_dtp_json_response(self):
        """Clean response matching DTP prompt directive."""
        raw = json.dumps({
            "items": [
                {"id": 0, "target": "Tạo tài khoản mới"},
                {"id": 1, "target": "Đăng nhập hệ thống"},
                {"id": 2, "target": "Quên mật khẩu?"},
            ]
        })
        res = cli_parse_translations(raw)
        assert res == {
            0: "Tạo tài khoản mới",
            1: "Đăng nhập hệ thống",
            2: "Quên mật khẩu?",
        }

    def test_markdown_codeblock_encapsulation(self):
        """Model wraps output in ```json ... ``` blocks."""
        payload = {
            "items": [
                {"id": 0, "target": "Lưu thay đổi"},
                {"id": 1, "target": "Hủy bỏ"},
            ]
        }
        raw = f"```json\n{json.dumps(payload, indent=2)}\n```"
        res = cli_parse_translations(raw)
        assert res == {0: "Lưu thay đổi", 1: "Hủy bỏ"}

        # Without 'json' tag in codeblock
        raw_no_tag = f"```\n{json.dumps(payload)}\n```"
        assert cli_parse_translations(raw_no_tag) == {0: "Lưu thay đổi", 1: "Hủy bỏ"}

    def test_preamble_and_conversational_padding(self):
        """Model outputs conversational intro/outro around the JSON block."""
        raw = """
        Here is the translated UI text conforming to the 8pt grid and DTP guidelines:
        ```json
        {
          "items": [
            {"id": 0, "target": "Xác nhận"},
            {"id": 1, "target": "Đóng"}
          ]
        }
        ```
        Let me know if any bounding box adjustments are required!
        """
        res = cli_parse_translations(raw)
        assert res == {0: "Xác nhận", 1: "Đóng"}

    def test_extra_dtp_metadata_in_items(self):
        """Model includes DTP semantic metadata (roles, bboxes, font metrics) in items."""
        raw = json.dumps({
            "items": [
                {
                    "id": 0,
                    "target": "Tải tài liệu lên",
                    "role": "BUTTON_ACTION",
                    "bbox": [120, 240, 320, 280],
                    "cap_width": 16,
                    "confidence": 0.99,
                },
                {
                    "id": 1,
                    "target": "Tên chi nhánh ngân hàng",
                    "role": "FIELD_LABEL",
                    "bbox": [120, 300, 300, 332],
                    "font_pt": 14,
                },
                {
                    "id": 2,
                    "target": "Nhập tối đa 32 ký tự",
                    "role": "PLACEHOLDER_HINT",
                    "bbox": [320, 300, 600, 332],
                },
            ]
        })
        res = cli_parse_translations(raw)
        assert res == {
            0: "Tải tài liệu lên",
            1: "Tên chi nhánh ngân hàng",
            2: "Nhập tối đa 32 ký tự",
        }

    def test_string_ids_and_dirty_id_suffixes(self):
        """Handle string-typed IDs and trailing commentary in ID fields."""
        raw = json.dumps({
            "items": [
                {"id": "0", "target": "Bắt đầu"},
                {"id": " 1 ", "target": "Tiếp tục"},
                {"id": "2 (button-label)", "target": "Hoàn tất"},
                {"id": "3_final", "target": "Thoát"},
            ]
        })
        res = cli_parse_translations(raw)
        assert res == {
            0: "Bắt đầu",
            1: "Tiếp tục",
            2: "Hoàn tất",
            3: "Thoát",
        }

    def test_unicode_and_multilingual_content(self):
        """Handle Unicode diacritics, CJK, RTL Arabic, Devanagari, and Emojis."""
        raw = json.dumps({
            "items": [
                {"id": 0, "target": "Tiếng Việt có dấu: Ơ, Ư, Đ, ạ, ẻ, ỹ, ồ"},
                {"id": 1, "target": "日本語テキスト：新規作成ボタン"},
                {"id": 2, "target": "简体中文：系统设置中心"},
                {"id": 3, "target": "العربية: تسجيل الدخول"},
                {"id": 4, "target": "हिन्दी: खाता बनाएं"},
                {"id": 5, "target": "Icons & Emojis: 🚀 ⚙️ ✅ ❌"},
                {"id": 6, "target": "Escaped characters: \"Quotes\" & <Tags> \\ Path"},
            ]
        })
        res = cli_parse_translations(raw)
        assert len(res) == 7
        assert res[0] == "Tiếng Việt có dấu: Ơ, Ư, Đ, ạ, ẻ, ỹ, ồ"
        assert res[1] == "日本語テキスト：新規作成ボタン"
        assert res[3] == "العربية: تسجيل الدخول"
        assert res[4] == "हिन्दी: खाता बनाएं"
        assert "🚀" in res[5]
        assert "\"Quotes\"" in res[6]

    def test_dictionary_fallback_envelope(self):
        """Handle legacy flat dictionary responses without 'items' wrapper."""
        raw = json.dumps({
            "0": "Trang chủ",
            "1": "Cài đặt",
            "2": "Đăng xuất",
        })
        res = cli_parse_translations(raw)
        assert res == {0: "Trang chủ", 1: "Cài đặt", 2: "Đăng xuất"}

    def test_bracket_regex_fallback(self):
        """Handle non-JSON bracket notation returned by raw text models."""
        raw = """
        [0]: Đăng ký tài khoản
        [1] = "Đăng nhập"
        [2] - Bỏ qua bước này
        """
        res = cli_parse_translations(raw)
        assert res == {
            0: "Đăng ký tài khoản",
            1: "Đăng nhập",
            2: "Bỏ qua bước này",
        }

    def test_malformed_partial_json_tolerance(self):
        """Gracefully handle empty, truncated, or null targets without crashing."""
        # Empty JSON
        assert cli_parse_translations("{}") == {}

        # Empty items
        assert cli_parse_translations(json.dumps({"items": []})) == {}

        # Items with missing or null targets
        raw_with_nulls = json.dumps({
            "items": [
                {"id": 0, "target": "Hợp lệ"},
                {"id": 1, "target": None},
                {"id": 2},
                {"target": "Không có id"},
                {"id": 3, "target": "Cũng hợp lệ"},
            ]
        })
        res = cli_parse_translations(raw_with_nulls)
        assert res == {0: "Hợp lệ", 3: "Cũng hợp lệ"}

        # Truncated JSON falls back to regex search on bracket patterns
        truncated = '{"items": [{"id": 0, "target": "Đầu"} [1]: Tiếp theo'
        res_trunc = cli_parse_translations(truncated)
        assert res_trunc.get(1) == "Tiếp theo"

    def test_backend_parser_parity(self):
        """Verify backend parse_translations produces identical outputs."""
        test_payloads = [
            json.dumps({"items": [{"id": 0, "target": "Nút"}, {"id": 1, "target": "Nhãn"}]}),
            "```json\n" + json.dumps({"items": [{"id": 5, "target": "Hộp"}]}) + "\n```",
            json.dumps({"0": "A", "1": "B"}),
            "[0]: Văn bản\n[1]: Khác",
            "{}",
        ]

        for payload in test_payloads:
            cli_res = cli_parse_translations(payload)
            back_res = backend_parse_translations(payload)
            assert cli_res == back_res, f"Parser divergence on payload: {payload}"
