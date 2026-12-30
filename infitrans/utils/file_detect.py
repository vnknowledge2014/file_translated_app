"""File type detection and magic-byte signature verification for supported document formats."""

from __future__ import annotations

import os
import re

SUPPORTED_TYPES: set[str] = {
    "docx", "xlsx", "pptx", "epub", "md", "txt", "csv",
    "svg", "html", "htm",
    # Vision pipeline (engine/vision.py): layout is measured from the document
    # and only the glyphs are replaced, so artwork survives.
    "pdf", "png", "jpg", "jpeg", "webp", "tiff",
}

_EXTENSION_MAP: dict[str, str] = {
    ".docx": "docx",
    ".xlsx": "xlsx",
    ".pptx": "pptx",
    ".epub": "epub",
    ".md": "md",
    ".txt": "txt",
    ".csv": "csv",
    ".svg": "svg",
    ".html": "html",
    ".htm": "htm",
    ".pdf": "pdf",
    ".png": "png",
    ".jpg": "jpg",
    ".jpeg": "jpeg",
    ".webp": "webp",
    ".tiff": "tiff",
    ".tif": "tiff",
}

_HTML_TAG_HEAD_STR_RE = re.compile(
    r"<(?:!doctype\s+html|html|head|body|div|p|main|section|article|header|footer|title|meta|h[1-6]|table|form|ul|ol|span|a)\b",
    re.IGNORECASE,
)


def _decode_text_header_for_sig(raw: bytes) -> str:
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8", errors="ignore")
    if raw.startswith((b"\x00\x00\xfe\xff", b"\xff\xfe\x00\x00")):
        return raw.decode("utf-32", errors="ignore")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="ignore")
    return raw.decode("utf-8", errors="ignore")

# Types routed to engine/vision.py rather than the deterministic extractors.
VISION_TYPES: frozenset[str] = frozenset(
    {"pdf", "png", "jpg", "jpeg", "webp", "tiff"}
)

_BINARY_MASQUERADE_PREFIXES: tuple[bytes, ...] = (
    b"%PDF-",
    b"PK\x03\x04",
    b"PK\x05\x06",
    b"PK\x07\x08",
    b"\x89PNG\r\n\x1a\n",
    b"\xff\xd8\xff",
    b"\x7fELF",
    b"II*\x00",
    b"MM\x00*",
)


def detect_file_type(filename: str) -> str | None:
    """Detect file type from filename extension.

    Case-insensitive. Returns lowercase type string.
    Returns None for unsupported types.

    Args:
        filename: File name or path with extension.

    Returns:
        Lowercase file type string ("docx", "xlsx", etc.) or None.
    """
    if not filename:
        return None
    _, ext = os.path.splitext(filename)
    return _EXTENSION_MAP.get(ext.lower())


def get_supported_types() -> set[str]:
    """Return set of all supported file type strings."""
    return SUPPORTED_TYPES.copy()


def verify_file_signature(header: bytes, file_type: str) -> bool:
    """Verify magic-byte file signature against the declared file type."""
    if not isinstance(header, (bytes, bytearray, memoryview)):
        return False
    raw = bytes(header)
    ft = (file_type or "").strip().lower().lstrip(".")

    if len(raw) == 0:
        return ft in {"txt", "md", "csv"}

    if ft == "epub":
        if not raw.startswith(b"PK\x03\x04"):
            return False
        if len(raw) >= 30:
            fn_len = int.from_bytes(raw[26:28], "little")
            extra_len = int.from_bytes(raw[28:30], "little")
            if len(raw) >= 30 + fn_len:
                first_name = raw[30 : 30 + fn_len]
                if first_name == b"[Content_Types].xml" or first_name.startswith(
                    (b"word/", b"xl/", b"ppt/", b"docProps/", b"_rels/")
                ):
                    return False
                data_off = 30 + fn_len + extra_len
                if first_name == b"mimetype":
                    if len(raw) >= data_off + 20:
                        return raw[data_off : data_off + 20] == b"application/epub+zip"
                    if len(raw) > data_off:
                        return b"application/epub+zip".startswith(raw[data_off:])
        return True
    if ft in {"docx", "xlsx", "pptx"}:
        return raw.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"))
    if ft == "pdf":
        return b"%PDF-" in raw[:1024]
    if ft == "png":
        return raw.startswith(b"\x89PNG\r\n\x1a\n")
    if ft in {"jpg", "jpeg"}:
        return raw.startswith(b"\xff\xd8\xff")
    if ft == "webp":
        return len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"
    if ft in {"tiff", "tif"}:
        return raw.startswith((b"II*\x00", b"MM\x00*"))
    if ft in {"txt", "md", "csv"}:
        if raw.startswith(_BINARY_MASQUERADE_PREFIXES):
            return False
        if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
            return False
        if b"\x00" in raw[:512] and not raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            return False
        return True
    if ft == "svg":
        if raw.startswith(_BINARY_MASQUERADE_PREFIXES):
            return False
        if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
            return False
        if b"\x00" in raw[:512] and not raw.startswith(
            (b"\xff\xfe", b"\xfe\xff", b"\x00\x00\xfe\xff", b"\xff\xfe\x00\x00")
        ):
            return False
        return "<svg" in _decode_text_header_for_sig(raw[:4096]).lower()
    if ft in {"html", "htm"}:
        if raw.startswith(_BINARY_MASQUERADE_PREFIXES):
            return False
        if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
            return False
        if b"\x00" in raw[:512] and not raw.startswith(
            (b"\xff\xfe", b"\xfe\xff", b"\x00\x00\xfe\xff", b"\xff\xfe\x00\x00")
        ):
            return False
        return bool(_HTML_TAG_HEAD_STR_RE.search(_decode_text_header_for_sig(raw[:4096])))
    if ft in {"xliff", "xlf"}:
        if raw.startswith(_BINARY_MASQUERADE_PREFIXES):
            return False
        if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
            return False
        if b"\x00" in raw[:512] and not raw.startswith(
            (b"\xff\xfe", b"\xfe\xff", b"\x00\x00\xfe\xff")
        ):
            return False
        head_lower = raw[:1024].lower()
        return b"<?xml" in head_lower or b"<xliff" in head_lower
    return False
