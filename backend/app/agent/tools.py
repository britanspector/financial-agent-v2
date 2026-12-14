"""Fixed nine-tool catalog used by the structured planner and executor."""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timezone
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.rag_subgraph import RAGSubgraph
from app.db.models import RiskAlertTicket
from app.services.client_data import ClientDataService
from app.services.market_data import MarketDataService


class ClientInput(BaseModel):
    client_id: str = Field(min_length=1, max_length=100)


class CustomerContextInput(ClientInput):
    as_of: date | None = None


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
    as_of_date: date | None = None


class MarketHistoryInput(BaseModel):
    ts_code: str = Field(min_length=1, max_length=30)
    start_date: str | None = Field(default=None, pattern=r"^\d{8}$")
    end_date: str | None = Field(default=None, pattern=r"^\d{8}$")
    as_of_date: date | None = None


class RiskAlertTicketInput(BaseModel):
    client_id: str = Field(min_length=1, max_length=100)
    alert_type: Literal["margin_warning", "suitability_mismatch", "concentration_risk"]
    severity: Literal["low", "medium", "high", "critical"] = "high"
    title: str = Field(min_length=1, max_length=200)
    detail: str = Field(min_length=1, max_length=4000)

    @field_validator("title", "detail")
    @classmethod
    def require_content(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Risk ticket text must not be blank")
        return value


class RiskAlertTicketDraft(RiskAlertTicketInput):
    alert_type: Literal["margin_warning", "suitability_mismatch", "concentration_risk"] | None = None


def edited_task_arguments(
    edits: dict[str, Any] | None, task_id: str, task_count: int,
) -> dict[str, Any] | None:
    if not edits:
        return None
    keyed = edits.get(task_id)
    if isinstance(keyed, dict):
        return keyed
    return edits if task_count == 1 else None


def complete_risk_ticket_arguments(original: dict[str, Any], edits: dict[str, Any] | None) -> dict[str, Any]:
    if edits and edits.get("client_id", original.get("client_id")) != original.get("client_id"):
        raise ValueError("Risk ticket edits must keep the requested client")
    return RiskAlertTicketInput.model_validate(original | (edits or {})).model_dump(mode="json")


def validate_risk_ticket_approval(tasks: list[dict[str, Any]], edits: dict[str, Any] | None) -> None:
    for task in tasks:
        if task.get("tool_name") == "create_risk_alert_ticket":
            complete_risk_ticket_arguments(
                task["arguments"], edited_task_arguments(edits, task["task_id"], len(tasks)),
            )


class ToolSpec(BaseModel):
    name: str
    description: str
    scope: str
    input_model: type[BaseModel]
    source_type: str | None = None

    model_config = {"arbitrary_types_allowed": True}


TOOL_SPECS = [
    ToolSpec(name="get_customer_context", description="Read a customer's profile and dated suitability snapshot, including trading eligibility.", scope="read:customer_context", input_model=CustomerContextInput),
    ToolSpec(name="get_margin_account", description="Read a customer's dated margin-account history.", scope="read:margin_account", input_model=MarginInput),
    ToolSpec(name="get_portfolio_positions", description="Read a customer's current stock positions.", scope="read:portfolio_positions", input_model=PaginatedClientInput),
    ToolSpec(name="get_portfolio_analytics", description="Read a customer's portfolio performance analytics.", scope="read:portfolio_analytics", input_model=PaginatedClientInput),
    ToolSpec(name="search_regulatory_knowledge", description="Search regulations, exchange rules, policies, and announcements.", scope="read:knowledge", input_model=KnowledgeInput, source_type="regulatory_knowledge"),
    ToolSpec(name="search_business_knowledge", description="Search brokerage business FAQs and operating guidance.", scope="read:knowledge", input_model=KnowledgeInput, source_type="business_knowledge"),
    ToolSpec(name="search_research_reports", description="Find evidence for research-report claims, analyst forecasts, target returns or prices, and the underlying assumptions, uncertainties, and risk disclosures.", scope="read:knowledge", input_model=KnowledgeInput, source_type="research_report"),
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
            "input_schema": (
                RiskAlertTicketDraft if item.name == "create_risk_alert_ticket" else item.input_model
            ).model_json_schema(),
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
        task_key: str | None = None,
    ) -> Any:
        spec = TOOL_SPEC_BY_NAME[name]
        values = spec.input_model.model_validate(arguments)
        if name == "get_customer_context":
            result = await self.client_data.get_customer_context(session, values.client_id, values.as_of or date.today())
        elif name == "get_margin_account":
            result = await self.client_data.get_margin_account(session, **values.model_dump())
        elif name == "get_portfolio_positions":
            result = await self.client_data.get_portfolio_positions(session, **values.model_dump())
        elif name == "get_portfolio_analytics":
            result = await self.client_data.get_portfolio_analytics(session, **values.model_dump())
        elif name.startswith("search_"):
            result = await self.rag.run(values.query, source_type=spec.source_type, mode=retrieval_mode)
        elif name == "get_market_snapshot":
            result = await self.market_data.get_market_snapshot(**values.model_dump(mode="json"))
        elif name == "get_market_history":
            result = await self.market_data.get_market_history(**values.model_dump(mode="json"))
        elif name == "create_risk_alert_ticket":
            if actor_user_id is None:
                raise ValueError("actor_user_id is required to create a risk alert ticket")
            existing: RiskAlertTicket | None = None
            if approval_request_id is not None:
                if task_key is None:
                    identity = json.dumps([values.client_id, values.alert_type, values.title], ensure_ascii=False)
                    task_key = hashlib.sha256(identity.encode()).hexdigest()[:32]
                if len(task_key) > 128:
                    task_key = hashlib.sha256(task_key.encode()).hexdigest()
                lookup = select(RiskAlertTicket).where(
                    RiskAlertTicket.approval_request_id == approval_request_id,
                    RiskAlertTicket.approval_task_key == task_key,
                )
                existing = (await session.execute(lookup)).scalar_one_or_none()
            else:
                task_key = None
            if existing is not None:
                ticket = existing
                deduplicated = True
            else:
                created_at = datetime.now(timezone.utc)
                ticket = RiskAlertTicket(
                    ticket_no=f"RISK-{created_at:%Y%m%d}-{uuid4().hex[:6].upper()}",
                    **values.model_dump(),
                    created_by_user_id=actor_user_id,
                    approval_request_id=approval_request_id,
                    approval_task_key=task_key,
                    status="open",
                    created_at=created_at,
                )
                deduplicated = False
                try:
                    async with session.begin_nested():
                        session.add(ticket)
                        await session.flush()
                    # Commit immediately so durable DB state stays consistent with LangGraph's
                    # per-node checkpoint even if a downstream LLM node (e.g., writer) fails and retries.
                    await session.commit()
                except IntegrityError:
                    if approval_request_id is None:
                        raise
                    ticket = (await session.execute(lookup)).scalar_one_or_none()
                    if ticket is None:
                        raise
                    deduplicated = True
            result = {
                "ticket_no": ticket.ticket_no,
                "client_id": ticket.client_id,
                "alert_type": ticket.alert_type,
                "severity": ticket.severity,
                "title": ticket.title,
                "detail": ticket.detail,
                "status": ticket.status,
                "created_at": ticket.created_at.isoformat(),
                "deduplicated": deduplicated,
            }
        else:  # pragma: no cover - guarded by validation
            raise KeyError(name)
        return result.model_dump(mode="json") if isinstance(result, BaseModel) else result
