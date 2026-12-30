"""Batch translation via LLM with ||| delimiter, 3-tier glossary scoping, and auto-glossary pass."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import re

from app.agent.glossary import (
    collapse_bilingual_stutter,
    extract_recurring_term_candidates,
    filter_glossary_for_texts,
    find_missing_user_glossary_terms,
    format_glossary_prompt_block,
    merge_user_and_auto_glossary,
    normalize_glossary_entries,
)
from app import config as _app_config
from app.agent.prompt_router import PromptRouter
from app.database import db
from app.languages import get_language
from app.llm.base import LLMClient
from app.llm.model_profile import estimate_num_predict, resolve_model_profile
from app.ollama.exceptions import OllamaTimeoutError

logger = logging.getLogger(__name__)


def _filter_callable_kwargs(func, candidates: dict) -> dict:
    """Pass optional kwargs only when `func` accepts them (or `**kwargs`)."""
    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError):
        return {}
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return dict(candidates)
    return {k: v for k, v in candidates.items() if k in params}


class _SettingsProxy:
    """Delegate attribute lookups to `_app_config.settings` so `reload(app.config)` stays live."""

    def __getattr__(self, name: str):
        return getattr(_app_config.settings, name)


settings = _SettingsProxy()


def _is_valid_embedding(vec: object) -> bool:
    """Return True only when `vec` is a non-empty list of finite numeric floats/ints."""
    return (
        isinstance(vec, list)
        and bool(vec)
        and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in vec)
    )

_MICROCOPY_SEGMENT_TYPES = frozenset(
    {
        "table_cell",
        "header",
        "title",
        "sheet_name",
        "diagram_box",
        "diagram_token",
        "chart",
        "drawing",
        "data_validation",
        "header_footer",
        "numfmt",
    }
)


_UNEXPECTED_DELIM_RE = re.compile(r"[ \t]*\|\|\|[ \t]*")


def _sanitize_unexpected_batch_delimiter(
    source_text: str, translated_text: str
) -> str:
    """Repair unexpected `|||` batch delimiters leaked into a single segment."""
    if "|||" in source_text or "|||" not in translated_text:
        return translated_text
    replacement = "\n" if "\n" in source_text else " "
    cleaned = _UNEXPECTED_DELIM_RE.sub(replacement, translated_text)
    if replacement == " ":
        cleaned = re.sub(r" {2,}", " ", cleaned)
    return cleaned.strip()


_INLINE_BACKTICK_ASCII_RE = re.compile(r"(?<!`)`([A-Za-z0-9_./:@=-]+)`(?!`)")
_BARE_DOLLAR_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9])\$(\d[\d,.]*(?:[kKmMbBtT])?)(?![A-Za-z0-9])"
)


def _restore_bare_dollar_currency(source_text: str, translated_text: str) -> str:
    """Restore bare `$N` currency symbols if the model rewrote them to `N USD` or `US$N`."""
    if "$" not in source_text or not translated_text:
        return translated_text
    src_upper = source_text.upper()
    if "USD" in src_upper or "US$" in src_upper:
        return translated_text
    out = translated_text
    for m in _BARE_DOLLAR_TOKEN_RE.finditer(source_text):
        num = m.group(1)
        exact_tok = f"${num}"
        if exact_tok in out:
            continue
        esc = re.escape(num)
        out = re.sub(rf"(?<![A-Za-z0-9$]){esc}\s*USD\b", exact_tok, out)
        out = re.sub(rf"\bUSD\s*{esc}(?![A-Za-z0-9])", exact_tok, out)
        out = re.sub(rf"\bUS\${esc}(?![A-Za-z0-9])", exact_tok, out)
    return out


def _restore_inline_backtick_tokens(
    source_text: str, translated_text: str, file_type: str
) -> str:
    """Restore stripped single-backtick delimiters around verbatim ASCII code/path spans in MD."""
    if (file_type or "").lower() != "md" or "`" not in source_text:
        return translated_text
    out = translated_text
    seen: set[str] = set()
    for m in _INLINE_BACKTICK_ASCII_RE.finditer(source_text):
        tok = m.group(1)
        if tok in seen or not any(ch in tok for ch in "./_-:@="):
            continue
        seen.add(tok)
        if f"`{tok}`" in out:
            continue
        out = re.sub(
            rf"(?<![`([A-Za-z0-9_./:@=-]){re.escape(tok)}(?![`)A-Za-z0-9_./:@=-])",
            f"`{tok}`",
            out,
        )
    return out


def _build_single_segment_system_prompt(base_system: str) -> str:
    """Strip batch `|||` delimiter rules and add an explicit single-segment preservation rule."""
    cleaned_lines = [line for line in base_system.splitlines() if "|||" not in line]
    cleaned = "\n".join(cleaned_lines).strip()
    return (
        f"{cleaned}\n\n"
        "## SINGLE-SEGMENT MODE\n"
        "This is a SINGLE segment; preserve internal line breaks `\\n` as `\\n` and NEVER output `|||`."
    )


def _sanitize_tm_snippet(text: str) -> str:
    """Sanitize fuzzy TM text before injecting into system prompt."""
    clean = re.sub(r"[\x00-\x1f\x7f]+", " ", str(text or ""))
    clean = clean.replace("|||", "/").replace("`", "'")
    clean = re.sub(r"</?tag(?=\d|\b)", "‹tag", clean, flags=re.IGNORECASE)
    return re.sub(r" {2,}", " ", clean).strip()[:300]


def _build_register_hint(segments: list[dict]) -> str:
    """Build a compact register hint when batch segments contain UI/table/diagram labels."""
    if not segments:
        return ""
    micro_count = sum(
        1 for seg in segments if seg.get("type") in _MICROCOPY_SEGMENT_TYPES
    )
    if micro_count == 0:
        return ""
    if micro_count == len(segments):
        return (
            "## SEGMENT REGISTER HINT\n"
            "All segments in this batch are compact table cells, headers, titles, sheet names, "
            "or diagram labels. Translate each as concise microcopy (noun phrase or bare infinitive). "
            "Do NOT expand short labels into full sentences or append trailing periods absent from the source."
        )
    return (
        "## SEGMENT REGISTER HINT\n"
        "This batch mixes compact table cells/labels with full prose paragraphs. "
        "Keep short labels and table cells concise as microcopy, while writing full prose "
        "sentences in natural, idiomatic, human-grade style."
    )


def _is_poisoned_cache(src: str, cached: str) -> bool:
    """Return True if cache entry contains delimiter tokens leaked into non-delimited source."""
    return "|||" in cached and "|||" not in src


def _parse_context_json(raw: str) -> dict:
    """Extract JSON object from LLM reply (tolerant of markdown code fences)."""
    text = (raw or "").strip()
    if not text:
        return {}
    if "```" in text:
        for chunk in text.split("```"):
            cleaned = chunk.strip()
            if cleaned.lower().startswith("json"):
                cleaned = cleaned[4:].strip()
            if cleaned.startswith("{") and cleaned.endswith("}"):
                try:
                    return json.loads(cleaned)
                except (json.JSONDecodeError, ValueError):
                    pass
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        try:
            return json.loads(text[start : end + 1])
        except (json.JSONDecodeError, ValueError):
            pass
    try:
        return json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return {}


# ── Batch Chunking ──


def chunk_segments(
    segments: list[dict],
    max_chars: int | None = None,
    max_segs: int | None = None,
) -> list[list[dict]]:
    """Split segments into batches that fit the model's context window.

    Invariant:
        sum(len(batch) for batch in batches) == len(segments)
    """
    if max_chars is None:
        max_chars = settings.BATCH_MAX_CHARS
    if max_segs is None:
        max_segs = settings.BATCH_MAX_SEGMENTS

    if not segments:
        return []

    batches: list[list[dict]] = []
    current_batch: list[dict] = []
    current_chars = 0

    for seg in segments:
        text_len = len(seg.get("text", ""))
        if current_batch and (
            current_chars + text_len > max_chars or len(current_batch) >= max_segs
        ):
            batches.append(current_batch)
            current_batch = []
            current_chars = 0
        current_batch.append(seg)
        current_chars += text_len

    if current_batch:
        batches.append(current_batch)

    return batches


# ── Translator ──


class Translator:
    """High-performance batch translator via local or cloud LLM."""

    def __init__(
        self,
        client: LLMClient,
        model: str,
        max_concurrent: int = 1,
        owner_id: str | None = None,
    ):
        """Initialize with LLM client, model name, and tenant scope (`owner_id`)."""
        self.client = client
        self.model = model
        self.owner_id = (owner_id or "").strip()
        self.router = PromptRouter()
        self._max_concurrent = max(1, int(max_concurrent or 1))
        self._semaphore = asyncio.Semaphore(self._max_concurrent)

    async def _init_cache(self):
        """No initialization needed for SurrealDB here."""
        pass

    async def _get_cached_translation(
        self, source: str, source_lang: str, target_lang: str, domain: str
    ) -> tuple[str | None, list[dict]]:
        try:
            # 1. Exact match check (strictly isolated by owner_id; None/'' = public scope)
            result = await db.query(
                "SELECT target FROM translation_cache "
                "WHERE source = $source "
                "AND source_lang = $source_lang "
                "AND target_lang = $target_lang "
                "AND model = $model "
                "AND domain = $domain "
                "AND (owner_id = $owner_id OR ($owner_id = '' AND owner_id IS NONE)) "
                "LIMIT 1",
                {
                    "source": source,
                    "source_lang": source_lang,
                    "target_lang": target_lang,
                    "model": self.model,
                    "domain": domain,
                    "owner_id": self.owner_id,
                },
            )
            records = result if isinstance(result, list) else [result] if result else []
            if records:
                return records[0]["target"], []

            # 2. Fuzzy match (Vector Search) — skip for internal metadata cache keys
            if not settings.ENABLE_FUZZY_CACHE or domain.startswith("__doc_context__:"):
                return None, []

            try:
                query_embedding = await self.client.generate_embedding(
                    model=settings.EMBEDDING_MODEL, prompt=source
                )
            except Exception as e:
                logger.warning(f"Failed to generate embedding: {e}")
                return None, []

            if not _is_valid_embedding(query_embedding):
                return None, []

            base_domain = domain.split("#", 1)[0]
            fuzzy_result = await db.query(
                "SELECT source, target, vector::similarity::cosine(embedding, $query_embedding) AS sim "
                "FROM translation_cache "
                "WHERE source_lang = $source_lang "
                "AND target_lang = $target_lang "
                "AND (domain = $base_domain OR string::starts_with(domain, $domain_prefix)) "
                "AND (owner_id = $owner_id OR ($owner_id = '' AND owner_id IS NONE)) "
                "AND embedding[0] IS NOT NONE "
                "AND array::len(embedding) = array::len($query_embedding) "
                "AND vector::similarity::cosine(embedding, $query_embedding) > 0.8 "
                "ORDER BY sim DESC LIMIT 3",
                {
                    "query_embedding": query_embedding,
                    "source_lang": source_lang,
                    "target_lang": target_lang,
                    "base_domain": base_domain,
                    "domain_prefix": f"{base_domain}#",
                    "owner_id": self.owner_id,
                },
            )
            fuzzy_matches = (
                fuzzy_result
                if isinstance(fuzzy_result, list)
                else [fuzzy_result]
                if fuzzy_result
                else []
            )
            return None, fuzzy_matches
        except Exception as e:
            logger.debug(f"Cache lookup failed (non-fatal): {e}")
            return None, []

    async def _set_cached_translation(
        self, source: str, target: str, source_lang: str, target_lang: str, domain: str
    ):
        try:
            embedding = []
            if settings.ENABLE_FUZZY_CACHE and not domain.startswith("__doc_context__:"):
                try:
                    embedding = await self.client.generate_embedding(
                        model=settings.EMBEDDING_MODEL, prompt=source
                    )
                except Exception as e:
                    logger.warning(
                        f"Failed to generate embedding for cache storage: {e}"
                    )

            raw_key = (
                f"{self.owner_id}_{source}_{source_lang}_{target_lang}_{self.model}_{domain}"
            )
            key_hash = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
            record_id = f"translation_cache:{key_hash}"

            data = {
                "owner_id": self.owner_id,
                "source": source,
                "target": target,
                "source_lang": source_lang,
                "target_lang": target_lang,
                "model": self.model,
                "domain": domain,
            }

            if _is_valid_embedding(embedding):
                data["embedding"] = embedding

            await db.query(
                "UPSERT type::record($id) CONTENT $data",
                {"id": record_id, "data": data},
            )
        except Exception as e:
            logger.debug(f"Cache store failed (non-fatal): {e}")

    def _validate_tags(self, original: str, translated: str) -> bool:
        """Validate that all <tagX> or </tagX> in original exist exactly in translated."""
        orig_tags = sorted(re.findall(r"</?tag\d+>", original))
        trans_tags = sorted(re.findall(r"</?tag\d+>", translated))
        return orig_tags == trans_tags

    def _has_source_leak(
        self, translated: str, source_lang: str, target_lang: str
    ) -> bool:
        """Detect untranslated source language characters left in the output."""
        from app.utils.language_detect import has_source_language

        return has_source_language(translated, source_lang, target_lang)

    async def extract_document_context(
        self,
        segments: list[dict],
        source_lang: str = "ja",
        target_lang: str = "vi",
        domain_code: str = "general",
        user_glossary: list[dict] | None = None,
    ) -> tuple[str, list[dict]]:
        """Pre-batch pass extracting a 1-2 sentence document brief + consistent auto-glossary.

        Respects 3-tier precedence: `user_glossary` acts as style seed and strictly
        overrides any colliding term generated by the auto-glossary pass. Deterministically
        caches valid context payloads in SurrealDB so unchanged multi-batch re-runs execute
        zero LLM calls. Safely falls back to `("", normalized_user_glossary)` on error.
        """
        norm_user = normalize_glossary_entries(user_glossary, default_origin="user")
        if not segments:
            return "", norm_user

        src_profile = get_language(source_lang)
        tgt_profile = get_language(target_lang)

        headings_or_lead: list[str] = []
        for seg in segments:
            txt = re.sub(r"</?tag\d+>", "", str(seg.get("text", ""))).strip()
            if not txt:
                continue
            if (
                txt.startswith("#")
                or seg.get("type") in ("title", "header", "sheet_name")
                or len(headings_or_lead) < 8
            ):
                headings_or_lead.append(txt[:160])
            if len(headings_or_lead) >= 14:
                break

        candidates = extract_recurring_term_candidates(
            segments,
            user_glossary=norm_user,
            max_terms=25,
            min_occurrences=2,
        )

        doc_texts = [str(seg.get("text", "")) for seg in segments if seg.get("text")]
        seed_user: list[dict] | None = None
        if norm_user:
            matched_seeds = filter_glossary_for_texts(norm_user, doc_texts)
            if len(matched_seeds) < 40 and len(norm_user) > len(matched_seeds):
                matched_sources = {e["source"] for e in matched_seeds}
                extra_seeds = [
                    e for e in norm_user if e["source"] not in matched_sources
                ][: 40 - len(matched_seeds)]
                seed_user = (matched_seeds + extra_seeds)[:40]
            else:
                seed_user = matched_seeds[:40]

        profile = resolve_model_profile(self.model)
        prompt_opts = _filter_callable_kwargs(
            self.router.build_visual_prompt,
            {
                "include_dtp_skill": False,
                "prompt_profile": profile.prompt_profile,
            },
        )
        style_context = self.router.build_visual_prompt(
            source_lang=source_lang,
            target_lang=target_lang,
            domain=domain_code,
            glossary=seed_user,
            **prompt_opts,
        )
        system = (
            f"{style_context}\n\n"
            f"## PRE-TRANSLATION TERMINOLOGY LOCK TASK\n"
            f"Analyze the {src_profile.name} document excerpt and recurring terms below to lock "
            f"consistent, idiomatic {tgt_profile.name} terminology across parallel batches.\n"
            f"1. If USER GLOSSARY seeds exist, align compound terms with those exact customer choices "
            f"and NEVER contradict them.\n"
            f"2. Translate every recurring term into natural, concise, domain-accurate {tgt_profile.name} "
            f"(leave zero untranslated {src_profile.name} characters, NEVER produce stuttered pairs "
            f"like `Term (Term)`, and for standalone source terms without parentheses do NOT append "
            f"extra `(English)` glosses).\n"
            f"3. Return JSON ONLY with exact keys:\n"
            f'{{"document_brief": "1-2 concise sentences in English or {tgt_profile.name} describing document purpose & tone", '
            f'"auto_glossary": [{{"source": "...", "target": "..."}}]}}'
        )

        sample_block = "\n".join(f"- {line}" for line in headings_or_lead)
        cand_block = (
            "\n".join(f"- {term}" for term in candidates)
            if candidates
            else "(Extract up to 15 key recurring domain terms from the excerpt)"
        )
        prompt = (
            f"Document Excerpt / Headings:\n{sample_block}\n\n"
            f"Recurring Candidate Terms:\n{cand_block}"
        )

        await self._init_cache()
        user_seed_json = json.dumps(norm_user, ensure_ascii=False, sort_keys=True)
        ctx_hash = hashlib.sha256(
            f"{system}\n{user_seed_json}".encode("utf-8")
        ).hexdigest()[:12]
        ctx_cache_domain = f"__doc_context__:{domain_code}#{ctx_hash}"

        cached_ctx, _ = await self._get_cached_translation(
            prompt, source_lang, target_lang, ctx_cache_domain
        )
        if cached_ctx:
            try:
                cached_obj = json.loads(cached_ctx)
                if isinstance(cached_obj, dict) and isinstance(
                    cached_obj.get("auto_glossary"), list
                ):
                    cached_brief = str(cached_obj.get("document_brief") or "").strip()[
                        :600
                    ]
                    cached_auto = [
                        item
                        for item in cached_obj["auto_glossary"]
                        if isinstance(item, dict)
                    ]
                    merged = merge_user_and_auto_glossary(norm_user, cached_auto)
                    logger.debug(
                        f"Document context cache hit: brief={len(cached_brief)} chars, "
                        f"auto_terms={len(cached_auto)}, total_glossary={len(merged)}"
                    )
                    return cached_brief, merged
            except Exception as exc:
                logger.debug(f"Cached document context invalid, recomputing: {exc}")

        try:
            ctx_extra = _filter_callable_kwargs(
                self.client.generate,
                {
                    "num_predict": estimate_num_predict(
                        max(len(candidates), 8),
                        len(prompt),
                        tier=profile.tier,
                    ),
                    "fmt": profile.json_format,
                },
            )
            async with self._semaphore:
                raw = await self.client.generate(
                    model=self.model,
                    prompt=prompt,
                    system=system,
                    temperature=0.1,
                    num_ctx=settings.TRANSLATION_NUM_CTX,
                    think=profile.think,
                    top_k=settings.TOP_K,
                    top_p=settings.TOP_P,
                    repeat_penalty=settings.REPETITION_PENALTY,
                    **ctx_extra,
                )
            parsed = _parse_context_json(raw)
            if not isinstance(parsed, dict):
                return "", norm_user

            brief = str(
                parsed.get("document_brief") or parsed.get("brief") or ""
            ).strip()[:600]
            raw_terms = (
                parsed.get("auto_glossary")
                or parsed.get("glossary")
                or parsed.get("terms")
                or []
            )
            if isinstance(raw_terms, dict):
                raw_terms = [
                    {"source": str(k), "target": str(v)}
                    for k, v in raw_terms.items()
                ]
            if not isinstance(raw_terms, list):
                raw_terms = []

            clean_auto: list[dict[str, str]] = []
            for item in raw_terms:
                if not isinstance(item, dict):
                    continue
                s_val = str(item.get("source") or item.get("source_text") or "").strip()
                t_raw = str(item.get("target") or item.get("target_text") or "").strip()
                t_val = collapse_bilingual_stutter(s_val, t_raw, norm_user)
                if not s_val or not t_val or "|||" in s_val or "|||" in t_val:
                    continue
                if self._has_source_leak(t_val, source_lang, target_lang):
                    continue
                clean_auto.append(
                    {
                        "source": s_val,
                        "target": t_val,
                        "context": str(item.get("context") or "").strip(),
                        "origin": "auto",
                    }
                )

            ctx_payload = json.dumps(
                {"document_brief": brief, "auto_glossary": clean_auto},
                ensure_ascii=False,
            )
            await self._set_cached_translation(
                prompt, ctx_payload, source_lang, target_lang, ctx_cache_domain
            )

            merged = merge_user_and_auto_glossary(norm_user, clean_auto)
            logger.info(
                f"Document context extracted: brief={len(brief)} chars, "
                f"auto_terms={len(clean_auto)}, total_glossary={len(merged)}"
            )
            return brief, merged
        except Exception as exc:
            logger.warning(
                f"Pre-batch document context extraction skipped (safe fallback): {exc}"
            )
            return "", norm_user

    async def translate_batch(
        self,
        segments: list[dict],
        file_type: str,
        glossary: list[dict] | None = None,
        domain_code: str = "general",
        source_lang: str = "ja",
        target_lang: str = "vi",
        document_brief: str = "",
    ) -> list[dict]:
        """Translate a batch of segments using a single prompt with ||| delimiter."""
        if not segments:
            return segments

        from app.utils.language_detect import extract_english_terms, is_technical_term

        norm_glossary = normalize_glossary_entries(glossary)
        prompt_without_en = self.router.build_prompt(
            source_lang=source_lang,
            target_lang=target_lang,
            domain=domain_code,
            file_type=file_type,
            mixed_languages=[],
        )
        prompt_with_en: str | None = None

        # Per-segment neighbor-independent cache domain:
        # Depends ONLY on segment-local base prompt + segment-matched glossary
        # (never poisoned by neighbor segments' glossary terms or prose document_brief).
        seg_cache_domains: dict[str, str] = {}
        seg_has_en_map: dict[str, bool] = {}

        for s in segments:
            seg_text = s["text"]
            if seg_text in seg_cache_domains:
                continue
            has_en = any(
                is_technical_term(term, domain_code)
                for term in extract_english_terms(seg_text)
            )
            seg_has_en_map[seg_text] = has_en
            if has_en:
                if prompt_with_en is None:
                    prompt_with_en = self.router.build_prompt(
                        source_lang=source_lang,
                        target_lang=target_lang,
                        domain=domain_code,
                        file_type=file_type,
                        mixed_languages=["en"],
                    )
                seg_base_prompt = prompt_with_en
            else:
                seg_base_prompt = prompt_without_en

            seg_gloss = filter_glossary_for_texts(norm_glossary, [seg_text])
            seg_gloss_block = format_glossary_prompt_block(
                seg_gloss, document_brief="", sanitize_delimiter=True
            )
            seg_material = (
                f"{seg_base_prompt}\n\n{seg_gloss_block}"
                if seg_gloss_block
                else seg_base_prompt
            )
            seg_hash = hashlib.sha256(seg_material.encode("utf-8")).hexdigest()[:8]
            seg_cache_domains[seg_text] = f"{domain_code}#{seg_hash}"

        to_translate = []
        all_fuzzy_matches = []
        for seg in segments:
            seg_domain = seg_cache_domains[seg["text"]]
            cache_hit, fuzzy_matches = await self._get_cached_translation(
                seg["text"], source_lang, target_lang, seg_domain
            )
            if cache_hit and not _is_poisoned_cache(seg["text"], cache_hit):
                seg["translated_text"] = _restore_bare_dollar_currency(
                    seg["text"],
                    _restore_inline_backtick_tokens(
                        seg["text"],
                        collapse_bilingual_stutter(
                            seg["text"], cache_hit, norm_glossary
                        ),
                        file_type,
                    ),
                )
                seg["cache_hit"] = True
            else:
                to_translate.append(seg)
                all_fuzzy_matches.extend(fuzzy_matches)

        if not to_translate:
            return segments

        # 1) Build Super-Prompt for uncached segments in this batch
        batch_has_en = any(seg_has_en_map.get(s["text"], False) for s in to_translate)
        if batch_has_en:
            if prompt_with_en is None:
                prompt_with_en = self.router.build_prompt(
                    source_lang=source_lang,
                    target_lang=target_lang,
                    domain=domain_code,
                    file_type=file_type,
                    mixed_languages=["en"],
                )
            system = prompt_with_en
        else:
            system = prompt_without_en

        # 2) Batch-scoped longest-first glossary + document brief injection
        batch_texts = [s.get("text", "") for s in to_translate]
        batch_glossary = filter_glossary_for_texts(norm_glossary, batch_texts)
        context_and_glossary = format_glossary_prompt_block(
            batch_glossary, document_brief=document_brief, sanitize_delimiter=True
        )
        if context_and_glossary:
            system += "\n\n" + context_and_glossary

        batch_system = (
            _build_single_segment_system_prompt(system)
            if len(to_translate) == 1
            else system
        )
        register_hint = _build_register_hint(to_translate)
        if register_hint:
            batch_system += f"\n\n{register_hint}"

        # Inject Fuzzy Matches into System Prompt (sanitized against delimiter/tag injection)
        if all_fuzzy_matches:
            seen = set()
            unique_matches = []
            for m in all_fuzzy_matches:
                if not isinstance(m, dict):
                    continue
                src_m = _sanitize_tm_snippet(str(m.get("source") or ""))
                tgt_m = _sanitize_tm_snippet(str(m.get("target") or ""))
                if src_m and tgt_m and src_m not in seen:
                    seen.add(src_m)
                    unique_matches.append((src_m, tgt_m))

            if unique_matches:
                tm_context = "\n".join(
                    [
                        f"- Original: {src_m}\n  Translation: {tgt_m}"
                        for src_m, tgt_m in unique_matches[:5]
                    ]
                )
                batch_system += (
                    f"\n\n## TRANSLATION MEMORY (FUZZY MATCHES)\n"
                    f"The following previous translations are similar to your current text. "
                    f"Use them as stylistic and terminological references:\n{tm_context}"
                )

        texts = [s["text"] for s in to_translate]
        user_prompt = "|||".join(texts)
        profile = resolve_model_profile(self.model)

        try:
            batch_extra = _filter_callable_kwargs(
                self.client.generate,
                {
                    "num_predict": estimate_num_predict(
                        len(to_translate),
                        len(user_prompt),
                        tier=profile.tier,
                    ),
                },
            )
            async with self._semaphore:
                response = await self.client.generate(
                    model=self.model,
                    prompt=user_prompt,
                    system=batch_system,
                    temperature=settings.TRANSLATION_TEMPERATURE,
                    num_ctx=settings.TRANSLATION_NUM_CTX,
                    think=profile.think,
                    top_k=settings.TOP_K,
                    top_p=settings.TOP_P,
                    repeat_penalty=settings.REPETITION_PENALTY,
                    **batch_extra,
                )
        except OllamaTimeoutError:
            logger.error(
                "LLM Timeout explicitly caught for batch. Skipping to original texts."
            )
            for seg in to_translate:
                seg["translated_text"] = seg["text"]
                seg["cache_hit"] = False
                seg["retry_count"] = 0
            return segments

        # Parse response
        translated = (
            [response.strip()]
            if len(to_translate) == 1
            else response.strip().split("|||")
        )

        needs_retry: list[dict] = []
        retry_glossary_violations: dict[int, list[dict[str, str]]] = {}

        if len(translated) == len(to_translate):
            for seg, trans in zip(to_translate, translated):
                trans_clean = collapse_bilingual_stutter(
                    seg["text"], trans.strip(), norm_glossary
                )
                trans_clean = _sanitize_unexpected_batch_delimiter(
                    seg["text"], trans_clean
                )
                trans_clean = _restore_inline_backtick_tokens(
                    seg["text"], trans_clean, file_type
                )
                trans_clean = _restore_bare_dollar_currency(
                    seg["text"], trans_clean
                )
                missing_user_terms = find_missing_user_glossary_terms(
                    seg["text"], trans_clean, batch_glossary, target_lang=target_lang
                )
                if self._has_source_leak(trans_clean, source_lang, target_lang):
                    logger.warning(
                        f"Source language leak detected in batch output for: {seg['text'][:60]!r}. "
                        f"Queueing for 1-by-1 retry."
                    )
                    needs_retry.append(seg)
                elif not self._validate_tags(seg["text"], trans_clean):
                    logger.warning(
                        "Tag validation failed for segment. Queueing for RALPH retry."
                    )
                    needs_retry.append(seg)
                elif missing_user_terms:
                    logger.warning(
                        f"Mandatory user glossary violation for: {seg['text'][:60]!r}. "
                        f"Missing: {[m['target'] for m in missing_user_terms]}. Queueing for 1-by-1 retry."
                    )
                    retry_glossary_violations[id(seg)] = missing_user_terms
                    needs_retry.append(seg)
                else:
                    seg["translated_text"] = trans_clean
                    seg["cache_hit"] = False
                    seg["retry_count"] = 0
                    await self._set_cached_translation(
                        seg["text"],
                        trans_clean,
                        source_lang,
                        target_lang,
                        seg_cache_domains[seg["text"]],
                    )
        else:
            logger.warning(
                f"Batch count mismatch: expected {len(to_translate)}, "
                f"got {len(translated)}. Falling back to 1-by-1."
            )
            needs_retry = list(to_translate)

        # RALPH Loop: 1-by-1 retry with strict tag + source-leak + user-glossary checking
        single_base_system = (
            _build_single_segment_system_prompt(system) if needs_retry else ""
        )
        for seg in needs_retry:
            max_attempts = settings.TRANSLATION_MAX_RETRIES
            success = False
            single_clean = seg["text"]
            seg_scoped_glossary = filter_glossary_for_texts(
                batch_glossary, [seg["text"]]
            )
            pending_glossary_missing = retry_glossary_violations.get(id(seg), [])
            single_reg_hint = _build_register_hint([seg])

            for attempt in range(1, max_attempts + 1):
                retry_system = (
                    f"{single_base_system}\n\n{single_reg_hint}"
                    if single_reg_hint
                    else single_base_system
                )
                warnings: list[str] = []
                expected_tags = (
                    re.findall(r"</?tag\d+>", seg["text"]) if attempt > 1 else []
                )
                if expected_tags:
                    warnings.append(
                        f"[WARNING] Your previous translation lost XML tags. "
                        f"You MUST preserve exactly these tags: {expected_tags}"
                    )
                if attempt > 1:
                    src = get_language(source_lang)
                    tgt = get_language(target_lang)
                    warnings.append(
                        f"[WARNING] You MUST translate ALL {src.name} text to {tgt.name}. "
                        f"Do NOT leave any {src.name} characters in the output. "
                        f"Every {src.name} word must become a {tgt.name} word."
                    )
                for g_miss in pending_glossary_missing:
                    warnings.append(
                        f'[WARNING] Mandatory user glossary term: "{g_miss["source"]}" '
                        f'MUST be translated as "{g_miss["target"]}"'
                    )
                if warnings:
                    retry_system += "\n\n" + "\n".join(warnings)

                try:
                    retry_extra = _filter_callable_kwargs(
                        self.client.generate,
                        {
                            "num_predict": estimate_num_predict(
                                1,
                                len(seg["text"]),
                                tier=profile.tier,
                            ),
                        },
                    )
                    async with self._semaphore:
                        single_response = await self.client.generate(
                            model=self.model,
                            prompt=seg["text"],
                            system=retry_system,
                            temperature=max(
                                settings.TRANSLATION_TEMPERATURE - 0.1, 0.1
                            ),
                            num_ctx=settings.TRANSLATION_NUM_CTX,
                            think=profile.think,
                            top_k=settings.TOP_K,
                            top_p=settings.TOP_P,
                            repeat_penalty=settings.REPETITION_PENALTY,
                            **retry_extra,
                        )
                except OllamaTimeoutError:
                    logger.error(
                        f"Failed via Timeout during 1-by-1 attempt {attempt}. Graceful Skip."
                    )
                    single_response = seg["text"]

                single_clean = collapse_bilingual_stutter(
                    seg["text"],
                    single_response.strip().strip("|").strip(),
                    norm_glossary,
                )
                single_clean = _sanitize_unexpected_batch_delimiter(
                    seg["text"], single_clean
                )
                single_clean = _restore_inline_backtick_tokens(
                    seg["text"], single_clean, file_type
                )
                single_clean = _restore_bare_dollar_currency(
                    seg["text"], single_clean
                )

                jp_leak = self._has_source_leak(single_clean, source_lang, target_lang)
                tags_ok = self._validate_tags(seg["text"], single_clean)
                missing_after = find_missing_user_glossary_terms(
                    seg["text"], single_clean, seg_scoped_glossary, target_lang=target_lang
                )

                if jp_leak:
                    logger.warning(
                        f"Attempt {attempt}: Source leak still present in: {single_clean[:60]!r}"
                    )
                elif not tags_ok:
                    logger.warning(
                        f"Attempt {attempt}: Tag validation failed for {seg['text'][:60]!r}"
                    )
                elif missing_after:
                    pending_glossary_missing = missing_after
                    logger.warning(
                        f"Attempt {attempt}: Mandatory user glossary term missing: "
                        f"{[m['target'] for m in missing_after]}"
                    )
                else:
                    seg["translated_text"] = single_clean
                    seg["retry_count"] = attempt
                    seg["cache_hit"] = False
                    await self._set_cached_translation(
                        seg["text"],
                        single_clean,
                        source_lang,
                        target_lang,
                        seg_cache_domains[seg["text"]],
                    )
                    success = True
                    break

            if not success:
                logger.error(
                    f"Failed to fully translate after {max_attempts} attempts for: "
                    f"{seg['text'][:80]!r}. Using best-effort output."
                )
                seg["translated_text"] = single_clean
                seg["retry_count"] = max_attempts
                seg["cache_hit"] = False

        return segments

    async def translate_all(
        self,
        batches: list[list[dict]],
        file_type: str,
        glossary: list[dict] | None = None,
        domain_code: str = "general",
        source_lang: str = "ja",
        target_lang: str = "vi",
        on_progress: callable | None = None,
    ) -> int:
        """Translate all batches concurrently with pre-batch document context & glossary lock."""
        if not batches:
            return 0

        await self._init_cache()

        total = sum(len(b) for b in batches)
        completed = 0

        active_glossary = normalize_glossary_entries(glossary, default_origin="user")
        document_brief = ""

        if getattr(settings, "AUTO_GLOSSARY_ENABLED", True) and len(batches) >= getattr(
            settings, "AUTO_GLOSSARY_MIN_BATCHES", 2
        ):
            all_segments = [seg for batch in batches for seg in batch]
            document_brief, active_glossary = await self.extract_document_context(
                all_segments,
                source_lang=source_lang,
                target_lang=target_lang,
                domain_code=domain_code,
                user_glossary=active_glossary,
            )

        async def _translate_with_progress(batch: list[dict]) -> list[dict]:
            nonlocal completed
            result = await self.translate_batch(
                batch,
                file_type,
                active_glossary,
                domain_code,
                source_lang,
                target_lang,
                document_brief=document_brief,
            )
            completed += len(batch)
            if on_progress:
                on_progress(completed, total)
            return result

        if self._max_concurrent <= 1:
            for b in batches:
                await _translate_with_progress(b)
        else:
            batch_sem = asyncio.Semaphore(self._max_concurrent)

            async def _bounded_batch(b: list[dict]) -> list[dict]:
                async with batch_sem:
                    return await _translate_with_progress(b)

            await asyncio.gather(*[_bounded_batch(b) for b in batches])

        return total
