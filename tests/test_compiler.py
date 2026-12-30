"""Unit tests for deterministic CV layout compiler.

Verifies:
- LayoutTreeNode AST construction, recursive traversal, depth, sorting
- ConstraintType and ConstraintDAG graph operations, cycle breaking, transitive reduction
- DTPGrid extraction and modular baseline rhythm
- Control padding detection
- FreeType advance layout expansion solver and deterministic reproducibility
- Downstream cascade shifts, row wrap evaluation, coordinate rounding, quantization
- compile_layout end-to-end compilation
"""

import numpy as np
import pytest

from infitrans.engine.layout_preservation.compiler import (
    ConstraintDAG,
    ConstraintType,
    ControlPadding,
    DTPGrid,
    LayoutCompilationResult,
    LayoutSolution,
    LayoutTreeNode,
    calculate_downstream_shifts,
    compile_layout,
    detect_control_padding,
    evaluate_row_wrap,
    extract_dtp_grid,
    get_font_size_floor,
    parse_layout_tree,
    quantize_to_baseline,
    round_coordinates,
    solve_layout_expansion,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def sample_page_canvas() -> np.ndarray:
    """Create a 1440x2755 synthetic administrative UI page matching img_test.png."""
    h, w = 2755, 1440
    page = np.full((h, w, 3), [244, 250, 251], dtype=np.uint8)
    # Header bar
    page[0:100, :] = [0, 127, 153]
    # Footer bar
    page[2691:2755, :] = [0, 127, 153]
    # 6 White cards
    cards = [
        (316, 648),
        (680, 789),
        (821, 1129),
        (1161, 1746),
        (1778, 2200),
        (2232, 2531),
    ]
    for y0, y1 in cards:
        page[y0:y1, 120:1320] = [255, 255, 255]
    # Dropzone in card 5
    page[1951:2103, 270:1245] = [238, 238, 238]
    # Action button in card 6
    page[2350:2398, 629:809] = [248, 129, 43]
    return page


# ---------------------------------------------------------------------------
# LayoutTreeNode Tests
# ---------------------------------------------------------------------------

class TestLayoutTreeNode:
    def test_node_initialization(self):
        node = LayoutTreeNode(id="card_1", node_type="CARD", bbox=[10, 20, 300, 400])
        assert node.id == "card_1"
        assert node.node_type == "CARD"
        assert node.bbox == [10, 20, 300, 400]
        assert node.parent is None
        assert len(node.children) == 0
        assert "<LayoutTreeNode" in repr(node)

    def test_add_child_bidirectional_linking(self):
        parent = LayoutTreeNode(id="page", node_type="PAGE", bbox=[0, 0, 1000, 1000])
        child1 = LayoutTreeNode(id="c1", node_type="CARD", bbox=[10, 10, 500, 200])
        child2 = LayoutTreeNode(id="c2", node_type="CARD", bbox=[10, 220, 500, 400])

        parent.add_child(child1)
        parent.add_child(child2)

        assert len(parent.children) == 2
        assert child1.parent is parent
        assert child2.parent is parent

    def test_find_all_recursive(self):
        root = LayoutTreeNode(id="root", node_type="PAGE", bbox=[0, 0, 1000, 1000])
        card1 = LayoutTreeNode(id="card1", node_type="CARD", bbox=[0, 0, 500, 500])
        card2 = LayoutTreeNode(id="card2", node_type="CARD", bbox=[0, 500, 500, 1000])
        btn1 = LayoutTreeNode(id="btn1", node_type="CONTROL", bbox=[10, 10, 100, 40])
        btn2 = LayoutTreeNode(id="btn2", node_type="CONTROL", bbox=[10, 60, 100, 90])

        card1.add_child(btn1)
        card2.add_child(btn2)
        root.add_child(card1)
        root.add_child(card2)

        cards = root.find_all("CARD")
        assert len(cards) == 2
        assert {c.id for c in cards} == {"card1", "card2"}

        controls = root.find_all("CONTROL")
        assert len(controls) == 2
        assert {c.id for c in controls} == {"btn1", "btn2"}

        pages = root.find_all("PAGE")
        assert len(pages) == 1
        assert pages[0] is root

    def test_max_depth(self):
        root = LayoutTreeNode(id="root", node_type="PAGE", bbox=[0, 0, 100, 100])
        assert root.max_depth() == 1

        card = LayoutTreeNode(id="card", node_type="CARD", bbox=[0, 0, 100, 100])
        root.add_child(card)
        assert root.max_depth() == 2

        row = LayoutTreeNode(id="row", node_type="ROW", bbox=[0, 0, 100, 50])
        card.add_child(row)
        assert root.max_depth() == 3

        ctrl = LayoutTreeNode(id="ctrl", node_type="CONTROL", bbox=[0, 0, 50, 40])
        row.add_child(ctrl)
        assert root.max_depth() == 4

    def test_get_sorted_children_spatial_order(self):
        root = LayoutTreeNode(id="root", node_type="PAGE", bbox=[0, 0, 1000, 1000])
        n3 = LayoutTreeNode(id="bottom", node_type="CARD", bbox=[10, 300, 100, 400])
        n1 = LayoutTreeNode(id="top_left", node_type="CARD", bbox=[10, 10, 100, 100])
        n2 = LayoutTreeNode(id="top_right", node_type="CARD", bbox=[150, 10, 250, 100])

        root.add_child(n3)
        root.add_child(n2)
        root.add_child(n1)

        sorted_children = root.get_sorted_children()
        assert [c.id for c in sorted_children] == ["top_left", "top_right", "bottom"]


# ---------------------------------------------------------------------------
# ConstraintDAG Tests
# ---------------------------------------------------------------------------

class TestConstraintDAG:
    def test_add_and_query_edges(self):
        dag = ConstraintDAG()
        dag.add_constraint("A", "B", ConstraintType.HORIZONTAL_FLOW, min_gap=16)
        dag.add_constraint("B", "C", ConstraintType.VERTICAL_STACK, min_gap=32)

        assert dag.has_edge("A", "B")
        assert dag.has_edge("B", "C")
        assert not dag.has_edge("C", "A")

    def test_containment_relationship(self):
        dag = ConstraintDAG()
        dag.add_constraint("card_5", "dropzone", ConstraintType.CONTAINMENT)

        assert dag.is_contained("dropzone", "card_5")
        assert not dag.is_contained("card_5", "other")

    def test_alignment_relationship(self):
        dag = ConstraintDAG()
        dag.add_constraint("lbl_email", "lbl_pass", ConstraintType.ALIGN_LEFT)

        assert dag.has_alignment("lbl_email", "lbl_pass")
        assert dag.has_alignment("lbl_pass", "lbl_email")
        assert not dag.has_alignment("lbl_email", "input_box")

    def test_topological_sort_deterministic(self):
        dag = ConstraintDAG()
        dag.add_constraint("node_1", "node_2", ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("node_2", "node_3", ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("node_3", "node_4", ConstraintType.HORIZONTAL_FLOW)

        topo = dag.topological_sort()
        assert topo == ["node_1", "node_2", "node_3", "node_4"]

    def test_topological_sort_disconnected(self):
        dag = ConstraintDAG()
        dag.add_constraint("A", "B", ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("C", "D", ConstraintType.HORIZONTAL_FLOW)

        topo = dag.topological_sort()
        assert len(topo) == 4
        assert set(topo) == {"A", "B", "C", "D"}
        assert topo.index("A") < topo.index("B")
        assert topo.index("C") < topo.index("D")

    def test_cycle_breaking(self):
        dag = ConstraintDAG()
        dag.add_constraint("A", "B", ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("B", "C", ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("C", "A", ConstraintType.HORIZONTAL_FLOW)

        broken = dag.break_cycles()
        assert broken is True
        topo = dag.topological_sort()
        assert len(topo) == 3

    def test_cycle_breaking_no_cycles(self):
        dag = ConstraintDAG()
        dag.add_constraint("A", "B", ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("B", "C", ConstraintType.HORIZONTAL_FLOW)

        broken = dag.break_cycles()
        assert broken is False

    def test_transitive_reduction(self):
        dag = ConstraintDAG()
        dag.add_constraint("A", "B", ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("B", "C", ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("A", "C", ConstraintType.HORIZONTAL_FLOW)

        dag.reduce_transitive_edges()
        assert dag.has_edge("A", "B")
        assert dag.has_edge("B", "C")
        assert not dag.has_edge("A", "C")


# ---------------------------------------------------------------------------
# Layout Parsing & DTP Grid Tests
# ---------------------------------------------------------------------------

class TestLayoutParsingAndGrid:
    def test_parse_synthetic_page(self, sample_page_canvas):
        tree = parse_layout_tree(sample_page_canvas)
        assert tree.node_type == "PAGE"
        assert tree.bbox == [0, 0, 1440, 2755]

        bands = [c for c in tree.children if c.node_type == "BAND"]
        assert len(bands) == 2

        cards = tree.find_all("CARD")
        assert len(cards) == 6

        controls = tree.find_all("CONTROL")
        assert len(controls) >= 1
        assert tree.max_depth() >= 3

    def test_extract_dtp_grid_properties(self, sample_page_canvas):
        grid = extract_dtp_grid(sample_page_canvas)
        assert grid.baseline_rhythm in (4, 8)
        assert grid.content_column == (120, 1320)
        assert grid.column_width == 1200
        assert grid.margins["left"] == 120
        assert grid.margins["right"] == 120
        assert len(grid.card_gutters) >= 1
        assert all(g >= 20 for g in grid.card_gutters)

    def test_detect_control_padding(self):
        # 320x40 crop with 12px left padding and 1px border
        crop = np.full((40, 320, 3), [255, 255, 255], dtype=np.uint8)
        crop[0, :] = [200, 200, 200]
        crop[-1, :] = [200, 200, 200]
        crop[:, 0] = [200, 200, 200]
        crop[:, -1] = [200, 200, 200]
        crop[14:26, 12:120] = [50, 50, 50]  # text ink

        pad = detect_control_padding(crop)
        assert isinstance(pad, ControlPadding)
        assert pad.left >= 8
        assert pad.right >= 8


# ---------------------------------------------------------------------------
# Deterministic Coordinate Solver Tests
# ---------------------------------------------------------------------------

class TestLayoutExpansionSolver:
    def test_solve_expansion_increases_width(self):
        sol = solve_layout_expansion(
            original_text="新規作成",
            translated_text="Tạo mới tài khoản",
            container_bbox=[629, 2350, 809, 2398],
            font_size_pt=14,
        )
        assert isinstance(sol, LayoutSolution)
        assert sol.target_width > 180
        assert sol.delta_w > 0
        assert sol.requires_expansion is True

    def test_solve_expansion_identical_zero_delta(self):
        sol = solve_layout_expansion("保存", "保存", [0, 0, 100, 40], 12)
        assert sol.delta_w == 0
        assert sol.target_width == 100
        assert sol.requires_expansion is False

    def test_solve_expansion_reproducibility(self):
        s1 = solve_layout_expansion("送信", "Gửi dữ liệu lên máy chủ", [0, 0, 80, 36], 12)
        s2 = solve_layout_expansion("送信", "Gửi dữ liệu lên máy chủ", [0, 0, 80, 36], 12)
        assert s1.target_width == s2.target_width
        assert s1.delta_w == s2.delta_w
        assert s1.delta_w >= 60

    def test_calculate_downstream_shifts(self):
        card_deltas = [0, 0, 0, 48, 0, 0]
        shifts = calculate_downstream_shifts(card_deltas)
        assert shifts == [0, 0, 0, 0, 48, 48]
        assert shifts[4] == 48
        assert shifts[5] == 48

    def test_evaluate_row_wrap(self):
        wrap = evaluate_row_wrap(
            card_width=1200,
            controls_widths=[200, 800],
            delta_w=300,
            gutters=[24],
        )
        assert wrap is True

        no_wrap = evaluate_row_wrap(
            card_width=1200,
            controls_widths=[200, 800],
            delta_w=50,
            gutters=[24],
        )
        assert no_wrap is False

    def test_font_size_floor_and_quantization(self):
        assert get_font_size_floor() == 7.0
        assert quantize_to_baseline(21, baseline_rhythm=8) == 24
        assert quantize_to_baseline(0, baseline_rhythm=8) == 0

    def test_round_coordinates(self):
        rounded = round_coordinates([10.4, 20.6, 100.2, 50.8])
        assert rounded == [10, 21, 100, 51]


# ---------------------------------------------------------------------------
# End-to-End Layout Compilation Pipeline Tests
# ---------------------------------------------------------------------------

class TestCompileLayoutPipeline:
    def test_compile_layout_result(self, sample_page_canvas):
        result = compile_layout(sample_page_canvas)
        assert isinstance(result, LayoutCompilationResult)
        assert isinstance(result.tree, LayoutTreeNode)
        assert isinstance(result.constraint_dag, ConstraintDAG)
        assert isinstance(result.grid, DTPGrid)
        assert isinstance(result.seams, list)

        # Stacking constraints present
        assert len(result.constraint_dag.nodes) >= 6
        # Gutter seams created between cards
        assert len(result.seams) == 5
