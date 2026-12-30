"""XML parsing hardened against entity-expansion denial of service.

Every XML document this application parses arrives from an untrusted upload:
XML members inside a user-supplied .docx/.xlsx/.pptx zip, and user-supplied
.xlf files. Python's xml.etree.ElementTree resolves internal entities, so a
small crafted file expands to gigabytes in memory — the "billion laughs"
attack. Confirmed against this interpreter before writing this module.

ElementTree does *not* resolve external entities, so file disclosure and SSRF
via SYSTEM identifiers are not reachable; the exposure is memory exhaustion.

The defence is to reject any document carrying a DTD. Entity expansion requires
a `<!DOCTYPE ... [ <!ENTITY ... > ]>` declaration, and neither OOXML (ECMA-376)
nor XLIFF (1.2 / 2.x) permits a DTD in conforming documents — so rejecting one
costs nothing on legitimate input and removes the attack class entirely.
"""

from __future__ import annotations

import io
import os
import re
import xml.etree.ElementTree as ET
import xml.parsers.expat as expat

__all__ = [
    "MAX_XML_BYTES",
    "UnsafeXMLError",
    "safe_fromstring",
    "safe_iterparse",
    "safe_parse",
    "safe_read_zip_member",
]

# Largest XML payload (and cumulative uncompressed XML volume per archive)
# accepted after decompression.
MAX_XML_BYTES = 64 * 1024 * 1024

_PROLOG_CHUNK_BYTES = 64 * 1024
_XML_ENC_ATTR_RE = re.compile(r'(\s+encoding\s*=\s*)(["\'])[^"\']*\2', re.IGNORECASE)
_DTD_FALLBACK_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)


class UnsafeXMLError(ValueError):
    """Raised when an XML document is rejected before parsing."""


class _RootElementReached(Exception):
    """Internal sentinel terminating Expat prolog inspection at the root element."""


def _detect_multibyte_xml_encoding(data: bytes) -> str | None:
    """Detect UTF-16/UTF-32 XML encodings with or without BOM and arbitrary leading whitespace."""
    if data.startswith(b"\xff\xfe\x00\x00"):
        return "utf-32"
    if data.startswith(b"\x00\x00\xfe\xff"):
        return "utf-32"
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "utf-16"

    lt_pos = data.find(b"<")
    if lt_pos != -1:
        if lt_pos + 3 < len(data) and data[lt_pos : lt_pos + 4] == b"<\x00\x00\x00" and lt_pos % 4 == 0:
            return "utf-32-le"
        if lt_pos >= 3 and data[lt_pos - 3 : lt_pos + 1] == b"\x00\x00\x00<" and (lt_pos - 3) % 4 == 0:
            return "utf-32-be"
        if lt_pos + 1 < len(data) and data[lt_pos : lt_pos + 2] == b"<\x00" and lt_pos % 2 == 0:
            return "utf-16-le"
        if lt_pos >= 1 and data[lt_pos - 1 : lt_pos + 1] == b"\x00<" and (lt_pos - 1) % 2 == 0:
            return "utf-16-be"

    window = data[: min(len(data), 65536)]
    if b"\x00" in window:
        for cand, align in (
            ("utf-32-le", 4),
            ("utf-32-be", 4),
            ("utf-16-le", 2),
            ("utf-16-be", 2),
        ):
            trimmed = window[: len(window) - (len(window) % align)]
            if not trimmed:
                continue
            try:
                sample = trimmed.decode(cand)
                if "\x00" not in sample and ("<" in sample or sample.strip() == ""):
                    return cand
            except UnicodeDecodeError:
                continue
    return None


def _normalize_xml_probe(data: bytes) -> bytes:
    """Normalize UTF-16/UTF-32 XML streams to UTF-8 for universal DTD inspection."""
    enc = _detect_multibyte_xml_encoding(data)
    if enc is None:
        stripped_head = data.lstrip()
        if stripped_head.startswith(b"<?xml"):
            lead_ws = len(data) - len(stripped_head)
            end_decl = data.find(b"?>", lead_ws, lead_ws + 512)
            if end_decl != -1:
                decl = data[lead_ws : end_decl + 2].decode("ascii", errors="ignore")
                decl_fixed = _XML_ENC_ATTR_RE.sub(r'\1"UTF-8"', decl, count=1)
                if decl_fixed != decl:
                    return data[:lead_ws] + decl_fixed.encode("ascii") + data[end_decl + 2 :]
        return data

    txt = data.decode(enc, errors="replace")
    stripped_txt = txt.lstrip()
    if stripped_txt.startswith("<?xml"):
        lead_chars = len(txt) - len(stripped_txt)
        end_decl = txt.find("?>", lead_chars)
        if end_decl != -1:
            txt = (
                txt[:lead_chars]
                + _XML_ENC_ATTR_RE.sub(r'\1"UTF-8"', txt[lead_chars : end_decl + 2], count=1)
                + txt[end_decl + 2 :]
            )
    return txt.encode("utf-8")


