"""Plaintext (txt, md, csv) deterministic reconstruction.

Handles two segment types:
- 'body': Replaces the entire line content (preserving prefixes).
- 'diagram_token': Replaces individual JP tokens within a line,
  preserving ASCII box-drawing structure with visual column expansion.

Completely independent from OOXML processing.
"""

from __future__ import annotations

from itertools import takewhile
import logging
import os
import re

import wcwidth

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
#  Algorithmic ASCII-box reshape (pure Python, no LLM)
# ---------------------------------------------------------------------------


def _box_top_re():
    """Regex matching a box top border like ┌───────┐."""
    return re.compile(r"┌─+┐")


def _box_bottom_re():
    """Regex matching a box bottom border like └───────┘ or └───┬───┘."""
    return re.compile(r"└[─┬┴┼]+┘")


def _split_cells(line: str, num_boxes: int) -> list[str]:
    """Extract cell texts from a content line by splitting on │.

    Handles both nested (inside outer container) and non-nested layouts.
    Cells are matched by ORDER, not by column position, so this works
    even after inline replacement shifted │ positions.
    """
    parts = line.split("│")
    n = len(parts) - 1  # number of │ characters

    if n >= 2 * num_boxes + 2:
        # Nested inside outer container — cells at indices 2, 4, …
        return [
            parts[2 + 2 * i] if 2 + 2 * i < len(parts) else "" for i in range(num_boxes)
        ]
    if n >= 2 * num_boxes:
        # Not nested — cells at indices 1, 3, …
        return [
            parts[1 + 2 * i] if 1 + 2 * i < len(parts) else "" for i in range(num_boxes)
        ]
    return [""] * num_boxes


def _rebuild_border(
    line: str, matches, new_widths: list[int], left_ch: str, right_ch: str
) -> str:
    """Rebuild a border line with new box widths.

    Preserves special characters (┬ ┴ ┼) inside bottom borders by
    re-centering them in the new width.
    """
    parts: list[str] = []
    prev_end = 0

    for i, m in enumerate(matches):
        parts.append(line[prev_end : m.start()])
        inner = line[m.start() + 1 : m.end() - 1]
        new_w = new_widths[i]

        # Find special char (┬ ┴ ┼) in original inner border
        special = next((ch for ch in inner if ch != "─"), None)
        if special:
            center = new_w // 2
            new_inner = "─" * center + special + "─" * (new_w - center - 1)
        else:
            new_inner = "─" * new_w

        parts.append(left_ch + new_inner + right_ch)
        prev_end = m.end()

    parts.append(line[prev_end:])
    return "".join(parts)


def _rebuild_cell_line(line: str, num_boxes: int, new_widths: list[int]) -> str:
    """Rebuild a content line with cells padded to new box widths."""
    parts = line.split("│")
    n = len(parts) - 1

    if n >= 2 * num_boxes + 2:
        cell_start = 2
    elif n >= 2 * num_boxes:
        cell_start = 1
    else:
        return line  # can't parse

    for bi in range(num_boxes):
        idx = cell_start + bi * 2
        if idx >= len(parts):
            break
        # Collapse multi-space runs left by per-token padding
        content = re.sub(r"  +", " ", parts[idx].strip())
        vw = visual_width(content)
        pad = new_widths[bi] - vw
        parts[idx] = " " + content + " " * max(0, pad - 1)

    return "│".join(parts)


def _find_outer_container_bottom(lines: list[str], idx: int) -> int | None:
    """Return matching bottom line index if lines[idx] is an outer container top border.

    An outer container has a single full-line ┌─…─┐ border, a matching single
    full-line └─…─┘ border without │ walls, and at least one nested ┌ box inside.
    Freestanding leaf boxes (single or side-by-side) return None so Pass 1 resizes them.
    """
    top_re = _box_top_re()
    bot_re = _box_bottom_re()
    top_matches = list(top_re.finditer(lines[idx]))
    if len(top_matches) != 1:
        return None
    stripped = lines[idx].rstrip("\n").strip()
    if stripped != top_matches[0].group(0):
        return None
    for j in range(idx + 1, min(idx + 60, len(lines))):
        s = lines[j].rstrip("\n").strip()
        if (
            s.startswith("└")
            and s.endswith("┘")
            and "│" not in s
            and len(bot_re.findall(s)) == 1
        ):
            if any("┌" in lines[k] for k in range(idx + 1, j)):
                return j
            return None
    return None


def _expand_containers(lines: list[str]) -> None:
    """Expand outer container boxes to fit their (possibly wider) content.

    After inner box rows are resized, outer containers may be too narrow.
    This finds each outer ┌─┐ … └─┘ pair and adjusts its width to the
    widest inner line, then pads all inner lines to match.
    """
    idx = 0
    while idx < len(lines):
        bot_j = _find_outer_container_bottom(lines, idx)
        if bot_j is not None:
            _expand_one_container(lines, idx, bot_j)
            idx = bot_j + 1
        else:
            idx += 1


