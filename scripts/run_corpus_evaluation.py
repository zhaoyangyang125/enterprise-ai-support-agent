"""Run the real-file corpus evaluation and print a JSON report.

Usage (repo root, venv active):
    python -m scripts.run_corpus_evaluation
    python -m scripts.run_corpus_evaluation --trace-db evaluation_traces.db --repeat 3 --search-mode hnsw
Every repetition rebuilds the index; the report describes the first one.
"""

import argparse
import json
import sys

from app.evaluation.corpus_suite import dataset_sha256, run_corpus_evaluation
from app.evaluation.trace_recorder import add_trace_arguments, check_trace_arguments, record_batch


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--search-mode", choices=("exact", "hnsw"), default="exact",
                    help="exact: reproducible across index rebuilds; hnsw: the approximate search used in production")
    add_trace_arguments(ap)
    args = ap.parse_args(argv)
    check_trace_arguments(ap, args)
    with record_batch(args.trace_db, source="corpus", dataset_version="evaluation-v1",
                      dataset_sha256=dataset_sha256()) as batch:
        reports = [run_corpus_evaluation(search_mode=args.search_mode, batch=batch, repetition=repetition)
                   for repetition in range(1, args.repeat + 1)]
    report = reports[0]
    if batch.summary is not None:
        report["trace_batch"] = {key: batch.summary[key] for key in ("run", "totals", "ranking_changed_cases")}
    # Windows PowerShell may use GBK by default, which cannot display all
    # Japanese characters contained in the evaluation report.
    # Windows PowerShell 默认可能使用 GBK，无法显示评测报告中的部分日文字符。
    sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
