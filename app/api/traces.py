from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import select

from app.auth.context import CurrentUser, get_current_user
from app.db.models import Span, Trace
from app.db.session import SessionFactory
from app.tracing import stage


def require_trace_admin(user: Annotated[CurrentUser, Depends(get_current_user)]) -> None:
    with stage("authorization"):
        if "ADMIN" not in user.role_ids:
            raise HTTPException(403, "Trace administration permission is required.")


router = APIRouter(prefix="/api/traces", tags=["traces"], dependencies=[Depends(require_trace_admin)])
_http = select(Trace).where(
    Trace.method.is_not(None), Trace.path.is_not(None), Trace.status_code.is_not(None)
)


class TimedRecord(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    started_at: datetime
    duration_ms: float
    status: str
    reason: str | None

    @field_validator("started_at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


class TraceSummary(TimedRecord):
    trace_id: str
    method: str
    path: str
    status_code: int


class SpanView(TimedRecord):
    span_id: str
    parent_span_id: str | None
    name: str
    kind: str
    retry_index: int
    model_name: str | None
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    billing_unit: str | None
    billed_units: Decimal | None
    cost_amount: Decimal | None
    currency: str | None
    price_version: str | None
    usage_kind: str = "none"


class TraceDetail(TraceSummary):
    spans: list[SpanView]
    total_tokens: int | None
    cost_amount: Decimal | None
    currency: str | None


@router.get("")
def list_traces(request: Request, limit: Annotated[int, Query(ge=1, le=100)] = 50) -> list[TraceSummary]:
    factory = getattr(request.app.state, "trace_session_factory", SessionFactory)
    query = _http.order_by(Trace.started_at.desc(), Trace.trace_id.desc()).limit(limit)
    with factory() as session:
        return [TraceSummary.model_validate(trace) for trace in session.scalars(query)]


@router.get("/{trace_id}")
def get_trace(request: Request, trace_id: str) -> TraceDetail:
    factory = getattr(request.app.state, "trace_session_factory", SessionFactory)
    with factory() as session:
        trace = session.scalar(_http.where(Trace.trace_id == trace_id))
        if trace is None:
            raise HTTPException(404, "Trace not found.")
        query = select(Span).where(Span.trace_id == trace_id).order_by(Span.started_at)
        spans = []
        # SQLite timestamps may tie even for a parent and child on Windows.
        rows = sorted(session.scalars(query), key=lambda s: (s.attributes or {}).get("position", 0))
        for row in rows:
            view = SpanView.model_validate(row)
            if row.kind == "model_call":
                view.usage_kind = (row.attributes or {}).get("usage_kind", "unknown")
            spans.append(view)

        calls = [s for s in spans if s.kind == "model_call"]
        tokens = [s.total_tokens for s in calls if s.billing_unit == "token" or s.total_tokens is not None]
        currencies = {s.currency for s in calls}
        currency = currencies.pop() if len(currencies) == 1 else None
        known_cost = not calls or (currency and all(s.cost_amount is not None for s in calls))
        return TraceDetail(
            **TraceSummary.model_validate(trace).model_dump(),
            spans=spans,
            total_tokens=None if None in tokens else sum(tokens),
            currency=currency,
            cost_amount=sum((s.cost_amount for s in calls), Decimal(0)) if known_cost else None,
        )
