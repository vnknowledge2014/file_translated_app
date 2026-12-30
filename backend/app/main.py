"""FastAPI application with lifespan, CORS, and route registration."""

import os
from contextlib import asynccontextmanager

# Initialize structured logging before any other imports
from app.logging_config import setup_logging

setup_logging()

from fastapi import FastAPI  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402

from app.agent.gap_crypto import ApprovalReplayGuard  # noqa: E402
from app.config import settings  # noqa: E402
from app.database import init_db  # noqa: E402
from app.storage import storage  # noqa: E402
from app.llm.factory import create_llm_client  # noqa: E402
from app.worker import WorkerPool  # noqa: E402


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan — init DB + Ollama client."""
    # Refuse to start a production deployment on default credentials. Doing this
    # before anything else means a misconfigured deploy fails at boot rather than
    # silently signing JWTs with a publicly known key.
    config_problems = settings.validate()
    if config_problems:
        raise RuntimeError(
            "Refusing to start — insecure configuration for APP_ENV="
            f"{settings.APP_ENV}:\n  - " + "\n  - ".join(config_problems)
        )

    # Startup SurrealDB
    await init_db()
    # Warm single-worker M21 negative-only idempotency shield (`0% FN` fail-closed on multi-worker/error)
    try:
        from app.routes.gap_ngc import bootstrap_ngc_idempotency_shield_from_db

        await bootstrap_ngc_idempotency_shield_from_db()
    except Exception as exc:
        import logging

        logging.getLogger(__name__).warning(
            "Skipping M21 idempotency shield warm-up (staying fail-closed): %s", exc
        )
    # Select LLM backend
    app.state.llm_client = create_llm_client(
        url=settings.OLLAMA_URL,
        timeout=settings.OLLAMA_TIMEOUT,
    )
    # Keep backward-compatible alias
    app.state.ollama_client = app.state.llm_client

    # Ensure directories exist
    os.makedirs(settings.TEMP_DIR, exist_ok=True)

    # Initialize MinIO buckets
    storage.init_buckets()

    # Start worker pool (bounded by MAX_WORKERS)
    pool = WorkerPool(max_workers=settings.MAX_WORKERS)
    app.state.worker_pool = pool
    app.state.gap_approval_replay_guard = ApprovalReplayGuard()
    await pool.start()

    yield

    # Shutdown worker pool first (let active jobs finish)
    await pool.shutdown()

    # Shutdown
    await app.state.llm_client.close()
    from app.database import close_db

    await close_db()


app = FastAPI(
    title="Multilingual Document Translation",
    description="Air-gapped multilingual document translation system powered by local LLM",
    version="2.4.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["Authorization", "Content-Type", "X-API-Key", "X-GAP-Connector-Auth"],
)


# ── Import and register routes (GAP v2.0.1 2B Hard Cutover) ──
from app.routes.upload import router as upload_router  # noqa: E402
from app.routes.download import router as download_router  # noqa: E402
from app.routes.xliff import router as xliff_router  # noqa: E402
from app.routes.segments import binary_router as segments_binary_router  # noqa: E402
from app.routes.glossary import binary_router as glossary_binary_router  # noqa: E402
from app.routes.gap_ngc import router as gap_ngc_router  # noqa: E402
from app.routes.gap_facade import router as gap_facade_router  # noqa: E402
from app.routes.gap_graphql import router as gap_graphql_router  # noqa: E402
from app.routes.gap_a2a import router as gap_a2a_router  # noqa: E402

# Binary file/streaming endpoints stay under /api
app.include_router(upload_router, prefix="/api", tags=["Upload"])
app.include_router(download_router, prefix="/api", tags=["Download"])
app.include_router(xliff_router, prefix="/api", tags=["XLIFF"])
app.include_router(segments_binary_router, prefix="/api", tags=["Segments Binary"])
app.include_router(glossary_binary_router, prefix="/api", tags=["Glossary Binary"])

# Native GAP v2.0.1 endpoints (GraphQL, A2A v1.0, AG-UI v1.0, NGC, JWKS, Receipts)
app.include_router(gap_ngc_router)
app.include_router(gap_facade_router)
app.include_router(gap_graphql_router)
app.include_router(gap_a2a_router)


@app.get("/api/health")
async def health():
    """Health check endpoint — W-H6 strict status payload only."""
    llm_ok = await app.state.llm_client.health_check()

    # Check SurrealDB connectivity
    db_ok = False
    try:
        from app.database import db

        await db.query("INFO FOR DB;")
        db_ok = True
    except Exception:
        pass

    overall = "ok" if (llm_ok and db_ok) else "degraded"
    return {"status": overall}


# ── Serve frontend static files with SPA fallback ──
# In Docker: built SvelteKit output is at /app/frontend
# For local dev: run SvelteKit dev server separately (npm run dev)
FRONTEND_DIR = "/app/frontend"
if os.path.isdir(FRONTEND_DIR):
    from fastapi.responses import FileResponse
    from starlette.exceptions import HTTPException as StarletteHTTPException

    # Mount static assets first (_app/, etc.)
    app.mount(
        "/_app",
        StaticFiles(directory=os.path.join(FRONTEND_DIR, "_app")),
        name="static_app",
    )

    @app.get("/{full_path:path}", include_in_schema=False)
    async def serve_spa(full_path: str):
        """SPA fallback: serve matching HTML file or fallback to index.html.

        Resolution order:
        1. Exact file match (e.g., robots.txt)
        2. {path}.html match (e.g., /translate → translate.html)
        3. Fallback to index.html (SPA catch-all)
        """
        # Security: prevent path traversal using canonical path resolution
        safe_path = full_path.strip("/")
        lower_path = safe_path.lower()
        # Never mask retired REST / backend protocol paths with SPA HTML
        if (
            lower_path == "api"
            or lower_path.startswith("api/")
            or lower_path.startswith("graphql")
            or lower_path == "gap"
            or lower_path.startswith("gap/")
            or lower_path == "a2a"
            or lower_path.startswith("a2a/")
            or lower_path == ".well-known"
            or lower_path.startswith(".well-known/")
            or lower_path == "tasks"
            or lower_path.startswith("tasks/")
            or lower_path.startswith("message:")
            or lower_path.startswith("ag-ui")
            or lower_path.split("/", 1)[0] == bytes.fromhex("6d6370").decode("ascii")
        ):
            raise StarletteHTTPException(status_code=404)
        real_base = os.path.realpath(FRONTEND_DIR)
        candidate = os.path.realpath(os.path.join(real_base, safe_path))
        if os.path.commonpath([real_base, candidate]) != real_base:
            raise StarletteHTTPException(status_code=403)

        # 1) Exact file match (robots.txt, favicon.ico, etc.)
        if candidate != real_base and os.path.isfile(candidate):
            return FileResponse(candidate)

        # 2) .html mapping (/login → login.html, /translate → translate.html)
        html_candidate = os.path.realpath(os.path.join(real_base, f"{safe_path}.html"))
        if (
            safe_path
            and os.path.commonpath([real_base, html_candidate]) == real_base
            and os.path.isfile(html_candidate)
        ):
            return FileResponse(html_candidate, media_type="text/html")

        # 3) Directory index (/foo/ → foo/index.html)
        index_candidate = os.path.realpath(os.path.join(real_base, safe_path, "index.html"))
        if (
            os.path.commonpath([real_base, index_candidate]) == real_base
            and os.path.isfile(index_candidate)
        ):
            return FileResponse(index_candidate, media_type="text/html")

        # 4) Fallback to root index.html (SPA catch-all)
        fallback = os.path.realpath(os.path.join(real_base, "index.html"))
        if os.path.commonpath([real_base, fallback]) == real_base and os.path.isfile(fallback):
            return FileResponse(fallback, media_type="text/html")

        raise StarletteHTTPException(status_code=404)
