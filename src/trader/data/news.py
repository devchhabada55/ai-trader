"""Ingest RSS/news as untrusted data. Deduplicate by content hash."""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Iterable
from uuid import uuid4

import feedparser
import httpx

from trader.clock import now_ist
from trader.config import get_settings, raw_dir
from trader.db import get_conn, init_db

log = logging.getLogger(__name__)


def content_hash(title: str, url: str, body: str) -> str:
    raw = f"{title.strip()}|{url.strip()}|{body.strip()}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class NewsIngestor:
    def __init__(self, path: Path | None = None, timeout: float = 15.0) -> None:
        self.path = path
        self.timeout = timeout
        init_db(path)
        raw_dir()

    def urls(self) -> list[str]:
        raw = get_settings().env.news_rss_urls
        return [u.strip() for u in raw.split(",") if u.strip()]

    def ingest_entries(self, source: str, entries: Iterable[dict]) -> int:
        stored = 0
        with get_conn(self.path) as conn:
            for entry in entries:
                title = str(entry.get("title") or "").strip()
                url = str(entry.get("link") or entry.get("url") or "").strip()
                body = str(entry.get("summary") or entry.get("body") or "").strip()
                if not title:
                    continue
                digest = content_hash(title, url, body)
                published = entry.get("published_at") or entry.get("published")
                if isinstance(published, str):
                    try:
                        published = parsedate_to_datetime(published).isoformat()
                    except (TypeError, ValueError, IndexError):
                        published = published
                elif isinstance(published, datetime):
                    published = published.isoformat()
                try:
                    conn.execute("SAVEPOINT news_insert")
                    cursor = conn.execute(
                        """
                        INSERT INTO news_items
                        (id, source, title, url, published_at, body, content_hash, ingested_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(content_hash) DO NOTHING
                        """,
                        (
                            str(uuid4()),
                            source,
                            title,
                            url,
                            published,
                            body,
                            digest,
                            now_ist().isoformat(),
                        ),
                    )
                    conn.execute("RELEASE SAVEPOINT news_insert")
                    if getattr(cursor, "rowcount", 1) != 0:
                        stored += 1
                except Exception:
                    try:
                        conn.execute("ROLLBACK TO SAVEPOINT news_insert")
                    except Exception:
                        pass
                    continue
        return stored

    def fetch_rss(self, url: str) -> int:
        with httpx.Client(timeout=self.timeout, follow_redirects=True) as client:
            response = client.get(url, headers={"User-Agent": "trader-research/0.1"})
            response.raise_for_status()
            raw_path = raw_dir() / f"rss-{content_hash(url, url, '')[:12]}.xml"
            raw_path.write_bytes(response.content)
        parsed = feedparser.parse(response.content)
        entries = [
            {
                "title": e.get("title"),
                "link": e.get("link"),
                "summary": e.get("summary"),
                "published": e.get("published"),
            }
            for e in parsed.entries
        ]
        count = self.ingest_entries(url, entries)
        log.info("Ingested %s new items from %s", count, url)
        return count

    def refresh(self) -> dict[str, int]:
        results: dict[str, int] = {}
        for url in self.urls():
            try:
                results[url] = self.fetch_rss(url)
            except Exception as exc:
                log.warning("News fetch failed for %s: %s", url, exc)
                results[url] = -1
        return results

    def recent(self, limit: int = 50) -> list[dict]:
        with get_conn(self.path) as conn:
            rows = conn.execute(
                "SELECT * FROM news_items ORDER BY ingested_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]
