"""评测仪表盘 API：只读、管理员专用，数字可回查明细。 / Evaluation dashboard API: read-only, administrators only, traceable to details."""
import hashlib
import sqlite3
import threading
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine

from app import tracing
from app.api.dashboard import nearest_rank_p95
from app.db.models import Base
from app.evaluation.trace_recorder import record_batch
from app.main import app
from app.services.rag_provider_errors import RagProviderError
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
    for path in ("batches", f"batches/{run_id}", f"batches/{run_id}/usage", f"batches/{run_id}/errors", "traces/" + "a" * 32):
        response = client.get("/api/dashboard/" + path, headers={"X-User-Id": "employee", "X-Role-Ids": "EMPLOYEE"})
        assert response.status_code == 403
        assert run_id not in response.text
        assert client.get("/api/dashboard/" + path).status_code == 422


def test_missing_configuration_and_empty_database_are_not_errors(client, database, monkeypatch) -> None:
    monkeypatch.delenv("EVALUATION_TRACE_DB")
    assert client.get("/api/dashboard/batches", headers=ADMIN).json() == {"configured": False, "batches": [], "unreadable": 0}
    assert client.get("/api/dashboard/batches/" + "a" * 32, headers=ADMIN).status_code == 404

    monkeypatch.setenv("EVALUATION_TRACE_DB", str(database))
    with record_batch(database, source="prius", dataset_version="v1", dataset_sha256="0" * 64):
        pass
    assert client.get("/api/dashboard/batches", headers=ADMIN).json() == {"configured": True, "batches": [], "unreadable": 0}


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
    assert data["outcomes"] == {"success": 3, "refusal": 1, "permission_denied": 0, "system_error": 0}
    assert data["refusal_rate"] == 0.25
    assert [item["case_id"] for item in data["cases"]] == ["Q004", "Q003", "Q002", "Q001"]
    with closing(sqlite3.connect(database)) as db:
        start, = db.execute("SELECT min(started_at) FROM traces").fetchone()
        rows = db.execute("SELECT started_at, duration_ms FROM traces").fetchall()
    assert datetime.fromisoformat(data["period"]["start"]) == datetime.fromisoformat(start).replace(tzinfo=UTC)
    latest = max(datetime.fromisoformat(s).timestamp() + d / 1000 for s, d in rows)
    assert datetime.fromisoformat(data["period"]["end"]).replace(tzinfo=None).timestamp() == pytest.approx(latest, abs=0.002)

    for item in data["cases"]:
        detail = client.get("/api/dashboard/traces/" + item["trace_id"], headers=ADMIN).json()
        assert detail["evaluation"] == {
            "batch_id": run_id, "source": "prius", "case_id": item["case_id"], "repetition": 1}
        assert (detail["status"], detail["duration_ms"]) == (item["status"], pytest.approx(item["duration_ms"], abs=0.001))
        assert detail["method"] is detail["path"] is detail["status_code"] is None
        assert [span["name"] for span in detail["spans"]] == ["evaluation.case", "retrieval"]
        assert detail["known_total_tokens"] == detail["unknown_token_calls"] == 0


def test_every_counted_request_can_be_opened(client, database) -> None:
    run_id = record(database, [index % 3 != 0 for index in range(25)])
    data = client.get("/api/dashboard/batches/" + run_id, headers=ADMIN).json()
    assert [item["case_id"] for item in data["cases"]] == [f"Q{index:03d}" for index in range(25, 0, -1)]
    assert data["requests"] == len({item["trace_id"] for item in data["cases"]}) == 25
    assert sum(item["status"] == "refusal" for item in data["cases"]) == data["outcomes"]["refusal"] == 9
    oldest = data["cases"][-1]
    assert client.get("/api/dashboard/traces/" + oldest["trace_id"], headers=ADMIN).json()["evaluation"]["case_id"] == "Q001"


@pytest.mark.parametrize("column, value", [
    ("configuration", "null"), ("configuration", "{broken"), ("configuration", "[1]"), ("started_at", "yesterday"),
])
def test_one_damaged_batch_does_not_hide_the_others(client, database, column, value) -> None:
    good, bad = record(database, [True]), record(database, [True])
    with closing(sqlite3.connect(database)) as db:
        db.execute(f"UPDATE evaluation_runs SET {column} = ? WHERE run_id = ?", (value, bad))
        db.commit()
    listing = client.get("/api/dashboard/batches", headers=ADMIN)
    assert listing.status_code == 200
    assert ([item["run_id"] for item in listing.json()["batches"]], listing.json()["unreadable"]) == ([good], 1)
    assert client.get("/api/dashboard/batches/" + good, headers=ADMIN).status_code == 200
    broken = client.get("/api/dashboard/batches/" + bad, headers=ADMIN)
    assert (broken.status_code, broken.json()) == (503, {"detail": "Evaluation records are unavailable."})


