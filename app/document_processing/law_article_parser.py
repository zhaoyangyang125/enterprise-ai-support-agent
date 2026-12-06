"""道路運送車両の保安基準・細目告示の「1条1PDF」を、条・項・号の構造でChunk化する。
Chunks one-article-per-PDF legal texts (保安基準 / 細目告示) by article, paragraph and item.

- 短い条は1条を1 Chunk、長い条は項ごと、長い項は号ごとに分ける(項の最初の文を各 Chunk の頭に繰り返す)。
- ページ眉(文書名と改正日)・条見出しの繰り返し・ページ脚・ふりがな(小さい文字)は本文から外す。
- 改正日は revised_at、「保安基準第32条第2項」のような明示的な引用は cites に保存する。
Short articles stay whole; long ones split by paragraph, then by item (the paragraph lead is repeated).
"""
import re
import statistics
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

import pdfplumber

from app.schemas.document import ParsedBlock

_MAX_CHARS = 700
_LEAD_MAX = 150  # 続きの Chunk に繰り返す項の頭の最大文字数 / max chars of the paragraph lead repeated on continuations
_RUBY_RATIO = 0.75  # 本文の中央値よりこの比率より小さい文字はふりがな / chars smaller than this share of the median size are ruby

_HEADER = re.compile(
    r"^(道路運送車両の保安基準の細目を定める告示|道路運送車両の保安基準)【(\d{4})\.(\d{1,2})\.(\d{1,2})】$"
)
_ARTICLE_TITLE = re.compile(r"^第(\d+)条((?:の\d+)*)(?:（(.+)）)?$")  # 総則の条は見出しなし / general provisions have no title
_ARTICLE_PREFIX = re.compile(r"^第\d+条(?:の\d+)*\s*")
_FOOTER = re.compile(r"^－\d+－$")
_PARAGRAPH = re.compile(r"^([2-9２-９]|[1-9][0-9０-９]+)\s")
_ITEM = re.compile(r"^[一二三四五六七八九十]+[\s　]")
_SUB_ITEM = re.compile(r"^[イロハニホヘトチリヌルヲ][\s　]")
_CITE = re.compile(r"保安基準第(\d+)条((?:の\d+)*)(?:第(\d+)項)?")
_LAW_LABEL = {"道路運送車両の保安基準": "保安基準", "道路運送車両の保安基準の細目を定める告示": "細目告示"}


@dataclass
class _Unit:
    """項の中の1単位(項の頭の文、または1つの号)。 / One unit in a paragraph: the lead sentence or one item."""

    text: str
    page: int


@dataclass
class _Paragraph:
    number: int
    units: list[_Unit] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "\n".join(unit.text for unit in self.units)


def extract_citations(text: str) -> str | None:
    """「保安基準第32条第2項」のような明示的な引用を取り出す(重複なし、出現順)。 / Explicit citations, deduplicated, in order."""
    found: list[str] = []
    for match in _CITE.finditer(text):
        cite = f"保安基準第{match.group(1)}条{match.group(2)}"
        if match.group(3):
            cite += f"第{match.group(3)}項"
        if cite not in found:
            found.append(cite)
    return ",".join(found) or None


def _split_sentences(text: str, limit: int) -> list[str]:
    """「。」の位置で limit 文字以内にまとめて分ける。1文が長すぎる場合は limit で切る。 / Packs sentences up to limit; hard-cuts an oversized one."""
    sentences = [part for part in re.split(r"(?<=。)", text) if part]
    pieces: list[str] = []
    current = ""
    for sentence in sentences:
        while len(sentence) > limit:
            if current:
                pieces.append(current)
                current = ""
            pieces.append(sentence[:limit])
            sentence = sentence[limit:]
        if current and len(current) + len(sentence) > limit:
            pieces.append(current)
            current = ""
        current += sentence
    if current:
        pieces.append(current)
    return pieces


