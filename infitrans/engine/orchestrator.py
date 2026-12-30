"""Orchestrator — fully deterministic Extract → Translate → Reconstruct pipeline.

No LLM involvement in extraction or reconstruction.
LLM is used ONLY for the translation step.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import time
from typing import Callable

from infitrans.engine.confidence import classify_segments
from infitrans.engine.extractor import extract_document
from infitrans.engine.reconstructor import (
    reconstruct_document,
    reconstruct_pdf_text,
    reconstruct_plaintext,
)
from infitrans.engine.translator import Translator, chunk_segments
from infitrans.engine.xliff import (
    detect_xliff_target_lang,
    export_xliff,
    import_xliff,
    merge_xliff_into_segments,
)
from infitrans.ollama.model_manager import ModelManager

logger = logging.getLogger(__name__)


def _filter_supported_kwargs(func: Callable, candidates: dict) -> dict:
    """Return subset of `candidates` accepted by `func` (respecting **kwargs)."""
    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError):
        return {}
    params = sig.parameters
    has_var_kw = any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )
    if has_var_kw:
        return dict(candidates)
    return {k: v for k, v in candidates.items() if k in params}


def _pdf_has_raster_images(file_path: str, min_raster_area_ratio: float = 0.04) -> bool:
    """Return True if any PDF page has ungrounded visual text (scan/vector curves/diagram raster).

    Triggers glossary supplementation when any page either:
    1. Lacks a full digital text layer (`not has_text_layer(page)`, covering hybrid scans,
       sparse headers, and outlined-curve / Form-XObject vector diagrams), OR
    2. Embeds raster imagery covering at least `min_raster_area_ratio` (4%) of page area
       (capturing embedded raster diagrams while ignoring tiny `<1%` corner brand logos).
    """
    try:
        import pymupdf  # noqa: PLC0415
        from infitrans.engine.vision import has_text_layer  # noqa: PLC0415

        with pymupdf.open(file_path) as doc:
            for page in doc:
                if not has_text_layer(page):
                    return True
                page_area = abs(page.rect)
                if page_area <= 0:
                    continue
                covered = 0.0
                for info in page.get_images(full=True):
                    rects = page.get_image_rects(info[0])
                    if rects:
                        covered += sum(abs(r) for r in rects)
                    elif info[2] >= 300 and info[3] >= 150:
                        return True
                if covered / page_area >= min_raster_area_ratio:
                    return True
            return False
    except Exception:
        return False


def _sanitize_client_error(exc: Exception) -> str:
    """Sanitize error message for client-facing status/SSE to prevent internal path disclosure."""
    import re

    if isinstance(exc, FileNotFoundError):
        return "File not found or inaccessible during translation."
    if isinstance(exc, PermissionError):
        return "Permission denied during translation processing."
    msg = str(exc)
    msg = re.sub(r"/(?:[a-zA-Z0-9_\.\-]+/)+[a-zA-Z0-9_\.\-]+", "[path]", msg)
    msg = re.sub(r"[a-zA-Z]:\\(?:[a-zA-Z0-9_\.\-]+\\)+[a-zA-Z0-9_\.\-]+", "[path]", msg)
    return msg


class Orchestrator:
    """End-to-end translation pipeline.

    Steps:
    1. EXTRACTING: Deterministic extraction (python-docx/openpyxl/python-pptx)
    2. TRANSLATING: LLM batch translates source → target (parallel batches)
    3. RECONSTRUCTING: Clone original → replace text deterministically
    4. VERIFYING: Check output file integrity
    """

    def __init__(
        self,
        model_manager: ModelManager,
        translator: Translator,
        model: str,
        on_progress: Callable | None = None,
    ):
        """Initialize with pipeline dependencies.

        Args:
            model_manager: Model loading manager.
            translator: Batch translator.
            model: LLM model name (e.g., gemma4:e4b).
            on_progress: Optional progress callback.
        """
        self.model_manager = model_manager
        self.translator = translator
        self.model = model
        self.on_progress = on_progress

    def _emit(self, phase: str, progress: float, message: str):
        """Emit progress update."""
        if self.on_progress:
            self.on_progress(phase, progress, message)

    def _build_embedded_image_translate_fn(
        self,
        *,
        vision_model: str,
        domain_code: str,
        glossary: list[dict] | None,
        loop: asyncio.AbstractEventLoop | None,
    ) -> Callable:
        """Build a sync callback for ``raster_universal.translate_raster_bytes``."""

        def _translate_embedded(
            pil_im,
            blocks: list,
            src_lang: str,
            tgt_lang: str,
        ) -> dict[int, str]:
            if not blocks:
                return {}
            import io  # noqa: PLC0415
            from infitrans.engine import vision as _vision  # noqa: PLC0415
            from infitrans.llm.model_profile import (  # noqa: PLC0415
                resolve_model_profile,
            )

            safe_src = src_lang if (src_lang and src_lang != "auto") else "en"
            safe_tgt = tgt_lang or "vi"
            units = [
                _vision.Unit(
                    id=b.id,
                    text="",
                    bbox=[
                        float(b.bbox[0]),
                        float(b.bbox[1]),
                        float(b.bbox[2]),
                        float(b.bbox[3]),
                    ],
                    size=float(b.estimated_font_px),
                    page=0,
                    dtp_bold=bool(b.is_bold),
                    dtp_serif=bool(b.is_serif),
                    dtp_align=str(b.alignment or "left"),
                )
                for b in blocks
            ]
            png_buf = io.BytesIO()
            pil_im.save(png_buf, format="PNG")
            png_bytes = png_buf.getvalue()

            prof = resolve_model_profile(vision_model, is_vision=True)
            prompt_opts = _filter_supported_kwargs(
                self.translator.router.build_visual_prompt,
                {"include_dtp_skill": False, "prompt_profile": prof.prompt_profile},
            )
            extra_rules = self.translator.router.build_visual_prompt(
                source_lang=safe_src,
                target_lang=safe_tgt,
                domain=domain_code or "general",
                glossary=glossary,
                has_raster=True,
                **prompt_opts,
            )

            async def _run_read() -> dict[int, str]:
                tmap = await _vision.read_regions(
                    self.translator.client,
                    vision_model,
                    units,
                    png_bytes,
                    dpi=72,
                    source_lang=safe_src,
                    target_lang=safe_tgt,
                    extra_rules=extra_rules,
                )
                _vision.apply_translations(
                    units, tmap, glossary=glossary, target_lang=safe_tgt
                )
                return {
                    u.id: (getattr(u, "translated", None) or getattr(u, "target", ""))
                    for u in units
                    if (getattr(u, "translated", None) or getattr(u, "target", None))
                }

            if loop is not None and loop.is_running():
                fut = asyncio.run_coroutine_threadsafe(_run_read(), loop)
                return fut.result(timeout=600.0)
            return asyncio.run(_run_read())

        return _translate_embedded

    async def _translate_visual(
        self,
        file_path: str,
        file_type: str,
        job_id: str,
        output_path: str,
        domain_code: str,
        source_lang: str,
        target_lang: str,
        start_time: float,
        glossary: list[dict] | None = None,
        glossary_resolver: Callable | None = None,
        export_xliff_flag: bool = False,
        xliff_version: str = "2.1",
        import_xliff_path: str | None = None,
        no_translate: bool = False,
        vision_model: str | None = None,
        vision_lane: str | None = None,
        layout_mode: str | None = None,
        translate_embedded_images: bool | None = None,
    ) -> dict | None:
        """Vision pipeline for PDF and image input.

        Returns the same dict shape as the deterministic path, or None when the
        optional [vision] extra is missing so the caller can fall back.

        The output extension can differ from the input — an image yields .png —
        so callers must read `output_path` rather than derive it.
        """
        from infitrans.config import settings
        from infitrans.engine import regenerate, vision

        if no_translate:
            if file_type != "pdf":
                raise ValueError(
                    "XLIFF extraction without translation (--no-translate) requires a structured document or text-layer PDF."
                )
            try:
                import pymupdf  # noqa: PLC0415
            except ImportError:
                return None

            segments: list[dict] = []
            idx = 0
            with pymupdf.open(file_path) as doc:
                for pno in range(len(doc)):
                    page = doc[pno]
                    if not vision.has_text_layer(page):
                        continue
                    for b_idx, blk in enumerate(page.get_text("blocks")):
                        if len(blk) >= 7 and blk[6] != 0:
                            continue
                        txt = (blk[4] if len(blk) >= 5 else "").strip()
                        if not txt:
                            continue
                        segments.append(
                            {
                                "index": idx,
                                "text": txt,
                                "translated_text": "",
                                "type": "pdf_text",
                                "page": pno + 1,
                                "location": f"page[{pno + 1}]:block[{b_idx}]",
                            }
                        )
                        idx += 1

            if not segments:
                raise ValueError(
                    "XLIFF extraction without translation (--no-translate) requires a structured document or text-layer PDF."
                )

            if source_lang == "auto":
                from infitrans.utils.language_detect import detect_document_language

                detected = detect_document_language(segments)
                source_lang = (
                    detected
                    or (settings.SOURCE_LANG if settings.SOURCE_LANG != "auto" else "ja")
                )

            self._emit("exporting", 0.5, "Exporting blank XLIFF (no translation)...")
            xliff_path = os.path.splitext(output_path)[0] + ".xlf"
            os.makedirs(os.path.dirname(os.path.abspath(xliff_path)), exist_ok=True)
            export_xliff(
                segments,
                os.path.basename(file_path),
                file_type,
                xliff_path,
                source_lang=source_lang,
                target_lang=target_lang,
                version=xliff_version,
            )
            duration = time.time() - start_time
            self._emit("completed", 1.0, f"Blank XLIFF exported in {duration:.1f}s")
            return {
                "status": "completed",
                "output_path": None,
                "source_lang": source_lang,
                "detected_source_lang": source_lang,
                "xliff_path": xliff_path,
                "segments_count": len(segments),
                "segments": segments,
                "_segments": segments,
                "no_translate": True,
                "duration_seconds": duration,
                "error": None,
            }

        lane = (
            (vision_lane or "").strip().lower()
            or getattr(settings, "VISION_LANE", "auto")
        )
        effective_layout_mode = (
            (layout_mode or "").strip().lower()
            or getattr(settings, "LAYOUT_MODE", "publish")
        )
        from infitrans.config import resolve_translate_embedded_images

        effective_translate_embedded = resolve_translate_embedded_images(
            translate_embedded_images,
            file_type,
            default=getattr(settings, "TRANSLATE_EMBEDDED_IMAGES", None),
        )
        if lane == "auto":
            from infitrans.engine import classify

            lane, why = classify.choose_lane(file_path, file_type)
            logger.info(f"[{job_id}] Auto-selected lane '{lane}': {why}")
            # The classifier picks on quality; this machine may still lack the
            # chosen lane's tooling (no Chromium, no font). The other lane is a
            # worse fit but a translated document, so try it before giving up.
            candidates = [lane, "measure" if lane == "regenerate" else "regenerate"]
        else:
            candidates = [lane]

        available_lanes: list[str] = []
        last_unavail_exc: Exception | None = None
        for candidate in candidates:
            try:
                if candidate == "regenerate":
                    regenerate.resolve_browser()
                else:
                    try:
                        vision.resolve_font(target_lang)
                    except TypeError:
                        vision.resolve_font()
                available_lanes.append(candidate)
            except (
                regenerate.RegenerateUnavailableError,
                vision.VisionUnavailableError,
            ) as exc:
                last_unavail_exc = exc
                logger.info(f"[{job_id}] Vision lane '{candidate}' unavailable: {exc}")
        if not available_lanes:
            raise last_unavail_exc or RuntimeError("No vision lane available")

        self._emit("extracting", 0.1, "Reading page layout...")

        was_auto = source_lang == "auto" or domain_code == "auto"
        pdf_texts: list[str] = []
        has_raster = False
        if file_type == "pdf" and (was_auto or glossary or glossary_resolver is not None):
            has_raster = _pdf_has_raster_images(file_path)
            try:
                pdf_segs = extract_document("pdf", file_path)
                pdf_texts = [s.get("text", "") for s in pdf_segs if s.get("text")]
                if pdf_segs:
                    if source_lang == "auto":
                        from infitrans.utils.language_detect import detect_document_language

                        detected = detect_document_language(pdf_segs)
                        if detected:
                            source_lang = detected
                            logger.info(
                                f"[{job_id}] Vision PDF: auto-detected source language {source_lang}"
                            )
                    if domain_code == "auto":
                        domain_code, _ = self.translator.router.detect_domain(pdf_segs)
                        logger.info(
                            f"[{job_id}] Vision PDF: auto-detected domain {domain_code}"
                        )
            except Exception as exc:
                logger.debug(f"[{job_id}] Optional PDF text-layer probe skipped: {exc}")

        if source_lang == "auto":
            # No extracted segments exist yet to sample, so detection has to
            # wait for the model. Fall back to the configured source language.
            source_lang = (
                settings.SOURCE_LANG if settings.SOURCE_LANG != "auto" else "ja"
            )
            logger.info(f"[{job_id}] Vision path: assuming source {source_lang}")
        if domain_code == "auto":
            domain_code = "general"

        if glossary_resolver is not None and (was_auto or not glossary):
            resolved_glossary = await glossary_resolver(
                source_lang, target_lang, domain_code
            )
            if resolved_glossary is not None:
                glossary = resolved_glossary

        def _progress(done: int, total: int):
            self._emit(
                "translating",
                0.2 + 0.65 * done / max(total, 1),
                f"{done}/{total} pages translated",
            )

        if vision_model and vision_model.strip():
            active_vision_model = vision_model.strip()
        else:
            from infitrans.llm.model_router import model_router

            active_vision_model = model_router.resolve_vision(
                source_lang=source_lang,
                target_lang=target_lang,
                domain=domain_code,
            )

        from infitrans.llm.model_profile import resolve_model_profile

        vision_profile = resolve_model_profile(active_vision_model, is_vision=True)

        await self.model_manager.ensure_model(active_vision_model)

        result_path = output_path
        segments: list[dict] = []
        reports: list = []
        ran_lane = False
        run_exc: Exception | None = None
        for candidate in available_lanes:
            lane = candidate
            engine = regenerate if candidate == "regenerate" else vision
            unavailable = (
                regenerate.RegenerateUnavailableError
                if engine is regenerate
                else vision.VisionUnavailableError
            )
            is_regen = lane == "regenerate"
            prompt_opts = _filter_supported_kwargs(
                self.translator.router.build_visual_prompt,
                {
                    "include_dtp_skill": is_regen,
                    "prompt_profile": "full" if is_regen else vision_profile.prompt_profile,
                },
            )
            extra_rules = self.translator.router.build_visual_prompt(
                source_lang=source_lang,
                target_lang=target_lang,
                domain=domain_code,
                glossary=glossary,
                texts=pdf_texts or None,
                has_raster=has_raster,
                **prompt_opts,
            )
            call_kwargs: dict = {
                "client": self.translator.client,
                "model": active_vision_model,
                "src_path": file_path,
                "out_path": output_path,
                "file_type": file_type,
                "source_lang": source_lang,
                "target_lang": target_lang,
                "extra_rules": extra_rules,
                "on_progress": _progress,
                "domain": domain_code,
            }
            if glossary:
                call_kwargs["glossary"] = glossary
            if engine is vision:
                call_kwargs["enable_layout_preservation"] = True
            optional_visual_kwargs = _filter_supported_kwargs(
                engine.translate_document,
                {
                    "layout_mode": effective_layout_mode,
                    "translate_embedded_images": effective_translate_embedded,
                    "vision_lane": lane,
                },
            )
            call_kwargs.update(optional_visual_kwargs)
            try:
                result_path, segments, reports = await engine.translate_document(
                    **call_kwargs
                )
                ran_lane = True
                run_exc = None
                break
            except unavailable as exc:
                run_exc = exc
                logger.info(
                    f"[{job_id}] Vision lane '{candidate}' failed at runtime, trying fallback: {exc}"
                )
        if run_exc is not None:
            raise run_exc
        if not ran_lane:
            return None

        # ── XLIFF IMPORT MODE (vision): Skip LLM segments, use reviewed XLIFF ──
        if import_xliff_path and segments:
            from infitrans.engine.xliff import (  # noqa: PLC0415
                detect_xliff_target_lang,
                import_xliff,
                merge_xliff_into_segments,
            )

            detected_trg = detect_xliff_target_lang(import_xliff_path)
            if detected_trg:
                target_lang = detected_trg
                logger.info(
                    f"[{job_id}] Vision XLIFF import: auto-detected target language {target_lang}"
                )
            xliff_segs = import_xliff(import_xliff_path)
            segments = merge_xliff_into_segments(segments, xliff_segs)
            logger.info(
                f"[{job_id}] Vision XLIFF import: merged {len(xliff_segs)} segments from {import_xliff_path}"
            )

        self._emit("scoring", 0.9, "Scoring translation confidence...")
        stats = classify_segments(
            segments,
            domain_code=domain_code,
            source_lang=source_lang,
            target_lang=target_lang,
        )["stats"]

        def _field(r, name, default=0):
            return r.get(name, default) if isinstance(r, dict) else getattr(r, name, default)

        clipped = sum(_field(r, "clipped") for r in reports)
        missing = sum(len(_field(r, "missing", [])) for r in reports)
        needs_review = any(_field(r, "needs_review", False) for r in reports)

        # ── VERIFY: measure the output against the source ──
        # Model-free checks. `output_text` is supplied rather than read back
        # because an image output has no text layer, and reading nothing scored
        # every correct image translation as a residue failure.
        verify_report = None
        try:
            from infitrans.engine import verify as _verify

            dom_audits = [_field(r, "dom_audit", None) for r in reports]
            verify_report = _verify.verify_document(
                src_path=file_path,
                out_path=result_path,
                source_lang=source_lang,
                output_text=" ".join(
                    s.get("translated_text", "") for s in segments
                ),
                assets_expected=sum(_field(r, "assets") for r in reports),
                assets_placed=sum(_field(r, "assets_placed") for r in reports),
                dom_audits=dom_audits,
                target_lang=target_lang,
            ).as_dict()
            logger.info(
                f"[{job_id}] Verify: {'PASS' if verify_report['passed'] else 'FAIL'} "
                f"score={verify_report['score']:.3f} "
                + ", ".join(
                    f"{c['name']}={c['score']:.2f}" for c in verify_report["checks"]
                )
            )
        except Exception as exc:  # pragma: no cover - verification is advisory
            logger.warning(f"[{job_id}] Verification could not run: {exc}")

        if verify_report and not verify_report.get("passed", True):
            needs_review = True

        # ── REDLINE OVERLAY & LAYOUT PRESERVATION REPORT ──
        redline_rep_dict = None
        redline_diff_path = None
        redline_page_diff_paths: list[str] = []
        lp_enabled = bool(lane == "measure")
        if lp_enabled:
            try:
                import numpy as np
                from PIL import Image
                from infitrans.engine.layout_preservation.redline import compute_redline_metrics

                if os.path.exists(file_path) and os.path.exists(result_path):
                    page_rl_results = []
                    page_rl_indices: list[int] = []
                    src_page_count = 1
                    out_page_count = 1
                    page_count_mismatch = False
                    rl_eval_failed = False
                    is_pdf_rl = str(file_path).lower().endswith(".pdf") or str(
                        result_path
                    ).lower().endswith(".pdf")
                    if is_pdf_rl:
                        try:
                            import pymupdf
                        except ImportError as imp_err:
                            logger.debug(
                                f"[{job_id}] PyMuPDF unavailable for PDF redline check: {imp_err}"
                            )
                            pymupdf = None

                        if pymupdf is not None:
                            def _safe_page_idx(rep_item, fallback_idx: int) -> int:
                                raw_pg = _field(rep_item, "page", fallback_idx)
                                if raw_pg is None:
                                    return fallback_idx
                                try:
                                    return int(raw_pg)
                                except (TypeError, ValueError):
                                    return fallback_idx

                            rep_by_page = {
                                _safe_page_idx(r, idx): r
                                for idx, r in enumerate(reports or [])
                            }
                            doc_src = None
                            doc_out = None
                            try:
                                doc_src = pymupdf.open(file_path)
                                src_page_count = len(doc_src)
                            except Exception as src_err:
                                logger.debug(
                                    f"[{job_id}] Failed to open source PDF for redline check: {src_err}"
                                )
                                rl_eval_failed = True

                            if doc_src is not None:
                                try:
                                    doc_out = pymupdf.open(result_path)
                                    out_page_count = len(doc_out)
                                except Exception as out_err:
                                    logger.debug(
                                        f"[{job_id}] Failed to open output PDF for redline check: {out_err}"
                                    )
                                    out_page_count = 0
                                    rl_eval_failed = True

                            try:
                                if doc_src is not None and doc_out is not None:
                                    page_count_mismatch = (
                                        src_page_count != out_page_count
                                        or out_page_count == 0
                                    )
                                    n_pages = min(src_page_count, out_page_count)
                                    if n_pages > 48:
                                        step_rl = (n_pages - 1) / 31.0
                                        eval_pnos_set = {
                                            0,
                                            min(1, n_pages - 1),
                                            n_pages - 1,
                                            *(
                                                min(
                                                    n_pages - 1,
                                                    max(0, int(round(k * step_rl))),
                                                )
                                                for k in range(32)
                                            ),
                                        }
                                        for p_k, r_k in rep_by_page.items():
                                            if (
                                                0 <= p_k < n_pages
                                                and _field(r_k, "seams", None)
                                            ):
                                                eval_pnos_set.add(p_k)
                                        eval_pnos = sorted(eval_pnos_set)
                                    else:
                                        eval_pnos = list(range(n_pages))
                                    keep_diff_overlay = bool(
                                        getattr(settings, "SAVE_REDLINE_DIFF", False)
                                    )
                                    for pno in eval_pnos:
                                        try:
                                            pg_rep = rep_by_page.get(
                                                pno,
                                                reports[pno]
                                                if reports and pno < len(reports)
                                                else None,
                                            )
                                            pg_seams = (
                                                _field(pg_rep, "seams", None)
                                                if pg_rep is not None
                                                else None
                                            )
                                            pg_tmask = (
                                                _field(pg_rep, "text_mask", None)
                                                if pg_rep is not None
                                                else None
                                            )
                                            pg_uicomps = (
                                                _field(pg_rep, "ui_components", None)
                                                if pg_rep is not None
                                                else None
                                            )
                                            pg_pbg = (
                                                _field(
                                                    pg_rep,
                                                    "peer_baseline_groups",
                                                    None,
                                                )
                                                if pg_rep is not None
                                                else None
                                            )
                                            pg_src = doc_src[pno]
                                            pg_out = doc_out[pno]
                                            if (
                                                pg_tmask is not None
                                                and hasattr(pg_tmask, "shape")
                                                and len(pg_tmask.shape) >= 2
                                            ):
                                                sx = float(pg_tmask.shape[1]) / max(
                                                    float(pg_src.rect.width), 1.0
                                                )
                                                sy = float(pg_tmask.shape[0]) / max(
                                                    float(pg_src.rect.height), 1.0
                                                )
                                                mat = pymupdf.Matrix(sx, sy)
                                                pix_src = pg_src.get_pixmap(
                                                    matrix=mat, alpha=False
                                                )
                                                pix_out = pg_out.get_pixmap(
                                                    matrix=mat, alpha=False
                                                )
                                            else:
                                                pix_src = pg_src.get_pixmap(alpha=False)
                                                pix_out = pg_out.get_pixmap(alpha=False)
                                                if (
                                                    pix_src.height == pix_out.height
                                                    and pix_src.width == pix_out.width
                                                ):
                                                    tmask = np.zeros(
                                                        (pix_src.height, pix_src.width),
                                                        dtype=bool,
                                                    )
                                                    sx_p = pix_src.width / max(
                                                        float(pg_src.rect.width), 1.0
                                                    )
                                                    sy_p = pix_src.height / max(
                                                        float(pg_src.rect.height), 1.0
                                                    )
                                                    for pg in (pg_src, pg_out):
                                                        for blk in pg.get_text(
                                                            "dict"
                                                        ).get("blocks", []):
                                                            if blk.get("type") != 0:
                                                                continue
                                                            for ln in blk.get(
                                                                "lines", []
                                                            ):
                                                                for sp in ln.get(
                                                                    "spans", []
                                                                ):
                                                                    (
                                                                        bx0,
                                                                        by0,
                                                                        bx1,
                                                                        by1,
                                                                    ) = sp["bbox"]
                                                                    ix0 = max(
                                                                        0,
                                                                        int(
                                                                            np.floor(
                                                                                bx0
                                                                                * sx_p
                                                                            )
                                                                        )
                                                                        - 3,
                                                                    )
                                                                    iy0 = max(
                                                                        0,
                                                                        int(
                                                                            np.floor(
                                                                                by0
                                                                                * sy_p
                                                                            )
                                                                        )
                                                                        - 3,
                                                                    )
                                                                    ix1 = min(
                                                                        pix_src.width,
                                                                        int(
                                                                            np.ceil(
                                                                                bx1
                                                                                * sx_p
                                                                            )
                                                                        )
                                                                        + 3,
                                                                    )
                                                                    iy1 = min(
                                                                        pix_src.height,
                                                                        int(
                                                                            np.ceil(
                                                                                by1
                                                                                * sy_p
                                                                            )
                                                                        )
                                                                        + 3,
                                                                    )
                                                                    tmask[
                                                                        iy0:iy1, ix0:ix1
                                                                    ] = True
                                                    if tmask.any():
                                                        pg_tmask = tmask
                                            orig_arr = (
                                                np.frombuffer(
                                                    pix_src.samples, dtype=np.uint8
                                                )
                                                .reshape(
                                                    (pix_src.height, pix_src.width, 3)
                                                )
                                                .copy()
                                            )
                                            out_arr = (
                                                np.frombuffer(
                                                    pix_out.samples, dtype=np.uint8
                                                )
                                                .reshape(
                                                    (pix_out.height, pix_out.width, 3)
                                                )
                                                .copy()
                                            )
                                            rl_res_p = compute_redline_metrics(
                                                orig_img=orig_arr,
                                                out_img=out_arr,
                                                seams=pg_seams,
                                                text_mask=pg_tmask,
                                                ui_components=pg_uicomps,
                                                peer_baseline_groups=pg_pbg,
                                            )
                                            if not keep_diff_overlay:
                                                rl_res_p.diff_overlay = None
                                            page_rl_results.append(rl_res_p)
                                            page_rl_indices.append(pno)
                                        except Exception as pg_err:
                                            logger.debug(
                                                f"[{job_id}] PDF redline check failed on page {pno}: {pg_err}"
                                            )
                                            rl_eval_failed = True
                            finally:
                                if doc_out is not None:
                                    doc_out.close()
                                if doc_src is not None:
                                    doc_src.close()
                    else:
                        try:
                            first_rep = reports[0] if reports else None
                            rep_seams = (
                                _field(first_rep, "seams", None)
                                if first_rep is not None
                                else None
                            )
                            rep_tmask = (
                                _field(first_rep, "text_mask", None)
                                if first_rep is not None
                                else None
                            )
                            rep_uicomps = (
                                _field(first_rep, "ui_components", None)
                                if first_rep is not None
                                else None
                            )
                            rep_pbg = (
                                _field(first_rep, "peer_baseline_groups", None)
                                if first_rep is not None
                                else None
                            )
                            page_rl_results.append(
                                compute_redline_metrics(
                                    orig_img=file_path,
                                    out_img=result_path,
                                    seams=rep_seams,
                                    text_mask=rep_tmask,
                                    ui_components=rep_uicomps,
                                    peer_baseline_groups=rep_pbg,
                                )
                            )
                            page_rl_indices.append(0)
                        except Exception as img_rl_err:
                            logger.debug(
                                f"[{job_id}] Image redline check failed: {img_rl_err}"
                            )
                            out_page_count = 0
                            rl_eval_failed = True
                    if page_rl_results or page_count_mismatch or rl_eval_failed:
                        if page_count_mismatch or rl_eval_failed:
                            page_ratio = len(page_rl_results) / max(
                                src_page_count, out_page_count, 1
                            )
                            redline_rep_dict = {
                                "passed": False,
                                "score": 0.0,
                                "pim": (
                                    min(r.pim for r in page_rl_results) * page_ratio
                                    if page_rl_results
                                    else 0.0
                                ),
                                "rpi": (
                                    min(r.rpi for r in page_rl_results) * page_ratio
                                    if page_rl_results
                                    else 0.0
                                ),
                                "column_alignment_delta": (
                                    max(
                                        r.column_alignment_delta
                                        for r in page_rl_results
                                    )
                                    if page_rl_results
                                    else 0.0
                                ),
                                "peer_baseline_delta": (
                                    max(
                                        r.peer_baseline_delta
                                        for r in page_rl_results
                                    )
                                    if page_rl_results
                                    else 0.0
                                ),
                                "containment_passed": False,
                                "pixel_diff_count": sum(
                                    r.pixel_diff_count for r in page_rl_results
                                ),
                                "aspect_ratio_distortion": (
                                    max(
                                        r.aspect_ratio_distortion
                                        for r in page_rl_results
                                    )
                                    if page_rl_results
                                    else 0.0
                                ),
                                "collision_area": sum(
                                    r.collision_area for r in page_rl_results
                                ),
                                "pages_evaluated": len(page_rl_results),
                                "page_count_mismatch": bool(page_count_mismatch),
                            }
                        else:
                            redline_rep_dict = {
                                "passed": all(r.passed for r in page_rl_results),
                                "score": min(r.score for r in page_rl_results),
                                "pim": min(r.pim for r in page_rl_results),
                                "rpi": min(r.rpi for r in page_rl_results),
                                "column_alignment_delta": max(
                                    r.column_alignment_delta for r in page_rl_results
                                ),
                                "peer_baseline_delta": max(
                                    r.peer_baseline_delta for r in page_rl_results
                                ),
                                "containment_passed": all(
                                    r.containment_passed for r in page_rl_results
                                ),
                                "pixel_diff_count": sum(
                                    r.pixel_diff_count for r in page_rl_results
                                ),
                                "aspect_ratio_distortion": max(
                                    r.aspect_ratio_distortion for r in page_rl_results
                                ),
                                "collision_area": sum(
                                    r.collision_area for r in page_rl_results
                                ),
                                "pages_evaluated": len(page_rl_results),
                                "page_count_mismatch": False,
                            }
                    if page_rl_results:
                        worst_rl = min(
                            page_rl_results,
                            key=lambda r: (r.passed, r.score, r.pim),
                        )
                        if worst_rl.diff_overlay is not None and bool(
                            getattr(settings, "SAVE_REDLINE_DIFF", False)
                        ):
                            out_dir = os.path.dirname(result_path) or "."
                            base_name = os.path.splitext(
                                os.path.basename(result_path)
                            )[0]
                            redline_diff_path = os.path.join(
                                out_dir, f"{base_name}_redline_diff.png"
                            )
                            Image.fromarray(worst_rl.diff_overlay).save(
                                redline_diff_path
                            )
                            if len(page_rl_results) > 1 or (
                                is_pdf_rl and max(src_page_count, out_page_count) > 1
                            ):
                                for pg_idx, pg_rl in zip(
                                    page_rl_indices, page_rl_results
                                ):
                                    if (
                                        not pg_rl.passed
                                        and pg_rl.diff_overlay is not None
                                    ):
                                        pg_diff_path = os.path.join(
                                            out_dir,
                                            f"{base_name}_p{pg_idx}_redline_diff.png",
                                        )
                                        Image.fromarray(pg_rl.diff_overlay).save(
                                            pg_diff_path
                                        )
                                        redline_page_diff_paths.append(pg_diff_path)
                            logger.info(
                                f"[{job_id}] Saved redline visual diff overlay: {redline_diff_path}"
                            )
            except Exception as rl_err:
                logger.debug(f"[{job_id}] Redline verification overlay computation skipped: {rl_err}")

        xliff_path: str | None = None
        if export_xliff_flag and segments:
            self._emit("exporting", 0.92, f"Exporting bilingual XLIFF {xliff_version}...")
            xliff_path = os.path.splitext(result_path)[0] + ".xlf"
            os.makedirs(os.path.dirname(os.path.abspath(xliff_path)), exist_ok=True)
            xliff_segs = (
                segments
                if any((s.get("text") or "").strip() for s in segments)
                else [
                    s
                    if (s.get("text") or "").strip()
                    else {**s, "text": s.get("translated_text", "")}
                    for s in segments
                ]
            )
            export_xliff(
                xliff_segs,
                os.path.basename(file_path),
                file_type,
                xliff_path,
                source_lang=source_lang,
                target_lang=target_lang,
                version=xliff_version,
            )
            logger.info(f"[{job_id}] XLIFF {xliff_version} exported → {xliff_path}")

        duration = time.time() - start_time
        self._emit("completed", 1.0, f"Done in {duration:.1f}s!")
        logger.info(
            f"[{job_id}] Vision pipeline: {len(reports)} page(s), "
            f"{len(segments)} units, {clipped} clipped, {missing} untranslated"
        )

        out_res = {
            "status": "completed",
            "output_path": result_path,
            "source_lang": source_lang,
            "detected_source_lang": source_lang,
            "segments_count": len(segments),
            "duration_seconds": duration,
            "error": None,
            "confidence_stats": stats,
            "_segments": segments,
            "pages": len(reports),
            "clipped_units": clipped,
            "lane": lane,
            "verify": verify_report,
            "needs_review": needs_review,
            "layout_preservation": {
                "enabled": lp_enabled,
                "redline_report": redline_rep_dict or (verify_report.get("redline") if verify_report else None),
                "redline_diff_path": redline_diff_path,
                **(
                    {"redline_page_diff_paths": redline_page_diff_paths}
                    if redline_page_diff_paths
                    else {}
                ),
            },
        }
        if xliff_path:
            out_res["xliff_path"] = xliff_path
        return out_res

    async def _translate_markdown_incremental(
        self,
        file_path: str,
        file_type: str,
        job_id: str,
        output_path: str,
        sidecar_file: str,
        glossary: list[dict] | None,
        domain_code: str,
        source_lang: str,
        target_lang: str,
        start_time: float,
        glossary_resolver: Callable | None = None,
    ) -> dict | None:
        """Translate only modified/added Markdown sections using `.i18n.yaml` sidecar."""
        import tempfile
        from infitrans.engine.pairing import (
            compute_pairing_record,
            parse_pairing_yaml,
            plan_incremental_sections,
            render_pairing_yaml,
        )

        if not (os.path.isfile(output_path) and os.path.isfile(sidecar_file)):
            return None

        try:
            with open(file_path, "r", encoding="utf-8") as f:
                source_text = f.read()
            with open(output_path, "r", encoding="utf-8") as f:
                existing_target_text = f.read()
            with open(sidecar_file, "r", encoding="utf-8") as f:
                sidecar = parse_pairing_yaml(f.read())
        except Exception as exc:
            logger.warning(f"[{job_id}] Could not read sidecar for incremental mode: {exc}")
            return None

        src_secs, reusable = plan_incremental_sections(
            source_text, existing_target_text, sidecar
        )
        if not src_secs or not reusable:
            return None

        reused_count = len(reusable)
        total_secs = len(src_secs)
        logger.info(
            f"[{job_id}] Incremental pairing: reusing {reused_count}/{total_secs} unchanged section(s)"
        )

        final_target_sections: list[str] = []
        all_translated_segments: list[dict] = []
        resolved_once = False
        ensured_model: str | None = None

        for s_sec in src_secs:
            if s_sec.index in reusable:
                final_target_sections.append(reusable[s_sec.index])
                continue

            with tempfile.NamedTemporaryFile(
                mode="w", suffix=f".{file_type}", encoding="utf-8", delete=False
            ) as tmp_in:
                tmp_in.write(s_sec.raw_text)
                tmp_in_path = tmp_in.name

            tmp_out_path = tmp_in_path + f".out.{file_type}"
            try:
                sec_segs = extract_document(file_type, tmp_in_path)
                if sec_segs:
                    was_auto = source_lang == "auto" or domain_code == "auto"
                    init_src, init_dom = source_lang, domain_code
                    if source_lang == "auto":
                        from infitrans.utils.language_detect import detect_document_language

                        source_lang = detect_document_language(sec_segs) or "en"
                    if domain_code == "auto":
                        domain_code, _ = self.translator.router.detect_domain(sec_segs)
                    if was_auto:
                        from infitrans.config import settings
                        from infitrans.llm.model_router import model_router

                        pre_model = model_router.resolve(init_src, target_lang, init_dom)
                        new_model = model_router.resolve(source_lang, target_lang, domain_code)
                        if self.model == pre_model and new_model != settings.MODEL:
                            self.model = new_model
                            self.translator.model = new_model
                    if glossary_resolver is not None and not resolved_once:
                        resolved_glossary = await glossary_resolver(
                            source_lang, target_lang, domain_code
                        )
                        if resolved_glossary is not None:
                            glossary = resolved_glossary
                        resolved_once = True

                    if self.model != ensured_model:
                        await self.model_manager.ensure_model(self.model)
                        ensured_model = self.model
                    batches = chunk_segments(sec_segs)
                    await self.translator.translate_all(
                        batches,
                        file_type,
                        glossary,
                        domain_code=domain_code,
                        source_lang=source_lang,
                        target_lang=target_lang,
                    )
                    reconstruct_plaintext(tmp_in_path, sec_segs, tmp_out_path)
                    with open(tmp_out_path, "r", encoding="utf-8") as f:
                        translated_sec_text = f.read()
                    # Ensure heading level prefix is preserved if LLM dropped or altered '#'
                    if s_sec.level > 0:
                        expected_prefix = "#" * s_sec.level + " "
                        sec_lines = translated_sec_text.splitlines(keepends=True)
                        if sec_lines and not sec_lines[0].lstrip().startswith(expected_prefix):
                            first_body = sec_lines[0].lstrip().lstrip("#").lstrip()
                            sec_lines[0] = expected_prefix + first_body
                            translated_sec_text = "".join(sec_lines)
                    # Ensure trailing newline matches original section raw_text
                    if s_sec.raw_text.endswith("\n") and not translated_sec_text.endswith("\n"):
                        translated_sec_text += "\n"
                    final_target_sections.append(translated_sec_text)
                    all_translated_segments.extend(sec_segs)
                else:
                    final_target_sections.append(s_sec.raw_text)
            finally:
                for p in (tmp_in_path, tmp_out_path):
                    if os.path.exists(p):
                        os.remove(p)

        os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
        merged_target = "".join(final_target_sections)
        with open(output_path, "w", encoding="utf-8") as f:
            f.write(merged_target)

        try:
            new_record = compute_pairing_record(
                source_text, merged_target, file_path, output_path
            )
            with open(sidecar_file, "w", encoding="utf-8") as f:
                f.write(render_pairing_yaml(new_record))
        except Exception as exc:
            logger.warning(f"[{job_id}] Could not update sidecar {sidecar_file}: {exc}")

        if all_translated_segments:
            confidence_result = classify_segments(
                all_translated_segments,
                domain_code=domain_code if domain_code != "auto" else "general",
                source_lang=source_lang if source_lang != "auto" else "en",
                target_lang=target_lang,
            )
            stats = confidence_result["stats"]
        else:
            stats = {
                "total": reused_count,
                "high_count": reused_count,
                "medium_count": 0,
                "low_count": 0,
                "high_pct": 100.0,
                "medium_pct": 0.0,
                "low_pct": 0.0,
                "avg_confidence": 1.0,
            }
        resolved_src = source_lang if source_lang != "auto" else "en"
        verify_report = None
        try:
            from infitrans.engine import verify as _verify

            verify_report = _verify.verify_plaintext(
                src_path=file_path,
                out_path=output_path,
                source_lang=resolved_src,
                target_lang=target_lang,
            ).as_dict()
        except Exception as exc:  # pragma: no cover - verification is advisory
            logger.warning(f"[{job_id}] Verification could not run: {exc}")

        duration = time.time() - start_time
        self._emit("completed", 1.0, f"Incremental translation done in {duration:.1f}s!")
        return {
            "status": "completed",
            "output_path": output_path,
            "source_lang": resolved_src,
            "detected_source_lang": resolved_src,
            "sidecar_path": sidecar_file,
            "incremental_reused_sections": reused_count,
            "incremental_total_sections": total_secs,
            "segments_count": max(len(all_translated_segments), reused_count),
            "duration_seconds": duration,
            "error": None,
            "confidence_stats": stats,
            "_segments": all_translated_segments,
            "verify": verify_report,
        }

    async def translate_file(
        self,
        file_path: str,
        file_type: str,
        job_id: str,
        output_path: str,
        glossary: list[dict] | None = None,
        domain_code: str = "general",
        export_xliff_flag: bool = False,
        xliff_version: str = "2.1",
        import_xliff_path: str | None = None,
        no_translate: bool = False,
        source_lang: str = "ja",
        target_lang: str = "vi",
        incremental: bool = False,
        sidecar_path: str | None = None,
        glossary_resolver: Callable | None = None,
        model: str | None = None,
        vision_model: str | None = None,
        vision_lane: str | None = None,
        layout_mode: str | None = None,
        translate_embedded_images: bool | None = None,
    ) -> dict:
        """Run complete translation pipeline.

        Args:
            file_path: Path to input file.
            file_type: Detected file type.
            job_id: Job UUID for tracking.
            output_path: Target output file path.
            glossary: Optional glossary terms.

        Returns:
            {
                "status": "completed" | "failed",
                "output_path": str | None,
                "segments_count": int,
                "duration_seconds": float,
                "error": str | None,
            }
        """
        start_time = time.time()
        segments_count = 0
        detected_domain: str | None = None
        domain_confidence: float | None = None

        from infitrans.config import (
            resolve_translate_embedded_images,
            settings as _cfg_settings,
        )

        explicit_model = (model or "").strip() or None
        effective_vision_model = (
            (vision_model or "").strip() or explicit_model or None
        )
        effective_vision_lane = (vision_lane or "").strip().lower() or None
        effective_layout_mode = (
            (layout_mode or "").strip().lower()
            or getattr(_cfg_settings, "LAYOUT_MODE", "publish")
        )
        if effective_layout_mode not in ("publish", "strict", "reflow"):
            raise ValueError(
                f"Invalid layout_mode={effective_layout_mode!r}; expected 'publish', 'strict', or 'reflow'"
            )
        effective_translate_embedded = resolve_translate_embedded_images(
            translate_embedded_images,
            file_type,
            default=getattr(_cfg_settings, "TRANSLATE_EMBEDDED_IMAGES", None),
        )
        if explicit_model:
            self.model = explicit_model
            self.translator.model = explicit_model

        try:
            # ── INCREMENTAL SECTION-HASH FAST PATH (Markdown / Text) ──
            if incremental and file_type in ("md", "txt") and not import_xliff_path and not no_translate:
                from infitrans.engine.pairing import default_sidecar_path

                resolved_sidecar = sidecar_path or default_sidecar_path(output_path)
                inc_result = await self._translate_markdown_incremental(
                    file_path=file_path,
                    file_type=file_type,
                    job_id=job_id,
                    output_path=output_path,
                    sidecar_file=resolved_sidecar,
                    glossary=glossary,
                    domain_code=domain_code,
                    source_lang=source_lang,
                    target_lang=target_lang,
                    start_time=start_time,
                    glossary_resolver=glossary_resolver,
                )
                if inc_result is not None:
                    return inc_result

            # ── VISION PATH: PDF and images ──
            # Layout is measured from the document and only the glyphs are
            # replaced, so vector art, logos and photos survive. Falls back to
            # plain text when the optional [vision] extra is not installed.
            from infitrans.utils.file_detect import VISION_TYPES

            if file_type in VISION_TYPES:
                try:
                    visual = await self._translate_visual(
                        file_path=file_path,
                        file_type=file_type,
                        job_id=job_id,
                        output_path=output_path,
                        domain_code=domain_code,
                        source_lang=source_lang,
                        target_lang=target_lang,
                        start_time=start_time,
                        glossary=glossary,
                        glossary_resolver=glossary_resolver,
                        export_xliff_flag=export_xliff_flag,
                        xliff_version=xliff_version,
                        import_xliff_path=import_xliff_path,
                        no_translate=no_translate,
                        vision_model=effective_vision_model,
                        vision_lane=effective_vision_lane,
                        layout_mode=effective_layout_mode,
                        translate_embedded_images=effective_translate_embedded,
                    )
                    if visual is not None:
                        return visual
                except Exception as vis_exc:
                    from infitrans.engine import regenerate, vision

                    if isinstance(
                        vis_exc,
                        (
                            regenerate.RegenerateUnavailableError,
                            vision.VisionUnavailableError,
                        ),
                    ):
                        if file_type != "pdf":
                            raise ValueError(
                                f"Translating {file_type} needs the vision extra: "
                                "pip install 'infitrans[vision]'"
                            ) from vis_exc
                        logger.warning(
                            f"[{job_id}] Vision extra unavailable ({vis_exc}) — falling back to "
                            f"plain-text output. Install with: pip install 'infitrans[vision]'"
                        )
                    else:
                        raise

            # ── PHASE 1: EXTRACTING (deterministic) ──
            self._emit("extracting", 0.1, "Extracting text from document...")

            segments = extract_document(file_type, file_path)
            segments_count = len(segments)

            logger.info(f"[{job_id}] Extracted {segments_count} segments")
            self._emit("extracting", 0.3, f"Extracted {segments_count} segments")

            if segments_count == 0 and not (
                effective_translate_embedded
                and file_type in ("docx", "pptx", "xlsx", "epub")
                and not no_translate
            ):
                raise ValueError("No translatable text found in document")
            if segments_count == 0:
                logger.info(
                    f"[{job_id}] No text segments found in .{file_type}; "
                    "continuing because translate_embedded_images is enabled"
                )

            was_auto = source_lang == "auto" or domain_code == "auto"
            init_src, init_dom = source_lang, domain_code

            # ── AUTO-DETECT SOURCE LANGUAGE ──
            if source_lang == "auto":
                from infitrans.utils.language_detect import detect_document_language

                # Scan the whole document, not the first 10 segments. Japanese
                # design documents open with kanji-only headings that are
                # indistinguishable from Chinese in isolation, so a short sample
                # mislabelled the entire job as "zh".
                detected = detect_document_language(segments)
                if detected:
                    source_lang = detected
                    logger.info(
                        f"[{job_id}] Auto-detected source language: {source_lang}"
                    )
                    self._emit(
                        "extracting", 0.35, f"Detected source language: {source_lang}"
                    )
                else:
                    # Fallback to English if detection fails
                    source_lang = "en"
                    logger.warning(
                        f"[{job_id}] Language detection failed, falling back to 'en'"
                    )

            # ── AUTO-DETECT DOMAIN (System-1 Calibrated Choice) ──
            if domain_code == "auto":
                detected_domain, domain_confidence = self.translator.router.detect_domain(
                    segments
                )
                domain_code = detected_domain
                logger.info(
                    f"[{job_id}] Auto-detected domain: {domain_code} "
                    f"(confidence={domain_confidence:.2f})"
                )
                self._emit(
                    "extracting",
                    0.38,
                    f"Detected domain: {domain_code} ({domain_confidence:.0%})",
                )

            # ── RE-RESOLVE MODEL ROUTER AFTER AUTO-DETECTION ──
            if was_auto and not explicit_model:
                from infitrans.config import settings
                from infitrans.llm.model_router import model_router

                pre_model = model_router.resolve(init_src, target_lang, init_dom)
                new_model = model_router.resolve(source_lang, target_lang, domain_code)
                if self.model == pre_model and new_model != settings.MODEL:
                    self.model = new_model
                    self.translator.model = new_model
                    logger.info(
                        f"[{job_id}] ModelRouter re-resolved after auto-detection: "
                        f"{source_lang}->{target_lang} [{domain_code}] -> {new_model}"
                    )

            if glossary_resolver is not None and (was_auto or not glossary):
                resolved_glossary = await glossary_resolver(
                    source_lang, target_lang, domain_code
                )
                if resolved_glossary is not None:
                    glossary = resolved_glossary

            # ── XLIFF IMPORT MODE: Skip translation, use reviewed XLIFF ──
            if import_xliff_path:
                self._emit("importing", 0.3, f"Importing XLIFF: {import_xliff_path}")
                detected_trg = detect_xliff_target_lang(import_xliff_path)
                if detected_trg:
                    target_lang = detected_trg
                    logger.info(
                        f"[{job_id}] Auto-detected target language from XLIFF: {target_lang}"
                    )
                xliff_segs = import_xliff(import_xliff_path)
                segments = merge_xliff_into_segments(segments, xliff_segs)
                logger.info(
                    f"[{job_id}] Imported {len(xliff_segs)} segments from XLIFF"
                )

            # ── NO-TRANSLATE MODE: Export blank XLIFF for manual translation ──
            elif no_translate:
                self._emit(
                    "exporting", 0.5, "Exporting blank XLIFF (no translation)..."
                )
                xliff_path = output_path.rsplit(".", 1)[0] + ".xlf"
                export_xliff(
                    segments,
                    os.path.basename(file_path),
                    file_type,
                    xliff_path,
                    source_lang=source_lang,
                    target_lang=target_lang,
                    version=xliff_version,
                )
                duration = time.time() - start_time
                self._emit("completed", 1.0, f"Blank XLIFF exported in {duration:.1f}s")
                return {
                    "status": "completed",
                    "output_path": None,
                    "source_lang": source_lang,
                    "detected_source_lang": source_lang,
                    "xliff_path": xliff_path,
                    "segments_count": segments_count,
                    "duration_seconds": duration,
                    "error": None,
                }

            # ── PHASE 2: TRANSLATING (LLM — parallel batches) ──
            elif segments_count > 0:
                self._emit(
                    "translating", 0.3, f"0/{segments_count} segments translated"
                )
                await self.model_manager.ensure_model(self.model)

                batches = chunk_segments(segments)

                def _on_translate_progress(completed: int, total: int):
                    progress = 0.3 + (0.5 * completed / max(total, 1))
                    self._emit(
                        "translating",
                        progress,
                        f"{completed}/{total} segments translated",
                    )

                translated_count = await self.translator.translate_all(
                    batches,
                    file_type,
                    glossary,
                    domain_code=domain_code,
                    source_lang=source_lang,
                    target_lang=target_lang,
                    on_progress=_on_translate_progress,
                )

                logger.info(f"[{job_id}] Translated {translated_count} segments")
            else:
                self._emit(
                    "translating", 0.5, "Translating embedded document images..."
                )
                logger.info(
                    f"[{job_id}] Skipping text-segment translation (0 text segments); "
                    f"proceeding to embedded-image reconstruction for .{file_type}"
                )

            # ── CONFIDENCE SCORING ──
            self._emit("scoring", 0.78, "Scoring translation confidence...")
            confidence_result = classify_segments(
                segments,
                domain_code=domain_code,
                source_lang=source_lang,
                target_lang=target_lang,
            )
            stats = confidence_result["stats"]
            logger.info(
                f"[{job_id}] Confidence: {stats['high_count']} HIGH, "
                f"{stats['medium_count']} MEDIUM, {stats['low_count']} LOW "
                f"(avg={stats['avg_confidence']:.2f})"
            )

            # ── XLIFF EXPORT (if requested) ──
            xliff_path = None
            if export_xliff_flag:
                self._emit(
                    "exporting", 0.79, f"Exporting bilingual XLIFF {xliff_version}..."
                )
                xliff_path = output_path.rsplit(".", 1)[0] + ".xlf"
                export_xliff(
                    segments,
                    os.path.basename(file_path),
                    file_type,
                    xliff_path,
                    source_lang=source_lang,
                    target_lang=target_lang,
                    version=xliff_version,
                )
                logger.info(f"[{job_id}] XLIFF {xliff_version} exported → {xliff_path}")

            # ── PHASE 3: RECONSTRUCTING (deterministic) ──
            self._emit("reconstructing", 0.8, "Rebuilding file...")

            if file_type == "pdf":
                # PDF gets its own writer. Routing it through
                # reconstruct_plaintext() produced a .txt containing the
                # mojibake'd source PDF binary: that function resolves segments
                # with ^line[N] (never matching PDF's page[N]:line[M]) and then
                # copies the original file through byte for byte.
                base = output_path.rsplit(".", 1)[0]
                output_path = base + ".txt"
                logger.info(
                    f"[{job_id}] PDF input → translated output will be .txt "
                    f"(PDF layout reconstruction not supported)"
                )
                result_path = reconstruct_pdf_text(segments, output_path)
            elif file_type in ("txt", "md", "csv"):
                result_path = reconstruct_plaintext(file_path, segments, output_path)
            else:
                image_translate_fn = None
                if effective_translate_embedded and file_type in (
                    "docx",
                    "pptx",
                    "xlsx",
                    "epub",
                ):
                    if effective_vision_model:
                        embedded_v_model = effective_vision_model
                    else:
                        from infitrans.llm.model_router import model_router

                        embedded_v_model = model_router.resolve_vision(
                            source_lang=source_lang,
                            target_lang=target_lang,
                            domain=domain_code,
                        )
                    await self.model_manager.ensure_model(embedded_v_model)
                    image_translate_fn = self._build_embedded_image_translate_fn(
                        vision_model=embedded_v_model,
                        domain_code=domain_code,
                        glossary=glossary,
                        loop=asyncio.get_running_loop(),
                    )

                reconstruct_extra = _filter_supported_kwargs(
                    reconstruct_document,
                    {
                        "layout_mode": effective_layout_mode,
                        "strict_layout": effective_layout_mode == "strict",
                        "translate_embedded_images": effective_translate_embedded,
                        "source_lang": source_lang,
                        "image_translate_fn": image_translate_fn,
                    },
                )
                if image_translate_fn is not None:
                    result_path = await asyncio.to_thread(
                        reconstruct_document,
                        file_type=file_type,
                        file_path=file_path,
                        segments=segments,
                        output_path=output_path,
                        target_lang=target_lang,
                        **reconstruct_extra,
                    )
                else:
                    result_path = reconstruct_document(
                        file_type=file_type,
                        file_path=file_path,
                        segments=segments,
                        output_path=output_path,
                        target_lang=target_lang,
                        **reconstruct_extra,
                    )

            # ── SIDECAR PAIRING EMISSION (when incremental or sidecar_path requested) ──
            emitted_sidecar: str | None = None
            if (incremental or sidecar_path) and file_type in ("md", "txt"):
                from infitrans.engine.pairing import (
                    compute_pairing_record,
                    default_sidecar_path,
                    render_pairing_yaml,
                )

                target_sidecar = sidecar_path or default_sidecar_path(result_path)
                try:
                    with open(file_path, "r", encoding="utf-8") as sf, open(
                        result_path, "r", encoding="utf-8"
                    ) as tf:
                        rec = compute_pairing_record(
                            sf.read(), tf.read(), file_path, result_path
                        )
                    with open(target_sidecar, "w", encoding="utf-8") as yf:
                        yf.write(render_pairing_yaml(rec))
                    emitted_sidecar = target_sidecar
                except Exception as exc:
                    logger.warning(f"[{job_id}] Could not write sidecar {target_sidecar}: {exc}")

            # ── PHASE 4: VERIFYING ──
            self._emit("verifying", 0.95, "Checking output...")

            if not os.path.exists(result_path):
                raise FileNotFoundError(f"Output file not found: {result_path}")

            verify_report = None
            try:
                from infitrans.engine import verify as _verify

                if file_type in ("xlsx", "docx", "pptx"):
                    verify_report = _verify.verify_ooxml(
                        src_path=file_path,
                        out_path=result_path,
                        source_lang=source_lang,
                        target_lang=target_lang,
                    ).as_dict()
                elif file_type == "epub":
                    verify_report = _verify.verify_epub(
                        src_path=file_path,
                        out_path=result_path,
                        source_lang=source_lang,
                        target_lang=target_lang,
                    ).as_dict()
                elif file_type in ("txt", "md", "csv", "pdf"):
                    verify_report = _verify.verify_plaintext(
                        src_path=file_path,
                        out_path=result_path,
                        source_lang=source_lang,
                        target_lang=target_lang,
                    ).as_dict()
                if verify_report is not None:
                    logger.info(
                        f"[{job_id}] Verify ({file_type}): "
                        f"{'PASS' if verify_report['passed'] else 'FAIL'} "
                        f"score={verify_report['score']:.3f}"
                    )
            except Exception as exc:  # pragma: no cover - verification is advisory
                logger.warning(f"[{job_id}] Verification could not run: {exc}")

            duration = time.time() - start_time
            self._emit("completed", 1.0, f"Done in {duration:.1f}s!")

            logger.info(f"[{job_id}] Completed in {duration:.1f}s")

            result = {
                "status": "completed",
                "output_path": result_path,
                "source_lang": source_lang,
                "detected_source_lang": source_lang,
                "segments_count": segments_count,
                "duration_seconds": duration,
                "error": None,
                "confidence_stats": stats,
                "_segments": segments,  # For Review Editor DB persistence
                "verify": verify_report,
            }
            if detected_domain is not None:
                result["detected_domain"] = detected_domain
                result["domain_confidence"] = domain_confidence
            if emitted_sidecar:
                result["sidecar_path"] = emitted_sidecar
            if xliff_path:
                result["xliff_path"] = xliff_path
            return result


        except Exception as e:
            duration = time.time() - start_time
            logger.error(f"[{job_id}] Failed: {e}", exc_info=True)
            safe_error_msg = _sanitize_client_error(e)
            self._emit("failed", 0.0, f"Error: {safe_error_msg[:200]}")

            return {
                "status": "failed",
                "output_path": None,
                "source_lang": source_lang,
                "detected_source_lang": source_lang,
                "segments_count": segments_count,
                "duration_seconds": duration,
                "error": safe_error_msg,
            }
