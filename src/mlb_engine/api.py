"""Small, dependency-free MLB Stats API client; no database side effects."""

from __future__ import annotations

import json
import time
from datetime import date
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

BASE_URL = "https://statsapi.mlb.com"
TRANSIENT_HTTP = {408, 429, 500, 502, 503, 504}


class ApiError(RuntimeError):
    pass


class StatsApi:
    def __init__(
        self,
        timeout: float = 45,
        attempts: int = 4,
        *,
        opener: Callable = urlopen,
        sleep: Callable = time.sleep,
    ):
        if timeout <= 0 or attempts < 1:
            raise ValueError("timeout and attempts must be positive")
        self.timeout = timeout
        self.attempts = attempts
        self.opener = opener
        self.sleep = sleep

    def get(self, path: str, params: dict | None = None) -> bytes:
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError("Expected a relative MLB API path")
        url = BASE_URL + path
        if params:
            url += "?" + urlencode(params)
        request = Request(url, headers={"Accept": "application/json",
                                        "User-Agent": "mlb-prediction-engine/0.1"})
        for attempt in range(self.attempts):
            try:
                with self.opener(request, timeout=self.timeout) as response:
                    payload = response.read()
                try:
                    parsed = json.loads(payload)
                except (ValueError, UnicodeError) as exc:
                    raise ApiError(f"Invalid JSON from {path}") from exc
                if not isinstance(parsed, dict):
                    raise ApiError(f"Expected JSON object from {path}")
                return payload
            except HTTPError as exc:
                code = exc.code
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                exc.close()
                if code not in TRANSIENT_HTTP or attempt + 1 == self.attempts:
                    raise ApiError(f"HTTP {code} from {path}") from exc
                delay = float(retry_after) if retry_after and retry_after.isdigit() else 2**attempt
                self.sleep(min(60, max(1, delay)))
            except (URLError, TimeoutError, ConnectionError) as exc:
                if attempt + 1 == self.attempts:
                    raise ApiError(f"Request failed for {path}") from exc
                self.sleep(min(30, 2**attempt))
        raise AssertionError("Unreachable")

    def game_feed(self, game_pk: int) -> bytes:
        if not isinstance(game_pk, int) or isinstance(game_pk, bool) or game_pk < 1:
            raise ValueError("game_pk must be a positive integer")
        return self.get(f"/api/v1.1/game/{game_pk}/feed/live")

    def schedule(self, date_from: date, date_to: date) -> dict:
        if date_to < date_from:
            raise ValueError("End date precedes start date")
        return json.loads(self.get("/api/v1/schedule", {
            "sportId": 1, "startDate": date_from.isoformat(), "endDate": date_to.isoformat(),
        }))
