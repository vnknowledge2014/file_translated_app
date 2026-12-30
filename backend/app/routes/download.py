"""Download route — GET /api/download/{job_id} → serve output file."""

import os

from fastapi import APIRouter, Request, Depends, HTTPException
from fastapi.responses import StreamingResponse

import app.storage as _storage_mod
from app.auth import get_current_user

from app.database import get_job
from app.utils.http_headers import build_content_disposition, sanitize_filename

router = APIRouter()
_DEFAULT_STORAGE_SENTINEL = getattr(_storage_mod, "_DEFAULT_STORAGE", _storage_mod.storage)
storage = _DEFAULT_STORAGE_SENTINEL


def _get_storage():
    if storage is not _DEFAULT_STORAGE_SENTINEL:
        return storage
    if _storage_mod.storage is not _DEFAULT_STORAGE_SENTINEL:
        return _storage_mod.storage
    return storage


@router.get("/download/{job_id}")
async def download_file(
    request: Request,
    job_id: str,
    xliff: bool = False,
    current_user: dict = Depends(get_current_user),
):
    """Download translated document or its XLIFF representation.

    Returns 404 if job not found or not completed.
    Returns the file as attachment.
    """
    job = await get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    if job.owner_id != current_user.get("id"):
        raise HTTPException(
            status_code=403, detail="Not authorized to download this file"
        )

    if job.status != "completed":
        raise HTTPException(
            status_code=400, detail=f"Job is not completed (status: {job.status})"
        )

    safe_orig = sanitize_filename(job.filename)
    # Handle XLIFF download
    if xliff:
        if not job.xliff_path:
            raise HTTPException(
                status_code=404, detail="XLIFF file not found for this job"
            )
        base, _ = os.path.splitext(safe_orig)
        tl = getattr(job, "target_lang", "vi") or "vi"
        dl_filename = f"{base}_{tl}.xlf"
        s3_uri = job.xliff_path
    else:
        if not job.output_path:
            raise HTTPException(status_code=404, detail="Output file not found")
        base, ext = os.path.splitext(safe_orig)
        _, out_ext = os.path.splitext(job.output_path)
        tl = getattr(job, "target_lang", "vi") or "vi"
        dl_filename = f"{base}_{tl}{out_ext or ext}"
        s3_uri = job.output_path

    st = _get_storage()
    try:
        bucket, object_name = st.parse_s3_uri(s3_uri)
    except ValueError:
        raise HTTPException(status_code=500, detail="Invalid file path in database")

    return StreamingResponse(
        st.get_object_stream(bucket, object_name),
        media_type="application/octet-stream",
        headers={"Content-Disposition": build_content_disposition(dl_filename)},
    )
