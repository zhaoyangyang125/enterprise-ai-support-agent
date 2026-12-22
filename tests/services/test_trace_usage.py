"""用量小计、异常规整和写入约束。 / Usage subtotals, anomaly normalization and storage constraints."""
from concurrent.futures import Future
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import sessionmaker

from app import tracing
from app.api import request_tracing
from app.db.models import Base, Span, Trace
from app.dependencies import get_agent_router
from app.main import app
from app.schemas.chat import ChatResponse
from app.tracing import Capture, capture, model_call

ADMIN = {"X-User-Id": "user", "X-Role-Ids": "ADMIN"}
RATE = {"provider": "test", "effective": "2000-01-01", "source": "fictional"}
PRICING = {"version": "offline-test", "rates": [
    {**RATE, "model": "chat", "operation": "answer_generation", "unit": "token",
     "currency": "USD", "per_input": "0.001", "per_output": "0.002"},
    {**RATE, "model": "vector", "operation": "embedding", "unit": "token",
     "currency": "JPY", "per_input": "0.5", "per_output": "0"},
    {**RATE, "model": "ranker", "operation": "rerank", "unit": "search", "currency": "USD", "per_unit": "0.01"},
]}
CHAT = ("chat", "answer_generation", "token")
VECTOR = ("vector", "embedding", "token")
RANKER = ("ranker", "rerank", "search")
UNPRICED = ("other", "answer_generation", "token")
OK = dict(input_tokens=7, output_tokens=3)


# calls -> known tokens, unknown token calls, known costs, unknown cost calls, total tokens, total cost
SUMMARIES = {
    "no_calls": ([], 0, 0, {}, 0, 0, "0"),
    "all_known": ([(CHAT, OK)], 10, 0, {"USD": "0.013"}, 0, 10, "0.013"),
    "timeout_then_success": ([(CHAT, None), (CHAT, OK)], 10, 1, {"USD": "0.013"}, 1, None, None),
    "all_unknown": ([(CHAT, None), (CHAT, None)], 0, 2, {}, 2, None, None),
    "real_zero": ([(CHAT, dict(input_tokens=0, output_tokens=0))], 0, 0, {"USD": "0"}, 0, 0, "0"),
    "price_missing": ([(UNPRICED, OK), (CHAT, OK)], 20, 0, {"USD": "0.013"}, 1, 20, None),
    "two_currencies": ([(CHAT, OK), (VECTOR, dict(input_tokens=4, output_tokens=0))],
                       14, 0, {"JPY": "2", "USD": "0.013"}, 0, 14, None),
    # 按次计费的调用本来就没有 Token，只计入费用未知。 / Search-billed calls have no tokens by design.
    "search_failed": ([(RANKER, None), (CHAT, OK)], 10, 0, {"USD": "0.013"}, 1, 10, None),
    "input_only": ([(CHAT, dict(input_tokens=5)), (CHAT, OK)], 10, 1, {"USD": "0.013"}, 1, None, None),
}


class Router:
    def route(self, message, *_):
        for (model, operation, unit), usage in SUMMARIES[message][0]:
            try:
                with model_call("test", model, operation, unit) as call:
                    if usage is None:
                        raise TimeoutError
                    call.usage(**usage)
            except TimeoutError:
                pass
        return ChatResponse(intent="knowledge_query", answer="answer", evidence_found=True)


@pytest.mark.parametrize("case", SUMMARIES)
def test_detail_reports_known_subtotals_and_unknown_calls(case, monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, get_agent_router, Router)
    monkeypatch.setattr(tracing, "_PRICING", PRICING)
    client = TestClient(app)
    response = client.post("/api/chat", headers=ADMIN, json={"message": case})
    detail = client.get("/api/traces/" + response.headers["X-Trace-ID"], headers=ADMIN).json()

    _, tokens, unknown_tokens, costs, unknown_costs, total_tokens, total_cost = SUMMARIES[case]
    assert detail["known_total_tokens"] == tokens
    assert detail["unknown_token_calls"] == unknown_tokens
    assert all(type(item["amount"]) is str and "E" not in item["amount"] for item in detail["known_costs"])
    assert [(c["currency"], Decimal(c["amount"])) for c in detail["known_costs"]] == [
        (currency, Decimal(amount)) for currency, amount in costs.items()]
    assert detail["unknown_cost_calls"] == unknown_costs
    # 有未知项或多种货币时，小计不冒充总额。 / A subtotal is never presented as the total.
    assert detail["total_tokens"] == total_tokens
    assert (detail["cost_amount"] is None) == (total_cost is None)
    if total_cost is not None:
        assert Decimal(detail["cost_amount"]) == Decimal(total_cost)


def test_small_amount_is_a_plain_decimal_string(isolated_trace_store):
    with isolated_trace_store() as session:
        session.add(make_trace("small"))
        session.flush()
        session.add(make_span("small", kind="model_call", cost_amount=Decimal("0.00000001"), currency="USD"))
        session.commit()
    detail = TestClient(app).get("/api/traces/small", headers=ADMIN).json()
    assert detail["known_costs"] == [{"currency": "USD", "amount": "0.00000001"}]


