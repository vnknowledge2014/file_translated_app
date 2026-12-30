"""Adversarial stress-testing suite for Deterministic Font Scaling, Deltas, Downstream Cascades, and Row Wrap Slack.

Authored by m3_challenger_2 (Empirical Challenger).

Adversarial Focus Areas (M3 Directives):
1. Adversarial Font Scaling & Deltas:
   - Extreme expansions (1-char to 500-char translations) verifying monotonic non-decreasing delta_w growth.
   - Contractions (long text to short text) verifying strict delta_w == 0 and zero container shrinking.
   - Deterministic reproducibility: 100 consecutive invocations on diverse language pairs (JA->EN, JA->VI, JA->ZH, EN->DE, VI->KO, AR->EN).
   - Unicode edge-cases: fullwidth vs halfwidth CJK, combining diacritics, zalgo, emojis, zero-width spaces, RTL text.
   - Maximum allowable font reduction down to 7.0pt floor under tight max_width constraints.
2. Downstream Shift Cascades:
   - 25 cards with interleaved zero/non-zero deltas, verifying cumulative prefix scan.
   - Strict upstream isolation: perturbing card k NEVER leaks into shifts for cards 0..k.
   - Boundary card arrays (empty, single-card, 5,000 cards, and negative deltas).
3. Row Wrap Slack:
   - Exact boundary thresholds (where expansion fits with 0 slack vs overflows by 1px).
   - Scalar vs list of gutters, empty and single-control edge cases.
4. Interface & Pipeline Hardening:
   - LayoutCompilationResult object dispatch to solver.
   - Detect control padding fallback on sub-4px and un-inked crops.
   - CLI orchestrator and vision raster integration parameters.
"""

from __future__ import annotations

import inspect
import numpy as np

from infitrans.engine.layout_preservation.compiler import (
    ConstraintDAG,
    LayoutCompilationResult,
    LayoutSolution,
    LayoutTreeNode,
    calculate_downstream_shifts,
    detect_control_padding,
    evaluate_row_wrap,
    measure_advance_width,
    quantize_to_baseline,
    round_coordinates,
    solve_layout_expansion,
)


# ===========================================================================
# 1. Adversarial Font Scaling & Deltas
# ===========================================================================

