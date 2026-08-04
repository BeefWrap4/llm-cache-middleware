export type Metrics = {
  exact_hit: number
  semantic_hit: number
  miss: number
  bypass: number
  error: number
  writes: number
  cas_conflict: number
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
}
