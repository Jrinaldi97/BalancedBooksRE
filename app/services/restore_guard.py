"""Local single-company API gate while SQLite replaces a desktop book.

Count complete ASGI requests, including background tasks. A restore may
only begin when its own authenticated request is the sole activity. This
process-local gate does not implement multi-worker server maintenance.
"""

from contextlib import contextmanager
from threading import Lock

from fastapi import HTTPException
from fastapi.responses import JSONResponse


class DesktopRestoreGate:
    def __init__(self):
        self._lock = Lock()
        self._requests = 0
        self._restoring = False

    @contextmanager
    def replace(self):
        with self._lock:
            if self._requests > 1 or self._restoring:
                raise HTTPException(
                    409,
                    detail={
                        "code": "company_busy",
                        "message": "Finish active company requests before restoring.",
                    },
                )
            self._restoring = True
        try:
            yield
        finally:
            with self._lock:
                self._restoring = False

    async def serve(self, app, scope, receive, send):
        if scope["type"] != "http" or not scope.get("path", "").startswith("/api/"):
            return await app(scope, receive, send)
        with self._lock:
            busy = self._restoring
            if not busy:
                self._requests += 1
        if busy:
            response = JSONResponse(
                {"detail": "A backup is being restored. Try again shortly."},
                status_code=503,
                headers={"Retry-After": "2"},
            )
            return await response(scope, receive, send)
        try:
            return await app(scope, receive, send)
        finally:
            with self._lock:
                self._requests -= 1


desktop_gate = DesktopRestoreGate()


class RestoreMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        return await desktop_gate.serve(self.app, scope, receive, send)