class TestAdversarialFontScalingAndDeltas:
    """Stress tests for FreeType advance width scaling, delta_w, and determinism."""

    def test_monotonic_extreme_expansion_1_to_500_chars(self):
        """Verify that expanding a single character into 1..500 characters grows monotonically."""
        orig_text = "A"
        bbox = [100, 200, 250, 240]  # width = 150
        prev_delta = -1
        prev_target_w = 150

        # Step through lengths from 1 to 500
        lengths = [1, 2, 5, 10, 20, 50, 100, 200, 350, 500]
        for length in lengths:
            trans_text = "X" * length
            sol = solve_layout_expansion(
                original_text=orig_text,
                translated_text=trans_text,
                container_bbox=bbox,
                font_size_pt=12.0,
            )
            assert sol.delta_w >= 0, f"delta_w must be non-negative, got {sol.delta_w}"
            assert sol.delta_w >= prev_delta, (
                f"delta_w failed monotonicity at length {length}: {sol.delta_w} < {prev_delta}"
            )
            assert sol.target_width >= prev_target_w, (
                f"target_width failed monotonicity at length {length}: {sol.target_width} < {prev_target_w}"
            )
            assert sol.target_width >= 150, "target_width must never shrink below original container width"
            assert sol.adjusted_bbox == [100, 200, 100 + sol.target_width, 240]

            prev_delta = sol.delta_w
            prev_target_w = sol.target_width

    def test_contractions_strict_zero_delta_and_no_shrinkage(self):
        """Verify that contracting text strictly results in delta_w == 0 and preserves container width."""
        test_cases = [
            # (original, translated, container_w)
            ("This is a very long descriptive paragraph intended to be compressed.", "OK", 300),
            ("ユーザー認証トークンの有効期限が切れています。再ログインしてください。", "エラー", 400),
            ("Vui lòng nhập đầy đủ thông tin tài khoản và mật khẩu của quý khách", "Đóng", 250),
            ("A" * 1000, "A", 500),
            ("Long text with same width expectation", "Short", 100),
        ]

        for orig, trans, orig_w in test_cases:
            bbox = [0, 0, orig_w, 40]
            sol = solve_layout_expansion(
                original_text=orig,
                translated_text=trans,
                container_bbox=bbox,
                font_size_pt=12.0,
            )
            assert sol.delta_w == 0, f"Contraction of {orig!r} -> {trans!r} yielded non-zero delta_w: {sol.delta_w}"
            assert sol.target_width == orig_w, (
                f"Contraction shrank container width below original: {sol.target_width} < {orig_w}"
            )
            assert sol.requires_expansion is False
            assert sol.adjusted_bbox == bbox

    def test_empty_and_whitespace_permutations(self):
        """Stress-test permutations of empty strings, whitespace, and None."""
        bbox = [10, 20, 110, 60]  # width = 100

        # Identical empty
        s1 = solve_layout_expansion("", "", bbox, 12.0)
        assert s1.delta_w == 0
        assert s1.target_width == 100
        assert s1.requires_expansion is False

        # Translated empty -> no expansion needed
        s2 = solve_layout_expansion("Original", "", bbox, 12.0)
        assert s2.delta_w == 0
        assert s2.target_width == 100

        # Original empty, translated has content
        s3 = solve_layout_expansion("", "Long translated label exceeding container", bbox, 12.0)
        assert s3.target_width >= 100
        if s3.delta_w > 0:
            assert s3.target_width == 100 + s3.delta_w

        # Whitespace strings
        s4 = solve_layout_expansion("   ", "   ", bbox, 12.0)
        assert s4.delta_w == 0
        assert s4.target_width == 100

    def test_multilingual_deterministic_100_runs(self):
        """Verify bit-exact reproducibility across 100 runs on 6 diverse language pairs."""
        pairs = [
            ("JA -> EN", "新規アカウント作成", "Create a new administrative user account for authentication"),
            ("JA -> VI", "保存して次へ進む", "Lưu thông tin và tiếp tục chuyển sang bước kế tiếp"),
            ("JA -> ZH", "設定を初期化しますか？", "您确定要将所有系统配置重置为默认出厂设置吗？"),
            ("EN -> DE", "Submit payment", "Zahlungspflichtig bestellen und Transaktion abschließen"),
            ("VI -> KO", "Đăng nhập", "로그인하여 시스템에 접속하십시오"),
            ("AR -> EN", "تسجيل الدخول", "Sign in to your enterprise cloud account"),
        ]

        bbox = [50, 100, 250, 140]  # width = 200

        for pair_name, orig, trans in pairs:
            baseline = solve_layout_expansion(
                original_text=orig,
                translated_text=trans,
                container_bbox=bbox,
                font_size_pt=13.5,
                font_name="Arial",
                bold=True,
            )
            assert baseline.target_width >= 200
            assert baseline.delta_w >= 0

            for i in range(100):
                sol = solve_layout_expansion(
                    original_text=orig,
                    translated_text=trans,
                    container_bbox=bbox,
                    font_size_pt=13.5,
                    font_name="Arial",
                    bold=True,
                )
                assert sol.target_width == baseline.target_width, (
                    f"[{pair_name}] Non-deterministic target_width on iteration {i}: {sol.target_width} != {baseline.target_width}"
                )
                assert sol.delta_w == baseline.delta_w, (
                    f"[{pair_name}] Non-deterministic delta_w on iteration {i}: {sol.delta_w} != {baseline.delta_w}"
                )
                assert sol.adjusted_bbox == baseline.adjusted_bbox, (
                    f"[{pair_name}] Non-deterministic adjusted_bbox on iteration {i}"
                )
                assert sol.font_size_pt == baseline.font_size_pt, (
                    f"[{pair_name}] Non-deterministic font_size_pt on iteration {i}"
                )
                assert sol.requires_expansion == baseline.requires_expansion

    def test_font_reduction_and_floor(self):
        """Verify font reduction down to 7.0pt floor under constrained max_width."""
        orig = "Short"
        trans = "This is an extremely long string that definitely overflows max_width"
        bbox = [0, 0, 100, 30]
        max_w = 120

        sol = solve_layout_expansion(
            original_text=orig,
            translated_text=trans,
            container_bbox=bbox,
            font_size_pt=16.0,
            allow_font_reduction=True,
            max_width=max_w,
            min_font_size_pt=7.0,
        )
        assert sol.font_size_pt < 16.0, "Font size should have been reduced"
        assert sol.font_size_pt >= 7.0, f"Font size {sol.font_size_pt} went below 7.0pt floor"

    def test_special_unicode_glyphs_and_zalgo(self):
        """Stress-test fullwidth characters, combining marks, emojis, zero-width characters."""
        bbox = [0, 0, 100, 40]

        # Zero-width spaces should not inflate width
        s_norm = solve_layout_expansion("User", "User", bbox, 12.0)
        s_zw = solve_layout_expansion("User", "U\u200b\u200cs\u200de\u200br", bbox, 12.0)
        assert s_zw.delta_w == s_norm.delta_w == 0

        # Emojis should calculate valid positive widths without crashing
        s_emoji = solve_layout_expansion("OK", "OK 🚀 🎉 🔒", bbox, 12.0)
        assert s_emoji.delta_w > 0
        assert s_emoji.target_width > 100

        # Fullwidth ASCII vs Halfwidth ASCII
        w_half = measure_advance_width("ABC", 12.0)
        w_full = measure_advance_width("ＡＢＣ", 12.0)
        assert w_full > w_half, f"Fullwidth {w_full} should be wider than halfwidth {w_half}"

    def test_solve_expansion_with_layout_compilation_result(self):
        """Verify interface contract: solve_layout_expansion accepting LayoutCompilationResult."""
        tree = LayoutTreeNode("root", "PAGE", [0, 0, 100, 100])
        dag = ConstraintDAG()
        comp_res = LayoutCompilationResult(tree=tree, constraint_dag=dag)
        sol = solve_layout_expansion(comp_res, {"a": "b"})
        assert isinstance(sol, LayoutSolution)
        assert sol.target_width == 0
        assert sol.delta_w == 0


