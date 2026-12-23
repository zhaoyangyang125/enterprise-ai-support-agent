"""Claims are bound to evidence by the server; the model only proposes evidence numbers."""

import json

import pytest

from app.schemas.rag import AnswerClaim
from app.services.claim_citations import (
    UNUSABLE_ANSWER_MESSAGE,
    DraftClaim,
    GeneratedAnswer,
    bind_claims,
    parse_generated_answer,
)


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


@pytest.mark.parametrize("text", ["残りは8日です。", "[重要] 上限は3000円です。", "8", "上限: 3000円"])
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
