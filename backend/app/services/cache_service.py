"""Cache-aside reads with per-process request coalescing."""

import asyncio
import random
from collections.abc import Awaitable, Callable
from typing import Any

from app.core.redis_client import CoordinationStore

_NULL_SENTINEL = {"__null_sentinel__": True}
_COUNTERS = ("hits", "null_hits", "misses", "singleflight_coalesced", "db_loads", "invalidations")


class SingleflightCache:
    def __init__(self, store: CoordinationStore) -> None:
        self.store = store
        self._inflight: dict[str, asyncio.Task[Any]] = {}
        self._writing: dict[str, asyncio.Task[Any]] = {}
        self._tasks: set[asyncio.Task[Any]] = set()
        self.reset_stats()

    def reset_stats(self) -> None:
        self._stats = dict.fromkeys(_COUNTERS, 0)

    def stats(self) -> dict[str, int | float]:
        hits = self._stats["hits"] + self._stats["null_hits"]
        requests = hits + self._stats["misses"] + self._stats["singleflight_coalesced"]
        return {**self._stats, "hit_rate_pct": round(100 * hits / requests, 2) if requests else 0.0}

    async def invalidate(self, key: str) -> None:
        self._inflight.pop(key, None)
        if writing := self._writing.get(key):
            await asyncio.gather(asyncio.shield(writing), return_exceptions=True)
        await self.store.cache_delete(key)
        self._stats["invalidations"] += 1

    async def invalidate_prefix(self, prefix: str) -> int:
        for key in list(self._inflight):
            if key.startswith(prefix):
                self._inflight.pop(key, None)
        writes = [asyncio.shield(task) for key, task in self._writing.items() if key.startswith(prefix)]
        await asyncio.gather(*writes, return_exceptions=True)
        deleted = await self.store.cache_delete_prefix(prefix)
        self._stats["invalidations"] += deleted
        return deleted

    async def shutdown(self) -> None:
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def get_or_load(
        self,
        key: str,
        loader: Callable[[], Awaitable[Any]],
        *,
        ttl_seconds: int,
        null_ttl_seconds: int,
        is_empty: Callable[[Any], bool] | None = None,
        jitter_ratio: float = 0.15,
        bypass_cache: bool = False,
        resolve_ttls: Callable[[], Awaitable[tuple[int, int]]] | None = None,
    ) -> tuple[Any, str]:
        if bypass_cache:
            self._stats["db_loads"] += 1
            return await loader(), "db_load"

        # Capture a flight before the cache read so a concurrent fill can finish
        # while this caller is waiting for Redis without starting a second load.
        flight = self._inflight.get(key)
        found, value = await self.store.cache_get(key)
        if found:
            if value == _NULL_SENTINEL:
                self._stats["null_hits"] += 1
                return None, "null_hit"
            self._stats["hits"] += 1
            return value, "cache_hit"
        flight = self._inflight.get(key) or flight
        if flight is not None:
            self._stats["singleflight_coalesced"] += 1
            return await asyncio.shield(flight), "singleflight_hit"

        self._stats["misses"] += 1
        self._stats["db_loads"] += 1

        async def fill() -> Any:
            owner = asyncio.current_task()
            assert owner is not None
            try:
                ttl, null_ttl = await resolve_ttls() if resolve_ttls else (ttl_seconds, null_ttl_seconds)
                result = await loader()
                if self._inflight.get(key) is owner:
                    self._writing[key] = owner
                    empty = is_empty(result) if is_empty else result is None
                    if empty:
                        await self.store.cache_set(key, _NULL_SENTINEL, ttl_seconds=null_ttl)
                    else:
                        jittered = max(1, int(ttl * random.uniform(1 - jitter_ratio, 1 + jitter_ratio)))
                        await self.store.cache_set(key, result, ttl_seconds=jittered)
                return result
            finally:
                if self._writing.get(key) is owner:
                    self._writing.pop(key, None)
                if self._inflight.get(key) is owner:
                    self._inflight.pop(key, None)

        def finished(task: asyncio.Task[Any]) -> None:
            self._tasks.discard(task)
            if not task.cancelled():
                task.exception()

        flight = asyncio.create_task(fill())
        self._inflight[key] = flight
        self._tasks.add(flight)
        flight.add_done_callback(finished)
        return await asyncio.shield(flight), "db_load"
