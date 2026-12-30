# Frontend Architecture Reference: SvelteKit 2 SPA

**Target Directory**: `file_translated_app/frontend/src/`  
**Framework**: SvelteKit 2 (`@sveltejs/kit` v2.57.0) with Svelte 5 (`svelte` ^5.55.2)  
**Compilation Target**: Single Page Application (SPA) via `@sveltejs/adapter-static` with `fallback: 'index.html'`  
**Bundler**: Vite 8.0.7 with `@sveltejs/vite-plugin-svelte` v7.0.0  
**Internationalization**: `@inlang/paraglide-js` compiler-based i18n (EN, VI, JA, ZH)  
**Web3 Engine**: `@solana/web3.js` v1.98.0 & `@solana/spl-token` v0.4.12

---

## 1. System Overview & Technology Stack

The `file_translated_app` frontend is an enterprise web interface engineered for zero-server-rendering overhead, fast client-side reactivity, and seamless Web3 interaction.

```mermaid
graph TD
    subgraph Build Pipeline
        Inlang[Inlang Compiler: project.inlang] -->|Generates runtime & messages.js| ParaglideDir[src/lib/paraglide/]
        Vite[Vite 8 + Svelte 5] --> Polyfill[Node Buffer Polyfill for @solana/web3.js]
        Polyfill --> AdapterStatic[@sveltejs/adapter-static]
        AdapterStatic --> BuildDir[frontend/build/ SPA output]
    end

    subgraph Production Runtime
        BuildDir --> DockerStage[COPY --from=frontend-builder /frontend/build]
        DockerStage --> FastAPISPA[FastAPI serve_spa catch-all in app/main.py]
        FastAPISPA --> Browser[Client Browser: HTML5 History Routing]
    end
```

### Key Tooling & Dependency Matrix
- **SvelteKit 2 & Svelte 5**: Modern reactive runes and component rendering with zero runtime compilation cost.
- **`@sveltejs/adapter-static`**: Configured in `svelte.config.js` with `pages: 'build'`, `assets: 'build'`, `fallback: 'index.html'`, and `prerender: true`, `ssr: false` in `src/routes/+layout.ts`.
- **Node.js Buffer Polyfill**: `@solana/web3.js` relies on Node.js `Buffer`. Configured in `vite.config.ts` via `define: { 'globalThis.Buffer': 'globalThis.Buffer' }` and `buffer` npm package alias.
- **Dark Glassmorphism Design System**: Tailored CSS custom properties in `src/app.css` (`--bg-primary: #0a0f1c`, `--accent: #14b8a6`, `--bg-card: #111827`, custom backdrop filters, and subtle glow shadows).

---

## 2. Routing Layout & All 16 Route Surfaces

### 2.1 Physical Filesystem Layout
SvelteKit route groups (enclosed in parentheses) organize access control without polluting the URL structure:

```
frontend/src/routes/
├── +layout.svelte              # Root shell (loads app.css & ToastContainer)
├── +layout.ts                  # SPA configuration (ssr=false, prerender=true)
├── (marketing)/                # Public marketing & informational surfaces
│   ├── +layout.svelte          # Marketing navigation bar & footer
│   ├── +page.svelte            # URL: / (Landing Page)
│   ├── api-docs/
│   │   └── +page.svelte        # URL: /api-docs (Interactive API Reference)
│   └── pricing/
│       └── +page.svelte        # URL: /pricing (Tier Pricing & Crypto Info)
├── (auth)/                     # Authentication surfaces
│   └── login/
│       └── +page.svelte        # URL: /login (Phantom Wallet Connect & Verify)
└── (app)/                      # Authenticated application workspace
    ├── +layout.svelte          # Authenticated topbar with wallet & auth guard
    ├── translate/
    │   └── +page.svelte        # URL: /translate (Workspace & Job Monitor)
    ├── settings/
    │   └── +page.svelte        # URL: /settings (Profile, Billing, API Keys)
    └── admin/                  # Superadmin management portal
        ├── +layout.svelte      # Superadmin sidebar & role guard
        ├── +page.svelte        # URL: /admin (Overview Analytics & KPI Cards)
        ├── billing/
        │   └── +page.svelte    # URL: /admin/billing (Revenue Analytics)
        ├── jobs/
        │   └── +page.svelte    # URL: /admin/jobs (Global Job Governance)
        ├── system/
        │   └── +page.svelte    # URL: /admin/system (Diagnostics & Config)
        └── users/
            └── +page.svelte    # URL: /admin/users (User Accounts & Quotas)
```

### 2.2 Complete 16-Route Architectural Reconciliation Matrix

