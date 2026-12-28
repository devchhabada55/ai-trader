"""Mocked db-check tests. These do not connect to Supabase."""

from __future__ import annotations

from typing import Any

import pytest

from trader.ops.db_check import READ_ONLY_QUERIES, WRITE_SQL_MARKERS, format_db_check_result, run_db_check


class FakeCursor:
    def __init__(self, owner: "FakeRawConnection") -> None:
        self.owner = owner
        self._rows: list[dict[str, Any]] = []

    def execute(self, sql: str, params: Any = None) -> None:
        self.owner.statements.append(sql)
        if self.owner.fail_on_execute:
            raise RuntimeError("postgresql://user:secret@example.invalid/postgres boom")
        lowered = sql.lower()
        if "select 1" in lowered:
            self._rows = [{"ok": 1}]
        elif "current_database()" in lowered:
            self._rows = [{"database_name": "postgres"}]
        elif "version()" in lowered:
            self._rows = [{"server_version": "PostgreSQL 15.0 mocked"}]
        else:
            self._rows = []

    def fetchone(self) -> dict[str, Any] | None:
        if not self._rows:
            return None
        return self._rows[0]

    def fetchall(self) -> list[dict[str, Any]]:
        return list(self._rows)


class FakeRawConnection:
    def __init__(self) -> None:
        self.statements: list[str] = []
        self.closed = False
        self.fail_on_execute = False
        self.commits = 0
        self.rollbacks = 0

    def cursor(self) -> FakeCursor:
        return FakeCursor(self)

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def close(self) -> None:
        self.closed = True


def _postgres_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_BACKEND", "postgres")
    monkeypatch.setenv("DATABASE_URL", "postgresql://example.invalid/postgres")
    monkeypatch.setenv("DATABASE_SSL_MODE", "require")
    monkeypatch.setattr("trader.ops.db_check.load_dotenv", lambda *_args, **_kwargs: None)


def test_db_check_requires_explicit_postgres_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("trader.ops.db_check.load_dotenv", lambda *_args, **_kwargs: None)
    monkeypatch.setenv("DATABASE_BACKEND", "sqlite")
    monkeypatch.setenv("DATABASE_URL", "postgresql://example.invalid/postgres")
    result = run_db_check()
    assert result["ok"] is False
    assert "DATABASE_BACKEND=postgres" in result["message"]


def test_db_check_missing_database_url_fails_safely(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("trader.ops.db_check.load_dotenv", lambda *_args, **_kwargs: None)
    monkeypatch.setenv("DATABASE_BACKEND", "postgres")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("DATABASE_SSL_MODE", "require")
    result = run_db_check()
    assert result["ok"] is False
    assert result["message"] == "DATABASE_URL is required for db-check"
    assert "postgresql://" not in result["message"]


def test_db_check_requires_tls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("trader.ops.db_check.load_dotenv", lambda *_args, **_kwargs: None)
    monkeypatch.setenv("DATABASE_BACKEND", "postgres")
    monkeypatch.setenv("DATABASE_URL", "postgresql://example.invalid/postgres")
    monkeypatch.setenv("DATABASE_SSL_MODE", "disable")
    result = run_db_check()
    assert result["ok"] is False
    assert "TLS" in result["message"]


def test_db_check_success_select_1(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeRawConnection()
    _postgres_env(monkeypatch)
    monkeypatch.setattr("trader.db._psycopg_connect", lambda url, sslmode: fake)

    result = run_db_check()

    assert result["ok"] is True
    assert result["message"] == "PostgreSQL connection check succeeded"
    assert result["database"] == "postgres"
    assert fake.closed is True
    assert any(sql.lower().startswith("select 1") for sql in fake.statements)
    rendered = format_db_check_result(result)
    assert "postgresql://" not in rendered
    assert "example.invalid" not in rendered


def test_db_check_connection_failure_is_sanitized(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(url: str, sslmode: str) -> None:
        raise RuntimeError("could not connect with postgresql://user:secret@db.example/postgres")

    _postgres_env(monkeypatch)
    monkeypatch.setattr("trader.db._psycopg_connect", boom)
    result = run_db_check()
    assert result["ok"] is False
    assert result["message"] == "PostgreSQL connection check failed"
    assert "secret" not in result["message"]
    assert "postgresql://" not in result["message"]


def test_db_check_closes_connection_after_query_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeRawConnection()
    fake.fail_on_execute = True
    _postgres_env(monkeypatch)
    monkeypatch.setattr("trader.db._psycopg_connect", lambda url, sslmode: fake)

    result = run_db_check()

    assert result["ok"] is False
    assert fake.closed is True
    assert "secret" not in result["message"]


def test_db_check_does_not_call_init_db(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeRawConnection()
    _postgres_env(monkeypatch)
    monkeypatch.setattr("trader.db._psycopg_connect", lambda url, sslmode: fake)

    def boom_init(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("init_db must not be called during db-check")

    monkeypatch.setattr("trader.db.init_db", boom_init)
    monkeypatch.setattr("trader.__main__.init_db", boom_init)
    result = run_db_check()
    assert result["ok"] is True


def test_db_check_executes_no_schema_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeRawConnection()
    _postgres_env(monkeypatch)
    monkeypatch.setattr("trader.db._psycopg_connect", lambda url, sslmode: fake)

    result = run_db_check()

    assert result["ok"] is True
    executed = " ".join(fake.statements).upper()
    for marker in WRITE_SQL_MARKERS:
        assert marker not in executed
    assert fake.statements == [
        "SELECT 1 AS ok",
        "SELECT current_database() AS database_name",
        "SELECT version() AS server_version",
    ]
    assert list(READ_ONLY_QUERIES) == fake.statements


def test_main_db_check_skips_init_db(monkeypatch: pytest.MonkeyPatch) -> None:
    called = {"init_db": False}

    def boom_init(*_args: Any, **_kwargs: Any) -> None:
        called["init_db"] = True
        raise AssertionError("init_db must not run for db-check")

    monkeypatch.setattr("trader.__main__.init_db", boom_init)
    monkeypatch.setattr("trader.__main__.db_check_main", lambda: 0)
    monkeypatch.setattr("sys.argv", ["trader", "db-check"])
    from trader.__main__ import main

    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 0
    assert called["init_db"] is False
