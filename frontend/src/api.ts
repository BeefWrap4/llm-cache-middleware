import type {AuthSession} from './types'

let sessionCache: AuthSession | null = null
let sessionPromise: Promise<AuthSession> | null = null

export async function ensureSession() {
  if (sessionCache) return sessionCache
  if (!sessionPromise) {
    sessionPromise = fetch('/api/v1/auth/demo-session', {method: 'POST'}).then(async response => {
      if (!response.ok) throw new Error('无法获取演示身份')
      sessionCache = await response.json() as AuthSession
      return sessionCache
    }).finally(() => { sessionPromise = null })
  }
  return sessionPromise
}

export async function api(path: string, init: RequestInit = {}, retry = true): Promise<Response> {
  const session = await ensureSession()
  const headers = new Headers(init.headers)
  headers.set('Authorization', `Bearer ${session.access_token}`)
  const response = await fetch(path, {...init, headers})
  if (response.status === 401 && retry) {
    sessionCache = null
    return api(path, init, false)
  }
  if (!response.ok) {
    const body = await response.json().catch(() => null)
    throw new Error(body?.detail?.code ?? body?.detail ?? `HTTP ${response.status}`)
  }
  return response
}
