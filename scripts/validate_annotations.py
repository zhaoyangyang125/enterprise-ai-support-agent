"""Validate human annotations against the original documents, fully offline.

Usage (repo root, venv active):
    python -m scripts.validate_annotations docs/evaluation/enterprise_annotations.jsonl
    python -m scripts.validate_annotations ANNOTATIONS.jsonl --questions QUESTIONS.csv --corpus DIRECTORY
Exit code 0: valid. 1: issues were found. Output never contains answers or source text.
"""

import argparse
import csv
import sys
from pathlib import Path

from app.evaluation.annotations import QuestionSet, validate


def enterprise_questions() -> QuestionSet:
    """企业样本的题目直接取自评测代码，不另存一份。 / Taken from the evaluation code, not a second copy."""

    from app.evaluation.corpus_suite import DOCUMENTS, POSITIVE_EXPECTATIONS, SAFETY_CASES

    questions = {case.case_id: (case.query, True) for case in POSITIVE_EXPECTATIONS}
    questions.update({case_id: (query, False) for case_id, query, _ in SAFETY_CASES})
    return QuestionSet(questions, {doc.document_id: (doc.version_id, doc.file_name) for doc in DOCUMENTS})


def csv_questions(path: Path) -> QuestionSet:
    """读取含 id、question、should_answer（yes/no）的题集。 / Reads id, question and should_answer (yes/no)."""

    questions: dict[str, tuple[str, bool]] = {}
    with path.open(encoding="utf-8-sig", newline="") as file:
        for row in csv.DictReader(file):
            question_id, question, answer = (row.get(name) for name in ("id", "question", "should_answer"))
            if not question_id or not question or answer not in ("yes", "no") or question_id in questions:
                raise ValueError("invalid question")
            questions[question_id] = (question, answer == "yes")
    if not questions:
        raise ValueError("no questions")
    return QuestionSet(questions)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("annotations", type=Path)
    parser.add_argument("--questions", type=Path, help="question CSV; default: the 24 enterprise questions")
    parser.add_argument("--corpus", type=Path, default=Path("samples"), help="directory of the original documents")
    args = parser.parse_args(argv)
    try:
        question_set = csv_questions(args.questions) if args.questions else enterprise_questions()
    except (OSError, ValueError, csv.Error):
        parser.error("--questions needs unique id, question and should_answer (yes/no) values in UTF-8")
    report = validate(args.annotations, args.corpus, question_set)
    for issue in report.issues:
        print(issue, file=sys.stderr)
    print(" ".join(f"{name}={value}" for name, value in report.summary().items()))
    return 1 if report.issues else 0


if __name__ == "__main__":
    raise SystemExit(main())
