"""Lifespan-managed LangGraph checkpointer selection (cross-platform PostgreSQL)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import ChannelVersions, Checkpoint, CheckpointMetadata, CheckpointTuple
from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg_pool import AsyncConnectionPool, ConnectionPool

from app.core.config import settings


class _ThreadedPostgresSaver(PostgresSaver):
    """Async bridge over sync PostgresSaver for Windows ProactorEventLoop compatibility."""

    async def aget_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        return await asyncio.to_thread(self.get_tuple, config)

    async def alist(
        self,
        config: RunnableConfig | None,
        *,
        filter: dict[str, Any] | None = None,
        before: RunnableConfig | None = None,
        limit: int | None = None,
    ) -> AsyncIterator[CheckpointTuple]:
        items = await asyncio.to_thread(lambda: list(self.list(config, filter=filter, before=before, limit=limit)))
        for item in items:
            yield item

    async def aput(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        return await asyncio.to_thread(self.put, config, checkpoint, metadata, new_versions)

    async def aput_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        await asyncio.to_thread(self.put_writes, config, writes, task_id, task_path)

    async def adelete_thread(self, thread_id: str) -> None:
        await asyncio.to_thread(self.delete_thread, thread_id)


def _is_proactor_loop() -> bool:
    proactor_cls = getattr(asyncio, "ProactorEventLoop", None)
    if proactor_cls is None:
        return False
    try:
        return isinstance(asyncio.get_running_loop(), proactor_cls)
    except RuntimeError:
        return False


class CheckpointerManager:
    def __init__(self, database_sync_url: str | None = None) -> None:
        self.database_sync_url = database_sync_url or settings.database_sync_url
        self.pool: AsyncConnectionPool[Any] | ConnectionPool[Any] | None = None
        self.checkpointer: Any = MemorySaver()

    async def startup(self) -> Any:
        if not self.database_sync_url.startswith(("postgresql://", "postgres://", "postgresql+psycopg://")):
            self.checkpointer = MemorySaver()
            return self.checkpointer
        conninfo = self.database_sync_url.replace("postgresql+psycopg://", "postgresql://", 1)
        if _is_proactor_loop():
            sync_pool: ConnectionPool[Any] = ConnectionPool(
                conninfo,
                open=False,
                min_size=1,
                max_size=10,
                kwargs={"autocommit": True, "prepare_threshold": 0},
            )
            await asyncio.to_thread(sync_pool.open)
            self.pool = sync_pool
            self.checkpointer = _ThreadedPostgresSaver(sync_pool)
            await asyncio.to_thread(self.checkpointer.setup)
            return self.checkpointer
        async_pool: AsyncConnectionPool[Any] = AsyncConnectionPool(
            conninfo,
            open=False,
            min_size=1,
            max_size=10,
            kwargs={"autocommit": True, "prepare_threshold": 0},
        )
        await async_pool.open()
        self.pool = async_pool
        self.checkpointer = AsyncPostgresSaver(async_pool)
        await self.checkpointer.setup()
        return self.checkpointer

    async def shutdown(self) -> None:
        if self.pool is not None:
            if isinstance(self.pool, ConnectionPool):
                await asyncio.to_thread(self.pool.close)
            else:
                await self.pool.close()
            self.pool = None
