import {FormEvent, useEffect, useMemo, useState} from 'react'
import './auth.css'
import {api, ensureSession, logout} from './api'
import {Icon, type IconName} from './icons'
import {loadProjects} from './projectStore'
import type {ApiProject, ApiProjectPolicy, Identity, IntegrationProject, LookupResult, Metrics, View} from './types'

const navigation: {id: View; label: string; icon: IconName}[] = [
  {id: 'projects', label: '接入项目', icon: 'apps'},
  {id: 'traffic', label: '流量观测', icon: 'activity'},
  {id: 'sessions', label: '会话状态', icon: 'message'},
  {id: 'invalidate', label: '版本失效', icon: 'rotate'},
  {id: 'reliability', label: '故障域', icon: 'shield'},
]

type StreamStatus = {pending?: number; dlq?: number; lag?: number; [key: string]: unknown}

function fromApi(project: ApiProject, policy: ApiProjectPolicy | null = null): IntegrationProject {
  return {id:project.project_id,name:project.name,appId:project.app_id,owner:project.owner,environment:project.environment,policyVersion:project.policy_version,knowledgeVersion:project.knowledge_version,enabled:project.enabled,createdAt:project.created_at,checkedAt:project.updated_at,rowVersion:project.row_version,policy}
}

export function App() {
  const [view, setView] = useState<View>('projects')
  const [projects, setProjects] = useState<IntegrationProject[]>(loadProjects)
  const [selectedId, setSelectedId] = useState(() => projects[0].id)
  const [metrics, setMetrics] = useState<Metrics | null>(null)
  const [identity, setIdentity] = useState<Identity | null>(null)
  const [streamStatus, setStreamStatus] = useState<StreamStatus | null>(null)
  const [query, setQuery] = useState('fan alarm')
  const [lookupResult, setLookupResult] = useState<LookupResult | null>(null)
  const [sessionResult, setSessionResult] = useState<Record<string, unknown> | null>(null)
  const [invalidationResult, setInvalidationResult] = useState('')
  const [search, setSearch] = useState('')
  const [showCreate, setShowCreate] = useState(false)
  const [notice, setNotice] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)

  const selected = projects.find(project => project.id === selectedId) ?? projects[0]
  const filteredProjects = useMemo(() => {
    const keyword = search.trim().toLowerCase()
    return keyword ? projects.filter(project => `${project.name} ${project.appId} ${project.owner}`.toLowerCase().includes(keyword)) : projects
  }, [projects, search])

  const refresh = async () => {
    const sessionPromise = ensureSession()
    const metricsPromise = api('/api/v1/metrics').then(response => response.json())
    const streamsPromise = api('/api/v1/writeback/status').then(response => response.json()).catch(() => null)
    const projectsPromise = api('/api/v1/projects').then(response => response.json() as Promise<ApiProject[]>).then(items => Promise.all(items.map(async item => {
      const policy = await api(`/api/v1/projects/${item.project_id}/policy`).then(response => response.json() as Promise<ApiProjectPolicy>)
      return fromApi(item, policy)
    })))
    const [session, latestMetrics, streams, latestProjects] = await Promise.all([sessionPromise, metricsPromise, streamsPromise, projectsPromise])
    setIdentity(session.identity); setMetrics(latestMetrics); setStreamStatus(streams)
    setProjects(latestProjects)
    if (!latestProjects.some(item => item.id === selectedId) && latestProjects[0]) setSelectedId(latestProjects[0].id)
  }

  useEffect(() => { void refresh().catch(caught => setError(String(caught.message ?? caught))) }, [])

  const execute = async (work: () => Promise<void>) => {
    setBusy(true); setError(''); setNotice('')
    try { await work() } catch (caught) { setError(String((caught as Error).message ?? caught)) } finally { setBusy(false) }
  }

  const contextFor = (project = selected) => ({
    app_id: project.appId,
    workspace_id: identity?.workspace_id ?? 'demo',
    knowledge_version: project.knowledgeVersion,
    policy_version: project.policyVersion,
  })

  const testLookup = (event?: FormEvent) => {
    event?.preventDefault()
    void execute(async () => {
      const result = await api('/api/v1/cache/lookup', {method: 'POST', headers: {'content-type': 'application/json'}, body: JSON.stringify({query, context: contextFor()})}).then(response => response.json())
      setLookupResult(result); await refresh(); setNotice(`已完成 ${selected.name} 的缓存链路检查。`)
    })
  }

  const writeCache = () => void execute(async () => {
    await api('/api/v1/cache/write', {method: 'POST', headers: {'content-type': 'application/json'}, body: JSON.stringify({query, answer: '检查风扇供电、连接器与最近十五分钟转速曲线。', context: contextFor(), idempotency_key: `${selected.appId}-${query}`})})
    await refresh(); setNotice(`${selected.appId} 的测试答案已进入异步写回队列。`)
  })

  const toggleProject = (project: IntegrationProject) => void execute(async () => {
    await api(`/api/v1/projects/${project.id}`, {method:'PATCH',headers:{'content-type':'application/json'},body:JSON.stringify({expected_row_version:project.rowVersion,enabled:!project.enabled})})
    await refresh(); setNotice(`${project.name} 已${project.enabled ? '暂停' : '启用'}缓存接入。`)
  })

  const toggleShadow = (project: IntegrationProject) => void execute(async () => {
    if (!project.policy) throw new Error('项目策略尚未加载')
    const next = project.policy.default_cache_mode === 'shadow' ? 'exact' : 'shadow'
    await api(`/api/v1/projects/${project.id}/policy`, {method:'PUT',headers:{'content-type':'application/json'},body:JSON.stringify({expected_row_version:project.policy.row_version,default_cache_mode:next})})
    await refresh(); setNotice(`${project.name} 默认缓存模式已切换为 ${next}。`)
  })

  const addProject = (input: Pick<IntegrationProject, 'name'|'appId'|'owner'|'environment'>) => void execute(async () => {
    const body = await api('/api/v1/projects',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({name:input.name,app_id:input.appId,owner:input.owner,environment:input.environment})}).then(response=>response.json() as Promise<ApiProject>)
    await refresh(); setSelectedId(body.project_id); setShowCreate(false); setNotice(`${body.name} 已写入服务端项目目录。`)
  })

  const toggleCacheAvailability = () => void execute(async () => {
    await api(`/api/v1/admin/cache-availability?available=${!metrics?.cache_available}`, {method: 'PUT'})
    await refresh(); setNotice(metrics?.cache_available ? '已注入缓存故障，业务请求将显式回源。' : '缓存服务已恢复。')
  })

  const runSessionDemo = () => void execute(async () => {
    const owner = identity?.subject_id ?? 'demo-user'
    const created = await api('/api/v1/sessions', {method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({app_id:selected.appId,workspace_id:'demo',owner_subject:owner})}).then(response=>response.json())
    const id = created.session_id
    await api(`/api/v1/sessions/${id}/messages`, {method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({owner_subject:owner,message_id:`ui-${Date.now()}`,role:'user',content:'检查 station-demo',expected_last_seq:0})})
    await api(`/api/v1/sessions/${id}/summary`, {method:'PUT',headers:{'content-type':'application/json'},body:JSON.stringify({owner_subject:owner,summary:'用户要求检查基站',through_seq:1,expected_summary_version:0})})
    await api(`/api/v1/sessions/${id}/state/station_id`, {method:'PUT',headers:{'content-type':'application/json'},body:JSON.stringify({owner_subject:owner,value:'station-demo',expected_state_version:0})})
    const context = await api(`/api/v1/sessions/${id}/context`, {method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({owner_subject:owner})}).then(response=>response.json())
    setSessionResult(context); await refresh(); setNotice(`会话 ${id} 的消息、摘要、业务状态与上下文已验证。`)
  })

  const invalidate = () => void execute(async () => {
    const version = `ui-kb-${Date.now()}`
    await api('/api/v1/cache/write',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({query:`version ${version}`,answer:'待失效答案',context:{...contextFor(),knowledge_version:version},idempotency_key:version})})
    const body = await api('/api/v1/cache/invalidate',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({app_id:selected.appId,knowledge_version:version,event_id:`event-${version}`})}).then(response=>response.json())
    setInvalidationResult(`${version} 已失效 ${body.invalidated} 条`); await refresh()
  })

  const setDomains = (body: Record<string, boolean>) => void execute(async () => {
    await api('/api/v1/admin/availability',{method:'PUT',headers:{'content-type':'application/json'},body:JSON.stringify(body)})
    await refresh(); setNotice('故障域状态已更新。')
  })

  const total = metrics ? metrics.exact_hit + metrics.semantic_hit + metrics.miss + metrics.bypass + metrics.error : 0

  return <div className="product-shell">
    <aside className="global-rail"><div className="brand-mark">BO</div><nav>{navigation.map(item => <button className={view === item.id ? 'active' : ''} onClick={() => setView(item.id)} key={item.id}><Icon name={item.icon}/><span>{item.label}</span></button>)}</nav><button className="rail-user" title="退出企业登录" aria-label="退出企业登录" onClick={() => void logout()}><span>{identity?.roles[0]?.slice(0,1).toUpperCase() ?? 'U'}</span><i className="presence-dot"/></button></aside>
    <main className="product-main">
      <header className="topbar"><div><h1>AI 应用缓存中间件</h1><p>多应用共享的缓存、会话与状态基础设施</p></div><div className="topbar-meta"><div><span>受信工作空间</span><strong>{identity?.workspace_id ?? '校验中'}</strong></div><div className={`service-state ${metrics?.state_available ? '' : 'blocked'}`}><i className="presence-dot"/><span>{metrics?.state_available ? '服务正常' : '状态面阻断'}</span></div><button className="auth-logout" onClick={() => void logout()}>退出</button></div></header>
      {error ? <div className="toast error" role="alert">{error}<button onClick={() => setError('')}>×</button></div> : null}
      {notice ? <div className="toast success" role="status">{notice}<button onClick={() => setNotice('')}>×</button></div> : null}
      {view === 'projects' ? <ProjectsView projects={filteredProjects} selected={selected} metrics={metrics} streamStatus={streamStatus} search={search} query={query} result={lookupResult} busy={busy} onSearch={setSearch} onSelect={setSelectedId} onCreate={() => setShowCreate(true)} onToggle={toggleProject} onToggleShadow={toggleShadow} onRefresh={() => void execute(refresh)} onQuery={setQuery} onLookup={testLookup} onWrite={writeCache}/> : null}
      {view === 'traffic' ? <TrafficView metrics={metrics} total={total} selected={selected} query={query} result={lookupResult} busy={busy} onQuery={setQuery} onLookup={testLookup} onWrite={writeCache}/> : null}
      {view === 'sessions' ? <SessionsView metrics={metrics} result={sessionResult} busy={busy} onRun={runSessionDemo}/> : null}
      {view === 'invalidate' ? <InvalidateView selected={selected} result={invalidationResult} busy={busy} onInvalidate={invalidate}/> : null}
      {view === 'reliability' ? <ReliabilityView metrics={metrics} busy={busy} onToggleCache={toggleCacheAvailability} onSetDomains={setDomains}/> : null}
    </main>
    {showCreate ? <CreateProjectDialog onClose={() => setShowCreate(false)} onCreate={addProject}/> : null}
  </div>
}

