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

from .models import CacheContext, ContextRequest, KnowledgeVersionChanged, KnowledgeVersionReconcile, MessageAppend, ProjectAuditView, ProjectCreate, ProjectPolicyUpdate, ProjectPolicyView, ProjectUpdate, ProjectView, StateUpdate, SummaryUpdate, WriteRequest
from .migrations import apply_postgres_migrations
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
        self.metrics = {key: 0 for key in ("exact_hit", "semantic_hit", "shadow_hit", "miss", "bypass", "error", "writes", "cas_conflict", "history_degraded", "state_blocked", "invalidated", "quota_denied")}
        apply_postgres_migrations(self.db, check_only=os.getenv("SCHEMA_MIGRATION_MODE", "apply") == "check")
        try:
            self.state_redis.xgroup_create("llm:writeback", "cache-writers", id="0", mkstream=True)
        except redis.ResponseError as error:
            if "BUSYGROUP" not in str(error):
                raise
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
            cursor.execute("ALTER TABLE cache_sessions ADD COLUMN IF NOT EXISTS summary_covered_from_seq INTEGER NOT NULL DEFAULT 1")
            cursor.execute("ALTER TABLE cache_sessions ADD COLUMN IF NOT EXISTS summary_source_digest TEXT")
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS cache_messages(
                  session_id TEXT NOT NULL, seq BIGINT NOT NULL, message_id TEXT NOT NULL,
                  role TEXT NOT NULL, content TEXT NOT NULL, metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
                  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                  PRIMARY KEY(session_id,seq), UNIQUE(session_id,message_id)
                );
                CREATE TABLE IF NOT EXISTS cache_policies(
                  app_id TEXT PRIMARY KEY, semantic_enabled BOOLEAN NOT NULL DEFAULT TRUE,
                  allowed_context_modes JSONB NOT NULL DEFAULT '[\"context_free\",\"shared\"]'::jsonb,
                  exact_ttl_seconds INTEGER NOT NULL DEFAULT 600,
                  semantic_threshold DOUBLE PRECISION NOT NULL DEFAULT 0.82,
                  policy_version TEXT NOT NULL DEFAULT 'policy-v1', updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                CREATE TABLE IF NOT EXISTS cache_version_cursor(
                  consumer TEXT NOT NULL, kb_id TEXT NOT NULL, last_version_seq BIGINT NOT NULL,
                  active_version_id TEXT NOT NULL, namespace_version BIGINT NOT NULL,
                  reconciliation_required BOOLEAN NOT NULL DEFAULT FALSE, updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                  PRIMARY KEY(consumer,kb_id)
                );
                CREATE TABLE IF NOT EXISTS cache_writeback_audit(
                  idempotency_key TEXT PRIMARY KEY, request_digest TEXT NOT NULL, status TEXT NOT NULL,
                  payload JSONB NOT NULL, fingerprint TEXT, attempt INTEGER NOT NULL DEFAULT 0,
                  error_code TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT now(), updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                CREATE TABLE IF NOT EXISTS cache_projects(
                  project_id TEXT PRIMARY KEY, name TEXT NOT NULL, app_id TEXT NOT NULL,
                  owner TEXT NOT NULL, environment TEXT NOT NULL, workspace_id TEXT NOT NULL,
                  policy_version TEXT NOT NULL DEFAULT 'policy-v1', knowledge_version TEXT NOT NULL DEFAULT 'kb-v1',
                  enabled BOOLEAN NOT NULL DEFAULT TRUE, row_version BIGINT NOT NULL DEFAULT 1,
                  created_at TIMESTAMPTZ NOT NULL DEFAULT now(), updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                  UNIQUE(workspace_id,app_id)
                );
                CREATE TABLE IF NOT EXISTS cache_project_audit(
                  audit_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, workspace_id TEXT NOT NULL,
                  actor_subject TEXT NOT NULL, action TEXT NOT NULL, before_state JSONB,
                  after_state JSONB NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                CREATE TABLE IF NOT EXISTS cache_project_policies(
                  project_id TEXT PRIMARY KEY, app_id TEXT NOT NULL, workspace_id TEXT NOT NULL,
                  allowed_cache_modes JSONB NOT NULL DEFAULT '["off","exact","exact_and_semantic","shadow"]'::jsonb,
                  default_cache_mode TEXT NOT NULL DEFAULT 'off', fail_mode TEXT NOT NULL DEFAULT 'open',
                  semantic_threshold DOUBLE PRECISION NOT NULL DEFAULT 0.82,
                  ttl_seconds INTEGER NOT NULL DEFAULT 600, requests_per_minute INTEGER NOT NULL DEFAULT 120,
                  monthly_token_budget BIGINT NOT NULL DEFAULT 10000000,
                  policy_version TEXT NOT NULL DEFAULT 'policy-v1', row_version BIGINT NOT NULL DEFAULT 1,
                  updated_at TIMESTAMPTZ NOT NULL DEFAULT now(), UNIQUE(workspace_id,app_id)
                );
                """
            )
            cursor.execute("ALTER TABLE cache_messages ADD COLUMN IF NOT EXISTS metadata JSONB NOT NULL DEFAULT '{}'::jsonb")
            cursor.execute("ALTER TABLE cache_invalidation_events ADD COLUMN IF NOT EXISTS version_seq BIGINT")
            cursor.execute("ALTER TABLE cache_invalidation_events ADD COLUMN IF NOT EXISTS payload_digest TEXT")
            cursor.execute("ALTER TABLE cache_invalidation_events ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'applied'")
            cursor.execute("INSERT INTO cache_policies(app_id) VALUES('ops-rag') ON CONFLICT(app_id) DO NOTHING")
            cursor.execute("INSERT INTO cache_version_cursor(consumer,kb_id,last_version_seq,active_version_id,namespace_version) VALUES('llm-cache','basestation-ops',1,'kb-v1',1) ON CONFLICT(consumer,kb_id) DO NOTHING")
            cursor.execute("INSERT INTO cache_projects(project_id,name,app_id,owner,environment,workspace_id,knowledge_version) VALUES('project_rag','基站运维知识库','ops-rag','网络运维平台组','生产','demo','kb-v1') ON CONFLICT(workspace_id,app_id) DO NOTHING")
            cursor.execute("INSERT INTO cache_projects(project_id,name,app_id,owner,environment,workspace_id,knowledge_version) VALUES('project_agent','基站问题定位 Agent','ops-agent','智能运维应用组','生产','demo','tools-v1') ON CONFLICT(workspace_id,app_id) DO NOTHING")
            cursor.execute("INSERT INTO cache_project_policies(project_id,app_id,workspace_id,default_cache_mode) SELECT project_id,app_id,workspace_id,CASE WHEN app_id='ops-rag' THEN 'exact' ELSE 'off' END FROM cache_projects ON CONFLICT(project_id) DO NOTHING")
        self.db.commit()

    @staticmethod
    def _project(row: tuple[Any, ...]) -> ProjectView:
        return ProjectView(
            project_id=row[0], name=row[1], app_id=row[2], owner=row[3], environment=row[4],
            workspace_id=row[5], policy_version=row[6], knowledge_version=row[7], enabled=bool(row[8]),
            row_version=int(row[9]), created_at=row[10], updated_at=row[11],
        )

    def list_projects(self, workspace_id: str) -> list[ProjectView]:
        with self.db.cursor() as cursor:
            cursor.execute("SELECT project_id,name,app_id,owner,environment,workspace_id,policy_version,knowledge_version,enabled,row_version,created_at,updated_at FROM cache_projects WHERE workspace_id=%s ORDER BY created_at", (workspace_id,))
            return [self._project(row) for row in cursor.fetchall()]

    def create_project(self, request: ProjectCreate, workspace_id: str, actor: str) -> ProjectView:
        project_id = f"project_{uuid.uuid4().hex[:12]}"
        with self.db.cursor() as cursor:
            try:
                cursor.execute(
                    "INSERT INTO cache_projects(project_id,name,app_id,owner,environment,workspace_id) VALUES(%s,%s,%s,%s,%s,%s) RETURNING project_id,name,app_id,owner,environment,workspace_id,policy_version,knowledge_version,enabled,row_version,created_at,updated_at",
                    (project_id, request.name, request.app_id, request.owner, request.environment, workspace_id),
                )
                project = self._project(cursor.fetchone())
                cursor.execute("INSERT INTO cache_policies(app_id) VALUES(%s) ON CONFLICT(app_id) DO NOTHING", (request.app_id,))
                cursor.execute("INSERT INTO cache_project_policies(project_id,app_id,workspace_id) VALUES(%s,%s,%s)", (project_id, request.app_id, workspace_id))
                cursor.execute("INSERT INTO cache_project_audit(audit_id,project_id,workspace_id,actor_subject,action,after_state) VALUES(%s,%s,%s,%s,'created',%s)", (f"audit_{uuid.uuid4().hex[:16]}", project_id, workspace_id, actor, json.dumps(project.model_dump(mode="json"), ensure_ascii=False)))
                self.db.commit()
                return project
            except psycopg.errors.UniqueViolation as error:
                self.db.rollback()
                raise ValueError("APP_ID_CONFLICT") from error

    def update_project(self, project_id: str, request: ProjectUpdate, workspace_id: str, actor: str) -> ProjectView:
        with self.db.cursor() as cursor:
            cursor.execute("SELECT project_id,name,app_id,owner,environment,workspace_id,policy_version,knowledge_version,enabled,row_version,created_at,updated_at FROM cache_projects WHERE project_id=%s AND workspace_id=%s FOR UPDATE", (project_id, workspace_id))
            row = cursor.fetchone()
            if not row:
                self.db.rollback()
                raise KeyError(project_id)
            before = self._project(row)
            if before.row_version != request.expected_row_version:
                self.db.rollback()
                raise RuntimeError("PROJECT_VERSION_CONFLICT")
            values = {
                "name": request.name if request.name is not None else before.name,
                "owner": request.owner if request.owner is not None else before.owner,
                "environment": request.environment if request.environment is not None else before.environment,
                "enabled": request.enabled if request.enabled is not None else before.enabled,
                "knowledge_version": request.knowledge_version if request.knowledge_version is not None else before.knowledge_version,
            }
            cursor.execute(
                "UPDATE cache_projects SET name=%s,owner=%s,environment=%s,enabled=%s,knowledge_version=%s,row_version=row_version+1,updated_at=now() WHERE project_id=%s AND workspace_id=%s AND row_version=%s RETURNING project_id,name,app_id,owner,environment,workspace_id,policy_version,knowledge_version,enabled,row_version,created_at,updated_at",
                (values["name"], values["owner"], values["environment"], values["enabled"], values["knowledge_version"], project_id, workspace_id, request.expected_row_version),
            )
            row = cursor.fetchone()
            if not row:
                self.db.rollback()
                raise RuntimeError("PROJECT_VERSION_CONFLICT")
            project = self._project(row)
            cursor.execute("INSERT INTO cache_project_audit(audit_id,project_id,workspace_id,actor_subject,action,before_state,after_state) VALUES(%s,%s,%s,%s,'updated',%s,%s)", (f"audit_{uuid.uuid4().hex[:16]}", project_id, workspace_id, actor, json.dumps(before.model_dump(mode="json"), ensure_ascii=False), json.dumps(project.model_dump(mode="json"), ensure_ascii=False)))
        self.db.commit()
        return project

    def get_project_by_app(self, app_id: str, workspace_id: str) -> ProjectView:
        with self.db.cursor() as cursor:
            cursor.execute("SELECT project_id,name,app_id,owner,environment,workspace_id,policy_version,knowledge_version,enabled,row_version,created_at,updated_at FROM cache_projects WHERE app_id=%s AND workspace_id=%s", (app_id, workspace_id))
            row = cursor.fetchone()
        if not row:
            raise KeyError(app_id)
        return self._project(row)

    @staticmethod
    def _project_policy(row: tuple[Any, ...]) -> ProjectPolicyView:
        return ProjectPolicyView(
            project_id=row[0], app_id=row[1], workspace_id=row[2], allowed_cache_modes=list(row[3]),
            default_cache_mode=row[4], fail_mode=row[5], semantic_threshold=float(row[6]),
            ttl_seconds=int(row[7]), requests_per_minute=int(row[8]), monthly_token_budget=int(row[9]),
            policy_version=row[10], row_version=int(row[11]), updated_at=row[12],
        )

    def get_project_policy(self, project_id: str, workspace_id: str) -> ProjectPolicyView:
        with self.db.cursor() as cursor:
            cursor.execute(
                "SELECT project_id,app_id,workspace_id,allowed_cache_modes,default_cache_mode,fail_mode,semantic_threshold,ttl_seconds,requests_per_minute,monthly_token_budget,policy_version,row_version,updated_at FROM cache_project_policies WHERE project_id=%s AND workspace_id=%s",
                (project_id, workspace_id),
            )
            row = cursor.fetchone()
        if not row:
            raise KeyError(project_id)
        return self._project_policy(row)

    def update_project_policy(self, project_id: str, request: ProjectPolicyUpdate, workspace_id: str, actor: str) -> ProjectPolicyView:
        with self.db.cursor() as cursor:
            cursor.execute(
                "SELECT project_id,app_id,workspace_id,allowed_cache_modes,default_cache_mode,fail_mode,semantic_threshold,ttl_seconds,requests_per_minute,monthly_token_budget,policy_version,row_version,updated_at FROM cache_project_policies WHERE project_id=%s AND workspace_id=%s FOR UPDATE",
                (project_id, workspace_id),
            )
            row = cursor.fetchone()
            if not row:
                self.db.rollback()
                raise KeyError(project_id)
            before = self._project_policy(row)
            if before.row_version != request.expected_row_version:
                self.db.rollback()
                raise RuntimeError("PROJECT_POLICY_VERSION_CONFLICT")
            values = before.model_dump()
            values.update(request.model_dump(exclude={"expected_row_version"}, exclude_none=True))
            if values["default_cache_mode"] not in values["allowed_cache_modes"]:
                self.db.rollback()
                raise ValueError("DEFAULT_CACHE_MODE_NOT_ALLOWED")
            policy_version = f"policy-v{before.row_version + 1}"
            cursor.execute(
                "UPDATE cache_project_policies SET allowed_cache_modes=%s,default_cache_mode=%s,fail_mode=%s,semantic_threshold=%s,ttl_seconds=%s,requests_per_minute=%s,monthly_token_budget=%s,policy_version=%s,row_version=row_version+1,updated_at=now() WHERE project_id=%s AND workspace_id=%s AND row_version=%s RETURNING project_id,app_id,workspace_id,allowed_cache_modes,default_cache_mode,fail_mode,semantic_threshold,ttl_seconds,requests_per_minute,monthly_token_budget,policy_version,row_version,updated_at",
                (json.dumps(values["allowed_cache_modes"]), values["default_cache_mode"], values["fail_mode"], values["semantic_threshold"], values["ttl_seconds"], values["requests_per_minute"], values["monthly_token_budget"], policy_version, project_id, workspace_id, request.expected_row_version),
            )
            updated_row = cursor.fetchone()
            if not updated_row:
                self.db.rollback()
                raise RuntimeError("PROJECT_POLICY_VERSION_CONFLICT")
            updated = self._project_policy(updated_row)
            cursor.execute("UPDATE cache_projects SET policy_version=%s,updated_at=now() WHERE project_id=%s AND workspace_id=%s", (policy_version, project_id, workspace_id))
            cursor.execute(
                "UPDATE cache_policies SET semantic_enabled=%s,semantic_threshold=%s,exact_ttl_seconds=%s,policy_version=%s,updated_at=now() WHERE app_id=%s",
                ("exact_and_semantic" in values["allowed_cache_modes"] or "shadow" in values["allowed_cache_modes"], values["semantic_threshold"], values["ttl_seconds"], policy_version, before.app_id),
            )
            cursor.execute(
                "INSERT INTO cache_project_audit(audit_id,project_id,workspace_id,actor_subject,action,before_state,after_state) VALUES(%s,%s,%s,%s,'policy_updated',%s,%s)",
                (f"audit_{uuid.uuid4().hex[:16]}", project_id, workspace_id, actor, json.dumps(before.model_dump(mode="json")), json.dumps(updated.model_dump(mode="json"))),
            )
        self.db.commit()
        return updated

    def list_project_audit(self, project_id: str, workspace_id: str) -> list[ProjectAuditView]:
        self.get_project_policy(project_id, workspace_id)
        with self.db.cursor() as cursor:
            cursor.execute("SELECT audit_id,project_id,actor_subject,action,before_state,after_state,created_at FROM cache_project_audit WHERE project_id=%s AND workspace_id=%s ORDER BY created_at DESC LIMIT 200", (project_id, workspace_id))
            rows = cursor.fetchall()
        return [ProjectAuditView(audit_id=row[0], project_id=row[1], actor_subject=row[2], action=row[3], before_state=dict(row[4]) if row[4] else None, after_state=dict(row[5]), created_at=row[6]) for row in rows]

    def admit_model_request(self, project: ProjectView, estimated_tokens: int) -> ProjectPolicyView:
        policy = self.get_project_policy(project.project_id, project.workspace_id)
        minute_key = f"quota:rpm:{project.project_id}:{int(time.time() // 60)}"
        month_key = f"quota:tokens:{project.project_id}:{time.strftime('%Y-%m', time.gmtime())}"
        script = """
        local rpm = redis.call('INCR', KEYS[1]); if rpm == 1 then redis.call('EXPIRE', KEYS[1], 120) end
        if rpm > tonumber(ARGV[1]) then return -1 end
        local used = tonumber(redis.call('GET', KEYS[2]) or '0')
        if used + tonumber(ARGV[3]) > tonumber(ARGV[2]) then return -2 end
        redis.call('INCRBY', KEYS[2], ARGV[3]); redis.call('EXPIRE', KEYS[2], 3456000)
        return used + tonumber(ARGV[3])
        """
        result = int(self.state_redis.eval(script, 2, minute_key, month_key, policy.requests_per_minute, policy.monthly_token_budget, estimated_tokens))
        if result < 0:
            self.metrics["quota_denied"] += 1
            raise OverflowError("PROJECT_RATE_LIMIT_EXCEEDED" if result == -1 else "PROJECT_TOKEN_BUDGET_EXCEEDED")
        return policy

    def record_model_usage(self, project: ProjectView, tokens: int, reserved_tokens: int) -> None:
        delta = max(0, tokens) - max(0, reserved_tokens)
        if delta:
            key = f"quota:tokens:{project.project_id}:{time.strftime('%Y-%m', time.gmtime())}"
            self.state_redis.incrby(key, delta)

    def list_dlq(self) -> list[dict[str, object]]:
        rows = self.state_redis.xrevrange("llm:writeback:dlq", count=200)
        return [{"stream_id": stream_id, **fields} for stream_id, fields in rows]

    def replay_dlq(self, idempotency_key: str) -> dict[str, object]:
        with self.db.cursor() as cursor:
            cursor.execute("SELECT status FROM cache_writeback_audit WHERE idempotency_key=%s FOR UPDATE", (idempotency_key,))
            row = cursor.fetchone()
            if not row:
                self.db.rollback()
                raise KeyError(idempotency_key)
            if row[0] != "dead_letter":
                self.db.rollback()
                raise ValueError("WRITEBACK_NOT_IN_DLQ")
            cursor.execute("UPDATE cache_writeback_audit SET status='queued',attempt=0,error_code=NULL,updated_at=now() WHERE idempotency_key=%s", (idempotency_key,))
        self.db.commit()
        self.state_redis.xadd("llm:writeback", {"idempotency_key": idempotency_key, "attempt": 0})
        return {"status": "queued", "idempotency_key": idempotency_key}

    def _embedding_uncached(self, text: str) -> list[float]:
        response = self.client.post(f"{self.model_url}/v1/embeddings", json={"texts": [text], "input_type": "query"})
        response.raise_for_status()
        return [float(item) for item in response.json()["vectors"][0]]

    def _embedding_many_uncached(self, texts: list[str]) -> list[list[float]]:
        response = self.client.post(f"{self.model_url}/v1/embeddings", json={"texts": texts, "input_type": "query"})
        response.raise_for_status()
        return [[float(item) for item in vector] for vector in response.json()["vectors"]]

    def _embedding(self, text: str, context: CacheContext) -> list[float]:
        key = "embedding:" + hashlib.sha256(f"{context.embedding_model}|{context.embedding_revision}|{context.embedding_dimension}|{context.embedding_normalization}|query|{text}".encode()).hexdigest()
        cached = self.cache_redis.get(key)
        if cached:
            return list(json.loads(cached))
        vector = self._embedding_uncached(text)
        self.cache_redis.setex(key, 86_400, json.dumps(vector))
        return vector

    @staticmethod
    def _scope(context: CacheContext) -> str:
        canonical = "|".join([
            context.app_id, context.tenant_id, context.org_id, context.workspace_id, context.subject_scope,
            context.rbac_summary, context.context_mode, context.context_digest, context.prompt_version,
            context.llm_model, context.llm_revision, context.llm_params_digest,
            context.embedding_model, context.embedding_revision, str(context.embedding_dimension),
            context.embedding_normalization, context.distance_metric, context.knowledge_version,
            str(context.knowledge_version_seq), context.response_format, context.output_schema_digest,
            context.policy_version, str(context.namespace_version),
        ])
        return hashlib.sha256(canonical.encode()).hexdigest()

    def _resolved_context(self, context: CacheContext) -> CacheContext:
        with self.db.cursor() as cursor:
            cursor.execute("SELECT semantic_enabled,allowed_context_modes,semantic_threshold,policy_version FROM cache_policies WHERE app_id=%s", (context.app_id,))
            policy = cursor.fetchone()
            cursor.execute("SELECT last_version_seq,active_version_id,namespace_version,reconciliation_required FROM cache_version_cursor WHERE consumer='llm-cache' AND kb_id='basestation-ops'")
            version = cursor.fetchone()
        updates: dict[str, Any] = {}
        if policy:
            updates["policy_version"] = str(policy[3])
        if version:
            if bool(version[3]):
                raise RuntimeError("KNOWLEDGE_VERSION_RECONCILIATION_REQUIRED")
            updates.update(knowledge_version_seq=int(version[0]), knowledge_version=str(version[1]), namespace_version=int(version[2]))
        return context.model_copy(update=updates)

    def _semantic_allowed(self, context: CacheContext) -> bool:
        with self.db.cursor() as cursor:
            cursor.execute("SELECT semantic_enabled,allowed_context_modes FROM cache_policies WHERE app_id=%s", (context.app_id,))
            row = cursor.fetchone()
        return bool(row and row[0] and context.context_mode in list(row[1]))

    def _semantic_threshold(self, context: CacheContext) -> float:
        with self.db.cursor() as cursor:
            cursor.execute("SELECT semantic_threshold FROM cache_policies WHERE app_id=%s", (context.app_id,))
            row = cursor.fetchone()
        return float(row[0]) if row else self.semantic_threshold

    def lookup(self, query: str, context: CacheContext, *, allow_semantic: bool = True):
        from .models import LookupResponse

        try:
            context = self._resolved_context(context)
        except RuntimeError:
            self.metrics["error"] += 1
            return LookupResponse(status="error", fingerprint=fingerprint(query, context), reason="KNOWLEDGE_VERSION_RECONCILIATION_REQUIRED")
        key = fingerprint(query, context)
        if not self.cache_available:
            self.metrics["error"] += 1
            return LookupResponse(status="error", fingerprint=key, reason="RESULT_CACHE_UNAVAILABLE")
        if context.context_mode in {"multiturn", "personalized"} or not self._semantic_allowed(context):
            self.metrics["bypass"] += 1
            return LookupResponse(status="bypass", fingerprint=key, reason="CONTEXT_NOT_SHAREABLE")
        exact = self.cache_redis.get(f"cache:exact:{key}")
        if exact:
            self.metrics["exact_hit"] += 1
            return LookupResponse(status="exact_hit", answer=json.loads(exact)["answer"], fingerprint=key, similarity=1.0)
        if not allow_semantic:
            self.metrics["miss"] += 1
            return LookupResponse(status="miss", fingerprint=key)
        vector = self._embedding(query, context)
        try:
            hits = self.semantic.check(
                prompt=query,
                vector=vector,
                filter_expression=Tag("scope") == self._scope(context),
                distance_threshold=1.0 - self._semantic_threshold(context),
            )
        except Exception:
            self.metrics["error"] += 1
            return LookupResponse(status="error", fingerprint=key, reason="SEMANTIC_CACHE_READ_FAILED")
        if hits:
            hit = hits[0]
            distance = float(hit.get("vector_distance", hit.get("distance", 1.0)))
            self.metrics["semantic_hit"] += 1
            return LookupResponse(status="semantic_hit", answer=str(hit["response"]), fingerprint=key, similarity=round(1.0 - distance, 4))
        self.metrics["miss"] += 1
        return LookupResponse(status="miss", fingerprint=key)

    def write(self, request: WriteRequest) -> str:
        request = request.model_copy(update={"context": self._resolved_context(request.context)})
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

    def enqueue_write(self, request: WriteRequest) -> str:
        request = request.model_copy(update={"context": self._resolved_context(request.context)})
        request_digest = hashlib.sha256(request.model_dump_json().encode()).hexdigest()
        with self.db.cursor() as cursor:
            cursor.execute(
                "INSERT INTO cache_writeback_audit(idempotency_key,request_digest,status,payload) VALUES(%s,%s,'queued',%s) ON CONFLICT(idempotency_key) DO NOTHING",
                (request.idempotency_key, request_digest, json.dumps(request.model_dump(mode="json"))),
            )
            if cursor.rowcount != 1:
                cursor.execute("SELECT request_digest,fingerprint FROM cache_writeback_audit WHERE idempotency_key=%s", (request.idempotency_key,))
                previous = cursor.fetchone()
                self.db.rollback()
                if previous[0] != request_digest:
                    raise ValueError("IDEMPOTENCY_CONFLICT")
                return str(previous[1] or fingerprint(request.query, request.context))
        self.db.commit()
        self.state_redis.xadd("llm:writeback", {"idempotency_key": request.idempotency_key, "attempt": 0}, maxlen=100_000, approximate=True)
        return fingerprint(request.query, request.context)

    def process_writeback_next(self, consumer: str, block_ms: int = 2_000) -> int:
        records = self.state_redis.xreadgroup("cache-writers", consumer, {"llm:writeback": ">"}, count=1, block=block_ms)
        if not records:
            return 0
        for _, messages in records:
            for message_id, fields in messages:
                key = str(fields["idempotency_key"])
                attempt = int(fields.get("attempt", 0)) + 1
                with self.db.cursor() as cursor:
                    cursor.execute("SELECT payload FROM cache_writeback_audit WHERE idempotency_key=%s", (key,))
                    row = cursor.fetchone()
                if not row:
                    self.state_redis.xack("llm:writeback", "cache-writers", message_id)
                    continue
                try:
                    result = self.write(WriteRequest.model_validate(dict(row[0])))
                    with self.db.cursor() as cursor:
                        cursor.execute("UPDATE cache_writeback_audit SET status='completed',fingerprint=%s,attempt=%s,error_code=NULL,updated_at=now() WHERE idempotency_key=%s", (result, attempt, key))
                    self.db.commit()
                except Exception as error:
                    if attempt >= 3:
                        self.state_redis.xadd("llm:writeback:dlq", {"idempotency_key": key, "attempt": attempt, "error_code": type(error).__name__})
                        status = "dead_letter"
                    else:
                        self.state_redis.xadd("llm:writeback", {"idempotency_key": key, "attempt": attempt})
                        status = "retrying"
                    with self.db.cursor() as cursor:
                        cursor.execute("UPDATE cache_writeback_audit SET status=%s,attempt=%s,error_code=%s,updated_at=now() WHERE idempotency_key=%s", (status, attempt, type(error).__name__ + ":" + str(error), key))
                    self.db.commit()
                finally:
                    self.state_redis.xack("llm:writeback", "cache-writers", message_id)
        return 1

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

    def list_sessions(self, app_id: str, workspace_id: str, owner: str) -> list[Session]:
        with self.db.cursor() as cursor:
            cursor.execute(
                "SELECT session_id,app_id,workspace_id,owner_subject,messages,last_seq,row_version,summary,summary_through_seq,summary_version,state,state_version,summary_covered_from_seq,summary_source_digest FROM cache_sessions WHERE app_id=%s AND workspace_id=%s AND owner_subject=%s ORDER BY updated_at DESC LIMIT 200",
                (app_id, workspace_id, owner),
            )
            rows = cursor.fetchall()
        sessions = [self._row_to_session(row) for row in rows]
        if not sessions:
            return sessions
        by_id = {item.session_id: item for item in sessions}
        with self.db.cursor() as cursor:
            cursor.execute(
                "SELECT session_id,seq,message_id,role,content,metadata,created_at FROM cache_messages WHERE session_id=ANY(%s) ORDER BY session_id,seq",
                ([item.session_id for item in sessions],),
            )
            for session_id, seq, message_id, role, content, metadata, created_at in cursor.fetchall():
                by_id[session_id].messages.append({
                    "seq": int(seq), "message_id": message_id, "role": role, "content": content,
                    "metadata": dict(metadata or {}), "created_at": created_at.isoformat(),
                })
        return sessions

    def _row_to_session(self, row: tuple[Any, ...]) -> Session:
        return Session(
            session_id=row[0], app_id=row[1], workspace_id=row[2], owner_subject=row[3],
            messages=list(row[4]), last_seq=int(row[5]), row_version=int(row[6]),
            summary=row[7], summary_through_seq=int(row[8]), summary_version=int(row[9]),
            state=dict(row[10]), state_version=int(row[11]),
            summary_covered_from_seq=int(row[12]), summary_source_digest=row[13],
        )

    def _load_session(self, session_id: str, *, for_update: bool = False) -> Session:
        suffix = " FOR UPDATE" if for_update else ""
        with self.db.cursor() as cursor:
            cursor.execute(
                "SELECT session_id,app_id,workspace_id,owner_subject,messages,last_seq,row_version,summary,summary_through_seq,summary_version,state,state_version,summary_covered_from_seq,summary_source_digest "
                f"FROM cache_sessions WHERE session_id=%s{suffix}", (session_id,),
            )
            row = cursor.fetchone()
        if not row:
            raise KeyError(session_id)
        session = self._row_to_session(row)
        with self.db.cursor() as cursor:
            cursor.execute("SELECT seq,message_id,role,content,metadata,created_at FROM cache_messages WHERE session_id=%s ORDER BY seq", (session_id,))
            stored = cursor.fetchall()
        if stored:
            session.messages = [{
                "seq": int(item[0]), "message_id": item[1], "role": item[2], "content": item[3],
                "metadata": dict(item[4] or {}), "created_at": item[5].isoformat(),
            } for item in stored]
        return session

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
        with self.db.cursor() as cursor:
            cursor.execute("SELECT content FROM cache_messages WHERE session_id=%s AND message_id=%s", (session_id, message.message_id))
            existing_row = cursor.fetchone()
        existing = {"content": existing_row[0]} if existing_row else next((item for item in session.messages if item["message_id"] == message.message_id), None)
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
        with self.db.cursor() as cursor:
            cursor.execute(
                "UPDATE cache_sessions SET last_seq=%s,row_version=%s,updated_at=now() WHERE session_id=%s AND last_seq=%s",
                (session.last_seq, session.row_version, session_id, message.expected_last_seq),
            )
            if cursor.rowcount != 1:
                self.db.rollback(); self.metrics["cas_conflict"] += 1; raise RuntimeError("SESSION_CONFLICT")
            cursor.execute(
                "INSERT INTO cache_messages(session_id,seq,message_id,role,content,metadata) VALUES(%s,%s,%s,%s,%s,%s::jsonb)",
                (session_id, session.last_seq, message.message_id, message.role, message.content, json.dumps(message.metadata, ensure_ascii=False)),
            )
        self.db.commit(); session = self._load_session(session_id); self._cache_session(session); return session

    def delete_session(self, session_id: str, owner_subject: str) -> None:
        session = self._load_session(session_id, for_update=True)
        self._check_owner(session, owner_subject)
        with self.db.cursor() as cursor:
            cursor.execute("DELETE FROM cache_messages WHERE session_id=%s", (session_id,))
            cursor.execute("DELETE FROM cache_sessions WHERE session_id=%s", (session_id,))
        self.db.commit()
        self.state_redis.delete(f"session:{session_id}")

    def update_summary(self, session_id: str, update: SummaryUpdate) -> Session:
        if not self.history_available:
            self.metrics["history_degraded"] += 1
            raise ConnectionError("SESSION_HISTORY_UNAVAILABLE")
        session = self._load_session(session_id, for_update=True); self._check_owner(session, update.owner_subject)
        if update.expected_summary_version != session.summary_version or update.through_seq < session.summary_through_seq or update.through_seq > session.last_seq:
            self.db.rollback(); self.metrics["cas_conflict"] += 1; raise RuntimeError("SUMMARY_CONFLICT")
        with self.db.cursor() as cursor:
            cursor.execute(
                "UPDATE cache_sessions SET summary=%s,summary_through_seq=%s,summary_covered_from_seq=%s,summary_source_digest=%s,summary_version=summary_version+1,row_version=row_version+1,updated_at=now() "
                "WHERE session_id=%s AND summary_version=%s",
                (update.summary, update.through_seq, update.covered_from_seq, update.source_digest or hashlib.sha256(f"{session_id}:{update.covered_from_seq}:{update.through_seq}:{update.summary}".encode()).hexdigest(), session_id, update.expected_summary_version),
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
        candidates = [item for item in session.messages if int(item["seq"]) > session.summary_through_seq]
        used = len(session.summary or "") // 2
        selected: list[dict[str, object]] = []
        for item in reversed(candidates):
            cost = max(1, len(str(item["content"])) // 2)
            if selected and used + cost > request.token_budget:
                break
            selected.append(item)
            used += cost
        messages = list(reversed(selected))
        source = f"{session.summary}|{messages}|{session.state}|{session.summary_version}|{session.state_version}"
        return {"session_id": session_id, "context_degraded": False, "summary": session.summary, "summary_covered_from_seq": session.summary_covered_from_seq, "summary_through_seq": session.summary_through_seq, "summary_source_digest": session.summary_source_digest, "messages": messages, "truncated": len(messages) < len(candidates), "token_budget": request.token_budget, "state": session.state, "state_version": session.state_version, "context_digest": hashlib.sha256(source.encode()).hexdigest()}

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

    def consume_version_event(self, event: KnowledgeVersionChanged) -> dict[str, object]:
        with self.db.cursor() as cursor:
            cursor.execute("SELECT last_version_seq,active_version_id,namespace_version,reconciliation_required FROM cache_version_cursor WHERE consumer='llm-cache' AND kb_id=%s FOR UPDATE", (event.kb_id,))
            row = cursor.fetchone()
            if not row:
                cursor.execute("INSERT INTO cache_version_cursor(consumer,kb_id,last_version_seq,active_version_id,namespace_version,reconciliation_required) VALUES('llm-cache',%s,%s,%s,1,FALSE)", (event.kb_id, event.previous_version_seq, event.version_id))
                last_seq, _, namespace, _ = event.previous_version_seq, event.version_id, 1, False
            else:
                last_seq, _, namespace, _ = int(row[0]), row[1], int(row[2]), bool(row[3])
            cursor.execute("SELECT status FROM cache_invalidation_events WHERE event_id=%s", (event.event_id,))
            duplicate = cursor.fetchone()
            if duplicate:
                self.db.rollback()
                return {"status": "gap" if duplicate[0] == "gap" else "duplicate", "last_version_seq": last_seq}
            if event.version_seq <= last_seq:
                cursor.execute("INSERT INTO cache_invalidation_events(event_id,app_id,knowledge_version,invalidated_count,version_seq,payload_digest,status) VALUES(%s,'ops-rag',%s,0,%s,%s,'stale')", (event.event_id, event.version_id, event.version_seq, event.payload_digest))
                self.db.commit()
                return {"status": "stale", "last_version_seq": last_seq}
            if event.previous_version_seq != last_seq or event.version_seq != last_seq + 1:
                cursor.execute("UPDATE cache_version_cursor SET reconciliation_required=TRUE,updated_at=now() WHERE consumer='llm-cache' AND kb_id=%s", (event.kb_id,))
                cursor.execute("INSERT INTO cache_invalidation_events(event_id,app_id,knowledge_version,invalidated_count,version_seq,payload_digest,status) VALUES(%s,'ops-rag',%s,0,%s,%s,'gap')", (event.event_id, event.version_id, event.version_seq, event.payload_digest))
                self.db.commit()
                return {"status": "gap", "last_version_seq": last_seq, "received_version_seq": event.version_seq}
            cursor.execute("UPDATE cache_version_cursor SET last_version_seq=%s,active_version_id=%s,namespace_version=%s,reconciliation_required=FALSE,updated_at=now() WHERE consumer='llm-cache' AND kb_id=%s", (event.version_seq, event.version_id, namespace + 1, event.kb_id))
            cursor.execute("INSERT INTO cache_invalidation_events(event_id,app_id,knowledge_version,invalidated_count,version_seq,payload_digest,status) VALUES(%s,'ops-rag',%s,0,%s,%s,'applied')", (event.event_id, event.version_id, event.version_seq, event.payload_digest))
        self.db.commit()
        return {"status": "applied", "last_version_seq": event.version_seq, "active_version_id": event.version_id, "namespace_version": namespace + 1}

    def reconcile_version(self, snapshot: KnowledgeVersionReconcile) -> dict[str, object]:
        event_id = f"reconcile:{snapshot.kb_id}:{snapshot.version_seq}:{snapshot.snapshot_digest}"
        keys: list[str] = []
        for version_key in self.cache_redis.scan_iter("cache:version:ops-rag:*"):
            keys.extend(str(item) for item in self.cache_redis.smembers(version_key))
            keys.append(str(version_key))
        if keys:
            self.cache_redis.delete(*keys)
        with self.db.cursor() as cursor:
            cursor.execute("SELECT namespace_version FROM cache_version_cursor WHERE consumer='llm-cache' AND kb_id=%s FOR UPDATE", (snapshot.kb_id,))
            row = cursor.fetchone()
            namespace = int(row[0]) if row else 0
            cursor.execute("SELECT last_version_seq FROM cache_version_cursor WHERE consumer='llm-cache' AND kb_id=%s", (snapshot.kb_id,))
            current = cursor.fetchone()
            if current and snapshot.version_seq < int(current[0]):
                self.db.rollback()
                raise RuntimeError("RECONCILE_VERSION_REGRESSION")
            cursor.execute(
                "INSERT INTO cache_version_cursor(consumer,kb_id,last_version_seq,active_version_id,namespace_version,reconciliation_required) VALUES('llm-cache',%s,%s,%s,%s,FALSE) ON CONFLICT(consumer,kb_id) DO UPDATE SET last_version_seq=excluded.last_version_seq,active_version_id=excluded.active_version_id,namespace_version=excluded.namespace_version,reconciliation_required=FALSE,updated_at=now()",
                (snapshot.kb_id, snapshot.version_seq, snapshot.version_id, namespace + 1),
            )
            cursor.execute(
                "INSERT INTO cache_invalidation_events(event_id,app_id,knowledge_version,invalidated_count,version_seq,payload_digest,status) VALUES(%s,'ops-rag',%s,%s,%s,%s,'reconciled') ON CONFLICT(event_id) DO NOTHING",
                (event_id, snapshot.version_id, len(keys), snapshot.version_seq, snapshot.snapshot_digest),
            )
        self.db.commit()
        self.metrics["invalidated"] += len(keys)
        return {"status": "reconciled", "last_version_seq": snapshot.version_seq, "active_version_id": snapshot.version_id, "namespace_version": namespace + 1, "invalidated": len(keys)}

    def version_state(self, kb_id: str) -> dict[str, object]:
        with self.db.cursor() as cursor:
            cursor.execute("SELECT last_version_seq,active_version_id,reconciliation_required FROM cache_version_cursor WHERE consumer='llm-cache' AND kb_id=%s", (kb_id,))
            row = cursor.fetchone()
        return {"kb_id": kb_id, "last_version_seq": int(row[0]) if row else 0, "active_version_id": row[1] if row else "", "reconciliation_required": bool(row[2]) if row else False}

    def stream_status(self) -> dict[str, object]:
        groups = self.state_redis.xinfo_groups("llm:writeback")
        group = next((item for item in groups if item.get("name") == "cache-writers"), {})
        return {"pending": int(group.get("pending", 0)), "lag": int(group.get("lag", 0) or 0), "dlq": int(self.state_redis.xlen("llm:writeback:dlq"))}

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
