"""Adversarial stress-testing suite for LayoutTree, ConstraintDAG, and Coordinate Solver.

Authored by m3_challenger_1 (Empirical Challenger).
Stress-tests:
1. Deeply nested hierarchies (15 to 50 levels) and reading-order permutations.
2. Complex cyclic graphs, K10 complete digraphs, dense lattices, deterministic tie-breaking.
3. Transitive reduction reachability invariance, multi-tier shortcuts, idempotence.
4. Empty cards, multi-band layouts, single-pixel crops, and font solver boundary values.
"""

from __future__ import annotations

import random
import time
import numpy as np

from infitrans.engine.layout_preservation.compiler import (
    ConstraintDAG,
    ConstraintType,
    LayoutTreeNode,
    calculate_downstream_shifts,
    compile_layout,
    detect_control_padding,
    evaluate_row_wrap,
    get_font_size_floor,
    parse_layout_tree,
    quantize_to_baseline,
    round_coordinates,
    solve_layout_expansion,
)


# ===========================================================================
# 1. LayoutTree Adversarial Stress Tests
# ===========================================================================

class TestLayoutTreeAdversarial:
    """Stress-test LayoutTree AST traversal, depth calculation, and sorting."""

    def test_deeply_nested_hierarchy_15_levels(self):
        """Construct 15-level deeply nested DOM hierarchy and verify traversal."""
        types = [
            "PAGE", "BAND", "CARD", "SECTION", "GROUP", "ROW", "COLUMN",
            "PANEL", "CONTAINER", "WRAPPER", "BOX", "CONTROL", "BUTTON", "ICON", "TEXT"
        ]
        root = LayoutTreeNode(id="node_0", node_type=types[0], bbox=[0, 0, 1000, 1000])
        curr = root
        for i in range(1, len(types)):
            nxt = LayoutTreeNode(
                id=f"node_{i}",
                node_type=types[i],
                bbox=[i * 10, i * 10, 1000 - i * 10, 1000 - i * 10],
            )
            curr.add_child(nxt)
            curr = nxt

        assert root.max_depth() == 15
        assert len(root.find_all("TEXT")) == 1
        assert root.find_all("TEXT")[0].id == "node_14"
        assert len(root.find_all("ROW")) == 1
        assert root.find_all("ROW")[0].id == "node_5"
        assert root.find_all("NON_EXISTENT") == []

        # Verify parent links
        node = curr
        for i in range(len(types) - 1, 0, -1):
            assert node.parent is not None
            assert node.parent.id == f"node_{i-1}"
            node = node.parent
        assert node == root
        assert node.parent is None

    def test_deeply_nested_50_levels_stack_safety(self):
        """Verify 50-level chain doesn't cause recursion limit or repr recursion."""
        root = LayoutTreeNode("root", "PAGE", [0, 0, 500, 500])
        curr = root
        for i in range(1, 50):
            nxt = LayoutTreeNode(f"c_{i}", "CONTAINER", [i, i, 500 - i, 500 - i])
            curr.add_child(nxt)
            curr = nxt

        assert root.max_depth() == 50
        assert len(root.find_all("CONTAINER")) == 49
        r = repr(root)
        assert "children=1" in r
        assert "id='root'" in r

    def test_out_of_order_component_stream_reading_order(self):
        """Verify get_sorted_children strictly preserves visual reading order."""
        # 6 components across 3 visual lines and 3 columns
        nodes = [
            LayoutTreeNode("n6", "CTRL", [20, 50, 40, 70]),    # line 1, col 1
            LayoutTreeNode("n5", "CTRL", [100, 50, 120, 70]),  # line 1, col 2
            LayoutTreeNode("n3", "CTRL", [10, 100, 30, 120]),  # line 2, col 1
            LayoutTreeNode("n1", "CTRL", [50, 100, 70, 120]),  # line 2, col 2
            LayoutTreeNode("n2", "CTRL", [200, 100, 220, 120]), # line 2, col 3
            LayoutTreeNode("n4", "CTRL", [50, 200, 70, 220]),  # line 3, col 2
        ]
        expected_ids = ["n6", "n5", "n3", "n1", "n2", "n4"]

        # Run against 50 randomized permutations
        for seed in range(50):
            rng = random.Random(seed)
            shuffled = list(nodes)
            rng.shuffle(shuffled)
            parent = LayoutTreeNode("parent", "ROW", [0, 0, 500, 500], children=shuffled)
            sorted_children = parent.get_sorted_children()
            sorted_ids = [c.id for c in sorted_children]
            assert sorted_ids == expected_ids

    def test_get_sorted_children_does_not_mutate_original_list(self):
        """Verify get_sorted_children creates a new sorted list without mutating self.children."""
        c1 = LayoutTreeNode("c1", "CTRL", [100, 100, 150, 150])
        c2 = LayoutTreeNode("c2", "CTRL", [10, 10, 50, 50])
        parent = LayoutTreeNode("parent", "PAGE", [0, 0, 500, 500], children=[c1, c2])

        assert parent.children == [c1, c2]
        sorted_res = parent.get_sorted_children()
        assert sorted_res == [c2, c1]
        assert parent.children == [c1, c2]  # unmodified!

    def test_empty_cards_and_single_pixel_crops(self):
        """Verify handling of zero-area and single-pixel layout nodes."""
        zero_node = LayoutTreeNode("zero", "CARD", [100, 100, 100, 100])
        assert zero_node.bbox == [100, 100, 100, 100]
        assert zero_node.max_depth() == 1
        assert zero_node.get_sorted_children() == []

        pixel_node = LayoutTreeNode("pixel", "CONTROL", [10, 20, 11, 21])
        assert pixel_node.bbox == [10, 20, 11, 21]
        assert pixel_node.max_depth() == 1

    def test_multi_band_synthetic_layout(self):
        """Verify parse_layout_tree on an image with multiple horizontal bands and cards."""
        arr = np.ones((1200, 800, 3), dtype=np.uint8) * 240
        arr[0:80] = [30, 40, 50]         # header band
        arr[200:260] = [200, 200, 200]   # middle band
        arr[1120:1200] = [20, 20, 20]    # footer band
        # Add 2 white cards
        arr[300:500, 60:740] = 255
        arr[600:850, 60:740] = 255

        tree = parse_layout_tree(arr)
        assert tree.node_type == "PAGE"
        assert tree.bbox == [0, 0, 800, 1200]
        bands = tree.find_all("BAND")
        assert len(bands) >= 2

    def test_zero_cards_image_compilation(self):
        """Verify compile_layout executes safely on a featureless canvas."""
        arr = np.ones((100, 100, 3), dtype=np.uint8) * 255
        res = compile_layout(arr)
        assert res.tree is not None
        assert res.tree.node_type == "PAGE"
        assert len(res.seams) == 0
        assert len(res.constraint_dag.nodes) == 0