function projectHealth(project: IntegrationProject, metrics: Metrics | null) {
  if (!project.enabled) return {label:'已暂停', className:'paused'}
  if (!metrics?.state_available) return {label:'阻断', className:'blocked'}
  if (!metrics.cache_available || !metrics.history_available) return {label:'降级', className:'degraded'}
  return {label:'健康', className:'healthy'}
}

function ProjectsView({projects,selected,metrics,streamStatus,search,query,result,busy,onSearch,onSelect,onCreate,onToggle,onToggleShadow,onRefresh,onQuery,onLookup,onWrite}:{projects:IntegrationProject[];selected:IntegrationProject;metrics:Metrics|null;streamStatus:StreamStatus|null;search:string;query:string;result:LookupResult|null;busy:boolean;onSearch:(v:string)=>void;onSelect:(id:string)=>void;onCreate:()=>void;onToggle:(p:IntegrationProject)=>void;onToggleShadow:(p:IntegrationProject)=>void;onRefresh:()=>void;onQuery:(v:string)=>void;onLookup:(e:FormEvent)=>void;onWrite:()=>void}){
  const health=projectHealth(selected,metrics)
  return <div className="page"><div className="page-heading"><div><h2>已接入项目</h2><p>统一查看应用接入、缓存策略与运行状态</p></div><button className="primary-button" onClick={onCreate}><Icon name="plus" size={16}/>接入新项目</button></div>
    <section className="summary-strip"><Metric label="接入项目" value={projects.length}/><Metric label="启用中" value={projects.filter(item=>item.enabled).length}/><Metric label="缓存条目" value={metrics?.cache_entries??0}/><Metric label="异步写入" value={metrics?.writes??0}/></section>
    <div className="project-layout"><section className="surface project-list"><div className="surface-toolbar"><label className="search-box"><Icon name="search" size={16}/><input value={search} onChange={event=>onSearch(event.target.value)} placeholder="搜索名称、App ID 或负责人"/></label><button className="icon-button" onClick={onRefresh} aria-label="刷新项目状态"><Icon name="refresh" size={17}/></button></div><div className="project-table"><div className="table-head"><span>项目</span><span>环境</span><span>策略版本</span><span>状态</span></div>{projects.map(project=>{const state=projectHealth(project,metrics);return <button className={`project-row ${selected.id===project.id?'selected':''}`} key={project.id} onClick={()=>onSelect(project.id)}><div><span className="project-icon">{project.name.slice(0,1)}</span><div><strong>{project.name}</strong><small>{project.appId} · {project.owner}</small></div></div><span>{project.environment}</span><code>{project.policyVersion}</code><em className={state.className}><i/>{state.label}</em></button>})}</div></section>
      <aside className="surface project-detail"><header><div><span className="project-icon large">{selected.name.slice(0,1)}</span><div><h3>{selected.name}</h3><p>{selected.appId}</p></div></div><em className={`status-label ${health.className}`}>{health.label}</em></header><dl><div><dt>负责人</dt><dd>{selected.owner}</dd></div><div><dt>运行环境</dt><dd>{selected.environment}</dd></div><div><dt>策略版本</dt><dd>{selected.policyVersion}</dd></div><div><dt>知识版本</dt><dd>{selected.knowledgeVersion}</dd></div><div><dt>默认模式</dt><dd>{selected.policy?.default_cache_mode??'加载中'}</dd></div><div><dt>请求上限</dt><dd>{selected.policy?`${selected.policy.requests_per_minute}/min`:'-'}</dd></div><div><dt>月 Token 预算</dt><dd>{selected.policy?.monthly_token_budget.toLocaleString()??'-'}</dd></div><div><dt>失败策略</dt><dd>{selected.policy?.fail_mode??'-'}</dd></div></dl><div className="domain-status"><h4>运行状态</h4><StatusLine label="Cache / Search" ok={Boolean(metrics?.cache_available)} text={metrics?.cache_available?'UP':'DOWN'}/><StatusLine label="History / Streams" ok={Boolean(metrics?.history_available)} text={metrics?.history_available?'UP':'DOWN'}/><StatusLine label="PostgreSQL State" ok={Boolean(metrics?.state_available)} text={metrics?.state_available?'UP':'DOWN'}/><StatusLine label="Writeback Pending" ok={(Number(streamStatus?.pending??0))===0} text={String(streamStatus?.pending??0)}/><StatusLine label="Writeback DLQ" ok={(Number(streamStatus?.dlq??0))===0} text={String(streamStatus?.dlq??0)}/></div><form className="project-test" onSubmit={onLookup}><label>链路验证<input value={query} onChange={event=>onQuery(event.target.value)}/></label><div><button className="primary-button" disabled={busy}>查询</button><button type="button" className="secondary-button" onClick={onWrite} disabled={busy}>写入测试</button></div>{result?<p><strong>{result.status}</strong><span>{result.answer??result.reason??'未命中，进入原模型链路'}</span></p>:null}</form><button className="project-toggle" onClick={()=>onToggleShadow(selected)} disabled={busy}>切换 {selected.policy?.default_cache_mode==='shadow'?'Exact':'Shadow'} 策略</button><button className="project-toggle" onClick={()=>onToggle(selected)}><Icon name={selected.enabled?'pause':'check'} size={15}/>{selected.enabled?'暂停项目接入':'重新启用项目'}</button></aside>
    </div></div>
}

