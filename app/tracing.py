"""Request-local stage collection. Only structured metadata crosses the storage boundary."""

import json
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path
from time import perf_counter
from uuid import uuid4

import httpx

from app.db.models import Span
from app.services.rag_provider_errors import RagProviderError


@dataclass
class Capture:
    trace_id: str
    root_id: str = field(default_factory=lambda: uuid4().hex)
    spans: list[Span] = field(default_factory=list)
    failures: list[tuple[Exception, Span]] = field(default_factory=list)

    def failure_reason(self, error: BaseException | None) -> str | None:
        """Why a system error happened: the reason recorded where it, or the error behind it, was first seen.

        An attempt that recovered raised a different error, so it is never mistaken for the final cause.
        Stages that ended in a refusal or a denial are skipped, because they would contradict a system error.
        """
        seen: set[int] = set()
        while error is not None and id(error) not in seen:
            for failed, span in self.failures:
                if failed is error and span.status == "system_error" and span.reason:
                    return span.reason
            seen.add(id(error))
            error = error.__cause__ or (None if error.__suppress_context__ else error.__context__)
        return None

    def escaped_error(self) -> Exception | None:
        """The error that left the outermost stage last; None if an enclosing stage caught it and went on.

        Used when a framework has already turned the error into a response.
        """
        if self.failures and self.failures[-1][1].parent_span_id == self.root_id:
            return self.failures[-1][0]
        return None


_active: ContextVar[Capture | None] = ContextVar("capture", default=None)
_parent: ContextVar[str | None] = ContextVar("parent_span", default=None)
COST_PRECISION = 100
_PRICING = json.loads(Path(__file__).with_name("pricing.json").read_text(encoding="utf8"))


@contextmanager
def capture(trace_id: str):
    tree = Capture(trace_id)
    token = _active.set(tree)
    parent = _parent.set(tree.root_id)
    try:
        yield tree
    finally:
        _parent.reset(parent)
        _active.reset(token)


def _count(value):
    return value if type(value) is int and 0 <= value < 2**63 else None


def _price(span: Span) -> None:
    """Use only exact, effective provider/model/operation/unit matches."""
    for rate in _PRICING["rates"]:
        if (rate["provider"], rate["model"], rate["operation"], rate["unit"]) != (
            span.attributes["provider"], span.model_name, span.name, span.billing_unit
        ) or rate["effective"] > span.started_at.date().isoformat():
            continue
        span.price_version = _PRICING["version"]
        span.currency = rate["currency"]
        span.pricing_rates = dict(rate)
        # The default context rounds to 28 significant digits; per-call rounding would accumulate.
        with localcontext(prec=COST_PRECISION):
            if "per_unit" in rate and span.billed_units is not None:
                span.cost_amount = Decimal(rate["per_unit"]) * span.billed_units
            elif "per_input" in rate and None not in (span.input_tokens, span.output_tokens):
                span.cost_amount = (Decimal(rate["per_input"]) * span.input_tokens
                                    + Decimal(rate["per_output"]) * span.output_tokens)
        return


class Recording:
    def __init__(self, span: Span | None):
        self.span = span

    def mark(self, status: str, reason: str | None = None):
        if self.span is not None:
            self.span.status = status
            self.span.reason = reason

    def fail(self, reason: str):
        self.mark("permission_denied" if reason == "permission_denied" else "system_error", reason)

    def usage(self, input_tokens=None, output_tokens=None, total_tokens=None,
              billed_units=None, estimated=False):
        span = self.span
        if span is None:
            return
        span.input_tokens = _count(input_tokens)
        span.output_tokens = _count(output_tokens)
        span.total_tokens = _count(total_tokens)
        if span.total_tokens is None and None not in (span.input_tokens, span.output_tokens):
            span.total_tokens = _count(span.input_tokens + span.output_tokens)
        if span.total_tokens is not None and span.total_tokens < (span.input_tokens or 0) + (span.output_tokens or 0):
            # A contradictory total is unusable; keep the parts and enough detail to diagnose the provider.
            span.attributes["usage_anomaly"] = {
                "reason": "total_below_input_output", "reported_total_tokens": span.total_tokens}
            span.total_tokens = None
        if billed_units is None and span.billing_unit == "token":
            billed_units = span.total_tokens
        try:
            if billed_units is not None:
                units = Decimal(str(billed_units))
                if units.is_finite() and 0 <= units < 10**12:
                    span.billed_units = units
        except InvalidOperation:
            pass
        if any(v is not None for v in (
            span.input_tokens, span.output_tokens, span.total_tokens, span.billed_units
        )):
            span.attributes["usage_kind"] = "estimated" if estimated else "actual"


def _reason(error: Exception, span: Span):
    if type(error).__name__ == "DeadlineExceeded":
        return "model_timeout"
    if isinstance(error, (TimeoutError, httpx.TimeoutException)) or (
        isinstance(error, RagProviderError) and error.args[:1] == ("rag_provider_timeout",)
    ):
        return "model_timeout"
    if isinstance(error, PermissionError) or getattr(error, "status_code", None) in (401, 403):
        return "permission_denied"
    if span.kind == "model_call" or isinstance(error, RagProviderError):
        return "external_service_error"
    return "parse_failure" if span.name == "parsing" else "stage_error"


@contextmanager
def stage(name: str, *, kind: str = "stage"):
    tree = _active.get()
    if tree is None:
        yield Recording(None)
        return
    span = Span(trace_id=tree.trace_id, span_id=uuid4().hex, parent_span_id=_parent.get(),
                name=name, kind=kind, status="success", started_at=datetime.now(UTC),
                retry_index=0)
    tree.spans.append(span)
    parent = _parent.set(span.span_id)
    start = perf_counter()
    recording = Recording(span)
    try:
        yield recording
    except Exception as error:
        if span.reason is None:
            recording.fail(_reason(error, span))
        tree.failures.append((error, span))
        raise
    finally:
        span.duration_ms = (perf_counter() - start) * 1000
        _parent.reset(parent)


@contextmanager
def model_call(provider: str, model_name: str, operation: str,
               billing_unit: str = "token", retry_index: int = 0):
    with stage(operation, kind="model_call") as call:
        span = call.span
        if span is not None:
            span.model_name = model_name if re.fullmatch(r"[\w./:@-]{1,120}", model_name or "") else None
            span.retry_index = retry_index
            span.billing_unit = billing_unit
            span.attributes = {"provider": provider, "usage_kind": "unknown"}
        try:
            yield call
        finally:
            if span is not None:
                _price(span)
