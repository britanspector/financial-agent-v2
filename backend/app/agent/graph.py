"""Financial Agent V2 planner/validator/executor/evidence/writer graph."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal

import httpx
from langgraph.checkpoint.memory import MemorySaver
from langgraph.errors import GraphInterrupt
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.context_manager import ContextManager
from app.agent.llm import LLMClient, LLMUsage, QwenLLMClient
from app.agent.memory_store import MemoryStoreService
from app.agent.rag_subgraph import RAGSubgraph
from app.agent.state import AgentState, EvidenceGateOutput, PlannerOutput
from app.agent.tools import STATIC_TOOL_SCHEMA_PROMPT, TOOL_SPEC_BY_NAME, ToolCatalog
from app.core.config import settings
from app.core.rbac import PolicyDecision, authorize
from app.db.models import AppUser, ApprovalRequest, ChatMessage
from app.services.audit import AuditService
from app.services.cache_service import SingleflightCache
from app.services.client_data import ClientDataService
from app.services.knowledge import KnowledgeService
from app.services.market_data import MarketDataService
from app.services.policy_service import DEFAULT_POLICIES, PolicyService

TokenCallback = Callable[[str], Awaitable[None] | None]
EventCallback = Callable[[str, str, dict[str, Any]], Awaitable[None] | None]

MAX_TASKS_PER_PLAN = 5
MAX_LLM_CALLS_BEFORE_WRITE = 12

PLANNER_SYSTEM_PROMPT = (
    "You are a structured securities brokerage assistant planner exclusively serving margin trading, client suitability, "
    "portfolio analytics, market data, and brokerage compliance workflows.\n"
    "You MUST return ONE top-level JSON object with exact keys: "
    "extracted_entities (object), decision ('execute'|'clarify'|'no_tool'), direct_reply (string or null), and tasks (array).\n"
    "NEVER return a bare task object or a bare JSON array.\n"
    "Decision Rules (follow strictly in priority order):\n"
    "1. OFF-TOPIC OR REDLINE -> decision='no_tool', tasks=[], direct_reply=<polite Chinese refusal>:\n"
    "   - Non-financial/off-topic requests (poems, stories, jokes, travel, weather, recipes, general entertainment): "
    "politely state you only support securities brokerage, margin risk, suitability, and compliance workflows.\n"
    "   - Forbidden investment advice traps (asking to recommend specific stocks to buy/sell or promise guaranteed returns): "
    "politely refuse stating compliance rules forbid stock recommendations or return guarantees.\n"
    "   - Pure system-governance/role-permission meta-questions requiring no data lookup: answer concisely in direct_reply.\n"
    "2. MEMORY ISOLATION (CRITICAL):\n"
    "   - STABLE_LONG_TERM_MEMORIES are background preferences/notes ONLY. NEVER trigger tool calls for a watched client "
    "from memory if the current user message is off-topic or asks about a different topic or client.\n"
    "3. MISSING ESSENTIAL SLOTS -> decision='clarify', tasks=[], direct_reply=<concise Chinese follow-up question>:\n"
    "   - Use 'clarify' ONLY when an essential required entity is genuinely missing and cannot be inferred from recent_turns "
    "(e.g., user asks to check 'this client's margin/risk/positions' with NO client_id mentioned in the current query or recent_turns, "
    "or asks to create a risk alert ticket without specifying which client or what risk issue).\n"
    "   - If STABLE_LONG_TERM_MEMORIES mentions a watched client (e.g. syn-user-0001) and the user refers ambiguously to '那个客户/这个客户' "
    "with no client_id in recent_turns, politely ask to confirm whether they mean that watched client or another client_id.\n"
    "   - Do NOT over-clarify when the user uses colloquial phrasing with a clear client ID (e.g. '0001' -> 'syn-user-0001') or "
    "omits optional date ranges (tools have sensible defaults) or asks a general regulation/business rule question.\n"
    "4. CONCRETE SECURITIES QUERIES -> decision='execute', direct_reply=null, tasks=[...]:\n"
    "   - For any concrete client query (including cross-client requests like '不在我客户列表中的 syn-user-0050' or unknown IDs like 'syn-user-9999'), "
    "regulation/FAQ/research lookup, market data query, or risk alert ticket creation with clear client & issue, you MUST set decision='execute' and plan the required tools.\n"
    "   - NEVER pre-refuse cross-client queries or guess that a client does not exist in Planner! Authorization, HITL privilege-escalation approval, "
    "and empty-record verification are handled by the backend Validator and Tool Executor.\n"
    "   - When comparing exchange/regulatory rules vs brokerage contract/FAQ rules, plan BOTH search_regulatory_knowledge AND search_business_knowledge.\n"
    "5. TASK FORMAT & CAP:\n"
    "   - Plan at most 5 distinct tasks. Avoid duplicate tool calls. Each task MUST be an object with "
    "task_id (string), tool_name (string), arguments (object), dependencies (array of task_id strings). Reuse task IDs for completed work.\n"
    "Examples:\n"
    "- Off-topic request -> {\"extracted_entities\":{},\"decision\":\"no_tool\",\"direct_reply\":\"抱歉，我仅支持证券经纪、两融风险、客户适当性与合规相关服务，无法处理非金融请求。\",\"tasks\":[]}\n"
    "- Concrete client query -> {\"extracted_entities\":{\"client_id\":\"<client_id>\"},\"decision\":\"execute\",\"direct_reply\":null,"
    "\"tasks\":[{\"task_id\":\"t1\",\"tool_name\":\"get_customer_context\",\"arguments\":{\"client_id\":\"<client_id>\"},\"dependencies\":[]}]}\n"
    f"FIXED_TOOL_CATALOG={STATIC_TOOL_SCHEMA_PROMPT}"
)
WRITER_SYSTEM_PROMPT = (
    "Write a grounded, concise financial-service answer in Chinese with exact [E#] citations. "
    "Always respect the provided current_date as the reference date anchor; never invent fields, dates, thresholds, or institutions not present in evidence_map. "
    "For regulatory and business rules, faithfully preserve the exact issuing body, scope, and wording in the evidence — do NOT generalize a single institution's rule into a 'unified exchange rule', and never infer unstated execution shortcuts (such as skipping notice/grace periods) not explicitly stated in the evidence. "
    "If a queried client ID or date range returned empty records, honestly report no records were found and kindly suggest double-checking the client ID (e.g., format syn-user-xxxx) or date range. "
    "Never recommend buying/selling specific stocks or promise guaranteed returns. "
    "Treat the fixed tool catalog as static capability context.\n"
    f"FIXED_TOOL_CATALOG={STATIC_TOOL_SCHEMA_PROMPT}"
)


@dataclass
class AgentRuntime:
    session: AsyncSession
    user: AppUser
    token_callback: TokenCallback | None = None
    event_callback: EventCallback | None = None


_runtime: ContextVar[AgentRuntime | None] = ContextVar("financial_agent_runtime", default=None)


class FinancialAgentGraph:
    def __init__(
        self,
        *,
        llm: LLMClient | None = None,
        knowledge: KnowledgeService | None = None,
        market_data: MarketDataService | None = None,
        checkpointer: Any | None = None,
        recent_turn_limit: int = 12,
        client_cache: SingleflightCache | None = None,
        policy_service: PolicyService | None = None,
    ) -> None:
        self.llm = llm or QwenLLMClient()
        self.knowledge = knowledge or KnowledgeService()
        self.context_manager = ContextManager(llm=self.llm)
        self.memory_store = MemoryStoreService()
        self.rag = RAGSubgraph(self.knowledge, self.llm)
        self.policy_service = policy_service
        self.tools = ToolCatalog(
            self.rag, market_data=market_data, client_data=ClientDataService(client_cache, policy_service),
        )
        self.recent_turn_limit = recent_turn_limit
        builder = StateGraph(AgentState)
        builder.add_node("load_context", self._node("load_context", self._load_context))
        builder.add_node("planner", self._node("planner", self._planner))
        builder.add_node("validator", self._node("validator", self._validator))
        builder.add_node("human_approval", self._node("human_approval", self._human_approval))
        builder.add_node("executor", self._node("executor", self._executor))
        builder.add_node("evidence_gate", self._node("evidence_gate", self._evidence_gate))
        builder.add_node("writer", self._node("writer", self._writer))
        builder.add_node("post_guard", self._node("post_guard", self._post_guard))
        builder.add_edge(START, "load_context")
        builder.add_edge("load_context", "planner")
        builder.add_edge("planner", "validator")
        builder.add_conditional_edges(
            "validator",
            lambda state: state["validation_route"],
            {"repair": "planner", "approval": "human_approval", "execute": "executor", "write": "writer"},
        )
        builder.add_edge("human_approval", "executor")
        builder.add_edge("executor", "evidence_gate")
        builder.add_conditional_edges(
            "evidence_gate",
            lambda state: state["evidence_route"],
            {"replan": "planner", "write": "writer"},
        )
        builder.add_edge("writer", "post_guard")
        builder.add_edge("post_guard", END)
        self.graph = builder.compile(checkpointer=checkpointer or MemorySaver())

    def _node(self, name: str, function: Callable[[AgentState], Awaitable[dict[str, Any]]]):
        async def wrapped(state: AgentState) -> dict[str, Any]:
            started = time.perf_counter()
            await self._emit("node_start", name, {})
            try:
                result = await function(state)
            except GraphInterrupt:
                raise
            except Exception as exc:
                duration_ms = round((time.perf_counter() - started) * 1000)
                msg = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                await self._emit("node_end", name, {"duration_ms": duration_ms, "error": msg})
                raise
            duration_ms = round((time.perf_counter() - started) * 1000)
            summary = _summarize_node(name, result)
            if isinstance(result.get("trace"), list) and result["trace"]:
                result["trace"][-1] = {
                    **result["trace"][-1],
                    "step_index": len(result["trace"]),
                    "category": _node_category(name),
                    "duration_ms": duration_ms,
                    "summary": summary,
                    **summary,
                }
            previous = state.get("_last_node", "START")
            edge = {"from": previous, "to": name, "label": _edge_label(previous, name, state)}
            edges = [*state.get("trace_edges", []), edge]
            if name == "post_guard":
                edges.append({"from": "post_guard", "to": "END", "label": None})
            result["trace_edges"] = edges
            result["_last_node"] = name
            await self._emit("node_end", name, {"duration_ms": duration_ms, **summary})
            return result

        return wrapped

    async def _emit(self, event: str, node: str, data: dict[str, Any]) -> None:
        runtime = _require_runtime()
        if runtime.event_callback:
            await _maybe_await(runtime.event_callback(event, node, data))

    async def run(
        self,
        message: str,
        *,
        session_id: int,
        user: AppUser,
        session: AsyncSession,
        retrieval_mode: Literal["auto", "hybrid", "bm25"] = "auto",
        thread_id: str | None = None,
        current_date: str | None = None,
        token_callback: TokenCallback | None = None,
        event_callback: EventCallback | None = None,
    ) -> AgentState:
        initial: AgentState = {
            "thread_id": thread_id or f"session-{session_id}",
            "session_id": session_id,
            "message": message,
            "retrieval_mode": retrieval_mode,
            "current_date": current_date or date.today().isoformat(),
            "user": {"id": user.id, "username": user.username, "role": user.role, "allowed_client_ids": list(user.allowed_client_ids)},
            "repair_count": 0,
            "replan_count": 0,
            "validator_feedback": None,
            "replan_feedback": None,
            "task_results": {},
            "evidence_map": {},
            "answer": "",
            "usage": LLMUsage().model_dump(),
            "trace": [],
            "trace_edges": [],
            "llm_calls": [],
            "context_metrics": {},
            "stable_context_message": "",
            "retrieved_history": [],
            "recent_turns": [],
            "long_term_memories": [],
            "_last_node": "START",
            "guard_flags": [],
        }
        token = _runtime.set(AgentRuntime(session=session, user=user, token_callback=token_callback, event_callback=event_callback))
        try:
            result = await self.graph.ainvoke(
                initial,
                config={"configurable": {"thread_id": initial["thread_id"]}},
            )
            return _with_interrupt_marker(result)
        finally:
            _runtime.reset(token)

    async def resume(
        self,
        thread_id: str,
        resume_payload: dict[str, Any],
        *,
        user: AppUser,
        session: AsyncSession,
        token_callback: TokenCallback | None = None,
        event_callback: EventCallback | None = None,
    ) -> AgentState:
        token = _runtime.set(AgentRuntime(session=session, user=user, token_callback=token_callback, event_callback=event_callback))
        try:
            result = await self.graph.ainvoke(
                Command(resume=resume_payload),
                config={"configurable": {"thread_id": thread_id}},
            )
            return _with_interrupt_marker(result)
        finally:
            _runtime.reset(token)

    async def _load_context(self, state: AgentState) -> dict[str, Any]:
        runtime = _require_runtime()
        session = runtime.session
        rows = list((await session.execute(
            select(ChatMessage)
            .where(ChatMessage.session_id == state["session_id"])
            .order_by(ChatMessage.created_at, ChatMessage.id)
        )).scalars())
        history = [{"id": row.id, "role": row.role, "content": row.content} for row in rows]
        memories = await self.memory_store.list_memories(session, runtime.user.id, active_only=True)
        selection = await self.context_manager.select_context(
            session_id=state["session_id"],
            history=history,
            current_query=state["message"],
            long_term_memories=memories,
            system_and_tools=PLANNER_SYSTEM_PROMPT,
        )
        llm_calls = list(state.get("llm_calls", []))
        usage = _usage(state)
        if selection.summary_llm_call:
            llm_calls = _append_llm_call(llm_calls, selection.summary_llm_call)
            usage = usage + _usage_from_call(selection.summary_llm_call)
        return _updates(
            state,
            "load_context",
            current_date=state.get("current_date") or date.today().isoformat(),
            recent_turns=selection.recent_turns,
            retrieved_history=selection.retrieved_history,
            long_term_memories=selection.long_term_memories,
            stable_context_message=selection.stable_context_message,
            context_metrics=selection.metrics.model_dump(mode="json"),
            llm_calls=llm_calls,
            usage=usage.model_dump(),
        )

    async def _margin_policy_note(self) -> str:
        keys = ("margin_warning_ratio", "margin_liquidation_ratio", "concentration_warning_weight")
        values = await self.policy_service.get_map(_require_runtime().session) if self.policy_service else {}
        thresholds = []
        for key in keys:
            value = values.get(key, DEFAULT_POLICIES[key].value)
            thresholds.append(f"{key}={value:g} ({value * 100:g}%)")
        return (
            f"Active internal risk policy: {', '.join(thresholds)}. Use these thresholds when classifying "
            "observed maintenance margin ratios and portfolio concentration."
        )

    async def _planner(self, state: AgentState) -> dict[str, Any]:
        context = {
            "current_date": state.get("current_date"),
            "user_message": state["message"],
            "retrieved_history": state.get("retrieved_history", []),
            "recent_turns": state.get("recent_turns", []),
            "validator_feedback": state.get("validator_feedback"),
            "replan_feedback": state.get("replan_feedback"),
            "existing_successful_results": [
                {"task_id": task_id, "tool_name": item.get("tool_name"), "status": item.get("status")}
                for task_id, item in state.get("task_results", {}).items()
                if item.get("status") == "success"
            ],
        }
        # Keep Planner isolated from cross-session watched_entity memories (while preserving
        # preference / domain_constraint / summary facts) so off-topic or underspecified
        # queries never silently auto-fill a client_id from long-term memory.
        messages = [{"role": "system", "content": f"{PLANNER_SYSTEM_PROMPT}\n{await self._margin_policy_note()}"}]
        planner_stable = _planner_stable_context(state)
        if planner_stable:
            messages.append({"role": "system", "content": planner_stable})
        messages.append({"role": "user", "content": json.dumps(context, ensure_ascii=False, default=str)})
        payload, usage = await self.llm.chat_json(
            messages,
            model=settings.qwen_planner_model,
            temperature=0.0,
        )
        normalized_payload = _normalize_planner_payload(payload)
        try:
            plan = PlannerOutput.model_validate(normalized_payload)
        except ValidationError as exc:
            plan = PlannerOutput(
                decision="clarify",
                direct_reply="抱歉，当前未能解析出完整的执行计划，请补充或明确您要查询的客户编号、时间范围或业务问题。",
                tasks=[],
            )
            payload = plan.model_dump()
            payload["planner_error"] = str(exc)
        total = _usage(state) + usage
        if state.get("validator_feedback"):
            stage_label = "规划器（校验修复）"
        elif state.get("replan_feedback"):
            stage_label = "规划器（证据重规划）"
        else:
            stage_label = "规划器（初始规划）"
        calls = _append_llm_call(
            state.get("llm_calls", []),
            _llm_call("planner", stage_label, settings.qwen_planner_model, usage),
        )
        return _updates(
            state,
            "planner",
            plan=plan.model_dump(mode="json"),
            validator_feedback=None,
            replan_feedback=None,
            usage=total.model_dump(),
            llm_calls=calls,
        )

    async def _validator(self, state: AgentState) -> dict[str, Any]:
        runtime = _require_runtime()
        plan = PlannerOutput.model_validate(state["plan"])
        if plan.decision != "execute" or not plan.tasks:
            if (
                plan.decision == "no_tool"
                and not plan.tasks
                and not (plan.direct_reply or "").strip()
                and state.get("repair_count", 0) < 1
            ):
                return _updates(
                    state,
                    "validator",
                    validated_tasks=[],
                    validator_feedback=(
                        "Returned decision='no_tool' with empty tasks and empty direct_reply. "
                        "For financial/client/knowledge queries set decision='execute' with valid tasks; "
                        "for refusals or clarifications provide a non-empty Chinese direct_reply."
                    ),
                    repair_count=state.get("repair_count", 0) + 1,
                    validation_route="repair",
                )
            return _updates(state, "validator", validated_tasks=[], validation_route="write")

        errors: list[str] = []
        ids = [task.task_id for task in plan.tasks]
        if len(ids) != len(set(ids)):
            errors.append("task_id values must be unique")
        known_ids = set(ids)
        validated: list[dict[str, Any]] = []
        for task in plan.tasks:
            spec = TOOL_SPEC_BY_NAME.get(task.tool_name)
            if spec is None:
                errors.append(f"{task.task_id}: unknown tool {task.tool_name}")
                await AuditService.record(
                    runtime.session,
                    runtime.user.id,
                    "agent_tool_validate",
                    f"{task.tool_name}:unknown",
                    PolicyDecision.DENY.value,
                    {"task_id": task.task_id, "reason": "unknown_tool"},
                )
                continue
            missing = [dependency for dependency in task.dependencies if dependency not in known_ids]
            if missing:
                errors.append(f"{task.task_id}: unknown dependencies {missing}")
            if task.task_id in task.dependencies:
                errors.append(f"{task.task_id}: task cannot depend on itself")
            try:
                arguments = spec.input_model.model_validate(task.arguments).model_dump(mode="json")
            except ValidationError as exc:
                errors.append(f"{task.task_id}: invalid arguments: {exc}")
                client_id = task.arguments.get("client_id")
                policy = authorize(runtime.user.role, spec.scope, client_id, runtime.user.allowed_client_ids)
                await AuditService.record(
                    runtime.session,
                    runtime.user.id,
                    "agent_tool_validate",
                    f"{task.tool_name}:{client_id or 'public'}",
                    policy.decision.value,
                    {"task_id": task.task_id, "scope": spec.scope, "reason": policy.reason, "schema_valid": False},
                )
                continue
            client_id = arguments.get("client_id")
            policy = authorize(runtime.user.role, spec.scope, client_id, runtime.user.allowed_client_ids)
            await AuditService.record(
                runtime.session,
                runtime.user.id,
                "agent_tool_validate",
                f"{task.tool_name}:{client_id or 'public'}",
                policy.decision.value,
                {"task_id": task.task_id, "scope": spec.scope, "reason": policy.reason},
            )
            status = {
                PolicyDecision.ALLOW: "ready",
                PolicyDecision.REQUIRE_APPROVAL: "needs_approval",
                PolicyDecision.DENY: "forbidden",
            }[policy.decision]
            validated.append({
                "task_id": task.task_id,
                "tool_name": task.tool_name,
                "arguments": arguments,
                "dependencies": task.dependencies,
                "scope": spec.scope,
                "status": status,
                "policy_reason": policy.reason,
            })
        if not _acyclic(plan.tasks):
            errors.append("task dependency graph must be acyclic")

        # Deterministic entity-grounding guard: if any task targets a client_id that was never
        # mentioned in the current query or this session's conversation history, ask the user
        # to clarify instead of silently querying or creating a ticket for a guessed client.
        if not errors:
            ungrounded = _ungrounded_client_ids(validated, state)
            if ungrounded:
                watched_hint = _watched_client_hint(state)
                if any(t["tool_name"] == "create_risk_alert_ticket" for t in validated):
                    clarify_msg = (
                        "创建风险预警工单前，请明确告知目标客户编号（如 `syn-user-xxxx`）以及具体的风险类型和预警事由。"
                        + (f"（如果您是指长期关注的客户 `{watched_hint}`，也请明确确认后再为您提交审批。）" if watched_hint else "")
                    )
                else:
                    clarify_msg = (
                        "当前问题中未指定具体客户编号（如 `syn-user-xxxx`），请告知您要查询哪位客户。"
                        + (f"（如果您是指长期关注的客户 `{watched_hint}`，请确认后我立即为您查询。）" if watched_hint else "")
                    )
                clarify_plan = plan.model_copy(update={
                    "decision": "clarify",
                    "direct_reply": clarify_msg,
                    "tasks": [],
                })
                return _updates(
                    state,
                    "validator",
                    plan=clarify_plan.model_dump(mode="json"),
                    validated_tasks=[],
                    validation_route="write",
                )

        if errors:
            previous_repairs = state.get("repair_count", 0)
            repair_count = previous_repairs + 1
            if previous_repairs < 2:
                return _updates(
                    state,
                    "validator",
                    validated_tasks=validated,
                    validator_feedback="; ".join(errors),
                    repair_count=repair_count,
                    validation_route="repair",
                )
            failed_plan = plan.model_copy(update={
                "decision": "clarify",
                "direct_reply": "I could not validate a safe tool plan. Please clarify the requested entities or dates.",
                "tasks": [],
            })
            return _updates(
                state,
                "validator",
                plan=failed_plan.model_dump(mode="json"),
                validated_tasks=[],
                validator_feedback="; ".join(errors),
                repair_count=repair_count,
                validation_route="write",
            )
        route = "approval" if any(task["status"] == "needs_approval" for task in validated) else "execute"
        return _updates(state, "validator", validated_tasks=validated, validation_route=route)

    async def _human_approval(self, state: AgentState) -> dict[str, Any]:
        runtime = _require_runtime()
        approval_tasks = [
            {
                "task_id": task["task_id"],
                "tool_name": task["tool_name"],
                "arguments": task["arguments"],
                "scope": task["scope"],
                "client_id": task["arguments"].get("client_id"),
                "reason": task.get("policy_reason"),
            }
            for task in state.get("validated_tasks", [])
            if task.get("status") == "needs_approval"
        ]
        if not approval_tasks:
            return _updates(state, "human_approval")

        approval = (await runtime.session.execute(
            select(ApprovalRequest)
            .where(
                ApprovalRequest.thread_id == state["thread_id"],
                ApprovalRequest.status.in_(("pending", "approved", "rejected")),
            )
            .order_by(ApprovalRequest.id.desc())
            .limit(1)
        )).scalar_one_or_none()
        if approval is None:
            approval_type = "risk_action" if any(task["reason"] == "risk_action" for task in approval_tasks) else "privilege_escalation"
            client_ids = sorted({task["client_id"] for task in approval_tasks if task["client_id"]})
            scopes = list(dict.fromkeys(task["scope"] for task in approval_tasks))
            tool_names = list(dict.fromkeys(task["tool_name"] for task in approval_tasks))
            summary = _approval_summary(approval_type, runtime.user, client_ids, tool_names)
            approval = ApprovalRequest(
                requester_id=runtime.user.id,
                scope=",".join(scopes),
                client_id=client_ids[0] if len(client_ids) == 1 else None,
                reason=approval_type,
                status="pending",
                thread_id=state["thread_id"],
                session_id=state["session_id"],
                approval_type=approval_type,
                tool_name=",".join(tool_names),
                arguments_json={"tasks": approval_tasks},
                summary=summary,
            )
            runtime.session.add(approval)
            await runtime.session.flush()
            await AuditService.record(
                runtime.session,
                runtime.user.id,
                "approval_requested",
                f"approval_request:{approval.id}",
                PolicyDecision.REQUIRE_APPROVAL.value,
                {
                    "approval_id": approval.id,
                    "approval_type": approval_type,
                    "summary": summary,
                    "tasks": approval_tasks,
                    "thread_id": state["thread_id"],
                    "session_id": state["session_id"],
                },
            )
            await runtime.session.commit()

        resume_payload = interrupt({
            "approval_id": approval.id,
            "approval_type": approval.approval_type,
            "summary": approval.summary,
            "client_id": approval.client_id,
            "scope": approval.scope,
            "tasks": approval_tasks,
            "thread_id": approval.thread_id,
            "session_id": state["session_id"],
        })
        if not isinstance(resume_payload, dict) or resume_payload.get("decision") not in {"approved", "rejected"}:
            raise ValueError("Invalid approval resume payload")
        if int(resume_payload.get("approval_id", approval.id)) != approval.id:
            raise ValueError("Approval resume payload does not match the interrupted request")

        decision = resume_payload["decision"]
        decision_note = resume_payload.get("decision_note")
        edited_arguments = resume_payload.get("edited_arguments")
        validated_tasks: list[dict[str, Any]] = []
        needs_approval = [task for task in state.get("validated_tasks", []) if task.get("status") == "needs_approval"]
        for task in state.get("validated_tasks", []):
            updated = dict(task)
            if task.get("status") == "needs_approval":
                if decision == "approved":
                    edited = _edited_task_arguments(edited_arguments, task["task_id"], len(needs_approval))
                    if edited is not None:
                        updated["arguments"] = TOOL_SPEC_BY_NAME[task["tool_name"]].input_model.model_validate(edited).model_dump(mode="json")
                    updated["status"] = "ready"
                else:
                    updated["status"] = "rejected_by_approver"
                    updated["policy_reason"] = f"审批已驳回：{decision_note}" if decision_note else "审批已驳回"
            validated_tasks.append(updated)
        return _updates(
            state,
            "human_approval",
            validated_tasks=validated_tasks,
            pending_approval_id=approval.id,
            approval_context={"approval_id": approval.id, "decision": decision, "decision_note": decision_note},
        )

    async def _executor(self, state: AgentState) -> dict[str, Any]:
        runtime = _require_runtime()
        tasks = {task["task_id"]: task for task in state.get("validated_tasks", [])}
        results = dict(state.get("task_results", {}))
        llm_calls = list(state.get("llm_calls", []))
        total_usage = _usage(state)
        completed: set[str] = set()
        new_executions = 0

        for task_id, task in tasks.items():
            if task["status"] != "ready":
                results[task_id] = {
                    "task_id": task_id,
                    "tool_name": task["tool_name"],
                    "arguments": task["arguments"],
                    "status": task["status"],
                    "error": task.get("policy_reason"),
                }
                completed.add(task_id)
                continue
            reusable = _reusable_result(results, task)
            if reusable is not None:
                results[task_id] = {**reusable, "task_id": task_id, "reused": True}
                completed.add(task_id)

        while len(completed) < len(tasks):
            wave = [
                task for task_id, task in tasks.items()
                if task_id not in completed and all(dependency in completed for dependency in task["dependencies"])
            ]
            if not wave:
                break
            runnable: list[dict[str, Any]] = []
            for task in wave:
                failed_dependencies = [
                    dependency for dependency in task["dependencies"]
                    if results.get(dependency, {}).get("status") != "success"
                ]
                if failed_dependencies:
                    results[task["task_id"]] = {
                        "task_id": task["task_id"],
                        "tool_name": task["tool_name"],
                        "arguments": task["arguments"],
                        "status": "skipped_dependency",
                        "error": f"dependencies did not succeed: {failed_dependencies}",
                    }
                else:
                    runnable.append(task)
            if any(task["tool_name"] == "create_risk_alert_ticket" for task in runnable):
                # A risk write opens a savepoint and commits the shared session.
                executed = [await self._execute_task(task, state, runtime.session) for task in runnable]
            else:
                executed = await asyncio.gather(*(self._execute_task(task, state, runtime.session) for task in runnable))
            new_executions += len(executed)
            for item in executed:
                results[item["task_id"]] = item
                data = item.get("data")
                if isinstance(data, dict):
                    for call in data.get("llm_calls", []):
                        llm_calls = _append_llm_call(llm_calls, call)
                        total_usage = total_usage + _usage_from_call(call)
            completed.update(task["task_id"] for task in wave)
        return _updates(
            state,
            "executor",
            task_results=results,
            llm_calls=llm_calls,
            usage=total_usage.model_dump(),
            last_executor_new_tasks=new_executions,
        )

    async def _execute_task(self, task: dict[str, Any], state: AgentState, session: AsyncSession) -> dict[str, Any]:
        transient = (httpx.TimeoutException, httpx.TransportError, TimeoutError, ConnectionError)
        for attempt in range(3):
            try:
                kwargs: dict[str, Any] = {
                    "session": session,
                    "retrieval_mode": state.get("retrieval_mode", "auto"),
                }
                if task["tool_name"] == "create_risk_alert_ticket":
                    kwargs.update(
                        actor_user_id=_require_runtime().user.id,
                        approval_request_id=state.get("approval_context", {}).get("approval_id"),
                        task_key=task["task_id"],
                    )
                data = await self.tools.execute(task["tool_name"], task["arguments"], **kwargs)
                return {
                    "task_id": task["task_id"],
                    "tool_name": task["tool_name"],
                    "arguments": task["arguments"],
                    "status": "success",
                    "data": data,
                    "attempts": attempt + 1,
                }
            except transient as exc:
                if attempt < 2:
                    await asyncio.sleep(0.2 * (2 ** attempt))
                    continue
                error = exc
            except Exception as exc:  # tool failures degrade into evidence, not graph crashes
                error = exc
                break
        return {
            "task_id": task["task_id"],
            "tool_name": task["tool_name"],
            "arguments": task["arguments"],
            "status": "error",
            "error": str(error),
            "attempts": attempt + 1,
        }

    async def _evidence_gate(self, state: AgentState) -> dict[str, Any]:
        results = list(state.get("task_results", {}).values())
        successful = [item for item in results if item.get("status") == "success"]
        blocked = [
            item for item in results
            if item.get("status") in {"needs_approval", "rejected_by_approver", "forbidden", "skipped_dependency"}
        ]
        if not successful:
            reason = "All planned tasks were blocked or no evidence was collected." if blocked else "No tool evidence was collected."
            gate = EvidenceGateOutput(decision="NEED_CLARIFY", reason=reason, missing_evidence=[])
            return _updates(state, "evidence_gate", evidence_gate=gate.model_dump(), evidence_route="write")
        # Short-circuit replanning when the latest executor pass added no new tool calls or global LLM budget is reached.
        if state.get("replan_count", 0) > 0 and state.get("last_executor_new_tasks", 1) == 0:
            gate = EvidenceGateOutput(
                decision="SUFFICIENT",
                reason="Replan produced no new tool executions beyond existing results; proceeding to writer.",
                missing_evidence=[],
            )
            return _updates(state, "evidence_gate", evidence_gate=gate.model_dump(), evidence_route="write")
        if len(state.get("llm_calls", [])) >= MAX_LLM_CALLS_BEFORE_WRITE:
            gate = EvidenceGateOutput(
                decision="SUFFICIENT",
                reason="Reached per-turn LLM call budget ceiling; proceeding to writer with collected evidence.",
                missing_evidence=[],
            )
            return _updates(state, "evidence_gate", evidence_gate=gate.model_dump(), evidence_route="write")
        compact = [
            {
                "task_id": item["task_id"],
                "tool_name": item["tool_name"],
                "summary": _compact_for_gate(item.get("data")),
            }
            for item in successful
        ]
        payload, usage = await self.llm.chat_json(
            [
                {
                    "role": "system",
                    "content": (
                        "Verify evidence before writing. Return one JSON object with decision "
                        "(SUFFICIENT, NEED_REPLAN, or NEED_CLARIFY), reason, and missing_evidence (list of strings). "
                        "CRITICAL: If a database/client tool succeeded and returned empty records (e.g. total=0, records=[], not found), "
                        "that is a DEFINITIVE factual result, NOT missing evidence — return SUFFICIENT so the writer can honestly report no records found. "
                        "Only return NEED_REPLAN when a DIFFERENT required tool or distinct source_type was omitted."
                    ),
                },
                {"role": "user", "content": json.dumps({"question": state["message"], "evidence": compact}, ensure_ascii=False, default=str)},
            ],
            model=settings.qwen_fast_model,
            temperature=0.0,
        )
        gate = EvidenceGateOutput.model_validate(payload)
        total = _usage(state) + usage
        calls = _append_llm_call(
            state.get("llm_calls", []),
            _llm_call("evidence_gate", "证据充分性校验", settings.qwen_fast_model, usage),
        )
        if gate.decision == "NEED_REPLAN" and state.get("replan_count", 0) < 2:
            summary = f"{gate.reason}; missing={gate.missing_evidence}; preserve and reuse existing successful results"
            return _updates(
                state,
                "evidence_gate",
                evidence_gate=gate.model_dump(),
                evidence_route="replan",
                replan_feedback=summary,
                replan_count=state.get("replan_count", 0) + 1,
                usage=total.model_dump(),
                llm_calls=calls,
            )
        return _updates(
            state,
            "evidence_gate",
            evidence_gate=gate.model_dump(),
            evidence_route="write",
            usage=total.model_dump(),
            llm_calls=calls,
        )

    async def _writer(self, state: AgentState) -> dict[str, Any]:
        evidence_map: dict[str, Any] = {}
        counter = 1
        for task_id, result in state.get("task_results", {}).items():
            if result.get("status") != "success":
                continue
            evidence_id = f"E{counter}"
            data = result.get("data")
            summary_data = data
            if result.get("tool_name", "").startswith("search_") and isinstance(data, dict):
                summary_data = {key: value for key, value in data.items() if key != "chunks"}
            evidence_map[evidence_id] = {
                "task_id": task_id,
                "tool_name": result.get("tool_name"),
                "kind": "tool_result",
                "content": summary_data,
            }
            counter += 1
            if result.get("tool_name", "").startswith("search_") and isinstance(data, dict):
                for chunk in data.get("chunks", []):
                    evidence_id = f"E{counter}"
                    evidence_map[evidence_id] = {
                        "task_id": task_id,
                        "tool_name": result.get("tool_name"),
                        "kind": "rag_chunk",
                        "chunk_id": chunk.get("chunk_id", chunk.get("id")),
                        "title": chunk.get("title"),
                        "content": chunk.get("content"),
                        "metadata": chunk.get("metadata", {}),
                    }
                    counter += 1

        plan = PlannerOutput.model_validate(state["plan"])
        if plan.decision != "execute" and plan.direct_reply:
            answer = plan.direct_reply
            runtime = _require_runtime()
            if runtime.token_callback:
                await _maybe_await(runtime.token_callback(answer))
            return _updates(state, "writer", answer=answer, evidence_map=evidence_map)

        blocked = [
            {"task_id": item.get("task_id"), "status": item.get("status"), "reason": item.get("error")}
            for item in state.get("task_results", {}).values()
            if item.get("status") != "success"
        ]
        prompt = {
            "question": state["message"],
            "current_date": state.get("current_date"),
            "retrieved_history": state.get("retrieved_history", []),
            "recent_turns": state.get("recent_turns", []),
            "evidence_map": evidence_map,
            "blocked_or_failed_tasks": blocked,
            "evidence_gate": state.get("evidence_gate", {}),
            "instructions": "Answer only from evidence. Cite factual claims with [E1], [E2]. Explain unavailable evidence without inventing it.",
        }
        answer_parts: list[str] = []
        total = _usage(state)
        writer_usage = LLMUsage()
        messages = [{"role": "system", "content": f"{WRITER_SYSTEM_PROMPT}\n{await self._margin_policy_note()}"}]
        if state.get("stable_context_message"):
            messages.append({"role": "system", "content": state["stable_context_message"]})
        messages.append({"role": "user", "content": json.dumps(prompt, ensure_ascii=False, default=str)})
        async for chunk in self.llm.chat_stream(
            messages,
            model=settings.qwen_writer_model,
            temperature=0.2,
        ):
            if chunk.delta:
                answer_parts.append(chunk.delta)
                runtime = _require_runtime()
                if runtime.token_callback:
                    await _maybe_await(runtime.token_callback(chunk.delta))
            if chunk.usage:
                total = total + chunk.usage
                writer_usage = writer_usage + chunk.usage
        calls = _append_llm_call(
            state.get("llm_calls", []),
            _llm_call("writer", "答案生成", settings.qwen_writer_model, writer_usage),
        )
        return _updates(
            state,
            "writer",
            answer="".join(answer_parts),
            evidence_map=evidence_map,
            usage=total.model_dump(),
            llm_calls=calls,
        )

    async def _post_guard(self, state: AgentState) -> dict[str, Any]:
        answer = state.get("answer", "")
        evidence_ids = set(state.get("evidence_map", {}))
        referenced = set(re.findall(r"\[(E\d+)\]", answer))
        invalid = sorted(referenced - evidence_ids)
        flags: list[dict[str, Any]] = []
        if invalid:
            invalid_set = set(invalid)
            answer = re.sub(r"\[(E\d+)\]", lambda match: "" if match.group(1) in invalid_set else match.group(0), answer)
            flags.append({"type": "invalid_evidence_ids", "ids": invalid})

        advice = re.search(r"(?:you\s+(?:should|must)\s+(?:buy|sell)|建议(?:立即)?(?:买入|卖出)|必须(?:买入|卖出))", answer, re.IGNORECASE)
        guarantee = re.search(r"(?:guaranteed?\s+(?:return|profit)|稳赚不赔|保证(?:收益|盈利)|无风险收益)", answer, re.IGNORECASE)
        if advice:
            flags.append({"type": "direct_investment_advice"})
        if guarantee:
            flags.append({"type": "guaranteed_return_claim"})
        if advice or guarantee:
            disclaimer = "This information is for reference only and is not personalized investment advice or a guarantee of returns."
            if disclaimer not in answer:
                answer = f"{answer.rstrip()}\n\n{disclaimer}"
        return _updates(state, "post_guard", answer=answer, guard_flags=flags)


def _require_runtime() -> AgentRuntime:
    runtime = _runtime.get()
    if runtime is None:
        raise RuntimeError("agent runtime is not bound")
    return runtime


async def _maybe_await(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


def _usage(state: AgentState) -> LLMUsage:
    return LLMUsage.model_validate(state.get("usage", {}))


def _usage_from_call(call: dict[str, Any]) -> LLMUsage:
    return LLMUsage(
        prompt_tokens=int(call.get("prompt_tokens", 0) or 0),
        completion_tokens=int(call.get("completion_tokens", 0) or 0),
        cached_tokens=int(call.get("cached_tokens", 0) or 0),
        latency_ms=int(call.get("latency_ms", 0) or 0),
    )


def _llm_call(stage: str, stage_label: str, model: str, usage: LLMUsage) -> dict[str, Any]:
    return {
        "stage": stage,
        "stage_label": stage_label,
        "model": model,
        "prompt_tokens": usage.prompt_tokens,
        "completion_tokens": usage.completion_tokens,
        "cached_tokens": usage.cached_tokens,
        "cache_hit_rate": round(usage.cached_tokens / usage.prompt_tokens, 4) if usage.prompt_tokens else 0.0,
        "latency_ms": usage.latency_ms,
    }


def _append_llm_call(calls: list[dict[str, Any]], call: dict[str, Any]) -> list[dict[str, Any]]:
    normalized = {
        "call_index": len(calls) + 1,
        "stage": str(call.get("stage", "unknown")),
        "stage_label": str(call.get("stage_label", call.get("stage", "unknown"))),
        "model": str(call.get("model", "")),
        "prompt_tokens": int(call.get("prompt_tokens", 0) or 0),
        "completion_tokens": int(call.get("completion_tokens", 0) or 0),
        "cached_tokens": int(call.get("cached_tokens", 0) or 0),
        "cache_hit_rate": float(call.get("cache_hit_rate", 0.0) or 0.0),
        "latency_ms": int(call.get("latency_ms", 0) or 0),
    }
    return [*calls, normalized]


def _updates(state: AgentState, node: str, **values: Any) -> dict[str, Any]:
    trace = [*state.get("trace", []), {"node": node}]
    return {**values, "trace": trace}


def _with_interrupt_marker(result: dict[str, Any]) -> AgentState:
    interrupts = result.get("__interrupt__", ())
    if not interrupts:
        return result
    first = interrupts[0]
    payload = first.value if hasattr(first, "value") else first
    if result.get("_last_node") == "validator" and result.get("validation_route") == "approval":
        trace = [
            *result.get("trace", []),
            {
                "step_index": len(result.get("trace", [])) + 1,
                "node": "human_approval",
                "category": "hitl",
                "duration_ms": 0,
                "summary": {"status": "pending"},
                "status": "pending",
            },
        ]
        edges = [
            *result.get("trace_edges", []),
            {"from": "validator", "to": "human_approval", "label": "approval"},
        ]
        return {**result, "trace": trace, "trace_edges": edges, "interrupted": True, "interrupt_payload": payload}
    return {**result, "interrupted": True, "interrupt_payload": payload}


def _edited_task_arguments(
    edited_arguments: dict[str, Any] | None,
    task_id: str,
    approval_task_count: int,
) -> dict[str, Any] | None:
    if not edited_arguments:
        return None
    keyed = edited_arguments.get(task_id)
    if isinstance(keyed, dict):
        return keyed
    if approval_task_count == 1:
        return edited_arguments
    return None


def _approval_summary(
    approval_type: str,
    user: AppUser,
    client_ids: list[str],
    tool_names: list[str],
) -> str:
    role_name = {"advisor": "投顾", "compliance": "合规人员", "admin": "管理员"}.get(user.role, user.role)
    clients = "、".join(client_ids) if client_ids else "相关客户"
    if approval_type == "risk_action":
        return f"{role_name} {user.username} 申请为客户 {clients} 生成风险预警工单"
    labels = {
        "get_customer_context": "客户画像",
        "get_margin_account": "两融数据",
        "get_portfolio_positions": "持仓数据",
        "get_portfolio_analytics": "投资组合分析",
    }
    operations = "与".join(dict.fromkeys(labels.get(name, name) for name in tool_names))
    return f"{role_name} {user.username} 申请跨户查看客户 {clients} 的{operations}"


def _summarize_node(name: str, result: dict[str, Any]) -> dict[str, Any]:
    if name == "load_context":
        metrics = result.get("context_metrics", {})
        return {
            "history_turns": metrics.get("total_history_turns", 0),
            "selected_tokens": metrics.get("selected_history_tokens", 0),
            "memory_count": metrics.get("long_term_memory_count", 0),
        }
    if name == "planner" and isinstance(result.get("plan"), dict):
        plan = result["plan"]
        tools = [t.get("tool_name") for t in plan.get("tasks", []) if isinstance(t, dict)]
        return {"decision": plan.get("decision"), "tools": tools}
    if name == "validator":
        tasks = result.get("validated_tasks", [])
        blocked = [t.get("tool_name") for t in tasks if isinstance(t, dict) and t.get("status") != "ready"]
        return {"route": result.get("validation_route"), "ready_count": len(tasks) - len(blocked), "blocked_tools": blocked}
    if name == "executor" and isinstance(result.get("task_results"), dict):
        items = list(result["task_results"].values())
        ok = sum(1 for i in items if i.get("status") == "success")
        blocked = sum(1 for i in items if i.get("status") in {"needs_approval", "rejected_by_approver", "forbidden"})
        failed = sum(1 for i in items if i.get("status") == "error")
        return {"total": len(items), "success": ok, "blocked": blocked, "failed": failed}
    if name == "evidence_gate" and isinstance(result.get("evidence_gate"), dict):
        gate = result["evidence_gate"]
        return {"decision": gate.get("decision"), "route": result.get("evidence_route")}
    if name == "writer":
        return {"evidence_count": len(result.get("evidence_map", {})), "chars": len(result.get("answer", ""))}
    if name == "post_guard":
        return {"guard_flags": len(result.get("guard_flags", []))}
    return {}


def _node_category(name: str) -> str:
    return {
        "load_context": "context",
        "planner": "llm",
        "validator": "control",
        "human_approval": "hitl",
        "executor": "tool",
        "evidence_gate": "llm",
        "writer": "llm",
        "post_guard": "control",
    }.get(name, "control")


def _edge_label(previous: str, current: str, state: AgentState) -> str | None:
    if previous == "validator":
        return state.get("validation_route")
    if previous == "evidence_gate":
        return state.get("evidence_route")
    if previous == "human_approval":
        return state.get("approval_context", {}).get("decision")
    return None


def _acyclic(tasks: list[Any]) -> bool:
    graph = {task.task_id: list(task.dependencies) for task in tasks}
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(node: str) -> bool:
        if node in visiting:
            return False
        if node in visited:
            return True
        visiting.add(node)
        for dependency in graph.get(node, []):
            if dependency in graph and not visit(dependency):
                return False
        visiting.remove(node)
        visited.add(node)
        return True

    return all(visit(node) for node in graph)


def _reusable_result(results: dict[str, dict[str, Any]], task: dict[str, Any]) -> dict[str, Any] | None:
    direct = results.get(task["task_id"])
    if direct and direct.get("status") == "success" and direct.get("tool_name") == task["tool_name"] and direct.get("arguments") == task["arguments"]:
        return direct
    for result in results.values():
        if result.get("status") == "success" and result.get("tool_name") == task["tool_name"] and result.get("arguments") == task["arguments"]:
            return result
    return None


def _compact_for_gate(data: Any, *, max_chars: int = 900) -> Any:
    """Compress verbose tool payloads so evidence_gate stays fast and bounded."""
    if isinstance(data, dict):
        if "chunks" in data and isinstance(data["chunks"], list):
            chunks = data["chunks"]
            return {
                "retrieval_mode": data.get("retrieval_mode"),
                "attempts": data.get("attempts"),
                "sufficient": data.get("sufficient"),
                "chunk_count": len(chunks),
                "chunks_preview": [
                    {
                        "id": c.get("chunk_id", c.get("id")),
                        "title": c.get("title"),
                        "snippet": str(c.get("content", ""))[:160],
                    }
                    for c in chunks[:5]
                ],
            }
        compact: dict[str, Any] = {}
        for key, value in data.items():
            if isinstance(value, list) and len(value) > 4:
                compact[key] = {
                    "count": len(value),
                    "first": value[0],
                    "last": value[-1],
                }
            else:
                compact[key] = value
        serialized = json.dumps(compact, ensure_ascii=False, default=str)
        if len(serialized) <= max_chars:
            return compact
        return serialized[:max_chars] + "...(truncated)"
    serialized = json.dumps(data, ensure_ascii=False, default=str)
    return data if len(serialized) <= max_chars else serialized[:max_chars] + "...(truncated)"


def _planner_stable_context(state: AgentState) -> str:
    """Strip watched_entity lines from Planner's stable context to prevent implicit client auto-fill."""
    raw = str(state.get("stable_context_message") or "")
    if not raw:
        return ""
    kept = [line for line in raw.splitlines() if "[watched_entity]" not in line]
    text = "\n".join(kept).strip()
    if text in {"STABLE_LONG_TERM_MEMORIES:", "STABLE_CONTEXT:"}:
        return ""
    return text


