# PhotoSift curator reference

This document accompanies the Immich Curator project as a pattern
reference. The PhotoSift project (separate repo, Rust + Tauri desktop
app) implements a similar two-stage LLM curator for DSLR photography
shoots. The patterns transfer directly; the language doesn't.

The full PhotoSift `curator/` module is at the end of this document.
Before you port anything, read these sections to understand what's
worth carrying over and what's worth changing.

## What to carry over

### 1. Two-stage flow with prompt caching

PhotoSift's `api.rs` shows the pattern:

- **Stage 1** runs once per shoot. Builds a `ShootSummary` from a
  stratified thumbnail sample. No caching — single call.
- **Stage 2** runs once per cluster. The Stage 1 summary is inlined
  into the Stage 2 *system prompt*, and the system block is marked
  `cache_control: ephemeral`. Subsequent Stage 2 calls in the same
  run reuse that cached prefix.

In Immich Curator the topology is the same; the names change:

| PhotoSift | Immich Curator |
|---|---|
| Shoot | Candidate set |
| Cluster (phash) | Sub-event |
| ShootSummary | CuratorBrief |
| Per-cluster judgment | Per-sub-event ranking |

Port `api.rs` directly to Python (httpx + pydantic). Keep the
`SystemBlock { cache_control: Some(ephemeral) }` shape — that is
the cache invocation, and getting it wrong silently disables
caching while still working.

### 2. Tool-use as the contract

PhotoSift never lets the LLM respond with prose. It declares a
`record_judgments` tool (and `record_shoot_summary` in Stage 1) and
forces tool use via `tool_choice: { type: "tool", name: ... }`. The
JSON schema is the contract; parsing failures are deterministic.

Carry this. The schema for Stage 2 is in `judgments_tool_schema()` —
extend it with `subject_quality`, `album_inclusion_score`, and
`violates_constraint` per the spec, but keep the shape.

### 3. Retry policy

`send_with_retries` in `api.rs`:
- Retries on 429 and 5xx.
- Exponential backoff: 1s, 4s, 16s.
- Honors `retry-after` header when present.
- Does NOT retry 401 (auth errors are user-actionable).

Port verbatim. Three attempts is enough; more wastes cost ceiling
on calls that will fail anyway.

### 4. Cost table as integer micro-USD

`cost.rs` stores prices as "micro-USD per million tokens" so all
arithmetic is integer and there's no float drift over thousands
of API calls. The estimate-cents-for-N-photos function is a coarse
linear heuristic that gets refined empirically.

Port the structure but **re-verify pricing against the current
Anthropic pricing page** at the time of porting. Pricing changes;
the numbers in `cost.rs` are Jan 2026 and may be stale by the time
this work happens.

### 5. PROMPT_VERSION discipline

Every judgment row carries the `prompt_version` it was generated
under. When you bump prompts in a way that would change outputs,
bump the version. The UI uses this to surface "rerun with updated
prompts" affordances.

This costs nothing to implement up-front and is expensive to
retrofit. Do it from day one.

### 6. Test patterns

`api.rs` tests show the pattern:

- `parse_judgments_extracts_array` — synthetic API response, parser
  produces expected typed output.
- `parse_judgments_errors_when_no_tool_use` — synthetic API response
  without tool use, parser errors.
- `live_test_connection` — gated by `CURATOR_TEST_KEY` env var and
  `#[ignore]`, only runs when explicitly requested.

Same shape in Python: synthetic dict fixtures, mocked httpx,
real-API tests gated by env var and `pytest.mark.skipif`.

## What NOT to carry over

### 1. The shoot model

PhotoSift assumes a coherent shoot — one photographer, one session,
phash clusters of near-duplicates. Immich's reality is messier: a
"candidate set" can span weeks across multiple events, and the
unit of clustering is the *sub-event* (time + GPS gaps), not the
phash cluster.

Don't try to phash-cluster across an Immich candidate set as the
primary partition. Use the sub-event partitioner. Phash clustering
*within* a sub-event for true near-duplicates is fine, and matches
PhotoSift's behavior.

### 2. SuggestedFlag → suggested_action

PhotoSift uses `pick / keep / reject` to mirror Lightroom-style
flag actions. Immich Curator uses `include / runner_up / exclude`
because the user's terminal action is "is this in my album or not"
and there's no equivalent of Lightroom's three-way flag system.

The semantic mapping is:
- `pick` ≈ `include`
- `keep` ≈ `runner_up`
- `reject` ≈ `exclude`

But the meanings diverge enough that the rename is worth it.

### 3. Local face detection

PhotoSift has its own face-detection pipeline (SCRFD) feeding
Stage 2 with sharpness / face_count / eyes_open / smile_score.
Immich Curator does NOT re-run face detection — it consumes
Immich's existing face data via the API. The tech-line builder
in `app/curator/people_prompts.py::people_tech_line` is the
people-mode counterpart to PhotoSift's `tech_line`.

If a signal you want isn't in Immich's API (e.g. eyes-open per
detected face), either skip it or compute it client-side from the
thumbnail at Stage 2 input time. Don't add a parallel face-
detection pipeline.

### 4. The `Settings::curator_model` UI

PhotoSift's Settings page is desktop-native (Tauri). Replace with
a web settings page. Same fields (Anthropic key, model selection,
cost ceiling per run) but rendered in SvelteKit.

## How to port

Suggested order, smallest-blast-radius first:

1. **`types.py`** — port `CuratorJudgment`, `ShootSummary` (rename
   to `CuratorBrief`), `Usage`, response shapes. Pydantic, not
   serde.
2. **`cost.py`** — port the price table and the cost functions.
   Re-verify prices.
3. **`api.py`** — port the Anthropic client. Keep the cache_control
   shape exactly. Use httpx async. Test with synthetic responses
   first; live-test gated.
4. **`prompts.py`** — port the prompt builders. The people-mode
   addenda already exist in `app/curator/people_prompts.py`; this
   is the generic Stage 1/Stage 2 system prompt that the addendum
   appends to.
5. **`worker.py`** — the run pipeline. PhotoSift's `worker.rs`
   is the closest reference but the orchestration model is
   different (Tauri command vs. asyncio task) — adapt liberally.

## Reference: PhotoSift curator/ files

What follows is the complete PhotoSift curator module, included
verbatim for reference. Read it but do not port literally — the
Immich Curator domain is different enough that direct translation
will produce awkward Python.

### types.rs

[Full content of types.rs included in handoff bundle]

### api.rs

[Full content of api.rs included in handoff bundle]

### cost.rs

[Full content of cost.rs included in handoff bundle]

### prompts.rs

[Full content of prompts.rs included in handoff bundle]

### mod.rs

[Full content of mod.rs included in handoff bundle]

(The full files are bundled alongside this document at
`docs/photosift_reference/`.)
