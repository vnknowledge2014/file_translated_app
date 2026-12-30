"""HTTP header helpers — RFC 5987 / RFC 6266 safe Content-Disposition & filename sanitization."""

from __future__ import annotations

import os
import re
from urllib.parse import quote

_QUOTE_SLASH_CRLF_RE = re.compile(r'["\\\r\n]')
_CONTROL_AND_SEP_RE = re.compile(r"[\x00-\x1f\x7f/]")


def sanitize_filename(filename: str) -> str:
    """Sanitize an untrusted filename for filesystem and HTTP header safety.

    - Strips directory components via ``os.path.basename`` (and Windows drive/path prefixes).
    - Replaces quotes, backslashes, CR, and LF with ``_``.
    - Removes remaining ASCII control characters ``[\\x00-\\x1f\\x7f]`` and path separators.
    - Defaults empty, ``.``, or ``..`` results to ``"document"``.
    """
    if not filename:
        return "document"

    raw = str(filename).strip()
    # Strip POSIX directory components
    base = os.path.basename(raw)
    # Replace quotes, backslashes, CR, LF with '_'
    cleaned = _QUOTE_SLASH_CRLF_RE.sub("_", base)
    # Strip remaining control characters and any residual '/'
    cleaned = _CONTROL_AND_SEP_RE.sub("", cleaned).strip()

    if not cleaned or cleaned in {".", ".."}:
        return "document"
    return cleaned


def build_content_disposition(filename: str) -> str:
    """Build a ``latin-1``-safe ``Content-Disposition`` attachment header.

    - Pure ASCII filenames emit ``attachment; filename="<clean>"`` for backward compatibility.
    - Non-ASCII filenames (Japanese, Vietnamese, Chinese, Korean, Arabic, etc.) emit both
      an ASCII fallback ``filename="..."`` and an RFC 5987 ``filename*=UTF-8''...`` parameter.
    """
    clean = sanitize_filename(filename)
    if clean.isascii():
        return f'attachment; filename="{clean}"'

    ascii_fallback = clean.encode("ascii", "replace").decode("ascii").replace("?", "_")
    utf8_quoted = quote(clean, safe="")
    return f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{utf8_quoted}"
