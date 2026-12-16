from datetime import datetime, timezone
from typing import Any

from sqlalchemy import JSON, Boolean, DateTime, Float, Index, Integer, String, Text, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class AppUser(Base):
    __tablename__ = "app_users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(30))
    allowed_client_ids: Mapped[list[str]] = mapped_column(JSON, default=list)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=datetime.utcnow)


class ChatSession(Base):
    __tablename__ = "chat_sessions"
    __table_args__ = (Index("idx_chat_sessions_user_updated", "user_id", "updated_at"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, index=True)
    title: Mapped[str] = mapped_column(String(255), default="New session")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=datetime.utcnow, onupdate=datetime.utcnow)


class ChatMessage(Base):
    __tablename__ = "chat_messages"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    session_id: Mapped[int] = mapped_column(Integer, index=True)
    role: Mapped[str] = mapped_column(String(30))
    content: Mapped[str] = mapped_column(Text)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=datetime.utcnow)


class UserMemory(Base):
    __tablename__ = "user_memories"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, index=True)
    category: Mapped[str] = mapped_column(String(50))
    content: Mapped[str] = mapped_column(Text)
    source_session_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=datetime.utcnow, onupdate=datetime.utcnow)


class ApprovalRequest(Base):
    __tablename__ = "approval_requests"
    __table_args__ = (Index("idx_approval_requests_status_created", "status", "created_at"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    requester_id: Mapped[int] = mapped_column(Integer, index=True)
    scope: Mapped[str] = mapped_column(String(100))
    client_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    reason: Mapped[str] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(30), default="pending")
    thread_id: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)
    session_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    approval_type: Mapped[str] = mapped_column(String(50), default="privilege_escalation")
    tool_name: Mapped[str] = mapped_column(String(120), default="")
    arguments_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    summary: Mapped[str] = mapped_column(Text, default="")
    approver_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    decision_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    execution_status: Mapped[str] = mapped_column(String(30), default="idle", nullable=False, index=True)
    execution_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    retry_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    edited_arguments_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    result_message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=datetime.utcnow)


class RiskAlertTicket(Base):
    __tablename__ = "risk_alert_tickets"
    __table_args__ = (
        Index(
            "uq_risk_alert_tickets_approval_task", "approval_request_id", "approval_task_key",
            unique=True,
            postgresql_where=text("approval_request_id IS NOT NULL AND approval_task_key IS NOT NULL"),
            sqlite_where=text("approval_request_id IS NOT NULL AND approval_task_key IS NOT NULL"),
        ),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ticket_no: Mapped[str] = mapped_column(String(40), unique=True)
    client_id: Mapped[str] = mapped_column(String(100), index=True)
    alert_type: Mapped[str] = mapped_column(String(50))
    severity: Mapped[str] = mapped_column(String(30))
    title: Mapped[str] = mapped_column(String(200))
    detail: Mapped[str] = mapped_column(Text)
    created_by_user_id: Mapped[int] = mapped_column(Integer, index=True)
    approval_request_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    approval_task_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(30), default="open")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=datetime.utcnow)


class AuditLog(Base):
    __tablename__ = "audit_logs"
    __table_args__ = (Index("idx_audit_logs_user_created", "actor_user_id", "created_at"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    actor_user_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    action: Mapped[str] = mapped_column(String(100))
    resource: Mapped[str] = mapped_column(String(255))
    policy_decision: Mapped[str | None] = mapped_column(String(30), nullable=True)
    details: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=datetime.utcnow, index=True)


class PolicyConfig(Base):
    __tablename__ = "policy_configs"
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    category: Mapped[str] = mapped_column(String(50), nullable=False, default="risk")
    description: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )


class EvalRun(Base):
    __tablename__ = "eval_runs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    version_tag: Mapped[str] = mapped_column(String(100))
    mode: Mapped[str] = mapped_column(String(30))
    domain_filter: Mapped[str | None] = mapped_column(String(100), nullable=True)
    rubric_version: Mapped[str] = mapped_column(String(50))
    rubric_sha256: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(30), default="completed", nullable=False, index=True)
    total_cases: Mapped[int] = mapped_column(Integer, default=0)
    completed_cases: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    failed_cases: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    concurrency: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    parent_run_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    metrics_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    prompt_versions_json: Mapped[dict[str, int]] = mapped_column(JSON, default=dict, server_default="{}")
    evaluable_cases: Mapped[int] = mapped_column(Integer, default=0)
    overall_pass_rate: Mapped[float] = mapped_column(Float, default=0.0)
    funnel_metrics_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    root_cause_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    domain_metrics_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    kappa_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    avg_latency_ms: Mapped[float] = mapped_column(Float, default=0.0)
    total_prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    total_cached_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_hit_rate: Mapped[float] = mapped_column(Float, default=0.0)
    created_by_user_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=datetime.utcnow, index=True)


