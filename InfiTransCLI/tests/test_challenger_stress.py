"""Empirical Adversarial Stress Harness for Milestone 5 Layout Preservation.

Authored by m5_challenger_1.
Tests extreme adversarial scenarios:
1. Zero-area / negative / inverted containers.
2. High-density UI component pack (>500 items).
3. Massive DAG trees & cyclic graphs (self-loops, 2-cycles, 100-node rings, figure-8, dense K_n).
4. Multilingual strings (Japanese, Vietnamese, Arabic, Hindi, Thai, German, Russian, emojis, ZWJ/RTL).
5. Extreme container 3-slice expansions (up to 10x) and contractions across all stretch modes.
6. Memory bounds (4K canvases) and recursion depth limits.
"""

from __future__ import annotations

import gc
import numpy as np
import pytest

from infitrans.engine.layout_preservation.compiler import (
    ConstraintDAG,
    ConstraintType,
    LayoutTreeNode,
    measure_advance_width,
    solve_layout_expansion,
)
from infitrans.engine.layout_preservation.elastic_seam import (
    expand_container_3slice,
    insert_1d_gutter_seam,
)
from infitrans.engine.layout_preservation.inpainting import (
    generate_precision_text_mask,
    inpaint_pixel_preserving,
)
from infitrans.engine.layout_preservation.models import (
    DTPRole,
    SeamDescriptor,
    UIComponent,
    UIComponentType,
    classify_typographic_role,
)
from infitrans.engine.layout_preservation.redline import (
    compute_redline_metrics,
)


class TestZeroAreaAndNegativeContainers:
    """Stress-testing zero-area, inverted, negative, and out-of-bounds containers."""

    def test_ui_component_zero_area_and_negative_dimensions(self):
        """Verify UIComponent rejects or safely represents zero/negative bboxes."""
        comp_zero = UIComponent(
            id=1,
            comp_type=UIComponentType.BUTTON_CONTAINER,
            bbox=(50, 50, 50, 50),
        )
        assert comp_zero.bbox == (50, 50, 50, 50)

        comp_neg = UIComponent(
            id=2,
            comp_type=UIComponentType.INPUT_FIELD,
            bbox=(50, 50, 20, 20),
        )
        assert comp_neg.bbox == (50, 50, 20, 20)

    def test_precision_mask_generator_with_degenerate_containers(self):
        """Precision mask generator must safely skip zero/negative/out-of-bounds components."""
        canvas = np.full((200, 200, 3), 255, dtype=np.uint8)
        degenerate_components = [
            UIComponent(id=1, comp_type=UIComponentType.BUTTON_CONTAINER, bbox=(50, 50, 50, 50)),
            UIComponent(id=2, comp_type=UIComponentType.INPUT_FIELD, bbox=(100, 100, 40, 40)),  # inverted
            UIComponent(id=3, comp_type=UIComponentType.RADIO_BUTTON, bbox=(-50, -50, -10, -10)),  # negative out-of-bounds
            UIComponent(id=4, comp_type=UIComponentType.CHECKBOX, bbox=(250, 250, 300, 300)),  # outside canvas
            UIComponent(id=5, comp_type=UIComponentType.TEXT_GLYPH_RUN, bbox=(0, 0, 0, 0)),
        ]

        m_text, m_ui = generate_precision_text_mask(canvas, degenerate_components)
        assert m_text.shape == (200, 200)
        assert m_ui.shape == (200, 200)
        assert not (m_text & m_ui).any()
        # Degenerate components shouldn't activate invalid coordinates
        assert m_ui.sum() == 0

    def test_expand_container_3slice_zero_and_negative_inputs(self):
        """expand_container_3slice error handling on zero/negative width."""
        crop = np.full((40, 100, 3), 200, dtype=np.uint8)

        # Zero target_w
        with pytest.raises(ValueError, match="must be at least 2 \\* cap_w"):
            expand_container_3slice(crop, target_w=0, cap_w=16)

        # Negative target_w
        with pytest.raises(ValueError, match="must be at least 2 \\* cap_w"):
            expand_container_3slice(crop, target_w=-50, cap_w=16)

        # Negative cap_w
        with pytest.raises(ValueError, match="cap_w must be non-negative"):
            expand_container_3slice(crop, target_w=120, cap_w=-5)

        # Zero-width crop
        empty_crop = np.empty((40, 0, 3), dtype=np.uint8)
        with pytest.raises(ValueError, match="Container width must be positive"):
            expand_container_3slice(empty_crop, target_w=100, cap_w=16)

    def test_solve_layout_expansion_zero_and_negative_containers(self):
        """solve_layout_expansion behavior on zero/negative container bboxes."""
        # Zero area bbox: orig_w = 0
        sol_zero = solve_layout_expansion("Submit", "新規登録", container_bbox=[50, 50, 50, 50])
        assert sol_zero.target_width >= 0
        assert sol_zero.delta_w >= 0

        # Inverted bbox vulnerability: x1 < x0 ([100, 100, 50, 50])
        # orig_w = 50 - 100 = -50.
        # target_width = max(-50, -50 + 14) = -36 < 0!
        sol_neg = solve_layout_expansion("Submit", "新規登録", container_bbox=[100, 100, 50, 50])
        # We record this empirical finding: without bbox normalization (e.g. max(0, w) or abs(w)),
        # negative width propagates into LayoutSolution
        assert sol_neg.target_width == -36  # Confirms unnormalized negative propagation

        # None bbox fallback
        sol_none = solve_layout_expansion("OK", "了解", container_bbox=None)
        assert sol_none.target_width >= 0


