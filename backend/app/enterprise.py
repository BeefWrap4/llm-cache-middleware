from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from typing import Any

import httpx
import psycopg
import redis
from redisvl.extensions.cache.llm import SemanticCache
from redisvl.query.filter import Tag
from redisvl.utils.vectorize import CustomTextVectorizer

from .models import CacheContext, ContextRequest, MessageAppend, StateUpdate, SummaryUpdate, WriteRequest
from .service import Session, fingerprint


class EnterpriseCacheService:
    """RedisVL result cache + Redis hot state + PostgreSQL durable session state."""

    def __init__(self) -> None:
        self.cache_redis = redis.Redis.from_url(os.environ["REDIS_CACHE_URL"], decode_responses=True)
        self.state_redis = redis.Redis.from_url(os.environ["REDIS_STATE_URL"], decode_responses=True)
        self.db = psycopg.connect(os.environ["POSTGRES_DSN"], autocommit=False)
        self.model_url = os.environ["MODEL_GATEWAY_URL"].rstrip("/")
        self.client = httpx.Client(timeout=httpx.Timeout(180.0, connect=10.0))
        self.semantic_threshold = float(os.getenv("SEMANTIC_SIMILARITY_THRESHOLD", "0.82"))
        self.cache_available = True
        self.history_available = True
        self.state_available = True
        self.metrics = {key: 0 for key in ("exact_hit", "semantic_hit", "miss", "bypass", "error", "writes", "cas_conflict", "history_degraded", "state_blocked", "invalidated")}
        self._migrate()
        vectorizer = CustomTextVectorizer(self._embedding_uncached, embed_many=self._embedding_many_uncached)
        self.semantic = SemanticCache(
            name=os.getenv("REDISVL_CACHE_INDEX", "llm-semantic-cache"),
            redis_client=self.cache_redis,
            vectorizer=vectorizer,
            distance_threshold=1.0 - self.semantic_threshold,
            filterable_fields=[
                {"name": "scope", "type": "tag"},
                {"name": "app_id", "type": "tag"},
                {"name": "knowledge_version", "type": "tag"},
            ],
        )
        self.cache_redis.ping()
        self.state_redis.ping()

    def _migrate(self) -> None:
        with self.db.cursor() as cursor:
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS cache_sessions(
                  session_id TEXT PRIMARY KEY, app_id TEXT NOT NULL, workspace_id TEXT NOT NULL,
                  owner_subject TEXT NOT NULL, messages JSONB NOT NULL DEFAULT '[]'::jsonb,
                  last_seq INTEGER NOT NULL DEFAULT 0, row_version INTEGER NOT NULL DEFAULT 1,
                  summary TEXT, summary_through_seq INTEGER NOT NULL DEFAULT 0,
                  summary_version INTEGER NOT NULL DEFAULT 0,
                  state JSONB NOT NULL DEFAULT '{}'::jsonb, state_version INTEGER NOT NULL DEFAULT 0,
                  created_at TIMESTAMPTZ NOT NULL DEFAULT now(), updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                CREATE TABLE IF NOT EXISTS cache_invalidation_events(
                  event_id TEXT PRIMARY KEY, app_id TEXT NOT NULL, knowledge_version TEXT NOT NULL,
                  invalidated_count INTEGER NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                """
            )
        self.db.commit()

    def _embedding_uncached(self, text: str) -> list[float]:
        response = self.client.post(f"{self.model_url}/v1/embeddings", json={"texts": [text], "input_type": "query"})
        response.raise_for_status()
        return [float(item) for item in response.json()["vectors"][0]]

    def _embedding_many_uncached(self, texts: list[str]) -> list[list[float]]:
        response = self.client.post(f"{self.model_url}/v1/embeddings", json={"texts": texts, "input_type": "query"})
        response.raise_for_status()
        return [[float(item) for item in vector] for vector in response.json()["vectors"]]

    def _embedding(self, text: str, context: CacheContext) -> list[float]:
        key = "embedding:" + hashlib.sha256(f"{context.embedding_model}|{text}".encode()).hexdigest()
        cached = self.cache_redis.get(key)
        if cached:
            return list(json.loads(cached))
        vector = self._embedding_uncached(text)
        self.cache_redis.setex(key, 86_400, json.dumps(vector))
        return vector

    @staticmethod
    def _scope(context: CacheContext) -> str:
        canonical = "|".join([
            context.app_id, context.workspace_id, context.subject_scope, context.context_mode,
            context.context_digest, context.prompt_version, context.llm_model,
            context.embedding_model, str(context.embedding_dimension), context.knowledge_version,
            context.response_format,
        ])
        return hashlib.sha256(canonical.encode()).hexdigest()

    def lookup(self, query: str, context: CacheContext):
        from .models import LookupResponse

        key = fingerprint(query, context)
        if not self.cache_available:
            self.metrics["error"] += 1
            return LookupResponse(status="error", fingerprint=key, reason="RESULT_CACHE_UNAVAILABLE")
        if context.context_mode in {"multiturn", "personalized"}:
            self.metrics["bypass"] += 1
            return LookupResponse(status="bypass", fingerprint=key, reason="CONTEXT_NOT_SHAREABLE")
        exact = self.cache_redis.get(f"cache:exact:{key}")
        if exact:
            self.metrics["exact_hit"] += 1
            return LookupResponse(status="exact_hit", answer=json.loads(exact)["answer"], fingerprint=key, similarity=1.0)
        vector = self._embedding(query, context)
        hits = self.semantic.check(
            prompt=query,
            vector=vector,
            filter_expression=Tag("scope") == self._scope(context),
            distance_threshold=1.0 - self.semantic_threshold,
        )
        if hits:
            hit = hits[0]
            distance = float(hit.get("vector_distance", hit.get("distance", 1.0)))
            self.metrics["semantic_hit"] += 1
            return LookupResponse(status="semantic_hit", answer=str(hit["response"]), fingerprint=key, similarity=round(1.0 - distance, 4))
        self.metrics["miss"] += 1
        return LookupResponse(status="miss", fingerprint=key)

    def write(self, request: WriteRequest) -> str:
        if request.context.context_mode not in {"context_free", "shared"}:
            raise ValueError("CACHE_WRITE_NOT_SHAREABLE")
        key = fingerprint(request.query, request.context)
        idempotency = f"cache:write-id:{request.idempotency_key}"
        request_digest = hashlib.sha256(request.model_dump_json().encode()).hexdigest()
        previous_raw = self.cache_redis.get(idempotency)
        if previous_raw:
            try:
                previous = json.loads(previous_raw)
            except json.JSONDecodeError:
                previous = {"fingerprint": previous_raw, "request_digest": None}
            if previous["fingerprint"] != key or (previous.get("request_digest") and previous["request_digest"] != request_digest):
                raise ValueError("IDEMPOTENCY_CONFLICT")
            return key
        vector = self._embedding(request.query, request.context)
        semantic_id = self.semantic.store(
            prompt=request.query,
            response=request.answer,
            vector=vector,
            filters={
                "scope": self._scope(request.context),
                "app_id": request.context.app_id,
                "knowledge_version": request.context.knowledge_version,
            },
            metadata={"fingerprint": key, "workspace_id": request.context.workspace_id},
            ttl=request.ttl_seconds,
        )
        payload = json.dumps({"answer": request.answer, "semantic_id": semantic_id}, ensure_ascii=False)
        self.cache_redis.setex(f"cache:exact:{key}", request.ttl_seconds, payload)
        self.cache_redis.setex(idempotency, request.ttl_seconds, json.dumps({"fingerprint": key, "request_digest": request_digest}))
        version_set = f"cache:version:{request.context.app_id}:{request.context.knowledge_version}"
        self.cache_redis.sadd(version_set, f"cache:exact:{key}", semantic_id)
        self.cache_redis.expire(version_set, max(request.ttl_seconds, 86_400))
        self.metrics["writes"] += 1
        return key

    def create_session(self, app_id: str, workspace_id: str, owner: str) -> Session:
        session = Session(f"ses_{uuid.uuid4().hex[:12]}", app_id, workspace_id, owner)
        with self.db.cursor() as cursor:
            cursor.execute(
                "INSERT INTO cache_sessions(session_id,app_id,workspace_id,owner_subject) VALUES(%s,%s,%s,%s)",
                (session.session_id, app_id, workspace_id, owner),
            )
        self.db.commit()
        self._cache_session(session)
        return session

    def _row_to_session(self, row: tuple[Any, ...]) -> Session:
        return Session(
            session_id=row[0], app_id=row[1], workspace_id=row[2], owner_subject=row[3],
            messages=list(row[4]), last_seq=int(row[5]), row_version=int(row[6]),
            summary=row[7], summary_through_seq=int(row[8]), summary_version=int(row[9]),
            state=dict(row[10]), state_version=int(row[11]),
        )

    def _load_session(self, session_id: str, *, for_update: bool = False) -> Session:
        suffix = " FOR UPDATE" if for_update else ""
        with self.db.cursor() as cursor:
            cursor.execute(
                "SELECT session_id,app_id,workspace_id,owner_subject,messages,last_seq,row_version,summary,summary_through_seq,summary_version,state,state_version "
                f"FROM cache_sessions WHERE session_id=%s{suffix}", (session_id,),
            )
            row = cursor.fetchone()
        if not row:
            raise KeyError(session_id)
        return self._row_to_session(row)

    def _cache_session(self, session: Session) -> None:
        self.state_redis.setex(f"session:{session.session_id}", 3600, json.dumps(vars(session), ensure_ascii=False))

    @staticmethod
    def _check_owner(session: Session, owner_subject: str) -> None:
        if session.owner_subject != owner_subject:
            raise PermissionError("SESSION_FORBIDDEN")

    def append(self, session_id: str, message: MessageAppend) -> Session:
        if not self.history_available:
            self.metrics["history_degraded"] += 1
            raise ConnectionError("SESSION_HISTORY_UNAVAILABLE")
        session = self._load_session(session_id, for_update=True)
        self._check_owner(session, message.owner_subject)
        existing = next((item for item in session.messages if item["message_id"] == message.message_id), None)
        if existing:
            self.db.rollback()
            if existing["content"] != message.content:
                raise ValueError("IDEMPOTENCY_CONFLICT")
            return session
        if session.last_seq != message.expected_last_seq:
            self.db.rollback()
            self.metrics["cas_conflict"] += 1
            raise RuntimeError("SESSION_CONFLICT")
        session.last_seq += 1
        session.row_version += 1
        session.messages.append({"seq": session.last_seq, **message.model_dump(exclude={"expected_last_seq", "owner_subject"})})
        with self.db.cursor() as cursor:
            cursor.execute(
                "UPDATE cache_sessions SET messages=%s,last_seq=%s,row_version=%s,updated_at=now() WHERE session_id=%s AND last_seq=%s",
                (json.dumps(session.messages, ensure_ascii=False), session.last_seq, session.row_version, session_id, message.expected_last_seq),
            )
            if cursor.rowcount != 1:
                self.db.rollback(); self.metrics["cas_conflict"] += 1; raise RuntimeError("SESSION_CONFLICT")
        self.db.commit(); self._cache_session(session); return session

    def update_summary(self, session_id: str, update: SummaryUpdate) -> Session:
        if not self.history_available:
            self.metrics["history_degraded"] += 1
            raise ConnectionError("SESSION_HISTORY_UNAVAILABLE")
        session = self._load_session(session_id, for_update=True); self._check_owner(session, update.owner_subject)
        if update.expected_summary_version != session.summary_version or update.through_seq < session.summary_through_seq or update.through_seq > session.last_seq:
            self.db.rollback(); self.metrics["cas_conflict"] += 1; raise RuntimeError("SUMMARY_CONFLICT")
        with self.db.cursor() as cursor:
            cursor.execute(
                "UPDATE cache_sessions SET summary=%s,summary_through_seq=%s,summary_version=summary_version+1,row_version=row_version+1,updated_at=now() "
                "WHERE session_id=%s AND summary_version=%s",
                (update.summary, update.through_seq, session_id, update.expected_summary_version),
            )
            if cursor.rowcount != 1:
                self.db.rollback(); self.metrics["cas_conflict"] += 1; raise RuntimeError("SUMMARY_CONFLICT")
        self.db.commit(); session = self._load_session(session_id); self._cache_session(session); return session

    def update_state(self, session_id: str, key: str, update: StateUpdate) -> Session:
        if key not in {"station_id", "time_window", "maintenance_window", "risk_level"}:
            raise ValueError("STATE_KEY_NOT_ALLOWED")
        if not self.state_available:
            self.metrics["state_blocked"] += 1
            raise ConnectionError("STATE_UNAVAILABLE")
        session = self._load_session(session_id, for_update=True); self._check_owner(session, update.owner_subject)
        if update.expected_state_version != session.state_version:
            self.db.rollback(); self.metrics["cas_conflict"] += 1; raise RuntimeError("STATE_CONFLICT")
        session.state[key] = update.value
        with self.db.cursor() as cursor:
            cursor.execute(
                "UPDATE cache_sessions SET state=%s,state_version=state_version+1,row_version=row_version+1,updated_at=now() "
                "WHERE session_id=%s AND state_version=%s",
                (json.dumps(session.state, ensure_ascii=False), session_id, update.expected_state_version),
            )
            if cursor.rowcount != 1:
                self.db.rollback(); self.metrics["cas_conflict"] += 1; raise RuntimeError("STATE_CONFLICT")
        self.db.commit(); session = self._load_session(session_id); self._cache_session(session); return session

    def context(self, session_id: str, request: ContextRequest) -> dict[str, object]:
        session = self._load_session(session_id); self._check_owner(session, request.owner_subject)
        if not self.state_available:
            self.metrics["state_blocked"] += 1; raise ConnectionError("STATE_UNAVAILABLE")
        if not self.history_available:
            self.metrics["history_degraded"] += 1
            if not request.allow_stateless:
                raise ConnectionError("SESSION_HISTORY_UNAVAILABLE")
            return {"session_id": session_id, "context_degraded": True, "summary": None, "messages": [], "state": session.state, "state_version": session.state_version, "context_digest": "stateless"}
        messages = [item for item in session.messages if int(item["seq"]) > session.summary_through_seq]
        source = f"{session.summary}|{messages}|{session.state}|{session.summary_version}|{session.state_version}"
        return {"session_id": session_id, "context_degraded": False, "summary": session.summary, "messages": messages, "state": session.state, "state_version": session.state_version, "context_digest": hashlib.sha256(source.encode()).hexdigest()}

    def invalidate(self, app_id: str, knowledge_version: str, event_id: str = "manual") -> int:
        with self.db.cursor() as cursor:
            cursor.execute("SELECT invalidated_count FROM cache_invalidation_events WHERE event_id=%s", (event_id,))
            previous = cursor.fetchone()
        if previous:
            return 0
        version_set = f"cache:version:{app_id}:{knowledge_version}"
        keys = list(self.cache_redis.smembers(version_set))
        if keys:
            self.cache_redis.delete(*keys)
        self.cache_redis.delete(version_set)
        with self.db.cursor() as cursor:
            cursor.execute("INSERT INTO cache_invalidation_events(event_id,app_id,knowledge_version,invalidated_count) VALUES(%s,%s,%s,%s)", (event_id, app_id, knowledge_version, len(keys)))
        self.db.commit(); self.metrics["invalidated"] += len(keys); return len(keys)

    def cache_entry_count(self) -> int:
        return sum(1 for _ in self.cache_redis.scan_iter("cache:exact:*"))

    def embedding_entry_count(self) -> int:
        return sum(1 for _ in self.cache_redis.scan_iter("embedding:*"))

    def session_count(self) -> int:
        with self.db.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) FROM cache_sessions"); return int(cursor.fetchone()[0])

    def health(self) -> dict[str, str]:
        self.cache_redis.ping(); self.state_redis.ping()
        with self.db.cursor() as cursor:
            cursor.execute("SELECT 1"); cursor.fetchone()
        response = self.client.get(f"{self.model_url}/health/ready", timeout=10.0); response.raise_for_status()
        return {"redisvl": "ok", "redis_state": "ok", "postgres": "ok", "model_gateway": response.json()["status"]}
