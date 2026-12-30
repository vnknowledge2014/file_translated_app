"""Mixed inline rich-span representation, compact semantic markup, and HTMLBox rendering.

Captures mixed inline typography (`StyledRun`) on PDF units that genuinely combine
multiple styles (e.g. inline bold/italic emphasis, monospace code identifiers,
superscript footnote markers, or distinct accent colors such as NAB Page 4's
red `Why`/`Who`/`What`/`Where` lead-ins). Plain monochrome single-style units
(~85–95% of pages) emit zero markup and incur zero prompt overhead.

Provides deterministic tag repair when compact LLMs drop or mis-nest tags, plus
`render_rich_unit_htmlbox()` using PyMuPDF `page.insert_htmlbox()` with coherent
`@font-face` rules from `FontFamilyBundle`.
"""

from __future__ import annotations

import html as _html
import logging
import math
import re
from bisect import bisect_left
from dataclasses import dataclass

logger = logging.getLogger(__name__)

_ALLOWED_TAGS = frozenset({"b", "i", "code", "sup", "sub", "c1", "c2", "c3", "c4"})
_HTML_WRAPPER_TAGS = frozenset(
    {
        "span",
        "div",
        "p",
        "u",
        "em",
        "strong",
        "font",
        "br",
        "a",
        "mark",
        "small",
        "big",
        "center",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "script",
        "style",
    }
)
_ATTR_PAIRS = r"""(?:\s+[A-Za-z_:][\w:.-]*\s*=\s*(?:"[^"]*"|'[^']*'|[^\s/>"'<]+))*"""
_ATTR_SEQ = _ATTR_PAIRS + r"\s*"
_TAG_TOKEN_RE = re.compile(
    rf"<\s*/\s*>|<(/?)([A-Za-z][A-Za-z0-9]*)({_ATTR_SEQ})(/?)>"
)
_EXTRACT_TAG_RE = re.compile(
    rf"<\s*/\s*>|<\s*(?:(/)\s*)?([A-Za-z][A-Za-z0-9]*)({_ATTR_SEQ})(/?)>"
)
_KNOWN_INLINE_TAG_RE = re.compile(
    rf"</?(?:b|i|code|sup|sub|c[1-4]){_ATTR_SEQ}/?>|<\s*/\s*>", re.IGNORECASE
)
_HTML_WRAPPER_TAG_RE = re.compile(
    r"</?(?:"
    + "|".join(sorted(_HTML_WRAPPER_TAGS))
    + rf"){_ATTR_SEQ}/?>",
    re.IGNORECASE,
)
_WS_ANON_CLOSE_RE = re.compile(r"<\s*/\s*>")
_WS_KNOWN_TAG_RE = re.compile(
    r"<\s*(?:(/)\s*)?(b|i|code|sup|sub|c[1-4])\s*>", re.IGNORECASE
)
_WS_MALFORMED_KNOWN_RE = re.compile(
    r"<\s+/?(?:b|i|code|sup|sub|c[1-4])\s*>|"
    r"</\s+(?:b|i|code|sup|sub|c[1-4])\s*>|"
    r"</?(?:b|i|code|sup|sub|c[1-4])\s+>",
    re.IGNORECASE,
)
_MALFORMED_CLOSE_WRAP_RE = re.compile(
    r"<\s*/\s*(</(?:b|i|code|sup|sub|c[1-4])>)>?", re.IGNORECASE
)
_MALFORMED_DOUBLE_WRAP_RE = re.compile(
    rf"<(</?(?:b|i|code|sup|sub|c[1-4]){_ATTR_SEQ}>)>?", re.IGNORECASE
)
_MALFORMED_TRAIL_GT_RE = re.compile(
    r"(</(?:b|i|code|sup|sub|c[1-4])>)>", re.IGNORECASE
)
_STRAY_BROKEN_CLOSE_RE = re.compile(r"<\s*/\s*>|<\s*/(?=\s|$|[.,;:!?])")
_SINGLE_STRIP_TAG_RE = re.compile(
    r"^(?:"
    + rf"</?(?:b|i|code|sup|sub|c[1-4]){_ATTR_SEQ}/?>"
    + r"|<\s*(?:(/)\s*)?(?:b|i|code|sup|sub|c[1-4])\s*>"
    + r"|</?(?:"
    + "|".join(sorted(_HTML_WRAPPER_TAGS))
    + rf"){_ATTR_SEQ}/?>"
    + r"|<\s*/\s*>"
    + r")$",
    re.IGNORECASE,
)
_SINGLE_KNOWN_TAG_RE = re.compile(
    r"^(?:"
    + rf"<(?P<close>/)?(?:b|i|code|sup|sub|c[1-4]){_ATTR_SEQ}/?>"
    + r"|<\s*(?:(?P<close2>/)\s*)?(?:b|i|code|sup|sub|c[1-4])\s*>"
    + r")$",
    re.IGNORECASE,
)
_TAG_OPENER_EQ_RE = re.compile(
    rf"^</?[A-Za-z][A-Za-z0-9]*{_ATTR_PAIRS}\s+[A-Za-z_:][\w:.-]*\s*=$"
)
_ATTR_CONT_EQ_RE = re.compile(
    rf"^{_ATTR_PAIRS}\s+[A-Za-z_:][\w:.-]*\s*=$"
)
_ATTR_TAIL_GT_RE = re.compile(rf"^{_ATTR_SEQ}/?>$")
_STRIPPABLE_TAGS = _ALLOWED_TAGS | _HTML_WRAPPER_TAGS
_BROKEN_CLOSE_LEAD_RE = re.compile(r"^<\s*/\s+")
_BROKEN_CLOSE_FRAME_RE = re.compile(rf"^<\s*/{_ATTR_SEQ}$")
_DRIFT_LT_RE = re.compile(r"<(?=\s*(?:[A-Za-z/]|$))")
_HAS_IDENT_GENERIC_RE = re.compile(r"<(?<=[A-Za-z0-9_]<)[A-Z](?:\s*,\s*[A-Z])*>")
_GENERIC_SCAN_RE = re.compile(
    rf"(?P<gen><(?<=[A-Za-z0-9_]<)[A-Z](?:\s*,\s*[A-Z])*>)"
    rf"|(?P<anon><\s*/\s*>)"
    rf"|<\s*(?:(?P<ws_close>/)\s*)?(?P<ws_name>[Bb]|[Ii]|[Cc][Oo][Dd][Ee]|[Ss][Uu][Pp]|[Ss][Uu][Bb]|[Cc][1-4])\s*>"
    rf"|<(?P<close>/)?(?P<name>[A-Za-z][A-Za-z0-9]*){_ATTR_SEQ}(?P<self>/)?>"
    rf"""|(?P<attr_open><)/?[A-Za-z][A-Za-z0-9]*{_ATTR_PAIRS}\s+[A-Za-z_:][\w:.-]*\s*=\s*[^\s/>"'<]*(?=<)"""
)


def _find_ident_generic_spans(
    text: str, *, _depth: int = 0
) -> tuple[list[tuple[int, int]], list[int]]:
    """Single-pass O(N)/O(N)-RAM detector returning `(generic_spans, escape_lt_positions)` for uppercase code generics."""
    if not text or "<" not in text or not _HAS_IDENT_GENERIC_RE.search(text):
        return [], []
    generic_spans: list[tuple[int, int]] = []
    escape_lt_positions: list[int] = []
    attr_open_pool: list[int] = []
    pending_lo = 0
    last_ao_end = 0
    flushed_ranges: list[tuple[int, int]] = []
    code_depth = 0
    stacks: dict[str, list[tuple[bool, int, int, int, int]]] = {"b": [], "i": []}
    real_open: dict[str, int] = {"b": 0, "i": 0}

    def _scan_inner_generics(s_in: int, e_in: int) -> None:
        if text.find("<", s_in, e_in) == -1:
            return
        if _depth < 2:
            sub = text[s_in:e_in]
            sub_g, sub_lt = _find_ident_generic_spans(sub, _depth=_depth + 1)
            for gs, ge in sub_g:
                generic_spans.append((s_in + gs, s_in + ge))
            for lp in sub_lt:
                escape_lt_positions.append(s_in + lp)
        else:
            for gm in _HAS_IDENT_GENERIC_RE.finditer(text, s_in, e_in):
                generic_spans.append((gm.start(), gm.end()))

    for m in _GENERIC_SCAN_RE.finditer(text):
        if pending_lo < len(attr_open_pool) and text.find(">", last_ao_end, m.start()) != -1:
            pending_lo = len(attr_open_pool)
        tok = m.group("gen")
        if tok is not None:
            if code_depth > 0 or len(tok) != 3 or tok[1] not in ("B", "I"):
                generic_spans.append((m.start(), m.end()))
                if pending_lo < len(attr_open_pool):
                    flushed_ranges.append((pending_lo, len(attr_open_pool)))
                    pending_lo = len(attr_open_pool)
            else:
                ch = tok[1].lower()
                if real_open[ch] > 0:
                    generic_spans.append((m.start(), m.end()))
                    if pending_lo < len(attr_open_pool):
                        flushed_ranges.append((pending_lo, len(attr_open_pool)))
                        pending_lo = len(attr_open_pool)
                else:
                    stacks[ch].append((True, m.start(), m.end(), pending_lo, len(attr_open_pool)))
            continue

        if m.group("attr_open") is not None:
            attr_open_pool.append(m.start())
            last_ao_end = m.end()
            _scan_inner_generics(m.start() + 1, m.end())
            continue

        # Complete `tag`, `ws_tag`, or `anon` clears any pending unclosed attr openers before it.
        pending_lo = len(attr_open_pool)
        if m.group("anon") is not None:
            continue
        ws_name = m.group("ws_name")
        if ws_name is not None:
            name = ws_name.lower()
            is_close = bool(m.group("ws_close"))
        else:
            _scan_inner_generics(m.start() + 1, m.end())
            if m.group("self"):
                continue
            name = (m.group("name") or "").lower()
            is_close = bool(m.group("close"))
        if name == "code":
            code_depth = max(0, code_depth - 1) if is_close else code_depth + 1
        elif name in ("b", "i"):
            if not is_close:
                stacks[name].append((False, m.start(), m.end(), 0, 0))
                real_open[name] += 1
            elif stacks[name]:
                is_cand, _s, _e, _lo, _hi = stacks[name].pop()
                if not is_cand:
                    real_open[name] = max(0, real_open[name] - 1)

    for ch in ("b", "i"):
        for is_cand, s, e, lo, hi in stacks[ch]:
            if is_cand:
                generic_spans.append((s, e))
                if lo < hi:
                    flushed_ranges.append((lo, hi))

    if flushed_ranges:
        n_pool = len(attr_open_pool)
        diff = [0] * (n_pool + 1)
        for lo, hi in flushed_ranges:
            if lo < hi:
                diff[lo] += 1
                diff[hi] -= 1
        active = 0
        for k in range(n_pool):
            active += diff[k]
            if active > 0:
                escape_lt_positions.append(attr_open_pool[k])

    if len(generic_spans) > 1:
        generic_spans = sorted(set(generic_spans))
    return generic_spans, escape_lt_positions


def _escape_ident_generics(text: str) -> str:
    """Escape identifier-attached uppercase code generics while closing Vector 4 attribute-value smuggling."""
    spans, lt_positions = _find_ident_generic_spans(text)
    if not spans:
        return text or ""
    edits: list[tuple[int, int, str]] = [
        (s, e, _escape_inline_payload(text[s:e])) for s, e in spans
    ]
    if lt_positions:
        unique_lt = sorted(set(lt_positions))
        sp_idx = 0
        n_sp = len(spans)
        for p in unique_lt:
            while sp_idx < n_sp and spans[sp_idx][1] <= p:
                sp_idx += 1
            if sp_idx < n_sp and spans[sp_idx][0] <= p < spans[sp_idx][1]:
                continue
            edits.append((p, p + 1, "&lt;"))
        edits.sort(key=lambda item: item[0])

    parts: list[str] = []
    pos = 0
    for s, e, repl in edits:
        if s < pos:
            continue
        if s > pos:
            parts.append(text[pos:s])
        parts.append(repl)
        pos = e
    if pos < len(text):
        parts.append(text[pos:])
    return "".join(parts)


