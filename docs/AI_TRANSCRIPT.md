# AI development transcript: EditLedger

An honest record of how this project was built. The whole build was done in one AI-assisted
session with Claude (Anthropic) as an autonomous coding agent, on 10 December 2026. Times are
India Standard Time (IST), taken from the session's own messages, file modification times and
server logs. Nothing here describes work that did not happen in that session.

**Total elapsed time:** about 14:38 – 15:10 IST for the build, tests, demo and documents.

## How the work was directed

The candidate gave the AI one brief (the assignment instructions). Its key requirements were:

- Research Emergent, choose the single most relevant project independently, and build it end to end.
- Test and deploy it, then prepare every submission deliverable.
- No fabricated test results, no invented timeline, no claimed-but-unfinished features.

The AI made the technical decisions itself, as the brief asked, and reported limitations rather than hiding them.

## Chronological log

### 14:38 – 14:42 · Research and project selection

- Read Emergent's public pages: emergent.sh, the help-centre "What is Emergent" page, the
  "AI agent builder for developers" page and Emergent's job postings. The YC intern posting itself
  failed to load, so other Emergent postings on YC and Greenhouse were used.
- Signals found:
  - Agents write code, set up databases and APIs, and publish apps; users review, give feedback, and agents change the app.
  - The Staff Engineer (Backend) posting emphasises reliability engineering, runtime execution environments, verification and correctness, and new approaches to validation, debugging and fault tolerance.
  - The Infrastructure posting mentions trajectory tracking for agent workloads.
  - The developers page lists action traces/logs and merge approval gates.
- Directions considered internally:
  1. Sandboxed code-execution service.
  2. Agent action guardrail / policy engine.
  3. Generated-app contract verifier.
  4. Agent trajectory / trace viewer.
  5. Transactional file-edit engine with checkpoints.
- **Decision: the transactional file-edit engine (EditLedger).** Every app Emergent builds is produced by agent file edits, and those edits fail in specific, testable ways. The idea also absorbs the best parts of the other options: validation gates from (2) and (3), trajectory recording from (4).

### 14:42 – 14:49 · Core engine

Written in this order:

| Module | What it does |
| --- | --- |
| `errors.py`, `paths.py` | Error types, path normalisation and traversal protection |
| `matcher.py` | Tiered search/replace: exact → whitespace → reindent → fuzzy, with ambiguity refusal |
| `validators.py` | Python `ast`, JSON, TOML gates; JS/CSS delimiter warnings |
| `diffing.py` | Unified diffs and line statistics |
| `migrations/001_init.sql`, `store.py` | Schema with CHECK/UNIQUE/FK constraints; WAL; `BEGIN IMMEDIATE` writes |
| `schemas.py` | Framework-free request validation, so the engine can also run in the browser |
| `planner.py` | Pure transaction planning with rebase and conflict rules |
| `engine.py` | Optimistic commit protocol, idempotency, rollback, metrics |
| `demo.py` | A scripted two-agent scenario |

The first run of the demo scenario produced the intended outcomes, with metrics computed from stored rows:

- 6 committed, 3 rejected, 1 conflict.
- One edit each recovered by the reindent tier and by the fuzzy tier.
- One auto-rebased edit.

### 14:48 – 14:50 · HTTP API and first bug found

- `api.py` (FastAPI): routes, bearer-token auth, body-size middleware, per-client create rate limit, request-id logging, consistent error shape. `bridge.py` mirrors the API for the in-browser build.
- **Bug found in a smoke test.** A one-line search for `def list_todoz():` was fuzzy-matched onto `def list_todos():`, a different identifier, with similarity 0.94. Only the syntax gate stopped the bad edit.
  - **Fix:** fuzzy matching now applies only to blocks of 3+ non-blank lines. Short searches return NO_MATCH with a "closest match" hint.

### 14:50 – 14:53 · Frontend

- `index.html`, `styles.css`, and the `transport.js`, `api.js`, `views.js` and `main.js` modules.
- Two transports: HTTP to FastAPI, or the same Python package loaded into the browser with Pyodide.
- Views:
  - Ledger of every transaction and checkpoint.
  - Detail view with per-edit strategy, confidence, rebase flag and what the file really contained.
  - Error callouts with candidate lines, closest match, or the syntax-error snippet.
  - Diffs and a file browser at any checkpoint.
  - An "edit playground" with presets for each failure mode, plus a curl equivalent.
  - Two-step rollback confirmation, because browser `confirm()` is unavailable in the hosting frame.
- Headless Chromium screenshots found two UI bugs, both fixed:
  - The `hidden` workspace still showed on the landing screen, because CSS `display: grid` overrode the `hidden` attribute.
  - The loaded hero used only half the width.

