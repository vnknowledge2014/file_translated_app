# InfiTrans Web Application: API Reference & Endpoint Specification

**Target Application**: `file_translated_app` (`FastAPI 0.115.0`)  
**Base URL**: `http://localhost:8000` (or `https://<domain>`)  
**API Prefix**: `/api` (REST & GAP Facade) + `/gap/ngc/v1` (Native GraphProtocol NGC)  
**Total Endpoints**: 45 Core REST Endpoints (32 User-Facing + 13 Superadmin) + 11 Native GAP NGC RPCs (`/gap/ngc/v1/*`) + 8 GAP Facade Routes (`/api/gap/*` & `/.well-known/agent-card.json`)  
**Authentication**: Solana Web3 Ed25519 Nonce/Signature Challenge (JWT Bearer), API Keys (`itk_<scope>_<hex>`), & GAP Connector Secret (`X-GAP-Connector-Auth`)

---

## 1. Authentication, Scopes & Security Architecture

### 1.1 Dual Authentication Model
InfiTrans supports two parallel authentication mechanisms managed in `app/auth.py`:

```mermaid
graph TD
    Client[Web Browser / CLI / Headless Client] --> Gateway{Auth Method}
    
    Gateway -->|Phantom Wallet Flow| Solana[1. Solana Ed25519 Challenge / Verify]
    Solana -->|Issues| JWT[JWT Bearer Token: HS256]
    JWT -->|Header: Authorization: Bearer token| RBAC[RBAC & Scope Verification]

    Gateway -->|CI/CD or API Token| APIKey[2. Provisioned API Key: itk_scope_hex]
    APIKey -->|Header: X-API-Key or ?api_key=| SHA256[SurrealDB SHA-256 Lookup]
    SHA256 --> RBAC

    RBAC --> Protected[Protected Route Execution]
```

1. **Solana Phantom Wallet Authentication (Web UI)**:
   - Initiated via `POST /api/auth/wallet/challenge` to obtain a random 16-byte nonce.
   - User signs the human-readable challenge string with their Solana Ed25519 private key in Phantom.
   - Client submits the signature and nonce to `POST /api/auth/wallet/verify`.
   - The backend validates the cryptographic signature via PyNaCl (`nacl.signing.VerifyKey`).
   - On success, issues a signed JWT (`HS256`, 7-day validity) containing `sub` (username), `uid` (SurrealDB record ID `user:<uuid>`), `username`, and `iat`.
   - Token is supplied via HTTP header: `Authorization: Bearer <token>`.
   - Query token parameter `?token=<jwt>` is supported for standard browser `EventSource` connections (`/api/jobs/stream`).

2. **API Key Authentication (Headless & CI/CD Integrations)**:
   - Created via `POST /api/keys` by an authenticated JWT user.
   - Key format: `itk_<scope>_<32-hex-chars>` (e.g. `itk_translate_9f83a1b2c3d4e5f6...`).
   - Key prefix (`itk_<scope>_<first-6-hex>`) is retained for display; raw key is never stored in plaintext (SHA-256 hash stored in SurrealDB).
   - Supplied via header `X-API-Key: itk_...` or query parameter `?api_key=itk_...`.

### 1.2 Role & Scope Hierarchies
- **Role Hierarchy**: `user` (0) < `admin` (1) < `superadmin` (2).
  - Enforced by `require_role(required_role)`.
  - Dynamic Promotion: Wallets matching `settings.SUPERADMIN_WALLET` are promoted to `superadmin` dynamically.
- **Scope Hierarchy**: `read` (0) < `translate` (1) < `admin` (2).
  - Enforced by `require_scope(required_scope)`.
  - Standard JWT tokens carry full `admin` scope by default.

### 1.3 Rate Limiting & Abuse Defense
- `challenge_limiter`: 30 requests / 5 minutes per IP (`rl:challenge`).
- `auth_limiter`: 10 attempts / 15 minutes per IP (`rl:auth`). Successful verification clears the counter.
- `upload_limiter`: 60 uploads / hour per user ID or IP (`rl:upload`).
- In-memory tables bounded to `max_keys=10_000` with LRU eviction to prevent memory-exhaustion DoS.
- Distributed Redis coordination enabled when `REDIS_URL` is set.
- **SSRF Guard**: Webhook URLs strictly verified against loopback, private IPv4/IPv6, link-local metadata (`169.254.169.254`), and CGNAT. Socket connections dial the validated `pinned_ip` directly to defeat DNS rebinding.

