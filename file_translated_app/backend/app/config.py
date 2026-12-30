"""Application configuration loaded from .env file and environment variables.

Priority: environment variables > .env file > defaults.
No external dependencies (no python-dotenv needed).
"""

import logging
import os

logger = logging.getLogger(__name__)


def _load_dotenv() -> None:
    """Load .env file into os.environ if it exists.

    Walks up from this file's directory to find .env at the project root.
    Only sets variables that are NOT already in os.environ
    (real env vars take priority over .env values).

    Supported syntax:
        KEY=value
        KEY="value with spaces"
        KEY='value with spaces'
        # comments and blank lines are ignored
    """
    # Walk up to find .env (max 5 levels: config.py → app → backend → project)
    search = os.path.dirname(os.path.abspath(__file__))
    target_env_path: str | None = None
    for _ in range(5):
        candidate = os.path.join(search, ".env")
        if os.path.isfile(candidate):
            target_env_path = candidate
            break
        search = os.path.dirname(search)

    if not target_env_path or not os.path.isfile(target_env_path):
        return  # No .env found

    with open(target_env_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip()
            # Strip surrounding quotes
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
                value = value[1:-1]
            # Don't override existing env vars
            if key not in os.environ:
                os.environ[key] = value


# Load .env BEFORE creating Settings
_load_dotenv()


# Signing keys that must never reach production. The first is this project's
# historical default; the second is the fallback baked into docker-compose.yml.
_INSECURE_SECRET_KEY = "super-secret-key-please-change-in-prod"
_WEAK_SECRET_KEYS = frozenset(
    {
        _INSECURE_SECRET_KEY,
        "mvp_dev_secret_key_change_in_production",
        "changeme",
        "secret",
    }
)


def _env(key: str, default: str) -> str:
    """Get env var with default."""
    return os.environ.get(key, default)


def _env_int(key: str, default: int) -> int:
    """Get env var as int with default."""
    return int(os.environ.get(key, str(default)))


def _env_float(key: str, default: float) -> float:
    """Get env var as float with default."""
    return float(os.environ.get(key, str(default)))


def _env_optional_bool(key: str, default: bool | None = None) -> bool | None:
    """Get tri-state env var (`None`/'auto', `True`, or `False`)."""
    raw = os.environ.get(key)
    if raw is None:
        return default
    cleaned = raw.strip().lower()
    if cleaned in ("", "auto", "none"):
        return None
    if cleaned in ("true", "1", "yes"):
        return True
    if cleaned in ("false", "0", "no"):
        return False
    raise ValueError(
        f"Invalid {key}={raw!r}; expected 'auto', 'true', or 'false'"
    )


def resolve_translate_embedded_images(
    override: bool | None,
    file_type: str,
    default: bool | None = None,
) -> bool:
    """Resolve tri-state embedded-image translation toggle (Option 1A default).

    - Explicit ``True`` / ``False`` overrides everything.
    - ``None`` resolves to ``True`` for hybrid PDFs and ``False`` for Office/EPUB.
    """
    if override is not None:
        return bool(override)
    if default is not None:
        return bool(default)
    return (file_type or "").strip().lower() == "pdf"


class Settings:
    """Application settings from .env file and environment variables.

    All settings have sensible defaults for Docker deployment.
    Override via .env file or environment variables.
    """

    def __init__(self):
        # ── Ollama Connection ──
        self.OLLAMA_URL: str = _env("OLLAMA_URL", "http://ollama:11434")
        self.OLLAMA_TIMEOUT: float = _env_float("OLLAMA_TIMEOUT", 1800)

        # ── LLM Backend ──
        # Options: ollama, ollama-cloud, openrouter, openai, google, anthropic
        self.LLM_BACKEND: str = _env("LLM_BACKEND", "ollama")

        # ── Cloud LLM API Keys (only needed when LLM_BACKEND != ollama) ──
        self.OLLAMA_API_KEY: str = _env("OLLAMA_API_KEY", "")
        self.OPENROUTER_API_KEY: str = _env("OPENROUTER_API_KEY", "")
        self.OPENAI_API_KEY: str = _env("OPENAI_API_KEY", "")
        self.GOOGLE_API_KEY: str = _env("GOOGLE_API_KEY", "")
        self.ANTHROPIC_API_KEY: str = _env("ANTHROPIC_API_KEY", "")

        # ── Solana / Phantom ──
        self.SOLANA_WALLET_ADDRESS: str = _env("SOLANA_WALLET_ADDRESS", "")
        self.SOLANA_NETWORK: str = _env("SOLANA_NETWORK", "devnet")
        self.SOLANA_RPC_URL: str = _env(
            "SOLANA_RPC_URL", "https://api.devnet.solana.com"
        )
        self.SOLANA_USDC_MINT: str = _env(
            "SOLANA_USDC_MINT", "4zMMC9srt5Ri5X14GAgXhaHii3GnPAEERYPJgZJDncDU"
        )

        # ── Superadmin ──
        # The wallet address with the highest platform privileges (superadmin role).
        # This wallet can access /api/admin/* endpoints for full platform management.
        self.SUPERADMIN_WALLET: str = _env("SUPERADMIN_WALLET", "")

        # ── Language & Domain ──
        self.SOURCE_LANG: str = _env("SOURCE_LANG", "auto")
        self.TARGET_LANG: str = _env("TARGET_LANG", "en")
        self.DEFAULT_DOMAIN: str = _env("DEFAULT_DOMAIN", "general")

        # ── Model ──
        self.MODEL: str = _env("MODEL", "gemma4:31b-cloud")
        self.ALLOWED_MODELS: list[str] = [
            m.strip() for m in _env("ALLOWED_MODELS", "").split(",") if m.strip()
        ]

        # ── Ollama Inference ──
        self.OLLAMA_THINK: bool = _env("OLLAMA_THINK", "false").lower() in (
            "true",
            "1",
            "yes",
        )

        # ── Translation Parameters ──
        self.TRANSLATION_TEMPERATURE: float = _env_float("TRANSLATION_TEMPERATURE", 0.3)
        self.TRANSLATION_NUM_CTX: int = _env_int("TRANSLATION_NUM_CTX", 16384)
        self.TRANSLATION_MAX_RETRIES: int = _env_int("TRANSLATION_MAX_RETRIES", 3)
        self.MAX_CONCURRENT_BATCHES: int = _env_int("MAX_CONCURRENT_BATCHES", 5)
        self.AUTO_GLOSSARY_ENABLED: bool = _env(
            "AUTO_GLOSSARY_ENABLED", "true"
        ).lower() in ("true", "1", "yes")
        self.AUTO_GLOSSARY_MIN_BATCHES: int = _env_int("AUTO_GLOSSARY_MIN_BATCHES", 2)

        # ── LLM Inference Parameters ──
        self.TOP_K: int = _env_int("TOP_K", 20)
        self.TOP_P: float = _env_float("TOP_P", 0.7)
        self.REPETITION_PENALTY: float = _env_float("REPETITION_PENALTY", 1.05)

        # ── Extraction Parameters ──
        self.MAX_INLINE_TAGS: int = _env_int("MAX_INLINE_TAGS", 8)
        self.MAX_SEGMENT_CHARS: int = _env_int("MAX_SEGMENT_CHARS", 500)
        self.BATCH_MAX_CHARS: int = _env_int("BATCH_MAX_CHARS", 3000)
        self.BATCH_MAX_SEGMENTS: int = _env_int("BATCH_MAX_SEGMENTS", 12)

        # ── Paths ──
        from pathlib import Path

        _project_root = Path(__file__).resolve().parent.parent.parent

        def _resolve_path(p: str) -> str:
            """Ensure local relative paths stay anchored to project root, preserving absolute paths."""
            path_obj = Path(p)
            if path_obj.is_absolute():
                return str(path_obj)
            clean_p = p[2:] if p.startswith("./") else p
            return str(_project_root / clean_p)

        self.TEMP_DIR: str = _resolve_path(_env("TEMP_DIR", "/data/temp"))

        # ── Database ──
        self.SURREALDB_URL: str = _env("SURREALDB_URL", "ws://127.0.0.1:8000/rpc")
        self.SURREALDB_USER: str = _env("SURREALDB_USER", "root")
        self.SURREALDB_PASS: str = _env("SURREALDB_PASS", "root")
        self.SURREALDB_NS: str = _env("SURREALDB_NS", "translate")
        self.SURREALDB_DB: str = _env("SURREALDB_DB", "mvp")

        # ── MinIO Object Storage ──
        self.MINIO_URL: str = _env("MINIO_URL", "http://127.0.0.1:9000")
        self.MINIO_ACCESS_KEY: str = _env("MINIO_ACCESS_KEY", "minioadmin")
        self.MINIO_SECRET_KEY: str = _env("MINIO_SECRET_KEY", "minioadmin")
        self.FILE_RETENTION_DAYS: int = _env_int("FILE_RETENTION_DAYS", 14)
        self.STORAGE_ENCRYPTION_KEY: str = _env("STORAGE_ENCRYPTION_KEY", "")

        # ── Workers ──
        self.MAX_WORKERS: int = _env_int("MAX_WORKERS", 1)

        # ── Security ──
        self.MAX_FILE_SIZE: int = _env_int("MAX_FILE_SIZE", 50 * 1024 * 1024)  # 50MB
        self.CORS_ORIGINS: list[str] = [
            o.strip()
            for o in _env(
                "CORS_ORIGINS", "http://localhost:8000,http://127.0.0.1:8000"
            ).split(",")
            if o.strip()
        ]
        self.REGISTRATION_ENABLED: bool = _env(
            "ALLOW_NEW_REGISTRATIONS", _env("REGISTRATION_ENABLED", "true")
        ).lower() in ("true", "1", "yes")

        # Maximum tokens a single completion may produce. Distinct from
        # TRANSLATION_NUM_CTX, which sizes the *input* context window.
        self.MAX_OUTPUT_TOKENS: int = _env_int("MAX_OUTPUT_TOKENS", 8192)

        # Optional shared counter store for rate limiting. Leave blank for a
        # single container; set it before running more than one replica, or each
        # replica enforces its own copy of every limit.
        self.REDIS_URL: str = _env("REDIS_URL", "")

        # ── Deployment context ──
        # "production" makes weak defaults fatal instead of merely logged.
        self.APP_ENV: str = _env("APP_ENV", "development").strip().lower()

        # Only trust X-Forwarded-For when a proxy you control actually sets it.
        # If this is on without such a proxy, any client can spoof its identity
        # and defeat every per-IP rate limit.
        self.TRUST_PROXY_HEADERS: bool = _env(
            "TRUST_PROXY_HEADERS", "false"
        ).lower() in ("true", "1", "yes")

        # ── Auth / JWT ──
        self.SECRET_KEY: str = _env("SECRET_KEY", _INSECURE_SECRET_KEY)
        self.ENABLE_FUZZY_CACHE: bool = _env(
            "ENABLE_FUZZY_CACHE", "true"
        ).lower() in ("true", "1", "yes")
        self.EMBEDDING_MODEL: str = _env("EMBEDDING_MODEL", "snowflake-arctic-embed2:568m")

        # ── Vision pipeline (PDF + images) ──
        # Model used to read pages. Must have the "vision" capability.
        self.MODEL_VISION: str = _env("MODEL_VISION", "gemma4:31b-cloud")
        if self.LLM_BACKEND == "ollama" and self.MODEL_VISION.endswith(":cloud"):
            logger.warning(
                "MODEL_VISION='%s' is a cloud model but LLM_BACKEND='ollama'. "
                "Ensure Ollama Cloud proxy is configured or configure a local vision model via infitrans config set MODEL_VISION.",
                self.MODEL_VISION,
            )
        # Render resolution. 200 suits cloud models; drop to 150 for local ones,
        # which are markedly slower on large images.
        self.VISION_DPI: int = _env_int("VISION_DPI", 200)
        # Font used to typeset translations. Must cover the target script —
        # a Latin-only face renders Vietnamese diacritics and CJK as blanks.
        self.VISION_FONT_PATH: str = _env("VISION_FONT_PATH", "")
        # auto       — measured per document: images and scans go to regenerate,
        #              born-digital PDFs to measure. See agent/classify.py.
        # regenerate — model rebuilds the page as HTML, then it is rendered back.
        #              Reflows, so a longer target language still fits.
        # measure    — text replaced inside the original boxes; pixel-faithful,
        #              but can only shrink type to fit.
        self.VISION_LANE: str = _env("VISION_LANE", "auto").strip().lower()
        raw_layout_mode = _env("LAYOUT_MODE", "publish").strip().lower() or "publish"
        if raw_layout_mode not in ("publish", "strict", "reflow"):
            raise ValueError(
                f"Invalid LAYOUT_MODE={raw_layout_mode!r}; expected one of 'publish', 'strict', 'reflow'"
            )
        self.LAYOUT_MODE: str = raw_layout_mode
        # Tri-state Option 1A default: None -> True for hybrid PDFs, False for Office/EPUB.
        self.TRANSLATE_EMBEDDED_IMAGES: bool | None = _env_optional_bool(
            "TRANSLATE_EMBEDDED_IMAGES", None
        )
        self.REGENERATE_BROWSER: str = _env("REGENERATE_BROWSER", "")
        self.SAVE_REDLINE_DIFF: bool = _env(
            "SAVE_REDLINE_DIFF", "false"
        ).strip().lower() in ("true", "1", "yes")
        self.DOM_AUDIT_TIMEOUT_SECS: int = _env_int("DOM_AUDIT_TIMEOUT_SECS", 60)

        # ── Supported File Types ──
        self.SUPPORTED_TYPES: set[str] = {
            "docx", "xlsx", "pptx", "epub", "md", "txt", "csv",
            "pdf", "png", "jpg", "jpeg", "webp", "tiff",
            "svg", "html", "htm",
        }

        # ── System-1 Calibrated Decision Engine (Laya 0.6.0 / Jev 1.16.0 / Gemini Decision 2) ──
        self.SYSTEM1_BACKEND: str = _env("SYSTEM1_BACKEND", "auto").strip().lower()
        self.SYSTEM1_URL: str = _env("SYSTEM1_URL", "").strip()
        self.SYSTEM1_API_KEY: str = _env("SYSTEM1_API_KEY", "").strip()
        self.SYSTEM1_MODEL: str = _env("SYSTEM1_MODEL", "openjev-latest").strip()
        self.SYSTEM1_ONNX_PATH: str = _env("SYSTEM1_ONNX_PATH", "").strip()
        self.SYSTEM1_WEIGHT: float = _env_float("SYSTEM1_WEIGHT", 0.6)
        self.SYSTEM1_TIMEOUT: float = _env_float("SYSTEM1_TIMEOUT", 5.0)

        self._s1_min_confidence_error: str | None = None
        raw_s1_mc = _env("SYSTEM1_MIN_CONFIDENCE", "").strip()
        if not raw_s1_mc:
            self.SYSTEM1_MIN_CONFIDENCE: float | None = None
        else:
            try:
                self.SYSTEM1_MIN_CONFIDENCE = float(raw_s1_mc)
            except ValueError:
                self.SYSTEM1_MIN_CONFIDENCE = None
                self._s1_min_confidence_error = (
                    f"SYSTEM1_MIN_CONFIDENCE must be a finite float in [0.0, 1.0], got {raw_s1_mc!r}."
                )

        self._s1_max_len_error: str | None = None
        raw_s1_ml = _env("SYSTEM1_MAX_LEN", "").strip()
        if not raw_s1_ml:
            self.SYSTEM1_MAX_LEN: int | None = None
        else:
            try:
                self.SYSTEM1_MAX_LEN = int(raw_s1_ml)
            except ValueError:
                self.SYSTEM1_MAX_LEN = None
                self._s1_max_len_error = (
                    f"SYSTEM1_MAX_LEN must be an integer in 64..=131072, got {raw_s1_ml!r}."
                )

        # ── Native GAP v2.0.1 (M19/M20/M21) CUA Browser & Computer Branches ──
        self.GAP_CUA_BROWSER_ENABLED: bool = _env(
            "GAP_CUA_BROWSER_ENABLED", "false"
        ).strip().lower() in ("true", "1", "yes")
        self.GAP_CUA_BROWSER_CDP_ENDPOINT: str = _env(
            "GAP_CUA_BROWSER_CDP_ENDPOINT", ""
        ).strip()
        self.GAP_CUA_BROWSER_ALLOWED_HOSTS: list[str] = _parse_str_list(
            _env("GAP_CUA_BROWSER_ALLOWED_HOSTS", "")
        )
        self.GAP_CUA_MODEL_CONTEXT_ENABLED: bool = _env(
            "GAP_CUA_MODEL_CONTEXT_ENABLED", "true"
        ).strip().lower() in ("true", "1", "yes")
        self.GAP_CUA_ALLOW_SCREENSHOTS: bool = _env(
            "GAP_CUA_ALLOW_SCREENSHOTS", "false"
        ).strip().lower() in ("true", "1", "yes")
        self.GAP_CUA_MASK_SENSITIVE_FIELDS: bool = _env(
            "GAP_CUA_MASK_SENSITIVE_FIELDS", "true"
        ).strip().lower() in ("true", "1", "yes")
        self._cua_max_screenshot_bytes_err: str | None = None
        self.GAP_CUA_MAX_SCREENSHOT_BYTES: int = _parse_bounded_int_attr(
            "GAP_CUA_MAX_SCREENSHOT_BYTES",
            2 * 1024 * 1024,
            self,
            "_cua_max_screenshot_bytes_err",
        )
        self._cua_max_actions_err: str | None = None
        self.GAP_CUA_MAX_ACTIONS_PER_SESSION: int = _parse_bounded_int_attr(
            "GAP_CUA_MAX_ACTIONS_PER_SESSION",
            100,
            self,
            "_cua_max_actions_err",
        )
        self._cua_session_timeout_err: str | None = None
        self.GAP_CUA_SESSION_TIMEOUT_MS: int = _parse_bounded_int_attr(
            "GAP_CUA_SESSION_TIMEOUT_MS",
            30_000,
            self,
            "_cua_session_timeout_err",
        )
        self.GAP_CUA_COMPUTER_ENABLED: bool = _env(
            "GAP_CUA_COMPUTER_ENABLED", "false"
        ).strip().lower() in ("true", "1", "yes")
        self.GAP_CUA_COMPUTER_ISOLATION: str = (
            _env("GAP_CUA_COMPUTER_ISOLATION", "sandboxed").strip().lower()
            or "sandboxed"
        )
        self.GAP_CUA_COMPUTER_DRIVER: str = (
            _env("GAP_CUA_COMPUTER_DRIVER", "sandboxed").strip().lower()
            or "sandboxed"
        )
        self.GAP_CUA_COMPUTER_ALLOW_LOCAL_DESKTOP: bool = _env(
            "GAP_CUA_COMPUTER_ALLOW_LOCAL_DESKTOP", "false"
        ).strip().lower() in ("true", "1", "yes")
        self.GAP_CUA_COMPUTER_ALLOWED_APPS: list[str] = _parse_str_list(
            _env("GAP_CUA_COMPUTER_ALLOWED_APPS", "")
        )

        # ── Native GAP v2.0.1 (Milestone M21) Adaptive Engine & Zero-Trust Negative-Only Filters ──
        self.GAP_ENGINE_BLOOM_SEMI_JOIN: bool = _env(
            "GAP_ENGINE_BLOOM_SEMI_JOIN", "true"
        ).strip().lower() in ("true", "1", "yes")
        self.GAP_ENGINE_IDEMPOTENCY_SHIELD: bool = _env(
            "GAP_ENGINE_IDEMPOTENCY_SHIELD", "true"
        ).strip().lower() in ("true", "1", "yes")
        self.GAP_ENGINE_QUANTIZED_VECTOR_MODE: str = (
            _env("GAP_ENGINE_QUANTIZED_VECTOR_MODE", "auto").strip().lower() or "auto"
        )
        self.GAP_ENGINE_REDACTOR_AUTOMATON: bool = _env(
            "GAP_ENGINE_REDACTOR_AUTOMATON", "true"
        ).strip().lower() in ("true", "1", "yes")
        self.GAP_ENGINE_CEDAR_BITSET_EVAL: bool = _env(
            "GAP_ENGINE_CEDAR_BITSET_EVAL", "true"
        ).strip().lower() in ("true", "1", "yes")
        self.GAP_ENGINE_SLOT_POOL_RING: bool = _env(
            "GAP_ENGINE_SLOT_POOL_RING", "true"
        ).strip().lower() in ("true", "1", "yes")
        self._engine_selectivity_err: str | None = None
        raw_eng_sel = _env("GAP_ENGINE_SEMI_JOIN_SELECTIVITY_THRESHOLD", "0.2").strip()
        try:
            self.GAP_ENGINE_SEMI_JOIN_SELECTIVITY_THRESHOLD: float = float(raw_eng_sel)
        except ValueError:
            self.GAP_ENGINE_SEMI_JOIN_SELECTIVITY_THRESHOLD = 0.2
            self._engine_selectivity_err = (
                f"GAP_ENGINE_SEMI_JOIN_SELECTIVITY_THRESHOLD must be a finite float in 0.0..=1.0, got {raw_eng_sel!r}."
            )
        self._engine_bloom_fpr_err: str | None = None
        raw_eng_fpr = _env("GAP_ENGINE_BLOOM_FPR", "0.01").strip()
        try:
            self.GAP_ENGINE_BLOOM_FPR: float = float(raw_eng_fpr)
        except ValueError:
            self.GAP_ENGINE_BLOOM_FPR = 0.01
            self._engine_bloom_fpr_err = (
                f"GAP_ENGINE_BLOOM_FPR must be a finite float in 1e-6..=0.5, got {raw_eng_fpr!r}."
            )
        self._engine_max_bloom_bytes_err: str | None = None
        self.GAP_ENGINE_MAX_BLOOM_BYTES: int = _parse_bounded_int_attr(
            "GAP_ENGINE_MAX_BLOOM_BYTES",
            262_144,
            self,
            "_engine_max_bloom_bytes_err",
        )

        # ── Native GraphProtocol (GAP v2.2.0 / Milestone M22+M23) ──
        self.GAP_A2A_RUNTIME_PROFILE: str = (
            _env("GAP_A2A_RUNTIME_PROFILE", "lite").strip().lower() or "lite"
        )
        self.GAP_A2A_FLEET_INTROSPECTION_ENABLED: bool = _env(
            "GAP_A2A_FLEET_INTROSPECTION_ENABLED", "false"
        ).strip().lower() in ("true", "1", "yes")
        self.GAP_A2A_REQUIRE_MTLS_OR_IPC: bool = _env(
            "GAP_A2A_REQUIRE_MTLS_OR_IPC", "true"
        ).strip().lower() in ("true", "1", "yes")
        self.GAP_A2A_MAX_TRUST_TIER: str = (
            _env("GAP_A2A_MAX_TRUST_TIER", "T1").strip().upper() or "T1"
        )
        self.GAP_A2A_MAX_ENTRIES: int = _env_int("GAP_A2A_MAX_ENTRIES", 256)
        self.GAP_DOCS_ENABLED: bool = _env(
            "GAP_DOCS_ENABLED", "false"
        ).strip().lower() in ("true", "1", "yes")
        self.GAP_DOCS_KIND: str = (
            _env("GAP_DOCS_KIND", "pdf").strip().lower() or "pdf"
        )
        self.GAP_DOCS_ROOT_DIR: str = _env("GAP_DOCS_ROOT_DIR", ".").strip() or "."
        self.GAP_DOCS_ALLOW_OFFICE_WRITE: bool = _env(
            "GAP_DOCS_ALLOW_OFFICE_WRITE", "false"
        ).strip().lower() in ("true", "1", "yes")
        self.GAP_DOCS_UNO_ENDPOINT: str = _env("GAP_DOCS_UNO_ENDPOINT", "").strip()
        self.GAP_DOCS_UNO_ALLOW_LIVE_WRITE: bool = _env(
            "GAP_DOCS_UNO_ALLOW_LIVE_WRITE", "false"
        ).strip().lower() in ("true", "1", "yes")
        self.GAP_DOCS_UNO_ALLOW_LOOPBACK_HTTP: bool = _env(
            "GAP_DOCS_UNO_ALLOW_LOOPBACK_HTTP", "false"
        ).strip().lower() in ("true", "1", "yes")
        self.GAP_ARTIFACT_TTL_SECS: int = _env_int("GAP_ARTIFACT_TTL_SECS", 86_400)
        self.GAP_TRANSLATION_MAX_COST_MICROS: int = _env_int(
            "GAP_TRANSLATION_MAX_COST_MICROS", 5_000_000
        )
        self.GAP_TRANSLATION_APPROVAL_ABOVE_MICROS: int = _env_int(
            "GAP_TRANSLATION_APPROVAL_ABOVE_MICROS", 1_000_000
        )
        self.GAP_ROUTER_PROVIDER: str = _env("GAP_ROUTER_PROVIDER", "disabled").strip()
        self.GAP_ROUTER_PQC_TLS_MODE: str = (
            _env("GAP_ROUTER_PQC_TLS_MODE", "hybrid_preferred").strip().lower()
        )
        self.GAP_ENABLED: bool = _env("GAP_ENABLED", "true").strip().lower() in (
            "true",
            "1",
            "yes",
        )
        self.GAP_GATEWAY_URL: str = _env("GAP_GATEWAY_URL", "").strip()
        self.GAP_CONNECTOR_ID: str = (
            _env("GAP_CONNECTOR_ID", "infitrans-web").strip() or "infitrans-web"
        )
        self.GAP_CONNECTOR_AUTH_SECRET: str = _env("GAP_CONNECTOR_AUTH_SECRET", "")
        self.GAP_APPROVAL_PUBKEY: str = _env("GAP_APPROVAL_PUBKEY", "").strip()
        self.GAP_RECEIPT_SIGNING_KEY: str = _env("GAP_RECEIPT_SIGNING_KEY", "").strip()
        self.GAP_RECEIPT_KEY_ID: str = (
            _env("GAP_RECEIPT_KEY_ID", "infitrans-ed25519-v1").strip()
            or "infitrans-ed25519-v1"
        )
        self.GAP_RECEIPT_ISSUER: str = (
            _env("GAP_RECEIPT_ISSUER", "did:web:infitrans.local").strip()
            or "did:web:infitrans.local"
        )
        self.GAP_MAX_IN_FLIGHT: int = max(1, _env_int("GAP_MAX_IN_FLIGHT", 16))
        self.GAP_MAX_HOPS: int = max(0, _env_int("GAP_MAX_HOPS", 4))
        self.GAP_SPOTLIGHT_UNTRUSTED: bool = _env(
            "GAP_SPOTLIGHT_UNTRUSTED", "false"
        ).strip().lower() in ("true", "1", "yes")
        self.GAP_REQUIRE_APPROVAL: bool = _env(
            "GAP_REQUIRE_APPROVAL",
            "true"
            if _env("APP_ENV", "development").strip().lower() in ("production", "prod")
            else "false",
        ).strip().lower() in ("true", "1", "yes")

        # ── Native GAP v2.0.1 EdDSA JWT, Introspection, FastPath/ResponseCache, Transports & CUA ──
        self.GAP_OPERATION_CACHE_ENABLED: bool = _env(
            "GAP_OPERATION_CACHE_ENABLED", "true"
        ).strip().lower() in ("true", "1", "yes")
        raw_op_cache_max = _env_int("GAP_OPERATION_CACHE_MAX_ENTRIES", 4096)
        self._op_cache_max_entries_out_of_range: bool = not (
            1 <= raw_op_cache_max <= 1_000_000
        )
        self.GAP_OPERATION_CACHE_MAX_ENTRIES: int = max(
            1, min(1_000_000, raw_op_cache_max)
        )
        self.GAP_PRE_PARSE_RESPONSE_CACHE: bool = _env(
            "GAP_PRE_PARSE_RESPONSE_CACHE", "true"
        ).strip().lower() in ("true", "1", "yes")
        self.GAP_RESPONSE_CACHE_ENABLED: bool = _env(
            "GAP_RESPONSE_CACHE_ENABLED", "false"
        ).strip().lower() in ("true", "1", "yes")
        self.GAP_RESPONSE_CACHE_MAX_ENTRIES: int = max(
            1, min(1_000_000, _env_int("GAP_RESPONSE_CACHE_MAX_ENTRIES", 10000))
        )
        self.GAP_RESPONSE_CACHE_TTL_SECS: int = max(
            1, min(86_400, _env_int("GAP_RESPONSE_CACHE_TTL_SECS", 60))
        )
        self.GAP_RESPONSE_CACHE_MAX_ENTRY_BYTES: int = max(
            1_024, min(16_777_216, _env_int("GAP_RESPONSE_CACHE_MAX_ENTRY_BYTES", 262144))
        )
        self.GAP_MAX_RESPONSE_BYTES: int = max(
            0, _env_int("GAP_MAX_RESPONSE_BYTES", 4 * 1024 * 1024)
        )
        self.GAP_CLUSTER_REPLICAS: int = max(
            1, min(10_000, _env_int("GAP_CLUSTER_REPLICAS", 1))
        )
        self.GAP_LOCAL_IPC_ENABLED: bool = _env(
            "GAP_LOCAL_IPC_ENABLED", "false"
        ).strip().lower() in ("true", "1", "yes")
        self.GAP_LOCAL_IPC_SOCKET: str = _env("GAP_LOCAL_IPC_SOCKET", "").strip()
        self.AUTH_ED25519_PRIVATE_KEY: str = _env(
            "AUTH_ED25519_PRIVATE_KEY", ""
        ).strip()
        self.AUTH_JWT_KEY_ID: str = (
            _env("AUTH_JWT_KEY_ID", "infitrans-jwt-ed25519-v1").strip()
            or "infitrans-jwt-ed25519-v1"
        )
        self.AUTH_JWT_ISSUER: str = (
            _env("AUTH_JWT_ISSUER", "did:web:infitrans.local").strip()
            or "did:web:infitrans.local"
        )
        self.AUTH_JWT_AUDIENCE: str = (
            _env("AUTH_JWT_AUDIENCE", "infitrans-api").strip()
            or "infitrans-api"
        )
        self.AUTH_ACCEPT_LEGACY_HS256: bool = _env(
            "AUTH_ACCEPT_LEGACY_HS256", "false"
        ).strip().lower() in ("true", "1", "yes")
        self.GAP_DISABLE_INTROSPECTION: bool = _env(
            "GAP_DISABLE_INTROSPECTION",
            "true"
            if _env("APP_ENV", "development").strip().lower() in ("production", "prod")
            else "false",
        ).strip().lower() in ("true", "1", "yes")

    def validate(self) -> list[str]:
        """Return fatal misconfigurations for the current APP_ENV.

        Called at startup. In production a weak signing key is fatal: either
        AUTH_ED25519_PRIVATE_KEY (preferred EdDSA JWT key) or a strong
        SECRET_KEY must be configured, and AUTH_ACCEPT_LEGACY_HS256=true is
        rejected whenever SECRET_KEY is weak.
        """
        problems: list[str] = []
        is_prod = self.APP_ENV in ("production", "prod")

        secret_is_weak = (
            self.SECRET_KEY in _WEAK_SECRET_KEYS or len(self.SECRET_KEY) < 32
        )
        ed25519_key_raw = (self.AUTH_ED25519_PRIVATE_KEY or "").strip()
        ed25519_valid = False
        if ed25519_key_raw:
            try:
                from app.agent.gap_crypto import load_ed25519_signing_key

                load_ed25519_signing_key(ed25519_key_raw)
                ed25519_valid = True
            except Exception as exc:
                ed_err = f"AUTH_ED25519_PRIVATE_KEY is invalid: {exc}"
                problems.append(ed_err) if is_prod else _warn(ed_err)

        # Legacy HS256 is gated explicitly by AUTH_ACCEPT_LEGACY_HS256, while SECRET_KEY
        # is ALWAYS required to be strong in production (used for webhook HMAC-SHA256 too).
        if self.AUTH_ACCEPT_LEGACY_HS256 and secret_is_weak:
            legacy_msg = (
                "AUTH_ACCEPT_LEGACY_HS256=true is forbidden when SECRET_KEY is a "
                "known default or shorter than 32 characters."
            )
            problems.append(legacy_msg) if is_prod else _warn(legacy_msg)

        if secret_is_weak:
            msg = (
                "SECRET_KEY is a known default or shorter than 32 characters "
                "(required for webhook HMAC signing and session integrity). "
                "Generate one with: "
                "python3 -c 'import secrets; print(secrets.token_urlsafe(64))'"
            )
            problems.append(msg) if is_prod else _warn(msg)

        if not ed25519_key_raw and secret_is_weak and not ed25519_valid:
            ed_missing_msg = (
                "Configure AUTH_ED25519_PRIVATE_KEY alongside a strong SECRET_KEY."
            )
            problems.append(ed_missing_msg) if is_prod else _warn(ed_missing_msg)

        if self.GAP_CONNECTOR_AUTH_SECRET:
            sec = self.GAP_CONNECTOR_AUTH_SECRET
            is_weak_gap_secret = (
                sec in _WEAK_SECRET_KEYS
                or sec.lower() in _WEAK_SECRET_KEYS
                or len(sec) < 32
                or len(set(sec)) < 4
            )
            if is_weak_gap_secret:
                gap_msg = (
                    "GAP_CONNECTOR_AUTH_SECRET is weak or shorter than 32 characters. "
                    "Generate one with: "
                    "python3 -c 'import secrets; print(secrets.token_urlsafe(48))'"
                )
                problems.append(gap_msg) if is_prod else _warn(gap_msg)

        if self.GAP_ENABLED:
            if is_prod and not self.GAP_CONNECTOR_AUTH_SECRET:
                problems.append(
                    "GAP_CONNECTOR_AUTH_SECRET must be set when GAP_ENABLED is true in production."
                )

            approval_pub_bytes: bytes | None = None
            raw_apr_pub = (self.GAP_APPROVAL_PUBKEY or "").strip()
            if not raw_apr_pub:
                apr_msg = (
                    "GAP_APPROVAL_PUBKEY must be configured separately from the receipt signing key "
                    "when GAP_ENABLED is true."
                )
                problems.append(apr_msg) if is_prod else _warn(apr_msg)
            else:
                try:
                    approval_pub_bytes = _validate_gap_ed25519_pubkey(raw_apr_pub)
                except Exception as exc:
                    apr_err = f"GAP_APPROVAL_PUBKEY is not a valid Ed25519 public key: {exc}"
                    problems.append(apr_err) if is_prod else _warn(apr_err)

            receipt_pub_bytes: bytes | None = None
            raw_rec_priv = (self.GAP_RECEIPT_SIGNING_KEY or "").strip()
            if not raw_rec_priv:
                rec_missing_msg = (
                    "GAP_RECEIPT_SIGNING_KEY must be configured as a persistent Ed25519 signing key "
                    "when GAP_ENABLED is true in production."
                )
                problems.append(rec_missing_msg) if is_prod else _warn(rec_missing_msg)
            else:
                try:
                    receipt_pub_bytes = _validate_gap_ed25519_privkey(raw_rec_priv)
                except Exception as exc:
                    rec_err = f"GAP_RECEIPT_SIGNING_KEY is invalid: {exc}"
                    problems.append(rec_err) if is_prod else _warn(rec_err)

            if (
                approval_pub_bytes is not None
                and receipt_pub_bytes is not None
                and approval_pub_bytes == receipt_pub_bytes
            ):
                same_key_msg = (
                    "GAP_APPROVAL_PUBKEY must not equal the GAP_RECEIPT_SIGNING_KEY public key."
                )
                problems.append(same_key_msg) if is_prod else _warn(same_key_msg)

        if is_prod and self.MINIO_ACCESS_KEY == "minioadmin":
            problems.append("MINIO_ACCESS_KEY is still the default 'minioadmin'.")
        if is_prod and self.MINIO_SECRET_KEY == "minioadmin":
            problems.append("MINIO_SECRET_KEY is still the default 'minioadmin'.")
        if is_prod and self.SURREALDB_USER == "root" and self.SURREALDB_PASS == "root":
            problems.append(
                "SURREALDB_USER/SURREALDB_PASS are using default 'root'/'root' credentials in production."
            )
        elif self.SURREALDB_USER == "root" and self.SURREALDB_PASS == "root":
            _warn("SurrealDB is using default root credentials.")
        if is_prod and "*" in self.CORS_ORIGINS:
            problems.append("CORS_ORIGINS must not be '*' in production.")

        if self.GAP_GATEWAY_URL:
            try:
                _validate_gap_gateway_url(self.GAP_GATEWAY_URL)
            except Exception as exc:
                gw_msg = f"GAP_GATEWAY_URL is invalid: {exc}"
                problems.append(gw_msg) if is_prod else _warn(gw_msg)

        if self.GAP_LOCAL_IPC_ENABLED and not str(self.GAP_LOCAL_IPC_SOCKET or "").strip():
            ipc_missing = (
                "GAP_LOCAL_IPC_SOCKET must be configured with a unix:// URI when "
                "GAP_LOCAL_IPC_ENABLED is true."
            )
            problems.append(ipc_missing) if is_prod else _warn(ipc_missing)
        elif self.GAP_LOCAL_IPC_SOCKET:
            try:
                _validate_gap_local_ipc_socket(self.GAP_LOCAL_IPC_SOCKET)
            except Exception as exc:
                ipc_msg = f"GAP_LOCAL_IPC_SOCKET is invalid: {exc}"
                problems.append(ipc_msg) if is_prod else _warn(ipc_msg)

        if not (1 <= int(self.GAP_RESPONSE_CACHE_MAX_ENTRIES) <= 1_000_000):
            problems.append(
                "GAP_RESPONSE_CACHE_MAX_ENTRIES must be in 1..1000000."
            )
        if not (1 <= int(self.GAP_RESPONSE_CACHE_TTL_SECS) <= 86_400):
            problems.append("GAP_RESPONSE_CACHE_TTL_SECS must be in 1..86400.")
        if not (1024 <= int(self.GAP_RESPONSE_CACHE_MAX_ENTRY_BYTES) <= 16_777_216):
            problems.append(
                "GAP_RESPONSE_CACHE_MAX_ENTRY_BYTES must be in 1024..16777216."
            )
        if not (1 <= int(self.GAP_CLUSTER_REPLICAS) <= 10_000):
            problems.append("GAP_CLUSTER_REPLICAS must be in 1..10000.")
        if getattr(self, "_op_cache_max_entries_out_of_range", False) or not (
            1 <= int(self.GAP_OPERATION_CACHE_MAX_ENTRIES) <= 1_000_000
        ):
            problems.append(
                "GAP_OPERATION_CACHE_MAX_ENTRIES must be in 1..1000000."
            )

        import math

        from app.agent.gap_protocol import (
            VALID_ROUTER_PQC_TLS_MODES,
            normalize_router_provider,
        )

        try:
            normalize_router_provider(str(self.GAP_ROUTER_PROVIDER or ""))
        except ValueError as exc:
            problems.append(f"GAP_ROUTER_PROVIDER is invalid: {exc}")

        pqc_mode = str(self.GAP_ROUTER_PQC_TLS_MODE or "").strip().lower()
        if pqc_mode not in VALID_ROUTER_PQC_TLS_MODES:
            problems.append(
                f"GAP_ROUTER_PQC_TLS_MODE must be one of {VALID_ROUTER_PQC_TLS_MODES}."
            )

        if getattr(self, "_s1_min_confidence_error", None):
            problems.append(self._s1_min_confidence_error)
        elif self.SYSTEM1_MIN_CONFIDENCE is not None:
            mc = self.SYSTEM1_MIN_CONFIDENCE
            if (
                isinstance(mc, bool)
                or not isinstance(mc, (int, float))
                or not math.isfinite(float(mc))
                or not (0.0 <= float(mc) <= 1.0)
            ):
                problems.append(
                    "SYSTEM1_MIN_CONFIDENCE must be a finite float in [0.0, 1.0]."
                )

        if getattr(self, "_s1_max_len_error", None):
            problems.append(self._s1_max_len_error)
        elif self.SYSTEM1_MAX_LEN is not None:
            ml = self.SYSTEM1_MAX_LEN
            if (
                isinstance(ml, bool)
                or not isinstance(ml, int)
                or not (64 <= ml <= 131_072)
            ):
                problems.append(
                    "SYSTEM1_MAX_LEN must be an integer in 64..=131072."
                )

        from app.agent.gap_protocol import (
            DEFAULT_CUA_MAX_ACTIONS_PER_SESSION,
            DEFAULT_CUA_MAX_SCREENSHOT_BYTES,
            DEFAULT_CUA_SESSION_TIMEOUT_MS,
            MAX_CUA_MAX_ACTIONS_PER_SESSION,
            MAX_CUA_MAX_SCREENSHOT_BYTES,
            MAX_CUA_SESSION_TIMEOUT_MS,
            MIN_CUA_SESSION_TIMEOUT_MS,
            BrowserBranchConfig,
            ComputerBranchConfig,
            ComputerDriverKind,
            CuaIsolationMode,
        )

        for err_attr in (
            "_cua_max_screenshot_bytes_err",
            "_cua_max_actions_err",
            "_cua_session_timeout_err",
        ):
            err_msg = getattr(self, err_attr, None)
            if err_msg:
                problems.append(err_msg)

        cua_max_ss = self.GAP_CUA_MAX_SCREENSHOT_BYTES
        if (
            isinstance(cua_max_ss, bool)
            or not isinstance(cua_max_ss, int)
            or not (1 <= cua_max_ss <= MAX_CUA_MAX_SCREENSHOT_BYTES)
        ):
            problems.append(
                f"GAP_CUA_MAX_SCREENSHOT_BYTES must be in 1..={MAX_CUA_MAX_SCREENSHOT_BYTES}."
            )
            cua_max_ss = DEFAULT_CUA_MAX_SCREENSHOT_BYTES

        cua_max_act = self.GAP_CUA_MAX_ACTIONS_PER_SESSION
        if (
            isinstance(cua_max_act, bool)
            or not isinstance(cua_max_act, int)
            or not (1 <= cua_max_act <= MAX_CUA_MAX_ACTIONS_PER_SESSION)
        ):
            problems.append(
                f"GAP_CUA_MAX_ACTIONS_PER_SESSION must be in 1..={MAX_CUA_MAX_ACTIONS_PER_SESSION}."
            )
            cua_max_act = DEFAULT_CUA_MAX_ACTIONS_PER_SESSION

        cua_timeout = self.GAP_CUA_SESSION_TIMEOUT_MS
        if (
            isinstance(cua_timeout, bool)
            or not isinstance(cua_timeout, int)
            or not (MIN_CUA_SESSION_TIMEOUT_MS <= cua_timeout <= MAX_CUA_SESSION_TIMEOUT_MS)
        ):
            problems.append(
                f"GAP_CUA_SESSION_TIMEOUT_MS must be in {MIN_CUA_SESSION_TIMEOUT_MS}..={MAX_CUA_SESSION_TIMEOUT_MS}."
            )
            cua_timeout = DEFAULT_CUA_SESSION_TIMEOUT_MS

        browser_cdp = str(self.GAP_CUA_BROWSER_CDP_ENDPOINT or "").strip()
        if self.GAP_CUA_BROWSER_ENABLED or browser_cdp or self.GAP_CUA_BROWSER_ALLOWED_HOSTS:
            try:
                BrowserBranchConfig(
                    cdp_endpoint=browser_cdp or ("" if self.GAP_CUA_BROWSER_ENABLED else "wss://127.0.0.1:9222"),
                    allowed_hosts=list(self.GAP_CUA_BROWSER_ALLOWED_HOSTS),
                    model_context_enabled=self.GAP_CUA_MODEL_CONTEXT_ENABLED,
                    allow_screenshots=self.GAP_CUA_ALLOW_SCREENSHOTS,
                    mask_sensitive_fields=self.GAP_CUA_MASK_SENSITIVE_FIELDS,
                    max_screenshot_bytes=cua_max_ss,
                    max_actions_per_session=cua_max_act,
                    session_timeout_ms=cua_timeout,
                ).validate()
            except ValueError as exc:
                problems.append(f"GAP_CUA_BROWSER config invalid: {exc}")

        comp_iso = str(self.GAP_CUA_COMPUTER_ISOLATION or "sandboxed").strip().lower()
        comp_drv = str(self.GAP_CUA_COMPUTER_DRIVER or "sandboxed").strip().lower()
        comp_local = bool(self.GAP_CUA_COMPUTER_ALLOW_LOCAL_DESKTOP)
        if is_prod and (comp_iso == "local_desktop" or comp_local):
            problems.append(
                "local_desktop and GAP_CUA_COMPUTER_ALLOW_LOCAL_DESKTOP=true are forbidden in production (CUA-008)."
            )
        if (
            self.GAP_CUA_COMPUTER_ENABLED
            or self.GAP_CUA_COMPUTER_ALLOWED_APPS
            or comp_iso != "sandboxed"
            or comp_drv != "sandboxed"
            or comp_local
        ):
            try:
                ComputerBranchConfig(
                    isolation=CuaIsolationMode(comp_iso),
                    driver=ComputerDriverKind(comp_drv),
                    allow_local_desktop=self.GAP_CUA_COMPUTER_ALLOW_LOCAL_DESKTOP,
                    allowed_apps=(
                        list(self.GAP_CUA_COMPUTER_ALLOWED_APPS)
                        if (self.GAP_CUA_COMPUTER_ENABLED or self.GAP_CUA_COMPUTER_ALLOWED_APPS)
                        else ["Preview"]
                    ),
                    allow_screenshots=self.GAP_CUA_ALLOW_SCREENSHOTS,
                    mask_sensitive_fields=self.GAP_CUA_MASK_SENSITIVE_FIELDS,
                    max_screenshot_bytes=cua_max_ss,
                    max_actions_per_session=cua_max_act,
                    session_timeout_ms=cua_timeout,
                ).validate(profile="prod" if is_prod else "dev")
            except ValueError as exc:
                problems.append(f"GAP_CUA_COMPUTER config invalid: {exc}")

        from app.agent.gap_protocol import AdaptiveEngineConfig

        for err_attr in (
            "_engine_selectivity_err",
            "_engine_bloom_fpr_err",
            "_engine_max_bloom_bytes_err",
        ):
            err_msg = getattr(self, err_attr, None)
            if err_msg:
                problems.append(err_msg)
        try:
            AdaptiveEngineConfig(
                bloom_semi_join=bool(self.GAP_ENGINE_BLOOM_SEMI_JOIN),
                idempotency_shield=bool(self.GAP_ENGINE_IDEMPOTENCY_SHIELD),
                quantized_vector_mode=str(self.GAP_ENGINE_QUANTIZED_VECTOR_MODE),
                redactor_automaton=bool(self.GAP_ENGINE_REDACTOR_AUTOMATON),
                cedar_bitset_eval=bool(self.GAP_ENGINE_CEDAR_BITSET_EVAL),
                slot_pool_ring=bool(self.GAP_ENGINE_SLOT_POOL_RING),
                semi_join_selectivity_threshold=float(
                    self.GAP_ENGINE_SEMI_JOIN_SELECTIVITY_THRESHOLD
                ),
                bloom_fpr=float(self.GAP_ENGINE_BLOOM_FPR),
                max_bloom_bytes=int(self.GAP_ENGINE_MAX_BLOOM_BYTES),
            ).validate()
        except ValueError as exc:
            problems.append(f"GAP_ENGINE config invalid: {exc}")

        try:
            from app.agent.gap_protocol import (
                A2aRuntimeProfileConfig,
                CostBudgetCap,
                DocsBranchConfig,
                LibreOfficeUnoConfig,
            )

            eff_profile = "prod" if is_prod else "dev"
            A2aRuntimeProfileConfig(
                runtime_profile=str(self.GAP_A2A_RUNTIME_PROFILE),
                fleet_introspection_enabled=bool(self.GAP_A2A_FLEET_INTROSPECTION_ENABLED),
                require_mtls_or_ipc=bool(self.GAP_A2A_REQUIRE_MTLS_OR_IPC),
                max_trust_tier=str(self.GAP_A2A_MAX_TRUST_TIER),
                max_entries=int(self.GAP_A2A_MAX_ENTRIES),
            ).validate(profile=eff_profile)
            if self.GAP_DOCS_ENABLED or self.GAP_DOCS_UNO_ENDPOINT:
                uno = (
                    LibreOfficeUnoConfig(
                        endpoint=str(self.GAP_DOCS_UNO_ENDPOINT),
                        allow_live_write=bool(self.GAP_DOCS_UNO_ALLOW_LIVE_WRITE),
                        allow_loopback_http=bool(self.GAP_DOCS_UNO_ALLOW_LOOPBACK_HTTP),
                    )
                    if self.GAP_DOCS_UNO_ENDPOINT
                    else None
                )
                DocsBranchConfig(
                    kind=str(self.GAP_DOCS_KIND),
                    root_dir=str(self.GAP_DOCS_ROOT_DIR),
                    allow_office_write=bool(self.GAP_DOCS_ALLOW_OFFICE_WRITE),
                    uno_bridge=uno,
                ).validate(profile=eff_profile)
            if int(self.GAP_ARTIFACT_TTL_SECS) <= 0:
                raise ValueError("GAP_ARTIFACT_TTL_SECS must be >= 1")
            CostBudgetCap(
                max_cost_micros=int(self.GAP_TRANSLATION_MAX_COST_MICROS),
                require_approval_above_micros=int(self.GAP_TRANSLATION_APPROVAL_ABOVE_MICROS),
            ).validate()
        except ValueError as exc:
            problems.append(f"GAP v2.2.0 config invalid: {exc}")

        return problems


def validate_production_config(cfg: Settings | None = None) -> list[str]:
    """Run Settings validation (including GAP v2.2.0 M22+M23 A2A/Docs/ArtifactRef/CostBudgetCap/engine/CUA safety checks)."""
    return (cfg or settings).validate()


def _validate_gap_gateway_url(raw_url: str) -> None:
    """Validate GAP_GATEWAY_URL without echoing raw URI/credentials (`INV-15`)."""
    from app.agent.gap_protocol import (
        EndpointScheme,
        EndpointUriError,
        parse_endpoint_uri,
    )

    candidate = raw_url.strip()
    if candidate.lower().startswith("http://"):
        parsed = parse_endpoint_uri("https://" + candidate[7:])
        if parsed.scheme != EndpointScheme.HTTPS:
            raise EndpointUriError("invalid internal http:// gateway target")
        return

    parsed = parse_endpoint_uri(candidate)
    if parsed.scheme not in (
        EndpointScheme.UNIX,
        EndpointScheme.LAN_PQC,
        EndpointScheme.HTTPS,
        EndpointScheme.H3,
        EndpointScheme.GRPC,
    ):
        raise EndpointUriError(
            "unsupported GAP_GATEWAY_URL scheme (expected unix://, lan+pqc://, https://, h3://, grpc://, or dev/docker http://)"
        )


def _validate_gap_local_ipc_socket(raw_sock: str) -> None:
    """Validate GAP_LOCAL_IPC_SOCKET as a safe `unix://` URI (`OPS-052`)."""
    from app.agent.gap_protocol import (
        EndpointScheme,
        EndpointUriError,
        parse_endpoint_uri,
    )

    parsed = parse_endpoint_uri(raw_sock.strip())
    if parsed.scheme != EndpointScheme.UNIX:
        raise EndpointUriError("GAP_LOCAL_IPC_SOCKET must use the unix:// scheme")


def _validate_gap_ed25519_pubkey(raw: str) -> bytes:
    """Parse and validate a configured Ed25519 public key without generating files."""
    import base64
    import re
    from pathlib import Path

    from app.agent.gap_crypto import (
        base64url_decode,
        load_ed25519_pubkey_jwk,
        load_ed25519_pubkey_pem,
    )

    text = raw.strip()
    if not text:
        raise ValueError("public key is empty")
    if (
        "BEGIN PUBLIC KEY" not in text
        and not text.startswith("{")
        and len(text) <= 4096
    ):
        p = Path(text)
        if p.is_file():
            data = p.read_bytes()
            if len(data) > 64 * 1024:
                raise ValueError("public key file exceeds 64 KiB")
            text = data.decode("utf-8").strip()

    if "BEGIN PUBLIC KEY" in text:
        return load_ed25519_pubkey_pem(text)
    if text.startswith("{"):
        return load_ed25519_pubkey_jwk(text)
    if re.fullmatch(r"[0-9a-fA-F]{64}", text):
        return bytes.fromhex(text)
    try:
        dec = base64url_decode(text)
        if len(dec) == 32:
            return dec
    except Exception:
        pass
    try:
        dec_b64 = base64.b64decode(text, validate=True)
        if len(dec_b64) == 32:
            return dec_b64
    except Exception:
        pass
    raise ValueError("unsupported Ed25519 public key format")


def _validate_gap_ed25519_privkey(raw: str) -> bytes:
    """Parse and validate a configured Ed25519 signing key and return its 32-byte pubkey."""
    import base64
    import json
    import re
    from pathlib import Path

    from app.agent.gap_crypto import (
        base64url_decode,
        ed25519_public_key_from_private,
        load_ed25519_privkey_pem,
        load_or_generate_signing_key,
    )

    text = raw.strip()
    if not text:
        raise ValueError("signing key is empty")
    priv: bytes | None = None
    if "BEGIN PRIVATE KEY" in text:
        priv = load_ed25519_privkey_pem(text)
    elif re.fullmatch(r"[0-9a-fA-F]{64}", text):
        priv = bytes.fromhex(text)
    elif text.startswith("{"):
        obj = json.loads(text)
        if not isinstance(obj, dict):
            raise ValueError("JSON signing key must be an object")
        if "d" in obj:
            priv = base64url_decode(str(obj["d"]))
        elif "privateKeyB64" in obj:
            priv = base64.b64decode(str(obj["privateKeyB64"]), validate=True)
    else:
        p = Path(text)
        if p.exists() or p.is_symlink():
            priv, pub = load_or_generate_signing_key(p)
            if len(priv) != 32:
                raise ValueError("loaded private key must be 32 bytes")
            return pub
        try:
            dec = base64url_decode(text)
            if len(dec) == 32:
                priv = dec
        except Exception:
            priv = None
    if priv is None or len(priv) != 32:
        raise ValueError("unsupported or invalid 32-byte Ed25519 signing key")
    return ed25519_public_key_from_private(priv)


def _warn(message: str) -> None:
    import logging

    logging.getLogger(__name__).warning(f"INSECURE CONFIG: {message}")


def _parse_str_list(raw: str) -> list[str]:
    """Parse a comma-separated or JSON array string into trimmed items."""
    text = (raw or "").strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            import json

            parsed = json.loads(text)
            if isinstance(parsed, list):
                return [str(item).strip() for item in parsed if str(item).strip()]
        except Exception:
            pass
    return [part.strip() for part in text.split(",") if part.strip()]


def _parse_bounded_int_attr(
    env_key: str,
    default: int,
    target_obj: object,
    err_attr: str,
) -> int:
    """Parse an integer setting safely without crashing module/Settings init."""
    raw = _env(env_key, str(default)).strip()
    try:
        return int(raw)
    except ValueError:
        setattr(target_obj, err_attr, f"{env_key} must be a valid integer, got {raw!r}.")
        return default


# Singleton instance
settings = Settings()
