"""Plain-text reconstruction for PDF input.

PDF text cannot be written back into the original page layout by this pipeline,
so a translated PDF is delivered as UTF-8 text with page structure preserved.

This module exists because routing PDFs through reconstruct_plaintext() was
silently catastrophic. That function is built for txt/md/csv:

  * it resolves segments with ``re.match(r"line\\[(\\d+)\\]", location)``, which
    never matches the ``page[N]:line[M]`` locations extract_pdf() emits, so the
    translation map came out empty; and
  * it then reads the *original* file with ``open(path, "r", encoding="utf-8",
    errors="replace")`` and writes it through unchanged.

The result was a .txt containing the mojibake'd PDF binary — starting with
``%PDF-1.4`` — reported to the caller as ``status: "completed"``, because the
pipeline's verify step only checks that the output file exists.
"""

from __future__ import annotations

import logging
import os
import re

logger = logging.getLogger(__name__)

# Locations emitted by extract_pdf(): "page[0]:line[12]"
_PDF_LOCATION_RE = re.compile(r"page\[(\d+)\]:line\[(\d+)\]")


def reconstruct_pdf_text(segments: list[dict], output_path: str) -> str:
    """Write translated PDF segments to a UTF-8 text file.

    The original PDF is never read here: extraction already captured every
    translatable segment along with its page and line position, so the output
    is built purely from the segments.

    Segments are grouped by page and ordered by line, with a blank line between
    pages. A segment without a usable translation falls back to its source text
    so that content is never silently dropped.

    Args:
        segments: Extracted segments carrying 'text', 'location' and usually
            'translated_text'.
        output_path: Destination .txt path.

    Returns:
        The path written.

    Raises:
        ValueError: There was nothing to write, or no segment carried a
            parseable page[N]:line[M] location — meaning the input did not come
            from extract_pdf().
    """
    pages: dict[int, list[tuple[int, str]]] = {}
    unplaced: list[str] = []

    for seg in segments:
        text = (seg.get("translated_text") or "").strip() or seg.get("text", "")
        if not text:
            continue

        match = _PDF_LOCATION_RE.match(seg.get("location", ""))
        if match:
            page_idx, line_idx = int(match.group(1)), int(match.group(2))
            pages.setdefault(page_idx, []).append((line_idx, text))
        else:
            unplaced.append(text)

    if not pages and not unplaced:
        raise ValueError("No translatable content to write for PDF output")

    if not pages:
        raise ValueError(
            "No segment carried a page[N]:line[M] location — these segments do "
            "not appear to come from extract_pdf()"
        )

    parent = os.path.dirname(output_path)
    if parent:
        os.makedirs(parent, exist_ok=True)

    with open(output_path, "w", encoding="utf-8") as handle:
        for page_no in sorted(pages):
            for _, text in sorted(pages[page_no], key=lambda item: item[0]):
                handle.write(text + "\n")
            handle.write("\n")

        # Anything without a position still gets written rather than dropped.
        for text in unplaced:
            handle.write(text + "\n")

    logger.info(
        f"PDF text reconstruction: {sum(len(v) for v in pages.values())} segments "
        f"across {len(pages)} page(s) → {output_path}"
    )
    return output_path