---

## 2. Master Endpoint Inventory (45 Endpoints)

| # | Router Module | Method | Endpoint Path | Auth Requirement | Scope / Role | Description |
|:---:|:---|:---:|:---|:---:|:---:|:---|
| 1 | `wallet_auth.py` | `POST` | `/api/auth/wallet/challenge` | Public | None | Request cryptographic nonce for Phantom wallet sign-in |
| 2 | `wallet_auth.py` | `POST` | `/api/auth/wallet/verify` | Public | None | Verify Ed25519 signature, register/login, issue JWT |
| 3 | `wallet_auth.py` | `POST` | `/api/auth/wallet/link` | Bearer / API Key | `user` | Link Solana wallet to existing account |
| 4 | `auth.py` | `GET` | `/api/auth/me` | Bearer / API Key | `user` | Fetch current user profile, wallet, role, and plan |
| 5 | `auth.py` | `PUT` | `/api/auth/me` | Bearer / API Key | `user` | Update username with regex & uniqueness check |
| 6 | `api_keys.py` | `POST` | `/api/keys` | Bearer Only | `admin` | Generate new SHA-256 hashed API key |
| 7 | `api_keys.py` | `GET` | `/api/keys` | Bearer / API Key | `user` | List active and historical API keys |
| 8 | `api_keys.py` | `DELETE` | `/api/keys/{key_id}` | Bearer / API Key | `user` | Revoke provisioned API key |
| 9 | `upload.py` | `POST` | `/api/upload` | Bearer / API Key | `translate` | Upload document, verify quota, queue to WorkerPool |
| 10 | `jobs.py` | `GET` | `/api/jobs` | Bearer / API Key | `read` | List user's translation jobs with optional status filter |
| 11 | `jobs.py` | `GET` | `/api/jobs/stream` | Token Param | `read` | Real-time Server-Sent Events (SSE) job progress stream |
| 12 | `jobs.py` | `GET` | `/api/jobs/{job_id}` | Bearer / API Key | `read` | Fetch detailed job record with attempt logs |
| 13 | `jobs.py` | `POST` | `/api/jobs/{job_id}/retry` | Bearer / API Key | `translate` | Re-queue failed or stuck job using MinIO source |
| 14 | `jobs.py` | `DELETE` | `/api/jobs/{job_id}` | Bearer / API Key | `user` | Purge job record, segments, attempts, and MinIO files |
| 15 | `segments.py` | `GET` | `/api/jobs/{job_id}/segments` | Bearer / API Key | `read` | Fetch bilingual segments with confidence scores |
| 16 | `segments.py` | `PUT` | `/api/jobs/{job_id}/segments/{index}` | Bearer / API Key | `translate` | Save human translation edit for a specific segment |
| 17 | `segments.py` | `POST` | `/api/jobs/{job_id}/segments/approve-all` | Bearer / API Key | `translate` | Bulk-approve high-confidence segments (score ≥ 0.85) |
| 18 | `segments.py` | `POST` | `/api/jobs/{job_id}/segments/reconstruct` | Bearer / API Key | `translate` | Reconstruct document with reviewed segments & download |
| 19 | `xliff.py` | `POST` | `/api/import-xliff` | Bearer / API Key | `translate` | Import reviewed XLIFF 1.2/2.1 and reconstruct file |
| 20 | `download.py` | `GET` | `/api/download/{job_id}` | Bearer / API Key | `read` | Download translated document or XLIFF sidecar |
| 21 | `glossary.py` | `GET` | `/api/glossary` | Bearer / API Key | `read` | Query terminology terms by language pair and domain |
| 22 | `glossary.py` | `GET` | `/api/languages` | Public | None | List supported languages and Unicode script metadata |
| 23 | `glossary.py` | `POST` | `/api/glossary/upload` | Bearer / API Key | `translate` | Upload terminology CSV (UTF-8 or Shift-JIS) |
| 24 | `glossary.py` | `DELETE` | `/api/glossary/{term_id}` | Bearer / API Key | `user` | Delete single glossary term |
| 25 | `billing.py` | `GET` | `/api/billing/status` | Bearer / API Key | `user` | Get monthly page usage, tier limit, and expiry |
| 26 | `billing.py` | `POST` | `/api/billing/create-payment` | Bearer / API Key | `user` | Generate Solana USDC payment intent & reference |
| 27 | `billing.py` | `POST` | `/api/billing/confirm-payment` | Bearer / API Key | `user` | Verify Solana SPL transfer on-chain, prevent replay, upgrade |
| 28 | `billing.py` | `GET` | `/api/billing/history` | Bearer / API Key | `user` | List on-chain transaction history for user |
| 29 | `admin.py` | `GET` | `/api/admin/stats` | Bearer / API Key | `superadmin` | Platform KPIs: user counts, job counts, revenue, storage |
| 30 | `admin.py` | `GET` | `/api/admin/users` | Bearer / API Key | `superadmin` | Paginated, filterable list of all platform users |
| 31 | `admin.py` | `GET` | `/api/admin/users/{user_id}` | Bearer / API Key | `superadmin` | User profile detail with embedded jobs & payment logs |
| 32 | `admin.py` | `PUT` | `/api/admin/users/{user_id}` | Bearer / API Key | `superadmin` | Update user role, plan tier, page limits, or username |
| 33 | `admin.py` | `POST` | `/api/admin/users/{user_id}/disable` | Bearer / API Key | `superadmin` | Deactivate/activate user account (prevents self-disable) |
| 34 | `admin.py` | `GET` | `/api/admin/jobs` | Bearer / API Key | `superadmin` | Platform-wide job monitor with status & owner filters |
| 35 | `admin.py` | `GET` | `/api/admin/jobs/{job_id}` | Bearer / API Key | `superadmin` | Inspect any job record across all users |
| 36 | `admin.py` | `DELETE` | `/api/admin/jobs/{job_id}` | Bearer / API Key | `superadmin` | Permanently delete any job and MinIO storage artifacts |
| 37 | `admin.py` | `GET` | `/api/admin/billing/revenue` | Bearer / API Key | `superadmin` | Revenue analytics over 7d, 30d, 90d, 365d, or all time |
| 38 | `admin.py` | `GET` | `/api/admin/billing/payments` | Bearer / API Key | `superadmin` | Platform-wide payment transaction ledger |
| 39 | `admin.py` | `GET` | `/api/admin/system/health` | Bearer / API Key | `superadmin` | Deep health diagnostics: LLM, DB tables, MinIO bytes |
| 40 | `admin.py` | `GET` | `/api/admin/system/config` | Bearer / API Key | `superadmin` | View runtime platform configuration |
| 41 | `admin.py` | `PUT` | `/api/admin/system/config` | Bearer / API Key | `superadmin` | Dynamically update runtime limits & resize WorkerPool |
| 42 | `main.py` | `GET` | `/api/health` | Public | None | Minimal health probe returning only `{"status": "healthy" \| "degraded" \| "error"}` (internal topology stripped per W-H6) |
| 43 | `main.py` | `GET` | `/api/languages` | Public | None | List linguistic catalog with Unicode scripts |
| 44 | `main.py` | `GET` | `/api/domains` | Public | None | List supported domain profiles |
| 45 | `main.py` | `GET` | `/api/model-routes` | Public | None | List configured language/domain model routing rules |

