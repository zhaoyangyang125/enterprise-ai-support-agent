import re
from typing import Protocol
from urllib.parse import quote

from app.auth.context import CurrentUser
from app.repositories.vector_repository import VectorRepository
from app.schemas.rag import (
    IndexedChunk,
    RagAnswerResponse,
    RetrievedChunk,
    RetrievalFilter,
    SourceCitation,
)
from app.services.authorization_service import AuthorizationService
from app.services.claim_citations import bind_claims
from app.services.context_expander import ContextExpander
from app.tracing import stage


NO_EVIDENCE_MESSAGE = "十分な根拠資料が見つからないため、この社内規定については回答できません。"


class AnswerGenerator(Protocol):
    """定义只根据已授权证据生成回答的接口。 / Defines the interface for generating an answer only from authorized evidence."""

    def generate(self, query: str, evidence: list[RetrievedChunk]) -> str:
        """根据查询和已授权证据生成回答。 / Generates an answer from the query and authorized evidence."""

        ...


class EvidenceOnlyAnswerGenerator:
    """提供不调用外部 LLM 的安全本地回答生成器。 / Provides a safe local answer generator without calling an external LLM."""

    def generate(self, query: str, evidence: list[RetrievedChunk]) -> str:
        """直接返回最高相关证据，供本地端到端开发使用。 / Returns the highest-ranked evidence for local end-to-end development."""

        del query
        return evidence[0].content


class CitationIssuer(Protocol):
    """定义为来源签发引用标识的接口。 / Issues an ID with which the user can open a source later."""

    def issue(self, user: CurrentUser, evidence: list[RetrievedChunk]) -> str:
        """为同一来源的证据签发标识。 / Issues an ID for the evidence of one source."""

        ...


