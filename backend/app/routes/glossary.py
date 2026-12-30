"""Glossary routes — GET, POST (upload .csv/.tsv/.xlsx/.json), DELETE.

Supports multilingual glossaries with configurable source/target language pairs.
"""

import csv
import io

from fastapi import (
    APIRouter,
    File,
    Request,
    UploadFile,
    HTTPException,
    Form,
    Query,
    Depends,
)
from fastapi.responses import Response

from app.agent.glossary import (
    MAX_GLOSSARY_ENTRIES,
    GlossaryFormatError,
    parse_glossary_bytes,
)
from app.auth import require_scope
from app.config import settings
import app.database as _db_mod
from app.languages import get_language, list_languages
from app.utils.http_headers import build_content_disposition

router = APIRouter()
binary_router = APIRouter()

_ORIG_GET_GLOSSARY = _db_mod.get_all_glossary_terms
_ORIG_ADD_GLOSSARY = _db_mod.add_glossary_terms
_ORIG_DEL_GLOSSARY = _db_mod.delete_glossary_term
get_all_glossary_terms = _ORIG_GET_GLOSSARY
add_glossary_terms = _ORIG_ADD_GLOSSARY
delete_glossary_term = _ORIG_DEL_GLOSSARY


def _resolve_glossary_fn(name: str, local_fn, orig_fn):
    return local_fn if local_fn is not orig_fn else getattr(_db_mod, name)


def _canonical_lang_param(code: str, allow_auto: bool = False) -> str:
    clean = (code or "").strip()
    if allow_auto and clean.lower() == "auto":
        return "auto"
    try:
        return get_language(clean).code
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/glossary")
async def get_glossary(
    request: Request,
    source_lang: str = Query(None),
    target_lang: str = Query(None),
    domain: str = Query(None),
    current_user: dict = Depends(require_scope("read")),
):
    """Get all glossary terms, optionally filtered by language pair and domain."""
    sl = _canonical_lang_param(source_lang or settings.SOURCE_LANG, allow_auto=True)
    tl = _canonical_lang_param(target_lang or settings.TARGET_LANG, allow_auto=False)
    dom = (domain or settings.DEFAULT_DOMAIN).strip()

    terms = await _resolve_glossary_fn(
        "get_all_glossary_terms", get_all_glossary_terms, _ORIG_GET_GLOSSARY
    )(
        source_lang=sl,
        target_lang=tl,
        domain=dom,
        owner_id=current_user.get("id"),
        include_auto_fallback=(sl != "auto"),
    )
    return {
        "source_lang": sl,
        "target_lang": tl,
        "terms": [
            {
                "id": t.id,
                "source_text": t.source_text,
                "target_text": t.target_text,
                # Backward-compatible aliases
                "jp": t.source_text,
                "vi": t.target_text,
                "context": t.context,
                "source_lang": t.source_lang,
                "target_lang": t.target_lang,
                "domain": t.domain,
                "created_at": t.created_at.isoformat() if t.created_at else None,
            }
            for t in terms
        ],
    }


@router.get("/languages")
async def get_languages():
    """List all supported languages for the UI language selector."""
    return {
        "languages": list_languages(),
        "current": {
            "source": settings.SOURCE_LANG,
            "target": settings.TARGET_LANG,
        },
    }


