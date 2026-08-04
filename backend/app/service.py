from __future__ import annotations

import hashlib
import math
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
import re

from .models import CacheContext, ContextRequest, KnowledgeVersionReconcile, LookupResponse, MessageAppend, ProjectAuditView, ProjectCreate, ProjectPolicyUpdate, ProjectPolicyView, ProjectUpdate, ProjectView, StateUpdate, SummaryUpdate, WriteRequest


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
        context.app_id, context.tenant_id, context.org_id, context.workspace_id, context.subject_scope,
        context.rbac_summary, context.context_mode,
        context.context_digest, context.prompt_version, context.llm_model,
        context.llm_revision, context.llm_params_digest, context.embedding_model,
        context.embedding_revision, str(context.embedding_dimension), context.embedding_normalization,
        context.distance_metric, context.knowledge_version, str(context.knowledge_version_seq),
        context.response_format, context.output_schema_digest, context.policy_version,
        str(context.namespace_version), " ".join(query.lower().split()),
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
    summary_covered_from_seq: int = 1
    summary_source_digest: str | None = None
    state: dict[str, str | int | float | bool] = field(default_factory=dict)
    state_version: int = 0


class CacheService:
    def __init__(self) -> None:
        self.entries: dict[str, CacheEntry] = {}
        self.embedding_cache: dict[str, tuple[float, ...]] = {}
        self.write_ids: dict[str, tuple[str, str]] = {}
        self.invalidation_events: set[str] = set()
        self.version_cursors: dict[str, tuple[int, str]] = {}
        self.writeback: list[dict[str, object]] = []
        self.dlq: list[dict[str, object]] = []
        self.sessions: dict[str, Session] = {}
        now = datetime.now(UTC)
        self.projects: dict[str, ProjectView] = {
            "project_rag": ProjectView(project_id="project_rag", name="基站运维知识库", app_id="ops-rag", owner="网络运维平台组", environment="生产", workspace_id="demo", policy_version="policy-v1", knowledge_version="kb-v1", enabled=True, row_version=1, created_at=now, updated_at=now),
            "project_agent": ProjectView(project_id="project_agent", name="基站问题定位 Agent", app_id="ops-agent", owner="智能运维应用组", environment="生产", workspace_id="demo", policy_version="policy-v1", knowledge_version="tools-v1", enabled=True, row_version=1, created_at=now, updated_at=now),
        }
        self.project_policies: dict[str, ProjectPolicyView] = {
            item.project_id: ProjectPolicyView(
                project_id=item.project_id, app_id=item.app_id, workspace_id=item.workspace_id,
                allowed_cache_modes=["off", "exact", "exact_and_semantic", "shadow"],
                default_cache_mode="exact" if item.app_id == "ops-rag" else "off",
                fail_mode="open", semantic_threshold=0.82, ttl_seconds=600,
                requests_per_minute=120, monthly_token_budget=10_000_000,
                policy_version=item.policy_version, row_version=1, updated_at=now,
            ) for item in self.projects.values()
        }
        self.project_audit: list[ProjectAuditView] = []
        self.quota_windows: dict[tuple[str, int], int] = {}
        self.monthly_tokens: dict[tuple[str, str], int] = {}
        self.lock = threading.RLock()
        self.metrics = {key: 0 for key in ("exact_hit", "semantic_hit", "shadow_hit", "miss", "bypass", "error", "writes", "cas_conflict", "history_degraded", "state_blocked", "invalidated", "quota_denied")}
        self.semantic_threshold = 0.82
        self.cache_available = True
        self.history_available = True
        self.state_available = True

    def list_projects(self, workspace_id: str) -> list[ProjectView]:
        return sorted((item for item in self.projects.values() if item.workspace_id == workspace_id), key=lambda item: item.created_at)

    def create_project(self, request: ProjectCreate, workspace_id: str, actor: str) -> ProjectView:
        with self.lock:
            if any(item.workspace_id == workspace_id and item.app_id == request.app_id for item in self.projects.values()):
                raise ValueError("APP_ID_CONFLICT")
            now = datetime.now(UTC)
            project = ProjectView(
                project_id=f"project_{uuid.uuid4().hex[:12]}", workspace_id=workspace_id,
                policy_version="policy-v1", knowledge_version="kb-v1", enabled=True,
                row_version=1, created_at=now, updated_at=now, **request.model_dump(),
            )
            self.projects[project.project_id] = project
            self.project_policies[project.project_id] = ProjectPolicyView(
                project_id=project.project_id, app_id=project.app_id, workspace_id=workspace_id,
                allowed_cache_modes=["off", "exact", "exact_and_semantic", "shadow"],
                default_cache_mode="off", fail_mode="open", semantic_threshold=0.82,
                ttl_seconds=600, requests_per_minute=120, monthly_token_budget=10_000_000,
                policy_version="policy-v1", row_version=1, updated_at=now,
            )
            self.project_audit.append(ProjectAuditView(
                audit_id=f"audit_{uuid.uuid4().hex[:16]}", project_id=project.project_id,
                actor_subject=actor, action="created", after_state=project.model_dump(mode="json"), created_at=now,
            ))
            return project

    def update_project(self, project_id: str, request: ProjectUpdate, workspace_id: str, actor: str) -> ProjectView:
        with self.lock:
            project = self.projects.get(project_id)
            if project is None or project.workspace_id != workspace_id:
                raise KeyError(project_id)
            if project.row_version != request.expected_row_version:
                raise RuntimeError("PROJECT_VERSION_CONFLICT")
            changes = request.model_dump(exclude={"expected_row_version"}, exclude_none=True)
            updated = project.model_copy(update=changes | {"row_version": project.row_version + 1, "updated_at": datetime.now(UTC)})
            self.projects[project_id] = updated
            self.project_audit.append(ProjectAuditView(
                audit_id=f"audit_{uuid.uuid4().hex[:16]}", project_id=project_id,
                actor_subject=actor, action="updated", before_state=project.model_dump(mode="json"),
                after_state=updated.model_dump(mode="json"), created_at=datetime.now(UTC),
            ))
            return updated

    def get_project_by_app(self, app_id: str, workspace_id: str) -> ProjectView:
        project = next((item for item in self.projects.values() if item.app_id == app_id and item.workspace_id == workspace_id), None)
        if project is None:
            raise KeyError(app_id)
        return project

    def get_project_policy(self, project_id: str, workspace_id: str) -> ProjectPolicyView:
        policy = self.project_policies.get(project_id)
        if policy is None or policy.workspace_id != workspace_id:
            raise KeyError(project_id)
        return policy

    def update_project_policy(self, project_id: str, request: ProjectPolicyUpdate, workspace_id: str, actor: str) -> ProjectPolicyView:
        with self.lock:
            policy = self.get_project_policy(project_id, workspace_id)
            if policy.row_version != request.expected_row_version:
                raise RuntimeError("PROJECT_POLICY_VERSION_CONFLICT")
            changes = request.model_dump(exclude={"expected_row_version"}, exclude_none=True)
            allowed = changes.get("allowed_cache_modes", policy.allowed_cache_modes)
            default = changes.get("default_cache_mode", policy.default_cache_mode)
            if default not in allowed:
                raise ValueError("DEFAULT_CACHE_MODE_NOT_ALLOWED")
            version = f"policy-v{policy.row_version + 1}"
            updated = policy.model_copy(update=changes | {
                "policy_version": version, "row_version": policy.row_version + 1, "updated_at": datetime.now(UTC),
            })
            self.project_policies[project_id] = updated
            self.semantic_threshold = updated.semantic_threshold
            project = self.projects[project_id]
            self.projects[project_id] = project.model_copy(update={"policy_version": version, "updated_at": datetime.now(UTC)})
            self.project_audit.append(ProjectAuditView(
                audit_id=f"audit_{uuid.uuid4().hex[:16]}", project_id=project_id,
                actor_subject=actor, action="policy_updated", before_state=policy.model_dump(mode="json"),
                after_state=updated.model_dump(mode="json"), created_at=datetime.now(UTC),
            ))
            return updated

    def list_project_audit(self, project_id: str, workspace_id: str) -> list[ProjectAuditView]:
        self.get_project_policy(project_id, workspace_id)
        return [item for item in reversed(self.project_audit) if item.project_id == project_id]

    def admit_model_request(self, project: ProjectView, estimated_tokens: int) -> ProjectPolicyView:
        policy = self.get_project_policy(project.project_id, project.workspace_id)
        minute = int(time.time() // 60)
        minute_key = (project.project_id, minute)
        count = self.quota_windows.get(minute_key, 0) + 1
        self.quota_windows[minute_key] = count
        month_key = (project.project_id, datetime.now(UTC).strftime("%Y-%m"))
        if count > policy.requests_per_minute:
            self.metrics["quota_denied"] += 1
            raise OverflowError("PROJECT_RATE_LIMIT_EXCEEDED")
        if self.monthly_tokens.get(month_key, 0) + estimated_tokens > policy.monthly_token_budget:
            self.metrics["quota_denied"] += 1
            raise OverflowError("PROJECT_TOKEN_BUDGET_EXCEEDED")
        self.monthly_tokens[month_key] = self.monthly_tokens.get(month_key, 0) + estimated_tokens
        return policy

    def record_model_usage(self, project: ProjectView, tokens: int, reserved_tokens: int) -> None:
        key = (project.project_id, datetime.now(UTC).strftime("%Y-%m"))
        self.monthly_tokens[key] = self.monthly_tokens.get(key, 0) + max(0, tokens) - max(0, reserved_tokens)

    def list_dlq(self) -> list[dict[str, object]]:
        return list(reversed(self.dlq))

    def replay_dlq(self, idempotency_key: str) -> dict[str, object]:
        item = next((entry for entry in self.dlq if entry.get("idempotency_key") == idempotency_key), None)
        if item is None:
            raise KeyError(idempotency_key)
        self.dlq.remove(item)
        self.writeback.append({**item, "attempt": 0})
        return {"status": "queued", "idempotency_key": idempotency_key}

    def _embedding(self, text: str, context: CacheContext) -> tuple[float, ...]:
        key = hashlib.sha256(f"{context.embedding_model}|{context.embedding_revision}|{context.embedding_dimension}|{context.embedding_normalization}|query|{text}".encode()).hexdigest()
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
            a.app_id, a.tenant_id, a.org_id, a.workspace_id, a.subject_scope, a.rbac_summary, a.context_mode, a.context_digest,
            a.prompt_version, a.llm_model, a.embedding_model, a.embedding_dimension,
            a.llm_revision, a.llm_params_digest, a.embedding_revision, a.embedding_normalization,
            a.distance_metric, a.knowledge_version, a.knowledge_version_seq, a.response_format,
            a.output_schema_digest, a.policy_version, a.namespace_version,
        ) == (
            b.app_id, b.tenant_id, b.org_id, b.workspace_id, b.subject_scope, b.rbac_summary, b.context_mode, b.context_digest,
            b.prompt_version, b.llm_model, b.embedding_model, b.embedding_dimension,
            b.llm_revision, b.llm_params_digest, b.embedding_revision, b.embedding_normalization,
            b.distance_metric, b.knowledge_version, b.knowledge_version_seq, b.response_format,
            b.output_schema_digest, b.policy_version, b.namespace_version,
        )

    def lookup(self, query: str, context: CacheContext, *, allow_semantic: bool = True) -> LookupResponse:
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
            if not allow_semantic:
                self.metrics["miss"] += 1
                return LookupResponse(status="miss", fingerprint=key)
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

    def list_sessions(self, app_id: str, workspace_id: str, owner: str) -> list[Session]:
        return sorted(
            (item for item in self.sessions.values() if item.app_id == app_id and item.workspace_id == workspace_id and item.owner_subject == owner),
            key=lambda item: item.session_id,
            reverse=True,
        )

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
            session.messages.append({
                "seq": session.last_seq,
                "created_at": datetime.now(UTC).isoformat(),
                **message.model_dump(exclude={"expected_last_seq", "owner_subject"}),
            })
            return session

    def delete_session(self, session_id: str, owner_subject: str) -> None:
        with self.lock:
            session = self.sessions[session_id]
            self._check_owner(session, owner_subject)
            del self.sessions[session_id]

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
            session.summary_covered_from_seq = update.covered_from_seq
            session.summary_source_digest = update.source_digest or hashlib.sha256(
                "|".join(str(item) for item in session.messages if update.covered_from_seq <= int(item["seq"]) <= update.through_seq).encode()
            ).hexdigest()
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
        used = len(session.summary or "")
        selected: list[dict[str, object]] = []
        for item in reversed(messages):
            cost = max(1, len(str(item["content"])) // 2)
            if selected and used + cost > request.token_budget:
                break
            if not selected and cost > request.token_budget:
                clipped = dict(item)
                clipped["content"] = str(item["content"])[-request.token_budget * 2:]
                selected.append(clipped)
                break
            selected.append(item)
            used += cost
        messages = list(reversed(selected))
        digest_source = f"{session.summary}|{messages}|{session.state}|{session.summary_version}|{session.state_version}"
        return {"session_id": session_id, "context_degraded": False, "summary": session.summary, "summary_covered_from_seq": session.summary_covered_from_seq, "summary_through_seq": session.summary_through_seq, "summary_source_digest": session.summary_source_digest, "messages": messages, "truncated": len(messages) < len([item for item in session.messages if int(item["seq"]) > session.summary_through_seq]), "token_budget": request.token_budget, "state": session.state, "state_version": session.state_version, "context_digest": hashlib.sha256(digest_source.encode()).hexdigest()}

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

    def consume_version_event(self, event) -> dict[str, object]:
        if event.event_id in self.invalidation_events:
            return {"status": "duplicate", "last_version_seq": self.version_cursors.get(event.kb_id, (0, ""))[0]}
        last_seq, _ = self.version_cursors.get(event.kb_id, (event.previous_version_seq, ""))
        if event.version_seq <= last_seq:
            self.invalidation_events.add(event.event_id)
            return {"status": "stale", "last_version_seq": last_seq}
        if event.previous_version_seq != last_seq or event.version_seq != last_seq + 1:
            return {"status": "gap", "last_version_seq": last_seq, "received_version_seq": event.version_seq}
        self.invalidate("ops-rag", event.version_id if event.event_type == "document_withdraw" else f"kb-{last_seq}", event.event_id)
        self.version_cursors[event.kb_id] = (event.version_seq, event.version_id)
        return {"status": "applied", "last_version_seq": event.version_seq, "active_version_id": event.version_id}

    def reconcile_version(self, snapshot: KnowledgeVersionReconcile) -> dict[str, object]:
        current_seq = self.version_cursors.get(snapshot.kb_id, (0, ""))[0]
        if snapshot.version_seq < current_seq:
            raise RuntimeError("RECONCILE_VERSION_REGRESSION")
        self.version_cursors[snapshot.kb_id] = (snapshot.version_seq, snapshot.version_id)
        removed = len(self.entries)
        self.entries.clear()
        self.invalidation_events.add(f"reconcile:{snapshot.kb_id}:{snapshot.version_seq}:{snapshot.snapshot_digest}")
        self.metrics["invalidated"] += removed
        return {"status": "reconciled", "last_version_seq": snapshot.version_seq, "active_version_id": snapshot.version_id, "invalidated": removed}

    def version_state(self, kb_id: str) -> dict[str, object]:
        seq, version = self.version_cursors.get(kb_id, (0, ""))
        return {"kb_id": kb_id, "last_version_seq": seq, "active_version_id": version, "reconciliation_required": False}

    def stream_status(self) -> dict[str, object]:
        return {"pending": len(self.writeback), "dlq": len(self.dlq), "lag": len(self.writeback)}
