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
  profiles: { id: string; label: string; online: boolean; mode: string }[]
}
type Target = { kind: 'AGENT' | 'WORKFLOW'; id: string; version: string; runtime: string; name: string; online: boolean; reason?: string }
const targetKey = (target: Target) => `${target.kind}:${target.id}:${target.version}`
type Calibration = {
  agreement?: Record<string, unknown>
  simulated_pairs?: number
  simulated_matches?: number
  test_labels?: number
  error_samples?: {case_id: string; judge: string; reference: string; category: string}[]
}
type GateDetail = { decision: string; comparability: string; changed_dimensions?: string[]
  coverage?: {Baseline: {TaskRate?: number}; Candidate: {TaskRate?: number}}
  reason_codes?: string[]; summary?: Record<string, number>; critical_regressions?: string[] }
type GateCase = { Key: string; Classification: string; TaskTransition: string; Reasons: string[] }
const ratioText = (v: unknown) => typeof v === 'number' ? (v * 100).toFixed(1) + '%' : '暂无有效分母'

function GateView({record}: {record: Summary}) {
  const gate = record.门禁 as GateDetail
  const rows = (record.Case as Page<GateCase>)?.items ?? []
  return <>
    <h3>门禁结论 {gate.decision} · {gate.comparability}</h3>
    <p>配置变化 {gate.changed_dimensions?.join('、') || '无'}</p>
    <p>基线通过率 {ratioText(gate.coverage?.Baseline?.TaskRate)} · 候选通过率 {ratioText(gate.coverage?.Candidate?.TaskRate)}</p>
    {gate.summary && <p>改进 {gate.summary.Improvements} · 退化 {gate.summary.Regressions} · 不可比 {gate.summary.Incomparable} · 证据不足 {gate.summary.Insufficient}</p>}
    {!!gate.summary?.Incomparable && <p>存在不可比样本，请按共同样本分析，不能以两组总体通过率判断版本优劣。</p>}
    <p>判定依据 {gate.reason_codes?.join('、') || '满足策略'}</p>
    {!!gate.critical_regressions?.length && <p>关键退化 {gate.critical_regressions.join('、')}</p>}
    <ul>{rows.map(r => <li key={r.Key}>{r.Key} · {r.TaskTransition} · {r.Classification} {r.Reasons?.join('、')}</li>)}</ul>
  </>
}

type Result = { judge_model?: string; reason?: string; dimensions?: {name: string; grade: number | null; reason: string; quote: string}[]; judge_usage?: {total_tokens: number}; id: string; case_id: string; case_version: string; evaluator: Ref; evaluation_verdict: string; score: number | null; source_error: string; evidence: unknown[] }
type Attempt = { query?: string; answer?: string; id: string; execution_outcome: string; workspace_evidence?: { tools?: {tool_alias: string; state: string; ordinal: number}[]; models?: {model_id: string; elapsed_ms?: number; usage?: {total_tokens: number}}[]; agentcore_run_id: string; workflow_run_id: string; trace_id: string; artifact_digest: string } }
type Run = { cancellation_requested?: boolean; id: string; execution_mode: string; pipeline_state: string; coverage: { Expected: number; Completed: number; Missing: number; Unknown: number; Error: number }; attempts: Attempt[]; results: Result[] }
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

type ReviewRecord = {
  id: string; status: string; labels: string[]; evidence: { ref: string }[]
  slots: { mine: boolean; number: number; token?: string }[]
}
function reviewOnly(o: Overview) {
  const roles = o.project.capabilities ?? []
  return roles.includes('REVIEW') && !roles.includes('ADJUDICATE')
}

