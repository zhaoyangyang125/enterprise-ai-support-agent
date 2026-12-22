"""评测仪表盘 API：只读、管理员专用，数字可回查明细。 / Evaluation dashboard API: read-only, administrators only, traceable to details."""
import hashlib
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from app import tracing
from app.api.dashboard import nearest_rank_p95
from app.db.models import Base
from app.evaluation.trace_recorder import record_batch
from app.main import app
from app.tracing import model_call, stage

ADMIN = {"X-User-Id": "user", "X-Role-Ids": "ADMIN"}
CONFIG = {"run_mode": "offline", "retrieval": {"vector": {"search_mode": "exact"}}, "embedding": "hash"}
RATE = {"provider": "test", "operation": "answer_generation", "unit": "token", "effective": "2000-01-01",
        "source": "fictional", "per_output": "0"}
PRICING = {"version": "offline-test", "rates": [
    {**RATE, "model": "usd", "currency": "USD", "per_input": "0.000000075"},
    {**RATE, "model": "jpy", "currency": "JPY", "per_input": "0.5"}]}


@pytest.fixture
def database(tmp_path, monkeypatch):
    path = tmp_path / "evaluation.db"
    monkeypatch.setenv("EVALUATION_TRACE_DB", str(path))
    monkeypatch.setattr(tracing, "_PRICING", PRICING)
    return path


@pytest.fixture
def client():
    return TestClient(app)


def record(path, outcomes, source="prius", calls=(), config=CONFIG):
    """记录一批虚构题目；calls 是每题的模型调用 (model, input_tokens)。 / Records fictional cases with the given model calls."""
    with record_batch(path, source=source, dataset_version="questions-v1", dataset_sha256="0" * 64) as batch:
        batch.start(config)
        for index, found in enumerate(outcomes, start=1):
            with batch.case(f"Q{index:03d}") as case:
                with stage("retrieval"):
                    pass
                for model, tokens in calls:
                    with model_call("test", model, "answer_generation") as call:
                        if tokens is not None:
                            call.usage(input_tokens=tokens, output_tokens=0)
                case.finish(found, [])
    return batch.run_id


def test_every_endpoint_requires_an_administrator(client, database) -> None:
    run_id = record(database, [True])
    for path in ("batches", f"batches/{run_id}", "traces/" + "a" * 32):
        response = client.get("/api/dashboard/" + path, headers={"X-User-Id": "employee", "X-Role-Ids": "EMPLOYEE"})
        assert response.status_code == 403
        assert run_id not in response.text
        assert client.get("/api/dashboard/" + path).status_code == 422


def test_missing_configuration_and_empty_database_are_not_errors(client, database, monkeypatch) -> None:
    monkeypatch.delenv("EVALUATION_TRACE_DB")
    assert client.get("/api/dashboard/batches", headers=ADMIN).json() == {"configured": False, "batches": []}
    assert client.get("/api/dashboard/batches/" + "a" * 32, headers=ADMIN).status_code == 404

    monkeypatch.setenv("EVALUATION_TRACE_DB", str(database))
    with record_batch(database, source="prius", dataset_version="v1", dataset_sha256="0" * 64):
        pass
    assert client.get("/api/dashboard/batches", headers=ADMIN).json() == {"configured": True, "batches": []}


def test_batches_are_listed_newest_first_with_their_source(client, database) -> None:
    first = record(database, [True, False])
    second = record(database, [True], source="hokan")
    with pytest.raises(OSError):
        with record_batch(database, source="corpus", dataset_version="v1", dataset_sha256="0" * 64) as batch:
            batch.start(CONFIG)
            raise OSError
    batches = client.get("/api/dashboard/batches", headers=ADMIN).json()["batches"]
    assert [(b["source"], b["dataset"], b["cases"], b["status"]) for b in batches] == [
        ("corpus", "v1", 0, "failed"), ("hokan", "questions-v1", 1, "completed"), ("prius", "questions-v1", 2, "completed")]
    assert [b["run_id"] for b in batches[1:]] == [second, first]
    assert batches[1]["search_mode"] == "exact" and batches[1]["run_mode"] == "offline"
    assert datetime.fromisoformat(batches[1]["started_at"]).utcoffset().total_seconds() == 0


