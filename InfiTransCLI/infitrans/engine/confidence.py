"""Multi-signal heuristic + System-1 calibrated confidence scorer (Pure Functional Core).

Assigns a 0.0-1.0 confidence score to each translated segment based on
surface signals (source leak, tag preservation, length ratio, retry count,
cache status) and optional batched System-1 calibrated QE (`system1.py`).
"""

from __future__ import annotations

import re
from functools import reduce
from typing import Any

from infitrans.utils.language_detect import has_source_language

_TAG_RE = re.compile(r"</?tag\d+/?>")


def _surface_signals(
    seg: dict[str, Any],
    domain_code: str = "general",
    source_lang: str = "ja",
    target_lang: str = "vi",
) -> tuple[float, bool, str, str]:
    """Pure function computing (surface_score, hard_cap, source_clean, target_clean)."""
    source = seg.get("text", "")
    target = seg.get("translated_text", "")

    if not target or not target.strip():
        return 0.0, True, "", ""

    target_clean = _TAG_RE.sub("", target)
    source_clean = _TAG_RE.sub("", source)

    from infitrans.utils.language_detect import analyze_segment

    source_analysis = analyze_segment(source_clean, domain_code=domain_code)
    preserved_terms = tuple(source_analysis.get("preserve_terms") or ())
    target_for_leak_check = reduce(
        lambda acc, term: acc.replace(term, ""),
        preserved_terms,
        target_clean,
    )

    has_leak = has_source_language(
        target_for_leak_check, source_lang, target_lang=target_lang
    )
    src_tags = tuple(sorted(_TAG_RE.findall(source)))
    tgt_tags = tuple(sorted(_TAG_RE.findall(target)))
    tag_mismatch = src_tags != tgt_tags

    src_len = max(len(source.strip()), 1)
    tgt_len = len(target.strip())
    ratio = tgt_len / src_len
    bad_ratio = ratio < 0.3 or ratio > 3.0
    retry_count = int(seg.get("retry_count", 0))

    raw_score = (
        1.0
        - (0.5 if has_leak else 0.0)
        - (0.4 if tag_mismatch else 0.0)
        - (0.3 if bad_ratio else 0.0)
        - (0.1 * min(retry_count, 3) if retry_count > 0 else 0.0)
    )
    boosted_score = min(raw_score + 0.2, 1.0) if seg.get("cache_hit") else raw_score
    surface_score = max(0.0, min(1.0, round(boosted_score, 2)))
    hard_cap = tag_mismatch or has_leak or surface_score <= 0.5
    return surface_score, hard_cap, source_clean, target_clean


def _blend_confidence(
    surface_score: float,
    hard_cap: bool,
    qe_result: dict[str, Any] | None,
    weight: float,
) -> tuple[float, dict[str, float]]:
    """Pure function returning (final_confidence, extra_metadata_fields)."""
    if qe_result is None:
        return surface_score, {}

    sem_score = float(qe_result.get("semantic_score", surface_score))
    ans_conf = float(qe_result.get("answer_confidence", 1.0))
    blended = (1.0 - weight) * surface_score + weight * sem_score
    capped = min(blended, surface_score) if hard_cap else blended
    final_conf = max(0.0, min(1.0, round(capped, 2)))
    return final_conf, {
        "semantic_confidence": round(sem_score, 2),
        "answer_confidence": round(ans_conf, 2),
    }


def score_segment(
    seg: dict[str, Any],
    domain_code: str = "general",
    source_lang: str = "ja",
    target_lang: str = "vi",
    use_system1: bool | None = None,
) -> float:
    """Calculate confidence score for a single translated segment."""
    surface_score, hard_cap, source_clean, target_clean = _surface_signals(
        seg,
        domain_code=domain_code,
        source_lang=source_lang,
        target_lang=target_lang,
    )
    if not target_clean:
        return 0.0

    from infitrans.config import settings
    from infitrans.engine.system1 import system1_engine

    should_use_sys1 = (
        use_system1
        if use_system1 is not None
        else system1_engine.is_calibrated_model_active()
    )
    qe_result: dict[str, Any] | None = None
    if should_use_sys1 and not seg.get("cache_hit"):
        try:
            qe_result = system1_engine.evaluate_translation_pair(
                source=source_clean,
                target=target_clean,
                domain_code=domain_code,
                source_lang=source_lang,
            )
        except Exception:
            qe_result = None

    weight = max(0.0, min(1.0, float(getattr(settings, "SYSTEM1_WEIGHT", 0.6))))
    final_conf, meta = _blend_confidence(surface_score, hard_cap, qe_result, weight)
    if meta:
        seg.update(meta)
    return final_conf


def classify_segments(
    segments: list[dict[str, Any]],
    high_threshold: float = 0.85,
    low_threshold: float = 0.60,
    domain_code: str = "general",
    source_lang: str = "ja",
    target_lang: str = "vi",
    use_system1: bool | None = None,
    batch_size: int = 16,
) -> dict[str, Any]:
    """Classify translated segments into confidence buckets using batched System-1 QE."""
    from infitrans.config import settings
    from infitrans.engine.system1 import system1_engine

    should_use_sys1 = (
        use_system1
        if use_system1 is not None
        else system1_engine.is_calibrated_model_active()
    )
    weight = max(0.0, min(1.0, float(getattr(settings, "SYSTEM1_WEIGHT", 0.6))))

    surface_info = tuple(
        _surface_signals(
            seg,
            domain_code=domain_code,
            source_lang=source_lang,
            target_lang=target_lang,
        )
        if seg.get("translated_text", "").strip()
        else (0.0, True, "", "")
        for seg in segments
    )
    batch_candidates = [
        (idx, src_c, tgt_c)
        for idx, (seg, (_, hard_cap, src_c, tgt_c)) in enumerate(
            zip(segments, surface_info)
        )
        if should_use_sys1
        and seg.get("translated_text", "").strip()
        and not seg.get("cache_hit")
        and not hard_cap
    ]

    batch_qe: dict[int, dict[str, Any]] = {}
    if batch_candidates:
        try:
            batch_qe = system1_engine.evaluate_translation_batch(
                batch_candidates,
                domain_code=domain_code,
                source_lang=source_lang,
                batch_size=batch_size,
            )
        except Exception:
            batch_qe = {}

    scored_outcomes = tuple(
        (0.0, {})
        if not seg.get("translated_text", "").strip()
        else _blend_confidence(
            surface_info[idx][0],
            surface_info[idx][1],
            batch_qe.get(idx),
            weight,
        )
        for idx, seg in enumerate(segments)
    )

    for seg, (conf, meta) in zip(segments, scored_outcomes):
        seg.update({**meta, "confidence": conf})

    high = [seg for seg in segments if seg["confidence"] >= high_threshold]
    low = [seg for seg in segments if seg["confidence"] < low_threshold]
    medium = [
        seg
        for seg in segments
        if low_threshold <= seg["confidence"] < high_threshold
    ]
    total = len(segments)
    total_confidence = sum(seg["confidence"] for seg in segments)

    return {
        "high": high,
        "medium": medium,
        "low": low,
        "stats": {
            "total": total,
            "high_count": len(high),
            "medium_count": len(medium),
            "low_count": len(low),
            "high_pct": (len(high) / max(total, 1)) * 100,
            "avg_confidence": total_confidence / max(total, 1),
        },
    }
