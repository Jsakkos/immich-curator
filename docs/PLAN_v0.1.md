# Immich Curator — v0.1 milestone plan

**Date:** 2026-05-04 (initial), kept current as milestones land.
**Project root:** `C:\Github\immich-curator\` (Windows dev), `~/froods/immich-curator/` on `jsakkos@192.168.1.122` (server).
**Scope:** v0.1 only — narrowest end-to-end slice that lets a user curate a real album from a people-mode candidate set.

## Current status (2026-05-04)

- ✅ **Setup** — project promoted to repo root; `.gitignore` + `docs/DEV.md` added; initial sync to `~/froods/immich-curator/`.
- ✅ **M0 — types + cost** (commit `d4a7778`). Pydantic v2 wire types with discriminated unions, `CuratorBrief` + `CuratorJudgment` per SPEC §7, integer micro-USD pricing for Sonnet/Haiku/Opus, Sonnet-fallthrough for unknown models. 31 new tests; full suite 46/46 green. Pricing values pulled from PhotoSift's Jan 2026 reference — re-verify before M2's first live call.
- ⏭️ **M1 — persistence + partitioner.** Next.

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

**Files:**
- `backend/pyproject.toml` — pin: `fastapi`, `uvicorn[standard]`, `httpx`, `pydantic>=2`, `sqlmodel`, `aiosqlite`, `keyring` (defer real use to M5), `pytest`, `pytest-asyncio`, `anthropic` (only if I decide to use the SDK in M2; otherwise drop). Justify each in commit body.
- `backend/app/services/db.py` — `init_db()`, `get_session()` FastAPI dependency. SQLite at `~/.local/share/immich-curator/curator.db` per `CLAUDE.md`. WAL mode. **Document the choice (raw SQL vs SQLModel for async aiosqlite) in `docs/DECISIONS.md`.** Default recommendation: SQLModel for the typed-row-as-API-response convenience, but verify async story works before committing.
- `backend/app/migrations/0001_initial.sql` — schema from `SPEC.md` §8 verbatim. Plus three additions:
  1. `schema_version` one-row table (`SELECT version FROM schema_version` returns the current applied migration ordinal). Cheap insurance.
  2. `prompt_log` table (`run_id`, `stage` ENUM-as-text {stage1, stage2, stage3_narrative}, `sub_event_id` nullable, `system_text` TEXT, `user_text_preview` TEXT, `prompt_version` INTEGER, `created_at` TIMESTAMP). Required for `SPEC.md` §13 "what gets sent to Anthropic" disclosure in M5; retrofitting later is annoying.
  3. `runs.cost_ceiling_cents INTEGER NOT NULL DEFAULT 200` — currently only in the request body; persist so mid-run check (M3b) can consult it.
- `backend/app/services/partitioner.py` — pure async function `async partition(candidates: list[CandidateAsset]) → list[SubEvent]` per `SPEC.md` §6.1:
  - Sort by `captured_at`. Break on `gap > 90min` OR (`gap > 30min` AND haversine GPS distance > 500m) OR (date change AND `gap > 6h`).
  - Post-process: merge sub-events with <3 assets into temporal neighbor.
  - Recursive split when `> 80` assets — for v0.1, fall back to time-bisect only (the spec says "by phash cluster centroids"; phash isn't on `ImmichAsset` and we're not adding face/image processing per `CLAUDE.md`). Document the deferral.
  - **CRITICAL:** also chunk any sub-event whose Stage 2 max_tokens budget (`220 * len`) exceeds Sonnet's output cap. PhotoSift's reference uses `220 * cluster_size` (`api.rs:178`); 36 frames × 220 ≈ 7920 tokens is close to typical caps. Add a `MAX_STAGE2_FRAMES_PER_CALL = 30` constant; sub-events larger than that split for Stage 2 purposes (separate from partitioner's >80 hard split). The partitioner can return sub-events that the Stage 2 caller then chunks; OR the partitioner already enforces the smaller cap. Decide in this PR; document in DECISIONS.md.
- `backend/app/models/runs.py` — Pydantic models for the new tables: `RunRow`, `SubEventRow`, `JudgmentRow`, `PersonPresenceRow`, `PromptLogRow`. Plus a domain `SubEvent` model (matches `SPEC.md` §6.2: `id`, `asset_ids`, `start_time`, `end_time`, `centroid_gps`, `asset_count`, optional `title`, `summary`).
- `backend/app/routers/people.py` — replace `_enqueue_run` stub: persist a `runs` row with full `spec_json`, `intent`, `narrative`, `model`, `prompt_version`, `cost_ceiling_cents`, status `pending`. Return its real id. **Reject `narrative=true` with 400** ("not yet supported in v0.1") — M4/v0.3 lifts this. The Svelte form continues to expose the checkbox; backend rejects so the user sees a clear error rather than a silent drop.
- `backend/app/routers/runs.py` — new router. `GET /api/v1/runs/{id}` returns the row. (The other run endpoints land in M3+.)
- `frontend/src/routes/runs/[id]/+page.svelte` — placeholder page. Loads `getRun(id)`, displays "Run #N — status: pending" or similar. Removes the silent 404 and gives M2/M3 a manual-test target.
- `frontend/src/lib/api/runs.ts` — `getRun(id) → RunRow` typed against `lib/api/types.ts`.

**Tests:**
- Schema applies cleanly to a fresh in-memory aiosqlite.
- Partitioner: table-driven (mirror `test_people_resolver.py` style) — single asset, two assets within a sub-event, two assets across a 90-min break, GPS-driven break, day-rollover break, sub-events <3 merged, sub-events >80 split, Stage-2-frame cap split.
- Run persistence: POST creates a row in `pending` with the spec round-tripping cleanly.
- `narrative=true` returns 400.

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

## 5. Decisions deferred to per-PR DECISIONS.md notes

These are real choices that affect M1–M3 and warrant a written rationale:
1. **SQLModel vs. raw aiosqlite + Pydantic.** Async SQLModel has historical sharp edges; verify before committing.
2. **TaskGroup vs. memory_object_stream queue** for the scheduler. Single-process, in-memory; both work; pick one and document why.
3. **Sub-event size cap for Stage 2.** Whether the partitioner enforces `MAX_STAGE2_FRAMES_PER_CALL = 30` directly, or returns larger sub-events that the Stage 2 caller chunks. Current proposal: partitioner enforces (one chokepoint).
4. **Whether `anthropic-beta: prompt-caching-2024-07-31` is still required.** Verify with current Anthropic docs in M2.
5. **Tool name change → `CURRENT_PROMPT_VERSION = 2` on day one** (PhotoSift's reference uses `record_shoot_summary`; spec uses `record_brief`; the prompt body references the tool by name).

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