def _expand_one_container(lines: list[str], top: int, bottom: int) -> None:
    """Expand a single outer container to fit its widest inner line."""
    max_inner_vw = 0
    for k in range(top + 1, bottom):
        raw = lines[k].rstrip("\n")
        if raw.startswith("│") and "│" in raw[1:]:
            inner = raw[1 : raw.rindex("│")]
            max_inner_vw = max(max_inner_vw, visual_width(inner))
    if max_inner_vw == 0:
        return

    new_iw = max_inner_vw  # new inner width of outer container

    # --- Rebuild top border ┌─…─┐ ---
    nl_top = "\n" if lines[top].endswith("\n") else ""
    lines[top] = "┌" + "─" * new_iw + "┐" + nl_top

    # --- Rebuild bottom border └─…─┘ (preserve ┼/┬) ---
    orig_bot = lines[bottom].rstrip("\n").strip()
    inner_orig = orig_bot[1:-1]
    specials: dict[float, str] = {}
    for ci, ch in enumerate(inner_orig):
        if ch != "─":
            specials[ci / max(len(inner_orig), 1)] = ch

    if specials:
        inner_new = list("─" * new_iw)
        for rel, ch in specials.items():
            pos = min(int(rel * new_iw), new_iw - 1)
            inner_new[pos] = ch
        nl_bot = "\n" if lines[bottom].endswith("\n") else ""
        lines[bottom] = "└" + "".join(inner_new) + "┘" + nl_bot
    else:
        nl_bot = "\n" if lines[bottom].endswith("\n") else ""
        lines[bottom] = "└" + "─" * new_iw + "┘" + nl_bot

    # --- Expand wide inner boxes BEFORE padding ---
    # Must run before pad/trim so inner box content has correct pipe positions
    _expand_wide_inner_boxes(lines, top, bottom, new_iw)

    # --- Pad/trim inner lines ---
    for k in range(top + 1, bottom):
        raw = lines[k].rstrip("\n")
        nl_k = "\n" if lines[k].endswith("\n") else ""
        if raw.startswith("│") and "│" in raw[1:]:
            last_pipe = raw.rindex("│")
            inner = raw[1:last_pipe]
            vw = visual_width(inner)
            pad = new_iw - vw
            if pad > 0:
                lines[k] = "│" + inner + " " * pad + "│" + nl_k
            else:
                lines[k] = "│" + inner + "│" + nl_k


def _expand_wide_inner_boxes(
    lines: list[str], top: int, bottom: int, container_iw: int
) -> None:
    """Expand wide single-span inner boxes to fill the outer container width.

    After the outer container is expanded, wide inner boxes (e.g. REST API
    Layer, PostgreSQL) stay at their original width creating large gaps.
    This finds such boxes and stretches them to fill the container.

    A "wide inner box" is detected as a single ┌─┐ on a │-prefixed line
    occupying >50% of the container inner width.
    """
    top_re = _box_top_re()
    bot_re = _box_bottom_re()

    k = top + 1
    while k < bottom:
        raw = lines[k].rstrip("\n")
        nl_k = "\n" if lines[k].endswith("\n") else ""

        # Only process │-prefixed lines (inside container)
        if not raw.startswith("│"):
            k += 1
            continue

        # Find single ┌─┐ on this line
        tops = list(top_re.finditer(raw))
        if len(tops) != 1:
            k += 1
            continue

        m = tops[0]
        inner_box_w = m.end() - m.start() - 2  # width between ┌ and ┐

        # Only wide boxes (>50% of container width)
        if inner_box_w < container_iw * 0.5:
            k += 1
            continue

        # Find margin: │  ┌ = left_margin chars before ┌
        left_margin = m.start() - 1  # chars between outer │ and ┌

        # Calculate right_margin from the ORIGINAL line to maintain container width
        # Original line: │  ┌──...──┐    │
        # right_margin = chars between ┐ and outer │ (inclusive of trailing space)
        outer_right = raw.rindex("│")
        orig_right_margin = outer_right - m.end()  # chars between old ┐ and outer │

        # Target box inner width: fill from left_margin to right edge
        # Total: │(1) + left_margin + ┌(1) + target_w + ┐(1) + right_gap + │(1) = line_len
        # So: target_w = container_iw - left_margin - 2 (for ┌ and ┐)
        # But we also need the right gap: right_gap >= 1 (at least 1 space before outer │)
        # Let's compute: everything between outer │...│ = container_iw
        # left_margin + ┌(1) + target_w + ┐(1) + right_gap = container_iw
        # We want right_gap to stay consistent with the original proportions
        right_gap = max(orig_right_margin, 1)
        target_w = container_iw - left_margin - 2 - right_gap

        if target_w <= inner_box_w:
            k += 1
            continue

        # Find matching bottom border
        bot_k = None
        for j in range(k + 1, min(k + 8, bottom)):
            bots = list(bot_re.finditer(lines[j].rstrip("\n")))
            if len(bots) == 1:
                bot_k = j
                break

        if bot_k is None:
            k += 1
            continue

        trailing_spaces = " " * right_gap

        # --- Expand top border ---
        before = raw[: m.start()]
        new_top_border = "┌" + "─" * target_w + "┐"
        lines[k] = before + new_top_border + trailing_spaces + "│" + nl_k

        # --- Expand bottom border ---
        bot_raw = lines[bot_k].rstrip("\n")
        nl_b = "\n" if lines[bot_k].endswith("\n") else ""
        bot_m = list(bot_re.finditer(bot_raw))
        if bot_m:
            bm = bot_m[0]
            before_b = bot_raw[: bm.start()]
            new_bot_border = "└" + "─" * target_w + "┘"
            lines[bot_k] = before_b + new_bot_border + trailing_spaces + "│" + nl_b

        # --- Expand content lines between top and bottom ---
        for c in range(k + 1, bot_k):
            c_raw = lines[c].rstrip("\n")
            nl_c = "\n" if lines[c].endswith("\n") else ""
            inner_pipes = [ii for ii, ch in enumerate(c_raw) if ch == "│"]
            if len(inner_pipes) >= 3:
                inner_left = inner_pipes[1]
                # Extract content between 2nd and 2nd-to-last │
                # But after _expand_one_container, pipes may have shifted.
                # Safer: take everything after inner_left│, strip trailing │+spaces+│
                after_inner_left = c_raw[inner_left + 1 :]
                # Remove trailing: │ spaces │
                # Find the content by stripping from the right
                stripped_right = after_inner_left.rstrip()
                if stripped_right.endswith("│"):
                    stripped_right = stripped_right[:-1]  # remove last │
                    stripped_right = stripped_right.rstrip()
                    if stripped_right.endswith("│"):
                        stripped_right = stripped_right[:-1]  # remove 2nd last │
                content_text = stripped_right.strip()
                # Rebuild: center-pad to target_w (with 1 leading space)
                # Keep original leading whitespace pattern (centered)
                # Find leading spaces in original content
                orig_content = c_raw[inner_left + 1 :]
                orig_leading = len(orig_content) - len(orig_content.lstrip())
                leading = " " * orig_leading if orig_leading > 0 else " "
                text_with_lead = leading + content_text
                pad = target_w - visual_width(text_with_lead)
                new_content = text_with_lead + " " * max(0, pad)
                before_c = c_raw[: inner_left + 1]
                lines[c] = before_c + new_content + "│" + trailing_spaces + "│" + nl_c

        k = bot_k + 1
        continue

    return


