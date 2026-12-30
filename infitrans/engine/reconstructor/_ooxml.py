"""Shared OOXML (Office Open XML) processing utilities.

XML namespace management, run serialization/deserialization,
and paragraph-level text replacement used by docx, xlsx, and pptx
reconstructors.
"""

from dataclasses import dataclass
import logging
import re
import xml.etree.ElementTree as ET

logger = logging.getLogger(__name__)

# ── XML Namespace constants ──

NS = {
    "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "main": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "p": "http://schemas.openxmlformats.org/presentationml/2006/main",
    "xdr": "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing",
    "mc": "http://schemas.openxmlformats.org/markup-compatibility/2006",
    "a14": "http://schemas.microsoft.com/office/drawing/2010/main",
    "a16": "http://schemas.microsoft.com/office/drawing/2014/main",
}

_XML_SPACE_ATTR = "{http://www.w3.org/XML/1998/namespace}space"

# Word metadata properties that split runs without changing visual inline styling
_IGNORED_W_RPR_LOCAL = frozenset(
    {
        "rFonts",
        "lang",
        "noProof",
        "kern",
        "bCs",
        "iCs",
        "szCs",
        "snapToGrid",
    }
)

_TOGGLE_W_RPR_LOCAL = frozenset(
    {
        "b",
        "i",
        "strike",
        "dstrike",
        "caps",
        "smallCaps",
        "vanish",
        "outline",
        "shadow",
    }
)

_FOOTNOTE_PAT = re.compile(r"^\[\d+\]$")
_CITATION_PAT = re.compile(r"^\[(?:\d+|[A-Za-z]{1,6}\s*\d*|\u6ce8\s*\d+|\*\d*)\]$")
_SENT_END_CHARS = ".!?。！？।"
_JP_SENT_PUNCT_RE = re.compile(
    r"[。！？।]|(?<!\b[A-Za-z])(?<!\b(?:Mr|Ms|Dr|vs|No))(?<!\b(?:Mrs|Fig|etc|Inc|Ltd))[.!?](?=\s|$)"
)
_JP_SENT_SPLIT_RE = re.compile(
    r"(?:(?<=[。！？।])\s*|(?<!\b[A-Za-z])(?<!\b(?:Mr|Ms|Dr|vs|No))(?<!\b(?:Mrs|Fig|etc|Inc|Ltd))(?<=[.!?])(?:\s+|$))"
)
_JP_CLAUSE_SPLIT_RE = re.compile(r"(?:(?<=[、；：])\s*|(?<=[,;:])\s+)")
# Missing space after sentence punctuation before an uppercase Latin/Vietnamese letter
# Requires >=2 letters before punctuation so abbreviations (U.S., e.g.) and versions/URLs are untouched.
_MISSING_SENT_SPACE_RE = re.compile(
    r"([A-Za-zÀ-ỹ]{2,}[.!?])([A-ZÀÁẢÃẠĂẮẶẰẲẴÂẤẬẦẨẪĐÈÉẺẼẸÊẾỆỀỂỄÌÍỈĨỊÒÓỎÕỌÔỐỘỒỔỖƠỚỢỜỞỠÙÚỦŨỤƯỨỰỪỬỮỲÝỶỸỴ])"
)
_LEADING_PUNCT_UPPER_RE = re.compile(
    r"^([.!?])([A-ZÀÁẢÃẠĂẮẶẰẲẴÂẤẬẦẨẪĐÈÉẺẼẸÊẾỆỀỂỄÌÍỈĨỊÒÓỎÕỌÔỐỘỒỔỖƠỚỢỜỞỠÙÚỦŨỤƯỨỰỪỬỮỲÝỶỸỴ])"
)
_SPACELESS_SCRIPT_RE = re.compile(
    r"[\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff\uff65-\uff9f\u0e00-\u0e7f]"
)


@dataclass(frozen=True)
class ParagraphChunk:
    """Immutable translatable slice of a DOCX paragraph."""

    text: str
    tagged_runs: tuple[ET.Element, ...]
    default_run: ET.Element | None


@dataclass(frozen=True)
class FootnoteCluster:
    """Immutable native Word footnote/endnote run group anchored to its chunk and sentence."""

    runs: tuple[ET.Element, ...]
    sentence_index_1based: int
    chunk_index: int = 0
    chunk_sentence_index_1based: int = 0
    chunk_sentence_total: int = 0
    chunk_char_ratio: float = -1.0


@dataclass(frozen=True)
class DocxParagraphPlan:
    """Shared deterministic plan used by both extract_docx and replace_paragraph_runs."""

    chunks: tuple[ParagraphChunk, ...]
    content_runs: tuple[ET.Element, ...]
    footnote_clusters: tuple[FootnoteCluster, ...]


def _local_name(tag: str) -> str:
    return tag.split("}", 1)[1] if "}" in tag else tag


def _elem_plain_text(elem: ET.Element) -> str:
    return "".join(
        t_el.text for t_el in elem.iter(f"{{{NS['w']}}}t") if t_el.text
    )


def _is_citation_elem(elem: ET.Element) -> bool:
    return bool(_CITATION_PAT.match(_elem_plain_text(elem).strip()))


def _non_citation_tag_count(
    tids: set[int] | list[int] | range,
    global_tagged_runs: list[ET.Element],
) -> int:
    return sum(
        1
        for tid in tids
        if 1 <= tid <= len(global_tagged_runs)
        and not _is_citation_elem(global_tagged_runs[tid - 1])
    )


def semantic_rpr_key(rpr: ET.Element | None) -> tuple:
    """Compute canonical hashable key of visually meaningful Word <w:rPr> properties."""
    if rpr is None:
        return ()
    items: list[tuple] = []
    for child in rpr:
        lname = _local_name(child.tag)
        if lname in _IGNORED_W_RPR_LOCAL:
            continue
        attrs = {_local_name(k): v for k, v in child.attrib.items()}
        if lname in _TOGGLE_W_RPR_LOCAL:
            val = attrs.get("val", "1").lower()
            if val in ("0", "false", "off", "none"):
                continue
            items.append((lname, True))
        else:
            items.append((lname, tuple(sorted(attrs.items()))))
    return tuple(sorted(items))


def _split_atoms_by_regex(
    atoms: list[tuple[str, int | None]],
    split_re: re.Pattern,
) -> list[list[tuple[str, int | None]]]:
    """Split (text, tag_id) atoms at sentence/clause boundaries while keeping tags balanced."""
    units: list[list[tuple[str, int | None]]] = []
    current: list[tuple[str, int | None]] = []

    for text, tag_id in atoms:
        if not text:
            continue
        pos = 0
        for m in split_re.finditer(text):
            piece = text[pos : m.end()]
            if piece:
                current.append((piece, tag_id))
            if any(t.strip() for t, _ in current):
                units.append(current)
                current = []
            pos = m.end()
        tail = text[pos:]
        if tail:
            current.append((tail, tag_id))

    if any(t.strip() for t, _ in current):
        units.append(current)

    return units if units else ([atoms] if atoms else [])


def _unit_stats(unit: list[tuple[str, int | None]]) -> tuple[int, set[int]]:
    plain_len = sum(len(t) for t, _ in unit)
    tags = {tid for _, tid in unit if tid is not None}
    return plain_len, tags


def _serialize_chunk(
    chunk_atoms: list[tuple[str, int | None]],
    global_tagged_runs: list[ET.Element],
    default_run: ET.Element | None,
    max_inline_tags: int,
) -> ParagraphChunk | None:
    """Serialize a list of (text, global_tag_id) atoms with locally renumbered <tag1..M>."""
    # Merge adjacent atoms that share the same tag_id
    merged: list[tuple[str, int | None]] = []
    for txt, tid in chunk_atoms:
        if not txt:
            continue
        if merged and merged[-1][1] == tid:
            merged[-1] = (merged[-1][0] + txt, tid)
        else:
            merged.append((txt, tid))

    if not merged:
        return None

    distinct_tids: list[int] = []
    for _, tid in merged:
        if tid is not None and tid not in distinct_tids:
            distinct_tids.append(tid)

    fmt_tag_markers = 2 * _non_citation_tag_count(distinct_tids, global_tagged_runs)
    max_total_markers = max_inline_tags + 24

    # Strip leading/trailing whitespace outside tags cleanly
    if fmt_tag_markers > max_inline_tags or 2 * len(distinct_tids) > max_total_markers:
        plain = "".join(t for t, _ in merged).strip()
        return (
            ParagraphChunk(text=plain, tagged_runs=(), default_run=default_run)
            if plain
            else None
        )

    local_map = {tid: idx + 1 for idx, tid in enumerate(distinct_tids)}
    local_runs = tuple(global_tagged_runs[tid - 1] for tid in distinct_tids)
    parts: list[str] = []
    for txt, tid in merged:
        if tid is None:
            parts.append(txt)
        else:
            lid = local_map[tid]
            parts.append(f"<tag{lid}>{txt}</tag{lid}>")

    text_out = "".join(parts).strip()
    if not text_out:
        return None
    return ParagraphChunk(
        text=text_out,
        tagged_runs=local_runs,
        default_run=default_run,
    )


