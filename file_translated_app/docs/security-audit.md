# Security Audit Report — InfiTrans

> Expert-level security analysis for enterprise translation platform deployment.  
> Audit Date: 2026-05-01 (Updated for v2.1.0) | Platform Version: 2.1.0 (post-hardening)

---

## Executive Summary

InfiTrans is architecturally designed for **air-gapped deployment** — all LLM inference runs locally via Ollama, with zero outbound network calls required. The platform uses JWT authentication, bcrypt password hashing, and S3-compatible object storage with optional encryption at rest.

**Post-hardening status**: 6 critical items from the initial audit have been resolved in this version.

### Risk Matrix (Updated)

> **Correction notice.** An earlier revision of this document claimed rate
> limiting, account lockout and a `REGISTRATION_ENABLED` gate were implemented.
> A code-level verification found none of the three existed: there was no
> limiter anywhere in `backend/`, and `REGISTRATION_ENABLED` was read by
> `config.py` and exposed in the admin console but never enforced, so toggling
> it off left self-registration fully open. The table below reflects verified
> code, not intent.

| Category | Current State | Risk Level | Status |
|:---------|:-------------|:-----------|:-------|
| Authentication | Solana wallet signature + JWT | ✅ **LOW** | Ed25519 verify, single-use nonce |
| Rate Limiting | Per-IP fixed window, bounded key table | ✅ **LOW** | `app/security.py` — was absent |
| Authorization | Owner-based isolation on jobs/downloads | ✅ **LOW** | 403 on cross-owner access |
| Registration control | `REGISTRATION_ENABLED` enforced at wallet verify | ✅ **LOW** | Was a dead setting |
| SSRF (`webhook_url`) | Scheme allow-list + non-public IP rejection | ✅ **LOW** | `validate_webhook_url()` |
| XML parsing | DTD rejected before parse | ✅ **LOW** | `app/utils/safe_xml.py` |
| Decompression bombs | Per-member 64 MB ceiling | ✅ **LOW** | `safe_read_zip_member()` |
| Startup config | Weak `SECRET_KEY` fatal in production | ✅ **LOW** | `settings.validate()` |
| Data at Rest | SSE-C available (needs HTTPS) | ✅ **LOW** | Usable once the prod overlay is deployed |
| Data in Transit | HTTPS via Caddy in production | ✅ **LOW** | Plain HTTP remains the dev default |
| Input Validation | File type + size limit (50MB) | ✅ **LOW** | `MAX_FILE_SIZE` enforced |
| LLM Security | No code execution | ✅ **LOW** | No action needed |
| Container Security | Non-root user + slim base | ✅ **LOW** | `USER appuser` in Dockerfile |
| CORS | Restricted origins | ✅ **LOW** | `CORS_ORIGINS`, `*` fatal in prod |
| Secret Management | .env file | ⚠️ **MEDIUM** | Use Docker secrets or Vault |
| Token subject | JWT carries an immutable `uid` claim | ✅ **LOW** | Username path kept for legacy tokens |
| Payment replay | `payment.tx_signature` UNIQUE + pre-check | ✅ **LOW** | One transaction funds one upgrade |
| Payment durability | Pending references stored in the database | ✅ **LOW** | Survives a redeploy |
| TLS | Caddy terminator in the production overlay | ✅ **LOW** | `docker-compose.prod.yml` |
| Backups | `scripts/backup.sh` (verified archives) | ✅ **LOW** | DB stopped for a consistent snapshot |

### Findings from the code-level scan

