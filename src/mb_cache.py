"""Rate-limited MusicBrainz API client backed by a local SQLite response cache."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import requests

BASE_URL = "https://musicbrainz.org/ws/2"
DEFAULT_USER_AGENT = "AaronDessnerNetwork/0.1 ( https://github.com/example/aaron-dessner-network )"


class MusicBrainzClient:
    """Thin MusicBrainz WS/2 client with persistent SQLite caching and rate limiting."""

    def __init__(
        self,
        cache_path: Path,
        user_agent: str = DEFAULT_USER_AGENT,
        min_interval_sec: float = 1.05,
        timeout_sec: float = 20.0,
    ) -> None:
        self.cache_path = Path(cache_path)
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.min_interval_sec = min_interval_sec
        self.timeout_sec = timeout_sec
        self._last_request_ts = 0.0
        self._session = requests.Session()
        self._session.headers.update(
            {
                "User-Agent": user_agent,
                "Accept": "application/json",
            }
        )
        self._conn = sqlite3.connect(self.cache_path)
        self._init_db()

    def _init_db(self) -> None:
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS http_cache (
                cache_key TEXT PRIMARY KEY,
                url TEXT NOT NULL,
                status_code INTEGER NOT NULL,
                payload TEXT NOT NULL,
                fetched_at REAL NOT NULL
            )
            """
        )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()
        self._session.close()

    def __enter__(self) -> "MusicBrainzClient":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @staticmethod
    def _make_key(path: str, params: dict[str, Any]) -> str:
        clean = {k: str(v) for k, v in sorted(params.items()) if v is not None}
        return f"{path}?{urlencode(clean)}"

    def get(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Fetch a JSON response from cache or MusicBrainz API with retries."""
        query = dict(params or {})
        if "inc" in query and isinstance(query["inc"], str):
            query["inc"] = query["inc"].replace("+", " ")
        query["fmt"] = "json"
        key = self._make_key(path, query)

        if not force_refresh:
            row = self._conn.execute(
                "SELECT payload FROM http_cache WHERE cache_key = ?", (key,)
            ).fetchone()
            if row is not None:
                return json.loads(row[0])

        url = f"{BASE_URL}/{path.lstrip('/')}"
        last_exc: Exception | None = None
        last_status: int | None = None
        last_body: str = ""
        for attempt in range(5):
            elapsed = time.monotonic() - self._last_request_ts
            if elapsed < self.min_interval_sec:
                time.sleep(self.min_interval_sec - elapsed)

            self._last_request_ts = time.monotonic()
            try:
                resp = self._session.get(url, params=query, timeout=self.timeout_sec)
            except requests.RequestException as exc:
                last_exc = exc
                time.sleep(2.0 * (attempt + 1))
                continue

            if resp.status_code in (429, 500, 502, 503, 504):
                last_status = resp.status_code
                last_body = resp.text[:300]
                retry_after = resp.headers.get("Retry-After")
                wait_s = float(retry_after) if retry_after and retry_after.isdigit() else 2.5 * (attempt + 1)
                time.sleep(wait_s)
                continue

            if not resp.ok:
                try:
                    resp.raise_for_status()
                except requests.HTTPError as exc:
                    raise requests.HTTPError(
                        f"{exc} | body={resp.text[:300]}", response=resp
                    ) from exc
            data = resp.json()
            self._conn.execute(
                """
                INSERT OR REPLACE INTO http_cache
                    (cache_key, url, status_code, payload, fetched_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (key, resp.url, resp.status_code, json.dumps(data), time.time()),
            )
            self._conn.commit()
            return data

        raise RuntimeError(
            f"MusicBrainz request failed for {key}: status={last_status} exc={last_exc} body={last_body}"
        )

    def browse_all(
        self,
        resource: str,
        filter_key: str,
        filter_val: str,
        inc: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Page through a MusicBrainz browse endpoint and return all items."""
        items: list[dict[str, Any]] = []
        offset = 0
        list_key = f"{resource}s"
        count_key = f"{resource}-count"

        while True:
            params: dict[str, Any] = {
                filter_key: filter_val,
                "limit": limit,
                "offset": offset,
            }
            if inc:
                params["inc"] = inc
            data = self.get(resource, params=params)
            batch = data.get(list_key, [])
            items.extend(batch)
            total = data.get(count_key, len(items))
            offset += len(batch)
            if not batch or offset >= total:
                break
        return items
