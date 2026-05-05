# Architectural decisions

A running log of the load-bearing choices made during v0.1 development. Each
entry captures the decision, the alternatives considered, and the reason — so
a future reader (or a future Claude session) can tell whether the decision is
still load-bearing or whether the constraints have shifted enough to revisit.

Format: one section per decision, dated, with a stable ID (`D1`, `D2`, ...)
referenced from `PLAN_v0.1.md` and elsewhere.

---

## D1 — SQLModel + async SQLAlchemy as the persistence layer

**Date:** 2026-05-04
**Milestone:** M1
**Status:** Decided.

### Decision

The backend persists state via `SQLModel` (Pydantic-flavored ORM models with
`table=True`) on top of SQLAlchemy 2.0's async engine and the `aiosqlite`
driver. Schema lives in `backend/app/models/runs.py` as the single source of
truth. `init_db()` calls `SQLModel.metadata.create_all` once at startup.

### Alternatives considered

- **Raw `aiosqlite` + Pydantic at the boundary.** Lighter, no ORM. Rejected:
  the schema and query patterns are simple enough that the ORM doesn't earn
  much, but having one model class double as the table definition and the
  API response model removes a whole class of row-mapping bugs. Worth the
  SQLAlchemy weight.
- **Hybrid: hand-written SQL migrations + SQLModel for queries only.** More
  disciplined but two sources of truth (the SQL files and the SQLModel
  classes) doubles the chance of drift. With only one initial schema and no
  mid-version migrations, the discipline isn't earning its keep.

### Migration story

Alembic is **deferred to v0.2.** v0.1 has no schema changes after the initial
`metadata.create_all`. When the first non-trivial schema change lands (likely
adding lasso/trip-mode tables), introduce Alembic and back-fill an
`0001_initial` revision from the current models. Until then, fresh installs
create the schema cleanly and existing installs don't need any migration.

### When to revisit

If any of these become true: (a) we need mid-version schema changes, (b) the
schema grows past ~10 tables and queries get more complex, (c) we want to
support Postgres alongside SQLite. (a) triggers Alembic immediately; (b) and
(c) are still consistent with SQLModel.

---

## D2 — Partitioner enforces `MAX_STAGE2_FRAMES_PER_CALL = 30`

**Date:** 2026-05-04
**Milestone:** M1
**Status:** Decided.

### Decision

After the SPEC §6.1 partitioner produces sub-events and applies the >80-asset
time-bisect, a final pass time-bisects any sub-event with >30 assets. The
constant lives in `backend/app/services/partitioner.py` as
`MAX_STAGE2_FRAMES_PER_CALL = 30`. Sub-events land in the database at the
right grain for Stage 2; nothing downstream needs to chunk.

### Why 30

PhotoSift's `api.rs:178` allocates `max_tokens = 220 * cluster_size` for
Stage 2. At 36 frames that's ~7920 tokens, close to typical Sonnet output
caps. 30 leaves headroom for verbose `reason` strings without bumping into
the cap. Calibrate up if Stage 2 calibration shows judgments shorter than
expected.

### Alternatives considered

- **Stage 2 callers chunk sub-events at call time.** Rejected: every call
  site would need to remember; if a future call site forgets, calls silently
  overflow and either truncate or 400. With one chokepoint at the partitioner,
  `judgments.sub_event_id` is unambiguous and the contract is structural.

### Cosmetic implication

Sub-events split by this rule share a `centroid_gps` and a similar time
range but get distinct `ordinal`s. M3a can name them "Lunch (part 1 of 2)"
based on this property; the partitioner doesn't try to be clever.

---

## D4 — Missing-timestamp assets become `judgments` excludes

**Date:** 2026-05-04
**Milestone:** M1
**Status:** Decided.

### Decision

When the partitioner encounters a `CandidateAsset` with `captured_at == None`,
the asset is dropped from temporal partitioning and persisted to the
`judgments` table as a row with `suggested_action='exclude'`,
`reason='missing_timestamp'`, `is_keeper=False`, all scores `NULL`, and
`sub_event_id=None`. M3a's assembler counts it as an exclude; M4's Excluded
panel renders it via the same path as constraint-violators and low-scorers.

