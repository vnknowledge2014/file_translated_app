"""Model capability profiles and bounded token estimators for Gemma-4 & multi-tier LLMs.

Provides deterministic decoding parameters, JSON output formatting strategy,
batch sizing, concurrency limits, and output-token budgets tuned per model tier:

- ``cloud_large``  (:cloud / >=30B / frontier API models):
    ``json_format=None``, ``think=False``, ``max_concurrent=4``,
    ``batch_units=24``, ``batch_max_chars=4800``, ``crop_batch_size=10``.
- ``local_mid``    (12B-27B local models):
    ``json_format="json"``, ``think=False``, ``max_concurrent=1``,
    ``batch_units=14``, ``batch_max_chars=2400``, ``crop_batch_size=6``.
- ``local_compact`` (<=8B / e4b / e2b / compact local models):
    ``json_format="json"``, ``think=False``, ``max_concurrent=1``,
    ``batch_units=8``, ``batch_max_chars=1200``, ``crop_batch_size=1``.

Zero external dependencies — pure Python standard library.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

TIER_CLOUD_LARGE = "cloud_large"
TIER_LOCAL_MID = "local_mid"
TIER_LOCAL_COMPACT = "local_compact"

_CLOUD_HOSTED_PREFIXES = (
    "openai/",
    "anthropic/",
    "google/",
    "openrouter/",
    "gpt-",
    "o1",
    "o3",
    "o4",
    "claude-",
    "gemini-",
)

_PARAM_BILLIONS_RE = re.compile(
    r"(?:^|[:\-_/])e?(\d+(?:\.\d+)?)b(?=$|[:\-_/])",
    re.IGNORECASE,
)
_PARAM_MILLIONS_RE = re.compile(
    r"(?:^|[:\-_/])(\d+(?:\.\d+)?)m(?=$|[:\-_/])",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ModelProfile:
    """Immutable runtime capability profile for a resolved LLM model."""

    model: str
    tier: str
    is_cloud: bool
    temperature: float
    top_k: int
    top_p: float
    repeat_penalty: float
    think: bool
    json_format: str | None
    max_concurrent: int
    batch_units: int
    batch_max_chars: int
    crop_batch_size: int
    attach_page_image_born_digital: bool
    prompt_profile: str


def _detect_is_cloud(model_lower: str) -> bool:
    """Return True when the model identifier targets a hosted/cloud endpoint."""
    if not model_lower:
        return False
    if model_lower.endswith(":cloud") or "-cloud" in model_lower or ":cloud-" in model_lower:
        return True
    if any(model_lower.startswith(prefix) for prefix in _CLOUD_HOSTED_PREFIXES):
        return True
    return False


def _extract_param_billions(model_lower: str) -> float | None:
    """Extract primary parameter scale in billions from an Ollama/API model tag.

    Examples:
        - ``gemma4:31b-cloud`` -> ``31.0``
        - ``gemma4:26b-a4b``   -> ``26.0``
        - ``gemma4:12b``       -> ``12.0``
        - ``gemma4:e4b``       -> ``4.0``
        - ``gemma4-tuned:e4b`` -> ``4.0``
        - ``gemma4:e2b``       -> ``2.0``
        - ``laya:322m``        -> ``0.322``
    """
    if not model_lower:
        return None
    m_b = _PARAM_BILLIONS_RE.search(model_lower)
    if m_b:
        try:
            return float(m_b.group(1))
        except ValueError:
            return None
    m_m = _PARAM_MILLIONS_RE.search(model_lower)
    if m_m:
        try:
            return float(m_m.group(1)) / 1000.0
        except ValueError:
            return None
    return None


def resolve_model_profile(model_name: str, *, is_vision: bool = False) -> ModelProfile:
    """Resolve a deterministic ``ModelProfile`` for any local or cloud model name.

    Args:
        model_name: Model identifier (e.g. ``"gemma4:31b-cloud"``, ``"gemma4:e4b"``,
            ``"gemma4:12b"``, ``"gemma4-tuned:e4b"``).
        is_vision: Whether the call targets a structured visual/PDF translation lane.

    Returns:
        Frozen ``ModelProfile`` configured with empirically verified defaults.
    """
    clean_model = (model_name or "").strip()
    lower = clean_model.lower()

    is_cloud = _detect_is_cloud(lower)
    param_b = _extract_param_billions(lower)

    # Structured unit translation (including vision=True born-digital/raster units)
    # uses the role-grouped compact prompt; HTML regenerate explicitly requests "full".
    _ = is_vision
    prompt_profile = "compact"

    if is_cloud or (param_b is not None and param_b >= 30.0):
        return ModelProfile(
            model=clean_model,
            tier=TIER_CLOUD_LARGE,
            is_cloud=is_cloud,
            temperature=0.1,
            top_k=20,
            top_p=0.7,
            repeat_penalty=1.05,
            think=False,
            json_format=None,
            max_concurrent=4,
            batch_units=24,
            batch_max_chars=4800,
            crop_batch_size=10,
            attach_page_image_born_digital=False,
            prompt_profile=prompt_profile,
        )

    if param_b is not None and 12.0 <= param_b < 30.0:
        return ModelProfile(
            model=clean_model,
            tier=TIER_LOCAL_MID,
            is_cloud=False,
            temperature=0.1,
            top_k=20,
            top_p=0.7,
            repeat_penalty=1.05,
            think=False,
            json_format="json",
            max_concurrent=1,
            batch_units=14,
            batch_max_chars=2400,
            crop_batch_size=6,
            attach_page_image_born_digital=False,
            prompt_profile=prompt_profile,
        )

    # <=8B / e4b / e2b / gemma4-tuned:e4b / unknown compact local model
    return ModelProfile(
        model=clean_model,
        tier=TIER_LOCAL_COMPACT,
        is_cloud=False,
        temperature=0.1,
        top_k=20,
        top_p=0.7,
        repeat_penalty=1.05,
        think=False,
        json_format="json",
        max_concurrent=1,
        batch_units=8,
        batch_max_chars=1200,
        crop_batch_size=1,
        attach_page_image_born_digital=False,
        prompt_profile=prompt_profile,
    )


_TIER_NUM_PREDICT_BOUNDS: dict[str, tuple[int, int]] = {
    TIER_CLOUD_LARGE: (512, 8192),
    TIER_LOCAL_MID: (384, 4096),
    TIER_LOCAL_COMPACT: (256, 2048),
}


def estimate_num_predict(
    unit_count: int,
    total_src_chars: int,
    *,
    tier: str,
) -> int:
    """Estimate a safe, bounded ``num_predict`` output token cap for a JSON batch.

    Prevents runaway generation on compact local models while leaving generous
    headroom for JSON wrapper boilerplate and CJK -> Latin/Vietnamese expansion.

    Args:
        unit_count: Number of units in the batch.
        total_src_chars: Total source character count across the batch.
        tier: Model tier (``"cloud_large"``, ``"local_mid"``, or ``"local_compact"``).

    Returns:
        Bounded integer token cap suitable for Ollama ``options.num_predict``.
    """
    n_units = max(1, int(unit_count or 0))
    n_chars = max(0, int(total_src_chars or 0))

    min_tok, max_tok = _TIER_NUM_PREDICT_BOUNDS.get(
        (tier or "").strip().lower(),
        _TIER_NUM_PREDICT_BOUNDS[TIER_LOCAL_COMPACT],
    )

    # Base JSON envelope (~96 tok) + per-item wrapper (~18 tok/unit)
    # + translated text budget (~1.4 tok/src char covers CJK -> Vietnamese/Latin).
    estimated = 96 + (n_units * 18) + int(n_chars * 1.4)
    return max(min_tok, min(max_tok, estimated))


__all__ = [
    "TIER_CLOUD_LARGE",
    "TIER_LOCAL_MID",
    "TIER_LOCAL_COMPACT",
    "ModelProfile",
    "resolve_model_profile",
    "estimate_num_predict",
]
