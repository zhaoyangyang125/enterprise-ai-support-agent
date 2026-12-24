"""签发并打开引用标识；每次打开都重新授权。

Issues and opens citation IDs. An ID only names evidence that one answer really used;
it grants nothing, so every opening authorizes the current user again.
"""

import base64
import hashlib
import hmac
import json
import secrets
from collections.abc import Sequence
from typing import Protocol

from app.auth.context import CurrentUser
from app.schemas.rag import CitationDetail, IndexedChunk
from app.services.rag_service import RagService
from app.tracing import stage


# A restart invalidates old IDs, which then read as an outdated source. One process owns the local
# Chroma directory, so no key needs to be shared.
_PROCESS_KEY = secrets.token_bytes(32)


class ReadableVersions(Protocol):
    """定义查询当前可读版本的接口。 / Tells which document versions a user may read now."""

    def get_readable_document_version_ids(self, current_user: CurrentUser) -> frozenset[str]: ...


class VersionOwners(Protocol):
    """定义查询版本所属文档的接口。 / Tells which document a version belongs to."""

    def find_version_document_id(self, version_id: str) -> str | None: ...


class ChunkReader(Protocol):
    """定义按标识读取授权片段的接口。 / Reads authorized chunks by ID."""

    def get_chunks(
        self, chunk_ids: list[str], allowed_document_version_ids: frozenset[str]
    ) -> list[IndexedChunk]: ...


class CitationUnavailableError(LookupError):
    """标识无效，或来源已更新、删除。 / The ID is not valid, or its source has changed or gone."""


class CitationService:
    """把引用标识绑定到用户和实际证据。 / Binds citation IDs to a user and to the evidence used."""

    def __init__(
        self,
        authorization: ReadableVersions,
        documents: VersionOwners,
        chunks: ChunkReader,
        key: bytes = _PROCESS_KEY,
    ) -> None:
        """接收授权、版本归属和片段读取依赖。 / Receives the authorization, ownership and chunk dependencies."""
        self._authorization = authorization
        self._documents = documents
        self._chunks = chunks
        self._key = key

    def issue(self, user: CurrentUser, evidence: Sequence[IndexedChunk]) -> str:
        """为同一来源的证据片段签发标识。 / Issues one ID for the evidence chunks of one source."""
        payload = json.dumps([
            user.user_id,
            evidence[0].document_version_id,
            [[chunk.chunk_id, _fingerprint(chunk)] for chunk in evidence],
        ]).encode()
        body = base64.urlsafe_b64encode(payload).decode()
        return f"{body}.{self._sign(body)}"

    def open(self, user: CurrentUser, citation_id: str) -> CitationDetail:
        """重新授权后返回来源信息和全部证据原文。 / Authorizes again, then returns the source and every passage."""
        body, _, signature = citation_id.partition(".")
        # Compared as bytes: compare_digest rejects non-ASCII text.
        if not hmac.compare_digest(signature.encode("utf-8", "replace"), self._sign(body).encode()):
            raise CitationUnavailableError("Unknown citation")
        owner_id, version_id, references = json.loads(base64.urlsafe_b64decode(body))

        with stage("authorization"):
            allowed = self._authorization.get_readable_document_version_ids(user)
            if owner_id != user.user_id or version_id not in allowed:
                raise PermissionError("Citation access denied")

        document_id = self._documents.find_version_document_id(version_id)
        stored = {
            chunk.chunk_id: chunk
            for chunk in self._chunks.get_chunks(
                sorted({chunk_id for chunk_id, _ in references}), frozenset({version_id})
            )
        }
        evidence: list[IndexedChunk] = []
        for chunk_id, fingerprint in references:
            chunk = stored.get(chunk_id)
            # A chunk that differs from the one used for the answer must not pass for its evidence.
            if chunk is None or chunk.document_id != document_id or _fingerprint(chunk) != fingerprint:
                raise CitationUnavailableError("Citation source changed")
            evidence.append(chunk)
        # Everything shown comes from the stored chunks, never from the client.
        source = evidence[0]
        return CitationDetail(
            **source.model_dump(include=set(CitationDetail.model_fields)),
            image_url=RagService.build_image_url(source),
            passages=[chunk.content for chunk in evidence],
        )

    def _sign(self, body: str) -> str:
        return hmac.new(self._key, body.encode("utf-8", "replace"), hashlib.sha256).hexdigest()


def _fingerprint(chunk: IndexedChunk) -> str:
    """片段正文和位置的指纹，不含检索分数。 / Covers the chunk's text and location, not its search scores."""
    stored = chunk.model_dump(mode="json", include=set(IndexedChunk.model_fields))
    return hashlib.sha256(json.dumps(stored, sort_keys=True).encode()).hexdigest()
