"""Structured logging that never writes tokens or secrets."""

from __future__ import annotations

import logging
import re
from typing import Any

SECRET_KEYS = re.compile(
    r"(access_token|api_secret|api_key|password|authorization|request_token|refresh_token|database_url|database_password)",
    re.IGNORECASE,
)
DATABASE_URL_VALUE = re.compile(r"postgres(?:ql)?://\S+", re.IGNORECASE)


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = SECRET_KEYS.sub("[redacted]", record.msg)
            record.msg = DATABASE_URL_VALUE.sub("[redacted-database-url]", record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {k: _redact(k, v) for k, v in record.args.items()}
            elif isinstance(record.args, tuple):
                record.args = tuple(_redact("", a) for a in record.args)
        return True


def _redact(key: str, value: Any) -> Any:
    if SECRET_KEYS.search(str(key)):
        return "[redacted]"
    if isinstance(value, str) and SECRET_KEYS.search(value):
        return "[redacted]"
    if isinstance(value, str) and DATABASE_URL_VALUE.search(value):
        return "[redacted-database-url]"
    return value


def setup_logging(level: int = logging.INFO) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    )
    handler.addFilter(RedactingFilter())
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("kiteconnect").setLevel(logging.INFO)
