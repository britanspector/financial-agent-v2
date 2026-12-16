"""In-process trace collection and local database persistence."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

import httpx
from langgraph.errors import GraphInterrupt
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import AgentObservation, AgentTrace, AppUser
from app.services.policy_service import PolicyService

logger = logging.getLogger(__name__)

_active_collector: ContextVar[TraceCollector | None] = ContextVar("active_trace_collector", default=None)
_active_parent_obs_id: ContextVar[str | None] = ContextVar("active_parent_observation_id", default=None)
_active_prompt: ContextVar[tuple[str, int] | None] = ContextVar("active_trace_prompt", default=None)

MAX_TEXT = 16_000
MAX_PAYLOAD_BYTES = 96_000
_REDACTED = "[redacted]"
_TRUNCATED = "… [truncated]"
_SECRET_KEY = re.compile(
    r"^(?:authorization|proxy.authorization|cookie|set.cookie|(?:.*[_.-])?"
    r"(?:api[_. -]?key|access[_. -]?token|refresh[_. -]?token|auth[_. -]?token|token|password|secret|"
    r"client[_. -]?secret|private[_. -]?key|credentials))$", re.IGNORECASE,
)
_SECRET_TEXT = re.compile(
    r"\b(?:authorization|proxy-authorization|cookie|set-cookie)\s*:\s*[^\r\n]+"
    r"|\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/\-=]+"
    r"|\b(?:sk-(?:proj-)?|gh[pousr]_|github_pat_|xox[baprs]-)[A-Za-z0-9_\-]+"
    r"|\b(?:authorization|(?:set[-_ ]?)?cookie|api[-_ ]?key|(?:access[-_ ]?|refresh[-_ ]?)?token|password|secret)"
    r"""["']?\s*[:=]\s*(?:"[^"]*"|'[^']*'|[^\s,;}\]]+)""",
    re.IGNORECASE,
)


def _short_text(value: str, limit: int) -> str:
    # Redact before applying the final limit so a truncated credential stays masked.
    prefix = value[:max(limit, MAX_TEXT) * 2]
    redacted = _SECRET_TEXT.sub(_REDACTED, prefix).replace("\x00", "\ufffd")
    redacted = redacted.encode("utf-8", errors="replace").decode()
    if len(redacted) > limit or len(value) > len(prefix):
        return redacted[:limit - len(_TRUNCATED)] + _TRUNCATED
    return redacted


