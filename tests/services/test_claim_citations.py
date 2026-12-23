"""Claims are bound to evidence by the server; the model only proposes evidence numbers."""

import json
import time

import pytest

from app.schemas.rag import AnswerClaim
from app.services.claim_citations import (
    UNUSABLE_ANSWER_MESSAGE,
    DraftClaim,
    GeneratedAnswer,
    bind_claims,
    parse_generated_answer,
)


PROSE = [
    "残りは8日です。", "[重要] 上限は3000円です。", "8", "上限: 3000円", "{ID} は必須です。",
    "```SELECT 1``` を実行します。", '設定ファイルの "text": に文言を書きます。', '["A"] を選択します。',
    r"C:\new\text に保存します。", "“走行中は操作できません”と表示します。", "[1] 規程を参照します。",
    "[[重要]] 上限は3000円です。", "[{ID}] は必須です。", '"走行中" と表示します。',
]
_SHAPE = '{"claims": [{"text": "secret-shape", "evidence_numbers": [1]}]}'
_TWICE = json.dumps(_SHAPE)
# Structured output in forms that a claim's text can carry as well as a whole reply.
STRUCTURED = {
    "json": _SHAPE,
    "twice": _TWICE,
    "three times": json.dumps(_TWICE),
    "twice, cut off": _TWICE[:-30],
    "twice, no outer quotes": _TWICE[1:-1],
    "twice, indented": json.dumps(json.dumps({"answer": "secret-shape"}, indent=2)),
    "twice, other key": json.dumps('{"answer": "secret-shape"}'),
    "twice, unicode escapes": r'"\u007b\u0022answer\u0022: \u0022secret-shape\u0022}"',
    "after prose": "結果: " + _TWICE,
    "after prose, other key": '回答: {"answer": "secret-shape"}',
    "after prose, python": "回答: {'answer': 'secret-shape'}",
    "after prose, capital keys": '回答 {"Claims": [{"Text": "secret-shape"}]}',
    "after prose, cut off": '回答: {"secret-shape',
    "after prose, fenced": '以下です。\n```json\n{"answer": "secret-shape"}\n```',
    "bom": '\ufeff{"answer": "secret-shape"',
    "control character inside": '回答: {\x01"answer": "secret-shape"',
    "combining character inside": '回答: {\u034f"answer": "secret-shape"',
    "zero-width inside": '{\u200b"answer": "secret-shape"',
    "unquoted keys": "claims: [{text: secret-shape}]",
    "curly quotes": "{“answer”: “secret-shape”}",
    "full-width": "｛＂answer＂：＂secret-shape＂｝",
    "tail only": 'secret-shape", "evidence_numbers": [1]}]}',
    "list cut off": '["secret-shape',
    "cut off after a key": "{'claims'",
    "cut off after a brace": "結果: {",
    "cut off after a bare key": "結果: {claims",
    "escaped prose without quotes": r"\u6b8b\u308a\u306f8\u65e5",
}


def _raw(*claims: object) -> str:
    return json.dumps({"claims": list(claims)}, ensure_ascii=False)


def test_answer_text_is_the_claims_in_order() -> None:
    answer = parse_generated_answer(_raw(
        {"text": " 上限は3000円です。 ", "evidence_numbers": [1, 2]},
        {"text": "領収書が必要です。", "evidence_numbers": []},
    ))
    assert answer == "上限は3000円です。\n領収書が必要です。"
    assert answer.claims == (DraftClaim("上限は3000円です。", (1, 2)), DraftClaim("領収書が必要です。", ()))


def test_fenced_json_is_accepted() -> None:
    raw = "```json\n" + _raw({"text": "8日です。", "evidence_numbers": [1]}) + "\n```"
    assert parse_generated_answer(raw).claims == (DraftClaim("8日です。", (1,)),)


@pytest.mark.parametrize("text", PROSE)
def test_prose_that_mentions_braces_or_code_is_kept_in_claims(text: str) -> None:
    answer = parse_generated_answer(_raw({"text": text, "evidence_numbers": [1]}))
    assert answer == text and answer.claims == (DraftClaim(text, (1,)),)


@pytest.mark.parametrize("shape", [s for n, s in STRUCTURED.items() if n != "json"],
                         ids=[n for n in STRUCTURED if n != "json"])
def test_structured_text_is_never_shown_as_a_reply(shape: str) -> None:
    assert parse_generated_answer(shape) == UNUSABLE_ANSWER_MESSAGE


@pytest.mark.parametrize("shape", STRUCTURED.values(), ids=STRUCTURED)
def test_structured_text_is_never_shown_as_a_claim(shape: str) -> None:
    answer = parse_generated_answer(_raw({"text": shape, "evidence_numbers": [1]}))
    assert answer == UNUSABLE_ANSWER_MESSAGE and answer.claims == ()


@pytest.mark.parametrize("text", [
    "\u200b", "\ufeff", " \u3000\n", "\x00", "\ud83d", "\ufe0f", "\u034f", "\U000e0100",
    "\u115f", "\u1160", "\u2800", "\u3164", "\uffa0",
])
def test_invisible_text_is_not_an_answer(text: str) -> None:
    assert parse_generated_answer(text) == UNUSABLE_ANSWER_MESSAGE
    answer = parse_generated_answer(json.dumps({"claims": [{"text": text, "evidence_numbers": [1]}]}))
    assert answer == UNUSABLE_ANSWER_MESSAGE and answer.claims == ()


