"""Async SurrealDB database client with CRUD operations for job tracking."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from surrealdb import AsyncSurreal
from app.config import settings
from app.models import GlossaryTerm, Job, JobAttempt, SegmentReview

import logging
import asyncio

logger = logging.getLogger(__name__)


def _sanitize(data):
    """Recursively convert SurrealDB native types (like RecordID) to standard types."""
    if isinstance(data, list):
        return [_sanitize(x) for x in data]
    if isinstance(data, dict):
        return {k: _sanitize(v) for k, v in data.items()}
    if type(data).__name__ == "RecordID":
        return str(data)
    return data


class SafeSurrealDB:
    def __init__(self, url: str):
        self._url = url
        self._client = AsyncSurreal(url)
        self._lock = asyncio.Lock()
        self._credentials = None
        self._namespace = None
        self._database = None
        self._reconnect_count: int = 0

    @property
    def client(self):
        return self._client

    async def connect(self):
        async with self._lock:
            return await self._client.connect()

    async def signin(self, credentials):
        self._credentials = credentials
        async with self._lock:
            return await self._client.signin(credentials)

    async def use(self, namespace, database):
        self._namespace = namespace
        self._database = database
        async with self._lock:
            return await self._client.use(namespace, database)

    async def close(self):
        async with self._lock:
            return await self._client.close()

    async def _reconnect(self):
        """Reconnect to SurrealDB after a dropped WebSocket."""
        logger.warning("SurrealDB WebSocket reconnecting...")
        try:
            await self._client.close()
        except Exception:
            pass
        self._client = AsyncSurreal(self._url)
        await self._client.connect()
        if self._credentials:
            await self._client.signin(self._credentials)
        if self._namespace and self._database:
            await self._client.use(self._namespace, self._database)
        logger.info("SurrealDB WebSocket reconnected successfully")

    async def _safe_call(self, method_name: str, *args, **kwargs):
        """Call a SurrealDB client method with auto-reconnect on failure.

        Normal RPC calls run concurrently over the multiplexed WebSocket;
        `self._lock` is acquired only during reconnect recovery so concurrent
        callers do not race to close/recreate the underlying connection.
        """
        reconnect_epoch = self._reconnect_count
        try:
            method = getattr(self._client, method_name)
            res = await method(*args, **kwargs)
            return _sanitize(res)
        except Exception as e:
            logger.warning(
                f"SurrealDB {method_name} failed ({e}), attempting reconnect..."
            )
            async with self._lock:
                if self._reconnect_count > reconnect_epoch:
                    try:
                        method = getattr(self._client, method_name)
                        res = await method(*args, **kwargs)
                        return _sanitize(res)
                    except Exception:
                        pass
                try:
                    await self._reconnect()
                    self._reconnect_count += 1
                    method = getattr(self._client, method_name)
                    res = await method(*args, **kwargs)
                    return _sanitize(res)
                except Exception as e2:
                    logger.error(f"SurrealDB reconnect failed: {e2}")
                    raise

    async def query(self, *args, **kwargs):
        return await self._safe_call("query", *args, **kwargs)

    async def create(self, *args, **kwargs):
        return await self._safe_call("create", *args, **kwargs)

    async def select(self, *args, **kwargs):
        return await self._safe_call("select", *args, **kwargs)

    async def merge(self, *args, **kwargs):
        return await self._safe_call("merge", *args, **kwargs)

    async def delete(self, *args, **kwargs):
        return await self._safe_call("delete", *args, **kwargs)


# Global safe SurrealDB client
db = SafeSurrealDB(settings.SURREALDB_URL)

_initialized = False


async def _run_migrations() -> None:
    """Run database schema migrations (idempotent).

    Table definitions come first, and they are required on SurrealDB v3.

    v2 returned an empty result for a SELECT against an undefined table; v3
    raises `NotFoundError: The table '<name>' does not exist`. Most tables here
    were created implicitly as a side effect of `DEFINE INDEX`, but `payment`
    and `api_key` had neither an index nor a definition — so on a fresh v3
    database the admin revenue, payments-list and API-key endpoints returned
    500 instead of an empty set. Verified against surrealdb v3.2.4.
    """
    migrations = [
        # ── Tables (SCHEMALESS: the app writes ad-hoc fields) ──
        "DEFINE TABLE IF NOT EXISTS user SCHEMALESS",
        "DEFINE TABLE IF NOT EXISTS jobs SCHEMALESS",
        "DEFINE TABLE IF NOT EXISTS job_attempts SCHEMALESS",
        "DEFINE TABLE IF NOT EXISTS glossary SCHEMALESS",
        "DEFINE TABLE IF NOT EXISTS translation_cache SCHEMALESS",
        "DEFINE TABLE IF NOT EXISTS segment_reviews SCHEMALESS",
        "DEFINE TABLE IF NOT EXISTS job_segments SCHEMALESS",
        # These two are queried by billing/admin/api_keys but were never defined.
        "DEFINE TABLE IF NOT EXISTS payment SCHEMALESS",
        "DEFINE TABLE IF NOT EXISTS api_key SCHEMALESS",
        # Pending payments survive a restart here rather than in process memory,
        # so a user who paid on-chain can still confirm after a redeploy.
        "DEFINE TABLE IF NOT EXISTS pending_payment SCHEMALESS",
        # ── Indexes ──
        "DEFINE INDEX IF NOT EXISTS idx_jobs_owner ON jobs FIELDS owner_id",
        "DEFINE INDEX IF NOT EXISTS idx_jobs_status ON jobs FIELDS status",
        "DEFINE INDEX IF NOT EXISTS idx_jobs_created ON jobs FIELDS created_at",
        # Backwards-compatible default backfill for per-job layout/model columns
        "UPDATE jobs SET layout_mode = 'publish' WHERE layout_mode IS NONE",
        "DEFINE INDEX IF NOT EXISTS idx_glossary_pair ON glossary FIELDS source_lang, target_lang, domain",
        "DEFINE INDEX IF NOT EXISTS idx_glossary_owner ON glossary FIELDS owner_id",
        "DEFINE INDEX IF NOT EXISTS idx_cache_lookup ON translation_cache FIELDS owner_id, source, source_lang, target_lang, model, domain",
        "DEFINE INDEX IF NOT EXISTS idx_cache_lang ON translation_cache FIELDS owner_id, source_lang, target_lang, domain",
        "DEFINE INDEX IF NOT EXISTS idx_cache_owner ON translation_cache FIELDS owner_id",
        "DEFINE INDEX IF NOT EXISTS idx_segments_job ON segment_reviews FIELDS job_id",
        "DEFINE INDEX IF NOT EXISTS idx_segments_status ON segment_reviews FIELDS job_id, status",
        "DEFINE INDEX IF NOT EXISTS idx_attempts_job ON job_attempts FIELDS job_id",
        "DEFINE INDEX IF NOT EXISTS idx_user_username ON user FIELDS username UNIQUE",
        # A Solana transaction may fund exactly one plan upgrade, ever. This is
        # the database-level guarantee behind the replay check in billing.py:
        # concurrent confirmations of the same signature cannot both insert.
        "DEFINE INDEX IF NOT EXISTS idx_payment_tx ON payment FIELDS tx_signature UNIQUE",
        "DEFINE INDEX IF NOT EXISTS idx_pending_ref ON pending_payment FIELDS reference UNIQUE",
        "DEFINE INDEX IF NOT EXISTS idx_apikey_owner ON api_key FIELDS owner_id",
        # Revoked tokens for server-side JWT invalidation on logout and disable
        "DEFINE TABLE IF NOT EXISTS revoked_token SCHEMALESS",
        "DEFINE INDEX IF NOT EXISTS idx_revoked_token_jti ON revoked_token FIELDS jti UNIQUE",
        # Native GraphProtocol (GAP v1.2.6) execution receipts & NGC idempotency
        "DEFINE TABLE IF NOT EXISTS execution_receipts SCHEMALESS",
        "DEFINE INDEX IF NOT EXISTS idx_receipts_job ON execution_receipts FIELDS job_id",
        "DEFINE INDEX IF NOT EXISTS idx_receipts_owner ON execution_receipts FIELDS owner_id",
        "DEFINE INDEX IF NOT EXISTS idx_receipts_owner_seq ON TABLE execution_receipts COLUMNS owner_id, audit_seq UNIQUE",
        "DEFINE TABLE IF NOT EXISTS ngc_idempotency SCHEMALESS",
        "DEFINE INDEX IF NOT EXISTS idx_ngc_idem_key ON ngc_idempotency FIELDS tenant_id, operation, idempotency_key UNIQUE",
        "DEFINE TABLE IF NOT EXISTS a2a_tasks SCHEMALESS",
        "DEFINE INDEX IF NOT EXISTS idx_a2a_tasks_task_id ON a2a_tasks FIELDS task_id UNIQUE",
        "DEFINE INDEX IF NOT EXISTS idx_a2a_tasks_owner ON a2a_tasks FIELDS owner_id",
        "DEFINE INDEX IF NOT EXISTS idx_a2a_tasks_context ON a2a_tasks FIELDS context_id",
    ]

    success = 0
    for stmt in migrations:
        try:
            await db.query(stmt)
            success += 1
        except Exception as e:
            logger.warning(f"Migration skipped: {stmt[:60]}... — {e}")

    logger.info(f"Database migrations: {success}/{len(migrations)} applied")


async def init_db() -> None:
    """Initialize database connection and run migrations."""
    global _initialized
    if _initialized:
        return
    await db.connect()
    await db.signin(
        {"username": settings.SURREALDB_USER, "password": settings.SURREALDB_PASS}
    )
    await db.use(settings.SURREALDB_NS, settings.SURREALDB_DB)
    await _run_migrations()
    _initialized = True


async def close_db() -> None:
    """Close database connection."""
    await db.close()


class JobRecord(Job):
    """Extended Job schema preserving persisted upload flags across retries."""

    export_xliff: bool = False
    xliff_version: str = "2.1"
    no_translate: bool = False


def _normalize_job_ids(job_id: str) -> tuple[str, str]:
    """Return ``(full_job_id, clean_id)`` where ``full_job_id == 'jobs:<clean_id>'``."""
    clean_id = str(job_id or "").split(":", 1)[-1]
    return f"jobs:{clean_id}", clean_id


def _hydrate_job_record(raw: dict[str, Any]) -> JobRecord:
    """Safely hydrate a ``JobRecord`` with defaults when reading legacy rows."""
    cleaned = dict(raw)
    if cleaned.get("export_xliff") is None:
        cleaned["export_xliff"] = False
    if not cleaned.get("xliff_version"):
        cleaned["xliff_version"] = "2.1"
    if cleaned.get("no_translate") is None:
        cleaned["no_translate"] = False
    if not cleaned.get("layout_mode"):
        cleaned["layout_mode"] = "publish"
    return JobRecord(**cleaned)


async def create_job(
    filename: str,
    file_type: str,
    file_path: str,
    domain: str = "general",
    source_lang: str = "ja",
    target_lang: str = "vi",
    owner_id: str | None = None,
    export_xliff: bool = False,
    xliff_version: str = "2.1",
    no_translate: bool = False,
    webhook_url: str | None = None,
    model: str | None = None,
    vision_model: str | None = None,
    vision_lane: str | None = None,
    layout_mode: str = "publish",
    translate_embedded_images: bool | None = None,
) -> JobRecord:
    """Create new job with status='pending'."""
    job_id = uuid.uuid4().hex
    record_id = f"jobs:{job_id}"

    now = datetime.now(timezone.utc)
    data = {
        "filename": filename,
        "file_type": file_type,
        "file_path": file_path,
        "domain": domain,
        "source_lang": source_lang,
        "target_lang": target_lang,
        "owner_id": owner_id,
        "export_xliff": bool(export_xliff),
        "xliff_version": xliff_version or "2.1",
        "no_translate": bool(no_translate),
        "webhook_url": webhook_url,
        "model": model,
        "vision_model": vision_model,
        "vision_lane": vision_lane,
        "layout_mode": layout_mode or "publish",
        "translate_embedded_images": translate_embedded_images,
        "status": "pending",
        "progress": 0.0,
        "created_at": now.isoformat(),
        "updated_at": now.isoformat(),
    }

    result = await db.create(record_id, data)
    res_data = result[0] if isinstance(result, list) and len(result) > 0 else result
    merged = {**data, "id": record_id}
    if isinstance(res_data, dict):
        merged.update(res_data)
    return _hydrate_job_record(merged)


async def get_job(job_id: str) -> JobRecord | None:
    """Get job by ID."""
    full_id, _ = _normalize_job_ids(job_id)
    result = await db.select(full_id)
    if not result:
        return None
    res_data = result[0] if isinstance(result, list) else result
    if not isinstance(res_data, dict):
        return None
    return _hydrate_job_record(res_data)


async def update_job(
    job_id: str,
    **kwargs: Any,
) -> None:
    """Update arbitrary fields on a job record."""
    full_id, _ = _normalize_job_ids(job_id)
    now = datetime.now(timezone.utc).isoformat()
    data = {"updated_at": now, **kwargs}
    await db.query(
        "UPDATE type::record($job_id) MERGE $data",
        {"job_id": full_id, "data": data},
    )


async def update_job_status(
    job_id: str,
    status: str,
    **kwargs: Any,
) -> None:
    """Update job status and optional fields."""
    await update_job(job_id, status=status, **kwargs)


async def add_job_attempt(
    job_id: str,
    attempt: int,
    phase: str,
    code: str | None,
    stderr: str | None,
    success: bool,
    duration: float | None = None,
    error_message: str | None = None,
) -> JobAttempt:
    """Log a job attempt for debugging."""
    full_id, clean_id = _normalize_job_ids(job_id)
    data = {
        "job_id": full_id,
        "attempt_number": attempt,
        "phase": phase,
        "code_generated": code,
        "stderr": stderr,
        "success": success,
        "duration_seconds": duration,
        "error_message": error_message,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    result = await db.create("job_attempts", data)
    res_data = result[0] if isinstance(result, list) and len(result) > 0 else result
    record_id = res_data.get("id") if isinstance(res_data, dict) else None
    if record_id:
        await db.query(
            "RELATE type::record($from)->has_attempt->type::record($to)",
            {"from": f"jobs:{clean_id}", "to": str(record_id)},
        )

    return JobAttempt(**(res_data if isinstance(res_data, dict) else {}))


async def get_job_attempts(job_id: str) -> list[JobAttempt]:
    """Get all attempts for a job."""
    full_id, clean_id = _normalize_job_ids(job_id)
    result = await db.query(
        "SELECT * FROM job_attempts WHERE (job_id = $full_id OR job_id = $clean_id) ORDER BY attempt_number ASC",
        {"full_id": full_id, "clean_id": clean_id},
    )
    # v2 returns results directly
    records = result if isinstance(result, list) else []
    return [JobAttempt(**r) for r in records]


async def get_table_names() -> list[str]:
    """Return all table names in the database."""
    result = await db.query("INFO FOR DB;")
    tables = result[0].get("tables", {}) if result else {}
    return list(tables.keys())


async def list_jobs(
    limit: int = 20,
    owner_id: str | None = None,
    status: str | None = None,
    offset: int = 0,
    ids: list[str] | None = None,
) -> list[JobRecord]:
    """List recent translation jobs, newest first."""
    query = "SELECT * FROM jobs"
    conditions = []
    params: dict[str, Any] = {"limit": limit}

    if owner_id:
        conditions.append("owner_id = $owner_id")
        params["owner_id"] = owner_id
    if status:
        conditions.append("status = $status")
        params["status"] = status
    if ids is not None:
        norm_ids: list[str] = []
        seen_ids: set[str] = set()
        for raw_id in ids:
            clean = str(raw_id or "").strip()
            if not clean:
                continue
            full_id, _ = _normalize_job_ids(clean)
            if full_id not in seen_ids:
                seen_ids.add(full_id)
                norm_ids.append(full_id)
        if not norm_ids:
            return []
        conditions.append("id INSIDE array::map($ids, |$x| type::record($x))")
        params["ids"] = norm_ids

    if conditions:
        query += " WHERE " + " AND ".join(conditions)

    query += " ORDER BY created_at DESC LIMIT $limit"
    if offset > 0:
        query += " START $offset"
        params["offset"] = offset

    result = await db.query(query, params)

    records = result if isinstance(result, list) else []
    jobs: list[JobRecord] = []
    for r in records:
        if not isinstance(r, dict) or "filename" not in r:
            logger.warning(f"Skipping invalid job record: {r}")
            continue
        try:
            jobs.append(_hydrate_job_record(r))
        except Exception as e:
            logger.warning(f"Skipping unparseable job record: {e}")
    return jobs


async def save_segments(
    job_id: str,
    segments: list[dict],
    high_threshold: float = 0.85,
) -> None:
    """Bulk-save translated segments for Review Editor."""
    full_id, clean_id = _normalize_job_ids(job_id)
    now = datetime.now(timezone.utc).isoformat()
    to_insert = []

    for idx, seg in enumerate(segments):
        source = seg.get("text", "").strip()
        if not source:
            continue
        confidence = seg.get("confidence", 0.0)
        status = "approved" if confidence >= high_threshold else "pending"

        to_insert.append(
            {
                "job_id": full_id,
                "index": idx,
                "source": source,
                "target": seg.get("translated_text", ""),
                "confidence": confidence,
                "status": status,
                "location": seg.get("location", ""),
                "created_at": now,
            }
        )

    if to_insert:
        for seg_data in to_insert:
            res = await db.create("segment_reviews", seg_data)
            res_data = res[0] if isinstance(res, list) and len(res) > 0 else res
            record_id = res_data.get("id") if isinstance(res_data, dict) else None
            if record_id:
                await db.query(
                    "RELATE type::record($from)->has_segment->type::record($to)",
                    {"from": f"jobs:{clean_id}", "to": str(record_id)},
                )


async def get_segments(
    job_id: str,
    filter_status: str | None = None,
) -> list[SegmentReview]:
    """Get segments for a job, optionally filtered by status."""
    full_id, clean_id = _normalize_job_ids(job_id)
    if filter_status:
        statuses = [s.strip() for s in filter_status.split(",")]
        result = await db.query(
            "SELECT * FROM segment_reviews WHERE (job_id = $full_id OR job_id = $clean_id) AND status IN $statuses ORDER BY index ASC",
            {"full_id": full_id, "clean_id": clean_id, "statuses": statuses},
        )
    else:
        result = await db.query(
            "SELECT * FROM segment_reviews WHERE (job_id = $full_id OR job_id = $clean_id) ORDER BY index ASC",
            {"full_id": full_id, "clean_id": clean_id},
        )

    records = result if isinstance(result, list) else []
    return [SegmentReview(**r) for r in records]


async def update_segment(
    job_id: str,
    index: int,
    edited_text: str,
    status: str = "edited",
) -> SegmentReview | None:
    """Update a single segment's edited text and review status."""
    clean_status = status if status in ("pending", "approved", "edited") else "edited"
    full_id, clean_id = _normalize_job_ids(job_id)
    result = await db.query(
        "UPDATE segment_reviews SET edited = $edited, status = $status WHERE (job_id = $full_id OR job_id = $clean_id) AND index = $index RETURN AFTER",
        {
            "full_id": full_id,
            "clean_id": clean_id,
            "index": index,
            "edited": edited_text,
            "status": clean_status,
        },
    )
    records = result if isinstance(result, list) else []
    if records:
        return SegmentReview(**records[0])
    return None