function TrafficView({metrics,total,selected,query,result,busy,onQuery,onLookup,onWrite}:{metrics:Metrics|null;total:number;selected:IntegrationProject;query:string;result:LookupResult|null;busy:boolean;onQuery:(v:string)=>void;onLookup:(e:FormEvent)=>void;onWrite:()=>void}){const keys=['exact_hit','semantic_hit','miss','bypass','error'] as const;return <div className="page"><div className="page-heading"><div><h2>流量观测</h2><p>{selected.name} · 请求终态与缓存链路验证</p></div></div><div className="two-column"><section className="surface"><div className="surface-title"><h3>请求终态分布</h3><span>{total} 个可观测请求</span></div><div className="bars">{keys.map((key,index)=><div className="bar" key={key}><label>{key}</label><div><i className={`bar-${index}`} style={{width:`${total?metrics![key]/total*100:0}%`}}/></div><strong>{metrics?.[key]??0}</strong></div>)}</div></section><section className="surface test-console"><h3>缓存链路验证</h3><form onSubmit={onLookup}><label>查询内容<input value={query} onChange={event=>onQuery(event.target.value)}/></label><div><button className="primary-button" disabled={busy}>查询</button><button type="button" className="secondary-button" onClick={onWrite} disabled={busy}>写入</button></div></form>{result?<div className="lookup-result"><strong>{result.status}</strong><p>{result.answer??result.reason??'未命中，进入原模型链路'}</p><code>{result.fingerprint}</code></div>:<div className="empty-state">执行一次查询以查看指纹、终态与回退原因。</div>}</section></div></div>}

