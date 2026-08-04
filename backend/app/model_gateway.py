from __future__ import annotations

import hashlib
import os
import time
from typing import Any, Protocol

import httpx

from .models import CacheContext, ModelAccessRequest, ModelAccessResponse, ModelUsage, WriteRequest


class Identity(Protocol):
    subject_id: str
    workspace_id: str
    roles: list[str]
    clearance: int


class UpstreamModelGateway:
    """OpenAI-compatible adapter; model routing and provider secrets stay upstream."""

    def __init__(self) -> None:
        self.base_url = os.getenv("ENTERPRISE_MODEL_GATEWAY_URL", os.getenv("MODEL_GATEWAY_URL", "")).rstrip("/")
        self.token = os.getenv("ENTERPRISE_MODEL_GATEWAY_TOKEN", "")

    def invoke(self, request: ModelAccessRequest) -> dict[str, Any]:
        if not self.base_url:
            raise RuntimeError("MODEL_GATEWAY_NOT_CONFIGURED")
        headers = {"x-request-id": request.request_id, "x-trace-id": request.trace_id}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        with httpx.Client(timeout=httpx.Timeout(request.timeout_ms / 1000, connect=10.0)) as client:
            response = client.post(
                f"{self.base_url}/v1/chat/completions",
                headers=headers,
                json={
                    "model": request.model_alias,
                    "messages": [item.model_dump(exclude_none=True) for item in request.messages],
                    "tools": request.tools or None,
                    "temperature": request.temperature,
                    "max_tokens": request.max_output_tokens,
                    "stream": False,
                    "metadata": {**request.metadata, "app_id": request.app_id, "workspace_id": request.workspace_id},
                },
            )
            response.raise_for_status()
        body = response.json()
        choice = body["choices"][0]
        message = choice.get("message", {})
        usage = body.get("usage", {})
        return {
            "model_revision": str(body.get("model", request.model_alias)),
            "finish_reason": choice.get("finish_reason", "stop"),
            "content": message.get("content"),
            "tool_calls": message.get("tool_calls") or [],
            "input_tokens": int(usage.get("prompt_tokens", 0)),
            "output_tokens": int(usage.get("completion_tokens", 0)),
        }


