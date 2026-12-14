from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import logging

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db.models import Span, Trace
from app.dependencies import get_agent_router
from app.main import app
from app.schemas.chat import ChatResponse

ADMIN = {"X-User-Id": "admin", "X-Role-Ids": "ADMIN"}


class OfflineRouter:
    def route(self, message, *_):
        if message == "refuse":
            return ChatResponse(intent="knowledge_query", answer="unknown", evidence_found=False)
        if message == "fail":
            raise RuntimeError("private provider error")
        return ChatResponse(intent="knowledge_query", answer="offline")


def test_request_history_links_success_validation_denial_and_failure(
    isolated_trace_store, monkeypatch, caplog
):
    monkeypatch.setitem(app.dependency_overrides, get_agent_router, OfflineRouter)
    client = TestClient(app, raise_server_exceptions=False)
    caplog.set_level(logging.INFO)
    responses = [
        client.post("/api/chat", headers=ADMIN, json={"message": "private question"}),
        client.post("/api/chat", headers=ADMIN, json={"message": ""}),
        client.get("/api/traces", headers={"X-User-Id": "employee"}),
        client.post("/api/chat", headers=ADMIN, json={"message": "fail"}),
        client.get("/api/private-identifier?token=private-token"),
    ]
    assert [r.status_code for r in responses] == [200, 422, 403, 500, 404]
    assert "private provider error" not in responses[3].text
    ids = [r.headers["X-Trace-ID"] for r in responses]
    assert len(set(ids)) == len(ids)
    assert all(t in caplog.text for t in ids)
    history = client.get("/api/traces", headers=ADMIN)
    assert history.status_code == 200
    rows = history.json()
    assert [row["trace_id"] for row in rows] == ids[::-1]
    assert [row["status_code"] for row in rows] == [404, 500, 403, 422, 200]
    assert all(datetime.fromisoformat(r["started_at"]).tzinfo for r in rows)
    assert all(r["duration_ms"] >= 0 for r in rows)
    assert rows[-1]["path"] == "/api/chat"
    for private in ("private-identifier", "private-token", "private question", "private provider error"):
        assert private not in history.text
    assert len(client.get("/api/traces?limit=2", headers=ADMIN).json()) == 2
    assert client.get("/api/traces?limit=101", headers=ADMIN).status_code == 422
    with isolated_trace_store() as session:
        assert set(ids) <= set(session.scalars(select(Span.trace_id)))
        assert [session.get(Trace, key).status for key in ids] == [
            "success", "system_error", "permission_denied", "system_error", "system_error"
        ]


def test_parallel_requests_cannot_supply_or_reuse_trace_id(isolated_trace_store):
    client = TestClient(app)
    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(pool.map(
            lambda _: client.get("/api/unknown", headers={"X-Trace-ID": "forged"}),
            range(8),
        ))
    ids = {r.headers["X-Trace-ID"] for r in responses}
    assert len(ids) == 8 and "forged" not in ids
    with isolated_trace_store() as session:
        assert set(session.scalars(select(Trace.trace_id))) == ids


def test_refusal_and_offline_trace(isolated_trace_store, monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, get_agent_router, OfflineRouter)
    client = TestClient(app)
    response = client.post("/api/chat", headers=ADMIN, json={"message": "refuse"})
    assert response.status_code == 200
    key = response.headers["X-Trace-ID"]
    with isolated_trace_store() as session:
        trace = session.get(Trace, key)
        assert (trace.status, trace.reason) == ("refusal", "insufficient_evidence")
        assert session.scalar(select(Span.status).where(Span.trace_id == key)) == "refusal"
        session.add(Trace(trace_id="offline", status="success", started_at=datetime.now(), duration_ms=1))
        session.commit()
    assert [row["trace_id"] for row in client.get("/api/traces", headers=ADMIN).json()] == [key]


def test_locked_writer_does_not_block_reads(isolated_trace_store, monkeypatch, caplog):
    from time import monotonic
    from app.api import request_tracing
    from app.db.session import make_trace_writer

    engine = isolated_trace_store.kw["bind"]
    writer = make_trace_writer(str(engine.url))
    monkeypatch.setattr(request_tracing, "TraceWriter", writer)
    monkeypatch.delattr(app.state, "trace_session_factory")
    monkeypatch.setattr("app.api.traces.SessionFactory", isolated_trace_store)
    client = TestClient(app)
    try:
        with engine.connect() as lock:
            lock.exec_driver_sql("BEGIN IMMEDIATE")
            start = monotonic()
            with ThreadPoolExecutor(max_workers=8) as pool:
                responses = list(pool.map(lambda _: client.get("/api/traces", headers=ADMIN), range(8)))
            assert monotonic() - start < 3
            assert all(r.status_code == 200 for r in responses)
            assert all(r.headers["X-Trace-ID"] in caplog.text for r in responses)
            lock.rollback()
        key = client.get("/api/traces", headers=ADMIN).headers["X-Trace-ID"]
        with isolated_trace_store() as session:
            assert session.get(Trace, key) is not None
    finally:
        writer.kw["bind"].dispose()
