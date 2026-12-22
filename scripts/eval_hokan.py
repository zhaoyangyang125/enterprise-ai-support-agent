"""保安基準(前照灯まわり)の検索を、条・項単位で評価する。 / Evaluates retrieval on the lighting articles, judged by article and paragraph.

Usage (repo root, venv active; run scripts.import_hokan first):
    python scripts/eval_hokan.py [--verbose]
    python -m scripts.eval_hokan --trace-db evaluation_traces.db --repeat 3    # also record every question as a trace

CSV columns: id, lang, question, expected, should_answer, note
- expected: "S042:2|H032:2" = file stem and paragraph number (paragraph optional). Any one match counts.
- Hit@k    : an expected article/paragraph is among the top-k search results.
- answered : the evidence gate lets evidence through.
- linked   : an expected article/paragraph is among the answer's sources (evidence + linked body/notice chunks).
- should_answer=no: "refused" = the evidence gate returns nothing.
Results are for this small hand-written list only; do not read them as general accuracy.
"""
import argparse
import csv
import json
import os
import re
import sys
from pathlib import Path

from app.auth.context import CurrentUser
from app.db.session import SessionFactory
from app.dependencies import (
    build_context_expander,
    get_rag_minimum_keyword_match_ratio,
    get_rag_minimum_score,
    get_retrieval_repository,
    get_vector_repository,
)
from app.evaluation.trace_recorder import (
    RetrievalProbe,
    access_scope,
    add_trace_arguments,
    check_trace_arguments,
    print_batch,
    record_batch,
    text_file_sha256,
)
from app.repositories.document_access_repository import SqlAlchemyDocumentAccessRepository
from app.services.authorization_service import AuthorizationService
from app.services.rag_service import EvidenceOnlyAnswerGenerator, RagService

DEFAULT_CSV = Path("docs/evaluation/hokan_lighting_questions.csv")
TOP_K = (1, 3, 5)
_PARAGRAPH = re.compile(r"第(\d+)項$")


def parse_expected(text: str) -> list[tuple[str, int | None]]:
    out = []
    for token in filter(None, (t.strip() for t in text.split("|"))):
        stem, _, para = token.partition(":")
        out.append((f"HOKAN-{stem}", int(para) if para else None))
    return out


def matches(document_id: str, section: str | None, expected: list[tuple[str, int | None]]) -> bool:
    """項番号が section に無い(1条1Chunkの条)ときは、文書が合えば当たりとする。 / Single-chunk articles match on the document alone."""
    found = _PARAGRAPH.search(section or "")
    return any(doc == document_id and (para is None or found is None or int(found.group(1)) == para)
               for doc, para in expected)


def main(argv: list[str] | None = None) -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", type=Path, default=DEFAULT_CSV)
    ap.add_argument("--user", default="U001")
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--search-mode", choices=("exact", "hnsw"), default="exact",
                    help="exact: reproducible across index rebuilds; hnsw: the approximate search used in production")
    add_trace_arguments(ap)
    args = ap.parse_args(argv)
    check_trace_arguments(ap, args)

    vector = get_vector_repository().with_search_mode(args.search_mode)
    hybrid = get_retrieval_repository(vector)
    rows = list(csv.DictReader(args.csv.open(encoding="utf-8", newline="")))
    probe = RetrievalProbe(hybrid)
    embedding_mode = os.getenv("RAG_EMBEDDING_MODE", "hash").strip().lower()
    results = []
    with SessionFactory() as session, record_batch(
        args.trace_db, source="hokan", dataset_version="questions-v1", dataset_sha256=text_file_sha256(args.csv)
    ) as batch:
        auth = AuthorizationService(SqlAlchemyDocumentAccessRepository(session))
        service = RagService(auth, probe, EvidenceOnlyAnswerGenerator(),
                             minimum_score=get_rag_minimum_score(),
                             minimum_keyword_match_ratio=get_rag_minimum_keyword_match_ratio(),
                             context_expander=build_context_expander(vector))
        user = CurrentUser(user_id=args.user, department_id="D-SALES")
        batch.start({
            "run_mode": "offline" if embedding_mode == "hash" and hybrid.retrieval_config()["reranker"] is None else "live",
            "retrieval": hybrid.retrieval_config(),
            "embedding": embedding_mode,
            "access_scope": access_scope(auth.get_readable_document_version_ids(user)),
            "answer": "evidence",
            "minimum_score": service._minimum_score,
            "minimum_keyword_match_ratio": service._minimum_keyword_match_ratio,
            "context_expansion": os.getenv("RAG_CONTEXT_EXPANSION", "on").strip().lower(),
        })
        for repetition in range(1, args.repeat + 1):
            for row in rows:
                expected = parse_expected(row["expected"])
                with batch.case(row["id"], repetition) as case:
                    answer = service.answer(row["question"], user)
                    retrieved = probe.take()
                    case.finish(answer.evidence_found, retrieved)
                if repetition > 1:
                    continue  # the report describes the first run; repetitions are compared through their traces
                rank = next((i for i, c in enumerate(retrieved, 1)
                             if matches(c.document_id, c.section, expected)), None)
                results.append({**row, "rank": rank, "evidence": answer.evidence_found,
                                "linked": any(matches(s.document_id, s.section, expected) for s in answer.sources),
                                "top": [(c.document_id.removeprefix("HOKAN-"), (c.section or "").split(" / ")[-1])
                                        for c in retrieved[:3]]})

    yes = [r for r in results if r["should_answer"] == "yes"]
    no = [r for r in results if r["should_answer"] == "no"]
    print(f"retrieval config: {json.dumps(hybrid.retrieval_config())}")
    print(f"thresholds: vector>={service._minimum_score}, keyword ratio>={service._minimum_keyword_match_ratio}")
    hits = ", ".join(f"Hit@{k} {sum(1 for r in yes if r['rank'] and r['rank'] <= k)}/{len(yes)}" for k in TOP_K)
    print(f"answerable: {hits}, evidence passed {sum(r['evidence'] for r in yes)}/{len(yes)}, "
          f"expected found in answer sources {sum(r['linked'] for r in yes)}/{len(yes)}")
    print(f"unanswerable: refused {sum(not r['evidence'] for r in no)}/{len(no)}")
    if args.verbose:
        print("\nmisses:")
        for r in yes:
            if r["rank"] is None or r["rank"] > 1 or not r["linked"]:
                print(f"  {r['id']} rank={r['rank'] or '>5'} linked={r['linked']} expected={r['expected']} "
                      f"top={r['top']} | {r['question']}")
        for r in no:
            if r["evidence"]:
                print(f"  {r['id']} NOT refused | {r['question']}")
    print_batch(batch.summary)


if __name__ == "__main__":
    main()
