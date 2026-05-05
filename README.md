# Immich Curator

A sidecar service for self-hosted Immich. Pick a candidate set of photos
(a trip, a date range, a manual selection, or one or more recognized
people), and the service uses the Anthropic Messages API to propose a
curated album. Review, tweak, commit; the album lands in Immich.

**Status:** v0.1, in active development. People mode is the lead use
case; trip / period / lasso modes follow in v0.2+.

## Quick links

- [`CLAUDE.md`](./CLAUDE.md) — repo guide read at every Claude Code
  session. Conventions, architectural rules, things-to-never-do.
- [`docs/SPEC.md`](./docs/SPEC.md) — full tech spec. Architecture, data
  model, API surface, roadmap.
- [`docs/PLAN_v0.1.md`](./docs/PLAN_v0.1.md) — milestone plan with
  current status (M0 → M5).
- [`docs/DECISIONS.md`](./docs/DECISIONS.md) — load-bearing
  architectural decisions.
- [`docs/DEV.md`](./docs/DEV.md) — Windows-dev → homelab-server sync
  workflow.
- [`docs/REFERENCE_PHOTOSIFT.md`](./docs/REFERENCE_PHOTOSIFT.md) —
  pattern reference from the sibling DSLR project.

## Project structure

```
backend/                      Python / FastAPI
  app/
    models/                   SQLModel + Pydantic types
    services/                 immich client, partitioner, pipeline,
                              cost tracking, scheduler, config
    routers/                  people / runs / assets / config
    curator/                  Anthropic client, prompt spine, cost,
                              prompt-builders
  tests/                      168 passing tests + 2 skipped live
frontend/                     SvelteKit (Svelte 5 runes) — SPA static
  src/
    lib/api/                  Typed fetch helpers
    lib/components/           PersonPicker, FrameCard, etc.
    routes/                   /, /curate/people, /runs/[id], /settings
docs/
  SPEC.md, PLAN_v0.1.md, DECISIONS.md, DEV.md, REFERENCE_PHOTOSIFT.md
Dockerfile                    Multi-stage: SvelteKit build + Python runtime
docker-compose.yml            Homelab deploy (Traefik + Immich network)
.env.example                  Environment-var fallback for headless deploys
```

## Local development

```bash
# Backend (Windows or Linux desktop)
cd backend
python -m pip install -e .[dev]
python -m pytest tests/ -v          # 168 passing + 2 skipped live

uvicorn app.main:app --reload       # serves /api/v1/... on :8000

# Frontend (separate terminal)
cd frontend
npm install
npm run dev                         # Vite dev server on :5173 with
                                    # /api/* proxied to :8000
```

The frontend's Vite proxy forwards `/api/*` to the FastAPI server, so
the same `fetch('/api/v1/...')` paths the production bundle uses also
work in dev — no environment-aware base URL plumbing.

Live Anthropic + Immich integration tests are gated on
`CURATOR_LIVE_TEST_KEY`. Without that env var they're skipped; with it
they hit real services.

## Production deployment (homelab)

The homelab convention (see memory + `docs/DEV.md`) is the
`~/froods/` docker-compose monorepo. Drop this repo at
`~/froods/immich-curator/` alongside `~/froods/immich/`.

```bash
ssh jsakkos@192.168.1.122
cd ~/froods/immich-curator

# 1. Decrypt the committed encrypted .env (or write .env manually
#    using the .env.example template).
./../decrypt_envs.sh

# 2. Bring the curator up.
docker compose up -d --build

# 3. First-run flow: visit https://curator.local/settings
#    - "source: env" badge confirms credentials came from the .env
#    - Click "Test connections" — both Anthropic + Immich should
#      report ok and Immich should show its version
#    - Browse to /curate/people to start curating
```

Per [`docs/DECISIONS.md`](./docs/DECISIONS.md) D12, the Settings page
saves return 503 in the Docker shape (no OS keyring inside the
container) — set credentials via `.env` and restart instead.

Per [D13](./docs/DECISIONS.md), v0.1 ships with no curator-to-browser
auth. Deployment target is Proxmox-internal behind Traefik on the
homelab; the curator's API keys for Anthropic + Immich are still
keyring/env-protected. Public exposure should wait for the v0.x
session-cookie work.

## Architectural rules (read before contributing)

Three non-negotiable rules from `CLAUDE.md`:

- **Privacy** — person UUIDs and names never reach Anthropic. Every
  prompt routes through `PersonLabelMap`. Pipeline asserts no UUIDs
  before any `prompt_log` write.
- **Cost ceiling** — $2.00/run default, hard-stopped *during* a run
  (not just before). M3b adds the per-call check.
- **Drop reasons** — every excluded asset has an attributable reason
  surfaced in the UI's "Excluded" panel.
