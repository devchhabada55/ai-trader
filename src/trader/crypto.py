"""Encrypt the daily Kite access token at rest."""

from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken

from trader.config import get_settings, session_key_path


def _load_or_create_key() -> bytes:
    settings = get_settings()
    if settings.env.session_encryption_key:
        return settings.env.session_encryption_key.encode("utf-8")
    key_path = session_key_path()
    key_path.parent.mkdir(parents=True, exist_ok=True)
    if key_path.exists():
        return key_path.read_bytes().strip()
    key = Fernet.generate_key()
    key_path.write_bytes(key)
    try:
        key_path.chmod(0o600)
    except OSError:
        pass
    return key


def encrypt_text(plain: str) -> str:
    return Fernet(_load_or_create_key()).encrypt(plain.encode("utf-8")).decode("utf-8")


def decrypt_text(token: str) -> str:
    try:
        return Fernet(_load_or_create_key()).decrypt(token.encode("utf-8")).decode("utf-8")
    except InvalidToken as exc:
        raise ValueError("Unable to decrypt stored session token") from exc
