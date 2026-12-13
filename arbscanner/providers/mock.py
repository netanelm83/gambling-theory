"""``--mock`` mode: serve recorded JSON from ``tests/fixtures/<provider>/`` through an
``httpx.MockTransport``, so the real adapter code runs without network or quota.

Fixture files may contain time placeholders, replaced when served so a fixture never
goes stale: ``"{{now}}"``, ``"{{now+3h}}"``, ``"{{now-2m}}"``, ``"{{now+1d2h30m}}"``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

import httpx

from ..timeutil import utcnow

PLACEHOLDER = re.compile(r"\{\{now((?:[+-]\d+[dhm])*)\}\}")
PART = re.compile(r"([+-])(\d+)([dhm])")
UNITS = {"d": "days", "h": "hours", "m": "minutes"}

DEFAULT_FIXTURES_DIR = Path(__file__).resolve().parents[2] / "tests" / "fixtures"


def render(text: str, now: datetime) -> str:
    def repl(m: re.Match) -> str:
        dt = now
        for sign, num, unit in PART.findall(m.group(1)):
            delta = timedelta(**{UNITS[unit]: int(num)})
            dt = dt + delta if sign == "+" else dt - delta
        return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")

    return PLACEHOLDER.sub(repl, text)


def _load(path: Path, now: datetime) -> object:
    return json.loads(render(path.read_text(encoding="utf-8"), now))


def _json(status: int, body: object, headers: dict | None = None) -> httpx.Response:
    return httpx.Response(status, json=body, headers=headers or {})


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", name)


class MockServer:
    """Records the calls it served, for tests and for the scan summary."""

    def __init__(self, fixtures_dir: Path, now: Callable[[], datetime]):
        self.dir = fixtures_dir
        self.now = now
        self.calls: list[httpx.Request] = []

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:  # pragma: no cover - abstract
        raise NotImplementedError


class OddsPapiMock(MockServer):
    """Routes like the real API under ``/v4``."""

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        path = request.url.path.removeprefix("/v4")
        params = request.url.params
        now = self.now()
        if not params.get("apiKey"):
            return _json(401, {"error": {"code": "MISSING_API_KEY", "message": "Missing API key"}})
        if path in ("/account", "/markets", "/fixtures"):
            return _json(200, _load(self.dir / f"{path.strip('/')}.json", now))
        if path == "/odds":
            f = self.dir / f"odds_{_safe(params.get('fixtureId', ''))}.json"
            if not f.exists():
                return _json(404, {"error": {"code": "NOT_FOUND", "message": "Fixture not found"}})
            return _json(200, _load(f, now))
        if path == "/odds-by-tournaments":
            f = self.dir / f"obt_{_safe(params.get('bookmaker', ''))}.json"
            if not f.exists():
                return _json(200, [])
            wanted = {int(t) for t in params.get("tournamentIds", "").split(",") if t}
            return _json(200, [fx for fx in _load(f, now) if fx.get("tournamentId") in wanted])
        return _json(404, {"error": {"code": "NOT_FOUND", "message": f"no mock for {path}"}})


class TheOddsApiMock(MockServer):
    """Routes ``/v4/sports/{sport}/odds`` and sends the quota headers, counting credits."""

    def __init__(self, fixtures_dir: Path, now: Callable[[], datetime], remaining: int = 500):
        super().__init__(fixtures_dir, now)
        self.remaining = remaining
        self.used = 0

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        params = request.url.params
        if not params.get("apiKey"):
            return _json(401, {"message": "API key is missing"})
        quota_headers = {"x-requests-remaining": str(self.remaining), "x-requests-used": str(self.used)}
        if request.url.path.rstrip("/") == "/v4/sports":  # free
            return _json(200, [], quota_headers)
        m = re.fullmatch(r"/v4/sports/([^/]+)/odds/?", request.url.path)
        if not m:
            return _json(404, {"message": "not found"})
        cost = len(params.get("regions", "").split(",")) * len(params.get("markets", "").split(","))
        if self.remaining < cost:
            return _json(429, {"message": "Usage quota has been reached"}, quota_headers)
        self.remaining -= cost
        self.used += cost
        f = self.dir / f"odds_{_safe(m.group(1))}.json"
        body = _load(f, self.now()) if f.exists() else []
        headers = {
            "x-requests-remaining": str(self.remaining),
            "x-requests-used": str(self.used),
            "x-requests-last": str(cost),
        }
        return _json(200, body, headers)


def oddspapi_mock(fixtures_dir: Path | None = None, now: Callable[[], datetime] = utcnow) -> OddsPapiMock:
    return OddsPapiMock((fixtures_dir or DEFAULT_FIXTURES_DIR) / "oddspapi", now)


def theoddsapi_mock(fixtures_dir: Path | None = None, now: Callable[[], datetime] = utcnow,
                    remaining: int = 500) -> TheOddsApiMock:
    return TheOddsApiMock((fixtures_dir or DEFAULT_FIXTURES_DIR) / "theoddsapi", now, remaining)
