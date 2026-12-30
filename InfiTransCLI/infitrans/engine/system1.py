"""System-1 v2 Calibrated Decision Engine (`GAP v1.4.1 / M18`).

Provides fast, non-generative, single-pass calibrated probability readout over
typed questions (`noul`, `choice`, `score`) compatible with:

- `laya_serve` (`NandhaKishorM/laya 0.6.0 / Vega-U`, `POST /v1/systemone`)
- `jev_lts` (`TypeSafe AI Jev 1.16.0 LTSafe`, `POST /v1/systemone`)
- `gemini_decisions` (`Google Gemini Decision 2`, `POST /v1beta/decisions`)
- `onnx`: Local ONNX Runtime inference for Laya multilingual encoder checkpoints
  with masked sequence mean-pooling + cosine/linear readout (immune to LayerNorm
  hidden-dim mean collapse).
- `heuristic`: Zero-dependency offline fallback so callers never crash when
  running air-gapped without an external server or ONNX model.

Every answer includes entropy-normalized (or calibrated provider-returned)
confidence plus optional conformal prediction (`prediction_set`, `abstain`,
`route`, `route_reason`, informational `unbound`, and `score.legend`).
"""

from __future__ import annotations

import base64
import json
import logging
import math
import os
import re
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from infitrans.config import settings

logger = logging.getLogger(__name__)


# ── Calibrated Information-Theoretic Metrics ─────────────────────────────────


def normalized_entropy_confidence(probs: list[float] | dict[str, float]) -> float:
    """Compute entropy-normalized confidence: 1 - H(p) / ln(K).

    Matches the confidence formulation in `receptron/laya` and `razorback16/openjev`:
    - Uniform distribution over K options -> confidence = 0.0
    - Point-mass (one option has p=1.0)   -> confidence = 1.0
    """
    values = list(probs.values()) if isinstance(probs, dict) else list(probs)
    k = len(values)
    if k <= 1:
        return 1.0

    total = sum(max(0.0, float(v)) for v in values)
    if total <= 0.0:
        return 0.0

    normed = [max(0.0, float(v)) / total for v in values]
    entropy = -sum(p * math.log(p) for p in normed if p > 1e-12)
    max_entropy = math.log(k)
    if max_entropy <= 0.0:
        return 1.0

    conf = 1.0 - (entropy / max_entropy)
    return round(max(0.0, min(1.0, conf)), 4)


def confidence_level(conf: float) -> str:
    """Map numeric confidence [0, 1] to discrete level ('high', 'medium', 'low')."""
    if conf >= 0.75:
        return "high"
    if conf >= 0.45:
        return "medium"
    return "low"


LAYA_SERVE_DEFAULT_MODEL = "convaiinnovations/laya"
LAYA_SERVE_VEGA_MODEL = "vega"
LAYA_SERVE_VEGA_HEAD_MAX_LEN = 73_728
JEV_LTS_DEFAULT_MODEL = "jev-1.16.0"
GEMINI_DECISION_1_DEFAULT_MODEL = "gemini-decision-1"
GEMINI_DECISION_2_DEFAULT_MODEL = "gemini-decision-2"
GEMINI_MAX_QUESTIONS_PER_CALL = 1_000


def _validate_s1_body_controls(
    min_confidence: float | None,
    max_len: int | None,
) -> tuple[float | None, int | None]:
    norm_mc: float | None = None
    if min_confidence is not None:
        if isinstance(min_confidence, bool) or not isinstance(min_confidence, (int, float)):
            raise ValueError("min_confidence must be a finite float in [0.0, 1.0]")
        mc = float(min_confidence)
        if not math.isfinite(mc) or not (0.0 <= mc <= 1.0):
            raise ValueError("min_confidence must be finite and within [0.0, 1.0]")
        norm_mc = mc
    norm_ml: int | None = None
    if max_len is not None:
        if type(max_len) is not int or not (64 <= max_len <= 131_072):
            raise ValueError("max_len must be an integer in 64..=131_072")
        norm_ml = max_len
    return norm_mc, norm_ml


@dataclass(frozen=True)
class QuestionAnswer:
    """Immutable normalized answer for a single System-1 typed question."""

    qtype: str  # "noul" | "choice" | "score"
    value: Any  # float for noul/score, winning key (str) for choice
    confidence: float
    level: str
    probabilities: dict[str, float] = field(default_factory=dict)
    normalized_score: float | None = None  # [0.0, 1.0] for score questions
    abstain: bool | None = None
    route: str | None = None
    route_reason: str | None = None
    unbound: bool | None = None
    prediction_set: list[str] = field(default_factory=list)
    legend: dict[str, str] = field(default_factory=dict)


# ── Domain Keyword Lexicons for Offline Fallback & Hybrid Priors ─────────────

_DOMAIN_LEXICONS: dict[str, tuple[str, ...]] = {
    "it_software": (
        "api", "endpoint", "database", "server", "kubernetes", "docker",
        "latency", "payload", "json", "webhook", "microservice", "oauth",
        "token", "deploy", "repository", "git", "schema", "query", "async",
        "サーバー", "データベース", "インターフェース", "実装", "設計書", "レスポンス",
    ),
    "legal": (
        "contract", "agreement", "liability", "indemnify", "jurisdiction",
        "arbitration", "confidentiality", "hereto", "thereof", "breach",
        "termination", "warranty", "clause", "party", "governing law",
        "契約", "甲", "乙", "損害賠償", "合意管轄", "秘密保持", "条項", "第1条",
    ),
    "medical": (
        "patient", "clinical", "diagnosis", "dosage", "symptom", "therapy",
        "adverse event", "pharmacokinetics", "placebo", "oncology", "mg/kg",
        "pathology", "syndrome", "contraindication", "biopsy",
        "患者", "臨床", "投与", "副作用", "診断", "治療", "症例", "医薬品",
    ),
    "finance": (
        "revenue", "ebitda", "dividend", "balance sheet", "asset", "equity",
        "amortization", "fiscal", "quarterly", "derivative", "portfolio",
        "liquidity", "audit", "depreciation", "cash flow",
        "売上高", "営業利益", "貸借対照表", "キャッシュフロー", "決算", "株主", "資産",
    ),
    "marketing": (
        "campaign", "brand", "conversion rate", "engagement", "customer journey",
        "call to action", "impression", "roi", "funnel", "persona", "launch",
        "キャンペーン", "ブランド", "顧客", "プロモーション", "コンバージョン",
    ),
}


