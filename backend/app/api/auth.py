from urllib.parse import parse_qs
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import current_user
from app.core.security import create_access_token, verify_password
from app.db.models import AppUser
from app.db.session import get_session
from app.schemas import TokenOut, UserOut

router = APIRouter(prefix="/api/auth", tags=["auth"])


@router.post(
    "/login",
    response_model=TokenOut,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "required": ["username", "password"],
                        "properties": {
                            "username": {"type": "string", "example": "advisor1"},
                            "password": {"type": "string", "example": "Advisor123!"},
                        },
                    }
                }
            },
        }
    },
)
async def login(request: Request, session: AsyncSession = Depends(get_session)):
    payload = await request.json() if "application/json" in request.headers.get("content-type", "") else parse_qs((await request.body()).decode())
    username = payload.get("username", [None])[0] if isinstance(payload.get("username"), list) else payload.get("username")
    password = payload.get("password", [None])[0] if isinstance(payload.get("password"), list) else payload.get("password")
    user = (await session.execute(select(AppUser).where(AppUser.username == username))).scalar_one_or_none()
    if not user or not password or not verify_password(password, user.password_hash):
        raise HTTPException(status_code=401, detail="Incorrect username or password")
    return TokenOut(access_token=create_access_token(str(user.id)), user=UserOut.model_validate(user))


@router.get("/me", response_model=UserOut)
async def me(user: AppUser = Depends(current_user)):
    return user


@router.get("/demo-accounts")
async def demo_accounts():
    return [{"username": "advisor1", "role": "advisor"}, {"username": "compliance1", "role": "compliance"}, {"username": "admin1", "role": "admin"}]
