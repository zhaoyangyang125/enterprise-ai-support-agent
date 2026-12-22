"""把离线评测逐题记录为 Trace，写入独立的评测数据库。 / Records evaluation questions as traces in a separate evaluation database.

Only structured metadata is stored: stages, dates, durations, reported usage, anonymous case IDs and the retrieval
configuration. Questions, answers, chunk text and file names never reach the evaluation database.

List the batches of a database with the questions whose ranking varied, or show one batch with its details:
    python -m app.evaluation.trace_recorder evaluation_traces.db [--run RUN_ID]
"""

import argparse
import hashlib
import json
import re
import subprocess
import sys
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from decimal import Decimal, localcontext
from pathlib import Path
from time import perf_counter, sleep
from typing import Any
from uuid import uuid4

from sqlalchemy import create_engine, func, inspect, select
from sqlalchemy.engine import URL, Engine, make_url
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.db import session as app_session
from app.db.models import Base, EvaluationResult, EvaluationRun, Span, Trace
from app.schemas.rag import RetrievedChunk
from app.tracing import COST_PRECISION, Capture, capture

APPROACH = "rag-hybrid"
_TABLES = [model.__table__ for model in (Trace, Span, EvaluationRun, EvaluationResult)]
_CASE_ID = re.compile(r"[A-Za-z0-9_.-]{1,64}")
# Stored with the configuration of a closed batch, so that a case removed later is noticed.
_RECORDED_CASES = "recorded_cases"


class TraceDatabaseError(RuntimeError):
    """评测数据库不可用，或记录与明细对不上。 / The evaluation database is unusable, or its records do not reconcile."""


class RetrievalProbe:
    """保留问答流程中那一次真实检索的结果，避免为评测再检索一次。
    Keeps the results of the one real search made while answering, so evaluation does not search again."""

    def __init__(self, repository: Any) -> None:
        self._repository = repository
        self._latest: list[RetrievedChunk] = []

    def search(self, *args: Any, **kwargs: Any) -> list[RetrievedChunk]:
        self._latest = self._repository.search(*args, **kwargs)
        return self._latest

    def take(self) -> list[RetrievedChunk]:
        """取出并清空，跳过检索的问题不会沿用上一题的结果。 / Takes and clears, so a skipped search never reuses old results."""
        latest, self._latest = self._latest, []
        return latest


def ranking_digest(chunks: list[RetrievedChunk]) -> str:
    """检索结果顺序的摘要，用于比较重复运行。 / A digest of the result order, for comparing repetitions."""
    return hashlib.sha256("\n".join(chunk.chunk_id for chunk in chunks).encode()).hexdigest()[:16]


def access_scope(document_version_ids: Iterable[str]) -> str:
    """可读文档范围的摘要；范围不同的批次不能互相比较，且不保存用户或文档标识。
    A digest of the readable documents. Batches with different scopes are not comparable; no identifier is stored."""
    ids = sorted(document_version_ids)
    return f"{len(ids)} documents, {hashlib.sha256(chr(10).join(ids).encode()).hexdigest()[:16]}"


def text_file_sha256(path: Path) -> str:
    """忽略换行符差异，使各平台得到相同的题集哈希。 / Ignores line endings so every platform gets the same hash."""
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


class CaseRecording:
    """一道题的结果；离开 case() 前必须调用 finish()。 / One question's outcome; finish() is required before leaving case()."""

    def __init__(self) -> None:
        self.evidence_found: bool | None = None
        self.ranking: str | None = None

    def finish(self, evidence_found: bool, retrieved: list[RetrievedChunk]) -> None:
        self.evidence_found = evidence_found
        self.ranking = ranking_digest(retrieved)


class NoRecording:
    """未指定数据库时使用，不采集也不写文件。 / Used without a database: collects nothing and writes nothing."""

    summary: dict[str, Any] | None = None

    def start(self, configuration: dict[str, Any]) -> None:
        pass

    @contextmanager
    def case(self, case_id: str, repetition: int = 1) -> Iterator[CaseRecording]:
        yield CaseRecording()