def _escape_trailing_lt_run(chunk: str) -> str:
    """Escape contiguous `<` at the end of a plain chunk so a following tag never forms `<<tag>`."""
    if not chunk or chunk[-1] != "<":
        return chunk
    i = len(chunk)
    while i > 0 and chunk[i - 1] == "<":
        i -= 1
    return chunk[:i] + "&lt;" * (len(chunk) - i)


def _escape_leading_gt_run(chunk: str) -> str:
    """Escape contiguous `>` at the start of a plain chunk so a preceding closing tag never forms `</tag>>`."""
    if not chunk or chunk[0] != ">":
        return chunk
    i = 0
    n = len(chunk)
    while i < n and chunk[i] == ">":
        i += 1
    return "&gt;" * i + chunk[i:]


def _strip_trailing_dangling_closes_str(s: str) -> str:
    r"""Strip all contiguous trailing `<\s*/\s*` runs from `s` in strictly O(k) time (zero regex)."""
    end = len(s)
    while end > 0:
        j = end - 1
        while j >= 0 and s[j].isspace():
            j -= 1
        if j < 0 or s[j] != "/":
            break
        j -= 1
        while j >= 0 and s[j].isspace():
            j -= 1
        if j < 0 or s[j] != "<":
            break
        end = j
    return s if end == len(s) else s[:end]


def _escape_trailing_lt_or_close(chunk: str) -> str:
    r"""Escape trailing `<+` or `<\s*/\s*$` so wrapping with `</tag>` never yields `</</tag>` or `<</tag>`."""
    if not chunk or "<" not in chunk:
        return chunk
    j = len(chunk) - 1
    while j >= 0 and chunk[j].isspace():
        j -= 1
    if j >= 0 and chunk[j] == "/":
        j -= 1
        while j >= 0 and chunk[j].isspace():
            j -= 1
        if j >= 0 and chunk[j] == "<":
            prefix = _escape_trailing_lt_run(chunk[:j])
            return prefix + "&lt;" + chunk[j + 1 :]
    return _escape_trailing_lt_run(chunk)


def _escape_drift_lt_chunks(chunks: list[tuple[bool, str]]) -> str:
    """Escape plain-text `<` that could fuse with a later `>`/`/` across structured tag chunks in O(N)."""
    if not chunks:
        return ""
    has_semantic = False
    has_plain_lt = False
    for is_tag, seg in chunks:
        if is_tag:
            has_semantic = True
        elif not has_plain_lt and "<" in seg:
            has_plain_lt = True
    if not has_semantic or not has_plain_lt:
        return "".join(seg for _, seg in chunks)

    n_chunks = len(chunks)
    last_gt_slash: list[int] = [-1] * n_chunks
    for idx, (is_tag, seg) in enumerate(chunks):
        if not is_tag and seg:
            p = seg.rfind(">")
            p2 = seg.rfind("/")
            if p2 > p:
                p = p2
            p3 = seg.rfind("&gt;")
            if p3 > p:
                p = p3
            last_gt_slash[idx] = p

    suffix_has = [False] * (n_chunks + 1)
    for idx in range(n_chunks - 1, -1, -1):
        suffix_has[idx] = suffix_has[idx + 1] or (last_gt_slash[idx] >= 0)

    if not suffix_has[0]:
        return "".join(seg for _, seg in chunks)

    out: list[str] = []
    for idx, (is_tag, seg) in enumerate(chunks):
        if not is_tag and "<" in seg and (suffix_has[idx + 1] or last_gt_slash[idx] >= 0):
            lim = last_gt_slash[idx]
            if suffix_has[idx + 1]:
                out.append(_DRIFT_LT_RE.sub("&lt;", seg))
            else:
                out.append(
                    _DRIFT_LT_RE.sub(
                        lambda m, _lim=lim: "&lt;" if m.start() < _lim else m.group(0),
                        seg,
                    )
                )
        else:
            out.append(seg)
    return "".join(out)


def _find_repeated_broken_close_drops(
    text: str, *, allow_eof: bool = True
) -> list[tuple[int, int]]:
    """Single-pass O(N) stack finder for `</>`, contiguous `</`, and nested `< </ /` runs."""
    if not text or "<" not in text:
        return []
    n = len(text)
    lt_stk: list[int] = []
    tentative: list[tuple[int, int]] = []
    confirmed: list[tuple[int, int]] = []

    def _confirm(spans_to_add: list[tuple[int, int]]) -> None:
        if len(spans_to_add) > 1:
            spans_to_add.sort(key=lambda sp: sp[0])
        for s, e in spans_to_add:
            while confirmed and confirmed[-1][0] >= s:
                confirmed.pop()
            if confirmed and confirmed[-1][1] >= s:
                confirmed[-1] = (confirmed[-1][0], max(confirmed[-1][1], e))
            else:
                confirmed.append((s, e))

    i = 0
    while i < n:
        ch = text[i]
        if ch == "<":
            lt_stk.append(i)
            i += 1
        elif ch == "/" and lt_stk:
            lt_pos = lt_stk.pop()
            j = i + 1
            while j < n and text[j].isspace():
                j += 1
            if j < n and text[j] == ">":
                tentative.append((lt_pos, j + 1))
                _confirm(tentative)
                tentative.clear()
                i = j + 1
            elif j > i + 1:
                tentative.append((lt_pos, i + 1))
                _confirm(tentative)
                tentative.clear()
                i = j
            elif (j >= n and allow_eof) or (j < n and text[j] in ".,;:!?"):
                tentative.append((lt_pos, i + 1))
                _confirm(tentative)
                tentative.clear()
                i = i + 1
            elif j < n and text[j] in "</":
                tentative.append((lt_pos, i + 1))
                i = i + 1
            else:
                tentative.clear()
                lt_stk.clear()
                i = i + 1
        elif ch.isspace():
            if tentative:
                _confirm(tentative)
                tentative.clear()
            i += 1
        else:
            if tentative:
                if ch in ".,;:!?":
                    _confirm(tentative)
                tentative.clear()
            lt_stk.clear()
            i += 1
    if tentative and allow_eof:
        _confirm(tentative)
    return confirmed


def _strip_repeated_broken_closes(text: str, *, allow_eof: bool = True) -> str:
    """Single-pass O(N) removal of `</>` and contiguous `</` runs ending at EOF/whitespace/punct."""
    drop_spans = _find_repeated_broken_close_drops(text, allow_eof=allow_eof)
    if not drop_spans:
        return text
    parts: list[str] = []
    pos = 0
    for ds, de in drop_spans:
        if ds > pos:
            parts.append(text[pos:ds])
        pos = de
    if pos < len(text):
        parts.append(text[pos:])
    return "".join(parts)


def _strip_stray_broken_close_safe(s: str, *, allow_eof: bool = True) -> str:
    """Strip broken `</>` and contiguous `</` runs from plain text, escaping any `<` strictly before a deletion."""
    drop_spans = _find_repeated_broken_close_drops(s, allow_eof=allow_eof)
    if not drop_spans:
        return s
    parts: list[str] = []
    pos = 0
    for ds, de in drop_spans:
        if ds > pos:
            chunk = s[pos:ds]
            if "<" in chunk:
                chunk = chunk.replace("<", "&lt;")
            parts.append(chunk)
        pos = de
    if pos < len(s):
        parts.append(s[pos:])
    return "".join(parts)


def _is_strippable_tag_start(buf: list[str], pos: int) -> bool:
    """O(1) check whether `buf[pos:]` starts with `<name` or `</name` for a strippable tag."""
    n_buf = len(buf)
    p = pos + 1
    if p < n_buf and buf[p] == "/":
        p += 1
    if p >= n_buf or not buf[p].isalpha():
        return False
    end = min(n_buf, p + 10)
    q = p + 1
    while q < end and buf[q].isalnum():
        q += 1
    if q < n_buf and buf[q].isalnum():
        return False
    return "".join(buf[p:q]).lower() in _STRIPPABLE_TAGS


