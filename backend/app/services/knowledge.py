"""Local source-aware chunking, BM25, dense retrieval, and Qwen reranking."""

from __future__ import annotations

import hashlib
import inspect
import json
import math
import re
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit, urlunsplit

import httpx
import jieba
import numpy as np
from pydantic import BaseModel, Field

from app.core.config import settings

RetrievalMode = Literal["auto", "hybrid", "bm25"]


class Evidence(BaseModel):
    """A retrieval-ready chunk; ``id`` remains for the M0 API contract."""

    id: str
    chunk_id: str
    document_id: str
    source_type: str
    title: str
    content: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    score: float = 0.0
    ordinal: int = 0


class SearchResponse(BaseModel):
    results: list[Evidence]
    mode: Literal["hybrid", "bm25"]
    retrieval_details: dict[str, Any] = Field(default_factory=dict)


class EmbeddingProvider(Protocol):
    def embed_query(self, text: str) -> Any: ...


class RerankerProvider(Protocol):
    def rerank(self, query: str, documents: list[str], *, top_n: int) -> Any: ...


def _dashscope_endpoint(base_url: str, service_path: str) -> str:
    """Accept a host, API base, compatible-mode base, or full service URL."""

    clean = base_url.rstrip("/")
    if "/services/" in clean:
        return clean
    parsed = urlsplit(clean)
    path = parsed.path.rstrip("/")
    if path.endswith("/compatible-mode/v1"):
        path = "/api/v1"
    elif not path or path == "/":
        path = "/api/v1"
    elif not path.endswith("/api/v1"):
        path = f"{path}/api/v1"
    return urlunsplit((parsed.scheme, parsed.netloc, f"{path}/{service_path}", "", ""))