# ===========================================================================
# 2. ConstraintDAG Adversarial Stress Tests
# ===========================================================================

class TestConstraintDAGAdversarial:
    """Stress-test ConstraintDAG cycle breaking, acyclicity, and topological ordering."""

    def test_simple_2_cycle_breaking(self):
        """Verify 2-cycle A -> B -> A is detected and broken."""
        dag = ConstraintDAG()
        dag.add_constraint("A", "B", ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("B", "A", ConstraintType.HORIZONTAL_FLOW)

        assert dag.break_cycles() is True
        assert len(dag._edges) == 1
        order = dag.topological_sort()
        assert len(order) == 2
        pos = {n: i for i, n in enumerate(order)}
        for (u, v) in dag._edges:
            assert pos[u] < pos[v]

    def test_3_cycle_breaking(self):
        """Verify 3-cycle A -> B -> C -> A is detected and broken."""
        dag = ConstraintDAG()
        dag.add_constraint("A", "B", ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("B", "C", ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("C", "A", ConstraintType.HORIZONTAL_FLOW)

        assert dag.break_cycles() is True
        assert len(dag._edges) == 2
        order = dag.topological_sort()
        assert len(order) == 3
        pos = {n: i for i, n in enumerate(order)}
        for (u, v) in dag._edges:
            assert pos[u] < pos[v]

    def test_interleaved_multiple_cycles(self):
        """Verify complex graph with multiple interleaved cycles becomes strictly acyclic."""
        dag = ConstraintDAG()
        dag.add_constraint("A", "B", ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("B", "C", ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("C", "D", ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("D", "E", ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("E", "A", ConstraintType.HORIZONTAL_FLOW)  # 5-cycle

        # Interleaved 2-cycles
        dag.add_constraint("B", "D", ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("D", "B", ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("C", "E", ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("E", "C", ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("A", "C", ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("C", "A", ConstraintType.HORIZONTAL_FLOW)

        assert dag.break_cycles() is True

        order = dag.topological_sort()
        assert len(order) == 5
        pos = {n: i for i, n in enumerate(order)}
        for (u, v) in dag._edges:
            assert pos[u] < pos[v]

    def test_complete_directed_graph_k10_all_cycles(self):
        """Verify complete digraph K10 (90 edges, dense cycles) is reduced to a valid tournament DAG."""
        dag = ConstraintDAG()
        nodes = [f"N{i}" for i in range(10)]
        for u in nodes:
            for v in nodes:
                if u != v:
                    dag.add_constraint(u, v, ConstraintType.HORIZONTAL_FLOW)

        assert len(dag._edges) == 90
        assert dag.break_cycles() is True
        # Tournament on 10 nodes must have exactly 10*9/2 = 45 edges
        assert len(dag._edges) == 45

        order = dag.topological_sort()
        assert len(order) == 10
        pos = {n: i for i, n in enumerate(order)}
        for (u, v) in dag._edges:
            assert pos[u] < pos[v]

    def test_break_cycles_idempotence(self):
        """Verify calling break_cycles on an acyclic graph is a safe no-op."""
        dag = ConstraintDAG()
        dag.add_constraint("A", "B", ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("B", "C", ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("C", "D", ConstraintType.HORIZONTAL_FLOW)

        edges_before = len(dag._edges)
        assert dag.break_cycles() is False
        assert len(dag._edges) == edges_before

    def test_self_loop_breaking(self):
        """Verify self-loop A -> A is detected and removed."""
        dag = ConstraintDAG()
        dag.add_constraint("A", "A", ConstraintType.HORIZONTAL_FLOW)
        assert len(dag._edges) == 1

        assert dag.break_cycles() is True
        assert len(dag._edges) == 0
        assert dag.topological_sort() == ["A"]

    def test_dense_lattice_50_nodes_topological_sort(self):
        """Verify topological sort on dense DAG with 50 nodes and ~600 edges completes in < 50ms."""
        dag = ConstraintDAG()
        N = 50
        nodes = [f"N{i:02d}" for i in range(N)]
        rng = random.Random(42)
        edge_count = 0
        for i in range(N):
            for j in range(i + 1, N):
                if rng.random() < 0.5:
                    dag.add_constraint(nodes[i], nodes[j], ConstraintType.HORIZONTAL_FLOW)
                    edge_count += 1

        assert edge_count > 400
        t0 = time.perf_counter()
        order = dag.topological_sort()
        elapsed_ms = (time.perf_counter() - t0) * 1000

        assert elapsed_ms < 50.0  # Must be fast
        assert len(order) == N
        pos = {n: i for i, n in enumerate(order)}
        for (u, v) in dag._edges:
            assert pos[u] < pos[v]

    def test_topological_sort_deterministic_tie_breaking(self):
        """Verify tie-breaking is strictly deterministic across repeated executions."""
        dag = ConstraintDAG()
        # Diamond and disconnected nodes with multiple valid topological sortings
        dag.add_constraint("Z", "M", ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("B", "M", ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("K", "P", ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("A", "P", ConstraintType.HORIZONTAL_FLOW)

        orders = [dag.topological_sort() for _ in range(25)]
        first_order = orders[0]
        for ord_i in orders:
            assert ord_i == first_order

    def test_disconnected_components_topological_sort(self):
        """Verify topological sort correctly handles graphs with disconnected components."""
        dag = ConstraintDAG()
        dag.add_constraint("A", "B", ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("C", "D", ConstraintType.VERTICAL_STACK)
        dag.nodes.add("ISOLATED")

        order = dag.topological_sort()
        assert len(order) == 5
        pos = {n: i for i, n in enumerate(order)}
        assert pos["A"] < pos["B"]
        assert pos["C"] < pos["D"]
        assert "ISOLATED" in pos


# ===========================================================================
# 3. Transitive Reduction Adversarial Stress Tests
# ===========================================================================

class TestTransitiveReductionAdversarial:
    """Stress-test transitive reduction, reachability preservation, and shortcut pruning."""

    def test_transitive_reduction_diamond_lattice(self):
        """Verify diamond lattice shortcut is pruned while branch paths are preserved."""
        dag = ConstraintDAG()
        dag.add_constraint("A", "B", ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("B", "D", ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("A", "C", ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("C", "D", ConstraintType.HORIZONTAL_FLOW)
        dag.add_constraint("A", "D", ConstraintType.HORIZONTAL_FLOW)  # shortcut!

        assert len(dag._edges) == 5
        dag.reduce_transitive_edges()

        assert len(dag._edges) == 4
        assert not dag.has_edge("A", "D")
        assert dag.has_edge("A", "B")
        assert dag.has_edge("B", "D")
        assert dag.has_edge("A", "C")
        assert dag.has_edge("C", "D")

    def test_transitive_reduction_multi_tier_skips(self):
        """Verify complete DAG on 6 nodes (15 edges) reduces to 5-edge linear backbone."""
        dag = ConstraintDAG()
        nodes = ["A", "B", "C", "D", "E", "F"]
        for i in range(len(nodes)):
            for j in range(i + 1, len(nodes)):
                dag.add_constraint(nodes[i], nodes[j], ConstraintType.HORIZONTAL_FLOW)

        assert len(dag._edges) == 15
        dag.reduce_transitive_edges()

        assert len(dag._edges) == 5
        expected_backbone = {
            ("A", "B"), ("B", "C"), ("C", "D"), ("D", "E"), ("E", "F")
        }
        assert set(dag._edges.keys()) == expected_backbone

    def test_transitive_reduction_preserves_full_reachability_matrix(self):
        """Verify reachability matrix is 100% invariant across transitive reduction on random DAGs."""
        def compute_reachability(dag: ConstraintDAG) -> dict[str, set[str]]:
            reach = {u: set() for u in dag.nodes}
            for u in dag.nodes:
                visited = set()
                stack = [u]
                while stack:
                    curr = stack.pop()
                    for nxt in dag._adj[curr]:
                        if nxt not in visited:
                            visited.add(nxt)
                            stack.append(nxt)
                reach[u] = visited
            return reach

        for seed in range(20):
            rng = random.Random(seed)
            dag = ConstraintDAG()
            N = 15
            nodes = [f"N{i:02d}" for i in range(N)]
            for i in range(N):
                for j in range(i + 1, N):
                    if rng.random() < 0.35:
                        dag.add_constraint(nodes[i], nodes[j], ConstraintType.HORIZONTAL_FLOW)

            before_reach = compute_reachability(dag)
            dag.reduce_transitive_edges()
            after_reach = compute_reachability(dag)

            # 1. Reachability invariant
            for u in dag.nodes:
                assert before_reach[u] == after_reach[u], f"Reachability broken at {u} in seed {seed}!"

            # 2. No transitive shortcuts remain
            for (u, v) in list(dag._edges.keys()):
                visited = set()
                stack = [w for w in dag._adj[u] if w != v]
                has_alternate_path = False
                while stack:
                    curr = stack.pop()
                    if curr == v:
                        has_alternate_path = True
                        break
                    for nxt in dag._adj[curr]:
                        if nxt not in visited:
                            visited.add(nxt)
                            stack.append(nxt)
                assert not has_alternate_path, f"Shortcut ({u}, {v}) still remained!"

    def test_transitive_reduction_idempotence(self):
        """Verify running reduce_transitive_edges multiple times produces identical result."""
        dag = ConstraintDAG()
        nodes = [f"N{i}" for i in range(8)]
        for i in range(len(nodes)):
            for j in range(i + 1, len(nodes)):
                dag.add_constraint(nodes[i], nodes[j], ConstraintType.HORIZONTAL_FLOW)

        dag.reduce_transitive_edges()
        first_edges = set(dag._edges.keys())
        dag.reduce_transitive_edges()
        second_edges = set(dag._edges.keys())

        assert first_edges == second_edges

    def test_transitive_reduction_on_trees_and_stars(self):
        """Verify trees and star graphs retain 100% of their edges without false pruning."""
        # Star graph
        star = ConstraintDAG()
        for i in range(12):
            star.add_constraint("HUB", f"NODE_{i}", ConstraintType.HORIZONTAL_FLOW)
        star.reduce_transitive_edges()
        assert len(star._edges) == 12

        # Binary tree
        tree = ConstraintDAG()
        tree.add_constraint("ROOT", "L", ConstraintType.HORIZONTAL_FLOW)
        tree.add_constraint("ROOT", "R", ConstraintType.HORIZONTAL_FLOW)
        tree.add_constraint("L", "L_L", ConstraintType.HORIZONTAL_FLOW)
        tree.add_constraint("L", "L_R", ConstraintType.HORIZONTAL_FLOW)
        tree.add_constraint("R", "R_L", ConstraintType.HORIZONTAL_FLOW)
        tree.add_constraint("R", "R_R", ConstraintType.HORIZONTAL_FLOW)
        tree.reduce_transitive_edges()
        assert len(tree._edges) == 6


# ===========================================================================
# 4. Coordinate Solver, DTP Grid & Edge Case Tests
# ===========================================================================

class TestCoordinateSolverAndEdgeCases:
    """Stress-test solve_layout_expansion, DTP grid, and coordinate math."""

    def test_solve_layout_expansion_adversarial_inputs(self):
        """Verify coordinate solver handles empty, identical, and extreme translation strings."""
        # 1. Empty original
        s1 = solve_layout_expansion("", "Long expansion text", [0, 0, 100, 30])
        assert s1.delta_w >= 0
        assert s1.target_width >= 100

        # 2. Empty translation
        s2 = solve_layout_expansion("Original text", "", [0, 0, 100, 30])
        assert s2.delta_w == 0
        assert not s2.requires_expansion
        assert s2.target_width == 100

        # 3. Identical strings
        s3 = solve_layout_expansion("Identical", "Identical", [0, 0, 100, 30])
        assert s3.delta_w == 0
        assert not s3.requires_expansion

        # 4. Long Vietnamese translation requiring significant expansion
        s4 = solve_layout_expansion(
            "保存",
            "Lưu toàn bộ thay đổi và cập nhật thông tin người dùng",
            [0, 0, 120, 36],
            font_size_pt=14.0,
        )
        assert s4.delta_w > 100
        assert s4.requires_expansion is True
        assert s4.target_width == 120 + s4.delta_w
        assert s4.adjusted_bbox == [0, 0, 120 + s4.delta_w, 36]

    def test_solve_layout_expansion_font_reduction_floor(self):
        """Verify font size reduction respects the minimum floor (7.0pt)."""
        sol = solve_layout_expansion(
            original_text="短",
            translated_text="This is an astronomically long translated sentence intended to force maximum font reduction",
            container_bbox=[0, 0, 100, 30],
            font_size_pt=14.0,
            allow_font_reduction=True,
            max_width=50,
            min_font_size_pt=7.0,
        )
        assert sol.font_size_pt >= 7.0
        assert sol.font_size_pt <= 14.0
        assert get_font_size_floor() == 7.0

    def test_calculate_downstream_shifts_adversarial(self):
        """Verify cumulative downstream exclusive prefix scan under edge conditions."""
        assert calculate_downstream_shifts([]) == []
        assert calculate_downstream_shifts([40]) == [0]
        assert calculate_downstream_shifts([0, 0, 0]) == [0, 0, 0]
        assert calculate_downstream_shifts([15, 25, 0, 10]) == [0, 15, 40, 40]

    def test_evaluate_row_wrap_adversarial(self):
        """Verify row wrapping calculation handles zero slack, tight margins, and lists of gutters."""
        # Exact fit
        assert evaluate_row_wrap(card_width=200, controls_widths=[80, 80], delta_w=0, gutters=40) is False
        # 1px breach
        assert evaluate_row_wrap(card_width=199, controls_widths=[80, 80], delta_w=0, gutters=40) is True
        # Gutter list
        assert evaluate_row_wrap(card_width=300, controls_widths=[100, 100], delta_w=50, gutters=[60]) is True
        # Empty controls
        assert evaluate_row_wrap(card_width=100, controls_widths=[], delta_w=50) is False
        assert evaluate_row_wrap(card_width=100, controls_widths=[], delta_w=150) is True

    def test_quantize_to_baseline_adversarial(self):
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
        assert res == [0, 5, 12, 100]  # Python banker's rounding for .5

    def test_detect_control_padding_adversarial(self):
        """Verify control padding fallback on sub-4px crops."""
        pad_tiny = detect_control_padding(np.zeros((2, 2, 3), dtype=np.uint8))
        assert pad_tiny.left == 12
        assert pad_tiny.top == 8
        assert pad_tiny.right == 12
        assert pad_tiny.bottom == 8

        # 10x10 pure white crop (no ink)
        pad_white = detect_control_padding(np.ones((10, 10, 3), dtype=np.uint8) * 255)
        assert pad_white.left == 12
        assert pad_white.top == 8
