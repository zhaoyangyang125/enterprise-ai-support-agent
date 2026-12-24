"""Issuing and opening citation IDs without a database."""

import pytest

from app.auth.context import CurrentUser
from app.schemas.rag import IndexedChunk, RetrievedChunk
from app.services.citation_service import CitationService, CitationUnavailableError
from app.services.rag_service import EvidenceOnlyAnswerGenerator, RagService

USER = CurrentUser(user_id="利用者", role_ids=frozenset({"EMPLOYEE"}))


def chunk(number: int, **changes) -> RetrievedChunk:
    return RetrievedChunk(**{
        "chunk_id": f"C{number}", "document_id": "DOC", "document_version_id": "VER", "score": 0.9,
        "source_name": "policy.pdf", "page": 1, "content": f"根拠 {number}", **changes})


class Store:
    """Stands in for authorization, version ownership and chunk storage."""

    def __init__(self, *chunks: RetrievedChunk) -> None:
        self.chunks = [IndexedChunk(**c.model_dump(include=set(IndexedChunk.model_fields))) for c in chunks]
        self.allowed = frozenset({"VER"})
        self.reads: list[list[str]] = []

    def get_readable_document_version_ids(self, current_user):
        return self.allowed

    def find_version_document_id(self, version_id):
        return "DOC"

    def get_chunks(self, chunk_ids, allowed_document_version_ids):
        self.reads.append(chunk_ids)
        return [c for c in reversed(self.chunks)
                if c.chunk_id in chunk_ids and c.document_version_id in allowed_document_version_ids]

    def search(self, **_):
        return [RetrievedChunk(**c.model_dump(), score=0.9) for c in self.chunks]


def service(store: Store, key: bytes = b"key") -> CitationService:
    return CitationService(store, store, store, key)


def test_passages_keep_the_order_given_to_the_model_and_ignore_scores() -> None:
    first, second = chunk(2), chunk(1, score=0.1)
    store = Store(first, second)
    citation_id = service(store).issue(USER, [first, second])
    detail = service(store).open(USER, citation_id)
    assert detail.passages == ["根拠 2", "根拠 1"]
    assert (detail.source_name, detail.document_version_id, detail.page) == ("policy.pdf", "VER", 1)


def test_nothing_is_read_before_the_signature_and_access_are_checked() -> None:
    store = Store(chunk(1))
    citation_id = service(store).issue(USER, [chunk(1)])
    with pytest.raises(CitationUnavailableError):
        service(store, b"other key").open(USER, citation_id)
    with pytest.raises(PermissionError):
        service(store).open(CurrentUser(user_id="U002"), citation_id)
    store.allowed = frozenset()
    with pytest.raises(PermissionError):
        service(store).open(USER, citation_id)
    assert store.reads == []


def test_image_evidence_links_to_the_authorized_image() -> None:
    image = chunk(1, modality="image", image_id="img_" + "a" * 64)
    store = Store(image)
    detail = service(store).open(USER, service(store).issue(USER, [image]))
    assert detail.modality == "image"
    assert detail.image_url == "/api/documents/DOC/versions/VER/assets/img_" + "a" * 64


def test_rag_service_issues_one_id_per_merged_source() -> None:
    store = Store(chunk(1), chunk(2, page=5), chunk(3))
    citations = service(store)
    result = RagService(store, store, EvidenceOnlyAnswerGenerator(), citation_issuer=citations).answer("q", USER)
    opened = [citations.open(USER, source.citation_id) for source in result.sources]
    assert [(detail.page, detail.passages) for detail in opened] == [(1, ["根拠 1", "根拠 3"]), (5, ["根拠 2"])]
    # Offline answers quote evidence; they still make no claims.
    assert result.claims == []
