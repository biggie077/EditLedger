"""Validation gates run on every file a transaction changes, before anything commits.

The point is to stop an agent from committing a file that no longer parses: once a
broken file lands, the next agent step builds on top of it and the failure shows up
much later, far from its cause. Python, JSON and TOML are checked with real parsers.
JS/TS/CSS only get a delimiter-balance scan, which is reported as a warning rather
than a blocking error because a scanner without a real JS parser can be fooled
(regex literals, apostrophes in JSX text).
"""

from __future__ import annotations

import ast
import json
from dataclasses import dataclass

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover
    tomllib = None

JS_LIKE = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx")
PAIRS = {")": "(", "]": "[", "}": "{"}


@dataclass
class Issue:
    level: str  # "error" blocks the commit, "warning" is reported only
    message: str
    line: int | None = None
    column: int | None = None
    checker: str = ""

    def to_dict(self) -> dict:
        return {"level": self.level, "message": self.message, "line": self.line, "column": self.column, "checker": self.checker}


def validate(path: str, content: str) -> list[Issue]:
    lower = path.lower()
    if lower.endswith(".py"):
        return _python(path, content)
    if lower.endswith(".json"):
        return _json(content)
    if lower.endswith(".toml") and tomllib is not None:
        return _toml(content)
    if lower.endswith(JS_LIKE):
        return _delimiters(content, line_comments=True)
    if lower.endswith(".css"):
        return _delimiters(content, line_comments=False)
    return []


def _python(path: str, content: str) -> list[Issue]:
    try:
        ast.parse(content, filename=path)  # parse only; nothing is executed
    except SyntaxError as exc:
        return [Issue("error", exc.msg, exc.lineno, exc.offset, "python-ast")]
    return []


def _json(content: str) -> list[Issue]:
    try:
        json.loads(content)
    except json.JSONDecodeError as exc:
        return [Issue("error", exc.msg, exc.lineno, exc.colno, "json")]
    return []


def _toml(content: str) -> list[Issue]:
    try:
        tomllib.loads(content)
    except tomllib.TOMLDecodeError as exc:
        return [Issue("error", str(exc), None, None, "toml")]
    return []


def _delimiters(content: str, *, line_comments: bool) -> list[Issue]:
    """Check (), [] and {} balance, skipping strings and comments."""
    stack: list[tuple[str, int]] = []
    line = 1
    i, n = 0, len(content)
    while i < n:
        ch = content[i]
        nxt = content[i + 1] if i + 1 < n else ""
        if ch == "\n":
            line += 1
        elif line_comments and ch == "/" and nxt == "/":
            end = content.find("\n", i)
            i = n if end == -1 else end
            continue
        elif ch == "/" and nxt == "*":
            end = content.find("*/", i + 2)
            end = n if end == -1 else end + 2
            line += content.count("\n", i, end)
            i = end
            continue
        elif ch in "'\"`":
            j = i + 1
            while j < n and content[j] != ch:
                if content[j] == "\\":
                    j += 1
                elif content[j] == "\n" and ch != "`":
                    break  # unterminated quote: treat as text (e.g. apostrophe in JSX)
                j += 1
            line += content.count("\n", i, min(j, n))
            i = j + 1
            continue
        elif ch in "([{":
            stack.append((ch, line))
        elif ch in ")]}":
            if not stack or stack[-1][0] != PAIRS[ch]:
                return [Issue("warning", f"unexpected '{ch}'", line, None, "delimiters")]
            stack.pop()
        i += 1
    if stack:
        opener, opened_at = stack[-1]
        return [Issue("warning", f"'{opener}' opened here is never closed", opened_at, None, "delimiters")]
    return []
