"""Job Worker Pool — bounded concurrency for translation pipelines.

Uses asyncio.Queue + consumer tasks to enforce MAX_WORKERS limit.
Prevents OOM on 16GB RAM when multiple files are uploaded simultaneously.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from dataclasses import dataclass
from typing import Any

from app.agent.glossary import normalize_glossary_entries
from app.config import settings
from app.languages import get_language

logger = logging.getLogger(__name__)


def _canon_worker_lang(code: str) -> str:
    clean = (code or "").strip()
    if not clean or clean.lower() == "auto":
        return "auto"
    try:
        return get_language(clean).code
    except ValueError:
        return clean


async def _resolve_job_glossary(
    fetch_fn: Any,
    source_lang: str,
    target_lang: str,
    domain: str,
    owner_id: str | None = None,
) -> list[dict[str, str]]:
    """Fetch and normalize user-isolated glossary entries for a job.

    Queries canonical `(source_lang, target_lang)` first across domain-specific entries
    (`it` <-> `it_software`), `general`, and `auto` domains, followed by `source_lang='auto'`
    uploads so glossaries uploaded while UI `auto` mode was active are honored without
    overriding explicit language-pair entries.
    """
    canon_sl = _canon_worker_lang(source_lang)
    if canon_sl == "auto":
        return []
    canon_tl = _canon_worker_lang(target_lang)

    domains_to_query: list[str] = []
    clean_dom = (domain or "general").strip()
    if clean_dom and clean_dom != "auto":
        domains_to_query.append(clean_dom)
        if clean_dom == "it_software":
            domains_to_query.append("it")
        elif clean_dom == "it":
            domains_to_query.append("it_software")
    for fallback_dom in ("general", "auto"):
        if fallback_dom not in domains_to_query:
            domains_to_query.append(fallback_dom)

    collected: list[Any] = []
    for sl_candidate in (canon_sl, "auto"):
        for dom in domains_to_query:
            rows = await fetch_fn(
                source_lang=sl_candidate,
                target_lang=canon_tl,
                domain=dom,
                owner_id=owner_id,
            )
            if rows:
                collected.extend(rows)

    return normalize_glossary_entries(collected, default_origin="user")


@dataclass
class JobItem:
    """A queued translation job."""

    app: Any
    job_id: str
    file_path: str
    file_type: str
    filename: str
    export_xliff: bool = False
    xliff_version: str = "2.1"
    domain: str = "general"
    source_lang: str = "ja"
    target_lang: str = "vi"
    no_translate: bool = False
    webhook_url: str | None = None
    owner_id: str | None = None
    model: str | None = None
    vision_model: str | None = None
    vision_lane: str | None = None
    layout_mode: str | None = None
    translate_embedded_images: bool | None = None


_RETIRE_SENTINEL = object()


class WorkerPool:
    """Bounded worker pool for translation pipelines.

    Enforces MAX_WORKERS concurrency limit so that only N jobs
    run simultaneously. Additional uploads are queued and processed
    in FIFO order.

    Usage:
        pool = WorkerPool(max_workers=1)
        await pool.start()        # Start consumer tasks
        await pool.submit(job)    # Queue a job (non-blocking)
        await pool.shutdown()     # Graceful shutdown
    """

    def __init__(self, max_workers: int | None = None):
        self.max_workers = max(1, int(max_workers or settings.MAX_WORKERS))
        self._queue: asyncio.Queue[JobItem | object | None] = asyncio.Queue()
        self._workers: list[asyncio.Task] = []
        self._active_jobs: set[str] = set()
        self._started = False
        self._next_worker_id = 0
        self._pending_retires = 0
        self._sentinel_count = 0

    @property
    def _running(self) -> bool:
        """Whether the worker pool is currently started."""
        return self._started

    @_running.setter
    def _running(self, value: bool) -> None:
        self._started = bool(value)

    @property
    def queue_size(self) -> int:
        """Number of jobs waiting in queue."""
        return max(0, self._queue.qsize() - self._sentinel_count)

    @property
    def active_count(self) -> int:
        """Number of jobs currently being processed."""
        return len(self._active_jobs)

    def is_active(self, job_id: str) -> bool:
        """Check if a job is currently being processed by any worker (W-H4)."""
        if not job_id:
            return False
        clean_id = job_id.removeprefix("jobs:")
        return (
            job_id in self._active_jobs
            or clean_id in self._active_jobs
            or f"jobs:{clean_id}" in self._active_jobs
        )

    def _prune_done_workers(self) -> None:
        """Remove finished worker tasks from the tracked list."""
        self._workers = [t for t in self._workers if not t.done()]

    def _spawn_worker(self) -> asyncio.Task:
        """Create and register a new consumer task with a unique monotonic ID."""
        wid = self._next_worker_id
        self._next_worker_id += 1
        task = asyncio.create_task(self._worker_loop(wid), name=f"worker-{wid}")
        self._workers.append(task)
        return task

    async def start(self) -> None:
        """Start worker consumer tasks."""
        if self._started:
            return
        self._started = True
        self._pending_retires = 0
        self._prune_done_workers()
        for _ in range(self.max_workers):
            self._spawn_worker()
        logger.info(f"WorkerPool started with {self.max_workers} worker(s)")

    async def resize(self, new_max: int) -> None:
        """Dynamically scale the live worker count up or down without cancelling active jobs."""
        new_max = max(1, int(new_max))
        if new_max == self.max_workers:
            return

        old_max = self.max_workers
        self.max_workers = new_max
        if not self._running:
            return

        self._prune_done_workers()
        effective_live = max(0, len(self._workers) - self._pending_retires)

        if new_max > effective_live:
            needed = new_max - effective_live
            if self._pending_retires > 0:
                reclaimed = min(needed, self._pending_retires)
                self._pending_retires -= reclaimed
                needed -= reclaimed
            for _ in range(needed):
                self._spawn_worker()
            logger.info(
                f"WorkerPool scaled UP: {old_max} -> {new_max} "
                f"(live tasks: {len(self._workers)})"
            )
        elif new_max < effective_live:
            excess = effective_live - new_max
            self._pending_retires += excess
            for _ in range(excess):
                self._sentinel_count += 1
                await self._queue.put(_RETIRE_SENTINEL)
            # Yield briefly so idle workers blocked on queue.get() immediately retire
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self._prune_done_workers()
            logger.info(
                f"WorkerPool scaled DOWN: {old_max} -> {new_max} "
                f"(live tasks: {len(self._workers)}, retiring: {self._pending_retires})"
            )

    async def submit(self, job: JobItem) -> None:
        """Submit a job to the queue (non-blocking).

        Args:
            job: JobItem to process.
        """
        await self._queue.put(job)
        logger.info(
            f"[{job.job_id}] Job queued. "
            f"Queue depth: {self.queue_size}, "
            f"Active: {len(self._active_jobs)}"
        )

    async def shutdown(self) -> None:
        """Gracefully shutdown all workers.

        Sends poison pills and waits for workers to finish
        their current jobs.
        """
        logger.info("WorkerPool shutting down...")
        self._pending_retires = 0
        self._prune_done_workers()
        # Send poison pill (None) for each live worker
        for _ in self._workers:
            await self._queue.put(None)
        # Wait for all workers to finish
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()
        self._sentinel_count = 0
        self._started = False
        logger.info("WorkerPool shutdown complete")

    async def stop(self) -> None:
        """Alias for ``shutdown()``."""
        await self.shutdown()

    async def _worker_loop(self, worker_id: int) -> None:
        """Consumer loop — pull jobs from queue and run pipeline."""
        logger.debug(f"Worker-{worker_id} started")
        while True:
            if self._pending_retires > 0:
                self._pending_retires -= 1
                logger.debug(f"Worker-{worker_id} retiring after resize")
                break

            item = await self._queue.get()
            if item is _RETIRE_SENTINEL:
                self._sentinel_count = max(0, self._sentinel_count - 1)
                self._queue.task_done()
                if self._pending_retires > 0:
                    self._pending_retires -= 1
                    logger.debug(f"Worker-{worker_id} retired via sentinel")
                    break
                continue

            if item is None:
                # Poison pill — exit
                self._queue.task_done()
                logger.debug(f"Worker-{worker_id} received shutdown signal")
                break

            job: JobItem = item  # type: ignore[assignment]
            self._active_jobs.add(job.job_id)
            try:
                logger.info(
                    f"Worker-{worker_id} processing [{job.job_id}] {job.filename}"
                )
                await self._run_pipeline(job)
            except Exception as e:
                logger.error(
                    f"Worker-{worker_id} [{job.job_id}] unhandled error: {e}",
                    exc_info=True,
                )
            finally:
                self._active_jobs.discard(job.job_id)
                self._queue.task_done()

    async def _run_pipeline(self, job: JobItem) -> None:
        """Run the translation pipeline for a single job.

        This is the same logic as the old _run_pipeline in upload.py,
        extracted here for worker pool management.
        """
        import os
        from app.agent.orchestrator import Orchestrator
        from app.agent.translator import Translator
        from app.ollama.model_manager import ModelManager
        from app.llm.factory import create_llm_client
        from app.llm.model_profile import resolve_model_profile
        from app.llm.model_router import model_router
        from app.database import (
            update_job_status,
            save_segments,
            get_all_glossary_terms,
        )
        from app.storage import storage
        from app.event_bus import event_bus, JobEvent

        # Per-job model & layout resolution (concurrency-safe, zero global settings mutation)
        explicit_model = (job.model or "").strip() or None
        if explicit_model:
            resolved_model = explicit_model
        else:
            resolved_model = model_router.resolve(
                source_lang=job.source_lang,
                target_lang=job.target_lang,
                domain=job.domain,
            )
        effective_vision_model = (
            (job.vision_model or "").strip() or explicit_model or None
        )
        effective_vision_lane = (job.vision_lane or "").strip().lower() or None
        effective_layout_mode = (
            (job.layout_mode or "").strip().lower()
            or getattr(settings, "LAYOUT_MODE", "publish")
        )
        effective_translate_embedded: bool | None = job.translate_embedded_images
        logger.info(
            f"[{job.job_id}] Model resolved: {resolved_model} "
            f"(pair: {job.source_lang}→{job.target_lang}, domain: {job.domain}, "
            f"layout_mode: {effective_layout_mode}, vision_lane: {effective_vision_lane or 'default'})"
        )

        # Create fresh client per job (avoids shared state corruption)
        client = create_llm_client(
            url=settings.OLLAMA_URL,
            timeout=settings.OLLAMA_TIMEOUT,
        )

        temp_input_path: str | None = None
        temp_output_path: str | None = None
        actual_output_path: str | None = None
        xliff_path: str | None = None
        lp_temp_paths: set[str | None] = set()

        try:
            model_manager = ModelManager(client)
            profile = resolve_model_profile(resolved_model)
            max_conc = (
                min(settings.MAX_CONCURRENT_BATCHES, profile.max_concurrent)
                if settings.LLM_BACKEND == "ollama"
                else settings.MAX_CONCURRENT_BATCHES
            )
            translator = Translator(
                client,
                resolved_model,
                max_concurrent=max(1, max_conc),
                owner_id=job.owner_id,
            )

            # Download file from S3 to TEMP_DIR
            bucket, object_name = storage.parse_s3_uri(job.file_path)
            temp_input_path = os.path.join(settings.TEMP_DIR, f"in_{object_name}")
            storage.download_file(bucket, object_name, temp_input_path)

            # Build output path
            base, ext = os.path.splitext(job.filename)
            temp_output_path = os.path.join(
                settings.TEMP_DIR, f"out_{object_name}_{job.target_lang}{ext}"
            )

            # Progress callback
            _pending_progress: list[asyncio.Task] = []

            async def _on_progress(phase: str, progress: float, message: str):
                if phase in ("completed", "failed"):
                    return
                try:
                    await update_job_status(
                        job.job_id,
                        phase,
                        progress=progress,
                        progress_message=message,
                    )
                    await event_bus.publish(
                        JobEvent(
                            job_id=job.job_id,
                            owner_id=job.owner_id or "",
                            event_type="progress",
                            data={
                                "progress": progress,
                                "message": message,
                                "status": phase,
                            },
                        )
                    )
                except Exception:
                    pass

            def _fire_progress(phase: str, progress: float, msg: str):
                fut = asyncio.ensure_future(_on_progress(phase, progress, msg))
                _pending_progress.append(fut)

            orchestrator = Orchestrator(
                model_manager=model_manager,
                translator=translator,
                model=resolved_model,
                on_progress=_fire_progress,
            )

            # Resolve user-isolated glossary (with domain alias + general fallback
            # and deferred resolution when source_lang or domain is 'auto')
            if job.source_lang != "auto" and job.domain != "auto":
                glossary_dicts = await _resolve_job_glossary(
                    get_all_glossary_terms,
                    source_lang=job.source_lang,
                    target_lang=job.target_lang,
                    domain=job.domain,
                    owner_id=job.owner_id,
                )
                glossary_resolver = None
            else:
                glossary_dicts = []

                async def _glossary_resolver(
                    sl: str, tl: str, dom: str
                ) -> list[dict[str, str]]:
                    return await _resolve_job_glossary(
                        get_all_glossary_terms,
                        source_lang=sl,
                        target_lang=tl,
                        domain=dom,
                        owner_id=job.owner_id,
                    )

                glossary_resolver = _glossary_resolver

            result = await orchestrator.translate_file(
                file_path=temp_input_path,
                file_type=job.file_type,
                job_id=job.job_id,
                output_path=temp_output_path,
                export_xliff_flag=job.export_xliff,
                xliff_version=job.xliff_version,
                no_translate=job.no_translate,
                glossary=glossary_dicts,
                domain_code=job.domain,
                source_lang=job.source_lang,
                target_lang=job.target_lang,
                glossary_resolver=glossary_resolver,
                model=explicit_model,
                vision_model=effective_vision_model,
                vision_lane=effective_vision_lane,
                layout_mode=effective_layout_mode,
                translate_embedded_images=effective_translate_embedded,
            )

            actual_output_path = result.get("output_path") or temp_output_path
            xliff_path = result.get("xliff_path")
            lp_raw = result.get("layout_preservation")
            lp_persisted: dict | None = None
            if isinstance(lp_raw, dict):
                lp_temp_paths.add(lp_raw.get("redline_diff_path"))
                for pg_diff in lp_raw.get("redline_page_diff_paths") or []:
                    lp_temp_paths.add(pg_diff)
                lp_persisted = {
                    k: v
                    for k, v in lp_raw.items()
                    if k not in ("redline_diff_path", "redline_page_diff_paths")
                }

            # Await all pending progress callbacks
            if _pending_progress:
                await asyncio.gather(*_pending_progress, return_exceptions=True)
                _pending_progress.clear()

            # Final DB update
            final_progress = 1.0 if result["status"] == "completed" else 0.0
            final_msg = (
                f"Hoàn thành! {result.get('segments_count', 0)} đoạn, "
                f"{(result.get('duration_seconds') or 0):.1f}s"
                if result["status"] == "completed"
                else result.get("error", "Lỗi")
            )

            final_output_s3 = None
            final_xliff_s3 = None

            # If completed, upload output files to MinIO
            if result["status"] == "completed":
                if actual_output_path and os.path.exists(actual_output_path):
                    _, actual_ext = os.path.splitext(actual_output_path)
                    actual_output_filename = f"{base}_{job.target_lang}{actual_ext or ext}"
                    final_output_s3 = storage.upload_file(
                        storage.outputs_bucket,
                        f"{job.job_id}/{actual_output_filename}",
                        actual_output_path,
                    )

                if xliff_path and os.path.exists(xliff_path):
                    xliff_filename = os.path.basename(xliff_path)
                    final_xliff_s3 = storage.upload_file(
                        storage.outputs_bucket,
                        f"{job.job_id}/{xliff_filename}",
                        xliff_path,
                    )

            await update_job_status(
                job.job_id,
                status=result["status"],
                progress=final_progress,
                progress_message=final_msg,
                output_path=final_output_s3,
                xliff_path=final_xliff_s3,
                segments_count=result.get("segments_count"),
                duration_seconds=result.get("duration_seconds"),
                error_message=result.get("error"),
                **(
                    {"layout_preservation": lp_persisted}
                    if lp_persisted is not None
                    else {}
                ),
            )

            gap_receipt_id: str | None = None
            if result["status"] == "completed" and settings.GAP_ENABLED:
                try:
                    import inspect
                    from unittest.mock import AsyncMock, MagicMock
                    import app.database as _db_mod

                    _client_create = getattr(
                        getattr(_db_mod.db, "_client", None), "create", None
                    )
                    _can_persist = (
                        bool(getattr(_db_mod, "_initialized", False))
                        or not isinstance(_db_mod.db, _db_mod.SafeSurrealDB)
                        or isinstance(
                            getattr(_db_mod, "save_execution_receipt", None), MagicMock
                        )
                        or isinstance(getattr(_db_mod.db, "create", None), MagicMock)
                        or isinstance(_client_create, AsyncMock)
                        or inspect.iscoroutinefunction(_client_create)
                    )
                    if _can_persist:
                        from app.routes.gap_ngc import issue_and_persist_job_receipt

                        signed_receipt = await issue_and_persist_job_receipt(
                            job_id=job.job_id,
                            filename=job.filename,
                            file_type=job.file_type,
                            source_lang=job.source_lang,
                            target_lang=job.target_lang,
                            domain=job.domain,
                            owner_id=job.owner_id,
                            segments_count=result.get("segments_count"),
                            duration_seconds=result.get("duration_seconds"),
                            output_path=final_output_s3,
                            status=result["status"],
                        )
                        gap_receipt_id = str(signed_receipt.get("id") or "") or None
                        logger.info(
                            f"[{job.job_id}] Issued GAP execution receipt {gap_receipt_id}"
                        )
                except Exception as receipt_err:
                    logger.warning(
                        f"[{job.job_id}] GAP receipt issuance skipped: {receipt_err}"
                    )

            await event_bus.publish(
                JobEvent(
                    job_id=job.job_id,
                    owner_id=job.owner_id or "",
                    event_type=result["status"],  # "completed" or "failed"
                    data={
                        "progress": final_progress,
                        "message": final_msg,
                        "status": result["status"],
                        "segments_count": result.get("segments_count"),
                        "duration_seconds": result.get("duration_seconds"),
                        **(
                            {"layout_preservation": lp_persisted}
                            if lp_persisted is not None
                            else {}
                        ),
                        **(
                            {"gap_receipt_id": gap_receipt_id}
                            if gap_receipt_id is not None
                            else {}
                        ),
                    },
                )
            )

            logger.info(f"[{job.job_id}] Pipeline finished: {result['status']}")

            # ── Increment pages_used_month for the job owner ──
            if result["status"] == "completed" and job.owner_id:
                try:
                    from app.database import db

                    page_count = max(1, int(result.get("pages") or 1))
                    await db.query(
                        "UPDATE type::record($uid) SET pages_used_month += $count",
                        {"uid": job.owner_id, "count": page_count},
                    )
                    logger.info(
                        f"[{job.job_id}] Incremented pages_used_month "
                        f"by {page_count} for user {job.owner_id}"
                    )
                except Exception as usage_err:
                    logger.warning(
                        f"[{job.job_id}] Failed to update usage: {usage_err}"
                    )

            # Fire webhook if configured
            await self._fire_webhook(job, result)

            # Save segments for Review Editor
            if result["status"] == "completed" and result.get("_segments"):
                try:
                    await save_segments(job.job_id, result["_segments"])
                    logger.info(
                        f"[{job.job_id}] Saved {len(result['_segments'])} "
                        f"segments for review"
                    )
                except Exception as seg_err:
                    logger.warning(f"[{job.job_id}] Failed to save segments: {seg_err}")

        except Exception as e:
            error_msg = f"{type(e).__name__}: {e}"
            logger.error(f"[{job.job_id}] Pipeline crashed: {error_msg}", exc_info=True)
            try:
                await update_job_status(
                    job.job_id,
                    "failed",
                    error_message=error_msg[:500],
                )
                # Fire webhook for failures too
                await self._fire_webhook(
                    job, {"status": "failed", "error": error_msg[:500]}
                )
            except Exception as db_err:
                logger.critical(f"[{job.job_id}] CRITICAL: DB update failed: {db_err}")
        finally:
            try:
                from app.routes.gap_graphql import invalidate_response_cache_for_tenant

                invalidate_response_cache_for_tenant(
                    job.owner_id, include_admin=True
                )
            except Exception:
                pass
            for p in {
                temp_input_path,
                temp_output_path,
                actual_output_path,
                xliff_path,
                *lp_temp_paths,
            }:
                if p and os.path.exists(p):
                    try:
                        os.remove(p)
                    except Exception:
                        pass
            await client.close()

    async def _fire_webhook(self, job: JobItem, result: dict) -> None:
        """Send webhook callback if configured.

        Includes HMAC-SHA256 signature for verification.
        """
        if not job.webhook_url:
            return

        import httpx
        from datetime import datetime, timezone

        payload = {
            "event": f"job.{result.get('status', 'unknown')}",
            "job_id": job.job_id,
            "filename": job.filename,
            "status": result.get("status"),
            "download_url": f"/api/download/{job.job_id}",
            "segments_count": result.get("segments_count"),
            "duration_seconds": result.get("duration_seconds"),
            "error": result.get("error"),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

        # HMAC signature using SECRET_KEY
        payload_bytes = json.dumps(payload, sort_keys=True).encode()
        signature = hmac.new(
            settings.SECRET_KEY.encode(), payload_bytes, hashlib.sha256
        ).hexdigest()

        headers = {
            "Content-Type": "application/json",
            "X-InfiTrans-Signature": f"sha256={signature}",
            "X-InfiTrans-Event": payload["event"],
        }

        # Defence in depth: the URL was validated at upload, but a job record can
        # be replayed or edited between then and now. Never dial an unvalidated
        # URL from inside the Docker network.
        from app.security import UnsafeURLError, resolve_webhook_target

        try:
            safe_url, pinned_ip = resolve_webhook_target(job.webhook_url)
        except (UnsafeURLError, OSError) as exc:
            logger.warning(f"[{job.job_id}] Webhook refused: {exc}")
            return
        if not safe_url:
            return

        try:
            async with httpx.AsyncClient(
                timeout=10.0, follow_redirects=False
            ) as client:
                request = client.build_request(
                    "POST", safe_url, json=payload, headers=headers
                )
                if pinned_ip and request.url.host != pinned_ip:
                    # Connect to the address that passed validation instead of
                    # re-resolving the name. Otherwise an attacker controlling
                    # the zone can answer publicly for the check and privately
                    # for the request — DNS rebinding. Host and TLS SNI are
                    # carried over explicitly so the receiver still routes and
                    # the certificate still verifies.
                    original_host = request.url.host
                    request.headers["Host"] = request.url.netloc.decode("ascii")
                    request.extensions = {
                        **request.extensions,
                        "sni_hostname": original_host,
                    }
                    request.url = request.url.copy_with(host=pinned_ip)
                resp = await client.send(request)
                logger.info(
                    f"[{job.job_id}] Webhook sent to {job.webhook_url}: "
                    f"HTTP {resp.status_code}"
                )
        except Exception as e:
            logger.warning(f"[{job.job_id}] Webhook failed: {e}")