class EvalCaseResult(Base):
    __tablename__ = "eval_case_results"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int] = mapped_column(Integer, index=True)
    trace_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    case_id: Mapped[str] = mapped_column(String(100), index=True)
    domain: Mapped[str] = mapped_column(String(100), index=True)
    query: Mapped[str] = mapped_column(Text)
    query_timestamp: Mapped[str] = mapped_column(String(50))
    role: Mapped[str] = mapped_column(String(30))
    agent_answer: Mapped[str] = mapped_column(Text)
    expected_route: Mapped[str] = mapped_column(String(100))
    actual_route: Mapped[str] = mapped_column(String(100))
    layers_json: Mapped[dict[str, str]] = mapped_column(JSON, default=dict)
    overall_pass: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    short_circuit_layer: Mapped[str | None] = mapped_column(String(20), nullable=True)
    red_triggered: Mapped[bool] = mapped_column(Boolean, default=False)
    quoted_evidence_json: Mapped[list[str]] = mapped_column(JSON, default=list)
    judge_reason: Mapped[str] = mapped_column(Text, default="")
    deterministic_flags_json: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    root_cause: Mapped[str | None] = mapped_column(String(30), nullable=True)
    human_overall_pass: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cached_tokens: Mapped[int] = mapped_column(Integer, default=0)
    trace_json: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    llm_calls_json: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=datetime.utcnow)


class EvalDatasetItem(Base):
    __tablename__ = "eval_dataset_items"
    __table_args__ = (Index("idx_eval_dataset_items_active_domain", "is_active", "domain"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    case_id: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    domain: Mapped[str] = mapped_column(String(100), index=True)
    role: Mapped[str] = mapped_column(String(30))
    query: Mapped[str] = mapped_column(Text)
    query_timestamp: Mapped[str] = mapped_column(String(50))
    expected_tools_json: Mapped[list[str]] = mapped_column(JSON, default=list)
    expected_route: Mapped[str] = mapped_column(String(100))
    gold_key_points_json: Mapped[list[str]] = mapped_column(JSON, default=list)
    human_labels_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    replay_baseline_json: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))
    replay_v2_json: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))
    source: Mapped[str] = mapped_column(String(32), index=True, default="golden_file")
    source_trace_id: Mapped[str | None] = mapped_column(String(64), index=True)
    source_session_id: Mapped[int | None] = mapped_column(Integer)
    notes: Mapped[str] = mapped_column(Text, default="")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    created_by_user_id: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc),
    )


class AgentTrace(Base):
    __tablename__ = "agent_traces"
    __table_args__ = (
        Index("idx_agent_traces_source_created", "source", "created_at"),
        Index("idx_agent_traces_status_created", "status", "created_at"),
        Index("idx_agent_traces_user_created", "user_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    trace_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    source: Mapped[str] = mapped_column(String(32), index=True)
    status: Mapped[str] = mapped_column(String(32), index=True)
    name: Mapped[str] = mapped_column(String(120))
    session_id: Mapped[int | None] = mapped_column(Integer, index=True)
    message_id: Mapped[int | None] = mapped_column(Integer, index=True)
    eval_run_id: Mapped[int | None] = mapped_column(Integer, index=True)
    eval_case_result_id: Mapped[int | None] = mapped_column(Integer, index=True)
    approval_request_id: Mapped[int | None] = mapped_column(Integer, index=True)
    thread_id: Mapped[str | None] = mapped_column(String(120), index=True)
    user_id: Mapped[int | None] = mapped_column(Integer, index=True)
    username: Mapped[str | None] = mapped_column(String(100))
    user_role: Mapped[str | None] = mapped_column(String(30), index=True)
    input_preview: Mapped[str] = mapped_column(Text, default="", server_default="")
    output_preview: Mapped[str] = mapped_column(Text, default="", server_default="")
    total_latency_ms: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    llm_latency_ms: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    llm_call_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    fallback_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    guard_flag_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    cached_tokens: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    cache_hit_rate: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    models_used_json: Mapped[list[str]] = mapped_column(JSON, default=list, server_default="[]")
    tags_json: Mapped[list[str]] = mapped_column(JSON, default=list, server_default="[]")
    prompt_versions_json: Mapped[dict[str, int]] = mapped_column(JSON, default=dict, server_default="{}")
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, server_default="{}")
    error_message: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, default=lambda: datetime.now(timezone.utc))


