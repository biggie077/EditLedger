"""Request parsing and validation.

Done in plain Python (not Pydantic) on purpose: the engine is framework-agnostic and
also runs inside the browser through Pyodide, so validation has to live with the
engine rather than in the HTTP layer. The FastAPI app passes raw JSON bodies here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .errors import LimitExceeded, ValidationError
from .matcher import TIERS
from .paths import normalize_path

MAX_EDITS_PER_TRANSACTION = 50
MAX_FILE_BYTES = 256 * 1024
MAX_FILES_PER_WORKSPACE = 300
MAX_WORKSPACE_BYTES = 5 * 1024 * 1024
MAX_MESSAGE_LENGTH = 300
AGENT_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:\-]{1,64}$")
OPS = ("replace", "create", "write", "delete")


@dataclass
class Edit:
    op: str
    path: str
    search: str | None = None
    replace: str | None = None
    content: str | None = None
    occurrence: int | None = None
    replace_all: bool = False


@dataclass
class TransactionRequest:
    agent_id: str
    message: str
    edits: list[Edit]
    base_seq: int | None = None
    match_policy: str = "fuzzy"
    dry_run: bool = False
    raw: dict = field(default_factory=dict, repr=False)


def parse_transaction(body: object) -> TransactionRequest:
    data = _require_object(body, "body")
    agent_id = _agent_id(data.get("agent_id", "agent"))
    message = _message(data.get("message", ""))
    base_seq = data.get("base_seq")
    if base_seq is not None and (not isinstance(base_seq, int) or isinstance(base_seq, bool) or base_seq < 0):
        raise ValidationError("INVALID_FIELD", "base_seq must be a non-negative integer", {"field": "base_seq"})
    policy = data.get("match_policy", "fuzzy")
    if policy not in TIERS:
        raise ValidationError("INVALID_FIELD", f"match_policy must be one of {', '.join(TIERS)}", {"field": "match_policy"})
    dry_run = data.get("dry_run", False)
    if not isinstance(dry_run, bool):
        raise ValidationError("INVALID_FIELD", "dry_run must be a boolean", {"field": "dry_run"})

    edits_raw = data.get("edits")
    if not isinstance(edits_raw, list) or not edits_raw:
        raise ValidationError("INVALID_FIELD", "edits must be a non-empty list", {"field": "edits"})
    if len(edits_raw) > MAX_EDITS_PER_TRANSACTION:
        raise LimitExceeded("TOO_MANY_EDITS", f"a transaction may contain at most {MAX_EDITS_PER_TRANSACTION} edits")
    edits = [_parse_edit(e, i) for i, e in enumerate(edits_raw)]
    return TransactionRequest(agent_id, message, edits, base_seq, policy, dry_run, raw=data)


def parse_workspace_create(body: object) -> tuple[str, dict[str, str]]:
    data = _require_object(body, "body")
    name = data.get("name")
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80:
        raise ValidationError("INVALID_FIELD", "name must be 1-80 characters", {"field": "name"})
    files_raw = data.get("files", {})
    if not isinstance(files_raw, dict):
        raise ValidationError("INVALID_FIELD", "files must be an object of path -> content", {"field": "files"})
    if len(files_raw) > MAX_FILES_PER_WORKSPACE:
        raise LimitExceeded("TOO_MANY_FILES", f"a workspace may contain at most {MAX_FILES_PER_WORKSPACE} files")
    files: dict[str, str] = {}
    for raw_path, content in files_raw.items():
        path = normalize_path(raw_path)
        check_content(path, content, f"files[{raw_path!r}]")
        if path in files:
            raise ValidationError("DUPLICATE_PATH", f"{path} appears twice after normalisation", {"path": path})
        files[path] = content
    return name.strip(), files


def parse_rollback(body: object) -> tuple[int, str]:
    data = _require_object(body, "body")
    target = data.get("target_seq")
    if not isinstance(target, int) or isinstance(target, bool) or target < 0:
        raise ValidationError("INVALID_FIELD", "target_seq must be a non-negative integer", {"field": "target_seq"})
    return target, _agent_id(data.get("agent_id", "user"))


def check_content(path: str, content: object, field_name: str) -> None:
    if not isinstance(content, str):
        raise ValidationError("INVALID_FIELD", f"{field_name} must be a string", {"field": field_name})
    if "\x00" in content:
        raise ValidationError("BINARY_CONTENT", f"{path}: binary content is not supported", {"path": path})
    if len(content.encode("utf-8")) > MAX_FILE_BYTES:
        raise LimitExceeded("FILE_TOO_LARGE", f"{path} exceeds {MAX_FILE_BYTES // 1024} KB", {"path": path})


def _parse_edit(raw: object, index: int) -> Edit:
    where = f"edits[{index}]"
    data = _require_object(raw, where)
    op = data.get("op")
    if op not in OPS:
        raise ValidationError("INVALID_FIELD", f"{where}.op must be one of {', '.join(OPS)}", {"field": f"{where}.op"})
    path = normalize_path(data.get("path"))
    edit = Edit(op=op, path=path)

    if op == "replace":
        for key in ("search", "replace"):
            if not isinstance(data.get(key), str):
                raise ValidationError("INVALID_FIELD", f"{where}.{key} must be a string", {"field": f"{where}.{key}"})
        edit.search, edit.replace = data["search"], data["replace"]
        if len(edit.search.encode("utf-8")) > MAX_FILE_BYTES or len(edit.replace.encode("utf-8")) > MAX_FILE_BYTES:
            raise LimitExceeded("FILE_TOO_LARGE", f"{where}: search/replace text is too large")
        occurrence = data.get("occurrence")
        if occurrence is not None and (not isinstance(occurrence, int) or isinstance(occurrence, bool) or occurrence < 1):
            raise ValidationError("INVALID_FIELD", f"{where}.occurrence must be a positive integer", {"field": f"{where}.occurrence"})
        replace_all = data.get("replace_all", False)
        if not isinstance(replace_all, bool):
            raise ValidationError("INVALID_FIELD", f"{where}.replace_all must be a boolean", {"field": f"{where}.replace_all"})
        if occurrence is not None and replace_all:
            raise ValidationError("INVALID_FIELD", f"{where}: occurrence and replace_all are mutually exclusive")
        edit.occurrence, edit.replace_all = occurrence, replace_all
    elif op in ("create", "write"):
        check_content(path, data.get("content"), f"{where}.content")
        edit.content = data["content"]
    return edit


def _require_object(value: object, name: str) -> dict:
    if not isinstance(value, dict):
        raise ValidationError("INVALID_BODY", f"{name} must be a JSON object")
    return value


def _agent_id(value: object) -> str:
    if not isinstance(value, str) or not AGENT_ID_PATTERN.match(value):
        raise ValidationError("INVALID_FIELD", "agent_id must be 1-64 characters of letters, digits, . _ : -", {"field": "agent_id"})
    return value


def _message(value: object) -> str:
    if not isinstance(value, str):
        raise ValidationError("INVALID_FIELD", "message must be a string", {"field": "message"})
    value = value.strip()
    if len(value) > MAX_MESSAGE_LENGTH:
        raise ValidationError("INVALID_FIELD", f"message is longer than {MAX_MESSAGE_LENGTH} characters", {"field": "message"})
    return value or "(no message)"
