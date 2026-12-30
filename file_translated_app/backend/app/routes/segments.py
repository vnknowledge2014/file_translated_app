"""Segments API — GET/PUT/POST for Review Editor."""

import logging
import os
from typing import Any

from fastapi import APIRouter, Request, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app.auth import get_current_user, require_scope
from app.config import settings
import app.database as _db_mod
from app.utils.http_headers import build_content_disposition, sanitize_filename

router = APIRouter()
binary_router = APIRouter()
logger = logging.getLogger(__name__)

_ORIG_GET_JOB = _db_mod.get_job
_ORIG_GET_SEGMENTS = _db_mod.get_segments
_ORIG_UPDATE_SEGMENT = _db_mod.update_segment
_ORIG_APPROVE_HIGH = _db_mod.approve_high_segments
get_job = _ORIG_GET_JOB
get_segments = _ORIG_GET_SEGMENTS
update_segment = _ORIG_UPDATE_SEGMENT
approve_high_segments = _ORIG_APPROVE_HIGH


def _resolve_seg_fn(name: str, local_fn, orig_fn):
    return local_fn if local_fn is not orig_fn else getattr(_db_mod, name)


class SegmentEdit(BaseModel):
    """Request body for editing a segment."""

    edited: str


@router.get("/jobs/{job_id}/segments")
async def list_segments(
    request: Request,
    job_id: str,
    filter: str | None = None,
    current_user: dict = Depends(get_current_user),
):
    """Get segments for a job.

    Query params:
        filter: Optional comma-separated statuses (pending, approved, edited).

    Returns:
        List of segment dicts with source, target, edited, confidence, status.
    """
    job = await _resolve_seg_fn("get_job", get_job, _ORIG_GET_JOB)(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    if job.owner_id != current_user.get("id"):
        raise HTTPException(status_code=403, detail="Not authorized to view this job")

    full_job_id = job.id or f"jobs:{job_id.split(':', 1)[-1]}"
    segments = await _resolve_seg_fn(
        "get_segments", get_segments, _ORIG_GET_SEGMENTS
    )(full_job_id, filter_status=filter)
    return {
        "job_id": full_job_id,
        "filename": job.filename,
        "total": job.segments_count or len(segments),
        "segments": [
            {
                "index": s.index,
                "source": s.source,
                "target": s.target,
                "edited": s.edited,
                "confidence": s.confidence,
                "status": s.status,
                "location": s.location,
            }
            for s in segments
        ],
    }


async def update_segment_core(
    job_id: str,
    index: int,
    edited: str,
    current_user: dict,
    *,
    status: str = "edited",
) -> dict[str, Any]:
    """Update a single segment's translated text and optional review status."""
    job = await _resolve_seg_fn("get_job", get_job, _ORIG_GET_JOB)(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.owner_id != current_user.get("id"):
        raise HTTPException(status_code=403, detail="Not authorized")

    full_job_id = job.id or f"jobs:{job_id.split(':', 1)[-1]}"
    seg = await _resolve_seg_fn(
        "update_segment", update_segment, _ORIG_UPDATE_SEGMENT
    )(full_job_id, index, edited, status=status)
    if not seg:
        raise HTTPException(status_code=404, detail="Segment not found")
    from app.routes.gap_graphql import invalidate_response_cache_for_tenant

    invalidate_response_cache_for_tenant(current_user.get("id"), include_admin=True)
    return {
        "index": seg.index,
        "source": seg.source,
        "target": seg.target,
        "edited": seg.edited,
        "confidence": seg.confidence,
        "status": seg.status,
    }


@router.put("/jobs/{job_id}/segments/{index}")
async def edit_segment(
    request: Request,
    job_id: str,
    index: int,
    body: SegmentEdit,
    current_user: dict = Depends(require_scope("translate")),
):
    """Update a single segment's translated text."""
    return await update_segment_core(job_id, index, body.edited, current_user)


@router.post("/jobs/{job_id}/segments/approve-all")
async def approve_all(
    request: Request,
    job_id: str,
    current_user: dict = Depends(require_scope("translate")),
):
    """Approve all HIGH-confidence segments in bulk.

    Returns:
        Count of approved segments.
    """
    job = await _resolve_seg_fn("get_job", get_job, _ORIG_GET_JOB)(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.owner_id != current_user.get("id"):
        raise HTTPException(status_code=403, detail="Not authorized")

    full_job_id = job.id or f"jobs:{job_id.split(':', 1)[-1]}"
    count = await _resolve_seg_fn(
        "approve_high_segments", approve_high_segments, _ORIG_APPROVE_HIGH
    )(full_job_id)
    from app.routes.gap_graphql import invalidate_response_cache_for_tenant

    invalidate_response_cache_for_tenant(current_user.get("id"), include_admin=True)
    return {"approved": count}


@binary_router.post("/jobs/{job_id}/segments/reconstruct")
async def reconstruct_from_editor(
    request: Request,
    job_id: str,
    current_user: dict = Depends(require_scope("translate")),
):
    """Reconstruct output file using reviewed segments.

    Uses edited text where available, falls back to LLM target.
    Returns the reconstructed file as download.
    """
    from app.agent.extractor import extract_document
    from app.agent.reconstructor import reconstruct_document, reconstruct_plaintext

    job = await _resolve_seg_fn("get_job", get_job, _ORIG_GET_JOB)(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    if job.owner_id != current_user.get("id"):
        raise HTTPException(
            status_code=403, detail="Not authorized to reconstruct this job"
        )

    vision_types = {"pdf", "png", "jpg", "jpeg", "webp", "tiff"}
    if job.file_type in vision_types:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Post-editing reconstruction is not supported for visual format '{job.file_type}'. "
                "Visual documents must be re-translated through the vision pipeline."
            ),
        )

    full_job_id = job.id or f"jobs:{job_id.split(':', 1)[-1]}"
    segments = await _resolve_seg_fn(
        "get_segments", get_segments, _ORIG_GET_SEGMENTS
    )(full_job_id)
    if not segments:
        raise HTTPException(status_code=404, detail="No segments found for this job")

    from app.storage import storage
    import uuid

    # 1. Download original file from MinIO to TEMP_DIR
    bucket, object_name = storage.parse_s3_uri(job.file_path)
    temp_input_path = os.path.join(
        settings.TEMP_DIR,
        f"recon_in_{uuid.uuid4().hex}_{sanitize_filename(os.path.basename(object_name))}",
    )
    storage.download_file(bucket, object_name, temp_input_path)

    temp_output_path: str | None = None
    try:
        # Re-extract original segments to get full metadata (location, type, etc.)
        original_segments = extract_document(job.file_type, temp_input_path)

        # Build lookup: index → best translation (edited > target)
        edit_map = {}
        for s in segments:
            best = s.edited if s.edited and s.edited.strip() else s.target
            if best:
                edit_map[s.index] = best

        # Merge into original segments
        for idx, seg in enumerate(original_segments):
            if idx in edit_map:
                seg["translated_text"] = edit_map[idx]

        # Reconstruct
        base, ext = os.path.splitext(sanitize_filename(job.filename))
        output_filename = f"{base}_reviewed{ext}"
        temp_output_path = os.path.join(
            settings.TEMP_DIR, f"recon_out_{uuid.uuid4().hex}_{output_filename}"
        )

        if job.file_type in ("txt", "md", "csv"):
            reconstruct_plaintext(temp_input_path, original_segments, temp_output_path)
        else:
            reconstruct_document(
                job.file_type,
                temp_input_path,
                original_segments,
                temp_output_path,
                target_lang=job.target_lang,
                layout_mode=getattr(job, "layout_mode", "publish") or "publish",
            )

        # Upload reviewed file to MinIO
        object_key = f"{full_job_id}/{output_filename}"
        final_s3_uri = storage.upload_file(
            storage.outputs_bucket, object_key, temp_output_path
        )
        logger.info(f"[{full_job_id}] Reconstructed from editor → {final_s3_uri}")

        # Stream the result
        return StreamingResponse(
            storage.get_object_stream(storage.outputs_bucket, object_key),
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": build_content_disposition(output_filename)
            },
        )
    finally:
        # Clean up
        if os.path.exists(temp_input_path):
            os.remove(temp_input_path)
        if temp_output_path and os.path.exists(temp_output_path):
            os.remove(temp_output_path)
