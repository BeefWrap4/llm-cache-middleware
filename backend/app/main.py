from __future__ import annotations

import os
import re
import uuid
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response

from .identity import EnterpriseIdentityClient, IdentityError, TrustedIdentity
from .model_gateway import ConversationGateway, DeterministicModelGateway, UpstreamModelGateway
from .models import AvailabilityUpdate, ContextRequest, DlqReplayRequest, InvalidateRequest, KnowledgeVersionChanged, KnowledgeVersionReconcile, LookupRequest, LookupResponse, MessageAppend, ModelAccessRequest, ModelAccessResponse, ProjectAuditView, ProjectCreate, ProjectPolicyUpdate, ProjectPolicyView, ProjectUpdate, ProjectView, SessionCreate, StateUpdate, SummaryUpdate, WriteRequest
from .observability import HttpObservability
from .service import CacheService

PROFILE = os.getenv("APP_PROFILE", "local")
service: Any = CacheService() if PROFILE == "local" else None
identity_client = EnterpriseIdentityClient() if PROFILE == "enterprise" and os.getenv("IAM_ISSUER_URL") else None
conversation_gateway: Any = ConversationGateway(service, DeterministicModelGateway()) if PROFILE == "local" else None
http_observability = HttpObservability("llm-cache-middleware")


@asynccontextmanager
async def lifespan(_: FastAPI):
    global service, conversation_gateway
    if PROFILE == "enterprise":
        from .enterprise import EnterpriseCacheService
        service = EnterpriseCacheService()
    upstream = UpstreamModelGateway() if PROFILE == "enterprise" else DeterministicModelGateway()
    conversation_gateway = ConversationGateway(service, upstream)
    try:
        yield
    finally:
        if identity_client is not None:
            await identity_client.aclose()


