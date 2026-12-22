from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from io import BytesIO

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from openpyxl import Workbook
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError

from app import tracing
from app.db.models import Span, Trace
from app.dependencies import get_agent_router, get_document_service
from app.document_processing.parsers import DocumentParserRegistry
from app.document_processing.storage import LocalDocumentStorage, LocalImageAssetStorage
from app.main import app
from app.repositories.document_repository import SqlAlchemyDocumentRepository
from app.repositories.vector_repository import ChromaVectorRepository
from app.schemas.chat import ChatResponse
from app.services.dashscope_rag_providers import DashScopeEmbeddingProvider
from app.services.document_service import DocumentService
from app.services.rag_provider_errors import RagProviderError
from app.tracing import model_call, stage


ADMIN = {"X-User-Id": "user", "X-Role-Ids": "ADMIN"}


class Router:
    def route(self, message, *_):
        with stage("search_document", kind="tool"):
            with stage("generation"):
                for attempt in range(2):
                    try:
                        with model_call("test", "test-model", "answer_generation",
                                        retry_index=attempt) as call:
                            if attempt == 0:
                                if message != "unknown":
                                    call.usage(input_tokens=2, output_tokens=0)
                                raise TimeoutError("private timeout payload")
                            if message == "failure":
                                raise RagProviderError("private payload")
                            call.usage(input_tokens=7, output_tokens=3)
                    except TimeoutError:
                        continue
        return ChatResponse(intent="knowledge_query", answer="private-answer", evidence_found=True)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, get_agent_router, Router)
    monkeypatch.setattr(tracing, "_PRICING", {
        "version": "offline-test",
        "rates": [{"provider": "test", "model": "test-model", "operation": "answer_generation",
                   "effective": "2000-01-01", "unit": "token", "currency": "USD",
                   "source": "test fixture", "per_input": "0.001", "per_output": "0.002"}],
    })
    return TestClient(app)


def test_retry_tree_totals_and_access(client, isolated_trace_store):
    response = client.post("/api/chat", headers=ADMIN, json={"message": "private-question"})
    key = response.headers["X-Trace-ID"]
    # Equal timestamps must not make a retry appear before the first attempt.
    with isolated_trace_store() as session:
        session.execute(update(Span).where(Span.trace_id == key).values(started_at=datetime.now(UTC)))
        session.commit()
    path = "/api/traces/" + key
    assert client.get(path, headers={"X-User-Id": "employee"}).status_code == 403
    detail = client.get(path, headers=ADMIN)
    assert detail.status_code == 200
    assert "private" not in detail.text and "pricing_rates" not in detail.text
    data = detail.json()
    assert data["status"] == "success" and data["total_tokens"] == 12
    assert data["currency"] == "USD" and float(data["cost_amount"]) == pytest.approx(0.015)
    root, auth, tool, generation, first, second = data["spans"]
    assert root["parent_span_id"] is None and root["status"] == "success"
    assert auth["parent_span_id"] == tool["parent_span_id"] == root["span_id"]
    assert first["parent_span_id"] == second["parent_span_id"] == generation["span_id"]
    assert generation["parent_span_id"] == tool["span_id"]
    assert first["reason"] == "model_timeout" and first["retry_index"] == 0
    assert second["retry_index"] == 1 and second["usage_kind"] == "actual"
    assert second["price_version"] == "offline-test"
    assert all(s["duration_ms"] >= 0 for s in data["spans"])


class FailingRouter:
    """按消息选择失败方式；每种都先有一次已恢复的超时。 / The message selects the failure; each follows a recovered timeout."""

    def route(self, message, *_):
        if message == "outside":
            self.recover()
            raise RuntimeError("private")
        if message == "http-outside":
            self.recover()
            raise HTTPException(503, "unavailable")
        with stage("search_document", kind="tool"):
            if message == "nested-recovery":
                self.recover()
                raise HTTPException(503, "unavailable")
            with stage("generation"):
                self.recover()
                if message == "provider":
                    with model_call("test", "test-model", "answer_generation", retry_index=1):
                        raise RagProviderError("rag_answer_empty")
                if message == "timeout":
                    with model_call("test", "test-model", "answer_generation", retry_index=1):
                        raise TimeoutError
                raise ValueError("private")

    @staticmethod
    def recover():
        try:
            with model_call("test", "test-model", "answer_generation"):
                raise TimeoutError
        except TimeoutError:
            pass


