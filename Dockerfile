# syntax=docker/dockerfile:1.7
#
# Multi-stage build for the Immich Curator sidecar.
#
#   stage 1  — build the SvelteKit static bundle (Node 20 alpine)
#   stage 2  — runtime: python:3.12-slim + uvicorn + the static bundle
#
# Final image surface:
#   - /app/app                 backend Python package (FastAPI + services)
#   - /app/static              SvelteKit SPA bundle (mounted at "/")
#   - /root/.local/share/...   SQLite DB volume target
#   - /root/.cache/...         thumbnail cache volume target
#   - port 8000                HTTP entrypoint (uvicorn)


# -----------------------------------------------------------------------------
# Stage 1: frontend builder
# -----------------------------------------------------------------------------
FROM node:20-alpine AS frontend-builder
WORKDIR /app

# Install deps using the lockfile only — no source files yet, so this
# layer caches as long as package.json + package-lock.json don't change.
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund

COPY frontend/ ./
RUN npm run build


# -----------------------------------------------------------------------------
# Stage 2: backend runtime
# -----------------------------------------------------------------------------
FROM python:3.12-slim
WORKDIR /app

# libsecret-1-0 ships the runtime library the ``keyring`` Python package
# loads. With no dbus session running inside the container, every keyring
# call falls through to env vars (per D12) — but installing the lib means
# the ``keyring`` import doesn't fail outright at process start.
RUN apt-get update && apt-get install -y --no-install-recommends \
        libsecret-1-0 \
    && rm -rf /var/lib/apt/lists/*

# pyproject.toml references ``../README.md`` — the build context still
# has it at the repo root, so place it at the parent dir of WORKDIR for
# pip to resolve.
COPY README.md /README.md
COPY backend/ /app/

RUN pip install --no-cache-dir .

# Copy the SvelteKit static bundle out of stage 1. ``main.py`` mounts
# this directory at "/" with the SPA fallback enabled.
COPY --from=frontend-builder /app/build /app/static

ENV PYTHONUNBUFFERED=1
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