def test_summary_numbers_can_be_traced_to_the_cases(client, database) -> None:
    run_id = record(database, [True, True, False, True])
    data = client.get("/api/dashboard/batches/" + run_id, headers=ADMIN).json()

    assert data["batch"]["run_id"] == run_id
    assert data["requests"] == 4
    assert data["outcomes"] == {"success": 3, "refusal": 1, "system_error": 0}
    assert data["refusal_rate"] == 0.25
    assert [item["case_id"] for item in data["recent"]] == ["Q004", "Q003", "Q002", "Q001"]
    with closing(sqlite3.connect(database)) as db:
        start, = db.execute("SELECT min(started_at) FROM traces").fetchone()
        rows = db.execute("SELECT started_at, duration_ms FROM traces").fetchall()
    assert datetime.fromisoformat(data["period"]["start"]) == datetime.fromisoformat(start).replace(tzinfo=UTC)
    latest = max(datetime.fromisoformat(s).timestamp() + d / 1000 for s, d in rows)
    assert datetime.fromisoformat(data["period"]["end"]).replace(tzinfo=None).timestamp() == pytest.approx(latest, abs=0.002)

    for item in data["recent"]:
        detail = client.get("/api/dashboard/traces/" + item["trace_id"], headers=ADMIN).json()
        assert detail["evaluation"] == {
            "batch_id": run_id, "source": "prius", "case_id": item["case_id"], "repetition": 1}
        assert (detail["status"], detail["duration_ms"]) == (item["status"], pytest.approx(item["duration_ms"], abs=0.001))
        assert detail["method"] is detail["path"] is detail["status_code"] is None
        assert [span["name"] for span in detail["spans"]] == ["evaluation.case", "retrieval"]
        assert detail["known_total_tokens"] == detail["unknown_token_calls"] == 0


def test_recent_list_is_limited_but_totals_cover_the_whole_batch(client, database) -> None:
    run_id = record(database, [True] * 25)
    data = client.get("/api/dashboard/batches/" + run_id, headers=ADMIN).json()
    assert data["requests"] == 25 and len(data["recent"]) == 20
    assert data["recent"][0]["case_id"] == "Q025"


@pytest.mark.parametrize("count, expected", [(1, 1), (50, 48), (93, 89), (100, 95)])
def test_p95_uses_the_nearest_rank(count, expected) -> None:
    assert nearest_rank_p95([float(value) for value in range(count, 0, -1)]) == expected


def test_p95_is_withheld_below_fifty_requests(client, database) -> None:
    small = client.get("/api/dashboard/batches/" + record(database, [True] * 49), headers=ADMIN).json()["latency"]
    assert small == {"p95_ms": None, "samples": 49, "minimum_samples": 50}
    run_id = record(database, [True] * 50)
    latency = client.get("/api/dashboard/batches/" + run_id, headers=ADMIN).json()["latency"]
    with closing(sqlite3.connect(database)) as db:
        durations = sorted(row[0] for row in db.execute(
            "SELECT duration_ms FROM traces JOIN evaluation_results USING (trace_id) WHERE run_id = ?", (run_id,)))
    assert latency["samples"] == 50 and latency["p95_ms"] == pytest.approx(durations[47], abs=0.001)


@pytest.mark.parametrize("calls, tokens, unknown_tokens, costs, unknown_costs, total_tokens, total_cost", [
    ((), 0, 0, {}, 0, 0, "0"),
    ((("usd", 1000),), 2000, 0, {"USD": "0.00015"}, 0, 2000, "0.00015"),
    ((("usd", 1000), ("usd", None)), 2000, 2, {"USD": "0.00015"}, 2, None, None),
    ((("usd", 1000), ("jpy", 4)), 2008, 0, {"JPY": "4", "USD": "0.00015"}, 0, 2008, None),
])
def test_usage_separates_known_unknown_and_currencies(
    client, database, calls, tokens, unknown_tokens, costs, unknown_costs, total_tokens, total_cost,
) -> None:
    data = client.get("/api/dashboard/batches/" + record(database, [True, True], calls=calls), headers=ADMIN).json()
    assert data["model_calls"] == 2 * len(calls)
    assert (data["known_total_tokens"], data["unknown_token_calls"], data["total_tokens"]) == (tokens, unknown_tokens, total_tokens)
    assert {item["currency"]: Decimal(item["amount"]) for item in data["known_costs"]} == {
        currency: Decimal(amount) for currency, amount in costs.items()}
    assert data["unknown_cost_calls"] == unknown_costs
    assert (None if data["cost_amount"] is None else Decimal(data["cost_amount"])) == (
        None if total_cost is None else Decimal(total_cost))