---

## 3. Core API Endpoint Details

### 3.1 Wallet Authentication (`app/routes/wallet_auth.py`)

#### `POST /api/auth/wallet/challenge`
- **Auth**: Public | **Rate Limit**: 30 req / 5 min
- **Request Body**:
  ```json
  {
    "wallet_address": "3ryqCq5dC6Pq2PZJ5rS8b6M9tL4wK2nE1vX9yZ7aB3cD"
  }
  ```
- **Response** (`200 OK`):
  ```json
  {
    "nonce": "e3b0c44298fc1c149afbf4c8996fb924",
    "message": "Sign this message to login to InfiTrans.\n\nNonce: e3b0c44298fc1c149afbf4c8996fb924\nWallet: 3ryqCq5dC6Pq2PZJ5rS8b6M9tL4wK2nE1vX9yZ7aB3cD"
  }
  ```

#### `POST /api/auth/wallet/verify`
- **Auth**: Public | **Rate Limit**: 10 attempts / 15 min
- **Request Body**:
  ```json
  {
    "wallet_address": "3ryqCq5dC6Pq2PZJ5rS8b6M9tL4wK2nE1vX9yZ7aB3cD",
    "signature": "a8f3b2c1d4e5... (hex Ed25519 signature)",
    "nonce": "e3b0c44298fc1c149afbf4c8996fb924"
  }
  ```
