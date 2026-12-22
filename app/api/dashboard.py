"""管理员评测仪表盘：以只读方式读取独立评测数据库。 / Administrator dashboard, reading the separate evaluation database read-only.

The database is chosen on the server with EVALUATION_TRACE_DB. Every number comes from recorded evaluation traces;
no answer-quality metric is reported, because the recorded cases have not been graded.
"""

import logging
import math
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import create_engine, func, inspect, select
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.api.traces import Cost, KnownCost, TraceDetail, require_trace_admin, trace_detail_fields
from app.db import session as app_session
from app.db.models import EvaluationResult, EvaluationRun, Span, Trace
from app.evaluation.trace_recorder import _TABLES, TraceDatabaseError, _load, _usage

_LOGGER = logging.getLogger("uvicorn.error.dashboard")
LISTED_BATCHES = 100
MINIMUM_P95_SAMPLES = 50
JAPAN = timezone(timedelta(hours=9))
OUTCOMES = ("success", "refusal", "permission_denied", "system_error")
# Raised while a row with a malformed date, JSON value or configuration is being read.
_DAMAGED_RECORD = (ValueError, TypeError, AttributeError)

router = APIRouter(prefix="/api/dashboard", tags=["dashboard"], dependencies=[Depends(require_trace_admin)])


class BatchSummary(BaseModel):
    run_id: str
    source: str
    dataset: str
    status: str
    run_mode: str
    search_mode: str | None
    code_version: str
    started_at: datetime
    finished_at: datetime | None
    cases: int


class BatchList(BaseModel):
    """Damaged batches are counted, so that they neither hide the others nor disappear silently."""

    configured: bool
    batches: list[BatchSummary]
    unreadable: int = 0


class Period(BaseModel):
    start: datetime
    end: datetime


class Latency(BaseModel):
    """P95 is withheld when there are too few requests for it to mean anything."""

    p95_ms: float | None
    samples: int
    minimum_samples: int = MINIMUM_P95_SAMPLES


class CaseSummary(BaseModel):
    trace_id: str
    case_id: str
    repetition: int
    status: str
    reason: str | None
    started_at: datetime
    duration_ms: float


class UsageTotals(BaseModel):
    """Totals are null when any call is unknown, exactly as in the trace detail."""

    model_calls: int
    total_tokens: int | None
    known_total_tokens: int
    known_token_calls: int
    unknown_token_calls: int
    cost_amount: str | None
    currency: str | None
    known_costs: list[KnownCost]
    unknown_cost_calls: int


class Dashboard(UsageTotals):
    """All cases are returned, newest first, so that every number can be traced to its requests."""

    batch: BatchSummary
    period: Period | None
    requests: int
    outcomes: dict[str, int]
    refusal_rate: float | None
    latency: Latency
    cases: list[CaseSummary]


class ModelCall(BaseModel):
    span_id: str
    trace_id: str
    case_id: str
    repetition: int
    operation: str
    status: str
    reason: str | None
    retry_index: int
    started_at: datetime
    usage_kind: str
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    billing_unit: str | None
    billed_units: Cost | None
    cost_amount: Cost | None
    currency: str | None
    price_version: str | None


class UsageGroup(UsageTotals):
    """The calls of one model on one Japanese calendar day."""

    date: date
    provider: str | None
    model: str | None
    retries: int
    calls: list[ModelCall]


class UsageReport(UsageTotals):
    batch: BatchSummary
    retries: int
    groups: list[UsageGroup]


class OutcomeGroup(BaseModel):
    status: str
    reason: str | None
    cases: list[CaseSummary]


class StageReason(BaseModel):
    """A reason recorded inside requests; it says nothing about how they ended, so their outcomes are listed too."""

    stage: str
    kind: str
    status: str
    reason: str
    occurrences: int
    outcomes: dict[str, int]
    cases: list[CaseSummary]


class ErrorReport(BaseModel):
    """Groups count every unsuccessful request once, by its final outcome. Stage reasons are never added to them."""

    batch: BatchSummary
    requests: int
    outcomes: dict[str, int]
    groups: list[OutcomeGroup]
    stage_reasons: list[StageReason]