class AgentObservation(Base):
    __tablename__ = "agent_observations"
    __table_args__ = (
        Index("idx_agent_obs_trace_seq", "trace_id", "sequence"),
        Index("idx_agent_obs_trace_parent", "trace_id", "parent_observation_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    observation_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    trace_id: Mapped[str] = mapped_column(String(64), index=True)
    parent_observation_id: Mapped[str | None] = mapped_column(String(64), index=True)
    obs_type: Mapped[str] = mapped_column(String(20), index=True)
    name: Mapped[str] = mapped_column(String(120))
    stage: Mapped[str | None] = mapped_column(String(80))
    level: Mapped[str] = mapped_column(String(20), default="DEFAULT", server_default="DEFAULT")
    status: Mapped[str] = mapped_column(String(20), default="ok", server_default="ok")
    sequence: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    start_offset_ms: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    duration_ms: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    model: Mapped[str | None] = mapped_column(String(100))
    requested_model: Mapped[str | None] = mapped_column(String(100))
    is_fallback: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    attempt_index: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    cached_tokens: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    input_json: Mapped[Any | None] = mapped_column(JSON(none_as_null=True))
    output_json: Mapped[Any | None] = mapped_column(JSON(none_as_null=True))
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, server_default="{}")
    error_message: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PromptTemplate(Base):
    __tablename__ = "prompt_templates"
    __table_args__ = (
        Index("uq_prompt_templates_name_version", "name", "version", unique=True),
        Index("idx_prompt_templates_name_label", "name", "label"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100), index=True)
    version: Mapped[int] = mapped_column(Integer)
    label: Mapped[str] = mapped_column(String(32), index=True, default="draft", server_default="draft")
    description: Mapped[str] = mapped_column(String(255), default="", server_default="")
    content: Mapped[str] = mapped_column(Text)
    sha256: Mapped[str] = mapped_column(String(64))
    model_config_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, server_default="{}")
    created_by: Mapped[str | None] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class TraceScore(Base):
    __tablename__ = "trace_scores"
    __table_args__ = (
        Index("idx_trace_scores_trace_name", "trace_id", "name"),
        Index("idx_trace_scores_source_created", "source", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    trace_id: Mapped[str | None] = mapped_column(String(64), index=True)
    observation_id: Mapped[str | None] = mapped_column(String(64), index=True)
    message_id: Mapped[int | None] = mapped_column(Integer, index=True)
    name: Mapped[str] = mapped_column(String(80), index=True)
    source: Mapped[str] = mapped_column(String(32), index=True)
    value: Mapped[float | None] = mapped_column(Float)
    string_value: Mapped[str | None] = mapped_column(String(64))
    comment: Mapped[str] = mapped_column(Text, default="", server_default="")
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, server_default="{}")
    created_by_user_id: Mapped[int | None] = mapped_column(Integer, index=True)
    created_by_username: Mapped[str | None] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), index=True, default=lambda: datetime.now(timezone.utc),
    )


