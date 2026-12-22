"""离线评测 Trace 的采集、隔离和对账；全部使用临时数据库和虚构内容。
Evaluation traces: collection, isolation and reconciliation, on temporary databases with fictional content."""
import json
import re
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import tracing
from app.db import session as app_session
from app.db.models import Base
from app.evaluation import trace_recorder
from app.evaluation.corpus_suite import POSITIVE_EXPECTATIONS, SAFETY_CASES
from app.evaluation.trace_recorder import (
    RetrievalProbe,
    TraceDatabaseError,
    list_batches,
    load_batch,
    record_batch,
)
from app.main import app
from app.schemas.rag import RetrievedChunk
from app.tracing import model_call, stage
from scripts import eval_hokan, eval_toyota, run_corpus_evaluation as corpus_script

CONFIG = {"retrieval": {"search_mode": "exact"}, "embedding": "local-hash"}
PRICING = {"version": "offline-test", "rates": [
    {"provider": "test", "model": "chat", "operation": "answer_generation", "unit": "token", "currency": "USD",
     "effective": "2000-01-01", "source": "fictional", "per_input": "0.000000075", "per_output": "0"}]}


def batch(path, source="sample"):
    return record_batch(path, source=source, dataset_version="v1", dataset_sha256="0" * 64)


def query(path, sql):
    with closing(sqlite3.connect(path)) as db:
        return db.execute(sql).fetchall()


def chunk(chunk_id):
    return RetrievedChunk(chunk_id=chunk_id, document_id="D", document_version_id="V", content="秘密の本文",
                          source_name="private.pdf", score=0.5)


def test_each_case_keeps_its_real_stages_date_and_duration(tmp_path) -> None:
    path = tmp_path / "evaluation.db"
    before = datetime.now(UTC).replace(tzinfo=None)
    with batch(path) as recording:
        recording.start(CONFIG)
        for case_id, found in (("Q01", True), ("Q02", False)):
            with recording.case(case_id) as case:
                with stage("retrieval"):
                    with stage("rerank"):
                        pass
                case.finish(found, [chunk("A"), chunk("B")])
    after = datetime.now(UTC).replace(tzinfo=None)

    run_id = recording.run_id
    traces = query(path, "SELECT trace_id, method, path, status_code, status, reason, started_at, duration_ms FROM traces ORDER BY started_at")
    assert [row[1:6] for row in traces] == [
        (None, None, None, "success", None), (None, None, None, "refusal", "insufficient_evidence")]
    for row in traces:
        assert before - timedelta(seconds=1) <= datetime.fromisoformat(row[6]) <= after + timedelta(seconds=1)
        assert row[7] > 0
    for (trace_id, *_), case_id in zip(traces, ("Q01", "Q02")):
        spans = query(path, f"SELECT span_id, parent_span_id, name, kind, attributes FROM spans WHERE trace_id = '{trace_id}'")
        by_name = {row[2]: row for row in spans}
        assert set(by_name) == {"evaluation.case", "retrieval", "rerank"}
        root = by_name["evaluation.case"]
        assert root[1] is None and root[3] == "evaluation"
        assert by_name["retrieval"][1] == root[0] and by_name["rerank"][1] == by_name["retrieval"][0]
        attributes = json.loads(root[4])
        assert attributes.pop("ranking") == trace_recorder.ranking_digest([chunk("A"), chunk("B")])
        assert attributes == {"batch_id": run_id, "source": "sample", "case_id": case_id, "repetition": 1,
                              "configuration": CONFIG, "position": 0}
    run, = query(path, "SELECT run_id, dataset_version, dataset_sha256, dataset_split, configuration, run_mode, status, finished_at FROM evaluation_runs")
    assert run[:4] == (run_id, "sample:v1", "0" * 64, "development")
    assert json.loads(run[4]) == CONFIG and run[5:7] == ("offline", "completed") and run[7]
    results = query(path, "SELECT case_id, repetition, status, score, judgment FROM evaluation_results ORDER BY case_id")
    assert results == [("Q01", 1, "success", None, "null"), ("Q02", 1, "refusal", None, "null")] or results == [
        ("Q01", 1, "success", None, None), ("Q02", 1, "refusal", None, None)]