class BatchRecording:
    """一批评测；汇总在批次结束并核对后可用。 / One evaluation batch; its summary is available once it has been reconciled."""

    def __init__(self, engine: Engine, source: str, dataset_version: str, dataset_sha256: str) -> None:
        self.run_id = uuid4().hex
        self.summary: dict[str, Any] | None = None
        self._engine = engine
        self._source = source
        self._dataset = {"dataset_version": f"{source}:{dataset_version}", "dataset_sha256": dataset_sha256,
                         "dataset_split": "development"}
        self._configuration: dict[str, Any] | None = None
        self._recorded: list[tuple[str, int, int]] = []

    def start(self, configuration: dict[str, Any]) -> None:
        """保存批次配置；同一批次重复调用时配置必须相同。 / Saves the batch configuration, which must not change within a batch."""
        if self._configuration is not None:
            if configuration != self._configuration:
                raise ValueError("one batch cannot mix configurations")
            return
        with Session(self._engine) as session:
            session.add(EvaluationRun(
                run_id=self.run_id, **self._dataset, configuration=configuration, code_version=_code_version(),
                run_mode=configuration.get("run_mode", "offline"), status="running", started_at=datetime.now(UTC)))
            session.commit()
        self._configuration = configuration

    @contextmanager
    def case(self, case_id: str, repetition: int = 1) -> Iterator[CaseRecording]:
        """采集一题的真实阶段并立即保存；异常照常抛出。 / Captures one question's real stages and saves them at once; errors propagate."""
        if not _CASE_ID.fullmatch(case_id):
            raise ValueError("a case ID must be a short anonymous identifier")
        if self._configuration is None:
            raise RuntimeError("start() must be called before the first case")
        case = CaseRecording()
        started_at, started = datetime.now(UTC), perf_counter()
        with capture(uuid4().hex) as tree:
            try:
                yield case
                if case.evidence_found is None:
                    raise RuntimeError("finish() was not called for this case")
            except BaseException as error:
                # Only the escaping exception determines the outcome, not a recovered attempt.
                denied = isinstance(error, PermissionError) or getattr(error, "status_code", None) in (401, 403)
                status = "permission_denied" if denied else "system_error"
                reason = "permission_denied" if denied else next(
                    (span.reason for span in reversed(tree.spans) if span.status == status and span.reason),
                    "unhandled_exception",
                )
                self._save(tree, case_id, repetition, case, started_at, perf_counter() - started, status, reason)
                raise
        seconds = perf_counter() - started
        if case.evidence_found:
            self._save(tree, case_id, repetition, case, started_at, seconds, "success", None)
        else:
            self._save(tree, case_id, repetition, case, started_at, seconds, "refusal", "insufficient_evidence")

    def _save(self, tree: Capture, case_id: str, repetition: int, case: CaseRecording, started_at: datetime,
              seconds: float, status: str, reason: str | None) -> None:
        common = {"trace_id": tree.trace_id, "status": status, "reason": reason, "started_at": started_at,
                  "duration_ms": seconds * 1000}
        calls = [span for span in tree.spans if span.kind == "model_call"]
        with Session(self._engine) as session:
            session.add(Trace(**common))
            session.flush()
            session.add(Span(**common, span_id=tree.root_id, name="evaluation.case", kind="evaluation", attributes={
                "batch_id": self.run_id, "source": self._source, "case_id": case_id, "repetition": repetition,
                "configuration": self._configuration, "ranking": case.ranking, "position": 0,
                # What was really collected; reading compares the stored spans with it.
                "recorded": {"spans": len(tree.spans) + 1, **_usage(calls)}}))
            session.flush()
            # Parents are appended before their children, as in request tracing.
            for position, span in enumerate(tree.spans, start=1):
                span.attributes = {**(span.attributes or {}), "position": position}
                session.add(span)
                session.flush()
            session.add(EvaluationResult(
                result_id=uuid4().hex, run_id=self.run_id, trace_id=tree.trace_id, case_id=case_id,
                approach=APPROACH, repetition=repetition, status=status))
            session.commit()
        self._recorded.append((case_id, repetition, len(tree.spans) + 1))

    def close(self, status: str) -> None:
        if self._configuration is None:
            return
        with Session(self._engine) as session:
            run = session.get_one(EvaluationRun, self.run_id)
            run.status, run.finished_at = status, datetime.now(UTC)
            run.configuration = {**run.configuration, _RECORDED_CASES: len(self._recorded)}
            session.commit()

    def reconcile(self) -> None:
        """从数据库读回，与运行时实际采集的数量核对。 / Reads the batch back and compares it with what was collected."""
        if self._configuration is None:
            return
        summary = _load(self._engine, self.run_id)
        stored = [(item["case_id"], item["repetition"], item["spans"]) for item in summary["cases"]]
        if sorted(stored) != sorted(self._recorded):
            raise TraceDatabaseError("saved cases differ from the cases that were run")
        self.summary = summary