### 14:53 – 14:56 · Static live demo build

- `scripts/build_demo.py` bundles the JS with esbuild and embeds the Python package into one HTML file.
- **Blocker:** the sandbox's network allowlist blocks `cdn.jsdelivr.net`, where Pyodide and its `sqlite3` package live. The AI did not route around the allowlist. Instead it verified in layers:
  1. Pyodide 0.29.5 core (from the npm registry, which is allowed) ran the pure engine modules under Node on Python 3.13 / emscripten. The reindent match and the syntax gate both behaved correctly.
  2. Playwright drove the built page with a stand-in for the Pyodide loader that forwarded bridge calls to the real `editledger.bridge` module. This confirmed the boot sequence (13 files written, `sqlite3` requested, bridge imported), the full UI flow including rollback, and no console errors at 1280 px and 390 px.
- A mobile issue was found (edits table squeezed into narrow columns) and fixed with a scroll container.

### 14:55 – 15:00 · Tests, and two more bugs found

- Wrote 62 tests: matcher, validation/paths, engine integration, two multi-threaded concurrency tests, and HTTP API.
- First run: 60 passed, 2 failed.
  - **A test bug.** The concurrency test's agent 0 changed `0` to `0*100 = 0`, a no-op that the engine correctly rejected as `NO_CHANGES`. Fixed the test.
  - **An engine weakness.** The search said `item.amount`; two different blocks scored 0.94 (`cost`) and 0.89 (`price`). The engine picked one because the gap beat the 0.04 margin. **Fix:** if a rival region also clears the threshold, the best match must reach 0.95, otherwise `AMBIGUOUS_MATCH`.
- **Design improvement while testing.** Pure optimistic retry can starve a writer under contention. After three lost races, the final attempt now plans inside the write lock.
- Added bridge tests (64 total). The concurrency tests passed 20 of 20 repeated runs; coverage was 92–94%.

### 14:59 – 15:01 · Performance bug found by benchmarking

- The benchmark was a 4,200-line file with a drifted block at line 2,401. The fuzzy scan hit its 250 ms budget before reaching it and reported a *wrong* closest region at line 241.
- Also identified: a truncated scan could accept a match while an unscanned rival existed.
- Fixes:
  1. An incomplete scan never applies a fuzzy edit.
  2. A sliding-window character-multiset bound, the same bound as `difflib.quick_ratio()`, maintained in O(line length) per step.
  3. Best-first branch and bound: evaluate windows by descending bound and stop when no remaining bound can matter. The pruning is exact.
- Result: found in about 80 ms. The ambiguous pathological case resolves in about 85 ms.
- Added a regression test and a property test that the bound never underestimates the true ratio: **66 tests pass, 94% coverage.**

### 15:00 – 15:05 · Deployment

- Published the single-file live demo as a Claude artifact.
- Added `Dockerfile`, `render.yaml`, `.env.example`, `.gitignore`, `.dockerignore` and pinned `requirements.txt`.
- Production rehearsal: a clean virtualenv with only the pinned requirements, the exact container start command, then real curl calls. Results:
  - health OK; demo created with the expected metrics;
  - 401 without a token; 201 committed; 200 on idempotent replay;
  - static frontend and `/docs` served.
- Docker is installed but no daemon runs in the sandbox, so the image itself was not built.

### 15:05 – 15:10 · Documents

- Problem Description doc (with an architecture diagram), this transcript, interview preparation notes and the README.
- While writing the doc, the AI checked its per-file test counts against `pytest --collect-only` and corrected three numbers before finalising.

## Representative prompts and instructions

- The original brief (summarised above), including: "Prioritize direct relevance to the company's engineering work over visual complexity or feature count", "Include a technically interesting component that demonstrates real problem-solving rather than simply calling an LLM API", and "Do not fabricate test results."
- The AI's own working rules, from its reasoning at decision points:
  - "A wrong edit is worse than a rejected one."
  - "Every number on the dashboard must come from stored rows."
  - "Label the demo as a scripted replay."

## What was verified vs. not verified

| Verified in the session | Not verified in the session |
| --- | --- |
| 66 automated tests; concurrency tests 20× | The Docker image build (no daemon) |
| Production start command from pinned requirements | Pyodide loading from the CDN inside a real browser (CDN blocked in sandbox) |
| UI flows in headless Chromium, desktop and mobile | A hosted server deployment (needs the candidate's Render/Fly account) |
| Engine modules on Pyodide's Python 3.13 WASM build | Behaviour with a real LLM agent in the loop |