### Why

The project rule "drop reasons are first-class" (CLAUDE.md) requires that
every excluded asset have an attributable reason surfaced in the Excluded
panel. The two ways to encode this:

1. New table `excluded_by_partitioner(run_id, asset_id, reason)`.
2. Reuse the existing `judgments` table.

(2) is cleaner: M3a and M4 both read from `judgments` already, the row shape
fits ("you weren't included because reason X"), and there's no new join. The
only cost is that a `judgments` row with all-NULL scores is now valid for
non-Stage-2-judged assets — call this out in the M3a assembler as a
non-issue (assembler already filters by `suggested_action`, not by score).

### Alternatives considered

- **Place untimed assets in a "no-time" sub-event of their own.** Lets Stage 2
  see them, lets the user include them. Rejected for v0.1: complicates the
  partitioner's contract (sub-events have NULL time? then SubEvent.start_time
  has to be Optional, which ripples into M4) and the user can lasso-mode
  these in v0.2 if needed.
- **Fall back to file modification time.** Available from Immich's
  `fileModifiedAt`/`fileCreatedAt`. Rejected: less accurate, easy to be very
  wrong (a re-imported library has all assets with the same modtime), and
  silently mis-buckets assets the user might prefer to see in Excluded.

### When to revisit

When v0.2 lasso mode lands. At that point, untimed assets are first-class in
the picker UI and the partitioner-level drop becomes redundant. Either lift
this exclusion or surface a warning in the picker.

---

## D5 — GPS storage: two REAL columns + `@property centroid_gps`

**Date:** 2026-05-04
**Milestone:** M1
**Status:** Decided.

### Decision

The `sub_events` table stores GPS as two columns, `centroid_lat REAL` and
`centroid_lon REAL` (per SPEC §8). The SQLModel exposes these as a derived
`@property centroid_gps -> tuple[float, float] | None` for domain code that
prefers a tuple. The partitioner returns a domain `SubEventDomain` model
that uses the tuple form; `subevent_domain_to_table` splits at the
persistence boundary.

### Why

SQL filters and indexes are easier on flat columns (e.g., `WHERE centroid_lat
BETWEEN x AND y`); domain code is easier on a tuple (e.g., haversine helper
takes two `tuple[float, float]` arguments). A `@property` keeps the seam
behind one boundary instead of forcing every reader to remember the split.

### Alternatives considered

- **Store as a single `gps_json TEXT` column.** Rejected: opaque to SQL
  filters, indexable only as a TEXT value.
- **Store as a separate `gps` table joined on sub_event_id.** Rejected:
  over-engineered for two floats per row.

### When to revisit

If we add geographic queries (e.g., "all sub-events within 5km of a point"),
consider SQLite's R-Tree extension. The two-column storage is compatible.

---

## D6 — Drop the `anthropic-beta: prompt-caching-2024-07-31` header

**Date:** 2026-05-04
**Milestone:** M2
**Status:** Decided. (Was D-future-2.)

### Decision

The Anthropic client (`backend/app/curator/anthropic_client.py`) does
not send `anthropic-beta: prompt-caching-2024-07-31`. Only standard
headers are sent: `x-api-key`, `anthropic-version: 2023-06-01`, and
`content-type: application/json`.

### Why

Prompt caching went GA in 2026 (per the `claude-api` skill's current
docs). The historical beta header is no longer required and may be
treated as unrecognized by newer endpoints. PhotoSift's reference
(`api.rs:23`) sent it because it predated GA; we're shipping in
mid-2026 and don't need it.

### When to revisit

If Anthropic ever ships a newer prompt-caching variant behind a beta
header (e.g. for cross-region cache, tier-2 TTL, etc.), we'll add it
explicitly when adopting that feature.

---

## D7 — Bump `CURRENT_PROMPT_VERSION` to 2 on day one