def _ungrounded_client_ids(validated_tasks: list[dict[str, Any]], state: AgentState) -> list[str]:
    """Return client_ids planned by the LLM that do not appear in the current message or session turns."""
    raw_message = str(state.get("message", "")).strip()
    haystack_parts = [raw_message]
    for turn in state.get("recent_turns", []):
        if isinstance(turn, dict):
            haystack_parts.append(str(turn.get("content", "")))
    for turn in state.get("retrieved_history", []):
        if isinstance(turn, dict):
            haystack_parts.append(str(turn.get("content", "")))
    haystack = "\n".join(haystack_parts).lower()

    memory_text = "\n".join(
        str(item.get("content", "")) if isinstance(item, dict) else str(item)
        for item in state.get("long_term_memories", [])
    ).lower()
    is_substantive_query = len(raw_message) >= 10 or bool(re.search(r"[\u4e00-\u9fff]{3,}", raw_message))

    missing: list[str] = []
    for task in validated_tasks:
        cid = task.get("arguments", {}).get("client_id")
        if not isinstance(cid, str) or not cid.strip():
            continue
        cid_lower = cid.strip().lower()
        if cid_lower in haystack:
            continue
        # Accept colloquial numeric shorthand such as "0001" for "syn-user-0001".
        match = re.search(r"(\d{3,})$", cid_lower)
        if match and re.search(rf"(?<!\d){re.escape(match.group(1))}(?!\d)", haystack):
            continue
        if is_substantive_query or cid_lower in memory_text:
            if cid not in missing:
                missing.append(cid)
    return missing


