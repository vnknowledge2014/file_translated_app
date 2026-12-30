"""Upload route — POST /api/upload → save file + create job + queue to worker pool."""

import inspect
import logging
import os
import re
import uuid

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile

import app.storage as _storage_mod
from app.auth import require_scope
from app.config import settings
from app.database import create_job
from app.security import UnsafeURLError, client_ip, upload_limiter, validate_webhook_url
from app.utils import file_detect
from app.utils.file_detect import detect_file_type
from app.utils.http_headers import sanitize_filename
from app.worker import JobItem

router = APIRouter()
logger = logging.getLogger(__name__)
_DEFAULT_STORAGE_SENTINEL = getattr(_storage_mod, "_DEFAULT_STORAGE", _storage_mod.storage)
storage = _DEFAULT_STORAGE_SENTINEL


def _get_storage():
    if storage is not _DEFAULT_STORAGE_SENTINEL:
        return storage
    if _storage_mod.storage is not _DEFAULT_STORAGE_SENTINEL:
        return _storage_mod.storage
    return storage


def _fallback_verify_signature(header_bytes: bytes, file_type: str) -> bool:
    """Validate basic file magic bytes when file_detect.verify_file_signature is absent."""
    if not header_bytes:
        return False
    ft = (file_type or "").lower().lstrip(".")
    if ft == "epub":
        return header_bytes.startswith(b"PK\x03\x04")
    if ft in {"docx", "xlsx", "pptx"}:
        return header_bytes.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"))
    if ft == "pdf":
        return header_bytes.startswith(b"%PDF")
    if ft == "png":
        return header_bytes.startswith(b"\x89PNG\r\n")
    if ft in {"jpg", "jpeg"}:
        return header_bytes.startswith(b"\xff\xd8\xff")
    if ft == "webp":
        return (
            len(header_bytes) >= 12
            and header_bytes[:4] == b"RIFF"
            and header_bytes[8:12] == b"WEBP"
        )
    if ft in {"tiff", "tif"}:
        return header_bytes.startswith((b"II*\x00", b"MM\x00*"))
    if ft in {"txt", "md", "csv"}:
        if header_bytes.startswith(
            (b"PK\x03\x04", b"%PDF", b"\x89PNG", b"\xff\xd8\xff", b"MZ", b"\x7fELF")
        ):
            return False
        if header_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
            return True
        return b"\x00" not in header_bytes
    if ft in {"svg", "html", "htm"}:
        if header_bytes.startswith(
            (b"PK\x03\x04", b"%PDF", b"\x89PNG", b"\xff\xd8\xff", b"MZ", b"\x7fELF")
        ):
            return False
        if not header_bytes.startswith((b"\xff\xfe", b"\xfe\xff")) and b"\x00" in header_bytes:
            return False
        prefix = header_bytes.decode("utf-8", errors="ignore").lstrip("\ufeff \t\r\n").lower()
        if ft == "svg":
            return "<svg" in prefix or prefix.startswith("<?xml") or "<!doctype svg" in prefix
        return "<" in prefix and (
            "<!doctype" in prefix
            or "<html" in prefix
            or "<head" in prefix
            or "<body" in prefix
            or "<div" in prefix
            or "<p" in prefix
            or "<h1" in prefix
            or "<meta" in prefix
            or "<title" in prefix
            or "<section" in prefix
            or "<article" in prefix
            or "<table" in prefix
            or "<svg" in prefix
            or "<!--" in prefix
        )
    return False


_VALID_VISION_LANES = frozenset({"auto", "measure", "regenerate"})
_VALID_LAYOUT_MODES = frozenset({"publish", "strict", "reflow"})
_MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9._:/-]+$")
_MAX_MODEL_NAME_LEN = 128


def _unwrap_form_str(val: object) -> str | None:
    if isinstance(val, str):
        cleaned = val.strip()
        return cleaned or None
    return None


def _unwrap_form_optional_bool(val: object, *, field_name: str = "translate_embedded_images") -> bool | None:
    """Parse tri-state form value into ``None``, ``True``, or ``False``."""
    if val is None:
        return None
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        cleaned = val.strip().lower()
        if cleaned in ("", "auto", "none", "null"):
            return None
        if cleaned in ("true", "1", "yes"):
            return True
        if cleaned in ("false", "0", "no"):
            return False
        raise HTTPException(
            status_code=400,
            detail=f"Invalid {field_name} '{val}'. Expected 'auto', 'true', or 'false'.",
        )
    return None


