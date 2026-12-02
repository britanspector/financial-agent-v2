"""Redis coordination client for distributed locks (SETNX+TTL + Lua release), idempotency, and pub/sub events.

Gracefully degrades to an equivalent in-process async store when Redis is unconfigured or unavailable
(for example during offline unit tests), while using real Redis in Docker/local/production runtimes.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.config import settings

# Atomic compare-and-delete Lua script: guarantees a caller never deletes another caller's lock after TTL expiry.
_UNLOCK_LUA_SCRIPT = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
else
    return 0
end
"""


class _InMemoryStore:
    """Process-local fallback mirroring Redis SETNX+TTL, Lua compare-delete, idempotency, and pub/sub."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._locks: dict[str, tuple[str, float]] = {}
        self._idempotency: dict[str, tuple[dict[str, Any], float]] = {}
        self._subscribers: dict[str, set[asyncio.Queue[dict[str, Any]]]] = {}

    def _purge_expired(self) -> None:
        now = time.monotonic()
        for key in [k for k, (_, exp) in self._locks.items() if exp <= now]:
            self._locks.pop(key, None)
        for key in [k for k, (_, exp) in self._idempotency.items() if exp <= now]:
            self._idempotency.pop(key, None)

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


class CoordinationStore:
    """Unified async coordination facade backed by Redis with automatic in-memory fallback."""

    def __init__(self, redis_url: str | None = None) -> None:
        self.redis_url = redis_url if redis_url is not None else settings.redis_url
        self._redis: Redis | None = None
        self._memory = _InMemoryStore()
        self._backend_kind: str = "memory"

    @property
    def backend_kind(self) -> str:
        return self._backend_kind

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
        try:
            await client.ping()
            self._redis = client
            self._backend_kind = "redis"
        except Exception:
            await client.aclose()
            self._redis = None
            self._backend_kind = "memory"
        return self._backend_kind

    async def shutdown(self) -> None:
        if self._redis is not None:
            await self._redis.aclose()
            self._redis = None
        self._backend_kind = "memory"

    async def acquire_lock(self, key: str, *, ttl_seconds: int | None = None) -> str | None:
        ttl = ttl_seconds or settings.approval_lock_ttl_seconds
        if self._redis is not None:
            token = uuid4().hex
            try:
                ok = await self._redis.set(key, token, nx=True, ex=max(1, ttl))
                return token if ok else None
            except RedisError:
                pass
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
    async def subscribe_events(self, channel: str) -> AsyncIterator[AsyncIterator[dict[str, Any]]]:
        if self._redis is not None:
            pubsub = self._redis.pubsub()
            try:
                await pubsub.subscribe(channel)

                async def redis_iterator() -> AsyncIterator[dict[str, Any]]:
                    async for message in pubsub.listen():
                        if message.get("type") != "message":
                            continue
                        data = message.get("data")
                        if isinstance(data, str):
                            try:
                                yield json.loads(data)
                            except json.JSONDecodeError:
                                continue

                yield redis_iterator()
                return
            except RedisError:
                pass
            finally:
                try:
                    await pubsub.unsubscribe(channel)
                    await pubsub.aclose()
                except Exception:
                    pass
        async with self._memory.subscribe_events(channel) as iterator:
            yield iterator
