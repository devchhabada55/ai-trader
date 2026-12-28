"""Opt-in read-only PostgreSQL connectivity check. Never initializes schema."""

from __future__ import annotations

import os
from typing import Any

from dotenv import load_dotenv

from trader.config import ROOT, database_ssl_mode, database_url
from trader.db import connect

READ_ONLY_QUERIES = (
    "SELECT 1 AS ok",
    "SELECT current_database() AS database_name",
    "SELECT version() AS server_version",
)
WRITE_SQL_MARKERS = (
    "INSERT ",
    "UPDATE ",
    "DELETE ",
    "CREATE ",
    "ALTER ",
    "DROP ",
    "TRUNCATE ",
    "GRANT ",
    "REVOKE ",
)


def _explicit_backend() -> str:
    return (os.getenv("DATABASE_BACKEND") or "").strip().lower()


def _safe_failure(message: str) -> dict[str, Any]:
    return {"ok": False, "message": message}


def run_db_check() -> dict[str, Any]:
    """Connect with the shared adapter and run harmless read-only queries."""
    load_dotenv(ROOT / ".env")
    if _explicit_backend() != "postgres":
        return _safe_failure("db-check requires DATABASE_BACKEND=postgres")
    try:
        database_url()
    except RuntimeError:
        return _safe_failure("DATABASE_URL is required for db-check")
    try:
        sslmode = database_ssl_mode()
    except RuntimeError:
        return _safe_failure("DATABASE_SSL_MODE must enforce TLS")
    if sslmode != "require":
        return _safe_failure("db-check requires DATABASE_SSL_MODE=require")

    conn = None
    try:
        conn = connect()
        select_row = conn.execute(READ_ONLY_QUERIES[0]).fetchone()
        if select_row is None or int(select_row["ok"]) != 1:
            return _safe_failure("PostgreSQL connection check failed")
        db_row = conn.execute(READ_ONLY_QUERIES[1]).fetchone()
        version_row = conn.execute(READ_ONLY_QUERIES[2]).fetchone()
        database_name = str(db_row["database_name"]) if db_row else "unknown"
        server_version = str(version_row["server_version"]) if version_row else "unknown"
        try:
            conn.rollback()
        except Exception:
            pass
        return {
            "ok": True,
            "message": "PostgreSQL connection check succeeded",
            "database": database_name,
            "server_version": server_version,
        }
    except Exception:
        return _safe_failure("PostgreSQL connection check failed")
    finally:
        if conn is not None:
            conn.close()


def format_db_check_result(result: dict[str, Any]) -> str:
    if not result.get("ok"):
        return str(result.get("message") or "PostgreSQL connection check failed")
    lines = [str(result["message"])]
    if result.get("database"):
        lines.append(f"database: {result['database']}")
    version = str(result.get("server_version") or "")
    if version:
        lines.append(f"server: {version.split(',')[0]}")
    return "\n".join(lines)


def main() -> int:
    result = run_db_check()
    print(format_db_check_result(result))
    return 0 if result.get("ok") else 1
