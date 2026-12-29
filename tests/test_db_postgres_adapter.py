"""Mocked PostgreSQL adapter tests. These do not connect to Supabase."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from trader.config import database_backend, database_ssl_mode, database_url
from trader.db import (
    PG_SCHEMA_STATEMENTS,
    SCHEMA_VERSION,
    CompatRow,
    PostgresConnection,
    adapt_sql,
    connect,
    get_conn,
    init_db,
)


class FakeCursor:
    def __init__(self, owner: "FakeRawConnection") -> None:
        self.owner = owner
        self.rowcount = 1
        self._rows: list[dict[str, Any]] = []

    def execute(self, sql: str, params: Any = None) -> None:
        self.owner.statements.append((sql, params))
        if self.owner.fail_on_execute:
            raise RuntimeError("execute failed")
        if "FROM schema_meta" in sql:
            self._rows = list(self.owner.schema_rows)
        else:
            self._rows = list(self.owner.next_rows)

    def fetchone(self) -> dict[str, Any] | None:
        if not self._rows:
            return None
        return self._rows[0]

    def fetchall(self) -> list[dict[str, Any]]:
        return list(self._rows)


class FakeRawConnection:
    def __init__(self) -> None:
        self.statements: list[tuple[str, Any]] = []
        self.commits = 0
        self.rollbacks = 0
        self.closed = False
        self.fail_on_execute = False
        self.schema_rows: list[dict[str, Any]] = []
        self.next_rows: list[dict[str, Any]] = []
        self.row_factory = None
        self.connect_kwargs: dict[str, Any] = {}

    def cursor(self) -> FakeCursor:
        return FakeCursor(self)

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def close(self) -> None:
        self.closed = True


def test_backend_defaults_to_sqlite(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_BACKEND", raising=False)
    assert database_backend() == "sqlite"


def test_backend_rejects_unknown_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_BACKEND", "mysql")
    with pytest.raises(ValueError, match="sqlite or postgres"):
        database_backend()


def test_postgres_requires_database_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_BACKEND", "postgres")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(RuntimeError, match="DATABASE_URL is required"):
        database_url()
    with pytest.raises(RuntimeError, match="DATABASE_URL is required"):
        connect()


def test_tls_mode_defaults_to_require(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_SSL_MODE", raising=False)
    assert database_ssl_mode() == "require"


def test_tls_mode_rejects_plaintext(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_SSL_MODE", "disable")
    with pytest.raises(RuntimeError, match="must enforce TLS"):
        database_ssl_mode()


def test_postgres_connect_enforces_tls_and_dict_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeRawConnection()
    captured: dict[str, Any] = {}

    def fake_psycopg_connect(url: str, **kwargs: Any) -> FakeRawConnection:
        captured["url_present"] = bool(url)
        captured["kwargs"] = kwargs
        return fake

    monkeypatch.setenv("DATABASE_BACKEND", "postgres")
    monkeypatch.setenv("DATABASE_URL", "postgresql://example.invalid/postgres")
    monkeypatch.setenv("DATABASE_SSL_MODE", "require")
    monkeypatch.setattr("psycopg.connect", fake_psycopg_connect)

    conn = connect()
    try:
        assert isinstance(conn, PostgresConnection)
        assert captured["kwargs"]["sslmode"] == "require"
        assert captured["kwargs"]["row_factory"].__name__ == "dict_row"
        fake.next_rows = [{"trade_id": "t1", "status": "open"}]
        row = conn.execute("SELECT trade_id, status FROM paper_trades WHERE trade_id=?", ("t1",)).fetchone()
        assert row is not None
        assert row["trade_id"] == "t1"
        assert row[0] == "t1"
        assert dict(row)["status"] == "open"
        assert fake.statements[-1][0] == "SELECT trade_id, status FROM paper_trades WHERE trade_id=%s"
    finally:
        conn.close()
        assert fake.closed is True


def test_render_rejects_direct_supabase_ipv6_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("DATABASE_BACKEND", "postgres")
    monkeypatch.setenv("DATABASE_URL", "postgresql://postgres:secret@db.example.supabase.co:5432/postgres")
    monkeypatch.setenv("DATABASE_SSL_MODE", "require")
    monkeypatch.setattr("trader.db._direct_supabase_ipv6_only", lambda url: True)

    with pytest.raises(RuntimeError, match="Session pooler URI"):
        connect()


def test_postgres_connection_failure_does_not_fall_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def boom(url: str, sslmode: str) -> None:
        raise OSError("network down")

    sqlite_path = tmp_path / "should-not-exist.db"
    monkeypatch.setenv("DATABASE_BACKEND", "postgres")
    monkeypatch.setenv("DATABASE_URL", "postgresql://example.invalid/postgres")
    monkeypatch.setenv("TRADER_DB_PATH", str(sqlite_path))
    monkeypatch.setattr("trader.db._psycopg_connect", boom)

    with pytest.raises(RuntimeError, match="PostgreSQL connection failed"):
        connect()
    assert not sqlite_path.exists()


def test_postgres_rollback_on_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeRawConnection()
    fake.fail_on_execute = True

    monkeypatch.setenv("DATABASE_BACKEND", "postgres")
    monkeypatch.setenv("DATABASE_URL", "postgresql://example.invalid/postgres")
    monkeypatch.setattr("trader.db._psycopg_connect", lambda url, sslmode: fake)

    with pytest.raises(RuntimeError, match="execute failed"):
        with get_conn() as conn:
            conn.execute("SELECT 1")
    assert fake.rollbacks == 1
    assert fake.commits == 0
    assert fake.closed is True


def test_postgres_connection_cleanup_on_success(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeRawConnection()
    monkeypatch.setenv("DATABASE_BACKEND", "postgres")
    monkeypatch.setenv("DATABASE_URL", "postgresql://example.invalid/postgres")
    monkeypatch.setattr("trader.db._psycopg_connect", lambda url, sslmode: fake)

    with get_conn() as conn:
        conn.execute("SELECT 1")
    assert fake.commits == 1
    assert fake.closed is True


def test_adapt_sql_converts_placeholders_outside_literals() -> None:
    sql = "SELECT '?' AS q, col FROM t WHERE a=? AND b='why?' AND c=?"
    adapted = adapt_sql(sql)
    assert adapted == "SELECT '?' AS q, col FROM t WHERE a=%s AND b='why?' AND c=%s"
    commented = "SELECT 1 -- keep ? here\nWHERE id=?"
    assert adapt_sql(commented) == "SELECT 1 -- keep ? here\nWHERE id=%s"
    blocked = "SELECT /* ? */ name FROM t WHERE id=?"
    assert adapt_sql(blocked) == "SELECT /* ? */ name FROM t WHERE id=%s"
    assert adapt_sql("SELECT * FROM t WHERE name LIKE '100%'") == "SELECT * FROM t WHERE name LIKE '100%%'"


def test_postgres_schema_initialization_uses_postgres_ddl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeRawConnection()
    monkeypatch.setenv("DATABASE_BACKEND", "postgres")
    monkeypatch.setenv("DATABASE_URL", "postgresql://example.invalid/postgres")
    monkeypatch.setattr("trader.db._psycopg_connect", lambda url, sslmode: fake)

    init_db()

    executed = "\n".join(sql for sql, _params in fake.statements)
    assert "PRAGMA" not in executed
    assert "AUTOINCREMENT" not in executed
    assert "CREATE TABLE IF NOT EXISTS schema_meta" in executed
    assert "CREATE TABLE IF NOT EXISTS paper_trades" in executed
    assert "CREATE TABLE IF NOT EXISTS paper_signals" in executed
    assert "GENERATED BY DEFAULT AS IDENTITY" in executed
    assert "DOUBLE PRECISION" in executed
    assert "INSERT INTO schema_meta" in executed
    assert fake.commits == 1
    assert fake.closed is True
    assert any("schema_version" in str(params) for _sql, params in fake.statements)
    assert SCHEMA_VERSION == 1
    assert any("paper_trades" in stmt for stmt in PG_SCHEMA_STATEMENTS)


def test_sqlite_backend_still_creates_local_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = tmp_path / "trader.db"
    monkeypatch.setenv("DATABASE_BACKEND", "sqlite")
    monkeypatch.setenv("TRADER_DB_PATH", str(db))
    init_db(db)
    assert db.exists()
    conn = connect(db)
    try:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='paper_trades'"
        ).fetchone()
        assert row is not None
        assert row["name"] == "paper_trades"
    finally:
        conn.close()


def test_compat_row_supports_dict_and_index() -> None:
    row = CompatRow({"trade_id": "abc", "status": "open"})
    assert row["trade_id"] == "abc"
    assert row[1] == "open"
    assert dict(row) == {"trade_id": "abc", "status": "open"}


def test_postgres_search_path_failure_closes_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeRawConnection()
    fake.fail_on_execute = True
    monkeypatch.setenv("DATABASE_BACKEND", "postgres")
    monkeypatch.setenv("DATABASE_URL", "postgresql://example.invalid/postgres")
    monkeypatch.setenv("DATABASE_SCHEMA", "ai_trader_compat_audit")
    monkeypatch.setattr("trader.db._psycopg_connect", lambda url, sslmode: fake)

    with pytest.raises(RuntimeError, match="execute failed"):
        connect()
    assert fake.closed is True
