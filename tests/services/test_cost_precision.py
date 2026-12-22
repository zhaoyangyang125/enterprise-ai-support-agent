"""费用精确存储和旧库迁移；只使用临时数据库。 / Exact cost storage and the explicit migration, on temporary databases only."""
import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError, StatementError
from sqlalchemy.orm import sessionmaker

from app import tracing
from app.db.models import Base, Span, Trace
from app.main import app
from app.tracing import capture, model_call
from scripts import migrate_cost_precision as migration

ADMIN = {"X-User-Id": "user", "X-Role-Ids": "ADMIN"}
NOW = "2026-12-22 00:00:00.000000"


def open_store(path):
    engine = create_engine("sqlite:///" + path.as_posix())
    return engine, sessionmaker(bind=engine, expire_on_commit=False)


def save(factory, trace_id, costs, currency="USD"):
    now = datetime.now(UTC)
    with factory() as session:
        session.add(Trace(trace_id=trace_id, method="GET", path="/api/x", status_code=200, status="success",
                          started_at=now, duration_ms=1))
        session.flush()
        session.add_all(Span(
            span_id=f"{trace_id}-{i}", trace_id=trace_id, name="embedding", kind="model_call", status="success",
            started_at=now, duration_ms=1, retry_index=0, billing_unit="token", total_tokens=1,
            cost_amount=cost, currency=currency, attributes={"position": i}) for i, cost in enumerate(costs))
        session.commit()


def detail(trace_id):
    return TestClient(app).get("/api/traces/" + trace_id, headers=ADMIN).json()


@pytest.mark.parametrize("amount", ["0", "0.013", "0.000000075", "123456789012.12345678", "0.1234567890123456789012345678901"])
def test_cost_is_stored_and_returned_as_the_same_plain_decimal(isolated_trace_store, amount):
    save(isolated_trace_store, "exact", [Decimal(amount)])
    with isolated_trace_store() as session:
        assert session.execute(text("SELECT typeof(cost_amount), cost_amount FROM spans")).one() == ("text", amount)
    data = detail("exact")
    assert data["spans"][0]["cost_amount"] == data["cost_amount"] == data["known_costs"][0]["amount"] == amount


def test_thousand_low_price_calls_sum_exactly(isolated_trace_store, monkeypatch):
    """每百万 Token 0.075 美元，单次费用小于 8 位小数。 / One call costs less than eight decimals can hold."""
    monkeypatch.setattr(tracing, "_PRICING", {"version": "offline-test", "rates": [
        {"provider": "test", "model": "vector", "operation": "embedding", "unit": "token", "currency": "USD",
         "effective": "2000-01-01", "source": "fictional", "per_input": "0.000000075", "per_output": "0"}]})
    with capture("c" * 32) as tree:
        for _ in range(1000):
            with model_call("test", "vector", "embedding") as call:
                call.usage(input_tokens=1, output_tokens=0)
    save(isolated_trace_store, "thousand", [span.cost_amount for span in tree.spans])
    data = detail("thousand")
    assert Decimal(data["cost_amount"]) == Decimal("0.000075")
    assert Decimal(data["known_costs"][0]["amount"]) == Decimal("0.000075")
    assert data["unknown_cost_calls"] == 0


def test_long_products_and_sums_are_not_rounded_to_the_default_context(isolated_trace_store, monkeypatch):
    """Decimal 默认只保留 28 位有效数字。 / The default Decimal context keeps only 28 significant digits."""
    monkeypatch.setattr(tracing, "_PRICING", {"version": "offline-test", "rates": [
        {"provider": "test", "model": "vector", "operation": "embedding", "unit": "token", "currency": "USD",
         "effective": "2000-01-01", "source": "fictional", "per_input": "1.00000000000000000001", "per_output": "0"}]})
    with capture("c" * 32) as tree, model_call("test", "vector", "embedding") as call:
        call.usage(input_tokens=9_000_000_000_000_001, output_tokens=0)
    cost = tree.spans[0].cost_amount
    assert cost == Decimal("9000000000000001.00009000000000000001")
    save(isolated_trace_store, "long", [cost, Decimal("0.00000000000000000001")])
    assert detail("long")["cost_amount"] == "9000000000000001.00009000000000000002"


@pytest.mark.parametrize("amount", ["-0.01", "-0", "", "abc", "NaN", "Infinity", "1,5", "1.", ".5", "1.2.3", "1-2", "1 ", "[1]", "1e9999999", "1.0e-2", "1.2\x00bad"])
def test_new_database_rejects_invalid_amounts(isolated_trace_store, amount):
    save(isolated_trace_store, "row", [Decimal(1)])
    with isolated_trace_store() as session, pytest.raises(IntegrityError):
        session.execute(text("UPDATE spans SET cost_amount = :amount"), {"amount": amount})