class DeterministicModelGateway:
    """Local contract fixture. The enterprise profile never enables it."""

    def invoke(self, request: ModelAccessRequest) -> dict[str, Any]:
        content = next((item.content for item in reversed(request.messages) if item.role == "user"), "")
        return {
            "model_revision": "contract-fixture-v1", "finish_reason": "stop",
            "content": f"模型网关测试响应：{content}", "tool_calls": [],
            "input_tokens": max(1, len(content) // 2), "output_tokens": max(1, len(content) // 4),
        }


class ConversationGateway:
    def __init__(self, cache_service: Any, upstream: Any) -> None:
        self.cache = cache_service
        self.upstream = upstream

    @staticmethod
    def _query(request: ModelAccessRequest) -> str:
        return next((item.content for item in reversed(request.messages) if item.role == "user"), request.messages[-1].content)

    @staticmethod
    def _context(request: ModelAccessRequest, identity: Identity, project: Any) -> CacheContext:
        context_mode = str(request.metadata.get("context_mode") or ("multiturn" if len(request.messages) > 1 else "context_free"))
        if context_mode not in {"context_free", "shared", "multiturn", "personalized"}:
            raise ValueError("CONTEXT_MODE_INVALID")
        digest = request.cache_policy.context_digest or hashlib.sha256("|".join(f"{item.role}:{item.content}" for item in request.messages[:-1]).encode()).hexdigest()
        return CacheContext(
            app_id=request.app_id, workspace_id=identity.workspace_id,
            subject_scope=f"subject:{identity.subject_id}|roles:{','.join(sorted(identity.roles))}|clearance:{identity.clearance}",
            rbac_summary=",".join(sorted(identity.roles)), context_mode=context_mode,
            context_digest=digest, prompt_version=request.prompt_revision,
            llm_model=request.model_alias, llm_revision="gateway-managed",
            llm_params_digest=hashlib.sha256(f"{request.temperature}:{request.max_output_tokens}".encode()).hexdigest(),
            knowledge_version=request.cache_policy.knowledge_version or project.knowledge_version,
            knowledge_version_seq=request.cache_policy.knowledge_version_seq or 1,
            output_schema_digest=request.output_contract_version, policy_version=project.policy_version,
        )

    def invoke(self, request: ModelAccessRequest, identity: Identity) -> ModelAccessResponse:
        started = time.perf_counter()
        if request.workspace_id != identity.workspace_id:
            raise PermissionError("WORKSPACE_FORBIDDEN")
        project = self.cache.get_project_by_app(request.app_id, identity.workspace_id)
        if not project.enabled:
            raise PermissionError("PROJECT_DISABLED")
        policy = self.cache.get_project_policy(project.project_id, identity.workspace_id)
        if request.cache_policy.mode not in policy.allowed_cache_modes:
            raise PermissionError("CACHE_MODE_NOT_ALLOWED")
        estimated_tokens = sum(max(1, len(item.content) // 3) for item in request.messages) + request.max_output_tokens
        self.cache.admit_model_request(project, estimated_tokens)
        request = request.model_copy(update={
            "cache_policy": request.cache_policy.model_copy(update={
                "fail_mode": policy.fail_mode,
                "policy_version": policy.policy_version,
                "semantic_threshold": policy.semantic_threshold,
                "ttl_seconds": min(request.cache_policy.ttl_seconds or policy.ttl_seconds, policy.ttl_seconds),
            })
        })
        query = self._query(request)
        context = self._context(request, identity, project)
        mode = request.cache_policy.mode
        cache_status = "off"
        if mode != "off":
            lookup = self.cache.lookup(query, context, allow_semantic=mode in {"exact_and_semantic", "shadow"})
            cache_status = lookup.status
            if lookup.status == "error" and request.cache_policy.fail_mode == "closed":
                self.cache.record_model_usage(project, 0, estimated_tokens)
                raise ConnectionError(lookup.reason or "RESULT_CACHE_UNAVAILABLE")
            if mode != "shadow" and lookup.status in {"exact_hit", "semantic_hit"}:
                self.cache.record_model_usage(project, 0, estimated_tokens)
                return ModelAccessResponse(
                    request_id=request.request_id, trace_id=request.trace_id, model_alias=request.model_alias,
                    model_revision="cached", finish_reason="stop", content=lookup.answer,
                    cache_status=lookup.status, usage=ModelUsage(input_tokens=0, output_tokens=0),
                    latency_ms=round((time.perf_counter() - started) * 1000, 3),
                )
            if mode == "shadow" and lookup.status in {"exact_hit", "semantic_hit"}:
                cache_status = "shadow_hit"
                self.cache.metrics["shadow_hit"] += 1
        try:
            upstream = self.upstream.invoke(request)
        except Exception:
            self.cache.record_model_usage(project, 0, estimated_tokens)
            raise
        content = upstream.get("content")
        if mode in {"exact", "exact_and_semantic"} and content:
            write = WriteRequest(
                query=query, answer=str(content), context=context, idempotency_key=request.request_id,
                ttl_seconds=request.cache_policy.ttl_seconds or 600,
            )
            try:
                if hasattr(self.cache, "enqueue_write"):
                    self.cache.enqueue_write(write)
                else:
                    self.cache.write(write)
            except Exception:
                if request.cache_policy.fail_mode == "closed":
                    self.cache.record_model_usage(project, int(upstream["input_tokens"]) + int(upstream["output_tokens"]), estimated_tokens)
                    raise
                cache_status = "error"
        self.cache.record_model_usage(project, int(upstream["input_tokens"]) + int(upstream["output_tokens"]), estimated_tokens)
        return ModelAccessResponse(
            request_id=request.request_id, trace_id=request.trace_id, model_alias=request.model_alias,
            model_revision=upstream["model_revision"], finish_reason=upstream["finish_reason"],
            content=content, tool_calls=upstream.get("tool_calls", []), cache_status=cache_status,
            usage=ModelUsage(input_tokens=upstream["input_tokens"], output_tokens=upstream["output_tokens"]),
            latency_ms=round((time.perf_counter() - started) * 1000, 3),
        )
