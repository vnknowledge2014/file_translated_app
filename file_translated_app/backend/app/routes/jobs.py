"""Job listing, detail, retry, and delete routes."""

import inspect
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

import app.database as _db_mod
import app.storage as _storage_mod
from app.auth import authenticate_token, get_current_user, require_scope
from app.database import db as _initial_db_import
from app.security import client_ip, upload_limiter

router = APIRouter()
_DEFAULT_STORAGE_SENTINEL = getattr(_storage_mod, "_DEFAULT_STORAGE", _storage_mod.storage)
storage = _DEFAULT_STORAGE_SENTINEL
_ORIG_DB = getattr(_db_mod, "_ORIGINAL_DB", _initial_db_import)
db = _ORIG_DB
_ORIG_GET_JOB = _db_mod.get_job
_ORIG_GET_ATTEMPTS = _db_mod.get_job_attempts
_ORIG_LIST_JOBS = _db_mod.list_jobs
_ORIG_UPDATE_JOB_STATUS = _db_mod.update_job_status
get_job = _ORIG_GET_JOB
get_job_attempts = _ORIG_GET_ATTEMPTS
list_jobs = _ORIG_LIST_JOBS
update_job_status = _ORIG_UPDATE_JOB_STATUS


def _get_db():
    if db is not _ORIG_DB:
        return db
    return _db_mod.db


def _resolve_jobs_fn(name: str, local_fn, orig_fn):
    return local_fn if local_fn is not orig_fn else getattr(_db_mod, name)


def _get_storage():
    if storage is not _DEFAULT_STORAGE_SENTINEL:
        return storage
    if _storage_mod.storage is not _DEFAULT_STORAGE_SENTINEL:
        return _storage_mod.storage
    return storage


def _normalize_ids(job_id: str, resolved_id: str | None = None) -> tuple[str, str]:
    """Return ``(full_job_id, clean_id)`` where ``full_job_id == 'jobs:<clean_id>'``."""
    raw = resolved_id or job_id
    clean_id = str(raw or "").split(":", 1)[-1]
    return f"jobs:{clean_id}", clean_id


def _next_month_start_utc(now):
    """Return 1st of next calendar month at 00:00:00 UTC."""
    if now.month == 12:
        return now.replace(
            year=now.year + 1,
            month=1,
            day=1,
            hour=0,
            minute=0,
            second=0,
            microsecond=0,
        )
    return now.replace(
        month=now.month + 1,
        day=1,
        hour=0,
        minute=0,
        second=0,
        microsecond=0,
    )


async def _enforce_retry_quota(current_user: dict) -> None:
    """Enforce monthly page quota on job retries (matching upload.py)."""
    from datetime import datetime, timezone

    from app.routes.billing import PLAN_LIMITS

    user_id = current_user.get("id")
    plan = current_user.get("plan", "free")
    pages_used = int(current_user.get("pages_used_month", 0) or 0)
    needs_db_update = False
    update_fields: dict = {}

    plan_expires_at = current_user.get("plan_expires_at")
    if plan not in ("free",) and plan_expires_at:
        try:
            exp = datetime.fromisoformat(str(plan_expires_at).replace("Z", "+00:00"))
            if datetime.now(timezone.utc) > exp:
                plan = "free"
                update_fields["plan"] = "free"
                update_fields["pages_limit"] = PLAN_LIMITS["free"]
                update_fields["plan_expires_at"] = None
                needs_db_update = True
        except (ValueError, TypeError):
            pass

    usage_reset_date = current_user.get("usage_reset_date")
    now = datetime.now(timezone.utc)
    next_reset = _next_month_start_utc(now)
    should_reset = False
    if usage_reset_date:
        try:
            reset_dt = datetime.fromisoformat(
                str(usage_reset_date).replace("Z", "+00:00")
            )
            if now >= reset_dt:
                should_reset = True
        except (ValueError, TypeError):
            update_fields["usage_reset_date"] = next_reset.isoformat()
            needs_db_update = True
    else:
        update_fields["usage_reset_date"] = next_reset.isoformat()
        needs_db_update = True

    if should_reset:
        pages_used = 0
        update_fields["pages_used_month"] = 0
        update_fields["usage_reset_date"] = next_reset.isoformat()
        needs_db_update = True

    if needs_db_update and user_id:
        try:
            set_clauses = ", ".join(f"{k} = ${k}" for k in update_fields)
            await _get_db().query(
                f"UPDATE type::record($uid) SET {set_clauses}",
                {"uid": user_id, **update_fields},
            )
        except Exception:
            pass

    raw_limit = update_fields.get("pages_limit") or current_user.get("pages_limit")
    page_limit = (
        int(raw_limit) if raw_limit is not None else PLAN_LIMITS.get(plan, 100)
    )
    if pages_used >= page_limit:
        raise HTTPException(
            status_code=429,
            detail=f"Monthly page limit reached ({pages_used}/{page_limit}). "
            f"Upgrade your plan to continue translating.",
        )


