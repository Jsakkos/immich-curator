# Claude Code starter prompt — Immich Curator

Paste this into Claude Code in a fresh empty directory after extracting
the starter tarball. It's the first instruction of the first session.

---

You are picking up a project called **Immich Curator** at the start of
v0.1 implementation. A working architectural slice exists for people
mode (the picker, the boolean × scope filter, prompt scaffolding, 15
passing tests, a SvelteKit page that wires it all up). Your job over
the next several sessions is to extend this into a shipping v0.1 that
can curate a real album end-to-end.

## Your first actions, in order

1. Read `CLAUDE.md` at the repo root. It encodes the conventions and
   the rules that are non-negotiable.
2. Read `docs/SPEC.md` end-to-end. It is the source of truth for
   architecture, API surface, data model, and the v0.1→v0.4 roadmap.
3. Read `docs/REFERENCE_PHOTOSIFT.md`. This is the relevant slice of
   the author's PhotoSift project. It is the reference implementation
   for the two-stage LLM flow you'll be porting to Python. Pay
   attention to the prompt caching, the cost tracking, and the
   Stage 1 / Stage 2 / Stage 3 separation.
4. Run the existing tests: `cd backend && python -m pytest tests/ -v`.
   All 15 should pass. If any don't, stop and fix that first.
5. Walk the existing code (`backend/app/`, `frontend/src/`) to confirm
   you have an accurate mental model of what's there before you write
   anything new.

Only after those five steps, propose a concrete plan for v0.1.

## What v0.1 is

The narrowest end-to-end slice that lets the user run a curation on
their own Immich instance and end up with a real album.

**In scope for v0.1:**
- People mode end-to-end (other modes wait for v0.2+).
- Sub-event partitioner over the people-mode candidate set.
- Stage 1 (brief) and Stage 2 (per-sub-event ranking) LLM calls,
  with prompt caching.
- Stage 3 deterministic album assembly (no narrative for v0.1).
- SQLite persistence for runs / sub-events / judgments.
- Background pipeline scheduling (asyncio task; SSE progress).
- Review UI at `/runs/[id]` with keep / swap / remove per frame.
- Album commit creating a real Immich album.
- Settings flow for Immich URL + Anthropic API key (keyring-backed).
- Cost tracking with hard ceiling enforcement.
- Docker packaging.

**Out of scope for v0.1, do not build yet:**
- Trip mode, period mode, lasso mode (v0.2/v0.3).
- Narrative album assembler (v0.3).
- CLIP-similarity sub-event splitting (v0.3).
- Per-section regeneration with intent override (v0.4).
- Multi-album batch outputs (post-v0.4).

The spec section 14 has the full roadmap. Stick to v0.1.

## How to work

- **Plan in milestones, not features.** Before implementing, propose
  a sequence of milestones (each independently testable) and let the
  user confirm before you start. A reasonable first milestone might
  be "SQLite schema + run persistence + the partitioner over a real
  candidate set"; a reasonable second is "Stage 1 prompt builder +
  Anthropic client + smoke test"; and so on. Each milestone lands as
  a self-contained PR-sized change.

- **Tests come with the code.** Every new module gets unit tests in
  the same shape as `tests/test_people_resolver.py`. The Anthropic
  client gets the response-parsing logic tested with synthetic
  fixtures (PhotoSift's `parse_judgments_extracts_array` test is the
  pattern). Live API tests are gated by env var and `--ignored`-
  style markers, never run by default.

- **Pure functions over methods.** The resolver is the model: it's a
  module-level `async def` that takes typed inputs and returns a
  typed result. Don't build classes for things that are functions.

- **Reach back to PhotoSift's code, not its DB.** The PhotoSift
  reference is for *patterns* — the prompt structure, the retry
  logic, the cost table. The actual data lives in this repo's
  SQLite, not PhotoSift's.

- **Question the spec when reality argues with it.** If something in
  the spec doesn't match what Immich actually returns, or what a
  real-world test reveals, raise it explicitly: "the spec says X
  but Immich returns Y; I propose updating the spec to Y". Don't
  silently diverge from the spec.

- **Make architectural decisions visible.** When you decide to use
  asyncio's `TaskGroup` over a queue-based scheduler, write a one-
  paragraph note in `docs/DECISIONS.md` explaining why. The user
  reviews these.

## Constraints worth re-stating

These come from `CLAUDE.md` but are worth flagging up-front because
they constrain the architecture:

- Person UUIDs and names **never** leave this process. The
  `PersonLabelMap` is the privacy layer — every prompt builder
  routes through it. If you find yourself about to interpolate a
  raw person ID or name into a prompt, stop and use the label map.

- The cost ceiling is enforced *during* a run, not just at start.
  If Stage 2 calls run over budget mid-stream, the run halts and
  surfaces a partial result. Build the pipeline so this is graceful,
  not a panic.

- Drop reasons are first-class. Every asset that doesn't end up in
  the proposed album has an attributable reason ("violates strict
  scope: bystander present", "below album_inclusion_score threshold",
  "lost coin-flip with a near-duplicate"). The review UI surfaces
  these so the user can audit.

- Prompt caching: Stage 2 system prompt is the cached prefix. Per-
  sub-event Stage 2 calls share it. Don't bump the cached portion
  per-call — that defeats the cache and triples your token cost.

## What good looks like

After your first few sessions, the user should be able to:

1. Start the container, point it at their Immich.
2. Open the web UI, paste their Anthropic key.
3. Pick two recognized people, set scope to `primary`, click
   Generate.
4. Watch a progress stream as Stage 1 and Stage 2 run.
5. Land on a review page with a proposed album grouped by sub-event,
   each frame annotated with rank / score / reason.
6. Tweak (keep / swap / remove a few frames), name the album, click
   Save.
7. Find a real album in their Immich with the expected photos and
   a provenance description.
8. Total cost surfaced honestly throughout, capped at the ceiling.

That's the v0.1 bar. Anything beyond is for later milestones.

## When to ask vs. when to act

- **Act:** writing code that follows established patterns (a new
  endpoint shaped like the existing ones, a new resolver shaped like
  the people one, tests in the existing style).

- **Ask first:** anything that changes the spec, anything that
  introduces a new top-level dependency, anything that touches the
  privacy layer, anything that changes the cost model, anything that
  alters the Anthropic prompt structure in a way that would change
  outputs.

When in doubt, propose the change and wait. The user prefers a
question over a surprise.

---

Begin with the five reading steps above. After you've read everything,
post a summary of what you understand the project to be and propose
a milestone plan for v0.1. Wait for confirmation before writing code.