def _strip_nested_tags_once(text: str, *, unwind_outer_quote: bool) -> str:
    """Single-pass O(N) quote-stack and wrapper-aware stack stripper for nested known/wrapper tags."""
    if not text or "<" not in text or ">" not in text:
        return text
    buf: list[str] = []
    lt_stack: list[int] = []
    non_ws_indices: list[int] = []
    quote_stack: list[tuple[str, int]] = []
    attr_ok_up_to: dict[int, int] = {}
    closed_quote_ch: dict[int, str] = {}
    i = 0
    n = len(text)

    def _push(c: str) -> None:
        if not c.isspace():
            non_ws_indices.append(len(buf))
        buf.append(c)

    def _trunc(k: int) -> None:
        del buf[k:]
        while non_ws_indices and non_ws_indices[-1] >= k:
            non_ws_indices.pop()

    def _pop_lt() -> int:
        o = lt_stack.pop()
        attr_ok_up_to.pop(o, None)
        closed_quote_ch.pop(o, None)
        return o

    def _clear_lt_above(limit: int) -> None:
        while lt_stack and lt_stack[-1] > limit:
            o = lt_stack.pop()
            attr_ok_up_to.pop(o, None)
            closed_quote_ch.pop(o, None)

    def _consume_known_wrappers(matched_cand: str) -> None:
        nonlocal i
        km = _SINGLE_KNOWN_TAG_RE.fullmatch(matched_cand)
        if km is None:
            return
        q_lim = quote_stack[-1][1] if quote_stack else -1
        is_close_k = bool(km.group("close") or km.group("close2"))
        consumed_left = False
        if is_close_k:
            while (
                lt_stack
                and lt_stack[-1] > q_lim
                and len(non_ws_indices) >= 2
                and non_ws_indices[-1] > lt_stack[-1]
                and buf[non_ws_indices[-1]] == "/"
                and non_ws_indices[-2] == lt_stack[-1]
                and buf[lt_stack[-1]] == "<"
            ):
                _trunc(_pop_lt())
                consumed_left = True
                if i + 1 < n and text[i + 1] == ">":
                    i += 1
        while (
            lt_stack
            and lt_stack[-1] > q_lim
            and len(buf) - 1 == lt_stack[-1]
            and buf[-1] == "<"
        ):
            if i + 1 < n and text[i + 1] == ">":
                _trunc(_pop_lt())
                consumed_left = True
                i += 1
            else:
                break
        if consumed_left or is_close_k:
            while i + 1 < n and text[i + 1] == ">":
                i += 1

    while i < n:
        ch = text[i]
        if ch in ('"', "'"):
            if quote_stack and ch == quote_stack[-1][0]:
                q_ch, q_owner = quote_stack.pop()
                _clear_lt_above(q_owner)
                closed_quote_ch[q_owner] = q_ch
                if attr_ok_up_to.get(q_owner) != -1:
                    attr_ok_up_to[q_owner] = len(buf) + 1
                _push(ch)
                i += 1
                continue
            opened_quote = False
            if lt_stack:
                q_lim = quote_stack[-1][1] if quote_stack else -1
                owner = lt_stack[-1]
                if (
                    owner > q_lim
                    and non_ws_indices
                    and non_ws_indices[-1] > owner
                    and buf[non_ws_indices[-1]] == "="
                ):
                    eq_pos = non_ws_indices[-1]
                    if owner in attr_ok_up_to:
                        seg_start = attr_ok_up_to[owner]
                        if 0 <= seg_start <= eq_pos:
                            if _ATTR_CONT_EQ_RE.match("".join(buf[seg_start : eq_pos + 1])):
                                quote_stack.append((ch, owner))
                                opened_quote = True
                            else:
                                attr_ok_up_to[owner] = -1
                    elif _is_strippable_tag_start(buf, owner):
                        if _TAG_OPENER_EQ_RE.match("".join(buf[owner : eq_pos + 1])):
                            quote_stack.append((ch, owner))
                            opened_quote = True
                        else:
                            attr_ok_up_to[owner] = -1
                    else:
                        p_bc = owner + 1
                        while p_bc < eq_pos and buf[p_bc].isspace():
                            p_bc += 1
                        if p_bc < eq_pos and buf[p_bc] == "/" and p_bc + 1 < eq_pos and buf[p_bc + 1].isspace():
                            k_idx = len(lt_stack) - 2
                            while (
                                k_idx >= 1
                                and lt_stack[k_idx] > q_lim
                                and _BROKEN_CLOSE_FRAME_RE.match(
                                    "".join(buf[lt_stack[k_idx] : lt_stack[k_idx + 1]])
                                )
                            ):
                                k_idx -= 1
                            if k_idx >= 0 and lt_stack[k_idx] > q_lim:
                                enc_owner = lt_stack[k_idx]
                                if enc_owner in attr_ok_up_to:
                                    seg_start = attr_ok_up_to[enc_owner]
                                    if 0 <= seg_start <= eq_pos:
                                        seg_clean = _strip_repeated_broken_closes(
                                            "".join(buf[seg_start : eq_pos + 1]), allow_eof=False
                                        )
                                        if _ATTR_CONT_EQ_RE.match(seg_clean):
                                            _clear_lt_above(enc_owner)
                                            quote_stack.append((ch, enc_owner))
                                            opened_quote = True
                                        else:
                                            attr_ok_up_to[enc_owner] = -1
                                            attr_ok_up_to[owner] = -1
                                    else:
                                        attr_ok_up_to[owner] = -1
                                elif _is_strippable_tag_start(buf, enc_owner):
                                    seg_clean = _strip_repeated_broken_closes(
                                        "".join(buf[enc_owner : eq_pos + 1]), allow_eof=False
                                    )
                                    if _TAG_OPENER_EQ_RE.match(seg_clean):
                                        _clear_lt_above(enc_owner)
                                        quote_stack.append((ch, enc_owner))
                                        opened_quote = True
                                    else:
                                        attr_ok_up_to[enc_owner] = -1
                                        attr_ok_up_to[owner] = -1
                                else:
                                    attr_ok_up_to[owner] = -1
                            else:
                                attr_ok_up_to[owner] = -1
                        else:
                            attr_ok_up_to[owner] = -1
            if (
                not opened_quote
                and unwind_outer_quote
                and len(quote_stack) >= 2
                and quote_stack[-2][0] == ch
            ):
                quote_stack.pop()
                q_ch, q_owner = quote_stack.pop()
                _clear_lt_above(q_owner)
                closed_quote_ch[q_owner] = q_ch
                if attr_ok_up_to.get(q_owner) != -1:
                    attr_ok_up_to[q_owner] = len(buf) + 1
            _push(ch)
            i += 1
            continue
        if ch == "<":
            lt_stack.append(len(buf))
            _push(ch)
            i += 1
            continue
        if ch == ">" and lt_stack:
            if quote_stack and lt_stack[-1] == quote_stack[-1][1]:
                _push(ch)
                i += 1
                continue
            start = lt_stack[-1]
            fast_reject = False
            if start in attr_ok_up_to:
                t_start = attr_ok_up_to[start]
                if t_start < 0:
                    fast_reject = True
                else:
                    tail = "".join(buf[t_start:]) + ">"
                    if not _ATTR_TAIL_GT_RE.fullmatch(tail):
                        if "/" not in tail or not _ATTR_TAIL_GT_RE.fullmatch(
                            _strip_repeated_broken_closes(tail)
                        ):
                            fast_reject = True
            elif start + 1 < len(buf) and (
                buf[start + 1].isalpha()
                or (buf[start + 1] == "/" and start + 2 < len(buf) and buf[start + 2].isalpha())
            ):
                if not _is_strippable_tag_start(buf, start):
                    fast_reject = True

            if not fast_reject:
                cand = "".join(buf[start:]) + ">"
                if _SINGLE_STRIP_TAG_RE.fullmatch(cand):
                    _trunc(start)
                    _pop_lt()
                    _consume_known_wrappers(cand)
                    i += 1
                    continue
                if "/" in cand:
                    cleaned_cand = _strip_repeated_broken_closes(cand)
                    if cleaned_cand != cand and _SINGLE_STRIP_TAG_RE.fullmatch(cleaned_cand):
                        _trunc(start)
                        _pop_lt()
                        _consume_known_wrappers(cleaned_cand)
                        i += 1
                        continue
                    if _BROKEN_CLOSE_LEAD_RE.match(cand):
                        q_lim = quote_stack[-1][1] if quote_stack else -1
                        k_idx = len(lt_stack) - 2
                        while (
                            k_idx >= 1
                            and lt_stack[k_idx] > q_lim
                            and _BROKEN_CLOSE_FRAME_RE.match(
                                "".join(buf[lt_stack[k_idx] : lt_stack[k_idx + 1]])
                            )
                        ):
                            k_idx -= 1
                        if k_idx >= 0 and lt_stack[k_idx] > q_lim:
                            enc_start = lt_stack[k_idx]
                            enc_cand = "".join(buf[enc_start:]) + ">"
                            cleaned_enc = _strip_repeated_broken_closes(enc_cand)
                            if cleaned_enc != enc_cand and _SINGLE_STRIP_TAG_RE.fullmatch(cleaned_enc):
                                while len(lt_stack) > k_idx:
                                    _pop_lt()
                                _trunc(enc_start)
                                _consume_known_wrappers(cleaned_enc)
                                i += 1
                                continue
            if start in closed_quote_ch and quote_stack:
                failed_q_ch = closed_quote_ch[start]
                for k in range(len(quote_stack) - 1, -1, -1):
                    if quote_stack[k][0] == failed_q_ch:
                        if attr_ok_up_to.get(quote_stack[k][1]) == -1:
                            break
                        attr_ok_up_to[quote_stack[k][1]] = -1
            _push(ch)
            _clear_lt_above(quote_stack[-1][1] if quote_stack else -1)
            i += 1
            continue
        _push(ch)
        i += 1
    return "".join(buf)


def _strip_nested_tags_linear(text: str) -> str:
    """Two-pass bounded O(N) nested-tag stripper (preserves valid nested quotes, then unwinds unclosed inner quotes)."""
    if not text or "<" not in text or ">" not in text:
        return text
    out = _strip_nested_tags_once(text, unwind_outer_quote=False)
    if "<" in out and ">" in out:
        out = _strip_nested_tags_once(out, unwind_outer_quote=True)
    return out


def _normalize_malformed_inline_tags(text: str) -> str:
    """Normalize whitespace-padded and arbitrary `<+`/`>+` LLM-garbled inline tags in strictly O(N) time."""
    if not text or "<" not in text or ">" not in text:
        return text or ""
    out = _WS_ANON_CLOSE_RE.sub("</>", text)
    out = _WS_KNOWN_TAG_RE.sub(
        lambda m: f"</{m.group(2).lower()}>" if m.group(1) else f"<{m.group(2).lower()}>",
        out,
    )
    parts: list[str] = []
    pos = 0
    n_out = len(out)
    for m in _KNOWN_INLINE_TAG_RE.finditer(out):
        start, end = m.start(), m.end()
        if start < pos:
            continue
        tok = m.group(0)
        if tok == "</>":
            continue
        is_close_tok = tok.startswith("</")
        l_idx = start
        while l_idx > pos:
            if out[l_idx - 1] == "<":
                l_idx -= 1
            elif is_close_tok and out[l_idx - 1] == "/":
                p_scan = l_idx - 2
                while p_scan >= pos and out[p_scan].isspace():
                    p_scan -= 1
                if p_scan >= pos and out[p_scan] == "<":
                    l_idx = p_scan
                else:
                    break
            elif is_close_tok and out[l_idx - 1].isspace():
                p_scan = l_idx - 1
                while p_scan >= pos and out[p_scan].isspace():
                    p_scan -= 1
                if p_scan >= pos and out[p_scan] == "/":
                    p2 = p_scan - 1
                    while p2 >= pos and out[p2].isspace():
                        p2 -= 1
                    if p2 >= pos and out[p2] == "<":
                        l_idx = p2
                        continue
                break
            else:
                break
        r_idx = end
        if l_idx < start or is_close_tok:
            while r_idx < n_out and out[r_idx] == ">":
                r_idx += 1
        if l_idx > pos:
            parts.append(out[pos:l_idx])
        parts.append(tok)
        pos = r_idx
    if pos < n_out:
        parts.append(out[pos:])
    return "".join(parts)


def _escape_inline_payload(text: str) -> str:
    """Escape literal `<`, `>`, `&` in source payloads so generics like `List<Order>` survive."""
    if not text or ("<" not in text and ">" not in text and "&" not in text):
        return text
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _unescape_inline_payload(text: str) -> str:
    """Restore escaped `<`, `>`, `&` entities back to literal plain characters."""
    if not text or "&" not in text:
        return text
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


@dataclass
class StyledRun:
    """One contiguous inline typographic run inside a PDF text unit."""

    text: str
    bold: bool = False
    italic: bool = False
    medium: bool = False
    serif: bool = False
    mono: bool = False
    color: int = 0
    superscript: bool = False
    subscript: bool = False
    underline: bool = False
    link_uri: str = ""
    size: float = 0.0


def rgb_int_to_hex(color: int) -> str:
    """Convert 24-bit sRGB integer (e.g. `0xed0000`) to `#rrggbb`."""
    c = int(color or 0) & 0xFFFFFF
    return f"#{(c >> 16) & 255:02x}{(c >> 8) & 255:02x}{c & 255:02x}"


def _rgb_tuple_to_hex(color: int | tuple[float, float, float]) -> str:
    if isinstance(color, int):
        return rgb_int_to_hex(color)
    r, g, b = (
        max(0, min(255, int(round(float(v) * 255.0)))) for v in color[:3]
    )
    return f"#{r:02x}{g:02x}{b:02x}"


def rgb_color_distance(c1: int, c2: int) -> float:
    """Euclidean RGB distance in `[0, 1]^3` between two 24-bit sRGB ints."""
    a = int(c1 or 0) & 0xFFFFFF
    b = int(c2 or 0) & 0xFFFFFF
    dr = (((a >> 16) & 255) - ((b >> 16) & 255)) / 255.0
    dg = (((a >> 8) & 255) - ((b >> 8) & 255)) / 255.0
    db = ((a & 255) - (b & 255)) / 255.0
    return math.sqrt(dr * dr + dg * dg + db * db)


def is_accent_color(color: int, base_color: int, *, min_dist: float = 0.18) -> bool:
    """True when `color` is visually distinct from `base_color` (ignores near-black print drift)."""
    if min_dist > 0.0 and color == base_color:
        return False
    return rgb_color_distance(color, base_color) >= min_dist


def coalesce_styled_runs(runs: list[StyledRun]) -> list[StyledRun]:
    """Merge adjacent runs with identical typographic attributes in O(N) time."""
    out: list[StyledRun] = []
    text_chunks: list[list[str]] = []
    for run in runs:
        if not run.text:
            continue
        if out:
            prev = out[-1]
            if (
                prev.bold == run.bold
                and prev.italic == run.italic
                and prev.medium == run.medium
                and prev.serif == run.serif
                and prev.mono == run.mono
                and prev.color == run.color
                and prev.superscript == run.superscript
                and prev.subscript == run.subscript
                and prev.underline == run.underline
                and prev.link_uri == run.link_uri
            ):
                text_chunks[-1].append(run.text)
                continue
        out.append(
            StyledRun(
                text="",
                bold=run.bold,
                italic=run.italic,
                medium=run.medium,
                serif=run.serif,
                mono=run.mono,
                color=run.color,
                superscript=run.superscript,
                subscript=run.subscript,
                underline=run.underline,
                link_uri=run.link_uri,
                size=run.size,
            )
        )
        text_chunks.append([run.text])
    for r_obj, chunks in zip(out, text_chunks, strict=True):
        r_obj.text = chunks[0] if len(chunks) == 1 else "".join(chunks)
    return out


