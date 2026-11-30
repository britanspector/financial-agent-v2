"""Cross-session durable memory persistence and best-effort extraction."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.models import UserMemory

logger = logging.getLogger(__name__)

MEMORY_CATEGORIES = {
    "preference",
    "watched_entity",
    "domain_constraint",
    "risk_note",
}


class MemoryStoreService:
    """User-scoped CRUD operations over the ``user_memories`` namespace."""

    @staticmethod
    async def list_memories(
        session: AsyncSession,
        user_id: int,
        category: str | None = None,
        active_only: bool = True,
    ) -> list[UserMemory]:
        query = select(UserMemory).where(UserMemory.user_id == user_id)
        if category is not None:
            _validate_category(category)
            query = query.where(UserMemory.category == category)
        if active_only:
            query = query.where(UserMemory.is_active.is_(True))
        return list((await session.execute(
            query.order_by(UserMemory.category, UserMemory.id)
        )).scalars())

    @staticmethod
    async def create_memory(
        session: AsyncSession,
        *,
        user_id: int,
        category: str,
        content: str,
        source_session_id: int | None = None,
        commit: bool = True,
    ) -> UserMemory:
        _validate_category(category)
        clean_content = content.strip()
        if not clean_content:
            raise ValueError("Memory content cannot be empty")
        row = UserMemory(
            user_id=user_id,
            category=category,
            content=clean_content,
            source_session_id=source_session_id,
            is_active=True,
        )
        session.add(row)
        if commit:
            await session.commit()
            await session.refresh(row)
        else:
            await session.flush()
        return row

    @staticmethod
    async def update_memory(
        session: AsyncSession,
        memory_id: int,
        *,
        user_id: int,
        category: str | None = None,
        content: str | None = None,
        is_active: bool | None = None,
        commit: bool = True,
    ) -> UserMemory | None:
        row = (await session.execute(
            select(UserMemory).where(
                UserMemory.id == memory_id,
                UserMemory.user_id == user_id,
            )
        )).scalar_one_or_none()
        if row is None:
            return None
        if category is not None:
            _validate_category(category)
            row.category = category
        if content is not None:
            clean_content = content.strip()
            if not clean_content:
                raise ValueError("Memory content cannot be empty")
            row.content = clean_content
        if is_active is not None:
            row.is_active = is_active
        if commit:
            await session.commit()
            await session.refresh(row)
        else:
            await session.flush()
        return row

    @staticmethod
    async def delete_memory(
        session: AsyncSession,
        memory_id: int,
        *,
        user_id: int,
        commit: bool = True,
    ) -> bool:
        row = (await session.execute(
            select(UserMemory).where(
                UserMemory.id == memory_id,
                UserMemory.user_id == user_id,
            )
        )).scalar_one_or_none()
        if row is None:
            return False
        await session.delete(row)
        if commit:
            await session.commit()
        else:
            await session.flush()
        return True

    @staticmethod
    def format_stable_memory_block(memories: list[UserMemory | dict[str, Any]]) -> str:
        """Render a deterministic prompt prefix sorted by namespace then id."""

        items = sorted(memories, key=lambda item: (_field(item, "category", ""), int(_field(item, "id", 0) or 0)))
        if not items:
            return ""
        lines = ["[Layer 2: Cross-session long-term memories]"]
        lines.extend(
            f"- ({_field(item, 'category', '')}) {_field(item, 'content', '').strip()}"
            for item in items
            if _field(item, "content", "").strip()
        )
        return "\n".join(lines) if len(lines) > 1 else ""


async def extract_and_store_memories(
    llm: Any,
    session_factory_or_session: AsyncSession | Callable[[], Any],
    *,
    user_id: int,
    session_id: int,
    user_message: str,
    assistant_answer: str,
) -> list[UserMemory]:
    """Extract at most three durable facts; failures are intentionally swallowed."""

    owned_session = not isinstance(session_factory_or_session, AsyncSession)
    session: AsyncSession | None = None
    try:
        payload, _ = await llm.chat_json(
            [
                {
                    "role": "system",
                    "content": (
                        "You manage cross-session long-term memories for a securities advisor/compliance staff member (NOT a retail investor). "
                        "Be conservative and prefer returning {\"memories\": []} over noisy entries.\n"
                        "Rules:\n"
                        "1. NEVER extract built-in system compliance baselines (e.g., no buy/sell advice, cite sources, no fabrication).\n"
                        "2. NEVER extract one-off task instructions or query parameters unless the user explicitly states a recurring personal habit (e.g. '以后', '默认', '我习惯', '记住').\n"
                        "3. Category 'preference' is ONLY for the advisor's own durable reporting/workflow habits (prefix with '投顾偏好：').\n"
                        "4. Any 'watched_entity', 'risk_note', or client-specific 'domain_constraint' MUST explicitly bind the client_id (e.g. '客户 syn-user-0001：...') or security symbol. NEVER write ambiguous '用户要求...'.\n"
                        "Return JSON {\"memories\": [{\"category\": ..., \"content\": ...}]}; category must be preference, watched_entity, domain_constraint, or risk_note; maximum 3."
                    ),
                },
                {
                    "role": "user",
                    "content": f"USER_MESSAGE:\n{user_message}\n\nASSISTANT_ANSWER:\n{assistant_answer}",
                },
            ],
            model=settings.qwen_fast_model,
            temperature=0.0,
        )
        candidates = payload.get("memories", []) if isinstance(payload, dict) else []
        if not isinstance(candidates, list) or not candidates:
            return []

        if owned_session:
            context = session_factory_or_session()
            session = await context.__aenter__()
        else:
            session = session_factory_or_session

        service = MemoryStoreService()
        existing = await service.list_memories(session, user_id, active_only=True)
        normalized = [_normalize_memory(item.content) for item in existing]
        created: list[UserMemory] = []
        for candidate in candidates[:3]:
            if not isinstance(candidate, dict):
                continue
            category = str(candidate.get("category", "")).strip()
            content = str(candidate.get("content", "")).strip()
            if category not in MEMORY_CATEGORIES or not content:
                continue
            if _is_low_signal_or_baseline(category, content):
                continue
            value = _normalize_memory(content)
            if not value or any(value in old or old in value for old in normalized if old):
                continue
            row = await service.create_memory(
                session,
                user_id=user_id,
                category=category,
                content=content,
                source_session_id=session_id,
                commit=False,
            )
            created.append(row)
            normalized.append(value)
        await session.commit()
        return created
    except Exception:
        logger.exception("Background memory extraction failed safely", extra={"user_id": user_id, "session_id": session_id})
        if session is not None:
            try:
                await session.rollback()
            except Exception:
                logger.debug("Memory extraction rollback failed", exc_info=True)
        return []
    finally:
        if owned_session and session is not None:
            try:
                await context.__aexit__(None, None, None)
            except Exception:
                logger.debug("Memory extraction session close failed", exc_info=True)


def _field(item: UserMemory | dict[str, Any], name: str, default: Any) -> Any:
    return item.get(name, default) if isinstance(item, dict) else getattr(item, name, default)


def _normalize_memory(value: str) -> str:
    return re.sub(r"[^\w\u3400-\u9fff]+", "", value.casefold())


def _validate_category(category: str) -> None:
    if category not in MEMORY_CATEGORIES:
        raise ValueError(f"Unsupported memory category: {category}")


_BASELINE_PHRASES = (
    "不要提供买卖建议",
    "不要给买卖建议",
    "不提供买卖建议",
    "不给出买卖建议",
    "不构成投资建议",
    "注明证据来源",
    "不要编造",
    "no buy/sell advice",
)


def _is_low_signal_or_baseline(category: str, content: str) -> bool:
    """Reject built-in compliance baselines and vague/unscoped memory fragments."""
    compact = _normalize_memory(content)
    if len(compact) < 6:
        return True
    lower = content.casefold()
    if any(phrase in lower for phrase in _BASELINE_PHRASES):
        return True
    if category == "risk_note" and not re.search(r"(syn-user-\d+|\d{6}\.(?:SH|SZ)|SYN\d{3})", content, re.IGNORECASE):
        return True
    return False
