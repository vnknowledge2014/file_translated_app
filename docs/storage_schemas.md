# Storage & Database Schemas: SurrealDB v3 & MinIO S3

**Target Repository**: `file_translated_app/backend/app/`  
**Database**: SurrealDB v3.2.4 (WebSocket RPC `ws://127.0.0.1:8000/rpc`, Namespace: `translate`, Database: `mvp`)  
**Object Storage**: MinIO S3 (SSE-C AES-256 Customer Key Encryption, 14-day automated retention)

---

## 1. Storage Architecture Overview

`file_translated_app` utilizes a dual storage tier separating structured transactional metadata from binary document streams:

```mermaid
graph TD
    Client[Client / Ingestion Layer] --> App[FastAPI Application]

    subgraph Metadata & Vector Tier ["SurrealDB v3.2.4 (Multi-Model DB)"]
        App -->|WebSocket RPC| DB[(SurrealDB: translate/mvp)]
        DB --> T1[user & api_key]
        DB --> T2[jobs & job_attempts]
        DB --> T3[segment_reviews]
        DB --> T4[glossary]
        DB --> T5[payment & pending_payment]
        DB --> T6[translation_cache: Vector TM]
    end

    subgraph Binary Object Storage Tier ["MinIO S3 Object Storage"]
        App -->|S3 Protocol + SSE-C| S3[(MinIO Storage)]
        S3 --> B1[Bucket: uploads]
        S3 --> B2[Bucket: outputs]
        Lifecycle[Lifecycle Rule: 14d Auto-Delete] -.-> B1
        Lifecycle -.-> B2
    end
```

---

## 2. SurrealDB v3 Multi-Model Schemas

### 2.1 SurrealDB v3 Idempotent Table Migrations
In SurrealDB v3, querying an undefined table raises a fatal `NotFoundError: The table '<name>' does not exist`. To ensure high availability and self-healing across fresh container spins, `app/database.py` executes idempotent schema initialization at application startup:

```surrealql
DEFINE TABLE IF NOT EXISTS user SCHEMALESS;
DEFINE TABLE IF NOT EXISTS jobs SCHEMALESS;
DEFINE TABLE IF NOT EXISTS job_attempts SCHEMALESS;
DEFINE TABLE IF NOT EXISTS glossary SCHEMALESS;
DEFINE TABLE IF NOT EXISTS translation_cache SCHEMALESS;
DEFINE TABLE IF NOT EXISTS segment_reviews SCHEMALESS;
DEFINE TABLE IF NOT EXISTS payment SCHEMALESS;
DEFINE TABLE IF NOT EXISTS api_key SCHEMALESS;
DEFINE TABLE IF NOT EXISTS pending_payment SCHEMALESS;
```

### 2.2 Complete 9-Table Schema Specification

```mermaid
erDiagram
    user ||--o{ jobs : "owns"
    user ||--o{ api_key : "provisions"
    user ||--o{ payment : "funds"
    user ||--o{ pending_payment : "initiates"
    user ||--o{ glossary : "manages"
    jobs ||--o{ job_attempts : "has_attempt"
    jobs ||--o{ segment_reviews : "has_segment"
    jobs }|..|| translation_cache : "queries TM"

    user {
        record_id id PK
        string username UK
        string wallet_address
        string role
        string plan
        int pages_used_month
        int pages_limit
        datetime plan_expires_at
        datetime usage_reset_date
        bool is_active
        datetime created_at
    }

    jobs {
        record_id id PK
        record_id owner_id FK
        string filename
        string file_type
        string file_path
        string output_path
        string xliff_path
        string status
        float progress
        string progress_message
        string error_message
        int segments_count
        float duration_seconds
        string source_lang
        string target_lang
        string domain
        string webhook_url
        datetime created_at
        datetime updated_at
    }

    job_attempts {
        record_id id PK
        record_id job_id FK
        int attempt_number
        string phase
        string code_generated
        string stderr
        string stdout
        bool success
        float duration_seconds
        string error_message
        datetime created_at
    }

    segment_reviews {
        record_id id PK
        record_id job_id FK
        int index
        string source
        string target
        string edited
        float confidence
        string status
        string location
        datetime created_at
    }

    translation_cache {
        record_id id PK
        string source
        string target
        string source_lang
        string target_lang
        string model
        string domain
        array_float embedding
    }

    payment {
        record_id id PK
        record_id user_id FK
        string wallet_address
        string plan
        float amount_usdc
        string tx_signature UK
        string reference
        datetime verified_at
        int slot
        int block_time
    }

    pending_payment {
        record_id id PK
        string reference UK
        record_id user_id FK
        string wallet_address
        string plan
        float amount
        bool confirmed
        string tx_signature
        datetime created_at
    }

    api_key {
        record_id id PK
        record_id owner_id FK
        string name
        string key_hash
        string key_prefix
        string scope
        int requests_count
        int pages_used
        bool is_active
        datetime created_at
    }

    glossary {
        record_id id PK
        record_id owner_id FK
        string source_lang
        string target_lang
        string domain
        string source_text
        string target_text
        string context
        datetime created_at
    }
```

