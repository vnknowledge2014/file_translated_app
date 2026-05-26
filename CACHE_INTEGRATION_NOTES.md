# Cache Integration Notes — SurrealDB Shared Cache

> This document describes the translation cache that was removed from infitrans
> during the CLI extraction. It is intended as a reference for future re-integration
> with OmniUltraAgent_Kit's shared SurrealDB instance.

## 1. Original Schema

The `translation_cache` table stored exact and fuzzy translation matches:

```sql
DEFINE TABLE translation_cache SCHEMAFULL;

DEFINE FIELD source       ON translation_cache TYPE string;
DEFINE FIELD target       ON translation_cache TYPE string;
DEFINE FIELD source_lang  ON translation_cache TYPE string;
DEFINE FIELD target_lang  ON translation_cache TYPE string;
DEFINE FIELD model        ON translation_cache TYPE string;
DEFINE FIELD domain       ON translation_cache TYPE string;
DEFINE FIELD embedding    ON translation_cache TYPE array<float>;

-- Unique key: SHA-256 hash of {source}_{source_lang}_{target_lang}_{model}_{domain}
-- Record ID format: translation_cache:{sha256_hash}

DEFINE INDEX idx_exact ON translation_cache
  COLUMNS source, source_lang, target_lang, model, domain UNIQUE;

DEFINE INDEX idx_lang_domain ON translation_cache
  COLUMNS source_lang, target_lang, domain;
```

## 2. Method Interfaces

Three methods in `Translator` class need to be re-implemented when cache is restored:

### `_init_cache() → None`

Called once before processing batches. Should establish DB connection or verify table exists.

```python
async def _init_cache(self):
    """Initialize shared SurrealDB cache connection."""
    # Connect to Kit's shared SurrealDB instance
    # Namespace: "translate", Table: "translation_cache"
    pass
```

### `_get_cached_translation(source, source_lang, target_lang, domain) → (str | None, list[dict])`

Two-phase lookup:
1. **Exact match**: Query by (source, source_lang, target_lang, model, domain) → return `(target, [])`
2. **Fuzzy match**: If no exact match and fuzzy cache is enabled, generate embedding for source text and perform vector similarity search → return `(None, [fuzzy_matches])`

```python
async def _get_cached_translation(
    self, source: str, source_lang: str, target_lang: str, domain: str
) -> tuple[str | None, list[dict]]:
    # 1. Exact match
    result = await db.query(
        "SELECT target FROM translation_cache "
        "WHERE source = $source AND source_lang = $source_lang "
        "AND target_lang = $target_lang AND model = $model "
        "AND domain = $domain LIMIT 1",
        {"source": source, "source_lang": source_lang,
         "target_lang": target_lang, "model": self.model, "domain": domain}
    )
    if result:
        return result[0]["target"], []

    # 2. Fuzzy match (vector search)
    query_embedding = await self.client.generate_embedding(
        model=EMBEDDING_MODEL, prompt=source
    )
    fuzzy = await db.query(
        "SELECT source, target, "
        "vector::similarity::cosine(embedding, $qe) AS sim "
        "FROM translation_cache "
        "WHERE source_lang = $sl AND target_lang = $tl AND domain = $d "
        "AND sim > 0.8 ORDER BY sim DESC LIMIT 3",
        {"qe": query_embedding, "sl": source_lang, "tl": target_lang, "d": domain}
    )
    return None, fuzzy
```

### `_set_cached_translation(source, target, source_lang, target_lang, domain) → None`

Upsert translation with optional embedding:

```python
async def _set_cached_translation(
    self, source: str, target: str,
    source_lang: str, target_lang: str, domain: str
):
    import hashlib
    raw_key = f"{source}_{source_lang}_{target_lang}_{self.model}_{domain}"
    key_hash = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
    record_id = f"translation_cache:{key_hash}"

    data = {
        "source": source, "target": target,
        "source_lang": source_lang, "target_lang": target_lang,
        "model": self.model, "domain": domain,
    }

    # Optional: generate embedding for fuzzy search
    embedding = await self.client.generate_embedding(
        model=EMBEDDING_MODEL, prompt=source
    )
    if embedding:
        data["embedding"] = embedding

    await db.query("UPSERT type::record($id) CONTENT $data",
                   {"id": record_id, "data": data})
```

## 3. Vector Search Specification

| Parameter | Value |
|-----------|-------|
| Embedding model | `snowflake-arctic-embed2:568m` (via Ollama) |
| Similarity metric | Cosine similarity |
| Threshold | 0.8 (reject below) |
| Top-K matches | 3 |
| Injection method | Append fuzzy matches to system prompt as "TRANSLATION MEMORY" section |

## 4. Kit Integration Path

When integrating with OmniUltraAgent_Kit:

1. **Shared DB**: Use Kit's SurrealDB instance at `db/surreal.rs`
2. **Namespace**: `translate`
3. **Database**: `shared` (or Kit's default DB)
4. **Table**: `translation_cache`
5. **Connection**: Re-use Kit's DB connection pool instead of creating a new one
6. **Embedding**: Use Kit's embedding service if available, fallback to Ollama

### Integration Steps

1. Add `surrealdb` to `pyproject.toml` dependencies
2. Create `infitrans/cache.py` implementing the 3 methods above
3. Inject cache instance into `Translator.__init__()` as optional parameter
4. In Kit's tool invocation, pass `--cache-url ws://localhost:8000/rpc` to enable

## 5. Glossary Schema (Future)

For shared glossary storage in SurrealDB:

```sql
DEFINE TABLE translation_glossary SCHEMAFULL;

DEFINE FIELD source_text  ON translation_glossary TYPE string;
DEFINE FIELD target_text  ON translation_glossary TYPE string;
DEFINE FIELD context      ON translation_glossary TYPE option<string>;
DEFINE FIELD source_lang  ON translation_glossary TYPE string;
DEFINE FIELD target_lang  ON translation_glossary TYPE string;
DEFINE FIELD domain       ON translation_glossary TYPE string;

DEFINE INDEX idx_glossary_lookup ON translation_glossary
  COLUMNS source_text, source_lang, target_lang, domain UNIQUE;
```

This would allow Kit agents to maintain a centralized glossary database instead of
passing CSV files per-invocation.