- **Response** (`200 OK`):
  ```json
  {
    "access_token": "eyJhbGciOiJIUzI1Ni...",
    "token_type": "bearer",
    "user": {
      "id": "user:uuid",
      "username": "wallet_3ryq",
      "wallet_address": "3ryqCq5dC6Pq2PZJ5rS8b6M9tL4wK2nE1vX9yZ7aB3cD",
      "role": "user",
      "plan": "free"
    }
  }
  ```
- **Status Codes**: `200` (Success), `400` (Invalid signature or expired nonce), `403` (Registration disabled), `429` (Rate limit exceeded).

---

### 3.2 Document Ingestion & Upload (`app/routes/upload.py`)

#### `POST /api/upload`
- **Auth**: Authenticated (`translate` scope) | **Rate Limit**: 60 uploads / hour
- **Content-Type**: `multipart/form-data`
- **Form Parameters**:
  - `file`: `UploadFile` (Required. 16 supported formats: `DOCX`, `XLSX`, `PPTX`, `EPUB`, `PDF`, `SVG`, `HTML`, `HTM`, `CSV`, `TXT`, `MD`, `PNG`, `JPG`, `JPEG`, `WEBP`, `TIFF`)
  - `export_xliff`: `bool = False` (Export bilingual XLIFF 1.2/2.1 alongside translated document, including `.epub`)
  - `xliff_version`: `str = "2.1"` (`"1.2"` or `"2.1"`)
  - `no_translate`: `bool = False` (Extract blank XLIFF without calling LLM)
  - `webhook_url`: `str = None` (SSRF-protected callback URL)
  - `domain`: `str = None` (`auto`, `general`, `it`, `it_software`, `medical`, `legal`, `finance`, `marketing`)
  - `source_lang`: `str = None` (Default: `ja`)
  - `target_lang`: `str = None` (Default: `vi`)
  - `model`: `str = None` (Optional per-job text translation model override, e.g. `gemma4:31b-cloud`, `gemma4:e4b`; validated against `ALLOWED_MODELS` and production backend/cloud policies)
  - `vision_model`: `str = None` (Optional per-job vision model override for PDF, raster image, and embedded-image pipelines; validated against `ALLOWED_MODELS` and production policies)
  - `vision_lane`: `str = None` (`auto`, `measure`, or `regenerate` — visual document reconstruction strategy)
  - `layout_mode`: `str = None` (`publish` [default], `strict`, or `reflow` — publishing-grade layout constraint mode)
  - `translate_embedded_images`: `bool | None = None` (Tri-state override: omit/`auto` enables embedded image translation on hybrid PDFs and disables it on Office/EPUB; explicit `true` or `false` overrides both)
- **Response** (`200 OK`):
  ```json
  {
    "job_id": "jobs:a1b2c3d4e5f6",
    "filename": "specification.docx",
    "file_type": "docx",
    "status": "queued",
    "queue_depth": 0,
    "active_jobs": 1
  }
  ```
- **Errors**: `400` (SSRF detected), `413` (>50MB), `415` (Unsupported extension), `429` (Monthly page quota reached).

---

### 3.3 Real-Time SSE Stream Protocol (`app/routes/jobs.py`)

#### `GET /api/jobs/stream`
- **Auth**: Query parameter `token: str` (JWT Bearer string)
- **Response Headers**:
  - `Content-Type: text/event-stream`
  - `Cache-Control: no-cache`
  - `Connection: keep-alive`
  - `X-Accel-Buffering: no`

```mermaid
sequenceDiagram
    autonumber
    actor Client as Browser (EventSource)
    participant API as FastAPI (/api/jobs/stream)
    participant Bus as app/event_bus.py
    participant Worker as WorkerPool

    Client->>API: GET /api/jobs/stream?token=<JWT>
    API->>API: authenticate_token(token)
    API->>Bus: subscribe(user_id) -> asyncio.Queue
    API-->>Client: event: init\ndata: [{active_jobs}] \n\n

    loop Task Lifecycle
        Worker->>Bus: publish(JobEvent: status="translating", progress=0.45)
        Bus-->>API: queue.get()
        API-->>Client: event: progress\ndata: {"job_id":"...", "progress":0.45}\n\n
    end

    Note over API,Client: Every 30 seconds idle
    API-->>Client: : keepalive\n\n

    Worker->>Bus: publish(JobEvent: status="completed", progress=1.0)
    Bus-->>API: queue.get()
    API-->>Client: event: completed\ndata: {"job_id":"...", "status":"completed"}\n\n
```

