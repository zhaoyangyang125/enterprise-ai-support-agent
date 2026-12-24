"""Opens citations through the real chat path, authorization queries and vector store."""

import base64
from datetime import datetime
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app import dependencies
from app.db.models import Base, DocumentPermission, DocumentVersion, Span, Trace
from app.db.session import get_db_session
from app.main import app
from app.repositories.document_repository import SqlAlchemyDocumentRepository
from app.repositories.vector_repository import ChromaVectorRepository
from app.schemas.rag import IndexedChunk
from app.services import citation_service
from app.services.claim_citations import DraftClaim, GeneratedAnswer
from app.services.embedding_service import HashEmbeddingProvider

U1 = {"X-User-Id": "U001"}
U2 = {"X-User-Id": "U002"}
QUESTION = "宿泊費の上限はいくらですか"
CHUNKS = [
    IndexedChunk(chunk_id="C1", document_id="DOC", document_version_id="VER", source_name="policy.pdf",
                 page=2, content="国内出張の宿泊費の上限は10,000円です。"),
    IndexedChunk(chunk_id="C2", document_id="DOC", document_version_id="VER", source_name="policy.pdf",
                 page=2, content="宿泊費の上限は海外では20,000円です。\n<b>領収書</b>が必要です。"),
    IndexedChunk(chunk_id="C3", document_id="DOC", document_version_id="VER", source_name="spec.xlsx",
                 sheet="上限", cell_range="A1:B2", content_type="table", content="宿泊費 | 上限 10,000円"),
    IndexedChunk(chunk_id="S1", document_id="SECRET", document_version_id="SECRET-V", source_name="secret.pdf",
                 page=1, content="宿泊費の上限の秘密メモ"),
]


class Generator:
    """Cites every evidence item in one claim, and nothing in another."""

    def generate(self, query, evidence):
        return GeneratedAnswer("a\nb", [DraftClaim("a", tuple(range(1, len(evidence) + 1))), DraftClaim("b")])


