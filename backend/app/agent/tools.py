"""Fixed nine-tool catalog used by the structured planner and executor."""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.rag_subgraph import RAGSubgraph
from app.db.models import RiskAlertTicket
from app.services.client_data import ClientDataService
from app.services.market_data import MarketDataService


class ClientInput(BaseModel):
    client_id: str = Field(min_length=1, max_length=100)


class MarginInput(ClientInput):
    start_date: date | None = None
    end_date: date | None = None
    limit: int = Field(default=100, ge=1, le=1000)
    offset: int = Field(default=0, ge=0)


class PaginatedClientInput(ClientInput):
    limit: int = Field(default=100, ge=1, le=1000)
    offset: int = Field(default=0, ge=0)


class KnowledgeInput(BaseModel):
    query: str = Field(min_length=1, max_length=2000)


class MarketSnapshotInput(BaseModel):
    ts_code: str | None = Field(default=None, max_length=30)


class MarketHistoryInput(BaseModel):
    ts_code: str = Field(min_length=1, max_length=30)
    start_date: str | None = Field(default=None, pattern=r"^\d{8}$")
    end_date: str | None = Field(default=None, pattern=r"^\d{8}$")


class RiskAlertTicketInput(BaseModel):
    client_id: str = Field(min_length=1, max_length=100)
    alert_type: Literal["margin_warning", "suitability_mismatch", "concentration_risk"]
    severity: Literal["medium", "high", "critical"] = "high"
    title: str = Field(min_length=1, max_length=200)
    detail: str = Field(min_length=1, max_length=4000)


class ToolSpec(BaseModel):
    name: str
    description: str
    scope: str
    input_model: type[BaseModel]
    source_type: str | None = None

    model_config = {"arbitrary_types_allowed": True}


TOOL_SPECS = [
    ToolSpec(name="get_customer_context", description="Read a customer's profile, tier, and risk context.", scope="read:customer_context", input_model=ClientInput),
    ToolSpec(name="get_margin_account", description="Read a customer's dated margin-account history.", scope="read:margin_account", input_model=MarginInput),
    ToolSpec(name="get_portfolio_positions", description="Read a customer's current stock positions.", scope="read:portfolio_positions", input_model=PaginatedClientInput),
    ToolSpec(name="get_portfolio_analytics", description="Read a customer's portfolio performance analytics.", scope="read:portfolio_analytics", input_model=PaginatedClientInput),
    ToolSpec(name="search_regulatory_knowledge", description="Search regulations, exchange rules, policies, and announcements.", scope="read:knowledge", input_model=KnowledgeInput, source_type="regulatory_knowledge"),
    ToolSpec(name="search_business_knowledge", description="Search brokerage business FAQs and operating guidance.", scope="read:knowledge", input_model=KnowledgeInput, source_type="business_knowledge"),
    ToolSpec(name="search_research_reports", description="Search local equity research reports.", scope="read:knowledge", input_model=KnowledgeInput, source_type="research_report"),
    ToolSpec(name="get_market_snapshot", description="Read the latest market snapshot, optionally for one security.", scope="read:market_data", input_model=MarketSnapshotInput),
    ToolSpec(name="get_market_history", description="Read daily market history for a security and date range.", scope="read:market_data", input_model=MarketHistoryInput),
    ToolSpec(name="create_risk_alert_ticket", description="Create a formal margin risk warning or suitability mismatch alert ticket in the system (requires compliance approval for advisors).", scope="write:risk_alert", input_model=RiskAlertTicketInput),
]

TOOL_SPEC_BY_NAME = {item.name: item for item in TOOL_SPECS}
STATIC_TOOL_SCHEMA_PROMPT = json.dumps(
    [
        {
            "name": item.name,
            "description": item.description,
            "input_schema": item.input_model.model_json_schema(),
        }
        for item in TOOL_SPECS
    ],
    ensure_ascii=False,
    sort_keys=True,
    separators=(",", ":"),
)


class ToolCatalog:
    def __init__(
        self,
        rag: RAGSubgraph,
        *,
        client_data: ClientDataService | None = None,
        market_data: MarketDataService | None = None,
    ) -> None:
        self.rag = rag
        self.client_data = client_data or ClientDataService()
        self.market_data = market_data or MarketDataService()

    async def execute(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        session: AsyncSession,
        retrieval_mode: Literal["auto", "hybrid", "bm25"] = "auto",
        actor_user_id: int | None = None,
        approval_request_id: int | None = None,
    ) -> Any:
        spec = TOOL_SPEC_BY_NAME[name]
        values = spec.input_model.model_validate(arguments)
        if name == "get_customer_context":
            result = await self.client_data.get_customer_context(session, values.client_id)
        elif name == "get_margin_account":
            result = await self.client_data.get_margin_account(session, **values.model_dump())
        elif name == "get_portfolio_positions":
            result = await self.client_data.get_portfolio_positions(session, **values.model_dump())
        elif name == "get_portfolio_analytics":
            result = await self.client_data.get_portfolio_analytics(session, **values.model_dump())
        elif name.startswith("search_"):
            result = await self.rag.run(values.query, source_type=spec.source_type, mode=retrieval_mode)
        elif name == "get_market_snapshot":
            result = await self.market_data.get_market_snapshot(values.ts_code)
        elif name == "get_market_history":
            result = await self.market_data.get_market_history(**values.model_dump())
        elif name == "create_risk_alert_ticket":
            if actor_user_id is None:
                raise ValueError("actor_user_id is required to create a risk alert ticket")
            created_at = datetime.now(timezone.utc)
            result = RiskAlertTicket(
                ticket_no=f"RISK-{created_at:%Y%m%d}-{uuid4().hex[:6].upper()}",
                **values.model_dump(),
                created_by_user_id=actor_user_id,
                approval_request_id=approval_request_id,
                status="open",
                created_at=created_at,
            )
            session.add(result)
            await session.flush()
            result = {
                "ticket_no": result.ticket_no,
                "client_id": result.client_id,
                "alert_type": result.alert_type,
                "severity": result.severity,
                "title": result.title,
                "detail": result.detail,
                "status": result.status,
                "created_at": result.created_at.isoformat(),
            }
        else:  # pragma: no cover - guarded by validation
            raise KeyError(name)
        return result.model_dump(mode="json") if isinstance(result, BaseModel) else result
