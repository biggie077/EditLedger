# Interview preparation: EditLedger

Short, honest answers you can give in your own words. Each one points at the code that backs it.

## Product and relevance

**Q: In one sentence, what is EditLedger?**
A transactional edit engine for AI coding agents: every batch of edits is matched safely,
validated and committed all-or-nothing as an immutable checkpoint, or rejected with a report the
agent can act on.

**Q: Why is this relevant to Emergent rather than a generic project?**
Every app Emergent builds is the result of agent file edits. When those edits misfire, the agent
burns turns, corrupts files, or overwrites another agent's work. Emergent's backend postings ask
for verification, correctness, fault tolerance and trajectory tracking; EditLedger is a small,
concrete version of exactly that layer.

**Q: Why didn't you add an LLM?**
The problem is in the system that applies LLM output, not in the model. The demo agents are
scripted so results are reproducible, and the API is what a real agent would call. Wiring in a
model is easy, but it would have added cost and nondeterminism without exercising anything new.

## Matching (`matcher.py`)

**Q: Walk me through the matching tiers.**
1. Exact substring, after normalising line endings to the file's.
2. Whitespace: compare lines with trailing whitespace stripped.
3. Reindent: compare stripped lines, require a consistent indentation offset, and re-indent the
   replacement by that offset.
4. Fuzzy: `difflib` similarity over windows of n−1, n and n+1 lines, accepted at ≥ 0.88.

Every tier refuses if more than one location fits.

**Q: How do you stop fuzzy matching from editing the wrong place?**
Four rules:

- Fuzzy matching only applies to searches of 3+ non-blank lines. A one-line near-miss is usually
  a different identifier; my own smoke test fuzzy-matched `list_todoz` onto `list_todos`.
- If a rival region also clears the threshold, the best must lead by 0.04 and reach 0.95.
- Fuzzy matching is disabled on files another writer changed.
- An incomplete scan never applies.

**Q: How is the fuzzy search bounded?**
For every window I keep a sliding character multiset and compute an upper bound on
`SequenceMatcher.ratio()`. That is the same bound as `quick_ratio()`, but O(line length) per
step instead of O(window). I sort windows by bound and evaluate them best-first. I stop when the
next bound is below max(floor, min(best, threshold)). Because it is a true upper bound, no window
that could be the answer or a rival is skipped. A wall-clock budget (250 ms) caps pathological
inputs. Before this change, a 4,200-line file timed out and reported the wrong region; after it,
the search takes about 80 ms. There is a property test asserting the bound is never below the
real ratio.

## Concurrency and storage (`engine.py`, `store.py`, `planner.py`)

**Q: Two agents submit at the same time. What happens?**
1. Each reads head and plans in memory, with no lock.
2. Each commit opens `BEGIN IMMEDIATE`, which serialises writers, and re-checks `head_seq`.
3. The loser sees that head moved and re-plans against the new head.
4. After three lost races, the final attempt plans inside the lock, so nobody starves.

The head update is also a compare-and-swap (`UPDATE … WHERE head_seq = ?`). The test runs 12
threads from the same base: all 12 commit, sequence numbers 1–12 with no gaps, and no edit lost.

**Q: How do you decide between rebase and conflict?**
A file is *stale* if its hash differs between the agent's base checkpoint and head.

- A search/replace on a stale file is applied if the search text is still found in head. That
  region is untouched, so the edit is auto-rebased (fuzzy matching is not allowed here).
- If the search text exists in base but not in head, it is `STALE_REGION`.
- A whole-file write or delete on a stale file is always `STALE_FILE`, because it would discard
  the other writer's work: a classic lost update.

**Q: Why SQLite? How would this run at Emergent's scale?**
SQLite gives real ACID transactions with zero operations work, and the same code runs in the
browser. At scale I'd move to Postgres:

- `SELECT … FOR UPDATE` on the workspace row, or keep optimistic CAS on `head_seq`.
- Blobs in object storage, keyed by SHA-256.
- Redis for rate limits.

Workspaces are independent, so the system shards naturally by workspace id.

**Q: Explain the schema.**
- `blobs` are content-addressed, so identical content is stored once.
- `checkpoints` are immutable.
- `checkpoint_files` is a full manifest per checkpoint, copied from the parent with one
  `INSERT … SELECT`, then patched.
- `transactions` records every request, including rejections.
- `edit_results` makes analytics simple `GROUP BY` queries.

Constraints enforce invariants: committed ⇔ `result_seq IS NOT NULL`, `parent_seq < seq`,
enumerated statuses, and a unique `(workspace_id, idempotency_key)`.

**Q: How does rollback work?**
Rollback never rewrites history. It creates a new checkpoint whose manifest equals the target's
and reuses existing blobs. Because it is a checkpoint, it can itself be rolled back.

**Q: How does idempotency work?**
The request body is hashed. A repeated `Idempotency-Key` with the same hash returns the stored
report. A different body with the same key is rejected. The key is also checked *inside* the write
transaction, so two concurrent retries cannot both commit. It is backed by the unique constraint.

## Validation and security

**Q: Doesn't validating Python run untrusted code?**
No. It uses `ast.parse`, which parses only. A test proves a file that would write to disk when
executed does not.

**Q: Why block only new breakage?**
If a file was already invalid, an agent mid-way through fixing it should not be blocked. In that
case the issue is reported as a warning.

**Q: What security measures are there?**
- Path normalisation rejects absolute paths, `..`, backslashes, NUL bytes and odd characters.
- Per-workspace bearer tokens are stored as SHA-256 and compared with `hmac.compare_digest`.
- Limits: request body size, file size, edits per transaction, files and bytes per workspace.
- Create endpoints are rate-limited.
- `X-Forwarded-For` is trusted only when configured.
- The frontend escapes every API value before rendering.

## Testing

**Q: How do you know it works?**
- 66 tests and 94% coverage, covering unit, integration, HTTP and concurrency.
- The concurrency tests were run 20 times.
- A production start-up rehearsal from pinned requirements.
- Headless-browser UI checks.
- Running the engine on Pyodide's WebAssembly Python.

Testing caught real bugs: fuzzy matching of single-line identifiers, guessing between two
plausible regions, and a budget-truncated scan reporting the wrong region.

## Limitations (be upfront)

- JS/TS only gets a delimiter check, as a warning; the next step is tree-sitter.
- Syntax gates don't check behaviour; the next step is optional test-run gates in a sandbox.
- The rate limiter is per process, and storage is single-node SQLite.
- The live demo resets on reload.
- The Docker image wasn't built in my environment (no daemon); its start command was verified.

## What I'd build next at Emergent

1. Semantic anchors: edit `function X` through the parser instead of by text.
2. Three-way merge for overlapping concurrent edits.
3. An MCP/tool adapter so agents call EditLedger as their edit tool.
4. Metrics on how often agents succeed on the retry after a structured rejection.