**Date:** 2026-05-04
**Milestone:** M2
**Status:** Decided. (Was D-future-3.)

### Decision

`backend/app/curator/prompts.py` exports
`CURRENT_PROMPT_VERSION: int = 2`. Every `Run` and (in M3a) every
`Judgment` row persisted gets this version stamped. PhotoSift's
reference value was 1; we ship at 2 from M2 onward.

### Why

Two changes vs. PhotoSift that the prompt body references by name:

1. Stage 1 tool name changed: `record_shoot_summary` → `record_brief`
   (per SPEC §7.1). The Stage 1 system text says "Always call the
   `record_brief` tool" — different name, different version.
2. Stage 2 rubric carries new fields (`subject_quality`,
   `album_inclusion_score`, `violates_constraint`) and the action enum
   was renamed (`pick`/`keep`/`reject` → `include`/`runner_up`/
   `exclude`). The cached system prefix teaches the model these names;
   Judgments emitted under the old prompt would not satisfy the new
   schema.

Version 2 from the start means the M3a → M4 "rerun (prompts updated)"
CTA only fires when we make a real subsequent change, not as a
phantom signal from the migration.

### When to revisit

Bump to 3 the next time either spine string changes in a way that
would change outputs. Trivial whitespace edits don't count; new fields
or renamed actions do.

---

## D8 — Scheduler: fire-and-forget `asyncio.create_task`

**Date:** 2026-05-04
**Milestone:** M3a
**Status:** Decided. (Was D-future-1.)

### Decision

`backend/app/services/scheduler.py` schedules pipeline runs via plain
`asyncio.create_task(run_pipeline(...))`, with the resulting `Task`
held in a module-level `_in_flight: set[asyncio.Task]` so the FastAPI
lifespan shutdown hook can cancel + await them. Each task removes
itself from the set on completion via a done-callback.

### Why

The deployment target for v0.1 is a single-process FastAPI uvicorn
worker behind a Proxmox-internal port. Single user, single writer,
no fan-out. In that shape:

- `asyncio.TaskGroup` couples task lifetime to whatever creates the
  group. The natural place to create one is the request handler — but
  the pipeline must outlive the request that started it, so
  `TaskGroup` is the wrong shape.
- `anyio.create_memory_object_stream` is a producer/consumer queue
  that buys multi-producer fan-out we don't have, and adds a worker
  loop we'd have to spin up at startup.
- `asyncio.create_task` is one line, gives a `Task` reference for the
  shutdown hook, and behaves predictably under `KeyboardInterrupt` /
  uvicorn's lifespan shutdown.

### Tradeoffs / known limitations

- **No persistence across restarts.** If uvicorn dies mid-run, the
  task is gone. `Run.status` will be left at `running` until the
  shutdown hook flips it to `failed`. v0.1 acceptable; v0.2+ may
  promote to a real worker (RQ, Celery, custom).
- **No backpressure.** The set can grow unbounded if the user fires
  many concurrent runs. v0.1 accepted: single-user, manual triggers.

### Reversibility

The scheduler API (`enqueue_pipeline`, `in_flight_tasks`,
`cancel_all_in_flight`) is the swap point. Switching to a real worker
later only changes the body of `enqueue_pipeline`; route handlers and
the pipeline itself don't change.

---

## D9 — Stage 2 wrong-shape retry policy lives in the pipeline, not the client

**Date:** 2026-05-04
**Milestone:** M3b
**Status:** Decided.

### Decision

When Stage 2 returns a `judgments` array whose length doesn't match
the frame count, the retry-once-then-skip policy lives in
`backend/app/services/pipeline.py::_one_stage2`, not in
`backend/app/curator/anthropic_client.py`. The client gets a single
small addition: an optional `extra_user_text: str = ""` keyword
parameter on `run_stage2_subevent` that's appended to the user
message; the cached system block stays byte-identical, so the cache
hit on the retry call is preserved.

### Why

