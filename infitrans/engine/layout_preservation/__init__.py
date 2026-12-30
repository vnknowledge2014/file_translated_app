"""Layout preservation engine package."""

from infitrans.engine.layout_preservation.models import (
    DTPRole,
    RedlineReport,
    SeamDescriptor,
    UIComponent,
    UIComponentType,
    classify_typographic_role,
)
from infitrans.engine.layout_preservation.redline import (
    compute_redline_metrics,
    generate_redline_diff,
    read_png_peer_baselines,
    read_png_redline_metadata,
)
from infitrans.engine.layout_preservation.classifier import (
    classify_components,
)
from infitrans.engine.layout_preservation.inpainting import (
    dilate_mask,
    generate_precision_text_mask,
    inpaint_pixel_preserving,
)
from infitrans.engine.layout_preservation.elastic_seam import (
    SeamRegistry,
    apply_container_3slice_seam,
    apply_seams,
    compute_effective_cap_w,
    expand_container_3slice,
    insert_1d_gutter_seam,
    insert_1d_vertical_seam,
    map_bbox,
    map_point,
    sample_gutter_background,
)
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
    find_control_safe_seam_y,
    get_font_size_floor,
    parse_layout_tree,
    quantize_to_baseline,
    round_coordinates,
    solve_layout_expansion,
)

__all__ = [
    "DTPRole",
    "RedlineReport",
    "SeamDescriptor",
    "UIComponent",
    "UIComponentType",
    "classify_typographic_role",
    "compute_redline_metrics",
    "generate_redline_diff",
    "read_png_peer_baselines",
    "read_png_redline_metadata",
    "check_redline",
    "classify_components",
    "dilate_mask",
    "generate_precision_text_mask",
    "inpaint_pixel_preserving",
    "expand_container_3slice",
    "insert_1d_gutter_seam",
    "insert_1d_vertical_seam",
    "apply_seams",
    "apply_container_3slice_seam",
    "sample_gutter_background",
    "compute_effective_cap_w",
    "map_point",
    "map_bbox",
    "SeamRegistry",
    "ConstraintDAG",
    "ConstraintType",
    "ControlPadding",
    "DTPGrid",
    "LayoutCompilationResult",
    "LayoutSolution",
    "LayoutTreeNode",
    "calculate_downstream_shifts",
    "compile_layout",
    "detect_control_padding",
    "evaluate_row_wrap",
    "extract_dtp_grid",
    "find_control_safe_seam_y",
    "get_font_size_floor",
    "parse_layout_tree",
    "quantize_to_baseline",
    "round_coordinates",
    "solve_layout_expansion",
]


def __getattr__(name: str):
    if name == "check_redline":
        from infitrans.engine.verify import check_redline

        return check_redline
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

