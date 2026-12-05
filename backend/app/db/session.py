from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings

engine = create_async_engine(settings.database_url, future=True)
AsyncSessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


async def get_session() -> AsyncIterator[AsyncSession]:
    async with AsyncSessionLocal() as session:
        yield session


def session_factory_from(session: AsyncSession) -> async_sessionmaker[AsyncSession]:
    """Use the request's engine, including engines supplied by dependency overrides."""
    return async_sessionmaker(session.bind, expire_on_commit=False) if session.bind is not None else AsyncSessionLocal