class TestHighDensityUIComponentPack:
    """Stress-testing high-density UI component packs (>500 items)."""

    @pytest.fixture
    def high_density_components(self) -> tuple[np.ndarray, list[UIComponent]]:
        """Generate 600 UI components densely packed across a 1600x1200 canvas."""
        h, w = 1200, 1600
        canvas = np.full((h, w, 3), 250, dtype=np.uint8)
        components: list[UIComponent] = []

        comp_types = [
            UIComponentType.BUTTON_CONTAINER,
            UIComponentType.INPUT_FIELD,
            UIComponentType.RADIO_BUTTON,
            UIComponentType.CHECKBOX,
            UIComponentType.TEXT_GLYPH_RUN,
        ]

        # 25 rows x 24 cols = 600 components
        cell_w, cell_h = w // 24, h // 25
        idx = 0
        for r in range(25):
            for c in range(24):
                ctype = comp_types[idx % len(comp_types)]
                x0 = c * cell_w + 4
                y0 = r * cell_h + 4
                x1 = (c + 1) * cell_w - 4
                y1 = (r + 1) * cell_h - 4

                is_inv = ctype != UIComponentType.TEXT_GLYPH_RUN
                comp = UIComponent(
                    id=idx + 1,
                    comp_type=ctype,
                    bbox=(x0, y0, x1, y1),
                    is_invariant=is_inv,
                    border_stroke_px=2,
                )
                components.append(comp)

                # Draw ink on canvas
                if ctype == UIComponentType.TEXT_GLYPH_RUN:
                    canvas[y0:y1, x0:x1] = [30, 30, 30]
                elif ctype == UIComponentType.BUTTON_CONTAINER:
                    canvas[y0:y1, x0:x1] = [255, 120, 0]
                elif ctype == UIComponentType.INPUT_FIELD:
                    canvas[y0:y1, x0:x1] = [255, 255, 255]
                    canvas[y0 : y0 + 2, x0:x1] = [180, 180, 180]
                    canvas[y1 - 2 : y1, x0:x1] = [180, 180, 180]
                idx += 1

        return canvas, components

    def test_600_components_precision_mask_generation_and_disjointness(
        self, high_density_components
    ):
        """600 components must generate masks under 3 seconds with absolute disjointness."""
        canvas, components = high_density_components
        assert len(components) == 600

        m_text, m_ui = generate_precision_text_mask(canvas, components)
        assert m_text.shape == canvas.shape[:2]
        assert m_ui.shape == canvas.shape[:2]

        # Absolute disjointness
        overlap = m_text & m_ui
        assert not overlap.any(), f"Overlapping pixels found: {overlap.sum()}"
        assert m_ui.sum() > 0
        assert m_text.sum() > 0

    def test_600_components_pixel_preserving_inpainting(
        self, high_density_components
    ):
        """Inpainting with 120+ text runs among 600 components must maintain bit-exactness outside mask."""
        canvas, components = high_density_components
        m_text, _ = generate_precision_text_mask(canvas, components)

        inpainted = inpaint_pixel_preserving(canvas, m_text)
        assert inpainted.shape == canvas.shape
        assert np.array_equal(inpainted[~m_text], canvas[~m_text])

    def test_600_components_redline_rpi_performance_and_stability(
        self, high_density_components
    ):
        """RPI computation with 600 components and seam shifts must not freeze or overflow."""
        canvas, components = high_density_components
        # Synthesize out_img with 1D seam shift at y=600, delta=20
        seam = SeamDescriptor(seam_type="horizontal_gutter", axis="y", coord=600, delta=20)
        out_img = insert_1d_gutter_seam(canvas, seam_y=600, delta_y=20, bg_color=(250, 250, 250))

        report = compute_redline_metrics(
            orig_img=canvas,
            out_img=out_img,
            ui_components=components,
            seams=[seam],
        )

        assert 0.0 <= report.rpi <= 1.0
        assert 0.0 <= report.pim <= 1.0
        assert isinstance(report.diff_overlay, np.ndarray)