def sanitize_payload(value: Any) -> Any:
    remaining = MAX_PAYLOAD_BYTES

    def visit(item: Any, depth: int) -> Any:
        nonlocal remaining
        remaining -= 16
        if depth > 12 or remaining <= 0:
            return _TRUNCATED
        if item is None or isinstance(item, (bool, int)):
            return item
        if isinstance(item, float):
            return item if math.isfinite(item) else None
        if isinstance(item, Mapping):
            result = {}
            for key, child in item.items():
                if remaining <= 0:
                    result["__truncated__"] = True
                    break
                cleaned = _short_text(str(key), 200)
                remaining -= len(cleaned.encode("utf-8", errors="replace"))
                result[cleaned] = _REDACTED if _SECRET_KEY.fullmatch(str(key)) else visit(child, depth + 1)
            return result
        if isinstance(item, (list, tuple)):
            result = []
            for child in item:
                if remaining <= 0:
                    result.append(_TRUNCATED)
                    break
                result.append(visit(child, depth + 1))
            return result
        cleaned = _short_text(str(item), min(MAX_TEXT, max(32, remaining // 4)))
        remaining -= len(cleaned.encode())
        return cleaned

    try:
        cleaned = visit(value, 0)
        if len(json.dumps(cleaned)) <= MAX_PAYLOAD_BYTES:
            return cleaned
    except Exception:
        return "[unavailable]"
    return {"__truncated__": True}


def get_active_collector() -> TraceCollector | None:
    return _active_collector.get()


def trace_span(name: str, **kwargs: Any):
    collector = get_active_collector()
    return collector.span(name, **kwargs) if collector is not None else nullcontext()


@contextmanager
def trace_prompt(name: str, version: int) -> Iterator[None]:
    if (collector := get_active_collector()) is not None:
        collector.record_prompt_version(name, version)
    token = _active_prompt.set((name, version))
    try:
        yield
    finally:
        _active_prompt.reset(token)


def actual_route(state: dict[str, Any]) -> str:
    if state.get("approval_disposition") == "blocked_after_rejection":
        return "approval:privilege_escalation"
    if state.get("interrupted"):
        payload = state.get("interrupt_payload") or {}
        return f"approval:{payload.get('approval_type', 'unknown')}"
    plan = state.get("plan") or {}
    decision = plan.get("decision")
    if decision in {"no_tool", "clarify"}:
        return str(decision)
    if state.get("validation_route") == "approval":
        return "approval:unknown"
    return "execute" if plan.get("tasks") or state.get("task_results") else "no_tool"


class TraceCollector:
    """Activate around one execution so its asynchronous work inherits the trace."""

    def __init__(
        self, source: str, name: str, *, capture_payloads: bool = True,
        user: AppUser | None = None, input_preview: str = "",
        metadata: dict[str, Any] | None = None, tags: list[str] | None = None,
        session_id: int | None = None, thread_id: str | None = None,
        approval_request_id: int | None = None, eval_run_id: int | None = None, user_role: str | None = None,
    ) -> None:
        self.trace_id = uuid4().hex
        self.capture_payloads = capture_payloads
        self.started_at = datetime.now(timezone.utc)
        self._started = time.perf_counter()
        self.observations: list[AgentObservation] = []
        self._stages: dict[str, str | None] = {}
        self.status = "running"
        self.error_message: str | None = None
        self.output_preview = ""
        self.guard_flag_count = 0
        self.prompt_versions: dict[str, int] = {}
        self.metadata = {**(metadata or {}), "capture_payloads": capture_payloads}
        self._links: dict[str, Any] = {
            "session_id": session_id, "thread_id": thread_id,
            "approval_request_id": approval_request_id, "eval_run_id": eval_run_id, "user_role": user_role,
        }
        self.attach_user(user)
        self.source = source
        self.name = name
        self.input_preview = input_preview
        self.tags = tags or []

    @classmethod
    async def start(
        cls, source: str, name: str, *, session: AsyncSession,
        policy_service: PolicyService | None = None, **kwargs: Any,
    ) -> TraceCollector:
        collector = cls(source, name, **kwargs)
        await collector.load_capture_policy(session, policy_service)
        return collector

    async def load_capture_policy(self, session: AsyncSession, policy_service: PolicyService | None) -> None:
        capture = True
        if policy_service is not None:
            try:
                async with session.begin_nested():
                    capture = await policy_service.get_value(session, "trace_capture_payloads", True) is True
            except Exception as exc:
                logger.warning("Trace capture policy unavailable (%s)", type(exc).__name__)
                capture = False
        self.capture_payloads = capture
        self.metadata["capture_payloads"] = capture

    def attach_user(self, user: AppUser | None) -> None:
        if user is not None:
            self._links.update(user_id=user.id, username=user.username, user_role=user.role)

    @contextmanager
    def activate(self) -> Iterator[TraceCollector]:
        token = _active_collector.set(self)
        parent_token = _active_parent_obs_id.set(None)
        try:
            yield self
        finally:
            _active_parent_obs_id.reset(parent_token)
            _active_collector.reset(token)

    def _observation(self, obs_type: str, name: str, stage: str | None, metadata: dict | None, **values: Any) -> AgentObservation:
        parent = _active_parent_obs_id.get() if get_active_collector() is self else None
        stage = stage or (self._stages.get(parent) if parent else None)
        values.setdefault("status", "ok")
        values.setdefault("level", "DEFAULT")
        observation = AgentObservation(
            trace_id=self.trace_id,
            observation_id=uuid4().hex,
            parent_observation_id=parent,
            obs_type=obs_type,
            name=_short_text(name, 120),
            stage=_short_text(stage, 80) if stage is not None else None,
            sequence=len(self.observations),
            start_offset_ms=self._elapsed_ms(),
            started_at=datetime.now(timezone.utc),
            metadata_json=_safe_metadata(metadata or {}),
            **values,
        )
        self.observations.append(observation)
        self._stages[observation.observation_id] = observation.stage
        return observation

    def _elapsed_ms(self) -> int:
        return round((time.perf_counter() - self._started) * 1000)

    @contextmanager
    def _measure(self, observation: AgentObservation) -> Iterator[AgentObservation]:
        started = time.perf_counter()
        try:
            yield observation
        except (GraphInterrupt, asyncio.CancelledError, GeneratorExit):
            observation.status = "interrupted"
            observation.level = "WARNING"
            raise
        except Exception as exc:
            observation.status = "error"
            observation.level = "ERROR"
            observation.error_message = self._error_text(exc)
            raise
        finally:
            observation.duration_ms = round((time.perf_counter() - started) * 1000)
            observation.ended_at = datetime.now(timezone.utc)
            if observation.obs_type == "generation" and not self.capture_payloads:
                observation.input_json = observation.output_json = None
            else:
                observation.output_json = sanitize_payload(observation.output_json)

    @contextmanager
    def span(self, name: str, *, stage: str | None = None, input_data: Any = None, metadata: dict | None = None):
        observation = self._observation("span", name, stage, metadata, input_json=sanitize_payload(input_data))
        token = _active_parent_obs_id.set(observation.observation_id)
        try:
            with self._measure(observation):
                yield observation
        finally:
            _active_parent_obs_id.reset(token)

    def generation(
        self, name: str, *, stage: str | None = None, requested_model: str | None = None, model: str | None = None,
        attempt_index: int = 0, is_fallback: bool = False, input_data: Any = None, metadata: dict | None = None,
    ):
        if (prompt := _active_prompt.get()) is not None:
            metadata = {**(metadata or {}), "prompt_name": prompt[0], "prompt_version": prompt[1]}
        observation = self._observation(
            "generation", name, stage, metadata,
            requested_model=_short_text(requested_model, 100) if requested_model else None,
            model=_short_text(model, 100) if model else None,
            attempt_index=attempt_index, is_fallback=is_fallback, status="fallback" if is_fallback else "ok",
            input_json=sanitize_payload(input_data) if self.capture_payloads else None,
        )
        return self._measure(observation)

    def event(self, name: str, *, level: str = "DEFAULT", metadata: dict | None = None) -> None:
        observation = self._observation("event", name, None, metadata, level=level, duration_ms=0)
        observation.ended_at = observation.started_at

    def record_prompt_version(self, name: str, version: int) -> None:
        self.prompt_versions[name] = version

    def apply_state(self, state: dict[str, Any]) -> None:
        pending = bool(state.get("interrupted"))
        self.status = "pending_approval" if pending else "completed"
        self.output_preview = state.get("answer") or ""
        self.input_preview = state.get("message") or self.input_preview
        self.guard_flag_count = len(state.get("guard_flags") or [])
        self.metadata["route"] = state.get("validation_route")
        self.metadata["actual_route"] = actual_route(state)
        self.metadata["guard_flags"] = state.get("guard_flags") or []
        self.metadata["evidence_ids"] = list(state.get("evidence_map") or {})
        if state.get("current_date"):
            self.metadata["current_date"] = state["current_date"]
        if self.source != "eval" and state.get("session_id") is not None:
            self._links["session_id"] = state["session_id"]
        if state.get("thread_id"):
            self._links["thread_id"] = state["thread_id"]
        approval = state.get("interrupt_payload") if pending else state.get("approval_context")
        if isinstance(approval, dict) and approval.get("approval_id") is not None:
            self._links["approval_request_id"] = approval["approval_id"]

    def fail(self, error: Exception) -> None:
        self.status = "error"
        self.error_message = self._error_text(error)

    def _error_text(self, error: Exception) -> str:
        if self.capture_payloads:
            return _short_text(f"{type(error).__name__}: {error}", 1000)
        if isinstance(error, httpx.HTTPStatusError):
            return f"HTTPStatusError: {error.response.status_code}"
        return type(error).__name__

    async def persist(
        self, session_or_factory: AsyncSession | async_sessionmaker[AsyncSession], *,
        message_id: int | None = None, eval_case_result_id: int | None = None,
    ) -> None:
        """Use a savepoint in a caller transaction, or a dedicated transaction with a factory."""
        try:
            generations = [obs for obs in self.observations if obs.obs_type == "generation"]
            prompt = sum(obs.prompt_tokens or 0 for obs in generations)
            cached = sum(obs.cached_tokens or 0 for obs in generations)
            links = dict(self._links)
            for field, limit in (("thread_id", 120), ("username", 100), ("user_role", 30)):
                if links.get(field) is not None:
                    links[field] = _short_text(links[field], limit)
            row = AgentTrace(
                trace_id=self.trace_id, source=self.source, status=self.status, name=_short_text(self.name, 120),
                input_preview=_short_text(self.input_preview, 500), output_preview=_short_text(self.output_preview, 500),
                total_latency_ms=self._elapsed_ms(), llm_latency_ms=sum(obs.duration_ms or 0 for obs in generations),
                llm_call_count=len(generations), fallback_count=sum(bool(obs.is_fallback) for obs in generations),
                guard_flag_count=self.guard_flag_count, prompt_tokens=prompt,
                completion_tokens=sum(obs.completion_tokens or 0 for obs in generations), cached_tokens=cached,
                cache_hit_rate=cached / prompt if prompt else 0.0,
                models_used_json=list(dict.fromkeys(obs.model for obs in generations if obs.model)),
                prompt_versions_json=self.prompt_versions.copy(),
                tags_json=[_short_text(tag, 120) for tag in self.tags[:100]], metadata_json=_safe_metadata(self.metadata),
                error_message=self.error_message, started_at=self.started_at, ended_at=datetime.now(timezone.utc),
                created_at=self.started_at, message_id=message_id, eval_case_result_id=eval_case_result_id, **links,
            )
            if isinstance(session_or_factory, AsyncSession):
                async with session_or_factory.begin_nested():
                    session_or_factory.add_all([row, *self.observations])
                    await session_or_factory.flush()
            else:
                async with session_or_factory.begin() as session:
                    session.add_all([row, *self.observations])
        except Exception as exc:
            logger.warning("Could not persist trace %s (%s)", self.trace_id, type(exc).__name__)


def _safe_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    value = sanitize_payload(metadata)
    return value if isinstance(value, dict) else {"payload": value}


async def cleanup_expired_traces(session: AsyncSession, retention_days: int) -> tuple[int, int]:
    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
    expired = select(AgentTrace.trace_id).where(AgentTrace.created_at < cutoff)
    observations = await session.execute(delete(AgentObservation).where(AgentObservation.trace_id.in_(expired)))
    traces = await session.execute(delete(AgentTrace).where(AgentTrace.created_at < cutoff))
    return traces.rowcount, observations.rowcount
