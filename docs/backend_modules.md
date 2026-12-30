# Backend Module Catalog: InfiTrans Web Application

**Target Repository**: `file_translated_app/backend/app/`  
**Sub-Project**: `file_translated_app` (FastAPI Enterprise Document Translation Platform)  
**Total Documented Modules**: 74 Python modules (100% coverage, `v2.1.0`)

---

## 1. Architectural Overview & Structural Taxonomy

The backend of `file_translated_app` is an asynchronous, high-concurrency document translation service built on **FastAPI (0.115.0)**, **SurrealDB v3.2.4**, **MinIO S3**, and **Ollama / Cloud LLMs** (OpenAI, Gemini, Anthropic, OpenRouter). The platform provides format-preserving translations across 13 document & visual formats, 15+ languages, and 7 specialized domains (`general`, `it`, `it_software`, `medical`, `legal`, `finance`, `marketing`).

The 74 Python files in `backend/app/` are organized into 9 structural tiers:

```mermaid
graph TD
    subgraph Ingestion & Web Layer
        Main[app/main.py] --> Routers[app/routes/: 11 Routers]
    end

    subgraph Security & Infrastructure
        Routers --> Auth[app/auth.py: JWT + Solana Ed25519 + API Keys]
        Routers --> Security[app/security.py: SSRF Guard + Rate Limiting]
        Routers --> Config[app/config.py: Settings Singleton]
        Routers --> EventBus[app/event_bus.py: In-Process Pub/Sub]
        Routers --> Logging[app/logging_config.py: Structured JSON Logging]
    end

    subgraph Storage & Concurrency
        Routers --> Storage[(MinIO S3: app/storage.py)]
        Routers --> Database[(SurrealDB v3: app/database.py)]
        Routers --> WorkerPool[app/worker.py: WorkerPool & Queue]
    end

    subgraph Translation Pipelines
        WorkerPool --> Orchestrator[app/agent/orchestrator.py]
        Orchestrator --> Extractor[app/agent/extractor.py: OOXML, EPUB OCF, PDF & Plaintext]
        Orchestrator --> Translator[app/agent/translator.py]
        Translator --> TM[(SurrealDB: translation_cache / Vector Search)]
        Translator --> LLMRouter[app/llm/model_router.py]
        LLMRouter --> LLMClient[app/llm/factory.py: Ollama / Cloud]
        Orchestrator --> Reconstructors[app/agent/reconstructor/: docx, xlsx, pptx, epub, plaintext, pdf_text]
        Orchestrator --> VisualPipeline[app/agent/vision.py, regenerate.py & layout_preservation/]
        Orchestrator --> Verifier[app/agent/verify.py: 11 Visual Checks + verify_epub]
    end
```

### Module Distribution by Architectural Tier

| Tier | Directory / Files | Count | Scope & Primary Responsibilities |
|:---|:---|:---:|:---|
| **Root & Bootstrap** | `app/__init__.py`, `app/main.py` | 2 | FastAPI application root, lifespan startup/shutdown, CORS middleware, SPA catch-all serving, health probe |
| **Core & Security** | `config.py`, `logging_config.py`, `security.py`, `auth.py`, `event_bus.py`, `languages.py`, `domains.py` | 7 | Environment configuration, JSON logging, SSRF defense, rate limiting, dual auth (JWT + API key), SSE event streaming, language & domain registries |
| **Database & Models** | `database.py`, `models.py` | 2 | SurrealDB v3 driver, idempotent migrations, CRUD, vector similarity search, Pydantic schemas |
| **Storage & Concurrency** | `storage.py`, `worker.py` | 2 | MinIO S3 client (SSE-C encryption, retention policies), WorkerPool bounded concurrency, background execution, webhooks |
| **API Routers** | `app/routes/` (12 files) | 12 | 11 HTTP routers + `__init__.py` exposing 45 total endpoints (32 core + 13 superadmin) |
| **LLM Abstraction** | `app/llm/` (5 files) | 5 | Uniform client interface, factory pattern, tiered multi-model router, OpenAI-compatible client |
| **Ollama Client** | `app/ollama/` (4 files) | 4 | Local Ollama REST client, custom exception hierarchy, memory-conscious model manager |
| **Utilities** | `app/utils/` (6 files) | 6 | Character encoding detection (Shift-JIS/UTF-8), 13-format file detection, script/language analysis, safe XML/XHTML parser, RFC 5987 HTTP headers |
| **Agent & Pipelines** | `app/agent/` (34 files) | 34 | Deterministic OOXML & EPUB 2/3 OCF extractors/reconstructors (`docx`, `xlsx`, `pptx`, `epub`, `plaintext`, `pdf_text`), 3-Pillar DTP + `layout_preservation/` visual pipeline, calibrated `system1` QE, glossary verifier, `.i18n.yaml` pairing, XLIFF 1.2/2.1 exchange, and 11-step + `verify_epub` verifier |
| **Total** | | **74** | **100% of Python modules** |

---

## 2. Master Module Catalog (74 Modules)