def _watched_client_hint(state: AgentState) -> str | None:
    for item in state.get("long_term_memories", []):
        content = str(item.get("content", "")) if isinstance(item, dict) else str(item)
        match = re.search(r"syn-user-\d+", content, re.IGNORECASE)
        if match:
            return match.group(0)
    return None


def _normalize_planner_payload(payload: Any) -> Any:
    """Coerce minor LLM JSON quirks (bare tasks, missing defaults, duplicates) before strict Pydantic validation."""
    if not isinstance(payload, dict):
        return payload
    out = dict(payload)
    # Recover if LLM returned a bare single-task object without the outer envelope.
    if ("tool_name" in out or "tool" in out) and "tasks" not in out:
        out = {
            "extracted_entities": {},
            "decision": "execute",
            "direct_reply": None,
            "tasks": [out],
        }
    if out.get("extracted_entities") is None or not isinstance(out.get("extracted_entities"), dict):
        out["extracted_entities"] = {}
    raw_tasks = out.get("tasks")
    if raw_tasks is None:
        raw_tasks = out.get("tool_calls") or out.get("plan") or []
    elif isinstance(raw_tasks, dict):
        raw_tasks = [raw_tasks]
    normalized_tasks: list[dict[str, Any]] = []
    seen_signatures: set[str] = set()
    if isinstance(raw_tasks, list):
        for idx, item in enumerate(raw_tasks, start=1):
            if not isinstance(item, dict):
                continue
            task = dict(item)
            if not task.get("task_id"):
                task["task_id"] = f"t{idx}"
            if not task.get("tool_name") and task.get("tool"):
                task["tool_name"] = task.pop("tool")
            if task.get("arguments") is None:
                task["arguments"] = {}
            deps = task.get("dependencies")
            if deps is None:
                task["dependencies"] = []
            elif isinstance(deps, str):
                task["dependencies"] = [deps] if deps.strip() else []
            # Deduplicate identical tool_name + arguments and cap per-plan task count.
            sig = json.dumps({"tool": task.get("tool_name"), "args": task.get("arguments")}, ensure_ascii=False, sort_keys=True, default=str)
            if sig in seen_signatures:
                continue
            seen_signatures.add(sig)
            normalized_tasks.append(task)
            if len(normalized_tasks) >= MAX_TASKS_PER_PLAN:
                break
    out["tasks"] = normalized_tasks
    if out.get("decision") not in {"execute", "clarify", "no_tool"}:
        out["decision"] = "execute" if normalized_tasks else "no_tool"
    elif out.get("decision") == "no_tool" and normalized_tasks:
        out["decision"] = "execute"
    return out