def _run_tag_set(
    run: StyledRun,
    *,
    base_bold: bool,
    base_italic: bool,
    base_mono: bool,
    base_color: int,
    palette_by_color: dict[int, str],
) -> tuple[str, ...]:
    """Return ordered compact semantic tags needed for `run` relative to the unit base style."""
    tags: list[str] = []
    if is_accent_color(run.color, base_color):
        tag_c = palette_by_color.get(run.color)
        if tag_c is None and len(palette_by_color) < 4:
            # Reuse an existing palette slot if another accent is nearly identical
            for ex_col, ex_tag in palette_by_color.items():
                if rgb_color_distance(run.color, ex_col) < 0.08:
                    tag_c = ex_tag
                    break
            if tag_c is None:
                tag_c = f"c{len(palette_by_color) + 1}"
                palette_by_color[run.color] = tag_c
        if tag_c is not None:
            tags.append(tag_c)
    if run.mono and not base_mono:
        tags.append("code")
    if run.superscript:
        tags.append("sup")
    elif run.subscript:
        tags.append("sub")
    if run.bold and not base_bold:
        tags.append("b")
    if run.italic and not base_italic:
        tags.append("i")
    return tuple(tags)


def has_mixed_inline_styles(
    runs: list[StyledRun],
    *,
    base_bold: bool = False,
    base_italic: bool = False,
    base_mono: bool = False,
    base_color: int = 0,
) -> bool:
    """True ONLY when `runs` contains >= 2 distinct substantive inline style states."""
    non_empty = [r for r in runs if r.text and r.text.strip()]
    if len(non_empty) < 2:
        return False
    palette_by_color: dict[int, str] = {}
    distinct_states: set[tuple[str, ...]] = set()
    for r in non_empty:
        distinct_states.add(
            _run_tag_set(
                r,
                base_bold=base_bold,
                base_italic=base_italic,
                base_mono=base_mono,
                base_color=base_color,
                palette_by_color=palette_by_color,
            )
        )
    return len(distinct_states) >= 2 and any(bool(st) for st in distinct_states)


def encode_inline_tags(
    runs: list[StyledRun],
    *,
    base_bold: bool = False,
    base_italic: bool = False,
    base_mono: bool = False,
    base_color: int = 0,
) -> tuple[str, dict[str, int]]:
    """Encode mixed inline `StyledRun`s into compact semantic markup + accent palette.

    Returns `(plain_text, {})` with ZERO markup when the unit has uniform styling.
    When mixed inline formatting is present, emits compact tags (`<b>`, `<i>`,
    `<code>`, `<sup>`, `<sub>`, `<c1>`..`<c4>`) with spaces kept cleanly outside
    tag boundaries so LLMs preserve them reliably.
    """
    merged = coalesce_styled_runs(runs)
    plain = "".join(r.text for r in merged)
    if not has_mixed_inline_styles(
        merged,
        base_bold=base_bold,
        base_italic=base_italic,
        base_mono=base_mono,
        base_color=base_color,
    ):
        return plain, {}

    palette_by_color: dict[int, str] = {}
    tagged_segments: list[tuple[tuple[str, ...], list[str]]] = []
    for r in merged:
        if not r.text:
            continue
        if not r.text.strip():
            if tagged_segments and tagged_segments[-1][0] == ():
                tagged_segments[-1][1].append(r.text)
            else:
                tagged_segments.append(((), [r.text]))
            continue
        tset = _run_tag_set(
            r,
            base_bold=base_bold,
            base_italic=base_italic,
            base_mono=base_mono,
            base_color=base_color,
            palette_by_color=palette_by_color,
        )
        # Keep leading/trailing whitespace outside inline tags for crisp boundaries.
        lead_len = len(r.text) - len(r.text.lstrip(" \t"))
        trail_len = len(r.text) - len(r.text.rstrip(" \t"))
        core = r.text[lead_len : len(r.text) - trail_len if trail_len else len(r.text)]
        if lead_len:
            lead_txt = r.text[:lead_len]
            if tagged_segments and tagged_segments[-1][0] == ():
                tagged_segments[-1][1].append(lead_txt)
            else:
                tagged_segments.append(((), [lead_txt]))
        if core:
            if tagged_segments and tagged_segments[-1][0] == tset:
                tagged_segments[-1][1].append(core)
            else:
                tagged_segments.append((tset, [core]))
        if trail_len:
            trail_txt = r.text[len(r.text) - trail_len :]
            if tagged_segments and tagged_segments[-1][0] == ():
                tagged_segments[-1][1].append(trail_txt)
            else:
                tagged_segments.append(((), [trail_txt]))

    # Coalesce pure-space bridges between identical non-empty tag runs (e.g. "<b>foo</b> <b>bar</b>" -> "<b>foo bar</b>")
    compact: list[tuple[tuple[str, ...], list[str]]] = []
    i = 0
    while i < len(tagged_segments):
        tset, seg_chunks = tagged_segments[i]
        if (
            tset == ()
            and all(not c.strip() for c in seg_chunks)
            and compact
            and i + 1 < len(tagged_segments)
            and compact[-1][0]
            and compact[-1][0] == tagged_segments[i + 1][0]
        ):
            compact[-1][1].extend(seg_chunks)
            compact[-1][1].extend(tagged_segments[i + 1][1])
            i += 2
            continue
        if compact and compact[-1][0] == tset:
            compact[-1][1].extend(seg_chunks)
        else:
            compact.append((tset, list(seg_chunks)))
        i += 1

    parts: list[str] = []
    for tset, seg_chunks in compact:
        seg = seg_chunks[0] if len(seg_chunks) == 1 else "".join(seg_chunks)
        safe_seg = _escape_inline_payload(seg)
        if not tset:
            parts.append(safe_seg)
        else:
            open_s = "".join(f"<{t}>" for t in tset)
            close_s = "".join(f"</{t}>" for t in reversed(tset))
            parts.append(f"{open_s}{safe_seg}{close_s}")

    palette_by_tag = {tag: col for col, tag in palette_by_color.items()}
    return "".join(parts), palette_by_tag


def strip_inline_tags(text: str) -> str:
    """Remove compact semantic inline tags, HTML wrapper tags, and malformed/nested wrappers (preserving code generics)."""
    if not text:
        return ""
    out = text
    if "<" in out:
        for _ in range(4):
            cycle_start = out
            if ">" in out:
                out = _escape_ident_generics(out)
                out = _normalize_malformed_inline_tags(out)
                out = _KNOWN_INLINE_TAG_RE.sub("", out)
                out = _HTML_WRAPPER_TAG_RE.sub("", out)
                if "<" in out and ">" in out:
                    stripped = _strip_nested_tags_linear(out)
                    if stripped != out:
                        out = stripped
                        if "<" in out and ">" in out:
                            out = _normalize_malformed_inline_tags(out)
                            out = _KNOWN_INLINE_TAG_RE.sub("", out)
                            out = _HTML_WRAPPER_TAG_RE.sub("", out)
            if "<" not in out:
                break
            out = _strip_repeated_broken_closes(out)
            if out == cycle_start or "<" not in out:
                break
    return _unescape_inline_payload(out)


def has_inline_tags(text: str) -> bool:
    """True when `text` contains at least one semantic inline tag."""
    if not text or "<" not in text:
        return False
    masked = _escape_ident_generics(text)
    return bool(
        "<" in masked
        and (
            _KNOWN_INLINE_TAG_RE.search(masked)
            or _WS_KNOWN_TAG_RE.search(masked)
            or _MALFORMED_CLOSE_WRAP_RE.search(masked)
        )
    )


def validate_inline_tags(text: str) -> bool:
    """Verify every allowed inline tag in `text` is properly nested, closed, and free of malformed syntax."""
    if not text or "<" not in text:
        return True
    masked = _escape_ident_generics(text)
    if "<" not in masked:
        return True
    if (
        _WS_ANON_CLOSE_RE.search(masked)
        or _WS_MALFORMED_KNOWN_RE.search(masked)
        or _MALFORMED_CLOSE_WRAP_RE.search(masked)
        or _MALFORMED_DOUBLE_WRAP_RE.search(masked)
        or _MALFORMED_TRAIL_GT_RE.search(masked)
        or _STRAY_BROKEN_CLOSE_RE.search(masked)
        or _HTML_WRAPPER_TAG_RE.search(masked)
    ):
        return False
    stack: list[str] = []
    for m in _TAG_TOKEN_RE.finditer(masked):
        raw_name = m.group(2)
        if raw_name is None:
            # Anonymous `</>` / `</ >` is malformed markup!
            return False
        is_close = bool(m.group(1))
        name = raw_name.lower()
        if name in _HTML_WRAPPER_TAGS:
            return False
        if name not in _ALLOWED_TAGS:
            if m.group(3) and m.group(3).strip():
                return False
            continue
        if m.group(3) or m.group(4):
            # Attributed or self-closing known tags (e.g. `<b class="x">`, `<b/>`) are invalid compact markup.
            return False
        if not is_close:
            stack.append(name)
        else:
            if not stack or stack[-1] != name:
                return False
            stack.pop()
    return not stack


_EXTRACT_TAG_ORDER = ("c1", "c2", "c3", "c4", "code", "sup", "sub", "b", "i")
_EXTRACT_TAG_SET = frozenset(_EXTRACT_TAG_ORDER)
_SUP_LEFT_DISQUALIFIERS = "$€£¥₫-–—−/+±=<>:≤≥≠≈×÷~*"
_SUP_RIGHT_DISQUALIFIERS = "%/-–—−+:=<>±$€£¥₫≤≥≠≈×÷*~"
_SUP_SPACED_RIGHT_DISQUALIFIERS = "%/+:=<>±$€£¥₫≤≥≠≈×÷-–−*~"
_BIT_CODE = 1
_BIT_SUP = 2
_WORD_TOKEN_RE = re.compile(r"\w+")
_DIGIT_TOKEN_RE = re.compile(r"\d+")


def _extract_tagged_spans_with_pos(text: str) -> list[tuple[str, str, float, bool]]:
    """Single-pass O(N) extraction of outermost `(tag, inner_plain_text, src_ratio, src_at_start)`."""
    if not text or "<" not in text:
        return []
    work = _escape_ident_generics(text)
    depth: dict[str, int] = {t: 0 for t in _EXTRACT_TAG_ORDER}
    outer_start: dict[str, int] = {}
    by_tag: dict[str, list[tuple[int, int]]] = {t: [] for t in _EXTRACT_TAG_ORDER}
    plain_parts: list[str] = []
    plain_len = 0
    first_non_ws_plain: int | None = None
    pos = 0

    def _push_plain(raw_chunk: str, *, unescape: bool = True) -> None:
        nonlocal plain_len, first_non_ws_plain
        if not raw_chunk:
            return
        chunk = _unescape_inline_payload(raw_chunk) if unescape else raw_chunk
        if not chunk:
            return
        if first_non_ws_plain is None:
            lead = len(chunk) - len(chunk.lstrip())
            if lead < len(chunk):
                first_non_ws_plain = plain_len + lead
        plain_parts.append(chunk)
        plain_len += len(chunk)

    for m in _EXTRACT_TAG_RE.finditer(work):
        if m.start() > pos:
            _push_plain(work[pos : m.start()], unescape=True)
        pos = m.end()
        raw_name = m.group(2)
        if raw_name is None:
            continue
        is_close = bool(m.group(1))
        is_self = bool(m.group(4))
        attr_s = (m.group(3) or "").strip()
        name = raw_name.lower()
        if name not in _EXTRACT_TAG_SET:
            if name not in _HTML_WRAPPER_TAGS and not is_close and not is_self and not attr_s:
                _push_plain(m.group(0), unescape=False)
            continue
        if is_self or attr_s:
            continue
        if not is_close:
            if depth[name] == 0:
                outer_start[name] = plain_len
            depth[name] += 1
        elif depth[name] > 0:
            depth[name] -= 1
            if depth[name] == 0:
                s_p = outer_start.pop(name)
                if plain_len > s_p:
                    by_tag[name].append((s_p, plain_len))
    if pos < len(work):
        _push_plain(work[pos:], unescape=True)

    full_plain = "".join(plain_parts)
    denom = max(1, plain_len)
    out: list[tuple[str, str, float, bool]] = []
    for tag in _EXTRACT_TAG_ORDER:
        for s_p, e_p in by_tag[tag]:
            inner = full_plain[s_p:e_p].strip()
            if inner:
                src_ratio = s_p / denom
                src_at_start = first_non_ws_plain is None or s_p <= first_non_ws_plain
                out.append((tag, inner, src_ratio, src_at_start))
    return out