def validate_requested_model(
    raw_model: object,
    *,
    field_name: str = "model",
) -> str | None:
    """Validate user-supplied model override for multi-tenant safety (M9).

    Enforces:
    - Non-empty string check (empty/None returns None).
    - No control chars or embedded whitespace.
    - Max length <= 128 chars.
    - Strict character set ``^[A-Za-z0-9._:/-]+$``.
    - Optional ``settings.ALLOWED_MODELS`` allowlist enforcement.
    - Rejects unauthorized ``:cloud`` / ``-cloud`` overrides on Ollama and ANY
      non-default override on non-local backends (``LLM_BACKEND != "ollama"``)
      in non-dev multi-tenant mode unless explicitly allowlisted or matching
      configured default ``MODEL`` / ``MODEL_VISION``.
    """
    if raw_model is None or not isinstance(raw_model, str):
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_model):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid {field_name}: contains control characters.",
        )
    cleaned = raw_model.strip()
    if not cleaned:
        return None
    if len(cleaned) > _MAX_MODEL_NAME_LEN:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid {field_name}: exceeds maximum length of {_MAX_MODEL_NAME_LEN} characters.",
        )
    if not _MODEL_NAME_RE.fullmatch(cleaned):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid {field_name} '{cleaned}': only [A-Za-z0-9._:/-] characters are allowed.",
        )

    allowed = list(getattr(settings, "ALLOWED_MODELS", []) or [])
    if allowed:
        if cleaned not in allowed:
            raise HTTPException(
                status_code=403,
                detail=f"Requested {field_name} '{cleaned}' is not permitted by ALLOWED_MODELS.",
            )
        return cleaned

    app_env = str(getattr(settings, "APP_ENV", "development") or "development").strip().lower()
    is_non_dev = app_env not in ("development", "dev", "test", "local")
    if is_non_dev:
        configured_defaults = {
            m
            for m in (
                str(getattr(settings, "MODEL", "") or "").strip(),
                str(getattr(settings, "MODEL_VISION", "") or "").strip(),
            )
            if m
        }
        llm_backend = str(getattr(settings, "LLM_BACKEND", "ollama") or "ollama").strip().lower()
        if llm_backend != "ollama":
            if cleaned not in configured_defaults:
                raise HTTPException(
                    status_code=403,
                    detail=(
                        f"Unauthorized {field_name} override '{cleaned}' for backend '{llm_backend}'. "
                        "Configure ALLOWED_MODELS to permit additional models."
                    ),
                )
            return cleaned

        low = cleaned.lower()
        is_cloud_tag = low.endswith(":cloud") or "-cloud" in low or ":cloud-" in low
        if is_cloud_tag and cleaned not in configured_defaults:
            raise HTTPException(
                status_code=403,
                detail=(
                    f"Unauthorized cloud {field_name} '{cleaned}'. "
                    "Configure ALLOWED_MODELS to permit additional cloud models."
                ),
            )
    return cleaned


def _check_uploaded_signature(
    header_bytes: bytes, temp_path: str, file_type: str
) -> bool:
    """Verify uploaded file content matches its declared extension."""
    checker = getattr(file_detect, "verify_file_signature", None)
    if callable(checker):
        try:
            sig = inspect.signature(checker)
            params = list(sig.parameters.values())
            first_name = params[0].name.lower() if params else ""
            if "path" in first_name and "bytes" not in str(params[0].annotation):
                res = checker(temp_path, file_type)
            else:
                res = checker(header_bytes, file_type)
        except TypeError:
            res = checker(temp_path, file_type)
        ok = bool(res[0]) if isinstance(res, tuple) else bool(res)
        if not ok and file_type == "png" and 6 <= len(header_bytes) < 8:
            return header_bytes.startswith(b"\x89PNG\r\n")
        return ok
    return _fallback_verify_signature(header_bytes, file_type)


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


