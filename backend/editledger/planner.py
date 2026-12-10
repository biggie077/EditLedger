"""Turn a transaction request into a plan: the new content of every touched file.

The planner is pure: it gets the file contents it needs up front (from the head
checkpoint and, if the agent says which checkpoint it was looking at, from that
base checkpoint) and does no I/O. That keeps the expensive matching work outside
the database write lock and makes the logic easy to unit-test.

Concurrency semantics (optimistic, like a rebase):
- A file is *stale* for this agent if it changed between the agent's base
  checkpoint and the current head, i.e. someone else edited it meanwhile.
- A search/replace on a stale file is still allowed if its search text is found
  in the current version: the region the agent wanted to change is intact, so the
  edit is "auto-rebased". Fuzzy matching is disabled on stale files; guessing on
  top of someone else's change is too risky.
- If the search text exists in the base version but no longer in head, the region
  was rewritten underneath the agent: STALE_REGION conflict.
- Whole-file writes and deletes on stale files are always conflicts (STALE_FILE),
  because they would silently discard the other writer's work (a lost update).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import matcher
from .errors import EditRejected
from .schemas import Edit, TransactionRequest
from .validators import validate

SNIPPET_CONTEXT = 3


@dataclass
class Snapshot:
    seq: int
    manifest: dict[str, str]  # path -> blob sha (whole checkpoint)
    contents: dict[str, str]  # path -> text (only the paths this transaction touches)

    def sha(self, path: str) -> str | None:
        return self.manifest.get(path)

    def content(self, path: str) -> str | None:
        return self.contents.get(path) if path in self.manifest else None


@dataclass
class EditOutcome:
    index: int
    op: str
    path: str
    status: str = "skipped"  # applied | discarded | rejected | skipped
    strategy: str | None = None
    confidence: float | None = None
    line_start: int | None = None
    line_end: int | None = None
    rebased: bool = False
    actual: str | None = None
    error: dict | None = None

    def to_dict(self) -> dict:
        data = {
            "index": self.index,
            "op": self.op,
            "path": self.path,
            "status": self.status,
            "strategy": self.strategy,
            "confidence": self.confidence,
            "lines": [self.line_start, self.line_end] if self.line_start else None,
            "rebased": self.rebased,
        }
        if self.actual is not None:
            data["matched_text"] = self.actual[:1500]
        if self.error:
            data["error"] = self.error
        return data


@dataclass
class Plan:
    outcomes: list[EditOutcome]
    changes: dict[str, str | None] = field(default_factory=dict)  # path -> new content (None = deleted)
    error: EditRejected | None = None
    warnings: list[dict] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.error is None

    @property
    def status(self) -> str:
        if self.error is None:
            return "committed"
        return "conflict" if self.error.is_conflict else "rejected"


def plan_transaction(req: TransactionRequest, head: Snapshot, base: Snapshot | None) -> Plan:
    outcomes = [EditOutcome(i, e.op, e.path) for i, e in enumerate(req.edits)]
    plan = Plan(outcomes)
    working: dict[str, str | None] = {}

    def current(path: str) -> str | None:
        return working[path] if path in working else head.content(path)

    def is_stale(path: str) -> bool:
        return base is not None and base.sha(path) != head.sha(path)

    for edit, outcome in zip(req.edits, outcomes):
        try:
            _apply_one(edit, outcome, current, is_stale(edit.path), base, req.match_policy, working, head.seq)
            outcome.status = "applied"
        except EditRejected as exc:
            outcome.status = "rejected"
            outcome.error = exc.to_dict()
            plan.error = EditRejected(exc.code, f"edit {outcome.index} ({edit.op} {edit.path}): {exc.message}", {**exc.details, "edit_index": outcome.index, "path": edit.path})
            break

    if plan.error is None:
        plan.changes = {p: c for p, c in working.items() if c != head.content(p)}
        if not plan.changes:
            plan.error = EditRejected("NO_CHANGES", "the edits leave every file unchanged")
        else:
            _run_gates(plan, head)

    if plan.error is not None:
        for outcome in outcomes:
            if outcome.status == "applied":
                outcome.status = "discarded"  # all-or-nothing: nothing from this transaction lands
        plan.changes = {}
    return plan


def _apply_one(edit: Edit, outcome: EditOutcome, current, stale: bool, base: Snapshot | None, policy: str, working: dict, head_seq: int) -> None:
    path = edit.path
    content = current(path)

    if edit.op == "create":
        if content is not None:
            if base is not None and base.sha(path) is None and path not in working:
                raise EditRejected("STALE_FILE", f"{path} was created by another writer after checkpoint #{base.seq}", {"head_seq": head_seq})
            raise EditRejected("FILE_EXISTS", f"{path} already exists; use 'write' to overwrite it")
        working[path] = edit.content
        outcome.strategy = "create"
        return

    if content is None:
        if base is not None and base.sha(path) is not None and path not in working:
            raise EditRejected("STALE_FILE", f"{path} was deleted by another writer after checkpoint #{base.seq}", {"head_seq": head_seq})
        raise EditRejected("FILE_NOT_FOUND", f"{path} does not exist")

    if edit.op in ("write", "delete"):
        if stale:
            raise EditRejected(
                "STALE_FILE",
                f"{path} changed after checkpoint #{base.seq}; a whole-file {edit.op} would discard those changes",
                {"head_seq": head_seq, "base_seq": base.seq},
            )
        working[path] = edit.content if edit.op == "write" else None
        outcome.strategy = edit.op
        return

    # op == "replace"
    max_tier = policy
    if stale and matcher.TIERS.index(max_tier) > matcher.TIERS.index("reindent"):
        max_tier = "reindent"
    try:
        new_content, match = matcher.apply_edit(
            content, edit.search, edit.replace, occurrence=edit.occurrence, replace_all=edit.replace_all, max_tier=max_tier
        )
    except EditRejected as exc:
        if stale and exc.code == "NO_MATCH" and _matches_in(base.content(path), edit):
            raise EditRejected(
                "STALE_REGION",
                f"the region you are editing in {path} was changed by another writer after checkpoint #{base.seq}",
                {"head_seq": head_seq, "base_seq": base.seq},
            ) from exc
        raise
    working[path] = new_content
    outcome.strategy = match.strategy
    outcome.confidence = match.confidence
    outcome.line_start, outcome.line_end = match.line_start, match.line_end
    outcome.rebased = stale
    if match.strategy != "exact":
        outcome.actual = match.actual


def _matches_in(content: str | None, edit: Edit) -> bool:
    if content is None:
        return False
    try:
        matcher.find_match(content, edit.search, edit.replace, occurrence=edit.occurrence, replace_all=edit.replace_all, max_tier="reindent")
        return True
    except EditRejected:
        return False


def _run_gates(plan: Plan, head: Snapshot) -> None:
    for path, new in sorted(plan.changes.items()):
        if new is None:
            continue
        issues = validate(path, new)
        for issue in issues:
            if issue.level == "warning":
                plan.warnings.append({"path": path, **issue.to_dict()})
        errors = [i for i in issues if i.level == "error"]
        if not errors:
            continue
        before = head.content(path)
        if before is not None and any(i.level == "error" for i in validate(path, before)):
            # The file was already broken before this transaction; don't block
            # an agent that may be in the middle of fixing it.
            plan.warnings.append({"path": path, **errors[0].to_dict(), "level": "warning", "message": f"pre-existing error: {errors[0].message}"})
            continue
        err = errors[0]
        plan.error = EditRejected(
            "VALIDATION_FAILED",
            f"{path} would no longer parse ({err.checker}): {err.message}" + (f" at line {err.line}" if err.line else ""),
            {"path": path, "issue": err.to_dict(), "snippet": _snippet(new, err.line)},
        )
        return


def _snippet(content: str, line: int | None) -> dict | None:
    if not line:
        return None
    lines = content.splitlines()
    start = max(1, line - SNIPPET_CONTEXT)
    end = min(len(lines), line + SNIPPET_CONTEXT)
    return {"start_line": start, "lines": lines[start - 1 : end]}