def _project_plain_text(
    repaired: str,
) -> tuple[str, list[tuple[int, int]], list[int], list[int], list[int]]:
    """Build single-pass O(N) character-mapped plain-text projection for Pass 2a recovery."""
    plain_chars: list[str] = []
    plain_spans: list[tuple[int, int]] = []
    seg_ids: list[int] = []
    tag_masks: list[int] = []
    paren_bal: list[int] = [0]
    stack: list[str] = []
    stack_counts: dict[str, int] = {}
    cur_seg = 0
    pos = 0
    bal = 0

    def _cur_mask() -> int:
        mask = 0
        if stack_counts.get("code", 0) > 0:
            mask |= _BIT_CODE
        if stack_counts.get("sup", 0) > 0:
            mask |= _BIT_SUP
        return mask

    def _append_gap(g0: int, g1: int, mask: int, seg_id: int) -> None:
        nonlocal bal
        i = g0
        while i < g1:
            ch = repaired[i]
            step = 1
            if ch == "&":
                if repaired.startswith("&lt;", i):
                    ch = "<"
                    step = 4
                elif repaired.startswith("&gt;", i):
                    ch = ">"
                    step = 4
                elif repaired.startswith("&amp;", i):
                    ch = "&"
                    step = 5
            plain_chars.append(ch)
            plain_spans.append((i, i + step))
            seg_ids.append(seg_id)
            tag_masks.append(mask)
            if ch == "(":
                bal += 1
            elif ch == ")":
                bal = max(0, bal - 1)
            paren_bal.append(bal)
            i += step

    for m in _TAG_TOKEN_RE.finditer(repaired):
        if m.start() > pos:
            _append_gap(pos, m.start(), _cur_mask(), cur_seg)
        cur_seg += 1
        pos = m.end()
        raw_name = m.group(2)
        if raw_name is None:
            continue
        is_close = bool(m.group(1))
        is_self_closing = bool(m.group(4))
        name = raw_name.lower()
        if name not in _ALLOWED_TAGS or is_self_closing:
            continue
        if not is_close:
            stack.append(name)
            stack_counts[name] = stack_counts.get(name, 0) + 1
        elif stack_counts.get(name, 0) > 0:
            while stack:
                top = stack.pop()
                stack_counts[top] -= 1
                if top == name:
                    break
    if pos < len(repaired):
        _append_gap(pos, len(repaired), _cur_mask(), cur_seg)

    return "".join(plain_chars), plain_spans, seg_ids, tag_masks, paren_bal


class _NearestUnusedIndex:
    """O(1)-amortized nearest-unused span selector over sorted offsets using path-compressed DSU."""

    __slots__ = ("starts", "spans", "nxt", "prv", "dead")

    def __init__(self, starts: list[int], spans: list[tuple[int, int, int, int]]) -> None:
        self.starts = starts
        self.spans = spans
        m = len(spans)
        self.nxt = list(range(m + 1))
        self.prv = list(range(m))
        self.dead = bytearray(m)

    def _find_next(self, i: int) -> int:
        m = len(self.spans)
        if i >= m:
            return m
        root = i
        while root < m and self.dead[root]:
            root = self.nxt[root]
        cur = i
        while cur != root:
            nx = self.nxt[cur]
            self.nxt[cur] = root
            cur = nx
        return root

    def _find_prev(self, i: int) -> int:
        if i < 0:
            return -1
        root = i
        while root >= 0 and self.dead[root]:
            root = self.prv[root]
        cur = i
        while cur != root and cur >= 0:
            pv = self.prv[cur]
            self.prv[cur] = root
            cur = pv
        return root

    def _mark_dead(self, idx: int) -> None:
        if not self.dead[idx]:
            self.dead[idx] = 1
            self.nxt[idx] = idx + 1
            self.prv[idx] = idx - 1

    def pop_nearest(
        self, target: float, used_plain: bytearray | None
    ) -> tuple[int, int, int, int] | None:
        m = len(self.spans)
        if m == 0:
            return None
        ins = bisect_left(self.starts, target)
        while True:
            right = self._find_next(ins)
            left = self._find_prev(ins - 1)
            if right >= m and left < 0:
                return None
            if right >= m:
                pick = left
            elif left < 0:
                pick = right
            else:
                d_left = abs(self.starts[left] - target)
                d_right = abs(self.starts[right] - target)
                pick = left if d_left <= d_right else right

            raw_s, raw_e, k1, k2 = self.spans[pick]
            self._mark_dead(pick)
            if used_plain is not None and any(used_plain[k1:k2]):
                continue
            return raw_s, raw_e, k1, k2


def _valid_code_boundaries(
    plain_text: str,
    n: int,
    needle: str,
    k1: int,
    k2: int,
    *,
    tag: str = "code",
    check_slice: bool = True,
) -> bool:
    """Validate word and `.`/`-` compound boundaries for `<code>` and non-decimal `<sup>` recovery."""
    if k1 < 0 or k2 > n or (check_slice and plain_text[k1:k2] != needle):
        return False
    # Unicode superscript/subscript markers (e.g. `²`, `¹`, `³`, `₀`) behave like footnote symbols
    # and legitimately attach directly to words/units (`15%²`, `Doanh thu¹`, `x₀`).
    if tag == "sup" and not needle.isdecimal() and needle.isdigit():
        return True
    c0 = needle[0]
    c_end = needle[-1]
    if c0.isalnum() or c0 == "_":
        if k1 > 0 and (plain_text[k1 - 1].isalnum() or plain_text[k1 - 1] == "_"):
            return False
    elif c0 in ".-":
        if k1 > 0 and (plain_text[k1 - 1].isalnum() or plain_text[k1 - 1] in "_.-"):
            return False
    if c0 in ".-" and (c_end.isalnum() or c_end == "_"):
        if k2 < n:
            nxt = plain_text[k2]
            if nxt.isalnum() or nxt == "_":
                return False
            if (
                nxt == "-"
                and k2 + 1 < n
                and (
                    plain_text[k2 + 1] == "-"
                    or plain_text[k2 + 1].isalnum()
                    or plain_text[k2 + 1] == "_"
                )
            ):
                return False
            if (
                nxt == "."
                and k2 + 1 < n
                and (
                    plain_text[k2 + 1] == "."
                    or plain_text[k2 + 1].isalnum()
                    or plain_text[k2 + 1] == "_"
                )
            ):
                return False
    elif c_end.isalnum() or c_end == "_":
        if k2 < n and (plain_text[k2].isalnum() or plain_text[k2] == "_"):
            return False
    return True


class _Pass2aRecoveryIndex:
    """O((N + M) log N) indexed matcher for Pass 2a `<code>` and `<sup>` recovery."""

    __slots__ = (
        "plain_text",
        "plain_spans",
        "seg_ids",
        "tag_masks",
        "paren_bal",
        "n",
        "_code_pref",
        "_sup_pref",
        "_sup_built",
        "_sup_tier1",
        "_sup_tier2_mid",
        "_sup_tier2_start",
        "_word_index",
        "_needle_cache",
    )

    def __init__(
        self,
        proj: tuple[str, list[tuple[int, int]], list[int], list[int], list[int]],
    ) -> None:
        self.plain_text, self.plain_spans, self.seg_ids, self.tag_masks, self.paren_bal = proj
        self.n = len(self.plain_text)
        code_pref: list[int] = [0] * (self.n + 1)
        sup_pref: list[int] = [0] * (self.n + 1)
        cc = 0
        sc = 0
        for idx_m, m_val in enumerate(self.tag_masks):
            if m_val & _BIT_CODE:
                cc += 1
            if m_val & _BIT_SUP:
                sc += 1
            code_pref[idx_m + 1] = cc
            sup_pref[idx_m + 1] = sc
        self._code_pref = code_pref
        self._sup_pref = sup_pref
        self._sup_built = False
        self._sup_tier1: dict[str, _NearestUnusedIndex] = {}
        self._sup_tier2_mid: dict[str, _NearestUnusedIndex] = {}
        self._sup_tier2_start: dict[str, _NearestUnusedIndex] = {}
        self._word_index: dict[str, list[tuple[int, int]]] | None = None
        self._needle_cache: dict[tuple[str, str], _NearestUnusedIndex] = {}

    def _valid_span(self, k1: int, k2: int, forbid_mask: int) -> bool:
        if k1 < 0 or k2 > self.n or k1 >= k2:
            return False
        if self.seg_ids[k1] != self.seg_ids[k2 - 1]:
            return False
        if (forbid_mask & _BIT_CODE) and self._code_pref[k2] != self._code_pref[k1]:
            return False
        if (forbid_mask & _BIT_SUP) and self._sup_pref[k2] != self._sup_pref[k1]:
            return False
        return True

    def _ensure_sup_index(self) -> None:
        if self._sup_built:
            return
        self._sup_built = True
        pt = self.plain_text
        n = self.n
        ps = self.plain_spans
        pbal = self.paren_bal
        forbid = _BIT_SUP | _BIT_CODE
        t1_raw: dict[str, list[tuple[int, int, int, int]]] = {}
        t2m_raw: dict[str, list[tuple[int, int, int, int]]] = {}
        t2s_raw: dict[str, list[tuple[int, int, int, int]]] = {}

        for hit in _DIGIT_TOKEN_RE.finditer(pt):
            k1, k2 = hit.start(), hit.end()
            if not self._valid_span(k1, k2, forbid):
                continue
            if k1 > 0 and (pt[k1 - 1].isalnum() or pt[k1 - 1] == "_"):
                continue
            if k2 < n and (pt[k2].isalnum() or pt[k2] == "_"):
                continue
            p = k1 - 1
            while p >= 0 and pt[p].isspace():
                p -= 1
            prev_nw_ch = pt[p] if p >= 0 else ""
            if prev_nw_ch and prev_nw_ch in _SUP_LEFT_DISQUALIFIERS:
                continue
            if k2 < n and pt[k2] in _SUP_RIGHT_DISQUALIFIERS:
                continue
            q = k2
            while q < n and pt[q].isspace():
                q += 1
            if q < n and pt[q] in _SUP_SPACED_RIGHT_DISQUALIFIERS:
                continue
            if k1 >= 2 and pt[k1 - 1] in ".," and pt[k1 - 2].isdigit():
                continue
            if k2 + 1 < n and pt[k2] in ".," and pt[k2 + 1].isdigit():
                continue
            if k2 < n and pt[k2] == ")" and pbal[k1] <= 0:
                continue

            d_str = hit.group(0)
            entry = (ps[k1][0], ps[k2 - 1][1], k1, k2)
            if k1 == 0:
                t2s_raw.setdefault(d_str, []).append(entry)
            elif pt[k1 - 1] in "%)]”\"’'.,;!?":
                t1_raw.setdefault(d_str, []).append(entry)
            elif pt[k1 - 1].isspace() and (
                k2 == n
                or pt[k2] in ",;.)]!?\"”'’"
                or (prev_nw_ch != "" and prev_nw_ch in "%)]”\"’'.,;!?")
            ):
                t2m_raw.setdefault(d_str, []).append(entry)

        for d_str, lst in t1_raw.items():
            self._sup_tier1[d_str] = _NearestUnusedIndex([x[2] for x in lst], lst)
        for d_str, lst in t2m_raw.items():
            self._sup_tier2_mid[d_str] = _NearestUnusedIndex([x[2] for x in lst], lst)
        for d_str, lst in t2s_raw.items():
            self._sup_tier2_start[d_str] = _NearestUnusedIndex([x[2] for x in lst], lst)

    def _ensure_word_index(self) -> dict[str, list[tuple[int, int]]]:
        if self._word_index is None:
            idx: dict[str, list[tuple[int, int]]] = {}
            for wm in _WORD_TOKEN_RE.finditer(self.plain_text):
                idx.setdefault(wm.group(0), []).append((wm.start(), wm.end()))
            self._word_index = idx
        return self._word_index

    def _get_needle_index(self, tag: str, needle: str) -> _NearestUnusedIndex:
        key = (tag, needle)
        cached = self._needle_cache.get(key)
        if cached is not None:
            return cached
        pt = self.plain_text
        n = self.n
        ps = self.plain_spans
        forbid = (_BIT_SUP | _BIT_CODE) if tag == "sup" else _BIT_CODE
        spans: list[tuple[int, int, int, int]] = []
        is_unicode_sup_marker = (
            tag == "sup" and not needle.isdecimal() and needle.isdigit()
        )
        word_matches = (
            [] if is_unicode_sup_marker else list(_WORD_TOKEN_RE.finditer(needle))
        )
        if word_matches:
            w_idx = self._ensure_word_index()
            best_wm = min(word_matches, key=lambda wm: len(w_idx.get(wm.group(0), ())))
            postings = w_idx.get(best_wm.group(0), ())
            if not postings:
                built = _NearestUnusedIndex([], [])
                self._needle_cache[key] = built
                return built
            n_len = len(needle)
            if len(postings) * n_len > n and n_len >= 8:
                f_pos = 0
                while True:
                    k1 = pt.find(needle, f_pos)
                    if k1 < 0:
                        break
                    k2 = k1 + n_len
                    if _valid_code_boundaries(
                        pt, n, needle, k1, k2, tag=tag, check_slice=False
                    ) and self._valid_span(k1, k2, forbid):
                        spans.append((ps[k1][0], ps[k2 - 1][1], k1, k2))
                    f_pos = k1 + 1
            else:
                off = best_wm.start()
                for w_start, _w_end in postings:
                    k1 = w_start - off
                    k2 = k1 + n_len
                    if _valid_code_boundaries(
                        pt, n, needle, k1, k2, tag=tag
                    ) and self._valid_span(k1, k2, forbid):
                        spans.append((ps[k1][0], ps[k2 - 1][1], k1, k2))
        else:
            for hit in re.finditer(re.escape(needle), pt):
                k1, k2 = hit.start(), hit.end()
                if _valid_code_boundaries(
                    pt, n, needle, k1, k2, tag=tag
                ) and self._valid_span(k1, k2, forbid):
                    spans.append((ps[k1][0], ps[k2 - 1][1], k1, k2))

        built = _NearestUnusedIndex([x[2] for x in spans], spans)
        self._needle_cache[key] = built
        return built

    def select(
        self,
        needle: str,
        tag: str,
        *,
        used_plain: bytearray | None = None,
        src_ratio: float = 0.5,
        src_at_start: bool = False,
    ) -> tuple[int, int, int, int] | None:
        if self.n == 0 or not needle:
            return None
        target = src_ratio * max(self.n, 1)
        if tag == "sup" and needle.isdecimal():
            self._ensure_sup_index()
            idx1 = self._sup_tier1.get(needle)
            if idx1 is not None:
                res = idx1.pop_nearest(target, used_plain)
                if res is not None:
                    return res
            if src_at_start:
                idx_s = self._sup_tier2_start.get(needle)
                if idx_s is not None:
                    res = idx_s.pop_nearest(target, used_plain)
                    if res is not None:
                        return res
            idx_m = self._sup_tier2_mid.get(needle)
            if idx_m is not None:
                return idx_m.pop_nearest(target, used_plain)
            return None

        n_idx = self._get_needle_index(tag, needle)
        return n_idx.pop_nearest(target, used_plain)


