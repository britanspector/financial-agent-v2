"""Lifespan-managed LangGraph checkpointer selection."""

from __future__ import annotations

from typing import Any

from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg_pool import AsyncConnectionPool

from app.core.config import settings


class CheckpointerManager:
    def __init__(self, database_sync_url: str | None = None) -> None:
        self.database_sync_url = database_sync_url or settings.database_sync_url
        self.pool: AsyncConnectionPool[Any] | None = None
        self.checkpointer: Any = MemorySaver()

    async def startup(self) -> Any:
        if not self.database_sync_url.startswith(("postgresql://", "postgres://", "postgresql+psycopg://")):
            self.checkpointer = MemorySaver()
            return self.checkpointer
        conninfo = self.database_sync_url.replace("postgresql+psycopg://", "postgresql://", 1)
        self.pool = AsyncConnectionPool(
            conninfo,
            open=False,
            min_size=1,
            max_size=10,
            kwargs={"autocommit": True, "prepare_threshold": 0},
        )
        await self.pool.open()
        self.checkpointer = AsyncPostgresSaver(self.pool)
        await self.checkpointer.setup()
        return self.checkpointer

    async def shutdown(self) -> None:
        if self.pool is not None:
            await self.pool.close()
            self.pool = None
