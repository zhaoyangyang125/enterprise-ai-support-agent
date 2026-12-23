"""逐结论绑定来源：模型只给证据编号，来源信息全部由服务端决定。

Binds each generated claim to evidence. The model only proposes evidence numbers;
the server checks them and supplies every piece of source metadata.
"""

import json
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass

from app.schemas.rag import AnswerClaim


UNUSABLE_ANSWER_MESSAGE = (
    "回答を正しい形式で生成できませんでした。参照元の資料を確認するか、もう一度お試しください。"
)

# Shared by both providers, so that they cannot drift apart.
CLAIM_INSTRUCTIONS = (
    'Return only a JSON object of the form {"claims": [{"text": "...", "evidence_numbers": [1]}]}. '
    "Split the answer into short, self-contained claims in reading order. In evidence_numbers, list the "
    "numbers of every supplied evidence item that directly supports that claim, or [] if none does. "
    "Never put evidence numbers, file names or page numbers in text as a citation. If the evidence is "
    "insufficient, return a single claim that says so with an empty evidence_numbers."
)

CLAIM_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "claims": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "evidence_numbers": {"type": "array", "items": {"type": "integer"}},
                },
                "required": ["text", "evidence_numbers"],
            },
        },
    },
    "required": ["claims"],
}

# Fillers classified as letters or symbols despite rendering as blanks.
_BLANK_CHARACTERS = frozenset("\u115f\u1160\u2800\u3164\uffa0")
_SURROGATE = re.compile("[\ud800-\udfff]")
_ESCAPED_SPACE = re.compile(r"(?<!\\)\\+[nrt]")
_ESCAPED_CODE = re.compile(r"(?<!\\)\\+u00(22|27|5b|7b)", re.IGNORECASE)
_ESCAPED_TEXT = re.compile(r"\\u[0-9a-f]{4}", re.IGNORECASE)
_FENCE_START = re.compile(r"```\w*")
_QUOTES = str.maketrans({"\\": None, "“": '"', "”": '"', "‘": "'", "’": "'"})
# Both run on model output while holding the GIL, so no pattern may backtrack over a long run.
# They expect escapes undone and whitespace collapsed to single spaces. Mentioning {ID}, ["A"],
# [[note]] or a code fence in prose is not structured output.
_STRUCTURED = re.compile(
    r"""
      \{ [ ]? (?: (?P<q>["']) [^"']* (?: (?P=q) [ ]? (?: : | \Z) | \Z )    # {"any key": or {"cut off
                | (?:claims|text|evidence_numbers|answer) [ ]? (?: : | \Z)  # {text: ...
                | \Z )
    | claims ["']? [ ]? : [ ]? \[
    | evidence_numbers
    """,
    re.IGNORECASE | re.VERBOSE,
)
_CUT_OFF_LIST = re.compile(r"""\[[\[ ]*(?:\Z|["'][^\]]*\Z)""")


@dataclass(frozen=True)
class DraftClaim:
    """模型提出、尚未校验的结论。 / A claim as the model proposed it; its numbers are untrusted."""

    text: str
    evidence_numbers: tuple[object, ...] = ()


class GeneratedAnswer(str):
    """可当普通字符串使用的回答，另带未校验的结论。

    An answer usable as a plain string, so every existing AnswerGenerator caller keeps working,
    that also carries the unchecked claims.
    """

    claims: tuple[DraftClaim, ...]

    def __new__(cls, text: str, claims: Sequence[DraftClaim] = ()) -> "GeneratedAnswer":
        answer = super().__new__(cls, text)
        answer.claims = tuple(claims)
        return answer


def _strip_fence(text: str) -> str:
    """去掉包住整段回答的代码块标记。 / Removes a code fence that wraps the whole reply."""
    opening = _FENCE_START.match(text)
    if opening is None or not text.endswith("```") or len(text) < opening.end() + 3:
        return text
    return text[opening.end():-3].strip()


