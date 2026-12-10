"""SQLite persistence: connections, migrations and the content-addressed blob store.

Connection model
- File database: a fresh connection per unit of work, WAL journal so readers never
  block the writer, and `BEGIN IMMEDIATE` for writes so concurrent writers are
  serialised by SQLite itself instead of by application locks.
- ":memory:" (tests, in-browser demo): one shared connection behind a lock, because
  every new connection to ":memory:" would be a different, empty database.
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

log = logging.getLogger("editledger.store")
MIGRATIONS_DIR = Path(__file__).parent / "migrations"


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class Database:
    def __init__(self, path: str):
        self.path = path
        self._memory = path == ":memory:"
        self._lock = threading.RLock()
        self._shared: sqlite3.Connection | None = None
        if self._memory:
            self._shared = self._open()
        else:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.migrate()

    def _open(self) -> sqlite3.Connection:
        # isolation_level=None: we issue BEGIN/COMMIT ourselves so transaction
        # boundaries are explicit and visible in the code.
        conn = sqlite3.connect(self.path, timeout=15, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 15000")
        if not self._memory:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    @contextmanager
    def _connection(self):
        if self._memory:
            with self._lock:
                yield self._shared
        else:
            conn = self._open()
            try:
                yield conn
            finally:
                conn.close()

    @contextmanager
    def read(self):
        """A read-only transaction: every query inside sees one consistent snapshot."""
        with self._connection() as conn:
            conn.execute("BEGIN")
            try:
                yield conn
            finally:
                conn.execute("COMMIT")

    @contextmanager
    def write(self):
        """A write transaction. BEGIN IMMEDIATE takes the write lock up front."""
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")

    def migrate(self) -> None:
        with self._connection() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
            )
            applied = {row[0] for row in conn.execute("SELECT version FROM schema_migrations")}
            for script in sorted(MIGRATIONS_DIR.glob("*.sql")):
                version = int(script.name.split("_", 1)[0])
                if version in applied:
                    continue
                sql = script.read_text(encoding="utf-8")
                try:
                    conn.executescript(
                        f"BEGIN IMMEDIATE;\n{sql}\n"
                        f"INSERT INTO schema_migrations (version, applied_at) VALUES ({version}, datetime('now'));\nCOMMIT;"
                    )
                except sqlite3.Error:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
                log.info("applied migration %s", script.name)


# --------------------------------------------------------------------------- queries
# Small query helpers used by the engine. They take an open connection so the
# caller decides the transaction boundary.


def put_blob(conn: sqlite3.Connection, content: str) -> str:
    sha = sha256_text(content)
    conn.execute(
        "INSERT OR IGNORE INTO blobs (sha256, content, size) VALUES (?, ?, ?)",
        (sha, content, len(content.encode("utf-8"))),
    )
    return sha


def get_blob(conn: sqlite3.Connection, sha: str) -> str:
    row = conn.execute("SELECT content FROM blobs WHERE sha256 = ?", (sha,)).fetchone()
    if row is None:  # would mean a broken foreign key; never expected
        raise RuntimeError(f"missing blob {sha}")
    return row[0]


def get_manifest(conn: sqlite3.Connection, workspace_id: str, seq: int) -> dict[str, str]:
    rows = conn.execute(
        "SELECT path, blob_sha FROM checkpoint_files WHERE workspace_id = ? AND seq = ?",
        (workspace_id, seq),
    )
    return {row["path"]: row["blob_sha"] for row in rows}


def get_manifest_with_sizes(conn: sqlite3.Connection, workspace_id: str, seq: int) -> list[dict]:
    rows = conn.execute(
        """SELECT f.path, f.blob_sha, b.size FROM checkpoint_files f
           JOIN blobs b ON b.sha256 = f.blob_sha
           WHERE f.workspace_id = ? AND f.seq = ? ORDER BY f.path""",
        (workspace_id, seq),
    )
    return [{"path": r["path"], "sha256": r["blob_sha"], "size": r["size"]} for r in rows]


def write_manifest(
    conn: sqlite3.Connection,
    workspace_id: str,
    new_seq: int,
    parent_seq: int | None,
    changes: dict[str, str | None],
) -> None:
    """Create the manifest for new_seq = parent manifest + changes (path -> blob sha, None = delete)."""
    if parent_seq is not None:
        conn.execute(
            """INSERT INTO checkpoint_files (workspace_id, seq, path, blob_sha)
               SELECT workspace_id, ?, path, blob_sha FROM checkpoint_files
               WHERE workspace_id = ? AND seq = ?""",
            (new_seq, workspace_id, parent_seq),
        )
    for path, sha in changes.items():
        if sha is None:
            conn.execute(
                "DELETE FROM checkpoint_files WHERE workspace_id = ? AND seq = ? AND path = ?",
                (workspace_id, new_seq, path),
            )
        else:
            conn.execute(
                """INSERT INTO checkpoint_files (workspace_id, seq, path, blob_sha) VALUES (?, ?, ?, ?)
                   ON CONFLICT (workspace_id, seq, path) DO UPDATE SET blob_sha = excluded.blob_sha""",
                (workspace_id, new_seq, path, sha),
            )