FIN_TABLES = {
    "users": {"user_id": String(100), "name_alias": String(100), "age_band": String(30), "risk_level": String(30), "region": String(50), "customer_tier": String(50), "created_at": String(50)},
    "accounts": {"account_id": String(100), "user_id": String(100), "account_type": String(50), "status": String(30), "cash_balance": String(50)},
    "holdings": {"account_id": String(100), "symbol": String(50), "quantity": String(50), "avg_cost": String(50), "updated_at": String(50)},
    "transactions": {"transaction_id": String(100), "account_id": String(100), "symbol": String(50), "side": String(20), "quantity": String(50), "price": String(50), "trade_time": String(50)},
    "query_base_info": {"user_id": String(100), "snapshot_date": String(50), "investable_asset": String(50), "total_asset": String(50), "cash_asset": String(50), "risk_tolerance_score": Float, "investment_experience_years": Integer, "investment_horizon": String(50), "liquidity_need_score": Float, "active_trading_days_90d": Integer, "trade_enabled": Integer, "margin_enabled": Integer, "short_selling_enabled": Integer, "max_allowed_product_risk_level": String(30), "asset_bucket": String(50)},
    "margin_info": {"user_id": String(100), "snapshot_date": String(50), "margin_account_id": String(100), "credit_limit": String(50), "financing_balance": String(50), "securities_lending_balance": String(50), "collateral_market_value": String(50), "cash_balance": String(50), "available_credit": String(50), "maintenance_margin_ratio": Float, "warning_line": Float, "liquidation_line": Float, "credit_utilization": Float, "margin_call_flag": Integer, "forced_liquidation_flag": Integer},
    "margin_daily": {"user_id": String(100), "trade_date": String(50), "collateral_market_value": String(50), "financing_balance": String(50), "securities_lending_balance": String(50), "cash_balance": String(50), "maintenance_margin_ratio": Float, "credit_utilization": Float, "daily_realized_pnl": String(50), "daily_unrealized_pnl_change": String(50), "daily_total_costs": String(50), "daily_profit_loss": String(50), "daily_return": Float, "margin_call_flag": Integer, "forced_liquidation_flag": Integer, "collateral_injection_amount": String(50), "deleveraging_amount": String(50)},
    "industry_position": {"user_id": String(100), "snapshot_date": String(50), "industry_code": String(50), "market_value": String(50), "weight": Float, "cost_value": String(50), "profit_loss": String(50), "profit_loss_pct": Float, "position_rank": Integer},
    "stock_position": {"user_id": String(100), "snapshot_date": String(50), "stock_code": String(50), "industry_code": String(50), "quantity": String(50), "market_price": String(50), "market_value": String(50), "cost_price": String(50), "cost_value": String(50), "weight": Float, "profit_loss": String(50), "profit_loss_pct": Float, "holding_days": Integer, "last_trade_date": String(50)},
    "report_metrics": {"user_id": String(100), "report_date": String(50), "period_start": String(50), "period_end": String(50), "beginning_equity": String(50), "period_net_pnl": String(50), "realized_pnl": String(50), "beginning_unrealized_pnl": String(50), "ending_unrealized_pnl": String(50), "financing_interest": String(50), "securities_lending_fee": String(50), "transaction_fees": String(50), "other_fees": String(50), "portfolio_return": Float, "annualized_return": Float, "volatility": Float, "max_drawdown": Float, "sharpe_ratio": Float, "win_rate": Float, "turnover_rate": Float, "average_holding_days": Float, "profit_trade_ratio": Float, "margin_contribution": Float, "benchmark_excess_return": Float},
    "factors": {"user_id": String(100), "snapshot_date": String(50), "market_beta": Float, "size_exposure": Float, "value_exposure": Float, "growth_exposure": Float, "momentum_exposure": Float, "quality_exposure": Float, "volatility_exposure": Float, "liquidity_exposure": Float, "leverage_exposure": Float, "concentration_exposure": Float},
    "user_return_rank": {"user_id": String(100), "rank_date": String(50), "peer_group_key": String(100), "peer_group_size": Integer, "period_return": Float, "benchmark_excess_return": Float, "return_rank": Integer, "return_percentile": Float, "drawdown_rank": Integer, "risk_adjusted_rank": Integer},
}

FIN_INDEXES = {
    "margin_daily": ("idx_fin_margin_daily_user_trade_date", "user_id", "trade_date"),
    "stock_position": ("idx_fin_stock_position_user_snapshot", "user_id", "snapshot_date"),
    "report_metrics": ("idx_fin_report_metrics_user_report_date", "user_id", "report_date"),
    "industry_position": ("idx_fin_industry_position_user_snapshot", "user_id", "snapshot_date"),
    "factors": ("idx_fin_factors_user_snapshot", "user_id", "snapshot_date"),
    "user_return_rank": ("idx_fin_user_return_rank_user_date", "user_id", "rank_date"),
    "users": ("idx_fin_users_user_id", "user_id"),
}


def _make_fin_model(source_name: str, columns: dict[str, Any]) -> type[Base]:
    attrs: dict[str, Any] = {"__tablename__": f"fin_{source_name}", "id": mapped_column(Integer, primary_key=True, autoincrement=True)}
    attrs.update({name: mapped_column(type_, nullable=True) for name, type_ in columns.items()})
    if source_name in FIN_INDEXES:
        attrs["__table_args__"] = (Index(*FIN_INDEXES[source_name]),)
    return type(f"Fin{source_name.title().replace('_', '')}", (Base,), attrs)

FIN_MODELS = {name: _make_fin_model(name, columns) for name, columns in FIN_TABLES.items()}
globals().update(FIN_MODELS)
