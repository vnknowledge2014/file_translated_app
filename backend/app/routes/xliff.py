"""XLIFF routes — import reviewed XLIFF and download XLIFF for jobs."""

import inspect
import logging
import os
import uuid
import xml.etree.ElementTree as ET
import zipfile

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse

from app.agent.extractor import extract_document
from app.agent.reconstructor import reconstruct_document, reconstruct_plaintext
from app.agent.xliff import (
    detect_xliff_target_lang,
    import_xliff,
    merge_xliff_into_segments,
)
from app.auth import require_scope
from app.config import settings
from app.database import get_job, update_job
from app.security import client_ip, upload_limiter
from app.utils import file_detect
from app.utils.file_detect import detect_file_type
from app.utils.http_headers import build_content_disposition, sanitize_filename
from app.utils.safe_xml import UnsafeXMLError

router = APIRouter()
logger = logging.getLogger(__name__)

_VISUAL_FORMATS: frozenset[str] = frozenset(
    {"pdf", "png", "jpg", "jpeg", "webp", "tiff", "tif"}
)
_CHUNK_SIZE = 1024 * 1024  # 1 MB


def _fallback_sig_check(header_bytes: bytes, file_type: str) -> bool:
    """Validate basic magic bytes when file_detect.verify_file_signature is absent."""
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
    return False


def _verify_document_signature(
    header_bytes: bytes, file_path: str, file_type: str
) -> bool:
    """Delegate signature verification to file_detect if available, else fallback."""
    checker = getattr(file_detect, "verify_file_signature", None)
    if callable(checker):
        try:
            sig = inspect.signature(checker)
            params = list(sig.parameters.values())
            first_name = params[0].name.lower() if params else ""
            if "path" in first_name and "bytes" not in str(params[0].annotation):
                res = checker(file_path, file_type)
            else:
                res = checker(header_bytes, file_type)
        except TypeError:
            res = checker(file_path, file_type)
        if isinstance(res, tuple):
            return bool(res[0])
        return bool(res)
    return _fallback_sig_check(header_bytes, file_type)


def _is_plausible_xml_header(header_bytes: bytes) -> bool:
    """Reject empty or obvious binary payloads uploaded as XLIFF."""
    if not header_bytes:
        return False
    if header_bytes.startswith(
        (b"PK\x03\x04", b"%PDF", b"\x89PNG", b"\xff\xd8\xff", b"MZ", b"\x7fELF")
    ):
        return False
    if header_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
        return True
    if b"\x00" in header_bytes:
        return False
    stripped = header_bytes.lstrip()
    if stripped.startswith(b"\xef\xbb\xbf"):
        stripped = stripped[3:].lstrip()
    return stripped.startswith(b"<")


async def _enforce_upload_limit(request: Request, current_user: dict) -> None:
    """Enforce per-user upload rate limit on XLIFF reconstruction routes."""
    uid = current_user.get("id") or client_ip(request)
    res = upload_limiter.check(f"upload:{uid}")
    if inspect.isawaitable(res):
        res = await res
    if isinstance(res, tuple):
        allowed, retry_after = res
    else:
        allowed, retry_after = bool(res), 1.0
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="Too many uploads. Try again later.",
            headers={"Retry-After": str(int(retry_after) + 1)},
        )