function SessionsView({metrics,result,busy,onRun}:{metrics:Metrics|null;result:Record<string,unknown>|null;busy:boolean;onRun:()=>void}){return <div className="page"><div className="page-heading"><div><h2>会话状态</h2><p>消息、摘要和业务状态使用独立版本号进行 CAS 更新</p></div><button className="primary-button" onClick={onRun} disabled={busy}><Icon name="bolt" size={16}/>运行 CAS 演示</button></div><section className="summary-strip"><Metric label="会话数量" value={metrics?.sessions??0}/><Metric label="CAS 冲突" value={metrics?.cas_conflict??0}/><Metric label="历史域" value={metrics?.history_available?'UP':'DOWN'}/><Metric label="状态域" value={metrics?.state_available?'UP':'DOWN'}/></section><section className="surface session-context"><div><h3>上下文装配结果</h3><p>短期消息、长期摘要和业务状态按 token budget 合并。</p></div>{result?<pre>{JSON.stringify(result,null,2)}</pre>:<div className="empty-state">运行演示后展示真实 session_id、摘要覆盖范围、状态版本和上下文摘要。</div>}</section></div>}

function InvalidateView({selected,result,busy,onInvalidate}:{selected:IntegrationProject;result:string;busy:boolean;onInvalidate:()=>void}){return <div className="page"><div className="page-heading"><div><h2>知识版本失效</h2><p>按应用与知识版本执行幂等失效，不影响其他项目</p></div></div><section className="surface invalidate-panel"><div className="invalidate-target"><span>目标项目</span><strong>{selected.name}</strong><code>{selected.appId} · {selected.knowledgeVersion}</code></div><Icon name="arrow" size={24}/><div className="invalidate-target"><span>消费策略</span><strong>event_id 幂等</strong><code>仅清理匹配 fingerprint namespace</code></div><button className="primary-button" onClick={onInvalidate} disabled={busy}>写入并失效测试版本</button>{result?<p role="status">{result}</p>:null}</section></div>}