class LawArticleParser:
    """条文PDFを、出典(条・項・改正日)付きの Chunk に分ける。 / Parses an article PDF into chunks that keep article, paragraph and revision date."""

    def parse(self, path: Path) -> list[ParsedBlock]:
        pages: list[list[str]] = []
        with pdfplumber.open(path) as pdf:
            for page in pdf.pages:
                pages.append(self._page_lines(page))
        return self.parse_pages(pages)

    @staticmethod
    def _page_lines(page) -> list[str]:
        """小さい文字(ふりがな)を除いてから行を取り出す。 / Drops small characters (ruby) before reading lines."""
        sizes = [char["size"] for char in page.chars]
        if sizes:
            cutoff = statistics.median(sizes) * _RUBY_RATIO
            page = page.filter(lambda obj: obj.get("object_type") != "char" or obj["size"] >= cutoff)
        return (page.extract_text() or "").split("\n")

    def parse_pages(self, pages: list[list[str]]) -> list[ParsedBlock]:
        """ページごとの行リストを Chunk にする(PDFを使わずに試せる)。 / Pure step: page lines in, chunks out."""
        law = revised_at = None
        number = title = None
        body: list[tuple[str, int]] = []
        for page_no, lines in enumerate(pages, start=1):
            for raw in lines:
                line = unicodedata.normalize("NFC", raw.strip())
                if not line or _FOOTER.match(line):
                    continue
                header = _HEADER.match(line)
                if header:
                    law = _LAW_LABEL[header.group(1)]
                    revised_at = f"{header.group(2)}-{int(header.group(3)):02d}-{int(header.group(4)):02d}"
                    continue
                article = _ARTICLE_TITLE.match(line)
                if article:
                    number, title = f"第{article.group(1)}条{article.group(2)}", article.group(3) or ""
                    continue
                if title and line == f"（{title}）":
                    continue
                body.append((line, page_no))
        if law is None or number is None or title is None or not body:
            raise ValueError("Not a 保安基準 / 細目告示 article PDF")
        paragraphs = self._paragraphs(body)
        return self._blocks(paragraphs, law, number, title, revised_at)

    @staticmethod
    def _paragraphs(body: list[tuple[str, int]]) -> list[_Paragraph]:
        """行を項(1,2,3…)と、その中の号・イロハに分ける。 / Groups lines into paragraphs, then items and sub-items."""
        paragraphs = [_Paragraph(number=1)]
        for line, page in body:
            if not paragraphs[0].units and not paragraphs[0].text:
                line = _ARTICLE_PREFIX.sub("", line, count=1)
            marker = _PARAGRAPH.match(line)
            if marker and int(unicodedata.normalize("NFKC", marker.group(1))) == paragraphs[-1].number + 1:
                paragraphs.append(_Paragraph(number=paragraphs[-1].number + 1))
                paragraphs[-1].units.append(_Unit(line, page))  # 項番号を残す / keep the paragraph number in the text
                continue
            current = paragraphs[-1]
            starts_unit = bool(_ITEM.match(line) or _SUB_ITEM.match(line)) or not current.units
            if starts_unit:
                current.units.append(_Unit(line, page))
            else:
                current.units[-1].text += line  # 折り返し行は直接つなぐ / wrapped lines are joined directly
        return [p for p in paragraphs if p.units]

    def _blocks(self, paragraphs: list[_Paragraph], law: str, number: str, title: str,
                revised_at: str | None) -> list[ParsedBlock]:
        base = f"{law} / {number} {title}".rstrip()
        total = sum(len(p.text) for p in paragraphs)
        pieces: list[tuple[str, str, int]] = []  # (breadcrumb, text, page)
        if total <= _MAX_CHARS:
            pieces.append((base, "\n".join(p.text for p in paragraphs), paragraphs[0].units[0].page))
        else:
            for paragraph in paragraphs:
                label = f"{base} / 第{paragraph.number}項"
                for text, page in self._split_paragraph(paragraph):
                    pieces.append((label, text, page))
        return [
            ParsedBlock(
                content=f"[{breadcrumb}]\n{text}",
                content_type="paragraph",
                extraction_method="text_layer",
                page=page,
                section=breadcrumb,
                chapter=law,
                section_no=number,
                heading=title or None,
                chunk_index=index,
                revised_at=revised_at,
                cites=extract_citations(text),
            )
            for index, (breadcrumb, text, page) in enumerate(pieces)
        ]

    @staticmethod
    def _split_paragraph(paragraph: _Paragraph) -> list[tuple[str, int]]:
        """項が長ければ、号ごとにまとめ、頭の文を各 Chunk の先頭に繰り返す。 / Long paragraphs are packed by item with the lead repeated."""
        if len(paragraph.text) <= _MAX_CHARS:
            return [(paragraph.text, paragraph.units[0].page)]
        lead = paragraph.units[0]
        if len(lead.text) > _MAX_CHARS // 2:
            # 頭の文が長い(号に分かれない)ときは、繰り返さず文の区切りで分ける。 / A long lead (no items) is split by sentence without repeating.
            return [(piece, lead.page) for piece in _split_sentences(paragraph.text, _MAX_CHARS)]
        repeated = lead.text[:_LEAD_MAX]
        out: list[tuple[str, int]] = []
        current: list[str] = [lead.text]
        current_page = lead.page
        size = len(lead.text)
        for unit in paragraph.units[1:]:
            room = _MAX_CHARS - len(repeated) - 1
            for part in (_split_sentences(unit.text, room) if len(unit.text) > room else [unit.text]):
                if size + len(part) + 1 > _MAX_CHARS and len(current) > 1:
                    out.append(("\n".join(current), current_page))
                    current, size, current_page = [repeated], len(repeated), unit.page
                current.append(part)
                size += len(part) + 1
        out.append(("\n".join(current), current_page))
        return out
