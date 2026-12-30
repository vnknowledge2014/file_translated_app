"""Application configuration loaded from .env file and environment variables.

Priority: environment variables > .env file > defaults.
No external dependencies (no python-dotenv needed).
"""

import logging
import math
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


def _env(key: str, default: str) -> str:
    """Get env var with default."""
    return os.environ.get(key, default)


def _env_int(key: str, default: int) -> int:
    """Get env var as int with default."""
    return int(os.environ.get(key, str(default)))


def _env_float(key: str, default: float) -> float:
    """Get env var as float with default."""
    return float(os.environ.get(key, str(default)))


def _env_bool(key: str, default: bool) -> bool:
    """Get env var as bool with default."""
    default_str = "true" if default else "false"
    return os.environ.get(key, default_str).strip().lower() in ("true", "1", "yes")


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

        # ── Language & Domain ──
        self.SOURCE_LANG: str = _env("SOURCE_LANG", "auto")
        self.TARGET_LANG: str = _env("TARGET_LANG", "en")
        self.DEFAULT_DOMAIN: str = _env("DEFAULT_DOMAIN", "general")

        # ── Model ──
        # Default model aligned across CLI & Backend (override via MODEL env var or --model).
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
        # 16384 tokens = sufficient for large document batches; Gemma4 supports up to 128k
        self.TRANSLATION_NUM_CTX: int = _env_int("TRANSLATION_NUM_CTX", 16384)
        self.TRANSLATION_MAX_RETRIES: int = _env_int("TRANSLATION_MAX_RETRIES", 3)
        # Maximum tokens a single completion may produce. Distinct from
        # TRANSLATION_NUM_CTX, which sizes the *input* context window.
        self.MAX_OUTPUT_TOKENS: int = _env_int("MAX_OUTPUT_TOKENS", 8192)
        self.MAX_CONCURRENT_BATCHES: int = _env_int("MAX_CONCURRENT_BATCHES", 5)
        self.AUTO_GLOSSARY_ENABLED: bool = _env(
            "AUTO_GLOSSARY_ENABLED", "true"
        ).lower() in ("true", "1", "yes")
        self.AUTO_GLOSSARY_MIN_BATCHES: int = _env_int("AUTO_GLOSSARY_MIN_BATCHES", 2)

        # ── LLM Inference Parameters ──
        self.TOP_K: int = _env_int("TOP_K", 20)
        self.TOP_P: float = _env_float("TOP_P", 0.7)
        self.REPETITION_PENALTY: float = _env_float("REPETITION_PENALTY", 1.05)

        # ── Vision pipeline (PDF + images) ──
        # Model used to read pages. Must have the "vision" capability.
        self.MODEL_VISION: str = _env("MODEL_VISION", "gemma4:31b-cloud")
        if self.LLM_BACKEND == "ollama" and self.MODEL_VISION.endswith(":cloud"):
            logger.warning(
                "MODEL_VISION='%s' is a cloud model but LLM_BACKEND='ollama'. "
                "Ensure Ollama Cloud proxy is configured or configure a local vision model via infitrans config set MODEL_VISION.",
                self.MODEL_VISION,
            )
        # Render resolution. 200 suits cloud models; 150 for local ones, which
        # are markedly slower on large images.
        self.VISION_DPI: int = _env_int("VISION_DPI", 200)
        # Font used to typeset translations. Must cover the target script — a
        # Latin-only face renders Vietnamese diacritics and CJK as blanks.
        self.VISION_FONT_PATH: str = _env("VISION_FONT_PATH", "")
        # How a page is rebuilt:
        #   auto       — measured per document: images and scans go to
        #                regenerate (no separable artwork to preserve),
        #                born-digital PDFs to measure (exact geometry worth
        #                keeping). See engine/classify.py for the evidence.
        #   regenerate — the model rebuilds the page as HTML, which is then
        #                rendered back. Handles the length difference between
        #                dense CJK source and a longer target by reflowing.
        #   measure    — text is replaced inside the original boxes. Keeps the
        #                source pixel-faithful, but can only shrink type to fit.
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
        # Headless Chromium used to render the regenerated HTML. Auto-detected.
        self.REGENERATE_BROWSER: str = _env("REGENERATE_BROWSER", "")
        # Persist redline pixel-diff overlay PNG(s) alongside visual outputs when enabled.
        self.SAVE_REDLINE_DIFF: bool = _env(
            "SAVE_REDLINE_DIFF", "false"
        ).strip().lower() in ("true", "1", "yes")
        self.DOM_AUDIT_TIMEOUT_SECS: int = _env_int("DOM_AUDIT_TIMEOUT_SECS", 60)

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
            p = p[2:] if p.startswith("./") else p
            return str(_project_root / p)

        self.TEMP_DIR: str = _resolve_path(_env("TEMP_DIR", "./temp"))
        self.OUTPUT_DIR: str = _resolve_path(_env("OUTPUT_DIR", "./output"))

        # ── File Limits ──
        self.MAX_FILE_SIZE: int = _env_int("MAX_FILE_SIZE", 50 * 1024 * 1024)  # 50MB

        # ── Supported File Types ──
        self.SUPPORTED_TYPES: set[str] = {
            "docx", "xlsx", "pptx", "epub", "md", "txt", "csv",
            "pdf", "png", "jpg", "jpeg", "webp", "tiff",
            "svg", "html", "htm",
        }

        # ── System-1 Calibrated Decision Engine (Laya ONNX / OpenJev API) ──
        # Backend options: "auto" (use OpenJev if SYSTEM1_URL set, else ONNX if
        # SYSTEM1_ONNX_PATH set, else offline heuristic), "openjev", "onnx", "off".
        self.SYSTEM1_BACKEND: str = _env("SYSTEM1_BACKEND", "auto").strip().lower()
        self.SYSTEM1_URL: str = _env("SYSTEM1_URL", "").strip()
        self.SYSTEM1_API_KEY: str = _env("SYSTEM1_API_KEY", "").strip()
        self.SYSTEM1_MODEL: str = _env("SYSTEM1_MODEL", "openjev-latest").strip()
        self.SYSTEM1_ONNX_PATH: str = _env("SYSTEM1_ONNX_PATH", "").strip()
        self.SYSTEM1_WEIGHT: float = _env_float("SYSTEM1_WEIGHT", 0.6)
        self.SYSTEM1_TIMEOUT: float = _env_float("SYSTEM1_TIMEOUT", 5.0)

        # ── Native GraphProtocol (GAP v2.0.1, Milestone M21, pure native connector) ──
        self.GAP_ENABLED: bool = _env_bool("GAP_ENABLED", True)
        self.GAP_GATEWAY_URL: str = _env("GAP_GATEWAY_URL", "").strip()
        self.GAP_GATEWAY_TOKEN: str = _env("GAP_GATEWAY_TOKEN", "").strip()
        self.GAP_CONNECTOR_ID: str = _env("GAP_CONNECTOR_ID", "infitrans-cli").strip() or "infitrans-cli"
        self.GAP_MAX_IN_FLIGHT: int = _env_int("GAP_MAX_IN_FLIGHT", 8)
        self.GAP_MAX_HOPS: int = _env_int("GAP_MAX_HOPS", 4)
        self.GAP_RECEIPT_ENABLED: bool = _env_bool("GAP_RECEIPT_ENABLED", False)
        self.GAP_SIGNING_KEY_PATH: str = _env("GAP_SIGNING_KEY_PATH", "").strip()
        self.GAP_RECEIPT_ISSUER: str = (
            _env("GAP_RECEIPT_ISSUER", "did:web:infitrans.local").strip()
            or "did:web:infitrans.local"
        )
        self.GAP_RECEIPT_KEY_ID: str = (
            _env("GAP_RECEIPT_KEY_ID", "infitrans-ed25519-v1").strip()
            or "infitrans-ed25519-v1"
        )
        self.GAP_SPOTLIGHT_UNTRUSTED: bool = _env_bool("GAP_SPOTLIGHT_UNTRUSTED", False)
        self.GAP_RESPONSE_CACHE_ENABLED: bool = _env_bool("GAP_RESPONSE_CACHE_ENABLED", False)
        self.GAP_CLUSTER_REPLICAS: int = max(1, min(10_000, _env_int("GAP_CLUSTER_REPLICAS", 1)))
        self.GAP_LOCAL_IPC_SOCKET: str = _env("GAP_LOCAL_IPC_SOCKET", "").strip()

        gap_framing = _env("GAP_FRAMING", "auto").strip().lower() or "auto"
        if gap_framing not in ("auto", "json", "binary"):
            raise ValueError(
                f"Invalid GAP_FRAMING={gap_framing!r}; expected one of 'auto', 'json', 'binary'"
            )
        self.GAP_FRAMING: str = gap_framing

        gap_topology = _env("GAP_RUNTIME_TOPOLOGY", "work_stealing").strip().lower() or "work_stealing"
        if gap_topology not in ("work_stealing", "thread_per_core"):
            raise ValueError(
                f"Invalid GAP_RUNTIME_TOPOLOGY={gap_topology!r}; expected 'work_stealing' or 'thread_per_core'"
            )
        self.GAP_RUNTIME_TOPOLOGY: str = gap_topology
        self.GAP_OPERATION_CACHE_ENABLED: bool = _env_bool("GAP_OPERATION_CACHE_ENABLED", True)
        self.GAP_PRE_PARSE_RESPONSE_CACHE: bool = _env_bool("GAP_PRE_PARSE_RESPONSE_CACHE", True)

        from infitrans.engine.gap_protocol import (
            VALID_ROUTER_PQC_TLS_MODES,
            normalize_router_provider,
        )

        raw_router_provider = _env("GAP_ROUTER_PROVIDER", "disabled").strip() or "disabled"
        self.GAP_ROUTER_PROVIDER: str = normalize_router_provider(raw_router_provider)

        raw_pqc_mode = _env("GAP_ROUTER_PQC_TLS_MODE", "hybrid_preferred").strip().lower() or "hybrid_preferred"
        if raw_pqc_mode not in VALID_ROUTER_PQC_TLS_MODES:
            raise ValueError(
                f"Invalid GAP_ROUTER_PQC_TLS_MODE={raw_pqc_mode!r}; expected one of {VALID_ROUTER_PQC_TLS_MODES}"
            )
        self.GAP_ROUTER_PQC_TLS_MODE: str = raw_pqc_mode

        raw_min_conf = _env("SYSTEM1_MIN_CONFIDENCE", "").strip()
        if not raw_min_conf:
            self.SYSTEM1_MIN_CONFIDENCE: float | None = None
        else:
            try:
                parsed_min_conf = float(raw_min_conf)
            except ValueError as exc:
                raise ValueError(
                    f"Invalid SYSTEM1_MIN_CONFIDENCE={raw_min_conf!r}; must be a finite float in [0.0, 1.0]"
                ) from exc
            if not math.isfinite(parsed_min_conf) or not (0.0 <= parsed_min_conf <= 1.0):
                raise ValueError(
                    f"Invalid SYSTEM1_MIN_CONFIDENCE={raw_min_conf!r}; must be finite and within [0.0, 1.0]"
                )
            self.SYSTEM1_MIN_CONFIDENCE = parsed_min_conf

        raw_max_len = _env("SYSTEM1_MAX_LEN", "").strip()
        if not raw_max_len:
            self.SYSTEM1_MAX_LEN: int | None = None
        else:
            try:
                parsed_max_len = int(raw_max_len)
            except ValueError as exc:
                raise ValueError(
                    f"Invalid SYSTEM1_MAX_LEN={raw_max_len!r}; must be an integer in 64..=131_072"
                ) from exc
            if not (64 <= parsed_max_len <= 131_072):
                raise ValueError(
                    f"Invalid SYSTEM1_MAX_LEN={raw_max_len!r}; must be in 64..=131_072"
                )
            self.SYSTEM1_MAX_LEN = parsed_max_len

        # ── M19 Computer-Use (CUA-001..CUA-016) ──
        from infitrans.engine.gap_protocol import (
            DEFAULT_CUA_MAX_ACTIONS_PER_SESSION,
            DEFAULT_CUA_MAX_SCREENSHOT_BYTES,
            DEFAULT_CUA_SESSION_TIMEOUT_MS,
            MAX_CUA_MAX_ACTIONS_PER_SESSION,
            MAX_CUA_MAX_SCREENSHOT_BYTES,
            MAX_CUA_SESSION_TIMEOUT_MS,
            MIN_CUA_SESSION_TIMEOUT_MS,
            ComputerDriverKind,
            CuaIsolationMode,
        )

        self.GAP_CUA_BROWSER_ENABLED: bool = _env_bool("GAP_CUA_BROWSER_ENABLED", False)
        self.GAP_CUA_BROWSER_CDP_ENDPOINT: str = (
            _env(
                "GAP_CUA_BROWSER_CDP_ENDPOINT",
                "ws://127.0.0.1:9222/devtools/browser/infitrans",
            ).strip()
            or "ws://127.0.0.1:9222/devtools/browser/infitrans"
        )
        raw_hosts = _env("GAP_CUA_BROWSER_ALLOWED_HOSTS", "127.0.0.1:8000,localhost:5173")
        self.GAP_CUA_BROWSER_ALLOWED_HOSTS: list[str] = [
            h.strip() for h in raw_hosts.split(",") if h.strip()
        ]
        self.GAP_CUA_MODEL_CONTEXT_ENABLED: bool = _env_bool("GAP_CUA_MODEL_CONTEXT_ENABLED", True)
        self.GAP_CUA_ALLOW_SCREENSHOTS: bool = _env_bool("GAP_CUA_ALLOW_SCREENSHOTS", False)
        self.GAP_CUA_MASK_SENSITIVE_FIELDS: bool = _env_bool(
            "GAP_CUA_MASK_SENSITIVE_FIELDS", True
        )

        raw_shot_bytes = _env_int("GAP_CUA_MAX_SCREENSHOT_BYTES", DEFAULT_CUA_MAX_SCREENSHOT_BYTES)
        if not (1 <= raw_shot_bytes <= MAX_CUA_MAX_SCREENSHOT_BYTES):
            raise ValueError(
                f"Invalid GAP_CUA_MAX_SCREENSHOT_BYTES={raw_shot_bytes}; expected 1..={MAX_CUA_MAX_SCREENSHOT_BYTES}"
            )
        self.GAP_CUA_MAX_SCREENSHOT_BYTES: int = raw_shot_bytes

        raw_max_actions = _env_int("GAP_CUA_MAX_ACTIONS_PER_SESSION", DEFAULT_CUA_MAX_ACTIONS_PER_SESSION)
        if not (1 <= raw_max_actions <= MAX_CUA_MAX_ACTIONS_PER_SESSION):
            raise ValueError(
                f"Invalid GAP_CUA_MAX_ACTIONS_PER_SESSION={raw_max_actions}; expected 1..={MAX_CUA_MAX_ACTIONS_PER_SESSION}"
            )
        self.GAP_CUA_MAX_ACTIONS_PER_SESSION: int = raw_max_actions

        raw_cua_timeout = _env_int("GAP_CUA_SESSION_TIMEOUT_MS", DEFAULT_CUA_SESSION_TIMEOUT_MS)
        if not (MIN_CUA_SESSION_TIMEOUT_MS <= raw_cua_timeout <= MAX_CUA_SESSION_TIMEOUT_MS):
            raise ValueError(
                f"Invalid GAP_CUA_SESSION_TIMEOUT_MS={raw_cua_timeout}; expected {MIN_CUA_SESSION_TIMEOUT_MS}..={MAX_CUA_SESSION_TIMEOUT_MS}"
            )
        self.GAP_CUA_SESSION_TIMEOUT_MS: int = raw_cua_timeout

        self.GAP_CUA_COMPUTER_ENABLED: bool = _env_bool("GAP_CUA_COMPUTER_ENABLED", False)
        raw_isolation = (
            _env("GAP_CUA_COMPUTER_ISOLATION", CuaIsolationMode.SANDBOXED.value).strip().lower()
            or CuaIsolationMode.SANDBOXED.value
        )
        try:
            CuaIsolationMode(raw_isolation)
        except ValueError as exc:
            raise ValueError(
                f"Invalid GAP_CUA_COMPUTER_ISOLATION={raw_isolation!r}; expected 'sandboxed' or 'local_desktop'"
            ) from exc
        self.GAP_CUA_COMPUTER_ISOLATION: str = raw_isolation

        raw_driver = (
            _env("GAP_CUA_COMPUTER_DRIVER", ComputerDriverKind.SANDBOXED.value).strip().lower()
            or ComputerDriverKind.SANDBOXED.value
        )
        try:
            ComputerDriverKind(raw_driver)
        except ValueError as exc:
            raise ValueError(
                f"Invalid GAP_CUA_COMPUTER_DRIVER={raw_driver!r}; expected sandboxed/mac_os_ax/linux_at_spi/windows_uia"
            ) from exc
        self.GAP_CUA_COMPUTER_DRIVER: str = raw_driver

        self.GAP_CUA_COMPUTER_ALLOW_LOCAL_DESKTOP: bool = _env_bool(
            "GAP_CUA_COMPUTER_ALLOW_LOCAL_DESKTOP", False
        )
        raw_apps = _env("GAP_CUA_COMPUTER_ALLOWED_APPS", "LibreOffice,Preview")
        self.GAP_CUA_COMPUTER_ALLOWED_APPS: list[str] = [
            a.strip() for a in raw_apps.split(",") if a.strip()
        ]

        # ── M21 Adaptive Engine & Zero-Trust Negative-Only Filters (`OPT-001`..`OPT-016`) ──
        self.GAP_ENGINE_BLOOM_SEMI_JOIN: bool = _env_bool("GAP_ENGINE_BLOOM_SEMI_JOIN", True)
        self.GAP_ENGINE_IDEMPOTENCY_SHIELD: bool = _env_bool("GAP_ENGINE_IDEMPOTENCY_SHIELD", True)
        self.GAP_ENGINE_QUANTIZED_VECTOR_MODE: str = (
            _env("GAP_ENGINE_QUANTIZED_VECTOR_MODE", "auto").strip().lower() or "auto"
        )
        self.GAP_ENGINE_REDACTOR_AUTOMATON: bool = _env_bool("GAP_ENGINE_REDACTOR_AUTOMATON", True)
        self.GAP_ENGINE_CEDAR_BITSET_EVAL: bool = _env_bool("GAP_ENGINE_CEDAR_BITSET_EVAL", True)
        self.GAP_ENGINE_SLOT_POOL_RING: bool = _env_bool("GAP_ENGINE_SLOT_POOL_RING", True)
        raw_eng_sel = _env("GAP_ENGINE_SEMI_JOIN_SELECTIVITY_THRESHOLD", "0.2").strip()
        try:
            self.GAP_ENGINE_SEMI_JOIN_SELECTIVITY_THRESHOLD: float = float(raw_eng_sel)
        except ValueError as exc:
            raise ValueError(
                f"Invalid GAP_ENGINE_SEMI_JOIN_SELECTIVITY_THRESHOLD={raw_eng_sel!r}; must be a finite float in [0.0, 1.0]"
            ) from exc
        raw_eng_fpr = _env("GAP_ENGINE_BLOOM_FPR", "0.01").strip()
        try:
            self.GAP_ENGINE_BLOOM_FPR: float = float(raw_eng_fpr)
        except ValueError as exc:
            raise ValueError(
                f"Invalid GAP_ENGINE_BLOOM_FPR={raw_eng_fpr!r}; must be a finite float in [1e-6, 0.5]"
            ) from exc
        self.GAP_ENGINE_MAX_BLOOM_BYTES: int = _env_int("GAP_ENGINE_MAX_BLOOM_BYTES", 262_144)

        # ── GAP v2.2.0 (`M22+M23`): A2A Dual-Tier Profiles, Docs/UNO & ArtifactRef/CostBudgetCap ──
        self.GAP_A2A_RUNTIME_PROFILE: str = (
            _env("GAP_A2A_RUNTIME_PROFILE", "lite").strip().lower() or "lite"
        )
        self.GAP_A2A_FLEET_INTROSPECTION_ENABLED: bool = _env_bool(
            "GAP_A2A_FLEET_INTROSPECTION_ENABLED", False
        )
        self.GAP_A2A_REQUIRE_MTLS_OR_IPC: bool = _env_bool("GAP_A2A_REQUIRE_MTLS_OR_IPC", True)
        self.GAP_A2A_MAX_TRUST_TIER: str = (
            _env("GAP_A2A_MAX_TRUST_TIER", "T1").strip().upper() or "T1"
        )
        self.GAP_A2A_MAX_ENTRIES: int = _env_int("GAP_A2A_MAX_ENTRIES", 256)
        self.GAP_DOCS_ENABLED: bool = _env_bool("GAP_DOCS_ENABLED", False)
        self.GAP_DOCS_KIND: str = _env("GAP_DOCS_KIND", "pdf").strip().lower() or "pdf"
        self.GAP_DOCS_ROOT_DIR: str = _env("GAP_DOCS_ROOT_DIR", ".").strip() or "."
        self.GAP_DOCS_ALLOW_OFFICE_WRITE: bool = _env_bool("GAP_DOCS_ALLOW_OFFICE_WRITE", False)
        self.GAP_DOCS_UNO_ENDPOINT: str = _env("GAP_DOCS_UNO_ENDPOINT", "").strip()
        self.GAP_DOCS_UNO_ALLOW_LIVE_WRITE: bool = _env_bool("GAP_DOCS_UNO_ALLOW_LIVE_WRITE", False)
        self.GAP_DOCS_UNO_ALLOW_LOOPBACK_HTTP: bool = _env_bool(
            "GAP_DOCS_UNO_ALLOW_LOOPBACK_HTTP", False
        )
        self.GAP_ARTIFACT_TTL_SECS: int = _env_int("GAP_ARTIFACT_TTL_SECS", 86_400)
        self.GAP_TRANSLATION_MAX_COST_MICROS: int = _env_int(
            "GAP_TRANSLATION_MAX_COST_MICROS", 5_000_000
        )
        self.GAP_TRANSLATION_APPROVAL_ABOVE_MICROS: int = _env_int(
            "GAP_TRANSLATION_APPROVAL_ABOVE_MICROS", 1_000_000
        )

        env_profile = (_env("GAP_PROFILE", "") or _env("APP_ENV", "dev")).strip().lower()
        eff_profile = "prod" if env_profile in ("prod", "production") else "dev"
        if self.GAP_CUA_BROWSER_ENABLED or self.GAP_CUA_COMPUTER_ENABLED:
            self.validate_cua_config(profile=eff_profile)
        self.validate_engine_config()
        self.validate_v220_config(profile=eff_profile)

    def validate_v220_config(self, *, profile: str = "dev") -> None:
        """Validates GAP v2.2.0 (`M22+M23`) A2A profile, docs/UNO, and artifact/cost settings."""
        from infitrans.engine.gap_protocol import (
            A2aRuntimeProfileConfig,
            CostBudgetCap,
            DocsBranchConfig,
            LibreOfficeUnoConfig,
        )

        A2aRuntimeProfileConfig(
            runtime_profile=self.GAP_A2A_RUNTIME_PROFILE,
            fleet_introspection_enabled=self.GAP_A2A_FLEET_INTROSPECTION_ENABLED,
            require_mtls_or_ipc=self.GAP_A2A_REQUIRE_MTLS_OR_IPC,
            max_trust_tier=self.GAP_A2A_MAX_TRUST_TIER,
            max_entries=self.GAP_A2A_MAX_ENTRIES,
        ).validate(profile=profile)
        if self.GAP_DOCS_ENABLED or self.GAP_DOCS_UNO_ENDPOINT:
            uno = (
                LibreOfficeUnoConfig(
                    endpoint=self.GAP_DOCS_UNO_ENDPOINT,
                    allow_live_write=self.GAP_DOCS_UNO_ALLOW_LIVE_WRITE,
                    allow_loopback_http=self.GAP_DOCS_UNO_ALLOW_LOOPBACK_HTTP,
                )
                if self.GAP_DOCS_UNO_ENDPOINT
                else None
            )
            DocsBranchConfig(
                kind=self.GAP_DOCS_KIND,
                root_dir=self.GAP_DOCS_ROOT_DIR,
                allow_office_write=self.GAP_DOCS_ALLOW_OFFICE_WRITE,
                uno_bridge=uno,
            ).validate(profile=profile)
        if self.GAP_ARTIFACT_TTL_SECS <= 0:
            raise ValueError("GAP_ARTIFACT_TTL_SECS must be >= 1")
        CostBudgetCap(
            max_cost_micros=self.GAP_TRANSLATION_MAX_COST_MICROS,
            require_approval_above_micros=self.GAP_TRANSLATION_APPROVAL_ABOVE_MICROS,
        ).validate()

    def validate_engine_config(self) -> None:
        """Validates M21 `[engine]` adaptive-engine settings fail-closed."""
        from infitrans.engine.gap_protocol import AdaptiveEngineConfig

        AdaptiveEngineConfig(
            bloom_semi_join=bool(self.GAP_ENGINE_BLOOM_SEMI_JOIN),
            idempotency_shield=bool(self.GAP_ENGINE_IDEMPOTENCY_SHIELD),
            quantized_vector_mode=str(self.GAP_ENGINE_QUANTIZED_VECTOR_MODE),
            redactor_automaton=bool(self.GAP_ENGINE_REDACTOR_AUTOMATON),
            cedar_bitset_eval=bool(self.GAP_ENGINE_CEDAR_BITSET_EVAL),
            slot_pool_ring=bool(self.GAP_ENGINE_SLOT_POOL_RING),
            semi_join_selectivity_threshold=float(self.GAP_ENGINE_SEMI_JOIN_SELECTIVITY_THRESHOLD),
            bloom_fpr=float(self.GAP_ENGINE_BLOOM_FPR),
            max_bloom_bytes=int(self.GAP_ENGINE_MAX_BLOOM_BYTES),
        ).validate()

    def validate_cua_config(self, *, profile: str = "dev") -> None:
        """Validates enabled M19 Browser / Computer branch settings fail-closed."""
        from infitrans.engine.gap_protocol import (
            BrowserBranchConfig,
            ComputerBranchConfig,
            ComputerDriverKind,
            CuaIsolationMode,
        )

        if self.GAP_CUA_BROWSER_ENABLED:
            BrowserBranchConfig(
                cdp_endpoint=self.GAP_CUA_BROWSER_CDP_ENDPOINT,
                allowed_hosts=list(self.GAP_CUA_BROWSER_ALLOWED_HOSTS),
                model_context_enabled=self.GAP_CUA_MODEL_CONTEXT_ENABLED,
                allow_screenshots=self.GAP_CUA_ALLOW_SCREENSHOTS,
                max_screenshot_bytes=self.GAP_CUA_MAX_SCREENSHOT_BYTES,
                max_actions_per_session=self.GAP_CUA_MAX_ACTIONS_PER_SESSION,
                mask_sensitive_fields=self.GAP_CUA_MASK_SENSITIVE_FIELDS,
                session_timeout_ms=self.GAP_CUA_SESSION_TIMEOUT_MS,
            ).validate()
        if self.GAP_CUA_COMPUTER_ENABLED:
            ComputerBranchConfig(
                isolation=CuaIsolationMode(self.GAP_CUA_COMPUTER_ISOLATION),
                driver=ComputerDriverKind(self.GAP_CUA_COMPUTER_DRIVER),
                allow_local_desktop=self.GAP_CUA_COMPUTER_ALLOW_LOCAL_DESKTOP,
                allowed_apps=list(self.GAP_CUA_COMPUTER_ALLOWED_APPS),
                allow_screenshots=self.GAP_CUA_ALLOW_SCREENSHOTS,
                max_screenshot_bytes=self.GAP_CUA_MAX_SCREENSHOT_BYTES,
                max_actions_per_session=self.GAP_CUA_MAX_ACTIONS_PER_SESSION,
                mask_sensitive_fields=self.GAP_CUA_MASK_SENSITIVE_FIELDS,
                session_timeout_ms=self.GAP_CUA_SESSION_TIMEOUT_MS,
            ).validate(profile=profile)

    validate_production_config = validate_cua_config


# Singleton instance
settings = Settings()