| # | File Path | Category | Primary Responsibility | Key Classes | Key Functions / Endpoints | Dependencies |
|:---:|:---|:---|:---|:---|:---|:---|
| 1 | `app/__init__.py` | Root | Package initialization | — | — | None |
| 2 | `app/main.py` | Root | FastAPI application bootstrap, lifespan lifecycle, middleware, SPA router | — | `lifespan`, `GET /api/health`, `GET /api/languages`, `GET /api/domains`, `GET /api/model-routes`, `serve_spa` | `fastapi`, `app.config`, `app.database`, `app.storage`, `app.worker` |
| 3 | `app/config.py` | Core | Environment variables, `.env` loader, configuration validator | `Settings` | `_load_dotenv`, `_env`, `_env_int`, `_env_float`, `_warn`, `Settings.validate` | `os`, `pathlib` |
| 4 | `app/logging_config.py` | Core | Structured JSON and colored development console logging | `JSONFormatter`, `DevFormatter` | `setup_logging` | `json`, `logging`, `sys` |
| 5 | `app/security.py` | Core | SSRF protection with IP pinning, bounded rate limiters, Redis shared sync | `UnsafeURLError`, `RateLimiter` | `_get_redis`, `_is_forbidden_ip`, `resolve_webhook_target`, `validate_webhook_url`, `client_ip` | `ipaddress`, `socket`, `threading`, `time`, `redis` (opt) |
| 6 | `app/auth.py` | Core | Dual authentication (JWT + API Key), scope & role hierarchies, wallet promotion | — | `create_access_token`, `hash_api_key`, `generate_api_key`, `_apply_role_promotion`, `_resolve_jwt`, `_resolve_api_key`, `get_current_user`, `require_scope`, `require_role` | `jwt`, `hashlib`, `fastapi`, `app.config`, `app.database` |
| 7 | `app/event_bus.py` | Core | In-process pub/sub event bus streaming job state changes to SSE clients | `JobEvent`, `EventBus` | `subscribe`, `unsubscribe`, `publish`, `JobEvent.to_sse` | `asyncio`, `json`, `dataclasses` |
| 8 | `app/languages.py` | Core | Linguistic profiles, Unicode ranges, sentence enders, script categories | `LanguageProfile` | `get_language`, `get_language_name`, `list_languages` | `dataclasses` |
| 9 | `app/domains.py` | Core | Specialized domain profiles, persona prompts, style rules, IT term set | `DomainProfile` | `get_domain`, `list_supported_domains` | `dataclasses` |
| 10 | `app/database.py` | DB | SurrealDB v3 async driver, idempotent migrations, CRUD, graph relations | `SafeSurrealDB` | `_run_migrations`, `init_db`, `close_db`, `create_job`, `get_job`, `update_job_status`, `add_job_attempt`, `get_job_attempts`, `get_table_names`, `list_jobs`, `save_segments`, `get_segments`, `update_segment`, `approve_high_segments`, `get_all_glossary_terms`, `add_glossary_terms`, `delete_glossary_term` | `surrealdb`, `app.config`, `app.models`, `uuid`, `datetime` |
| 11 | `app/models.py` | Models | Pydantic record schemas representing SurrealDB entities | `JobAttempt`, `User`, `SegmentReview`, `Job`, `GlossaryTerm`, `ApiKey` | — | `pydantic`, `datetime` |
| 12 | `app/storage.py` | Storage | MinIO S3 object storage client, bucket lifecycle, SSE-C AES-256 encryption | `StorageClient` | `init_buckets`, `upload_file`, `download_file`, `get_object_stream`, `delete_object`, `object_exists`, `delete_job_outputs`, `parse_s3_uri` | `minio`, `base64`, `urllib.parse`, `app.config` |
| 13 | `app/worker.py` | Services | Concurrency controller, producer-consumer queue, job pipeline executor | `JobItem`, `WorkerPool` | `WorkerPool.start`, `WorkerPool.submit`, `WorkerPool.shutdown`, `_worker_loop`, `_run_pipeline`, `_fire_webhook` | `asyncio`, `hmac`, `hashlib`, `httpx`, `app.config`, `app.agent.orchestrator` |
| 14 | `app/routes/__init__.py` | Routes | Router package initialization | — | — | None |
| 15 | `app/routes/admin.py` | Routes | Superadmin management API (KPI stats, users, jobs, billing, config) | `AdminUserUpdate`, `AdminUserDisable`, `AdminConfigUpdate` | `GET /api/admin/stats`, `GET /api/admin/users`, `GET /api/admin/users/{id}`, `PUT /api/admin/users/{id}`, `POST /api/admin/users/{id}/disable`, `GET /api/admin/jobs`, `GET /api/admin/jobs/{id}`, `DELETE /api/admin/jobs/{id}`, `GET /api/admin/billing/revenue`, `GET /api/admin/billing/payments`, `GET /api/admin/system/health`, `GET /api/admin/system/config`, `PUT /api/admin/system/config` | `fastapi`, `pydantic`, `app.auth`, `app.database` |
| 16 | `app/routes/api_keys.py` | Routes | API key provisioning, listing, and revocation | `CreateKeyRequest`, `CreateKeyResponse`, `KeyInfo` | `POST /api/keys`, `GET /api/keys`, `DELETE /api/keys/{key_id}` | `fastapi`, `pydantic`, `app.auth`, `app.database`, `app.models` |
| 17 | `app/routes/auth.py` | Routes | User profile queries and username updates | `UserResponse`, `UpdateProfileRequest` | `GET /api/auth/me`, `PUT /api/auth/me` | `fastapi`, `pydantic`, `app.auth`, `app.database` |
| 18 | `app/routes/billing.py` | Routes | Solana USDC crypto billing, RPC on-chain transaction verification, replay protection | `CreatePaymentRequest`, `PaymentInfo`, `PlanStatus`, `ConfirmPaymentRequest` | `GET /api/billing/status`, `POST /api/billing/create-payment`, `POST /api/billing/confirm-payment`, `GET /api/billing/history`, `verify_solana_transaction`, `_find_spl_transfer`, `_verify_owners_from_balances` | `fastapi`, `httpx`, `pydantic`, `app.auth`, `app.config`, `app.database` |
| 19 | `app/routes/download.py` | Routes | Secure file and XLIFF attachment downloading from MinIO | — | `GET /api/download/{job_id}` | `fastapi`, `app.auth`, `app.storage`, `app.database` |
| 20 | `app/routes/glossary.py` | Routes | Terminology glossary management, CSV bulk upload with Shift-JIS support | — | `GET /api/glossary`, `GET /api/languages`, `POST /api/glossary/upload`, `DELETE /api/glossary/{term_id}` | `fastapi`, `csv`, `app.auth`, `app.database`, `app.languages` |
| 21 | `app/routes/jobs.py` | Routes | Translation job management, job details, retries, and real-time SSE stream | — | `GET /api/jobs`, `GET /api/jobs/stream` (SSE), `GET /api/jobs/{job_id}`, `POST /api/jobs/{job_id}/retry`, `DELETE /api/jobs/{job_id}` | `fastapi`, `app.auth`, `app.database`, `app.storage`, `app.event_bus`, `app.worker` |
| 22 | `app/routes/segments.py` | Routes | Bilingual Review Editor API (segment inspection, editing, batch approval, reconstruction) | `SegmentEdit` | `GET /api/jobs/{job_id}/segments`, `PUT /api/jobs/{job_id}/segments/{index}`, `POST /api/jobs/{job_id}/segments/approve-all`, `POST /api/jobs/{job_id}/segments/reconstruct` | `fastapi`, `pydantic`, `app.auth`, `app.database`, `app.agent.reconstructor` |
| 23 | `app/routes/upload.py` | Routes | Document upload handler, quota check, MinIO staging, job creation, worker submission | — | `POST /api/upload` | `fastapi`, `app.auth`, `app.config`, `app.database`, `app.storage`, `app.security`, `app.worker` |
| 24 | `app/routes/wallet_auth.py` | Routes | Solana Phantom wallet Ed25519 challenge-response authentication | `ChallengeRequest`, `ChallengeResponse`, `VerifyRequest`, `LinkWalletRequest`, `WalletUserResponse` | `POST /api/auth/wallet/challenge`, `POST /api/auth/wallet/verify`, `POST /api/auth/wallet/link`, `_cleanup_nonces`, `_verify_solana_signature` | `fastapi`, `base58`, `nacl`, `app.auth`, `app.database`, `app.security` |
| 25 | `app/routes/xliff.py` | Routes | Bilingual XLIFF import route, merging edits into source and reconstructing document | — | `POST /api/import-xliff` | `fastapi`, `app.auth`, `app.storage`, `app.agent.extractor`, `app.agent.reconstructor`, `app.agent.xliff` |
| 26 | `app/llm/__init__.py` | LLM | LLM package initialization | — | — | None |
| 27 | `app/llm/base.py` | LLM | Abstract base class defining uniform LLM client interface | `LLMClient` | `generate`, `generate_embedding`, `list_models`, `health_check`, `close` | `abc` |
| 28 | `app/llm/factory.py` | LLM | Factory instantiating appropriate client based on `LLM_BACKEND` setting | — | `create_llm_client` | `app.config`, `app.llm.base`, `app.ollama.client`, `app.llm.openai_compat` |
| 29 | `app/llm/model_router.py` | LLM | Tiered model resolution matching language pair and domain against environment overrides | `ModelRouter` | `ModelRouter.resolve`, `ModelRouter.list_routes` | `os`, `app.config` |
| 30 | `app/llm/openai_compat.py` | LLM | OpenAI-compatible cloud client for OpenRouter, OpenAI, Gemini, Claude, Ollama Cloud | `OpenAICompatClient` | `generate`, `generate_embedding`, `list_models`, `health_check`, `close` | `httpx`, `app.llm.base`, `app.config` |
| 31 | `app/ollama/__init__.py` | Ollama | Ollama package initialization | — | — | None |
| 32 | `app/ollama/client.py` | Ollama | Async HTTP client communicating with local Ollama REST API (`/api/generate`, `/api/tags`) | `OllamaClient` | `generate`, `generate_embedding`, `list_models`, `health_check`, `close` | `httpx`, `app.llm.base`, `app.ollama.exceptions` |
| 33 | `app/ollama/exceptions.py` | Ollama | Exception hierarchy for Ollama HTTP communication errors | `OllamaError`, `OllamaConnectionError`, `OllamaTimeoutError`, `OllamaModelError` | — | None |
| 34 | `app/ollama/model_manager.py` | Ollama | Memory-conscious model loading and warm-up manager for 16GB RAM constraint | `ModelManager` | `ensure_model`, `get_current_model` | `app.llm.base`, `app.llm.openai_compat` |
| 35 | `app/utils/__init__.py` | Utils | Utilities package initialization | — | — | None |
| 36 | `app/utils/encoding.py` | Utils | Automatic character encoding detection and decoding (UTF-8, Shift_JIS, EUC-JP) | — | `read_text_file` | `chardet` |
| 37 | `app/utils/file_detect.py` | Utils | Format categorization from file extensions, identifying deterministic vs vision formats | — | `detect_file_type`, `get_supported_types` | `os` |
| 38 | `app/utils/language_detect.py` | Utils | Unicode script detection, FastText language classification, technical term extraction | — | `_fasttext_detect`, `has_source_language`, `detect_document_language`, `detect_language`, `extract_english_terms`, `is_technical_term`, `analyze_segment`, `chunk_text` | `re`, `fast_langdetect` (opt), `app.languages`, `app.domains` |
| 39 | `app/utils/safe_xml.py` | Utils | Hardened XML parsing blocking billion-laughs DTD entity expansion and zip bombs | `UnsafeXMLError` | `_reject_dtd`, `safe_fromstring`, `safe_parse`, `safe_read_zip_member` | `xml.etree.ElementTree`, `re`, `zipfile` |
| 40 | `app/agent/__init__.py` | Agent | Agent package initialization | — | — | None |
| 41 | `app/agent/orchestrator.py` | Agent | Deterministic pipeline coordinator executing Extract -> Translate -> Reconstruct -> Verify | `Orchestrator` | `Orchestrator.translate_file`, `_translate_visual`, `_emit` | `app.agent.extractor`, `app.agent.translator`, `app.agent.reconstructor`, `app.agent.confidence`, `app.agent.verify` |
| 42 | `app/agent/extractor.py` | Agent | Deterministic text extraction from OOXML (docx, xlsx, pptx) and plain text (txt, md, csv) | — | `_is_translatable`, `_dedup_segments`, `_split_long_segment`, `extract_docx`, `extract_xlsx`, `extract_pptx`, `extract_plaintext`, `extract_document` | `zipfile`, `xml.etree.ElementTree`, `app.utils.safe_xml`, `app.utils.language_detect` |
| 43 | `app/agent/translator.py` | Agent | Parallel batch translation with `\|\|\|` delimiter packing, exact cache & vector TM search | `Translator` | `chunk_segments`, `_load_prompt_file`, `Translator.translate_all`, `Translator.translate_batch` | `asyncio`, `re`, `hashlib`, `app.database`, `app.config`, `app.agent.prompt_router` |
| 44 | `app/agent/confidence.py` | Agent | Multi-signal heuristic confidence scoring (leak, tags, length, retry, cache) | — | `score_segment`, `classify_segments` | `re`, `app.utils.language_detect` |
| 45 | `app/agent/prompt_router.py` | Agent | Dynamic translation super-prompt builder composing domain, format, and style rules | `PromptRouter` | `PromptRouter.build_prompt`, `_load_prompt` | `os`, `pathlib`, `app.domains`, `app.languages` |
| 46 | `app/agent/xliff.py` | Agent | Standardized bilingual XLIFF 1.2 and 2.1 serialization and deserialization | — | `export_xliff`, `import_xliff`, `detect_xliff_version`, `merge_xliff_into_segments` | `xml.etree.ElementTree`, `app.utils.safe_xml` |
| 47 | `app/agent/classify.py` | Agent | Vision pipeline lane classifier (choosing between "measure" and "regenerate") | — | `choose_lane`, `_page_is_scan` | `os`, `fitz` (PyMuPDF), `PIL` |
| 48 | `app/agent/facts.py` | Agent | Visual geometry feature extractor (color bands, cards, buttons, backgrounds) | — | `hexc`, `load_page`, `page_background`, `colour_bands`, `content_column`, `white_cards`, `solid_buttons`, `measure`, `facts_block` | `fitz`, `PIL`, `math` |
| 49 | `app/agent/flatassets.py` | Agent | Raster brand asset harvester (logos, icons, illustrations) with CSS pinning rules | — | `detect_flat_assets`, `placement_rules`, `pin_flat_assets` | `PIL`, `numpy`, `fitz` |
| 50 | `app/agent/layout_metric.py` | Agent | Visual layout fidelity metrics comparing source and translated page renderings | `Band`, `BandMatch`, `PageAnalysis`, `LayoutReport` | `load_image`, `analyze_page`, `compare`, `layout_score`, `compare_pils` | `PIL`, `numpy` |
| 51 | `app/agent/regenerate.py` | Agent | Scanned document / complex graphic reconstruction via LLM-synthesized HTML/CSS | `RegenerateUnavailableError` | `resolve_browser`, `harvest_assets`, `build_prompt`, `strip_fences`, `composite_assets`, `render`, `translate_document` | `playwright`, `fitz`, `PIL`, `app.llm.base` |
| 52 | `app/agent/vision.py` | Agent | In-place text replacement lane for born-digital PDFs using PyMuPDF typesetter | `VisionUnavailableError`, `Unit`, `PageReport`, `_TypesetPlan` | `ground_pdf_page`, `ground_raster`, `parse_translations`, `apply_translations`, `read_units`, `typeset_page`, `translate_document` | `fitz` (PyMuPDF), `PIL`, `app.llm.base`, `app.languages` |
| 53 | `app/agent/verify.py` | Agent | Model-free post-translation visual verification suite (5 automated checks) | `Check`, `Report` | `check_geometry`, `check_residue`, `check_assets`, `check_layout`, `check_divergence`, `verify_document` | `fitz`, `PIL`, `app.utils.language_detect` |
| 54 | `app/agent/reconstructor/__init__.py` | Agent | Dispatcher for format-specific deterministic document reconstructors | — | `reconstruct_document`, `reconstruct_plaintext`, `reconstruct_docx`, `reconstruct_xlsx`, `reconstruct_pptx` | `app.agent.reconstructor.docx`, `app.agent.reconstructor.xlsx`, `app.agent.reconstructor.pptx`, `app.agent.reconstructor.plaintext` |
| 55 | `app/agent/reconstructor/_common.py` | Agent | Shared utilities for text mapping and in-memory string substitution | — | `build_translation_map`, `replace_in_text` | None |
| 56 | `app/agent/reconstructor/_ooxml.py` | Agent | Shared XML namespace registration, run tag deserialization, declaration preservation | — | `register_namespaces`, `register_document_namespaces`, `deserialize_tags_to_xml`, `replace_paragraph_runs`, `preserve_xml_declaration` | `xml.etree.ElementTree`, `re`, `app.utils.safe_xml` |
| 57 | `app/agent/reconstructor/docx.py` | Agent | Word document reconstructor cloning archive and replacing paragraph XML runs | — | `reconstruct_docx`, `_is_docx_xml` | `zipfile`, `app.agent.reconstructor._ooxml`, `app.utils.safe_xml` |
| 58 | `app/agent/reconstructor/pptx.py` | Agent | PowerPoint reconstructor replacing shape paragraph runs while keeping layout | — | `reconstruct_pptx`, `_is_pptx_xml` | `zipfile`, `app.agent.reconstructor._ooxml`, `app.utils.safe_xml` |
| 59 | `app/agent/reconstructor/xlsx.py` | Agent | Excel reconstructor updating shared strings, cell formulas, and drawing text | — | `reconstruct_xlsx`, `_process_worksheet`, `_process_drawing` | `zipfile`, `app.agent.reconstructor._ooxml`, `app.utils.safe_xml` |
| 60 | `app/agent/reconstructor/plaintext.py` | Agent | Text, Markdown, and CSV reconstructor preserving visual columns and ASCII art | — | `reconstruct_plaintext`, `visual_width`, `insert_at_visual_col` | `wcwidth`, `app.agent.reconstructor._common` |
| 61 | `app/utils/http_headers.py` | Utils | RFC 5987 Unicode `Content-Disposition` attachment filename formatter | — | `content_disposition_attachment` | `urllib.parse` |
| 62 | `app/agent/reconstructor/epub.py` | Agent | EPUB 2 & 3 OCF extractor and reconstructor (XHTML `<tagN>`, NCX/HTML5 TOC, CSS monospace skip, HTML `<dc:description>`, `<ruby>` strip, `rtl`→`ltr`) | `BlockSlot`, `DcHtmlDescriptionPlan`, `EpubPackagePlan` | `extract_epub`, `reconstruct_epub` | `zipfile`, `app.utils.safe_xml`, `app.agent.reconstructor._common` |
| 63 | `app/agent/reconstructor/pdf_text.py` | Agent | Plaintext `.txt` fallback reconstructor for PDFs when `[vision]` is absent | — | `reconstruct_pdf_text` | `app.agent.reconstructor._common` |
| 64 | `app/agent/font_metrics.py` | Agent | Script-aware Noto/CJK glyph advance width & bounding-box line wrapping metrics | — | `measure_text_width`, `fit_font_size` | `fitz`, `wcwidth` |
| 65 | `app/agent/glossary.py` | Agent | Multi-format glossary loader & terminology lock verifier (`.csv`, `.tsv`, `.xlsx`, `.json`) | `GlossaryFormatError` | `load_glossary_file`, `match_glossary_for_batch`, `verify_glossary_compliance` | `csv`, `json`, `zipfile`, `app.utils.safe_xml` |
| 66 | `app/agent/pairing.py` | Agent | Incremental Markdown/plaintext `.i18n.yaml` section-hash sidecar pairing | — | `verify_pair`, `write_sidecar`, `parse_sections` | `hashlib`, `re` |
| 67 | `app/agent/system1.py` | Agent | Calibrated System-1 auto-domain router & semantic QE (`Laya` ONNX / `OpenJev` HTTP) | `System1Decision` | `detect_domain`, `score_semantic_qe`, `score_visual_qa` | `httpx`, `math` |
| 68 | `app/agent/layout_preservation/__init__.py` | Agent | DTP layout-preservation subpackage root | — | — | `app.agent.layout_preservation.*` |
| 69 | `app/agent/layout_preservation/models.py` | Agent | Typed data models for DTP layout blocks, seams, and redline audits | `LayoutBlock`, `RedlineIssue` | — | `dataclasses` |
| 70 | `app/agent/layout_preservation/classifier.py` | Agent | Block-level DTP complexity & background homogeneity classifier | — | `classify_region` | `PIL`, `numpy` |
| 71 | `app/agent/layout_preservation/inpainting.py` | Agent | Gradient- and texture-preserving background glyph erasure (zero OpenCV) | — | `inpaint_region` | `PIL`, `numpy` |
| 72 | `app/agent/layout_preservation/elastic_seam.py` | Agent | Elastic seam vertical rhythm & overflow expansion solver | — | `solve_elastic_seams` | `numpy` |
| 73 | `app/agent/layout_preservation/compiler.py` | Agent | Layout constraint compiler mapping DTP blocks to typeset plans | — | `compile_layout_plan` | `app.agent.layout_preservation.models` |
| 74 | `app/agent/layout_preservation/redline.py` | Agent | Automated visual collision, clipping & overlap redline detector | — | `audit_redlines` | `PIL`, `numpy` |

