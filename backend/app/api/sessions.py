from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import current_user
from app.db.models import AppUser, ChatMessage, ChatSession
from app.db.session import get_session
from app.schemas import MessageOut, SessionCreate, SessionOut

router = APIRouter(prefix="/api/sessions", tags=["sessions"])


@router.get("", response_model=list[SessionOut])
async def list_sessions(user: AppUser = Depends(current_user), session: AsyncSession = Depends(get_session)):
    return list((await session.execute(select(ChatSession).where(ChatSession.user_id == user.id).order_by(ChatSession.updated_at.desc()))).scalars())


@router.post("", response_model=SessionOut)
async def create_session(request: SessionCreate, user: AppUser = Depends(current_user), session: AsyncSession = Depends(get_session)):
    row = ChatSession(user_id=user.id, title=request.title)
    session.add(row); await session.commit(); await session.refresh(row)
    return row


@router.get("/{session_id}", response_model=SessionOut)
async def get_session_detail(session_id: int, user: AppUser = Depends(current_user), session: AsyncSession = Depends(get_session)):
    row = (await session.execute(select(ChatSession).where(ChatSession.id == session_id, ChatSession.user_id == user.id))).scalar_one_or_none()
    if not row: raise HTTPException(404, detail="Session not found")
    return row


@router.get("/{session_id}/messages", response_model=list[MessageOut])
async def get_session_messages(session_id: int, user: AppUser = Depends(current_user), session: AsyncSession = Depends(get_session)):
    owner = (await session.execute(select(ChatSession).where(ChatSession.id == session_id, ChatSession.user_id == user.id))).scalar_one_or_none()
    if not owner:
        raise HTTPException(404, detail="Session not found")
    return list((await session.execute(
        select(ChatMessage).where(ChatMessage.session_id == session_id).order_by(ChatMessage.created_at, ChatMessage.id)
    )).scalars())


@router.delete("/{session_id}")
async def delete_session(session_id: int, user: AppUser = Depends(current_user), session: AsyncSession = Depends(get_session)):
    row = (await session.execute(select(ChatSession).where(ChatSession.id == session_id, ChatSession.user_id == user.id))).scalar_one_or_none()
    if not row: raise HTTPException(404, detail="Session not found")
    await session.delete(row); await session.commit()
    return {"deleted": True}