def _align_connectors_below(
    lines: list[str],
    source_line: int,
    old_cols: list[int],
    new_cols: list[int],
) -> None:
    """Fix vertical connector positions below a resized box row.

    After a box row is resized its ┬ positions shift, but the │ ▼ ┼
    characters on lines below still sit at the OLD column positions.
    This function rewrites those lines so connectors match the new ┬ cols.

    Scans downward from *source_line* (the bottom border of the resized
    row) until it hits a new box top border (┌…┐).

    Four line types are handled:
      1. Outer bottom with ┼:   └───────┼───┼───┼───┼──────────────┘
      2. Outer bottom no ┼:     └──────────────────────────────────┘
         (after Pass 2 expansion removed ┼ — re-insert them)
      3. Inside-container:      │       │   │   │   │              │
         (first │ at column 0, inner │ are connectors)
      4. Freestanding:                  │   │   │   │   or  ▼ ▼ ▼ ▼
         (first │/▼ is indented — no container walls)
    """
    if len(old_cols) != len(new_cols):
        return

    for k in range(source_line + 1, min(source_line + 15, len(lines))):
        raw = lines[k].rstrip("\n")
        nl = "\n" if lines[k].endswith("\n") else ""

        # Stop at the next inner box top border (┌…┐ with │ margin)
        if "┌" in raw and "┐" in raw:
            break

        stripped = raw.strip()

        # ---- Case 1 & 2: outer bottom border (└ … ┘) ----
        if stripped.startswith("└") and stripped.endswith("┘"):
            lead = len(raw) - len(raw.lstrip())
            old_inner = stripped[1:-1]
            # Need enough width for the rightmost ┼
            needed_inner = max(len(old_inner), max(new_cols) - lead)
            new_inner = list("─" * needed_inner)

            # Place ┼ at new positions
            for new_c in new_cols:
                rel = new_c - lead - 1  # position inside └...┘
                if 0 <= rel < needed_inner:
                    new_inner[rel] = "┼"

            lines[k] = " " * lead + "└" + "".join(new_inner) + "┘" + nl
            continue

        # Collect all │ ▼ characters and their positions
        connectors = [(j, ch) for j, ch in enumerate(raw) if ch in "│▼"]
        if not connectors:
            continue

        first_col = connectors[0][0]

        # ---- Case 3: inside container (first │ at column 0) ----
        if first_col == 0 and raw.rstrip().endswith("│") and len(connectors) >= 3:
            inner_connectors = connectors[1:-1]  # exclude outer walls
            if len(inner_connectors) != len(old_cols):
                continue

            last_wall = connectors[-1][0]
            # Build new line: outer walls + inner connectors at new positions
            total_w = max(last_wall + 1, max(new_cols) + 2)
            chars = list(" " * total_w)
            chars[0] = "│"  # left outer wall
            right_pos = max(last_wall, max(new_cols) + 2)
            if right_pos >= len(chars):
                chars.extend([" "] * (right_pos - len(chars) + 1))
            chars[right_pos] = "│"  # right outer wall
            for (_, ch), new_c in zip(inner_connectors, new_cols):
                if 0 < new_c < len(chars):
                    chars[new_c] = ch
            lines[k] = "".join(chars).rstrip() + nl
            continue

        # ---- Case 4: freestanding (indented │ or ▼) ----
        if len(connectors) == len(old_cols):
            max_new = max(new_cols) + 1
            chars = list(" " * max_new)
            for (_, ch), new_c in zip(connectors, new_cols):
                if new_c < len(chars):
                    chars[new_c] = ch
            lines[k] = "".join(chars).rstrip() + nl