---

## 3. Tier-by-Tier In-Depth Specification

### 3.1 Root & Core Infrastructure

#### `app/main.py`
Bootstrap for the FastAPI application.
- **Lifespan Manager**: `lifespan(app: FastAPI)` initializes the connection pool to SurrealDB (`init_db()`), ensures MinIO buckets are created with retention policies (`storage.init_buckets()`), and boots the asynchronous `WorkerPool` (`worker_pool.start()`). On teardown, workers are cleanly flushed and database connections closed.
- **Middleware**: Instantiates `CORSMiddleware` with credentials support, configured via `settings.CORS_ORIGINS`.
- **Public Meta Endpoints**: Exposes `/api/health`, `/api/languages`, `/api/domains`, and `/api/model-routes`.
- **SPA Fallback**: Implements `serve_spa(full_path: str)`, catching all non-API GET requests and securely serving compiled SvelteKit SPA assets from `frontend/build/`, falling back to `index.html` with canonical path traversal validation (`os.path.realpath`).

#### `app/config.py`
Configuration management singleton (`settings: Settings`).
- **Zero-Dependency Dotenv Loader**: Features custom `_load_dotenv()` walking parent directories to read `.env` files without external libraries.
- **Production Safety Assertions**: `Settings.validate()` halts application startup if production mode (`APP_ENV=production`) is active with default secrets (`SECRET_KEY`), wildcard CORS (`*`), or default MinIO credentials (`minioadmin`).
- **Core Parameters**: `OLLAMA_URL`, `LLM_BACKEND`, `MODEL`, `SURREALDB_URL`, `MINIO_URL`, `MAX_WORKERS`, `MAX_FILE_SIZE`, `FILE_RETENTION_DAYS`, `STORAGE_ENCRYPTION_KEY`, and `SUPERADMIN_WALLET`.

