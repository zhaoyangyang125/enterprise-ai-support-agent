"""检索可复现性：索引重建和进程重启后结果必须一致。 / Retrieval must be identical across index rebuilds and processes.

全部使用原创虚构数据，不调用外部服务。 / Uses original fictional data only; no external service is called.
"""
import json
import os
import random
import subprocess
import sys
from pathlib import Path

import pytest

from app.dependencies import get_retrieval_repository, get_vector_repository
from app.evaluation.corpus_suite import run_corpus_evaluation
from app.repositories.hybrid_repository import ChromaKeywordRepository, HybridVectorRepository
from app.repositories.vector_repository import ChromaVectorRepository
from app.schemas.rag import IndexedChunk, RetrievalFilter
from app.services.embedding_service import HashEmbeddingProvider

ROOT = Path(__file__).resolve().parents[1]
ALLOWED = frozenset({"WAREHOUSE-V1"})
MACHINES = ("冷蔵棚", "搬送台車", "検品ゲート", "梱包機", "昇降リフト", "温度記録計", "充電架台", "仕分けコンベヤ")
TOPICS = ("始業点検", "清掃手順", "異常停止", "部品交換", "遠隔監視", "夜間運転")
ACTIONS = ("表示灯を確認する", "基準値を記録する", "保護カバーを閉じる", "主電源を遮断する", "責任者へ連絡する",
           "異音の有無を調べる", "予備部品を準備する", "清掃布で拭き取る", "通路の障害物を除く", "圧力計を読み取る")
QUERIES = (
    "冷蔵棚3号機の異常停止で確認する表示灯はどれですか",
    "搬送台車の始業点検で記録する基準値",
    "梱包機5号機の部品交換の担当者",
    "昇降リフトの夜間運転と遠隔監視の手順",
    "検品ゲート7号機の清掃手順の前に何を確認しますか",
    "充電架台の表示灯の基準値は何ですか",
)


def make_chunk(index: int, content: str, version_id: str = "WAREHOUSE-V1", **extra) -> IndexedChunk:
    return IndexedChunk(
        chunk_id=f"C{index:04d}", document_id=version_id.removesuffix("-V1"), document_version_id=version_id,
        content=content, source_name="fictional_warehouse_manual.pdf", page=index // 4 + 1, chunk_index=index, **extra,
    )


def varied_chunks() -> list[IndexedChunk]:
    """数量足以让 HNSW 近似结果随重建变化。 / Large enough for HNSW results to differ between rebuilds."""
    rng = random.Random(20261222)
    return [
        make_chunk(i, f"{rng.choice(MACHINES)}{rng.randint(1, 40)}号機の{rng.choice(TOPICS)}。"
                      f"{'。'.join(rng.sample(ACTIONS, rng.randint(2, 5)))}。管理番号{rng.randint(1000, 9999)}。")
        for i in range(1500)
    ]


