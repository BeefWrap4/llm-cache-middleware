CREATE TABLE IF NOT EXISTS cache_sessions(
  session_id TEXT PRIMARY KEY, app_id TEXT NOT NULL, workspace_id TEXT NOT NULL,
  owner_subject TEXT NOT NULL, messages JSONB NOT NULL DEFAULT '[]'::jsonb,
  last_seq INTEGER NOT NULL DEFAULT 0, row_version INTEGER NOT NULL DEFAULT 1,
  summary TEXT, summary_through_seq INTEGER NOT NULL DEFAULT 0,
  summary_version INTEGER NOT NULL DEFAULT 0,
  state JSONB NOT NULL DEFAULT '{}'::jsonb, state_version INTEGER NOT NULL DEFAULT 0,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(), updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE cache_sessions ADD COLUMN IF NOT EXISTS summary_covered_from_seq INTEGER NOT NULL DEFAULT 1;
ALTER TABLE cache_sessions ADD COLUMN IF NOT EXISTS summary_source_digest TEXT;
CREATE TABLE IF NOT EXISTS cache_messages(
  session_id TEXT NOT NULL, seq BIGINT NOT NULL, message_id TEXT NOT NULL,
  role TEXT NOT NULL, content TEXT NOT NULL, metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY(session_id,seq), UNIQUE(session_id,message_id)
);
CREATE TABLE IF NOT EXISTS cache_invalidation_events(
  event_id TEXT PRIMARY KEY, app_id TEXT NOT NULL, knowledge_version TEXT NOT NULL,
  invalidated_count INTEGER NOT NULL, version_seq BIGINT, payload_digest TEXT,
  status TEXT NOT NULL DEFAULT 'applied', created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS cache_policies(
  app_id TEXT PRIMARY KEY, semantic_enabled BOOLEAN NOT NULL DEFAULT TRUE,
  allowed_context_modes JSONB NOT NULL DEFAULT '["context_free","shared"]'::jsonb,
  exact_ttl_seconds INTEGER NOT NULL DEFAULT 600, semantic_threshold DOUBLE PRECISION NOT NULL DEFAULT 0.82,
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
  semantic_threshold DOUBLE PRECISION NOT NULL DEFAULT 0.82, ttl_seconds INTEGER NOT NULL DEFAULT 600,
  requests_per_minute INTEGER NOT NULL DEFAULT 120, monthly_token_budget BIGINT NOT NULL DEFAULT 10000000,
  policy_version TEXT NOT NULL DEFAULT 'policy-v1', row_version BIGINT NOT NULL DEFAULT 1,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now(), UNIQUE(workspace_id,app_id)
);
INSERT INTO cache_policies(app_id) VALUES('ops-rag') ON CONFLICT(app_id) DO NOTHING;
INSERT INTO cache_version_cursor(consumer,kb_id,last_version_seq,active_version_id,namespace_version) VALUES('llm-cache','basestation-ops',1,'kb-v1',1) ON CONFLICT(consumer,kb_id) DO NOTHING;
INSERT INTO cache_projects(project_id,name,app_id,owner,environment,workspace_id,knowledge_version) VALUES('project_rag','基站运维知识库','ops-rag','网络运维平台组','生产','demo','kb-v1') ON CONFLICT(workspace_id,app_id) DO NOTHING;
INSERT INTO cache_projects(project_id,name,app_id,owner,environment,workspace_id,knowledge_version) VALUES('project_agent','基站问题定位 Agent','ops-agent','智能运维应用组','生产','demo','tools-v1') ON CONFLICT(workspace_id,app_id) DO NOTHING;
INSERT INTO cache_project_policies(project_id,app_id,workspace_id,default_cache_mode) SELECT project_id,app_id,workspace_id,CASE WHEN app_id='ops-rag' THEN 'exact' ELSE 'off' END FROM cache_projects ON CONFLICT(project_id) DO NOTHING;
