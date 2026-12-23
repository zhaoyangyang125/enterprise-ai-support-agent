from collections.abc import Iterator
import json
from pathlib import Path
import sys

import httpx
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select

from app.auth.context import CurrentUser
from app.db.models import Span, Trace
from app.dependencies import get_agent_router
from app.main import app
from app.schemas.chat import ChatResponse
from app.schemas.rag import RetrievalFilter, RetrievedChunk
from app.services.dashscope_rag_providers import QwenAnswerGenerator
from app.services.gemini_rag_providers import GeminiAnswerGenerator
from app.services.rag_service import RagService
from app.tools.search_document_tool import SearchDocumentTool

ANNOTATIONS = Path(__file__).parents[2] / "docs/evaluation/enterprise_annotations.jsonl"


class FakeAgentRouter:
    """为 Chat API 测试返回固定结果并记录输入。 / Returns a fixed result and records input for Chat API tests."""

    def __init__(self) -> None:
        """初始化消息和认证上下文调用记录。 / Initializes message and authentication-context tracking."""

        self.received_message: str | None = None
        self.received_user: CurrentUser | None = None
        self.received_filter: RetrievalFilter | None = None

    def route(
        self,
        message: str,
        current_user: CurrentUser,
        metadata_filter: RetrievalFilter | None = None,
    ) -> ChatResponse:
        """记录消息和当前用户并返回固定知识回答。 / Records the message and current user and returns a fixed knowledge answer."""

        self.received_message = message
        self.received_user = current_user
        self.received_filter = metadata_filter
        return ChatResponse(
            intent="knowledge_query",
            answer="国内出差住宿费上限为每晚 10,000 日元。",
            evidence_found=True,
        )


@pytest.fixture(autouse=True)
def clear_dependency_overrides() -> Iterator[None]:
    """默认隔离真实Agent/Chroma，并在测试后清理。 / Isolates real Agent and Chroma."""

    app.dependency_overrides[get_agent_router] = FakeAgentRouter
    try:
        yield
    finally:
        app.dependency_overrides.clear()


def test_chat_passes_authenticated_context_to_agent() -> None:
    """验证 Chat API 将完整认证上下文交给 Agent。 / Verifies the Chat API passes the complete authentication context to the agent."""

    fake_router = FakeAgentRouter()

    def override_get_agent_router() -> FakeAgentRouter:
        """为当前测试提供 Fake Agent Router。 / Provides the fake agent router for this test."""

        return fake_router

    app.dependency_overrides[get_agent_router] = override_get_agent_router
    client = TestClient(app)

    response = client.post(
        "/api/chat",
        headers={
            "X-User-Id": "U001",
            "X-Department-Id": "D-SALES",
            "X-Role-Ids": "EMPLOYEE,MANAGER",
        },
        json={
            "message": "国内出差住宿费上限是多少？",
            "retrieval_filter": {
                "content_types": ["table"],
                "sheets": ["出張規定"],
            },
        },
    )

    assert response.status_code == 200
    assert response.json()["intent"] == "knowledge_query"
    assert fake_router.received_message == "国内出差住宿费上限是多少？"
    assert fake_router.received_user == CurrentUser(
        user_id="U001",
        department_id="D-SALES",
        role_ids=frozenset({"EMPLOYEE", "MANAGER"}),
    )
    assert fake_router.received_filter == RetrievalFilter(
        content_types=frozenset({"table"}),
        sheets=frozenset({"出張規定"}),
    )


def test_chat_requires_authentication_context() -> None:
    """验证 Chat API 缺少认证用户时拒绝请求。 / Verifies the Chat API rejects a request without an authenticated user."""

    client = TestClient(app)
    response = client.post("/api/chat", json={"message": "公司规则是什么？"})

    assert response.status_code == 422


def test_chat_rejects_empty_message() -> None:
    """验证 Chat API 拒绝空消息。 / Verifies the Chat API rejects an empty message."""

    client = TestClient(app)
    response = client.post(
        "/api/chat",
        headers={"X-User-Id": "U001"},
        json={"message": ""},
    )

    assert response.status_code == 422


