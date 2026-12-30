"""Layout Preservation Data Models and DTP Specifications.

Defines:
- DTP typographic roles (BUTTON_ACTION, FIELD_LABEL, PLACEHOLDER_HINT, NAV_CAPTION, BODY_PROSE, TITLE_H1)
- Role classification heuristics
- UI component representations and invariant classification
- Elastic seam descriptors (1D gutters, 3-slice container expansions)
- Redline verification reports and scoring rubrics
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any
import numpy as np


class DTPRole(str, Enum):
    """Semantic typographic roles adhering to DTP design principles."""

    BUTTON_ACTION = "BUTTON_ACTION"
    FIELD_LABEL = "FIELD_LABEL"
    PLACEHOLDER_HINT = "PLACEHOLDER_HINT"
    NAV_CAPTION = "NAV_CAPTION"
    BODY_PROSE = "BODY_PROSE"
    TITLE_H1 = "TITLE_H1"


def classify_typographic_role(
    text: str,
    font_size_pt: float = 12.0,
    is_button: bool = False,
    is_input: bool = False,
    is_placeholder: bool = False,
    is_nav: bool = False,
) -> DTPRole:
    """Classify a text unit into its semantic DTP role.

    Heuristic precedence:
    1. Direct component flags (button, placeholder, nav).
    2. Font scale bounds (title h1 >= 32pt).
    3. Structural text properties (newlines, periods, Japanese sentence punctuation, length).
    4. Default to FIELD_LABEL for short single-line keys, BODY_PROSE otherwise.
    """
    if is_button:
        return DTPRole.BUTTON_ACTION
    if is_placeholder:
        return DTPRole.PLACEHOLDER_HINT
    if is_nav:
        return DTPRole.NAV_CAPTION
    if font_size_pt >= 32.0:
        return DTPRole.TITLE_H1

    cleaned = text.strip() if text else ""
    if not cleaned:
        return DTPRole.BODY_PROSE

    if "\n" in cleaned or "。" in cleaned or cleaned.endswith("."):
        return DTPRole.BODY_PROSE

    if len(cleaned) > 28:
        return DTPRole.BODY_PROSE

    if not is_input:
        return DTPRole.FIELD_LABEL

    return DTPRole.BODY_PROSE


class UIComponentType(str, Enum):
    """Semantic UI component types for static layout preservation."""

    WHITE_CARD = "white_card"
    BUTTON_CONTAINER = "button_container"
    INPUT_FIELD = "input_field"
    RADIO_BUTTON = "radio_button"
    CHECKBOX = "checkbox"
    SHADED_DROPZONE = "shaded_dropzone"
    TEXT_GLYPH_RUN = "text_glyph_run"
    ICON = "icon"
    # Legacy and shorthand aliases
    BUTTON = "button"
    INPUT = "input"
    CARD = "card"
    TEXT = "text"
    RADIO = "radio"


@dataclass(frozen=True)
class UIComponent:
    """Static or interactive UI component bounding box and invariant properties."""

    id: int
    comp_type: UIComponentType
    bbox: tuple[int, int, int, int]  # (x0, y0, x1, y1)
    is_invariant: bool = True
    corner_radius: int = 0
    border_stroke_px: int = 1


@dataclass(frozen=True)
class SeamDescriptor:
    """Expansion seam definition for elastic container or gutter scaling."""

    seam_type: str  # "horizontal_gutter" | "vertical_gutter" | "container_3slice"
    axis: str = "y"  # "y" | "x"
    coord: int = 0   # Origin coordinate in source image
    delta: int = 0   # Pixel expansion delta
    bbox: tuple[int, int, int, int] | None = None  # (x0, y0, x1, y1) for container 3-slice
    cap_w: int = 16


@dataclass
class RedlineReport:
    """Quantified verification report for layout preservation and redline inspection."""

    pim: float                     # Pixel Invariance Metric [0.0, 1.0] (1.0 = 100%)
    rpi: float                     # Relative Position Invariance [0.0, 1.0] (>= 0.98)
    column_alignment_delta: float  # Max deviation in pixels (<= 1.0px)
    containment_passed: bool       # All text boxes contained inside parent boxes
    diff_overlay: np.ndarray       # HxWx3 uint8 RGB image
    pixel_diff_count: int = 0      # Number of invariant pixels differing
    aspect_ratio_distortion: float = 0.0  # Max AR distortion
    collision_area: int = 0        # Overlap area between text and vector graphics
    peer_baseline_delta: float = 0.0  # Max horizontal peer baseline deviation in pixels (<= 0.5px)
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return (
            self.pim >= 1.0 - 1e-5
            and self.rpi >= 0.98
            and self.column_alignment_delta <= 1.0
            and self.peer_baseline_delta <= 0.5 + 1e-6
            and self.containment_passed
            and self.aspect_ratio_distortion <= 0.005 + 1e-6
            and self.collision_area == 0
        )

    @property
    def score(self) -> float:
        eff_align_delta = max(self.column_alignment_delta, self.peer_baseline_delta * 2.0)
        align_score = max(0.0, 1.0 - eff_align_delta / 10.0)
        cont_score = 1.0 if self.containment_passed else 0.0
        ar_score = max(0.0, 1.0 - self.aspect_ratio_distortion / 0.05)
        coll_score = 1.0 if self.collision_area == 0 else 0.0
        return float(
            0.35 * self.pim
            + 0.25 * self.rpi
            + 0.15 * align_score
            + 0.10 * cont_score
            + 0.075 * ar_score
            + 0.075 * coll_score
        )
