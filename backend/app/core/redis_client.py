"""Redis coordination client for distributed locks (SETNX+TTL + Lua release), idempotency, and pub/sub events.

Uses process-local coordination when Redis is unconfigured. Distributed locks and replay require
Redis when configured.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.config import settings

logger = logging.getLogger(__name__)

# Atomic compare-and-delete Lua script: guarantees a caller never deletes another caller's lock after TTL expiry.
_UNLOCK_LUA_SCRIPT = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
else
    return 0
end
"""


_RENEW_LUA_SCRIPT = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("expire", KEYS[1], ARGV[2])
end
return 0
"""

_CACHE_SET_IF_COUNTER_LUA_SCRIPT = """
if (redis.call("get", KEYS[1]) or "0") == ARGV[1] then
    return redis.call("set", KEYS[2], ARGV[2], "EX", ARGV[3])
end
"""


class CoordinationUnavailableError(RuntimeError):
    """Configured Redis could not provide the requested coordination."""


class _InMemoryStore:
    """Process-local fallback mirroring Redis SETNX+TTL, Lua compare-delete, idempotency, and pub/sub."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._locks: dict[str, tuple[str, float]] = {}
        self._idempotency: dict[str, tuple[dict[str, Any], float]] = {}
        self._subscribers: dict[str, set[asyncio.Queue[dict[str, Any]]]] = {}
        self._streams: dict[str, tuple[list[dict[str, Any]], float]] = {}
        self._stream_meta: dict[str, tuple[dict[str, Any], float]] = {}
        self._cache: dict[str, tuple[str, float]] = {}
        self._counters: dict[str, int] = {}
        self._next_cache_sweep = 0.0

    async def get_counter(self, key: str) -> int:
        return self._counters.get(key, 0)

    async def cache_delete_and_increment(self, key: str, counter_key: str) -> None:
        async with self._lock:
            await self.cache_delete(key)
            self._counters[counter_key] = self._counters.get(counter_key, 0) + 1

    async def cache_set_if_counter(
        self, key: str, value: Any, *, counter_key: str, expected: int, ttl_seconds: int,
    ) -> None:
        async with self._lock:
            if await self.get_counter(counter_key) == expected:
                await self.cache_set(key, value, ttl_seconds=ttl_seconds)

    async def cache_get(self, key: str) -> tuple[bool, Any]:
        item = self._cache.get(key)
        if item is None:
            return False, None
        raw, expires_at = item
        if expires_at <= time.monotonic():
            self._cache.pop(key, None)
            return False, None
        return True, json.loads(raw)

    async def cache_set(self, key: str, value: Any, *, ttl_seconds: int) -> None:
        now = time.monotonic()
        if now >= self._next_cache_sweep:
            for expired in [k for k, (_, expiry) in self._cache.items() if expiry <= now]:
                self._cache.pop(expired, None)
            self._next_cache_sweep = now + 30
        self._cache[key] = (json.dumps(value, ensure_ascii=False), now + max(1, ttl_seconds))

    async def cache_delete(self, key: str) -> None:
        self._cache.pop(key, None)

    async def cache_delete_prefix(self, prefix: str) -> int:
        keys = [key for key in self._cache if key.startswith(prefix)]
        now = time.monotonic()
        deleted = 0
        for key in keys:
            _, expires_at = self._cache.pop(key)
            deleted += expires_at > now
        return deleted

    def _purge_expired(self) -> None:
        now = time.monotonic()
        for key in [k for k, (_, exp) in self._locks.items() if exp <= now]:
            self._locks.pop(key, None)
        for key in [k for k, (_, exp) in self._idempotency.items() if exp <= now]:
            self._idempotency.pop(key, None)
        for key in [k for k, (_, exp) in self._streams.items() if exp <= now]:
            self._streams.pop(key, None)
        for key in [k for k, (_, exp) in self._stream_meta.items() if exp <= now]:
            self._stream_meta.pop(key, None)

    async def acquire_lock(self, key: str, ttl_seconds: int) -> str | None:
        async with self._lock:
            self._purge_expired()
            if key in self._locks:
                return None
            token = uuid4().hex
            self._locks[key] = (token, time.monotonic() + max(1, ttl_seconds))
            return token

    async def release_lock(self, key: str, token: str) -> bool:
        async with self._lock:
            self._purge_expired()
            current = self._locks.get(key)
            if current and current[0] == token:
                self._locks.pop(key, None)
                return True
            return False

    async def renew_lock(self, key: str, token: str, ttl_seconds: int) -> bool:
        async with self._lock:
            self._purge_expired()
            current = self._locks.get(key)
            if current is None or current[0] != token:
                return False
            self._locks[key] = (token, time.monotonic() + ttl_seconds)
            return True

    async def get_idempotency(self, key: str) -> dict[str, Any] | None:
        async with self._lock:
            self._purge_expired()
            item = self._idempotency.get(key)
            return dict(item[0]) if item else None

    async def set_idempotency(self, key: str, payload: dict[str, Any], ttl_seconds: int) -> None:
        async with self._lock:
            self._purge_expired()
            self._idempotency[key] = (dict(payload), time.monotonic() + max(1, ttl_seconds))

    async def publish_event(self, channel: str, payload: dict[str, Any]) -> None:
        queues = list(self._subscribers.get(channel, ()))
        for queue in queues:
            queue.put_nowait(dict(payload))

    @asynccontextmanager
    async def subscribe_events(self, channel: str) -> AsyncIterator[AsyncIterator[dict[str, Any]]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._subscribers.setdefault(channel, set()).add(queue)

        async def iterator() -> AsyncIterator[dict[str, Any]]:
            while True:
                item = await queue.get()
                yield item

        try:
            yield iterator()
        finally:
            subs = self._subscribers.get(channel)
            if subs is not None:
                subs.discard(queue)
                if not subs:
                    self._subscribers.pop(channel, None)

    async def append_stream_event(self, stream_key: str, payload: dict[str, Any], ttl_seconds: int) -> int:
        async with self._lock:
            self._purge_expired()
            entries, _ = self._streams.get(stream_key, ([], 0.0))
            event_id = len(entries) + 1
            entries.append({"id": event_id, **payload})
            self._streams[stream_key] = (entries, time.monotonic() + max(1, ttl_seconds))
            return event_id

    async def read_stream_events(self, stream_key: str, after_id: int = 0) -> list[dict[str, Any]]:
        async with self._lock:
            self._purge_expired()
            entries, _ = self._streams.get(stream_key, ([], 0.0))
            start = max(0, after_id)
            return [dict(item) for item in entries[start:]]

    async def set_stream_meta(self, meta_key: str, payload: dict[str, Any], ttl_seconds: int) -> None:
        async with self._lock:
            self._purge_expired()
            self._stream_meta[meta_key] = (dict(payload), time.monotonic() + max(1, ttl_seconds))

    async def get_stream_meta(self, meta_key: str) -> dict[str, Any] | None:
        async with self._lock:
            self._purge_expired()
            item = self._stream_meta.get(meta_key)
            return dict(item[0]) if item else None


class CoordinationStore:
    """Unified async coordination facade backed by Redis with process-local support for offline use."""

    def __init__(self, redis_url: str | None = None) -> None:
        self.redis_url = redis_url if redis_url is not None else settings.redis_url
        self._redis: Redis | None = None
        self._memory = _InMemoryStore()
        self._backend_kind: str = "memory"

    @property
    def backend_kind(self) -> str:
        return self._backend_kind

    async def get_counter(self, key: str) -> int | None:
        try:
            if self._redis is not None:
                return int(await self._redis.get(key) or 0)
            if not self.redis_url:
                return await self._memory.get_counter(key)
        except (RedisError, ValueError) as exc:
            logger.warning("Cache counter read failed (%s)", type(exc).__name__)
        return None

    async def cache_delete_and_increment(self, key: str, counter_key: str) -> None:
        try:
            if self._redis is not None:
                async with self._redis.pipeline(transaction=True) as transaction:
                    transaction.delete(key)
                    transaction.incr(counter_key)
                    await transaction.execute()
            elif not self.redis_url:
                await self._memory.cache_delete_and_increment(key, counter_key)
        except RedisError as exc:
            logger.warning("Cache invalidation failed (%s)", type(exc).__name__)

    async def cache_set_if_counter(
        self, key: str, value: Any, *, counter_key: str, expected: int, ttl_seconds: int,
    ) -> None:
        try:
            if self._redis is not None:
                await self._redis.eval(
                    _CACHE_SET_IF_COUNTER_LUA_SCRIPT, 2, counter_key, key,
                    expected, json.dumps(value, ensure_ascii=False), max(1, ttl_seconds),
                )
            elif not self.redis_url:
                await self._memory.cache_set_if_counter(
                    key, value, counter_key=counter_key, expected=expected, ttl_seconds=ttl_seconds,
                )
        except (RedisError, TypeError, ValueError) as exc:
            logger.warning("Versioned cache write failed (%s)", type(exc).__name__)

    async def cache_get(self, key: str) -> tuple[bool, Any]:
        try:
            if self._redis is not None:
                raw = await self._redis.get(key)
                return (True, json.loads(raw)) if raw is not None else (False, None)
            if not self.redis_url:
                return await self._memory.cache_get(key)
        except (RedisError, ValueError) as exc:
            logger.warning("Cache read failed (%s)", type(exc).__name__)
        return False, None

    async def cache_set(self, key: str, value: Any, *, ttl_seconds: int) -> None:
        try:
            if self._redis is not None:
                await self._redis.set(key, json.dumps(value, ensure_ascii=False), ex=max(1, ttl_seconds))
            elif not self.redis_url:
                await self._memory.cache_set(key, value, ttl_seconds=ttl_seconds)
        except (RedisError, TypeError, ValueError) as exc:
            logger.warning("Cache write failed (%s)", type(exc).__name__)

    async def cache_delete(self, key: str) -> None:
        try:
            if self._redis is not None:
                await self._redis.delete(key)
            elif not self.redis_url:
                await self._memory.cache_delete(key)
        except RedisError as exc:
            logger.warning("Cache delete failed (%s)", type(exc).__name__)

    async def cache_delete_prefix(self, prefix: str) -> int:
        if self._redis is None:
            return 0 if self.redis_url else await self._memory.cache_delete_prefix(prefix)
        pattern = re.sub(r"([*?\[\]\\])", r"\\\1", prefix) + "*"
        cursor, deleted = 0, 0
        try:
            while True:
                cursor, keys = await self._redis.scan(cursor=cursor, match=pattern, count=200)
                if keys:
                    deleted += await self._redis.delete(*keys)
                if not cursor:
                    break
        except RedisError as exc:
            logger.warning("Cache prefix delete failed (%s)", type(exc).__name__)
        return deleted

    async def startup(self) -> str:
        if not self.redis_url:
            self._redis = None
            self._backend_kind = "memory"
            return self._backend_kind
        client = Redis.from_url(
            self.redis_url,
            encoding="utf-8",
            decode_responses=True,
            socket_connect_timeout=2.0,
            socket_timeout=5.0,
        )
        self._redis = client
        try:
            await client.ping()
            self._backend_kind = "redis"
        except RedisError:
            self._backend_kind = "unavailable"
        return self._backend_kind

    async def shutdown(self) -> None:
        if self._redis is not None:
            await self._redis.aclose()
            self._redis = None
        self._backend_kind = "memory"

    async def acquire_lock(
        self, key: str, *, ttl_seconds: int | None = None, fail_closed: bool = True,
    ) -> str | None:
        ttl = ttl_seconds or settings.approval_lock_ttl_seconds
        if self._redis is not None:
            token = uuid4().hex
            try:
                ok = await self._redis.set(key, token, nx=True, ex=max(1, ttl))
                return token if ok else None
            except RedisError as exc:
                if self.redis_url and fail_closed:
                    raise CoordinationUnavailableError("Redis lock service is unavailable") from exc
        if self.redis_url and fail_closed:
            raise CoordinationUnavailableError("Redis lock service is unavailable")
        return await self._memory.acquire_lock(key, ttl)

    async def release_lock(self, key: str, token: str) -> bool:
        if self._redis is not None:
            try:
                deleted = await self._redis.eval(_UNLOCK_LUA_SCRIPT, 1, key, token)
                return bool(deleted)
            except RedisError:
                pass
        return await self._memory.release_lock(key, token)

    @asynccontextmanager
    async def distributed_lock(self, key: str, *, ttl_seconds: int | None = None) -> AsyncIterator[str | None]:
        token = await self.acquire_lock(key, ttl_seconds=ttl_seconds)
        try:
            yield token
        finally:
            if token is not None:
                await self.release_lock(key, token)

    @asynccontextmanager
    async def worker_lease(self, key: str, *, ttl_seconds: int = 120) -> AsyncIterator[str | None]:
        async with self.distributed_lock(key, ttl_seconds=ttl_seconds) as token:
            if token is None:
                yield None
                return

            owner = asyncio.current_task()

            async def renew() -> None:
                while True:
                    await asyncio.sleep(ttl_seconds / 3)
                    try:
                        if self._redis is None:
                            extended = await self._memory.renew_lock(key, token, ttl_seconds)
                        else:
                            extended = await self._redis.eval(_RENEW_LUA_SCRIPT, 1, key, token, ttl_seconds)
                    except RedisError:
                        extended = False
                    if not extended:
                        if owner is not None:
                            owner.cancel()
                        return

            renewal = asyncio.create_task(renew())
            try:
                yield token
            finally:
                renewal.cancel()
                await asyncio.gather(renewal, return_exceptions=True)

    async def get_idempotency(self, key: str) -> dict[str, Any] | None:
        if self._redis is not None:
            try:
                raw = await self._redis.get(key)
                if raw:
                    return json.loads(raw)
                return None
            except (RedisError, json.JSONDecodeError):
                pass
        return await self._memory.get_idempotency(key)

    async def set_idempotency(
        self,
        key: str,
        payload: dict[str, Any],
        *,
        ttl_seconds: int | None = None,
    ) -> None:
        ttl = ttl_seconds or settings.approval_idempotency_ttl_seconds
        if self._redis is not None:
            try:
                await self._redis.set(key, json.dumps(payload, ensure_ascii=False, default=str), ex=max(1, ttl))
                return
            except RedisError:
                pass
        await self._memory.set_idempotency(key, payload, ttl)

    async def publish_event(self, channel: str, payload: dict[str, Any]) -> None:
        if self._redis is not None:
            try:
                await self._redis.publish(channel, json.dumps(payload, ensure_ascii=False, default=str))
                return
            except RedisError:
                pass
        await self._memory.publish_event(channel, payload)

    @asynccontextmanager
    async def subscribe_events(
        self, channel: str, *, require_redis: bool = False,
    ) -> AsyncIterator[AsyncIterator[dict[str, Any]]]:
        if self._redis is not None:
            async with self._redis.pubsub() as pubsub:
                try:
                    await pubsub.subscribe(channel)
                    # Wait for Redis to acknowledge SUBSCRIBE before the caller takes a snapshot.
                    ack = await pubsub.get_message(timeout=5.0)
                    if ack is None or ack.get("type") != "subscribe":
                        raise RedisError("Redis did not acknowledge subscription")
                except RedisError:
                    if require_redis:
                        raise
                else:
                    async def redis_iterator() -> AsyncIterator[dict[str, Any]]:
                        while True:
                            try:
                                async for message in pubsub.listen():
                                    if message.get("type") != "message":
                                        continue
                                    data = message.get("data")
                                    if isinstance(data, str):
                                        try:
                                            yield json.loads(data)
                                        except json.JSONDecodeError:
                                            continue
                                return
                            except RedisError:
                                if require_redis:
                                    raise
                                # SSE heartbeats still check durable state while Redis reconnects.
                                await asyncio.sleep(1)

                    yield redis_iterator()
                    return
        if require_redis:
            raise CoordinationUnavailableError("Redis subscriptions are unavailable")
        async with self._memory.subscribe_events(channel) as iterator:
            yield iterator

    async def append_stream_event(
        self,
        stream_key: str,
        payload: dict[str, Any],
        *,
        ttl_seconds: int = 300,
    ) -> int:
        if self._redis is not None:
            try:
                raw = json.dumps(payload, ensure_ascii=False, default=str)
                async with self._redis.pipeline(transaction=True) as transaction:
                    transaction.rpush(stream_key, raw)
                    transaction.expire(stream_key, max(1, ttl_seconds))
                    event_id, _ = await transaction.execute()
                return int(event_id)
            except RedisError as exc:
                raise CoordinationUnavailableError("Redis stream replay is unavailable") from exc
        if self.redis_url:
            raise CoordinationUnavailableError("Redis stream replay is unavailable")
        return await self._memory.append_stream_event(stream_key, payload, ttl_seconds)

    async def read_stream_events(self, stream_key: str, *, after_id: int = 0) -> list[dict[str, Any]]:
        if self._redis is not None:
            try:
                start = max(0, after_id)
                rows = await self._redis.lrange(stream_key, start, -1)
                parsed: list[dict[str, Any]] = []
                for idx, raw in enumerate(rows, start=start + 1):
                    try:
                        item = json.loads(raw)
                        if isinstance(item, dict):
                            parsed.append({"id": idx, **item})
                    except json.JSONDecodeError:
                        continue
                return parsed
            except RedisError as exc:
                raise CoordinationUnavailableError("Redis stream replay is unavailable") from exc
        if self.redis_url:
            raise CoordinationUnavailableError("Redis stream replay is unavailable")
        return await self._memory.read_stream_events(stream_key, after_id)

    async def set_stream_meta(
        self,
        meta_key: str,
        payload: dict[str, Any],
        *,
        ttl_seconds: int = 300,
        require_redis: bool = False,
    ) -> None:
        if self._redis is not None:
            try:
                await self._redis.set(meta_key, json.dumps(payload, ensure_ascii=False, default=str), ex=max(1, ttl_seconds))
                return
            except RedisError as exc:
                if require_redis:
                    raise CoordinationUnavailableError("Redis stream metadata is unavailable") from exc
        if self.redis_url and require_redis:
            raise CoordinationUnavailableError("Redis stream metadata is unavailable")
        await self._memory.set_stream_meta(meta_key, payload, ttl_seconds)

    async def get_stream_meta(self, meta_key: str, *, require_redis: bool = False) -> dict[str, Any] | None:
        if self._redis is not None:
            try:
                raw = await self._redis.get(meta_key)
                return json.loads(raw) if raw else None
            except (RedisError, json.JSONDecodeError) as exc:
                if require_redis:
                    raise CoordinationUnavailableError("Redis stream metadata is unavailable") from exc
        if self.redis_url and require_redis:
            raise CoordinationUnavailableError("Redis stream metadata is unavailable")
        return await self._memory.get_stream_meta(meta_key)
