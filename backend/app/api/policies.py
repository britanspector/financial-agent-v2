from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import current_user
from app.db.models import AppUser
from app.db.session import get_session
from app.services.policy_service import policy_values

router = APIRouter(prefix="/api/policies", tags=["policies"])


class PolicyUpdate(BaseModel):
    value: int | float | bool | str


@router.get("")
async def list_policies(
    request: Request, user: AppUser = Depends(current_user), session: AsyncSession = Depends(get_session),
):
    items = await request.app.state.policy_service.get_all(session)
    return {"items": items, "values": policy_values(items)}


@router.put("/{key}")
async def update_policy(
    key: str, payload: PolicyUpdate, request: Request,
    user: AppUser = Depends(current_user), session: AsyncSession = Depends(get_session),
):
    try:
        return await request.app.state.policy_service.update_policy(session, key=key, value=payload.value, actor=user)
    except PermissionError as exc:
        raise HTTPException(403, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(404, detail="Unknown policy key") from exc
    except ValueError as exc:
        raise HTTPException(422, detail=str(exc)) from exc