@pytest.mark.parametrize("amount", [0.1, Decimal("NaN"), Decimal("Infinity")])
def test_float_and_non_finite_costs_are_refused_before_storage(isolated_trace_store, amount):
    with pytest.raises(StatementError):
        save(isolated_trace_store, "bad", [amount])


# ---- explicit migration ---------------------------------------------------------------------

LEGACY_COSTS = {"zero": 0, "whole": 2, "plain": 0.013, "tiny": 7.5e-08, "smallest": 1e-08, "half": 12.5, "unknown": None}


@pytest.fixture
def legacy(tmp_path):
    """用当前模型还原旧费用列，并写入旧版本允许的不合规记录。 / Rebuilds the old cost column with rows old revisions allowed."""
    engine, _ = open_store(tmp_path / "schema.db")
    Base.metadata.create_all(engine)
    engine.dispose()
    with closing(sqlite3.connect(tmp_path / "schema.db")) as db:
        schema = [row[0] for row in db.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY rowid")]
    path = tmp_path / "business.db"
    with closing(sqlite3.connect(path)) as db:
        for sql in schema:
            if sql.startswith("CREATE TABLE spans"):
                sql = sql.replace("cost_amount VARCHAR", "cost_amount NUMERIC(20, 8)")
                sql = "\n".join(line for line in sql.splitlines() if not any(
                    name in line for name in ("ck_span_cost", "ck_span_outcome", "ck_span_duration", "ck_span_total_tokens")))
            db.execute(sql)
        db.execute("CREATE INDEX ix_custom ON spans (trace_id)")
        db.execute("INSERT INTO users VALUES ('U001')")
        for i, (name, cost) in enumerate(LEGACY_COSTS.items()):
            db.execute("INSERT INTO traces (trace_id, method, path, status_code, status, started_at, duration_ms) "
                       "VALUES (?, 'GET', '/api/x', 200, 'success', ?, 1)", (name, NOW))
            db.execute("INSERT INTO spans (span_id, trace_id, name, kind, status, started_at, duration_ms, retry_index) "
                       "VALUES (?, ?, 'http.request', 'request', 'success', ?, 1, 0)", ("root-" + name, name, NOW))
            # 旧供应商异常：总数小于输入加输出，迁移不得丢弃。 / An old contradictory total must survive the migration.
            db.execute("INSERT INTO spans (span_id, trace_id, parent_span_id, name, kind, status, started_at, duration_ms, "
                       "retry_index, billing_unit, input_tokens, output_tokens, total_tokens, cost_amount, currency, attributes) "
                       "VALUES (?, ?, ?, 'embedding', 'model_call', 'success', ?, 1, 0, 'token', 10, 5, 3, ?, 'USD', ?)",
                       (name, name, "root-" + name, NOW, cost, f'{{"position": {i}}}'))
        db.commit()
    return path


def dump(path):
    with closing(sqlite3.connect(path)) as db:
        return list(db.iterdump())


def rows(path, columns="*"):
    with closing(sqlite3.connect(path)) as db:
        return db.execute(f"SELECT {columns} FROM spans ORDER BY span_id").fetchall()


def backups(path):
    return sorted(p for p in path.parent.iterdir() if p.name.startswith("business.db.") and "backup" in p.name)


def test_migration_keeps_every_row_and_backs_up_first(legacy, monkeypatch):
    before = dump(legacy)
    others = "rowid, span_id, trace_id, parent_span_id, status, input_tokens, output_tokens, total_tokens, currency, attributes"
    kept = rows(legacy, others)

    assert migration.main([str(legacy)]) == 0

    backup, = backups(legacy)
    if os.name == "posix":
        assert backup.stat().st_mode & 0o077 == 0
    assert dump(backup) == before
    assert rows(legacy, others) == kept
    with closing(sqlite3.connect(legacy)) as db:
        stored = dict(db.execute("SELECT span_id, cost_amount FROM spans WHERE kind = 'model_call'"))
        assert db.execute("SELECT count(*) FROM users").fetchone() == (1,)
        assert db.execute("SELECT count(*) FROM sqlite_master WHERE name = 'ix_custom'").fetchone() == (1,)
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE spans SET cost_amount = '-1'")
    # 只写出已存浮点值的最短十进制，不补造位数。 / Shortest decimal of the stored float; no digits are invented.
    assert stored == {"zero": "0", "whole": "2", "plain": "0.013", "tiny": "0.000000075",
                      "smallest": "0.00000001", "half": "12.5", "unknown": None}

    engine, factory = open_store(legacy)
    monkeypatch.setattr(app.state, "trace_session_factory", factory)
    save(factory, "after", [Decimal("123456789012.12345678")])
    assert detail("after")["cost_amount"] == "123456789012.12345678"
    assert detail("tiny")["cost_amount"] == "0.000000075"
    engine.dispose()


def test_numeric_cost_constraint_is_replaced(legacy):
    """费用列仍为数值时加入的旧约束对文本无效，必须换掉。 / The check added for a numeric column is useless for text."""
    old_check = "CONSTRAINT ck_span_cost CHECK (cost_amount >= 0), "
    with closing(sqlite3.connect(legacy)) as db:
        sql, = db.execute("SELECT sql FROM sqlite_master WHERE name = 'spans'").fetchone()
        data = db.execute("SELECT * FROM spans").fetchall()
        db.execute("DROP TABLE spans")
        db.execute(sql.replace("CONSTRAINT ck_span_not_own_parent", old_check + "CONSTRAINT ck_span_not_own_parent"))
        db.executemany(f"INSERT INTO spans VALUES ({','.join('?' * len(data[0]))})", data)
        db.commit()
    assert migration.main([str(legacy)]) == 0
    with closing(sqlite3.connect(legacy)) as db:
        sql, = db.execute("SELECT sql FROM sqlite_master WHERE name = 'spans'").fetchone()
        assert sql.count("ck_span_cost") == 1 and "cost_amount >= 0" not in sql
        for name in ("ck_span_not_own_parent", "ck_span_retry", "ck_span_nonnegative_usage", "uq_span_trace_and_id",
                     "fk_span_parent_in_same_trace"):
            assert name in sql
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE spans SET cost_amount = '-1'")


def test_migration_can_be_repeated(legacy, capsys):
    assert migration.main([str(legacy)]) == 0
    after = dump(legacy)
    assert migration.main([str(legacy)]) == 0
    assert dump(legacy) == after
    assert len(backups(legacy)) == 1  # nothing to change, so no second backup
    assert "already" in capsys.readouterr().out


def test_new_database_and_database_without_spans_need_no_migration(tmp_path):
    engine, _ = open_store(tmp_path / "business.db")
    Base.metadata.create_all(engine)
    engine.dispose()
    assert migration.main([str(tmp_path / "business.db")]) == 0
    with closing(sqlite3.connect(tmp_path / "empty.db")) as db:
        db.execute("CREATE TABLE users (user_id VARCHAR)")
    assert migration.main([str(tmp_path / "empty.db")]) == 0
    assert not backups(tmp_path / "business.db")


@pytest.mark.parametrize("cost", [-0.5, "abc", float("inf")])
def test_invalid_legacy_cost_stops_the_migration_unchanged(legacy, cost, capsys):
    with closing(sqlite3.connect(legacy)) as db:
        db.execute("UPDATE spans SET cost_amount = ? WHERE span_id = 'plain'", (cost,))
        db.commit()
    before = dump(legacy)
    assert migration.main([str(legacy)]) == 1
    assert dump(legacy) == before
    assert "plain" in capsys.readouterr().err


@pytest.mark.parametrize("step", ["_copy_rows", "_verify"])
def test_failure_midway_rolls_back_and_can_be_retried(legacy, monkeypatch, step):
    before = dump(legacy)
    original = getattr(migration, step)

    def broken(*args):
        original(*args)
        raise sqlite3.OperationalError("disk I/O error")

    with monkeypatch.context() as patch:
        patch.setattr(migration, step, broken)
        assert migration.main([str(legacy)]) == 1
    assert dump(legacy) == before
    assert dump(backups(legacy)[0]) == before
    assert migration.main([str(legacy)]) == 0


def test_database_in_use_and_wrong_path_are_left_alone(legacy, tmp_path):
    before = dump(legacy)
    with closing(sqlite3.connect(legacy, isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        assert migration.main([str(legacy), "--timeout", "0.1"]) == 1
        other.execute("ROLLBACK")
    assert dump(legacy) == before and not backups(legacy)
    missing = tmp_path / "missing.db"
    assert migration.main([str(missing)]) == 1
    assert not missing.exists()


def test_existing_backup_is_never_overwritten(legacy, tmp_path):
    target = tmp_path / "keep.db"
    target.write_text("precious")
    before = dump(legacy)
    assert migration.main([str(legacy), "--backup", str(target)]) == 1
    assert target.read_text() == "precious" and dump(legacy) == before


def test_unmigrated_database_still_reads_and_writes(legacy, monkeypatch):
    engine, factory = open_store(legacy)
    monkeypatch.setattr(app.state, "trace_session_factory", factory)
    save(factory, "new", [Decimal("0.000000075")] * 3)
    assert Decimal(detail("new")["cost_amount"]) == Decimal("0.000000225")
    assert detail("plain")["cost_amount"] == "0.013"
    engine.dispose()
