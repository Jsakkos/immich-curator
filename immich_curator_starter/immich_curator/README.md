# Immich Curator

A sidecar service for self-hosted Immich. Pick a candidate set of photos
(a trip, a date range, a manual selection, or one or more recognized
people), and the service uses the Anthropic Messages API to propose a
curated album. Review, tweak, commit; the album lands in Immich.

**Status:** v0.1 in development. People mode is the lead use case.
Other candidate modes follow.

## Quick links

- [`CLAUDE.md`](./CLAUDE.md) — repo guide read at every Claude Code
  session. Conventions, architectural rules, things-to-never-do.
- [`docs/SPEC.md`](./docs/SPEC.md) — full tech spec. Architecture, data
  model, API surface, roadmap.
- [`docs/REFERENCE_PHOTOSIFT.md`](./docs/REFERENCE_PHOTOSIFT.md) —
  pattern reference from the sibling DSLR project.

## Project structure

```
backend/                      Python / FastAPI
  app/
    models/people.py          Pydantic types for people mode
    services/
      immich.py               Immich API client
      people_resolver.py      Boolean × scope candidate filter
      config.py               Credential lookup (stub — keyring TBD)
    routers/
      people.py               Picker / preview / run endpoints
    curator/
      people_prompts.py       Stage 1/2 addenda + tech-line builder
  tests/                      15 tests, all passing
frontend/                     SvelteKit (Svelte 5 runes)
  src/
    lib/
      api/                    TS types + fetch client
      components/             PersonPicker, ScopeControls, CandidatePreview
    routes/curate/people/     The page that wires it all up
docs/
  SPEC.md                     Full tech spec
  REFERENCE_PHOTOSIFT.md      Pattern reference
  photosift_reference/        Verbatim PhotoSift curator module
```

## Running the existing tests

```bash
cd backend
pip install pydantic httpx fastapi pytest pytest-asyncio
python -m pytest tests/ -v
```

Expect 15 passing tests.

## Building v0.1

Open the project in Claude Code with `CLAUDE_CODE_PROMPT.md` as the
first message. Claude Code will read the spec, walk the existing code,
and propose a milestone plan before writing anything.
