"""Optional request correlation for service-to-service experiments."""

import json
import re
from contextvars import ContextVar
from pathlib import Path
from threading import Lock
from time import perf_counter
from uuid import uuid4

REQUEST_ID = ContextVar("request_id", default=None)
ID_PATTERN = re.compile(r"[0-9a-f]{32}")


def downstream_headers():
    request_id = REQUEST_ID.get()
    return {"X-Request-ID": request_id} if request_id else {}


def install_tracing(app, service, path):
    output = Path(path)
    app.state.trace_write_errors = 0
    lock = Lock()

    @app.middleware("http")
    async def capture_span(request, call_next):
        if request.url.path in {"/metrics", "/health/ready", "/health/live"}:
            return await call_next(request)
        incoming = request.headers.get("X-Request-ID", "")
        request_id = incoming if ID_PATTERN.fullmatch(incoming) else uuid4().hex
        token = REQUEST_ID.set(request_id)
        started = perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            response.headers["X-Request-ID"] = request_id
            return response
        finally:
            REQUEST_ID.reset(token)
            route = getattr(request.scope.get("route"), "path", "unmatched")
            span = {
                "request_id": request_id, "service": service, "method": request.method,
                "route": route, "status": status,
                "duration_ms": round((perf_counter() - started) * 1000, 3),
            }
            try:
                with lock, output.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(span, separators=(",", ":")) + "\n")
            except OSError:
                app.state.trace_write_errors += 1