#### SSE Stream Event Types:
1. **`event: init`**: Pushes initial active jobs array upon connection.
2. **`event: progress`**: Pushes phase updates (`extracting`, `translating`, `scoring`, `reconstructing`).
   ```json
   {
     "job_id": "jobs:uuid",
     "progress": 0.65,
     "message": "Translating segments (16/25)...",
     "status": "translating"
   }
   ```
3. **`event: completed`**: Pushes completion event with duration and segment count.
4. **`event: failed`**: Pushes error details on failure.
5. **`event: queued`**: Pushes re-queue event on retry.
6. **`: keepalive`**: Heartbeat comment dispatched every 30 seconds.

---

### 3.4 Bilingual Review Editor (`app/routes/segments.py`)

#### `GET /api/jobs/{job_id}/segments`
- **Query Params**: `filter: str | None = None` (`pending`, `approved`, `edited`)
- **Response** (`200 OK`):
  ```json
  {
    "job_id": "jobs:uuid",
    "filename": "agreement.docx",
    "total": 42,
    "segments": [
      {
        "index": 0,
        "source": "秘密保持契約書",
        "target": "Thỏa thuận bảo mật thông tin",
        "edited": null,
        "confidence": 0.95,
        "status": "approved",
        "location": "p[0]"
      }
    ]
  }
  ```

#### `PUT /api/jobs/{job_id}/segments/{index}`
- **Request Body**: `{"edited": "Thỏa thuận không tiết lộ thông tin bí mật"}`
- **Response** (`200 OK`): Updates segment and sets status to `edited` with confidence 1.0.

#### `POST /api/jobs/{job_id}/segments/approve-all`
- Bulk approves all segments with heuristic confidence ≥ 0.85. Returns `{"approved": count}`.

#### `POST /api/jobs/{job_id}/segments/reconstruct`
- Downloads source file (`.docx`, `.xlsx`, `.pptx`, `.epub`, `.txt`, `.md`, `.csv`) from MinIO, applies human-edited segments from the Web Segment Editor, rebuilds the format-preserved document (including OCF-compliant `.epub` via `reconstruct_epub`), uploads to MinIO `outputs/`, and streams the binary attachment (`application/epub+zip` for `.epub`) back to the user.

---

### 3.5 Solana USDC Billing (`app/routes/billing.py`)

#### `POST /api/billing/create-payment`
- **Request Body**: `{"plan": "pro"}` (`pro` = $29 USDC, `enterprise` = $99 USDC)
- **Response** (`200 OK`):
  ```json
  {
    "reference": "d4e5f6a1b2c3...",
    "amount_usdc": 29.0,
    "token": "USDC",
    "token_mint": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
    "recipient": "SolanaTreasuryAddress...",
    "rpc_url": "https://api.mainnet-beta.solana.com",
    "plan": "pro"
  }
  ```

#### `POST /api/billing/confirm-payment`
- **Request Body**:
  ```json
  {
    "reference": "d4e5f6a1b2c3...",
    "tx_signature": "5xY8z... (Solana transaction signature)"
  }
  ```
- **Verification Logic**:
  1. Validates pending reference in SurrealDB (`pending_payment` table, 3600s TTL).
  2. Replay Protection: Checks `UNIQUE` index `idx_payment_tx` on `payment.tx_signature`. Replayed signatures reject with `409 Conflict`.
  3. JSON-RPC Verification: Calls Solana RPC `getTransaction`, verifies inner/outer SPL token transfers, confirms sender lost USDC and treasury received USDC.
  4. Records confirmed payment and upgrades user plan tier for 30 days.

---

## 4. Superadmin Platform Management (`app/routes/admin.py`)

*All 13 endpoints require `current_user = Depends(require_role("superadmin"))`.*