#### `app/logging_config.py`
Provides application logging via `setup_logging(json_mode: bool)`.
- **`JSONFormatter`**: Formats log records into single-line JSON objects with UTC timestamps (`ts`), log level, logger name, message, exception stack traces, and injected context (`job_id`, `phase`, `duration_seconds`).
- **`DevFormatter`**: Produces human-friendly ANSI color-coded console logs for development.
- **Noise Suppression**: Dampens verbose polling logs from `httpx`, `httpcore`, and `surrealdb`.

#### `app/security.py`
Zero-trust security barriers protecting against network and memory abuse.
- **SSRF Defense**: `validate_webhook_url(url)` and `resolve_webhook_target(url)` block loopback addresses (`127.0.0.0/8`), RFC1918 private subnets, link-local metadata endpoints (`169.254.169.254`), and CGNAT. Returns a pinned IPv4/IPv6 target address to prevent DNS rebinding attacks.
- **Bounded Rate Limiter**: `RateLimiter` enforces fixed/sliding window limits using an in-memory dictionary bounded at `max_keys=10_000` with oldest-first eviction. Supports distributed Redis coordination via `REDIS_URL`.
- Pre-configured limiters: `auth_limiter` (10/15min), `challenge_limiter` (20/5min), `upload_limiter` (60/1hr).

