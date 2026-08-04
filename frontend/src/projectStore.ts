import type {IntegrationProject} from './types'

const now = new Date().toISOString()
const seed: IntegrationProject[] = [
  {id: 'loading', name: '正在读取服务端项目目录', appId: 'loading', owner: '控制面', environment: '测试', policyVersion: '-', knowledgeVersion: '-', enabled: false, createdAt: now, checkedAt: now, rowVersion: 1, policy: null},
]

export function loadProjects(): IntegrationProject[] {
  return seed
}
