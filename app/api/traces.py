from datetime import UTC, datetime
from decimal import Decimal, localcontext
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, PlainSerializer, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.context import CurrentUser, get_current_user
from app.db.models import Span, Trace
from app.db.session import SessionFactory
from app.tracing import COST_PRECISION, stage

# str() would turn small amounts into exponents such as 7.5E-8.
Cost = Annotated[Decimal, PlainSerializer(lambda value: f"{value:f}", return_type=str)]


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
    cost_amount: Cost | None
    currency: str | None
    price_version: str | None
    usage_kind: str = "none"


class KnownCost(BaseModel):
    currency: str
    amount: str


class TraceDetail(TraceSummary):
    """Totals are null when any call is unknown; the known subtotals are reported separately."""

    spans: list[SpanView]
    total_tokens: int | None
    known_total_tokens: int
    unknown_token_calls: int
    cost_amount: Cost | None
    currency: str | None
    known_costs: list[KnownCost]
    unknown_cost_calls: int


def trace_detail_fields(session: Session, trace_id: str) -> dict[str, Any]:
    """Spans, usage and costs of one trace; shared by request history and the evaluation dashboard."""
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
    # Calls billed by page or search report no tokens by design, so they are not unknown.
    tokens = [s.total_tokens for s in calls if s.billing_unit == "token" or s.total_tokens is not None]
    known_tokens = [count for count in tokens if count is not None]
    costs: dict[str, Decimal] = {}
    unknown_costs = 0
    with localcontext(prec=COST_PRECISION):
        for call in calls:
            if call.cost_amount is None or not call.currency:
                unknown_costs += 1
            else:
                costs[call.currency] = costs.get(call.currency, Decimal(0)) + call.cost_amount
    currencies = {s.currency for s in calls}
    currency = currencies.pop() if len(currencies) == 1 else None
    return dict(
        spans=spans,
        total_tokens=sum(known_tokens) if len(known_tokens) == len(tokens) else None,
        known_total_tokens=sum(known_tokens),
        unknown_token_calls=len(tokens) - len(known_tokens),
        currency=currency,
        cost_amount=None if unknown_costs or len(costs) > 1 else next(iter(costs.values()), Decimal(0)),
        known_costs=[KnownCost(currency=code, amount=f"{costs[code]:f}") for code in sorted(costs)],
        unknown_cost_calls=unknown_costs,
    )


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
        return TraceDetail(
            **TraceSummary.model_validate(trace).model_dump(), **trace_detail_fields(session, trace_id))