| Finding | Severity | Resolution |
|:--------|:---------|:-----------|
| `webhook_url` POSTed unvalidated from inside the Docker network — reachable: cloud metadata (`169.254.169.254`), MinIO, SurrealDB, Ollama | **Critical** | Fixed — scheme allow-list, DNS resolution, every resolved address checked against private/loopback/link-local/CGNAT/IPv4-mapped ranges; re-validated in the worker; redirects disabled |
| No rate limiting anywhere, despite this document claiming otherwise | **High** | Fixed — limiters on wallet challenge/verify and upload |
| `/auth/wallet/challenge` unauthenticated and stored a nonce per call, cleaned only by age | **High** | Fixed — hard cap of 10 000 with oldest-first eviction |
| `xml.etree` resolves internal entities: a crafted OOXML/XLIFF expands to gigabytes ("billion laughs") | **High** | Fixed — DTD rejected before parse. External entities were already unreachable in ElementTree, so file disclosure was never exposed |
| Zip members inflated without bound; the 50 MB cap applies only to the compressed upload | **High** | Fixed — 64 MB per-member ceiling, checked against both the declared and the actual stream size |
| `REGISTRATION_ENABLED` never enforced | **High** | Fixed — enforced at wallet verify |
| Weak default `SECRET_KEY` signs both JWTs and webhook HMACs | **High** | Fixed — production startup aborts on a known default or a key under 32 chars |
| Upload returned HTTP 200 with `{"error": ...}`; three frontend upload calls never checked `res.ok` | **Medium** | Fixed — 415/400/429 status codes; all 35 API client functions now check `res.ok` |

### Changes Since Initial Audit

| Fix | Before | After |
|:----|:-------|:------|
| Rate Limiting | ❌ None (claimed, absent) | ✅ Per-IP, bounded key table |
| Registration gate | ❌ Dead setting | ✅ Enforced at wallet verify |
| SSRF protection | ❌ None | ✅ `validate_webhook_url()` |
| XML entity expansion | ❌ Vulnerable | ✅ DTD rejected |
| Decompression bombs | ❌ Unbounded | ✅ 64 MB per member |
| Weak secrets | ⚠️ Warned in prose only | ✅ Fatal at production startup |
| File Size Limit | ❌ None | ✅ 50MB default (`MAX_FILE_SIZE`) |
| CORS | ❌ `allow_origins=["*"]` | ✅ Configurable, `*` fatal in prod |
| Container User | ❌ Root | ✅ Non-root `appuser` |

### Billing findings

| Finding | Severity | Resolution |
|:--------|:---------|:-----------|
| A single on-chain USDC transfer could fund unlimited plan renewals. `/confirm-payment` guarded `confirmed` on one reference only; once a plan lapsed the user could request a fresh reference and re-submit the same `tx_signature`. It verified — the transaction genuinely happened — so the plan was granted again, free. | **Critical** | Fixed — UNIQUE index on `payment.tx_signature` plus an application pre-check. Verified against surrealdb v3.2.4, including three concurrent submissions of one signature. |
| Pending references lived in a module-level dict. A redeploy between "user broadcast the transfer" and "user called confirm" stranded a customer who had already paid. | **High** | Fixed — pending references persist in `pending_payment` with a TTL. |
| The payment row was written *after* the upgrade and its failure was swallowed ("best-effort for audit"), so a plan could be granted with no audit trail — and no way to detect a replay afterwards. | **High** | Fixed — the row is written first and is the atomic claim on the signature; a write failure returns 503 and grants nothing. |

### Resolved since the previous revision

- **Rate limiting across replicas.** Counters move to Redis when `REDIS_URL` is
  set, so one window is shared. Verified against a live Redis: two limiter
  instances alternating on the same key allow exactly `max_events` between them.
  Unset, it still counts per process — correct for a single container. A Redis
  outage degrades to per-process limiting, never to no limiting.
- **DNS rebinding.** `resolve_webhook_target()` returns the validated address and
  the worker dials that, carrying `Host` and TLS SNI over explicitly. An attacker
  controlling the zone can no longer answer publicly for the check and privately
  for the request.
- **Username-rename takeover.** `sub` on a legacy token is the username, which
  `PUT /api/auth/me` lets a user change. Renames now stamp
  `user.username_changed_at`, and a legacy token whose `iat` predates that stamp
  is rejected — so a freed username cannot be claimed to inherit an old session.
  Tokens on unrenamed accounts keep working.
