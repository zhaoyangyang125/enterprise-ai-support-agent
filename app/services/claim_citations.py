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

_FENCE = re.compile(r"\A```[a-zA-Z]*\s*(.*?)\s*```\Z", re.DOTALL)
# Fillers classified as letters or symbols despite rendering as blanks.
_BLANK_CHARACTERS = frozenset("\u115f\u1160\u2800\u3164\uffa0")
_SURROGATE = re.compile("[\ud800-\udfff]")
_ESCAPED_SPACE = re.compile(r"\\+[nrt]")
_ESCAPED_CODE = re.compile(r"\\+u00(22|27|5b|7b)", re.IGNORECASE)
_QUOTES = str.maketrans({"\\": None, "“": '"', "”": '"', "‘": "'", "’": "'"})
# Matched after undoing escapes. Mentioning {ID}, ["A"] or a code fence in prose is not structured output.
_STRUCTURED = re.compile(
    r"""
      \{ \s* (?P<q>["']) [^"'\n]* (?P=q) \s* :                      # {"any key":
    | \{ \s* ["'] [^"'\n]* \Z                                       # {"cut off
    | \{ \s* (?:claims|text|evidence_numbers|answer) \s* :         # {text: ...
    | ["']? claims ["']? \s* : \s* \[
    | evidence_numbers
    | \A [\s"']* (?:```\w*\s*)? ["']* (?:\{\s*\Z | \[\s*(?:\Z | [\[{] | ["'][^\]]*\Z))
    """,
    re.IGNORECASE | re.VERBOSE,
)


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


def _looks_structured(text: str) -> bool:
    """识别模型的结构化输出，包括重复编码和被截断的。 / Spots structured output, also re-encoded or cut off."""
    text = "".join(char for char in unicodedata.normalize("NFKC", text) if unicodedata.category(char) != "Cf")
    text = _ESCAPED_CODE.sub(lambda match: chr(int(match.group(1), 16)), text)
    return _STRUCTURED.search(_ESCAPED_SPACE.sub(" ", text).translate(_QUOTES)) is not None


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
    fenced = _FENCE.match(text)
    try:
        body = json.loads(fenced.group(1) if fenced else text)
    except (ValueError, RecursionError):
        body = None
    if not isinstance(body, (dict, list)):
        usable = _is_visible(text) and not _looks_structured(text)
        return GeneratedAnswer(text if usable else UNUSABLE_ANSWER_MESSAGE)

    items = body.get("claims") if isinstance(body, dict) else None
    claims: list[DraftClaim] = []
    for item in items if isinstance(items, list) else []:
        claim_text = item.get("text") if isinstance(item, dict) else None
        claim_text = _SURROGATE.sub("", claim_text).strip() if isinstance(claim_text, str) else ""
        if not _is_visible(claim_text) or _looks_structured(claim_text):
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