@router.get("/jobs")
async def list_all_jobs(
    request: Request,
    status: str = Query(None),
    ids: str | None = Query(None),
    limit: int = Query(20, ge=1, le=200),
    offset: int = Query(0, ge=0),
    current_user: dict = Depends(get_current_user),
):
    """List recent translation jobs.

    Returns:
        List of recent jobs with status, filename, etc.
    """
    id_list = (
        [part.strip() for part in ids.split(",") if part.strip()]
        if ids is not None
        else None
    )
    if id_list is None and limit == 20 and offset == 0:
        jobs = await _resolve_jobs_fn("list_jobs", list_jobs, _ORIG_LIST_JOBS)(
            owner_id=current_user.get("id"), status=status
        )
    else:
        jobs = await _resolve_jobs_fn("list_jobs", list_jobs, _ORIG_LIST_JOBS)(
            limit=limit,
            owner_id=current_user.get("id"),
            status=status,
            offset=offset,
            ids=id_list,
        )
    return [
        {
            "id": j.id,
            "filename": j.filename,
            "file_type": j.file_type,
            "status": j.status,
            "progress": j.progress,
            "progress_message": j.progress_message,
            "error_message": j.error_message,
            "segments_count": j.segments_count,
            "xliff_path": getattr(j, "xliff_path", None),
            "export_xliff": bool(getattr(j, "export_xliff", False)),
            "no_translate": bool(getattr(j, "no_translate", False)),
            "duration_seconds": j.duration_seconds,
            "source_lang": getattr(j, "source_lang", None),
            "target_lang": getattr(j, "target_lang", None),
            "model": getattr(j, "model", None),
            "vision_model": getattr(j, "vision_model", None),
            "vision_lane": getattr(j, "vision_lane", None),
            "layout_mode": getattr(j, "layout_mode", "publish") or "publish",
            "translate_embedded_images": getattr(j, "translate_embedded_images", None),
            "created_at": str(j.created_at) if j.created_at else None,
        }
        for j in jobs
    ]