The platform fulfills all 16 conceptual route surfaces through a modern SPA paradigm that balances dedicated URL pages with reactive modals, panels, and live streams:

| # | Conceptual Route | Implementation Surface | Architectural Design Pattern |
|:---:|:---|:---|:---|
| 1 | `/` | `src/routes/(marketing)/+page.svelte` | **Public Landing Page**: Hero section, air-gapped security advantages, format capabilities (OOXML, EPUB, PDF, Vision), bilingual feature highlights, and CTA. |
| 2 | `/admin` | `src/routes/(app)/admin/+page.svelte` | **Superadmin Dashboard**: KPI metrics (users, jobs, USDC revenue, MinIO storage), recent jobs table, system health indicators. Guarded by `superadmin` role. |
| 3 | `/auth` | `src/routes/(auth)/login/+page.svelte` | **Solana Phantom Login**: Wallet connection, cryptographic challenge signing, Ed25519 signature verification, automatic user registration, and JWT issuance. |
| 4 | `/batch` | Integrated into `/translate` (`UploadZone.svelte`) | **Batch Upload Engine**: Multi-file drop zone (`accept=".docx,.xlsx,.pptx,.epub,.pdf,.png,.jpg,.jpeg,.webp,.tiff,.csv,.txt,.md"`, `multiple`). Sequential file upload with batch progress counters. |
| 5 | `/dashboard` | `src/routes/(app)/translate/+page.svelte` | **Workspace Hub**: Language selector bar, upload drop zone, advanced tools drawer, and live translation jobs monitor. |
| 6 | `/docs` | `src/routes/(marketing)/api-docs/+page.svelte` | **Developer API Documentation**: Interactive reference detailing API keys, scopes (`read`, `translate`, `admin`), webhooks with HMAC signatures, and curl examples. |
| 7 | `/editor/[id]` | Modal in `/translate` (`BilingualEditor.svelte`) | **Bilingual Review Editor**: Side-by-side segment review, auto-growing textareas, debounced auto-save (400ms), 5-signal confidence badges, filter by status, "Approve all HIGH", and in-editor document reconstruction. |
| 8 | `/glossary` | Panel in `/translate` & `/settings` (`GlossaryTable.svelte`) | **Terminology Management**: Per-domain glossary viewer, CSV upload (`replace_old` toggle), term deletion, and automatic prompt injection during translation. |
| 9 | `/history` | Persistent Job Stream in `/translate` (`JobCard.svelte`) | **Translation History**: Real-time list of current and past translation jobs. Displays timestamps, language pairs, 5-phase pipeline progress, duration, segment counts, download buttons, retry triggers, and two-step delete confirmations. |
| 10 | `/jobs` | `/translate` (User) & `/admin/jobs` (Superadmin) | **Job Management**: End users manage their jobs on `/translate`; platform administrators view and filter all jobs across the platform by status on `/admin/jobs`. |
| 11 | `/jobs/[id]` | Integrated into `JobCard.svelte` (`job.id`) | **Single Job Detail & Controller**: Managed in-place by `JobCard.svelte` using the unique SurrealDB record ID (`jobs:<uuid>`). Displays real-time progress percentages, error messages, and actions. |
| 12 | `/profile` | Section in `src/routes/(app)/settings/+page.svelte` | **User Profile**: Display of connected Solana wallet address, editable username with server validation, and current account role badge. |
| 13 | `/settings` | `src/routes/(app)/settings/+page.svelte` | **Account & Billing Hub**: Profile editing, Solana USDC payment upgrades, monthly usage progress bar, and API key provisioning/revocation. |
| 14 | `/status/[id]` | Real-time SSE in `JobCard.svelte` via `subscribeJobEvents` | **Live Status Pipeline**: Real-time progress updates pushed over SSE (`/api/jobs/stream?token=...`). Advances through: `queued` → `extracting` → `translating` → `reconstructing` → `completed`. |
| 15 | `/team` | `src/routes/(app)/admin/users/+page.svelte` | **User & Team Administration**: Superadmin user management table with search, plan filters, role assignment (`user`, `admin`, `superadmin`), account status toggling, and monthly page usage monitoring. |
| 16 | `/translate` | `src/routes/(app)/translate/+page.svelte` | **Primary Translation Workspace**: Core entry point for authenticated users. Coordinates `LanguageBar`, `UploadZone`, `GlossaryTable`, `XliffImport`, `JobCard`, and `BilingualEditor`. |

---

## 3. Component Suite & Custom SVG Icon System

### 3.1 Primary Application Components (`lib/components/`)

