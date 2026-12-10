"""In-browser entry point used by the static live demo (via Pyodide / WebAssembly).

The demo page loads this same Python package into the browser and calls the engine
through `call(method, args_json)`. Responses mirror the HTTP API (same JSON bodies,
same status codes), so the frontend has one code path for both transports. Data
lives in an in-memory SQLite database and disappears when the tab is closed.
"""

from __future__ import annotations

import json
import traceback

from .demo import run_demo
from .engine import HTTP_STATUS_FOR_REPORT, EditLedger
from .errors import EditLedgerError
from .store import Database

_ledger = EditLedger(Database(":memory:"))


def _submit(a):
    report = _ledger.submit(a["workspace_id"], a.get("token"), a["body"], a.get("idempotency_key"))
    return report, HTTP_STATUS_FOR_REPORT[report["status"]]


ROUTES = {
    "demo": lambda a: (run_demo(_ledger), 201),
    "createWorkspace": lambda a: (_ledger.create_workspace(a["body"]), 201),
    "getWorkspace": lambda a: (_ledger.get_workspace(a["workspace_id"]), 200),
    "checkpoints": lambda a: ({"checkpoints": _ledger.list_checkpoints(a["workspace_id"])}, 200),
    "files": lambda a: (_ledger.list_files(a["workspace_id"], a.get("seq")), 200),
    "file": lambda a: (_ledger.read_file(a["workspace_id"], a["path"], a.get("seq")), 200),
    "diff": lambda a: (_ledger.diff(a["workspace_id"], a["from_seq"], a["to_seq"]), 200),
    "transactions": lambda a: ({"transactions": _ledger.list_transactions(a["workspace_id"], a.get("limit", 100))}, 200),
    "submit": _submit,
    "rollback": lambda a: (_ledger.rollback(a["workspace_id"], a.get("token"), a["body"]), 201),
    "metrics": lambda a: (_ledger.metrics(a["workspace_id"]), 200),
}


def call(method: str, args_json: str) -> str:
    try:
        handler = ROUTES[method]
        data, status = handler(json.loads(args_json))
        return json.dumps({"status": status, "body": data})
    except EditLedgerError as exc:
        return json.dumps({"status": exc.status, "body": {"error": exc.to_dict()}})
    except Exception as exc:  # surface unexpected failures to the browser console
        traceback.print_exc()
        return json.dumps({"status": 500, "body": {"error": {"code": "INTERNAL", "message": str(exc), "details": {}}}})
