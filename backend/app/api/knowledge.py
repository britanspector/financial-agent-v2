from fastapi import APIRouter, Depends

from app.api.deps import require_policy
from app.schemas import KnowledgeSearch
from app.services.knowledge import KnowledgeService

router = APIRouter(prefix="/api/knowledge", tags=["knowledge"])
service = KnowledgeService()


@router.post("/search")
async def search(request: KnowledgeSearch, user=Depends(require_policy("read:knowledge"))):
    response = await service.asearch(request.query, request.top_k, request.source_type, request.mode)
    return response
