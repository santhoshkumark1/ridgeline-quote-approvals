"""Client for the read-only Ridgeline stock API (data/stock_api.md).

Uses the batch endpoint GET /v1/stock?part_numbers=... (max 50 per request).
503 responses, timeouts and connection errors are retried with exponential backoff, honouring
retry_after_seconds (body) or Retry-After (header), each wait capped at backoff_max_seconds.
When retries run out the affected parts are reported as unavailable: the caller flags the quote,
and no inventory figure is ever guessed.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Iterable, Mapping

import httpx

from app.config import StockApiSettings

BATCH_LIMIT = 50


@dataclass(frozen=True)
class StockReading:
    part_number: str
    warehouses: Mapping[str, int]
    as_of: datetime

    @property
    def total(self) -> int:
        return sum(self.warehouses.values())


@dataclass
class StockLookup:
    readings: dict[str, StockReading] = field(default_factory=dict)
    not_found: set[str] = field(default_factory=set)
    unavailable: dict[str, str] = field(default_factory=dict)  # part -> why it could not be read


class _RetryableError(Exception):
    def __init__(self, reason: str, retry_after: float | None = None):
        super().__init__(reason)
        self.reason = reason
        self.retry_after = retry_after


class _FatalError(Exception):
    pass


def _retry_after(response: httpx.Response) -> float | None:
    try:
        body = response.json()
    except ValueError:
        body = None
    value = body.get("retry_after_seconds") if isinstance(body, dict) else None
    if value is None:
        value = response.headers.get("Retry-After")
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    return seconds if seconds >= 0 else None


def _parse_item(item: object) -> StockReading:
    if not isinstance(item, dict):
        raise ValueError("item is not an object")
    part = item.get("part_number")
    warehouses = item.get("warehouses")
    if not isinstance(part, str) or not part:
        raise ValueError("missing part_number")
    if not isinstance(warehouses, dict) or not all(
        isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and v >= 0
        for k, v in warehouses.items()
    ):
        raise ValueError(f"{part}: warehouses must map names to non-negative integers")
    as_of = datetime.fromisoformat(str(item.get("as_of")))
    if as_of.tzinfo is None:
        raise ValueError(f"{part}: as_of has no UTC offset")
    return StockReading(part_number=part, warehouses=dict(warehouses), as_of=as_of)


class StockClient:
    def __init__(
        self,
        settings: StockApiSettings,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._settings = settings
        self._sleep = sleep
        self._http = httpx.Client(
            base_url=settings.base_url, timeout=settings.timeout_seconds, transport=transport
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "StockClient":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _backoff(self, retry_number: int, retry_after: float | None) -> float:
        s = self._settings
        delay = s.backoff_base_seconds * (2 ** retry_number)
        if retry_after is not None:
            delay = max(delay, retry_after)
        return min(delay, s.backoff_max_seconds)

    def _request_once(self, parts: list[str]) -> dict:
        try:
            response = self._http.get("/v1/stock", params={"part_numbers": ",".join(parts)})
        except httpx.TimeoutException as exc:
            raise _RetryableError(f"timeout ({type(exc).__name__})") from exc
        except httpx.TransportError as exc:
            raise _RetryableError(f"connection error ({type(exc).__name__})") from exc
        if response.status_code == 503:
            raise _RetryableError("HTTP 503 service_unavailable", _retry_after(response))
        if response.status_code != 200:
            raise _FatalError(f"HTTP {response.status_code}")
        try:
            body = response.json()
        except ValueError as exc:
            raise _FatalError("response is not JSON") from exc
        if not isinstance(body, dict) or not isinstance(body.get("items"), list) \
                or not isinstance(body.get("not_found", []), list):
            raise _FatalError("unexpected response shape")
        return body

    def _fetch_chunk(self, parts: list[str], lookup: StockLookup) -> None:
        max_attempts = self._settings.max_retries + 1
        made = 0  # requests actually sent, so the reported count is never inferred from config
        while True:
            made += 1
            try:
                body = self._request_once(parts)
                break
            except _RetryableError as exc:
                if made >= max_attempts:
                    reason = f"{exc.reason}; gave up after {made} attempt(s)"
                    lookup.unavailable.update({p: reason for p in parts})
                    return
                self._sleep(self._backoff(made - 1, exc.retry_after))
            except _FatalError as exc:
                reason = f"{exc}; not retried (attempt {made} of {max_attempts})"
                lookup.unavailable.update({p: reason for p in parts})
                return

        requested = set(parts)
        for item in body["items"]:
            try:
                reading = _parse_item(item)
            except (ValueError, TypeError) as exc:
                part = item.get("part_number") if isinstance(item, dict) else None
                if isinstance(part, str) and part in requested:
                    lookup.unavailable[part] = f"unreadable stock record: {exc}"
                continue
            if reading.part_number in requested:
                lookup.readings[reading.part_number] = reading
        for part in body.get("not_found", []):
            if isinstance(part, str) and part in requested and part not in lookup.readings:
                lookup.not_found.add(part)
        for part in parts:  # anything the API silently left out
            if part not in lookup.readings and part not in lookup.not_found:
                lookup.unavailable.setdefault(part, "missing from stock API response")

    def get_stock(self, part_numbers: Iterable[str]) -> StockLookup:
        unique = list(dict.fromkeys(p for p in part_numbers if p))
        lookup = StockLookup()
        for start in range(0, len(unique), BATCH_LIMIT):
            self._fetch_chunk(unique[start:start + BATCH_LIMIT], lookup)
        return lookup
