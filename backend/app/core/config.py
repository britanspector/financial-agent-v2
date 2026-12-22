from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT_DIR = Path(__file__).resolve().parents[3]


class Settings(BaseSettings):
    database_url: str = "sqlite+aiosqlite:///./financial_agent.db"
    database_sync_url: str = "sqlite:///./financial_agent.db"
    redis_url: str | None = None
    approval_lock_ttl_seconds: int = 30
    approval_idempotency_ttl_seconds: int = 3600
    jwt_secret_key: str = "change-me-in-production"
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 480
    qwen_api_key: SecretStr | None = None
    qwen_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    qwen_planner_model: str = "qwen4-35b-a3b"
    qwen_writer_model: str = "qwen4-35b-a3b"
    qwen_fast_model: str = "deepseek-v4.1-flash-1214"
    eval_judge_model: str = "kimi-k3.1-pro"
    llm_fallback_models: str = "qwen4-35b-a3b,deepseek-v4.1-flash-1214,deepseek-v4.1-flash-1017,glm-5.4,kimi-k3.1-pro"
    qwen_embedding_model: str = "qwen3.7-text-embedding-flash"
    qwen_embedding_base_url: str = "https://dashscope.aliyuncs.com/api/v1/services/embeddings/text-embedding/text-embedding"
    qwen_embedding_dimension: int = 1024
    qwen_reranker_model: str = "qwen3.7-text-rerank"
    qwen_reranker_base_url: str = "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank"
    tushare_token: SecretStr | None = None
    tushare_base_url: str = "https://api.tushare.pro"
    knowledge_manifest_path: str = "data/knowledge/manifest.json"
    knowledge_index_path: str = "data/knowledge/index/embeddings.npz"
    context_strategy: Literal["summary_retrieval", "budgeted", "full_history"] = "summary_retrieval"
    context_history_budget_tokens: int = 2400
    context_recent_n: int = 4
    context_retrieval_top_k: int = 3
    memory_auto_extract_enabled: bool = True

    model_config = SettingsConfigDict(env_file=ROOT_DIR / ".env", env_file_encoding="utf-8", extra="ignore", case_sensitive=False)

    def repo_path(self, value: str) -> Path:
        path = Path(value)
        return path if path.is_absolute() else ROOT_DIR / path

    @property
    def fallback_model_list(self) -> list[str]:
        return [item.strip() for item in self.llm_fallback_models.split(",") if item.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
