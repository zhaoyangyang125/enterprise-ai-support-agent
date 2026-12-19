from types import SimpleNamespace

import httpx

from app.schemas.rag import RetrievedChunk
from app.services.dashscope_rag_providers import DashScopeEmbeddingProvider, DashScopeReranker, QwenAnswerGenerator
from app.services.gemini_rag_providers import GeminiAnswerGenerator, GeminiEmbeddingProvider
from app.services.gemini_vision_provider import GeminiVisionProvider
from app.services.google_cloud_vision_ocr_provider import GoogleCloudVisionOcrProvider
from app.services.vision_service import VisionContext
from app.tracing import capture


def test_dashscope_records_each_attempt_and_batch():
    attempts = 0

    def respond(request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ReadTimeout("sensitive timeout details", request=request)
        if attempts == 2:
            return httpx.Response(429, json={"error": {"message": "secret"}})
        return httpx.Response(200, json={
            "usage": {"prompt_tokens": 7, "total_tokens": 7},
            "data": [{"index": 0, "embedding": [0.1] * 8}],
        })

    provider = DashScopeEmbeddingProvider("private-key", "model", 8, batch_size=1,
                                          transport=httpx.MockTransport(respond))
    with capture("1" * 32) as trace:
        assert len(provider.embed(["private-a", "private-b"])) == 2
    spans = trace.spans
    assert [s.retry_index for s in spans] == [0, 1, 2, 0]
    assert [s.reason for s in spans] == ["model_timeout", "external_service_error", None, None]
    assert [s.total_tokens for s in spans] == [None, None, 7, 7]
    assert [s.billed_units for s in spans] == [None, None, 7, 7]
    assert provider.total_tokens == 14
    assert all(s.kind == "model_call" and s.name == "embedding" for s in spans)
    assert all(s.model_name == "model" and s.billing_unit == "token" for s in spans)
    assert all(s.duration_ms >= 0 and s.parent_span_id == trace.root_id for s in spans)
    assert all(s.attributes["provider"] == "dashscope" for s in spans)
    assert [s.attributes["usage_kind"] for s in spans] == ["unknown", "unknown", "actual", "actual"]


def test_gemini_missing_usage_stays_unknown():
    provider = GeminiEmbeddingProvider("private-key", "model", 8, transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"embeddings": [{"values": [0.1] * 8}]})))
    with capture("2" * 32) as trace:
        provider.embed(["private-a"])
        provider.embed([])
        assert DashScopeReranker("private-key").rerank("question", []) == []
    span, = trace.spans
    assert span.total_tokens is None and span.billed_units is None
    assert span.attributes == {"provider": "gemini", "usage_kind": "unknown"}


def test_vision_usage_survives_invalid_result(tmp_path):
    path = tmp_path / "page.png"
    path.write_bytes(b"mock-image")
    response = {"candidates": [], "usageMetadata": {
        "promptTokenCount": 15, "candidatesTokenCount": 8, "totalTokenCount": 30}}
    provider = GeminiVisionProvider("private-key", "model", transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json=response)))
    with capture("3" * 32) as trace:
        assert not provider.analyze(path, VisionContext()).success
    span, = trace.spans
    assert span.name == "vision" and span.reason == "external_service_error"
    assert (span.input_tokens, span.output_tokens, span.total_tokens, span.billed_units) == (15, 8, 30, 30)
    assert span.attributes["usage_kind"] == "actual"


def test_ocr_success_reports_page_and_timeout_has_unknown_usage(tmp_path):
    class OcrClient:
        def __init__(self):
            self.attempts = 0

        def document_text_detection(self, **kwargs):
            self.attempts += 1
            assert kwargs["retry"] is None
            if self.attempts == 2:
                raise TimeoutError("private details")
            return SimpleNamespace(error=SimpleNamespace(message=""),
                                   full_text_annotation=SimpleNamespace(text="private OCR text"))

    path = tmp_path / "page.png"
    path.write_bytes(b"mock-image")
    provider = GoogleCloudVisionOcrProvider(client=OcrClient())
    with capture("4" * 32) as trace:
        assert provider.extract_text(path).success
        assert not provider.extract_text(path).success
        assert not provider.extract_text(tmp_path / "missing.png").success
    success, timeout = trace.spans
    assert success.billing_unit == timeout.billing_unit == "page"
    assert success.billed_units == 1 and success.total_tokens is None
    assert success.attributes["usage_kind"] == "actual"
    assert timeout.billed_units is None and timeout.reason == "model_timeout"
    assert timeout.attributes["usage_kind"] == "unknown"


def test_answer_and_rerank_usage_maps_vendor_fields():
    evidence = [RetrievedChunk(chunk_id=f"C{i}", document_id="D1", document_version_id="V1",
                               content="private evidence", score=0.5, source_name="private.pdf")
                for i in range(2)]
    qwen = QwenAnswerGenerator("private-key", "qwen-model", transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"choices": [{"finish_reason": "stop",
            "message": {"content": "answer"}}], "usage": {"prompt_tokens": 11,
            "completion_tokens": 5, "total_tokens": 16}})))
    gemini = GeminiAnswerGenerator("private-key", "gemini-model", transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"candidates": [{"finishReason": "STOP",
            "content": {"parts": [{"text": "answer"}]}}], "usageMetadata": {
            "promptTokenCount": 10, "candidatesTokenCount": 3, "totalTokenCount": 13}})))
    reranker = DashScopeReranker("private-key", transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"results": [{"index": 1, "relevance_score": 0.8},
            {"index": 0, "relevance_score": 0.7}], "usage": {"total_tokens": 22}})))
    with capture("5" * 32) as trace:
        assert qwen.generate("private question", evidence) == "answer"
        assert gemini.generate("private question", evidence) == "answer"
        assert reranker.rerank("private question", evidence)[0].chunk_id == "C1"
    assert [s.name for s in trace.spans] == ["answer_generation", "answer_generation", "rerank"]
    assert [(s.input_tokens, s.output_tokens, s.total_tokens, s.billed_units) for s in trace.spans] == [
        (11, 5, 16, 16), (10, 3, 13, 13), (None, None, 22, 22)]