@pytest.mark.parametrize("message, status_code, reason", [
    ("provider", 503, "external_service_error"),
    ("stage", 500, "stage_error"),
    ("timeout", 500, "model_timeout"),
    ("nested-recovery", 503, "stage_error"),
    ("outside", 500, "unhandled_exception"),
    ("http-outside", 503, "server_error"),
])
def test_recovered_attempt_is_not_the_reason_of_a_failed_request(client, monkeypatch, message, status_code, reason):
    monkeypatch.setitem(app.dependency_overrides, get_agent_router, FailingRouter)
    failing = TestClient(app, raise_server_exceptions=False)
    response = failing.post("/api/chat", headers=ADMIN, json={"message": message})
    assert response.status_code == status_code
    detail = client.get("/api/traces/" + response.headers["X-Trace-ID"], headers=ADMIN).json()
    assert (detail["status"], detail["reason"]) == ("system_error", reason)
    recovered = next(span for span in detail["spans"] if span["kind"] == "model_call")
    assert recovered["reason"] == "model_timeout", "the attempt itself keeps its own reason"


def test_http_error_after_a_recovered_attempt_keeps_the_http_reason(client, monkeypatch):
    """阶段之外的 HTTP 错误没有对应阶段，不得借用已恢复的原因。
    An HTTP error raised outside every stage must not borrow the reason of a recovered attempt."""

    class Router:
        def route(self, message, *_):
            with stage("search_document", kind="tool"):
                FailingRouter.recover()
            raise HTTPException(503, "unavailable")

    monkeypatch.setitem(app.dependency_overrides, get_agent_router, Router)
    response = client.post("/api/chat", headers=ADMIN, json={"message": "x"})
    detail = client.get("/api/traces/" + response.headers["X-Trace-ID"], headers=ADMIN).json()
    assert (response.status_code, detail["status"], detail["reason"]) == (503, "system_error", "server_error")


@pytest.fixture
def upload(client, isolated_trace_store, monkeypatch, tmp_path):
    """真实的上传流程和 DashScope 客户端，只有网络回复是模拟的。
    The real upload flow and DashScope client; only the network replies are simulated."""

    def run(replies, break_step=None):
        remaining = iter(replies)

        def respond(request):
            reply = next(remaining)
            if isinstance(reply, Exception):
                raise reply
            if isinstance(reply, int):
                return httpx.Response(reply, json={})
            return httpx.Response(200, json={"data": reply, "usage": {"prompt_tokens": 3, "total_tokens": 3}})

        embedding = DashScopeEmbeddingProvider(
            "fictional-key", "text-embedding-v4", 8, transport=httpx.MockTransport(respond))
        index = ChromaVectorRepository.persistent(tmp_path / "chroma", "upload", embedding)

        def broken(*_, **__):
            raise RuntimeError("private storage failure")

        if break_step == "index":
            monkeypatch.setattr(index._collection, "upsert", broken)
        if break_step == "database":
            monkeypatch.setattr(SqlAlchemyDocumentRepository, "grant_user_read", broken)

        def service():
            with isolated_trace_store() as session:
                yield DocumentService(
                    SqlAlchemyDocumentRepository(session), LocalDocumentStorage(tmp_path / "files"),
                    DocumentParserRegistry(image_storage=LocalImageAssetStorage(tmp_path / "files")), index)

        monkeypatch.setitem(app.dependency_overrides, get_document_service, service)
        content = BytesIO()
        workbook = Workbook()
        workbook.active["A1"] = "fictional"
        workbook.save(content)
        response = client.post(
            "/api/admin/documents", headers=ADMIN, files={"file": ("a.xlsx", content.getvalue())},
            data={"document_id": "D", "document_version_id": "D-1", "title": "t", "version_label": "v1"})
        detail = client.get("/api/traces/" + response.headers["X-Trace-ID"], headers=ADMIN)
        assert "private" not in detail.text
        return response.status_code, detail.json()

    return run


