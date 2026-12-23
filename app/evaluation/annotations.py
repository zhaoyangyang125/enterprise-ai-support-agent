"""人工标注的格式与离线校验。 / Format and offline validation of human annotations.

校验直接读取原始 PDF 和 Excel，不经过本系统的解析、切分或检索，避免用系统自己的输出证明标注正确。
Validation reads the original files directly, never the parsed or indexed output of the system under test.
问题只报告题号、字段和原因，不含答案或原文。 / Issues name the item, field and reason, never annotation content.
"""

import hashlib
import json
import re
import unicodedata
import warnings
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal

import pymupdf
from openpyxl import load_workbook
from openpyxl.utils.cell import coordinate_to_tuple
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictInt, StringConstraints, ValidationError

MINIMUM_QUOTE_LENGTH = 8
_UNREADABLE = object()  # already reported; distinct from a line that says null

EXCEL_ROWS, EXCEL_COLUMNS = 1_048_576, 16_384
# 归类为文字或符号、实际显示为空白的字符。 / Classified as letters or symbols, but displayed as blanks.
_BLANK_CHARACTERS = frozenset("\u115f\u1160\u2800\u3164\uffa0")


def _visible(value: str) -> str:
    if not any(unicodedata.category(char)[0] in "LNPS" and char not in _BLANK_CHARACTERS for char in value):
        raise ValueError("no visible character")
    return value


Text = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1), AfterValidator(_visible)]
Identifier = Annotated[str, StringConstraints(strict=True, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,59}$")]
Sha256 = Annotated[str, StringConstraints(strict=True, pattern=r"^[0-9a-f]{64}$")]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SourceDocument(_Model):
    """标注所依据的一个原始文件。 / One original file the annotations are based on."""

    document_id: Identifier
    version_id: Identifier
    file_name: Annotated[str, StringConstraints(strict=True, pattern=r"^[^/\\:]+\.(pdf|xlsx)$")]
    sha256: Sha256


class Header(_Model):
    """文件第一行：格式版本和语料身份。 / The first line: format version and corpus identity."""

    format_version: Literal[1]
    dataset: Identifier
    corpus_version: Identifier
    documents: list[SourceDocument] = Field(min_length=1)


class Fact(_Model):
    """答对所必需的一个事实。 / One fact a correct answer must contain."""

    id: Identifier
    text: Text


class Evidence(_Model):
    """一条关键句及其位置；支持同一事实的多条互为替代。
    A key sentence and its location; several supporting the same fact are alternatives."""

    document_id: Identifier
    version_id: Identifier
    page: Annotated[StrictInt, Field(ge=1)] | None = None
    sheet: Text | None = None
    cell: Annotated[str, StringConstraints(strict=True, pattern=r"^[A-Z]{1,3}[1-9][0-9]{0,6}$")] | None = None
    kind: Literal["text", "image"] = "text"
    quote: Text
    supports: list[Identifier] = Field(min_length=1)


class Refusal(_Model):
    """应当拒答的条件和原因。 / When and why the system must refuse."""

    condition: Literal["not_in_corpus", "no_permission"]
    reason: Text


class Review(_Model):
    """人工复核结果；通过时绑定当时的内容。 / The human review, bound to the content it approved."""

    status: Literal["pending", "approved", "changes_requested"]
    reviewer: Text | None = None
    reviewed_on: Annotated[str, StringConstraints(strict=True, pattern=r"^\d{4}-\d{2}-\d{2}$")] | None = None
    content_sha256: Sha256 | None = None
    comment: Text | None = None


class Annotation(_Model):
    """一道题的标注。 / The annotation of one question."""

    id: Identifier
    question: Text
    expectation: Literal["answer", "refuse"]
    reference_answer: Text | None = None
    facts: list[Fact] = Field(default_factory=list)
    evidence: list[Evidence] = Field(default_factory=list)
    refusal: Refusal | None = None
    note: Text | None = None
    annotator: Text
    review: Review


@dataclass(frozen=True)
class QuestionSet:
    """标注必须逐题对齐的题目，以及可选的文件清单。 / The questions to align with, and optionally their files."""

    questions: Mapping[str, tuple[str, bool]]  # id -> (question, should be answered)
    documents: Mapping[str, tuple[str, str]] | None = None  # document_id -> (version_id, file_name)


@dataclass(frozen=True)
class Issue:
    """一处不合格；不含标注内容。 / One violation, without any annotation content."""

    where: str
    field: str
    reason: str

    def __str__(self) -> str:
        return f"{self.where}: {self.field}: {self.reason}"


@dataclass
class Report:
    """校验结果。 / The outcome of a validation."""

    header: Header | None = None
    annotations: list[Annotation] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)

    def summary(self) -> dict[str, int]:
        kinds = Counter(evidence.kind for item in self.annotations for evidence in item.evidence)
        reviews = Counter(item.review.status for item in self.annotations)
        return {
            "items": len(self.annotations),
            "answer": sum(item.expectation == "answer" for item in self.annotations),
            "refuse": sum(item.expectation == "refuse" for item in self.annotations),
            "approved": reviews["approved"],
            "pending": reviews["pending"],
            "changes_requested": reviews["changes_requested"],
            "quotes_checked": kinds["text"],
            "image_quotes_for_human_check": kinds["image"],
            "issues": len(self.issues),
        }