def _algorithmic_reshape(block_lines: list[str]) -> list[str]:
    """Reshape ASCII box diagram to fit translated text (pure Python).

    Two-pass algorithm:
      Pass 1 — resize inner box rows (┌──┐ … └──┘) to fit their content.
      Pass 2 — expand outer containers to fit the (now wider) inner rows.

    Preserves line count: no lines are added or removed.
    """
    lines = list(block_lines)  # work on a copy
    top_re = _box_top_re()
    bot_re = _box_bottom_re()
    processed: set[int] = set()
    connector_fixups: list[tuple[int, list[int], list[int]]] = []

    # ── Pass 1: resize inner box rows ──
    idx = 0
    while idx < len(lines):
        if idx in processed:
            idx += 1
            continue

        top_matches = list(top_re.finditer(lines[idx]))
        if not top_matches:
            idx += 1
            continue

        # Skip outer container borders (handled in Pass 2).
        if _find_outer_container_bottom(lines, idx) is not None:
            idx += 1
            continue

        num_boxes = len(top_matches)
        orig_widths = [m.end() - m.start() - 2 for m in top_matches]

        # Find matching bottom border with same box count
        bottom_idx = None
        scan_limit = min(idx + (30 if num_boxes == 1 else 15), len(lines))
        for j in range(idx + 1, scan_limit):
            if j in processed:
                continue
            bot_matches = list(bot_re.finditer(lines[j]))
            if len(bot_matches) == num_boxes:
                bottom_idx = j
                break

        if bottom_idx is None:
            idx += 1
            continue

        content_indices = list(range(idx + 1, bottom_idx))

        # Calculate required widths from cell content
        max_cw = [0] * num_boxes
        for ci in content_indices:
            cells = _split_cells(lines[ci], num_boxes)
            for bi, cell in enumerate(cells):
                max_cw[bi] = max(max_cw[bi], visual_width(cell.strip()))

        new_widths = [max(ow, cw + 2) for ow, cw in zip(orig_widths, max_cw)]

        if new_widths != orig_widths:
            # Record old ┬ positions before rebuild
            old_t_cols = [j for j, ch in enumerate(lines[bottom_idx]) if ch == "┬"]

            lines[idx] = _rebuild_border(lines[idx], top_matches, new_widths, "┌", "┐")
            bot_matches = list(bot_re.finditer(lines[bottom_idx]))
            lines[bottom_idx] = _rebuild_border(
                lines[bottom_idx], bot_matches, new_widths, "└", "┘"
            )
            for ci in content_indices:
                lines[ci] = _rebuild_cell_line(lines[ci], num_boxes, new_widths)

            # Record new ┬ positions after rebuild
            new_t_cols = [j for j, ch in enumerate(lines[bottom_idx]) if ch == "┬"]

            # Store mapping for Pass 3
            if old_t_cols and new_t_cols and old_t_cols != new_t_cols:
                connector_fixups.append((bottom_idx, old_t_cols, new_t_cols))

            logger.info(
                f"Resized {num_boxes} box(es) on lines "
                f"{idx}-{bottom_idx}: {orig_widths} → {new_widths}"
            )

        processed.update(range(idx, bottom_idx + 1))
        idx = bottom_idx + 1

    # ── Pass 2: expand outer containers ──
    _expand_containers(lines)

    # ── Pass 3: align vertical connectors to new ┬ positions ──
    for bottom_idx, old_t_cols, new_t_cols in connector_fixups:
        _align_connectors_below(lines, bottom_idx, old_t_cols, new_t_cols)

    # ── Pass 4: collapse multi-space runs in plain text content lines ──
    # Per-token padding leaves gaps like "Đại lý       / Quản trị viên".
    # Only affects │…│ container lines that have NO box-drawing characters
    # (i.e. pure text, not box border/cell lines).
    _box_chars = set("┌┐└┘─┬┼")
    for k in range(len(lines)):
        raw = lines[k].rstrip("\n")
        nl = "\n" if lines[k].endswith("\n") else ""
        stripped = raw.strip()
        if not (stripped.startswith("│") and stripped.endswith("│")):
            continue
        inner = raw[raw.index("│") + 1 : raw.rindex("│")]
        # Skip lines with box-drawing chars (borders, cells)
        if any(ch in _box_chars for ch in inner):
            continue
        # Also skip lines with inner │ (box cell separators)
        if "│" in inner:
            continue
        # Collapse non-leading multi-spaces
        lead_len = len(inner) - len(inner.lstrip())
        leading = inner[:lead_len]
        rest = inner[lead_len:]
        collapsed = re.sub(r"  +", " ", rest)
        if collapsed != rest:
            # Re-pad to maintain container width
            old_vw = visual_width(inner)
            new_content = leading + collapsed
            pad = old_vw - visual_width(new_content)
            new_inner = new_content + " " * max(0, pad)
            left_wall = raw[: raw.index("│")]
            lines[k] = left_wall + "│" + new_inner + "│" + nl

    return lines


def _fix_viet_latin_spacing(text: str) -> str:
    """Insert spaces between Vietnamese words and ASCII Latin/digits.

    Handles three cases:
    1. Vietnamese lowercase + ASCII uppercase:  'nghiệpA'  → 'nghiệp A'
    2. Vietnamese lowercase + ASCII digit:       'phần2'    → 'phần 2'
    3. Abbreviation + CamelCase word:            'RAGTrò'   → 'RAG Trò'
       (2+ uppercase letters followed by uppercase + lowercase)
    """
    if not text:
        return text

    # Pass 1: abbreviation boundary  (e.g. RAGTrò → RAG Trò)
    # Pattern: 2+ uppercase ASCII followed by uppercase+lowercase
    text = re.sub(
        r"([A-Z]{2,})([A-Z][a-zà-ỹ])",
        r"\1 \2",
        text,
    )

    # Pass 2: Insert spaces at Vietnamese↔ASCII boundaries
    result = []
    i = 0
    while i < len(text):
        result.append(text[i])
        if i + 1 < len(text):
            curr = text[i]
            nxt = text[i + 1]

            if curr != " " and nxt != " ":
                insert_space = False

                # Case A: lowercase → ASCII uppercase/digit
                # Only at Vietnamese boundaries (has Vietnamese char nearby)
                # Skips pure-ASCII words like SaaS, OAuth2
                if curr.islower() and (
                    (nxt.isupper() and nxt.isascii())
                    or (nxt.isdigit() and nxt.isascii())
                ):
                    has_viet = any(
                        not text[j].isascii() and text[j].isalpha()
                        for j in range(max(0, i - 2), i + 1)
                    )
                    if has_viet:
                        insert_space = True

                # Case B: ASCII letter → start of Vietnamese word
                # e.g. "SaaSNền" → "SaaS Nền"
                # curr is ASCII alpha, nxt starts a Vietnamese word.
                # A Vietnamese word starts with an uppercase letter followed
                # by a non-ASCII char within the next 2 chars (e.g. Nề, Đạ).
                elif curr.isascii() and curr.isalpha() and nxt.isupper():
                    # nxt is directly non-ASCII uppercase → Vietnamese
                    if not nxt.isascii():
                        insert_space = True
                    else:
                        # nxt is ASCII uppercase (e.g. 'N'), check ahead within the SAME word
                        # (stop at whitespace, punctuation, or uppercase so acronyms like
                        # "AI đánh" or "FreeBSD đã" are never split).
                        same_word_lower = tuple(
                            takewhile(
                                lambda ch: ch.isalpha() and not ch.isupper(),
                                text[i + 2 : i + 6],
                            )
                        )
                        has_viet_ahead = any(not ch.isascii() for ch in same_word_lower)
                        # Only insert if surrounding context is ASCII
                        # (we're leaving an English word)
                        all_ascii_before = all(
                            text[j].isascii()
                            for j in range(max(0, i - 3), i + 1)
                            if text[j].isalpha()
                        )
                        if has_viet_ahead and all_ascii_before:
                            insert_space = True

                if insert_space:
                    result.append(" ")
        i += 1

    return "".join(result)