function Governance({ api, space, overview }: { api: WorkspaceApi; space: Space; overview: Overview }) {
  const roles = overview.project.capabilities ?? []
  const review = roles.includes('REVIEW')
  const adjudicate = roles.includes('ADJUDICATE')
  const calibrate = overview.space_write && roles.includes('MANAGE_POLICY')
  const [queue, setQueue] = useState<ReviewRecord[]>([])
  const [item, setItem] = useState<ReviewRecord>()
  const [report, setReport] = useState<Calibration>()
  const [message, setMessage] = useState('')
  const [pending, setPending] = useState(false)
  const controller = useRef<AbortController | null>(null)
  useEffect(() => () => controller.current?.abort(), [])
  if (!review && !calibrate && !adjudicate) return null
  const slot = item?.slots.find(s => s.mine && s.token)
  async function act(path: string, body?: object) {
    if (pending) return
    const request = new AbortController()
    controller.current = request
    setMessage(''); setPending(true)
    try {
      const url = 'evaluations/' + path
      const response = await api.execution<ReviewRecord & Page<ReviewRecord> & {agreement?: Record<string, unknown>}>(
        space.id, url, request.signal, body ? 'POST' : 'GET', body ? { body, request_id: crypto.randomUUID() } : undefined)
      if (path.includes('calibrations')) setReport(response)
      else if (path === 'reviews') setQueue(response.items ?? [])
      else if (!body) setItem(response)
      else {
        setMessage('操作已受理')
        const id = path === 'governance/reviews' ? response.id : item?.id
        if (id && review) setItem(await api.execution<ReviewRecord>(space.id, 'evaluations/reviews/records/' + id, request.signal))
      }
    } catch (failure) {
      if (!request.signal.aborted) { setMessage(errorText(failure)); setItem(undefined); setQueue([]); setReport(undefined) }
    } finally { setPending(false) }
  }
  return <section className="panel"><h2>独立标注与校准</h2>
    <p>测试身份仅验证流程。缺少独立专家标签时，不能据此认定裁判可靠。</p>
    {message && <p role="status">{message}</p>}
    <fieldset disabled={pending}>
      {review && <button type="button" onClick={() => void act('reviews')}>读取标注队列</button>}
      {queue.map(q => <p key={q.id}><button onClick={() => void act('reviews/records/' + q.id)}>{q.id} · {q.status}</button></p>)}
      {item && <div key={item.id}>
        <h3>{item.status}</h3>
        {detail({ evidence: item.evidence, annotations: 'annotations' in item ? item.annotations : undefined })}
        {!slot && review && <button onClick={() => void act('reviews/' + item.id + '/claim', {lease_seconds: 900})}>领取 15 分钟</button>}
        {slot && <button onClick={() => void act('reviews/' + item.id + '/release', {slot: slot.number, token: slot.token})}>释放</button>}
        {adjudicate && <button onClick={() => void act('reviews/' + item.id + '/adjudication-view')}>查看分歧</button>}
        {(slot || adjudicate) && <form onSubmit={event => {
          event.preventDefault()
          const f = new FormData(event.currentTarget)
          const kind = item.labels.includes('SUCCESS') ? 'TASK_SUCCESS' : item.labels.includes('PASS') ? 'QUALITY_VERDICT' : item.labels.includes('TIE') ? 'PREFERENCE' : 'FAILURE_CATEGORY'
          const decision = { kind, value: f.get('value'), reason: f.get('reason'), evidence_refs: item.evidence.map(e => e.ref) }
          if (slot) void act('reviews/' + item.id + '/annotations', {slot: slot.number, token: slot.token, decision})
          else void act('reviews/' + item.id + '/adjudications', {decision, reason: f.get('reason')})
        }}>
          <label>结论 <select name="value" required><option value="">选择标签</option>{item.labels.map(v => <option key={v}>{v}</option>)}</select></label>
          <label>证据说明 <textarea name="reason" required /></label>
          <button>{slot ? '提交独立标注' : '提交仲裁'}</button>
        </form>}
        {roles.includes('PUBLISH_GOLDEN') && <button onClick={() => void act('reviews/' + item.id + '/golden', {})}>冻结参考标签</button>}
      </div>}
      {overview.space_write && (review || calibrate) && <details><summary>创建双盲任务或校准快照</summary>
        <form onSubmit={event => {
          event.preventDefault()
          const f = new FormData(event.currentTarget)
          try { void act('governance/' + f.get('resource'), JSON.parse(String(f.get('body')))) }
          catch { setMessage('请填写有效的任务 JSON') }
        }}>
          <select name="resource">{review && <option value="reviews">双盲任务</option>}{calibrate && <option value="calibrations">校准</option>}</select>
          <label>任务合同 JSON <textarea name="body" required /></label><button>创建</button>
        </form>
      </details>}
      {calibrate && <form onSubmit={event => {
        event.preventDefault()
        void act('calibrations/records/' + encodeURIComponent(String(new FormData(event.currentTarget).get('id'))))
      }}><label>校准快照 ID <input required name="id" /></label><button>查看校准</button></form>}
      {report?.agreement && <><h3>混淆矩阵、Kappa 与有效覆盖</h3>
        {report.agreement.Kappa == null && <p>样本不足或期望分歧为零</p>}
        {!!report.simulated_pairs && <p>模拟专家参考标签 · 双人一致 {report.simulated_matches} / {report.simulated_pairs}，不计入真实人工标注。</p>}
        <p>Judge 有效配对 {String(report.agreement.PairedDecidable)} / {String(report.agreement.N)} · 一致率 {ratioText(report.agreement.AgreementRate)} · Kappa {String(report.agreement.Kappa ?? '不可计算')}</p>
        <p>TP {String(report.agreement.TruePositive)} · TN {String(report.agreement.TrueNegative)} · FP {String(report.agreement.FalsePositive)} · FN {String(report.agreement.FalseNegative)}</p>
        <p>Precision {ratioText(report.agreement.Precision)} · Recall {ratioText(report.agreement.Recall)} · F1 {ratioText(report.agreement.F1)}</p>
        <p>错误放行率 {ratioText(report.agreement.FalsePassRate)} · 错误拒绝率 {ratioText(report.agreement.FalseRejectRate)}</p>
        {report.error_samples?.map(row => <p key={row.case_id}>{row.case_id} · 参考 {row.reference} · 裁判 {row.judge} {row.category}</p>)}
        <details><summary>分组与原始统计</summary>{detail(report)}</details></>}
    </fieldset>
  </section>
}

