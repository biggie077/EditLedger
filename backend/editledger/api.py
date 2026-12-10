"""FastAPI HTTP layer. Thin by design: parse HTTP, call the engine, map errors.

Run locally (from backend/):  uvicorn editledger.api:create_app --factory --reload
"""

from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from collections import defaultdict, deque
from pathlib import Path

from fastapi import Body, FastAPI, Header, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from .demo import run_demo
from .engine import HTTP_STATUS_FOR_REPORT, EditLedger
from .errors import EditLedgerError, LimitExceeded, RateLimited
from .store import Database

log = logging.getLogger("editledger.api")

MAX_BODY_BYTES = int(os.getenv("EDITLEDGER_MAX_BODY_BYTES", str(2 * 1024 * 1024)))
CREATE_LIMIT_PER_MINUTE = int(os.getenv("EDITLEDGER_CREATE_LIMIT_PER_MINUTE", "20"))
TRUST_PROXY = os.getenv("EDITLEDGER_TRUST_PROXY", "0") == "1"  # only trust X-Forwarded-For behind a known proxy
FRONTEND_DIR = Path(os.getenv("EDITLEDGER_FRONTEND_DIR", Path(__file__).resolve().parents[2] / "frontend"))

TX_EXAMPLE = {
    "agent_id": "builder-agent",
    "base_seq": 3,
    "message": "Rename handler",
    "match_policy": "fuzzy",
    "edits": [{"op": "replace", "path": "backend/server.py", "search": "def list_todos():", "replace": "def get_todos():"}],
}


class SlidingWindowLimiter:
    """Per-client limit on expensive creates (workspaces, demo runs). In-process only."""

    def __init__(self, limit: int, window_s: float = 60.0):
        self.limit, self.window = limit, window_s
        self._hits: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, key: str) -> None:
        now = time.monotonic()
        with self._lock:
            hits = self._hits[key]
            while hits and now - hits[0] > self.window:
                hits.popleft()
            if len(hits) >= self.limit:
                raise RateLimited("RATE_LIMITED", "too many workspaces created; try again in a minute")
            hits.append(now)


def _bearer(authorization: str | None) -> str | None:
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return None


def create_app(db_path: str | None = None) -> FastAPI:
    logging.basicConfig(level=os.getenv("EDITLEDGER_LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s")
    db_path = db_path or os.getenv("EDITLEDGER_DB", "data/editledger.db")
    ledger = EditLedger(Database(db_path))
    limiter = SlidingWindowLimiter(CREATE_LIMIT_PER_MINUTE)

    app = FastAPI(
        title="EditLedger API",
        version="1.0.0",
        description="Transactional, validated, rollback-able file edits for AI coding agents.",
    )
    app.state.ledger = ledger
    origins = [o for o in os.getenv("EDITLEDGER_CORS_ORIGINS", "").split(",") if o]
    if origins:
        app.add_middleware(CORSMiddleware, allow_origins=origins, allow_methods=["*"], allow_headers=["*"])

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        request_id = request.headers.get("x-request-id") or uuid.uuid4().hex[:12]
        length = request.headers.get("content-length")
        if length and length.isdigit() and int(length) > MAX_BODY_BYTES:
            err = LimitExceeded("BODY_TOO_LARGE", f"request body exceeds {MAX_BODY_BYTES} bytes")
            return JSONResponse({"error": err.to_dict()}, status_code=err.status, headers={"x-request-id": request_id})
        started = time.perf_counter()
        response = await call_next(request)
        if request.url.path.startswith("/api/"):
            log.info(
                "request id=%s %s %s -> %d (%.1f ms)",
                request_id, request.method, request.url.path, response.status_code, (time.perf_counter() - started) * 1000,
            )
        response.headers["x-request-id"] = request_id
        return response

    @app.exception_handler(EditLedgerError)
    async def handle_domain_error(_request: Request, exc: EditLedgerError):
        return JSONResponse({"error": exc.to_dict()}, status_code=exc.status)

    @app.exception_handler(Exception)
    async def handle_unexpected(_request: Request, exc: Exception):
        log.exception("unhandled error: %s", exc)
        return JSONResponse({"error": {"code": "INTERNAL", "message": "internal server error", "details": {}}}, status_code=500)

    def client_key(request: Request) -> str:
        forwarded = request.headers.get("x-forwarded-for") if TRUST_PROXY else None
        return forwarded.split(",")[0].strip() if forwarded else (request.client.host if request.client else "unknown")

    # ------------------------------------------------------------------ routes

    @app.get("/api/health")
    def health():
        return {"status": "ok"}

    @app.post("/api/demo", status_code=201)
    def create_demo(request: Request):
        limiter.check(client_key(request))
        return run_demo(ledger)

    @app.post("/api/workspaces", status_code=201)
    def create_workspace(request: Request, body: dict = Body(..., examples=[{"name": "my-app", "files": {"app.py": "print('hi')\n"}}])):
        limiter.check(client_key(request))
        return ledger.create_workspace(body)

    @app.get("/api/workspaces/{workspace_id}")
    def get_workspace(workspace_id: str):
        return ledger.get_workspace(workspace_id)

    @app.get("/api/workspaces/{workspace_id}/checkpoints")
    def list_checkpoints(workspace_id: str):
        return {"checkpoints": ledger.list_checkpoints(workspace_id)}

    @app.get("/api/workspaces/{workspace_id}/files")
    def list_files(workspace_id: str, seq: int | None = Query(None, ge=0)):
        return ledger.list_files(workspace_id, seq)

    @app.get("/api/workspaces/{workspace_id}/file")
    def read_file(workspace_id: str, path: str = Query(..., max_length=200), seq: int | None = Query(None, ge=0)):
        return ledger.read_file(workspace_id, path, seq)

    @app.get("/api/workspaces/{workspace_id}/diff")
    def diff(workspace_id: str, from_seq: int = Query(..., ge=0), to_seq: int = Query(..., ge=0)):
        return ledger.diff(workspace_id, from_seq, to_seq)

    @app.get("/api/workspaces/{workspace_id}/transactions")
    def list_transactions(workspace_id: str, limit: int = Query(100, ge=1, le=500)):
        return {"transactions": ledger.list_transactions(workspace_id, limit)}

    @app.get("/api/workspaces/{workspace_id}/transactions/{tx_id}")
    def get_transaction(workspace_id: str, tx_id: str):
        return ledger.get_transaction(workspace_id, tx_id)

    @app.post("/api/workspaces/{workspace_id}/transactions")
    def submit_transaction(
        workspace_id: str,
        body: dict = Body(..., examples=[TX_EXAMPLE]),
        authorization: str | None = Header(None),
        idempotency_key: str | None = Header(None),
    ):
        report = ledger.submit(workspace_id, _bearer(authorization), body, idempotency_key)
        status = 200 if report.get("idempotent_replay") and report["status"] == "committed" else HTTP_STATUS_FOR_REPORT[report["status"]]
        return JSONResponse(report, status_code=status)

    @app.post("/api/workspaces/{workspace_id}/rollback", status_code=201)
    def rollback(workspace_id: str, body: dict = Body(..., examples=[{"target_seq": 2}]), authorization: str | None = Header(None)):
        return ledger.rollback(workspace_id, _bearer(authorization), body)

    @app.get("/api/workspaces/{workspace_id}/metrics")
    def metrics(workspace_id: str):
        return ledger.metrics(workspace_id)

    if FRONTEND_DIR.is_dir():
        app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")
    return app