async def approve_high_segments(
    job_id: str,
    threshold: float = 0.85,
) -> int:
    """Approve all HIGH-confidence segments in bulk."""
    full_id, clean_id = _normalize_job_ids(job_id)
    result = await db.query(
        "UPDATE segment_reviews SET status = 'approved' WHERE (job_id = $full_id OR job_id = $clean_id) AND confidence >= $threshold AND status = 'pending'",
        {"full_id": full_id, "clean_id": clean_id, "threshold": threshold},
    )
    records = result if isinstance(result, list) else []
    return len(records)


def _normalize_owner_id(owner_id: str | None) -> str | None:
    clean = (owner_id or "").strip()
    return clean if clean else None


def _owner_scope_clause(owner_id: str | None) -> tuple[str, dict[str, Any]]:
    """Build strict SurrealQL tenant isolation predicate (`None`/`''` = public scope only)."""
    norm = _normalize_owner_id(owner_id)
    if norm is not None:
        return "owner_id = $owner_id", {"owner_id": norm}
    return "(owner_id IS NONE OR owner_id = '')", {}


async def get_all_glossary_terms(
    source_lang: str | None = None,
    target_lang: str | None = None,
    domain: str | None = None,
    owner_id: str | None = None,
    include_auto_fallback: bool = False,
) -> list[GlossaryTerm]:
    """Get all glossary terms, strictly isolated by tenant `owner_id`."""
    query = "SELECT * FROM glossary"
    owner_sql, owner_params = _owner_scope_clause(owner_id)
    conds = [owner_sql]
    params: dict[str, Any] = dict(owner_params)

    if source_lang:
        if include_auto_fallback and source_lang != "auto":
            conds.append("source_lang IN $sls")
            params["sls"] = [source_lang, "auto"]
        else:
            conds.append("source_lang = $sl")
            params["sl"] = source_lang
    if target_lang:
        conds.append("target_lang = $tl")
        params["tl"] = target_lang
    if domain:
        conds.append("domain = $dom")
        params["dom"] = domain

    query += " WHERE " + " AND ".join(conds)
    query += " ORDER BY created_at ASC"

    result = await db.query(query, params)
    records = result if isinstance(result, list) else []
    if include_auto_fallback and source_lang and source_lang != "auto":
        # Prefer explicit source_lang rows over fallback 'auto' rows for identical source_text
        by_src: dict[str, GlossaryTerm] = {}
        ordered: list[GlossaryTerm] = []
        auto_rows = [GlossaryTerm(**r) for r in records if r.get("source_lang") == "auto"]
        explicit_rows = [GlossaryTerm(**r) for r in records if r.get("source_lang") != "auto"]
        for row in [*auto_rows, *explicit_rows]:
            by_src[row.source_text] = row
        seen: set[str] = set()
        for row in [*explicit_rows, *auto_rows]:
            if row.source_text not in seen:
                seen.add(row.source_text)
                ordered.append(by_src[row.source_text])
        return ordered
    return [GlossaryTerm(**r) for r in records]