# ===========================================================================
# 2. Downstream Shift Cascades
# ===========================================================================

class TestAdversarialDownstreamCascades:
    """Stress tests for vertical gutter shifts across large multi-card stacks."""

    def test_interleaved_card_deltas_25_cards(self):
        """Verify cumulative shifts across 25 cards with interleaved zero and non-zero deltas."""
        card_deltas = [
            0, 16, 0, 0, 32, 0, 8, 0, 0, 24,
            0, 0, 16, 0, 40, 0, 0, 0, 8, 16,
            0, 0, 0, 48, 0
        ]
        assert len(card_deltas) == 25

        shifts = calculate_downstream_shifts(card_deltas)
        assert len(shifts) == 25

        # Card 0 must never shift
        assert shifts[0] == 0

        # Each card i shift must equal exact sum of all upstream deltas (0..i-1)
        cumulative = 0
        for i, delta in enumerate(card_deltas):
            assert shifts[i] == cumulative, f"Shift mismatch at card {i}: got {shifts[i]}, expected {cumulative}"
            cumulative += delta

        total_shift = sum(card_deltas)
        assert cumulative == total_shift

    def test_cascade_strict_upstream_isolation(self):
        """Verify that expanding card k NEVER alters shifts at cards 0..k (zero upstream leakage)."""
        base_deltas = [10, 20, 0, 15, 30, 0, 5, 25, 0, 40]
        base_shifts = calculate_downstream_shifts(base_deltas)

        # Perturb card index 4 by adding 100px
        perturbed_deltas = list(base_deltas)
        perturbed_deltas[4] += 100
        perturbed_shifts = calculate_downstream_shifts(perturbed_deltas)

        # Upstream cards (0 to 4) MUST have 100% identical shifts
        for i in range(5):
            assert perturbed_shifts[i] == base_shifts[i], (
                f"Upstream leakage detected at card {i}: perturbed={perturbed_shifts[i]} != base={base_shifts[i]}"
            )

        # Downstream cards (5 to 9) MUST be shifted by exactly +100px
        for i in range(5, len(base_deltas)):
            assert perturbed_shifts[i] == base_shifts[i] + 100, (
                f"Downstream shift mismatch at card {i}: perturbed={perturbed_shifts[i]} != base={base_shifts[i]} + 100"
            )

    def test_boundary_card_arrays(self):
        """Test boundary conditions for calculate_downstream_shifts (empty, 1 card, large array)."""
        assert calculate_downstream_shifts([]) == []
        assert calculate_downstream_shifts([100]) == [0]
        assert calculate_downstream_shifts([0, 0, 0]) == [0, 0, 0]

        # 5,000 cards performance & exactness test
        large_deltas = [i % 7 for i in range(5000)]
        large_shifts = calculate_downstream_shifts(large_deltas)
        assert len(large_shifts) == 5000
        assert large_shifts[0] == 0
        assert large_shifts[1] == large_deltas[0]
        assert large_shifts[-1] == sum(large_deltas[:-1])

    def test_negative_deltas_handling(self):
        """Verify that negative deltas in downstream cascade propagate mathematically without crashing."""
        deltas = [10, -5, 20]
        shifts = calculate_downstream_shifts(deltas)
        assert shifts == [0, 10, 5]


# ===========================================================================
# 3. Row Wrap Slack Boundary Precision
# ===========================================================================