async def _stream_upload_to_disk(upload: UploadFile, dest_path: str) -> bytes:
    """Stream an UploadFile in 1 MB chunks enforcing settings.MAX_FILE_SIZE."""
    total_size = 0
    header = bytearray()
    with open(dest_path, "wb") as f:
        while True:
            chunk = await upload.read(_CHUNK_SIZE)
            if not chunk:
                break
            if len(header) < 1024:
                needed = 1024 - len(header)
                header.extend(chunk[:needed])
            total_size += len(chunk)
            if settings.MAX_FILE_SIZE and total_size > settings.MAX_FILE_SIZE:
                f.close()
                if os.path.exists(dest_path):
                    os.remove(dest_path)
                max_mb = max(1, settings.MAX_FILE_SIZE // (1024 * 1024))
                raise HTTPException(
                    status_code=413,
                    detail=f"File too large. Maximum size: {max_mb}MB",
                )
            f.write(chunk)
    return bytes(header)


@router.post("/import-xliff")
async def import_xliff_route(
    request: Request,
    xliff_file: UploadFile = File(..., description="Reviewed XLIFF (.xlf) file"),
    original_file: UploadFile = File(..., description="Original source document"),
    current_user: dict = Depends(require_scope("translate")),
):
    """Import reviewed XLIFF and reconstruct translated document.

    Steps:
    1. Save both files to temp (bounded by MAX_FILE_SIZE)
    2. Validate file type and magic-byte signatures
    3. Extract segments from original
    4. Import XLIFF translations
    5. Merge translations into segments
    6. Reconstruct output document

    Returns:
        Translated file as download.
    """
    await _enforce_upload_limit(request, current_user)

    raw_orig_name = original_file.filename or ""
    safe_filename = sanitize_filename(raw_orig_name) if raw_orig_name else "unknown"
    file_type = detect_file_type(safe_filename)
    if not file_type:
        raise HTTPException(
            status_code=400, detail=f"Unsupported file type: {safe_filename}"
        )
    if file_type in _VISUAL_FORMATS:
        raise HTTPException(
            status_code=400,
            detail=f"Synchronous XLIFF reconstruction is not supported for .{file_type} files",
        )

    from app.storage import storage

    temp_dir = settings.TEMP_DIR
    os.makedirs(temp_dir, exist_ok=True)

    unique_prefix = uuid.uuid4().hex[:8]
    original_path = os.path.join(temp_dir, f"{unique_prefix}_{safe_filename}")
    safe_xliff = sanitize_filename(xliff_file.filename or "import.xlf")
    xliff_path = os.path.join(temp_dir, f"{unique_prefix}_{safe_xliff}")
    temp_output_path: str | None = None

    try:
        orig_header = await _stream_upload_to_disk(original_file, original_path)
        if not _verify_document_signature(orig_header, original_path, file_type):
            raise HTTPException(
                status_code=400,
                detail=f"File content does not match .{file_type} signature",
            )

        xliff_header = await _stream_upload_to_disk(xliff_file, xliff_path)
        if not _is_plausible_xml_header(xliff_header):
            raise HTTPException(
                status_code=400,
                detail="Invalid XLIFF file: expected XML content",
            )

        # Extract → Import XLIFF → Merge → Reconstruct
        segments = extract_document(file_type, original_path)
        xliff_segs = import_xliff(xliff_path)
        xliff_target_lang = detect_xliff_target_lang(xliff_path) or settings.TARGET_LANG
        safe_lang = "".join(
            ch for ch in xliff_target_lang if ch.isalnum() or ch in ("-", "_")
        ) or "vi"
        segments = merge_xliff_into_segments(segments, xliff_segs)

        base, ext = os.path.splitext(safe_filename)
        output_filename = f"{unique_prefix}_{base}_{safe_lang}{ext}"
        temp_output_path = os.path.join(temp_dir, output_filename)

        if file_type in ("txt", "md", "csv"):
            reconstruct_plaintext(original_path, segments, temp_output_path)
        else:
            reconstruct_document(
                file_type,
                original_path,
                segments,
                temp_output_path,
                target_lang=xliff_target_lang,
            )

        # Upload reconstructed file to MinIO
        final_s3_uri = storage.upload_file(
            storage.outputs_bucket, f"xliff_imports/{output_filename}", temp_output_path
        )
        logger.info(f"XLIFF import reconstructed → {final_s3_uri}")

        dl_filename = f"{base}_{safe_lang}{ext}"
        # Stream back to user
        return StreamingResponse(
            storage.get_object_stream(
                storage.outputs_bucket, f"xliff_imports/{output_filename}"
            ),
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": build_content_disposition(dl_filename),
            },
        )

    except HTTPException:
        raise
    except (UnsafeXMLError, ET.ParseError, ValueError, zipfile.BadZipFile) as exc:
        logger.warning(f"XLIFF import rejected invalid input: {exc}")
        raise HTTPException(
            status_code=400, detail=f"Invalid XLIFF or document file: {exc}"
        ) from exc
    except Exception as exc:
        logger.error(f"XLIFF import failed: {exc}", exc_info=True)
        raise HTTPException(status_code=500, detail="XLIFF import failed") from exc
    finally:
        for p in (original_path, xliff_path, temp_output_path):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except Exception:
                    pass


