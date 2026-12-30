"""Deterministic document reconstruction — per-format modules.

Public API (backward compatible):
    - reconstruct_document(file_type, file_path, segments, output_path)
    - reconstruct_plaintext(file_path, segments, output_path)
    - reconstruct_xlsx(file_path, segments, output_path)
    - reconstruct_docx(file_path, segments, output_path)
    - reconstruct_pptx(file_path, segments, output_path)
    - reconstruct_epub(file_path, segments, output_path)

Internal modules:
    - _common: Shared pure functions (translation map, text matching)
    - _ooxml: Shared OOXML XML processing (namespaces, run serialization)
    - xlsx: Excel-specific logic
    - docx: Word-specific logic
    - pptx: PowerPoint-specific logic
    - epub: EPUB 2 / EPUB 3 logic
    - plaintext: txt/md/csv logic
"""

import inspect
from typing import Any, Callable

from .pdf_text import reconstruct_pdf_text
from .plaintext import reconstruct_plaintext
from .xlsx import reconstruct_xlsx
from .docx import reconstruct_docx
from .pptx import reconstruct_pptx
from .epub import reconstruct_epub
from .svg import reconstruct_svg
from .html import reconstruct_html

# Also re-export internal utilities used by tests
from ._common import build_translation_map as _build_translation_map
from ._common import replace_in_text as _replace_in_text

RECONSTRUCTORS = {
    "docx": reconstruct_docx,
    "xlsx": reconstruct_xlsx,
    "pptx": reconstruct_pptx,
    "epub": reconstruct_epub,
    "svg": reconstruct_svg,
    "html": reconstruct_html,
    "htm": reconstruct_html,
}


def reconstruct_document(
    file_type: str,
    file_path: str,
    segments: list[dict],
    output_path: str,
    target_lang: str | None = None,
    *,
    layout_mode: str = "publish",
    strict_layout: bool | None = None,
    translate_embedded_images: bool = False,
    source_lang: str | None = None,
    image_translate_fn: Callable[..., Any] | None = None,
) -> str:
    """Dispatch to the correct deterministic reconstructor.

    Args:
        file_type: File type string (docx, xlsx, pptx, epub, svg, html, htm).
        file_path: Path to original file.
        segments: Translated segments.
        output_path: Target output path.
        target_lang: Optional target language code for font/metadata hygiene.
        layout_mode: Layout fidelity mode ("publish", "strict", or "reflow").
        strict_layout: Explicit override for DOCX exact-row strict expansion.
        translate_embedded_images: Opt-in flag to route embedded rasters to raster_universal.
        source_lang: Source language code forwarded to embedded-image translation.
        image_translate_fn: Optional callback forwarded to raster_universal.

    Returns:
        Path to reconstructed file.

    Raises:
        ValueError: If file_type has no deterministic reconstructor.
    """
    func = RECONSTRUCTORS.get(file_type)
    if func is None:
        raise ValueError(f"No deterministic reconstructor for: {file_type}")

    eff_strict = (layout_mode == "strict") if strict_layout is None else bool(strict_layout)
    candidate_kwargs: dict[str, Any] = {}
    if target_lang is not None:
        candidate_kwargs["target_lang"] = target_lang
    candidate_kwargs["strict_layout"] = eff_strict
    candidate_kwargs["translate_embedded_images"] = bool(translate_embedded_images)
    if source_lang is not None:
        candidate_kwargs["source_lang"] = source_lang
    if image_translate_fn is not None:
        candidate_kwargs["image_translate_fn"] = image_translate_fn

    sig = inspect.signature(func)
    has_var_kw = any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )
    filtered_kwargs = (
        candidate_kwargs
        if has_var_kw
        else {k: v for k, v in candidate_kwargs.items() if k in sig.parameters}
    )
    return func(file_path, segments, output_path, **filtered_kwargs)


__all__ = [
    "reconstruct_document",
    "reconstruct_pdf_text",
    "reconstruct_plaintext",
    "reconstruct_xlsx",
    "reconstruct_docx",
    "reconstruct_pptx",
    "reconstruct_epub",
    "reconstruct_svg",
    "reconstruct_html",
    # Internal utilities (used by tests)
    "_build_translation_map",
    "_replace_in_text",
]