- **`GET /api/admin/stats`**: Platform analytics (user count, job breakdown, revenue, MinIO storage size).
- **`GET /api/admin/users`**: Paginated user search (`page`, `limit`, `search`, `plan`, `role`, `is_active`).
- **`GET /api/admin/users/{user_id}`**: Detailed user profile with embedded jobs and payments.
- **`PUT /api/admin/users/{user_id}`**: Update role (`user`/`admin`/`superadmin`), plan, and quotas.
- **`POST /api/admin/users/{user_id}/disable`**: Account activation/deactivation (prevents self-disable).
- **`GET /api/admin/jobs`**: Platform-wide job monitor with status and owner filters.
- **`GET /api/admin/jobs/{job_id}`**: Inspect job across any account.
- **`DELETE /api/admin/jobs/{job_id}`**: Delete any job record, segments, and MinIO artifacts.
- **`GET /api/admin/billing/revenue`**: USDC revenue totals across periods (`7d`, `30d`, `90d`, `365d`, `all`).
- **`GET /api/admin/billing/payments`**: Paginated platform-wide payment audit log.
- **`GET /api/admin/system/health`**: Deep health inspection of SurrealDB table counts, MinIO bucket bytes, and LLM status.
- **`GET /api/admin/system/config`**: View runtime config parameters.
- **`PUT /api/admin/system/config`**: Dynamically update runtime settings and resize live `WorkerPool` concurrency.

---

## 5. Native GraphProtocol (GAP v2.0.1, Zero-MCP) Endpoints

InfiTrans implements native GraphQL (`/graphql`, `/graphql/stream`), A2A v1.0 (`/a2a`, `/message:*`, `/tasks*`, `/.well-known/agent.json`), `/.well-known/jwks.json` (EdDSA), AG-UI v1.0 (`/ag-ui*`), and `gap.ngc.v1` endpoints directly inside FastAPI after `2B` Hard Cutover with GAP v2.0.1 (`M16–M21`: Adaptive Engine `[engine]`, `engineStatus`, `ResponseCache`, `SnapshotCache`, `cluster_quota`, `TransportOrigin`, `EndpointUri`) (**strictly zero MCP servers**; normalized `/mcp*` requests return `404`). External supergraph federation runs via [`../../file_translated_app/gateway/`](../gateway/) (`embed-minimal` + `embed-ipc`) or `gap serve` / `gap hub` configured in [`../../gap/`](../../gap/README.md).

### 5.1. Native NGC Connector (`app/routes/gap_ngc.py`)

Exposes all **11 `gap.ngc.v1` POST RPCs** under `/gap/ngc/v1/{rpc_name}` (`POST`-only, `Content-Type: application/json`, returns `404` for `/gap/ngc/v1` or unknown RPCs, `405` + `Allow: POST` for non-POST methods, `415` for wrong `Content-Type`):

| Method Path | Response Transport | Auth Requirement | Purpose |
|---|---|---|---|
| `POST /gap/ngc/v1/Describe` | JSON | Dual Auth (`JWT`, `X-API-Key`, or `X-GAP-Connector-Auth`) | Returns connector metadata, BLAKE3 `specHash`, `capabilities`, limits, `schemaSdl`, and 19 operation descriptors |
| `POST /gap/ngc/v1/Query` | NDJSON / SSE (`RowSetChunk` / `SlotRows` + `Complete`) | Dual Auth + tenant match (`INV-09`) | Executes read queries with `foreach` anti-N+1 batching (`INV-18`), cursor pagination, predicates, sorting, and field projection |
| `POST /gap/ngc/v1/Mutate` | JSON | Dual Auth + write scope + idempotency + `ApprovalProof` | Executes mutations with `dryRun` support, `ngc_idempotency` replay protection, and Ed25519 `ApprovalProof` (`NGC-032`) on destructive operations |
| `POST /gap/ngc/v1/Subscribe` | SSE (`Event` frames) | Dual Auth + tenant match | Real-time tenant job event stream with initial snapshot & `resumeToken` |
| `POST /gap/ngc/v1/StartTask` | JSON | Dual Auth + tenant match | Launches or attaches an async GAP task (`SUBMITTED` → `WORKING` → terminal state) |
| `POST /gap/ngc/v1/GetTask` | JSON | Dual Auth + tenant match | Reads task snapshot and signed receipt artifacts (`gap:execution-receipt`) |
| `POST /gap/ngc/v1/CancelTask` | JSON | Dual Auth + tenant match | Cancels an active task |
| `POST /gap/ngc/v1/WatchTask` | SSE (`TaskStatus` frames) | Dual Auth + tenant match | Streams task state updates until completion/cancellation |
| `POST /gap/ngc/v1/Sketch` | JSON | Dual Auth + tenant match | Computes BLAKE3 keyed bottom-k cardinality sketches (`NGC-050`) over `listJobs`, `listGlossaryTerms`, or `listJobSegments` |
| `POST /gap/ngc/v1/Health` | JSON | **Public** (bypasses `InFlightLimiter`) | Reports `SERVING` / `DEGRADED`, `capacityWeight`, `activeJobs`, `queueDepth` without exposing internal hosts or models |
| `POST /gap/ngc/v1/Explain` | JSON | Dual Auth | Returns parameterized native query plan metadata without execution |

