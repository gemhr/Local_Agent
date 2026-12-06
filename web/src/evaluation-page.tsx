import { useEffect, useRef, useState, type FormEvent } from 'react'
import { Link, useSearchParams } from 'react-router'
import { ApiError, errorText, type Space, type WorkspaceApi } from './api'
import { Banner } from './spaces'

type Resource = { id: string; name?: string; status?: string; created_at?: string; gate_id?: string }
type Page<T> = { items: T[] | null; next_cursor?: string }
type Ref = { entity_id: string; version: string }
type DatasetVersion = { ref: Ref; content: { body: { ordered_cases: Ref[] } } }
type Overview = {
  project: { name: string; capabilities?: string[] }
  space_write: boolean
  profiles: { id: string; label: string; online: boolean }[]
}
type Target = { kind: 'AGENT' | 'WORKFLOW'; id: string; version: string; runtime: string; name: string; online: boolean; reason?: string }
const targetKey = (target: Target) => `${target.kind}:${target.id}:${target.version}`
type Result = { id: string; case_id: string; case_version: string; evaluator: Ref; evaluation_verdict: string; score: number | null; source_error: string; evidence: unknown[] }
type Attempt = { id: string; workspace_evidence?: { agentcore_run_id: string; workflow_run_id: string; trace_id: string; artifact_digest: string } }
type Run = { id: string; pipeline_state: string; coverage: { Expected: number; Completed: number; Missing: number; Unknown: number; Error: number }; attempts: Attempt[]; results: Result[] }
type Summary = Record<string, unknown>
type Catalog = 'datasets' | 'runs' | 'results' | 'experiments' | 'gates' | 'policies'
const sections: { name: Catalog; label: string; empty: string }[] = [
  { name: 'datasets', label: '数据集', empty: '暂无数据集' },
  { name: 'runs', label: '评测任务', empty: '暂无评测任务' },
  { name: 'results', label: '评测结果', empty: '暂无评测结果' },
  { name: 'experiments', label: '基线与候选', empty: '暂无实验' },
  { name: 'gates', label: '回归与质量门禁', empty: '暂无门禁记录' },
  { name: 'policies', label: '门禁规则', empty: '暂无门禁规则' },
]
const active = new Set(['PENDING', 'RUNNING'])

function detail(value: unknown) {
  return <pre className="event-message">{JSON.stringify(value, null, 2)}</pre>
}

