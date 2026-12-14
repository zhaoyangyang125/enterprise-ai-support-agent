from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel
from sqlalchemy import select

from app.api.documents import require_document_admin
from app.db.models import Trace
from app.db.session import SessionFactory


router = APIRouter(prefix="/api/traces", tags=["traces"])


class TraceSummary(BaseModel):
    trace_id: str
    method: str
    path: str
    status_code: int
    started_at: datetime
    duration_ms: float


@router.get("", dependencies=[Depends(require_document_admin)])
def list_traces(
    request: Request,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> list[TraceSummary]:
    """Returns recent persisted requests for an administrator."""

    factory = getattr(request.app.state, "trace_session_factory", SessionFactory)
    query = (
        select(Trace)
        .where(Trace.method.is_not(None), Trace.path.is_not(None), Trace.status_code.is_not(None))
        .order_by(Trace.started_at.desc(), Trace.trace_id.desc())
        .limit(limit)
    )
    with factory() as session:
        return [
            TraceSummary(
                trace_id=trace.trace_id,
                method=trace.method,
                path=trace.path,
                status_code=trace.status_code,
                started_at=trace.started_at.replace(tzinfo=UTC)
                if trace.started_at.tzinfo is None
                else trace.started_at.astimezone(UTC),
                duration_ms=trace.duration_ms,
            )
            for trace in session.scalars(query)
        ]