@pytest.mark.parametrize("statement", [
    "UPDATE traces SET started_at = 'yesterday'", "UPDATE spans SET attributes = '{broken'",
])
def test_damaged_trace_is_reported_as_unavailable(client, database, statement) -> None:
    run_id = record(database, [True])
    trace_id = client.get("/api/dashboard/batches/" + run_id, headers=ADMIN).json()["cases"][0]["trace_id"]
    with closing(sqlite3.connect(database)) as db:
        db.execute(statement)
        db.commit()
    for path in ("batches/" + run_id, "traces/" + trace_id):
        response = client.get("/api/dashboard/" + path, headers=ADMIN)
        assert (response.status_code, response.json()["detail"]) == (503, "Evaluation records are unavailable.")


def test_a_batch_being_written_is_read_from_one_snapshot(client, database) -> None:
    """核对的两次查询之间有新题写入时，不得误报对不上。
    A case saved between the two queries of the check must not look like a mismatch."""
    writers = []

    def write_between_queries(connection, cursor, statement, *_):
        if not writers and statement.startswith("SELECT count(spans.span_id)") and "JSON" in statement:
            writers.append(threading.Thread(target=add_case))
            writers[0].start()
            writers[0].join(timeout=0.5)  # blocked by the open snapshot; saved once it has been released

    def add_case():
        with batch.case("Q02") as case:
            case.finish(True, [])

    with record_batch(database, source="prius", dataset_version="v1", dataset_sha256="0" * 64) as batch:
        batch.start(CONFIG)
        with batch.case("Q01") as case:
            case.finish(True, [])
        event.listen(Engine, "before_cursor_execute", write_between_queries)
        try:
            response = client.get("/api/dashboard/batches/" + batch.run_id, headers=ADMIN)
        finally:
            event.remove(Engine, "before_cursor_execute", write_between_queries)
        writers[0].join(timeout=30)
        assert (response.status_code, response.json().get("requests")) == (200, 1)
        assert client.get("/api/dashboard/batches/" + batch.run_id, headers=ADMIN).json()["requests"] == 2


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


def test_reported_zero_tokens_are_not_unknown(client, database) -> None:
    run_id = record(database, [True], calls=(("usd", 0), ("usd", None)))
    data = client.get("/api/dashboard/batches/" + run_id, headers=ADMIN).json()
    assert (data["known_total_tokens"], data["known_token_calls"], data["unknown_token_calls"]) == (0, 1, 1)
    run_id = record(database, [True], calls=(("usd", None),))
    data = client.get("/api/dashboard/batches/" + run_id, headers=ADMIN).json()
    assert (data["known_total_tokens"], data["known_token_calls"], data["unknown_token_calls"]) == (0, 0, 1)


def record_calls(path, cases):
    """cases：每题的调用列表 (model, 用量或 None, 重试序号)。 / cases: per case, its calls as (model, usage or None, retry index)."""
    with record_batch(path, source="prius", dataset_version="questions-v1", dataset_sha256="0" * 64) as batch:
        batch.start({**CONFIG, "run_mode": "live"})
        for index, calls in enumerate(cases, start=1):
            with batch.case(f"Q{index:03d}") as case:
                for model, usage, retry in calls:
                    try:
                        with model_call("test", model, "answer_generation", retry_index=retry) as call:
                            if usage is None:
                                raise TimeoutError
                            call.usage(**usage)
                    except TimeoutError:
                        pass
                case.finish(True, [])
    return batch.run_id


