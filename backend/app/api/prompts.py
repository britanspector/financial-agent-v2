"""Admin endpoints for managing prompt versions."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_policy
from app.db.models import AppUser
from app.db.session import get_session
from app.schemas import PromptFamilyOut, PromptPromoteRequest, PromptTemplateOut, PromptVersionCreate
from app.services.prompt_service import PROMPT_NAME_PATTERN

observability_admin = require_policy("view:observability")
router = APIRouter(prefix="/api/prompts", tags=["prompts"], dependencies=[Depends(observability_admin)])
PromptName = Annotated[str, Path(pattern=f"^{PROMPT_NAME_PATTERN}$")]


@router.get("", response_model=list[PromptFamilyOut])
async def list_prompts(request: Request, session: AsyncSession = Depends(get_session)):
    families = await request.app.state.prompt_service.list_families(session)
    await session.commit()
    return families


@router.get("/{name}/versions", response_model=list[PromptTemplateOut])
async def list_versions(name: PromptName, request: Request, session: AsyncSession = Depends(get_session)):
    versions = await request.app.state.prompt_service.list_versions(session, name)
    if not versions:
        raise HTTPException(404, "Prompt family not found")
    await session.commit()
    return versions


@router.post("/{name}/versions", response_model=PromptTemplateOut)
async def create_version(
    name: PromptName, payload: PromptVersionCreate, request: Request,
    user: AppUser = Depends(observability_admin), session: AsyncSession = Depends(get_session),
):
    try:
        return await request.app.state.prompt_service.create_version(
            session, name=name, content=payload.content, label=payload.label,
            description=payload.description, model_config=payload.model_config_json, actor=user,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/{name}/versions/{version}/promote", response_model=PromptTemplateOut)
async def promote_version(
    name: PromptName, version: int, payload: PromptPromoteRequest, request: Request,
    user: AppUser = Depends(observability_admin), session: AsyncSession = Depends(get_session),
):
    try:
        return await request.app.state.prompt_service.promote_version(
            session, name=name, version=version, label=payload.label, actor=user,
        )
    except KeyError as exc:
        raise HTTPException(404, "Prompt version not found") from exc
