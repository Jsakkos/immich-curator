# Immich Curator — v0.1 milestone plan

**Date:** 2026-05-04 (initial), kept current as milestones land.
**Project root:** `C:\Github\immich-curator\` (Windows dev), `~/froods/immich-curator/` on `jsakkos@192.168.1.122` (server).
**Scope:** v0.1 only — narrowest end-to-end slice that lets a user curate a real album from a people-mode candidate set.

## Current status (2026-05-05)

- ✅ **Setup** — project promoted to repo root; `.gitignore` + `docs/DEV.md` added; initial sync to `~/froods/immich-curator/`.
- ✅ **M0 — types + cost** (commit `d4a7778`). Pydantic v2 wire types with discriminated unions, `CuratorBrief` + `CuratorJudgment` per SPEC §7, integer micro-USD pricing for Sonnet/Haiku/Opus, Sonnet-fallthrough for unknown models.
- ✅ **M1 — persistence + partitioner.** SQLModel schema (D1) at `backend/app/models/runs.py`; async engine + per-request session at `backend/app/services/db.py`; SPEC §6.1 partitioner at `backend/app/services/partitioner.py` with `MAX_STAGE2_FRAMES_PER_CALL = 30` cap (D2) and missing-timestamp drops surfaced as exclude judgments (D4); `runs.create_run` replaces the M0 stub; `GET /api/v1/runs/{id}` ships in `backend/app/routers/runs.py`; FastAPI app entry at `backend/app/main.py`; SvelteKit placeholder at `/runs/[id]` closes the silent 404. 70/70 tests green.
- ✅ **M2 — Anthropic client + prompt spine + thumbnail cache.** Generic Stage 1/2 spine at `backend/app/curator/prompts.py` (`record_brief` tool name, SPEC §7.2 rubric, `CURRENT_PROMPT_VERSION = 2`); async raw-httpx client at `backend/app/curator/anthropic_client.py` with structural cache-control (Stage 2 system block carries `cache_control: ephemeral`, Stage 1 does not) and exponential backoff `[1, 4, 16]` honoring `retry-after`; thumbnail prefetch + GC at `backend/app/services/thumbnails.py`. The `2024-07-31` prompt-caching beta header is **not** sent — caching is GA in 2026 (D6/D7 in DECISIONS.md).
- ✅ **M3a — Pipeline orchestrator.** End-to-end orchestrator at `backend/app/services/pipeline.py` (Stage 1 → Stage 2 with sem=2 concurrency → deterministic Stage 3 assembler → persist → mark complete); per-run progress pubsub at `backend/app/services/progress.py` with snapshot-then-tail semantics; cost accumulator at `backend/app/services/cost_tracker.py`; deterministic album assembly at `backend/app/services/assembler.py` per SPEC §7.3 with explicit drop counters; fire-and-forget background scheduler at `backend/app/services/scheduler.py` (D8 — `asyncio.create_task`); `GET /api/v1/runs/{id}/stream` SSE endpoint; people router enqueues after `create_run`. Privacy invariant enforced in `pipeline._assert_no_uuids` before any `prompt_log` write.
- ✅ **M3b — Cost ceiling enforcement + Stage 2 retry semantics + live smoke.** `cost_tracker.check_ceiling` + `CostCeilingExceeded` (D11 — per-call check before request fires); `cost.stage2_estimate_cents` for projection; pipeline gains two ceiling-check call sites (post-Stage-1 against full Stage 2 fan-out projection, per-Stage-2 call against remaining sub-events) plus a typed `except CostCeilingExceeded` branch that writes a descriptive `Run.error`. Stage 2 wrong-shape retry semantics per SPEC §12: validate `len(judgments) == len(frames)`, retry once with `extra_user_text` reminder appended (D9 — kept in pipeline so client stays transport-only); on second mismatch, skip persisting and emit `STAGE2_PROGRESS` with `failed_sub_event_id` (D10 — failed sub-events have zero judgments rows, M4 detects via `len() == 0`). Live smoke at `backend/tests/test_live_smoke.py` env-gated by `CURATOR_LIVE_TEST_KEY`: full pipeline round-trip + dedicated `cache_creation_input_tokens > 0 / cache_read_input_tokens > 0` assertion that validates the structural cache prefix against real Anthropic. **Full suite: 132/132 green + 2 skipped live tests** (8 new: 3 cost_tracker ceiling + 4 pipeline (halts after Stage 1, halts mid-Stage-2, retry once, skip after twice) + 1 router pre-flight). Cache-hit-rate spike still pending — run live smoke before merging to a real deployment.
- ✅ **M4 — Review UI + album commit.** `Run.brief_json` column added so Stage 1's brief survives across requests; pipeline persists it after Stage 1 inside the same `session_scope` as the `PromptLog` + `record_call` write so the three land atomically. `GET /api/v1/runs/{id}` now returns the full review-UI payload — `brief`, judgments grouped by sub-event, the assembler's album recomputed on-the-fly from persisted judgments (so user_override edits reflect on next GET without a denormalized album table), and a typed `excluded_counts` shape (`by_action`, `by_violation`, `by_score`, `by_dedup`, `missing_timestamp`, `failed_sub_event_count`). New endpoints: `PATCH /runs/{id}/judgments/{asset_id}` (persists `user_override` ∈ `{include, exclude, null}`; immutable `suggested_action` preserved for audit) and `POST /runs/{id}/commit` (idempotent on `Run.immich_album_id` — re-commit hits `PUT /albums/{id}/assets` instead of `POST /albums`, so a double-click cannot race-create two albums; resolves final asset list via `effective_action = user_override or suggested_action`, ordered by sub-event ordinal then `-album_inclusion_score`). New `app/routers/assets.py`: `GET /api/v1/assets/{id}/thumbnail` proxy that adds the Immich `x-api-key` header server-side (key never reaches the browser; 401 from Immich → 502 with "update settings" hint, 404 passes through). Frontend: `frontend/src/lib/components/{RunHeader,SubEventSection,FrameCard,ExcludedPanel}.svelte` (Svelte 5 runes; SPEC §10 layout — header with editable title + cost subtitle + targets/scope, per-sub-event sections with rank-ordered frame cards, collapsed Excluded panel with three sub-panels for runners-up / violators / missing-timestamp); `frontend/src/lib/api/runs.ts` extended with `streamRun(id, cb)` (EventSource wrapper), `patchJudgment(runId, assetId, override)`, `commitRun(runId, name, description?)`, `thumbnailUrl(assetId, size)` URL helper. The page subscribes to SSE while `status ∈ {pending, running}` and re-fetches the full run state on each milestone (stage1_complete / stage2_progress / stage3_complete / done / failed) — a strict "always GET → render" path that avoids merging progress events into the in-memory store. **Full suite: 149/149 green + 2 skipped live tests** (17 new: 7 augmented GET + PATCH coverage + 4 commit (create / idempotent re-commit / honors user_override / 400 paths) + 6 thumbnail-proxy (header forwarding / 401→502 / 404 passthrough / size validation / default size)).
- ✅ **M5a — Config service + settings router (backend).** `backend/app/services/config.py` rewritten as keyring-first / env-fallback (D12 — `_get` reads keyring then falls through to env on `NoKeyringError`; `set_anthropic_key` / `set_immich_credentials` raise `NoKeyringError` on headless deploys for the router to translate to 503). `@lru_cache` decorators dropped because credentials are now mutable at runtime via the settings UI. New `backend/app/routers/config.py` with `GET /api/v1/config` (presence-bools + `source: "keyring"|"env"`, never echoes secret bodies), `POST /config/anthropic` + `POST /config/immich` (204 on success / 503 on no-keyring), `POST /config/test` (round-trips both APIs, surfaces 401 distinctly per side, returns Immich version on success), and `GET /config/disclosure` (most recent `PromptLog` row for the SPEC §13 "what gets sent to Anthropic" panel — `available=False` when no runs have happened yet). `keyring>=24.0` added to `backend/pyproject.toml`. `app/main.py` wires the router. Privacy invariant: the `_FakeKeyring` test (`tests/test_config.py`) asserts that `GET /config` does not contain the stored secret bodies anywhere in its response text — belt + suspenders for D12. **Full suite: 168/168 green + 2 skipped live tests** (19 new: 8 service-level keyring read/write/source detection + 11 router covering 503 paths, secret-omission, 401 surfacing, version readout, disclosure unavailable/latest, and 422 on empty key). **D13 added** — defers session-cookie auth (SPEC §9) to v0.x. M5b (frontend settings page + first-run gate) and M5c (Docker packaging) still ahead.
- ✅ **M5b — Frontend settings page + first-run gate.** SvelteKit build chain scaffolded for the first time: `frontend/{package.json,svelte.config.js,vite.config.ts,tsconfig.json}` + `src/{app.html,app.d.ts}`. Pinned to SvelteKit 2 + Svelte 5 + `@sveltejs/adapter-static@^3` (SPA mode via `fallback: 'index.html'`). Vite dev proxy forwards `/api/*` to FastAPI on :8000 so the same `fetch('/api/v1/...')` paths in the bundle work under both `npm run dev` and the production Docker mount. New `frontend/src/lib/api/config.ts` mirrors the runs.ts pattern (jsonFetch + `ApiError` reused from people.ts; 204 handling for the POST endpoints). New `frontend/src/routes/+layout.svelte` provides the nav chrome plus the client-side first-run gate — fetches `getConfig()` on mount and `goto('/settings', { replaceState: true })` whenever any credential is missing. Includes a "source: keyring | env" badge so the user can tell at a glance which storage path is active. New `frontend/src/routes/+page.svelte` is a tiny landing page closing the literal-root 404. New `frontend/src/routes/settings/+page.svelte` has three sections (Anthropic creds with masked input + status dot, Immich creds + URL field, "what gets sent to Anthropic" disclosure rendered from `GET /config/disclosure`) plus an env-source banner that warns saves will 503 in the Docker shape. **`npm run check`: 0 errors, 0 warnings; `npm run build`: clean static bundle in `frontend/build/`.**
- ✅ **M5c — Docker packaging + server smoke + Immich v2 path migration.** Multi-stage `Dockerfile` (Node 20 alpine builds the SvelteKit static; Python 3.12-slim runs uvicorn) with `libsecret-1-0` installed in the runtime stage so the `keyring` import doesn't fail at process start (calls still fall through to env vars per D12 since dbus isn't running). `docker-compose.yml` follows the homelab `~/froods/` convention (Traefik labels skeleton — exact `Host(...)` / cert-resolver values to be lifted from a sibling service at PR time, attaches to external `traefik` + `immich` networks, mounts `./data/{db,cache}` as volumes). `.env.example` documents the env-var fallback shape. `.dockerignore` keeps `node_modules`, `.svelte-kit`, build outputs, `__pycache__`, `.env`, and `curator.db*` out of the build context. `backend/app/main.py` gained a conditional `StaticFiles(directory="../static", html=True)` mount last in the route table — the directory presence guard means existing tests don't see it, but the production image (where `/app/static` exists) gets the SPA fallback. `README.md` rewritten end-to-end (project structure, local dev with both backend + frontend, homelab deploy flow, architectural rules summary). **Backend suite still 168/168 + 2 skipped after the main.py change.** **Server smoke green (2026-05-05):** image built on `jsakkos@192.168.1.122`, compose service brought up on the homelab `proxy` network with Traefik labels matching sibling conventions (Cloudflare cert resolver, `https` entrypoint, Homepage dashboard labels, Watchtower opt-in), `/api/v1/config/test` reports `anthropic: ok` + `immich: ok / version: 2.7.5` from inside the running container against real Anthropic + the homelab's Immich. **Four bugs surfaced and fixed during the on-server smoke (2026-05-05):** (1) Immich v2.0 renamed `/api/server-info/*` → `/api/server/*` — `backend/app/services/immich.py` patched, `MIN_IMMICH_VERSION` bumped from `(1, 110, 0)` to `(2, 0, 0)`. (2) v2 moved asset `width`/`height` from `exifInfo.imageWidth/imageHeight` to top-level keys; `exifInfo` is now empty by default, which made `_coerce_asset` produce `width=None` for every asset and the resolver bail with `_evaluate_scope → None`, manifesting as "0 candidates / 877 excluded by filters" on Ruth Hargreaves' picker preview. Patched to read top-level first with exifInfo fallback for v1 compat. (3) Person picker thumbnails were emitted as direct Immich URLs (`{base_url}/api/people/{id}/thumbnail`), which the browser couldn't reach (Docker-internal hostname) and couldn't authenticate to (no x-api-key in browser). Added `GET /api/v1/people/{id}/thumbnail` proxy in `routers/people.py` mirroring the M4 asset thumbnail proxy; `PersonCard.thumbnail_url` now points at the proxy path. (4) Stage 1 fired but Anthropic rejected the request with `messages.0.content.1.image.source.base64: The image was specified using the image/jpeg media type, but the image appears to be a image/webp image` — Immich v2's `size=thumbnail` and `size=preview` endpoints serve WebP regardless of the prefetcher's `.jpg` filename suffix. Replaced extension-based detection in `app.curator.anthropic_client._media_type_for` with magic-byte detection (`_media_type_for_bytes`): inspects the first 12 bytes for the JPEG / PNG / WebP / GIF signatures Anthropic accepts, falls back to JPEG. Tests **184/184 + 2 skipped** (16 new across the v2/UI/auth fixes: 5 `_coerce_asset` v1/v2 dialect + 5 person thumbnail proxy + 6 magic-byte detection). Server smoke after each fix: `POST /people/preview` → 877 candidates; `GET /api/v1/people/{id}/thumbnail` → 200 image/jpeg; Stage 1 image blocks now declare `image/webp` correctly.
- ✅ **v0.1 ACCEPTANCE (2026-05-05).** Full end-to-end curate run completed against the real homelab Immich: people-mode candidate selection (2 targets, inclusive scope) → Stage 1 brief → Stage 2 per-sub-event judgments → Stage 3 deterministic assembly → review UI → user committed → real album landed in Immich. **First-run cost calibration:** ~$0.60 actual for ~70 photos / 2 people on Sonnet 4.6, vs the `cost.estimate_cents_for_run` heuristic projecting ~8¢ — **roughly 7× under-projection.** The estimator's heuristic (Stage 1 ≈ 4¢, Stage 2 ≈ 2¢ × ceil(N/60)) is a v0.2 calibration target; in the meantime the per-call ceiling check (D11) catches the under-projection at runtime so users don't pay surprise bills. v0.1 ships.

---

## 1. Context

The repo is at the start of v0.1 implementation. A working architectural slice for **people-mode candidate selection** is in place: a typed Pydantic spec (`PeopleSpec`), an Immich client, a boolean × scope resolver with per-reason drop counts, prompt-addenda + a `PersonLabelMap` privacy layer, three FastAPI endpoints, and a SvelteKit picker page that wires them together. Fifteen tests pass, all of them table-driven over the boolean × scope decision matrix.

What's missing is everything from the candidate set onwards: SQLite persistence, the sub-event partitioner, the Anthropic client + prompt spine + cost tracking, the orchestrator, the review UI, the album commit, the keyring-backed settings flow, and Docker packaging.

The project's three non-negotiable architectural rules (`CLAUDE.md` "Architectural rules" section) are:
- **Privacy:** person UUIDs and names never reach Anthropic. Every prompt routes through `PersonLabelMap`.
- **Cost ceiling:** $2.00/run default, hard-stopped *during* a run (not just before).
- **Drop reasons:** every excluded asset has an attributable reason surfaced in the UI's "Excluded" panel.

The plan below sequences the work so each rule has at least one milestone where it becomes testable, not just promised.

The reference implementation is PhotoSift's `curator/` Rust module, included verbatim at `docs/photosift_reference/`. Most of M0 and M2 is line-by-line porting; the orchestrator (M3) is the part with no Rust reference (`worker.rs` is referenced from `mod.rs:14` but the file is absent from the bundle, so M3 is design work without a reference).

---

## 2. Project understanding

**What v0.1 ships (per `CLAUDE_CODE_PROMPT.md`):**
- People mode end-to-end. Trip / period / lasso modes wait for v0.2+.
- Sub-event partitioner over the people-mode candidate set (time + GPS rules; CLIP splitting deferred to v0.3).
- Stage 1 (brief) and Stage 2 (per-sub-event ranking), with Stage 2 system prompt as the cached prefix.
- Stage 3 deterministic album assembly. No narrative path until v0.3.
- SQLite persistence: `runs`, `sub_events`, `judgments`, `person_presence` (schema in `docs/SPEC.md` §8).
- Background pipeline (asyncio task) + SSE progress stream.
- Review UI at `/runs/[id]` with keep / swap / remove per frame.
- Album commit: `POST /runs/{id}/commit` creates a real Immich album (idempotent on re-commit).
- Settings flow: keyring-backed Anthropic + Immich credentials.
- Docker packaging.

**What's already built — do not regenerate:**
- `backend/app/services/immich.py` — async httpx client. Has `fetch_thumbnail(asset_id, size)`, `get_assets(ids, concurrency=8)`, `create_album(name, ids, description)`, `add_assets_to_album`.
- `backend/app/services/people_resolver.py` — `async resolve_people_candidates(immich, spec) → PeopleResolveResult`. Per-reason drop counts already there.
- `backend/app/curator/people_prompts.py` — `PersonLabelMap` (UUID ↔ "Person A"), `stage1_people_addendum`, `stage2_people_addendum`, `people_tech_line`. **Addenda only — the generic Stage 1/2 spine they append to does not yet exist.**
- `backend/app/routers/people.py` — `GET /people`, `POST /people/preview`, `POST /runs/people` under `/api/v1`. Run endpoint stubs `_enqueue_run() → 1`.
- `backend/app/models/people.py` — `PeopleSpec`, `PeopleBoolean`, `PeopleScope`, `PersonPresence`, `CandidateAsset`, `PeopleResolveResult`. Single-person specs auto-rewritten to `OR_ANY`.
- `frontend/src/lib/components/{PersonPicker,ScopeControls,CandidatePreview}.svelte` + `frontend/src/routes/curate/people/+page.svelte`. Submits to `/api/v1/runs/people`, then `goto('/runs/' + run_id)` — that route 404s today.
- 15 tests across `backend/tests/test_people_{resolver,prompts}.py`.

**Reference (port these patterns — `docs/photosift_reference/`):**
- `api.rs` → Anthropic client. `anthropic-version: 2023-06-01`, content-block-array system with `cache_control: ephemeral` on Stage 2 only, `tool_choice: {type: "tool", name: ...}`, `max_tokens = 220 * cluster_size`, retry on 429/5xx with backoff `[1s, 4s, 16s]`, never retry 401.
- `cost.rs` → micro-USD per Mtok integer pricing. Cache reads 10% input, cache writes 125%. Models in table: opus-4-7, sonnet-4-6 (default fallthrough), haiku-4-5.
- `prompts.rs` → generic Stage 1/2 system prompts (the spine the existing addenda append to). `CURRENT_PROMPT_VERSION` constant.
- `types.rs` → wire types. Stage 2 `record_judgments` schema needs three new fields per `SPEC.md` §7.2: `subject_quality`, `album_inclusion_score`, `violates_constraint`. Action enum changes `pick/keep/reject` → `include/runner_up/exclude`.
- `mod.rs:14` references `worker.rs` which is **not present** in the bundle. Orchestration design (M3) has no reference and warrants a `docs/DECISIONS.md` note.

**Reference items needing verification (do not blindly port):**
- `anthropic-beta: prompt-caching-2024-07-31` header (`api.rs:23`) — prompt caching went GA after Jan 2026; this beta header is likely no-op or deprecated. Verify against current Anthropic docs in M2 (use the `claude-api` skill).
- Cost table values in `cost.rs` are Jan 2026 prices. `CLAUDE.md` and the spec both flag these as needing re-verification at port time.

---

## 3. Milestone plan

Each milestone is PR-sized, independently testable, and lands shippable. Sequencing prioritizes risk-down: smallest verifiable port first, then the layers that depend on it.

**Dev/deploy split:** code editing and unit tests (mocked Anthropic + Immich) run on this Windows desktop. Docker packaging, live Anthropic+Immich integration smoke (M2 cache spike, M3b live smoke), and the M5 end-to-end run all happen on the Linux server at `192.168.1.122` where Immich itself lives. SSH as `jsakkos` (key auth); project root on server is `~/froods/immich-curator`.

### Setup — sync project to server

Before M0 (and refreshed before any milestone with live components), get the project onto the server:

1. The project files currently live at `C:\Github\immich-curator\` (extracted from the starter tarball; not yet at the repo root and not yet git-tracked beyond the tarball+extraction sitting as untracked entries on `master`). **First decision:** promote the project to the repo root on Windows (move/copy `immich_curator_starter\immich_curator\*` → `C:\Github\immich-curator\`, remove the tarball/extraction once content is preserved, then `git add` + commit). This gives M0+ a clean working tree to base PRs on.
2. SSH `jsakkos@192.168.1.122`, ensure `~/froods/immich-curator/` exists.
3. Initial sync from Windows: `rsync -avz --exclude .git --exclude node_modules --exclude __pycache__ --exclude .venv` from the repo root to `jsakkos@192.168.1.122:~/froods/immich-curator/`. (Windows has rsync via Git Bash / WSL / OpenSSH; if rsync is unavailable, fall back to `scp -r`.)
4. Verify on the server: `ls ~/froods/immich-curator/`, `cat ~/froods/immich-curator/CLAUDE.md | head` — sanity check that the structure landed.
5. Going forward: re-sync via the same rsync command after each local change set that needs to be exercised on the server (M5 Docker, live tests). Document the exact command in `docs/DEV.md` so future sessions don't re-derive it.

This setup step is **not** a milestone — it's pre-flight. But it has to happen before M0's `pyproject.toml` is exercised on the server and before M5's Docker work.

### M0 — Anthropic types + cost table (one-day port)

**Why first:** `cost.py` is the riskiest small piece (pricing changes; micro-USD math is easy to misalign). Landing it in isolation lets M1 store a real `model TEXT NOT NULL` in `runs` instead of a hardcoded string, and gives M2's client a tested cost surface to call.

**Files:**
- `backend/app/curator/types.py` — Pydantic v2 port of `docs/photosift_reference/types.rs`:
  - `MessagesRequest`, `SystemBlock` (with optional `cache_control` field), `ContentBlock` (text|image discriminated), `ImageSource`, `Message`, `Tool`, `ToolChoice`, `MessagesResponse`, `ResponseContent` (text|tool_use), `Usage` (4 fields including `cache_creation_input_tokens` and `cache_read_input_tokens`).
  - `CuratorBrief` (renamed from PhotoSift's `ShootSummary`, extended per `SPEC.md` §7.1: `set_type`, `subjects`, `narrative_arc`, `dominant_style`, `explicit_constraints`, `deemphasize`, `target_album_size`, `watch_for`).
  - `CuratorJudgment` (extended per `SPEC.md` §7.2: `subject_quality` 0–10, `album_inclusion_score` 0–10, `violates_constraint: str | None`, `suggested_action` enum {`include`, `runner_up`, `exclude`}).
  - Tool schemas as plain `dict[str, Any]`: `brief_tool_schema()`, `judgments_tool_schema()`.
- `backend/app/curator/cost.py` — port of `docs/photosift_reference/cost.rs`:
  - `prices_for_model(model)` returning a typed `ModelPrices` (use a frozen dataclass) with `input_per_mtok_micro_usd`, `output_per_mtok_micro_usd`, `cache_read_per_mtok_micro_usd`, `cache_write_per_mtok_micro_usd`. **Verify against current Anthropic pricing in the PR description.**
  - `actual_cost_cents_for_usage(model, usage) → int`. Same integer-rounding formula as the Rust source (lines 63–72).
  - `estimate_cents_for_run(candidate_count, model, narrative=False) → int`. Combines spec §7.4 heuristic (Stage 1 ≈ 4¢, Stage 2 ≈ 2¢ × ceil(N/60), Stage 3 narrative ≈ 8¢) with the model's price ratio so Haiku estimates are cheaper than Sonnet.
  - Replaces the inline `_estimate_cost` helper in `backend/app/routers/people.py:199-208`. Update that call site.
- `backend/app/curator/__init__.py` — re-export `DEFAULT_MODEL = "claude-sonnet-4-6"` and the `KEYRING_SERVICE = "immich-curator"` / `KEYRING_ACCOUNT_ANTHROPIC` / `KEYRING_ACCOUNT_IMMICH_KEY` / `KEYRING_ACCOUNT_IMMICH_URL` constants. Used by M5's keyring config.

**Tests** (mirror `docs/photosift_reference/cost.rs:75–117`):
- `estimate_scales_linearly`
- `empty_usage_costs_nothing`
- `sonnet_typical_cluster_call_in_expected_range` — calibration anchor
- `haiku_is_cheaper_than_sonnet`
- `unknown_model_falls_through_to_sonnet`
- `judgment_round_trips_through_json` (extended for new fields)
- `singleton_judgment_has_null_cluster_rank`

No DB, no HTTP, no orchestration. ~250 LOC.

### M1 — Persistence + sub-event partitioner

**Confirmed decisions** (full rationale in `docs/DECISIONS.md`):
- **D1** — SQLModel + async SQLAlchemy as the persistence layer; Alembic deferred to v0.2. Schema source of truth lives in `models/runs.py`; `init_db()` calls `SQLModel.metadata.create_all`.
- **D2** — Partitioner enforces `MAX_STAGE2_FRAMES_PER_CALL = 30` (one chokepoint; sub-events land in DB at the right grain).
- **D4** — Assets with missing `captured_at` are dropped from the partitioner and persisted as `judgments` rows with `suggested_action='exclude'`, `reason='missing_timestamp'`. M4's Excluded panel renders them via the same path as other excludes — no new "excluded_by_partitioner" table.
- **D5** — DB stores GPS as `centroid_lat`, `centroid_lon` (two REAL columns). The SQLModel exposes a `@property centroid_gps -> tuple[float, float] | None` for domain code.

**Files:**

- **`backend/pyproject.toml`** *(new)* — Hatchling backend; `requires-python = ">=3.12"`. Runtime deps: `fastapi`, `uvicorn[standard]`, `httpx`, `pydantic>=2`, `sqlmodel`, `sqlalchemy[asyncio]`, `aiosqlite`. Dev deps: `pytest`, `pytest-asyncio`. No Anthropic SDK (M2 will use raw `httpx` mirroring `services/immich.py`); no `keyring` (M5).
- **`backend/app/models/runs.py`** *(new)* — single source of truth for the schema (per D1).
  - SQLModel `table=True` classes — column types mirror SPEC §8 verbatim:
    - `Run` — `id`, `created_at`, `mode`, `spec_json`, `intent`, `narrative` (bool), `model`, `prompt_version`, `status`, `cost_cents`, `cost_ceiling_cents` (default 200), `error`, `immich_album_id`.
    - `SubEvent` — `id`, `run_id` (FK), `ordinal`, `start_time`, `end_time`, `centroid_lat`, `centroid_lon`, `title`, `summary`, `asset_count`. `@property centroid_gps -> tuple[float, float] | None` (D5).
    - `SubEventAsset` — join table: `sub_event_id` (FK), `asset_id`, `position`. Composite PK on `(sub_event_id, asset_id)`. Models the n-to-many `sub_event ↔ asset` relationship without stuffing JSON into a TEXT column.
    - `Judgment` — per SPEC §8. UNIQUE `(run_id, asset_id)`. M1 writes rows here only for missing-timestamp drops (D4); M3a writes the rest.
    - `PersonPresence` — composite PK `(run_id, asset_id, person_id)`, `bbox_area_ratio`, `is_primary`.
    - `PromptLog` — `id`, `run_id`, `stage`, `sub_event_id` (nullable), `system_text`, `user_text_preview`, `prompt_version`, `created_at`. M5 reads this for the SPEC §13 "what gets sent to Anthropic" disclosure.
  - Domain `SubEventDomain` (no `table=True`) — what the partitioner returns. Has `asset_ids: list[str]`. The persistence layer expands these into `SubEventAsset` rows.
  - Converter `subevent_domain_to_table(domain, run_id, ordinal) -> tuple[SubEvent, list[SubEventAsset]]`.
- **`backend/app/services/db.py`** *(new)*
  - `DB_PATH = Path.home() / ".local/share/immich-curator/curator.db"`.
  - `engine = create_async_engine("sqlite+aiosqlite:///" + str(DB_PATH), echo=False, future=True)`.
  - `async_session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)`.
  - `async def init_db()`: mkdir parent; `PRAGMA journal_mode=WAL`; `await conn.run_sync(SQLModel.metadata.create_all)`. Idempotent; safe to call on every startup.
  - `async def get_session() -> AsyncIterator[AsyncSession]`: FastAPI dep; yields a session per request, commits on clean exit, rolls back on exception.
- **`backend/app/services/partitioner.py`** *(new)* — pure `async def partition(candidates: list[CandidateAsset]) -> PartitionResult` per SPEC §6.1:
  - `PartitionResult(sub_events: list[SubEventDomain], dropped: dict[str, list[str]])`.
  - Parse `captured_at` (ISO8601 string per `models/people.py`); drop `None` into `dropped["missing_timestamp"]` (D4).
  - Sort, walk consecutive pairs: break on `gap > 90min` OR (`gap > 30min` AND haversine > 500m) OR (date change AND `gap > 6h`).
  - Post-process: merge sub-events with <3 assets into temporal neighbor; time-bisect any sub-event with >80 assets (phash-aware split deferred to v0.3 per SPEC §6.1 — log a TODO); time-bisect any sub-event with >30 assets (D2).
  - Module-private haversine helper. ~50 lines; trivially testable; no I/O.
- **`backend/app/services/runs.py`** *(new — split from routers for testability)*
  - `async def create_run(session: AsyncSession, spec: PeopleSpec, body: PeopleRunRequest, candidates: list[CandidateAsset]) -> int`:
    1. Insert `Run` row with `mode='people'`, `spec_json=spec.model_dump_json()`, `intent`, `narrative=False` (rejected at the route layer), `model=DEFAULT_MODEL` from `app.curator`, `prompt_version=0` (M2 will define `CURRENT_PROMPT_VERSION`; M1 leaves a TODO), `status='pending'`, `cost_ceiling_cents=body.cost_ceiling_cents or 200`. Flush for `run.id`.
    2. Run partitioner; for each `SubEventDomain`, convert via `subevent_domain_to_table`, insert `SubEvent` (flush for id) + bulk-insert its `SubEventAsset` rows.
    3. For each candidate's `target_presences`, insert `PersonPresence` rows.
    4. For each `dropped["missing_timestamp"]` asset, insert a `Judgment` row with `suggested_action='exclude'`, `reason='missing_timestamp'`, `is_keeper=False`, scores NULL, `sub_event_id=None`.
    5. Commit. Return `run.id`.
- **`backend/app/routers/people.py`** *(modify)*
  - Replace `_enqueue_run` stub at line 226–231 with a call to `runs.create_run`.
  - Add `narrative=True` 400 short-circuit before the create call. Message: `"narrative path not yet supported in v0.1"`.
  - Update `_estimate_cost` at line 199–208 to call `cost.estimate_cents_for_run` from M0; drop the inline helper.
- **`backend/app/routers/runs.py`** *(new)*
  - `GET /api/v1/runs/{id}` returns the `Run` row joined with its `SubEvent`s. 404 on missing.
  - That's the only endpoint M1 needs. M3a adds `/stream`; M4 adds `/commit` and `PATCH /judgments`.
- **`backend/app/main.py`** *(modify or create — verify)* — mount the `runs` router under `/api/v1`; add `await init_db()` startup hook.

**Frontend:**

- **`frontend/src/routes/runs/[id]/+page.svelte`** *(new — placeholder)* — loads `getRun(id)`, displays `Run #{id} — status: {status}` and the sub-event list. Closes the silent 404 the form currently redirects into. Svelte 5 runes; mirror `PersonPicker.svelte`.
- **`frontend/src/lib/api/runs.ts`** *(new)* — `getRun(id) -> Run` typed against `lib/api/types.ts`.

**Tests:** all under `backend/tests/`. Mirror `test_people_resolver.py` (`AsyncMock` + table-driven). Per-test fresh `:memory:` engine via a `pytest_asyncio` fixture.

- **`test_db.py`** — `init_db` against `:memory:` materializes all tables; second call is idempotent.
- **`test_partitioner.py`** — table-driven, one test per SPEC §6.1 rule:
  - empty input → `[]`, no drops
  - one asset → one sub-event
  - two assets, gap < 90min → one sub-event
  - two assets, gap > 90min → two sub-events
  - GPS-driven break (gap 35min, distance 600m → break)
  - day-rollover break (8h gap across midnight → break)
  - `captured_at=None` → asset in `dropped["missing_timestamp"]`, not in any sub-event
  - merge-small (sub-event of 2 merges into temporal neighbor)
  - >80 assets → time-bisect into ≤80 chunks
  - >30 assets after >80 split → time-bisect into ≤30 chunks (D2)
- **`test_runs_service.py`** — `create_run` against `:memory:` SQLModel session: persists `Run` (spec round-trips via `PeopleSpec.model_validate_json`), `SubEvent` + `SubEventAsset`, `PersonPresence`. Missing-timestamp candidates land in `judgments` with `reason='missing_timestamp'`.
- **`test_runs_router.py`** — `narrative=true` returns 400 with the expected message; `GET /api/v1/runs/{nonexistent}` returns 404; end-to-end POST → run id → GET that id matches.

**Running:** `cd backend && python -m pytest tests/ -v`. All 46 existing tests stay green; new tests bring it to ~62.

**What this milestone explicitly does NOT do:** no Anthropic client (M2), no background pipeline (M3a), no SSE (M3a), no mid-run cost ceiling enforcement (M3b), no commit endpoint (M4), no keyring (M5), no phash-aware partitioning (deferred to v0.3 per SPEC §6.1).

### M2 — Anthropic client + prompt spine + thumbnail cache

**Files:**
- `backend/app/curator/prompts.py` — port of `docs/photosift_reference/prompts.rs`. Functions: `stage1_system()`, `stage2_system(brief: CuratorBrief)`, `stage1_user_text(...)`, `stage2_user_text(cluster_size, tech_lines)`. Constant `CURRENT_PROMPT_VERSION = 1` — but bumped to 2 in this PR if the renamed Stage 1 tool (`record_brief` vs PhotoSift's `record_shoot_summary`) is referenced inside the system text. People-mode call sites compose `stage1_system() + "\n\n" + stage1_people_addendum(spec, label_map)` and `stage2_system(brief) + "\n\n" + stage2_people_addendum()`. The addenda already exist at `backend/app/curator/people_prompts.py:62-156`.
- `backend/app/curator/anthropic_client.py` — async port of `api.rs`:
  - `class AnthropicCuratorClient(api_key: str, model: str)` async-context-managed (one httpx.AsyncClient with pooling).
  - `async test_connection()` — single-token probe; distinguishes 401 from network/other.
  - `async run_stage1(candidate_count, sub_event_count, thumb_paths, label_map=None, intent=None) → SummaryResult` — **system block list, no `cache_control`**.
  - `async run_stage2_subevent(brief, sub_event, thumb_paths_per_frame, tech_lines, label_map=None) → ClusterJudgmentBatch` — **system block list with `cache_control: {"type": "ephemeral"}` on the single block.** This is the structural cache invocation; getting it wrong silently makes every Stage 2 call full-price.
  - Internal `_send_with_retries` mirrors `api.rs:230-290`: exponential backoff `[1, 4, 16]` seconds on 429/5xx, honors `retry-after` header, never retries 401.
  - Internal `_parse_tool_use_brief`, `_parse_tool_use_judgments`. Pydantic validation on the parsed dicts.
  - Verify in PR: whether `anthropic-beta: prompt-caching-2024-07-31` header is still required in 2026 (use `claude-api` skill / current Anthropic docs).
- `backend/app/services/thumbnails.py` — first-class module, *not* an inline pipeline helper. Three reasons (per Plan-agent critique): Stage 1 needs stratified ≤24 thumbs at 250px; Stage 2 needs ~1440px per asset; the privacy disclosure (`SPEC.md` §13: "Thumbnails sent to Anthropic are 1440px (Stage 2) or 250px (Stage 1)") is auditable only if there's one chokepoint. API:
  - `prefetch_stage1(immich, sub_events, k=24, cache_dir) → list[Path]` — stratifies across sub-events, fetches via `immich.fetch_thumbnail(..., size="thumbnail")`, writes to disk, returns paths. Bounded concurrency (semaphore=8, mirroring `immich.py:222`).
  - `prefetch_stage2(immich, sub_event, cache_dir) → list[Path]` — fetches `size="preview"` for every asset.
  - `gc_run_cache(run_id, cache_dir)` — called from pipeline's `finally`. `~/.cache/immich-curator/<run_id>/`.
- `backend/app/routers/people.py` — `_estimate_cost` removed; calls `cost.estimate_cents_for_run` from M0.

**Tests** (mirror PhotoSift's test patterns):
- `parse_tool_use_judgments_extracts_array` — synthetic dict response, parser produces typed output (mirror `api.rs:329-359`).
- `parse_tool_use_brief_errors_when_no_tool_use` — synthetic response without tool_use block.
- `stage2_system_inlines_brief` — system text contains brief fields (mirror `prompts.rs:152-165`).
- `stage1_system_does_not_have_cache_control` — assemble full Stage 1 request, assert `system[0].cache_control is None`.
- `stage2_system_has_ephemeral_cache_control` — assemble full Stage 2 request, assert `system[0].cache_control == {"type": "ephemeral"}`. **This catches the silent-cache-disable regression.**
- `retry_honors_retry_after` — fake httpx transport returns 429 with `retry-after: 2`, second call OK.
- `does_not_retry_401` — fake transport returns 401, exception raised on first call.
- `thumbnails_prefetch_stage1_stratifies` — synthetic 5-sub-event candidate set, k=24, returns ≤24 paths spread across sub-events.
- `thumbnails_gc_clears_run_dir` — temp dir + run_id, gc removes only that subdir.
- `live_test_connection` — gated by `CURATOR_LIVE_TEST_KEY` env var with `pytest.mark.skipif`. Default-skipped, hits real Anthropic when run explicitly.

**One-day cache-hit-rate spike (NOT a milestone — a throwaway branch):**
Hardcoded 4-asset sub-event, hardcoded brief, two consecutive Stage 2 calls against real Anthropic. Assert `cache_creation_input_tokens > 0` on call 1 and `cache_read_input_tokens > 0` on call 2. If this fails, prompt assembly has a non-obvious whitespace-or-ordering bug. Run before merging M2.

### M3a — Pipeline orchestrator (against mocked Anthropic)

**Files:**
- `backend/app/services/pipeline.py` — `async run_pipeline(run_id: int, db, immich_creds, anthropic_key)`. Loads run; resolves people candidates (re-runs the resolver — cheap vs. LLM); partitions; prefetches Stage 1 thumbs; calls Stage 1; persists `sub_events`; for each sub-event, prefetches Stage 2 thumbs and calls Stage 2 with bounded concurrency (sem=2 — respects rate limits while still amortizing the cache); runs Stage 3 deterministic assembler; persists `judgments`; marks run `complete`. Persists rendered prompts to `prompt_log` after `PersonLabelMap` substitution (privacy assertion: never persist pre-mapping).
- `backend/app/services/scheduler.py` — `enqueue(run_id)` dispatches a background task. **Decision needed:** asyncio.TaskGroup vs. anyio.create_memory_object_stream queue. Single-process; no Redis. Document choice in `docs/DECISIONS.md`. On graceful shutdown, in-flight runs mark themselves `failed` with a recoverable error.
- `backend/app/services/assembler.py` — Stage 3 deterministic per `SPEC.md` §7.3. Drops `suggested_action == "exclude"` and any `violates_constraint != null`. Groups `include` by sub-event. Allocates `target_album_size` (from brief) proportionally to sub-event richness, floor=1, ceiling=10. Within each, top-N by `album_inclusion_score`. Adds `runner_up` overflow if a sub-event under-allocates. Cross-sub-event near-dup pruning: for v0.1 use asset_id dedupe only (phash isn't available; log a TODO). **Returns a typed result with explicit drop counts** for `excluded_by_action`, `excluded_by_violation`, `excluded_by_score`, `excluded_by_dedup`. The M4 UI's "Excluded panel" renders these directly.
- `backend/app/services/progress.py` — in-memory pubsub keyed by `run_id`. Pipeline emits events; SSE handler subscribes. Events: `stage1_started`, `stage1_complete`, `stage2_progress {n, total}`, `stage3_complete`, `done`, `failed`.
- `backend/app/routers/runs.py` — adds `GET /api/v1/runs/{id}/stream` (SSE).
- `backend/app/routers/people.py` — `_enqueue_run` (now `_create_and_enqueue_run`) calls `scheduler.enqueue(run_id)` after persisting.
- `backend/app/services/cost_tracker.py` — accumulator only. `record_call(run_id, model, usage)` updates `runs.cost_cents`. Mid-run halt logic deferred to M3b.

**Tests:**
- Full pipeline against mocked Anthropic + mocked Immich: 50-asset 3-sub-event scenario, verifies sub-events persisted, judgments persisted with `prompt_version` set, `cost_cents` accumulated, run marked `complete`.
- Assembler: synthetic judgments → expected album. Edge case: sub-event with all-violators → empty section, dropped count populated.
- Pubsub: subscriber sees the event sequence in order; late subscriber gets a "current state" snapshot if joining mid-run.
- Cost tracker accumulates correctly across calls.

### M3b — Cost ceiling enforcement + Stage 2 retry semantics + live smoke

**Files:**
- `backend/app/services/cost_tracker.py` — extends with `check_ceiling(run_id, projected_remaining_cents) → bool` (raises `CostCeilingExceeded` if `current + projected > ceiling`).
- `backend/app/services/pipeline.py` — adds two ceiling-check call sites:
  1. **After Stage 1, before Stage 2 fan-out:** projected remaining = `len(sub_events) × stage2_estimate_cents(model)`. If over ceiling, halt with status `failed`, `error="cost ceiling exceeded after Stage 1"`. Persist the partial result (Stage 1 brief is intact).
  2. **Before each Stage 2 call:** project remaining = `(remaining_subevents × stage2_estimate_cents) + (1 if narrative else 0)`. Halt with partial result and `failed` status.
- Stage 2 wrong-size judgments handling per `SPEC.md` §12: validate `len(judgments) == len(frames)`. On mismatch, retry the call once with a stricter reminder appended to the user message. On second mismatch, mark that sub-event as failed and continue. Surface in UI as "Section ranking unavailable; review manually" (M4).

**Tests:**
- `cost_ceiling_pre_stage1_short_circuits` — pre-flight estimate exceeds ceiling, run rejected.
- `cost_ceiling_post_stage1_halts` — Stage 1 fits, projected Stage 2 fan-out doesn't, halt with partial result.
- `cost_ceiling_mid_stage2_halts` — first 3 of 5 Stage 2 calls succeed within budget, 4th would exceed, halt with partial result. Run shows 3 sub-events with judgments + 2 incomplete.
- `stage2_wrong_shape_retries_once` — first response has `len(judgments) != len(frames)`, second succeeds.
- `stage2_wrong_shape_twice_marks_subevent_failed` — both responses mismatched, sub-event marked failed, pipeline continues.
- `live_smoke_full_run` — gated by `CURATOR_LIVE_TEST_KEY`. Fixture: a tiny pre-canned 8-asset 2-sub-event candidate set against real Anthropic. Asserts: run completes, `cache_read_input_tokens > 0` on call 2, total cost < 10¢. Default-skipped.

### M4 — Review UI + album commit

**Files:**
- `frontend/src/routes/runs/[id]/+page.svelte` — replaces M1's placeholder. Loads run, subscribes to SSE for live progress, then renders the proposal once `done`. Vertical scroll, three regions per `SPEC.md` §10:
  - Header: editable title (defaults to brief's `narrative_arc` or similar), subtitle "n photos across m sections. Cost: $X.XX. Targets: Person A, Person B. Scope: primary." Action bar: Save / Re-generate / Discard.
  - Sections: one per sub-event, in temporal order. Each renders a `SubEventSection.svelte`.
  - Excluded panel (collapsed): runners-up, constraint violators, low scorers — counts directly from the assembler's typed drop result.
- `frontend/src/lib/components/SubEventSection.svelte`, `FrameCard.svelte`, `ExcludedPanel.svelte`, `RunHeader.svelte`. All Svelte 5 runes, mirroring the patterns in `frontend/src/lib/components/PersonPicker.svelte` and `ScopeControls.svelte`.
- `frontend/src/lib/api/runs.ts` — adds `streamRun(id, callback)` (EventSource wrapper), `patchJudgment(runId, assetId, override)`, `commitRun(runId, name, description?)`.
- `backend/app/routers/runs.py` — adds:
  - `PATCH /api/v1/runs/{id}/judgments/{asset_id}` with body `{user_override: "include" | "exclude" | null}`. Persists to `judgments.user_override`.
  - `POST /api/v1/runs/{id}/commit` with body `{album_name, description?}`. Idempotent on `runs.immich_album_id`: second call updates the existing album rather than creating a duplicate. Resolves the final asset list (`include` rows respecting `user_override`), POSTs to Immich's `/api/albums`, persists `immich_album_id`, marks run `committed`. Provenance description includes target labels + scope + cost.
- `backend/app/routers/assets.py` — new. `GET /api/v1/assets/{id}/thumbnail?size=preview` proxy endpoint that adds the Immich api-key header server-side. Avoids leaking the key to the browser. The frontend uses this for grid thumbnails.

**Tests:**
- Commit endpoint with mocked Immich: first call creates album, second call updates it (no duplicate).
- Patch endpoint persists override; pipeline's final asset list respects override on commit.
- Frontend Vitest smoke for `runs/[id]` if Vitest is configured (otherwise integration smoke is sufficient — single-user app, no automated browser tests required for v0.1).

### M5 — Settings + keyring + Docker

**Files:**
- `backend/app/services/config.py` — rewrite. Backed by `keyring` package (libsecret on Linux, Credential Manager on Windows) with `.env` fallback. Three keys under `KEYRING_SERVICE = "immich-curator"`: `anthropic_api_key`, `immich_api_key`, `immich_url`. The `Depends(get_immich_credentials)` interface stays the same — call sites in `backend/app/routers/people.py` etc. don't change.
- `backend/app/routers/config.py` — new. `GET /api/v1/config` returns presence/absence + URL (never returns key bodies). `POST /api/v1/config/anthropic` and `POST /api/v1/config/immich` store. `POST /api/v1/config/test` calls `AnthropicCuratorClient.test_connection()` and `ImmichClient.ping()`, reports both statuses.
- `frontend/src/routes/settings/+page.svelte` — three fields, a test-connection button, and a "what gets sent to Anthropic" disclosure that reads from `prompt_log` (most recent entry) and renders the actual rendered prompt. **Auditability bar from `SPEC.md` §13.**
- Backend startup hook: if any required credential is missing, redirect `/curate/people` and `/runs/[id]` to `/settings`. Single-user app, no auth between curator and browser for v0.1 (the deployment model is "behind Proxmox-internal port"). Document this in DECISIONS.md.
- `Dockerfile` — multi-stage: build SvelteKit static, then `python:3.12-slim` with uvicorn serving FastAPI + static. `EXPOSE 8000`.
- `docker-compose.yml` — example for Proxmox-alongside-Immich. Volumes: `~/.local/share/immich-curator` (DB) and `~/.cache/immich-curator` (thumbs). Network attached to the Immich docker network so internal hostnames resolve.
- `README.md` — end-to-end flow: `docker-compose up`, browse to `:8000`, configure credentials, curate a people-mode run.

**Tests:**
- Config endpoints with mocked keyring: round-trip set/get/test.
- Startup redirect when no credentials are configured.

---

## 4. Cross-cutting concerns surfaced explicitly

| Architectural rule | Surfaced in | How it's testable |
|---|---|---|
| **Privacy (PersonLabelMap)** | M2 (prompt assembly), M3a (`prompt_log` persistence) | M2 tests assert no UUIDs in rendered prompt text. M3a test: render prompt for spec with two real-looking UUIDs, assert neither appears in persisted `prompt_log` row. |
| **Cost ceiling (mid-run hard stop)** | M3b explicitly | Three M3b tests cover pre-Stage-1, post-Stage-1, mid-Stage-2 halt paths. |
| **Drop reasons (auditability)** | M1 (resolver — already done), M3a (assembler — typed drop counts), M4 (UI rendering) | Assembler returns a typed `AssemblyResult` with `excluded_by_action`, `excluded_by_violation`, `excluded_by_score`, `excluded_by_dedup`. M4 renders directly. |

---

## 5. Decisions

Resolved decisions live in `docs/DECISIONS.md`. Open items still affecting M2–M3:

1. ~~**SQLModel vs. raw aiosqlite + Pydantic.**~~ → **D1 in DECISIONS.md**: SQLModel + async SQLAlchemy.
2. **TaskGroup vs. memory_object_stream queue** for the scheduler (M3a). Single-process, in-memory; both work; pick one and document why.
3. ~~**Sub-event size cap for Stage 2.**~~ → **D2 in DECISIONS.md**: Partitioner enforces `MAX_STAGE2_FRAMES_PER_CALL = 30`.
4. **Whether `anthropic-beta: prompt-caching-2024-07-31` is still required** (M2). Verify with current Anthropic docs.
5. **Tool name change → `CURRENT_PROMPT_VERSION = 2` on day one** (M2). PhotoSift's reference uses `record_shoot_summary`; spec uses `record_brief`; the prompt body references the tool by name.

Also captured in `docs/DECISIONS.md`: **D4** (missing-timestamp assets become `judgments` excludes, no new table) and **D5** (GPS as two REAL columns + `@property centroid_gps`).

---

## 6. Open questions for the user (non-blocking; defer to PR-time unless flagged)

1. **`cost_ceiling_cents` upper bound.** `backend/app/routers/people.py:151` currently allows up to 2000¢ ($20). `CLAUDE.md` says default $2.00 per run. Is the $20 cap intentional (escape hatch for very large albums) or a typo? Recommend keeping $20 as the upper bound but defaulting to $2.
2. **`narrative` flag in v0.1.** Current proposal: M1 backend rejects `narrative=true` with 400; Svelte form keeps the checkbox but UI shows the error. Alternative: hide the checkbox until v0.3. Asking because the form is already shipped.
3. **Session-cookie auth.** `SPEC.md` §9 specifies argon2id + cookie. v0.1 deploys behind Proxmox-internal — does the user want auth in v0.1 (then it lands in M5), or defer until v0.x? Current proposal: defer; document in DECISIONS.md.

---

## 7. Verification plan

**Per-milestone:**
- Every milestone leaves the existing 15 tests green.
- Each new module has unit tests in the `test_people_*.py` style: synthetic fixtures, no live API by default, `live_*` tests gated behind env-var + `pytest.mark.skipif`.
- Run after each milestone: `cd backend && python -m pytest tests/ -v` (the user explicitly asked this be the baseline).

**End-to-end (after M5, on the server):**
1. SSH `jsakkos@192.168.1.122`, `cd ~/froods/immich-curator`, `docker compose up` against the real Immich instance running on the same host.
2. Browse to `:8000/settings`, paste Anthropic + Immich keys, click Test Connection — both should succeed.
3. Browse to `/curate/people`, pick two recognized people, set scope = `primary`, click Generate.
4. Watch the SSE progress stream on `/runs/{id}`: Stage 1 starts, Stage 2 progresses sub-event by sub-event, run reaches `complete`.
5. Review the proposed album: each section is a sub-event; each frame card shows rank, scores, reason. Excluded panel surfaces drop counts.
6. Tweak a few frames (keep / swap / remove), name the album, click Save to Immich.
7. Verify in Immich: a real album exists with the expected photos and a provenance description.
8. Verify cost: total in the UI matches the sum of `judgments.cost_cents` (or however we expose it); never exceeds the ceiling.

**Cache hit verification (one-time, during M2):**
- Cache-hit-rate spike confirms `cache_read_input_tokens > 0` on Stage 2 call 2 of a real run.

---

## 8. Critical files (existing — read or extend)

- `C:\Github\immich-curator\CLAUDE.md` — non-negotiable rules.
- `C:\Github\immich-curator\docs\SPEC.md` — §6 partitioner, §7 LLM stages, §8 schema, §9 API surface, §10 review UI, §13 privacy.
- `C:\Github\immich-curator\docs\photosift_reference\{api,cost,prompts,types}.rs` — port targets.
- `C:\Github\immich-curator\backend\app\routers\people.py` — `_enqueue_run` stub at line 229 is the integration point for M1.
- `C:\Github\immich-curator\backend\app\services\immich.py` — `fetch_thumbnail`, `get_assets` semaphore pattern (mirror in `thumbnails.py`).
- `C:\Github\immich-curator\backend\app\curator\people_prompts.py` — addenda + label map; the privacy chokepoint M2's prompt assembly composes with.
- `C:\Github\immich-curator\frontend\src\routes\curate\people\+page.svelte:48` — `goto('/runs/' + run_id)` redirects to a 404 today; M1's placeholder closes that gap.
- `C:\Github\immich-curator\backend\tests\test_people_resolver.py` — the test style (`AsyncMock`, table-driven) every new module should mirror.