@contextmanager
def record_batch(path: Path | str | None, *, source: str, dataset_version: str,
                 dataset_sha256: str) -> Iterator[BatchRecording | NoRecording]:
    """打开一个评测批次；path 为 None 时不记录。 / Opens an evaluation batch; records nothing when path is None."""
    if path is None:
        yield NoRecording()
        return
    engine = _open(Path(path), create=True)
    try:
        recording = BatchRecording(engine, source, dataset_version, dataset_sha256)
        try:
            yield recording
            recording.reconcile()
        except BaseException:
            # A database that is locked or read-only must not hide the error that ended the batch.
            with suppress(SQLAlchemyError):
                recording.close("failed")
            raise
        recording.close("completed")
        if recording.summary is not None:
            recording.summary = _load(engine, recording.run_id)
    finally:
        engine.dispose()


def load_batch(path: Path | str, run_id: str) -> dict[str, Any]:
    """返回批次汇总和逐题明细；两者对不上时报错。 / Returns batch totals and per-question details, or fails if they disagree."""
    engine = _open(Path(path), create=False)
    try:
        return _load(engine, run_id)
    finally:
        engine.dispose()


def _open(path: Path, create: bool) -> Engine:
    """只接受独立的评测数据库，绝不写入业务数据库。 / Accepts only a separate evaluation database, never the business one."""
    business = make_url(app_session.DATABASE_URL).database
    if business and path.resolve() == Path(business).resolve():
        raise TraceDatabaseError("the business database cannot store evaluation traces")
    if not create and not path.is_file():
        raise TraceDatabaseError(f"evaluation database not found: {path}")
    engine = create_engine(URL.create("sqlite", database=str(path.resolve())))
    try:
        if path.exists():
            known = {table.name for table in _TABLES}
            try:
                existing = set(inspect(engine).get_table_names())
            except SQLAlchemyError as error:
                raise TraceDatabaseError("the file cannot be read as an SQLite database") from error
            if existing - known:
                raise TraceDatabaseError(f"not an evaluation database (found table {sorted(existing - known)[0]})")
            if not create and existing != known:
                raise TraceDatabaseError("not an evaluation database (tables are missing)")
        if create:
            _create_tables(engine)
    except BaseException:
        engine.dispose()
        raise
    return engine


def _create_tables(engine: Engine) -> None:
    """多个进程同时首次使用时，后到的进程重试即可看到已建好的表。 / When several processes start together, the later ones retry."""
    for attempt in range(10):
        try:
            Base.metadata.create_all(engine, tables=_TABLES)
            return
        except OperationalError as error:
            if attempt == 9 or not re.search("already exists|database is locked", str(error)):
                raise
            sleep(0.1)


