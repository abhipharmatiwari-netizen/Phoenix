# REL-8.5: Hardened production container image
# Multi-stage build with non-root user, minimal attack surface

# ---------- Stage 1: Install dependencies ----------
FROM python:3.12-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /build
COPY requirements.txt .
RUN apt-get update \
    && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir --prefix=/install -r requirements.txt

# ---------- Stage 2: Production image ----------
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# Install runtime dependency
RUN apt-get update \
    && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends libgomp1 curl \
    && rm -rf /var/lib/apt/lists/*

# Copy installed packages from builder
COPY --from=builder /install /usr/local
# Fail the build if another dependency brings back the suspended model runtime.
RUN python -I -c "import importlib.util, sys; sys.exit('LightGBM is disabled') if importlib.util.find_spec('lightgbm') else None"

# Create non-root user
RUN adduser --system --no-create-home --group appuser

WORKDIR /app

# Copy application code (no .env, tests, docs — see .dockerignore)
COPY app/ ./app/

# Copy entrypoint that loads Docker secrets into env before the process starts.
# Secrets mounted at /run/secrets/<name> become env var NAME (upper-cased).
# This prevents secrets from appearing in `docker inspect` output.
COPY scripts/docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

# Create writable directories for non-root user
RUN mkdir -p /app/logs && chown -R appuser:appuser /app/logs \
    && chown appuser:appuser /app/app/config

RUN chown -R appuser:appuser /app/app/config

# Readiness probe: uses /readyz which returns HTTP 503 until the runtime is fully
# initialized (recovery + reconciliation + hub runners up). start-period covers
# the full startup sequence including broker login and outbox recovery.
HEALTHCHECK --interval=30s --timeout=5s --start-period=45s --retries=3 \
    CMD curl -f http://localhost:${PORT:-8080}/readyz || exit 1

# Run as non-root
USER appuser

ENV PORT=8080
EXPOSE 8080

ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["python", "-m", "app.main"]