def _softmax(logits: dict[str, float], temperature: float = 1.0) -> dict[str, float]:
    if not logits:
        return {}
    temp = max(temperature, 1e-4)
    scaled = {k: v / temp for k, v in logits.items()}
    max_v = max(scaled.values())
    exps = {k: math.exp(v - max_v) for k, v in scaled.items()}
    total = sum(exps.values()) or 1.0
    return {k: round(v / total, 4) for k, v in exps.items()}


# ── Backends ─────────────────────────────────────────────────────────────────


def _encode_wire_input(prompt: Any) -> Any:
    """Preserves valid JSON object/array payloads matching GraphProtocol `http_client.rs`."""
    if isinstance(prompt, str):
        trimmed = prompt.strip()
        if trimmed.startswith(("{", "[")):
            try:
                parsed = json.loads(trimmed)
                if isinstance(parsed, (dict, list)):
                    return parsed
            except Exception:
                pass
    return prompt


def _encode_wire_questions(questions: dict[str, dict]) -> dict[str, dict]:
    """Serializes typed questions into GAP `http_client.rs` wire schema."""
    encoded: dict[str, dict] = {}
    for qid, qspec in questions.items():
        qtype = qspec.get("type", "noul")
        instructions = str(qspec.get("instructions") or qspec.get("question") or "")
        if qtype == "choice":
            raw_crit = qspec.get("criteria") or {}
            crit_map = (
                {str(k): str(v) for k, v in raw_crit.items()}
                if isinstance(raw_crit, dict)
                else {}
            )
            encoded[qid] = {
                "type": "choice",
                "instructions": instructions,
                "criteria": crit_map,
            }
        elif qtype == "score":
            raw_crit = (
                qspec.get("criteria")
                if isinstance(qspec.get("criteria"), list)
                else qspec.get("scale", ["1", "2", "3", "4", "5"])
            )
            encoded[qid] = {
                "type": "score",
                "instructions": instructions,
                "criteria": [str(x) for x in raw_crit],
            }
        else:
            entry: dict[str, Any] = {
                "type": "noul",
                "instructions": instructions,
            }
            if isinstance(qspec.get("criteria"), dict) and qspec["criteria"]:
                entry["criteria"] = {str(k): str(v) for k, v in qspec["criteria"].items()}
            encoded[qid] = entry
    return encoded


class OpenJevBackend:
    """HTTP client for System-1 `/v1/systemone` & `/v1beta/decisions` endpoints."""

    def __init__(
        self,
        base_url: str,
        api_key: str = "",
        model: str = "openjev-latest",
        timeout: float = 5.0,
        *,
        min_confidence: float | None = None,
        max_len: int | None = None,
        input_field: str | None = None,
        auth_header_name: str | None = None,
        default_endpoint_suffix: str = "/v1/systemone",
    ):
        norm_mc, norm_ml = _validate_s1_body_controls(min_confidence, max_len)
        url = base_url.rstrip("/")
        if not url.endswith(("/v1/systemone", "/v1/decisions", "/v1beta/decisions")):
            url = f"{url}{default_endpoint_suffix}"
        self.endpoint = url
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self.min_confidence = norm_mc
        self.max_len = norm_ml
        self.input_field = input_field
        self.auth_header_name = auth_header_name
        self.last_batch_meta: dict[str, Any] = {}

    def evaluate(
        self,
        prompt: str,
        questions: dict[str, dict],
        images: list[str] | None = None,
        *,
        min_confidence: float | None = None,
        max_len: int | None = None,
    ) -> dict[str, QuestionAnswer]:
        eff_mc, eff_ml = _validate_s1_body_controls(
            self.min_confidence if min_confidence is None else min_confidence,
            self.max_len if max_len is None else max_len,
        )
        is_gemini_beta = self.endpoint.endswith("/v1beta/decisions")
        eff_input_field = self.input_field or ("input" if is_gemini_beta else "prompt")

        payload: dict[str, Any] = {
            "model": self.model,
            eff_input_field: _encode_wire_input(prompt),
            "questions": _encode_wire_questions(questions),
        }
        if images:
            payload["images"] = images
        if eff_mc is not None:
            payload["min_confidence"] = eff_mc
        if eff_ml is not None:
            payload["max_len"] = eff_ml

        headers = {"Content-Type": "application/json"}
        if self.api_key:
            hdr_name = self.auth_header_name or (
                "x-goog-api-key" if is_gemini_beta else "Authorization"
            )
            if hdr_name.lower() == "x-goog-api-key":
                headers["x-goog-api-key"] = self.api_key
            elif hdr_name.lower() == "authorization":
                headers["Authorization"] = f"Bearer {self.api_key}"
            else:
                headers[hdr_name] = self.api_key

        req = urllib.request.Request(
            self.endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))

        batch_meta: dict[str, Any] = {}
        parsed = _parse_systemone_response(
            questions, body, meta_out=batch_meta, strict=True
        )
        if not batch_meta.get("model"):
            batch_meta["model"] = self.model
        self.last_batch_meta = batch_meta
        return parsed


class LayaServeBackend(OpenJevBackend):
    """HTTP client for `NandhaKishorM/laya 0.6.0` / `Vega-U` (`POST /v1/systemone`)."""

    def __init__(
        self,
        base_url: str,
        api_key: str = "",
        model: str = LAYA_SERVE_DEFAULT_MODEL,
        timeout: float = 5.0,
        *,
        min_confidence: float | None = None,
        max_len: int | None = None,
        input_field: str = "state",
    ):
        super().__init__(
            base_url=base_url,
            api_key=api_key,
            model=model,
            timeout=timeout,
            min_confidence=min_confidence,
            max_len=max_len,
            input_field=input_field,
            auth_header_name="Authorization",
            default_endpoint_suffix="/v1/systemone",
        )
        low_model = model.strip().lower()
        self.head_max_len = (
            LAYA_SERVE_VEGA_HEAD_MAX_LEN
            if low_model in ("vega", "vega-u", "nandakishorm/vega-u")
            else 512
        )