VECTOR = [{"index": 0, "embedding": [0.5] * 8}]
TIMEOUT = httpx.ReadTimeout("private")


@pytest.mark.parametrize("replies, break_step, reason", [
    # 第一次失败已由重试恢复，后面的错误才是原因。 / The retry recovered; the later error is the cause.
    ([TIMEOUT, []], None, "server_error"),
    ([TIMEOUT, [{"index": 0, "embedding": [0.5]}]], None, "server_error"),
    ([TIMEOUT, VECTOR], "index", "server_error"),
    ([TIMEOUT, VECTOR], "database", "server_error"),
    ([500, VECTOR], "database", "server_error"),
    # 真正结束请求的失败仍保留自己的原因。 / A failure that did end the request keeps its reason.
    ([TIMEOUT] * 5, None, "model_timeout"),
    ([TIMEOUT, 401], None, "external_service_error"),
])
def test_failed_upload_records_the_error_that_ended_it(upload, replies, break_step, reason):
    status_code, detail = upload(replies, break_step)
    assert (status_code, detail["status"], detail["reason"]) == (500, "system_error", reason)
    attempts = [span for span in detail["spans"] if span["kind"] == "model_call"]
    assert attempts[0]["reason"] == ("external_service_error" if replies[0] == 500 else "model_timeout")


def test_upload_that_recovers_from_a_timeout_succeeds(upload):
    status_code, detail = upload([TIMEOUT, VECTOR])
    assert (status_code, detail["status"], detail["reason"]) == (201, "success", None)


def test_missing_identity_offline_and_no_call(client, isolated_trace_store):
    with isolated_trace_store() as session:
        session.add(Trace(trace_id="offline", started_at=datetime.now(UTC),
                          status="success", duration_ms=1))
        session.commit()
    assert client.get("/api/traces/offline", headers=ADMIN).status_code == 404
    response = client.get("/api/traces")
    assert response.status_code == 422
    detail = client.get("/api/traces/" + response.headers["X-Trace-ID"], headers=ADMIN).json()
    assert detail["status"] == "permission_denied"
    assert detail["total_tokens"] == 0 and float(detail["cost_amount"]) == 0
    assert detail["spans"][-1]["reason"] == "permission_denied"


def test_parallel_trees_unknown_and_failed_calls(client):
    def run(message):
        response = client.post("/api/chat", headers=ADMIN, json={"message": message})
        key = response.headers["X-Trace-ID"]
        return client.get("/api/traces/" + key, headers=ADMIN).json()

    with ThreadPoolExecutor(max_workers=4) as pool:
        rows = list(pool.map(run, ["unknown", "failure"] * 4))
    seen = set()
    for index, row in enumerate(rows):
        assert row["status"] == ("system_error" if index % 2 else "success")
        assert row["reason"] == ("external_service_error" if index % 2 else None)
        assert row["total_tokens"] is None and row["cost_amount"] is None
        ids = {s["span_id"] for s in row["spans"]}
        assert len(ids) == 6 and not ids.intersection(seen)
        assert all(s["parent_span_id"] in ids | {None} for s in row["spans"])
        seen.update(ids)


@pytest.mark.parametrize("fields", [{"status": "client_error"}, {"status": "success", "method": "GET"}])
def test_invalid_outcome_or_partial_http_rejected(isolated_trace_store, fields):
    with isolated_trace_store() as session, pytest.raises(IntegrityError):
        session.add(Trace(trace_id="bad", started_at=datetime.now(UTC), duration_ms=0, **fields))
        session.commit()

def test_pricing_unknown_or_estimated(monkeypatch):
    monkeypatch.setattr(tracing, "_PRICING", {"version": "offline", "rates": []})
    with tracing.capture("b" * 32) as tree:
        with model_call("test", "example", "embedding") as call:
            call.usage(total_tokens=9, estimated=True)
        with model_call("test", "example", "embedding") as call:
            call.usage(input_tokens=-1, output_tokens=True, total_tokens="bad", billed_units="NaN")
    estimate, invalid = tree.spans
    assert estimate.attributes["usage_kind"] == "estimated" and estimate.cost_amount is None
    assert invalid.attributes["usage_kind"] == "unknown"
    assert invalid.total_tokens is None and invalid.billed_units is None