async def add_glossary_terms(
    terms: list[dict],
    replace: bool = True,
    source_lang: str = "ja",
    target_lang: str = "vi",
    domain: str = "general",
    owner_id: str | None = None,
) -> int:
    """Add new glossary terms from a list of dicts (batched and strictly scoped by `owner_id`)."""
    from app.agent.glossary import MAX_GLOSSARY_ENTRIES

    if len(terms) > MAX_GLOSSARY_ENTRIES:
        raise ValueError(
            f"Glossary exceeds maximum allowed entries ({MAX_GLOSSARY_ENTRIES})."
        )

    norm_owner = _normalize_owner_id(owner_id)
    owner_sql, owner_params = _owner_scope_clause(norm_owner)
    now = datetime.now(timezone.utc).isoformat()
    deduped_by_source: dict[str, dict[str, Any]] = {}
    for t in terms:
        source_text = str(
            t.get("source_text") or t.get("source") or t.get("jp", "")
        ).strip()
        target_text = str(
            t.get("target_text") or t.get("target") or t.get("vi", "")
        ).strip()
        context = str(t.get("context", "")).strip()

        if not source_text or not target_text:
            continue

        deduped_by_source[source_text] = {
            "source_lang": source_lang,
            "target_lang": target_lang,
            "domain": domain,
            "owner_id": norm_owner,
            "source_text": source_text,
            "target_text": target_text,
            "context": context if context else None,
            "created_at": now,
        }

    candidate_rows = list(deduped_by_source.values())
    if len(candidate_rows) > MAX_GLOSSARY_ENTRIES:
        raise ValueError(
            f"Glossary exceeds maximum allowed entries ({MAX_GLOSSARY_ENTRIES})."
        )

    if replace:
        # Also clear stale 'auto' uploads for the same (target_lang, domain, owner_id)
        # when replacing an explicit source_lang glossary so invisible 'auto' rows never linger.
        source_langs_to_clear = (
            [source_lang, "auto"] if source_lang != "auto" else ["auto"]
        )
        await db.query(
            f"DELETE glossary WHERE source_lang IN $sls AND target_lang = $tl AND domain = $dom AND {owner_sql}",
            {
                "sls": source_langs_to_clear,
                "tl": target_lang,
                "dom": domain,
                **owner_params,
            },
        )

    if not candidate_rows:
        return 0

    rows_to_insert = candidate_rows
    if not replace:
        sources = [row["source_text"] for row in candidate_rows]
        existing_sources: set[str] = set()
        chunk_size = 500
        for i in range(0, len(sources), chunk_size):
            src_chunk = sources[i : i + chunk_size]
            exists = await db.query(
                f"SELECT source_text FROM glossary WHERE source_text IN $sources AND source_lang = $sl AND target_lang = $tl AND domain = $dom AND {owner_sql}",
                {
                    "sources": src_chunk,
                    "sl": source_lang,
                    "tl": target_lang,
                    "dom": domain,
                    **owner_params,
                },
            )
            if isinstance(exists, list):
                for rec in exists:
                    if isinstance(rec, dict) and rec.get("source_text"):
                        existing_sources.add(str(rec["source_text"]))
        rows_to_insert = [
            row
            for row in candidate_rows
            if row["source_text"] not in existing_sources
        ]

    if not rows_to_insert:
        return 0

    if len(rows_to_insert) == 1:
        await db.create("glossary", rows_to_insert[0])
        return 1

    batch_size = 500
    for i in range(0, len(rows_to_insert), batch_size):
        chunk = rows_to_insert[i : i + batch_size]
        await db.query("INSERT INTO glossary $rows", {"rows": chunk})

    return len(rows_to_insert)


