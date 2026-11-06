"""Record/replay of API traffic as JSON fixtures.

A fixture file is a JSON list of exchanges:
    {"method": "GET", "path": "/api/v1/markets", "query": {"limit": "100"}, "status": 200, "body": {...}}

`ReplayTransport` serves them to the real client (matching method + path and,
when present in the fixture, the query parameters it lists). Several entries
for the same request are served in order and the last one repeats, so a
sequence of book snapshots replays as a time series.

`RecordingTransport` wraps a real transport and appends every exchange to a
file; `sigcup record-fixtures` uses it once a key exists.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx


def _query(request: httpx.Request) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(request.url.query.decode()).items()}


class ReplayTransport(httpx.BaseTransport):
    def __init__(self, entries: list[dict[str, Any]], *, strict: bool = True):
        self.entries = entries
        self.strict = strict
        self.served: dict[int, int] = {}
        self.lock = threading.Lock()
        self.misses: list[str] = []

    @classmethod
    def from_file(cls, path: str | Path, **kw: Any) -> "ReplayTransport":
        return cls(json.loads(Path(path).read_text(encoding="utf-8")), **kw)

    def _candidates(self, request: httpx.Request) -> list[int]:
        q = _query(request)
        out = []
        for i, e in enumerate(self.entries):
            if e.get("method", "GET").upper() != request.method.upper():
                continue
            if e["path"].rstrip("/") != request.url.path.rstrip("/"):
                continue
            want = e.get("query") or {}
            if any(q.get(k) != str(v) for k, v in want.items()):
                continue
            out.append(i)
        return out

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        with self.lock:
            cands = self._candidates(request)
            if not cands:
                self.misses.append(f"{request.method} {request.url}")
                if self.strict:
                    return httpx.Response(404, json={"error": {"code": "NO_FIXTURE", "message": str(request.url)}})
                return httpx.Response(200, json={})
            key = cands[0]
            n = self.served.get(key, 0)
            idx = cands[min(n, len(cands) - 1)]
            self.served[key] = n + 1
            e = self.entries[idx]
            return httpx.Response(e.get("status", 200), json=e.get("body"), headers=e.get("headers") or {})


class RecordingTransport(httpx.BaseTransport):
    def __init__(self, inner: httpx.BaseTransport, path: str | Path):
        self.inner = inner
        self.path = Path(path)
        self.lock = threading.Lock()
        self.entries: list[dict[str, Any]] = []
        if self.path.exists():
            self.entries = json.loads(self.path.read_text(encoding="utf-8"))

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        resp = self.inner.handle_request(request)
        resp.read()
        try:
            body = resp.json()
        except Exception:
            body = {"_text": resp.text}
        with self.lock:
            self.entries.append(
                {
                    "method": request.method,
                    "path": request.url.path,
                    "query": _query(request),
                    "status": resp.status_code,
                    "body": body,
                }
            )
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self.entries, indent=1), encoding="utf-8")
        return httpx.Response(resp.status_code, json=body, headers={"Retry-After": resp.headers.get("Retry-After", "")}
                              if resp.headers.get("Retry-After") else None)