@router.post("/upload")
async def upload_file(
    request: Request,
    file: UploadFile = File(...),
    export_xliff: bool = Form(False),
    xliff_version: str = Form("2.1"),
    no_translate: bool = Form(False),
    webhook_url: str = Form(None),
    domain: str = Form(None),
    source_lang: str = Form(None),
    target_lang: str = Form(None),
    model: str | None = Form(None),
    vision_model: str | None = Form(None),
    vision_lane: str | None = Form(None),
    layout_mode: str | None = Form(None),
    translate_embedded_images: str | None = Form(None),
    current_user: dict = Depends(require_scope("translate")),
):
    """Upload a document for translation.

    Validates file type and magic-byte signature, saves to MinIO, creates job
    record, and submits to the worker pool queue.

    Returns:
        {"job_id": str, "filename": str, "file_type": str, "status": "queued",
         "queue_depth": int, "active_jobs": int}
    """
    # ── Rate limit per user (uploads are expensive: LLM time + storage) ──
    limit_key = current_user.get("id") or client_ip(request)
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

    # ── Validate the callback URL before it is ever stored or dialled ──
    # Unvalidated, this is a server-side request forgery primitive: the worker
    # POSTs to whatever is supplied, from inside the Docker network.
    try:
        webhook_url = validate_webhook_url(webhook_url)
    except UnsafeURLError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    eff_model = validate_requested_model(model, field_name="model")
    eff_vision_model = validate_requested_model(vision_model, field_name="vision_model")
    eff_vision_lane_raw = _unwrap_form_str(vision_lane)
    eff_vision_lane = eff_vision_lane_raw.lower() if eff_vision_lane_raw else None
    if eff_vision_lane is not None and eff_vision_lane not in _VALID_VISION_LANES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid vision_lane '{eff_vision_lane}'. Expected one of: auto, measure, regenerate.",
        )

    eff_layout_mode_raw = _unwrap_form_str(layout_mode)
    eff_layout_mode = (
        eff_layout_mode_raw.lower()
        if eff_layout_mode_raw
        else getattr(settings, "LAYOUT_MODE", "publish")
    )
    if eff_layout_mode not in _VALID_LAYOUT_MODES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid layout_mode '{eff_layout_mode}'. Expected one of: publish, strict, reflow.",
        )

    eff_translate_embedded = _unwrap_form_optional_bool(translate_embedded_images)

    # Validate file type
    raw_name = file.filename or ""
    safe_filename = sanitize_filename(raw_name) if raw_name else "unknown"
    file_type = detect_file_type(safe_filename)
    if not file_type:
        raise HTTPException(
            status_code=415, detail=f"Unsupported file type: {safe_filename}"
        )

    # ── Plan enforcement (lazy evaluation — no cron needed) ──
    from datetime import datetime, timezone

    from app.database import db
    from app.routes.billing import PLAN_LIMITS

    user_id = current_user.get("id")
    plan = current_user.get("plan", "free")
    pages_used = int(current_user.get("pages_used_month", 0) or 0)
    needs_db_update = False
    update_fields: dict = {}

    # 1. Plan expiry check — auto-downgrade to free if expired
    plan_expires_at = current_user.get("plan_expires_at")
    if plan not in ("free",) and plan_expires_at:
        try:
            exp = datetime.fromisoformat(str(plan_expires_at).replace("Z", "+00:00"))
            if datetime.now(timezone.utc) > exp:
                logger.info(f"Plan expired for user {user_id}: {plan} → free")
                plan = "free"
                update_fields["plan"] = "free"
                update_fields["pages_limit"] = PLAN_LIMITS["free"]
                update_fields["plan_expires_at"] = None
                needs_db_update = True
        except (ValueError, TypeError):
            pass

    # 2. Monthly usage reset — reset counter ONLY when an existing reset date has passed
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
        # Initialize usage_reset_date without wiping already-accumulated pages_used
        update_fields["usage_reset_date"] = next_reset.isoformat()
        needs_db_update = True

    if should_reset:
        pages_used = 0
        update_fields["pages_used_month"] = 0
        update_fields["usage_reset_date"] = next_reset.isoformat()
        needs_db_update = True

    # Persist any changes
    if needs_db_update and user_id:
        try:
            set_clauses = ", ".join(f"{k} = ${k}" for k in update_fields)
            await db.query(
                f"UPDATE type::record($uid) SET {set_clauses}",
                {"uid": user_id, **update_fields},
            )
        except Exception as e:
            logger.warning(f"Failed to update user plan/usage: {e}")

    # 3. Quota check (skip when no_translate=True since LLM translation is bypassed)
    if not no_translate:
        raw_limit = update_fields.get("pages_limit") or current_user.get("pages_limit")
        page_limit = int(raw_limit) if raw_limit is not None else PLAN_LIMITS.get(plan, 100)
        if pages_used >= page_limit:
            raise HTTPException(
                status_code=429,
                detail=f"Monthly page limit reached ({pages_used}/{page_limit}). "
                f"Upgrade your plan to continue translating.",
            )

    # Save to temp directory first
    unique_prefix = uuid.uuid4().hex[:8]
    object_name = f"{unique_prefix}_{safe_filename}"
    temp_path = os.path.join(settings.TEMP_DIR, object_name)
    os.makedirs(os.path.dirname(temp_path), exist_ok=True)

    # Stream file to disk in chunks to avoid loading entire file into memory (OOM prevention)
    total_size = 0
    chunk_size = 64 * 1024  # 64KB chunks
    header_bytes = bytearray()
    try:
        with open(temp_path, "wb") as f:
            while True:
                chunk = await file.read(chunk_size)
                if not chunk:
                    break
                if len(header_bytes) < 1024:
                    needed = 1024 - len(header_bytes)
                    header_bytes.extend(chunk[:needed])
                total_size += len(chunk)
                if settings.MAX_FILE_SIZE and total_size > settings.MAX_FILE_SIZE:
                    f.close()
                    if os.path.exists(temp_path):
                        os.remove(temp_path)
                    raise HTTPException(
                        status_code=413,
                        detail=f"File too large. Maximum size: {settings.MAX_FILE_SIZE // (1024 * 1024)}MB",
                    )
                f.write(chunk)

        if not _check_uploaded_signature(bytes(header_bytes), temp_path, file_type):
            if os.path.exists(temp_path):
                os.remove(temp_path)
            raise HTTPException(
                status_code=400,
                detail=f"File content does not match .{file_type} signature",
            )
    except HTTPException:
        raise
    except Exception:
        if os.path.exists(temp_path):
            os.remove(temp_path)
        raise

    # Upload to MinIO
    st = _get_storage()
    try:
        s3_uri = st.upload_file(st.uploads_bucket, object_name, temp_path)
    finally:
        # Clean up temp file
        if os.path.exists(temp_path):
            os.remove(temp_path)

    # Create job record (persisting upload options, model/layout overrides, and webhook_url)
    job = await create_job(
        filename=safe_filename,
        file_type=file_type,
        file_path=s3_uri,
        domain=domain or settings.DEFAULT_DOMAIN,
        source_lang=source_lang or settings.SOURCE_LANG,
        target_lang=target_lang or settings.TARGET_LANG,
        owner_id=current_user.get("id"),
        export_xliff=export_xliff,
        xliff_version=xliff_version,
        no_translate=no_translate,
        webhook_url=webhook_url,
        model=eff_model,
        vision_model=eff_vision_model,
        vision_lane=eff_vision_lane,
        layout_mode=eff_layout_mode,
        translate_embedded_images=eff_translate_embedded,
    )
    job_id = job.id

    # Submit to worker pool (bounded by MAX_WORKERS)
    pool = request.app.state.worker_pool
    await pool.submit(
        JobItem(
            app=request.app,
            job_id=job_id,
            file_path=s3_uri,
            file_type=file_type,
            filename=safe_filename,
            export_xliff=export_xliff,
            xliff_version=xliff_version,
            no_translate=no_translate,
            webhook_url=webhook_url,
            domain=domain or settings.DEFAULT_DOMAIN,
            source_lang=source_lang or settings.SOURCE_LANG,
            target_lang=target_lang or settings.TARGET_LANG,
            owner_id=current_user.get("id"),
            model=eff_model,
            vision_model=eff_vision_model,
            vision_lane=eff_vision_lane,
            layout_mode=eff_layout_mode,
            translate_embedded_images=eff_translate_embedded,
        )
    )

    from app.routes.gap_graphql import invalidate_response_cache_for_tenant

    invalidate_response_cache_for_tenant(current_user.get("id"), include_admin=True)

    return {
        "job_id": job_id,
        "filename": safe_filename,
        "file_type": file_type,
        "status": "queued",
        "layout_mode": eff_layout_mode,
        "vision_lane": eff_vision_lane,
        "model": eff_model,
        "translate_embedded_images": eff_translate_embedded,
        "queue_depth": pool.queue_size,
        "active_jobs": pool.active_count,
    }
