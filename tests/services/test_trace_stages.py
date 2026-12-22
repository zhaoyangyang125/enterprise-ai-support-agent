from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from app.agent.router import AgentRouter
from app.api.documents import require_document_admin
from app.auth.context import CurrentUser
from app.repositories.hybrid_repository import HybridVectorRepository
from app.schemas.chat import ChatResponse
from app.schemas.rag import RetrievedChunk
from app.services.document_service import DocumentService
from app.services.rag_provider_errors import RagProviderError
from app.services.rag_service import RagService
from app.tools.search_document_tool import SearchDocumentTool
from app.tracing import capture


USER = CurrentUser(user_id="private-user")


def make_chunk(score=0.9, chunk_id="A"):
    return RetrievedChunk(
        chunk_id=chunk_id,
        document_id="private-document",
        document_version_id="private-version",
        source_name="private-source.pdf",
        content="private-document-content",
        score=score,
    )


def make_rag(vector, generator=None, readable=True):
    authorization = Mock()
    authorization.get_readable_document_version_ids.return_value = (
        frozenset({"private-version"}) if readable else frozenset()
    )
    if generator is None:
        generator = Mock()
        generator.generate.return_value = "private-answer"
    return RagService(authorization, vector, generator, minimum_score=0.5)


def assert_durations(trace):
    assert all(span.duration_ms >= 0 for span in trace.spans)


@pytest.mark.parametrize("chunks,retrieval_reason,evidence_found", [
    ([], "empty_retrieval", False),
    ([make_chunk(0.1)], None, False),
    ([make_chunk()], None, True),
])
def test_actual_rag_stage_tree(chunks, retrieval_reason, evidence_found):
    vector = Mock()
    vector.search.return_value = chunks
    router = AgentRouter(Mock(), SearchDocumentTool(make_rag(vector)))
    with capture("a" * 32) as trace:
        response = router.route("private-question", USER)

    assert response.evidence_found == evidence_found
    spans = {span.name: span for span in trace.spans}
    expected = {"routing", "search_document", "authorization", "retrieval", "evidence"}
    if evidence_found:
        expected.add("generation")
    assert set(spans) == expected
    assert spans["search_document"].kind == "tool"
    assert spans["routing"].parent_span_id == trace.root_id
    assert spans["retrieval"].parent_span_id == spans["search_document"].span_id
    assert spans["retrieval"].reason == retrieval_reason
    assert spans["retrieval"].status == "success"
    assert spans["evidence"].reason == (None if evidence_found else "insufficient_evidence")
    assert spans["evidence"].status == ("success" if evidence_found else "refusal")
    # A refusal must also be visible on the tool span, not only on the evidence stage.
    assert (spans["search_document"].status, spans["search_document"].reason) == (
        ("success", None) if evidence_found else ("refusal", "insufficient_evidence"))
    for span in trace.spans:
        assert "private-" not in str((span.name, span.reason, span.attributes, span.evidence_refs))
    assert_durations(trace)


def test_no_readable_versions_skips_retrieval_and_generation():
    vector = Mock()
    with capture("a" * 32) as trace:
        response = make_rag(vector, readable=False).answer("private-question", USER)
    assert not response.evidence_found
    assert [span.name for span in trace.spans] == ["authorization", "evidence"]
    assert (trace.spans[1].status, trace.spans[1].reason) == ("refusal", "insufficient_evidence")
    vector.search.assert_not_called()


@pytest.mark.parametrize("error,reason", [
    (RagProviderError("rag_provider_timeout"), "model_timeout"),
    (RagProviderError("rag_provider_connection_error"), "external_service_error"),
])
def test_generation_failure_is_recorded(error, reason):
    vector = Mock()
    vector.search.return_value = [make_chunk()]
    generator = Mock()
    generator.generate.side_effect = error
    with capture("a" * 32) as trace:
        with pytest.raises(RagProviderError):
            make_rag(vector, generator).answer("private-question", USER)
    generation = next(span for span in trace.spans if span.name == "generation")
    assert (generation.status, generation.reason) == ("system_error", reason)
    assert_durations(trace)


def test_failed_rerank_is_recorded_and_retrieval_can_continue():
    vector, keyword, reranker = Mock(), Mock(), Mock()
    vector.search.return_value = [make_chunk(), make_chunk(chunk_id="B")]
    keyword.search.return_value = []
    reranker.rerank.side_effect = RagProviderError("rag_provider_timeout")
    hybrid = HybridVectorRepository(vector, keyword, reranker=reranker)
    with capture("a" * 32) as trace:
        result = make_rag(hybrid).answer("private-question", USER)
    assert result.evidence_found
    spans = {span.name: span for span in trace.spans}
    assert spans["rerank"].parent_span_id == spans["retrieval"].span_id
    assert (spans["rerank"].status, spans["rerank"].reason) == ("system_error", "model_timeout")
    assert spans["retrieval"].status == "success"


def test_leave_balance_has_tool_stage_and_no_rag_stage():
    leave_tool = Mock()
    leave_tool.execute.return_value = ChatResponse(intent="leave_balance", answer="8 days")
    search_tool = Mock()
    with capture("a" * 32) as trace:
        AgentRouter(leave_tool, search_tool).route("leave balance", USER)
    assert [span.name for span in trace.spans] == ["routing", "get_leave_balance"]
    assert trace.spans[1].kind == "tool"
    search_tool.execute.assert_not_called()


def test_invalid_document_records_parser_error(tmp_path):
    repository, storage, parser, vector = Mock(), Mock(), Mock(), Mock()
    source = tmp_path / "private.xlsx"
    storage.store.return_value = source
    parser.parse_document.side_effect = ValueError("private-content")
    service = DocumentService(repository, storage, parser, vector)
    with capture("a" * 32) as trace:
        with pytest.raises(ValueError):
            service.ingest(source, "private-document", "private-title", "private-version", "v1")
    assert [span.name for span in trace.spans] == ["parsing"]
    assert (trace.spans[0].status, trace.spans[0].reason) == ("system_error", "parse_failure")
    assert trace.spans[0].attributes is None
    vector.upsert_chunks.assert_not_called()
    repository.mark_status.assert_called_once_with("private-version", "failed")


def test_admin_permission_failure_records_authorization():
    with capture("a" * 32) as trace:
        with pytest.raises(HTTPException) as error:
            require_document_admin(USER)
    assert error.value.status_code == 403
    assert [span.name for span in trace.spans] == ["authorization"]
    assert (trace.spans[0].status, trace.spans[0].reason) == ("permission_denied", "permission_denied")
