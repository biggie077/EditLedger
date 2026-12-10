-- EditLedger schema v1
--
-- Storage model (similar in spirit to git):
--   blobs             content-addressed file contents (sha256 -> text), deduplicated
--   checkpoints       one immutable snapshot of a workspace per committed change
--   checkpoint_files  the manifest of each checkpoint: path -> blob
--   transactions      every edit request an agent made, committed OR rejected
--   edit_results      per-edit outcome inside a transaction (strategy, confidence, error)

CREATE TABLE workspaces (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 80),
    token_hash  TEXT NOT NULL CHECK (length(token_hash) = 64),
    head_seq    INTEGER NOT NULL DEFAULT 0 CHECK (head_seq >= 0),
    is_demo     INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
    created_at  TEXT NOT NULL
);

CREATE TABLE blobs (
    sha256   TEXT PRIMARY KEY CHECK (length(sha256) = 64),
    content  TEXT NOT NULL,
    size     INTEGER NOT NULL CHECK (size >= 0)
);

CREATE TABLE checkpoints (
    workspace_id   TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    seq            INTEGER NOT NULL CHECK (seq >= 0),
    parent_seq     INTEGER,
    kind           TEXT NOT NULL CHECK (kind IN ('init', 'edit', 'rollback')),
    agent_id       TEXT NOT NULL,
    message        TEXT NOT NULL,
    transaction_id TEXT,
    restored_from  INTEGER,
    files_changed  INTEGER NOT NULL DEFAULT 0 CHECK (files_changed >= 0),
    lines_added    INTEGER NOT NULL DEFAULT 0 CHECK (lines_added >= 0),
    lines_removed  INTEGER NOT NULL DEFAULT 0 CHECK (lines_removed >= 0),
    created_at     TEXT NOT NULL,
    PRIMARY KEY (workspace_id, seq),
    CHECK (parent_seq IS NULL OR parent_seq < seq)
);

CREATE TABLE checkpoint_files (
    workspace_id TEXT NOT NULL,
    seq          INTEGER NOT NULL,
    path         TEXT NOT NULL CHECK (length(path) BETWEEN 1 AND 200),
    blob_sha     TEXT NOT NULL REFERENCES blobs(sha256),
    PRIMARY KEY (workspace_id, seq, path),
    FOREIGN KEY (workspace_id, seq) REFERENCES checkpoints(workspace_id, seq) ON DELETE CASCADE
);

CREATE TABLE transactions (
    id               TEXT PRIMARY KEY,
    workspace_id     TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    agent_id         TEXT NOT NULL,
    message          TEXT NOT NULL,
    base_seq         INTEGER NOT NULL,
    head_seq_before  INTEGER NOT NULL,
    status           TEXT NOT NULL CHECK (status IN ('committed', 'rejected', 'conflict')),
    result_seq       INTEGER,
    error_code       TEXT,
    edit_count       INTEGER NOT NULL CHECK (edit_count >= 1),
    attempts         INTEGER NOT NULL DEFAULT 1,
    duration_ms      REAL NOT NULL,
    idempotency_key  TEXT,
    request_hash     TEXT NOT NULL,
    report_json      TEXT NOT NULL,
    created_at       TEXT NOT NULL,
    UNIQUE (workspace_id, idempotency_key),
    CHECK ((status = 'committed') = (result_seq IS NOT NULL))
);

CREATE INDEX idx_transactions_workspace ON transactions (workspace_id, created_at);

CREATE TABLE edit_results (
    transaction_id TEXT NOT NULL REFERENCES transactions(id) ON DELETE CASCADE,
    workspace_id   TEXT NOT NULL,
    idx            INTEGER NOT NULL,
    op             TEXT NOT NULL CHECK (op IN ('replace', 'create', 'write', 'delete')),
    path           TEXT NOT NULL,
    status         TEXT NOT NULL CHECK (status IN ('applied', 'discarded', 'rejected', 'skipped')),
    strategy       TEXT,
    confidence     REAL,
    rebased        INTEGER NOT NULL DEFAULT 0,
    error_code     TEXT,
    PRIMARY KEY (transaction_id, idx)
);

CREATE INDEX idx_edit_results_workspace ON edit_results (workspace_id, status);