@binary_router.post("/glossary/upload")
async def upload_glossary(
    request: Request,
    file: UploadFile = File(...),
    replace: bool = Form(True),
    source_lang: str = Form(None),
    target_lang: str = Form(None),
    domain: str = Form(None),
    current_user: dict = Depends(require_scope("translate")),
):
    """Upload a glossary file (.csv, .tsv, .xlsx, or .json).

    Automatically detects multilingual headers (Source/Target/Context,
    原文/訳語/備考, Tiếng Nhật/Tiếng Việt/Ghi chú) and UTF-8 / Shift-JIS encodings.
    """
    sl = _canonical_lang_param(source_lang or settings.SOURCE_LANG, allow_auto=True)
    tl = _canonical_lang_param(target_lang or settings.TARGET_LANG, allow_auto=False)
    dom = (domain or settings.DEFAULT_DOMAIN).strip()

    filename = file.filename or ""
    lower_name = filename.lower()
    if not lower_name.endswith((".csv", ".tsv", ".xlsx", ".json")):
        raise HTTPException(
            status_code=400,
            detail="Supported glossary formats: .csv, .tsv, .xlsx, .json",
        )

    # Limit to 5MB to prevent memory exhaustion
    MAX_GLOSSARY_SIZE = 5 * 1024 * 1024
    content = bytearray()
    chunk_size = 64 * 1024
    while True:
        chunk = await file.read(chunk_size)
        if not chunk:
            break
        content.extend(chunk)
        if len(content) > MAX_GLOSSARY_SIZE:
            raise HTTPException(
                status_code=413, detail="Glossary file too large. Maximum 5MB."
            )

    try:
        terms = parse_glossary_bytes(
            bytes(content), filename, source_lang=sl, target_lang=tl
        )
    except GlossaryFormatError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if not terms:
        raise HTTPException(
            status_code=400, detail="No valid terms found in glossary file."
        )
    if len(terms) > MAX_GLOSSARY_ENTRIES:
        raise HTTPException(
            status_code=400,
            detail=f"Glossary exceeds maximum allowed entries ({MAX_GLOSSARY_ENTRIES}).",
        )

    try:
        added = await _resolve_glossary_fn(
            "add_glossary_terms", add_glossary_terms, _ORIG_ADD_GLOSSARY
        )(
            terms,
            replace=replace,
            source_lang=sl,
            target_lang=tl,
            domain=dom,
            owner_id=current_user.get("id"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    from app.routes.gap_graphql import invalidate_response_cache_for_tenant

    invalidate_response_cache_for_tenant(current_user.get("id"), include_admin=True)

    return {
        "status": "success",
        "added": added,
        "replaced": replace,
        "source_lang": sl,
        "target_lang": tl,
        "domain": dom,
    }


@binary_router.get("/glossary/export")
async def export_glossary_csv(
    request: Request,
    source_lang: str = Query(None),
    target_lang: str = Query(None),
    domain: str = Query(None),
    current_user: dict = Depends(require_scope("read")),
):
    """Export glossary terms as a UTF-8 CSV attachment."""
    sl = _canonical_lang_param(source_lang or settings.SOURCE_LANG, allow_auto=True)
    tl = _canonical_lang_param(target_lang or settings.TARGET_LANG, allow_auto=False)
    dom = (domain or settings.DEFAULT_DOMAIN).strip()

    terms = await _resolve_glossary_fn(
        "get_all_glossary_terms", get_all_glossary_terms, _ORIG_GET_GLOSSARY
    )(
        source_lang=sl,
        target_lang=tl,
        domain=dom,
        owner_id=current_user.get("id"),
        include_auto_fallback=(sl != "auto"),
    )

    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf)
    writer.writerow(["Source", "Target", "Context"])
    for t in terms:
        writer.writerow([t.source_text, t.target_text, t.context or ""])

    csv_bytes = buf.getvalue().encode("utf-8")
    dl_name = f"glossary_{sl}_{tl}_{dom}.csv"
    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": build_content_disposition(dl_name)},
    )


@router.delete("/glossary/{term_id}")
async def delete_term(
    request: Request,
    term_id: str,
    current_user: dict = Depends(require_scope("translate")),
):
    """Delete a specific glossary term (owner-verified)."""
    success = await _resolve_glossary_fn(
        "delete_glossary_term", delete_glossary_term, _ORIG_DEL_GLOSSARY
    )(term_id, owner_id=current_user.get("id"))
    if not success:
        raise HTTPException(status_code=404, detail="Term not found or not owned by you")
    from app.routes.gap_graphql import invalidate_response_cache_for_tenant

    invalidate_response_cache_for_tenant(current_user.get("id"), include_admin=True)
    return {"status": "success"}