def _load(engine: Engine, run_id: str) -> dict[str, Any]:
    with Session(engine) as session:
        run = session.get(EvaluationRun, run_id)
        if run is None:
            raise TraceDatabaseError(f"batch not found: {run_id}")
        rows = session.execute(
            select(EvaluationResult, Trace).outerjoin(Trace, Trace.trace_id == EvaluationResult.trace_id)
            .where(EvaluationResult.run_id == run_id).order_by(Trace.started_at)).all()
        recorded = session.scalar(select(func.count(Span.span_id)).where(
            Span.kind == "evaluation", Span.attributes["batch_id"].as_string() == run_id))
        if recorded != len(rows):
            raise TraceDatabaseError(f"the batch has {len(rows)} results but {recorded} recorded traces")
        cases: list[dict[str, Any]] = []
        all_calls: list[Span] = []
        span_count = 0
        for result, trace in rows:
            if trace is None:
                raise TraceDatabaseError(f"the trace of case {result.case_id} is missing")
            spans = session.scalars(select(Span).where(Span.trace_id == trace.trace_id)).all()
            roots = [span for span in spans if span.parent_span_id is None]
            identity = (roots[0].attributes or {}) if len(roots) == 1 else {}
            if (
                (identity.get("batch_id"), identity.get("case_id"), identity.get("repetition"))
                != (run_id, result.case_id, result.repetition)
                or result.status != trace.status
                or any(value is not None for value in (trace.method, trace.path, trace.status_code))
            ):
                raise TraceDatabaseError(f"the trace of case {result.case_id} does not match its result")
            calls = [span for span in spans if span.kind == "model_call"]
            all_calls += calls
            span_count += len(spans)
            recorded = {"spans": len(spans), **_usage(calls)}
            if identity.get("recorded", recorded) != recorded:
                raise TraceDatabaseError(f"the stages or usage of case {result.case_id} changed after recording")
            cases.append({
                "case_id": result.case_id, "repetition": result.repetition, "trace_id": trace.trace_id,
                "status": trace.status, "reason": trace.reason, "started_at": trace.started_at.isoformat(),
                "duration_ms": round(trace.duration_ms, 3), "ranking": identity.get("ranking"), **recorded})
        configuration = dict(run.configuration)
        expected = configuration.pop(_RECORDED_CASES, len(cases))
        if expected != len(cases):
            raise TraceDatabaseError(f"the batch recorded {expected} cases but {len(cases)} remain")
        outcomes = {status: sum(item["status"] == status for item in cases)
                    for status in ("success", "refusal", "permission_denied", "system_error")}
        totals = {"cases": len(cases), "outcomes": outcomes, "spans": span_count, **_usage(all_calls)}
        _check_totals(cases, totals)
        return {
            "run": {"run_id": run.run_id, "dataset_version": run.dataset_version, "dataset_sha256": run.dataset_sha256,
                    "code_version": run.code_version, "run_mode": run.run_mode, "status": run.status,
                    "started_at": run.started_at.isoformat(), "recorded_cases": len(cases),
                    "configuration": configuration},
            "totals": totals,
            "ranking_changed_cases": _changed_rankings(cases),
            "cases": cases,
        }


def _changed_rankings(cases: list[dict[str, Any]]) -> list[str]:
    rankings: dict[str, set[str | None]] = {}
    for item in cases:
        rankings.setdefault(item["case_id"], set()).add(item["ranking"])
    return sorted(case_id for case_id, seen in rankings.items() if len(seen) > 1)


def list_batches(path: Path | str) -> dict[str, Any]:
    """返回所有批次的汇总，并比较题集、代码和配置都相同的批次。

    HNSW 的结果会随索引重建或进程重启变化，因此波动要在不同批次之间比较，同一进程内的重复看不到。
    Returns all batch totals and compares batches with the same questions, code and configuration. HNSW results can change
    when the index is rebuilt or the process restarts, so variation shows between batches, not within one process.
    """
    engine = _open(Path(path), create=False)
    try:
        with Session(engine) as session:
            run_ids = session.scalars(select(EvaluationRun.run_id).order_by(EvaluationRun.started_at)).all()
        batches = [_load(engine, run_id) for run_id in run_ids]
    finally:
        engine.dispose()
    groups: dict[str, list[dict[str, Any]]] = {}
    for batch in batches:
        run = batch["run"]
        if run["status"] == "completed":
            identity = [run[key] for key in ("dataset_version", "dataset_sha256", "code_version", "configuration")]
            groups.setdefault(json.dumps(identity, sort_keys=True), []).append(batch)
    return {
        "batches": [{key: batch[key] for key in ("run", "totals", "ranking_changed_cases")} for batch in batches],
        "ranking_variation": [{
            "dataset_version": group[0]["run"]["dataset_version"],
            "retrieval": group[0]["run"]["configuration"].get("retrieval"),
            "batches": [batch["run"]["run_id"] for batch in group],
            "questions": len({item["case_id"] for batch in group for item in batch["cases"]}),
            "changed_cases": _changed_rankings([item for batch in group for item in batch["cases"]]),
        } for group in groups.values() if len(group) > 1],
    }