#### 1. `user` Table
Stores user accounts, Web3 wallet associations, plan tiers, and monthly page consumption quotas.
- `id`: `user:<uuid>` (Record ID, Primary Key)
- `username`: `string` (Unique index `idx_user_username`)
- `wallet_address`: `string | null` (Base58 Solana public key)
- `role`: `string` (`user`, `admin`, `superadmin`)
- `plan`: `string` (`free` [100 pages], `pro` [5000 pages], `enterprise` [unlimited])
- `pages_used_month`: `int` (Current month translated page counter)
- `pages_limit`: `int` (Monthly quota ceiling)
- `plan_expires_at`: `datetime | null` (Lazy expiration date for paid subscriptions)
- `usage_reset_date`: `datetime` (First day of current month for automatic usage reset)
- `is_active`: `bool` (Account status flag)
- `created_at`: `datetime`

#### 2. `jobs` Table
Stores end-to-end document translation job specifications and execution lifecycle states.
- `id`: `jobs:<uuid>` (Record ID, Primary Key)
- `owner_id`: `record<user>` (Foreign key to `user`)
- `filename`: `string` (Original uploaded file name)
- `file_type`: `string` (`docx`, `xlsx`, `pptx`, `epub`, `pdf`, `png`, `jpg`, `jpeg`, `webp`, `tiff`, `txt`, `md`, `csv`)
- `file_path`: `string` (MinIO S3 URI: `s3://uploads/...`)
- `output_path`: `string | null` (MinIO S3 URI: `s3://outputs/...`)
- `xliff_path`: `string | null` (MinIO S3 URI for generated `.xlf` sidecar)
- `status`: `string` (`pending`, `queued`, `extracting`, `translating`, `scoring`, `reconstructing`, `completed`, `failed`)
- `progress`: `float` (0.0 to 1.0)
- `progress_message`: `string`
- `error_message`: `string | null`
- `segments_count`: `int | null`
- `duration_seconds`: `float | null`
- `source_lang`: `string` (ISO 639-1 or `auto`)
- `target_lang`: `string` (ISO 639-1)
- `domain`: `string` (`general`, `it`, `medical`, `legal`, `finance`, `marketing`)
- `webhook_url`: `string | null`
- `created_at`: `datetime`, `updated_at`: `datetime`
- **Indexes**: `idx_jobs_owner` (`owner_id`), `idx_jobs_status` (`status`), `idx_jobs_created` (`created_at`).

#### 3. `job_attempts` Table
Execution history and audit logs for every pipeline retry.
- `id`: `job_attempts:<uuid>`
- `job_id`: `string` (Foreign key to `jobs`)
- `attempt_number`: `int` (1-based sequence)
- `phase`: `string` (`extract`, `translate`, `score`, `reconstruct`, `verify`)
- `code_generated`: `string | null`
- `stderr`: `string | null`, `stdout`: `string | null`
- `success`: `bool`
- `duration_seconds`: `float`
- `error_message`: `string | null`
- `created_at`: `datetime`
- **Indexes**: `idx_attempts_job` (`job_id`).