class EvaluationCase(BaseModel):
    batch_id: str
    source: str
    case_id: str
    repetition: int


class EvaluationTraceDetail(TraceDetail):
    """The trace of an evaluation case; it never came through HTTP."""

    method: str | None
    path: str | None
    status_code: int | None
    evaluation: EvaluationCase


def nearest_rank_p95(durations: list[float]) -> float:
    return sorted(durations)[math.ceil(0.95 * len(durations)) - 1]


def _open_read_only(path: Path) -> Engine:
    """业务数据库和含其他表的数据库一律拒绝。 / Refuses the application database and any database with other tables."""

    business = make_url(app_session.DATABASE_URL).database
    if business and path.resolve() == Path(business).resolve():
        raise TraceDatabaseError("the application database holds no evaluation traces")
    address = path.resolve().as_uri() + "?mode=ro"

    def connect() -> sqlite3.Connection:
        connection = sqlite3.connect(address, uri=True, check_same_thread=False)
        # One read transaction per connection: a case saved meanwhile must not look like a mismatch.
        connection.execute("BEGIN")
        return connection

    engine = create_engine("sqlite://", poolclass=NullPool, creator=connect)
    if set(inspect(engine).get_table_names()) != {table.name for table in _TABLES}:
        raise TraceDatabaseError("not an evaluation database")
    return engine


@contextmanager
def _evaluation_database() -> Iterator[Engine]:
    """数据库问题统一返回不含路径的 503，原因记入日志。 / Database problems become a 503 without the path; the log keeps the type."""

    try:
        yield _open_read_only(Path(os.environ["EVALUATION_TRACE_DB"]))
    except (TraceDatabaseError, SQLAlchemyError, sqlite3.Error, OSError, *_DAMAGED_RECORD) as error:
        _LOGGER.error("evaluation_database_unavailable error_type=%s", type(error).__name__)
        raise HTTPException(503, "Evaluation records are unavailable.") from error


def _is_configured() -> bool:
    return bool(os.getenv("EVALUATION_TRACE_DB", "").strip())


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC)


def _batch_summary(run: EvaluationRun, cases: int) -> BatchSummary:
    source, _, dataset = run.dataset_version.partition(":")
    vector = (run.configuration.get("retrieval") or {}).get("vector")
    return BatchSummary(
        run_id=run.run_id, source=source, dataset=dataset, status=run.status, run_mode=run.run_mode,
        search_mode=vector.get("search_mode") if isinstance(vector, dict) else None, code_version=run.code_version,
        started_at=_utc(run.started_at), finished_at=run.finished_at and _utc(run.finished_at), cases=cases)


@router.get("/batches")
def list_batches() -> BatchList:
    if not _is_configured():
        return BatchList(configured=False, batches=[])
    query = (
        select(EvaluationRun.run_id, func.count(EvaluationResult.result_id))
        .outerjoin(EvaluationResult, EvaluationResult.run_id == EvaluationRun.run_id)
        .group_by(EvaluationRun.run_id).order_by(EvaluationRun.started_at.desc()).limit(LISTED_BATCHES)
    )
    batches: list[BatchSummary] = []
    unreadable = 0
    with _evaluation_database() as engine, Session(engine) as session:
        for run_id, cases in session.execute(query).all():
            try:
                batches.append(_batch_summary(session.get_one(EvaluationRun, run_id), cases))
            except _DAMAGED_RECORD as error:
                unreadable += 1
                _LOGGER.error("evaluation_batch_unreadable run_id=%s error_type=%s", run_id, type(error).__name__)
    return BatchList(configured=True, batches=batches, unreadable=unreadable)


