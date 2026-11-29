import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

import jieba
from pydantic import BaseModel, Field

from app.core.config import settings


class Evidence(BaseModel):
    id: str
    content: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    score: float = 0.0


class KnowledgeService:
    def __init__(self, manifest_path: str | Path | None = None):
        self.manifest_path = Path(manifest_path or settings.repo_path(settings.knowledge_manifest_path))
        self.documents: list[Evidence] = []
        self._load()

    def _load(self) -> None:
        manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        for item in manifest.get("documents", []):
            path = self.manifest_path.parent / item["path"]
            self.documents.append(Evidence(id=item["document_id"], content=path.read_text(encoding="utf-8"), metadata=item.get("metadata", {})))

    @staticmethod
    def _tokens(text: str) -> list[str]:
        return [t.lower() for t in jieba.lcut(text) if t.strip()] + re.findall(r"[a-zA-Z0-9_]+", text.lower())

    def search(self, query: str, top_k: int = 5, source_type: str | None = None) -> list[Evidence]:
        q = self._tokens(query)
        source_aliases = {"regulatory_knowledge": {"regulatory_knowledge", "announcement_policy"}, "business_knowledge": {"business_knowledge", "faq"}}
        accepted_types = source_aliases.get(source_type, {source_type}) if source_type else None
        candidates = [d for d in self.documents if not accepted_types or d.metadata.get("source_type") in accepted_types]
        document_frequency = Counter(token for d in candidates for token in set(self._tokens(d.content)))
        scored: list[Evidence] = []
        for document in candidates:
            tokens = self._tokens(document.content)
            counts = Counter(tokens)
            score = sum((counts[token] / (1 + len(tokens) / 500)) * (1.0 + 1.0 / document_frequency[token]) for token in q if token in counts)
            if score:
                scored.append(document.model_copy(update={"score": round(score, 6)}))
        return sorted(scored, key=lambda x: x.score, reverse=True)[:top_k]