def _run_pass1_sanitize(translated: str, allowed: set[str]) -> str:
    """Structural O(N) Pass 1: sanitize tags, repair nesting, strip arbitrary-depth empty pairs, and prevent tag smuggling."""
    tokens = list(_TAG_TOKEN_RE.finditer(translated))
    last_close_pos: dict[str, int] = {}
    for tm in tokens:
        t_raw = tm.group(2)
        if t_raw is not None and tm.group(1) and not tm.group(3) and not tm.group(4):
            last_close_pos[t_raw] = tm.start()

    items: list[tuple[str, str]] = []
    plain_buf: list[str] = []
    non_ws_chunks: list[tuple[int, int, bool]] = []
    nwc_escaped_up_to = 0
    plain_has_lt = False
    plain_eq_after_lt = False
    escaped_up_to = 0
    stack: list[str] = []
    last_kind = "none"
    pos = 0
    n_tr = len(translated)

    def _strip_trailing_dangling_close_buf() -> bool:
        nonlocal escaped_up_to, nwc_escaped_up_to
        stripped_any = False
        while non_ws_chunks:
            bi, ci, not_close = non_ws_chunks[-1]
            if not_close:
                break
            if plain_buf[bi][ci] != "/":
                non_ws_chunks[-1] = (bi, ci, True)
                break
            # Find the preceding non-whitespace char strictly before (bi, ci) in O(1) across chunks.
            lt_bi = bi
            lt_ci = ci - 1
            seg = plain_buf[bi]
            while lt_ci >= 0 and seg[lt_ci].isspace():
                lt_ci -= 1
            if lt_ci < 0:
                if len(non_ws_chunks) < 2:
                    non_ws_chunks[-1] = (bi, ci, True)
                    break
                lt_bi, lt_ci, _ = non_ws_chunks[-2]
            if plain_buf[lt_bi][lt_ci] != "<":
                non_ws_chunks[-1] = (bi, ci, True)
                break
            del plain_buf[lt_bi + 1 :]
            while non_ws_chunks and non_ws_chunks[-1][0] > lt_bi:
                non_ws_chunks.pop()
            if lt_ci == 0:
                plain_buf.pop()
                non_ws_chunks.pop()
            else:
                trimmed = _strip_trailing_dangling_closes_str(plain_buf[lt_bi][:lt_ci])
                if trimmed:
                    plain_buf[lt_bi] = trimmed
                    r_len = len(trimmed.rstrip())
                    if r_len > 0:
                        non_ws_chunks[-1] = (lt_bi, r_len - 1, False)
                    else:
                        non_ws_chunks.pop()
                else:
                    plain_buf.pop()
                    non_ws_chunks.pop()
            if escaped_up_to > len(plain_buf):
                escaped_up_to = len(plain_buf)
            if nwc_escaped_up_to > len(non_ws_chunks):
                nwc_escaped_up_to = len(non_ws_chunks)
            stripped_any = True
        return stripped_any

    def _escape_all_lt_in_buf() -> None:
        nonlocal plain_has_lt, plain_eq_after_lt, escaped_up_to, nwc_escaped_up_to
        if not plain_has_lt:
            return
        old_escaped = escaped_up_to
        for i in range(old_escaped, len(plain_buf)):
            if "<" in plain_buf[i]:
                plain_buf[i] = plain_buf[i].replace("<", "&lt;")
        for k in range(nwc_escaped_up_to, len(non_ws_chunks)):
            c_idx = non_ws_chunks[k][0]
            if c_idx >= old_escaped:
                non_ws_chunks[k] = (c_idx, len(plain_buf[c_idx].rstrip()) - 1, False)
        escaped_up_to = len(plain_buf)
        nwc_escaped_up_to = len(non_ws_chunks)
        plain_has_lt = False
        plain_eq_after_lt = False

    def _append_plain(chunk: str) -> None:
        nonlocal last_kind, plain_has_lt, plain_eq_after_lt
        if not chunk:
            return
        if last_kind == "close" and chunk[0] == ">":
            chunk = _escape_leading_gt_run(chunk)
        c_idx = len(plain_buf)
        plain_buf.append(chunk)
        r_len = len(chunk.rstrip())
        if r_len > 0:
            non_ws_chunks.append((c_idx, r_len - 1, False))
        if not plain_has_lt:
            lt_pos = chunk.find("<")
            if lt_pos != -1:
                plain_has_lt = True
                if "=" in chunk[lt_pos + 1 :]:
                    plain_eq_after_lt = True
        elif not plain_eq_after_lt and "=" in chunk:
            plain_eq_after_lt = True
        last_kind = "plain"

    def _escape_plain_before_drop(next_pos: int) -> None:
        if not plain_has_lt:
            return
        if next_pos >= n_tr or translated[next_pos] in " \t\r\n.,;:!?<":
            _strip_trailing_dangling_close_buf()
        _escape_all_lt_in_buf()

    def _flush_plain() -> None:
        nonlocal plain_has_lt, plain_eq_after_lt, escaped_up_to, nwc_escaped_up_to
        if plain_buf:
            s = plain_buf[0] if len(plain_buf) == 1 else "".join(plain_buf)
            plain_buf.clear()
            non_ws_chunks.clear()
            nwc_escaped_up_to = 0
            plain_has_lt = False
            plain_eq_after_lt = False
            escaped_up_to = 0
            if s:
                items.append(("text", s))

    def _emit_tag(name: str, *, is_close_tag: bool) -> None:
        nonlocal last_kind, plain_has_lt, plain_eq_after_lt, escaped_up_to, nwc_escaped_up_to
        if plain_buf:
            if is_close_tag and _strip_trailing_dangling_close_buf():
                _escape_all_lt_in_buf()
            if plain_buf:
                s = plain_buf[0] if len(plain_buf) == 1 else "".join(plain_buf)
                plain_buf.clear()
                non_ws_chunks.clear()
                nwc_escaped_up_to = 0
                plain_has_lt = False
                plain_eq_after_lt = False
                escaped_up_to = 0
                s = _escape_trailing_lt_run(s)
                if s:
                    items.append(("text", s))
            else:
                non_ws_chunks.clear()
                nwc_escaped_up_to = 0
                plain_has_lt = False
                plain_eq_after_lt = False
                escaped_up_to = 0
        items.append(("close" if is_close_tag else "open", name))
        last_kind = "close" if is_close_tag else "open"

    for m in tokens:
        if m.start() > pos:
            _append_plain(translated[pos : m.start()])
        pos = m.end()
        raw_name = m.group(2)
        if raw_name is None:
            if stack:
                _emit_tag(stack.pop(), is_close_tag=True)
            else:
                _escape_plain_before_drop(pos)
            continue
        is_close = bool(m.group(1))
        is_self_closing = bool(m.group(4))
        name = raw_name.lower()
        if name not in allowed:
            is_ident_attached_generic = (
                not is_close
                and not is_self_closing
                and not m.group(3)
                and name not in _HTML_WRAPPER_TAGS
                and name not in _ALLOWED_TAGS
                and m.start() > 0
                and (
                    translated[m.start() - 1].isalnum()
                    or translated[m.start() - 1] in "_:"
                )
                and last_close_pos.get(raw_name, -1) < m.end()
            )
            is_generic_token = (
                not is_close
                and not is_self_closing
                and name not in _HTML_WRAPPER_TAGS
                and name not in _ALLOWED_TAGS
                and (
                    "code" in stack
                    or (raw_name[0].isupper() and not m.group(3))
                    or is_ident_attached_generic
                )
            )
            if is_generic_token:
                if plain_has_lt and plain_eq_after_lt:
                    _escape_all_lt_in_buf()
                _append_plain(_escape_inline_payload(m.group(0)))
            else:
                _escape_plain_before_drop(pos)
            continue
        if is_self_closing and not is_close:
            _escape_plain_before_drop(pos)
            continue
        if not is_close:
            if name in stack:
                _escape_plain_before_drop(pos)
                continue
            stack.append(name)
            _emit_tag(name, is_close_tag=False)
        else:
            if name not in stack:
                _escape_plain_before_drop(pos)
                continue
            reopen: list[str] = []
            while stack and stack[-1] != name:
                top = stack.pop()
                _emit_tag(top, is_close_tag=True)
                reopen.append(top)
            if stack and stack[-1] == name:
                stack.pop()
                _emit_tag(name, is_close_tag=True)
            for tag_re in reversed(reopen):
                stack.append(tag_re)
                _emit_tag(tag_re, is_close_tag=False)
    if pos < n_tr:
        _append_plain(translated[pos:])
    while stack:
        _emit_tag(stack.pop(), is_close_tag=True)
    _flush_plain()

    # Strip stray broken `</` from plain text items BEFORE empty-pair removal (prevents empty `<b> </b>` & Vector 3).
    cleaned_items: list[tuple[str, str]] = []
    n_items_raw = len(items)
    for idx_raw, (kind, val) in enumerate(items):
        if kind == "text":
            val = _strip_stray_broken_close_safe(
                val, allow_eof=(idx_raw + 1 == n_items_raw)
            )
            if not val:
                continue
        cleaned_items.append((kind, val))

    # Single-pass O(N) stack-based empty-pair removal (tracks `has_lt` flag to avoid O(N²) rescans).
    res: list[tuple[str, str, bool]] = []
    open_idx: list[int] = []
    non_ws_count: list[int] = []
    n_clean = len(cleaned_items)
    for idx_it, (kind, val) in enumerate(cleaned_items):
        if kind == "text":
            res.append(("text", val, "<" in val))
            if val.strip() and non_ws_count:
                non_ws_count[-1] += 1
        elif kind == "open":
            open_idx.append(len(res))
            non_ws_count.append(0)
            res.append(("open", val, False))
        else:
            if not open_idx:
                continue
            start_i = open_idx.pop()
            cnt = non_ws_count.pop()
            if cnt > 0:
                res.append(("close", val, False))
                if non_ws_count:
                    non_ws_count[-1] += 1
            else:
                del res[start_i:]
                if res and res[-1][0] == "text" and res[-1][2]:
                    orig_prev = res[-1][1]
                    prev_s = orig_prev
                    nxt_kind, nxt_val = (
                        cleaned_items[idx_it + 1]
                        if idx_it + 1 < n_clean
                        else ("eof", "")
                    )
                    can_strip = nxt_kind in ("eof", "open", "close") or (
                        nxt_val != "" and nxt_val[0] in " \t\r\n.,;:!?<"
                    )
                    if can_strip:
                        prev_s = _strip_trailing_dangling_closes_str(prev_s)
                    if "<" in prev_s:
                        prev_s = prev_s.replace("<", "&lt;")
                    if non_ws_count and orig_prev.strip() and not prev_s.strip():
                        non_ws_count[-1] = max(0, non_ws_count[-1] - 1)
                    if prev_s:
                        res[-1] = ("text", prev_s, False)
                    else:
                        res.pop()

    # Serialize in ONE pass with boundary bracket protection & structured HTML_TEXT_DRIFT guard (zero re-lexing).
    emitted_chunks: list[tuple[bool, str]] = []
    n_res = len(res)
    prev_kind = "none"
    for idx_r, (kind, val, has_lt) in enumerate(res):
        if kind == "text":
            if prev_kind == "close" and val[0] == ">":
                val = _escape_leading_gt_run(val)
            nxt_k = res[idx_r + 1][0] if idx_r + 1 < n_res else "eof"
            if nxt_k == "close":
                if has_lt:
                    st_v = _strip_trailing_dangling_closes_str(val)
                    stripped_c = st_v != val
                    val = st_v
                    if stripped_c and "<" in val:
                        val = val.replace("<", "&lt;")
                    if "<" in val:
                        val = _escape_trailing_lt_run(val)
            elif nxt_k == "open":
                if has_lt:
                    val = _escape_trailing_lt_or_close(val)
            elif nxt_k == "eof" and has_lt:
                val = _strip_stray_broken_close_safe(val, allow_eof=True)
            if val:
                emitted_chunks.append((False, val))
                prev_kind = "text"
        elif kind == "open":
            emitted_chunks.append((True, f"<{val}>"))
            prev_kind = "open"
        else:
            emitted_chunks.append((True, f"</{val}>"))
            prev_kind = "close"

    return _escape_drift_lt_chunks(emitted_chunks)