1. **`UploadZone.svelte`**:
   - Drag-and-drop document upload interface with multi-file support.
   - Props: `exportXliff` (bool), `xliffVersion` ('2.1' | '1.2'), `noTranslate` (bool).
   - Reactive states: `isDragging`, `isUploading`, `uploadCurrent`, `uploadTotal`.
   - File format badges: DOCX, XLSX, PPTX, EPUB, PDF, PNG, JPG, JPEG, WEBP, TIFF, CSV, TXT, MD. Appends selected language pair and domain from `$config` store to `FormData`.

2. **`BilingualEditor.svelte`**:
   - Fullscreen modal for side-by-side human review and post-editing of translated segments.
   - Props: `jobId: string | null`.
   - Segment review table with auto-growing target textareas.
   - Debounced auto-save (400ms delay) issuing `PUT /api/jobs/{job_id}/segments/{index}`.
   - 5-signal heuristic confidence badges: HIGH (≥85%, green), MEDIUM (60–84%, yellow), LOW (<60%, red).
   - "Approve all HIGH" bulk action and "Save & Export" in-editor reconstruction.

3. **`GlossaryTable.svelte`**:
   - Domain-specific terminology management table.
   - Reactively reloads terms whenever `$currentDomain` changes in the workspace.
   - Supports CSV bulk upload (`POST /api/glossary/upload`) with column detection (`Source, Target, Context`).
   - Single-term deletion via `DELETE /api/glossary/{id}` with confirmation prompt.

4. **`JobCard.svelte`**:
   - Real-time progress card representing an individual translation job.
   - 5-step visual pipeline: `queued` → `extracting` → `translating` → `reconstructing` → `completed`.
   - Shimmer-animated progress bar with percentage readout.
   - Actions: "Download File", "Review & Edit", "Download XLIFF", "Upload XLIFF", "Retry", and 2-step "Remove".

5. **`LanguageBar.svelte`**:
   - Translation pair and domain selector bar.
   - Two-way bound to `$sourceLang`, `$targetLang`, and `$currentDomain` stores.
   - Includes "Auto Detect" source mode and quick swap button.

6. **`LanguageSwitcher.svelte`**:
   - Dropdown selector for global UI localization.
   - Supports 4 compiler-backed languages: English (`en`), Tiếng Việt (`vi`), 日本語 (`ja`), 中文 (`zh`).

7. **`ToastContainer.svelte`**:
   - Fixed-position notification container at `top: 24px; right: 24px; z-index: 9999`.
   - Smooth Svelte transitions: `fly` in and `fade` out.
   - Variants: `toast-success`, `toast-error`, `toast-info`.

8. **`XliffImport.svelte`**:
   - Standalone reconstructor panel for offline CAT tool workflows.
   - Dual drop slots for original document and reviewed `.xlf` file.
   - Streams reconstructed document directly from `POST /api/import-xliff`.

### 3.2 Bespoke SVG Icon System (`lib/components/icons/`)
The application includes 25 custom SVG icon components with configurable `size` (default: 20) and `color` (default: `'currentColor'`):

- `IconAlertTriangle.svelte`: Error alerts and warnings
- `IconChart.svelte`: Statistics headers in BilingualEditor
- `IconCheck.svelte`: Inline confirmations
- `IconCheckCircle.svelte`: Job completed badges & plan features
- `IconChevronRight.svelte`: Navigation links & CTAs
- `IconClock.svelte`: Active job duration and queue indicators
- `IconDownload.svelte`: File & XLIFF download triggers
- `IconEdit.svelte`: Review editor modal triggers
- `IconExtract.svelte`: Extraction phase indicator
- `IconFile.svelte`: Document file representation
- `IconFileText.svelte`: XLIFF file and glossary markers
- `IconFilter.svelte`: Segment status filtering
- `IconGlobe.svelte`: UI localization language switcher
- `IconLanguages.svelte`: Language pair selectors
- `IconLogo.svelte`: InfiTrans branding logo
- `IconLogout.svelte`: Session sign-out
- `IconReconstruct.svelte`: Format reconstruction action
- `IconSave.svelte`: Save and export actions
- `IconSearch.svelte`: Search input indicators
- `IconSpinner.svelte`: Animated loading indicators
- `IconSwap.svelte`: Language pair swap button
- `IconTrash.svelte`: Delete buttons & purge triggers
- `IconUpload.svelte`: Upload drop zone & file pickers
- `IconUser.svelte`: User profile & wallet indicator
- `IconX.svelte`: Modal dismiss & toast close triggers

---

## 4. State Management, i18n & Web3 Authentication Flow

### 4.1 Svelte Reactive Stores (`src/lib/stores/`)