def test_usage_is_grouped_by_japanese_date_and_model_down_to_each_call(client, database) -> None:
    run_id = record_calls(database, [
        [("usd", None, 0), ("usd", dict(input_tokens=1000, output_tokens=2), 1)],
        [("jpy", dict(input_tokens=4, output_tokens=0), 0)],
        [("usd", dict(input_tokens=0, output_tokens=0), 0), ("unpriced", dict(input_tokens=5, output_tokens=5), 0)],
    ])
    with closing(sqlite3.connect(database)) as db:
        # 14:59 UTC は日本時間の同日、15:00 UTC は翌日。 / 15:00 UTC is already the next day in Japan.
        db.execute("UPDATE spans SET started_at = '2026-12-22 14:59:59.000000' WHERE kind = 'model_call'")
        db.execute("UPDATE spans SET started_at = '2026-12-22 15:00:00.000000' WHERE model_name = 'jpy'")
        db.commit()
    data = client.get(f"/api/dashboard/batches/{run_id}/usage", headers=ADMIN).json()

    assert (data["model_calls"], data["retries"], data["known_total_tokens"], data["unknown_token_calls"]) == (5, 1, 1016, 1)
    assert data["total_tokens"] is None and data["cost_amount"] is None and data["unknown_cost_calls"] == 2
    groups = {(group["date"], group["model"]): group for group in data["groups"]}
    assert list(groups) == [("2026-12-23", "jpy"), ("2026-12-22", "unpriced"), ("2026-12-22", "usd")]
    usd = groups["2026-12-22", "usd"]
    assert (usd["provider"], usd["model_calls"], usd["retries"]) == ("test", 3, 1)
    assert (usd["known_total_tokens"], usd["known_token_calls"], usd["unknown_token_calls"]) == (1002, 2, 1)
    assert [(c["currency"], Decimal(c["amount"])) for c in usd["known_costs"]] == [("USD", Decimal("0.000075"))]
    unpriced = groups["2026-12-22", "unpriced"]
    assert (unpriced["total_tokens"], unpriced["cost_amount"], unpriced["unknown_cost_calls"]) == (10, None, 1)
    assert groups["2026-12-23", "jpy"]["cost_amount"] == "2.0"

    timeout, retried, zero = usd["calls"]
    assert [(c["case_id"], c["retry_index"], c["status"], c["reason"], c["usage_kind"]) for c in usd["calls"]] == [
        ("Q001", 0, "system_error", "model_timeout", "unknown"), ("Q001", 1, "success", None, "actual"),
        ("Q003", 0, "success", None, "actual")]
    assert timeout["total_tokens"] is timeout["cost_amount"] is timeout["billed_units"] is None
    assert (retried["billing_unit"], Decimal(retried["billed_units"]), retried["currency"], retried["price_version"]) == (
        "token", 1002, "USD", "offline-test")
    assert zero["total_tokens"] == 0 and Decimal(zero["cost_amount"]) == 0
    for group in data["groups"]:
        assert len(group["calls"]) == group["model_calls"]
        for call in group["calls"]:
            assert client.get("/api/dashboard/traces/" + call["trace_id"], headers=ADMIN).json()["evaluation"]["case_id"] == call["case_id"]
    assert len({call["span_id"] for group in data["groups"] for call in group["calls"]}) == 5


def test_usage_and_dashboard_totals_agree(client, database) -> None:
    run_id = record_calls(database, [[("usd", dict(input_tokens=3, output_tokens=0), 0), ("usd", None, 0)]] * 4)
    usage = client.get(f"/api/dashboard/batches/{run_id}/usage", headers=ADMIN).json()
    dashboard = client.get(f"/api/dashboard/batches/{run_id}", headers=ADMIN).json()
    for key in ("model_calls", "total_tokens", "known_total_tokens", "known_token_calls", "unknown_token_calls",
                "cost_amount", "currency", "known_costs", "unknown_cost_calls"):
        assert usage[key] == dashboard[key], key


def test_usage_without_model_calls_has_no_groups(client, database) -> None:
    data = client.get(f"/api/dashboard/batches/{record(database, [True])}/usage", headers=ADMIN).json()
    assert (data["model_calls"], data["groups"], data["total_tokens"], data["cost_amount"]) == (0, [], 0, "0")
    assert data["batch"]["run_mode"] == "offline"


def record_failures(path):
    with pytest.raises(RagProviderError):
        with record_batch(path, source="prius", dataset_version="questions-v1", dataset_sha256="0" * 64) as batch:
            batch.start(CONFIG)
            with batch.case("success") as case:
                case.finish(True, [])
            with batch.case("retried") as case:
                for attempt in range(2):
                    try:
                        with model_call("test", "usd", "answer_generation", retry_index=attempt) as call:
                            if not attempt:
                                raise TimeoutError
                            call.usage(input_tokens=1, output_tokens=0)
                    except TimeoutError:
                        pass
                case.finish(True, [])
            for name in ("empty-1", "empty-2"):
                with batch.case(name) as case:
                    with stage("retrieval") as span:
                        span.mark("success", "empty_retrieval")
                    with stage("evidence") as span:
                        span.mark("refusal", "insufficient_evidence")
                    case.finish(False, [])
            with batch.case("weak") as case:
                with stage("evidence") as span:
                    span.mark("refusal", "insufficient_evidence")
                case.finish(False, [])
            with batch.case("failed"):
                with stage("generation"):
                    raise RagProviderError("rag_provider_connection_error")
    return batch.run_id


def test_each_request_is_counted_once_by_its_final_outcome(client, database) -> None:
    run_id = record_failures(database)
    data = client.get(f"/api/dashboard/batches/{run_id}/errors", headers=ADMIN).json()
    assert data["requests"] == 6
    assert data["outcomes"] == {"success": 2, "refusal": 3, "permission_denied": 0, "system_error": 1}
    assert [(group["status"], group["reason"], [case["case_id"] for case in group["cases"]]) for group in data["groups"]] == [
        ("system_error", "external_service_error", ["failed"]),
        ("refusal", "insufficient_evidence", ["weak", "empty-2", "empty-1"])]
    counted = [case["trace_id"] for group in data["groups"] for case in group["cases"]]
    assert len(counted) == len(set(counted)) == data["requests"] - data["outcomes"]["success"]


