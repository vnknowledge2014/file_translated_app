"""SQLite-based translation cache for InfiTrans CLI.

Provides exact-match caching of (source, source_lang, target_lang, model, domain)
→ target translations. Uses Python built-in sqlite3 — zero extra dependencies.

DB location: ~/.infitrans/cache.db  (user-level, persistent across runs)

Schema:
    translation_cache(
        key       TEXT PRIMARY KEY,   -- SHA-256 of source+langs+model+domain
        source    TEXT NOT NULL,
        target    TEXT NOT NULL,
        source_lang TEXT NOT NULL,
        target_lang TEXT NOT NULL,
        model     TEXT NOT NULL,
        domain    TEXT NOT NULL,
        created_at TEXT NOT NULL      -- ISO-8601 UTC
    )

Future: fuzzy/vector search via SurrealDB when integrating with OmniUltraAgent_Kit.
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

# Default DB path: ~/.infitrans/cache.db
_DEFAULT_DB_DIR = Path.home() / ".infitrans"
_DEFAULT_DB_PATH = _DEFAULT_DB_DIR / "cache.db"

_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS translation_cache (
    key         TEXT PRIMARY KEY,
    source      TEXT NOT NULL,
    target      TEXT NOT NULL,
    source_lang TEXT NOT NULL,
    target_lang TEXT NOT NULL,
    model       TEXT NOT NULL,
    domain      TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_lookup
    ON translation_cache (source_lang, target_lang, model, domain);
"""


def _make_key(source: str, source_lang: str, target_lang: str, model: str, domain: str) -> str:
    """Generate a deterministic SHA-256 cache key."""
    raw = f"{source}\x00{source_lang}\x00{target_lang}\x00{model}\x00{domain}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class TranslationCache:
    """Lightweight SQLite cache for translated segments.

    Thread-safe for single-process use (SQLite WAL mode).
    All operations are synchronous — wrap in asyncio.to_thread() if needed.

    Usage:
        cache = TranslationCache()
        cache.init_db()

        hit = cache.get("Hello", "en", "vi", "gemma4:31b", "general")
        if hit:
            translated = hit
        else:
            translated = llm_translate(...)
            cache.set("Hello", translated, "en", "vi", "gemma4:31b", "general")
    """

    def __init__(self, db_path: str | Path | None = None):
        """Initialise cache pointing to given DB file.

        Args:
            db_path: Path to SQLite DB file. Defaults to ~/.infitrans/cache.db.
        """
        self.db_path = Path(db_path) if db_path else _DEFAULT_DB_PATH
        # Use thread-local storage so each thread gets its own connection.
        # Sharing a single sqlite3.Connection across threads causes SIGSEGV
        # in the C extension even with check_same_thread=False.
        self._local = threading.local()

    # ── Lifecycle ──

    def init_db(self) -> None:
        """Create DB directory and table if they don't exist.

        Safe to call multiple times (idempotent).
        """
        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = self._get_conn()
            conn.executescript(_CREATE_TABLE_SQL)
            conn.commit()
            logger.debug(f"Translation cache ready at {self.db_path}")
        except Exception as e:
            logger.warning(f"Cache init failed (non-fatal): {e}")

    def close(self) -> None:
        """Close DB connection for the current thread."""
        conn = getattr(self._local, 'conn', None)
        if conn:
            conn.close()
            self._local.conn = None

    # ── CRUD ──

    def get(
        self,
        source: str,
        source_lang: str,
        target_lang: str,
        domain: str,
        model: str,
    ) -> str | None:
        """Look up an exact cached translation.

        Args:
            source: Source text segment.
            source_lang: ISO 639-1 source language code.
            target_lang: ISO 639-1 target language code.
            domain: Translation domain.
            model: LLM model name.

        Returns:
            Cached target text, or None on cache miss.
        """
        try:
            key = _make_key(source, source_lang, target_lang, model, domain)
            conn = self._get_conn()
            row = conn.execute(
                "SELECT target FROM translation_cache WHERE key = ?", (key,)
            ).fetchone()
            if row:
                logger.debug(f"Cache HIT for: {source[:40]!r}")
                return row[0]
        except Exception as e:
            logger.debug(f"Cache get failed (non-fatal): {e}")
        return None

    def set(
        self,
        source: str,
        target: str,
        source_lang: str,
        target_lang: str,
        domain: str,
        model: str,
    ) -> None:
        """Upsert a translation into the cache.

        Args:
            source: Source text segment.
            target: Translated target text.
            source_lang: ISO 639-1 source language code.
            target_lang: ISO 639-1 target language code.
            domain: Translation domain.
            model: LLM model name.
        """
        try:
            key = _make_key(source, source_lang, target_lang, model, domain)
            now = datetime.now(timezone.utc).isoformat()
            conn = self._get_conn()
            conn.execute(
                """
                INSERT INTO translation_cache
                    (key, source, target, source_lang, target_lang, model, domain, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    target = excluded.target,
                    created_at = excluded.created_at
                """,
                (key, source, target, source_lang, target_lang, model, domain, now),
            )
            conn.commit()
            logger.debug(f"Cache SET for: {source[:40]!r}")
        except Exception as e:
            logger.debug(f"Cache set failed (non-fatal): {e}")

    def stats(self) -> dict:
        """Return basic cache statistics."""
        try:
            conn = self._get_conn()
            total = conn.execute("SELECT COUNT(*) FROM translation_cache").fetchone()[0]
            by_domain = conn.execute(
                "SELECT domain, COUNT(*) FROM translation_cache GROUP BY domain"
            ).fetchall()
            return {
                "total": total,
                "db_path": str(self.db_path),
                "by_domain": dict(by_domain),
            }
        except Exception as e:
            return {"error": str(e)}

    # ── Internal ──

    def _get_conn(self) -> sqlite3.Connection:
        """Return (or create) a per-thread connection with WAL mode.

        Each thread gets its own sqlite3.Connection via threading.local(),
        preventing SIGSEGV from concurrent access to a shared connection.
        """
        conn = getattr(self._local, 'conn', None)
        if conn is None:
            conn = sqlite3.connect(
                str(self.db_path),
                check_same_thread=True,  # Enforce per-thread safety
                timeout=10,
            )
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            self._local.conn = conn
        return conn


# Module-level singleton — shared across the process lifetime
_cache: TranslationCache | None = None


def get_cache(db_path: str | Path | None = None) -> TranslationCache:
    """Return the process-level default cache singleton, or a dedicated instance when db_path is specified."""
    if db_path is not None:
        return TranslationCache(db_path)
    global _cache
    if _cache is None:
        _cache = TranslationCache(None)
    return _cache