def _elem_semantic_key(elem: ET.Element) -> tuple:
    """Return canonical style/link key for a <w:r> or <w:hyperlink> element."""
    if _local_name(elem.tag) == "hyperlink":
        inner_r = elem.find("w:r", NS)
        inner_rpr = inner_r.find("w:rPr", NS) if inner_r is not None else None
        hl_attrs = tuple(sorted(elem.attrib.items()))
        return (("hyperlink", hl_attrs),) + semantic_rpr_key(inner_rpr)
    return semantic_rpr_key(elem.find("w:rPr", NS))


def build_docx_paragraph_plan(
    p: ET.Element,
    hyperlink_run_ids: set[int] | None = None,
    max_inline_tags: int = 8,
    max_seg_chars: int = 500,
    allowed_child_ids: set[int] | None = None,
) -> DocxParagraphPlan:
    """Build deterministic coalesced + balanced-chunk plan for a Word <w:p>.

    Visible bracketed citation runs (`[1]`, `[2]`, `[注1]`, etc.) remain inline as
    `<tagK>[N]</tagK>` runs so they stay anchored to their exact clause across
    syntactic reordering and sentence splitting. Only empty-`<w:t>` native Word
    `<w:footnoteReference>` / `<w:endnoteReference>` elements use `FootnoteCluster`.
    """
    hl_ids = hyperlink_run_ids or set()
    w_r_tag = f"{{{NS['w']}}}r"
    w_hl_tag = f"{{{NS['w']}}}hyperlink"
    raw_entries: list[tuple[ET.Element, str, bool]] = []
    for child in p:
        if allowed_child_ids is not None and id(child) not in allowed_child_ids:
            continue
        if child.tag == w_r_tag:
            if id(child) in hl_ids:
                continue
            t_node = child.find("w:t", NS)
            if t_node is not None and t_node.text:
                raw_entries.append((child, t_node.text, False))
            elif (
                child.find("w:footnoteReference", NS) is not None
                or child.find("w:endnoteReference", NS) is not None
            ):
                raw_entries.append((child, "", True))
        elif child.tag == w_hl_tag:
            hl_runs = child.findall("w:r", NS)
            if hl_runs and any(id(r) in hl_ids for r in hl_runs):
                continue
            hl_text = "".join(
                t_el.text
                for r in hl_runs
                for t_el in r.findall("w:t", NS)
                if t_el.text
            )
            if hl_text:
                raw_entries.append((child, hl_text, False))

    if not raw_entries:
        return DocxParagraphPlan(chunks=(), content_runs=(), footnote_clusters=())

    is_fn = [is_native_fn for _, _, is_native_fn in raw_entries]
    is_inter_fn_ws = [
        (
            txt.strip() == ""
            and not is_native_fn
            and idx > 0
            and idx + 1 < len(raw_entries)
            and is_fn[idx - 1]
            and is_fn[idx + 1]
        )
        for idx, (_, txt, is_native_fn) in enumerate(raw_entries)
    ]

    content_runs: list[ET.Element] = []
    coalesced: list[tuple[str, ET.Element, tuple]] = []
    pending_footnotes: list[tuple[tuple[ET.Element, ...], int, int]] = []
    plain_before = ""

    idx = 0
    while idx < len(raw_entries):
        r_elem, txt, _ = raw_entries[idx]
        if is_fn[idx] or is_inter_fn_ws[idx]:
            cluster_elems: list[ET.Element] = []
            while idx < len(raw_entries) and (is_fn[idx] or is_inter_fn_ws[idx]):
                cluster_elems.append(raw_entries[idx][0])
                idx += 1
            stripped_before = plain_before.rstrip()
            jp_ends = len(_JP_SENT_PUNCT_RE.findall(stripped_before))
            sent_idx = (
                max(1, jp_ends)
                if (stripped_before and stripped_before[-1] in _SENT_END_CHARS)
                else jp_ends + 1
            )
            pending_footnotes.append(
                (tuple(cluster_elems), sent_idx, len(stripped_before))
            )
            continue

        content_runs.append(r_elem)
        plain_before += txt
        if _CITATION_PAT.match(txt.strip()):
            sem_key = (("citation", idx),) + _elem_semantic_key(r_elem)
        else:
            sem_key = _elem_semantic_key(r_elem)
        if coalesced and coalesced[-1][2] == sem_key:
            prev_txt, prev_r, prev_key = coalesced[-1]
            coalesced[-1] = (prev_txt + txt, prev_r, prev_key)
        else:
            coalesced.append((txt, r_elem, sem_key))
        idx += 1

    def _finalize_footnotes(
        chunk_groups: list[list[tuple[str, int | None]]],
    ) -> tuple[FootnoteCluster, ...]:
        if not pending_footnotes:
            return ()
        if not chunk_groups:
            return tuple(
                FootnoteCluster(runs=runs, sentence_index_1based=s_idx)
                for runs, s_idx, _ in pending_footnotes
            )
        spans: list[tuple[int, int, int]] = []
        cursor = 0
        for grp in chunk_groups:
            grp_len = sum(len(t) for t, _ in grp)
            c_start = cursor
            c_end = cursor + grp_len
            c_end_trimmed = len(plain_before[:c_end].rstrip())
            spans.append((c_start, c_end, c_end_trimmed))
            cursor = c_end

        resolved: list[FootnoteCluster] = []
        for runs, s_idx, char_off in pending_footnotes:
            c_idx = len(spans) - 1
            for cand_i, (_, _, end_trim) in enumerate(spans):
                if char_off <= end_trim:
                    c_idx = cand_i
                    break
            c_start, c_end, _ = spans[c_idx]
            local_before = plain_before[c_start : min(char_off, c_end)].rstrip()
            local_ends = len(_JP_SENT_PUNCT_RE.findall(local_before))
            local_sent_idx = (
                max(1, local_ends)
                if (local_before and local_before[-1] in _SENT_END_CHARS)
                else local_ends + 1
            )
            local_full = plain_before[c_start:c_end].strip()
            full_ends = len(_JP_SENT_PUNCT_RE.findall(local_full))
            local_sent_total = max(
                local_sent_idx,
                full_ends
                if (local_full and local_full[-1] in _SENT_END_CHARS)
                else full_ends + 1,
            )
            local_ratio = (
                1.0
                if local_sent_idx >= local_sent_total
                else min(1.0, len(local_before.lstrip()) / max(len(local_full), 1))
            )
            resolved.append(
                FootnoteCluster(
                    runs=runs,
                    sentence_index_1based=s_idx,
                    chunk_index=c_idx,
                    chunk_sentence_index_1based=local_sent_idx,
                    chunk_sentence_total=local_sent_total,
                    chunk_char_ratio=local_ratio,
                )
            )
        return tuple(resolved)

    if not coalesced or not plain_before.strip():
        return DocxParagraphPlan(
            chunks=(),
            content_runs=tuple(content_runs),
            footnote_clusters=_finalize_footnotes([]),
        )

    default_run = next(
        (r_el for _, r_el, skey in coalesced if _local_name(r_el.tag) == "r" and skey == ()),
        next(
            (r_el for _, r_el, _ in coalesced if _local_name(r_el.tag) == "r"),
            coalesced[0][1],
        ),
    )

    atoms: list[tuple[str, int | None]] = []
    global_tagged_runs: list[ET.Element] = []
    if len(coalesced) == 1:
        atoms.append((coalesced[0][0], None))
    else:
        for txt, r_el, skey in coalesced:
            if skey != ():
                global_tagged_runs.append(r_el)
                atoms.append((txt, len(global_tagged_runs)))
            else:
                atoms.append((txt, None))

    total_plain_len = len(plain_before.strip())
    total_fmt_markers = 2 * _non_citation_tag_count(
        range(1, len(global_tagged_runs) + 1), global_tagged_runs
    )
    max_total_markers = max_inline_tags + 24

    if (
        total_plain_len <= max_seg_chars
        and total_fmt_markers <= max_inline_tags
        and 2 * len(global_tagged_runs) <= max_total_markers
    ):
        single = _serialize_chunk(
            atoms, global_tagged_runs, default_run, max_inline_tags
        )
        chunks = (single,) if single is not None else ()
        return DocxParagraphPlan(
            chunks=chunks,
            content_runs=tuple(content_runs),
            footnote_clusters=_finalize_footnotes([atoms] if chunks else []),
        )

    # Split at sentence boundaries while keeping <tagN> balanced; refine oversized sentences at clauses
    raw_sentences = _split_atoms_by_regex(atoms, _JP_SENT_SPLIT_RE)
    refined_units: list[list[tuple[str, int | None]]] = []
    for sent in raw_sentences:
        s_len, s_tags = _unit_stats(sent)
        s_fmt_markers = 2 * _non_citation_tag_count(s_tags, global_tagged_runs)
        if (
            s_len > max_seg_chars
            or s_fmt_markers > max_inline_tags
            or 2 * len(s_tags) > max_total_markers
        ):
            refined_units.extend(_split_atoms_by_regex(sent, _JP_CLAUSE_SPLIT_RE))
        else:
            refined_units.append(sent)

    packed_atoms: list[list[tuple[str, int | None]]] = []
    cur_atoms: list[tuple[str, int | None]] = []
    cur_len = 0
    cur_tags: set[int] = set()

    for unit in refined_units:
        u_len, u_tags = _unit_stats(unit)
        combined_tags = cur_tags | u_tags
        comb_fmt_markers = 2 * _non_citation_tag_count(
            combined_tags, global_tagged_runs
        )
        if cur_atoms and (
            cur_len + u_len > max_seg_chars
            or comb_fmt_markers > max_inline_tags
            or 2 * len(combined_tags) > max_total_markers
        ):
            packed_atoms.append(cur_atoms)
            cur_atoms = list(unit)
            cur_len = u_len
            cur_tags = set(u_tags)
        else:
            cur_atoms.extend(unit)
            cur_len += u_len
            cur_tags = combined_tags

    if cur_atoms:
        packed_atoms.append(cur_atoms)

    non_empty_groups: list[list[tuple[str, int | None]]] = []
    built_list: list[ParagraphChunk] = []
    for grp in packed_atoms:
        ch = _serialize_chunk(grp, global_tagged_runs, default_run, max_inline_tags)
        if ch is not None:
            non_empty_groups.append(grp)
            built_list.append(ch)

    return DocxParagraphPlan(
        chunks=tuple(built_list),
        content_runs=tuple(content_runs),
        footnote_clusters=_finalize_footnotes(non_empty_groups),
    )


