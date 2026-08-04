from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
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
    allow_semantic: bool = True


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
    metadata: dict[str, Any] = Field(default_factory=dict)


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


class KnowledgeVersionReconcile(BaseModel):
    kb_id: str
    version_seq: int = Field(ge=1)
    version_id: str
    snapshot_digest: str = Field(min_length=32, max_length=128)
    reason: Literal["event_gap", "disaster_recovery", "manual_rebuild"]


class CachePolicyUpdate(BaseModel):
    app_id: str
    semantic_enabled: bool = True
    allowed_context_modes: list[Literal["context_free", "shared"]] = Field(default_factory=lambda: ["context_free", "shared"])
    exact_ttl_seconds: int = Field(default=600, ge=1, le=86_400)
    semantic_threshold: float = Field(default=0.82, ge=0.0, le=1.0)
    policy_version: str = "policy-v1"


class ProjectCreate(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    app_id: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{1,63}$")
    owner: str = Field(min_length=2, max_length=120)
    environment: Literal["生产", "预发", "测试"] = "测试"


class ProjectUpdate(BaseModel):
    expected_row_version: int = Field(ge=1)
    name: str | None = Field(default=None, min_length=2, max_length=120)
    owner: str | None = Field(default=None, min_length=2, max_length=120)
    environment: Literal["生产", "预发", "测试"] | None = None
    enabled: bool | None = None
    knowledge_version: str | None = Field(default=None, min_length=1, max_length=128)


class ProjectView(BaseModel):
    project_id: str
    name: str
    app_id: str
    owner: str
    environment: Literal["生产", "预发", "测试"]
    workspace_id: str
    policy_version: str
    knowledge_version: str
    enabled: bool
    row_version: int
    created_at: datetime
    updated_at: datetime


class ProjectPolicyUpdate(BaseModel):
    expected_row_version: int = Field(ge=1)
    allowed_cache_modes: list[Literal["off", "exact", "exact_and_semantic", "shadow"]] | None = None
    default_cache_mode: Literal["off", "exact", "exact_and_semantic", "shadow"] | None = None
    fail_mode: Literal["open", "closed"] | None = None
    semantic_threshold: float | None = Field(default=None, ge=0.0, le=1.0)
    ttl_seconds: int | None = Field(default=None, ge=1, le=2_592_000)
    requests_per_minute: int | None = Field(default=None, ge=1, le=1_000_000)
    monthly_token_budget: int | None = Field(default=None, ge=1, le=10_000_000_000)


class ProjectPolicyView(BaseModel):
    project_id: str
    app_id: str
    workspace_id: str
    allowed_cache_modes: list[Literal["off", "exact", "exact_and_semantic", "shadow"]]
    default_cache_mode: Literal["off", "exact", "exact_and_semantic", "shadow"]
    fail_mode: Literal["open", "closed"]
    semantic_threshold: float
    ttl_seconds: int
    requests_per_minute: int
    monthly_token_budget: int
    policy_version: str
    row_version: int
    updated_at: datetime


class ProjectAuditView(BaseModel):
    audit_id: str
    project_id: str
    actor_subject: str
    action: str
    before_state: dict | None = None
    after_state: dict
    created_at: datetime


class DlqReplayRequest(BaseModel):
    idempotency_key: str = Field(min_length=1, max_length=256)


class ModelMessage(BaseModel):
    role: Literal["system", "user", "assistant", "tool"]
    content: str = Field(max_length=200_000)
    name: str | None = None
    tool_call_id: str | None = None


class ModelCachePolicy(BaseModel):
    mode: Literal["off", "exact", "exact_and_semantic", "shadow"] = "off"
    fail_mode: Literal["open", "closed"] = "open"
    policy_version: str = "cache-policy-v1"
    knowledge_version: str | None = None
    knowledge_version_seq: int | None = Field(default=None, ge=1)
    context_digest: str | None = None
    semantic_threshold: float | None = Field(default=None, ge=0, le=1)
    ttl_seconds: int | None = Field(default=None, ge=1, le=2_592_000)


class ModelAccessRequest(BaseModel):
    schema_version: Literal["model-access.v1"] = "model-access.v1"
    request_id: str
    trace_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    app_id: str
    workspace_id: str
    model_alias: str
    prompt_revision: str
    output_contract_version: str
    messages: list[ModelMessage] = Field(min_length=1, max_length=200)
    tools: list[dict] = Field(default_factory=list, max_length=128)
    temperature: float = Field(default=0, ge=0, le=2)
    max_output_tokens: int = Field(default=1024, ge=1, le=32768)
    stream: bool = False
    timeout_ms: int = Field(default=60_000, ge=100, le=600_000)
    cache_policy: ModelCachePolicy = Field(default_factory=ModelCachePolicy)
    metadata: dict[str, str | int | float | bool | None] = Field(default_factory=dict)


class ModelUsage(BaseModel):
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)


class ModelAccessResponse(BaseModel):
    schema_version: Literal["model-access.v1"] = "model-access.v1"
    request_id: str
    trace_id: str
    model_alias: str
    model_revision: str
    finish_reason: Literal["stop", "length", "tool_calls", "content_filter", "error"]
    content: str | None = None
    tool_calls: list[dict] = Field(default_factory=list)
    cache_status: Literal["off", "exact_hit", "semantic_hit", "miss", "bypass", "shadow_hit", "error"]
    usage: ModelUsage
    latency_ms: float = Field(ge=0)
    error: dict | None = None
