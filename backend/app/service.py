from __future__ import annotations

import hashlib
import math
import threading
import time
import uuid
from dataclasses import dataclass, field
import re

from .models import CacheContext, ContextRequest, LookupResponse, MessageAppend, StateUpdate, SummaryUpdate, WriteRequest


def vectorize(text: str, dimension: int) -> tuple[float, ...]:
    vector = [0.0] * dimension
    parts = re.findall(r"[\u4e00-\u9fff]+|[a-zA-Z0-9_-]+", text.lower())
    tokens: list[str] = []
    for part in parts:
        if re.fullmatch(r"[\u4e00-\u9fff]+", part) and len(part) > 1:
            tokens.extend(part[index:index + 2] for index in range(len(part) - 1))
        else:
            tokens.append(part)
    for token in tokens:
        digest = hashlib.sha256(token.encode()).digest()
        vector[int.from_bytes(digest[:4], "big") % dimension] += 1.0
    norm = math.sqrt(sum(item * item for item in vector)) or 1.0
    return tuple(item / norm for item in vector)


def similarity(left: tuple[float, ...], right: tuple[float, ...]) -> float:
    return sum(a * b for a, b in zip(left, right, strict=True))


def fingerprint(query: str, context: CacheContext) -> str:
    canonical = "|".join([
        context.app_id, context.workspace_id, context.subject_scope, context.context_mode,
        context.context_digest, context.prompt_version, context.llm_model,
        context.embedding_model, str(context.embedding_dimension), context.knowledge_version,
        context.response_format, " ".join(query.lower().split()),
    ])
    return hashlib.sha256(canonical.encode()).hexdigest()


@dataclass
class CacheEntry:
    query: str
    answer: str
    context: CacheContext
    fingerprint: str
    vector: tuple[float, ...]
    expires_at: float


@dataclass
class Session:
    session_id: str
    app_id: str
    workspace_id: str
    owner_subject: str
    messages: list[dict[str, object]] = field(default_factory=list)
    last_seq: int = 0
    row_version: int = 1
    summary: str | None = None
    summary_through_seq: int = 0
    summary_version: int = 0
    state: dict[str, str | int | float | bool] = field(default_factory=dict)
    state_version: int = 0