@pytest.fixture
def citations(tmp_path, monkeypatch):
    engine = create_engine("sqlite+pysqlite:///:memory:",
                           connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        repository = SqlAlchemyDocumentRepository(session)
        for document, version in (("DOC", "VER"), ("SECRET", "SECRET-V")):
            repository.start_processing(document, "Demo", version, "v1")
            repository.mark_status(version, "active")
        repository.grant_user_read("DOC", "U001")
        repository.grant_user_read("DOC", "U002")
    vectors = ChromaVectorRepository.persistent(tmp_path / "chroma", "citations", HashEmbeddingProvider())
    vectors.upsert_chunks(CHUNKS)

    def session_dependency():
        with Session(engine) as session:
            yield session

    for name in ("RAG_EMBEDDING_MODE", "RAG_ANSWER_MODE", "RAG_RERANK_MODE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(dependencies, "build_answer_generator", Generator)
    monkeypatch.setitem(app.dependency_overrides, get_db_session, session_dependency)
    monkeypatch.setitem(app.dependency_overrides, dependencies.get_vector_repository, lambda: vectors)
    yield TestClient(app), engine, vectors
    engine.dispose()


def ask(client, headers=U1):
    response = client.post("/api/chat", headers=headers, json={"message": QUESTION})
    assert response.status_code == 200
    return response.json()


def open_(client, citation_id, headers=U1):
    return client.post("/api/citations", headers=headers, json={"citation_id": citation_id})


def policy_id(client, headers=U1):
    return next(s["citation_id"] for s in ask(client, headers)["sources"] if s["page"] == 2)


def test_each_claim_number_opens_its_own_source_with_every_passage(citations):
    client, _, _ = citations
    body = ask(client)
    assert body["claims"][0]["source_indices"] == [1, 2]
    assert body["claims"][1]["citation_status"] == "unlinked"
    details = {}
    for source in body["sources"]:
        response = open_(client, source["citation_id"])
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        detail = response.json()
        for key in ("document_id", "document_version_id", "source_name", "page", "sheet", "cell_range"):
            assert detail[key] == source[key]
        details[detail["source_name"]] = detail
    # Two chunks of page 2 are one source; both texts must be readable.
    assert sorted(details["policy.pdf"]["passages"]) == sorted(c.content for c in CHUNKS[:2])
    assert details["spec.xlsx"]["passages"] == [CHUNKS[2].content]
    assert "秘密" not in json.dumps([body, details], ensure_ascii=False)


@pytest.mark.parametrize("change", ["revoked", "inactive", "expired"])
def test_access_is_checked_again_on_every_opening(citations, change):
    client, engine, _ = citations
    citation_id = policy_id(client)
    assert open_(client, citation_id).status_code == 200
    with Session(engine) as session:
        version = session.get(DocumentVersion, "VER")
        if change == "revoked":
            session.execute(delete(DocumentPermission))
        elif change == "inactive":
            version.status = "inactive"
        else:
            version.effective_to = datetime(2000, 1, 1)
        session.commit()
    response = open_(client, citation_id)
    assert (response.status_code, response.json()) == (403, {"detail": "Citation access denied."})


def test_another_user_cannot_open_it_even_with_access_to_the_document(citations):
    client, _, _ = citations
    own, others = policy_id(client, U2), policy_id(client, U1)
    assert open_(client, own, U2).status_code == 200
    response = open_(client, others, U2)
    assert response.status_code == 403 and "宿泊費" not in response.text


def forge(citation_id: str, change) -> str:
    body, signature = citation_id.split(".")
    payload = change(json.loads(base64.urlsafe_b64decode(body)))
    return f"{base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()}.{signature}"


@pytest.mark.parametrize("make", [
    lambda i: "C1", lambda i: "../../business.db", lambda i: "🙂.🙂", lambda i: ".",
    lambda i: i[:-1], lambda i: i + "0", lambda i: i.split(".")[0], lambda i: i.upper(),
    lambda i: forge(i, lambda p: ["U002", *p[1:]]),
    lambda i: forge(i, lambda p: [p[0], "SECRET-V", [["S1", p[2][0][1]]]]),
    lambda i: forge(i, lambda p: [p[0], p[1], [["C3", p[2][0][1]]]]),
], ids=range(11))
def test_forged_ids_open_nothing(citations, make):
    client, _, _ = citations
    response = open_(client, make(policy_id(client)))
    assert response.status_code == 404
    assert "宿泊費" not in response.text and "SECRET" not in response.text


@pytest.mark.parametrize("change", ["text", "place", "deleted", "one_of_two_deleted", "moved_to_other_document"])
def test_changed_or_missing_evidence_is_reported_instead_of_shown(citations, change):
    client, engine, vectors = citations
    citation_id = policy_id(client)
    if change == "text":
        vectors.upsert_chunks([CHUNKS[0].model_copy(update={"content": "上限は1円です。"})])
    elif change == "place":
        vectors.upsert_chunks([CHUNKS[0].model_copy(update={"page": 9})])
    elif change == "deleted":
        vectors._collection.delete(ids=["C1", "C2"])
    elif change == "one_of_two_deleted":
        vectors._collection.delete(ids=["C2"])
    else:
        with Session(engine) as session:
            session.get(DocumentVersion, "VER").document_id = "SECRET"
            SqlAlchemyDocumentRepository(session).grant_user_read("SECRET", "U001")
            session.commit()
    response = open_(client, citation_id)
    assert (response.status_code, response.json()) == (404, {"detail": "Citation source is unavailable."})


def test_ids_do_not_survive_a_restart(citations, monkeypatch):
    client, _, _ = citations
    citation_id = policy_id(client)
    monkeypatch.setattr(citation_service.CitationService.__init__, "__defaults__", (b"another process",))
    assert open_(client, citation_id).status_code == 404


@pytest.mark.parametrize("headers,body", [
    ({}, {"citation_id": "x"}), (U1, {}), (U1, {"citation_id": ""}), (U1, {"citation_id": 1}),
    (U1, {"citation_id": "x" * 16_385}), (U1, {"path": "C:/secret.txt", "passages": ["x"]}),
])
def test_invalid_requests_are_rejected(citations, headers, body):
    client, _, _ = citations
    assert client.post("/api/citations", headers=headers, json=body).status_code == 422


def test_refusal_has_nothing_to_open(citations):
    client, engine, _ = citations
    with Session(engine) as session:
        session.execute(delete(DocumentPermission))
        session.commit()
    body = ask(client)
    assert body["evidence_found"] is False and body["sources"] == [] and body["claims"] == []


def test_ids_and_evidence_stay_out_of_traces(citations, isolated_trace_store):
    client, _, _ = citations
    citation_id = policy_id(client)
    open_(client, citation_id)
    open_(client, citation_id, U2)
    with isolated_trace_store() as session:
        traces = session.scalars(select(Trace).where(Trace.path == "/api/citations")).all()
        assert [trace.status_code for trace in traces] == [200, 403]
        stored = "".join(repr({c.name: getattr(row, c.name) for c in row.__table__.columns})
                         for row in [*traces, *session.scalars(select(Span))])
    assert citation_id[:40] not in stored and "宿泊費" not in stored