def test_chat_rejects_unknown_content_type_filter() -> None:
    """验证 API 拒绝不在白名单内的内容类型。 / Verifies the API rejects content types outside the allowlist."""

    fake_router = FakeAgentRouter()

    def override_get_agent_router() -> FakeAgentRouter:
        """为当前测试提供 Fake Agent Router。 / Provides the fake agent router for this test."""

        return fake_router

    app.dependency_overrides[get_agent_router] = override_get_agent_router
    client = TestClient(app)

    response = client.post(
        "/api/chat",
        headers={"X-User-Id": "U001"},
        json={
            "message": "公司规则是什么？",
            "retrieval_filter": {"content_types": ["unknown_type"]},
        },
    )

    assert response.status_code == 422
    assert fake_router.received_message is None


def test_chat_returns_an_empty_claims_list_by_default() -> None:
    response = TestClient(app).post("/api/chat", headers={"X-User-Id": "U001"}, json={"message": "q"})
    assert response.json()["claims"] == []


SENTINEL = "GOLD-SENTINEL-7f3a"
_opened: list[str] | None = None


def _record_open(event: str, args: tuple) -> None:
    if _opened is not None and event == "open":
        _opened.append(str(args[0]))


@pytest.mark.parametrize("provider", ["qwen", "gemini"])
def test_reference_answers_never_reach_prompt_response_or_trace(isolated_trace_store, provider: str) -> None:
    """人工标准答案不得进入提示词、聊天响应和 Trace。 / Gold annotations stay out of the chat path."""
    global _opened
    prompts: list[str] = []
    output = json.dumps({"claims": [{"text": "8日です。", "evidence_numbers": [1]}]}, ensure_ascii=False)

    def respond(request: httpx.Request) -> httpx.Response:
        prompts.append(json.dumps(json.loads(request.content), ensure_ascii=False))
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "stop", "message": {"content": output}}],
            "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": output}]}}],
        })

    class Authorization:
        def get_readable_document_version_ids(self, current_user):
            return frozenset({"V1"})

    class Retrieval:
        def search(self, query, allowed_document_version_ids, limit, metadata_filter=None):
            return [RetrievedChunk(chunk_id="C1", document_id="D1", document_version_id="V1",
                                   content="休暇の残日数は8日です。", score=0.9, source_name="policy.pdf", page=2)]

    class Router:
        def route(self, message, current_user, metadata_filter=None):
            return SearchDocumentTool(service).execute(message, current_user, metadata_filter)

    generator_type = {"qwen": QwenAnswerGenerator, "gemini": GeminiAnswerGenerator}[provider]
    service = RagService(Authorization(), Retrieval(),
                         generator_type("fictional-key", "model", transport=httpx.MockTransport(respond)))
    app.dependency_overrides[get_agent_router] = Router

    annotations = [json.loads(line) for line in
                   ANNOTATIONS.read_text(encoding="utf-8").splitlines() if line.strip()][1:]
    # Whatever a caller submits next to the question must be ignored as well.
    extra = {key: SENTINEL for key in ("reference_answer", "facts", "evidence", "note", "refusal", "review")}
    client = TestClient(app)
    sys.addaudithook(_record_open)  # Hooks cannot be removed; this one is inactive while _opened is None.
    _opened = []
    try:
        responses = [client.post("/api/chat", headers={"X-User-Id": "U001"},
                                 json={"message": item["question"], **extra}) for item in annotations]
        opened = _opened
    finally:
        _opened = None

    assert [response.status_code for response in responses] == [200] * 24
    assert responses[0].json()["claims"] == [
        {"text": "8日です。", "source_indices": [1], "citation_status": "linked"}]
    assert not [path for path in opened if "annotation" in path.lower()]
    with isolated_trace_store() as session:
        rows = [*session.scalars(select(Trace)), *session.scalars(select(Span))]
        stored = "\n".join(repr({column.name: getattr(row, column.name) for column in row.__table__.columns})
                           for row in rows)
    assert len(prompts) == 24 and "answer_generation" in stored
    for item, prompt, response in zip(annotations, prompts, responses):
        gold = [item["reference_answer"]] if item["expectation"] == "answer" else [item["refusal"]["reason"]]
        gold += [fact["text"] for fact in item.get("facts") or []] + [SENTINEL]
        for text in gold:
            assert text not in prompt and text not in response.text and text not in stored