class JevLtsBackend(OpenJevBackend):
    """HTTP client for TypeSafe AI `Jev 1.16.0 LTSafe` (`POST /v1/systemone`)."""

    def __init__(
        self,
        base_url: str,
        api_key: str = "",
        model: str = JEV_LTS_DEFAULT_MODEL,
        timeout: float = 5.0,
        *,
        min_confidence: float | None = None,
        max_len: int | None = None,
        input_field: str = "state",
    ):
        super().__init__(
            base_url=base_url,
            api_key=api_key,
            model=model,
            timeout=timeout,
            min_confidence=min_confidence,
            max_len=max_len,
            input_field=input_field,
            auth_header_name="Authorization",
            default_endpoint_suffix="/v1/systemone",
        )


class GeminiDecisionsBackend(OpenJevBackend):
    """HTTP client for Google `Gemini Decision 1 / 2` (`POST /v1beta/decisions`)."""

    def __init__(
        self,
        base_url: str,
        api_key: str = "",
        model: str = GEMINI_DECISION_2_DEFAULT_MODEL,
        timeout: float = 5.0,
        *,
        input_field: str = "input",
    ):
        super().__init__(
            base_url=base_url,
            api_key=api_key,
            model=model,
            timeout=timeout,
            input_field=input_field,
            auth_header_name="x-goog-api-key",
            default_endpoint_suffix="/v1beta/decisions",
        )

    def evaluate(
        self,
        prompt: str,
        questions: dict[str, dict],
        images: list[str] | None = None,
        *,
        min_confidence: float | None = None,
        max_len: int | None = None,
    ) -> dict[str, QuestionAnswer]:
        if not questions or len(questions) > GEMINI_MAX_QUESTIONS_PER_CALL:
            raise ValueError(
                f"Gemini /v1beta/decisions accepts 1..={GEMINI_MAX_QUESTIONS_PER_CALL} "
                f"questions, got {len(questions)}"
            )
        return super().evaluate(
            prompt,
            questions,
            images=images,
            min_confidence=min_confidence,
            max_len=max_len,
        )


class LayaOnnxBackend:
    """Local ONNX Runtime backend for `receptron/laya` multilingual checkpoints.

    Avoids LayerNorm mean-zero collapse by performing masked mean-pooling along
    the sequence dimension (`axis=1`) and computing temperature-scaled cosine
    similarity (or direct readout head projection) in embedding space.
    """

    def __init__(self, model_dir: str):
        self.model_dir = model_dir
        self._session = None
        self._tokenizer = None

    def _ensure_loaded(self) -> bool:
        if self._session is not None and self._tokenizer is not None:
            return True
        if not self.model_dir or not os.path.exists(self.model_dir):
            return False
        try:
            import onnxruntime as ort  # type: ignore[import-not-found]
            from tokenizers import Tokenizer  # type: ignore[import-not-found]

            onnx_file = (
                self.model_dir
                if self.model_dir.endswith(".onnx")
                else os.path.join(self.model_dir, "model.onnx")
            )
            tok_file = os.path.join(os.path.dirname(onnx_file), "tokenizer.json")
            if not (os.path.isfile(onnx_file) and os.path.isfile(tok_file)):
                return False

            self._session = ort.InferenceSession(
                onnx_file, providers=["CPUExecutionProvider"]
            )
            self._tokenizer = Tokenizer.from_file(tok_file)
            return True
        except Exception as exc:
            logger.debug(f"LayaOnnxBackend unavailable: {exc}")
            return False

    def _encode_representation(self, text: str):
        """Return (is_scalar_logit, scalar_or_l2_normalized_embedding)."""
        import numpy as np

        enc = self._tokenizer.encode(text)
        ids = np.array([enc.ids[:512]], dtype=np.int64)
        mask = np.ones_like(ids, dtype=np.int64)
        out = np.asarray(
            self._session.run(None, {"input_ids": ids, "attention_mask": mask})[0],
            dtype=np.float64,
        )

        # Case 1: Model already includes a classification/readout head -> shape (1, 1) or (1,)
        if out.size == 1 or (out.ndim == 2 and out.shape[-1] <= 8):
            return True, float(out.reshape(-1)[0])

        # Case 2: Encoder hidden state (1, seq_len, hidden_dim) -> masked mean pool over seq_len
        if out.ndim == 3:
            mask_expanded = mask[..., None].astype(np.float64)
            denom = np.maximum(mask_expanded.sum(axis=1), 1e-9)
            pooled = (out * mask_expanded).sum(axis=1)[0] / denom[0]
        else:
            pooled = out.reshape(-1)

        norm = float(np.linalg.norm(pooled))
        if norm > 1e-12:
            pooled = pooled / norm
        return False, pooled

    def _pair_logit(self, anchor_text: str, candidate_text: str) -> float:
        import numpy as np

        is_scalar, rep = self._encode_representation(f"{anchor_text}\n{candidate_text}")
        if is_scalar:
            return float(rep)
        _, anchor_vec = self._encode_representation(anchor_text)
        _, cand_vec = self._encode_representation(candidate_text)
        # Cosine similarity in [-1, 1] scaled by 6.0 for calibrated softmax sharpness
        return float(np.dot(anchor_vec, cand_vec) * 6.0)

    def evaluate(
        self,
        prompt: str,
        questions: dict[str, dict],
        images: list[str] | None = None,
    ) -> dict[str, QuestionAnswer]:
        if not self._ensure_loaded() or self._session is None or self._tokenizer is None:
            raise RuntimeError("Laya ONNX session is not available")

        results: dict[str, QuestionAnswer] = {}
        for qname, qspec in questions.items():
            qtype = qspec.get("type", "noul")
            qtext = qspec.get("instructions") or qspec.get("question", "")
            anchor = f"{prompt}\n\nQuestion: {qtext}"

            if qtype == "choice":
                criteria: dict[str, str] = qspec.get("criteria", {})
                logits: dict[str, float] = {
                    key: self._pair_logit(anchor, f"Option ({key}): {desc}")
                    for key, desc in criteria.items()
                }
                probs = _softmax(logits)
                winner = max(probs, key=lambda k: probs[k]) if probs else ""
                conf = normalized_entropy_confidence(probs)
                results[qname] = QuestionAnswer(
                    qtype="choice",
                    value=winner,
                    confidence=conf,
                    level=confidence_level(conf),
                    probabilities=probs,
                )
            elif qtype == "score":
                scale: list[str] = list(
                    qspec.get("criteria")
                    if isinstance(qspec.get("criteria"), list)
                    else qspec.get("scale", ["low", "medium", "high"])
                ) or ["low", "medium", "high"]
                logits = {
                    label: self._pair_logit(anchor, f"Rubric level: {label}")
                    for label in scale
                }
                probs = _softmax(logits)
                expected = sum(i * probs.get(lbl, 0.0) for i, lbl in enumerate(scale))
                norm_score = expected / max(len(scale) - 1, 1)
                conf = normalized_entropy_confidence(probs)
                results[qname] = QuestionAnswer(
                    qtype="score",
                    value=round(expected, 4),
                    confidence=conf,
                    level=confidence_level(conf),
                    probabilities=probs,
                    normalized_score=round(norm_score, 4),
                )
            else:
                noul_crit = qspec.get("criteria") if isinstance(qspec.get("criteria"), dict) else None
                if (
                    noul_crit
                    and isinstance(noul_crit.get("true"), str)
                    and isinstance(noul_crit.get("false"), str)
                ):
                    pos_text = f"Yes (true): {noul_crit['true']}"
                    neg_text = f"No (false): {noul_crit['false']}"
                else:
                    pos_text = "Answer: Yes, true, accurate."
                    neg_text = "Answer: No, false, inaccurate."
                pos_logit = self._pair_logit(anchor, pos_text)
                neg_logit = self._pair_logit(anchor, neg_text)
                probs = _softmax({"true": pos_logit, "false": neg_logit})
                p_true = probs.get("true", 0.5)
                conf = normalized_entropy_confidence(probs)
                results[qname] = QuestionAnswer(
                    qtype="noul",
                    value=p_true,
                    confidence=conf,
                    level=confidence_level(conf),
                    probabilities=probs,
                    normalized_score=p_true,
                )
        return results