class CacheService:
    def __init__(self) -> None:
        self.entries: dict[str, CacheEntry] = {}
        self.embedding_cache: dict[str, tuple[float, ...]] = {}
        self.write_ids: dict[str, tuple[str, str]] = {}
        self.invalidation_events: set[str] = set()
        self.sessions: dict[str, Session] = {}
        self.lock = threading.RLock()
        self.metrics = {key: 0 for key in ("exact_hit", "semantic_hit", "miss", "bypass", "error", "writes", "cas_conflict", "history_degraded", "state_blocked", "invalidated")}
        self.semantic_threshold = 0.82
        self.cache_available = True
        self.history_available = True
        self.state_available = True

    def _embedding(self, text: str, context: CacheContext) -> tuple[float, ...]:
        key = hashlib.sha256(f"{context.embedding_model}|{context.embedding_dimension}|{text}".encode()).hexdigest()
        value = self.embedding_cache.get(key)
        if value is None:
            value = vectorize(text, context.embedding_dimension)
            self.embedding_cache[key] = value
        return value

    @staticmethod
    def _semantic_allowed(context: CacheContext) -> bool:
        return context.context_mode in {"context_free", "shared"}

    @staticmethod
    def _same_scope(a: CacheContext, b: CacheContext) -> bool:
        return (
            a.app_id, a.workspace_id, a.subject_scope, a.context_mode, a.context_digest,
            a.prompt_version, a.llm_model, a.embedding_model, a.embedding_dimension,
            a.knowledge_version, a.response_format,
        ) == (
            b.app_id, b.workspace_id, b.subject_scope, b.context_mode, b.context_digest,
            b.prompt_version, b.llm_model, b.embedding_model, b.embedding_dimension,
            b.knowledge_version, b.response_format,
        )

    def lookup(self, query: str, context: CacheContext) -> LookupResponse:
        key = fingerprint(query, context)
        if not self.cache_available:
            self.metrics["error"] += 1
            return LookupResponse(status="error", fingerprint=key, reason="RESULT_CACHE_UNAVAILABLE")
        if context.context_mode in {"multiturn", "personalized"}:
            self.metrics["bypass"] += 1
            return LookupResponse(status="bypass", fingerprint=key, reason="CONTEXT_NOT_SHAREABLE")
        with self.lock:
            entry = self.entries.get(key)
            if entry and entry.expires_at > time.time():
                self.metrics["exact_hit"] += 1
                return LookupResponse(status="exact_hit", answer=entry.answer, fingerprint=key, similarity=1.0)
            candidate: tuple[float, CacheEntry] | None = None
            query_vector = self._embedding(query, context)
            for item in self.entries.values():
                if item.expires_at <= time.time() or not self._same_scope(item.context, context):
                    continue
                score = similarity(query_vector, item.vector)
                if candidate is None or score > candidate[0]:
                    candidate = (score, item)
            if candidate and candidate[0] >= self.semantic_threshold:
                self.metrics["semantic_hit"] += 1
                return LookupResponse(status="semantic_hit", answer=candidate[1].answer, fingerprint=key, similarity=round(candidate[0], 4))
        self.metrics["miss"] += 1
        return LookupResponse(status="miss", fingerprint=key)

    def write(self, request: WriteRequest) -> str:
        if not self._semantic_allowed(request.context):
            raise ValueError("CACHE_WRITE_NOT_SHAREABLE")
        key = fingerprint(request.query, request.context)
        request_digest = hashlib.sha256(request.model_dump_json().encode()).hexdigest()
        with self.lock:
            previous = self.write_ids.get(request.idempotency_key)
            if previous:
                if previous[1] != request_digest:
                    raise ValueError("IDEMPOTENCY_CONFLICT")
                return previous[0]
            self.entries[key] = CacheEntry(
                query=request.query,
                answer=request.answer,
                context=request.context,
                fingerprint=key,
                vector=self._embedding(request.query, request.context),
                expires_at=time.time() + request.ttl_seconds,
            )
            self.write_ids[request.idempotency_key] = (key, request_digest)
            self.metrics["writes"] += 1
        return key

    def create_session(self, app_id: str, workspace_id: str, owner: str) -> Session:
        session = Session(f"ses_{uuid.uuid4().hex[:12]}", app_id, workspace_id, owner)
        self.sessions[session.session_id] = session
        return session

    def append(self, session_id: str, message: MessageAppend) -> Session:
        if not self.history_available:
            self.metrics["history_degraded"] += 1
            raise ConnectionError("SESSION_HISTORY_UNAVAILABLE")
        with self.lock:
            session = self.sessions[session_id]
            if session.owner_subject != message.owner_subject:
                raise PermissionError("SESSION_FORBIDDEN")
            existing = next((item for item in session.messages if item["message_id"] == message.message_id), None)
            if existing:
                if existing["content"] != message.content:
                    raise ValueError("IDEMPOTENCY_CONFLICT")
                return session
            if session.last_seq != message.expected_last_seq:
                self.metrics["cas_conflict"] += 1
                raise RuntimeError("SESSION_CONFLICT")
            session.last_seq += 1
            session.row_version += 1
            session.messages.append({"seq": session.last_seq, **message.model_dump(exclude={"expected_last_seq", "owner_subject"})})
            return session

    def update_summary(self, session_id: str, update: SummaryUpdate) -> Session:
        with self.lock:
            session = self.sessions[session_id]
            self._check_owner(session, update.owner_subject)
            if not self.history_available:
                self.metrics["history_degraded"] += 1
                raise ConnectionError("SESSION_HISTORY_UNAVAILABLE")
            if update.expected_summary_version != session.summary_version or update.through_seq < session.summary_through_seq or update.through_seq > session.last_seq:
                self.metrics["cas_conflict"] += 1
                raise RuntimeError("SUMMARY_CONFLICT")
            session.summary = update.summary
            session.summary_through_seq = update.through_seq
            session.summary_version += 1
            session.row_version += 1
            return session

    def update_state(self, session_id: str, key: str, update: StateUpdate) -> Session:
        if key not in {"station_id", "time_window", "maintenance_window", "risk_level"}:
            raise ValueError("STATE_KEY_NOT_ALLOWED")
        with self.lock:
            session = self.sessions[session_id]
            self._check_owner(session, update.owner_subject)
            if not self.state_available:
                self.metrics["state_blocked"] += 1
                raise ConnectionError("STATE_UNAVAILABLE")
            if update.expected_state_version != session.state_version:
                self.metrics["cas_conflict"] += 1
                raise RuntimeError("STATE_CONFLICT")
            session.state[key] = update.value
            session.state_version += 1
            session.row_version += 1
            return session

    def context(self, session_id: str, request: ContextRequest) -> dict[str, object]:
        session = self.sessions[session_id]
        self._check_owner(session, request.owner_subject)
        if not self.state_available:
            self.metrics["state_blocked"] += 1
            raise ConnectionError("STATE_UNAVAILABLE")
        if not self.history_available:
            self.metrics["history_degraded"] += 1
            if not request.allow_stateless:
                raise ConnectionError("SESSION_HISTORY_UNAVAILABLE")
            return {"session_id": session_id, "context_degraded": True, "summary": None, "messages": [], "state": session.state, "state_version": session.state_version, "context_digest": "stateless"}
        messages = [item for item in session.messages if int(item["seq"]) > session.summary_through_seq]
        digest_source = f"{session.summary}|{messages}|{session.state}|{session.summary_version}|{session.state_version}"
        return {"session_id": session_id, "context_degraded": False, "summary": session.summary, "messages": messages, "state": session.state, "state_version": session.state_version, "context_digest": hashlib.sha256(digest_source.encode()).hexdigest()}

    @staticmethod
    def _check_owner(session: Session, owner_subject: str) -> None:
        if session.owner_subject != owner_subject:
            raise PermissionError("SESSION_FORBIDDEN")

    def invalidate(self, app_id: str, knowledge_version: str, event_id: str = "manual") -> int:
        with self.lock:
            if event_id in self.invalidation_events:
                return 0
            keys = [key for key, entry in self.entries.items() if entry.context.app_id == app_id and entry.context.knowledge_version == knowledge_version]
            for key in keys:
                del self.entries[key]
            self.invalidation_events.add(event_id)
            self.metrics["invalidated"] += len(keys)
        return len(keys)