def normalize(text: str) -> str:
    """统一全半角并去掉空白，抵消 PDF 换行；其他差异都算不一致。
    Fold width variants and remove whitespace without folding unrelated compatibility characters."""

    folded = re.sub(
        r"[！-～｡-ﾟﾠ-ￜ￠-￮]+", lambda match: unicodedata.normalize("NFKC", match.group()), text
    )
    return re.sub(r"\s+", "", folded)


def content_sha256(header: Header, item: Annotation) -> str:
    """复核所确认的内容和结论，含语料身份；改动任何一项都使复核失效。
    What was reviewed and decided, including the corpus identity; changing any of it voids the review."""

    content = [header.model_dump(), item.model_dump(exclude={"review": {"content_sha256"}})]
    return hashlib.sha256(json.dumps(content, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def validate(annotations_path: Path, corpus_directory: Path, question_set: QuestionSet) -> Report:
    """校验格式、题目对齐、复核状态和每条关键句。 / Checks format, alignment, reviews and every key sentence."""

    report = Report()
    lines = _read_lines(annotations_path, report)
    if lines:
        number, values = lines[0]
        report.header = _parse(Header, values, f"line {number}", report)
    seen: Counter[str] = Counter()
    for number, values in lines[1:]:
        raw_id = values.get("id") if isinstance(values, dict) else None
        # 只有题集内的编号才会写进输出，避免把误填的内容带出来。 / Only known IDs are echoed.
        known = isinstance(raw_id, str) and raw_id in question_set.questions
        if known:
            seen[raw_id] += 1
        where = raw_id if known else f"line {number}"
        item = _parse(Annotation, values, where, report)
        if item is None:
            continue
        if not known:
            report.issues.append(Issue(where, "id", "is not in the question set"))
            continue
        report.annotations.append(item)
        _check_question(item, question_set.questions[item.id], report)
        _check_structure(item, report)
        if report.header is not None:
            _check_review(report.header, item, report)
    for question_id in question_set.questions:
        if seen[question_id] == 0:
            report.issues.append(Issue(question_id, "id", "has no annotation"))
        elif seen[question_id] > 1:
            report.issues.append(Issue(question_id, "id", "is annotated more than once"))
    if report.header is not None:
        _check_sources(report.header, report, corpus_directory, question_set)
    return report


def _read_lines(path: Path, report: Report) -> list[tuple[int, Any]]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        report.issues.append(Issue("file", "annotations", "cannot be read as UTF-8"))
        return []
    result: list[tuple[int, Any]] = []
    # 只按换行符分行：U+2028 等字符可以合法地出现在 JSON 字符串里。
    # Split on newlines only: U+2028 and similar characters are legal inside JSON strings.
    for number, line in enumerate(text.split("\n"), start=1):
        if not line.strip():
            continue
        try:
            result.append((number, json.loads(line, object_pairs_hook=_unique_keys)))
        except (ValueError, RecursionError):
            report.issues.append(Issue(f"line {number}", "json", "is not valid JSON or repeats a key"))
            result.append((number, _UNREADABLE))
    if not result:
        report.issues.append(Issue("file", "annotations", "is empty"))
    return result


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("repeated key")
    return values


def _parse(model: type[BaseModel], values: Any, where: str, report: Report) -> Any:
    if values is _UNREADABLE:
        return None
    try:
        return model.model_validate(values)
    except ValidationError as error:
        for detail in error.errors(include_input=False, include_url=False, include_context=False):
            location = detail["loc"]
            if detail["type"] == "extra_forbidden":
                # 多余字段的名称来自文件，不输出。 / The unknown name comes from the file, so it is not echoed.
                location = location[:-1]
                reason = "has an unknown field"
            else:
                reason = f"is invalid ({detail['type']})"
            report.issues.append(Issue(where, ".".join(map(str, location)) or "item", reason))
    return None


def _check_question(item: Annotation, expected: tuple[str, bool], report: Report) -> None:
    question, should_answer = expected
    if item.question != question:
        report.issues.append(Issue(item.id, "question", "differs from the question set"))
    if (item.expectation == "answer") != should_answer:
        report.issues.append(Issue(item.id, "expectation", "differs from the question set"))


def _check_structure(item: Annotation, report: Report) -> None:
    def add(name: str, reason: str) -> None:
        report.issues.append(Issue(item.id, name, reason))

    if item.expectation == "refuse":
        if item.refusal is None:
            add("refusal", "is required when the system must refuse")
        for name in ("reference_answer", "facts", "evidence"):
            if getattr(item, name):
                add(name, "must be empty when the system must refuse")
        return
    if item.refusal is not None:
        add("refusal", "must be empty when an answer is expected")
    for name in ("reference_answer", "facts", "evidence"):
        if not getattr(item, name):
            add(name, "is required when an answer is expected")
    fact_ids = [fact.id for fact in item.facts]
    if len(set(fact_ids)) != len(fact_ids):
        add("facts", "repeats a fact ID")
    supported = {fact_id for evidence in item.evidence for fact_id in evidence.supports}
    if supported - set(fact_ids):
        add("evidence", "supports a fact that does not exist")
    if set(fact_ids) - supported:
        add("facts", "contains a fact without a key sentence")


def _check_review(header: Header, item: Annotation, report: Report) -> None:
    def add(name: str, reason: str) -> None:
        report.issues.append(Issue(item.id, f"review.{name}", reason))

    review = item.review
    if review.status == "pending":
        for name in ("reviewer", "reviewed_on", "content_sha256"):
            if getattr(review, name) is not None:
                add(name, "must be empty while the review is pending")
        return
    for name in ("reviewer", "reviewed_on", "content_sha256"):
        if getattr(review, name) is None:
            add(name, "is required once reviewed")
    if review.reviewer is not None and normalize(review.reviewer).casefold() == normalize(item.annotator).casefold():
        add("reviewer", "must not be the annotator")
    if review.reviewed_on is not None:
        try:
            # 留一天余量，抵消时区差。 / One day of slack absorbs time zones.
            if date.fromisoformat(review.reviewed_on) > date.today() + timedelta(days=1):
                add("reviewed_on", "is in the future")
        except ValueError:
            add("reviewed_on", "is not a valid date")
    if review.content_sha256 is not None and review.content_sha256 != content_sha256(header, item):
        add("content_sha256", "does not match the content, which changed after the review")


def _check_sources(header: Header, report: Report, directory: Path, question_set: QuestionSet) -> None:
    """先确认文件就是标注时的版本，再到原文中逐条核对。
    Confirms the files are the annotated versions, then checks each key sentence in them."""

    documents: dict[str, SourceDocument] = {}
    for document in header.documents:
        if document.document_id in documents:
            report.issues.append(Issue("header", "documents", "repeats a document ID"))
        documents[document.document_id] = document
    if question_set.documents is not None:
        listed = {key: (value.version_id, value.file_name) for key, value in documents.items()}
        if listed != dict(question_set.documents):
            report.issues.append(Issue("header", "documents", "differ from the files of the question set"))

    by_document: dict[str, list[tuple[Annotation, int, Evidence]]] = {}
    for item in report.annotations:
        for index, evidence in enumerate(item.evidence):
            source = documents.get(evidence.document_id)
            name = f"evidence.{index}"
            if source is None:
                report.issues.append(Issue(item.id, f"{name}.document_id", "is not listed in the header"))
            elif evidence.version_id != source.version_id:
                report.issues.append(Issue(item.id, f"{name}.version_id", "is not the annotated version"))
            else:
                by_document.setdefault(source.document_id, []).append((item, index, evidence))

    for number, document in enumerate(documents.values(), 1):
        where = f"document {number}"
        path = directory / document.file_name
        try:
            content = path.read_bytes()
        except (OSError, ValueError):
            report.issues.append(Issue(where, "file_name", "cannot be read"))
            continue
        if hashlib.sha256(content).hexdigest() != document.sha256:
            report.issues.append(Issue(where, "sha256", "does not match the file"))
            continue
        check = _check_pdf if path.suffix == ".pdf" else _check_workbook
        try:
            with _silent_libraries():
                for item, index, name, reason in check(path, by_document.get(document.document_id, [])):
                    report.issues.append(Issue(item.id, f"evidence.{index}.{name}", reason))
        except Exception:
            # 解析库的错误信息可能带出原文，只报告文件。 / Library messages may quote the source, so only name the file.
            report.issues.append(Issue(where, "file_name", "cannot be parsed"))


@contextmanager
def _silent_libraries() -> Iterator[None]:
    """MuPDF 和 openpyxl 会自行打印带原文的提示，读取期间关闭。
    MuPDF and openpyxl print messages that quote the source, so silence them while reading."""

    errors, notices = pymupdf.TOOLS.mupdf_display_errors(), pymupdf.TOOLS.mupdf_display_warnings()
    pymupdf.TOOLS.mupdf_display_errors(False)
    pymupdf.TOOLS.mupdf_display_warnings(False)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            yield
    finally:
        pymupdf.TOOLS.mupdf_display_errors(errors)
        pymupdf.TOOLS.mupdf_display_warnings(notices)


_Located = Iterable[tuple[Annotation, int, Evidence]]
_Found = Iterable[tuple[Annotation, int, str, str]]


def _check_pdf(path: Path, located: _Located) -> _Found:
    with pymupdf.open(path) as pdf:
        for item, index, evidence in located:
            if evidence.page is None or evidence.sheet is not None or evidence.cell is not None:
                yield item, index, "page", "is the only location a PDF source takes"
            elif evidence.page > pdf.page_count:
                yield item, index, "page", "does not exist"
            elif evidence.kind == "image":
                if not pdf[evidence.page - 1].get_images():
                    yield item, index, "kind", "says image, but the page has none"
            elif len(normalize(evidence.quote)) < MINIMUM_QUOTE_LENGTH:
                yield item, index, "quote", "is too short to identify a sentence"
            elif normalize(evidence.quote) not in normalize(pdf[evidence.page - 1].get_text()):
                yield item, index, "quote", "was not found on the page"


def _check_workbook(path: Path, located: _Located) -> _Found:
    workbook = load_workbook(path, data_only=True)
    try:
        worksheets = {sheet.title for sheet in workbook.worksheets}  # without chart sheets, which have no cells
        for item, index, evidence in located:
            if evidence.page is not None or evidence.sheet is None or evidence.cell is None:
                yield item, index, "cell", "and sheet are the only location an Excel source takes"
                continue
            row, column = coordinate_to_tuple(evidence.cell)
            if evidence.sheet not in worksheets:
                yield item, index, "sheet", "does not exist"
            elif row > EXCEL_ROWS or column > EXCEL_COLUMNS:
                yield item, index, "cell", "does not exist"
            elif evidence.kind == "image":
                anchors = {(image.anchor._from.row + 1, image.anchor._from.col + 1)
                           for image in workbook[evidence.sheet]._images if hasattr(image.anchor, "_from")}
                if (row, column) not in anchors:
                    yield item, index, "kind", "says image, but none starts at the cell"
            else:
                value = workbook[evidence.sheet][evidence.cell].value
                quote, source = normalize(evidence.quote), normalize("" if value is None else str(value))
                if quote not in source:
                    yield item, index, "quote", "was not found in the cell"
                elif quote != source and len(quote) < MINIMUM_QUOTE_LENGTH:
                    yield item, index, "quote", "is too short to identify a sentence"
    finally:
        workbook.close()