export function EvaluationPage({ api, space, user }: { api: WorkspaceApi; space: Space; user: string }) {
  const [params, setParams] = useSearchParams()
  const runId = params.get('evalRun') ?? ''
  const [overview, setOverview] = useState<Overview>()
  const [lists, setLists] = useState<Partial<Record<Catalog, Page<Resource>>>>({})
  const [caseSummary, setCaseSummary] = useState<unknown>()
  const [cancelRequested, setCancelRequested] = useState('')
  const [caseId, setCaseId] = useState('')
  const [draft, setDraft] = useState('')
  const [compareVersion, setCompareVersion] = useState('')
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
        if (reviewOnly(loaded)) {
          if (!controller.signal.aborted) { setOverview(loaded); setLists({}); setRun(undefined) }
          return
        }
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
    if (!runId || blocked || !overview || reviewOnly(overview)) return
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
    const privateCase = path.startsWith('cases/')
    const saved = privateCase ? null : sessionStorage.getItem(key)
    const prior = saved ? JSON.parse(saved) as { input: string; id: string } : undefined
    const id = prior?.input === input ? prior.id : crypto.randomUUID()
    if (!privateCase) sessionStorage.setItem(key, JSON.stringify({ id, input }))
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
  function importCase(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = new FormData(event.currentTarget)
    let body
    try { body = JSON.parse(draft) } catch { setError('请检查 Case JSON 格式'); return }
    void command(`cases/${encodeURIComponent(caseId)}/versions`, { version: form.get('version'), body }, () => {
      setDraft('')
      setCaseId('')
      setError('')
    })
  }
  useEffect(() => { setCaseSummary(undefined) }, [dataset, version, space.id])
  const selectedVersion = versions.find(row => row.ref.version === version)
  return <>
    <header className="page-heading"><div><h1>评测中心</h1><p>{overview?.project.name ?? space.name}</p></div>
      <button type="button" className="button secondary" onClick={() => {setError(''); setEpoch(value => value + 1)}}>重新加载</button>
    </header>
    {error && <Banner tone="error">{error}</Banner>}
    {!overview && !error && <div className="panel state" role="status">正在加载评测项目…</div>}
    {overview && !blocked && <>
      <Governance api={api} space={space} overview={overview} key={storage} />
      {!reviewOnly(overview) && <>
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
        {capabilities.includes('PUBLISH_DATASET') && <details><summary>创建与导入 Case</summary>
          <form onSubmit={event => {
            event.preventDefault()
            void command('cases', { name: new FormData(event.currentTarget).get('name') }, row => setCaseId(row.id))
          }}>
            <label>名称 <input required name="name" /></label><button disabled={busy}>创建 Case</button>
          </form>
          <form onSubmit={importCase}>
            <label>Case ID <input required value={caseId} onChange={event => setCaseId(event.target.value)} /></label>
            <label>Case 版本 <input required name="version" /></label>
            <label>导入并编辑 Case JSON <textarea rows={8} required value={draft} onChange={event => setDraft(event.target.value)} /></label>
            <p>发布即冻结。修改时请沿用 Case ID 并指定新版本。草稿仅保留在当前页面。</p>
            <button disabled={busy}>冻结 Case</button>
          </form>
        </details>}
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
            {overview.profiles.map(item => <option key={item.id} value={item.id}>{item.label} · {item.mode}</option>)}
          </select></label>
          {online && <label>执行目标 <select aria-label="执行目标" value={targetIndex} onChange={event => setTargetIndex(event.target.value)}>
            <option value="">选择实际资源与版本</option>
            {targets.map(target => <option key={targetKey(target)}
              value={targetKey(target)} disabled={!target.online}>{target.name} · {target.version} · {target.runtime}{target.reason && ` · ${target.reason}`}</option>)}
          </select></label>}
          {capabilities.includes('EXECUTE') && <button type="submit" className="button primary" disabled={!dataset || !version || !profile || (online && !targetIndex) || busy}>提交评测</button>}
        </form>
        {selectedVersion && <>
          <label>对照版本 <select value={compareVersion} onChange={event => setCompareVersion(event.target.value)}>
            <option value="">选择旧版本</option>
            {versions.map(v => <option key={v.ref.version}>{v.ref.version}</option>)}
          </select></label>
          {versions.filter(v => v.ref.version === compareVersion).map(v => {
            const prior = new Map(v.content.body.ordered_cases.map(c => [c.entity_id, c.version]))
            const current = new Map(selectedVersion.content.body.ordered_cases.map(c => [c.entity_id, c.version]))
            return <ul key={compareVersion}>{[...new Set([...prior.keys(), ...current.keys()])].filter(id => prior.get(id) !== current.get(id)).map(id =>
              <li key={id}>{id} · {prior.get(id) ?? '新增'} → {current.get(id) ?? '移除'}</li>)}</ul>
          })}
          <ul>{selectedVersion.content.body.ordered_cases.map(item => <li key={item.entity_id}><button type="button" onClick={async () => {
            const signal = scope.current?.signal
            if (!signal) return
            try {
              const summary = await api.execution(space.id, prefix + '/cases/' + item.entity_id + '/versions/' + encodeURIComponent(item.version) + '/summary', signal)
              if (!signal.aborted) setCaseSummary(summary)
            } catch (failure) { if (!signal.aborted) failed(failure) }
          }}>{item.entity_id} · {item.version}</button></li>)}</ul>
          {caseSummary != null && detail(caseSummary)}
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
          <p>执行模式 {run.execution_mode} · 执行状态 <strong>{run.pipeline_state}</strong></p>
          {run.attempts.some(a => a.execution_outcome === 'CANCELLED') && <p>已停止新派发，保留已完成的结果。</p>}
          {run.attempts.some(a => a.execution_outcome === 'TIMEOUT') && <p>执行超时，请核对原任务状态。</p>}
          {run.coverage.Missing > 0 && <p>缺失判分或证据，不能推断任务成功。</p>}
          <p>已持久化 {run.coverage.Completed} / {run.coverage.Expected} · 未确认 {run.coverage.Unknown} · 评测错误 {run.coverage.Error}</p>
          {(cancelRequested === run.id || run.cancellation_requested) && active.has(run.pipeline_state) && <p>取消请求已登记，等待 Worker 确认。</p>}
          {cancelRequested !== run.id && !run.cancellation_requested && active.has(run.pipeline_state) && capabilities.includes('EXECUTE') && <button disabled={busy} onClick={() =>
            void command('runs/' + run.id + '/cancel', {}, () => setCancelRequested(run.id))}>取消后续派发</button>}
          {run.pipeline_state === 'RUNNING' && <p className="muted">已领取，等待执行回执或租约恢复。取消后，已在途的请求可能继续返回。</p>}
          <details open><summary>执行尝试</summary>{run.attempts.map(attempt => {
            const evidence = attempt.workspace_evidence
            const task = evidence?.workflow_run_id || evidence?.agentcore_run_id
            return <div key={attempt.id}>
              {attempt.query && <p>输入 {attempt.query}</p>}
              {attempt.answer && <p>实际回答 {attempt.answer}</p>}
              {evidence?.tools?.map(t => <p key={t.ordinal}>工具 {t.tool_alias} · {t.state}</p>)}
              {evidence?.models?.map((m,i) => <p key={i}>{m.model_id} · {m.usage?.total_tokens ?? '未知'} Token · {m.elapsed_ms ?? '未知'} ms</p>)}
              {task && <Link to={`/tasks/${evidence?.workflow_run_id ? 'workflow' : 'agent'}/${encodeURIComponent(task)}?space=${space.id}`}>
              查看 AgentCore 执行</Link>}<details><summary>执行证据</summary>{detail(attempt)}</details></div>
          })}</details>
          <h3>单 Case 判分</h3>
          {run.results.map(result => <details key={result.id}><summary>{result.case_id} · {result.evaluation_verdict}{result.score === null ? '' : ` · ${result.score}`}</summary>
            <p>{result.judge_model || '确定性规则'} · {result.reason || result.source_error || result.evaluation_verdict}</p>
            {result.judge_usage && <p>裁判用量 {result.judge_usage.total_tokens} Token</p>}
            {result.dimensions?.map(d => <p key={d.name}><strong>{d.name} {d.grade ?? '不可判定'}</strong> · {d.reason} 「{d.quote}」</p>)}
            <details><summary>判分依据与引用</summary>{detail(result)}</details></details>)}
        </>}
      </section>}
      {selection && record && <section className="panel"><h2>{sections.find(section => section.name === selection.catalog)?.label}</h2>{record.门禁 != null && <GateView record={record} />}<details open={!record.门禁}><summary>完整记录</summary>{detail(record)}</details></section>}
      </>}
    </>}
  </>
}