def _looks_structured(text: str) -> bool:
    """识别模型的结构化输出，包括重复编码和被截断的。 / Spots structured output, also re-encoded or cut off."""
    # Marks go first: normalizing a long run of them takes quadratic time.
    text = "".join(char for char in text if char.isspace() or unicodedata.category(char)[0] not in "CM")
    text = unicodedata.normalize("NFKC", text)
    text = _ESCAPED_CODE.sub(lambda match: chr(int(match.group(1), 16)), text)
    text = " ".join(_ESCAPED_SPACE.sub(" ", text).translate(_QUOTES).split())
    head = _FENCE_START.sub("", text.lstrip(" \"'"), count=1).lstrip(" \"'")
    return _STRUCTURED.search(text) is not None or _CUT_OFF_LIST.match(head) is not None


def _readable(text: str) -> str | None:
    """返回可以展示的文字；不能展示时返回 None。 / Returns text fit to show, or None."""
    text = _SURROGATE.sub("", text).strip()
    if "\\" in text and text.startswith('"'):
        try:
            decoded = json.loads(text)  # Prose that the model encoded once too often.
        except (ValueError, RecursionError):
            decoded = None
        if isinstance(decoded, str):
            text = _SURROGATE.sub("", decoded).strip()
    if not _is_visible(text) or _ESCAPED_TEXT.search(text) or _looks_structured(text):
        return None
    return text


def _is_visible(text: str) -> bool:
    """排除只有空白或零宽字符的文字。 / Rejects text made only of spaces, controls or zero-width characters."""
    return any(unicodedata.category(char)[0] in "LNPS" and char not in _BLANK_CHARACTERS for char in text)


def parse_generated_answer(raw: str) -> GeneratedAnswer:
    """解析模型输出；格式不对时安全降级，不展示原始结构。

    Reads the model's output. Plain prose stays usable without claims; broken structured
    output is replaced by a fixed message and never shown.
    """
    # A lone surrogate cannot be encoded as UTF-8 and would fail the whole request.
    text = _SURROGATE.sub("", raw).strip().strip("\ufeff").strip()
    try:
        body = json.loads(_strip_fence(text))
    except (ValueError, RecursionError):
        body = text
    if isinstance(body, (str, int, float)) and not isinstance(body, bool):
        return GeneratedAnswer(_readable(text) or UNUSABLE_ANSWER_MESSAGE)

    items = body.get("claims") if isinstance(body, dict) else None
    claims: list[DraftClaim] = []
    for item in items if isinstance(items, list) else []:
        claim_text = item.get("text") if isinstance(item, dict) else None
        claim_text = _readable(claim_text) if isinstance(claim_text, str) else None
        if claim_text is None:
            # Dropping one claim could silently change the meaning of the rest.
            return GeneratedAnswer(UNUSABLE_ANSWER_MESSAGE)
        numbers = item.get("evidence_numbers")
        claims.append(DraftClaim(claim_text, tuple(numbers) if isinstance(numbers, list) else ()))
    if not claims:
        return GeneratedAnswer(UNUSABLE_ANSWER_MESSAGE)
    return GeneratedAnswer("\n".join(claim.text for claim in claims), claims)


def bind_claims(answer: str, source_index_by_evidence: Sequence[int]) -> list[AnswerClaim]:
    """把证据编号换成 sources 编号，丢弃一切无效编号。

    Turns evidence numbers into 1-based positions in ``sources``. ``source_index_by_evidence[i]``
    is the source of evidence ``i + 1``; numbers that were never supplied are dropped.
    """
    if not isinstance(answer, GeneratedAnswer):
        return []
    bound: list[AnswerClaim] = []
    for claim in answer.claims:
        indices = sorted({
            source_index_by_evidence[number - 1]
            for number in claim.evidence_numbers
            # type() rather than isinstance(): True would otherwise count as 1.
            if type(number) is int and 1 <= number <= len(source_index_by_evidence)
        })
        bound.append(AnswerClaim(text=claim.text, source_indices=indices,
                                 citation_status="linked" if indices else "unlinked"))
    return bound
