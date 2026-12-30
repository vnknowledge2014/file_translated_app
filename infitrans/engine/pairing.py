"""Section-level SHA-256 hash pairing and incremental Markdown translation (Pure Functional Core).

Inspired by `deepseek-ai/deepseek-harness` (`README.i18n.yaml` and
`scripts/verify-translation-pairing.ts`), this module tracks structural
alignment and per-section content hashes between a source document and its
translated counterpart via an `.i18n.yaml` sidecar.

All data structures (`MarkdownSection`, `SectionPairEntry`, `PairingRecord`,
`PairingDiff`) are immutable (`@dataclass(frozen=True)`), and all parsers/differs
are pure, referentially transparent functions using `functools.reduce` and
comprehensions without in-place state mutation.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from functools import reduce
from typing import Any, NamedTuple

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_FENCE_CLOSE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})\s*$")


def _hash_text(text: str) -> str:
    """Return a 16-character SHA-256 hex digest of normalized section text (pure)."""
    normalized = text.replace("\r\n", "\n").strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class MarkdownSection:
    """An immutable heading-delimited section of a Markdown or plaintext document."""

    index: int
    level: int  # 0 for preamble before first heading, 1..6 for H1..H6
    heading: str
    raw_text: str
    content_hash: str


@dataclass(frozen=True)
class SectionPairEntry:
    """Immutable recorded hash pair for one aligned section in an `.i18n.yaml` sidecar."""

    index: int
    level: int
    source_heading: str
    target_heading: str
    source_hash: str
    target_hash: str


@dataclass(frozen=True)
class PairingRecord:
    """Immutable `.i18n.yaml` sidecar state for a source/target document pair."""

    version: int
    source: str
    target: str
    structure_signature: str
    sections: list[SectionPairEntry] = field(default_factory=list)


@dataclass(frozen=True)
class PairingDiff:
    """Immutable verification report comparing source, target, and `.i18n.yaml` sidecar."""

    passed: bool
    structure_match: bool
    source_signature: str
    target_signature: str
    unchanged_indices: list[int] = field(default_factory=list)
    modified_indices: list[int] = field(default_factory=list)
    target_drifted_indices: list[int] = field(default_factory=list)
    details: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "structure_match": self.structure_match,
            "source_signature": self.source_signature,
            "target_signature": self.target_signature,
            "unchanged_count": len(self.unchanged_indices),
            "modified_count": len(self.modified_indices),
            "target_drifted_count": len(self.target_drifted_indices),
            "unchanged_indices": list(self.unchanged_indices),
            "modified_indices": list(self.modified_indices),
            "target_drifted_indices": list(self.target_drifted_indices),
            "details": list(self.details),
        }


def default_sidecar_path(target_path: str) -> str:
    """Return `<target_stem>.i18n.yaml` for a given target file path (pure)."""
    base, _ = os.path.splitext(target_path)
    return f"{base}.i18n.yaml"


class _FenceScanState(NamedTuple):
    """Immutable accumulator state for CommonMark section & code-fence folding."""

    chunks: tuple[tuple[int, str, tuple[str, ...]], ...]
    current_level: int
    current_heading: str
    current_lines: tuple[str, ...]
    in_fence: bool
    fence_marker: str


def _step_markdown_line(state: _FenceScanState, line: str) -> _FenceScanState:
    """Pure state-transition function for a single line in `parse_markdown_sections`."""
    stripped = line.rstrip("\r\n")

    if not state.in_fence:
        open_match = _FENCE_OPEN_RE.match(stripped)
        if open_match:
            marker, info = open_match.group(1), open_match.group(2)
            if marker[0] != "`" or "`" not in info:
                return _FenceScanState(
                    chunks=state.chunks,
                    current_level=state.current_level,
                    current_heading=state.current_heading,
                    current_lines=(*state.current_lines, line),
                    in_fence=True,
                    fence_marker=marker[0] * len(marker),
                )
    else:
        close_match = _FENCE_CLOSE_RE.match(stripped)
        if close_match:
            marker = close_match.group(1)
            if marker[0] == state.fence_marker[0] and len(marker) >= len(state.fence_marker):
                return _FenceScanState(
                    chunks=state.chunks,
                    current_level=state.current_level,
                    current_heading=state.current_heading,
                    current_lines=(*state.current_lines, line),
                    in_fence=False,
                    fence_marker="",
                )

    if not state.in_fence:
        h_match = _HEADING_RE.match(stripped)
        if h_match:
            next_chunks = (
                (*state.chunks, (state.current_level, state.current_heading, state.current_lines))
                if state.current_lines
                else state.chunks
            )
            return _FenceScanState(
                chunks=next_chunks,
                current_level=len(h_match.group(1)),
                current_heading=h_match.group(2).strip(),
                current_lines=(line,),
                in_fence=False,
                fence_marker="",
            )

    return _FenceScanState(
        chunks=state.chunks,
        current_level=state.current_level,
        current_heading=state.current_heading,
        current_lines=(*state.current_lines, line),
        in_fence=state.in_fence,
        fence_marker=state.fence_marker,
    )


def parse_markdown_sections(text: str) -> list[MarkdownSection]:
    """Split Markdown text into heading-delimited sections via pure functional fold.

    Concatenating `[s.raw_text for s in sections]` reproduces `text` exactly.
    """
    if not text:
        return []

    initial = _FenceScanState(
        chunks=(),
        current_level=0,
        current_heading="(preamble)",
        current_lines=(),
        in_fence=False,
        fence_marker="",
    )
    final = reduce(_step_markdown_line, text.splitlines(keepends=True), initial)
    all_chunks = (
        (*final.chunks, (final.current_level, final.current_heading, final.current_lines))
        if final.current_lines
        else final.chunks
    )

    return [
        MarkdownSection(
            index=idx,
            level=lvl,
            heading=heading,
            raw_text="".join(chunk_lines),
            content_hash=_hash_text("".join(chunk_lines)),
        )
        for idx, (lvl, heading, chunk_lines) in enumerate(all_chunks)
    ]


def structure_signature(sections: list[MarkdownSection]) -> str:
    """Build a compact structural signature like `L1.L2.L2.L3` (pure)."""
    return ".".join(f"L{s.level}" for s in sections) if sections else "empty"


def compute_pairing_record(
    source_text: str,
    target_text: str,
    source_path: str = "source.md",
    target_path: str = "target.md",
) -> PairingRecord:
    """Compute a fresh `PairingRecord` from aligned source and target texts (pure)."""
    src_secs = parse_markdown_sections(source_text)
    tgt_secs = parse_markdown_sections(target_text)
    src_sig = structure_signature(src_secs)
    tgt_sig = structure_signature(tgt_secs)

    if src_sig != tgt_sig:
        raise ValueError(
            f"Structure mismatch between {source_path} ({src_sig}) and {target_path} ({tgt_sig})"
        )

    entries = [
        SectionPairEntry(
            index=s_sec.index,
            level=s_sec.level,
            source_heading=s_sec.heading,
            target_heading=t_sec.heading,
            source_hash=s_sec.content_hash,
            target_hash=t_sec.content_hash,
        )
        for s_sec, t_sec in zip(src_secs, tgt_secs)
    ]

    return PairingRecord(
        version=1,
        source=os.path.basename(source_path),
        target=os.path.basename(target_path),
        structure_signature=src_sig,
        sections=entries,
    )


def render_pairing_yaml(record: PairingRecord) -> str:
    """Serialize `PairingRecord` to deterministic `.i18n.yaml` format (pure)."""
    header_lines = (
        "# Generated by InfiTrans Section-Hash Pairing (DeepSeek-Harness compatible)",
        f"version: {record.version}",
        f"source: {json.dumps(record.source, ensure_ascii=False)}",
        f"target: {json.dumps(record.target, ensure_ascii=False)}",
        f"structure_signature: {json.dumps(record.structure_signature)}",
        "sections:",
    )
    section_lines = tuple(
        line
        for sec in record.sections
        for line in (
            f"  - index: {sec.index}",
            f"    level: {sec.level}",
            f"    source_heading: {json.dumps(sec.source_heading, ensure_ascii=False)}",
            f"    target_heading: {json.dumps(sec.target_heading, ensure_ascii=False)}",
            f"    source_hash: {json.dumps(sec.source_hash)}",
            f"    target_hash: {json.dumps(sec.target_hash)}",
        )
    )
    return "\n".join((*header_lines, *section_lines)) + "\n"


def _unquote(val: str) -> str:
    val = val.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
        try:
            if val[0] == '"':
                return str(json.loads(val))
        except Exception:
            pass
        return val[1:-1]
    return val


def _dict_to_entry(d: dict[str, Any], default_idx: int) -> SectionPairEntry:
    return SectionPairEntry(
        index=int(d.get("index", default_idx)),
        level=int(d.get("level", 0)),
        source_heading=str(d.get("source_heading", "")),
        target_heading=str(d.get("target_heading", "")),
        source_hash=str(d.get("source_hash", "")),
        target_hash=str(d.get("target_hash", "")),
    )


class _YamlParseState(NamedTuple):
    meta: dict[str, Any]
    sections: tuple[SectionPairEntry, ...]
    current: dict[str, Any] | None


def _step_yaml_line(state: _YamlParseState, raw_line: str) -> _YamlParseState:
    line = raw_line.strip()
    if not line or line.startswith("#") or line == "sections:":
        return state

    sections = state.sections
    current = state.current
    if line.startswith("- "):
        if current is not None:
            sections = (*sections, _dict_to_entry(current, len(sections)))
        current = {}
        line = line[2:].strip()

    if ":" not in line:
        return _YamlParseState(meta=state.meta, sections=sections, current=current)

    k, _, v = line.partition(":")
    key, val = k.strip(), _unquote(v)
    if current is not None:
        return _YamlParseState(
            meta=state.meta,
            sections=sections,
            current={**current, key: val},
        )
    return _YamlParseState(
        meta={**state.meta, key: val},
        sections=sections,
        current=None,
    )


def parse_pairing_yaml(yaml_text: str) -> PairingRecord:
    """Parse an `.i18n.yaml` sidecar via pure functional fold."""
    init = _YamlParseState(meta={}, sections=(), current=None)
    final = reduce(_step_yaml_line, yaml_text.splitlines(), init)
    all_sections = (
        (*final.sections, _dict_to_entry(final.current, len(final.sections)))
        if final.current is not None
        else final.sections
    )
    return PairingRecord(
        version=int(final.meta.get("version", 1)),
        source=str(final.meta.get("source", "")),
        target=str(final.meta.get("target", "")),
        structure_signature=str(final.meta.get("structure_signature", "")),
        sections=list(all_sections),
    )


def _classify_section_pair(
    idx: int,
    s_sec: MarkdownSection,
    t_sec: MarkdownSection,
    sidecar_sections: list[SectionPairEntry],
) -> tuple[str, int, str | None]:
    """Pure classifier returning ('unchanged' | 'modified' | 'drifted', idx, detail_msg)."""
    if idx >= len(sidecar_sections):
        return (
            "modified",
            idx,
            f"Section [{idx}] '{s_sec.heading}': newly added (not in sidecar)",
        )
    rec = sidecar_sections[idx]
    src_matches = s_sec.content_hash == rec.source_hash
    tgt_matches = t_sec.content_hash == rec.target_hash
    if src_matches and tgt_matches:
        return ("unchanged", idx, None)
    if not src_matches:
        return (
            "modified",
            idx,
            f"Section [{idx}] '{s_sec.heading}': source hash changed ({rec.source_hash} -> {s_sec.content_hash})",
        )
    return (
        "drifted",
        idx,
        f"Section [{idx}] '{t_sec.heading}': target hash drifted ({rec.target_hash} -> {t_sec.content_hash})",
    )


def verify_pairing(
    source_text: str,
    target_text: str,
    sidecar: PairingRecord | None = None,
) -> PairingDiff:
    """Verify structural and section-hash alignment (pure function)."""
    src_secs = parse_markdown_sections(source_text)
    tgt_secs = parse_markdown_sections(target_text)
    src_sig = structure_signature(src_secs)
    tgt_sig = structure_signature(tgt_secs)
    struct_ok = src_sig == tgt_sig

    if not struct_ok:
        return PairingDiff(
            passed=False,
            structure_match=False,
            source_signature=src_sig,
            target_signature=tgt_sig,
            modified_indices=list(range(len(src_secs))),
            details=[
                f"Heading structure mismatch: source has {src_sig} ({len(src_secs)} sections), "
                f"target has {tgt_sig} ({len(tgt_secs)} sections)"
            ],
        )

    if sidecar is None:
        return PairingDiff(
            passed=True,
            structure_match=True,
            source_signature=src_sig,
            target_signature=tgt_sig,
            unchanged_indices=list(range(len(src_secs))),
            details=["Structure matches (no sidecar provided for hash comparison)"],
        )

    outcomes = [
        _classify_section_pair(idx, s_sec, t_sec, sidecar.sections)
        for idx, (s_sec, t_sec) in enumerate(zip(src_secs, tgt_secs))
    ]
    unchanged = [idx for tag, idx, _ in outcomes if tag == "unchanged"]
    modified = [idx for tag, idx, _ in outcomes if tag == "modified"]
    drifted = [idx for tag, idx, _ in outcomes if tag == "drifted"]
    count_warning = (
        [f"Sidecar section count ({len(sidecar.sections)}) != document section count ({len(src_secs)})"]
        if len(sidecar.sections) != len(src_secs)
        else []
    )
    item_details = [msg for _, _, msg in outcomes if msg is not None]
    passed = (
        struct_ok
        and not modified
        and not drifted
        and len(sidecar.sections) == len(src_secs)
    )
    details = (
        [*count_warning, *item_details]
        if (count_warning or item_details)
        else [f"All {len(src_secs)} section(s) verified and in sync"]
    )

    return PairingDiff(
        passed=passed,
        structure_match=struct_ok,
        source_signature=src_sig,
        target_signature=tgt_sig,
        unchanged_indices=unchanged,
        modified_indices=modified,
        target_drifted_indices=drifted,
        details=details,
    )


def plan_incremental_sections(
    source_text: str,
    existing_target_text: str,
    sidecar: PairingRecord,
) -> tuple[list[MarkdownSection], dict[int, str]]:
    """Determine reusable target sections via pure dictionary comprehensions."""
    src_secs = parse_markdown_sections(source_text)
    tgt_secs = parse_markdown_sections(existing_target_text)

    verified_records = tuple(
        (rec, tgt_secs[rec.index])
        for rec in sidecar.sections
        if rec.index < len(tgt_secs)
        and tgt_secs[rec.index].level == rec.level
        and tgt_secs[rec.index].content_hash == rec.target_hash
    )
    exact_pool: dict[tuple[int, int, str], str] = {
        (rec.index, rec.level, rec.source_hash): t_sec.raw_text
        for rec, t_sec in verified_records
    }
    # Dict comprehensions overwrite duplicates on later keys; iterating reversed(verified_records)
    # ensures the first-seen record in document order overwrites later occurrences and wins.
    fallback_pool: dict[tuple[int, str], str] = {
        (rec.level, rec.source_hash): t_sec.raw_text
        for rec, t_sec in reversed(verified_records)
    }

    reusable: dict[int, str] = {
        s_sec.index: (
            exact_pool[(s_sec.index, s_sec.level, s_sec.content_hash)]
            if (s_sec.index, s_sec.level, s_sec.content_hash) in exact_pool
            else fallback_pool[(s_sec.level, s_sec.content_hash)]
        )
        for s_sec in src_secs
        if (s_sec.index, s_sec.level, s_sec.content_hash) in exact_pool
        or (s_sec.level, s_sec.content_hash) in fallback_pool
    }
    return src_secs, reusable
