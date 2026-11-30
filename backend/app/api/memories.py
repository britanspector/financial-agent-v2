"""Authenticated, strictly user-scoped long-term memory CRUD API."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.memory_store import MemoryStoreService
from app.api.deps import current_user
from app.db.models import AppUser
from app.db.session import get_session
from app.schemas import MemoryCreate, MemoryOut, MemoryUpdate

router = APIRouter(prefix="/api/memories", tags=["memories"])
service = MemoryStoreService()


@router.get("", response_model=list[MemoryOut])
async def list_memories(
    category: Literal["preference", "watched_entity", "domain_constraint", "risk_note"] | None = Query(default=None),
    user: AppUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    return await service.list_memories(session, user.id, category=category, active_only=True)


@router.post("", response_model=MemoryOut)
async def create_memory(
    payload: MemoryCreate,
    user: AppUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    return await service.create_memory(
        session,
        user_id=user.id,
        category=payload.category,
        content=payload.content,
    )


@router.patch("/{memory_id}", response_model=MemoryOut)
async def update_memory(
    memory_id: int,
    payload: MemoryUpdate,
    user: AppUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    row = await service.update_memory(
        session,
        memory_id,
        user_id=user.id,
        **payload.model_dump(exclude_unset=True),
    )
    if row is None:
        raise HTTPException(404, detail="Memory not found")
    return row


@router.delete("/{memory_id}")
async def delete_memory(
    memory_id: int,
    user: AppUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    deleted = await service.delete_memory(session, memory_id, user_id=user.id)
    if not deleted:
        raise HTTPException(404, detail="Memory not found")
    return {"deleted": True}
