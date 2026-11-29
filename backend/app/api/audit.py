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
    return list((await session.execute(select(AuditLog).order_by(AuditLog.created_at.desc()))).scalars())