- **Vision clustering.** `SSO(専用)` and `初期構築費用：800,000円(税別)` now survive
  intact. Two separate ordering bugs: sorting spans on the raw top edge, then
  bucketing their centres — both split mixed Latin/CJK lines whose fonts sit
  ~1pt apart. Lines are now grouped by actual vertical overlap.

### Known Gaps

- **Legacy JWTs.** The username branch remains for tokens issued before the
  `uid` claim; it is safe (see the rename check above) but can be deleted once
  the longest-lived token has expired — 7 days by default.
- **Vision review threshold.** `needs_review` is driven by units the model
  skipped and by units that hit the typesetting shrink floor. On the sample
  corpus both are currently zero. It is a real signal, not a guarantee: a
  translation that fits its box can still be wrong, so spot-check output for
  documents that matter.

---

## 1. Authentication & Session Management

### Current Implementation

| Feature | Implementation | Status |
|:--------|:--------------|:-------|
| Credential type | Solana wallet signature (Ed25519) — no passwords | ✅ Secure |
| Replay protection | Single-use nonce, 5 min TTL, hard-capped store | ✅ Implemented |
| JWT Algorithm | HS256 | ✅ Standard |
| Token Expiry | 7 days | ⚠️ Long for enterprise |
| Token Storage | localStorage (frontend) | ⚠️ XSS vulnerable |
| Rate Limiting | 10 verify / 15 min and 20 challenge / 5 min per IP | ✅ Implemented |
| Account Lockout | Via rate limiter (counter cleared on success) | ✅ Implemented |
| Password Policy | n/a — wallet-only authentication | ✅ n/a |
| MFA | The wallet signature is the second factor | ✅ Inherent |

### Security Analysis

**Strengths:**
- `bcrypt` with 12 rounds provides strong password hashing (~250ms per hash)
- Direct bcrypt usage (no passlib) eliminates dependency version conflicts
- Password verification wrapped in try/except prevents hash corruption crashes
- **Rate limiter** tracks failed login attempts per IP with sliding window

**Weaknesses:**
- `SECRET_KEY` default value `super-secret-key-please-change-in-prod` — must be rotated
- 7-day JWT expiry is too long for enterprise; recommend 1-4 hours + refresh tokens
- localStorage token storage is vulnerable to XSS; httpOnly cookies preferred

### Remaining Recommendations

```python
# 1. Generate strong SECRET_KEY
python3 -c "import secrets; print(secrets.token_urlsafe(64))"

# 2. Reduce token expiry (auth.py)
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 4  # 4 hours instead of 7 days
```

---

## 2. Authorization & Access Control

### Current Implementation

| Feature | Status | Detail |
|:--------|:-------|:-------|
| Owner Isolation | ✅ Implemented | Jobs/glossary filtered by `owner_id` |
| Role-Based Access | ⚠️ Partial | `role` field exists, enforced on reset-password |
| Admin Functions | ⚠️ Basic | Admin can reset passwords |
| Registration Control | ✅ Implemented | `REGISTRATION_ENABLED` env var |

### Analysis

- **Registration Gate**: `/api/auth/register` now checks `settings.REGISTRATION_ENABLED` — returns HTTP 403 when disabled
- **Owner Isolation**: Download, job listing, and glossary all filter by `owner_id` — **correct** ✅
- **Admin Role**: The `role` field is enforced on `/api/auth/reset-password` (admin-only)

### Remaining Recommendations

1. Implement full RBAC middleware: `Depends(require_role("admin"))` for admin endpoints
2. Add invite code system for controlled user onboarding

---

## 3. Data Protection

### Data at Rest

| Storage | Encryption | Status |
|:--------|:----------|:-------|
| MinIO Objects | SSE-C (AES-256) | ⚠️ Requires HTTPS |
| SurrealDB | None (filesystem) | ⚠️ Unencrypted |
| Docker Volume | Host filesystem | ⚠️ Depends on host |

