# Immich Curator — Technical Specification

**Status:** Draft v0.1
**Owner:** Jonathan
**Sibling project:** PhotoSift (DSLR-side curator)
**Last updated:** 2026-05-04

---

## 1. Summary

A sidecar service that sits next to a self-hosted Immich instance and uses
the Anthropic Messages API to propose curated albums from the user's photo
library. The user picks a candidate set (a trip, a date range, a free-form
selection, or a person/people), optionally adds intent text, reviews
Claude's proposed album, and commits it back to Immich as a real album.

Architecturally a sibling to PhotoSift's `curator/` module: same two-stage
LLM flow, prompt caching, cost tracking, but adapted for a server-side
multi-modal selection UI rather than a desktop culling app.

---

## 2. Goals and non-goals

### Goals

- Read-only integration with Immich via its public REST API. No direct DB
  access, no plugin, no fork.
- Four candidate-selection modes:
  1. **Trip** — auto-detected by time + GPS gaps, user-confirmable.
  2. **Period** — week, month, year, arbitrary date range.
  3. **Lasso** — manual multi-select grid with metadata filters.
  4. **People** — one or more recognized people, with strict / inclusive /
     primary-subject scoping, and AND / OR / together logic.
- Optional free-form intent text per run ("focus on shots with people
  near the ocean").
- Sub-event partitioning of the candidate set so Claude judges within
  coherent contexts.
- Two-stage LLM flow (brief → per-sub-event ranking) with the brief
  cached as the system-prompt prefix.
- Review UI with per-frame keep / swap / remove and per-section
  regenerate.
- Album commit creates a real Immich album with a provenance note.
- Local cost tracking per run, surfaced before commit.

### Non-goals

- Modifying or deleting any Immich asset. The sidecar is additive only.
- Re-running face recognition, smart search, or CLIP embeddings. We
  consume Immich's existing ML output.
- Multi-user / multi-tenant. Single-user self-hosted assumption — same as
  Immich itself.
- Live sync with Immich. We pull on demand per run.
- Mobile-native client. Web UI is responsive but desktop-first.

---

## 3. System architecture

### 3.1 Components

- **Backend**: FastAPI + APScheduler, Python 3.12, single process, async.
- **Frontend**: SvelteKit, served as static files by FastAPI in
  production.
- **Storage**: SQLite via SQLModel. WAL mode. One file:
  `~/.local/share/immich-curator/curator.db` (configurable).
- **Thumbnail cache**: local filesystem, GC'd after each run completes.
  Default `~/.cache/immich-curator/`.
- **Secrets**: Anthropic API key + Immich API key in OS keyring (same
  pattern as PhotoSift); fallback to `.env` for headless deploys.
- **Deployment**: single Docker container on Proxmox alongside Immich.
  Talks to Immich over the docker network.

### 3.2 External dependencies

- Immich REST API (target: v1.110+; pin via API version probe at
  startup).
- Anthropic Messages API (`https://api.anthropic.com/v1/messages`).
  Same client surface as PhotoSift's `curator/api.rs`, ported to Python.

### 3.3 High-level data flow

```
User picks mode + filters
  ↓
Backend queries Immich for candidate asset IDs + metadata
  ↓
Sub-event partitioner segments the candidate set
  ↓
Stage 1 (LLM): brief covering the whole set
  ↓
Stage 2 (LLM, fan-out): per-sub-event ranking, brief in cached prefix
  ↓
Stage 3 (deterministic, or LLM if narrative requested): assemble
  ↓
Review UI surfaces proposed album
  ↓
User tweaks → commit → POST /api/albums to Immich
```

---

## 4. Candidate selection modes

### 4.1 Common interface

All four modes resolve to a single internal representation:

```python
class CandidateSpec(BaseModel):
    mode: Literal["trip", "period", "lasso", "people"]
    # Resolved asset IDs after applying the mode-specific filters.
    asset_ids: list[str]
    # Mode-specific filter parameters, persisted for re-runs.
    params: dict
    # User-supplied intent text. Optional.
    intent: str | None = None
    # Whether to ask Stage 3 for a narrative album.
    narrative: bool = False
```

### 4.2 Trip mode

Heuristics:
- Group all assets in a date range by *gaps*. A new trip starts after
  any gap > 36h with the centroid > 50km from the user's home location.
- "Home location" is computed once at startup as the median GPS of all
  assets in the past 90 days within the most-populated 5km cell. Cached.
- Trip ends when there's a 36h+ gap or the centroid returns to home.
- Detected trips are surfaced as suggestions; the user confirms or
  adjusts.

UI: timeline scrubber with detected trip blocks highlighted, click to
select, drag handles to extend bounds.

### 4.3 Period mode

UI: date-range picker with quick presets (this week, last week, this
month, last month, year-to-date, last year, custom).

### 4.4 Lasso mode

UI: paginated grid backed by Immich `/api/search/metadata`. Filters:
date range, location bounding box (drawn on a map), person tags,
existing-album membership, favorited status. Multi-select with
shift-click ranges. Selection persists across pagination.

### 4.5 People mode

This is the focus of v0.2 and gets its own section below.

---

## 5. People mode

### 5.1 Person picker

Backend calls `GET /api/people` to list every recognized person.
The picker shows each person as a card: cover face thumbnail
(`/api/people/{id}/thumbnail`), name (or "Unnamed person 12" if Immich
has no label), asset count.

The picker supports:
- Multi-select via click.
- Search by name.
- Sort by count, recency, or alphabetical.
- Hide unnamed people toggle (default off — many users have hundreds of
  unnamed clusters).

### 5.2 Boolean logic

When two or more people are selected, the user picks how they combine:

| Mode | Semantics | Use case |
|---|---|---|
| `and_together` | All selected people in the same frame | "Photos of John and Mary together" — couple/duo album (default for ≥ 2 people) |
| `and_anywhere` | Each selected person appears in the album, but not necessarily in the same frame | "Album of the kids" — siblings often shot separately |
| `or_any` | Any selected person appears | "Family album" — broadly inclusive |

Implementation: each maps to a different Immich query strategy.
`and_together` filters frames to those whose `people` array contains all
selected IDs. `and_anywhere` collects the union of per-person frames and
deduplicates. `or_any` is the same union but without the post-filter
that Stage 2 applies to enforce per-person presence.

### 5.3 Scope: strict / inclusive / primary

A second selector controls whether *other* people are allowed:

| Scope | Semantics |
|---|---|
| `strict` | Frame contains only the selected people. Any other recognized face → reject. |
| `inclusive` | Frame contains the selected people; other recognized faces are fine. (Default.) |
| `primary` | Frame contains the selected people, and they are *primary subjects* — their face area exceeds a threshold and they're not visibly out of focus. |

`strict` and `primary` are enforced as hard constraints during Stage 2,
not just by pre-filtering. Stage 2 sees the rule and never picks a
violator, regardless of how good the shot otherwise is.

### 5.4 Primary-subject signal

For `primary` scope, each candidate frame is annotated server-side with:

```python
class PersonPresence(BaseModel):
    person_id: str
    bbox_area_ratio: float  # face_area / (asset_width * asset_height)
    is_primary: bool        # bbox_area_ratio >= PRIMARY_THRESHOLD (default 0.05)
    # Future: in-focus probability, face landmark sharpness.
```

Computed from `GET /api/assets/{id}` which includes `people` with their
bounding boxes. No image processing; pure metadata math.

`PRIMARY_THRESHOLD` is tunable per run. 5% face-area is roughly a
half-body / portrait shot at typical aspect ratios. Reasonable bounds:
0.02 (loose, includes group shots where the person is recognisable) to
0.12 (tight, only true portraits).

For frames flagged `is_primary: false` under `primary` scope, the frame
is dropped *before* Stage 2 — saves API spend and avoids confusing
Claude. The drop count is surfaced in the UI as "12 frames excluded:
target not a primary subject."

### 5.5 Per-person quality signals

When a frame has the target person, derive these and pass them into the
Stage 2 tech-context line:

- `target_face_count` — how many of the selected people are present.
- `target_face_area_ratio` — sum of selected-person face areas / asset
  area.
- `target_eyes_open` — count of selected people whose face has
  `isResolved` and Immich's eyes-open hint (when available; else null).
- `bystander_face_count` — number of *other* recognized people in the
  frame.

These let Stage 2 weigh "good shot of the target" separately from "good
shot overall." In particular, a frame where the bystander is sharp and
the target is blurred should be a reject, which the LLM gets right when
told the target's face-area-ratio explicitly.

### 5.6 Time scoping inside people mode

The people picker exposes the same date-range controls as period mode
underneath. Defaults to "all time," but a banner suggests reasonable
windows when the candidate set exceeds 1500 assets:

> 3,247 candidates across 6 years. Consider narrowing: [Last year]
> [Last 6 months] [Custom range]

Above 5,000 candidates the run is gated behind an explicit confirm with
cost estimate, since the prompt cache won't fully amortize across that
many sub-events.

### 5.7 People mode candidate query

```python
async def resolve_people_candidates(
    person_ids: list[str],
    boolean: Literal["and_together", "and_anywhere", "or_any"],
    scope: Literal["strict", "inclusive", "primary"],
    date_range: tuple[date, date] | None,
) -> list[CandidateAsset]:
    # 1. Fetch per-person asset lists from Immich.
    per_person = {
        pid: await immich.list_assets_for_person(pid, date_range)
        for pid in person_ids
    }
    # 2. Apply boolean.
    if boolean == "and_together":
        candidates = set.intersection(*(set(a.id for a in v)
                                        for v in per_person.values()))
    elif boolean == "and_anywhere":
        candidates = set.union(*(set(a.id for a in v)
                                 for v in per_person.values()))
        # The album-assembler later enforces per-person coverage.
    else:  # or_any
        candidates = set.union(*(set(a.id for a in v)
                                 for v in per_person.values()))
    # 3. Hydrate full assets so we have bounding boxes for scope check.
    assets = await immich.get_assets(candidates)
    # 4. Apply scope.
    if scope == "strict":
        assets = [a for a in assets
                  if {p.person_id for p in a.people} <= set(person_ids)]
    elif scope == "primary":
        assets = [a for a in assets
                  if any(p.person_id in person_ids and p.is_primary
                         for p in a.people)]
    return assets
```

### 5.8 People-mode UI summary

Single panel, top-down:

1. Person multi-select grid with face thumbnails.
2. Boolean radio (visible only when ≥ 2 selected).
3. Scope radio (always visible; defaults to `inclusive`).
4. Date range (collapsed by default; expand to set).
5. Live preview: candidate count + thumbnail strip of 12 random hits,
   updating as the user toggles options. Shows the cost estimate.
6. Intent text box.
7. Narrative checkbox.
8. **Generate** button.

The live preview is the killer UX feature — toggling `strict` should
visibly drop the count from 312 to 47, with the dropped frames briefly
fading out so the user understands what changed.

---

## 6. Sub-event partitioner

The partitioner takes a `CandidateSpec` and emits a list of `SubEvent`s.
Identical for all four candidate modes — the partition logic doesn't
care whether the candidate set came from a trip, a person, or a lasso.

### 6.1 Algorithm

```
sort assets by capture time
for each consecutive pair (a, b):
    gap_minutes = (b.time - a.time) / 60
    gps_distance_m = haversine(a.gps, b.gps) if both have gps else None
    is_break = (
        gap_minutes > 90
        or (gap_minutes > 30 and gps_distance_m and gps_distance_m > 500)
        or (b.date != a.date and gap_minutes > 6 * 60)
    )
    if is_break: start new sub-event
post-process:
    merge any sub-event with < 3 assets into its temporal neighbor
    if any sub-event has > 80 assets, recursively split by phash
      cluster centroids until all chunks ≤ 80
```

CLIP-similarity-based splitting is deferred to v0.3 — the simpler
time/GPS rules cover the 90% case and don't require fetching embeddings.

### 6.2 Sub-event metadata

```python
class SubEvent(BaseModel):
    id: int
    asset_ids: list[str]
    start_time: datetime
    end_time: datetime
    centroid_gps: tuple[float, float] | None
    asset_count: int
    # Filled by Stage 1 / Stage 2:
    title: str | None = None       # e.g. "Acropolis morning"
    summary: str | None = None
```

### 6.3 People-mode tweak

In people mode, sub-events with zero target-person frames after scope
filtering are dropped silently. The user shouldn't see "Hotel breakfast
- 0 photos of Mom" in the review UI.

---

## 7. AI curator (LLM stages)

Direct adaptation of PhotoSift's `curator/api.rs` and `curator/prompts.rs`,
ported to Python with the same structural decisions.

### 7.1 Stage 1: the brief

Inputs:
- Stratified thumbnail sample from the candidate set (≤ 24 thumbs,
  spread across sub-events, sized 250px).
- Structured metadata: candidate count, sub-event count, date span,
  GPS centroids, mode-specific context (e.g. for people mode: "Target
  subjects: Person A, Person B. Scope: primary.").
- User intent text, if any.

Output (`record_brief` tool):

```json
{
  "set_type": "people_album_with_partner",
  "subjects": ["Person A", "Person B"],
  "narrative_arc": "Photos of A and B across 2024, mostly outdoor activities.",
  "dominant_style": "warm natural light, candid",
  "explicit_constraints": [
    "Both target subjects must appear in every selected frame",
    "Prefer shots where both are interacting with each other",
    "Deemphasize: solo shots of either subject"
  ],
  "deemphasize": ["group shots where targets are background"],
  "target_album_size": 35,
  "watch_for": ["closed eyes on target subjects", "motion blur on faces"]
}
```

The `explicit_constraints` field is the one that translates user intent
into hard rules for Stage 2. People-mode scope and boolean choices are
also injected here so Stage 2 sees them as constraints rather than
config.

**Privacy:** target person IDs are mapped to "Person A", "Person B" etc.
before the prompt is built. The mapping table lives in memory only for
the duration of the run.

### 7.2 Stage 2: per-sub-event ranking

One call per sub-event. The brief is the cached system-prompt prefix
(`cache_control: ephemeral`), reused across every Stage 2 call in the
run — exactly the pattern from PhotoSift.

Per-frame technical-context line, extended for people mode:

```
[asset_id] sharpness=8/10 faces=2 eyes_open=3/4 smile=0.71
target_present=true target_face_area=0.08 bystanders=0
```

Output (`record_judgments` tool, one entry per asset):

```json
{
  "asset_id": "uuid-here",
  "composition": 7,
  "aesthetic": 6,
  "subject_quality": 8,
  "album_inclusion_score": 8,
  "is_keeper": true,
  "violates_constraint": null,
  "suggested_action": "include",
  "section_hint": "Acropolis morning",
  "reason": "Both subjects centered, natural light on faces, eyes open."
}
```

Two new fields vs. PhotoSift:
- `subject_quality` (0–10) — how well the *target* is rendered. In
  people mode this is "is the person well-shot." In other modes it
  collapses into composition.
- `album_inclusion_score` (0–10) — fitness for *this album given intent
  and constraints*, distinct from `is_keeper` which is "good photo
  standalone."
- `violates_constraint` — non-null string if a hard constraint is
  violated (e.g. "scope=strict but bystander present"). Stage 3 drops
  these regardless of score.

`suggested_action` ∈ {`include`, `runner_up`, `exclude`} replaces the
PhotoSift `pick / keep / reject` triad; semantics map cleanly.

### 7.3 Stage 3: assemble

Default deterministic Python:
1. Drop all `suggested_action == "exclude"` and any non-null
   `violates_constraint`.
2. Group `include` candidates by sub-event.
3. Allocate the target album size (from the brief) proportionally to
   sub-event richness, with floor=1 and ceiling=10 per sub-event.
4. Within each sub-event, take top-N by `album_inclusion_score`.
5. Add `runner_up` overflow if any sub-event came in under its
   allocation.
6. Final pass: drop near-duplicates across sub-events (rare but
   possible) by phash distance.

If the user requested a narrative album, replace step 4–5 with one
extra LLM call: send all `include` + `runner_up` candidates' metadata
(and tiny thumbnails) and ask for an *ordered* album with section
headers. This is the only place a third LLM call happens; it's gated
behind the narrative checkbox.

### 7.4 Cost estimation

Same `cost.rs` table, ported to Python. Pre-run estimate:

```
estimate_cents = (
    1                                  # Stage 1
    + ceil(candidate_count / 60)       # Stage 2 (≈ 1 call per sub-event)
    + (1 if narrative else 0)          # Stage 3
) * approx_cents_per_call(model)
```

Calibrate `approx_cents_per_call` empirically per model. Initial values
(Sonnet 4.6, Jan 2026): Stage 1 ≈ 4¢, Stage 2 ≈ 2¢ (cache hit), Stage 3
narrative ≈ 8¢. Verify pricing against the Anthropic pricing page at
release.

The estimate must surface in the UI before the user clicks Generate,
and a cost ceiling is enforced — runs > $1.00 are gated behind explicit
confirmation.

---

## 8. Data model

```sql
-- Each curation attempt.
CREATE TABLE runs (
  id INTEGER PRIMARY KEY,
  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  mode TEXT NOT NULL,                 -- trip|period|lasso|people
  spec_json TEXT NOT NULL,            -- full CandidateSpec
  intent TEXT,
  narrative INTEGER NOT NULL DEFAULT 0,
  model TEXT NOT NULL,
  prompt_version INTEGER NOT NULL,
  status TEXT NOT NULL,               -- pending|running|complete|failed|committed
  cost_cents INTEGER NOT NULL DEFAULT 0,
  error TEXT,
  immich_album_id TEXT                -- set after commit
);

-- Sub-events derived from the candidate set.
CREATE TABLE sub_events (
  id INTEGER PRIMARY KEY,
  run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  ordinal INTEGER NOT NULL,
  start_time TIMESTAMP NOT NULL,
  end_time TIMESTAMP NOT NULL,
  centroid_lat REAL,
  centroid_lon REAL,
  title TEXT,
  summary TEXT,
  asset_count INTEGER NOT NULL
);

-- Per-asset-per-run judgment.
CREATE TABLE judgments (
  id INTEGER PRIMARY KEY,
  run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  sub_event_id INTEGER REFERENCES sub_events(id) ON DELETE SET NULL,
  asset_id TEXT NOT NULL,             -- Immich UUID
  composition INTEGER,
  aesthetic INTEGER,
  subject_quality INTEGER,
  album_inclusion_score INTEGER,
  is_keeper INTEGER NOT NULL,
  violates_constraint TEXT,
  suggested_action TEXT NOT NULL,     -- include|runner_up|exclude
  reason TEXT,
  user_override TEXT,                 -- include|exclude on user edit
  UNIQUE (run_id, asset_id)
);

-- People mode: per-asset-per-target presence cache.
CREATE TABLE person_presence (
  run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  asset_id TEXT NOT NULL,
  person_id TEXT NOT NULL,
  bbox_area_ratio REAL NOT NULL,
  is_primary INTEGER NOT NULL,
  PRIMARY KEY (run_id, asset_id, person_id)
);
```

The `runs` table is the audit trail; deleting a run cascades and
removes all derived data.

---

## 9. Backend API surface

All routes prefixed `/api/v1/`. JSON in/out. Authentication: session
cookie set on first launch by the user choosing a local password
(stored as argon2id hash). No user accounts, just a single shared
password.

### Configuration
- `GET  /config` — Immich URL, model, presence/absence of API keys.
- `POST /config/anthropic` — store key in keyring.
- `POST /config/immich` — store key + URL.
- `POST /config/test` — round-trip both APIs.

### People
- `GET  /people` — paginated list with face thumbs.
- `GET  /people/{id}/sample` — 12 random sample assets for the picker.

### Candidate selection
- `POST /candidates/trip/detect` — body: `{date_range, min_distance_km}`
  → list of detected trips with bounds and a sample.
- `POST /candidates/resolve` — body: full `CandidateSpec` minus
  `asset_ids` → returns resolved asset count + sample, plus partition
  preview (sub-event count and sizes).

### Runs
- `POST /runs` — body: full `CandidateSpec` → kicks off the run async,
  returns `run_id`.
- `GET  /runs/{id}` — status, costs, brief, sub-events with judgments.
- `GET  /runs/{id}/stream` — SSE for live progress
  (`stage1_started → stage2_progress(n/N) → done|failed`).
- `PATCH /runs/{id}/judgments/{asset_id}` — user override.
- `POST /runs/{id}/regenerate-section` — body: `{sub_event_id,
  intent_override?}` → re-runs Stage 2 on one sub-event.
- `POST /runs/{id}/commit` — body: `{album_name, description?}` →
  creates the Immich album, returns its ID.
- `DELETE /runs/{id}` — cascade delete, leaves Immich album alone.

### Albums (read-only mirror)
- `GET /immich/albums?for_run={run_id}` — convenience proxy.

---

## 10. Review UI

Single page after a run completes. Vertical scroll, three regions:

### 10.1 Header

- Album title (editable, default proposed by Stage 1).
- Subtitle: "n photos across m sections. Cost: $0.27."
- People-mode adds: "Targets: Person A, Person B. Scope: primary."
- Action bar: [Save to Immich] [Re-generate everything] [Discard].

### 10.2 Sections

One per sub-event, in temporal order. Each section has:
- Title (Stage 1 / Stage 2 generated; editable inline).
- Brief one-line description.
- Photo grid: included frames in rank order.
- Each frame card shows: thumbnail, rank within section, scores (small
  pills: composition, aesthetic, subject), one-sentence reason.
- Per-frame menu: [Keep] [Swap with next runner-up] [Remove] [See all
  candidates from this cluster].
- Per-section action: [Regenerate this section] (opens dialog with
  optional intent override).

### 10.3 Excluded panel (collapsed)

Three collapsed sub-panels:
- Runners-up (in case the user wants to swap something in).
- Constraint violators ("12 frames excluded: bystander present").
- Low scorers ("48 frames excluded: low quality").

This is what builds trust — the user can verify the curator isn't
hiding something they wanted.

### 10.4 People-mode-specific affordances

- Each frame card shows a small chip per target person:
  ✓ A · ✓ B (both present, primary)
  · A · ✓ B (A absent or bystander only, B primary)
- Hover the frame to see all detected face boxes overlaid, target faces
  outlined in green, bystanders in gray. Useful for sanity-checking
  scope decisions.

---

## 11. Prompt design

### 11.1 Stage 1 system prompt (people mode addendum)

When `mode == "people"`, append to the standard Stage 1 system block:

```
This is a PEOPLE ALBUM. The user wants an album centered on specific
target subjects. You will be told who the targets are by neutral label
(Person A, Person B). Apply these rules in your brief:

- The brief must include a constraint that every selected frame
  contains the target subject(s) per the boolean rule below.
- If scope is "strict": every selected frame must contain ONLY the
  target subjects among recognized people.
- If scope is "primary": the target must be a primary subject —
  meaningful frame area, in focus, recognisable face. Background
  appearances do not count.
- If scope is "inclusive": other people are fine.
- Boolean "and_together": all targets in the same frame.
- Boolean "and_anywhere": each target represented in the album, not
  necessarily together.
- Boolean "or_any": any target may appear.

Your `explicit_constraints` array MUST contain a constraint enforcing
the scope and boolean rules.
```

### 11.2 Stage 2 system prompt addendum (people mode)

```
PEOPLE-MODE GUIDANCE (per frame):
- The technical line for each frame includes target_present (bool),
  target_face_area_ratio (0..1), and bystanders (count).
- If a frame violates the brief's scope or boolean constraint, set
  `violates_constraint` to a short reason and `suggested_action` to
  "exclude". Do this regardless of how strong the photo is otherwise.
- subject_quality should reflect how well the TARGET is rendered:
  sharpness on the target's face, target's eyes open, target's
  expression. A pin-sharp bystander with a blurred target is low
  subject_quality.
- album_inclusion_score weighs subject_quality at ~50%, composition at
  ~25%, aesthetic at ~25% for people albums (vs. roughly equal in
  other modes).
```

### 11.3 Privacy preservation

Person IDs and names are never sent. The mapping is built per-run:

```python
# Built once per run, lives in memory.
person_label_map = {pid: f"Person {chr(65+i)}"
                    for i, pid in enumerate(target_person_ids)}
```

Bystanders are referred to as "bystander 1", "bystander 2" etc., or
simply summed as a count when individual identity doesn't matter.

---

## 12. Failure modes and fallbacks

| Failure | Behavior |
|---|---|
| Anthropic API down / 5xx | Retry 3× with exponential backoff (1, 4, 16s). Then fail the run with status `failed` and surface the error. The run record persists; user can retry. |
| Anthropic 401 | Mark config invalid, prompt user to re-enter key. No retry. |
| Immich down | All operations fail loudly. No data written. Health check polls `/api/server-info/ping` every 30s. |
| Stage 2 returns wrong-size judgments array | Validate on parse; if mismatched, retry the call once with a stricter reminder; on second failure mark that sub-event as failed and continue. The UI shows it as "Section ranking unavailable; review manually." |
| Cost ceiling exceeded mid-run | Hard-stop at $2.00 per run regardless of estimate. User can override at run-creation time only. |
| User commits twice | Idempotency: commit endpoint checks `runs.immich_album_id`; second attempt updates the existing album rather than creating a duplicate. |
| Immich asset deleted between candidate resolution and commit | Skip silently; surface "n assets no longer available" in the commit summary. |
| Person IDs change between picker and run | Re-validate at run start; if any selected person no longer exists in Immich, fail with a clear message before any LLM spend. |

---

## 13. Security and privacy

- API keys live in OS keyring (Linux: Secret Service via
  `keyring`/libsecret; fallback to encrypted file with passphrase for
  headless installs).
- Outbound network is restricted to `api.anthropic.com` and the
  configured Immich host. Optional egress allowlist enforced via
  Docker network policy.
- The sidecar never sees Immich JWTs — uses its own scoped API key.
- Thumbnails sent to Anthropic are 1440px (Stage 2) or 250px (Stage 1).
  The user is told this in the privacy disclosure on first run.
- No user-identifiable text (names, person IDs, file paths) is sent in
  prompts. EXIF GPS is sent only at sub-event-centroid granularity, not
  per-frame.
- A "what gets sent to Anthropic" page in settings lists the exact
  payload shape and lets the user inspect the most recent prompt.

---

## 14. Roll-out plan

### v0.1 — Foundations (4–6 weeks)
- FastAPI scaffold, SQLite schema, Immich client, keyring wiring.
- Period and lasso candidate modes only.
- Sub-event partitioner (time + GPS rules).
- Stage 1 + Stage 2 with PhotoSift's prompt structure ported to Python.
- Stage 3 deterministic assembler.
- Review UI with keep/swap/remove and commit.

### v0.2 — People mode (2–3 weeks)
- Person picker, boolean + scope selectors, presence cache.
- Stage 1/2 prompt addenda for people mode.
- People-mode UI affordances (presence chips, bbox overlay).

### v0.3 — Trip mode + narrative (2 weeks)
- Trip auto-detection.
- Stage 3 narrative path (LLM-ordered album).
- CLIP-similarity sub-event splitting for ambiguous cases.

### v0.4 — Polish
- Live preview on filter changes.
- Cost ceiling UX, settings page, prompt-inspector.
- Re-run-section flow.

---

## 15. Open questions

1. **Default model.** Sonnet 4.6 for everything, or Sonnet for Stage 2 +
   Haiku for Stage 1 to save cost? Stage 1 is short and structural —
   Haiku should handle it. Worth A/B-testing once v0.1 is up.
2. **Re-curation on Immich changes.** If the user adds 50 photos to the
   trip after curating, do we offer to re-run? Probably yes, gated
   behind a "delta detected" notification.
3. **Person merging.** Immich's people clustering produces duplicates
   (same person, two clusters). v0.2 or v0.3: detect "the user picked
   the same person under two IDs" and merge silently?
4. **Multi-album outputs.** "Make me one album per trip in 2024" — out
   of scope for v0.x but a natural extension. Treat each detected trip
   as a separate run, batch-commit at the end.
5. **Person consent indicator.** Should there be a "do not auto-curate
   this person" flag stored locally (e.g. for ex-partners)? Low effort
   to add, useful for some users.

---