#### `app/auth.py`
Dual authentication and Role-Based Access Control (RBAC).
- **Dual Flow**: Supports both JWT Bearer tokens (issued via Solana Web3 challenge-response) and API keys (`itk_<scope>_<hex>`).
- **Role Hierarchy**: `user` (0) < `admin` (1) < `superadmin` (2), enforced via `require_role()`.
- **Scope Hierarchy**: `read` (0) < `translate` (1) < `admin` (2), enforced via `require_scope()`.
- **Dynamic Wallet Promotion**: Automatically grants `superadmin` rights if the authenticated wallet matches `settings.SUPERADMIN_WALLET`.
- **Impersonation Defense**: Stamping `uid` into JWT claims prevents username change impersonation; legacy tokens without `uid` are checked against `user.username_changed_at`.

#### `app/event_bus.py`
In-process publisher/subscriber event distributor (`event_bus: EventBus`).
- **Subscriber Management**: Allows clients to register an `asyncio.Queue[JobEvent]` per `user_id` (bounded capacity 256).
- **SSE Formatting**: `JobEvent.to_sse()` formats events according to the W3C Server-Sent Events standard (`event: <type>\ndata: <json>\n\n`).
- **Backpressure Handling**: Automatically purges stale events if a slow subscriber queue saturates.

