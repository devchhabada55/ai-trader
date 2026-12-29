"""Persist the daily Kite access token encrypted. Never log the token."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from trader.clock import get_clock, now_ist
from trader.crypto import decrypt_text, encrypt_text
from trader.db import get_conn, init_db


class SessionStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self._status_cache: dict | None = None
        init_db(path)

    def save(self, access_token: str, user_id: str | None, login_at: datetime | None = None) -> datetime:
        clock = get_clock()
        login = now_ist(login_at)
        expires = clock.token_expiry_for_login(login)
        with get_conn(self.path) as conn:
            conn.execute(
                """
                INSERT INTO sessions (id, user_id, access_token_enc, login_at, expires_at)
                VALUES (1, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    user_id=excluded.user_id,
                    access_token_enc=excluded.access_token_enc,
                    login_at=excluded.login_at,
                    expires_at=excluded.expires_at
                """,
                (user_id, encrypt_text(access_token), login.isoformat(), expires.isoformat()),
            )
        self._status_cache = {
            "logged_in": True,
            "user_id": user_id,
            "login_at": login.isoformat(),
            "expires_at": expires.isoformat(),
        }
        return expires

    def load(self) -> dict | None:
        with get_conn(self.path) as conn:
            row = conn.execute("SELECT * FROM sessions WHERE id=1").fetchone()
        if not row:
            self._status_cache = {"logged_in": False}
            return None
        expires = datetime.fromisoformat(row["expires_at"])
        if not get_clock().token_valid(expires):
            self._status_cache = {"logged_in": False}
            return None
        payload = {
            "user_id": row["user_id"],
            "access_token": decrypt_text(row["access_token_enc"]),
            "login_at": row["login_at"],
            "expires_at": row["expires_at"],
        }
        self._status_cache = {
            "logged_in": True,
            "user_id": payload["user_id"],
            "login_at": payload["login_at"],
            "expires_at": payload["expires_at"],
        }
        return payload

    def clear(self) -> None:
        with get_conn(self.path) as conn:
            conn.execute("DELETE FROM sessions")
        self._status_cache = {"logged_in": False}

    def status(self) -> dict:
        session = self.load()
        if not session:
            return {"logged_in": False}
        return {
            "logged_in": True,
            "user_id": session["user_id"],
            "login_at": session["login_at"],
            "expires_at": session["expires_at"],
        }

    def cached_status(self) -> dict:
        if self._status_cache is None:
            return {"logged_in": False}
        return dict(self._status_cache)