class QwenEmbeddingClient:
    def __init__(
        self,
        api_key: str,
        *,
        model: str = "qwen3.7-text-embedding-flash",
        dimension: int = 1024,
        base_url: str = "https://dashscope.aliyuncs.com/api/v1/services/embeddings/text-embedding/text-embedding",
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.dimension = dimension
        self.url = _dashscope_endpoint(base_url, "services/embeddings/text-embedding/text-embedding")
        self.client = client

    async def embed_query(self, text: str) -> np.ndarray:
        payload = {
            "model": self.model,
            "input": {"texts": [text]},
            "parameters": {"dimension": self.dimension, "text_type": "query"},
        }
        response = await self._post(payload)
        records = response["output"]["embeddings"]
        ordered = sorted(records, key=lambda item: item.get("text_index", item.get("index", 0)))
        vector = np.asarray(ordered[0]["embedding"], dtype=np.float32)
        if vector.shape != (self.dimension,) or not np.isfinite(vector).all():
            raise ValueError("embedding provider returned an invalid query vector")
        return vector

    async def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        if self.client is not None:
            response = await self.client.post(self.url, headers=headers, json=payload, timeout=30)
        else:
            async with httpx.AsyncClient(trust_env=False, timeout=30) as client:
                response = await client.post(self.url, headers=headers, json=payload)
        response.raise_for_status()
        return response.json()


class QwenRerankerClient:
    def __init__(
        self,
        api_key: str,
        *,
        model: str = "qwen3.7-text-rerank",
        base_url: str = "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank",
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.url = _dashscope_endpoint(base_url, "services/rerank/text-rerank/text-rerank")
        self.client = client

    async def rerank(self, query: str, documents: list[str], *, top_n: int) -> list[dict[str, Any]]:
        if not documents or top_n <= 0:
            return []
        payload = {
            "model": self.model,
            "input": {"query": query, "documents": documents},
            "parameters": {"top_n": min(top_n, len(documents))},
        }
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        if self.client is not None:
            response = await self.client.post(self.url, headers=headers, json=payload, timeout=30)
        else:
            async with httpx.AsyncClient(trust_env=False, timeout=30) as client:
                response = await client.post(self.url, headers=headers, json=payload)
        response.raise_for_status()
        results = response.json()["output"]["results"]
        return [{"index": int(item["index"]), "score": float(item["relevance_score"])} for item in results]


class KnowledgeService:
    def __init__(
        self,
        manifest_path: str | Path | None = None,
        *,
        index_path: str | Path | None = None,
        embedding_provider: EmbeddingProvider | None = None,
        reranker_provider: RerankerProvider | None = None,
        api_key: str | None = None,
        allow_default_index_fallback: bool = True,
    ) -> None:
        self.manifest_path = Path(manifest_path or settings.repo_path(settings.knowledge_manifest_path))
        configured_index = Path(index_path or settings.repo_path(settings.knowledge_index_path))
        fallback = settings.repo_path("data/knowledge/index/embeddings.npz")
        self.index_path = configured_index
        if not configured_index.is_file() and allow_default_index_fallback and fallback.is_file():
            self.index_path = fallback
        self.api_key = api_key if api_key is not None else (
            settings.qwen_api_key.get_secret_value() if settings.qwen_api_key else None
        )
        self.embedding_provider = embedding_provider
        self.reranker_provider = reranker_provider
        if self.api_key and self.embedding_provider is None:
            self.embedding_provider = QwenEmbeddingClient(
                self.api_key,
                model=settings.qwen_embedding_model,
                dimension=settings.qwen_embedding_dimension,
                base_url=settings.qwen_embedding_base_url,
            )
        if self.api_key and self.reranker_provider is None:
            self.reranker_provider = QwenRerankerClient(
                self.api_key,
                model=settings.qwen_reranker_model,
                base_url=settings.qwen_reranker_base_url,
            )
        self.documents: list[Evidence] = []
        self.chunks: list[Evidence] = []
        self._chunk_by_id: dict[str, Evidence] = {}
        self._vectors: np.ndarray | None = None
        self._index_reason: str | None = None
        self._load()
        self._load_index()

    def _load(self) -> None:
        manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        for item in manifest.get("documents", []):
            relative = Path(item["path"])
            path = (self.manifest_path.parent / relative).resolve()
            root = self.manifest_path.parent.resolve()
            if relative.is_absolute() or not path.is_relative_to(root) or path.suffix.lower() != ".md":
                raise ValueError(f"invalid knowledge document path: {item['document_id']}")
            content = path.read_text(encoding="utf-8").strip()
            metadata = dict(item.get("metadata", {}))
            source_type = str(metadata.get("source_type", ""))
            title = str(metadata.get("title", item["document_id"]))
            parts = _chunk_document(source_type, content, max_chars=400)
            first_id = f"{item['document_id']}::chunk-0000"
            self.documents.append(Evidence(
                id=item["document_id"], chunk_id=first_id, document_id=item["document_id"],
                source_type=source_type, title=title, content=content, metadata=metadata,
            ))
            for ordinal, part in enumerate(parts):
                chunk_id = f"{item['document_id']}::chunk-{ordinal:04d}"
                chunk = Evidence(
                    id=chunk_id, chunk_id=chunk_id, document_id=item["document_id"],
                    source_type=source_type, title=title, content=part,
                    metadata=metadata, ordinal=ordinal,
                )
                self.chunks.append(chunk)
                self._chunk_by_id[chunk_id] = chunk

    def _load_index(self) -> None:
        metadata_path = self.index_path.with_suffix(self.index_path.suffix + ".json")
        if not self.index_path.is_file() or not metadata_path.is_file():
            self._index_reason = f"embedding index not found: {self.index_path}"
            return
        try:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            expected_ids = [chunk.id for chunk in self.chunks]
            if metadata.get("chunk_ids") != expected_ids:
                raise ValueError("embedding index chunk IDs do not match the current corpus")
            if metadata.get("corpus_fingerprint") != _corpus_fingerprint(self.chunks):
                raise ValueError("embedding index corpus fingerprint does not match the current chunks")
            if metadata.get("model") != settings.qwen_embedding_model:
                raise ValueError("embedding index model does not match configuration")
            if int(metadata.get("dimension", 0)) != settings.qwen_embedding_dimension:
                raise ValueError("embedding index dimension does not match configuration")
            with np.load(self.index_path, allow_pickle=False) as payload:
                vectors = np.asarray(payload["vectors"], dtype=np.float32)
            expected_shape = (len(self.chunks), settings.qwen_embedding_dimension)
            if vectors.shape != expected_shape or not np.isfinite(vectors).all():
                raise ValueError("embedding index matrix has an invalid shape")
            norms = np.linalg.norm(vectors, axis=1, keepdims=True)
            self._vectors = np.divide(vectors, norms, out=np.zeros_like(vectors), where=norms != 0)
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            self._vectors = None
            self._index_reason = str(exc)

    @staticmethod
    def _tokens(text: str) -> list[str]:
        chinese = [token.lower() for token in jieba.lcut(text) if token.strip()]
        ascii_tokens = re.findall(r"[a-zA-Z0-9_]+", text.lower())
        return chinese + ascii_tokens

    @staticmethod
    def _accepted_types(source_type: str | None) -> set[str] | None:
        aliases = {
            "regulatory_knowledge": {"regulatory_knowledge", "announcement_policy"},
            "business_knowledge": {"business_knowledge", "faq"},
            "research_reports": {"research_report"},
        }
        return aliases.get(source_type, {source_type}) if source_type else None

    def _candidates(self, source_type: str | None) -> list[Evidence]:
        accepted = self._accepted_types(source_type)
        return [chunk for chunk in self.chunks if not accepted or chunk.source_type in accepted]

    def _bm25(self, query: str, candidates: list[Evidence], top_k: int) -> list[tuple[Evidence, float]]:
        if not candidates:
            return []
        tokenized = [self._tokens(f"{chunk.title}\n{chunk.content}") for chunk in candidates]
        query_tokens = self._tokens(query)
        average_length = sum(map(len, tokenized)) / len(tokenized) or 1.0
        document_frequency = Counter(token for tokens in tokenized for token in set(tokens))
        scored: list[tuple[Evidence, float]] = []
        k1, b = 1.5, 0.75
        for chunk, tokens in zip(candidates, tokenized, strict=True):
            counts = Counter(tokens)
            score = 0.0
            for token in query_tokens:
                frequency = counts.get(token, 0)
                if not frequency:
                    continue
                df = document_frequency[token]
                inverse = math.log(1 + (len(candidates) - df + 0.5) / (df + 0.5))
                denominator = frequency + k1 * (1 - b + b * len(tokens) / average_length)
                score += inverse * frequency * (k1 + 1) / denominator
            if score > 0:
                scored.append((chunk, float(score)))
        scored.sort(key=lambda item: (-item[1], item[0].id))
        return scored[:top_k]

    def search(
        self,
        query: str,
        top_k: int = 5,
        source_type: str | None = None,
        mode: RetrievalMode = "bm25",
    ) -> list[Evidence]:
        """Backwards-compatible synchronous search (always local BM25)."""

        del mode
        return [chunk.model_copy(update={"score": round(score, 6)}) for chunk, score in self._bm25(query, self._candidates(source_type), top_k)]

    async def asearch(
        self,
        query: str,
        top_k: int = 5,
        source_type: str | None = None,
        mode: RetrievalMode = "auto",
    ) -> SearchResponse:
        if mode not in {"auto", "hybrid", "bm25"}:
            raise ValueError(f"unsupported retrieval mode: {mode}")
        candidates = self._candidates(source_type)
        fallback_reason = self._hybrid_unavailable_reason()
        actual_mode: Literal["hybrid", "bm25"] = "bm25"
        if mode == "hybrid" and fallback_reason:
            return self._bm25_response(query, candidates, top_k, fallback_reason=fallback_reason)
        if mode == "auto" and fallback_reason:
            return self._bm25_response(query, candidates, top_k, fallback_reason=fallback_reason)
        if mode in {"auto", "hybrid"}:
            actual_mode = "hybrid"
        if actual_mode == "bm25":
            return self._bm25_response(query, candidates, top_k)
        try:
            return await self._hybrid(query, candidates, top_k)
        except Exception as exc:
            return self._bm25_response(query, candidates, top_k, fallback_reason=f"hybrid retrieval failed: {exc}")

    def _hybrid_unavailable_reason(self) -> str | None:
        if not self.api_key:
            return "qwen_api_key is not configured"
        if self._vectors is None:
            return self._index_reason or "embedding index is unavailable"
        if self.embedding_provider is None:
            return "embedding provider is unavailable"
        if self.reranker_provider is None:
            return "reranker provider is unavailable"
        return None

    def _bm25_response(
        self,
        query: str,
        candidates: list[Evidence],
        top_k: int,
        *,
        fallback_reason: str | None = None,
    ) -> SearchResponse:
        hits = self._bm25(query, candidates, top_k)
        details: dict[str, Any] = {
            "bm25_hits": [{"chunk_id": chunk.id, "score": score} for chunk, score in hits],
            "dense_hits": [],
            "reranked": [],
            "low_confidence": len(hits) == 0,
        }
        if fallback_reason:
            details["fallback_reason"] = fallback_reason
        results = [chunk.model_copy(update={"score": round(score, 6)}) for chunk, score in hits]
        return SearchResponse(results=results, mode="bm25", retrieval_details=details)

    async def _hybrid(self, query: str, candidates: list[Evidence], top_k: int) -> SearchResponse:
        pool_size = min(len(candidates), max(top_k * 4, 20))
        bm25_hits = self._bm25(query, candidates, pool_size)
        vector = np.asarray(await _maybe_await(self.embedding_provider.embed_query(query)), dtype=np.float32)  # type: ignore[union-attr]
        if vector.shape != (settings.qwen_embedding_dimension,) or not np.isfinite(vector).all():
            raise ValueError("query embedding has an invalid shape")
        norm = np.linalg.norm(vector)
        normalized = vector / norm if norm else np.zeros_like(vector)
        similarities = self._vectors @ normalized  # type: ignore[operator]
        allowed = {chunk.id for chunk in candidates}
        dense_hits = sorted(
            ((self.chunks[index], float(score)) for index, score in enumerate(similarities) if self.chunks[index].id in allowed),
            key=lambda item: (-item[1], item[0].id),
        )[:pool_size]
        fused: dict[str, float] = Counter()
        for rank, (chunk, _) in enumerate(bm25_hits, start=1):
            fused[chunk.id] += 1.0 / (60 + rank)
        for rank, (chunk, _) in enumerate(dense_hits, start=1):
            fused[chunk.id] += 1.0 / (60 + rank)
        fused_ids = sorted(fused, key=lambda chunk_id: (-fused[chunk_id], chunk_id))[:pool_size]
        fused_chunks = [self._chunk_by_id[chunk_id] for chunk_id in fused_ids]
        reranked_raw = await _maybe_await(
            self.reranker_provider.rerank(  # type: ignore[union-attr]
                query,
                [f"{chunk.title}\n{chunk.content}" for chunk in fused_chunks],
                top_n=top_k,
            )
        )
        reranked: list[dict[str, Any]] = []
        for item in reranked_raw:
            index = int(item["index"] if isinstance(item, dict) else item.index)
            score = float(item.get("score", item.get("relevance_score")) if isinstance(item, dict) else item.score)
            if 0 <= index < len(fused_chunks):
                reranked.append({"index": index, "score": score, "chunk_id": fused_chunks[index].id})
        reranked = reranked[:top_k]
        filtered = [item for item in reranked if item["score"] >= 0.05]
        low_confidence = (not filtered) or (max(item["score"] for item in filtered) < 0.2)
        results = [fused_chunks[item["index"]].model_copy(update={"score": round(item["score"], 6)}) for item in filtered]
        return SearchResponse(
            results=results,
            mode="hybrid",
            retrieval_details={
                "bm25_hits": [{"chunk_id": chunk.id, "score": score} for chunk, score in bm25_hits],
                "dense_hits": [{"chunk_id": chunk.id, "score": score} for chunk, score in dense_hits],
                "reranked": reranked,
                "filtered_out_low_score": len(reranked) - len(filtered),
                "low_confidence": low_confidence,
            },
        )


async def _maybe_await(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


def _corpus_fingerprint(chunks: list[Evidence]) -> str:
    """Reproduce V1's ordered Pydantic Chunk JSON fingerprint exactly."""

    digest = hashlib.sha256()
    for chunk in chunks:
        payload = {
            "chunk_id": chunk.chunk_id,
            "document_id": chunk.document_id,
            "source_type": chunk.source_type,
            "title": chunk.title,
            "content": chunk.content,
            "ordinal": chunk.ordinal,
            "metadata": chunk.metadata,
        }
        digest.update(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def _chunk_document(source_type: str, content: str, *, max_chars: int) -> list[str]:
    if source_type == "faq":
        return [content]
    if source_type == "research_report":
        sections = _markdown_sections(content)
        return list(_pack_sections(_split_long_sections(sections, max_chars), max_chars))
    sections = _policy_sections(content)
    return list(_pack_sections(_split_long_sections(sections, max_chars * 2), max_chars * 2))


def _markdown_sections(content: str) -> list[str]:
    sections: list[list[str]] = []
    current: list[str] = []
    for line in content.splitlines():
        if line.startswith("## ") and current:
            sections.append(current)
            current = []
        current.append(line)
    if current:
        sections.append(current)
    return ["\n".join(section).strip() for section in sections if "\n".join(section).strip()]


def _policy_sections(content: str) -> list[str]:
    sections: list[list[str]] = []
    current: list[str] = []
    article = re.compile(r"^第[一二三四五六七八九十百零〇0-9]+条(?:\s|　|$)")
    for line in content.splitlines():
        boundary = line.startswith("## ") or article.match(line) is not None
        if boundary and current:
            sections.append(current)
            current = []
        current.append(line)
    if current:
        sections.append(current)
    return ["\n".join(section).strip() for section in sections if "\n".join(section).strip()]


def _split_long_sections(sections: list[str], max_chars: int) -> list[str]:
    blocks: list[str] = []
    for section in sections:
        if len(section) <= max_chars or _contains_markdown_table(section):
            blocks.append(section)
            continue
        paragraphs = [part.strip() for part in re.split(r"\n\s*\n", section) if part.strip()]
        for paragraph in paragraphs:
            if len(paragraph) <= max_chars or _contains_markdown_table(paragraph):
                blocks.append(paragraph)
            else:
                blocks.extend(_split_sentences(paragraph, max_chars))
    return blocks


def _contains_markdown_table(text: str) -> bool:
    return any(line.strip().startswith("|") and line.strip().endswith("|") for line in text.splitlines())


def _split_sentences(text: str, max_chars: int) -> list[str]:
    sentences = [item for item in re.split(r"(?<=[。！？；])", text) if item]
    parts: list[str] = []
    current = ""
    for sentence in sentences:
        if current and len(current) + len(sentence) > max_chars:
            parts.append(current.strip())
            current = ""
        if len(sentence) > max_chars:
            if current:
                parts.append(current.strip())
                current = ""
            parts.extend(sentence[index:index + max_chars].strip() for index in range(0, len(sentence), max_chars))
        else:
            current += sentence
    if current.strip():
        parts.append(current.strip())
    return [part for part in parts if part]


def _pack_sections(sections: list[str], max_chars: int) -> Iterable[str]:
    current: list[str] = []
    current_length = 0
    for section in sections:
        added_length = len(section) + (2 if current else 0)
        if current and current_length + added_length > max_chars:
            yield "\n\n".join(current)
            current = []
            current_length = 0
        current.append(section)
        current_length += len(section) + (2 if len(current) > 1 else 0)
    if current:
        yield "\n\n".join(current)
