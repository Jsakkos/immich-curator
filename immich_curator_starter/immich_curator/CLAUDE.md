# Immich Curator — Claude Code repo guide

This file is read at the start of every Claude Code session. It encodes
the conventions, the architecture, and the things that are easy to get
wrong.

## What this is

A sidecar service for self-hosted Immich. The user picks a candidate
set of photos (a trip, a date range, a manual selection, or one or
more recognized people), and the service uses the Anthropic Messages
API to propose a curated album. The user reviews, tweaks, and commits;
the album lands in Immich as a real album.

Sibling project to **PhotoSift**, a desktop DSLR culling app the same
author wrote. PhotoSift's `curator/` module (Rust) is the reference
implementation for the two-stage LLM flow we port to Python here.
**Do not depend on PhotoSift** — same patterns, separate codebase.

## Stack

- **Backend**: Python 3.12, FastAPI, async-first. SQLite via SQLModel.
  Anthropic + Immich both reached over HTTPS via httpx.
- **Frontend**: SvelteKit (Svelte 5 runes syntax), TypeScript. Static-
  built and served by FastAPI in production.
- **Storage**: SQLite at `~/.local/share/immich-curator/curator.db`,
  WAL mode. Thumbnail cache at `~/.cache/immich-curator/`, GC'd after
  each run.
- **Secrets**: OS keyring (libsecret on Linux) for Anthropic + Immich
  API keys. `.env` fallback for headless deploys.
- **Deploy**: single Docker container on Proxmox alongside Immich.

## Read this before writing code

1. `docs/SPEC.md` — full tech spec. The truth on architecture,
   data model, API surface, and the v0.1→v0.4 roadmap. **Read this
   first.**
2. `docs/REFERENCE_PHOTOSIFT.md` — the relevant slice of PhotoSift's
   curator module, included as a reference for the two-stage LLM
   pattern, prompt-cache usage, and cost tracking.
3. `backend/app/services/people_resolver.py` — the model for how
   business logic is organized in this repo. Pure functions over
   typed dataclasses, table-driven tests, drop reasons attributable
   to specific UI counters.

## Architectural rules

These are non-negotiable. Violations are bugs.

- **Read-mostly Immich client.** The only Immich write is `POST
  /api/albums`. Never modify or delete user assets. Never bypass the
  Immich API and touch its database.
- **Privacy-preserving prompts.** Person IDs and names never leave
  this process. The `PersonLabelMap` in `app/curator/people_prompts.py`
  is the privacy layer; every people-mode prompt builder routes
  through it. Stage 1 / Stage 2 prompts contain "Person A", "Person B"
  — never UUIDs, never display names.
- **Drop reasons are first-class.** Every filter in the candidate
  pipeline records *why* it dropped each asset, and those counts
  surface in the UI's "excluded" panel. The user must always be able
  to audit "why isn't photo X in my album?".
- **Cost ceiling is enforced.** Default per-run ceiling is $2.00.
  Exceeding it during a run is a hard stop, not a warning. Estimates
  surface in the UI before the user clicks Generate.
- **Prompt caching is structural, not optional.** Stage 2 system
  prompt is cached as the prefix; per-cluster Stage 2 calls share
  that prefix. Bumping the prompt without considering cache impact
  is a regression.
- **PROMPT_VERSION discipline.** Bump `CURRENT_PROMPT_VERSION` any
  time Stage 1 or Stage 2 prompts change in a way that would change
  outputs. Persisted on every judgment so the UI can offer "rerun
  (prompts updated)" later.

## Code style

- **Type everything.** Pydantic models for request/response. Plain
  dataclasses or TypedDicts for internal pure-data structures.
- **Comment the why, not the what.** Sample comment shape is in
  `people_resolver.py`. Comments explain trade-offs, edge cases, and
  decisions a future reader might second-guess. Never explain what
  the next line of code does.
- **Tests are table-driven where the input space is enumerable.**
  See `tests/test_people_resolver.py` — boolean × scope is a 3×3
  grid; each cell has a test.
- **Async everywhere on the backend.** No sync httpx, no blocking
  file I/O on the request path.
- **Svelte 5 runes only.** `$state`, `$derived`, `$effect`, `$props`,
  `$bindable`. No `<script>` reactivity statements (`$:`), no
  `export let`. The components in `frontend/src/lib/components/`
  are the patterns to follow.

## Things to never do

- Run `npm install` without checking `package.json` first.
- Add a new dependency without justifying it in the commit message.
- Call the Anthropic API in tests. Use mocks. Real API calls are
  gated behind `--ignored` flags or env-var-gated `live_*` tests.
- Send a person's name or Immich UUID to Anthropic. If you need to
  refer to a target subject, route through `PersonLabelMap`.
- Ship a feature without surfacing its cost in the UI.
- Delete user data on any failure path. If a run fails, mark it
  failed and persist the partial state for inspection.

## What's already built

Working code, do not regenerate:

- `backend/app/models/people.py` — types
- `backend/app/services/immich.py` — Immich client (some endpoints,
  not all — extend as needed)
- `backend/app/services/people_resolver.py` — boolean × scope filter
- `backend/app/curator/people_prompts.py` — Stage 1/2 addenda for
  people mode + tech-line builder
- `backend/app/routers/people.py` — picker, preview, run-creation
  endpoints (run-creation stubs the actual pipeline — see below)
- `backend/tests/test_people_*.py` — 15 tests, all passing
- `frontend/src/lib/components/{PersonPicker,ScopeControls,CandidatePreview}.svelte`
- `frontend/src/routes/curate/people/+page.svelte`

Stubbed, replace before shipping:

- `backend/app/services/config.py` — env-var only; needs keyring.
- `backend/app/routers/people.py::_enqueue_run` — returns a fake
  `run_id`. Real version persists a `runs` row and schedules the
  pipeline.

Not yet built (this is the work):

- The pipeline itself (partitioner → Stage 1 → Stage 2 → Stage 3 →
  album commit).
- The Anthropic client (mirror PhotoSift's `curator/api.rs`).
- The cost module (mirror `curator/cost.rs`).
- SQLite schema + migrations.
- SSE progress endpoint.
- Review UI route at `/runs/[id]`.
- Settings / first-run flow.
- Docker packaging.

## Conventions for SKILLs and agents

If you create a Claude Code skill or agent for repeated work in this
repo (writing a new candidate-mode resolver, building a new prompt
template, adding an Immich endpoint), put it under `.claude/skills/`
or `.claude/agents/` and document it in `docs/CLAUDE_CODE.md`.

## How to run the existing tests

```bash
cd backend
python -m pytest tests/ -v
```

15 tests; all should pass. If one doesn't, that's a regression — fix
it before doing anything else.
