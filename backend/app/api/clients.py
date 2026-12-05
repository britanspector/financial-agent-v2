from datetime import date

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import current_user
from app.core.rbac import PolicyDecision, authorize
from app.db.models import AppUser
from app.db.session import get_session
from app.services.client_data import ClientDataService
from app.services.audit import record_audit

router = APIRouter(prefix="/api/clients", tags=["clients"])


def _client_data(request: Request) -> ClientDataService:
    return ClientDataService(request.app.state.client_cache, request.app.state.policy_service)


async def _check(user: AppUser, client_id: str, scope: str, session: AsyncSession):
    decision = authorize(user.role, scope, client_id, user.allowed_client_ids)
    await record_audit(session, user.id, "read", f"{scope}:{client_id}", decision.decision.value, {"reason": decision.reason})
    await session.commit()
    if decision.decision != PolicyDecision.ALLOW:
        from fastapi import HTTPException
        raise HTTPException(403, detail={"policy_decision": decision.decision.value, "reason": decision.reason, "scope": scope, "client_id": client_id})


@router.get("/{client_id}/context")
async def context(client_id: str, user: AppUser = Depends(current_user), session: AsyncSession = Depends(get_session), data: ClientDataService = Depends(_client_data)):
    await _check(user, client_id, "read:customer_context", session)
    return await data.get_customer_context(session, client_id)


@router.get("/{client_id}/margin")
async def margin(client_id: str, start_date: date | None = None, end_date: date | None = None, limit: int = Query(100, ge=1, le=1000), offset: int = Query(0, ge=0), user: AppUser = Depends(current_user), session: AsyncSession = Depends(get_session), data: ClientDataService = Depends(_client_data)):
    await _check(user, client_id, "read:margin_account", session)
    return await data.get_margin_account(session, client_id, start_date, end_date, limit, offset)


@router.get("/{client_id}/positions")
async def positions(client_id: str, limit: int = Query(100, ge=1, le=1000), offset: int = Query(0, ge=0), user: AppUser = Depends(current_user), session: AsyncSession = Depends(get_session), data: ClientDataService = Depends(_client_data)):
    await _check(user, client_id, "read:portfolio_positions", session)
    return await data.get_portfolio_positions(session, client_id, limit, offset)


@router.get("/{client_id}/analytics")
async def analytics(client_id: str, limit: int = Query(100, ge=1, le=1000), offset: int = Query(0, ge=0), user: AppUser = Depends(current_user), session: AsyncSession = Depends(get_session), data: ClientDataService = Depends(_client_data)):
    await _check(user, client_id, "read:portfolio_analytics", session)
    return await data.get_portfolio_analytics(session, client_id, limit, offset)
