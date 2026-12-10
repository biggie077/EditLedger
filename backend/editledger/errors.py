"""Error types shared by the engine, the HTTP API and the in-browser bridge.

Two families:
- EditLedgerError: request-level failures (bad input, missing workspace, auth, limits).
  These map directly to HTTP status codes.
- EditRejected: a single edit inside a transaction could not be applied. The engine
  catches these and turns them into a structured, recorded transaction report so the
  calling agent gets actionable feedback instead of a bare 4xx.
"""

from __future__ import annotations


class EditLedgerError(Exception):
    status = 400

    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict:
        return {"code": self.code, "message": self.message, "details": self.details}


class ValidationError(EditLedgerError):
    status = 422


class NotFoundError(EditLedgerError):
    status = 404


class AuthError(EditLedgerError):
    status = 401


class ForbiddenError(EditLedgerError):
    status = 403


class ConflictError(EditLedgerError):
    status = 409


class LimitExceeded(EditLedgerError):
    status = 413


class RateLimited(EditLedgerError):
    status = 429


# Codes that mean "someone else changed the workspace underneath you".
CONFLICT_CODES = frozenset({"STALE_REGION", "STALE_FILE"})


class EditRejected(Exception):
    """Raised while planning a transaction when one edit cannot be applied safely."""

    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}

    @property
    def is_conflict(self) -> bool:
        return self.code in CONFLICT_CODES

    def to_dict(self) -> dict:
        return {"code": self.code, "message": self.message, "details": self.details}
