import logging
from datetime import UTC, datetime
from time import perf_counter
from uuid import uuid4

from fastapi import Request
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import MutableHeaders
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.db.models import Span, Trace
from app.db.session import DATABASE_URL, make_trace_writer

TraceWriter = make_trace_writer(DATABASE_URL)


_LOGGER = logging.getLogger("uvicorn.error.request_tracing")
_HTTP_METHODS = frozenset(
    {"CONNECT", "DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT", "TRACE"}
)
TRACE_HEADER = "X-Trace-ID"


def _outcome(status_code: int, failed: bool, refused: bool) -> tuple[str, str | None]:
    if failed:
        return "system_error", "unhandled_exception"
    if status_code in (401, 403):
        return "permission_denied", "permission_denied"
    if status_code in (408, 504):
        return "system_error", "timeout"
    if status_code >= 500:
        return "system_error", "server_error"
    if status_code == 422:
        return "system_error", "validation_error"
    if status_code >= 400:
        return "system_error", "http_request_error"
    if refused:
        return "refusal", "insufficient_evidence"
    return "success", None


def _save_request_trace(scope: Scope, trace: Trace) -> None:
    _LOGGER.info(
        "api_request trace_id=%s method=%s path=%s status_code=%d duration_ms=%.3f",
        trace.trace_id,
        trace.method,
        trace.path,
        trace.status_code,
        trace.duration_ms,
    )
    factory = getattr(scope["app"].state, "trace_session_factory", TraceWriter)
    try:
        with factory() as session:
            session.add(trace)
            session.flush()
            session.add(
                Span(
                    span_id=uuid4().hex,
                    trace_id=trace.trace_id,
                    name="http.request",
                    kind="request",
                    status=trace.status,
                    reason=trace.reason,
                    started_at=trace.started_at,
                    duration_ms=trace.duration_ms,
                )
            )
            session.commit()
    except Exception as error:
        _LOGGER.error(
            "api_trace_persistence_failed trace_id=%s error_type=%s",
            trace.trace_id,
            type(error).__name__,
        )


class RequestTracingMiddleware:
    """Correlates API responses, safe request logs and persisted request spans."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope["path"]
        root_path = scope.get("root_path", "")
        if root_path and path.startswith(f"{root_path}/"):
            path = path[len(root_path):]
        if path != "/api" and not path.startswith("/api/"):
            await self.app(scope, receive, send)
            return

        trace_id = uuid4().hex
        scope.setdefault("state", {})["trace_id"] = trace_id
        started_at = datetime.now(UTC)
        started = perf_counter()
        status_code = 500
        failed = False

        async def send_with_trace_id(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                MutableHeaders(scope=message)[TRACE_HEADER] = trace_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_trace_id)
        except Exception:
            failed = True
            raise
        finally:
            status, reason = _outcome(
                status_code, failed, scope["state"].get("evidence_refused", False)
            )
            method = scope["method"]
            await run_in_threadpool(
                _save_request_trace,
                scope,
                Trace(
                    trace_id=trace_id,
                    method=method if method in _HTTP_METHODS else "OTHER",
                    path=getattr(scope.get("route"), "path", None) or "/api/{unmatched_path}",
                    status_code=status_code,
                    status=status,
                    reason=reason,
                    started_at=started_at,
                    duration_ms=(perf_counter() - started) * 1000,
                ),
            )


async def unhandled_error_response(request: Request, _error: Exception) -> PlainTextResponse:
    """Adds correlation when Starlette generates a response outside user middleware."""

    trace_id = getattr(request.state, "trace_id", None)
    headers = {TRACE_HEADER: trace_id} if trace_id else None
    return PlainTextResponse("Internal Server Error", status_code=500, headers=headers)