app = FastAPI(title="LLM Cache Middleware", version="0.2.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=[item.strip() for item in os.getenv("CORS_ALLOWED_ORIGINS", "http://localhost:3102,http://localhost:5172").split(",") if item.strip()], allow_methods=["*"], allow_headers=["*"])


@app.middleware("http")
async def authenticate(request: Request, call_next):
    started = http_observability.started()
    trace_id = request.headers.get("x-trace-id", "").lower()
    request.state.trace_id = trace_id if re.fullmatch(r"[a-f0-9]{32}", trace_id) else uuid.uuid4().hex
    request.state.request_id = request.headers.get("x-request-id") or f"req_{uuid.uuid4().hex[:20]}"
    public_paths = {"/api/v1/auth/config"}
    protected = request.url.path.startswith("/api/v1/") and request.url.path not in public_paths
    if identity_client is not None and protected:
        try:
            request.state.identity = await identity_client.verify(request.headers.get("Authorization"))
        except IdentityError as error:
            return JSONResponse(
                status_code=error.status_code,
                content={"detail": {"code": error.code, "retryable": error.retryable, "identity_source": "keycloak-oidc"}},
            )
    response = await call_next(request)
    http_observability.observe(method=request.method, path=request.url.path, status=response.status_code, started=started, trace_id=request.state.trace_id, request_id=request.state.request_id)
    response.headers["x-trace-id"] = request.state.trace_id
    response.headers["x-request-id"] = request.state.request_id
    return response


@app.get("/metrics", response_class=Response)
def prometheus_metrics() -> Response:
    return Response(http_observability.prometheus(), media_type="text/plain; version=0.0.4")


def trusted_identity(request: Request) -> TrustedIdentity | None:
    return getattr(request.state, "identity", None)


def effective_context(request: Request, context):
    identity = trusted_identity(request)
    if identity is None:
        return context
    if context.workspace_id != identity.workspace_id:
        raise HTTPException(403, {"code": "WORKSPACE_FORBIDDEN"})
    subject_scope = "|".join((
        f"subject:{identity.subject_id}",
        "roles:" + ",".join(sorted(identity.roles)),
        f"clearance:{identity.clearance}",
    ))
    return context.model_copy(update={"workspace_id": identity.workspace_id, "subject_scope": subject_scope})


def effective_owner(request: Request, owner_subject: str) -> str:
    identity = trusted_identity(request)
    if identity is None:
        return owner_subject
    if owner_subject != identity.subject_id:
        raise HTTPException(403, {"code": "OWNER_SUBJECT_FORBIDDEN"})
    return identity.subject_id


def require_role(request: Request, allowed: set[str]) -> None:
    identity = trusted_identity(request)
    if identity is not None and not set(identity.roles) & allowed:
        raise HTTPException(403, {"code": "ROLE_FORBIDDEN", "allowed": sorted(allowed)})


def cache_entries() -> int:
    return service.cache_entry_count() if PROFILE == "enterprise" else len(service.entries)


def session_count() -> int:
    return service.session_count() if PROFILE == "enterprise" else len(service.sessions)


def embedding_entries() -> int:
    return service.embedding_entry_count() if PROFILE == "enterprise" else len(service.embedding_cache)


def identity_scope(request: Request) -> tuple[str, str]:
    identity = trusted_identity(request)
    return (identity.workspace_id, identity.subject_id) if identity else ("demo", "local-user")


def effective_session_owner(request: Request, requested_owner: str) -> str:
    identity = trusted_identity(request)
    if identity is None:
        return requested_owner
    if identity.service:
        require_role(request, {"session-delegator"})
        return requested_owner
    if requested_owner != identity.subject_id:
        raise HTTPException(403, {"code": "OWNER_SUBJECT_FORBIDDEN"})
    return identity.subject_id


def session_scope(request: Request, requested_workspace: str | None, requested_owner: str | None) -> tuple[str, str]:
    identity = trusted_identity(request)
    if identity is None:
        return requested_workspace or "demo", requested_owner or "local-user"
    if identity.service:
        require_role(request, {"session-delegator"})
        if not requested_workspace or not requested_owner:
            raise HTTPException(422, {"code": "DELEGATED_SESSION_SCOPE_REQUIRED"})
        return requested_workspace, requested_owner
    if requested_workspace and requested_workspace != identity.workspace_id:
        raise HTTPException(403, {"code": "WORKSPACE_FORBIDDEN"})
    if requested_owner and requested_owner != identity.subject_id:
        raise HTTPException(403, {"code": "OWNER_SUBJECT_FORBIDDEN"})
    return identity.workspace_id, identity.subject_id


@app.get("/health/live")
def live() -> dict[str, str]: return {"status": "ok"}


@app.get("/health/ready")
def ready() -> Any:
    dependencies = service.health() if PROFILE == "enterprise" else {"contract_adapter": "ok"}
    if identity_client is not None:
        dependencies["iam"] = identity_client.health()
    iam_ready = identity_client is None or dependencies["iam"].get("status") == "ready"
    status = "ready" if service.state_available and iam_ready else "blocked"
    payload = {"status": status, "profile": PROFILE, "cache_entries": cache_entries(), "sessions": session_count(), "domains": {"cache_search": service.cache_available, "state_event_history": service.history_available, "postgres_state": service.state_available}, "dependencies": dependencies}
    return payload if status == "ready" else JSONResponse(status_code=503, content=payload)


@app.get("/api/v1/auth/config")
def auth_config() -> dict[str, str]:
    return {
        "authority": os.getenv("IAM_ISSUER_URL", "http://localhost:8180/realms/baseops"),
        "client_id": os.getenv("IDENTITY_BROWSER_CLIENT_ID", "cache-console"),
        "scope": "openid profile email",
    }


@app.get("/api/v1/auth/me")
def auth_me(request: Request) -> dict[str, Any]:
    identity = trusted_identity(request)
    if identity is None:
        raise HTTPException(401, {"code": "IDENTITY_CONTEXT_MISSING"})
    return identity.model_dump() | {"audience": os.getenv("IDENTITY_AUDIENCE", "local"), "provider": "keycloak"}


@app.get("/api/v1/projects", response_model=list[ProjectView])
def list_projects(request: Request) -> list[ProjectView]:
    workspace_id, _ = identity_scope(request)
    return service.list_projects(workspace_id)


@app.post("/api/v1/projects", response_model=ProjectView, status_code=201)
def create_project(project: ProjectCreate, request: Request) -> ProjectView:
    require_role(request, {"ops", "admin"})
    workspace_id, actor = identity_scope(request)
    try:
        return service.create_project(project, workspace_id, actor)
    except ValueError as error:
        raise HTTPException(409, {"code": str(error)}) from error


@app.patch("/api/v1/projects/{project_id}", response_model=ProjectView)
def update_project(project_id: str, update: ProjectUpdate, request: Request) -> ProjectView:
    require_role(request, {"ops", "admin"})
    workspace_id, actor = identity_scope(request)
    try:
        return service.update_project(project_id, update, workspace_id, actor)
    except KeyError:
        raise HTTPException(404, {"code": "PROJECT_NOT_FOUND"}) from None
    except RuntimeError as error:
        raise HTTPException(409, {"code": str(error)}) from error


@app.get("/api/v1/projects/{project_id}/policy", response_model=ProjectPolicyView)
def project_policy(project_id: str, request: Request) -> ProjectPolicyView:
    workspace_id, _ = identity_scope(request)
    try:
        return service.get_project_policy(project_id, workspace_id)
    except KeyError:
        raise HTTPException(404, {"code": "PROJECT_NOT_FOUND"}) from None


@app.put("/api/v1/projects/{project_id}/policy", response_model=ProjectPolicyView)
def update_project_policy(project_id: str, update: ProjectPolicyUpdate, request: Request) -> ProjectPolicyView:
    require_role(request, {"admin"})
    workspace_id, actor = identity_scope(request)
    try:
        return service.update_project_policy(project_id, update, workspace_id, actor)
    except KeyError:
        raise HTTPException(404, {"code": "PROJECT_NOT_FOUND"}) from None
    except RuntimeError as error:
        raise HTTPException(409, {"code": str(error)}) from error
    except ValueError as error:
        raise HTTPException(422, {"code": str(error)}) from error


@app.get("/api/v1/projects/{project_id}/audit", response_model=list[ProjectAuditView])
def project_audit(project_id: str, request: Request) -> list[ProjectAuditView]:
    require_role(request, {"ops", "admin"})
    workspace_id, _ = identity_scope(request)
    try:
        return service.list_project_audit(project_id, workspace_id)
    except KeyError:
        raise HTTPException(404, {"code": "PROJECT_NOT_FOUND"}) from None


@app.post("/api/v1/cache/lookup", response_model=LookupResponse)
def lookup(request: LookupRequest, http_request: Request) -> LookupResponse:
    return service.lookup(request.query, effective_context(http_request, request.context), allow_semantic=request.allow_semantic)


@app.post("/api/v1/model/invoke", response_model=ModelAccessResponse)
def invoke_model(model_request: ModelAccessRequest, request: Request) -> ModelAccessResponse:
    supplied_trace = request.headers.get("x-trace-id")
    supplied_request = request.headers.get("x-request-id")
    if supplied_trace and supplied_trace.lower() != model_request.trace_id:
        raise HTTPException(400, {"code": "TRACE_ID_MISMATCH"})
    if supplied_request and supplied_request != model_request.request_id:
        raise HTTPException(400, {"code": "REQUEST_ID_MISMATCH"})
    request.state.trace_id = model_request.trace_id
    request.state.request_id = model_request.request_id
    identity = trusted_identity(request)
    if identity is None:
        identity = TrustedIdentity(subject_id="local-user", workspace_id="demo", roles=["ops"], clearance=3, claim_version="local", expires_at=4_102_444_800, service=False)
    try:
        return conversation_gateway.invoke(model_request, identity)
    except KeyError:
        raise HTTPException(404, {"code": "PROJECT_NOT_REGISTERED"}) from None
    except PermissionError as error:
        raise HTTPException(403, {"code": str(error)}) from error
    except OverflowError as error:
        raise HTTPException(429, {"code": str(error), "retryable": True}) from error
    except (ConnectionError, RuntimeError) as error:
        raise HTTPException(503, {"code": str(error)}) from error


@app.post("/api/v1/cache/write", status_code=202)
def write(request: WriteRequest, http_request: Request) -> dict[str, str]:
    effective = request.model_copy(update={"context": effective_context(http_request, request.context)})
    try:
        fingerprint = service.enqueue_write(effective) if PROFILE == "enterprise" else service.write(effective)
        return {"status": "accepted", "fingerprint": fingerprint}
    except ValueError as error: raise HTTPException(409, str(error)) from error


@app.post("/api/v1/cache/invalidate")
def invalidate(request: InvalidateRequest, http_request: Request) -> dict[str, int]:
    require_role(http_request, {"ops", "admin"})
    return {"invalidated": service.invalidate(request.app_id, request.knowledge_version, request.event_id)}


@app.get("/api/v1/sessions")
def list_sessions(request: Request, app_id: str, workspace_id: str | None = None, owner_subject: str | None = None) -> list[dict[str, object]]:
    workspace_id, owner = session_scope(request, workspace_id, owner_subject)
    return [vars(item) for item in service.list_sessions(app_id, workspace_id, owner)]


@app.post("/api/v1/sessions", status_code=201)
def create_session(request: SessionCreate, http_request: Request) -> dict[str, object]:
    workspace_id, owner = session_scope(http_request, request.workspace_id, request.owner_subject)
    return vars(service.create_session(request.app_id, workspace_id, owner))


@app.post("/api/v1/sessions/{session_id}/messages")
def append_message(session_id: str, request: MessageAppend, http_request: Request) -> dict[str, object]:
    effective = request.model_copy(update={"owner_subject": effective_session_owner(http_request, request.owner_subject)})
    try: return vars(service.append(session_id, effective))
    except KeyError: raise HTTPException(404, "SESSION_NOT_FOUND") from None
    except PermissionError as error: raise HTTPException(403, str(error)) from error
    except ConnectionError as error: raise HTTPException(503, str(error)) from error
    except (ValueError, RuntimeError) as error: raise HTTPException(409, str(error)) from error


@app.delete("/api/v1/sessions/{session_id}", status_code=204)
def delete_session(session_id: str, http_request: Request, owner_subject: str | None = None) -> Response:
    identity = trusted_identity(http_request)
    requested_owner = owner_subject or (identity.subject_id if identity else "local-user")
    owner = effective_session_owner(http_request, requested_owner)
    try:
        service.delete_session(session_id, owner)
        return Response(status_code=204)
    except KeyError:
        raise HTTPException(404, "SESSION_NOT_FOUND") from None
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error


@app.put("/api/v1/sessions/{session_id}/summary")
def update_summary(session_id: str, request: SummaryUpdate, http_request: Request) -> dict[str, object]:
    effective = request.model_copy(update={"owner_subject": effective_session_owner(http_request, request.owner_subject)})
    try: return vars(service.update_summary(session_id, effective))
    except KeyError: raise HTTPException(404, "SESSION_NOT_FOUND") from None
    except PermissionError as error: raise HTTPException(403, str(error)) from error
    except ConnectionError as error: raise HTTPException(503, str(error)) from error
    except RuntimeError as error: raise HTTPException(409, str(error)) from error


@app.put("/api/v1/sessions/{session_id}/state/{key}")
def update_state(session_id: str, key: str, request: StateUpdate, http_request: Request) -> dict[str, object]:
    effective = request.model_copy(update={"owner_subject": effective_session_owner(http_request, request.owner_subject)})
    try: return vars(service.update_state(session_id, key, effective))
    except KeyError: raise HTTPException(404, "SESSION_NOT_FOUND") from None
    except PermissionError as error: raise HTTPException(403, str(error)) from error
    except ConnectionError as error: raise HTTPException(503, str(error)) from error
    except (ValueError, RuntimeError) as error: raise HTTPException(409, str(error)) from error


@app.post("/api/v1/sessions/{session_id}/context")
def context(session_id: str, request: ContextRequest, http_request: Request) -> dict[str, object]:
    effective = request.model_copy(update={"owner_subject": effective_session_owner(http_request, request.owner_subject)})
    try: return service.context(session_id, effective)
    except KeyError: raise HTTPException(404, "SESSION_NOT_FOUND") from None
    except PermissionError as error: raise HTTPException(403, str(error)) from error
    except ConnectionError as error: raise HTTPException(503, str(error)) from error


@app.get("/api/v1/metrics")
def metrics() -> dict[str, object]: return {**service.metrics, "cache_entries": cache_entries(), "embedding_entries": embedding_entries(), "sessions": session_count(), "semantic_threshold": service.semantic_threshold, "cache_available": service.cache_available, "history_available": service.history_available, "state_available": service.state_available}


@app.post("/internal/v1/knowledge-version-events")
def consume_knowledge_version(event: KnowledgeVersionChanged, request: Request) -> dict[str, object]:
    require_role(request, {"admin", "knowledge-version-publisher"})
    return service.consume_version_event(event)


@app.post("/internal/v1/knowledge-version-reconcile")
def reconcile_knowledge_version(snapshot: KnowledgeVersionReconcile, request: Request) -> dict[str, object]:
    require_role(request, {"admin", "knowledge-version-publisher"})
    try:
        return service.reconcile_version(snapshot)
    except RuntimeError as error:
        raise HTTPException(409, {"code": str(error)}) from error


@app.get("/internal/v1/knowledge-version-state/{kb_id}")
def knowledge_version_state(kb_id: str, request: Request) -> dict[str, object]:
    require_role(request, {"admin", "knowledge-version-publisher"})
    return service.version_state(kb_id)


@app.get("/api/v1/writeback/status")
def writeback_status(request: Request) -> dict[str, object]:
    require_role(request, {"ops", "admin"})
    return service.stream_status()


@app.get("/api/v1/writeback/dlq")
def writeback_dlq(request: Request) -> list[dict[str, object]]:
    require_role(request, {"ops", "admin"})
    return service.list_dlq()


@app.post("/api/v1/writeback/dlq:replay")
def replay_writeback_dlq(body: DlqReplayRequest, request: Request) -> dict[str, object]:
    require_role(request, {"admin"})
    try:
        return service.replay_dlq(body.idempotency_key)
    except KeyError:
        raise HTTPException(404, {"code": "DLQ_ITEM_NOT_FOUND"}) from None
    except ValueError as error:
        raise HTTPException(409, {"code": str(error)}) from error


@app.put("/api/v1/admin/cache-availability")
def availability(available: bool, request: Request) -> dict[str, bool]:
    require_role(request, {"admin"})
    service.cache_available=available
    return {"available": available}


@app.put("/api/v1/admin/availability")
def domain_availability(request: AvailabilityUpdate, http_request: Request) -> dict[str, bool]:
    require_role(http_request, {"admin"})
    if request.cache is not None: service.cache_available = request.cache
    if request.history is not None: service.history_available = request.history
    if request.state is not None: service.state_available = request.state
    return {"cache": service.cache_available, "history": service.history_available, "state": service.state_available}
