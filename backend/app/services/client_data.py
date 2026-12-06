from datetime import date
import json
from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import BaseModel, ConfigDict
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import FIN_MODELS
from app.db.session import session_factory_from
from app.services.cache_service import SingleflightCache
from app.services.policy_service import CACHE_TTL_KEYS, CLIENT_CACHE_PREFIX, DEFAULT_POLICIES, PolicyService


class DataRecord(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    data: dict[str, Any]


class DataResponse(BaseModel):
    client_id: str
    records: list[dict[str, Any]]
    total: int


SUITABILITY_FIELDS = (
    "risk_tolerance_score", "investment_experience_years", "investment_horizon",
    "liquidity_need_score", "max_allowed_product_risk_level", "margin_enabled",
)


async def _rows(session: AsyncSession, table: str, client_id: str, *, start_date: date | None = None, end_date: date | None = None, limit: int = 100, offset: int = 0, date_column: str | None = None, newest_first: bool = False) -> DataResponse:
    model = FIN_MODELS[table]
    identity_column = getattr(model, "user_id", None) or getattr(model, "account_id")
    filters = [identity_column == client_id]
    if date_column and hasattr(model, date_column):
        col = getattr(model, date_column)
        if start_date:
            filters.append(col >= start_date.isoformat())
        if end_date:
            filters.append(col <= end_date.isoformat())
    query = select(model).where(and_(*filters))
    if newest_first and date_column:
        query = query.order_by(getattr(model, date_column).desc().nulls_last(), model.id.desc())
    result = await session.execute(query.offset(offset).limit(limit))
    records = [{c.name: getattr(row, c.name) for c in model.__table__.columns if c.name != "id"} for row in result.scalars()]
    total = len(records)
    return DataResponse(client_id=client_id, records=records, total=total)


async def get_customer_context(session: AsyncSession, client_id: str, as_of: date | None = None) -> DataResponse:
    model = FIN_MODELS["users"]
    result = await session.execute(select(model).where(model.user_id == client_id).limit(1))
    records = [{c.name: getattr(r, c.name) for c in model.__table__.columns if c.name != "id"} for r in result.scalars()]
    if records and as_of is not None:
        profile = FIN_MODELS["query_base_info"]
        snapshot = await session.scalar(
            select(profile).where(profile.user_id == client_id, profile.snapshot_date <= as_of.isoformat())
            .order_by(profile.snapshot_date.desc(), profile.id.desc()).limit(1)
        )
        records[0]["suitability_snapshot"] = (
            {field: getattr(snapshot, field) for field in ("snapshot_date", *SUITABILITY_FIELDS)}
            if snapshot is not None else None
        )
    return DataResponse(client_id=client_id, records=records, total=len(records))


async def get_margin_account(session: AsyncSession, client_id: str, start_date: date | None = None, end_date: date | None = None, limit: int = 100, offset: int = 0) -> DataResponse:
    return await _rows(session, "margin_daily", client_id, start_date=start_date, end_date=end_date, limit=limit, offset=offset, date_column="trade_date", newest_first=True)


async def get_portfolio_positions(session: AsyncSession, client_id: str, limit: int = 100, offset: int = 0) -> DataResponse:
    return await _rows(session, "stock_position", client_id, limit=limit, offset=offset, date_column="snapshot_date")


async def get_portfolio_analytics(session: AsyncSession, client_id: str, limit: int = 100, offset: int = 0) -> DataResponse:
    return await _rows(session, "report_metrics", client_id, limit=limit, offset=offset, date_column="report_date")


class ClientDataService:
    """Injectable facade used by the agent tool catalog."""

    def __init__(
        self,
        cache: SingleflightCache | None = None,
        policy_service: PolicyService | None = None,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
    ) -> None:
        self.cache = cache
        self.policy_service = policy_service
        self.session_factory = session_factory

    async def _read(
        self, query: Callable[..., Awaitable[DataResponse]], session: AsyncSession, client_id: str, *params: Any,
    ) -> DataResponse:
        if self.cache is None:
            return await query(session, client_id, *params)

        key = CLIENT_CACHE_PREFIX + json.dumps([query.__name__, client_id, *params], default=str, separators=(",", ":"))
        factory = self.session_factory or session_factory_from(session)
        ttl_key, null_ttl_key = CACHE_TTL_KEYS
        ttl = int(DEFAULT_POLICIES[ttl_key].value)
        null_ttl = int(DEFAULT_POLICIES[null_ttl_key].value)

        async def load() -> dict[str, Any]:
            async with factory() as read_session:
                response = await query(read_session, client_id, *params)
                return response.model_dump(mode="json")

        async def resolve_ttls() -> tuple[int, int]:
            assert self.policy_service is not None
            async with factory() as policy_session:
                values = await self.policy_service.get_map(policy_session)
            return values.get(ttl_key, ttl), values.get(null_ttl_key, null_ttl)

        value, _ = await self.cache.get_or_load(
            key, load, ttl_seconds=ttl, null_ttl_seconds=null_ttl,
            is_empty=lambda payload: payload["total"] == 0,
            resolve_ttls=resolve_ttls if self.policy_service is not None else None,
        )
        if value is None:
            return DataResponse(client_id=client_id, records=[], total=0)
        return DataResponse.model_validate(value)

    async def get_customer_context(self, session: AsyncSession, client_id: str, as_of: date | None = None) -> DataResponse:
        params = (as_of,) if as_of is not None else ()
        return await self._read(get_customer_context, session, client_id, *params)

    async def get_margin_account(
        self, session: AsyncSession, client_id: str, start_date: date | None = None,
        end_date: date | None = None, limit: int = 100, offset: int = 0,
    ) -> DataResponse:
        return await self._read(get_margin_account, session, client_id, start_date, end_date, limit, offset)

    async def get_portfolio_positions(
        self, session: AsyncSession, client_id: str, limit: int = 100, offset: int = 0,
    ) -> DataResponse:
        return await self._read(get_portfolio_positions, session, client_id, limit, offset)

    async def get_portfolio_analytics(
        self, session: AsyncSession, client_id: str, limit: int = 100, offset: int = 0,
    ) -> DataResponse:
        return await self._read(get_portfolio_analytics, session, client_id, limit, offset)