@router.get("/jobs/stream")
async def stream_job_events(
    request: Request, token: str | None = Query(default=None)
):
    """SSE endpoint — streams job status updates to the browser.

    Accepts `Authorization: Bearer <token>` header (preferred) or falls back
    to `token` query parameter for browser EventSource compatibility.
    """
    import asyncio
    import json

    from app.event_bus import event_bus

    auth_header = request.headers.get("Authorization", "")
    resolved_token = (
        auth_header[7:].strip()
        if len(auth_header) >= 7 and auth_header[:7].lower() == "bearer "
        else token
    )
    if not resolved_token:
        raise HTTPException(status_code=401, detail="Not authenticated")

    user = await authenticate_token(resolved_token)
    user_id = user.get("id")

    queue = event_bus.subscribe(user_id)

    async def event_generator():
        try:
            # 1. Send initial job list as the first event (with timeout)
            jobs = await asyncio.wait_for(
                _resolve_jobs_fn("list_jobs", list_jobs, _ORIG_LIST_JOBS)(
                    owner_id=user_id
                ),
                timeout=10.0,
            )
            initial_data = [
                {
                    "id": j.id,
                    "filename": j.filename,
                    "file_type": j.file_type,
                    "status": j.status,
                    "progress": j.progress,
                    "progress_message": j.progress_message,
                    "error_message": j.error_message,
                    "segments_count": j.segments_count,
                    "xliff_path": getattr(j, "xliff_path", None),
                    "export_xliff": bool(getattr(j, "export_xliff", False)),
                    "no_translate": bool(getattr(j, "no_translate", False)),
                    "duration_seconds": j.duration_seconds,
                    "source_lang": getattr(j, "source_lang", None),
                    "target_lang": getattr(j, "target_lang", None),
                    "model": getattr(j, "model", None),
                    "vision_model": getattr(j, "vision_model", None),
                    "vision_lane": getattr(j, "vision_lane", None),
                    "layout_mode": getattr(j, "layout_mode", "publish") or "publish",
                    "translate_embedded_images": getattr(j, "translate_embedded_images", None),
                    "created_at": str(j.created_at) if j.created_at else None,
                }
                for j in jobs
            ]
            yield f"event: init\ndata: {json.dumps(initial_data)}\n\n"

            # 2. Stream subsequent updates
            while True:
                if await request.is_disconnected():
                    break

                try:
                    event = await asyncio.wait_for(queue.get(), timeout=30.0)
                    yield event.to_sse()
                except asyncio.TimeoutError:
                    # Send keepalive comment to prevent connection drop
                    yield ": keepalive\n\n"
        finally:
            event_bus.unsubscribe(user_id, queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # Required for Nginx reverse proxy
        },
    )