async def delete_glossary_term(term_id: str, owner_id: str | None = None) -> bool:
    """Delete a glossary term by ID, strictly verifying tenant ownership (`None`/`''` = public scope)."""
    clean_id = term_id if term_id.startswith("glossary:") else f"glossary:{term_id}"
    owner_sql, owner_params = _owner_scope_clause(owner_id)
    result = await db.query(
        f"SELECT id FROM type::record($tid) WHERE {owner_sql} LIMIT 1",
        {"tid": clean_id, **owner_params},
    )
    records = result if isinstance(result, list) else [result] if result else []
    if not records:
        return False
    result = await db.delete(clean_id)
    return bool(result)


async def batch_get_segments_by_job_ids(
    job_ids: list[str],
    filter_status: str | None = None,
) -> dict[str, list[SegmentReview]]:
    """Fetch segments for multiple jobs in ONE SurrealQL query (anti-N+1 `INV-18`)."""
    grouped: dict[str, list[SegmentReview]] = {}
    lookup_ids: list[str] = []
    seen_lookup: set[str] = set()
    for raw_jid in job_ids:
        if not raw_jid:
            continue
        full_id, clean_id = _normalize_job_ids(raw_jid)
        grouped.setdefault(full_id, [])
        for candidate in (full_id, clean_id):
            if candidate and candidate not in seen_lookup:
                seen_lookup.add(candidate)
                lookup_ids.append(candidate)

    if not lookup_ids:
        return grouped

    query = "SELECT * FROM segment_reviews WHERE job_id INSIDE $job_ids"
    params: dict[str, Any] = {"job_ids": lookup_ids}
    if filter_status:
        statuses = [s.strip() for s in filter_status.split(",") if s.strip()]
        if statuses:
            query += " AND status INSIDE $statuses"
            params["statuses"] = statuses
    query += " ORDER BY index ASC"

    result = await db.query(query, params)
    records = result if isinstance(result, list) else []
    for rec in records:
        if not isinstance(rec, dict):
            continue
        seg = SegmentReview(**rec)
        norm_jid, _ = _normalize_job_ids(seg.job_id)
        grouped.setdefault(norm_jid, []).append(seg)
    return grouped


