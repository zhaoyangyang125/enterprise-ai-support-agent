from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.document import (
    DocumentContentType,
    DocumentExtractionMethod,
    DocumentModality,
)


class RetrievalFilter(BaseModel):
    """定义只能缩小授权检索范围的可选 metadata 条件。 / Defines optional metadata conditions that can only narrow authorized retrieval."""

    model_config = ConfigDict(frozen=True)

    document_ids: frozenset[str] = Field(default_factory=frozenset)
    source_names: frozenset[str] = Field(default_factory=frozenset)
    content_types: frozenset[DocumentContentType] = Field(default_factory=frozenset)
    sheets: frozenset[str] = Field(default_factory=frozenset)


class IndexedChunk(BaseModel):
    """表示存入向量检索层的文档片段和来源信息。 / Represents an indexed document chunk and its source metadata."""

    model_config = ConfigDict(frozen=True)

    chunk_id: str
    document_id: str
    document_version_id: str
    content: str
    source_name: str
    content_type: DocumentContentType = "paragraph"
    modality: DocumentModality = "text"
    extraction_method: DocumentExtractionMethod | None = None
    image_id: str | None = None
    image_index: int | None = Field(default=None, ge=1)
    mime_type: str | None = None
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    page: int | None = None
    section: str | None = None
    chapter: str | None = None
    section_no: str | None = None
    heading: str | None = None
    chunk_index: int | None = Field(default=None, ge=0)
    printed_page: int | None = None
    refs: str | None = None
    revised_at: str | None = None
    cites: str | None = None
    sheet: str | None = None
    cell_range: str | None = None
    rows: str | None = None


class RetrievedChunk(IndexedChunk):
    """表示经过权限过滤和相似度排序后的证据片段。 / Represents an authorized evidence chunk ranked by similarity."""

    score: float = Field(ge=0.0, le=1.0)
    vector_score: float | None = Field(default=None, ge=0.0, le=1.0)
    keyword_score: float | None = Field(default=None, ge=0.0, le=1.0)
    keyword_match_ratio: float | None = Field(default=None, ge=0.0, le=1.0)


class SourceCitation(BaseModel):
    """定义由检索 metadata 生成的可追踪来源。 / Defines a traceable source citation built from retrieval metadata."""

    model_config = ConfigDict(frozen=True)

    document_id: str
    document_version_id: str
    source_name: str
    location: str
    score: float = Field(ge=0.0, le=1.0)
    content_type: DocumentContentType = "paragraph"
    modality: DocumentModality = "text"
    extraction_method: DocumentExtractionMethod | None = None
    image_id: str | None = None
    image_url: str | None = None
    image_index: int | None = Field(default=None, ge=1)
    mime_type: str | None = None
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    page: int | None = None
    section: str | None = None
    revised_at: str | None = None
    sheet: str | None = None
    cell_range: str | None = None
    rows: str | None = None
    citation_id: str | None = None


class CitationDetail(BaseModel):
    """定义重新授权后读取的来源和证据原文。 / Defines a source and its evidence text, read after authorizing again.

    ``passages`` holds every chunk of this source that was given to the model, in that order.
    """

    model_config = ConfigDict(frozen=True)

    document_id: str
    document_version_id: str
    source_name: str
    modality: DocumentModality = "text"
    image_url: str | None = None
    page: int | None = None
    section: str | None = None
    revised_at: str | None = None
    sheet: str | None = None
    cell_range: str | None = None
    rows: str | None = None
    passages: list[str]


class AnswerClaim(BaseModel):
    """定义一条结论及其来源编号。 / Defines one claim and the sources it cites.

    ``source_indices`` are 1-based positions in the ``sources`` of the same response. ``linked`` only
    means that the reference is valid, not that the source has been judged to support the claim.
    """

    model_config = ConfigDict(frozen=True)

    text: str
    source_indices: list[int] = Field(default_factory=list)
    citation_status: Literal["linked", "unlinked"]


class RagAnswerResponse(BaseModel):
    """定义有证据回答或无证据拒答的统一结果。 / Defines the unified result for evidence-backed answers or no-evidence refusals."""

    answer: str
    evidence_found: bool
    sources: list[SourceCitation]
    claims: list[AnswerClaim] = Field(default_factory=list)