function ReliabilityView({metrics,busy,onToggleCache,onSetDomains}:{metrics:Metrics|null;busy:boolean;onToggleCache:()=>void;onSetDomains:(v:Record<string,boolean>)=>void}){return <div className="page"><div className="page-heading"><div><h2>故障域与降级</h2><p>缓存搜索与状态事件分离，按数据语义选择 fail-open 或 fail-closed</p></div></div><div className="domain-grid"><DomainCard title="Cache / Search" icon="database" ok={Boolean(metrics?.cache_available)} text="Exact KV · Semantic Vector · Embedding" policy="故障时显式回源，不返回错误缓存"/><DomainCard title="State / Event" icon="activity" ok={Boolean(metrics?.state_available&&metrics?.history_available)} text="Session · Streams · Pending · DLQ" policy="状态写入失败时 fail-closed"/></div><section className="surface action-panel"><h3>故障注入</h3><div><button disabled={busy} onClick={onToggleCache}>{metrics?.cache_available?'注入 Cache 故障':'恢复 Cache'}</button><button disabled={busy} onClick={()=>onSetDomains({history:false})}>注入 History 故障</button><button disabled={busy} onClick={()=>onSetDomains({state:false})}>注入 State 故障</button><button className="restore" disabled={busy} onClick={()=>onSetDomains({cache:true,history:true,state:true})}>恢复全部故障域</button></div></section></div>}