def register_namespaces():
    """Register known OOXML namespaces globally to prevent ns0/ns1 junk."""
    ET.register_namespace("", NS["main"])
    ET.register_namespace("w", NS["w"])
    ET.register_namespace("a", NS["a"])
    ET.register_namespace("r", NS["r"])
    ET.register_namespace("p", NS["p"])
    ET.register_namespace("xdr", NS["xdr"])
    ET.register_namespace("mc", NS["mc"])
    ET.register_namespace("a14", NS["a14"])
    ET.register_namespace("a16", NS["a16"])


_XML_NS_DECL_RE = re.compile(
    r"""\bxmlns(?::([A-Za-z_][\w.-]*))?\s*=\s*(?:"([^"]*)"|'([^']*)')"""
)
_MC_IGNORABLE_ATTR_RE = re.compile(
    r"""(?:\b[A-Za-z_][\w.-]*:)?Ignorable\s*=\s*(?:"([^"]*)"|'([^']*)')"""
)


def _find_tag_end_quote_safe(xml_text: str, start: int = 0) -> int:
    """Return index immediately after the closing '>' of tag starting at `start`, ignoring '>' inside quotes."""
    quote: str | None = None
    for idx in range(start, len(xml_text)):
        ch = xml_text[idx]
        if quote is not None:
            if ch == quote:
                quote = None
        elif ch in ('"', "'"):
            quote = ch
        elif ch == ">":
            return idx + 1
    return len(xml_text)


def _split_xml_decl_and_root_open(raw_str: str) -> tuple[str, str, str]:
    """Split raw XML text into `(prolog_and_ws, root_open_tag, remainder)` quote-safely."""
    pos = 0
    n = len(raw_str)
    while pos < n:
        while pos < n and raw_str[pos] in "\r\n \t\ufeff":
            pos += 1
        if raw_str.startswith("<?", pos):
            end_pi = raw_str.find("?>", pos + 2)
            if end_pi == -1:
                break
            pos = end_pi + 2
            continue
        if raw_str.startswith("<!--", pos):
            end_cm = raw_str.find("-->", pos + 4)
            if end_cm == -1:
                break
            pos = end_cm + 3
            continue
        if raw_str.startswith("<!", pos):
            pos = _find_tag_end_quote_safe(raw_str, pos)
            continue
        break

    prolog = raw_str[:pos]
    body = raw_str[pos:]
    if not body.startswith("<"):
        return prolog, "", body
    root_end = _find_tag_end_quote_safe(body, 0)
    return prolog, body[:root_end], body[root_end:]


def register_document_namespaces(buffer: bytes) -> None:
    """Dynamically register ALL xmlns declarations found in an XML buffer.

    Registers inner-element prefixes first, then root default xmlns (only if declared
    on the root tag), and root prefixed xmlns declarations last so a child default
    `xmlns="..."` never clobbers a prefixed root element (e.g., `<c:chartSpace>`).
    """
    raw = (
        buffer.decode("utf-8", errors="replace")
        if isinstance(buffer, bytes)
        else buffer
    )
    _, root_open, inner = _split_xml_decl_and_root_open(raw)

    for m in _XML_NS_DECL_RE.finditer(inner):
        prefix = m.group(1)
        uri = m.group(2) if m.group(2) is not None else m.group(3)
        if prefix:
            try:
                ET.register_namespace(prefix, uri)
            except ValueError:
                pass

    root_decls = [
        (m.group(1) or "", m.group(2) if m.group(2) is not None else m.group(3))
        for m in _XML_NS_DECL_RE.finditer(root_open)
    ]
    for prefix, uri in root_decls:
        if prefix == "":
            try:
                ET.register_namespace("", uri)
            except ValueError:
                pass
    for prefix, uri in root_decls:
        if prefix != "":
            try:
                ET.register_namespace(prefix, uri)
            except ValueError:
                pass


# Register known namespaces on import
register_namespaces()


def _first_t_node(elem: ET.Element, t_tag: str) -> ET.Element | None:
    """Return direct or nested <t> element (supporting <w:hyperlink><w:r><w:t>)."""
    direct = elem.find(t_tag)
    return direct if direct is not None else elem.find(f".//{t_tag}")


def _make_run_with_text(
    text: str,
    rpr_source: ET.Element | None,
    namespace_prefix: str,
) -> ET.Element:
    """Construct an OOXML <r> (or cloned <w:hyperlink>) element from rpr_source."""
    if (
        rpr_source is not None
        and namespace_prefix == "w"
        and _local_name(rpr_source.tag) == "hyperlink"
    ):
        hl_el = ET.Element(rpr_source.tag, dict(rpr_source.attrib))
        inner_r = rpr_source.find("w:r", NS)
        hl_el.append(_make_run_with_text(text, inner_r, namespace_prefix))
        return hl_el

    nr = ET.Element(f"{{{NS[namespace_prefix]}}}r")
    if rpr_source is not None:
        rpr = (
            rpr_source
            if _local_name(rpr_source.tag) == "rPr"
            else rpr_source.find(f"{namespace_prefix}:rPr", NS)
        )
        if rpr is not None:
            nr.append(ET.fromstring(ET.tostring(rpr)))
    nt = ET.SubElement(nr, f"{{{NS[namespace_prefix]}}}t")
    if text != text.strip() or "  " in text:
        nt.set(_XML_SPACE_ATTR, "preserve")
    nt.text = text
    return nr


def deserialize_tags_to_xml(
    translated_text: str,
    original_runs: list[ET.Element],
    namespace_prefix: str,
    default_run: ET.Element | None = None,
) -> list[ET.Element]:
    """Convert <tagX> string back to valid OOXML run/hyperlink elements."""
    source_map: dict[str, ET.Element] = {}
    fallback_r = (
        default_run
        if default_run is not None
        else (
            original_runs[0]
            if original_runs
            else ET.Element(f"{{{NS[namespace_prefix]}}}r")
        )
    )

    for idx, r in enumerate(original_runs):
        source_map[str(idx + 1)] = r

    new_runs = []
    parts = re.split(r"(</?tag\d+>)", translated_text)

    current_tag = None
    buffer = ""

    for part in parts:
        if part.startswith("<tag"):
            current_tag = part[4:-1]
        elif part.startswith("</tag"):
            if buffer:
                src_el = source_map.get(current_tag, fallback_r)
                new_runs.append(_make_run_with_text(buffer, src_el, namespace_prefix))
                buffer = ""
            current_tag = None
        else:
            if current_tag:
                buffer += part
            elif part:
                new_runs.append(_make_run_with_text(part, fallback_r, namespace_prefix))

    return new_runs