def test_broken_unicode_does_not_fail_the_response() -> None:
    answer = parse_generated_answer(r'{"claims": [{"text": "8日\ud83dです\ud83d\ude00", "evidence_numbers": [1]}]}')
    assert answer == "8日です\U0001f600"
    assert parse_generated_answer("8日\ud83dです").encode("utf-8").decode("utf-8") == "8日です"


def test_prose_encoded_twice_is_decoded() -> None:
    encoded = json.dumps("残りは8日です。")
    assert parse_generated_answer(encoded) == "残りは8日です。"
    assert parse_generated_answer(_raw({"text": encoded, "evidence_numbers": [1]})).claims == (
        DraftClaim("残りは8日です。", (1,)),)


@pytest.mark.parametrize("raw", ["null", "true", "false", "```json\nnull\n```"])
def test_bare_json_literals_are_not_an_answer(raw: str) -> None:
    assert parse_generated_answer(raw) == UNUSABLE_ANSWER_MESSAGE


LONG = 20_000


@pytest.mark.parametrize("raw", [
    "```" + " " * LONG + "{", "```json" + "\n" * LONG + '{"a": 1} x', "```" + "a" * LONG, "`" * LONG,
    " " * LONG + "x" + " " * LONG + "y", "\\" * LONG, "\\" * LONG + "x", "\\n" * LONG, '"' * LONG, "'\"" * LONG,
    '"' * LONG + "x", "{" * LONG, "{ " * LONG, '{"' * LONG, "{'\"" * LONG, "[" * LONG + "x", "[ " * LONG + "x",
    '["' * LONG, "claims" * LONG, "claims : " * LONG, "\u200b" * LONG + "x", "a" + "\u0301\u0316" * LONG,
], ids=range(22))
def test_long_replies_are_checked_quickly(raw: str) -> None:
    """正则执行时会停住整个进程，因此不能随长度急剧变慢。 / A slow pattern would freeze the whole server."""
    start = time.perf_counter()
    parse_generated_answer(raw)
    parse_generated_answer(json.dumps({"claims": [{"text": raw, "evidence_numbers": [1]}]}))
    assert time.perf_counter() - start < 1


def test_byte_order_mark_does_not_hide_valid_json() -> None:
    assert parse_generated_answer("\ufeff" + _SHAPE).claims == (DraftClaim("secret-shape", (1,)),)


@pytest.mark.parametrize("text", PROSE)
def test_plain_prose_stays_usable_without_claims(text: str) -> None:
    answer = parse_generated_answer(text)
    assert answer == text and answer.claims == ()


@pytest.mark.parametrize("raw", [
    '{"claims": [{"text": "secret-shape", "evidence_numbers": [1]}',      # cut off
    'Here you are: {"claims": [{"text": "secret-shape"}]}',               # prose around it
    "{'claims': [{'text': 'secret-shape'}]}",                             # not JSON
    '```json\n{"claims": [{"text": "secret-shape"\n```',
    '{"answer": "secret-shape"}',
    '[{"text": "secret-shape", "evidence_numbers": [1]}]',
    '{"claims": "secret-shape"}',
    '{"claims": []}',
    '{"claims": ["secret-shape"]}',
    '{"claims": [{"evidence_numbers": [1]}]}',
    '{"claims": [{"text": "   ", "evidence_numbers": [1]}]}',
    '{"claims": [{"text": 5, "evidence_numbers": [1]}]}',
    '{"claims": [{"text": "secret-shape", "evidence_numbers": [1]}, {"text": null}]}',
    _raw({"text": '{"claims": [{"text": "secret-shape"}]}', "evidence_numbers": [1]}),
    pytest.param("[" * 100_000, id="deep-nesting"),
])
def test_broken_structured_output_is_never_shown(raw: str) -> None:
    answer = parse_generated_answer(raw)
    assert answer == UNUSABLE_ANSWER_MESSAGE and answer.claims == ()


@pytest.mark.parametrize("numbers", [None, 1, "1", {"1": 1}, True])
def test_missing_or_mistyped_numbers_leave_the_claim_unlinked(numbers: object) -> None:
    answer = parse_generated_answer(_raw({"text": "8日です。", "evidence_numbers": numbers}))
    assert bind_claims(answer, [1]) == [AnswerClaim(text="8日です。", citation_status="unlinked")]


@pytest.mark.parametrize("number", [0, -1, 4, 10**30, True, False, "1", 1.0, None, [1], {"n": 1}])
def test_forged_numbers_are_dropped(number: object) -> None:
    alone = GeneratedAnswer("a", [DraftClaim("a", (number,))])
    mixed = GeneratedAnswer("a", [DraftClaim("a", (number, 2))])
    assert bind_claims(alone, [1, 2, 3])[0].model_dump() == {
        "text": "a", "source_indices": [], "citation_status": "unlinked"}
    assert bind_claims(mixed, [1, 2, 3])[0].model_dump() == {
        "text": "a", "source_indices": [2], "citation_status": "linked"}


def test_numbers_follow_merged_sources_and_repeat_once() -> None:
    # Evidence 1 and 3 come from the same place, so they are one source.
    answer = GeneratedAnswer("a", [DraftClaim("a", (3, 1, 1)), DraftClaim("b", (4, 2)), DraftClaim("c", (1,))])
    assert [claim.source_indices for claim in bind_claims(answer, [1, 2, 1, 3])] == [[1], [2, 3], [1]]


def test_plain_string_has_no_claims() -> None:
    assert bind_claims("evidence text", [1]) == []
