"""Tool Output Spill Policy (`packages/spill` from `deepseek-ai/deepseek-harness`).

Prevents oversized tool outputs (such as `_segments` arrays with thousands of
entries or verbose trajectory logs) from blowing up subagent context windows in
Omni (`RunnerV2`) and DeepSeek-Harness (`ctx.tools` `tools/post-execute` hook).

When an output payload or field exceeds `max_bytes` or `max_items`, the full
content is deterministically spilled to `spill_dir` and replaced in the
model-visible JSON with a compact `SpillPointer` containing head/tail previews.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class SpillPolicy:
    """Thresholds controlling when tool output fields are offloaded to disk."""

    max_bytes: int = 32_768
    max_lines: int = 400
    max_list_items: int = 25
    preview_items: int = 3
    preview_chars: int = 512


@dataclass(frozen=True)
class SpillPointer:
    """Compact model-visible reference replacing a spilled payload."""

    spilled: bool
    spill_path: str
    total_bytes: int
    total_items: int | None
    preview_head: Any
    preview_tail: Any

    def as_dict(self) -> dict[str, Any]:
        return {
            "_spilled": self.spilled,
            "spill_path": self.spill_path,
            "total_bytes": self.total_bytes,
            "total_items": self.total_items,
            "preview_head": self.preview_head,
            "preview_tail": self.preview_tail,
            "hint": f"Full output spilled to {self.spill_path} to preserve context window.",
        }


def _write_spill_file(content_bytes: bytes, spill_dir: str | Path, prefix: str = "spill") -> str:
    target_dir = Path(spill_dir).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(content_bytes).hexdigest()[:12]
    ts = int(time.time() * 1000)
    file_path = target_dir / f"{prefix}_{ts}_{digest}.json"
    file_path.write_bytes(content_bytes)
    return str(file_path)


def spill_tool_output(
    payload: dict[str, Any] | str,
    spill_dir: str | Path | None = None,
    policy: SpillPolicy | None = None,
) -> dict[str, Any] | str:
    """Apply DeepSeek-Harness SpillPolicy to a tool output dict or raw string."""
    pol = policy or SpillPolicy()
    if spill_dir is None:
        temp_dir = "./temp"
        try:
            from infitrans.config import settings

            temp_dir = getattr(settings, "TEMP_DIR", "./temp")
        except ImportError:
            try:
                from app.config import settings

                temp_dir = getattr(settings, "TEMP_DIR", "./temp")
            except ImportError:
                temp_dir = os.environ.get("TEMP_DIR", "./temp")
        spill_dir = os.path.join(temp_dir, "spill")

    if isinstance(payload, str):
        raw_bytes = payload.encode("utf-8")
        lines = payload.splitlines()
        if len(raw_bytes) <= pol.max_bytes and len(lines) <= pol.max_lines:
            return payload
        spill_path = _write_spill_file(raw_bytes, spill_dir, prefix="text")
        pointer = SpillPointer(
            spilled=True,
            spill_path=spill_path,
            total_bytes=len(raw_bytes),
            total_items=len(lines),
            preview_head=payload[: pol.preview_chars],
            preview_tail=payload[-pol.preview_chars :],
        )
        return json.dumps(pointer.as_dict(), ensure_ascii=False)

    if not isinstance(payload, dict):
        return payload

    out = dict(payload)
    # 1. Check heavy list fields (e.g. `_segments` in InfiTrans output)
    for key, val in list(out.items()):
        if isinstance(val, list) and len(val) > pol.max_list_items:
            serialized = json.dumps(val, ensure_ascii=False).encode("utf-8")
            spill_path = _write_spill_file(serialized, spill_dir, prefix=key.strip("_") or "list")
            pointer = SpillPointer(
                spilled=True,
                spill_path=spill_path,
                total_bytes=len(serialized),
                total_items=len(val),
                preview_head=val[: pol.preview_items],
                preview_tail=val[-pol.preview_items :],
            )
            out[key] = pointer.as_dict()

    # 2. Check overall serialized dict size
    full_bytes = json.dumps(out, ensure_ascii=False).encode("utf-8")
    if len(full_bytes) > pol.max_bytes:
        orig_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        spill_path = _write_spill_file(orig_bytes, spill_dir, prefix="payload")
        summary_out: dict[str, Any] = {}
        for k, v in out.items():
            if not isinstance(v, (list, dict)):
                if isinstance(v, str) and len(v.encode("utf-8")) > max(pol.preview_chars * 2, pol.max_bytes // 2):
                    summary_out[k] = v[: pol.preview_chars] + "... [spilled]"
                else:
                    summary_out[k] = v
            elif isinstance(v, dict) and v.get("_spilled") is True:
                summary_out[k] = v
            elif k in ("status", "output_path", "confidence_stats", "verify"):
                val_bytes = json.dumps(v, ensure_ascii=False).encode("utf-8")
                if len(val_bytes) <= pol.max_bytes // 2:
                    summary_out[k] = v
        summary_out["_spill"] = SpillPointer(
            spilled=True,
            spill_path=spill_path,
            total_bytes=len(orig_bytes),
            total_items=len(payload),
            preview_head=list(payload.keys())[:10],
            preview_tail=None,
        ).as_dict()
        return summary_out

    return out

