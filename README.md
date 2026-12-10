# EditLedger

**Atomic, validated, rollback-safe file edits for AI coding agents.**

Coding agents (like the ones that build apps on Emergent) change code by sending edits such as
"find this text, replace it with that". In practice those edits go wrong in a few predictable ways:

| Failure mode | What usually happens | What EditLedger does |
|---|---|---|
| Search text has drifted whitespace or lost its indentation | Edit fails, agent burns a turn retrying | Recovers it with a whitespace / re-indent tier and re-indents the replacement |
| Search text was remembered slightly wrong | Edit fails, or a naive fuzzy match edits the wrong place | Fuzzy-matches multi-line blocks only when one region is clearly best; reports what the file actually contained |
| Anchor appears several times | First occurrence silently edited | Refuses with `AMBIGUOUS_MATCH` and candidate line numbers |
| Edit breaks the file's syntax | Broken file lands; later steps fail far from the cause | Python / JSON / TOML parse gate blocks the commit, returns line + snippet |
| A multi-edit step fails halfway | Workspace left half-edited | Whole transaction is all-or-nothing |
| Two agents edit the same workspace | Last writer silently wins (lost update) | Optimistic concurrency: untouched regions auto-rebase; overwrites of changed files conflict |
| Agent retries after a timeout | Same change applied twice | `Idempotency-Key` replays the original result |
| User wants to undo | Manual reconstruction | Every commit is an immutable checkpoint; rollback is itself a checkpoint |

Every request, committed or rejected, is recorded, so an agent's whole trajectory can be inspected
and measured (commit rate, recovered edits, blocked commits, lost updates prevented, latency).

## Try it

- **Live demo (no sign-in, no setup):** the static build runs the same Python engine in the browser
  via Pyodide (CPython compiled to WebAssembly) with an in-memory SQLite database.
- **Locally with the real server:**

```bash
cd backend
pip install -r requirements-dev.txt
uvicorn editledger.api:create_app --factory --reload   # http://localhost:8000, API docs at /docs
pytest                                                 # 66 tests
```

Click **Try the demo**: a scripted builder agent and tester agent make ten transactions against a
small FastAPI + React todo app. The script is fixed; everything else (matching, rebasing, gates,
storage, metrics) is the real engine.

## API

All write calls need the workspace token returned when the workspace is created
(`Authorization: Bearer <token>`).

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/workspaces` | Create a workspace from `{name, files: {path: content}}` → `{workspace, token}` |
| POST | `/api/demo` | Create a demo workspace and replay the two-agent scenario |
| POST | `/api/workspaces/{id}/transactions` | Submit an edit transaction (optional `Idempotency-Key` header) |
| POST | `/api/workspaces/{id}/rollback` | Restore checkpoint `{target_seq}` as a new checkpoint |
| GET | `/api/workspaces/{id}` | Workspace summary and head |
| GET | `/api/workspaces/{id}/checkpoints` | Checkpoint history |
| GET | `/api/workspaces/{id}/transactions` | Transaction reports, newest first |
| GET | `/api/workspaces/{id}/files?seq=` | File manifest at a checkpoint |
| GET | `/api/workspaces/{id}/file?path=&seq=` | File content at a checkpoint |
| GET | `/api/workspaces/{id}/diff?from_seq=&to_seq=` | Unified diffs between checkpoints |
| GET | `/api/workspaces/{id}/metrics` | Aggregates computed from recorded rows |

Transaction request:

```json
{
  "agent_id": "builder-agent",
  "base_seq": 3,
  "message": "Sort todos by priority",
  "match_policy": "fuzzy",
  "dry_run": false,
  "edits": [
    {"op": "replace", "path": "backend/server.py", "search": "return todos", "replace": "return sorted(todos)"},
    {"op": "create", "path": "backend/tests/test_api.py", "content": "..."},
    {"op": "write", "path": "README.md", "content": "..."},
    {"op": "delete", "path": "old.py"}
  ]
}
```

Responses: `201` committed, `200` dry run or idempotent replay, `422` rejected, `409` conflict.
Rejections carry a structured report (`error.code`, candidate lines, closest match, syntax snippet)
so the agent can correct itself.

## Architecture

```
frontend/            vanilla JS (ES modules) dashboard; HTTP or in-browser transport
backend/editledger/
  api.py             FastAPI routes, auth header, body-size + rate limits, request logging
  bridge.py          same API surface for the in-browser (Pyodide) build
  engine.py          service layer: optimistic commit protocol, idempotency, rollback, metrics
  planner.py         pure: applies a transaction in memory, rebase/conflict rules, gates
  matcher.py         tiered search/replace matching (exact → whitespace → reindent → fuzzy)
  validators.py      syntax gates (Python ast, JSON, TOML; JS/CSS delimiter warnings)
  store.py           SQLite connections, migrations, content-addressed blobs, manifests
  schemas.py         request validation and limits (framework-free so it runs in the browser too)
  paths.py           path normalisation and traversal protection
  migrations/        versioned SQL schema
scripts/build_demo.py  builds the single-file live demo (dist/demo.html)
```

Commit protocol: read head and touched files → plan in memory (no lock) → `BEGIN IMMEDIATE`,
re-check head, write blobs + checkpoint + manifest, compare-and-swap `head_seq`. If head moved,
re-plan; after three lost races the final attempt plans inside the write lock so no writer starves.

## Deploy

- **Docker:** `docker build -t editledger . && docker run -p 8000:8000 -v editledger-data:/data editledger`
- **Render:** New → Blueprint → this repo (`render.yaml`). The free plan has no persistent disk, so
  attach one and point `EDITLEDGER_DB` at it for durable data.
- **Static live demo:** `python scripts/build_demo.py` → host `dist/demo.html` anywhere.

Configuration is via environment variables; see `.env.example`.

## Limits and known gaps

See `docs/PROBLEM_DESCRIPTION.md` → Limitations. In short: SQLite (single node), JS/TS only get a
non-blocking delimiter check, auth is per-workspace bearer tokens (no user accounts), the in-process
rate limiter is per instance, and the in-browser demo resets on reload.
