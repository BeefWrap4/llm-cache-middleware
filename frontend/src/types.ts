export type Metrics = {
  exact_hit: number
  semantic_hit: number
  shadow_hit: number
  miss: number
  bypass: number
  error: number
  writes: number
  cas_conflict: number
  quota_denied: number
  cache_entries: number
  embedding_entries: number
  sessions: number
  semantic_threshold: number
  cache_available: boolean
  history_available: boolean
  state_available: boolean
}

export type LookupResult = {status: string; answer?: string; similarity?: number; fingerprint: string; reason?: string}
export type Identity = {subject_id: string; workspace_id: string; roles: string[]; clearance: number}
export type AuthSession = {access_token: string; identity: Identity}
export type View = 'projects' | 'traffic' | 'sessions' | 'invalidate' | 'reliability'

export type IntegrationProject = {
  id: string
  name: string
  appId: string
  owner: string
  environment: '生产' | '预发' | '测试'
  policyVersion: string
  knowledgeVersion: string
  enabled: boolean
  createdAt: string
  checkedAt: string
  rowVersion: number
  policy: ApiProjectPolicy | null
}

export type ApiProjectPolicy = {
  project_id: string
  app_id: string
  workspace_id: string
  allowed_cache_modes: ('off'|'exact'|'exact_and_semantic'|'shadow')[]
  default_cache_mode: 'off'|'exact'|'exact_and_semantic'|'shadow'
  fail_mode: 'open'|'closed'
  semantic_threshold: number
  ttl_seconds: number
  requests_per_minute: number
  monthly_token_budget: number
  policy_version: string
  row_version: number
  updated_at: string
}

export type ApiProject = {
  project_id: string
  name: string
  app_id: string
  owner: string
  environment: IntegrationProject['environment']
  policy_version: string
  knowledge_version: string
  enabled: boolean
  row_version: number
  created_at: string
  updated_at: string
}