def test_stage_reasons_are_separate_and_show_how_the_requests_ended(client, database) -> None:
    data = client.get(f"/api/dashboard/batches/{record_failures(database)}/errors", headers=ADMIN).json()
    assert [(item["stage"], item["kind"], item["status"], item["reason"], item["occurrences"], item["outcomes"],
             [case["case_id"] for case in item["cases"]]) for item in data["stage_reasons"]] == [
        ("answer_generation", "model_call", "system_error", "model_timeout", 1,
         {"success": 1, "refusal": 0, "permission_denied": 0, "system_error": 0}, ["retried"]),
        ("retrieval", "stage", "success", "empty_retrieval", 2,
         {"success": 0, "refusal": 2, "permission_denied": 0, "system_error": 0}, ["empty-2", "empty-1"])]
    recovered = data["stage_reasons"][0]["cases"][0]
    assert recovered["status"] == "success", "a request that recovered is not a failure"


def test_permission_denials_are_not_mixed_with_system_errors(client, database) -> None:
    with pytest.raises(PermissionError):
        with record_batch(database, source="prius", dataset_version="v1", dataset_sha256="0" * 64) as batch:
            batch.start(CONFIG)
            with batch.case("Q001") as case:
                case.finish(True, [])
            with batch.case("Q002"), stage("authorization"):
                raise PermissionError("denied")
    run_id = batch.run_id
    data = client.get(f"/api/dashboard/batches/{run_id}/errors", headers=ADMIN).json()
    assert data["outcomes"] == {"success": 1, "refusal": 0, "permission_denied": 1, "system_error": 0}
    assert [(group["status"], group["reason"], len(group["cases"])) for group in data["groups"]] == [
        ("permission_denied", "permission_denied", 1)]
    assert client.get(f"/api/dashboard/batches/{run_id}", headers=ADMIN).json()["outcomes"] == data["outcomes"]


def test_reading_never_changes_the_database(client, database) -> None:
    run_id = record(database, [True, False])
    before = hashlib.sha256(database.read_bytes()).hexdigest()
    database.chmod(0o444)
    try:
        for path in ("batches", "batches/" + run_id, f"batches/{run_id}/usage", f"batches/{run_id}/errors"):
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
    for path in ("batches/" + "0" * 32, "batches/" + "0" * 32 + "/usage", "batches/" + "0" * 32 + "/errors", "traces/" + "0" * 32):
        assert client.get("/api/dashboard/" + path, headers=ADMIN).status_code == 404
    with closing(sqlite3.connect(database)) as db:
        db.execute("UPDATE evaluation_results SET status = 'refusal' WHERE case_id = 'Q001'")
        db.commit()
    for view in ("", "/usage", "/errors"):
        response = client.get("/api/dashboard/batches/" + run_id + view, headers=ADMIN)
        assert (response.status_code, response.json()["detail"]) == (503, "Evaluation records are unavailable.")


def test_request_traces_and_evaluation_traces_stay_apart(client, database, isolated_trace_store) -> None:
    run_id = record(database, [True])
    trace_id = client.get("/api/dashboard/batches/" + run_id, headers=ADMIN).json()["cases"][0]["trace_id"]
    assert client.get("/api/traces/" + trace_id, headers=ADMIN).status_code == 404
    request_id = client.get("/api/dashboard/batches", headers=ADMIN).headers["X-Trace-ID"]
    assert client.get("/api/traces/" + request_id, headers=ADMIN).status_code == 200
    assert client.get("/api/dashboard/traces/" + request_id, headers=ADMIN).status_code == 404


def test_batch_snapshot_starts_before_reconciliation(client, database, monkeypatch):
    from app.api import dashboard

    with closing(sqlite3.connect(database)) as db:
        db.execute("PRAGMA journal_mode=WAL")
    load = dashboard._load
    with record_batch(database, source="prius", dataset_version="v1", dataset_sha256="0" * 64) as batch:
        batch.start(CONFIG)
        with batch.case("Q01") as case:
            case.finish(True, [])

        def append_before_load(bind, run_id):
            with batch.case("Q02") as case:
                case.finish(False, [])
            return load(bind, run_id)

        with monkeypatch.context() as patch:
            patch.setattr(dashboard, "_load", append_before_load)
            url = "/api/dashboard/batches/" + batch.run_id
            assert client.get(url, headers=ADMIN).json()["requests"] == 1
        assert client.get(url, headers=ADMIN).json()["requests"] == 2