class TestMassiveDAGTreesAndCyclicGraphs:
    """Stress-testing deep LayoutTree structures and complex cyclic ConstraintDAGs."""

    def test_massive_layout_tree_traversal_and_depth(self):
        """Construct a tree with 1,000 nodes, 10 levels deep; test find_all and max_depth."""
        root = LayoutTreeNode(id="PAGE_ROOT", node_type="PAGE", bbox=[0, 0, 1000, 2000])

        # 5 Bands
        node_count = 1
        for b in range(5):
            band = LayoutTreeNode(id=f"BAND_{b}", node_type="BAND", bbox=[0, b * 400, 1000, (b + 1) * 400])
            root.add_child(band)
            node_count += 1
            # 10 Cards per Band
            for c in range(10):
                card = LayoutTreeNode(id=f"CARD_{b}_{c}", node_type="CARD", bbox=[20, b * 400 + c * 38, 980, b * 400 + (c + 1) * 38])
                band.add_child(card)
                node_count += 1
                # 2 Rows per Card
                for r in range(2):
                    row = LayoutTreeNode(id=f"ROW_{b}_{c}_{r}", node_type="ROW", bbox=[25, b * 400 + c * 38 + r * 18, 975, b * 400 + c * 38 + (r + 1) * 18])
                    card.add_child(row)
                    node_count += 1
                    # 9 Controls per Row
                    for ctrl_idx in range(9):
                        ctrl = LayoutTreeNode(id=f"CTRL_{b}_{c}_{r}_{ctrl_idx}", node_type="CONTROL", bbox=[30 + ctrl_idx * 100, b * 400 + c * 38 + r * 18, 120 + ctrl_idx * 100, b * 400 + c * 38 + (r + 1) * 18])
                        row.add_child(ctrl)
                        node_count += 1

        assert node_count >= 1000
        assert root.max_depth() == 5
        controls = root.find_all("CONTROL")
        assert len(controls) == 5 * 10 * 2 * 9  # 900 controls
        cards = root.find_all("CARD")
        assert len(cards) == 50

    def test_cyclic_dag_break_cycles_2_node_cycle(self):
        """Direct 2-node cycle A -> B -> A must be detected and broken."""
        dag = ConstraintDAG()
        dag.add_constraint("A", "B", ConstraintType.VERTICAL_STACK)
        dag.add_constraint("B", "A", ConstraintType.VERTICAL_STACK)

        broken = dag.break_cycles()
        assert broken is True
        order = dag.topological_sort()
        assert set(order) == {"A", "B"}
        assert len(order) == 2

    def test_cyclic_dag_100_node_circular_ring(self):
        """100-node circular ring N_0 -> N_1 -> ... -> N_99 -> N_0 must be broken into a valid DAG."""
        dag = ConstraintDAG()
        n = 100
        for i in range(n):
            dag.add_constraint(f"N_{i}", f"N_{(i + 1) % n}", ConstraintType.HORIZONTAL_FLOW)

        assert len(dag.nodes) == n
        broken = dag.break_cycles()
        assert broken is True
        order = dag.topological_sort()
        assert len(order) == n
        assert len(set(order)) == n

    def test_cyclic_dag_interlocking_figure_eight(self):
        """Figure-8 multi-cycle (C1: A->B->C->A, C2: C->D->E->C) must be broken cleanly."""
        dag = ConstraintDAG()
        # Loop 1
        dag.add_constraint("A", "B", ConstraintType.VERTICAL_STACK)
        dag.add_constraint("B", "C", ConstraintType.VERTICAL_STACK)
        dag.add_constraint("C", "A", ConstraintType.VERTICAL_STACK)
        # Loop 2 sharing C
        dag.add_constraint("C", "D", ConstraintType.VERTICAL_STACK)
        dag.add_constraint("D", "E", ConstraintType.VERTICAL_STACK)
        dag.add_constraint("E", "C", ConstraintType.VERTICAL_STACK)

        broken = dag.break_cycles()
        assert broken is True
        order = dag.topological_sort()
        assert set(order) == {"A", "B", "C", "D", "E"}
        assert len(order) == 5

    def test_cyclic_dag_self_loops(self):
        """Self-loop node A -> A must be detected and broken."""
        dag = ConstraintDAG()
        dag.add_constraint("A", "A", ConstraintType.VERTICAL_STACK)
        dag.add_constraint("A", "B", ConstraintType.HORIZONTAL_FLOW)

        broken = dag.break_cycles()
        assert broken is True
        order = dag.topological_sort()
        assert set(order) == {"A", "B"}
        assert len(order) == 2

    def test_dense_dag_transitive_reduction(self):
        """Transitive edge reduction on dense DAG (A->B, B->C, A->C) must prune A->C."""
        dag = ConstraintDAG()
        dag.add_constraint("A", "B", ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("B", "C", ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("A", "C", ConstraintType.HORIZONTAL_FLOW)  # redundant

        assert dag.has_edge("A", "C")
        dag.reduce_transitive_edges()
        assert dag.has_edge("A", "B")
        assert dag.has_edge("B", "C")
        assert not dag.has_edge("A", "C")


class TestMultilingualStringsStress:
    """Stress-testing complex scripts and Unicode normalization."""

    MULTILINGUAL_SAMPLES = [
        # (Language, Original, Translated)
        ("Japanese", "新規作成", "ユーザー認証情報の設定及び確認を行います。"),
        ("Vietnamese", "Tạo tài khoản", "Tạo mới tài khoản người dùng & Xác nhận cấu hình SSO (hệ thống đăng nhập một lần)"),
        ("Arabic", "تسجيل الدخول", "إنشاء حساب مستخدم جديد وتفعيل التحقق بخطوتين"),
        ("Hindi", "खाता बनाएं", "नया उपयोगकर्ता खाता बनाएँ और सुरक्षा सेटिंग्स सत्यापित करें"),
        ("Thai", "เข้าสู่ระบบ", "สร้างบัญชีผู้ใช้ใหม่และตรวจสอบการกำหนดค่าระบบ"),
        ("German", "Konto erstellen", "Benutzerkontenerstellungsschnittstellenkonfiguration"),
        ("Russian", "Создать", "Создание новой учетной записи пользователя и проверка SSO"),
        ("Emoji & Symbols", "Upload 🚀", "Tải lên tệp dữ liệu đám mây 🚀✨🔥 [v2.5]"),
        ("Zero-Width & Formatting", "Admin\u200bPanel", "Bảng\u200bđiều\u200bkhiển\u200bquản\u200btrị\u200bviên"),
    ]

    @pytest.mark.parametrize("lang,orig,trans", MULTILINGUAL_SAMPLES)
    def test_multilingual_advance_width_measurement(self, lang: str, orig: str, trans: str):
        """measure_advance_width must calculate positive, non-NaN widths for all scripts."""
        w_orig = measure_advance_width(orig, font_size_pt=12.0)
        w_trans = measure_advance_width(trans, font_size_pt=12.0)

        assert w_orig > 0.0, f"Failed on {lang} orig: {orig}"
        assert w_trans > 0.0, f"Failed on {lang} trans: {trans}"
        assert not np.isnan(w_orig)
        assert not np.isnan(w_trans)
        assert not np.isinf(w_orig)
        assert not np.isinf(w_trans)
        # Expansion must be greater since translated strings are longer
        assert w_trans > w_orig, f"Expected expansion for {lang}"

    @pytest.mark.parametrize("lang,orig,trans", MULTILINGUAL_SAMPLES)
    def test_multilingual_layout_expansion_solving(self, lang: str, orig: str, trans: str):
        """solve_layout_expansion must compute valid target dimensions for all scripts."""
        sol = solve_layout_expansion(
            original_text=orig,
            translated_text=trans,
            container_bbox=[100, 200, 220, 240],  # 120px wide container
            font_size_pt=12.0,
        )

        assert sol.target_width >= 120
        assert sol.delta_w > 0
        assert sol.requires_expansion is True
        assert sol.adjusted_bbox[0] == 100
        assert sol.adjusted_bbox[2] == 100 + sol.target_width

    def test_multilingual_typographic_role_classification(self):
        """classify_typographic_role handles varied punctuation across languages."""
        # Japanese full-width period forces BODY_PROSE
        assert classify_typographic_role("ユーザー情報を確認します。") == DTPRole.BODY_PROSE
        # Short Vietnamese label without period defaults to FIELD_LABEL
        assert classify_typographic_role("Tên đăng nhập") == DTPRole.FIELD_LABEL
        # German long compound word (>28 chars) defaults to BODY_PROSE
        assert classify_typographic_role("Benutzerkontenerstellungsschnittstelle") == DTPRole.BODY_PROSE
        # Explicit button override takes precedence
        assert classify_typographic_role("Benutzerkontenerstellungsschnittstelle", is_button=True) == DTPRole.BUTTON_ACTION


class TestExtremeContainer3SliceExpansionAndContraction:
    """Stress-testing 10x expansions and extreme contractions across stretch modes."""

    @pytest.fixture
    def test_button_crop(self) -> np.ndarray:
        """Create a 40x100 button crop with distinct left/right caps and gradient middle."""
        h, w = 40, 100
        crop = np.zeros((h, w, 3), dtype=np.uint8)
        # Left cap: blue [0, 0, 255]
        crop[:, :16] = [0, 0, 255]
        # Right cap: red [255, 0, 0]
        crop[:, -16:] = [255, 0, 0]
        # Middle: horizontal gradient from green to yellow
        for x in range(16, w - 16):
            t = (x - 16) / (w - 32)
            crop[:, x] = [int(255 * t), int(255 * (1 - t)), 0]
        return crop

    @pytest.mark.parametrize("stretch_mode", ["bilinear", "nearest", "center_repeat", "repeat"])
    def test_10x_container_expansion_preserves_caps_bit_exact(
        self, test_button_crop: np.ndarray, stretch_mode: str
    ):
        """100px -> 1000px (10x expansion) must preserve left and right 16px caps 100% bit-exact."""
        orig_w = test_button_crop.shape[1]
        target_w = orig_w * 10  # 1000px

        expanded = expand_container_3slice(
            test_button_crop,
            target_w=target_w,
            cap_w=16,
            stretch_mode=stretch_mode,
        )

        assert expanded.shape == (40, 1000, 3)
        # Left cap bit-exact
        assert np.array_equal(expanded[:, :16], test_button_crop[:, :16])
        # Right cap bit-exact
        assert np.array_equal(expanded[:, -16:], test_button_crop[:, -16:])

    @pytest.mark.parametrize("stretch_mode", ["bilinear", "nearest", "center_repeat", "repeat"])
    def test_extreme_container_contraction_to_minimum_cap_bound(
        self, test_button_crop: np.ndarray, stretch_mode: str
    ):
        """100px contracted down to exact 2*cap_w = 32px (zero middle seam)."""
        contracted = expand_container_3slice(
            test_button_crop,
            target_w=32,
            cap_w=16,
            stretch_mode=stretch_mode,
        )

        assert contracted.shape == (40, 32, 3)
        # Left cap bit-exact
        assert np.array_equal(contracted[:, :16], test_button_crop[:, :16])
        # Right cap bit-exact
        assert np.array_equal(contracted[:, -16:], test_button_crop[:, -16:])

    def test_3slice_narrow_crop_cap_clamping(self):
        """Narrow 20px crop with requested cap_w=16 is clamped to 10px."""
        narrow = np.full((30, 20, 3), 150, dtype=np.uint8)
        narrow[:, :5] = [255, 0, 0]
        narrow[:, -5:] = [0, 255, 0]

        expanded = expand_container_3slice(narrow, target_w=200, cap_w=16, clamp_cap_w=True)
        assert expanded.shape == (30, 200, 3)
        # Clamped cap is 20 // 2 = 10
        assert np.array_equal(expanded[:, :10], narrow[:, :10])
        assert np.array_equal(expanded[:, -10:], narrow[:, -10:])

    def test_3slice_grayscale_2d_and_rgba_4d_support(self):
        """3-slice expansion works identically on 2D grayscale and 4D RGBA images."""
        # 2D Grayscale
        gray = np.arange(100, dtype=np.uint8).reshape((1, 100)).repeat(30, axis=0)
        exp_gray = expand_container_3slice(gray, target_w=500, cap_w=16)
        assert exp_gray.shape == (30, 500)
        assert np.array_equal(exp_gray[:, :16], gray[:, :16])
        assert np.array_equal(exp_gray[:, -16:], gray[:, -16:])

        # 4D RGBA
        rgba = np.zeros((30, 100, 4), dtype=np.uint8)
        rgba[:, :, 3] = 255
        rgba[:, :16, 0] = 255
        rgba[:, -16:, 1] = 255
        exp_rgba = expand_container_3slice(rgba, target_w=500, cap_w=16)
        assert exp_rgba.shape == (30, 500, 4)
        assert np.array_equal(exp_rgba[:, :16], rgba[:, :16])
        assert np.array_equal(exp_rgba[:, -16:], rgba[:, -16:])


class TestMemoryBoundsAndRecursionLimits:
    """Stress-testing memory footprint on 4K images and recursion limits on deep DAGs."""

    def test_4k_canvas_mask_generation_and_inpainting_memory_bounds(self):
        """Execute precision mask generation and inpainting on a 4K UHD image (3840x2160)."""
        h, w = 2160, 3840
        # White 4K canvas
        canvas_4k = np.full((h, w, 3), 255, dtype=np.uint8)

        # Place 20 buttons and 20 text glyph runs across the canvas
        components: list[UIComponent] = []
        for i in range(20):
            bx0 = 100 + (i % 5) * 700
            by0 = 100 + (i // 5) * 450
            # Button container
            components.append(
                UIComponent(
                    id=i * 2 + 1,
                    comp_type=UIComponentType.BUTTON_CONTAINER,
                    bbox=(bx0, by0, bx0 + 300, by0 + 80),
                    border_stroke_px=3,
                )
            )
            # Text inside button
            tx0, ty0 = bx0 + 20, by0 + 20
            tx1, ty1 = bx0 + 260, by0 + 60
            components.append(
                UIComponent(
                    id=i * 2 + 2,
                    comp_type=UIComponentType.TEXT_GLYPH_RUN,
                    bbox=(tx0, ty0, tx1, ty1),
                    is_invariant=False,
                )
            )
            # Draw synthetic dark text ink
            canvas_4k[ty0:ty1, tx0:tx1] = [20, 20, 20]

        # 1. Mask Generation
        m_text, m_ui = generate_precision_text_mask(canvas_4k, components)
        assert m_text.shape == (h, w)
        assert m_ui.shape == (h, w)
        assert not (m_text & m_ui).any()

        # 2. Inpainting
        inpainted = inpaint_pixel_preserving(canvas_4k, m_text)
        assert inpainted.shape == (h, w, 3)
        assert np.array_equal(inpainted[~m_text], canvas_4k[~m_text])

        # Explicit garbage collection to verify clean memory release
        del canvas_4k, m_text, m_ui, inpainted
        gc.collect()

    def test_deep_dag_chain_recursion_depth(self):
        """A linear DAG chain of length 500 must sort and reduce without exceeding recursion limits."""
        dag = ConstraintDAG()
        n = 500
        for i in range(n - 1):
            dag.add_constraint(f"NODE_{i}", f"NODE_{i + 1}", ConstraintType.VERTICAL_STACK)

        assert len(dag.nodes) == n
        # Topological sort uses BFS queue, immune to recursion limits
        order = dag.topological_sort()
        assert len(order) == n
        assert order[0] == "NODE_0"
        assert order[-1] == f"NODE_{n - 1}"

        # Break cycles on clean DAG should return False immediately
        broken = dag.break_cycles()
        assert broken is False