def repair_inline_tags(
    translated: str,
    source_tagged: str = "",
    palette: dict[str, int] | None = None,
) -> str:
    """Deterministically repair dropped, unclosed, mis-nested, or hallucinated inline tags.

    Guarantees well-formed nesting of `_ALLOWED_TAGS` only, stripping unknown tags
    without losing text. When a compact model drops a tag present in `source_tagged`:
    - Verbatim `<code>` identifiers or `<sup>` markers are re-wrapped in place.
    - Leading accent `<c1>` prefixes (e.g. NAB Page 4 `<c1>Why</c1> we are here` ->
      `"Tại sao chúng tôi ở đây"`) are proportionally restored on the translated lead-in.
    """
    if not translated:
        return translated

    # Escape identifier-attached uppercase single-letter code generics BEFORE tag
    # normalization/repair so `Option<A>`, `List<B>`, `Seq<I>`, `Ptr<P>`, `Box<U>`,
    # `Result<A, B>` are never mistaken for `<a>`/`<b>`/`<i>`/`<p>`/`<u>` tags.
    translated = _escape_ident_generics(translated)
    # Pre-normalize whitespace-padded & doubled/nested wrappers BEFORE dangling `</`
    # rewrite so `</ >`, `</ b>`, `</b >`, `<b >`, `</</i>>`, `<<i>>hello<</i>>` all repair cleanly.
    translated = _normalize_malformed_inline_tags(translated)
    translated = re.sub(r"<\s*/(?=\s|$|[.,;:!?])", "</>", translated)

    valid_color_tags = (
        {k.lower() for k in palette}
        if palette is not None
        else {"c1", "c2", "c3", "c4"}
    )
    allowed = {"b", "i", "code", "sup", "sub"} | (
        valid_color_tags & {"c1", "c2", "c3", "c4"}
    )

    # Pass 1 (bounded max 2 passes so newly exposed syntax is guaranteed valid and idempotent).
    repaired = _run_pass1_sanitize(translated, allowed)
    if not validate_inline_tags(repaired):
        repaired = _escape_ident_generics(repaired)
        repaired = _normalize_malformed_inline_tags(repaired)
        repaired = re.sub(r"<\s*/(?=\s|$|[.,;:!?])", "</>", repaired)
        repaired = _run_pass1_sanitize(repaired, allowed)

    # Pass 2: if source had inline tags that the model dropped completely, recover safely.
    if source_tagged and has_inline_tags(source_tagged):
        src_spans_pos = _extract_tagged_spans_with_pos(source_tagged)
        # 2a. Verbatim `<code>` / `<sup>` recovery via O((N + M) log N) index + single O(N) splice pass.
        preexisting_tags = {t for t in ("code", "sup") if f"<{t}>" in repaired}
        need_2a = [
            item
            for item in src_spans_pos
            if item[0] in ("code", "sup") and item[0] not in preexisting_tags
        ]
        if need_2a:
            proj = _project_plain_text(repaired)
            plain_text = proj[0]
            used_plain = bytearray(len(plain_text))
            rec_idx = _Pass2aRecoveryIndex(proj)
            splices: list[tuple[int, int, str]] = []
            for tag, inner, src_ratio, src_at_start in need_2a:
                if not inner:
                    continue
                hit = rec_idx.select(
                    inner,
                    tag,
                    used_plain=used_plain,
                    src_ratio=src_ratio,
                    src_at_start=src_at_start,
                )
                if hit is not None:
                    start, end, k1, k2 = hit
                    used_plain[k1:k2] = b"\x01" * (k2 - k1)
                    splices.append((start, end, tag))
            if splices:
                had_lt_before_2a = "<" in repaired
                splices.sort(key=lambda sp: sp[0])
                rebuilt_chunks: list[tuple[bool, str]] = []

                def _append_2a_seg(seg_txt: str) -> None:
                    if not seg_txt:
                        return
                    if not had_lt_before_2a or "<" not in seg_txt:
                        rebuilt_chunks.append((False, seg_txt))
                        return
                    p_seg = 0
                    for tm in _TAG_TOKEN_RE.finditer(seg_txt):
                        if tm.start() > p_seg:
                            rebuilt_chunks.append((False, seg_txt[p_seg : tm.start()]))
                        raw_nm = tm.group(2)
                        is_valid_t = (
                            raw_nm is not None
                            and not tm.group(3)
                            and not tm.group(4)
                            and raw_nm.lower() in _ALLOWED_TAGS
                        )
                        rebuilt_chunks.append((is_valid_t, tm.group(0)))
                        p_seg = tm.end()
                    if p_seg < len(seg_txt):
                        rebuilt_chunks.append((False, seg_txt[p_seg:]))

                cursor = 0
                prev_was_splice = False
                for start, end, tag in splices:
                    if start < cursor:
                        continue
                    payload = repaired[start:end]
                    if start > cursor:
                        gap = repaired[cursor:start]
                        if prev_was_splice:
                            gap = _escape_leading_gt_run(gap)
                        gap = _escape_trailing_lt_or_close(gap)
                        _append_2a_seg(gap)
                    if tag == "code":
                        payload = _escape_inline_payload(_unescape_inline_payload(payload))
                    else:
                        payload = _escape_trailing_lt_or_close(payload)
                    rebuilt_chunks.append((True, f"<{tag}>"))
                    rebuilt_chunks.append((False, payload))
                    rebuilt_chunks.append((True, f"</{tag}>"))
                    cursor = end
                    prev_was_splice = True
                if cursor < len(repaired):
                    tail = repaired[cursor:]
                    if prev_was_splice:
                        tail = _escape_leading_gt_run(tail)
                    _append_2a_seg(tail)
                repaired = (
                    _escape_drift_lt_chunks(rebuilt_chunks)
                    if had_lt_before_2a
                    else "".join(s for _, s in rebuilt_chunks)
                )
        # 2b. Leading styled phrase recovery (`<c1>`, `<b>`, `<i>`, or nested `<c1><i>` / `<c1><b>`)
        # when a compact model dropped inline tags completely.
        src_stripped = source_tagged.lstrip()
        m_lead2 = re.match(
            r"^<(c[1-4]|b|i)><(i|b)>([^<]+)</\2></\1>([\s,.)\]:;!?]+.+)$",
            src_stripped,
            re.DOTALL,
        )
        m_lead1 = (
            None
            if m_lead2 is not None
            else re.match(
                r"^<(c[1-4]|b|i)>([^<]+)</\1>([\s,.)\]:;!?]+.+)$",
                src_stripped,
                re.DOTALL,
            )
        )
        if m_lead2 is not None or m_lead1 is not None:
            if m_lead2 is not None:
                lead_tags = [m_lead2.group(1).lower(), m_lead2.group(2).lower()]
                lead_src = m_lead2.group(3).strip()
                rest_raw = m_lead2.group(4)
            else:
                lead_tags = [m_lead1.group(1).lower()]
                lead_src = m_lead1.group(2).strip()
                rest_raw = m_lead1.group(3)
            rest_src = strip_inline_tags(rest_raw).strip()
            if (
                all(t in allowed for t in lead_tags)
                and not has_inline_tags(repaired)
                and lead_src
                and rest_src
            ):
                open_wrap = "".join(f"<{t}>" for t in lead_tags)
                close_wrap = "".join(f"</{t}>" for t in reversed(lead_tags))
                rep_strip = repaired.strip()
                # If source immediately closed a parenthesis/bracket after the lead-in
                # (e.g. `<c1><i>Getting the Contexts Right, on page 19</i></c1> ). Either way...`),
                # split at the matching delimiter when present in the translated string.
                rest_lstrip = rest_raw.lstrip()
                delim = rest_lstrip[0] if rest_lstrip and rest_lstrip[0] in ")]}" else ""
                delim_idx = rep_strip.find(delim) if delim else -1
                if delim and 2 <= delim_idx < int(len(rep_strip) * 0.88):
                    lead_part = _escape_trailing_lt_or_close(rep_strip[:delim_idx].rstrip())
                    tail_part = _escape_leading_gt_run(rep_strip[delim_idx:])
                    if lead_part:
                        repaired = _escape_drift_lt_chunks(
                            [
                                (True, open_wrap),
                                (False, lead_part),
                                (True, close_wrap),
                                (False, tail_part),
                            ]
                        )
                else:
                    words = rep_strip.split()
                    if len(words) >= 2:
                        # Match proportional word/char count (e.g. "Why" 1/4 of "Why we are here"
                        # -> "Tại sao" 2/6 of "Tại sao chúng tôi ở đây").
                        src_frac = len(lead_src) / max(1, len(lead_src) + len(rest_src))
                        target_chars = max(2, int(round(len(rep_strip) * src_frac)))
                        take = 1
                        cur_len = len(words[0])
                        while take < len(words) - 1:
                            nxt_len = cur_len + 1 + len(words[take])
                            if abs(nxt_len - target_chars) <= abs(cur_len - target_chars):
                                cur_len = nxt_len
                                take += 1
                            else:
                                break
                        lead_part = _escape_trailing_lt_or_close(" ".join(words[:take]))
                        tail_part = _escape_leading_gt_run(" ".join(words[take:]))
                        repaired = _escape_drift_lt_chunks(
                            [
                                (True, open_wrap),
                                (False, lead_part),
                                (True, close_wrap),
                                (False, f" {tail_part}"),
                            ]
                        )

    return repaired