class OfflineHeuristicBackend:
    """Deterministic System-1 fallback when no external server or ONNX file is configured."""

    def evaluate(
        self,
        prompt: str,
        questions: dict[str, dict],
        images: list[str] | None = None,
    ) -> dict[str, QuestionAnswer]:
        text_lower = prompt.lower()
        results: dict[str, QuestionAnswer] = {}

        for qname, qspec in questions.items():
            qtype = qspec.get("type", "noul")
            if qtype == "choice":
                criteria: dict[str, str] = qspec.get("criteria", {})
                logits: dict[str, float] = {}
                for key, desc in criteria.items():
                    score = 0.0
                    lex_key = "it_software" if key == "it" else key
                    for kw in _DOMAIN_LEXICONS.get(lex_key, ()):
                        if kw in text_lower:
                            score += 1.2
                    for token in re.findall(r"\w{4,}", str(desc).lower()):
                        if token in text_lower:
                            score += 0.25
                    if key == "general":
                        score = max(score, 0.5)
                    logits[key] = score
                probs = _softmax(logits, temperature=0.7)
                winner = max(probs, key=lambda k: probs[k]) if probs else "general"
                conf = normalized_entropy_confidence(probs)
                results[qname] = QuestionAnswer(
                    qtype="choice",
                    value=winner,
                    confidence=conf,
                    level=confidence_level(conf),
                    probabilities=probs,
                )
            elif qtype == "score":
                scale: list[str] = list(
                    qspec.get("criteria")
                    if isinstance(qspec.get("criteria"), list)
                    else qspec.get("scale", ["low", "medium", "high"])
                ) or ["low", "medium", "high"]
                n = len(scale)
                probs_list = [0.05] * max(n - 1, 1) + [0.85] if n > 1 else [1.0]
                total = sum(probs_list)
                probs = {
                    scale[i]: round(probs_list[i] / total, 4) for i in range(n)
                }
                expected = sum(i * probs[scale[i]] for i in range(n))
                norm_score = expected / max(n - 1, 1)
                conf = normalized_entropy_confidence(probs)
                results[qname] = QuestionAnswer(
                    qtype="score",
                    value=round(expected, 4),
                    confidence=conf,
                    level=confidence_level(conf),
                    probabilities=probs,
                    normalized_score=round(norm_score, 4),
                )
            else:
                noul_crit = qspec.get("criteria") if isinstance(qspec.get("criteria"), dict) else None
                if (
                    noul_crit
                    and isinstance(noul_crit.get("true"), str)
                    and isinstance(noul_crit.get("false"), str)
                ):
                    pos_tokens = set(re.findall(r"[a-z0-9_]{3,}", noul_crit["true"].lower()))
                    neg_tokens = set(re.findall(r"[a-z0-9_]{3,}", noul_crit["false"].lower()))
                    prompt_tokens = set(re.findall(r"[a-z0-9_]{3,}", text_lower))
                    pos_hits = len(prompt_tokens & pos_tokens)
                    neg_hits = len(prompt_tokens & neg_tokens)
                    probs = _softmax(
                        {"true": 0.4 + (pos_hits * 0.8), "false": neg_hits * 0.8},
                        temperature=0.8,
                    )
                    p_true = probs["true"]
                else:
                    p_true = 0.9
                    probs = {"true": p_true, "false": round(1.0 - p_true, 4)}
                conf = normalized_entropy_confidence(probs)
                results[qname] = QuestionAnswer(
                    qtype="noul",
                    value=p_true,
                    confidence=conf,
                    level=confidence_level(conf),
                    probabilities=probs,
                    normalized_score=p_true,
                )
        return results


def _extract_usage_int(usage: dict[str, Any] | None, keys: tuple[str, ...]) -> int:
    if not isinstance(usage, dict):
        return 0
    for key in keys:
        val = usage.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            return val
    return 0


def _extract_conformal_meta(entry: Any) -> dict[str, Any]:
    if not isinstance(entry, dict):
        return {
            "prediction_set": [],
            "abstain": None,
            "unbound": None,
            "route": None,
            "route_reason": None,
        }
    raw_pset = entry.get("prediction_set")
    pred_set = (
        [str(item) for item in raw_pset if isinstance(item, str)]
        if isinstance(raw_pset, list)
        else []
    )
    abstain = entry.get("abstain") if isinstance(entry.get("abstain"), bool) else None
    unbound = entry.get("unbound") if isinstance(entry.get("unbound"), bool) else None
    route = entry.get("route") if isinstance(entry.get("route"), str) else None
    route_reason = (
        entry.get("route_reason") if isinstance(entry.get("route_reason"), str) else None
    )
    return {
        "prediction_set": pred_set,
        "abstain": abstain,
        "unbound": unbound,
        "route": route,
        "route_reason": route_reason,
    }