def _find_sentence_end_positions(
    runs: list[ET.Element],
    t_tag: str,
) -> list[tuple[int, int]]:
    """Locate (run_idx, char_idx) of sentence-ending punctuation across runs.

    Ignores decimal/thousand separators (e.g. '10.000', 'v1.2') by requiring
    whitespace or end-of-paragraph immediately after the punctuation mark, and
    never slices inside repeated punctuation runs such as ellipses ('...').
    """
    texts = [
        (tn.text or "") if (tn := _first_t_node(r, t_tag)) is not None else ""
        for r in runs
    ]
    positions: list[tuple[int, int]] = []

    def _first_nonspace_after(sr: int, sc: int) -> str:
        for ch_after in texts[sr][sc + 1 :]:
            if not ch_after.isspace():
                return ch_after
        for nr in range(sr + 1, len(texts)):
            for ch_after in texts[nr]:
                if not ch_after.isspace():
                    return ch_after
        return ""

    for r_idx, txt in enumerate(texts):
        for c_idx, ch in enumerate(txt):
            if ch not in ".!?。！？।":
                continue
            prev_ch = ""
            if c_idx > 0:
                prev_ch = txt[c_idx - 1]
            else:
                for pr_idx in range(r_idx - 1, -1, -1):
                    if texts[pr_idx]:
                        prev_ch = texts[pr_idx][-1]
                        break
            # Peek at the next character across run boundaries
            next_ch = ""
            if c_idx + 1 < len(txt):
                next_ch = txt[c_idx + 1]
            else:
                for nr_idx in range(r_idx + 1, len(texts)):
                    if texts[nr_idx]:
                        next_ch = texts[nr_idx][0]
                        break
            # Never split inside repeated punctuation runs such as ellipses ('...')
            if next_ch and next_ch == ch:
                continue
            if prev_ch == ch:
                if ch == ".":
                    after_ns = _first_nonspace_after(r_idx, c_idx)
                    if after_ns and after_ns.islower():
                        continue
                if next_ch == "" or next_ch.isspace() or ch in "。！？।":
                    positions.append((r_idx, c_idx + 1))
                continue
            if next_ch == "" or next_ch.isspace() or ch in "。！？।":
                positions.append((r_idx, c_idx))

    return positions


def _splice_footnotes_into_runs(
    runs: list[ET.Element],
    footnote_clusters: tuple[FootnoteCluster, ...],
    ns_key: str,
    t_tag: str,
) -> list[ET.Element]:
    """Re-anchor footnote run clusters at their corresponding chunk/paragraph sentences."""
    if not footnote_clusters:
        return runs
    if not runs:
        return [r for fc in footnote_clusters for r in fc.runs]

    sent_positions = _find_sentence_end_positions(runs, t_tag)
    if not sent_positions:
        return list(runs) + [r for fc in footnote_clusters for r in fc.runs]

    texts = [
        (tn.text or "") if (tn := _first_t_node(r, t_tag)) is not None else ""
        for r in runs
    ]
    prefix_lens: list[int] = []
    acc = 0
    for txt in texts:
        prefix_lens.append(acc)
        acc += len(txt)
    total_chars = max(1, acc)
    sent_ratios = [
        (prefix_lens[r_i] + c_i + 1) / total_chars
        for r_i, c_i in sent_positions
    ]

    # Map target position index → list of footnote runs to insert right before punctuation
    by_pos: dict[int, list[ET.Element]] = {}
    for fc in footnote_clusters:
        if fc.chunk_sentence_total > 0:
            if fc.chunk_sentence_index_1based >= fc.chunk_sentence_total:
                pos_idx = len(sent_positions) - 1
            elif len(sent_positions) == fc.chunk_sentence_total:
                pos_idx = min(max(1, fc.chunk_sentence_index_1based), len(sent_positions)) - 1
            elif len(sent_positions) == 1:
                pos_idx = 0
            else:
                # Interior sentence inside a chunk whose sentence count changed during translation:
                # pick the interior translated sentence boundary closest to the source char ratio.
                pos_idx = min(
                    range(len(sent_positions) - 1),
                    key=lambda j: abs(sent_ratios[j] - fc.chunk_char_ratio),
                )
        else:
            pos_idx = min(max(1, fc.sentence_index_1based), len(sent_positions)) - 1
        by_pos.setdefault(pos_idx, []).extend(fc.runs)

    out_runs = list(runs)
    # Process in reverse sentence order so earlier indices remain valid
    for pos_idx in sorted(by_pos.keys(), reverse=True):
        r_idx, c_idx = sent_positions[pos_idx]
        target_r = out_runs[r_idx]
        t_node = _first_t_node(target_r, t_tag)
        txt = (t_node.text or "") if t_node is not None else ""
        left_txt = txt[:c_idx]
        right_txt = txt[c_idx:]

        replacement: list[ET.Element] = []
        if left_txt:
            replacement.append(_make_run_with_text(left_txt, target_r, ns_key))
        replacement.extend(by_pos[pos_idx])
        if right_txt:
            replacement.append(_make_run_with_text(right_txt, target_r, ns_key))

        out_runs[r_idx : r_idx + 1] = replacement

    return out_runs


def _ensure_sentence_spacing(runs: list[ET.Element], t_tag: str) -> None:
    """Fix missing spaces after sentence-ending punctuation inside and across runs."""
    for r in runs:
        t_node = _first_t_node(r, t_tag)
        if t_node is not None and t_node.text:
            fixed = _MISSING_SENT_SPACE_RE.sub(r"\1 \2", t_node.text)
            if fixed != t_node.text:
                t_node.text = fixed
                if fixed != fixed.strip() or "  " in fixed:
                    t_node.set(_XML_SPACE_ATTR, "preserve")

    for i in range(len(runs) - 1):
        t_left = _first_t_node(runs[i], t_tag)
        t_right = _first_t_node(runs[i + 1], t_tag)
        if t_left is None or t_right is None:
            continue
        lt = t_left.text or ""
        rt = t_right.text or ""
        if lt and rt and lt[-1] in ".!?" and _MISSING_SENT_SPACE_RE.search(lt[-3:] + rt[:2]):
            t_left.text = lt + " "
            t_left.set(_XML_SPACE_ATTR, "preserve")
        elif lt.strip() and rt and _LEADING_PUNCT_UPPER_RE.match(rt):
            fixed_rt = _LEADING_PUNCT_UPPER_RE.sub(r"\1 \2", rt, count=1)
            t_right.text = fixed_rt
            if fixed_rt != fixed_rt.strip() or "  " in fixed_rt:
                t_right.set(_XML_SPACE_ATTR, "preserve")