export function EvaluationPage({ api, space, user }: { api: WorkspaceApi; space: Space; user: string }) {
  const [params, setParams] = useSearchParams()
  const runId = params.get('evalRun') ?? ''
  const [overview, setOverview] = useState<Overview>()
  const [lists, setLists] = useState<Partial<Record<Catalog, Page<Resource>>>>({})
  const [dataset, setDataset] = useState('')
  const [datasetInfo, setDatasetInfo] = useState<Resource>()
  const [versions, setVersions] = useState<DatasetVersion[]>([])
  const [version, setVersion] = useState('')
  const [profile, setProfile] = useState('')
  const [targets, setTargets] = useState<Target[]>([])
  const [targetIndex, setTargetIndex] = useState('')
  const [run, setRun] = useState<Run>()
  const [selection, setSelection] = useState<{ catalog: 'gates' | 'experiments' | 'results' | 'policies'; resource: string }>()
  const [record, setRecord] = useState<Summary>()
  const [holdout, setHoldout] = useState<Summary>()
  const [error, setError] = useState('')
  const [runError, setRunError] = useState('')
  const [epoch, setEpoch] = useState(0)
  const [datasetEpoch, setDatasetEpoch] = useState(0)
  const [busy, setBusy] = useState(false)
  const [blocked, setBlocked] = useState(false)
  const scope = useRef<AbortController | undefined>(undefined)
  const prefix = 'evaluations'
  const storage = `workspace-evaluation:${user}:${space.id}`

  function selectRun(value: string) {
    const next = new URLSearchParams(params)
    if (value) next.set('evalRun', value)
    else next.delete('evalRun')
    setParams(next)
  }

  function failed(failure: unknown, root = false) {
    if (failure instanceof ApiError && ([401, 403].includes(failure.status)
        || (failure.status === 404 && failure.code !== 'EVALUATION_NOT_FOUND'))) {
      setBlocked(true); setOverview(undefined); setLists({}); setRun(undefined)
      setRecord(undefined); setDatasetInfo(undefined); setVersions([]); setHoldout(undefined)
      scope.current?.abort()
    }
    if (root) { setOverview(undefined); setLists({}) }
    setError(errorText(failure))
  }

  useEffect(() => {
    const controller = new AbortController()
    scope.current = controller
    setBlocked(false); setError('')
    async function load() {
      try {
        const loaded = await api.execution<Overview>(space.id, prefix, controller.signal)
        const [pages, available] = await Promise.all([
          Promise.all(sections.map(({ name }) =>
            api.execution<Page<Resource>>(space.id, `${prefix}/${name}`, controller.signal))),
          loaded.profiles.some(item => item.online)
            ? api.execution<Target[]>(space.id, `${prefix}/targets`, controller.signal) : Promise.resolve([]),
        ])
        if (controller.signal.aborted) return
        setOverview(loaded)
        setTargets(available)
        setProfile(current => current || loaded.profiles[0]?.id || '')
        setLists(Object.fromEntries(sections.map(({ name }, index) => [name, pages[index]])))
      } catch (failure) { if (!controller.signal.aborted) failed(failure, true) }
    }
    void load()
    return () => controller.abort()
  }, [api, space.id, epoch])

  useEffect(() => {
    const controller = new AbortController()
    if (!dataset || blocked || !overview) return
    setDatasetInfo(undefined); setVersions([]); setVersion(''); setHoldout(undefined)
    const base = `${prefix}/datasets/${encodeURIComponent(dataset)}`
    Promise.all([
      api.execution<Resource>(space.id, base, controller.signal),
      api.execution<Page<DatasetVersion>>(space.id, `${base}/versions?limit=100`, controller.signal),
    ]).then(([info, page]) => {
      if (!controller.signal.aborted) { setDatasetInfo(info); setVersions(page.items ?? []) }
    }, failure => { if (!controller.signal.aborted) failed(failure) })
    return () => controller.abort()
  }, [api, space.id, dataset, blocked, Boolean(overview), datasetEpoch])

  useEffect(() => {
    const controller = new AbortController()
    let timer: number | undefined
    setRun(undefined); setRunError('')
    if (!runId || blocked || !overview) return
    async function update() {
      try {
        const row = await api.execution<Run>(space.id, `${prefix}/runs/${encodeURIComponent(runId)}`, controller.signal)
        if (controller.signal.aborted) return
        setRun(row); setRunError('')
        if (active.has(row.pipeline_state)) timer = window.setTimeout(update, 3000)
      } catch (failure) {
        if (controller.signal.aborted) return
        if (failure instanceof ApiError && [401, 403, 404].includes(failure.status)) {
          setRun(undefined); failed(failure)
        } else setRunError(errorText(failure))
      }
    }
    void update()
    return () => { controller.abort(); window.clearTimeout(timer) }
  }, [api, space.id, runId, blocked, Boolean(overview), epoch])

  useEffect(() => {
    const controller = new AbortController()
    setRecord(undefined)
    if (!selection || blocked || !overview) return
    const path = `${prefix}/${selection.catalog}/${encodeURIComponent(selection.resource)}`
    const entries = [api.execution<Summary>(space.id, path, controller.signal)]
    if (selection.catalog === 'gates') {
      entries.push(api.execution<Summary>(space.id, `${path}/regressions`, controller.signal))
      entries.push(api.execution<Summary>(space.id, `${path}/cases`, controller.signal))
    } else if (selection.catalog === 'policies') {
      entries.push(api.execution<Summary>(space.id, `${path}/versions`, controller.signal))
    }
    Promise.all(entries).then(([main, regressions, cases]) => {
      if (controller.signal.aborted) return
      if (selection.catalog === 'gates') setRecord({ 门禁: main, 回归: regressions, Case: cases })
      else if (selection.catalog === 'policies') setRecord({ 规则: main, 版本: regressions })
      else setRecord(main)
    }, failure => { if (!controller.signal.aborted) failed(failure) })
    return () => controller.abort()
  }, [api, space.id, selection, blocked, Boolean(overview), epoch])

  async function command(path: string, payload: object, done: (row: Resource) => void) {
    const signal = scope.current?.signal
    if (!signal || signal.aborted || busy) return
    const key = `${storage}:${path}`
    const input = JSON.stringify(payload)
    const saved = sessionStorage.getItem(key)
    const prior = saved ? JSON.parse(saved) as { input: string; id: string } : undefined
    const id = prior?.input === input ? prior.id : crypto.randomUUID()
    sessionStorage.setItem(key, JSON.stringify({ id, input }))
    setBusy(true); setError('')
    try {
      const response = await api.execution<Resource>(space.id, `${prefix}/${path}`, signal, 'POST', { ...payload, request_id: id })
      if (!signal.aborted) { sessionStorage.removeItem(key); done(response) }
    } catch (failure) { if (!signal.aborted) failed(failure) }
    finally { setBusy(false) }
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!dataset || !version || !profile) return
    const selected = targets.find(item => targetKey(item) === targetIndex)
    if (online && (!targetIndex || !selected?.online)) return
    const execution = online && selected ? { kind: selected.kind, id: selected.id, version: selected.version, runtime: selected.runtime } : undefined
    void command('runs', { dataset: { entity_id: dataset, version }, profile, execution }, row => {
      selectRun(row.id)
      setEpoch(value => value + 1)
    })
  }

  async function loadMore(catalog: Catalog, cursor: string) {
    const signal = scope.current?.signal
    if (!signal || signal.aborted) return
    try {
      const next = await api.execution<Page<Resource>>(space.id, `${prefix}/${catalog}?cursor=${encodeURIComponent(cursor)}`, signal)
      if (signal.aborted) return
      setLists(previous => ({ ...previous, [catalog]: { ...next, items: [...(previous[catalog]?.items ?? []), ...(next.items ?? [])] } }))
    } catch (failure) { if (!signal.aborted) failed(failure) }
  }

  async function getHoldout() {
    const signal = scope.current?.signal
    if (!signal || signal.aborted) return
    try {
      const result = await api.execution<Summary>(space.id,
        `${prefix}/datasets/${dataset}/versions/${encodeURIComponent(version)}/holdout-verification`, signal)
      if (!signal.aborted) setHoldout(result)
    } catch (failure) { if (!signal.aborted) failed(failure) }
  }

  function createDataset(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const name = String(new FormData(event.currentTarget).get('name')).trim()
    if (name) void command('datasets', { name }, row => { setDataset(row.id); setEpoch(value => value + 1) })
  }

  function publish(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const input = new FormData(event.currentTarget)
    const refs = String(input.get('cases')).trim().split('\n').map(line => {
      const [entity_id, version] = line.trim().split(/\s+/, 2)
      return { entity_id, version }
    })
    if (refs.some(ref => !ref.entity_id || !ref.version)) { setError('每行输入一个 Case ID 和版本。'); return }
    void command(`datasets/${dataset}/versions`, { version: input.get('version'), ordered_cases: refs }, () => setDatasetEpoch(value => value + 1))
  }

  function gate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const input = new FormData(event.currentTarget)
    void command('gates', {
      baseline_run: input.get('baseline'), candidate_run: input.get('candidate'),
      policy: { entity_id: input.get('policy'), version: input.get('version') },
    }, row => {
      if (row.gate_id) setSelection({ catalog: 'gates', resource: row.gate_id })
      setEpoch(value => value + 1)
    })
  }

  function createPolicy(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const name = new FormData(event.currentTarget).get('name')
    if (name) void command('policies', { name }, row => {
      setSelection({ catalog: 'policies', resource: row.id })
      setEpoch(value => value + 1)
    })
  }

  function publishPolicy(event: FormEvent<HTMLFormElement>, policyId: string) {
    event.preventDefault()
    const input = new FormData(event.currentTarget)
    let body: unknown
    try { body = JSON.parse(String(input.get('policy'))) }
    catch { setError('门禁规则需要合法 JSON 对象。'); return }
    if (!body || typeof body !== 'object' || Array.isArray(body)) {
      setError('门禁规则需要合法 JSON 对象。'); return
    }
    void command(`policies/${policyId}/versions`, { version: input.get('version'), policy: body },
      () => setEpoch(value => value + 1))
  }

  const capabilities = overview?.space_write ? overview.project.capabilities ?? [] : []
  const online = overview?.profiles.find(item => item.id === profile)?.online
  const selectedVersion = versions.find(row => row.ref.version === version)
  return <>
    <header className="page-heading"><div><h1>评测中心</h1><p>{overview?.project.name ?? space.name}</p></div>
      <button type="button" className="button secondary" onClick={() => {setError(''); setEpoch(value => value + 1)}}>重新加载</button>
    </header>
    {error && <Banner tone="error">{error}</Banner>}
    {!overview && !error && <div className="panel state" role="status">正在加载评测项目…</div>}
    {overview && !blocked && <>
      <div className="execution-grid">
        {sections.map(section => <section key={section.name} className="panel"><h2>{section.label}</h2>
          {!lists[section.name]?.items?.length && <p className="muted">{section.empty}</p>}
          <ul>{lists[section.name]?.items?.map(item => <li key={item.id}>
            <button className="text-button" type="button" onClick={() => {
              if (section.name === 'datasets') setDataset(item.id)
              else if (section.name === 'runs') selectRun(item.id)
              else setSelection({ catalog: section.name, resource: item.id })
            }}>{item.name || item.id}</button>{item.status && <span> · {item.status}</span>}
          </li>)}</ul>
          {lists[section.name]?.next_cursor && <button className="button secondary" type="button" onClick={() => {
            const cursor = lists[section.name]?.next_cursor
            if (cursor) void loadMore(section.name, cursor)
          }}>加载更多</button>}
        </section>)}
      </div>
      <section className="panel"><h2>数据集版本</h2>
        {capabilities.includes('WRITE') && <form onSubmit={createDataset}><label>数据集名称 <input name="name" required maxLength={120} /></label>
          <button className="button secondary" type="submit" disabled={busy}>创建数据集</button></form>}
        {datasetInfo && <p>{datasetInfo.name} · {datasetInfo.id}</p>}
        <form onSubmit={submit}>
          <label>数据集 <select aria-label="数据集" value={dataset} onChange={event => setDataset(event.target.value)}>
            <option value="">选择数据集</option>
            {lists.datasets?.items?.map(item => <option key={item.id} value={item.id}>{item.name ?? item.id}</option>)}
          </select></label>
          <label>数据集版本 <select aria-label="数据集版本" value={version} onChange={event => {setVersion(event.target.value); setHoldout(undefined)}}>
            <option value="">选择版本</option>
            {versions.map(row => <option key={row.ref.version} value={row.ref.version}>{row.ref.version}</option>)}
          </select></label>
          <label>评测配置 <select aria-label="评测配置" value={profile} onChange={event => setProfile(event.target.value)}>
            <option value="">选择配置</option>
            {overview.profiles.map(item => <option key={item.id} value={item.id}>{item.label}</option>)}
          </select></label>
          {online && <label>执行目标 <select aria-label="执行目标" value={targetIndex} onChange={event => setTargetIndex(event.target.value)}>
            <option value="">选择实际资源与版本</option>
            {targets.map(target => <option key={targetKey(target)}
              value={targetKey(target)} disabled={!target.online}>{target.name} · {target.version} · {target.runtime}{target.reason && ` · ${target.reason}`}</option>)}
          </select></label>}
          {capabilities.includes('EXECUTE') && <button type="submit" className="button primary" disabled={!dataset || !version || !profile || (online && !targetIndex) || busy}>提交评测</button>}
        </form>
        {selectedVersion && <>
          <ul>{selectedVersion.content.body.ordered_cases.map(item => <li key={item.entity_id}>{item.entity_id} · {item.version}</li>)}</ul>
          <button type="button" className="button secondary" onClick={() => void getHoldout()}>查看 Holdout 校验</button>
          {holdout && detail(holdout)}
        </>}
        {dataset && capabilities.includes('PUBLISH_DATASET') && <details><summary>发布数据集版本</summary>
          <form onSubmit={publish}>
            <label>新版本 <input name="version" required maxLength={255} /></label>
            <label>Case ID 与版本 <textarea name="cases" required /></label>
            <button className="button secondary" type="submit" disabled={busy}>发布版本</button>
          </form>
        </details>}
      </section>
      {capabilities.includes('RUN_GATE') && <section className="panel"><h2>运行质量门禁</h2>
        <form onSubmit={gate}>
          <label>基线 Run <input name="baseline" required /></label>
          <label>候选 Run <input name="candidate" required /></label>
          <label>规则 <select aria-label="门禁规则" name="policy" required>
            <option value="">选择规则</option>
            {lists.policies?.items?.map(item => <option key={item.id} value={item.id}>{item.name ?? item.id}</option>)}
          </select></label>
          <label>规则版本 <input name="version" required maxLength={255} /></label>
          <button type="submit" className="button primary" disabled={busy}>运行门禁</button>
        </form>
      </section>}
      {capabilities.includes('MANAGE_POLICY') && <section className="panel"><h2>管理门禁规则</h2>
        <form onSubmit={createPolicy}><label>规则名称 <input name="name" required maxLength={120} /></label>
          <button type="submit" className="button secondary" disabled={busy}>创建规则</button></form>
        {selection?.catalog === 'policies' && <form onSubmit={event => publishPolicy(event, selection.resource)}>
          <label>新规则版本 <input name="version" required maxLength={255} /></label>
          <label>规则 JSON <textarea name="policy" required /></label>
          <button type="submit" className="button secondary" disabled={busy}>发布规则版本</button>
        </form>}
      </section>}
      {runId && <section className="panel"><h2>任务详情</h2>
        <p>{runId}</p>
        {runError && <Banner tone="warning">{runError}。已接纳任务仍由评测服务管理。</Banner>}
        {run && <>
          <p>执行状态 <strong>{run.pipeline_state}</strong></p>
          <p>已持久化 {run.coverage.Completed} / {run.coverage.Expected} · 未确认 {run.coverage.Unknown} · 评测错误 {run.coverage.Error}</p>
          {active.has(run.pipeline_state) && <p className="muted">当前评测服务未提供任务取消。</p>}
          <details><summary>执行尝试</summary>{run.attempts.map(attempt => {
            const evidence = attempt.workspace_evidence
            const task = evidence?.workflow_run_id || evidence?.agentcore_run_id
            return <div key={attempt.id}>{task && <Link to={`/tasks/${evidence?.workflow_run_id ? 'workflow' : 'agent'}/${encodeURIComponent(task)}?space=${space.id}`}>
              查看 AgentCore 执行</Link>}{detail(attempt)}</div>
          })}</details>
          <h3>单 Case 判分</h3>
          {run.results.map(result => <details key={result.id}><summary>{result.case_id} · {result.evaluation_verdict}{result.score === null ? '' : ` · ${result.score}`}</summary>{detail(result)}</details>)}
        </>}
      </section>}
      {selection && record && <section className="panel"><h2>{sections.find(section => section.name === selection.catalog)?.label}</h2>{detail(record)}</section>}
    </>}
  </>
}

