"""把旧 trace 库的费用列从浮点数改为精确十进制文本。 / Converts float costs in an older trace database to exact decimal text.

Stop the application first, then name the database explicitly:
    python -m scripts.migrate_cost_precision business.db
    python -m scripts.migrate_cost_precision business.db --backup D:/backups/business-before.db

- A verified backup is written before any change, and an existing file is never overwritten.
- Everything runs in one transaction: on any error the database stays exactly as it was (exit code 1).
- Running it again on a migrated database does nothing.
- Only the cost column and its constraint change. Digits that the old float column already lost cannot be
  recovered: each amount becomes the shortest decimal that identifies the stored value.
"""
import argparse
import math
import re
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from app.db.models import COST_CHECK

_OLD_COLUMN = re.compile(r"\bcost_amount NUMERIC\(20, 8\)")
_OLD_CHECK = re.compile(r"\s*CONSTRAINT ck_span_cost CHECK \(cost_amount >= 0\),")
_TEMPORARY = "spans_cost_migration"


class MigrationError(Exception):
    """迁移无法安全进行。 / The migration cannot proceed safely."""


def _cost_text(value):
    """repr 是能还原同一浮点值的最短十进制。 / repr gives the shortest decimal that identifies the same float."""
    return None if value is None else f"{Decimal(repr(value)):f}"


def _new_table_sql(old_sql: str) -> str:
    """只替换费用列和费用约束，其余定义原样保留。 / Replaces only the cost column and its constraint."""
    sql, columns = _OLD_COLUMN.subn("cost_amount VARCHAR", _OLD_CHECK.sub("", old_sql))
    sql, names = re.subn(r'^CREATE TABLE "?spans"?', f"CREATE TABLE {_TEMPORARY}", sql)
    if columns != 1 or names != 1 or "ck_span_cost" in sql:
        raise MigrationError("unexpected spans table definition")
    return f"{sql.rstrip().removesuffix(')')}, CONSTRAINT ck_span_cost CHECK ({COST_CHECK}))"


def _check_costs(db: sqlite3.Connection) -> None:
    bad = [span_id for span_id, value in db.execute(
        "SELECT span_id, cost_amount FROM spans WHERE cost_amount IS NOT NULL")
        if not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0]
    if bad:
        raise MigrationError(f"{len(bad)} span(s) hold an invalid cost; correct them first: {', '.join(bad[:10])}")


def _back_up(path: Path, target: Path) -> None:
    """另开连接读取；写锁已持有，因此备份与迁移起点一致。 / Reads on its own connection while the write lock is held."""
    target.touch(mode=0o600, exist_ok=False)
    with closing(sqlite3.connect(path)) as source, closing(sqlite3.connect(target)) as copy:
        source.backup(copy)
        if copy.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            raise MigrationError("the backup failed its integrity check")


def _copy_rows(db: sqlite3.Connection, columns: list[str]) -> None:
    names = ", ".join(f'"{name}"' for name in columns)
    values = names.replace('"cost_amount"', 'cost_text("cost_amount")')
    db.execute(f"INSERT INTO {_TEMPORARY} (rowid, {names}) SELECT rowid, {values} FROM spans")


def _verify(db: sqlite3.Connection, columns: list[str]) -> None:
    names = ", ".join(f'"{name}"' for name in columns)
    values = names.replace('"cost_amount"', 'cost_text("cost_amount")')
    old, new = f"SELECT rowid, {values} FROM spans", f"SELECT rowid, {names} FROM {_TEMPORARY}"
    for left, right in ((old, new), (new, old)):
        if db.execute(f"SELECT count(*) FROM ({left} EXCEPT {right})").fetchone()[0]:
            raise MigrationError("copied rows differ from the originals")


def migrate(path: Path, backup: Path | None = None, timeout: float = 5.0) -> Path | None:
    """迁移一个数据库；返回备份路径，无需迁移时返回 None。 / Migrates one database; returns the backup path, or None if nothing was needed."""
    if not path.is_file():
        raise MigrationError(f"database not found: {path}")
    with closing(sqlite3.connect(path, timeout=timeout, isolation_level=None)) as db:
        db.create_function("cost_text", 1, _cost_text, deterministic=True)
        # 重建被自身引用的表时必须关闭，且只能在事务外设置。 / Required to rebuild a self-referencing table; must be set outside a transaction.
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("BEGIN IMMEDIATE")
        try:
            info = db.execute("PRAGMA table_info(spans)").fetchall()
            types = {row[1]: row[2] for row in info}
            if not info or types.get("cost_amount") == "VARCHAR":
                db.execute("ROLLBACK")
                return None
            columns = [row[1] for row in info]
            old_sql = db.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'spans'").fetchone()[0]
            new_sql = _new_table_sql(old_sql)
            _check_costs(db)
            broken_references = db.execute("PRAGMA foreign_key_check").fetchall()

            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
            backup = backup or path.with_name(f"{path.name}.cost-backup-{stamp}")
            _back_up(path, backup)

            attached = [row[0] for row in db.execute(
                "SELECT sql FROM sqlite_master WHERE tbl_name = 'spans' AND type IN ('index', 'trigger') AND sql IS NOT NULL")]
            db.execute(new_sql)
            _copy_rows(db, columns)
            _verify(db, columns)
            db.execute("DROP TABLE spans")
            db.execute(f"ALTER TABLE {_TEMPORARY} RENAME TO spans")
            for sql in attached:
                db.execute(sql)
            if db.execute("PRAGMA foreign_key_check").fetchall() != broken_references:
                raise MigrationError("the migration would change foreign-key integrity")
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
    return backup


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Convert float costs in a trace database to exact decimal text.")
    parser.add_argument("database", type=Path, help="SQLite file to migrate; stop the application first")
    parser.add_argument("--backup", type=Path, help="backup file to create (default: next to the database)")
    parser.add_argument("--timeout", type=float, default=5.0, help="seconds to wait for a database lock")
    args = parser.parse_args(argv)
    try:
        backup = migrate(args.database, args.backup, args.timeout)
    except (MigrationError, sqlite3.Error, OSError) as error:
        print(f"Migration stopped; the database was not changed: {error}", file=sys.stderr)
        return 1
    print("Costs are already stored as decimal text, or there is no spans table; nothing to do." if backup is None
          else f"Migration finished. Backup: {backup}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