#### `app/languages.py` & `app/domains.py`
Static knowledge registries:
- **`languages.py`**: Details 15+ supported languages (`LanguageProfile`) including ISO codes, script families (`cjk`, `latin`, `cyrillic`, `arabic`), sentence delimiters, and Unicode ranges.
- **`domains.py`**: Outlines 6 translation domains (`general`, `it`, `medical`, `legal`, `finance`, `marketing`) with system persona rules, style guides, and reserved technical term lists.

---

### 3.2 Database, Models & Storage

#### `app/database.py`
Asynchronous interface to SurrealDB v3.2.4 (`SafeSurrealDB`).
- **SurrealDB v3 Table Migrations**: Runs idempotent `DEFINE TABLE IF NOT EXISTS <table_name> SCHEMALESS` statements during initialization for all 9 tables (`user`, `jobs`, `job_attempts`, `glossary`, `translation_cache`, `segment_reviews`, `payment`, `api_key`, `pending_payment`).
- **Vector Search & TM**: Implements semantic translation memory using `vector::similarity::cosine(embedding, $query_embedding)` on the `translation_cache` table.
- **Graph Edges**: Creates relational graph records connecting `jobs -> has_attempt -> job_attempts` and `jobs -> has_segment -> segment_reviews`.

#### `app/models.py`
Pydantic v2 domain schemas validating database records:
- `Job`: Core document translation job entity.
- `JobAttempt`: Execution history, error logs, and timings for retry tracking.
- `User`: Account record, wallet address, role, plan, and monthly quota usage.
- `SegmentReview`: Bilingual segment entity for in-app post-editing.
- `GlossaryTerm`: Terminology pairs for prompt injection.
- `ApiKey`: Hashed API credentials with scoped permissions.

