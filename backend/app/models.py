from __future__ import annotations

from typing import Literal
from pydantic import BaseModel, Field


class CacheContext(BaseModel):
    app_id: str = "ops-rag"
    tenant_id: str = "enterprise"
    org_id: str = "network-ops"
    workspace_id: str = "demo"
    subject_scope: str = "role:ops"
    rbac_summary: str = "ops"
    context_mode: Literal["context_free", "shared", "multiturn", "personalized"] = "context_free"
    context_digest: str = "context-free:v1"
    prompt_version: str = "prompt-v1"
    llm_model: str = "Qwen2.5-VL-3B-Instruct"
    llm_revision: str = "local-pinned"
    llm_params_digest: str = "deterministic-v1"
    embedding_model: str = "BAAI/bge-m3"
    embedding_revision: str = "local-pinned"
    embedding_dimension: int = 1024
    embedding_normalization: Literal["l2", "none"] = "l2"
    distance_metric: Literal["cosine", "ip", "l2"] = "cosine"
    knowledge_version: str = "kb-v1"
    knowledge_version_seq: int = Field(default=1, ge=1)
    response_format: str = "text"
    output_schema_digest: str = "text-v1"
    policy_version: str = "policy-v1"
    namespace_version: int = Field(default=1, ge=1)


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
    covered_from_seq: int = Field(default=1, ge=1)
    source_digest: str | None = None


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


class KnowledgeVersionChanged(BaseModel):
    event_id: str
    event_type: Literal["index_activate", "document_withdraw", "acl_change"]
    kb_id: str
    previous_version_seq: int = Field(ge=0)
    version_seq: int = Field(ge=1)
    version_id: str
    payload_digest: str


class CachePolicyUpdate(BaseModel):
    app_id: str
    semantic_enabled: bool = True
    allowed_context_modes: list[Literal["context_free", "shared"]] = Field(default_factory=lambda: ["context_free", "shared"])
    exact_ttl_seconds: int = Field(default=600, ge=1, le=86_400)
    semantic_threshold: float = Field(default=0.82, ge=0.0, le=1.0)
    policy_version: str = "policy-v1"