#### 4. `glossary` Table
Custom user-defined terminology pairs injected into translation prompts.
- `id`: `glossary:<uuid>`
- `owner_id`: `record<user>`
- `source_lang`: `string`, `target_lang`: `string`, `domain`: `string`
- `source_text`: `string`, `target_text`: `string`, `context`: `string`
- `created_at`: `datetime`
- **Indexes**: `idx_glossary_pair` (`source_lang, target_lang, domain`), `idx_glossary_owner` (`owner_id`).

#### 5. `translation_cache` Table (Translation Memory)
Exact-match and semantic vector cache for translated segments.
- `id`: `translation_cache:<sha256>` (Hash of `source + source_lang + target_lang + model + domain`)
- `source`: `string`, `target`: `string`
- `source_lang`: `string`, `target_lang`: `string`
- `model`: `string`, `domain`: `string`
- `embedding`: `array<float>` (1024-dimensional vector from `snowflake-arctic-embed2:568m`)
- **Indexes**: `idx_cache_lookup` (`source, source_lang, target_lang, model, domain`), `idx_cache_lang` (`source_lang, target_lang, domain`).

#### 6. `segment_reviews` Table
Extracted bilingual segments for side-by-side human post-editing and CAT reconstruction.
- `id`: `segment_reviews:<uuid>`
- `job_id`: `string` (Foreign key to `jobs`)
- `index`: `int` (0-based segment position in document)
- `source`: `string` (Original text with `<tagN>` placeholders)
- `target`: `string` (Machine translation with `<tagN>` placeholders)
- `edited`: `string | null` (Human-edited translation override)
- `confidence`: `float` (Heuristic score from 0.0 to 1.0)
- `status`: `string` (`pending`, `approved`, `edited`)
- `location`: `string` (Paragraph or cell coordinate, e.g. `p[4]`, `Sheet1!B12`)
- `created_at`: `datetime`
- **Indexes**: `idx_segments_job` (`job_id`), `idx_segments_status` (`job_id, status`).

#### 7. `payment` Table
Audit ledger of confirmed on-chain Solana SPL USDC payments.
- `id`: `payment:<uuid>`
- `user_id`: `record<user>`
- `wallet_address`: `string`
- `plan`: `string` (`pro`, `enterprise`)
- `amount_usdc`: `float` ($29.0 or $99.0)
- `tx_signature`: `string` (Solana transaction signature, **UNIQUE INDEX** `idx_payment_tx` preventing replay attacks)
- `reference`: `string` (Cryptographic payment reference)
- `verified_at`: `datetime`
- `slot`: `int`, `block_time`: `int`

#### 8. `api_key` Table
Hashed headless integration keys.
- `id`: `api_key:<uuid>`
- `owner_id`: `record<user>`
- `name`: `string`
- `key_hash`: `string` (SHA-256 hash of plaintext key)
- `key_prefix`: `string` (`itk_<scope>_<6-hex>`)
- `scope`: `string` (`read`, `translate`, `admin`)
- `requests_count`: `int`, `requests_limit`: `int | null`
- `pages_used`: `int`, `pages_limit`: `int | null`
- `last_used`: `datetime | null`
- `is_active`: `bool`
- `created_at`: `datetime`
- **Indexes**: `idx_apikey_owner` (`owner_id`).

#### 9. `pending_payment` Table
In-flight payment intent storage with 3600-second TTL.
- `id`: `pending_payment:<uuid>`
- `reference`: `string` (**UNIQUE INDEX** `idx_pending_ref`)
- `user_id`: `record<user>`
- `wallet_address`: `string`
- `plan`: `string`, `amount`: `float`
- `confirmed`: `bool`, `tx_signature`: `string | null`
- `created_at`: `datetime`

### 2.3 Graph Relations & Vector Similarity TM Queries

#### Graph Edges
SurrealDB graph relations link jobs to their execution attempts and segments:
```surrealql
RELATE jobs:job_id->has_attempt->job_attempts:attempt_id;
RELATE jobs:job_id->has_segment->segment_reviews:seg_id;
```