#### `app/storage.py`
Object storage client wrapping MinIO (`StorageClient`).
- **SSE-C Encryption**: Enforces AES-256 Customer-Provided Key encryption (`SseCustomerKey`) when connecting over HTTPS. Automatically disables SSE-C with a logged warning if plain HTTP is detected.
- **Automated Lifecycle Rules**: Configures 14-day auto-expiry retention (`LifecycleConfig`) across both `uploads` and `outputs` buckets.
- **Streaming Handlers**: Yields objects in 32KB buffers to eliminate memory overhead during document download.

#### `app/worker.py`
Background translation execution engine (`WorkerPool`).
- **Unified Task Queue**: Holds worker consumer tasks pulling from an internal `asyncio.Queue[JobItem | None]`.
- **Concurrency Ceilings**: Concurrency is bounded by `settings.MAX_WORKERS` (default `1`, dynamically resizable via Superadmin API) to protect host GPU/RAM.
- **Task Pipeline Execution**: Coordinates `_run_pipeline()` through extraction, model routing, translation, confidence evaluation, and format reconstruction.
- **Signed Webhook Dispatch**: Computes HMAC-SHA256 signatures (`X-InfiTrans-Signature`) and delivers completion payloads to SSRF-validated endpoints.

---

### 3.3 LLM Abstraction & Client Layer

#### `app/llm/base.py`
Defines abstract base class `LLMClient`:
- `generate(prompt: str, system_prompt: str, ...) -> str`
- `generate_embedding(text: str) -> list[float]`
- `list_models() -> list[str]`
- `health_check() -> bool`
- `close() -> None`