def _replace_docx_paragraph_with_plan(
    p: ET.Element,
    tmap: dict[str, str],
    t_tag: str,
    strip_phonetic_fn=None,
    allowed_child_ids: set[int] | None = None,
) -> bool:
    """Attempt DOCX paragraph replacement using coalesced + balanced-chunk plan."""
    from ._common import replace_in_text
    from infitrans.config import settings

    plan = build_docx_paragraph_plan(
        p,
        max_inline_tags=settings.MAX_INLINE_TAGS,
        max_seg_chars=settings.MAX_SEGMENT_CHARS,
        allowed_child_ids=allowed_child_ids,
    )
    if not plan.chunks or not plan.content_runs:
        return False

    chunk_runs_list: list[list[ET.Element]] = []
    any_translated = False

    for chunk in plan.chunks:
        trans = replace_in_text(chunk.text, tmap)
        if not trans and chunk.tagged_runs:
            plain_chunk = re.sub(r"</?tag\d+>", "", chunk.text)
            plain_trans = replace_in_text(plain_chunk, tmap)
            if plain_trans:
                any_translated = True
                chunk_runs_list.append(
                    [_make_run_with_text(plain_trans, chunk.default_run, "w")]
                )
                continue
        if trans:
            any_translated = True
            if chunk.tagged_runs:
                c_runs = deserialize_tags_to_xml(
                    trans,
                    list(chunk.tagged_runs),
                    "w",
                    default_run=chunk.default_run,
                )
            else:
                c_runs = [_make_run_with_text(trans, chunk.default_run, "w")]
            chunk_runs_list.append(c_runs)
        else:
            # Keep untranslated chunk text intact if other chunks in paragraph matched
            if chunk.tagged_runs:
                chunk_runs_list.append(
                    deserialize_tags_to_xml(
                        chunk.text,
                        list(chunk.tagged_runs),
                        "w",
                        default_run=chunk.default_run,
                    )
                )
            else:
                chunk_runs_list.append(
                    [_make_run_with_text(chunk.text, chunk.default_run, "w")]
                )

    if not any_translated:
        return False

    by_chunk: dict[int, list[FootnoteCluster]] = {}
    overflow_fcs: list[FootnoteCluster] = []
    footnote_run_ids = {id(r) for fc in plan.footnote_clusters for r in fc.runs}
    for fc in plan.footnote_clusters:
        if 0 <= fc.chunk_index < len(chunk_runs_list):
            by_chunk.setdefault(fc.chunk_index, []).append(fc)
        else:
            overflow_fcs.append(fc)

    for ci, c_runs in enumerate(chunk_runs_list):
        if not c_runs:
            continue
        _ensure_sentence_spacing(c_runs, t_tag)
        _fix_run_boundaries(c_runs, t_tag)
        if by_chunk.get(ci):
            chunk_runs_list[ci] = _splice_footnotes_into_runs(
                c_runs,
                tuple(by_chunk[ci]),
                "w",
                t_tag,
            )

    # Join chunk run lists with a space between chunks when neither boundary has whitespace
    merged_new_runs: list[ET.Element] = []
    for c_runs in chunk_runs_list:
        if not c_runs:
            continue
        if merged_new_runs:
            prev_r = merged_new_runs[-1]
            curr_r = c_runs[0]
            prev_t = _first_t_node(prev_r, t_tag)
            curr_t = _first_t_node(curr_r, t_tag)
            pt = (prev_t.text or "") if prev_t is not None else ""
            ct = (curr_t.text or "") if curr_t is not None else ""
            if curr_t is not None and ct and not ct[0].isspace():
                if prev_t is None and id(prev_r) in footnote_run_ids:
                    curr_t.text = " " + ct
                    curr_t.set(_XML_SPACE_ATTR, "preserve")
                elif pt and not pt[-1].isspace():
                    if id(prev_r) in footnote_run_ids:
                        curr_t.text = " " + ct
                        curr_t.set(_XML_SPACE_ATTR, "preserve")
                    else:
                        prev_t.text = pt + " "
                        prev_t.set(_XML_SPACE_ATTR, "preserve")
        merged_new_runs.extend(c_runs)

    if overflow_fcs:
        final_runs = _splice_footnotes_into_runs(
            merged_new_runs,
            tuple(overflow_fcs),
            "w",
            t_tag,
        )
    else:
        final_runs = merged_new_runs

    runs_to_remove = list(plan.content_runs) + [
        r for fc in plan.footnote_clusters for r in fc.runs
    ]
    p_children = list(p)
    insert_idx = len(p_children)
    for r in runs_to_remove:
        try:
            insert_idx = min(insert_idx, p_children.index(r))
        except ValueError:
            pass
    for r in runs_to_remove:
        try:
            p.remove(r)
        except ValueError:
            pass
    for i, nr in enumerate(final_runs):
        p.insert(insert_idx + i, nr)

    if strip_phonetic_fn:
        strip_phonetic_fn(p)
    return True


def is_pptx_icon_run(r_elem: ET.Element) -> bool:
    """Return True if a DrawingML <a:r> uses a symbol/ligature icon typeface."""
    from ..font_metrics import ICON_TYPEFACES

    rpr = r_elem.find("a:rPr", NS)
    if rpr is None:
        return False
    for tag in ("a:latin", "a:sym", "a:cs", "a:ea"):
        font_el = rpr.find(tag, NS)
        if font_el is not None:
            tf = (font_el.get("typeface") or "").strip().lower()
            if tf in ICON_TYPEFACES:
                return True
    rfonts = rpr.find("a:rFonts", NS)
    if rfonts is not None:
        for attr in ("ascii", "hAnsi", "cs", "eastAsia"):
            tf = (rfonts.get(attr) or "").strip().lower()
            if tf in ICON_TYPEFACES:
                return True
    return False


_DOCX_STOP_DESCEND_TAGS = frozenset(
    {"p", "tbl", "pPr", "del", "moveFrom", "sdtPr", "sdtEndPr", "txbxContent"}
)
_DOCX_INLINE_RUN_CONTAINERS = frozenset(
    {"ins", "sdtContent", "smartTag", "fldSimple", "customXml", "moveTo"}
)


def iter_own_paragraph_runs(p_el: ET.Element):
    """Yield `<w:r>` elements belonging to `p_el` (including inside hyperlink/ins/sdtContent),
    without descending into `<w:r>` drawings/textboxes or nested `<w:p>` / `<w:tbl>`.
    """
    stack = list(reversed(list(p_el)))
    while stack:
        el = stack.pop()
        lname = _local_name(el.tag)
        if lname == "r":
            yield el
            continue
        if lname in _DOCX_STOP_DESCEND_TAGS:
            continue
        if len(el):
            stack.extend(reversed(list(el)))


def _has_own_inline_text(el: ET.Element) -> bool:
    """Return True when an inline wrapper contains at least one non-empty `<w:t>`."""
    w_t = f"{{{NS['w']}}}t"
    return any(
        bool(t_el.text)
        for r in iter_own_paragraph_runs(el)
        for t_el in r.findall(w_t)
    )


def _yield_container_run_spans(container: ET.Element):
    """Yield `(container_el, allowed_child_ids)` slices in exact document order."""
    w_r = f"{{{NS['w']}}}r"
    w_hl = f"{{{NS['w']}}}hyperlink"
    children = list(container)
    has_inline_wrapper = any(
        (_local_name(ch.tag) in _DOCX_INLINE_RUN_CONTAINERS or _local_name(ch.tag) == "sdt")
        and _has_own_inline_text(ch)
        for ch in children
    )
    if not has_inline_wrapper:
        yield (container, None)
        return

    cur_ids: set[int] = set()
    for ch in children:
        cln = _local_name(ch.tag)
        if ch.tag in (w_r, w_hl):
            cur_ids.add(id(ch))
        elif (cln in _DOCX_INLINE_RUN_CONTAINERS or cln == "sdt") and _has_own_inline_text(ch):
            if cur_ids:
                yield (container, cur_ids)
                cur_ids = set()
            if cln == "sdt":
                for sub in ch:
                    if _local_name(sub.tag) == "sdtContent":
                        yield from _yield_container_run_spans(sub)
            else:
                yield from _yield_container_run_spans(ch)
    if cur_ids:
        yield (container, cur_ids)


def iter_docx_run_spans(root: ET.Element) -> list[tuple[ET.Element, set[int] | None]]:
    """Return `(container_el, allowed_child_ids)` spans across all `<w:p>` elements in `root`."""
    spans: list[tuple[ET.Element, set[int] | None]] = []
    for p_el in [el for el in root.iter() if _local_name(el.tag) == "p"]:
        spans.extend(_yield_container_run_spans(p_el))
    return spans


def iter_docx_run_containers(root: ET.Element):
    """Yield `<w:p>` and inline run-wrapper elements (`<w:ins>`, inline `<w:sdtContent>`, etc.)."""
    w_r = f"{{{NS['w']}}}r"
    w_hl = f"{{{NS['w']}}}hyperlink"
    for el in root.iter():
        lname = _local_name(el.tag)
        if lname == "p":
            yield el
        elif lname in _DOCX_INLINE_RUN_CONTAINERS:
            if any(ch.tag in (w_r, w_hl) for ch in el):
                yield el