@pytest.mark.parametrize("usage, stored, anomaly", [
    (dict(input_tokens=10, output_tokens=5, total_tokens=3), (10, 5, None, None), 3),
    (dict(input_tokens=10, total_tokens=3), (10, None, None, None), 3),
    (dict(output_tokens=5, total_tokens=0), (None, 5, None, None), 0),
    (dict(input_tokens=10, output_tokens=5, total_tokens=15), (10, 5, 15, 15), None),
    # 推理 Token 可使总数大于输入加输出。 / Reasoning tokens may push the total above the sum.
    (dict(input_tokens=10, output_tokens=5, total_tokens=40), (10, 5, 40, 40), None),
    (dict(total_tokens=9), (None, None, 9, 9), None),
])
def test_contradictory_total_is_dropped_but_diagnosable(usage, stored, anomaly):
    with capture("a" * 32) as tree, model_call("test", "chat", "answer_generation") as call:
        call.usage(**usage)
    span, = tree.spans
    assert (span.input_tokens, span.output_tokens, span.total_tokens, span.billed_units) == stored
    assert span.attributes["usage_kind"] == "actual"
    assert span.attributes.get("usage_anomaly") == (
        None if anomaly is None else {"reason": "total_below_input_output", "reported_total_tokens": anomaly})


def make_trace(trace_id, **extra):
    return Trace(**{"trace_id": trace_id, "method": "GET", "path": "/api/x", "status_code": 200, "status": "success",
                    "started_at": datetime.now(UTC), "duration_ms": 1, **extra})


def make_span(trace_id, **extra):
    return Span(**{"span_id": "span-" + trace_id, "trace_id": trace_id, "name": "stage", "kind": "stage",
                   "status": "success", "started_at": datetime.now(UTC), "duration_ms": 1, "retry_index": 0, **extra})


@pytest.fixture
def store(tmp_path):
    engine = create_engine("sqlite:///" + (tmp_path / "usage.db").as_posix())
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, expire_on_commit=False)
    engine.dispose()


@pytest.mark.parametrize("trace, span", [
    ({}, {"status": "client_error"}),
    ({}, {"duration_ms": -1}),
    ({"duration_ms": -1}, {}),
    ({}, {"cost_amount": Decimal("-0.00000001")}),
    ({}, {"input_tokens": 7, "output_tokens": 3, "total_tokens": 9}),
    ({}, {"input_tokens": 7, "total_tokens": 6}),
    ({}, {"output_tokens": 3, "total_tokens": 2}),
])
def test_new_database_rejects_invalid_rows(store, trace, span):
    with store() as session, pytest.raises(IntegrityError):
        session.add(make_trace("bad", **trace))
        session.flush()
        session.add(make_span("bad", **span))
        session.flush()


@pytest.mark.parametrize("span", [
    {}, {"input_tokens": 7}, {"total_tokens": 9}, {"input_tokens": 7, "output_tokens": 3, "total_tokens": 25},
    {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "cost_amount": Decimal(0), "duration_ms": 0},
    {"status": "refusal"}, {"status": "permission_denied"}, {"status": "system_error"},
])
def test_new_database_accepts_valid_rows(store, span):
    with store() as session:
        session.add(make_trace("good"))
        session.flush()
        session.add(make_span("good", **span))
        session.commit()


def flush(factory, items):
    batch = [(trace, Capture(trace.trace_id, spans=spans), Future()) for trace, spans in items]
    request_tracing._pending[factory] = batch
    request_tracing._flush_batch(factory)
    assert all(done.done() for _, _, done in batch)


def test_one_rejected_trace_does_not_drop_its_batch(store, caplog):
    """即使未来出现未被规整的坏数据，同批其他 Trace 也必须保存。 / Neighbours survive a row that normalization missed."""
    items = []
    for name in ("first", "broken", "last"):
        trace = make_trace(name)
        parent = make_span(name)
        child = make_span(name, span_id="child-" + name, parent_span_id=parent.span_id,
                          duration_ms=-1 if name == "broken" else 1)
        items.append((trace, [parent, child]))
    flush(store, items)

    with store() as session:
        assert set(session.scalars(select(Trace.trace_id))) == {"first", "last"}
        saved = {s.span_id: s for s in session.scalars(select(Span))}
    for name in ("first", "last"):
        assert saved["child-" + name].parent_span_id == "span-" + name
        assert saved["child-" + name].attributes["position"] == 2
    assert len(saved) == 6  # two traces: root + parent + child each
    failures = [r.getMessage() for r in caplog.records if "persistence_failed" in r.getMessage()]
    assert failures == ["api_trace_persistence_failed trace_id=broken error_type=IntegrityError"]


def test_unavailable_database_is_not_retried_per_trace(caplog):
    """数据库被锁时逐条重试只会放大等待。 / Retrying each trace against a locked database only multiplies the wait."""
    opened = []

    def locked():
        opened.append(1)
        raise OperationalError("insert", {}, Exception("database is locked"))

    flush(locked, [(make_trace(name), []) for name in ("one", "two")])

    assert len(opened) == 1
    assert sum("error_type=OperationalError" in r.getMessage() for r in caplog.records) == 2
