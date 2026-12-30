"""Deterministic Computer Vision Layout Compiler.

Constructs hierarchical LayoutTrees, builds Spatial Anchor Constraint DAGs,
extracts DTP grids and control paddings, and deterministically solves target
coordinates using TrueType FreeType advance metrics without coordinate drift.

Strictly pure NumPy + Pillow (PIL) and standard library. Zero OpenCV (cv2) or scipy.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from enum import Enum
import math
from pathlib import Path
from typing import Any
import unicodedata
import numpy as np
from PIL import Image, ImageFont

from infitrans.engine import facts
from infitrans.engine import font_metrics
from infitrans.engine.layout_preservation.classifier import classify_components
from infitrans.engine.layout_preservation.models import (
    SeamDescriptor,
    UIComponent,
    UIComponentType,
)


# ---------------------------------------------------------------------------
# Data Classes & Enums
# ---------------------------------------------------------------------------

@dataclass
class DTPGrid:
    """Design-to-print grid specifications extracted from page geometry."""

    baseline_rhythm: int = 8
    content_column: tuple[int, int] = (0, 0)
    column_width: int = 0
    margins: dict[str, int] = field(
        default_factory=lambda: {"left": 0, "right": 0, "top": 0, "bottom": 0}
    )
    card_gutters: list[int] = field(default_factory=list)


@dataclass
class ControlPadding:
    """Internal padding from UI control border to text ink."""

    left: int = 8
    top: int = 8
    right: int = 8
    bottom: int = 8


class LayoutTreeNode:
    """Hierarchical layout tree node representing a visual document region."""

    def __init__(
        self,
        id: str,
        node_type: str,
        bbox: list[int] | tuple[int, int, int, int],
        parent: LayoutTreeNode | None = None,
        children: list[LayoutTreeNode] | None = None,
        properties: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        self.id: str = str(id)
        self.node_type: str = str(node_type)
        self.bbox: list[int] = list(bbox)
        self.parent: LayoutTreeNode | None = parent
        self.children: list[LayoutTreeNode] = list(children) if children is not None else []
        props = properties if properties is not None else (metadata if metadata is not None else {})
        self.properties: dict[str, Any] = props
        self.metadata: dict[str, Any] = props

        for child in self.children:
            child.parent = self

    def add_child(self, child: LayoutTreeNode) -> None:
        """Add child node and establish bidirectional parent-child link."""
        child.parent = self
        self.children.append(child)

    def find_all(self, node_type: str) -> list[LayoutTreeNode]:
        """Recursively retrieve all descendant nodes matching node_type."""
        results: list[LayoutTreeNode] = []
        if self.node_type == node_type:
            results.append(self)
        for child in self.children:
            results.extend(child.find_all(node_type))
        return results

    def max_depth(self) -> int:
        """Calculate maximum tree depth rooted at this node (leaf depth = 1)."""
        if not self.children:
            return 1
        return 1 + max(c.max_depth() for c in self.children)

    def get_sorted_children(self) -> list[LayoutTreeNode]:
        """Return children sorted in spatial reading order (y0, then x0)."""
        return sorted(self.children, key=lambda c: (c.bbox[1], c.bbox[0]))

    def __repr__(self) -> str:
        return (
            f"<LayoutTreeNode id={self.id!r} type={self.node_type!r} "
            f"bbox={self.bbox} children={len(self.children)}>"
        )


class ConstraintType(str, Enum):
    """Spatial anchor and flow constraint types for layout DAG."""

    HORIZONTAL_FLOW = "HORIZONTAL_FLOW"
    VERTICAL_STACK = "VERTICAL_STACK"
    CONTAINMENT = "CONTAINMENT"
    ALIGN_LEFT = "ALIGN_LEFT"
    ALIGN_RIGHT = "ALIGN_RIGHT"
    ALIGN_TOP = "ALIGN_TOP"
    ALIGN_BOTTOM = "ALIGN_BOTTOM"
    RIGID_ANCHOR = "RIGID_ANCHOR"


@dataclass
class ConstraintEdge:
    """Directed edge in ConstraintDAG representing a spatial relationship."""

    src: str
    dst: str
    constraint_type: ConstraintType
    min_gap: float = 0.0
    param: float = 0.0
    properties: dict[str, Any] = field(default_factory=dict)


class ConstraintDAG:
    """Directed Acyclic Graph governing spatial layout constraints."""

    def __init__(self) -> None:
        self.nodes: set[str] = set()
        self._nodes: set[str] = self.nodes
        self._edges: dict[tuple[str, str], ConstraintEdge] = {}
        self._adj: dict[str, set[str]] = defaultdict(set)
        self._rev_adj: dict[str, set[str]] = defaultdict(set)
        self._containments: dict[str, str] = {}  # child -> parent
        self._containment_pairs: set[tuple[str, str]] = set()
        self._alignments: set[frozenset[str]] = set()

    def add_constraint(
        self,
        src: str,
        dst: str,
        constraint_type: ConstraintType,
        min_gap: float = 0.0,
        param: float = 0.0,
        **kwargs: Any,
    ) -> None:
        """Add directed constraint from src to dst."""
        u, v = str(src), str(dst)
        self.nodes.add(u)
        self.nodes.add(v)

        edge = ConstraintEdge(
            src=u,
            dst=v,
            constraint_type=constraint_type,
            min_gap=float(min_gap),
            param=float(param),
            properties=kwargs,
        )
        self._edges[(u, v)] = edge
        self._adj[u].add(v)
        self._rev_adj[v].add(u)

        if constraint_type == ConstraintType.CONTAINMENT:
            # u contains v: u is parent, v is child (strictly directional)
            self._containments[v] = u
            self._containment_pairs.add((u, v))

        align_types = {
            ConstraintType.ALIGN_LEFT,
            ConstraintType.ALIGN_RIGHT,
            ConstraintType.ALIGN_TOP,
            ConstraintType.ALIGN_BOTTOM,
        }
        if constraint_type in align_types:
            self._alignments.add(frozenset([u, v]))

    def has_edge(self, src: str, dst: str) -> bool:
        """Check if a directed edge exists from src to dst."""
        return (str(src), str(dst)) in self._edges

    def is_contained(self, child: str, parent: str) -> bool:
        """Query if child element is constrained by CONTAINMENT inside parent."""
        c, p = str(child), str(parent)
        if c == p:
            return False
        if (p, c) in self._containment_pairs:
            return True
        edge = self._edges.get((p, c))
        if edge and edge.constraint_type == ConstraintType.CONTAINMENT:
            return True
        visited: set[str] = set()
        curr = self._containments.get(c)
        while curr is not None and curr not in visited:
            if curr == p:
                return True
            visited.add(curr)
            curr = self._containments.get(curr)
        return False

    def has_alignment(self, node1: str, node2: str) -> bool:
        """Query if an alignment constraint connects node1 and node2."""
        return frozenset([str(node1), str(node2)]) in self._alignments

    def topological_sort(self) -> list[str]:
        """Compute deterministic topological ordering of all nodes."""
        in_degree: dict[str, int] = {n: 0 for n in self.nodes}
        for (u, v) in self._edges:
            in_degree[v] = in_degree.get(v, 0) + 1

        queue: list[str] = sorted([n for n in self.nodes if in_degree[n] == 0])
        order: list[str] = []

        while queue:
            u = queue.pop(0)
            order.append(u)
            for v in sorted(self._adj[u]):
                in_degree[v] -= 1
                if in_degree[v] == 0:
                    queue.append(v)
                    queue.sort()

        if len(order) < len(self.nodes):
            for n in sorted(self.nodes):
                if n not in order:
                    order.append(n)

        return order

    def break_cycles(self) -> bool:
        """Detect and break cycles by removing back-edges via 3-color DFS."""
        color: dict[str, int] = {n: 0 for n in self.nodes}  # 0: white, 1: gray, 2: black
        cycles_broken = False

        def dfs(u: str) -> None:
            nonlocal cycles_broken
            color[u] = 1
            for v in list(self._adj[u]):
                if color[v] == 1:
                    if (u, v) in self._edges:
                        del self._edges[(u, v)]
                    self._adj[u].remove(v)
                    self._rev_adj[v].remove(u)
                    cycles_broken = True
                elif color[v] == 0:
                    dfs(v)
            color[u] = 2

        for n in sorted(self.nodes):
            if color[n] == 0:
                dfs(n)

        return cycles_broken

    def reduce_transitive_edges(self) -> None:
        """Remove redundant transitive shortcut edges from the DAG."""
        def reachable(start: str, target: str, visited: set[str] | None = None) -> bool:
            if visited is None:
                visited = set()
            for nxt in self._adj[start]:
                if nxt == target:
                    return True
                if nxt not in visited:
                    visited.add(nxt)
                    if reachable(nxt, target, visited):
                        return True
            return False

        redundant: list[tuple[str, str]] = []
        for (u, v) in list(self._edges.keys()):
            for w in self._adj[u]:
                if w != v and reachable(w, v):
                    redundant.append((u, v))
                    break

        for (u, v) in redundant:
            if (u, v) in self._edges:
                del self._edges[(u, v)]
            if v in self._adj[u]:
                self._adj[u].remove(v)
            if u in self._rev_adj[v]:
                self._rev_adj[v].remove(u)


@dataclass
class LayoutSolution:
    """Deterministic coordinate and dimension solution for layout adjustments."""

    target_width: int
    delta_w: int
    target_height: int = 0
    delta_h: int = 0
    adjusted_bbox: list[int] = field(default_factory=list)
    shift_x: int = 0
    shift_y: int = 0
    font_size_pt: float = 12.0
    requires_expansion: bool = False
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class LayoutCompilationResult:
    """Full compilation output containing tree, constraint DAG, and seams."""

    tree: LayoutTreeNode
    constraint_dag: ConstraintDAG
    seams: list[SeamDescriptor] = field(default_factory=list)
    grid: DTPGrid | None = None


# ---------------------------------------------------------------------------
# Helpers & Image Preprocessing
# ---------------------------------------------------------------------------

def _ensure_rgb_array(img: str | Path | Image.Image | np.ndarray) -> np.ndarray:
    """Normalize image input into uint8 HxWx3 NumPy array."""
    if isinstance(img, (str, Path)):
        with Image.open(img) as pil_img:
            return np.asarray(pil_img.convert("RGB"), dtype=np.uint8)
    if isinstance(img, Image.Image):
        return np.asarray(img.convert("RGB"), dtype=np.uint8)
    if isinstance(img, np.ndarray):
        arr = img
        if arr.dtype != np.uint8:
            arr = np.clip(arr, 0, 255).astype(np.uint8)
        if arr.ndim == 2:
            return np.stack([arr] * 3, axis=-1)
        if arr.ndim == 3:
            if arr.shape[2] == 4:
                return arr[:, :, :3]
            if arr.shape[2] == 3:
                return arr
            if arr.shape[2] == 1:
                return np.repeat(arr, 3, axis=-1)
    raise ValueError(f"Unsupported image type: {type(img)}")


# ---------------------------------------------------------------------------
# Pure NumPy / PIL Layout Tree Parser (F10)
# ---------------------------------------------------------------------------

_NON_TEXT_CONTROL_TYPES = frozenset(
    {
        UIComponentType.RADIO_BUTTON,
        UIComponentType.RADIO,
        UIComponentType.CHECKBOX,
        UIComponentType.ICON,
    }
)


def parse_layout_tree(img: str | Path | Image.Image | np.ndarray) -> LayoutTreeNode:
    """Parse image structure into a hierarchical LayoutTreeNode AST."""
    arr = _ensure_rgb_array(img)
    H, W = arr.shape[:2]

    root = LayoutTreeNode(id="root_page", node_type="PAGE", bbox=[0, 0, W, H])

    # 1. Background and full-width color bands (header, footer)
    bg = facts.page_background(arr)
    bands = facts.colour_bands(arr, bg)
    for i, b in enumerate(bands):
        band_node = LayoutTreeNode(
            id=f"band_{i+1}",
            node_type="BAND",
            bbox=[0, int(b["y0"]), W, int(b["y1"])],
            properties={"colour": b.get("colour")},
        )
        root.add_child(band_node)

    # 2. Content column and white cards
    col = facts.content_column(arr, bg, bands)
    cx0, cx1 = col if col else (0, W)
    raw_cards = facts.white_cards(arr, bg, bands)
    buttons = facts.solid_buttons(arr, bg, bands)
    cards, _, _, _ = facts._extract_split_bars_and_top_zone(
        arr, bg, bands, col, raw_cards, buttons
    )
    if not cards and raw_cards:
        cards = raw_cards

    comps = classify_components(arr)
    white_card_map = {
        (c.bbox[1], c.bbox[3]): (c.bbox[0], c.bbox[2])
        for c in comps
        if c.comp_type == UIComponentType.WHITE_CARD
    }

    card_nodes: list[LayoutTreeNode] = []
    for i, (cy0, cy1) in enumerate(cards):
        kx0, kx1 = white_card_map.get((int(cy0), int(cy1)), (cx0, cx1))
        card_node = LayoutTreeNode(
            id=f"card_{i+1}",
            node_type="CARD",
            bbox=[int(kx0), int(cy0), int(kx1), int(cy1)],
        )
        root.add_child(card_node)
        card_nodes.append(card_node)

    # 3. Classify internal controls and attach into cards via ROW containers
    ctrl_comps = [
        c for c in comps
        if c.comp_type not in (UIComponentType.WHITE_CARD, UIComponentType.CARD)
    ]

    for card_node in card_nodes:
        bx0, by0, bx1, by1 = card_node.bbox
        in_card_comps = [
            c for c in ctrl_comps
            if by0 <= c.bbox[1] and c.bbox[3] <= by1 + 8
        ]
        if not in_card_comps:
            continue

        in_card_comps.sort(key=lambda c: (c.bbox[1], c.bbox[0]))
        rows: list[list[Any]] = []
        for c in in_card_comps:
            if rows and abs(c.bbox[1] - rows[-1][0].bbox[1]) <= 16:
                rows[-1].append(c)
            else:
                rows.append([c])

        for r_idx, row_items in enumerate(rows, start=1):
            rx0 = min(c.bbox[0] for c in row_items)
            ry0 = min(c.bbox[1] for c in row_items)
            rx1 = max(c.bbox[2] for c in row_items)
            ry1 = max(c.bbox[3] for c in row_items)
            row_node = LayoutTreeNode(
                id=f"{card_node.id}_row_{r_idx}",
                node_type="ROW",
                bbox=[rx0, ry0, rx1, ry1],
            )
            for c in row_items:
                ctrl_node = LayoutTreeNode(
                    id=f"control_{c.id}",
                    node_type="CONTROL",
                    bbox=list(c.bbox),
                    properties={
                        "comp_type": c.comp_type.value,
                        "is_invariant": c.is_invariant,
                    },
                )
                cw = c.bbox[2] - c.bbox[0]
                ch = c.bbox[3] - c.bbox[1]
                if c.comp_type not in _NON_TEXT_CONTROL_TYPES and cw > 24 and ch > 12:
                    text_node = LayoutTreeNode(
                        id=f"text_{c.id}",
                        node_type="TEXT",
                        bbox=[c.bbox[0] + 8, c.bbox[1] + 4, c.bbox[2] - 8, c.bbox[3] - 4],
                    )
                    ctrl_node.add_child(text_node)
                row_node.add_child(ctrl_node)
            card_node.add_child(row_node)

    return root


# ---------------------------------------------------------------------------
# DTP Grid & Guide Extraction (F1)
# ---------------------------------------------------------------------------

def extract_dtp_grid(img: str | Path | Image.Image | np.ndarray) -> DTPGrid:
    """Extract baseline grid, column guides, margins, and gutters from image."""
    arr = _ensure_rgb_array(img)
    H, W = arr.shape[:2]

    bg = facts.page_background(arr)
    bands = facts.colour_bands(arr, bg)
    col = facts.content_column(arr, bg, bands)
    if col is None:
        col = (0, W)
    cx0, cx1 = col
    col_w = max(0, cx1 - cx0)

    top_margin = int(bands[0]["y1"]) if bands and bands[0]["y0"] <= 16 else 0
    bot_margin = int(H - bands[-1]["y0"]) if bands and bands[-1]["y1"] >= H - 16 else 0
    margins = {
        "left": int(cx0),
        "right": int(max(0, W - cx1)),
        "top": top_margin,
        "bottom": bot_margin,
    }

    raw_cards = facts.white_cards(arr, bg, bands)
    buttons = facts.solid_buttons(arr, bg, bands)
    cards, _, _, _ = facts._extract_split_bars_and_top_zone(
        arr, bg, bands, col, raw_cards, buttons
    )
    if not cards and raw_cards:
        cards = raw_cards

    card_gutters: list[int] = []
    if cards and len(cards) >= 2:
        for i in range(1, len(cards)):
            gap = int(cards[i][0] - cards[i - 1][1])
            if gap > 0:
                card_gutters.append(gap)

    baseline_rhythm = 8 if (H % 8 == 0 or H % 4 != 0) else 4

    return DTPGrid(
        baseline_rhythm=baseline_rhythm,
        content_column=col,
        column_width=col_w,
        margins=margins,
        card_gutters=card_gutters,
    )


def detect_control_padding(crop: np.ndarray) -> ControlPadding:
    """Detect internal left, right, top, and bottom padding of a control crop."""
    H, W = crop.shape[:2]
    if H < 4 or W < 4:
        return ControlPadding(left=12, top=8, right=12, bottom=8)

    gray = np.mean(crop, axis=2).astype(np.uint8)
    ink = gray < 220
    if H > 2 and W > 2:
        inner_ink = np.zeros_like(ink)
        inner_ink[1:-1, 1:-1] = ink[1:-1, 1:-1]
    else:
        inner_ink = ink

    if inner_ink.any():
        ys, xs = np.nonzero(inner_ink)
        left = int(xs.min())
        right = int(W - 1 - xs.max())
        top = int(ys.min())
        bottom = int(H - 1 - ys.max())
        return ControlPadding(
            left=max(8, left),
            top=max(4, top),
            right=max(8, right),
            bottom=max(4, bottom),
        )

    return ControlPadding(left=12, top=8, right=12, bottom=8)


# ---------------------------------------------------------------------------
# TrueType Advance Font Metrics & Coordinate Solver (F12)
# ---------------------------------------------------------------------------

def measure_advance_width(
    text: str,
    font_size_pt: float,
    font_path: str | None = None,
    font_name: str = "Arial",
    bold: bool = False,
) -> float:
    """Calculate exact TrueType/FreeType advance width in CSS pixels (96 DPI)."""
    if not text or font_size_pt <= 0:
        return 0.0

    if "\n" in text or "\r" in text or "\u2028" in text or "\u2029" in text:
        parts = text.splitlines()
        if not parts:
            return 0.0
        return max(
            measure_advance_width(
                ln,
                font_size_pt=font_size_pt,
                font_path=font_path,
                font_name=font_name,
                bold=bold,
            )
            for ln in parts
        )

    clean_text = "".join(
        " " if (ord(ch) < 32 or ord(ch) == 127) else ch for ch in text
    )
    if not clean_text:
        return 0.0

    px_per_pt = 96.0 / 72.0

    # Tier 1: User-specified FreeType font file
    if font_path:
        try:
            pil_font = ImageFont.truetype(font_path, int(round(font_size_pt * px_per_pt)))
            return float(pil_font.getlength(clean_text))
        except Exception:
            pass

    # Tier 2: System FreeType engine via font_metrics with CJK run splitting
    if font_metrics is not None:
        try:
            pt_w = float(
                font_metrics.measure_text_width_pt(
                    text, font_name=font_name, font_pt=font_size_pt, bold=bold
                )
            )
            return pt_w * px_per_pt
        except Exception:
            pass

    # Tier 3: Universal Unicode East Asian width heuristic
    w = 0.0
    for ch in unicodedata.normalize("NFC", text):
        ea = unicodedata.east_asian_width(ch)
        if ea in ("W", "F"):
            w += font_size_pt * 1.00 * px_per_pt
        elif ch.isspace():
            w += font_size_pt * 0.28 * px_per_pt
        elif ch.isdigit():
            w += font_size_pt * 0.56 * px_per_pt
        else:
            w += font_size_pt * 0.54 * px_per_pt
    return w


def solve_layout_expansion(
    original_text: str | LayoutCompilationResult,
    translated_text: str | dict[str, str] = "",
    container_bbox: list[int | float] | tuple[int | float, ...] | None = None,
    font_size_pt: float = 12.0,
    font_path: str | None = None,
    font_name: str = "Arial",
    bold: bool = False,
    min_font_size_pt: float = 7.0,
    allow_font_reduction: bool = False,
    max_width: int | None = None,
    font_catalog: Any = None,
) -> LayoutSolution:
    """Deterministically compute container expansion delta and target dimensions."""
    if isinstance(original_text, LayoutCompilationResult):
        comp_res = original_text
        trans_map = translated_text if isinstance(translated_text, dict) else {}
        if not trans_map:
            return LayoutSolution(target_width=0, delta_w=0)

        # Traverse AST for matching node IDs
        node_index: dict[str, LayoutTreeNode] = {}
        stack = [comp_res.tree]
        while stack:
            curr = stack.pop()
            node_index[curr.id] = curr
            stack.extend(curr.children)

        matched_ids = [nid for nid in trans_map if nid in node_index]
        if not matched_ids:
            return LayoutSolution(target_width=0, delta_w=0)

        max_delta_w = 0
        total_delta_h = 0
        max_target_w = 0
        max_target_h = 0
        node_solutions: dict[str, dict[str, Any]] = {}
        rhythm = comp_res.grid.baseline_rhythm if comp_res.grid else 8

        for nid in matched_ids:
            node = node_index[nid]
            parent_w: int | None = None
            anc = node.parent
            while anc is not None:
                if anc.node_type in ("CARD", "PAGE"):
                    parent_w = max(40, int(anc.bbox[2] - anc.bbox[0]) - 64)
                    break
                anc = anc.parent
            orig_txt = str(node.properties.get("text", ""))
            sub_sol = solve_layout_expansion(
                original_text=orig_txt,
                translated_text=str(trans_map[nid]),
                container_bbox=node.bbox,
                font_size_pt=font_size_pt,
                font_path=font_path,
                font_name=font_name,
                bold=bold,
                min_font_size_pt=min_font_size_pt,
                allow_font_reduction=True,
                max_width=parent_w,
            )
            max_delta_w = max(max_delta_w, sub_sol.delta_w)
            max_target_w = max(max_target_w, sub_sol.target_width)
            total_delta_h += sub_sol.delta_h
            max_target_h = max(max_target_h, sub_sol.target_height)
            node_solutions[nid] = {
                "delta_w": sub_sol.delta_w,
                "delta_h": sub_sol.delta_h,
                "target_width": sub_sol.target_width,
                "target_height": sub_sol.target_height,
                "font_size_pt": sub_sol.font_size_pt,
            }

        quant_dh = quantize_to_baseline(total_delta_h, baseline_rhythm=rhythm)
        return LayoutSolution(
            target_width=max_target_w,
            delta_w=max_delta_w,
            target_height=max_target_h,
            delta_h=quant_dh,
            font_size_pt=font_size_pt,
            requires_expansion=(max_delta_w > 0 or quant_dh > 0),
            details={"node_solutions": node_solutions},
        )

    orig_str = str(original_text) if original_text is not None else ""
    trans_str = str(translated_text) if translated_text is not None else ""
    bbox = list(container_bbox) if container_bbox is not None else [0, 0, 100, 40]
    orig_w = int(round(bbox[2] - bbox[0]))
    orig_h = int(round(bbox[3] - bbox[1]))

    if orig_str == trans_str or not trans_str:
        return LayoutSolution(
            target_width=orig_w,
            delta_w=0,
            target_height=orig_h,
            delta_h=0,
            adjusted_bbox=bbox,
            font_size_pt=float(font_size_pt),
            requires_expansion=False,
        )

    chosen_font_size = float(font_size_pt)

    # Measure advance widths in CSS pixels
    text_w_px = measure_advance_width(
        trans_str, chosen_font_size, font_path=font_path, font_name=font_name, bold=bold
    )
    if orig_str:
        orig_inner_w_px = measure_advance_width(
            orig_str, chosen_font_size, font_path=font_path, font_name=font_name, bold=bold
        )
    else:
        orig_inner_w_px = float(orig_w)

    # Optional font reduction down to floor if constrained
    if allow_font_reduction and max_width is not None and text_w_px > max_width:
        scale = max_width / max(1.0, text_w_px)
        scaled_size = max(min_font_size_pt, chosen_font_size * scale)
        if scaled_size < chosen_font_size:
            chosen_font_size = scaled_size
            text_w_px = measure_advance_width(
                trans_str, chosen_font_size, font_path=font_path, font_name=font_name, bold=bold
            )
            if orig_str:
                orig_inner_w_px = measure_advance_width(
                    orig_str, chosen_font_size, font_path=font_path, font_name=font_name, bold=bold
                )

    raw_delta = text_w_px - orig_inner_w_px
    delta_w = max(0, int(round(raw_delta)))
    target_width = max(orig_w, orig_w + delta_w)

    delta_h = 0
    target_height = orig_h
    if max_width is not None and text_w_px > max_width:
        target_width = max(orig_w, int(max_width))
        delta_w = max(0, target_width - orig_w)
        num_lines = max(1, int(math.ceil(text_w_px / max(1.0, float(max_width)))))
        line_h_px = int(math.ceil(chosen_font_size * (96.0 / 72.0) * 1.35))
        req_h = num_lines * line_h_px
        if req_h > orig_h:
            delta_h = quantize_to_baseline(req_h - orig_h, baseline_rhythm=4)
            target_height = orig_h + delta_h

    adjusted_bbox = [bbox[0], bbox[1], bbox[0] + target_width, bbox[1] + target_height]

    return LayoutSolution(
        target_width=target_width,
        delta_w=delta_w,
        target_height=target_height,
        delta_h=delta_h,
        adjusted_bbox=adjusted_bbox,
        font_size_pt=chosen_font_size,
        requires_expansion=(delta_w > 0 or delta_h > 0),
    )


def calculate_downstream_shifts(card_deltas: list[int]) -> list[int]:
    """Calculate cumulative vertical downstream shift deltas (exclusive prefix scan)."""
    shifts: list[int] = [0] * len(card_deltas)
    cumulative = 0
    for i in range(len(card_deltas)):
        shifts[i] = cumulative
        cumulative += card_deltas[i]
    return shifts


def evaluate_row_wrap(
    card_width: int,
    controls_widths: list[int],
    delta_w: int = 0,
    gutters: list[int] | int = 16,
) -> bool:
    """Evaluate whether an expanded control breaches row slack and forces row wrapping."""
    total_controls = sum(controls_widths)
    if isinstance(gutters, (list, tuple)):
        total_gutters = sum(gutters)
    else:
        total_gutters = gutters * max(0, len(controls_widths) - 1)
    total_required = total_controls + total_gutters + delta_w
    return total_required > card_width


def get_font_size_floor() -> float:
    """Return the minimum allowable font size floor for DTP legibility (7.0pt)."""
    return 7.0


def quantize_to_baseline(height: int | float, baseline_rhythm: int = 8) -> int:
    """Quantize height upwards to modular baseline grid rhythm."""
    if height <= 0:
        return 0
    rhythm = max(1, baseline_rhythm)
    return int(math.ceil(height / rhythm)) * rhythm


def round_coordinates(coords: list[float] | tuple[float, ...]) -> list[int]:
    """Round sub-pixel fractional coordinates to nearest integer pixels."""
    return [int(round(c)) for c in coords]


_FIXED_HEIGHT_CONTROL_TYPES = frozenset(
    {
        UIComponentType.INPUT_FIELD,
        UIComponentType.INPUT,
        UIComponentType.BUTTON_CONTAINER,
        UIComponentType.BUTTON,
        UIComponentType.RADIO_BUTTON,
        UIComponentType.RADIO,
        UIComponentType.CHECKBOX,
        UIComponentType.ICON,
        UIComponentType.SHADED_DROPZONE,
    }
)


def find_control_safe_seam_y(
    arr: np.ndarray,
    y_min: int,
    y_max: int,
    ui_components: list[UIComponent] | None = None,
    x_span: tuple[int, int] | None = None,
    extra_blocked_spans: list[tuple[int, int]] | None = None,
) -> int | None:
    """Find a uniform horizontal seam row y in [y_min, y_max) strictly outside fixed controls.

    Verifies:
    1. Row y does not intersect any fixed-height UI control (inputs, buttons, radios,
       checkboxes, icons, dropzones) or extra_blocked_spans.
    2. Vertical row-to-row continuity: p99.5(|arr[y] - arr[y-1]|) <= 2.0 across x_span.
    3. Interior horizontal uniformity: no internal vertical borders or glyph ink inside
       the inner span (sx0 + 16 .. sx1 - 16).
    """
    H, W = arr.shape[:2]
    lo = max(1, min(H - 1, int(y_min)))
    hi = max(lo, min(H, int(y_max)))
    if hi <= lo:
        return None

    blocked = np.zeros(H, dtype=bool)
    if ui_components:
        for c in ui_components:
            if c.comp_type in _FIXED_HEIGHT_CONTROL_TYPES:
                blocked[max(0, c.bbox[1] - 2) : min(H, c.bbox[3] + 2)] = True
    if extra_blocked_spans:
        for by0, by1 in extra_blocked_spans:
            blocked[max(0, int(by0) - 1) : min(H, int(by1) + 1)] = True

    sx0, sx1 = x_span if x_span is not None else (0, W)
    sx0 = max(0, min(W, int(sx0)))
    sx1 = max(sx0, min(W, int(sx1)))
    if sx1 - sx0 < 8:
        return None

    mid_target = (lo + hi) // 2
    best_y: int | None = None
    best_dist = H + 1

    ix0 = sx0 + 16 if (sx1 - sx0) > 40 else sx0
    ix1 = sx1 - 16 if (sx1 - sx0) > 40 else sx1

    for y in range(lo, hi):
        if blocked[y]:
            continue
        v_diff = np.abs(
            arr[y, sx0:sx1].astype(np.int16) - arr[y - 1, sx0:sx1].astype(np.int16)
        ).max(axis=-1)
        if float(np.percentile(v_diff, 99.5)) > 2.0:
            continue
        inner_row = arr[y, ix0:ix1].astype(np.int16)
        if inner_row.shape[0] >= 4:
            med_rgb = np.median(inner_row, axis=0)
            h_dev = np.abs(inner_row - med_rgb).max(axis=-1)
            if float(np.percentile(h_dev, 99.5)) > 3.0:
                continue
        dist = abs(y - mid_target)
        if dist < best_dist:
            best_dist = dist
            best_y = y
            if dist == 0:
                break

    return best_y


# ---------------------------------------------------------------------------
# End-to-End Layout Compilation Pipeline
# ---------------------------------------------------------------------------

def compile_layout(
    img: str | Path | Image.Image | np.ndarray,
) -> LayoutCompilationResult:
    """Compile page geometry into layout tree, spatial constraint DAG, and seams."""
    arr = _ensure_rgb_array(img)
    grid = extract_dtp_grid(arr)
    tree = parse_layout_tree(arr)
    comps = classify_components(arr)

    dag = ConstraintDAG()
    card_nodes = tree.find_all("CARD")
    for i in range(len(card_nodes) - 1):
        gap = grid.card_gutters[i] if i < len(grid.card_gutters) else 32
        dag.add_constraint(
            card_nodes[i].id,
            card_nodes[i + 1].id,
            ConstraintType.VERTICAL_STACK,
            min_gap=gap,
        )

    for card in card_nodes:
        controls = card.find_all("CONTROL")
        for ctrl in controls:
            dag.add_constraint(card.id, ctrl.id, ConstraintType.CONTAINMENT)

        # Record control-safe intra-card horizontal seam candidates between rows
        rows = sorted(
            [ch for ch in card.children if ch.node_type == "ROW"],
            key=lambda r: r.bbox[1],
        )
        intra_seams: list[int] = []
        cx0, cy0, cx1, cy1 = card.bbox
        if rows:
            for r_idx in range(len(rows) - 1):
                cand = find_control_safe_seam_y(
                    arr,
                    rows[r_idx].bbox[3] + 2,
                    rows[r_idx + 1].bbox[1] - 2,
                    ui_components=comps,
                    x_span=(cx0, cx1),
                )
                if cand is not None:
                    intra_seams.append(cand)
            tail_cand = find_control_safe_seam_y(
                arr,
                rows[-1].bbox[3] + 4,
                cy1 - 6,
                ui_components=comps,
                x_span=(cx0, cx1),
            )
            if tail_cand is not None:
                intra_seams.append(tail_cand)
        else:
            body_cand = find_control_safe_seam_y(
                arr, cy0 + 8, cy1 - 8, ui_components=comps, x_span=(cx0, cx1)
            )
            if body_cand is not None:
                intra_seams.append(body_cand)
        card.properties["candidate_seams"] = intra_seams

    seams: list[SeamDescriptor] = []
    for i in range(len(card_nodes) - 1):
        g_top = card_nodes[i].bbox[3]
        g_bot = card_nodes[i + 1].bbox[1]
        safe_y = find_control_safe_seam_y(arr, g_top + 1, g_bot - 1, ui_components=comps)
        seam_y = safe_y if safe_y is not None else (g_top + g_bot) // 2
        seams.append(
            SeamDescriptor(
                seam_type="horizontal_gutter",
                axis="y",
                coord=seam_y,
                delta=0,
            )
        )

    return LayoutCompilationResult(
        tree=tree,
        constraint_dag=dag,
        seams=seams,
        grid=grid,
    )