def test_summary_matches_the_case_details_and_reports_unknown_usage(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(tracing, "_PRICING", PRICING)
    path = tmp_path / "evaluation.db"
    with batch(path) as recording:
        recording.start(CONFIG)
        for index in range(3):
            with recording.case(f"Q{index}") as case:
                with model_call("test", "chat", "answer_generation") as call:
                    if index < 2:
                        call.usage(input_tokens=1, output_tokens=0)
                case.finish(True, [])

    summary = recording.summary
    assert summary == load_batch(path, recording.run_id)
    totals = summary["totals"]
    assert (totals["cases"], totals["model_calls"], totals["spans"]) == (3, 3, 6)
    assert (totals["known_total_tokens"], totals["unknown_token_calls"]) == (2, 1)
    assert totals["known_costs"] == {"USD": "0.000000150"} and totals["unknown_cost_calls"] == 1
    assert [item["known_total_tokens"] for item in summary["cases"]] == [1, 1, 0]
    assert sum(Decimal(item["known_costs"].get("USD", "0")) for item in summary["cases"]) == Decimal("0.00000015")


def test_no_model_call_means_no_usage_is_invented(tmp_path) -> None:
    with batch(tmp_path / "evaluation.db") as recording:
        recording.start(CONFIG)
        with recording.case("Q01") as case:
            case.finish(True, [])
    totals = recording.summary["totals"]
    assert totals["model_calls"] == totals["known_total_tokens"] == totals["unknown_token_calls"] == 0
    assert totals["known_costs"] == {} and totals["unknown_cost_calls"] == 0


def test_failed_case_is_kept_and_the_error_is_not_hidden(tmp_path) -> None:
    path = tmp_path / "evaluation.db"
    with pytest.raises(TimeoutError, match="private question"):
        with batch(path) as recording:
            recording.start(CONFIG)
            with recording.case("Q01") as case:
                case.finish(True, [])
            with recording.case("Q02"):
                with stage("generation"):
                    raise TimeoutError("private question")
    assert query(path, "SELECT case_id, status FROM evaluation_results ORDER BY case_id") == [
        ("Q01", "success"), ("Q02", "system_error")]
    assert query(path, "SELECT status FROM evaluation_runs") == [("failed",)]
    assert query(path, "SELECT reason FROM traces WHERE status = 'system_error'") == [("model_timeout",)]
    assert b"private question" not in path.read_bytes()


def test_case_without_an_outcome_is_an_error(tmp_path) -> None:
    with pytest.raises(RuntimeError, match="finish"):
        with batch(tmp_path / "evaluation.db") as recording:
            recording.start(CONFIG)
            with recording.case("Q01"):
                pass


def test_repeated_cases_report_ranking_changes(tmp_path) -> None:
    with batch(tmp_path / "evaluation.db") as recording:
        for repetition, order in ((1, "AB"), (2, "BA")):
            recording.start(CONFIG)
            with recording.case("Q01", repetition) as case:
                case.finish(True, [chunk(name) for name in order])
            with recording.case("Q02", repetition) as case:
                case.finish(True, [chunk("A")])
    assert recording.summary["totals"]["cases"] == 4
    assert recording.summary["ranking_changed_cases"] == ["Q01"]


def test_variation_is_compared_only_between_equal_completed_batches(tmp_path, capsys) -> None:
    path = tmp_path / "evaluation.db"
    run_ids = []
    for configuration, order in ((CONFIG, "AB"), (CONFIG, "BA"), ({**CONFIG, "embedding": "other"}, "CD")):
        with batch(path) as recording:
            recording.start(configuration)
            with recording.case("Q01") as case:
                case.finish(True, [chunk(name) for name in order])
            with recording.case("Q02") as case:
                case.finish(True, [chunk("A")])
        run_ids.append(recording.run_id)
    with pytest.raises(OSError):
        with batch(path) as recording:
            recording.start(CONFIG)
            raise OSError
    listing = list_batches(path)
    assert [item["run"]["status"] for item in listing["batches"]] == ["completed"] * 3 + ["failed"]
    assert listing["ranking_variation"] == [{
        "dataset_version": "sample:v1", "retrieval": CONFIG["retrieval"], "batches": run_ids[:2],
        "questions": 2, "changed_cases": ["Q01"]}]

    assert trace_recorder.main([str(path)]) == 0
    assert json.loads(capsys.readouterr().out) == listing
    assert trace_recorder.main([str(path), "--run", run_ids[0]]) == 0
    assert json.loads(capsys.readouterr().out) == load_batch(path, run_ids[0])
    assert trace_recorder.main([str(path), "--run", "missing"]) == 1
    assert trace_recorder.main([str(tmp_path / "missing.db")]) == 1
    assert not (tmp_path / "missing.db").exists()


def test_one_batch_has_one_configuration(tmp_path) -> None:
    with pytest.raises(ValueError, match="configuration"):
        with batch(tmp_path / "evaluation.db") as recording:
            recording.start(CONFIG)
            recording.start({**CONFIG, "embedding": "other"})


@pytest.mark.parametrize("case_id", ["", "走行中に動画を開けますか", "a b", "x" * 65])
def test_case_id_cannot_carry_question_text(tmp_path, case_id) -> None:
    with pytest.raises(ValueError, match="case ID"):
        with batch(tmp_path / "evaluation.db") as recording:
            recording.start(CONFIG)
            with recording.case(case_id):
                pass


def test_business_databases_are_refused_untouched(tmp_path, monkeypatch) -> None:
    business = tmp_path / "copy-of-business.db"
    engine = create_engine("sqlite:///" + business.as_posix())
    Base.metadata.create_all(engine)
    engine.dispose()
    before = business.read_bytes()
    with pytest.raises(TraceDatabaseError):
        with batch(business):
            pass
    assert business.read_bytes() == before

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(app_session, "DATABASE_URL", "sqlite:///./business.db")
    with pytest.raises(TraceDatabaseError):
        with batch(Path("business.db")):
            pass
    assert not (tmp_path / "business.db").exists()


def test_no_database_means_no_recording(tmp_path, monkeypatch) -> None:
    folder = tmp_path / "empty"
    folder.mkdir()
    monkeypatch.chdir(folder)
    with batch(None) as recording:
        recording.start(CONFIG)
        with recording.case("Q01") as case:
            assert tracing._active.get() is None
            case.finish(True, [])
    assert recording.summary is None and list(folder.iterdir()) == []


def test_tampered_batch_fails_reconciliation(tmp_path) -> None:
    path = tmp_path / "evaluation.db"
    with batch(path) as recording:
        recording.start(CONFIG)
        for case_id in ("Q01", "Q02"):
            with recording.case(case_id) as case:
                case.finish(True, [])
    with closing(sqlite3.connect(path)) as db:
        db.execute("UPDATE spans SET attributes = json_set(attributes, '$.case_id', 'Q09') WHERE kind = 'evaluation'")
        db.commit()
    with pytest.raises(TraceDatabaseError, match="Q01"):
        load_batch(path, recording.run_id)


def test_recorded_traces_stay_out_of_the_request_history(tmp_path, monkeypatch) -> None:
    path = tmp_path / "evaluation.db"
    with batch(path) as recording:
        recording.start(CONFIG)
        with recording.case("Q01") as case:
            case.finish(True, [])
    engine = create_engine("sqlite:///" + path.as_posix())
    monkeypatch.setattr(app.state, "trace_session_factory", sessionmaker(bind=engine), raising=False)
    headers = {"X-User-Id": "user", "X-Role-Ids": "ADMIN"}
    client = TestClient(app)
    assert client.get("/api/traces", headers=headers).json() == []
    assert client.get("/api/traces/" + recording.summary["cases"][0]["trace_id"], headers=headers).status_code == 404
    engine.dispose()


def test_probe_returns_the_results_of_the_single_real_search() -> None:
    calls = []

    class Repository:
        def search(self, **arguments):
            calls.append(arguments)
            return [chunk("A")]

    probe = RetrievalProbe(Repository())
    assert probe.search(query="q", limit=5) == probe.take() == [chunk("A")]
    assert calls == [{"query": "q", "limit": 5}]
    assert probe.take() == [], "a skipped search must not reuse the previous result"


# ---- the three evaluation commands ----------------------------------------------------------

QUESTIONS = {
    eval_toyota: ("id,lang,question,expected_pages,should_answer,note\n"
                  "Q01,ja,国内出張の宿泊費上限はいくらですか,3,yes,\nQ02,ja,月面基地の駐車料金,,no,\n"),
    eval_hokan: ("id,lang,question,expected,should_answer,note\n"
                 "Q01,ja,国内出張の宿泊費上限はいくらですか,S001:1,yes,\nQ02,ja,月面基地の駐車料金,,no,\n"),
}


@pytest.fixture
def demo_store(tmp_path, monkeypatch):
    """用虚构示例文档代替手册和法规。 / A fictional demo document stands in for the manual and the law."""
    from app.db import seed
    from app.dependencies import get_vector_repository

    monkeypatch.chdir(tmp_path)
    for name, value in {"RAG_VECTOR_PATH": "store", "RAG_EMBEDDING_MODE": "hash", "RAG_RERANK_MODE": "off"}.items():
        monkeypatch.setenv(name, value)
    engine = create_engine("sqlite:///" + (tmp_path / "documents.db").as_posix())
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    Base.metadata.create_all(engine)
    monkeypatch.setattr(seed, "SessionFactory", factory)
    monkeypatch.setattr(seed, "create_schema", lambda: None)
    get_vector_repository.cache_clear()
    seed.seed_development_data()
    yield factory
    get_vector_repository.cache_clear()
    engine.dispose()


@pytest.mark.parametrize("script", [eval_toyota, eval_hokan])
def test_question_list_scripts_record_without_changing_their_output(script, demo_store, tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(script, "SessionFactory", demo_store)
    questions = tmp_path / "private-question-set.csv"
    questions.write_text(QUESTIONS[script], encoding="utf-8")

    script.main(["--csv", str(questions)])
    plain = capsys.readouterr().out
    script.main(["--csv", str(questions), "--trace-db", "evaluation.db", "--repeat", "2"])
    recorded = capsys.readouterr().out

    assert recorded.startswith(plain)
    run_id = re.search(r"trace batch: ([0-9a-f]{32})", recorded.removeprefix(plain)).group(1)
    summary = load_batch(tmp_path / "evaluation.db", run_id)
    assert [(item["case_id"], item["repetition"]) for item in summary["cases"]] == [
        ("Q01", 1), ("Q02", 1), ("Q01", 2), ("Q02", 2)]
    assert summary["totals"]["model_calls"] == 0
    assert summary["run"]["run_mode"] == "offline"
    stages = {row[0] for row in query(tmp_path / "evaluation.db", "SELECT DISTINCT name FROM spans")}
    assert {"evaluation.case", "authorization", "retrieval", "evidence"} <= stages
    stored = (tmp_path / "evaluation.db").read_bytes()
    for text in ("private-question-set", "宿泊費", "月面基地", "TravelPolicy", "10,000円"):
        assert text.encode("utf-8") not in stored


def test_repeat_needs_a_trace_database(capsys) -> None:
    for script in (eval_toyota, eval_hokan, corpus_script):
        with pytest.raises(SystemExit):
            script.main(["--repeat", "2"])
        assert "--trace-db" in capsys.readouterr().err


def test_corpus_script_records_all_24_questions(tmp_path, capsys) -> None:
    corpus_script.main(["--trace-db", str(tmp_path / "evaluation.db")])
    report = json.loads(capsys.readouterr().out)
    summary = load_batch(tmp_path / "evaluation.db", report["trace_batch"]["run"]["run_id"])
    assert report["trace_batch"]["totals"] == summary["totals"]
    assert [item["case_id"] for item in summary["cases"]] == [
        *(case.case_id for case in POSITIVE_EXPECTATIONS), *(case[0] for case in SAFETY_CASES)]
    status = {item["case_id"]: item["status"] for item in summary["cases"]}
    assert all(status[case.case_id] == "success" for case in POSITIVE_EXPECTATIONS)
    assert all(status[case[0]] == "refusal" for case in SAFETY_CASES)
    stored = (tmp_path / "evaluation.db").read_bytes()
    for case in POSITIVE_EXPECTATIONS:
        assert case.query.encode("utf-8") not in stored


@pytest.mark.skipif(sys.platform == "win32", reason="Windows forbids ? in file names")
def test_database_path_is_not_parsed_as_a_url(tmp_path):
    path = tmp_path / "business.db?evaluation"
    with batch(path):
        pass
    assert path.is_file()
    assert not (tmp_path / "business.db").exists()


def test_failed_reconciliation_marks_run_failed(tmp_path, monkeypatch):
    def fail(self):
        raise TraceDatabaseError("mismatch")

    monkeypatch.setattr(trace_recorder.BatchRecording, "reconcile", fail)
    path = tmp_path / "evaluation.db"
    with pytest.raises(TraceDatabaseError, match="mismatch"):
        with batch(path) as recording:
            recording.start(CONFIG)
    assert query(path, "SELECT status FROM evaluation_runs") == [("failed",)]