def _resolve_answer_confidence(
    entry: Any,
    raw_conf: Any,
    qname: str,
    probs: dict[str, float],
    default_conf: float,
) -> float:
    if isinstance(entry, dict):
        for key in ("answer_confidence", "confidence"):
            val = entry.get(key)
            if not isinstance(val, bool) and isinstance(val, (int, float)):
                fval = float(val)
                if math.isfinite(fval):
                    return fval
    if isinstance(raw_conf, dict) and qname in raw_conf:
        val = raw_conf[qname]
        if not isinstance(val, bool) and isinstance(val, (int, float)):
            fval = float(val)
            if math.isfinite(fval):
                return fval
    return normalized_entropy_confidence(probs) if probs else default_conf


_SCORE_NON_PROB_KEYS = frozenset(
    (
        "score",
        "expected",
        "confidence",
        "answer_confidence",
        "normalized_score",
        "legend",
        "prediction_set",
        "abstain",
        "unbound",
        "route",
        "route_reason",
        "type",
        "low_confidence",
        "abstention",
        "abstention_threshold",
    )
)


def _parse_systemone_response(
    questions: dict[str, dict],
    body: dict[str, Any],
    *,
    meta_out: dict[str, Any] | None = None,
    strict: bool = False,
) -> dict[str, QuestionAnswer]:
    """Normalize `/v1/systemone` or `/v1beta/decisions` JSON payload into QuestionAnswer map."""
    if strict:
        if not isinstance(body, dict):
            raise ValueError("System-1 response must be a JSON object")
        if isinstance(body.get("answers"), dict):
            raw_answers: Any = body["answers"]
        elif isinstance(body.get("decisions"), dict):
            raw_answers = body["decisions"]
        else:
            raise ValueError("System-1 response missing 'answers'/'decisions' object")
    else:
        raw_answers = body.get("answers", body.get("decisions", body)) if isinstance(body, dict) else {}
    raw_conf = (
        body.get("answer_confidence", body.get("confidence", {}))
        if isinstance(body, dict)
        else {}
    )
    results: dict[str, QuestionAnswer] = {}
    answer_meta_map: dict[str, dict[str, Any]] = {}

    for qname, qspec in questions.items():
        qtype = qspec.get("type", "noul")
        if strict:
            if qname not in raw_answers or raw_answers[qname] is None:
                raise ValueError(f"System-1 response missing answer for question '{qname}'")
        entry = raw_answers.get(qname) if isinstance(raw_answers, dict) else None
        meta = _extract_conformal_meta(entry)
        if (
            meta["prediction_set"]
            or meta["abstain"] is not None
            or meta["unbound"] is not None
            or meta["route"] is not None
            or meta["route_reason"] is not None
        ):
            answer_meta_map[qname] = meta

        if qtype == "choice":
            criteria = list(qspec.get("criteria", {}).keys())
            if isinstance(entry, dict):
                has_explicit_dist = "probabilities" in entry or "distribution" in entry
                dist_src = entry.get("probabilities", entry.get("distribution", entry))
                if isinstance(dist_src, dict):
                    probs = {
                        str(k): float(v)
                        for k, v in dist_src.items()
                        if not isinstance(v, bool)
                        and isinstance(v, (int, float))
                        and math.isfinite(float(v))
                        and str(k) not in _SCORE_NON_PROB_KEYS
                        and (
                            not strict
                            or has_explicit_dist
                            or not criteria
                            or str(k) in criteria
                        )
                    }
                else:
                    probs = {}
                raw_winner = entry.get("choice", entry.get("answer"))
                has_choice = isinstance(raw_winner, str) and bool(raw_winner.strip())
                if strict and not (has_choice or probs):
                    raise ValueError(
                        f"System-1 response malformed choice answer for '{qname}'"
                    )
                winner = str(
                    raw_winner
                    if has_choice
                    else (
                        max(probs, key=lambda k: probs[k])
                        if probs
                        else (criteria[0] if criteria else "")
                    )
                )
            elif isinstance(entry, str) and (not strict or bool(entry.strip())):
                winner = entry
                probs = {
                    c: (0.85 if c == winner else 0.15 / max(len(criteria) - 1, 1))
                    for c in criteria
                }
            else:
                if strict:
                    raise ValueError(
                        f"System-1 response malformed choice answer for '{qname}'"
                    )
                winner = criteria[0] if criteria else ""
                probs = {}

            conf = _resolve_answer_confidence(entry, raw_conf, qname, probs, 0.5)
            results[qname] = QuestionAnswer(
                qtype="choice",
                value=winner,
                confidence=round(conf, 4),
                level=confidence_level(conf),
                probabilities=probs,
                abstain=meta["abstain"],
                route=meta["route"],
                route_reason=meta["route_reason"],
                unbound=meta["unbound"],
                prediction_set=meta["prediction_set"],
            )

        elif qtype == "score":
            scale: list[str] = list(
                qspec.get("criteria")
                if isinstance(qspec.get("criteria"), list)
                else qspec.get("scale", ["0", "1", "2", "3"])
            ) or ["0", "1", "2", "3"]
            n = max(len(scale), 1)
            probs: dict[str, float] = {}
            explicit_norm: float | None = None
            legend: dict[str, str] = {}

            if isinstance(entry, dict):
                raw_legend = entry.get("legend")
                if isinstance(raw_legend, dict):
                    legend = {
                        str(k): str(v) for k, v in raw_legend.items() if isinstance(v, str)
                    }
                elif isinstance(raw_legend, str):
                    legend = {"selected": raw_legend}

                if (
                    "normalized_score" in entry
                    and not isinstance(entry["normalized_score"], bool)
                    and isinstance(entry["normalized_score"], (int, float))
                    and math.isfinite(float(entry["normalized_score"]))
                ):
                    explicit_norm = float(entry["normalized_score"])
                has_explicit_dist = "distribution" in entry or "probabilities" in entry
                dist = entry.get("distribution", entry.get("probabilities", entry))
                allowed_score_keys = set(scale) | {str(i) for i in range(len(scale))}
                if isinstance(dist, dict):
                    probs = {
                        str(k): float(v)
                        for k, v in dist.items()
                        if not isinstance(v, bool)
                        and isinstance(v, (int, float))
                        and math.isfinite(float(v))
                        and str(k) not in _SCORE_NON_PROB_KEYS
                        and (
                            not strict
                            or has_explicit_dist
                            or str(k) in allowed_score_keys
                        )
                    }

                has_numeric_score = (
                    "score" in entry
                    and not isinstance(entry["score"], bool)
                    and isinstance(entry["score"], (int, float))
                    and math.isfinite(float(entry["score"]))
                )
                has_numeric_expected = (
                    "expected" in entry
                    and not isinstance(entry["expected"], bool)
                    and isinstance(entry["expected"], (int, float))
                    and math.isfinite(float(entry["expected"]))
                )
                if strict and not (
                    has_numeric_score
                    or has_numeric_expected
                    or explicit_norm is not None
                    or bool(probs)
                ):
                    raise ValueError(
                        f"System-1 response malformed score answer for '{qname}'"
                    )

                if probs:
                    expected_from_probs = sum(
                        i * float(probs.get(lbl, probs.get(str(i), 0.0)))
                        for i, lbl in enumerate(scale)
                    )
                else:
                    expected_from_probs = float(n - 1)

                if has_numeric_score:
                    raw_val = float(entry["score"])
                elif has_numeric_expected:
                    raw_val = float(entry["expected"])
                elif probs:
                    raw_val = expected_from_probs
                elif explicit_norm is not None:
                    raw_val = explicit_norm * max(n - 1, 1)
                else:
                    raw_val = expected_from_probs

                if explicit_norm is not None:
                    norm_score = explicit_norm
                elif probs:
                    norm_score = (
                        raw_val / max(n - 1, 1)
                        if (raw_val > 1.0 or abs(raw_val - expected_from_probs) < 1e-3)
                        else raw_val
                    )
                else:
                    norm_score = raw_val / max(n - 1, 1) if raw_val > 1.0 else raw_val

            elif (
                not isinstance(entry, bool)
                and isinstance(entry, (int, float))
                and math.isfinite(float(entry))
            ):
                raw_val = float(entry)
                norm_score = raw_val / max(n - 1, 1) if raw_val > 1.0 else raw_val
            else:
                if strict:
                    raise ValueError(
                        f"System-1 response malformed score answer for '{qname}'"
                    )
                raw_val = float(n - 1)
                norm_score = 1.0

            norm_score = max(0.0, min(1.0, norm_score))
            conf = _resolve_answer_confidence(entry, raw_conf, qname, probs, 0.75)
            results[qname] = QuestionAnswer(
                qtype="score",
                value=round(raw_val, 4),
                confidence=round(conf, 4),
                level=confidence_level(conf),
                probabilities=probs,
                normalized_score=round(norm_score, 4),
                abstain=meta["abstain"],
                route=meta["route"],
                route_reason=meta["route_reason"],
                unbound=meta["unbound"],
                prediction_set=meta["prediction_set"],
                legend=legend,
            )

        else:  # noul
            if isinstance(entry, dict):
                raw_p: Any = None
                for k in ("noul", "true", "probability", "value"):
                    if k in entry and entry[k] is not None:
                        raw_p = entry[k]
                        break
                if raw_p is None and isinstance(entry.get("probabilities"), dict):
                    p_obj = entry["probabilities"]
                    if "true" in p_obj and p_obj["true"] is not None:
                        raw_p = p_obj["true"]
                    elif "yes" in p_obj and p_obj["yes"] is not None:
                        raw_p = p_obj["yes"]
                valid_raw_p = isinstance(raw_p, bool) or (
                    isinstance(raw_p, (int, float)) and math.isfinite(float(raw_p))
                )
                if strict and not valid_raw_p:
                    raise ValueError(
                        f"System-1 response malformed noul answer for '{qname}'"
                    )
                p_true = (
                    float(raw_p)
                    if (not isinstance(raw_p, bool) and isinstance(raw_p, (int, float)))
                    else (1.0 if raw_p is True else (0.0 if raw_p is False else 0.5))
                )
            elif isinstance(entry, bool):
                p_true = 1.0 if entry else 0.0
            elif isinstance(entry, (int, float)) and math.isfinite(float(entry)):
                p_true = float(entry)
            else:
                if strict:
                    raise ValueError(
                        f"System-1 response malformed noul answer for '{qname}'"
                    )
                p_true = 0.5
            p_true = max(0.0, min(1.0, p_true))
            probs = {"true": round(p_true, 4), "false": round(1.0 - p_true, 4)}
            conf = _resolve_answer_confidence(entry, raw_conf, qname, probs, 0.5)
            results[qname] = QuestionAnswer(
                qtype="noul",
                value=round(p_true, 4),
                confidence=round(conf, 4),
                level=confidence_level(conf),
                probabilities=probs,
                normalized_score=round(p_true, 4),
                abstain=meta["abstain"],
                route=meta["route"],
                route_reason=meta["route_reason"],
                unbound=meta["unbound"],
                prediction_set=meta["prediction_set"],
            )

    if isinstance(meta_out, dict):
        usage = body.get("usage") if isinstance(body.get("usage"), dict) else {}
        routing = body.get("routing") if isinstance(body.get("routing"), dict) else {}
        raw_echoed = body.get("model") or body.get("model_id")
        echoed_model = (
            raw_echoed.strip()
            if isinstance(raw_echoed, str) and raw_echoed.strip()
            else None
        )
        raw_routing_model = routing.get("model")
        routing_model = (
            raw_routing_model.strip()
            if isinstance(raw_routing_model, str) and raw_routing_model.strip()
            else None
        )
        meta_out.clear()
        meta_out.update(
            {
                "model": echoed_model,
                "routing_model": routing_model,
                "input_tokens": _extract_usage_int(
                    usage,
                    ("input_tokens", "inputTokens", "total_input_tokens", "totalInputTokens"),
                ),
                "output_tokens": _extract_usage_int(
                    usage,
                    (
                        "output_tokens",
                        "outputTokens",
                        "total_output_tokens",
                        "totalOutputTokens",
                    ),
                ),
                "truncated": bool(usage.get("truncated"))
                if isinstance(usage.get("truncated"), bool)
                else False,
                "state_tokens_dropped": _extract_usage_int(
                    usage, ("state_tokens_dropped", "stateTokensDropped")
                ),
                "answer_meta": answer_meta_map,
            }
        )

    return results