# ── Visual width helpers for CJK diagram grid expansion ──


def visual_width(text: str) -> int:
    """Calculate the visual width of a string (East Asian Width)."""
    return sum(max(0, wcwidth.wcwidth(c)) for c in text)


def insert_at_visual_col(text: str, insert_vcol: int, diff: int) -> str:
    """Insert diff visual columns at a specific visual column index.

    Used to expand all lines in a code block when a translated token
    is wider than the original.
    """
    current_vw = 0
    new_text = ""
    inserted = False
    prev_c = " "

    for c in text:
        w = max(0, wcwidth.wcwidth(c))
        if current_vw >= insert_vcol and not inserted:
            if prev_c in "─-=":
                dup_char = prev_c
            elif c in "─-=":
                dup_char = c
            else:
                dup_char = " "
            new_text += dup_char * diff
            inserted = True

        new_text += c
        current_vw += w
        prev_c = c

    if not inserted:
        if current_vw < insert_vcol:
            new_text += " " * (insert_vcol - current_vw)
        new_text += " " * diff

    return new_text


def _truncate_to_visual_width(text: str, max_vw: int) -> str:
    """Truncate a string to at most max_vw visual columns.

    Respects wide (CJK, fullwidth) characters that count as 2 columns.
    Used to fit translated diagram tokens within their original box cell.

    Args:
        text: String to truncate.
        max_vw: Maximum visual width allowed.

    Returns:
        Truncated string that fits within max_vw visual columns.
    """
    result = ""
    current_vw = 0
    for c in text:
        w = max(0, wcwidth.wcwidth(c))
        if current_vw + w > max_vw:
            break
        result += c
        current_vw += w
    return result


# ── LLM hallucination prefix stripping ──

_MD_PREFIXES = ["### ", "## ", "# ", "- ", "* ", "> "]


def _strip_hallucinated_prefix(translated: str, original_prefix: str) -> str:
    """Strip markdown prefix that the LLM may have hallucinated into the translation.

    e.g. original "## 見出し" → LLM returns "## Heading"
    Without stripping: "## ## Heading" (doubled prefix).

    Also strips leading/trailing pipe characters occasionally hallucinated by the LLM,
    e.g. "|### 2.3 Heading" on a body line becomes "2.3 Heading".

    Args:
        translated: The translated text from the LLM.
        original_prefix: The detected markdown prefix from the original line.

    Returns:
        Cleaned translation without duplicate prefix.
    """
    # Strip trailing pipe hallucination (e.g. "Danh mục dịch vụ|")
    if translated.endswith("|"):
        translated = translated[:-1].rstrip()

    # Strip leading pipe hallucination (e.g. "|### 2.3 ..." or "| text")
    if translated.startswith("|"):
        translated = translated[1:].lstrip()

    # After stripping pipe, the LLM may have left a heading prefix (e.g. "### text")
    # Strip ALL heading prefixes BEFORE checking original_prefix
    for md_pfx in _MD_PREFIXES:
        if translated.startswith(md_pfx):
            translated = translated[len(md_pfx) :]
            break

    if original_prefix:
        # Strip exact same prefix if still present
        if translated.startswith(original_prefix):
            translated = translated[len(original_prefix) :]
        # Strip any other heading prefix the LLM may have added
        for md_pfx in _MD_PREFIXES:
            if translated.startswith(md_pfx):
                translated = translated[len(md_pfx) :]
                break
    else:
        # No prefix on original — still strip if LLM hallucinated one
        for md_pfx in ["### ", "## ", "# "]:
            if translated.startswith(md_pfx):
                translated = translated[len(md_pfx) :]
                break
    return translated


def _wrap_into_n_lines(
    text: str,
    n_lines: int,
    orig_width: int = 0,
) -> list[str]:
    """Balanced word-wrap of translated box label into at most n_lines rows.

    Minimizes maximum visual line width (clamped to orig_width - 2 so phrases
    that already fit inside the original box stay on fewer lines), breaking ties
    by minimum line count and width variance.
    """
    cleaned = _fix_viet_latin_spacing(" ".join(text.split()))
    if n_lines <= 1 or not cleaned:
        return [cleaned] + [""] * max(0, n_lines - 1)

    inner_budget = max(0, orig_width - 2)
    if inner_budget > 0 and visual_width(cleaned) <= inner_budget:
        return [cleaned] + [""] * (n_lines - 1)

    words = cleaned.split(" ")
    if len(words) == 1:
        return [cleaned] + [""] * (n_lines - 1)

    max_k = min(n_lines, len(words))
    word_vws = [visual_width(w) for w in words]

    def slice_vw(lo: int, hi: int) -> int:
        return sum(word_vws[lo:hi]) + max(0, hi - lo - 1)

    best_score: tuple[int, int, float] | None = None
    best_lines: list[str] = [cleaned]

    def search(start_idx: int, k_left: int, acc: list[tuple[int, int]]) -> None:
        nonlocal best_score, best_lines
        if k_left == 1:
            spans = acc + [(start_idx, len(words))]
            vws = [slice_vw(a, b) for a, b in spans]
            raw_max = max(vws)
            eff_max = max(raw_max, inner_budget) if inner_budget > 0 else raw_max
            mean_vw = sum(vws) / len(vws)
            variance = sum((v - mean_vw) ** 2 for v in vws)
            score = (eff_max, len(spans), variance)
            if best_score is None or score < best_score:
                best_score = score
                best_lines = [" ".join(words[a:b]) for a, b in spans]
            return

        # Prune if partial max already exceeds best effective max
        if best_score is not None and acc:
            cur_max = max(slice_vw(a, b) for a, b in acc)
            cur_eff = max(cur_max, inner_budget) if inner_budget > 0 else cur_max
            if cur_eff > best_score[0]:
                return

        for split_at in range(start_idx + 1, len(words) - k_left + 2):
            search(split_at, k_left - 1, acc + [(start_idx, split_at)])

    for k in range(1, max_k + 1):
        search(0, k, [])

    return best_lines + [""] * (n_lines - len(best_lines))