def _usage(calls: list[Span]) -> dict[str, Any]:
    """与 Trace 详情相同的口径：未知不当作零，不跨币种合计。 / Same rules as the trace detail: unknown is not zero, currencies stay apart."""
    tokens = [call.total_tokens for call in calls if call.billing_unit == "token" or call.total_tokens is not None]
    known = [count for count in tokens if count is not None]
    costs: dict[str, Decimal] = {}
    unknown_costs = 0
    with localcontext(prec=COST_PRECISION):
        for call in calls:
            if call.cost_amount is None or not call.currency:
                unknown_costs += 1
            else:
                costs[call.currency] = costs.get(call.currency, Decimal(0)) + call.cost_amount
    return {"model_calls": len(calls), "known_total_tokens": sum(known), "unknown_token_calls": len(tokens) - len(known),
            "known_costs": {code: f"{costs[code]:f}" for code in sorted(costs)}, "unknown_cost_calls": unknown_costs}


def _check_totals(cases: list[dict[str, Any]], totals: dict[str, Any]) -> None:
    """汇总由全部调用直接计算，再与逐题明细之和核对。 / Totals come from all calls; they must equal the sum of the details."""
    for key in ("spans", "model_calls", "known_total_tokens", "unknown_token_calls", "unknown_cost_calls"):
        if sum(item[key] for item in cases) != totals[key]:
            raise TraceDatabaseError(f"details do not add up to the total: {key}")
    with localcontext(prec=COST_PRECISION):
        for currency in totals["known_costs"].keys() | {code for item in cases for code in item["known_costs"]}:
            details = sum((Decimal(item["known_costs"].get(currency, "0")) for item in cases), Decimal(0))
            if details != Decimal(totals["known_costs"].get(currency, "0")):
                raise TraceDatabaseError(f"details do not add up to the total: {currency}")


def _code_version() -> str:
    """当前提交；有未提交的修改时标记 -dirty，没有 Git 时为 unknown。 / The current commit, marked -dirty when files differ."""

    def git(*arguments: str) -> str:
        return subprocess.run(["git", *arguments], cwd=Path(__file__).parent, capture_output=True, text=True,
                              check=True, timeout=10).stdout.strip()

    try:
        return git("rev-parse", "HEAD") + ("-dirty" if git("status", "--porcelain", "--untracked-files=no") else "")
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def add_trace_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--trace-db", type=Path,
                        help="record every question as a trace in this separate evaluation database (default: record nothing)")
    parser.add_argument("--repeat", type=int, default=1,
                        help="run the questions this many times in one batch; needs --trace-db. "
                             "To see HNSW variation, run the command several times instead")


def check_trace_arguments(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if args.repeat < 1:
        parser.error("--repeat must be at least 1")
    if args.repeat > 1 and args.trace_db is None:
        parser.error("--repeat needs --trace-db, because repetitions are only compared through their traces")


def print_batch(summary: dict[str, Any] | None) -> None:
    if summary is None:
        return
    totals = summary["totals"]
    print(f"\ntrace batch: {summary['run']['run_id']}")
    print(f"recorded {totals['cases']} cases, {totals['spans']} spans, {totals['model_calls']} model calls; "
          "details and totals agree")
    print(f"cases whose ranking changed between repetitions: {', '.join(summary['ranking_changed_cases']) or 'none'}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Show recorded evaluation batches.")
    parser.add_argument("database", type=Path)
    parser.add_argument("--run", help="batch ID to show with its per-question details")
    args = parser.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        output = load_batch(args.database, args.run) if args.run else list_batches(args.database)
    except TraceDatabaseError as error:
        print(error, file=sys.stderr)
        return 1
    except SQLAlchemyError as error:
        print(f"the evaluation database cannot be read: {type(error).__name__}", file=sys.stderr)
        return 1
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