def near_tie_chunks() -> list[IndexedChunk]:
    """大量近似同分的段落，暴露 BM25 浮点累加顺序。 / Many near-ties expose the BM25 summation order."""
    chunks = []
    for i in range(600):
        machine, topic = MACHINES[i % 8], TOPICS[(i // 8) % 6]
        chunks.append(make_chunk(i, f"{machine}{i // 48 + 1}号機の{topic}。担当者は{topic}の前に{machine}の"
                                    f"表示灯を確認し、基準値{(i * 37) % 211}を記録する。"))
    return chunks


def rebuild_and_search(directory: str) -> dict[str, list]:
    """重建两份索引并返回混合 top-5 的内容和顺序。 / Rebuilds both indexes and returns ordered hybrid top-5 content."""
    results = {}
    for name, chunks in (("varied", varied_chunks()), ("near_tie", near_tie_chunks())):
        vector = ChromaVectorRepository.persistent(
            Path(directory) / name, "reproducibility", HashEmbeddingProvider(), search_mode="exact")
        vector.upsert_chunks(chunks)
        hybrid = HybridVectorRepository(vector, ChromaKeywordRepository(vector))
        results[f"{name}_vector_top20"] = [
            [chunk.chunk_id for chunk in vector.search(query, ALLOWED, 20)] for query in QUERIES]
        results[f"{name}_hybrid_top5"] = [
            [(chunk.chunk_id, chunk.content, chunk.score) for chunk in hybrid.search(query, ALLOWED, 5)]
            for query in QUERIES]
    return results


def test_four_independent_rebuilds_return_identical_results(tmp_path) -> None:
    """四个独立进程、不同哈希种子、全新索引，内容和顺序完全一致。 / Four processes, hash seeds and fresh indexes agree exactly."""
    code = ("import json, sys; from tests.test_retrieval_repro import rebuild_and_search; "
            "print(json.dumps(rebuild_and_search(sys.argv[1])))")
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", code, str(tmp_path / str(seed))], cwd=ROOT, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={**os.environ, "PYTHONHASHSEED": str(seed), "PYTHONPATH": str(ROOT)})
        for seed in range(1, 5)
    ]
    outputs = []
    for process in processes:
        stdout, stderr = process.communicate(timeout=300)
        assert process.returncode == 0, stderr
        outputs.append(json.loads(stdout.splitlines()[-1]))

    assert all(len(hits) == 5 for hits in outputs[0]["varied_hybrid_top5"])
    for output in outputs[1:]:
        assert output == outputs[0]


def exact_repository(path: Path, chunks: list[IndexedChunk]) -> ChromaVectorRepository:
    repository = ChromaVectorRepository.persistent(path, "exact_search", HashEmbeddingProvider(), search_mode="exact")
    repository.upsert_chunks(chunks)
    return repository


def test_exact_search_matches_brute_force_ranking(tmp_path) -> None:
    chunks = varied_chunks()[:300]
    embed = HashEmbeddingProvider().embed
    vectors = embed([chunk.content for chunk in chunks])  # already normalized
    repository = exact_repository(tmp_path, chunks)

    for query in QUERIES:
        query_vector = embed([query])[0]
        scores = {c.chunk_id: sum(a * b for a, b in zip(query_vector, v)) for c, v in zip(chunks, vectors)}
        result = repository.search(query, ALLOWED, 20)
        expected = sorted(scores, key=lambda chunk_id: (-round(scores[chunk_id], 6), chunk_id))[:20]
        assert [(-round(c.score, 6), c.chunk_id) for c in result] == [
            (-round(max(0.0, scores[i]), 6), i) for i in expected]


@pytest.mark.parametrize("reverse", [False, True])
def test_ties_at_the_cutoff_follow_chunk_id_not_insertion_order(tmp_path, reverse) -> None:
    """同分跨越截断位置时，仍先排序再截断。 / Ties crossing the cutoff are sorted before truncation."""
    chunks = [make_chunk(i, "充電架台の表示灯を確認する。") for i in range(30)]
    repository = exact_repository(tmp_path, chunks[::-1] if reverse else chunks)

    result = repository.search("充電架台の表示灯", ALLOWED, 4)

    assert [chunk.chunk_id for chunk in result] == ["C0000", "C0001", "C0002", "C0003"]


def test_exact_search_keeps_authorization_and_metadata_filters(tmp_path) -> None:
    text = "梱包機の部品交換手順"
    repository = exact_repository(tmp_path, [
        make_chunk(1, text, "SECRET-V1", content_type="table", sheet="点検"),
        make_chunk(2, f"{text}と注意事項", content_type="table", sheet="点検", cell_range="A1:C4"),
        make_chunk(3, text),
    ])

    assert [c.chunk_id for c in repository.search(text, ALLOWED, 5)] == ["C0003", "C0002"]
    filtered = repository.search(text, ALLOWED, 5, RetrievalFilter(content_types=frozenset({"table"})))
    assert [(c.chunk_id, c.sheet, c.cell_range) for c in filtered] == [("C0002", "点検", "A1:C4")]
    assert repository.search(text, frozenset(), 5) == []
    assert repository.search(text, frozenset({"UNKNOWN-V1"}), 5) == []
    assert repository.search(text, ALLOWED, 0) == []


def test_production_default_stays_hnsw(tmp_path, monkeypatch) -> None:
    """未显式选择时继续使用 Chroma 的近似检索。 / Without an explicit choice, Chroma's approximate query is still used."""
    monkeypatch.setenv("RAG_VECTOR_PATH", str(tmp_path))
    monkeypatch.setenv("RAG_EMBEDDING_MODE", "hash")
    monkeypatch.setenv("RAG_RERANK_MODE", "off")
    get_vector_repository.cache_clear()
    try:
        vector = get_vector_repository()
        vector.upsert_chunks([make_chunk(1, "冷蔵棚の始業点検")])
        monkeypatch.setattr(vector, "_search_exact", lambda *args: pytest.fail("exact search used by default"))
        assert [c.chunk_id for c in vector.search("冷蔵棚", ALLOWED, 1)] == ["C0001"]
        config = get_retrieval_repository(vector).retrieval_config()
        assert config["vector"]["search_mode"] == "hnsw"
        assert all(isinstance(value, int) for value in config["vector"]["hnsw"].values())
        # 切换模式不改变原实例。 / Switching the mode leaves the original instance unchanged.
        assert vector.with_search_mode("exact").retrieval_config()["search_mode"] == "exact"
        assert vector.retrieval_config()["search_mode"] == "hnsw"
    finally:
        get_vector_repository.cache_clear()


def test_unknown_search_mode_is_rejected(tmp_path) -> None:
    with pytest.raises(ValueError, match="search_mode"):
        ChromaVectorRepository.persistent(tmp_path, "documents", HashEmbeddingProvider(), search_mode="fast")


def test_corpus_evaluation_records_the_search_configuration() -> None:
    config = run_corpus_evaluation()["dataset"]["retrieval_config"]

    assert config == {
        "vector": {"search_mode": "exact", "distance": "cosine", "tie_break": "chunk_id"},
        "candidate_multiplier": 4,
        "minimum_vector_score": 0.15,
        "reranker": None,
        "rerank_candidates": None,
    }
