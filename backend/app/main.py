from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware

from .models import AvailabilityUpdate, ContextRequest, InvalidateRequest, LookupRequest, LookupResponse, MessageAppend, SessionCreate, StateUpdate, SummaryUpdate, WriteRequest
from .service import CacheService

PROFILE = os.getenv("APP_PROFILE", "local")
service: Any = CacheService() if PROFILE == "local" else None


@asynccontextmanager
async def lifespan(_: FastAPI):
    global service
    if PROFILE == "enterprise":
        from .enterprise import EnterpriseCacheService
        service = EnterpriseCacheService()
    yield


app = FastAPI(title="LLM Cache Middleware", version="0.2.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["http://localhost:3102", "http://localhost:5172"], allow_methods=["*"], allow_headers=["*"])


def cache_entries() -> int:
    return service.cache_entry_count() if PROFILE == "enterprise" else len(service.entries)


def session_count() -> int:
    return service.session_count() if PROFILE == "enterprise" else len(service.sessions)


def embedding_entries() -> int:
    return service.embedding_entry_count() if PROFILE == "enterprise" else len(service.embedding_cache)


@app.get("/health/live")
def live() -> dict[str, str]: return {"status": "ok"}


@app.get("/health/ready")
def ready() -> dict[str, object]: return {"status": "ready" if service.state_available else "blocked", "profile": PROFILE, "cache_entries": cache_entries(), "sessions": session_count(), "domains": {"cache_search": service.cache_available, "state_event_history": service.history_available, "postgres_state": service.state_available}, "dependencies": service.health() if PROFILE == "enterprise" else {"contract_adapter": "ok"}}


@app.post("/api/v1/cache/lookup", response_model=LookupResponse)
def lookup(request: LookupRequest) -> LookupResponse: return service.lookup(request.query, request.context)


@app.post("/api/v1/cache/write", status_code=202)
def write(request: WriteRequest) -> dict[str, str]:
    try: return {"status": "accepted", "fingerprint": service.write(request)}
    except ValueError as error: raise HTTPException(409, str(error)) from error


@app.post("/api/v1/cache/invalidate")
def invalidate(request: InvalidateRequest) -> dict[str, int]: return {"invalidated": service.invalidate(request.app_id, request.knowledge_version, request.event_id)}


@app.post("/api/v1/sessions", status_code=201)
def create_session(request: SessionCreate) -> dict[str, object]: return vars(service.create_session(request.app_id, request.workspace_id, request.owner_subject))


@app.post("/api/v1/sessions/{session_id}/messages")
def append_message(session_id: str, request: MessageAppend) -> dict[str, object]:
    try: return vars(service.append(session_id, request))
    except KeyError: raise HTTPException(404, "SESSION_NOT_FOUND") from None
    except PermissionError as error: raise HTTPException(403, str(error)) from error
    except ConnectionError as error: raise HTTPException(503, str(error)) from error
    except (ValueError, RuntimeError) as error: raise HTTPException(409, str(error)) from error


@app.put("/api/v1/sessions/{session_id}/summary")
def update_summary(session_id: str, request: SummaryUpdate) -> dict[str, object]:
    try: return vars(service.update_summary(session_id, request))
    except KeyError: raise HTTPException(404, "SESSION_NOT_FOUND") from None
    except PermissionError as error: raise HTTPException(403, str(error)) from error
    except ConnectionError as error: raise HTTPException(503, str(error)) from error
    except RuntimeError as error: raise HTTPException(409, str(error)) from error


@app.put("/api/v1/sessions/{session_id}/state/{key}")
def update_state(session_id: str, key: str, request: StateUpdate) -> dict[str, object]:
    try: return vars(service.update_state(session_id, key, request))
    except KeyError: raise HTTPException(404, "SESSION_NOT_FOUND") from None
    except PermissionError as error: raise HTTPException(403, str(error)) from error
    except ConnectionError as error: raise HTTPException(503, str(error)) from error
    except (ValueError, RuntimeError) as error: raise HTTPException(409, str(error)) from error


@app.post("/api/v1/sessions/{session_id}/context")
def context(session_id: str, request: ContextRequest) -> dict[str, object]:
    try: return service.context(session_id, request)
    except KeyError: raise HTTPException(404, "SESSION_NOT_FOUND") from None
    except PermissionError as error: raise HTTPException(403, str(error)) from error
    except ConnectionError as error: raise HTTPException(503, str(error)) from error


@app.get("/api/v1/metrics")
def metrics() -> dict[str, object]: return {**service.metrics, "cache_entries": cache_entries(), "embedding_entries": embedding_entries(), "sessions": session_count(), "semantic_threshold": service.semantic_threshold, "cache_available": service.cache_available, "history_available": service.history_available, "state_available": service.state_available}


@app.put("/api/v1/admin/cache-availability")
def availability(available: bool) -> dict[str, bool]: service.cache_available=available; return {"available": available}


@app.put("/api/v1/admin/availability")
def domain_availability(request: AvailabilityUpdate) -> dict[str, bool]:
    if request.cache is not None: service.cache_available = request.cache
    if request.history is not None: service.history_available = request.history
    if request.state is not None: service.state_available = request.state
    return {"cache": service.cache_available, "history": service.history_available, "state": service.state_available}
