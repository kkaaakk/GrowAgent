"""Non-secret settings shared by tools, the API and the knowledge platform."""

import os
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, model_validator

Provider = Literal["deepseek", "volcengine", "dashscope"]
_DEFAULT_MODELS = {
    "dashscope": "qwen-plus",
    "deepseek": "deepseek-flash",
    "volcengine": "doubao-seed-2-0-mini-260428",
}


class ConfigurationError(ValueError):
    """An operator setting is missing or invalid."""


class Settings(BaseModel):
    model_config = ConfigDict(frozen=True)

    provider: Provider
    model: str
    router_model: str = "qwen-flash"
    summary_model: str = "qwen-flash"
    recent_turns: PositiveInt = 4
    summary_threshold_chars: PositiveInt = 12000
    memory_enabled: bool = True
    memory_model: str = "qwen-flash"
    memory_profile_chars: PositiveInt = 6000
    memory_progress_chars: PositiveInt = 8000
    workspace_dir: str = ".workspace"
    file_max_bytes: PositiveInt = 262144
    file_read_chars: PositiveInt = 6000
    file_search_results: PositiveInt = 20
    file_list_limit: PositiveInt = 200
    settled_token_limit: PositiveInt | None = None
    max_model_calls: PositiveInt = 32
    max_tool_calls: PositiveInt = 16
    max_search_calls: PositiveInt = 8
    l1_enabled: bool = True
    evidence_preview_chars: int = Field(default=360, ge=64, le=1600)
    tavily_enabled: bool = False
    request_timeout_seconds: PositiveInt = 90
    rag_enabled: bool = True
    rag_docling_artifacts: str = ""
    rag_embedding_model: str = "BAAI/bge-m3"
    rag_embedding_path: str = ".tmp/rag_models/bge-m3"
    rag_embedding_device: str = "cpu"
    rag_embedding_batch_size: PositiveInt = 8
    rag_embedding_max_length: int = Field(default=512, ge=64, le=8192)
    rag_chunk_max_tokens: int = Field(default=480, ge=64, le=8192)
    rag_milvus_uri: str = "http://127.0.0.1:19530"
    rag_milvus_token: str = ""
    rag_collection: str = "grow_knowledge_v1"
    rag_analyzer: str = "chinese"
    rag_candidate_k: int = Field(default=20, ge=1, le=200)
    rag_top_k: int = Field(default=5, ge=1, le=20)
    rag_rrf_k: int = Field(default=60, ge=1, le=1000)
    rag_reranker_enabled: bool = False
    rag_reranker_model: str = "BAAI/bge-reranker-v2-m3"
    rag_reranker_path: str = ".tmp/rag_models/bge-reranker-v2-m3"
    wiki_auto_save: bool = True

    @model_validator(mode="after")
    def validate_rag_limits(self) -> "Settings":
        if self.rag_top_k > self.rag_candidate_k:
            raise ValueError("POR_RAG_TOP_K must not exceed POR_RAG_CANDIDATE_K.")
        return self

    @classmethod
    def from_env(cls) -> "Settings":
        provider = os.environ.get("POR_PROVIDER", "").strip() or "dashscope"
        if provider not in _DEFAULT_MODELS:
            raise ConfigurationError(
                "POR_PROVIDER must be dashscope, deepseek or volcengine."
            )
        evidence_preview = positive_env("POR_EVIDENCE_PREVIEW_CHARS", 360)
        if not 64 <= evidence_preview <= 1600:
            raise ConfigurationError(
                "POR_EVIDENCE_PREVIEW_CHARS must be between 64 and 1600."
            )
        light = "qwen-flash" if provider == "dashscope" else _DEFAULT_MODELS[provider]
        return cls(
            provider=provider,
            model=os.environ.get("POR_MODEL", "").strip() or _DEFAULT_MODELS[provider],
            router_model=os.getenv("POR_ROUTER_MODEL") or light,
            summary_model=os.getenv("POR_SUMMARY_MODEL") or light,
            recent_turns=positive_env("POR_RECENT_TURNS", 4),
            summary_threshold_chars=positive_env("POR_SUMMARY_THRESHOLD_CHARS", 12000),
            memory_enabled=flag_env("POR_ENABLE_MEMORY", True),
            memory_model=os.getenv("POR_MEMORY_MODEL") or "qwen-flash",
            memory_profile_chars=positive_env("POR_MEMORY_PROFILE_CHARS", 6000),
            memory_progress_chars=positive_env("POR_MEMORY_PROGRESS_CHARS", 8000),
            workspace_dir=os.getenv("POR_WORKSPACE_DIR", "").strip() or ".workspace",
            file_max_bytes=positive_env("POR_FILE_MAX_BYTES", 262144),
            file_read_chars=positive_env("POR_FILE_READ_CHARS", 6000),
            file_search_results=positive_env("POR_FILE_SEARCH_RESULTS", 20),
            file_list_limit=positive_env("POR_FILE_LIST_LIMIT", 200),
            request_timeout_seconds=positive_env("POR_REQUEST_TIMEOUT_SECONDS", 90),
            settled_token_limit=positive_env("POR_TOKEN_LIMIT"),
            max_model_calls=positive_env("POR_MAX_MODEL_CALLS", 32),
            max_tool_calls=positive_env("POR_MAX_TOOL_CALLS", 16),
            max_search_calls=positive_env("POR_MAX_SEARCH_CALLS", 8),
            l1_enabled=flag_env("POR_L1_ENABLED", True),
            evidence_preview_chars=evidence_preview,
            tavily_enabled=flag_env("POR_ENABLE_TAVILY", False),
            rag_enabled=flag_env("POR_ENABLE_RAG", True),
            rag_docling_artifacts=os.getenv("POR_RAG_DOCLING_ARTIFACTS", "").strip(),
            rag_embedding_model=os.getenv("POR_RAG_EMBEDDING_MODEL", "").strip()
            or "BAAI/bge-m3",
            rag_embedding_path=os.getenv("POR_RAG_EMBEDDING_PATH", "").strip()
            or ".tmp/rag_models/bge-m3",
            rag_embedding_device=os.getenv("POR_RAG_DEVICE", "").strip() or "cpu",
            rag_embedding_batch_size=positive_env("POR_RAG_EMBEDDING_BATCH_SIZE", 8),
            rag_embedding_max_length=positive_env("POR_RAG_EMBEDDING_MAX_LENGTH", 512),
            rag_chunk_max_tokens=positive_env("POR_RAG_CHUNK_MAX_TOKENS", 480),
            rag_milvus_uri=os.getenv("POR_RAG_MILVUS_URI", "").strip()
            or "http://127.0.0.1:19530",
            rag_milvus_token=os.getenv("POR_RAG_MILVUS_TOKEN", "").strip(),
            rag_collection=os.getenv("POR_RAG_COLLECTION", "").strip()
            or "grow_knowledge_v1",
            rag_analyzer=os.getenv("POR_RAG_ANALYZER", "").strip() or "chinese",
            rag_candidate_k=positive_env("POR_RAG_CANDIDATE_K", 20),
            rag_top_k=positive_env("POR_RAG_TOP_K", 5),
            rag_rrf_k=positive_env("POR_RAG_RRF_K", 60),
            rag_reranker_enabled=flag_env("POR_RAG_RERANKER_ENABLED", False),
            rag_reranker_model=os.getenv("POR_RAG_RERANKER_MODEL", "").strip()
            or "BAAI/bge-reranker-v2-m3",
            rag_reranker_path=os.getenv("POR_RAG_RERANKER_PATH", "").strip()
            or ".tmp/rag_models/bge-reranker-v2-m3",
            wiki_auto_save=flag_env("POR_WIKI_AUTO_SAVE", True),
        )


def positive_env(name: str, default: int | None = None) -> int | None:
    value = os.environ.get(name, "").strip()
    if not value:
        return default
    try:
        result = int(value)
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be a positive integer.") from exc
    if result < 1:
        raise ConfigurationError(f"{name} must be a positive integer.")
    return result


def flag_env(name: str, default: bool) -> bool:
    value = os.environ.get(name, "").strip().lower()
    if not value:
        return default
    if value not in {"true", "false", "1", "0"}:
        raise ConfigurationError(f"{name} must be true or false.")
    return value in {"true", "1"}
