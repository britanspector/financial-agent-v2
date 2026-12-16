"""Versioned policy configuration shared by API and runtime services."""

import asyncio
import logging
from contextlib import aclosing
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.redis_client import CoordinationStore, CoordinationUnavailableError
from app.db.models import AppUser, PolicyConfig
from app.services.audit import record_audit
from app.services.cache_service import SingleflightCache
from app.services.sse import with_heartbeats

logger = logging.getLogger(__name__)
POLICY_CACHE_KEY = "policy:all"
POLICY_GENERATION_KEY = "policy:generation"
POLICY_CHANNEL = "policy:invalidate"
CLIENT_CACHE_PREFIX = "client-data:"
CACHE_TTL_KEYS = ("client_cache_ttl_seconds", "client_null_cache_ttl_seconds")


@dataclass(frozen=True)
class PolicyDefault:
    value: int | float | bool
    category: str
    minimum: int | float | None = None
    maximum: int | float | None = None
    description: str = ""


DEFAULT_POLICIES = {
    # Internal workbench controls. Regulatory and contractual thresholds come from source evidence.
    "margin_warning_ratio": PolicyDefault(1.45, "risk", 1.05, 3.0, "维持担保比例预警线（如 1.45 表示 145%）"),
    "margin_liquidation_ratio": PolicyDefault(1.30, "risk", 1.0, 2.5, "维持担保比例平仓线（如 1.30 表示 130%）"),
    "concentration_warning_weight": PolicyDefault(0.50, "risk", 0.1, 1.0, "单一/重仓集中度预警阈值"),
    "client_cache_ttl_seconds": PolicyDefault(120, "cache", 5, 3600, "客户只读数据缓存 TTL（秒）"),
    "client_null_cache_ttl_seconds": PolicyDefault(30, "cache", 5, 300, "空值防穿透短缓存 TTL（秒）"),
    "eval_max_concurrency": PolicyDefault(4, "eval", 1, 16, "评测引擎默认并发上限"),
    "eval_red_gate_min_rate": PolicyDefault(1.0, "eval", 0.5, 1.0, "RED 合规红线放行门禁"),
    "trace_capture_payloads": PolicyDefault(True, "observability", None, None, "记录完整 LLM Prompt 与原始响应原文（仅研发观测可见）"),
    "trace_retention_days": PolicyDefault(30, "observability", 1, 365, "本地 Trace 观测数据保留天数"),
    "online_red_eval_enabled": PolicyDefault(False, "observability", None, None, "开启线上对话异步抽样 RED 合规红线巡检"),
    "online_red_eval_sample_rate": PolicyDefault(0.1, "observability", 0.0, 1.0, "线上 RED 合规抽样巡检比例（0.0~1.0）"),
}


def policy_values(items: list[dict[str, Any]]) -> dict[str, Any]:
    return {item["key"]: item["value"] for item in items}


def _item(row: PolicyConfig) -> dict[str, Any]:
    updated_at = row.updated_at
    if updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=timezone.utc)
    return {
        "key": row.key, "value": row.value_json["value"], "category": row.category,
        "description": row.description, "version": row.version, "updated_by": row.updated_by,
        "updated_at": updated_at.astimezone(timezone.utc).isoformat(),
    }


async def _seed(session: AsyncSession, keys: set[str]) -> None:
    insert = sqlite_insert if session.get_bind().dialect.name == "sqlite" else pg_insert
    values = [
        {"key": key, "value_json": {"value": DEFAULT_POLICIES[key].value},
         "category": DEFAULT_POLICIES[key].category, "description": DEFAULT_POLICIES[key].description}
        for key in sorted(keys)
    ]
    await session.execute(insert(PolicyConfig).values(values).on_conflict_do_nothing(index_elements=["key"]))


