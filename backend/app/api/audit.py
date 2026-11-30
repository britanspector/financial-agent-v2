from fastapi import APIRouter, Depends
from sqlalchemy import select
from app.api.deps import current_user
from app.db.models import AppUser, AuditLog
from app.db.session import get_session

router = APIRouter(prefix="/api/audit-logs", tags=["audit"])

@router.get("")
async def logs(user: AppUser = Depends(current_user), session=Depends(get_session)):
    if user.role not in {"compliance", "admin"}:
        from fastapi import HTTPException
        raise HTTPException(403, detail={"policy_decision": "DENY", "reason": "audit_access"})
    rows = list((await session.execute(select(AuditLog).order_by(AuditLog.created_at.desc()))).scalars())
    actor_ids = {row.actor_user_id for row in rows if row.actor_user_id is not None}
    actors = {}
    if actor_ids:
        actors = {
            actor.id: actor
            for actor in (await session.execute(select(AppUser).where(AppUser.id.in_(actor_ids)))).scalars()
        }
    return [
        {
            "id": row.id,
            "actor_user_id": row.actor_user_id,
            "actor_username": actors[row.actor_user_id].username if row.actor_user_id in actors else None,
            "actor_role": actors[row.actor_user_id].role if row.actor_user_id in actors else None,
            "action": row.action,
            "resource": row.resource,
            "policy_decision": row.policy_decision,
            "details": row.details,
            "created_at": row.created_at,
        }
        for row in rows
    ]
