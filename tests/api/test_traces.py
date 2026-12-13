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
