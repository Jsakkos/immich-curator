# Immich Curator — v0.2 milestone plan

**Date:** 2026-05-05 (initial), kept current as milestones land.
**Project root:** `C:\Github\immich-curator\` (Windows dev), `~/froods/immich-curator/` on `jsakkos@192.168.1.122` (server).
**Scope:** v0.2 — hardening + cost calibration + first additional candidate mode (trip).

## Current status (2026-05-05)

- (no v0.2 milestones landed yet — see `docs/PLAN_v0.1.md` for v0.1 history.)

---

## 1. Context

v0.1 shipped on 2026-05-05: a real album landed in the homelab Immich from a
people-mode candidate set, the full pipeline (Stage 1 → Stage 2 → Stage 3 →
commit) ran end-to-end against real Anthropic, and the SPEC §13 privacy
disclosure was wired into the settings UI. 184 backend tests pass + 2
skipped live tests. The acceptance run flagged one residual issue:

> **First-run cost calibration:** ~$0.60 actual for ~70 photos / 2 people on
> Sonnet 4.6, vs the `cost.estimate_cents_for_run` heuristic projecting ~8¢
> — **roughly 7× under-projection.**

The runtime per-call ceiling check (D11) catches this so users don't get
surprise bills, but the pre-Generate UI estimate is misleading. v0.2's
charter starts there, then picks up the deferred items from v0.1's
DECISIONS.md (Alembic migrations, explicit failed-sub-event surfacing) and
adds the lowest-risk new candidate mode (trip).

The original `docs/SPEC.md` §14 roadmap is **stale**: it lists
"v0.2 = People mode" but people mode shipped in v0.1. This plan supersedes
the §14 ordering. SPEC §15 (open questions) and DECISIONS.md (D1, D8, D10,
D13) are the live forward-looking surfaces.

The three architectural rules (`CLAUDE.md` "Architectural rules" section)
carry over and remain non-negotiable:
- **Privacy:** person UUIDs and names never reach Anthropic.
- **Cost ceiling:** $2.00/run default, hard-stopped *during* a run.
- **Drop reasons:** every excluded asset has an attributable reason.

Each v0.2 milestone surfaces at least one of these rules as a testable
invariant — see §4 cross-cutting concerns.

---

## 2. Project understanding

**What v0.2 ships:**
- Cost-tracking infrastructure: per-call token rows persisted on every
  Anthropic call, audit endpoint, recalibrated estimator constants.
- Schema migration tooling: Alembic, with a baseline migration matching the
  v0.1 SQLModel state and at least two follow-up migrations exercising the
  workflow.
- Failed sub-events become an explicit DB column, not an inferred
  `len(judgments) == 0` heuristic.
- Trip-mode candidate selection (date range + optional GPS bbox), reusing
  the v0.1 pipeline unchanged.

**What v0.2 does NOT ship (deferred to v0.3+):**
- Narrative path (Stage 3 narrative). Already deferred from v0.1.
- Period mode and lasso mode.
- CLIP-based partitioner splitting (SPEC §6.1).
- Phash near-duplicate pruning (SPEC §7.3).
- Browser auth (D13). Currently scoped out; revisit if exposing the
  curator beyond Proxmox-internal becomes a requirement.

**v0.1 components reused unchanged:**
- The whole pipeline (`services/pipeline.py`, `services/scheduler.py`,
  `services/assembler.py`, `services/progress.py`).
- The Anthropic client (`curator/anthropic_client.py`) including
  structural cache invocation.
- The thumbnail prefetch + GC (`services/thumbnails.py`).
- The review UI (`routes/runs/[id]/+page.svelte` and components). M2 adds
  one banner widget; M1 adds a small breakdown disclosure. Otherwise
  intact.
- The settings/keyring config (`services/config.py`, `routers/config.py`).
- Docker packaging (`Dockerfile`, `docker-compose.yml`).

**Things to verify at PR-time (do not assume from v0.1):**
- Anthropic pricing for Sonnet 4.6 in `curator/cost.py:46-51` — the M1
  recalibration is the moment to re-check the table values against the
  current Anthropic pricing page.
- Whether the `2024-07-31` prompt-caching beta header has been
  reintroduced in any post-v0.1 SDK migration (D6/D7 in DECISIONS.md
  said no in 2026-05; verify before any change to the request shape).

---

## 3. Milestone plan

Each milestone is PR-sized, independently testable, and lands shippable.
Sequencing puts schema-mutation tooling first (M0) so M1 and M2 land via
real migrations, not by retro-fitting tooling onto changes that already
shipped.

### M0 — Alembic bootstrap (D1 follow-through)

**Why first:** v0.1 used `SQLModel.metadata.create_all` (D1 explicitly
deferred Alembic). The next two milestones each add columns or tables.
Doing Alembic before *any* schema change is the only ordering that avoids
landing migrations retroactively. M0 ships migration tooling against the
current schema as a baseline, with no semantic changes — the diff is
purely tooling.

**Files:**
- `backend/alembic.ini` *(new)* — points at `backend/alembic/`, reads
  `sqlalchemy.url` from the `DB_PATH` resolution in `services/config.py`
  via the env hook so the migration picks up the same path as the
  running app.
- `backend/alembic/env.py` *(new)* — async-aware. Uses
  `connectable.connect()` with the same `aiosqlite` URL the app uses.
  Imports `SQLModel.metadata` from `app.models.runs` as the
  `target_metadata`.
- `backend/alembic/script.py.mako` *(new)* — default template.
- `backend/alembic/versions/0001_baseline.py` *(new)* — autogenerated
  via `alembic revision --autogenerate -m "baseline"` against a fresh
  `:memory:` database that has had `metadata.create_all` run on it.
  Reviewed by hand before commit; the diff at this point should be
  "nothing" semantically (every table/column matches what
  `create_all` would have produced).
- `backend/app/services/db.py` *(modify)* — `init_db()` switches from
  `await conn.run_sync(SQLModel.metadata.create_all)` to a programmatic
  `alembic upgrade head` via the Alembic Python API
  (`alembic.command.upgrade(config, "head")`). Avoids shelling out from
  a request-path.
- `backend/pyproject.toml` *(modify)* — add `alembic>=1.13` to runtime
  deps. Alembic is needed at app startup, not just at dev time, so it
  belongs in `[project] dependencies` not `[project.optional-dependencies] dev`.
- `docs/DEV.md` *(modify)* — append a "Schema changes" section
  documenting the `alembic revision --autogenerate -m "..."` workflow,
  the requirement to review the generated migration by hand, and the
  invariant that any PR touching `models/runs.py` must include a
  migration in the same commit.

**Tests:**
- `tests/test_alembic.py::test_baseline_matches_current_schema` *(new)*
  — bring up an `:memory:` database, run `alembic upgrade head`,
  introspect `sqlite_master` for tables/columns, compare to
  `SQLModel.metadata.tables`. Fails if anyone bypasses Alembic for a
  schema change.
- `tests/test_alembic.py::test_downgrade_roundtrip` *(new)* — `upgrade
  head` → `downgrade base` → `upgrade head` leaves no residue and the
  schema is identical.
- The existing 184 backend tests must stay green. The swap from
  `create_all` to `upgrade head` is intended as a no-op — if any test
  fails, the autogenerated migration is wrong.

**Out of scope:** No CI step yet — the discipline lives in DEV.md plus
the schema-match test. Postgres support stays out (D1 calls out (c) as
out-of-scope until further notice).

### M1 — Cost calibration via per-call token persistence

**Why second:** First real exercise of the M0 migration tooling, and
closes v0.1's residual. The v0.1 estimator under-projected by ~7×
because token counts were never persisted per-call — only aggregated
into `Run.cost_cents`. Without per-call data, recalibrating the
constants is guesswork. M1 instruments first, recalibrates second,
inside the same PR.

**Files:**
- `backend/app/models/runs.py` *(modify)* — new `CallUsage` SQLModel:
  - `id` int PK
  - `run_id` int FK
  - `stage` text (`"stage1"` | `"stage2"`)
  - `sub_event_id` int nullable (NULL for Stage 1)
  - `model` text
  - `input_tokens`, `output_tokens`, `cache_read_input_tokens`,
    `cache_creation_input_tokens` int
  - `cost_cents` int (mirrored from
    `actual_cost_cents_for_usage` for one-row audit)
  - `created_at` datetime
  - Index on `(run_id, created_at)` for the audit endpoint.
  - **A new table, not columns on `PromptLog`.** `PromptLog` is the
    privacy-disclosure surface (SPEC §13) — it stores prompt text so
    the user can audit what was sent. `CallUsage` is telemetry. Keeping
    them separate avoids accidentally surfacing telemetry through the
    disclosure path or vice versa. See D15.
- `backend/alembic/versions/0002_call_usage.py` *(new)* — autogenerated
  migration, reviewed by hand.
- `backend/app/services/cost_tracker.py` *(modify)* — `record_call`
  signature gains `stage`, `sub_event_id` parameters. Inside the same
  `session_scope` as the existing `Run.cost_cents` update, also
  inserts a `CallUsage` row. Atomicity guarantees the per-call rows
  never sum to a different value than the aggregate.
- `backend/app/services/pipeline.py` *(modify)* — Stage 1 call site
  passes `stage="stage1", sub_event_id=None`; Stage 2 call sites pass
  `stage="stage2", sub_event_id=sub_event.id`. No other behavior
  change.
- `backend/app/curator/cost.py` *(modify)* — recalibrate
  `_STAGE1_BASE_CENTS_SONNET`, `_STAGE2_BASE_CENTS_SONNET`,
  `_ASSETS_PER_STAGE2_CALL` (cost.py:103-147) from the v0.1 acceptance
  run's data **plus** at least one fresh canonical run executed
  post-instrumentation. Verify Sonnet 4.6 pricing in `_SONNET_PRICES`
  (cost.py:46-51) hasn't shifted before deriving constants.
- `backend/app/routers/runs.py` *(modify)* — new endpoint
  `GET /api/v1/runs/{id}/usage` returning the `CallUsage` rows in
  temporal order. Shape: `[{stage, sub_event_id, input_tokens,
  output_tokens, cache_read_input_tokens, cache_creation_input_tokens,
  cost_cents, created_at}, ...]`.
- `frontend/src/lib/api/runs.ts` *(modify)* — `getRunUsage(id)` typed
  helper.
- `frontend/src/lib/components/RunHeader.svelte` *(modify)* — small
  expandable "cost breakdown" disclosure under the existing cost
  subtitle, fed by `getRunUsage`. Collapsed by default; matches the
  Excluded-panel-collapsed pattern.

**Tests:**
- `tests/test_cost_tracker.py::test_record_call_persists_call_usage`
  *(new)* — call `record_call`, query `CallUsage`, assert one row with
  expected fields and that the row's `cost_cents` matches the delta
  applied to `Run.cost_cents`.
- `tests/test_curator_cost.py::test_estimate_within_2x_of_actual_for_v0_1_fixture`
  *(new)* — synthetic fixture: a 70-asset / 2-sub-event run whose
  mocked Anthropic `Usage` matches the v0.1 acceptance numbers.
  After M1 recalibration, `estimate_cents_for_run(70, "claude-sonnet-4-6")`
  must land within 2× of the actual cost reconstructed from the
  fixture's Usage. **This is the regression test for the 7× gap.**
- The existing
  `test_curator_cost.py::test_sonnet_typical_cluster_call_in_expected_range`
  range may tighten or shift — update the asserted bounds if so, with
  a comment pointing back to the calibration data.
- `tests/test_runs_router.py::test_get_run_usage_returns_temporal_order`
  *(new)* — POST a run, mock the pipeline to record three calls,
  GET `/runs/{id}/usage`, assert order.
- `tests/test_runs_router.py::test_get_run_usage_404_on_missing` *(new)*.

**Privacy invariant:** `CallUsage` does NOT store prompt or response
text. Only token counts and cost. The §13 disclosure path remains
`PromptLog`-only.

### M2 — Failed sub-event surfacing (D10 follow-through)

**Why:** D10 left failed sub-events as "inferable from
`len(judgments) == 0`." That heuristic is fragile and ambiguous: a
sub-event where Stage 2 returned all-violators also produces zero
persisted judgments (M3a's assembler drops them), but it's not a
failure — the section just had nothing worth including. M2 makes the
failure mode explicit so the review UI can render
"Section ranking unavailable; review manually" without false
positives, and so the M3b cost-ceiling halt becomes auditable.

**Files:**
- `backend/app/models/runs.py` *(modify)* — `SubEvent.failure_reason:
  str | None` column. Free-text with a known vocabulary
  (`stage2_retry_exhausted`, `cost_ceiling_during_stage2`); see D16.
- `backend/alembic/versions/0003_subevent_failure_reason.py` *(new)*.
- `backend/app/services/pipeline.py` *(modify)* —
  - Stage 2 retry-exhaustion branch (currently writes zero judgments
    and emits `STAGE2_PROGRESS` with `failed_sub_event_id`) now also
    sets `SubEvent.failure_reason = "stage2_retry_exhausted"` inside
    the same `session_scope`.
  - Cost-ceiling halt mid-Stage-2 branch sets
    `SubEvent.failure_reason = "cost_ceiling_during_stage2"` on every
    not-yet-processed sub-event before raising.
- `backend/app/routers/runs.py` *(modify)* —
  `GET /runs/{id}.excluded_counts.failed_sub_event_count` now reads
  `SubEvent.failure_reason IS NOT NULL` instead of inferring from
  judgment count. The shape stays the same; only the source-of-truth
  shifts.
- `frontend/src/lib/components/SubEventSection.svelte` *(modify)* —
  when `failure_reason` is set, render a small banner above the
  section: "Section ranking unavailable — review manually." If the
  reason is `cost_ceiling_during_stage2`, the banner mentions the
  ceiling specifically.

**Tests:**
- `tests/test_pipeline.py::test_marks_subevent_failed_on_retry_exhaustion`
  *(new)* — replaces the M3b implicit assertion. Mock Anthropic to
  return wrong-shape judgments twice; assert
  `SubEvent.failure_reason == "stage2_retry_exhausted"`.
- `tests/test_pipeline.py::test_marks_subevents_failed_on_cost_ceiling_halt`
  *(new)* — mock costs to exceed ceiling mid-Stage-2; assert remaining
  sub-events have
  `failure_reason == "cost_ceiling_during_stage2"`.
- `tests/test_runs_router.py::test_get_run_distinguishes_failed_from_all_violators`
  *(new)* — two sub-events with zero judgments, one with
  `failure_reason` set, one without. `failed_sub_event_count` is 1,
  not 2.

### M3 — Trip mode candidate selection

**Why:** First new candidate mode after v0.1's people mode. Trip mode
(date range + optional GPS bounding box) reuses the entire pipeline
(M0 Alembic, M1 calibration, M2 failure surfacing) without needing
new prompt addenda — Stage 1/2 prompts in `curator/prompts.py` are
mode-agnostic, and the addenda system at `curator/people_prompts.py`
is the privacy chokepoint for *people-derived identifiers*, not a
generic mode dispatcher. Trip mode has no such identifiers (date
ranges aren't sensitive), so no LabelMap is needed (D17).

**Files:**
- `backend/app/models/trip.py` *(new)* —
  `TripSpec(start_date, end_date, gps_bbox: tuple[float,float,float,float] | None)`,
  `TripCandidate`, `TripResolveResult`. Mirror the shape of
  `models/people.py`.
- `backend/app/services/trip_resolver.py` *(new)* — pure async
  function `resolve_trip_candidates(immich, spec) → TripResolveResult`.
  Drop reasons:
  - `outside_date_range`
  - `outside_gps_bbox` (only when `gps_bbox` is set)
  - `missing_timestamp` (always — date filter requires a timestamp)
  - `missing_gps_when_required` (only when `gps_bbox` is set)
  Mirror `people_resolver.py`'s table-driven test discipline.
- `backend/app/curator/trip_prompts.py` *(new)* —
  `stage1_trip_addendum(spec)`, `stage2_trip_addendum()`,
  `trip_tech_line(asset)`. Mirror `people_prompts.py` shape but
  **no `LabelMap`** — the privacy invariant for trip mode is
  vacuously true. Document this in the module docstring so future
  contributors don't copy the people-mode pattern blindly.
- `backend/app/routers/trip.py` *(new)* —
  - `POST /api/v1/trip/preview` — returns counts + drop reasons
    without enqueueing.
  - `POST /api/v1/runs/trip` — resolves, persists, enqueues.
  - Mirror the people router; reuse `services/runs.create_run`,
    `services/pipeline`, `services/scheduler` unchanged.
- `backend/app/main.py` *(modify)* — wire the new router.
- `frontend/src/routes/curate/trip/+page.svelte` *(new)* — date
  pickers + optional GPS bbox input (reuse a map widget if one is
  already in scope; otherwise four numeric inputs is acceptable for
  v0.2). Reuses `CandidatePreview.svelte` unchanged.
- `frontend/src/lib/components/TripPicker.svelte` *(new)*,
  `TripScopeControls.svelte` *(new)*. Svelte 5 runes; mirror
  `PersonPicker.svelte` and `ScopeControls.svelte`.
- `frontend/src/lib/api/trip.ts` *(new)* —
  `previewTrip(spec)`, `createTripRun(spec, body)`.
- `frontend/src/routes/+layout.svelte` *(modify)* — nav adds a
  "Curate by trip" link alongside the existing "Curate by people."

**Tests:**
- `tests/test_trip_resolver.py` *(new)* — table-driven over
  date in/out × GPS in/out/missing. Mirror
  `test_people_resolver.py`'s shape.
- `tests/test_trip_prompts.py::test_addenda_no_user_derived_names`
  *(new)* — render addenda for a spec; assert the rendered text
  contains the date range but no user-derived strings beyond what
  the spec contains. Cheap regression guard against a future
  contributor wiring person names into trip prompts.
- `tests/test_trip_router.py` *(new)* — preview returns counts;
  create-run path calls `runs.create_run` and `scheduler.enqueue`.

**Out of scope for v0.2:**
- Narrative path (v0.3).
- Period mode (v0.3).
- Lasso mode (v0.3 — also picks up D4's untimed-asset path).
- CLIP-based partitioner splitting (SPEC §6.1, v0.3).
- Phash near-dup pruning (SPEC §7.3, v0.3+).
- Browser auth (D13 → v0.x).

---

## 4. Cross-cutting concerns surfaced explicitly

| Architectural rule | Surfaced in v0.2 | How it's testable |
|---|---|---|
| **Privacy (PersonLabelMap)** | M3 trip prompts must not introduce a UUID-leakage path; people-mode privacy chokepoint unchanged | Existing pipeline `_assert_no_uuids` invariant still fires. New `test_addenda_no_user_derived_names` asserts trip prompts don't carry user-derived identifiers. |
| **Cost ceiling (mid-run hard stop)** | M1 recalibration must not weaken the runtime check; M2's `cost_ceiling_during_stage2` reason makes the halt path auditable | Existing M3b ceiling tests stay green. New `test_marks_subevents_failed_on_cost_ceiling_halt` asserts the failure reason is set on halted sub-events. |
| **Drop reasons (auditability)** | M2 (explicit `failure_reason` column); M3 (new trip-resolver drop reasons surface in Excluded panel via the same path as people-mode reasons) | M2 tests above; M3 resolver tests assert each drop reason populates a counter. |

---

## 5. Decisions

Decisions to add to `docs/DECISIONS.md` during v0.2:

- **D14 (M0):** Alembic over `metadata.create_all` for all schema
  changes from v0.2 onward. Baseline migration auto-generated from
  the v0.1 SQLModel state and reviewed by hand; runtime startup
  hook switches from `create_all` to `alembic upgrade head` via the
  Alembic Python API.
- **D15 (M1):** Per-call token usage stored in a new `call_usage`
  table, not by extending `PromptLog`. Reason: keeps the
  privacy-disclosure surface (PromptLog) separate from telemetry
  surface (CallUsage). Avoids accidentally surfacing telemetry via
  the §13 disclosure or vice versa.
- **D16 (M2):** `SubEvent.failure_reason` is a free-text column with
  a known vocabulary (`stage2_retry_exhausted`,
  `cost_ceiling_during_stage2`), not a SQL `ENUM` or a separate
  table. Reason: future failure modes (network, schema mismatch,
  etc.) shouldn't require a migration.
- **D17 (M3):** Trip mode does not require a `LabelMap`-style
  privacy layer because no user-derived identifiers (UUIDs, names)
  participate in the prompt. Documented in
  `curator/trip_prompts.py`'s module docstring to prevent a
  copy-paste of the people-mode chokepoint where it isn't needed.

---

## 6. Open questions for the user (non-blocking; defer to PR-time unless flagged)

1. **Should v0.2 also tackle browser auth (D13)?** Currently scoped
   out. The Proxmox-internal deployment makes it low-priority, but
   if anyone wants to expose the curator over Tailscale or
   Cloudflare it becomes blocking. Recommend deferring to v0.x
   unless the deployment model changes during v0.2.

2. **GPS bbox UX in M3.** Four numeric inputs (min/max lat/lon) is
   the trivial implementation; a map widget is more ergonomic but
   adds a frontend dependency. Recommend numeric inputs for v0.2,
   map widget as a v0.3 polish item — single-user homelab app, the
   user can paste lat/lon from any map app.

3. **Cost-breakdown UI in M1.** Currently scoped as a small
   collapsed disclosure under the cost subtitle. Open question
   whether it should be more prominent (e.g., a tab on the run
   page) — recommend disclosure for v0.2, expand if the user finds
   themselves opening it every time.

---

## 7. Verification plan

**Per-milestone:**
- Every milestone leaves the existing 184 tests green.
- Each new module has unit tests in the v0.1 style: synthetic
  fixtures, no live API by default, `live_*` tests gated behind
  env-var + `pytest.mark.skipif`.
- Run after each milestone:
  `cd backend && python -m pytest tests/ -v`. Target counts:
  - After M0: 184 + 2 ≈ 186.
  - After M1: 186 + 4 ≈ 190.
  - After M2: 190 + 3 ≈ 193.
  - After M3: 193 + ~10 (resolver grid + prompts + router) ≈ 203.

**End-to-end (after M3, on the server):**
1. SSH `jsakkos@192.168.1.122`,
   `cd ~/froods/immich-curator`, redeploy via the same docker
   compose flow as v0.1.
2. Run a fresh people-mode curate end-to-end (regression smoke for
   v0.1 functionality after the M0–M2 changes).
3. Verify cost calibration: pre-Generate estimate is now within
   2× of the actual cost displayed at run completion.
4. Run a trip-mode curate against a 1-week window with a GPS bbox
   over a recognizable trip; verify partitioner produces sensible
   sub-events and the assembler produces a coherent album.
5. Inject a forced Stage 2 retry-exhaustion (env-var override?
   pin one sub-event with a synthetic prompt that always returns
   the wrong shape) and verify the review UI shows the failure
   banner without false positives on adjacent sections.

**Calibration verification:**
- After M1, sample 3 real runs (varied N, varied sub-event count).
  For each, compute `estimate_cents_for_run(N, model) /
  Run.cost_cents`. Target: ratio between 0.5 and 2.0 across all
  three. If outside that band, iterate on the constants in a
  follow-up PR.

---

## 8. Critical files (existing — read or extend)

- `C:\Github\immich-curator\CLAUDE.md` — non-negotiable rules.
- `C:\Github\immich-curator\docs\PLAN_v0.1.md` — v0.1 history;
  template for this file's structure.
- `C:\Github\immich-curator\docs\SPEC.md` §15 (open questions) —
  §14 roadmap is stale and superseded by this plan.
- `C:\Github\immich-curator\docs\DECISIONS.md` — D1, D8, D10, D13
  are the deferred items v0.2 picks up; M0–M3 add D14–D17.
- `C:\Github\immich-curator\backend\app\curator\cost.py` — M1's
  calibration target. Pricing constants at lines 46-65; estimator
  heuristic at lines 103-147.
- `C:\Github\immich-curator\backend\app\services\cost_tracker.py`
  — M1's write-site for `CallUsage`.
- `C:\Github\immich-curator\backend\app\models\runs.py` — M0/M1/M2
  all touch this.
- `C:\Github\immich-curator\backend\app\services\db.py` — M0
  rewires `init_db` to Alembic.
- `C:\Github\immich-curator\backend\app\services\pipeline.py` —
  M1 wires stage/sub_event_id into `record_call`; M2 sets
  `failure_reason`.
- `C:\Github\immich-curator\backend\app\services\people_resolver.py`
  — M3's trip_resolver mirrors this shape.
- `C:\Github\immich-curator\backend\app\curator\people_prompts.py`
  — M3's trip_prompts mirrors this shape (minus the LabelMap, per
  D17).
- `C:\Github\immich-curator\backend\tests\test_people_resolver.py`
  — table-driven test style every new module should mirror.