@router.post("/upload/{job_id}/xliff")
@router.post("/jobs/{job_id}/xliff")
async def reimport_job_xliff(
    request: Request,
    job_id: str,
    file: UploadFile = File(..., description="Reviewed XLIFF (.xlf) file"),
    current_user: dict = Depends(require_scope("translate")),
):
    """Re-import a reviewed XLIFF file for an existing translation job.

    Downloads the job's original source document from MinIO, merges the
    reviewed XLIFF segments, reconstructs the document, uploads the updated
    output back to MinIO, and updates job.output_path.
    """
    await _enforce_upload_limit(request, current_user)

    job = await get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    if job.owner_id != current_user.get("id"):
        raise HTTPException(
            status_code=403, detail="Not authorized to modify this job"
        )

    if job.file_type in _VISUAL_FORMATS or not job.file_path:
        raise HTTPException(
            status_code=400,
            detail=f"XLIFF re-import is not supported for .{job.file_type} jobs",
        )

    from app.storage import storage

    temp_dir = settings.TEMP_DIR
    os.makedirs(temp_dir, exist_ok=True)

    unique_prefix = uuid.uuid4().hex[:8]
    safe_job_name = sanitize_filename(job.filename or f"document.{job.file_type}")
    safe_xliff = sanitize_filename(file.filename or "reviewed.xlf")

    xliff_temp_path = os.path.join(temp_dir, f"rexliff_{unique_prefix}_{safe_xliff}")
    temp_in_path = os.path.join(temp_dir, f"rein_{unique_prefix}_{safe_job_name}")
    temp_out_path: str | None = None

    try:
        xliff_header = await _stream_upload_to_disk(file, xliff_temp_path)
        if not _is_plausible_xml_header(xliff_header):
            raise HTTPException(
                status_code=400,
                detail="Invalid XLIFF file: expected XML content",
            )

        try:
            in_bucket, in_object = storage.parse_s3_uri(job.file_path)
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail="Invalid source file path on job"
            ) from exc

        storage.download_file(in_bucket, in_object, temp_in_path)

        segments = extract_document(job.file_type, temp_in_path)
        xliff_segs = import_xliff(xliff_temp_path)
        xliff_target_lang = (
            detect_xliff_target_lang(xliff_temp_path)
            or getattr(job, "target_lang", None)
            or settings.TARGET_LANG
        )
        safe_lang = "".join(
            ch for ch in str(xliff_target_lang) if ch.isalnum() or ch in ("-", "_")
        ) or "vi"
        merged_segments = merge_xliff_into_segments(segments, xliff_segs)

        base, ext = os.path.splitext(safe_job_name)
        if not ext:
            ext = f".{job.file_type}"
        out_filename = f"{base}_{safe_lang}{ext}"
        temp_out_path = os.path.join(
            temp_dir, f"reout_{unique_prefix}_{out_filename}"
        )

        if job.file_type in ("txt", "md", "csv"):
            reconstruct_plaintext(temp_in_path, merged_segments, temp_out_path)
        else:
            reconstruct_document(
                job.file_type,
                temp_in_path,
                merged_segments,
                temp_out_path,
                target_lang=xliff_target_lang,
                layout_mode=getattr(job, "layout_mode", "publish") or "publish",
            )

        full_job_id = job.id or f"jobs:{job_id.split(':', 1)[-1]}"
        s3_uri = storage.upload_file(
            storage.outputs_bucket, f"{full_job_id}/{out_filename}", temp_out_path
        )
        await update_job(full_job_id, status="completed", output_path=s3_uri)
        from app.routes.gap_graphql import invalidate_response_cache_for_tenant

        invalidate_response_cache_for_tenant(current_user.get("id"), include_admin=True)
        logger.info(f"[{full_job_id}] Per-job XLIFF re-imported → {s3_uri}")

        return {
            "status": "completed",
            "job_id": full_job_id,
            "output_path": s3_uri,
        }

    except HTTPException:
        raise
    except (UnsafeXMLError, ET.ParseError, ValueError, zipfile.BadZipFile) as exc:
        logger.warning(f"[{job_id}] Per-job XLIFF re-import rejected: {exc}")
        raise HTTPException(
            status_code=400, detail=f"Invalid XLIFF or document file: {exc}"
        ) from exc
    except Exception as exc:
        logger.error(f"[{job_id}] Per-job XLIFF re-import failed: {exc}", exc_info=True)
        raise HTTPException(
            status_code=500, detail="Per-job XLIFF re-import failed"
        ) from exc
    finally:
        for p in (xliff_temp_path, temp_in_path, temp_out_path):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except Exception:
                    pass
