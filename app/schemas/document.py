from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


DocumentContentType = Literal["title", "key_value", "table", "note", "paragraph"]
DocumentModality = Literal["text", "image"]
DocumentExtractionMethod = Literal["text_layer", "native_excel", "ocr", "vision"]


class ParsedBlock(BaseModel):
    """表示解析器保留来源定位后的语义内容块。 / Represents a semantic content block with preserved source location."""

    model_config = ConfigDict(frozen=True)

    content: str
    content_type: DocumentContentType = "paragraph"
    modality: DocumentModality = "text"
    extraction_method: DocumentExtractionMethod | None = None
    image_id: str | None = None
    image_path: Path | None = None
    image_index: int | None = Field(default=None, ge=1)
    mime_type: str | None = None
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    page: int | None = None
    section: str | None = None
    chapter: str | None = None  # 章番号 / chapter number, e.g. "2"
    section_no: str | None = None  # 節番号 / section number, e.g. "2-11"
    heading: str | None = None  # 小見出し / sub-heading
    chunk_index: int | None = Field(default=None, ge=0)  # 文書内の読み順 / reading order, for neighbor lookup
    printed_page: int | None = None  # 紙面に印刷されたページ番号 / printed page number (P.xx targets)
    refs: str | None = None  # 参照先の印刷ページ番号(カンマ区切り) / referenced printed pages, e.g. "41,55"
    revised_at: str | None = None  # 条文の改正日(ISO) / revision date of a legal article, e.g. "2017-02-09"
    cites: str | None = None  # 明示的に引用された条文(カンマ区切り) / cited articles, e.g. "保安基準第32条第2項"
    sheet: str | None = None
    cell_range: str | None = None
    rows: str | None = None


class DocumentIngestionResult(BaseModel):
    """定义文档完成解析、存储和索引后的结果。 / Defines the result after document parsing, storage, and indexing."""

    document_id: str
    document_version_id: str
    status: str
    chunk_count: int
    stored_path: Path


class DocumentUploadResponse(BaseModel):
    """定义上传接口可安全返回给界面的处理结果。 / Defines the safe processing result returned by the upload API."""

    document_id: str
    document_version_id: str
    title: str
    status: Literal["active"]
    chunk_count: int


class DocumentVersionStatus(BaseModel):
    """定义文档管理界面显示的版本处理状态。 / Defines the document-version processing state shown in the management UI."""

    document_id: str
    document_version_id: str
    title: str
    version_label: str
    status: Literal["processing", "active", "failed", "inactive"]
