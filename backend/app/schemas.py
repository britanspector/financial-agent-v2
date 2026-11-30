from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class UserOut(BaseModel):
    id: int
    username: str
    role: str
    allowed_client_ids: list[str]

    model_config = ConfigDict(from_attributes=True)


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserOut


class SessionCreate(BaseModel):
    title: str = "New session"


class SessionOut(BaseModel):
    id: int
    title: str
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class KnowledgeSearch(BaseModel):
    query: str = Field(min_length=1)
    top_k: int = Field(default=5, ge=1, le=50)
    source_type: Literal["research_report", "regulatory_knowledge", "business_knowledge"] | None = None
    mode: Literal["auto", "hybrid", "bm25"] = "auto"

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "query": "融资融券 维持担保比例 预警线",
                "top_k": 3,
                "source_type": None,
            }
        }
    )


class ChatRequest(BaseModel):
    session_id: int | None = None
    message: str = Field(min_length=1, max_length=20_000)
    retrieval_mode: Literal["auto", "hybrid", "bm25"] = "auto"


class ChatResponse(BaseModel):
    session_id: int
    message_id: int
    answer: str
    evidence: dict[str, Any]
    trace: list[dict[str, Any]]
    usage: dict[str, Any]
    guard_flags: list[dict[str, Any]]
    llm_calls: list[dict[str, Any]] = Field(default_factory=list)
    context_metrics: dict[str, Any] = Field(default_factory=dict)
    trace_edges: list[dict[str, Any]] = Field(default_factory=list)
    status: Literal["completed", "pending_approval"] = "completed"
    pending_approval: dict[str, Any] | None = None


class ApprovalDecisionIn(BaseModel):
    decision: Literal["approved", "rejected"]
    decision_note: str | None = None
    edited_arguments: dict[str, Any] | None = None


class ApprovalOut(BaseModel):
    id: int
    requester_id: int
    requester_username: str | None = None
    requester_role: str | None = None
    scope: str
    client_id: str | None
    reason: str
    status: str
    thread_id: str | None
    session_id: int | None
    approval_type: str
    tool_name: str
    arguments_json: dict[str, Any]
    summary: str
    approver_id: int | None
    approver_username: str | None = None
    decision_note: str | None
    decided_at: datetime | None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class ApprovalDecisionResponse(BaseModel):
    approval: ApprovalOut
    session_id: int | None
    message_id: int | None
    answer: str
    evidence: dict[str, Any]
    trace: list[dict[str, Any]]
    usage: dict[str, Any]
    guard_flags: list[dict[str, Any]]
    llm_calls: list[dict[str, Any]] = Field(default_factory=list)
    context_metrics: dict[str, Any] = Field(default_factory=dict)
    trace_edges: list[dict[str, Any]] = Field(default_factory=list)


MemoryCategory = Literal["preference", "watched_entity", "domain_constraint", "risk_note"]


class MemoryCreate(BaseModel):
    category: MemoryCategory
    content: str = Field(min_length=1, max_length=4000)


class MemoryUpdate(BaseModel):
    category: MemoryCategory | None = None
    content: str | None = Field(default=None, min_length=1, max_length=4000)
    is_active: bool | None = None


class MemoryOut(BaseModel):
    id: int
    user_id: int
    category: MemoryCategory
    content: str
    source_session_id: int | None
    is_active: bool
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class RiskAlertTicketOut(BaseModel):
    id: int
    ticket_no: str
    client_id: str
    alert_type: str
    severity: str
    title: str
    detail: str
    created_by_user_id: int
    approval_request_id: int | None
    status: str
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class MessageOut(BaseModel):
    id: int
    role: str
    content: str
    metadata_json: dict[str, Any]
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)