def test_reading_never_changes_the_database(client, database) -> None:
    run_id = record(database, [True, False])
    before = hashlib.sha256(database.read_bytes()).hexdigest()
    database.chmod(0o444)
    try:
        for path in ("batches", "batches/" + run_id):
            assert client.get("/api/dashboard/" + path, headers=ADMIN).status_code == 200
    finally:
        database.chmod(0o644)
    assert hashlib.sha256(database.read_bytes()).hexdigest() == before
    assert sorted(item.name for item in database.parent.iterdir() if item.name.startswith("evaluation")) == ["evaluation.db"]


def test_unusable_databases_fail_without_revealing_the_path(client, database, tmp_path, monkeypatch) -> None:
    business = tmp_path / "business-copy.db"
    engine = create_engine("sqlite:///" + business.as_posix())
    Base.metadata.create_all(engine)
    engine.dispose()
    broken = tmp_path / "broken.db"
    broken.write_bytes(b"not a database" * 100)
    for path in (tmp_path / "missing.db", business, broken, tmp_path):
        monkeypatch.setenv("EVALUATION_TRACE_DB", str(path))
        response = client.get("/api/dashboard/batches", headers=ADMIN)
        assert (response.status_code, response.json()) == (503, {"detail": "Evaluation records are unavailable."}), path
    assert not (tmp_path / "missing.db").exists()


def test_application_database_is_refused(client, tmp_path, monkeypatch) -> None:
    from app.db import session

    monkeypatch.chdir(tmp_path)
    with record_batch(tmp_path / "business.db.tmp", source="x", dataset_version="v", dataset_sha256="0" * 64):
        pass
    (tmp_path / "business.db.tmp").rename(tmp_path / "business.db")
    monkeypatch.setattr(session, "DATABASE_URL", "sqlite:///./business.db")
    monkeypatch.setenv("EVALUATION_TRACE_DB", "business.db")
    assert client.get("/api/dashboard/batches", headers=ADMIN).status_code == 503


def test_unknown_ids_and_inconsistent_records(client, database) -> None:
    run_id = record(database, [True, True])
    for path in ("batches/" + "0" * 32, "traces/" + "0" * 32):
        assert client.get("/api/dashboard/" + path, headers=ADMIN).status_code == 404
    with closing(sqlite3.connect(database)) as db:
        db.execute("UPDATE evaluation_results SET status = 'refusal' WHERE case_id = 'Q001'")
        db.commit()
    response = client.get("/api/dashboard/batches/" + run_id, headers=ADMIN)
    assert (response.status_code, response.json()["detail"]) == (503, "Evaluation records are unavailable.")


def test_request_traces_and_evaluation_traces_stay_apart(client, database, isolated_trace_store) -> None:
    run_id = record(database, [True])
    trace_id = client.get("/api/dashboard/batches/" + run_id, headers=ADMIN).json()["recent"][0]["trace_id"]
    assert client.get("/api/traces/" + trace_id, headers=ADMIN).status_code == 404
    request_id = client.get("/api/dashboard/batches", headers=ADMIN).headers["X-Trace-ID"]
    assert client.get("/api/traces/" + request_id, headers=ADMIN).status_code == 200
    assert client.get("/api/dashboard/traces/" + request_id, headers=ADMIN).status_code == 404


def test_orphan_result_cannot_silently_reduce_batch_size(client, database):
    run_id = record(database, [True, False])
    with closing(sqlite3.connect(database)) as db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("UPDATE evaluation_results SET trace_id='missing' WHERE case_id='Q002'")
        db.commit()
    assert client.get("/api/dashboard/batches/" + run_id, headers=ADMIN).status_code == 503


def test_zero_token_report_is_counted_even_with_unknown_calls(client, database):
    run_id = record(database, [True], calls=[("usd", 0), ("usd", None)])
    data = client.get("/api/dashboard/batches/" + run_id, headers=ADMIN).json()
    assert data["total_tokens"] is None
    assert data["known_total_tokens"] == 0
    assert data["known_token_calls"] == data["unknown_token_calls"] == 1