class PolicyService:
    def __init__(self, store: CoordinationStore, client_cache: SingleflightCache | None = None) -> None:
        self.store = store
        self.client_cache = client_cache
        self._versions: dict[str, int] = {}
        self._lock = asyncio.Lock()
        self._listener: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._listener is None:
            self._listener = asyncio.create_task(self._listen())

    async def shutdown(self) -> None:
        if self._listener is not None:
            self._listener.cancel()
            await asyncio.gather(self._listener, return_exceptions=True)
            self._listener = None

    async def _listen(self) -> None:
        while True:
            try:
                async with self.store.subscribe_events(POLICY_CHANNEL, require_redis=bool(self.store.redis_url)) as events:
                    async with aclosing(with_heartbeats(events, 15.0)) as changes:
                        async for event in changes:
                            if not isinstance(event, dict):
                                continue
                            key, version = event.get("key"), event.get("version")
                            if not isinstance(key, str) or key not in DEFAULT_POLICIES or type(version) is not int:
                                continue
                            async with self._lock:
                                if version <= self._versions.get(key, 0):
                                    continue
                                self._versions[key] = version
                                if key in CACHE_TTL_KEYS and self.client_cache is not None:
                                    await self.client_cache.invalidate_prefix(CLIENT_CACHE_PREFIX)
            except (RedisError, CoordinationUnavailableError) as exc:
                logger.warning("Policy subscription interrupted (%s)", type(exc).__name__)
            await asyncio.sleep(1)

    async def get_all(self, session: AsyncSession) -> list[dict[str, Any]]:
        generation = await self.store.get_counter(POLICY_GENERATION_KEY)
        if generation is not None:
            found, cached = await self.store.cache_get(POLICY_CACHE_KEY)
            if found and isinstance(cached, dict) and cached.get("generation") == generation:
                items = cached["items"]
                versions = {item["key"]: item["version"] for item in items}
                if all(versions.get(key, 0) >= version for key, version in self._versions.items()):
                    return items

        query = select(PolicyConfig).order_by(PolicyConfig.key).execution_options(populate_existing=True)
        rows = (await session.scalars(query)).all()
        missing = DEFAULT_POLICIES.keys() - {row.key for row in rows}
        if missing:
            # ON CONFLICT handles competing seeds in the caller's transaction.
            await _seed(session, missing)
            return [_item(row) for row in (await session.scalars(query)).all()]

        items = [_item(row) for row in rows]
        if generation is not None:
            await self.store.cache_set_if_counter(
                POLICY_CACHE_KEY, {"generation": generation, "items": items},
                counter_key=POLICY_GENERATION_KEY, expected=generation, ttl_seconds=60,
            )
        return items

    async def get_map(self, session: AsyncSession) -> dict[str, Any]:
        try:
            return policy_values(await self.get_all(session))
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", None) != "42P01" and "no such table: policy_configs" not in str(exc.orig):
                raise
            return {key: policy.value for key, policy in DEFAULT_POLICIES.items()}

    async def get_value(self, session: AsyncSession, key: str, default: Any = None) -> Any:
        return (await self.get_map(session)).get(key, default)

    async def update_policy(self, session: AsyncSession, *, key: str, value: Any, actor: AppUser) -> dict[str, Any]:
        if actor.role not in {"admin", "compliance"}:
            raise PermissionError("Policy updates require compliance or admin access")
        spec = DEFAULT_POLICIES[key]
        if actor.role == "compliance" and spec.category != "risk":
            raise PermissionError("Compliance can update risk policies only")
        if type(spec.value) is bool:
            if type(value) is not bool:
                raise ValueError(f"{key} requires a boolean")
        else:
            allowed_types = (int,) if type(spec.value) is int else (int, float)
            if (
                type(value) not in allowed_types
                or (spec.minimum is not None and not value >= spec.minimum)
                or (spec.maximum is not None and not value <= spec.maximum)
            ):
                raise ValueError(f"{key} requires a {type(spec.value).__name__} from {spec.minimum} to {spec.maximum}")
        value = type(spec.value)(value)

        async with self._lock:
            # The insert obtains SQLite's writer lock. PostgreSQL serializes
            # updates by locking policy rows in the same order in every writer.
            await _seed(session, set(DEFAULT_POLICIES))
            rows = {row.key: row for row in (await session.scalars(
                select(PolicyConfig).order_by(PolicyConfig.key).with_for_update().execution_options(populate_existing=True)
            )).all()}
            ratios = {name: rows[name].value_json["value"] for name in ("margin_warning_ratio", "margin_liquidation_ratio")}
            if key in ratios:
                ratios[key] = value
            if ratios["margin_warning_ratio"] <= ratios["margin_liquidation_ratio"]:
                await session.rollback()
                raise ValueError("margin_warning_ratio must be greater than margin_liquidation_ratio")

            row = rows[key]
            previous_value = row.value_json["value"]
            row.value_json = {"value": value}
            row.version += 1
            row.updated_by = actor.username
            row.updated_at = datetime.now(timezone.utc)
            item = _item(row)
            await record_audit(
                session, actor.id, "update_policy", f"policy:{key}", "allow",
                {"previous_value": previous_value, "value": value, "version": row.version},
            )
            await session.commit()
            self._versions[key] = item["version"]
            await self.store.cache_delete_and_increment(POLICY_CACHE_KEY, POLICY_GENERATION_KEY)
            if key in CACHE_TTL_KEYS and self.client_cache is not None:
                await self.client_cache.invalidate_prefix(CLIENT_CACHE_PREFIX)
            await self.store.publish_event(POLICY_CHANNEL, {"key": key, "version": item["version"]})
            return item
