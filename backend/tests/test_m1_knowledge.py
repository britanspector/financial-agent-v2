import json
from pathlib import Path

import numpy as np
import pytest
import httpx

from app.services.knowledge import KnowledgeService, QwenEmbeddingClient, QwenRerankerClient


ROOT = Path(__file__).parents[2]


class FakeEmbedding:
    async def embed_query(self, text: str) -> np.ndarray:
        vectors = np.load(ROOT / "data/knowledge/index/embeddings.npz")["vectors"]
        return vectors[0]


class FakeReranker:
    async def rerank(self, query: str, documents: list[str], *, top_n: int):
        return [{"index": index, "score": 1.0 - index / 100} for index in range(min(top_n, len(documents)))]


def test_v1_chunk_ids_align_with_prebuilt_index():
    service = KnowledgeService(ROOT / "data/knowledge/manifest.json")
    metadata = json.loads((ROOT / "data/knowledge/index/embeddings.npz.json").read_text(encoding="utf-8"))
    vectors = np.load(ROOT / "data/knowledge/index/embeddings.npz")["vectors"]

    assert [chunk.id for chunk in service.chunks] == metadata["chunk_ids"]
    assert vectors.shape == (len(service.chunks), 1024)


@pytest.mark.asyncio
async def test_hybrid_search_uses_dense_rrf_and_rerank():
    service = KnowledgeService(
        ROOT / "data/knowledge/manifest.json",
        index_path=ROOT / "data/knowledge/index/embeddings.npz",
        embedding_provider=FakeEmbedding(),
        reranker_provider=FakeReranker(),
        api_key="test-only",
    )

    response = await service.asearch("澄海智造", top_k=3, source_type="research_report", mode="hybrid")

    assert response.mode == "hybrid"
    assert len(response.results) == 3
    assert response.retrieval_details["bm25_hits"]
    assert response.retrieval_details["dense_hits"]
    assert response.retrieval_details["reranked"]
    assert all(item.metadata["source_type"] == "research_report" for item in response.results)


@pytest.mark.asyncio
async def test_auto_falls_back_to_bm25_when_index_is_unavailable():
    service = KnowledgeService(
        ROOT / "data/knowledge/manifest.json",
        index_path=ROOT / "data/knowledge/index/definitely-missing.npz",
        embedding_provider=FakeEmbedding(),
        reranker_provider=FakeReranker(),
        api_key="test-only",
        allow_default_index_fallback=False,
    )

    response = await service.asearch("融资保证金比例", mode="auto")

    assert response.mode == "bm25"
    assert response.results
    assert "fallback_reason" in response.retrieval_details


@pytest.mark.asyncio
async def test_qwen_provider_payloads_and_endpoint_normalization():
    requests = []

    async def handler(request):
        requests.append(request)
        payload = json.loads(request.content)
        if "embeddings" in request.url.path:
            return httpx.Response(200, json={"output": {"embeddings": [{"text_index": 0, "embedding": [1.0] * 1024}]}})
        return httpx.Response(200, json={"output": {"results": [{"index": 0, "relevance_score": 0.9}]}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        embedding = QwenEmbeddingClient("test", base_url="https://dashscope.aliyuncs.com/compatible-mode/v1", client=client)
        reranker = QwenRerankerClient("test", base_url="https://dashscope.aliyuncs.com/api/v1", client=client)
        vector = await embedding.embed_query("query")
        ranked = await reranker.rerank("query", ["document"], top_n=1)

    assert vector.shape == (1024,)
    assert ranked == [{"index": 0, "score": 0.9}]
    embedding_payload = json.loads(requests[0].content)
    rerank_payload = json.loads(requests[1].content)
    assert requests[0].url.path == "/api/v1/services/embeddings/text-embedding/text-embedding"
    assert embedding_payload["input"] == {"texts": ["query"]}
    assert embedding_payload["parameters"] == {"dimension": 1024, "text_type": "query"}
    assert requests[1].url.path == "/api/v1/services/rerank/text-rerank/text-rerank"
    assert rerank_payload["input"] == {"query": "query", "documents": ["document"]}
    assert rerank_payload["parameters"] == {"top_n": 1}