@contextmanager
def _batch_records(run_id: str) -> Iterator[tuple[Session, BatchSummary, list[CaseSummary]]]:
    """在同一个快照里读取批次并核对。 / Reads and reconciles a batch within one snapshot."""

    if not _is_configured():
        raise HTTPException(404, "Evaluation batch not found.")
    with _evaluation_database() as engine, Session(engine) as session:
        run = session.get(EvaluationRun, run_id)
        if run is None:
            raise HTTPException(404, "Evaluation batch not found.")
        # Also verifies that every result has its trace and that the details match what was recorded.
        items = _load(session.connection(), run_id)["cases"]
        cases = [CaseSummary(**{**{key: item[key] for key in CaseSummary.model_fields},
                                "started_at": _utc(datetime.fromisoformat(item["started_at"]))}) for item in reversed(items)]
        yield session, _batch_summary(run, len(cases)), cases


def _model_calls(session: Session, run_id: str) -> list[tuple[Span, EvaluationResult]]:
    rows = session.execute(
        select(Span, EvaluationResult, Trace.started_at)
        .join(EvaluationResult, EvaluationResult.trace_id == Span.trace_id)
        .join(Trace, Trace.trace_id == Span.trace_id)
        .where(EvaluationResult.run_id == run_id, Span.kind == "model_call")).all()
    # By request, then in recorded order: the timestamps of a call and its retry may tie.
    rows = sorted(rows, key=lambda row: (row[2], row[0].trace_id, (row[0].attributes or {}).get("position", 0)))
    return [(span, result) for span, result, _ in rows]


def _usage_totals(calls: list[Span]) -> dict[str, Any]:
    usage = _usage(calls)
    costs = usage["known_costs"]
    has_single_total = not usage["unknown_cost_calls"] and len(costs) <= 1
    return {
        **usage,
        "total_tokens": None if usage["unknown_token_calls"] else usage["known_total_tokens"],
        # Tells a reported zero apart from calls that reported nothing.
        "known_token_calls": sum(call.total_tokens is not None for call in calls),
        "cost_amount": next(iter(costs.values()), "0") if has_single_total else None,
        "currency": next(iter(costs)) if has_single_total and costs else None,
        "known_costs": [KnownCost(currency=currency, amount=amount) for currency, amount in costs.items()],
    }


def _count_outcomes(cases: list[CaseSummary]) -> dict[str, int]:
    return {status: sum(case.status == status for case in cases) for status in OUTCOMES}


@router.get("/batches/{run_id}")
def get_batch(run_id: str) -> Dashboard:
    with _batch_records(run_id) as (session, batch, cases):
        totals = _usage_totals([span for span, _ in _model_calls(session, run_id)])
    outcomes = _count_outcomes(cases)
    durations = [case.duration_ms for case in cases]
    return Dashboard(
        batch=batch,
        period=Period(
            start=min(case.started_at for case in cases),
            end=max(case.started_at + timedelta(milliseconds=case.duration_ms) for case in cases),
        ) if cases else None,
        requests=len(cases),
        outcomes=outcomes,
        refusal_rate=outcomes["refusal"] / len(cases) if cases else None,
        latency=Latency(
            p95_ms=nearest_rank_p95(durations) if len(durations) >= MINIMUM_P95_SAMPLES else None,
            samples=len(durations)),
        **totals,
        cases=cases,
    )


@router.get("/batches/{run_id}/usage")
def get_usage(run_id: str) -> UsageReport:
    with _batch_records(run_id) as (session, batch, _):
        rows = _model_calls(session, run_id)
        groups: dict[tuple[date, str, str], list[tuple[Span, EvaluationResult]]] = {}
        for span, result in rows:
            day = _utc(span.started_at).astimezone(JAPAN).date()
            provider = (span.attributes or {}).get("provider") or ""
            groups.setdefault((day, provider, span.model_name or ""), []).append((span, result))
        return UsageReport(
            batch=batch,
            retries=sum(span.retry_index > 0 for span, _ in rows),
            **_usage_totals([span for span, _ in rows]),
            groups=[
                UsageGroup(
                    date=day, provider=provider or None, model=model or None,
                    retries=sum(span.retry_index > 0 for span, _ in calls),
                    **_usage_totals([span for span, _ in calls]),
                    calls=[_model_call(span, result) for span, result in calls])
                # Newest day first, then by name.
                for (day, provider, model), calls in sorted(
                    groups.items(), key=lambda group: (-group[0][0].toordinal(), *group[0][1:]))
            ],
        )