```
src/lib/stores/
├── auth.ts       # Authentication, user profile, role, session initialization
├── config.ts     # Languages, domains, translation pair preferences
├── i18n.ts       # Paraglide UI localization switcher store
└── toast.ts      # Global notification queue and toast dispatcher
```

1. **`auth.ts`**:
   - Stores: `isAuthenticated` (`writable<boolean>`), `user` (`writable<User | null>`).
   - Session Bootstrapping: Reads `access_token` from `localStorage`, decodes JWT payload client-side via `atob()` for instant UI hydration, and verifies token via `GET /api/auth/me`. If invalid (401), clears storage and resets store.
   - Helpers: `logout()` and `shortWallet(addr)` (e.g. `3ryq...eu3G`).

2. **`config.ts`**:
   - Stores: `languages`, `domains`, `sourceLang`, `targetLang`, `currentDomain`.
   - Hydrates options from `/api/languages` and `/api/domains`.
   - Persists user preferences to `localStorage` (`tr_sourceLang`, `tr_targetLang`, `tr_domain`).

3. **`i18n.ts`**:
   - Store: `uiLang` (`writable<AvailableLanguageTag>`).
   - Resolves active language: `localStorage.getItem('ui_lang')` -> `navigator.language` -> `'en'`.
   - `setLanguage(lang)`: Invokes Paraglide's `setLanguageTag(lang)`, updates `localStorage`, and triggers re-render.

4. **`toast.ts`**:
   - Store: `toastStore` holding array of active notifications.
   - `showToast(message, type, duration = 4000)`.

### 4.2 Paraglide JS Compiler Architecture
Internationalization is fully compiled into type-safe JavaScript functions:
- **Configuration (`project.inlang/settings.json`)**: Configures `sourceLanguageTag: "en"` and `languageTags: ["en", "vi", "ja", "zh"]`.
- **Dictionaries (`frontend/messages/`)**: `en.json`, `vi.json`, `ja.json`, `zh.json` (240+ keys each).
- **Compile Step**: `npx @inlang/paraglide-js compile --project project.inlang --outdir src/lib/paraglide` produces tree-shakeable functions in `src/lib/paraglide/messages.js`.
- **Usage**:
  ```svelte
  <script lang="ts">
      import * as m from '$lib/paraglide/messages';
  </script>
  <h1>{m.login_title()}</h1>
  ```

### 4.3 Solana Web3 Phantom Authentication Sequence

```mermaid
sequenceDiagram
    autonumber
    actor User
    participant Phantom as Phantom Wallet (Extension)
    participant FE as SvelteKit Frontend (login/+page.svelte)
    participant API as FastAPI Backend (wallet_auth.py)
    participant DB as SurrealDB (user table)

    User->>FE: Click "Connect Phantom"
    FE->>Phantom: window.phantom.solana.connect()
    Phantom-->>FE: Public Key (Base58 address)
    
    FE->>API: POST /api/auth/wallet/challenge { wallet_address }
    API->>API: Generate 16-byte random hex nonce
    API->>API: Store nonce in memory (TTL: 300s, max 10k)
    API-->>FE: 200 OK { nonce, message }
    
    FE->>Phantom: phantom.signMessage(TextEncoder.encode(message), 'utf8')
    User->>Phantom: Approve signature in popup
    Phantom-->>FE: Ed25519 signature bytes
    
    FE->>API: POST /api/auth/wallet/verify { wallet_address, signature, nonce }
    API->>API: Verify Ed25519 signature via PyNaCl
    API->>DB: Query user WHERE wallet_address = $addr
    
    alt User Not Found
        API->>DB: CREATE user { username: "wallet_...", wallet_address, role: "user", plan: "free" }
    end
    
    API->>API: Generate JWT Access Token (sub, uid, username)
    API-->>FE: 200 OK { access_token, user: {...} }
    
    FE->>FE: localStorage.setItem('access_token', token)
    FE->>FE: Update $isAuthenticated and $user stores
    FE->>User: Redirect to /translate
```

### 4.4 Solana SPL USDC Payments (`src/lib/solana-pay.ts`)
- Tier upgrades: Pro ($29 USDC), Enterprise ($99 USDC).
- `createPayment(planId)` calls `POST /api/billing/create-payment` for cryptographic reference and treasury address.
- `sendUsdcPayment()` derives Associated Token Accounts (ATAs) via `@solana/spl-token`.
- User signs transfer transaction via Phantom `signAndSendTransaction()`.
- Client awaits on-chain confirmation, then calls `POST /api/billing/confirm-payment` with transaction signature. Backend verifies SPL balances on-chain and applies instant plan upgrade.
