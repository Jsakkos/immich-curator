# Dev workflow

Operational notes for working on Immich Curator. Code editing happens on Windows; live Immich + Docker testing happens on the homelab server.

## Layout

- **Local (Windows):** `C:\Github\immich-curator\`. Used for code editing, unit tests with mocks, and frontend dev.
- **Server (Linux, jsakkos@192.168.1.122):** `~/froods/immich-curator/`. Used for Docker packaging and live Immich + Anthropic integration tests. Sits as a peer to `~/froods/immich/` in the homelab docker-compose monorepo.

## Backend tests on Windows

```bash
cd C:/Github/immich-curator/backend
python -m pytest tests/ -v
```

First-time deps: `python -m pip install --user pydantic httpx fastapi pytest pytest-asyncio` (M1 will replace this with `pyproject.toml`).

## Sync local → server

This box doesn't have rsync (only Git Bash MSYS2 with ssh + tar). Use a tar pipe:

```bash
cd C:/Github/immich-curator
tar --exclude='.git' \
    --exclude='__pycache__' \
    --exclude='node_modules' \
    --exclude='.venv' \
    --exclude='.pytest_cache' \
    --exclude='.svelte-kit' \
    -cz . | \
    ssh jsakkos@192.168.1.122 "cd ~/froods/immich-curator && tar -xz"
```

This is destructive in the sense that it overwrites server-side files with the local copy without deleting server-side extras. If a clean replacement is required, prefix with `ssh jsakkos@192.168.1.122 "rm -rf ~/froods/immich-curator/{backend,frontend,docs}"` first.

If rsync becomes available locally (`choco install rsync` or installing via Git for Windows' optional installer), prefer:

```bash
rsync -avz --delete \
  --exclude='.git/' --exclude='__pycache__/' --exclude='node_modules/' \
  --exclude='.venv/' --exclude='.pytest_cache/' --exclude='.svelte-kit/' \
  C:/Github/immich-curator/ jsakkos@192.168.1.122:~/froods/immich-curator/
```

## SSH

Key auth is configured for `jsakkos@192.168.1.122` (no password prompt). Host is `pve-docker` (Ubuntu Linux on Proxmox). The homelab is a single git-tracked monorepo at `~/froods/`; immich-curator is a peer service.

## Running on the server

Docker work, live Anthropic + Immich smoke tests, and the M5 end-to-end run all happen on the server. M5 will add `Dockerfile` + `docker-compose.yml` following `~/froods/`'s existing conventions (Traefik labels, env-encryption pattern via `encrypt_envs.sh` / `decrypt_envs.sh`). Read `~/froods/CLAUDE.md` before writing M5 infra code.

## Schema changes (Alembic)

Schema is managed by Alembic from v0.2 onward (D14). The SQLModel
classes in `backend/app/models/runs.py` are the source of truth;
Alembic migrations land alongside model changes in the same commit.

**Rule:** any PR that modifies `backend/app/models/runs.py` must
include a migration in `backend/alembic/versions/`. The
`tests/test_alembic.py::test_baseline_matches_current_schema` test
fails otherwise.

**Generating a migration:**

```bash
cd C:/Github/immich-curator/backend
# Point Alembic at a scratch DB so it can introspect the *current*
# schema vs. the new SQLModel state. The TEMP path is fine — the file
# is just a comparison target, not the real DB.
CURATOR_DB_PATH="$TEMP/curator-autogen.db" \
  python -m alembic revision --autogenerate -m "add_call_usage_table"
```

Review the generated file in `backend/alembic/versions/<rev>_<slug>.py`
by hand — autogenerate is good but not perfect (see e.g. the SQLModel
`AutoString` import that `backend/alembic/script.py.mako` injects
manually because autogenerate doesn't know to add it).

**Applying migrations:**

The runtime app calls `alembic upgrade head` automatically on startup
(`backend/app/services/db.py::init_db`). To apply manually against a
specific DB:

```bash
cd C:/Github/immich-curator/backend
CURATOR_DB_PATH=/path/to/curator.db python -m alembic upgrade head
# or
python -m alembic upgrade head -x url=sqlite:///path/to/curator.db
```

**Downgrade:** `python -m alembic downgrade -1` (one step) or
`python -m alembic downgrade base` (everything).
