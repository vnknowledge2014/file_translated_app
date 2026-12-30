# ==========================================
# 1. Frontend Build Stage
# ==========================================
FROM node:22-slim AS frontend-builder
WORKDIR /frontend

# Copy package and install
COPY frontend/package*.json ./
RUN npm install --ignore-scripts

# Copy source and build
COPY frontend/ .
RUN node ./node_modules/@inlang/paraglide-unplugin/node_modules/@inlang/paraglide-js/bin/run.js compile --project project.inlang --outdir src/lib/paraglide
RUN npm run build

# ==========================================
# 2. Production Stage
# ==========================================
FROM python:3.13-slim

LABEL maintainer="Multilingual Translation Tool"
LABEL description="Multilingual document translation powered by AI"

# System deps for document processing.
# The Noto fonts are required by the vision pipeline: translated text is drawn
# back into the page, and a Latin-only face renders Vietnamese diacritics and
# CJK as blank boxes — a corrupt document that still reports success.
# fonts-noto-cjk covers ja/ko/zh; fonts-noto-core covers Latin/Cyrillic/Greek
# plus Vietnamese diacritics, Thai, Arabic and Devanagari.
RUN apt-get update && apt-get install -y --no-install-recommends \
    libmagic1 \
    chromium \
    fonts-noto-core \
    fonts-noto-cjk \
    fonts-liberation \
    fonts-crosextra-carlito \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python production deps
COPY backend/requirements-prod.txt .
RUN pip install --no-cache-dir -r requirements-prod.txt

# Copy application code
COPY backend/app/ /app/app/

# Copy built frontend
COPY --from=frontend-builder /frontend/build/ /app/frontend/

# Create non-root user
RUN useradd --create-home --shell /bin/bash appuser

# Create data & model directories (owned by appuser)
RUN mkdir -p /data/temp /app/app/models \
    && chown -R appuser:appuser /data /app/app/models

# Switch to non-root user
USER appuser

# Environment defaults (only infrastructure settings that differ between Docker and local)
ENV OLLAMA_URL=http://ollama:11434
ENV LLM_BACKEND=ollama
ENV TEMP_DIR=/data/temp
ENV MAX_WORKERS=1
ENV REGENERATE_BROWSER=/usr/bin/chromium
ENV SYSTEM1_MODELS_DIR=/app/app/models

EXPOSE 8000

# Health check
HEALTHCHECK --interval=30s --timeout=10s --retries=3 \
    CMD python -c "import urllib.request, sys; sys.exit(0 if urllib.request.urlopen('http://localhost:8000/api/health', timeout=5).getcode() == 200 else 1)" || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
