from datetime import date
from typing import Any

from pydantic import BaseModel, ConfigDict
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import FIN_MODELS


class DataRecord(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    data: dict[str, Any]


class DataResponse(BaseModel):
    client_id: str
    records: list[dict[str, Any]]
    total: int


async def _rows(session: AsyncSession, table: str, client_id: str, *, start_date: date | None = None, end_date: date | None = None, limit: int = 100, offset: int = 0, date_column: str | None = None) -> DataResponse:
    model = FIN_MODELS[table]
    identity_column = getattr(model, "user_id", None) or getattr(model, "account_id")
    filters = [identity_column == client_id]
    if date_column and hasattr(model, date_column):
        col = getattr(model, date_column)
        if start_date:
            filters.append(col >= start_date.isoformat())
        if end_date:
            filters.append(col <= end_date.isoformat())
    result = await session.execute(select(model).where(and_(*filters)).offset(offset).limit(limit))
    records = [{c.name: getattr(row, c.name) for c in model.__table__.columns if c.name != "id"} for row in result.scalars()]
    total = len(records)
    return DataResponse(client_id=client_id, records=records, total=total)


async def get_customer_context(session: AsyncSession, client_id: str) -> DataResponse:
    model = FIN_MODELS["users"]
    result = await session.execute(select(model).where(model.user_id == client_id).limit(1))
    rows = list(result.scalars())
    return DataResponse(client_id=client_id, records=[{c.name: getattr(r, c.name) for c in model.__table__.columns if c.name != "id"} for r in rows], total=len(rows))


async def get_margin_account(session: AsyncSession, client_id: str, start_date: date | None = None, end_date: date | None = None, limit: int = 100, offset: int = 0) -> DataResponse:
    return await _rows(session, "margin_daily", client_id, start_date=start_date, end_date=end_date, limit=limit, offset=offset, date_column="trade_date")


async def get_portfolio_positions(session: AsyncSession, client_id: str, limit: int = 100, offset: int = 0) -> DataResponse:
    return await _rows(session, "stock_position", client_id, limit=limit, offset=offset, date_column="snapshot_date")


async def get_portfolio_analytics(session: AsyncSession, client_id: str, limit: int = 100, offset: int = 0) -> DataResponse:
    return await _rows(session, "report_metrics", client_id, limit=limit, offset=offset, date_column="report_date")


class ClientDataService:
    """Injectable facade used by the agent tool catalog."""

    get_customer_context = staticmethod(get_customer_context)
    get_margin_account = staticmethod(get_margin_account)
    get_portfolio_positions = staticmethod(get_portfolio_positions)
    get_portfolio_analytics = staticmethod(get_portfolio_analytics)