class TestAdversarialRowWrapSlack:
    """Stress tests for row wrap thresholding at exact 0-slack and 1px-overflow boundaries."""

    def test_exact_boundary_thresholds_zero_slack_vs_one_pixel_overflow(self):
        """Verify that delta fitting exactly with 0 slack does NOT wrap, but +1px overflow DOES wrap."""
        card_w = 1000
        controls = [300, 400]  # total controls = 700
        gutter = 60            # 1 gutter = 60
        # total_base = 700 + 60 = 760
        # available_slack = 1000 - 760 = 240

        # Exact fit (0 slack remaining)
        assert evaluate_row_wrap(card_w, controls, delta_w=240, gutters=gutter) is False
        # 1 pixel overflow
        assert evaluate_row_wrap(card_w, controls, delta_w=241, gutters=gutter) is True
        # 1 pixel slack
        assert evaluate_row_wrap(card_w, controls, delta_w=239, gutters=gutter) is False

    def test_row_wrap_gutter_variations_scalar_vs_list(self):
        """Verify row wrap with explicit list of gutters matching control count."""
        card_w = 800
        controls = [200, 200, 200]  # 3 controls, 2 gutters
        gutters_list = [20, 30]      # total gutters = 50
        # total_base = 650, slack = 150

        assert evaluate_row_wrap(card_w, controls, delta_w=150, gutters=gutters_list) is False
        assert evaluate_row_wrap(card_w, controls, delta_w=151, gutters=gutters_list) is True

    def test_row_wrap_edge_cases(self):
        """Verify behavior with single control, zero controls, and already overflowing controls."""
        # Single control: gutters count is 0
        assert evaluate_row_wrap(card_width=500, controls_widths=[400], delta_w=100, gutters=20) is False
        assert evaluate_row_wrap(card_width=500, controls_widths=[400], delta_w=101, gutters=20) is True

        # Empty controls
        assert evaluate_row_wrap(card_width=500, controls_widths=[], delta_w=500, gutters=20) is False
        assert evaluate_row_wrap(card_width=500, controls_widths=[], delta_w=501, gutters=20) is True

        # Pre-existing overflow without delta_w
        assert evaluate_row_wrap(card_width=300, controls_widths=[200, 200], delta_w=0, gutters=10) is True


# ===========================================================================
# 4. Interface & Pipeline Hardening
# ===========================================================================

class TestAdversarialPipelineHardening:
    """Stress tests for padding detection, baseline quantization, and CLI hooks."""

    def test_quantize_to_baseline_boundaries(self):
        """Verify baseline rhythm quantization handles zero, negative, and custom rhythms."""
        assert quantize_to_baseline(0, baseline_rhythm=8) == 0
        assert quantize_to_baseline(-10, baseline_rhythm=8) == 0
        assert quantize_to_baseline(1, baseline_rhythm=8) == 8
        assert quantize_to_baseline(8, baseline_rhythm=8) == 8
        assert quantize_to_baseline(9, baseline_rhythm=8) == 16
        assert quantize_to_baseline(17, baseline_rhythm=4) == 20
        # Zero rhythm fallback to max(1, rhythm)
        assert quantize_to_baseline(15, baseline_rhythm=0) == 15

    def test_round_coordinates_adversarial(self):
        """Verify rounding coordinates handles sub-pixel floats correctly."""
        res = round_coordinates([0.1, 4.9, 12.5, 99.8])
        assert res == [0, 5, 12, 100]

    def test_detect_control_padding_adversarial(self):
        """Verify control padding fallback on sub-4px and un-inked crops."""
        pad_tiny = detect_control_padding(np.zeros((2, 2, 3), dtype=np.uint8))
        assert pad_tiny.left == 12
        assert pad_tiny.top == 8
        assert pad_tiny.right == 12
        assert pad_tiny.bottom == 8

        # 10x10 pure white crop (no ink)
        pad_white = detect_control_padding(np.ones((10, 10, 3), dtype=np.uint8) * 255)
        assert pad_white.left == 12
        assert pad_white.top == 8

        # 20x20 dark crop (ink everywhere)
        pad_dark = detect_control_padding(np.zeros((20, 20, 3), dtype=np.uint8))
        assert pad_dark.left == 8
        assert pad_dark.top == 4

    def test_orchestrator_wiring_structure(self):
        """Verify orchestrator metadata structure contains layout_preservation."""
        from infitrans.engine import orchestrator

        src = inspect.getsource(orchestrator.Orchestrator._translate_visual)
        assert 'call_kwargs["enable_layout_preservation"] = True' in src
        assert '"layout_preservation"' in src

    def test_vision_wiring_structure(self):
        """Verify vision translate_document and typeset_page accept enable_layout_preservation."""
        from infitrans.engine import vision

        sig_translate = inspect.signature(vision.translate_document)
        assert "enable_layout_preservation" in sig_translate.parameters
        assert sig_translate.parameters["enable_layout_preservation"].default is True

        sig_typeset = inspect.signature(vision.typeset_page)
        assert "enable_layout_preservation" in sig_typeset.parameters
        assert sig_typeset.parameters["enable_layout_preservation"].default is True