def replace_paragraph_runs(
    root: ET.Element,
    tmap: dict[str, str],
    para_tag: str,
    r_tag: str,
    t_tag: str,
    ns_key: str,
    strip_phonetic_fn=None,
) -> int:
    """Replace translated text in OOXML paragraph runs."""
    from ._common import replace_in_text

    replaced = 0
    span_items = (
        iter_docx_run_spans(root)
        if ns_key == "w"
        else [(p_el, None) for p_el in root.iter(para_tag)]
    )

    for p, allowed_ids in span_items:
        # Primary DOCX path: semantic run coalescing + hyperlinks + balanced tag chunking + footnote anchoring
        if ns_key == "w" and _replace_docx_paragraph_with_plan(
            p,
            tmap,
            t_tag,
            strip_phonetic_fn=strip_phonetic_fn,
            allowed_child_ids=allowed_ids,
        ):
            replaced += 1
            continue

        runs = (
            [ch for ch in p if ch.tag == r_tag and id(ch) in allowed_ids]
            if allowed_ids is not None
            else p.findall(r_tag)
        )
        if not runs:
            if allowed_ids is not None:
                continue
            t_node = p.find(t_tag)
            if t_node is not None and t_node.text:
                text = t_node.text.strip()
                trans = replace_in_text(text, tmap)
                if trans:
                    t_node.text = trans
                    if strip_phonetic_fn:
                        strip_phonetic_fn(p)
                    replaced += 1
            continue

        # Generic / fallback OOXML path (PPTX, XLSX drawings, or pre-tagged synthetic segments)
        agg_runs = []
        agg_run_elements = []
        tag_idx = 1
        for r in runs:
            if ns_key == "a" and is_pptx_icon_run(r):
                continue
            t_node = r.find(t_tag)
            if t_node is not None and t_node.text:
                rpr = r.find(f"{ns_key}:rPr", NS)
                if rpr is not None or _CITATION_PAT.match(t_node.text.strip()):
                    agg_runs.append(f"<tag{tag_idx}>{t_node.text}</tag{tag_idx}>")
                    tag_idx += 1
                else:
                    agg_runs.append(t_node.text)
                agg_run_elements.append(r)

        full_text = "".join(agg_runs).strip()
        if not full_text:
            continue

        trans = replace_in_text(full_text, tmap)
        if not trans:
            plain = re.sub(r"</?tag\d+>", "", full_text)
            trans = replace_in_text(plain, tmap)
            if trans:
                nr = _make_run_with_text(
                    trans,
                    agg_run_elements[0] if agg_run_elements else None,
                    ns_key,
                )
                _ensure_sentence_spacing([nr], t_tag)
                p_children = list(p)
                insert_idx = len(p_children)
                for r in agg_run_elements:
                    try:
                        insert_idx = min(insert_idx, p_children.index(r))
                    except ValueError:
                        pass
                for r in agg_run_elements:
                    p.remove(r)
                p.insert(insert_idx, nr)
                if strip_phonetic_fn:
                    strip_phonetic_fn(p)
                replaced += 1
                continue

        if trans:
            new_runs = deserialize_tags_to_xml(trans, agg_run_elements, ns_key)
            _ensure_sentence_spacing(new_runs, t_tag)
            _fix_run_boundaries(new_runs, t_tag)
            p_children = list(p)
            insert_idx = len(p_children)
            for r in agg_run_elements:
                try:
                    insert_idx = min(insert_idx, p_children.index(r))
                except ValueError:
                    pass
            for r in agg_run_elements:
                p.remove(r)
            for i, nr in enumerate(new_runs):
                p.insert(insert_idx + i, nr)
            if strip_phonetic_fn:
                strip_phonetic_fn(p)
            replaced += 1

    return replaced


def _is_viet_char(ch: str) -> bool:
    """Check if a character is a Vietnamese alphabetic character (including diacritics)."""
    return bool(ch and ch.isalpha())


def _needs_space_between(left: str, right: str) -> bool:
    """Check if a space is needed between two adjacent run texts."""
    if not left or not right:
        return False
    # If either boundary already has whitespace, no space is missing
    if left[-1].isspace() or right[0].isspace():
        return False
    return left[-1].isalpha() and right[0].isalpha()


def _fix_run_boundaries(runs: list[ET.Element], t_tag: str) -> None:
    """Fix missing or duplicate spaces at word boundaries between adjacent OOXML runs."""
    for i in range(len(runs) - 1):
        t_left = _first_t_node(runs[i], t_tag)
        t_right = _first_t_node(runs[i + 1], t_tag)
        if t_left is None or t_right is None:
            continue
        left_text = t_left.text or ""
        right_text = t_right.text or ""

        # Deduplicate double boundary spaces (e.g. 'canh tác ' + ' và giống')
        if left_text.endswith(" ") and right_text.startswith(" "):
            trimmed = right_text.lstrip(" ")
            t_right.text = trimmed
            if trimmed == trimmed.strip() and "  " not in trimmed:
                t_right.attrib.pop(_XML_SPACE_ATTR, None)
            continue

        if (
            _CITATION_PAT.match(left_text.strip())
            and right_text
            and not right_text[0].isspace()
            and right_text[0].isalpha()
            and not _SPACELESS_SCRIPT_RE.match(right_text[0])
        ):
            t_right.text = " " + right_text
            t_right.set(_XML_SPACE_ATTR, "preserve")
            continue

        if _needs_space_between(left_text, right_text):
            t_left.text = left_text + " "
            t_left.set(_XML_SPACE_ATTR, "preserve")


def preserve_xml_declaration(
    modified_root: ET.Element, original_buffer: bytes
) -> bytes:
    """Serialize modified XML preserving original declaration AND root element tag.

    ET.tostring() strips xmlns declarations not used by child element tags,
    including prefixes referenced only inside `mc:Ignorable="..."` attribute
    values (ECMA-376 Part 3 §10.1.1). Office apps reject any XML part whose
    `mc:Ignorable` prefixes are unbound.
    """
    raw = (
        original_buffer
        if isinstance(original_buffer, bytes)
        else original_buffer.encode("utf-8")
    )
    raw_str = raw.decode("utf-8")

    orig_decl, orig_root_open, _ = _split_xml_decl_and_root_open(raw_str)
    et_xml = ET.tostring(modified_root, encoding="unicode", xml_declaration=False)
    if not orig_root_open:
        return (orig_decl + et_xml).replace(" />", "/>").encode("utf-8")

    et_root_end = _find_tag_end_quote_safe(et_xml, 0)
    et_root_open = et_xml[:et_root_end]
    et_inner = et_xml[et_root_end:]

    orig_bound_keys = {
        m.group(1) or "" for m in _XML_NS_DECL_RE.finditer(orig_root_open)
    }
    raw_prefix_map: dict[str, str] = {}
    for m in _XML_NS_DECL_RE.finditer(raw_str):
        pfx = m.group(1)
        uri = m.group(2) if m.group(2) is not None else m.group(3)
        if pfx and pfx not in raw_prefix_map:
            raw_prefix_map[pfx] = uri
    for pfx, uri in NS.items():
        if pfx not in raw_prefix_map:
            raw_prefix_map[pfx] = uri

    missing_decls: list[str] = []
    for m in _XML_NS_DECL_RE.finditer(et_root_open):
        key = m.group(1) or ""
        uri = m.group(2) if m.group(2) is not None else m.group(3)
        if key not in orig_bound_keys:
            decl = f'xmlns="{uri}"' if key == "" else f'xmlns:{key}="{uri}"'
            missing_decls.append(decl)
            orig_bound_keys.add(key)

    combined_scan = orig_root_open + et_inner
    for m in _MC_IGNORABLE_ATTR_RE.finditer(combined_scan):
        val = m.group(1) if m.group(1) is not None else m.group(2)
        for tok in val.split():
            if tok not in orig_bound_keys:
                uri = raw_prefix_map.get(tok)
                if uri:
                    missing_decls.append(f'xmlns:{tok}="{uri}"')
                    orig_bound_keys.add(tok)

    orig_self_closing = orig_root_open.rstrip().endswith("/>")
    et_self_closing = et_inner == ""
    core_open = orig_root_open[:-2] if orig_self_closing else orig_root_open[:-1]
    if missing_decls:
        core_open = core_open + " " + " ".join(missing_decls)

    if et_self_closing:
        final_root_open = core_open + "/>"
    else:
        final_root_open = core_open + ">"
        orig_tag_m = re.match(r"^<\s*([^\s/>]+)", orig_root_open)
        et_close_m = re.search(r"</\s*([^\s>]+)\s*>\s*$", et_inner)
        if (
            orig_tag_m
            and et_close_m
            and orig_tag_m.group(1) != et_close_m.group(1)
        ):
            et_inner = (
                et_inner[: et_close_m.start()]
                + f"</{orig_tag_m.group(1)}>"
                + et_inner[et_close_m.end() :]
            )

    result = (orig_decl + final_root_open + et_inner).replace(" />", "/>")
    return result.encode("utf-8")


_CJK_TARGET_LANGS = frozenset({"ja", "zh", "zh-tw", "ko"})
_CJK_DETECT_RE = re.compile(
    r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uff66-\uff9f\uac00-\ud7af\u1100-\u11ff\u3130-\u318f]"
)
_HANGUL_DETECT_RE = re.compile(r"[\uac00-\ud7af\u1100-\u11ff\u3130-\u318f]")