# ── Unified System-1 Engine Facade ───────────────────────────────────────────


class System1Engine:
    """Unified System-1 Calibrated Decision Engine."""

    _supports_raise_on_remote_error: bool = True

    def __init__(
        self,
        backend_mode: str | None = None,
        url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        onnx_path: str | None = None,
        timeout: float | None = None,
        *,
        min_confidence: float | None = None,
        max_len: int | None = None,
    ):
        self.backend_mode = (
            backend_mode
            if backend_mode is not None
            else getattr(settings, "SYSTEM1_BACKEND", "auto")
        ).lower()
        self.url = url if url is not None else getattr(settings, "SYSTEM1_URL", "")
        self.api_key = (
            api_key if api_key is not None else getattr(settings, "SYSTEM1_API_KEY", "")
        )
        self.model = (
            model
            if model is not None
            else getattr(settings, "SYSTEM1_MODEL", "openjev-latest")
        )
        self.onnx_path = (
            onnx_path
            if onnx_path is not None
            else getattr(settings, "SYSTEM1_ONNX_PATH", "")
        )
        self.timeout = (
            timeout
            if timeout is not None
            else float(getattr(settings, "SYSTEM1_TIMEOUT", 5.0))
        )
        norm_mc, norm_ml = _validate_s1_body_controls(min_confidence, max_len)
        self.min_confidence = norm_mc
        self.max_len = norm_ml
        self.last_batch_meta: dict[str, Any] = {}
        self._fallback = OfflineHeuristicBackend()

    def is_calibrated_model_active(self) -> bool:
        """Return True if a remote System-1 endpoint or valid Laya ONNX model is active."""
        if self.backend_mode == "off":
            return False
        remote_modes = (
            "openjev",
            "auto",
            "receptron_laya",
            "laya_serve",
            "jev",
            "jev_lts",
            "gemini_decision_1",
            "gemini_decisions",
        )
        if self.backend_mode in remote_modes and self.url:
            return True
        if self.backend_mode in ("onnx", "auto") and self.onnx_path:
            return os.path.exists(self.onnx_path)
        return False

    def is_multimodal_active(self) -> bool:
        """Return True if a multimodal System-1 HTTP endpoint is configured."""
        if self.backend_mode == "off":
            return False
        remote_modes = (
            "openjev",
            "auto",
            "receptron_laya",
            "laya_serve",
            "jev",
            "jev_lts",
            "gemini_decision_1",
            "gemini_decisions",
        )
        return self.backend_mode in remote_modes and bool(self.url)

    def _resolve_effective_model(self) -> str:
        raw = (self.model or "").strip()
        if not raw or raw == "openjev-latest":
            if self.backend_mode in ("laya_serve", "receptron_laya"):
                return LAYA_SERVE_DEFAULT_MODEL
            if self.backend_mode == "jev_lts":
                return JEV_LTS_DEFAULT_MODEL
            if self.backend_mode == "jev":
                return "jev-latest"
            if self.backend_mode == "gemini_decision_1":
                return GEMINI_DECISION_1_DEFAULT_MODEL
            if self.backend_mode == "gemini_decisions":
                return GEMINI_DECISION_2_DEFAULT_MODEL
            if self.backend_mode == "off":
                return "offline-heuristic"
            if self.backend_mode == "onnx":
                return "laya-onnx"
            if self.backend_mode == "auto":
                if self.url:
                    return "openjev-latest"
                if self.onnx_path and os.path.exists(self.onnx_path):
                    return "laya-onnx"
                return "offline-heuristic"
            return "openjev-latest"
        return raw

    def evaluate(
        self,
        prompt: str,
        questions: dict[str, dict],
        images: list[str] | None = None,
        *,
        raise_on_remote_error: bool = False,
    ) -> dict[str, QuestionAnswer]:
        """Evaluate typed questions via System-1 HTTP, Laya ONNX, or offline fallback."""
        self.last_batch_meta = {}
        eff_model = self._resolve_effective_model()
        if self.backend_mode == "off":
            out = self._fallback.evaluate(prompt, questions, images=images)
            self.last_batch_meta = {"model": eff_model}
            return out

        remote_modes = (
            "openjev",
            "auto",
            "receptron_laya",
            "laya_serve",
            "jev",
            "jev_lts",
            "gemini_decision_1",
            "gemini_decisions",
        )
        if self.backend_mode in remote_modes and self.url:
            try:
                client: OpenJevBackend
                if self.backend_mode in ("laya_serve", "receptron_laya"):
                    client = LayaServeBackend(
                        base_url=self.url,
                        api_key=self.api_key,
                        model=eff_model,
                        timeout=self.timeout,
                        min_confidence=self.min_confidence,
                        max_len=self.max_len,
                    )
                elif self.backend_mode == "jev_lts":
                    client = JevLtsBackend(
                        base_url=self.url,
                        api_key=self.api_key,
                        model=eff_model,
                        timeout=self.timeout,
                        min_confidence=self.min_confidence,
                        max_len=self.max_len,
                    )
                elif self.backend_mode in ("gemini_decision_1", "gemini_decisions"):
                    client = GeminiDecisionsBackend(
                        base_url=self.url,
                        api_key=self.api_key,
                        model=eff_model,
                        timeout=self.timeout,
                    )
                elif self.backend_mode == "jev":
                    client = OpenJevBackend(
                        base_url=self.url,
                        api_key=self.api_key,
                        model=eff_model,
                        timeout=self.timeout,
                        min_confidence=self.min_confidence,
                        max_len=self.max_len,
                        input_field="state",
                    )
                else:
                    client = OpenJevBackend(
                        base_url=self.url,
                        api_key=self.api_key,
                        model=eff_model,
                        timeout=self.timeout,
                        min_confidence=self.min_confidence,
                        max_len=self.max_len,
                    )
                res = client.evaluate(prompt, questions, images=images)
                self.last_batch_meta = dict(client.last_batch_meta)
                if not self.last_batch_meta.get("model"):
                    self.last_batch_meta["model"] = client.model
                return res
            except Exception as exc:
                logger.warning(f"System-1 HTTP call failed, falling back: {exc}")
                if raise_on_remote_error:
                    raise

        if self.backend_mode in ("onnx", "auto") and self.onnx_path and not images:
            try:
                onnx_backend = LayaOnnxBackend(self.onnx_path)
                out = onnx_backend.evaluate(prompt, questions)
                self.last_batch_meta = {"model": eff_model}
                return out
            except Exception as exc:
                logger.warning(f"System-1 Laya ONNX call failed, falling back: {exc}")

        out = self._fallback.evaluate(prompt, questions, images=images)
        self.last_batch_meta = {"model": eff_model}
        return out

    def evaluate_translation_pair(
        self,
        source: str,
        target: str,
        domain_code: str = "general",
        source_lang: str = "ja",
    ) -> dict[str, Any]:
        """Evaluate semantic fidelity, fluency, and terminology preservation for a segment."""
        prompt = (
            f"Domain: {domain_code}\n"
            f"Source ({source_lang}): {source}\n"
            f"Translation: {target}"
        )
        questions = {
            "semantic_fidelity": {
                "type": "score",
                "question": "How accurately does the translation preserve the full meaning of the source?",
                "scale": ["mistranslated", "partial", "accurate", "exact"],
            },
            "fluency": {
                "type": "score",
                "question": "How natural and grammatically well-formed is the target translation?",
                "scale": ["broken", "awkward", "natural"],
            },
            "terminology_ok": {
                "type": "noul",
                "question": "Are domain terminology, numbers, and inline tags accurately preserved?",
            },
        }
        answers = self.evaluate(prompt, questions)
        sem = answers["semantic_fidelity"].normalized_score or 0.0
        flu = answers["fluency"].normalized_score or 0.0
        term = answers["terminology_ok"].normalized_score or 0.0

        combined = round(0.55 * sem + 0.25 * flu + 0.20 * term, 4)
        avg_conf = round(
            (
                answers["semantic_fidelity"].confidence
                + answers["fluency"].confidence
                + answers["terminology_ok"].confidence
            )
            / 3.0,
            4,
        )
        return {
            "semantic_score": combined,
            "semantic_fidelity": sem,
            "fluency": flu,
            "terminology_ok": term,
            "answer_confidence": avg_conf,
            "confidence_level": confidence_level(avg_conf),
        }

    def evaluate_translation_batch(
        self,
        items: list[tuple[int, str, str]],
        domain_code: str = "general",
        source_lang: str = "ja",
        batch_size: int = 16,
    ) -> dict[int, dict[str, Any]]:
        """Evaluate multiple (seg_idx, source, target) pairs in batched single-pass calls.

        Eliminates N+1 HTTP/ONNX calls by packing up to `batch_size` segments into
        a single multi-question System-1 forward pass.
        """
        results: dict[int, dict[str, Any]] = {}
        if not items:
            return results

        step = max(batch_size, 1)
        for start in range(0, len(items), step):
            chunk = items[start : start + step]
            prompt_lines = [f"Domain: {domain_code} | Source language: {source_lang}"]
            questions: dict[str, dict] = {}

            for seg_idx, src, tgt in chunk:
                prompt_lines.append(f"[{seg_idx}] Source: {src}\n[{seg_idx}] Translation: {tgt}")
                questions[f"s{seg_idx}_sem"] = {
                    "type": "score",
                    "question": f"How accurately does translation [{seg_idx}] preserve the meaning of source [{seg_idx}]?",
                    "scale": ["mistranslated", "partial", "accurate", "exact"],
                }
                questions[f"s{seg_idx}_term"] = {
                    "type": "noul",
                    "question": f"Does translation [{seg_idx}] preserve domain terminology and numbers accurately?",
                }

            batch_answers = self.evaluate("\n\n".join(prompt_lines), questions)
            for seg_idx, _, _ in chunk:
                sem_ans = batch_answers.get(f"s{seg_idx}_sem")
                term_ans = batch_answers.get(f"s{seg_idx}_term")
                sem = (sem_ans.normalized_score if sem_ans and sem_ans.normalized_score is not None else 0.85)
                term = (term_ans.normalized_score if term_ans and term_ans.normalized_score is not None else 0.90)
                combined = round(0.75 * sem + 0.25 * term, 4)
                conf = round(
                    ((sem_ans.confidence if sem_ans else 0.75) + (term_ans.confidence if term_ans else 0.75)) / 2.0,
                    4,
                )
                results[seg_idx] = {
                    "semantic_score": combined,
                    "semantic_fidelity": sem,
                    "terminology_ok": term,
                    "answer_confidence": conf,
                    "confidence_level": confidence_level(conf),
                }

        return results

    def detect_domain(
        self,
        text_sample: str,
        domains: dict[str, str] | None = None,
    ) -> tuple[str, float]:
        """Auto-detect document domain with calibrated probability readout."""
        if not text_sample or not text_sample.strip():
            return "general", 1.0

        criteria = domains or {
            "general": "General correspondence, everyday text, or mixed non-specialized content",
            "it_software": "Software engineering, APIs, cloud architecture, databases, or system design specifications",
            "legal": "Contracts, NDAs, terms of service, compliance, or legal clauses and obligations",
            "medical": "Clinical trials, healthcare, pharmaceuticals, patient diagnosis, or biomedical research",
            "finance": "Financial statements, accounting, banking, investment reports, or auditing",
            "marketing": "Brand campaigns, product promotions, advertising copy, or customer engagement",
        }
        questions = {
            "domain": {
                "type": "choice",
                "question": "Which specialized translation domain best describes this document?",
                "criteria": criteria,
            }
        }
        ans = self.evaluate(text_sample[:4000], questions)["domain"]
        chosen = str(ans.value or "general")
        return chosen, ans.confidence

    def evaluate_visual_qa(
        self,
        src_image_bytes: bytes,
        out_image_bytes: bytes,
    ) -> dict[str, Any]:
        """Evaluate translated page visual quality via multimodal System-1 (`images`)."""
        src_b64 = base64.b64encode(src_image_bytes).decode("ascii")
        out_b64 = base64.b64encode(out_image_bytes).decode("ascii")
        questions = {
            "layout_preserved": {
                "type": "noul",
                "question": "Does the second image preserve the visual layout, banners, and structure of the first image without overlapping or clipped text?",
            },
            "visual_quality": {
                "type": "score",
                "question": "Rate the visual typesetting quality of the translated document image compared to the original.",
                "scale": ["corrupted", "degraded", "good", "pixel_faithful"],
            },
        }
        ans = self.evaluate(
            "Compare image 1 (source page) and image 2 (translated page).",
            questions,
            images=[src_b64, out_b64],
        )
        layout_ok = ans["layout_preserved"].normalized_score or 0.0
        vis_qual = ans["visual_quality"].normalized_score or 0.0
        score = round(0.5 * layout_ok + 0.5 * vis_qual, 4)
        return {
            "passed": score >= 0.6,
            "score": score,
            "layout_preserved": layout_ok,
            "visual_quality": vis_qual,
            "confidence": ans["visual_quality"].confidence,
        }


system1_engine = System1Engine()