@router.get("/jobs/{job_id}/attempts")
async def list_job_attempts(
    request: Request, job_id: str, current_user: dict = Depends(get_current_user)
):
    """Get execution attempts for a specific job."""
    job = await _resolve_jobs_fn("get_job", get_job, _ORIG_GET_JOB)(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    if job.owner_id != current_user.get("id"):
        raise HTTPException(status_code=403, detail="Not authorized to view this job")

    full_job_id, _ = _normalize_ids(job_id, job.id)
    attempts = await _resolve_jobs_fn(
        "get_job_attempts", get_job_attempts, _ORIG_GET_ATTEMPTS
    )(full_job_id)
    return {
        "job_id": full_job_id,
        "attempts": [
            {
                "attempt": a.attempt_number,
                "phase": a.phase,
                "success": a.success,
                "error_message": a.error_message,
                "duration_seconds": a.duration_seconds,
            }
            for a in attempts
        ],
    }


@router.get("/jobs/{job_id}")
async def get_job_detail(
    request: Request, job_id: str, current_user: dict = Depends(get_current_user)
):
    """Get job status and details.

    Returns:
        Job details with status, filename, output_path, etc.
    """
    job = await _resolve_jobs_fn("get_job", get_job, _ORIG_GET_JOB)(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    if job.owner_id != current_user.get("id"):
        raise HTTPException(status_code=403, detail="Not authorized to view this job")

    full_job_id, _ = _normalize_ids(job_id, job.id)
    attempts = await _resolve_jobs_fn(
        "get_job_attempts", get_job_attempts, _ORIG_GET_ATTEMPTS
    )(full_job_id)

    return {
        "id": job.id,
        "filename": job.filename,
        "file_type": job.file_type,
        "status": job.status,
        "progress": job.progress,
        "progress_message": job.progress_message,
        "error_message": job.error_message,
        "segments_count": job.segments_count,
        "output_path": job.output_path,
        "xliff_path": getattr(job, "xliff_path", None),
        "export_xliff": bool(getattr(job, "export_xliff", False)),
        "xliff_version": getattr(job, "xliff_version", "2.1") or "2.1",
        "no_translate": bool(getattr(job, "no_translate", False)),
        "duration_seconds": job.duration_seconds,
        "layout_preservation": getattr(job, "layout_preservation", None),
        "source_lang": getattr(job, "source_lang", None),
        "target_lang": getattr(job, "target_lang", None),
        "model": getattr(job, "model", None),
        "vision_model": getattr(job, "vision_model", None),
        "vision_lane": getattr(job, "vision_lane", None),
        "layout_mode": getattr(job, "layout_mode", "publish") or "publish",
        "translate_embedded_images": getattr(job, "translate_embedded_images", None),
        "created_at": str(job.created_at) if job.created_at else None,
        "updated_at": str(job.updated_at) if job.updated_at else None,
        "attempts": [
            {
                "attempt": a.attempt_number,
                "phase": a.phase,
                "success": a.success,
                "error_message": a.error_message,
                "duration_seconds": a.duration_seconds,
            }
            for a in attempts
        ],
    }


async def retry_job_core(
    app: Any,
    limit_ip: str,
    job_id: str,
    current_user: dict,
    *,
    model: str | None = None,
    vision_model: str | None = None,
    vision_lane: str | None = None,
    layout_mode: str | None = None,
    translate_embedded_images: bool | None = None,
    source_lang: str | None = None,
    target_lang: str | None = None,
    domain: str | None = None,
) -> dict[str, Any]:
    """Retry a failed or stuck translation job (shared domain service)."""
    import logging

    logger = logging.getLogger(__name__)

    limit_key = current_user.get("id") or limit_ip
    rate_res = upload_limiter.check(f"upload:{limit_key}")
    if inspect.isawaitable(rate_res):
        rate_res = await rate_res
    allowed, retry_after = (
        rate_res if isinstance(rate_res, tuple) else (bool(rate_res), 1.0)
    )
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="Too many uploads. Try again later.",
            headers={"Retry-After": str(int(retry_after) + 1)},
        )

    job = await _resolve_jobs_fn("get_job", get_job, _ORIG_GET_JOB)(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    # Ownership check
    if job.owner_id != current_user.get("id"):
        raise HTTPException(status_code=403, detail="Not authorized")

    full_job_id, clean_id = _normalize_ids(job_id, job.id)
    no_translate = bool(getattr(job, "no_translate", False))

    if not no_translate:
        await _enforce_retry_quota(current_user)

    pool = app.state.worker_pool

    # Prevent concurrent processing:
    # Block if it's newly queued, or if it's actively running in the worker pool (W-H4)
    is_active = False
    if hasattr(pool, "is_active") and callable(pool.is_active):
        res = pool.is_active(job_id) or pool.is_active(full_job_id)
        if isinstance(res, bool):
            is_active = res
        elif hasattr(pool, "_active_jobs") and isinstance(pool._active_jobs, (set, list)):
            is_active = (job_id in pool._active_jobs) or (full_job_id in pool._active_jobs)
    elif hasattr(pool, "_active_jobs"):
        is_active = (job_id in pool._active_jobs) or (full_job_id in pool._active_jobs)

    if job.status == "queued" or is_active:
        raise HTTPException(
            status_code=400,
            detail="Job is already queued or actively processing. Cannot retry.",
        )

    # Verify original file still exists in MinIO
    st = _get_storage()
    try:
        bucket, object_name = st.parse_s3_uri(job.file_path)
        if not st.object_exists(bucket, object_name):
            raise HTTPException(
                status_code=410,
                detail="Original file no longer exists on storage. Please re-upload.",
            )
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid file path in job record")

    # Validate ALL overrides BEFORE any destructive cleanup (storage / DB DELETEs)
    from app.routes.upload import validate_requested_model

    if source_lang is not None and not isinstance(source_lang, str):
        raise HTTPException(status_code=400, detail="Invalid source_lang: must be a string.")
    if target_lang is not None and not isinstance(target_lang, str):
        raise HTTPException(status_code=400, detail="Invalid target_lang: must be a string.")
    if domain is not None and not isinstance(domain, str):
        raise HTTPException(status_code=400, detail="Invalid domain: must be a string.")
    if model is not None and not isinstance(model, str):
        raise HTTPException(status_code=400, detail="Invalid model: must be a string.")
    if vision_model is not None and not isinstance(vision_model, str):
        raise HTTPException(status_code=400, detail="Invalid vision_model: must be a string.")
    if vision_lane is not None and not isinstance(vision_lane, str):
        raise HTTPException(status_code=400, detail="Invalid vision_lane: must be a string.")
    if layout_mode is not None and not isinstance(layout_mode, str):
        raise HTTPException(status_code=400, detail="Invalid layout_mode: must be a string.")
    if translate_embedded_images is not None and not isinstance(translate_embedded_images, bool):
        raise HTTPException(
            status_code=400,
            detail="Invalid translate_embedded_images: must be a boolean.",
        )

    eff_source_lang = source_lang or getattr(job, "source_lang", None)
    eff_target_lang = target_lang or getattr(job, "target_lang", None)
    eff_domain = domain or getattr(job, "domain", None)
    eff_model = (
        validate_requested_model(model, field_name="model")
        if model is not None
        else getattr(job, "model", None)
    )
    eff_vision_model = (
        validate_requested_model(vision_model, field_name="vision_model")
        if vision_model is not None
        else getattr(job, "vision_model", None)
    )
    raw_vision_lane = vision_lane if vision_lane is not None else getattr(job, "vision_lane", None)
    eff_vision = str(raw_vision_lane).strip().lower() if raw_vision_lane else None
    if eff_vision is not None and eff_vision not in ("auto", "measure", "regenerate"):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid vision_lane '{eff_vision}'. Expected one of: auto, measure, regenerate.",
        )

    raw_layout_mode = layout_mode if layout_mode is not None else getattr(job, "layout_mode", None)
    eff_layout_mode = str(raw_layout_mode).strip().lower() if raw_layout_mode else None
    if eff_layout_mode is not None and eff_layout_mode not in ("publish", "strict", "reflow"):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid layout_mode '{eff_layout_mode}'. Expected one of: publish, strict, reflow.",
        )

    if translate_embedded_images is not None:
        eff_translate_embedded: bool | None = translate_embedded_images
    else:
        raw_embedded = getattr(job, "translate_embedded_images", None)
        eff_translate_embedded = None if raw_embedded is None else bool(raw_embedded)

    # Clean up old outputs from MinIO (only after all validation succeeds)
    st.delete_job_outputs(full_job_id)

    # Clean up old DB records (segments + attempts) across both ID shapes
    cur_db = _get_db()
    for table in ("job_segments", "segment_reviews", "job_attempts"):
        try:
            await cur_db.query(
                f"DELETE {table} WHERE job_id = $full_jid OR job_id = $clean_id",
                {"full_jid": full_job_id, "clean_id": clean_id},
            )
        except Exception:
            pass

    reset_kwargs: dict[str, Any] = {
        "status": "queued",
        "progress": 0.0,
        "progress_message": None,
        "error_message": None,
        "output_path": None,
        "xliff_path": None,
        "segments_count": None,
        "duration_seconds": None,
        "layout_preservation": None,
    }
    if source_lang:
        reset_kwargs["source_lang"] = source_lang
    if target_lang:
        reset_kwargs["target_lang"] = target_lang
    if domain:
        reset_kwargs["domain"] = domain
    if model is not None:
        reset_kwargs["model"] = eff_model
    if vision_model is not None:
        reset_kwargs["vision_model"] = eff_vision_model
    if vision_lane is not None:
        reset_kwargs["vision_lane"] = eff_vision
    if layout_mode is not None:
        reset_kwargs["layout_mode"] = eff_layout_mode or "publish"
    if translate_embedded_images is not None:
        reset_kwargs["translate_embedded_images"] = eff_translate_embedded

    # Reset job status
    await _resolve_jobs_fn(
        "update_job_status", update_job_status, _ORIG_UPDATE_JOB_STATUS
    )(full_job_id, **reset_kwargs)

    # Re-submit to worker pool preserving original config flags
    from app.config import settings
    from app.worker import JobItem

    export_xliff = bool(
        getattr(job, "export_xliff", False) or getattr(job, "xliff_path", None)
    )
    xliff_version = getattr(job, "xliff_version", "2.1") or "2.1"
    webhook_url = getattr(job, "webhook_url", None)

    await pool.submit(
        JobItem(
            app=app,
            job_id=full_job_id,
            file_path=job.file_path,
            file_type=job.file_type,
            filename=job.filename,
            export_xliff=export_xliff,
            xliff_version=xliff_version,
            no_translate=no_translate,
            webhook_url=webhook_url,
            domain=eff_domain or settings.DEFAULT_DOMAIN,
            source_lang=eff_source_lang or settings.SOURCE_LANG,
            target_lang=eff_target_lang or settings.TARGET_LANG,
            owner_id=job.owner_id,
            model=eff_model,
            vision_model=eff_vision_model,
            vision_lane=eff_vision,
            layout_mode=eff_layout_mode or getattr(settings, "LAYOUT_MODE", "publish"),
            translate_embedded_images=eff_translate_embedded,
        )
    )

    logger.info(f"[{full_job_id}] Job retried by user {current_user.get('id')}")

    # Emit event so UI updates instantly
    from app.event_bus import JobEvent, event_bus

    await event_bus.publish(
        JobEvent(
            job_id=full_job_id,
            owner_id=job.owner_id or "",
            event_type="queued",
            data={
                "status": "queued",
                "progress": 0.0,
                "message": "Job retried...",
                "layout_preservation": None,
            },
        )
    )

    return {
        "job_id": full_job_id,
        "status": "queued",
        "queue_depth": pool.queue_size,
        "active_jobs": pool.active_count,
    }