def _set_diagram_cell_text(
    line: str,
    num_boxes: int,
    box_idx: int,
    content: str,
    orig_width: int,
) -> tuple[str, bool]:
    """Replace a single │-delimited cell's content, returning (new_line, overflowed)."""
    parts = line.split("│")
    n = len(parts) - 1
    cell_start = 2 if n >= 2 * num_boxes + 2 else (1 if n >= 2 * num_boxes else -1)
    if cell_start < 0:
        return line, False
    p_idx = cell_start + 2 * box_idx
    if p_idx >= len(parts):
        return line, False

    vw = visual_width(content)
    overflow = (vw + 2) > orig_width if content else False
    if not content:
        parts[p_idx] = " " * orig_width
    elif not overflow:
        parts[p_idx] = " " + content + " " * max(1, orig_width - 1 - vw)
    else:
        parts[p_idx] = " " + content + " "
    return "│".join(parts), overflow


_NON_KATAKANA_CHOONPU_RE = re.compile(r"(?<![\u30a1-\u30fa])\u30fc(?![\u30a1-\u30fa])")
_LEADING_NAKAGURO_RE = re.compile(r"(^|\n)([\s\u3000]*)\u30fb[ \t\u3000]*")
_INLINE_NAKAGURO_RE = re.compile(r"[ \t]*\u30fb[ \t]*")
_MD_SEP_CELL_RE = re.compile(r"^:?-{1,}:?$")


def _split_md_table_row(line: str) -> tuple[str, bool, bool, list[str], str]:
    """Split a Markdown pipe-table row honoring escaped `\\|` and inline code spans."""
    nl = "\n" if line.endswith("\n") else ""
    raw = line[:-1] if nl else line
    lead_len = len(raw) - len(raw.lstrip(" \t"))
    lead = raw[:lead_len]
    stripped = raw[lead_len:].rstrip(" \t")
    has_outer_left = stripped.startswith("|")
    has_outer_right = stripped.endswith("|") and not stripped.endswith("\\|")
    inner = stripped[1:] if has_outer_left else stripped
    if has_outer_right and inner:
        inner = inner[:-1]

    cells: list[str] = []
    buf: list[str] = []
    in_code = False
    i = 0
    while i < len(inner):
        ch = inner[i]
        if ch == "\\" and i + 1 < len(inner) and inner[i + 1] == "|":
            buf.append("\\|")
            i += 2
            continue
        if ch == "`":
            in_code = not in_code
            buf.append(ch)
            i += 1
            continue
        if ch == "|" and not in_code:
            cells.append("".join(buf).strip())
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    cells.append("".join(buf).strip())
    return lead, has_outer_left, has_outer_right, cells, nl


def _detect_md_table_alignments(sep_cells: list[str]) -> list[str] | None:
    """Return alignment list ('left'|'center'|'right') if all cells are valid GFM separators."""
    if not sep_cells:
        return None
    aligns: list[str] = []
    for cell in sep_cells:
        clean = cell.strip()
        if not _MD_SEP_CELL_RE.match(clean):
            return None
        left_c = clean.startswith(":")
        right_c = clean.endswith(":")
        if left_c and right_c:
            aligns.append("center")
        elif right_c:
            aligns.append("right")
        elif left_c:
            aligns.append("left_explicit")
        else:
            aligns.append("left")
    return aligns


def _format_md_sep_cell(align: str, width: int) -> str:
    w = max(3, width)
    if align == "center":
        return ":" + "-" * max(1, w - 2) + ":"
    if align == "right":
        return "-" * max(2, w - 1) + ":"
    if align == "left_explicit":
        return ":" + "-" * max(2, w - 1)
    return "-" * w


def _format_md_data_cell(text: str, align: str, width: int) -> str:
    vw = visual_width(text)
    pad = max(0, width - vw)
    if align == "center":
        left_p = pad // 2
        right_p = pad - left_p
        return " " * left_p + text + " " * right_p
    if align == "right":
        return " " * pad + text
    return text + " " * pad


def _realign_markdown_tables(
    output_lines: list[str], touched_indices: set[int]
) -> list[str]:
    """Re-align modified GFM Markdown pipe tables using wcwidth visual widths."""
    if not touched_indices:
        return output_lines
    result = list(output_lines)
    n = len(result)
    i = 0
    in_fence = False
    while i < n:
        stripped = result[i].strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            i += 1
            continue
        if in_fence or i + 1 >= n or "|" not in result[i] or "|" not in result[i + 1]:
            i += 1
            continue

        lead, has_l, has_r, header_cells, hdr_nl = _split_md_table_row(result[i])
        _, _, _, sep_cells, sep_nl = _split_md_table_row(result[i + 1])
        aligns = _detect_md_table_alignments(sep_cells)
        if aligns is None or len(header_cells) != len(aligns) or len(header_cells) < 1:
            i += 1
            continue

        # Collect contiguous body rows belonging to this table
        body_rows: list[tuple[int, str, bool, bool, list[str], str]] = []
        j = i + 2
        while j < n and "|" in result[j] and result[j].strip():
            b_lead, b_l, b_r, b_cells, b_nl = _split_md_table_row(result[j])
            if not b_cells:
                break
            body_rows.append((j, b_lead, b_l, b_r, b_cells, b_nl))
            j += 1

        table_indices = set(range(i, j))
        if not (table_indices & touched_indices):
            i = j
            continue

        ncols = len(aligns)
        col_widths = [max(3, visual_width(header_cells[c])) for c in range(ncols)]
        for _, _, _, _, b_cells, _ in body_rows:
            for c in range(min(ncols, len(b_cells))):
                col_widths[c] = max(col_widths[c], visual_width(b_cells[c]))

        def _join_row(r_lead: str, r_l: bool, r_r: bool, formatted_cells: list[str], r_nl: str) -> str:
            body = " | ".join(formatted_cells)
            prefix = "| " if r_l else ""
            suffix = " |" if r_r else ""
            return f"{r_lead}{prefix}{body}{suffix}{r_nl}"

        result[i] = _join_row(
            lead,
            has_l,
            has_r,
            [_format_md_data_cell(header_cells[c], aligns[c], col_widths[c]) for c in range(ncols)],
            hdr_nl,
        )
        result[i + 1] = _join_row(
            lead,
            has_l,
            has_r,
            [_format_md_sep_cell(aligns[c], col_widths[c]) for c in range(ncols)],
            sep_nl,
        )
        for row_idx, b_lead, b_l, b_r, b_cells, b_nl in body_rows:
            padded = list(b_cells) + [""] * max(0, ncols - len(b_cells))
            if len(padded) > ncols:
                # Preserve any extra trailing columns verbatim without crashing
                formatted = [
                    _format_md_data_cell(padded[c], aligns[c], col_widths[c])
                    for c in range(ncols)
                ] + padded[ncols:]
            else:
                formatted = [
                    _format_md_data_cell(padded[c], aligns[c], col_widths[c])
                    for c in range(ncols)
                ]
            result[row_idx] = _join_row(b_lead, b_l, b_r, formatted, b_nl)

        i = j

    return result


