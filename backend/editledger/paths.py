"""Workspace path normalisation.

Agents send paths produced by an LLM, so they arrive in every shape: "./src/app.py",
"src//app.py", "/etc/passwd", "../../secrets". Every path is normalised to one
canonical relative form before it touches storage, and anything that could escape
the workspace is rejected.
"""

from __future__ import annotations

import re

from .errors import ValidationError

MAX_PATH_LENGTH = 200
_ALLOWED_CHARS = re.compile(r"^[A-Za-z0-9._\-/@+ ]+$")


def normalize_path(raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValidationError("INVALID_PATH", "path must be a non-empty string")

    path = raw.strip()
    if "\x00" in path or "\\" in path:
        raise ValidationError("INVALID_PATH", "path may not contain NUL bytes or backslashes", {"path": raw})
    if path.startswith("/") or path.startswith("~"):
        raise ValidationError("INVALID_PATH", "path must be relative to the workspace root", {"path": raw})

    parts: list[str] = []
    for segment in path.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            raise ValidationError("INVALID_PATH", "path may not traverse outside the workspace", {"path": raw})
        if segment != segment.strip():
            raise ValidationError("INVALID_PATH", "path segments may not start or end with spaces", {"path": raw})
        parts.append(segment)

    normalized = "/".join(parts)
    if not normalized:
        raise ValidationError("INVALID_PATH", "path must name a file", {"path": raw})
    if len(normalized) > MAX_PATH_LENGTH:
        raise ValidationError("INVALID_PATH", f"path is longer than {MAX_PATH_LENGTH} characters", {"path": raw})
    if not _ALLOWED_CHARS.match(normalized):
        raise ValidationError(
            "INVALID_PATH",
            "path may only contain letters, digits, spaces and . _ - / @ +",
            {"path": raw},
        )
    return normalized
