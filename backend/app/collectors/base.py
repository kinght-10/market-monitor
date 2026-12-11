from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import urllib3

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,text/plain,*/*",
}


@dataclass
class CollectorResult:
    source_group: str
    records: list[dict[str, Any]] = field(default_factory=list)
    live_indicators: list[str] = field(default_factory=list)
    structured_indicators: list[str] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)


class HttpClient:
    """Lightweight urllib3 wrapper with tight timeouts and isolated failures."""

    def __init__(self, timeout_seconds: float = 6.0) -> None:
        self.timeout_seconds = timeout_seconds
        self._pool = urllib3.PoolManager(
            num_pools=8,
            maxsize=8,
            timeout=urllib3.Timeout(connect=min(3.0, timeout_seconds), read=timeout_seconds),
            retries=urllib3.Retry(total=1, connect=0, read=1, backoff_factor=0.3),
        )

    def get_text(self, url: str, headers: dict[str, str] | None = None) -> str:
        merged = dict(DEFAULT_HEADERS)
        if headers:
            merged.update(headers)
        resp = self._pool.request("GET", url, headers=merged)
        if resp.status >= 400:
            raise RuntimeError(f"HTTP {resp.status} for {url}")
        return resp.data.decode("utf-8", errors="replace")

    def get_json(self, url: str, headers: dict[str, str] | None = None) -> Any:
        text = self.get_text(url, headers=headers)
        return json.loads(text)
