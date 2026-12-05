"""Wait for subscription events without cancelling reads between heartbeats."""

import asyncio
from collections.abc import AsyncIterator
from typing import TypeVar

T = TypeVar("T")


async def with_heartbeats(stream: AsyncIterator[T], interval: float) -> AsyncIterator[T | None]:
    iterator = stream.__aiter__()
    next_task = asyncio.create_task(iterator.__anext__())
    try:
        while True:
            done, _ = await asyncio.wait({next_task}, timeout=interval)
            if not done:
                yield None
                continue
            try:
                yield next_task.result()
            except StopAsyncIteration:
                return
            next_task = asyncio.create_task(iterator.__anext__())
    finally:
        next_task.cancel()
        await asyncio.gather(next_task, return_exceptions=True)
