from pathlib import Path

import pytest

from app.document_processing.law_article_parser import (
    LawArticleParser,
    _split_sentences,
    extract_citations,
)

HEADER = "道路運送車両の保安基準【2017.2.9】"
NOTICE_HEADER = "道路運送車両の保安基準の細目を定める告示【2024.6.14】"


def _parse(*pages: list[str]):
    return LawArticleParser().parse_pages([list(p) for p in pages])


def test_short_article_stays_one_chunk_without_page_furniture() -> None:
    blocks = _parse([
        HEADER, "第39条（制動灯）", "（制動灯）",
        "第39条 自動車の後面の両側には、制動灯を備えなければならない。",
        "２ 制動灯は、告示で定める基準に適合するものでなければならない。",
        "－1－",
    ])

    assert len(blocks) == 1
    block = blocks[0]
    assert block.content.startswith("[保安基準 / 第39条 制動灯]\n自動車の後面")
    assert "２ 制動灯は" in block.content
    assert "－1－" not in block.content and "【2017" not in block.content
    assert (block.chapter, block.section_no, block.heading) == ("保安基準", "第39条", "制動灯")
    assert block.revised_at == "2017-02-09"
    assert block.chunk_index == 0


def test_long_article_splits_by_paragraph_with_half_and_full_width_numbers() -> None:
    long_text = "あ" * 200
    lines = [HEADER, "第32条（前照灯等）", f"第32条 {long_text}。"]
    lines += [f"{'２３４'[i]} {long_text}。" for i in range(3)]
    lines += [f"{n} {long_text}。" for n in (5, 6)]  # 5以降は半角でも続く場合 / half-width numbers continue the sequence
    lines += ["７ " + long_text + "。"]
    blocks = _parse(lines)

    labels = [b.section for b in blocks]
    assert labels[0] == "保安基準 / 第32条 前照灯等 / 第1項"
    assert labels[-1] == "保安基準 / 第32条 前照灯等 / 第7項"
    assert len(blocks) == 7
    assert [b.chunk_index for b in blocks] == list(range(7))


def test_paragraph_marker_must_follow_sequence() -> None:
    # 「20 キロ」は項番号ではない(次は2のはず)。 / "20 km" is not the next paragraph number.
    blocks = _parse([HEADER, "第40条（後退灯）", "第40条 速度は", "20 キロメートル毎時未満とする。"])

    assert len(blocks) == 1
    assert "速度は20 キロメートル毎時未満とする。" in blocks[0].content.replace("\n", "")


def test_long_paragraph_splits_by_item_and_repeats_the_lead() -> None:
    item = "一 " + "い" * 300 + "。"
    lines = [NOTICE_HEADER, "第42条（前照灯等）", "第42条 次に掲げる基準とする。",
             item, item.replace("一", "二"), item.replace("一", "三")]
    blocks = _parse(lines)

    assert len(blocks) >= 2
    assert all(len(b.content) <= 800 for b in blocks)
    assert all("次に掲げる基準とする。" in b.content for b in blocks)
    assert blocks[0].chapter == "細目告示"
    assert blocks[0].revised_at == "2024-06-14"


def test_overlong_lead_without_items_is_split_by_sentence() -> None:
    text = "".join(f"文{i}" + "う" * 150 + "。" for i in range(8))
    blocks = _parse([NOTICE_HEADER, "第2条（定義等）", "第2条 " + text])

    assert len(blocks) >= 2
    assert all(len(b.content) <= 800 for b in blocks)


def test_citation_extraction_keeps_explicit_references_only() -> None:
    text = "保安基準第32条第2項の告示で定める基準。保安基準第33条の2第1項、保安基準第32条第2項、第40条を除く。"

    assert extract_citations(text) == "保安基準第32条第2項,保安基準第33条の2第1項"
    assert extract_citations("第32条から前条までの灯火") is None


def test_split_sentences_hard_cuts_a_single_oversized_sentence() -> None:
    pieces = _split_sentences("あ" * 25, 10)

    assert pieces == ["あ" * 10, "あ" * 10, "あ" * 5]


def test_rejects_a_pdf_that_is_not_a_law_article() -> None:
    with pytest.raises(ValueError):
        _parse(["取扱書の目次", "第1章 はじめに"])


HOKAN_DIR = Path(r"D:\claudeCode\legal-docs\hokan")


@pytest.mark.skipif(not (HOKAN_DIR / "H032.pdf").exists(), reason="downloaded MLIT PDFs not available")
def test_real_h032_has_thirteen_paragraphs_and_no_ruby_noise() -> None:
    blocks = LawArticleParser().parse(HOKAN_DIR / "H032.pdf")

    assert len(blocks) == 13
    assert all("けん" not in b.content.replace("けん引", "") for b in blocks)
    assert blocks[-1].page == 2 and blocks[-1].section.endswith("第13項")
