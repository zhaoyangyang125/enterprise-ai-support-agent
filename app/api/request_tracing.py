import asyncio
import logging
import sys
from concurrent.futures import Future, ThreadPoolExecutor
from threading import Lock
from datetime import UTC, datetime
from time import perf_counter
from uuid import uuid4

from fastapi import Request
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from starlette.datastructures import MutableHeaders
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.db.models import Span, Trace
from app.tracing import Capture, capture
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


_writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="trace-writer")
_pending_lock = Lock()
_pending: dict[sessionmaker, list[tuple[Trace, Capture, Future]]] = {}


def _write(factory: sessionmaker, batch: list[tuple[Trace, Capture, Future]]) -> None:
    try:
        with factory() as session:
            session.add_all(trace for trace, tree, _ in batch)
            session.flush()
            session.add_all(
                Span(
                    span_id=tree.root_id,
                    trace_id=trace.trace_id,
                    name="http.request",
                    kind="request",
                    status=trace.status,
                    reason=trace.reason,
                    started_at=trace.started_at,
                    duration_ms=trace.duration_ms,
                )
                for trace, tree, _ in batch
            )
            session.flush()
            # Parent spans are appended on entry, before their nested calls.
            for _, tree, _ in batch:
                for position, span in enumerate(tree.spans, start=1):
                    span.attributes = {**(span.attributes or {}), "position": position}
                    session.add(span)
            session.commit()
    except Exception as error:
        if len(batch) > 1 and not isinstance(error, OperationalError):
            # One rejected row must not discard its neighbours. A locked database would fail every retry.
            for item in batch:
                _write(factory, [item])
            return
        for trace, tree, _ in batch:
            _LOGGER.error(
                "api_trace_persistence_failed trace_id=%s error_type=%s",
                trace.trace_id, type(error).__name__,
            )


def _flush_batch(factory: sessionmaker) -> None:
    # Detaching the batch lets new arrivals schedule the next write.
    with _pending_lock:
        batch = _pending.pop(factory)
    try:
        _write(factory, batch)
    finally:
        for _, _, done in batch:
            if done.set_running_or_notify_cancel():
                done.set_result(None)


async def _save_request_trace(scope: Scope, trace: Trace, tree: Capture) -> None:
    _LOGGER.info(
        "api_request trace_id=%s method=%s path=%s status_code=%d duration_ms=%.3f",
        trace.trace_id,
        trace.method,
        trace.path,
        trace.status_code,
        trace.duration_ms,
    )
    factory = getattr(scope["app"].state, "trace_session_factory", TraceWriter)
    done = Future()
    with _pending_lock:
        pending = _pending.setdefault(factory, [])
        if len(pending) >= 512:
            _LOGGER.error("api_trace_persistence_failed trace_id=%s error_type=QueueFull", trace.trace_id)
            return
        pending.append((trace, tree, done))
        if len(pending) == 1:
            _writer.submit(_flush_batch, factory)
    await asyncio.wrap_future(done)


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
        error: BaseException | None = None

        async def send_with_trace_id(message: Message) -> None:
            nonlocal status_code, error
            if message["type"] == "http.response.start":
                status_code = message["status"]
                # Starlette sends an error response while still handling the exception that caused it.
                error = sys.exc_info()[1]
                MutableHeaders(scope=message)[TRACE_HEADER] = trace_id
            await send(message)

        try:
            with capture(trace_id) as tree:
                await self.app(scope, receive, send_with_trace_id)
        except Exception as exception:
            failed = True
            error = exception
            raise
        finally:
            status, reason = _outcome(
                status_code, failed, scope["state"].get("evidence_refused", False)
            )
            if status_code == 422 and scope["state"].get("missing_identity"):
                status, reason = "permission_denied", "permission_denied"
            elif status == "system_error":
                reason = tree.failure_reason(error) or reason
            method = scope["method"]
            await _save_request_trace(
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
                tree,
            )


async def unhandled_error_response(request: Request, _error: Exception) -> PlainTextResponse:
    """Adds correlation when Starlette generates a response outside user middleware."""

    trace_id = getattr(request.state, "trace_id", None)
    headers = {TRACE_HEADER: trace_id} if trace_id else None
    return PlainTextResponse("Internal Server Error", status_code=500, headers=headers)