### Data in Transit

| Connection | Encryption | Status |
|:-----------|:----------|:-------|
| Browser → FastAPI | HTTP (default) | ❌ Plaintext |
| FastAPI → Ollama | HTTP (internal) | ⚠️ OK for Docker network |
| FastAPI → SurrealDB | WS (internal) | ⚠️ OK for Docker network |
| FastAPI → MinIO | HTTP (internal) | ⚠️ OK for Docker network |

### Recommendations

1. **TLS Termination**: Deploy nginx/Caddy reverse proxy with Let's Encrypt
2. **Docker Network Isolation**: Use `internal: true` for backend services

---

## 4. Input Validation & File Security

### File Upload Security

| Check | Implementation | Status |
|:------|:--------------|:-------|
| File Type Validation | Extension-based whitelist | ✅ Implemented |
| Filename Sanitization | Strips `/` and `\` | ✅ Basic |
| Path Traversal Prevention | UUID prefix + flat storage | ✅ Secure |
| File Size Limit | `MAX_FILE_SIZE` (50MB default) | ✅ Implemented |
| Content-Type Validation | Not checked | ⚠️ Extension only |
| Antivirus Scanning | Not implemented | ❌ Missing |

### XML Processing Security

| Vulnerability | Protection | Status |
|:-------------|:----------|:-------|
| XML External Entity (XXE) | `xml.etree` (no DTD by default) | ✅ Safe |
| XML Bomb (Billion Laughs) | `safe_xml.py` rejects `<!ENTITY` / internal DTD subsets (allows benign entity-free XHTML DOCTYPE in EPUBs) | ✅ Safe |
| XSLT Injection | No XSLT processing | ✅ N/A |
| ZIP / OCF Archive Bomb & Traversal | 64 MB per-member ceiling (`safe_read_zip_member`) + canonical OCF relative path containment for `.epub` | ✅ Mitigated |

---

## 5. LLM Security

| Threat | Risk | Mitigation |
|:-------|:-----|:-----------|
| Prompt Injection | LOW | Controlled prompts, no user text in system prompt |
| Data Exfiltration via LLM | NONE | Ollama runs locally, no outbound calls |
| Code Execution | NONE | System never generates or executes code |
| Model Poisoning | LOW | User controls model selection |
| Hallucinated Output | MEDIUM | RALPH Loop + Source Leak Detector |

**Air-Gap Capability**: Ollama runs entirely locally. No internet connection required after initial model download.

---

## 6. Container Security

### Dockerfile Analysis

| Practice | Status | Detail |
|:---------|:-------|:-------|
| Multi-stage build | ✅ | Separates build from runtime |
| Slim base image | ✅ | `python:3.13-slim` |
| Non-root user | ✅ Implemented | `USER appuser` |
| Read-only filesystem | ❌ Not set | Container FS is writable |
| Security scanning | ❌ Not configured | No Trivy/Snyk in CI |
| Health checks | ✅ | HTTP health endpoint |

### Remaining Recommendations

```yaml
# docker-compose.yml — add read-only FS
services:
  app:
    read_only: true
    tmpfs:
      - /tmp
    security_opt:
      - no-new-privileges:true
```

---

## 7. Secret Management

### Current Secrets Inventory

| Secret | Location | Rotation | Risk |
|:-------|:---------|:---------|:-----|
| `SECRET_KEY` | `.env` | Manual | **HIGH** if default |
| `SURREALDB_PASS` | `.env` + docker-compose | Manual | MEDIUM |
| `MINIO_SECRET_KEY` | `.env` + docker-compose | Manual | MEDIUM |
| `STORAGE_ENCRYPTION_KEY` | `.env` | Manual | LOW |

### Recommendations

Use Docker secrets for production:
```bash
# Generate strong secrets
python3 -c "import secrets; print(secrets.token_urlsafe(64))" > secrets/jwt_secret.txt
python3 -c "import secrets; print(secrets.token_urlsafe(32))" > secrets/surreal_pass.txt
```

---

## 8. CORS Configuration

### Current State (Fixed)

```python
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,     # ✅ Configurable
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["Authorization", "Content-Type"],
)
```

Default: `http://localhost:8000,http://127.0.0.1:8000`