@router.post("/jobs/{job_id}/retry")
async def retry_job(
    request: Request,
    job_id: str,
    current_user: dict = Depends(require_scope("translate")),
):
    """Retry a failed or stuck translation job."""
    return await retry_job_core(
        request.app,
        client_ip(request),
        job_id,
        current_user,
    )


async def delete_job_core(job_id: str, current_user: dict) -> dict[str, str]:
    """Permanently delete a job and ALL associated files (shared domain service)."""
    import logging

    logger = logging.getLogger(__name__)

    job = await _resolve_jobs_fn("get_job", get_job, _ORIG_GET_JOB)(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    # Ownership check
    if job.owner_id != current_user.get("id"):
        raise HTTPException(status_code=403, detail="Not authorized")

    full_jid, clean_id = _normalize_ids(job_id, job.id)

    # 1. Delete original upload from MinIO
    st = _get_storage()
    if getattr(job, "file_path", None):
        try:
            bucket, object_name = st.parse_s3_uri(job.file_path)
            st.delete_object(bucket, object_name)
        except Exception as e:
            logger.warning(f"[{full_jid}] Could not delete upload file: {e}")

    # 2. Delete all output files from MinIO
    st.delete_job_outputs(full_jid)

    # 3. Delete DB records
    cur_db = _get_db()
    for table in ("job_segments", "segment_reviews", "job_attempts", "execution_receipts"):
        try:
            await cur_db.query(
                f"DELETE {table} WHERE job_id = $full_jid OR job_id = $clean_id",
                {"full_jid": full_jid, "clean_id": clean_id},
            )
        except Exception as e:
            logger.warning(f"[{full_jid}] Could not delete {table}: {e}")

    await cur_db.delete(full_jid)

    logger.info(f"[{full_jid}] Job permanently deleted by user {current_user.get('id')}")

    return {"message": f"Job {job_id} deleted"}


@router.delete("/jobs/{job_id}")
async def delete_job(
    request: Request,
    job_id: str,
    current_user: dict = Depends(require_scope("translate")),
):
    """Permanently delete a job and ALL associated files."""
    return await delete_job_core(job_id, current_user)