_DC_NS = "http://purl.org/dc/elements/1.1/"
_CP_NS = "http://schemas.openxmlformats.org/package/2006/metadata/core-properties"
_EP_NS = "http://schemas.openxmlformats.org/officeDocument/2006/extended-properties"
_VT_NS = "http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes"

_CORE_TRANSLATABLE_TAGS = (
    f"{{{_DC_NS}}}title",
    f"{{{_DC_NS}}}subject",
    f"{{{_DC_NS}}}description",
    f"{{{_CP_NS}}}keywords",
    f"{{{_CP_NS}}}category",
)

_APP_HEADING_JP_TO_EN: dict[str, str] = {
    "ワークシート": "Worksheets",
    "名前付き一覧": "Named Ranges",
    "グラフ": "Charts",
    "スライドのタイトル": "Slide Titles",
    "テーマ": "Theme",
    "フォントの使用": "Fonts Used",
    "埋め込みオブジェクト": "Embedded Objects",
}


def resolve_effective_target_lang(
    target_lang: str | None,
    raw_tmap: dict[str, str],
    default_lang: str | None = None,
) -> str:
    """Resolve effective target language code for OOXML font/metadata hygiene."""
    if target_lang:
        return target_lang
    from infitrans.config import settings

    eff = default_lang or getattr(settings, "TARGET_LANG", "vi")
    if eff not in _CJK_TARGET_LANGS and raw_tmap:
        joined_dst = "".join(raw_tmap.values())
        cjk_total = len(_CJK_DETECT_RE.findall(joined_dst))
        latin_total = sum(
            1 for ch in joined_dst if ch.isalpha() and ord(ch) < 0x1100
        )
        if cjk_total >= 4 and cjk_total > latin_total * 2:
            hangul_total = len(_HANGUL_DETECT_RE.findall(joined_dst))
            return "ko" if hangul_total * 2 > cjk_total else "zh"
    return eff


def _format_sheet_ref_prefix(sheet_name: str) -> str:
    """Quote an Excel sheet name for `<sheet>!<range>` syntax when required."""
    if not sheet_name:
        return sheet_name
    needs_quote = sheet_name[0].isdigit() or any(
        c.isspace() or not (c.isalnum() or c in "_.") for c in sheet_name
    )
    if needs_quote:
        escaped = sheet_name.replace("'", "''")
        return f"'{escaped}'"
    return sheet_name


def patch_docprops_core_xml(
    buffer: bytes,
    tmap: dict[str, str],
) -> tuple[bytes, int]:
    """Translate dc:title/subject/description and cp:keywords/category in docProps/core.xml."""
    if not tmap:
        return buffer, 0
    from infitrans.utils.safe_xml import safe_fromstring
    from ._common import replace_in_text

    changed = 0
    try:
        register_document_namespaces(buffer)
        root = safe_fromstring(buffer, "docProps/core.xml")
        for tag in _CORE_TRANSLATABLE_TAGS:
            el = root.find(tag)
            if el is not None and el.text and el.text.strip():
                trans = replace_in_text(el.text.strip(), tmap)
                if trans and trans != el.text:
                    el.text = trans
                    changed += 1
        if changed > 0:
            return preserve_xml_declaration(root, buffer), changed
    except Exception as exc:
        logger.debug("Skipping docProps/core.xml patch: %s", exc)
    finally:
        ET.register_namespace("", NS["main"])
    return buffer, 0


def patch_docprops_app_xml(
    buffer: bytes,
    tmap: dict[str, str],
    sheet_name_map: dict[str, str] | None = None,
    target_lang: str | None = None,
) -> tuple[bytes, int]:
    """Update HeadingPairs and TitlesOfParts 1-to-1 in docProps/app.xml preserving vector invariants."""
    from infitrans.utils.safe_xml import safe_fromstring
    from ..font_metrics import resolve_jp_font
    from ._common import replace_in_text

    is_cjk_target = (target_lang or "vi") in _CJK_TARGET_LANGS
    changed = 0
    try:
        register_document_namespaces(buffer)
        root = safe_fromstring(buffer, "docProps/app.xml")

        heading_pairs = root.find(f"{{{_EP_NS}}}HeadingPairs")
        if heading_pairs is not None and not is_cjk_target:
            for lp in heading_pairs.iter(f"{{{_VT_NS}}}lpstr"):
                if lp.text and lp.text in _APP_HEADING_JP_TO_EN:
                    lp.text = _APP_HEADING_JP_TO_EN[lp.text]
                    changed += 1

        titles_of_parts = root.find(f"{{{_EP_NS}}}TitlesOfParts")
        if titles_of_parts is not None:
            for lp in titles_of_parts.iter(f"{{{_VT_NS}}}lpstr"):
                raw_val = lp.text or ""
                if not raw_val:
                    continue
                if sheet_name_map:
                    direct = sheet_name_map.get(raw_val) or sheet_name_map.get(
                        raw_val.strip()
                    )
                    if direct and direct != raw_val:
                        lp.text = direct
                        changed += 1
                        continue
                    if "!" in raw_val:
                        prefix, _, rest = raw_val.rpartition("!")
                        unquoted = (
                            prefix[1:-1].replace("''", "'")
                            if len(prefix) >= 2
                            and prefix.startswith("'")
                            and prefix.endswith("'")
                            else prefix
                        )
                        mapped_sheet = sheet_name_map.get(
                            unquoted
                        ) or sheet_name_map.get(unquoted.strip())
                        if mapped_sheet:
                            new_ref = f"{_format_sheet_ref_prefix(mapped_sheet)}!{rest}"
                            if new_ref != raw_val:
                                lp.text = new_ref
                                changed += 1
                                continue
                if not is_cjk_target:
                    mapped_font = resolve_jp_font(raw_val)
                    if mapped_font and mapped_font != raw_val:
                        lp.text = mapped_font
                        changed += 1
                        continue
                if tmap:
                    trans = replace_in_text(raw_val.strip(), tmap)
                    if not trans:
                        plain_tmap = {
                            re.sub(r"</?tag\d+>", "", k).strip(): re.sub(
                                r"</?tag\d+>", "", v
                            ).strip()
                            for k, v in tmap.items()
                            if "<tag" in k
                        }
                        if plain_tmap:
                            trans = replace_in_text(raw_val.strip(), plain_tmap)
                    if trans and trans != raw_val:
                        lp.text = trans
                        changed += 1

        if changed > 0:
            return preserve_xml_declaration(root, buffer), changed
    except Exception as exc:
        logger.debug("Skipping docProps/app.xml patch: %s", exc)
    finally:
        ET.register_namespace("", NS["main"])
    return buffer, 0


def patch_docprops_entry(
    filename: str,
    buffer: bytes,
    tmap: dict[str, str],
    sheet_name_map: dict[str, str] | None = None,
    target_lang: str | None = None,
) -> tuple[bytes, int]:
    """Patch a single ZIP entry if it is docProps/core.xml or docProps/app.xml."""
    if filename == "docProps/core.xml":
        return patch_docprops_core_xml(buffer, tmap)
    if filename == "docProps/app.xml":
        return patch_docprops_app_xml(
            buffer, tmap, sheet_name_map=sheet_name_map, target_lang=target_lang
        )
    return buffer, 0


def patch_docprops_core_and_app(
    entries: list[tuple],
    tmap: dict[str, str],
    sheet_name_map: dict[str, str] | None = None,
    target_lang: str | None = None,
) -> tuple[list[tuple], int]:
    """Patch docProps/core.xml and docProps/app.xml across buffered (ZipInfo, bytes) entries."""
    total_changed = 0
    out_entries: list[tuple] = []
    for item, buf in entries:
        fn = item.filename if hasattr(item, "filename") else str(item)
        new_buf, cnt = patch_docprops_entry(
            fn, buf, tmap, sheet_name_map=sheet_name_map, target_lang=target_lang
        )
        total_changed += cnt
        out_entries.append((item, new_buf))
    return out_entries, total_changed


_AMP_SENTINEL = "\ue000"
_HF_CTRL_RE = re.compile(
    r'(&"[^"]*"|&\[[^\]]+\]|&K(?:[0-9A-Fa-f]{6}|\d{2}[+-]\d{3})'
    r"|&[PN][+-]\d+|&\d{1,3}[ ]?|&[LCRPNDTFAZGUESXYBIHO]|_x[0-9A-Fa-f]{4}_|\r?\n)"
)
HF_VERSION_RE = re.compile(r"^(?:v|ver\.?)\s*\d+(?:\.\d+)*$", re.IGNORECASE)


