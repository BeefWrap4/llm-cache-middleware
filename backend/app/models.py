from __future__ import annotations

from typing import Literal
from pydantic import BaseModel, Field


class CacheContext(BaseModel):
    app_id: str = "ops-rag"
    workspace_id: str = "demo"
    subject_scope: str = "role:ops"
    context_mode: Literal["context_free", "shared", "multiturn", "personalized"] = "context_free"
    context_digest: str = "context-free:v1"
    prompt_version: str = "prompt-v1"
    llm_model: str = "Qwen2.5-VL-3B-Instruct"
    embedding_model: str = "BAAI/bge-m3"
    embedding_dimension: int = 1024
    knowledge_version: str = "kb-v1"
    response_format: str = "text"


class LookupRequest(BaseModel):
    query: str = Field(min_length=1, max_length=2_000)
    context: CacheContext = Field(default_factory=CacheContext)


class LookupResponse(BaseModel):
    status: Literal["exact_hit", "semantic_hit", "miss", "bypass", "error"]
    answer: str | None = None
    similarity: float | None = None
    fingerprint: str
    reason: str | None = None


class WriteRequest(BaseModel):
    query: str
    answer: str
    context: CacheContext = Field(default_factory=CacheContext)
    idempotency_key: str
    ttl_seconds: int = Field(default=600, ge=1, le=86_400)


class SessionCreate(BaseModel):
    app_id: str = "ops-agent"
    workspace_id: str = "demo"
    owner_subject: str = "demo-user"


class MessageAppend(BaseModel):
    owner_subject: str
    message_id: str
    role: Literal["user", "assistant", "tool"]
    content: str
    expected_last_seq: int = Field(ge=0)


class SummaryUpdate(BaseModel):
    owner_subject: str
    summary: str = Field(min_length=1, max_length=8_000)
    through_seq: int = Field(ge=0)
    expected_summary_version: int = Field(ge=0)


class StateUpdate(BaseModel):
    owner_subject: str
    value: str | int | float | bool
    expected_state_version: int = Field(ge=0)


class ContextRequest(BaseModel):
    owner_subject: str
    token_budget: int = Field(default=2_000, ge=128, le=16_000)
    allow_stateless: bool = False


class AvailabilityUpdate(BaseModel):
    cache: bool | None = None
    history: bool | None = None
    state: bool | None = None


class InvalidateRequest(BaseModel):
    app_id: str
    knowledge_version: str
    event_id: str = Field(default="manual", max_length=128)
