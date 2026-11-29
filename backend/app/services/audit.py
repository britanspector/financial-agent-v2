from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AuditLog


async def record_audit(session: AsyncSession, actor_user_id: int | None, action: str, resource: str, policy_decision: str | None = None, details: dict[str, Any] | None = None) -> AuditLog:
    row = AuditLog(actor_user_id=actor_user_id, action=action, resource=resource, policy_decision=policy_decision, details=details or {})
    session.add(row)
    await session.flush()
    return row


class AuditService:
    record = staticmethod(record_audit)
