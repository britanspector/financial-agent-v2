from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rbac import PolicyDecision, authorize
from app.core.security import decode_access_token
from app.db.models import AppUser
from app.db.session import get_session

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/login")


async def current_user(token: str = Depends(oauth2_scheme), session: AsyncSession = Depends(get_session)) -> AppUser:
    try:
        payload = decode_access_token(token)
        user_id = int(payload["sub"])
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired token") from exc
    user = await session.get(AppUser, user_id)
    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="Inactive user")
    return user


def require_policy(scope: str, client_id: str | None = None):
    async def dependency(user: AppUser = Depends(current_user)) -> AppUser:
        result = authorize(user.role, scope, client_id, user.allowed_client_ids)
        if result.decision != PolicyDecision.ALLOW:
            raise HTTPException(status_code=403, detail={"policy_decision": result.decision.value, "reason": result.reason, "scope": scope, "client_id": client_id})
        return user
    return dependency
