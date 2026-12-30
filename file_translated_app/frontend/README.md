# InfiTrans Frontend — Enterprise Web Platform

The frontend for **InfiTrans** is an enterprise Single Page Application (SPA) designed for multi-tenant document localization, interactive segment review, and on-chain billing. Built with **SvelteKit 2**, **Svelte 5 Runes**, **Tailwind CSS**, and **Solana Web3**, it connects to the FastAPI backend via authenticated REST APIs and real-time Server-Sent Events (SSE).

---

## Architecture & Technology Stack

- **Framework**: [SvelteKit 2](https://svelte.dev/docs/kit) (`@sveltejs/kit` v2.57) configured with `@sveltejs/adapter-static` for fast, CDN-ready SPA delivery.
- **UI Engine**: [Svelte 5](https://svelte.dev/) with reactive runes (`$state`, `$derived`, `$props`, `$effect`).
- **Build Tool**: [Vite 8](https://vite.dev/) with TypeScript and HMR.
- **Styling**: Tailwind CSS with dark-mode support and custom typography.
- **Web3 Wallet Integration**: `@solana/web3.js` and `@solana/spl-token` supporting Phantom, Solflare, and Backpack wallets.
- **Internationalization (i18n)**: [Paraglide-JS](https://inlang.com/m/gerre34r/library-inlang-paraglideJs) (`@inlang/paraglide-js`) for compiled, type-safe multilingual UI messages (English, Vietnamese, Japanese).
- **Streaming**: Native browser `fetch` streaming reader consuming Server-Sent Events (SSE) with `Authorization: Bearer` headers.

---

## Key Features

### 1. Web3 Solana Wallet Authentication
- **Ed25519 Challenge Flow**:
  1. Frontend requests a cryptographic nonce challenge from `GET /api/auth/challenge?wallet=<pubkey>`.
  2. User signs the formatted nonce message using their browser wallet (Phantom / Solflare).
  3. Frontend submits the signature to `POST /api/auth/verify`.
  4. Backend verifies the signature on-chain and returns a signed JWT access token.
- **Auth Store**: Reactive authentication state in `src/lib/stores/auth.ts` maintaining public keys, usernames, roles (`user`, `admin`, `superadmin`), and active JWTs.

### 2. Real-Time Document Translation Dashboard
- **Drag-and-Drop Uploader**: Supports 13 document formats (`.docx`, `.xlsx`, `.pptx`, `.epub`, `.pdf`, `.png`, `.jpg`, `.jpeg`, `.webp`, `.tiff`, `.md`, `.txt`, `.csv`).
- **SSE Progress Streaming**: Streams live status from `GET /api/jobs/stream`:
  - Extraction progress
  - LLM batch translation chunk counter (`completed / total`)
  - Reconstruction status
  - 11-step verification gate metrics (geometry, layout fidelity, residue, rhythm)
- **Automatic Polling Fallback**: Smoothly falls back to periodic polling if SSE streaming is interrupted.

### 3. Interactive Segment Review Editor (`/jobs/[id]/review`)
- **Computer-Assisted Translation (CAT)**: Segment-by-segment visual editor displaying source and target text.
- **Confidence Badge Filtering**: Filters segments by confidence scores:
  - 🟢 **High** ($\ge 0.85$): Confirmed reliable; one-click bulk approval (`POST /api/jobs/{id}/segments/approve-all`).
  - 🟡 **Medium** ($0.60 - 0.84$): Recommended for linguist review.
  - 🔴 **Low** ($< 0.60$): Flagged for potential source residue leakage or tag anomalies.
- **In-Browser Reconstruct**: Reconstructs final files directly from reviewed segments via `POST /api/jobs/{id}/segments/reconstruct`.
- **Bilingual XLIFF Round-Trip**: Download and upload reviewed `.xlf` files (OASIS standard 2.1 or 1.2).

### 4. Solana Pay & SPL Token Billing
- **USDC Payments**: Direct integration with Solana blockchain to replenish translation credits.
- **Atomic Quotas**: Real-time balance and API request quota tracking in `/billing`.

### 5. Multi-Language UI (Paraglide-JS)
- UI translations defined in `project.inlang` and compiled into `src/lib/paraglide/messages.js`.
- Instant zero-reload language switching between English, Vietnamese, and Japanese.

---

## Route Structure

```
src/routes/
├── +layout.svelte                # Root shell, wallet provider, navigation bar, footer
├── (marketing)/                  # Public landing and marketing routes
│   ├── +page.svelte              # Landing page with feature showcases and demo video
│   ├── pricing/                  # Plan tiers and Solana Pay calculator
│   └── api-docs/                 # Interactive OpenAPI / Swagger API reference
├── (auth)/                       # Web3 wallet connection and registration
│   ├── login/                    # Wallet challenge sign-in
│   └── register/                 # New user onboarding modal
├── (app)/                        # Protected enterprise application workspace
│   ├── jobs/
│   │   ├── +page.svelte          # Translation job list, uploader modal, filters
│   │   └── [id]/
│   │       ├── +page.svelte      # Live translation monitor and download center
│   │       └── review/           # Interactive segment review editor
│   ├── glossary/                 # Terminology glossary manager (.csv, .tsv, .xlsx, .json)
│   ├── billing/                  # Solana USDC transaction history and credit replenishment
│   └── keys/                     # REST API key provisioning and rate limits
└── admin/                        # Superadmin operations console
    ├── users/                    # Multi-tenant user RBAC management
    └── system/                   # Server topology, worker pool depth, and queue metrics
```

---

## Getting Started

### Prerequisites

- **Node.js**: `>= 20.0` or **Bun**: `>= 1.3`
- **InfiTrans Backend**: Running at `http://localhost:8000` (or configured via `.env`)

### Installation

```bash
# Navigate to the frontend directory
cd file_translated_app/frontend

# Install dependencies via npm or bun
npm install
# or: bun install
```

### Environment Configuration

Create a `.env` file in `file_translated_app/frontend/`:

```env
# Backend API base URL
VITE_API_URL=http://localhost:8000

# Solana Cluster configuration (devnet | testnet | mainnet-beta)
VITE_SOLANA_NETWORK=devnet

# Solana JSON RPC Endpoint
VITE_SOLANA_RPC=https://api.devnet.solana.com
```

### Development Scripts

```bash
# Start Vite development server with HMR at http://localhost:5173
npm run dev

# Compile Paraglide i18n messages, synchronize SvelteKit types, and run svelte-check
npm run check

# Watch mode for continuous type checking and i18n compilation
npm run check:watch

# Build static production SPA into build/
npm run build

# Preview the production static build locally
npm run preview
```

---

## Build & Deployment

The frontend compiles to a static Single Page Application via `@sveltejs/adapter-static` and is served either:
1. **Via FastAPI (Production Docker Container)**: Built in Stage 1 of `file_translated_app/Dockerfile` and mounted as static assets in FastAPI (`app/main.py`), served at `/`.
2. **Via Standalone Web Server / CDN**: Static files in `build/` deployed to Cloudflare Pages, Vercel, or AWS S3 + CloudFront.

All SPA routes redirect to `/index.html` for client-side routing resolution.