`AnthropicCuratorClient` is transport-only — HTTP, headers, 429/5xx
retry, base64 encoding. The wrong-shape check (`len(judgments) ==
len(thumb_paths)`) is enforcing **our** schema on top of Anthropic's,
and the recovery ("append a stricter reminder to the user message")
is domain policy. Putting both in the pipeline keeps the layering
clean: the client doesn't know what a "sub-event" is, and the
pipeline doesn't know what a 429 is.

The `extra_user_text` parameter is the minimum surface change needed
to make the retry possible — it doesn't add a method or an alternate
code path; it just lets the caller append text without touching the
cached prefix.

### Reversibility

If a future Anthropic SDK feature lands ("strict tool output enforced
server-side"), the retry block in `_one_stage2` can be deleted with
no client change.

---

## D10 — A failed sub-event has zero `judgments` rows; M4 detects via "len == 0"

**Date:** 2026-05-04
**Milestone:** M3b
**Status:** Decided.

### Decision

When a Stage 2 sub-event fails (both the initial call and the retry
return wrong-length), the pipeline persists **zero** `judgments` rows
for that sub-event and emits a `STAGE2_PROGRESS` event with
`failed_sub_event_id` set. M4 detects the failure by counting
judgments per sub-event — zero means "Section ranking unavailable;
review manually."

### Why

Three options were considered:

1. **Add a `sub_events.stage2_failed` boolean column.** Rejected
   because it requires a schema change. Alembic is deferred to v0.2
   (D1), so the only safe time to add columns is via fresh
   `metadata.create_all` — no path for existing databases.
2. **Insert per-asset placeholder Judgment rows with
   `reason='stage2_shape_mismatch'`.** Rejected because it duplicates
   D4's missing-timestamp pattern unhelpfully — D4's rows are
   "this asset doesn't get a chance" (the asset itself was the
   problem); a Stage 2 shape-mismatch is "this *sub-event* didn't
   get a chance" (the sub-event is the problem). Encoding sub-event
   failure as N per-asset rows feels like a category error.
3. **Zero rows; M4 detects via len().** This is what we shipped. The
   pipeline's `STAGE2_PROGRESS` event with `failed_sub_event_id`
   gives a live SSE consumer the same signal in real time.

The conflation of "Stage 2 was never called for this sub-event"
(cost ceiling halted us first) with "Stage 2 was called twice and
both failed" is acceptable — both cases render in M4 as "no ranking
yet, review manually."

### When to revisit

If we ever want to distinguish ceiling-halt sub-events from
shape-failure sub-events at render time. Most likely path: surface
the `failed_sub_event_id` events in a `runs.failed_sub_event_ids`
JSON column added in v0.2 alongside the first Alembic migration.

---

## D11 — Mid-Stage-2 ceiling check is per-call, before the request fires

**Date:** 2026-05-04
**Milestone:** M3b
**Status:** Decided.

### Decision

`pipeline._one_stage2` calls `cost_tracker.check_ceiling` immediately
before each Stage 2 request, projecting cost as
`(progress_state["total"] - progress_state["completed"]) *
stage2_estimate_cents(model)`. If the projection plus current cost
exceeds the run's `cost_ceiling_cents`, the function raises
`CostCeilingExceeded`; the pipeline's outer `except CostCeilingExceeded`
flips the run to `failed` and exits. Sub-events whose Stage 2 calls
already completed retain their persisted judgments.

### Why

Three placements were considered:

1. **Before each call** (chosen). Catches the ceiling violation
   *before* incurring its cost. With `STAGE2_CONCURRENCY = 2`, two
   concurrent calls might both pass the same check and both pay,
   which means worst-case overshoot is one Stage 2 call's cost
   (~2-15¢ depending on model) — negligible against the $2.00 default
   ceiling.
2. **After each call.** Worse: the call already happened and was
   paid for. The check would only stop the *next* one, which is
   strictly less protective than (1).
3. **Once after Stage 1, projecting full Stage 2 fan-out.** This is
   the post-Stage-1 check, which we **also** do (it's call site #1).
   But it's not enough on its own — Stage 2 cost varies per call
   based on actual `Usage`, and a single coarse projection at Stage 1
   completion can be wrong by a factor that the per-call check
   catches as it accumulates real costs.

So we use both (1) and (3) — belt and suspenders.

### Reversibility

If we ever drop `STAGE2_CONCURRENCY` to 1 (sequential Stage 2 calls),
the worst-case overshoot collapses to zero. The check site doesn't
change.

---

## D12 — Config service: keyring read-with-env-fallback; writes only to keyring

**Date:** 2026-05-05
**Milestone:** M5a
**Status:** Decided.

### Decision

`backend/app/services/config.py` reads keyring first; on
`keyring.errors.NoKeyringError` (typical headless Docker — no dbus,
no Secret Service) falls through to the matching env var
(`ANTHROPIC_API_KEY`, `IMMICH_API_KEY`, `IMMICH_URL`). Writes always
target keyring; in headless deploys the call raises `NoKeyringError`,
which the router translates into HTTP 503 with the message
"This deployment has no OS keyring; set credentials via the .env
file and restart the container."

The previous `@lru_cache` decorators are removed: credentials are now
mutable at runtime via `POST /config/anthropic` and
`POST /config/immich`, and a per-process cache would force a restart
for the new value to land. Keyring lookups are fast enough to absorb
per-request.

### Why

The homelab convention (`~/froods/` monorepo with `encrypt_envs.sh`
/ `decrypt_envs.sh`) is to commit encrypted `.env` files and decrypt
at deploy time. Local dev (Windows Credential Manager, Linux
libsecret) gets the convenience of UI write-through. Headless Docker
gets read-only-from-env behaviour — explicit, visible, not silently
broken.

### Alternatives considered

- **Encrypted-file fallback** (`keyrings.alt` plaintext or password-
  protected file). Rejected: plaintext is a regression on the keyring
  read; password-protected requires user input on every container
  start, which is operationally painful for a single-container
  homelab.
- **Database-backed credential store** (SQLite row, encrypted at
  rest). Rejected for v0.1 — it's a new failure surface for very
  little win in the homelab deployment shape; revisit if v0.x grows
  multi-tenant or per-user requirements.
- **Cache invalidation on the `lru_cache`**. Rejected: keyring
  lookups are cheap, and the invalidation logic is a footgun
  (forgetting to invalidate after a write would silently serve stale
  credentials until restart).

### When to revisit

If we ever need to support a deployment shape with persistent UI
writes but no OS keyring (e.g. a public-internet-exposed multi-user
build). At that point, a SQLite credential store with passphrase-
based encryption becomes the right tradeoff.

---

## D13 — Defer session-cookie auth to v0.x

**Date:** 2026-05-05
**Milestone:** M5
**Status:** Decided.

### Decision

v0.1 ships without browser-side authentication. SPEC §9's
argon2id + cookie design lands in v0.x (likely v0.2 once
lasso/trip modes are in). The deployment target is a Proxmox-
internal port behind Traefik on the homelab — no public exposure.

This decision affects the curator-to-browser hop only. The
curator-to-Anthropic and curator-to-Immich hops keep their
keyring-backed API keys (D12), and the thumbnail proxy at
`backend/app/routers/assets.py` continues to inject the Immich
`x-api-key` header server-side so the browser never sees that key.

### Why

Adding auth on top of an in-flight v0.1 doubles the M5 review
surface — argon2id hashing + session middleware + login route +
auth-aware first-run gate + cookie security policy — and pushes
the ship date for marginal security gain in the homelab
deployment shape. The single-user-behind-Traefik-internal-only
shape has near-zero attack surface; the cost of *not* deferring
is high.

### When to revisit

Before exposing the curator behind a public hostname, or before
v0.2's mode expansion broadens the attack surface (lasso mode
would let a spoofed request enumerate arbitrary photo IDs).

---

## Open decisions

(none — D-future-1, D-future-2, D-future-3 all resolved.)
