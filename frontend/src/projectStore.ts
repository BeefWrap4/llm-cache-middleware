import type {IntegrationProject} from './types'

const STORAGE_KEY = 'baseops-cache-projects-v1'
const now = new Date().toISOString()
const seed: IntegrationProject[] = [
  {id: 'project_rag', name: '基站运维知识库', appId: 'ops-rag', owner: '网络运维平台组', environment: '生产', policyVersion: 'policy-v3', knowledgeVersion: 'kb-v15', enabled: true, createdAt: now, checkedAt: now},
  {id: 'project_agent', name: '基站问题定位 Agent', appId: 'ops-agent', owner: '智能运维应用组', environment: '生产', policyVersion: 'policy-v2', knowledgeVersion: 'tools-v8', enabled: true, createdAt: now, checkedAt: now},
  {id: 'project_report', name: '巡检报告助手', appId: 'inspection-assistant', owner: '现场支撑组', environment: '预发', policyVersion: 'policy-v1', knowledgeVersion: 'template-v4', enabled: true, createdAt: now, checkedAt: now},
]

export function loadProjects(): IntegrationProject[] {
  try {
    const value = localStorage.getItem(STORAGE_KEY)
    const parsed = value ? JSON.parse(value) as IntegrationProject[] : seed
    return parsed.length ? parsed : seed
  } catch { return seed }
}

export function saveProjects(projects: IntegrationProject[]) {
  localStorage.setItem(STORAGE_KEY, JSON.stringify(projects))
}

export function createProject(input: Pick<IntegrationProject, 'name' | 'appId' | 'owner' | 'environment'>): IntegrationProject {
  const timestamp = new Date().toISOString()
  return {...input, id: `project_${crypto.randomUUID()}`, policyVersion: 'policy-v1', knowledgeVersion: 'kb-v1', enabled: true, createdAt: timestamp, checkedAt: timestamp}
}