function CreateProjectDialog({onClose,onCreate}:{onClose:()=>void;onCreate:(v:Pick<IntegrationProject,'name'|'appId'|'owner'|'environment'>)=>void}){const[name,setName]=useState('');const[appId,setAppId]=useState('');const[owner,setOwner]=useState('');const[environment,setEnvironment]=useState<IntegrationProject['environment']>('测试');const submit=(event:FormEvent)=>{event.preventDefault();if(name.trim()&&appId.trim()&&owner.trim())onCreate({name:name.trim(),appId:appId.trim(),owner:owner.trim(),environment})};return <div className="dialog-backdrop" role="presentation" onMouseDown={event=>{if(event.currentTarget===event.target)onClose()}}><section className="dialog" role="dialog" aria-modal="true" aria-labelledby="create-title"><header><div><h2 id="create-title">接入新项目</h2><p>登记应用标识和责任信息，默认使用安全缓存策略。</p></div><button className="icon-button" onClick={onClose} aria-label="关闭"><Icon name="x"/></button></header><form onSubmit={submit}><label>项目名称<input autoFocus value={name} onChange={event=>setName(event.target.value)} placeholder="例如：告警归因助手" required/></label><label>App ID<input value={appId} onChange={event=>setAppId(event.target.value)} placeholder="例如：alarm-assistant" required/></label><label>负责人<input value={owner} onChange={event=>setOwner(event.target.value)} placeholder="团队或负责人" required/></label><label>环境<select value={environment} onChange={event=>setEnvironment(event.target.value as IntegrationProject['environment'])}><option>生产</option><option>预发</option><option>测试</option></select></label><footer><button type="button" className="secondary-button" onClick={onClose}>取消</button><button className="primary-button">确认接入</button></footer></form></section></div>}

function StatusLine({label,ok,text}:{label:string;ok:boolean;text:string}){return <div><span>{label}</span><strong className={ok?'ok':'down'}><i/>{text}</strong></div>}
function DomainCard({title,icon,ok,text,policy}:{title:string;icon:IconName;ok:boolean;text:string;policy:string}){return <section className="surface domain-card"><header><span><Icon name={icon}/></span><em className={ok?'healthy':'blocked'}><i/>{ok?'UP':'DOWN'}</em></header><h3>{title}</h3><p>{text}</p><footer>{policy}</footer></section>}
function Metric({label,value}:{label:string;value:string|number}){return <div className="metric"><span>{label}</span><strong>{value}</strong></div>}