#### `app/llm/factory.py`
Factory function `create_llm_client(backend: str | None = None) -> LLMClient`. Instantiates `OllamaClient` for local air-gapped deployments or `OpenAICompatClient` for cloud providers (`openai`, `openrouter`, `google`, `anthropic`, `ollama-cloud`).

#### `app/llm/model_router.py`
Multi-model resolution engine (`ModelRouter`). Implements a 5-tier fallback cascade:
1. `MODEL_{SOURCE}_{TARGET}_{DOMAIN}` (e.g. `MODEL_JA_VI_LEGAL`)
2. `MODEL_{SOURCE}_{TARGET}` (e.g. `MODEL_JA_VI`)
3. `MODEL_{SOURCE}` (e.g. `MODEL_JA`)
4. `MODEL_DOMAIN_{DOMAIN}` (e.g. `MODEL_DOMAIN_MEDICAL`)
5. Global default `settings.MODEL` (default `gemma4:31b-cloud`)

#### `app/llm/openai_compat.py`
Asynchronous HTTP client communicating with standard `/chat/completions` and `/embeddings` endpoints. Handles custom authentication headers (`Authorization: Bearer` or `x-api-key`), JSON body serialization, and output token limiting (`MAX_OUTPUT_TOKENS`).

#### `app/ollama/client.py` & `model_manager.py`
- **`client.py`**: Interacts with local Ollama daemon REST APIs (`/api/generate`, `/api/tags`, `/api/embeddings`).
- **`exceptions.py`**: Defines `OllamaError`, `OllamaConnectionError`, `OllamaTimeoutError`, and `OllamaModelError`.
- **`model_manager.py`**: Manages model memory lifecycle on 16GB host machines. Pre-warms cold models with dummy prompts and avoids reloading models already loaded in VRAM.

---

### 3.4 Translation Agent & Deterministic Reconstructors

#### `app/agent/orchestrator.py`
Pipeline coordinator executing `translate_file()`. Sequences through:
1. File format detection & routing (Office OOXML vs Visual PDF/Images).
2. Segment extraction & tag serialization.
3. Batch translation with Translation Memory querying.
4. Confidence heuristic evaluation.
5. In-place format reconstruction.
6. Post-translation verification.

#### `app/agent/extractor.py`
Deterministic segment extraction across document formats:
- **DOCX**: Traverses `word/document.xml`, replacing formatted run groupings with inline `<tagN>...</tagN>` tokens.
- **XLSX**: Reads `xl/sharedStrings.xml` and individual worksheet XML sheets, cataloging cell coordinates (`Sheet1!B4`).
- **PPTX**: Traverses `ppt/slides/slide*.xml`, preserving shape paragraphs.
- **Plaintext**: Parses `.txt`, `.md`, and `.csv` files while preserving ASCII diagram layouts and table structures.

#### `app/agent/translator.py`
Batching engine executing parallel LLM calls (`BATCH_MAX_CHARS=3000`, `BATCH_MAX_SEGMENTS=12`). Packs segments with `|||` delimiters, queries exact and vector caches, handles single-segment fallbacks on mismatch, and caches successful translations in SurrealDB.

#### `app/agent/confidence.py`
Multi-signal heuristic quality scoring:
- Source Language Leak: -0.50
- Tag Mismatch: -0.40
- Length Ratio Anomaly (<0.3 or >3.0): -0.30
- RALPH Retry Penalty: -0.10 / retry
- Cache Hit Boost: +0.20
Triaged into: `HIGH` (≥0.85), `MEDIUM` (0.60–0.84), `LOW` (<0.60).

#### `app/agent/prompt_router.py`
Dynamic super-prompt compiler combining base instructions, source language nuances, target language style rules, domain terminology, document format guidelines, and user glossaries.

#### `app/agent/xliff.py`
Bidirectional CAT tool localization exchange conforming to both XLIFF 1.2 and XLIFF 2.1 specifications.

#### Visual Document Pipeline (`classify.py`, `facts.py`, `flatassets.py`, `layout_metric.py`, `vision.py`, `regenerate.py`, `verify.py`)
- `classify.py`: Directs PDFs to the `measure` lane (born-digital) or `regenerate` lane (scans / graphic-heavy).
- `vision.py`: Typesets translated text directly onto PDF canvas layers using PyMuPDF (`fitz`), measuring bounding boxes and font sizes.
- `regenerate.py`: Synthesizes single-page HTML/CSS matching visual geometry facts, embeds extracted brand images (`flatassets.py`), and renders pixel-accurate output using headless Playwright Chromium.
- `verify.py`: Runs 5 automated model-free checks (`check_geometry`, `check_residue`, `check_assets`, `check_layout`, `check_divergence`).

#### Reconstructors (`app/agent/reconstructor/`)
- `docx.py`, `xlsx.py`, `pptx.py`: Non-destructive ZIP archive surgery. Unpacks XML members, replaces text nodes via `_ooxml.py`, deserializes `<tagN>` back into native XML runs, and repacks archives preserving namespaces and XML declarations.
- `plaintext.py`: Replaces lines while calculating monospace column alignment using `wcwidth` to maintain ASCII box art and table columns.