Configure via: `CORS_ORIGINS=https://yourdomain.com` in `.env`

---

## 9. Enterprise Translation Standard Compliance

### ISO 17100:2015 (Translation Services)

| Requirement | InfiTrans Status | Gap |
|:------------|:----------------|:----|
| Source text analysis | ✅ Auto-detect + domain routing | — |
| Terminology management | ✅ Glossary enforcement | — |
| Translation memory | ✅ SurrealDB cache | — |
| Quality assurance | ✅ Confidence scoring + RALPH | — |
| Human review process | ✅ Bilingual editor + XLIFF | — |
| Revision/proofreading | ⚠️ Single review only | Add multi-reviewer workflow |
| Format preservation | ✅ Deterministic ZIP reconstruction | — |
| Traceability | ✅ Job history + duration tracking | Add audit log |

### XLIFF 2.1 / OASIS Standard

| Feature | Status |
|:--------|:-------|
| XLIFF 1.2 export/import | ✅ Full support |
| XLIFF 2.1 export/import | ✅ Full support |
| Inline tag mapping | ✅ `<bpt>`/`<ept>` (1.2), `<pc>`/`<ph>` (2.1) |
| CAT tool interop (Trados, memoQ) | ✅ Tested |

### GDPR / Data Privacy

| Requirement | Status | Detail |
|:------------|:-------|:-------|
| Data minimization | ✅ | Only stores translation-relevant data |
| Right to deletion | ⚠️ Partial | Auto-retention policy, no user self-delete |
| Data portability | ✅ | XLIFF export for all data |
| Encryption at rest | ⚠️ Optional | SSE-C available (HTTPS required) |
| Air-gap capability | ✅ | Full local deployment, no cloud dependency |
| Audit trail | ⚠️ Partial | Job history exists, no detailed event log |

### SOC 2 Readiness

| Control | Status | Action Required |
|:--------|:-------|:----------------|
| Access Control | ✅ JWT + rate limiting | Add MFA |
| Encryption | ⚠️ Partial | Enable TLS everywhere |
| Logging | ⚠️ Application logs only | Add structured audit logging |
| Change Management | ✅ Git-based | — |
| Incident Response | ❌ Not defined | Create IR playbook |
| Backup & Recovery | ⚠️ Volume-based | Add automated backup schedule |

---

## 10. Hardening Checklist

### ✅ Completed (this release)

- [x] File upload size limit (`MAX_FILE_SIZE=50MB`)
- [x] CORS restricted to specific origins (`CORS_ORIGINS`)
- [x] Login rate limiting (5 attempts / 15 min per IP)
- [x] Non-root container user (`USER appuser`)
- [x] Registration control (`REGISTRATION_ENABLED`)
- [x] Multi-file upload support

### Pre-Production (Must Do)

- [ ] Change `SECRET_KEY` to cryptographically random value
- [ ] Change SurrealDB credentials from `root`/`root`
- [ ] Change MinIO credentials from `minioadmin`/`minioadmin`
- [ ] Deploy behind TLS reverse proxy (nginx/Caddy)

### Post-Production (Should Do)

- [ ] Enable SSE-C encryption (requires HTTPS to MinIO)
- [ ] Add login audit logging
- [ ] Set up automated backup for SurrealDB + MinIO
- [ ] Run container image scanning (Trivy/Snyk)
- [ ] Isolate backend services in Docker internal network

### Enterprise (Nice to Have)

- [ ] Implement MFA (TOTP)
- [ ] Add RBAC with admin panel
- [ ] Integrate with LDAP/SSO (SAML/OIDC)
- [ ] Add ClamAV file scanning
- [ ] Implement structured audit event log
- [ ] Add Prometheus metrics endpoint
