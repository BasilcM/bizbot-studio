"""One error shape for the whole app, so the UI can always show a friendly dialog.

Every error response looks like:
    {"error": {"code": "missing_dependency", "message": "...", "hint": "...",
               "fix": {"type": "install", "feature": "pdf"} | null, "error_id": "e-..."}}

Unexpected exceptions never leak a stack trace to the browser: they are logged with an
error id the admin can look up, and the user sees a calm message instead.
"""
from __future__ import annotations

import logging
import secrets
import threading
import time
import traceback
from collections import deque

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

log = logging.getLogger("bizbot")


class AppError(Exception):
    def __init__(self, code: str, message: str, *, hint: str = "", status: int = 400,
                 fix: dict | None = None):
        super().__init__(message)
        self.code, self.message, self.hint, self.status, self.fix = code, message, hint, status, fix


class ErrorLog:
    """The last 200 errors, for the admin's System health page and for AI diagnosis."""

    def __init__(self):
        self._items: deque[dict] = deque(maxlen=200)
        self._lock = threading.Lock()

    def add(self, **e) -> dict:
        e.setdefault("error_id", "e-" + secrets.token_hex(4))
        e["ts"] = time.time()
        with self._lock:
            self._items.appendleft(e)
        return e

    def get(self, error_id: str) -> dict | None:
        with self._lock:
            return next((e for e in self._items if e["error_id"] == error_id), None)

    def recent(self, n: int = 50) -> list[dict]:
        with self._lock:
            return [{k: v for k, v in e.items() if k != "trace"} for e in list(self._items)[:n]]


FRIENDLY_HTTP = {
    400: ("bad_request", "That request couldn't be completed."),
    401: ("unauthorized", "Please sign in again."),
    403: ("forbidden", "You don't have permission to do that."),
    404: ("not_found", "We couldn't find that."),
    409: ("conflict", "That was already changed by someone else."),
    413: ("too_large", "That file is too large."),
    429: ("rate_limited", "Too many requests. Please wait a moment and try again."),
    502: ("provider_error", "The AI provider didn't respond as expected."),
}


def install_handlers(app: FastAPI, errors: ErrorLog) -> None:
    def body(code, message, hint="", fix=None, error_id=None, status=400):
        payload = {"code": code, "message": message, "hint": hint, "fix": fix}
        if error_id:
            payload["error_id"] = error_id
        # keep FastAPI's "detail" too, so existing clients and tests keep working
        return JSONResponse({"error": payload, "detail": message}, status_code=status)

    @app.exception_handler(AppError)
    async def app_error(request: Request, e: AppError):
        rec = errors.add(code=e.code, message=e.message, hint=e.hint, fix=e.fix, path=request.url.path)
        return body(e.code, e.message, e.hint, e.fix, rec["error_id"], e.status)

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, e: HTTPException):
        code, default = FRIENDLY_HTTP.get(e.status_code, ("error", "Something went wrong."))
        message = e.detail if isinstance(e.detail, str) else default
        if e.status_code >= 500:
            errors.add(code=code, message=message, path=request.url.path)
        return body(code, message, status=e.status_code)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, e: RequestValidationError):
        parts = []
        for err in e.errors()[:5]:
            field = ".".join(str(x) for x in err.get("loc", [])[1:]) or "input"
            parts.append(f"{field}: {err.get('msg', 'invalid value')}")
        return body("invalid_input", "Some of the information isn't valid.", "; ".join(parts), status=422)

    @app.exception_handler(Exception)
    async def unexpected(request: Request, e: Exception):
        rec = errors.add(code="internal", message=f"{type(e).__name__}: {str(e)[:300]}",
                         path=request.url.path, trace=traceback.format_exc()[-4000:])
        log.exception("unhandled error %s on %s", rec["error_id"], request.url.path)
        return body("internal", "Something went wrong on our side. The app is still running.",
                    f"Share this id with your admin if it keeps happening: {rec['error_id']}",
                    {"type": "diagnose"}, rec["error_id"], 500)