class RagService:
    """协调检索前授权、证据判断、回答生成和来源引用。 / Coordinates pre-retrieval authorization, evidence checks, answer generation, and citations."""

    def __init__(
        self,
        authorization_service: AuthorizationService,
        vector_repository: VectorRepository,
        answer_generator: AnswerGenerator,
        minimum_score: float = 0.25,
        minimum_keyword_match_ratio: float = 0.3,
        exact_keyword_match_ratio: float = 0.8,
        retrieval_limit: int = 5,
        context_expander: ContextExpander | None = None,
        citation_issuer: CitationIssuer | None = None,
    ) -> None:
        """接收 RAG 流程依赖项和证据阈值。 / Receives RAG dependencies and the evidence threshold."""

        if not 0.0 <= minimum_score <= 1.0:
            raise ValueError("minimum_score must be between 0 and 1")
        if not 0.0 <= minimum_keyword_match_ratio <= 1.0:
            raise ValueError("minimum_keyword_match_ratio must be between 0 and 1")
        if not 0.0 <= exact_keyword_match_ratio <= 1.0:
            raise ValueError("exact_keyword_match_ratio must be between 0 and 1")
        if exact_keyword_match_ratio < minimum_keyword_match_ratio:
            raise ValueError(
                "exact_keyword_match_ratio must not be lower than "
                "minimum_keyword_match_ratio"
            )

        self._authorization_service = authorization_service
        self._vector_repository = vector_repository
        self._answer_generator = answer_generator
        self._minimum_score = minimum_score
        self._minimum_keyword_match_ratio = minimum_keyword_match_ratio
        self._exact_keyword_match_ratio = exact_keyword_match_ratio
        self._retrieval_limit = retrieval_limit
        self._context_expander = context_expander
        self._citation_issuer = citation_issuer

    def answer(
        self,
        query: str,
        current_user: CurrentUser,
        metadata_filter: RetrievalFilter | None = None,
    ) -> RagAnswerResponse:
        """只使用当前用户有权读取且证据充分的片段回答。 / Answers only with sufficiently relevant chunks readable by the current user."""

        with stage("authorization"):
            allowed_version_ids = (
                self._authorization_service.get_readable_document_version_ids(current_user)
            )
        if not allowed_version_ids:
            with stage("evidence") as span:
                span.mark("refusal", "insufficient_evidence")
                return self._no_evidence()

        with stage("retrieval") as span:
            retrieved = self._vector_repository.search(
                query=query,
                allowed_document_version_ids=allowed_version_ids,
                limit=self._retrieval_limit,
                metadata_filter=metadata_filter,
            )
            # Retrieval filters first; this final check protects the LLM boundary.
            authorized_chunks = [
                chunk for chunk in retrieved
                if chunk.document_version_id in allowed_version_ids
            ]
            if not authorized_chunks:
                span.mark("success", "empty_retrieval")

        with stage("evidence") as span:
            identifier_chunks = self._prefer_exact_identifier_chunks(
                query,
                authorized_chunks,
            )
            evidence = self._select_sufficient_evidence(identifier_chunks)
            if not evidence:
                span.mark("refusal", "insufficient_evidence")
                return self._no_evidence()
            if self._context_expander is not None:
                # Added only after the gate passed; authorization re-checked.
                evidence = evidence + [
                    chunk
                    for chunk in self._context_expander.expand(evidence, allowed_version_ids)
                    if chunk.document_version_id in allowed_version_ids
                ]

        with stage("generation"):
            answer = self._answer_generator.generate(query, evidence)

        sources = self._build_citations(evidence)
        source_indices = self._source_indices(evidence, sources)
        if self._citation_issuer is not None:
            sources = [
                source.model_copy(update={"citation_id": self._citation_issuer.issue(
                    current_user,
                    # One place can merge several chunks; opening it must show all of them.
                    [chunk for chunk, index in zip(evidence, source_indices, strict=True) if index == number],
                )})
                for number, source in enumerate(sources, start=1)
            ]
        return RagAnswerResponse(
            answer=str(answer),
            evidence_found=True,
            sources=sources,
            claims=bind_claims(answer, source_indices),
        )

    @staticmethod
    def _prefer_exact_identifier_chunks(
        query: str,
        chunks: list[RetrievedChunk],
    ) -> list[RetrievedChunk]:
        """编号问题优先保留正文或定位metadata中含编号的证据。 / Prefers exact identifiers."""
        identifiers = re.findall(
            r"(?i)(?<![A-Z0-9_])(?:[A-Z][A-Z0-9_:-]*\d[A-Z0-9_:-]*|\d{3,})(?![A-Z0-9_])",
            query,
        )
        if not identifiers:
            return chunks

        matching_chunks: list[RetrievedChunk] = []
        for chunk in chunks:
            searchable_values = [
                chunk.content,
                chunk.source_name,
                chunk.sheet or "",
                chunk.cell_range or "",
                chunk.section or "",
            ]
            searchable_text = " ".join(searchable_values).casefold()
            contains_all = True
            for identifier in identifiers:
                if identifier.casefold() not in searchable_text:
                    contains_all = False
                    break
            if contains_all:
                matching_chunks.append(chunk)

        # 若Parser或metadata没有保存标识，保留原结果，避免误拒答。
        # Falls back when no stored chunk contains every identifier.
        if matching_chunks:
            return matching_chunks
        return chunks

    def _select_sufficient_evidence(
        self,
        retrieved: list[RetrievedChunk],
    ) -> list[RetrievedChunk]:
        """使用原始检索信号过滤证据，不把RRF排名分数当相关性。 / Filters evidence using raw signals, not RRF rank scores."""
        candidates: list[tuple[RetrievedChunk, int]] = []
        highest_level = 0
        for chunk in retrieved:
            evidence_level = self._get_evidence_level(chunk)
            if evidence_level == 0:
                continue

            candidates.append((chunk, evidence_level))
            if evidence_level > highest_level:
                highest_level = evidence_level

        evidence: list[RetrievedChunk] = []
        for chunk, evidence_level in candidates:
            if evidence_level == highest_level:
                evidence.append(chunk)
        return evidence

    def _get_evidence_level(self, chunk: RetrievedChunk) -> int:
        """返回证据等级，精确关键词高于普通充分证据。 / Returns evidence strength level."""
        has_hybrid_signal = (
            chunk.vector_score is not None
            or chunk.keyword_match_ratio is not None
        )

        if not has_hybrid_signal:
            # 保持单路Repository和既有测试的兼容行为。
            # Keeps compatibility with repositories that only provide score.
            if chunk.score >= self._minimum_score:
                return 1
            return 0

        if chunk.keyword_match_ratio is not None:
            if chunk.keyword_match_ratio >= self._exact_keyword_match_ratio:
                return 2

        if chunk.vector_score is not None:
            if chunk.vector_score >= self._minimum_score:
                return 1

        if chunk.keyword_match_ratio is not None:
            if chunk.keyword_match_ratio >= self._minimum_keyword_match_ratio:
                return 1

        return 0

    @staticmethod
    def _no_evidence() -> RagAnswerResponse:
        """创建不调用模型的安全无证据结果。 / Creates a safe no-evidence result without invoking a model."""

        return RagAnswerResponse(
            answer=NO_EVIDENCE_MESSAGE,
            evidence_found=False,
            sources=[],
        )

    @staticmethod
    def _build_citations(evidence: list[RetrievedChunk]) -> list[SourceCitation]:
        """仅从 Chunk metadata 创建去重后的来源引用。 / Builds deduplicated citations only from chunk metadata."""

        citations: dict[tuple[object, ...], SourceCitation] = {}
        for chunk in evidence:
            citation = RagService._build_citation(chunk)
            citations.setdefault(RagService._citation_key(citation), citation)
        return list(citations.values())

    @staticmethod
    def _source_indices(evidence: list[RetrievedChunk], sources: list[SourceCitation]) -> list[int]:
        """返回每条证据在 sources 中的编号（从 1 开始）。 / Returns the 1-based source number of each evidence chunk."""

        numbers = {RagService._citation_key(source): index for index, source in enumerate(sources, start=1)}
        return [numbers[RagService._citation_key(RagService._build_citation(chunk))] for chunk in evidence]

    @staticmethod
    def _citation_key(citation: SourceCitation) -> tuple[object, ...]:
        """相同键的证据合并为一个来源。 / Evidence with the same key is shown as one source."""

        return (
            citation.document_version_id,
            citation.content_type,
            citation.modality,
            citation.image_id,
            citation.page,
            citation.section,
            citation.sheet,
            citation.cell_range,
            citation.rows,
        )

    @staticmethod
    def _build_citation(chunk: RetrievedChunk) -> SourceCitation:
        """仅从 Chunk metadata 创建一条来源引用。 / Builds one citation only from chunk metadata."""

        return SourceCitation(
            document_id=chunk.document_id,
            document_version_id=chunk.document_version_id,
            source_name=chunk.source_name,
            location=RagService._build_location(chunk),
            score=chunk.score,
            content_type=chunk.content_type,
            modality=chunk.modality,
            extraction_method=chunk.extraction_method,
            image_id=chunk.image_id,
            image_url=RagService.build_image_url(chunk),
            image_index=chunk.image_index,
            mime_type=chunk.mime_type,
            confidence=chunk.confidence,
            page=chunk.page,
            section=chunk.section,
            revised_at=chunk.revised_at,
            sheet=chunk.sheet,
            cell_range=chunk.cell_range,
            rows=chunk.rows,
        )

    @staticmethod
    def build_image_url(chunk: IndexedChunk) -> str | None:
        """仅用metadata生成同源链接，访问时再次鉴权。 / Builds a same-origin authorized URL."""
        if chunk.image_id is None:
            return None
        document = quote(chunk.document_id, safe="")
        version = quote(chunk.document_version_id, safe="")
        image = quote(chunk.image_id, safe="")
        return f"/api/documents/{document}/versions/{version}/assets/{image}"

    @staticmethod
    def _build_location(chunk: RetrievedChunk) -> str:
        """根据可信 metadata 创建适合界面显示的来源位置。 / Builds a UI-ready source location from trusted metadata."""

        parts = [chunk.source_name]
        if chunk.page is not None:
            parts.append(f"Page {chunk.page}")
        if chunk.sheet is not None:
            parts.append(f"Sheet {chunk.sheet}")
        if chunk.cell_range is not None:
            parts.append(chunk.cell_range)
        elif chunk.rows is not None:
            parts.append(f"Rows {chunk.rows}")
        if chunk.revised_at is not None:
            parts.append(f"{chunk.revised_at} 改正")  # 法令の改正日 / law revision date
        return " / ".join(parts)