async def save_execution_receipt(
    job_id: str,
    receipt: dict[str, Any],
    owner_id: str | None = None,
    *,
    audit_seq: int | None = None,
    audit_record_hash: str | None = None,
    audit_prev_hash: str | None = None,
) -> dict[str, Any]:
    """Persist a signed W3C VC v2.0 execution receipt for a completed job."""
    full_id, _ = _normalize_job_ids(job_id)
    norm_owner = _normalize_owner_id(owner_id)
    raw_subj = receipt.get("credentialSubject") if isinstance(receipt, dict) else {}
    subj = raw_subj if isinstance(raw_subj, dict) else {}
    seq_val = (
        int(audit_seq)
        if audit_seq is not None
        else int(subj.get("auditSeq", 1) or 1)
    )
    rec_hash = audit_record_hash or str(subj.get("auditRecordHash", ""))
    prev_hash = audit_prev_hash or str(subj.get("auditPrevHash", ""))
    now = datetime.now(timezone.utc).isoformat()
    data = {
        "job_id": full_id,
        "owner_id": norm_owner,
        "receipt_id": str(receipt.get("id", "")),
        "request_id": str(subj.get("requestId", "")),
        "audit_seq": seq_val,
        "audit_record_hash": rec_hash,
        "audit_prev_hash": prev_hash,
        "audit_chain_commitment": str(subj.get("auditChainCommitment", "")),
        "receipt": receipt,
        "created_at": now,
    }
    res = await db.create("execution_receipts", data)
    res_data = res[0] if isinstance(res, list) and len(res) > 0 else res
    if isinstance(res_data, dict) and res_data:
        return {**data, **res_data}
    return data