#### Supported NGC Operations (19)
- **Queries (12)**: `listJobs`, `getJob`, `listJobSegments`, `listGlossaryTerms`, `listLanguages`, `listDomains`, `getBillingStatus`, `decideDomain`, `decideQuality`, `cuaInspectPolicy`, `cuaSpotlightTree`, `engineStatus`.
- **Mutations (7)**: `updateSegment` (`SE_REVERSIBLE`), `approveHighSegments` (`SE_REVERSIBLE`), `addGlossaryTerms` (`SE_REVERSIBLE`), `retryJob` (`SE_REVERSIBLE`), `deleteGlossaryTerm` (`SE_IRREVERSIBLE`, `ApprovalProof`), `deleteJob` (`SE_IRREVERSIBLE`, `ApprovalProof`), `cuaCompileMacro` (`SE_REVERSIBLE`).

### 5.2. GraphQL, A2A & GAP Facade Routes

| Method | Endpoint Path | Auth | Purpose |
|---|---|---|---|
| `POST` | `/graphql` & `/graphql/stream` | Bearer / API Key (`health`, `languages`, `domains`, `walletChallenge`, `walletVerify` public) | Canonical 40+ operation `2B` Hard Cutover GraphQL API, `Query.gap.decide`, APQ, `@format(as: COLUMNAR)`, and SSE subscriptions |
| `GET` | `/.well-known/jwks.json` | Public | EdDSA (`Ed25519`) JWKS document (`Cache-Control: public, max-age=300`) |
| `POST/GET` | `/a2a`, `/message:*`, `/tasks*` | Auth (tenant-isolated) | A2A v1.0 JSON-RPC/HTTP+JSON tasks with `TraceExtension` (`INV-20`) loop defense |
| `GET` | `/api/gap/schema.graphql` | Public | Canonical InfiTrans Web GraphQL SDL (`INFITRANS_SCHEMA_SDL`) |
| `GET` | `/api/gap/status` | Dual Auth | Connector ID, `ngcVersion`, `specHash`, Ed25519 `publicKeyPem`, `publicKeyJwk`, `issuer`, `receiptKeyId`, `capabilities` |
| `GET` | `/.well-known/agent-card.json` & `agent.json` | Public | Deterministic JWS-signed **A2A v1.0 AgentCard** |
| `GET` | `/api/gap/agent-card.json` | Public | Alternate path serving the signed A2A v1.0 AgentCard |
| `GET` | `/ag-ui/capabilities` & `/api/gap/ag-ui/capabilities` | Public | Advertises **AG-UI v1.0** SSE transport, interrupts, stream compaction, event types, and intents |
| `POST` | `/ag-ui` & `/api/gap/ag-ui` | Dual Auth (tenant-isolated) | Executes AG-UI v1.0 run streaming compacted SSE and handling HITL `resume` approvals/denials |
| `GET` | `/api/gap/receipts/{job_id}` | Dual Auth (tenant-owned) | Returns W3C VC v2.0 `eddsa-jcs-2022` `GapExecutionReceipt` for a job (lazy-signs once `completed`) |
| `POST` | `/api/gap/receipts/verify` | Public | Verifies a `GapExecutionReceipt` against supplied or server Ed25519 key, optional `expectedSpecHash`, `expectedPolicyVersion`, and Audit Anchor v2 (returns `{valid: false}` on malformed JSON receipts) |

*See [GAP v2.0.1 Integration Guide](../../docs/gap_integration.md) for schemas, `GET /api/health` (`{"status": "ok" | "degraded"}`), environment variables (`GAP_*`, `GAP_ENGINE_*`, `GAP_RESPONSE_CACHE_*`, `GAP_CLUSTER_REPLICAS`, `GAP_LOCAL_IPC_*`), and `gap serve` / `gap hub` / `gateway/` configuration.*