def _reject_dtd(data: bytes, origin: str) -> None:
    """Raise if the document declares a DTD/ENTITY in any encoding, or is oversized."""
    if len(data) > MAX_XML_BYTES:
        raise UnsafeXMLError(
            f"{origin}: XML payload is {len(data)} bytes, "
            f"exceeding the {MAX_XML_BYTES} byte limit"
        )

    def _forbid(*_args) -> None:
        raise UnsafeXMLError(
            f"{origin}: document declares a DTD, which is not permitted in OOXML "
            "or XLIFF and enables entity-expansion attacks"
        )

    def _on_root(*_args) -> None:
        raise _RootElementReached()

    probe = _normalize_xml_probe(data)
    ep = expat.ParserCreate()
    ep.StartDoctypeDeclHandler = _forbid
    ep.EntityDeclHandler = _forbid
    ep.UnparsedEntityDeclHandler = _forbid
    ep.NotationDeclHandler = _forbid
    ep.ExternalEntityRefHandler = _forbid
    ep.StartElementHandler = _on_root

    try:
        offset = 0
        while offset < len(probe):
            chunk = probe[offset : offset + _PROLOG_CHUNK_BYTES]
            offset += _PROLOG_CHUNK_BYTES
            ep.Parse(chunk, offset >= len(probe))
    except _RootElementReached:
        return
    except UnsafeXMLError:
        raise
    except (expat.ExpatError, UnicodeError):
        full_txt = probe.decode("utf-8", errors="ignore").replace("\x00", "")
        stripped = re.sub(r"<!--.*?-->", "", full_txt, flags=re.DOTALL)
        stripped = re.sub(r"<!\[CDATA\[.*?\]\]>", "", stripped, flags=re.DOTALL)
        if _DTD_FALLBACK_RE.search(stripped):
            _forbid()


def safe_fromstring(data: bytes | str, origin: str = "xml") -> ET.Element:
    """Parse XML from bytes/str, rejecting any DTD across UTF-8/UTF-16/UTF-32.

    Args:
        data: Raw XML.
        origin: Label used in error messages (e.g. the zip member name).

    Raises:
        UnsafeXMLError: The document declares a DTD or is oversized.
        ET.ParseError: The document is not well-formed.
    """
    raw = data.encode("utf-8") if isinstance(data, str) else data
    _reject_dtd(raw, origin)
    return ET.fromstring(raw)


def _check_file_size(path: str | os.PathLike[str], max_bytes: int = MAX_XML_BYTES) -> None:
    """Reject oversized XML files before loading into memory."""
    try:
        size = os.path.getsize(path)
    except OSError:
        return
    if size > max_bytes:
        raise UnsafeXMLError(
            f"{path}: XML file is {size} bytes, exceeding the {max_bytes} byte limit"
        )


def safe_parse(path: str | os.PathLike[str]) -> ET.ElementTree:
    """Parse an XML file from disk, rejecting any DTD.

    Raises:
        UnsafeXMLError: The document declares a DTD or is oversized.
        ET.ParseError: The document is not well-formed.
    """
    _check_file_size(path)
    with open(path, "rb") as handle:
        raw = handle.read(MAX_XML_BYTES + 1)
    _reject_dtd(raw, str(path))
    return ET.ElementTree(ET.fromstring(raw))


def safe_iterparse(source, events: tuple[str, ...] = ("start",)):
    """Stream-parse an XML file or file-like object after enforcing size and DTD checks.

    Raises:
        UnsafeXMLError: The document declares a DTD or is oversized.
    """
    if isinstance(source, (str, os.PathLike)):
        _check_file_size(source)
        with open(source, "rb") as handle:
            raw = handle.read(MAX_XML_BYTES + 1)
        origin = str(source)
    elif isinstance(source, (bytes, bytearray)):
        raw = bytes(source)
        origin = "xml-bytes"
    else:
        raw = source.read(MAX_XML_BYTES + 1)
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
        origin = str(getattr(source, "name", "xml-stream"))
    _reject_dtd(raw, origin)
    return ET.iterparse(io.BytesIO(raw), events=events)


def safe_read_zip_member(
    zf, name: str, max_bytes: int = MAX_XML_BYTES
) -> bytes:
    """Read one member of an open ZipFile, refusing per-member and cumulative zip bombs."""
    info = zf.getinfo(name)
    cumulative = int(getattr(zf, "_safe_xml_cumulative_bytes", 0))
    if info.file_size > max_bytes or cumulative + info.file_size > max_bytes:
        raise UnsafeXMLError(
            f"{name}: declares {info.file_size} uncompressed bytes "
            f"(cumulative {cumulative + info.file_size}), "
            f"exceeding the {max_bytes} byte limit"
        )

    remaining_budget = max_bytes - cumulative
    with zf.open(name) as handle:
        data = handle.read(remaining_budget + 1)

    if len(data) > remaining_budget:
        raise UnsafeXMLError(
            f"{name}: uncompressed stream exceeds the {max_bytes} byte cumulative limit "
            "(declared size in the zip directory was smaller)"
        )

    try:
        setattr(zf, "_safe_xml_cumulative_bytes", cumulative + len(data))
    except Exception:
        pass
    return data
