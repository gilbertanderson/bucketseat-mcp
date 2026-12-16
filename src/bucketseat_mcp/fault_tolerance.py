"""Fault-tolerance primitives: TTL cache, per-provider circuit breaker, and async retry with backoff."""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Generic, Literal, TypeVar

T = TypeVar("T")


class TtlCache(Generic[T]):
    """Bounded in-memory TTL cache for seat maps (90s default) and showtime lookups."""

    def __init__(self, max_entries: int = 256) -> None:
        self._max_entries = max_entries
        self._store: dict[str, tuple[float, T]] = {}

    def get(self, key: str) -> T | None:
        item = self._store.get(key)
        if item is None:
            return None
        expires_at, value = item
        if time.monotonic() >= expires_at:
            self._store.pop(key, None)
            return None
        return value

    def set(self, key: str, value: T, ttl_seconds: float = 90.0) -> None:
        if len(self._store) >= self._max_entries and key not in self._store:
            # Evict oldest entry
            oldest_key = next(iter(self._store))
            self._store.pop(oldest_key, None)
        self._store[key] = (time.monotonic() + ttl_seconds, value)

    def clear(self) -> None:
        self._store.clear()


@dataclass
class _BreakerEntry:
    failures: int = 0
    opened_at: float | None = None
    last_error: str | None = None


class CircuitOpenError(RuntimeError):
    """Raised when a provider circuit breaker is open."""


class ProviderCircuitBreaker:
    """Three-state (closed / open / half_open) circuit breaker per ticketing provider."""

    def __init__(self, failure_threshold: int = 3, cooldown_seconds: float = 60.0) -> None:
        self._failure_threshold = failure_threshold
        self._cooldown_seconds = cooldown_seconds
        self._entries: dict[str, _BreakerEntry] = {}

    def state(self, provider: str) -> Literal["closed", "open", "half_open"]:
        entry = self._entries.get(provider)
        if entry is None or entry.opened_at is None:
            return "closed"
        elapsed = time.monotonic() - entry.opened_at
        if elapsed >= self._cooldown_seconds:
            return "half_open"
        return "open"

    def is_open(self, provider: str) -> bool:
        return self.state(provider) == "open"

    def record_success(self, provider: str) -> None:
        self._entries[provider] = _BreakerEntry(failures=0, opened_at=None, last_error=None)

    def record_failure(self, provider: str, error: str) -> None:
        entry = self._entries.setdefault(provider, _BreakerEntry())
        entry.failures += 1
        entry.last_error = error
        if entry.failures >= self._failure_threshold:
            entry.opened_at = time.monotonic()

    def reset(self, provider: str | None = None) -> None:
        if provider is None:
            self._entries.clear()
        else:
            self._entries.pop(provider, None)

    def info(self, provider: str) -> tuple[Literal["closed", "open", "half_open"], int, str | None]:
        entry = self._entries.get(provider)
        return (
            self.state(provider),
            entry.failures if entry else 0,
            entry.last_error if entry else None,
        )


async def retry_async(
    fn: Callable[[], Awaitable[T]],
    *,
    attempts: int = 3,
    base_delay_seconds: float = 0.25,
    max_delay_seconds: float = 2.0,
    retry_on: tuple[type[BaseException], ...] = (Exception,),
) -> T:
    """Execute an async operation with exponential backoff + jitter."""
    last_exc: BaseException | None = None
    for attempt in range(1, max(1, attempts) + 1):
        try:
            return await fn()
        except retry_on as exc:
            last_exc = exc
            if attempt >= attempts:
                raise
            delay = min(max_delay_seconds, base_delay_seconds * (2 ** (attempt - 1)))
            jitter = random.uniform(0.0, delay * 0.25)
            await asyncio.sleep(delay + jitter)
    assert last_exc is not None
    raise last_exc
