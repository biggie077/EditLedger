"""Unified diffs and line statistics between two versions of a file."""

from __future__ import annotations

import difflib

MAX_DIFF_LINES = 1500


def line_stats(before: str | None, after: str | None) -> tuple[int, int]:
    added = removed = 0
    for line in difflib.unified_diff(_lines(before), _lines(after), n=0, lineterm=""):
        if line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1
    return added, removed


def file_diff(path: str, before: str | None, after: str | None) -> dict:
    if before is None:
        status = "added"
    elif after is None:
        status = "deleted"
    else:
        status = "modified"
    lines = list(
        difflib.unified_diff(
            _lines(before),
            _lines(after),
            fromfile=f"a/{path}" if before is not None else "/dev/null",
            tofile=f"b/{path}" if after is not None else "/dev/null",
            lineterm="",
        )
    )
    truncated = len(lines) > MAX_DIFF_LINES
    added, removed = line_stats(before, after)
    return {
        "path": path,
        "status": status,
        "lines_added": added,
        "lines_removed": removed,
        "diff": "\n".join(lines[:MAX_DIFF_LINES]),
        "truncated": truncated,
    }


def _lines(text: str | None) -> list[str]:
    if text is None:
        return []
    return [ln.rstrip("\r\n") for ln in text.splitlines()]
