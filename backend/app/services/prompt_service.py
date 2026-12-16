"""Versioned prompt persistence and hot reload across workers."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from typing import Any

from redis.exceptions import RedisError
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.graph import (
    ADVICE_INTENT_SYSTEM_PROMPT, PLANNER_SYSTEM_PROMPT, REQUEST_SCOPE_SYSTEM_PROMPT, WRITER_SYSTEM_PROMPT,
)
from app.agent.rag_subgraph import RAG_GRADE_SYSTEM_PROMPT
from app.core.redis_client import CoordinationStore, CoordinationUnavailableError
from app.db.models import AppUser, PromptTemplate
from app.db.session import AsyncSessionLocal
from app.services.audit import record_audit
from app.services.sse import with_heartbeats

logger = logging.getLogger(__name__)
PROMPT_CACHE_KEY = "prompt:production"
PROMPT_GENERATION_KEY = "prompt:generation"
PROMPT_CHANNEL = "prompt:invalidate"
PROMPT_NAME_PATTERN = r"[A-Za-z0-9_-]{1,100}"
PROMPT_LABELS = {"production", "staging", "draft", "archived"}
DEFAULT_PROMPTS = {
    "planner": PLANNER_SYSTEM_PROMPT,
    "writer": WRITER_SYSTEM_PROMPT,
    "request_scope": REQUEST_SCOPE_SYSTEM_PROMPT,
    "advice_intent": ADVICE_INTENT_SYSTEM_PROMPT,
    "rag_grade": RAG_GRADE_SYSTEM_PROMPT,
}


@dataclass(frozen=True)
class ResolvedPrompt:
    name: str
    version: int
    label: str
    content: str
    sha256: str
    model_config: dict[str, Any]


def _sha256(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _resolved(row: PromptTemplate) -> ResolvedPrompt:
    return ResolvedPrompt(row.name, row.version, row.label, row.content, row.sha256, row.model_config_json)


class PromptService:
    def __init__(self, store: CoordinationStore) -> None:
        self.store = store
        self._listener: asyncio.Task[None] | None = None
        self._cache: dict[str, ResolvedPrompt] = {}
        self._generation: int | None = None
        self._expires_at = 0.0
        self._epoch = 0
        self._snapshot: ContextVar[dict[str, ResolvedPrompt] | None] = ContextVar("production_prompts", default=None)

    def start(self) -> None:
        if self._listener is None:
            self._listener = asyncio.create_task(self._listen())

    async def shutdown(self) -> None:
        if self._listener is not None:
            self._listener.cancel()
            await asyncio.gather(self._listener, return_exceptions=True)
            self._listener = None
        self._clear_local()

    def _clear_local(self) -> None:
        self._epoch += 1
        self._generation = None
        self._cache = {}

    async def _listen(self) -> None:
        while True:
            try:
                async with self.store.subscribe_events(PROMPT_CHANNEL, require_redis=bool(self.store.redis_url)) as events:
                    async with aclosing(with_heartbeats(events, 15.0)) as changes:
                        async for event in changes:
                            if isinstance(event, dict):
                                self._clear_local()
            except (RedisError, CoordinationUnavailableError) as exc:
                logger.warning("Prompt subscription interrupted (%s)", type(exc).__name__)
                self._clear_local()
            await asyncio.sleep(1)

    async def ensure_seeded(self, session: AsyncSession) -> None:
        seeded = await session.scalars(select(PromptTemplate.name).where(
            PromptTemplate.version == 1, PromptTemplate.name.in_(DEFAULT_PROMPTS),
        ))
        missing = DEFAULT_PROMPTS.keys() - set(seeded)
        if not missing:
            return

        insert = sqlite_insert if session.get_bind().dialect.name == "sqlite" else pg_insert
        values = [
            {"name": name, "version": 1, "label": "production", "content": DEFAULT_PROMPTS[name],
             "sha256": _sha256(DEFAULT_PROMPTS[name])}
            for name in sorted(missing)
        ]
        await session.execute(insert(PromptTemplate).values(values).on_conflict_do_nothing(
            index_elements=["name", "version"],
        ))
        # Keep seeds private until the caller commits its transaction.
        session.info["prompt_seed_transaction"] = session.sync_session.get_transaction()

    async def _read_production(self, session: AsyncSession) -> dict[str, ResolvedPrompt]:
        fallback = {
            name: ResolvedPrompt(name, 1, "production", content, _sha256(content), {})
            for name, content in DEFAULT_PROMPTS.items()
        }
        query = select(PromptTemplate).where(PromptTemplate.label == "production").order_by(
            PromptTemplate.version,
        ).execution_options(populate_existing=True)
        try:
            rows = (await session.scalars(query)).all()
            if DEFAULT_PROMPTS.keys() - {row.name for row in rows}:
                await self.ensure_seeded(session)
                rows = (await session.scalars(query)).all()
        except DBAPIError as exc:
            if session.get_bind().dialect.name != "sqlite" or "no such table: prompt_templates" not in str(exc.orig):
                raise
            session.info["prompt_seed_transaction"] = session.sync_session.get_transaction()
            return fallback
        return fallback | {row.name: _resolved(row) for row in rows}

    async def get_production_map(self, session: AsyncSession) -> dict[str, ResolvedPrompt]:
        epoch = self._epoch
        generation = await self.store.get_counter(PROMPT_GENERATION_KEY)
        private_transaction = session.info.get("prompt_seed_transaction")
        can_cache = generation is not None and (
            private_transaction is None or private_transaction is not session.sync_session.get_transaction()
        )
        if can_cache:
            if self._generation == generation and time.monotonic() < self._expires_at:
                return self._cache.copy()
            found, cached = await self.store.cache_get(PROMPT_CACHE_KEY)
            if found and isinstance(cached, dict) and cached.get("generation") == generation and epoch == self._epoch:
                prompts = {name: ResolvedPrompt(**item) for name, item in cached["prompts"].items()}
                self._remember(generation, prompts)
                return prompts.copy()

        prompts = await self._read_production(session)
        if generation is not None and epoch == self._epoch and (
            session.info.get("prompt_seed_transaction") is not session.sync_session.get_transaction()
        ):
            await self.store.cache_set_if_counter(
                PROMPT_CACHE_KEY, {"generation": generation, "prompts": {name: asdict(p) for name, p in prompts.items()}},
                counter_key=PROMPT_GENERATION_KEY, expected=generation, ttl_seconds=60,
            )
            current_generation = await self.store.get_counter(PROMPT_GENERATION_KEY)
            if epoch == self._epoch and current_generation == generation:
                self._remember(generation, prompts)
        return prompts.copy()

    def _remember(self, generation: int, prompts: dict[str, ResolvedPrompt]) -> None:
        self._generation = generation
        self._cache = prompts
        self._expires_at = time.monotonic() + 5

    @asynccontextmanager
    async def production_snapshot(self, session: AsyncSession) -> AsyncIterator[None]:
        token = self._snapshot.set(await self.get_production_map(session))
        try:
            yield
        finally:
            self._snapshot.reset(token)

    async def get_active_prompt(
        self, session: AsyncSession | None, name: str, label: str = "production",
    ) -> ResolvedPrompt:
        if label == "production" and (snapshot := self._snapshot.get()) is not None:
            return snapshot[name]
        if session is None:
            async with AsyncSessionLocal.begin() as standalone_session:
                return await self.get_active_prompt(standalone_session, name, label)
        if label == "production":
            return (await self.get_production_map(session))[name]
        row = await session.scalar(select(PromptTemplate).where(
            PromptTemplate.name == name, PromptTemplate.label == label,
        ).order_by(PromptTemplate.version.desc()).limit(1).execution_options(populate_existing=True))
        if row is None:
            raise KeyError(name)
        return _resolved(row)

    async def get_active_versions(self, session: AsyncSession) -> dict[str, int]:
        return {name: prompt.version for name, prompt in (await self.get_production_map(session)).items()}

    async def list_versions(self, session: AsyncSession, name: str) -> list[PromptTemplate]:
        if name in DEFAULT_PROMPTS:
            await self.ensure_seeded(session)
        rows = await session.scalars(select(PromptTemplate).where(PromptTemplate.name == name).order_by(
            PromptTemplate.version.desc(),
        ).execution_options(populate_existing=True))
        return list(rows)

    async def list_families(self, session: AsyncSession) -> list[dict]:
        await self.ensure_seeded(session)
        rows = await session.scalars(select(PromptTemplate).order_by(
            PromptTemplate.name, PromptTemplate.version.desc(),
        ).execution_options(populate_existing=True))
        families: dict[str, dict] = {}
        for row in rows:
            family = families.setdefault(row.name, {"name": row.name, "production": None, "versions": []})
            family["versions"].append(row)
            if row.label == "production" and family["production"] is None:
                family["production"] = row
        return list(families.values())

    async def _lock_family(self, session: AsyncSession, name: str) -> None:
        if session.get_bind().dialect.name == "postgresql":
            # Lock even a name without any existing rows.
            key = int.from_bytes(hashlib.sha256(f"prompt:{name}".encode()).digest()[:8], "big", signed=True)
            await session.execute(select(func.pg_advisory_xact_lock(key)))
        else:
            # Start SQLite's write transaction before reading the latest version.
            await session.execute(update(PromptTemplate).where(PromptTemplate.name == name).values(name=name))
        await self.ensure_seeded(session)

    async def _archive_production(self, session: AsyncSession, name: str, except_version: int) -> None:
        await session.execute(update(PromptTemplate).where(
            PromptTemplate.name == name, PromptTemplate.label == "production", PromptTemplate.version != except_version,
        ).values(label="archived"))

    async def _commit_change(self, session: AsyncSession, row: PromptTemplate, actor: AppUser, action: str) -> None:
        name = row.name
        await record_audit(
            session, actor.id, action, f"prompt:{row.name}:v{row.version}", "allow",
            {"label": row.label, "sha256": row.sha256},
        )
        await session.commit()
        self._clear_local()
        await self.store.cache_delete_and_increment(PROMPT_CACHE_KEY, PROMPT_GENERATION_KEY)
        await self.store.publish_event(PROMPT_CHANNEL, {"name": name})
        if session.sync_session.expire_on_commit:
            await session.refresh(row)

    async def create_version(
        self, session: AsyncSession, *, name: str, content: str, label: str = "draft",
        description: str = "", model_config: dict[str, Any] | None = None, actor: AppUser,
    ) -> PromptTemplate:
        if not re.fullmatch(PROMPT_NAME_PATTERN, name):
            raise ValueError("Invalid prompt name")
        if not content.strip():
            raise ValueError("Prompt content cannot be empty")
        if label not in PROMPT_LABELS:
            raise ValueError("Invalid prompt label")
        await self._lock_family(session, name)
        latest = await session.scalar(select(func.max(PromptTemplate.version)).where(PromptTemplate.name == name))
        version = (latest or 0) + 1
        if label == "production":
            await self._archive_production(session, name, version)
        row = PromptTemplate(
            name=name, version=version, label=label, description=description, content=content,
            sha256=_sha256(content), model_config_json=model_config or {}, created_by=actor.username,
        )
        session.add(row)
        await self._commit_change(session, row, actor, "create_prompt_version")
        return row

    async def promote_version(
        self, session: AsyncSession, *, name: str, version: int, label: str = "production", actor: AppUser,
    ) -> PromptTemplate:
        if label not in PROMPT_LABELS:
            raise ValueError("Invalid prompt label")
        await self._lock_family(session, name)
        row = await session.scalar(select(PromptTemplate).where(
            PromptTemplate.name == name, PromptTemplate.version == version,
        ).execution_options(populate_existing=True))
        if row is None:
            raise KeyError((name, version))
        if label == "production":
            await self._archive_production(session, name, version)
        row.label = label
        await self._commit_change(session, row, actor, "promote_prompt_version")
        return row