def _model_call(span: Span, result: EvaluationResult) -> ModelCall:
    return ModelCall(
        span_id=span.span_id, trace_id=span.trace_id, case_id=result.case_id, repetition=result.repetition,
        operation=span.name, status=span.status, reason=span.reason, retry_index=span.retry_index,
        started_at=_utc(span.started_at), usage_kind=(span.attributes or {}).get("usage_kind", "unknown"),
        input_tokens=span.input_tokens, output_tokens=span.output_tokens, total_tokens=span.total_tokens,
        billing_unit=span.billing_unit, billed_units=span.billed_units, cost_amount=span.cost_amount,
        currency=span.currency, price_version=span.price_version)


@router.get("/batches/{run_id}/errors")
def get_errors(run_id: str) -> ErrorReport:
    with _batch_records(run_id) as (session, batch, cases):
        by_trace = {case.trace_id: case for case in cases}
        outcomes: dict[tuple[str, str], list[CaseSummary]] = {}
        for case in cases:
            if case.status != "success":
                outcomes.setdefault((case.status, case.reason or ""), []).append(case)
        spans = session.execute(
            select(Span.trace_id, Span.name, Span.kind, Span.status, Span.reason)
            .join(EvaluationResult, EvaluationResult.trace_id == Span.trace_id)
            .where(EvaluationResult.run_id == run_id, Span.kind != "evaluation", Span.reason.is_not(None))).all()
        stages: dict[tuple[str, str, str, str], list[str]] = {}
        for trace_id, name, kind, status, reason in spans:
            final = by_trace[trace_id]
            # The stage that decided the outcome is already counted above.
            if (status, reason) != (final.status, final.reason):
                stages.setdefault((name, kind, status, reason), []).append(trace_id)
    severity = ("system_error", "permission_denied", "refusal")
    stage_reasons = []
    for (name, kind, status, reason), trace_ids in sorted(stages.items()):
        affected_ids = set(trace_ids)
        affected = [case for case in cases if case.trace_id in affected_ids]
        stage_reasons.append(StageReason(
            stage=name, kind=kind, status=status, reason=reason, occurrences=len(trace_ids),
            outcomes=_count_outcomes(affected), cases=affected))
    return ErrorReport(
        batch=batch, requests=len(cases), outcomes=_count_outcomes(cases),
        groups=[OutcomeGroup(status=status, reason=reason or None, cases=group) for (status, reason), group in sorted(
            outcomes.items(), key=lambda item: (severity.index(item[0][0]), -len(item[1]), item[0][1]))],
        stage_reasons=stage_reasons,
    )


@router.get("/traces/{trace_id}")
def get_evaluation_trace(trace_id: str) -> EvaluationTraceDetail:
    if not _is_configured():
        raise HTTPException(404, "Trace not found.")
    with _evaluation_database() as engine, Session(engine) as session:
        row = session.execute(
            select(Trace, EvaluationResult, EvaluationRun)
            .join(EvaluationResult, EvaluationResult.trace_id == Trace.trace_id)
            .join(EvaluationRun, EvaluationRun.run_id == EvaluationResult.run_id)
            .where(Trace.trace_id == trace_id)).one_or_none()
        if row is None:
            raise HTTPException(404, "Trace not found.")
        trace, result, run = row
        return EvaluationTraceDetail(
            trace_id=trace.trace_id, method=trace.method, path=trace.path, status_code=trace.status_code,
            status=trace.status, reason=trace.reason, started_at=trace.started_at, duration_ms=trace.duration_ms,
            **trace_detail_fields(session, trace_id),
            evaluation=EvaluationCase(
                batch_id=run.run_id, source=run.dataset_version.partition(":")[0], case_id=result.case_id,
                repetition=result.repetition),
        )