#### Vector Cosine Similarity Search
When `ENABLE_FUZZY_CACHE=true`, source segments are embedded into 1024-dimensional vectors and queried using native SurrealQL vector functions:

```surrealql
SELECT source, target, vector::similarity::cosine(embedding, $query_embedding) AS sim
FROM translation_cache
WHERE source_lang = $source_lang
  AND target_lang = $target_lang
  AND domain = $domain
  AND sim > 0.8
ORDER BY sim DESC
LIMIT 3;
```

---

## 3. MinIO S3 Object Storage Architecture

Managed by `app/storage.py` (`StorageClient`), communicating with MinIO (`MINIO_URL`).

```mermaid
graph TD
    subgraph MinIO Storage Architecture
        subgraph Bucket: uploads
            U1[uploads/3f9a12c4_annual_report.docx]
            U2[uploads/8e2b7a19_contract.pdf]
        end

        subgraph Bucket: outputs
            subgraph Job outputs: outputs/job_uuid_101/
                O1[outputs/job_uuid_101/annual_report_vi.docx]
                X1[outputs/job_uuid_101/annual_report_vi.xlf]
            end
            subgraph XLIFF Imports: outputs/xliff_imports/
                XI1[outputs/xliff_imports/1a2b3c4d_contract_vi.docx]
            end
        end

        Lifecycle[Lifecycle Policy: auto-delete-14d] -.->|Applies to| Bucket: uploads
        Lifecycle -.->|Applies to| Bucket: outputs
        
        SSEC[SSE-C: AES-256 Customer Key] ===>|HTTPS Only| U1
        SSEC ===>|HTTPS Only| O1
    end
```

### 3.1 Bucket Layout & Naming Conventions
1. **`uploads` Bucket**: Raw document uploads.
   - Naming format: `<prefix_8hex>_<safe_filename>`
   - Example: `s3://uploads/3f9a12c4_annual_report.docx`
2. **`outputs` Bucket**: Final translated documents and bilingual XLIFF sidecars.
   - Output document format: `<job_id>/<base_filename>_<target_lang>.<ext>`
   - Example: `s3://outputs/jobs_uuid_101/annual_report_vi.docx`
   - Generated XLIFF format: `<job_id>/<base_filename>_<target_lang>.xlf`
   - Example: `s3://outputs/jobs_uuid_101/annual_report_vi.xlf`
   - Reconstructed XLIFF format: `xliff_imports/<prefix_8hex>_<base_filename>_<target_lang>.<ext>`

### 3.2 SSE-C AES-256 Customer-Key Encryption
- Key configured via `STORAGE_ENCRYPTION_KEY` (base64-encoded 32-byte / 256-bit AES key).
- **Transport Security Guard**: Encryption is only activated if `MINIO_URL` scheme is `https`. If configured over plain HTTP, SSE-C is automatically disabled with a warning log to protect the customer key from plaintext wire exposure.
- Passed natively via MinIO SDK `SseCustomerKey`:
  - `fput_object(bucket, object, file_path, sse=self.sse_key)`
  - `fget_object(bucket, object, file_path, ssec=self.sse_key)`
  - `get_object(bucket, object, ssec=self.sse_key)`

### 3.3 Automated 14-Day Retention Policy
Configured during `StorageClient.init_buckets()` via `minio.lifecycleconfig`:
```python
config = LifecycleConfig([
    Rule(
        "Enabled",
        rule_filter=Filter(prefix=""),
        rule_id=f"auto-delete-{settings.FILE_RETENTION_DAYS}d",
        expiration=Expiration(days=settings.FILE_RETENTION_DAYS),
    )
])
self.client.set_bucket_lifecycle(bucket, config)
```
Applied to both `uploads` and `outputs` buckets to prevent disk exhaustion.

### 3.4 Chunked Streaming & Cascading Purge
- **Buffer Streaming**: `get_object_stream()` yields objects in 32KB chunks (`response.stream(32 * 1024)`), preventing process memory spikes during large file downloads.
- **Cascading Cleanup**: `delete_job_outputs(job_id)` lists and deletes all objects with prefix `{job_id}/` in the `outputs` bucket when a job is deleted.