async def get_execution_receipt(
    job_id: str,
    owner_id: str | None = None,
) -> dict[str, Any] | None:
    """Fetch the latest execution receipt for a job, optionally scoped by `owner_id`."""
    full_id, clean_id = _normalize_job_ids(job_id)
    conds = ["(job_id = $full_id OR job_id = $clean_id)"]
    params: dict[str, Any] = {"full_id": full_id, "clean_id": clean_id}
    if owner_id is not None:
        owner_sql, owner_params = _owner_scope_clause(owner_id)
        conds.append(owner_sql)
        params.update(owner_params)

    query = (
        "SELECT * FROM execution_receipts WHERE "
        + " AND ".join(conds)
        + " ORDER BY created_at DESC LIMIT 1"
    )
    result = await db.query(query, params)
    records = result if isinstance(result, list) else [result] if result else []
    if records and isinstance(records[0], dict):
        return records[0]
    return None


async def get_latest_receipt_chain_tip(
    owner_id: str | None = None,
) -> dict[str, Any] | None:
    """Return the latest receipt chain tip (`audit_seq`, `audit_record_hash`) for a tenant."""
    owner_sql, owner_params = _owner_scope_clause(owner_id)
    result = await db.query(
        f"SELECT audit_seq, audit_record_hash, created_at FROM execution_receipts "
        f"WHERE {owner_sql} ORDER BY audit_seq DESC, created_at DESC LIMIT 1",
        owner_params,
    )
    records = result if isinstance(result, list) else [result] if result else []
    if records and isinstance(records[0], dict):
        return records[0]
    return None