def _escape_css_url(path: str) -> str:
    return path.replace("\\", "/").replace("'", "\\'")


def _build_clean_font_archive(face_paths: list[str]) -> tuple[object | None, dict[str, str]]:
    """Build a `pymupdf.Archive` containing cmap-cleaned TTF buffers so `insert_htmlbox`
    emits clean `0x20` ASCII spaces instead of `\\xa0` NBSP while keeping `doc.subset_fonts()` tiny.

    Returns `(archive_or_none, path_to_css_url_map)`.
    """
    import os  # noqa: PLC0415

    import pymupdf  # noqa: PLC0415

    from infitrans.engine.font_resolver import load_clean_ttf_buffer  # noqa: PLC0415

    unique_paths: list[str] = []
    for fp in face_paths:
        if fp and fp not in unique_paths:
            unique_paths.append(fp)

    clean_bufs: dict[str, bytes | None] = {
        fp: load_clean_ttf_buffer(fp) for fp in unique_paths
    }
    if not any(b is not None for b in clean_bufs.values()):
        return None, {fp: _escape_css_url(fp) for fp in unique_paths}

    arch = pymupdf.Archive()
    url_map: dict[str, str] = {}
    for idx, fp in enumerate(unique_paths):
        ext = os.path.splitext(fp)[1].lower() or ".ttf"
        alias = f"infi_rich_{idx}{ext}"
        buf = clean_bufs.get(fp)
        if buf is None and os.path.exists(fp):
            try:
                with open(fp, "rb") as fh:
                    buf = fh.read()
            except Exception:
                buf = None
        if buf is not None:
            arch.add(buf, alias)
            url_map[fp] = alias
        else:
            url_map[fp] = _escape_css_url(fp)
    return arch, url_map


def build_rich_html_and_css(
    styled_text: str,
    font_bundle,
    *,
    base_size: float,
    color: int | tuple[float, float, float] = 0,
    align: int = 0,
    line_height: float = 1.22,
    base_bold: bool = False,
    base_italic: bool = False,
    base_serif: bool = False,
    base_mono: bool = False,
    palette: dict[str, int] | None = None,
    font_url_map: dict[str, str] | None = None,
) -> tuple[str, str]:
    """Convert repaired compact inline markup + `FontFamilyBundle` into HTML + `@font-face` CSS."""
    plain_text = strip_inline_tags(styled_text)
    reg_face = font_bundle.select_face(
        bold=False, italic=False, serif=base_serif, mono=base_mono, text=plain_text
    )
    bold_face = font_bundle.select_face(
        bold=True, italic=False, serif=base_serif, mono=base_mono, text=plain_text
    )
    italic_face = font_bundle.select_face(
        bold=False, italic=True, serif=base_serif, mono=base_mono, text=plain_text
    )
    bi_face = font_bundle.select_face(
        bold=True, italic=True, serif=base_serif, mono=base_mono, text=plain_text
    )
    mono_face = font_bundle.select_face(
        bold=False, italic=False, serif=False, mono=True, text=plain_text
    )

    def _u(fp: str) -> str:
        if font_url_map and fp in font_url_map:
            return font_url_map[fp]
        return _escape_css_url(fp)

    css_rules = [
        f"@font-face {{ font-family: 'InfiBody'; src: url('{_u(reg_face)}'); font-weight: normal; font-style: normal; }}",
        f"@font-face {{ font-family: 'InfiBody'; src: url('{_u(bold_face)}'); font-weight: bold; font-style: normal; }}",
        f"@font-face {{ font-family: 'InfiBody'; src: url('{_u(italic_face)}'); font-weight: normal; font-style: italic; }}",
        f"@font-face {{ font-family: 'InfiBody'; src: url('{_u(bi_face)}'); font-weight: bold; font-style: italic; }}",
        f"@font-face {{ font-family: 'InfiMono'; src: url('{_u(mono_face)}'); font-weight: normal; font-style: normal; }}",
        "body, div, p { margin: 0; padding: 0; }",
        "code { font-family: 'InfiMono'; font-size: 0.92em; }",
        "sup { font-size: 0.68em; vertical-align: super; line-height: 0; }",
        "sub { font-size: 0.68em; vertical-align: sub; line-height: 0; }",
    ]
    pal = {k.lower(): v for k, v in (palette or {}).items()}
    for idx in range(1, 5):
        key = f"c{idx}"
        if key in pal:
            css_rules.append(f".{key} {{ color: {rgb_int_to_hex(pal[key])}; }}")

    repaired = repair_inline_tags(styled_text, palette=palette)

    # Convert semantic tags to safe HTML while escaping all text payloads cleanly
    # (unescape `&lt;`/`&gt;`/`&amp;` first so already-escaped generics like `List&lt;Order&gt;`
    # are not double-escaped into literal `&amp;lt;`; normalize `\xa0 -> " "` so patched
    # cmap buffers emit crisp `0x20` ASCII spaces).
    html_parts: list[str] = []
    html_stack: list[tuple[str, str]] = []
    pos = 0
    for m in _TAG_TOKEN_RE.finditer(repaired):
        if m.start() > pos:
            raw_chunk = _unescape_inline_payload(repaired[pos : m.start()]).replace("\xa0", " ")
            chunk = _html.escape(raw_chunk, quote=False)
            html_parts.append(chunk.replace("\n", "<br/>"))
        pos = m.end()
        raw_name = m.group(2)
        is_valid_semantic = (
            raw_name is not None
            and not m.group(3)
            and not m.group(4)
            and raw_name.lower() in ("b", "i", "code", "sup", "sub", "c1", "c2", "c3", "c4")
        )
        if not is_valid_semantic:
            raw_tok = _unescape_inline_payload(m.group(0)).replace("\xa0", " ")
            html_parts.append(_html.escape(raw_tok, quote=False))
            continue
        is_close = bool(m.group(1))
        name = raw_name.lower()
        html_tag = "span" if name in ("c1", "c2", "c3", "c4") else name
        if not is_close:
            html_stack.append((name, html_tag))
            if html_tag == "span":
                hex_c = rgb_int_to_hex(pal[name]) if name in pal else _rgb_tuple_to_hex(color)
                html_parts.append(f'<span class="{name}" style="color:{hex_c};">')
            else:
                html_parts.append(f"<{html_tag}>")
        elif html_stack and html_stack[-1][0] == name:
            _, close_tag = html_stack.pop()
            html_parts.append(f"</{close_tag}>")
        elif any(k == name for k, _ in html_stack):
            while html_stack:
                k, close_tag = html_stack.pop()
                html_parts.append(f"</{close_tag}>")
                if k == name:
                    break
    if pos < len(repaired):
        raw_chunk = _unescape_inline_payload(repaired[pos:]).replace("\xa0", " ")
        chunk = _html.escape(raw_chunk, quote=False)
        html_parts.append(chunk.replace("\n", "<br/>"))
    while html_stack:
        _, close_tag = html_stack.pop()
        html_parts.append(f"</{close_tag}>")

    align_css = {0: "left", 1: "center", 2: "right", 3: "justify"}.get(int(align or 0), "left")
    weight_css = "bold" if base_bold else "normal"
    style_css = "italic" if base_italic else "normal"
    base_hex = _rgb_tuple_to_hex(color)
    div_style = (
        f"font-family:'InfiBody';font-size:{base_size:.2f}pt;"
        f"font-weight:{weight_css};font-style:{style_css};"
        f"line-height:{line_height:.3f};color:{base_hex};text-align:{align_css};"
    )
    html_doc = f'<div style="{div_style}">{"".join(html_parts)}</div>'
    return html_doc, "\n".join(css_rules)


def _prepare_rich_html_assets(
    styled_html: str,
    font_bundle,
    *,
    base_size: float,
    color: int | tuple[float, float, float] = 0,
    align: int = 0,
    line_height: float = 1.22,
    base_bold: bool = False,
    base_italic: bool = False,
    base_serif: bool = False,
    base_mono: bool = False,
    palette: dict[str, int] | None = None,
) -> tuple[str, str, object | None]:
    """Build `(html_doc, css_str, clean_archive_or_none)` for `insert_htmlbox`."""
    plain_text = strip_inline_tags(styled_html)
    faces = [
        font_bundle.select_face(bold=False, italic=False, serif=base_serif, mono=base_mono, text=plain_text),
        font_bundle.select_face(bold=True, italic=False, serif=base_serif, mono=base_mono, text=plain_text),
        font_bundle.select_face(bold=False, italic=True, serif=base_serif, mono=base_mono, text=plain_text),
        font_bundle.select_face(bold=True, italic=True, serif=base_serif, mono=base_mono, text=plain_text),
        font_bundle.select_face(bold=False, italic=False, serif=False, mono=True, text=plain_text),
    ]
    arch, url_map = _build_clean_font_archive(faces)
    html_doc, css_str = build_rich_html_and_css(
        styled_html,
        font_bundle,
        base_size=base_size,
        color=color,
        align=align,
        line_height=line_height,
        base_bold=base_bold,
        base_italic=base_italic,
        base_serif=base_serif,
        base_mono=base_mono,
        palette=palette,
        font_url_map=url_map,
    )
    return html_doc, css_str, arch


def dry_fit_rich_unit_htmlbox(
    scratch_page,
    rect,
    styled_html: str,
    font_bundle,
    base_size: float,
    color: int | tuple[float, float, float],
    align: int = 0,
    line_height: float = 1.22,
    scale_low: float = 0.5,
    *,
    base_bold: bool = False,
    base_italic: bool = False,
    base_serif: bool = False,
    base_mono: bool = False,
    palette: dict[str, int] | None = None,
) -> tuple[bool, float]:
    """Dry-run `insert_htmlbox` on `scratch_page`; returns `(fits, scale_used)`."""
    import pymupdf  # noqa: PLC0415

    r = pymupdf.Rect(rect)
    if r.is_empty or r.width < 2.0 or r.height < 2.0:
        return False, float(scale_low)
    html_doc, css_str, arch = _prepare_rich_html_assets(
        styled_html,
        font_bundle,
        base_size=base_size,
        color=color,
        align=align,
        line_height=line_height,
        base_bold=base_bold,
        base_italic=base_italic,
        base_serif=base_serif,
        base_mono=base_mono,
        palette=palette,
    )
    try:
        spare, scale = scratch_page.insert_htmlbox(
            r, html_doc, css=css_str, archive=arch, scale_low=scale_low
        )
        return float(spare) >= 0.0, float(scale)
    except Exception as exc:
        logger.debug("dry_fit_rich_unit_htmlbox error: %s", exc)
        return False, float(scale_low)


def render_rich_unit_htmlbox(
    page,
    rect,
    styled_html: str,
    font_bundle,
    base_size: float,
    color: int | tuple[float, float, float],
    align: int = 0,
    line_height: float = 1.22,
    scale_low: float = 0.5,
    *,
    base_bold: bool = False,
    base_italic: bool = False,
    base_serif: bool = False,
    base_mono: bool = False,
    palette: dict[str, int] | None = None,
) -> bool:
    """Render mixed-style unit into `page` using PyMuPDF `insert_htmlbox()` + clean `@font-face` archive.

    Returns True when the rich box fit cleanly (`spare >= 0`), False when overflow
    occurred (in which case PyMuPDF draws nothing so caller can expand or fall back).
    """
    import pymupdf  # noqa: PLC0415

    r = pymupdf.Rect(rect)
    if r.is_empty or r.width < 2.0 or r.height < 2.0:
        return False
    html_doc, css_str, arch = _prepare_rich_html_assets(
        styled_html,
        font_bundle,
        base_size=base_size,
        color=color,
        align=align,
        line_height=line_height,
        base_bold=base_bold,
        base_italic=base_italic,
        base_serif=base_serif,
        base_mono=base_mono,
        palette=palette,
    )
    try:
        spare, _scale = page.insert_htmlbox(
            r, html_doc, css=css_str, archive=arch, scale_low=scale_low
        )
        return float(spare) >= 0.0
    except Exception as exc:
        logger.debug("render_rich_unit_htmlbox error: %s", exc)
        return False
