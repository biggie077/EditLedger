"""EditLedger service layer: workspaces, transactions, checkpoints and rollback.

Commit protocol for an edit transaction (optimistic concurrency control):

  1. Read phase (no write lock): read the head checkpoint and the contents of
     every path the transaction touches, at head and at the agent's base.
  2. Plan phase (no I/O): match, rebase and validate every edit in memory.
  3. Write phase (BEGIN IMMEDIATE): re-check that head has not moved. If it
     has, another writer committed in between: go back to 1 and re-plan
     against the new head. Otherwise write blobs, the new checkpoint and its
     manifest, and advance head with a compare-and-swap.
  4. Starvation guard: after 3 lost races, the final attempt reads and plans
     inside the write lock, so a busy workspace can't starve a writer.

Matching can take milliseconds on big files, so keeping it out of the write
lock means concurrent agents on the same workspace only serialise for the short
final write. Every request, committed or rejected, is recorded so an agent's
full trajectory can be inspected afterwards.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import time
import uuid
from datetime import datetime, timezone

from . import store
from .diffing import file_diff, line_stats
from .errors import ForbiddenError, AuthError, LimitExceeded, NotFoundError, ValidationError
from .paths import normalize_path
from .planner import Plan, Snapshot, plan_transaction
from .schemas import (
    MAX_FILES_PER_WORKSPACE,
    MAX_WORKSPACE_BYTES,
    TransactionRequest,
    parse_rollback,
    parse_transaction,
    parse_workspace_create,
)

log = logging.getLogger("editledger.engine")
MAX_COMMIT_ATTEMPTS = 4
IDEMPOTENCY_KEY_MAX = 100

HTTP_STATUS_FOR_REPORT = {"committed": 201, "would_commit": 200, "rejected": 422, "conflict": 409}


class _HeadMoved(Exception):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class EditLedger:
    def __init__(self, db: store.Database):
        self.db = db

    # ------------------------------------------------------------------ workspaces

    def create_workspace(self, body: dict, *, is_demo: bool = False) -> dict:
        name, files = parse_workspace_create(body)
        total = sum(len(c.encode("utf-8")) for c in files.values())
        if total > MAX_WORKSPACE_BYTES:
            raise LimitExceeded("WORKSPACE_TOO_LARGE", f"workspace exceeds {MAX_WORKSPACE_BYTES // (1024 * 1024)} MB")

        workspace_id = uuid.uuid4().hex[:16]
        token = "elt_" + secrets.token_urlsafe(24)
        now = _now()
        added = sum(line_stats(None, c)[0] for c in files.values())
        with self.db.write() as conn:
            conn.execute(
                "INSERT INTO workspaces (id, name, token_hash, head_seq, is_demo, created_at) VALUES (?, ?, ?, 0, ?, ?)",
                (workspace_id, name, _hash_token(token), int(is_demo), now),
            )
            conn.execute(
                """INSERT INTO checkpoints (workspace_id, seq, parent_seq, kind, agent_id, message,
                   files_changed, lines_added, lines_removed, created_at)
                   VALUES (?, 0, NULL, 'init', 'user', 'Initial import', ?, ?, 0, ?)""",
                (workspace_id, len(files), added, now),
            )
            shas = {path: store.put_blob(conn, content) for path, content in files.items()}
            store.write_manifest(conn, workspace_id, 0, None, shas)
        log.info("workspace created id=%s files=%d demo=%s", workspace_id, len(files), is_demo)
        return {"workspace": self.get_workspace(workspace_id), "token": token}

    def get_workspace(self, workspace_id: str) -> dict:
        with self.db.read() as conn:
            row = self._workspace_row(conn, workspace_id)
            counts = conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(b.size), 0) AS bytes FROM checkpoint_files f "
                "JOIN blobs b ON b.sha256 = f.blob_sha WHERE f.workspace_id = ? AND f.seq = ?",
                (workspace_id, row["head_seq"]),
            ).fetchone()
        return {
            "id": row["id"],
            "name": row["name"],
            "head_seq": row["head_seq"],
            "is_demo": bool(row["is_demo"]),
            "created_at": row["created_at"],
            "file_count": counts["n"],
            "total_bytes": counts["bytes"],
        }

    def authorize(self, workspace_id: str, token: str | None) -> None:
        with self.db.read() as conn:
            row = self._workspace_row(conn, workspace_id)
        if not token:
            raise AuthError("MISSING_TOKEN", "this action needs the workspace token (Authorization: Bearer <token>)")
        if not hmac.compare_digest(row["token_hash"], _hash_token(token)):
            raise ForbiddenError("INVALID_TOKEN", "the token does not grant access to this workspace")

    # ------------------------------------------------------------------ transactions

    def submit(self, workspace_id: str, token: str | None, body: object, idempotency_key: str | None = None) -> dict:
        self.authorize(workspace_id, token)
        req = parse_transaction(body)
        if idempotency_key is not None and not (0 < len(idempotency_key) <= IDEMPOTENCY_KEY_MAX):
            raise ValidationError("INVALID_IDEMPOTENCY_KEY", f"Idempotency-Key must be 1-{IDEMPOTENCY_KEY_MAX} characters")
        request_hash = hashlib.sha256(json.dumps(req.raw, sort_keys=True).encode("utf-8")).hexdigest()

        if idempotency_key and not req.dry_run:
            replay = self._find_replay(workspace_id, idempotency_key, request_hash)
            if replay:
                return replay

        started = time.perf_counter()
        for attempt in range(1, MAX_COMMIT_ATTEMPTS + 1):
            # Optimistic attempts plan outside the write lock. If head keeps moving,
            # the last attempt plans *inside* the lock, which guarantees progress.
            locked = attempt == MAX_COMMIT_ATTEMPTS
            if not locked:
                head, base = self._load_snapshots(workspace_id, req)
                plan = plan_transaction(req, head, base)
                if req.dry_run:
                    report = self._report(workspace_id, req, plan, head, None, attempt, started, tx_id=None)
                    report["status"] = "would_commit" if plan.ok else plan.status
                    report["dry_run"] = True
                    return report
            try:
                with self.db.write() as conn:
                    if idempotency_key:
                        replay = self._replay_row(conn, workspace_id, idempotency_key, request_hash)
                        if replay:
                            return replay
                    if locked:
                        head, base = self._load_snapshots(workspace_id, req, conn)
                        plan = plan_transaction(req, head, base)
                    tx_id = uuid.uuid4().hex[:16]
                    new_seq = None
                    if plan.ok:
                        new_seq = self._commit_checkpoint(conn, workspace_id, req, plan, head, tx_id)
                    report = self._report(workspace_id, req, plan, head, new_seq, attempt, started, tx_id)
                    self._record_transaction(conn, workspace_id, req, plan, report, idempotency_key, request_hash)
            except _HeadMoved:
                log.info("head moved during commit ws=%s attempt=%d; re-planning", workspace_id, attempt)
                continue
            log.info(
                "transaction ws=%s tx=%s agent=%s status=%s seq=%s attempts=%d ms=%.1f",
                workspace_id, tx_id, req.agent_id, report["status"], new_seq, attempt, report["duration_ms"],
            )
            return report
        raise RuntimeError("unreachable: the final attempt holds the write lock")

    def _load_snapshots(self, workspace_id: str, req: TransactionRequest, conn=None) -> tuple[Snapshot, Snapshot | None]:
        if conn is None:
            with self.db.read() as read_conn:
                return self._load_snapshots(workspace_id, req, read_conn)
        paths = {e.path for e in req.edits}
        head_seq = self._workspace_row(conn, workspace_id)["head_seq"]
        head = self._snapshot(conn, workspace_id, head_seq, paths)
        base = None
        if req.base_seq is not None and req.base_seq != head_seq:
            if req.base_seq > head_seq:
                raise ValidationError(
                    "INVALID_BASE", f"base_seq {req.base_seq} is ahead of head {head_seq}", {"head_seq": head_seq}
                )
            base = self._snapshot(conn, workspace_id, req.base_seq, paths)
        return head, base

    def _snapshot(self, conn, workspace_id: str, seq: int, paths: set[str]) -> Snapshot:
        manifest = store.get_manifest(conn, workspace_id, seq)
        contents = {p: store.get_blob(conn, manifest[p]) for p in paths if p in manifest}
        return Snapshot(seq, manifest, contents)

    def _commit_checkpoint(self, conn, workspace_id: str, req: TransactionRequest, plan: Plan, head: Snapshot, tx_id: str) -> int:
        current = conn.execute("SELECT head_seq FROM workspaces WHERE id = ?", (workspace_id,)).fetchone()["head_seq"]
        if current != head.seq:
            raise _HeadMoved()

        final_paths = (set(head.manifest) | set(plan.changes)) - {p for p, c in plan.changes.items() if c is None}
        if len(final_paths) > MAX_FILES_PER_WORKSPACE:
            raise LimitExceeded("TOO_MANY_FILES", f"workspace would exceed {MAX_FILES_PER_WORKSPACE} files")
        size_now = conn.execute(
            "SELECT COALESCE(SUM(b.size), 0) FROM checkpoint_files f JOIN blobs b ON b.sha256 = f.blob_sha "
            "WHERE f.workspace_id = ? AND f.seq = ?",
            (workspace_id, head.seq),
        ).fetchone()[0]
        size_delta = sum(len((c or "").encode("utf-8")) - len((head.content(p) or "").encode("utf-8")) for p, c in plan.changes.items())
        if size_now + size_delta > MAX_WORKSPACE_BYTES:
            raise LimitExceeded("WORKSPACE_TOO_LARGE", "workspace would exceed its size limit")

        added = removed = 0
        for path, new in plan.changes.items():
            a, r = line_stats(head.content(path), new)
            added, removed = added + a, removed + r
        new_seq = head.seq + 1
        conn.execute(
            """INSERT INTO checkpoints (workspace_id, seq, parent_seq, kind, agent_id, message, transaction_id,
               files_changed, lines_added, lines_removed, created_at)
               VALUES (?, ?, ?, 'edit', ?, ?, ?, ?, ?, ?, ?)""",
            (workspace_id, new_seq, head.seq, req.agent_id, req.message, tx_id, len(plan.changes), added, removed, _now()),
        )
        shas = {p: (store.put_blob(conn, c) if c is not None else None) for p, c in plan.changes.items()}
        store.write_manifest(conn, workspace_id, new_seq, head.seq, shas)
        # Compare-and-swap: belt and braces on top of BEGIN IMMEDIATE.
        updated = conn.execute(
            "UPDATE workspaces SET head_seq = ? WHERE id = ? AND head_seq = ?", (new_seq, workspace_id, head.seq)
        ).rowcount
        if updated != 1:
            raise _HeadMoved()
        return new_seq

    def _report(self, workspace_id, req, plan: Plan, head: Snapshot, new_seq, attempt, started, tx_id) -> dict:
        stats = {"files_changed": 0, "lines_added": 0, "lines_removed": 0}
        if plan.ok:
            stats["files_changed"] = len(plan.changes)
            for path, new in plan.changes.items():
                a, r = line_stats(head.content(path), new)
                stats["lines_added"] += a
                stats["lines_removed"] += r
        return {
            "transaction_id": tx_id,
            "workspace_id": workspace_id,
            "status": plan.status,
            "agent_id": req.agent_id,
            "message": req.message,
            "base_seq": req.base_seq if req.base_seq is not None else head.seq,
            "head_seq_before": head.seq,
            "checkpoint_seq": new_seq,
            "match_policy": req.match_policy,
            "edits": [o.to_dict() for o in plan.outcomes],
            "error": plan.error.to_dict() if plan.error else None,
            "warnings": plan.warnings,
            "stats": stats,
            "attempts": attempt,
            "duration_ms": round((time.perf_counter() - started) * 1000, 2),
            "created_at": _now(),
        }

    def _record_transaction(self, conn, workspace_id, req, plan: Plan, report, idempotency_key, request_hash) -> None:
        conn.execute(
            """INSERT INTO transactions (id, workspace_id, agent_id, message, base_seq, head_seq_before, status,
               result_seq, error_code, edit_count, attempts, duration_ms, idempotency_key, request_hash,
               report_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                report["transaction_id"], workspace_id, req.agent_id, req.message, report["base_seq"],
                report["head_seq_before"], report["status"], report["checkpoint_seq"],
                plan.error.code if plan.error else None, len(req.edits), report["attempts"], report["duration_ms"],
                idempotency_key, request_hash, json.dumps(report), report["created_at"],
            ),
        )
        conn.executemany(
            """INSERT INTO edit_results (transaction_id, workspace_id, idx, op, path, status, strategy,
               confidence, rebased, error_code) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (
                    report["transaction_id"], workspace_id, o.index, o.op, o.path, o.status, o.strategy,
                    o.confidence, int(o.rebased), (o.error or {}).get("code"),
                )
                for o in plan.outcomes
            ],
        )

    def _find_replay(self, workspace_id: str, key: str, request_hash: str) -> dict | None:
        with self.db.read() as conn:
            return self._replay_row(conn, workspace_id, key, request_hash)

    def _replay_row(self, conn, workspace_id: str, key: str, request_hash: str) -> dict | None:
        row = conn.execute(
            "SELECT request_hash, report_json FROM transactions WHERE workspace_id = ? AND idempotency_key = ?",
            (workspace_id, key),
        ).fetchone()
        if row is None:
            return None
        if row["request_hash"] != request_hash:
            raise ValidationError(
                "IDEMPOTENCY_KEY_REUSED", "this Idempotency-Key was already used for a different request"
            )
        report = json.loads(row["report_json"])
        report["idempotent_replay"] = True
        return report

    # ------------------------------------------------------------------ rollback

    def rollback(self, workspace_id: str, token: str | None, body: object) -> dict:
        """Restore the workspace to an earlier checkpoint by committing a new checkpoint.

        History is never rewritten: the rollback itself is a checkpoint, so it can
        be undone by rolling back to the checkpoint before it.
        """
        self.authorize(workspace_id, token)
        target, agent_id = parse_rollback(body)
        with self.db.write() as conn:
            head_seq = self._workspace_row(conn, workspace_id)["head_seq"]
            if target > head_seq:
                raise NotFoundError("CHECKPOINT_NOT_FOUND", f"checkpoint #{target} does not exist")
            target_manifest = store.get_manifest(conn, workspace_id, target)
            head_manifest = store.get_manifest(conn, workspace_id, head_seq)
            if target_manifest == head_manifest:
                raise ValidationError("NO_CHANGES", f"the workspace already matches checkpoint #{target}")

            changes: dict[str, str | None] = {}
            added = removed = 0
            for path in set(target_manifest) | set(head_manifest):
                if target_manifest.get(path) == head_manifest.get(path):
                    continue
                changes[path] = target_manifest.get(path)
                before = store.get_blob(conn, head_manifest[path]) if path in head_manifest else None
                after = store.get_blob(conn, target_manifest[path]) if path in target_manifest else None
                a, r = line_stats(before, after)
                added, removed = added + a, removed + r

            new_seq = head_seq + 1
            conn.execute(
                """INSERT INTO checkpoints (workspace_id, seq, parent_seq, kind, agent_id, message, restored_from,
                   files_changed, lines_added, lines_removed, created_at)
                   VALUES (?, ?, ?, 'rollback', ?, ?, ?, ?, ?, ?, ?)""",
                (workspace_id, new_seq, head_seq, agent_id, f"Restore checkpoint #{target}", target,
                 len(changes), added, removed, _now()),
            )
            store.write_manifest(conn, workspace_id, new_seq, head_seq, changes)
            conn.execute("UPDATE workspaces SET head_seq = ? WHERE id = ? AND head_seq = ?", (new_seq, workspace_id, head_seq))
        log.info("rollback ws=%s target=%d new_seq=%d", workspace_id, target, new_seq)
        return self.get_checkpoint(workspace_id, new_seq)

    # ------------------------------------------------------------------ reads

    def list_checkpoints(self, workspace_id: str) -> list[dict]:
        with self.db.read() as conn:
            self._workspace_row(conn, workspace_id)
            rows = conn.execute("SELECT * FROM checkpoints WHERE workspace_id = ? ORDER BY seq DESC", (workspace_id,)).fetchall()
        return [self._checkpoint_dict(r) for r in rows]

    def get_checkpoint(self, workspace_id: str, seq: int) -> dict:
        with self.db.read() as conn:
            row = conn.execute("SELECT * FROM checkpoints WHERE workspace_id = ? AND seq = ?", (workspace_id, seq)).fetchone()
        if row is None:
            raise NotFoundError("CHECKPOINT_NOT_FOUND", f"checkpoint #{seq} does not exist")
        return self._checkpoint_dict(row)

    def list_transactions(self, workspace_id: str, limit: int = 100) -> list[dict]:
        limit = max(1, min(int(limit), 500))
        with self.db.read() as conn:
            self._workspace_row(conn, workspace_id)
            rows = conn.execute(
                "SELECT report_json FROM transactions WHERE workspace_id = ? ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (workspace_id, limit),
            ).fetchall()
        return [json.loads(r["report_json"]) for r in rows]

    def get_transaction(self, workspace_id: str, tx_id: str) -> dict:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT report_json FROM transactions WHERE workspace_id = ? AND id = ?", (workspace_id, tx_id)
            ).fetchone()
        if row is None:
            raise NotFoundError("TRANSACTION_NOT_FOUND", f"transaction {tx_id} does not exist")
        return json.loads(row["report_json"])

    def list_files(self, workspace_id: str, seq: int | None = None) -> dict:
        with self.db.read() as conn:
            seq = self._resolve_seq(conn, workspace_id, seq)
            files = store.get_manifest_with_sizes(conn, workspace_id, seq)
        return {"seq": seq, "files": files}

    def read_file(self, workspace_id: str, path: str, seq: int | None = None) -> dict:
        path = normalize_path(path)
        with self.db.read() as conn:
            seq = self._resolve_seq(conn, workspace_id, seq)
            manifest = store.get_manifest(conn, workspace_id, seq)
            if path not in manifest:
                raise NotFoundError("FILE_NOT_FOUND", f"{path} does not exist at checkpoint #{seq}")
            content = store.get_blob(conn, manifest[path])
        return {"seq": seq, "path": path, "sha256": manifest[path], "content": content}

    def diff(self, workspace_id: str, from_seq: int, to_seq: int) -> dict:
        with self.db.read() as conn:
            head = self._workspace_row(conn, workspace_id)["head_seq"]
            for s in (from_seq, to_seq):
                if s < 0 or s > head:
                    raise NotFoundError("CHECKPOINT_NOT_FOUND", f"checkpoint #{s} does not exist")
            a = store.get_manifest(conn, workspace_id, from_seq)
            b = store.get_manifest(conn, workspace_id, to_seq)
            files = []
            for path in sorted(set(a) | set(b)):
                if a.get(path) == b.get(path):
                    continue
                before = store.get_blob(conn, a[path]) if path in a else None
                after = store.get_blob(conn, b[path]) if path in b else None
                files.append(file_diff(path, before, after))
        return {"from_seq": from_seq, "to_seq": to_seq, "files": files}

    def metrics(self, workspace_id: str) -> dict:
        """Aggregate the agent trajectory recorded for one workspace. All numbers come from stored rows."""
        with self.db.read() as conn:
            self._workspace_row(conn, workspace_id)
            by_status = dict(conn.execute(
                "SELECT status, COUNT(*) FROM transactions WHERE workspace_id = ? GROUP BY status", (workspace_id,)
            ).fetchall())
            strategies = dict(conn.execute(
                "SELECT strategy, COUNT(*) FROM edit_results WHERE workspace_id = ? AND status = 'applied' AND op = 'replace' "
                "GROUP BY strategy", (workspace_id,)
            ).fetchall())
            rebased = conn.execute(
                "SELECT COUNT(*) FROM edit_results WHERE workspace_id = ? AND status = 'applied' AND rebased = 1", (workspace_id,)
            ).fetchone()[0]
            errors = dict(conn.execute(
                "SELECT error_code, COUNT(*) FROM transactions WHERE workspace_id = ? AND error_code IS NOT NULL "
                "GROUP BY error_code", (workspace_id,)
            ).fetchall())
            durations = sorted(r[0] for r in conn.execute(
                "SELECT duration_ms FROM transactions WHERE workspace_id = ?", (workspace_id,)
            ))
            rollbacks = conn.execute(
                "SELECT COUNT(*) FROM checkpoints WHERE workspace_id = ? AND kind = 'rollback'", (workspace_id,)
            ).fetchone()[0]
        total = sum(by_status.values())
        committed = by_status.get("committed", 0)
        return {
            "transactions": {
                "total": total,
                "committed": committed,
                "rejected": by_status.get("rejected", 0),
                "conflict": by_status.get("conflict", 0),
                "commit_rate": round(committed / total, 3) if total else None,
            },
            "applied_replace_edits_by_strategy": {k: strategies.get(k, 0) for k in ("exact", "whitespace", "reindent", "fuzzy")},
            "recovered_by_tolerant_matching": sum(strategies.get(k, 0) for k in ("whitespace", "reindent", "fuzzy")),
            "auto_rebased_edits": rebased,
            "errors_by_code": errors,
            "broken_commits_blocked": errors.get("VALIDATION_FAILED", 0),
            "lost_updates_prevented": errors.get("STALE_FILE", 0) + errors.get("STALE_REGION", 0),
            "rollbacks": rollbacks,
            "latency_ms": {"p50": _percentile(durations, 0.5), "p95": _percentile(durations, 0.95)},
        }

    # ------------------------------------------------------------------ helpers

    def _workspace_row(self, conn, workspace_id: str):
        if not isinstance(workspace_id, str) or len(workspace_id) > 64:
            raise NotFoundError("WORKSPACE_NOT_FOUND", "workspace not found")
        row = conn.execute("SELECT * FROM workspaces WHERE id = ?", (workspace_id,)).fetchone()
        if row is None:
            raise NotFoundError("WORKSPACE_NOT_FOUND", f"workspace {workspace_id} not found")
        return row

    def _resolve_seq(self, conn, workspace_id: str, seq: int | None) -> int:
        head = self._workspace_row(conn, workspace_id)["head_seq"]
        if seq is None:
            return head
        if seq < 0 or seq > head:
            raise NotFoundError("CHECKPOINT_NOT_FOUND", f"checkpoint #{seq} does not exist")
        return seq

    @staticmethod
    def _checkpoint_dict(row) -> dict:
        return {k: row[k] for k in row.keys() if k != "workspace_id"}


def _percentile(sorted_values: list[float], q: float) -> float | None:
    if not sorted_values:
        return None
    index = min(len(sorted_values) - 1, max(0, round(q * (len(sorted_values) - 1))))
    return round(sorted_values[index], 2)