async def get_idempotency_record(
    tenant_id: str,
    operation: str,
    key: str,
) -> dict[str, Any] | None:
    """Fetch a cached NGC mutation idempotency record by `(tenant_id, operation, key)`."""
    result = await db.query(
        "SELECT * FROM ngc_idempotency WHERE tenant_id = $tenant_id "
        "AND operation = $operation AND idempotency_key = $key LIMIT 1",
        {
            "tenant_id": tenant_id,
            "operation": operation,
            "key": key,
        },
    )
    records = result if isinstance(result, list) else [result] if result else []
    if records and isinstance(records[0], dict):
        return records[0]
    return None


async def store_idempotency_record(
    tenant_id: str,
    operation: str,
    key: str,
    response: dict[str, Any],
    *,
    args_hash: str = "",
) -> dict[str, Any]:
    """Store an NGC mutation idempotency record protected by unique index."""
    data = {
        "tenant_id": tenant_id,
        "operation": operation,
        "idempotency_key": key,
        "args_hash": args_hash,
        "response": response,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        res = await db.create("ngc_idempotency", data)
        res_data = res[0] if isinstance(res, list) and len(res) > 0 else res
        if isinstance(res_data, dict) and res_data:
            return {**data, **res_data}
        return data
    except Exception as exc:
        msg = str(exc).lower()
        if "already contains" in msg or "unique" in msg or "index" in msg:
            existing = await get_idempotency_record(tenant_id, operation, key)
            if existing is not None:
                return existing
        raise


async def list_idempotency_keys(
    limit: int = 50_000,
) -> tuple[list[tuple[str, str, str]], bool]:
    """List persisted `(tenant_id, operation, idempotency_key)` tuples for shield warm/re-seed.

    Returns `(entries, truncated)` where `truncated=True` signals callers to fail closed (disable
    negative-only DB bypass) so 0% false negatives are preserved.
    """
    eff_limit = max(1, int(limit))
    query_limit = eff_limit + 1
    result = await db.query(
        "SELECT tenant_id, operation, idempotency_key FROM ngc_idempotency LIMIT $lim",
        {"lim": query_limit},
    )
    records = result if isinstance(result, list) else [result] if result else []
    entries: list[tuple[str, str, str]] = []
    for rec in records:
        if not isinstance(rec, dict):
            continue
        idem_key = str(rec.get("idempotency_key") or "")
        if not idem_key:
            continue
        entries.append(
            (
                str(rec.get("tenant_id") or ""),
                str(rec.get("operation") or ""),
                idem_key,
            )
        )
    truncated = len(entries) > eff_limit
    return entries[:eff_limit], truncated


_ORIGINAL_DB = db

_ALLOWED_A2A_TASK_FIELDS = (
    "task_id",
    "owner_id",
    "state",
    "context_id",
    "trace_path",
    "hop_count",
    "input_json",
    "artifacts_json",
    "status_message",
    "created_at",
    "updated_at",
)


async def save_a2a_task(task: dict[str, Any]) -> dict[str, Any]:
    """Persist or update an A2A v1.0 task record in SurrealDB (`a2a_tasks`)."""
    task_id = str(task.get("task_id") or "").strip()
    if not task_id:
        raise ValueError("task_id is required")

    now_iso = datetime.now(timezone.utc).isoformat()
    payload: dict[str, Any] = {}
    for field_name in _ALLOWED_A2A_TASK_FIELDS:
        if field_name in task and task[field_name] is not None:
            payload[field_name] = task[field_name]
    payload["task_id"] = task_id
    payload.setdefault("created_at", now_iso)
    payload["updated_at"] = now_iso

    existing = await get_a2a_task(task_id)
    if existing is not None:
        caller_owner = str(payload.get("owner_id") or "").strip()
        existing_owner = str(existing.get("owner_id") or "").strip()
        if existing_owner and caller_owner != existing_owner:
            raise PermissionError("Not authorized to overwrite A2A task owned by another tenant")
        update_fields = {
            k: v
            for k, v in payload.items()
            if k not in ("task_id", "owner_id", "created_at")
        }
        set_clauses = ", ".join(f"{k} = ${k}" for k in update_fields)
        target_owner = existing_owner
        if target_owner:
            await db.query(
                f"UPDATE a2a_tasks SET {set_clauses} WHERE task_id = $task_id AND owner_id = $owner_id",
                {"task_id": task_id, "owner_id": target_owner, **update_fields},
            )
        else:
            await db.query(
                f"UPDATE a2a_tasks SET {set_clauses} WHERE task_id = $task_id AND (owner_id = '' OR owner_id = NONE)",
                {"task_id": task_id, **update_fields},
            )
        return {**existing, **update_fields}

    res = await db.create("a2a_tasks", payload)
    res_data = res[0] if isinstance(res, list) and len(res) > 0 else res
    if isinstance(res_data, dict) and res_data:
        return {**payload, **res_data}
    return payload


async def get_a2a_task(
    task_id: str,
    owner_id: str | None = None,
) -> dict[str, Any] | None:
    """Fetch an A2A task by `task_id`, optionally enforcing `owner_id` isolation."""
    clean_tid = str(task_id or "").strip()
    if not clean_tid:
        return None
    conds = ["task_id = $task_id"]
    params: dict[str, Any] = {"task_id": clean_tid}
    if owner_id is not None:
        owner_sql, owner_params = _owner_scope_clause(owner_id)
        conds.append(owner_sql)
        params.update(owner_params)

    res = await db.query(
        "SELECT * FROM a2a_tasks WHERE " + " AND ".join(conds) + " LIMIT 1",
        params,
    )
    records = res if isinstance(res, list) else [res] if res else []
    if records and isinstance(records[0], dict):
        return records[0]
    return None


async def list_a2a_tasks(
    owner_id: str,
    *,
    context_id: str | None = None,
    state: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """List tenant-scoped A2A tasks ordered newest first."""
    owner_sql, owner_params = _owner_scope_clause(owner_id)
    conds = [owner_sql]
    params: dict[str, Any] = {
        **owner_params,
        "limit": max(1, min(int(limit), 200)),
        "start": max(0, int(offset)),
    }
    if context_id:
        conds.append("context_id = $context_id")
        params["context_id"] = context_id
    if state:
        conds.append("state = $state")
        params["state"] = state

    res = await db.query(
        "SELECT * FROM a2a_tasks WHERE "
        + " AND ".join(conds)
        + " ORDER BY created_at DESC LIMIT $limit START $start",
        params,
    )
    records = res if isinstance(res, list) else [res] if res else []
    return [r for r in records if isinstance(r, dict)]