def parse_dv_list_literal(formula_text: str | None) -> list[str] | None:
    """Parse an inline Excel dataValidation list literal `\"A,B,C\"`.

    Returns None if `formula_text` is empty, a cell/range/definedName reference,
    or a compound formula expression containing unescaped quotes.
    """
    if not formula_text:
        return None
    stripped = formula_text.strip()
    if len(stripped) < 2 or not (
        stripped.startswith('"') and stripped.endswith('"')
    ):
        return None
    inner = stripped[1:-1]
    i = 0
    n = len(inner)
    while i < n:
        if inner[i] == '"':
            if i + 1 < n and inner[i + 1] == '"':
                i += 2
                continue
            return None
        i += 1
    return inner.replace('""', '"').split(",")


_DV_DEFINED_NAME_RE = re.compile(r"^_InfiTrans_DV_(\d+)$")
_DV_RANGE_FORMULA_RE = re.compile(
    r"^=?(?:'_InfiTrans_DV'|_InfiTrans_DV)!\$([A-Z]+)\$(\d+)(?::\$([A-Z]+)\$(\d+))?$"
)
_CELL_REF_SPLIT_RE = re.compile(r"^([A-Z]+)(\d+)$")


def _idx_to_excel_col_letters(col_1based: int) -> str:
    letters: list[str] = []
    n = col_1based
    while n > 0:
        n, rem = divmod(n - 1, 26)
        letters.append(chr(ord("A") + rem))
    return "".join(reversed(letters))


def read_xlsx_dv_spills(zin) -> list[tuple[str, list[str]]]:
    """Read existing `_InfiTrans_DV_<N>` dropdown lists from `_InfiTrans_DV` worksheet."""
    import posixpath
    from infitrans.utils.safe_xml import safe_fromstring, safe_read_zip_member

    names = set(zin.namelist())
    if "xl/workbook.xml" not in names or "xl/_rels/workbook.xml.rels" not in names:
        return []

    try:
        wb_root = safe_fromstring(
            safe_read_zip_member(zin, "xl/workbook.xml"), "xl/workbook.xml"
        )
        rels_root = safe_fromstring(
            safe_read_zip_member(zin, "xl/_rels/workbook.xml.rels"),
            "xl/_rels/workbook.xml.rels",
        )
    except Exception:
        return []

    main_ns = f"{{{NS['main']}}}"
    r_id_attr = f"{{{NS['r']}}}id"
    dv_rid: str | None = None
    for sh in wb_root.iter(f"{main_ns}sheet"):
        if sh.get("name") == "_InfiTrans_DV":
            dv_rid = sh.get(r_id_attr) or sh.get("id")
            break
    if not dv_rid:
        return []

    ws_path: str | None = None
    for rel in rels_root:
        if rel.get("Id") == dv_rid:
            tgt = (rel.get("Target") or "").strip()
            if tgt:
                ws_path = (
                    tgt.lstrip("/")
                    if tgt.startswith("/")
                    else posixpath.normpath(posixpath.join("xl", tgt))
                )
            break
    if not ws_path or ws_path not in names:
        return []

    dn_specs: list[tuple[int, str, str, int, int]] = []
    for dn in wb_root.iter(f"{main_ns}definedName"):
        if dn.get("localSheetId") is not None:
            continue
        dn_name = (dn.get("name") or "").strip()
        m_name = _DV_DEFINED_NAME_RE.match(dn_name)
        if not m_name:
            continue
        m_rng = _DV_RANGE_FORMULA_RE.match((dn.text or "").strip())
        if not m_rng:
            continue
        col_a = m_rng.group(1)
        r_start = int(m_rng.group(2))
        col_b = m_rng.group(3) or col_a
        r_end = int(m_rng.group(4) or m_rng.group(2))
        if col_a != col_b or r_end < r_start:
            continue
        dn_specs.append((int(m_name.group(1)), dn_name, col_a, r_start, r_end))

    if not dn_specs:
        return []

    try:
        ws_root = safe_fromstring(safe_read_zip_member(zin, ws_path), ws_path)
    except Exception:
        return []

    sst: list[str] = []
    if "xl/sharedStrings.xml" in names and any(
        c.get("t") == "s" for c in ws_root.iter(f"{main_ns}c")
    ):
        try:
            sst_root = safe_fromstring(
                safe_read_zip_member(zin, "xl/sharedStrings.xml"),
                "xl/sharedStrings.xml",
            )
            sst = [
                "".join(t.text or "" for t in si.iter(f"{main_ns}t"))
                for si in sst_root.findall(f"{main_ns}si")
            ]
        except Exception:
            sst = []

    cell_map: dict[tuple[str, int], str] = {}
    for row_idx_0, row_el in enumerate(ws_root.iter(f"{main_ns}row")):
        r_num = int(row_el.get("r") or (row_idx_0 + 1))
        for col_idx_0, c_el in enumerate(row_el.findall(f"{main_ns}c")):
            ref = (c_el.get("r") or "").strip()
            m_ref = _CELL_REF_SPLIT_RE.match(ref)
            if m_ref:
                c_letters, c_row = m_ref.group(1), int(m_ref.group(2))
            else:
                c_letters, c_row = _idx_to_excel_col_letters(col_idx_0 + 1), r_num
            ctype = c_el.get("t") or ""
            val = ""
            if ctype == "inlineStr":
                is_el = c_el.find(f"{main_ns}is")
                if is_el is not None:
                    val = "".join(t.text or "" for t in is_el.iter(f"{main_ns}t"))
            elif ctype == "s":
                v_el = c_el.find(f"{main_ns}v")
                if v_el is not None and v_el.text and v_el.text.strip().isdigit():
                    s_idx = int(v_el.text.strip())
                    if 0 <= s_idx < len(sst):
                        val = sst[s_idx]
            else:
                v_el = c_el.find(f"{main_ns}v")
                if v_el is not None and v_el.text is not None:
                    val = v_el.text
            cell_map[(c_letters, c_row)] = val

    dn_specs.sort(key=lambda item: (item[0], item[1]))
    out: list[tuple[str, list[str]]] = []
    for _, dn_name, col_a, r_start, r_end in dn_specs:
        items = [cell_map.get((col_a, r), "") for r in range(r_start, r_end + 1)]
        out.append((dn_name, items))
    return out


def tokenize_excel_header_footer(raw_text: str) -> list[tuple[bool, str]]:
    """Tokenize an Excel <headerFooter> string into `(is_control, text)` pairs."""
    if not raw_text:
        return []
    shielded = raw_text.replace("&&", _AMP_SENTINEL)
    parts = _HF_CTRL_RE.split(shielded)
    tokens: list[tuple[bool, str]] = []
    for idx, part in enumerate(parts):
        if not part:
            continue
        if idx % 2 == 1:
            tokens.append((True, part.replace(_AMP_SENTINEL, "&&")))
        else:
            tokens.append((False, part.replace(_AMP_SENTINEL, "&")))
    return tokens


_CHART_NS = "http://schemas.openxmlformats.org/drawingml/2006/chart"


def iter_chart_string_values(root: ET.Element):
    """Yield `(loc_suffix, v_elem)` for string `<c:v>` nodes inside ChartML (`tx`, `strLit`, `strCache`).

    Numeric `<c:numCache>` and `<c:numLit>` elements are strictly excluded.
    """
    c_ns = f"{{{_CHART_NS}}}"
    tx_tag = f"{c_ns}tx"
    v_tag = f"{c_ns}v"
    pt_tag = f"{c_ns}pt"
    str_containers = (f"{c_ns}strLit", f"{c_ns}strCache")

    for tx_idx, tx_el in enumerate(root.iter(tx_tag)):
        v_el = tx_el.find(v_tag)
        if v_el is not None:
            yield f"tx[{tx_idx}]:v", v_el

    for tag_idx, c_tag in enumerate(str_containers):
        short_name = "strLit" if tag_idx == 0 else "strCache"
        for sc_idx, sc_el in enumerate(root.iter(c_tag)):
            for pt_idx, pt_el in enumerate(sc_el.findall(pt_tag)):
                v_el = pt_el.find(v_tag)
                if v_el is not None:
                    yield f"{short_name}[{sc_idx}]:pt[{pt_idx}]", v_el


def replace_chart_string_values(root: ET.Element, tmap: dict[str, str]) -> int:
    """Translate string `<c:v>` labels inside ChartML (`tx`, `strLit`, `strCache`)."""
    if not tmap:
        return 0
    from ._common import replace_in_text

    changed = 0
    for _, v_el in iter_chart_string_values(root):
        raw_v = (v_el.text or "").strip()
        if not raw_v:
            continue
        trans = replace_in_text(raw_v, tmap)
        if trans and trans != v_el.text:
            v_el.text = trans
            changed += 1
    return changed