def _is_cjk_lang(lang_code: str) -> bool:
    base = (lang_code or "").strip().lower().split("-")[0].split("_")[0]
    return base in {"ja", "jp", "zh", "ko"}


def _normalize_jp_punctuation(text: str, target_lang: str = "vi") -> str:
    """Normalize residual Japanese middle dots, corner quotes, and fullwidth spaces
    when reconstructing plaintext/markdown into a non-CJK target language."""
    if not text or _is_cjk_lang(target_lang):
        return text
    out = (
        text.replace("「", '"')
        .replace("」", '"')
        .replace("『", '"')
        .replace("』", '"')
    )
    out = _LEADING_NAKAGURO_RE.sub(r"\1\2• ", out)
    out = _INLINE_NAKAGURO_RE.sub(" / ", out)
    out = out.replace("\u3000", " ")
    out = _NON_KATAKANA_CHOONPU_RE.sub("-", out)
    return out


# ── Main entry point ──


def reconstruct_plaintext(
    file_path: str,
    segments: list[dict],
    output_path: str,
    target_lang: str | None = None,
) -> str:
    """Deterministic reconstruction for plaintext files (txt, md, csv)."""
    from infitrans.config import settings  # noqa: PLC0415

    eff_target_lang = target_lang or getattr(settings, "TARGET_LANG", "vi")

    def _clean(val: str) -> str:
        return _fix_viet_latin_spacing(_normalize_jp_punctuation(val, eff_target_lang))

    with open(file_path, "r", encoding="utf-8", errors="replace") as f:
        lines = f.readlines()

    # Build lookup for body lines: line_index → translated_text
    body_lookup: dict[int, str] = {}
    # Build lookup for diagram tokens: line_index → [(original, translated)]
    diagram_lookup: dict[int, list[tuple[str, str]]] = {}
    # Build lookup for 2D compact diagram boxes: (r1, r2, box_idx, num_boxes, translated)
    diagram_box_entries: list[tuple[int, int, int, int, str]] = []
    # Build lookup for table cells: line_index → [(original, translated)]
    table_cell_lookup: dict[int, list[tuple[str, str]]] = {}

    for seg in segments:
        translated = seg.get("translated_text", "")
        if not translated:
            continue
        loc = seg.get("location", "")
        seg_type = seg.get("type", "body")

        if seg_type == "diagram_box":
            m_box = re.match(r"box\[(\d+):(\d+):(\d+):(\d+)\]", loc)
            if m_box:
                r1, r2, bi, n_boxes = map(int, m_box.groups())
                if seg.get("text", "") != translated:
                    diagram_box_entries.append((r1, r2, bi, n_boxes, _clean(translated)))
            continue

        match = re.match(r"line\[(\d+)\]", loc)
        if not match:
            continue
        idx = int(match.group(1))

        if seg_type == "diagram_token":
            original = seg.get("text", "")
            if original and original != translated:
                diagram_lookup.setdefault(idx, []).append((original, translated))
        elif seg_type == "table_cell":
            original = seg.get("text", "")
            if original and original != translated:
                table_cell_lookup.setdefault(idx, []).append((original, translated))
        else:
            body_lookup[idx] = translated

    # Group lines by code blocks to enable diagram grid expansion
    code_blocks = []
    fence_stack = []
    for i, line in enumerate(lines):
        if line.strip().startswith("```") or line.strip().startswith("~~~"):
            if fence_stack:
                start = fence_stack.pop()
                code_blocks.append((start, i))
            else:
                fence_stack.append(i)

    replaced_count = 0
    top_re = _box_top_re()

    for start, end in code_blocks:
        block_lines = lines[start : end + 1]
        block_boxes = [
            entry
            for entry in diagram_box_entries
            if start < entry[0] and entry[1] < end
        ]

        has_tokens = (
            any(i in diagram_lookup for i in range(start, end + 1))
            or bool(block_boxes)
        )
        if not has_tokens:
            continue

        block_has_overflow = False

        for i in range(start, end + 1):
            if i not in diagram_lookup:
                continue
            idx_in_block = i - start
            line = block_lines[idx_in_block]
            orig_line_vw = visual_width(line.rstrip("\n"))

            # Collect ALL occurrences of each JP token on this line.
            token_occurrences: list[tuple[int, str, str]] = []
            for jp_text, vi_text in diagram_lookup[i]:
                search_start = 0
                while True:
                    pos = line.find(jp_text, search_start)
                    if pos == -1:
                        break
                    token_occurrences.append((pos, jp_text, vi_text))
                    search_start = pos + len(jp_text)

            # Deduplicate
            seen_positions: set[tuple[int, str]] = set()
            unique_occurrences: list[tuple[int, str, str]] = []
            for pos, jp_text, vi_text in token_occurrences:
                key = (pos, jp_text)
                if key not in seen_positions:
                    seen_positions.add(key)
                    unique_occurrences.append((pos, jp_text, vi_text))

            # Sort right-to-left to prevent index shifting
            unique_occurrences.sort(key=lambda x: -x[0])

            for str_idx, jp_text, vi_text in unique_occurrences:
                vi_text = _clean(vi_text)
                vw_orig = visual_width(jp_text)
                vw_new = visual_width(vi_text)

                suffix = line[str_idx + len(jp_text) :]
                trailing_spaces = len(suffix) - len(suffix.lstrip(" "))
                after_spaces = suffix.lstrip(" ")
                keep_sep = (
                    1
                    if trailing_spaces >= 1
                    and after_spaces
                    and after_spaces[0] not in "│|┐┘┤╢║\r\n"
                    else 0
                )
                usable_spaces = trailing_spaces - keep_sep
                available = vw_orig + usable_spaces
                span_end = str_idx + len(jp_text) + usable_spaces

                if vw_new <= available:
                    pad = available - vw_new
                    line = line[:str_idx] + vi_text + " " * pad + line[span_end:]
                else:
                    excess = vw_new - available
                    rest = line[span_end:]
                    pipe_pos = rest.find("│")
                    if pipe_pos > 0:
                        before_pipe = rest[:pipe_pos]
                        pre_pipe_spaces = len(before_pipe) - len(before_pipe.rstrip(" "))
                        trim = min(excess, max(0, pre_pipe_spaces - 1))
                        if trim > 0:
                            rest = before_pipe[: len(before_pipe) - trim] + rest[pipe_pos:]
                            excess -= trim
                    if excess > 0:
                        block_has_overflow = True
                    line = line[:str_idx] + vi_text + rest

                replaced_count += 1

            updated_line = _clean(line)
            if visual_width(updated_line.rstrip("\n")) != orig_line_vw:
                block_has_overflow = True
            block_lines[idx_in_block] = updated_line

        # Apply 2D multi-row compact box replacements with balanced word wrapping
        for r1, r2, bi, n_boxes, vi_box_text in block_boxes:
            top_rel = r1 - 1 - start
            orig_w = 10
            if 0 <= top_rel < len(block_lines):
                t_matches = list(top_re.finditer(block_lines[top_rel]))
                if bi < len(t_matches):
                    orig_w = t_matches[bi].end() - t_matches[bi].start() - 2

            n_rows = r2 - r1 + 1
            wrapped_rows = _wrap_into_n_lines(vi_box_text, n_rows, orig_width=orig_w)
            for offset, row_txt in enumerate(wrapped_rows):
                rel_line = r1 + offset - start
                if 0 <= rel_line < len(block_lines):
                    new_row, ovf = _set_diagram_cell_text(
                        block_lines[rel_line],
                        n_boxes,
                        bi,
                        row_txt,
                        orig_w,
                    )
                    block_lines[rel_line] = new_row
                    if ovf:
                        block_has_overflow = True
            replaced_count += 1

        # Algorithmic reshape: fix box borders to fit translated text.
        has_boxes = any("┌" in line_str for line_str in block_lines)
        if block_has_overflow and has_boxes:
            logger.info(
                f"Diagram overflow in block [{start}:{end}], "
                f"reshaping boxes algorithmically..."
            )
            block_lines = _algorithmic_reshape(block_lines)

        lines[start : end + 1] = block_lines

    # Replace regular body lines and table cells
    output_lines = []
    touched_table_lines: set[int] = set()
    for i, line in enumerate(lines):
        if i in table_cell_lookup:
            current_line = line
            sorted_cells = sorted(
                table_cell_lookup[i], key=lambda x: len(x[0]), reverse=True
            )
            for jp_cell, vi_cell in sorted_cells:
                vi_clean = _clean(vi_cell)
                if (
                    len(jp_cell) >= 3
                    and jp_cell.startswith("`")
                    and jp_cell.endswith("`")
                    and "`" not in jp_cell[1:-1]
                    and vi_clean
                    and not (vi_clean.startswith("`") and vi_clean.endswith("`"))
                ):
                    vi_clean = f"`{vi_clean.strip('`')}`"
                elif (
                    len(jp_cell) >= 5
                    and jp_cell.startswith("**")
                    and jp_cell.endswith("**")
                    and "**" not in jp_cell[2:-2]
                    and vi_clean
                    and not (vi_clean.startswith("**") and vi_clean.endswith("**"))
                ):
                    vi_clean = f"**{vi_clean.strip('*')}**"
                current_line = current_line.replace(jp_cell, vi_clean, 1)
            output_lines.append(_normalize_jp_punctuation(current_line, eff_target_lang))
            touched_table_lines.add(i)
            replaced_count += 1
        elif i in body_lookup:
            stripped = line.rstrip("\n")
            indent = len(stripped) - len(stripped.lstrip())

            lstripped = stripped.lstrip()
            prefix = ""
            for md_prefix in ["### ", "## ", "# ", "- ", "* ", "> ", "  - ", "  * "]:
                if lstripped.startswith(md_prefix):
                    prefix = md_prefix
                    break

            translated = _clean(
                _strip_hallucinated_prefix(body_lookup[i], prefix)
            )
            new_line = (
                " " * indent + (prefix + translated if prefix else translated) + "\n"
            )
            output_lines.append(new_line)
            if "|" in line or "|" in new_line:
                touched_table_lines.add(i)
            replaced_count += 1
        else:
            output_lines.append(line)

    if touched_table_lines and os.path.splitext(file_path)[1].lower() in (".md", ".markdown"):
        output_lines = _realign_markdown_tables(output_lines, touched_table_lines)

    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        f.writelines(output_lines)

    logger.info(
        f"Plaintext reconstruction: {replaced_count} replacements → {output_path}"
    )
    return output_path
